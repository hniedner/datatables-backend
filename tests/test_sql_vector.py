"""Search by meaning on the SQL backend through the public API (PRD-D25, PRD-F49, PRD-O10, PRD-C21, PRD-C11, #553).

Two parts. The first needs no vector database and runs on every leg, in memory: `VectorSearch`'s refusals when it is
built (PRD-D25), and the refusals of `fetch` and `fetch_sync` that come before any query (PRD-F49, and PRD-D25's
database without vectors). PRD-D25 orders them: the app's mistakes of PRD-F49 (`ranked` beside a query vector, a table
without a vector column, the vector itself, the table's unique key) come before the `SchemaError` of a database the
library runs no search by meaning on, and they are found on SQLite (which runs one through sqlite-vec since #640:
tests/test_sql_vector_sqlite.py) before any statement; a vector the rules accept reaches the refusal of a database
without vectors, which runs on a stand-in, SQLite's dialect under MySQL's name (`NoVectors`), and that is how the
tests below tell an accepted vector from a refused one. The declaration check's refusals before any statement
(PRD-D25: a table without `vector_search`, a database without vectors) run there too, SQLTable's and DjangoTable's
(whose SQLite keeps refusing, #640), and so do
the vector paths DjangoTable takes as child vectors and refuses when it is built (PRD-D26, over the models `Folder` and
`Leaf`, whose tables are never created), and so are the nearest child's columns and filter it takes and refuses (#682).

The second runs on PostgreSQL with pgvector only (`ON_PGVECTOR`; on any other leg each test skips, saying why): the
exact side below `max_exact_rows` where a forced index would miss rows, NULL and zero vectors in the count that decides
the side, the key column's own order for a tie on either side, every key column type through the draw's keys, each
accepted form of a vector, the user's mistakes beside a vector answered before any statement (PRD-A6, PRD-C11), the
count of rows kept deciding a request for all rows, the total cache, the side `None` chooses, the short answer above
the bound (PRD-C21), a filter whose rows lie far from the query (the probe, the exact answer up to a ceiling and the
index's above it, also for a filter inside the table's source, #704), a declared extension schema, both draws under `vector_type='halfvec'` (#576), DjangoTable's query
vector and its child vectors (PRD-D26: `VecDocument` and `VecChunk` over `parents` and `chunks`) with the nearest
visible chunk's columns (#682, over `shown_chunks`), SearchPanes within the nearest rows (PRD-R8),
two engine facts the evaluator and the short answer lean on, and the declaration check, `check_vector_search` and
`check_vector_search_sync` (PRD-D25), SQLTable's and DjangoTable's, against what the catalogue and the settings
hold, and docs/usage.md's route of a search by meaning as written, and a query text fused with the nearest rows (PRD-F50,
PRD-O11: the fused order, filters, counts, paging, panes, the total cache, the reading of the text, DjangoTable's
answer, a text half over a child table's tsvectors (#643); `FUSED` holds each case's reckoning; the refusals of its
declaration, `ChildText`'s and `top_k`'s among them, and of the app's mistakes run on every leg, on SQLite, as the
first part's do; a query text alone, #603, is answered in tests/test_sql_ranked.py on every dialect and in
tests/test_sql_vector_sqlite.py with SQLite's FTS5 and child texts). Each setup that a test leans
on is asserted first with `precondition`, whose `Failed` no xfail names. The reference property's vector leg
(tests/test_reference_properties.py) holds the answer against the filters, the order, NULL and zero vectors and the
bound in combinations these tests do not list.

The tables: `dtb_test_vec_items`, `dtb_test_vec_keys` and `dtb_test_vec_chunks`, the child table of child vectors
(PRD-D26) and of child texts (#643), (tests/conftest.py, PGVECTOR_TABLES), created only by the tests of the second part; the first part's are never created, so a refusal that came after a statement fails as the database's
missing table too. The extension schema's tests own the database `dtb_test_vec_ext` on the leg's server
(`EXTENSION_DATABASE`, created when it is missing), its schema `Ext-Vec` with pgvector, and its `dtb_test_vec_items`,
in `public` and in `Ext-Vec`. The declaration check's tests create `dtb_test_vec_items` in raw SQL as each case needs
it (one as a partitioned table with the partition `dtb_test_vec_items_part`), and a temporary view
`dtb_test_vec_view` in a session's own transaction, which ends with it; one drops pgvector in its own transaction and
rolls it back. DjangoTable's check of a forward path creates `dtb_test_vec_keys` in raw SQL, as its model `VecLink`
reads it.

The tests of a refusal on the server, of DjangoTable's and of the declaration check assert on what `raised` (or
`checked_sync`) returns, never with
`pytest.raises`, so an answer where the library should raise fails by an `AssertionError` that shows what came
instead.
"""

from collections.abc import AsyncIterator
from collections.abc import Awaitable
from collections.abc import Callable
from collections.abc import Iterable
from collections.abc import Iterator
from collections.abc import Sequence
from dataclasses import FrozenInstanceError
from dataclasses import dataclass
from dataclasses import field
from decimal import Decimal
from fractions import Fraction
from itertools import pairwise
import json
import logging
import math
import numbers
from pathlib import Path
import pickle
import re
from types import SimpleNamespace
from typing import Any
from typing import ClassVar
from typing import SupportsFloat
from typing import cast
from typing import override
import uuid

import pytest
from sqlalchemy import CHAR
from sqlalchemy import BindParameter
from sqlalchemy import Boolean
from sqlalchemy import Column as SQLColumn
from sqlalchemy import Date
from sqlalchemy import Engine
from sqlalchemy import Integer
from sqlalchemy import MetaData
from sqlalchemy import String
from sqlalchemy import Table
from sqlalchemy import TextClause
from sqlalchemy import Uuid
from sqlalchemy import and_
from sqlalchemy import bindparam
from sqlalchemy import create_engine
from sqlalchemy import event
from sqlalchemy import func
from sqlalchemy import select
from sqlalchemy import text
from sqlalchemy.dialects import registry
from sqlalchemy.dialects.postgresql import TSVECTOR
from sqlalchemy.dialects.sqlite.aiosqlite import SQLiteDialect_aiosqlite
from sqlalchemy.dialects.sqlite.pysqlite import SQLiteDialect_pysqlite
from sqlalchemy.engine import Connection
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import StatementError
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool
from sqlalchemy.types import TypeDecorator
from sqlalchemy.types import TypeEngine

from datatables_backend import Column
from datatables_backend import DTParams
from datatables_backend import FullTextSearch
from datatables_backend import SchemaError
from datatables_backend import VectorSearch
from datatables_backend import columns as columns_module
from datatables_backend import parse_request
from datatables_backend._sqlalchemy import vector as vector_module
from datatables_backend.sqlalchemy import ChildText
from datatables_backend.sqlalchemy import ChildVectors
from datatables_backend.sqlalchemy import SQLTable

from .conftest import DJANGO_ON_POSTGRESQL
from .conftest import ON_PGVECTOR
from .conftest import SQL_URLS
from .conftest import Store
from .conftest import Vector
from .conftest import async_engine
from .conftest import by_child_text
from .conftest import criterion
from .conftest import logged_text
from .conftest import nearest
from .conftest import ranking
from .conftest import request
from .conftest import words_search
from .reference_evaluator import Answer
from .reference_evaluator import Beside
from .reference_evaluator import Distance
from .reference_evaluator import Nearest
from .reference_evaluator import evaluate
from .reference_evaluator import pgvector_distance
from .test_sql import BUDGET
from .test_sql import CASCADE
from .test_sql import PANE_OPTIONS
from .test_sql import ids
from .test_sql import listed
from .test_sql_ranked import KeyCase
from .test_sql_ranked import key_cases

# The xfail of a behaviour a later part builds names the exception its test fails with until it lands (a part that
# leaves another exception behind changes the mark). A test's setup that does not hold calls `precondition`, whose
# `Failed` no `raises=` names, so a broken setup is a failure, never an xfail

#: The table of the tests: a key, a label, a team, a flag and a vector of 3 dimensions. The first part never creates it
items = Table(
    'dtb_test_vec_items',
    MetaData(),
    SQLColumn('id', Integer, primary_key=True, autoincrement=False),
    SQLColumn('label', String(20)),
    SQLColumn('team', String(10)),
    SQLColumn('active', Boolean),
    SQLColumn('v', Vector(3)),
)
ITEM_COLUMNS = [Column('id'), Column('label'), Column('team')]
ITEM_NAMES = ('id', 'label', 'team')


def searching(dimensions: int = 3, **options: Any) -> SQLTable:
    """`items` declaring its vector column `v` of 3 dimensions (or ``dimensions``), with ``options`` (PRD-D25)."""
    return SQLTable(items, ITEM_COLUMNS, vector_search=VectorSearch('v', dimensions, **options))


#: The parents of child vectors (PRD-D26): `items`' key, label and team, and no vector column of their own
parents = Table(
    'dtb_test_vec_items',
    MetaData(),
    SQLColumn('id', Integer, primary_key=True, autoincrement=False),
    SQLColumn('label', String(20)),
    SQLColumn('team', String(10)),
)
#: Their child table: any number of vectors per parent, `parent_id` holding the parent's key. The first part never
#: creates it
chunks = Table(
    'dtb_test_vec_chunks',
    MetaData(),
    SQLColumn('id', Integer, primary_key=True, autoincrement=False),
    SQLColumn('parent_id', Integer),
    SQLColumn('embedding', Vector(3)),
)


def child_vectors(source: object = chunks, parent_key: object = 'parent_id') -> Any:
    """`ChildVectors(source, parent_key)` (PRD-D26), `chunks` under its `parent_id` by default."""
    return ChildVectors(cast('Any', source), cast('Any', parent_key))


def by_children(**options: Any) -> SQLTable:
    """`parents` ranked by their nearest vector in `chunks`' column `embedding` of 3 dimensions, with ``options``
    (PRD-D26): the field names the child's column, which `parents` lacks."""
    return SQLTable(
        parents, ITEM_COLUMNS, vector_search=VectorSearch('embedding', 3, **options), child_vectors=child_vectors()
    )


#: `chunks` with a text of each child row, `body` (#602: the nearest child's columns shown with the row)
noted_chunks = Table(
    'dtb_test_vec_chunks',
    MetaData(),
    SQLColumn('id', Integer, primary_key=True, autoincrement=False),
    SQLColumn('parent_id', Integer),
    SQLColumn('body', String(40)),
    SQLColumn('embedding', Vector(3)),
)
#: The same child rows keyed by their parent and a position, which repeats across parents: a key of two columns
positioned_chunks = Table(
    'dtb_test_vec_chunks',
    MetaData(),
    SQLColumn('parent_id', Integer, primary_key=True, autoincrement=False),
    SQLColumn('position', Integer, primary_key=True, autoincrement=False),
    SQLColumn('body', String(40)),
    SQLColumn('embedding', Vector(3)),
)
#: The row field of each row's distance to the query vector (#602), and the nearest child's text shown as `chunk_text`
DISTANCE = 'distance'
CHUNK_TEXT = Column('chunk_text', field='body')


def noted_by(*columns: Any, source: Table = noted_chunks, **options: Any) -> SQLTable:
    """`parents` over child vectors in ``source`` (`noted_chunks`) that show ``columns`` of the nearest child (#602);
    ``options`` go to `ChildVectors` (`unique_key`), to the table (`full_text_search`, `base_filter`) and to `VectorSearch` (the
    rest)."""
    child = {'unique_key': options.pop('unique_key')} if 'unique_key' in options else {}
    own = {name: options.pop(name) for name in ('full_text_search', 'base_filter') if name in options}
    return SQLTable(
        parents,
        ITEM_COLUMNS,
        vector_search=VectorSearch('embedding', 3, **options),
        child_vectors=ChildVectors(cast('Any', source), 'parent_id', columns=columns, **child),
        **own,
    )


#: What a child column declared searchable or orderable may raise when the table is built (#602): the declaration's
#: own `TypeError` or `ValueError`, or the table's `SchemaError`; the message names the column
REFUSED = (TypeError, ValueError, SchemaError)


#: A child table of texts (PRD-F50 over a child table, #643): `parent_id` holding the parent's key, `body` its text and
#: `words` the tsvector PostgreSQL generates from it. Only `test_a_query_text_over_child_tsvectors_...` creates it
chunk_texts = Table(
    'dtb_test_vec_chunks',
    MetaData(),
    SQLColumn('id', Integer, primary_key=True, autoincrement=False),
    SQLColumn('parent_id', Integer),
    SQLColumn('body', String(40)),
    SQLColumn('words', TSVECTOR),
)


def child_text(source: object = chunk_texts, parent_key: object = 'parent_id') -> Any:
    """`ChildText(source, parent_key)` (#643), `chunk_texts` under its `parent_id` by default."""
    return ChildText(cast('Any', source), cast('Any', parent_key))


def at_chunk_position(text: Any) -> tuple[Any, Any]:
    """`at_position` over `chunk_texts`' `body`: a child row matches where its body holds the text, nearer its start
    scoring higher."""
    position = func.strpos(chunk_texts.c.body, text, type_=Integer)
    return position > 0, -position


# -- the first part: refusals before any query, on SQLite (PRD-D25, PRD-F49) ---------------------------------------


@dataclass
class Sessions:
    """A sync and an async session, and every statement either sends."""

    session: Session
    async_session: AsyncSession
    sent: list[str] = field(default_factory=list)


class NoVectors(SQLiteDialect_pysqlite):
    """SQLite's dialect under the name of a database the library runs no search by meaning on (MySQL, #640), so that
    the refusal of such a database runs on every leg, in memory: a stand-in, as no leg's default run has another
    driver. Nothing of it but its name, and `is_mariadb`, False as SQLAlchemy's MySQL dialect has it on a MySQL server
    (MariaDB's search by meaning runs under the same name, #649), is read before the refusal, and a statement sent
    fails as the missing table."""

    name = 'mysql'
    is_mariadb = False
    supports_statement_cache = True


class AsyncNoVectors(SQLiteDialect_aiosqlite):
    """`NoVectors` for aiosqlite."""

    name = 'mysql'
    is_mariadb = False
    supports_statement_cache = True


registry.register('dtb_no_vectors.pysqlite', __name__, 'NoVectors')
registry.register('dtb_no_vectors.aiosqlite', __name__, 'AsyncNoVectors')


def stand_in(name: str, version: tuple[int, ...] | None = None, *, reached: bool = True) -> Engine:
    """SQLite in memory whose dialect goes by the ``name`` of another database, so that what the library decides by the
    dialect, and the plain SQL it sends there, runs on every leg. Its first connection tells the dialect ``version``;
    where it is not ``reached``, ``version`` is known already and every connection fails, as to a server that is
    down."""

    def refuse() -> Any:
        raise ConnectionError('no server answers')

    engine = create_engine('sqlite://') if reached else create_engine('sqlite://', creator=refuse)
    dialect = cast('Any', engine.dialect)
    dialect.name = name
    dialect._get_server_version_info = lambda _connection: version
    if not reached:
        dialect.server_version_info = version
    return engine


@pytest.fixture
async def memory() -> Any:
    """`Sessions` on SQLite in memory: databases with no table, so a statement that ran is also the database's missing
    table."""
    async for sessions in sessions_on('sqlite://', 'sqlite+aiosqlite://'):
        yield sessions


@pytest.fixture
async def no_vectors() -> Any:
    """`Sessions` on a database without a search by meaning (`NoVectors`), in memory and with no table."""
    async for sessions in sessions_on('dtb_no_vectors+pysqlite://', 'dtb_no_vectors+aiosqlite://'):
        yield sessions


async def sessions_on(url: str, async_url: str) -> AsyncIterator[Sessions]:
    """`Sessions` on the engines of ``url`` and ``async_url``, closed and disposed at the end."""
    engine = create_engine(url)
    async_engine = create_async_engine(async_url)
    sessions = Sessions(Session(engine), AsyncSession(async_engine))
    event.listen(engine, 'before_cursor_execute', lambda *args: sessions.sent.append(args[2]))
    event.listen(async_engine.sync_engine, 'before_cursor_execute', lambda *args: sessions.sent.append(args[2]))
    try:
        yield sessions
    finally:
        sessions.session.close()
        await sessions.async_session.close()
        engine.dispose()
        await async_engine.dispose()


class ConnectedMeanwhile(Session):
    """A session whose engine another request connects between the library's first look at its dialect and its next."""

    looks = 0

    @override
    def get_bind(self, *args: Any, **kwargs: Any) -> Any:
        self.looks += 1
        bind: Any = super().get_bind(*args, **kwargs)
        if self.looks == 2:  # the second look
            bind.connect().close()
        return bind


def test_a_query_vector_is_refused_where_another_request_connects_the_engine_meanwhile():
    """PRD-D25, #649: MySQL's dialect tells MySQL from MariaDB at its first connection only, so before it the refusal waits
    for the connection. Breaks when a request that finds the engine connected by another one takes that for its own
    check done: pgvector's SQL is sent to MySQL, whose error the app gets instead of the refusal."""
    engine = create_engine('dtb_no_vectors+pysqlite://')
    precondition(engine.dialect.server_version_info is None, 'the engine has not connected')
    table = searching()
    try:
        with ConnectedMeanwhile(engine) as session, pytest.raises(SchemaError, match='query_vector'):
            table.fetch_sync(request(*ITEM_NAMES), session, **nearest([1.0, 0.0, 0.0]))
    finally:
        engine.dispose()


def test_a_mysql_url_is_not_refused_before_a_connection_tells_whether_its_server_is_mariadb():
    """PRD-D25, #649: a `mysql+` URL may name a MariaDB server, whose search by meaning runs, so nothing is refused
    before the first connection: a server that cannot be reached raises its own error. Catches a new engine's first
    request refused as MySQL's."""
    engine = stand_in('mysql', reached=False)
    try:
        with Session(engine) as session, pytest.raises(ConnectionError):
            searching().check_vector_search_sync(session)
    finally:
        engine.dispose()


async def refusals(
    table: SQLTable, memory: Sessions, error: type[Exception], keywords: Callable[[], dict[str, Any]]
) -> list[pytest.ExceptionInfo[Exception]]:
    """What `fetch_sync` and `fetch` raise for a request of `items`' columns with the keywords ``keywords`` makes (afresh
    for each, since an iterator is read once), each asserted to be ``error``, and no statement sent by either."""
    params = request(*ITEM_NAMES)
    with pytest.raises(error) as synced:
        table.fetch_sync(params, memory.session, **keywords())
    with pytest.raises(error) as fetched:
        await table.fetch(params, memory.async_session, **keywords())
    assert memory.sent == []
    return [synced, fetched]


#: The declaration's rules (PRD-D25), each broken: the arguments, the exception and what its message names
DECLARATION_MISTAKES = [
    pytest.param((3, 3), {}, TypeError, 'field must', id='a field that is no str'),
    pytest.param(('v', '3'), {}, TypeError, 'dimensions must', id='dimensions as text'),
    pytest.param(('v', True), {}, TypeError, 'dimensions', id='dimensions as a bool'),
    pytest.param(('v', 0), {}, ValueError, 'dimensions', id='no dimension'),
    pytest.param(('v', 16_001), {}, ValueError, 'dimensions', id="more dimensions than pgvector's 16,000"),
    pytest.param(('', 3), {}, ValueError, 'field', id='an empty field'),
    pytest.param(('v', 3), {'distance': 'dot'}, ValueError, 'distance', id='a distance the library does not name'),
    pytest.param(('v', 3), {'distance': '<=>'}, ValueError, 'distance', id="pgvector's operator for cosine"),
    pytest.param(('v', 3), {'top_k': 0}, ValueError, 'top_k must', id='top_k 0'),
    pytest.param(('v', 3), {'top_k': 1001}, ValueError, 'top_k', id='top_k 1001'),
    pytest.param(('v', 3), {'top_k': 10.0}, TypeError, 'top_k', id='top_k as a float'),
    pytest.param(('v', 3), {'top_k': True}, TypeError, 'top_k', id='top_k as a bool'),
    pytest.param(('v', 3), {'top_k': 100, 'max_exact_rows': 99}, ValueError, 'top_k', id='max_exact_rows below top_k'),
    pytest.param(('v', 3), {'max_exact_rows': 50}, ValueError, 'top_k', id='max_exact_rows below the default top_k'),
    pytest.param(
        ('v', 3), {'max_exact_rows': '10000'}, TypeError, 'max_exact_rows must be', id='max_exact_rows as text'
    ),
    pytest.param(
        ('v', 3),
        {'top_k': 1, 'max_exact_rows': True},
        TypeError,
        'max_exact_rows must be',
        id='max_exact_rows as a bool',
    ),
    pytest.param(('v', 3), {'extension_schema': 5}, TypeError, 'extension_schema must', id='a schema that is no str'),
    pytest.param(('v', 3), {'extension_schema': ''}, ValueError, 'extension_schema', id='an empty schema'),
    pytest.param(
        ('v', 3), {'vector_type': 'sparsevec'}, ValueError, 'vector_type', id="a pgvector type the library doesn't take"
    ),
    # Its fix, the values it takes: Python's own TypeError for an unknown keyword names `vector_type` too
    pytest.param(('v', 3), {'vector_type': 16}, TypeError, "'halfvec'", id='a vector type that is no str'),
    # #602. Its fix: Python's own TypeError for an unknown keyword names `distance_column` too
    pytest.param(
        ('v', 3), {'distance_column': 5}, TypeError, 'distance_column must be a str', id='a distance column of no str'
    ),
    pytest.param(('v', 3), {'distance_column': ''}, ValueError, 'distance_column', id='an empty distance column'),
    # #722. The value too: Python's own TypeError for an unknown keyword names `candidates`. A bool and a float in the
    # range, which every comparison takes
    pytest.param(
        ('v', 3), {'top_k': 1, 'candidates': True}, TypeError, ('candidates', 'True'), id='candidates as a bool'
    ),
    pytest.param(('v', 3), {'candidates': 500.0}, TypeError, ('candidates', '500.0'), id='candidates as a float'),
    pytest.param(
        ('v', 3), {'candidates': 99}, ValueError, ('candidates', '99', 'top_k'), id='candidates below the default top_k'
    ),
    pytest.param(('v', 3), {'candidates': 0}, ValueError, ('candidates', '0', 'top_k 100'), id='candidates of 0'),
    pytest.param(
        ('v', 3), {'candidates': 10_001}, ValueError, ('candidates', '10001', '10000'), id='candidates above 10,000'
    ),
]


@pytest.mark.parametrize(
    'declaration',
    [VectorSearch('v', 3), FullTextSearch(str)],
    ids=['VectorSearch', 'FullTextSearch'],
)
def test_a_declaration_cannot_be_changed_once_it_is_built(declaration: object):
    """PRD-D25, PRD-F50: a declaration is checked when it is built, so a later `top_k` would pass no check; it hashes,
    as a value that does not change."""
    with pytest.raises(FrozenInstanceError):
        cast('Any', declaration).top_k = 5000
    assert hash(declaration) == hash(declaration)


@pytest.mark.parametrize(('args', 'options', 'error', 'named'), DECLARATION_MISTAKES)
def test_a_vector_declaration_that_breaks_a_rule_raises_when_it_is_built(
    args: tuple[Any, ...], options: dict[str, Any], error: type[Exception], named: str | tuple[str, ...]
):
    """PRD-D25: `VectorSearch` refuses each broken rule when it is built, a wrong type with `TypeError` and a wrong
    value with `ValueError`, naming the argument (and `top_k` where `max_exact_rows` is below it; for a `vector_type`
    that is no str, the values it takes): a field that is no
    name or empty, dimensions that are no whole number from 1 to 16,000, a distance outside the library's three
    names, a `top_k` outside 1 to 1,000, a `max_exact_rows` that is no whole number or below `top_k`, a schema that is
    no name or empty, a `vector_type` other than `'vector'` or `'halfvec'` (`TypeError` for one that is no str), and
    `candidates` (#722) that is no whole number, below `top_k` or above 10,000, whose message also names the value and
    the bound it broke. Catches a rule left to the first request (or to the database or the cluster, which refuses a
    `k` above 10,000), a bool taken as a number, and a bound off by one; the test below holds each bound's other side,
    and `candidates`' is held by the draws of tests/test_opensearch_vector.py, as `SQLTable` takes none."""
    with pytest.raises(error) as raised:
        VectorSearch(*args, **options)
    message = str(raised.value).replace(',', '')  # a number is named with its thousands separated or not
    assert [name for name in ([named] if isinstance(named, str) else named) if name not in message] == [], message


@pytest.mark.parametrize(
    'options',
    [
        {},
        {'top_k': 1, 'max_exact_rows': 1},
        {'top_k': 1000},
        {'top_k': 1000, 'max_exact_rows': 1000},
        {'max_exact_rows': 100},
        {'distance': 'l2'},
        {'distance': 'inner_product'},
        {'extension_schema': 'extensions'},
        {'dimensions': 1},
        {'dimensions': 16_000},
        {'vector_type': 'halfvec'},
    ],
    ids=[
        'defaults',
        'top_k 1',
        'top_k 1000',
        'max_exact_rows at top_k 1000',
        'max_exact_rows at the default top_k',
        'l2',
        'inner_product',
        'a schema',
        'one dimension',
        'dimensions 16,000',
        'vector_type halfvec',
    ],
)
def test_a_vector_declaration_at_each_bound_is_built_and_taken_by_a_table(options: dict[str, Any]):
    """PRD-D25: the other side of each bound the test above refuses is built, and `SQLTable` takes it: `top_k` 1 and
    1,000, `max_exact_rows` equal to `top_k`, each distance, a schema, 1 and 16,000 dimensions, each `vector_type`.
    Catches a bound off by one the other way, and a distance, a schema or a vector type the declaration refuses that
    the requirement names."""
    assert isinstance(searching(**options), SQLTable)


def test_a_vector_field_the_source_lacks_raises_schema_error_when_the_table_is_built():
    """PRD-D25: a declaration whose `field` names no column of the source raises `SchemaError` when `SQLTable` is
    built, as a declared column the source lacks does, and the same declaration of a column it has is taken (the
    bounds test above). Catches a missing vector column left to the first request, where the database's error would
    carry the request's bound values."""
    declaration = VectorSearch('embedding', 3)
    with pytest.raises(SchemaError) as raised:
        SQLTable(items, ITEM_COLUMNS, vector_search=declaration)
    assert 'embedding' in str(raised.value), str(raised.value)


def test_a_vector_search_that_is_no_declaration_raises_type_error_naming_vectorsearch():
    """PRD-D25: `vector_search` given the vector column's name, not a `VectorSearch`, raises `TypeError` when `SQLTable`
    is built, naming what to pass. Catches the name taken for a declaration and failing later without the fix."""
    with pytest.raises(TypeError) as raised:
        SQLTable(items, ITEM_COLUMNS, vector_search=cast('Any', 'v'))
    assert 'VectorSearch(' in str(raised.value), str(raised.value)


#: `chunks` without its vector column
unvectored_chunks = Table(
    'dtb_test_vec_chunks',
    MetaData(),
    SQLColumn('id', Integer, primary_key=True, autoincrement=False),
    SQLColumn('parent_id', Integer),
)


#: `chunks` without a primary key
keyless_chunks = Table(
    'dtb_test_vec_chunks', MetaData(), SQLColumn('parent_id', Integer), SQLColumn('embedding', Vector(3))
)


@pytest.mark.parametrize(
    ('table', 'error', 'named'),
    [
        pytest.param(
            lambda: SQLTable(parents, ITEM_COLUMNS, child_vectors=child_vectors()),
            TypeError,
            'vector_search',
            id='child vectors without vector_search',
        ),
        pytest.param(
            lambda: SQLTable(
                parents,
                ITEM_COLUMNS,
                vector_search=VectorSearch('embedding', 3),
                child_vectors=child_vectors('dtb_test_vec_chunks'),
            ),
            TypeError,
            'source',
            id="a source that is no FromClause, the child table's name",
        ),
        pytest.param(
            lambda: SQLTable(
                parents,
                ITEM_COLUMNS,
                vector_search=VectorSearch('embedding', 3),
                child_vectors=child_vectors(chunks, ''),
            ),
            ValueError,
            'parent_key',
            id='an empty parent_key',
        ),
        pytest.param(
            # `declared` has a column `embedding` of its own: only the child's is checked
            lambda: SQLTable(
                declared,
                ITEM_COLUMNS,
                vector_search=VectorSearch('embedding', 3),
                child_vectors=child_vectors(unvectored_chunks),
            ),
            SchemaError,
            'embedding',
            id='a vector field the child lacks, which the parent has',
        ),
        pytest.param(
            lambda: SQLTable(
                parents,
                ITEM_COLUMNS,
                vector_search=VectorSearch('embedding', 3),
                child_vectors=child_vectors(chunks, 'item_id'),
            ),
            SchemaError,
            'item_id',
            id='a parent_key the child lacks',
        ),
        pytest.param(
            # PostgreSQL would refuse `text = integer` at the first request, its error carrying the request's values
            lambda: SQLTable(
                parents,
                ITEM_COLUMNS,
                vector_search=VectorSearch('embedding', 3),
                child_vectors=child_vectors(
                    Table(
                        'dtb_test_vec_chunks',
                        MetaData(),
                        SQLColumn('parent_id', String(10)),
                        SQLColumn('embedding', Vector(3)),
                    )
                ),
            ),
            SchemaError,
            'parent_id',
            id="a parent_key of another kind than the table's key",
        ),
        # #602: a child column is shown, never searched or ordered by, so each flag that would do either is refused
        pytest.param(
            lambda: noted_by(Column('chunk_text', field='body', options=True)),
            REFUSED,
            'chunk_text',
            id='a child column with options',
        ),
        pytest.param(
            lambda: noted_by(Column('chunk_text', field='body', search_value=str.upper)),
            REFUSED,
            'chunk_text',
            id='a child column with search_value',
        ),
        pytest.param(
            lambda: noted_by(Column('chunk_text', field='body', many=True)),
            REFUSED,
            'chunk_text',
            id='a child column of many values',
        ),
        pytest.param(
            lambda: noted_by(Column('chunk_text', field='body', orderable=True)),
            REFUSED,
            '"chunk_text" sets orderable=True:',
            id='a child column declared orderable',
        ),
        pytest.param(
            lambda: ChildVectors(cast('Any', noted_chunks), 'parent_id', columns=cast('Any', 'body')),
            TypeError,
            'sequence of Column',
            id='child columns as a str',
        ),
        pytest.param(
            lambda: ChildVectors(cast('Any', noted_chunks), 'parent_id', columns=cast('Any', iter([CHUNK_TEXT]))),
            TypeError,
            'sequence of Column',
            id='child columns as an iterator',
        ),
        pytest.param(
            lambda: noted_by('body'),
            TypeError,
            'must hold Column',
            id='a child column that is no Column',
        ),
        # #602: a row field is named once: by a declared column, a child column or the distance column
        pytest.param(
            lambda: noted_by(Column('label', field='body')),
            SchemaError,
            'label',
            id='a child column named as a declared column',
        ),
        pytest.param(
            lambda: noted_by(CHUNK_TEXT, Column('chunk_text', field='id')),
            SchemaError,
            'chunk_text',
            id='two child columns of one name',
        ),
        pytest.param(
            lambda: noted_by(Column(DISTANCE, field='body'), distance_column=DISTANCE),
            SchemaError,
            DISTANCE,
            id='a child column named as the distance column',
        ),
        pytest.param(
            lambda: SQLTable(items, ITEM_COLUMNS, vector_search=VectorSearch('v', 3, distance_column='team')),
            SchemaError,
            'team',
            id='a distance column named as a declared column',
        ),
        pytest.param(
            lambda: noted_by(Column('chunk_text', field='summary')),
            SchemaError,
            'summary',
            id="a child column's field the child lacks",
        ),
        pytest.param(
            lambda: noted_by(CHUNK_TEXT, unique_key='position'),
            SchemaError,
            'position',
            id='a unique_key the child lacks',
        ),
        pytest.param(
            lambda: noted_by(CHUNK_TEXT, source=positioned_chunks),
            SchemaError,
            'unique_key',
            id='child columns without a unique_key beside a child key of two columns',
        ),
        pytest.param(
            lambda: noted_by(Column('chunk_parent', field='parent_id'), source=keyless_chunks),
            SchemaError,
            'unique_key',
            id='child columns without a unique_key beside a child without a primary key',
        ),
        pytest.param(
            lambda: SQLTable(
                parents,
                ITEM_COLUMNS,
                vector_search=VectorSearch('embedding', 3),
                child_vectors=ChildVectors(cast('Any', noted_chunks), 'parent_id', unique_key='position'),
            ),
            SchemaError,
            'position',
            id='a unique_key the child lacks, without child columns',
        ),
    ],
)
def test_child_vectors_that_break_a_rule_raise_when_the_table_is_built(
    table: Callable[[], SQLTable], error: type[Exception] | tuple[type[Exception], ...], named: str
):
    """PRD-D26: `child_vectors` without `vector_search` raises `TypeError` naming `vector_search`, a `source` that is
    no `FromClause` (the child table's name) `TypeError` naming `source`, an empty `parent_key` `ValueError` naming it,
    and a child source without the vector field or without `parent_key` `SchemaError` naming the column, each when the
    table is built; the test below holds the declaration that is taken. Catches a rule left to the first request
    (where the database's error carries the request's bound values), child vectors silently ignored without a
    vector column to rank by, and the vector field looked up in the parent, which has one here.

    #602: a child column declared with `options`, `search_value`, `many` or `orderable=True` raises naming it (it is
    shown, never searched or ordered by); a child column or a distance column whose name a declared column, another
    child column or the distance column has, a child column's field the child lacks, a `unique_key` the child lacks,
    and child columns beside a child key of two columns without a `unique_key` raise `SchemaError` naming it. Today
    each fails on Python's own "unexpected keyword argument" (`columns`, `distance_column`), which names none of them.
    Catches a flag taken and ignored (a list or a search the column cannot serve), one row field silently overwriting
    another, a missing child column left to the first request's database error, and a tie between two nearest
    children left to the database's whim."""
    error_raised = raised(table)
    assert isinstance(error_raised, error), repr(error_raised)
    assert named in str(error_raised), error_raised


def test_child_vectors_name_the_childs_vector_column_which_the_parent_need_not_have():
    """PRD-D26: `vector_search`'s `field` names the child's vector column, so `parents`, which has none, is built with
    `ChildVectors(chunks, 'parent_id')`. Catches the field still required of the parent's source, which refuses every
    table whose vectors live only in a child table."""
    assert isinstance(by_children(), SQLTable)


def test_child_vectors_without_child_columns_take_a_child_keyed_by_two_columns():
    """PRD-D26, #602: without child columns no child is shown, so `ChildVectors(positioned_chunks, 'parent_id')`, whose
    child key is two columns, is built without a `unique_key`, as before #602. Catches the `unique_key` (or a key of
    one column) required of every child table, which refuses each existing table over such a child."""
    table = SQLTable(
        parents,
        ITEM_COLUMNS,
        vector_search=VectorSearch('embedding', 3),
        child_vectors=child_vectors(positioned_chunks),
    )
    assert isinstance(table, SQLTable)


def test_a_table_keyed_by_two_columns_takes_child_vectors_whose_parent_key_is_of_the_first_columns_kind():
    """PRD-D26, PRD-F49: a key of several columns is refused where a query vector needs one, not when the table is
    built, so it still answers without a vector. Catches the child's `parent_key` held against the kind of the key's
    last column, which refuses the table."""
    paired = Table(
        'dtb_test_vec_items',
        MetaData(),
        SQLColumn('id', Integer, primary_key=True),
        SQLColumn('label', String(20), primary_key=True),
    )
    table = SQLTable(
        paired,
        [Column('id'), Column('label')],
        vector_search=VectorSearch('embedding', 3),
        child_vectors=child_vectors(chunks),
    )
    assert isinstance(table, SQLTable)


class WithoutCase(TypeDecorator.Comparator[str]):
    """A comparator of texts whose `==` ignores case."""

    __hash__ = TypeDecorator.Comparator.__hash__

    def __eq__(self, other: object) -> Any:
        return func.lower(self.expr, type_=String()) == func.lower(cast('Any', other), type_=String())


class FoldedText(TypeDecorator[str]):
    """Text whose `==` ignores case, as an app declares it by SQLAlchemy's `comparator_factory`."""

    impl = String
    cache_ok = True
    comparator_factory: Any = WithoutCase


def test_a_childs_primary_key_is_found_whatever_its_type_makes_of_an_equality():
    """PRD-D26 (#602): a child whose primary key compares without case (`FoldedText`) shows child columns without a
    `unique_key`. Catches the key looked for with the type's own `==`, which holds for no column, so that a child with a
    primary key is refused as one without."""
    folded = Table(
        'dtb_test_vec_chunks',
        MetaData(),
        SQLColumn('id', FoldedText, primary_key=True),
        SQLColumn('parent_id', Integer),
        SQLColumn('body', String(40)),
        SQLColumn('embedding', Vector(3)),
    )
    assert raised(lambda: noted_by(CHUNK_TEXT, source=folded)) is None


def test_child_vectors_with_child_columns_compare_and_hash_alike_whatever_sequence_holds_them():
    """PRD-D26, #602: `ChildVectors` stays a frozen value: given its child columns in a list or in a tuple it is equal
    and hashes alike, and beside `ChildVectors(chunks, 'parent_id')` the two make a set of two. Catches the columns
    kept as the list given, which makes every `ChildVectors` with columns unhashable (an app's cache or set of its
    declarations raises `TypeError`) and unequal to the same declaration in a tuple."""
    in_a_list = ChildVectors(cast('Any', noted_chunks), 'parent_id', columns=[CHUNK_TEXT])
    in_a_tuple = ChildVectors(cast('Any', noted_chunks), 'parent_id', columns=(CHUNK_TEXT,))
    assert (in_a_list == in_a_tuple, hash(in_a_list) == hash(in_a_tuple)) == (True, True)
    assert len({in_a_list, in_a_tuple, child_vectors()}) == 2


def texts_in(**options: Any) -> SQLTable:
    """`items`, ranked by its own vector column, built with ``options`` (#643's declaration)."""
    return SQLTable(items, ITEM_COLUMNS, vector_search=VectorSearch('v', 3), **options)


#: `chunk_texts` with its `parent_id` declared a text: another kind of key than `items`' whole number
text_keyed_chunk_texts = Table(
    'dtb_test_vec_chunks', MetaData(), SQLColumn('parent_id', String(10)), SQLColumn('body', String(40))
)
BY_CHUNK_POSITION = {'full_text_search': FullTextSearch(at_chunk_position)}


@pytest.mark.parametrize(
    ('table', 'error', 'named'),
    [
        pytest.param(
            lambda: texts_in(**BY_CHUNK_POSITION, child_text=child_text('dtb_test_vec_chunks')),
            TypeError,
            'source',
            id="a source that is no FromClause, the child table's name",
        ),
        pytest.param(
            lambda: texts_in(**BY_CHUNK_POSITION, child_text=child_text(chunk_texts, '')),
            ValueError,
            'parent_key',
            id='an empty parent_key',
        ),
        pytest.param(
            lambda: texts_in(**BY_CHUNK_POSITION, child_text=child_text(chunk_texts, 5)),
            TypeError,
            'parent_key',
            id='a parent_key that is no str',
        ),
        pytest.param(
            lambda: texts_in(**BY_CHUNK_POSITION, child_text=chunk_texts),
            TypeError,
            'ChildText(',
            id='the child table itself, no ChildText',
        ),
        pytest.param(
            lambda: texts_in(child_text=child_text()), TypeError, 'full_text_search', id='no full_text_search beside it'
        ),
        pytest.param(
            lambda: texts_in(**BY_CHUNK_POSITION, child_text=child_text(chunk_texts, 'item_id')),
            SchemaError,
            'item_id',
            id='a parent_key the child lacks',
        ),
        pytest.param(
            # PostgreSQL would refuse `text = integer` at the first request, its error carrying the request's values
            lambda: texts_in(**BY_CHUNK_POSITION, child_text=child_text(text_keyed_chunk_texts)),
            SchemaError,
            'parent_id',
            id="a parent_key of another kind than the table's key",
        ),
    ],
)
def test_child_text_that_breaks_a_rule_raises_when_the_table_is_built(
    table: Callable[[], SQLTable], error: type[Exception], named: str
):
    """#643, PRD-F50 over a child table, by PRD-D26's rules for `ChildVectors`: a `ChildText` whose `source` is no
    `FromClause` raises `TypeError` naming `source`, an empty `parent_key` `ValueError` and one that is no str
    `TypeError`, each naming `parent_key`; `child_text` that is no `ChildText` raises `TypeError` naming
    `ChildText(`, the fix; `child_text` without `full_text_search` `TypeError` naming `full_text_search`; a child
    without `parent_key`, or with one of another kind than the table's key, `SchemaError` naming the column; each when
    the table is built (tests/test_sql_vector_sqlite.py's fusion over child texts holds the declaration that is taken).
    Catches a rule left to the first request with a text (where the database's error carries the request's bound
    values), the child table taken for a declaration, and child texts silently ignored without a ranking to read
    them."""
    error_raised = raised(table)
    assert isinstance(error_raised, error), repr(error_raised)
    assert named in str(error_raised), error_raised


def test_a_child_text_declaration_takes_no_attribute_once_it_is_built():
    """#643: a `ChildText` is a frozen value, as `ChildVectors` is. Catches a misspelt `parent_key` set on a built
    declaration and silently ignored."""
    declared = ChildText(chunks, 'parent_id')
    with pytest.raises(AttributeError):
        cast('Any', declared).parentkey = 'id'


@pytest.mark.parametrize(
    'path',
    [
        pytest.param('embedding', id='a field the model lacks'),
        pytest.param('tags__name', id='a many-valued path'),
        pytest.param('title__x', id='a path past a field that is no relation'),
    ],
)
def test_a_djangotable_vector_field_that_is_no_single_valued_path_raises_schema_error_when_built(
    path: str, django_configured: None
):
    """PRD-D25: `DjangoTable`'s `vector_search` names a Django field path, checked as a column's is when the table is
    built: one the model lacks, one across a many-valued relation (`Book.tags`), or one that goes on past a field that
    is no relation (`title__x`), raises `SchemaError` naming `vector_search` and the path. The path it takes is the
    test of the query vector on PostgreSQL below. Catches an unknown path left to Django's `FieldError`, a path across
    a many-valued relation taken, which repeats a row per related value and draws the nearest rows among the repeats,
    and a path past a plain field walked on into an `AttributeError`."""
    from datatables_backend.django import DjangoTable
    from tests.djangoapp.models import Book

    error = raised(lambda: DjangoTable(Book, [Column('title')], vector_search=VectorSearch(path, 3)))
    assert isinstance(error, SchemaError), repr(error)
    assert path in str(error), error
    assert 'vector_search' in str(error), error


def test_a_djangotable_vector_field_of_a_model_keyed_by_two_columns_raises_schema_error(django_configured: None):
    """PRD-D25 (#704): a model whose primary key is two columns is refused with `SchemaError` when the table is built,
    its vector field or not. Catches the look for the vector's table failing on that key first, with SQLAlchemy's
    error about a column without a name."""
    from datatables_backend.django import DjangoTable
    from tests.djangoapp.models import PartLeaf

    error = raised(lambda: DjangoTable(PartLeaf, [Column('position')], vector_search=VectorSearch('embedding', 3)))
    assert isinstance(error, SchemaError), repr(error)
    assert 'CompositePrimaryKey' in str(error), error


@pytest.mark.parametrize(
    ('path', 'unique_key'),
    [
        pytest.param('leaves__embedding', None, id='a reverse foreign key to the primary key: child vectors'),
        pytest.param('leaves__embedding', 'id', id="child vectors beside a unique_key naming the model's own key"),
        pytest.param('summary__embedding', None, id='a reverse one-to-one: a single value, as today'),
    ],
)
def test_a_djangotable_vector_path_across_a_reverse_foreign_key_or_one_to_one_is_built(
    path: str, unique_key: str | None, django_configured: None
):
    """PRD-D26, PRD-D25: `DjangoTable(Folder, ..., vector_search=VectorSearch('leaves__embedding', 3))`, a reverse
    foreign key of the model and the related model's vector field, is built: it names child vectors, beside no
    `unique_key` or one naming the model's own primary key. A reverse one-to-one (`summary__embedding`) is built as
    before, a single-valued path. The rows it ranks are the test on PostgreSQL below. Catches the reverse foreign key
    refused as any many-valued path was before PRD-D26 (which leaves an adopter whose vectors are per chunk no way
    through DjangoTable), the model's own key refused as a `unique_key` beside it, and a reverse one-to-one refused
    with the shapes of child vectors that are refused (the test after this one)."""
    from datatables_backend.django import DjangoTable
    from tests.djangoapp.models import Folder

    error = raised(
        lambda: DjangoTable(
            Folder, [Column('id'), Column('slug')], unique_key=unique_key, vector_search=VectorSearch(path, 3)
        )
    )
    assert error is None, repr(error)


def test_a_djangotable_child_path_of_a_multi_table_subclass_whose_key_points_at_its_parent_is_built(
    django_configured: None,
):
    """PRD-D26, #614's review: `SubFolder` inherits `Folder` across tables, so its primary key is its pointer to
    `Folder`, and `Leaf.folder` points at `Folder`'s key: the same values, so `leaves__embedding` names child vectors
    of `SubFolder` too. Catches the foreign key refused for pointing at the parent's key, which the model's rows
    share."""
    from datatables_backend.django import DjangoTable
    from tests.djangoapp.models import SubFolder

    error = raised(lambda: DjangoTable(SubFolder, [Column('slug')], vector_search=VectorSearch('leaves__embedding', 3)))
    assert error is None, repr(error)


@pytest.mark.parametrize(
    'column',
    [
        pytest.param(Column('slug'), id='another column of the model'),
        pytest.param(Column('up_id', field='up__id'), id="a related model's primary key, by a forward path"),
    ],
)
def test_a_djangotable_child_path_beside_a_unique_key_other_than_the_primary_key_raises(
    column: Column, django_configured: None
):
    """PRD-D26, #614's review: the child's foreign key holds the model's primary key, and the rows are joined to their
    chunks on the table's unique key, so a `unique_key` naming another column (`slug`, or the parent folder's key
    `up__id`, a primary key but another model's) beside a child path raises `SchemaError` when the table is built,
    naming `unique_key`. Catches the chunks joined on the other column: a database error for a column of another type,
    and wrong rows without a word for a whole-number one."""
    from datatables_backend.django import DjangoTable
    from tests.djangoapp.models import Folder

    error = raised(
        lambda: DjangoTable(
            Folder, [column], unique_key=column.name, vector_search=VectorSearch('leaves__embedding', 3)
        )
    )
    assert isinstance(error, SchemaError), repr(error)
    assert 'unique_key' in str(error), str(error)


def names_alone(message: str, part: str) -> bool:
    """Whether ``message`` names ``part`` of a path on its own: not only inside the whole path (`tags__embedding`),
    which a message of any path's refusal holds."""
    return re.search(rf'(?<![\w])(?<!__){re.escape(part)}(?!__)(?![\w])', message) is not None


@pytest.mark.parametrize(
    ('path', 'part'),
    [
        pytest.param('tags__embedding', 'tags', id='a many-to-many'),
        pytest.param('notes__embedding', 'notes', id='a GenericRelation, whose join would leave out its content type'),
        pytest.param('keyed_leaves__embedding', 'keyed_leaves', id='a foreign key whose to_field is not the key'),
        pytest.param('children__embedding', 'children', id='a foreign key from the model to itself'),
        pytest.param('up__leaves__embedding', 'up', id='a hop before the reverse foreign key'),
        pytest.param('leaves__source__embedding', 'source', id='a hop after the reverse foreign key'),
        pytest.param('leaves', 'leaves', id='a path that ends at the reverse foreign key'),
        pytest.param(
            'linked_leaves__embedding', 'linked_leaves', id='the reverse of a relation that is no foreign key'
        ),
        pytest.param('quoted_leaves__embedding', 'QuotedLeaf', id='a child model whose db_table is quoted (a schema)'),
        pytest.param(
            'inherited_leaves__embedding',
            'embedding',
            id="a vector field the child inherits, in its parent model's table (#614's review)",
        ),
    ],
)
def test_a_djangotable_vector_path_of_another_shape_than_child_vectors_raises_naming_the_part_and_the_fix(
    path: str, part: str, django_configured: None
):
    """PRD-D26: a `vector_search` path of any shape but a reverse foreign key to the model's primary key followed by
    the related model's vector field raises `SchemaError` when `DjangoTable` is built, naming `vector_search`, the
    part of the path that breaks the shape on its own, and the fix, the shape that is taken (a reverse foreign key).
    Each path ends at `Leaf.embedding` or `Folder.embedding`, as the path taken does, and `Leaf` holds a foreign key to
    `Folder`'s key in every case, so only the named relation is wrong. Catches each shape taken as child vectors: a
    many-to-many or a GenericRelation (any `one_to_many` taken), whose join repeats or mixes rows, a `to_field` joined
    on the key, a foreign key to the model itself, and a path with a hop around the reverse foreign key; and a refusal
    that names only the whole path, or tells to name a single-valued path, which leaves the adopter to guess the
    shape that works. No value of a client reaches the message: none exists when the table is built."""
    from datatables_backend.django import DjangoTable
    from tests.djangoapp.models import Folder

    error = raised(lambda: DjangoTable(Folder, [Column('slug')], vector_search=VectorSearch(path, 3)))
    assert isinstance(error, SchemaError), repr(error)
    message = str(error)
    assert 'vector_search' in message, message
    assert names_alone(message, part), message
    assert 'reverse foreign key' in message, message


def test_a_djangotable_vector_search_that_is_no_declaration_raises_type_error_naming_vectorsearch(
    django_configured: None,
):
    """PRD-D25: `DjangoTable`'s `vector_search` given the vector field's name, not a `VectorSearch`, raises `TypeError`
    when the table is built, naming what to pass, as `SQLTable`'s does. Catches the name read as a declaration on the
    way (an `AttributeError` without the fix)."""
    from datatables_backend.django import DjangoTable
    from tests.djangoapp.models import VecItem

    error = raised(lambda: DjangoTable(VecItem, ITEM_COLUMNS, vector_search=cast('Any', 'v')))
    assert isinstance(error, TypeError), repr(error)
    assert 'VectorSearch(' in str(error), error


@pytest.mark.parametrize('kind', ['SQLTable', 'DjangoTable'])
def test_candidates_is_refused_when_a_sql_table_is_built(kind: str, django_configured: None):
    """PRD-D25, #722: `candidates` is what a search engine is asked for, and no SQL database has it, so `SQLTable` and
    `DjangoTable` raise `ValueError` when they are built with it, before any dialect is known, naming it and saying to
    remove it; the same declaration without it is taken. Catches the setting taken and ignored, one refused at the
    first request only, and a `DjangoTable` that hands its declaration on without its being checked when it is
    built."""
    from datatables_backend.django import DjangoTable
    from tests.djangoapp.models import VecItem

    def built(**options: Any) -> object:
        declaration = VectorSearch('v', 3, **options)
        if kind == 'SQLTable':
            return SQLTable(items, ITEM_COLUMNS, vector_search=declaration)
        return DjangoTable(VecItem, ITEM_COLUMNS, vector_search=declaration)

    assert raised(built) is None
    error = raised(lambda: built(candidates=500))
    assert isinstance(error, ValueError), repr(error)
    assert ['candidates' in str(error), 'remove' in str(error).lower()] == [True, True], error


# -- DjangoTable's nearest child's columns and filter, when the table is built (#682) --------------------------------
#
# Over `Folder` and its `leaves` (and `parts`), whose tables are never created, so a refusal that came after a
# statement fails as the missing table. The answers are tested on PostgreSQL below, and a plain request's fields on
# every leg in tests/test_django.py.


def leaves_shown(*, path: str | None = 'leaves__embedding', distance_column: str | None = None, **keywords: Any) -> Any:
    """DjangoTable over `Folder`, its columns `id` and `slug`, with `vector_search` on ``path`` (none for None) of 3
    dimensions and ``distance_column`` where given, and ``keywords`` (#682's `nearest_child_columns` and
    `nearest_child_filter`): they go in through a mapping, as the tests also pass the app's mistakes, which their
    declared types would refuse."""
    from datatables_backend.django import DjangoTable
    from tests.djangoapp.models import Folder

    distance: dict[str, Any] = {} if distance_column is None else {'distance_column': distance_column}
    vector: dict[str, Any] = {} if path is None else {'vector_search': VectorSearch(path, 3, **distance)}
    return DjangoTable(Folder, [Column('id'), Column('slug')], **vector, **keywords)


def visible() -> Any:
    """The tests' `nearest_child_filter`, `Q(hidden=False)`: Django's `Q` is imported when a test runs."""
    from django.db.models import Q

    return Q(hidden=False)


def filtered(**conditions: object) -> Any:
    """A `Q` of ``conditions``: Django's `Q` is imported when a test runs."""
    from django.db.models import Q

    return Q(**conditions)


LEAF_LABEL = Column('leaf_label', field='leaves__label')


@pytest.mark.parametrize(
    'keywords',
    [
        pytest.param(lambda: {'nearest_child_columns': [LEAF_LABEL]}, id='a column of the related model'),
        pytest.param(
            lambda: {'nearest_child_columns': (LEAF_LABEL,), 'nearest_child_filter': visible()},
            id='columns in a tuple beside a filter',
        ),
        pytest.param(lambda: {'nearest_child_filter': visible()}, id='a filter alone'),
        pytest.param(
            lambda: {
                'nearest_child_columns': [
                    LEAF_LABEL,
                    Column('leaf_id', field='leaves__id'),
                    Column('leaf_folder', field='leaves__folder'),
                ]
            },
            id="the related model's primary key and the foreign key of the relation",
        ),
    ],
)
def test_a_djangotable_with_the_nearest_childs_columns_or_filter_of_its_child_path_is_built(
    keywords: Callable[[], dict[str, Any]], django_configured: None
):
    """PRD-D26, #682: `DjangoTable(Folder, ..., vector_search=VectorSearch('leaves__embedding', 3,
    distance_column='distance'), nearest_child_columns=[Column('leaf_label', field='leaves__label')],
    nearest_child_filter=Q(hidden=False))` is built: each column a field of the related model across `vector_search`'s
    relation, in a list or a tuple, the filter a `Q` over the related model, either alone; the related model's primary
    key (`leaves__id`, the tie's column) and the relation's own foreign key (`leaves__folder`, the column that joins a
    leaf to its folder) are shown as any field is. Catches the keywords missing (Python's own "unexpected keyword
    argument", today), a tuple refused, a filter required beside columns or columns beside a filter, and a key column
    selected twice in the child's statement (SQLAlchemy's `DuplicateColumnError` for `id` or `folder_id`)."""
    error = raised(lambda: leaves_shown(distance_column='distance', **keywords()))
    assert error is None, repr(error)


#: The refusals of child columns that SQLTable's `ChildVectors` raises too, and DjangoTable's own: each builder, the
#: exception and what its message names (#682)
CHILD_COLUMN_MISTAKES = [
    # what is passed: the message names DjangoTable's keyword and what to pass, never `ChildVectors`
    pytest.param(
        lambda: leaves_shown(nearest_child_columns=LEAF_LABEL),
        TypeError,
        ('nearest_child_columns', 'Column('),
        id='a Column, not a sequence of them',
    ),
    pytest.param(
        lambda: leaves_shown(nearest_child_columns='leaves__label'),
        TypeError,
        ('nearest_child_columns', 'Column('),
        id='a path as text',
    ),
    pytest.param(
        lambda: leaves_shown(nearest_child_columns=''),  # a setting left empty: a sequence too, of no columns
        TypeError,
        ('nearest_child_columns', 'Column('),
        id='an empty text',
    ),
    pytest.param(
        lambda: leaves_shown(nearest_child_columns=['leaves__label']),
        TypeError,
        ('nearest_child_columns', 'Column('),
        id='a sequence holding a path as text',
    ),
    pytest.param(
        lambda: leaves_shown(nearest_child_filter={'hidden': False}),
        TypeError,
        ('nearest_child_filter', 'Q('),
        id="a filter as a QuerySet's keywords, not a Q",
    ),
    pytest.param(
        lambda: leaves_shown(nearest_child_filter='hidden=False'),
        TypeError,
        ('nearest_child_filter', 'Q('),
        id='a filter as text',
    ),
    # without child vectors there is no child to show or filter
    pytest.param(
        lambda: leaves_shown(path=None, nearest_child_columns=[LEAF_LABEL]),
        TypeError,
        ('leave nearest_child_columns unset', 'vector_search'),
        id='columns without vector_search',
    ),
    pytest.param(
        lambda: leaves_shown(path='embedding', nearest_child_columns=[LEAF_LABEL]),
        TypeError,
        ('leave nearest_child_columns unset', 'vector_search'),
        id="columns beside the model's own vector field",
    ),
    pytest.param(
        lambda: leaves_shown(path=None, nearest_child_filter=visible()),
        TypeError,
        ('leave nearest_child_filter unset', 'vector_search'),
        id='a filter without vector_search',
    ),
    pytest.param(
        lambda: leaves_shown(path='embedding', nearest_child_filter=visible()),
        TypeError,
        ('leave nearest_child_filter unset', 'vector_search'),
        id="a filter beside the model's own vector field",
    ),
    # a child column is shown, never searched or ordered by (PRD-D26)
    pytest.param(
        lambda: leaves_shown(nearest_child_columns=[Column('leaf_label', field='leaves__label', options=True)]),
        ValueError,
        ('leaf_label',),
        id='a column with options',
    ),
    pytest.param(
        lambda: leaves_shown(
            nearest_child_columns=[Column('leaf_label', field='leaves__label', search_value=str.upper)]
        ),
        ValueError,
        ('leaf_label',),
        id='a column with search_value',
    ),
    pytest.param(
        lambda: leaves_shown(nearest_child_columns=[Column('leaf_label', field='leaves__label', many=True)]),
        ValueError,
        ('leaf_label',),
        id='a column of many values',
    ),
    pytest.param(
        lambda: leaves_shown(nearest_child_columns=[Column('leaf_label', field='leaves__label', orderable=True)]),
        ValueError,
        ('leaf_label',),
        id='a column declared orderable',
    ),
    # the path: `vector_search`'s relation, then a field of the related model's own
    pytest.param(
        lambda: leaves_shown(nearest_child_columns=[Column('shown', field='slug')]),
        SchemaError,
        ('shown',),
        id="a field of the model itself, not of the related model's",
    ),
    pytest.param(
        lambda: leaves_shown(nearest_child_columns=[Column('shown', field='leaves')]),
        SchemaError,
        ('shown',),
        id='the relation alone',
    ),
    pytest.param(
        lambda: leaves_shown(nearest_child_columns=[Column('shown', field='sourced__label')]),
        SchemaError,
        ('shown',),
        id="another reverse foreign key than vector_search's",
    ),
    pytest.param(
        lambda: leaves_shown(nearest_child_columns=[Column('shown', field='leaves__source__slug')]),
        SchemaError,
        ('shown',),
        id="a hop past the related model's own fields",
    ),
    pytest.param(
        lambda: leaves_shown(nearest_child_columns=[Column('shown', field='leaves__nope')]),
        SchemaError,
        ('shown',),
        id='a field the related model lacks',
    ),
    # the field: one whose value the SQL the library runs reads as the ORM does
    pytest.param(
        lambda: leaves_shown(nearest_child_columns=[Column('shown', field='leaves__meta')]),
        SchemaError,
        ('shown',),
        id='a JSONField, which converts in Python',
    ),
    pytest.param(
        lambda: leaves_shown(nearest_child_columns=[Column('shown', field='leaves__embedding')]),
        SchemaError,
        ('shown',),
        id='the vector field, which converts in Python',
    ),
    pytest.param(
        lambda: leaves_shown(nearest_child_columns=[Column('shown', field='leaves__address')]),
        SchemaError,
        ('GenericIPAddressField',),
        id='a GenericIPAddressField',
    ),
    pytest.param(
        lambda: leaves_shown(nearest_child_columns=[Column('shown', field='leaves__attachment')]),
        SchemaError,
        ('FileField',),
        id='a FileField',
    ),
    pytest.param(
        lambda: leaves_shown(nearest_child_columns=[Column('shown', field='leaves__took')]),
        SchemaError,
        ('DurationField',),
        id='a DurationField',
    ),
    # a filter whose value its field or lookup refuses, each with another exception of Django's or Python's: the first
    # four when the QuerySet is filtered, the others only when its SQL is compiled
    *(
        pytest.param(
            lambda condition=condition: leaves_shown(nearest_child_filter=filtered(**condition)),
            SchemaError,
            ('nearest_child_filter', 'Leaf'),
            id=f'a filter whose value is refused: {name}',
        )
        for name, condition in {
            'no boolean': {'hidden': 'nope'},
            'no number': {'id': 'nope'},
            'no list': {'id__in': 5},
            'infinity for an integer': {'id': math.inf},
            'isnull of a text': {'hidden__isnull': 'x'},
            # Django hands PostgreSQL's driver these two as they are, so there the server or driver refuses them
            **({} if DJANGO_ON_POSTGRESQL else {'no duration': {'took': 'nope'}, 'a set for JSON': {'meta': {1, 2}}}),
        }.items()
    ),
    # a tie between two nearest children needs a key of one column
    pytest.param(
        lambda: leaves_shown(path='parts__embedding', nearest_child_columns=[Column('part', field='parts__label')]),
        SchemaError,
        ('primary key',),
        id='a related model whose primary key is two columns',
    ),
    # a row field is named once
    pytest.param(
        lambda: leaves_shown(nearest_child_columns=[Column('slug', field='leaves__label')]),
        SchemaError,
        ('slug',),
        id='a column named as a declared column',
    ),
    pytest.param(
        lambda: leaves_shown(
            distance_column='distance', nearest_child_columns=[Column('distance', field='leaves__label')]
        ),
        SchemaError,
        ('distance',),
        id='a column named as the distance column',
    ),
    pytest.param(
        lambda: leaves_shown(nearest_child_columns=[LEAF_LABEL, Column('leaf_label', field='leaves__id')]),
        SchemaError,
        ('leaf_label',),
        id='two columns of one name',
    ),
]


@pytest.mark.parametrize(('table', 'error', 'named'), CHILD_COLUMN_MISTAKES)
def test_a_djangotable_nearest_child_declaration_that_breaks_a_rule_raises_when_built(
    table: Callable[[], object], error: type[Exception], named: tuple[str, ...], django_configured: None
):
    """PRD-D26, #682: DjangoTable refuses each broken rule of `nearest_child_columns` and `nearest_child_filter` when
    it is built, naming what breaks it: `TypeError` for columns that are no sequence of `Column` (naming
    `nearest_child_columns` and what to pass, never SQLTable's `ChildVectors`, which the app never wrote), a filter
    that is no `Q`, and either beside no child vectors (no `vector_search`, or the model's own vector field); as
    SQLTable's child columns, `ValueError` for a column that sets `options`, `search_value`, `many` or
    `orderable=True`; `SchemaError` for a path that is not `vector_search`'s relation and a field of the related
    model's own (the model's own field, the relation alone, another reverse foreign key, a hop past it, an unknown
    field), a field the library's SQL cannot read as the ORM does (one that converts in Python, the vector field
    among them, or a type DjangoTable does not read), a related model whose primary key is two columns (no tie
    between two nearest children), and a name a declared column, the distance column or another child column has.
    Catches a keyword refused by Python's own "unexpected keyword argument", which names neither what to pass nor the
    column, a mistake left to the first request with a query vector (Django's `FieldError`, or the database's on a
    production page), a flag taken and ignored, a field shown as its column holds it where the ORM converts it, a row
    field silently overwriting another, and a tie left to the database's whim. No value of a client reaches a message:
    none exists when the table is built."""
    error_raised = raised(table)
    assert isinstance(error_raised, error), repr(error_raised)
    message = str(error_raised)
    assert all(part in message for part in named), message
    assert 'ChildVectors' not in message, message


async def test_a_table_with_a_vector_column_answers_without_a_query_vector_on_any_dialect(tmp_path: Any):
    """PRD-D25, PRD-F49: a table that declares a vector column answers a request on SQLite as any table does, through
    `fetch_sync` and `fetch`, and `query_vector=None`, the default, adds nothing: the other dialect is refused only for
    a query vector. Catches a declaration refused for the dialect at the first request, and `None` read as a vector."""
    path = tmp_path / 'items.db'
    engine = create_engine(f'sqlite:///{path}')
    async_engine = create_async_engine(f'sqlite+aiosqlite:///{path}')
    try:
        with engine.begin() as connection:
            items.create(connection)
            connection.execute(items.insert(), [{'id': key, 'label': f'item {key}', 'v': None} for key in (2, 1, 3)])
        table = searching()
        params = request(*ITEM_NAMES)
        with Session(engine) as session:
            synced = table.fetch_sync(params, session)
            assert table.fetch_sync(params, session, **nearest(None)) == synced
        async with AsyncSession(async_engine) as async_session:
            fetched = await table.fetch(params, async_session)
            assert await table.fetch(params, async_session, **nearest(None)) == fetched
    finally:
        engine.dispose()
        await async_engine.dispose()
    assert ids(synced) == ids(fetched) == [1, 2, 3]


class Float32:
    """A number that is no `float` but converts to one and is a `numbers.Real`, as numpy's `float32` is (numpy registers
    its floating types with `numbers.Real`)."""

    def __init__(self, value: float) -> None:
        self.value = value

    def __float__(self) -> float:
        return self.value


numbers.Real.register(Float32)


class Floats:
    """A sized iterable of `Float32` that is no list, tuple or `Sequence`: what a numpy array is to the library."""

    def __init__(self, *values: float) -> None:
        self.values = [Float32(value) for value in values]

    def __len__(self) -> int:
        return len(self.values)

    def __iter__(self) -> Iterator[Float32]:
        return iter(self.values)


#: The largest magnitude pgvector stores (PRD-F49), as Python writes it, and the next float above it, the smallest
#: magnitude refused
LARGEST = 3.4028235e38
ABOVE = math.nextafter(LARGEST, math.inf)

#: halfvec's largest magnitude once pgvector has rounded an element to float4 and then to half (PRD-F49): 65519.99
#: rounds to 65504, 65519.9999 (float4 65520) is refused (decision 029, #576)
HALFVEC_KEPT = 65519.99
HALFVEC_REFUSED = 65519.9999
#: Half's smallest step is 2^-24; float4 rounds 2^-25 + 2^-50 down to 2^-25, the tie, which half rounds to 0, where
#: rounding the float straight to half gives 2^-24 (pgvector stores [0]: decision 029); 2.99e-8 does not round to 0
HALFVEC_TIE = 2.980232327587373e-08
HALFVEC_SMALLEST_KEPT = 2.99e-8

#: Vectors the rules accept (PRD-F49), each with the declaration's options: whole numbers, a tuple, a sized iterable of
#: numbers `float()` reads that are `numbers.Real`, `Fraction`s, the largest magnitude, a zero vector where the
#: distance is a number, and under `vector_type='halfvec'` the largest element and the smallest one that halfvec holds
#: (and under `'vector'` elements beyond both)
ACCEPTED = [
    pytest.param(lambda: [1, 2, 3], {}, id='whole numbers'),
    pytest.param(lambda: (0.5, -1.5, 2.0), {}, id='a tuple'),
    pytest.param(lambda: Floats(0.25, 0.5, 0.75), {}, id='a sized iterable of numbers float() reads'),
    pytest.param(lambda: [Fraction(1, 10), 2, 3.5], {}, id='Fractions'),
    pytest.param(lambda: [LARGEST, -LARGEST, 0.0], {'distance': 'l2'}, id='the largest magnitude pgvector stores'),
    pytest.param(lambda: [0, 0, 0], {'distance': 'l2'}, id='a zero vector under l2'),
    pytest.param(lambda: [0.0, -0.0, 0.0], {'distance': 'inner_product'}, id='a zero vector under inner_product'),
    pytest.param(
        lambda: [HALFVEC_KEPT, -HALFVEC_KEPT, 1.0],
        {'vector_type': 'halfvec'},
        id='under halfvec, the largest element it holds once rounded',
    ),
    pytest.param(
        lambda: [HALFVEC_SMALLEST_KEPT] * 3,
        {'vector_type': 'halfvec'},
        id='under halfvec and cosine, elements that round to its smallest step, no zero vector',
    ),
    pytest.param(
        lambda: [70_000.0, 1e-8, 1e-8], {}, id="under vector, elements beyond halfvec's largest and below its smallest"
    ),
    pytest.param(
        lambda: [70_000.0, 1.0, 1.0],
        {'vector_type': json.loads('"vector"')},
        id="under a vector read from a setting, an equal text and not the same object, beyond halfvec's largest",
    ),
]


#: What the refusal of a database without a search by meaning names: those that run one (#640, #648, #646, #649, #647)
WITH_VECTORS = ('PostgreSQL', 'SQLite', 'DuckDB', 'Oracle', 'MariaDB', 'SQL Server 2025')


@pytest.mark.parametrize(('vector', 'options'), ACCEPTED)
async def test_a_query_vector_on_a_database_without_vectors_raises_before_any_query_naming_those_with_them(
    no_vectors: Sessions, vector: Callable[[], object], options: dict[str, Any]
):
    """PRD-D25: on a database the library runs no search by meaning on (`NoVectors`, MySQL's name) a query vector
    raises `SchemaError` before any statement, through `fetch_sync` and `fetch`, with a message that names the
    databases that run one, PostgreSQL, SQLite (#640), DuckDB (#648), Oracle (#646), MariaDB (#649), the database
    an app on MySQL's dialect may move to, and SQL Server 2025 (#647); and every vector the rules of PRD-F49 accept
    reaches that refusal, with the same message as a plain list of floats, so it passed every rule first. Catches a
    query sent to a database without vectors (it fails there as the missing table, or worse, as a query that runs), a
    message that leaves out what to use (one that names the others alone), and an accepted vector refused: a tuple, an
    array of a numerical library, `Fraction`s, the largest magnitude, a zero vector under a distance whose value is a
    number, under `vector_type='halfvec'` an element pgvector rounds into halfvec's range or to a step above 0 (a bound
    of 65,504 applied before the rounding, or a zero test that compares with half's smallest step, 5.96e-8, instead of
    rounding), and under `'vector'` halfvec's bounds applied to a column that holds float4."""
    table = searching(**options)
    plain = await refusals(table, no_vectors, SchemaError, lambda: nearest([1.0, 2.0, 3.0]))
    for raised in plain:
        assert [name for name in WITH_VECTORS if name not in str(raised.value)] == [], str(raised.value)
    for raised, expected in zip(
        await refusals(table, no_vectors, SchemaError, lambda: nearest(vector())), plain, strict=True
    ):
        assert str(raised.value) == str(expected.value)


def numpy_or_skip() -> Any:
    """NumPy, which the `recipes` group installs, a dev-only dependency; without it the test skips, saying so."""
    return pytest.importorskip('numpy', reason='the recipes group installs NumPy: uv sync --group recipes')


@pytest.mark.parametrize('dtype', ['float16', 'float32', 'float64', 'int64'])
async def test_a_numpy_array_passes_as_its_floats_do(no_vectors: Sessions, dtype: str):
    """PRD-F49 (#570): a NumPy array of each scalar type NumPy registers as `numbers.Real` passes every rule through
    `fetch_sync` and `fetch`, reaching the refusal of a database without vectors (`NoVectors`) with the message a list
    of floats gets, though the library imports no NumPy. `Floats` (`ACCEPTED`) holds the same for a stand-in on every
    leg; this one catches a NumPy release whose scalar types no longer register as `numbers.Real` (float16 and int64
    included), which would refuse every NumPy array PRD-F49 accepts."""
    numpy = numpy_or_skip()
    table = searching()
    plain = await refusals(table, no_vectors, SchemaError, lambda: nearest([1.0, 2.0, 3.0]))
    passed = await refusals(table, no_vectors, SchemaError, lambda: nearest(numpy.array([1, 2, 3], dtype=dtype)))
    assert [str(each.value) for each in passed] == [str(each.value) for each in plain]


async def test_a_numpy_array_of_bools_is_refused_naming_tolist(memory: Sessions):
    """PRD-F49 (#570): NumPy's bools are no `numbers.Real`, so an array of them is refused with `TypeError` from
    `fetch_sync` and `fetch` before any statement, naming `.tolist()`. Catches a bool array read as ones and zeros."""
    numpy = numpy_or_skip()
    for raised in await refusals(searching(), memory, TypeError, lambda: nearest(numpy.array([True, False, True]))):
        assert '.tolist()' in str(raised.value), str(raised.value)


async def test_an_empty_cache_namespace_beside_a_query_vector_is_refused_before_the_dialect(memory: Sessions):
    """PRD-D25: an empty `cache_namespace` is the app's mistake too, so beside a query vector on SQLite it raises its
    `ValueError` from `fetch_sync` and `fetch`, not the dialect's `SchemaError`. Catches the dialect checked first,
    which hides the mistake from the app's tests on SQLite."""
    for raised in await refusals(
        searching(), memory, ValueError, lambda: {**nearest([1, 2, 3]), 'cache_namespace': ''}
    ):
        assert 'cache_namespace' in str(raised.value), str(raised.value)


#: A table keyed by two columns; never created
pairs = Table(
    'dtb_test_vec_keys',
    MetaData(),
    SQLColumn('a', Integer, primary_key=True),
    SQLColumn('b', Integer, primary_key=True),
    SQLColumn('v', Vector(3)),
)
#: A table keyed by a date, a kind PRD-F48 refuses; never created
dated = Table(
    'dtb_test_vec_keys',
    MetaData(),
    SQLColumn('k', Date, primary_key=True),
    SQLColumn('label', String(10)),
    SQLColumn('v', Vector(3)),
)


#: What a refusal of a key column of no key kind names: the kinds PRD-F48 takes
KEY_KINDS = ('whole number', 'text', 'UUID')

#: Tables of a key a query text alone cannot read its rows back by (#603), each with a text column; never created
TEXT_KEYS = {
    'several columns': Table(
        'dtb_test_vec_keys',
        MetaData(),
        SQLColumn('a', Integer, primary_key=True),
        SQLColumn('b', Integer, primary_key=True),
        SQLColumn('label', String(10)),
    ),
    'a date': Table(
        'dtb_test_vec_keys', MetaData(), SQLColumn('k', Date, primary_key=True), SQLColumn('label', String(10))
    ),
}


@pytest.mark.parametrize(
    ('keyed', 'error', 'named'),
    [
        pytest.param('several columns', ValueError, ('query_text needs', 'unique_key'), id='a key of several columns'),
        pytest.param('a date', TypeError, ('query_text needs', *KEY_KINDS), id='a key of no key kind'),
    ],
)
async def test_a_query_text_alone_on_a_key_it_cannot_read_back_raises_before_any_statement_and_a_users_mistake(
    memory: Sessions, keyed: str, error: type[Exception], named: tuple[str, ...]
):
    """PRD-F50, PRD-F49 (#603): a query text alone keeps rows by the table's unique key, as a query vector does, so on a
    table whose key has several columns, or is of no kind PRD-F48 takes (a date), `fetch_sync` and `fetch` raise the
    app's mistake naming `query_text` (and the fix) before any statement, also beside a user's mistake in the same
    request (a control character in the search), which would otherwise be answered first. Catches a text alone that
    reads the first key column only (the rows of other keys sharing it come back on the page), a refusal that names
    `query_vector`, and one raised only once the user's mistakes are out of the way."""
    source = TEXT_KEYS[keyed]
    table = SQLTable(
        source,
        [Column('label')],
        full_text_search=words_search(lambda text: (source.c.label.contains(text), func.length(source.c.label))),
    )
    params = request('label', search={'value': 'kiwi\x01', 'regex': False})
    with pytest.raises(error) as synced:
        table.fetch_sync(params, memory.session, query_text='kiwi')
    with pytest.raises(error) as fetched:
        await table.fetch(params, memory.async_session, query_text='kiwi')
    assert memory.sent == []
    for raised in (synced, fetched):
        assert [each for each in named if each not in str(raised.value)] == [], str(raised.value)
        assert 'query_vector' not in str(raised.value), str(raised.value)


@dataclass(frozen=True)
class VectorMistake:
    """One of PRD-F49's mistakes of the app: the vector (made afresh for each call, since an iterator is read once),
    the table's distance, the table (`items` when None), what else is passed, the exception and what its message
    names beside `query_vector`: always something, so that Python's own "unexpected keyword argument 'query_vector'"
    (a `fetch` without the keyword) never passes for a refusal."""

    vector: Callable[[], object]
    error: type[Exception]
    named: tuple[str, ...] = ()
    distance: Distance = 'cosine'
    on: Callable[[], SQLTable] | None = None
    beside: dict[str, Any] = field(default_factory=dict)
    #: The offending value as Python writes it, which the message must not quote either
    unsaid: tuple[str, ...] = ()


#: Numbers no message may quote (PRD-F49: a message never quotes the vector)
SECRETS = ('0.123456789', '0.987654321')


def secret(*rest: float) -> Callable[[], list[float]]:
    """A vector that starts with `SECRETS`' first number."""
    return lambda: [0.123456789, *rest]


def halved() -> SQLTable:
    """`items` declaring its vector column under `vector_type='halfvec'` (PRD-D25), the distance cosine."""
    return searching(vector_type='halfvec')


class Numbered:
    """Three numbers read by their place, with a length and no `__iter__`: no iterable by `collections.abc`."""

    def __len__(self) -> int:
        return 3

    def __getitem__(self, place: int) -> float:
        return (1.0, 2.0, 3.0)[place]


VECTOR_MISTAKES = [
    pytest.param(VectorMistake(lambda: 'abc', TypeError, ('str',)), id='text of 3 characters'),
    pytest.param(VectorMistake(lambda: b'abc', TypeError, ('bytes',)), id='bytes'),
    pytest.param(VectorMistake(lambda: {0: 1.0, 1: 2.0, 2: 3.0}, TypeError, ('dict',)), id='a mapping'),
    pytest.param(VectorMistake(lambda: {1.0, 2.0, 3.0}, TypeError, ('set',)), id='a set, which has no order'),
    pytest.param(VectorMistake(lambda: frozenset({1.0, 2.0, 3.0}), TypeError, ('frozenset',)), id='a frozenset'),
    pytest.param(VectorMistake(lambda: bytearray(b'abc'), TypeError, ('bytearray',)), id='a bytearray'),
    pytest.param(
        VectorMistake(lambda: memoryview(b'abc'), TypeError, ('memoryview',)),
        id='a memoryview, as psycopg2 reads a bytea',
    ),
    pytest.param(
        VectorMistake(lambda: [1.0, '1.5', 2.0], TypeError, ('str', '.tolist()')), id='an element of text float() reads'
    ),
    pytest.param(
        VectorMistake(lambda: [Decimal('0.1'), 2.0, 3.0], TypeError, ('Decimal', '.tolist()')),
        id='a Decimal, no numbers.Real',
    ),
    pytest.param(
        VectorMistake(lambda: (each for each in (1.0, 2.0, 3.0)), TypeError, ('generator',)),
        id='an iterator, not sized',
    ),
    pytest.param(VectorMistake(Numbered, TypeError, ('Numbered',)), id='sized and indexed, but no iterable'),
    pytest.param(VectorMistake(lambda: [1.0, True, 2.0], TypeError, ('bool',)), id='a bool element'),
    pytest.param(
        VectorMistake(lambda: [[1.0], [2.0], [3.0]], TypeError, ('list', '.tolist()')), id='a nested sequence'
    ),
    pytest.param(VectorMistake(lambda: [1.0, None, 2.0], TypeError, ('None', '.tolist()')), id='a None element'),
    pytest.param(VectorMistake(lambda: [0.123456789, 0.987654321], ValueError, ('dimensions',)), id='a wrong length'),
    pytest.param(VectorMistake(secret(math.nan, 1.0), ValueError, ('nan',)), id='a NaN'),
    pytest.param(VectorMistake(secret(math.inf, 1.0), ValueError, ('infinit',)), id='an infinity'),
    pytest.param(VectorMistake(secret(-math.inf, 1.0), ValueError, ('infinit',)), id='a negative infinity'),
    pytest.param(
        VectorMistake(secret(ABOVE, 1.0), ValueError, ('3.40282',), unsaid=(repr(ABOVE),)),
        id='the next float above the largest magnitude',
    ),
    pytest.param(
        VectorMistake(secret(-ABOVE, 1.0), ValueError, ('3.40282',), unsaid=(repr(-ABOVE),)),
        id='the next float below the largest negative one',
    ),
    pytest.param(
        VectorMistake(lambda: [0.123456789, 10**400, 1.0], ValueError, ('3.40282',)),
        id='a whole number too large for a float',
    ),
    pytest.param(VectorMistake(lambda: [0.0, -0.0, 0], ValueError, ('cosine',)), id='a zero vector under cosine'),
    pytest.param(
        VectorMistake(lambda: [1e-50] * 3, ValueError, ('cosine',), unsaid=('1e-50',)),
        id='under vector and cosine, elements float4 rounds to 0',
    ),
    pytest.param(
        VectorMistake(
            secret(HALFVEC_REFUSED, 1.0), ValueError, ('halfvec',), on=halved, unsaid=(repr(HALFVEC_REFUSED),)
        ),
        id='under halfvec, the smallest element above its largest once rounded',
    ),
    pytest.param(
        VectorMistake(secret(-65_520.0, 1.0), ValueError, ('halfvec',), on=halved, unsaid=(repr(-65_520.0),)),
        id='under halfvec, an element below its largest negative one',
    ),
    pytest.param(
        VectorMistake(secret(70_000.0, 1.0), ValueError, ('halfvec',), on=halved, unsaid=(repr(70_000.0),)),
        id='under halfvec, an element float4 holds and halfvec does not',
    ),
    pytest.param(
        VectorMistake(lambda: [1e-8] * 3, ValueError, ('cosine',), on=halved, unsaid=('1e-08',)),
        id='under halfvec and cosine, elements halfvec rounds to 0',
    ),
    pytest.param(
        VectorMistake(lambda: [HALFVEC_TIE] * 3, ValueError, ('cosine',), on=halved, unsaid=(repr(HALFVEC_TIE),)),
        id='under halfvec and cosine, elements at the tie of its smallest step, which round to 0',
    ),
    pytest.param(
        VectorMistake(lambda: [1.0, 2.0, 3.0], TypeError, ('ranked',), beside=ranking([1, 2])), id='ranked beside it'
    ),
    pytest.param(
        VectorMistake(
            lambda: [1.0, 2.0, 3.0],
            ValueError,
            ('query_vector needs', 'unique_key'),
            on=lambda: SQLTable(pairs, [Column('a'), Column('b')], vector_search=VectorSearch('v', 3)),
        ),
        id='a unique key of two columns',
    ),
    pytest.param(
        VectorMistake(
            lambda: [1.0, 2.0, 3.0],
            TypeError,
            KEY_KINDS,
            on=lambda: SQLTable(dated, [Column('label')], vector_search=VectorSearch('v', 3)),
        ),
        id='a unique key of a kind ranked refuses',
    ),
]


@pytest.mark.parametrize('mistake', VECTOR_MISTAKES)
async def test_an_apps_mistake_in_a_query_vector_raises_before_any_statement_and_says_what_to_change(
    memory: Sessions, mistake: VectorMistake
):
    """PRD-F49: each mistake of the app raises `TypeError` or `ValueError` from `fetch_sync` and from `fetch` before
    any statement, with a message that names `query_vector` and the mistake and never quotes the vector: a vector that
    is no sized, ordered iterable of real numbers (text, bytes, a mapping, a set, an iterator, an element that is no
    `numbers.Real`: text `float()` reads, a `Decimal`, a nested sequence, None, each naming `.tolist()`, the fix for
    an array whose elements are no real numbers; or a bool), a
    wrong length, a NaN, an infinity, a magnitude pgvector cannot store (under `vector_type='halfvec'`, one halfvec
    cannot hold once pgvector has rounded it to float4 and then to half), a zero vector under cosine (once rounded to
    the stored type: float4, or half under `'halfvec'`), `ranked` beside it, a unique key of two columns or of a kind
    `ranked` refuses. On SQLite, so each mistake is found before the dialect's refusal (the module docstring's order).
    Catches a mistake left to the database (whose error carries the bound filter values, and for halfvec's range the
    element itself), a bool or text read as numbers, a refusal after a statement ran or on one path only, a message the
    app cannot act on, one that quotes the vector, a vector whose cosine distance is NaN in the database once rounded
    (every row then takes no part, and the answer is empty without a word), and halfvec's bounds left unchecked."""
    table = mistake.on() if mistake.on else searching(distance=mistake.distance)
    raised = await refusals(table, memory, mistake.error, lambda: {**nearest(mistake.vector()), **mistake.beside})
    for each in raised:
        message = str(each.value)
        assert 'query_vector' in message, message
        assert [name for name in mistake.named if name.lower() not in message.lower()] == [], message
        assert [number for number in (*SECRETS, *mistake.unsaid) if number in message] == [], message


async def test_a_query_vector_for_a_table_without_a_vector_column_raises_naming_vector_search(memory: Sessions):
    """PRD-F49: a query vector passed to a table that declares no vector column raises `TypeError` from `fetch_sync`
    and `fetch` before any statement, with a message that names `vector_search`, what to declare. Catches the vector
    ignored (every row answered as if no search ran) or left to fail later."""
    undeclared = SQLTable(items, ITEM_COLUMNS)
    for raised in await refusals(undeclared, memory, TypeError, lambda: nearest([1.0, 2.0, 3.0])):
        assert 'vector_search' in str(raised.value), str(raised.value)


def declared_as(name: str) -> Table:
    """A table of the declaration check's tests (PRD-D25), named ``name``: `items`' key, label and team, and the vector
    column `embedding` of 3 dimensions, a name no message holds by chance. Each test creates what the database holds in
    raw SQL (`created`), as the case needs it, so the declaration and the catalogue can differ."""
    return Table(
        name,
        MetaData(),
        SQLColumn('id', Integer, primary_key=True, autoincrement=False),
        SQLColumn('label', String(20)),
        SQLColumn('team', String(10)),
        SQLColumn('embedding', Vector(3)),
    )


#: `dtb_test_vec_items` as the declaration check's tests declare it
declared = declared_as('dtb_test_vec_items')


def checking(**options: Any) -> SQLTable:
    """`declared` declaring its vector column `embedding` of 3 dimensions, with ``options`` (PRD-D25)."""
    return SQLTable(declared, ITEM_COLUMNS, vector_search=VectorSearch('embedding', 3, **options))


@pytest.mark.parametrize(
    ('table', 'without_vectors', 'expected'),
    [
        pytest.param(
            lambda: SQLTable(declared, ITEM_COLUMNS), False, (TypeError, ('vector_search',)), id='no vector_search'
        ),
        pytest.param(
            checking, True, (SchemaError, (*WITH_VECTORS, 'vector_search needs')), id='a database without vectors'
        ),
    ],
)
async def test_a_declaration_check_that_cannot_start_raises_before_any_statement(
    memory: Sessions,
    no_vectors: Sessions,
    table: Callable[[], SQLTable],
    without_vectors: bool,
    expected: tuple[type[Exception], tuple[str, ...]],
):
    """PRD-D25: `check_vector_search_sync` and `check_vector_search` raise before any statement: on SQLite a table
    without `vector_search` raises `TypeError` naming it (so an app's own tests on SQLite find it), and on a database
    the library runs no search by meaning on (`NoVectors`) a declaration raises `SchemaError` naming the databases
    that run one, PostgreSQL, SQLite (#640), DuckDB (#648), Oracle (#646), MariaDB (#649) and SQL Server 2025 (#647),
    read from the dialect alone. Catches a check that returns True for a table with nothing to check (the adopter reads
    it as verified), the dialect left to a catalogue query that fails as the database's own error, a probe sent to find
    the dialect, and a message that leaves one of them out."""
    sessions = no_vectors if without_vectors else memory
    error, named = expected
    synced = raised(lambda: table().check_vector_search_sync(sessions.session))
    fetched = await raised_async(lambda: table().check_vector_search(sessions.async_session))
    for each in (synced, fetched):
        assert isinstance(each, error), repr(each)
        assert [name for name in named if name not in str(each)] == [], str(each)
    assert sessions.sent == []


#: `vector_type` as an app reads it from a setting: a text equal to the library's own, and not the same object
HALVED: dict[str, Any] = {'vector_type': json.loads('"halfvec"')}
WHOLE: dict[str, Any] = {'vector_type': json.loads('"vector"')}


@pytest.mark.parametrize(
    ('name', 'version', 'options', 'named'),
    [
        *(
            pytest.param(name, None, HALVED, 'halfvec', id=f"vector_type='halfvec' on {name}")
            for name in ('sqlite', 'duckdb', 'oracle', 'mariadb', 'mssql')
        ),
        pytest.param('mysql', (8, 4, 0), {}, 'PostgreSQL', id='a server known to be MySQL'),
    ],
)
def test_what_the_dialect_alone_refuses_is_refused_with_no_server_to_connect_to(
    name: str, version: tuple[int, ...] | None, options: dict[str, Any], named: str
):
    """PRD-D25: a refusal the dialect decides (`vector_type='halfvec'`, read from a setting, off PostgreSQL; any vector
    on a server an earlier connection found to be MySQL) raises `SchemaError` from `fetch_sync` with a query vector and
    from `check_vector_search_sync` where every connection fails (`stand_in`). Only a `mysql` engine that has not
    connected must ask its server whether it is MariaDB. Catches a connection opened first, so that the app's mistake
    shows as a network error, and an option recognised only when it is the library's own text object."""
    engine = stand_in(name, version, reached=False)
    table = searching(**options)
    with Session(engine) as session:
        outcomes = [
            raised(lambda: table.fetch_sync(request(*ITEM_NAMES), session, **nearest([1.0, 2.0, 3.0]))),
            raised(lambda: table.check_vector_search_sync(session)),
        ]
    for outcome in outcomes:
        assert isinstance(outcome, SchemaError), repr(outcome)
        assert named in str(outcome), str(outcome)


@pytest.mark.parametrize(
    ('name', 'version', 'options'),
    [
        pytest.param('oracle', None, {}, id='oracle'),
        pytest.param('oracle', None, {'max_exact_rows': 100}, id='oracle, max_exact_rows set'),
        pytest.param('mariadb', None, {}, id='mariadb'),
        pytest.param('mssql', (17, 0), {}, id='mssql'),
    ],
)
def test_the_check_of_a_source_that_is_no_table_returns_false_with_one_warning_and_reads_nothing(
    caplog: pytest.LogCaptureFixture, name: str, version: tuple[int, ...] | None, options: dict[str, Any]
):
    """PRD-D25: on the databases whose catalogue the check reads, a table over a select names no table to look up:
    `check_vector_search_sync` returns False after one WARNING, and needs no connection (`stand_in`). Catches a check
    that passes what it did not look at, on Oracle also where the index's own check has nothing to say, and one that
    looks the select's name up."""
    source = select(items).subquery('dtb_test_vec_select')
    table = SQLTable(source, ITEM_COLUMNS, vector_search=VectorSearch('v', 3, **options))
    with Session(stand_in(name, version, reached=False)) as session:
        outcome = checked_sync(table, session, caplog)
    assert (outcome.returned, outcome.error, len(outcome.warnings)) == (False, None, 1), outcome
    assert 'no Table' in outcome.warnings[0], outcome.warnings
    assert [vars(record).get('vector_field') for record in caplog.records] == ['v']


@pytest.mark.parametrize('name', ['mysql', 'oracle'])
def test_a_query_text_alone_reads_its_rows_back_by_a_uuid_key_in_an_in_list(name: str):
    """PRD-F50, PRD-F49: where the kept keys are bound in an `IN` list (MySQL, Oracle; `stand_in`), a `Uuid` key the
    column stores as 32 hexadecimal digits is bound as those digits, so the matches come back, best first. Catches
    keys bound without the column's type, which the driver refuses or no row equals."""
    first, second, other = (uuid.UUID(int=place) for place in (3, 1, 2))
    source = Table(
        'dtb_test_vec_keys', MetaData(), SQLColumn('id', Uuid, primary_key=True), SQLColumn('label', String(20))
    )
    engine = stand_in(name, (23, 0))
    source.create(engine)
    with engine.begin() as connection:
        rows = [(first, 'kiwi'), (second, 'a kiwi'), (other, 'fig')]
        connection.execute(source.insert(), [{'id': key, 'label': label} for key, label in rows])

    def in_label(words: Any) -> tuple[Any, Any]:
        place = func.instr(source.c.label, words, type_=Integer)
        return place > 0, -place

    table = SQLTable(source, [Column('id'), Column('label')], full_text_search=FullTextSearch(in_label))
    with Session(engine) as session:
        response = table.fetch_sync(request('id', 'label'), session, query_text='kiwi')
    assert (ids(response), response.recordsFiltered) == ([first, second], 2)


@pytest.mark.parametrize(
    ('vector_search', 'of', 'error', 'named'),
    [
        pytest.param(None, 'VecItem', TypeError, ('vector_search',), id='no vector_search'),
        pytest.param(VectorSearch('v', 3), 'VecItem', SchemaError, ('PostgreSQL', 'pgvector'), id='another database'),
        pytest.param(VectorSearch('v', 3), 'VecLink', SchemaError, ('VecLink',), id="another model's QuerySet"),
    ],
)
async def test_a_djangotable_declaration_check_that_cannot_start_raises_on_the_querysets_database(
    django_configured: None, vector_search: VectorSearch | None, of: str, error: type[Exception], named: tuple[str, ...]
):
    """PRD-D25: DjangoTable's `check_vector_search_sync(queryset)` and `check_vector_search(queryset)` on a QuerySet of
    Django's alias `memory_one`, an in-memory SQLite database on every leg (where `default` is the leg's own, PostgreSQL
    on its leg), raise as SQLTable's do: a table without `vector_search` raises `TypeError` naming it, and a declaration
    on that database raises `SchemaError` naming PostgreSQL with pgvector, and a QuerySet of another model (`VecLink`)
    raises `SchemaError` naming it, as `fetch_sync` does. `memory_one` holds no table, so a refusal that came after a
    catalogue or table statement fails as the database's own error. Catches DjangoTable without the check
    (`AttributeError`), a check that returns True for a table with nothing to check, the check run on `default` instead
    of the QuerySet's database (on the PostgreSQL leg no dialect refusal comes), and a field of the model checked for
    a QuerySet the table cannot serve."""
    from asgiref.sync import sync_to_async
    from django.db import connections

    from datatables_backend.django import DjangoTable
    from tests.djangoapp import models
    from tests.djangoapp.models import VecItem

    rows = getattr(models, of).objects.using('memory_one').all()
    try:  # Django keeps a connection per thread: the one sync_to_async's thread opens is closed at the end
        table = await sync_to_async(lambda: DjangoTable(VecItem, ITEM_COLUMNS, vector_search=vector_search))()
        synced = await sync_to_async(lambda: raised(lambda: table.check_vector_search_sync(rows)))()
        fetched = await raised_async(lambda: table.check_vector_search(rows))
    finally:
        await sync_to_async(connections.close_all)()
    for each in (synced, fetched):
        assert isinstance(each, error), repr(each)
        assert [name for name in named if name not in str(each)] == [], str(each)


# -- the second part: PostgreSQL with pgvector ---------------------------------------------------------------------

#: One `SELECT set_config(...)` for this transaction only: the setting ends with the test's transaction
SET_LOCALLY = text('SELECT set_config(:name, :value, true)')
#: The index forced on the test's own transaction, since small tables plan exactly (no sequential scan, bitmap scan or
#: sort where an index scan exists), with a candidate list of one row
FORCED = {'enable_seqscan': 'off', 'enable_bitmapscan': 'off', 'enable_sort': 'off', 'hnsw.ef_search': '1'}
#: pgvector 0.8.x's default (PRD-C21): an index scan under a filter stops at its candidate list
SCAN_OFF = {**FORCED, 'hnsw.iterative_scan': 'off'}
#: An iterative scan that stops after one tuple: a draw comes back short
SCAN_CUT = {**FORCED, 'hnsw.iterative_scan': 'relaxed_order', 'hnsw.max_scan_tuples': '1'}
COSINE_INDEX = text('CREATE INDEX dtb_test_vec_items_v ON dtb_test_vec_items USING hnsw (v vector_cosine_ops)')
#: The draw an index serves under a filter, in raw SQL: what the forced settings make of it
PLAIN_DRAW = text('SELECT id FROM dtb_test_vec_items WHERE team = :team ORDER BY v <=> CAST(:q AS vector) LIMIT :k')
#: A `halfvec(3)` expression index under cosine over the vector column `embedding` of `declared`, as a CREATE INDEX's
#: tail: what serves a `vector(3)` column under `vector_type='halfvec'`
HALFVEC_EXPRESSION = 'USING hnsw ((CAST(embedding AS halfvec(3))) halfvec_cosine_ops)'
#: `PLAIN_DRAW` over `declared`, computed in halfvec as pgvector's index on a halfvec column or a halfvec expression
#: serves it (decision 029, #576)
HALFVEC_DRAW = text(
    'SELECT id FROM dtb_test_vec_items WHERE team = :team '
    'ORDER BY CAST(embedding AS halfvec(3)) <=> CAST(:q AS halfvec(3)) LIMIT :k'
)


def precondition(holds: bool, why: str) -> None:
    """`pytest.fail` with ``why`` unless a test's setup holds: its `Failed` is no `AssertionError`, so
    no strict xfail takes a broken setup for the behaviour it waits for."""
    if not holds:
        pytest.fail(why)


def pgvector_installed(session: Session) -> str:
    """pgvector's version in the test database: the PostgreSQL legs need it, and the library creates no extension."""
    version = session.execute(text("SELECT extversion FROM pg_extension WHERE extname = 'vector'")).scalar()
    precondition(version is not None, 'the PostgreSQL legs need pgvector in the test database: CREATE EXTENSION vector')
    return str(version)


def item(key: int, team: str, vector: Sequence[float] | None, active: bool | None = None) -> dict[str, Any]:
    return {'id': key, 'label': f'item {key}', 'team': team, 'active': active, 'v': vector}


def loaded(session: Session, rows: list[dict[str, Any]], *, index: bool = False) -> None:
    """`items` created and loaded with ``rows``, with an HNSW index under cosine where asked, and committed, so that the
    async session reads it too."""
    pgvector_installed(session)
    items.create(session.connection())
    if rows:
        session.execute(items.insert(), rows)
    if index:
        session.execute(COSINE_INDEX)
    session.commit()


#: An HNSW index under cosine on the child table's vector column
CHUNKS_INDEX = text(
    'CREATE INDEX dtb_test_vec_chunks_embedding ON dtb_test_vec_chunks USING hnsw (embedding vector_cosine_ops)'
)
#: The child draw an index serves under the parents' filter, in raw SQL: what the forced settings make of it
CHUNKS_DRAW = text(
    'SELECT c.parent_id FROM dtb_test_vec_chunks AS c JOIN dtb_test_vec_items AS p ON p.id = c.parent_id '
    'WHERE p.team = :team ORDER BY c.embedding <=> CAST(:q AS vector) LIMIT :k'
)


def parent(key: int, team: str) -> dict[str, Any]:
    return {'id': key, 'label': f'item {key}', 'team': team}


def chunk(key: int, parent_key: int, vector: Sequence[float] | None) -> dict[str, Any]:
    return {'id': key, 'parent_id': parent_key, 'embedding': vector}


def children_loaded(
    session: Session, parent_rows: list[dict[str, Any]], chunk_rows: list[dict[str, Any]], *, index: bool = False
) -> None:
    """`parents` and `chunks` created and loaded, with `CHUNKS_INDEX` where asked, and committed (PRD-D26)."""
    pgvector_installed(session)
    parents.create(session.connection())
    chunks.create(session.connection())
    session.execute(parents.insert(), parent_rows)
    session.execute(chunks.insert(), chunk_rows)
    if index:
        session.execute(CHUNKS_INDEX)
    session.commit()


def set_locally(session: Session | Connection, settings: dict[str, str]) -> None:
    for name, value in settings.items():
        session.execute(SET_LOCALLY, {'name': name, 'value': value})


async def set_locally_async(async_session: AsyncSession | AsyncConnection, settings: dict[str, str]) -> None:
    for name, value in settings.items():
        await async_session.execute(SET_LOCALLY, {'name': name, 'value': value})


def rebuilt_until[T](
    session: Session,
    index: str,
    draw: Callable[[], T],
    holds: Callable[[T], bool],
    settings: dict[str, str] = SCAN_CUT,
) -> T:
    """What ``draw`` reads in the session's transaction under ``settings``, once it ``holds``: HNSW places rows in its
    graph at random, so a scan cut after one tuple finds another number of rows on each build of the index (MEASURED
    on pgvector 1.0.0, 30 builds over `MANY_FAR` and `NEAR_ROWS`: 32 to 37 of 37, all 37 on 4 builds). The index is
    rebuilt until the answer holds, at most ten times; then the test fails, as `precondition` does. The transaction that
    held is left open, its settings in force, for the library's draw on the same build."""
    for _ in range(10):
        set_locally(session, settings)
        answer = draw()
        if holds(answer):
            return answer
        session.rollback()
        session.execute(text(f'REINDEX INDEX {index}'))
        session.commit()
    pytest.fail(f'on ten builds of {index} the setup the test leans on did not hold: the test would not bite')


def vector_literal(vector: list[int]) -> str:
    return '[' + ','.join(map(str, vector)) + ']'


def exact(rows: list[dict[str, Any]], query: list[int], top_k: int, distance: Distance = 'cosine') -> list[int]:
    """The keys of the `top_k` nearest of ``rows``, ties by the key, as the reference evaluator answers (the Fit test
    below holds its distance to pgvector's)."""
    params = parse_request({'draw': 1, 'start': 0, 'length': top_k, 'columns': [{'data': 'id'}], 'order': []})
    answer = evaluate(
        (('id', 'number', True, True),),
        rows,
        params,
        beside=Beside(nearest=Nearest('v', tuple(query), distance, top_k)),
    )
    assert isinstance(answer, Answer), answer
    return list(answer.ids)


#: Six rows of `crimson` pointing away from the query, beside 54 of `blue` near it: an index scan that starts near the
#: query and stops at its candidate list finds no `crimson` row
QUERY = [4, 1, 0]
FAR_ROWS = [item(key, 'crimson', [-1, key % 3, 2]) for key in range(1, 7)]
NEAR_ROWS = [item(key, 'blue', [4, key % 3, key % 2]) for key in range(7, 61)]
#: `FAR_ROWS` and `NEAR_ROWS` as parents, each with one child row that holds the row's vector (PRD-D26)
ONE_CHILD_PARENTS = [parent(row['id'], row['team']) for row in [*FAR_ROWS, *NEAR_ROWS]]
ONE_CHILD_CHUNKS = [chunk(100 + row['id'], row['id'], row['v']) for row in [*FAR_ROWS, *NEAR_ROWS]]


def own_column(session: Session) -> Callable[..., SQLTable]:
    """`items` loaded with `FAR_ROWS` and `NEAR_ROWS`, and its builder."""
    loaded(session, [*FAR_ROWS, *NEAR_ROWS])
    return searching


def one_child_each(session: Session) -> Callable[..., SQLTable]:
    """The same rows as parents with one child vector each (PRD-D26), and their builder, which shows the nearest
    child's key as `chunk_id` (#602)."""
    children_loaded(session, ONE_CHILD_PARENTS, ONE_CHILD_CHUNKS)
    return lambda **options: SQLTable(
        parents,
        ITEM_COLUMNS,
        vector_search=VectorSearch('embedding', 3, **options),
        child_vectors=ChildVectors(cast('Any', chunks), 'parent_id', columns=[Column('chunk_id', field='id')]),
    )


@ON_PGVECTOR
@pytest.mark.parametrize(
    'shape', [pytest.param(own_column, id='own column'), pytest.param(one_child_each, id='child vectors')]
)
def test_no_statement_that_carries_the_query_vector_runs_twice_with_the_same_text(
    session: Session, shape: Callable[[Session], Callable[..., SQLTable]]
):
    """PRD-F49, PRD-D26, #609: a driver that prepares a statement it sees again (asyncpg always, psycopg 3 from its
    sixth execution) lets PostgreSQL switch it to a generic plan after five custom ones, which never uses the HNSW index
    under a scope (measured: 1,460 ms against 44). So the same request, the same vector and the same scope sent twice on
    one connection, at or below `max_exact_rows` and above it, sends each statement that carries the vector with a text
    of its own, on a table's own vector column and on child vectors. The tables declare a distance column, and the
    child vectors a child column (#602), so the page carries the vector too (asserted: at least the draw and the page
    of each of the four requests). Catches a draw or a page whose text repeats, which a page, a sort or a filter under
    one query vector sends over and over."""
    from sqlalchemy import event

    build = shape(session)
    sent: list[str] = []
    engine = session.get_bind().engine

    def record(_conn: Any, _cursor: Any, statement: str, *_: Any) -> None:
        if '<=>' in statement:
            sent.append(statement)

    event.listen(engine, 'before_cursor_execute', record)
    try:
        for options in ({}, {'max_exact_rows': 3}):
            table = build(top_k=3, distance_column=DISTANCE, **options)
            params = request(*ITEM_NAMES, column_search={'team': {'value': 'crimson'}})
            for _ in range(2):
                assert table.fetch_sync(params, session, **nearest(QUERY)).error is None
    finally:
        event.remove(engine, 'before_cursor_execute', record)
    precondition(len(sent) >= 8, f'the requests sent {len(sent)} statements that carry the vector')
    assert len(set(sent)) == len(sent), 'a statement that carries the query vector was sent twice with one text'


@ON_PGVECTOR
@pytest.mark.parametrize('options', [{}, {'max_exact_rows': 3}], ids=['exact side', 'index side'])
@pytest.mark.parametrize('mode', ['sync', 'async'])
async def test_a_request_with_a_query_vector_sends_todays_statements_and_no_more(
    session: Session, async_session: AsyncSession, mode: str, options: dict[str, Any]
):
    """PRD-F49, PRD-C21: every statement a request with a query vector sends, through either fetch, once the connection
    is open, with 6 of the 60 rows matching its filter: the total, the count that decides the side, the draw (exact at
    or below `max_exact_rows`, the index's above it, which finds all 3 rows here, so no setting is read) and the page,
    4 on either side. Catches a rework that adds a round trip to the draw or around it: the tests above pin the rows,
    the text of the statements that carry the vector, or that none is sent at all."""
    table = searching(top_k=3, **options)
    loaded(session, [*FAR_ROWS, *NEAR_ROWS])
    params = request(*ITEM_NAMES, column_search={'team': {'value': 'crimson'}})
    sent: list[str] = []
    if mode == 'sync':
        session.connection()  # a first connection learns the dialect, which is no statement of the request
        event.listen(session.get_bind(), 'before_cursor_execute', lambda *args: sent.append(args[2]))
        response = table.fetch_sync(params, session, **nearest(QUERY))
    else:
        await async_session.connection()
        event.listen(async_session.get_bind(), 'before_cursor_execute', lambda *args: sent.append(args[2]))
        response = await table.fetch(params, async_session, **nearest(QUERY))
    assert (response.error, response.recordsFiltered) == (None, 3)
    assert len(sent) == 4, sent


@ON_PGVECTOR
async def test_the_exact_side_finds_the_nearest_rows_a_forced_index_would_miss(
    session: Session, async_session: AsyncSession
):
    """PRD-C21, PRD-F49: with at most `max_exact_rows` rows matching (6 `crimson` rows of 60), the 3 nearest of them
    are answered exactly through `fetch_sync` and `fetch`, nearest first, though an HNSW index is forced on the
    transaction with its iterative scan off, under which the draw an index serves finds none of them (asserted first,
    so the test bites). `recordsTotal` is every row, `recordsFiltered` the rows kept. Catches the exact side ordered by
    an index (the filter applied after an approximate scan), the filter applied after the nearest rows were picked,
    and `recordsFiltered` read as the rows the filter leaves."""
    table = searching(top_k=3)
    loaded(session, [*FAR_ROWS, *NEAR_ROWS], index=True)
    expected = exact(FAR_ROWS, QUERY, 3)
    params = request(*ITEM_NAMES, column_search={'team': {'value': 'crimson'}})
    rebuilt_until(
        session,
        'dtb_test_vec_items_v',
        lambda: session.execute(PLAIN_DRAW, {'team': 'crimson', 'q': vector_literal(QUERY), 'k': 3}).scalars().all(),
        lambda missed: len(missed) < 3,
        SCAN_OFF,
    )
    synced = table.fetch_sync(params, session, **nearest(QUERY))
    await set_locally_async(async_session, SCAN_OFF)
    fetched = await table.fetch(params, async_session, **nearest(QUERY))
    for response in (synced, fetched):
        assert (ids(response), response.recordsTotal, response.recordsFiltered) == (expected, 60, 3)


@ON_PGVECTOR
async def test_rows_without_a_vector_do_not_count_toward_max_exact_rows(session: Session, async_session: AsyncSession):
    """PRD-C21: the count that decides the side leaves out rows whose vector is NULL. With `max_exact_rows` 3, three
    `crimson` rows with a vector and five without match the filter: the side is the exact one, so the three are
    answered though the forced index (iterative scan off) finds none of them (asserted). Catches NULL vectors counted,
    which takes the request above the bound, where the index's short answer loses the rows or raises."""
    table = searching(top_k=3, max_exact_rows=3)
    nulls = [item(key, 'crimson', None) for key in range(61, 66)]
    loaded(session, [*FAR_ROWS[:3], *nulls, *NEAR_ROWS], index=True)
    params = request(*ITEM_NAMES, column_search={'team': {'value': 'crimson'}})
    rebuilt_until(
        session,
        'dtb_test_vec_items_v',
        lambda: session.execute(PLAIN_DRAW, {'team': 'crimson', 'q': vector_literal(QUERY), 'k': 3}).scalars().all(),
        lambda missed: len(missed) < 3,
        SCAN_OFF,
    )
    synced = table.fetch_sync(params, session, **nearest(QUERY))
    await set_locally_async(async_session, SCAN_OFF)
    fetched = await table.fetch(params, async_session, **nearest(QUERY))
    for response in (synced, fetched):
        assert (ids(response), response.recordsFiltered) == (exact(FAR_ROWS[:3], QUERY, 3), 3)


@ON_PGVECTOR
@pytest.mark.parametrize('declared', [{'max_exact_rows': 3}, {}], ids=['a declared bound', 'the default bound'])
async def test_above_max_exact_rows_a_row_without_a_usable_vector_takes_no_part_where_the_draw_is_sorted(
    session: Session, async_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, declared: dict[str, int]
):
    """PRD-F49, PRD-C21: above `max_exact_rows`, on a table with no vector index, where the database answers the draw
    by sorting the matching rows, a row with a zero vector under cosine (whose distance is NaN, sorted above every
    number) or a NULL one (sorted last) still takes no part: two usable `crimson` rows, three zero vectors and two
    NULLs pass the bound of 3 (five rows with a vector), and the answer is the two usable rows, through `fetch_sync`
    and `fetch`. An iterative scan is set on, so that this short answer above the bound is kept on every pgvector
    (PRD-C21). Under the default bound (lowered to 3) the filtered request is answered exactly instead (#704), with
    the same rows. Catches either draw above the bound filling `top_k` with what sorts after every distance, as an
    index never does."""
    lowered(monkeypatch, bound=3)
    table = searching(top_k=3, **declared)
    usable = FAR_ROWS[:2]
    zeros = [item(key, 'crimson', [0, 0, 0]) for key in range(61, 64)]
    nulls = [item(key, 'crimson', None) for key in (64, 65)]
    loaded(session, [*usable, *zeros, *nulls, *NEAR_ROWS])
    params = request(*ITEM_NAMES, column_search={'team': {'value': 'crimson'}})
    scan_on = {'hnsw.iterative_scan': 'relaxed_order'}
    set_locally(session, scan_on)
    synced = table.fetch_sync(params, session, **nearest(QUERY))
    await set_locally_async(async_session, scan_on)
    fetched = await table.fetch(params, async_session, **nearest(QUERY))
    for response in (synced, fetched):
        assert (ids(response), response.recordsFiltered) == (exact(usable, QUERY, 3), 2)


@ON_PGVECTOR
async def test_zero_vectors_count_toward_max_exact_rows_so_the_index_answers(
    session: Session, async_session: AsyncSession
):
    """PRD-C21: the count that decides the side counts a zero vector under cosine, though such a row takes no part
    (PRD-F49). 37 usable `crimson` rows and five zero vectors pass the bound of 37, so the index answers, here a scan
    cut after one tuple with the iterative scan on, which finds fewer than the 37 exact rows (asserted on the same
    build first), through `fetch_sync` and `fetch`; without the zero vectors the 37 would be at the bound, and exact.
    Catches zero vectors left out of the count, which keeps the request exact and runs the exact draw over rows the
    count does not bound."""
    table = searching(top_k=37, max_exact_rows=37)
    zeros = [item(key, 'crimson', [0, 0, 0]) for key in range(101, 106)]
    loaded(session, [*MANY_FAR[:37], *zeros, *NEAR_ROWS], index=True)
    params = request(*ITEM_NAMES, column_search={'team': {'value': 'crimson'}}, length=37)
    rebuilt_until(
        session,
        'dtb_test_vec_items_v',
        lambda: session.execute(PLAIN_DRAW, {'team': 'crimson', 'q': vector_literal(QUERY), 'k': 37}).scalars().all(),
        lambda cut: len(cut) < 37,
    )
    synced = table.fetch_sync(params, session, **nearest(QUERY))
    await set_locally_async(async_session, SCAN_CUT)
    fetched = await table.fetch(params, async_session, **nearest(QUERY))
    for response in (synced, fetched):
        assert response.recordsFiltered < 37, ids(response)


#: 3,000 rows in ten teams, vectors of whole numbers spread over the space: under a filter, an index scan with
#: `relaxed_order` returns some rows out of distance order (MEASURED on pgvector 1.0.0: an inversion in 2 of 3 queries)
SPREAD_ROWS = text(
    "INSERT INTO dtb_test_vec_items (id, label, team, v) SELECT g, 'row', CASE WHEN g % 10 = 3 THEN 'crimson' "
    "ELSE 'blue' END, CAST('[' || (g % 101) || ',' || (g % 97) || ',' || (g % 89 + 1) || ']' AS vector) "
    'FROM generate_series(1, 3000) AS g'
)
#: The index forced, a short candidate list and `relaxed_order`, which leaves rows out of distance order
RELAXED = {**FORCED, 'hnsw.ef_search': '10', 'hnsw.iterative_scan': 'relaxed_order'}
SPREAD_DRAW = text(
    "SELECT id, v <=> CAST(:q AS vector) FROM dtb_test_vec_items WHERE team = 'crimson' "
    'ORDER BY v <=> CAST(:q AS vector) LIMIT 100'
)
SPREAD_DISTANCES = text('SELECT id, v <=> CAST(:q AS vector) FROM dtb_test_vec_items WHERE id = ANY(:ids)')


@ON_PGVECTOR
async def test_above_max_exact_rows_the_index_answer_is_ranked_again_by_distance(
    session: Session, async_session: AsyncSession
):
    """PRD-O10, PRD-C21: above `max_exact_rows` (300 `crimson` rows over a bound of 100, `top_k` 100), the index's
    answer under `relaxed_order` comes back out of distance order (asserted on the same build first, rebuilt until
    it does), and the library's rows come nearest first, a tie by the key, through `fetch_sync` and `fetch`. Catches
    the index's own order kept: an outer `ORDER BY d, k` over a subquery sorted by `d` is planned as an incremental
    sort that sorts only ties (decision 029: HNSW returns rows slightly out of order)."""
    table = searching(top_k=100, max_exact_rows=100)
    pgvector_installed(session)
    items.create(session.connection())
    session.execute(SPREAD_ROWS)
    session.execute(COSINE_INDEX)
    session.commit()
    query = [3, 2, 1]

    rebuilt_until(
        session,
        'dtb_test_vec_items_v',
        lambda: list(session.execute(SPREAD_DRAW, {'q': vector_literal(query)}).all()),
        lambda rows: any(first[1] > second[1] for first, second in pairwise(rows)),
        RELAXED,
    )
    params = request(*ITEM_NAMES, column_search={'team': {'value': 'crimson'}}, length=100)
    synced = table.fetch_sync(params, session, **nearest(query))
    await set_locally_async(async_session, RELAXED)
    fetched = await table.fetch(params, async_session, **nearest(query))
    for response in (synced, fetched):
        answered = ids(response)
        distance = dict(unforced(session, SPREAD_DISTANCES, {'ids': answered, 'q': vector_literal(query)}))
        assert answered == sorted(answered, key=lambda key: (distance[key], key))


#: `dtb_test_vec_keys` declared with a key of 3 characters, over a column the database holds as VARCHAR(10)
short_keyed = Table(
    'dtb_test_vec_keys',
    MetaData(),
    SQLColumn('k', String(3), primary_key=True),
    SQLColumn('label', String(10)),
    SQLColumn('v', Vector(3)),
)


@ON_PGVECTOR
def test_a_nearest_row_the_page_cannot_find_again_is_logged_naming_the_key_column(
    session: Session, caplog: pytest.LogCaptureFixture
):
    """PRD-F49 (the invariant of #570, checked as a request runs): a key column declared `String(3)` over one the
    database holds as `VARCHAR(10)` casts the draw's key `abcdef` to `abc` in the page's array, which finds no row:
    the page holds the two rows found, `recordsFiltered` the three drawn, and the WARNING `datatables_nearest_rows_lost`
    gives the number lost and the key column `k`, and no key. Catches a lost row dropped without a word."""
    pgvector_installed(session)
    session.execute(text('CREATE TABLE dtb_test_vec_keys (k varchar(10) PRIMARY KEY, label varchar(10), v vector(3))'))
    session.execute(
        text(
            "INSERT INTO dtb_test_vec_keys VALUES ('abcdef', 'long', '[1,0,0]'), ('xy', 'short', '[2,0,0]'), "
            "('z', 'one', '[3,0,0]')"
        )
    )
    session.commit()
    table = SQLTable(short_keyed, [Column('label')], vector_search=VectorSearch('v', 3, distance='l2'))
    caplog.set_level(logging.DEBUG, logger='datatables_backend')
    response = table.fetch_sync(request('label'), session, **nearest([0, 0, 0]))
    assert ([row['label'] for row in response.data], response.recordsFiltered) == (['short', 'one'], 3)
    told = [record for record in caplog.records if record.msg.startswith('datatables_nearest_rows_lost')]
    assert [
        (record.levelname, getattr(record, 'lost', None), getattr(record, 'key_column', None)) for record in told
    ] == [('WARNING', 1, 'k')]
    assert 'abcdef' not in logged_text(caplog)


def raised(call: Callable[[], object]) -> Exception | None:
    """What ``call`` raises, or None: a test of a refusal asserts on it, so that a library which answers instead
    fails by an `AssertionError`, as a strict xfail names, and not by `pytest.raises`' `Failed`."""
    try:
        call()
    except Exception as error:  # the outcome, asserted by the caller
        return error
    return None


async def raised_async(call: Callable[[], Awaitable[object]]) -> Exception | None:
    """`raised` for a coroutine."""
    try:
        await call()
    except Exception as error:  # the outcome, asserted by the caller
        return error
    return None


@ON_PGVECTOR
async def test_rows_with_a_zero_vector_count_toward_max_exact_rows(session: Session, async_session: AsyncSession):
    """PRD-C21: the count that decides the side counts every row whose vector is not NULL, a zero vector under cosine
    too, though such a row takes no part (PRD-F49). With `max_exact_rows` 3, three `crimson` rows with a vector and five
    with the zero vector match: the request is above the bound, where the forced index (iterative scan off) finds none
    of them (asserted), so it raises `SchemaError` through `fetch_sync` and `fetch`; the same rows with NULL in place of
    the zero vectors are answered exactly (the test above). Catches zero vectors left out of the count, which keeps the
    request on the exact side."""
    table = searching(top_k=3, max_exact_rows=3)
    zeros = [item(key, 'crimson', [0, 0, 0]) for key in range(61, 66)]
    loaded(session, [*FAR_ROWS[:3], *zeros, *NEAR_ROWS], index=True)
    params = request(*ITEM_NAMES, column_search={'team': {'value': 'crimson'}})
    rebuilt_until(
        session,
        'dtb_test_vec_items_v',
        lambda: session.execute(PLAIN_DRAW, {'team': 'crimson', 'q': vector_literal(QUERY), 'k': 3}).scalars().all(),
        lambda missed: len(missed) < 3,
        SCAN_OFF,
    )
    synced = raised(lambda: table.fetch_sync(params, session, **nearest(QUERY)))
    await set_locally_async(async_session, SCAN_OFF)
    fetched = await raised_async(lambda: table.fetch(params, async_session, **nearest(QUERY)))
    assert isinstance(synced, SchemaError), synced
    assert isinstance(fetched, SchemaError), fetched


#: `dtb_test_vec_keys` keyed by text in a collation that orders lower case first (ICU's root), where code points put
#: upper case first
collated = Table(
    'dtb_test_vec_keys',
    MetaData(),
    SQLColumn('k', String(10, collation='und-x-icu'), primary_key=True),
    SQLColumn('label', String(10)),
    SQLColumn('v', Vector(3)),
)
#: Four keys at one distance from the query, and one far from it
TIED = {'b': [1, 1, 0], 'B': [1, 1, 0], 'a': [1, 1, 0], 'A': [1, 1, 0], 'far': [-1, 0, 0]}


@ON_PGVECTOR
async def test_rows_tied_in_distance_come_in_the_key_columns_own_order(session: Session, async_session: AsyncSession):
    """PRD-O10: four rows at one distance from the query come in the order the database gives their key column (its
    collation, measured by a plain `ORDER BY`, which is not code-point order here: asserted), through `fetch_sync` and
    `fetch`, at or below `max_exact_rows`; the test after the next holds the same above it. Catches ties broken in
    Python (by code point) or left to the scan's order."""
    declaration = VectorSearch('v', 3, top_k=4)
    table = SQLTable(collated, [Column('k'), Column('label')], vector_search=declaration)
    pgvector_installed(session)
    collated.create(session.connection())
    session.execute(collated.insert(), [{'k': key, 'label': key, 'v': vector} for key, vector in TIED.items()])
    session.commit()
    measured = session.execute(text("SELECT k FROM dtb_test_vec_keys WHERE k <> 'far' ORDER BY k")).scalars().all()
    precondition(measured != sorted(measured), 'the collation orders as code points do: the test would not bite')
    params = request('k', 'label')
    synced = table.fetch_sync(params, session, **nearest([1, 1, 0]))
    fetched = await table.fetch(params, async_session, **nearest([1, 1, 0]))
    for response in (synced, fetched):
        assert response.error is None, response.error
        assert [row['k'] for row in response.data] == measured


#: `collated` with a team: 40 `crimson` keys of mixed case pointing away from the query, in three tied groups, and 54
#: `blue` ones near it
collated_teams = Table(
    'dtb_test_vec_keys',
    MetaData(),
    SQLColumn('k', String(10, collation='und-x-icu'), primary_key=True),
    SQLColumn('team', String(10)),
    SQLColumn('v', Vector(3)),
)
TIED_FAR = [
    {'k': f"{'abcdefghij'[place % 10]}{place // 20}".upper() if place // 10 % 2 else f"{'abcdefghij'[place % 10]}{place // 20}",
     'team': 'crimson', 'v': [-1, place % 3, 2]}
    for place in range(40)
]  # fmt: skip
TIED_NEAR = [{'k': f'z{place:02d}', 'team': 'blue', 'v': [4, place % 3, place % 2]} for place in range(54)]
KEYS_INDEX = text('CREATE INDEX dtb_test_vec_keys_v ON dtb_test_vec_keys USING hnsw (v vector_cosine_ops)')
KEYS_DRAW = text('SELECT k FROM dtb_test_vec_keys WHERE team = :team ORDER BY v <=> CAST(:q AS vector) LIMIT :k')
#: The database's ranking of given keys: by distance, then by the key column's own order
KEYS_RANKED = text('SELECT k FROM dtb_test_vec_keys WHERE k IN :keys ORDER BY v <=> CAST(:q AS vector), k').bindparams(
    bindparam('keys', expanding=True)
)
#: `KEYS_RANKED` with each key's distance
KEYS_DISTANCES = text(
    'SELECT k, v <=> CAST(:q AS vector) FROM dtb_test_vec_keys WHERE k IN :keys ORDER BY 2, k'
).bindparams(bindparam('keys', expanding=True))


def unforced(session: Session, statement: TextClause, values: dict[str, Any]) -> list[Any]:
    """The rows of ``statement`` on a connection of its own, where no setting the test's transaction forces applies:
    a checking query ordered by the distance could take the cut index scan there (the rows are committed)."""
    with session.get_bind().engine.connect() as connection:
        return list(connection.execute(statement, values).all())


def tied_against_code_points(session: Session, keys: list[str]) -> list[tuple[str, str]]:
    """The neighbours of the database's ranking of ``keys`` that tie in distance and come against code-point order:
    the pairs only the key column's collation puts in their place."""
    ranked = unforced(session, KEYS_DISTANCES, {'keys': keys, 'q': vector_literal(QUERY)})
    return [
        (first[0], second[0]) for first, second in pairwise(ranked) if first[1] == second[1] and first[0] > second[0]
    ]


@ON_PGVECTOR
async def test_a_short_answer_above_max_exact_rows_is_ranked_by_distance_then_the_key_columns_order(
    session: Session, async_session: AsyncSession
):
    """PRD-O10, PRD-C21: above `max_exact_rows` (40 `crimson` rows over a bound of 37, `top_k` 37), the index's answer,
    cut short by an iterative scan stopped after one tuple (asserted), comes ranked as the database ranks those keys:
    by distance, then by the key column's collation (ICU's root, not code-point order: asserted), through `fetch_sync`
    and `fetch`; the rows tie in three groups of distance. Asserted first: the cut answer holds at least two rows and
    two neighbours tied in distance whose collation order is not their code-point order (MEASURED on pgvector 1.0.0,
    five builds: 32 to 36 rows, 14 to 17 such pairs). It cannot pass with the exact rows, which are 37. Catches
    the index's own order kept, ties broken in Python, and the exact rows answered above the bound."""
    declaration = VectorSearch('v', 3, top_k=37, max_exact_rows=37)
    table = SQLTable(collated_teams, [Column('k'), Column('team')], vector_search=declaration)
    pgvector_installed(session)
    collated_teams.create(session.connection())
    session.execute(collated_teams.insert(), [*TIED_FAR, *TIED_NEAR])
    session.execute(KEYS_INDEX)
    session.commit()
    keys = [row['k'] for row in TIED_FAR]
    measured = (
        session.execute(text("SELECT k FROM dtb_test_vec_keys WHERE team = 'crimson' ORDER BY k")).scalars().all()
    )
    precondition(measured != sorted(keys), 'the collation orders as code points do: the test would not bite')
    params = request('k', 'team', column_search={'team': {'value': 'crimson'}}, length=37)
    rebuilt_until(
        session,
        'dtb_test_vec_keys_v',
        lambda: list(session.execute(KEYS_DRAW, {'team': 'crimson', 'q': vector_literal(QUERY), 'k': 37}).scalars()),
        lambda cut: 2 <= len(cut) < 37 and bool(tied_against_code_points(session, cut)),
    )
    synced = table.fetch_sync(params, session, **nearest(QUERY))
    await set_locally_async(async_session, SCAN_CUT)
    fetched = await table.fetch(params, async_session, **nearest(QUERY))
    for response in (synced, fetched):
        assert response.error is None, response.error
        answered = [row['k'] for row in response.data]
        assert len(answered) == response.recordsFiltered < 37
        ranked = unforced(session, KEYS_RANKED, {'keys': answered, 'q': vector_literal(QUERY)})
        assert answered == [row[0] for row in ranked]


def vector_keyed(sql_type: TypeEngine[Any]) -> Table:
    """`dtb_test_vec_keys` keyed by a column `k` of ``sql_type``, beside a `label` and a vector."""
    return Table(
        'dtb_test_vec_keys',
        MetaData(),
        SQLColumn('k', sql_type, primary_key=True, autoincrement=False),
        SQLColumn('label', String(10)),
        SQLColumn('v', Vector(3)),
    )


def vector_loaded(case: KeyCase, session: Session) -> str | None:
    """`vector_keyed` of the case's type, loaded with its rows, the i-th row's vector at distance i + 1 from the zero
    query under l2, and committed; or the database's reason where it cannot key or hold them (no table left)."""
    source = vector_keyed(case.sql_type)
    rows = [{'k': key, 'label': label, 'v': [place + 1, 0, 0]} for place, (key, label) in enumerate(case.rows.items())]
    try:
        source.create(session.connection())
        session.execute(source.insert(), rows)
        session.commit()
    except StatementError as error:
        session.rollback()
        source.drop(session.connection(), checkfirst=True)
        session.commit()
        return str(error.orig or error)[:100]
    return None


#: The answers each key column type must give: the labels with no order (nearest first, the rows' order), a page of
#: two from the second under that order (the page's keys), and the labels in a client order (every key of the draw)
def walk_requests(labels: list[str]) -> list[tuple[dict[str, Any], list[str]]]:
    return [
        ({}, labels),
        ({'start': 1, 'length': 2}, labels[1:3]),
        ({'order': [{'column': 0, 'dir': 'desc'}]}, sorted(labels, reverse=True)),
    ]


async def walked(table: SQLTable, params: Any, path: str, sessions: Sessions) -> object:
    """What one path (`fetch_sync` or `fetch`) makes of the zero query: the labels of its rows in order, the error it
    answered, `refused` for a `TypeError` before any statement that names `query_vector` and the key kinds
    (`KEY_KINDS`), or what else it raised."""
    sessions.sent.clear()
    try:
        response = (
            table.fetch_sync(params, sessions.session, **nearest([0, 0, 0]))
            if path == 'fetch_sync'
            else await table.fetch(params, sessions.async_session, **nearest([0, 0, 0]))
        )
    except Exception as error:  # every case's failure in one run; the rollback keeps the sessions usable
        sessions.session.rollback()
        await sessions.async_session.rollback()
        named = all(word in str(error) for word in ('query_vector', *KEY_KINDS))
        if isinstance(error, TypeError) and not sessions.sent and named:
            return 'refused'
        return f'{type(error).__name__} after {len(sessions.sent)} statements: {str(error)[:100]}'
    return [row['label'] for row in response.data] if response.error is None else f'answered {response.error}'


async def walk_answers(case: KeyCase, declaration: VectorSearch, sessions: Sessions) -> list[Any]:
    """What `fetch_sync` and `fetch` answer for the case that differs from what they should: a type of no key kind is
    refused with `TypeError` naming `query_vector` before any statement; any other finds each row of the draw again
    by its key, for each request of `walk_requests`."""
    table = SQLTable(vector_keyed(case.sql_type), [Column('label')], vector_search=declaration)
    asked: list[tuple[dict[str, Any], object]] = (
        [({}, 'refused')] if case.kind is None else list(walk_requests(list(case.rows.values())))
    )
    wrong: list[Any] = []
    for body, expected in asked:
        for path in ('fetch_sync', 'fetch'):
            got = await walked(table, request('label', **body), path, sessions)
            if got != expected:
                wrong.append((repr(case.sql_type), body, path, got))
    return wrong


@ON_PGVECTOR
async def test_every_key_column_type_finds_each_nearest_row_again_or_is_refused_before_any_statement(
    session: Session, async_session: AsyncSession
):
    """PRD-F49, PRD-F48 (the invariant of #570): on every type PostgreSQL's module exports and the key types it does
    not list (tests/test_sql_ranked.py's `key_cases`), each row of the draw is found again by its key through
    `fetch_sync` and `fetch`, with no order (nearest first), for a page under that order (the page's keys go back) and
    in a client order (every key of the draw goes back), or the key column is refused with `TypeError` naming
    `query_vector` before any statement: a date, a decimal with a scale, a float, binary, an `Enum`, JSON, a decorator
    over a decorator or one that changes the comparison in SQL. Catches a key that comes back from the database in a
    form the array of keys does not match (a UUID's text, a whole `Decimal`, a padded fixed-length text), a matched
    row dropped, and a key column refused for a kind `ranked` takes. A type the database cannot key or load is left
    out (named in a failure's message); the walk still needs a case of each kind to have run."""
    declaration = VectorSearch('v', 3, distance='l2', top_k=10)
    pgvector_installed(session)
    sessions = Sessions(session, async_session)
    event.listen(session.get_bind(), 'before_cursor_execute', lambda *args: sessions.sent.append(args[2]))
    event.listen(async_session.get_bind(), 'before_cursor_execute', lambda *args: sessions.sent.append(args[2]))
    failures: list[Any] = []
    unkeyable: list[tuple[str, str]] = []
    exercised: set[str | None] = set()
    for case in key_cases(session.get_bind().dialect):
        if case.rows and (problem := vector_loaded(case, session)) is not None:
            unkeyable.append((repr(case.sql_type), problem))
            continue
        exercised.add(case.kind)
        failures += await walk_answers(case, declaration, sessions)
        session.rollback()
        if case.rows:  # dropped through the async engine, so asyncpg's prepared statements of the table go too
            await (await async_session.connection()).run_sync(vector_keyed(case.sql_type).drop)
            await async_session.commit()
        # psycopg prepares a statement it has run five times, and the draw's text is the same for every case: the next
        # case, whose key column has another type, runs on new connections, which hold no plan of the old one
        await (await async_session.connection()).invalidate()
        await async_session.rollback()
        session.connection().invalidate()
        session.rollback()
    unkeyed_text = '\n'.join(f'not a key column here: {each}' for each in unkeyable)
    assert failures == [], '\n'.join([*map(repr, failures), unkeyed_text])
    assert exercised == {None, 'int', 'text', 'uuid'}, unkeyed_text


@ON_PGVECTOR
async def test_a_fixed_length_text_key_finds_each_nearest_row_again(session: Session, async_session: AsyncSession):
    """PRD-F49 (#570's `CHAR(n)` case): on a CHAR(8) key holding `abc`, which PostgreSQL pads, and `abcdefgh`, both
    nearest rows are found again through `fetch_sync` and `fetch` (the leg's sync driver, and its async one: psycopg
    or asyncpg), with no order, for a page of the second, and in a client order. Catches the draw's keys bound as an
    array of text against the padded column, which compares as text and loses `abc`."""
    source = vector_keyed(CHAR(8))
    table = SQLTable(source, [Column('label')], vector_search=VectorSearch('v', 3, distance='l2'))
    pgvector_installed(session)
    source.create(session.connection())
    session.execute(
        source.insert(),
        [{'k': 'abc', 'label': 'short', 'v': [1, 0, 0]}, {'k': 'abcdefgh', 'label': 'full', 'v': [2, 0, 0]}],
    )
    session.commit()
    for body, expected in walk_requests(['short', 'full']):
        params = request('label', **body)
        synced = table.fetch_sync(params, session, **nearest([0, 0, 0]))
        fetched = await table.fetch(params, async_session, **nearest([0, 0, 0]))
        for response in (synced, fetched):
            assert response.error is None, response.error
            assert [row['label'] for row in response.data] == expected, body


def all_items(max_length: int) -> DTParams:
    """A request for all rows (`length` -1) of `items`' columns, read under ``max_length``."""
    columns = [{'data': name, 'searchable': True, 'orderable': True} for name in ITEM_NAMES]
    return parse_request({'draw': 1, 'start': 0, 'length': -1, 'columns': columns}, max_length=max_length)


@ON_PGVECTOR
def test_the_rows_kept_decide_a_request_for_all_rows(session: Session):
    """PRD-C11, PRD-F49: with a query vector the filtered count of a request for all rows (`length` -1) is the number
    of rows kept: with `top_k` 5 over 8 rows, a maximum of 4 is refused `page_out_of_range` with the counts 8 and 5,
    and a maximum of 5 answers the 5 rows, nearest first. Catches the count read from the rows the filters leave (8, so
    the second is refused too) and a draw that varies with the page."""
    table = searching(top_k=5)
    rows = [item(key, 'blue', [key, 1, 0]) for key in range(1, 9)]
    loaded(session, rows)
    refused = table.fetch_sync(all_items(4), session, **nearest([1, 0, 0]))
    assert (refused.errorCode, refused.recordsTotal, refused.recordsFiltered, refused.data) == (
        'page_out_of_range',
        8,
        5,
        [],
    )
    answered = table.fetch_sync(all_items(5), session, **nearest([1, 0, 0]))
    assert ids(answered) == exact(rows, [1, 0, 0], 5)


#: Twelve rows of small vectors, several at one distance from most queries
SMALL_ROWS = [item(key, 'blue', [key % 3 - 1, key % 5 - 2, 1]) for key in range(1, 13)]


@ON_PGVECTOR
@pytest.mark.parametrize(('vector', 'options'), ACCEPTED)
async def test_each_accepted_form_of_a_vector_finds_the_rows_its_floats_find(
    session: Session, async_session: AsyncSession, vector: Callable[[], object], options: dict[str, Any]
):
    """PRD-F49: on PostgreSQL each form of a vector the rules accept (whole numbers, a tuple, a sized iterable of
    numbers `float()` reads, `Fraction`s, the largest magnitudes pgvector stores, a zero vector under l2 and
    inner_product, and under `vector_type='halfvec'` the largest and smallest elements halfvec holds once rounded)
    answers, through `fetch_sync` and `fetch`, the rows and counts the list of its elements read through `float()`
    answers. Catches a form accepted by the checks and then bound otherwise (a tuple's or a `Fraction`'s text, an
    iterable read twice, a magnitude bound past what float4 holds), and a halfvec element the checks accept that the
    database refuses ('out of range for type halfvec', with the value in its text), which the SQLite tests cannot
    see."""
    table = searching(**options, top_k=5)
    loaded(session, SMALL_ROWS)
    params = request(*ITEM_NAMES)
    floats = [float(cast('SupportsFloat', each)) for each in cast('Iterable[object]', vector())]
    expected = table.fetch_sync(params, session, **nearest(floats))
    assert expected.error is None, expected.error
    answered = [
        table.fetch_sync(params, session, **nearest(vector())),
        await table.fetch(params, async_session, **nearest(vector())),
    ]
    for response in answered:
        assert (ids(response), response.recordsFiltered) == (ids(expected), expected.recordsFiltered)


def wide(columns: int) -> tuple[SQLTable, DTParams]:
    """`items` with ``columns`` columns that all read `label`, declaring its vector column, and a request whose global
    search `item` covers every one of them: one condition each (PRD-C17)."""
    names = [f'e{number}' for number in range(columns)]
    table = SQLTable(
        items, [Column(name, field='label') for name in names], vector_search=VectorSearch('v', 3, top_k=3)
    )
    return table, request(*names, search={'value': 'item'})


@ON_PGVECTOR
async def test_a_users_mistake_beside_a_query_vector_is_answered_before_any_statement(
    session: Session, async_session: AsyncSession
):
    """PRD-A6, PRD-C11, PRD-E3: a mistake the plan finds is answered before anything runs, a query vector beside it or
    not: a SearchBuilder criterion `id = abc` is answered `invalid_number`, and a request one condition over the budget
    `request_too_large`, through `fetch_sync` and `fetch`, with no statement sent (neither the count that decides
    PRD-C21 nor the nearest rows); a request at the budget is answered, since the nearest rows' keys take no condition
    of it. Catches the draw or its count run before the plan's refusal (a half-run request, PRD-A6), and the draw's
    keys counted in PRD-C17's budget."""
    table = searching(top_k=3)
    loaded(session, SMALL_ROWS)
    within_table, within = wide(BUDGET)
    over_table, over = wide(BUDGET + 1)
    answered = within_table.fetch_sync(within, session, **nearest([1, 0, 0]))
    assert (answered.errorCode, answered.recordsFiltered) == (None, 3)
    sent: list[str] = []
    event.listen(session.get_bind(), 'before_cursor_execute', lambda *args: sent.append(args[2]))
    event.listen(async_session.get_bind(), 'before_cursor_execute', lambda *args: sent.append(args[2]))
    mistaken = request(*ITEM_NAMES, **criterion('id', '=', 'abc'))
    responses = [
        (table.fetch_sync(mistaken, session, **nearest([1, 0, 0])), 'invalid_number'),
        (await table.fetch(mistaken, async_session, **nearest([1, 0, 0])), 'invalid_number'),
        (over_table.fetch_sync(over, session, **nearest([1, 0, 0])), 'request_too_large'),
        (await over_table.fetch(over, async_session, **nearest([1, 0, 0])), 'request_too_large'),
    ]
    assert [(response.errorCode, response.data) for response, _ in responses] == [(code, []) for _, code in responses]
    assert sent == []


@ON_PGVECTOR
def test_two_query_vectors_share_one_cached_total_and_each_is_counted(session: Session):
    """PRD-F49, PRD-C8, PRD-C15: a query vector is a filter, so under a cached total its `recordsFiltered` is still the
    rows kept (the shortcut of PRD-C8 is not taken), and no cache key holds it: a request without a vector and two with
    different vectors put one total under one key. Catches the vector's count answered by the cached total, and a
    total cached per vector."""
    store = Store()
    table = SQLTable(items, ITEM_COLUMNS, total_cache=store, vector_search=VectorSearch('v', 3, top_k=3))
    rows = [item(key, 'blue', [key, 1, 0]) for key in range(1, 9)]
    loaded(session, rows)
    answers = [
        table.fetch_sync(request(*ITEM_NAMES), session, cache_namespace='app', **extra)
        for extra in ({}, nearest([1, 0, 0]), nearest([0, 1, 0]))
    ]
    assert [(answer.recordsTotal, answer.recordsFiltered, ids(answer)) for answer in answers] == [
        (8, 8, list(range(1, 9))),
        (8, 3, exact(rows, [1, 0, 0], 3)),
        (8, 3, exact(rows, [0, 1, 0], 3)),
    ]
    assert store.puts == 1
    assert len(set(store.keys)) == 1


#: The rows `max_exact_rows`' default is tried with: the first `:crimson` rows `crimson` and pointing away from the
#: query `[1,2,3]`, the 2,000 after them `blue` and near it, each vector of small whole numbers, repeating every 1,001
#: rows, so many tie. An index scan under the filter `crimson` starts among the blue rows, so a cut scan comes back
#: short (MEASURED on pgvector 1.0.0: none of 100; without a filter the iterative scan is not cut, so the test filters)
GENERATED_ROWS = text(
    "INSERT INTO dtb_test_vec_items (id, label, team, v) SELECT g, 'row', "
    "CASE WHEN g <= :crimson THEN 'crimson' ELSE 'blue' END, "
    "CAST('[' || (CASE WHEN g <= :crimson THEN -1 ELSE 1 END) * (g % 7 + 1) || ',' || (g % 11 + 1) || ',' "
    "|| (CASE WHEN g <= :crimson THEN -1 ELSE 1 END) * (g % 13 + 1) || ']' AS vector) "
    'FROM generate_series(1, :crimson + 2000) AS g'
)


def generated(crimson: int) -> list[dict[str, Any]]:
    """`GENERATED_ROWS`' `crimson` rows as the reference evaluator reads them."""
    return [item(key, 'crimson', [-(key % 7 + 1), key % 11 + 1, -(key % 13 + 1)]) for key in range(1, crimson + 1)]


#: The attributes every log record has; what else a record holds is its `extra`
RECORD_ATTRIBUTES = frozenset(vars(logging.makeLogRecord({}))) | {'message', 'asctime'}


def short_answers(caplog: pytest.LogCaptureFixture) -> list[dict[str, Any]]:
    """The `extra` of each record of the event `datatables_nearest_rows_short` (PRD-C21), each asserted to be a WARNING
    of the library's logger."""
    told = [record for record in caplog.records if record.msg == 'datatables_nearest_rows_short']
    assert all((record.name, record.levelname) == ('datatables_backend', 'WARNING') for record in told), told
    return [{key: value for key, value in vars(record).items() if key not in RECORD_ATTRIBUTES} for record in told]


def statements_setting_pgvector(sent: list[str]) -> list[str]:
    """The statements that set a pgvector setting (PRD-D25: the library sets none). It reads the statements sent
    through the test's engines only."""
    return [each for each in sent if re.search(r'(set_config|\bSET\b)[^;]*\b(hnsw|ivfflat)\.', each, re.IGNORECASE)]


@ON_PGVECTOR
@pytest.mark.parametrize(
    ('matching', 'statements'),
    [(10_000, 4), (10_001, 7)],
    ids=['ten thousand', 'one more'],
)
def test_max_exact_rows_of_none_means_ten_thousand(
    session: Session, caplog: pytest.LogCaptureFixture, matching: int, statements: int
):
    """PRD-D25, PRD-C21: `max_exact_rows` None, the default, means 10,000: with 10,000 rows matching the filter (of
    12,000) the 100 nearest are answered exactly at once (total, count, draw, page); with 10,001 the request looks the
    index up, probes it, misses, counts again and answers exactly (three statements more). Both answer the true rows though a
    forced index with an iterative scan cut after one tuple answers few (asserted), with no short-answer WARNING.
    Catches a default below 10,000 (the first case sends seven statements), one above it (the second sends four), and a
    filtered request above the bound answered by the index draw alone, which comes back short."""
    table = searching()
    pgvector_installed(session)
    items.create(session.connection())
    session.execute(GENERATED_ROWS, {'crimson': matching})
    session.execute(COSINE_INDEX)
    session.commit()
    rebuilt_until(
        session,
        'dtb_test_vec_items_v',
        lambda: session.execute(PLAIN_DRAW, {'team': 'crimson', 'q': '[1,2,3]', 'k': 100}).scalars().all(),
        lambda missed: len(missed) < 100,
        SCAN_CUT,
    )
    caplog.set_level(logging.DEBUG, logger='datatables_backend')
    params = request(*ITEM_NAMES, column_search={'team': {'value': 'crimson'}}, length=100)
    sent: list[str] = []
    event.listen(session.get_bind(), 'before_cursor_execute', lambda *args: sent.append(args[2]))
    response = table.fetch_sync(params, session, **nearest([1, 2, 3]))
    assert (ids(response), response.recordsFiltered) == (exact(generated(matching), [1, 2, 3], 100), 100)
    assert len(sent) == statements, sent
    assert short_answers(caplog) == []


#: 40 `crimson` rows away from the query beside the near `blue` ones: above a bound of 37, a draw the cut scan makes
#: under the filter comes back short
MANY_FAR = [item(key, 'crimson', [-1, key % 3, 2]) for key in range(61, 101)]


@ON_PGVECTOR
async def test_a_short_answer_above_max_exact_rows_keeps_the_rows_found_and_says_so_once(
    session: Session, async_session: AsyncSession, caplog: pytest.LogCaptureFixture
):
    """PRD-C21, PRD-D25: above `max_exact_rows` (40 `crimson` rows over a bound of 37, `top_k` 37), with the iterative
    scan on but cut after one tuple, the index's short answer is kept through `fetch_sync` and `fetch`: no exact rerun
    (fewer than 37 rows), `recordsFiltered` their number, each row of the filter, and one WARNING
    `datatables_nearest_rows_short` each that gives the vector field `v` and 37, with `cause` `short` (PRD-D26's other
    cause is `capped`), and no value of the request; no statement sets a pgvector setting. Catches an exact rerun
    (whose cost a client could drive), a count of the matching rows, the short answer raised or answered with an error
    code, a warning missing, repeated, without the field, the bound or the cause, or with the filter's value, and the
    library setting `hnsw.*` itself."""
    table = searching(top_k=37, max_exact_rows=37)
    loaded(session, [*MANY_FAR, *NEAR_ROWS], index=True)
    sent: list[str] = []
    event.listen(session.get_bind(), 'before_cursor_execute', lambda *args: sent.append(args[2]))
    event.listen(async_session.get_bind(), 'before_cursor_execute', lambda *args: sent.append(args[2]))
    params = request(*ITEM_NAMES, column_search={'team': {'value': 'crimson'}}, length=37)
    rebuilt_until(
        session,
        'dtb_test_vec_items_v',
        lambda: session.execute(PLAIN_DRAW, {'team': 'crimson', 'q': vector_literal(QUERY), 'k': 37}).scalars().all(),
        lambda cut: len(cut) < 37,
    )
    await set_locally_async(async_session, SCAN_CUT)
    sent.clear()
    caplog.set_level(logging.DEBUG, logger='datatables_backend')
    responses = [
        table.fetch_sync(params, session, **nearest(QUERY)),
        await table.fetch(params, async_session, **nearest(QUERY)),
    ]
    for response in responses:
        assert response.error is None, response.error
        assert len(response.data) == response.recordsFiltered < 37
        assert {row['team'] for row in response.data} <= {'crimson'}
    told = short_answers(caplog)
    assert len(told) == 2, told
    assert all({'v', 37} <= set(each.values()) and each.get('cause') == 'short' for each in told), told
    assert 'crimson' not in logged_text(caplog)
    assert statements_setting_pgvector(sent) == []


@ON_PGVECTOR
async def test_a_short_answer_with_the_iterative_scan_off_raises_naming_both_settings(
    session: Session, async_session: AsyncSession
):
    """PRD-C21: above `max_exact_rows` (40 `crimson` rows over a bound of 2), with both iterative scans off (the test
    sets `hnsw.iterative_scan` off; `ivfflat.iterative_scan` is off by default), pgvector 0.8.x's default, the index's
    short answer raises `SchemaError` from `fetch_sync` and `fetch`, giving each setting with the value the server
    gave, `off`, the statements that set one (`relaxed_order`, #607) for the role the app logged in as and for the database, by their names, after the one that loads pgvector in the session
    (`fetch_sync` runs after a `SET ROLE` to `pg_read_all_data`, whose settings would not apply at login), and the
    floor 0.8.0 (the branch pgvector before 0.8.0 also takes, where neither is known), without the filter's value.
    Catches a short answer kept (a page that hides the setting), raised without the fix, the values or the names, the
    current role named in place of the login, answered with an error code, or one that quotes the filter."""
    table = searching(top_k=2, max_exact_rows=2)
    loaded(session, [*MANY_FAR, *NEAR_ROWS], index=True)
    params = request(*ITEM_NAMES, column_search={'team': {'value': 'crimson'}})
    rebuilt_until(
        session,
        'dtb_test_vec_items_v',
        lambda: session.execute(PLAIN_DRAW, {'team': 'crimson', 'q': vector_literal(QUERY), 'k': 2}).scalars().all(),
        lambda missed: len(missed) < 2,
        SCAN_OFF,
    )
    set_locally(session, {'role': 'pg_read_all_data'})  # after the setup, whose REINDEX this role may not run
    login, current, database = session.execute(text('SELECT session_user, current_user, current_database()')).one()
    precondition(login != current, 'SET ROLE did not change the current role: the test would not tell them apart')
    await set_locally_async(async_session, SCAN_OFF)
    synced = raised(lambda: table.fetch_sync(params, session, **nearest(QUERY)))
    fetched = await raised_async(lambda: table.fetch(params, async_session, **nearest(QUERY)))
    needed = (
        'hnsw.iterative_scan: off',
        'ivfflat.iterative_scan: off',
        "SELECT CAST('[0]' AS vector);",
        f'ALTER ROLE "{login}" SET hnsw.iterative_scan = relaxed_order',
        f'ALTER DATABASE "{database}" SET hnsw.iterative_scan = relaxed_order',
        'ivfflat.iterative_scan = relaxed_order for an IVFFlat index',
        '0.8.0',
    )
    for error in (synced, fetched):
        assert isinstance(error, SchemaError), error
        message = str(error)
        for each in needed:
            assert each in message, message
        assert current not in message, message
        assert 'crimson' not in message, message


@ON_PGVECTOR
async def test_a_short_answer_with_only_the_ivfflat_scan_on_is_kept(
    session: Session, async_session: AsyncSession, caplog: pytest.LogCaptureFixture
):
    """PRD-C21: with `hnsw.iterative_scan` off and `ivfflat.iterative_scan` on, the HNSW index's short answer above
    `max_exact_rows` (40 `crimson` rows over a bound of 2, a candidate list of one row) is kept through `fetch_sync`
    and `fetch`, as the library cannot tell which index answered: no error, `recordsFiltered` the rows found, and one
    WARNING `datatables_nearest_rows_short` each. Catches a rule that reads `hnsw.iterative_scan` alone, which raises
    for an adopter who turned on the setting of an IVFFlat index as the error tells them."""
    table = searching(top_k=2, max_exact_rows=2)
    loaded(session, [*MANY_FAR, *NEAR_ROWS], index=True)
    params = request(*ITEM_NAMES, column_search={'team': {'value': 'crimson'}})
    settings = {**SCAN_OFF, 'ivfflat.iterative_scan': 'relaxed_order'}
    rebuilt_until(
        session,
        'dtb_test_vec_items_v',
        lambda: session.execute(PLAIN_DRAW, {'team': 'crimson', 'q': vector_literal(QUERY), 'k': 2}).scalars().all(),
        lambda missed: len(missed) < 2,
        settings,
    )
    await set_locally_async(async_session, settings)
    caplog.set_level(logging.DEBUG, logger='datatables_backend')
    responses = [
        table.fetch_sync(params, session, **nearest(QUERY)),
        await table.fetch(params, async_session, **nearest(QUERY)),
    ]
    for response in responses:
        assert response.error is None, response.error
        assert len(response.data) == response.recordsFiltered < 2
    assert len(short_answers(caplog)) == 2


@ON_PGVECTOR
def test_a_new_connection_reads_the_iterative_scan_setting_only_beside_a_vector_cast():
    """PRD-C21's reading of the setting (#571), an engine fact pinned: on a new connection that has touched no vector,
    `current_setting('hnsw.iterative_scan', true)` alone is NULL, since pgvector's library is not loaded there; with a
    constant `CAST('[0]' AS vector)` in the same statement it is the setting's value. So a reading without the cast,
    on a backend a pooler hands out, would find neither setting known and raise where pgvector 1.0.0 keeps the short
    answer. Asserted first: no role or
    database sets the setting and no preload names pgvector, either of which makes the reading alone a value. It pins
    the engine, not the library: a change in either fact turns this red, and the library's reading must follow it. The
    test after it replays the library's own reading on such a connection."""
    engine = create_engine(SQL_URLS[0], poolclass=NullPool)
    try:
        with engine.connect() as connection:
            installed = connection.execute(
                text("SELECT extversion FROM pg_extension WHERE extname = 'vector'")
            ).scalar()
            preset = connection.execute(
                text(
                    'SELECT count(*) FROM pg_db_role_setting, unnest(setconfig) AS setting '
                    "WHERE setting LIKE 'hnsw.%' OR setting LIKE 'ivfflat.%'"
                )
            ).scalar_one()
            preloaded = [
                connection.execute(text(f'SHOW {name}')).scalar()
                for name in ('shared_preload_libraries', 'session_preload_libraries')
            ]
        precondition(installed is not None, 'the PostgreSQL legs need pgvector in the test database')
        precondition(preset == 0, 'a role or database sets an iterative scan: the reading alone would be a value')
        precondition(not any('vector' in str(each) for each in preloaded), f'pgvector is preloaded: {preloaded}')
        with engine.connect() as connection:
            alone = connection.execute(text("SELECT current_setting('hnsw.iterative_scan', true)")).scalar()
        with engine.connect() as connection:
            beside = connection.execute(
                text("SELECT current_setting('hnsw.iterative_scan', true), CAST('[0]' AS vector)")
            ).first()
    finally:
        engine.dispose()
    assert alone is None
    assert beside is not None
    assert beside[0] in ('off', 'strict_order', 'relaxed_order'), beside


@ON_PGVECTOR
def test_the_reading_of_the_settings_holds_on_a_connection_that_never_ran_the_draw(session: Session):
    """PRD-C21: the statement that reads the iterative-scan settings after a short draw (captured from a real one, the
    forced index with the scans off), run alone on a new connection that has touched no vector, as a pooler may hand
    it one, reads both settings: `hnsw.iterative_scan` one of its values, not NULL. Catches a reading without the
    constant vector cast, which there finds neither setting known and raises where pgvector 1.0.0 keeps the rows."""
    table = searching(top_k=2, max_exact_rows=2)
    loaded(session, [*MANY_FAR, *NEAR_ROWS], index=True)
    rebuilt_until(
        session,
        'dtb_test_vec_items_v',
        lambda: session.execute(PLAIN_DRAW, {'team': 'crimson', 'q': vector_literal(QUERY), 'k': 2}).scalars().all(),
        lambda missed: len(missed) < 2,
        SCAN_OFF,
    )
    sent: list[str] = []
    event.listen(session.get_bind(), 'before_cursor_execute', lambda *args: sent.append(args[2]))
    params = request(*ITEM_NAMES, column_search={'team': {'value': 'crimson'}})
    error = raised(lambda: table.fetch_sync(params, session, **nearest(QUERY)))
    precondition(isinstance(error, SchemaError), f'no short draw with the scans off: {error!r}')
    reading = [each for each in sent if 'current_setting' in each]
    assert len(reading) == 1, reading
    engine = create_engine(SQL_URLS[0], poolclass=NullPool)
    try:
        with engine.connect() as connection:
            read = connection.exec_driver_sql(reading[0]).first()
    finally:
        engine.dispose()
    assert read is not None
    assert read[0] in ('off', 'strict_order', 'relaxed_order'), read
    assert read[1] in ('off', 'relaxed_order'), read


#: pgvector's operator of each distance, in raw SQL, never the library's
DISTANCE_SQL: dict[Distance, TextClause] = {
    'cosine': text('SELECT id, v <=> CAST(:q AS vector) FROM dtb_test_vec_items'),
    'l2': text('SELECT id, v <-> CAST(:q AS vector) FROM dtb_test_vec_items'),
    'inner_product': text('SELECT id, v <#> CAST(:q AS vector) FROM dtb_test_vec_items'),
}
#: Every vector of three coordinates from -2 to 2 (the zero vector among them), and a NULL
GRID = [[x, y, z] for x in range(-2, 3) for y in range(-2, 3) for z in range(-2, 3)]
FIT_QUERIES = [[1, 1, 1], [2, -1, 0], [0, 0, 1], [-2, 2, 1], [1, 2, 2]]


@ON_PGVECTOR
def test_the_reference_evaluator_computes_each_distance_as_pgvector_does(session: Session):
    """PRD-F49's declared distance, as the reference evaluator computes it (decision 029, "Fit"): for each of the 125
    vectors of three coordinates from -2 to 2 and a NULL, and five queries (and the zero query under l2 and
    inner_product), pgvector's `<=>`, `<->` and `<#>` equal `pgvector_distance` to the last bit, NaN (a zero vector
    under cosine) and NULL where it says None. Equal distances and the key as the tie-breaker give equal orders, so the
    property's vector leg compares the library with an evaluator that orders as the database does, ties included
    (most of these distances tie). Catches an evaluator that computes a distance otherwise (two square roots, a sum in
    double where pgvector rounds, a similarity left unclamped) and a pgvector release that changes its arithmetic,
    either of which turns the property red for the evaluator's sake; on such a red for l2 or inner_product, those leave
    PRD-D25's distances (#569)."""
    loaded(session, [*(item(key, 'grid', vector) for key, vector in enumerate(GRID, 1)), item(126, 'grid', None)])
    vectors: dict[int, list[int] | None] = {**dict(enumerate(GRID, 1)), 126: None}
    wrong = []
    for distance, statement in DISTANCE_SQL.items():
        queries = FIT_QUERIES if distance == 'cosine' else [*FIT_QUERIES, [0, 0, 0]]
        for query in queries:
            for key, measured in session.execute(statement, {'q': vector_literal(query)}).all():
                stored = vectors[key]
                expected = None if stored is None else pgvector_distance(distance, stored, query)
                found = None if measured is None or math.isnan(measured) else float(measured)
                if found != expected:
                    wrong.append((distance, query, stored, measured, expected))
    assert wrong == []


#: A schema whose name needs quoting (a capital letter and a hyphen): pgvector's schema in `EXTENSION_DATABASE`
EXTENSION_SCHEMA = 'Ext-Vec'
#: The database whose pgvector is in `EXTENSION_SCHEMA`, off its search_path: a database holds an extension in one
#: schema, and the leg's own holds it in `public`. `beside_extension` creates it when it is missing; the tests own it
EXTENSION_DATABASE = 'dtb_test_vec_ext'
UNQUALIFIED = text("SELECT CAST('[1,0,0]' AS vector) <=> CAST('[1,0,0]' AS vector)")
#: `PLAIN_DRAW` with pgvector's operator and type named by their schema, as `EXTENSION_DATABASE` needs them
QUALIFIED_DRAW = text(
    'SELECT id FROM dtb_test_vec_items WHERE team = :team '
    'ORDER BY v OPERATOR("Ext-Vec".<=>) CAST(:q AS "Ext-Vec".vector) LIMIT :k'
)


def in_extension_database(url: str) -> str:
    return make_url(url).set(database=EXTENSION_DATABASE).render_as_string(hide_password=False)


@pytest.fixture
async def beside_extension() -> AsyncIterator[tuple[Session, AsyncSession]]:
    """A sync and an async session on `EXTENSION_DATABASE`, on the leg's server: the database created when it is
    missing, from `template0` (a `template1` that holds pgvector would give it the extension in `public`), pgvector
    installed in `EXTENSION_SCHEMA` (asserted, as an earlier run may have left it elsewhere), and `items`' table dropped
    there, in `public` and in `EXTENSION_SCHEMA`. The leg's user creates both, as CI's superuser can. Neither engine connects before the `try`, which
    disposes both however the setup ends."""
    admin = create_engine(SQL_URLS[0], isolation_level='AUTOCOMMIT')
    try:
        with admin.connect() as connection:
            found = connection.execute(
                text('SELECT 1 FROM pg_database WHERE datname = :name'), {'name': EXTENSION_DATABASE}
            ).scalar()
            if found is None:
                connection.execute(text(f'CREATE DATABASE {EXTENSION_DATABASE} TEMPLATE template0'))
    finally:
        admin.dispose()
    engine = create_engine(in_extension_database(SQL_URLS[0]))
    engine_async = async_engine(in_extension_database(SQL_URLS[1]))
    try:
        with engine.begin() as connection:
            connection.execute(text('CREATE SCHEMA IF NOT EXISTS "Ext-Vec"'))
            connection.execute(text('CREATE EXTENSION IF NOT EXISTS vector SCHEMA "Ext-Vec"'))
            schema = connection.execute(
                text(
                    'SELECT nspname FROM pg_extension JOIN pg_namespace ON pg_namespace.oid = extnamespace '
                    "WHERE extname = 'vector'"
                )
            ).scalar()
            items.drop(connection, checkfirst=True)
            Table(items.name, MetaData(), schema=EXTENSION_SCHEMA).drop(connection, checkfirst=True)
        precondition(schema == EXTENSION_SCHEMA, f'pgvector is in the schema {schema} of {EXTENSION_DATABASE}')
        with Session(engine) as session:
            async with AsyncSession(engine_async) as async_session:
                yield session, async_session
    finally:
        engine.dispose()
        await engine_async.dispose()


def loaded_off_the_search_path(session: Session, rows: list[dict[str, Any]], *, index: bool = False) -> None:
    """`loaded` in `EXTENSION_DATABASE`: the table's type, the rows' casts and the index's operator class find pgvector
    through a search_path set for that transaction alone, which `loaded`'s commit ends. After it, unqualified,
    pgvector is out of the session's reach (asserted)."""
    set_locally(session, {'search_path': f'public, "{EXTENSION_SCHEMA}"'})
    loaded(session, rows, index=index)
    precondition(unqualified_fails(session), 'the search_path reaches pgvector: the test would not bite')


def unqualified_fails(session: Session) -> bool:
    """Whether pgvector's type and operator, unqualified, are out of the session's reach (in a savepoint, rolled
    back)."""
    savepoint = session.begin_nested()
    try:
        session.execute(UNQUALIFIED)
    except DBAPIError:
        savepoint.rollback()
        return True
    savepoint.rollback()
    return False


@ON_PGVECTOR
@pytest.mark.parametrize('options', [pytest.param({}, id='vector'), pytest.param(HALVED, id='halfvec')])
async def test_a_declared_extension_schema_qualifies_the_operator_and_the_cast(
    beside_extension: tuple[Session, AsyncSession], options: dict[str, Any]
):
    """PRD-D25: with `extension_schema` declared, the distance operator and the vector type are qualified in every
    statement, quoted by the identifier rules, so a query vector is answered, through `fetch_sync` and `fetch`, in a
    database whose pgvector lives in a schema off the search_path whose name needs quoting (`Ext-Vec`; unqualified,
    the cast fails: asserted); under `vector_type='halfvec'` both casts of the `vector(3)` column and of the query
    vector name `"Ext-Vec".halfvec(3)`. Catches the operator or a cast left unqualified, which only a search_path that
    reaches the extension answers (Supabase installs it in `extensions`), and a schema put in by string formatting,
    which a hyphen or a capital letter breaks."""
    session, async_session = beside_extension
    table = searching(top_k=3, extension_schema=EXTENSION_SCHEMA, **options)
    loaded_off_the_search_path(session, [*FAR_ROWS, *NEAR_ROWS])
    params = request(*ITEM_NAMES, column_search={'team': {'value': 'crimson'}})
    synced = table.fetch_sync(params, session, **nearest(QUERY))
    fetched = await table.fetch(params, async_session, **nearest(QUERY))
    for response in (synced, fetched):
        assert (ids(response), response.recordsFiltered) == (exact(FAR_ROWS, QUERY, 3), 3)


#: Two rows whose l2 distances to `ORIGIN_NEIGHBOUR` differ in `vector` (row 2 nearer) and tie in half precision, where
#: both read [1, 0, 0] (half's step at 1 is 2^-10), so the tie goes to the key
HALF_TIED = [item(1, 'crimson', [1.0004, 0, 0]), item(2, 'crimson', [1.0002, 0, 0])]
ORIGIN_NEIGHBOUR = [1, 0, 0]


@ON_PGVECTOR
@pytest.mark.parametrize(
    ('options', 'order'),
    [pytest.param({}, [2, 1], id='vector'), pytest.param(HALVED, [1, 2], id='halfvec')],
)
async def test_the_exact_draw_ranks_in_the_declared_vector_type(
    beside_extension: tuple[Session, AsyncSession], options: dict[str, Any], order: list[int]
):
    """PRD-D25 (#576): at or below `max_exact_rows`, with `extension_schema` declared, two rows whose l2 distances
    differ in `vector` and tie in half precision come in distance order under `'vector'` and in key order under
    `vector_type='halfvec'`, through `fetch_sync` and `fetch`. Catches the exact draw computed in `vector` under
    `'halfvec'` (the column or the query vector left uncast, or the qualified type kept `vector` beside a declared
    schema), which the index side's tests do not see."""
    session, async_session = beside_extension
    table = searching(top_k=2, distance='l2', extension_schema=EXTENSION_SCHEMA, **options)
    loaded_off_the_search_path(session, HALF_TIED)
    params = request(*ITEM_NAMES)
    for response in (
        table.fetch_sync(params, session, **nearest(ORIGIN_NEIGHBOUR)),
        await table.fetch(params, async_session, **nearest(ORIGIN_NEIGHBOUR)),
    ):
        assert ids(response) == order


@ON_PGVECTOR
async def test_a_short_answer_under_a_declared_extension_schema_raises_naming_the_schema_in_its_fix(
    beside_extension: tuple[Session, AsyncSession],
):
    """PRD-C21, PRD-D25: in the database of the test above, above `max_exact_rows` (40 `crimson` rows over a bound of
    2) with both iterative scans off, the index's short answer (asserted on the same draw in raw SQL) raises
    `SchemaError` from `fetch_sync` and `fetch`: the statement that reads the settings after a short draw casts to the
    qualified type too, and the message's first step, the cast that loads pgvector before the settings are set, names
    the schema as the statements do. Catches that statement left unqualified (the database's 'type vector does not
    exist' in place of the error that says what to set), and a fix whose cast fails as the operator copies it."""
    session, async_session = beside_extension
    table = searching(top_k=2, max_exact_rows=2, extension_schema=EXTENSION_SCHEMA)
    loaded_off_the_search_path(session, [*MANY_FAR, *NEAR_ROWS], index=True)
    params = request(*ITEM_NAMES, column_search={'team': {'value': 'crimson'}})
    rebuilt_until(
        session,
        'dtb_test_vec_items_v',
        lambda: (
            session.execute(QUALIFIED_DRAW, {'team': 'crimson', 'q': vector_literal(QUERY), 'k': 2}).scalars().all()
        ),
        lambda missed: len(missed) < 2,
        SCAN_OFF,
    )
    await set_locally_async(async_session, SCAN_OFF)
    synced = raised(lambda: table.fetch_sync(params, session, **nearest(QUERY)))
    fetched = await raised_async(lambda: table.fetch(params, async_session, **nearest(QUERY)))
    for error in (synced, fetched):
        assert isinstance(error, SchemaError), repr(error)
        assert f"""SELECT CAST('[0]' AS "{EXTENSION_SCHEMA}".vector);""" in str(error), error


@ON_PGVECTOR
async def test_djangotable_answers_a_query_vector_as_sqltable_does(session: Session, django_configured: None):
    """PRD-D25, PRD-F49: DjangoTable over the model of `items` (`VecItem`, whose vector field converts what it reads in
    Python, as pgvector-python's does), on Django's alias `reference` (the leg's database), answers a query vector
    under a filter through `fetch_sync` and `fetch` as SQLTable does: the whole answer, rows, counts and all. Catches
    DjangoTable without the keywords, its vector field refused as a column reading a `from_db_value` field is (which
    every adopter of pgvector-python's field would meet), the draw dropped or run otherwise, and `fetch` not passing
    the vector on to `fetch_sync`. The declaration names a distance column (#602), and each row carries its cosine
    distance: catches `distance_column` lost on DjangoTable's way to SQLTable."""
    from asgiref.sync import sync_to_async
    from django.db import connections

    from datatables_backend.django import DjangoTable
    from tests.djangoapp.models import VecItem

    precondition(DJANGO_ON_POSTGRESQL, "Django's alias `reference` is not the leg's PostgreSQL database")
    declaration = VectorSearch('v', 3, top_k=3, distance_column=DISTANCE)
    table = SQLTable(items, ITEM_COLUMNS, vector_search=declaration)
    loaded(session, [*FAR_ROWS, *NEAR_ROWS])
    params = request(*ITEM_NAMES, column_search={'team': {'value': 'crimson'}})
    expected = table.fetch_sync(params, session, **nearest(QUERY))
    rows = VecItem.objects.using('reference').all()
    try:  # Django keeps a connection per thread: the one sync_to_async's thread opens is closed at the end
        django = await sync_to_async(lambda: DjangoTable(VecItem, ITEM_COLUMNS, vector_search=declaration))()
        synced = await sync_to_async(lambda: django.fetch_sync(params, rows, **nearest(QUERY)))()
        fetched = await django.fetch(params, rows, **nearest(QUERY))
    finally:
        await sync_to_async(connections.close_all)()
    vectors = {row['id']: row['v'] for row in FAR_ROWS}
    reckoned = [pgvector_distance('cosine', vectors[key], QUERY) for key in exact(FAR_ROWS, QUERY, 3)]
    for answered in (synced, fetched):
        assert answered.model_dump_json() == expected.model_dump_json()
        assert [row[DISTANCE] for row in answered.data] == pytest.approx(reckoned, rel=1e-6, abs=1e-6)


@ON_PGVECTOR
def test_djangotables_short_answer_names_the_declared_vector_field(session: Session, django_configured: None):
    """PRD-C21, PRD-D25: DjangoTable over `VecItem`, above `max_exact_rows` (40 `crimson` rows over a bound of 2) with
    both iterative scans off in a transaction of Django's alias `reference`, where the forced index's draw comes back
    short (asserted on the same draw in raw SQL on that transaction), raises `SchemaError` naming the vector column as
    the app declared it, `v`. Catches the name DjangoTable selects the vector under in its own SQL named in its place,
    which the operator finds nowhere in the model."""
    from django.db import connections
    from django.db import transaction

    from datatables_backend.django import DjangoTable
    from tests.djangoapp.models import VecItem

    precondition(DJANGO_ON_POSTGRESQL, "Django's alias `reference` is not the leg's PostgreSQL database")
    table = DjangoTable(VecItem, ITEM_COLUMNS, vector_search=VectorSearch('v', 3, top_k=2, max_exact_rows=2))
    loaded(session, [*MANY_FAR, *NEAR_ROWS], index=True)
    rebuilt_until(
        session,
        'dtb_test_vec_items_v',
        lambda: session.execute(PLAIN_DRAW, {'team': 'crimson', 'q': vector_literal(QUERY), 'k': 2}).scalars().all(),
        lambda missed: len(missed) < 2,
        SCAN_OFF,
    )
    params = request(*ITEM_NAMES, column_search={'team': {'value': 'crimson'}})
    with transaction.atomic(using='reference'), connections['reference'].cursor() as cursor:
        for name, value in SCAN_OFF.items():
            cursor.execute('SELECT set_config(%s, %s, true)', [name, value])
        error = raised(lambda: table.fetch_sync(params, VecItem.objects.using('reference').all(), **nearest(QUERY)))
    assert isinstance(error, SchemaError), repr(error)
    assert 'vector column v ' in str(error), error
    assert 'dtb_vector' not in str(error), error


def filled(session: Session, column: str, index: str, rows: list[dict[str, Any]]) -> None:
    """`declared` created with its vector column `embedding` of the type ``column`` under the index ``index``, a
    CREATE INDEX's tail (`created`), and loaded with ``rows`` (`item`'s, each `v` as `embedding`, bound as a `vector(3)`
    that pgvector casts to the column's type on insert), committed."""
    created(session, column, index)
    session.execute(
        declared.insert(),
        [{'id': row['id'], 'label': row['label'], 'team': row['team'], 'embedding': row['v']} for row in rows],
    )
    session.commit()


@ON_PGVECTOR
@pytest.mark.parametrize('side', ['the draw an index serves', 'the exact draw of a filter'])
def test_rows_nearer_than_1e_16_come_in_the_order_of_their_distances(
    session: Session, monkeypatch: pytest.MonkeyPatch, side: str
):
    """PRD-O10, PRD-C21: rows whose l2 distances are 2e-17 to 9e-17, the higher key the nearer, come nearest first
    above the bound, unfiltered and filtered. Catches an order by a distance to which a number was added, which rounds
    all of them to one and leaves the keys to decide."""
    lowered(monkeypatch, bound=5, probe_rows=20)
    loaded(session, [item(key, 'crimson', [(10 - key) * 1e-17, 0, 0]) for key in range(1, 9)])
    filtered = side == 'the exact draw of a filter'
    options: dict[str, Any] = {} if filtered else {'max_exact_rows': 3}
    table = SQLTable(
        items,
        ITEM_COLUMNS,
        base_filter=items.c.team == 'crimson' if filtered else None,
        vector_search=VectorSearch('v', 3, distance='l2', top_k=3, **options),
    )
    assert ids(table.fetch_sync(request(*ITEM_NAMES), session, **nearest(ORIGIN_QUERY))) == [8, 7, 6]


@ON_PGVECTOR
def test_a_halfvec_column_under_vector_fails_for_an_element_halfvec_cannot_hold_as_the_check_warns(session: Session):
    """PRD-D25: a `halfvec(3)` column under `vector_type='vector'` answers in halfvec, pgvector casting the query
    vector, so an element above 65504 fails with the database's own error, as the check's WARNING says. Catches the
    column cast to vector instead, which no index on it serves."""
    filled(session, 'halfvec(3)', 'USING hnsw (embedding halfvec_cosine_ops)', NEAR_ROWS)
    table = checking(top_k=3)
    assert ids(table.fetch_sync(request(*ITEM_NAMES), session, **nearest(QUERY))) == exact(NEAR_ROWS, QUERY, 3)
    error = raised(lambda: table.fetch_sync(request(*ITEM_NAMES), session, **nearest([70_000.0, 1.0, 1.0])))
    assert isinstance(error, DBAPIError), repr(error)


@ON_PGVECTOR
def test_a_repeated_request_with_a_query_vector_compiles_no_statement_again(session: Session):
    """PRD-C17, #609: a request sent twice, its vector and distance column included, runs the same compiled statements
    of the library's cache, though each text differs. Catches a type of the library's own that SQLAlchemy cannot cache,
    which compiles every statement of every request."""
    loaded(session, NEAR_ROWS)
    compiled: list[Any] = []
    event.listen(session.get_bind(), 'before_cursor_execute', lambda *args: compiled.append(args[4].compiled))
    table = searching(top_k=3, distance_column=DISTANCE)
    for _ in range(2):
        table.fetch_sync(request(*ITEM_NAMES), session, **nearest(QUERY))
    first, second = compiled[: len(compiled) // 2], compiled[len(compiled) // 2 :]
    assert first
    assert [again is once for once, again in zip(first, second, strict=True)] == [True] * len(first)


#: The two shapes `vector_type='halfvec'` serves (PRD-D25): the vector column's type and its index's tail
HALFVEC_SHAPES = [
    pytest.param('halfvec(3)', 'USING hnsw (embedding halfvec_cosine_ops)', id='a halfvec column'),
    pytest.param('vector(3)', HALFVEC_EXPRESSION, id='a vector column under a halfvec expression index'),
]


@ON_PGVECTOR
@pytest.mark.parametrize(('column', 'index'), HALFVEC_SHAPES)
async def test_under_halfvec_both_draws_answer_the_nearest_rows_and_above_the_bound_the_index_serves(
    session: Session, async_session: AsyncSession, column: str, index: str
):
    """PRD-D25, PRD-C21 (#576): under `vector_type='halfvec'`, over a `halfvec(3)` column under its own HNSW index and
    over a `vector(3)` column under a `halfvec(3)` expression index: at or below `max_exact_rows` the 3 nearest of 40
    `crimson` rows are the reference evaluator's, through `fetch_sync` and `fetch`; above it (40 over a bound of 37),
    with the HNSW scan cut after one tuple, under which the raw draw in halfvec comes back short on the same build
    (asserted), the library's answer is short too, so the index served its draw. Catches, over the vector column, the
    distance computed in `vector` (no halfvec index serves that draw, which sorts every row and answers all 37), a
    cast without the dimensions (`halfvec`, under which the plan is a sequential scan and a sort: decision 029), and
    the query vector alone cast to halfvec (pgvector then casts it back to vector without a word); over the halfvec
    column, which pgvector's own casts serve under its index even in `vector`, a cast that keeps its index from it."""
    filled(session, column, index, [*MANY_FAR, *NEAR_ROWS])
    params = request(*ITEM_NAMES, column_search={'team': {'value': 'crimson'}}, length=37)
    exact_side = checking(top_k=3, **HALVED)
    answered = [
        exact_side.fetch_sync(params, session, **nearest(QUERY)),
        await exact_side.fetch(params, async_session, **nearest(QUERY)),
    ]
    for response in answered:
        assert (ids(response), response.recordsFiltered) == (exact(MANY_FAR, QUERY, 3), 3)
    await async_session.rollback()  # its lock on the index would hold up the REINDEX below
    index_side = checking(top_k=37, max_exact_rows=37, **HALVED)
    rebuilt_until(
        session,
        'dtb_test_vec_items_embedding',
        lambda: session.execute(HALFVEC_DRAW, {'team': 'crimson', 'q': vector_literal(QUERY), 'k': 37}).scalars().all(),
        lambda cut: len(cut) < 37,
    )
    synced = index_side.fetch_sync(params, session, **nearest(QUERY))
    await set_locally_async(async_session, SCAN_CUT)
    fetched = await index_side.fetch(params, async_session, **nearest(QUERY))
    for response in (synced, fetched):
        assert response.recordsFiltered < 37, (response.recordsFiltered, ids(response))


@ON_PGVECTOR
@pytest.mark.parametrize(('column', 'index'), HALFVEC_SHAPES)
async def test_djangotable_answers_and_checks_each_halfvec_shape_under_vector_type_halfvec(
    session: Session, caplog: pytest.LogCaptureFixture, django_configured: None, column: str, index: str
):
    """PRD-D25 (#576): DjangoTable over `VecColumnItem`, whose field `meaning` reads the column `embedding`, a
    `halfvec(3)` under its own HNSW index or a `vector(3)` under a `halfvec(3)` expression index, declaring
    `vector_search` on `meaning` under `vector_type='halfvec'`, on Django's alias `reference`: above `max_exact_rows`
    (40 `crimson` rows over a bound of 37), with the HNSW scan cut after one tuple on Django's connection, `fetch_sync`
    and `fetch` answer as SQLTable does on the same build under the same settings, which comes back short (asserted),
    so the index served their draw; and `check_vector_search_sync` and `check_vector_search` return True and log
    nothing. Catches DjangoTable rebuilding the declaration without `vector_type` for its own select (over the vector
    column no index serves the draw in vector, which sorts every row and answers all 37; over the halfvec column
    pgvector answers that draw under the column's index, so only the check tells) or for the check (its `SchemaError`
    for a halfvec column under `'vector'`, and its WARNING of an index under another class)."""
    from asgiref.sync import sync_to_async
    from django.db import connections

    from datatables_backend.django import DjangoTable
    from tests.djangoapp.models import VecColumnItem

    precondition(DJANGO_ON_POSTGRESQL, "Django's alias `reference` is not the leg's PostgreSQL database")
    filled(session, column, index, [*MANY_FAR, *NEAR_ROWS])
    params = request(*ITEM_NAMES, column_search={'team': {'value': 'crimson'}}, length=37)
    rebuilt_until(
        session,
        'dtb_test_vec_items_embedding',
        lambda: session.execute(HALFVEC_DRAW, {'team': 'crimson', 'q': vector_literal(QUERY), 'k': 37}).scalars().all(),
        lambda cut: len(cut) < 37,
    )
    expected = checking(top_k=37, max_exact_rows=37, **HALVED).fetch_sync(params, session, **nearest(QUERY))
    assert expected.recordsFiltered < 37, ids(expected)
    session.rollback()
    declaration = VectorSearch('meaning', 3, top_k=37, max_exact_rows=37, **HALVED)

    def built() -> tuple[Any, Any]:
        table = DjangoTable(VecColumnItem, ITEM_COLUMNS, vector_search=declaration)
        return table, VecColumnItem.objects.using('reference').all()

    try:  # Django keeps a connection per thread: the one sync_to_async's thread opens is closed at the end
        table, rows = await sync_to_async(built)()
        await sync_to_async(django_scans_set)(SCAN_CUT)
        synced = await sync_to_async(lambda: table.fetch_sync(params, rows, **nearest(QUERY)))()
        fetched = await table.fetch(params, rows, **nearest(QUERY))
    finally:
        await sync_to_async(connections.close_all)()
    for answered in (synced, fetched):
        assert answered.model_dump_json() == expected.model_dump_json()
    caplog.set_level(logging.DEBUG, logger='datatables_backend')
    for outcome in await django_checked(built, caplog, HNSW_ON):
        assert (outcome.returned, outcome.error, outcome.warnings) == (True, None, ()), outcome


#: Seven rows at distances 1 to 7 from the zero query under l2, in three teams, active, not or unknown (PRD-F47's empty
#: entry): one red row of no known `active` among the 3 nearest red ones, one beyond them
PANE_ROWS = [
    item(1, 'red', [1, 0, 0], active=True),
    item(2, 'blue', [2, 0, 0], active=True),
    item(3, 'red', [3, 0, 0], active=None),
    item(4, 'blue', [4, 0, 0], active=False),
    item(5, 'red', [5, 0, 0], active=True),
    item(6, 'green', [6, 0, 0], active=True),
    item(7, 'red', [7, 0, 0], active=None),
]


@ON_PGVECTOR
def test_searchpanes_counts_are_read_within_the_nearest_rows_and_totals_are_not(session: Session):
    """PRD-R8, PRD-F49: in the cascade mode, with team `red` selected last and `top_k` 3, the rows are the 3 nearest
    red ones (1, 3, 5); `active`'s counts are read within them, its empty entry too (row 3 of the two red rows of no
    known `active`), and team's, the pane `searchPanesLast` names, within its own 3 nearest rows taken without its
    selection (1, 2, 3: red 2, blue 1, green 0), while each `total` stays every row's. Without `cascade` and
    `viewTotal` (SearchPanes' default mode) each `count` equals its `total`, the vector beside it or not. Catches
    counts read without the vector, the empty entry counted over the rows the filters leave (2) or within no row (0),
    the last pane counted within the request's nearest rows (blue 0) or over every row its filters leave (red 4),
    totals cut by the vector, and counts cut by it in the default mode, where PRD-R8 reads none."""
    panes = SQLTable(
        items,
        [Column('id'), Column('team', options=True), Column('active', options=True)],
        vector_search=VectorSearch('v', 3, distance='l2', top_k=3),
    )
    loaded(session, PANE_ROWS)
    params = request('id', 'team', 'active', searchPanes={'team': ['red']}, searchPanesLast='team', **CASCADE)
    response = panes.fetch_sync(params, session, **nearest([0, 0, 0]))
    assert ids(response) == [1, 3, 5]
    lists = {
        name: {entry['value']: (entry['total'], entry['count']) for entry in entries}
        for name, entries in listed(response).items()
    }
    assert lists == {
        'team': {'blue': (2, 1), 'green': (1, 0), 'red': (4, 2)},
        'active': {'false': (1, 0), 'true': (4, 2), None: (2, 1)},
    }
    default = request('id', 'team', 'active', searchPanes={'team': ['red']}, searchPanesLast='team', **PANE_OPTIONS)
    plain = panes.fetch_sync(default, session, **nearest([0, 0, 0]))
    assert ids(plain) == [1, 3, 5]
    assert [
        (name, entry['value'])
        for name, entries in listed(plain).items()
        for entry in entries
        if entry['count'] != entry['total']
    ] == []


@ON_PGVECTOR
def test_searchpanes_counts_under_child_vectors_count_rows_not_their_child_rows(session: Session):
    """PRD-R8, PRD-D26: `PANE_ROWS`' rows as parents with two child vectors each (at `key` and `key + 0.5` from the
    zero query under l2), team `red` selected last in the cascade mode, `top_k` 3: the rows are the 3 nearest red
    parents (1, 3, 5), and team's counts, within the pane's own draw without its selection (1, 2, 3), are red 2, blue 1,
    green 0, each `total` every parent's. Catches counts or totals read over the rows joined to their child rows (each
    doubled), and the pane's draw ranked by child rows instead of rows."""
    children_loaded(
        session,
        [parent(row['id'], row['team']) for row in PANE_ROWS],
        [
            chunk(10 * row['id'] + offset, row['id'], [row['v'][0] + offset / 2, 0, 0])
            for row in PANE_ROWS
            for offset in (0, 1)
        ],
    )
    panes = SQLTable(
        parents,
        [Column('id'), Column('team', options=True)],
        vector_search=VectorSearch('embedding', 3, distance='l2', top_k=3),
        child_vectors=child_vectors(),
    )
    params = request('id', 'team', searchPanes={'team': ['red']}, searchPanesLast='team', **CASCADE)
    response = panes.fetch_sync(params, session, **nearest([0, 0, 0]))
    assert (ids(response), response.recordsFiltered) == ([1, 3, 5], 3)
    teams = {entry['value']: (entry['total'], entry['count']) for entry in listed(response)['team']}
    assert teams == {'blue': (2, 1), 'green': (1, 0), 'red': (4, 2)}


#: The draw an index serves without a filter, in raw SQL: what the forced settings make of the team pane's own draw
UNFILTERED_DRAW = text('SELECT id FROM dtb_test_vec_items ORDER BY v <=> CAST(:q AS vector) LIMIT :k')
#: `FAR_ROWS` and `NEAR_ROWS` with no two vectors equal: HNSW keeps equal vectors in one element, so a candidate list
#: of one row served 1 to 3 of the near rows, varying with the build; with distinct vectors it serves one row on every
#: build (MEASURED on pgvector 1.0.0 and 0.8.7, 20 builds each, without a filter)
DISTINCT_FAR = [item(key, 'crimson', [-1, key, 2]) for key in range(1, 7)]
DISTINCT_NEAR = [item(key, 'blue', [4, key % 7, key]) for key in range(7, 61)]


def team_panes() -> SQLTable:
    """`items` listing `team`, with `top_k` 3 and a bound of 6: over `DISTINCT_FAR` and `DISTINCT_NEAR`, `crimson`'s 6
    rows take the exact draw, and all 60 rows the one an index serves."""
    return SQLTable(
        items,
        [Column('id'), Column('team', options=True)],
        vector_search=VectorSearch('v', 3, top_k=3, max_exact_rows=6),
    )


def crimson_last(modes: dict[str, Any]) -> DTParams:
    """A request with team `crimson` selected, the pane `searchPanesLast` names, in the SearchPanes mode ``modes``."""
    return request('id', 'team', searchPanes={'team': ['crimson']}, searchPanesLast='team', **modes)


def short_pane_draw(session: Session, table: SQLTable, settings: dict[str, str]) -> list[int]:
    """The keys the index serves for the team pane's own draw (no filter) under ``settings``, forced on the session's
    transaction over `DISTINCT_FAR` and `DISTINCT_NEAR` with the index: asserted fewer than 3; and the request's own
    draw, `crimson`'s exact one, asserted to answer its 3 nearest rows in the default mode, where no count is read."""
    loaded(session, [*DISTINCT_FAR, *DISTINCT_NEAR], index=True)
    found = rebuilt_until(
        session,
        'dtb_test_vec_items_v',
        lambda: list(session.execute(UNFILTERED_DRAW, {'q': vector_literal(QUERY), 'k': 3}).scalars()),
        lambda keys: len(keys) < 3,
        settings,
    )
    own = table.fetch_sync(crimson_last(PANE_OPTIONS), session, **nearest(QUERY))
    answered = None if own.error else [row['id'] for row in own.data]
    precondition(
        answered == exact(DISTINCT_FAR, QUERY, 3), f"the request's own draw is not crimson's exact one: {own.error}"
    )
    return found


@ON_PGVECTOR
async def test_the_last_panes_own_draw_takes_the_index_above_the_bound_and_raises_short_with_both_scans_off(
    session: Session, async_session: AsyncSession
):
    """PRD-R8, PRD-C21: the pane `searchPanesLast` names draws its own nearest rows by the rule of the request's draw.
    With team `crimson` selected last in the cascade mode, `top_k` 3 over a bound of 6, the request's draw is the
    exact one (6 `crimson` rows with a vector), which answers (asserted); the team pane's own draw, without its
    selection, has 60 rows, so the index serves it, and with both iterative scans off and a candidate list of one row
    it comes back short (asserted on the same draw in raw SQL): `fetch_sync` and `fetch` raise `SchemaError`, as a
    short draw of the request does. Catches the last pane counted within the request's draw, its own draw taken on
    the request's side (exact, which finds 3 rows), an index draw of the pane without the check of a short draw (a
    page whose counts hide the setting that cut them), and the pane's draw taken in SearchPanes' default mode, where
    no count is read (the default-mode request of `short_pane_draw` then raises)."""
    table = team_panes()
    short_pane_draw(session, table, SCAN_OFF)
    await set_locally_async(async_session, SCAN_OFF)
    params = crimson_last(CASCADE)
    synced = raised(lambda: table.fetch_sync(params, session, **nearest(QUERY)))
    fetched = await raised_async(lambda: table.fetch(params, async_session, **nearest(QUERY)))
    assert isinstance(synced, SchemaError), synced
    assert isinstance(fetched, SchemaError), fetched


@ON_PGVECTOR
async def test_the_last_panes_short_draw_with_a_scan_on_is_kept_counted_as_found_and_logged(
    session: Session, async_session: AsyncSession, caplog: pytest.LogCaptureFixture
):
    """PRD-R8, PRD-C21: the setup of the test above with `ivfflat.iterative_scan` on (`hnsw.iterative_scan` off: the
    library cannot tell which index answered): the team pane's short draw is kept through `fetch_sync` and `fetch`.
    No error, the page the request's 3 exact `crimson` rows, team's totals every row's (crimson 6, blue 54), its
    counts within the rows the short draw finds (as many as the raw draw finds, fewer than 3), and one WARNING
    `datatables_nearest_rows_short` each, the request's own draw being exact. Catches a short pane draw raised
    whatever the settings, rerun exactly or replaced by the request's draw (counts of 3), counts read over every row
    the filters leave without the selection (60), and a short pane draw kept without a word."""
    table = team_panes()
    settings = {**SCAN_OFF, 'ivfflat.iterative_scan': 'relaxed_order'}
    found = short_pane_draw(session, table, settings)
    await set_locally_async(async_session, settings)
    params = crimson_last(CASCADE)
    caplog.set_level(logging.DEBUG, logger='datatables_backend')
    responses = [
        table.fetch_sync(params, session, **nearest(QUERY)),
        await table.fetch(params, async_session, **nearest(QUERY)),
    ]
    for response in responses:
        assert ids(response) == exact(DISTINCT_FAR, QUERY, 3)
        team = listed(response)['team']
        assert {entry['value']: entry['total'] for entry in team} == {'blue': 54, 'crimson': 6}
        assert sum(entry['count'] for entry in team) == len(found), team
    assert len(short_answers(caplog)) == 2


#: `DISTINCT_FAR` and `DISTINCT_NEAR` with 6 rows active, 4 `crimson` and 2 `blue`: under `active` true, at the bound
#: of 6, a draw is exact
ACTIVE_FEW = [
    {**row, 'active': row['id'] in (1, 2, 3, 4, 7, 8)} for row in [*DISTINCT_FAR, *DISTINCT_NEAR]
]  # fmt: skip
#: The draw an index serves under `active` true, in raw SQL
ACTIVE_DRAW = text('SELECT id FROM dtb_test_vec_items WHERE active ORDER BY v <=> CAST(:q AS vector) LIMIT :k')


@ON_PGVECTOR
async def test_the_last_panes_own_draw_keeps_the_other_filters_and_their_side(
    session: Session, async_session: AsyncSession
):
    """PRD-R8, PRD-C21: the last pane's own draw leaves out only that pane's selection. With team `crimson` selected
    last and `active` true beside it in the cascade mode, `top_k` 3 over a bound of 6, the team pane's own draw runs
    over the 6 active rows (4 `crimson`, 2 `blue`), so it is exact and answers through `fetch_sync` and `fetch`: team's
    counts within its 3 nearest active rows (blue 2, crimson 1), totals every row's. The index is forced with both
    iterative scans off, under which a draw the index serves comes back short both over every row and under `active`
    alone (asserted in raw SQL), and so raises. Catches the pane's own draw taken without the other filters (over 60
    rows, the index's side) and one taken on the index's side whatever the count of its rows."""
    table = SQLTable(
        items,
        [Column('id'), Column('team', options=True), Column('active', options=True)],
        vector_search=VectorSearch('v', 3, top_k=3, max_exact_rows=6),
    )
    loaded(session, ACTIVE_FEW, index=True)
    drawn = {'q': vector_literal(QUERY), 'k': 3}
    rebuilt_until(
        session,
        'dtb_test_vec_items_v',
        lambda: [session.execute(draw, drawn).scalars().all() for draw in (UNFILTERED_DRAW, ACTIVE_DRAW)],
        lambda cut: all(len(keys) < 3 for keys in cut),
        SCAN_OFF,
    )
    await set_locally_async(async_session, SCAN_OFF)
    params = request(
        'id', 'team', 'active', searchPanes={'team': ['crimson'], 'active': ['true']}, searchPanesLast='team', **CASCADE
    )
    responses = [
        table.fetch_sync(params, session, **nearest(QUERY)),
        await table.fetch(params, async_session, **nearest(QUERY)),
    ]
    crimson_active = [row for row in ACTIVE_FEW if row['team'] == 'crimson' and row['active']]
    for response in responses:
        assert ids(response) == exact(crimson_active, QUERY, 3)
        team = {entry['value']: (entry['total'], entry['count']) for entry in listed(response)['team']}
        assert team == {'blue': (54, 2), 'crimson': (6, 1)}


# -- the declaration check, `check_vector_search` and `check_vector_search_sync` (PRD-D25) ----------------------------

#: The iterative scans each case sets on its own transaction, whatever the server's defaults (pgvector 0.8.x leaves
#: both off, 1.0.0 sets `hnsw.iterative_scan` to `strict_order`, which the check warns of: #607); `relaxed_order` is
#: the setting the library recommends
BOTH_ON = {'hnsw.iterative_scan': 'relaxed_order', 'ivfflat.iterative_scan': 'relaxed_order'}
HNSW_ON = {'hnsw.iterative_scan': 'relaxed_order', 'ivfflat.iterative_scan': 'off'}
IVFFLAT_ON = {'hnsw.iterative_scan': 'off', 'ivfflat.iterative_scan': 'relaxed_order'}
BOTH_OFF = {'hnsw.iterative_scan': 'off', 'ivfflat.iterative_scan': 'off'}
#: An HNSW index under cosine, the declaration's default distance, as a CREATE INDEX's tail
COSINE_HNSW = 'USING hnsw (embedding vector_cosine_ops)'
#: Every setting of the session as the server gives it
SETTINGS = text('SELECT name, setting FROM pg_settings')
#: A statement that loads pgvector's library in the session, which adds its settings to `SETTINGS`
VECTOR_USED = text("SELECT CAST('[0]' AS vector)")
#: A view of `declared`, temporary: it lives in the session's transaction only, so two sessions never share it
TEMPORARY_VIEW = 'CREATE TEMPORARY VIEW dtb_test_vec_view AS SELECT * FROM dtb_test_vec_items'


def temporary_items(key: str) -> tuple[str, str]:
    """A temporary table that hides `dtb_test_vec_items` from its own transaction, its `id` of the type and constraints
    ``key``, with an HNSW index under cosine."""
    return (
        f'CREATE TEMPORARY TABLE dtb_test_vec_items (id {key}, label varchar(20), team varchar(10), '
        'embedding vector(3)) ON COMMIT DROP',
        f'CREATE INDEX ON pg_temp.dtb_test_vec_items {COSINE_HNSW}',
    )


KEY_NOT_UNIQUE = temporary_items('integer')
INHERITED = (
    *temporary_items('integer PRIMARY KEY'),
    'CREATE TEMPORARY TABLE dtb_test_vec_heir () INHERITS (pg_temp.dtb_test_vec_items) ON COMMIT DROP',
)

#: `INHERITED` for the child table of child vectors, `chunks`
INHERITED_CHUNKS = (
    'CREATE TEMPORARY TABLE dtb_test_vec_chunks (id integer PRIMARY KEY, parent_id integer, embedding vector(3)) '
    'ON COMMIT DROP',
    f'CREATE INDEX ON pg_temp.dtb_test_vec_chunks {COSINE_HNSW}',
    'CREATE TEMPORARY TABLE dtb_test_vec_heir () INHERITS (pg_temp.dtb_test_vec_chunks) ON COMMIT DROP',
)
#: A table made after the index of a case: its first column is an integer, and its primary key's index a btree
LATER_TABLE = 'CREATE TEMPORARY TABLE dtb_test_vec_later (id integer PRIMARY KEY) ON COMMIT DROP'


def temporary_partitions(by: str, constraint: str = '') -> tuple[str, ...]:
    """`temporary_items` as a table partitioned by the column ``by``, with one partition for every row, ``constraint``
    after its columns and the index on the table itself."""
    table, index = temporary_items('integer NOT NULL')
    return (
        table.replace(') ON COMMIT', f'{constraint}) PARTITION BY LIST ({by}) ON COMMIT'),
        'CREATE TEMPORARY TABLE dtb_test_vec_part PARTITION OF pg_temp.dtb_test_vec_items DEFAULT ON COMMIT DROP',
        index,
    )


#: Partitioned by another column than the key, whose primary key PostgreSQL takes only with that column in it
PARTITIONED_BY_TEAM = temporary_partitions('team', ', PRIMARY KEY (id, team)')
#: A unique index of the key alone
UNIQUE_ID = text('CREATE UNIQUE INDEX ON pg_temp.dtb_test_vec_items (id)')


def held(settings: Iterable[Any]) -> dict[str, str]:
    """`SETTINGS`' rows as a mapping of each setting's name to its value."""
    return dict(settings)


def created(
    session: Session, vector_type: str | None = 'vector(3)', index: str | None = None, *, partitioned: bool = False
) -> None:
    """`declared` created as the database holds it, committed: its vector column `embedding` of ``vector_type`` (None:
    no such column), and ``index``, a CREATE INDEX's tail, where given; ``partitioned``, a partitioned table with one
    partition, `dtb_test_vec_items_part`, which a drop of the table drops too."""
    pgvector_installed(session)
    vector = '' if vector_type is None else f', embedding {vector_type}'
    partitions = ' PARTITION BY RANGE (id)' if partitioned else ''
    session.execute(
        text(
            'CREATE TABLE dtb_test_vec_items (id integer PRIMARY KEY, label varchar(20), team varchar(10)'
            f'{vector}){partitions}'
        )
    )
    if partitioned:
        session.execute(
            text(
                'CREATE TABLE dtb_test_vec_items_part PARTITION OF dtb_test_vec_items '
                'FOR VALUES FROM (MINVALUE) TO (MAXVALUE)'
            )
        )
    if index is not None:
        session.execute(text(f'CREATE INDEX dtb_test_vec_items_embedding ON dtb_test_vec_items {index}'))
    session.commit()


def created_off_the_search_path(session: Session, vector_type: str, index: str | None = None) -> None:
    """`created` in `EXTENSION_DATABASE`, through a search_path that reaches pgvector for that transaction alone; after
    it, unqualified, pgvector is out of the session's reach (asserted)."""
    set_locally(session, {'search_path': f'public, "{EXTENSION_SCHEMA}"'})
    created(session, vector_type, index)
    precondition(unqualified_fails(session), 'the search_path reaches pgvector: the test would not bite')


@dataclass(frozen=True)
class Checked:
    """One call of the declaration check: what it returned, what it raised, and each WARNING of the library's logger
    it logged, as text (the message and its `extra`)."""

    returned: object
    error: Exception | None
    warnings: tuple[str, ...]


def warnings_logged(caplog: pytest.LogCaptureFixture) -> tuple[str, ...]:
    told = [
        record for record in caplog.records if (record.name, record.levelno) == ('datatables_backend', logging.WARNING)
    ]
    return tuple(
        record.getMessage() + repr({key: value for key, value in vars(record).items() if key not in RECORD_ATTRIBUTES})
        for record in told
    )


def checked_sync(table: SQLTable, session: Session, caplog: pytest.LogCaptureFixture) -> Checked:
    """`check_vector_search_sync` on ``session``'s transaction, with the WARNINGs it logged alone."""
    caplog.clear()
    try:
        returned = table.check_vector_search_sync(session)
    except Exception as error:  # the outcome, asserted by the caller
        return Checked(None, error, warnings_logged(caplog))
    return Checked(returned, None, warnings_logged(caplog))


async def checked_async(table: SQLTable, async_session: AsyncSession, caplog: pytest.LogCaptureFixture) -> Checked:
    """`checked_sync` for `check_vector_search`."""
    caplog.clear()
    try:
        returned = await table.check_vector_search(async_session)
    except Exception as error:  # the outcome, asserted by the caller
        return Checked(None, error, warnings_logged(caplog))
    return Checked(returned, None, warnings_logged(caplog))


#: The declarations that fit (PRD-D25): the vector column's type, its index's tail and the declaration's options
FITTING = [
    pytest.param(('vector(3)', COSINE_HNSW, {}), False, id='cosine'),
    pytest.param(('vector(3)', 'USING hnsw (embedding vector_l2_ops)', {'distance': 'l2'}), False, id='l2'),
    pytest.param(
        ('vector(3)', 'USING hnsw (embedding vector_ip_ops)', {'distance': 'inner_product'}), False, id='inner_product'
    ),
    pytest.param(('vector(3)', COSINE_HNSW, {}), True, id='a partitioned table'),
    pytest.param(
        ('halfvec(3)', 'USING hnsw (embedding halfvec_cosine_ops)', HALVED), False, id='a halfvec column, cosine'
    ),
    pytest.param(('vector(3)', HALFVEC_EXPRESSION, HALVED), False, id='a vector column under a halfvec expression'),
]


@ON_PGVECTOR
@pytest.mark.parametrize(('declaration', 'partitioned'), FITTING)
async def test_a_fitting_declaration_returns_true_logs_nothing_and_changes_no_setting(
    session: Session,
    async_session: AsyncSession,
    caplog: pytest.LogCaptureFixture,
    declaration: tuple[str, str, dict[str, Any]],
    partitioned: bool,
):
    """PRD-D25: a `vector(3)` column with an HNSW index under the operator class of the declared distance, and
    `hnsw.iterative_scan` on (`ivfflat.iterative_scan` off: no IVFFlat index needs it), is no finding, on a table and
    on a partitioned one (whose index is partitioned too); under `vector_type='halfvec'`, so is a `halfvec(3)` column
    under each distance's `halfvec_..._ops`, and a `vector(3)` column under a `halfvec(3)` expression index (its first
    column an expression over the vector column): `check_vector_search_sync` and `check_vector_search` return True and
    log no WARNING, in a read-only transaction, and leave every setting of the session as it was. Catches a distance
    matched with another's operator class (or under halfvec with vector's), a WARNING for the scan of an index type the
    table does not have, a partitioned table taken for a view or another relation whose index is not checked, a
    halfvec column refused or an expression index missed (an index looked up by its column number alone, which is 0
    for an expression), and a check that writes (creates the extension or a table) or sets a setting (a search_path to
    find pgvector, a scan to probe the index): it reads only the catalogue and the settings."""
    column, index, options = declaration
    created(session, column, index, partitioned=partitioned)
    table = checking(**options)
    caplog.set_level(logging.DEBUG, logger='datatables_backend')
    set_locally(session, {**HNSW_ON, 'transaction_read_only': 'on'})
    session.execute(VECTOR_USED)
    before = held(session.execute(SETTINGS).all())
    precondition(before['transaction_read_only'] == 'on', 'the transaction is not read-only: a write would pass')
    synced = checked_sync(table, session, caplog)
    assert (synced.returned, synced.error, synced.warnings) == (True, None, ()), synced
    assert held(session.execute(SETTINGS).all()) == before
    await set_locally_async(async_session, {**HNSW_ON, 'transaction_read_only': 'on'})
    await async_session.execute(VECTOR_USED)
    before = held((await async_session.execute(SETTINGS)).all())
    fetched = await checked_async(table, async_session, caplog)
    assert (fetched.returned, fetched.error, fetched.warnings) == (True, None, ()), fetched
    assert held((await async_session.execute(SETTINGS)).all()) == before


@dataclass(frozen=True)
class Refusal:
    """A declaration by which a request would raise (PRD-D25): the vector column's type (None: no such column), the
    iterative scans, the declaration's options, what the `SchemaError` names (`{login}`: the role the app logged in
    as; `{schema}`: pgvector's schema), and an index, a CREATE INDEX's tail: one of the declared distance, beside which
    the check logs no WARNING."""

    named: tuple[str, ...]
    vector_type: str | None = 'vector(3)'
    settings: dict[str, str] = field(default_factory=lambda: dict(BOTH_ON))
    options: dict[str, Any] = field(default_factory=dict)
    index: str | None = None
    #: What the message must not name: a fix that does not fit
    unnamed: tuple[str, ...] = ()


REFUSALS = [
    pytest.param(Refusal(('has no column embedding',), vector_type=None), id='a vector column the table lacks'),
    pytest.param(
        Refusal(('vector(5)',), vector_type='vector(5)', unnamed=("vector_type='halfvec'",)),
        id='a vector of other dimensions',
    ),
    pytest.param(
        Refusal(('bytea',), vector_type='bytea', unnamed=("vector_type='halfvec'",)), id='a column of no vectors'
    ),
    pytest.param(
        Refusal(('halfvec(5)', "vector_type='halfvec'"), vector_type='halfvec(5)', options=WHOLE),
        id="a halfvec of other length under vector, naming vector_type='halfvec'",
    ),
    pytest.param(
        Refusal(('halfvec(5)',), vector_type='halfvec(5)', options=HALVED, unnamed=("vector_type='halfvec'",)),
        id='under halfvec, a halfvec of other length',
    ),
    pytest.param(
        Refusal(('sparsevec(3)', 'takes halfvec(3) or vector(3):'), vector_type='sparsevec(3)', options=HALVED),
        id='under halfvec, another type, naming those it takes',
    ),
    pytest.param(
        Refusal(('extension_schema', EXTENSION_SCHEMA, '{schema}'), options={'extension_schema': EXTENSION_SCHEMA}),
        id='pgvector in another schema than extension_schema',
    ),
    pytest.param(
        Refusal(('zz_elsewhere', '{schema}'), options={'extension_schema': 'zz_elsewhere'}),
        id='pgvector in another schema than extension_schema, whose name sorts after its own',
    ),
    pytest.param(
        Refusal(
            (
                "SELECT CAST('[0]' AS vector);",
                'ALTER ROLE "{login}" SET hnsw.iterative_scan = relaxed_order',
                'vector(5)',
            ),
            vector_type='vector(5)',
            settings={**BOTH_OFF, 'role': 'pg_read_all_data'},
        ),
        id='both iterative scans off on an empty table without an index, and other dimensions',
    ),
    pytest.param(
        Refusal(('hnsw.iterative_scan: off',), settings=dict(BOTH_OFF), index=COSINE_HNSW),
        id='both iterative scans off beside an HNSW index of the declared distance',
    ),
]


@ON_PGVECTOR
@pytest.mark.parametrize('refusal', REFUSALS)
async def test_each_finding_by_which_a_request_would_raise_is_a_schema_error_naming_it(
    session: Session, async_session: AsyncSession, caplog: pytest.LogCaptureFixture, refusal: Refusal
):
    """PRD-D25: each finding by which a request would raise makes `check_vector_search_sync` and `check_vector_search`
    raise `SchemaError` naming it: a vector column the table lacks, one of other dimensions (a `halfvec` one under
    `'vector'` with the fix `vector_type='halfvec'`), under `vector_type='halfvec'` a `halfvec` or `vector` of other
    dimensions or another type, each named as the database types it, an `extension_schema` where pgvector is not
    (naming the schema it is in), and both iterative scans off, whatever the index and the table's size (none and empty, and an HNSW index of the declared
    distance: at pgvector 0.8.x's defaults every request above `max_exact_rows` raises), with PRD-C21's fix: the cast
    that loads pgvector, then the setting for the role the app logged in as (the check runs after a `SET ROLE`); beside
    the scans, other dimensions are named too. Beside the index the check logs no WARNING: with both scans off its own
    scan is no slower finding, the error is the whole answer. Catches a finding the check misses (the first request
    fails in the database instead), the scans reported only beside an index or a large table, a check that raises at
    the scans and leaves the column unchecked, a fix without its first step or for the current role, a check that
    casts to a schema pgvector is not in, a WARNING of the index's own scan beside the error that says it, a halfvec
    column under `'vector'` refused without the fix that fits it, that fix given to a column or a declaration it does
    not fit, and under `'halfvec'` any type whose name ends in `vec`, or any length, taken."""
    created(session, refusal.vector_type, refusal.index)
    table = checking(**refusal.options)
    caplog.set_level(logging.DEBUG, logger='datatables_backend')
    set_locally(session, refusal.settings)
    login, current, schema = session.execute(
        text(
            'SELECT session_user, current_user, (SELECT nspname FROM pg_extension JOIN pg_namespace ON '
            "pg_namespace.oid = extnamespace WHERE extname = 'vector')"
        )
    ).one()
    precondition(
        'role' not in refusal.settings or login != current, 'SET ROLE did not change the role: no telling them apart'
    )
    precondition(schema != EXTENSION_SCHEMA, f'pgvector is in {schema} on the leg: no other schema to declare')
    synced = checked_sync(table, session, caplog)
    await set_locally_async(async_session, refusal.settings)
    fetched = await checked_async(table, async_session, caplog)
    named = [each.format(login=login, schema=schema) for each in refusal.named]
    for outcome in (synced, fetched):
        assert isinstance(outcome.error, SchemaError), outcome
        assert [each for each in named if each not in str(outcome.error)] == [], str(outcome.error)
        assert [each for each in refusal.unnamed if each in str(outcome.error)] == [], str(outcome.error)
        if refusal.index is not None:
            assert outcome.warnings == (), outcome.warnings


@ON_PGVECTOR
async def test_every_finding_is_listed_in_one_schema_error_after_the_warnings(
    beside_extension: tuple[Session, AsyncSession], caplog: pytest.LogCaptureFixture
):
    """PRD-D25: in `EXTENSION_DATABASE`, where pgvector is off the search_path, a declaration without
    `extension_schema` over a `vector(3)` column with no index and both iterative scans off raises one `SchemaError`
    from `check_vector_search_sync` and `check_vector_search` that names both findings (the extension, its schema and
    `extension_schema`; the scans), after the WARNING of the missing index. Catches a check that stops at the first
    finding (the adopter fixes one per start-up), the search_path's finding missed (each request fails on 'type vector
    does not exist'), and the WARNINGs dropped when it raises."""
    session, async_session = beside_extension
    created_off_the_search_path(session, 'vector(3)')
    table = checking()
    caplog.set_level(logging.DEBUG, logger='datatables_backend')
    set_locally(session, BOTH_OFF)
    synced = checked_sync(table, session, caplog)
    await set_locally_async(async_session, BOTH_OFF)
    fetched = await checked_async(table, async_session, caplog)
    for outcome in (synced, fetched):
        assert isinstance(outcome.error, SchemaError), outcome
        message = str(outcome.error)
        needed = ('extension_schema', EXTENSION_SCHEMA, 'hnsw.iterative_scan')
        assert [each for each in needed if each not in message] == [], message
        assert [each for each in outcome.warnings if 'no index' in each] != [], outcome.warnings


@ON_PGVECTOR
@pytest.mark.parametrize(
    ('index', 'options'),
    [
        pytest.param(COSINE_HNSW, {}, id='vector'),
        pytest.param(HALFVEC_EXPRESSION, HALVED, id='halfvec, under a halfvec expression index'),
    ],
)
async def test_a_declared_extension_schema_off_the_search_path_is_checked_through_it(
    beside_extension: tuple[Session, AsyncSession],
    caplog: pytest.LogCaptureFixture,
    index: str,
    options: dict[str, Any],
):
    """PRD-D25: in `EXTENSION_DATABASE`, a declaration with `extension_schema` `Ext-Vec` over a `vector(3)` column
    with an HNSW index under cosine, `hnsw.iterative_scan` on, is no finding: both checks return True and log nothing;
    so is one under `vector_type='halfvec'` over a `halfvec(3)` expression index on it. Catches a check that reads with
    an unqualified cast ('type vector does not exist'), that takes the column's type as the database writes it off the
    search_path (`"Ext-Vec".vector(3)`) for another type, that does not find the operator class of another schema, and
    that reads an expression index's type from its definition's text, which names `"Ext-Vec".halfvec(3)` only off the
    search_path (decision 029)."""
    session, async_session = beside_extension
    created_off_the_search_path(session, 'vector(3)', index)
    table = checking(extension_schema=EXTENSION_SCHEMA, **options)
    caplog.set_level(logging.DEBUG, logger='datatables_backend')
    set_locally(session, HNSW_ON)
    synced = checked_sync(table, session, caplog)
    await set_locally_async(async_session, HNSW_ON)
    fetched = await checked_async(table, async_session, caplog)
    for outcome in (synced, fetched):
        assert (outcome.returned, outcome.error, outcome.warnings) == (True, None, ()), outcome


@ON_PGVECTOR
def test_the_check_on_a_database_without_pgvector_raises_naming_create_extension(session: Session):
    """PRD-D25: on a database without pgvector (dropped in the test's own transaction and rolled back after, so no
    other session sees it; asserted back), `check_vector_search_sync` raises `SchemaError` naming pgvector and the fix,
    `CREATE EXTENSION`. Sync only: the async check takes the same path, and a second session would wait on the drop's
    lock. Catches a check that casts to the vector type before it reads the extension, whose error ('type vector does
    not exist') aborts the transaction and reaches the app as the database's own error."""
    pgvector_installed(session)
    session.execute(text('DROP EXTENSION vector CASCADE'))
    try:
        error = raised(lambda: checking().check_vector_search_sync(session))
    finally:
        session.rollback()
    pgvector_installed(session)
    assert isinstance(error, SchemaError), repr(error)
    assert [each for each in ('pgvector', 'CREATE EXTENSION') if each not in str(error)] == [], error


@dataclass(frozen=True)
class SlowerFinding:
    """A declaration a request answers, slower or with something unchecked (PRD-D25): what the one WARNING names, the
    vector column's type, the CREATE INDEX's tail (None: no index), the iterative scans, the table (`checking()` with
    ``options`` when None), and statements each session runs in its own transaction before the check."""

    named: tuple[str, ...]
    vector_type: str = 'vector(3)'
    index: str | None = COSINE_HNSW
    #: What the WARNING must not name: a fix that does not fit
    unnamed: tuple[str, ...] = ()
    settings: dict[str, str] = field(default_factory=lambda: dict(BOTH_ON))
    options: dict[str, Any] = field(default_factory=dict)
    on: Callable[[], SQLTable] | None = None
    local: tuple[str, ...] = ()
    #: The tail of a `CREATE INDEX CONCURRENTLY` whose build fails, which leaves an invalid index behind
    invalid: str | None = None
    #: The tail of a second index, committed: in ``local`` the second session would wait for the first one's index
    second: str | None = None


def with_second_index(session: Session, tail: str | None) -> None:
    """A second index ``tail`` describes, committed, so that another session sees it; None: no such index."""
    if tail is not None:
        session.execute(text(f'CREATE INDEX dtb_test_vec_items_second ON dtb_test_vec_items {tail}'))
        session.commit()


def left_invalid(session: Session, tail: str) -> None:
    """An index ``tail`` describes, left invalid: `CREATE INDEX CONCURRENTLY` commits the index before it builds it,
    so a build that fails leaves it in the catalogue, `indisvalid` false, and no plan uses it (asserted)."""
    with session.get_bind().engine.connect().execution_options(isolation_level='AUTOCOMMIT') as connection:
        failed = raised(
            lambda: connection.execute(
                text(f'CREATE INDEX CONCURRENTLY dtb_test_vec_items_invalid ON dtb_test_vec_items {tail}')
            )
        )
        valid = connection.execute(
            text("SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass('dtb_test_vec_items_invalid')")
        ).scalar()
    precondition(failed is not None and valid is False, f'no invalid index was left: {failed!r}, valid {valid}')


#: `current_setting` of a server whose pgvector defines no iterative scan, found before PostgreSQL's own by the
#: `search_path` below: NULL for either setting
NO_SCANS = (
    'CREATE SCHEMA dtb_test_vec_old',
    'CREATE FUNCTION dtb_test_vec_old.current_setting(text, boolean) RETURNS text LANGUAGE sql AS $$SELECT NULL$$',
    'SET LOCAL search_path = dtb_test_vec_old, pg_catalog, public',
)


@ON_PGVECTOR
@pytest.mark.parametrize(
    ('version', 'needs'),
    [
        pytest.param('0.7.4', ('0.7.4', 'ALTER EXTENSION vector UPDATE'), id='0.7.4, which has no such setting'),
        pytest.param('0.8.0', None, id='0.8.0'),
        pytest.param('0.8.0.google-3', None, id='0.8.0 as AlloyDB numbers it'),
        pytest.param('1.0.0', None, id='1.0.0'),
    ],
)
def test_the_check_asks_a_pgvector_before_0_8_0_for_its_upgrade_alone(
    session: Session, caplog: pytest.LogCaptureFixture, version: str, needs: tuple[str, ...] | None
):
    """PRD-D25: pgvector 0.7.4 raises `SchemaError` that names the version and the upgrade, not how to turn on the
    iterative scans it lacks; 0.8.0, a vendor's build of it and 1.0.0 are no finding. No leg runs one before 0.8.0, so
    the catalogue names ``version``, beside another extension, and 0.7.4's settings read NULL (`NO_SCANS`), all in the
    test's own transaction, rolled back after. Catches the floor moved, a version compared by its first number alone or
    read as numbers to its end, a fix the user cannot apply, a check that fails on settings no library defines, and the
    version of another extension read."""
    created(session, 'vector(3)', COSINE_HNSW)
    set_locally(session, BOTH_ON)
    try:
        session.execute(text('CREATE EXTENSION IF NOT EXISTS xml2'))  # its name sorts after `vector`, `plpgsql` before
        session.execute(text("UPDATE pg_extension SET extversion = :v WHERE extname = 'vector'"), {'v': version})
        for statement in () if needs is None else NO_SCANS:
            session.execute(text(statement))
        checked = checked_sync(checking(), session, caplog)
    finally:
        session.rollback()
    if needs is None:
        assert (checked.returned, checked.error, checked.warnings) == (True, None, ()), checked
        return
    assert isinstance(checked.error, SchemaError), checked
    message = str(checked.error)
    assert [each for each in needs if each not in message] == [], message
    assert 'ALTER ROLE' not in message, message


@ON_PGVECTOR
def test_a_short_answer_names_the_iterative_scans_a_server_does_not_have_as_not_set(session: Session):
    """PRD-C21: where the server knows neither iterative scan (pgvector before 0.8.0: `NO_SCANS`), a short answer above
    `max_exact_rows` (one row of four has a usable vector) raises `SchemaError` that says of each setting that it is not
    set. Catches Python's None printed as a value the server gave."""
    loaded(session, [item(1, 'crimson', [1, 0, 0]), *(item(key, 'crimson', [0, 0, 0]) for key in (2, 3, 4))])
    try:
        for statement in NO_SCANS:
            session.execute(text(statement))
        table = searching(top_k=2, max_exact_rows=2)
        error = raised(lambda: table.fetch_sync(request(*ITEM_NAMES), session, **nearest(QUERY)))
    finally:
        session.rollback()
    assert isinstance(error, SchemaError), repr(error)
    told = [f'{method}.iterative_scan: not set{after}' for method, after in (('hnsw', ';'), ('ivfflat', ')'))]
    assert [each for each in told if each not in str(error)] == [], str(error)


#: What the WARNING of an index no filtered request reads says of the answers: nothing is wrong with them, and
#: `max_exact_rows`, which gives them up, is for their time alone
EXACT_ALREADY = ('those answers are exact', 'Only where they take too long, set max_exact_rows')

SLOWER_FINDINGS = [
    pytest.param(SlowerFinding(('has no index',), index=None), id='no index'),
    pytest.param(
        SlowerFinding(
            ('has no index',),
            vector_type='vector(3), code integer',
            index='(code) WHERE embedding IS NOT NULL',
        ),
        id='only an index of a later column, whose WHERE clause reads the vector column',
    ),
    pytest.param(
        SlowerFinding(('has no index',), index='((id + 0))'), id='only an index on an expression of an earlier column'
    ),
    pytest.param(
        # pgvector checks ef_construction against m only when it builds the index
        SlowerFinding(('has no index',), index=None, invalid=f'{COSINE_HNSW} WITH (m = 16, ef_construction = 10)'),
        id='only an invalid index of the declared distance',
    ),
    pytest.param(
        SlowerFinding(
            ('vector_l2_ops', 'vector_cosine_ops'),
            index='USING hnsw (embedding vector_l2_ops)',
            unnamed=('vector_type', 'over oid', 'over integer'),
            local=(LATER_TABLE,),
        ),
        id='an index under another distance, described by its own first column',
    ),
    pytest.param(
        SlowerFinding(
            ('vector_ops over vector(3)', 'vector_cosine_ops'), index='(embedding, id)', unnamed=('over integer',)
        ),
        id='only a btree index of the vector column and another, described by its first column alone',
    ),
    pytest.param(
        SlowerFinding(('over vector(3) with a WHERE clause',), index=f'{COSINE_HNSW} WHERE id > 0'),
        id='only a partial index of the declared distance',
    ),
    pytest.param(
        SlowerFinding(
            ('Enable ivfflat.iterative_scan.',),
            index='USING ivfflat (embedding vector_cosine_ops) WITH (lists = 1)',
            settings=dict(HNSW_ON),
            unnamed=('btree',),
            local=(LATER_TABLE,),
        ),
        id="an IVFFlat index whose own scan is off, named without other indexes' methods",
    ),
    pytest.param(
        SlowerFinding(('Enable hnsw.iterative_scan.',), settings=dict(IVFFLAT_ON)),
        id='an HNSW index whose own scan is off',
    ),
    pytest.param(
        SlowerFinding(
            ('Enable ivfflat.iterative_scan.',),
            settings=dict(HNSW_ON),
            unnamed=('Enable hnsw',),
            second='USING ivfflat (embedding vector_cosine_ops) WITH (lists = 1)',
        ),
        id='an IVFFlat index whose own scan is off, beside an HNSW index whose scan is on',
    ),
    pytest.param(
        SlowerFinding(
            ('strict_order', 'relaxed_order'),
            settings={'hnsw.iterative_scan': 'strict_order', 'ivfflat.iterative_scan': 'off'},
        ),
        id="an HNSW index under strict_order, pgvector 1.0.0's default, which loses nearer rows found late (#607)",
    ),
    pytest.param(
        SlowerFinding(('dimensions',), vector_type='vector', index=None, unnamed=('halfvec',)),
        id='a vector column without dimensions',
    ),
    pytest.param(
        SlowerFinding(
            ('halfvec_cosine_ops', 'vector_cosine_ops', "vector_type='halfvec'"),
            index=HALFVEC_EXPRESSION,
            options=WHOLE,
        ),
        id='under vector, a halfvec expression index',
    ),
    pytest.param(
        SlowerFinding(
            ('halfvec_cosine_ops',),
            index='USING hnsw ((CAST(subvector(embedding, 1, 2) AS halfvec(2))) halfvec_cosine_ops)',
            unnamed=('vector_type',),
        ),
        id="under vector, a halfvec index of other dimensions, which vector_type='halfvec' would not serve",
    ),
    pytest.param(
        SlowerFinding(
            ('halfvec_cosine_ops over halfvec(3) with a WHERE clause',),
            index=f'{HALFVEC_EXPRESSION} WHERE id > 0',
            unnamed=('vector_type',),
        ),
        id="under vector, a partial halfvec index, which vector_type='halfvec' would not serve either",
    ),
    pytest.param(
        SlowerFinding(
            ('vector_cosine_ops', 'another expression'),
            index='USING hnsw ((CAST(l2_normalize(embedding) AS vector(3))) vector_cosine_ops)',
            unnamed=('vector_type',),
        ),
        id='under vector, an index on another expression of the column, which no draw orders by',
    ),
    pytest.param(
        SlowerFinding(
            ('halfvec_cosine_ops', 'another expression'),
            index='USING hnsw ((CAST(l2_normalize(embedding) AS halfvec(3))) halfvec_cosine_ops)',
            options=HALVED,
            unnamed=("vector_type='vector'",),
        ),
        id='under halfvec, an index on another expression of the column',
    ),
    pytest.param(
        SlowerFinding(
            ('halfvec_cosine_ops', 'another expression'),
            index='USING hnsw ((CAST(l2_normalize(embedding) AS halfvec(3))) halfvec_cosine_ops)',
            unnamed=('vector_type',),
        ),
        id="under vector, a halfvec index on another expression, which vector_type='halfvec' would not serve",
    ),
    pytest.param(
        # pgvector casts the query vector to halfvec itself, so requests answer; an element above 65504 fails there
        SlowerFinding(
            ('halfvec(3)', "vector_type='halfvec'", '65504'),
            vector_type='halfvec(3)',
            index='USING hnsw (embedding halfvec_cosine_ops)',
        ),
        id="a halfvec under vector, naming vector_type='halfvec'",
    ),
    pytest.param(
        SlowerFinding(('vector_cosine_ops', 'halfvec_cosine_ops', "vector_type='vector'"), options=HALVED),
        id="under halfvec, an index of the vector column's own type",
    ),
    pytest.param(
        SlowerFinding(
            ('has no index',),
            vector_type='vector(3), other vector(3)',
            index='USING hnsw ((CAST(other AS halfvec(3))) halfvec_cosine_ops)',
            options=HALVED,
        ),
        id='under halfvec, an expression index over another vector column only',
    ),
    pytest.param(
        SlowerFinding(
            ('halfvec(512)',), index='USING hnsw ((CAST(embedding AS halfvec(512))) halfvec_cosine_ops)', options=HALVED
        ),
        id='under halfvec, a halfvec expression of other dimensions',
    ),
    pytest.param(
        SlowerFinding(('dimensions', 'halfvec(3)'), vector_type='vector', index=HALFVEC_EXPRESSION, options=HALVED),
        id='under halfvec, a vector column without dimensions under a halfvec expression index',
    ),
    pytest.param(
        SlowerFinding(
            ("the table's source is no Table", 'not checked'),
            on=lambda: SQLTable(
                select(declared).subquery('dtb_test_vec_select'),
                ITEM_COLUMNS,
                vector_search=VectorSearch('embedding', 3),
            ),
        ),
        id='a select',
    ),
    pytest.param(
        SlowerFinding(
            ('the child table of child_vectors is no Table', 'not checked'),
            on=lambda: SQLTable(
                declared,
                ITEM_COLUMNS,
                vector_search=VectorSearch('embedding', 3),
                child_vectors=child_vectors(select(chunks).subquery('dtb_test_vec_chunk_select')),
            ),
        ),
        id='a select of the child table',
    ),
    pytest.param(
        SlowerFinding(
            ('not checked',),
            on=lambda: SQLTable(
                declared_as('dtb_test_vec_view'), ITEM_COLUMNS, vector_search=VectorSearch('embedding', 3)
            ),
            local=(TEMPORARY_VIEW,),
        ),
        id='a view',
    ),
    pytest.param(
        SlowerFinding(
            ('the key id unique', 'If its values are unique, add', *EXACT_ALREADY),
            local=KEY_NOT_UNIQUE,
            unnamed=('INHERITS', 'partition'),
        ),
        id='an index that serves, and a key the database does not hold unique',
    ),
    pytest.param(
        SlowerFinding(('dtb_test_vec_items', 'INHERITS', *EXACT_ALREADY), local=INHERITED, unnamed=('unique',)),
        id='an index that serves, on a table another inherits from',
    ),
    pytest.param(
        SlowerFinding(
            ('dtb_test_vec_chunks', 'INHERITS', *EXACT_ALREADY),
            local=INHERITED_CHUNKS,
            on=by_children,
            unnamed=('unique',),
        ),
        id='an index that serves, on a child table another inherits from',
    ),
    pytest.param(
        SlowerFinding(
            ('is partitioned', 'every partition column', *EXACT_ALREADY),
            local=PARTITIONED_BY_TEAM,
            unnamed=('INHERITS', 'If its values are unique, add'),
        ),
        id='an index that serves, on a table partitioned by another column than the key',
    ),
]


@ON_PGVECTOR
@pytest.mark.parametrize(
    ('unique_key', 'options'),
    [('id', {'max_exact_rows': 10_000}), ('id', {'top_k': 101}), (('id', 'team'), {})],
    ids=['max_exact_rows', 'top_k', 'a key of two columns'],
)
def test_a_key_not_held_unique_is_no_finding_where_a_unique_one_would_change_nothing(
    session: Session, caplog: pytest.LogCaptureFixture, unique_key: str | tuple[str, ...], options: dict[str, Any]
):
    """PRD-D25, PRD-C21 (#724): with `max_exact_rows` set the index answers every request above it, whatever the key, and
    above a `top_k` of 100 no request reads the 1,000 nearest rows, and one with a key of several columns is refused: the key is no finding and the check returns True.
    Catches a start-up check that fails for the way out its own WARNING names, and advice that changes nothing."""
    created(session, 'vector(3)', COSINE_HNSW)
    set_locally(session, BOTH_ON)
    for statement in KEY_NOT_UNIQUE:
        session.execute(text(statement))
    table = SQLTable(
        declared, ITEM_COLUMNS, unique_key=unique_key, vector_search=VectorSearch('embedding', 3, **options)
    )
    checked = checked_sync(table, session, caplog)
    assert (checked.returned, checked.error, checked.warnings) == (True, None, ()), checked


@ON_PGVECTOR
def test_an_index_on_a_composite_types_field_is_never_told_as_the_vector_columns(
    session: Session, caplog: pytest.LogCaptureFixture
):
    """PRD-D25: an HNSW index over a vector field of a composite column, of a type made before the table or after it, is
    none of the vector column's, though the catalogue ties it to a column of another relation that has the number
    `embedding` has in its own: the one WARNING says the column has no index. Catches a catalogue condition that takes a
    dependency on any relation's column of that number."""
    pgvector_installed(session)
    fields = '(a integer, b integer, c integer, part vector(3))'
    for statement in (
        f'CREATE TYPE dtb_test_vec_before AS {fields}',
        'CREATE TABLE dtb_test_vec_items (id integer PRIMARY KEY, label varchar(20), team varchar(10), '
        'embedding vector(3))',
        f'CREATE TYPE dtb_test_vec_after AS {fields}',
        'ALTER TABLE dtb_test_vec_items ADD earlier dtb_test_vec_before, ADD later dtb_test_vec_after',
        'CREATE INDEX ON dtb_test_vec_items USING hnsw (((earlier).part) vector_cosine_ops)',
        'CREATE INDEX ON dtb_test_vec_items USING hnsw (((later).part) vector_cosine_ops)',
    ):
        session.execute(text(statement))
    tied = session.execute(
        text(
            'SELECT count(*) FROM pg_depend d JOIN pg_index i ON i.indexrelid = d.objid '
            "WHERE i.indrelid = 'dtb_test_vec_items'::regclass AND d.refobjid <> i.indrelid AND d.refobjsubid = 4"
        )
    ).scalar_one()
    precondition(tied == 2, "the catalogue ties each index to its composite type's fourth field")
    set_locally(session, BOTH_ON)
    checked = checked_sync(checking(), session, caplog)
    assert (checked.returned, checked.error, len(checked.warnings)) == (False, None, 1), checked
    assert 'has no index' in checked.warnings[0], checked.warnings


@ON_PGVECTOR
def test_a_partitioned_table_takes_the_unique_index_the_check_names_only_where_the_key_partitions_it(
    session: Session, caplog: pytest.LogCaptureFixture
):
    """PRD-D25, PRD-C21 (#739): the WARNING of a partitioned table names a unique index of the key alone for a table the
    key partitions, and no other. Partitioned by `team`, PostgreSQL refuses that index (in a savepoint); partitioned by
    `id` and without a primary key, the table gets the same WARNING, takes the index, and then the check returns True.
    Catches advice PostgreSQL refuses, and a check that takes every partitioned table for one no index can help."""

    def indexed() -> None:
        with session.begin_nested():
            session.execute(UNIQUE_ID)

    created(session)
    set_locally(session, BOTH_ON)
    for statement in PARTITIONED_BY_TEAM:
        session.execute(text(statement))
    refused = raised(indexed)
    assert isinstance(refused, DBAPIError), refused
    assert 'partition' in str(refused.orig), refused
    session.rollback()
    set_locally(session, BOTH_ON)
    for statement in temporary_partitions('id'):
        session.execute(text(statement))
    before = checked_sync(checking(), session, caplog)
    assert (before.returned, before.error, len(before.warnings)) == (False, None, 1), before
    assert 'the only partition column' in before.warnings[0]
    indexed()
    after = checked_sync(checking(), session, caplog)
    assert (after.returned, after.error, after.warnings) == (True, None, ()), after


@ON_PGVECTOR
@pytest.mark.parametrize('finding', SLOWER_FINDINGS)
async def test_each_finding_that_costs_speed_or_leaves_something_unchecked_logs_one_warning_and_returns_false(
    session: Session, async_session: AsyncSession, caplog: pytest.LogCaptureFixture, finding: SlowerFinding
):
    """PRD-D25: each finding a request survives makes `check_vector_search_sync` and `check_vector_search` log one
    WARNING that names it and return False, without raising: no index on the column, or only an invalid one (a failed
    `CREATE INDEX CONCURRENTLY`, which no plan uses); an HNSW index under another distance's operator class, naming the
    class found and the class needed; an IVFFlat index with its own scan off while HNSW's is on, and an HNSW index with
    its own off while IVFFlat's is on, each naming the setting to turn on; an HNSW index under `strict_order`,
    pgvector 1.0.0's default, naming `relaxed_order` (#607); a column declared `vector` without
    dimensions; and a vector column over a select or a view, whose index is not checked; an index of the declared
    distance with a WHERE clause, which is said of that index and serves only a request whose filters imply it (#576's
    review). The same for
    `vector_type` (#576): under `'vector'` a `halfvec(3)` expression index on the `vector(3)` column is an index under
    another class, naming `halfvec_cosine_ops` found and `vector_cosine_ops` needed, and a `halfvec(3)` column, which
    requests answer (pgvector casts the query vector to halfvec), names `vector_type='halfvec'`, which neither a halfvec
    index of other dimensions nor one with a WHERE clause gets; under `'halfvec'` the column's own `vector_cosine_ops`
    index is one too, the other way round; an expression index over another vector column alone (no index); a
    `halfvec(512)` expression over a `vector(3)` column, which serves no draw; and a column without dimensions, though a
    `halfvec(3)` expression index serves it. Catches a finding raised (start-up fails for a table that answers), missed
    (True, and the adopter does not learn of a sequential scan or of short answers kept), the index type mixed up with
    the other's setting, an index reported missing on a view or a select (advice no adopter can follow), an invalid or a
    partial index taken for one that serves, a WARNING repeated, an expression index reported as no index (the adopter
    builds a second one), an operator class matched by its distance alone, an expression's own type or dimensions
    left unread, an index on another expression of the column (`l2_normalize`) taken for one that serves (#704), and, with
    `max_exact_rows` unset, an index that serves no filtered request, whose key is not held unique or whose table
    others inherit from, taken for one that does (#724), and a partitioned table's owner told to add a unique index
    PostgreSQL refuses there, and one told to give up exact answers with no word that they are exact (#739)."""
    created(session, finding.vector_type, finding.index)
    if finding.invalid is not None:
        left_invalid(session, finding.invalid)
    with_second_index(session, finding.second)
    table = finding.on() if finding.on else checking(**finding.options)
    caplog.set_level(logging.DEBUG, logger='datatables_backend')
    set_locally(session, finding.settings)
    for statement in finding.local:
        session.execute(text(statement))
    synced = checked_sync(table, session, caplog)
    await set_locally_async(async_session, finding.settings)
    for statement in finding.local:
        await async_session.execute(text(statement))
    fetched = await checked_async(table, async_session, caplog)
    for outcome in (synced, fetched):
        assert (outcome.returned, outcome.error, len(outcome.warnings)) == (False, None, 1), outcome
        assert [name for name in finding.named if name not in outcome.warnings[0]] == [], outcome.warnings
        assert [name for name in finding.unnamed if name in outcome.warnings[0]] == [], outcome.warnings


@ON_PGVECTOR
def test_an_index_of_another_table_or_column_is_never_told_as_the_vector_columns(
    session: Session, caplog: pytest.LogCaptureFixture
):
    """PRD-D25: the vector column's two indexes, both under l2 where cosine is declared, are told in the one WARNING,
    and nothing else is: not the halfvec expression index on another column, made between them, nor the primary key's,
    whose column has the number that `embedding` has in two other tables, one made before and one after. Catches a
    catalogue condition that takes the rows of another table, column or index beside the right ones."""
    pgvector_installed(session)
    session.execute(text('CREATE TABLE dtb_test_vec_keys (embedding integer)'))
    created(session, 'vector(3), other vector(3)')
    for statement in (
        'CREATE TABLE dtb_test_vec_tags (embedding integer)',
        'CREATE INDEX ON dtb_test_vec_items USING hnsw (embedding vector_l2_ops)',
        'CREATE INDEX ON dtb_test_vec_items USING hnsw ((CAST(other AS halfvec(3))) halfvec_cosine_ops)',
        'CREATE INDEX ON dtb_test_vec_items USING hnsw (embedding vector_l2_ops)',
    ):
        session.execute(text(statement))
    session.commit()
    set_locally(session, BOTH_ON)
    checked = checked_sync(checking(), session, caplog)
    assert (checked.returned, checked.error, len(checked.warnings)) == (False, None, 1), checked
    assert 'vector_l2_ops over vector(3)' in checked.warnings[0], checked.warnings
    assert [each for each in ('halfvec', 'int4_ops') if each in checked.warnings[0]] == [], checked.warnings


@ON_PGVECTOR
def test_strict_order_and_the_scan_of_hnsw_are_no_finding_of_an_ivfflat_index(
    session: Session, caplog: pytest.LogCaptureFixture
):
    """PRD-D25 (#607): with only an IVFFlat index, whose own iterative scan is on, `hnsw.iterative_scan =
    strict_order`, pgvector 1.0.0's default, loses it no row: the check returns True. Catches a WARNING of an HNSW index
    the table does not have, and an IVFFlat scan that is on read as off."""
    created(session, 'vector(3)', 'USING ivfflat (embedding vector_cosine_ops) WITH (lists = 1)')
    set_locally(session, {'hnsw.iterative_scan': 'strict_order', 'ivfflat.iterative_scan': 'relaxed_order'})
    checked = checked_sync(checking(), session, caplog)
    assert (checked.returned, checked.error, checked.warnings) == (True, None, ()), checked


@ON_PGVECTOR
def test_the_check_reads_the_catalogue_whatever_tables_of_its_names_the_search_path_finds_first(
    session: Session, caplog: pytest.LogCaptureFixture
):
    """PRD-D25: in a session with temporary tables named as those of PostgreSQL's catalogue, which an unqualified name
    finds first, a fitting declaration is no finding. Catches a catalogue table named without its schema, which reads
    whatever such a table holds."""
    created(session, 'vector(3)', COSINE_HNSW)
    set_locally(session, BOTH_ON)
    for name in (
        *('pg_extension', 'pg_namespace', 'pg_attribute', 'pg_type', 'pg_class'),
        *('pg_index', 'pg_depend', 'pg_am', 'pg_opclass'),
    ):
        session.execute(text(f'CREATE TEMPORARY TABLE {name} (unread integer) ON COMMIT DROP'))
    checked = checked_sync(checking(), session, caplog)
    assert (checked.returned, checked.error, checked.warnings) == (True, None, ()), checked


@ON_PGVECTOR
def test_the_fix_of_the_iterative_scans_quotes_a_role_whose_name_holds_a_quote(
    session: Session, caplog: pytest.LogCaptureFixture
):
    """PRD-D25: for a role named `dtb"test` (made in the test's own transaction, rolled back after), the `ALTER ROLE` of
    the message writes the name as PostgreSQL reads it back, its quote doubled. Catches a statement that fails, or
    names another role, when it is run as printed."""
    created(session)
    set_locally(session, BOTH_OFF)
    try:
        session.execute(text('CREATE ROLE "dtb""test"'))
        session.execute(text('SET LOCAL SESSION AUTHORIZATION "dtb""test"'))
        login = session.execute(text('SELECT session_user')).scalar_one()
        precondition(login == 'dtb"test', f'the session runs as {login}')
        checked = checked_sync(checking(), session, caplog)
    finally:
        session.rollback()
    assert isinstance(checked.error, SchemaError), checked
    assert 'ALTER ROLE "dtb""test" SET hnsw.iterative_scan' in str(checked.error), str(checked.error)


@ON_PGVECTOR
async def test_a_session_that_binds_each_table_checks_and_reads_the_scans_on_the_tables_engine(
    session: Session, database: tuple[str, str], monkeypatch: pytest.MonkeyPatch
):
    """PRD-D25, PRD-C21: a session with no default bind, which finds its engine by the table (`Session(binds=...)`,
    as an app with several databases has it), runs the statements that name no table of the app's (the catalogue,
    the settings) on the table's engine. With both iterative scans off and the forced index finding fewer than
    `top_k` rows (asserted), `check_vector_search_sync` and the settings read after `fetch_sync`'s short draw each
    raise the scans' `SchemaError`, and so do `check_vector_search` and `fetch` on an `AsyncSession` bound alike. A
    filtered request above the default bound (lowered), which looks up the index in the catalogue before its probe
    (#704), answers on both sessions. Catches such a statement run without the table, which SQLAlchemy refuses with `UnboundExecutionError` before it
    reaches the database."""
    lowered(monkeypatch, bound=5)
    table, probing = searching(top_k=2, max_exact_rows=2), searching(top_k=2)
    loaded(session, [*MANY_FAR, *NEAR_ROWS], index=True)
    params = request(*ITEM_NAMES, column_search={'team': {'value': 'crimson'}})
    settings = {**SCAN_OFF, 'ivfflat.iterative_scan': 'off'}
    rebuilt_until(
        session,
        'dtb_test_vec_items_v',
        lambda: session.execute(PLAIN_DRAW, {'team': 'crimson', 'q': vector_literal(QUERY), 'k': 2}).scalars().all(),
        lambda missed: len(missed) < 2,
        settings,
    )
    engine = create_engine(database[0])
    engine_async = async_engine(database[1])
    try:
        with Session(binds={items: engine}) as bound:
            connection = bound.connection(bind_arguments={'clause': items})
            set_locally(connection, settings)
            errors = [
                raised(lambda: table.check_vector_search_sync(bound)),
                raised(lambda: table.fetch_sync(params, bound, **nearest(QUERY))),
            ]
            answers = [probing.fetch_sync(params, bound, **nearest(QUERY))]
        async with AsyncSession(binds={items: engine_async}) as bound_async:
            await set_locally_async(await bound_async.connection(bind_arguments={'clause': items}), settings)
            errors += [
                await raised_async(lambda: table.check_vector_search(bound_async)),
                await raised_async(lambda: table.fetch(params, bound_async, **nearest(QUERY))),
            ]
            answers.append(await probing.fetch(params, bound_async, **nearest(QUERY)))
    finally:
        engine.dispose()
        await engine_async.dispose()
    for error in errors:
        assert isinstance(error, SchemaError), repr(error)
        assert 'hnsw.iterative_scan: off' in str(error), error
    assert [ids(response) for response in answers] == [exact(MANY_FAR, QUERY, 2)] * 2


@ON_PGVECTOR
async def test_a_table_the_schema_translate_map_puts_off_the_search_path_is_checked_where_it_is(
    beside_extension: tuple[Session, AsyncSession], caplog: pytest.LogCaptureFixture
):
    """PRD-D25: `declared`, declared without a schema, on engines whose `schema_translate_map` puts it in `Ext-Vec`
    (off the search_path, a name that needs quoting), where alone the table is, with a `vector(3)` column and an HNSW
    index under cosine, `hnsw.iterative_scan` on: `check_vector_search_sync` and `check_vector_search` look the table
    up where the requests read it, and find nothing (True, no WARNING). Catches the table looked up by its declared
    name alone or with its schema unquoted, which reports a fitting table as one without its vector column."""
    session, async_session = beside_extension
    session.execute(
        text(
            'CREATE TABLE "Ext-Vec".dtb_test_vec_items (id integer PRIMARY KEY, label varchar(20), team varchar(10), '
            'embedding "Ext-Vec".vector(3))'
        )
    )
    session.execute(
        text(
            'CREATE INDEX dtb_test_vec_items_embedding ON "Ext-Vec".dtb_test_vec_items '
            'USING hnsw (embedding "Ext-Vec".vector_cosine_ops)'
        )
    )
    session.commit()
    elsewhere = session.execute(text("SELECT to_regclass('dtb_test_vec_items')")).scalar()
    precondition(elsewhere is None, 'the search_path finds a dtb_test_vec_items: the test would not bite')
    translated = {'schema_translate_map': {None: EXTENSION_SCHEMA}}
    table = checking(extension_schema=EXTENSION_SCHEMA)
    caplog.set_level(logging.DEBUG, logger='datatables_backend')
    with Session(session.get_bind().execution_options(**translated)) as moved:
        set_locally(moved, HNSW_ON)
        synced = checked_sync(table, moved, caplog)
    async with AsyncSession(cast('AsyncEngine', async_session.bind).execution_options(**translated)) as moved_async:
        await set_locally_async(moved_async, HNSW_ON)
        fetched = await checked_async(table, moved_async, caplog)
    for outcome in (synced, fetched):
        assert (outcome.returned, outcome.error, outcome.warnings) == (True, None, ()), outcome


# -- child vectors: a parent's distance is its nearest child vector's (PRD-D26, #579) ---------------------------------

#: Parents of child vectors around the query `[1, 0, 0]`, each child's cosine distance in its comment
FAMILY_QUERY = [1, 0, 0]
FAMILY_PARENTS = [parent(1, 'blue'), *(parent(key, 'crimson') for key in range(2, 9))]
FAMILY_CHUNKS = [
    chunk(30, 1, [1, 0, 0]),  # 0, but blue: the column search leaves parent 1 out
    chunk(31, 2, [2, 0, 0]),  # 0, but the scope leaves parent 2 out
    chunk(32, 3, [-1, 0, 0]),  # 2
    chunk(33, 3, [1, 0, 0]),  # 0: parent 3's nearest
    chunk(34, 3, [0, 1, 0]),  # 1
    # parent 4 has no child
    chunk(35, 5, None),  # parent 5 has no usable vector: NULL, and the zero vector, NaN under cosine
    chunk(36, 5, [0, 0, 0]),
    chunk(11, 6, [3, 0, 0]),  # 0: tied with parent 3, through a child of a lower key
    chunk(37, 7, [1, 1, 0]),  # 0.29
    chunk(38, 7, [0, 0, 1]),  # 1
    chunk(39, 8, [1, 3, 0]),  # 0.68
]


@ON_PGVECTOR
@pytest.mark.parametrize(('top_k', 'expected'), [(2, [3, 6]), (10, [3, 6, 7, 8])], ids=['top_k 2', 'top_k 10'])
async def test_child_vectors_rank_each_parent_once_by_its_nearest_child_at_or_below_the_bound(
    session: Session, async_session: AsyncSession, top_k: int, expected: list[int]
):
    """PRD-D26, PRD-F49, PRD-O10: at or below `max_exact_rows`, through `fetch_sync` and `fetch`, each parent the
    column search and the scope leave is ranked by its nearest child vector, once, ties by the parent's key (3 before
    6, whose nearest child has the lower key), at most `top_k` parents; a parent without a child (4) or with only a NULL
    and a zero vector (5) takes no part; `recordsFiltered` counts parents kept, `recordsTotal` the parents the scope
    leaves. Catches a parent ranked by its farthest or average child, a parent repeated per child, a tie broken by the
    child's key, a parent without a usable vector joined in, the column search or the scope applied to the child rows
    or dropped, `top_k` counted in child rows, and child rows counted in either total."""
    children_loaded(session, FAMILY_PARENTS, FAMILY_CHUNKS)
    table = by_children(top_k=top_k)
    params = request(*ITEM_NAMES, column_search={'team': {'value': 'crimson'}})
    scope = parents.c.id != 2
    synced = table.fetch_sync(params, session, scope=scope, **nearest(FAMILY_QUERY))
    fetched = await table.fetch(params, async_session, scope=scope, **nearest(FAMILY_QUERY))
    for response in (synced, fetched):
        assert (ids(response), response.recordsTotal, response.recordsFiltered) == (expected, 7, len(expected))


#: Five `crimson` children without a vector, beside the one child each of `ONE_CHILD_CHUNKS`
NULL_CHUNKS = [chunk(300 + key, key, None) for key in range(1, 6)]


@ON_PGVECTOR
async def test_max_exact_rows_counts_the_child_rows_with_a_vector_that_join_the_filtered_parents(
    session: Session, async_session: AsyncSession
):
    """PRD-D26, PRD-C21: the count that decides the side is of the child rows with a vector that join the parents the
    filter leaves: six `crimson` children with a vector, at a bound of 6, beside five `crimson` children without one
    and the 54 children of `blue` parents, so the side is the exact one, and the 3 nearest `crimson` parents are
    answered through `fetch_sync` and `fetch` though an HNSW index on the child's column is forced with its iterative
    scan off, under which the child draw an index serves finds fewer (asserted). Catches the child rows counted
    without the parents' filter or with NULL vectors, which takes the request above the bound, where the index's short
    answer raises."""
    children_loaded(session, ONE_CHILD_PARENTS, [*ONE_CHILD_CHUNKS, *NULL_CHUNKS], index=True)
    params = request(*ITEM_NAMES, column_search={'team': {'value': 'crimson'}})
    rebuilt_until(
        session,
        'dtb_test_vec_chunks_embedding',
        lambda: session.execute(CHUNKS_DRAW, {'team': 'crimson', 'q': vector_literal(QUERY), 'k': 3}).scalars().all(),
        lambda missed: len(missed) < 3,
        SCAN_OFF,
    )
    table = by_children(top_k=3, max_exact_rows=6)
    synced = table.fetch_sync(params, session, **nearest(QUERY))
    await set_locally_async(async_session, SCAN_OFF)
    fetched = await table.fetch(params, async_session, **nearest(QUERY))
    for response in (synced, fetched):
        assert (ids(response), response.recordsFiltered) == (exact(FAR_ROWS, QUERY, 3), 3)


@ON_PGVECTOR
async def test_a_child_draw_shorter_than_max_exact_rows_is_a_short_answer_that_raises_with_both_scans_off(
    session: Session, async_session: AsyncSession
):
    """PRD-D26, PRD-C21: above `max_exact_rows` (six `crimson` children over a bound of 3, `top_k` 3), with an HNSW
    index on the child's column forced and both iterative scans off, the child draw comes back with fewer than
    `max_exact_rows` child rows (asserted), and that is PRD-C21's short answer: `SchemaError` from `fetch_sync` and
    `fetch` naming the setting. Catches every short child draw taken for one that the bound capped, which keeps a page
    the index's settings cut short."""
    children_loaded(session, ONE_CHILD_PARENTS, ONE_CHILD_CHUNKS, index=True)
    params = request(*ITEM_NAMES, column_search={'team': {'value': 'crimson'}})
    settings = {**SCAN_OFF, 'ivfflat.iterative_scan': 'off'}
    rebuilt_until(
        session,
        'dtb_test_vec_chunks_embedding',
        lambda: session.execute(CHUNKS_DRAW, {'team': 'crimson', 'q': vector_literal(QUERY), 'k': 3}).scalars().all(),
        lambda missed: len(missed) < 3,
        settings,
    )
    table = by_children(top_k=3, max_exact_rows=3)
    await set_locally_async(async_session, settings)
    synced = raised(lambda: table.fetch_sync(params, session, **nearest(QUERY)))
    fetched = await raised_async(lambda: table.fetch(params, async_session, **nearest(QUERY)))
    for error in (synced, fetched):
        assert isinstance(error, SchemaError), repr(error)
        assert 'hnsw.iterative_scan: off' in str(error), error


#: Parents 1 and 2 with many child rows each near the query `[1, 0, 0]`, parents 3 to 10 with one farther child each:
#: the nearest child rows, as many as parent 1 or 2 has, belong to those two alone
CAPPED_PARENTS = [parent(key, 'crimson') for key in range(1, 11)]


def capped_chunks(near: int) -> list[dict[str, Any]]:
    """The child rows of `CAPPED_PARENTS`: ``near`` each of parents 1 and 2, one each of the others."""
    return [
        *(chunk(1_000 + step, 1, [near, step, 0]) for step in range(near)),
        *(chunk(2_000 + step, 2, [near, -step - 1, 0]) for step in range(near)),
        *(chunk(3_000 + key, key, [1, 2, 0]) for key in range(3, 11)),
    ]


@ON_PGVECTOR
@pytest.mark.parametrize(('near', 'bound'), [(20, 10), (200, 300)], ids=['10 child rows', '300 child rows'])
async def test_a_child_draw_of_max_exact_rows_that_holds_fewer_than_top_k_parents_keeps_them_and_says_capped(
    session: Session, async_session: AsyncSession, caplog: pytest.LogCaptureFixture, near: int, bound: int
):
    """PRD-D26, PRD-C21: above `max_exact_rows` (48 child rows over a bound of 10, or 408 over one of 300, `top_k` 5),
    the one draw of `max_exact_rows` child rows holds parents 1 and 2 alone; with both iterative scans off, through `fetch_sync` and `fetch`, the two are kept
    nearest first, `recordsFiltered` 2, and one WARNING `datatables_nearest_rows_short` each gives `cause` `capped`,
    `drawn` the bound, `top_k` 5, `rows` 2, the vector field and the bound. Catches a second draw to fill `top_k` (parents 3 to
    10 come in), a draw of `top_k` child rows, a capped draw read as a short answer (with the scans off it raises), and
    a warning missing, repeated or without its cause or counts."""
    children_loaded(session, CAPPED_PARENTS, capped_chunks(near))
    table = by_children(top_k=5, max_exact_rows=bound)
    params = request(*ITEM_NAMES)
    set_locally(session, BOTH_OFF)
    await set_locally_async(async_session, BOTH_OFF)
    caplog.set_level(logging.DEBUG, logger='datatables_backend')
    responses = [
        table.fetch_sync(params, session, **nearest(FAMILY_QUERY)),
        await table.fetch(params, async_session, **nearest(FAMILY_QUERY)),
    ]
    for response in responses:
        assert (ids(response), response.recordsTotal, response.recordsFiltered) == ([1, 2], 10, 2)
    told = short_answers(caplog)
    capped = {'cause': 'capped', 'drawn': bound, 'top_k': 5, 'rows': 2, 'vector_field': 'embedding'}
    capped['max_exact_rows'] = bound
    assert len(told) == 2, told
    assert all(capped.items() <= each.items() for each in told), told


@ON_PGVECTOR
async def test_a_child_draw_that_finds_no_row_says_none_was_drawn(
    session: Session, async_session: AsyncSession, caplog: pytest.LogCaptureFixture
):
    """PRD-D26, PRD-C21: above `max_exact_rows` on child rows that all hold the zero vector, which an index under
    cosine does not hold, the draw through it finds nothing: the answer is empty and the WARNING
    `datatables_nearest_rows_short` gives `drawn` 0 and `rows` 0. Catches child rows reported as drawn where none
    was."""
    children_loaded(session, CAPPED_PARENTS, [chunk(key, key, [0, 0, 0]) for key in range(1, 11)], index=True)
    table = by_children(top_k=3, max_exact_rows=3)
    params = request(*ITEM_NAMES)
    set_locally(session, SCAN_CUT)
    await set_locally_async(async_session, SCAN_CUT)
    caplog.set_level(logging.DEBUG, logger='datatables_backend')
    responses = [
        table.fetch_sync(params, session, **nearest(FAMILY_QUERY)),
        await table.fetch(params, async_session, **nearest(FAMILY_QUERY)),
    ]
    for response in responses:
        assert (response.error, ids(response), response.recordsFiltered) == (None, [], 0)
    told = short_answers(caplog)
    assert [(each['cause'], each['drawn'], each['rows']) for each in told] == [('short', 0, 0)] * 2, told


@ON_PGVECTOR
async def test_a_child_draw_of_max_exact_rows_without_a_usable_vector_says_capped_and_how_many_it_drew(
    session: Session, async_session: AsyncSession, caplog: pytest.LogCaptureFixture
):
    """PRD-D26, PRD-C21, #731: above `max_exact_rows` (ten child rows over a bound of 3) on child rows that all hold
    the zero vector and have no index, so the draw sorts the table and takes 3 child rows whose cosine distance is
    NaN; with both iterative scans off, through `fetch_sync` and `fetch`, the answer is empty and one WARNING
    `datatables_nearest_rows_short` each gives `cause` `capped`, `drawn` 3 and `rows` 0. Catches the child rows drawn
    counted by the rows they rank, which reads this draw as an index scan that stopped early and raises over pgvector's
    settings, which have no part in it."""
    children_loaded(session, CAPPED_PARENTS, [chunk(key, key, [0, 0, 0]) for key in range(1, 11)])
    table = by_children(top_k=3, max_exact_rows=3)
    params = request(*ITEM_NAMES)
    set_locally(session, BOTH_OFF)
    await set_locally_async(async_session, BOTH_OFF)
    caplog.set_level(logging.DEBUG, logger='datatables_backend')
    responses = [
        table.fetch_sync(params, session, **nearest(FAMILY_QUERY)),
        await table.fetch(params, async_session, **nearest(FAMILY_QUERY)),
    ]
    for response in responses:
        assert (response.error, ids(response), response.recordsFiltered) == (None, [], 0)
    told = short_answers(caplog)
    assert [(each['cause'], each['drawn'], each['rows']) for each in told] == [('capped', 3, 0)] * 2, told


# -- the distance and the nearest child's columns as row fields (#602) ------------------------------------------------

#: `FAMILY_CHUNKS` with a text each, and two more: a zero vector of parent 3 (NaN under cosine) under a lower key than
#: its nearest chunk, and a chunk of parent 7 at its nearest's vector under a lower key, so it is the one shown
NOTED_FAMILY = [
    *({**each, 'body': f'chunk {each["id"]}'} for each in FAMILY_CHUNKS),
    {'id': 29, 'parent_id': 3, 'body': 'chunk 29', 'embedding': [0, 0, 0]},
    {'id': 12, 'parent_id': 7, 'body': 'chunk 12', 'embedding': [1, 1, 0]},
]
#: Own vectors of `items` for the same test: a tie at 0 under cosine (1 and 2), the zero vector (5) and NULL (7)
OWN_VECTORS = {
    1: [1, 0, 0],
    2: [2, 0, 0],
    3: [-1, 0, 0],
    4: [0, 1, 0],
    5: [0, 0, 0],
    6: [1, 1, 0],
    7: None,
    8: [1, 3, 0],
}


def noted_loaded(
    session: Session, parent_rows: list[dict[str, Any]], chunk_rows: list[dict[str, Any]], *, index: bool = False
) -> None:
    """`parents` and `noted_chunks` created and loaded, with `CHUNKS_INDEX` where asked, and committed (#602)."""
    pgvector_installed(session)
    parents.create(session.connection())
    noted_chunks.create(session.connection())
    session.execute(parents.insert(), parent_rows)
    session.execute(noted_chunks.insert(), chunk_rows)
    if index:
        session.execute(CHUNKS_INDEX)
    session.commit()


def nearest_noted(
    chunk_rows: list[dict[str, Any]], distance: Distance, query: list[int]
) -> dict[int, tuple[float, int]]:
    """Each parent's least distance among its chunks with a usable vector, and that chunk's key, a tie by the key
    (#602): what a row shows."""
    best: dict[int, tuple[float, int]] = {}
    for each in chunk_rows:
        gap = None if each['embedding'] is None else pgvector_distance(distance, each['embedding'], query)
        owner = each['parent_id']
        if gap is not None and (owner not in best or (gap, each['id']) < best[owner]):
            best[owner] = (gap, each['id'])
    return best


#: A setup of the test below: the table built over the rows it loads, the fields #602 adds that it shows, and each
#: row's distance followed by the rest of what it shows, by the row's key
type Distanced = tuple[SQLTable, tuple[str, ...], dict[int, tuple[Any, ...]]]


def own_distances(session: Session, distance: Distance) -> Distanced:
    """`items` with `OWN_VECTORS`, declaring the distance column: each row with a distance shows it."""
    loaded(session, [item(key, 'crimson', vector) for key, vector in OWN_VECTORS.items()])
    gaps = {key: pgvector_distance(distance, vector, FAMILY_QUERY) for key, vector in OWN_VECTORS.items() if vector}
    rows = {key: (gap,) for key, gap in gaps.items() if gap is not None}
    return searching(distance=distance, top_k=10, distance_column=DISTANCE), (DISTANCE,), rows


def child_distances(session: Session, distance: Distance) -> Distanced:
    """`parents` over `NOTED_FAMILY`, declaring the distance column and `CHUNK_TEXT`: each row with a usable chunk
    shows its distance and that chunk's text."""
    noted_loaded(session, FAMILY_PARENTS, NOTED_FAMILY)
    rows = {
        key: (gap, f'chunk {chunk}')
        for key, (gap, chunk) in nearest_noted(NOTED_FAMILY, distance, FAMILY_QUERY).items()
    }
    table = noted_by(CHUNK_TEXT, distance=distance, top_k=10, distance_column=DISTANCE)
    return table, (DISTANCE, 'chunk_text'), rows


@ON_PGVECTOR
@pytest.mark.parametrize('distance', ['cosine', 'l2', 'inner_product'])
@pytest.mark.parametrize(
    'setup', [pytest.param(own_distances, id='own column'), pytest.param(child_distances, id='child vectors')]
)
async def test_each_row_carries_pgvectors_distance_and_its_nearest_usable_childs_columns_under_every_order_and_page(
    session: Session, async_session: AsyncSession, setup: Callable[[Session, Distance], Distanced], distance: Distance
):
    """#602, PRD-D25, PRD-D26: with a query vector and `distance_column`, each row of `fetch_sync` and `fetch` carries
    its distance as the declared distance defines it (pgvector's `<=>`, `<->`, and `<#>`, the negated product), and
    under child vectors the columns of its nearest child with a usable vector, a tie by the child's key (parent 7's
    chunk 12), never a zero vector's whose cosine is NaN (parent 3's chunk 29, the lower key), nearest first, under a
    client's order (the key descending) and on a page from the second row. Catches the distance of another operator or
    sign (inner product not negated), a child shown other than the nearest (the first, the lowest key, the farthest),
    a NaN distance taken for the nearest, a tie broken by the higher key, and the fields of another row of the page."""
    table, fields, rows = setup(session, distance)
    drawn = sorted(rows, key=lambda key: (rows[key][0], key))
    cases = [
        ('nearest first', request(*ITEM_NAMES), drawn),
        ('the key descending', request(*ITEM_NAMES, order=[{'column': 0, 'dir': 'desc'}]), sorted(drawn, reverse=True)),
        ('a page of 2 from the second', request(*ITEM_NAMES, start=1, length=2), drawn[1:3]),
    ]
    for case, params, keys in cases:
        expected = [(key, pytest.approx(rows[key][0], rel=1e-6, abs=1e-6), *rows[key][1:]) for key in keys]
        synced = table.fetch_sync(params, session, **nearest(FAMILY_QUERY))
        fetched = await table.fetch(params, async_session, **nearest(FAMILY_QUERY))
        for response in (synced, fetched):
            assert [(row['id'], *(row[name] for name in fields)) for row in response.data] == expected, case


#: Five parents with thirty chunks each, `[10, step, parent]`: the nearer to `FAMILY_QUERY` the lower the step, so each
#: parent's nearest is its step 0, under its highest key
CROWDED_PARENTS = [parent(key, 'crimson') for key in range(1, 6)]
CROWDED_CHUNKS = [
    {'id': key * 100 + 29 - step, 'parent_id': key, 'body': f'{key}: step {step}', 'embedding': [10, step, key]}
    for key in range(1, 6)
    for step in range(30)
]
#: Each parent's nearest chunk as an HNSW index serves a query of one parent's chunks under the forced settings
WINNERS_BY_INDEX = text(
    'SELECT p.id, (SELECT c.body FROM dtb_test_vec_chunks AS c WHERE c.parent_id = p.id '
    'ORDER BY c.embedding <=> CAST(:q AS vector) LIMIT 1) FROM dtb_test_vec_items AS p ORDER BY p.id'
)


@ON_PGVECTOR
async def test_the_nearest_child_shown_is_the_true_nearest_though_an_index_on_the_childs_vectors_is_forced(
    session: Session, async_session: AsyncSession
):
    """#602, PRD-D26, PRD-C21: with an HNSW index on the child's vector column, forced on the transaction with its
    iterative scan off, and thirty chunks per parent, each row of `fetch_sync` and `fetch` shows its true nearest chunk
    (step 0) and its distance, though a query of each parent's nearest chunk that the index serves finds another or
    none (asserted first, so the test bites). Catches the nearest child picked by a query the index serves and filters
    afterwards, which shows another chunk, or none, for most rows."""
    noted_loaded(session, CROWDED_PARENTS, CROWDED_CHUNKS, index=True)
    truth = [(key, f'{key}: step 0') for key in range(1, 6)]
    rebuilt_until(
        session,
        'dtb_test_vec_chunks_embedding',
        lambda: session.execute(WINNERS_BY_INDEX, {'q': vector_literal(FAMILY_QUERY)}).all(),
        lambda by_index: [tuple(each) for each in by_index] != truth,
        SCAN_OFF,
    )
    table = noted_by(CHUNK_TEXT, top_k=5, distance_column=DISTANCE)
    params = request(*ITEM_NAMES)
    synced = table.fetch_sync(params, session, **nearest(FAMILY_QUERY))
    await set_locally_async(async_session, SCAN_OFF)
    fetched = await table.fetch(params, async_session, **nearest(FAMILY_QUERY))
    expected = [
        (key, pytest.approx(pgvector_distance('cosine', [10, 0, key], FAMILY_QUERY), rel=1e-6, abs=1e-6), body)
        for key, body in truth
    ]
    for response in (synced, fetched):
        assert [(row['id'], row[DISTANCE], row['chunk_text']) for row in response.data] == expected


def parent_at_position(text: Any) -> tuple[Any, Any]:
    """`at_position` over `parents`' label."""
    position = func.strpos(parents.c.label, text, type_=Integer)
    return position > 0, -position


@ON_PGVECTOR
@pytest.mark.parametrize('shape', ['own column', 'child vectors'])
async def test_a_row_the_text_half_alone_finds_with_only_a_zero_vector_carries_none_not_nan_on_postgresql(
    session: Session, async_session: AsyncSession, shape: str
):
    """#602, PRD-F50: under cosine, a query text beside the query vector finds `kiwi`, whose only vectors are the zero
    vector (NaN under cosine) and NULL, by its text alone, and the vector finds `fig`: the rows are `fig`, then `kiwi`
    (a tie by the nearest place), through `fetch_sync` and `fetch`; `fig` carries its distance (and its chunk), and
    `kiwi` None in `response.data` itself for the distance and, under child vectors, for the chunk's columns. Catches
    PostgreSQL's NaN passed on as the distance (which `to_dict` alone would hide), and the zero vector's chunk shown as
    the nearest because its NaN was the only distance the row had."""
    labelled = [{'id': 1, 'label': 'kiwi', 'team': 'red'}, {'id': 2, 'label': 'fig', 'team': 'red'}]
    gap = pytest.approx(pgvector_distance('cosine', [2, 1, 0], FAMILY_QUERY), rel=1e-6, abs=1e-6)
    if shape == 'own column':
        loaded(
            session, [{**labelled[0], 'active': True, 'v': [0, 0, 0]}, {**labelled[1], 'active': True, 'v': [2, 1, 0]}]
        )
        table = SQLTable(
            items,
            ITEM_COLUMNS,
            vector_search=VectorSearch('v', 3, top_k=3, distance_column=DISTANCE),
            full_text_search=FullTextSearch(at_position),
        )
        expected: list[tuple[Any, ...]] = [(2, gap), (1, None)]
        fields: tuple[str, ...] = ('id', DISTANCE)
    else:
        noted_loaded(
            session,
            labelled,
            [
                {'id': 11, 'parent_id': 1, 'body': 'zero', 'embedding': [0, 0, 0]},
                {'id': 12, 'parent_id': 1, 'body': 'none', 'embedding': None},
                {'id': 21, 'parent_id': 2, 'body': 'near', 'embedding': [2, 1, 0]},
            ],
        )
        table = noted_by(
            CHUNK_TEXT, top_k=3, distance_column=DISTANCE, full_text_search=FullTextSearch(parent_at_position)
        )
        expected = [(2, gap, 'near'), (1, None, None)]
        fields = ('id', DISTANCE, 'chunk_text')
    params = request(*ITEM_NAMES)
    synced = table.fetch_sync(params, session, **nearest(FAMILY_QUERY), **fused_text('kiwi'))
    fetched = await table.fetch(params, async_session, **nearest(FAMILY_QUERY), **fused_text('kiwi'))
    for response in (synced, fetched):
        assert [tuple(row[name] for name in fields) for row in response.data] == expected


def child_created(session: Session, vector_type: str, index: bool) -> None:
    """`chunks` created as the database holds it, committed: its vector column `embedding` of ``vector_type``, with an
    HNSW index under cosine where asked. Its `id`, the parent's key's name, is not unique, which child rows need not
    have."""
    session.execute(text(f'CREATE TABLE dtb_test_vec_chunks (id integer, parent_id integer, embedding {vector_type})'))
    if index:
        session.execute(CHUNKS_INDEX)
    session.commit()


@ON_PGVECTOR
@pytest.mark.parametrize(
    ('held', 'outcome'),
    [
        pytest.param(
            (None, 'vector(3)', True), ('returns True',), id='a fitting child beside a parent without the column'
        ),
        pytest.param(('vector(3)', 'vector(5)', True), ('raises', 'vector(5)'), id='a child of other dimensions'),
        pytest.param(
            ('vector(3)', 'vector(3)', False), ('warns', 'no index', 'embedding'), id='a child without an index'
        ),
    ],
)
async def test_the_declaration_check_reads_the_vector_column_and_its_index_in_the_childs_table(
    session: Session,
    async_session: AsyncSession,
    caplog: pytest.LogCaptureFixture,
    held: tuple[str | None, str, bool],
    outcome: tuple[str, ...],
):
    """PRD-D26, PRD-D25: under child vectors, `check_vector_search_sync` and `check_vector_search` look the vector
    column and its index up in the child's table (``held``: the parent's vector column, the child's, and whether the
    child's has an HNSW index): a fitting child beside a parent without the column returns True with no WARNING;
    beside a parent whose own `embedding vector(3)` has a fitting index, a child column of 5 dimensions is a
    `SchemaError` naming `vector(5)`, and a child column without an index one WARNING of no index naming the column,
    returning False. Catches the parent's table checked in place of the child's (the parent's column missing, or
    fitting where the child's does not), and the parent's key looked for in the child's table (#724)."""
    kind, *named = outcome
    parent_vector, child_vector, child_index = held
    created(session, parent_vector, None if parent_vector is None else COSINE_HNSW)
    child_created(session, child_vector, child_index)
    table = SQLTable(declared, ITEM_COLUMNS, vector_search=VectorSearch('embedding', 3), child_vectors=child_vectors())
    caplog.set_level(logging.DEBUG, logger='datatables_backend')
    set_locally(session, HNSW_ON)
    synced = checked_sync(table, session, caplog)
    await set_locally_async(async_session, HNSW_ON)
    fetched = await checked_async(table, async_session, caplog)
    for checked in (synced, fetched):
        if kind == 'raises':
            assert isinstance(checked.error, SchemaError), checked
            assert [each for each in named if each not in str(checked.error)] == [], str(checked.error)
        elif kind == 'warns':
            assert (checked.returned, checked.error, len(checked.warnings)) == (False, None, 1), checked
            assert [each for each in named if each not in checked.warnings[0]] == [], checked.warnings
        else:
            assert (checked.returned, checked.error, checked.warnings) == (True, None, ()), checked


# -- docs/usage.md's route of a search by meaning, as written --------------------------------------------------------

USAGE = (Path(__file__).parents[1] / 'docs' / 'usage.md').read_text()
VECTOR_SECTION = USAGE.split('## Rows found by meaning: the table runs the search\n', 1)[1].split('\n## ', 1)[0]
#: The section's second block, the route; its first is the declaration, which the fixture writes for 3 dimensions
VECTOR_ROUTE = re.findall(r'```python\n(.*?)```', VECTOR_SECTION, re.DOTALL)[1]


@pytest.fixture
def vector_route(session: Session) -> Iterator[Callable[..., tuple[dict[str, Any], list[str]]]]:
    """docs/usage.md's route of a search by meaning as written, behind FastAPI on the leg's async driver, for tenant 1,
    over `dtb_test_vec_items` holding five documents: tenant 1's `1`, `3` and `2` from nearest to farthest from the
    stand-in model's vector `[1, 0, 0]`, its `5` without a vector, and tenant 2's `4` on that vector itself. The model
    answers that vector whatever the text, and keeps each text it is called with."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    pgvector_installed(session)
    documents_table = Table(
        'dtb_test_vec_items',
        MetaData(),
        SQLColumn('id', Integer, primary_key=True, autoincrement=False),
        SQLColumn('tenant_id', Integer),
        SQLColumn('title', String(20)),
        SQLColumn('embedding', Vector(3)),
    )
    documents_table.create(session.connection())
    vectors = {1: [1, 0, 0], 2: [0, 1, 0], 3: [9, 1, 0], 4: [1, 0, 0], 5: None}
    session.execute(
        documents_table.insert(),
        [
            {'id': key, 'tenant_id': 2 if key == 4 else 1, 'title': f'document {key}', 'embedding': vector}
            for key, vector in vectors.items()
        ],
    )
    session.commit()
    engine = create_async_engine(SQL_URLS[1], poolclass=NullPool) if SQL_URLS[1] else pytest.skip('no async driver')
    calls: list[str] = []

    async def embed(text: str) -> list[float]:
        calls.append(text)
        return [1.0, 0.0, 0.0]

    async def get_session() -> AsyncIterator[AsyncSession]:
        async with AsyncSession(engine) as async_session:
            yield async_session

    scope: dict[str, Any] = {
        '__name__': 'routes',
        'app': FastAPI(),
        'get_session': get_session,
        'current_tenant': lambda: 1,
        'documents_table': documents_table,
        'documents': SQLTable(
            documents_table, [Column('id'), Column('title')], vector_search=VectorSearch('embedding', 3)
        ),
        'embed': embed,
    }
    exec(compile(VECTOR_ROUTE, 'docs/usage.md', 'exec'), scope)  # noqa: S102
    columns = [{'data': name, 'searchable': True, 'orderable': True} for name in ('id', 'title')]
    with TestClient(scope['app']) as client:
        yield lambda **body: (
            client.post(
                '/documents/table', json={'draw': 1, 'start': 0, 'length': 10, 'columns': columns, **body}
            ).json(),
            calls,
        )


@ON_PGVECTOR
def test_the_usage_route_answers_the_tenants_nearest_rows_nearest_first_and_the_text_is_not_matched(
    vector_route: Callable[..., tuple[dict[str, Any], list[str]]],
):
    """PRD-F49, PRD-O10: docs/usage.md's route as written. With no order the rows are tenant 1's rows with a vector,
    nearest first, though no title holds the text; the other tenant's row on the query vector itself and the row
    without a vector are left out; the total is the tenant's. Catches a recipe that leaves the text to be matched too
    (no row), drops the scope (`4` first), or passes no query vector (`5` too, in key order)."""
    answer, calls = vector_route(search={'value': 'quarterly figures'}, order=[])
    assert [row['id'] for row in answer['data']] == [1, 3, 2], answer
    assert (answer['recordsTotal'], answer['recordsFiltered']) == (4, 3)
    assert calls == ['quarterly figures']


@ON_PGVECTOR
def test_the_usage_route_embeds_no_text_without_a_word_or_past_the_bound(
    vector_route: Callable[..., tuple[dict[str, Any], list[str]]],
):
    """The recipe's bound: a search without a word is the tenant's table as it is, and a text past 255 characters is
    refused with `value_too_long` by `fetch`, each with no call of the model. Catches a recipe that embeds any text a
    client sends."""
    answer, calls = vector_route(search={'value': '  '})
    assert [row['id'] for row in answer['data']] == [1, 2, 3, 5], answer
    answer, calls = vector_route(search={'value': 'x' * 256})
    assert answer['errorCode'] == 'value_too_long', answer
    assert calls == []


# -- DjangoTable's declaration check (PRD-D25, #587) ---------------------------------------------------------------


def django_scans_set(settings: dict[str, str]) -> None:
    """``settings`` for the session of Django's connection of alias `reference` in the calling thread: they end with
    the connection, which `django_checked` closes."""
    from django.db import connections

    with connections['reference'].cursor() as cursor:
        for name, value in settings.items():
            cursor.execute('SELECT set_config(%s, %s, false)', [name, value])


async def django_checked(
    built: Callable[[], tuple[Any, Any]], caplog: pytest.LogCaptureFixture, settings: dict[str, str]
) -> tuple[Checked, Checked]:
    """DjangoTable's `check_vector_search_sync` and `check_vector_search` of the table and the QuerySet ``built``
    returns, each with the WARNINGs it logged alone. Both run in the thread `sync_to_async` runs Django's ORM in, with
    ``settings`` on its connection of `reference`: the sync check called there, the async one by running the sync one
    there, as `fetch` does. That thread's connections are closed at the end, and the settings with them."""
    from asgiref.sync import sync_to_async
    from django.db import connections

    def synced(table: Any, queryset: Any) -> Checked:
        django_scans_set(settings)
        caplog.clear()
        try:
            returned = table.check_vector_search_sync(queryset)
        except Exception as error:  # the outcome, asserted by the caller
            return Checked(None, error, warnings_logged(caplog))
        return Checked(returned, None, warnings_logged(caplog))

    try:
        table, queryset = await sync_to_async(built)()
        sync_outcome = await sync_to_async(synced)(table, queryset)
        caplog.clear()
        try:
            returned = await table.check_vector_search(queryset)
        except Exception as error:  # the outcome, asserted by the caller
            async_outcome = Checked(None, error, warnings_logged(caplog))
        else:
            async_outcome = Checked(returned, None, warnings_logged(caplog))
    finally:
        await sync_to_async(connections.close_all)()
    return sync_outcome, async_outcome


def by_db_column() -> tuple[Any, Any]:
    """DjangoTable over `VecColumnItem`, declaring its field `meaning` (the column `embedding`) of 3 dimensions, and
    the model's rows on Django's alias `reference`."""
    from datatables_backend.django import DjangoTable
    from tests.djangoapp.models import VecColumnItem

    table = DjangoTable(VecColumnItem, ITEM_COLUMNS, vector_search=VectorSearch('meaning', 3))
    return table, VecColumnItem.objects.using('reference').all()


@ON_PGVECTOR
@pytest.mark.parametrize(
    ('vector_type', 'expected'),
    [
        # what the check returned, the type of what it raised, its WARNINGs, and whether its error names the type
        pytest.param('vector(3)', (True, type(None), (), False), id='a fitting column'),
        pytest.param('vector(5)', (None, SchemaError, (), True), id='a vector of other dimensions'),
    ],
)
async def test_djangotables_check_reads_the_models_own_field_under_its_database_column(
    session: Session,
    caplog: pytest.LogCaptureFixture,
    django_configured: None,
    vector_type: str,
    expected: tuple[object, type, tuple[str, ...], bool],
):
    """PRD-D25: DjangoTable over `VecColumnItem`, whose field `meaning` reads the column `embedding` (`db_column`),
    declaring `vector_search` on `meaning` of 3 dimensions, over a column with an HNSW index under cosine and
    `hnsw.iterative_scan` on, checks the column in the model's table on the QuerySet's database (Django's alias
    `reference`): over `vector(3)`, `check_vector_search_sync` and `check_vector_search` return True and log no
    WARNING; over `vector(5)`, each raises `SchemaError` naming the type the database has. Catches DjangoTable without
    the check (`AttributeError`), the check run on DjangoTable's own select (whose source is no Table: a WARNING and
    False for a table that fits), the field's name looked up for its column (no column `meaning`), a field of the
    model taken as fitting without reading its column, and, on the pgvector 0.8 leg, whose scans are off by default,
    the check run on `default`'s connection, which has no setting."""
    precondition(DJANGO_ON_POSTGRESQL, "Django's alias `reference` is not the leg's PostgreSQL database")
    created(session, vector_type, COSINE_HNSW)
    caplog.set_level(logging.DEBUG, logger='datatables_backend')
    for outcome in await django_checked(by_db_column, caplog, HNSW_ON):
        named = vector_type in str(outcome.error)
        assert (outcome.returned, type(outcome.error), outcome.warnings, named) == expected, outcome


def by_annotation() -> tuple[Any, Any]:
    """DjangoTable over `VecColumnItem`, declaring the annotation `emb` (`F('meaning')`) of 3 dimensions."""
    from django.db.models import F

    from datatables_backend.django import DjangoTable
    from tests.djangoapp.models import VecColumnItem

    table = DjangoTable(
        # `F` is no `Expression` subclass in Django, though `annotate` takes it, as `annotations` does
        VecColumnItem,
        ITEM_COLUMNS,
        annotations={'emb': cast('Any', F('meaning'))},
        vector_search=VectorSearch('emb', 3),
    )
    return table, VecColumnItem.objects.using('reference').all()


def by_forward_path() -> tuple[Any, Any]:
    """DjangoTable over `VecLink`, declaring the forward path `item__meaning` of 3 dimensions."""
    from datatables_backend.django import DjangoTable
    from tests.djangoapp.models import VecLink

    table = DjangoTable(VecLink, [Column('id')], vector_search=VectorSearch('item__meaning', 3))
    return table, VecLink.objects.using('reference').all()


def by_quoted_table() -> tuple[Any, Any]:
    """DjangoTable over `VecQuotedItem`, declaring its field `meaning` of 3 dimensions."""
    from datatables_backend.django import DjangoTable
    from tests.djangoapp.models import VecQuotedItem

    table = DjangoTable(VecQuotedItem, [Column('id')], vector_search=VectorSearch('meaning', 3))
    return table, VecQuotedItem.objects.using('reference').all()


@ON_PGVECTOR
@pytest.mark.parametrize(
    'built',
    [
        pytest.param(by_annotation, id='an annotation'),
        pytest.param(by_forward_path, id='a forward path'),
        pytest.param(by_quoted_table, id='a quoted db_table'),
    ],
)
async def test_djangotables_check_of_a_field_no_table_name_holds_warns_that_it_is_not_checked(
    session: Session, caplog: pytest.LogCaptureFixture, django_configured: None, built: Callable[[], tuple[Any, Any]]
):
    """PRD-D25: DjangoTable declaring `vector_search` on an annotation (`emb`, `F('meaning')`), a forward path
    (`VecLink`'s `item__meaning`) or a field of a model whose `db_table` is quoted already (`VecQuotedItem`, Django's
    way to name a schema), over a `vector(3)` column with an HNSW index under cosine and `hnsw.iterative_scan`
    on, which would fit: `check_vector_search_sync` and `check_vector_search` log one WARNING that the column's type
    and index are not checked and return False, without raising. Catches DjangoTable without the check
    (`AttributeError`), the declared name taken for a field of the model (Django's `FieldDoesNotExist`, or no column
    `emb` or `meaning` in the model's table), and a path's far field checked in its own table or an annotation's field
    behind it (True, though the check does not cover what the draw reads), a quoted `db_table` quoted once more as one
    name (a `SchemaError` that the table has no such column, though requests are answered), and the async form run
    outside `sync_to_async`'s thread (Django's `SynchronousOnlyOperation`, or a connection without the settings)."""
    precondition(DJANGO_ON_POSTGRESQL, "Django's alias `reference` is not the leg's PostgreSQL database")
    created(session, 'vector(3)', COSINE_HNSW)
    session.execute(text('CREATE TABLE dtb_test_vec_keys (id integer PRIMARY KEY, item_id integer)'))
    session.commit()
    caplog.set_level(logging.DEBUG, logger='datatables_backend')
    for outcome in await django_checked(built, caplog, HNSW_ON):
        assert (outcome.returned, outcome.error, len(outcome.warnings)) == (False, None, 1), outcome
        assert 'not checked' in outcome.warnings[0], outcome.warnings


# -- DjangoTable's child vectors: a vector path across a reverse foreign key (PRD-D26, #600) -------------------------
#
# `VecDocument` reads `parents` and `VecChunk` reads `chunks`, each field under a column of another name, so the data
# and the answers of SQLTable's child vectors above hold for DjangoTable over the path `chunks__meaning`.


def by_chunks(**options: Any) -> Any:
    """DjangoTable over `VecDocument`, its vector field the path `chunks__meaning` of 3 dimensions, with ``options``."""
    from datatables_backend.django import DjangoTable
    from tests.djangoapp.models import VecDocument

    return DjangoTable(VecDocument, ITEM_COLUMNS, vector_search=VectorSearch('chunks__meaning', 3, **options))


@ON_PGVECTOR
async def test_djangotable_ranks_each_row_once_by_its_nearest_child_of_the_querysets_rows_as_sqltable_does(
    session: Session, django_configured: None
):
    """PRD-D26, PRD-F49, PRD-O10: DjangoTable over `VecDocument` with the path `chunks__meaning`, on Django's alias
    `reference`, answers `FAMILY_CHUNKS` through `fetch_sync` and `fetch` as SQLTable's `ChildVectors(chunks,
    'parent_id')` does, the QuerySet leaving out document 2 as SQLTable's scope does: the `crimson` documents ranked by
    their nearest chunk, each once, ties by the document's key (3 before 6, whose nearest chunk has the lower key),
    document 4 (no chunk) and 5 (a NULL and a zero vector) left out, `recordsFiltered` 4 and `recordsTotal` the
    QuerySet's 7. Catches the path read as a column (`F('chunks__meaning')`: a document repeated per chunk, or the
    draw among the repeats), a document ranked by another chunk than its nearest, a tie broken by the chunk's key, a
    document without a usable vector joined in, the QuerySet's filter or the column search applied to the chunks or
    dropped, chunks counted in a total, the child's column taken by the field's name (`meaning`) or the foreign key's
    `attname` (`document_id`), and `fetch` not passing the vector on. Both tables name a distance column (#602), and
    each document carries its nearest chunk's cosine distance: catches `distance_column` lost on DjangoTable's way to
    the child vectors it reads from the path."""
    from asgiref.sync import sync_to_async
    from django.db import connections

    from tests.djangoapp.models import VecDocument

    precondition(DJANGO_ON_POSTGRESQL, "Django's alias `reference` is not the leg's PostgreSQL database")
    children_loaded(session, FAMILY_PARENTS, FAMILY_CHUNKS)
    params = request(*ITEM_NAMES, column_search={'team': {'value': 'crimson'}})
    expected = by_children(top_k=10, distance_column=DISTANCE).fetch_sync(
        params, session, scope=parents.c.id != 2, **nearest(FAMILY_QUERY)
    )
    precondition(ids(expected) == [3, 6, 7, 8], 'SQLTable does not answer the family as its own test states')
    rows = VecDocument.objects.using('reference').exclude(pk=2)
    try:  # Django keeps a connection per thread: the one sync_to_async's thread opens is closed at the end
        table = await sync_to_async(lambda: by_chunks(top_k=10, distance_column=DISTANCE))()
        synced = await sync_to_async(lambda: table.fetch_sync(params, rows, **nearest(FAMILY_QUERY)))()
        fetched = await table.fetch(params, rows, **nearest(FAMILY_QUERY))
    finally:
        await sync_to_async(connections.close_all)()
    # the nearest chunks of 3, 6, 7 and 8: 33, 11, 37 and 39
    reckoned = [
        pgvector_distance('cosine', vector, FAMILY_QUERY) for vector in ([1, 0, 0], [3, 0, 0], [1, 1, 0], [1, 3, 0])
    ]
    for response in (synced, fetched):
        assert (ids(response), response.recordsTotal, response.recordsFiltered) == ([3, 6, 7, 8], 7, 4)
        assert response.model_dump_json() == expected.model_dump_json()
        assert [row[DISTANCE] for row in response.data] == pytest.approx(reckoned, rel=1e-6, abs=1e-6)


@ON_PGVECTOR
def test_djangotables_child_draw_of_max_exact_rows_keeps_the_rows_it_holds_and_says_capped(
    session: Session, django_configured: None, caplog: pytest.LogCaptureFixture
):
    """PRD-D26, PRD-C21: DjangoTable over `VecDocument` with `chunks__meaning`, `top_k` 5 and `max_exact_rows` 10,
    over `CAPPED_CHUNKS` (48 chunks with a vector, of 10 documents, so above the bound), with both iterative scans off
    in a transaction of Django's alias `reference`: the one draw of 10 chunks holds documents 1 and 2 alone, which are
    kept nearest first with `recordsFiltered` 2, and one WARNING `datatables_nearest_rows_short` gives `cause`
    `capped`, `drawn` 10, `top_k` 5, `rows` 2, the bound, and the vector field as the app declared it,
    `chunks__meaning`. Catches `max_exact_rows` counted in documents (10, the exact side: five documents and no
    WARNING), a second draw to fill `top_k`, a capped draw read as a short answer (with the scans off it raises), and
    the WARNING naming the column DjangoTable selects or the child's column in place of the declared path."""
    from django.db import connections
    from django.db import transaction

    from tests.djangoapp.models import VecDocument

    precondition(DJANGO_ON_POSTGRESQL, "Django's alias `reference` is not the leg's PostgreSQL database")
    children_loaded(session, CAPPED_PARENTS, capped_chunks(20))
    table = by_chunks(top_k=5, max_exact_rows=10)
    caplog.set_level(logging.DEBUG, logger='datatables_backend')
    with transaction.atomic(using='reference'), connections['reference'].cursor() as cursor:
        for name, value in BOTH_OFF.items():
            cursor.execute('SELECT set_config(%s, %s, true)', [name, value])
        response = table.fetch_sync(
            request(*ITEM_NAMES), VecDocument.objects.using('reference').all(), **nearest(FAMILY_QUERY)
        )
    assert (ids(response), response.recordsTotal, response.recordsFiltered) == ([1, 2], 10, 2)
    told = short_answers(caplog)
    capped = {
        'cause': 'capped', 'drawn': 10, 'top_k': 5, 'rows': 2, 'vector_field': 'chunks__meaning', 'max_exact_rows': 10
    }  # fmt: skip
    assert len(told) == 1, told
    assert capped.items() <= told[0].items(), told


def by_chunks_checked() -> tuple[Any, Any]:
    """`by_chunks()` and `VecDocument`'s rows on Django's alias `reference`, for `django_checked`."""
    from tests.djangoapp.models import VecDocument

    return by_chunks(), VecDocument.objects.using('reference').all()


@ON_PGVECTOR
@pytest.mark.parametrize(
    ('vector_type', 'expected'),
    [
        # what the check returned, the type of what it raised, its WARNINGs, and whether its error names the type
        pytest.param('vector(3)', (True, type(None), (), False), id="a fitting chunks' column"),
        pytest.param('vector(5)', (None, SchemaError, (), True), id="a chunks' column of other dimensions"),
    ],
)
async def test_djangotables_check_of_a_child_vector_path_reads_the_column_and_index_of_the_chunks_table(
    session: Session,
    caplog: pytest.LogCaptureFixture,
    django_configured: None,
    vector_type: str,
    expected: tuple[object, type, tuple[str, ...], bool],
):
    """PRD-D26, PRD-D25: DjangoTable over `VecDocument` with `chunks__meaning`, beside a documents' table without a
    vector column, over a chunks' column `embedding` with an HNSW index under cosine and `hnsw.iterative_scan` on:
    `check_vector_search_sync` and `check_vector_search` look the column and its index up in `VecChunk`'s table, so
    over `vector(3)` each returns True with no WARNING, and over `vector(5)` each raises `SchemaError` naming the type
    the chunks' table has. Catches the path checked as a forward path is (one WARNING that it is not checked, and
    False, for a child that fits), the documents' table checked (no such column), the field's name `meaning` looked
    up for the column, and a child taken as fitting without reading its column."""
    precondition(DJANGO_ON_POSTGRESQL, "Django's alias `reference` is not the leg's PostgreSQL database")
    created(session, None)
    child_created(session, vector_type, index=True)
    caplog.set_level(logging.DEBUG, logger='datatables_backend')
    for outcome in await django_checked(by_chunks_checked, caplog, HNSW_ON):
        named = vector_type in str(outcome.error)
        assert (outcome.returned, type(outcome.error), outcome.warnings, named) == expected, outcome


# -- DjangoTable's nearest child's columns and filter (#682) ----------------------------------------------------------
#
# `VecChunk`'s `body` and `hidden` over `shown_chunks`: a row shows its nearest visible chunk's text, primary key and
# foreign key, and hidden chunks take no part in the draw.

#: `chunks` with a text and a flag of each child row, as `VecChunk` reads them
shown_chunks = Table(
    'dtb_test_vec_chunks',
    MetaData(),
    SQLColumn('id', Integer, primary_key=True, autoincrement=False),
    SQLColumn('parent_id', Integer),
    SQLColumn('body', String(40)),
    SQLColumn('hidden', Boolean),
    SQLColumn('embedding', Vector(3)),
)
#: The nearest chunk's fields a row shows: its text, its primary key and its foreign key, by `VecChunk`'s fields
CHUNK_FIELDS = [
    Column('chunk_text', field='chunks__body'),
    Column('chunk_id', field='chunks__id'),
    Column('chunk_parent', field='chunks__document'),
]


def shown_loaded(session: Session, parent_rows: list[dict[str, Any]], chunk_rows: list[dict[str, Any]]) -> None:
    """`parents` and `shown_chunks` created and loaded, and committed (#682)."""
    pgvector_installed(session)
    parents.create(session.connection())
    shown_chunks.create(session.connection())
    session.execute(parents.insert(), parent_rows)
    session.execute(shown_chunks.insert(), chunk_rows)
    session.commit()


def shown_chunk(key: int, parent_key: int, body: str, vector: Sequence[float] | None, *, hidden: bool = False) -> Any:
    return {'id': key, 'parent_id': parent_key, 'body': body, 'hidden': hidden, 'embedding': vector}


def by_shown_chunks(*, top_k: int, distance: Distance = 'cosine', **keywords: Any) -> Any:
    """DjangoTable over `VecDocument` with `chunks__meaning` of 3 dimensions, ``top_k``, ``distance`` and the distance
    column `DISTANCE`, and ``keywords`` (#682's `nearest_child_columns` and `nearest_child_filter`, `full_text_search`),
    which go in through a mapping."""
    from datatables_backend.django import DjangoTable
    from tests.djangoapp.models import VecDocument

    declaration = VectorSearch('chunks__meaning', 3, top_k=top_k, distance=distance, distance_column=DISTANCE)
    return DjangoTable(VecDocument, ITEM_COLUMNS, vector_search=declaration, **keywords)


async def django_answers(table: Any, params: DTParams, **options: Any) -> list[Any]:
    """``table``'s answers through `fetch_sync` and `fetch` to ``params`` and ``options`` over `VecDocument`'s rows on
    Django's alias `reference`, each in the thread `sync_to_async` runs Django's ORM in, whose connections are closed
    at the end."""
    from asgiref.sync import sync_to_async
    from django.db import connections

    from tests.djangoapp.models import VecDocument

    rows = VecDocument.objects.using('reference').all()
    try:  # Django keeps a connection per thread: the one sync_to_async's thread opens is closed at the end
        synced = await sync_to_async(lambda: table.fetch_sync(params, rows, **options))()
        fetched = await table.fetch(params, rows, **options)
    finally:
        await sync_to_async(connections.close_all)()
    return [synced, fetched]


async def sync_to_async_built(build: Callable[[], Any]) -> Any:
    """The table ``build`` makes, built in the thread `sync_to_async` runs Django's ORM in, as the tests above build
    theirs."""
    from asgiref.sync import sync_to_async

    return await sync_to_async(build)()


#: Documents around `FAMILY_QUERY`, each chunk's cosine distance in its comment; a hidden chunk is marked
SHOWN_CHUNKS = [
    shown_chunk(30, 1, 'one near', [1, 0, 0]),  # 0
    shown_chunk(32, 3, 'three far', [-1, 0, 0]),  # 2
    shown_chunk(33, 3, 'three near', [1, 0, 0]),  # 0: 3's nearest
    shown_chunk(29, 3, 'three zero', [0, 0, 0]),  # NaN, under a lower key than 3's nearest
    # document 2 has no chunk
    shown_chunk(41, 4, 'four hidden', [1, 0, 0], hidden=True),  # 0, hidden: 4's only chunk with a vector
    shown_chunk(42, 4, 'four none', None),
    shown_chunk(35, 5, 'five none', None),  # 5 has no usable vector: NULL, and the zero vector
    shown_chunk(36, 5, 'five zero', [0, 0, 0]),
    shown_chunk(11, 6, 'six near', [3, 0, 0]),  # 0: tied with 1 and 3
    shown_chunk(37, 7, 'a tie, the higher key', [1, 1, 0]),  # 0.29
    shown_chunk(12, 7, 'z tie, the lower key', [1, 1, 0]),  # 0.29: 7's nearest, by its primary key
    shown_chunk(38, 7, 'seven far', [0, 0, 1]),  # 1
    shown_chunk(39, 8, 'eight visible', [1, 3, 0]),  # 0.68: 8's nearest visible chunk
    shown_chunk(10, 8, 'eight hidden', [1, 0, 0], hidden=True),  # 0, hidden, under a lower key
]
#: Each document the visible chunks rank, nearest first, with its nearest visible chunk's key, text and vector
SHOWN_NEAREST = [
    (1, 30, 'one near', [1, 0, 0]),
    (3, 33, 'three near', [1, 0, 0]),
    (6, 11, 'six near', [3, 0, 0]),
    (7, 12, 'z tie, the lower key', [1, 1, 0]),
    (8, 39, 'eight visible', [1, 3, 0]),
]


@ON_PGVECTOR
@pytest.mark.parametrize('shown', [True, False], ids=['the chunk columns beside the filter', 'the filter alone'])
async def test_djangotable_ranks_and_shows_each_rows_nearest_chunk_among_those_its_filter_keeps(
    session: Session, django_configured: None, shown: bool
):
    """PRD-D26, #682: DjangoTable over `VecDocument` with `chunks__meaning`, `distance_column` and
    `nearest_child_filter=Q(hidden=False)`, on Django's alias `reference`, through `fetch_sync` and `fetch`: each
    document is ranked by its nearest visible chunk, so document 8, whose hidden chunk is nearer than every other
    chunk, comes last at its visible chunk's distance, and document 4, whose only chunk with a vector is hidden, takes
    no part (`recordsFiltered` 5 of 8); with `nearest_child_columns` each row also shows that chunk's `body`, its
    primary key and its foreign key, a tie by the chunk's primary key (document 7's chunk 12, though chunk 37 holds the
    same vector and its text sorts first), never a zero vector's (document 3's chunk 29, NaN under cosine). Catches the
    filter applied to the chunk shown but not to the draw (document 4 ranked, document 8 ranked at 0), to the draw but
    not to the chunk shown (document 8 showing its hidden chunk at 0), or dropped; a tie by another column of the
    chunk; the columns read from another chunk than the nearest; and the key columns selected under each other's
    names."""
    precondition(DJANGO_ON_POSTGRESQL, "Django's alias `reference` is not the leg's PostgreSQL database")
    shown_loaded(session, FAMILY_PARENTS, SHOWN_CHUNKS)
    columns: dict[str, Any] = {'nearest_child_columns': CHUNK_FIELDS} if shown else {}
    table = await sync_to_async_built(lambda: by_shown_chunks(top_k=10, nearest_child_filter=visible(), **columns))
    expected = [
        (key, pytest.approx(pgvector_distance('cosine', vector, FAMILY_QUERY), rel=1e-6, abs=1e-6))
        + ((body, chunk_key, key) if shown else ())
        for key, chunk_key, body, vector in SHOWN_NEAREST
    ]
    fields = (DISTANCE, *(column.name for column in CHUNK_FIELDS)) if shown else (DISTANCE,)
    for response in await django_answers(table, request(*ITEM_NAMES), **nearest(FAMILY_QUERY)):
        assert (response.recordsTotal, response.recordsFiltered) == (8, 5)
        assert [(row['id'], *(row[name] for name in fields)) for row in response.data] == expected


@ON_PGVECTOR
async def test_djangotable_ranks_by_the_newest_chunk_a_window_filter_keeps(session: Session, django_configured: None):
    """PRD-D26, #682: a `nearest_child_filter` on a window function, here each document's chunk of the highest key, is
    answered, with the chunk's key shown, which is the tie too. Catches the draw's columns lost where Django wraps the
    filter in a select that names an expression once (the database's error)."""
    from django.db.models import F
    from django.db.models import Q
    from django.db.models import Window
    from django.db.models.functions import RowNumber
    from django.db.models.lookups import Exact

    precondition(DJANGO_ON_POSTGRESQL, "Django's alias `reference` is not the leg's PostgreSQL database")
    shown_loaded(session, FAMILY_PARENTS, SHOWN_CHUNKS)
    newest = Q(Exact(Window(RowNumber(), partition_by='document', order_by=F('id').desc()), 1))
    table = await sync_to_async_built(
        lambda: by_shown_chunks(top_k=10, nearest_child_filter=newest, nearest_child_columns=CHUNK_FIELDS)
    )
    for response in await django_answers(table, request(*ITEM_NAMES), **nearest(FAMILY_QUERY)):
        assert [(row['id'], row['chunk_text']) for row in response.data] == [
            (1, 'one near'),
            (3, 'three near'),
            (6, 'six near'),
            (8, 'eight visible'),
            (7, 'seven far'),
        ]


@ON_PGVECTOR
async def test_djangotables_child_rows_carry_no_order_of_the_related_models_meta(
    session: Session, django_configured: None
):
    """#682, PRD-D26: `VecChunk` declares `Meta.ordering` across its foreign key; DjangoTable with
    `nearest_child_columns` and `nearest_child_filter` answers a query vector through `fetch_sync` and `fetch` with
    statements that read the child rows' select (`dtb_children`) and hold none of Django's ORDER BY. Catches the
    related model's default order carried into that select: PostgreSQL does not flatten a subquery that sorts, so the
    draw cannot use the chunks' index and every request sorts the chunk table, joined to its parents, once a statement
    (the rows stay right, so only the statements tell)."""
    from asgiref.sync import sync_to_async
    from django.db import connections

    precondition(DJANGO_ON_POSTGRESQL, "Django's alias `reference` is not the leg's PostgreSQL database")
    shown_loaded(session, FAMILY_PARENTS, SHOWN_CHUNKS)
    table = await sync_to_async_built(
        lambda: by_shown_chunks(top_k=10, nearest_child_columns=CHUNK_FIELDS, nearest_child_filter=visible())
    )
    sent: list[str] = []

    def record(execute: Callable[..., Any], sql: str, *args: Any) -> Any:
        sent.append(sql)
        return execute(sql, *args)

    # Django's thread-sensitive calls share one thread, so `fetch` runs on the connection the wrapper is on
    wrappers = await sync_to_async(lambda: connections['reference'].execute_wrappers)()
    wrappers.append(record)
    try:
        answers = await django_answers(table, request(*ITEM_NAMES), **nearest(FAMILY_QUERY))
    finally:
        wrappers.remove(record)
    assert [response.recordsFiltered for response in answers] == [5, 5]
    children = [statement for statement in sent if 'dtb_children' in statement]
    assert len(children) >= 4, sent  # each answer's draw and its fields
    assert [statement for statement in children if 'ORDER BY "' in statement] == []


@ON_PGVECTOR
async def test_djangotable_takes_child_vectors_without_a_filter_straight_from_the_index(
    session: Session, django_configured: None, monkeypatch: pytest.MonkeyPatch
):
    """PRD-C21, PRD-D26: a QuerySet of every document and no filter on the chunks, above the bound, is drawn as an
    unfiltered request is: no statement looks up whether an index serves a probe. Catches the table's own rows taken
    for a source that leaves rows out, and every such search counted and drawn as a filtered one."""
    from asgiref.sync import sync_to_async
    from django.db import connections

    precondition(DJANGO_ON_POSTGRESQL, "Django's alias `reference` is not the leg's PostgreSQL database")
    lowered(monkeypatch, bound=3)
    shown_loaded(session, FAMILY_PARENTS, SHOWN_CHUNKS)
    table = await sync_to_async_built(lambda: by_shown_chunks(top_k=3))
    sent: list[str] = []

    def record(execute: Callable[..., Any], sql: str, *args: Any) -> Any:
        sent.append(sql)
        return execute(sql, *args)

    # Django's thread-sensitive calls share one thread, so `fetch` runs on the connection the wrapper is on
    wrappers = await sync_to_async(lambda: connections['reference'].execute_wrappers)()
    wrappers.append(record)
    try:
        answers = await django_answers(table, request(*ITEM_NAMES), **nearest(FAMILY_QUERY))
    finally:
        wrappers.remove(record)
    assert [response.recordsFiltered for response in answers] == [3, 3]
    assert [statement for statement in sent if 'dtb_children' in statement or 'dtb_test_vec_chunks' in statement]
    assert [statement for statement in sent if 'pg_index' in statement or 'dtb_probe' in statement] == []


#: pgvector's l2 between two vectors near float32's largest overflows to infinity
INFINITE_L2 = text("SELECT CAST('[3e38,0,0]' AS vector) <-> CAST('[-3e38,0,0]' AS vector)")


@ON_PGVECTOR
async def test_a_djangotable_row_whose_nearest_chunks_distance_is_infinite_shows_its_columns_and_none(
    session: Session, django_configured: None
):
    """PRD-D26, PRD-R1, #682: under l2, a document whose nearest chunk lies at pgvector's infinity from the query (two
    vectors near float32's largest, asserted first) is answered after the document at the query, through `fetch_sync`
    and `fetch`, with its distance None and its chunk's `body` shown: a distance that is no finite number is None, and
    the chunk is still the row's nearest. Catches infinity passed on as the row's value, and the chunk's columns
    dropped with the distance (a row looking as if it had no usable chunk)."""
    precondition(DJANGO_ON_POSTGRESQL, "Django's alias `reference` is not the leg's PostgreSQL database")
    shown_loaded(
        session,
        [parent(1, 'red'), parent(2, 'red')],
        [shown_chunk(11, 1, 'far', [3e38, 0, 0]), shown_chunk(21, 2, 'at the query', [-3e38, 0, 0])],
    )
    precondition(session.execute(INFINITE_L2).scalar() == math.inf, "pgvector's l2 did not overflow to infinity")
    table = await sync_to_async_built(
        lambda: by_shown_chunks(top_k=3, distance='l2', nearest_child_columns=[CHUNK_FIELDS[0]])
    )
    for response in await django_answers(table, request(*ITEM_NAMES), **nearest([-3e38, 0, 0])):
        assert [(row['id'], row[DISTANCE], row['chunk_text']) for row in response.data] == [
            (2, 0.0, 'at the query'),
            (1, None, 'far'),
        ]


@ON_PGVECTOR
async def test_a_djangotable_row_the_text_half_alone_finds_carries_none_for_its_hidden_nearest_chunk(
    session: Session, django_configured: None
):
    """PRD-D26, PRD-F50, #682: with a query text beside the query vector, DjangoTable with `nearest_child_filter=
    Q(hidden=False)` finds `kiwi` (document 1), whose visible chunks are the zero vector and NULL and whose only usable
    vector is a hidden chunk at the query, by its text alone, and `fig` (document 2) by the vector: through `fetch_sync`
    and `fetch` the rows are `fig`, then `kiwi`, and `kiwi` carries None for the distance and for the chunk's columns.
    Catches the hidden chunk counted in the vector half (`kiwi` first, found by both halves) or shown as `kiwi`'s
    nearest chunk, and a row without a usable visible chunk given a chunk's columns."""
    precondition(DJANGO_ON_POSTGRESQL, "Django's alias `reference` is not the leg's PostgreSQL database")
    shown_loaded(
        session,
        [{'id': 1, 'label': 'kiwi', 'team': 'red'}, {'id': 2, 'label': 'fig', 'team': 'red'}],
        [
            shown_chunk(11, 1, 'zero', [0, 0, 0]),
            shown_chunk(12, 1, 'none', None),
            shown_chunk(13, 1, 'hidden at the query', [1, 0, 0], hidden=True),
            shown_chunk(21, 2, 'near', [2, 1, 0]),
        ],
    )
    table = await sync_to_async_built(
        lambda: by_shown_chunks(
            top_k=3,
            nearest_child_columns=CHUNK_FIELDS,
            nearest_child_filter=visible(),
            full_text_search=FullTextSearch(django_at_position),
        )
    )
    gap = pytest.approx(pgvector_distance('cosine', [2, 1, 0], FAMILY_QUERY), rel=1e-6, abs=1e-6)
    fields = ('id', DISTANCE, *(column.name for column in CHUNK_FIELDS))
    answers = await django_answers(table, request(*ITEM_NAMES), **nearest(FAMILY_QUERY), **fused_text('kiwi'))
    for response in answers:
        assert [tuple(row[name] for name in fields) for row in response.data] == [
            (2, gap, 'near', 21, 2),
            (1, None, None, None, None),
        ]


# -- a full-text half fused with the nearest rows (PRD-F50, PRD-O11, #580) -------------------------------------------
#
# The refusals when a table is built and before any statement run on every leg, on SQLite, as the first part's do; the
# fused answers run on PostgreSQL with pgvector only (`ON_PGVECTOR`), as the second part's do.

#: Text no message may show (PRD-F50: a message never shows the text, nor what the app's query returned)
UNSHOWN = 'kiwi-unshown-41'


class Unshown:
    """What an app's full-text query may return that no message may show: its repr and its text are `UNSHOWN`."""

    def __repr__(self) -> str:
        return UNSHOWN

    __str__ = __repr__


def at_position(text: Any) -> tuple[Any, Any]:
    """The tests' full-text query on SQLTable (PRD-F50): a row matches where its label holds the text, and scores the
    higher the nearer to the label's start the text is (`-strpos`), so that each order below is reckoned by hand. The
    text is the table's bind parameter in both."""
    position = func.strpos(items.c.label, text, type_=Integer)
    return position > 0, -position


def django_at_position(text: str) -> tuple[Any, Any]:
    """`at_position` in Django's expressions, built with the text on each request (PRD-F50)."""
    from django.db.models import Q
    from django.db.models import Value
    from django.db.models.functions import StrIndex

    return Q(label__contains=text), StrIndex('label', Value(text)) * Value(-1)


def web_search(text: Any) -> tuple[Any, Any]:
    """PostgreSQL's full-text match of the label in the `simple` configuration (every word of the text, which is not
    docs/usage.md's recipe: that one asks for any word), and its cover density rank: functions that take the table's
    bind parameter (PRD-F50)."""
    document = func.to_tsvector('simple', items.c.label)
    query = func.websearch_to_tsquery('simple', text)
    return document.op('@@', return_type=Boolean())(query), func.ts_rank_cd(document, query)


@dataclass
class Recorded:
    """An app's full-text query that records what each call is given."""

    query: Callable[[Any], Any]
    given: list[Any] = field(default_factory=list)

    def __call__(self, text: Any) -> Any:
        self.given.append(text)
        return self.query(text)


def fusing(query: Callable[[Any], Any] = at_position, **options: Any) -> SQLTable:
    """`items` declaring its vector column `v` under l2 with `top_k` 3, and the full-text ranking ``query``."""
    return SQLTable(
        items,
        ITEM_COLUMNS,
        vector_search=VectorSearch('v', 3, distance='l2', top_k=3),
        full_text_search=FullTextSearch(query),
        **options,
    )


def fused_text(text: object) -> dict[str, Any]:
    """The keyword of `fetch` and `fetch_sync` that passes a query text (PRD-F50), as ``**fused_text(text)``: through a
    mapping, since the tests also pass the app's mistakes (bytes), which its declared type would refuse."""
    return {'query_text': text}


def declared_with(full_text_search: object) -> Callable[[], SQLTable]:
    """`items` built with ``full_text_search`` beside its vector column."""
    return lambda: SQLTable(
        items, ITEM_COLUMNS, vector_search=VectorSearch('v', 3), full_text_search=cast('Any', full_text_search)
    )


def raising(text: Any) -> Any:
    raise ValueError(UNSHOWN)


#: PRD-F50's declaration, each rule broken: the table, and what the `TypeError`'s message names (always something
#: Python's own "unexpected keyword argument 'full_text_search'" lacks)
FULL_TEXT_MISTAKES = [
    pytest.param(declared_with(at_position), ('FullTextSearch(',), id='the query itself, no FullTextSearch'),
    pytest.param(
        declared_with(FullTextSearch(raising)), ('full_text_search', 'bind parameter'), id='a query that raises'
    ),
    pytest.param(
        declared_with(FullTextSearch(lambda text: Unshown())), ('full_text_search', 'pair'), id='no pair returned'
    ),
    pytest.param(
        declared_with(FullTextSearch(lambda text: at_position(text)[0])),
        ('full_text_search', 'pair'),
        id='the match condition alone',
    ),
    pytest.param(
        declared_with(FullTextSearch(lambda text: (*at_position(text), Unshown()))),
        ('full_text_search', 'pair'),
        id='a triple',
    ),
    pytest.param(
        declared_with(FullTextSearch(lambda text: (at_position(text)[0], Unshown()))),
        ('full_text_search', 'pair'),
        id='a score that is no SQL expression',
    ),
    pytest.param(declared_with(FullTextSearch(lambda text: None)), ('full_text_search', 'pair'), id='None returned'),
]


@pytest.mark.parametrize(('table', 'named'), FULL_TEXT_MISTAKES)
def test_a_full_text_declaration_that_breaks_a_rule_raises_type_error_when_the_table_is_built(
    table: Callable[[], SQLTable], named: tuple[str, ...]
):
    """PRD-F50: `SQLTable` refuses with `TypeError` when it is built a `full_text_search` that is no `FullTextSearch`,
    and one whose query raises when called with the bind parameter, or returns no pair of SQL expressions (something
    else, one expression, three, a score that is no SQL expression, None), with a message that says what to change
    and never shows what the query returned or raised. Catches a mistake left to the first request with a text (or to
    the database), and a message that quotes the app's values."""
    with pytest.raises(TypeError) as raised:
        table()
    message = str(raised.value)
    assert [name for name in named if name not in message] == [], message
    assert UNSHOWN not in message, message


def test_a_full_text_query_is_called_once_when_the_table_is_built_with_a_bind_parameter_for_the_text():
    """PRD-F50: `SQLTable` calls the app's query once, when it is built, with a SQLAlchemy bind parameter in place of
    the text, and the table is built (the test of the fused answers holds that no request calls it again). Catches the
    query called per request with the text, which puts the text into the statement the app built (an injection where
    the app formats it) and makes a statement per text, which the statement cache keeps."""
    recorded = Recorded(at_position)
    assert isinstance(fusing(recorded), SQLTable)
    assert len(recorded.given) == 1
    assert isinstance(recorded.given[0], BindParameter), repr(recorded.given[0])


#: `FullTextSearch`'s `top_k` (#603), each rule broken, with the exception: the rules of `VectorSearch`'s `top_k`
FULL_TEXT_TOP_K_MISTAKES = [
    pytest.param(0, ValueError, id='top_k 0'),
    pytest.param(1001, ValueError, id='top_k 1001'),
    pytest.param(10.0, TypeError, id='top_k as a float'),
    pytest.param(True, TypeError, id='top_k as a bool'),
    pytest.param('3', TypeError, id='top_k as text'),
]


@pytest.mark.parametrize(('top_k', 'error'), FULL_TEXT_TOP_K_MISTAKES)
def test_a_full_text_top_k_that_breaks_a_rule_raises_when_it_is_built(top_k: object, error: type[Exception]):
    """PRD-F50 (#603): `FullTextSearch(query, top_k=...)` refuses when it is built a `top_k` that is no whole number
    (a bool is none) with `TypeError`, and one outside 1 to 1,000 with `ValueError`, as `VectorSearch` refuses its own,
    with a message naming `top_k` and its range (which Python's own "unexpected keyword argument 'top_k'" lacks).
    Catches a `top_k` left to the first request (a `LIMIT 0` or the database's own error), a bool read as 1, and a
    bound other than `VectorSearch`'s."""
    outcome = raised(lambda: words_search(at_position, top_k))
    assert type(outcome) is error, repr(outcome)
    assert ['top_k must be' in str(outcome), '1,000' in str(outcome)] == [True, True], str(outcome)


@pytest.mark.parametrize('top_k', [1, 1000])
def test_a_full_text_top_k_at_each_bound_is_built_and_taken_by_a_table_without_vector_search(top_k: int):
    """PRD-F50 (#603): `top_k` 1 and 1,000, the bounds of `VectorSearch`'s, are taken, by a table that declares no
    `vector_search` too (a text alone). Catches a bound off by one, and the table's refusal of a full-text ranking
    without the nearest rows (the release before #603)."""
    outcome = raised(lambda: SQLTable(items, ITEM_COLUMNS, full_text_search=words_search(at_position, top_k)))
    assert outcome is None, repr(outcome)


@pytest.mark.parametrize(
    ('top_k', 'error'),
    [
        pytest.param(5, ValueError, id="top_k 5 beside VectorSearch's 3"),
        pytest.param(3, None, id="top_k 3 beside VectorSearch's 3"),
        pytest.param(None, None, id="None beside VectorSearch's 3"),
    ],
)
def test_a_full_text_top_k_other_than_the_vector_searchs_raises_value_error_when_the_table_is_built(
    top_k: int | None, error: type[Exception] | None
):
    """PRD-F50 (#603): the fusion keeps one number of rows for both halves, so a table that declares `top_k` 5 for its
    full-text ranking beside `VectorSearch`'s 3 raises `ValueError` naming `top_k` when it is built (two values of the
    right type that contradict each other, as `max_exact_rows` below `top_k` is a `ValueError`), while the same number,
    or None (which takes `VectorSearch`'s), is built. Catches the contradiction left to a request (which half's number
    wins is then a surprise), and an equal number refused."""
    outcome = raised(
        lambda: SQLTable(
            items,
            ITEM_COLUMNS,
            vector_search=VectorSearch('v', 3, top_k=3),
            full_text_search=words_search(at_position, top_k),
        )
    )
    assert type(outcome) is (type(None) if error is None else error), repr(outcome)
    assert outcome is None or 'top_k' in str(outcome), str(outcome)


#: PRD-F50's mistakes of the app with a query text: whether the table declares `full_text_search` (all declare
#: `vector_search`), the keywords of `fetch` (made afresh for each call), and what the `TypeError`'s message names
TEXT_MISTAKES = [
    pytest.param(
        False,
        lambda: {**nearest([1.0, 2.0, 3.0]), **fused_text(UNSHOWN)},
        ('query_text', 'full_text_search'),
        id='a table without full_text_search',
    ),
    pytest.param(
        True,
        lambda: {**nearest([1.0, 2.0, 3.0]), **fused_text(UNSHOWN.encode())},
        ('query_text', 'str'),
        id='bytes',
    ),
    pytest.param(
        False, lambda: fused_text(UNSHOWN), ('query_text', 'full_text_search'), id='alone, without full_text_search'
    ),
    pytest.param(
        True, lambda: {**ranking([1, 2]), **fused_text(UNSHOWN)}, ('query_text', 'ranked'), id='beside ranked'
    ),
]


@pytest.mark.parametrize(('declared', 'keywords', 'named'), TEXT_MISTAKES)
async def test_an_apps_mistake_with_a_query_text_raises_type_error_before_any_statement_and_the_dialect(
    memory: Sessions, declared: bool, keywords: Callable[[], dict[str, Any]], named: tuple[str, ...]
):
    """PRD-F50, PRD-D25: each mistake of the app with a query text raises `TypeError` from `fetch_sync` and `fetch`
    before any statement, on SQLite before the dialect's `SchemaError` (the module docstring's order, so the app's own
    tests on SQLite find it, beside a query vector too): a text for a table without `full_text_search`, with a query
    vector or alone, one that is no `str`, and one beside `ranked` (naming `ranked`, the conflict: a text alone is
    answered since #603, so `ranked` is what to drop). The message names `query_text` and what to change, and never
    shows the text. Catches the text ignored (the vector's rows, or every row, answered as if no text was given), a
    mistake hidden behind the dialect's refusal, bytes read as text, `ranked` beside a text taken for one of the two,
    and a message that quotes the text."""
    table = fusing() if declared else searching()
    for each in await refusals(table, memory, TypeError, keywords):
        message = str(each.value)
        assert [name for name in named if name not in message] == [], message
        assert UNSHOWN not in message, message


@pytest.mark.parametrize('words', ['', '   ', ' \r\n '])
async def test_a_query_text_empty_once_trimmed_is_no_text_so_it_needs_no_query_vector(tmp_path: Any, words: str):
    """PRD-F50: a query text that is empty once trimmed is no text, so on a table with `full_text_search`, without a
    query vector, `fetch_sync` and `fetch` answer as without it on SQLite, every one of the 5 rows: an app passes the
    user's box as it is, and no vector for an empty box. Catches an empty box run as a text alone (#603), which
    `at_position` matches in every label, so `top_k` cuts the rows to 3, and one refused."""
    path = tmp_path / 'items.db'
    engine = create_engine(f'sqlite:///{path}')
    async_engine = create_async_engine(f'sqlite+aiosqlite:///{path}')
    try:
        with engine.begin() as connection:
            items.create(connection)
            connection.execute(
                items.insert(), [{'id': key, 'label': f'item {key}', 'v': None} for key in (2, 1, 3, 5, 4)]
            )
        table = fusing()
        params = request(*ITEM_NAMES)
        with Session(engine) as session:
            synced = table.fetch_sync(params, session)
            assert table.fetch_sync(params, session, **fused_text(words)) == synced
        async with AsyncSession(async_engine) as async_session:
            fetched = await table.fetch(params, async_session)
            assert await table.fetch(params, async_session, **fused_text(words)) == fetched
    finally:
        engine.dispose()
        await async_engine.dispose()
    assert ids(synced) == ids(fetched) == [1, 2, 3, 4, 5]


#: The texts the search text's reading refuses (PRD-F14, PRD-F15) with their codes: blank ones (no text once trimmed,
#: were they not refused) and texts of words, each without a query vector
REFUSED_ALONE = [
    pytest.param(' \t ', 'invalid_character', id='blank, a tab'),
    pytest.param(' \x1f ', 'invalid_character', id='blank, a unit separator'),
    pytest.param(' ' * 1001, 'value_too_long', id='1,001 spaces'),
    pytest.param('ki\x07wi', 'invalid_character', id='a word with a control character'),
    pytest.param('k' * 1001, 'value_too_long', id='a word of 1,001 code points'),
]


@pytest.mark.parametrize(('words', 'code'), REFUSED_ALONE)
async def test_a_query_text_the_search_text_refuses_is_answered_without_a_query_vector_before_any_statement(
    memory: Sessions, words: str, code: str
):
    """PRD-F50, PRD-F14, PRD-F15, PRD-C11: a text that the reading of a query text refuses (a control character,
    more than 1,000 code points, #645, whose message names `query_text` and the bound), blank or not, is the user's mistake, answered with its code and no row through `fetch_sync`
    and `fetch` on SQLite without a query vector, on a table that declares one and on one that does not (a text alone,
    #603), before any statement (`memory` holds no table: one sent fails as the missing table). Catches it read as an
    app's mistake, a `TypeError` for what the user typed (a 500 where an answer belongs: the release before #603 for a
    text of words), and the text half run before the refusal."""
    params = request(*ITEM_NAMES)
    for table in (fusing(), SQLTable(items, ITEM_COLUMNS, full_text_search=FullTextSearch(at_position))):
        responses = [
            table.fetch_sync(params, memory.session, **fused_text(words)),
            await table.fetch(params, memory.async_session, **fused_text(words)),
        ]
        assert [(response.errorCode, response.data) for response in responses] == [(code, [])] * 2
        if code == 'value_too_long':  # the query text's own bound, not the search box's 255
            assert [each for each in ('query', '1,000') if each not in str(responses[0].error)] == [], responses[
                0
            ].error
    assert memory.sent == []


@pytest.mark.parametrize(
    ('options', 'error_type', 'named'),
    [
        pytest.param(
            lambda: {'vector_search': VectorSearch('v', 3), 'full_text_search': django_at_position},
            TypeError,
            ('FullTextSearch(',),
            id='the query itself, no FullTextSearch',
        ),
        pytest.param(
            lambda: {
                'vector_search': VectorSearch('v', 3, top_k=3),
                'full_text_search': words_search(django_at_position, 5),
            },
            ValueError,
            ('top_k',),
            id="top_k 5 beside VectorSearch's 3",
        ),
    ],
)
def test_a_djangotable_full_text_declaration_that_breaks_a_rule_raises_when_built(
    django_configured: None,
    options: Callable[[], dict[str, Any]],
    error_type: type[Exception],
    named: tuple[str, ...],
):
    """PRD-F50: `DjangoTable` refuses, as `SQLTable` does, a `full_text_search` that is no `FullTextSearch` with
    `TypeError`, and one whose `top_k` contradicts `VectorSearch`'s with `ValueError` naming `top_k` (#603), when it is
    built (its query takes the text on each request, so nothing else is checked then). Catches either left to the
    first request with a text."""
    from datatables_backend.django import DjangoTable
    from tests.djangoapp.models import VecItem

    error = raised(lambda: DjangoTable(VecItem, ITEM_COLUMNS, **options()))
    assert type(error) is error_type, repr(error)
    assert [name for name in named if name not in str(error)] == [], error


def test_a_djangotable_full_text_query_that_raises_raises_type_error_without_the_apps_message(
    django_configured: None,
):
    """PRD-F50, PRD-D25: a full-text query that raises, when `DjangoTable` is built and on a request with a query text
    (on `memory_one`, before any statement), comes out as `TypeError` naming `full_text_search` and never the app's own
    message, which can hold the user's text, as `SQLTable` and `SearchTable` wrap it. Catches the app's exception let
    through bare from either call."""
    from datatables_backend.django import DjangoTable
    from tests.djangoapp.models import VecItem

    calls: list[object] = []

    def raising_on_a_request(text: Any) -> Any:
        calls.append(text)
        return django_at_position(text) if len(calls) == 1 else raising(text)

    built = raised(
        lambda: DjangoTable(
            VecItem, ITEM_COLUMNS, vector_search=VectorSearch('v', 3), full_text_search=FullTextSearch(raising)
        )
    )
    table = DjangoTable(
        VecItem, ITEM_COLUMNS, vector_search=VectorSearch('v', 3), full_text_search=FullTextSearch(raising_on_a_request)
    )
    rows = VecItem.objects.using('memory_one').all()
    requested = raised(lambda: table.fetch_sync(request(*ITEM_NAMES), rows, **fused_text('kiwi')))
    for error in (built, requested):
        assert type(error) is TypeError, repr(error)
        assert 'full_text_search' in str(error), error
        assert UNSHOWN not in str(error), error


def test_a_djangotable_full_text_query_across_a_many_valued_relation_raises_schema_error_when_built(
    django_configured: None,
):
    """PRD-F50, PRD-D25, #678: a full-text query over a many-valued relation (a book's tags) would repeat a row in the
    text half and in the page, so `DjangoTable` refuses it with `SchemaError` naming `full_text_search` when it is
    built, as it refuses such a column, and `child_text`, which ranks a book by its best tag. Catches the text half's
    rows repeated, a book counted and shown once per tag, and a refusal that does not name the fix."""
    from django.db.models import Q
    from django.db.models import Value
    from django.db.models.functions import StrIndex

    from datatables_backend.django import DjangoTable
    from tests.djangoapp.models import Book

    def by_tags(text: str) -> tuple[Any, Any]:
        return Q(tags__name__contains=text), StrIndex('tags__name', Value(text))

    error = raised(
        lambda: DjangoTable(
            Book,
            [Column('title')],
            vector_search=VectorSearch('title', 3),
            full_text_search=FullTextSearch(by_tags),
        )
    )
    assert isinstance(error, SchemaError), repr(error)
    assert [name for name in ('full_text_search', 'child_text') if name not in str(error)] == [], error


@pytest.mark.parametrize(('declared', 'keywords', 'named'), TEXT_MISTAKES)
def test_a_djangotables_apps_mistake_with_a_query_text_raises_type_error_before_the_dialect(
    django_configured: None, declared: bool, keywords: Callable[[], dict[str, Any]], named: tuple[str, ...]
):
    """PRD-F50, PRD-D25: `DjangoTable`'s `fetch_sync` raises each mistake of the app with a query text as `SQLTable`'s
    does, on a QuerySet of Django's alias `memory_one` (SQLite in memory, holding no table, so a refusal after a
    statement fails as the database's own error), before the dialect's `SchemaError`. Catches DjangoTable passing the
    text on unchecked, or checking it after the dialect."""
    from datatables_backend.django import DjangoTable
    from tests.djangoapp.models import VecItem

    fused: dict[str, Any] = {'full_text_search': FullTextSearch(django_at_position)} if declared else {}
    table = DjangoTable(VecItem, ITEM_COLUMNS, vector_search=VectorSearch('v', 3), **fused)
    rows = VecItem.objects.using('memory_one').all()
    error = raised(lambda: table.fetch_sync(request(*ITEM_NAMES), rows, **keywords()))
    assert isinstance(error, TypeError), repr(error)
    assert [name for name in named if name not in str(error)] == [], error
    assert UNSHOWN not in str(error), error


@pytest.mark.parametrize(('words', 'code'), REFUSED_ALONE)
def test_a_djangotable_answers_a_query_text_the_search_text_refuses_without_a_query_vector(
    django_configured: None, words: str, code: str
):
    """PRD-F50, PRD-F14, PRD-F15: `DjangoTable` answers a text the search text's reading refuses, blank or not, with
    its code, without a query vector, as `SQLTable` does, before any statement on `memory_one` (which holds no table)
    and without calling the app's query with it. Catches the text dropped with the vector (answered as no text), a
    `TypeError` for the user's text (the release before #603 for a text of words), and the app's query given a text
    the request refuses (which may raise in the app's code)."""
    from datatables_backend.django import DjangoTable
    from tests.djangoapp.models import VecItem

    recorded = Recorded(django_at_position)
    table = DjangoTable(
        VecItem, ITEM_COLUMNS, vector_search=VectorSearch('v', 3), full_text_search=FullTextSearch(recorded)
    )
    rows = VecItem.objects.using('memory_one').all()
    response = table.fetch_sync(request(*ITEM_NAMES), rows, **fused_text(words))
    assert (response.errorCode, response.data) == (code, [])
    assert words not in recorded.given


def test_a_djangotable_full_text_query_reads_the_tables_annotations(django_configured: None):
    """PRD-F50: the full-text query sees the rows as the table selects them, its `annotations` among them, the usual
    Django form (annotate a search vector, then match it). Catches the text half built over the bare QuerySet, where
    the annotation's name is unknown (`FieldError` when the table is built)."""
    from django.db.models import Q
    from django.db.models import Value
    from django.db.models.functions import StrIndex
    from django.db.models.functions import Upper

    from datatables_backend.django import DjangoTable
    from tests.djangoapp.models import Book

    def by_shout(text: str) -> tuple[Any, Any]:
        return Q(shout__contains=text), StrIndex('shout', Value(text))

    error = raised(
        lambda: DjangoTable(
            Book,
            [Column('title'), Column('shout')],
            annotations={'shout': Upper('title')},
            vector_search=VectorSearch('title', 3),
            full_text_search=FullTextSearch(by_shout),
        )
    )
    assert error is None, repr(error)


def fusion_row(key: int, label: str, team: str, vector: list[int] | None, active: bool | None) -> dict[str, Any]:
    return {'id': key, 'label': label, 'team': team, 'active': active, 'v': vector}


#: The fusion tests' rows: a label for the text half (`at_position`), a vector along one axis whose distance from
#: `ORIGIN` under l2 is its first element, so the nearest rows are 4, 2, 3, 6, 5 (row 1 has no vector), a team and a
#: flag for the filters and the panes
FUSION_ROWS = [
    fusion_row(1, 'kiwi', 'blue', None, True),
    fusion_row(2, 'xx kiwi', 'red', [2, 0, 0], True),
    fusion_row(3, 'fig', 'red', [3, 0, 0], None),
    fusion_row(4, 'a fig', 'blue', [1, 0, 0], False),
    fusion_row(5, 'a kiwi', 'red', [9, 0, 0], True),
    fusion_row(6, 'xfig', 'red', [8, 0, 0], False),
]
ORIGIN = [0, 0, 0]

#: Each case's text, column search and fused rows, reckoned by hand (`top_k` 3; a row's sum is 1/(60 + place) for each
#: half it is in). The text half is ordered by the text's position in the label, then by the key
FUSED = [
    # text: 1 (at 1), 5 (at 3), 2 (at 4); nearest: 4, 2, 3. Sums: 2 = 1/62 + 1/63; 4 = 1/61 = 1, 4 first by its
    # nearest place; 5 = 1/62; 3 = 1/63
    pytest.param('kiwi', {}, [2, 4, 1], id='both halves first, a tie by the nearest place, a row without a vector'),
    # text: 3 (at 1), 6 (at 2), 4 (at 3); nearest: 4, 2, 3. Sums: 4 = 1/61 + 1/63 = 3, 4 first by its nearest place;
    # 2 = 1/62 = 6, 2 first as 6 is in no nearest place
    pytest.param('fig', {}, [4, 3, 2], id='a tie in both halves by the nearest place, not the text place or the key'),
    # text: positions 1 and 3 at 2, 6 at 3, 4 and 5 at 4, 2 at 5, so 1, 3, 6 (1 before 3 by the key); nearest: 4, 2, 3.
    # Sums: 3 = 1/62 + 1/63; 4 = 1/61 = 1; 2 = 1/62; 6 = 1/63
    pytest.param('i', {}, [3, 4, 1], id='text matches of one score by the key, cut at top_k'),
    # red rows 2, 3, 5, 6: text: 5 (at 3), 2 (at 4); nearest: 2, 3, 6. Sums: 2 = 1/61 + 1/62; 5 = 1/61; 3 = 1/62
    pytest.param('kiwi', {'team': {'value': 'red'}}, [2, 5, 3], id='a column search on both halves'),
    # blue rows 1, 4: text: 1; nearest: 4. Sums: 4 = 1/61 = 1, 4 first by its nearest place
    pytest.param('kiwi', {'team': {'value': 'blue'}}, [4, 1], id='fewer rows than top_k'),
]


@ON_PGVECTOR
@pytest.mark.parametrize(('words', 'column_search', 'expected'), FUSED)
async def test_a_query_text_and_a_query_vector_answer_the_top_k_rows_fused_by_reciprocal_rank(
    session: Session,
    async_session: AsyncSession,
    words: str,
    column_search: dict[str, dict[str, Any]],
    expected: list[int],
):
    """PRD-F50, PRD-O11: with a query text beside a query vector, `fetch_sync` and `fetch` answer the `top_k` rows of
    the best sum of 1/(60 + place) over the text half (the rows the text matches under every filter, best score first,
    a tie by the key, at most `top_k`) and the nearest rows, in fused order: a tie by the place among the nearest rows,
    a row in none of them last. `recordsTotal` is every row, `recordsFiltered` the rows kept; and the app's query was
    called once, when the table was built, whatever the requests. `FUSED` holds each case's reckoning. Catches the
    halves not summed (a row in both not first), a row without a vector dropped from the text half, a tie broken by
    the key or the text place, the text half ordered otherwise or not cut at `top_k`, a filter applied to one half only,
    `recordsFiltered` read as `top_k` or as the rows the filters leave, and the query called per request."""
    recorded = Recorded(at_position)
    table = fusing(recorded)
    loaded(session, FUSION_ROWS)
    params = request(*ITEM_NAMES, column_search=column_search)
    responses = [
        table.fetch_sync(params, session, **nearest(ORIGIN), **fused_text(words)),
        await table.fetch(params, async_session, **nearest(ORIGIN), **fused_text(words)),
    ]
    for response in responses:
        assert (ids(response), response.recordsTotal, response.recordsFiltered) == (expected, 6, len(expected))
    assert len(recorded.given) == 1


@ON_PGVECTOR
async def test_postgresqls_full_text_match_and_rank_take_the_text_as_the_tables_bind_parameter(
    session: Session, async_session: AsyncSession
):
    """PRD-F50: PostgreSQL's `to_tsvector`, `websearch_to_tsquery` and `ts_rank_cd` (`web_search`) take the text as the
    table's bind parameter on the leg's sync and async drivers. `kiwi` matches rows 1, 2 and 5 once
    each, so their ranks tie and the key orders them; with the nearest rows 4, 2, 3: 2 = 1/62 + 1/62, 4 = 1/61 = 1, so
    the rows are 2, 4, 1. Catches a bind parameter of a type PostgreSQL's full-text functions refuse on a driver, and
    a text that never reaches the statement."""
    table = fusing(web_search)
    loaded(session, FUSION_ROWS)
    params = request(*ITEM_NAMES)
    responses = [
        table.fetch_sync(params, session, **nearest(ORIGIN), **fused_text('kiwi')),
        await table.fetch(params, async_session, **nearest(ORIGIN), **fused_text('kiwi')),
    ]
    for response in responses:
        assert ids(response) == [2, 4, 1]


#: Texts PostgreSQL's own query syntax would refuse, or that hold no word it keeps, and the longest query text (#645)
PG_ODD_TEXTS = ['"', "it's", 'a & b', 'a | b', '!a', 'x:*', '(kiwi', 'the and of', '!!!', 'kiwi\r\nfig', 'k' * 1000]
#: A text whose first word comes after 255 characters of spaces (#645): a recipe that cuts before it trims reads none
LATE_WORD = ' ' * 255 + 'kiwi'
#: A sentence that holds `kiwi` among words no label of `KIWI_RANKED` holds
KIWI_SENTENCE = 'yesterday the green kiwi was ripe and sweet'
#: Labels that say `kiwi` twice, three times and once, among labels without it: PostgreSQL's `ts_rank` (Django's
#: `SearchRank`) ranks a label the higher the more often it says a word of the text, so `kiwi` ranks 3, 1, 5, which is
#: neither the key's order (a constant score's) nor the order of the score negated (5, 1, 3)
KIWI_RANKED = [
    fusion_row(1, 'kiwi kiwi', 'blue', None, True),
    fusion_row(2, 'fig', 'red', [2, 0, 0], True),
    fusion_row(3, 'kiwi kiwi kiwi', 'red', [3, 0, 0], None),
    fusion_row(4, 'a fig', 'blue', [1, 0, 0], False),
    fusion_row(5, 'kiwi', 'red', [9, 0, 0], True),
]


@ON_PGVECTOR
async def test_the_usage_guides_postgresql_recipe_as_printed_finds_a_sentence_by_any_of_its_words(
    session: Session, async_session: AsyncSession
):
    """PRD-F50 (#645): docs/usage.md's PostgreSQL `by_words`, run as printed with `documents_table.c.search_vector` the
    labels' `to_tsvector('english', ...)`, ranks a sentence that holds `kiwi` among words no label holds by any of its
    words: the rows whose label says `kiwi`, best score first (`KIWI_RANKED`: 3, 1, 5), as a text alone of `top_k` 3,
    through the leg's sync and async drivers, and a text whose word comes after 255 spaces alike; each of
    `PG_ODD_TEXTS` is answered without an error code. Catches the recipe that asks for every word
    (`websearch_to_tsquery`, which matches no row for a sentence and leaves the fusion to the vector alone), a score
    that is constant (1, 3, 5), negated (5, 1, 3) or of another column, a recipe that raises in the database on a
    user's text, and a guide whose recipe no longer runs as printed."""
    blocks = [each for each in re.findall(r'```python\n(.*?)```', USAGE, re.DOTALL) if 'TSQUERY' in each]
    precondition(len(blocks) == 1, f'{len(blocks)} blocks of the PostgreSQL recipe')
    stand_in = SimpleNamespace(c=SimpleNamespace(search_vector=func.to_tsvector('english', items.c.label)))
    recipe: dict[str, Any] = {'__name__': 'recipe', 'documents_table': stand_in}
    # the callable as printed; the block's own table after it is the guide's example, built here over `items`
    exec(compile(blocks[0].split('documents = SQLTable(')[0], 'docs/usage.md', 'exec'), recipe)  # noqa: S102
    table = SQLTable(items, ITEM_COLUMNS, full_text_search=FullTextSearch(recipe['by_words'], top_k=3))
    loaded(session, KIWI_RANKED)
    for response in [
        table.fetch_sync(request(*ITEM_NAMES), session, query_text=KIWI_SENTENCE),
        await table.fetch(request(*ITEM_NAMES), async_session, query_text=KIWI_SENTENCE),
    ]:
        assert (ids(response), response.recordsFiltered) == ([3, 1, 5], 3)
    failed = []
    for words in PG_ODD_TEXTS:
        response = table.fetch_sync(request(*ITEM_NAMES), session, query_text=words)
        failed += [] if response.errorCode is None else [(words[:12], response.errorCode)]
    assert failed == []
    late = table.fetch_sync(request(*ITEM_NAMES), session, query_text=LATE_WORD)
    assert ids(late) == [3, 1, 5]


#: `chunk_texts` as PostgreSQL holds it: `words` generated from `body`
CHUNK_TEXTS_TABLE = text(
    'CREATE TABLE dtb_test_vec_chunks (id integer PRIMARY KEY, parent_id integer, body text, '
    "words tsvector GENERATED ALWAYS AS (to_tsvector('simple', body)) STORED)"
)
#: The child texts of `FUSION_ROWS`' rows, (key, parent, body): `kiwi` said n times ranks the higher the larger n
#: (`ts_rank_cd`, asserted first). Each parent's best: 3 its second (7, its first 2), 2 one of two (6, and 5),
#: 4 and 6 tied (4, 6's text the lower key), 1 (3), 5 (1); 4's other text matches no `kiwi`
CHILD_WORDS = [
    (31, 3, 'kiwi ' * 2),
    (32, 3, 'kiwi ' * 7),
    (21, 2, 'kiwi ' * 6),
    (22, 2, 'kiwi ' * 6),
    (23, 2, 'kiwi ' * 5),
    (11, 1, 'kiwi ' * 3),
    (44, 4, 'fig'),
    (45, 4, 'kiwi ' * 4),
    (40, 6, 'kiwi ' * 4),
    (51, 5, 'kiwi'),
]
#: Each parent's best rank of `kiwi` over its child texts, best first and a tie by the parent's key
BEST_CHILD_RANKS = text(
    "SELECT parent_id, max(ts_rank_cd(words, websearch_to_tsquery('simple', 'kiwi'))) AS best "
    "FROM dtb_test_vec_chunks WHERE words @@ websearch_to_tsquery('simple', 'kiwi') "
    'GROUP BY parent_id ORDER BY best DESC, parent_id'
)


def chunk_words(text: Any) -> tuple[Any, Any]:
    """`web_search` over the child's generated tsvector `words` (#643), whose rank orders the child texts by how often
    they say a word."""
    query = func.websearch_to_tsquery('simple', text)
    return chunk_texts.c.words.op('@@', return_type=Boolean())(query), func.ts_rank_cd(chunk_texts.c.words, query)


@ON_PGVECTOR
async def test_a_query_text_over_child_tsvectors_ranks_each_row_by_its_best_child_and_is_fused_by_row(
    session: Session, async_session: AsyncSession
):
    """#643, PRD-F50 over a child table on PostgreSQL: `items` ranked by its own vector column, with `child_text` over
    `chunk_texts` and a full-text query over its tsvector (`chunk_words`). The text half is the parents with a child
    text that matches, each scored once by its best child: 3, 2, 4 (`BEST_CHILD_RANKS`, asserted first: 3, 2, 4, 6,
    1, 5, with 4 and 6 tied); the nearest rows are 4, 2, 3. Sums: 4 = 1/61 + 1/63 = 3, 4 first by its nearest place;
    2 = 1/62 + 1/62, less; so 4, 3, 2, `recordsTotal` 6 and `recordsFiltered` 3, through `fetch_sync` and `fetch`.
    PostgreSQL adds to SQLite's tests (tests/test_sql_vector_sqlite.py) its tsvector, its rank and its own rules for a
    grouped statement. Catches a statement PostgreSQL refuses (a score or a key outside the grouping), a parent
    ranked by its worst child (2, 4, 6: answering 4, 2, 3), repeated per matching child (3, 2, 2, its repeat fused
    once) or the `top_k` cut taken in child rows (3, 2), each answering 3, 2, 4, and a tie broken by the child's key
    (3, 2, 6: 3, 2, 4)."""
    loaded(session, FUSION_ROWS)
    session.execute(CHUNK_TEXTS_TABLE)
    session.execute(
        chunk_texts.insert(), [{'id': key, 'parent_id': owner, 'body': body} for key, owner, body in CHILD_WORDS]
    )
    session.commit()
    best = session.execute(BEST_CHILD_RANKS).all()
    precondition(
        [owner for owner, _ in best] == [3, 2, 4, 6, 1, 5] and best[2][1] == best[3][1],
        f'ts_rank_cd ranks the parents otherwise: {best}',
    )
    table = SQLTable(
        items,
        ITEM_COLUMNS,
        vector_search=VectorSearch('v', 3, distance='l2', top_k=3),
        full_text_search=FullTextSearch(chunk_words),
        child_text=child_text(),
    )
    params = request(*ITEM_NAMES)
    responses = [
        table.fetch_sync(params, session, **nearest(ORIGIN), **fused_text('kiwi')),
        await table.fetch(params, async_session, **nearest(ORIGIN), **fused_text('kiwi')),
    ]
    for response in responses:
        assert (ids(response), response.recordsTotal, response.recordsFiltered) == ([4, 3, 2], 6, 3)


@ON_PGVECTOR
async def test_the_fused_rows_are_ordered_by_an_applied_order_and_paged_by_start_and_length(
    session: Session, async_session: AsyncSession
):
    """PRD-O11, PRD-F50: the fused rows of `kiwi` (2, 4, 1, `FUSED`'s first case) come in an applied order, the key
    descending (4, 2, 1), and a page of one row from the second is the second fused row (4), `recordsFiltered` the 3
    rows kept in both. Catches an applied order ignored, one applied before the cut (the three largest keys, 6, 5, 4),
    and a page cut before the fusion or out of fused order."""
    table = fusing()
    loaded(session, FUSION_ROWS)
    cases = [
        (request(*ITEM_NAMES, order=[{'column': 0, 'dir': 'desc'}]), [4, 2, 1]),
        (request(*ITEM_NAMES, start=1, length=1), [4]),
    ]
    for params, expected in cases:
        responses = [
            table.fetch_sync(params, session, **nearest(ORIGIN), **fused_text('kiwi')),
            await table.fetch(params, async_session, **nearest(ORIGIN), **fused_text('kiwi')),
        ]
        for response in responses:
            assert (ids(response), response.recordsFiltered) == (expected, 3)


@ON_PGVECTOR
def test_searchpanes_counts_are_read_within_the_fused_rows_and_the_last_pane_within_its_own(session: Session):
    """PRD-R8, PRD-F50: in the cascade mode, with team `red` selected last and the text `kiwi`, the rows are the fused
    red ones (2, 5, 3, `FUSED`'s fourth case); `active`'s counts are read within them (true 2, its empty entry 1, false
    0), and team's, the pane `searchPanesLast` names, within its own fused draw without its selection (2, 4, 1: red 1,
    blue 2), while each `total` stays every row's. Catches counts read within the nearest rows alone (false 1), over
    the rows the filters leave (false 1), and the last pane counted within the request's fused rows (red 3, blue 0) or
    its own nearest rows alone (red 2, blue 1)."""
    panes = SQLTable(
        items,
        [Column('id'), Column('team', options=True), Column('active', options=True)],
        vector_search=VectorSearch('v', 3, distance='l2', top_k=3),
        full_text_search=FullTextSearch(at_position),
    )
    loaded(session, FUSION_ROWS)
    params = request('id', 'team', 'active', searchPanes={'team': ['red']}, searchPanesLast='team', **CASCADE)
    response = panes.fetch_sync(params, session, **nearest(ORIGIN), **fused_text('kiwi'))
    assert ids(response) == [2, 5, 3]
    lists = {
        name: {entry['value']: (entry['total'], entry['count']) for entry in entries}
        for name, entries in listed(response).items()
    }
    assert lists == {
        'team': {'blue': (2, 2), 'red': (4, 1)},
        'active': {'true': (3, 2), 'false': (2, 0), None: (1, 1)},
    }


@ON_PGVECTOR
def test_two_query_texts_share_one_cached_total_and_each_is_counted(session: Session):
    """PRD-F50, PRD-C8, PRD-C15: a query text is a filter as a query vector is, so under a cached total its
    `recordsFiltered` is the rows kept, and no cache key holds it: a request without either, one with the vector alone
    and two with different texts put one total under one key. Catches a total cached per text, and the fused count
    answered by the cached total."""
    store = Store()
    table = fusing(total_cache=store)
    loaded(session, FUSION_ROWS)
    answers = [
        table.fetch_sync(request(*ITEM_NAMES), session, cache_namespace='app', **extra)
        for extra in (
            {},
            nearest(ORIGIN),
            {**nearest(ORIGIN), **fused_text('kiwi')},
            {**nearest(ORIGIN), **fused_text('fig')},
        )
    ]
    assert [(answer.recordsTotal, answer.recordsFiltered, ids(answer)) for answer in answers] == [
        (6, 6, [1, 2, 3, 4, 5, 6]),
        (6, 3, [4, 2, 3]),
        (6, 3, [2, 4, 1]),
        (6, 3, [4, 3, 2]),
    ]
    assert store.puts == 1
    assert len(set(store.keys)) == 1


#: PRD-F50's reading of a query text, as the search text is read (PRD-F14, PRD-F15): text the user's mistake makes
#: refused with its code, and text at each bound answered
REFUSED_TEXTS = [
    pytest.param('ki\x07wi', 'invalid_character', id='a control character'),
    pytest.param(' \t ', 'invalid_character', id='a tab that trimming would leave nothing of'),
    pytest.param('k' * 1001, 'value_too_long', id='1,001 code points'),
    pytest.param(' ' * 1001, 'value_too_long', id='1,001 spaces, measured before trimming'),
]
ANSWERED_TEXTS = [
    pytest.param('k' * 1000, id='1,000 code points, past the search box'),
    pytest.param('\U0001f95d' * 1000, id='1,000 code points of two UTF-16 units each'),
    pytest.param('kiwi\r\nfig\n', id='CR and LF'),
    pytest.param(' '.join(['kiwi'] * 17), id="17 words, past the search's cap"),
]


@ON_PGVECTOR
@pytest.mark.parametrize(('words', 'code'), REFUSED_TEXTS)
async def test_a_users_mistake_in_a_query_text_is_answered_before_any_statement(
    session: Session, async_session: AsyncSession, words: str, code: str
):
    """PRD-F50, PRD-F14, PRD-F15, PRD-A6, PRD-C11: a query text is read as the search text is, so a control character
    (a tab too, though trimming would leave no text) is answered `invalid_character` and more than 1,000 code points
    (#645; spaces too, measured before trimming) `value_too_long`, through `fetch_sync` and `fetch`, with no row and no
    statement sent (neither the nearest rows nor the text half). Catches the text unchecked (its half run, or the
    database's error), a text trimmed before it is read, and a statement run before the refusal."""
    table = fusing()
    loaded(session, FUSION_ROWS)
    sent: list[str] = []
    event.listen(session.get_bind(), 'before_cursor_execute', lambda *args: sent.append(args[2]))
    event.listen(async_session.get_bind(), 'before_cursor_execute', lambda *args: sent.append(args[2]))
    responses = [
        table.fetch_sync(request(*ITEM_NAMES), session, **nearest(ORIGIN), **fused_text(words)),
        await table.fetch(request(*ITEM_NAMES), async_session, **nearest(ORIGIN), **fused_text(words)),
    ]
    assert [(response.errorCode, response.data) for response in responses] == [(code, [])] * 2
    assert sent == []


@ON_PGVECTOR
@pytest.mark.parametrize('words', ANSWERED_TEXTS)
async def test_a_query_text_at_each_bound_of_the_search_texts_reading_is_answered(
    session: Session, async_session: AsyncSession, words: str
):
    """PRD-F50, PRD-F14, PRD-F15: the other side of each refusal above is answered through `fetch_sync` and `fetch`:
    1,000 code points (of two UTF-16 units each too), past the search box's 255, CR and LF, and 17 words, since
    PRD-F50 reads no cap of words. Catches the bound off by one, counted in UTF-16 units, CR or LF taken for a control
    character, and the search's cap of 16 words applied to the text (`too_many_words`)."""
    table = fusing()
    loaded(session, FUSION_ROWS)
    responses = [
        table.fetch_sync(request(*ITEM_NAMES), session, **nearest(ORIGIN), **fused_text(words)),
        await table.fetch(request(*ITEM_NAMES), async_session, **nearest(ORIGIN), **fused_text(words)),
    ]
    assert [(response.errorCode, response.error) for response in responses] == [(None, None)] * 2


@ON_PGVECTOR
@pytest.mark.parametrize('words', ['', '   ', ' \r\n '])
async def test_a_query_text_empty_once_trimmed_answers_as_the_query_vector_alone(
    session: Session, async_session: AsyncSession, words: str
):
    """PRD-F50: a query text that is empty once trimmed is no text: beside a query vector, `fetch_sync` and `fetch`
    answer as with the vector alone, the nearest rows 4, 2, 3. Catches an empty text run as a text half (which matches
    every label under `at_position`, so row 1 enters), and one refused."""
    table = fusing()
    loaded(session, FUSION_ROWS)
    params = request(*ITEM_NAMES)
    alone = table.fetch_sync(params, session, **nearest(ORIGIN))
    precondition(alone.error is None and [row['id'] for row in alone.data] == [4, 2, 3], f'{alone}')
    responses = [
        table.fetch_sync(params, session, **nearest(ORIGIN), **fused_text(words)),
        await table.fetch(params, async_session, **nearest(ORIGIN), **fused_text(words)),
    ]
    for response in responses:
        assert response.model_dump_json() == alone.model_dump_json()


@ON_PGVECTOR
@pytest.mark.parametrize(
    'column_search', [pytest.param({}, id='no filter'), pytest.param({'team': {'value': 'red'}}, id='a column search')]
)
async def test_djangotable_fuses_a_query_text_as_sqltable_does(
    session: Session, django_configured: None, column_search: dict[str, dict[str, Any]]
):
    """PRD-F50: DjangoTable over `VecItem`, on Django's alias `reference` (the leg's database), with `at_position` in
    Django's expressions, answers `kiwi` beside the query vector through `fetch_sync` and `fetch` as SQLTable does
    (the whole answer), without a filter (a row without a vector enters by its text) and under a column search; its
    query is given the text itself. Catches DjangoTable without the keywords, its text half built over the QuerySet
    without the filters or without the rows that hold no vector, and the query given anything but the text."""
    from asgiref.sync import sync_to_async
    from django.db import connections

    from datatables_backend.django import DjangoTable
    from tests.djangoapp.models import VecItem

    precondition(DJANGO_ON_POSTGRESQL, "Django's alias `reference` is not the leg's PostgreSQL database")
    declaration = VectorSearch('v', 3, distance='l2', top_k=3)
    loaded(session, FUSION_ROWS)
    params = request(*ITEM_NAMES, column_search=column_search)
    expected = fusing().fetch_sync(params, session, **nearest(ORIGIN), **fused_text('kiwi'))
    precondition(expected.error is None, f"SQLTable's answer is an error: {expected.error}")
    recorded = Recorded(django_at_position)
    rows = VecItem.objects.using('reference').all()
    try:  # Django keeps a connection per thread: the one sync_to_async's thread opens is closed at the end
        django = await sync_to_async(
            lambda: DjangoTable(
                VecItem, ITEM_COLUMNS, vector_search=declaration, full_text_search=FullTextSearch(recorded)
            )
        )()
        synced = await sync_to_async(lambda: django.fetch_sync(params, rows, **nearest(ORIGIN), **fused_text('kiwi')))()
        fetched = await django.fetch(params, rows, **nearest(ORIGIN), **fused_text('kiwi'))
    finally:
        await sync_to_async(connections.close_all)()
    for answered in (synced, fetched):
        assert answered.model_dump_json() == expected.model_dump_json()
    # once when the table is built, to check what it returns (PRD-F50), then with the text on each request
    assert set(recorded.given[1:]) == {'kiwi'}, recorded.given


@ON_PGVECTOR
async def test_the_usage_guides_djangotable_recipe_as_printed_finds_a_sentence_by_any_of_its_words(
    session: Session, django_configured: None
):
    """PRD-F50 (#645): docs/usage.md's DjangoTable `by_words`, run as printed over `VecItem` with `search_vector` the
    table's annotation `SearchVector('label')`, ranks a sentence that holds `kiwi` among words no label holds by any
    of its words, a text alone of `top_k` 3: the rows whose label says `kiwi`, best score first (`KIWI_RANKED`: 3, 1,
    5), through `fetch_sync` on Django's alias `reference`, and a text whose word comes after 255 spaces alike; a text
    of PostgreSQL's query syntax is answered. Catches the recipe that asks for every word (`search_type='websearch'`,
    which matches no row for a sentence), a score that is constant (1, 3, 5), negated (5, 1, 3) or of another field,
    one that raises on a user's text, and a guide whose recipe no longer runs as printed."""
    from asgiref.sync import sync_to_async
    from django.contrib.postgres.search import SearchVector
    from django.db import connections

    from datatables_backend.django import DjangoTable
    from tests.djangoapp.models import VecItem

    precondition(DJANGO_ON_POSTGRESQL, "Django's alias `reference` is not the leg's PostgreSQL database")
    blocks = [each for each in re.findall(r'```python\n(.*?)```', USAGE, re.DOTALL) if 'dict.fromkeys' in each]
    precondition(len(blocks) == 1, f'{len(blocks)} blocks of the DjangoTable recipe')
    recipe: dict[str, Any] = {'__name__': 'recipe', 'Document': VecItem, 'columns': ITEM_COLUMNS}
    exec(compile(blocks[0].split('documents = DjangoTable(')[0], 'docs/usage.md', 'exec'), recipe)  # noqa: S102
    loaded(session, KIWI_RANKED)
    rows = VecItem.objects.using('reference').all()
    try:  # Django keeps a connection per thread: the one sync_to_async's thread opens is closed at the end
        table = await sync_to_async(
            lambda: DjangoTable(
                VecItem,
                ITEM_COLUMNS,
                annotations={'search_vector': SearchVector('label', config='english')},
                full_text_search=FullTextSearch(recipe['by_words'], top_k=3),
            )
        )()
        found = await sync_to_async(lambda: table.fetch_sync(request(*ITEM_NAMES), rows, query_text=KIWI_SENTENCE))()
        odd = await sync_to_async(lambda: table.fetch_sync(request(*ITEM_NAMES), rows, query_text="a & 'b' !c:*"))()
        late = await sync_to_async(lambda: table.fetch_sync(request(*ITEM_NAMES), rows, query_text=LATE_WORD))()
    finally:
        await sync_to_async(connections.close_all)()
    assert (ids(found), found.recordsFiltered) == ([3, 1, 5], 3)
    assert odd.errorCode is None, odd.error
    assert ids(late) == [3, 1, 5]


def django_chunk_words(text: str) -> tuple[Any, Any]:
    """`chunk_words` in Django's expressions over `VecPassage`'s own field `search_vector` (#678): the same match and
    cover density rank, built with the text on each request."""
    from django.contrib.postgres.search import SearchQuery
    from django.contrib.postgres.search import SearchRank
    from django.db.models import F
    from django.db.models import Q

    query = SearchQuery(text, config='simple', search_type='websearch')
    return Q(search_vector=query), SearchRank(F('search_vector'), query, cover_density=True)


def child_texts_loaded(session: Session, table: TextClause, passages: list[tuple[int, int, str]]) -> None:
    """`FUSION_ROWS` in `items`, and ``passages`` (key, parent, body) in the child table ``table`` creates, committed."""
    loaded(session, FUSION_ROWS)
    session.execute(table)
    session.execute(
        chunk_texts.insert(), [{'id': key, 'parent_id': owner, 'body': body} for key, owner, body in passages]
    )
    session.commit()


@ON_PGVECTOR
async def test_djangotable_ranks_each_row_by_its_best_child_tsvector_alone_and_fused_as_sqltable_does(
    session: Session, django_configured: None
):
    """#678, PRD-F50 over a child table on PostgreSQL: DjangoTable over `VecItem` with `child_text='chunks'` (its
    reverse foreign key from `VecPassage`) and `django_chunk_words`, over the passage's own `search_vector`, answers
    `kiwi` through `fetch_sync` and `fetch` on Django's alias `reference` as SQLTable with `ChildText` and
    `chunk_words` answers it over the same rows (the whole answer): fused with the query vector 4, 3, 2, and alone 3, 2,
    4 (`CHILD_WORDS`' best ranks, asserted first on SQLTable's answer). PostgreSQL adds to the other legs' tests
    (tests/test_django.py) its tsvector, Django's `SearchRank` and its own rules for a grouped statement. Catches
    DjangoTable's child texts refused on PostgreSQL or with a query vector, `SearchRank`'s score grouped in a
    statement PostgreSQL refuses, a row ranked by its worst or its first passage or repeated per passage, the fusion
    taken by passage, and the text half of either request read otherwise than SQLTable's."""
    from asgiref.sync import sync_to_async
    from django.db import connections

    from datatables_backend.django import DjangoTable
    from tests.djangoapp.models import VecItem

    precondition(DJANGO_ON_POSTGRESQL, "Django's alias `reference` is not the leg's PostgreSQL database")
    child_texts_loaded(session, CHUNK_TEXTS_TABLE, CHILD_WORDS)
    declaration = VectorSearch('v', 3, distance='l2', top_k=3)
    by_rows = SQLTable(
        items,
        ITEM_COLUMNS,
        vector_search=declaration,
        full_text_search=FullTextSearch(chunk_words),
        child_text=child_text(),
    )
    cases = [({**nearest(ORIGIN), **fused_text('kiwi')}, [4, 3, 2]), (fused_text('kiwi'), [3, 2, 4])]
    expected = [by_rows.fetch_sync(request(*ITEM_NAMES), session, **extra) for extra, _ in cases]
    precondition([ids(answer) for answer in expected] == [keys for _, keys in cases], f"SQLTable's answers: {expected}")
    rows = VecItem.objects.using('reference').all()
    answers: list[Any] = []
    try:  # Django keeps a connection per thread: the one sync_to_async's thread opens is closed at the end
        table = await sync_to_async(
            lambda: DjangoTable(
                VecItem,
                ITEM_COLUMNS,
                vector_search=declaration,
                full_text_search=FullTextSearch(django_chunk_words),
                **by_child_text('chunks'),
            )
        )()
        for extra, _ in cases:
            answers.append(
                await sync_to_async(lambda extra=extra: table.fetch_sync(request(*ITEM_NAMES), rows, **extra))()
            )
            answers.append(await table.fetch(request(*ITEM_NAMES), rows, **extra))
    finally:
        await sync_to_async(connections.close_all)()
    assert [answer.model_dump_json() for answer in answers] == [
        answer.model_dump_json() for answer in expected for _ in range(2)
    ]


#: The heading of docs/usage.md's section on a child table's texts on `DjangoTable` (#678), whose one Python block that
#: holds `child_text=` is the recipe: a callable `by_chunk_words` and a `DjangoTable(Document, columns, ...)` over it
CHILD_TEXT_SECTION = "### Over a child table's texts on Django"
#: `chunk_texts` with `words` generated in the english configuration, which the guide's Django recipes read words in
ENGLISH_CHUNK_TEXTS_TABLE = text(
    'CREATE TABLE dtb_test_vec_chunks (id integer PRIMARY KEY, parent_id integer, body text, '
    "words tsvector GENERATED ALWAYS AS (to_tsvector('english', body)) STORED)"
)
#: Passages of `FUSION_ROWS`' rows: row 6's second says `kiwi` three times, row 3's once, so a constant score's order
#: (the key's) is not theirs; rows 1 and 5, whose own labels say `kiwi`, have passages without it
SENTENCE_PASSAGES = [
    (61, 6, 'a fig'),
    (62, 6, 'kiwi and kiwi and kiwi'),
    (31, 3, 'one kiwi'),
    (11, 1, 'a plum'),
    (51, 5, 'figs'),
]


class Built:
    """A stand-in for `DjangoTable` in the guide's recipe: it keeps the keywords the recipe builds its table with."""

    def __init__(self) -> None:
        self.keywords: list[dict[str, Any]] = []

    def __call__(self, *args: Any, **keywords: Any) -> None:
        self.keywords.append(keywords)


@ON_PGVECTOR
async def test_the_usage_guides_djangotable_child_text_recipe_as_printed_finds_a_row_by_its_childs_words(
    session: Session, django_configured: None
):
    """#678, PRD-F50: docs/usage.md's DjangoTable recipe over a child table's texts (`CHILD_TEXT_SECTION`), run as
    printed with `Document` the model `VecItem` and `DjangoTable` a stand-in that keeps its keywords, declares
    `full_text_search` and `child_text`; DjangoTable over `VecItem` built with those two, whose `chunks` are its
    passages, ranks a sentence that holds `kiwi` among words no passage holds by the passages' words, a text alone
    through `fetch_sync` on Django's alias `reference`: row 6 (its second passage says `kiwi` three times) before row 3
    (once), `recordsFiltered` 2, and neither row 1 nor 5, whose own labels say `kiwi` and whose passages do not; a text
    of PostgreSQL's query syntax is answered. Catches a guide without the recipe or whose recipe no longer runs as
    printed, one that asks for every word (no row for a sentence), whose score is constant or negated (3, 6), and one
    that raises on a user's text."""
    from asgiref.sync import sync_to_async
    from django.db import connections

    from datatables_backend.django import DjangoTable
    from tests.djangoapp.models import VecItem

    precondition(DJANGO_ON_POSTGRESQL, "Django's alias `reference` is not the leg's PostgreSQL database")
    precondition(f'\n{CHILD_TEXT_SECTION}\n' in USAGE, f'docs/usage.md has no section {CHILD_TEXT_SECTION!r}')
    section = re.split(r'\n#{2,4} ', USAGE.split(f'\n{CHILD_TEXT_SECTION}\n', 1)[1], maxsplit=1)[0]
    blocks = [each for each in re.findall(r'```python\n(.*?)```', section, re.DOTALL) if 'child_text=' in each]
    precondition(len(blocks) == 1, f'{len(blocks)} blocks of the DjangoTable recipe over child texts')
    built = Built()
    recipe: dict[str, Any] = {
        '__name__': 'recipe',
        'Document': VecItem,
        'columns': ITEM_COLUMNS,
        'DjangoTable': built,
        'FullTextSearch': FullTextSearch,
        'VectorSearch': VectorSearch,
    }
    exec(compile(blocks[0], 'docs/usage.md', 'exec'), recipe)  # noqa: S102
    precondition(len(built.keywords) == 1, f'the recipe builds {len(built.keywords)} tables')
    declared: dict[str, Any] = {name: built.keywords[0].get(name) for name in ('full_text_search', 'child_text')}
    child_texts_loaded(session, ENGLISH_CHUNK_TEXTS_TABLE, SENTENCE_PASSAGES)
    rows = VecItem.objects.using('reference').all()
    try:  # Django keeps a connection per thread: the one sync_to_async's thread opens is closed at the end
        table = await sync_to_async(lambda: DjangoTable(VecItem, ITEM_COLUMNS, **declared))()
        found = await sync_to_async(lambda: table.fetch_sync(request(*ITEM_NAMES), rows, query_text=KIWI_SENTENCE))()
        odd = await sync_to_async(lambda: table.fetch_sync(request(*ITEM_NAMES), rows, query_text="a & 'b' !c:*"))()
    finally:
        await sync_to_async(connections.close_all)()
    assert (ids(found), found.recordsFiltered) == ([6, 3], 2)
    assert odd.errorCode is None, odd.error


@ON_PGVECTOR
async def test_djangotable_shares_one_cached_total_across_query_texts(session: Session, django_configured: None):
    """PRD-F50, PRD-C15: on DjangoTable too no cache key holds the query text: a request with the vector alone and
    two with different texts put one total under one key, and each counts its own fused rows. Catches the text bound
    into the rows' source, which every statement reads, so each text keys a total (and the lists) of its own."""
    from asgiref.sync import sync_to_async
    from django.db import connections

    from datatables_backend.django import DjangoTable
    from tests.djangoapp.models import VecItem

    precondition(DJANGO_ON_POSTGRESQL, "Django's alias `reference` is not the leg's PostgreSQL database")
    loaded(session, FUSION_ROWS)
    store = Store()
    rows = VecItem.objects.using('reference').all()
    texts = ({}, fused_text('kiwi'), fused_text('fig'))
    try:
        django = await sync_to_async(
            lambda: DjangoTable(
                VecItem,
                ITEM_COLUMNS,
                vector_search=VectorSearch('v', 3, distance='l2', top_k=3),
                full_text_search=FullTextSearch(django_at_position),
                total_cache=store,
            )
        )()
        answers = [
            await sync_to_async(
                lambda extra=extra: django.fetch_sync(
                    request(*ITEM_NAMES), rows, **nearest(ORIGIN), cache_namespace='app', **extra
                )
            )()
            for extra in texts
        ]
    finally:
        await sync_to_async(connections.close_all)()
    assert [(answer.recordsTotal, answer.recordsFiltered, ids(answer)) for answer in answers] == [
        (6, 3, [4, 2, 3]),
        (6, 3, [2, 4, 1]),
        (6, 3, [4, 3, 2]),
    ]
    assert store.puts == 1
    assert len(set(store.keys)) == 1


# -- a filter whose rows lie far from the query: probe, exact up to a ceiling, the index above it (PRD-C21, #704) -----

#: The settings an EXPLAIN here runs under: a vector index that can serve a statement then does
PLANNED = {'enable_seqscan': 'off', 'enable_sort': 'off', 'enable_bitmapscan': 'off'}
#: No index serves a draw of the request's transaction, so a probe reads the true nearest rows on every build
SORTED = {'enable_indexscan': 'off'}
#: Under these a statement PostgreSQL can run in parallel is planned so, however few its rows: a distance costs much,
#: and a row sent from a worker something, so that workers sort their own where they can
PARALLEL = {
    'max_parallel_workers_per_gather': '2',
    'parallel_setup_cost': '0',
    'parallel_tuple_cost': '1',
    'cpu_operator_cost': '10',
    'min_parallel_table_scan_size': '0',
    'enable_indexscan': 'off',
    'enable_bitmapscan': 'off',
}
L2_INDEX = text('CREATE INDEX dtb_test_vec_items_v ON dtb_test_vec_items USING hnsw (v vector_l2_ops)')
HALFVEC_L2_INDEX = text(
    'CREATE INDEX dtb_test_vec_items_v ON dtb_test_vec_items USING hnsw ((CAST(v AS halfvec(3))) halfvec_l2_ops)'
)
CHUNKS_L2_INDEX = text(
    'CREATE INDEX dtb_test_vec_chunks_embedding ON dtb_test_vec_chunks USING hnsw (embedding vector_l2_ops)'
)
#: The query of rows on a line (`on_a_line`): under l2 a row's distance is its key
ORIGIN_QUERY = [0, 0, 0]
#: 40 `crimson` rows pointing away from `QUERY` beside 200 `blue` ones near it, no two vectors equal
AWAY = [item(key, 'crimson', [-200, key, 1]) for key in range(1, 41)]
ABOUT = [item(key, 'blue', [200, key - 100, 1]) for key in range(101, 301)]
CRIMSON = {'team': {'value': 'crimson'}}


def lowered(
    monkeypatch: pytest.MonkeyPatch, *, bound: int, probe_rows: int | None = None, ceiling: int | None = 1_000
) -> None:
    """The module constants of a search by meaning, lowered so that a small table reaches every branch: the bound
    `max_exact_rows=None` means, the rows a probe reads (1,000 where None) and the most matching rows answered exactly
    above the bound (the library's own where None)."""
    monkeypatch.setattr(columns_module, 'DEFAULT_MAX_EXACT_ROWS', bound)
    if ceiling is not None:
        monkeypatch.setattr(vector_module, 'EXACT_CEILING', ceiling)
    if probe_rows is not None:
        monkeypatch.setattr(vector_module, 'PROBE_ROWS', probe_rows)


def recorded(*binds: Any) -> list[tuple[str, Any]]:
    """Every statement sent on ``binds`` from here on, with its parameters (`explainable`)."""
    sent: list[tuple[str, Any]] = []
    for bind in binds:
        event.listen(bind, 'before_cursor_execute', lambda *args: sent.append(explainable(args[2], args[3])))
    return sent


def explainable(statement: str, parameters: Any) -> tuple[str, Any]:
    """A statement as the sync engine can explain it: asyncpg's, whose parameters are numbered (`$1::INTEGER`), with
    its values written in, and no parameters; any other as it was sent."""
    numbered = re.compile(r'\$(\d+)::')
    if not numbered.search(statement):
        return statement, parameters
    return numbered.sub(lambda found: f'{written(parameters[int(found[1]) - 1])}::', statement), {}


def written(value: Any) -> str:
    """A bound value as PostgreSQL reads it in a statement's text."""
    if isinstance(value, list):
        return f'ARRAY[{", ".join(map(written, value))}]'
    if isinstance(value, str):
        return "'" + value.replace("'", "''") + "'"
    return 'NULL' if value is None else str(value)


def plan_of(session: Session, statement: str, parameters: Any, settings: dict[str, str]) -> str:
    """PostgreSQL's plan of a statement as it was sent, under ``settings``, on a connection of its own."""
    with session.get_bind().engine.connect() as connection:
        set_locally(connection, settings)
        # without parameters the driver leaves a `%` in the text as it is
        options = {'no_parameters': not parameters}
        plan = connection.exec_driver_sql('EXPLAIN ' + statement, parameters, execution_options=options)
        return '\n'.join(plan.scalars())


def limits(statement: str, parameters: Any) -> set[int]:
    """The row limits of a statement as it was sent; Django's connection is sent each value in parentheses."""
    named = [parameters[name] for name in re.findall(r'LIMIT \(?%\((\w+)\)s', statement)]
    return {int(each) for each in [*named, *re.findall(r'LIMIT \(?(\d+)', statement)]}


def drawn_as(session: Session, statement: str, parameters: Any, probe_rows: int, index: str) -> str:
    """The kind of a statement ordered by a distance (`steps`)."""
    if index not in plan_of(session, statement, parameters, PLANNED):
        return 'exact'
    return 'probe' if probe_rows in limits(statement, parameters) else 'index'


#: What a statement that reads the catalogue is, by what it names
CATALOGUE_STEPS = (('pg_index', 'indexes'), ('current_setting', 'settings'))


def steps(
    session: Session, sent: list[tuple[str, Any]], *, probe_rows: int = 1_000, index: str = 'dtb_test_vec_items_v'
) -> list[str]:
    """What a request did to draw its keys, in order: `count N` for a count cut at N rows; for a statement ordered by a
    distance, `exact` where the vector index ``index`` cannot serve it (by its plan), else `probe` where it reads
    ``probe_rows`` rows and `index` where not; `indexes` for the lookup of the vector
    column's indexes in the catalogue, and `settings` for the reading after a short draw. The total, the page
    (without a distance column) and pane counts are left out."""
    taken: list[str] = []
    for statement, parameters in list(sent):  # a copy: each EXPLAIN is recorded too
        if '<->' in statement or '<=>' in statement:
            taken.append(drawn_as(session, statement, parameters, probe_rows, index))
        elif catalogue := [step for marker, step in CATALOGUE_STEPS if marker in statement]:
            taken += catalogue
        elif 'count(' in statement and limits(statement, parameters):
            taken.append(f'count {max(limits(statement, parameters))}')
    return taken


def approximate_answers(caplog: pytest.LogCaptureFixture) -> list[dict[str, Any]]:
    """The `extra` of each record of the event `datatables_nearest_rows_approximate` (PRD-C21), each asserted to be a
    WARNING of the library's logger."""
    told = [record for record in caplog.records if record.msg == 'datatables_nearest_rows_approximate']
    assert all((record.name, record.levelname) == ('datatables_backend', 'WARNING') for record in told), told
    return [{key: value for key, value in vars(record).items() if key not in RECORD_ATTRIBUTES} for record in told]


def on_a_line(rows: int, crimson: Callable[[int], bool]) -> list[dict[str, Any]]:
    """``rows`` rows at `[key, 0, 0]`, so that under l2 from the origin the key is the rank; `crimson` where
    ``crimson`` says so, `blue` elsewhere."""
    return [item(key, 'crimson' if crimson(key) else 'blue', [key, 0, 0]) for key in range(1, rows + 1)]


def lined(session: Session, rows: list[dict[str, Any]], index: TextClause = L2_INDEX) -> None:
    """`items` loaded with ``rows`` and ``index``."""
    loaded(session, rows)
    session.execute(index)
    session.commit()


async def both(  # noqa: PLR0913, PLR0917  # fixtures and the cases of the table
    table: SQLTable,
    params: DTParams,
    session: Session,
    async_session: AsyncSession,
    settings: dict[str, str],
    query: list[int],
    **options: Any,
) -> tuple[list[Any], list[tuple[str, Any]], list[tuple[str, Any]]]:
    """`fetch_sync`'s and `fetch`'s answers in transactions with ``settings``, and what each sent."""
    set_locally(session, settings)
    await set_locally_async(async_session, settings)
    by_sync = recorded(session.get_bind())
    by_async = recorded(async_session.get_bind())
    synced = table.fetch_sync(params, session, **options, **nearest(query))
    fetched = await table.fetch(params, async_session, **options, **nearest(query))
    return [synced, fetched], list(by_sync), list(by_async)


@ON_PGVECTOR
async def test_an_index_over_the_rows_with_a_vector_alone_serves_the_draw_above_an_explicit_bound(
    session: Session, async_session: AsyncSession
):
    """PRD-C21: with `max_exact_rows` 5, the draw of a request over 8 rows with a vector and one without is one an HNSW
    index `WHERE v IS NOT NULL` serves (by its plan), and answers the 3 nearest, through `fetch_sync` and `fetch`.
    Catches a draw that does not say it reads the rows with a vector alone, for which PostgreSQL can use no such
    index."""
    index = text(f'{L2_INDEX.text} WHERE v IS NOT NULL')
    lined(session, [*on_a_line(8, lambda _: True), item(9, 'crimson', None)], index)
    table = searching(distance='l2', top_k=3, max_exact_rows=5)
    responses, *sent = await both(table, request(*ITEM_NAMES), session, async_session, BOTH_ON, ORIGIN_QUERY)
    for response in responses:
        assert (response.error, ids(response)) == (None, [1, 2, 3])
    assert [steps(session, each) for each in sent] == [['count 6', 'index']] * 2


@ON_PGVECTOR
@pytest.mark.parametrize(
    ('arrives', 'settings'),
    [
        pytest.param('column search', SCAN_CUT, id='column search, scan cut'),
        pytest.param('column search', SCAN_OFF, id='column search, iterative scan off'),
        pytest.param('scope', SCAN_CUT, id='scope alone'),
        pytest.param('base filter', SCAN_OFF, id='base filter alone, iterative scan off'),
    ],
)
async def test_a_far_filter_is_answered_exactly_where_the_index_draw_loses_its_rows(  # noqa: PLR0913, PLR0917  # fixtures and the cases of the table
    session: Session,
    async_session: AsyncSession,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    arrives: str,
    settings: dict[str, str],
):
    """PRD-C21 (#704): above the bound, a filter whose 40 rows lie away from the query, as a column search, a scope
    alone or a base filter alone: the probe of the index finds none of them, so they are counted and answered exactly,
    the true 3 nearest, through `fetch_sync` and `fetch`, on an index whose own filtered draw loses them (asserted on
    the same build first), with its iterative scan cut short or off. No WARNING, no `SchemaError`, no pgvector setting.
    Catches the index's answer kept for a filtered request, a scope or base filter not taken for a filter, a probe
    that applies the filter before the nearest rows are picked, and a probe's miss answered with the few it found."""
    lowered(monkeypatch, bound=10, probe_rows=20)
    options: dict[str, Any] = {'base_filter': items.c.team == 'crimson'} if arrives == 'base filter' else {}
    table = SQLTable(items, ITEM_COLUMNS, vector_search=VectorSearch('v', 3, top_k=3), **options)
    fetching: dict[str, Any] = {'scope': items.c.team == 'crimson'} if arrives == 'scope' else {}
    loaded(session, [*AWAY, *ABOUT], index=True)
    expected = exact(AWAY, QUERY, 3)
    rebuilt_until(
        session,
        'dtb_test_vec_items_v',
        lambda: session.execute(PLAIN_DRAW, {'team': 'crimson', 'q': vector_literal(QUERY), 'k': 3}).scalars().all(),
        lambda cut: list(cut) != expected,
        settings,
    )
    params = request(*ITEM_NAMES, column_search=CRIMSON if arrives == 'column search' else None)
    caplog.set_level(logging.DEBUG, logger='datatables_backend')
    responses, by_sync, by_async = await both(table, params, session, async_session, settings, QUERY, **fetching)
    for response in responses:
        assert (response.error, ids(response), response.recordsFiltered) == (None, expected, 3)
    for sent in (by_sync, by_async):
        assert steps(session, sent, probe_rows=20) == ['count 11', 'indexes', 'probe', 'count 1001', 'exact']
        assert statements_setting_pgvector([statement for statement, _ in sent]) == []
    assert (short_answers(caplog), approximate_answers(caplog)) == ([], [])


@ON_PGVECTOR
@pytest.mark.parametrize(
    ('crimson', 'expected'),
    [
        pytest.param(lambda key: key <= 40, [1, 2, 3], id="rows of the query's region"),
        pytest.param(lambda key: key % 3 == 0, [3, 6, 9], id='rows spread over every distance'),
    ],
)
async def test_a_filter_the_probe_serves_sends_no_second_count_and_no_exact_draw(
    session: Session,
    async_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    crimson: Callable[[int], bool],
    expected: list[int],
):
    """PRD-C21 (#704): above the bound, a filter whose rows lie near the query, or anywhere: at least `top_k` of the
    probe's 60 rows survive it, and the nearest of them are the answer, in five statements (total, count, the
    lookup of the index, probe, page). The request sent again sends its probe with another
    text (#609). Catches every filtered request answered exactly or counted to the ceiling, whose cost grows with the
    rows the filters leave, the filtered index draw kept in place of the probe, and a probe a driver prepares and
    PostgreSQL then plans without the index."""
    lowered(monkeypatch, bound=5, probe_rows=60)
    lined(session, on_a_line(200, crimson))
    table = searching(distance='l2', top_k=3)
    params = request(*ITEM_NAMES, column_search=CRIMSON)
    responses, by_sync, by_async = await both(table, params, session, async_session, SORTED, ORIGIN_QUERY)
    for response in responses:
        assert (ids(response), response.recordsFiltered) == (expected, 3)
    for sent in (by_sync, by_async):
        assert len(sent) == 5, sent
        assert steps(session, sent, probe_rows=60) == ['count 6', 'indexes', 'probe']
    again = recorded(session.get_bind())
    assert ids(table.fetch_sync(params, session, **nearest(ORIGIN_QUERY))) == expected
    first, second = (s for s, _ in [*by_sync, *again] if 'dtb_probe' in s and not s.startswith('EXPLAIN'))
    assert first != second


@ON_PGVECTOR
@pytest.mark.parametrize(
    ('first', 'taken'),
    [
        pytest.param(998, ['count 6', 'indexes', 'probe'], id='exactly top_k survive'),
        pytest.param(999, ['count 6', 'indexes', 'probe', 'count 501', 'exact'], id='one fewer'),
    ],
)
async def test_the_probe_answers_only_when_top_k_of_its_thousand_rows_survive(
    session: Session,
    async_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    first: int,
    taken: list[str],
):
    """PRD-C21 (#704): the probe reads 1,000 rows. With the filter's rows ranked from the 998th, exactly `top_k` (3)
    are among them and the probe answers; from the 999th, two are, so the request goes on to exact. Catches a probe of
    another size (999 or 1,001 rows flip a case), `>` for `>=`, and a probe that answers with fewer than `top_k`."""
    lowered(monkeypatch, bound=5, ceiling=500)
    lined(session, on_a_line(1_200, lambda key: first <= key < first + 12))
    table = searching(distance='l2', top_k=3)
    params = request(*ITEM_NAMES, column_search=CRIMSON)
    responses, by_sync, by_async = await both(table, params, session, async_session, SORTED, ORIGIN_QUERY)
    for response in responses:
        assert ids(response) == [first, first + 1, first + 2]
    for sent in (by_sync, by_async):
        assert steps(session, sent) == taken


@ON_PGVECTOR
@pytest.mark.parametrize(
    ('top_k', 'ceiling', 'taken', 'warned'),
    [
        pytest.param(100, 500, ['count 121', 'indexes', 'probe'], 0, id='top_k 100 probes'),
        pytest.param(101, 500, ['count 121', 'count 501', 'exact'], 0, id='top_k 101 does not'),
        pytest.param(101, 149, ['count 121', 'count 150', 'index'], 2, id='top_k 101 above the ceiling'),
        pytest.param(101, None, ['count 121', 'count 500001', 'exact'], 0, id='the ceiling is 500,000 rows'),
    ],
)
async def test_above_a_top_k_of_one_hundred_there_is_no_probe(  # noqa: PLR0913, PLR0917  # fixtures and the cases of the table
    session: Session,
    async_session: AsyncSession,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    top_k: int,
    ceiling: int | None,
    taken: list[str],
    warned: int,
):
    """PRD-C21 (#704): a `top_k` of at most 100 probes; at 101 the matching rows are counted up to the ceiling at once
    and answered exactly, or above it by the index with the WARNING. Unless lowered, the ceiling is 500,000 rows, so
    the count is cut at 500,001. Catches the limit off by one, another ceiling than the stated one, and the ceiling
    or the WARNING reached only through a probe's miss."""
    lowered(monkeypatch, bound=120, ceiling=ceiling)
    lined(session, on_a_line(180, lambda key: key <= 150))
    table = searching(distance='l2', top_k=top_k)
    params = request(*ITEM_NAMES, column_search=CRIMSON, length=top_k)
    caplog.set_level(logging.DEBUG, logger='datatables_backend')
    responses, by_sync, by_async = await both(table, params, session, async_session, SORTED, ORIGIN_QUERY)
    for response in responses:
        assert ids(response) == list(range(1, top_k + 1))
    for sent in (by_sync, by_async):
        assert steps(session, sent) == taken
    assert len(approximate_answers(caplog)) == warned


@ON_PGVECTOR
@pytest.mark.parametrize(
    ('ceiling', 'taken', 'warned'),
    [
        pytest.param(30, ['count 6', 'indexes', 'probe', 'count 31', 'exact'], 0, id='exactly the ceiling'),
        pytest.param(29, ['count 6', 'indexes', 'probe', 'count 30', 'index'], 1, id='one more'),
    ],
)
async def test_above_the_ceiling_the_index_answers_and_one_warning_per_request_says_so(  # noqa: PLR0913, PLR0917  # fixtures and the cases of the table
    session: Session,
    async_session: AsyncSession,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    ceiling: int,
    taken: list[str],
    warned: int,
):
    """PRD-C21 (#704): 30 matching rows the probe misses: at a ceiling of 30 they are answered exactly, at 29 by the
    index, whose full answer logs the WARNING `datatables_nearest_rows_approximate` once a request, with the vector
    field, the bound in effect, `top_k`, the rows, `cause` `filtered` and a `fix`, and no value of the request. Catches the ceiling off by one, no
    ceiling at all, an approximate answer with nothing logged, a WARNING on an exact one, and the filter's value in
    the log."""
    lowered(monkeypatch, bound=5, probe_rows=20, ceiling=ceiling)
    lined(session, on_a_line(200, lambda key: 101 <= key <= 130))
    table = searching(distance='l2', top_k=3)
    params = request(*ITEM_NAMES, column_search=CRIMSON)
    caplog.set_level(logging.DEBUG, logger='datatables_backend')
    responses, by_sync, by_async = await both(table, params, session, async_session, SORTED, ORIGIN_QUERY)
    for response in responses:
        assert (ids(response), response.recordsFiltered) == ([101, 102, 103], 3)
    for sent in (by_sync, by_async):
        assert steps(session, sent, probe_rows=20) == taken
    told = approximate_answers(caplog)
    assert len(told) == 2 * warned, told
    fields = {'vector_field': 'v', 'max_exact_rows': 5, 'top_k': 3, 'rows': 3, 'cause': 'filtered'}
    assert all(fields.items() <= each.items() for each in told), told
    # the draw does not tell whether an index served it, so the text may not say that one did
    assert all('Where an index on the vector column can serve' in each['fix'] for each in told), told
    assert short_answers(caplog) == []
    assert 'crimson' not in logged_text(caplog)


@ON_PGVECTOR
@pytest.mark.parametrize(
    ('settings', 'raises'),
    [pytest.param(SCAN_CUT, False, id='a scan on'), pytest.param(SCAN_OFF, True, id='both scans off')],
)
async def test_a_short_answer_above_the_ceiling_logs_or_raises_as_a_short_answer_does(  # noqa: PLR0913, PLR0917  # fixtures and the cases of the table
    session: Session,
    async_session: AsyncSession,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    settings: dict[str, str],
    raises: bool,
):
    """PRD-C21 (#704): above the ceiling (40 matching rows over 10) the index's answer comes back short (asserted
    first): with a scan on it is kept with the WARNING `datatables_nearest_rows_short` and no `approximate` one, with
    both off it raises `SchemaError`, through `fetch_sync` and `fetch`, after the probe and the second count. Catches
    a short answer above the ceiling kept without the check of the settings, logged as approximate, or rerun exactly."""
    lowered(monkeypatch, bound=5, probe_rows=20, ceiling=10)
    loaded(session, [*AWAY, *ABOUT], index=True)
    table = searching(top_k=3)
    params = request(*ITEM_NAMES, column_search=CRIMSON)
    rebuilt_until(
        session,
        'dtb_test_vec_items_v',
        lambda: session.execute(PLAIN_DRAW, {'team': 'crimson', 'q': vector_literal(QUERY), 'k': 3}).scalars().all(),
        lambda cut: len(cut) < 3,
        settings,
    )
    await set_locally_async(async_session, settings)
    caplog.set_level(logging.DEBUG, logger='datatables_backend')
    by_sync = recorded(session.get_bind())
    by_async = recorded(async_session.get_bind())
    synced = raised(lambda: table.fetch_sync(params, session, **nearest(QUERY)))
    fetched = await raised_async(lambda: table.fetch(params, async_session, **nearest(QUERY)))
    for error in (synced, fetched):
        assert isinstance(error, SchemaError) if raises else error is None, repr(error)
    for sent in (list(by_sync), list(by_async)):
        assert steps(session, sent, probe_rows=20) == ['count 6', 'indexes', 'probe', 'count 11', 'index', 'settings']
    assert [each['cause'] for each in short_answers(caplog)] == ([] if raises else ['short', 'short'])
    assert approximate_answers(caplog) == []


@ON_PGVECTOR
@pytest.mark.parametrize(
    ('options', 'searched', 'expected'),
    [
        pytest.param({}, None, [1, 2, 3], id='no filter'),
        pytest.param({'max_exact_rows': 5}, CRIMSON, [101, 102, 103], id='an explicit max_exact_rows'),
        pytest.param({'top_k': 300}, None, list(range(1, 11)), id='a full answer of 300 rows'),
    ],
)
async def test_without_a_filter_or_with_max_exact_rows_set_the_statements_are_todays(  # noqa: PLR0913, PLR0917  # fixtures and the cases of the table
    session: Session,
    async_session: AsyncSession,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    options: dict[str, int],
    searched: dict[str, dict[str, Any]] | None,
    expected: list[int],
):
    """PRD-C21 (#704): above the bound, a request without a filter, and a filtered one on a table that sets
    `max_exact_rows`, send the total, the count, the index draw and the page, and no new WARNING, though the matching
    rows are above the ceiling; a `top_k` of 300 that the index fills logs no short answer. Catches the vector's
    `IS NOT NULL` taken for a filter, the probe, the ceiling or the WARNING applied to an app that chose its bound,
    and a full answer taken for a short one."""
    lowered(monkeypatch, bound=5, probe_rows=20, ceiling=10)
    lined(session, on_a_line(400, lambda key: 101 <= key <= 130))
    table = searching(distance='l2', **{'top_k': 3, **options})
    params = request(*ITEM_NAMES, column_search=searched)
    caplog.set_level(logging.DEBUG, logger='datatables_backend')
    responses, by_sync, by_async = await both(table, params, session, async_session, SORTED, ORIGIN_QUERY)
    for response in responses:
        assert ids(response) == expected
    for sent in (by_sync, by_async):
        assert len(sent) == 4, sent
        assert steps(session, sent, probe_rows=20) == ['count 6', 'index']
    assert (short_answers(caplog), approximate_answers(caplog)) == ([], [])


#: Parents 1 and 2 with fifteen child rows each, at distances 1 to 15 and 16 to 30 from the origin, parents 3 to 10
#: with one farther each: the 20 nearest child rows are of two parents
TWO_CROWD = [parent(key, 'crimson') for key in range(1, 11)]
TWO_CROWD_CHUNKS = [
    *(chunk(100 + step, 1, [step, 0, 0]) for step in range(1, 16)),
    *(chunk(200 + step, 2, [15 + step, 0, 0]) for step in range(1, 16)),
    *(chunk(300 + key, key, [100 + key, 0, 0]) for key in range(3, 11)),
]


@ON_PGVECTOR
@pytest.mark.parametrize(
    ('top_k', 'taken'),
    [
        pytest.param(2, ['count 6', 'indexes', 'probe'], id='as many parents as top_k'),
        pytest.param(3, ['count 6', 'indexes', 'probe', 'count 501', 'exact'], id='fewer parents than top_k'),
    ],
)
async def test_under_child_vectors_the_probes_survivors_are_counted_as_parents(
    session: Session,
    async_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    top_k: int,
    taken: list[str],
):
    """PRD-C21, PRD-D26 (#704): the probe's 20 child rows belong to two parents: at `top_k` 2 they are the answer, at
    3 a miss, answered exactly with the third parent. Catches survivors counted as child rows (20 are at least 3), and
    the child draw of `max_exact_rows` rows kept for a filtered request, which holds parent 1 alone."""
    lowered(monkeypatch, bound=5, probe_rows=20, ceiling=500)
    children_loaded(session, TWO_CROWD, TWO_CROWD_CHUNKS)
    session.execute(CHUNKS_L2_INDEX)
    session.commit()
    table = by_children(distance='l2', top_k=top_k)
    params = request(*ITEM_NAMES, column_search=CRIMSON)
    responses, by_sync, by_async = await both(table, params, session, async_session, SORTED, ORIGIN_QUERY)
    for response in responses:
        assert (ids(response), response.recordsFiltered) == (list(range(1, top_k + 1)), top_k)
    for sent in (by_sync, by_async):
        assert steps(session, sent, probe_rows=20, index='dtb_test_vec_chunks_embedding') == taken


def _read_by(reader: str, key: int, parent_key: int, far: int) -> dict[str, Any]:
    return {**chunk(key, parent_key, [far, 0, 0]), 'body': reader}


@ON_PGVECTOR
@pytest.mark.parametrize('place', ['scope', 'base_filter'])
async def test_a_limit_that_joins_the_chunks_ranks_a_row_by_its_joined_chunk_alone(
    session: Session, async_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, place: str
):
    """PRD-C21, PRD-F31: each parent has a chunk of two readers, and the limit joins that of the reader `ann`. Ann's
    chunks rank the parents 1 to 9, bob's the other way round and nearer to the query. Catches a probe of the nearest
    chunks of all readers, found again by the parent's key alone, whose order tells ann what bob's chunks are near to,
    and one given up for such a limit, which then computes every distance."""
    lowered(monkeypatch, bound=5, probe_rows=20, ceiling=500)
    keys = range(1, 10)
    ann = [_read_by('ann', key, key, 100 + key) for key in keys]
    noted_loaded(
        session,
        [parent(key, 'crimson') for key in keys],
        [*ann, *(_read_by('bob', 50 + key, key, 10 - key) for key in keys)],
    )
    session.execute(CHUNKS_L2_INDEX)
    session.commit()
    limit = and_(noted_chunks.c.parent_id == parents.c.id, noted_chunks.c.body == 'ann')
    options: dict[str, Any] = {'base_filter': limit} if place == 'base_filter' else {}
    table = noted_by(CHUNK_TEXT, distance='l2', top_k=3, **options)
    params = request(*ITEM_NAMES)
    asked = {'query_vector': ORIGIN_QUERY, 'scope': limit if place == 'scope' else None}
    set_locally(session, SORTED)
    sent = recorded(session.get_bind())
    answers = [table.fetch_sync(params, session, **asked)]
    taken = steps(session, sent, probe_rows=20, index='dtb_test_vec_chunks_embedding')
    async with async_session as awaited:
        answers.append(await table.fetch(params, awaited, **asked))
    for answer in answers:
        assert [(row['id'], row['chunk_text']) for row in answer.data] == [(1, 'ann'), (2, 'ann'), (3, 'ann')]
    # no second count and no draw of every distance (the last statement reads the chunks shown)
    assert taken == ['count 6', 'indexes', 'probe', 'exact']


@ON_PGVECTOR
@pytest.mark.parametrize(
    ('options', 'index', 'raw'),
    [
        pytest.param({}, L2_INDEX, "v <-> CAST('[0,0,0]' AS vector)", id='vector'),
        pytest.param(HALVED, HALFVEC_L2_INDEX, "CAST(v AS halfvec(3)) <-> CAST('[0,0,0]' AS halfvec(3))", id='halfvec'),
    ],
)
def test_the_exact_draw_above_the_bound_takes_no_vector_index_and_can_run_in_parallel(
    session: Session, monkeypatch: pytest.MonkeyPatch, options: dict[str, Any], index: TextClause, raw: str
):
    """PRD-C21 (#704): the exact draw after a probe's miss: with sequential scans, sorts and bitmap scans turned off its
    plan still holds no scan of the vector index, which serves the plain draw (asserted), and under costs that favour
    workers its plan merges rows the workers sorted. Catches an exact draw an HNSW index can order (`ORDER BY distance, key`, which
    an incremental sort takes from the index), and the materialized form of the draw at or below the bound, whose sort
    runs on one core."""
    lowered(monkeypatch, bound=5, probe_rows=20)
    lined(session, on_a_line(200, lambda key: 101 <= key <= 130), index)
    session.execute(text('ANALYZE dtb_test_vec_items'))  # without it the filter is estimated to leave one row
    session.commit()
    plain = 'SELECT id FROM dtb_test_vec_items ORDER BY ' + raw + ' LIMIT 3'  # noqa: S608  # this test's own constants
    served = plan_of(session, plain, {}, PLANNED)
    precondition('dtb_test_vec_items_v' in served, f'the index serves no draw, so no plan could tell: {served}')
    table = searching(distance='l2', top_k=3, **options)
    set_locally(session, SORTED)
    sent = recorded(session.get_bind())
    response = table.fetch_sync(request(*ITEM_NAMES, column_search=CRIMSON), session, **nearest(ORIGIN_QUERY))
    assert ids(response) == [101, 102, 103]
    statement, parameters = [each for each in sent if '<->' in each[0]][-1]
    plan = plan_of(session, statement, parameters, PLANNED)
    assert 'dtb_test_vec_items_v' not in plan, plan
    parallel = plan_of(session, statement, parameters, PARALLEL)
    assert 'Gather Merge' in parallel, parallel


@ON_PGVECTOR
async def test_the_last_panes_own_draw_probes_and_answers_a_far_filter_exactly(
    session: Session, async_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    """PRD-R8, PRD-C21 (#704): with a scope whose rows lie far from the query and team `crimson` selected last, the
    request's draw and the team pane's own (the scope alone) each probe, miss and answer exactly, on an index with its
    iterative scans off: the page is the 3 nearest `crimson` rows, the pane's counts are read within the 3 nearest of
    the scope. Catches the path taken for the request's draw only, where the pane's index draw raises `SchemaError`."""
    lowered(monkeypatch, bound=5, probe_rows=20)
    rows = [{**item(key, 'blue', [key, 0, 0]), 'active': False} for key in range(1, 101)]
    far = [{**item(key, 'blue' if key % 2 else 'crimson', [key, 0, 0]), 'active': True} for key in range(101, 131)]
    lined(session, [*rows, *far])
    table = SQLTable(
        items,
        [Column('id'), Column('team', options=True)],
        vector_search=VectorSearch('v', 3, distance='l2', top_k=3),
    )
    params = crimson_last(CASCADE)
    responses, by_sync, by_async = await both(
        table, params, session, async_session, SCAN_OFF, ORIGIN_QUERY, scope=items.c.active
    )
    for response in responses:
        assert ids(response) == [102, 104, 106]
        team = {entry['value']: (entry['total'], entry['count']) for entry in listed(response)['team']}
        assert team == {'blue': (15, 2), 'crimson': (15, 1)}
    for sent in (by_sync, by_async):
        taken = steps(session, sent, probe_rows=20)
        assert [each for each in taken if not each.startswith('count')] == ['indexes', 'probe', 'exact'] * 2, taken


@ON_PGVECTOR
async def test_a_probes_answer_is_counted_paged_ordered_and_shown_as_any_answer_is(
    session: Session, async_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    """PRD-C21, PRD-O10, PRD-D25 (#704): under a probe's answer of `top_k` 3, where rows 3 and 201 tie at the cut,
    `recordsFiltered` is 3 and `recordsTotal` every row; a page of 2 from the second holds rows 2 and 3 with their
    distances, and under a client order by `id` descending the page from the second is row 2. Catches a probe that
    breaks the tie otherwise than by the key, counts its survivors, cuts its keys to the client's page before an
    applied order, or loses the row fields."""
    lowered(monkeypatch, bound=5, probe_rows=60)
    lined(session, [*on_a_line(200, lambda key: key <= 40), item(201, 'crimson', [0, 3, 0])])
    table = searching(distance='l2', top_k=3, distance_column=DISTANCE)
    for params, page in (
        (request(*ITEM_NAMES, column_search=CRIMSON, start=1, length=2), [(2, 'item 2', 2.0), (3, 'item 3', 3.0)]),
        (
            request(*ITEM_NAMES, column_search=CRIMSON, start=1, length=1, order=[{'column': 0, 'dir': 'desc'}]),
            [(2, 'item 2', 2.0)],
        ),
    ):
        responses, by_sync, by_async = await both(table, params, session, async_session, SORTED, ORIGIN_QUERY)
        for response in responses:
            assert (response.recordsTotal, response.recordsFiltered) == (201, 3)
            assert [(row['id'], row['label'], row[DISTANCE]) for row in response.data] == page
        for sent in (by_sync, by_async):
            assert steps(session, sent[:-1], probe_rows=60) == ['count 6', 'indexes', 'probe'], sent


@ON_PGVECTOR
@pytest.mark.parametrize('arrives', ['column search', "QuerySet's filter"])
def test_djangotable_answers_a_far_filter_exactly_as_sqltable_does(
    session: Session, django_configured: None, monkeypatch: pytest.MonkeyPatch, arrives: str
):
    """PRD-C21, PRD-D25 (#704): DjangoTable over `VecItem`, above the bound, a column search or the QuerySet's filter
    keeping the 40 rows far from the query, on a forced index with its iterative scans off: the true 3 nearest, and no
    `SchemaError`, which the index's draw would raise. Catches DjangoTable's draw left on the index, and the QuerySet's
    filter, which is inside the source DjangoTable builds, not taken for a filter."""
    from django.db import connections
    from django.db import transaction

    from datatables_backend.django import DjangoTable
    from tests.djangoapp.models import VecItem

    precondition(DJANGO_ON_POSTGRESQL, "Django's alias `reference` is not the leg's PostgreSQL database")
    lowered(monkeypatch, bound=10, probe_rows=20)
    table = DjangoTable(VecItem, ITEM_COLUMNS, vector_search=VectorSearch('v', 3, top_k=3))
    loaded(session, [*AWAY, *ABOUT], index=True)
    with transaction.atomic(using='reference'), connections['reference'].cursor() as cursor:
        for name, value in SCAN_OFF.items():
            cursor.execute('SELECT set_config(%s, %s, true)', [name, value])
        rows, searched = VecItem.objects.using('reference').all(), CRIMSON
        if arrives == "QuerySet's filter":
            rows, searched = rows.filter(team='crimson'), None
        response = table.fetch_sync(request(*ITEM_NAMES, column_search=searched), rows, **nearest(QUERY))
    assert (response.error, ids(response), response.recordsFiltered) == (None, exact(AWAY, QUERY, 3), 3)


# -- a filter inside the table's source, which the request's conditions do not show (PRD-C21, #704) -------------------

FAR_SCOPE = items.c.team == 'crimson'
#: A second table of the same rows, joined to `items` for a condition or a value: every row has one
twins = items.alias('twins')
WITH_TWINS = items.join(twins, twins.c.id == items.c.id)


def picked(source: Any) -> Any:
    """`items`' columns from ``source`` as a subquery."""
    return select(items).select_from(source).subquery('dtb_picked')


def over(source: Any, **options: Any) -> SQLTable:
    """A table over ``source``, its key and vector under the names ``options`` gives (`key`, `field`)."""
    key, field = options.pop('key', 'id'), options.pop('field', 'v')
    search = VectorSearch(field, 3, distance='l2', top_k=3)
    return SQLTable(source, [Column('id', field=key)], unique_key='id', vector_search=search, **options)


def lettered() -> Any:
    """`items` with its team under the names a probe could give its own columns."""
    return select(items.c.id, items.c.v, items.c.team.label('k'), items.c.team.label('d')).subquery('dtb_lettered')


PROBED = ['count 6', 'indexes', 'probe', 'count 1001', 'exact']
EXACT = ['count 6', 'count 1001', 'exact']


@ON_PGVECTOR
@pytest.mark.parametrize(
    ('table', 'taken'),
    [
        pytest.param(lambda: over(select(items).where(FAR_SCOPE).subquery()), PROBED, id='a select with a WHERE'),
        pytest.param(lambda: over(select(items).where(FAR_SCOPE).cte()), PROBED, id='a CTE with a WHERE'),
        pytest.param(
            lambda: over(select(picked(items)).subquery(), base_filter=text("team = 'crimson'")),
            PROBED,
            id='a select of a select, the filter in the table',
        ),
        pytest.param(
            lambda: over(lettered(), base_filter=text("k = 'crimson' AND d = 'crimson'")),
            PROBED,
            id="a text filter over columns named as a probe's could be",
        ),
        pytest.param(
            lambda: over(
                items.join(twins, and_(twins.c.id == items.c.id, FAR_SCOPE)),
                key='dtb_test_vec_items_id',
                field='dtb_test_vec_items_v',
            ),
            PROBED,
            id='an inner join',
        ),
        pytest.param(
            lambda: over(select(items.c.id, twins.c.v).select_from(WITH_TWINS).where(FAR_SCOPE).subquery()),
            EXACT,
            id='key and vector of two tables',
        ),
        pytest.param(
            lambda: over(select(items.c.id, func.subvector(items.c.v, 1, 3).label('v')).where(FAR_SCOPE).subquery()),
            EXACT,
            id='a computed vector',
        ),
        pytest.param(
            lambda: over(
                text("SELECT id, v FROM dtb_test_vec_items WHERE team = 'crimson'")
                .columns(items.c.id, items.c.v)
                .subquery()
            ),
            EXACT,
            id="an app's own SQL",
        ),
    ],
)
async def test_a_filter_inside_an_sqltables_source_is_a_filter(
    session: Session,
    async_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    table: Callable[[], SQLTable],
    taken: list[str],
):
    """PRD-C21 (#704): a source that keeps only the 30 rows far from the query, by a condition or a join of its own,
    and a request with no filter: the probe reads the stored table past that filter, misses and the answer is exact,
    never the index's draw; where the key and the vector are no columns of one table there is no probe. Catches a filter
    the request's conditions do not show taken for none, a probe over the filtered source, one that pairs the key of
    one row with the vector of another, and one whose columns an app's text filter can mean."""
    lowered(monkeypatch, bound=5, probe_rows=20)
    lined(session, on_a_line(200, lambda key: 101 <= key <= 130))
    responses, by_sync, by_async = await both(table(), request('id'), session, async_session, SORTED, ORIGIN_QUERY)
    for response in responses:
        assert (response.error, ids(response), response.recordsFiltered) == (None, [101, 102, 103], 3)
    for sent in (by_sync, by_async):
        assert steps(session, sent, probe_rows=20) == taken


@ON_PGVECTOR
@pytest.mark.parametrize(
    ('table', 'taken'),
    [
        pytest.param(lambda: over(items), ['count 6', 'index'], id='the table'),
        pytest.param(lambda: over(items.alias()), ['count 6', 'index'], id='an alias'),
        pytest.param(lambda: over(select(items).subquery()), ['count 6', 'indexes', 'probe'], id='a select of columns'),
        pytest.param(
            lambda: over(
                items.outerjoin(twins, twins.c.id == items.c.id),
                key='dtb_test_vec_items_id',
                field='dtb_test_vec_items_v',
            ),
            ['count 6', 'indexes', 'probe'],
            id='an outer join',
        ),
    ],
)
def test_only_a_table_or_an_alias_of_one_is_a_source_without_a_filter(
    session: Session, monkeypatch: pytest.MonkeyPatch, table: Callable[[], SQLTable], taken: list[str]
):
    """PRD-C21 (#704): without a filter of the request, a `Table` and an alias of one are drawn from the index as today;
    any other source counts as filtered, whatever it shows, and the probe, which every row passes, answers it. Catches
    a table's or an alias's unfiltered requests probed, and a select read for its conditions, which can come later."""
    lowered(monkeypatch, bound=5, probe_rows=20)
    lined(session, on_a_line(200, lambda _: True))
    set_locally(session, SORTED)
    sent = recorded(session.get_bind())
    response = table().fetch_sync(request('id'), session, **nearest(ORIGIN_QUERY))
    assert ids(response) == [1, 2, 3]
    assert steps(session, sent, probe_rows=20) == taken


class Mapped(DeclarativeBase):
    """The mapped classes of the test below."""


class MappedItem(Mapped):
    """`items` as a mapped class with single-table inheritance on its team."""

    __table__ = Table(
        'dtb_test_vec_items',
        Mapped.metadata,
        SQLColumn('id', Integer, primary_key=True),
        SQLColumn('team', String(10)),
        SQLColumn('v', Vector(3)),
    )
    # SQLAlchemy reads it from the class; pyright knows it as an instance's
    __mapper_args__: ClassVar[dict[str, Any]] = {  # pyright: ignore[reportIncompatibleVariableOverride]
        'polymorphic_on': 'team',
        'polymorphic_identity': 'blue',
    }


class CrimsonItem(MappedItem):
    """The `crimson` rows: SQLAlchemy adds the condition when it compiles a select of its columns."""

    __mapper_args__: ClassVar[dict[str, Any]] = {'polymorphic_identity': 'crimson'}


@ON_PGVECTOR
async def test_a_single_table_subclass_is_a_filter_which_the_probe_reads_past(
    session: Session, async_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    """PRD-C21 (#704): a select of a single-table-inheritance subclass's columns shows no condition until it is
    compiled: with its 30 rows far from the query it is probed, over the table's rows of every class, and answered
    exactly. Catches the source taken for unfiltered, and a probe that carries the subclass's condition."""
    lowered(monkeypatch, bound=5, probe_rows=20)
    lined(session, on_a_line(200, lambda key: 101 <= key <= 130))
    table = over(select(cast('Any', CrimsonItem).id, cast('Any', CrimsonItem).v).subquery())
    responses, by_sync, by_async = await both(table, request('id'), session, async_session, SORTED, ORIGIN_QUERY)
    for response in responses:
        assert (response.error, ids(response), response.recordsFiltered) == (None, [101, 102, 103], 3)
    for sent in (by_sync, by_async):
        assert steps(session, sent, probe_rows=20) == PROBED
        assert ['team' in statement for statement, _ in sent if 'dtb_probe' in statement] == [True]
        assert 'team' not in next(each for each, _ in sent if 'dtb_probe' in each).split('SELECT dtb_nearest')[0]


#: Revisions of 100 documents, `position` the document and `id` the revision: the current one of each, at a distance of
#: 100 and more, and an old one near the query, in the reverse order of the documents
revisions = Table(
    'dtb_test_vec_items',
    MetaData(),
    SQLColumn('id', Integer, primary_key=True),
    SQLColumn('doc', Integer),
    SQLColumn('current', Boolean),
    SQLColumn('v', Vector(3)),
)
#: The same table with the document declared its primary key, which the database does not hold unique
keyed_by_doc = Table(
    'dtb_test_vec_items',
    MetaData(),
    SQLColumn('id', Integer),
    SQLColumn('doc', Integer, primary_key=True),
    SQLColumn('current', Boolean),
    SQLColumn('v', Vector(3)),
)
REVISIONS = [
    *({'id': key, 'doc': key, 'current': True, 'v': [100 + key, 0, 0]} for key in range(1, 101)),
    *({'id': 1_000 + key, 'doc': key, 'current': False, 'v': [101 - key, 0, 0]} for key in range(1, 101)),
]


def newest() -> Any:
    """The current revision of each document by `row_number()`."""
    rank = func.row_number().over(partition_by=revisions.c.doc, order_by=revisions.c.id).label('n')
    ranked = select(revisions.c.doc, revisions.c.v, rank).subquery()
    return select(ranked.c.doc, ranked.c.v).where(ranked.c.n == 1).subquery()


@ON_PGVECTOR
@pytest.mark.parametrize(
    ('source', 'options'),
    [
        pytest.param(
            lambda: select(revisions.c.doc, revisions.c.v).where(revisions.c.current).subquery(), {}, id='a condition'
        ),
        pytest.param(
            lambda: (
                select(revisions.c.doc, revisions.c.v)
                .prefix_with(text('DISTINCT ON (dtb_test_vec_items.doc)'))  # SQLAlchemy 2.0 and 2.1 spell it apart
                .order_by(revisions.c.doc, revisions.c.id)
                .subquery()
            ),
            {},
            id='DISTINCT ON',
        ),
        pytest.param(newest, {}, id='row_number'),
        pytest.param(lambda: revisions, {'base_filter': revisions.c.current}, id='the table under a base filter'),
        pytest.param(lambda: keyed_by_doc, {'base_filter': keyed_by_doc.c.current}, id='the key declared primary'),
    ],
)
async def test_a_key_that_several_stored_rows_share_is_never_probed(
    session: Session,
    async_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    source: Callable[[], Any],
    options: dict[str, Any],
):
    """PRD-C21 (#704): a source of one row per document over a table of two revisions each, by a condition, `DISTINCT
    ON`, `row_number()` or a base filter, the document declared the table's primary key or not: the database does not
    hold it unique, so there is no probe, and the answer is
    the 3 nearest current revisions, no document twice. Catches a probe that finds a document again by its key and
    gives it the distance of its old revision, a page of wrong rows that looks right."""
    lowered(monkeypatch, bound=5, probe_rows=20)
    pgvector_installed(session)
    revisions.create(session.connection())
    session.execute(revisions.insert(), REVISIONS)
    session.execute(L2_INDEX)
    session.commit()
    table = over(source(), key='doc', **options)
    responses, by_sync, by_async = await both(table, request('id'), session, async_session, SORTED, ORIGIN_QUERY)
    for response in responses:
        assert (response.error, ids(response), response.recordsFiltered) == (None, [1, 2, 3], 3)
    for sent in (by_sync, by_async):
        assert steps(session, sent, probe_rows=20) == NOT_PROBED


def keyed_in_metadata(**column: Any) -> Table:
    """`dtb_test_vec_items` as an app declares it, its key `id` of ``column``'s options."""
    return Table(
        'dtb_test_vec_items',
        MetaData(),
        SQLColumn('id', Integer, **column),
        SQLColumn('team', String(10)),
        SQLColumn('v', Vector(3)),
    )


@ON_PGVECTOR
@pytest.mark.parametrize('column', [{}, {'primary_key': True}], ids=['no key declared', 'a primary key declared'])
@pytest.mark.parametrize(
    ('held', 'unique'),
    [
        pytest.param('ALTER TABLE dtb_test_vec_items ADD PRIMARY KEY (id)', True, id='a primary key'),
        pytest.param('ALTER TABLE dtb_test_vec_items ADD UNIQUE (id)', True, id='a unique constraint'),
        pytest.param('CREATE UNIQUE INDEX ON dtb_test_vec_items (id) INCLUDE (team)', True, id='another column stored'),
        pytest.param('ALTER TABLE dtb_test_vec_items ADD UNIQUE (id) DEFERRABLE', False, id='a deferrable constraint'),
        pytest.param('ALTER TABLE dtb_test_vec_items ADD UNIQUE (id, team)', False, id='unique with another column'),
        pytest.param(
            "CREATE UNIQUE INDEX ON dtb_test_vec_items (id) WHERE team = 'crimson'", False, id='a partial unique index'
        ),
        pytest.param('CREATE UNIQUE INDEX ON dtb_test_vec_items ((id + 0))', False, id='a unique expression'),
        pytest.param('CREATE INDEX ON dtb_test_vec_items (id)', False, id='an index that is not unique'),
        pytest.param('ALTER TABLE dtb_test_vec_items ADD UNIQUE (code)', False, id='another column unique'),
    ],
)
def test_a_probe_needs_a_key_the_database_holds_unique(  # fixtures and the cases of the table
    session: Session, monkeypatch: pytest.MonkeyPatch, held: str, unique: bool, column: dict[str, Any]
):
    """PRD-C21 (#704): whether a filtered request is probed is the database's word, whatever the `Table` declares: with
    a unique index of the key alone over every row, checked at once, it is, and else it is answered exactly, beside
    other tables with a column `id`, one made before and one after, the later unique on another column. Catches the metadata
    believed (no probe for a light `Table`, one for a key declared to map a table without any), a deferrable,
    partial, wider or computed index taken for one, and the unique index of another column or another table taken
    for the key's."""
    lowered(monkeypatch, bound=5, probe_rows=20)
    pgvector_installed(session)
    session.execute(text('CREATE TABLE dtb_test_vec_keys (x integer, id integer)'))
    columns = 'id integer, code integer, label text, team text, active bool, v vector(3)'
    session.execute(text(f'CREATE TABLE dtb_test_vec_items ({columns})'))
    session.execute(text('CREATE TABLE dtb_test_vec_tags (x integer PRIMARY KEY, id integer)'))
    session.execute(items.insert(), on_a_line(200, lambda key: 101 <= key <= 130))
    session.execute(text(held))
    session.execute(L2_INDEX)
    session.commit()
    source = keyed_in_metadata(**column)
    set_locally(session, SORTED)
    sent = recorded(session.get_bind())
    table = over(source, base_filter=source.c.team == 'crimson')
    assert ids(table.fetch_sync(request('id'), session, **nearest(ORIGIN_QUERY))) == [101, 102, 103]
    assert steps(session, sent, probe_rows=20) == (PROBED if unique else NOT_PROBED)


NOT_PROBED = ['count 6', 'indexes', 'count 1001', 'exact']


@ON_PGVECTOR
@pytest.mark.parametrize(
    ('column', 'index', 'taken'),
    [
        pytest.param('C', 'C', PROBED, id="the column's own collation"),
        pytest.param('C', 'default', NOT_PROBED, id='a column under C, an index under the default'),
        pytest.param('default', 'C', NOT_PROBED, id='a column under the default, an index under C'),
    ],
)
def test_a_probe_needs_a_text_key_unique_under_the_columns_own_collation(
    session: Session, monkeypatch: pytest.MonkeyPatch, column: str, index: str, taken: list[str]
):
    """PRD-C21 (#704): a text key is probed where its unique index is under the collation the column has, by which
    the probe compares it, and answered exactly where it is under another, which can be unique where the column's
    comparison finds two rows equal. Catches a unique index of the key taken whatever its collation."""
    lowered(monkeypatch, bound=5, probe_rows=20)
    pgvector_installed(session)
    session.execute(text(f'CREATE TABLE dtb_test_vec_items (id text COLLATE "{column}", team text, v vector(3))'))
    columns = (SQLColumn('id', String), SQLColumn('team', String), SQLColumn('v', Vector(3)))
    source = Table('dtb_test_vec_items', MetaData(), *columns)
    rows = on_a_line(200, lambda key: 101 <= key <= 130)
    session.execute(source.insert(), [{'id': str(row['id']), 'team': row['team'], 'v': row['v']} for row in rows])
    session.execute(text(f'CREATE UNIQUE INDEX ON dtb_test_vec_items (id COLLATE "{index}")'))
    session.execute(L2_INDEX)
    session.commit()
    set_locally(session, SORTED)
    sent = recorded(session.get_bind())
    table = over(source, base_filter=source.c.team == 'crimson')
    assert ids(table.fetch_sync(request('id'), session, **nearest(ORIGIN_QUERY))) == ['101', '102', '103']
    assert steps(session, sent, probe_rows=20) == taken


@ON_PGVECTOR
@pytest.mark.parametrize(
    ('index', 'options', 'taken'),
    [
        pytest.param('USING hnsw (embedding vector_l2_ops)', {}, PROBED, id='hnsw'),
        pytest.param('USING ivfflat (embedding vector_l2_ops) WITH (lists = 1)', {}, PROBED, id='ivfflat'),
        pytest.param('USING hnsw ((CAST(embedding AS halfvec(3))) halfvec_l2_ops)', HALVED, PROBED, id='halfvec'),
        pytest.param(None, {}, NOT_PROBED, id='none'),
        pytest.param("USING hnsw (embedding vector_l2_ops) WHERE team = 'crimson'", {}, NOT_PROBED, id='partial'),
        pytest.param('USING hnsw (embedding vector_cosine_ops)', {}, NOT_PROBED, id='another distance'),
        pytest.param('USING hnsw (embedding vector_l2_ops)', HALVED, NOT_PROBED, id='another vector_type'),
    ],
)
def test_a_probe_runs_only_where_a_whole_index_serves_it(
    session: Session, monkeypatch: pytest.MonkeyPatch, index: str | None, options: dict[str, Any], taken: list[str]
):
    """PRD-C21 (#704): a base filter `crimson`, far from the query: the probe runs under a valid HNSW or IVFFlat index
    of the declared distance and `vector_type` over every row; without one, one with a WHERE clause that is the base
    filter itself included, the request goes to exact, which reads the matching rows alone. Catches a probe that reads
    and sorts the whole table, which no ceiling bounds."""
    lowered(monkeypatch, bound=5, probe_rows=20)
    filled(session, 'vector(3)', 'USING btree (label)', on_a_line(200, lambda key: 101 <= key <= 130))
    session.execute(text('DROP INDEX dtb_test_vec_items_embedding'))
    if index is not None:
        session.execute(text(f'CREATE INDEX dtb_test_vec_items_embedding ON dtb_test_vec_items {index}'))
    session.commit()
    set_locally(session, SORTED)
    sent = recorded(session.get_bind())
    table = SQLTable(
        declared,
        [Column('id')],
        vector_search=VectorSearch('embedding', 3, distance='l2', top_k=3, **options),
        base_filter=declared.c.team == 'crimson',
    )
    assert ids(table.fetch_sync(request('id'), session, **nearest(ORIGIN_QUERY))) == [101, 102, 103]
    took = [
        'probe' if 'dtb_probe' in statement else 'indexes'
        for statement, _ in sent
        if 'dtb_probe' in statement or 'pg_index' in statement
    ]
    assert took == [each for each in taken if each in {'indexes', 'probe'}]


@ON_PGVECTOR
@pytest.mark.parametrize(
    ('kind', 'probed'),
    [
        pytest.param('partitioned', True, id='a partitioned table, the index on the table'),
        pytest.param('invalid parent', False, id='a partitioned table, one partition without its index'),
        pytest.param('partitions alone', False, id='a partitioned table, the index on its partition alone'),
        pytest.param('inherited', False, id='a table another inherits from'),
        pytest.param('translated', True, id='a schema of the schema_translate_map'),
        pytest.param('view', False, id='a view'),
        pytest.param('key on the parent alone', False, id='a partitioned table, the key on the table alone'),
    ],
)
def test_the_index_of_a_probe_is_looked_up_on_the_table_requests_read(
    session: Session, monkeypatch: pytest.MonkeyPatch, kind: str, probed: bool
):
    """PRD-C21 (#704): a partitioned table is probed under an index on the table itself, which PostgreSQL marks valid
    once every partition has its own, and not where a partition lacks one or only partitions have one; a table others
    inherit from never, as neither its index nor its key covers their rows; a table in the schema the connection's
    `schema_translate_map` gives it is found there; a view has no index; a unique index made `ON ONLY` the
    partitioned table is invalid and holds no key unique. Each answer is the true one. Catches a partition's scan
    taken for the table's, an inherited row's key or an invalid index's taken for unique, and the lookup of another
    name."""
    lowered(monkeypatch, bound=5, probe_rows=20)
    parted = kind in {'partitioned', 'invalid parent', 'partitions alone', 'key on the parent alone'}
    created(session, partitioned=parted)
    rows = [
        {'id': row['id'], 'label': row['label'], 'team': row['team'], 'embedding': row['v']}
        for row in on_a_line(200, lambda key: 101 <= key <= 130)
    ]
    session.execute(declared.insert(), rows)
    on = {'invalid parent': 'ONLY dtb_test_vec_items', 'partitions alone': 'dtb_test_vec_items_part'}
    session.execute(text(f'CREATE INDEX ON {on.get(kind, "dtb_test_vec_items")} USING hnsw (embedding vector_l2_ops)'))
    beside = {
        'inherited': 'CREATE TEMPORARY TABLE dtb_test_vec_heir () INHERITS (dtb_test_vec_items)',
        'view': 'CREATE TEMPORARY VIEW dtb_test_vec_view AS SELECT * FROM dtb_test_vec_items',
    }
    session.execute(text(beside.get(kind, 'SELECT 1')))
    if kind == 'key on the parent alone':
        session.execute(text('ALTER TABLE dtb_test_vec_items DROP CONSTRAINT dtb_test_vec_items_pkey'))
        session.execute(text('CREATE UNIQUE INDEX ON ONLY dtb_test_vec_items (id)'))
    source = {
        'translated': declared.to_metadata(MetaData(), schema='elsewhere'),
        'view': declared.to_metadata(MetaData(), name='dtb_test_vec_view'),
    }.get(kind, declared)
    sent = recorded(session.get_bind())
    set_locally(session, SORTED)
    connection = session.connection().execution_options(schema_translate_map={'elsewhere': 'public'})
    table = SQLTable(
        source,
        [Column('id')],
        vector_search=VectorSearch('embedding', 3, distance='l2', top_k=3),
        base_filter=source.c.team == 'crimson',
    )
    assert ids(table.fetch_sync(request('id'), connection, **nearest(ORIGIN_QUERY))) == [101, 102, 103]
    session.rollback()
    assert ['dtb_probe' in statement for statement, _ in sent].count(True) == probed
    assert ['pg_index' in statement for statement, _ in sent].count(True) == 1


@ON_PGVECTOR
@pytest.mark.parametrize(
    ('child', 'taken'),
    [
        pytest.param(select(chunks).where(chunks.c.id > 210).subquery(), EXACT, id='a filter of the child rows'),
        pytest.param(select(chunks).subquery(), EXACT, id='a select of every child row'),
        pytest.param(chunks.alias(), ['count 6', 'index'], id='an alias of the child table'),
    ],
)
def test_a_filter_inside_the_childs_source_is_answered_exactly_without_a_probe(
    session: Session, monkeypatch: pytest.MonkeyPatch, child: Any, taken: list[str]
):
    """PRD-C21, PRD-D26 (#704): a child source with a filter of its own, and no filter of the request: exact, with no
    probe, as the parent's key does not tell which of its child rows the filter keeps; so is any child that is a select; the table under another
    name is drawn as today. Catches the child's filter taken for none, and a probe that ranks a parent by a child row the filter
    leaves out (parent 1, whose nearest is out)."""
    lowered(monkeypatch, bound=5, probe_rows=20)
    children_loaded(session, TWO_CROWD, TWO_CROWD_CHUNKS)
    session.execute(CHUNKS_L2_INDEX)
    session.commit()
    table = SQLTable(
        parents,
        ITEM_COLUMNS,
        vector_search=VectorSearch('embedding', 3, distance='l2', top_k=1),
        child_vectors=child_vectors(child),
    )
    set_locally(session, SORTED)
    sent = recorded(session.get_bind())
    response = table.fetch_sync(request(*ITEM_NAMES), session, **nearest(ORIGIN_QUERY))
    # the filter leaves out parent 1 and its nearest child rows
    assert ids(response) == ([2] if 'WHERE' in str(child) else [1])
    assert steps(session, sent, probe_rows=20, index='dtb_test_vec_chunks_embedding') == taken


@ON_PGVECTOR
@pytest.mark.parametrize(
    ('column', 'index', 'options', 'probed'),
    [
        pytest.param('vector', '((embedding::vector(3)) vector_l2_ops)', {}, False, id='a cast to vector'),
        pytest.param('vector', '((embedding::halfvec(3)) halfvec_l2_ops)', HALVED, True, id='the cast to halfvec'),
        pytest.param('halfvec', '((embedding::halfvec(3)) halfvec_l2_ops)', HALVED, True, id="a halfvec's dimensions"),
        pytest.param('halfvec(3)', '(embedding halfvec_l2_ops)', HALVED, True, id='a halfvec column'),
        pytest.param(
            'vector', '((embedding::vector(3)::halfvec(3)) halfvec_l2_ops)', HALVED, False, id='a cast of a cast'
        ),
        pytest.param(
            'vector(3)',
            '((l2_normalize(embedding)::halfvec(3)) halfvec_l2_ops)',
            HALVED,
            False,
            id='a computed vector',
        ),
    ],
)
def test_an_expression_index_serves_a_probe_only_if_it_is_the_expression_of_the_draw(  # noqa: PLR0913, PLR0917  # fixtures and the cases of the table
    session: Session, monkeypatch: pytest.MonkeyPatch, column: str, index: str, options: dict[str, Any], probed: bool
):
    """PRD-C21 (#704): an index over an expression serves the probe where it is the one the library orders by, the
    column cast to `halfvec(3)` under `vector_type='halfvec'`: the probe then runs, and PostgreSQL can plan it over the
    index; over any other the request goes to exact. Catches an index of the needed operator class and dimensions that
    the probe's own expression does not match, under which it sorts the whole table."""
    lowered(monkeypatch, bound=5, probe_rows=20)
    created(session, column)
    rows = on_a_line(200, lambda key: 101 <= key <= 130)
    session.execute(
        declared.insert(),
        [{'id': row['id'], 'label': row['label'], 'team': row['team'], 'embedding': row['v']} for row in rows],
    )
    session.execute(text(f'CREATE INDEX dtb_test_vec_items_embedding ON dtb_test_vec_items USING hnsw {index}'))
    session.commit()
    sent = recorded(session.get_bind())
    table = SQLTable(
        declared,
        [Column('id')],
        vector_search=VectorSearch('embedding', 3, distance='l2', top_k=3, **options),
        base_filter=declared.c.team == 'crimson',
    )
    set_locally(session, SORTED)
    assert ids(table.fetch_sync(request('id'), session, **nearest(ORIGIN_QUERY))) == [101, 102, 103]
    probes = [each for each in sent if 'dtb_probe' in each[0]]
    plans = [plan_of(session, *each, PLANNED) for each in probes]
    assert ['dtb_test_vec_items_embedding' in plan for plan in plans] == [True] * probed


def django_sent(table: Any, rows: Any, params: DTParams) -> tuple[Any, list[tuple[str, Any]]]:
    """A DjangoTable's answer to `ORIGIN_QUERY` over ``rows`` under `SORTED`, and the statements it sent, each with its
    values written in."""
    from django.db import connections
    from django.db import transaction
    from django.test.utils import CaptureQueriesContext

    precondition(DJANGO_ON_POSTGRESQL, "Django's alias `reference` is not the leg's PostgreSQL database")
    with transaction.atomic(using='reference'), connections['reference'].cursor() as cursor:
        for name, value in SORTED.items():
            cursor.execute('SELECT set_config(%s, %s, true)', [name, value])
        with CaptureQueriesContext(connections['reference']) as captured:
            response = table.fetch_sync(params, rows.using('reference'), **nearest(ORIGIN_QUERY))
    return response, [(query['sql'], {}) for query in captured.captured_queries]


def grouped(every: Any) -> Any:
    """The `crimson` rows of ``every``, each grouped with an aggregate of its own."""
    from django.db.models import Count

    return every.filter(team='crimson').annotate(n=Count('id'))


@ON_PGVECTOR
@pytest.mark.parametrize(
    ('declared', 'rows', 'taken'),
    [
        pytest.param({}, lambda every: every, ['count 6', 'index'], id='no filter'),
        pytest.param({}, lambda every: every.filter(team='crimson'), PROBED, id="the QuerySet's filter"),
        pytest.param({}, lambda every: every.filter(team='crimson').distinct(), EXACT, id='a distinct QuerySet'),
        pytest.param({}, grouped, PROBED, id='a grouped QuerySet, read by its keys'),
        pytest.param(
            {},
            lambda every: every.filter(mentions__id__gt=0).distinct(),
            EXACT,
            id='a distinct QuerySet over a many-valued join',
        ),
        pytest.param({'field': 'twin'}, lambda every: every.filter(team='crimson'), EXACT, id='an annotation'),
        pytest.param(
            {'shown': 'counted'}, lambda every: every.filter(team='crimson'), EXACT, id='a table that aggregates'
        ),
    ],
)
def test_djangotable_probes_the_table_of_the_models_own_vector_field(  # noqa: PLR0913, PLR0917  # fixtures and the cases of the table
    session: Session,
    django_configured: None,
    monkeypatch: pytest.MonkeyPatch,
    declared: dict[str, str],
    rows: Callable[[Any], Any],
    taken: list[str],
):
    """PRD-C21, PRD-D25 (#704): DjangoTable's source is Django's SQL, whose filter SQLTable cannot read: a QuerySet
    without one draws from the index as today; under one, the model's table is probed past it, then the answer is
    exact, without a probe where no table holds the vector (an annotation) or the source is computed in full
    (`distinct()`, an aggregate in `annotations`). Catches every QuerySet taken for a filtered one, or none, and a
    probe over the filtered rows."""
    from django.db.models import Count
    from django.db.models import F

    from datatables_backend.django import DjangoTable
    from tests.djangoapp.models import VecItem

    lowered(monkeypatch, bound=5, probe_rows=20)
    lined(session, on_a_line(200, lambda key: 101 <= key <= 130))
    mentions = (
        "CREATE TABLE dtb_test_vec_keys AS SELECT id, id AS doc_id FROM dtb_test_vec_items WHERE team = 'crimson'"
    )
    session.execute(text(mentions))
    session.commit()
    field, shown = declared.get('field', 'v'), {'twin': F('v'), 'counted': Count('id')}
    named = declared.get('field') or declared.get('shown')
    table = DjangoTable(
        VecItem,
        ITEM_COLUMNS,
        annotations={named: cast('Any', shown[named])} if named else None,
        vector_search=VectorSearch(field, 3, distance='l2', top_k=3),
    )
    response, sent = django_sent(table, rows(VecItem.objects.all()), request(*ITEM_NAMES))
    assert ids(response) == ([1, 2, 3] if taken[-1] == 'index' else [101, 102, 103])
    assert steps(session, sent, probe_rows=20) == taken


@ON_PGVECTOR
@pytest.mark.parametrize(
    ('model', 'field', 'taken', 'expected'),
    [
        pytest.param('VecMember', 'v', PROBED, [101, 102, 103], id='the vector of a multi-table parent'),
        pytest.param('VecItemProxy', 'v', ['count 6', 'index'], [1, 2, 3], id='a proxy, which joins nothing'),
        pytest.param('VecMemberProxy', 'v', PROBED, [101, 102, 103], id='a proxy of a multi-table subclass'),
        pytest.param('VecProxyMember', 'v', PROBED, [101, 102, 103], id='a multi-table subclass of a proxy'),
        pytest.param('VecNumbered', 'v', EXACT, [899, 898, 897], id='a subclass whose key is not its parent'),
        pytest.param('VecNumberedSub', 'v', EXACT, [899, 898, 897], id='a subclass of that one, keyed as it is'),
        pytest.param('VecMention', 'doc__v', EXACT, [101, 102, 103], id='the vector across a foreign key'),
        pytest.param(
            'VecLink', 'item__meaning', EXACT, [101, 102, 103], id='the vector across a foreign key that may be null'
        ),
        pytest.param('VecNote', 'item__v', EXACT, [101, 102, 103], id='across one, from a table first by name'),
    ],
)
def test_a_querysets_join_that_leaves_rows_of_the_vectors_table_out_is_a_filter(  # noqa: PLR0913, PLR0917  # fixtures and the cases of the table
    session: Session,
    django_configured: None,
    monkeypatch: pytest.MonkeyPatch,
    model: str,
    field: str,
    taken: list[str],
    expected: list[int],
):
    """PRD-C21 (#704): a QuerySet without a condition whose rows name 30 rows of the vectors' table, all far from the
    query: a multi-table subclass, whose parent's table holds the vector and is probed; one whose own key is not its
    parent's, a subclass of that one, and a forward path, answered exactly without a probe; a proxy has its model's rows, so one of the
    vectors' own model is drawn from the index as today. Catches a join taken for no filter, whose index draw walks rows no row of the model
    names, a proxy taken for a subclass, and a probed parent found by another row's key."""
    from datatables_backend.django import DjangoTable
    from tests.djangoapp import models

    lowered(monkeypatch, bound=5, probe_rows=20)
    columns = {
        'VecNumbered': '1000 - id AS number, id AS vecitem_ptr_id',
        'VecNumberedSub': '1000 - id AS number, id AS vecitem_ptr_id',
        'VecMention': 'id, id AS doc_id',
        'VecLink': 'id, id AS item_id',
        'VecNote': 'id, id AS parent_id',
    }.get(model, 'id AS vecitem_ptr_id')
    keys = 'dtb_test_vec_chunks' if model == 'VecNote' else 'dtb_test_vec_keys'
    pgvector_installed(session)
    items.create(session.connection())
    session.execute(items.insert(), on_a_line(200, lambda key: 101 <= key <= 130))
    session.execute(L2_INDEX)
    if model == 'VecLink':
        session.execute(text('ALTER TABLE dtb_test_vec_items RENAME COLUMN v TO embedding'))
    session.execute(
        text(
            f'CREATE TABLE {keys} AS SELECT {columns} '  # noqa: S608  # this test's own constants
            "FROM dtb_test_vec_items WHERE team = 'crimson'"
        )
    )
    if model == 'VecNumberedSub':
        sub = 'CREATE TABLE dtb_test_vec_tags AS SELECT number AS vecnumbered_ptr_id FROM dtb_test_vec_keys'
        session.execute(text(sub))
    session.commit()
    table = DjangoTable(
        getattr(models, model), [Column('id', field='pk')], vector_search=VectorSearch(field, 3, distance='l2', top_k=3)
    )
    response, sent = django_sent(table, getattr(models, model).objects.all(), request('id'))
    assert ids(response) == expected
    assert steps(session, sent, probe_rows=20) == taken


@ON_PGVECTOR
@pytest.mark.parametrize('kept', [pytest.param(False, id='as built'), pytest.param(True, id='restored from a pickle')])
def test_an_inner_join_of_a_column_across_a_foreign_key_is_a_filter_of_the_vectors_table(
    session: Session, django_configured: None, monkeypatch: pytest.MonkeyPatch, kept: bool
):
    """PRD-C21 (#704): the chunks' own vectors, with a column of their document, which Django reads by an inner join
    that leaves out a chunk whose document is gone: a filtered source, probed, for a QuerySet as built and for one
    restored from a pickle, as an app's cache keeps it, whose join holds an equal string and not Django's own
    constant. Catches an index draw over the chunks' table, which walks rows no row of the QuerySet names."""
    from django.db.models import F

    from datatables_backend.django import DjangoTable
    from tests.djangoapp.models import VecChunk

    lowered(monkeypatch, bound=5, probe_rows=20)
    children_loaded(session, TWO_CROWD, TWO_CROWD_CHUNKS)
    session.execute(CHUNKS_L2_INDEX)
    session.commit()
    queryset = VecChunk.objects.order_by()
    if kept:
        joined = queryset.annotate(team_of=F('document__team'))
        queryset = VecChunk.objects.all()
        queryset.query = pickle.loads(pickle.dumps(joined.query))  # noqa: S301  # this test's own bytes
    columns = [Column('id', field='pk'), Column('team', field='document__team')]
    table = DjangoTable(VecChunk, columns, vector_search=VectorSearch('meaning', 3, distance='l2', top_k=3))
    response, sent = django_sent(table, queryset, request('id', 'team'))
    assert ids(response) == [101, 102, 103]
    taken = steps(session, sent, probe_rows=20, index='dtb_test_vec_chunks_embedding')
    assert taken == ['count 6', 'indexes', 'probe']


@ON_PGVECTOR
@pytest.mark.parametrize(
    ('declared', 'filtered', 'taken'),
    [
        pytest.param({}, True, PROBED, id="the QuerySet's filter"),
        pytest.param({'nearest_child_columns': [Column('chunk', field='chunks__id')]}, True, PROBED, id='and columns'),
        pytest.param(
            {'nearest_child_columns': [Column('chunk', field='chunks__id')]}, False, ['count 6', 'index'], id='columns'
        ),
        pytest.param({'nearest_child_filter': {'id__gt': 0}}, False, EXACT, id='a filter of the chunks'),
        pytest.param({'nearest_child_filter': {'id__gt': 0}}, True, EXACT, id='both filters, each with its value'),
    ],
)
def test_djangotable_probes_the_related_models_table_of_child_vectors(  # noqa: PLR0913, PLR0917  # fixtures and the cases of the table
    session: Session,
    django_configured: None,
    monkeypatch: pytest.MonkeyPatch,
    declared: dict[str, Any],
    filtered: bool,
    taken: list[str],
):
    """PRD-C21, PRD-D26 (#704): under DjangoTable's child vectors the related model's table is probed, also where the
    nearest chunk's columns make the child rows a select, which is no filter; `nearest_child_filter` is one, answered
    exactly; beside the QuerySet's filter, each filter keeps its own value. Catches the select taken for a filter,
    the filter for none, a probe of the select's own names, and the two filters' parameters bound under one name."""
    from django.db.models import Q

    from datatables_backend.django import DjangoTable
    from tests.djangoapp.models import VecDocument

    lowered(monkeypatch, bound=5, probe_rows=20)
    children_loaded(session, TWO_CROWD, TWO_CROWD_CHUNKS)
    session.execute(CHUNKS_L2_INDEX)
    session.commit()
    if 'nearest_child_filter' in declared:
        declared = {'nearest_child_filter': Q(**declared['nearest_child_filter'])}
    search = VectorSearch('chunks__meaning', 3, distance='l2', top_k=3 if filtered or len(taken) > 2 else 1)
    table = DjangoTable(VecDocument, ITEM_COLUMNS, vector_search=search, **declared)
    queryset = VecDocument.objects.filter(team='crimson') if filtered else VecDocument.objects.all()
    response, sent = django_sent(table, queryset, request(*ITEM_NAMES))
    assert ids(response) == list(range(1, search.top_k + 1))
    drawing = [each for each in sent if 'dtb_child_distances' not in each[0]]
    assert steps(session, drawing, probe_rows=20, index='dtb_test_vec_chunks_embedding') == taken
