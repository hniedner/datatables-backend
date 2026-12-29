"""Search by meaning on MariaDB, exact, through the public API (PRD-D25, PRD-D26, PRD-F49, PRD-F50, PRD-C21, PRD-O10,
#602, #649).

MariaDB (from 11.7) stores a vector in a `VECTOR(n)` column of float32 values and computes two of the three distances
(`VEC_DISTANCE_COSINE`, `VEC_DISTANCE_EUCLIDEAN`; it has no inner product), so a table on MariaDB takes
`vector_search` under cosine and l2, and with it `child_vectors`, `full_text_search` and `child_text`; every answer is
exact (decision 036: no index draw), so `max_exact_rows` changes nothing. The query vector is bound, never rendered. A
`VECTOR(n)` column refuses NaN, infinity, a number float32 cannot hold and any other length when stored (MEASURED on
12.3.3), so a stored vector has no distance only where it is NULL, or a zero vector under cosine, whose distance is a
NaN that MariaDB sends as 0.0 (and as NULL once a `SELECT DISTINCT` has written it to a temporary table; `d = d` is
false for it, MEASURED), so that it sorts before every usable row: the hidden NaN, which the tests below put in every
draw (`UNDISTANCED_CASES`). A stored vector of other dimensions than the query vector's makes every distance NULL
silently, which the declaration check is there to show.

SQLAlchemy has no type for the column, and reflecting a table that has one raises `TypeError` (MEASURED: 2.1.10, after
a warning that it does not recognise `vector`), so an app declares the table; the tests declare it `LargeBinary`, and
one test `NullType` and `String`, as the type is never read. Each test creates its tables in raw SQL, a vector stored
as its float32 values (`packed`). Every test runs `fetch_sync` and `fetch`, each on a session of its own; the expected
rows come from the reference evaluator's `pgvector_distance` over small whole numbers and reuse
tests/test_sql_vector_sqlite.py's rows, reckonings and helpers where the vectors are the same. A refusal is asserted on
what `raised` returns, never with `pytest.raises`; a setup a test leans on is asserted first with `precondition`.

The leg: DTB_SQL_URL and DTB_SQL_ASYNC_URL naming a MariaDB database through `mariadb+` URLs (CI's `mariadb` job,
PyMySQL and aiomysql, and `mariadb-mysqlclient`, mysqlclient and aiomysql); on any other leg each test skips, saying so
(`NO_MARIADB`). One test reaches the same server through `mysql+` URLs, as most apps name it. MySQL's refusal, a
database that stores vectors without a distance, is tests/test_sql_vector.py's (`NoVectors`, MySQL's name). The tests
own the tables `dtb_test_vec_items` (and, where `lower_case_table_names` keeps a name's case, `Dtb_Test_Vec_Items`),
`dtb_test_vec_keys`, `dtb_test_vec_chunks` and `dtb_test_vec_passages` in the leg's database, each dropped before each
test, and one test the database `dtb_test_vec_other` on the leg's server (created when it is missing, so the user must
be allowed to create it, as CI's root is) and its `dtb_test_vec_items`, dropped before that test.
"""

from collections.abc import AsyncIterator
from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from dataclasses import field
from functools import partial
import json
import logging
import math
import re
import struct
from typing import TYPE_CHECKING
from typing import Any
from typing import cast
import uuid

import pytest
from sqlalchemy import Boolean
from sqlalchemy import Column as SQLColumn
from sqlalchemy import DateTime
from sqlalchemy import Engine
from sqlalchemy import Integer
from sqlalchemy import LargeBinary
from sqlalchemy import MetaData
from sqlalchemy import String
from sqlalchemy import Table
from sqlalchemy import Uuid
from sqlalchemy import create_engine
from sqlalchemy import event
from sqlalchemy import func
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session
from sqlalchemy.types import NullType
from sqlalchemy.types import TypeEngine

from datatables_backend import Column
from datatables_backend import DTParams
from datatables_backend import DTResponse
from datatables_backend import FullTextSearch
from datatables_backend import SchemaError
from datatables_backend import VectorSearch
from datatables_backend.sqlalchemy import ChildVectors
from datatables_backend.sqlalchemy import SQLTable

from .conftest import SQL_URLS
from .conftest import async_engine
from .conftest import nearest
from .conftest import request
from .conftest import words_search
from .reference_evaluator import Distance
from .reference_evaluator import pgvector_distance
from .test_sql import ids
from .test_sql_vector import FUSED
from .test_sql_vector import FUSION_ROWS
from .test_sql_vector import ORIGIN
from .test_sql_vector import child_text
from .test_sql_vector import precondition
from .test_sql_vector import raised
from .test_sql_vector import raised_async
from .test_sql_vector import stand_in
from .test_sql_vector_sqlite import ALONE
from .test_sql_vector_sqlite import ANOTHER
from .test_sql_vector_sqlite import BOUND_CHILDREN
from .test_sql_vector_sqlite import BOUND_PARENTS
from .test_sql_vector_sqlite import CHILD_FUSED
from .test_sql_vector_sqlite import CHILD_TEXTS
from .test_sql_vector_sqlite import COUNT
from .test_sql_vector_sqlite import CRIMSON
from .test_sql_vector_sqlite import CRIMSON_ROWS
from .test_sql_vector_sqlite import DISTANCE
from .test_sql_vector_sqlite import E_TEAMS
from .test_sql_vector_sqlite import FAMILY_CHILDREN
from .test_sql_vector_sqlite import FAMILY_PARENTS
from .test_sql_vector_sqlite import FUSION_CHILDREN
from .test_sql_vector_sqlite import FUSION_GAPS
from .test_sql_vector_sqlite import FUSION_NOTED
from .test_sql_vector_sqlite import FUSION_PARENTS
from .test_sql_vector_sqlite import KEPT
from .test_sql_vector_sqlite import LEFT_OUT
from .test_sql_vector_sqlite import NOTED_CHILDREN
from .test_sql_vector_sqlite import NOTED_COLUMNS
from .test_sql_vector_sqlite import NOTED_PARENTS
from .test_sql_vector_sqlite import OWN
from .test_sql_vector_sqlite import QUERY
from .test_sql_vector_sqlite import SAME
from .test_sql_vector_sqlite import SENTENCE
from .test_sql_vector_sqlite import SPREAD
from .test_sql_vector_sqlite import UNDISTANCED
from .test_sql_vector_sqlite import UNSAID
from .test_sql_vector_sqlite import UNSAID_TEXT
from .test_sql_vector_sqlite import UNSAID_VECTOR
from .test_sql_vector_sqlite import Child
from .test_sql_vector_sqlite import ChildShape
from .test_sql_vector_sqlite import Noted
from .test_sql_vector_sqlite import Parent
from .test_sql_vector_sqlite import close_to
from .test_sql_vector_sqlite import in_body
from .test_sql_vector_sqlite import instr
from .test_sql_vector_sqlite import label_of
from .test_sql_vector_sqlite import logged_by_library
from .test_sql_vector_sqlite import nearest_noted
from .test_sql_vector_sqlite import nearest_of
from .test_sql_vector_sqlite import nearest_parents

if TYPE_CHECKING:
    from sqlalchemy.dialects.mysql.base import MySQLDialect

#: Whether the leg's database is MariaDB, named so by its URL (CI's `mariadb` and `mariadb-mysqlclient` jobs)
MARIADB_LEG = bool(SQL_URLS[0]) and make_url(SQL_URLS[0]).get_backend_name() == 'mariadb'
#: The reason a test of search by meaning on MariaDB does not run elsewhere, said in its skip
NO_MARIADB = (
    'this test needs MariaDB 11.7 or later (PRD-D25): DTB_SQL_URL names no MariaDB database through a mariadb+ URL, '
    'so this leg has none to test (PostgreSQL with pgvector has tests/test_sql_vector.py, SQLite with sqlite-vec '
    'tests/test_sql_vector_sqlite.py, DuckDB tests/test_sql_vector_duckdb.py, Oracle tests/test_sql_vector_oracle.py)'
)
#: The tables the tests own, each dropped before each test; `Dtb_Test_Vec_Items` is a table of its own where
#: `lower_case_table_names` is 0 (Linux's default), else `dtb_test_vec_items` again
OWNED = (
    'dtb_test_vec_items',
    'Dtb_Test_Vec_Items',
    'dtb_test_vec_keys',
    'dtb_test_vec_chunks',
    'dtb_test_vec_passages',
)

#: Every distance MariaDB computes
DISTANCES: list[Distance] = ['cosine', 'l2']
#: Under each distance, a stored vector with no usable distance beside NULL, or NULL alone: a zero vector under cosine,
#: whose distance MariaDB gives as 0.0 (the hidden NaN, nearer than every usable row); under l2 every vector MariaDB
#: stores has a distance
UNDISTANCED_CASES = [
    pytest.param('cosine', [0, 0, 0], id='a zero vector under cosine'),
    pytest.param('l2', None, id='NULL alone under l2'),
]

CREATE = (
    'CREATE TABLE dtb_test_vec_items (id INT PRIMARY KEY, label VARCHAR(40), team VARCHAR(10), active BOOLEAN, '
    'embedding {kind})'
)
INSERT = 'INSERT INTO dtb_test_vec_items (id, label, team, active, embedding) VALUES (%s, %s, %s, %s, %s)'
#: `INSERT` of a vector written as text, as `VEC_FromText` reads it
INSERT_FROM_TEXT = (
    'INSERT INTO dtb_test_vec_items (id, label, team, active, embedding) VALUES (%s, %s, %s, %s, VEC_FromText(%s))'
)
CREATE_UNVECTORED = (
    'CREATE TABLE dtb_test_vec_items (id INT PRIMARY KEY, label VARCHAR(40), team VARCHAR(10), active BOOLEAN)'
)
INSERT_PARENTS = 'INSERT INTO dtb_test_vec_items (id, label, team, active) VALUES (%s, %s, %s, %s)'


def items(vector_type: TypeEngine[Any] | None = None) -> Table:
    """`dtb_test_vec_items` as the tests declare it: a key, a label, a team, a flag and the vector column `embedding`,
    declared ``vector_type`` (`LargeBinary` by default; MariaDB's type is never read)."""
    return Table(
        'dtb_test_vec_items',
        MetaData(),
        SQLColumn('id', Integer, primary_key=True, autoincrement=False),
        SQLColumn('label', String(40)),
        SQLColumn('team', String(10)),
        SQLColumn('active', Boolean),
        SQLColumn('embedding', LargeBinary() if vector_type is None else vector_type),
    )


vectors = items()
COLUMNS = [Column('id'), Column('label'), Column('team')]
NAMES = ('id', 'label', 'team')

type Stored = tuple[int, str, str, bool | None, object]


def packed(vector: Sequence[float]) -> bytes:
    """A vector as a `VECTOR` column stores it: its float32 values, little-endian."""
    return struct.pack(f'<{len(vector)}f', *vector)


def stored_value(value: object) -> object:
    """A value as the tests store it: a list as its float32 values (`packed`), any other value as it is."""
    return packed(cast('list[float]', value)) if isinstance(value, list) else value


@dataclass
class Maria:
    """The leg's sync and async engines on its MariaDB database, and every statement either sends with its parameters
    (`sent`)."""

    engine: Engine
    async_engine: AsyncEngine
    sent: list[tuple[str, Any]] = field(default_factory=list)

    def statements(self) -> list[str]:
        """The text of every statement sent."""
        return [statement for statement, _ in self.sent]

    def run(self, statement: str, rows: Sequence[Sequence[object]] | None = None) -> None:
        """``statement`` in a transaction of its own, once, or for each of ``rows`` (a list stored as `packed`); what
        that sent is forgotten. MariaDB's own error is raised as it is."""
        with self.engine.begin() as connection:
            if rows is None:
                _ = connection.exec_driver_sql(statement)
            elif rows:
                values = [tuple(stored_value(each) for each in row) for row in rows]
                _ = connection.exec_driver_sql(statement, cast('Any', values))
        self.sent.clear()

    def rows(self, query: str, *binds: object) -> list[tuple[Any, ...]]:
        """``query``'s rows, run in raw SQL with ``binds``; what it sent is forgotten."""
        with self.engine.connect() as connection:
            found = [tuple(each) for each in connection.exec_driver_sql(query, binds)]
        self.sent.clear()
        return found


@pytest.fixture
async def maria() -> AsyncIterator[Maria]:
    """`Maria` on the leg's MariaDB database, the tables the tests own dropped first; on any other leg the test skips,
    saying so (`NO_MARIADB`)."""
    if not MARIADB_LEG:
        pytest.skip(NO_MARIADB)
    # mysqlclient sends bytes as a plain string literal, which MariaDB refuses for a VECTOR column (1292) unless
    # `binary_prefix` marks it `_binary`; PyMySQL marks it itself (only this sync engine writes rows)
    binary = {'binary_prefix': True} if make_url(SQL_URLS[0]).get_driver_name() == 'mysqldb' else {}
    maria = Maria(create_engine(SQL_URLS[0], connect_args=binary), async_engine(SQL_URLS[1]))
    for name in OWNED:
        maria.run(f'DROP TABLE IF EXISTS `{name}`')

    def record(_conn: object, _cursor: object, statement: str, parameters: Any, _context: object, _many: bool) -> None:
        maria.sent.append((statement, parameters))

    for each in (maria.engine, maria.async_engine.sync_engine):
        event.listen(each, 'before_cursor_execute', record)
    try:
        yield maria
    finally:
        maria.engine.dispose()
        await maria.async_engine.dispose()


def row(key: int, team: str, vector: object, *, active: bool = True, label: str | None = None) -> Stored:
    """A row of `dtb_test_vec_items`, its vector a list (stored as float32) or None."""
    return key, label or f'item {key}', team, active, vector


def stored(maria: Maria, rows: Sequence[Stored], kind: str = 'VECTOR(3)') -> None:
    """``rows`` in a new `dtb_test_vec_items` whose vector column is of the type ``kind``."""
    maria.run(CREATE.format(kind=kind))
    maria.run(INSERT, rows)


def searching(**options: Any) -> SQLTable:
    """`vectors` declaring its vector column `embedding` of 3 dimensions with ``options`` (PRD-D25)."""
    return SQLTable(vectors, COLUMNS, vector_search=VectorSearch('embedding', 3, **options))


async def answered(table: SQLTable, maria: Maria, params: DTParams, **keywords: Any) -> list[DTResponse]:
    """The answers of `fetch_sync` and `fetch` to ``params`` with ``keywords``, each on a session of its own."""
    with Session(maria.engine) as session:
        synced = table.fetch_sync(params, session, **keywords)
    async with AsyncSession(maria.async_engine) as async_session:
        fetched = await table.fetch(params, async_session, **keywords)
    return [synced, fetched]


async def refused(table: SQLTable, maria: Maria, params: DTParams, **keywords: Any) -> list[Exception | None]:
    """What `fetch_sync` and `fetch` raise for ``params`` with ``keywords`` (None for an answer)."""
    with Session(maria.engine) as session:
        synced = raised(lambda: table.fetch_sync(params, session, **keywords))
    async with AsyncSession(maria.async_engine) as async_session:
        fetched = await raised_async(lambda: table.fetch(params, async_session, **keywords))
    return [synced, fetched]


async def checked(table: SQLTable, maria: Maria) -> list[object]:
    """What `check_vector_search_sync` and `check_vector_search` return, or what they raise."""
    with Session(maria.engine) as session:
        try:
            synced: object = table.check_vector_search_sync(session)
        except Exception as error:  # the outcome, asserted by the caller
            synced = error
    async with AsyncSession(maria.async_engine) as async_session:
        try:
            fetched: object = await table.check_vector_search(async_session)
        except Exception as error:  # the outcome, asserted by the caller
            fetched = error
    return [synced, fetched]


async def statements_of_one_request(
    table: SQLTable, maria: Maria, params: DTParams, **keywords: Any
) -> list[tuple[DTResponse, list[tuple[str, Any]]]]:
    """Each answer of `fetch_sync` and `fetch` to ``params``, with the statements that request alone sent: a first
    connection learns the dialect, which is no statement of the request."""
    outcomes: list[tuple[DTResponse, list[tuple[str, Any]]]] = []
    with Session(maria.engine) as session:
        _ = session.connection()
        maria.sent.clear()
        outcomes.append((table.fetch_sync(params, session, **keywords), list(maria.sent)))
    async with AsyncSession(maria.async_engine) as async_session:
        _ = await async_session.connection()
        maria.sent.clear()
        outcomes.append((await table.fetch(params, async_session, **keywords), list(maria.sent)))
    return outcomes


def named_in(message: str, *names: str) -> list[str]:
    """Those of ``names`` that ``message`` does not hold as a word of its own, in any case (MariaDB writes a type it
    reads from its catalogue in lowercase)."""
    return [name for name in names if not re.search(rf'(?<![\w.]){re.escape(name)}(?![\w])', message, re.IGNORECASE)]


def label_at(text: Any) -> tuple[Any, Any]:
    """tests/test_sql_vector_sqlite.py's `instr` over `vectors`, MariaDB's `INSTR` alike: a row matches where its label
    holds the text, nearer its start scoring higher, so `FUSED`'s reckoning holds on MariaDB too."""
    return instr(text, vectors)


#: `KEPT` in `crimson` and active, and three rows at the query itself, each left out by one filter: 10 by the base
#: filter (inactive), 11 by the scope, 12 by the request's filter (`blue`); as tests/test_sql_vector_sqlite.py's
NEAR_ROWS = [
    *(row(key, 'crimson', vector, label=label_of(key)) for key, vector in KEPT.items()),
    row(10, 'crimson', QUERY, active=False),
    row(11, 'crimson', QUERY),
    row(12, 'blue', QUERY),
]


@pytest.mark.parametrize('distance', DISTANCES)
async def test_a_query_vector_answers_the_top_k_nearest_rows_under_every_filter_paged_and_ordered_within_them(
    maria: Maria, distance: Distance
):
    """PRD-D25, PRD-F49, PRD-O10, PRD-F31 on MariaDB (#649): `fetch_sync` and `fetch` with a query vector answer the
    `top_k` (4) rows nearest to it of those the base filter, the scope and the request's filter leave, by the declared
    distance (cosine, l2), nearest first and a tie by the key (3 and 6); `recordsTotal` is the rows under the base
    filter and the scope (10), `recordsFiltered` the rows kept (4); `start` and `length` walk the draw, and a client's
    order sorts the draw's rows (by label) and then cuts its window. Each filter leaves out a row at the query itself,
    which would rank first or second. Catches MariaDB's refusal kept (today's `SchemaError` naming PostgreSQL, SQLite,
    DuckDB and Oracle), a distance computed as the other, any filter dropped from the draw or applied after it, a tie
    broken otherwise, the page cut from the whole table, and a client's order that sorts every row the filters
    leave."""
    table = SQLTable(
        vectors,
        COLUMNS,
        base_filter=vectors.c.active.is_(True),
        vector_search=VectorSearch('embedding', 3, distance=distance, top_k=4),
    )
    stored(maria, NEAR_ROWS)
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
        for response in await answered(table, maria, params, scope=vectors.c.id != 11, **nearest(QUERY)):
            assert (ids(response), response.recordsTotal, response.recordsFiltered) == (expected, 10, 4), case


@pytest.mark.parametrize(('distance', 'undistanced'), UNDISTANCED_CASES)
async def test_a_row_without_a_vector_or_a_distance_takes_no_part_and_the_top_k_fills_from_the_usable_rows(
    maria: Maria, distance: Distance, undistanced: list[float] | None
):
    """PRD-F49 on MariaDB (#649): a row whose vector is NULL, and one whose cosine distance is no number (a zero vector,
    which MariaDB gives as 0.0, asserted first), take no part: of ten rows, four usable, `top_k` 3 answers the 3 nearest
    usable rows, a full page though the six without a distance hold the lowest keys, and `top_k` 6 the 4 usable ones,
    nearest first, `recordsFiltered` the rows answered, through `fetch_sync` and `fetch`. Catches the hidden NaN: a zero
    vector's 0.0 kept as the nearest row (it sorts before every usable distance) and counted, a NULL vector left in the
    draw (MariaDB sorts NULL first), and rows without a distance dropped after a draw that took their places (a short
    page)."""
    usable = {7: [1, 0, 0], 8: [4, 2, 0], 9: [0, 1, 0], 10: [2, 2, 0]}
    rows = [
        row(1, 'crimson', None),
        row(2, 'crimson', undistanced),
        row(3, 'crimson', None),
        row(4, 'crimson', undistanced),
        row(5, 'crimson', undistanced),
        row(6, 'crimson', undistanced),
        *(row(key, 'crimson', vector) for key, vector in usable.items()),
    ]
    stored(maria, rows)
    if undistanced is not None:
        gaps = maria.rows(
            'SELECT VEC_DISTANCE_COSINE(embedding, VEC_FromText(%s)) FROM dtb_test_vec_items WHERE id = 2',
            json.dumps(QUERY),
        )
        precondition(gaps == [(0.0,)], f'MariaDB gives a zero vector under cosine the distance {gaps}')
    for top_k in (3, 6):
        expected = nearest_of(usable, distance, top_k)
        table = searching(distance=distance, top_k=top_k)
        for response in await answered(table, maria, request(*NAMES), **nearest(QUERY)):
            assert (ids(response), response.recordsFiltered) == (expected, len(expected)), top_k


@pytest.mark.parametrize(('top_k', 'max_exact_rows'), [(1, 1), (3, 3), (3, 50_000)])
async def test_max_exact_rows_changes_nothing_on_mariadb_and_no_count_runs_beside_the_total(
    maria: Maria, top_k: int, max_exact_rows: int
):
    """PRD-C21 on MariaDB (#649): every answer is exact, so `max_exact_rows` at `top_k` (1 and 3, below the 11 rows with
    a vector) and far above it answers the exact `top_k` nearest rows, and the request counts once, the total, so no
    count of the rows with a vector runs before the draw, through `fetch_sync` and `fetch`. Catches the bound refused
    or honoured as on PostgreSQL (the count, then a draw an index would serve: a short or refused answer), and a count
    that decides nothing sent on every request."""
    stored(maria, NEAR_ROWS)
    table = searching(top_k=top_k, max_exact_rows=max_exact_rows)
    params = request(*NAMES, column_search=CRIMSON)
    for response, sent in await statements_of_one_request(table, maria, params, **nearest(QUERY)):
        assert ids(response) == nearest_of(CRIMSON_ROWS, 'cosine', top_k)
        assert len([each for each, _ in sent if COUNT.search(each)]) == 1, [each for each, _ in sent]


@pytest.mark.parametrize(
    ('options', 'named'),
    [
        pytest.param({'distance': 'inner_product'}, ('inner_product',), id='inner_product'),
        pytest.param({'extension_schema': 'extensions'}, ('extension_schema',), id='extension_schema'),
        pytest.param({'vector_type': 'halfvec'}, ('vector_type', 'halfvec'), id="vector_type='halfvec'"),
    ],
)
async def test_an_option_mariadb_lacks_raises_before_any_statement_naming_it_and_mariadb(
    maria: Maria, options: dict[str, Any], named: tuple[str, ...]
):
    """PRD-D25 on MariaDB (#649): the inner product, which MariaDB does not compute, and `extension_schema` and
    `vector_type='halfvec'`, pgvector's features, raise `SchemaError` naming the option and MariaDB before any
    statement, from `fetch_sync` and `fetch` with a query vector and from `check_vector_search_sync` and
    `check_vector_search`, and the same table answers a request without a query vector. Catches an option ignored (an
    inner product answered as another distance, a halfvec distance answered in float32), a refusal left to the
    database, a refusal that names neither the option nor MariaDB (today's names the four databases that run a search
    by meaning), and the declaration refused for a request that needs no vector."""
    stored(maria, NEAR_ROWS)
    table = searching(**options)
    outcomes = [*await refused(table, maria, request(*NAMES), **nearest(QUERY)), *await checked(table, maria)]
    for outcome in outcomes:
        assert isinstance(outcome, SchemaError), repr(outcome)
        assert [name for name in (*named, 'MariaDB') if name not in str(outcome)] == [], str(outcome)
    assert maria.statements() == []
    for response in await answered(table, maria, request(*NAMES)):
        assert ids(response) == list(range(1, 11))


async def test_a_zero_query_vector_under_cosine_is_refused_before_any_statement_as_on_every_database(maria: Maria):
    """PRD-F49 on MariaDB (#649), a still-works guard: MariaDB gives every row the cosine distance 0.0 to a zero query
    vector (asserted first), so it would answer the first rows by the key as the nearest; `fetch_sync` and `fetch`
    refuse it with `ValueError` naming `query_vector` and cosine before any statement, as on PostgreSQL and SQLite, and
    the same request under l2 is answered (1 and 2, at 1 from the origin, a tie by the key). Catches MariaDB's path
    taken before the vector's own rules."""
    stored(maria, NEAR_ROWS)
    gaps = {
        gap
        for (gap,) in maria.rows(
            'SELECT VEC_DISTANCE_COSINE(embedding, VEC_FromText(%s)) FROM dtb_test_vec_items', '[0,0,0]'
        )
    }
    precondition(gaps == {0.0}, f'MariaDB gives the zero query the distances {gaps}')
    for outcome in await refused(searching(), maria, request(*NAMES), **nearest([0, 0, 0])):
        assert isinstance(outcome, ValueError), repr(outcome)
        assert named_in(str(outcome), 'query_vector', 'cosine') == [], str(outcome)
    assert maria.statements() == []
    for response in await answered(searching(distance='l2', top_k=2), maria, request(*NAMES), **nearest([0, 0, 0])):
        assert ids(response) == [1, 2]


async def test_the_check_returns_true_for_a_vector_column_of_the_declared_dimensions(maria: Maria):
    """PRD-D25 on MariaDB (#649): `check_vector_search_sync` and `check_vector_search` return True for a table whose
    vector column is `VECTOR(3)`, holding a vector, NULL and a zero vector (no distance under cosine, but no data
    mistake). The column cannot hold NaN, infinity, a number float32 cannot hold or another length, which MariaDB
    refuses when they are stored (asserted first), so the check need not count them. Catches MariaDB's refusal kept
    (today's `SchemaError`), and NULL or a zero vector counted as malformed."""
    stored(maria, [])
    for value in ('[NaN,1,0]', '[1e39,1,0]', '[1,0]', '[1,0,0,0]'):
        outcome = raised(lambda value=value: maria.run(INSERT_FROM_TEXT, [row(9, 'blue', value)]))
        precondition(isinstance(outcome, DBAPIError), f'MariaDB stored {value}: {outcome!r}')
    for value in (packed([math.nan, 1, 0]), packed([math.inf, 1, 0])):
        outcome = raised(lambda value=value: maria.run(INSERT, [row(9, 'blue', value)]))
        precondition(isinstance(outcome, DBAPIError), f'MariaDB stored {value!r}: {outcome!r}')
    maria.run(INSERT, [row(1, 'blue', [1, 0, 0]), row(2, 'blue', None), row(3, 'crimson', [0, 0, 0])])
    assert await checked(searching(), maria) == [True, True]


#: Keys no message may name: those of the rows of the check's tests below
CHECKED_KEYS = range(4201, 4204)


@pytest.mark.parametrize(
    ('create', 'named'),
    [
        pytest.param(CREATE_UNVECTORED, ('embedding',), id='no vector column'),
        pytest.param(CREATE.format(kind='VARCHAR(100)'), ('embedding', 'varchar'), id='a VARCHAR column'),
        pytest.param(CREATE.format(kind='BLOB'), ('embedding', 'blob'), id='a BLOB column, as LargeBinary declares it'),
        pytest.param(CREATE.format(kind='VECTOR(4)'), ('embedding', '4'), id='VECTOR(4)'),
    ],
)
async def test_the_check_reports_a_missing_vector_column_and_one_that_is_no_vector_of_the_declared_dimensions(
    maria: Maria, create: str, named: tuple[str, ...]
):
    """PRD-D25 on MariaDB (#649): `check_vector_search_sync` and `check_vector_search` raise `SchemaError` naming the
    vector column where the table lacks it, and naming the column and what is wrong where it is no `VECTOR` (`varchar`,
    `blob`) or a `VECTOR` of other dimensions (4), whose every distance to a query vector of 3 MariaDB gives as NULL
    without an error, so that each request answers no row and only the check shows why; the table holds rows (keys
    4201 to 4203), and the message names none. Catches a check that counts malformed values alone (none can be stored),
    one that reads the declared SQLAlchemy type (`LargeBinary`) instead of MariaDB's, one that takes any `VECTOR`, a
    message that does not say which column and what it holds, and one that names a key."""
    maria.run(create)
    if 'VECTOR(4)' in create:
        maria.run(INSERT, [row(key, 'blue', [1, 0, 0, 0]) for key in CHECKED_KEYS])
    elif 'embedding' in create:
        maria.run(INSERT, [row(key, 'blue', b'x') for key in CHECKED_KEYS])
    else:
        maria.run(INSERT_PARENTS, [row(key, 'blue', None)[:4] for key in CHECKED_KEYS])
    for outcome in await checked(searching(), maria):
        assert isinstance(outcome, SchemaError), repr(outcome)
        message = str(outcome)
        assert named_in(message, *named) == [], message
        assert [key for key in CHECKED_KEYS if str(key) in message] == [], message


#: `dtb_test_vec_items` written in another case: the table's name as MariaDB keeps it under `lower_case_table_names`
#: (as written at 0, lowercase at 1 or 2), the vector column's as written (MariaDB's column names ignore case)
OTHER_CASE = (
    'CREATE TABLE Dtb_Test_Vec_Items (Id INT PRIMARY KEY, Label VARCHAR(40), Team VARCHAR(10), Embedding VECTOR(3))'
)


#: The database one test creates when it is missing, beside the leg's, and whose `dtb_test_vec_items` it owns
OTHER_DATABASE = 'dtb_test_vec_other'


@pytest.mark.parametrize('shape', ['names in another case', 'in another database, declared as its schema'])
async def test_the_check_finds_the_vector_column_where_a_request_does(maria: Maria, shape: str):
    """PRD-D25 on MariaDB (#649): `check_vector_search_sync` and `check_vector_search` read the vector column of the
    table a request reads, as MariaDB resolves the names: a table and columns created in another case
    (`Dtb_Test_Vec_Items`, `Embedding`), declared with the table's name as written and the columns in lowercase, which
    a request answers whatever `lower_case_table_names` holds; and a table in another database (`OTHER_DATABASE`),
    declared with it as the schema, beside a `dtb_test_vec_items` without the vector column in the connection's own.
    Each is answered by a request (asserted first), and the check returns True. Catches a check that compares a
    column's name in its case (MariaDB keeps `Embedding`), a table's name in one case only, or that looks in the
    connection's database (`DATABASE()`) when a schema is declared."""
    other_case = shape == 'names in another case'
    if other_case:
        maria.run(OTHER_CASE)
        name, schema = 'Dtb_Test_Vec_Items', None
    else:
        maria.run(f'CREATE DATABASE IF NOT EXISTS {OTHER_DATABASE}')
        maria.run(f'DROP TABLE IF EXISTS {OTHER_DATABASE}.dtb_test_vec_items')
        maria.run(CREATE.format(kind='VECTOR(3)').replace('dtb_test_vec_items', f'{OTHER_DATABASE}.dtb_test_vec_items'))
        maria.run(CREATE_UNVECTORED)
        name, schema = f'{OTHER_DATABASE}.dtb_test_vec_items', OTHER_DATABASE
    insert = f'INSERT INTO {name} (id, label, team, embedding) VALUES (%s, %s, %s, %s)'  # noqa: S608  # the test's own names
    maria.run(insert, [(1, 'item 1', 'blue', [1, 0, 0])])
    source = Table(
        name.rsplit('.', 1)[-1],
        MetaData(),
        SQLColumn('id', Integer, primary_key=True, autoincrement=False),
        SQLColumn('label', String(40)),
        SQLColumn('team', String(10)),
        SQLColumn('embedding', LargeBinary),
        schema=schema,
    )
    table = SQLTable(source, COLUMNS, vector_search=VectorSearch('embedding', 3))
    for response in await answered(table, maria, request(*NAMES), **nearest(QUERY)):
        precondition(ids(response) == [1], f'answered {ids(response)}')
    assert await checked(table, maria) == [True, True]


def catalogued(folding: int, columns: Sequence[tuple[str, str, str]]) -> Engine:
    """SQLite in memory as a MariaDB server's catalogue (`stand_in`): `information_schema.columns` holds the database,
    the table and the type of each of ``columns``, all named `embedding`, and compares names in any case, as MariaDB's
    does; the connection's database is `dtb`, and ``folding`` is `lower_case_table_names`, which SQLite cannot spell."""
    engine = stand_in('mariadb')

    def connected(connection: Any, _record: object) -> None:
        connection.create_function('database', 0, lambda: 'dtb')
        connection.create_function('binary', 1, str.encode)
        connection.execute("ATTACH ':memory:' AS information_schema")
        named = ', '.join(f'{name} TEXT COLLATE NOCASE' for name in ('table_schema', 'table_name', 'column_name'))
        connection.execute(f'CREATE TABLE information_schema.columns ({named}, column_type TEXT)')
        connection.executemany("INSERT INTO information_schema.columns VALUES (?, ?, 'embedding', ?)", columns)

    def spelled(_conn: object, _cursor: object, statement: str, parameters: Any, *_: object) -> tuple[str, Any]:
        return statement.replace('@@lower_case_table_names', str(folding)), parameters

    event.listen(engine, 'connect', connected)
    event.listen(engine, 'before_cursor_execute', spelled, retval=True)
    return engine


def named_as(name: str, schema: str | None) -> Table:
    """`vectors` under another ``name`` and ``schema``."""
    return vectors.to_metadata(MetaData(), name=name, schema=cast('Any', schema))


#: A server that keeps names in their case, with the same names in two cases, and one that compares them in any case,
#: with names that sort before and after the right ones; each other column of another length
IN_THEIR_CASE = [
    ('dtb', 'dtb_test_vec_items', 'vector(3)'),
    ('dtb', 'DTB_TEST_VEC_ITEMS', 'vector(4)'),
    ('DTB', 'dtb_test_vec_items', 'vector(5)'),
    ('other', 'dtb_test_vec_items', 'vector(6)'),
]
IN_ANY_CASE = [
    ('dtb', 'dtb_test_vec_items', 'vector(3)'),
    ('dtb', 'dtb_test_vec_a', 'vector(4)'),
    ('dtb', 'dtb_test_vec_z', 'vector(4)'),
    ('a', 'dtb_test_vec_items', 'vector(5)'),
    ('z', 'dtb_test_vec_items', 'vector(5)'),
]


@pytest.mark.parametrize(
    ('folding', 'columns', 'name', 'schema', 'dimensions'),
    [
        pytest.param(0, IN_THEIR_CASE, 'dtb_test_vec_items', None, 3, id='0, lowercase'),
        pytest.param(0, IN_THEIR_CASE, 'DTB_TEST_VEC_ITEMS', None, 4, id='0, capitals'),
        pytest.param(0, IN_THEIR_CASE, 'dtb_test_vec_items', 'DTB', 5, id='0, a database in capitals'),
        pytest.param(0, IN_THEIR_CASE, 'dtb_test_vec_items', 'other', 6, id='0, another database'),
        *(
            pytest.param(folding, IN_ANY_CASE, name, schema, 3, id=f'{folding}, {name} in {schema}')
            for folding in (1, 2)
            for name, schema in (
                ('dtb_test_vec_items', None),
                ('Dtb_Test_Vec_Items', None),
                ('dtb_test_vec_items', 'DTB'),
            )
        ),
    ],
)
@pytest.mark.filterwarnings('error::sqlalchemy.exc.SADeprecationWarning')
def test_the_check_compares_names_as_lower_case_table_names_says(
    folding: int, columns: Sequence[tuple[str, str, str]], name: str, schema: str | None, dimensions: int
):
    """PRD-D25 on MariaDB (#649): at `lower_case_table_names` 0 a table's and a database's name mean the one written
    in that case alone, and at 1 and 2 (macOS and Windows servers, which no leg runs: `catalogued`) the one of that name
    in any case. The check reads the type of that table's column, on a session that finds its engine by the table
    (`binds`): True for its dimensions, and nothing SQLAlchemy calls deprecated, which an app may turn into an error. Catches another table's or database's column read beside it or in its place, a
    name in another case not found where the server finds it, and a catalogue statement sent without the table's
    engine."""
    source = named_as(name, schema)
    table = SQLTable(source, COLUMNS, vector_search=VectorSearch('embedding', dimensions))
    with Session(binds={source: catalogued(folding, columns)}) as session:
        assert table.check_vector_search_sync(session) is True


@pytest.mark.parametrize('stored_as', [2, 4, 1536])
def test_the_check_names_the_dimensions_a_column_has_and_the_declaration_that_fits(stored_as: int):
    """PRD-D25 on MariaDB (#649): a `VECTOR` shorter or longer than the declared 3 raises `SchemaError` with the
    declaration that fits it as a user writes it, `dimensions=` and the number. Catches a shorter vector passed, whose
    requests answer no row without an error, and a fix that is no number."""
    columns = [('dtb', 'dtb_test_vec_items', f'vector({stored_as})')]
    with Session(catalogued(0, columns)) as session:
        outcome = raised(lambda: searching().check_vector_search_sync(session))
    assert isinstance(outcome, SchemaError), repr(outcome)
    assert named_in(str(outcome), f'{stored_as} dimensions', f'dimensions={stored_as}') == [], str(outcome)


# -- the bound query vector, at every size (PRD-F49) ------------------------------------------------------------------

#: The 3 rows of `runs_of_zeros` nearest to a vector of ones, by their runs of zeros, in no order of the keys
RUNS_NEAREST = [3, 6, 1]


def runs_of_zeros(maria: Maria, dimensions: int) -> list[float]:
    """8 rows in a new `dtb_test_vec_items` whose column is `VECTOR(dimensions)`: each a vector of ones with a run of
    zeros as long as its place in no order of the keys, so the cosine distance to a vector of ones grows with the run
    (`RUNS_NEAREST` first); and that vector of ones."""
    maria.run(CREATE.format(kind=f'VECTOR({dimensions})'))
    zeros = {key: ((37 * key) % 11 + 1) * (dimensions // 16) for key in range(1, 9)}
    maria.run(
        INSERT,
        [row(key, 'crimson', [0.0] * zeros[key] + [1.0] * (dimensions - zeros[key])) for key in range(1, 9)],
    )
    precondition(sorted(zeros, key=zeros.__getitem__)[:3] == RUNS_NEAREST, f'the runs of zeros are {zeros}')
    return [1.0] * dimensions


def bound_values(parameters: object) -> list[object]:
    """The values of a statement's parameters, whether bound by name or by place."""
    if isinstance(parameters, Mapping):
        return list(cast('Mapping[object, object]', parameters).values())
    if isinstance(parameters, list | tuple):
        return list(cast('Sequence[object]', parameters))
    return []


def binds_vector(parameters: object, vector: Sequence[float]) -> bool:
    """Whether ``parameters`` hold ``vector`` as one bound value: the JSON array text of its numbers, float32-close."""
    for value in bound_values(parameters):
        if not isinstance(value, str) or not value.startswith('['):
            continue
        read = json.loads(value)
        if isinstance(read, list) and len(cast('list[object]', read)) == len(vector):
            numbers = cast('list[float]', read)
            if all(math.isclose(a, b, rel_tol=1e-6, abs_tol=1e-30) for a, b in zip(numbers, vector, strict=True)):
                return True
    return False


@pytest.mark.parametrize('dimensions', [768, 16_000])
async def test_the_query_vector_is_bound_as_one_json_text_at_every_size(maria: Maria, dimensions: int):
    """PRD-F49, PRD-D25 on MariaDB (#649): at 768 dimensions and at 16,000 (the most `VectorSearch` takes; MariaDB's
    `VECTOR` holds up to 16,383, MEASURED on 12.3.3), `fetch_sync` and `fetch` answer the 3 rows of 8 nearest to a
    vector of ones under cosine (each row a vector of ones with a run of zeros, whose length orders the rows in no
    order of the keys: 3, 6, 1), and each request binds the query vector as one value, its JSON array text, which
    `VEC_FromText` reads; no statement is as long as the vector's text would make it. Catches the vector rendered into
    the SQL (a statement per vector, and a client value in the statement's text), and a vector bound in a form MariaDB
    cannot read (a list, its elements one by one)."""
    ones = runs_of_zeros(maria, dimensions)
    table = SQLTable(vectors, COLUMNS, vector_search=VectorSearch('embedding', dimensions, top_k=3))
    for response, sent in await statements_of_one_request(table, maria, request(*NAMES), **nearest(ones)):
        assert ids(response) == RUNS_NEAREST
        assert [binds_vector(parameters, ones) for _, parameters in sent].count(True) >= 1, [each for each, _ in sent]
        assert [len(statement) for statement, _ in sent if len(statement) >= 2 * dimensions - 1] == []


@pytest.mark.parametrize(
    'declared',
    [
        pytest.param(NullType(), id='NullType'),
        pytest.param(String(10), id='a String'),
    ],
)
async def test_the_vector_columns_declared_type_is_never_read_as_no_table_with_one_can_be_reflected(
    maria: Maria, declared: TypeEngine[Any]
):
    """PRD-D25, PRD-F49 on MariaDB (#649): SQLAlchemy cannot reflect a table with a `VECTOR` column (it raises
    `TypeError`, asserted first: the reason an app declares the table, and these tests too), so whatever type the app
    declares the column (`NullType`, a `String`, beside the `LargeBinary` of the other tests), `fetch_sync` and `fetch`
    answer the nearest rows. Catches a draw that binds the query vector through the column's declared type, or reads
    the type to decide the database. When the reflection stops raising, the docs that tell an app to declare the column
    need a new look."""
    stored(maria, NEAR_ROWS)
    reflected = raised(lambda: Table('dtb_test_vec_items', MetaData(), autoload_with=maria.engine))
    precondition(isinstance(reflected, TypeError), f'SQLAlchemy reflects a VECTOR column now: {reflected!r}')
    table = SQLTable(items(declared), COLUMNS, vector_search=VectorSearch('embedding', 3, top_k=4))
    for response in await answered(table, maria, request(*NAMES, column_search=CRIMSON), **nearest(QUERY)):
        assert ids(response) == nearest_of(CRIMSON_ROWS, 'cosine', 4)


# -- the page's keys (PRD-F49) ------------------------------------------------------------------------------------------

#: 1,200 integer keys, and their texts, whose vectors' l2 distances to the origin are 1 to 1,200 in no order of the
#: keys (tests/test_sql_vector_sqlite.py's `SPREAD`), so a draw of 1,000 leaves 200 rows out across the keys
TEXT_KEYED = Table(
    'dtb_test_vec_keys',
    MetaData(),
    SQLColumn('id', String(10), primary_key=True),
    SQLColumn('label', String(20)),
    SQLColumn('embedding', LargeBinary),
)


@pytest.mark.parametrize('keyed', ['an integer key', 'a text key'])
async def test_the_page_reads_a_draw_of_1000_keys_in_one_statement_in_its_order_and_under_a_client_order(
    maria: Maria, keyed: str
):
    """PRD-F49, PRD-D25 on MariaDB (#649): `top_k` 1,000 draws 1,000 keys, integers or texts, and the page reads them
    all back in one statement, nearest first (`length` 1,000); under a client's order (by key, descending, in the key's
    own order: text sorts `k999` before `k1000`) the page reads every key of the draw and cuts its window (from 5, 10
    rows); each request sends three statements: the total, the draw and the page, through `fetch_sync` and `fetch`.
    Catches a page bound to `ranked`'s 256 keys, a page read in batches, keys read back in another type (a text key
    compared as a number), and a window cut from the whole table under an order."""
    nearest_keys = sorted(SPREAD, key=SPREAD.__getitem__)
    if keyed == 'a text key':
        maria.run('CREATE TABLE dtb_test_vec_keys (id VARCHAR(10) PRIMARY KEY, label VARCHAR(20), embedding VECTOR(3))')
        maria.run(
            'INSERT INTO dtb_test_vec_keys (id, label, embedding) VALUES (%s, %s, %s)',
            [(f'k{key}', f'item {key}', [value, 0, 0]) for key, value in SPREAD.items()],
        )
        table = SQLTable(
            TEXT_KEYED,
            [Column('id'), Column('label')],
            vector_search=VectorSearch('embedding', 3, distance='l2', top_k=1000),
        )
        drawn: list[Any] = [f'k{key}' for key in nearest_keys[:1000]]
    else:
        stored(maria, [row(key, 'crimson', [value, 0, 0]) for key, value in SPREAD.items()])
        table = searching(distance='l2', top_k=1000)
        drawn = nearest_keys[:1000]
    ordered = sorted(drawn, reverse=True)
    cases = [
        ('nearest first', request('id', 'label', length=1000), drawn),
        (
            'by key, descending, from 5',
            request('id', 'label', order=[{'column': 0, 'dir': 'desc'}], start=5, length=10),
            ordered[5:15],
        ),
    ]
    for case, params, expected in cases:
        for response, sent in await statements_of_one_request(table, maria, params, **nearest([0, 0, 0])):
            assert (ids(response), response.recordsFiltered) == (expected, 1000), case
            assert len(sent) == 3, (case, [each for each, _ in sent])


@pytest.mark.parametrize('native', [True, False], ids=['a UUID', '32 hex digits'])
async def test_a_uuid_key_is_read_back_as_the_column_stores_it(maria: Maria, *, native: bool):
    """PRD-F49 on MariaDB (#647's review): a `Uuid` key, stored as MariaDB's `UUID` or as its 32 hexadecimal digits
    (`native_uuid=False`), is drawn and read back, through `fetch_sync` and `fetch`. Catches the drawn keys bound in
    another spelling than the stored one: an empty page beside a count of every row."""
    keys = [uuid.UUID(int=place) for place in (2, 1)]
    maria.run(
        f'CREATE TABLE dtb_test_vec_keys (id {"UUID" if native else "CHAR(32)"} PRIMARY KEY, embedding VECTOR(3))'
    )
    rows = [(str(key) if native else key.hex, [place, 0, 0]) for place, key in enumerate(keys, 1)]
    maria.run('INSERT INTO dtb_test_vec_keys (id, embedding) VALUES (%s, %s)', rows)
    source = Table(
        'dtb_test_vec_keys',
        MetaData(),
        SQLColumn('id', Uuid(native_uuid=native), primary_key=True),
        SQLColumn('embedding', LargeBinary),
    )
    table = SQLTable(source, [Column('id')], vector_search=VectorSearch('embedding', 3, distance='l2'))
    for response in await answered(table, maria, request('id'), **nearest([0, 0, 0])):
        assert (ids(response), response.recordsFiltered) == (keys, 2)


# -- nothing said of the client's values (PRD-A6) ---------------------------------------------------------------------

#: The child table of texts, and of child vectors where they share it: `body` a text or NULL, `embedding` a vector or
#: NULL
texts = Table(
    'dtb_test_vec_chunks',
    MetaData(),
    SQLColumn('id', Integer, primary_key=True, autoincrement=False),
    SQLColumn('parent_id', Integer),
    SQLColumn('body', String(40)),
    SQLColumn('embedding', LargeBinary),
)
CREATE_TEXTS = (
    'CREATE TABLE dtb_test_vec_chunks (id INT PRIMARY KEY, parent_id INT, body VARCHAR(40), embedding VECTOR(3))'
)
INSERT_TEXTS = 'INSERT INTO dtb_test_vec_chunks (id, parent_id, body, embedding) VALUES (%s, %s, %s, %s)'
#: Another child table of texts, beside the child vectors in `dtb_test_vec_chunks`
passages = Table(
    'dtb_test_vec_passages',
    MetaData(),
    SQLColumn('id', Integer, primary_key=True, autoincrement=False),
    SQLColumn('parent_id', Integer),
    SQLColumn('body', String(40)),
)
CREATE_PASSAGES = 'CREATE TABLE dtb_test_vec_passages (id INT PRIMARY KEY, parent_id INT, body VARCHAR(40))'


async def test_the_query_vector_and_text_are_bound_and_no_statement_message_or_log_line_holds_them_or_a_search_value(
    maria: Maria, caplog: pytest.LogCaptureFixture
):
    """PRD-F49, PRD-F50, PRD-A6 on MariaDB (#649): through `fetch_sync` and `fetch`, a query vector, a search value
    (`qz7`) and a query text (`zq8`), which every label and every child text holds, are bound: each request binds the
    vector as one value and no statement's text holds any of them, over the table's rows and over a child table's
    texts (`child_text`); no log line of the library holds any, at DEBUG, nor does any message it answers or raises: a
    user's mistake beside the vector (a control character), and the refusal of the inner product, of
    `vector_type='halfvec'` and of `extension_schema`. The requests are answered (the rows are found). Catches the
    vector, the value or the text rendered into the SQL (a `VEC_FromText` of a literal, `literal_execute`), and any of
    them quoted by a log line or a message. It cannot see a log line or message of a path it does not run, nor the
    database's own error."""
    caplog.set_level(logging.DEBUG, logger='datatables_backend')
    rows = [row(key, 'crimson', [key * 0.25, 1.5, -0.75], label=f'qz7 {UNSAID_TEXT} item {key}') for key in range(1, 6)]
    stored(maria, rows)
    maria.run(CREATE_TEXTS)
    maria.run(INSERT_TEXTS, [(key, key, f'{UNSAID_TEXT} chunk', None) for key in range(1, 6)])
    fused = SQLTable(
        vectors, COLUMNS, vector_search=VectorSearch('embedding', 3, top_k=3), full_text_search=FullTextSearch(label_at)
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
    bound_each: list[bool] = []
    for table, keywords in ((fused, asked), (by_child_text, asked), (fused, nearest(UNSAID_VECTOR))):
        start = len(maria.sent)
        for response in await answered(table, maria, searched, **keywords):
            precondition(len(ids(response)) == 3, f'answered {ids(response)}')
        bound_each.append(any(binds_vector(parameters, UNSAID_VECTOR) for _, parameters in maria.sent[start:]))
    assert bound_each == [True, True, True], maria.statements()
    messages: list[str] = []
    mistaken = request(*NAMES, search={'value': 'qz7\x01', 'regex': False})
    for response in await answered(fused, maria, mistaken, **asked):
        precondition(response.errorCode == 'invalid_character', f'answered {response.errorCode}')
        messages.append(str(response.error))
    for options in ({'distance': 'inner_product'}, {'vector_type': 'halfvec'}, {'extension_schema': 'extensions'}):
        outcomes = await refused(searching(**options), maria, searched, **nearest(UNSAID_VECTOR))
        precondition(all(isinstance(each, SchemaError) for each in outcomes), f'{options}: {outcomes}')
        messages += [str(each) for each in outcomes]
    statements = maria.statements()
    assert [(needle, each) for each in statements for needle in UNSAID if needle in each] == []
    logged = logged_by_library(caplog)
    assert [needle for needle in UNSAID if needle in logged] == []
    assert [(needle, each) for each in messages for needle in UNSAID if needle in each] == []


# -- full text beside the vector (PRD-F50, #642, #643, #603) ----------------------------------------------------------

#: tests/test_sql_vector.py's `FUSION_ROWS` as `dtb_test_vec_items` holds them
FUSION_STORED: list[Stored] = [
    (each['id'], each['label'], each['team'], each['active'], each['v']) for each in FUSION_ROWS
]


def fusing(query: Callable[[Any], Any] = label_at, **options: Any) -> SQLTable:
    """`vectors` under l2 with `top_k` 3 and the full-text ranking ``query``, as tests/test_sql_vector.py's `fusing`."""
    return SQLTable(
        vectors,
        COLUMNS,
        vector_search=VectorSearch('embedding', 3, distance='l2', top_k=3, **options),
        full_text_search=FullTextSearch(query),
    )


@pytest.mark.parametrize(('words', 'column_search', 'expected'), FUSED)
async def test_a_query_text_and_a_query_vector_answer_the_top_k_rows_fused_by_reciprocal_rank_on_mariadb(
    maria: Maria, words: str, column_search: dict[str, dict[str, Any]], expected: list[int]
):
    """PRD-F50, PRD-O11 on MariaDB (#649): with a query text beside a query vector, `fetch_sync` and `fetch` answer the
    rows PostgreSQL, SQLite, DuckDB and Oracle answer (tests/test_sql_vector.py's `FUSED`, reckoned by hand): the
    `top_k` best sums of 1/(60 + place) over the text half (MariaDB's `INSTR`) and the nearest rows, a tie by the
    nearest place; a row without a vector (1) enters through the text; `recordsTotal` is every row, `recordsFiltered`
    the rows kept. Catches MariaDB's refusal kept (today's `SchemaError`), the halves not summed, a row without a vector
    dropped from the text half, and a filter applied to one half only."""
    stored(maria, FUSION_STORED)
    params = request(*NAMES, column_search=column_search)
    for response in await answered(fusing(), maria, params, **nearest(ORIGIN), query_text=words):
        assert (ids(response), response.recordsTotal, response.recordsFiltered) == (expected, 6, len(expected))


@pytest.mark.parametrize(('words', 'column_search', 'expected'), ALONE)
async def test_a_query_text_alone_on_a_table_with_vector_search_answers_the_top_k_matches_on_mariadb(
    maria: Maria, words: str, column_search: dict[str, dict[str, Any]], expected: list[int]
):
    """PRD-F50 (#603) on MariaDB, a still-works guard of #649: a query text without a query vector on a table that
    declares `vector_search` beside its `full_text_search` is answered with the text half alone, `VectorSearch`'s
    `top_k` (3), as on SQLite (`ALONE`), through `fetch_sync` and `fetch`; `recordsTotal` every row, `recordsFiltered`
    the rows kept. Catches the text alone sent down the vector's draw (refused without a vector, or every row), and the
    cut or the order lost."""
    stored(maria, FUSION_STORED)
    params = request(*NAMES, column_search=column_search)
    for response in await answered(fusing(), maria, params, query_text=words):
        assert (ids(response), response.recordsTotal, response.recordsFiltered) == (expected, 6, len(expected))


def any_word_at(text: Any) -> tuple[Any, Any]:
    """An app's ranking of a text by any of its words, in MariaDB's SQL over the bound text: a row matches where its
    label holds one of the text's words (`REGEXP_INSTR` over the words joined by `|`), nearer its start scoring higher.
    For a text without regular-expression characters, as the test's own."""
    position = func.regexp_instr(vectors.c.label, func.replace(text, ' ', '|'))
    return position > 0, -position


async def test_a_sentence_finds_a_row_by_one_of_its_words_and_ranks_it_against_another_row_on_mariadb(maria: Maria):
    """PRD-F50 on MariaDB (#649): a sentence that holds `kiwi` among words no label holds (`SENTENCE`), under an app's
    ranking by any of its words (`any_word_at`, over the bound text), finds the rows by that one word, ranked by where
    it stands: alone, 1 (at 1), 5 (at 3), 2 (at 4), `ALONE`'s `kiwi`; beside the query vector, `FUSED`'s `kiwi`, 2, 4,
    1, through `fetch_sync` and `fetch`. Catches the text bound where MariaDB's SQL cannot read it as text (a function
    over the bound value), the text half's order lost, and MariaDB's refusal of the fusion kept (today's
    `SchemaError`)."""
    stored(maria, FUSION_STORED)
    table = fusing(any_word_at)
    for response in await answered(table, maria, request(*NAMES), query_text=SENTENCE):
        assert (ids(response), response.recordsFiltered) == ([1, 5, 2], 3)
    for response in await answered(table, maria, request(*NAMES), **nearest(ORIGIN), query_text=SENTENCE):
        assert (ids(response), response.recordsFiltered) == ([2, 4, 1], 3)


# -- child vectors: a parent's distance is its nearest child vector's (PRD-D26) -----------------------------------------

#: The parents of child vectors: `vectors` without its vector column, which a parent need not have
parents = Table(
    'dtb_test_vec_items',
    MetaData(),
    SQLColumn('id', Integer, primary_key=True, autoincrement=False),
    SQLColumn('label', String(40)),
    SQLColumn('team', String(10)),
    SQLColumn('active', Boolean),
)
#: The child table of child vectors: any number per parent, `parent_id` holding the parent's key
chunks = Table(
    'dtb_test_vec_chunks',
    MetaData(),
    SQLColumn('id', Integer, primary_key=True, autoincrement=False),
    SQLColumn('parent_id', Integer),
    SQLColumn('embedding', LargeBinary),
)
CREATE_CHUNKS = 'CREATE TABLE dtb_test_vec_chunks (id INT PRIMARY KEY, parent_id INT, embedding {kind})'
INSERT_CHUNKS = 'INSERT INTO dtb_test_vec_chunks (id, parent_id, embedding) VALUES (%s, %s, %s)'


def family(
    maria: Maria,
    parent_rows: Sequence[Parent],
    children: Sequence[Child],
    *,
    kind: str = 'VECTOR(3)',
    tables: tuple[str, str] = (CREATE_UNVECTORED, CREATE_CHUNKS),
) -> None:
    """``parent_rows`` in a new `dtb_test_vec_items` and ``children`` in a new `dtb_test_vec_chunks`, created by
    ``tables``' two statements, a vector column of the type ``kind``."""
    for create in tables:
        maria.run(create.format(kind=kind))
    maria.run(INSERT_PARENTS, parent_rows)
    maria.run(INSERT_CHUNKS, children)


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


@pytest.mark.parametrize(('distance', 'undistanced'), UNDISTANCED_CASES)
async def test_child_vectors_rank_each_parent_once_by_its_nearest_usable_child_under_every_filter_paged_and_ordered(
    maria: Maria, distance: Distance, undistanced: list[float] | None
):
    """PRD-D26, PRD-F49, PRD-O10, PRD-C21 on MariaDB (#649): `fetch_sync` and `fetch` with a query vector rank each
    parent the base filter, the scope and the request's filter leave once, by its nearest child vector (cosine, l2),
    exact, a tie by the parent's key (3 before 6, whose child has the lower key), at most `top_k` (4): a child whose
    vector is NULL, or a zero vector under cosine (MariaDB's 0.0, less than every usable distance), takes no part and
    never wins over a usable sibling (7's), a parent with only such children (13) or with none (14) takes no part, so
    `top_k` 20 answers the 9 parents with a distance; `recordsTotal` counts parents under the base filter and the scope
    (12), `recordsFiltered` the parents kept; `start` and `length` walk the draw, and a client's order sorts the draw's
    parents (by label) and then cuts its window. Catches MariaDB's refusal kept (today's `SchemaError`), the hidden NaN
    winning a parent's `MIN` (7 and 13 first at 0.0), a parent ranked by its farthest or average child or repeated per
    child, a filter dropped, and `top_k` or either count taken in child rows."""
    children = [*FAMILY_CHILDREN, (107, 5, None), (109, 7, undistanced), (113, 13, undistanced), (114, 13, None)]
    family(maria, FAMILY_PARENTS, children)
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
        ('its second page of 2', four, request(*NAMES, column_search=CRIMSON, start=2, length=2), drawn[2:], 4),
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
        for response in await answered(table, maria, params, scope=parents.c.id != 11, **nearest(QUERY)):
            assert (ids(response), response.recordsTotal, response.recordsFiltered) == (expected, 12, filtered), case


async def test_max_exact_rows_changes_nothing_under_child_vectors_on_mariadb(maria: Maria):
    """PRD-D26, PRD-C21 on MariaDB (#649): with `max_exact_rows` at `top_k` (3) and six child rows, more than that,
    `fetch_sync` and `fetch` answer the exact 3 nearest parents and count once, the total. Catches the bound honoured
    as on PostgreSQL (the count, then a draw of 3 child rows, which holds parent 1 alone: a capped answer of one
    parent)."""
    family(maria, BOUND_PARENTS, BOUND_CHILDREN)
    table = by_children(top_k=3, max_exact_rows=3)
    for response, sent in await statements_of_one_request(table, maria, request(*NAMES), **nearest(QUERY)):
        assert ids(response) == nearest_parents(BOUND_CHILDREN, {1, 2, 3, 4}, 'cosine', 3)
        assert len([each for each, _ in sent if COUNT.search(each)]) == 1, [each for each, _ in sent]


@pytest.mark.parametrize(
    ('tables', 'kind', 'named'),
    [
        pytest.param(
            (CREATE_UNVECTORED, CREATE_CHUNKS), 'VECTOR(3)', (), id='a fitting child beside a parent without the column'
        ),
        pytest.param(
            (CREATE, CREATE_CHUNKS), 'VECTOR(4)', ('embedding', '4'), id='a VECTOR(4) child beside a fitting parent'
        ),
        pytest.param(
            (CREATE, 'CREATE TABLE dtb_test_vec_chunks (id INT PRIMARY KEY, parent_id INT)'),
            'VECTOR(3)',
            ('embedding', 'dtb_test_vec_chunks'),
            id='a child without the column beside a parent with it',
        ),
    ],
)
async def test_the_check_under_child_vectors_reads_the_childs_table(
    maria: Maria, tables: tuple[str, str], kind: str, named: tuple[str, ...]
):
    """PRD-D26, PRD-D25 on MariaDB (#649): under child vectors, `check_vector_search_sync` and `check_vector_search`
    read the vector column in the child's table: a fitting `VECTOR(3)` child (a vector and a NULL) beside a parent
    without the column returns True; a `VECTOR(4)` child beside a parent whose own column is a `VECTOR(3)` raises
    `SchemaError` naming the column and its dimensions; a child without the column, beside a parent with it, raises
    `SchemaError` naming the column and the child's table. Catches MariaDB's refusal kept (today's `SchemaError`, which
    names none of these), and the parent's table checked in place of the child's."""
    for create in tables:
        maria.run(create.format(kind=kind))
    maria.run(INSERT_PARENTS, [(1, 'item 1', 'crimson', True), (2, 'item 2', 'crimson', True)])
    if 'embedding' in tables[1]:
        maria.run(INSERT_CHUNKS, [(1, 1, [1, 0, 0] if kind == 'VECTOR(3)' else [1, 0, 0, 0]), (2, 1, None)])
    for outcome in await checked(by_children(), maria):
        if not named:
            assert outcome is True, repr(outcome)
            continue
        assert isinstance(outcome, SchemaError), repr(outcome)
        assert named_in(str(outcome), *named) == [], str(outcome)


async def test_a_query_text_is_fused_with_the_nearest_parents_of_child_vectors_on_mariadb(maria: Maria):
    """PRD-F50, PRD-D26 on MariaDB (#649): with child vectors, a query text beside the query vector is fused with the
    nearest parents, each ranked once by its nearest child, through `fetch_sync` and `fetch`, as `FUSED`'s first case
    reckons it: `kiwi` answers 2, 4, 1 (parent 1, whose only child has no vector, entering through the text),
    `recordsTotal` the 6 parents and `recordsFiltered` the 3 rows kept. Catches MariaDB's refusal kept (today's
    `SchemaError`), and the fusion fed child rows instead of parents."""
    family(maria, FUSION_PARENTS, FUSION_CHILDREN)
    table = by_children(distance='l2', top_k=3, full_text_search=FullTextSearch(partial(instr, table=parents)))
    for response in await answered(table, maria, request(*NAMES), **nearest(ORIGIN), query_text='kiwi'):
        assert (ids(response), response.recordsTotal, response.recordsFiltered) == ([2, 4, 1], 6, 3)


# -- a query text over a child table: a parent scores as its best child text (PRD-F50, #643) ------------------------


def child_texted(maria: Maria, shape: str) -> tuple[SQLTable, Table]:
    """tests/test_sql_vector_sqlite.py's `child_texted` on MariaDB: #643's rows in ``shape``'s tables, and the table
    over them (under l2 with `top_k` 3, the base filter `team` not `violet`, `in_body` over the child texts' table and
    `child_text` naming it) and its parents' table; the vectors are the parents' own (`OWN`) or child vectors in
    `dtb_test_vec_chunks` (`FUSION_CHILDREN`), beside the texts in `dtb_test_vec_passages` (`ANOTHER`) or among them
    (`SAME`)."""
    own = shape == OWN
    maria.run(CREATE.format(kind='VECTOR(3)') if own else CREATE_UNVECTORED)
    maria.run(CREATE_TEXTS)
    maria.run(CREATE_PASSAGES)
    if own:
        maria.run(INSERT, [*FUSION_STORED, *((*each, None) for each in LEFT_OUT)])
    else:
        maria.run(INSERT_PARENTS, [*FUSION_PARENTS, *LEFT_OUT])
        maria.run(INSERT_TEXTS, [(key, owner, None, vector) for key, owner, vector in FUSION_CHILDREN])
    if shape == ANOTHER:
        maria.run('INSERT INTO dtb_test_vec_passages (id, parent_id, body) VALUES (%s, %s, %s)', CHILD_TEXTS)
    else:
        maria.run(INSERT_TEXTS, [(*each, None) for each in CHILD_TEXTS])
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
        full_text_search=FullTextSearch(partial(in_body, table=child)),
        child_text=child_text(child),
        **vectored,
    )
    return table, source


@pytest.mark.parametrize('shape', [OWN, ANOTHER, SAME])
async def test_a_query_text_over_child_texts_ranks_each_parent_once_by_its_best_child_on_mariadb(
    maria: Maria, shape: str
):
    """#643, PRD-F50 over a child table on MariaDB (#649): with `child_text`, the text half is the parents with a
    matching child text under the base filter, the scope and the request's column search, each once and scored by its
    best text, fused by parent with the nearest rows: `kiwi` answers `CHILD_FUSED`'s reckoning, 4, 3, 2, through
    `fetch_sync` and `fetch`, `recordsTotal` the 7 parents under the base filter and the scope and `recordsFiltered`
    the 3 kept, with the parents' own vectors, and with child vectors in another table or in the texts' own (the
    vector alone answers 4, 2, 3: asserted first). Catches MariaDB's refusal kept (today's `SchemaError`), and each
    mistake `CHILD_FUSED` reckons (a parent by its worst or first text, repeated per text, `top_k` cut in texts, a tie
    by the text's key, a filter left out of the text half)."""
    table, source = child_texted(maria, shape)
    params = request(*NAMES, column_search=E_TEAMS)
    scope = source.c.id != 8
    for response in await answered(table, maria, params, scope=scope, **nearest(ORIGIN)):
        precondition(ids(response) == [4, 2, 3], f'the vector alone answers {ids(response)}')
    for response in await answered(table, maria, params, scope=scope, **nearest(ORIGIN), query_text='kiwi'):
        assert (ids(response), response.recordsTotal, response.recordsFiltered) == (CHILD_FUSED, 7, 3)


async def test_a_query_text_alone_over_child_texts_ranks_each_parent_once_by_its_best_child_on_mariadb(maria: Maria):
    """PRD-F50 over a child table (#643) alone (#603) on MariaDB, a still-works guard of #649: with `child_text` and no
    query vector, `kiwi` is answered with the parents that have a matching child text under every filter, each once by
    its best text, at most `top_k` (3): 3, 2, 4, `recordsTotal` 7 and `recordsFiltered` 3, as on SQLite, through
    `fetch_sync` and `fetch`. Today's answer, pinned so that MariaDB's new path leaves it as it is. Catches a parent
    ranked by its worst text, repeated per text, the cut taken in texts, and a filter left out."""
    _, source = child_texted(maria, OWN)
    table = SQLTable(
        source,
        COLUMNS,
        base_filter=source.c.team != 'violet',
        full_text_search=words_search(partial(in_body, table=texts), 3),
        child_text=child_text(texts),
    )
    params = request(*NAMES, column_search=E_TEAMS)
    for response in await answered(table, maria, params, scope=source.c.id != 8, query_text='kiwi'):
        assert (ids(response), response.recordsTotal, response.recordsFiltered) == ([3, 2, 4], 7, 3)


# -- the distance and the nearest child's columns as row fields (#602) ------------------------------------------------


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


#: A key of its own, `id`, unique over the table: `ChildVectors` takes the primary key
OWN_KEY = ChildShape(
    'CREATE TABLE dtb_test_vec_chunks (id INT PRIMARY KEY, parent_id INT, body VARCHAR(40), written DATETIME, '
    'embedding VECTOR(3))',
    noted_table('id', with_parent=False),
    'INSERT INTO dtb_test_vec_chunks (id, parent_id, body, written, embedding) VALUES (%s, %s, %s, %s, %s)',
    lambda parent, key: parent * 100 + key,
    {},
)
#: Keyed by the parent and a position, which repeats across parents: `unique_key='position'`
POSITIONED = ChildShape(
    'CREATE TABLE dtb_test_vec_chunks (position INT, parent_id INT, body VARCHAR(40), written DATETIME, '
    'embedding VECTOR(3), PRIMARY KEY (parent_id, position))',
    noted_table('position', with_parent=True),
    'INSERT INTO dtb_test_vec_chunks (position, parent_id, body, written, embedding) VALUES (%s, %s, %s, %s, %s)',
    lambda _, key: key,
    {'unique_key': 'position'},
)
CHILD_SHAPES = [
    pytest.param(OWN_KEY, id="the child's key of one column"),
    pytest.param(POSITIONED, id="a position unique among a parent's children"),
]


def noted_family(
    maria: Maria,
    shape: ChildShape,
    parent_rows: Sequence[Parent],
    children: Sequence[Noted],
    undistanced: list[float] | None,
) -> None:
    """``parent_rows`` in a new `dtb_test_vec_items` and ``children`` in a new `dtb_test_vec_chunks` of ``shape``, each
    `UNDISTANCED` vector stored as ``undistanced``."""
    maria.run(CREATE_UNVECTORED)
    maria.run(shape.create)
    maria.run(INSERT_PARENTS, parent_rows)
    maria.run(
        shape.insert,
        [
            (shape.stored_key(owner, key), owner, body, written, undistanced if vector == UNDISTANCED else vector)
            for key, owner, body, written, vector in children
        ],
    )


def by_nearest_child(shape: ChildShape, **options: Any) -> SQLTable:
    """`parents` over child vectors in ``shape``'s table, showing `NOTED_COLUMNS` of the nearest child and the distance
    (#602); `full_text_search` goes to the table, the rest of ``options`` to `VectorSearch`."""
    table_options = {name: options.pop(name) for name in ('full_text_search',) if name in options}
    return SQLTable(
        parents,
        COLUMNS,
        vector_search=VectorSearch('embedding', 3, distance_column=DISTANCE, **options),
        child_vectors=ChildVectors(shape.table, 'parent_id', columns=NOTED_COLUMNS, **shape.options),
        **table_options,
    )


@pytest.mark.parametrize('distance', DISTANCES)
async def test_each_row_carries_its_distance_to_the_query_vector_under_every_order_and_page(
    maria: Maria, distance: Distance
):
    """#602, PRD-D25, PRD-O10 on MariaDB (#649): a table that declares `distance_column` answers a query vector, through
    `fetch_sync` and `fetch`, with each row's distance under that name, as the declared distance defines it (cosine,
    l2), nearest first, under a client's order (by label) and on each page of the draw. Catches the distance of the
    other metric, and a distance read from another row than its own."""
    table = SQLTable(
        vectors,
        COLUMNS,
        base_filter=vectors.c.active.is_(True),
        vector_search=VectorSearch('embedding', 3, distance=distance, top_k=4, distance_column=DISTANCE),
    )
    stored(maria, NEAR_ROWS)
    drawn = nearest_of(KEPT, distance, 4)
    by_label = sorted(drawn, key=label_of)
    label_order = [{'column': 1, 'dir': 'asc'}]
    cases = [
        ('the whole draw', request(*NAMES, column_search=CRIMSON), drawn),
        ('its second page of 2', request(*NAMES, column_search=CRIMSON, start=2, length=2), drawn[2:]),
        (
            'ordered by label from 1, 2 rows',
            request(*NAMES, column_search=CRIMSON, order=label_order, start=1, length=2),
            by_label[1:3],
        ),
    ]
    for case, params, keys in cases:
        expected = [(key, close_to(pgvector_distance(distance, KEPT[key], QUERY))) for key in keys]
        for response in await answered(table, maria, params, scope=vectors.c.id != 11, **nearest(QUERY)):
            assert [(each['id'], each[DISTANCE]) for each in response.data] == expected, case


@pytest.mark.parametrize('shape', CHILD_SHAPES)
@pytest.mark.parametrize(('distance', 'undistanced'), UNDISTANCED_CASES)
async def test_each_row_carries_its_nearest_usable_childs_columns_and_distance_under_every_order_and_page(
    maria: Maria, shape: ChildShape, distance: Distance, undistanced: list[float] | None
):
    """#602, PRD-D26 on MariaDB (#649): under child vectors that declare child columns, each row of `fetch_sync` and
    `fetch` carries, in `to_dict()`'s JSON values, its distance and the columns of its nearest child whose distance is
    a number: a tie on distance by the child's key ascending (2's lower key, stored last), never a child whose vector
    is NULL or a zero vector under cosine (3's, of the lower keys, whose 0.0 would be the least), with the child
    table's own key or a position unique among one parent's children (`unique_key`); nearest first, under a client's
    order, on a page from the second row; a parent with no such child (5) takes no part. Catches MariaDB's refusal
    kept (today's `SchemaError`), the hidden NaN in the fields' statement (3's zero child shown with 0.0, and 5
    answered), a child picked by the order it was stored or by the highest key, the position joined without its
    parent, and another row's fields."""
    noted_family(maria, shape, NOTED_PARENTS, NOTED_CHILDREN, undistanced)
    best = nearest_noted(NOTED_CHILDREN, distance)
    precondition(sorted(best) == [1, 2, 3, 4], f'the parents with a usable child are {sorted(best)}')
    drawn = sorted(best, key=lambda key: (best[key][0], key))
    by_label = sorted(drawn, key=label_of)
    label_order = [{'column': 1, 'dir': 'asc'}]
    cases = [
        ('nearest first', request(*NAMES), drawn),
        ('a page of 2 from the second', request(*NAMES, start=1, length=2), drawn[1:3]),
        ('ordered by label', request(*NAMES, order=label_order), by_label),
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
        for response in await answered(table, maria, params, **nearest(QUERY)):
            assert response.to_dict()['data'] == expected, case


@pytest.mark.parametrize('shape', ['own column', 'child vectors'])
async def test_a_row_the_text_half_alone_finds_carries_its_own_distance_and_nearest_child_on_mariadb(
    maria: Maria, shape: str
):
    """#602, PRD-F50 on MariaDB (#649): with a query text beside the query vector (`FUSED`'s `kiwi`, alone and among
    `red`), each row of `fetch_sync` and `fetch` carries its distance (and its nearest child's columns) whichever half
    found it: 5, which the text alone finds among `red`, its own (9, `near 5`); 1, which the text alone finds and has
    no vector (NULL on its own column; two NULL children), None for each field. Catches a row the text half found
    given None though it has a vector, and a row without a vector given a distance or a child's columns."""
    if shape == 'own column':
        stored(maria, FUSION_STORED)
        table = fusing(distance_column=DISTANCE)
        shown: tuple[str, ...] = (DISTANCE,)
    else:
        noted_family(maria, OWN_KEY, FUSION_PARENTS, FUSION_NOTED, None)
        table = by_nearest_child(
            OWN_KEY, distance='l2', top_k=3, full_text_search=FullTextSearch(partial(instr, table=parents))
        )
        shown = (DISTANCE, 'chunk_text')
    red = {'team': {'value': 'red'}}
    for column_search, keys in (({}, [2, 4, 1]), (red, [2, 5, 3])):
        reckoned = {key: (close_to(FUSION_GAPS[key]), None if key == 1 else f'near {key}') for key in keys}
        expected = [(key, *reckoned[key][: len(shown)]) for key in keys]
        params = request(*NAMES, column_search=column_search)
        for response in await answered(table, maria, params, **nearest(ORIGIN), query_text='kiwi'):
            assert [(each['id'], *(each[name] for name in shown)) for each in response.data] == expected


def l2_of(vector: str, query: str) -> float:
    """`VEC_DISTANCE_EUCLIDEAN` over the JSON text of two vectors."""
    return math.dist(json.loads(vector), json.loads(query))


@pytest.mark.parametrize('shape', ['own column', 'child vectors'])
def test_a_table_that_shows_the_distance_alone_reads_each_rows_least_one(shape: str):
    """#602, PRD-D26 on MariaDB (#649): a table that declares `distance_column` and no child column shows each row's
    distance, under child vectors the least of its child rows' (1's two, of which the first stored is the farther). It
    runs on every leg, over SQLite with MariaDB's two functions (`stand_in`), vectors stored as JSON text. Catches a
    statement of the row fields that cannot be built, or gives another child row's distance."""
    engine = stand_in('mariadb')

    def connected(connection: Any, _record: object) -> None:
        connection.create_function('vec_fromtext', 1, lambda text: text)
        connection.create_function('vec_distance_euclidean', 2, l2_of)

    event.listen(engine, 'connect', connected)
    own = shape == 'own column'
    rows = [(1, 'item 1', 'red', True), (2, 'item 2', 'red', True)]
    with engine.begin() as connection:
        if own:
            connection.exec_driver_sql(CREATE.format(kind='TEXT'))
            vectored = [(*rows[0], '[1, 0, 0]'), (*rows[1], '[0, 3, 0]')]
            connection.exec_driver_sql('INSERT INTO dtb_test_vec_items VALUES (?, ?, ?, ?, ?)', vectored)
        else:
            connection.exec_driver_sql(CREATE_UNVECTORED)
            connection.exec_driver_sql('INSERT INTO dtb_test_vec_items VALUES (?, ?, ?, ?)', rows)
            connection.exec_driver_sql(CREATE_CHUNKS.format(kind='TEXT'))
            children = [(11, 1, '[9, 0, 0]'), (12, 1, '[1, 0, 0]'), (21, 2, '[0, 3, 0]')]
            connection.exec_driver_sql('INSERT INTO dtb_test_vec_chunks VALUES (?, ?, ?)', children)
    table = (searching if own else by_children)(distance='l2', distance_column=DISTANCE)
    with Session(engine) as session:
        response = table.fetch_sync(request(*NAMES), session, **nearest([0, 0, 0]))
    assert [(each['id'], each[DISTANCE]) for each in response.data] == [(1, 1.0), (2, 3.0)]


#: A query vector and a row's vector at a cosine distance that is a number; `kiwi`'s are the zero vector and NULL
ZERO_QUERY = [1, 0, 0]
FIG = [2, 1, 0]


@pytest.mark.parametrize('shape', ['own column', 'child vectors'])
async def test_a_row_the_text_half_alone_finds_with_only_a_zero_vector_carries_none_under_cosine_on_mariadb(
    maria: Maria, shape: str
):
    """#602, PRD-F50 on MariaDB (#649): under cosine, a query text beside the query vector finds `kiwi`, whose only
    vectors are the zero vector (MariaDB's 0.0, the hidden NaN) and NULL, by its text alone, and the vector finds
    `fig`: the rows are `fig`, then `kiwi` (a tie by the nearest place), through `fetch_sync` and `fetch`; `fig`
    carries its distance (and its chunk), and `kiwi` None in `response.data` itself for the distance and, under child
    vectors, for the chunk's columns. Catches MariaDB's 0.0 passed on as `kiwi`'s distance, `kiwi` drawn as the nearest
    row (both halves, so first), and the zero vector's chunk shown as the nearest because its 0.0 was the least."""
    gap = close_to(pgvector_distance('cosine', FIG, ZERO_QUERY))
    if shape == 'own column':
        stored(maria, [row(1, 'red', [0, 0, 0], label='kiwi'), row(2, 'red', FIG, label='fig')])
        table = SQLTable(
            vectors,
            COLUMNS,
            vector_search=VectorSearch('embedding', 3, top_k=3, distance_column=DISTANCE),
            full_text_search=FullTextSearch(label_at),
        )
        expected: list[tuple[Any, ...]] = [(2, gap), (1, None)]
        fields: tuple[str, ...] = ('id', DISTANCE)
    else:
        maria.run(CREATE_UNVECTORED)
        maria.run(CREATE_TEXTS)
        maria.run(INSERT_PARENTS, [(1, 'kiwi', 'red', True), (2, 'fig', 'red', True)])
        maria.run(INSERT_TEXTS, [(11, 1, 'zero', [0, 0, 0]), (12, 1, 'none', None), (21, 2, 'near', FIG)])
        table = SQLTable(
            parents,
            COLUMNS,
            vector_search=VectorSearch('embedding', 3, top_k=3, distance_column=DISTANCE),
            child_vectors=ChildVectors(texts, 'parent_id', columns=[Column('chunk_text', field='body')]),
            full_text_search=FullTextSearch(partial(instr, table=parents)),
        )
        expected = [(2, gap, 'near'), (1, None, None)]
        fields = ('id', DISTANCE, 'chunk_text')
    for response in await answered(table, maria, request(*NAMES), **nearest(ZERO_QUERY), query_text='kiwi'):
        assert [tuple(each[name] for name in fields) for each in response.data] == expected


# -- the URL most apps write: mysql+ on a MariaDB server (PRD-D25) ------------------------------------------------


def as_mysql(url: str) -> str:
    """``url`` under MySQL's name, its driver kept: `mariadb+pymysql://...` as `mysql+pymysql://...`."""
    parsed = make_url(url)
    return parsed.set(drivername=f'mysql+{parsed.get_driver_name()}').render_as_string(hide_password=False)


@pytest.mark.parametrize('asks', ['fetch', 'check_vector_search'])
async def test_a_mysql_url_on_a_mariadb_server_runs_the_search_by_meaning(maria: Maria, asks: str):
    """PRD-D25 on MariaDB (#649): an app that names its MariaDB server with a `mysql+` URL (the leg's drivers under
    MySQL's name), whose dialect SQLAlchemy names `mysql` and learns is MariaDB only once it has connected (asserted
    first, on new engines), gets the nearest rows from `fetch_sync` and `fetch`, and, on other new engines, True from
    `check_vector_search_sync` and `check_vector_search`, each the first thing its engine does. Catches the dialect's
    name read alone (`mysql`: MySQL's refusal), and `is_mariadb` read before the session has connected (False until
    then)."""
    stored(maria, NEAR_ROWS)
    engine, asynchronous = create_engine(as_mysql(SQL_URLS[0])), async_engine(as_mysql(SQL_URLS[1]))
    try:
        dialects = [
            (each.dialect.name, cast('MySQLDialect', each.dialect).is_mariadb) for each in (engine, asynchronous)
        ]
        precondition(dialects == [('mysql', False)] * 2, f'the dialects before a connection: {dialects}')
        table = SQLTable(vectors, COLUMNS, vector_search=VectorSearch('embedding', 3, top_k=4))
        params = request(*NAMES, column_search=CRIMSON)
        with Session(engine) as session:
            try:
                synced: object = (
                    ids(table.fetch_sync(params, session, **nearest(QUERY)))
                    if asks == 'fetch'
                    else table.check_vector_search_sync(session)
                )
            except Exception as error:  # the outcome, asserted below
                synced = error
        async with AsyncSession(asynchronous) as async_session:
            try:
                fetched: object = (
                    ids(await table.fetch(params, async_session, **nearest(QUERY)))
                    if asks == 'fetch'
                    else await table.check_vector_search(async_session)
                )
            except Exception as error:  # the outcome, asserted below
                fetched = error
    finally:
        engine.dispose()
        await asynchronous.dispose()
    expected = nearest_of(CRIMSON_ROWS, 'cosine', 4) if asks == 'fetch' else True
    assert [synced, fetched] == [expected, expected]
