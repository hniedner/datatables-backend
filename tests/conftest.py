import asyncio
from collections.abc import AsyncIterator
from collections.abc import Awaitable as AwaitableOf
from collections.abc import Callable
from collections.abc import Iterator
from collections.abc import Mapping
from dataclasses import dataclass
from dataclasses import field
from datetime import UTC
from datetime import date
from datetime import datetime
from datetime import time
from datetime import timedelta
from datetime import timezone
from decimal import Decimal
from enum import Enum
import gc
from importlib.metadata import version
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import sys
import tracemalloc
from typing import TYPE_CHECKING
from typing import Any
from typing import cast
from uuid import UUID

from elastic_transport import ApiResponseMeta
from elastic_transport import HttpHeaders
from elastic_transport import NodeConfig
from elastic_transport import ObjectApiResponse
from elasticsearch import AsyncElasticsearch
from elasticsearch import BadRequestError
from elasticsearch import Elasticsearch
from hypothesis import HealthCheck
from hypothesis import settings
from hypothesis import strategies as st
from opensearchpy import AsyncOpenSearch
from opensearchpy import OpenSearch
from opensearchpy.exceptions import RequestError
from pydantic import BaseModel
import pytest
from sqlalchemy import Boolean
from sqlalchemy import Column as SQLColumn
from sqlalchemy import Date
from sqlalchemy import DateTime
from sqlalchemy import Integer
from sqlalchemy import MetaData
from sqlalchemy import SmallInteger
from sqlalchemy import String
from sqlalchemy import Table
from sqlalchemy import cast as sql_cast
from sqlalchemy import create_engine
from sqlalchemy import event
from sqlalchemy import text
from sqlalchemy.dialects import oracle
from sqlalchemy.engine import Connection
from sqlalchemy.engine import Dialect
from sqlalchemy.engine import Engine
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session
from sqlalchemy.schema import CreateColumn
from sqlalchemy.sql.compiler import DDLCompiler
from sqlalchemy.sql.elements import BindParameter
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.types import UserDefinedType

from datatables_backend import Column
from datatables_backend import DTParams
from datatables_backend import FullTextSearch
from datatables_backend import MalformedRequestError
from datatables_backend import RowHooks
from datatables_backend import parse_request

if TYPE_CHECKING:
    from types import CoroutineType

# tests/graph_recipe.py asserts for the engines' tests, so its failures show their values as a test module's do
pytest.register_assert_rewrite('tests.graph_recipe')

# The property tests (tests/test_parse_properties.py and tests/test_reference_properties.py). `ci` is the default and
# runs the same examples on every run, so a red run is the code's and never luck's; `explore` is for a developer who
# wants more, and different, examples: HYPOTHESIS_PROFILE=explore uv run pytest tests/test_reference_properties.py
_SLOW = [HealthCheck.too_slow, HealthCheck.data_too_large, HealthCheck.filter_too_much]
settings.register_profile(
    'ci', max_examples=500, derandomize=True, database=None, deadline=None, suppress_health_check=_SLOW
)
settings.register_profile('explore', max_examples=5000, deadline=None, suppress_health_check=_SLOW)
settings.load_profile(os.environ.get('HYPOTHESIS_PROFILE', 'ci'))


def server_examples[T](count: int, *, on_server: bool = True) -> Callable[[T], T]:
    """A property test's number of examples on a leg that runs against a server: ``count`` under the `ci` profile, so
    the leg's run time stays bounded; under any other profile (`explore`), or off a server, the profile's own."""
    if not on_server or settings.get_current_profile_name() != 'ci':
        return lambda test: test
    return settings(max_examples=count)


def chance(one_in: int) -> st.SearchStrategy[bool]:
    """True about once in ``one_in`` draws. True stands in the middle: Hypothesis draws the first choice, its simplest,
    far more often than the others (measured: the first of 16 integers in a quarter of the draws)."""
    return st.sampled_from([False] * (one_in // 2) + [True] + [False] * (one_in - 1 - one_in // 2))


def rarely[T](common: st.SearchStrategy[T], rare: st.SearchStrategy[T], one_in: int) -> st.SearchStrategy[T]:
    """``common``, and ``rare`` about once in ``one_in`` draws. Not ``one_of`` with ``common`` repeated: Hypothesis
    flattens a ``one_of`` in a ``one_of``, so when ``common`` is one the rare branch's share grows (measured: one in 24
    came one in four)."""
    return chance(one_in).flatmap(lambda now: rare if now else common)


def checked_database(url: str) -> str:
    """The database a URL names, if the tests may drop and create tables in it: `dtb` (CI's), `dtb_test` or
    `dtb_test_...`. For a database in a file (DuckDB), the file's name without its suffix; on Oracle, where a user's
    tables are its schema, the user."""
    parsed = make_url(url)
    name = parsed.database or ''
    if parsed.get_backend_name() == 'duckdb':
        name = Path(name).stem
    elif parsed.get_backend_name() == 'oracle':
        name = (parsed.username or '').lower()
    if not (name in ('dtb', 'dtb_test') or name.startswith('dtb_test_')):
        raise RuntimeError(
            'The SQL tests drop and create tables: DTB_SQL_URL and DTB_SQL_ASYNC_URL must name a database called dtb, '
            'dtb_test or dtb_test_...'
        )
    return name


#: The databases that have no async driver (the README lists their async use as unsupported): their leg sets
#: DTB_SQL_URL alone, and each async test skips with NO_ASYNC_DRIVER as its reason.
SYNC_ONLY = frozenset({'duckdb'})
NO_ASYNC_DRIVER = "this leg's database has no async driver, so fetch() cannot run on it"

_SQLALCHEMY = tuple(int(part) for part in version('sqlalchemy').split('.')[:3] if part.isdigit())
#: Whether this SQLAlchemy names the values of a list of `team` as the value of a column `team_1`
OLD_NAMES = _SQLALCHEMY < (2, 0, 56) or (2, 1, 0) <= _SQLALCHEMY < (2, 1, 6)

#: A real database instead of SQLite: a sync URL and an async URL for the same database, both or neither, or the sync
#: URL alone for a database of SYNC_ONLY (the container and DuckDB jobs in CI set them). Each must name a database the
#: tests own (`checked_database`), checked here, before anything connects; before each test, the tables the tests
#: create (TEST_TABLES) are dropped there.
SQL_URLS = (os.environ.get('DTB_SQL_URL', ''), os.environ.get('DTB_SQL_ASYNC_URL', ''))
if SQL_URLS[1] and not SQL_URLS[0]:
    raise RuntimeError('DTB_SQL_ASYNC_URL needs DTB_SQL_URL.')
if SQL_URLS[0] and not SQL_URLS[1] and make_url(SQL_URLS[0]).get_backend_name() not in SYNC_ONLY:
    raise RuntimeError('Set both DTB_SQL_URL and DTB_SQL_ASYNC_URL, or neither.')
for _url in filter(None, SQL_URLS):
    checked_database(_url)

#: The drivers Django's backend of each database DjangoTable answers from connects with (#496, #501, #502): its MySQL
#: backend serves MySQL and MariaDB through mysqlclient alone
_DJANGO_DRIVERS = {'postgresql': ('psycopg', 'psycopg2'), 'mysql': ('mysqldb',), 'mariadb': ('mysqldb',)}


def _django_vendor(url: str) -> str:
    """The database the Django tests run on: the leg's (DTB_SQL_URL), where Django connects to it with the leg's own
    driver, so the leg's environment holds it; else a SQLite file."""
    if not url:
        return 'sqlite'
    dialect = make_url(url).get_dialect()
    return dialect.name if dialect.driver in _DJANGO_DRIVERS.get(dialect.name, ()) else 'sqlite'


#: The database the Django tests (tests/test_django.py) and DjangoTable in the reference property run on
DJANGO_VENDOR = _django_vendor(SQL_URLS[0])
DJANGO_ON_POSTGRESQL = DJANGO_VENDOR == 'postgresql'
DJANGO_ON_MYSQL = DJANGO_VENDOR in ('mysql', 'mariadb')
#: The database of Django's alias `other` on the leg's server: tests/test_django.py creates it when it is missing, and
#: owns its tables
DJANGO_OTHER_DATABASE = 'dtb_test_django_other'

#: Django's backend of each database the Django tests run on
_DJANGO_ENGINES = {'postgresql': 'postgresql', 'mysql': 'mysql', 'mariadb': 'mysql'}


def django_database(sqlite_path: Path) -> dict[str, Any]:
    """Django's `DATABASES` entry for the Django tests: the leg's database (`DJANGO_VENDOR`), else the SQLite file
    given."""
    if DJANGO_VENDOR == 'sqlite':
        return {'ENGINE': 'django.db.backends.sqlite3', 'NAME': str(sqlite_path)}
    url = make_url(SQL_URLS[0])
    return {
        'ENGINE': f'django.db.backends.{_DJANGO_ENGINES[DJANGO_VENDOR]}',
        'NAME': url.database,
        'USER': url.username or '',
        'PASSWORD': url.password or '',
        'HOST': url.host or '',
        'PORT': str(url.port or ''),
    }


#: Two Django aliases whose settings are equal (SQLite's `:memory:`) and whose databases are not
IN_MEMORY = ('memory_one', 'memory_two')
#: A Django alias of a PostgreSQL server nothing listens for: what is built before a connection is opened is built, and
#: the connection then fails. Its driver, psycopg, is loaded only where a test uses it
UNREACHABLE = 'unreachable'


@pytest.fixture(scope='session')
def django_configured(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """Django, configured once for the run (settings can be configured only once in a process): the URLconf of
    tests/test_recipes.py, and the app and databases of tests/test_django.py. The aliases `default` and `recorded`
    name the same database; only the recording test of tests/test_django.py uses `recorded`, so the library's first
    connection to it runs under that test's recorder. The alias `other` names another database (another SQLite file,
    or DJANGO_OTHER_DATABASE on the leg's server, which its test creates). The alias `reference` is the reference
    property's database (tests/test_reference_properties.py): its own SQLite file, or the leg's database. The aliases
    of `IN_MEMORY` are two in-memory SQLite databases of equal settings, on every leg, and `UNREACHABLE` a PostgreSQL
    server that is not there. Every connection of the main thread is closed at the end."""
    # Django ships no type stubs, and the dev group installs none
    import django
    from django.conf import settings
    from django.db import connections

    if not settings.configured:
        folder = tmp_path_factory.mktemp('django')
        database = django_database(folder / 'dtb_test.db')
        other = django_database(folder / 'dtb_test_other.db')
        if DJANGO_VENDOR != 'sqlite':
            other['NAME'] = DJANGO_OTHER_DATABASE
        settings.configure(
            DATABASES={
                'default': database,
                'recorded': dict(database),
                'other': other,
                'reference': django_database(folder / 'reference.db'),
                # Two in-memory SQLite databases of equal settings: each alias's connection holds a database of its own
                **{alias: {'ENGINE': 'django.db.backends.sqlite3', 'NAME': ':memory:'} for alias in IN_MEMORY},
                UNREACHABLE: {
                    'ENGINE': 'django.db.backends.postgresql',
                    'NAME': 'dtb_test',
                    'HOST': '127.0.0.1',
                    'PORT': '1',
                },
            },
            INSTALLED_APPS=['django.contrib.contenttypes', 'tests.djangoapp'],
            DEFAULT_AUTO_FIELD='django.db.models.BigAutoField',
            USE_TZ=True,
            ROOT_URLCONF='tests.test_recipes',
            ALLOWED_HOSTS=['testserver'],
            MIDDLEWARE=[],
        )
        django.setup()
    yield
    connections.close_all()


#: A live OpenSearch or Elasticsearch cluster, for the modules that run against one (the CI jobs start one)
OPENSEARCH_URL = os.environ.get('DTB_OPENSEARCH_URL', '')

#: Either client, as the live modules hold it; both fit the backend's client types (SPEC-L1.2)
type SearchClient = OpenSearch | Elasticsearch
type AsyncSearchClient = AsyncOpenSearch | AsyncElasticsearch


def _server() -> tuple[str, tuple[int, int]]:
    """Which server answers at DTB_OPENSEARCH_URL and its major and minor version, from `GET /`, read once while the
    tests are collected: Elasticsearch's answer has no `version.distribution`, OpenSearch's says `opensearch`. The
    client is chosen by it, as elasticsearch-py refuses OpenSearch; the probe is opensearch-py's, which checks no
    product and reads the URL as the tests' clients do (credentials, TLS)."""
    probe = OpenSearch(hosts=[OPENSEARCH_URL])
    try:
        version = probe.info()['version']
    except Exception as error:
        raise RuntimeError(f'No server answers GET / at DTB_OPENSEARCH_URL: {error!r}') from error
    finally:
        probe.close()
    major, minor = version['number'].split('.')[:2]
    return version.get('distribution', 'elasticsearch'), (int(major), int(minor))


SEARCH_SERVER, SEARCH_VERSION = _server() if OPENSEARCH_URL else ('opensearch', (0, 0))
#: The live cluster is Elasticsearch: where it answers otherwise than OpenSearch, the expected answer says so
ELASTIC = SEARCH_SERVER == 'elasticsearch'
#: The client's error for a request the server refuses with 400, as the live tests expect it
BAD_REQUEST: type[Exception] = BadRequestError if ELASTIC else RequestError


def search_client() -> SearchClient:
    """A sync client of the live cluster's own kind."""
    return Elasticsearch(OPENSEARCH_URL) if ELASTIC else OpenSearch(hosts=[OPENSEARCH_URL])


def async_search_client() -> AsyncSearchClient:
    """An async client of the live cluster's own kind."""
    return AsyncElasticsearch(OPENSEARCH_URL) if ELASTIC else AsyncOpenSearch(hosts=[OPENSEARCH_URL])


def opensearch_live() -> pytest.MarkDecorator:
    """The `pytestmark` of a module that runs against a live cluster: without DTB_OPENSEARCH_URL its tests are
    skipped, and the reason shows in the summary, unless DTB_REQUIRE_OPENSEARCH=1 (the CI job), which makes a missing
    URL an error while the module is collected: a run that skips every test is a failure there."""
    if os.environ.get('DTB_REQUIRE_OPENSEARCH') == '1' and not OPENSEARCH_URL:
        raise RuntimeError('DTB_REQUIRE_OPENSEARCH is set, but DTB_OPENSEARCH_URL is not')
    return pytest.mark.skipif(not OPENSEARCH_URL, reason='DTB_OPENSEARCH_URL is not set')


#: The live MongoDB server of the MongoDB legs (`mongodb://host:port`); its database is `MONGODB_DATABASE`
MONGODB_URL = os.environ.get('DTB_MONGODB_URL', '')
#: The database the live MongoDB tests own: each module drops its collections first
MONGODB_DATABASE = 'dtb_test'


def mongodb_live() -> pytest.MarkDecorator:
    """The `pytestmark` of a module that runs against a live MongoDB: without DTB_MONGODB_URL its tests are skipped,
    and the reason shows in the summary, unless DTB_REQUIRE_MONGODB=1 (the CI job), which makes a missing URL an error
    while the module is collected."""
    if os.environ.get('DTB_REQUIRE_MONGODB') == '1' and not MONGODB_URL:
        raise RuntimeError('DTB_REQUIRE_MONGODB is set, but DTB_MONGODB_URL is not')
    return pytest.mark.skipif(not MONGODB_URL, reason='DTB_MONGODB_URL is not set')


def async_engine(url: str) -> AsyncEngine:
    """The async engine of the tests; on a leg without an async driver (an empty ``url``), the test skips. asyncpg
    does not read ``PGTZ`` (libpq's variable, which psycopg and psycopg2 read): the first run on CI showed its session
    in UTC beside the sync one in the zone ``PGTZ`` names. So where ``PGTZ`` is set, it is asked for that zone as
    asyncpg takes a setting, and the async leg runs in the same far-from-UTC zone."""
    if not url:
        pytest.skip(NO_ASYNC_DRIVER)
    connect_args: dict[str, Any] = {}
    if make_url(url).get_driver_name() == 'asyncpg' and (zone := os.environ.get('PGTZ')):
        connect_args['server_settings'] = {'timezone': zone}
    return create_async_engine(url, connect_args=connect_args)


async def async_time_zone() -> str:
    """The session time zone of a connection of the async driver: libpq reads PGTZ, but a driver that does not use
    libpq may not, so the async tests could run in UTC while the sync ones do not."""
    engine = async_engine(SQL_URLS[1])
    try:
        async with engine.connect() as connection:
            return str((await connection.exec_driver_sql('SHOW TimeZone')).scalar())
    finally:
        await engine.dispose()


def pytest_report_header() -> list[str]:
    """The real servers the tests run on, with their versions, so a run cannot pass on SQLite unnoticed."""
    lines: list[str] = []
    if SQL_URLS[0]:
        engine = create_engine(SQL_URLS[0])
        with engine.connect() as connection:
            version = '.'.join(map(str, connection.dialect.server_version_info or ()))
            if engine.dialect.name == 'postgresql':  # a non-UTC session is what makes the timezone test bite
                zone = connection.exec_driver_sql('SHOW TimeZone').scalar()
                version += f', session TimeZone {zone} (sync), {asyncio.run(async_time_zone())} (async)'
        engine.dispose()
        lines.append(f'SQL tests on {engine.dialect.name} {version}')
        lines.append(f'Django tests on {DJANGO_VENDOR}')
    if OPENSEARCH_URL:
        lines.append(f'Search tests on {SEARCH_SERVER} {".".join(map(str, SEARCH_VERSION))}')
    return lines


@compiles(CreateColumn, 'duckdb')
def _no_serial(element: CreateColumn[Any], compiler: DDLCompiler, **kw: Any) -> str:
    """duckdb-engine writes an integer primary key as PostgreSQL's SERIAL, a type DuckDB lacks; the tests insert every
    id, so a plain integer column does."""
    text = compiler.visit_create_column(element, **kw) or ''
    return re.sub(
        r'\b(SMALL|BIG)?SERIAL\b',
        lambda serial: {'SMALL': 'SMALLINT', 'BIG': 'BIGINT'}.get(serial[1] or '', 'INTEGER'),
        text,
    )


if SQL_URLS[0] and make_url(SQL_URLS[0]).get_backend_name() == 'duckdb':
    # duckdb-engine leaves SQLAlchemy's `supports_native_decimal` False, so a Decimal bound through a Numeric goes as
    # a float and 12345678901234567.89 is stored as 12345678901234567.8152597504 (MEASURED, duckdb-engine 0.17.0). The
    # tests' rows must hold what they say; the library's own bound numbers do not rely on this (SPEC-F25.17).
    make_url(SQL_URLS[0]).get_dialect().supports_native_decimal = True


metadata = MetaData()
#: `dtb_test_tags` and `dtb_test_stamps` are created by tests in test_sql.py, `dtb_test_tags` also by test_sql_ranked.py
#: and the reference property, and `dtb_test_panes` by the option-list property (tests/test_reference_properties.py)
TEST_TABLES = frozenset({'dtb_test_people', 'dtb_test_tags', 'dtb_test_stamps', 'dtb_test_panes', 'dtb_test_shown'})
#: The tables of search by meaning, created on PostgreSQL with pgvector only, so dropped there only: `dtb_test_vec_items`
#: `dtb_test_vec_keys` and `dtb_test_vec_chunks` by tests/test_sql_vector.py, `dtb_test_vec_tags` by the reference
#: property's vector leg
PGVECTOR_TABLES = frozenset({'dtb_test_vec_items', 'dtb_test_vec_keys', 'dtb_test_vec_tags', 'dtb_test_vec_chunks'})

people = Table(
    'dtb_test_people',
    metadata,
    SQLColumn('id', Integer, primary_key=True),
    SQLColumn('name', String(50)),
    SQLColumn('email_address', String(100), nullable=True),
    SQLColumn('age', SmallInteger, nullable=True),
    SQLColumn('born', Date, nullable=True),
    SQLColumn('seen', DateTime, nullable=True),
    # TIMESTAMPTZ, DATETIMEOFFSET, TIMESTAMP WITH TIME ZONE (DATETIME on MySQL and SQLite). SQLAlchemy writes this type
    # as a DATE on Oracle, which stores no offset, so Oracle gets its own type
    SQLColumn(
        'seen_tz',
        DateTime(timezone=True).with_variant(oracle.TIMESTAMP(timezone=True), 'oracle'),
        nullable=True,
    ),
    SQLColumn('team', String(20)),
    SQLColumn('secret', String(50)),
    SQLColumn('active', Boolean, nullable=True),  # BOOLEAN (SQLite stores 1 and 0), BIT, TINYINT(1)
)

ROWS: list[dict[str, Any]] = [
    {
        'id': 1, 'name': 'Ann', 'email_address': 'ann@example.org', 'age': 31, 'born': date(1994, 3, 1),
        'seen': datetime(2026, 7, 15, 23, 59), 'seen_tz': datetime(2026, 7, 15, 23, 59, tzinfo=UTC),
        'team': 'red', 'secret': 's1', 'active': True,
    },
    {
        'id': 2, 'name': 'Bob', 'email_address': None, 'age': 45, 'born': date(1980, 7, 15),
        'seen': datetime(2026, 7, 16, 0, 0), 'seen_tz': datetime(2026, 7, 16, 0, 0, tzinfo=UTC),
        'team': 'blue', 'secret': 's2', 'active': False,
    },
    {
        'id': 3, 'name': 'anna_100%', 'email_address': '', 'age': None, 'born': None,
        'seen': None, 'seen_tz': None, 'team': 'red', 'secret': 's3', 'active': None,
    },
    {
        'id': 4, 'name': 'Cy', 'email_address': 'cy@example.org', 'age': 31, 'born': date(2001, 12, 31),
        'seen': datetime(2025, 1, 1, 12, 0), 'seen_tz': datetime(2025, 1, 1, 12, 0, tzinfo=UTC),
        'team': 'green', 'secret': 's4', 'active': True,
    },
    {
        'id': 5, 'name': 'Dee', 'email_address': 'dee@example.org', 'age': 60, 'born': date(1966, 7, 1),
        'seen': datetime(2026, 7, 14, 20, 0), 'seen_tz': datetime(2026, 7, 14, 20, 0, tzinfo=UTC),
        'team': 'blue', 'secret': 's5', 'active': False,
    },
]  # fmt: skip


def zones_back_on_oracle(connection: Connection | Session, offset: str = '+00:00', from_id: int = 0) -> None:
    """python-oracledb writes an aware datetime's wall time without its offset, which Oracle then reads in the session's
    zone (docs/databases.md): on Oracle, `seen_tz`'s wall times get ``offset`` back, in the rows from ``from_id`` on."""
    bind = connection.get_bind() if isinstance(connection, Session) else connection
    if bind.dialect.name == 'oracle':
        update = (
            'UPDATE dtb_test_people SET seen_tz = FROM_TZ(CAST(seen_tz AS TIMESTAMP), :offset) WHERE id >= :from_id'
        )
        connection.execute(text(update), {'offset': offset, 'from_id': from_id})


@pytest.fixture
def database(tmp_path: Path) -> tuple[str, str]:
    """The sync and async URL of a database where the tests' tables (TEST_TABLES) were dropped and
    ``dtb_test_people`` recreated with ROWS; no other table is touched."""
    path = tmp_path / 'people.db'
    urls = SQL_URLS if SQL_URLS[0] else (f'sqlite:///{path}', f'sqlite+aiosqlite:///{path}')
    engine = create_engine(urls[0])
    with engine.begin() as connection:
        # What an earlier test left, dropped by name: duckdb-engine cannot reflect a table under SQLAlchemy 2.1
        for name in sorted(TEST_TABLES | (PGVECTOR_TABLES if PGVECTOR_LEG else frozenset())):
            Table(name, MetaData()).drop(connection, checkfirst=True)
        metadata.create_all(connection)
        connection.execute(people.insert(), ROWS)
        zones_back_on_oracle(connection)
    engine.dispose()
    return urls


@pytest.fixture
def session(database: tuple[str, str]) -> Iterator[Session]:
    engine = create_engine(database[0])
    with Session(engine) as session:
        yield session
    engine.dispose()


@pytest.fixture
def no_full_collection() -> Iterator[None]:
    """No garbage collection while a test with a 0.3 s TTL runs, which expects a read a few milliseconds after a store
    to find the entry. A full collection of the suite's garbage took 0.23 to 0.26 s on a laptop and runs slower on CI;
    one between the store and that read expires the entry (the likely cause of two failures of the same test on CI's
    psycopg2 leg). Collected once before the test instead."""
    gc.collect()
    gc.disable()
    try:
        yield
    finally:
        gc.enable()


class Awaitable:
    """A sync ``Session`` or ``Connection`` behind the awaitable methods the tests call on an ``AsyncSession``, for a leg
    whose database has no async driver (SYNC_ONLY): `fetch`'s flow then runs its statements on the database, though no
    async driver does. Everything else is the wrapped object's own. It counts as SQLAlchemy's, as a cache serves no other
    class (`sends_as_written`)."""

    __module__ = 'sqlalchemy.stand_in'

    def __init__(self, wrapped: Session | Connection) -> None:
        self.wrapped = wrapped

    def __getattr__(self, name: str) -> Any:
        return getattr(self.wrapped, name)

    async def execute(self, statement: Any, *args: Any, **kwargs: Any) -> Any:
        return self.wrapped.execute(statement, *args, **kwargs)

    async def connection(self, **kwargs: Any) -> 'Awaitable':  # `bind_arguments`, as an AsyncSession takes them
        return Awaitable(cast('Session', self.wrapped).connection(**kwargs))

    async def run_sync(self, function: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        return function(self.wrapped, *args, **kwargs)

    async def rollback(self) -> None:
        self.wrapped.rollback()

    async def commit(self) -> None:
        self.wrapped.commit()

    @property
    def sync_session(self) -> Session | Connection:
        return self.wrapped


def as_async_session(awaitable: object) -> AsyncSession:
    """An `Awaitable` where the tests are typed for an ``AsyncSession``: they call only what it provides."""
    return cast('AsyncSession', awaitable)


@pytest.fixture
async def async_session(database: tuple[str, str]) -> AsyncIterator[AsyncSession]:
    """An ``AsyncSession`` on the leg's database; where it has no async driver, its sync session as an `Awaitable`."""
    if not database[1]:
        engine = create_engine(database[0])
        with Session(engine) as session:
            yield as_async_session(Awaitable(session))
        engine.dispose()
        return
    engine = async_engine(database[1])
    async with AsyncSession(engine) as session:
        yield session
    await engine.dispose()


#: What a log record holds about the moment and the place of the call: its own digits, which a test that looks for a
#: number of its own in a log line must not trip over
VOLATILE_RECORD_ATTRIBUTES = frozenset(
    {
        'created',
        'msecs',
        'relativeCreated',
        'thread',
        'threadName',
        'process',
        'processName',
        'taskName',
        'lineno',
    }
)


def logged_text(caplog: pytest.LogCaptureFixture) -> str:
    """Every log record of the test as text, without the attributes that hold the record's own time, ids and line
    number. A digit needle (``'4242'``) can match those by chance; the message, the arguments and any ``extra`` stay."""
    return repr(
        [
            {key: value for key, value in vars(record).items() if key not in VOLATILE_RECORD_ATTRIBUTES}
            for record in caplog.records
        ]
    )


@dataclass
class Wrapped:
    """A dataclass a row hook may return a cell of, holding bytes that are not UTF-8."""

    blob: bytes


class WrappedModel(BaseModel):
    """A Pydantic model a row hook may return a cell of, holding bytes that are not UTF-8."""

    blob: bytes


class Colour(Enum):
    """An app's enum, whose members a row hook may put in a row."""

    RED = 'red'


#: A row of the Python values a driver or a row hook gives that JSON holds in another form, and that form, as
#: `model_dump_json()` writes it (PRD-R5): ISO 8601 text for a date, a time and a duration, a Decimal as its text (its
#: trailing zero kept), a UUID as its text, an enum member as its value, a set as a list, NaN and infinity as null, an
#: integer past 2**64 whole, a mapping's keys as text, binary values as text or hex (PRD-R1)
PYTHON_ROW: dict[str, Any] = {
    'day': date(2024, 2, 29),
    'naive': datetime(2024, 2, 29, 13, 4, 5, 123456),
    'aware': datetime(2024, 2, 29, 13, 4, 5, 123456, tzinfo=timezone(timedelta(hours=-10))),
    'clock': time(13, 4, 5, 123456),
    'span': timedelta(days=1, hours=2, seconds=3, microseconds=500000),
    'amount': Decimal('1.10'),
    'token': UUID(int=1),
    'colour': Colour.RED,
    'flags': {3},
    'nan': math.nan,
    'inf': math.inf,
    'ninf': -math.inf,
    'big': 2**70,
    'negzero': -0.0,
    'nested': {1: 'one', 'two': [2.5, None], 1.5: {Colour.RED: True}},
    'blob': b'\x00\xff',
    'text': memoryview(b'ok'),
}
JSON_ROW: dict[str, Any] = {
    'day': '2024-02-29',
    'naive': '2024-02-29T13:04:05.123456',
    'aware': '2024-02-29T13:04:05.123456-10:00',
    'clock': '13:04:05.123456',
    'span': 'P1DT2H3.5S',
    'amount': '1.10',
    'token': '00000000-0000-0000-0000-000000000001',
    'colour': 'red',
    'flags': [3],
    'nan': None,
    'inf': None,
    'ninf': None,
    'big': 1180591620717411303424,
    'negzero': -0.0,
    'nested': {'1': 'one', 'two': [2.5, None], '1.5': {'red': True}},
    'blob': '00ff',
    'text': 'ok',
}


def _written(response: Any) -> None:
    json.loads(response.model_dump_json())  # to_dict() takes the same path (PRD-R5)


def refusal(error: Exception, column: str) -> str | None:
    """None where ``error`` is a clear refusal (it names the ``column`` and `RowHooks`), else what it says. Pydantic
    wraps an error raised while it writes an answer in its own class, so the message decides, not the class: a bare
    "Unable to serialize unknown type" names neither."""
    message = str(error)
    if f'"{column}"' in message and 'RowHooks' in message:
        return None
    return f'{type(error).__name__}: {message[:160]}'


def unwritten(fetch: Callable[[], Any], column: str) -> str | None:
    """SPEC-R1.3's outcome of ``fetch``, an answer, as what is wrong with it, or None when it is right: the answer is
    written by `model_dump_json()` (as JSON that parses; `to_dict()` holds those values), or the fetch or the dump
    fails with an error that names the declared ``column`` and the fix (`RowHooks(shape=...)`). A bare Pydantic serialisation error ("Unable to serialize unknown type"), or any
    error that names neither, is wrong. It does not look for the value's Python type in the message."""
    try:
        _written(fetch())
    except Exception as error:  # the outcome of every type's failure, in one run
        return refusal(error, column)
    return None


async def unwritten_async(fetch: Callable[[], AwaitableOf[Any]], column: str) -> str | None:
    """``unwritten`` for an async fetch."""
    try:
        _written(await fetch())
    except Exception as error:  # the outcome of every type's failure, in one run
        return refusal(error, column)
    return None


def request(
    *names: str,
    column_search: dict[str, dict[str, Any]] | None = None,
    flags: dict[str, dict[str, Any]] | None = None,
    **body: Any,
) -> DTParams:
    """A request for the columns ``names``, as DataTables sends it, with ``body`` merged in. ``column_search`` gives
    a column's search by its name (``{'age': {'value': '31'}}``) and ``flags`` its other fields
    (``{'team': {'orderable': False}}``, or ``{'': {'data': None}}`` for a column that only renders), so the request
    is parsed with them."""
    searches, fields = column_search or {}, flags or {}
    columns = [
        {
            'data': name,
            'name': '',
            'searchable': True,
            'orderable': True,
            'search': {'value': '', 'regex': False, **searches.get(name, {})},
            **fields.get(name, {}),
        }
        for name in names
    ]
    return parse_request({'draw': 1, 'start': 0, 'length': 10, 'columns': columns, **body})


def form_request(datas: tuple[str, ...], *pairs: tuple[str, str]) -> DTParams:
    """A form body as DataTables posts it: one searchable column per ``data`` in ``datas`` (text, as a form carries an
    integer `data` too), with ``pairs`` added: ``searchPanes[user.name][0]=ann`` and the like."""
    form = [('draw', '1'), ('start', '0'), ('length', '10')]
    for index, data in enumerate(datas):
        form += [(f'columns[{index}][data]', data), (f'columns[{index}][searchable]', 'true')]
    return parse_request([*form, *pairs])


#: PRD-E2's list, closed: the only codes a user error is answered with
ERROR_CODES = frozenset(
    {
        'invalid_filter',
        'invalid_character',
        'value_too_long',
        'too_many_words',
        'request_too_large',
        'invalid_date',
        'invalid_number',
        'page_out_of_range',
    }
)


#: Sixteen words (PRD-F14's cap), all substrings of `ann@example.org`
LARGEST_WORDS = 'ann an nn a n ex xa am mp pl le or rg org ple example'


def criterion(column: str, condition: str, *values: str) -> dict[str, Any]:
    return {
        'searchBuilder': {
            'logic': 'AND',
            'criteria': [{'condition': condition, 'origData': column, 'value': list(values)}],
        }
    }


def many(name: str, **options: Any) -> Column:
    """A column declared ``many=True`` (#489): its field holds several values. The keyword goes in through a mapping so
    that, without it, each test fails at this one call with Python's own ``unexpected keyword argument``."""
    declared: dict[str, Any] = {'many': True, **options}
    return Column(name, **declared)


def ranking(keys: object) -> dict[str, Any]:
    """The keyword of `fetch` and `fetch_sync` that passes the app's ranked list of keys (PRD-F48, #547), as
    ``**ranking(keys)``. `SQLTable`, `DjangoTable`, `MongoTable` and `SearchTable` take it; it goes in through a
    mapping because ``keys`` is any object, since the tests also pass the app's mistakes (a set, a str, a key of
    another kind), which the keyword's declared type would refuse."""
    return {'ranked': keys}


# -- search by meaning (PRD-D25, PRD-F49, #553) -------------------------------------------------------------------------


def nearest(vector: object) -> dict[str, Any]:
    """The keyword of `fetch` and `fetch_sync` that passes a query vector (PRD-F49), as ``**nearest(vector)``: through a
    mapping, since the tests also pass the app's mistakes (text, a mapping, a NaN), which its declared type would
    refuse."""
    return {'query_vector': vector}


def words_search(query: Callable[[Any], Any], top_k: object = None) -> FullTextSearch[Any]:
    """`FullTextSearch(query)`, with ``top_k`` where it is not None (PRD-F50, #603), built when a test runs: the keyword
    goes in through a mapping, since the tests also pass the app's mistakes, which its declared type would refuse, and
    without it each test fails at this one call with Python's own "unexpected keyword argument 'top_k'"."""
    declared: dict[str, Any] = {} if top_k is None else {'top_k': top_k}
    return FullTextSearch(query, **declared)


def by_child_text(relation: object) -> dict[str, Any]:
    """The keyword of `DjangoTable` that names the many-valued relation whose rows' texts rank each row (#678), as
    ``**by_child_text('chunks')``: through a mapping, since the tests also pass names the table refuses, and without
    the keyword each test fails at this one call with Python's own "unexpected keyword argument 'child_text'"."""
    return {'child_text': relation}


def vector_text(vector: object) -> str | None:
    """A vector as pgvector reads it in text (`[1,2,3]`), None for NULL."""
    return None if vector is None else '[' + ','.join(str(each) for each in cast('list[object]', vector)) + ']'


class Vector(UserDefinedType[list[int]]):
    """A pgvector `vector(n)` column, declared without pgvector's Python package (PRD-D25 needs none): created as
    `vector(n)`, and written from a list of numbers as its text with a cast, which every PostgreSQL driver binds. The
    tests load rows through the sync driver only; how the library binds a query vector is its own."""

    cache_ok = True

    def __init__(self, dimensions: int) -> None:
        self.dimensions = dimensions

    def get_col_spec(self, **kw: Any) -> str:
        return f'vector({self.dimensions})'

    def bind_processor(self, dialect: Dialect) -> Any:
        return vector_text

    def bind_expression(self, bindvalue: BindParameter[list[int]]) -> ColumnElement[list[int]]:
        return sql_cast(bindvalue, self)


def _pgvector_leg() -> bool:
    """Whether the leg's database is PostgreSQL, the only one whose extension pgvector is (PRD-D25)."""
    return bool(SQL_URLS[0]) and make_url(SQL_URLS[0]).get_backend_name() == 'postgresql'


PGVECTOR_LEG = _pgvector_leg()
#: The reason a test of search by meaning against the database does not run elsewhere, said in its skip
NO_PGVECTOR = (
    'this test needs PostgreSQL with pgvector (PRD-D25): SQLite, MySQL, MariaDB, SQL Server, Oracle and DuckDB have no '
    'pgvector, so this leg has none to test (SQLite with sqlite-vec has tests/test_sql_vector_sqlite.py, DuckDB '
    'tests/test_sql_vector_duckdb.py, Oracle tests/test_sql_vector_oracle.py, MariaDB tests/test_sql_vector_mariadb.py, '
    'SQL Server 2025 tests/test_sql_vector_sqlserver.py)'
)
ON_PGVECTOR = pytest.mark.skipif(not PGVECTOR_LEG, reason=NO_PGVECTOR)

#: Why the tests of search by meaning on SQLite skip: Python's documentation says a build may lack loadable extensions,
#: as macOS's own /usr/bin/python3 does (decision 030). DTB_REQUIRE_SQLITE_VEC=1 (a CI leg) makes it a failure instead
NO_LOADABLE_EXTENSIONS = (
    "this Python's sqlite3 cannot load an extension (sqlite3.Connection has no enable_load_extension), so sqlite-vec "
    'cannot be loaded'
)


#: docs/usage.md's block that loads sqlite-vec on each connection of a pysqlite and of an aiosqlite engine, as the app
#: adds it (decision 030, point 6): the library loads no extension
(SQLITE_VEC_BLOCK,) = [
    block
    for block in re.findall(
        r'```python\n(.*?)```', (Path(__file__).parents[1] / 'docs' / 'usage.md').read_text(), re.DOTALL
    )
    if 'sqlite_vec.load(connection)' in block
]


def guide_listeners() -> tuple[Callable[..., None], Callable[..., None]]:
    """The `connect` listeners of `SQLITE_VEC_BLOCK` as printed, the sync one and the async one (on the engine's
    `sync_engine`), which every test of search by meaning on SQLite runs: the block's own engines never connect."""
    scope: dict[str, Any] = {'__name__': 'guide'}
    exec(compile(SQLITE_VEC_BLOCK, 'docs/usage.md', 'exec'), scope)  # noqa: S102
    return scope['load_sqlite_vec'], scope['load_sqlite_vec_async']


@dataclass
class VecEngines:
    """A pysqlite and an aiosqlite engine on one SQLite file, each connection with sqlite-vec loaded by the guide's
    listener (`guide_listeners`), and every statement either sends with its parameters and its compiled form
    (`sent`)."""

    engine: Engine
    async_engine: AsyncEngine
    path: Path
    sent: list[tuple[str, Any, object]] = field(default_factory=list)

    def statements(self) -> list[str]:
        """The text of every statement sent."""
        return [statement for statement, _, _ in self.sent]


@pytest.fixture
async def sqlite_vec(tmp_path: Path) -> AsyncIterator[VecEngines]:
    """`VecEngines` on a new SQLite file (PRD-D25 on SQLite, #640). On a Python whose sqlite3 cannot load an extension
    the test skips, saying so (`NO_LOADABLE_EXTENSIONS`), unless DTB_REQUIRE_SQLITE_VEC=1; it skips for nothing else."""
    if not hasattr(sqlite3.Connection, 'enable_load_extension'):
        if os.environ.get('DTB_REQUIRE_SQLITE_VEC') == '1':
            pytest.fail(f'DTB_REQUIRE_SQLITE_VEC is set, and {NO_LOADABLE_EXTENSIONS}')
        pytest.skip(NO_LOADABLE_EXTENSIONS)
    path = tmp_path / 'vectors.db'
    engines = VecEngines(create_engine(f'sqlite:///{path}'), create_async_engine(f'sqlite+aiosqlite:///{path}'), path)
    load, load_async = guide_listeners()
    event.listen(engines.engine, 'connect', load)
    event.listen(engines.async_engine.sync_engine, 'connect', load_async)

    def record(_conn: object, _cursor: object, statement: str, parameters: Any, context: Any, _many: bool) -> None:
        engines.sent.append((statement, parameters, context.compiled))

    for each in (engines.engine, engines.async_engine.sync_engine):
        event.listen(each, 'before_cursor_execute', record)
    try:
        yield engines
    finally:
        engines.engine.dispose()
        await engines.async_engine.dispose()


def columncontrol(column: str, logic: str, value: str = '', **extra: Any) -> dict[str, dict[str, Any]]:
    """The ``flags`` of `request` that give ``column`` ColumnControl's search, as the client sends it (decision 007)."""
    search = {'value': value, 'logic': logic, 'type': 'text', **extra}
    return {column: {'columnControl': {'search': search}}}


def columncontrol_list(column: str, values: list[str]) -> dict[str, dict[str, Any]]:
    """The ``flags`` that give ``column`` ColumnControl's list: an object keyed by index, as the client sends it."""
    return {column: {'columnControl': {'list': {str(index): value for index, value in enumerate(values)}}}}


def leaf(column: str) -> dict[str, Any]:
    return {'condition': '=', 'origData': column, 'value': ['Ann']}


def nested(depth: int, column: str) -> dict[str, Any]:
    """A SearchBuilder tree ``depth`` groups deep, the root counted as 1, AND and OR alternating. Each group holds a
    criterion beside the next group, so the plan cannot collapse it: this is the shape that raised `RecursionError`
    at 200 groups before PRD-F38's bounds."""
    tree: dict[str, Any] = {'logic': 'AND', 'criteria': [leaf(column)]}
    for level in range(depth - 1):
        tree = {'logic': 'OR' if level % 2 == 0 else 'AND', 'criteria': [leaf(column), tree]}
    return tree


def flat(count: int, column: str) -> dict[str, Any]:
    """A SearchBuilder tree of one group holding ``count`` criteria."""
    return {'logic': 'AND', 'criteria': [leaf(column) for _ in range(count)]}


def exact_values(count: int, first: str) -> list[str]:
    """``count`` values, ``first`` among them and the rest matching nothing."""
    return [first, *(f'v{number}' for number in range(count - 1))]


class Labelled(BaseModel, extra='allow'):
    """A row model that adds one field, `label`, to what the table reads."""

    label: str


def labelled(key: str) -> RowHooks:
    """Hooks that shape each row through `Labelled`, naming it by the row's `key` column (SPEC-R2.1)."""
    return RowHooks(shape=lambda row: Labelled(label=f'label {row[key]}', **row).model_dump())


BRACKETED = [
    ('draw', '4'),
    ('start', '0'),
    ('length', '10'),
    ('columns[0][data]', 'id'),
    ('columns[1][data]', 'name'),
    ('columns[1][search][value]', 'ann'),
    ('columns[1][search][regex]', 'false'),
    ('columns[2][data]', 'team'),
    ('columns[2][orderable]', 'false'),
    ('order[0][column]', '0'),
    ('order[0][dir]', 'desc'),
    ('order[0][name]', ''),
    ('search[value]', 'r'),
    ('search[regex]', 'false'),
]


def reshaped(key: str, form: str) -> str:
    """``columns[1][search][value]`` as ``columns[1].search.value`` (spring), ``columns.1.search.value`` (dots) or
    ``columns.1[search].value`` (mixed)."""
    head, *parts = key.replace(']', '').split('[')
    if form == 'spring':  # spring-data-jpa-datatables' flatten(): indexes stay bracketed, names are dotted
        return head + ''.join(f'[{part}]' if part.isdigit() else f'.{part}' for part in parts)
    if form == 'mixed':  # dots and brackets alternate, each following the other kind
        return head + ''.join(f'[{part}]' if position % 2 else f'.{part}' for position, part in enumerate(parts))
    return '.'.join([head, *parts])


# -- total stores that are no TotalCache (PRD-C18) ---


class Store:
    """A total store that is no `TotalCache`: a dict, with the keys it was given and the number of `put` calls kept for
    the tests to read."""

    def __init__(self) -> None:
        self.totals: dict[str, int] = {}
        self.keys: list[str] = []
        self.puts = 0

    def get(self, key: str) -> int | None:
        self.keys.append(key)
        return self.totals.get(key)

    def put(self, key: str, total: int) -> None:
        self.keys.append(key)
        self.puts += 1
        self.totals[key] = total


class AsyncStore:
    """`Store` with coroutine methods, for `fetch`."""

    def __init__(self) -> None:
        self.inner = Store()

    async def get(self, key: str) -> int | None:
        return self.inner.get(key)

    async def put(self, key: str, total: int) -> None:
        self.inner.put(key, total)

    @property
    def keys(self) -> list[str]:
        return self.inner.keys


class EmptyStore(Store):
    """Holds totals but says it is empty, as a container whose `__len__` counts something else does."""

    def __len__(self) -> int:
        return 0


class AwaitingStore:
    """An async store whose methods are plain functions returning awaitables: no `iscoroutinefunction` sees it."""

    def __init__(self) -> None:
        self.inner = AsyncStore()

    def get(self, key: str) -> 'CoroutineType[Any, Any, int | None]':
        return self.inner.get(key)

    def put(self, key: str, total: int) -> 'CoroutineType[Any, Any, None]':
        return self.inner.put(key, total)

    @property
    def keys(self) -> list[str]:
        return self.inner.keys


# -- the number kinds of an index column (PRD-D23, decision 011), shared by the recording and the live tests ---

INTEGER_BOUNDS = '-2147483648 and 2147483647'
KIND_BOUNDS = {
    'byte': INTEGER_BOUNDS,  # OpenSearch refuses a byte or a short only beyond an integer's range
    'short': INTEGER_BOUNDS,
    'integer': INTEGER_BOUNDS,
    'long': '-9223372036854775808 and 9223372036854775807',
    'unsigned_long': '0 and 18446744073709551615',
    'float': '-3.4028234663852886e+38 and 3.4028234663852886e+38',
    'half_float': '-65504 and 65504',
}
#: (kind, a value OpenSearch answers, a value it refuses). Mostly the last and the first either side of the edge:
#: `float`'s are the last double that rounds to a finite float (to FLT_MAX) and the first that rounds to infinity, and
#: `half_float`'s 65519 and 65520, the whole numbers either side of its edge, which the measurement found on both
#: servers. `half_float-through-float` is 65519.99 and 65519.999, a pair that straddles the edge without being its last
#: and first: a `half_float` field reads a number as a 32-bit float first, so the edge is, computed from that,
#: 65519.998046875 (the float tie that rounds to 65520.0) and 65519.999 is the float 65520.0 (the server's 400 for it,
#: on both servers, CI run 46091503895), where rounded straight to half it would be 65504. `float-whole-high` and
#: `float-whole-low` are the last and the first whole number of `float`'s edge, 2^128 - 2^103 - 1 and 2^128 - 2^103:
#: the server rounds a whole number straight to a float, so the first is the tie that rounds to infinity and the last
#: rounds to FLT_MAX, though as a double it is the tie too (measured on both servers, #353).
NUMBER_EDGES = [
    pytest.param('byte', '2147483647', '2147483648', id='byte-high'),
    pytest.param('byte', '-2147483648', '-2147483649', id='byte-low'),
    pytest.param('short', '2147483647', '2147483648', id='short-high'),
    pytest.param('short', '-2147483648', '-2147483649', id='short-low'),
    pytest.param('integer', '2147483647', '2147483648', id='integer-high'),
    pytest.param('integer', '-2147483648', '-2147483649', id='integer-low'),
    pytest.param('long', str(2**63 - 1), str(2**63), id='long-high'),
    pytest.param('long', str(-(2**63)), str(-(2**63) - 1), id='long-low'),
    pytest.param('unsigned_long', str(2**64 - 1), str(2**64), id='unsigned_long-high'),
    pytest.param('unsigned_long', '0', '-1', id='unsigned_long-low'),
    pytest.param('float', '3.4028235677973362e38', '3.4028235677973366e38', id='float-high'),
    pytest.param('float', '-3.4028235677973362e38', '-3.4028235677973366e38', id='float-low'),
    pytest.param('float', str(2**128 - 2**103 - 1), str(2**128 - 2**103), id='float-whole-high'),
    pytest.param('float', str(-(2**128) + 2**103 + 1), str(-(2**128) + 2**103), id='float-whole-low'),
    pytest.param('half_float', '65519', '65520', id='half_float-high'),
    pytest.param('half_float', '-65519', '-65520', id='half_float-low'),
    pytest.param('half_float', '65519.99', '65519.999', id='half_float-through-float'),
]


def number_edge(name: str) -> Any:
    """The `NUMBER_EDGES` pair with this id, for a test that wants a few of them."""
    return next(edge for edge in NUMBER_EDGES if edge.id == name)


def elastic_answer(body: Mapping[str, Any], *, product: str | None = 'Elasticsearch') -> ObjectApiResponse[Any]:
    """``body`` as elasticsearch-py answers it: an ``ObjectApiResponse``, which is no ``Mapping``, whose ``meta``
    carries the response headers; ``product`` is the ``x-elastic-product`` header, which Elasticsearch sends and
    OpenSearch does not (None leaves it out)."""
    headers = HttpHeaders(
        {'content-type': 'application/json'} | ({} if product is None else {'x-elastic-product': product})
    )
    meta = ApiResponseMeta(200, '1.1', headers, 0.0, NodeConfig('http', 'localhost', 9200))
    return ObjectApiResponse(body=body, meta=meta)


def cost(read: Callable[[], object]) -> tuple[int, int]:
    """The peak memory and the function calls of ``read``, read or refused."""
    calls = 0

    def count(_frame: object, event: str, _arg: object) -> None:
        nonlocal calls
        if event in {'call', 'c_call'}:
            calls += 1

    tracemalloc.start()
    sys.setprofile(count)
    try:
        read()
    except MalformedRequestError:
        pass
    finally:
        sys.setprofile(None)
        peak = tracemalloc.get_traced_memory()[1]
        tracemalloc.stop()
    return peak, calls
