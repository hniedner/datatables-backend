"""Search by meaning on SQLite through the sqlite-vec extension, through the public API (PRD-D25, PRD-F49, PRD-C21,
PRD-O10, #640, decision 030).

The app loads the extension on each connection (decision 030, point 6): the fixture `sqlite_vec` (tests/conftest.py)
adds the sync listener to a pysqlite engine and the `run_async` one to an aiosqlite engine on the same file, and records
every statement either sends, with its parameters and its compiled form. On a Python whose sqlite3 cannot load an
extension each test skips, saying so; nothing else skips. The vector column `embedding` is a BLOB of float32 values
(`blob`), declared `LargeBinary` as an app declares a BLOB; each test creates `dtb_test_vec_items` in its own file in
raw SQL, so a stored value can be any of SQLite's types. The expected rows come from the reference evaluator's
`pgvector_distance` over small whole numbers (sqlite-vec computes in float32 as pgvector does, and its order of these
rows is the evaluator's, ties included: checked by hand against `vec_distance_cosine` and `vec_distance_l2`), or from
plain arithmetic where the coordinates are larger. What stays refused on SQLite, the full-text fusion and child
vectors (#642) and DjangoTable (#640's "Not here"), is pinned here too; a database without vectors is
tests/test_sql_vector.py's.

A refusal is asserted on what `raised` returns, never with `pytest.raises`, so an answer where the library should
raise fails by an `AssertionError` that shows what came instead. A setup a test leans on is asserted first with
`precondition`.
"""

from collections.abc import Sequence
import logging
import math
import re
import struct
from typing import Any

import pytest
from sqlalchemy import Boolean
from sqlalchemy import Column as SQLColumn
from sqlalchemy import Integer
from sqlalchemy import LargeBinary
from sqlalchemy import MetaData
from sqlalchemy import String
from sqlalchemy import Table
from sqlalchemy import create_engine
from sqlalchemy import func
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.orm import Session

from datatables_backend import Column
from datatables_backend import DTParams
from datatables_backend import DTResponse
from datatables_backend import FullTextSearch
from datatables_backend import SchemaError
from datatables_backend import VectorSearch
from datatables_backend.sqlalchemy import ChildVectors
from datatables_backend.sqlalchemy import SQLTable

from .conftest import VecEngines
from .conftest import nearest
from .conftest import request
from .reference_evaluator import Distance
from .reference_evaluator import pgvector_distance
from .test_sql import ids
from .test_sql_vector import UNSHOWN
from .test_sql_vector import precondition
from .test_sql_vector import raised
from .test_sql_vector import raised_async

#: The table of the tests: a key, a label, a team, a flag and the vector column, a BLOB of 3 float32 values
CREATE = (
    'CREATE TABLE dtb_test_vec_items (id INTEGER PRIMARY KEY, label TEXT, team TEXT, active BOOLEAN, embedding BLOB)'
)
INSERT = 'INSERT INTO dtb_test_vec_items (id, label, team, active, embedding) VALUES (?, ?, ?, ?, ?)'
#: The same table without its vector column
CREATE_UNVECTORED = 'CREATE TABLE dtb_test_vec_items (id INTEGER PRIMARY KEY, label TEXT, team TEXT, active BOOLEAN)'

vectors = Table(
    'dtb_test_vec_items',
    MetaData(),
    SQLColumn('id', Integer, primary_key=True, autoincrement=False),
    SQLColumn('label', String(20)),
    SQLColumn('team', String(10)),
    SQLColumn('active', Boolean),
    SQLColumn('embedding', LargeBinary),
)
COLUMNS = [Column('id'), Column('label'), Column('team')]
NAMES = ('id', 'label', 'team')

type Stored = tuple[int, str, str, bool | None, object]


def blob(vector: Sequence[float]) -> bytes:
    """A vector as sqlite-vec reads it from a BLOB: its float32 values in the machine's byte order."""
    return struct.pack(f'{len(vector)}f', *vector)


def row(key: int, team: str, vector: object, *, active: bool = True, label: str | None = None) -> Stored:
    """A row of `dtb_test_vec_items`: a list is stored as its BLOB (`blob`), any other value as it is."""
    stored = blob(vector) if isinstance(vector, list) else vector
    return key, label or f'item {key}', team, active, stored


def stored(engines: VecEngines, rows: Sequence[Stored], *, create: str = CREATE) -> None:
    """``rows`` in a new `dtb_test_vec_items`, through the sync engine; what that sent is forgotten."""
    with engines.engine.begin() as connection:
        connection.exec_driver_sql(create)
        if rows:
            connection.exec_driver_sql(INSERT, list(rows))
    engines.sent.clear()


def searching(**options: Any) -> SQLTable:
    """`vectors` declaring its vector column `embedding` of 3 dimensions with ``options`` (PRD-D25)."""
    return SQLTable(vectors, COLUMNS, vector_search=VectorSearch('embedding', 3, **options))


async def answered(table: SQLTable, engines: VecEngines, params: DTParams, **keywords: Any) -> list[DTResponse]:
    """The answers of `fetch_sync` and `fetch` to ``params`` with ``keywords``, each on a session of its own."""
    with Session(engines.engine) as session:
        synced = table.fetch_sync(params, session, **keywords)
    async with AsyncSession(engines.async_engine) as async_session:
        fetched = await table.fetch(params, async_session, **keywords)
    return [synced, fetched]


async def refused(table: SQLTable, engines: VecEngines, params: DTParams, **keywords: Any) -> list[Exception | None]:
    """What `fetch_sync` and `fetch` raise for ``params`` with ``keywords`` (None for an answer)."""
    with Session(engines.engine) as session:
        synced = raised(lambda: table.fetch_sync(params, session, **keywords))
    async with AsyncSession(engines.async_engine) as async_session:
        fetched = await raised_async(lambda: table.fetch(params, async_session, **keywords))
    return [synced, fetched]


async def checked(table: SQLTable, engines: VecEngines) -> list[object]:
    """What `check_vector_search_sync` and `check_vector_search` return, or what they raise."""
    with Session(engines.engine) as session:
        try:
            synced: object = table.check_vector_search_sync(session)
        except Exception as error:  # the outcome, asserted by the caller
            synced = error
    async with AsyncSession(engines.async_engine) as async_session:
        try:
            fetched: object = await table.check_vector_search(async_session)
        except Exception as error:  # the outcome, asserted by the caller
            fetched = error
    return [synced, fetched]


QUERY = [4, 1, 0]
#: The rows every filter of the first test keeps, by key: whole numbers whose distances to `QUERY` are all different
#: but for 3 and 6 (one vector), under cosine and under l2 (1 and 7 tie under l2 too)
KEPT = {
    1: [1, 0, 0],
    2: [0, 1, 0],
    3: [3, 1, 1],
    4: [-1, 2, 2],
    5: [2, 2, 0],
    6: [3, 1, 1],
    7: [1, 1, 1],
    8: [4, 2, 0],
    9: [0, 0, 2],
}


def label_of(key: int) -> str:
    """A label whose order is neither the keys' nor the distances'."""
    return f'item {(key * 5) % 9}'


#: `KEPT` in `crimson` and active, and three rows at the query itself (distance 0), each left out by one filter: 10 by
#: the base filter (inactive), 11 by the scope, 12 by the request's filter (`blue`)
NEAR_ROWS = [
    *(row(key, 'crimson', vector, label=label_of(key)) for key, vector in KEPT.items()),
    row(10, 'crimson', QUERY, active=False),
    row(11, 'crimson', QUERY),
    row(12, 'blue', QUERY),
]
CRIMSON = {'team': {'value': 'crimson'}}


def nearest_of(rows: dict[int, list[int]], distance: Distance, top_k: int) -> list[int]:
    """The keys of the ``top_k`` rows of ``rows`` nearest to `QUERY`, a tie by the key (PRD-O10), skipping a row whose
    distance is no number (PRD-F49)."""
    reckoned = {key: pgvector_distance(distance, vector, QUERY) for key, vector in rows.items()}
    return sorted((key for key, value in reckoned.items() if value is not None), key=lambda key: (reckoned[key], key))[
        :top_k
    ]


@pytest.mark.parametrize('distance', ['cosine', 'l2'])
async def test_a_query_vector_answers_the_top_k_nearest_rows_under_every_filter_paged_and_ordered_within_them(
    sqlite_vec: VecEngines, distance: Distance
):
    """PRD-D25, PRD-F49, PRD-O10, PRD-F31: on SQLite with sqlite-vec, `fetch_sync` and `fetch` with a query vector
    answer the `top_k` (4) rows nearest to it of those the base filter, the scope and the request's filter leave, by
    the declared distance (cosine, l2), nearest first and a tie by the key (3 and 6); `recordsTotal` is the rows under
    the base filter and the scope (10), `recordsFiltered` the rows kept (4); `start` and `length` walk the draw, and a
    client's order sorts the draw's rows (by label) and then cuts its window. Each filter leaves out a row at the query
    itself, which would rank first. Catches the dialect's refusal kept (today's `SchemaError`), any filter dropped from
    the draw or applied after it, the other distance computed, a tie broken otherwise, the page cut from the whole
    table instead of the draw, and a client's order that sorts every row the filters leave."""
    table = SQLTable(
        vectors,
        COLUMNS,
        base_filter=vectors.c.active.is_(True),
        vector_search=VectorSearch('embedding', 3, distance=distance, top_k=4),
    )
    stored(sqlite_vec, NEAR_ROWS)
    drawn = nearest_of(KEPT, distance, 4)
    precondition({3, 6} <= set(drawn), f'the draw {drawn} holds no tie')
    by_label = sorted(drawn, key=label_of)
    label_order = [{'column': 1, 'dir': 'asc'}]
    cases = [
        ('the whole draw', request(*NAMES, column_search=CRIMSON), drawn),
        ('its first page of 2', request(*NAMES, column_search=CRIMSON, length=2), drawn[:2]),
        ('its second page of 2', request(*NAMES, column_search=CRIMSON, start=2, length=2), drawn[2:]),
        ('ordered by label', request(*NAMES, column_search=CRIMSON, order=label_order), by_label),
        (
            'ordered by label from 1, 2 rows',
            request(*NAMES, column_search=CRIMSON, order=label_order, start=1, length=2),
            by_label[1:3],
        ),
    ]
    for case, params, expected in cases:
        for response in await answered(table, sqlite_vec, params, scope=vectors.c.id != 11, **nearest(QUERY)):
            assert (ids(response), response.recordsTotal, response.recordsFiltered) == (expected, 10, 4), case


@pytest.mark.parametrize(
    ('distance', 'undistanced'),
    [
        pytest.param('cosine', [0, 0, 0], id='a zero vector under cosine'),
        pytest.param('l2', [math.nan, 1, 0], id='a NaN element under l2'),
    ],
)
async def test_a_row_without_a_vector_or_a_distance_takes_no_part_so_the_answer_holds_fewer_than_top_k(
    sqlite_vec: VecEngines, distance: Distance, undistanced: list[float]
):
    """PRD-F49 (decision 030, point 2): a row whose vector is NULL, and one whose distance comes back NULL (a zero vector
    under cosine, a NaN element under l2), take no part: of seven rows, the two usable ones are answered, nearest first,
    though `top_k` is 3, and `recordsFiltered` is 2, through `fetch_sync` and `fetch`. The three rows without a
    distance outnumber `top_k`'s room beside the two, and they and the NULL vectors have the lowest keys. Catches a
    NULL vector left in the draw (one aborts the statement), a NULL distance sorted first, as an ascending `ORDER BY`
    sorts it in SQLite, where it takes the draw's places from the usable rows, and one kept as a row of the answer and
    counted in `recordsFiltered`."""
    usable = {7: [1, 0, 0], 8: [4, 2, 0]}
    rows = [
        row(1, 'crimson', None),
        row(2, 'crimson', undistanced),
        row(3, 'crimson', None),
        row(4, 'crimson', undistanced),
        row(5, 'crimson', undistanced),
        *(row(key, 'crimson', vector) for key, vector in usable.items()),
    ]
    stored(sqlite_vec, rows)
    table = searching(distance=distance, top_k=3)
    for response in await answered(table, sqlite_vec, request(*NAMES), **nearest(QUERY)):
        assert (ids(response), response.recordsFiltered) == (nearest_of(usable, distance, 3), 2)


#: The crimson rows of `NEAR_ROWS`, which no base filter or scope narrows in the tests below
CRIMSON_ROWS = {**KEPT, 10: QUERY, 11: QUERY}
#: Whether a statement counts
COUNT = re.compile(r'\bcount\(', re.IGNORECASE)


@pytest.mark.parametrize('max_exact_rows', [3, 4, 50_000])
async def test_max_exact_rows_changes_nothing_on_sqlite_and_no_count_runs_beside_the_total(
    sqlite_vec: VecEngines, max_exact_rows: int
):
    """PRD-C21 on SQLite (decision 030, point 1): every answer is exact, so `max_exact_rows` at `top_k` (3), above it
    and far above the 11 matching rows answers the rows `None` answers, the exact nearest ones, through `fetch_sync`
    and `fetch`, and each request sends three statements: the total, the draw and the page, so no count of the rows
    with a vector runs before the draw. Catches the bound honoured as on PostgreSQL (the count, then a draw an index
    would serve, here a short or a refused answer), and a count that decides nothing sent on every request."""
    stored(sqlite_vec, NEAR_ROWS)
    expected = nearest_of(CRIMSON_ROWS, 'cosine', 3)
    params = request(*NAMES, column_search=CRIMSON)
    for response in await answered(searching(top_k=3), sqlite_vec, params, **nearest(QUERY)):
        assert ids(response) == expected
    bounded = searching(top_k=3, max_exact_rows=max_exact_rows)
    with Session(sqlite_vec.engine) as session:
        session.connection()  # a first connection learns the dialect, which is no statement of the request
        sqlite_vec.sent.clear()
        synced = bounded.fetch_sync(params, session, **nearest(QUERY))
        sent_sync = sqlite_vec.statements()
    async with AsyncSession(sqlite_vec.async_engine) as async_session:
        await async_session.connection()
        sqlite_vec.sent.clear()
        fetched = await bounded.fetch(params, async_session, **nearest(QUERY))
        sent_async = sqlite_vec.statements()
    for response, sent in ((synced, sent_sync), (fetched, sent_async)):
        assert ids(response) == expected
        assert (len(sent), len([each for each in sent if COUNT.search(each)])) == (3, 1), sent


@pytest.mark.parametrize(
    ('options', 'named'),
    [
        pytest.param({'extension_schema': 'extensions'}, ('extension_schema',), id='extension_schema'),
        pytest.param({'vector_type': 'halfvec'}, ('vector_type', 'halfvec'), id="vector_type='halfvec'"),
        pytest.param({'distance': 'inner_product'}, ('distance', 'inner_product'), id="distance='inner_product'"),
    ],
)
async def test_a_pgvector_option_or_inner_product_raises_on_sqlite_before_any_statement_naming_it(
    sqlite_vec: VecEngines, options: dict[str, Any], named: tuple[str, ...]
):
    """PRD-D25 on SQLite (decision 030, points 1 and 5): `extension_schema` and `vector_type='halfvec'`, pgvector's
    features, and `inner_product`, which sqlite-vec lacks, raise `SchemaError` naming the option before any statement,
    from `fetch_sync` and `fetch` with a query vector and from `check_vector_search_sync` and `check_vector_search`
    (the dialect is unknown when the table is built), and the same table answers a request without a query vector.
    Catches an option ignored (a halfvec column read as float32, the cosine distance answered for inner_product), a
    refusal left to the database, a refusal that names no option, and the declaration refused for a request that
    needs no vector."""
    stored(sqlite_vec, NEAR_ROWS)
    table = searching(**options)
    params = request(*NAMES)
    outcomes = [*await refused(table, sqlite_vec, params, **nearest(QUERY)), *await checked(table, sqlite_vec)]
    for outcome in outcomes:
        assert isinstance(outcome, SchemaError), repr(outcome)
        assert [name for name in named if name not in str(outcome)] == [], str(outcome)
    assert sqlite_vec.statements() == []
    for response in await answered(table, sqlite_vec, params):
        assert ids(response) == list(range(1, 11))


#: Stored values that are no vector of 3 dimensions (decision 030, "Values that are no vector")
MALFORMED = [
    pytest.param(blob([1, 2]), id='a BLOB of 2 dimensions'),
    pytest.param(b'\x00' * 5, id='a BLOB whose length is no multiple of 4'),
    pytest.param(b'', id='an empty BLOB'),
    pytest.param(7, id='an INTEGER'),
    pytest.param(1.5, id='a REAL'),
    pytest.param('no vector', id='a text that is no JSON array'),
    pytest.param('[1, 2]', id='a JSON text of 2 dimensions'),
]


@pytest.mark.parametrize('value', MALFORMED)
async def test_a_stored_value_that_is_no_vector_of_the_declared_length_raises_the_databases_error_where_kept(
    sqlite_vec: VecEngines, value: object
):
    """PRD-F49 on SQLite (decision 030, point 3): a stored value that is no vector of the declared dimensions (another
    length, a BLOB no float32 vector fills, an empty one, a number, a text that is no JSON array or is one of another
    length) is the app's data mistake: a request whose filters keep its row raises the database's own error,
    unwrapped, from `fetch_sync` and `fetch`, and one whose filters leave it out is answered. Catches the row dropped
    (which hides the mistake), the error wrapped by its text in one of the library's (the extension is pre-1.0), and a
    request refused for a row its filters leave out."""
    stored(sqlite_vec, [row(1, 'blue', [1, 0, 0]), row(2, 'blue', [4, 2, 0]), row(3, 'crimson', value)])
    table = searching()
    for error in await refused(table, sqlite_vec, request(*NAMES, column_search=CRIMSON), **nearest(QUERY)):
        assert isinstance(error, OperationalError), repr(error)
    blue = request(*NAMES, column_search={'team': {'value': 'blue'}})
    for response in await answered(table, sqlite_vec, blue, **nearest(QUERY)):
        assert ids(response) == nearest_of({1: [1, 0, 0], 2: [4, 2, 0]}, 'cosine', 2)


#: Keys no message or log line may name: those of the malformed rows below
MALFORMED_KEYS = range(4201, 4214)
#: 13 stored values that are no BLOB of 12 bytes (`MALFORMED`'s kinds, and JSON texts of 3 dimensions, which
#: sqlite-vec reads but the column, a BLOB, should not hold, one of them 12 characters long, so only its type tells it
#: apart), 4 of them in rows the base filter leaves out
MALFORMED_ROWS = [
    row(key, 'crimson', value, active=key % 3 != 0)
    for key, value in zip(
        MALFORMED_KEYS,
        [blob([1, 2]), blob([1, 2, 3, 4]), b'\x00' * 5, b'\x00' * 13, b'', 7, 1.5, 'no vector', 'abc', '[1, 2]',
         '[1.0,2.0,30]', '[0, 1, 0]', 0],
        strict=True,
    )
]  # fmt: skip


async def test_the_check_counts_every_stored_value_that_is_no_vector_over_the_whole_table_and_names_no_key(
    sqlite_vec: VecEngines, caplog: pytest.LogCaptureFixture
):
    """PRD-D25 on SQLite (decision 030, point 3): `check_vector_search_sync` and `check_vector_search` return True for
    a table whose every vector is a BLOB of `dimensions` float32 values or NULL, and once 13 values that are not (texts
    included, a JSON text of the right length too) are added, 4 of them in rows the base filter leaves out, raise
    `SchemaError` with their count over the whole table, the vector column and the condition that finds them, naming
    no key in the message or a log line. Catches a sample read instead of the table (one row aborts every request that
    keeps it), the count taken under the base filter, NULL counted, a JSON text of the right length passed, and a key
    named."""
    caplog.set_level(logging.DEBUG, logger='datatables_backend')
    rows = [row(1, 'blue', [1, 0, 0]), row(2, 'blue', None), row(3, 'crimson', [4, 2, 0]), row(4, 'blue', None)]
    stored(sqlite_vec, rows)
    table = SQLTable(
        vectors, COLUMNS, base_filter=vectors.c.active.is_(True), vector_search=VectorSearch('embedding', 3)
    )
    assert await checked(table, sqlite_vec) == [True, True]
    with sqlite_vec.engine.begin() as connection:
        connection.exec_driver_sql(INSERT, MALFORMED_ROWS)
    for outcome in await checked(table, sqlite_vec):
        assert isinstance(outcome, SchemaError), repr(outcome)
        message = str(outcome)
        assert re.search(r'(?<![\d.])13(?![\d.])', message), message
        assert [each for each in ('embedding', 'length(') if each not in message] == [], message
        assert [key for key in MALFORMED_KEYS if str(key) in message] == [], message
    library = [
        record.getMessage() + repr(vars(record)) for record in caplog.records if record.name.startswith('datatables')
    ]
    assert [key for key in MALFORMED_KEYS if str(key) in ' '.join(library)] == []


@pytest.mark.parametrize(
    ('loaded', 'create', 'named'),
    [
        pytest.param(False, CREATE, ('sqlite-vec',), id='the extension not loaded on the connection'),
        pytest.param(True, CREATE_UNVECTORED, ('embedding',), id='no vector column'),
    ],
)
async def test_the_check_reports_an_extension_that_is_not_loaded_and_a_missing_vector_column(
    sqlite_vec: VecEngines, loaded: bool, create: str, named: tuple[str, ...]
):
    """PRD-D25 on SQLite (decision 030, point 6): `check_vector_search_sync` and `check_vector_search` raise
    `SchemaError` naming sqlite-vec on a connection that has not loaded it (`vec_version()` fails), and naming the
    vector column where the table lacks it; each would fail every request with the database's own error. Catches a
    check that reads only the table on SQLite and passes where every request fails (`no such function`)."""
    stored(sqlite_vec, [row(1, 'blue', [1, 0, 0])] if create == CREATE else [], create=create)
    engines = sqlite_vec
    if not loaded:
        engines = VecEngines(
            create_engine(f'sqlite:///{sqlite_vec.path}'),
            create_async_engine(f'sqlite+aiosqlite:///{sqlite_vec.path}'),
            sqlite_vec.path,
        )
    try:
        outcomes = await checked(searching(), engines)
    finally:
        if not loaded:
            engines.engine.dispose()
            await engines.async_engine.dispose()
    precondition(len(outcomes) == 2, f'the checks gave {outcomes}')
    for outcome in outcomes:
        assert isinstance(outcome, SchemaError), repr(outcome)
        assert [name for name in named if name not in str(outcome)] == [], str(outcome)


#: 1,200 rows whose vectors' l2 distances to the origin are 1 to 1,200, each once and in no order of the keys (37 is a
#: unit modulo the prime 1201), so a draw of 1,000 leaves 200 rows out across the keys
SPREAD = {key: (37 * key) % 1201 for key in range(1, 1201)}


async def test_the_page_reads_a_draw_of_1000_keys_back_in_its_order_and_under_a_client_order(sqlite_vec: VecEngines):
    """PRD-F49, PRD-D25 (decision 030, point 10): `top_k` 1,000 on SQLite draws 1,000 keys, and the page reads them
    all back, nearest first (`length` 1,000), through `fetch_sync` and `fetch`; under a client's order (by key,
    descending) the page reads every key of the draw and cuts its window (from 5, 10 rows) from them. Catches a page
    bound to `ranked`'s 256 keys, a statement SQLite refuses for its number of parameters, and a window cut from the
    whole table under an order."""
    stored(sqlite_vec, [row(key, 'crimson', [value, 0, 0]) for key, value in SPREAD.items()])
    table = searching(distance='l2', top_k=1000)
    drawn = sorted(SPREAD, key=lambda key: SPREAD[key])[:1000]
    for response in await answered(table, sqlite_vec, request(*NAMES, length=1000), **nearest([0, 0, 0])):
        assert (ids(response), response.recordsFiltered) == (drawn, 1000)
    ordered = request(*NAMES, order=[{'column': 0, 'dir': 'desc'}], start=5, length=10)
    for response in await answered(table, sqlite_vec, ordered, **nearest([0, 0, 0])):
        assert (ids(response), response.recordsFiltered) == (sorted(drawn, reverse=True)[5:15], 1000)


#: Teams of 2, 5 and 9 rows, whose draws under `top_k` 20 hold that many keys
TEAM_SIZES = {'red': 2, 'blue': 5, 'green': 9}


@pytest.mark.parametrize(
    'order', [pytest.param(None, id="in the draw's order"), pytest.param('label', id="under a client's order")]
)
async def test_draws_of_different_lengths_read_their_page_through_one_compiled_statement(
    sqlite_vec: VecEngines, order: str | None
):
    """PRD-C17, PRD-F49 (decision 030, point 10): three requests of one shape whose draws hold 2, 5 and 9 keys each send
    their page through the same compiled statement of the library's cache and the same SQL text, in the draw's order
    (the window's keys) and under a client's order (every key of the draw). Catches a page whose statement holds a
    parameter per key, which compiles and keeps one statement for each length of a draw, up to 1,000 of them for one
    table, and keys written into the SQL text (`literal_execute`), one text, and one statement SQLite prepares, for
    each length."""
    keys = iter(range(1, 17))
    stored(
        sqlite_vec,
        [row(next(keys), team, [1, place, 0]) for team, size in TEAM_SIZES.items() for place in range(size)],
    )
    table = searching(top_k=20)
    ordering: dict[str, Any] = {} if order is None else {'order': [{'column': 1, 'dir': 'asc'}]}
    compiled: list[object] = []
    texts: list[str] = []
    with Session(sqlite_vec.engine) as session:
        for team, size in TEAM_SIZES.items():
            sqlite_vec.sent.clear()
            response = table.fetch_sync(
                request(*NAMES, column_search={'team': {'value': team}}, **ordering), session, **nearest(QUERY)
            )
            precondition(len(ids(response)) == size, f'{team} answered {ids(response)}')
            page, _, statement = sqlite_vec.sent[-1]
            precondition('label' in page, f'the last statement is no page: {page}')
            compiled.append(statement)
            texts.append(page)
    assert [each is compiled[0] for each in compiled] == [True, True, True]
    assert [each == texts[0] for each in texts] == [True, True, True], texts


#: A query vector and a search value no statement, message or log line may hold (PRD-F49, decision 030, point 3): each
#: element's first digits, which its float32 form and any rendering of it share
UNSAID_VECTOR = [0.123456789, 0.987654321, 0.456789123]
UNSAID = ('0.1234', '0.9876', '0.4567', 'qz7')


async def test_the_query_vector_is_bound_and_no_statement_message_or_log_line_holds_it_or_a_search_value(
    sqlite_vec: VecEngines, caplog: pytest.LogCaptureFixture
):
    """PRD-F49, PRD-A6 on SQLite (decision 030, points 3 and 4): through `fetch_sync` and `fetch`, a query vector and a
    search value (`qz7`, which every label holds) are bound: no statement's text holds either, and the draw binds the
    vector as its float32 BLOB; no log line of the library holds either, at DEBUG, nor does any message it answers or
    raises: a user's mistake beside the vector (a control character), and the refusal of `vector_type='halfvec'` and
    of `extension_schema`. The requests are answered (the rows are found). Catches the vector or the value rendered
    into the SQL (as a JSON text or a literal), the vector bound as text, and either quoted by a log line or a message.
    It cannot see a log line or message of a path it does not run, nor the database's own error, which carries the
    bound parameters unless the engine sets `hide_parameters=True` (decision 030, point 3)."""
    caplog.set_level(logging.DEBUG, logger='datatables_backend')
    rows = [row(key, 'crimson', [key * 0.25, 1.5, -0.75], label=f'qz7 item {key}') for key in range(1, 6)]
    stored(sqlite_vec, rows)
    table = searching(top_k=3)
    searched = request(*NAMES, search={'value': 'qz7', 'regex': False})
    messages: list[str] = []
    for response in await answered(table, sqlite_vec, searched, **nearest(UNSAID_VECTOR)):
        assert len(ids(response)) == 3
    mistaken = request(*NAMES, search={'value': 'qz7\x01', 'regex': False})
    for response in await answered(table, sqlite_vec, mistaken, **nearest(UNSAID_VECTOR)):
        precondition(response.errorCode == 'invalid_character', f'answered {response.errorCode}')
        messages.append(str(response.error))
    for options in ({'vector_type': 'halfvec'}, {'extension_schema': 'extensions'}):
        outcomes = await refused(searching(**options), sqlite_vec, searched, **nearest(UNSAID_VECTOR))
        precondition(all(isinstance(each, SchemaError) for each in outcomes), f'{options}: {outcomes}')
        messages += [str(each) for each in outcomes]
    statements = sqlite_vec.statements()
    assert [(needle, each) for each in statements for needle in UNSAID if needle in each] == []
    draws = [parameters for statement, parameters, _ in sqlite_vec.sent if 'vec_distance_' in statement]
    precondition(len(draws) == 2, f'{len(draws)} statements computed a distance')
    assert [blob(UNSAID_VECTOR) in tuple(parameters) for parameters in draws] == [True, True]
    logged = ' '.join(
        record.getMessage() + repr(vars(record)) for record in caplog.records if record.name.startswith('datatables')
    )
    assert [needle for needle in UNSAID if needle in logged] == []
    assert [(needle, each) for each in messages for needle in UNSAID if needle in each] == []


def instr(text: Any) -> tuple[Any, Any]:
    """A full-text query SQLite runs: a row matches where its label holds the text, nearer its start scoring higher."""
    position = func.instr(vectors.c.label, text)
    return position > 0, -position


#: The child table of child vectors (PRD-D26), never created: a refusal after a statement fails as its missing table
chunks = Table(
    'dtb_test_vec_chunks',
    MetaData(),
    SQLColumn('id', Integer, primary_key=True, autoincrement=False),
    SQLColumn('parent_id', Integer),
    SQLColumn('embedding', LargeBinary),
)


@pytest.mark.parametrize(
    ('table', 'keywords'),
    [
        pytest.param(
            lambda: SQLTable(
                vectors, COLUMNS, vector_search=VectorSearch('embedding', 3), full_text_search=FullTextSearch(instr)
            ),
            lambda: {**nearest(QUERY), 'query_text': UNSHOWN},
            id='a query text beside the vector',
        ),
        pytest.param(
            lambda: SQLTable(
                vectors,
                COLUMNS,
                vector_search=VectorSearch('embedding', 3),
                child_vectors=ChildVectors(chunks, 'parent_id'),
            ),
            lambda: nearest(QUERY),
            id='child vectors',
        ),
    ],
)
async def test_the_full_text_fusion_and_child_vectors_stay_refused_on_sqlite_before_any_statement(
    sqlite_vec: VecEngines, table: Any, keywords: Any
):
    """PRD-F50, PRD-D26, PRD-D25 (#642 builds them on SQLite): on SQLite with sqlite-vec loaded, a query text beside
    the vector and child vectors keep today's refusal, `SchemaError` before any
    statement through `fetch_sync` and `fetch`, naming PostgreSQL, where they run, and never the text; the table's
    own vector column is answered (the tests above). Catches the PostgreSQL statements of the fusion or of child
    vectors sent to SQLite, where they fail as the database's error or answer without a word of what they left out."""
    stored(sqlite_vec, NEAR_ROWS)
    with Session(sqlite_vec.engine) as session:
        synced = raised(lambda: table().fetch_sync(request(*NAMES), session, **keywords()))
    async with AsyncSession(sqlite_vec.async_engine) as async_session:
        fetched = await raised_async(lambda: table().fetch(request(*NAMES), async_session, **keywords()))
    for error in (synced, fetched):
        assert isinstance(error, SchemaError), repr(error)
        assert 'PostgreSQL' in str(error), str(error)
        assert UNSHOWN not in str(error), str(error)
    assert sqlite_vec.statements() == []


async def test_a_table_declaring_full_text_search_answers_a_query_vector_alone_on_sqlite(sqlite_vec: VecEngines):
    """PRD-D25, PRD-F50 (decision 030, point 1: one declaration serves PostgreSQL and SQLite): a table that declares
    `full_text_search` for PostgreSQL answers a query vector without a query text on SQLite with the rows the same
    table without the declaration answers, through `fetch_sync` and `fetch`; only a query text beside it is refused
    (the test above). Catches the declaration refused on SQLite though the request needs no text ranking, which would
    make an app's PostgreSQL table unusable in its SQLite tests."""
    stored(sqlite_vec, NEAR_ROWS)
    declared = SQLTable(
        vectors, COLUMNS, vector_search=VectorSearch('embedding', 3, top_k=4), full_text_search=FullTextSearch(instr)
    )
    params = request(*NAMES, column_search=CRIMSON)
    for response in await answered(declared, sqlite_vec, params, **nearest(QUERY)):
        assert ids(response) == nearest_of(CRIMSON_ROWS, 'cosine', 4)


async def test_a_djangotable_on_sqlite_keeps_refusing_a_query_vector_before_any_statement(django_configured: None):
    """PRD-D25 (#640's "Not here": Django has no vector field for SQLite): `DjangoTable`'s `fetch_sync` and `fetch` on a
    QuerySet of Django's alias `memory_one`, SQLite in memory, holding no table, raise `SchemaError` naming PostgreSQL
    for a query vector. Catches SQLTable's new SQLite path reached through DjangoTable, which would send the draw (and
    fail here as the database's missing table)."""
    from asgiref.sync import sync_to_async
    from django.db import connections

    from datatables_backend.django import DjangoTable
    from tests.djangoapp.models import VecItem

    rows = VecItem.objects.using('memory_one').all()
    try:  # Django keeps a connection per thread: the one sync_to_async's thread opens is closed at the end
        table = await sync_to_async(lambda: DjangoTable(VecItem, COLUMNS, vector_search=VectorSearch('v', 3)))()
        synced = await sync_to_async(
            lambda: raised(lambda: table.fetch_sync(request(*NAMES), rows, **nearest(QUERY)))
        )()
        fetched = await raised_async(lambda: table.fetch(request(*NAMES), rows, **nearest(QUERY)))
    finally:
        await sync_to_async(connections.close_all)()
    for error in (synced, fetched):
        assert isinstance(error, SchemaError), repr(error)
        assert 'PostgreSQL' in str(error), str(error)


@pytest.mark.parametrize(
    ('declared', 'keywords', 'error'),
    [
        pytest.param(False, {'query_vector': [1.0, 2.0, 3.0]}, TypeError, id='a table without vector_search'),
        pytest.param(True, {'query_vector': [1.0, 2.0]}, ValueError, id='another length'),
        pytest.param(True, {'query_vector': [math.nan, 1.0, 2.0]}, ValueError, id='a NaN element'),
        pytest.param(True, {'query_vector': [1.0, 2.0, 3.0], 'ranked': [1]}, TypeError, id='ranked beside it'),
    ],
)
async def test_a_djangotables_apps_mistake_with_a_query_vector_raises_before_its_sqlite_refusal(
    django_configured: None, declared: bool, keywords: dict[str, Any], error: type[Exception]
):
    """PRD-D25, PRD-F49: on SQLite (Django's alias `memory_one`, holding no table), `DjangoTable`'s `fetch_sync` and
    `fetch` raise the app's mistake with a query vector (no `vector_search`, another length, a NaN element, `ranked`
    beside it) as `TypeError` or `ValueError`, before the `SchemaError` that refuses SQLite, so that an app's own tests
    on SQLite find them, as SQLTable's do. Catches the SQLite refusal checked before the vector (#674's review)."""
    from asgiref.sync import sync_to_async
    from django.db import connections

    from datatables_backend.django import DjangoTable
    from tests.djangoapp.models import VecItem

    rows = VecItem.objects.using('memory_one').all()
    search = VectorSearch('v', 3) if declared else None
    try:  # Django keeps a connection per thread: the one sync_to_async's thread opens is closed at the end
        table = await sync_to_async(lambda: DjangoTable(VecItem, COLUMNS, vector_search=search))()
        synced = await sync_to_async(lambda: raised(lambda: table.fetch_sync(request(*NAMES), rows, **keywords)))()
        fetched = await raised_async(lambda: table.fetch(request(*NAMES), rows, **keywords))
    finally:
        await sync_to_async(connections.close_all)()
    for each in (synced, fetched):
        assert type(each) is error, repr(each)


async def test_the_check_leaves_a_failure_of_the_database_that_is_no_finding_as_the_databases_own_error(
    tmp_path: Any,
):
    """PRD-D25 on SQLite (#674's review): `check_vector_search_sync` and `check_vector_search` on a database file that
    cannot be opened raise the database's own `OperationalError`, not a `SchemaError` that says sqlite-vec is not
    loaded or the column is missing. Catches every `OperationalError` read as a finding, which sends the adopter to fix
    the wrong thing."""
    missing = tmp_path / 'no such directory' / 'vectors.db'
    engines = VecEngines(
        create_engine(f'sqlite:///{missing}'), create_async_engine(f'sqlite+aiosqlite:///{missing}'), missing
    )
    try:
        outcomes = await checked(searching(), engines)
    finally:
        engines.engine.dispose()
        await engines.async_engine.dispose()
    for outcome in outcomes:
        assert isinstance(outcome, OperationalError), repr(outcome)
