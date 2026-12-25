"""`AdapterTable` over the `sqlite3` adapter of `tests/adapter_sqlite.py`, against the reference evaluator (PRD-X2): the
pinned examples and the requests of `tests/test_reference_properties.py`, and the directed cases below, each answered by
`fetch_sync` and by `fetch`. The evaluator reads SQLite as it does for `SQLTable`, so what differs is the adapter's
interface or the table over it.

Every node the table hands the adapter is checked on its way (`Checked`), and SQLite's own trace shows that a refused
request sent nothing.
"""

import asyncio
from collections.abc import Iterator
from dataclasses import replace
from datetime import date
from datetime import datetime
from decimal import Decimal
import sqlite3
from typing import Any
from typing import cast

from hypothesis import given
from hypothesis import strategies as st
import pytest

from datatables_backend import Column
from datatables_backend import DTParams
from datatables_backend import DTResponse
from datatables_backend import parse_request
from datatables_backend._adapters import AdapterTable
from datatables_backend._adapters import And
from datatables_backend._adapters import FilterNode
from datatables_backend._adapters import InList
from datatables_backend._adapters import Not
from datatables_backend._adapters import Or
from datatables_backend._adapters import Range
from datatables_backend._adapters import RangeEnd
from datatables_backend._adapters import SourceField
from datatables_backend._adapters import TextMatch
from datatables_backend._adapters._memory import MemoryAdapter

from .adapter_sqlite import AsyncSqliteAdapter
from .adapter_sqlite import Clause
from .adapter_sqlite import SqliteAdapter
from .conftest import server_examples
from .reference_evaluator import Declared
from .reference_evaluator import Refusal
from .reference_evaluator import evaluate
from .test_reference_properties import DECLARED
from .test_reference_properties import EXAMPLES
from .test_reference_properties import KINDS
from .test_reference_properties import PANE_SELECTABLE
from .test_reference_properties import PANE_STRINGS
from .test_reference_properties import answer_of
from .test_reference_properties import cases
from .test_reference_properties import counting_requests
from .test_reference_properties import declared_type
from .test_reference_properties import engine_for
from .test_reference_properties import extension_options_find_their_rows
from .test_reference_properties import extension_selection
from .test_reference_properties import options_find_their_counts
from .test_reference_properties import options_find_their_totals
from .test_reference_properties import pinned
from .test_reference_properties import request_of
from .test_reference_properties import rows_of
from .test_reference_properties import selected_instead
from .test_reference_properties import tree_of

type Case = tuple[list[dict[str, Any]], tuple[Declared, ...], dict[str, Any]]

READING = engine_for('sqlite')
#: The rows in a list, which the contract tests of PRD-X11 compare an adapter with: any whole number, each decimal exact
IN_A_LIST = replace(READING, integer_range=False, numeric='exact', decimal_text=str)
#: The table every reference request reads: the evaluator's columns, then the fields only a scope names
#: (`tests/test_adapter_scopes.py`)
TABLE = 'dtb_test_rows'
STORED = {'id': 'INTEGER PRIMARY KEY', 's': 'TEXT', 't': 'TEXT', 'n': 'INTEGER', 'd': 'TEXT', 'b': 'INTEGER',
          'm': 'NUMERIC', 'tenant': 'TEXT', 'owner': 'INTEGER'}  # fmt: skip
INTEGERS = ('id', 'n', 'owner')


def cell(value: Any) -> Any:
    """A value as the table stores it, which is also how a response's JSON shows it, but for a boolean."""
    if isinstance(value, Decimal):
        return float(value)
    return value.isoformat() if isinstance(value, date) else value


class Rows:
    """The table in a database in memory, and the statements sent to it since it was last loaded."""

    def __init__(self) -> None:
        self.connection = sqlite3.connect(':memory:', isolation_level=None)
        self.connection.execute(f'CREATE TABLE {TABLE} ({", ".join(map(" ".join, STORED.items()))})')
        self.sent: list[str] = []
        self.connection.set_trace_callback(self.sent.append)

    def load(self, rows: list[dict[str, Any]]) -> None:
        self.connection.execute(f'DELETE FROM {TABLE}')  # noqa: S608  # the test's own table
        self.connection.executemany(
            f'INSERT INTO {TABLE} VALUES ({", ".join("?" * len(STORED))})',  # noqa: S608
            [[cell(row.get(name)) for name in STORED] for row in rows],
        )
        self.sent.clear()


@pytest.fixture(scope='module')
def stored() -> Iterator[Rows]:
    rows = Rows()
    yield rows
    rows.connection.close()


def columns_of(decl: tuple[Declared, ...]) -> list[Column]:
    return [
        Column(name, type=declared_type(kind), searchable=searchable, orderable=orderable)
        for name, kind, searchable, orderable in decl
    ]


#: What a list and a range on a field of each type hold: exactly these classes, so a `datetime` is no day and `True` no
#: number. A day reaches an adapter in a range alone
LISTED: dict[str, set[type]] = {'string': {str}, 'number': {int, Decimal}, 'boolean': {bool}}
RANGED: dict[str, set[type]] = {'number': {int, Decimal}, 'date': {date}}


def check_node(node: FilterNode) -> None:
    """PRD-X3's promises on one node: a list and a group hold something, a range has an end, days are half open, and a
    number's or a day's text is searched anywhere only."""
    match node:
        case And() | Or():
            assert node.nodes, node
        case InList():
            assert node.values, node
            assert {type(value) for value in node.values} <= LISTED[node.field.type], node
            assert node.field.type == 'string' or not node.fold, node
        case Range():
            check_range(node)
        case TextMatch():
            assert type(node.value) is str, node
            assert node.field.type == 'string' or node.where == 'any', node
        case _:
            pass


def check_range(node: Range) -> None:
    ends = [end for end in (node.lower, node.upper) if end is not None]
    assert ends, node
    assert {type(end.value) for end in ends} <= RANGED[node.field.type], node
    if node.field.type == 'date':
        assert node.lower is None or node.lower.included, node
        assert node.upper is None or not node.upper.included, node


class Checked(SqliteAdapter):
    """The adapter, which checks each node before it compiles it (`compile` calls itself for the nodes within)."""

    def compile(self, node: FilterNode) -> Clause:
        check_node(node)
        return super().compile(node)


ADAPTER = Checked('memory', TABLE, integers=INTEGERS)
ASYNC_ADAPTER = AsyncSqliteAdapter(ADAPTER)


def both_answers(
    table: AdapterTable[Any, Any], awaited: AdapterTable[Any, Any], params: DTParams, stored: Rows, **options: Any
) -> Any:
    """`fetch_sync`'s response, which `fetch`'s must equal."""
    synced = table.fetch_sync(params, stored.connection, **options)
    fetched = asyncio.run(awaited.fetch(params, stored.connection, **options))
    assert fetched.model_dump_json() == synced.model_dump_json(), '`fetch` and `fetch_sync` answer differently'
    return synced


DAY, NEXT = date(2024, 3, 5), date(2024, 3, 6)
S_UNORDERABLE: tuple[Declared, ...] = tuple((name, kind, True, name != 's') for name, kind, _, _ in DECLARED)


def listing(name: str, *values: str) -> dict[str, Any]:
    return {'data': name, 'search': {'value': '', 'regex': False, 'multi_values': list(values)}}


def either(*criteria: tuple[str, str, list[str]]) -> dict[str, Any]:
    return {**tree_of(*criteria), 'logic': 'OR'}


#: One case for each mistake an adapter or the table over it is likely to make and random requests seldom show, all but
#: the last with a row without a value (decision 044)
DIRECTED: dict[str, Case] = {
    # A search that tells case apart finds none of the two
    'a word in another case': (
        rows_of('s', 'red', 'RED', 'x', None), DECLARED, request_of({'data': 's'}, search={'value': 'Red'})),
    '= in another case': (
        rows_of('s', 'red', 'RED', 'reddish', None), DECLARED,
        request_of({'data': 's'}, searchBuilder=tree_of(('s', '=', ['Red'])))),
    'a list in another case': (
        rows_of('s', 'red', 'RED', 'reddish', None), DECLARED, request_of(listing('s', 'Red', 'x'))),
    # A range that lets in its upper end finds the next day too
    'a day and the next': (
        rows_of('d', DAY, NEXT, None), DECLARED,
        request_of({'data': 'd'}, searchBuilder=tree_of(('d', '=', ['2024-03-05'])))),
    # No day comes after the last one, so the range is open at both ends, which is no "no condition"
    'up to the last day': (
        rows_of('d', DAY, date(9999, 12, 31), None), DECLARED,
        request_of({'data': 'd'}, searchBuilder=tree_of(('d', '<=', ['9999-12-31'])))),
    'no value, ascending': (
        rows_of('n', 7, None, -7), DECLARED, request_of({'data': 'n'}, order=[{'column': 0, 'dir': 'asc'}])),
    'no value, descending': (
        rows_of('n', 7, None, -7), DECLARED, request_of({'data': 'n'}, order=[{'column': 0, 'dir': 'desc'}])),
    # Without its parentheses `n = 7 AND s = 'a' OR s = 'b'` finds the last row but one too
    'a group beside a search': (
        [{'id': 1, 'n': 7, 's': 'a'}, {'id': 2, 'n': 7, 's': 'c'}, {'id': 3, 'n': 1, 's': 'b'}, {'id': 4}], DECLARED,
        request_of(listing('n', '7'), {'data': 's'}, searchBuilder=either(('s', '=', ['a']), ('s', '=', ['b'])))),
    # `!=` finds `x`, `''` and no value, `!null` finds `red` and `x`: only row 2
    'two negations and no value': (
        rows_of('s', 'red', 'x', '', None), DECLARED,
        request_of({'data': 's'}, searchBuilder=tree_of(('s', '!=', ['red']), ('s', '!null', [])))),
    # PRD-E3: a value the adapter refuses (step 3) comes before the refused order (step 4), found first: a table that
    # stops compiling at the plan's mistake answers `invalid_filter`
    'a refused order beside a number past 64 bits': (
        rows_of('n', 7), S_UNORDERABLE,
        request_of({'data': 's'}, {'data': 'n'}, order=[{'column': 0, 'dir': 'asc'}],
                   searchBuilder=tree_of(('n', '=', ['9223372036854775808'])))),
}  # fmt: skip
#: Every declared name in every row, as the evaluator reads them
DIRECTED = {
    name: ([{**dict.fromkeys(KINDS), **row} for row in rows], decl, body)
    for name, (rows, decl, body) in DIRECTED.items()
}


def is_of_no_float(answer: DTResponse) -> bool:
    """Whether the adapter refused a number that SQLite takes as a float and that no float is (PRD-X6), as a scope of it
    would find the number beside it. `SQLTable` sends the float, and the evaluator reads that."""
    return answer.errorCode == 'invalid_number' and 'at most 15 digits' in (answer.error or '')


@server_examples(300)
@given(cases())
@pinned([*EXAMPLES.values(), *DIRECTED.values()])
def test_an_adapter_table_answers_as_the_reference_evaluator(stored: Rows, case: Case):
    """PRD-X2, PRD-X3, PRD-X4, PRD-X6: the rows, their cells, their order and both counts, or the error code, of
    `fetch_sync` and of `fetch` equal the evaluator's, each node keeps PRD-X3's promises, and a refused request sends no
    statement. Catches a rule lost between the plan and the adapter: a node that says less than the filter, a day read
    as its two ends, an order without the key, a cell of another type, a refusal found by the query."""
    rows, decl, body = case
    params = parse_request(body)
    expected = evaluate(decl, rows, params, engine=READING)
    columns = columns_of(decl)
    table, awaited = (
        AdapterTable(adapter, columns, unique_key='id', limited_by=()) for adapter in (ADAPTER, ASYNC_ADAPTER)
    )
    stored.load(rows)
    answer = both_answers(table, awaited, params, stored)
    if is_of_no_float(answer):
        assert stored.sent == []
        return
    assert answer_of(answer) == expected
    in_a_list = AdapterTable(MemoryAdapter(), columns, unique_key='id', limited_by=()).fetch_sync(params, rows)
    assert answer_of(in_a_list) == evaluate(decl, rows, params, engine=IN_A_LIST)
    if isinstance(expected, Refusal):
        assert stored.sent == []
    held = {row['id']: row for row in rows}
    for row in answer.data:
        assert row == {name: read(kind, held[row['id']][name]) for name, kind, _, _ in decl}


def read(kind: str, value: Any) -> Any:
    """A stored cell as the row holds it: the declared type's value, and a decimal as the number SQLite keeps."""
    return float(value) if kind == 'decimal' and value is not None else value


PANE_NAMES = ('id', 's', 'n', 'b')
PANE_COLUMNS = [
    Column('id', type='number'),
    Column('s', options=True),
    Column('n', type='number', options=True),
    Column('b', type='boolean', options=True),
]
PANES, AWAITED_PANES = (
    AdapterTable(adapter, PANE_COLUMNS, unique_key='id', limited_by=(), searchbuilder_options=True)
    for adapter in (ADAPTER, ASYNC_ADAPTER)
)


@st.composite
def pane_rows(draw: st.DrawFn) -> list[dict[str, Any]]:
    cells = {
        's': st.none() | st.sampled_from(PANE_STRINGS),
        'n': st.none() | st.sampled_from([-7, 0, 7, 17, 70]),
        'b': st.none() | st.booleans(),
    }
    count = draw(st.integers(0, 8))
    return [{'id': key, **{name: draw(each) for name, each in cells.items()}} for key in range(1, count + 1)]


def pane_request(**body: Any) -> DTParams:
    columns = [{'data': name, 'searchable': True, 'orderable': True} for name in PANE_NAMES]
    return parse_request({'draw': 1, 'start': 0, 'length': 10, 'columns': columns, **body})


@server_examples(100)
@given(pane_rows(), counting_requests({name: PANE_SELECTABLE[name] for name in ('s', 'n', 'b')}))
def test_every_listed_value_finds_the_rows_it_counts(stored: Rows, rows: list[dict[str, Any]], body: dict[str, Any]):
    """PRD-X2, PRD-X1: selecting a listed value answers its `total`, in the cascade and view-total modes its `count`,
    and ColumnControl's and SearchBuilder's lists hold the same values. Catches a list and a selection that compare
    differently (`Red` and `red` counted apart and selected together, `''` listed beside the empty entry) and counts
    read without the request's filters."""
    stored.load(rows)

    def ask(params: DTParams) -> DTResponse:
        return PANES.fetch_sync(params, stored.connection)

    params = pane_request(searchPanes_options={'viewCount': True})
    answer = cast('DTResponse', both_answers(PANES, AWAITED_PANES, params, stored))
    options_find_their_totals(
        answer, len(rows), ('s', 'n', 'b'), lambda name, value: ask(pane_request(searchPanes={name: [value]}))
    )
    extension_options_find_their_rows(
        answer,
        lambda name, value, extension: ask(parse_request(extension_selection(PANE_NAMES, name, value, extension))),
    )
    options_find_their_counts(
        both_answers(PANES, AWAITED_PANES, pane_request(**body), stored),
        body,
        lambda name, value: ask(pane_request(**selected_instead(body, name, value))),
    )


def test_the_checks_on_nodes_refuse_what_no_table_may_hand_an_adapter():
    """PRD-X3: `check_node`, which the property above relies on, sees each broken promise. Catches a check that passes
    whatever it is given, under which the property would show nothing."""
    day = SourceField(name='d', source='d', type='date')
    number = SourceField(name='n', source='n', type='number')
    broken: list[FilterNode] = [
        And(nodes=()),
        InList(field=number, values=(), fold=False),
        InList(field=number, values=(True,), fold=False),
        InList(field=number, values=(1,), fold=True),
        Range(field=day),
        Range(field=day, upper=RangeEnd(value=DAY, included=True)),
        Range(field=day, lower=RangeEnd(value=datetime(2024, 3, 5), included=True)),
        TextMatch(field=number, value='7', where='whole'),
    ]
    for node in broken:
        with pytest.raises(AssertionError):
            check_node(node)
    check_node(Not(node=Range(field=day, lower=RangeEnd(value=DAY, included=True))))
