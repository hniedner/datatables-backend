"""The MongoDB backend against the reference evaluator (PRD-M1, SPEC-M1.14): the requests and rows of
`tests/test_reference_properties.py`, answered by `fetch_sync` and by `fetch` on a live server and by
`tests/reference_evaluator.py` under `engine_for('mongodb', ...)`. Both answers must equal the evaluator's; the leg is
compared with the evaluator only, never with another backend.

Runs only when DTB_MONGODB_URL names a server; otherwise the test is skipped, and the reason shows in the summary,
unless DTB_REQUIRE_MONGODB=1 (the CI job), which makes a missing URL an error (`mongodb_live` in `tests/conftest.py`).

The collection `dtb_test_oracle` of the database `dtb_test` is this module's own: dropped first and at the end. Its
documents hold the property's columns as an adopter would store them: `id` and `n` as ints (int64), `s` and `t` as
strings, `d` as a date at UTC midnight, `b` as a boolean and `m` as a Decimal128, so the evaluator compares `m`
exactly (`numeric='exact'`). A NULL cell is a field the document does not hold. Each example replaces the documents.

Columns of several values (PRD-D24, #489, #493) have a property of their own: the same cases with one to four of `s`,
`t`, `n` and `d` declared `many=True`, their cells arrays, scalars, `[]` or missing; the evaluator reads them as
lists, and the lists of each such column, SearchPanes' totals and counts, ColumnControl's and SearchBuilder's values,
are compared with its `option_list` too. Its `n` holds whole numbers only, as an int, a double or a Decimal128: a
double and a Decimal128 of one fraction in one document are pinned by `tests/test_mongodb_live.py`.

PRD-O6, the order of text: MongoDB's simple collation. The leg measures it once, with a plain `find` sorted on `s` over
the documents of `STRINGS`, not through the library, and passes that order to the evaluator; it is not asserted.
"""

import asyncio
from collections.abc import Iterator
from dataclasses import dataclass
from dataclasses import field
from datetime import date
from datetime import datetime
from decimal import Decimal
from typing import Any

from bson import Decimal128
from hypothesis import event
from hypothesis import given
from hypothesis import strategies as st
from pymongo import AsyncMongoClient
from pymongo import MongoClient
import pytest

from datatables_backend import Column
from datatables_backend import DTParams
from datatables_backend import DTResponse
from datatables_backend import parse_request
from datatables_backend.mongodb import MongoTable

from .conftest import MONGODB_DATABASE
from .conftest import MONGODB_URL
from .conftest import chance
from .conftest import mongodb_live
from .conftest import server_examples
from .reference_evaluator import Answer
from .reference_evaluator import Beside
from .reference_evaluator import Declared
from .reference_evaluator import Engine
from .reference_evaluator import Kind
from .reference_evaluator import Refusal
from .reference_evaluator import evaluate
from .reference_evaluator import matched
from .reference_evaluator import option_list
from .test_reference_properties import DATES
from .test_reference_properties import NUMBERS
from .test_reference_properties import PANE_SELECTABLE
from .test_reference_properties import RANGED
from .test_reference_properties import STRINGS
from .test_reference_properties import TYPED_EXAMPLES
from .test_reference_properties import Listing
from .test_reference_properties import answer_of
from .test_reference_properties import beside_of
from .test_reference_properties import cases
from .test_reference_properties import cleared
from .test_reference_properties import counting_requests
from .test_reference_properties import engine_for
from .test_reference_properties import events
from .test_reference_properties import extension_options_find_their_rows
from .test_reference_properties import extension_selection
from .test_reference_properties import joined
from .test_reference_properties import listed
from .test_reference_properties import listed_request
from .test_reference_properties import listings
from .test_reference_properties import options_find_their_counts
from .test_reference_properties import options_find_their_totals
from .test_reference_properties import pinned
from .test_reference_properties import selected_instead

pytestmark = mongodb_live()

COLLECTION = 'dtb_test_oracle'  # owned by this module: dropped on every run
#: The examples of the property on this leg under the `ci` profile
SERVER_EXAMPLES = 300


@dataclass
class Leg:
    """The server, through the sync and the async client, and the evaluator's reading of it."""

    client: MongoClient[dict[str, Any]]
    async_client: AsyncMongoClient[dict[str, Any]]
    #: The one event loop of the module: the async client's connections belong to the loop they were opened in
    runner: asyncio.Runner
    reading: Engine = field(default_factory=Engine)  # set by the fixture once the order of text is measured

    @property
    def database(self) -> Any:
        return self.client[MONGODB_DATABASE]

    @property
    def async_database(self) -> Any:
        return self.async_client[MONGODB_DATABASE]


def stored(value: Any) -> Any:
    """A cell as the document holds it: a day as a datetime at UTC midnight, a decimal as a Decimal128, a list (a
    field of several values) element by element."""
    if isinstance(value, list):
        return [stored(element) for element in value]  # pyright: ignore[reportUnknownVariableType]
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day)
    if isinstance(value, Decimal):
        return Decimal128(value)
    return value


def load(leg: Leg, rows: list[dict[str, Any]]) -> None:
    """The collection's documents replaced by ``rows``; a NULL cell is left out of its document."""
    collection = leg.database[COLLECTION]
    collection.delete_many({})
    documents = [{name: stored(value) for name, value in row.items() if value is not None} for row in rows]
    if documents:
        collection.insert_many(documents)


def text_ranks(leg: Leg) -> dict[str, int]:
    """PRD-O6 as MongoDB sorts a string: the documents of `STRINGS` sorted on `s` by a plain `find`, and each value's
    rank in that order (MongoDB's simple collation ties no two distinct strings)."""
    load(leg, [{'id': key, 's': value} for key, value in enumerate(STRINGS, 1)])
    found = [document['s'] for document in leg.database[COLLECTION].find({}, sort=[('s', 1)])]
    assert sorted(found) == sorted(STRINGS), 'the sort did not return every value of STRINGS'
    return {value: rank for rank, value in enumerate(found, 1)}


@pytest.fixture(scope='module')
def leg() -> Iterator[Leg]:
    client: MongoClient[dict[str, Any]] = MongoClient(MONGODB_URL)
    try:
        client[MONGODB_DATABASE].drop_collection(COLLECTION)
        runner = asyncio.Runner()
        try:

            async def opened() -> AsyncMongoClient[dict[str, Any]]:
                return AsyncMongoClient(MONGODB_URL)

            leg = Leg(client, runner.run(opened()), runner)
            try:
                leg.reading = engine_for('mongodb', text_ranks(leg).__getitem__)
                yield leg
            finally:
                runner.run(leg.async_client.close())
        finally:
            runner.close()
            client[MONGODB_DATABASE].drop_collection(COLLECTION)
    finally:
        client.close()


def table_of(decl: tuple[Declared, ...], bound: int | None = None) -> MongoTable:
    """The declaration as an adopter of the documents above writes it: a string column with no type, a decimal one a
    number; ``bound`` its `max_filtered_count` (PRD-C20)."""
    columns: list[Column] = []
    for name, kind, searchable, orderable in decl:
        declared = None if kind == 'string' else 'number' if kind == 'decimal' else kind
        columns.append(Column(name, type=declared, searchable=searchable, orderable=orderable))
    return MongoTable(COLLECTION, columns, unique_key='id', max_filtered_count=bound)


@server_examples(SERVER_EXAMPLES)
@given(cases())
@pinned(TYPED_EXAMPLES)
def test_the_mongodb_backend_answers_as_the_reference_evaluator(
    leg: Leg, case: tuple[list[dict[str, Any]], Any, dict[str, Any]]
):
    """SPEC-M1.14: the rows, their order and both counts, or the error code, of `fetch_sync` and of `fetch` over the
    same documents equal the evaluator's reading of MongoDB. Catches a rule of PRD section 4.3 to 4.6 where the backend
    and the requirements part on a real server, through either client: a filter, a number type or an order MongoDB
    reads otherwise than the recording tests assume."""
    rows, decl, body = case
    params = parse_request(body)
    expected = evaluate(decl, rows, params, engine=leg.reading)
    for name in events(rows, decl, body, expected, leg.reading):
        event(name)
    table = table_of(decl)
    load(leg, rows)
    synced = answer_of(table.fetch_sync(params, leg.database))
    assert synced == expected, '`fetch_sync` and the reference evaluator answer differently'
    fetched = answer_of(leg.runner.run(table.fetch(params, leg.async_database)))
    assert fetched == expected, '`fetch` and the reference evaluator answer differently'


@pytest.mark.xfail(
    strict=True,
    raises=TypeError,
    reason='#550: MongoTable.fetch and fetch_sync take no ranked list yet (PRD-F48, PRD-O9)',
)
@server_examples(SERVER_EXAMPLES)
@given(cases(), listings(ranked_only=True))
def test_the_mongodb_backend_answers_a_ranked_list_as_the_reference_evaluator(
    leg: Leg, case: tuple[list[dict[str, Any]], Any, dict[str, Any]], listing: Listing
):
    """PRD-F48, PRD-O9, PRD-C20: the property above with the app's ranked list beside each request, and a bound now
    and then, as `tests/test_reference_properties.py` draws them: the rows, their order and both counts of `fetch_sync`
    and of `fetch` equal the evaluator's. Catches a list MongoDB's query reads otherwise (an `$in` on the key that
    misses, a filter it replaces), a ranking in either read path that differs from the list's order, and a bound the
    list escapes."""
    rows, decl, body = case
    _, params = listed_request(decl, body, listing)
    expected = evaluate(decl, rows, params, leg.reading, beside_of(listing))
    table = table_of(decl, listing.bound)
    load(leg, rows)
    synced = answer_of(table.fetch_sync(params, leg.database, **listed(listing)))
    assert synced == expected, '`fetch_sync` and the reference evaluator answer differently'
    fetched = answer_of(leg.runner.run(table.fetch(params, leg.async_database, **listed(listing))))
    assert fetched == expected, '`fetch` and the reference evaluator answer differently'


# -- columns of several values (PRD-D24, #489, #493) ---

#: The columns of the property that may hold several values: the two string columns, the integer one and the date one.
#: `id` is the key; `b` and `m` stay single
SEVERAL = ('s', 't', 'n', 'd')
#: The elements a column of several values draws beside its own cell: its values, null, and on `n` whole numbers
#: stored as a double or a Decimal128, which a list merges with the int of that value (SPEC-M1.11)
ELEMENTS: dict[str, list[Any]] = {
    's': [*STRINGS, None],
    't': [*STRINGS, None],
    'n': [*NUMBERS, 7.0, Decimal(7), 0.0, Decimal(-7), 70.0, None],
    'd': [*DATES, None],
}
#: The modes of SearchPanes' counts: equal to the totals, and the two read under the request's filters (PRD-R8)
PANE_MODES: list[dict[str, bool]] = [{}, {'cascade': True}, {'viewTotal': True}]


@st.composite
def several(draw: st.DrawFn, name: str, cell: Any) -> Any:
    """A cell of the column ``name`` of several values, from the cell the property drew: mostly an array that holds it
    beside up to three more elements, now and then one of them twice; else the cell as a scalar, `[]` or a missing
    field."""
    form = draw(st.sampled_from(['array', 'array', 'array', 'scalar', 'empty', 'missing']))
    if form != 'array':
        return {'scalar': cell, 'empty': [], 'missing': None}[form]
    elements = [*([] if cell is None else [cell]), *draw(st.lists(st.sampled_from(ELEMENTS[name]), max_size=3))]
    if elements and draw(chance(3)):
        elements.append(draw(st.sampled_from(elements)))
    return elements


@st.composite
def several_cases(draw: st.DrawFn) -> tuple[list[dict[str, Any]], tuple[Declared, ...], dict[str, Any], frozenset[str]]:
    """The property's case with one to four of `SEVERAL` declared `many=True`: their cells from `several`, the columns
    unorderable (`orderable=True` raises `SchemaError` on one, PRD-D24) and no order entry on them, and SearchPanes'
    options in one of `PANE_MODES`."""
    rows, drawn, body = draw(cases())
    names: frozenset[str] = frozenset(draw(st.lists(st.sampled_from(SEVERAL), min_size=1, max_size=4, unique=True)))
    for row in rows:
        for name in sorted(names):
            row[name] = draw(several(name, row[name]))
    decl: tuple[Declared, ...] = tuple(
        (name, kind, searchable, orderable and name not in names) for name, kind, searchable, orderable in drawn
    )
    datas = [column['data'] if isinstance(column['data'], str) else None for column in body['columns']]
    body['order'] = [entry for entry in body['order'] if datas[entry['column']] not in names]
    body['searchPanes_options'] = {'viewCount': True, **draw(st.sampled_from(PANE_MODES))}
    if draw(st.booleans()):
        aimed(draw, rows, body, draw(st.sampled_from(sorted(names))))
    return rows, decl, body, names


def aimed(draw: st.DrawFn, rows: list[dict[str, Any]], body: dict[str, Any], name: str) -> None:
    """A criterion on the column ``name`` of several values that only PRD-D24's reading of an array answers right, with
    no other filter half the time: on a string column `null`, `!null`, `=`, `!=` or `!contains`, which `[]`, `['']`
    and `['', 'a']` tell apart from a test of each element; on `n` or `d` a range, or a day, that a row's two elements
    straddle with none of them within it (`[1, 10]` is not between 4 and 6). The random draw reaches such a request in
    too few examples to catch a range met by two elements, or "empty" as `$in` of the empty values (measured with the
    two mutants: 300 examples passed)."""
    if draw(st.booleans()):
        cleared(body)
    if name in RANGED:
        pool = RANGED[name]
        low = draw(st.integers(1, len(pool) - 2))
        high = draw(st.integers(low, len(pool) - 2))
        if rows:
            draw(st.sampled_from(rows))[name] = [pool[low - 1], pool[high + 1]]
        condition = draw(st.sampled_from(['between', '!between', *(['='] if name == 'd' else [])]))
        values = [str(pool[low]), str(pool[high])] if condition != '=' else [str(pool[low])]
    else:
        condition = draw(st.sampled_from(['null', '!null', '=', '!=', '!contains']))
        values = [] if condition.endswith('null') else [draw(st.sampled_from(['a', 'red', 'A', 'b a']))]
    joined(body, {'origData': name, 'data': name, 'condition': condition, 'value': values})


def listed_of(decl: tuple[Declared, ...], names: frozenset[str]) -> dict[str, Kind]:
    """The columns of several values `several_table` lists, with their kinds: a searchable string or number one."""
    return {
        name: kind
        for name, kind, searchable, _ in decl
        if name in names and searchable and kind in ('string', 'number')
    }


def several_table(decl: tuple[Declared, ...], names: frozenset[str]) -> MongoTable:
    """`table_of`'s table with the columns ``names`` declared `many=True`, those `listed_of` names `options=True`, and
    SearchBuilder's lists on."""
    listed = listed_of(decl, names)
    columns = [
        Column(
            name,
            type=None if kind == 'string' else 'number' if kind == 'decimal' else kind,
            searchable=searchable,
            orderable=orderable,
            many=name in names,
            options=name in listed,
        )
        for name, kind, searchable, orderable in decl
    ]
    return MongoTable(COLLECTION, columns, unique_key='id', searchbuilder_options=True)


def lists_of(response: DTResponse) -> dict[str, dict[str, list[Any]]]:
    """The lists an answer carries: SearchPanes' as `(value, total, count)`, ColumnControl's and SearchBuilder's as
    their values."""
    panes = response.searchPanes.options if response.searchPanes is not None else {}
    builder = response.searchBuilder.options if response.searchBuilder is not None else {}
    return {
        'searchPanes': {
            key: [(entry.value, entry.total, entry.count) for entry in entries] for key, entries in panes.items()
        },
        'columnControl': {
            key: [option.value for option in entries] for key, entries in (response.columnControl or {}).items()
        },
        'searchBuilder': {key: [option.value for option in entries] for key, entries in builder.items()},
    }


def expected_lists(
    case: tuple[list[dict[str, Any]], tuple[Declared, ...], DTParams, frozenset[str]], reading: Engine, refused: bool
) -> dict[str, dict[str, list[Any]]]:
    """PRD-R8, PRD-D24, #493 as the evaluator reads them: each listed column the request names, by its `data`, has
    its entries over every row (`option_list`); ColumnControl's are their values, the empty one as `''`; a refused
    answer carries those only. Else SearchPanes' entries with their totals and, in the cascade and view-total modes,
    each count over the rows the request keeps (`matched`), 0 for a value none of them holds; SearchBuilder's are the
    values without the empty entry."""
    rows, decl, params, names = case
    listed = listed_of(decl, names)
    keys = [key for key in dict.fromkeys(column.data for column in params.columns) if key in listed]
    totals = {key: option_list(listed[key], key, rows, reading) for key in keys}
    controls = {key: ['' if value is None else value for value, _ in entries] for key, entries in totals.items()}
    if refused:
        return {'searchPanes': {}, 'columnControl': controls, 'searchBuilder': {}}
    modes = params.searchPanes_options
    kept = matched(decl, rows, params, reading, Beside(many=names)) if modes is not None and modes.counted else None
    assert not isinstance(kept, Refusal)
    panes: dict[str, list[Any]] = {}
    for key, entries in totals.items():
        counts = dict(option_list(listed[key], key, kept, reading)) if kept is not None else dict(entries)
        panes[key] = [(value, total, counts.get(value, 0)) for value, total in entries]
    builder = {key: [value for value, _ in entries if value is not None] for key, entries in totals.items()}
    return {'searchPanes': panes, 'columnControl': controls, 'searchBuilder': builder}


@server_examples(SERVER_EXAMPLES)
@given(several_cases())
def test_columns_of_several_values_answer_and_list_as_the_reference_evaluator(
    leg: Leg, case: tuple[list[dict[str, Any]], tuple[Declared, ...], dict[str, Any], frozenset[str]]
):
    """SPEC-D24.17: PRD-D24, PRD-R8, #489, #493: with columns of several values, whose cells are arrays (with duplicate and empty
    elements, numbers of three types), scalars, `[]` and missing fields, the rows, their order and both counts, or the
    error code, of `fetch_sync` and of `fetch` equal the evaluator's, and so do the lists of every listed column:
    SearchPanes' totals, each a value's documents counted once, and its counts under the request's filters,
    ColumnControl's and SearchBuilder's values. Catches a filter that reads an array otherwise than PRD-D24 (a range met
    by two elements, a negation of each element, an empty test of each element), a list that leaves out arrays, counts
    each element or each empty element, and counts read without the request's filters."""
    rows, decl, body, names = case
    params = parse_request(body)
    expected = evaluate(decl, rows, params, leg.reading, Beside(many=names))
    wanted = expected_lists((rows, decl, params, names), leg.reading, refused=isinstance(expected, Refusal))
    if isinstance(expected, Answer):
        panes = wanted['searchPanes'].values()
        if any(sum(total for _, total, _ in entries) > len(rows) for entries in panes):
            event('several: the totals of a list add up to more than the rows')
        if any(count not in (0, total) for entries in panes for _, total, count in entries):
            event('several: a count under the filters is neither 0 nor its total')
    table = several_table(decl, names)
    load(leg, rows)
    synced = table.fetch_sync(params, leg.database)
    assert (answer_of(synced), lists_of(synced)) == (expected, wanted), '`fetch_sync` and the evaluator part'
    fetched = leg.runner.run(table.fetch(params, leg.async_database))
    assert (answer_of(fetched), lists_of(fetched)) == (expected, wanted), '`fetch` and the evaluator part'


PANE_COLUMNS = [
    Column('id', type='number'),
    Column('s', options=True),
    Column('n', type='number', options=True),
    Column('b', type='boolean', options=True),
]
PANE_TABLE = MongoTable(COLLECTION, PANE_COLUMNS, unique_key='id')
PANE_BUILDER_TABLE = MongoTable(COLLECTION, PANE_COLUMNS, unique_key='id', searchbuilder_options=True)
#: `''`, a blank and a missing field (one empty option: PRD-F47), values that differ only by case or by a trailing
#: space, and markup
PANE_STRINGS = ['', ' ', 'a', 'a ', 'A', 'red', 'Red', 'RED', 'reddish', '<b>&', 'x_y', '5" pipe']
#: Whole numbers as an int, a double and a Decimal128, which list as one entry each (SPEC-M1.11)
PANE_NUMBERS = [-7, 0, 7, 7.0, Decimal128('7'), 17, 70.0, Decimal128('-7')]


@st.composite
def pane_rows(draw: st.DrawFn) -> list[dict[str, Any]]:
    count = draw(st.integers(min_value=0, max_value=8))
    cells = {
        's': st.none() | st.sampled_from(PANE_STRINGS),
        'n': st.none() | st.sampled_from(PANE_NUMBERS),
        'b': st.none() | st.booleans(),
    }
    return [{'id': key, **{name: draw(cell) for name, cell in cells.items()}} for key in range(1, count + 1)]


def pane_request(**body: Any) -> Any:
    columns = [{'data': name, 'searchable': True, 'orderable': True} for name in ('id', 's', 'n', 'b')]
    return parse_request({'draw': 1, 'start': 0, 'length': 10, 'columns': columns, **body})


@server_examples(100)
@given(pane_rows())
def test_every_listed_option_finds_exactly_its_total_on_mongodb(leg: Leg, rows: list[dict[str, Any]]):
    """SPEC-M1.11 on the server: for every entry, selecting its `value` (None for the empty entry) answers
    `recordsFiltered` equal to its `total`, and the totals add up to `recordsTotal`. Catches a group and a selection
    that compare differently: an int, a double and a Decimal128 of one number listed apart, a `''` group beside the
    empty entry."""
    load(leg, rows)
    answer = PANE_TABLE.fetch_sync(pane_request(searchPanes_options={'viewCount': True}), leg.database)
    options_find_their_totals(
        answer,
        len(rows),
        ('s', 'n', 'b'),
        lambda name, value: PANE_TABLE.fetch_sync(pane_request(searchPanes={name: [value]}), leg.database),
    )


@server_examples(100)
@given(pane_rows(), counting_requests({name: PANE_SELECTABLE[name] for name in ('s', 'n', 'b')}))
def test_every_count_finds_its_rows_when_its_pane_selects_it_on_mongodb(
    leg: Leg, rows: list[dict[str, Any]], body: dict[str, Any]
):
    """SPEC-M1.12 on the server: the counts and the selection agree, for the pane changed last and every pane without a
    selection. Catches counts that are not the whole request without the last pane's selection. `fetch` answers the
    same counts as `fetch_sync`."""
    load(leg, rows)
    answer = PANE_TABLE.fetch_sync(pane_request(**body), leg.database)
    options_find_their_counts(
        answer,
        body,
        lambda name, value: PANE_TABLE.fetch_sync(pane_request(**selected_instead(body, name, value)), leg.database),
    )
    fetched = leg.runner.run(PANE_TABLE.fetch(pane_request(**body), leg.async_database))
    assert fetched.searchPanes == answer.searchPanes


@server_examples(100)
@given(pane_rows())
def test_every_column_control_and_searchbuilder_option_finds_its_rows_on_mongodb(leg: Leg, rows: list[dict[str, Any]]):
    """SPEC-M1.11 on the server: each value sent back through ColumnControl's list or SearchBuilder's `=` finds its
    documents. Catches a `''` group listed beside the empty entry and a number one extension reads otherwise."""
    load(leg, rows)
    names = ('id', 's', 'n', 'b')
    answer = PANE_BUILDER_TABLE.fetch_sync(pane_request(searchPanes_options={'viewCount': True}), leg.database)
    extension_options_find_their_rows(
        answer,
        lambda name, value, extension: PANE_BUILDER_TABLE.fetch_sync(
            parse_request(extension_selection(names, name, value, extension)), leg.database
        ),
    )
