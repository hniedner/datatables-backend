"""Search by meaning on SQL Server 2025, exact, through the public API (PRD-D25, PRD-D26, PRD-F49, PRD-F50, PRD-C21,
PRD-O10, PRD-A6, #602, #647).

SQL Server 2025 stores a vector in a `VECTOR(n)` column (float32, at most 1,998 dimensions) and computes the three
distances with `VECTOR_DISTANCE('cosine' | 'euclidean' | 'dot', a, b)` (dot negated, as pgvector's `<#>`), always exact,
so a table on the `mssql` dialect takes `vector_search`, and with it `child_vectors`, `full_text_search` and
`child_text`; `max_exact_rows` changes nothing. A vector converts from the text of a JSON array, which is how the query
vector is bound; the declared SQLAlchemy type of the column is never read (`LargeBinary` here; SQLAlchemy reflects a
`VECTOR(3)` as `VARBINARY(20)`, and a driver without native support reads it as `varchar(max)`). A `VECTOR(n)` column
cannot hold NaN, infinity or another length (SQL Server refuses them when stored), so a stored vector has no usable
distance only where it is NULL, or a zero vector under cosine, which SQL Server answers as 1.0, a number: it takes no
part, as on the other databases. Each test creates its tables in raw SQL through pyodbc's own cursor, a vector as its
JSON text, and runs `fetch_sync` and `fetch` (pyodbc and aioodbc, CI's drivers), each on a session of its own; the
expected rows come from the reference evaluator's `pgvector_distance` over small whole numbers and reuse
tests/test_sql_vector_sqlite.py's rows, reckonings and helpers where the vectors are the same. A refusal is asserted on
what `raised` returns, never with `pytest.raises`; a setup a test leans on is asserted first with `precondition`.

The legs: DTB_SQL_URL and DTB_SQL_ASYNC_URL naming a SQL Server database (`mssql+pyodbc://...` and
`mssql+aioodbc://...`, CI's `sqlserver` job). On SQL Server 2025 every test runs but those of a server without the
vector type; on SQL Server 2022 (CI's 2022 leg), which has no `VECTOR` type, only the refusals that hold on both and
the refusal of a server without vectors run, each other test skipping, saying so (`NO_VECTOR_TYPE`); on any other leg
each test skips (`NO_SQLSERVER`). The tests own the tables `dtb_test_vec_items`, `dtb_test_vec_keys`,
`dtb_test_vec_chunks` and `dtb_test_vec_passages` in the database's default schema, each dropped before each test, the
synonym `dtb_test_vec_alias`, and the database `dtb_test_vec_other` with its `dtb_test_vec_items`; one
test turns the database's `PREVIEW_FEATURES` on for a float16 column and off again when it ends.

The tests of docs/usage.md's graph data inside a SQL database (#735) need no vectors, so they run on both releases: they
run the guide's blocks as printed (tests/graph_recipe.py) over the node table `dtb_test_graph_person` and the edge table
`dtb_test_graph_knows`, which they own too.
"""

from collections.abc import AsyncIterator
from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from dataclasses import field
from datetime import datetime
from functools import partial
import json
import logging
import math
import re
from typing import Any
from typing import cast
import uuid
from xml.etree import ElementTree

import pytest
from sqlalchemy import CHAR
from sqlalchemy import UUID
from sqlalchemy import Boolean
from sqlalchemy import Column as SQLColumn
from sqlalchemy import DateTime
from sqlalchemy import Engine
from sqlalchemy import Integer
from sqlalchemy import LargeBinary
from sqlalchemy import MetaData
from sqlalchemy import Numeric
from sqlalchemy import String
from sqlalchemy import Table
from sqlalchemy import Unicode
from sqlalchemy import Uuid
from sqlalchemy import column
from sqlalchemy import create_engine
from sqlalchemy import event
from sqlalchemy import func
from sqlalchemy import literal_column
from sqlalchemy import select
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session
from sqlalchemy.sql import quoted_name
from sqlalchemy.types import NullType
from sqlalchemy.types import TypeEngine

from datatables_backend import Column
from datatables_backend import DTParams
from datatables_backend import DTResponse
from datatables_backend import FullTextSearch
from datatables_backend import SchemaError
from datatables_backend import VectorSearch
from datatables_backend._sqlalchemy import mssql_vec
from datatables_backend.sqlalchemy import ChildVectors
from datatables_backend.sqlalchemy import SQLTable

from .conftest import SQL_URLS
from .conftest import async_engine
from .conftest import nearest
from .conftest import request
from .conftest import words_search
from .graph_recipe import FRIEND_NAMES
from .graph_recipe import KNOWN_NAMES
from .graph_recipe import KNOWN_PANES
from .graph_recipe import KNOWS
from .graph_recipe import PAIR_CASES
from .graph_recipe import PAIR_PANES
from .graph_recipe import PANES
from .graph_recipe import PEOPLE
from .graph_recipe import PERSON_NAMES
from .graph_recipe import by
from .graph_recipe import ddl
from .graph_recipe import declared
from .graph_recipe import panes
from .graph_recipe import rows
from .reference_evaluator import Distance
from .reference_evaluator import pgvector_distance
from .test_sql import CASCADE
from .test_sql import ids
from .test_sql import listed
from .test_sql_vector import FUSED
from .test_sql_vector import FUSION_ROWS
from .test_sql_vector import ORIGIN
from .test_sql_vector import PANE_ROWS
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
from .test_sql_vector_sqlite import label_of
from .test_sql_vector_sqlite import logged_by_library
from .test_sql_vector_sqlite import nearest_noted
from .test_sql_vector_sqlite import nearest_of
from .test_sql_vector_sqlite import nearest_parents

#: Whether the leg's database is SQL Server (CI's `sqlserver` job, both releases)
SQLSERVER_LEG = bool(SQL_URLS[0]) and make_url(SQL_URLS[0]).get_backend_name() == 'mssql'
#: The reason a test of search by meaning on SQL Server does not run elsewhere, said in its skip
NO_SQLSERVER = (
    'this test needs SQL Server (PRD-D25): DTB_SQL_URL names no SQL Server database, so this leg has none to test '
    '(PostgreSQL with pgvector has tests/test_sql_vector.py, SQLite with sqlite-vec tests/test_sql_vector_sqlite.py, '
    'DuckDB tests/test_sql_vector_duckdb.py, Oracle tests/test_sql_vector_oracle.py)'
)
#: The reason a test that stores vectors does not run on a SQL Server without the vector type, said in its skip
NO_VECTOR_TYPE = (
    'this test needs SQL Server 2025 or later, whose VECTOR type stores the vectors: this server has none (SQL Server '
    "2022, CI's 2022 leg), which runs the refusal of a server without vectors "
    '(test_a_server_without_the_vector_type_refuses_a_query_vector_and_the_check_naming_sql_server_2025) instead'
)
#: The reason the refusal of a server without vectors does not run on one with them, said in its skip
HAS_VECTOR_TYPE = (
    "this test needs a SQL Server without the VECTOR type (SQL Server 2022, CI's 2022 leg): this server has it, and "
    'the other tests of this module run here instead'
)
#: The tables the tests own, each dropped before each test
OWNED = ('dtb_test_vec_items', 'dtb_test_vec_keys', 'dtb_test_vec_chunks', 'dtb_test_vec_passages')

#: The edge and the node table of docs/usage.md's graph recipe (#735), dropped where a test creates them
GRAPH_OWNED = ('dtb_test_graph_knows', 'dtb_test_graph_person')

#: The synonym the tests own, and the other database, which they create when it is missing
ALIAS = 'dtb_test_vec_alias'
OTHER = 'dtb_test_vec_other'

#: Every distance the declaration names, each answered on SQL Server (inner_product as pgvector's `<#>`, negated)
DISTANCES: list[Distance] = ['cosine', 'l2', 'inner_product']
#: Under each distance, a stored vector with no usable distance beside NULL, or NULL alone: a zero vector under cosine
#: (SQL Server answers 1.0, a number, where pgvector answers NaN); under l2 and the inner product every vector SQL
#: Server stores has a distance
UNDISTANCED_CASES = [
    pytest.param('cosine', [0, 0, 0], id='a zero vector under cosine'),
    pytest.param('l2', None, id='NULL alone under l2'),
    pytest.param('inner_product', None, id='NULL alone under inner_product'),
]

CREATE = (
    'CREATE TABLE dtb_test_vec_items (id INT PRIMARY KEY, label VARCHAR(40), team VARCHAR(10), active BIT, '
    'embedding {kind})'
)
#: Each INSERT binds a vector as SQL Server converts it: its JSON text, through `NVARCHAR(MAX)`, since pyodbc sends a
#: text over 2,000 characters as `ntext`, which converts to no `VECTOR` (MEASURED on SQL Server 2025 CU11)
INSERT = (
    'INSERT INTO dtb_test_vec_items (id, label, team, active, embedding) VALUES (?, ?, ?, ?, '
    'CAST(CAST(? AS NVARCHAR(MAX)) AS {kind}))'
)
CREATE_UNVECTORED = (
    'CREATE TABLE dtb_test_vec_items (id INT PRIMARY KEY, label VARCHAR(40), team VARCHAR(10), active BIT)'
)
INSERT_PARENTS = 'INSERT INTO dtb_test_vec_items (id, label, team, active) VALUES (?, ?, ?, ?)'


def items(vector_type: TypeEngine[Any] | None = None) -> Table:
    """`dtb_test_vec_items` as the tests declare it: a key, a label, a team, a flag (`BIT`, 1 or 0) and the vector
    column `embedding`, declared ``vector_type`` (`LargeBinary` by default; SQL Server's type is never read)."""
    return Table(
        'dtb_test_vec_items',
        MetaData(),
        SQLColumn('id', Integer, primary_key=True, autoincrement=False),
        SQLColumn('label', String(40)),
        SQLColumn('team', String(10)),
        SQLColumn('active', Integer),
        SQLColumn('embedding', LargeBinary() if vector_type is None else vector_type),
    )


vectors = items()
COLUMNS = [Column('id'), Column('label'), Column('team')]
NAMES = ('id', 'label', 'team')

type Stored = tuple[int, str, str, bool | None, object]


def bound(value: object) -> object:
    """A value as the tests store it through pyodbc: a list as its JSON text, a bool as 1 or 0, any other as it is."""
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, list):
        return json.dumps([float(each) for each in cast('list[float]', value)])
    return value


@dataclass
class Mss:
    """The leg's sync and async engines on its SQL Server database, whether the server has the vector type, and every
    statement either sends with its parameters (`sent`)."""

    engine: Engine
    async_engine: AsyncEngine
    vector_type: bool = False
    sent: list[tuple[str, Any]] = field(default_factory=list)

    def statements(self) -> list[str]:
        """The text of every statement sent."""
        return [statement for statement, _ in self.sent]

    def run(self, statement: str, rows: Sequence[Sequence[object]] | None = None) -> None:
        """``statement`` once, or for each of ``rows`` (`bound`), committed, through pyodbc's own cursor; nothing of it
        is recorded. SQL Server's own error is raised as it is."""
        connection = self.engine.raw_connection()
        try:
            cursor = connection.cursor()
            if rows is None:
                cursor.execute(statement)
            elif rows:
                cursor.executemany(statement, [[bound(each) for each in row] for row in rows])
            connection.commit()
        finally:
            connection.close()

    def configure(self, statement: str) -> None:
        """``statement`` outside a transaction (autocommit), as SQL Server runs `ALTER DATABASE SCOPED CONFIGURATION`
        only there (error 226), on a connection discarded after."""
        connection = self.engine.raw_connection()
        try:
            cast('Any', connection.driver_connection).autocommit = True
            connection.cursor().execute(statement)
        finally:
            connection.invalidate()

    def found(self, query: str, *binds: object) -> list[Any]:
        """The first column of ``query``'s rows, run in raw SQL with ``binds`` (`bound`)."""
        with self.engine.connect() as connection:
            result = connection.exec_driver_sql(query, tuple(bound(each) for each in binds))
            return [each[0] for each in result]


@pytest.fixture
async def server() -> AsyncIterator[Mss]:
    """`Mss` on the leg's SQL Server database, of either release, the tables the tests own dropped first; on any other
    leg the test skips, saying so (`NO_SQLSERVER`). A server of release 17 (2025) or later without the vector type
    fails: the 2025 leg would otherwise skip every test."""
    if not SQLSERVER_LEG:
        pytest.skip(NO_SQLSERVER)
    mss = Mss(create_engine(SQL_URLS[0]), async_engine(SQL_URLS[1]))
    mss.run(f'DROP SYNONYM IF EXISTS {ALIAS}')
    for name in OWNED:
        mss.run(f'DROP TABLE IF EXISTS {name}')
    mss.vector_type = mss.found("SELECT COUNT(*) FROM sys.types WHERE name = 'vector' AND is_user_defined = 0") == [1]
    major = int(mss.found("SELECT CAST(SERVERPROPERTY('ProductMajorVersion') AS INT)")[0])
    precondition(mss.vector_type or major < 17, f'SQL Server of release {major} has no vector type')

    def record(_conn: object, _cursor: object, statement: str, parameters: Any, _context: object, _many: bool) -> None:
        mss.sent.append((statement, parameters))

    for each in (mss.engine, mss.async_engine.sync_engine):
        event.listen(each, 'before_cursor_execute', record)
    try:
        yield mss
    finally:
        mss.engine.dispose()
        await mss.async_engine.dispose()


@pytest.fixture
def mss(server: Mss) -> Mss:
    """`server` where it has the vector type (SQL Server 2025); on SQL Server 2022 the test skips, saying so."""
    if not server.vector_type:
        pytest.skip(NO_VECTOR_TYPE)
    return server


@pytest.fixture
def without_vectors(server: Mss) -> Mss:
    """`server` where it has no vector type (SQL Server 2022); on SQL Server 2025 the test skips, saying so."""
    if server.vector_type:
        pytest.skip(HAS_VECTOR_TYPE)
    return server


def row(key: int, team: str, vector: object, *, active: bool = True, label: str | None = None) -> Stored:
    """A row of `dtb_test_vec_items`, its vector a list (stored as its JSON text) or None."""
    return key, label or f'item {key}', team, active, vector


def stored(mss: Mss, rows: Sequence[Stored], kind: str = 'VECTOR(3)') -> None:
    """``rows`` in a new `dtb_test_vec_items` whose vector column is of the type ``kind``."""
    mss.run(CREATE.format(kind=kind))
    mss.run(INSERT.format(kind=kind), rows)


def searching(**options: Any) -> SQLTable:
    """`vectors` declaring its vector column `embedding` of 3 dimensions with ``options`` (PRD-D25)."""
    return SQLTable(vectors, COLUMNS, vector_search=VectorSearch('embedding', 3, **options))


async def answered(table: SQLTable, mss: Mss, params: DTParams, **keywords: Any) -> list[DTResponse]:
    """The answers of `fetch_sync` and `fetch` to ``params`` with ``keywords``, each on a session of its own."""
    with Session(mss.engine) as session:
        synced = table.fetch_sync(params, session, **keywords)
    async with AsyncSession(mss.async_engine) as async_session:
        fetched = await table.fetch(params, async_session, **keywords)
    return [synced, fetched]


async def refused(table: SQLTable, mss: Mss, params: DTParams, **keywords: Any) -> list[Exception | None]:
    """What `fetch_sync` and `fetch` raise for ``params`` with ``keywords`` (None for an answer)."""
    with Session(mss.engine) as session:
        synced = raised(lambda: table.fetch_sync(params, session, **keywords))
    async with AsyncSession(mss.async_engine) as async_session:
        fetched = await raised_async(lambda: table.fetch(params, async_session, **keywords))
    return [synced, fetched]


async def checked(table: SQLTable, mss: Mss) -> list[object]:
    """What `check_vector_search_sync` and `check_vector_search` return, or what they raise."""
    with Session(mss.engine) as session:
        try:
            synced: object = table.check_vector_search_sync(session)
        except Exception as error:  # the outcome, asserted by the caller
            synced = error
    async with AsyncSession(mss.async_engine) as async_session:
        try:
            fetched: object = await table.check_vector_search(async_session)
        except Exception as error:  # the outcome, asserted by the caller
            fetched = error
    return [synced, fetched]


async def statements_of_one_request(
    table: SQLTable, mss: Mss, params: DTParams, **keywords: Any
) -> list[tuple[DTResponse, list[tuple[str, Any]]]]:
    """Each answer of `fetch_sync` and `fetch` to ``params``, with the statements that request alone sent: a first
    connection learns the dialect, which is no statement of the request."""
    outcomes: list[tuple[DTResponse, list[tuple[str, Any]]]] = []
    with Session(mss.engine) as session:
        _ = session.connection()
        mss.sent.clear()
        outcomes.append((table.fetch_sync(params, session, **keywords), list(mss.sent)))
    async with AsyncSession(mss.async_engine) as async_session:
        _ = await async_session.connection()
        mss.sent.clear()
        outcomes.append((await table.fetch(params, async_session, **keywords), list(mss.sent)))
    return outcomes


def named_in(message: str, *names: str) -> list[str]:
    """Those of ``names`` that ``message`` does not hold as a word of its own, in any case."""
    return [name for name in names if not re.search(rf'(?<![\w.]){re.escape(name)}(?![\w])', message, re.IGNORECASE)]


def charindex(text: Any, column: Any) -> tuple[Any, Any]:
    """A full-text query SQL Server runs without a full-text index, as `instr` on SQLite and `INSTR` on Oracle: a row
    matches where ``column`` holds the text (`CHARINDEX`), nearer its start scoring higher."""
    position = func.charindex(text, column)
    return position > 0, -position


def label_at(text: Any, table: Table = vectors) -> tuple[Any, Any]:
    """`charindex` over ``table``'s label, so `FUSED`'s and `ALONE`'s reckonings hold on SQL Server too."""
    return charindex(text, table.c.label)


def in_body(text: Any, table: Table) -> tuple[Any, Any]:
    """`charindex` over a child table's `body`."""
    return charindex(text, table.c.body)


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
    mss: Mss, distance: Distance
):
    """PRD-D25, PRD-F49, PRD-O10, PRD-F31 on SQL Server 2025 (#647): `fetch_sync` and `fetch` with a query vector
    answer the `top_k` (4) rows nearest to it of those the base filter, the scope and the request's filter leave, by
    the declared distance (cosine, l2 as `euclidean`, and inner_product as pgvector's negated inner product, `dot`),
    nearest first and a tie by the key (3 and 6); `recordsTotal` is the rows under the base filter and the scope (10),
    `recordsFiltered` the rows kept (4); `start` and `length` walk the draw, and a client's order sorts the draw's rows
    (by label) and then cuts its window. Each filter leaves out a row at the query itself, which would rank first or
    second. Catches SQL Server's refusal kept (today's `SchemaError` naming the other databases), a distance refused or
    computed as another (dot's sign), any filter dropped from the draw or applied after it, a tie broken otherwise, the
    page cut from the whole table, and a client's order that sorts every row the filters leave."""
    table = SQLTable(
        vectors,
        COLUMNS,
        base_filter=vectors.c.active == 1,
        vector_search=VectorSearch('embedding', 3, distance=distance, top_k=4),
    )
    stored(mss, NEAR_ROWS)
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
        for response in await answered(table, mss, params, scope=vectors.c.id != 11, **nearest(QUERY)):
            assert (ids(response), response.recordsTotal, response.recordsFiltered) == (expected, 10, 4), case


#: The usable rows of the test below, by key: under cosine, 7, 8 and 9 nearer than a zero vector's 1.0 and 10 farther
#: (2.0, the opposite direction), so a zero vector kept in the draw takes 10's place
USABLE = {7: [1, 0, 0], 8: [4, 2, 0], 9: [0, 1, 0], 10: [-4, -1, 0]}


@pytest.mark.parametrize(('distance', 'undistanced'), UNDISTANCED_CASES)
async def test_a_row_without_a_vector_or_a_usable_distance_takes_no_part_and_the_top_k_fills_from_the_usable_rows(
    mss: Mss, distance: Distance, undistanced: list[float] | None
):
    """PRD-F49 on SQL Server 2025 (#647): a row whose vector is NULL, and one that holds a zero vector under cosine
    (whose distance SQL Server gives as 1.0, a number, where it has no direction to compare), take no part: of ten rows,
    four usable (`USABLE`, one of them farther than 1.0), `top_k` 3 answers the 3 nearest usable rows, a full page
    though the six others hold the lowest keys, `top_k` 4 and 6 the 4 usable ones, nearest first, `recordsFiltered` the
    rows answered, through `fetch_sync` and `fetch`. Catches a zero vector ranked by SQL Server's 1.0 (it fills the
    places of the rows farther than 1.0, and the places `top_k` leaves beyond the usable rows), a NULL vector left in
    the draw (an ascending `ORDER BY` sorts NULL first on SQL Server, so it takes the draw's places), and rows without a
    distance dropped after a draw that took their places (a short page)."""
    rows = [
        row(1, 'crimson', None),
        row(2, 'crimson', undistanced),
        row(3, 'crimson', None),
        row(4, 'crimson', undistanced),
        row(5, 'crimson', undistanced),
        row(6, 'crimson', undistanced),
        *(row(key, 'crimson', vector) for key, vector in USABLE.items()),
    ]
    stored(mss, rows)
    for top_k in (3, 4, 6):
        expected = nearest_of(USABLE, distance, top_k)
        table = searching(distance=distance, top_k=top_k)
        for response in await answered(table, mss, request(*NAMES), **nearest(QUERY)):
            assert (ids(response), response.recordsFiltered) == (expected, len(expected)), top_k


@pytest.mark.parametrize(('top_k', 'max_exact_rows'), [(1, 1), (3, 3), (3, 50_000)])
async def test_max_exact_rows_changes_nothing_on_sql_server_and_no_count_runs_beside_the_total(
    mss: Mss, top_k: int, max_exact_rows: int
):
    """PRD-C21 on SQL Server 2025 (#647): every answer is exact, so `max_exact_rows` at `top_k` (1 and 3, below the 11
    rows with a vector) and far above it answers the exact `top_k` nearest rows, and the request counts once, the total,
    so no count of the rows with a vector runs before the draw, through `fetch_sync` and `fetch`. Catches the bound
    honoured as on PostgreSQL (the count, then a draw an index would serve: a short or refused answer), and a count that
    decides nothing sent on every request."""
    stored(mss, NEAR_ROWS)
    table = searching(top_k=top_k, max_exact_rows=max_exact_rows)
    params = request(*NAMES, column_search=CRIMSON)
    for response, sent in await statements_of_one_request(table, mss, params, **nearest(QUERY)):
        assert ids(response) == nearest_of(CRIMSON_ROWS, 'cosine', top_k)
        assert len([each for each, _ in sent if COUNT.search(each)]) == 1, [each for each, _ in sent]


# -- refused before any statement, on either release (PRD-D25) --------------------------------------------------------


@pytest.mark.parametrize(
    ('options', 'named'),
    [
        pytest.param({'extension_schema': 'extensions'}, ('extension_schema',), id='extension_schema'),
        pytest.param({'vector_type': 'halfvec'}, ('vector_type', 'halfvec'), id="vector_type='halfvec'"),
        pytest.param({'dimensions': 1999}, ('1,998',), id='1,999 dimensions, one more than SQL Server stores'),
    ],
)
async def test_what_sql_server_cannot_store_or_compute_raises_before_any_statement_naming_it_and_sql_server(
    server: Mss, options: dict[str, Any], named: tuple[str, ...]
):
    """PRD-D25 on SQL Server (#647), on 2025 and on 2022: `extension_schema` and `vector_type='halfvec'`, pgvector's
    features, and more dimensions than a `VECTOR` holds (1,999: SQL Server stores at most 1,998 float32 elements, so a
    3,072-dimension embedding does not fit), raise `SchemaError` before any statement, naming the option (or the limit,
    1,998) and SQL Server, from `fetch_sync` and `fetch` with a query vector and from `check_vector_search_sync` and
    `check_vector_search`, and the same table answers a request without a query vector. Catches an option ignored (a
    halfvec distance answered in float32), a refusal left to the database (error 2717 at the first request, or a cast to
    `VECTOR(1999)` that fails), a refusal that names neither the option nor SQL Server (today's names the other
    databases), and the declaration refused for a request that needs no vector."""
    server.run(CREATE_UNVECTORED)
    server.run(INSERT_PARENTS, [(key, f'item {key}', 'crimson', True) for key in range(1, 4)])
    declared = dict(options)
    dimensions = declared.pop('dimensions', 3)
    table = SQLTable(vectors, COLUMNS, vector_search=VectorSearch('embedding', dimensions, **declared))
    vector = [1.0] * dimensions
    outcomes = [*await refused(table, server, request(*NAMES), **nearest(vector)), *await checked(table, server)]
    for outcome in outcomes:
        assert isinstance(outcome, SchemaError), repr(outcome)
        assert [name for name in (*named, 'SQL Server') if name not in str(outcome)] == [], str(outcome)
    assert server.statements() == []
    for response in await answered(table, server, request(*NAMES)):
        assert ids(response) == [1, 2, 3]


async def test_a_server_without_the_vector_type_refuses_a_query_vector_and_the_check_naming_sql_server_2025(
    without_vectors: Mss,
):
    """PRD-D25 on SQL Server 2022 (#647), which has no `VECTOR` type and no `VECTOR_DISTANCE`: a query vector raises
    `SchemaError` from `fetch_sync` and `fetch`, before any statement reads the table, and `check_vector_search_sync`
    and `check_vector_search` raise `SchemaError`, each message naming SQL Server 2025, the release that runs a search
    by meaning; the same table answers a request without a query vector. The library knows the server by what it can
    do, not by its release number alone (Azure SQL Database reports release 12 and has vectors), which this leg cannot
    show. Catches the draw sent to a server that cannot run it (error 195, `VECTOR_DISTANCE` is not a recognized
    function), the check's catalogue query failing as the database's own error (error 207, no `vector_dimensions` in
    `sys.columns`), a message that does not say which release to use (today's names the other databases), and the
    table refused for a request that needs no vector."""
    without_vectors.run(CREATE_UNVECTORED)
    without_vectors.run(INSERT_PARENTS, [(key, f'item {key}', 'crimson', True) for key in range(1, 4)])
    table = searching()
    outcomes = await refused(table, without_vectors, request(*NAMES), **nearest(QUERY))
    reading = [each for each in without_vectors.statements() if 'dtb_test_vec_items' in each]
    outcomes += await checked(table, without_vectors)
    for outcome in outcomes:
        assert isinstance(outcome, SchemaError), repr(outcome)
        assert 'SQL Server 2025' in str(outcome), str(outcome)
    assert reading == []
    for response in await answered(table, without_vectors, request(*NAMES)):
        assert ids(response) == [1, 2, 3]


@pytest.mark.parametrize('edition', [5, 8, 12, 99])
async def test_a_service_that_is_no_sql_server_of_an_older_release_is_asked_and_answers_for_itself(
    without_vectors: Mss, monkeypatch: pytest.MonkeyPatch, edition: int
):
    """PRD-D25 (#647): only a SQL Server (`EngineEdition` 1 to 4) below release 17 is refused before the draw. Azure
    SQL Database (5), Azure SQL Managed Instance (8), SQL database in Fabric (12) and an edition not known yet (99),
    which report release 12, are sent the draw. No such service runs in CI, so SQL Server 2022 answers in its place,
    told to report the edition: it answers its own error, and the statement it failed on is the draw, the one that
    calls `VECTOR_DISTANCE`. The check, which reads the catalogue, raises `SchemaError` there, as the server has no
    vectors. Catches a service with vectors refused by its release, a request that fails on another statement before
    the draw is sent, and the check raising the database's error 207."""
    monkeypatch.setattr(mssql_vec, '_SERVER', select(literal_column(str(edition)), literal_column('12')))
    without_vectors.run(CREATE_UNVECTORED)
    outcomes = await refused(searching(), without_vectors, request(*NAMES), **nearest(QUERY))
    for outcome in outcomes:
        assert isinstance(outcome, DBAPIError), repr(outcome)
        assert 'VECTOR_DISTANCE' in str(outcome.statement), str(outcome)
    for outcome in await checked(searching(), without_vectors):
        assert isinstance(outcome, SchemaError), repr(outcome)
        assert 'SQL Server 2025' in str(outcome), str(outcome)


def answering(release: tuple[int, ...], edition: int, major: int | None) -> tuple[Engine, list[str]]:
    """SQLite in memory as a server of ``release``, as its connection tells it, whose `SERVERPROPERTY` answers
    ``edition`` and ``major`` (`stand_in`), with an empty `dtb_test_vec_items`; and every statement sent to it."""
    engine = stand_in('mssql', release)
    properties = {'EngineEdition': edition, 'ProductMajorVersion': major}
    event.listen(engine, 'connect', lambda raw, _: raw.create_function('serverproperty', 1, properties.get))
    vectors.create(engine)
    sent: list[str] = []
    event.listen(engine, 'before_cursor_execute', lambda *args: sent.append(args[2]))
    return engine, sent


@pytest.mark.parametrize(
    ('release', 'edition', 'major', 'drawn'),
    [
        *(pytest.param((16, 0), edition, 16, False, id=f'2022, edition {edition}') for edition in (1, 2, 3, 4)),
        *(pytest.param((12, 0), edition, 12, True, id=f'a service, edition {edition}') for edition in (5, 8, 12)),
        pytest.param((), 3, 16, False, id='2022, its release told by its property alone'),
        pytest.param((), 3, None, False, id='a release told by neither'),
        pytest.param((), 3, 17, True, id='2025, its release told by its property alone'),
        pytest.param((), 3, 18, True, id='a later release, told by its property alone'),
    ],
)
def test_only_a_sql_server_before_2025_is_refused_and_a_server_is_asked_what_it_is_once(
    release: tuple[int, ...], edition: int, major: int | None, drawn: bool
):
    """PRD-D25 on SQL Server (#647): below release 17, or where the connection tells none, the server is asked its
    edition and release once for each engine: a SQL Server of each edition (1 to 4) before 17 raises `SchemaError` naming
    SQL Server 2025, before a statement calls `VECTOR_DISTANCE`, and any other server is sent the draw, which the
    stand-in (`answering`) fails on. The session finds its engine by the table (`binds`). Catches an edition of SQL
    Server taken for a service, a service refused, a release read wrong, a server asked again for every request, and the
    question sent without the table's engine."""
    engine, sent = answering(release, edition, major)
    with Session(binds={vectors: engine}) as session:
        outcomes = [
            raised(lambda: searching().fetch_sync(request(*NAMES), session, **nearest(QUERY))) for _ in range(2)
        ]
    for outcome in outcomes:
        assert isinstance(outcome, DBAPIError if drawn else SchemaError), repr(outcome)
        assert ('VECTOR_DISTANCE' if drawn else 'SQL Server 2025') in str(outcome), str(outcome)
    assert [each for each in sent if 'VECTOR_DISTANCE' in each] == ([sent[-1]] * 2 if drawn else [])
    assert len([each for each in sent if 'serverproperty' in each]) == 1, sent


@pytest.mark.parametrize('release', [17, 18])
def test_a_release_of_17_or_later_is_sent_the_draw_and_asked_nothing(release: int):
    """PRD-D25 on SQL Server (#647): the connection tells a release of 17 (2025) or later, which has vectors, so the
    draw is sent with no question about the server (`answering`). A `distance` read from a setting, equal to the
    library's own text and not the same object, is cosine all the same: the draw leaves out vectors without a
    direction by their length. Catches a later release asked for its edition, and a zero vector drawn, whose distance
    SQL Server gives as a number."""
    engine, sent = answering((release, 0), 3, release)
    table = searching(distance=json.loads('"cosine"'))
    with Session(engine) as session:
        outcome = raised(lambda: table.fetch_sync(request(*NAMES), session, **nearest(QUERY)))
    assert isinstance(outcome, DBAPIError), repr(outcome)
    assert 'VECTOR_NORM' in str(outcome.statement), str(outcome)
    assert [each for each in sent if 'serverproperty' in each] == []


# -- the declaration check (PRD-D25) ----------------------------------------------------------------------------------


async def test_the_check_returns_true_for_a_vector_column_of_the_declared_dimensions(mss: Mss):
    """PRD-D25 on SQL Server 2025 (#647): `check_vector_search_sync` and `check_vector_search` return True for a table
    whose vector column is `VECTOR(3)` (float32) holding a vector, NULL and a zero vector (no direction under cosine,
    but no data mistake), though the table declares the column `LargeBinary` and SQLAlchemy reflects it as
    `VARBINARY(20)`. A `VECTOR(3)` column cannot hold NaN, infinity or another length, which SQL Server refuses when
    they are stored (asserted first), so the check need not count them. Catches SQL Server's refusal kept (today's
    `SchemaError`), a check that reads the declared or the reflected type (`VARBINARY`), and NULL or a zero vector
    counted as malformed."""
    import pyodbc  # pyright: ignore[reportMissingImports]  # the containers group

    stored(mss, [])
    for value in ('[NaN,1,0]', '[1e39,1,0]', '[1,0]', '[1,0,0,0]'):
        outcome = raised(lambda value=value: mss.run(INSERT.format(kind='VECTOR(3)'), [(9, 'x', 'blue', 1, value)]))
        precondition(isinstance(outcome, pyodbc.Error), f'SQL Server stored {value}: {outcome!r}')
    mss.run(
        INSERT.format(kind='VECTOR(3)'), [row(1, 'blue', [1, 0, 0]), row(2, 'blue', None), row(3, 'red', [0, 0, 0])]
    )
    assert await checked(searching(), mss) == [True, True]


#: Keys no message or log line may name: those of the rows the check's tables hold
UNNAMED_KEYS = (4201, 4202)


@pytest.mark.parametrize(
    ('kind', 'named'),
    [
        pytest.param(None, ('embedding',), id='no vector column'),
        pytest.param('NVARCHAR(MAX)', ('embedding', 'nvarchar'), id='an NVARCHAR(MAX) column of JSON arrays'),
        pytest.param('VARBINARY(20)', ('embedding', 'varbinary'), id='a VARBINARY(20) column, as SQLAlchemy reflects'),
        pytest.param('VECTOR(4)', ('embedding', '4'), id='VECTOR(4)'),
        pytest.param('VECTOR(3, float16)', ('embedding', 'float16'), id='VECTOR(3, float16), a preview'),
    ],
)
async def test_the_check_reports_a_missing_vector_column_and_one_that_holds_no_float32_vectors_of_its_length(
    mss: Mss, kind: str | None, named: tuple[str, ...]
):
    """PRD-D25 on SQL Server 2025 (#647): `check_vector_search_sync` and `check_vector_search` raise `SchemaError`
    naming the vector column where the table lacks it, and naming the column and what is wrong where it is no `VECTOR`
    (`NVARCHAR(MAX)` holding the JSON text of vectors, `VARBINARY`), a `VECTOR` of other dimensions (4), or of float16
    (a preview feature, whose distance to a float32 query vector SQL Server refuses: error 42243); each would fail every
    request with a query vector. Neither message names a key of the table's rows. Catches a check that reads the
    declared SQLAlchemy type (`LargeBinary`) or the reflected one instead of SQL Server's catalogue, one that takes any
    `VECTOR`, one that names a row, and a message that does not say which column and what it holds."""
    create = CREATE_UNVECTORED if kind is None else CREATE.format(kind=kind)
    preview = kind is not None and 'float16' in kind
    try:
        if preview:
            mss.configure('ALTER DATABASE SCOPED CONFIGURATION SET PREVIEW_FEATURES = ON')
        mss.run(create)
        mss.run(INSERT_PARENTS, [(key, f'item {key}', 'crimson', True) for key in UNNAMED_KEYS])
        outcomes = await checked(searching(), mss)
    finally:
        if preview:
            mss.run('DROP TABLE IF EXISTS dtb_test_vec_items')
            mss.configure('ALTER DATABASE SCOPED CONFIGURATION SET PREVIEW_FEATURES = OFF')
    for outcome in outcomes:
        assert isinstance(outcome, SchemaError), repr(outcome)
        message = str(outcome)
        assert named_in(message, *named) == [], message
        assert [key for key in UNNAMED_KEYS if str(key) in message] == [], message


#: The `OBJECT_ID` of the tests' table as a statement names it, with others that sort before and after it
OBJECT_IDS = {'dtb_test_vec_items': 50, 'dtb_test_vec_keys': 10, 'dtb_test_vec_chunks': 90, ALIAS: 40}
#: A vector column of a catalogue: its database, its table's `OBJECT_ID`, its type, its dimensions and its base type
type VectorColumn = tuple[str, int, str, int | None, str | None]
ELSEWHERE: list[VectorColumn] = [('dtb', 10, 'vector', 5, 'float32'), ('dtb', 90, 'vector', 5, 'float32')]


def part_of(name: str, place: int) -> str | None:
    """`PARSENAME`: the part of ``name`` at ``place`` from its end, without its brackets; None for none."""
    parts = [each.strip('[]') for each in name.split('.')][::-1]
    return parts[place - 1] if place <= len(parts) else None


def catalogued(
    columns: Sequence[VectorColumn],
    synonyms: Sequence[tuple[int, str]] = (),
    *,
    release: int = 17,
    object_ids: Mapping[str, int] = OBJECT_IDS,
) -> Engine:
    """SQLite in memory as a server's catalogue of ``release`` (`stand_in`): `sys.columns` of each database holds
    ``columns``, all named `embedding`, and `sys.synonyms` each ``synonyms``' `OBJECT_ID` and what it names; the
    connection's database is `dtb`. Below release 17 it is a service (edition 5) whose `sys.columns` tells no
    dimensions."""
    engine = stand_in('mssql', (release, 0))
    functions: dict[str, tuple[int, Callable[..., object]]] = {
        'serverproperty': (1, {'EngineEdition': 5, 'ProductMajorVersion': release}.get),
        'object_id': (1, object_ids.get),
        'db_name': (0, lambda: 'dtb'),
        'parsename': (2, part_of),
        'type_name': (1, str),
    }

    def connected(connection: Any, _record: object) -> None:
        for name, (taken, function) in functions.items():
            connection.create_function(name, taken, function)
        connection.execute("ATTACH ':memory:' AS sys")
        connection.execute('CREATE TABLE sys.synonyms (object_id, base_object_name)')
        connection.executemany('INSERT INTO sys.synonyms VALUES (?, ?)', synonyms)
        told = 'vector_dimensions' if release >= 17 else 'dimensions_not_told'
        for database in sorted({each[0] for each in columns}):
            held = f'"[{database}].sys"'
            connection.execute(f"ATTACH ':memory:' AS {held}")
            connection.execute(
                f'CREATE TABLE {held}.columns (object_id, user_type_id, {told}, vector_base_type_desc, name)'
            )
            rows = [each[1:] for each in columns if each[0] == database]
            connection.executemany(f"INSERT INTO {held}.columns VALUES (?, ?, ?, ?, 'embedding')", rows)  # noqa: S608  # this catalogue

    event.listen(engine, 'connect', connected)
    return engine


def checked_by_table(table: SQLTable, source: Table, engine: Engine) -> object:
    """What `check_vector_search_sync` returns or raises on a session that finds ``engine`` by ``source`` (`binds`)."""
    with Session(binds={source: engine}) as session:
        try:
            return table.check_vector_search_sync(session)
        except Exception as error:  # the outcome, asserted by the caller
            return error


@pytest.mark.parametrize(
    ('name', 'schema', 'columns', 'synonyms'),
    [
        pytest.param(
            'dtb_test_vec_items',
            None,
            [('dtb', 50, 'vector', 3, 'float32')],
            [(10, 'dtb_test_vec_keys'), (90, 'dtb_test_vec_chunks')],
            id='a table among other tables and their synonyms',
        ),
        pytest.param(
            ALIAS,
            None,
            [('dtb', 50, 'vector', 3, 'float32')],
            [(10, 'dtb_test_vec_keys'), (40, 'dtb_test_vec_items'), (90, 'dtb_test_vec_chunks')],
            id='a synonym among others',
        ),
        *(
            pytest.param(
                'dtb_test_vec_items',
                f'{database}.dbo',
                [(database, 40, 'vector', 3, 'float32')],
                [(40, 'dtb_test_vec_keys')],
                id=f"a table of the database {database} with a synonym's OBJECT_ID here",
            )
            for database in ('aaa', 'other')
        ),
    ],
)
def test_the_check_reads_the_column_of_the_one_table_a_request_reads(
    name: str, schema: str | None, columns: list[VectorColumn], synonyms: list[tuple[int, str]]
):
    """PRD-D25 on SQL Server (#647): beside other tables with a vector column `embedding` of another length and other
    synonyms, whose `OBJECT_ID`s are lower and higher, the check returns True for the table's own column, for the one a
    synonym names, and for a table of another database, where the `OBJECT_ID` is one a synonym of this database has. A
    server hands out those numbers itself, so the catalogue is a stand-in (`catalogued`). Catches a catalogue condition
    that takes the rows of another object, and a statement sent without the table's engine."""
    ids_there = {**OBJECT_IDS, 'aaa.dbo.dtb_test_vec_items': 40, 'other.dbo.dtb_test_vec_items': 40}
    source = vectors.to_metadata(MetaData(), name=name, schema=cast('Any', schema and quoted_name(schema, quote=False)))
    table = SQLTable(source, COLUMNS, vector_search=VectorSearch('embedding', 3))
    engine = catalogued([*ELSEWHERE, *columns], synonyms, object_ids=ids_there)
    assert checked_by_table(table, source, engine) is True


def test_the_check_takes_a_column_of_as_many_dimensions_as_a_model_gives():
    """PRD-D25 on SQL Server (#647): a `VECTOR(1536)` column declared so is no finding. Catches the dimensions compared
    as objects, which agrees for small numbers alone."""
    table = SQLTable(vectors, COLUMNS, vector_search=VectorSearch('embedding', 1536))
    engine = catalogued([('dtb', 50, 'vector', int('1536'), 'float32')])
    assert checked_by_table(table, vectors, engine) is True


@pytest.mark.parametrize('kind', ['nvarchar', 'xml'])
def test_the_check_names_the_type_of_a_column_that_is_no_vector(kind: str):
    """PRD-D25 on SQL Server (#647): a column of a type whose name sorts before or after `vector` raises `SchemaError`
    that names it. Catches one of them told as a VECTOR of no length."""
    outcome = checked_by_table(searching(), vectors, catalogued([('dtb', 50, kind, None, None)]))
    assert isinstance(outcome, SchemaError), repr(outcome)
    assert named_in(str(outcome), kind) == [], str(outcome)


def test_the_check_says_of_a_linked_servers_table_on_the_librarys_logger_that_it_is_not_checked(
    caplog: pytest.LogCaptureFixture,
):
    """PRD-D25 on SQL Server (#647): a synonym of a table on a linked server gives False and one WARNING of the logger
    `datatables_backend`, which an app's logging configuration names. Catches the WARNING sent to another logger."""
    source = vectors.to_metadata(MetaData(), name=ALIAS)
    table = SQLTable(source, COLUMNS, vector_search=VectorSearch('embedding', 3))
    engine = catalogued(ELSEWHERE, [(40, '[far].[dtb].[dbo].[dtb_test_vec_items]')])
    assert checked_by_table(table, source, engine) is False
    warned = [each for each in caplog.records if each.name == 'datatables_backend' and 'linked server' in each.msg]
    assert len(warned) == 1, caplog.records


def test_the_check_tells_a_service_without_vectors_from_a_catalogue_that_fails_otherwise():
    """PRD-D25 on SQL Server (#647): a service of an older release, which is asked and answers for itself, has no
    vectors where its `sys.columns` tells no dimensions: `SchemaError` naming SQL Server 2025. Any other failure of
    the catalogue (here a database without one) is the database's own error. Catches the first passed on as an error
    about a column the app never named, and the second told as a server to upgrade."""
    fitting: VectorColumn = ('dtb', 50, 'vector', 3, 'float32')
    older = checked_by_table(searching(), vectors, catalogued([fitting], release=12))
    assert isinstance(older, SchemaError), repr(older)
    assert 'SQL Server 2025' in str(older), str(older)
    failing = checked_by_table(searching(), vectors, catalogued([('other', *fitting[1:])]))
    assert isinstance(failing, DBAPIError), repr(failing)


def in_other_database(mss: Mss) -> None:
    """Two rows with a vector in a new `dtb_test_vec_items` of the database `OTHER`, created when it is missing."""
    if mss.found(f"SELECT DB_ID('{OTHER}')") == [None]:
        mss.configure(f'CREATE DATABASE {OTHER}')
    mss.run(f'DROP TABLE IF EXISTS {OTHER}.dbo.dtb_test_vec_items')
    mss.run(CREATE.format(kind='VECTOR(3)').replace('dtb_test_vec_items', f'{OTHER}.dbo.dtb_test_vec_items'))
    mss.run(
        INSERT.format(kind='VECTOR(3)').replace('dtb_test_vec_items', f'{OTHER}.dbo.dtb_test_vec_items'),
        [row(1, 'blue', [0, 1, 0]), row(2, 'blue', [1, 0, 0])],
    )


def named_as(name: str, schema: str | None, dimensions: int = 3) -> SQLTable:
    """`searching`'s table under another ``name`` and ``schema``, declaring ``dimensions``."""
    source = Table(
        name, MetaData(), *(SQLColumn(each.name, each.type, primary_key=each.primary_key) for each in vectors.c)
    )
    source.schema = schema
    return SQLTable(source, COLUMNS, vector_search=VectorSearch('embedding', dimensions))


@pytest.mark.parametrize('through', ['its schema', 'a synonym'])
async def test_the_check_reads_a_table_of_another_database_in_that_databases_catalogue(mss: Mss, through: str):
    """PRD-D25 on SQL Server 2025 (#647): a table in another database of the server, named by its schema
    (`schema='dtb_test_vec_other.dbo'`) or through a synonym, whose requests `fetch_sync` and `fetch` answer (asserted
    first), is checked by `check_vector_search_sync` and `check_vector_search` as one of this database: True for a
    fitting column, though this database holds a table of the same name with other dimensions, and `SchemaError` for a
    declaration of other dimensions. Catches this database's `sys.columns` read for it: "no such column", or another
    table's column."""
    in_other_database(mss)
    mss.run(CREATE.format(kind='VECTOR(4)'))
    if through == 'a synonym':
        mss.run(f'CREATE SYNONYM {ALIAS} FOR {OTHER}.dbo.dtb_test_vec_items')
    name, schema = (ALIAS, None) if through == 'a synonym' else ('dtb_test_vec_items', f'{OTHER}.dbo')
    for response in await answered(named_as(name, schema), mss, request(*NAMES), **nearest(QUERY)):
        precondition(sorted(cast('list[int]', ids(response))) == [1, 2], f'answered {ids(response)}')
    assert await checked(named_as(name, schema), mss) == [True, True]
    for outcome in await checked(named_as(name, schema, 4), mss):
        assert isinstance(outcome, SchemaError), repr(outcome)
        assert named_in(str(outcome), 'embedding', '3', '4') == [], str(outcome)


async def test_the_check_leaves_a_table_of_a_linked_server_unchecked_with_one_warning(
    mss: Mss, caplog: pytest.LogCaptureFixture
):
    """PRD-D25 on SQL Server 2025 (#647): for a synonym of a table on a linked server, whose catalogue the check does
    not read, `check_vector_search_sync` and `check_vector_search` return False, each with one WARNING saying that the
    column's type is not checked. Catches the check raising "no such column" for it. No linked server is set up: SQL
    Server creates a synonym without looking for its table."""
    mss.run(f'CREATE SYNONYM {ALIAS} FOR dtb_test_vec_server.{OTHER}.dbo.dtb_test_vec_items')
    caplog.set_level(logging.WARNING, logger='datatables_backend')
    assert await checked(named_as(ALIAS, None), mss) == [False, False]
    warned = [each.getMessage() for each in caplog.records if 'datatables_vector_search_check' in each.getMessage()]
    assert len(warned) == 2, warned
    assert all('linked server' in each and 'not checked' in each for each in warned), warned


async def test_the_check_reads_a_table_where_the_schema_translate_map_puts_it(mss: Mss):
    """PRD-D25 on SQL Server 2025 (#647): `vectors`, declared without a schema, on engines whose `schema_translate_map`
    puts it in `dtb_test_vec_other.dbo`, whose requests `fetch_sync` and `fetch` answer from there (asserted first), is
    checked by `check_vector_search_sync` and `check_vector_search` where it is read: True for a declaration of 3
    dimensions, `SchemaError` for one of 4, though the default schema holds a `dtb_test_vec_items` of 4. Catches the
    catalogue read for the declared name (the other table's column), and a translated table left unchecked."""
    in_other_database(mss)
    mss.run(CREATE.format(kind='VECTOR(4)'))
    translated = {'schema_translate_map': {None: f'{OTHER}.dbo'}}
    moved = Mss(mss.engine.execution_options(**translated), mss.async_engine.execution_options(**translated))
    for response in await answered(searching(), moved, request(*NAMES), **nearest(QUERY)):
        precondition(sorted(cast('list[int]', ids(response))) == [1, 2], f'answered {ids(response)}')
    assert await checked(searching(), moved) == [True, True]
    for outcome in await checked(named_as('dtb_test_vec_items', None, 4), moved):
        assert isinstance(outcome, SchemaError), repr(outcome)
        assert named_in(str(outcome), 'embedding', '3', '4') == [], str(outcome)


async def test_the_check_leaves_a_source_that_is_no_table_unchecked_with_one_warning(
    mss: Mss, caplog: pytest.LogCaptureFixture
):
    """PRD-D25 on SQL Server 2025 (#647): for a table declared over a select (a subquery of `vectors`), whose requests
    `fetch_sync` and `fetch` answer (asserted first), `check_vector_search_sync` and `check_vector_search` return False,
    each with one WARNING saying that the source is no Table and the column's type is not checked. Catches the check
    looking the select's name up in the catalogue (`SchemaError`, "no such table", for a table that answers), refusing
    the source, and passing it over without a word."""
    stored(mss, [row(1, 'blue', [1, 0, 0])])
    source = select(vectors).subquery('dtb_vectors')
    table = SQLTable(source, COLUMNS, vector_search=VectorSearch('embedding', 3))
    for response in await answered(table, mss, request(*NAMES), **nearest(QUERY)):
        precondition(ids(response) == [1], f'answered {ids(response)}')
    caplog.set_level(logging.WARNING, logger='datatables_backend')
    assert await checked(table, mss) == [False, False]
    warned = [each.getMessage() for each in caplog.records if 'datatables_vector_search_check' in each.getMessage()]
    assert len(warned) == 2, warned
    assert all('no Table' in each and 'not checked' in each for each in warned), warned


@pytest.mark.parametrize('through', ['its database and schema', 'a synonym'])
async def test_the_check_reads_a_table_of_this_database_named_in_full_or_through_a_synonym(mss: Mss, through: str):
    """PRD-D25 on SQL Server 2025 (#647): a table of the connection's own database, named by the database and the schema
    (`schema='dtb.dbo'`) or through a synonym, is checked as under its own name: a fitting column returns True, a
    declaration of other dimensions raises `SchemaError`. Catches either name taken for another database's table and
    left unchecked."""
    stored(mss, [row(1, 'blue', [1, 0, 0])])
    mss.run(f'CREATE SYNONYM {ALIAS} FOR dtb_test_vec_items')
    own = str(mss.found('SELECT DB_NAME()')[0])
    table = named_as(ALIAS, None) if through == 'a synonym' else named_as('dtb_test_vec_items', f'{own}.dbo')
    assert await checked(table, mss) == [True, True]
    mss.run('DROP TABLE dtb_test_vec_items')
    mss.run(CREATE.format(kind='VECTOR(4)'))
    for outcome in await checked(table, mss):
        assert isinstance(outcome, SchemaError), repr(outcome)
        assert named_in(str(outcome), 'embedding', '4') == [], str(outcome)


@pytest.mark.parametrize('distance', ['cosine', 'l2'])
def test_a_repeated_request_with_a_query_vector_compiles_no_statement_again(mss: Mss, distance: Distance):
    """PRD-C17 on SQL Server 2025 (#647): a request sent twice, its vector, its page's keys and its distance column
    included, runs the same compiled statements of the library's cache. Catches a type of the library's own (the
    vector's, the long text's, the keys') that SQLAlchemy cannot cache, which compiles the statements of every
    request."""
    stored(mss, NEAR_ROWS)
    compiled: list[Any] = []
    event.listen(mss.engine, 'before_cursor_execute', lambda *args: compiled.append(args[4].compiled))
    table = searching(distance=distance, top_k=3, distance_column=DISTANCE)
    with Session(mss.engine) as session:
        for _ in range(2):
            table.fetch_sync(request(*NAMES), session, **nearest(QUERY))
    first, second = compiled[: len(compiled) // 2], compiled[len(compiled) // 2 :]
    assert first
    assert [again is once for once, again in zip(first, second, strict=True)] == [True] * len(first)


@pytest.mark.parametrize('first', ['a request', 'the check'])
async def test_a_new_engine_asks_a_server_with_vectors_nothing_about_itself(mss: Mss, first: str):
    """PRD-D25 on SQL Server 2025 (#647): on an engine that has not connected yet, whose first act is a request with a
    query vector or the check, through the sync and the async form, no statement asks the server's properties: the
    connection tells its release, which has vectors. Catches the release read before the connection, when the dialect
    knows none, and the server's edition then asked for."""
    stored(mss, [row(1, 'blue', [1, 0, 0])])
    fresh = Mss(create_engine(SQL_URLS[0]), async_engine(SQL_URLS[1]))

    def record(_conn: object, _cursor: object, statement: str, parameters: Any, _context: object, _many: bool) -> None:
        fresh.sent.append((statement, parameters))

    for each in (fresh.engine, fresh.async_engine.sync_engine):
        precondition(not each.dialect.server_version_info, 'the engine has connected')
        event.listen(each, 'before_cursor_execute', record)
    try:
        if first == 'a request':
            assert [ids(each) for each in await answered(searching(), fresh, request(*NAMES), **nearest(QUERY))] == [
                [1]
            ] * 2
        else:
            assert await checked(searching(), fresh) == [True, True]
    finally:
        fresh.engine.dispose()
        await fresh.async_engine.dispose()
    precondition(any('dtb_test_vec_items' in str(each) for each in fresh.sent), 'no statement was recorded')
    assert [each for each in fresh.statements() if 'SERVERPROPERTY' in each.upper()] == []


# -- the bound query vector, at every size (PRD-F49) ------------------------------------------------------------------

#: The 3 rows of `runs_of_zeros` nearest to a vector of ones, by their runs of zeros, in no order of the keys
RUNS_NEAREST = [3, 6, 1]


def runs_of_zeros(mss: Mss, dimensions: int) -> list[float]:
    """8 rows in a new `dtb_test_vec_items` whose column is `VECTOR(dimensions)`: each a vector of ones with a run of
    zeros as long as its place in no order of the keys, so the cosine distance to a vector of ones grows with the run
    (`RUNS_NEAREST` first); and that vector of ones."""
    kind = f'VECTOR({dimensions})'
    mss.run(CREATE.format(kind=kind))
    zeros = {key: ((37 * key) % 11 + 1) * (dimensions // 16) for key in range(1, 9)}
    mss.run(
        INSERT.format(kind=kind),
        [row(key, 'crimson', [0.0] * zeros[key] + [1.0] * (dimensions - zeros[key])) for key in range(1, 9)],
    )
    precondition(sorted(zeros, key=zeros.__getitem__)[:3] == RUNS_NEAREST, f'the runs of zeros are {zeros}')
    return [1.0] * dimensions


def json_vectors(parameters: object) -> list[list[float]]:
    """The values of ``parameters`` (a statement's, as the driver gets them) that are the JSON text of a list of
    numbers, each as its numbers."""
    given = cast('Any', parameters)
    values: list[object] = list(given.values()) if isinstance(given, Mapping) else list(given or ())
    found: list[list[float]] = []
    for value in values:
        if not isinstance(value, str) or not value.lstrip().startswith('['):
            continue
        try:
            decoded = json.loads(value)
        except ValueError:
            continue
        if isinstance(decoded, list) and decoded and all(isinstance(each, int | float) for each in decoded):
            found.append([float(each) for each in cast('list[float]', decoded)])
    return found


def binds_vector(parameters: object, vector: Sequence[float]) -> bool:
    """Whether ``parameters`` hold ``vector`` as the JSON text of its numbers."""
    return any(
        len(each) == len(vector) and all(math.isclose(a, b, rel_tol=1e-6) for a, b in zip(each, vector, strict=True))
        for each in json_vectors(parameters)
    )


@pytest.mark.parametrize('dimensions', [768, 1998])
async def test_the_query_vector_is_bound_as_the_json_text_of_its_numbers_at_every_size(mss: Mss, dimensions: int):
    """PRD-F49, PRD-D25 on SQL Server 2025 (#647): at 768 dimensions and at 1,998 (the most a `VECTOR` holds), whose
    JSON text, over 2,000 characters, pyodbc sends as `ntext` when its type is not given (which converts to no
    `VECTOR`: error 529), `fetch_sync` and `fetch` answer the 3 rows of 8 nearest to a vector of ones under cosine (each
    row a vector of ones with a run of zeros, whose length orders the rows in no order of the keys: 3, 6, 1), and each
    request binds the query vector as the JSON text of its numbers; no statement is as long as the vector's text.
    Catches the vector rendered into the SQL, bound untyped (refused from 2,001 characters, so at both sizes), and bound
    as another value than the vector's own numbers."""
    ones = runs_of_zeros(mss, dimensions)
    table = SQLTable(vectors, COLUMNS, vector_search=VectorSearch('embedding', dimensions, top_k=3))
    for response, sent in await statements_of_one_request(table, mss, request(*NAMES), **nearest(ones)):
        assert ids(response) == RUNS_NEAREST
        assert any(binds_vector(parameters, ones) for _, parameters in sent), [each for each, _ in sent]
        assert [len(statement) for statement, _ in sent if len(statement) >= 2 * dimensions] == []


@pytest.mark.parametrize(
    'declared',
    [
        pytest.param(lambda _: items(NullType()), id='NullType'),
        pytest.param(lambda _: items(String(10)), id='a String'),
        pytest.param(
            lambda engine: Table('dtb_test_vec_items', MetaData(), autoload_with=engine),
            id='the table reflected by the SQLAlchemy that runs (VARBINARY)',
        ),
    ],
)
async def test_the_vector_columns_declared_type_is_never_read(mss: Mss, declared: Callable[[Engine], Table]):
    """PRD-D25, PRD-F49 on SQL Server 2025 (#647): the vector column is SQL Server's `VECTOR` whatever SQLAlchemy type
    declares it, so a table declaring it `NullType`, a `String`, or reflected by the SQLAlchemy that runs (`VARBINARY`
    of the vector's stored size) answers the 3 nearest of `runs_of_zeros`' rows at 1,998 dimensions through
    `fetch_sync` and `fetch`. Catches a draw that binds the query vector through the column's declared type (a `String`
    or a `VARBINARY` sends it as a text or bytes SQL Server does not take for a long vector; `NullType` leaves it to
    the driver, which sends `ntext`), or reads the type to decide the database."""
    ones = runs_of_zeros(mss, 1998)
    source = declared(mss.engine)
    table = SQLTable(source, COLUMNS, vector_search=VectorSearch('embedding', 1998, top_k=3))
    for response in await answered(table, mss, request(*NAMES), **nearest(ones)):
        assert ids(response) == RUNS_NEAREST


# -- the page's keys (PRD-F49) ------------------------------------------------------------------------------------------

#: The key column types of the page tests, each with its declared type and the key a row of `SPREAD` stores: an `INT`;
#: a `VARCHAR` under SQL Server's most common collation, a SQL collation, against which an `NVARCHAR` value compares
#: only after converting the column (no index seek); and an `NVARCHAR` holding a character (`Ω`) no `VARCHAR` of a
#: Latin collation holds, which a `VARCHAR` value turns into `?`
#: `Numeric` without a precision declares no digits, though SQL Server's bare `NUMERIC` holds 18; and a UUID is stored
#: as `UNIQUEIDENTIFIER`, or as 32 hexadecimal digits (`native_uuid=False`)
KEY_KINDS = [
    pytest.param('INT', Integer(), lambda key: key, id='an INT key'),
    pytest.param('NUMERIC(20, 0)', Numeric(20, 0), lambda key: 10**18 + key, id='a NUMERIC key'),
    pytest.param(
        'NUMERIC(38, 0)', Numeric(scale=0), lambda key: 10**18 + key, id='a NUMERIC key declared without a precision'
    ),
    pytest.param('CHAR(10)', CHAR(10), lambda key: f'k{key}'.ljust(10), id='a CHAR key'),
    pytest.param('UNIQUEIDENTIFIER', Uuid(), lambda key: uuid.UUID(int=key), id='a Uuid key'),
    pytest.param('UNIQUEIDENTIFIER', UUID(), lambda key: uuid.UUID(int=key), id='a UUID key'),
    pytest.param(
        'CHAR(32)', Uuid(native_uuid=False), lambda key: uuid.UUID(int=key), id='a UUID key stored as 32 hex digits'
    ),
    pytest.param(
        'CHAR(32)',
        Uuid(as_uuid=False, native_uuid=False),
        lambda key: str(uuid.UUID(int=key)),
        id='a UUID key stored as 32 hex digits, read as text',
    ),
    pytest.param(
        'VARCHAR(10) COLLATE SQL_Latin1_General_CP1_CI_AS', String(10), lambda key: f'k{key}', id='a VARCHAR key'
    ),
    pytest.param('NVARCHAR(10)', Unicode(10), lambda key: f'k\u03a9{key}', id='an NVARCHAR key holding an omega'),
]
CREATE_KEYS = 'CREATE TABLE dtb_test_vec_keys (id {key} PRIMARY KEY, label VARCHAR(20), embedding VECTOR(3))'
INSERT_KEYS = (
    'INSERT INTO dtb_test_vec_keys (id, label, embedding) VALUES (?, ?, CAST(CAST(? AS NVARCHAR(MAX)) AS VECTOR(3)))'
)


def keyed_table(declared: TypeEngine[Any], **options: Any) -> SQLTable:
    """`dtb_test_vec_keys` keyed by ``declared`` under l2 with ``options``."""
    source = Table(
        'dtb_test_vec_keys',
        MetaData(),
        SQLColumn('id', declared, primary_key=True, autoincrement=False),
        SQLColumn('label', String(20)),
        SQLColumn('embedding', LargeBinary),
    )
    return SQLTable(
        source, [Column('id'), Column('label')], vector_search=VectorSearch('embedding', 3, distance='l2', **options)
    )


def key_stored(kind: str, key: object) -> object:
    """``key`` as a column of the type ``kind`` stores it: a UUID in a `CHAR(32)` as its hexadecimal digits."""
    return uuid.UUID(str(key)).hex if kind == 'CHAR(32)' else key


def spread(mss: Mss, kind: str, key_of: Callable[[int], object]) -> list[object]:
    """`SPREAD`'s 1,200 rows in `dtb_test_vec_keys`, keyed by ``kind`` (``key_of`` each), whose l2 distances to the
    origin are 1 to 1,200 in no order of the keys; and the keys nearest to the origin first."""
    mss.run(CREATE_KEYS.format(key=kind))
    mss.run(
        INSERT_KEYS, [(key_stored(kind, key_of(key)), f'item {key}', [value, 0, 0]) for key, value in SPREAD.items()]
    )
    return [key_of(key) for key in sorted(SPREAD, key=SPREAD.__getitem__)]


def reading_keys(sent: Sequence[tuple[str, Any]]) -> list[tuple[str, Any]]:
    """The statements of ``sent`` that read `dtb_test_vec_keys`, in their order: the total, the draw and the page."""
    return [(statement, parameters) for statement, parameters in sent if 'dtb_test_vec_keys' in statement]


@pytest.mark.parametrize(('kind', 'declared', 'key_of'), KEY_KINDS)
async def test_the_page_reads_up_to_1000_drawn_keys_in_one_statement_whose_text_is_the_same_for_any_number(
    mss: Mss, kind: str, declared: TypeEngine[Any], key_of: Callable[[int], object]
):
    """PRD-F49, PRD-D25 on SQL Server 2025 (#647): `top_k` 3 and 1,000 draw that many keys (`KEY_KINDS`, each kind of
    key a draw takes: whole numbers, text, UUIDs) and the page reads them all back nearest first (`length` 1,000), and under a client's order
    (by key, descending, in the key's own order) reads every key of the draw and cuts its window (from 5, 10 rows);
    each request sends three statements that read the table, the total, the draw and the page (two where the window
    starts past the draw's end, as the empty page runs none: PRD-C3), and the page's text is the same for 3 keys as for
    1,000, through `fetch_sync` and `fetch`. Catches a page bound to `ranked`'s 256 keys, a
    page read in batches, a list of one bound key each (a statement SQL Server compiles again for each number of keys,
    and refuses past 2,100 parameters), keys read back in another type (an `NVARCHAR` key read as `VARCHAR` loses its
    `Ω`, a UUID stored as 32 digits is sent as 36 characters: no row found; a `NUMERIC` of 19 digits read as SQL
    Server's bare `NUMERIC`: an error), and a window cut from the whole table under an order."""
    nearest_keys = cast('list[Any]', spread(mss, kind, key_of))
    every = request('id', 'label', length=1000)
    ordered = request('id', 'label', order=[{'column': 0, 'dir': 'desc'}], start=5, length=10)
    pages: dict[int, set[str]] = {}
    for top_k in (3, 1000):
        drawn = nearest_keys[:top_k]
        table = keyed_table(declared, top_k=top_k)
        for case, params, expected in (
            ('nearest first', every, drawn),
            ('by key, descending, from 5', ordered, sorted(drawn, reverse=True)[5:15]),
        ):
            for response, sent in await statements_of_one_request(table, mss, params, **nearest([0, 0, 0])):
                assert (ids(response), response.recordsFiltered) == (expected, top_k), (top_k, case)
                read = reading_keys(sent)
                # a window past the draw's end (3 keys, from 5) is the empty page, which runs no statement (PRD-C3)
                assert len(read) == (3 if expected else 2), (top_k, case, [each for each, _ in read])
                if case == 'nearest first':
                    pages.setdefault(top_k, set()).add(read[-1][0])
    assert pages[3] == pages[1000], (pages[3], pages[1000])


@pytest.mark.parametrize(
    ('kind', 'collation', 'names'),
    [
        pytest.param('VARCHAR', 'Latin1_General_BIN2', ['k3', 'k1', 'k2'], id='a VARCHAR key in a binary collation'),
        pytest.param('VARCHAR', 'Latin1_General_100_CS_AS', ['A', 'a', 'B'], id='a case-sensitive VARCHAR key'),
        pytest.param('VARCHAR', 'Cyrillic_General_CI_AS', ['ключ3', 'ключ1', 'k2'], id='a VARCHAR key in Cyrillic'),
        pytest.param(
            'VARCHAR', 'Latin1_General_100_CI_AS_SC_UTF8', ['鍵3', 'ключ1', 'k2'], id='a VARCHAR key in UTF-8'
        ),
        pytest.param('NVARCHAR', 'Cyrillic_General_CI_AS', ['ключ3', '鍵1', 'k2'], id='an NVARCHAR key'),
        pytest.param('NVARCHAR', 'Latin1_General_100_CS_AS', ['A', 'a', 'B'], id='a case-sensitive NVARCHAR key'),
    ],
)
@pytest.mark.parametrize('declares', [True, False], ids=['the collation declared', 'the collation not declared'])
async def test_a_key_of_another_collation_than_the_databases_is_read_back(
    mss: Mss, kind: str, collation: str, names: list[str], declares: bool
):
    """PRD-F49, #602 on SQL Server 2025 (#647): a text key whose collation is not the database's
    (`SQL_Latin1_General_CP1_CI_AS`), and whose characters the database's code page may lack, is drawn, read back and
    shown with its distance, whether or not the SQLAlchemy type declares the collation, through `fetch_sync` and
    `fetch`; each key finds its own row alone: `top_k` 1 answers `A` and not `a` under a case-sensitive collation, with
    `recordsFiltered` 1. Catches two collations compared with neither named (error 468), the drawn keys converted to
    the database's code page (`?`: the row is lost, and `recordsFiltered` still counts it), and the keys compared in
    the database's collation instead of the column's."""
    mss.run(CREATE_KEYS.format(key=f'{kind}(40) COLLATE {collation}'))
    mss.run(INSERT_KEYS, [(name, 'x', [place, 0, 0]) for place, name in enumerate(names, 1)])
    precondition(
        sorted(mss.found('SELECT id FROM dtb_test_vec_keys')) == sorted(names), 'the keys are stored otherwise'
    )
    named = collation if declares else None
    declared = Unicode(40, collation=named) if kind == 'NVARCHAR' else String(40, collation=named)
    for top_k in (1, 3):
        table = keyed_table(declared, distance_column=DISTANCE, top_k=top_k)
        expected = list(zip(names, (1.0, 2.0, 3.0), strict=True))[:top_k]
        for response in await answered(table, mss, request('id', 'label'), **nearest([0, 0, 0])):
            assert [(each['id'], each[DISTANCE]) for each in response.data] == expected
            assert response.recordsFiltered == top_k


#: The rows of the index-seek test, 100,000 inserted in one statement: enough that SQL Server seeks 1,000 keys through
#: the key's index rather than scan the table
SEEK_ROWS = (
    'INSERT INTO dtb_test_vec_keys (id, label, embedding) '
    "SELECT {key}, CONCAT('item ', value), CAST(CONCAT('[', value, ',0,0]') AS VECTOR(3)) "
    'FROM GENERATE_SERIES(1, 100000)'
)
#: The showplan namespace of SQL Server's XML plans
SHOWPLAN = '{http://schemas.microsoft.com/sqlserver/2004/07/showplan}'


def operators_on_keys(mss: Mss, statement: str, parameters: Sequence[object]) -> list[str]:
    """The physical operators by which ``statement``, run with ``parameters`` under `SET STATISTICS XML ON` on a
    connection of its own (discarded after), reads `dtb_test_vec_keys`: each operator whose object is that table, in the
    plan SQL Server ran."""
    connection = mss.engine.raw_connection()
    try:
        cursor = connection.cursor()
        cursor.execute('SET STATISTICS XML ON')
        cursor.execute(statement, tuple(parameters))
        plan: str | None = None
        while True:
            described = cursor.description
            fetched = cursor.fetchall() if described else []
            if described and 'Showplan' in str(described[0][0]):
                plan = str(fetched[0][0])
            if not cursor.nextset():
                break
        # the ODBC driver manager may hand a closed connection on with the setting on, under which an INSERT that is
        # committed before its plan is read stores nothing (CI runs 51100048561 and 51106418661)
        cursor.execute('SET STATISTICS XML OFF')
    finally:
        connection.invalidate()
    precondition(plan is not None, 'SQL Server sent no plan')
    root = ElementTree.fromstring(cast('str', plan))  # noqa: S314  # the test database's own plan
    return [
        str(operator.get('PhysicalOp'))
        for operator in root.iter(f'{SHOWPLAN}RelOp')
        for child in operator
        if (named := child.find(f'{SHOWPLAN}Object')) is not None and named.get('Table') == '[dtb_test_vec_keys]'
    ]


SEEKS = {'Clustered Index Seek', 'Index Seek'}
#: A page of keys bound as one JSON array, read in a type of SQL Server's choosing for the key column: `{type}`
OPENJSON_PAGE = (
    "SELECT id, label FROM dtb_test_vec_keys WHERE id IN (SELECT value FROM OPENJSON(?) WITH (value {type} '$'))"
)


@pytest.mark.parametrize(
    ('kind', 'declared', 'made', 'key_of'),
    [
        pytest.param(
            'VARCHAR(10) COLLATE SQL_Latin1_General_CP1_CI_AS',
            String(10),
            "CONCAT('k', value)",
            lambda key: f'k{key}',
            id='a VARCHAR key',
        ),
        pytest.param(
            'VARCHAR(10) COLLATE Latin1_General_BIN2',
            String(10),
            "CONCAT('k', value)",
            lambda key: f'k{key}',
            id='a VARCHAR key in a binary collation',
        ),
        pytest.param('INT', Integer(), 'value', lambda key: key, id='an INT key'),
        pytest.param(
            'CHAR(32)',
            Uuid(native_uuid=False),
            "RIGHT(CONCAT(REPLICATE('0', 32), value), 32)",
            lambda key: uuid.UUID(f'{key:032d}'),
            id='a UUID key stored as 32 hex digits',
        ),
    ],
)
async def test_the_page_seeks_the_keys_index(
    mss: Mss, kind: str, declared: TypeEngine[Any], made: str, key_of: Callable[[int], object]
):
    """PRD-F49, PRD-D25 on SQL Server 2025 (#647): over 100,000 rows (keyed by a `VARCHAR` under a SQL collation and under
    a binary one, an `INT`, a UUID stored as text), the page of a draw of 1,000 keys (`top_k` 1,000, `length` 1,000) reads the table only by seeking the key's index, in
    the plan SQL Server runs for the page's statement as the library sent it, and the answer is the 1,000 nearest
    keys. The plans of two statements of the same shape, the keys bound as one JSON array and read as `VARCHAR(8000)`
    and as `NVARCHAR(4000)`, are asserted first: the first seeks, the second scans (a `VARCHAR` column compared with
    an `NVARCHAR` value is converted row by row), so the plan tells the two apart on this server. Counts the plan's operators,
    not time. Catches a page whose keys reach the comparison as `NVARCHAR` (a JSON array read as
    `NVARCHAR`, or keys bound one each as pyodbc sends a `str`): a scan of the whole table for every page."""
    mss.run(CREATE_KEYS.format(key='VARCHAR(10) COLLATE SQL_Latin1_General_CP1_CI_AS'))
    mss.run(SEEK_ROWS.format(key="CONCAT('k', value)"))
    precondition(mss.found('SELECT COUNT(*) FROM dtb_test_vec_keys') == [100_000], 'the rows were not stored')
    keys = json.dumps([f'k{key}' for key in range(1, 1001)])
    seeking = operators_on_keys(mss, OPENJSON_PAGE.format(type='VARCHAR(8000)'), [keys])
    scanning = operators_on_keys(mss, OPENJSON_PAGE.format(type='NVARCHAR(4000)'), [keys])
    precondition(bool(seeking) and set(seeking) <= SEEKS, f'a VARCHAR(8000) page is read by {seeking}')
    precondition(bool(set(scanning) - SEEKS), f'an NVARCHAR(4000) page is read by {scanning}: no scan to tell apart')
    mss.run('DROP TABLE dtb_test_vec_keys')
    mss.run(CREATE_KEYS.format(key=kind))
    mss.run(SEEK_ROWS.format(key=made))
    precondition(mss.found('SELECT COUNT(*) FROM dtb_test_vec_keys') == [100_000], 'the rows were not stored')
    drawn = [key_of(key) for key in range(1, 1001)]
    table = keyed_table(declared, top_k=1000)
    with Session(mss.engine) as session:
        _ = session.connection()
        mss.sent.clear()
        response = table.fetch_sync(request('id', 'label', length=1000), session, **nearest([0, 0, 0]))
    assert ids(response) == drawn
    page, parameters = reading_keys(mss.sent)[-1]
    operators = operators_on_keys(mss, page, cast('Sequence[object]', parameters))
    assert operators, page
    assert set(operators) <= SEEKS, (operators, page)


#: An `IN` list of bound values in a statement's text, as pyodbc's markers: `IN (?, ?, ...)`
_IN_LIST = re.compile(r'\bIN \((\?(?:, \?)*)\)', re.IGNORECASE)


@pytest.mark.parametrize('declared', ['no vector_search', 'beside vector_search'])
@pytest.mark.parametrize('kept', [3, 100, 1000])
async def test_a_query_text_alone_binds_its_kept_keys_in_an_in_list_of_one_bound_key_each(
    server: Mss, declared: str, kept: int
):
    """PRD-F50 (#603) on SQL Server, as 2.4.0 answers it, pinned so that #647 leaves it as it is, on 2025 and on 2022: a
    query text alone, on a table without `vector_search` or beside it, reads the rows it keeps (3, 100, 1,000 of 1,200
    matches, `top_k`) through one `IN` list of one bound key each, as long as its keys, through `fetch_sync` and
    `fetch`; the answer is the matches, best score first (`CHARINDEX`'s position: every label starts with `kiwi`, so by
    the key). Catches the text alone moved onto the query vector's page."""
    server.run(CREATE_UNVECTORED)
    server.run(INSERT_PARENTS, [(key, f'kiwi {key}', 'crimson', True) for key in range(1, 1201)])
    options: dict[str, Any] = (
        {'full_text_search': words_search(label_at, kept)}
        if declared == 'no vector_search'
        else {'vector_search': VectorSearch('embedding', 3, top_k=kept), 'full_text_search': FullTextSearch(label_at)}
    )
    table = SQLTable(vectors, COLUMNS, **options)
    expected = list(range(1, kept + 1))
    for response, sent in await statements_of_one_request(
        table, server, request(*NAMES, length=1000), query_text='kiwi'
    ):
        assert ids(response) == expected
        lists = [listed.count('?') for statement, _ in sent for listed in _IN_LIST.findall(statement)]
        assert lists == [kept], lists


# -- SearchPanes within the draw (PRD-R8) -----------------------------------------------------------------------------


async def test_searchpanes_counts_are_read_within_the_nearest_rows_and_the_last_panes_within_its_own_draw(mss: Mss):
    """PRD-R8, PRD-F49 on SQL Server 2025 (#647): in the cascade mode, with a query vector, team `red` selected last and
    `top_k` 3, `fetch_sync` and `fetch` answer the 3 nearest red rows of tests/test_sql_vector.py's `PANE_ROWS` (1, 3,
    5); `active`'s counts are read within them, its empty entry too, and team's, the pane `searchPanesLast` names, within
    its own 3 nearest rows taken without its selection (1, 2, 3: red 2, blue 1, green 0), while each `total` stays every
    row's. Catches counts SQL Server cannot take over the drawn keys (bound as one JSON array), counts read over every
    row the filters leave (red 4), and the last pane counted within the request's draw (blue 0) instead of its own."""
    source = Table(
        'dtb_test_vec_items',
        MetaData(),
        SQLColumn('id', Integer, primary_key=True, autoincrement=False),
        SQLColumn('label', String(40)),
        SQLColumn('team', String(10)),
        SQLColumn('active', Boolean),
        SQLColumn('embedding', LargeBinary),
    )
    table = SQLTable(
        source,
        [Column('id'), Column('team', options=True), Column('active', options=True)],
        vector_search=VectorSearch('embedding', 3, distance='l2', top_k=3),
    )
    stored(mss, [(each['id'], each['label'], each['team'], each['active'], each['v']) for each in PANE_ROWS])
    params = request('id', 'team', 'active', searchPanes={'team': ['red']}, searchPanesLast='team', **CASCADE)
    for response in await answered(table, mss, params, **nearest(ORIGIN)):
        assert (ids(response), response.recordsTotal, response.recordsFiltered) == ([1, 3, 5], 7, 3)
        lists = {
            name: {entry['value']: (entry['total'], entry['count']) for entry in entries}
            for name, entries in listed(response).items()
        }
        assert lists == {
            'team': {'blue': (2, 1), 'green': (1, 0), 'red': (4, 2)},
            'active': {'false': (1, 0), 'true': (4, 2), None: (2, 1)},
        }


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
INSERT_TEXTS = (
    'INSERT INTO dtb_test_vec_chunks (id, parent_id, body, embedding) VALUES (?, ?, ?, '
    'CAST(CAST(? AS NVARCHAR(MAX)) AS VECTOR(3)))'
)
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
    mss: Mss, caplog: pytest.LogCaptureFixture
):
    """PRD-F49, PRD-F50, PRD-A6 on SQL Server 2025 (#647): through `fetch_sync` and `fetch`, a query vector, a search
    value (`qz7`) and a query text (`zq8`), which every label and every child text holds, are bound: each request binds
    the vector as the JSON text of its numbers and no statement's text holds any of them, over the table's rows and
    over a child table's texts (`child_text`); no log line of the library holds any, at DEBUG, nor does any message it
    answers or raises: a user's mistake beside the vector (a control character), and the refusal of
    `vector_type='halfvec'`, of `extension_schema` and of 1,999 dimensions. The requests are answered (the rows are
    found). Catches the vector, the value or the text rendered into the SQL (a `CAST` of a literal, `literal_execute`),
    and any of them quoted by a log line or a message. It cannot see a log line or message of a path it does not run,
    nor the database's own error."""
    caplog.set_level(logging.DEBUG, logger='datatables_backend')
    rows = [row(key, 'crimson', [key * 0.25, 1.5, -0.75], label=f'qz7 {UNSAID_TEXT} item {key}') for key in range(1, 6)]
    stored(mss, rows)
    mss.run(CREATE_TEXTS)
    mss.run(INSERT_TEXTS, [(key, key, f'{UNSAID_TEXT} chunk', None) for key in range(1, 6)])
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
        start = len(mss.sent)
        for response in await answered(table, mss, searched, **keywords):
            precondition(len(ids(response)) == 3, f'answered {ids(response)}')
        bound_each.append(any(binds_vector(parameters, UNSAID_VECTOR) for _, parameters in mss.sent[start:]))
    assert bound_each == [True, True, True], mss.statements()
    messages: list[str] = []
    mistaken = request(*NAMES, search={'value': 'qz7\x01', 'regex': False})
    for response in await answered(fused, mss, mistaken, **asked):
        precondition(response.errorCode == 'invalid_character', f'answered {response.errorCode}')
        messages.append(str(response.error))
    for options in ({'vector_type': 'halfvec'}, {'extension_schema': 'extensions'}):
        outcomes = await refused(searching(**options), mss, searched, **nearest(UNSAID_VECTOR))
        precondition(all(isinstance(each, SchemaError) for each in outcomes), f'{options}: {outcomes}')
        messages += [str(each) for each in outcomes]
    wide = SQLTable(vectors, COLUMNS, vector_search=VectorSearch('embedding', 1999))
    outcomes = await refused(wide, mss, searched, **nearest([*UNSAID_VECTOR, *([0.5] * 1996)]))
    precondition(all(isinstance(each, SchemaError) for each in outcomes), f'1,999 dimensions: {outcomes}')
    messages += [str(each) for each in outcomes]
    statements = mss.statements()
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
async def test_a_query_text_and_a_query_vector_answer_the_top_k_rows_fused_by_reciprocal_rank_on_sql_server(
    mss: Mss, words: str, column_search: dict[str, dict[str, Any]], expected: list[int]
):
    """PRD-F50, PRD-O11 on SQL Server 2025 (#647): with a query text beside a query vector, `fetch_sync` and `fetch`
    answer the rows the other databases answer (tests/test_sql_vector.py's `FUSED`, reckoned by hand): the `top_k` best
    sums of 1/(60 + place) over the text half (`CHARINDEX`) and the nearest rows, a tie by the nearest place; a row
    without a vector (1) enters through the text; `recordsTotal` is every row, `recordsFiltered` the rows kept. Catches
    SQL Server's refusal kept (today's `SchemaError`), the halves not summed, a row without a vector dropped from the
    text half, and a filter applied to one half only."""
    stored(mss, FUSION_STORED)
    params = request(*NAMES, column_search=column_search)
    for response in await answered(fusing(), mss, params, **nearest(ORIGIN), query_text=words):
        assert (ids(response), response.recordsTotal, response.recordsFiltered) == (expected, 6, len(expected))


@pytest.mark.parametrize(('words', 'column_search', 'expected'), ALONE)
async def test_a_query_text_alone_on_a_table_with_vector_search_answers_the_top_k_matches_on_sql_server(
    mss: Mss, words: str, column_search: dict[str, dict[str, Any]], expected: list[int]
):
    """PRD-F50 (#603) on SQL Server 2025, a still-works guard of #647: a query text without a query vector on a table
    that declares `vector_search` beside its `full_text_search` is answered with the text half alone, `VectorSearch`'s
    `top_k` (3), as on SQLite (`ALONE`), through `fetch_sync` and `fetch`; `recordsTotal` every row, `recordsFiltered`
    the rows kept. Catches the text alone sent down the vector's draw (refused without a vector, or every row), and the
    cut or the order lost."""
    stored(mss, FUSION_STORED)
    params = request(*NAMES, column_search=column_search)
    for response in await answered(fusing(), mss, params, query_text=words):
        assert (ids(response), response.recordsTotal, response.recordsFiltered) == (expected, 6, len(expected))


def any_word_at(text: Any) -> tuple[Any, Any]:
    """An app's ranking of a text by any of its words, in SQL Server's SQL over the bound text: a row matches where its
    label holds one of the text's words (`STRING_SPLIT` on spaces, each found by `CHARINDEX`), nearer its start scoring
    higher: the first position by `TOP 1`, as SQL Server refuses `MIN` over an expression that mixes the label with a
    word (error 8124)."""
    words = func.string_split(text, literal_column("' '")).table_valued('value').alias('dtb_words')
    found = func.charindex(words.c.value, vectors.c.label)
    position = select(found).where(found > 0).order_by(found).limit(1).scalar_subquery()
    return position.is_not(None), -position


async def test_a_sentence_finds_a_row_by_one_of_its_words_and_ranks_it_against_another_row_on_sql_server(mss: Mss):
    """PRD-F50 on SQL Server 2025 (#647): a sentence that holds `kiwi` among words no label holds (`SENTENCE`), under an
    app's ranking by any of its words (`any_word_at`, over the bound text), finds the rows by that one word, ranked by
    where it stands: alone, 1 (at 1), 5 (at 3), 2 (at 4), `ALONE`'s `kiwi`; beside the query vector, `FUSED`'s `kiwi`,
    2, 4, 1, through `fetch_sync` and `fetch`. Catches the text bound where SQL Server's SQL cannot read it as text (a
    function over the bound value), the text half's order lost, and SQL Server's refusal of the fusion kept (today's
    `SchemaError`)."""
    stored(mss, FUSION_STORED)
    table = fusing(any_word_at)
    for response in await answered(table, mss, request(*NAMES), query_text=SENTENCE):
        assert (ids(response), response.recordsFiltered) == ([1, 5, 2], 3)
    for response in await answered(table, mss, request(*NAMES), **nearest(ORIGIN), query_text=SENTENCE):
        assert (ids(response), response.recordsFiltered) == ([2, 4, 1], 3)


@pytest.mark.parametrize('shape', ['own column', 'child vectors'])
async def test_a_vector_whose_length_sql_server_measures_no_angle_by_takes_no_part_under_cosine(mss: Mss, shape: str):
    """PRD-F49, PRD-D26 on SQL Server 2025 (#647): SQL Server squares a vector's length in float32, so under cosine it
    gives 0.0, the nearest distance, to a vector of the opposite direction with elements of 3e38, and 1.0 to one of the
    query's own direction with elements of 1e-20 (each asserted first); neither takes part, on the table's own column
    and as a parent's only child vector, while vectors of 1e-18 and 1e18 rank by their angle. Catches a row ranked by a
    distance that is not its own."""
    rows = {1: [-3e38] * 3, 2: [1e-20] * 3, 3: [1e18, 0, 0], 4: [1e-18] * 3}
    if shape == 'own column':
        stored(mss, [row(key, 'blue', vector) for key, vector in rows.items()])
        table = searching()
        given = "SELECT VECTOR_DISTANCE('cosine', embedding, CAST('[1,1,1]' AS VECTOR(3))) FROM dtb_test_vec_items ORDER BY id"
        measured = mss.found(given)
        precondition(measured[:2] == [0.0, 1.0], f'SQL Server measures {measured}')
    else:
        parent_rows = [(key, f'item {key}', 'blue', True) for key in rows]
        family(mss, parent_rows, [(10 + key, key, vector) for key, vector in rows.items()])
        table = by_children()
    for response in await answered(table, mss, request(*NAMES), **nearest([1, 1, 1])):
        assert (ids(response), response.recordsFiltered) == ([4, 3], 2)


@pytest.mark.parametrize('distance', ['l2', 'inner_product'])
async def test_a_distance_beyond_float32_raises_sql_servers_own_error(mss: Mss, distance: Distance):
    """PRD-D25, a stated limit on SQL Server 2025 (#647): under l2 and the inner product, a stored vector whose distance
    passes what float32 holds (elements of 3e38) fails each request that keeps its row with SQL Server's own error
    (8115), unwrapped, and a request whose filters leave it out is answered. Pinned as today's result, which
    docs/databases.md states."""
    stored(mss, [row(1, 'blue', [3e38] * 3), row(2, 'crimson', [1, 0, 0])])
    table = searching(distance=distance)
    for outcome in await refused(table, mss, request(*NAMES), **nearest([-3e38] * 3)):
        assert isinstance(outcome, DBAPIError), repr(outcome)
        assert '8115' in str(outcome.orig), str(outcome.orig)
    for response in await answered(table, mss, request(*NAMES, column_search=CRIMSON), **nearest(QUERY)):
        assert ids(response) == [2]


# -- child vectors: a parent's distance is its nearest child vector's (PRD-D26) -----------------------------------------

#: The child table of child vectors: any number per parent, `parent_id` holding the parent's key
chunks = Table(
    'dtb_test_vec_chunks',
    MetaData(),
    SQLColumn('id', Integer, primary_key=True, autoincrement=False),
    SQLColumn('parent_id', Integer),
    SQLColumn('embedding', LargeBinary),
)
#: The parents of child vectors: `vectors` without its vector column, which a parent need not have
parents = Table(
    'dtb_test_vec_items',
    MetaData(),
    SQLColumn('id', Integer, primary_key=True, autoincrement=False),
    SQLColumn('label', String(40)),
    SQLColumn('team', String(10)),
    SQLColumn('active', Integer),
)
CREATE_CHUNKS = 'CREATE TABLE dtb_test_vec_chunks (id INT PRIMARY KEY, parent_id INT, embedding {kind})'
INSERT_CHUNKS = (
    'INSERT INTO dtb_test_vec_chunks (id, parent_id, embedding) VALUES (?, ?, CAST(CAST(? AS NVARCHAR(MAX)) AS {kind}))'
)


def family(
    mss: Mss,
    parent_rows: Sequence[Parent],
    children: Sequence[Child],
    *,
    tables: tuple[str, str] = (CREATE_UNVECTORED, CREATE_CHUNKS),
    kinds: tuple[str, str] = ('VECTOR(3)', 'VECTOR(3)'),
) -> None:
    """``parent_rows`` in a new `dtb_test_vec_items` and ``children`` in a new `dtb_test_vec_chunks`, created by
    ``tables``' two statements, their vector columns of the types ``kinds``."""
    for create, kind in zip(tables, kinds, strict=True):
        mss.run(create.format(kind=kind))
    mss.run(INSERT_PARENTS, parent_rows)
    mss.run(INSERT_CHUNKS.format(kind=kinds[1]), children)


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
    mss: Mss, distance: Distance, undistanced: list[float] | None
):
    """PRD-D26, PRD-F49, PRD-O10, PRD-C21 on SQL Server 2025 (#647): `fetch_sync` and `fetch` with a query vector rank
    each parent the base filter, the scope and the request's filter leave once, by its nearest child vector (cosine,
    l2, inner_product), exact, a tie by the parent's key (3 before 6, whose child has the lower key), at most `top_k`
    (4): a child whose vector is NULL, or a zero vector under cosine (SQL Server's 1.0), takes no part and never wins
    over a usable sibling (7's), a parent with only such children (13) or with none (14) takes no part, so `top_k` 20
    answers the 9 parents with a distance; `recordsTotal` counts parents under the base filter and the scope (12),
    `recordsFiltered` the parents kept; `start` and `length` walk the draw, and a client's order sorts the draw's
    parents (by label) and then cuts its window. Catches SQL Server's refusal kept (today's `SchemaError`), a zero
    vector ranked by SQL Server's 1.0 (parent 13 answered), a parent ranked by its farthest or average child or repeated
    per child, a filter dropped, and `top_k` or either count taken in child rows."""
    children = [*FAMILY_CHILDREN, (107, 5, None), (109, 7, undistanced), (113, 13, undistanced), (114, 13, None)]
    family(mss, FAMILY_PARENTS, children)
    active = parents.c.active == 1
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
        for response in await answered(table, mss, params, scope=parents.c.id != 11, **nearest(QUERY)):
            assert (ids(response), response.recordsTotal, response.recordsFiltered) == (expected, 12, filtered), case


async def test_max_exact_rows_changes_nothing_under_child_vectors_on_sql_server(mss: Mss):
    """PRD-D26, PRD-C21 on SQL Server 2025 (#647): with `max_exact_rows` at `top_k` (3) and six child rows, more than
    that, `fetch_sync` and `fetch` answer the exact 3 nearest parents and count once, the total. Catches the bound
    honoured as on PostgreSQL (the count, then a draw of 3 child rows, which holds parent 1 alone: a capped answer of
    one parent)."""
    family(mss, BOUND_PARENTS, BOUND_CHILDREN)
    table = by_children(top_k=3, max_exact_rows=3)
    for response, sent in await statements_of_one_request(table, mss, request(*NAMES), **nearest(QUERY)):
        assert ids(response) == nearest_parents(BOUND_CHILDREN, {1, 2, 3, 4}, 'cosine', 3)
        assert len([each for each, _ in sent if COUNT.search(each)]) == 1, [each for each, _ in sent]


@pytest.mark.parametrize(
    ('tables', 'kinds', 'children', 'named'),
    [
        pytest.param(
            (CREATE_UNVECTORED, CREATE_CHUNKS),
            ('VECTOR(3)', 'VECTOR(3)'),
            [(1, 1, [1, 0, 0]), (2, 1, None)],
            (),
            id='a fitting child beside a parent without the column',
        ),
        pytest.param(
            (CREATE, CREATE_CHUNKS),
            ('VECTOR(3)', 'VECTOR(4)'),
            [(1, 1, [1, 0, 0, 0]), (2, 1, None)],
            ('embedding', '4'),
            id="a child's VECTOR(4) beside a parent's VECTOR(3)",
        ),
        pytest.param(
            (CREATE, 'CREATE TABLE dtb_test_vec_chunks (id INT PRIMARY KEY, parent_id INT)'),
            ('VECTOR(3)', 'VECTOR(3)'),
            [],
            ('embedding', 'dtb_test_vec_chunks'),
            id='a child without the column beside a parent with it',
        ),
    ],
)
async def test_the_check_under_child_vectors_reads_the_childs_table(
    mss: Mss, tables: tuple[str, str], kinds: tuple[str, str], children: list[Child], named: tuple[str, ...]
):
    """PRD-D26, PRD-D25 on SQL Server 2025 (#647): under child vectors, `check_vector_search_sync` and
    `check_vector_search` read the vector column in the child's table: a fitting child (a vector and a NULL) beside a
    parent without the column returns True; a child's `VECTOR(4)` beside a parent's fitting `VECTOR(3)` raises
    `SchemaError` naming the column and its dimensions; a child without the column, beside a parent with it, raises
    `SchemaError` naming the column and the child's table. Catches SQL Server's refusal kept (today's `SchemaError`,
    which names none of these), and the parent's table checked in place of the child's."""
    two = [(1, 'item 1', 'crimson', True), (2, 'item 2', 'crimson', True)]
    for create, kind in zip(tables, kinds, strict=True):
        mss.run(create.format(kind=kind))
    mss.run(INSERT_PARENTS, two)
    if children:
        mss.run(INSERT_CHUNKS.format(kind=kinds[1]), children)
    for outcome in await checked(by_children(), mss):
        if not named:
            assert outcome is True, repr(outcome)
            continue
        assert isinstance(outcome, SchemaError), repr(outcome)
        assert named_in(str(outcome), *named) == [], str(outcome)


async def test_a_query_text_is_fused_with_the_nearest_parents_of_child_vectors_on_sql_server(mss: Mss):
    """PRD-F50, PRD-D26 on SQL Server 2025 (#647): with child vectors, a query text beside the query vector is fused
    with the nearest parents, each ranked once by its nearest child, through `fetch_sync` and `fetch`, as `FUSED`'s
    first case reckons it: `kiwi` answers 2, 4, 1 (parent 1, whose only child has no vector, entering through the
    text), `recordsTotal` the 6 parents and `recordsFiltered` the 3 rows kept. Catches SQL Server's refusal kept
    (today's `SchemaError`), and the fusion fed child rows instead of parents."""
    family(mss, FUSION_PARENTS, FUSION_CHILDREN)
    table = by_children(distance='l2', top_k=3, full_text_search=FullTextSearch(partial(label_at, table=parents)))
    for response in await answered(table, mss, request(*NAMES), **nearest(ORIGIN), query_text='kiwi'):
        assert (ids(response), response.recordsTotal, response.recordsFiltered) == ([2, 4, 1], 6, 3)


# -- a query text over a child table: a parent scores as its best child text (PRD-F50, #643) ------------------------


def child_texted(mss: Mss, shape: str) -> tuple[SQLTable, Table]:
    """tests/test_sql_vector_sqlite.py's `child_texted` on SQL Server: #643's rows in ``shape``'s tables, and the table
    over them (under l2 with `top_k` 3, the base filter `team` not `violet`, `in_body` over the child texts' table and
    `child_text` naming it) and its parents' table; the vectors are the parents' own (`OWN`) or child vectors in
    `dtb_test_vec_chunks` (`FUSION_CHILDREN`), beside the texts in `dtb_test_vec_passages` (`ANOTHER`) or among them
    (`SAME`)."""
    own = shape == OWN
    mss.run(CREATE.format(kind='VECTOR(3)') if own else CREATE_UNVECTORED)
    mss.run(CREATE_TEXTS)
    mss.run(CREATE_PASSAGES)
    if own:
        mss.run(INSERT.format(kind='VECTOR(3)'), [*FUSION_STORED, *((*each, None) for each in LEFT_OUT)])
    else:
        mss.run(INSERT_PARENTS, [*FUSION_PARENTS, *LEFT_OUT])
        mss.run(INSERT_TEXTS, [(key, owner, None, vector) for key, owner, vector in FUSION_CHILDREN])
    if shape == ANOTHER:
        mss.run('INSERT INTO dtb_test_vec_passages (id, parent_id, body) VALUES (?, ?, ?)', CHILD_TEXTS)
    else:
        mss.run(INSERT_TEXTS, [(*each, None) for each in CHILD_TEXTS])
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
async def test_a_query_text_over_child_texts_ranks_each_parent_once_by_its_best_child_on_sql_server(
    mss: Mss, shape: str
):
    """#643, PRD-F50 over a child table on SQL Server 2025 (#647): with `child_text`, the text half is the parents with
    a matching child text under the base filter, the scope and the request's column search, each once and scored by its
    best text, fused by parent with the nearest rows: `kiwi` answers `CHILD_FUSED`'s reckoning, 4, 3, 2, through
    `fetch_sync` and `fetch`, `recordsTotal` the 7 parents under the base filter and the scope and `recordsFiltered`
    the 3 kept, with the parents' own vectors, and with child vectors in another table or in the texts' own (the
    vector alone answers 4, 2, 3: asserted first). Catches SQL Server's refusal kept (today's `SchemaError`), and each
    mistake `CHILD_FUSED` reckons (a parent by its worst or first text, repeated per text, `top_k` cut in texts, a tie
    by the text's key, a filter left out of the text half)."""
    table, source = child_texted(mss, shape)
    params = request(*NAMES, column_search=E_TEAMS)
    scope = source.c.id != 8
    for response in await answered(table, mss, params, scope=scope, **nearest(ORIGIN)):
        precondition(ids(response) == [4, 2, 3], f'the vector alone answers {ids(response)}')
    for response in await answered(table, mss, params, scope=scope, **nearest(ORIGIN), query_text='kiwi'):
        assert (ids(response), response.recordsTotal, response.recordsFiltered) == (CHILD_FUSED, 7, 3)


async def test_a_query_text_alone_over_child_texts_ranks_each_parent_once_by_its_best_child_on_sql_server(mss: Mss):
    """PRD-F50 over a child table (#643) alone (#603) on SQL Server 2025, a still-works guard of #647: with
    `child_text` and no query vector, `kiwi` is answered with the parents that have a matching child text under every
    filter, each once by its best text, at most `top_k` (3): 3, 2, 4, `recordsTotal` 7 and `recordsFiltered` 3, as on
    SQLite, through `fetch_sync` and `fetch`. Today's answer, pinned so that SQL Server's new path leaves it as it is.
    Catches a parent ranked by its worst text, repeated per text, the cut taken in texts, and a filter left out."""
    _, source = child_texted(mss, OWN)
    table = SQLTable(
        source,
        COLUMNS,
        base_filter=source.c.team != 'violet',
        full_text_search=words_search(partial(in_body, table=texts), 3),
        child_text=child_text(texts),
    )
    params = request(*NAMES, column_search=E_TEAMS)
    for response in await answered(table, mss, params, scope=source.c.id != 8, query_text='kiwi'):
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
    'CREATE TABLE dtb_test_vec_chunks (id INT PRIMARY KEY, parent_id INT, body VARCHAR(40), written DATETIME2, '
    'embedding VECTOR(3))',
    noted_table('id', with_parent=False),
    'INSERT INTO dtb_test_vec_chunks (id, parent_id, body, written, embedding) VALUES (?, ?, ?, ?, '
    'CAST(CAST(? AS NVARCHAR(MAX)) AS VECTOR(3)))',
    lambda parent, key: parent * 100 + key,
    {},
)
#: Keyed by the parent and a position, which repeats across parents: `unique_key='position'`
POSITIONED = ChildShape(
    'CREATE TABLE dtb_test_vec_chunks (position INT, parent_id INT, body VARCHAR(40), written DATETIME2, '
    'embedding VECTOR(3), PRIMARY KEY (parent_id, position))',
    noted_table('position', with_parent=True),
    'INSERT INTO dtb_test_vec_chunks (position, parent_id, body, written, embedding) VALUES (?, ?, ?, ?, '
    'CAST(CAST(? AS NVARCHAR(MAX)) AS VECTOR(3)))',
    lambda _, key: key,
    {'unique_key': 'position'},
)
CHILD_SHAPES = [
    pytest.param(OWN_KEY, id="the child's key of one column"),
    pytest.param(POSITIONED, id="a position unique among a parent's children"),
]


def noted_family(
    mss: Mss, shape: ChildShape, parent_rows: Sequence[Parent], children: Sequence[Noted], undistanced: object
) -> None:
    """``parent_rows`` in a new `dtb_test_vec_items` and ``children`` in a new `dtb_test_vec_chunks` of ``shape``, each
    `UNDISTANCED` vector stored as ``undistanced``, each time as a `datetime`."""
    mss.run(CREATE_UNVECTORED)
    mss.run(shape.create)
    mss.run(INSERT_PARENTS, parent_rows)
    mss.run(
        shape.insert,
        [
            (
                shape.stored_key(owner, key),
                owner,
                body,
                datetime.fromisoformat(written),
                undistanced if vector == UNDISTANCED else vector,
            )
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
    mss: Mss, distance: Distance
):
    """#602, PRD-D25, PRD-O10 on SQL Server 2025 (#647): a table that declares `distance_column` answers a query vector,
    through `fetch_sync` and `fetch`, with each row's distance under that name, as the declared distance defines it
    (cosine, l2, the negated inner product), nearest first, under a client's order (by label) and on each page of the
    draw. Catches the distance of another metric or sign (SQL Server's `dot` unnegated), and a distance read from
    another row than its own."""
    table = SQLTable(
        vectors,
        COLUMNS,
        base_filter=vectors.c.active == 1,
        vector_search=VectorSearch('embedding', 3, distance=distance, top_k=4, distance_column=DISTANCE),
    )
    stored(mss, NEAR_ROWS)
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
        for response in await answered(table, mss, params, scope=vectors.c.id != 11, **nearest(QUERY)):
            assert [(each['id'], each[DISTANCE]) for each in response.data] == expected, case


@pytest.mark.parametrize('shape', CHILD_SHAPES)
@pytest.mark.parametrize(('distance', 'undistanced'), UNDISTANCED_CASES)
async def test_each_row_carries_its_nearest_usable_childs_columns_and_distance_under_every_order_and_page(
    mss: Mss, shape: ChildShape, distance: Distance, undistanced: list[float] | None
):
    """#602, PRD-D26 on SQL Server 2025 (#647): under child vectors that declare child columns, each row of
    `fetch_sync` and `fetch` carries, in `to_dict()`'s JSON values, its distance and the columns of its nearest usable
    child: a tie on distance by the child's key ascending (2's lower key, stored last), never a child whose vector is
    NULL or a zero vector under cosine (3's, of the lower keys; SQL Server's 1.0), with the child table's own key or a
    position unique among one parent's children (`unique_key`); nearest first, under a client's order, on a page from
    the second row; a parent with no usable child (5) takes no part. Catches SQL Server's refusal kept (today's
    `SchemaError`), a zero vector ranked by SQL Server's 1.0 (parent 5 answered), a child picked by the order it was
    stored or by the highest key, the position joined without its parent, and another row's fields."""
    noted_family(mss, shape, NOTED_PARENTS, NOTED_CHILDREN, undistanced)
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
        for response in await answered(table, mss, params, **nearest(QUERY)):
            assert response.to_dict()['data'] == expected, case


#: The rows of the test below, under cosine to `TOWARD_X`: 1 a zero vector whose label `kiwi` the text half finds, 2
#: at 0, 3 at 1.0 (the distance SQL Server gives a zero vector) and 4 at 2.0, each label a `fig`
ZERO_ROWS: list[Stored] = [
    (1, 'kiwi', 'crimson', True, [0, 0, 0]),
    (2, 'fig 2', 'crimson', True, [1, 0, 0]),
    (3, 'fig 3', 'crimson', True, [0, 1, 0]),
    (4, 'fig 4', 'crimson', True, [-1, 0, 0]),
]
TOWARD_X = [1, 0, 0]
#: The vector alone, `top_k` 3: 2, 3, 4, the zero vector left out (kept at 1.0 it ties 3 and wins by its key). With
#: `kiwi`: the text half is 1 alone, the nearest 2, 3, 4; sums 1/61 for 1 and 2, 2 first by its nearest place, then 3
#: (1/62): 2, 1, 3, 1 with no distance
ZERO_ALONE = [2, 3, 4]
ZERO_FUSED = [(2, 0.0), (1, None), (3, 1.0)]


@pytest.mark.parametrize('shape', ['own column', 'child vectors'])
async def test_a_stored_zero_vector_under_cosine_is_never_nearest_and_its_row_shows_no_distance(mss: Mss, shape: str):
    """PRD-F49, #602, PRD-F50 on SQL Server 2025 (#647): a zero vector has no direction, so under cosine it takes no
    part, though SQL Server's `VECTOR_DISTANCE` gives it 1.0, a number: on the table's own column and as a parent's only
    child vector, the vector alone answers 2, 3, 4 (`top_k` 3), never the zero vector's row, which would tie 3 at 1.0
    and win by its key; with the query text `kiwi`, which finds that row alone, the fused answer is 2, 1, 3, and the
    row the text half found (1) shows its distance as None (and, under child vectors, its nearest child's text as
    None), the others their own (0 and 1.0), through `fetch_sync` and `fetch`. Catches SQL Server's 1.0 taken for the
    zero vector's distance in the draw, in the child draw, or in the statement that reads the row fields (#602)."""
    if shape == 'own column':
        stored(mss, ZERO_ROWS)
        table = SQLTable(
            vectors,
            COLUMNS,
            vector_search=VectorSearch('embedding', 3, top_k=3, distance_column=DISTANCE),
            full_text_search=FullTextSearch(label_at),
        )
        shown: tuple[str, ...] = (DISTANCE,)
    else:
        mss.run(CREATE_UNVECTORED)
        mss.run(CREATE_TEXTS)
        mss.run(INSERT_PARENTS, [(key, label, team, active) for key, label, team, active, _ in ZERO_ROWS])
        mss.run(INSERT_TEXTS, [(10 + key, key, f'near {key}', vector) for key, _, _, _, vector in ZERO_ROWS])
        table = SQLTable(
            parents,
            COLUMNS,
            vector_search=VectorSearch('embedding', 3, top_k=3, distance_column=DISTANCE),
            child_vectors=ChildVectors(texts, 'parent_id', columns=[Column('chunk_text', field='body')]),
            full_text_search=FullTextSearch(partial(label_at, table=parents)),
        )
        shown = (DISTANCE, 'chunk_text')
    for response in await answered(table, mss, request(*NAMES), **nearest(TOWARD_X)):
        assert ids(response) == ZERO_ALONE
    expected = [
        (key, close_to(gap), *(() if len(shown) == 1 else (None if gap is None else f'near {key}',)))
        for key, gap in ZERO_FUSED
    ]
    for response in await answered(table, mss, request(*NAMES), **nearest(TOWARD_X), query_text='kiwi'):
        assert [(each['id'], *(each[name] for name in shown)) for each in response.data] == expected


# -- docs/usage.md's graph data inside a SQL database, as printed (#735) ----------------------------------------------


def people(engine: Mss) -> dict[str, Any]:
    """docs/usage.md's tables for SQL Server, created by its own SQL with `PEOPLE` and `KNOWS` in them, and the names its
    Python defines over them."""
    for name in GRAPH_OWNED:
        engine.run(f'DROP TABLE IF EXISTS {name}')
    for statement in ddl('SQL Server'):
        engine.run(statement)
    engine.run('INSERT INTO dtb_test_graph_person (id, name, age, team) VALUES (?, ?, ?, ?)', PEOPLE)
    engine.run(
        'INSERT INTO dtb_test_graph_knows ($from_id, $to_id, since) VALUES ('
        '(SELECT $node_id FROM dtb_test_graph_person WHERE id = ?), '
        '(SELECT $node_id FROM dtb_test_graph_person WHERE id = ?), ?)',
        KNOWS,
    )
    return declared('SQL Server')


async def test_a_pattern_over_node_and_edge_tables_is_searched_ordered_paged_counted_and_listed(server: Mss):
    """PRD-D11, PRD-F23, PRD-F26, PRD-O3, PRD-O6, PRD-R8 (#735): docs/usage.md's `friends_table`, run as printed over
    SQL Server's node and edge tables (both releases), answers each of `PAIR_CASES` through `fetch_sync` and `fetch`: the page, the search, a
    condition on the edge's own column, "empty", both directions with a person of no age lowest and ties by the pair,
    and the team pane's entries with their totals and counts. Catches a recipe that no longer runs as printed (its SQL,
    its columns' names or types), and a source of SQL text that the library wraps, counts or groups wrongly."""
    recipe = people(server)
    for case, params, pairs, matched in PAIR_CASES:
        for response in await answered(recipe['friends_table'], server, params):
            assert rows(response, 'person_id', 'friend_id') == pairs, case
            assert (response.recordsTotal, response.recordsFiltered) == (5, matched), case
    for response in await answered(recipe['friends_table'], server, request(*FRIEND_NAMES, **PANES)):
        assert panes(response) == PAIR_PANES


async def test_a_person_of_node_tables_known_three_times_is_one_row_only_where_the_select_gives_each_once(server: Mss):
    """PRD-D11 (#735): the trap docs/usage.md states, and its way out as printed. Over the pairs with
    `unique_key='friend_id'`, which is not unique, nothing raises, and the three people somebody knows are counted as 5,
    Cy (3) in three rows; `known_table` counts 3 and shows Cy once, and its pane counts `red` once. Without a key the
    table is refused. Catches a guide whose wrong count is not real, and a `known` that does not give each person
    once."""
    recipe = people(server)
    known = [Column('friend_id'), Column('name'), Column('age'), Column('team', options=True)]
    params = request(*KNOWN_NAMES, **PANES)
    wrong = SQLTable(recipe['friends'], known, unique_key='friend_id')
    for response in await answered(wrong, server, request(*KNOWN_NAMES)):
        assert (response.recordsTotal, rows(response, 'friend_id')) == (5, [(2,), (3,), (3,), (3,), (4,)])
    for response in await answered(recipe['known_table'], server, request(*KNOWN_NAMES)):
        assert (response.recordsTotal, rows(response, 'friend_id')) == (3, [(2,), (3,), (4,)])
    for table, expected in ((wrong, PAIR_PANES), (recipe['known_table'], KNOWN_PANES)):
        for response in await answered(table, server, params):
            assert panes(response) == expected
    assert 'unique_key' in str(raised(lambda: SQLTable(recipe['friends'], known)))


async def test_a_scope_on_the_start_of_a_pattern_of_node_tables_answers_one_persons_friends(server: Mss):
    """PRD-F31 (#735): docs/usage.md's `friends_of` as printed: Ann's (1) friends are Bob and Cy, and the total is
    theirs, 2. Catches a scope that does not reach the select's own column, and a total over every person."""
    recipe = people(server)
    async with AsyncSession(server.async_engine) as session:
        answer = await recipe['friends_of'](request(*FRIEND_NAMES), session, 1)
    assert (answer['recordsTotal'], [row['name'] for row in answer['data']]) == (2, ['Bob', 'Cy'])


async def test_a_node_table_is_served_as_the_ordinary_table_it_is_declared_or_reflected(server: Mss):
    """PRD-A7, PRD-F23, PRD-O6, PRD-R8 (#735): docs/usage.md's `people_table`, and the same table reflected, whose
    `graph_id_...` column SQL Server refuses to read (error 13908), answer the people, a search, an order by age with
    Bob, who has none, lowest, and the team pane, through `fetch_sync` and `fetch`. Catches a page or a list that
    selects a column the table does not declare."""
    recipe = people(server)
    reflected = Table('dtb_test_graph_person', MetaData(), autoload_with=server.engine)
    with Session(server.engine) as session:
        unread = raised(lambda: session.execute(select(reflected)))
    precondition('13908' in str(unread), f'SQL Server reads every reflected column: {unread}')
    columns = [Column('id'), Column('name'), Column('age'), Column('team', options=True)]
    cases = [
        (request(*PERSON_NAMES), [1, 2, 3, 4, 5], 5),
        (request(*PERSON_NAMES, search={'value': 'cy'}), [3], 1),
        (request(*PERSON_NAMES, **by(PERSON_NAMES, 'age', 'asc')), [2, 1, 3, 5, 4], 5),
    ]
    for table in (recipe['people_table'], SQLTable(reflected, columns)):
        for params, expected, matched in cases:
            for response in await answered(table, server, params):
                assert (ids(response), response.recordsTotal, response.recordsFiltered) == (expected, 5, matched)
        for response in await answered(table, server, request(*PERSON_NAMES, **PANES)):
            assert panes(response) == [('blue', 1, 0), ('green', 1, 0), ('red', 2, 1), (None, 1, 0)]


#: Everyone a person reaches over any number of edges, by the shortest path
REACHED = """
    SELECT p.id AS person_id, LAST_VALUE(f.id) WITHIN GROUP (GRAPH PATH) AS friend_id,
      LAST_VALUE(f.name) WITHIN GROUP (GRAPH PATH) AS name, LAST_VALUE(f.team) WITHIN GROUP (GRAPH PATH) AS team
    FROM dtb_test_graph_person AS p, dtb_test_graph_knows FOR PATH AS k, dtb_test_graph_person FOR PATH AS f
    WHERE MATCH(SHORTEST_PATH(p(-(k)->f)+))
"""


async def test_a_path_of_any_length_is_served_and_its_searchpanes_counts_are_refused_by_sql_server(server: Mss):
    """PRD-R8 (#735), the limit docs/databases.md states, pinned as today's result: a table over a `SHORTEST_PATH`
    answers its nine pairs, a search and its option list, and a request for the panes' counts raises SQL Server's own
    error 13957 (a recursive MATCH in a subquery), through `fetch_sync` and `fetch`. Catches a documentation that says
    otherwise: a SQL Server that takes the statement, or a library that no longer sends it, fails here."""
    people(server)
    typed = [column(name, String) for name in ('name', 'team')]
    source = text(REACHED).columns(column('person_id', Integer), column('friend_id', Integer), *typed).subquery()
    names = ('person_id', 'friend_id', 'name', 'team')
    columns = [Column('person_id'), Column('friend_id'), Column('name'), Column('team', options=True)]
    table = SQLTable(source, columns, unique_key=('person_id', 'friend_id'))
    reached = [(1, 2), (1, 3), (1, 4), (2, 3), (2, 4), (3, 3), (3, 4), (4, 3), (4, 4)]
    cy = [(person, friend) for person, friend in reached if friend == 3]
    for params, expected in ((request(*names), reached), (request(*names, search={'value': 'cy'}), cy)):
        for response in await answered(table, server, params):
            assert (rows(response, 'person_id', 'friend_id'), response.recordsTotal) == (expected, 9)
            listed = response.to_dict()['columnControl']['team']
            assert [entry['value'] for entry in listed] == ['blue', 'red', '']
    for error in await refused(table, server, request(*names, **PANES)):
        assert '(13957)' in str(error)
