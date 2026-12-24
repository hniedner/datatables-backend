"""Search by meaning on Oracle Database through the public API (PRD-D25, PRD-D26, PRD-F49, PRD-F50, PRD-C21, PRD-O10,
#602, #646, #691).

Oracle Database 23ai computes the three distances with `VECTOR_DISTANCE(v, q, COSINE | EUCLIDEAN | DOT)` (DOT negated,
as pgvector's `<#>`), so a table on the `oracle` dialect through python-oracledb takes `vector_search`, and with it
`child_vectors`, `full_text_search` and `child_text`; every answer is exact while `max_exact_rows` is unset, and
that holds with an approximate index on the column (an HNSW or an IVF index; the IVF case is the one a plain
`FETCH FIRST` or `FETCH APPROX` in the draw fails, measured by mutation: the HNSW case's draw takes the index either way).
A `max_exact_rows` the table sets lets the HNSW index answer above it (#691): which draw answered is read from the
statements sent (`steps`). A filtered request looks for that index in the catalogue, which shows no distance, so most of
those tests build one of another distance than the declared (`index_that_serves_nothing`): Oracle then runs `FETCH
APPROX` exactly, and a draw's rows are the same on every run, where an HNSW build is random; the tests whose index serves
assert what holds for any sound build.
The vector column is a `VECTOR` of FLOAT32 of the declared dimensions, fixed (`VECTOR(3, FLOAT32)`) or flexible
(`VECTOR(*, *)`, `VECTOR(3, *)`, `VECTOR(*, FLOAT32)`) holding such vectors; the declared SQLAlchemy type is never read
(`LargeBinary` here, `NullType` and a reflected table in one test). Each test creates its tables in raw SQL through
python-oracledb's own cursor, a list bound as a FLOAT32 vector (`array('f')`), an `array.array` as it is (FLOAT64 `'d'`,
INT8 `'b'`). A fixed column cannot hold NaN, infinity or another length (Oracle refuses them when stored: asserted as
a precondition), so a stored vector has no distance only where it is NULL, or a zero vector under cosine (NaN). Every
test runs `fetch_sync` and `fetch` (python-oracledb's thin mode, CI's), each on a session of its own; the expected rows
come from the reference evaluator's `pgvector_distance` over small whole numbers and reuse
tests/test_sql_vector_sqlite.py's rows, reckonings and helpers, where the vectors are the same, and, over random
vectors, Oracle's own distances read in a full scan. A refusal is asserted on what `raised` returns, never with
`pytest.raises`; a setup a test leans on is asserted first with `precondition`.

The leg: DTB_SQL_URL and DTB_SQL_ASYNC_URL naming an Oracle database (`oracle+oracledb://dtb_test:...` and
`oracle+oracledb_async://...`, CI's `oracle` job); on any other leg each test skips, saying so (`NO_ORACLE`), but the
refusal of SQLAlchemy's cx_Oracle dialect, which runs on a stand-in in memory on every leg. The tests own the tables
`dtb_test_vec_items` (and, quoted in lowercase, `"dtb_test_vec_items"`), `dtb_test_vec_keys`, `dtb_test_vec_chunks` and
`dtb_test_vec_passages` in the user's schema, each dropped before each test, the indexes on them, and one test's
private synonyms `dtb_test_vec_items` and `dtb_test_vec_s1` to `dtb_test_vec_s8`, another's `cat`, and two's view `dtb_test_vec_view`
(CREATE SYNONYM and CREATE VIEW, which the image's APP_USER holds). The test of another schema's table needs a second
user, `dtb_test_other`, with the leg user's password (`OTHER_USER_NEEDED`), in whose schema it owns objects of the same
names, dropped before and after it; without that user it fails its precondition, saying what to run. The tests on an HNSW
index need the instance's vector memory, which Oracle Database Free leaves at 0: as SYSDBA, `ALTER SYSTEM SET
vector_memory_size=400M SCOPE=SPFILE`, then restart the instance (`SHUTDOWN IMMEDIATE`, `STARTUP`, `ALTER PLUGGABLE
DATABASE ALL OPEN`), as CI's `oracle` job does before the tests; without it they fail their precondition, saying
so. The IVF case needs none (MEASURED: it builds at `vector_memory_size` 0).

The tests of docs/databases.md's Oracle Text recipe (#694) run the recipe as printed over a `CTXSYS.CONTEXT` index on
a table's text, and need a server with Oracle Text (gvenzl's regular image; its slim one has none): without it they
skip, saying so (`NO_ORACLE_TEXT`), unless DTB_REQUIRE_ORACLE_TEXT=1 (CI's `oracle` job), which makes it a failure.

The tests of docs/usage.md's graph data inside a SQL database (#735) run the guide's blocks as printed
(tests/graph_recipe.py) over the tables `dtb_test_graph_person` and `dtb_test_graph_knows` and the property graph
`dtb_test_graph_people`, which they own too (CREATE PROPERTY GRAPH, which the image's APP_USER holds).
"""

import array
from collections.abc import AsyncIterator
from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from dataclasses import field
from dataclasses import replace
from datetime import datetime
from functools import partial
from itertools import pairwise
import logging
import math
import os
from pathlib import Path
import random
import re
import string
from types import SimpleNamespace
from typing import Any
from typing import cast

import pytest
from sqlalchemy import Column as SQLColumn
from sqlalchemy import DateTime
from sqlalchemy import Engine
from sqlalchemy import Integer
from sqlalchemy import LargeBinary
from sqlalchemy import MetaData
from sqlalchemy import String
from sqlalchemy import Table
from sqlalchemy import create_engine
from sqlalchemy import event
from sqlalchemy import func
from sqlalchemy import select
from sqlalchemy.dialects import registry
from sqlalchemy.dialects.sqlite.pysqlite import SQLiteDialect_pysqlite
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
from datatables_backend import columns as columns_module
from datatables_backend._sqlalchemy import vector as vector_module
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
from .graph_recipe import ddl
from .graph_recipe import declared
from .graph_recipe import panes
from .graph_recipe import rows
from .reference_evaluator import Distance
from .reference_evaluator import pgvector_distance
from .test_sql import ids
from .test_sql_vector import CHILD_WORDS
from .test_sql_vector import FUSED
from .test_sql_vector import FUSION_ROWS
from .test_sql_vector import KIWI_RANKED
from .test_sql_vector import KIWI_SENTENCE
from .test_sql_vector import LATE_WORD
from .test_sql_vector import ORIGIN
from .test_sql_vector import PG_ODD_TEXTS
from .test_sql_vector import REVISIONS
from .test_sql_vector import child_text
from .test_sql_vector import on_a_line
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
from .test_sql_vector_sqlite import DISTANCE
from .test_sql_vector_sqlite import E_TEAMS
from .test_sql_vector_sqlite import FAMILY_CHILDREN
from .test_sql_vector_sqlite import FAMILY_PARENTS
from .test_sql_vector_sqlite import FTS5_TEXTS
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

#: Whether the leg's database is Oracle (CI's `oracle` job)
ORACLE_LEG = bool(SQL_URLS[0]) and make_url(SQL_URLS[0]).get_backend_name() == 'oracle'
#: The reason a test of search by meaning on Oracle does not run elsewhere, said in its skip
NO_ORACLE = (
    'this test needs Oracle Database 23ai or later through python-oracledb (PRD-D25): DTB_SQL_URL names no Oracle '
    'database, so this leg has none to test (PostgreSQL with pgvector has tests/test_sql_vector.py, SQLite with '
    'sqlite-vec tests/test_sql_vector_sqlite.py, DuckDB tests/test_sql_vector_duckdb.py)'
)
#: The tables the tests own, as a DROP names them, each dropped before each test: Oracle holds the unquoted names in
#: capitals, and one test's `dtb_test_vec_items` quoted in lowercase
OWNED = (
    'dtb_test_vec_items',
    '"dtb_test_vec_items"',
    'dtb_test_vec_keys',
    'dtb_test_vec_chunks',
    'dtb_test_vec_passages',
)
#: The private synonym one test creates, `dtb_test_vec_items` naming `dtb_test_vec_chunks`, dropped before each test
SYNONYM = 'dtb_test_vec_items'
#: A chain of private synonyms, one longer than the library follows, from `SYNONYM` to the table, dropped before each test
CHAIN = [SYNONYM, *(f'dtb_test_vec_s{number}' for number in range(1, 9))]
#: A name Oracle gives a PUBLIC synonym (`SYS.USER_CATALOG`'s), which one test gives a private one too, dropped before
#: each test
PUBLIC_NAME = 'cat'
#: The view two tests create over `dtb_test_vec_items`, dropped before each test
VIEW = 'dtb_test_vec_view'
#: The second user, whose schema holds tables of the same names; its name sorts after the leg user's
OTHER_USER = 'dtb_test_other'
OTHER_USER_NEEDED = (
    f"this test needs a second user, with the password of DTB_SQL_URL's: as SYSDBA, ALTER SESSION SET "
    f'CONTAINER=FREEPDB1, CREATE USER {OTHER_USER} IDENTIFIED BY "<the password>" QUOTA UNLIMITED ON users, GRANT '
    f"CREATE SESSION, CREATE TABLE, CREATE VIEW TO {OTHER_USER}, as CI's oracle job does"
)

#: The column types a vector of 3 dimensions is stored in, each answered alike without a change of schema: fixed, and
#: flexible in its dimensions, its format or both
KINDS = ['VECTOR(3, FLOAT32)', 'VECTOR(*, *)', 'VECTOR(3, *)', 'VECTOR(*, FLOAT32)']
#: Every distance the declaration names, each answered on Oracle (inner_product as pgvector's `<#>`, negated)
DISTANCES: list[Distance] = ['cosine', 'l2', 'inner_product']
#: Under each distance, a stored vector with no distance beside NULL, or NULL alone: a zero vector under cosine is NaN;
#: under l2 and the inner product every vector Oracle stores has a distance
UNDISTANCED_CASES = [
    pytest.param('cosine', [0, 0, 0], id='a zero vector under cosine'),
    pytest.param('l2', None, id='NULL alone under l2'),
    pytest.param('inner_product', None, id='NULL alone under inner_product'),
]

CREATE = (
    'CREATE TABLE dtb_test_vec_items (id NUMBER(10) PRIMARY KEY, label VARCHAR2(40), team VARCHAR2(10), '
    'active NUMBER(1), embedding {kind})'
)
INSERT = 'INSERT INTO dtb_test_vec_items (id, label, team, active, embedding) VALUES (:1, :2, :3, :4, :5)'
CREATE_UNVECTORED = (
    'CREATE TABLE dtb_test_vec_items (id NUMBER(10) PRIMARY KEY, label VARCHAR2(40), team VARCHAR2(10), '
    'active NUMBER(1))'
)
INSERT_PARENTS = 'INSERT INTO dtb_test_vec_items (id, label, team, active) VALUES (:1, :2, :3, :4)'


def items(vector_type: TypeEngine[Any] | None = None) -> Table:
    """`dtb_test_vec_items` as the tests declare it: a key, a label, a team, a flag (`NUMBER(1)`, 1 or 0) and the
    vector column `embedding`, declared ``vector_type`` (`LargeBinary` by default; Oracle's type is never read)."""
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
    """A value as the tests store it through python-oracledb: a list as a FLOAT32 vector, a bool as 1 or 0, any other
    value as it is (an `array.array` keeps its format)."""
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, list):
        return array.array('f', [float(each) for each in cast('list[float]', value)])
    return value


@dataclass
class Ora:
    """The leg's sync and async engines on its Oracle database, and every statement either sends with its parameters
    (`sent`)."""

    engine: Engine
    async_engine: AsyncEngine
    sent: list[tuple[str, Any]] = field(default_factory=list)

    def statements(self) -> list[str]:
        """The text of every statement sent."""
        return [statement for statement, _ in self.sent]

    def run(self, statement: str, rows: Sequence[Sequence[object]] | None = None) -> None:
        """``statement`` once, or for each of ``rows`` (`bound`), committed, through python-oracledb's own cursor, so a
        vector is bound in the format the test gives; nothing of it is recorded. Oracle's own error is raised as it
        is."""
        import oracledb  # pyright: ignore[reportMissingImports]  # the containers group

        connection = self.engine.raw_connection()
        try:
            cursor = cast('oracledb.Connection', connection.driver_connection).cursor()
            if rows is None:
                cursor.execute(statement)
            elif rows:
                values = [[bound(each) for each in row] for row in rows]
                vectored = {place for row in values for place, each in enumerate(row) if isinstance(each, array.array)}
                cursor.setinputsizes(
                    *(oracledb.DB_TYPE_VECTOR if place in vectored else None for place in range(len(values[0])))
                )
                cursor.executemany(statement, values)
            connection.commit()
        finally:
            connection.close()

    def rows(self, query: str, **binds: object) -> list[tuple[Any, ...]]:
        """``query``'s rows, run in raw SQL with ``binds`` (a list bound as a FLOAT32 vector)."""
        with self.engine.connect() as connection:
            result = connection.exec_driver_sql(query, {name: bound(value) for name, value in binds.items()})
            return [tuple(each) for each in result]

    def found(self, query: str, **binds: object) -> list[Any]:
        """The first column of ``query``'s rows (`rows`)."""
        return [each[0] for each in self.rows(query, **binds)]


def cleared(ora: Ora) -> None:
    """What the tests own in ``ora``'s schema, dropped."""
    for name in (*CHAIN, PUBLIC_NAME):
        ora.run(f'DROP SYNONYM IF EXISTS {name}')
    ora.run(f'DROP VIEW IF EXISTS {VIEW}')
    for name in (*OWNED, VIEW):  # a table of the view's name is what one test's other schema holds
        ora.run(f'DROP TABLE IF EXISTS {name} PURGE')


@asynccontextmanager
async def connected(urls: Sequence[str]) -> AsyncIterator[Ora]:
    """`Ora` on the sync and the async one of ``urls``, the tables the tests own dropped first."""
    ora = Ora(create_engine(urls[0]), async_engine(urls[1]))
    cleared(ora)

    def record(_conn: object, _cursor: object, statement: str, parameters: Any, _context: object, _many: bool) -> None:
        ora.sent.append((statement, parameters))

    for each in (ora.engine, ora.async_engine.sync_engine):
        event.listen(each, 'before_cursor_execute', record)
    try:
        yield ora
    finally:
        ora.engine.dispose()
        await ora.async_engine.dispose()


@pytest.fixture
async def ora() -> AsyncIterator[Ora]:
    """`Ora` on the leg's Oracle database (`connected`); on any other leg the test skips, saying so (`NO_ORACLE`)."""
    if not ORACLE_LEG:
        pytest.skip(NO_ORACLE)
    async with connected(SQL_URLS) as ora:
        yield ora


@pytest.fixture
async def other(ora: Ora) -> AsyncIterator[Ora]:
    """`ora`'s twin as the second user (`OTHER_USER`), its tables dropped at the end too, as no other test drops them."""
    urls = [make_url(url).set(username=OTHER_USER).render_as_string(hide_password=False) for url in SQL_URLS]
    engine = create_engine(urls[0])
    missing = raised(lambda: engine.connect().close())
    engine.dispose()
    precondition(missing is None, f'{OTHER_USER_NEEDED} ({str(missing).splitlines()[:1]})')
    async with connected(urls) as other:
        yield other
        cleared(other)


def row(key: int, team: str, vector: object, *, active: bool = True, label: str | None = None) -> Stored:
    """A row of `dtb_test_vec_items`, its vector a list (stored as FLOAT32), an `array.array` or None."""
    return key, label or f'item {key}', team, active, vector


def stored(ora: Ora, rows: Sequence[Stored], kind: str = 'VECTOR(3, FLOAT32)') -> None:
    """``rows`` in a new `dtb_test_vec_items` whose vector column is of the type ``kind``."""
    ora.run(CREATE.format(kind=kind))
    ora.run(INSERT, rows)


def searching(**options: Any) -> SQLTable:
    """`vectors` declaring its vector column `embedding` of 3 dimensions with ``options`` (PRD-D25)."""
    return SQLTable(vectors, COLUMNS, vector_search=VectorSearch('embedding', 3, **options))


async def answered(table: SQLTable, ora: Ora, params: DTParams, **keywords: Any) -> list[DTResponse]:
    """The answers of `fetch_sync` and `fetch` to ``params`` with ``keywords``, each on a session of its own."""
    with Session(ora.engine) as session:
        synced = table.fetch_sync(params, session, **keywords)
    async with AsyncSession(ora.async_engine) as async_session:
        fetched = await table.fetch(params, async_session, **keywords)
    return [synced, fetched]


async def refused(table: SQLTable, ora: Ora, params: DTParams, **keywords: Any) -> list[Exception | None]:
    """What `fetch_sync` and `fetch` raise for ``params`` with ``keywords`` (None for an answer)."""
    with Session(ora.engine) as session:
        synced = raised(lambda: table.fetch_sync(params, session, **keywords))
    async with AsyncSession(ora.async_engine) as async_session:
        fetched = await raised_async(lambda: table.fetch(params, async_session, **keywords))
    return [synced, fetched]


async def checked(table: SQLTable, ora: Ora) -> list[object]:
    """What `check_vector_search_sync` and `check_vector_search` return, or what they raise."""
    with Session(ora.engine) as session:
        try:
            synced: object = table.check_vector_search_sync(session)
        except Exception as error:  # the outcome, asserted by the caller
            synced = error
    async with AsyncSession(ora.async_engine) as async_session:
        try:
            fetched: object = await table.check_vector_search(async_session)
        except Exception as error:  # the outcome, asserted by the caller
            fetched = error
    return [synced, fetched]


def named_in(message: str, *names: str) -> list[str]:
    """Those of ``names`` that ``message`` does not hold as a word of its own, in any case (Oracle writes a name it
    reads from its catalogue in capitals)."""
    return [name for name in names if not re.search(rf'(?<![\w.]){re.escape(name)}(?![\w])', message, re.IGNORECASE)]


def condition_of(message: str) -> str:
    """The condition a check's message ends with, after its last `WHERE`."""
    precondition('WHERE ' in message, f'the message names no condition: {message}')
    return message.rsplit('WHERE ', 1)[1].rstrip().removesuffix('.')


def label_at(text: Any) -> tuple[Any, Any]:
    """tests/test_sql_vector_sqlite.py's `instr` over `vectors`, Oracle's `INSTR` alike: a row matches where its label
    holds the text, nearer its start scoring higher, so `FUSED`'s reckoning holds on Oracle too."""
    return instr(text, vectors)


#: `KEPT` in `crimson` and active, and three rows at the query itself, each left out by one filter: 10 by the base
#: filter (inactive), 11 by the scope, 12 by the request's filter (`blue`); as tests/test_sql_vector_sqlite.py's
NEAR_ROWS = [
    *(row(key, 'crimson', vector, label=label_of(key)) for key, vector in KEPT.items()),
    row(10, 'crimson', QUERY, active=False),
    row(11, 'crimson', QUERY),
    row(12, 'blue', QUERY),
]


@pytest.mark.parametrize('kind', KINDS)
@pytest.mark.parametrize('distance', DISTANCES)
async def test_a_query_vector_answers_the_top_k_nearest_rows_under_every_filter_paged_and_ordered_within_them(
    ora: Ora, distance: Distance, kind: str
):
    """PRD-D25, PRD-F49, PRD-O10, PRD-F31 on Oracle (#646): `fetch_sync` and `fetch` with a query vector answer the
    `top_k` (4) rows nearest to it of those the base filter, the scope and the request's filter leave, by the declared
    distance (cosine, l2, and inner_product as pgvector's negated inner product), nearest first and a tie by the key (3
    and 6), whether the column is a fixed `VECTOR(3, FLOAT32)` or flexible; `recordsTotal` is the rows under the base
    filter and the scope (10), `recordsFiltered` the rows kept (4); `start` and `length` walk the draw, and a client's
    order sorts the draw's rows (by label) and then cuts its window. Each filter leaves out a row at the query itself,
    which would rank first or second. Catches Oracle's refusal kept (today's `SchemaError` naming PostgreSQL, SQLite and
    DuckDB), a distance refused or computed as another (DOT's sign), a query vector bound in a format a FLOAT32 column
    refuses (FLOAT64), any filter dropped from the draw or applied after it, a tie broken otherwise, the page cut from
    the whole table, and a client's order that sorts every row the filters leave."""
    table = SQLTable(
        vectors,
        COLUMNS,
        base_filter=vectors.c.active == 1,
        vector_search=VectorSearch('embedding', 3, distance=distance, top_k=4),
    )
    stored(ora, NEAR_ROWS, kind)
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
        for response in await answered(table, ora, params, scope=vectors.c.id != 11, **nearest(QUERY)):
            assert (ids(response), response.recordsTotal, response.recordsFiltered) == (expected, 10, 4), case


@pytest.mark.parametrize('kind', ['VECTOR(3, FLOAT32)', 'VECTOR(*, *)'])
@pytest.mark.parametrize(('distance', 'undistanced'), UNDISTANCED_CASES)
async def test_a_row_without_a_vector_or_a_distance_takes_no_part_and_the_top_k_fills_from_the_usable_rows(
    ora: Ora, distance: Distance, undistanced: list[float] | None, kind: str
):
    """PRD-F49 on Oracle (#646): a row whose vector is NULL, and one whose distance is NaN (a zero vector under cosine),
    take no part, in a fixed and in a flexible column: of ten rows, four usable, `top_k` 3 answers the 3 nearest usable
    rows, a full page though the six without a distance hold the lowest keys, and `top_k` 6 the 4 usable ones, nearest
    first, `recordsFiltered` the rows answered, through `fetch_sync` and `fetch`. Catches a NaN distance kept as a row
    of the answer and counted (Oracle sorts NaN after every number and before NULL, so it fills the draw's places the
    usable rows leave), a NULL vector left in the draw, and rows without a distance dropped after a draw that took
    their places (a short page)."""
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
    stored(ora, rows, kind)
    for top_k in (3, 6):
        expected = nearest_of(usable, distance, top_k)
        table = searching(distance=distance, top_k=top_k)
        for response in await answered(table, ora, request(*NAMES), **nearest(QUERY)):
            assert (ids(response), response.recordsFiltered) == (expected, len(expected)), top_k


async def statements_of_one_request(
    table: SQLTable, ora: Ora, params: DTParams, **keywords: Any
) -> list[tuple[DTResponse, list[tuple[str, Any]]]]:
    """Each answer of `fetch_sync` and `fetch` to ``params``, with the statements that request alone sent: a first
    connection learns the dialect, which is no statement of the request."""
    outcomes: list[tuple[DTResponse, list[tuple[str, Any]]]] = []
    with Session(ora.engine) as session:
        _ = session.connection()
        ora.sent.clear()
        outcomes.append((table.fetch_sync(params, session, **keywords), list(ora.sent)))
    async with AsyncSession(ora.async_engine) as async_session:
        _ = await async_session.connection()
        ora.sent.clear()
        outcomes.append((await table.fetch(params, async_session, **keywords), list(ora.sent)))
    return outcomes


@pytest.mark.parametrize(
    ('options', 'named'),
    [
        pytest.param({'extension_schema': 'extensions'}, ('extension_schema',), id='extension_schema'),
        pytest.param({'vector_type': 'halfvec'}, ('vector_type', 'halfvec'), id="vector_type='halfvec'"),
    ],
)
async def test_a_pgvector_option_raises_on_oracle_before_any_statement_naming_it_and_oracle(
    ora: Ora, options: dict[str, Any], named: tuple[str, ...]
):
    """PRD-D25 on Oracle (#646): `extension_schema` and `vector_type='halfvec'`, pgvector's features, raise
    `SchemaError` naming the option and Oracle before any statement, from `fetch_sync` and `fetch` with a query vector
    and from `check_vector_search_sync` and `check_vector_search`, and the same table answers a request without a query
    vector. Catches an option ignored (a halfvec distance answered in FLOAT32), a refusal left to the database, a
    refusal that names neither the option nor Oracle (today's names PostgreSQL, SQLite and DuckDB), and the declaration
    refused for a request that needs no vector."""
    stored(ora, NEAR_ROWS)
    table = searching(**options)
    outcomes = [*await refused(table, ora, request(*NAMES), **nearest(QUERY)), *await checked(table, ora)]
    for outcome in outcomes:
        assert isinstance(outcome, SchemaError), repr(outcome)
        assert [name for name in (*named, 'Oracle') if name not in str(outcome)] == [], str(outcome)
    assert ora.statements() == []
    for response in await answered(table, ora, request(*NAMES)):
        assert ids(response) == list(range(1, 11))


class CxOracle(SQLiteDialect_pysqlite):
    """SQLite's dialect under the name and driver of SQLAlchemy's cx_Oracle dialect (`oracle+cx_oracle`), so that its
    refusal runs on every leg, in memory, without the cx_Oracle package: a stand-in, as tests/test_sql_vector.py's
    `NoVectors` is. Nothing of it but its name and driver is read before the refusal, and a statement sent fails as the
    missing table."""

    name = 'oracle'
    driver = 'cx_oracle'
    supports_statement_cache = True


registry.register('dtb_cx_oracle.pysqlite', __name__, 'CxOracle')


def test_a_table_on_sqlalchemys_cx_oracle_dialect_is_refused_before_any_statement_naming_python_oracledb():
    """PRD-D25 on Oracle (#646): on SQLAlchemy's cx_Oracle dialect (`CxOracle`, its stand-in) a query vector raises
    `SchemaError` from `fetch_sync`, and the declaration check from `check_vector_search_sync`, before any statement,
    naming python-oracledb, the driver whose native vector bind the draw needs. It runs on every leg. SQLAlchemy has
    no async cx_Oracle dialect, so the async paths are python-oracledb's alone. Catches a query vector sent through
    cx_Oracle (which binds no `array('f')` as a VECTOR), a refusal left to the database (the missing table), and a
    message that does not say which driver to use (today's names PostgreSQL, SQLite and DuckDB)."""
    engine = create_engine('dtb_cx_oracle+pysqlite://')
    sent: list[str] = []
    event.listen(engine, 'before_cursor_execute', lambda *args: sent.append(args[2]))
    try:
        with Session(engine) as session:
            table = searching()
            outcomes = [
                raised(lambda: table.fetch_sync(request(*NAMES), session, **nearest(QUERY))),
                raised(lambda: table.check_vector_search_sync(session)),
            ]
    finally:
        engine.dispose()
    for outcome in outcomes:
        assert isinstance(outcome, SchemaError), repr(outcome)
        assert 'python-oracledb' in str(outcome), str(outcome)
    assert sent == []


#: Oracle's names of the tests' user, of another whose name sorts after `PUBLIC`, and of the tests' table
USER, LATE_USER, ITEMS = 'DTB_TEST', 'SCOTT', 'DTB_TEST_VEC_ITEMS'
#: A synonym in the catalogue: its owner and name, the owner and name of what it names, and its database link
type Synonym = tuple[str, str, str, str, str | None]


def catalogued(
    user: str, columns: Sequence[tuple[str, str, str]], synonyms: Sequence[Synonym], values: Sequence[str] = ()
) -> Engine:
    """SQLite in memory as an Oracle database's catalogue (`stand_in`) for ``user``: `all_tab_columns` holds a column
    `EMBEDDING` for each owner, table and vector type of ``columns``, and `all_synonyms` the ``synonyms``. The user's
    own `dtb_test_vec_items` holds ``values``, each a format and a length, as `FLOAT32:3`."""
    engine = stand_in('oracle')

    def connected(connection: Any, _record: object) -> None:
        connection.create_function('sys_context', 2, lambda *_: user)
        connection.create_function('vector_dimension_format', 1, lambda value: value.split(':')[0])
        connection.create_function('vector_dimension_count', 1, lambda value: int(value.split(':')[1]))
        connection.execute('CREATE TABLE all_tab_columns (owner, table_name, vector_info, column_name, data_type)')
        connection.execute('CREATE TABLE all_synonyms (owner, synonym_name, table_owner, table_name, db_link)')
        connection.execute('CREATE TABLE dtb_test_vec_items (id, embedding)')
        connection.executemany("INSERT INTO all_tab_columns VALUES (?, ?, ?, 'EMBEDDING', 'VECTOR')", columns)
        connection.executemany('INSERT INTO all_synonyms VALUES (?, ?, ?, ?, ?)', synonyms)
        connection.executemany('INSERT INTO dtb_test_vec_items VALUES (1, ?)', [(each,) for each in values])

    event.listen(engine, 'connect', connected)
    return engine


FITTING, OTHER_LENGTH = 'VECTOR(3,FLOAT32,DENSE)', 'VECTOR(4,FLOAT32,DENSE)'
#: The table a synonym rightly names, and one it does not
NAMED: list[tuple[str, str, str]] = [('OWNER', 'NAMED', FITTING), ('OWNER', 'ELSE', OTHER_LENGTH)]


def chain(length: int) -> list[Synonym]:
    """``length`` private synonyms, each naming the next, from the tests' table to `NAMED`'s."""
    names = [ITEMS, *(f'S{place}' for place in range(1, length))]
    steps = pairwise([*((USER, name) for name in names), ('OWNER', 'NAMED')])
    return [(*synonym, *target, None) for synonym, target in steps]


@pytest.mark.parametrize(
    ('user', 'schema', 'synonyms', 'found'),
    [
        *(
            pytest.param(
                user,
                None,
                [('PUBLIC', ITEMS, 'OWNER', 'ELSE', None), (user, ITEMS, 'OWNER', 'NAMED', None)],
                True,
                id=f"{user}'s own before a PUBLIC one",
            )
            for user in (USER, LATE_USER)
        ),
        pytest.param(USER, None, [('PUBLIC', ITEMS, 'OWNER', 'NAMED', None)], True, id='a PUBLIC one'),
        pytest.param(
            USER, 'dtb_test', [('PUBLIC', ITEMS, 'OWNER', 'ELSE', None)], False, id='a PUBLIC one, for a schema'
        ),
        pytest.param(
            USER,
            None,
            [(USER, ITEMS, 'OWNER', 'DROPPED', None), ('PUBLIC', 'DROPPED', 'OWNER', 'ELSE', None)],
            False,
            id='an own one of a dropped table, whose name a PUBLIC one has',
        ),
        pytest.param(USER, None, [('OWNER', ITEMS, 'OWNER', 'ELSE', None)], False, id="another user's"),
        pytest.param(
            USER,
            None,
            [(USER, 'DTB_TEST_VEC_A', 'OWNER', 'ELSE', None), (USER, 'DTB_TEST_VEC_Z', 'OWNER', 'ELSE', None)],
            False,
            id='own ones of other names',
        ),
        pytest.param(USER, None, [(USER, ITEMS, 'OWNER', 'ELSE', 'FAR.AWAY')], False, id='over a database link'),
        pytest.param(USER, None, chain(8), True, id='eight in a row'),
        pytest.param(USER, None, chain(9), False, id='nine in a row'),
    ],
)
def test_the_check_resolves_a_synonym_as_oracle_does(
    user: str, schema: str | None, synonyms: Sequence[Synonym], found: bool
):
    """PRD-D25 on Oracle (#646): the check reads the column of the table a request reads: through the user's own
    synonym of the name, else a PUBLIC one, which a name with a schema never means, through eight in a row at most,
    and through none over a database link, whose catalogue it cannot read. It returns True for the table named, and
    raises `SchemaError` that the table cannot be read where there is none, on a session that finds its engine by the
    table (`binds`). The leg's user may create no PUBLIC synonym, so the catalogue is a stand-in (`catalogued`). Catches
    another object's column checked in place of the table's, a table read through a synonym refused, and a catalogue
    statement sent without the table's engine."""
    source = vectors.to_metadata(MetaData(), schema=cast('Any', schema))
    table = SQLTable(source, COLUMNS, vector_search=VectorSearch('embedding', 3))
    with Session(binds={source: catalogued(user, NAMED, synonyms)}) as session:
        if found:
            assert table.check_vector_search_sync(session) is True
            return
        outcome = raised(lambda: table.check_vector_search_sync(session))
    assert isinstance(outcome, SchemaError), repr(outcome)
    assert 'cannot be read' in str(outcome), str(outcome)


def test_the_check_counts_a_binary_vector_of_the_declared_length_in_a_flexible_column():
    """PRD-D25 on Oracle (#646): Oracle's BINARY vectors have whole bytes of dimensions, so one of 8 beside FLOAT32 ones
    of 8 differs by its format alone, and fails every request that keeps its row: the check counts it (`catalogued`).
    Catches a format compared by its order among the names, where BINARY comes before FLOAT32."""
    table = SQLTable(vectors, COLUMNS, vector_search=VectorSearch('embedding', 8))
    flexible = [(USER, ITEMS, 'VECTOR(*,*,DENSE)')]
    with Session(catalogued(USER, flexible, [], ['FLOAT32:8'])) as session:
        assert table.check_vector_search_sync(session) is True
    with Session(catalogued(USER, flexible, [], ['FLOAT32:8', 'BINARY:8'])) as session:
        outcome = raised(lambda: table.check_vector_search_sync(session))
    assert isinstance(outcome, SchemaError), repr(outcome)
    assert named_in(str(outcome), '1 rows') == [], str(outcome)


@pytest.mark.parametrize(('kept', 'listed'), [(2, 2), (4, 4), (5, 8), (600, 1000)])
def test_the_kept_keys_fill_their_list_to_a_power_of_two_or_oracles_most(kept: int, listed: int):
    """PRD-F50 on Oracle (#646): the rows a query text alone keeps are read through an `IN` list of the next power of
    two, a number that is one already as it is, and from 513 keys on through one of 1,000, Oracle's most (`stand_in`).
    Catches a list twice as long as it need be, and a twelfth length for Oracle to parse."""
    engine = stand_in('oracle')
    vectors.create(engine)
    with engine.begin() as connection:
        connection.execute(vectors.insert(), [{'id': key, 'label': 'kiwi'} for key in range(1, kept + 1)])
    sent: list[str] = []
    event.listen(engine, 'before_cursor_execute', lambda *args: sent.append(args[2]))
    table = SQLTable(vectors, COLUMNS, full_text_search=words_search(label_at, kept))
    with Session(engine) as session:
        response = table.fetch_sync(request(*NAMES, length=1000), session, query_text='kiwi')
    assert ids(response) == list(range(1, kept + 1))
    lists = [found.count('?') for statement in sent for found in re.findall(r' IN \(([?, ]+)\)', statement)]
    assert lists == [listed]


#: Each flexible column type's values that are no FLOAT32 vector of 3 dimensions, as it can hold them
FLEXIBLE_MALFORMED = {
    'VECTOR(*, *)': [
        array.array('d', [1, 0, 0]),
        array.array('b', [1, 0, 0]),
        [1, 0],
        [1, 0, 0, 0],
        array.array('d', [1, 0]),
    ],
    'VECTOR(3, *)': [array.array('d', [1, 0, 0]), array.array('b', [1, 0, 0]), array.array('d', [0, 0, 1])],
    'VECTOR(*, FLOAT32)': [[1, 0], [1, 0, 0, 0], [0, 1]],
}


@pytest.mark.parametrize('kind', KINDS)
async def test_the_check_returns_true_for_a_vector_column_holding_float32_vectors_of_the_declared_dimensions(
    ora: Ora, kind: str
):
    """PRD-D25 on Oracle (#646): `check_vector_search_sync` and `check_vector_search` return True for a table whose
    vector column is `VECTOR(3, FLOAT32)`, or flexible (`VECTOR(*, *)`, `VECTOR(3, *)`, `VECTOR(*, FLOAT32)`) holding
    only FLOAT32 vectors of 3 dimensions, NULL and a zero vector (no distance under cosine, but no data mistake). A fixed
    column cannot hold NaN, infinity or another length, which Oracle refuses when they are stored (asserted first), so
    the check need not count them. Catches Oracle's refusal kept (today's `SchemaError`), a flexible column refused
    for its type alone, and NULL or a zero vector counted as malformed."""
    import oracledb  # pyright: ignore[reportMissingImports]  # the containers group

    stored(ora, [], kind)
    if kind == 'VECTOR(3, FLOAT32)':
        for value in ([math.nan, 1, 0], [math.inf, 1, 0], [1, 0], [1, 0, 0, 0]):
            outcome = raised(lambda value=value: ora.run(INSERT, [row(9, 'blue', value)]))
            precondition(isinstance(outcome, oracledb.DatabaseError), f'Oracle stored {value}: {outcome!r}')
    ora.run(INSERT, [row(1, 'blue', [1, 0, 0]), row(2, 'blue', None), row(3, 'crimson', [0, 0, 0])])
    assert await checked(searching(), ora) == [True, True]


@pytest.mark.parametrize(
    ('create', 'named'),
    [
        pytest.param(CREATE_UNVECTORED, ('embedding',), id='no vector column'),
        pytest.param(CREATE.format(kind='VARCHAR2(100)'), ('embedding', 'VARCHAR2'), id='a VARCHAR2 column'),
        pytest.param(CREATE.format(kind='BLOB'), ('embedding', 'BLOB'), id='a BLOB column, as LargeBinary declares it'),
        pytest.param(CREATE.format(kind='VECTOR(4, FLOAT32)'), ('embedding', '4'), id='VECTOR(4, FLOAT32)'),
        pytest.param(CREATE.format(kind='VECTOR(3, FLOAT64)'), ('embedding', 'FLOAT64'), id='VECTOR(3, FLOAT64)'),
        pytest.param(CREATE.format(kind='VECTOR(3, INT8)'), ('embedding', 'INT8'), id='VECTOR(3, INT8)'),
        pytest.param(
            CREATE.format(kind='VECTOR(3, FLOAT32, SPARSE)'), ('embedding', 'SPARSE'), id='VECTOR(3, FLOAT32, SPARSE)'
        ),
    ],
)
async def test_the_check_reports_a_missing_vector_column_and_one_that_holds_no_dense_float32_vectors_of_its_length(
    ora: Ora, create: str, named: tuple[str, ...]
):
    """PRD-D25 on Oracle (#646): on a table with no row, `check_vector_search_sync` and `check_vector_search` raise
    `SchemaError` naming the vector column where the table lacks it, and naming the column and what is wrong where it is
    no `VECTOR` (`VARCHAR2`, `BLOB`), a `VECTOR` of other dimensions (4), of another format (FLOAT64, INT8: the query
    vector is FLOAT32, and Oracle refuses a distance across formats), or sparse (Oracle computes no distance between a
    sparse and a dense vector); each would fail every request with a query vector. Catches a check that counts malformed
    values alone (no row, no finding), one that reads the declared SQLAlchemy type (`LargeBinary`) instead of Oracle's,
    one that takes any VECTOR, and a message that does not say which column and what it holds."""
    ora.run(create)
    for outcome in await checked(searching(), ora):
        assert isinstance(outcome, SchemaError), repr(outcome)
        assert named_in(str(outcome), *named) == [], str(outcome)


#: Keys no message or log line may name: those of the malformed rows below
MALFORMED_KEYS = range(4201, 4206)


@pytest.mark.parametrize('kind', list(FLEXIBLE_MALFORMED))
async def test_the_check_counts_every_value_a_flexible_column_holds_of_other_dimensions_or_format_and_finds_them(
    ora: Ora, kind: str, caplog: pytest.LogCaptureFixture
):
    """PRD-D25 on Oracle (#646): on a flexible column, `check_vector_search_sync` and `check_vector_search` return True
    for FLOAT32 vectors of 3 dimensions, NULL and a zero vector, and once values of other dimensions or another format
    are added (`FLEXIBLE_MALFORMED`: 5, 3, 3 of them; one of `VECTOR(*, *)`'s both of another length and FLOAT64, so
    counted once), some in rows the base filter leaves out, raise `SchemaError` with their count over the whole table,
    the vector column, and a condition that finds them, the message's end after `WHERE`, which finds exactly those rows
    when run as printed (`VECTOR_DIMENSION_COUNT`, `VECTOR_DIMENSION_FORMAT`); neither the message nor a log line names
    a key. Catches a check that reads the column's type alone (a flexible column passes whatever it holds), a sample
    read instead of the table, the count taken under the base filter, a value with both faults counted twice, a
    condition that finds other rows or none, and a key named."""
    caplog.set_level(logging.DEBUG, logger='datatables_backend')
    clean = [row(1, 'blue', [1, 0, 0]), row(2, 'blue', None), row(3, 'crimson', [0, 0, 0])]
    stored(ora, clean, kind)
    table = SQLTable(vectors, COLUMNS, base_filter=vectors.c.active == 1, vector_search=VectorSearch('embedding', 3))
    clean_outcomes = await checked(table, ora)
    assert clean_outcomes == [True, True], repr(clean_outcomes)
    malformed = FLEXIBLE_MALFORMED[kind]
    keys = list(MALFORMED_KEYS)[: len(malformed)]
    ora.run(
        INSERT,
        [row(key, 'crimson', value, active=key % 2 == 0) for key, value in zip(keys, malformed, strict=True)],
    )
    for outcome in await checked(table, ora):
        assert isinstance(outcome, SchemaError), repr(outcome)
        message = str(outcome)
        assert re.search(rf'(?<![\d.]){len(malformed)}(?![\d.])', message), message
        assert named_in(message, 'embedding') == [], message
        assert [key for key in MALFORMED_KEYS if str(key) in message] == [], message
        query = f'SELECT id FROM dtb_test_vec_items WHERE {condition_of(message)} ORDER BY id'  # noqa: S608  # the library's own condition
        assert ora.found(query) == keys, message
    assert [key for key in MALFORMED_KEYS if str(key) in logged_by_library(caplog)] == []


@pytest.mark.parametrize(
    'value',
    [
        pytest.param(array.array('d', [1, 0, 0]), id='a FLOAT64 vector'),
        pytest.param(array.array('b', [1, 0, 0]), id='an INT8 vector'),
        pytest.param([1, 0], id='a vector of 2 dimensions'),
    ],
)
async def test_a_stored_vector_of_another_format_or_length_raises_the_databases_error_where_kept(
    ora: Ora, value: object
):
    """PRD-F49 on Oracle (#646): in a `VECTOR(*, *)` column, a FLOAT64 or INT8 vector, or one of another length than
    the declared dimensions, is the app's data mistake: a request whose filters keep its row raises the database's own
    error, unwrapped (SQLAlchemy's `DBAPIError` over python-oracledb's), from `fetch_sync` and `fetch`, and one whose
    filters leave it out is answered. Catches the row dropped (which hides the mistake), the error wrapped in one of the
    library's (`SchemaError`) or answered with an error code, and a request refused for a row its filters leave out."""
    import oracledb  # pyright: ignore[reportMissingImports]  # the containers group

    stored(ora, [row(1, 'blue', [1, 0, 0]), row(2, 'blue', [4, 2, 0]), row(3, 'crimson', value)], 'VECTOR(*, *)')
    table = searching()
    for error in await refused(table, ora, request(*NAMES, column_search=CRIMSON), **nearest(QUERY)):
        assert isinstance(error, DBAPIError), repr(error)
        assert isinstance(error.orig, oracledb.DatabaseError), repr(error.orig)
    blue = request(*NAMES, column_search={'team': {'value': 'blue'}})
    for response in await answered(table, ora, blue, **nearest(QUERY)):
        assert ids(response) == nearest_of({1: [1, 0, 0], 2: [4, 2, 0]}, 'cosine', 2)


#: `dtb_test_vec_items` created with its names quoted in lowercase, which Oracle keeps as written, and its one row
QUOTED_LOWERCASE = (
    'CREATE TABLE "dtb_test_vec_items" ("id" NUMBER(10) PRIMARY KEY, "label" VARCHAR2(40), "team" VARCHAR2(10), '
    '"embedding" VECTOR(3, FLOAT32))',
    'INSERT INTO "dtb_test_vec_items" ("id", "label", "team", "embedding") VALUES (:1, :2, :3, :4)',
)


@pytest.mark.parametrize('shape', ['quoted in lowercase', "under its owner's schema"])
async def test_the_check_finds_the_vector_column_where_a_request_does(ora: Ora, shape: str):
    """PRD-D25 on Oracle (#646): `check_vector_search_sync` and `check_vector_search` read the vector column of the
    table a request reads, as Oracle resolves the names: a table and columns quoted in lowercase (declared with
    `quote=True`), which Oracle keeps as written, beside the unquoted names every other test reads (kept in capitals),
    and the table declared under its owner's schema (the leg's user, `dtb_test`, lowercase as an app writes it), each
    answered by a request, check True. Catches a check that looks the names up in the catalogue in one case only (in
    capitals, or as declared), or in the user's own tables alone when a schema is declared."""
    quoted = shape == 'quoted in lowercase'
    create, insert = QUOTED_LOWERCASE if quoted else (CREATE.format(kind='VECTOR(3, FLOAT32)'), INSERT)
    ora.run(create)
    ora.run(insert, [(1, 'item 1', 'blue', [1, 0, 0])] if quoted else [row(1, 'blue', [1, 0, 0])])
    owner = None if quoted else cast('str', make_url(SQL_URLS[0]).username).lower()
    source = Table(
        'dtb_test_vec_items',
        MetaData(),
        SQLColumn('id', Integer, primary_key=True, autoincrement=False, quote=quoted),
        SQLColumn('label', String(40), quote=quoted),
        SQLColumn('team', String(10), quote=quoted),
        SQLColumn('embedding', LargeBinary, quote=quoted),
        schema=owner,
        quote=quoted,
    )
    table = SQLTable(source, COLUMNS, vector_search=VectorSearch('embedding', 3))
    for response in await answered(table, ora, request(*NAMES), **nearest(QUERY)):
        precondition(ids(response) == [1], f'answered {ids(response)}')
    assert await checked(table, ora) == [True, True]


@pytest.mark.parametrize(
    ('kind', 'named'),
    [
        pytest.param('VECTOR(*, *)', None, id='a flexible column holding fitting vectors'),
        pytest.param('VECTOR(4, FLOAT32)', '4', id='a VECTOR(4, FLOAT32) column'),
    ],
)
async def test_the_check_follows_a_private_synonym_to_the_table_a_request_reads(ora: Ora, kind: str, named: str | None):
    """PRD-D25 on Oracle (#646): where the table's name is a private synonym in the user's schema
    (`dtb_test_vec_items` for `dtb_test_vec_chunks`), which a request reads through, `check_vector_search_sync` and
    `check_vector_search` read the vector column of the table it names: a flexible column holding a fitting vector
    returns True, its values counted through the synonym, and a `VECTOR(4, FLOAT32)` column raises `SchemaError` naming
    its dimensions. Catches a check that looks the name up among the tables alone, which finds no column and raises
    that the table has none, so an app that checks at start-up fails to start though its requests are answered."""
    ora.run(CREATE.format(kind=kind).replace('dtb_test_vec_items', 'dtb_test_vec_chunks'))
    ora.run(f'CREATE SYNONYM {SYNONYM} FOR dtb_test_vec_chunks')
    if named is None:
        ora.run(INSERT, [row(1, 'blue', [1, 0, 0])])
        for response in await answered(searching(), ora, request(*NAMES), **nearest(QUERY)):
            precondition(ids(response) == [1], f'answered {ids(response)} through the synonym')
    outcomes = await checked(searching(), ora)
    if named is None:
        assert outcomes == [True, True], repr(outcomes)
        return
    for outcome in outcomes:
        assert isinstance(outcome, SchemaError), repr(outcome)
        assert 'cannot be read' not in str(outcome), str(outcome)
        assert named_in(str(outcome), 'embedding', named) == [], str(outcome)


async def test_the_check_reads_the_users_own_synonym_before_the_public_one_of_its_name(ora: Ora):
    """PRD-D25 on Oracle (#646): a private synonym `cat` for a table with a fitting vector column, beside the PUBLIC
    one Oracle gives that name, is what a request reads (asserted first), and `check_vector_search_sync` and
    `check_vector_search` return True. Catches the PUBLIC one's object checked, which has no such column."""
    named = "SELECT owner FROM all_synonyms WHERE synonym_name = 'CAT'"
    precondition(ora.found(named) == ['PUBLIC'], f'CAT is a synonym of {ora.found(named)}')
    ora.run(CREATE.format(kind='VECTOR(3, FLOAT32)').replace('dtb_test_vec_items', 'dtb_test_vec_chunks'))
    ora.run(f'CREATE SYNONYM {PUBLIC_NAME} FOR dtb_test_vec_chunks')
    ora.run(INSERT.replace('dtb_test_vec_items', 'dtb_test_vec_chunks'), [row(1, 'blue', [1, 0, 0])])
    source = vectors.to_metadata(MetaData(), name=PUBLIC_NAME)
    table = SQLTable(source, COLUMNS, vector_search=VectorSearch('embedding', 3))
    try:
        for response in await answered(table, ora, request(*NAMES), **nearest(QUERY)):
            precondition(ids(response) == [1], f'answered {ids(response)} through the synonym')
        outcomes = await checked(table, ora)
    finally:
        ora.run(f'DROP SYNONYM IF EXISTS {PUBLIC_NAME}')
    assert outcomes == [True, True], repr(outcomes)


async def test_the_checks_condition_names_the_stored_column_quoted_where_its_key_differs(ora: Ora):
    """PRD-D25 on Oracle (#646): the condition the check's message gives runs as printed where the vector column is
    declared under another key (`key='embedding'`) over a stored name that needs quoting (`"my embedding"`), in a
    flexible column, and finds the malformed row alone. Catches a condition written with the declared key, which Oracle
    cannot find, or with the name unquoted, which it cannot parse."""
    ora.run(
        'CREATE TABLE dtb_test_vec_items (id NUMBER(10) PRIMARY KEY, label VARCHAR2(40), team VARCHAR2(10), '
        '"my embedding" VECTOR(*, *))'
    )
    ora.run(
        'INSERT INTO dtb_test_vec_items (id, label, team, "my embedding") VALUES (:1, :2, :3, :4)',
        [(1, 'a', 'blue', [1, 0, 0]), (2, 'b', 'blue', [1, 0])],
    )
    keyed = Table(
        'dtb_test_vec_items',
        MetaData(),
        SQLColumn('id', Integer, primary_key=True, autoincrement=False),
        SQLColumn('label', String(40)),
        SQLColumn('team', String(10)),
        SQLColumn('my embedding', LargeBinary, key='embedding'),
    )
    for outcome in await checked(SQLTable(keyed, COLUMNS, vector_search=VectorSearch('embedding', 3)), ora):
        assert isinstance(outcome, SchemaError), repr(outcome)
        query = f'SELECT id FROM dtb_test_vec_items WHERE {condition_of(str(outcome))} ORDER BY id'  # noqa: S608  # the library's own condition
        assert ora.found(query) == [2], str(outcome)


# -- the bound query vector, at every size (PRD-F49) ------------------------------------------------------------------

#: The 3 rows of `runs_of_zeros` nearest to a vector of ones, by their runs of zeros, in no order of the keys
RUNS_NEAREST = [3, 6, 1]


def runs_of_zeros(ora: Ora, dimensions: int) -> list[float]:
    """8 rows in a new `dtb_test_vec_items` whose column is `VECTOR(dimensions, FLOAT32)`: each a vector of ones with
    a run of zeros as long as its place in no order of the keys, so the cosine distance to a vector of ones grows with
    the run (`RUNS_NEAREST` first); and that vector of ones."""
    ora.run(CREATE.format(kind=f'VECTOR({dimensions}, FLOAT32)'))
    zeros = {key: ((37 * key) % 11 + 1) * (dimensions // 16) for key in range(1, 9)}
    ora.run(
        INSERT,
        [row(key, 'crimson', [0.0] * zeros[key] + [1.0] * (dimensions - zeros[key])) for key in range(1, 9)],
    )
    precondition(sorted(zeros, key=zeros.__getitem__)[:3] == RUNS_NEAREST, f'the runs of zeros are {zeros}')
    return [1.0] * dimensions


@pytest.mark.parametrize('dimensions', [768, 3072, 16_000])
async def test_the_query_vector_is_bound_as_a_native_float32_vector_at_every_size(ora: Ora, dimensions: int):
    """PRD-F49, PRD-D25 on Oracle (#646): at 768 dimensions, at 3,072 (whose text, over 32,767 bytes, Oracle refuses
    as a bound VARCHAR2 or CLOB: ORA-01460) and at 16,000 (the most `VectorSearch` takes; Oracle stores up to 65,535),
    `fetch_sync` and `fetch` answer the 3 rows of 8 nearest to a vector of ones under cosine (each row a vector of ones
    with a run of zeros, whose length orders the rows in no order of the keys: 3, 6, 1), and each request binds the
    query vector as one `array('f')` of its dimensions; no statement is as long as the vector's text. Catches the
    vector rendered into the SQL, bound as JSON text (refused from 3,072 dimensions), or bound as FLOAT64 (which a
    FLOAT32 column refuses)."""
    ones = runs_of_zeros(ora, dimensions)
    table = SQLTable(vectors, COLUMNS, vector_search=VectorSearch('embedding', dimensions, top_k=3))
    for response, sent in await statements_of_one_request(table, ora, request(*NAMES), **nearest(ones)):
        assert ids(response) == RUNS_NEAREST
        natives = {
            (value.typecode, len(value))
            for _, parameters in sent
            for value in cast('Mapping[str, object]', parameters or {}).values()
            if isinstance(value, array.array)
        }
        assert natives == {('f', dimensions)}, natives
        assert [len(statement) for statement, _ in sent if len(statement) >= dimensions] == []


@pytest.mark.parametrize(
    'declared',
    [
        pytest.param(lambda _: items(NullType()), id='NullType, as SQLAlchemy 2.0 reflects a VECTOR'),
        pytest.param(lambda _: items(String(10)), id='a String'),
        pytest.param(
            lambda engine: Table('dtb_test_vec_items', MetaData(), autoload_with=engine),
            id='the table reflected by the SQLAlchemy that runs',
        ),
    ],
)
async def test_the_vector_columns_declared_type_is_never_read(ora: Ora, declared: Callable[[Engine], Table]):
    """PRD-D25, PRD-F49 on Oracle (#646): the vector column is Oracle's `VECTOR` whatever SQLAlchemy type declares it,
    so a table declaring it `NullType` (SQLAlchemy 2.0's reflection of a VECTOR, with a warning), a `String`, or
    reflected by the SQLAlchemy that runs (2.1's `oracle.VECTOR`) answers the 3 nearest of `runs_of_zeros`' rows at
    3,072 dimensions through `fetch_sync` and `fetch`. Catches a draw that binds the query vector through the column's
    declared type (a `String` sends it as text, which Oracle refuses over 32,767 bytes; `NullType` leaves it to the
    driver), or reads the type to decide the database."""
    ones = runs_of_zeros(ora, 3072)
    source = declared(ora.engine)
    table = SQLTable(source, COLUMNS, vector_search=VectorSearch('embedding', 3072, top_k=3))
    for response in await answered(table, ora, request(*NAMES), **nearest(ones)):
        assert ids(response) == RUNS_NEAREST


# -- exact with an approximate index on the column (PRD-C21) ----------------------------------------------------------

#: The rows of the index test: 2,500 parents, each with 2 child vectors of 32 dimensions drawn from a seeded normal;
#: an index built with a sparse graph (HNSW) or probing few partitions (IVF) at Oracle's default accuracy for it, 95,
#: misses about half of the 100 nearest. The same rows, inserted in the same order, build one of several graphs from
#: one run to the next, so the index is chosen by its draw over many builds (MEASURED on Oracle Database Free 23.26.4,
#: the rows inserted in a shuffled order, each draw through the index: HNSW kept 23 to 66 of the 100 in 300 builds,
#: IVF 28 to 62 in 100). A graph of 2 neighbours is too sparse: in 6 of 40 such builds Oracle's draw, through a `VECTOR
#: INDEX HNSW SCAN`, used the index twice, computed the distance to every row and answered the exact 100, which failed
#: the test's precondition in some runs and not in others.
INDEXED_DIMENSIONS = 32
INDEXED_PARENTS = 2500
INDEXES = [
    pytest.param(
        'ORGANIZATION INMEMORY NEIGHBOR GRAPH DISTANCE COSINE WITH TARGET ACCURACY 95 '
        'PARAMETERS (TYPE HNSW, NEIGHBORS 4, EFCONSTRUCTION 4)',
        id='an HNSW index (needs vector_memory_size)',
    ),
    pytest.param(
        'ORGANIZATION NEIGHBOR PARTITIONS DISTANCE COSINE WITH TARGET ACCURACY 95 '
        'PARAMETERS (TYPE IVF, NEIGHBOR PARTITIONS 100)',
        id='an IVF index',
    ),
]
#: The child table of the index test: a key, its parent, a text and a vector of 32 dimensions
indexed_chunks = Table(
    'dtb_test_vec_chunks',
    MetaData(),
    SQLColumn('id', Integer, primary_key=True, autoincrement=False),
    SQLColumn('parent_id', Integer),
    SQLColumn('body', String(40)),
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
CREATE_INDEXED_CHUNKS = (
    'CREATE TABLE dtb_test_vec_chunks (id NUMBER(10) PRIMARY KEY, parent_id NUMBER(10), body VARCHAR2(40), '
    f'embedding VECTOR({INDEXED_DIMENSIONS}, FLOAT32))'
)


def vector_index(ora: Ora, on: str, index: str, suffix: str = 'index') -> None:
    """A vector index ``index`` on ``on``, a table and its column, named by the table, unquoted, and ``suffix``. On an instance without vector
    memory an HNSW index cannot be built: the precondition says what to set. A `LOCAL` one needs its table partitioned,
    which it is first."""
    name = on.split(maxsplit=1)[0].strip('"')
    if index.endswith('LOCAL'):
        ora.run(f'ALTER TABLE {name} MODIFY PARTITION BY HASH (id) PARTITIONS 2')
    built = raised(lambda: ora.run(f'CREATE VECTOR INDEX {name}_{suffix} ON {on} {index}'))
    precondition(
        built is None,
        f'the index cannot be built ({str(built).splitlines()[:1]}); an HNSW index needs the vector memory: as SYSDBA, ALTER SYSTEM SET '
        'vector_memory_size=400M SCOPE=SPFILE, then restart the instance',
    )


def indexed(ora: Ora, index: str) -> list[float]:
    """`INDEXED_PARENTS` parents and their child vectors in new tables, the child vectors under ``index``; the query
    vector, drawn from the same seeded normal."""
    generator = random.Random(646)  # noqa: S311  # seeded test data, no secret
    ora.run(CREATE_UNVECTORED)
    ora.run(CREATE_INDEXED_CHUNKS)
    ora.run(INSERT_PARENTS, [(key, f'item {key}', 'crimson', True) for key in range(1, INDEXED_PARENTS + 1)])
    ora.run(
        'INSERT INTO dtb_test_vec_chunks (id, parent_id, body, embedding) VALUES (:1, :2, :3, :4)',
        [
            (key, (key + 1) // 2, f'chunk {key}', [generator.gauss(0, 1) for _ in range(INDEXED_DIMENSIONS)])
            for key in range(1, 2 * INDEXED_PARENTS + 1)
        ],
    )
    vector_index(ora, 'dtb_test_vec_chunks (embedding)', index)
    return [generator.gauss(0, 1) for _ in range(INDEXED_DIMENSIONS)]


@pytest.mark.parametrize('index', INDEXES)
async def test_every_distance_ordered_statement_is_exact_with_an_approximate_index_on_the_column(ora: Ora, index: str):
    """PRD-C21, PRD-D26, #602 on Oracle (#646): with an HNSW or an IVF index on the vector column, which Oracle's plain
    `FETCH FIRST` over the distance takes (asserted first: the index's own draw, `FETCH APPROX FIRST`, misses rows of
    the exact 100 nearest), `fetch_sync` and `fetch` answer each draw exact, reckoned from Oracle's own distances read
    in a full scan: the 100 child rows nearest to the query vector over their own column (`top_k` 100, each with its
    distance), and the 100 parents of child vectors ranked by their nearest child (a tie by the parent's key), each
    with its nearest child's text and distance (#602's columns). Catches any distance-ordered statement written so that
    Oracle can serve it from the index (`ORDER BY` the distance alone under `FETCH FIRST`, or `FETCH APPROX`): the own
    draw, the child draw, or the nearest child's columns."""
    query = indexed(ora, index)
    gaps = {
        key: (owner, gap)
        for key, owner, gap in ora.rows(
            'SELECT id, parent_id, VECTOR_DISTANCE(embedding, :q, COSINE) FROM dtb_test_vec_chunks', q=query
        )
    }
    own = sorted(gaps, key=lambda key: (gaps[key][1], key))[:100]
    approximate = ora.found(
        'SELECT id FROM dtb_test_vec_chunks ORDER BY VECTOR_DISTANCE(embedding, :q, COSINE) '
        'FETCH APPROX FIRST 100 ROWS ONLY',
        q=query,
    )
    precondition(set(approximate) != set(own), 'the index finds the exact 100 nearest: it would catch no mistake')
    nearest_child: dict[int, tuple[float, int]] = {}
    for key, (owner, gap) in gaps.items():
        nearest_child[owner] = min((gap, key), nearest_child.get(owner, (gap, key)))
    by_parent = sorted(nearest_child, key=lambda owner: (nearest_child[owner][0], owner))[:100]
    own_table = SQLTable(
        indexed_chunks,
        [Column('id'), Column('body')],
        vector_search=VectorSearch('embedding', INDEXED_DIMENSIONS, top_k=100, distance_column=DISTANCE),
    )
    child_table = SQLTable(
        parents,
        COLUMNS,
        vector_search=VectorSearch('embedding', INDEXED_DIMENSIONS, top_k=100, distance_column=DISTANCE),
        child_vectors=ChildVectors(indexed_chunks, 'parent_id', columns=[Column('chunk_text', field='body')]),
    )
    every = request('id', 'body', length=100)
    for response in await answered(own_table, ora, every, **nearest(query)):
        assert [(each['id'], each[DISTANCE]) for each in response.data] == [
            (key, close_to(gaps[key][1])) for key in own
        ]
    for response in await answered(child_table, ora, request(*NAMES, length=100), **nearest(query)):
        assert [(each['id'], each['chunk_text'], each[DISTANCE]) for each in response.data] == [
            (owner, f'chunk {nearest_child[owner][1]}', close_to(nearest_child[owner][0])) for owner in by_parent
        ]


# -- an explicit max_exact_rows: above it the HNSW index answers (PRD-C21, #691) ---------------------------------------

#: An HNSW index and an IVF one at Oracle's defaults, the distance to be named
HNSW = 'ORGANIZATION INMEMORY NEIGHBOR GRAPH DISTANCE {} WITH TARGET ACCURACY 95'
IVF = 'ORGANIZATION NEIGHBOR PARTITIONS DISTANCE {} WITH TARGET ACCURACY 95'
#: The vector column of `dtb_test_vec_items`, as an index names it
EMBEDDING = 'dtb_test_vec_items (embedding)'
#: A statement's row limit, `FETCH EXACT`, `FETCH APPROX` or plain: the kind, and the number, written or bound
_LIMIT = re.compile(r'FETCH (?:(EXACT|APPROX) )?FIRST :?(\w+) ROWS ONLY', re.IGNORECASE)
#: A view of Oracle's catalogue
_CATALOGUE = re.compile(r'\ball_[a-z_]+', re.IGNORECASE)
#: What a filtered request does above a bound of 5: a probe that `top_k` rows of the 1,000 survive, one they do not,
#: and none, where the catalogue shows no unique key or no HNSW index to take
PROBED = ['count 6', 'catalogue', 'approx 1000']
MISSED = [*PROBED, 'exact']
UNPROBED = ['count 6', 'catalogue', 'exact']


def steps(sent: Sequence[tuple[str, Any]]) -> list[str]:
    """What a request did to draw its keys, in order: `count N` for a count cut at N rows; for a statement over a
    distance, `approx N` for the N rows of a `FETCH APPROX`, which a vector index can serve, `exact` for a `FETCH
    EXACT`, and `fields` for one that cuts nothing (the row fields' of #602); `catalogue` for one or more statements in
    a row that read Oracle's catalogue. The total and the page are left out."""
    taken: list[str] = []
    for statement, parameters in sent:
        cuts = {(kind or '').upper(): (parameters or {}).get(most, most) for kind, most in _LIMIT.findall(statement)}
        if 'VECTOR_DISTANCE' in statement:
            taken.append(f'approx {cuts["APPROX"]}' if 'APPROX' in cuts else 'exact' if 'EXACT' in cuts else 'fields')
        elif _CATALOGUE.search(statement):
            taken += [] if taken[-1:] == ['catalogue'] else ['catalogue']
        elif COUNT.search(statement) and cuts:
            taken.append(f'count {cuts[""]}')
    return taken


def warned(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    """The library's records of level WARNING and above."""
    return [each for each in caplog.records if each.name == 'datatables_backend' and each.levelno >= logging.WARNING]


def index_that_serves_nothing(ora: Ora, on: str = EMBEDDING) -> None:
    """A valid HNSW index on ``on`` under cosine, for a table that declares l2: the catalogue shows it as it shows one
    that serves, and Oracle runs `FETCH APPROX` as a full scan, exactly."""
    vector_index(ora, on, HNSW.format('COSINE'))


def lined(ora: Ora, count: int, crimson: Callable[[int], bool]) -> None:
    """tests/test_sql_vector.py's `on_a_line` in a new `dtb_test_vec_items` without a vector index: under l2 from the
    origin a row's key is its rank and its distance."""
    stored(ora, [row(each['id'], each['team'], each['v']) for each in on_a_line(count, crimson)])


@pytest.mark.parametrize(
    'keywords', [{}, {'scope': vectors.c.team == 'crimson'}], ids=['no filter', 'a filter of the scope']
)
async def test_an_unset_max_exact_rows_answers_exactly_at_every_size_and_asks_nothing_first(
    ora: Ora, monkeypatch: pytest.MonkeyPatch, keywords: dict[str, Any]
):
    """PRD-C21 on Oracle (#646, #691): a table that leaves `max_exact_rows` unset sends the total, one `FETCH EXACT`
    draw and the page, with 200 rows over what `None` means on PostgreSQL (lowered to 5 here), filtered or not. Catches
    PostgreSQL's meaning of `None` brought to Oracle: a count, a catalogue query or an approximate draw no one asked
    for."""
    monkeypatch.setattr(columns_module, 'DEFAULT_MAX_EXACT_ROWS', 5)
    lined(ora, 200, lambda key: key > 100)
    expected = [101, 102, 103] if keywords else [1, 2, 3]
    table = searching(distance='l2', top_k=3)
    for response, sent in await statements_of_one_request(table, ora, request(*NAMES), **keywords, **nearest(ORIGIN)):
        assert ids(response) == expected
        assert (steps(sent), len(sent)) == (['exact'], 3), sent


@pytest.mark.parametrize(
    ('matching', 'taken'),
    [
        pytest.param(4, ['count 6', 'exact'], id='below the bound'),
        pytest.param(5, ['count 6', 'exact'], id='at the bound'),
        pytest.param(6, ['count 6', 'approx 3'], id='one row more'),
    ],
)
async def test_above_an_explicit_bound_the_index_answers_an_unfiltered_request_in_the_exact_order(
    ora: Ora, caplog: pytest.LogCaptureFixture, matching: int, taken: list[str]
):
    """PRD-C21, PRD-O10 on Oracle (#691): with `max_exact_rows` 5, the rows that have a vector are counted up to 6: 4 and 5
    (beside one without a vector) are answered by `FETCH EXACT`, 6 by `FETCH APPROX FIRST` of `top_k` (3) rows, in four
    statements (total, count, draw, page) and with nothing logged; both answers are ordered by the distance and then
    the key (2 and 3 tie, and 3 is stored first). Catches the bound with no effect, the bound off by one, a row without
    a vector counted, the draw's rows shown as the index returns them, and a WARNING at request time that the
    column has no index."""
    places = {3: 1, 2: 1, 1: 2, 4: 7, 5: 8, 6: 9}
    held = [row(key, 'crimson', [place, 0, 0]) for key, place in list(places.items())[:matching]]
    stored(ora, [*held, row(7, 'crimson', None)])
    table = searching(distance='l2', top_k=3, max_exact_rows=5)
    for response, sent in await statements_of_one_request(table, ora, request(*NAMES), **nearest(ORIGIN)):
        assert (ids(response), response.recordsTotal, response.recordsFiltered) == ([2, 3, 1], matching + 1, 3)
        assert (steps(sent), len(sent)) == (taken, 4), sent
    assert warned(caplog) == []


@pytest.mark.parametrize(
    ('blue', 'taken'),
    [
        pytest.param(0, ['count 4', 'approx 3', 'exact'], id='no filter'),
        pytest.param(20, ['count 4', 'catalogue', 'approx 1000', 'exact'], id='a filter'),
    ],
)
async def test_an_approximate_draw_of_fewer_than_top_k_usable_rows_is_drawn_again_exactly(
    ora: Ora, caplog: pytest.LogCaptureFixture, blue: int, taken: list[str]
):
    """PRD-C21, PRD-F49 on Oracle (#691): two usable `crimson` rows and five zero vectors, whose cosine distance is NaN,
    above a bound of 3: `FETCH APPROX` gives 3 rows, or the probe 7 survivors, of which 2 are usable, fewer than
    `top_k` (3), so `FETCH EXACT` answers, with those 2 and no WARNING. Catches an index's short answer kept (a graph
    can miss rows that a usable one would fill), a row whose distance is NaN counted as found, and one shown."""
    usable = {1: [1, 0, 0], 2: [4, 2, 0]}
    stored(
        ora,
        [
            *(row(key, 'crimson', vector) for key, vector in usable.items()),
            *(row(key, 'crimson', [0, 0, 0]) for key in range(3, 8)),
            *(row(100 + key, 'blue', QUERY) for key in range(blue)),
        ],
    )
    vector_index(ora, EMBEDDING, HNSW.format('EUCLIDEAN'))  # not the declared cosine: Oracle runs FETCH APPROX exactly
    table = searching(top_k=3, max_exact_rows=3)
    params = request(*NAMES, column_search=CRIMSON if blue else None)
    for response, sent in await statements_of_one_request(table, ora, params, **nearest(QUERY)):
        assert (ids(response), response.recordsFiltered) == (nearest_of(usable, 'cosine', 3), 2)
        assert steps(sent) == taken, sent
    assert warned(caplog) == []


@pytest.mark.parametrize(
    ('first', 'taken'),
    [pytest.param(998, PROBED, id='exactly top_k survive'), pytest.param(999, MISSED, id='one fewer')],
)
async def test_the_probe_answers_only_when_top_k_of_its_thousand_rows_survive_the_filter(
    ora: Ora, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch, first: int, taken: list[str]
):
    """PRD-C21 on Oracle (#691): above the bound a filtered request reads the 1,000 rows nearest without the filter.
    With the filter's 12 rows ranked from the 998th, exactly `top_k` (3) are among them and they answer; from the
    999th, two are, and `FETCH EXACT` answers with no second count and no WARNING, though the 12 are over the ceiling
    PostgreSQL has there (lowered to 10). Catches a filtered `FETCH APPROX` in place of the probe, a probe of another
    size, `>` for `>=`, a probe's short answer kept, and PostgreSQL's ceiling brought to Oracle."""
    monkeypatch.setattr(vector_module, 'EXACT_CEILING', 10)
    lined(ora, 1_200, lambda key: first <= key < first + 12)
    index_that_serves_nothing(ora)
    table = searching(distance='l2', top_k=3, max_exact_rows=5)
    params = request(*NAMES, column_search=CRIMSON)
    for response, sent in await statements_of_one_request(table, ora, params, **nearest(ORIGIN)):
        assert (ids(response), response.recordsFiltered) == ([first, first + 1, first + 2], 3)
        assert steps(sent) == taken, sent
    assert warned(caplog) == []


#: `vectors` under a computed key, which no stored column holds, so that a probe could find no row again
COMPUTED_KEY = select((vectors.c.id + 0).label('id'), vectors.c.team, vectors.c.embedding).subquery('dtb_computed')


@pytest.mark.parametrize(
    ('source', 'top_k', 'searched', 'taken'),
    [
        pytest.param(vectors, 100, CRIMSON, ['count 301', 'catalogue', 'approx 1000'], id='top_k 100 under a filter'),
        pytest.param(vectors, 101, CRIMSON, ['exact'], id='top_k 101 under a filter'),
        pytest.param(COMPUTED_KEY, 100, CRIMSON, ['exact'], id='a computed key under a filter'),
        pytest.param(vectors, 300, None, ['count 301', 'approx 300'], id='top_k 300 without a filter'),
    ],
)
async def test_the_index_is_asked_for_any_top_k_without_a_filter_and_with_one_only_where_a_probe_can_answer(
    ora: Ora, source: Any, top_k: int, searched: dict[str, dict[str, Any]] | None, taken: list[str]
):
    """PRD-C21 on Oracle (#691): 350 rows match above a bound of 300. Under a filter `top_k` 100 is probed, 101 goes
    straight to `FETCH EXACT`, and so does a source whose key is computed, with no count and the catalogue unread, as
    neither could change the answer; without a filter a `top_k` of 300 is the index's, drawn once. Catches the limit off
    by one or applied to an unfiltered request, the index left to answer a large `top_k` under a filter, and a request
    that fails for a source no probe can read."""
    lined(ora, 400, lambda key: key <= 350)
    index_that_serves_nothing(ora)
    search = VectorSearch('embedding', 3, distance='l2', top_k=top_k, max_exact_rows=300)
    table = SQLTable(source, [Column('id'), Column('team')], unique_key='id', vector_search=search)
    params = request('id', 'team', column_search=searched, length=top_k)
    for response, sent in await statements_of_one_request(table, ora, params, **nearest(ORIGIN)):
        assert ids(response) == list(range(1, top_k + 1))
        assert steps(sent) == taken, sent


async def test_a_probes_answer_is_counted_paged_ordered_and_shown_as_an_exact_one_is(ora: Ora):
    """PRD-C21, PRD-O10, PRD-D25, #602 on Oracle (#691): under a probe's answer of `top_k` 3, where rows 3 and 201 tie
    at the cut and 201 is stored first, `recordsFiltered` is 3 and `recordsTotal` every row; a page of 2 from the second
    holds rows 2 and 3 with their distances, and under a client order by `id` descending the page from the second is row
    2; the statement of the distances is the one a table without `max_exact_rows` sends, text for text. Catches a tie
    broken otherwise than by the key, the survivors counted, the keys cut to the page before a client's order, and the
    row fields lost or read by a changed statement."""
    rows = on_a_line(200, lambda key: key <= 40)
    stored(ora, [row(201, 'crimson', [0, 3, 0]), *(row(each['id'], each['team'], each['v']) for each in rows)])
    index_that_serves_nothing(ora)
    options: dict[str, Any] = {'distance': 'l2', 'top_k': 3, 'distance_column': DISTANCE}
    descending = [{'column': 0, 'dir': 'desc'}]
    for params, page in (
        (request(*NAMES, column_search=CRIMSON, start=1, length=2), [(2, 2.0), (3, 3.0)]),
        (request(*NAMES, column_search=CRIMSON, start=1, length=1, order=descending), [(2, 2.0)]),
    ):
        todays = await statements_of_one_request(searching(**options), ora, params, **nearest(ORIGIN))
        outcomes = await statements_of_one_request(
            searching(max_exact_rows=5, **options), ora, params, **nearest(ORIGIN)
        )
        for (response, sent), (_, before) in zip(outcomes, todays, strict=True):
            assert (response.recordsTotal, response.recordsFiltered) == (201, 3)
            assert [(each['id'], each[DISTANCE]) for each in response.data] == page
            assert steps(sent) == [*PROBED, 'fields'], sent
            fields = [[each for each in every if steps([each]) == ['fields']] for every in (sent, before)]
            assert [each for each, _ in fields[0]] == [each for each, _ in fields[1]]


CREATE_ITEMS = CREATE.format(kind='VECTOR(3, FLOAT32)')
#: `dtb_test_vec_items` without a key, for a test to add what Oracle holds of it
KEYLESS = CREATE_ITEMS.replace(' PRIMARY KEY', '')


def light(*, declared: bool, schema: str | None = None, quote: bool | None = None) -> Table:
    """`dtb_test_vec_items` as an app may declare it, its `id` ``declared`` the primary key or not, in ``schema``, every
    name quoted as written where ``quote``."""
    return Table(
        'dtb_test_vec_items',
        MetaData(),
        SQLColumn('id', Integer, primary_key=declared, autoincrement=False, quote=quote),
        SQLColumn('team', String(10), quote=quote),
        SQLColumn('embedding', LargeBinary, quote=quote),
        schema=schema,
        quote=quote,
    )


def crimson_of(source: Table) -> SQLTable:
    """A table over ``source`` under a base filter of `crimson`, with `top_k` 3 and a bound of 5."""
    return SQLTable(
        source,
        [Column('id')],
        unique_key='id',
        base_filter=source.c.team == 'crimson',
        vector_search=VectorSearch('embedding', 3, distance='l2', top_k=3, max_exact_rows=5),
    )


@pytest.mark.parametrize(
    ('held', 'unique'),
    [
        pytest.param(['ALTER TABLE {t} ADD PRIMARY KEY (id)'], True, id='a primary key'),
        pytest.param(['ALTER TABLE {t} ADD UNIQUE (id)'], True, id='a unique constraint'),
        pytest.param(['CREATE UNIQUE INDEX {t}_u ON {t} (id)'], True, id='a unique index alone'),
        pytest.param(
            [
                'ALTER TABLE {t} MODIFY PARTITION BY HASH (id) PARTITIONS 2',
                'ALTER TABLE {t} ADD PRIMARY KEY (id) USING INDEX LOCAL',
            ],
            True,
            id='a primary key over a partitioned index',
        ),
        pytest.param(
            [
                'CREATE TABLE dtb_test_vec_chunks (id NUMBER(10) PRIMARY KEY)',
                'CREATE TABLE dtb_test_vec_keys (id NUMBER(10) PRIMARY KEY)',
            ],
            False,
            id='nothing, beside tables of a unique id named before and after it',
        ),
        pytest.param(['ALTER TABLE {t} ADD UNIQUE (id, team)'], False, id='unique with another column'),
        pytest.param(
            ['ALTER TABLE {t} ADD UNIQUE (label)', 'ALTER TABLE {t} ADD (code NUMBER(10) UNIQUE)'],
            False,
            id='other columns unique, named before and after it',
        ),
        pytest.param(['ALTER TABLE {t} ADD UNIQUE (id) DEFERRABLE'], False, id='a deferrable constraint'),
        pytest.param(['ALTER TABLE {t} ADD PRIMARY KEY (id) DISABLE'], False, id='a disabled constraint'),
        pytest.param(
            ['CREATE INDEX {t}_u ON {t} (id)', 'ALTER TABLE {t} ADD PRIMARY KEY (id) USING INDEX {t}_u NOVALIDATE'],
            False,
            id='a constraint the stored rows were not checked by',
        ),
        pytest.param(['CREATE UNIQUE INDEX {t}_u ON {t} (id + 0)'], False, id='a unique expression'),
        pytest.param(['CREATE INDEX {t}_u ON {t} (id)'], False, id='an index that is not unique'),
        pytest.param(
            ['CREATE UNIQUE INDEX {t}_u ON {t} (id)', 'ALTER INDEX {t}_u UNUSABLE'],
            False,
            id='an unusable unique index',
        ),
    ],
)
async def test_a_probe_needs_a_key_oracle_holds_unique_whatever_the_table_declares(
    ora: Ora, held: list[str], unique: bool
):
    """PRD-C21 on Oracle (#691): a filtered request above the bound is probed where Oracle's catalogue shows the key
    column alone unique, by an enabled, validated constraint that is not deferrable or by a valid unique index, a
    partitioned one included, whose status Oracle gives as `N/A`, and else answered exactly, beside an HNSW index in
    each case; the `Table` declares the opposite. The answer is the true one either way. Catches the metadata believed,
    unique constraints or indexes left unread, a partitioned index taken for an invalid one, and a wider, deferrable,
    disabled, unvalidated, computed or unusable one, or one of another column or another table, taken for the key's."""
    ora.run(KEYLESS)
    ora.run(
        INSERT, [row(each['id'], each['team'], each['v']) for each in on_a_line(200, lambda key: 101 <= key <= 130)]
    )
    for statement in held:
        ora.run(statement.format(t='dtb_test_vec_items'))
    index_that_serves_nothing(ora)
    table = crimson_of(light(declared=not unique))
    for response, sent in await statements_of_one_request(table, ora, request('id'), **nearest(ORIGIN)):
        assert ids(response) == [101, 102, 103]
        assert steps(sent) == (PROBED if unique else UNPROBED), sent


INSERT_ITEMS = 'INSERT INTO dtb_test_vec_items (id, label, team, embedding) VALUES (:1, :2, :3, :4)'


@pytest.mark.parametrize(
    ('creates', 'insert', 'on', 'options', 'taken'),
    [
        pytest.param(
            [
                CREATE_ITEMS.replace('dtb_test_vec_items', 'dtb_test_vec_chunks'),
                f'CREATE SYNONYM {SYNONYM} FOR dtb_test_vec_chunks',
            ],
            INSERT_ITEMS,
            'dtb_test_vec_chunks (embedding)',
            {},
            PROBED,
            id='a private synonym',
        ),
        pytest.param(
            [
                CREATE_ITEMS.replace('dtb_test_vec_items', 'dtb_test_vec_chunks'),
                *(f'CREATE SYNONYM {name} FOR {named}' for name, named in pairwise([*CHAIN, 'dtb_test_vec_chunks'])),
            ],
            INSERT_ITEMS,
            'dtb_test_vec_chunks (embedding)',
            {},
            UNPROBED,
            id='more synonyms than are followed',
        ),
        pytest.param(
            [QUOTED_LOWERCASE[0]],
            QUOTED_LOWERCASE[1],
            '"dtb_test_vec_items" ("embedding")',
            {'quote': True},
            PROBED,
            id='quoted in lowercase',
        ),
        pytest.param([CREATE_ITEMS], INSERT_ITEMS, EMBEDDING, {'schema': 'its own'}, PROBED, id="its owner's schema"),
        pytest.param(
            [CREATE_ITEMS], INSERT_ITEMS, EMBEDDING, {'schema': 'elsewhere'}, PROBED, id='a translated schema'
        ),
    ],
)
async def test_the_key_and_the_index_of_a_probe_are_looked_up_on_the_table_a_request_reads(  # noqa: PLR0913, PLR0917  # fixtures and the cases of the table
    ora: Ora, creates: list[str], insert: str, on: str, options: dict[str, Any], taken: list[str]
):
    """PRD-C21 on Oracle (#691): the unique key and the HNSW index are found where the table's name is a private
    synonym, where the names are quoted in lowercase, under the owner's schema, and under a schema the `schema_translate_map` gives, so the
    request is probed. Catches a lookup by the name as written, in one case or in the user's own schema alone, after
    which every filtered request is answered exactly and the bound the app set does nothing for it. Behind more synonyms
    than the library follows, though Oracle reads them all, nothing is found, and the answer is exact: catches a request
    that fails there, or is probed unseen."""
    owner = cast('str', make_url(SQL_URLS[0]).username).lower()
    for create in creates:
        ora.run(create)
    rows = on_a_line(200, lambda key: key > 100)
    ora.run(insert, [(each['id'], each['label'], each['team'], each['v']) for each in rows])
    index_that_serves_nothing(ora, on)
    translated = {'schema_translate_map': {'elsewhere': owner}}
    mapped = replace(
        ora,
        engine=ora.engine.execution_options(**translated),
        async_engine=ora.async_engine.execution_options(**translated),
    )
    source = light(declared=True, **options)
    if options.get('schema') == 'its own':
        source = light(declared=True, schema=owner)
    for response, sent in await statements_of_one_request(crimson_of(source), mapped, request('id'), **nearest(ORIGIN)):
        assert ids(response) == [101, 102, 103]
        assert steps(sent) == taken, sent


@pytest.mark.parametrize('reads', ["the leg's user", 'the second user'])
async def test_another_schemas_objects_of_the_same_names_decide_nothing(
    ora: Ora, other: Ora, caplog: pytest.LogCaptureFixture, reads: str
):
    """PRD-C21, PRD-D25 on Oracle (#691): another schema's `dtb_test_vec_items`, which the user may read, has a unique
    `id`, an HNSW index on `embedding`, and indexes of the names this schema's have, on other columns. This schema's
    table is probed neither with a unique `id` and an HNSW index on another column alone, nor with the HNSW index and two
    rows an `id` (the filter keeps the farther), and is with both; its view of a name that is the other's table is
    reported as a view. Each user in turn reads its own, so that the other schema's name sorts after and before. Catches
    a catalogue condition without the owner: the other's key taken for this table's gives rows 20, 19 and 18, a full
    page of wrong rows."""
    own, neighbour = (ora, other) if reads == "the leg's user" else (other, ora)
    neighbour.run(CREATE_ITEMS)
    neighbour.run('CREATE UNIQUE INDEX dtb_test_vec_items_u ON dtb_test_vec_items (label)')
    index_that_serves_nothing(neighbour)
    neighbour.run('CREATE TABLE dtb_test_vec_view (id NUMBER(10) PRIMARY KEY, embedding VECTOR(3, FLOAT32))')
    for name in ('dtb_test_vec_items', VIEW):
        neighbour.run(f'GRANT SELECT ON {name} TO {own.engine.url.username}')

    own.run(KEYLESS)
    own.run('ALTER TABLE dtb_test_vec_items ADD (other VECTOR(3, FLOAT32))')
    own.run(INSERT, [row(key, 'crimson', [100 + key, 0, 0]) for key in range(1, 21)])
    own.run('CREATE UNIQUE INDEX dtb_test_vec_items_u ON dtb_test_vec_items (id)')
    index_that_serves_nothing(own, 'dtb_test_vec_items (other)')
    table = crimson_of(light(declared=True))

    async def taken() -> list[tuple[list[int], list[str]]]:
        outcomes = await statements_of_one_request(table, own, request('id'), **nearest(ORIGIN))
        return [(ids(response), steps(sent)) for response, sent in outcomes]

    assert await taken() == [([1, 2, 3], UNPROBED)] * 2, 'without an HNSW index on the column'
    own.run('DROP INDEX dtb_test_vec_items_index')
    index_that_serves_nothing(own)
    assert await taken() == [([1, 2, 3], PROBED)] * 2, 'with both indexes'
    own.run('DROP INDEX dtb_test_vec_items_u')
    own.run(INSERT, [row(key, 'blue', [21 - key, 0, 0]) for key in range(1, 21)])
    assert await taken() == [([1, 2, 3], UNPROBED)] * 2, 'without a unique key'

    own.run('CREATE VIEW dtb_test_vec_view AS SELECT * FROM dtb_test_vec_items')
    viewed = vectors.to_metadata(MetaData(), name=VIEW)
    search = VectorSearch('embedding', 3, distance='l2', max_exact_rows=100)
    assert await checked(SQLTable(viewed, COLUMNS, vector_search=search), own) == [False, False]
    told = [each.getMessage() for each in warned(caplog)]
    assert [named_in(message, 'view') for message in told] == [[], []], told


async def test_a_key_that_several_stored_rows_share_is_answered_exactly_and_never_probed(ora: Ora):
    """PRD-C21 on Oracle (#691): two revisions a document in the table, the current ones kept by the base filter, and
    the document declared the primary key, which Oracle does not hold unique: no probe, and the 3 nearest current
    revisions. Catches a probe that finds a document again by its key and gives it the distance of its old revision, a
    full page of wrong rows (documents 100, 99 and 98)."""
    ora.run(
        'CREATE TABLE dtb_test_vec_items (id NUMBER(10) PRIMARY KEY, doc NUMBER(10), active NUMBER(1), '
        'embedding VECTOR(3, FLOAT32))'
    )
    ora.run(
        'INSERT INTO dtb_test_vec_items (id, doc, active, embedding) VALUES (:1, :2, :3, :4)',
        [(each['id'], each['doc'], each['current'], each['v']) for each in REVISIONS],
    )
    index_that_serves_nothing(ora)
    revised = Table(
        'dtb_test_vec_items',
        MetaData(),
        SQLColumn('doc', Integer, primary_key=True, autoincrement=False),
        SQLColumn('active', Integer),
        SQLColumn('embedding', LargeBinary),
    )
    table = SQLTable(
        revised,
        [Column('id', field='doc')],
        base_filter=revised.c.active == 1,
        vector_search=VectorSearch('embedding', 3, distance='l2', top_k=3, max_exact_rows=5),
    )
    for response, sent in await statements_of_one_request(table, ora, request('id'), **nearest(ORIGIN)):
        assert ids(response) == [1, 2, 3]
        assert steps(sent) == UNPROBED, sent


@pytest.mark.parametrize('arrives', ['column search', 'scope', 'base filter', 'the source itself'])
async def test_a_filter_far_from_the_query_is_answered_as_brute_force_does_on_an_hnsw_index(
    ora: Ora, caplog: pytest.LogCaptureFixture, arrives: str
):
    """PRD-C21 on Oracle (#691; #704 on PostgreSQL): on an HNSW index, a filter whose 40 rows are ranked from the
    1,401st of 1,500, as a column search, a scope or a base filter alone, or a condition inside the table's source: the
    1,000 nearest rows hold fewer than `top_k` (3) of them (asserted first), so the probe misses and the answer is the 3
    nearest by Oracle's own distances to every row, sorted here, with no WARNING. Catches the index's own rows shown for a filtered request
    (short or empty), a scope, a base filter or the source's condition not taken for a filter, and a probe that applies
    the filter before the 1,000 are picked."""
    lined(ora, 1_500, lambda key: 1_401 <= key <= 1_440)
    vector_index(ora, EMBEDDING, HNSW.format('EUCLIDEAN'))
    probed = ora.found(
        'SELECT s.id FROM (SELECT id FROM dtb_test_vec_items ORDER BY VECTOR_DISTANCE(embedding, :q, EUCLIDEAN) '
        "FETCH APPROX FIRST 1000 ROWS ONLY) p JOIN dtb_test_vec_items s ON s.id = p.id WHERE s.team = 'crimson'",
        q=ORIGIN,
    )
    precondition(len(probed) < 3, f'the 1,000 nearest rows hold {probed}: the probe would answer')
    distances = ora.rows(
        "SELECT VECTOR_DISTANCE(embedding, :q, EUCLIDEAN), id FROM dtb_test_vec_items WHERE team = 'crimson'", q=ORIGIN
    )
    expected = [key for _, key in sorted(distances)[:3]]
    far = vectors.c.team == 'crimson'
    source = select(vectors).where(far).subquery('dtb_far') if arrives == 'the source itself' else vectors
    table = SQLTable(
        source,
        COLUMNS,
        unique_key='id',
        base_filter=far if arrives == 'base filter' else None,
        vector_search=VectorSearch('embedding', 3, distance='l2', top_k=3, max_exact_rows=5),
    )
    params = request(*NAMES, column_search=CRIMSON if arrives == 'column search' else None)
    keywords: dict[str, Any] = {'scope': far} if arrives == 'scope' else {}
    for response, sent in await statements_of_one_request(table, ora, params, **keywords, **nearest(ORIGIN)):
        assert (ids(response), response.recordsFiltered) == (expected, 3)
        assert steps(sent) == MISSED, sent
    assert warned(caplog) == []


def plan_of(ora: Ora, statement: str, parameters: Any) -> str:
    """Oracle's plan of a statement as it was sent, its operations and their objects."""
    with ora.engine.connect() as connection:
        connection.exec_driver_sql(f'EXPLAIN PLAN FOR {statement}', parameters)
        found = connection.exec_driver_sql('SELECT operation, options, object_name FROM plan_table ORDER BY id')
        return '\n'.join(' '.join(part or '' for part in each) for each in found)


@pytest.mark.parametrize(
    ('keywords', 'taken'),
    [
        pytest.param({}, ['count 101', 'approx 100'], id='the draw without a filter'),
        pytest.param(
            {'scope': indexed_chunks.c.parent_id > 5}, ['count 101', 'catalogue', 'approx 1000'], id='the probe'
        ),
    ],
)
async def test_the_hnsw_index_serves_the_approximate_draws_of_an_explicit_bound(
    ora: Ora, keywords: dict[str, Any], taken: list[str]
):
    """PRD-C21 on Oracle (#691): over 5,000 vectors of 32 dimensions with an HNSW index, which Oracle's plan of a plain
    `FETCH APPROX` reads (asserted first), its plan of the library's approximate draw, and of its probe, reads the index
    too, and the 100 rows kept come in the order of their distances, each once. Catches a draw written so that Oracle
    never takes the index, however right its rows: with the key in the `ORDER BY` under `FETCH APPROX`, or with
    `embedding IS NOT NULL` beside it (MEASURED on 23.26.4: a full scan either way, at 5,000 and at 20,000 rows)."""
    query = indexed(ora, HNSW.format('COSINE'))
    raw = 'SELECT id FROM dtb_test_vec_chunks ORDER BY VECTOR_DISTANCE(embedding, :q, COSINE) FETCH APPROX FIRST {} ROWS ONLY'
    for most in (100, 1000):
        plan = plan_of(ora, raw.format(most), {'q': bound(query)})
        precondition('HNSW SCAN' in plan, f'Oracle reads no HNSW index for {most} rows:\n{plan}')
    distances = 'SELECT id, VECTOR_DISTANCE(embedding, :q, COSINE) FROM dtb_test_vec_chunks'
    gaps: dict[int, float] = dict(cast('list[tuple[int, float]]', ora.rows(distances, q=query)))
    table = SQLTable(
        indexed_chunks,
        [Column('id'), Column('body')],
        vector_search=VectorSearch('embedding', INDEXED_DIMENSIONS, top_k=100, max_exact_rows=100),
    )
    params = request('id', 'body', length=100)
    for response, sent in await statements_of_one_request(table, ora, params, **keywords, **nearest(query)):
        kept = ids(response)
        assert steps(sent) == taken, sent
        [(statement, parameters)] = [each for each in sent if 'FETCH APPROX' in each[0]]
        assert 'HNSW SCAN' in plan_of(ora, statement, parameters), statement
        assert (len(set(kept)), kept) == (100, sorted(kept, key=lambda key: (gaps[key], key)))


@pytest.mark.parametrize(
    ('create', 'alter', 'probed'),
    [
        pytest.param((EMBEDDING, HNSW), None, True, id='an HNSW index, of another distance'),
        pytest.param((EMBEDDING, f'{HNSW} LOCAL'), None, True, id='an HNSW index on each partition'),
        pytest.param(None, None, False, id='none'),
        pytest.param((EMBEDDING, HNSW), 'UNUSABLE', False, id='an unusable HNSW index'),
        pytest.param((EMBEDDING, HNSW), 'INVISIBLE', False, id='an invisible HNSW index'),
        pytest.param((EMBEDDING, IVF), None, False, id='an IVF index'),
        pytest.param(('dtb_test_vec_items (other)', HNSW), None, False, id='an HNSW index on another vector column'),
    ],
)
async def test_a_filtered_request_is_probed_only_where_the_catalogue_shows_an_hnsw_index_to_take(
    ora: Ora, caplog: pytest.LogCaptureFixture, create: tuple[str, str] | None, alter: str | None, probed: bool
):
    """PRD-C21 on Oracle (#691): above the bound a filtered request reads the catalogue once, for the key and the
    index, in five statements (total, count, catalogue, draw, page), and is probed only where the vector column has a
    valid, visible HNSW index, else answered exactly. An unfiltered one asks for no index: `FETCH APPROX` in four
    statements. No index here serves the declared l2, so each answer is the true one, with no error and no WARNING.
    Catches a probe that measures the whole table with no index to take, an unusable, invisible or IVF index, or one on
    another column, taken for one, a partitioned table's local index, whose status is `N/A`, taken for none, a second catalogue statement, and an unfiltered request made to look."""
    lined(ora, 200, lambda key: key > 100)
    ora.run('ALTER TABLE dtb_test_vec_items ADD (other VECTOR(3, FLOAT32))')
    if create is not None:
        vector_index(ora, create[0], create[1].format('COSINE'))
    if alter is not None:
        ora.run(f'ALTER INDEX dtb_test_vec_items_index {alter}')
    table = searching(distance='l2', top_k=3, max_exact_rows=5)
    for searched, expected, taken, sends in (
        (None, [1, 2, 3], ['count 6', 'approx 3'], 4),
        (CRIMSON, [101, 102, 103], PROBED if probed else UNPROBED, 5),
    ):
        params = request(*NAMES, column_search=searched)
        for response, sent in await statements_of_one_request(table, ora, params, **nearest(ORIGIN)):
            assert ids(response) == expected
            assert (steps(sent), len(sent)) == (taken, sends), sent
    assert warned(caplog) == []


async def test_a_filter_that_leaves_out_vectors_of_another_length_is_answered_with_a_bound_as_without(ora: Ora):
    """PRD-C21, PRD-F49 on Oracle (#691): a flexible `VECTOR(*, *)` column holds vectors of 3 dimensions in `crimson`
    rows and of 4 in `blue` ones, and the base filter keeps `crimson`: with `max_exact_rows` 5, which 10 rows pass, the
    answer is the one without it, the 3 nearest. Catches the probe, which measures every row before the filter applies,
    so that a row the filter leaves out fails the request (ORA-51808)."""
    held = [row(key, 'crimson', [key, 0, 0]) for key in range(1, 11)]
    stored(ora, [*held, *(row(key, 'blue', [key, 0, 0, 0]) for key in range(11, 21))], 'VECTOR(*, *)')
    crimson = vectors.c.team == 'crimson'
    for most in (None, 5):
        table = SQLTable(
            vectors,
            COLUMNS,
            base_filter=crimson,
            vector_search=VectorSearch('embedding', 3, distance='l2', top_k=3, max_exact_rows=most),
        )
        assert await refused(table, ora, request(*NAMES), **nearest(ORIGIN)) == [None, None], most
        for response in await answered(table, ora, request(*NAMES), **nearest(ORIGIN)):
            assert (ids(response), response.recordsFiltered) == ([1, 2, 3], 3), most


def hnsw_elsewhere(ora: Ora) -> None:
    """HNSW indexes everywhere but on `embedding` of `dtb_test_vec_items`: on two more vector columns of it, whose names,
    and their indexes', sort before and after that column's and its index's, and on `embedding` of a table named after
    it."""
    for column, suffix in (('another', 'a'), ('other', 'z')):
        ora.run(f'ALTER TABLE dtb_test_vec_items ADD ({column} VECTOR(3, FLOAT32))')
        vector_index(ora, f'dtb_test_vec_items ({column})', HNSW.format('EUCLIDEAN'), suffix)
    ora.run('CREATE TABLE dtb_test_vec_keys (id NUMBER(10) PRIMARY KEY, embedding VECTOR(3, FLOAT32))')
    vector_index(ora, 'dtb_test_vec_keys (embedding)', HNSW.format('EUCLIDEAN'))


def an_index(ora: Ora, owned: str, index: str) -> None:
    """The index of a case of the check on `embedding` of the table ``owned``: an IVF one beside `hnsw_elsewhere`'s, or
    an HNSW one, `local` to each partition, `UNUSABLE`, `INVISIBLE` or valid."""
    if index == 'elsewhere':
        hnsw_elsewhere(ora)
    kinds = {'elsewhere': IVF, 'local': f'{HNSW} LOCAL'}
    vector_index(ora, f'{owned} (embedding)', kinds.get(index, HNSW).format('EUCLIDEAN'))
    if index in {'UNUSABLE', 'INVISIBLE'}:
        ora.run(f'ALTER INDEX {owned}_index {index}')


@pytest.mark.parametrize(
    ('index', 'kind', 'most', 'warns'),
    [
        pytest.param(None, 'VECTOR(3, FLOAT32)', 100, True, id='no index'),
        pytest.param(None, 'VECTOR(*, *)', 100, True, id='no index on a flexible column'),
        pytest.param('elsewhere', 'VECTOR(3, FLOAT32)', 100, True, id='an IVF index beside HNSW ones elsewhere'),
        pytest.param('UNUSABLE', 'VECTOR(3, FLOAT32)', 100, True, id='an unusable HNSW index'),
        pytest.param('INVISIBLE', 'VECTOR(3, FLOAT32)', 100, True, id='an invisible HNSW index'),
        pytest.param('hnsw', 'VECTOR(3, FLOAT32)', 100, False, id='a valid HNSW index'),
        pytest.param('synonym', 'VECTOR(3, FLOAT32)', 100, False, id='a valid HNSW index, through a synonym'),
        pytest.param('local', 'VECTOR(3, FLOAT32)', 100, False, id='an HNSW index on each partition'),
        pytest.param(None, 'VECTOR(3, FLOAT32)', None, False, id='no index, max_exact_rows unset'),
    ],
)
async def test_the_check_warns_once_of_an_explicit_bound_without_a_valid_hnsw_index_on_the_column(  # noqa: PLR0913, PLR0917  # fixtures and the cases of the table
    ora: Ora, caplog: pytest.LogCaptureFixture, index: str | None, kind: str, most: int | None, warns: bool
):
    """PRD-D25 on Oracle (#691): with `max_exact_rows` set, `check_vector_search_sync` and `check_vector_search` each
    log one WARNING and return False where the catalogue shows no valid, visible HNSW index on the vector column, naming the
    column and saying what the check cannot see, the index's distance and whether it is loaded into memory; with such
    an index, or with `max_exact_rows` unset, they log nothing and return True. Catches an app that chose the index and
    is not told that every request reads the whole table, an IVF index, one on another column (named before or after the
    vector column, in an index named before or after its own) or in another table, an unusable or an invisible one taken
    for it, the index of the table a synonym names or a partitioned table's local one
    not found, and a WARNING on a table that never asked for one."""
    owned = 'dtb_test_vec_chunks' if index == 'synonym' else 'dtb_test_vec_items'
    ora.run(CREATE.format(kind=kind).replace('dtb_test_vec_items', owned))
    if index == 'synonym':
        ora.run(f'CREATE SYNONYM {SYNONYM} FOR {owned}')
    ora.run(INSERT, [row(key, 'blue', [key, 1, 0]) for key in range(1, 11)])
    if index is not None:
        an_index(ora, owned, index)
    assert await checked(searching(distance='l2', max_exact_rows=most), ora) == [not warns] * 2
    told = [each.getMessage() for each in warned(caplog)]
    assert len(told) == 2 * warns, told
    for message in told:
        assert message.startswith('datatables_vector_search_check'), message
        assert named_in(message, 'embedding', 'HNSW', 'distance', 'memory') == [], message
    assert [vars(each).get('vector_field') for each in warned(caplog)] == ['embedding'] * len(told)


@pytest.mark.parametrize('named', ['view', 'select'])
async def test_the_check_warns_once_that_an_index_behind_a_view_or_a_select_is_not_checked(
    ora: Ora, caplog: pytest.LogCaptureFixture, named: str
):
    """PRD-D25 on Oracle (#691): a `Table` that names a database view, or a select, over a table whose vector column has
    a valid HNSW index, with `max_exact_rows` set: `check_vector_search_sync` and `check_vector_search` each log one
    WARNING that says which it is, and return False. Catches either passed as checked, a select warned of and then
    returned True, and a view reported as a column without an index, which sends the app to create what the table
    has."""
    stored(ora, [row(key, 'blue', [key, 1, 0]) for key in range(1, 11)])
    vector_index(ora, EMBEDDING, HNSW.format('EUCLIDEAN'))
    ora.run('CREATE VIEW dtb_test_vec_view AS SELECT * FROM dtb_test_vec_items')
    source = vectors.to_metadata(MetaData(), name=VIEW) if named == 'view' else select(vectors).subquery('dtb_selected')
    search = VectorSearch('embedding', 3, distance='l2', max_exact_rows=100)
    assert await checked(SQLTable(source, COLUMNS, unique_key='id', vector_search=search), ora) == [False, False]
    told = warned(caplog)
    assert len(told) == 2, told
    for each in told:
        assert each.getMessage().startswith('datatables_vector_search_check'), each.getMessage()
        assert named_in(each.getMessage(), named) == [], each.getMessage()
        assert vars(each).get('vector_field') == 'embedding'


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


def spread(ora: Ora, *, text: bool, **options: Any) -> tuple[SQLTable, list[Any]]:
    """`SPREAD`'s 1,200 rows keyed by integers in `dtb_test_vec_items`, or by texts (`k1`...) in `dtb_test_vec_keys`,
    and the table over them under l2 with ``options``; and the keys nearest to the origin first."""
    nearest_keys = sorted(SPREAD, key=SPREAD.__getitem__)
    if text:
        ora.run(
            'CREATE TABLE dtb_test_vec_keys (id VARCHAR2(10) PRIMARY KEY, label VARCHAR2(20), embedding VECTOR(3, FLOAT32))'
        )
        ora.run(
            'INSERT INTO dtb_test_vec_keys (id, label, embedding) VALUES (:1, :2, :3)',
            [(f'k{key}', f'item {key}', [value, 0, 0]) for key, value in SPREAD.items()],
        )
        table = SQLTable(
            TEXT_KEYED,
            [Column('id'), Column('label')],
            vector_search=VectorSearch('embedding', 3, distance='l2', **options),
        )
        return table, [f'k{key}' for key in nearest_keys]
    stored(ora, [row(key, 'crimson', [value, 0, 0]) for key, value in SPREAD.items()])
    return searching(distance='l2', **options), nearest_keys


@pytest.mark.parametrize('keyed', ['an integer key', 'a text key'])
async def test_the_page_reads_a_draw_of_1000_keys_in_one_statement_in_its_order_and_under_a_client_order(
    ora: Ora, keyed: str
):
    """PRD-F49, PRD-D25 on Oracle (#646): `top_k` 1,000 draws 1,000 keys, integers or texts, and the page reads them
    all back in one statement, nearest first (`length` 1,000); under a client's order (by key, descending, in the key's
    own order: text sorts `k999` before `k1000`) the page reads every key of the draw and cuts its window (from 5, 10
    rows); each request sends three statements: the total, the draw and the page, through `fetch_sync` and `fetch`.
    Catches a page bound to `ranked`'s 256 keys, a page read in batches, a list Oracle refuses (more than 1,000
    expressions: ORA-01795), keys read back in another type (a text key compared as a number), and a window cut from
    the whole table under an order."""
    table, nearest_keys = spread(ora, text=keyed == 'a text key', top_k=1000)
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
        for response, sent in await statements_of_one_request(table, ora, params, **nearest([0, 0, 0])):
            assert (ids(response), response.recordsFiltered) == (expected, 1000), case
            assert len(sent) == 3, (case, [each for each, _ in sent])


#: A list of bound values in a statement's text: `IN (:a, :b, ...)`
_IN_LIST = re.compile(r'\bIN \(((?::\w+)(?:, :\w+)*)\)', re.IGNORECASE)


def in_lists(sent: Sequence[tuple[str, Any]]) -> list[list[object]]:
    """The values bound in each `IN` list of the statements ``sent``, in their order."""
    return [
        [cast('Mapping[str, object]', parameters)[name.removeprefix(':')] for name in listed.split(', ')]
        for statement, parameters in sent
        for listed in _IN_LIST.findall(statement)
    ]


#: Each draw's number of keys and the length of the `IN` list the page binds them in: the next power of two, at most
#: 1,000 (Oracle's most expressions in a list)
PADDED = [
    pytest.param(1, 1, id='1 key in a list of 1'),
    pytest.param(3, 4, id='3 keys in a list of 4'),
    pytest.param(5, 8, id='5 keys in a list of 8'),
    pytest.param(100, 128, id='100 keys in a list of 128'),
    pytest.param(1000, 1000, id='1,000 keys in a list of 1,000'),
]


@pytest.mark.parametrize(
    ('keyed', 'shown'),
    [
        pytest.param('an integer key', False, id='an integer key'),
        pytest.param('a text key', False, id='a text key'),
        pytest.param('an integer key', True, id='an integer key, with the distance column'),
    ],
)
@pytest.mark.parametrize(('drawn', 'listed'), PADDED)
async def test_the_page_binds_the_drawn_keys_in_a_list_padded_to_the_next_power_of_two_by_the_last_key(
    ora: Ora, keyed: str, shown: bool, drawn: int, listed: int
):
    """PRD-F49 on Oracle (#646): the page reads a draw's keys (1, 3, 5, 100, 1,000; integers or texts) through one
    `IN` list of bound keys whose length is the next power of two, at most 1,000, padded with the draw's own keys (the
    last repeated), so Oracle parses one statement for each of 11 lengths instead of one for every number of keys; with
    the distance column (#602) the row fields' statement binds its keys alike. The answer is the draw, nearest first,
    through `fetch_sync` and `fetch`. Catches a list as long as the draw (a statement Oracle parses again for each
    number of keys), one padded with a key the draw does not hold (NULL, 0, which a row may hold), one longer than
    1,000 (ORA-01795), and a pad that shows as a repeated row."""
    table, nearest_keys = spread(
        ora, text=keyed == 'a text key', top_k=drawn, **({'distance_column': DISTANCE} if shown else {})
    )
    expected = nearest_keys[:drawn]
    for response, sent in await statements_of_one_request(
        table, ora, request('id', 'label', length=1000), **nearest([0, 0, 0])
    ):
        assert ids(response) == expected
        lists = in_lists(sent)
        assert [len(each) for each in lists] == [listed] * (2 if shown else 1), [len(each) for each in lists]
        assert [set(each) for each in lists] == [set(expected)] * len(lists)


@pytest.mark.parametrize(
    ('kept', 'listed'),
    [
        pytest.param(3, 4, id='3 keys in a list of 4'),
        pytest.param(5, 8, id='5 keys in a list of 8'),
        pytest.param(100, 128, id='100 keys in a list of 128'),
        pytest.param(1000, 1000, id='1,000 keys in a list of 1,000'),
    ],
)
async def test_a_query_text_alone_binds_its_kept_keys_in_a_list_padded_to_the_next_power_of_two(
    ora: Ora, kept: int, listed: int
):
    """PRD-F50 (#603) on Oracle, as 2.4.0 answers it (#646): a query text alone, on a table without `vector_search`,
    reads the rows it keeps (3, 5, 100, 1,000 of 1,200 matches, `top_k`) through the `IN` list a query vector's page
    binds: the next power of two, at most 1,000, padded with its own keys, through `fetch_sync` and `fetch`; the
    answer is the matches, best score first (`INSTR`'s position: every label starts with `kiwi`, so by the key).
    Catches the text alone left on a list as long as its keys (2.4.0's, one statement per number of keys)."""
    stored(ora, [row(key, 'crimson', None, label=f'kiwi {key}') for key in range(1, 1201)])
    table = SQLTable(vectors, COLUMNS, full_text_search=words_search(label_at, kept))
    expected = list(range(1, kept + 1))
    for response, sent in await statements_of_one_request(table, ora, request(*NAMES, length=1000), query_text='kiwi'):
        assert ids(response) == expected
        lists = in_lists(sent)
        assert [len(each) for each in lists] == [listed], [len(each) for each in lists]
        assert set(lists[0]) == set(expected)


# -- nothing said of the client's values (PRD-A6) ---------------------------------------------------------------------


def binds_vector(parameters: object, vector: Sequence[float]) -> bool:
    """Whether ``parameters`` hold ``vector`` as one bound FLOAT32 vector (`array('f')`)."""
    values = cast('Mapping[str, object]', parameters or {}).values()
    return any(
        isinstance(each, array.array)
        and each.typecode == 'f'
        and len(each) == len(vector)
        and all(math.isclose(a, b, rel_tol=1e-6) for a, b in zip(each, vector, strict=True))
        for each in values
    )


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
    'CREATE TABLE dtb_test_vec_chunks (id NUMBER(10) PRIMARY KEY, parent_id NUMBER(10), body VARCHAR2(40), '
    'embedding VECTOR(3, FLOAT32))'
)
INSERT_TEXTS = 'INSERT INTO dtb_test_vec_chunks (id, parent_id, body, embedding) VALUES (:1, :2, :3, :4)'
#: Another child table of texts, beside the child vectors in `dtb_test_vec_chunks`
passages = Table(
    'dtb_test_vec_passages',
    MetaData(),
    SQLColumn('id', Integer, primary_key=True, autoincrement=False),
    SQLColumn('parent_id', Integer),
    SQLColumn('body', String(40)),
)
CREATE_PASSAGES = (
    'CREATE TABLE dtb_test_vec_passages (id NUMBER(10) PRIMARY KEY, parent_id NUMBER(10), body VARCHAR2(40))'
)


async def test_the_query_vector_and_text_are_bound_and_no_statement_message_or_log_line_holds_them_or_a_search_value(
    ora: Ora, caplog: pytest.LogCaptureFixture
):
    """PRD-F49, PRD-F50, PRD-A6 on Oracle (#646): through `fetch_sync` and `fetch`, a query vector, a search value
    (`qz7`) and a query text (`zq8`), which every label and every child text holds, are bound: each request binds the
    vector as one `array('f')` and no statement's text holds any of them, over the table's rows and over a child
    table's texts (`child_text`); no log line of the library holds any, at DEBUG, nor does any message it answers or
    raises: a user's mistake beside the vector (a control character), and the refusal of `vector_type='halfvec'` and of
    `extension_schema`. The requests are answered (the rows are found). Catches the vector, the value or the text
    rendered into the SQL (a `TO_VECTOR` of a literal, `literal_execute`), and any of them quoted by a log line or a
    message. It cannot see a log line or message of a path it does not run, nor the database's own error."""
    caplog.set_level(logging.DEBUG, logger='datatables_backend')
    rows = [row(key, 'crimson', [key * 0.25, 1.5, -0.75], label=f'qz7 {UNSAID_TEXT} item {key}') for key in range(1, 6)]
    stored(ora, rows)
    ora.run(CREATE_TEXTS)
    ora.run(INSERT_TEXTS, [(key, key, f'{UNSAID_TEXT} chunk', None) for key in range(1, 6)])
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
        start = len(ora.sent)
        for response in await answered(table, ora, searched, **keywords):
            precondition(len(ids(response)) == 3, f'answered {ids(response)}')
        bound_each.append(any(binds_vector(parameters, UNSAID_VECTOR) for _, parameters in ora.sent[start:]))
    assert bound_each == [True, True, True], ora.statements()
    messages: list[str] = []
    mistaken = request(*NAMES, search={'value': 'qz7\x01', 'regex': False})
    for response in await answered(fused, ora, mistaken, **asked):
        precondition(response.errorCode == 'invalid_character', f'answered {response.errorCode}')
        messages.append(str(response.error))
    for options in ({'vector_type': 'halfvec'}, {'extension_schema': 'extensions'}):
        outcomes = await refused(searching(**options), ora, searched, **nearest(UNSAID_VECTOR))
        precondition(all(isinstance(each, SchemaError) for each in outcomes), f'{options}: {outcomes}')
        messages += [str(each) for each in outcomes]
    statements = ora.statements()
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
async def test_a_query_text_and_a_query_vector_answer_the_top_k_rows_fused_by_reciprocal_rank_on_oracle(
    ora: Ora, words: str, column_search: dict[str, dict[str, Any]], expected: list[int]
):
    """PRD-F50, PRD-O11 on Oracle (#646): with a query text beside a query vector, `fetch_sync` and `fetch` answer the
    rows PostgreSQL, SQLite and DuckDB answer (tests/test_sql_vector.py's `FUSED`, reckoned by hand): the `top_k` best
    sums of 1/(60 + place) over the text half (Oracle's `INSTR`) and the nearest rows, a tie by the nearest place; a
    row without a vector (1) enters through the text; `recordsTotal` is every row, `recordsFiltered` the rows kept.
    Catches Oracle's refusal kept (today's `SchemaError`), the halves not summed, a row without a vector dropped from
    the text half, and a filter applied to one half only."""
    stored(ora, FUSION_STORED)
    params = request(*NAMES, column_search=column_search)
    for response in await answered(fusing(), ora, params, **nearest(ORIGIN), query_text=words):
        assert (ids(response), response.recordsTotal, response.recordsFiltered) == (expected, 6, len(expected))


@pytest.mark.parametrize(('words', 'column_search', 'expected'), ALONE)
async def test_a_query_text_alone_on_a_table_with_vector_search_answers_the_top_k_matches_on_oracle(
    ora: Ora, words: str, column_search: dict[str, dict[str, Any]], expected: list[int]
):
    """PRD-F50 (#603) on Oracle, a still-works guard of #646: a query text without a query vector on a table that
    declares `vector_search` beside its `full_text_search` is answered with the text half alone, `VectorSearch`'s
    `top_k` (3), as on SQLite (`ALONE`), through `fetch_sync` and `fetch`; `recordsTotal` every row, `recordsFiltered`
    the rows kept. Catches the text alone sent down the vector's draw (refused without a vector, or every row), and the
    cut or the order lost."""
    stored(ora, FUSION_STORED)
    params = request(*NAMES, column_search=column_search)
    for response in await answered(fusing(), ora, params, query_text=words):
        assert (ids(response), response.recordsTotal, response.recordsFiltered) == (expected, 6, len(expected))


def any_word_at(text: Any) -> tuple[Any, Any]:
    """An app's ranking of a text by any of its words, in Oracle's SQL over the bound text: a row matches where its
    label holds one of the text's words (`REGEXP_INSTR` over the words joined by `|`), nearer its start scoring higher.
    For a text without regular-expression characters, as the test's own."""
    position = func.regexp_instr(vectors.c.label, func.replace(text, ' ', '|'))
    return position > 0, -position


async def test_a_sentence_finds_a_row_by_one_of_its_words_and_ranks_it_against_another_row_on_oracle(ora: Ora):
    """PRD-F50 on Oracle (#646): a sentence that holds `kiwi` among words no label holds (`SENTENCE`), under an app's
    ranking by any of its words (`any_word_at`, over the bound text), finds the rows by that one word, ranked by where
    it stands: alone, 1 (at 1), 5 (at 3), 2 (at 4), `ALONE`'s `kiwi`; beside the query vector, `FUSED`'s `kiwi`, 2, 4,
    1, through `fetch_sync` and `fetch`. Catches the text bound where Oracle's SQL cannot read it as text (a function
    over the bound value), the text half's order lost, and Oracle's refusal of the fusion kept (today's
    `SchemaError`)."""
    stored(ora, FUSION_STORED)
    table = fusing(any_word_at)
    for response in await answered(table, ora, request(*NAMES), query_text=SENTENCE):
        assert (ids(response), response.recordsFiltered) == ([1, 5, 2], 3)
    for response in await answered(table, ora, request(*NAMES), **nearest(ORIGIN), query_text=SENTENCE):
        assert (ids(response), response.recordsFiltered) == ([2, 4, 1], 3)


# -- child vectors: a parent's distance is its nearest child vector's (PRD-D26) -----------------------------------------

#: The child table of child vectors: any number per parent, `parent_id` holding the parent's key
chunks = Table(
    'dtb_test_vec_chunks',
    MetaData(),
    SQLColumn('id', Integer, primary_key=True, autoincrement=False),
    SQLColumn('parent_id', Integer),
    SQLColumn('embedding', LargeBinary),
)
CREATE_CHUNKS = 'CREATE TABLE dtb_test_vec_chunks (id NUMBER(10) PRIMARY KEY, parent_id NUMBER(10), embedding {kind})'
INSERT_CHUNKS = 'INSERT INTO dtb_test_vec_chunks (id, parent_id, embedding) VALUES (:1, :2, :3)'


def family(
    ora: Ora,
    parent_rows: Sequence[Parent],
    children: Sequence[Child],
    *,
    kind: str = 'VECTOR(3, FLOAT32)',
    tables: tuple[str, str] = (CREATE_UNVECTORED, CREATE_CHUNKS),
) -> None:
    """``parent_rows`` in a new `dtb_test_vec_items` and ``children`` in a new `dtb_test_vec_chunks`, created by
    ``tables``' two statements, a vector column of the type ``kind``."""
    for create in tables:
        ora.run(create.format(kind=kind))
    ora.run(INSERT_PARENTS, parent_rows)
    ora.run(INSERT_CHUNKS, children)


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


@pytest.mark.parametrize('kind', ['VECTOR(3, FLOAT32)', 'VECTOR(*, *)'])
@pytest.mark.parametrize(('distance', 'undistanced'), UNDISTANCED_CASES)
async def test_child_vectors_rank_each_parent_once_by_its_nearest_usable_child_under_every_filter_paged_and_ordered(
    ora: Ora, distance: Distance, undistanced: list[float] | None, kind: str
):
    """PRD-D26, PRD-F49, PRD-O10, PRD-C21 on Oracle (#646): `fetch_sync` and `fetch` with a query vector rank each
    parent the base filter, the scope and the request's filter leave once, by its nearest child vector (cosine, l2,
    inner_product), exact, a tie by the parent's key (3 before 6, whose child has the lower key), at most `top_k` (4),
    in a fixed and in a flexible column: a child whose vector is NULL, or whose distance is NaN (a zero vector under
    cosine), takes no part and never wins over a usable sibling (7's), a parent with only such children (13) or with
    none (14) takes no part, so `top_k` 20 answers the 9 parents with a distance; `recordsTotal` counts parents under
    the base filter and the scope (12), `recordsFiltered` the parents kept; `start` and `length` walk the draw, and a
    client's order sorts the draw's parents (by label) and then cuts its window. Catches Oracle's refusal kept (today's
    `SchemaError`), a NaN child that wins (a descending pick or `MAX` takes NaN, which Oracle sorts above every number)
    or makes its parent's distance NaN, a parent of NaN children kept, a parent ranked by its farthest or average child
    or repeated per child, a filter dropped, and `top_k` or either count taken in child rows."""
    children = [*FAMILY_CHILDREN, (107, 5, None), (109, 7, undistanced), (113, 13, undistanced), (114, 13, None)]
    family(ora, FAMILY_PARENTS, children, kind=kind)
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
        for response in await answered(table, ora, params, scope=parents.c.id != 11, **nearest(QUERY)):
            assert (ids(response), response.recordsTotal, response.recordsFiltered) == (expected, 12, filtered), case


@pytest.mark.parametrize(
    ('tables', 'children', 'named'),
    [
        pytest.param(
            (CREATE_UNVECTORED, CREATE_CHUNKS),
            [(1, 1, [1, 0, 0]), (2, 1, None)],
            (),
            id='a fitting child beside a parent without the column',
        ),
        pytest.param(
            (CREATE, CREATE_CHUNKS),
            [
                (1, 1, [1, 0, 0]),
                (2, 1, None),
                (3, 1, [1, 0]),
                (4, 1, array.array('d', [1, 0, 0])),
                (5, 2, array.array('b', [1, 0, 0])),
                (6, 2, [1, 0, 0, 0]),
            ],
            ('embedding',),
            id='four values of other dimensions or format in the child beside a fitting parent',
        ),
        pytest.param(
            (CREATE, 'CREATE TABLE dtb_test_vec_chunks (id NUMBER(10) PRIMARY KEY, parent_id NUMBER(10))'),
            [],
            ('embedding', 'dtb_test_vec_chunks'),
            id='a child without the column beside a parent with it',
        ),
    ],
)
async def test_the_check_under_child_vectors_reads_the_childs_table(
    ora: Ora, caplog: pytest.LogCaptureFixture, tables: tuple[str, str], children: list[Child], named: tuple[str, ...]
):
    """PRD-D26, PRD-D25 on Oracle (#646): under child vectors, `check_vector_search_sync` and `check_vector_search`
    read the vector column in the child's table (a flexible `VECTOR(*, *)`): a fitting child (a vector and a NULL)
    beside a parent without the column returns True; four values in the child of other dimensions or another format,
    beside a parent whose own column holds only NULL, raise `SchemaError` with their count and the column; a child
    without the column, beside a parent with it, raises `SchemaError` naming the column and the child's table; each the same
    with `max_exact_rows` set, which has no effect under child vectors, so that no index is asked for (#691). Catches
    Oracle's refusal kept (today's `SchemaError`, which names none of these), the parent's table checked in place
    of the child's, and a WARNING that sends the app to build an index no request takes."""
    two = [(1, 'item 1', 'crimson', True), (2, 'item 2', 'crimson', True)]
    family(ora, two, children, kind='VECTOR(*, *)', tables=tables)
    outcomes = [*await checked(by_children(), ora), *await checked(by_children(max_exact_rows=100), ora)]
    assert warned(caplog) == []
    for outcome in outcomes:
        if not named:
            assert outcome is True, repr(outcome)
            continue
        assert isinstance(outcome, SchemaError), repr(outcome)
        message = str(outcome)
        assert named_in(message, *named) == [], message
        if children:
            assert re.search(r'(?<![\d.])4(?![\d.])', message), message


async def test_a_query_text_is_fused_with_the_nearest_parents_of_child_vectors_on_oracle(ora: Ora):
    """PRD-F50, PRD-D26 on Oracle (#646): with child vectors, a query text beside the query vector is fused with the
    nearest parents, each ranked once by its nearest child, through `fetch_sync` and `fetch`, as `FUSED`'s first case
    reckons it: `kiwi` answers 2, 4, 1 (parent 1, whose only child has no vector, entering through the text),
    `recordsTotal` the 6 parents and `recordsFiltered` the 3 rows kept. Catches Oracle's refusal kept (today's
    `SchemaError`), and the fusion fed child rows instead of parents."""
    family(ora, FUSION_PARENTS, FUSION_CHILDREN)
    table = by_children(distance='l2', top_k=3, full_text_search=FullTextSearch(partial(instr, table=parents)))
    for response in await answered(table, ora, request(*NAMES), **nearest(ORIGIN), query_text='kiwi'):
        assert (ids(response), response.recordsTotal, response.recordsFiltered) == ([2, 4, 1], 6, 3)


# -- a query text over a child table: a parent scores as its best child text (PRD-F50, #643) ------------------------


def child_texted(ora: Ora, shape: str) -> tuple[SQLTable, Table]:
    """tests/test_sql_vector_sqlite.py's `child_texted` on Oracle: #643's rows in ``shape``'s tables, and the table
    over them (under l2 with `top_k` 3, the base filter `team` not `violet`, `in_body` over the child texts' table and
    `child_text` naming it) and its parents' table; the vectors are the parents' own (`OWN`) or child vectors in
    `dtb_test_vec_chunks` (`FUSION_CHILDREN`), beside the texts in `dtb_test_vec_passages` (`ANOTHER`) or among them
    (`SAME`)."""
    own = shape == OWN
    ora.run(CREATE.format(kind='VECTOR(3, FLOAT32)') if own else CREATE_UNVECTORED)
    ora.run(CREATE_TEXTS)
    ora.run(CREATE_PASSAGES)
    if own:
        ora.run(INSERT, [*FUSION_STORED, *((*each, None) for each in LEFT_OUT)])
    else:
        ora.run(INSERT_PARENTS, [*FUSION_PARENTS, *LEFT_OUT])
        ora.run(INSERT_TEXTS, [(key, owner, None, vector) for key, owner, vector in FUSION_CHILDREN])
    if shape == ANOTHER:
        ora.run('INSERT INTO dtb_test_vec_passages (id, parent_id, body) VALUES (:1, :2, :3)', CHILD_TEXTS)
    else:
        ora.run(INSERT_TEXTS, [(*each, None) for each in CHILD_TEXTS])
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
async def test_a_query_text_over_child_texts_ranks_each_parent_once_by_its_best_child_on_oracle(ora: Ora, shape: str):
    """#643, PRD-F50 over a child table on Oracle (#646): with `child_text`, the text half is the parents with a
    matching child text under the base filter, the scope and the request's column search, each once and scored by its
    best text, fused by parent with the nearest rows: `kiwi` answers `CHILD_FUSED`'s reckoning, 4, 3, 2, through
    `fetch_sync` and `fetch`, `recordsTotal` the 7 parents under the base filter and the scope and `recordsFiltered`
    the 3 kept, with the parents' own vectors, and with child vectors in another table or in the texts' own (the
    vector alone answers 4, 2, 3: asserted first). Catches Oracle's refusal kept (today's `SchemaError`), and each
    mistake `CHILD_FUSED` reckons (a parent by its worst or first text, repeated per text, `top_k` cut in texts, a tie
    by the text's key, a filter left out of the text half)."""
    table, source = child_texted(ora, shape)
    params = request(*NAMES, column_search=E_TEAMS)
    scope = source.c.id != 8
    for response in await answered(table, ora, params, scope=scope, **nearest(ORIGIN)):
        precondition(ids(response) == [4, 2, 3], f'the vector alone answers {ids(response)}')
    for response in await answered(table, ora, params, scope=scope, **nearest(ORIGIN), query_text='kiwi'):
        assert (ids(response), response.recordsTotal, response.recordsFiltered) == (CHILD_FUSED, 7, 3)


async def test_a_query_text_alone_over_child_texts_ranks_each_parent_once_by_its_best_child_on_oracle(ora: Ora):
    """PRD-F50 over a child table (#643) alone (#603) on Oracle, a still-works guard of #646: with `child_text` and no
    query vector, `kiwi` is answered with the parents that have a matching child text under every filter, each once by
    its best text, at most `top_k` (3): 3, 2, 4, `recordsTotal` 7 and `recordsFiltered` 3, as on SQLite, through
    `fetch_sync` and `fetch`. Today's answer, pinned so that Oracle's new path leaves it as it is. Catches a parent
    ranked by its worst text, repeated per text, the cut taken in texts, and a filter left out."""
    _, source = child_texted(ora, OWN)
    table = SQLTable(
        source,
        COLUMNS,
        base_filter=source.c.team != 'violet',
        full_text_search=words_search(partial(in_body, table=texts), 3),
        child_text=child_text(texts),
    )
    params = request(*NAMES, column_search=E_TEAMS)
    for response in await answered(table, ora, params, scope=source.c.id != 8, query_text='kiwi'):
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
    'CREATE TABLE dtb_test_vec_chunks (id NUMBER(10) PRIMARY KEY, parent_id NUMBER(10), body VARCHAR2(40), '
    'written TIMESTAMP, embedding VECTOR(3, FLOAT32))',
    noted_table('id', with_parent=False),
    'INSERT INTO dtb_test_vec_chunks (id, parent_id, body, written, embedding) VALUES (:1, :2, :3, :4, :5)',
    lambda parent, key: parent * 100 + key,
    {},
)
#: Keyed by the parent and a position, which repeats across parents: `unique_key='position'`
POSITIONED = ChildShape(
    'CREATE TABLE dtb_test_vec_chunks (position NUMBER(10), parent_id NUMBER(10), body VARCHAR2(40), '
    'written TIMESTAMP, embedding VECTOR(*, *), PRIMARY KEY (parent_id, position))',
    noted_table('position', with_parent=True),
    'INSERT INTO dtb_test_vec_chunks (position, parent_id, body, written, embedding) VALUES (:1, :2, :3, :4, :5)',
    lambda _, key: key,
    {'unique_key': 'position'},
)
CHILD_SHAPES = [
    pytest.param(OWN_KEY, id="the child's key of one column, VECTOR(3, FLOAT32)"),
    pytest.param(POSITIONED, id="a position unique among a parent's children, VECTOR(*, *)"),
]


def noted_family(
    ora: Ora,
    shape: ChildShape,
    parent_rows: Sequence[Parent],
    children: Sequence[Noted],
    undistanced: list[float] | None,
) -> None:
    """``parent_rows`` in a new `dtb_test_vec_items` and ``children`` in a new `dtb_test_vec_chunks` of ``shape``, each
    `UNDISTANCED` vector stored as ``undistanced``, each time as a `datetime`."""
    ora.run(CREATE_UNVECTORED)
    ora.run(shape.create)
    ora.run(INSERT_PARENTS, parent_rows)
    ora.run(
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
    ora: Ora, distance: Distance
):
    """#602, PRD-D25, PRD-O10 on Oracle (#646): a table that declares `distance_column` answers a query vector, through
    `fetch_sync` and `fetch`, with each row's distance under that name, as the declared distance defines it (cosine, l2,
    the negated inner product), nearest first, under a client's order (by label) and on each page of the draw. Catches
    the distance of another metric or sign (Oracle's DOT unnegated), and a distance read from another row than its
    own."""
    table = SQLTable(
        vectors,
        COLUMNS,
        base_filter=vectors.c.active == 1,
        vector_search=VectorSearch('embedding', 3, distance=distance, top_k=4, distance_column=DISTANCE),
    )
    stored(ora, NEAR_ROWS)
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
        for response in await answered(table, ora, params, scope=vectors.c.id != 11, **nearest(QUERY)):
            assert [(each['id'], each[DISTANCE]) for each in response.data] == expected, case


@pytest.mark.parametrize('shape', CHILD_SHAPES)
@pytest.mark.parametrize(('distance', 'undistanced'), UNDISTANCED_CASES)
async def test_each_row_carries_its_nearest_usable_childs_columns_and_distance_under_every_order_and_page(
    ora: Ora, shape: ChildShape, distance: Distance, undistanced: list[float] | None
):
    """#602, PRD-D26 on Oracle (#646): under child vectors that declare child columns, each row of `fetch_sync` and
    `fetch` carries, in `to_dict()`'s JSON values, its distance and the columns of its nearest child whose distance is
    a number: a tie on distance by the child's key ascending (2's lower key, stored last), never a child whose vector
    is NULL or whose distance is NaN (3's, of the lower keys: a zero vector under cosine), with the child table's own
    key or a position unique among one parent's children (`unique_key`); nearest first, under a client's order, on a
    page from the second row; a parent with no such child (5) takes no part. Catches Oracle's refusal kept (today's
    `SchemaError`), a NaN child that wins (Oracle sorts NaN above every number, so a descending pick or `MAX` takes
    it), a child picked by the order it was stored or by the highest key, the position joined without its parent, and
    another row's fields."""
    noted_family(ora, shape, NOTED_PARENTS, NOTED_CHILDREN, undistanced)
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
        for response in await answered(table, ora, params, **nearest(QUERY)):
            assert response.to_dict()['data'] == expected, case


@pytest.mark.parametrize('shown', [False, True], ids=['the draw alone', "the nearest child's columns and distance"])
async def test_max_exact_rows_changes_nothing_under_child_vectors_on_oracle(ora: Ora, shown: bool):
    """PRD-D26, PRD-C21 on Oracle (#646, #691): with `max_exact_rows` at `top_k` (3) and more child rows than that,
    `fetch_sync` and `fetch` answer the exact 3 nearest parents by the statements a table without it sends, text for
    text, its only count the total, also where each row shows its nearest child's columns and distance (#602). Catches
    the bound honoured as on the table's own vectors (a count, then `FETCH APPROX` over child rows: of the 3 nearest,
    all are parent 1's) and the row fields' statement changed by it."""
    if shown:
        noted_family(ora, OWN_KEY, NOTED_PARENTS, NOTED_CHILDREN, None)
        best = nearest_noted(NOTED_CHILDREN, 'cosine')
        expected = sorted(best, key=lambda key: (best[key][0], key))[:3]
        plain, bounded = (by_nearest_child(OWN_KEY, top_k=3, max_exact_rows=most) for most in (None, 3))
    else:
        family(ora, BOUND_PARENTS, BOUND_CHILDREN)
        expected = nearest_parents(BOUND_CHILDREN, {1, 2, 3, 4}, 'cosine', 3)
        plain, bounded = (by_children(top_k=3, max_exact_rows=most) for most in (None, 3))
    todays = await statements_of_one_request(plain, ora, request(*NAMES), **nearest(QUERY))
    outcomes = await statements_of_one_request(bounded, ora, request(*NAMES), **nearest(QUERY))
    for (response, sent), (_, before) in zip(outcomes, todays, strict=True):
        assert ids(response) == expected
        assert len([each for each, _ in sent if COUNT.search(each)]) == 1, [each for each, _ in sent]
        assert [each for each, _ in sent] == [each for each, _ in before]


@pytest.mark.parametrize('shape', ['own column', 'child vectors'])
async def test_a_row_the_text_half_alone_finds_carries_its_own_distance_and_nearest_child_on_oracle(
    ora: Ora, shape: str
):
    """#602, PRD-F50 on Oracle (#646): with a query text beside the query vector (`FUSED`'s `kiwi`, alone and among
    `red`), each row of `fetch_sync` and `fetch` carries its distance (and its nearest child's columns) whichever half
    found it: 5, which the text alone finds among `red`, its own (9, `near 5`); 1, which the text alone finds and has
    no vector (NULL on its own column; two NULL children), None for each field. Catches a row the text half found
    given None though it has a vector, and a row without a vector given a distance or a child's columns."""
    if shape == 'own column':
        stored(ora, FUSION_STORED)
        table = fusing(distance_column=DISTANCE)
        shown: tuple[str, ...] = (DISTANCE,)
    else:
        noted_family(ora, OWN_KEY, FUSION_PARENTS, FUSION_NOTED, None)
        table = by_nearest_child(
            OWN_KEY, distance='l2', top_k=3, full_text_search=FullTextSearch(partial(instr, table=parents))
        )
        shown = (DISTANCE, 'chunk_text')
    red = {'team': {'value': 'red'}}
    for column_search, keys in (({}, [2, 4, 1]), (red, [2, 5, 3])):
        reckoned = {key: (close_to(FUSION_GAPS[key]), None if key == 1 else f'near {key}') for key in keys}
        expected = [(key, *reckoned[key][: len(shown)]) for key in keys]
        params = request(*NAMES, column_search=column_search)
        for response in await answered(table, ora, params, **nearest(ORIGIN), query_text='kiwi'):
            assert [(each['id'], *(each[name] for name in shown)) for each in response.data] == expected


async def test_a_row_the_text_half_alone_finds_with_only_a_zero_vector_carries_none_under_cosine_on_oracle(ora: Ora):
    """#602, PRD-D26, PRD-F50 on Oracle (#646): under cosine, `kiwi`, whose only child vector is the zero vector (NaN),
    is found by its text alone and `fig` by the vector: `kiwi`'s row carries None for the distance and for the child's
    text, through `fetch_sync` and `fetch`. Catches the zero vector's child shown as the nearest one."""
    children: list[Noted] = [
        (1, 1, 'zero', '2024-01-01 10:30:00', UNDISTANCED),
        (1, 2, 'near', '2024-02-01 10:30:00', [2, 1, 0]),
    ]
    noted_family(ora, OWN_KEY, [(1, 'kiwi', 'red', True), (2, 'fig', 'red', True)], children, [0, 0, 0])
    table = by_nearest_child(OWN_KEY, top_k=3, full_text_search=FullTextSearch(partial(instr, table=parents)))
    gap = close_to(pgvector_distance('cosine', [2, 1, 0], [1, 0, 0]))
    for response in await answered(table, ora, request(*NAMES), **nearest([1, 0, 0]), query_text='kiwi'):
        shown = [(each['id'], each[DISTANCE], each['chunk_text']) for each in response.data]
        assert shown == [(2, gap, 'near'), (1, None, None)]


# -- docs/databases.md's Oracle Text recipe, as printed (PRD-F50, #694) -----------------------------------------------

DATABASES = (Path(__file__).parents[1] / 'docs' / 'databases.md').read_text()
#: The reason a test of the Oracle Text recipe does not run on an Oracle server without Oracle Text, said in its skip
NO_ORACLE_TEXT = (
    'this test needs Oracle Text (the CTXSYS schema), which this Oracle server does not have, as '
    "gvenzl/oracle-free's slim images do not: run it on the regular image"
)
#: The index an adopter creates for the recipe: it is synchronised on each commit, so a committed row is found at once
TEXT_INDEX = (
    "CREATE INDEX {table}_text ON {table} ({column}) INDEXTYPE IS CTXSYS.CONTEXT PARAMETERS ('SYNC (ON COMMIT)')"
)
#: Oracle Text's reserved words, each an operator of CONTAINS when it is typed bare; `and`, `or` and `not` are apart,
#: as they are also stopwords of the default index, which holds none of them
RESERVED_WORDS = [
    'about',
    'accum',
    'bt',
    'btg',
    'bti',
    'btp',
    'equiv',
    'fuzzy',
    'haspath',
    'inpath',
    'mdata',
    'mnot',
    'minus',
    'near',
    'nt',
    'ntg',
    'nti',
    'ntp',
    'pt',
    'rt',
    'sdata',
    'sqe',
    'syn',
    'tr',
    'trsyn',
    'tt',
    'within',
]
STOPPED_RESERVED_WORDS = ['and', 'not', 'or']


def filled(piece: str) -> str:
    """``piece`` repeated to the longest query text, 1,000 code points."""
    return (piece * 1000)[:1000]


#: What a user can type that CONTAINS reads as something else than words: every ASCII punctuation character (CONTAINS's
#: operators are among them) alone, between two words and inside a word; each reserved word; a closing brace inside a
#: word; zero-width characters, which Python does not strip and which may leave no word once escaped; only
#: punctuation; non-Latin text; and texts of 1,000 code points
CONTAINS_TEXTS = [
    *(shape.format(each) for each in string.punctuation for shape in ('{}', 'kiwi {} fig', 'ki{}wi')),
    *RESERVED_WORDS,
    *STOPPED_RESERVED_WORDS,
    *(word.upper() for word in (*RESERVED_WORDS, *STOPPED_RESERVED_WORDS)),
    *('x}y', 'kiwi}', '}kiwi', '{kiwi}', '}}', '{}', '}{', 'a} OR {b'),
    *('\u200b', '\ufeff', '\u200b \u200b', 'kiwi \u200b'),
    *(string.punctuation, '.,;:', '\uff0c\u3002\uff01\uff1f', '\u00ab\u00bb\u201c\u201d \u2014'),
    *('中文测试', 'Ελληνικά κείμενο', 'हिन्दी भाषा', 'العربية', 'ไทย ภาษา', '\U0001f95d'),
    *map(filled, ['{', '} ', 'a,', 'ab ', 'kiwi ', '中', string.punctuation]),
    ' '.join(f'w{n}' for n in range(400))[:1000],
]


def oracle_text_recipe(column: Any) -> Callable[[Any], Any]:
    """`by_words` of docs/databases.md's Oracle Text recipe, its one Python block that calls `func.contains`, run as
    printed with `documents_table.c.title` (or `.body`) bound to ``column``; a table the block builds after its callable
    (`documents = SQLTable(...)`) is the guide's example and is not run."""
    blocks = [each for each in re.findall(r'```python\n(.*?)```', DATABASES, re.DOTALL) if 'func.contains(' in each]
    precondition(len(blocks) == 1, f'docs/databases.md holds {len(blocks)} blocks of the Oracle Text recipe')
    documents = SimpleNamespace(c=SimpleNamespace(title=column, body=column))
    scope: dict[str, Any] = {'__name__': 'recipe', 'documents_table': documents}
    exec(compile(blocks[0].split('documents = SQLTable(')[0], 'docs/databases.md', 'exec'), scope)  # noqa: S102
    return scope['by_words']


@pytest.fixture
def oracle_text(ora: Ora) -> Ora:
    """`ora` on a server with Oracle Text; on one without it the test skips, saying so (`NO_ORACLE_TEXT`), unless
    DTB_REQUIRE_ORACLE_TEXT=1."""
    if ora.found("SELECT COUNT(*) FROM all_users WHERE username = 'CTXSYS'") != [1]:
        if os.environ.get('DTB_REQUIRE_ORACLE_TEXT') == '1':
            pytest.fail(f'DTB_REQUIRE_ORACLE_TEXT is set, and {NO_ORACLE_TEXT}')
        pytest.skip(NO_ORACLE_TEXT)
    return ora


def labelled(ora: Ora, labels: Sequence[str]) -> SQLTable:
    """`vectors` over rows of ``labels``, keyed from 1, their labels indexed for Oracle Text, ranked by the recipe."""
    stored(ora, [row(key, 'crimson', None, label=label) for key, label in enumerate(labels, 1)])
    ora.run(TEXT_INDEX.format(table='dtb_test_vec_items', column='label'))
    return SQLTable(vectors, COLUMNS, full_text_search=FullTextSearch(oracle_text_recipe(vectors.c.label)))


async def found_by(table: SQLTable, ora: Ora, words: str) -> list[list[int]]:
    """The keys `fetch_sync` and `fetch` answer for the query text ``words`` alone, in their order."""
    return [ids(response) for response in await answered(table, ora, request(*NAMES), query_text=words)]


async def test_the_oracle_text_recipe_as_printed_orders_a_text_alone_and_a_fusion_by_its_score(oracle_text: Ora):
    """PRD-F50, PRD-O11 (#694): docs/databases.md's Oracle Text recipe, run as printed over a CONTEXT index on the
    labels, ranks a sentence that holds `kiwi` among words no label holds by SCORE, the more often a label says `kiwi`
    the better (`KIWI_RANKED`): alone 3, 1, 5, and fused under l2 with the nearest rows 4, 2, 3 it is 3, 4, 2, through
    `fetch_sync` and `fetch`. Catches a documentation without the recipe or whose recipe no longer runs as printed, a
    CONTAINS label bound instead of rendered (ORA-29909), one that the statement repeats (ORA-29907), a score that is
    constant (alone 1, 3, 5) or negated (5, 1, 3), and a condition that keeps rows without the word."""
    ora = oracle_text
    stored(ora, [(each['id'], each['label'], each['team'], each['active'], each['v']) for each in KIWI_RANKED])
    ora.run(TEXT_INDEX.format(table='dtb_test_vec_items', column='label'))
    table = fusing(oracle_text_recipe(vectors.c.label))
    for keywords, expected in ((dict[str, Any](), [3, 1, 5]), (nearest(ORIGIN), [3, 4, 2])):
        for response in await answered(table, ora, request(*NAMES), query_text=KIWI_SENTENCE, **keywords):
            assert (ids(response), response.recordsTotal, response.recordsFiltered) == (expected, 5, 3), keywords


async def test_the_oracle_text_recipe_as_printed_orders_rows_by_their_best_child_texts_score(oracle_text: Ora):
    """PRD-F50 over a child table (#643, #694): the recipe as printed over a CONTEXT index on the child texts, under
    `child_text`, scores each row by its best child's SCORE: alone, `kiwi` answers 3, 2, 4 (`CHILD_WORDS`; Oracle's
    own scores are asserted first), and fused with the nearest rows 4, 2, 3 it is 4, 3, 2, through `fetch_sync` and
    `fetch`. Catches a recipe whose SCORE cannot be grouped to the row (Oracle's error fails the request), and a text
    half over child texts that is not ordered by the score (by the key: alone 1, 2, 3)."""
    ora = oracle_text
    ora.run(CREATE.format(kind='VECTOR(3, FLOAT32)'))
    ora.run(INSERT, FUSION_STORED)
    ora.run(CREATE_TEXTS)
    ora.run(INSERT_TEXTS, [(*each, None) for each in CHILD_WORDS])
    ora.run(TEXT_INDEX.format(table='dtb_test_vec_chunks', column='body'))
    best = ora.found(
        "SELECT parent_id FROM dtb_test_vec_chunks WHERE CONTAINS(body, '{kiwi}', 1) > 0 "
        'GROUP BY parent_id ORDER BY MAX(SCORE(1)) DESC, parent_id'
    )
    precondition(best == [3, 2, 4, 6, 1, 5], f'Oracle Text ranks the parents otherwise: {best}')
    table = SQLTable(
        vectors,
        COLUMNS,
        vector_search=VectorSearch('embedding', 3, distance='l2', top_k=3),
        full_text_search=FullTextSearch(oracle_text_recipe(texts.c.body)),
        child_text=child_text(texts),
    )
    for keywords, expected in ((dict[str, Any](), [3, 2, 4]), (nearest(ORIGIN), [4, 3, 2])):
        for response in await answered(table, ora, request(*NAMES), query_text='kiwi', **keywords):
            assert (ids(response), response.recordsTotal, response.recordsFiltered) == (expected, 6, 3), keywords


async def test_the_oracle_text_recipe_as_printed_finds_a_sentence_by_any_one_of_its_words(oracle_text: Ora):
    """PRD-F50 (#694): a sentence finds every row that holds any one of its words that is no stopword, and no other,
    and a word that comes after 255 spaces is read, through `fetch_sync` and `fetch`. Catches a recipe that asks for
    every word or for the words as one phrase (no row), and one that cuts the typed text at 255 before it drops the
    spaces that lead it."""
    table = labelled(oracle_text, ['kiwi', 'green', 'ripe', 'sweet', 'plum'])
    for found in await found_by(table, oracle_text, KIWI_SENTENCE):
        assert sorted(found) == [1, 2, 3, 4]
    for found in await found_by(table, oracle_text, LATE_WORD):
        assert found == [1]


async def test_the_oracle_text_recipe_as_printed_counts_a_repeated_word_once(oracle_text: Ora):
    """PRD-F50 (#694): a text that repeats a word ranks as the text that says it once: `fig kiwi`,
    `kiwi kiwi kiwi fig`, the same in three cases and the same with punctuation around the words all answer the label
    that says `fig` three times before the label `kiwi`, through `fetch_sync` and `fetch`. Catches a recipe that passes
    each repeat to ACCUM, which counts it as another word matched and ranks the rows of the word typed most often first,
    and one that takes `Kiwi`, `kiwi` and `kiwi,`, one word to the index, for different words."""
    table = labelled(oracle_text, ['kiwi', 'fig fig fig'])
    for words in ('fig kiwi', 'kiwi kiwi kiwi fig', 'Kiwi kiwi KIWI fig', 'kiwi, kiwi. "kiwi" fig!'):
        for found in await found_by(table, oracle_text, words):
            assert found == [2, 1], words


async def test_the_oracle_text_recipe_as_printed_answers_whatever_a_user_types(oracle_text: Ora):
    """PRD-F50 (#694): each text of the other recipes' lists (`FTS5_TEXTS`, `PG_ODD_TEXTS`, `LATE_WORD`) and of
    `CONTAINS_TEXTS` is answered by `fetch_sync` and `fetch` without an exception or an error code. Catches a word that
    reaches CONTAINS as its syntax (DRG-50901 and its kind fail the request): a word not put in braces, a closing brace
    not doubled, and a text with no word left that becomes `{}`. It cannot see a character or a text outside these
    lists."""
    ora = oracle_text
    table = labelled(ora, ['kiwi', 'fig'])
    failed: list[tuple[str, str]] = []
    for words in [*FTS5_TEXTS, *PG_ODD_TEXTS, LATE_WORD, *CONTAINS_TEXTS]:
        outcomes = await refused(table, ora, request(*NAMES), query_text=words)
        raising = [repr(each).split('\\n')[0][:160] for each in outcomes if each is not None]
        if not raising:
            responses = await answered(table, ora, request(*NAMES), query_text=words)
            raising = [str(each.errorCode) for each in responses if each.errorCode is not None]
        failed += [(words[:20], each) for each in raising[:1]]
    assert failed == []


@pytest.mark.parametrize('sort', ['GENERIC_M_CI', 'GENERIC_M_AI', 'UCA1210_DUCET_CI', 'UCA1210_DUCET_AI'])
async def test_the_oracle_text_recipe_as_printed_answers_alike_under_a_session_that_compares_linguistically(
    oracle_text: Ora, sort: str
):
    """PRD-F50 (#694): in a session whose `NLS_COMP` is `LINGUISTIC` and whose ``sort`` ignores case or accents, and so
    punctuation, the recipe finds what it finds in any other: each word of `kiwi, fig`, a word that holds a closing
    brace, the number `1.5`, and nothing for a word after the first 255 characters, through `fetch_sync` and `fetch`.
    Catches a function that follows the session's sort, one for each `COLLATE` of the recipe: a REPLACE of the space
    that also takes the JSON's brackets, so every text finds nothing; a REPLACE of the closing brace that also takes the
    point of `1.5`; and a TRIM that drops the 255 leading points, so `kiwi` is among the first 255 characters."""
    ora = oracle_text
    table = labelled(ora, ['kiwi', 'fig', 'x}y', 'y x', '1.5'])

    def linguistic(connection: Any, _record: object) -> None:
        cursor = connection.cursor()
        cursor.execute('ALTER SESSION SET NLS_COMP = LINGUISTIC')
        cursor.execute(f'ALTER SESSION SET NLS_SORT = {sort}')
        cursor.close()

    for each in (ora.engine, ora.async_engine.sync_engine):
        each.dispose()  # a connection opened before the listener would keep its settings
        event.listen(each, 'connect', linguistic)
    precondition(ora.found("SELECT 1 FROM dual WHERE 'kiwi' = 'KIWI'") == [1], 'the session does not ignore case')
    for words, expected in (
        ('kiwi, fig', [1, 2]),
        ('x}y', [3]),
        ('"x}y" (kiwi)', [1, 3]),
        ('1.5', [5]),
        ('.' * 255 + ' kiwi', []),
    ):
        for found in await found_by(table, ora, words):
            assert sorted(found) == expected, words


async def test_the_oracle_text_recipe_as_printed_splits_words_at_a_no_break_space(oracle_text: Ora):
    """PRD-F50 (#694): `fig` and `kiwi` with a no-break space (U+00A0) between them, as pasted from a web page, find the
    rows of either word, through `fetch_sync` and `fetch`. Catches a recipe that splits at `[[:space:]]` alone, which
    does not hold that character: the two words are then one phrase, which no row says."""
    table = labelled(oracle_text, ['kiwi', 'fig'])
    for found in await found_by(table, oracle_text, 'fig\u00a0kiwi'):
        assert sorted(found) == [1, 2]


async def test_the_oracle_text_recipe_as_printed_searches_a_reserved_word_as_a_word(oracle_text: Ora):
    """PRD-F50 (#694): a reserved word of CONTAINS typed alone, in either case, finds the row that holds it as a word,
    and that row alone (`near` and every other one the default index holds), through `fetch_sync` and `fetch`. Catches a
    recipe that keeps CONTAINS from raising by dropping the word or what it matches."""
    table = labelled(oracle_text, [f'item {word}' for word in RESERVED_WORDS])
    wrong: list[tuple[str, list[int]]] = []
    for key, word in enumerate(RESERVED_WORDS, 1):
        for typed in (word, word.upper()):
            wrong += [(typed, found) for found in await found_by(table, oracle_text, typed) if found != [key]]
    assert wrong == []


async def test_under_the_oracle_text_recipe_words_joined_by_punctuation_are_one_phrase(oracle_text: Ora):
    """PRD-F50 (#694), the limit docs/databases.md states: `kiwi,fig`, without a space, finds the label that says the
    two words in that order, and no row that holds one of them or both otherwise, while `kiwi, fig` finds every one.
    Catches a documentation that promises the phrase beside a recipe that splits at punctuation."""
    table = labelled(oracle_text, ['kiwi fig', 'fig kiwi', 'kiwi', 'fig'])
    for found in await found_by(table, oracle_text, 'kiwi,fig'):
        assert found == [1]
    for found in await found_by(table, oracle_text, 'kiwi, fig'):
        assert sorted(found) == [1, 2, 3, 4]


async def test_under_the_oracle_text_recipe_a_text_of_stopwords_alone_finds_nothing(oracle_text: Ora):
    """PRD-F50 (#694), the limit docs/databases.md states: a text of stopwords alone finds no row, though the labels
    hold those words, while a stopword beside another word leaves that word to be found. Catches a documentation that
    promises this beside a recipe that falls back to every row or to a substring search, and a stopword that keeps the
    other words from matching."""
    table = labelled(oracle_text, ['the plum', 'the and of'])
    for found in await found_by(table, oracle_text, 'the and of'):
        assert found == []
    for found in await found_by(table, oracle_text, 'the plum'):
        assert found == [1]


# -- docs/usage.md's graph data inside a SQL database, as printed (#735) ----------------------------------------------


def people(engine: Ora) -> dict[str, Any]:
    """docs/usage.md's tables and property graph for Oracle, created by its own SQL with `PEOPLE` and `KNOWS` in them, and
    the names its Python defines over them."""
    engine.run('DROP PROPERTY GRAPH IF EXISTS dtb_test_graph_people')
    for name in ('dtb_test_graph_knows', 'dtb_test_graph_person'):
        engine.run(f'DROP TABLE IF EXISTS {name} PURGE')
    for statement in ddl('Oracle'):
        engine.run(statement)
    engine.run('INSERT INTO dtb_test_graph_person (id, name, age, team) VALUES (:1, :2, :3, :4)', PEOPLE)
    edges = [(key, *edge) for key, edge in enumerate(KNOWS, 1)]
    engine.run('INSERT INTO dtb_test_graph_knows (id, person_id, friend_id, since) VALUES (:1, :2, :3, :4)', edges)
    return declared('Oracle')


async def test_a_pattern_over_an_oracle_property_graph_is_searched_ordered_paged_counted_and_listed(ora: Ora):
    """PRD-D11, PRD-F23, PRD-F26, PRD-O3, PRD-O6, PRD-R8 (#735): docs/usage.md's `friends_table`, run as printed over
    an Oracle property graph (`GRAPH_TABLE`), answers each of `PAIR_CASES` through `fetch_sync` and `fetch`: the page, the search, a
    condition on the edge's own column, "empty", both directions with a person of no age lowest and ties by the pair,
    and the team pane's entries with their totals and counts. Catches a recipe that no longer runs as printed (its SQL,
    its columns' names or types), and a source of SQL text that the library wraps, counts or groups wrongly."""
    recipe = people(ora)
    for case, params, pairs, matched in PAIR_CASES:
        for response in await answered(recipe['friends_table'], ora, params):
            assert rows(response, 'person_id', 'friend_id') == pairs, case
            assert (response.recordsTotal, response.recordsFiltered) == (5, matched), case
    for response in await answered(recipe['friends_table'], ora, request(*FRIEND_NAMES, **PANES)):
        assert panes(response) == PAIR_PANES


async def test_a_person_of_a_property_graph_known_three_times_is_one_row_only_where_the_select_gives_each_once(
    ora: Ora,
):
    """PRD-D11 (#735): the trap docs/usage.md states, and its way out as printed. Over the pairs with
    `unique_key='friend_id'`, which is not unique, nothing raises, and the three people somebody knows are counted as 5,
    Cy (3) in three rows; `known_table` counts 3 and shows Cy once, and its pane counts `red` once. Without a key the
    table is refused. Catches a guide whose wrong count is not real, and a `known` that does not give each person
    once."""
    recipe = people(ora)
    known = [Column('friend_id'), Column('name'), Column('age'), Column('team', options=True)]
    params = request(*KNOWN_NAMES, **PANES)
    wrong = SQLTable(recipe['friends'], known, unique_key='friend_id')
    for response in await answered(wrong, ora, request(*KNOWN_NAMES)):
        assert (response.recordsTotal, rows(response, 'friend_id')) == (5, [(2,), (3,), (3,), (3,), (4,)])
    for response in await answered(recipe['known_table'], ora, request(*KNOWN_NAMES)):
        assert (response.recordsTotal, rows(response, 'friend_id')) == (3, [(2,), (3,), (4,)])
    for table, expected in ((wrong, PAIR_PANES), (recipe['known_table'], KNOWN_PANES)):
        for response in await answered(table, ora, params):
            assert panes(response) == expected
    assert 'unique_key' in str(raised(lambda: SQLTable(recipe['friends'], known)))


async def test_a_scope_on_the_start_of_a_pattern_of_a_property_graph_answers_one_persons_friends(ora: Ora):
    """PRD-F31 (#735): docs/usage.md's `friends_of` as printed: Ann's (1) friends are Bob and Cy, and the total is
    theirs, 2. Catches a scope that does not reach the select's own column, and a total over every person."""
    recipe = people(ora)
    async with AsyncSession(ora.async_engine) as session:
        answer = await recipe['friends_of'](request(*FRIEND_NAMES), session, 1)
    assert (answer['recordsTotal'], [row['name'] for row in answer['data']]) == (2, ['Bob', 'Cy'])
