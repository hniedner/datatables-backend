"""`AdapterTable` and what it hands an adapter (PRD-X1 to PRD-X7). Where the question is what reaches the adapter, it is
a `Recording`, whose compiled clause is the node itself; where it is the answer, the `sqlite3` adapter of
`tests/adapter_sqlite.py`. A filter per user has a file of its own, `tests/test_adapter_scopes.py`, and the answers to
generated requests are compared in `tests/test_reference_adapters.py`.
"""

from collections.abc import Callable
from collections.abc import Iterator
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import FrozenInstanceError
from datetime import date
from decimal import Decimal
import functools
import inspect
import logging
import sqlite3
from typing import Any
from typing import cast

import pytest

from datatables_backend import AsyncTable
from datatables_backend import Column
from datatables_backend import DTParams
from datatables_backend import DTResponse
from datatables_backend import OptionsCache
from datatables_backend import RowHooks
from datatables_backend import SchemaError
from datatables_backend import SyncTable
from datatables_backend import TotalCache
from datatables_backend import parse_request
from datatables_backend._adapters import AdapterTable
from datatables_backend._adapters import And
from datatables_backend._adapters import FilterNode
from datatables_backend._adapters import InList
from datatables_backend._adapters import Missing
from datatables_backend._adapters import Not
from datatables_backend._adapters import Or
from datatables_backend._adapters import OrderEntry
from datatables_backend._adapters import Range
from datatables_backend._adapters import RangeEnd
from datatables_backend._adapters import RefusedValueError
from datatables_backend._adapters import SourceField
from datatables_backend._adapters import TextMatch
from datatables_backend._adapters import ValueCounts
from datatables_backend._adapters.scopes import Scope
from datatables_backend._adapters.scopes import equals
from datatables_backend.opensearch import IndexColumn

from .adapter_sqlite import AsyncSqliteAdapter
from .adapter_sqlite import SqliteAdapter
from .conftest import AsyncStore
from .conftest import Store
from .conftest import criterion
from .conftest import logged_text
from .conftest import request

MODES = pytest.mark.parametrize('mode', ['sync', 'async'])

ID = SourceField(name='id', source='id', type='number')
NAME = SourceField(name='name', source='name', type='string')
CITY = SourceField(name='city', source='town', type='string')
AGE = SourceField(name='age', source='age', type='number')
BORN = SourceField(name='born', source='born', type='date')
ACTIVE = SourceField(name='active', source='active', type='boolean')
FIELDS = [ID, NAME, CITY, AGE, BORN, ACTIVE]
#: `name` declares no type, which is a string, and `city` reads another field than its name
COLUMNS = [
    Column('id', type='number'),
    Column('name'),
    Column('city', field='town'),
    Column('age', type='number'),
    Column('born', type='date'),
    Column('active', type='boolean'),
]
NAMES = [column.name for column in COLUMNS]
PANES: dict[str, Any] = {'searchPanes_options': {'viewCount': True}}


ID_COLUMN = Column('id', type='number')

# -- a recording adapter ---


class Recording:
    """An adapter whose clause is the node it was given. It keeps every node and every call that would reach a
    database, and answers with what the test says."""

    def __init__(
        self,
        source: str = 'people',
        *,
        rows: Sequence[Mapping[str, object]] = (),
        total: int = 3,
        listed: ValueCounts | None = None,
        refuses: Callable[[FilterNode], bool] = lambda _: False,
    ) -> None:
        self.source = source
        self.supports: frozenset[str] = frozenset()
        self.rows = rows
        self.total = total
        self.listed = listed or ValueCounts(counts=[('Ann', 2)])
        self.refuses = refuses
        self.compiled: list[FilterNode] = []
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def called(self, kind: str) -> list[dict[str, Any]]:
        return [given for each, given in self.calls if each == kind]

    def compile(self, node: FilterNode) -> FilterNode:
        self.compiled.append(node)
        for each in leaves(node):
            if self.refuses(each):
                raise RefusedValueError(each.field, 'one of the values this source takes')
        return node

    def page(  # noqa: PLR0913  # the interface's own signature
        self,
        handle: object,
        clause: FilterNode | None,
        *,
        order: Sequence[OrderEntry],
        fields: Sequence[SourceField],
        start: int,
        length: int | None,
    ) -> Sequence[Mapping[str, object]]:
        given = {'clause': clause, 'order': list(order), 'fields': list(fields), 'start': start, 'length': length}
        self.calls.append(('page', given))
        return self.rows

    def count(self, handle: object, clause: FilterNode | None, *, limit: int | None) -> int:
        self.calls.append(('count', {'clause': clause, 'limit': limit}))
        return self.total if limit is None else min(self.total, limit)

    def values(self, handle: object, clause: FilterNode | None, *, field: SourceField, limit: int) -> ValueCounts:
        self.calls.append(('values', {'clause': clause, 'field': field, 'limit': limit}))
        return self.listed

    def check(self, handle: object, fields: Sequence[SourceField]) -> None:
        self.calls.append(('check', {'fields': list(fields)}))


class AsyncRecording:
    """`Recording` with awaitable methods; ``kept`` is the recording itself."""

    def __init__(self, kept: Recording) -> None:
        self.kept = kept
        self.source = kept.source
        self.supports = kept.supports

    def compile(self, node: FilterNode) -> FilterNode:
        return self.kept.compile(node)

    async def page(  # noqa: PLR0913  # the interface's own signature
        self,
        handle: object,
        clause: FilterNode | None,
        *,
        order: Sequence[OrderEntry],
        fields: Sequence[SourceField],
        start: int,
        length: int | None,
    ) -> Sequence[Mapping[str, object]]:
        return self.kept.page(handle, clause, order=order, fields=fields, start=start, length=length)

    async def count(self, handle: object, clause: FilterNode | None, *, limit: int | None) -> int:
        return self.kept.count(handle, clause, limit=limit)

    async def values(self, handle: object, clause: FilterNode | None, *, field: SourceField, limit: int) -> ValueCounts:
        return self.kept.values(handle, clause, field=field, limit=limit)

    async def check(self, handle: object, fields: Sequence[SourceField]) -> None:
        self.kept.check(handle, fields)


class Unlisted:
    """An adapter without `values`, which lists no field."""

    source = 'people'
    supports: frozenset[str] = frozenset()

    def __init__(self) -> None:
        kept = Recording()
        self.compile, self.page, self.count, self.check = kept.compile, kept.page, kept.count, kept.check


def leaves(node: FilterNode) -> Iterator[TextMatch | InList | Range | Missing]:
    match node:
        case And() | Or():
            for each in node.nodes:
                yield from leaves(each)
        case Not():
            yield from leaves(node.node)
        case _:
            yield node


def squashed(node: FilterNode | None) -> object:
    """A clause without what no answer depends on: the order of the parts of an `And` or an `Or`, one inside another of
    its kind, and one of a single part."""
    match node:
        case And() | Or():
            parts: set[object] = set()
            for each in node.nodes:
                part = squashed(each)
                parts |= part[1] if isinstance(part, tuple) and part[0] is type(node) else {part}
            return (type(node), frozenset(parts)) if len(parts) > 1 else parts.pop()
        case Not():
            return Not, squashed(node.node)
        case _:
            return node


class Handle:
    """A connection of the app's: what a request is answered on."""


async def fetch(
    table: AdapterTable[Any, Any], params: DTParams, mode: str, handle: object = None, **options: Any
) -> DTResponse:
    handle = Handle() if handle is None else handle
    if mode == 'sync':
        return table.fetch_sync(params, handle, **options)
    return await table.fetch(params, handle, **options)


def table_of(
    adapter: Recording, mode: str = 'sync', columns: Sequence[Column] = COLUMNS, **options: Any
) -> AdapterTable[Any, Any]:
    given: dict[str, Any] = {'unique_key': 'id', 'limited_by': (), **options}
    return AdapterTable(adapter if mode == 'sync' else AsyncRecording(adapter), columns, **given)


def conforming(table: AdapterTable[Any, Any]) -> object:
    """Never called: basedpyright checks that an app's function over any table takes this one too (PRD-X2, PRD-A12)."""
    synced: SyncTable[sqlite3.Connection, Scope] = table
    awaited: AsyncTable[sqlite3.Connection, Scope] = table
    return synced, awaited


# -- PRD-X1: what an adapter gives, and when it is asked ---


@MODES
async def test_nothing_is_sent_until_a_request_and_check_is_left_to_the_app(mode: str):
    """PRD-X1: building a table calls no method that reads, and neither building nor answering calls `check`, which the
    app calls itself. Catches a table that opens a connection at import time (PRD-A3) or checks on every request."""
    kept = Recording()
    columns = [Column('id', type='number'), Column('name', options=True)]
    table = table_of(kept, mode, columns, total_cache=TotalCache(60), options_cache=OptionsCache(60))
    assert kept.calls == []
    await fetch(table, request('id', 'name', search={'value': 'a'}), mode)
    assert sorted(kind for kind, _ in kept.calls) == ['count', 'count', 'page', 'values']


@MODES
async def test_check_names_the_fields_the_database_cannot_read(people: sqlite3.Connection, mode: str):
    """PRD-X1: `check` passes where every declared field is there and raises `SchemaError` naming one that is not, also
    where the whole table is missing. Catches a check that selects the names: SQLite answers a quoted name it does not
    know with that text, so the page would show it in every row."""

    async def check(table: str, fields: list[SourceField]) -> None:
        adapter = SqliteAdapter('memory', table)
        if mode == 'sync':
            return adapter.check(people, fields)
        return await AsyncSqliteAdapter(adapter).check(people, fields)

    await check('people', FIELDS)
    with pytest.raises(SchemaError, match='nope'):
        await check('people', [ID, SourceField(name='x', source='nope', type='string')])
    with pytest.raises(SchemaError):
        await check('persons', [ID])


# -- PRD-X2: the table keeps the rules of the others ---


async def test_a_table_answers_only_the_call_its_adapter_is_for():
    """PRD-X2: `fetch` over a `SyncAdapter` and `fetch_sync` over an `AsyncAdapter` raise `TypeError` before the
    adapter is asked. Catches a wrong call that reads the page first and then fails on a coroutine."""
    kept = Recording()
    with pytest.raises(TypeError):
        await table_of(kept).fetch(request('id'), Handle())
    with pytest.raises(TypeError):
        table_of(kept, 'async').fetch_sync(request('id'), Handle())
    assert kept.calls == []


@pytest.mark.parametrize('left_out', ['unique_key', 'limited_by'])
def test_the_unique_key_and_the_limits_must_be_declared(left_out: str):
    """PRD-X2, PRD-X8: a table without `unique_key=` or `limited_by=` is not built. Catches a default: pages without a
    key repeat rows, and a table whose author forgot the limit would show every user every row."""
    options: dict[str, Any] = {'unique_key': 'id', 'limited_by': ()}
    del options[left_out]
    with pytest.raises(TypeError, match=left_out):
        AdapterTable(Recording(), COLUMNS, **options)


NOT_TAKEN: dict[str, Any] = {
    'an expression': lambda: Column('name', field=cast('Any', object())),
    'several values': lambda: Column('name', many=True),
    'full text': lambda: IndexColumn('name', text='text'),
}


@pytest.mark.parametrize('column', NOT_TAKEN.values(), ids=NOT_TAKEN)
def test_a_column_an_adapter_cannot_be_asked_for_is_refused_when_the_table_is_built(column: Callable[[], Column]):
    """PRD-X2: an expression, a column of several values and one searched by full text raise `SchemaError` that names
    the column. Catches a table that builds and compares an array, or analysed text, as one plain value."""
    with pytest.raises(SchemaError, match='"name"'):
        table_of(Recording(), columns=[Column('id', type='number'), column()])


def test_a_list_needs_an_adapter_that_lists_values():
    """PRD-X1, PRD-X2: `options=True` over an adapter without `values` raises `SchemaError` when the table is built,
    and without it the same adapter answers. Catches an `AttributeError` at the first request that asks for a list, and
    a table that asks every adapter for `values`."""
    with pytest.raises(SchemaError, match='"name"'):
        AdapterTable(Unlisted(), [Column('id'), Column('name', options=True)], unique_key='id', limited_by=())
    table = AdapterTable(Unlisted(), COLUMNS, unique_key='id', limited_by=())
    assert table.fetch_sync(request('name'), Handle()).recordsTotal == 3


@MODES
@pytest.mark.parametrize('ranked', [[1, 2], [], 'x'], ids=['keys', 'empty', 'text'])
async def test_a_ranked_list_is_refused_before_anything_is_sent(mode: str, ranked: object):
    """PRD-X2: any `ranked` but None raises `ValueError`, an empty list too. Catches a list that is passed over, so the
    page shows every row, and one read as falsy."""
    kept = Recording()
    with pytest.raises(ValueError, match='ranked'):
        await fetch(table_of(kept, mode), request('id'), mode, ranked=ranked)
    assert kept.calls == []


@MODES
async def test_a_request_asks_for_one_page_and_counts_only_what_it_must(mode: str):
    """PRD-X2, PRD-X4: a request without a filter reads one page and one count, both without a clause and by the
    declared fields; one with a filter reads the page and its count under the clause and the total without. Catches a
    filter that limits `recordsTotal`, or a second count of the same rows."""
    kept = Recording()
    table = table_of(kept, mode)
    await fetch(table, request('id', 'name', start=5, length=20), mode)
    key = [OrderEntry(field=ID, descending=False)]
    assert kept.called('page') == [{'clause': None, 'order': key, 'fields': FIELDS, 'start': 5, 'length': 20}]
    assert kept.called('count') == [{'clause': None, 'limit': None}]
    kept.calls.clear()
    await fetch(table, request('id', **criterion('name', 'starts', 'A')), mode)
    node = TextMatch(field=NAME, value='A', where='start')
    assert [squashed(given['clause']) for given in kept.called('page')] == [node]
    assert {squashed(given['clause']) for given in kept.called('count')} == {node, None}
    assert len(kept.called('count')) == 2


@MODES
async def test_a_bounded_count_reads_one_match_past_its_bound(mode: str):
    """PRD-X2, PRD-X1: under `max_filtered_count=2` the filtered count is asked for at most 3 matches and the total for
    all; the answer says 2 and that there are more. Catches a bound the adapter is not told, which counts every match,
    and one that cuts the total."""
    kept = Recording(total=9)
    answer = await fetch(table_of(kept, mode, max_filtered_count=2), request('id', search={'value': 'a'}), mode)
    assert sorted(kept.called('count'), key=str) == sorted(
        [{'clause': kept.called('page')[0]['clause'], 'limit': 3}, {'clause': None, 'limit': None}], key=str
    )
    assert (answer.recordsFiltered, answer.recordsFilteredBounded, answer.recordsTotal) == (2, True, 9)


@MODES
async def test_all_rows_are_counted_first_and_refused_past_the_maximum(mode: str):
    """PRD-X2: `length` -1 answers what is left from `start` when it fits the request's maximum, else
    `page_out_of_range` with the counts and no page read. Catches -1 handed to the adapter as a length, and a table
    that reads every row to find that they are too many."""
    body = {'draw': 1, 'start': 1, 'length': -1, 'columns': [{'data': 'id'}]}
    kept = Recording(total=6)
    await fetch(table_of(kept, mode), parse_request(body, max_length=5), mode)
    assert [(given['start'], given['length']) for given in kept.called('page')] == [(1, 5)]
    kept.calls.clear()
    refused = await fetch(table_of(kept, mode), parse_request(body, max_length=4), mode)
    assert (refused.errorCode, refused.recordsTotal, refused.recordsFiltered) == ('page_out_of_range', 6, 6)
    assert kept.called('page') == []


@MODES
async def test_a_row_is_read_by_the_fields_and_named_by_the_columns(mode: str):
    """PRD-X4, PRD-X2: a row, a mapping by the database's names, is answered by the columns' names, two columns of one
    field included, and passes the row hooks. Catches a row looked up by the column's name, and a page whose hooks do
    not run."""
    columns = [Column('id', type='number'), Column('city', field='town'), Column('place', field='town')]
    kept = Recording(rows=[{'id': 7, 'town': 'Rome'}])
    hooks = RowHooks(row_id=lambda row: f'{row["place"]}-{row["id"]}')
    answer = await fetch(table_of(kept, mode, columns, row_hooks=hooks), request('id'), mode)
    assert answer.data == [{'id': 7, 'city': 'Rome', 'place': 'Rome', 'DT_RowId': 'Rome-7'}]


async def test_an_async_total_store_is_awaited_by_fetch_and_refused_by_fetch_sync():
    """PRD-X2: `fetch` keeps its total in an `AsyncTotalStore`, and `fetch_sync` refuses one before anything is sent
    (PRD-C18). Catches a coroutine taken for a total, or never awaited."""
    kept, store = Recording(), AsyncStore()
    await table_of(kept, 'async', total_cache=store).fetch(request('id'), Handle())
    assert list(store.inner.totals.values()) == [3]
    kept.calls.clear()
    with pytest.raises(TypeError, match='total_cache'):
        table_of(kept, total_cache=AsyncStore()).fetch_sync(request('id', search={'value': 'a'}), Handle())
    assert kept.calls == []


# -- option lists ---

LISTED = [Column('id', type='number'), Column('name', options=True)]


@MODES
async def test_the_values_of_an_adapter_become_every_extensions_list(mode: str):
    """PRD-X1, PRD-X2: `ValueCounts` in any order becomes SearchPanes' sorted entries with the empty one last,
    ColumnControl's with `''` for it, and SearchBuilder's without it, all from one read. Catches the adapter's order
    shown as it came, a `missing` that is dropped, and a read per extension."""
    kept = Recording(listed=ValueCounts(counts=[('b', 1), ('a<', 4)], missing=2))
    answer = await fetch(table_of(kept, mode, LISTED, searchbuilder_options=True), request('id', 'name', **PANES), mode)
    assert answer.searchPanes is not None
    assert [(entry.value, entry.label, entry.total) for entry in answer.searchPanes.options['name']] == [
        ('a<', 'a&lt;', 4),
        ('b', 'b', 1),
        (None, '', 2),
    ]
    assert [entry.value for entry in (answer.columnControl or {})['name']] == ['a<', 'b', '']
    assert answer.searchBuilder is not None
    assert [entry.value for entry in answer.searchBuilder.options['name']] == ['a<', 'b']
    assert [(given['field'], given['clause']) for given in kept.called('values')] == [(NAME, None)]


CUT: dict[str, tuple[ValueCounts, int, bool]] = {
    'as many as allowed': (ValueCounts(counts=[('a', 1), ('b', 1)]), 2, True),
    'the empty entry counts': (ValueCounts(counts=[('a', 1), ('b', 1)], missing=1), 2, False),
    'the adapter left values out': (ValueCounts(counts=[('a', 1)], truncated=True), 2, False),
}


@pytest.mark.parametrize(('found', 'most', 'shown'), CUT.values(), ids=CUT)
def test_a_list_that_is_not_whole_is_not_shown(
    found: ValueCounts, most: int, shown: bool, caplog: pytest.LogCaptureFixture
):
    """PRD-X1, PRD-X2: a column with more entries than `max_options`, or whose values the adapter says it cut, has no
    list and logs one WARNING. Catches a list that lacks values and does not say so, and a cap that is off by one."""
    kept = Recording(listed=found)
    answer = table_of(kept, columns=LISTED, max_options=most).fetch_sync(request('id', 'name', **PANES), Handle())
    assert (answer.searchPanes is not None) == shown
    assert [record.getMessage() for record in caplog.records] == ([] if shown else ['datatables_too_many_options'])


def test_the_sqlite_adapter_says_when_it_cut_a_list(people: sqlite3.Connection):
    """PRD-X1: `values` counts each value's rows, those without one apart, and at its limit says that values are
    missing. Catches the rows without a value counted against the limit or listed as `''`."""
    adapter = SqliteAdapter('memory', 'people')
    whole = adapter.values(people, None, field=CITY, limit=2)
    assert (sorted(map(str, whole.counts)), whole.missing, whole.truncated) == (
        ["('Bonn', 1)", "('Rome', 2)"], 2, False,
    )  # fmt: skip
    cut = adapter.values(people, None, field=CITY, limit=1)
    assert (len(cut.counts), cut.missing, cut.truncated) == (1, 2, True)


@MODES
async def test_a_refused_answer_carries_column_controls_lists_alone(mode: str):
    """PRD-X2: a refused request reads no page and no count, and only the lists ColumnControl would lose without them
    (PRD-R8). Catches a refusal that empties the page's lists, and one that reads the rows."""
    kept = Recording()
    body = {'searchPanes': {'nope': ['x']}, **PANES}
    answer = await fetch(table_of(kept, mode, LISTED, searchbuilder_options=True), request('id', 'name', **body), mode)
    assert (answer.errorCode, answer.searchPanes, answer.searchBuilder) == ('invalid_filter', None, None)
    assert [entry.value for entry in (answer.columnControl or {})['name']] == ['Ann']
    assert [kind for kind, _ in kept.calls] == ['values']


#: The column `name` under three keys of the page's own
THREE_KEYS = {'flags': {key: {'name': 'name'} for key in ('first', 'second', 'third')}}
READ_ONCE: dict[str, tuple[dict[str, Any], int]] = {
    'no filter': ({}, 1),
    # The totals under the limits and the counts under the whole request
    'a filter': ({'search': {'value': 'a'}}, 2),
    # The last pane's own counts are read without its selection, which leaves the limits: the totals over again
    'the last pane alone': ({'searchPanes': {'first': ['Ann']}, 'searchPanesLast': 'first'}, 2),
    'the last pane beside a filter': (
        {'search': {'value': 'a'}, 'searchPanes': {'first': ['Ann']}, 'searchPanesLast': 'first'}, 3),
    'a refused request': ({'searchPanes': {'nope': ['x']}}, 1),
}  # fmt: skip


@MODES
@pytest.mark.parametrize(('body', 'reads'), READ_ONCE.values(), ids=READ_ONCE)
async def test_a_columns_values_are_read_once_for_one_clause(mode: str, body: dict[str, Any], reads: int):
    """PRD-X1, PRD-X2: however many keys and panes show a column, its values are read once under each clause, and each
    key still has its list. Catches a small request that costs one query for every key."""
    kept = Recording()
    modes = {'searchPanes_options': {'viewCount': True, 'viewTotal': True}}
    params = request('id', 'first', 'second', 'third', **THREE_KEYS, **modes, **body)
    answer = await fetch(table_of(kept, mode, LISTED, searchbuilder_options=True), params, mode)
    assert len(kept.called('values')) == reads
    if answer.errorCode is None:
        assert answer.searchPanes is not None
        assert {key: [entry.count for entry in entries] for key, entries in answer.searchPanes.options.items()} == (
            {key: [2] for key in ('first', 'second', 'third')}
        )


# -- PRD-X3: the kinds of filter ---


def between(field: SourceField, lower: object = None, upper: object = None, *, ends: str = '[]') -> Range:
    """The range from ``lower`` to ``upper``, None for an open side; ``ends`` its brackets, round for an end that is not
    included."""
    made: list[Any] = [
        None if value is None else RangeEnd(value=cast('Any', value), included=bracket in '[]')
        for value, bracket in zip((lower, upper), ends, strict=True)
    ]
    return Range(field=field, lower=made[0], upper=made[1])


def exactly(field: SourceField, *values: object, fold: bool = False) -> InList:
    return InList(field=field, values=values, fold=fold)


DAY, NEXT = date(2024, 3, 5), date(2024, 3, 6)
#: What each SearchBuilder condition is handed over as; days are half open
CONDITIONS: dict[str, tuple[dict[str, Any], FilterNode]] = {
    'text =': (criterion('name', '=', 'Ann'), TextMatch(field=NAME, value='Ann', where='whole')),
    'text !=': (criterion('name', '!=', 'Ann'), Not(node=TextMatch(field=NAME, value='Ann', where='whole'))),
    'text contains': (criterion('city', 'contains', 'o%'), TextMatch(field=CITY, value='o%', where='any')),
    'text ends': (criterion('name', 'ends', 'n'), TextMatch(field=NAME, value='n', where='end')),
    'text empty': (criterion('name', 'null'), Missing(field=NAME)),
    'number =': (criterion('age', '=', '7'), exactly(AGE, 7)),
    'number with a fraction': (criterion('age', '=', '7.5'), exactly(AGE, Decimal('7.5'))),
    'number <': (criterion('age', '<', '7'), between(AGE, None, 7, ends='[)')),
    'number >=': (criterion('age', '>=', '7'), between(AGE, 7)),
    'number between': (criterion('age', 'between', '9', '7'), between(AGE, 7, 9)),
    'number not empty': (criterion('age', '!null'), Not(node=Missing(field=AGE))),
    'boolean =': (criterion('active', '=', '1'), exactly(ACTIVE, True)),
    'date =': (criterion('born', '=', '2024-03-05'), between(BORN, DAY, NEXT, ends='[)')),
    'date <=': (criterion('born', '<=', '2024-03-05'), between(BORN, None, NEXT, ends='[)')),
    'date >': (criterion('born', '>', '2024-03-05'), between(BORN, NEXT)),
    'date in a month': (criterion('born', 'contains', '2024-12'),
                        between(BORN, date(2024, 12, 1), date(2025, 1, 1), ends='[)')),
    'the last day': (criterion('born', '=', '9999-12-31'), between(BORN, date.max)),
    'up to the last day': (criterion('born', '<=', '9999-12-31'), Not(node=Missing(field=BORN))),
}  # fmt: skip


@pytest.mark.parametrize(('body', 'node'), CONDITIONS.values(), ids=CONDITIONS)
def test_a_condition_reaches_the_adapter_as_one_of_the_kinds(body: dict[str, Any], node: FilterNode):
    """PRD-X3: each condition is the node that says all of it, its field by name, source and type, its value as the
    type reads it. Catches a day handed over as its own two ends, so that a time of that day is lost, an open range
    that would be compiled to "no condition", and a value left as the text the user sent."""
    kept = Recording()
    table_of(kept).fetch_sync(request(*NAMES, **body), Handle())
    found = squashed(kept.called('page')[0]['clause'])
    assert found == squashed(node)
    assert repr(found) == repr(squashed(node))  # `7 == Decimal(7)` and `1 == True`, and an adapter binds them apart


def listed(**options: Any) -> dict[str, Any]:
    return {'column_search': options}


def anywhere(field: SourceField, value: str) -> TextMatch:
    return TextMatch(field=field, value=value, where='any')


#: What the page's own searches are handed over as
SEARCHES: dict[str, tuple[dict[str, Any], FilterNode]] = {
    'every word in some column': (
        {'search': {'value': 'an !ro'}},
        And(nodes=(
            Or(nodes=tuple(anywhere(field, 'an') for field in FIELDS[:-1])),
            *(Not(node=anywhere(field, 'ro')) for field in FIELDS[:-1]),
        )),
    ),
    'a list and an empty entry': (
        listed(name={'multi_values': ['Ann', '']}),
        Or(nodes=(exactly(NAME, 'Ann', fold=True), Missing(field=NAME))),
    ),
    'the empty entry alone': (listed(age={'multi_values': ['']}), Missing(field=AGE)),
    'a list of days': (
        listed(born={'multi_values': ['2024-03-05', '2024-03-06']}),
        Or(nodes=(between(BORN, DAY, NEXT, ends='[)'), between(BORN, NEXT, date(2024, 3, 7), ends='[)'))),
    ),
    'a group beside a search': (
        {**listed(age={'multi_values': ['7']}),
         'searchBuilder': {'logic': 'OR', 'criteria': [
             {'origData': 'name', 'condition': 'null', 'value': []},
             {'origData': 'name', 'condition': 'starts', 'value': ['A']}]}},
        And(nodes=(exactly(AGE, 7),
                   Or(nodes=(Missing(field=NAME), TextMatch(field=NAME, value='A', where='start'))))),
    ),
}  # fmt: skip


@pytest.mark.parametrize(('body', 'node'), SEARCHES.values(), ids=SEARCHES)
def test_the_searches_of_a_page_are_joined_into_one_clause(body: dict[str, Any], node: FilterNode):
    """PRD-X3, PRD-X2: the global search, the column searches and the SearchBuilder tree are one clause, joined by AND,
    each keeping its own OR. Catches a list that loses its fold or its empty entry, and a filter that is compiled and
    then left out of the page."""
    kept = Recording()
    table_of(kept).fetch_sync(request(*NAMES, **body), Handle())
    assert squashed(kept.called('page')[0]['clause']) == squashed(node)


def encoded(text: str) -> str:
    return text[::-1]


EXACT: dict[str, tuple[Column, dict[str, Any], InList]] = {
    'fold_case=False': (Column('name', fold_case=False), criterion('name', '=', 'Ann'), exactly(NAME, 'Ann')),
    'a list on fold_case=False': (
        Column('name', fold_case=False), listed(name={'multi_values': ['Ann']}), exactly(NAME, 'Ann')),
    'a search_value hook': (Column('name', search_value=encoded), criterion('name', '=', 'Ann'), exactly(NAME, 'nnA')),
}  # fmt: skip


@pytest.mark.parametrize(('column', 'body', 'node'), EXACT.values(), ids=EXACT)
def test_a_column_that_folds_no_case_is_compared_as_it_is(column: Column, body: dict[str, Any], node: InList):
    """PRD-X3: `fold_case=False` and a `search_value` hook reach the adapter as a list that does not fold, a hook's
    value in place of the text. Catches an encoded value compared in any case, which finds another's rows."""
    kept = Recording()
    table_of(kept, columns=[Column('id', type='number'), column]).fetch_sync(request('name', **body), Handle())
    assert squashed(kept.called('page')[0]['clause']) == node


NODES: dict[str, tuple[type, dict[str, Any]]] = {
    'SourceField': (SourceField, {'name': 'n', 'source': 'n', 'type': 'string'}),
    'TextMatch': (TextMatch, {'field': NAME, 'value': 'x', 'where': 'any'}),
    'InList': (InList, {'field': NAME, 'values': ('x',), 'fold': False}),
    'RangeEnd': (RangeEnd, {'value': 1, 'included': True}),
    'Range': (Range, {'field': AGE, 'lower': RangeEnd(value=1, included=True), 'upper': None}),
    'Missing': (Missing, {'field': NAME}),
    'And': (And, {'nodes': (Missing(field=NAME),)}),
    'Or': (Or, {'nodes': (Missing(field=NAME),)}),
    'Not': (Not, {'node': Missing(field=NAME)}),
}


@pytest.mark.parametrize(('kind', 'fields'), NODES.values(), ids=NODES)
def test_a_node_is_made_with_keywords_and_never_changed(kind: type, fields: dict[str, Any]):
    """PRD-X3: a node takes no positional argument, so a later version can add a field, and is frozen, so an adapter
    cannot change the filter a later query is read under."""
    made = kind(**fields)
    with pytest.raises(TypeError):
        kind(*fields.values())
    with pytest.raises(FrozenInstanceError):
        setattr(made, next(iter(fields)), None)


def test_row_hooks_are_given_by_name_and_never_changed():
    """A table keeps the hooks it is given, so they cannot be changed under it; and each is named, so that one is never
    taken for another."""
    hooks = RowHooks(shape=dict)
    with pytest.raises(TypeError):
        RowHooks(dict)  # pyright: ignore[reportCallIssue]  # what the test sends
    with pytest.raises(FrozenInstanceError):
        hooks.shape = None  # pyright: ignore[reportAttributeAccessIssue]  # what the test does


#: Text that would be read as SQL, or as a pattern, where it is written into the statement
HOSTILE = ["x' OR '1'='1", '%', '_', '"', '?', "'; DROP TABLE people; --"]


@pytest.mark.parametrize('text', HOSTILE)
def test_a_value_is_bound_and_a_name_is_quoted(text: str):
    """PRD-X3: hostile text finds the one row that holds it, in a search, in `=`, in a list and in a scope, over a
    table and a field whose own names hold a quote. Catches a value or a name written into the query's text."""
    connection = sqlite3.connect(':memory:')
    connection.execute('CREATE TABLE "my ""table" (id INTEGER, "a ""b" TEXT)')
    connection.executemany('INSERT INTO "my ""table" VALUES (?, ?)', [(1, f'a{text}b'), (2, 'plain'), (3, text)])
    column = Column('name', field='a "b')
    adapter = SqliteAdapter('memory', 'my "table')
    table = AdapterTable(adapter, [Column('id', type='number'), column], unique_key='id', limited_by=())

    def found(**body: Any) -> list[object]:
        return [row['id'] for row in table.fetch_sync(request('id', 'name', **body), connection).data]

    assert found(**criterion('name', 'contains', text)) == [1, 3]
    assert found(**criterion('name', '=', text)) == [3]
    assert found(**listed(name={'multi_values': [text]})) == [3]
    own = AdapterTable(adapter, [Column('id', type='number')], unique_key='id', limited_by=[column])
    assert own.fetch_sync(request('id'), connection, scope=equals('name', text)).data == [{'id': 3}]
    connection.close()


# -- PRD-X4: the order and the rows ---


def order_by(*entries: tuple[int, str]) -> dict[str, Any]:
    return {'order': [{'column': column, 'dir': direction} for column, direction in entries]}


#: The requested entries over `id`, `name` and `age`, the unique key, and the order handed over
ORDERS: dict[str, tuple[dict[str, Any], Any, list[tuple[SourceField, bool]]]] = {
    'none': ({}, 'id', [(ID, False)]),
    'ascending': (order_by((1, 'asc')), 'id', [(NAME, False), (ID, False)]),
    'the key follows the first entry': (
        order_by((1, 'desc'), (2, 'asc')), 'id', [(NAME, True), (AGE, False), (ID, True)]),
    'by the key itself': (order_by((0, 'desc')), 'id', [(ID, True)]),
    'a key of two columns': (order_by((2, 'desc')), ['name', 'id'], [(AGE, True), (NAME, True), (ID, True)]),
}  # fmt: skip


@pytest.mark.parametrize(('body', 'key', 'entries'), ORDERS.values(), ids=ORDERS)
def test_the_order_ends_with_the_unique_key(body: dict[str, Any], key: Any, entries: list[tuple[SourceField, bool]]):
    """PRD-X4: the page is asked for in the request's order, then by every column of the key in the first entry's
    direction. Catches an order without the key, where rows of equal values change place between two pages, and a key
    that is always ascending."""
    kept = Recording()
    table_of(kept, unique_key=key).fetch_sync(request('id', 'name', 'age', **body), Handle())
    assert kept.called('page')[0]['order'] == [OrderEntry(field=field, descending=down) for field, down in entries]


@pytest.fixture
def people() -> Iterator[sqlite3.Connection]:
    connection = sqlite3.connect(':memory:')
    connection.execute(
        'CREATE TABLE people (id INTEGER PRIMARY KEY, name TEXT, town TEXT, age INTEGER, born TEXT, active INTEGER)'
    )
    rows = [
        (1, 'Ann', 'Rome', 31, '1990-05-01', 1),
        (2, 'bob', '', 7, '2024-03-05', 0),
        (3, 'ANN', None, None, None, None),
        (4, 'Cy', 'Bonn', 70, '9999-12-31', 1),
        (5, None, 'Rome', 7, '2024-03-06', 0),
    ]
    connection.executemany('INSERT INTO people VALUES (?, ?, ?, ?, ?, ?)', rows)
    yield connection
    connection.close()


@MODES
async def test_a_drivers_error_is_raised_as_it_came(people: sqlite3.Connection, mode: str):
    """PRD-X4: a query that fails raises the driver's own error (PRD-E8). Catches a failure of the server answered as
    an empty page or as the user's mistake."""
    adapter = SqliteAdapter('memory', 'people')
    table = AdapterTable(
        adapter if mode == 'sync' else AsyncSqliteAdapter(adapter), COLUMNS, unique_key='id', limited_by=()
    )
    people.execute('DROP TABLE people')
    with pytest.raises(sqlite3.OperationalError, match='no such table'):
        await fetch(table, request('id', search={'value': 'a'}), mode, people)


# -- an answer that cannot be right ---


@MODES
@pytest.mark.parametrize('length', [2, -1], ids=['a page', 'all rows'])
async def test_more_rows_than_were_asked_for_raise(mode: str, length: int):
    """PRD-X4: a page of more rows than its length raises, and one of as many is answered. Catches an adapter that drops
    the limit: it reads, and sends the browser, the whole table."""
    params = parse_request({'draw': 1, 'start': 0, 'length': length, 'columns': [{'data': 'id'}]}, max_length=10)
    row = dict.fromkeys(field.source for field in FIELDS)
    exact = Recording(rows=[row] * 2, total=2)
    assert len((await fetch(table_of(exact, mode), params, mode)).data) == 2
    with pytest.raises(Exception, match=r'[Aa]dapter'):
        await fetch(table_of(Recording(rows=[row] * 3, total=2), mode), params, mode)


class Miscounting(Recording):
    """An adapter whose count is `answer`, of the rows a filter leaves or of all."""

    def __init__(self, answer: Any, *, filtered: bool) -> None:
        super().__init__()
        self.answer, self.filtered = answer, filtered

    def count(self, handle: object, clause: FilterNode | None, *, limit: int | None) -> int:
        right = super().count(handle, clause, limit=limit)
        return self.answer if (clause is not None) == self.filtered else right


@MODES
@pytest.mark.parametrize('answer', [-1, None, 2.5, '3'], ids=repr)
@pytest.mark.parametrize('filtered', [True, False], ids=['recordsFiltered', 'recordsTotal'])
async def test_a_count_that_is_no_number_of_rows_raises_and_is_not_kept(mode: str, answer: Any, filtered: bool):
    """PRD-X1: a count below 0, or that is no whole number, raises as either count, and no cache keeps it. Catches the
    -1 or None by which a driver says that it does not know, shown as a number of rows, or as an error of the response
    that names no adapter."""
    kept, store = Miscounting(answer, filtered=filtered), Store()
    table = table_of(kept, mode, total_cache=store)
    with pytest.raises(Exception, match=r'[Aa]dapter'):
        await fetch(table, request('id', search={'value': 'a'}), mode)
    assert [total for total in store.totals.values() if total != 3] == []


@MODES
async def test_a_count_of_no_rows_is_answered(mode: str):
    """PRD-X1: 0 is a count. Catches a check by the count's truth."""
    answer = await fetch(table_of(Recording(total=0), mode), request('id', search={'value': 'a'}), mode)
    assert (answer.recordsTotal, answer.recordsFiltered) == (0, 0)


@MODES
async def test_more_values_than_the_limit_raise(mode: str):
    """PRD-X1: `values` with more entries than its `limit` raises; as many are listed (`CUT` above). Catches an adapter
    that reads every value of a field to list a few, which its author is never told."""
    kept = Recording(listed=ValueCounts(counts=[('a', 1), ('b', 1), ('c', 1)], truncated=True))
    with pytest.raises(Exception, match=r'[Aa]dapter'):
        await fetch(table_of(kept, mode, LISTED, max_options=2), request('id', 'name', **PANES), mode)


# -- PRD-X5: what an adapter does not know ---


@MODES
def test_a_name_in_supports_that_the_package_does_not_know_is_refused(mode: str):
    """PRD-X5: `supports` with an unknown name raises `SchemaError` that says the name, when the table is built.
    Catches a misspelled name, or one of a later version, that is passed over: its author believes the detail
    arrives."""
    kept = Recording()
    kept.supports = frozenset({'no_such_detail'})
    with pytest.raises(SchemaError, match='no_such_detail'):
        table_of(kept, mode)


def test_an_adapter_raises_for_a_kind_it_does_not_know():
    """PRD-X5: the adapter raises for a node of a later version, inside a group too. Catches a last branch that
    compiles an unknown kind to "no condition", which shows the rows the user excluded."""

    class Later:
        """A kind of filter this adapter was not written for."""

    unknown: Any = Later()
    for node in (unknown, Not(node=unknown), And(nodes=(Missing(field=NAME), unknown))):
        with pytest.raises(TypeError, match='Later'):
            SqliteAdapter('memory', 'people').compile(node)


class Failing(Recording):
    def compile(self, node: FilterNode) -> FilterNode:
        raise KeyError('a mistake of the adapter')


@MODES
async def test_another_error_of_compile_is_the_adapters_and_is_raised(mode: str):
    """PRD-X5, PRD-X6: only `RefusedValueError` is a user's mistake; anything else `compile` raises comes out as it is
    and nothing is sent. Catches a table that answers `invalid_filter` for an adapter's bug."""
    failing = Failing()
    with pytest.raises(KeyError, match='a mistake of the adapter'):
        await fetch(table_of(failing, mode), request('id', search={'value': 'a'}), mode)
    assert failing.calls == []


# -- PRD-X6: a value the database cannot hold ---

BEYOND = '9223372036854775808'
UNSAID = 'Zyx314159'


def before_1900(node: FilterNode) -> bool:
    return isinstance(node, Range) and isinstance(node.lower and node.lower.value, date) and bool(
        node.lower and str(node.lower.value) < '1900'
    )  # fmt: skip


def with_secret(node: FilterNode) -> bool:
    return UNSAID in repr(node)


class Forgetful(Recording):
    """An adapter whose `compile` ends without a `return` for one kind of node."""

    def __init__(self, kind: type) -> None:
        super().__init__()
        self.kind = kind

    def compile(self, node: FilterNode) -> Any:
        return None if isinstance(node, self.kind) else super().compile(node)


FORGOTTEN: dict[str, tuple[type, dict[str, Any]]] = {
    'the scope': (InList, {}),
    'a filter of the request': (TextMatch, criterion('name', 'starts', UNSAID)),
    'both together': (And, criterion('name', 'starts', UNSAID)),
}


@MODES
@pytest.mark.parametrize(('kind', 'body'), FORGOTTEN.values(), ids=FORGOTTEN)
async def test_a_clause_that_is_none_raises_before_anything_is_sent(mode: str, kind: type, body: dict[str, Any]):
    """PRD-X8, PRD-X1: `compile` that returns None for a filter raises, with no value in the message, and nothing is
    sent. Catches a forgotten `return`: None says "every row" to `page`, so each user is shown all of them."""
    kept = Forgetful(kind)
    table = table_of(kept, mode, limited_by=[Column('tenant')])
    with pytest.raises(Exception, match='None') as found:
        await fetch(table, request('id', 'name', **body), mode, scope=equals('tenant', 'Qwv-acme'))
    assert not any(value in str(found.value) for value in (UNSAID, 'Qwv-acme'))
    assert kept.calls == []


def test_a_clause_that_is_none_for_a_base_filter_raises_when_the_table_is_built():
    """PRD-X8: a base filter is compiled when the table is built, and None raises there. Catches a table that shows the
    rows its author left out."""
    with pytest.raises(Exception, match='None'):
        table_of(Forgetful(InList), base_filter=equals('name', 'Ann'))


class EmptyClause(Recording):
    """An adapter whose clause for a filter is an empty mapping, as a query with no condition is written in some."""

    def compile(self, node: FilterNode) -> Any:
        return {}


@MODES
async def test_a_clause_that_is_empty_and_not_none_is_sent_as_it_is(mode: str):
    """PRD-X1: only None is no clause. Catches a check by a clause's truth, which refuses a clause its adapter wrote."""
    kept = EmptyClause()
    await fetch(table_of(kept, mode), request('id', **criterion('name', 'starts', 'A')), mode)
    assert [given['clause'] for given in kept.called('page')] == [{}]


type RefusedCase = tuple[dict[str, Any], Callable[[FilterNode], bool], tuple[str, str], str]
#: A request whose value the adapter refuses, the code it is answered with and the column its text names
REFUSED: dict[str, RefusedCase] = {
    'a number': (criterion('age', '=', '314159'), lambda node: '314159' in repr(node),
                 ('invalid_number', 'age'), '314159'),
    'a day': (criterion('born', '>=', '1899-12-31'), before_1900, ('invalid_date', 'born'), '1899'),
    'a text': (criterion('city', 'contains', UNSAID), with_secret, ('invalid_filter', 'city'), UNSAID),
    'inside a negation': (criterion('name', '!=', UNSAID), with_secret, ('invalid_filter', 'name'), UNSAID),
    'in a list': (listed(name={'multi_values': ['a', UNSAID]}), with_secret, ('invalid_filter', 'name'), UNSAID),
}  # fmt: skip


@MODES
@pytest.mark.parametrize('case', REFUSED.values(), ids=REFUSED)
async def test_a_value_the_adapter_refuses_is_the_users_mistake(
    mode: str, case: RefusedCase, caplog: pytest.LogCaptureFixture
):
    """PRD-X6: `RefusedValueError` is answered with the code of the field's type and a text that names the column and
    says what it takes; neither the text nor a log line holds the value, and nothing is sent. Catches a refusal that is
    raised as a failure of the server, and one code for every type."""
    body, refuses, (code, column), value = case
    kept = Recording(refuses=refuses)
    with caplog.at_level(logging.DEBUG):
        answer = await fetch(table_of(kept, mode), request(*NAMES, **body), mode)
    assert (answer.errorCode, answer.data, answer.recordsTotal) == (code, [], 0)
    assert answer.error is not None
    assert f'"{column}"' in answer.error
    assert 'one of the values this source takes' in answer.error
    assert value not in answer.error + logged_text(caplog)
    assert kept.calls == []


class Narrow(Recording):
    """An adapter whose statement takes a few values in all, however they are spread over its filters."""

    def compile(self, node: FilterNode) -> FilterNode:
        lists = [each for each in leaves(node) if isinstance(each, InList)]
        if sum(len(each.values) for each in lists) > 3:
            raise RefusedValueError(lists[0].field, 'fewer values')
        return node


@MODES
async def test_lists_that_fit_alone_and_not_together_are_the_users_mistake(mode: str):
    """PRD-X6: two lists of two values each are refused only when joined, under the name of a field that may be the
    scope's; the answer is a code and nothing is sent. Catches that refusal raised as a failure of the server."""
    kept = Narrow()
    body: dict[str, Any] = {'searchPanes': {'name': ['a', 'b'], 'city': ['c', 'd']}}
    table = table_of(kept, mode, limited_by=[Column('tenant')])
    answer = await fetch(table, request(*NAMES, **body), mode, scope=equals('tenant', 'acme'))
    assert (answer.errorCode, kept.calls) == ('invalid_filter', [])
    assert answer.error is not None
    assert 'tenant' not in answer.error  # a field the user neither sees nor can change


def traced(page: Callable[..., Any]) -> Callable[..., Any]:
    """A decorator that adds a trace, or tries again, and is no ``async def`` itself."""

    @functools.wraps(page)
    def call(*args: Any, **options: Any) -> Any:
        return page(*args, **options)

    return call


class Hidden(AsyncRecording):
    page = traced(AsyncRecording.page)


class Marked(AsyncRecording):
    page = inspect.markcoroutinefunction(traced(AsyncRecording.page))


class Threaded(AsyncRecording):
    """An async `page` made of a sync one, which `functools.wraps` names."""

    @functools.wraps(Recording.page)
    async def page(self, *args: Any, **options: Any) -> Any:  # pyright: ignore[reportIncompatibleMethodOverride]
        return self.kept.page(*args, **options)


@pytest.mark.parametrize('kind', [Marked, Threaded])
async def test_an_async_adapter_in_a_decorator_is_an_async_one(kind: type[AsyncRecording]):
    """PRD-X2: `fetch` answers over it and `fetch_sync` raises. Catches an adapter judged by what a decorator wraps."""
    table = AdapterTable(kind(Recording()), COLUMNS, unique_key='id', limited_by=())
    assert (await table.fetch(request('id'), Handle())).data == []
    with pytest.raises(TypeError, match='async'):
        table.fetch_sync(request('id'), Handle())


async def test_a_decorator_that_hides_an_async_method_is_told_how_to_mark_it():
    """PRD-X2: neither call can answer over it, and both say what to write. Catches the coroutine read as the rows."""
    kept = Recording()
    table = AdapterTable(Hidden(kept), COLUMNS, unique_key='id', limited_by=())
    with pytest.raises(TypeError, match='markcoroutinefunction'):
        await table.fetch(request('id'), Handle())
    with pytest.raises(TypeError, match='markcoroutinefunction'):
        table.fetch_sync(request('id'), Handle())
    assert kept.calls == []


def test_two_columns_of_one_field_have_one_type():
    """PRD-X4: a row holds a field once, so two columns that read it as different types are refused, and of one type both
    show it. Catches one of the two shown with the other's type."""
    born = Column('born', type='date')
    with pytest.raises(SchemaError, match='"born" and "text"'):
        AdapterTable(Recording(), [ID_COLUMN, born, Column('text', field='born')], unique_key='id', limited_by=())
    twice = [ID_COLUMN, born, Column('again', field='born', type='date')]
    kept = Recording(rows=[{'id': 1, 'born': date(2024, 3, 5)}])
    shown = table_of(kept, columns=twice).fetch_sync(request('id'), Handle()).data
    assert shown == [{'id': 1, 'born': date(2024, 3, 5), 'again': date(2024, 3, 5)}]


@pytest.mark.parametrize('columns', [None, 'id', Column('id'), ['id']], ids=['None', 'a text', 'one column', 'names'])
@pytest.mark.parametrize('argument', ['columns', 'limited_by'])
def test_columns_and_limits_are_lists_of_columns(argument: str, columns: Any):
    """PRD-X2, PRD-X9: anything else raises, and None is not `()`. Catches a table whose author passed the setting of a limit
    that was not set, which then shows every user every row."""
    options: dict[str, Any] = {'columns': [ID_COLUMN], 'limited_by': (), argument: columns}
    with pytest.raises(TypeError, match=argument):
        AdapterTable(Recording(), unique_key='id', **options)


@MODES
async def test_a_hook_that_knows_no_value_finds_the_rows_without_one(mode: str):
    """PRD-X3, PRD-D14: a `search_value` hook that returns None, as `codes.get` does, asks for a missing value (`''`
    too, as every test for one, where SQL compares with NULL alone), and in a list for nothing, as on SQL. Catches None handed to an adapter as a value, which it can only fail on."""
    kept = Recording()
    hooked = Column('name', search_value={'one': 'ONE'}.get)
    table = table_of(kept, mode, columns=[ID_COLUMN, hooked])
    await fetch(table, request('id', 'name', column_search={'name': {'value': 'two'}}), mode)
    assert kept.called('page')[-1]['clause'] == Missing(field=NAME)
    for chosen, clause in (
        (['two', 'one'], InList(field=NAME, values=('ONE',), fold=False)),
        (['two'], And(nodes=(Missing(field=NAME), Not(node=Missing(field=NAME))))),
    ):
        await fetch(table, request('id', 'name', searchPanes={'name': chosen}), mode)
        assert kept.called('page')[-1]['clause'] == clause


def both(first: tuple[str, str, str], second: tuple[str, str, str]) -> dict[str, Any]:
    criteria = [
        {'origData': name, 'condition': condition, 'value': [value]} for name, condition, value in (first, second)
    ]
    return {'searchBuilder': {'logic': 'AND', 'criteria': criteria}}


#: Two mistakes in one request, and the code of the one PRD-E3 answers: the lower step, then the first read
FIRST: dict[str, tuple[dict[str, Any], str]] = {
    'an unreadable value beside a refused one': (
        {**listed(age={'multi_values': [BEYOND]}), **criterion('born', '=', 'soon')}, 'invalid_date'),
    'a refused value beside a column that is not there': (
        {**listed(age={'multi_values': [BEYOND]}), 'searchPanes': {'nope': ['x']}}, 'invalid_number'),
    'two refused values, a number first': (
        {**listed(age={'multi_values': [BEYOND]}), **criterion('born', '>=', '1800-01-01')}, 'invalid_number'),
    'two refused values, a day first': (
        {**listed(born={'multi_values': ['1800-01-01']}), **criterion('age', '=', BEYOND)}, 'invalid_date'),
}  # fmt: skip


@pytest.mark.parametrize(('body', 'code'), FIRST.values(), ids=FIRST)
def test_the_first_mistake_is_answered_whoever_found_it(body: dict[str, Any], code: str):
    """PRD-X6, PRD-X5: every filter is compiled, also when a mistake is known, and the adapter's refusal takes its
    place in PRD-E3's order. Catches a table that stops at the plan's mistakes, or at the adapter's first refusal, so
    that fixing one mistake answers with an earlier one."""
    kept = Recording(refuses=lambda node: BEYOND in repr(node) or before_1900(node))
    answer = table_of(kept).fetch_sync(request(*NAMES, **body), Handle())
    assert (answer.errorCode, kept.calls) == (code, [])


@MODES
async def test_the_sqlite_adapter_refuses_what_sqlite_cannot_take(people: sqlite3.Connection, mode: str):
    """PRD-X6: a number past 64 bits on a column of whole numbers is `invalid_number`, with the limits in the text, and
    a list longer than one statement takes is `invalid_filter`; the largest number and the longest list are answered.
    Catches `sqlite3`'s `OverflowError` in the query, and a limit that is off by one."""
    adapter = SqliteAdapter('memory', 'people', integers=['id', 'age'], most_values=2)
    table = AdapterTable(
        adapter if mode == 'sync' else AsyncSqliteAdapter(adapter), COLUMNS, unique_key='id', limited_by=()
    )
    sent: list[str] = []
    people.set_trace_callback(sent.append)
    past = await fetch(table, request(*NAMES, **criterion('age', '<', BEYOND)), mode, people)
    assert (past.errorCode, sent) == ('invalid_number', [])
    assert '9223372036854775807' in (past.error or '')
    long = await fetch(table, request(*NAMES, **listed(name={'multi_values': ['a', 'b', 'c']})), mode, people)
    assert (long.errorCode, sent) == ('invalid_filter', [])
    largest = await fetch(table, request(*NAMES, **criterion('age', '<=', str(2**63 - 1))), mode, people)
    assert [row['id'] for row in largest.data] == [1, 2, 4, 5]
    whole = await fetch(table, request(*NAMES, **listed(name={'multi_values': ['ann', 'cy']})), mode, people)
    assert [row['id'] for row in whole.data] == [1, 3, 4]


# -- PRD-X7: whose rows a cache keeps ---

SEARCHED = {'search': {'value': 'a'}, **PANES}


class Reads:
    """Requests that search and ask for a list, on one total cache and one options cache."""

    def __init__(self, mode: str) -> None:
        self.mode = mode
        self.caches = {'total_cache': TotalCache(60), 'options_cache': OptionsCache(60)}

    async def __call__(
        self, handle: object, *, source: str = 'people', namespace: str | None = None, **options: Any
    ) -> tuple[int, int]:
        """How often a request reads its total and its list, each 0 where a cache answers it."""
        kept = Recording(source)
        given = {'columns': LISTED, **self.caches, **options}
        await fetch(
            table_of(kept, self.mode, **given), request('id', 'name', **SEARCHED), self.mode, handle,
            cache_namespace=namespace,
        )  # fmt: skip
        return sum(given['clause'] is None for given in kept.called('count')), len(kept.called('values'))


@MODES
async def test_a_cache_is_shared_by_one_source_on_one_connection_or_one_namespace(mode: str):
    """PRD-X7, PRD-C15, PRD-C19: a second request on the same connection reads neither total nor list again, one on
    another connection reads both, and under one `cache_namespace` two connections share them. Catches caches that keep
    nothing, and one database's total shown for another's."""
    reads, first, second = Reads(mode), Handle(), Handle()
    assert await reads(first) == (1, 1)
    assert await reads(first) == (0, 0)
    assert await reads(second) == (1, 1)
    assert await reads(first, namespace='x') == (1, 1)
    assert await reads(second, namespace='x') == (0, 0)
    assert await reads(second, namespace='y') == (1, 1)


@MODES
async def test_two_sources_never_share_a_total_or_a_list(mode: str):
    """PRD-X7: with equal columns, one cache and one namespace, an adapter of another `source` reads its own total and
    list. Catches a key that leaves out `source`, which shows one team's total and values to another."""
    reads, handle = Reads(mode), Handle()
    for source in ('a.db people', 'b.db people', 'a.db'):
        assert await reads(handle, source=source, namespace='x') == (1, 1), source
    assert await reads(handle, source='a.db people', namespace='x') == (0, 0)


@MODES
@pytest.mark.parametrize('source', ['', ' ', '\t\n'], ids=repr)
def test_a_source_that_says_nothing_is_refused_when_the_table_is_built(mode: str, source: str):
    """PRD-X7: a blank `source` raises when the table is built, with a cache or without. Catches two adapters over
    different tables that both left it empty and are told each other's totals."""
    with pytest.raises(Exception, match='source'):
        table_of(Recording(source), mode)


def adapter_class(module: str) -> type[Recording]:
    """A class `Own` of ``module``, made anew by each call, as each process of a server makes it."""
    return type('Own', (Recording,), {'__module__': module, '__qualname__': 'Own'})


async def test_two_classes_of_adapters_never_share_a_total_or_a_list():
    """PRD-X7: with one `source`, cache and namespace, adapters of two classes each read their own total and list, also
    where the classes have one name in two modules; and the same class in another process shares them. Catches an adapter
    that shows other rows of the same table, and a key made of the class's identity, under which no process finds what
    another kept."""
    caches = {'total_cache': TotalCache(60), 'options_cache': OptionsCache(60)}

    async def reads(made: type[Recording]) -> tuple[int, int]:
        kept = made('people')
        await fetch(
            table_of(kept, columns=LISTED, **caches), request('id', 'name', **SEARCHED), 'sync', cache_namespace='x'
        )
        return sum(given['clause'] is None for given in kept.called('count')), len(kept.called('values'))

    assert await reads(Recording) == (1, 1)
    assert await reads(adapter_class('one')) == (1, 1)
    assert await reads(adapter_class('two')) == (1, 1)
    assert await reads(adapter_class('one')) == (0, 0)


OTHER_LIST: dict[str, dict[str, Any]] = {
    'another field under the same name': {
        'columns': [Column('id', type='number'), Column('name', field='town', options=True)]
    },
    'another type of the same field': {
        'columns': [Column('id', type='number'), Column('name', type='number', options=True)]
    },
    'another cap': {'max_options': 5},
}


@pytest.mark.parametrize('options', OTHER_LIST.values(), ids=OTHER_LIST)
async def test_a_kept_list_belongs_to_what_it_was_read_with(options: dict[str, Any]):
    """PRD-X7, PRD-C19: two tables of one source whose listed columns differ share the total and not the list. Catches
    a list kept by the column's name alone."""
    reads, handle = Reads('sync'), Handle()
    await reads(handle)
    assert await reads(handle, **options) == (0, 1)


CACHES: dict[str, Callable[[], dict[str, Any]]] = {
    'totals': lambda: {'total_cache': Store()},
    'lists': lambda: {'options_cache': OptionsCache(60)},
}


@MODES
@pytest.mark.parametrize('caches', CACHES.values(), ids=CACHES)
async def test_a_connection_without_an_identity_needs_a_namespace_to_be_cached(
    mode: str, caches: Callable[[], dict[str, Any]]
):
    """PRD-X7: with a cache, a connection Python can hold no weak reference to raises `TypeError` that names
    `cache_namespace` before anything is sent; with a namespace, or without a cache, it is answered. Catches a cache
    that silently keeps nothing, and one keyed by an `id` that the next connection takes over."""
    kept, handle = Recording(), object()  # `object()` takes no weak reference, as a `sqlite3.Connection` takes none
    cached = table_of(kept, mode, LISTED, **caches())
    with pytest.raises(TypeError, match='cache_namespace'):
        await fetch(cached, request('id', 'name'), mode, handle)
    assert kept.calls == []
    assert (await fetch(cached, request('id', 'name'), mode, handle, cache_namespace='x')).recordsTotal == 3
    assert (await fetch(table_of(kept, mode, LISTED), request('id', 'name'), mode, handle)).recordsTotal == 3


@pytest.mark.parametrize(('namespace', 'raised'), [(7, TypeError), (' ', ValueError)])
def test_a_namespace_that_names_nothing_is_refused(namespace: Any, raised: type[Exception]):
    """PRD-X7, PRD-C15: a `cache_namespace` that is no text, or blank, raises before anything is sent. Catches two apps
    that share a total under the same empty name."""
    kept = Recording()
    with pytest.raises(raised, match='cache_namespace'):
        table_of(kept, total_cache=TotalCache(60)).fetch_sync(request('id'), Handle(), cache_namespace=namespace)
    assert kept.calls == []
