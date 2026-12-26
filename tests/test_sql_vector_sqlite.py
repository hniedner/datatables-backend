"""Search by meaning on SQLite through the sqlite-vec extension, through the public API (PRD-D25, PRD-D26, PRD-F49,
PRD-F50, PRD-C21, PRD-O10, #640, #642, #643, decisions 030 and 031).

The app loads the extension on each connection (decision 030, point 6): the fixture `sqlite_vec` (tests/conftest.py)
adds the sync listener to a pysqlite engine and the `run_async` one to an aiosqlite engine on the same file, and records
every statement either sends, with its parameters and its compiled form. On a Python whose sqlite3 cannot load an
extension each test skips, saying so; nothing else skips. The vector column `embedding` is a BLOB of float32 values
(`blob`), declared `LargeBinary` as an app declares a BLOB; each test creates `dtb_test_vec_items` in its own file in
raw SQL, so a stored value can be any of SQLite's types. The expected rows come from the reference evaluator's
`pgvector_distance` over small whole numbers (sqlite-vec computes in float32 as pgvector does, and its order of these
rows is the evaluator's, ties included: checked by hand against `vec_distance_cosine` and `vec_distance_l2`), or from
plain arithmetic where the coordinates are larger. Child vectors (PRD-D26) rank the parents of `dtb_test_vec_items`
by their nearest vector in `dtb_test_vec_chunks`, also created in raw SQL; the full-text fusion (PRD-F50) is reckoned
with tests/test_sql_vector.py's `FUSED`, through `instr` (`at_position`'s twin) and through docs/usage.md's FTS5
recipe as printed; over a child table's texts (`child_text`, #643) with `CHILD_FUSED`, through `in_body` and through
the guide's FTS5 recipe over chunks as printed; a query text alone (#603) with `ALONE`, through `instr`, the guide's
FTS5 recipe and child texts. What stays refused on SQLite, DjangoTable (#640's "Not here"), is pinned here too; a database
without vectors is tests/test_sql_vector.py's.

A refusal is asserted on what `raised` returns, never with `pytest.raises`, so an answer where the library should
raise fails by an `AssertionError` that shows what came instead. A setup a test leans on is asserted first with
`precondition`.
"""

from collections.abc import Callable
from collections.abc import Sequence
from dataclasses import dataclass
from functools import partial
import logging
import math
from pathlib import Path
import re
import struct
from typing import Any
from typing import cast
import uuid

import pytest
from sqlalchemy import Boolean
from sqlalchemy import Column as SQLColumn
from sqlalchemy import DateTime
from sqlalchemy import Integer
from sqlalchemy import LargeBinary
from sqlalchemy import MetaData
from sqlalchemy import String
from sqlalchemy import Table
from sqlalchemy import Uuid
from sqlalchemy import create_engine
from sqlalchemy import event
from sqlalchemy import func
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.orm import Session

from datatables_backend import Column
from datatables_backend import DTParams
from datatables_backend import DTResponse
from datatables_backend import FullTextSearch
from datatables_backend import RowHooks
from datatables_backend import SchemaError
from datatables_backend import VectorSearch
from datatables_backend.sqlalchemy import ChildText
from datatables_backend.sqlalchemy import ChildVectors
from datatables_backend.sqlalchemy import SQLTable

from .conftest import VecEngines
from .conftest import nearest
from .conftest import request
from .conftest import words_search
from .reference_evaluator import Distance
from .reference_evaluator import pgvector_distance
from .test_sql import CASCADE
from .test_sql import ids
from .test_sql import listed
from .test_sql_vector import FUSED
from .test_sql_vector import FUSION_ROWS
from .test_sql_vector import ORIGIN
from .test_sql_vector import child_text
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


#: What every log record carries whatever the library logs: its time, line, thread and process, whose numbers could
#: hold a needle's digits by chance; the message and the extra fields the library adds are what it says
_RECORD_FIELDS = frozenset(vars(logging.makeLogRecord({}))) - {'msg', 'args'}


def logged_by_library(caplog: pytest.LogCaptureFixture) -> str:
    """Every log line of the library: each message with its arguments and the extra fields it adds."""
    return ' '.join(
        record.getMessage() + repr({name: value for name, value in vars(record).items() if name not in _RECORD_FIELDS})
        for record in caplog.records
        if record.name.startswith('datatables')
    )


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


#: The vectors whose distance sqlite-vec gives as NULL, with their distance: a zero vector under cosine, and a NaN
#: element under either distance (SQLite holds a NaN as NULL)
UNDISTANCED_CASES = [
    pytest.param('cosine', [0, 0, 0], id='a zero vector under cosine'),
    pytest.param('l2', [math.nan, 1, 0], id='a NaN element under l2'),
    pytest.param('cosine', [math.nan, 1, 0], id='a NaN element under cosine'),
]


@pytest.mark.parametrize(('distance', 'undistanced'), UNDISTANCED_CASES)
async def test_a_row_without_a_vector_or_a_distance_takes_no_part_so_the_answer_holds_fewer_than_top_k(
    sqlite_vec: VecEngines, distance: Distance, undistanced: list[float]
):
    """PRD-F49 (decision 030, point 2): a row whose vector is NULL, and one whose distance comes back NULL (a zero vector
    under cosine, a NaN element under either distance), take no part: of seven rows, the two usable ones are answered,
    nearest first, though `top_k` is 3, and `recordsFiltered` is 2, through `fetch_sync` and `fetch`. The three rows without a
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
        pytest.param(
            {'extension_schema': 'extensions', 'vector_type': 'halfvec'},
            ('extension_schema names', "there. vector_type='halfvec'"),
            id='both, each named as it is declared',
        ),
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
    a table whose every vector is a BLOB of `dimensions` float32 values or NULL, with `max_exact_rows` set too, which
    asks for no index on SQLite (#691), and once 13 values that are not (texts
    included, a JSON text of the right length too) are added, 4 of them in rows the base filter leaves out, raise
    `SchemaError` with their count over the whole table, the vector column and the condition that finds them, naming
    no key in the message or a log line. Catches a sample read instead of the table (one row aborts every request that
    keeps it), the count taken under the base filter, NULL counted, a JSON text of the right length passed, a key
    named, and a check that fails where it looks for an index SQLite does not have."""
    caplog.set_level(logging.DEBUG, logger='datatables_backend')
    rows = [row(1, 'blue', [1, 0, 0]), row(2, 'blue', None), row(3, 'crimson', [4, 2, 0]), row(4, 'blue', None)]
    stored(sqlite_vec, rows)
    table = SQLTable(
        vectors, COLUMNS, base_filter=vectors.c.active.is_(True), vector_search=VectorSearch('embedding', 3)
    )
    assert await checked(table, sqlite_vec) == [True, True]
    bounded = SQLTable(vectors, COLUMNS, vector_search=VectorSearch('embedding', 3, max_exact_rows=100))
    assert await checked(bounded, sqlite_vec) == [True, True]
    with sqlite_vec.engine.begin() as connection:
        connection.exec_driver_sql(INSERT, MALFORMED_ROWS)
    for outcome in await checked(table, sqlite_vec):
        assert isinstance(outcome, SchemaError), repr(outcome)
        message = str(outcome)
        assert re.search(r'(?<![\d.])13(?![\d.])', message), message
        assert [each for each in ('embedding', 'length(') if each not in message] == [], message
        assert [key for key in MALFORMED_KEYS if str(key) in message] == [], message
    assert [key for key in MALFORMED_KEYS if str(key) in logged_by_library(caplog)] == []


@pytest.mark.parametrize(
    ('loaded', 'create', 'named'),
    [
        pytest.param(False, CREATE, ('sqlite-vec',), id='the extension not loaded on the connection'),
        pytest.param(True, CREATE_UNVECTORED, ('embedding',), id='no vector column'),
        pytest.param(True, 'SELECT 1', ('embedding',), id='no table'),
    ],
)
async def test_the_check_reports_an_extension_that_is_not_loaded_and_a_missing_vector_column(
    sqlite_vec: VecEngines, loaded: bool, create: str, named: tuple[str, ...]
):
    """PRD-D25 on SQLite (decision 030, point 6): `check_vector_search_sync` and `check_vector_search` raise
    `SchemaError` naming sqlite-vec on a connection that has not loaded it (`vec_version()` fails), and naming the
    vector column where the table lacks it or is not there; each would fail every request with the database's own error. Catches a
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


async def test_the_check_runs_on_the_tables_engine_where_a_session_binds_each_table(sqlite_vec: VecEngines):
    """PRD-D25 on SQLite: on a session with no default bind, which finds its engine by the table (`binds`, as an app
    with several databases has it), `check_vector_search_sync` and `check_vector_search` return True. Catches the
    statement that asks for sqlite-vec, which names no table, run without the table: `UnboundExecutionError`."""
    stored(sqlite_vec, [row(1, 'blue', [1, 0, 0])])
    with Session(binds={vectors: sqlite_vec.engine}) as session:
        assert searching().check_vector_search_sync(session) is True
    async with AsyncSession(binds={vectors: sqlite_vec.async_engine}) as async_session:
        assert await searching().check_vector_search(async_session) is True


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


#: A query vector, a search value and a query text no statement, message or log line may hold (PRD-F49, PRD-F50,
#: decision 030, point 3): each element's first digits, which its float32 form and any rendering of it share
UNSAID_VECTOR = [0.123456789, 0.987654321, 0.456789123]
UNSAID_TEXT = 'zq8'
UNSAID = ('0.1234', '0.9876', '0.4567', 'qz7', UNSAID_TEXT)


async def test_the_query_vector_and_text_are_bound_and_no_statement_message_or_log_line_holds_them_or_a_search_value(
    sqlite_vec: VecEngines, caplog: pytest.LogCaptureFixture
):
    """PRD-F49, PRD-F50, PRD-A6 on SQLite (decision 030, points 3 and 4): through `fetch_sync` and `fetch`, a query
    vector, a search value (`qz7`) and a query text (`zq8`), which every label and every child text holds, are bound:
    no statement's text holds any, the draw binds the vector as its float32 BLOB and the text half binds the text,
    over the table's rows and over a child table's texts (`child_text`, #643); no log line of the
    library holds any, at DEBUG, nor does any message it answers or raises: a user's mistake beside the vector (a
    control character), and the refusal of `vector_type='halfvec'` and of `extension_schema`. The requests are answered
    (the rows are found). Catches the vector, the value or the text rendered into the SQL (as a JSON text or a
    literal), the vector bound as text, and any of them quoted by a log line or a message. It cannot see a log line or
    message of a path it does not run, nor the database's own error, which carries the bound parameters unless the
    engine sets `hide_parameters=True` (decision 030, point 3)."""
    caplog.set_level(logging.DEBUG, logger='datatables_backend')
    rows = [row(key, 'crimson', [key * 0.25, 1.5, -0.75], label=f'qz7 {UNSAID_TEXT} item {key}') for key in range(1, 6)]
    stored(sqlite_vec, rows)
    with sqlite_vec.engine.begin() as connection:
        connection.exec_driver_sql(CREATE_TEXTS)
        connection.exec_driver_sql(INSERT_TEXTS, [(key, key, f'{UNSAID_TEXT} chunk', None) for key in range(1, 6)])
    sqlite_vec.sent.clear()
    table = SQLTable(
        vectors, COLUMNS, vector_search=VectorSearch('embedding', 3, top_k=3), full_text_search=FullTextSearch(instr)
    )
    by_child_text = SQLTable(
        vectors,
        COLUMNS,
        vector_search=VectorSearch('embedding', 3, top_k=3),
        full_text_search=FullTextSearch(partial(in_body, table=texts)),
        child_text=child_text(texts),
    )
    searched = request(*NAMES, search={'value': 'qz7', 'regex': False})
    asked = {**nearest(UNSAID_VECTOR), 'query_text': UNSAID_TEXT}
    messages: list[str] = []
    for fused_table in (table, by_child_text):
        for response in await answered(fused_table, sqlite_vec, searched, **asked):
            assert len(ids(response)) == 3
    bound = [parameters for _, parameters, _ in sqlite_vec.sent if UNSAID_TEXT in tuple(parameters)]
    assert len(bound) == 4, sqlite_vec.statements()
    mistaken = request(*NAMES, search={'value': 'qz7\x01', 'regex': False})
    for response in await answered(table, sqlite_vec, mistaken, **asked):
        precondition(response.errorCode == 'invalid_character', f'answered {response.errorCode}')
        messages.append(str(response.error))
    for options in ({'vector_type': 'halfvec'}, {'extension_schema': 'extensions'}):
        outcomes = await refused(searching(**options), sqlite_vec, searched, **nearest(UNSAID_VECTOR))
        precondition(all(isinstance(each, SchemaError) for each in outcomes), f'{options}: {outcomes}')
        messages += [str(each) for each in outcomes]
    statements = sqlite_vec.statements()
    assert [(needle, each) for each in statements for needle in UNSAID if needle in each] == []
    draws = [parameters for statement, parameters, _ in sqlite_vec.sent if 'vec_distance_' in statement]
    precondition(len(draws) == 4, f'{len(draws)} statements computed a distance')
    assert [blob(UNSAID_VECTOR) in tuple(parameters) for parameters in draws] == [True] * 4
    logged = logged_by_library(caplog)
    assert [needle for needle in UNSAID if needle in logged] == []
    assert [(needle, each) for each in messages for needle in UNSAID if needle in each] == []


def instr(text: Any, table: Table = vectors) -> tuple[Any, Any]:
    """A full-text query SQLite runs without FTS5, tests/test_sql_vector.py's `at_position`: a row of ``table`` matches
    where its label holds the text, nearer its start scoring higher, so `FUSED`'s reckoning holds on SQLite too."""
    position = func.instr(table.c.label, text)
    return position > 0, -position


async def test_a_table_declaring_full_text_search_answers_a_query_vector_alone_on_sqlite(sqlite_vec: VecEngines):
    """PRD-D25, PRD-F50 (decision 030, point 1: one declaration serves PostgreSQL and SQLite): a table that declares
    `full_text_search` answers a query vector without a query text on SQLite with the rows the same table without the
    declaration answers, through `fetch_sync` and `fetch`. Catches the declaration refused on SQLite though the request
    needs no text ranking, which would make an app's PostgreSQL table unusable in its SQLite tests."""
    stored(sqlite_vec, NEAR_ROWS)
    declared = SQLTable(
        vectors, COLUMNS, vector_search=VectorSearch('embedding', 3, top_k=4), full_text_search=FullTextSearch(instr)
    )
    params = request(*NAMES, column_search=CRIMSON)
    for response in await answered(declared, sqlite_vec, params, **nearest(QUERY)):
        assert ids(response) == nearest_of(CRIMSON_ROWS, 'cosine', 4)


# -- a query text fused with the vector (PRD-F50, #642) ------------------------------------------------------------

#: tests/test_sql_vector.py's `FUSION_ROWS` as `dtb_test_vec_items` holds them
FUSION_STORED: list[Stored] = [
    (each['id'], each['label'], each['team'], each['active'], None if each['v'] is None else blob(each['v']))
    for each in FUSION_ROWS
]


def fusing(query: Any = instr) -> SQLTable:
    """`vectors` under l2 with `top_k` 3 and the full-text ranking ``query``, as tests/test_sql_vector.py's `fusing`."""
    return SQLTable(
        vectors,
        COLUMNS,
        vector_search=VectorSearch('embedding', 3, distance='l2', top_k=3),
        full_text_search=FullTextSearch(query),
    )


@pytest.mark.parametrize(('words', 'column_search', 'expected'), FUSED)
async def test_a_query_text_and_a_query_vector_answer_the_top_k_rows_fused_by_reciprocal_rank_on_sqlite(
    sqlite_vec: VecEngines, words: str, column_search: dict[str, dict[str, Any]], expected: list[int]
):
    """PRD-F50, PRD-O11 on SQLite: with a query text beside a query vector, `fetch_sync` and `fetch` answer the rows
    PostgreSQL answers (tests/test_sql_vector.py's `FUSED`, reckoned by hand): the `top_k` best sums of 1/(60 + place)
    over the text half (`instr`: best score first, a tie by the key, at most `top_k`) and the nearest rows, a tie by
    the nearest place; a row without a vector (1) enters through the text; `recordsTotal` is every row,
    `recordsFiltered` the rows kept. Catches the refusal kept (today's `SchemaError`), the halves not summed, a row
    without a vector dropped from the text half, the text half not cut at `top_k`, a filter applied to one half only,
    and `recordsFiltered` read as `top_k` or as the rows the filters leave."""
    stored(sqlite_vec, FUSION_STORED)
    params = request(*NAMES, column_search=column_search)
    for response in await answered(fusing(), sqlite_vec, params, **nearest(ORIGIN), query_text=words):
        assert (ids(response), response.recordsTotal, response.recordsFiltered) == (expected, 6, len(expected))


#: A table keyed by a `Uuid`, held as SQLite holds SQLAlchemy's `Uuid`: 32 hex digits in a CHAR(32)
keyed = Table(
    'dtb_test_vec_keys',
    MetaData(),
    SQLColumn('k', Uuid, primary_key=True),
    SQLColumn('label', String(20)),
    SQLColumn('embedding', LargeBinary),
)
#: Its rows by label: `fig` the nearest to `ORIGIN` under l2 and matched by no text, `x kiwi` the second nearest and
#: the second match of `kiwi`, `kiwi` its first match, without a vector
KEYED = {'fig': [1, 0, 0], 'x kiwi': [2, 0, 0], 'kiwi': None}


async def test_a_row_both_halves_find_under_a_uuid_key_is_one_row_scored_by_both_on_sqlite(sqlite_vec: VecEngines):
    """PRD-F50, PRD-F49 on SQLite: under a `sqlalchemy.Uuid` unique key, held as SQLite holds it (CHAR(32) hex), the
    text half and the draw read the key alike, so a row both find is one row of the fusion, scored by both, and the
    page reads its rows. `kiwi`'s text half is `kiwi` (at 1), `x kiwi` (at 3); the nearest rows are `fig`, `x kiwi`.
    Sums: `x kiwi` = 1/62 + 1/62; `fig` = 1/61 = `kiwi`, `fig` first by its nearest place; so `x kiwi`, `fig`, `kiwi`,
    `recordsFiltered` 3, through `fetch_sync` and `fetch`; the vector alone answers `fig`, `x kiwi` (asserted first).
    Catches the text half's keys read as `uuid.UUID` and the draw's as their hex text (each half's form of the key
    today): the fusion keeps `x kiwi` twice, each scored by one half (behind `fig` and `kiwi`), and the page's JSON
    array of keys cannot bind a `uuid.UUID`."""
    with sqlite_vec.engine.begin() as connection:
        connection.exec_driver_sql(
            'CREATE TABLE dtb_test_vec_keys (k CHAR(32) PRIMARY KEY, label TEXT, embedding BLOB)'
        )
        connection.exec_driver_sql(
            'INSERT INTO dtb_test_vec_keys (k, label, embedding) VALUES (?, ?, ?)',
            [
                (uuid.UUID(int=place + 1).hex, label, None if vector is None else blob(vector))
                for place, (label, vector) in enumerate(KEYED.items())
            ],
        )
    table = SQLTable(
        keyed,
        [Column('label')],
        vector_search=VectorSearch('embedding', 3, distance='l2', top_k=3),
        full_text_search=FullTextSearch(partial(instr, table=keyed)),
    )
    for response in await answered(table, sqlite_vec, request('label'), **nearest(ORIGIN)):
        precondition([row['label'] for row in response.data] == ['fig', 'x kiwi'], f'the vector alone: {response}')
    for response in await answered(table, sqlite_vec, request('label'), **nearest(ORIGIN), query_text='kiwi'):
        assert response.error is None, response.error
        assert ([row['label'] for row in response.data], response.recordsFiltered) == (['x kiwi', 'fig', 'kiwi'], 3)


USAGE = (Path(__file__).parents[1] / 'docs' / 'usage.md').read_text()
#: Texts FTS5's MATCH raises on as they are (its own syntax: a stray quote, an operator, a column filter, an open
#: parenthesis, a character that is no token), LF and CRLF between words, and the longest text the recipe's cut at 255
#: code points keeps of one-letter words, single and double spaced
FTS5_TEXTS = [
    '"',
    'apple AND',
    'AND',
    '(apple',
    '+',
    '!!!',
    "it's",
    'a.b',
    '-apple',
    'nosuch:apple',
    'NEAR(a b',
    'kiwi\nfig',
    'kiwi\r\nfig',
    ' '.join(['a'] * 128)[:255],
    '  '.join(['a'] * 128)[:255],
    # the longest query text (#645), past the recipe's cut at 255: a stray quote after the cut
    ('kiwi ' * 200)[:255] + '"' + 'x' * 744,
]


#: A sentence that holds `kiwi` among words no label or child text holds: the FTS5 recipes find it by any of its words
SENTENCE = 'one ripe kiwi tastes sweet'


def fts5_recipe(declared: str = 'documents_fts') -> str:
    """docs/usage.md's python block that declares the FTS5 table ``declared`` (`documents_fts` and `by_words`, or
    `chunk_fts` and `by_chunk_words`), as printed."""
    blocks = [each for each in re.findall(r'```python\n(.*?)```', USAGE, re.DOTALL) if f'{declared} = Table(' in each]
    precondition(len(blocks) == 1, f'docs/usage.md holds {len(blocks)} blocks that declare {declared}')
    return blocks[0]


async def test_the_usage_guides_fts5_recipe_as_printed_fuses_by_bm25_and_answers_any_text(sqlite_vec: VecEngines):
    """PRD-F50 on SQLite, docs/usage.md's FTS5 recipe as printed (`documents_fts` and `by_words`, run with
    `documents_table` bound to `vectors`), over an FTS5 table `documents_fts` of the labels (`content=`,
    `content_rowid='id'`) on SQLite's own FTS5 (asserted compiled in): through `fetch_sync` and `fetch`, `kiwi` is
    fused as `FUSED`'s first case reckons it, 2, 4, 1 (bm25 ranks `kiwi` before `xx kiwi` and `a kiwi`, the shorter
    label first; with the nearest rows 4, 2, 3: 2 = 1/62 + 1/62 or 1/62 + 1/63, 4 = 1/61 = 1, 4 first by its nearest
    place), and so is `SENTENCE`, by its one word a label holds; each of `FTS5_TEXTS`, which FTS5's MATCH raises on as
    typed or which sit at the text's bounds, is answered; and the block leaves the library's `Column` bound, so the
    declaration "as on PostgreSQL" after it builds. Catches a recipe that passes the text to MATCH as it is (the
    database's error fails the request), one that asks for every word (the words joined by a space: the sentence
    matches nothing, and the vector alone answers 4, 2, 3), a score that ranks the worse match first (`bm25()` not
    negated: 2, 4, 5), a condition that does not join the FTS5 table to the rows, a text half that cannot read
    `bm25()` where the table's statement puts the condition, a block that imports SQLAlchemy's `Column` over the
    library's, and a guide whose recipe no longer runs as printed."""
    with sqlite_vec.engine.connect() as connection:
        compiled = connection.exec_driver_sql("SELECT sqlite_compileoption_used('ENABLE_FTS5')").scalar_one()
    precondition(compiled == 1, "this Python's SQLite is built without FTS5")
    stored(sqlite_vec, FUSION_STORED)
    with sqlite_vec.engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE VIRTUAL TABLE documents_fts USING fts5(label, content='dtb_test_vec_items', content_rowid='id')"
        )
        connection.exec_driver_sql("INSERT INTO documents_fts(documents_fts) VALUES ('rebuild')")
    # the names the guide's blocks before it import, as an adopter's module holds them
    scope: dict[str, Any] = {
        '__name__': 'recipe',
        'documents_table': vectors,
        'Column': Column,
        'FullTextSearch': FullTextSearch,
        'SQLTable': SQLTable,
        'VectorSearch': VectorSearch,
    }
    exec(compile(fts5_recipe(), 'docs/usage.md', 'exec'), scope)  # noqa: S102
    # the declaration "as on PostgreSQL", over `vectors`' columns
    exec(  # noqa: S102
        "table = SQLTable(documents_table, [Column('id'), Column('label'), Column('team')], vector_search="
        "VectorSearch('embedding', 3, distance='l2', top_k=3), full_text_search=FullTextSearch(by_words))",
        scope,
    )
    table = scope['table']
    for words in ('kiwi', SENTENCE):
        for response in await answered(table, sqlite_vec, request(*NAMES), **nearest(ORIGIN), query_text=words):
            assert (ids(response), response.recordsFiltered) == ([2, 4, 1], 3), words
    failed: list[tuple[str, str]] = []
    for words in FTS5_TEXTS:
        outcomes = await refused(table, sqlite_vec, request(*NAMES), **nearest(ORIGIN), query_text=words)
        failed += [(words, repr(each)) for each in outcomes if each is not None]
        if not failed:  # answered, and by the text half: a refusal before MATCH would leave the recipe untried
            responses = await answered(table, sqlite_vec, request(*NAMES), **nearest(ORIGIN), query_text=words)
            failed += [(words, str(each.errorCode)) for each in responses if each.errorCode is not None]
    assert failed == []


# -- child vectors: a parent's distance is its nearest child vector's (PRD-D26, decision 030, point 7, #642) ---------

#: The parents of child vectors: `vectors` without its vector column, which a parent need not have
parents = Table(
    'dtb_test_vec_items',
    MetaData(),
    SQLColumn('id', Integer, primary_key=True, autoincrement=False),
    SQLColumn('label', String(20)),
    SQLColumn('team', String(10)),
    SQLColumn('active', Boolean),
)
#: Their child table: any number of vectors per parent, `parent_id` holding the parent's key, created by `family`
chunks = Table(
    'dtb_test_vec_chunks',
    MetaData(),
    SQLColumn('id', Integer, primary_key=True, autoincrement=False),
    SQLColumn('parent_id', Integer),
    SQLColumn('embedding', LargeBinary),
)
CREATE_CHUNKS = 'CREATE TABLE dtb_test_vec_chunks (id INTEGER PRIMARY KEY, parent_id INTEGER, embedding BLOB)'
#: The same child table without its vector column
CREATE_CHUNKS_UNVECTORED = 'CREATE TABLE dtb_test_vec_chunks (id INTEGER PRIMARY KEY, parent_id INTEGER)'

type Parent = tuple[int, str, str, bool | None]
#: A child row: its key, its parent's key and its vector (a list is stored as its BLOB, any other value as it is)
type Child = tuple[int, int, object]


def family(
    engines: VecEngines,
    parent_rows: Sequence[Parent],
    children: Sequence[Child],
    *,
    create: str = CREATE_UNVECTORED,
    create_chunks: str = CREATE_CHUNKS,
) -> None:
    """``parent_rows`` in a new `dtb_test_vec_items` (``create``) and ``children`` in a new `dtb_test_vec_chunks`
    (``create_chunks``), through the sync engine; what that sent is forgotten."""
    with engines.engine.begin() as connection:
        connection.exec_driver_sql(create)
        connection.exec_driver_sql(create_chunks)
        connection.exec_driver_sql(
            'INSERT INTO dtb_test_vec_items (id, label, team, active) VALUES (?, ?, ?, ?)', [*parent_rows]
        )
        if children:
            connection.exec_driver_sql(
                'INSERT INTO dtb_test_vec_chunks (id, parent_id, embedding) VALUES (?, ?, ?)',
                [
                    (key, parent, blob(vector) if isinstance(vector, list) else vector)
                    for key, parent, vector in children
                ],
            )
    engines.sent.clear()


def by_children(**options: Any) -> SQLTable:
    """`parents` ranked by their nearest vector in `chunks`' column `embedding` of 3 dimensions, with ``options`` of
    `VectorSearch` (PRD-D26); `base_filter` and `full_text_search` go to the table."""
    table_options = {name: options.pop(name) for name in ('base_filter', 'full_text_search') if name in options}
    return SQLTable(
        parents,
        COLUMNS,
        vector_search=VectorSearch('embedding', 3, **options),
        child_vectors=ChildVectors(chunks, 'parent_id'),
        **table_options,
    )


def nearest_parents(children: Sequence[Child], kept: set[int], distance: Distance, top_k: int) -> list[int]:
    """The keys of the ``top_k`` parents of ``kept`` whose nearest child vector in ``children`` is nearest to `QUERY`,
    a tie by the parent's key (PRD-D26, PRD-O10). Every child vector here is usable: the tests add the others."""
    best: dict[int, float] = {}
    for _, parent, vector in children:
        gap = pgvector_distance(distance, cast('list[int]', vector), QUERY)
        if parent in kept and gap is not None:
            best[parent] = min(gap, best.get(parent, gap))
    return sorted(best, key=lambda key: (best[key], key))[:top_k]


#: Parents 1 to 9 `crimson` and active, which every filter of the test below keeps; 10 inactive (the base filter),
#: 11 left out by the scope, 12 `blue` (the request's filter), each with a child at the query itself; 13 with no child
#: vector that has a distance, 14 with no child
FAMILY_PARENTS: list[Parent] = [
    *((key, label_of(key), 'crimson', True) for key in range(1, 10)),
    (10, 'item 10', 'crimson', False),
    (11, 'item 11', 'crimson', True),
    (12, 'item 12', 'blue', True),
    (13, 'item 13', 'crimson', True),
    (14, 'item 14', 'crimson', True),
]
#: The child vectors with a distance: a near and a far one for some parents, so a parent ranked by its farthest or
#: average child moves; 3 and 6 tie on `[3, 1, 1]` under either distance, 6's child with the lower key
FAMILY_CHILDREN: list[Child] = [
    (101, 1, [1, 0, 0]),
    (102, 1, [-4, -1, 0]),
    (103, 2, [0, 1, 0]),
    (140, 3, [3, 1, 1]),
    (104, 3, [-1, 2, 2]),
    (105, 4, [-1, 2, 2]),
    (106, 5, [2, 2, 0]),
    (100, 6, [3, 1, 1]),
    (108, 7, [1, 1, 1]),
    (110, 8, [4, 2, 0]),
    (111, 8, [0, 0, -3]),
    (112, 9, [0, 0, 2]),
    (115, 10, QUERY),
    (116, 11, QUERY),
    (117, 12, QUERY),
]


@pytest.mark.parametrize(('distance', 'undistanced'), UNDISTANCED_CASES)
async def test_child_vectors_rank_each_parent_once_by_its_nearest_child_under_every_filter_paged_and_ordered(
    sqlite_vec: VecEngines, distance: Distance, undistanced: list[float]
):
    """PRD-D26, PRD-F49, PRD-O10, PRD-C21 on SQLite (decision 030, point 7): `fetch_sync` and `fetch` with a query
    vector rank each parent the base filter, the scope and the request's filter leave once, by its nearest child
    vector (cosine, l2), exact, a tie by the parent's key (3 before 6, whose child has the lower key), at most `top_k`
    (4): a child whose vector is NULL, or whose distance comes back NULL (a zero vector under cosine, a NaN element
    under either distance), takes no part, a parent with only such children (13) or with none (14) takes no part, so `top_k` 20
    answers the 9 parents with a distance; `recordsTotal` counts parents under the base filter and the scope (12),
    `recordsFiltered` the parents kept; `start` and `length` walk the draw, and a client's order sorts the draw's
    parents (by label) and then cuts its window. Each filter leaves out a parent with a child at the query itself.
    Catches the refusal kept (today's `SchemaError`), a parent ranked by its farthest or average child, a parent
    repeated per child, a tie broken by the child's key, a NULL child left in the draw (it aborts the statement), a
    parent whose distance is NULL sorted first (SQLite's ascending order), a filter dropped or applied to the child
    rows, `top_k` or either count taken in child rows, and the page cut from the whole table."""
    children = [*FAMILY_CHILDREN, (107, 5, None), (109, 7, undistanced), (113, 13, undistanced), (114, 13, None)]
    family(sqlite_vec, FAMILY_PARENTS, children)
    active = parents.c.active.is_(True)
    drawn = nearest_parents(FAMILY_CHILDREN, set(range(1, 10)), distance, 4)
    precondition({3, 6} <= set(drawn), f'the draw {drawn} holds no tie')
    every = nearest_parents(FAMILY_CHILDREN, set(range(1, 10)), distance, 20)
    by_label = sorted(drawn, key=label_of)
    label_order = [{'column': 1, 'dir': 'asc'}]
    four, twenty = (
        by_children(distance=distance, top_k=4, base_filter=active),
        by_children(distance=distance, top_k=20, base_filter=active),
    )
    cases = [
        ('the whole draw', four, request(*NAMES, column_search=CRIMSON), drawn, 4),
        ('its first page of 2', four, request(*NAMES, column_search=CRIMSON, length=2), drawn[:2], 4),
        ('its second page of 2', four, request(*NAMES, column_search=CRIMSON, start=2, length=2), drawn[2:], 4),
        ('ordered by label', four, request(*NAMES, column_search=CRIMSON, order=label_order), by_label, 4),
        (
            'ordered by label from 1, 2 rows',
            four,
            request(*NAMES, column_search=CRIMSON, order=label_order, start=1, length=2),
            by_label[1:3],
            4,
        ),
        ('top_k 20', twenty, request(*NAMES, column_search=CRIMSON, length=20), every, 9),
    ]
    for case, table, params, expected, filtered in cases:
        for response in await answered(table, sqlite_vec, params, scope=parents.c.id != 11, **nearest(QUERY)):
            assert (ids(response), response.recordsTotal, response.recordsFiltered) == (expected, 12, filtered), case


#: Four parents; the three child rows nearest to `QUERY` under cosine are all parent 1's, so a draw of
#: `max_exact_rows` (3) child rows, PostgreSQL's above the bound, holds one parent
BOUND_PARENTS: list[Parent] = [(key, f'item {key}', 'crimson', True) for key in range(1, 5)]
BOUND_CHILDREN: list[Child] = [
    (1, 1, [4, 1, 0]),
    (2, 1, [8, 2, 0]),
    (3, 1, [4, 1, 1]),
    (4, 2, [1, 0, 0]),
    (5, 3, [0, 1, 0]),
    (6, 4, [-1, 0, 0]),
]


async def test_max_exact_rows_changes_nothing_under_child_vectors_on_sqlite_and_no_count_runs_beside_the_total(
    sqlite_vec: VecEngines, caplog: pytest.LogCaptureFixture
):
    """PRD-D26, PRD-C21 on SQLite (decision 030, points 1 and 7): with `max_exact_rows` at `top_k` (3) and six child
    rows, more than that, `fetch_sync` and `fetch` answer the exact 3 nearest parents, log no WARNING
    `datatables_nearest_rows_short`, and send three statements each: the total, the draw and the page, so no count of
    the child rows runs before the draw. Catches the bound honoured as on PostgreSQL (the count, then a draw of 3 child
    rows, which holds parent 1 alone: a capped answer of one parent and its WARNING), and a count that decides nothing
    sent on every request."""
    caplog.set_level(logging.DEBUG, logger='datatables_backend')
    family(sqlite_vec, BOUND_PARENTS, BOUND_CHILDREN)
    expected = nearest_parents(BOUND_CHILDREN, {1, 2, 3, 4}, 'cosine', 3)
    by_child = sorted(
        BOUND_CHILDREN, key=lambda each: (pgvector_distance('cosine', cast('list[int]', each[2]), QUERY), each[0])
    )
    precondition({parent for _, parent, _ in by_child[:3]} == {1}, f'the 3 nearest child rows are {by_child[:3]}')
    table = by_children(top_k=3, max_exact_rows=3)
    params = request(*NAMES)
    with Session(sqlite_vec.engine) as session:
        session.connection()  # a first connection learns the dialect, which is no statement of the request
        sqlite_vec.sent.clear()
        synced = table.fetch_sync(params, session, **nearest(QUERY))
        sent_sync = sqlite_vec.statements()
    async with AsyncSession(sqlite_vec.async_engine) as async_session:
        await async_session.connection()
        sqlite_vec.sent.clear()
        fetched = await table.fetch(params, async_session, **nearest(QUERY))
        sent_async = sqlite_vec.statements()
    for response, sent in ((synced, sent_sync), (fetched, sent_async)):
        assert ids(response) == expected
        assert (len(sent), len([each for each in sent if COUNT.search(each)])) == (3, 1), sent
    assert [record for record in caplog.records if record.getMessage() == 'datatables_nearest_rows_short'] == []


async def test_the_child_draw_computes_each_distance_before_the_grouping_on_sqlite(sqlite_vec: VecEngines):
    """PRD-D26, PRD-C21 on SQLite (decision 031, the child shape): the draw under child vectors computes each child
    row's distance in a subquery SQLite runs on its own (a co-routine in its plan), and groups the distances after it,
    through `fetch_sync` and `fetch`. Catches the subquery folded into the grouping (its `LIMIT -1` dropped, or the
    distance written inside `min()`), which answers the same rows but sorts every child row's vector for the GROUP BY
    and computes the distance after the sort: 4 times the time unfiltered at 1,000,000 child rows without an index on
    the child's key, which nothing else here would see."""
    family(sqlite_vec, BOUND_PARENTS, BOUND_CHILDREN)
    table = by_children(top_k=3)
    with Session(sqlite_vec.engine) as session:
        _ = table.fetch_sync(request(*NAMES), session, **nearest(QUERY))
    async with AsyncSession(sqlite_vec.async_engine) as async_session:
        _ = await table.fetch(request(*NAMES), async_session, **nearest(QUERY))
    draws = [(statement, parameters) for statement, parameters, _ in sqlite_vec.sent if 'vec_distance_' in statement]
    precondition(len(draws) == 2, f'{len(draws)} statements computed a distance')
    with sqlite_vec.engine.connect() as connection:
        plans = [
            [row[3] for row in connection.exec_driver_sql(f'EXPLAIN QUERY PLAN {statement}', parameters)]
            for statement, parameters in draws
        ]
    assert [any(step.startswith('CO-ROUTINE') for step in plan) for plan in plans] == [True, True], plans


@pytest.mark.parametrize(
    ('create', 'create_chunks', 'children', 'named'),
    [
        pytest.param(
            CREATE_UNVECTORED,
            CREATE_CHUNKS,
            [(1, 1, [1, 0, 0]), (2, 1, None)],
            (),
            id='a fitting child beside a parent without the column',
        ),
        pytest.param(
            CREATE,
            CREATE_CHUNKS,
            [
                (1, 1, [1, 0, 0]),
                (2, 1, None),
                (3, 1, blob([1, 2])),
                (4, 1, b'\x00' * 5),
                (5, 2, 7),
                (6, 2, 'no vector'),
            ],
            ('embedding', 'length('),
            id='four malformed values in the child beside a fitting parent',
        ),
        pytest.param(
            CREATE,
            CREATE_CHUNKS_UNVECTORED,
            [],
            ('embedding', 'dtb_test_vec_chunks'),
            id='a child without the column beside a parent with it',
        ),
    ],
)
async def test_the_check_under_child_vectors_reads_the_childs_table(
    sqlite_vec: VecEngines, create: str, create_chunks: str, children: list[Child], named: tuple[str, ...]
):
    """PRD-D26, PRD-D25 on SQLite (decision 030, points 3 and 7): under child vectors, `check_vector_search_sync` and
    `check_vector_search` read the vector column in the child's table: a fitting child (a BLOB and a NULL) beside a
    parent without the column returns True; four values in the child that are no BLOB of 3 float32 values, beside a
    parent whose own column holds only NULL, raise `SchemaError` with their count, the column and the condition that
    finds them; a child without the column, beside a parent with it, raises `SchemaError` naming the column and the
    child's table. Catches the refusal kept (today's `SchemaError`, which names none of these), and the parent's table
    checked in place of the child's (the parent's column missing, or fitting where the child's does not)."""
    family(
        sqlite_vec,
        [(1, 'item 1', 'crimson', True), (2, 'item 2', 'crimson', True)],
        children,
        create=create,
        create_chunks=create_chunks,
    )
    outcomes = await checked(by_children(), sqlite_vec)
    if not named:
        assert outcomes == [True, True]
        return
    for outcome in outcomes:
        assert isinstance(outcome, SchemaError), repr(outcome)
        message = str(outcome)
        assert [each for each in named if each not in message] == [], message
        if create_chunks == CREATE_CHUNKS:
            assert re.search(r'(?<![\d.])4(?![\d.])', message), message


#: `FUSION_ROWS` as parents, each vector moved to a child of its own beside a far one, and parent 1, which has no
#: vector, with a child whose vector is NULL: each parent's nearest child is the row's vector, so `FUSED` holds
FUSION_PARENTS: list[Parent] = [(each['id'], each['label'], each['team'], each['active']) for each in FUSION_ROWS]
FUSION_CHILDREN: list[Child] = [
    (101, 1, None),
    *((100 + each['id'], each['id'], each['v']) for each in FUSION_ROWS if each['v'] is not None),
    *((200 + each['id'], each['id'], [50, 0, 0]) for each in FUSION_ROWS if each['v'] is not None),
]


async def test_a_query_text_is_fused_with_the_nearest_parents_of_child_vectors_on_sqlite(sqlite_vec: VecEngines):
    """PRD-F50, PRD-D26 on SQLite: with child vectors, a query text beside the query vector is fused with the nearest
    parents, each ranked once by its nearest child, through `fetch_sync` and `fetch`, as `FUSED`'s first case reckons
    it: `kiwi` answers 2, 4, 1 (a row in both halves first, a tie by the nearest place, parent 1, whose only child has
    no vector, entering through the text), `recordsTotal` the 6 parents and `recordsFiltered` the 3 rows kept. Catches
    the refusal kept (today's `SchemaError`), and the fusion fed child rows instead of parents (a parent's far child
    ranked, a parent repeated per child, the parents' rows crossed with every child row)."""
    family(sqlite_vec, FUSION_PARENTS, FUSION_CHILDREN)
    table = by_children(distance='l2', top_k=3, full_text_search=FullTextSearch(partial(instr, table=parents)))
    for response in await answered(table, sqlite_vec, request(*NAMES), **nearest(ORIGIN), query_text='kiwi'):
        assert (ids(response), response.recordsTotal, response.recordsFiltered) == ([2, 4, 1], 6, 3)


# -- a query text over a child table: a parent scores as its best child text (PRD-F50, PRD-D26's rules, #643) -------

#: The child table of texts, and of the child vectors where they share it: `body` a text or NULL, `embedding` a vector
#: or NULL
texts = Table(
    'dtb_test_vec_chunks',
    MetaData(),
    SQLColumn('id', Integer, primary_key=True, autoincrement=False),
    SQLColumn('parent_id', Integer),
    SQLColumn('body', String(40)),
    SQLColumn('embedding', LargeBinary),
)
CREATE_TEXTS = 'CREATE TABLE dtb_test_vec_chunks (id INTEGER PRIMARY KEY, parent_id INTEGER, body TEXT, embedding BLOB)'
INSERT_TEXTS = 'INSERT INTO dtb_test_vec_chunks (id, parent_id, body, embedding) VALUES (?, ?, ?, ?)'
#: Another child table of texts, beside the child vectors in `dtb_test_vec_chunks`
passages = Table(
    'dtb_test_vec_passages',
    MetaData(),
    SQLColumn('id', Integer, primary_key=True, autoincrement=False),
    SQLColumn('parent_id', Integer),
    SQLColumn('body', String(40)),
)
CREATE_PASSAGES = 'CREATE TABLE dtb_test_vec_passages (id INTEGER PRIMARY KEY, parent_id INTEGER, body TEXT)'


def in_body(text: Any, table: Table) -> tuple[Any, Any]:
    """`instr` over a child table's `body`: a child row matches where its body holds the text, nearer its start scoring
    higher."""
    position = func.instr(table.c.body, text)
    return position > 0, -position


def kiwi_after(words: int) -> str:
    """`kiwi` after ``words`` words `x`: `instr` finds it the later, and FTS5's `bm25()` (one match in a longer text)
    ranks it the worse, the more words come first, so `CHILD_FUSED` holds under both."""
    return ' '.join(['x'] * words + ['kiwi'])


#: `FUSION_PARENTS` (no vector) and three more, none with a vector, each left out by one filter of the tests below: 7
#: by the base filter (`violet`), 8 by the scope, 9 by the column search `e` (`tan`)
LEFT_OUT: list[Parent] = [(7, 'item 7', 'violet', True), (8, 'item 8', 'teal', True), (9, 'item 9', 'tan', True)]
E_TEAMS = {'team': {'value': 'e'}}
#: The child texts, (key, parent, body). Each parent's best, by the words before `kiwi`: 3 none (its other text 5), 2
#: one (two texts of one, one of two), 4 and 6 three (6's text the lower key), 1 four, 5 six (4's other text matches
#: none); 7, 8 and 9 none, each left out by a filter
CHILD_TEXTS = [
    (31, 3, kiwi_after(5)),
    (32, 3, kiwi_after(0)),
    (21, 2, kiwi_after(1)),
    (22, 2, kiwi_after(1)),
    (23, 2, kiwi_after(2)),
    (11, 1, kiwi_after(4)),
    (44, 4, 'fig'),
    (45, 4, kiwi_after(3)),
    (40, 6, kiwi_after(3)),
    (51, 5, kiwi_after(6)),
    (71, 7, kiwi_after(0)),
    (81, 8, kiwi_after(0)),
    (91, 9, kiwi_after(0)),
]
#: `kiwi`'s fused parents under every filter (`top_k` 3), reckoned by hand: text half 3, 2, 4 (4 before 6 by the
#: parent's key); nearest 4, 2, 3. Sums: 4 = 1/61 + 1/63 = 3, 4 first by its nearest place; 2 = 1/62 + 1/62, less
#: (1/31 = 124/3844 against 124/3843). The mistakes' answers: a parent by its worst text, or by its texts' lowest key
#: (text half 2, 4, 6): 4, 2, 3; repeated per matching text (3, 2, 2, its repeat fused once), or the `top_k` cut in
#: texts, not parents (3, 2): 3, 2, 4; a tie by the text's key (3, 2, 6): 3, 2, 4; by its texts' sum (4, 6, 1): 4, 2, 6; a filter left
#: out of the text half (3, then 7, 8 or 9, then 2): 3, 2, 4
CHILD_FUSED = [4, 3, 2]

OWN = "the parents' own vector column"
ANOTHER = 'child vectors in another table'
SAME = 'child vectors in the same table'


def child_texted(engines: VecEngines, shape: str, query: Any = None) -> tuple[SQLTable, Table]:
    """#643's rows in ``shape``'s tables, and the table over them and its parents' table: under l2 with `top_k` 3, the
    base filter `team` not `violet`, the full-text ranking ``query`` (`in_body` over the child texts' table by default)
    and `child_text` naming that table; the vectors are the parents' own (`OWN`) or child vectors in
    `dtb_test_vec_chunks` (`FUSION_CHILDREN`), beside the texts in `dtb_test_vec_passages` (`ANOTHER`) or among them
    (`SAME`). What the setup sent is forgotten."""
    own = shape == OWN
    with engines.engine.begin() as connection:
        connection.exec_driver_sql(CREATE if own else CREATE_UNVECTORED)
        connection.exec_driver_sql(CREATE_TEXTS)
        connection.exec_driver_sql(CREATE_PASSAGES)
        if own:
            connection.exec_driver_sql(INSERT, [*FUSION_STORED, *((*each, None) for each in LEFT_OUT)])
        else:
            connection.exec_driver_sql(
                'INSERT INTO dtb_test_vec_items (id, label, team, active) VALUES (?, ?, ?, ?)',
                [*FUSION_PARENTS, *LEFT_OUT],
            )
            connection.exec_driver_sql(
                INSERT_TEXTS,
                [
                    (key, owner, None, None if vector is None else blob(cast('list[int]', vector)))
                    for key, owner, vector in FUSION_CHILDREN
                ],
            )
        if shape == ANOTHER:
            connection.exec_driver_sql(
                'INSERT INTO dtb_test_vec_passages (id, parent_id, body) VALUES (?, ?, ?)', CHILD_TEXTS
            )
        else:
            connection.exec_driver_sql(INSERT_TEXTS, [(*each, None) for each in CHILD_TEXTS])
    engines.sent.clear()
    source = vectors if own else parents
    child = passages if shape == ANOTHER else texts
    vectored: dict[str, Any] = (
        {} if own else {'child_vectors': ChildVectors(chunks if shape == ANOTHER else texts, 'parent_id')}
    )
    table = SQLTable(
        source,
        COLUMNS,
        base_filter=source.c.team != 'violet',
        vector_search=VectorSearch('embedding', 3, distance='l2', top_k=3),
        full_text_search=FullTextSearch(query or partial(in_body, table=child)),
        child_text=child_text(child),
        **vectored,
    )
    return table, source


@pytest.mark.parametrize('shape', [OWN, ANOTHER, SAME])
async def test_a_query_text_over_child_texts_ranks_each_parent_once_by_its_best_child_under_every_filter(
    sqlite_vec: VecEngines, shape: str
):
    """#643, PRD-F50 over a child table on SQLite: with `child_text`, the full-text ranking's pair is over the child's
    columns, and the text half is the parents with at least one matching child text under the base filter, the scope
    and the request's column search (the parents'), each once and scored by its best text, best first, a tie by the
    parent's key, at most `top_k` parents; the fusion with the nearest rows is by parent (PRD-F50). Through
    `fetch_sync` and `fetch`, `kiwi` answers `CHILD_FUSED`'s reckoning, 4, 3, 2, `recordsTotal` the 7 parents under the
    base filter and the scope and `recordsFiltered` the 3 kept, with the parents' own vectors, and with child vectors
    in another table or in the texts' own (the vector alone answers 4, 2, 3: asserted first). Catches the
    declaration refused or ignored (the parents' text ranked, or none), each mistake `CHILD_FUSED` reckons (a parent
    by its worst or first text, repeated per text, `top_k` cut in texts, a tie by the text's key, a sum of its texts, a
    filter left out of the text half), the counts taken in texts, and child texts that cannot share child vectors'
    table or stand beside them."""
    table, source = child_texted(sqlite_vec, shape)
    params = request(*NAMES, column_search=E_TEAMS)
    scope = source.c.id != 8
    for response in await answered(table, sqlite_vec, params, scope=scope, **nearest(ORIGIN)):
        precondition(ids(response) == [4, 2, 3], f'the vector alone: {ids(response)}')
    for response in await answered(table, sqlite_vec, params, scope=scope, **nearest(ORIGIN), query_text='kiwi'):
        assert (ids(response), response.recordsTotal, response.recordsFiltered) == (CHILD_FUSED, 7, 3)


async def test_the_usage_guides_fts5_recipe_over_chunks_as_printed_ranks_each_parent_by_its_best_chunk(
    sqlite_vec: VecEngines,
):
    """#643, PRD-F50 over a child table on SQLite, docs/usage.md's FTS5 recipe over chunks as printed (`chunk_fts` and
    `by_chunk_words`, run with `chunk` bound to `texts`), over an FTS5 table `chunk_fts` of the child texts
    (`content=`, `content_rowid='id'`) beside child vectors in the same table (`SAME`): through `fetch_sync` and
    `fetch`, `kiwi` answers `CHILD_FUSED`'s reckoning, 4, 3, 2 under every filter (bm25 ranks a shorter text of one
    match first, parent 3's one-word text before its six-word one, and 4's and 6's equal texts alike), and so does
    `SENTENCE`, by its one word a child text holds; each of `FTS5_TEXTS` is answered without an error code. On SQLite,
    `bm25()` inside an aggregate raises `unable to use function bm25 in the requested context` (decision 031), so the
    library scores each child row in a subquery SQLite does not flatten (`LIMIT -1`) and groups after it; this test
    runs the library's statement only. Catches a text half that groups the score directly or lets SQLite flatten its
    subquery (that `OperationalError`), a recipe that no longer runs as printed, that passes the text to MATCH as it is
    (FTS5's syntax error fails the request) or that asks for every word (the sentence matches no chunk, and the vector
    alone answers 4, 2, 3), a block that imports SQLAlchemy's `Column` over the library's, and a score that ranks the
    worse match first."""
    with sqlite_vec.engine.connect() as connection:
        compiled = connection.exec_driver_sql("SELECT sqlite_compileoption_used('ENABLE_FTS5')").scalar_one()
    precondition(compiled == 1, "this Python's SQLite is built without FTS5")
    recipe: dict[str, Any] = {'__name__': 'recipe', 'chunk': texts, 'Column': Column}
    exec(compile(fts5_recipe('chunk_fts'), 'docs/usage.md', 'exec'), recipe)  # noqa: S102
    assert recipe['Column'] is Column, "the block imports a Column over the library's"
    table, source = child_texted(sqlite_vec, SAME, recipe['by_chunk_words'])
    with sqlite_vec.engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE VIRTUAL TABLE chunk_fts USING fts5(body, content='dtb_test_vec_chunks', content_rowid='id')"
        )
        connection.exec_driver_sql("INSERT INTO chunk_fts(chunk_fts) VALUES ('rebuild')")
    params = request(*NAMES, column_search=E_TEAMS)
    scope = source.c.id != 8
    for words in ('kiwi', SENTENCE):
        for response in await answered(table, sqlite_vec, params, scope=scope, **nearest(ORIGIN), query_text=words):
            assert (ids(response), response.recordsTotal, response.recordsFiltered) == (CHILD_FUSED, 7, 3), words
    failed: list[tuple[str, str]] = []
    for words in FTS5_TEXTS:
        outcomes = await refused(table, sqlite_vec, params, scope=scope, **nearest(ORIGIN), query_text=words)
        failed += [(words, repr(each)) for each in outcomes if each is not None]
        if not failed:  # answered, and by the text half: a refusal before MATCH would leave the recipe untried
            responses = await answered(table, sqlite_vec, params, scope=scope, **nearest(ORIGIN), query_text=words)
            failed += [(words, str(each.errorCode)) for each in responses if each.errorCode is not None]
    assert failed == []


# -- a query text alone: the rows its full-text ranking matches, best first (PRD-F50, #603) --------------------------
# The text half of the fusion above, answered without a query vector: at most `top_k` of the rows the condition
# matches under every filter, best score first, a tie by the key. tests/test_sql_ranked.py holds it on every dialect,
# 1,000 kept rows and a bounded count among it; these hold SQLite's FTS5, child texts and what the statements carry.

#: Each case's text, column search and rows, reckoned by hand with `instr` over `FUSION_STORED` (`top_k` 3): the text's
#: position in the label, then the key
ALONE = [
    # `kiwi` at 1 in 1, at 3 in 5, at 4 in 2
    pytest.param('kiwi', {}, [1, 5, 2], id='best score first'),
    # `i` at 2 in 1 and 3, at 3 in 6, at 4 in 4 and 5, at 5 in 2: six matches, cut at top_k, a tie by the key
    pytest.param('i', {}, [1, 3, 6], id='a tie by the key, cut at top_k'),
    # red rows 2, 3, 5, 6: `kiwi` at 3 in 5, at 4 in 2
    pytest.param('kiwi', {'team': {'value': 'red'}}, [5, 2], id='a column search, fewer rows than top_k'),
]
#: The two declarations a text alone is answered on: `top_k` 3 declared on the full-text ranking, or None beside
#: `VectorSearch`'s 3, which it takes
DECLARED_ALONE = [
    pytest.param(lambda: SQLTable(vectors, COLUMNS, full_text_search=words_search(instr, 3)), id='no vector_search'),
    pytest.param(fusing, id="beside vector_search, VectorSearch's top_k"),
]


@pytest.mark.parametrize('declared', DECLARED_ALONE)
@pytest.mark.parametrize(('words', 'column_search', 'expected'), ALONE)
async def test_a_query_text_alone_answers_the_top_k_matches_best_score_first_then_by_the_key_on_sqlite(
    sqlite_vec: VecEngines,
    declared: Callable[[], SQLTable],
    words: str,
    column_search: dict[str, dict[str, Any]],
    expected: list[int],
):
    """PRD-F50 (#603) on SQLite: a query text without a query vector, on a table without `vector_search` (`top_k` 3
    declared on `FullTextSearch`) and on one beside it (None, which takes `VectorSearch`'s 3), is answered through
    `fetch_sync` and `fetch` with the text half alone: the rows `instr` matches under the request's filter, best
    score first, a tie by the key, at most `top_k`, in that order with no applied order (`ALONE` holds each case's
    reckoning); `recordsTotal` is every row, `recordsFiltered` the rows kept. Catches the text refused without a vector
    (the release before #603) or ignored (every row), the matches ordered by the key or worst first, a tie by the key
    descending, the cut not taken or taken before the filter, `top_k` read otherwise than declared (100 beside
    `VectorSearch`'s 3), and `recordsFiltered` read as the matches, as `top_k` or as the rows the filters leave."""
    stored(sqlite_vec, FUSION_STORED)
    params = request(*NAMES, column_search=column_search)
    for response in await answered(declared(), sqlite_vec, params, query_text=words):
        assert (ids(response), response.recordsTotal, response.recordsFiltered) == (expected, 6, len(expected))


#: `FUSION_STORED` and three rows whose label is `kiwi` (its best match, at 1), each left out by one filter of the test
#: below: 7 by the base filter (`violet`), 8 by the scope, 9 by the column search `e` (`tan`)
ALONE_LEFT_OUT: list[Stored] = [
    (7, 'kiwi', 'violet', True, None),
    (8, 'kiwi', 'teal', True, None),
    (9, 'kiwi', 'tan', True, None),
]


async def test_a_query_text_alone_is_ranked_among_the_rows_the_base_filter_the_scope_and_the_request_leave(
    sqlite_vec: VecEngines,
):
    """PRD-F50 (#603), PRD-F31 on SQLite: the text half alone is taken among the rows the base filter (`team` not
    `violet`), the scope (`id` not 8) and the column search (`team` holding `e`) leave, through `fetch_sync` and
    `fetch`: `kiwi` answers 1, 5, 2 (`ALONE`'s first case), `recordsTotal` the 7 rows the base filter and the scope
    leave, `recordsFiltered` 3. Catches any one of the three left out of the text half, which puts its row, a `kiwi`
    at 1, second (1, 7, 5; 1, 8, 5; 1, 9, 5)."""
    stored(sqlite_vec, [*FUSION_STORED, *ALONE_LEFT_OUT])
    table = SQLTable(vectors, COLUMNS, base_filter=vectors.c.team != 'violet', full_text_search=words_search(instr, 3))
    params = request(*NAMES, column_search=E_TEAMS)
    for response in await answered(table, sqlite_vec, params, scope=vectors.c.id != 8, query_text='kiwi'):
        assert (ids(response), response.recordsTotal, response.recordsFiltered) == ([1, 5, 2], 7, 3)


async def test_searchpanes_counts_are_read_within_a_query_text_alones_rows_and_the_last_pane_within_its_own(
    sqlite_vec: VecEngines,
):
    """PRD-R8, PRD-F50 (#603) on SQLite: in the cascade mode, with team `red` selected last and the text `kiwi` alone
    (`top_k` 3), the rows are the red ones it keeps (5, 2); `active`'s counts are read within them (true 2, false 0,
    its empty entry 0), and team's, the pane `searchPanesLast` names, within the text's own rows without its selection
    (1, 5, 2: blue 1, red 2), while each `total` stays every row's, through `fetch_sync` and `fetch`. Catches counts
    taken over the rows the filters leave, as without a text (false 1, the empty entry 1, red 4, blue 2)."""
    stored(sqlite_vec, FUSION_STORED)
    table = SQLTable(
        vectors,
        [Column('id'), Column('team', options=True), Column('active', options=True)],
        full_text_search=words_search(instr, 3),
    )
    params = request('id', 'team', 'active', searchPanes={'team': ['red']}, searchPanesLast='team', **CASCADE)
    for response in await answered(table, sqlite_vec, params, query_text='kiwi'):
        assert ids(response) == [5, 2]
        lists = {
            name: {entry['value']: (entry['total'], entry['count']) for entry in entries}
            for name, entries in listed(response).items()
        }
        assert lists == {
            'team': {'blue': (2, 1), 'red': (4, 2)},
            'active': {'true': (3, 2), 'false': (2, 0), None: (1, 0)},
        }


async def test_a_query_text_alones_rows_are_ordered_by_an_applied_order_and_paged_by_start_and_length(
    sqlite_vec: VecEngines,
):
    """PRD-F50 (#603), PRD-O11 on SQLite: the rows `i` keeps (1, 3, 6 of its six matches, `ALONE`'s second case) come
    in an applied order, the key descending (6, 3, 1), and a page of one row from the second is the second row kept
    (3), `recordsFiltered` the 3 rows kept in both, through `fetch_sync` and `fetch`. Catches an applied order
    ignored, one applied before the cut (the three largest keys that match, 6, 5, 4), and a page cut before the
    ranking or out of its order (2)."""
    stored(sqlite_vec, FUSION_STORED)
    table = SQLTable(vectors, COLUMNS, full_text_search=words_search(instr, 3))
    cases = [
        (request(*NAMES, order=[{'column': 0, 'dir': 'desc'}]), [6, 3, 1]),
        (request(*NAMES, start=1, length=1), [3]),
    ]
    for params, expected in cases:
        for response in await answered(table, sqlite_vec, params, query_text='i'):
            assert (ids(response), response.recordsFiltered) == (expected, 3)


async def test_the_usage_guides_fts5_recipe_as_printed_ranks_a_text_alone_by_bm25_and_answers_any_text(
    sqlite_vec: VecEngines,
):
    """PRD-F50 (#603) on SQLite, docs/usage.md's FTS5 recipe as printed (`documents_fts` and `by_words`, run with
    `documents_table` bound to `vectors`) on a table without `vector_search`: through `fetch_sync` and `fetch`, `kiwi`
    alone answers the FTS5 table's own order by `bm25()`, then the key (asserted first: 1, the shortest label, then 2
    and 5, of one length, tied), `recordsFiltered` 3, and each of `FTS5_TEXTS` is answered without an error code.
    Catches a text-alone statement that reads `bm25()` outside the statement whose FROM names the FTS5 table with its
    MATCH (SQLite's `unable to use function bm25 in the requested context`), a score read the wrong way (5 or 2 first),
    and a recipe whose text reaches MATCH as typed."""
    with sqlite_vec.engine.connect() as connection:
        compiled = connection.exec_driver_sql("SELECT sqlite_compileoption_used('ENABLE_FTS5')").scalar_one()
    precondition(compiled == 1, "this Python's SQLite is built without FTS5")
    stored(sqlite_vec, FUSION_STORED)
    with sqlite_vec.engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE VIRTUAL TABLE documents_fts USING fts5(label, content='dtb_test_vec_items', content_rowid='id')"
        )
        connection.exec_driver_sql("INSERT INTO documents_fts(documents_fts) VALUES ('rebuild')")
        ranked = connection.exec_driver_sql(
            'SELECT rowid FROM documents_fts WHERE documents_fts MATCH \'"kiwi"\' ORDER BY bm25(documents_fts), rowid'
        ).scalars()
        precondition(list(ranked) == [1, 2, 5], 'FTS5 ranks the labels of `kiwi` otherwise')
    sqlite_vec.sent.clear()
    scope: dict[str, Any] = {'__name__': 'recipe', 'documents_table': vectors}
    exec(compile(fts5_recipe(), 'docs/usage.md', 'exec'), scope)  # noqa: S102
    table = SQLTable(vectors, COLUMNS, full_text_search=words_search(scope['by_words'], 3))
    for response in await answered(table, sqlite_vec, request(*NAMES), query_text='kiwi'):
        assert (ids(response), response.recordsFiltered) == ([1, 2, 5], 3)
    failed: list[tuple[str, str]] = []
    for words in FTS5_TEXTS:
        outcomes = await refused(table, sqlite_vec, request(*NAMES), query_text=words)
        failed += [(words, repr(each)) for each in outcomes if each is not None]
        if not failed:  # answered, and by the text half: a refusal before MATCH would leave the recipe untried
            responses = await answered(table, sqlite_vec, request(*NAMES), query_text=words)
            failed += [(words, str(each.errorCode)) for each in responses if each.errorCode is not None]
    assert failed == []


async def test_a_query_text_alone_over_child_texts_ranks_each_parent_once_by_its_best_child_on_sqlite(
    sqlite_vec: VecEngines,
):
    """PRD-F50 over a child table (#643) alone (#603) on SQLite: with `child_text` and no `vector_search`, `kiwi` is
    answered through `fetch_sync` and `fetch` with the parents that have a matching child text under the base filter,
    the scope and the column search, each once by its best text, best first, a tie by the parent's key, at most
    `top_k` (3): 3 (its text at 1), 2 (at 3), 4 (at 7, tied with 6, the lower key), `recordsTotal` the 7 parents the
    base filter and the scope leave and `recordsFiltered` 3 (`CHILD_TEXTS`). Catches a parent ranked by its worst text
    (2, 4, 6), repeated per text (3, 2, 2), the cut taken in texts (3, 2), a tie by the text's key (3, 2, 6), and a
    filter left out (7, 8 or 9, whose text is at 1, first)."""
    _, source = child_texted(sqlite_vec, OWN)
    table = SQLTable(
        source,
        COLUMNS,
        base_filter=source.c.team != 'violet',
        full_text_search=words_search(partial(in_body, table=texts), 3),
        child_text=child_text(texts),
    )
    params = request(*NAMES, column_search=E_TEAMS)
    for response in await answered(table, sqlite_vec, params, scope=source.c.id != 8, query_text='kiwi'):
        assert (ids(response), response.recordsTotal, response.recordsFiltered) == ([3, 2, 4], 7, 3)


async def test_a_query_text_alone_is_bound_and_no_statement_message_or_log_line_holds_it(
    sqlite_vec: VecEngines, caplog: pytest.LogCaptureFixture
):
    """PRD-F50 (#603), PRD-A6 on SQLite: through `fetch_sync` and `fetch`, a query text alone (`zq8`), which every label
    holds, is bound: the requests are answered (3 rows), every one binds the text, no statement's text holds it, no
    log line of the library holds it at DEBUG, nor does the message of the user's mistake in it (`zq8` with a control
    character). Catches the text rendered into the SQL of the text-alone path (a literal, `literal_execute`, or the
    app's query called with the text, not the table's bind parameter) and a log line or message that quotes it. It
    cannot see a log line or message of a path it does not run, nor the database's own error (decision 030, point
    3)."""
    caplog.set_level(logging.DEBUG, logger='datatables_backend')
    stored(sqlite_vec, [row(key, 'crimson', None, label=f'{UNSAID_TEXT} item {key}') for key in range(1, 6)])
    table = SQLTable(vectors, COLUMNS, full_text_search=words_search(instr, 3))
    binding: list[bool] = []
    with Session(sqlite_vec.engine) as session:
        synced = table.fetch_sync(request(*NAMES), session, query_text=UNSAID_TEXT)
    binding.append(any(UNSAID_TEXT in tuple(parameters) for _, parameters, _ in sqlite_vec.sent))
    sent_sync = len(sqlite_vec.sent)
    async with AsyncSession(sqlite_vec.async_engine) as async_session:
        fetched = await table.fetch(request(*NAMES), async_session, query_text=UNSAID_TEXT)
    binding.append(any(UNSAID_TEXT in tuple(parameters) for _, parameters, _ in sqlite_vec.sent[sent_sync:]))
    assert [len(ids(synced)), len(ids(fetched))] == [3, 3]
    assert binding == [True, True], sqlite_vec.statements()
    mistaken = await answered(table, sqlite_vec, request(*NAMES), query_text=f'{UNSAID_TEXT}\x07')
    precondition([each.errorCode for each in mistaken] == ['invalid_character'] * 2, f'answered {mistaken}')
    assert [each for each in sqlite_vec.statements() if UNSAID_TEXT in each] == []
    assert UNSAID_TEXT not in logged_by_library(caplog)
    assert [str(each.error) for each in mistaken if UNSAID_TEXT in str(each.error)] == []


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


# -- the distance and the nearest child's columns as row fields (#602) ------------------------------------------------

#: The row field of each row's distance to the query vector (#602)
DISTANCE = 'distance'
#: A child vector whose distance comes back NULL under the test's distance, stored as the test's ``undistanced``
UNDISTANCED = 'no distance'
#: A child row: its key among its parent's children, its parent, its text, its time and its vector (a list, None, or
#: `UNDISTANCED`)
type Noted = tuple[int, int, str, str, object]
#: The child columns shown: the nearest child's text under another name, and its time, which a JSON answer writes with
#: a `T` where SQLite holds a space
NOTED_COLUMNS = [Column('chunk_text', field='body'), Column('written')]
#: The fields the row of a table with `NOTED_COLUMNS` and the distance column carries beside its own
NOTED_FIELDS = (DISTANCE, 'chunk_text', 'written')


def noted_table(key: str, *, with_parent: bool) -> Table:
    """The child table of the tests below, keyed by its column ``key``, with its parent where ``with_parent``: a
    parent, a text, a time and a vector."""
    return Table(
        'dtb_test_vec_chunks',
        MetaData(),
        SQLColumn(key, Integer, primary_key=True, autoincrement=False),
        SQLColumn('parent_id', Integer, primary_key=with_parent, autoincrement=False),
        SQLColumn('body', String(40)),
        SQLColumn('written', DateTime),
        SQLColumn('embedding', LargeBinary),
    )


@dataclass(frozen=True)
class ChildShape:
    """How the child table is keyed: its CREATE, its table, its INSERT of a child (its key first), the key a child of
    a parent stores, and the options of `ChildVectors` it needs."""

    create: str
    table: Table
    insert: str
    stored_key: Callable[[int, int], int]
    options: dict[str, Any]


#: A key of its own, `id`, unique over the table and no rowid (`INT`, not `INTEGER`), so a scan reads the rows in the
#: order they were stored, not by the key: `ChildVectors` takes the primary key
OWN_KEY = ChildShape(
    'CREATE TABLE dtb_test_vec_chunks (id INT PRIMARY KEY, parent_id INTEGER, body TEXT, written DATETIME, '
    'embedding BLOB)',
    noted_table('id', with_parent=False),
    'INSERT INTO dtb_test_vec_chunks (id, parent_id, body, written, embedding) VALUES (?, ?, ?, ?, ?)',
    lambda parent, key: parent * 100 + key,
    {},
)
#: Keyed by the parent and a position, which repeats across parents: `unique_key='position'`
POSITIONED = ChildShape(
    'CREATE TABLE dtb_test_vec_chunks (position INTEGER, parent_id INTEGER, body TEXT, written DATETIME, '
    'embedding BLOB, PRIMARY KEY (parent_id, position))',
    noted_table('position', with_parent=True),
    'INSERT INTO dtb_test_vec_chunks (position, parent_id, body, written, embedding) VALUES (?, ?, ?, ?, ?)',
    lambda _, key: key,
    {'unique_key': 'position'},
)
CHILD_SHAPES = [
    pytest.param(OWN_KEY, id="the child's key of one column"),
    pytest.param(POSITIONED, id="a position unique among a parent's children"),
]

#: Parents 1 to 5, `crimson` and active, each label `label_of` its key
NOTED_PARENTS: list[Parent] = [(key, label_of(key), 'crimson', True) for key in range(1, 6)]
#: Their children, in the order they are stored: 1's nearest has the higher key; 2's two tie (one vector), the lower
#: key's text sorting last and stored last; 3's usable child beside one without a distance and one without a vector,
#: each of a lower key; 4's nearest beside a far child at the position of 1's nearest, and 1's farther child, stored
#: last, at the position of 4's nearest; 5 with no usable child
NOTED_CHILDREN: list[Noted] = [
    (3, 1, 'p1 far', '2024-01-03 10:30:00', [-4, -1, 0]),
    (7, 1, 'p1 nearest', '2024-01-07 10:30:00', [1, 0, 0]),
    (9, 2, 'a tie, the higher key', '2024-02-09 10:30:00', [3, 1, 1]),
    (5, 2, 'z tie, the lower key', '2024-02-05 10:30:00', [3, 1, 1]),
    (1, 3, 'p3 without a distance', '2024-03-01 10:30:00', UNDISTANCED),
    (2, 3, 'p3 without a vector', '2024-03-02 10:30:00', None),
    (8, 3, 'p3 usable', '2024-03-08 10:30:00', [2, 2, 0]),
    (7, 4, 'p4 far', '2024-04-07 10:30:00', [-4, 0, 0]),
    (4, 4, 'p4 nearest', '2024-04-04 10:30:00', [0, 1, 0]),
    (1, 5, 'p5 without a distance', '2024-05-01 10:30:00', UNDISTANCED),
    (2, 5, 'p5 without a vector', '2024-05-02 10:30:00', None),
    (4, 1, "p1 far, at 4's position", '2024-01-04 10:30:00', [-4, -1, 0]),
]


def noted_family(
    engines: VecEngines,
    shape: ChildShape,
    parent_rows: Sequence[Parent],
    children: Sequence[Noted],
    undistanced: list[float],
) -> None:
    """``parent_rows`` in a new `dtb_test_vec_items` and ``children`` in a new `dtb_test_vec_chunks` of ``shape``, each
    `UNDISTANCED` vector stored as ``undistanced``, through the sync engine; what that sent is forgotten."""
    with engines.engine.begin() as connection:
        connection.exec_driver_sql(CREATE_UNVECTORED)
        connection.exec_driver_sql(shape.create)
        connection.exec_driver_sql(
            'INSERT INTO dtb_test_vec_items (id, label, team, active) VALUES (?, ?, ?, ?)', [*parent_rows]
        )
        connection.exec_driver_sql(
            shape.insert,
            [
                (
                    shape.stored_key(owner, key),
                    owner,
                    body,
                    written,
                    None
                    if vector is None
                    else blob(undistanced if vector == UNDISTANCED else cast('list[int]', vector)),
                )
                for key, owner, body, written, vector in children
            ],
        )
    engines.sent.clear()


def by_nearest_child(shape: ChildShape, **options: Any) -> SQLTable:
    """`parents` over child vectors in ``shape``'s table, showing `NOTED_COLUMNS` of the nearest child and the distance
    (#602); `full_text_search` and `row_hooks` go to the table, the rest of ``options`` to `VectorSearch`."""
    table_options = {name: options.pop(name) for name in ('full_text_search', 'row_hooks') if name in options}
    return SQLTable(
        parents,
        COLUMNS,
        vector_search=VectorSearch('embedding', 3, distance_column=DISTANCE, **options),
        child_vectors=ChildVectors(shape.table, 'parent_id', columns=NOTED_COLUMNS, **shape.options),
        **table_options,
    )


def nearest_noted(children: Sequence[Noted], distance: Distance) -> dict[int, tuple[float, Noted]]:
    """Each parent's least distance to `QUERY` among its children with a usable vector, and that child, a tie by the
    child's key: what its row shows (#602)."""
    best: dict[int, tuple[float, Noted]] = {}
    for child in children:
        key, owner, _, _, vector = child
        gap = pgvector_distance(distance, vector, QUERY) if isinstance(vector, list) else None
        if gap is not None and (owner not in best or (gap, key) < (best[owner][0], best[owner][1][0])):
            best[owner] = (gap, child)
    return best


async def test_a_scope_that_is_false_shows_nothing_beside_a_distance_of_the_nearest_child(sqlite_vec: VecEngines):
    """PRD-F31: `scope=False`, as `user.is_admin` gives it, beside child vectors and a distance. Catches an error."""
    noted_family(sqlite_vec, OWN_KEY, NOTED_PARENTS, NOTED_CHILDREN, [0.0, 0.0, 0.0])
    for response in await answered(
        by_nearest_child(OWN_KEY), sqlite_vec, request(*NAMES), scope=False, **nearest(QUERY)
    ):
        assert (response.data, response.recordsTotal, response.recordsFiltered) == ([], 0, 0)


def close_to(gap: float | None) -> object:
    """``gap`` as a distance sqlite-vec computes in float32 equals it, None as None."""
    return None if gap is None else pytest.approx(gap, rel=1e-6, abs=1e-6)


@pytest.mark.parametrize('distance', ['cosine', 'l2'])
async def test_each_row_carries_its_distance_to_the_query_vector_under_every_order_and_page(
    sqlite_vec: VecEngines, distance: Distance
):
    """#602, PRD-D25, PRD-O10 on SQLite: a table that declares `distance_column` answers a query vector, through
    `fetch_sync` and `fetch`, with each row's distance under that name, as the declared distance defines it (cosine,
    l2), nearest first, under a client's order (by label) and on each page of the draw, the base filter, the scope and
    the request's filter leaving out a row at the query each. Catches today's unknown keyword, the distance of another
    operator, and a distance read from another row than its own (by the place in the draw where the page is ordered or
    cut otherwise)."""
    table = SQLTable(
        vectors,
        COLUMNS,
        base_filter=vectors.c.active.is_(True),
        vector_search=VectorSearch('embedding', 3, distance=distance, top_k=4, distance_column=DISTANCE),
    )
    stored(sqlite_vec, NEAR_ROWS)
    drawn = nearest_of(KEPT, distance, 4)
    by_label = sorted(drawn, key=label_of)
    label_order = [{'column': 1, 'dir': 'asc'}]
    cases = [
        ('the whole draw', request(*NAMES, column_search=CRIMSON), drawn),
        ('its second page of 2', request(*NAMES, column_search=CRIMSON, start=2, length=2), drawn[2:]),
        ('ordered by label', request(*NAMES, column_search=CRIMSON, order=label_order), by_label),
        (
            'ordered by label from 1, 2 rows',
            request(*NAMES, column_search=CRIMSON, order=label_order, start=1, length=2),
            by_label[1:3],
        ),
    ]
    for case, params, keys in cases:
        expected = [(key, close_to(pgvector_distance(distance, KEPT[key], QUERY))) for key in keys]
        for response in await answered(table, sqlite_vec, params, scope=vectors.c.id != 11, **nearest(QUERY)):
            assert [(row['id'], row[DISTANCE]) for row in response.data] == expected, case


@pytest.mark.parametrize('shape', CHILD_SHAPES)
@pytest.mark.parametrize(('distance', 'undistanced'), UNDISTANCED_CASES)
async def test_each_row_carries_its_nearest_usable_childs_columns_and_distance_under_every_order_and_page(
    sqlite_vec: VecEngines, shape: ChildShape, distance: Distance, undistanced: list[float]
):
    """#602, PRD-D26 on SQLite: under child vectors that declare child columns, each row of `fetch_sync` and `fetch`
    carries, in `to_dict()`'s JSON values, its distance and the columns of its nearest child with a usable vector: a
    tie on distance by the child's key ascending (2's lower key, stored last and its text sorting last), never a child
    whose vector is NULL or whose distance is NULL (3's, of the lower keys: SQLite sorts NULL first), with a key that
    need be unique only among one parent's children (a position) or the child table's own key; nearest first, under a
    client's order (by label), on a page from the second row; a parent with no usable child (5) takes no part; and a
    global search for a word only a child's text holds finds no row, as a child column is never searched. Catches a
    child picked by the order it was stored, by its text, by the highest key or by a NULL distance, the child's
    position joined without its parent or with an earlier one (4's far child at 1's nearest's position, 1's at 4's), a
    child's time sent as the text
    SQLite holds, the fields of another row of the page, and a child column searched."""
    noted_family(sqlite_vec, shape, NOTED_PARENTS, NOTED_CHILDREN, undistanced)
    best = nearest_noted(NOTED_CHILDREN, distance)
    precondition(sorted(best) == [1, 2, 3, 4], f'the parents with a usable child are {sorted(best)}')
    drawn = sorted(best, key=lambda key: (best[key][0], key))
    by_label = sorted(drawn, key=label_of)
    label_order = [{'column': 1, 'dir': 'asc'}]
    cases = [
        ('nearest first', request(*NAMES), drawn),
        ('a page of 2 from the second', request(*NAMES, start=1, length=2), drawn[1:3]),
        ('ordered by label', request(*NAMES, order=label_order), by_label),
        (
            'ordered by label, 2 rows from the second',
            request(*NAMES, order=label_order, start=1, length=2),
            by_label[1:3],
        ),
        ('a word only a child text holds', request(*NAMES, search={'value': 'tie', 'regex': False}), []),
    ]
    table = by_nearest_child(shape, distance=distance)
    for case, params, keys in cases:
        expected = [
            {
                'id': key,
                'label': label_of(key),
                'team': 'crimson',
                DISTANCE: close_to(best[key][0]),
                'chunk_text': best[key][1][2],
                'written': best[key][1][3].replace(' ', 'T'),
            }
            for key in keys
        ]
        for response in await answered(table, sqlite_vec, params, **nearest(QUERY)):
            assert response.to_dict()['data'] == expected, case


async def test_a_child_that_is_a_join_ties_by_its_primary_key_of_one_column_as_the_join_names_it(
    sqlite_vec: VecEngines,
):
    """#602, PRD-D26 on SQLite: a child table that is a join of the chunk table with its own rows (the shape of a
    joined-table inheritance), whose primary key reduces to one column, answers a query vector without a `unique_key`
    with each row's nearest usable child's columns and distance, as the chunk table alone does. A join names its
    columns `<table>_<column>`, where its primary key's column keeps the table's own name. Catches the tie column looked
    up by the table's name in the join, which raised `KeyError` on every request with a query vector."""
    noted_family(sqlite_vec, OWN_KEY, NOTED_PARENTS, NOTED_CHILDREN, [0, 0, 0])
    best = nearest_noted(NOTED_CHILDREN, 'cosine')
    chunk = OWN_KEY.table
    texts = chunk.alias('dtb_texts')
    joined = chunk.join(texts, texts.c.id == chunk.c.id)
    table = SQLTable(
        parents,
        COLUMNS,
        vector_search=VectorSearch('dtb_test_vec_chunks_embedding', 3, distance_column=DISTANCE),
        child_vectors=ChildVectors(
            joined, 'dtb_test_vec_chunks_parent_id', columns=[Column('chunk_text', field='dtb_texts_body')]
        ),
    )
    drawn = sorted(best, key=lambda key: (best[key][0], key))
    expected = [{'id': key, DISTANCE: close_to(best[key][0]), 'chunk_text': best[key][1][2]} for key in drawn]
    for response in await answered(table, sqlite_vec, request(*NAMES), **nearest(QUERY)):
        assert [{name: row[name] for name in ('id', DISTANCE, 'chunk_text')} for row in response.data] == expected


#: `FUSION_ROWS` as parents of child vectors: each vector a child `near` beside a `far` one; parent 1, which has no
#: vector, a child without a vector and one without a distance under l2 (a NaN element)
FUSION_NOTED: list[Noted] = [
    (1, 1, 'none 1', '2024-06-01 10:30:00', None),
    (2, 1, 'no distance 1', '2024-06-01 10:30:00', UNDISTANCED),
    *((1, each['id'], f'near {each["id"]}', '2024-06-02 10:30:00', each['v']) for each in FUSION_ROWS if each['v']),
    *((2, each['id'], f'far {each["id"]}', '2024-06-03 10:30:00', [50, 0, 0]) for each in FUSION_ROWS if each['v']),
]
#: Each fusion row's distance to `ORIGIN` under l2: its vector's first element
FUSION_GAPS = {each['id']: None if each['v'] is None else float(each['v'][0]) for each in FUSION_ROWS}


def fused_with_fields(engines: VecEngines, shape: str) -> tuple[SQLTable, tuple[str, ...]]:
    """The fusion rows on their own vector column or as parents of child vectors (`FUSION_NOTED`), `top_k` 3 under l2
    with `instr`, declaring the distance column and, under child vectors, `NOTED_COLUMNS`; and the fields #602 adds."""
    if shape == 'own column':
        stored(engines, FUSION_STORED)
        own = SQLTable(
            vectors,
            COLUMNS,
            vector_search=VectorSearch('embedding', 3, distance='l2', top_k=3, distance_column=DISTANCE),
            full_text_search=FullTextSearch(instr),
        )
        return own, (DISTANCE,)
    noted_family(engines, OWN_KEY, FUSION_PARENTS, FUSION_NOTED, [math.nan, 1, 0])
    texted = by_nearest_child(
        OWN_KEY, distance='l2', top_k=3, full_text_search=FullTextSearch(partial(instr, table=parents))
    )
    return texted, NOTED_FIELDS


FUSED_SHAPES = ['own column', 'child vectors']


@pytest.mark.parametrize('shape', FUSED_SHAPES)
async def test_a_request_without_a_query_vector_carries_the_fields_as_none_on_every_row(
    sqlite_vec: VecEngines, shape: str
):
    """#602: a table that declares the distance column (and child columns) answers every request with rows of one
    shape: a plain request, a ranked list and a query text alone carry each field as None on every row, through
    `fetch_sync` and `fetch`, the rows being those each request answers. Catches a field left out where no vector was
    given (a row shape that changes from one request to the next), and a value read without a query vector."""
    table, fields = fused_with_fields(sqlite_vec, shape)
    cases = [
        ('a plain request', {}, [1, 2, 3, 4, 5, 6]),
        ('a ranked list', {'ranked': [5, 2]}, [5, 2]),
        ('a query text alone', {'query_text': 'kiwi'}, [1, 5, 2]),
    ]
    for case, keywords, keys in cases:
        for response in await answered(table, sqlite_vec, request(*NAMES), **keywords):
            shown = [(row['id'], *(row.get(name, 'missing') for name in fields)) for row in response.data]
            assert shown == [(key, *(None for _ in fields)) for key in keys], case


@pytest.mark.parametrize('shape', FUSED_SHAPES)
async def test_a_row_the_text_half_alone_finds_carries_its_own_distance_and_nearest_child(
    sqlite_vec: VecEngines, shape: str
):
    """#602, PRD-F50 on SQLite: with a query text beside the query vector (`FUSED`'s `kiwi`, alone and among `red`),
    each row of `fetch_sync` and `fetch` carries its distance (and its nearest child's columns) whichever half found
    it: 5, which the text alone finds among `red`, its own (9, `near 5`); 1, which the text alone finds and which has
    no usable vector (NULL on its own column; a NULL and a NaN element as its children), None for each field. Catches a
    row the text half found given None though it has a vector, and a row without a usable vector given a child's
    columns."""
    table, _ = fused_with_fields(sqlite_vec, shape)
    shown = (DISTANCE,) if shape == 'own column' else (DISTANCE, 'chunk_text')
    red = {'team': {'value': 'red'}}
    for column_search, keys in (({}, [2, 4, 1]), (red, [2, 5, 3])):
        reckoned = {key: (close_to(FUSION_GAPS[key]), None if key == 1 else f'near {key}') for key in keys}
        expected = [(key, *reckoned[key][: len(shown)]) for key in keys]
        params = request(*NAMES, column_search=column_search)
        for response in await answered(table, sqlite_vec, params, **nearest(ORIGIN), query_text='kiwi'):
            assert [(row['id'], *(row[name] for name in shown)) for row in response.data] == expected


async def test_a_row_the_text_half_finds_whose_vector_has_no_distance_carries_none(sqlite_vec: VecEngines):
    """#602, PRD-F49, PRD-F50: under cosine a zero vector has no distance (sqlite-vec gives NULL), so its row is among no
    nearest rows; found by the query text, it is a row of the answer with None as its distance, beside the row at the
    query, through `fetch_sync` and `fetch`. Catches the NULL read as a number, which fails the whole answer."""
    stored(sqlite_vec, [row(1, 'red', [0, 0, 0], label='kiwi'), row(2, 'red', [1, 0, 0], label='fig')])
    table = SQLTable(
        vectors,
        COLUMNS,
        vector_search=VectorSearch('embedding', 3, distance='cosine', distance_column=DISTANCE),
        full_text_search=FullTextSearch(instr),
    )
    for response in await answered(table, sqlite_vec, request(*NAMES), **nearest([1, 0, 0]), query_text='kiwi'):
        assert [(each['id'], each[DISTANCE]) for each in response.data] == [(2, 0.0), (1, None)]


#: Two vectors whose l2 distance sqlite-vec computes as infinity (each near float32's largest), the second the query
FAR_APART = ([3e38, 0, 0], [-3e38, 0, 0])


async def test_a_distance_that_is_no_finite_number_is_none_in_the_rows_themselves(sqlite_vec: VecEngines):
    """#602, PRD-R1, PRD-D26: a distance that is no finite number (sqlite-vec's l2 between `FAR_APART`'s vectors,
    infinity) is None in `response.data` itself, through `fetch_sync` and `fetch`, beside the finite distance of the
    row at the query; the row stays in the answer, as it does without the declaration. Under child vectors the row
    keeps its nearest child's columns: the child is the nearest, and only its number is unusable. Catches infinity
    passed on as the row's value, which `to_dict` alone would turn into None, so an app reading `data` or a hook would
    get it, and the nearest child's columns cleared with the distance."""
    far, query = FAR_APART
    stored(sqlite_vec, [row(1, 'crimson', far), row(2, 'crimson', query)])
    table = searching(distance='l2', distance_column=DISTANCE)
    for response in await answered(table, sqlite_vec, request(*NAMES), **nearest(query)):
        assert [(each['id'], each[DISTANCE]) for each in response.data] == [(2, 0.0), (1, None)]
    children: list[Noted] = [
        (1, 1, 'p1 far off', '2024-01-01 10:30:00', far),
        (1, 2, 'p2 at the query', '2024-02-01 10:30:00', query),
    ]
    with sqlite_vec.engine.begin() as connection:
        connection.exec_driver_sql('DROP TABLE dtb_test_vec_items')
    noted_family(sqlite_vec, OWN_KEY, NOTED_PARENTS[:2], children, [0, 0, 0])
    child_table = by_nearest_child(OWN_KEY, distance='l2')
    expected = [(2, 0.0, 'p2 at the query'), (1, None, 'p1 far off')]
    for response in await answered(child_table, sqlite_vec, request(*NAMES), **nearest(query)):
        assert [(each['id'], each[DISTANCE], each['chunk_text']) for each in response.data] == expected


def axis(*places: int) -> list[float]:
    """A vector of the guide's 1,536 dimensions, 1 at each of ``places`` and 0 elsewhere."""
    return [1.0 if place in places else 0.0 for place in range(1536)]


async def test_the_usage_guides_row_fields_declaration_as_printed_shows_the_distance_and_the_nearest_chunk(
    sqlite_vec: VecEngines,
):
    """#602, PRD-D26: docs/usage.md's declaration of the distance and the nearest chunk's columns, run as printed
    (`document` and `chunk` bound to tables of this test, vectors of its 1,536 dimensions under its default cosine),
    answers the query vector `axis(0)` with each document's distance and its nearest chunk's `text` as `chunk_text`
    and `page`, nearest first, through `fetch_sync` and `fetch`: 1 by its chunk at the query (its other chunk is
    orthogonal), 2 by its one chunk at 45 degrees; 3, without chunks, is not found. Catches a block that no longer
    builds as printed (a field or a keyword renamed) and a guide whose fields are not what its prose says."""
    blocks = [
        each
        for each in re.findall(r'```python\n(.*?)```', USAGE, re.DOTALL)
        if "distance_column='distance'" in each and 'ChildVectors(' in each
    ]
    precondition(len(blocks) == 1, f'docs/usage.md holds {len(blocks)} blocks of the row fields')
    document = Table(
        'dtb_test_vec_items',
        MetaData(),
        SQLColumn('id', Integer, primary_key=True, autoincrement=False),
        SQLColumn('title', String(20)),
    )
    chunk = Table(
        'dtb_test_vec_chunks',
        MetaData(),
        SQLColumn('id', Integer, primary_key=True, autoincrement=False),
        SQLColumn('document_id', Integer),
        SQLColumn('position', Integer),
        SQLColumn('text', String(20)),
        SQLColumn('page', Integer),
        SQLColumn('embedding', LargeBinary),
    )
    with sqlite_vec.engine.begin() as connection:
        document.create(connection)
        chunk.create(connection)
        connection.execute(document.insert(), [{'id': key, 'title': f'document {key}'} for key in (1, 2, 3)])
        connection.execute(
            chunk.insert(),
            [
                {'id': 11, 'document_id': 1, 'position': 1, 'text': 'one far', 'page': 4, 'embedding': blob(axis(1))},
                {'id': 12, 'document_id': 1, 'position': 2, 'text': 'one near', 'page': 9, 'embedding': blob(axis(0))},
                {'id': 21, 'document_id': 2, 'position': 1, 'text': 'two', 'page': 2, 'embedding': blob(axis(0, 1))},
            ],
        )
    scope: dict[str, Any] = {
        '__name__': 'guide',
        'document': document,
        'chunk': chunk,
        'Column': Column,
        'VectorSearch': VectorSearch,
        'SQLTable': SQLTable,
        'ChildVectors': ChildVectors,
    }
    exec(compile(blocks[0], 'docs/usage.md', 'exec'), scope)  # noqa: S102
    expected = [
        {'id': 1, 'title': 'document 1', DISTANCE: close_to(0.0), 'chunk_text': 'one near', 'page': 9},
        {'id': 2, 'title': 'document 2', DISTANCE: close_to(1 - math.sqrt(0.5)), 'chunk_text': 'two', 'page': 2},
    ]
    for response in await answered(scope['documents'], sqlite_vec, request('id', 'title'), **nearest(axis(0))):
        assert response.data == expected


async def test_the_row_hooks_see_the_distance_and_the_nearest_childs_columns(sqlite_vec: VecEngines):
    """#602, PRD-R3: a `RowHooks(shape=...)` hook is given each row with the distance and the nearest child's columns
    in it, and what it returns is the row, nothing added after it, through `fetch_sync` and `fetch`. Catches the fields
    added after the hooks ran, which an app's shaping (a model of the row) never sees, or added again to what the hook
    returned."""
    noted_family(sqlite_vec, OWN_KEY, NOTED_PARENTS, NOTED_CHILDREN, [0, 0, 0])
    best = nearest_noted(NOTED_CHILDREN, 'cosine')
    drawn = sorted(best, key=lambda key: (best[key][0], key))
    hooks = RowHooks(shape=lambda shaped: {'id': shaped['id'], 'fields': sorted(shaped), 'text': shaped['chunk_text']})
    table = by_nearest_child(OWN_KEY, row_hooks=hooks)
    expected = [{'id': key, 'fields': sorted([*NAMES, *NOTED_FIELDS]), 'text': best[key][1][2]} for key in drawn]
    for response in await answered(table, sqlite_vec, request(*NAMES), **nearest(QUERY)):
        assert response.data == expected


async def test_a_page_of_more_rows_than_were_drawn_reports_no_row_lost(
    sqlite_vec: VecEngines, caplog: pytest.LogCaptureFixture
):
    """PRD-F49: `datatables_nearest_rows_lost` tells of rows the page did not find again. Under a `unique_key` that
    repeats, where one row of key 1 has no vector, the page finds more rows than were drawn and none is lost. Catches
    the WARNING given then, with a number below zero."""
    rows = [row(1, 'red', [1, 0, 0]), row(1, 'red', None), row(2, 'red', [0, 1, 0])]
    stored(sqlite_vec, rows, create=CREATE.replace(' PRIMARY KEY', ''))
    for response in await answered(searching(), sqlite_vec, request(*NAMES), **nearest(QUERY)):
        assert sorted(ids(response)) == [1, 1, 2]
    assert 'datatables_nearest_rows_lost' not in logged_by_library(caplog)


def test_a_nearest_row_gone_before_the_page_reads_it_is_logged_with_the_number_lost(
    sqlite_vec: VecEngines, caplog: pytest.LogCaptureFixture
):
    """PRD-F49: a row deleted between the draw and the page leaves the page one row short, which the WARNING
    `datatables_nearest_rows_lost` counts, naming the key column. Catches another number told, or none."""
    stored(sqlite_vec, [row(key, 'crimson', [key, 0, 0]) for key in (1, 2, 3)])

    def delete_before_the_page(_conn: object, cursor: Any, statement: str, *_: object) -> None:
        if 'dtb_test_vec_items.label' in statement:
            cursor.connection.execute('DELETE FROM dtb_test_vec_items WHERE id = 1')

    event.listen(sqlite_vec.engine, 'before_cursor_execute', delete_before_the_page)
    with Session(sqlite_vec.engine) as session:
        response = searching(distance='l2').fetch_sync(request(*NAMES, length=2), session, **nearest([0, 0, 0]))
    assert ids(response) == [2]
    told = [record for record in caplog.records if record.msg.startswith('datatables_nearest_rows_lost')]
    assert [(vars(record)['lost'], vars(record)['key_column']) for record in told] == [(1, 'id')]


async def test_a_scope_in_sql_text_stands_on_the_rows_beside_the_distance_of_the_nearest_child(
    sqlite_vec: VecEngines,
):
    """PRD-F31, #602: a scope in SQL text names the table's own columns, also where the page's distances are read from
    the rows joined to their child rows. Catches the scope put beside that join, where `id` is either table's."""
    noted_family(sqlite_vec, OWN_KEY, NOTED_PARENTS, NOTED_CHILDREN, [0, 0, 0])
    best = nearest_noted(NOTED_CHILDREN, 'cosine')
    drawn = sorted((key for key in best if key > 1), key=lambda key: (best[key][0], key))
    for response in await answered(
        by_nearest_child(OWN_KEY), sqlite_vec, request(*NAMES), scope=text('id > 1'), **nearest(QUERY)
    ):
        assert [(row['id'], row[DISTANCE]) for row in response.data] == [(key, close_to(best[key][0])) for key in drawn]


teams = Table('dtb_test_vec_teams', MetaData(), SQLColumn('name', String(10), primary_key=True))


def test_a_query_text_is_answered_beside_a_base_filter_that_joins_a_table_and_a_scope_in_sql_text(
    sqlite_vec: VecEngines,
):
    """PRD-F31, PRD-F50: a base filter may join a table to the source; where the full-text query reads the source
    alone, a scope in SQL text stands beside that join. Catches the request refused as if the text joined a table."""
    stored(sqlite_vec, [row(1, 'crimson', [1, 0, 0], label='kiwi'), row(2, 'blue', [1, 0, 0], label='kiwi')])
    with sqlite_vec.engine.begin() as connection:
        teams.create(connection)
        connection.execute(teams.insert(), [{'name': 'crimson'}])
    table = SQLTable(
        vectors, COLUMNS, base_filter=vectors.c.team == teams.c.name, full_text_search=words_search(instr, 3)
    )
    with Session(sqlite_vec.engine) as session:
        response = table.fetch_sync(request(*NAMES), session, scope=text('label IS NOT NULL'), query_text='kiwi')
    assert ids(response) == [1]


keyed_twice = Table(
    'dtb_test_vec_items',
    MetaData(),
    SQLColumn('id', Integer, primary_key=True, autoincrement=False),
    SQLColumn('label', String(20), primary_key=True),
    SQLColumn('embedding', LargeBinary),
)


def test_a_table_over_child_texts_with_a_key_of_two_columns_refuses_the_query_text_for_its_key(
    sqlite_vec: VecEngines,
):
    """PRD-F50: a table whose key has two columns is built over child texts, the first of the kind of the child's
    `parent_key`, and a query text is refused for the key. Catches the table refused when it is built, by the kind of
    the key's other column."""
    table = SQLTable(
        keyed_twice,
        [Column('id'), Column('label')],
        child_text=ChildText(texts, 'parent_id'),
        full_text_search=FullTextSearch(partial(in_body, table=texts)),
    )
    with Session(sqlite_vec.engine) as session:
        error = raised(lambda: table.fetch_sync(request('id', 'label'), session, query_text='kiwi'))
    assert isinstance(error, ValueError), error
    assert 'query_text needs a unique key of one column' in str(error)
