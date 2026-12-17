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
from datatables_backend import parse_request
from datatables_backend.mongodb import MongoTable

from .conftest import MONGODB_DATABASE
from .conftest import MONGODB_URL
from .conftest import mongodb_live
from .conftest import server_examples
from .reference_evaluator import Declared
from .reference_evaluator import Engine
from .reference_evaluator import evaluate
from .test_reference_properties import PANE_SELECTABLE
from .test_reference_properties import STRINGS
from .test_reference_properties import TYPED_EXAMPLES
from .test_reference_properties import answer_of
from .test_reference_properties import cases
from .test_reference_properties import counting_requests
from .test_reference_properties import engine_for
from .test_reference_properties import events
from .test_reference_properties import extension_options_find_their_rows
from .test_reference_properties import extension_selection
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
    """A cell as the document holds it: a day as a datetime at UTC midnight, a decimal as a Decimal128."""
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


def table_of(decl: tuple[Declared, ...]) -> MongoTable:
    """The declaration as an adopter of the documents above writes it: a string column with no type, a decimal one a
    number."""
    columns: list[Column] = []
    for name, kind, searchable, orderable in decl:
        declared = None if kind == 'string' else 'number' if kind == 'decimal' else kind
        columns.append(Column(name, type=declared, searchable=searchable, orderable=orderable))
    return MongoTable(COLLECTION, columns, unique_key='id')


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
