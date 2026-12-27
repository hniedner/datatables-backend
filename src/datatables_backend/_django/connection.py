"""An engine over Django's own connection: SQLAlchemy runs every statement through Django's cursor."""

from __future__ import annotations

from collections.abc import Callable
from collections.abc import Generator
from collections.abc import Mapping
from collections.abc import Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date
from datetime import datetime
from datetime import time
from datetime import timedelta
import hashlib
import re
import threading
from typing import TYPE_CHECKING
from typing import Protocol
from typing import cast
from typing import override
import uuid

from django.db import connections
from sqlalchemy import Engine
from sqlalchemy import create_engine
from sqlalchemy.dialects import registry
from sqlalchemy.dialects.mysql.mariadb import MariaDBDialect
from sqlalchemy.dialects.mysql.mysqldb import MySQLDialect_mysqldb
from sqlalchemy.dialects.postgresql.psycopg import PGCompiler_psycopg
from sqlalchemy.dialects.postgresql.psycopg import PGDialect_psycopg
from sqlalchemy.dialects.postgresql.psycopg2 import PGDialect_psycopg2
from sqlalchemy.dialects.postgresql.psycopg2 import PGExecutionContext_psycopg2
from sqlalchemy.engine import URL
from sqlalchemy.pool import NullPool

from ..protocol import SchemaError

if TYPE_CHECKING:
    from types import ModuleType

    from django.db.backends.base.base import BaseDatabaseWrapper
    from sqlalchemy import Connection as SAConnection
    from sqlalchemy.engine.interfaces import DBAPIConnection
    from sqlalchemy.types import TypeEngine

#: Each alias's engine, with the URL it was made for: a new URL (the alias's settings changed) makes a new engine
_ENGINES: dict[str, tuple[URL, Engine]] = {}
_LOCK = threading.Lock()

#: The settings of a Django database that decide which rows its connections see; never its password
_IDENTITY = ('ENGINE', 'HOST', 'PORT', 'NAME', 'USER', 'OPTIONS')
#: The ``OPTIONS`` that hold no secret. With any other, ``_PROCESS`` is in the digest too: a shared store then gives
#: nobody a digest by which to try a guess at the secret, and processes share nothing. So it is of a database in memory
_PLAIN = frozenset({
    'timeout', 'transaction_mode', 'isolation_level', 'charset', 'collation', 'sql_mode', 'use_unicode', 'sslmode',
    'ssl_mode', 'connect_timeout', 'client_encoding', 'application_name', 'server_side_binding', 'pool', 'service',
    'passfile', 'assume_role',
})  # fmt: skip
_PROCESS = uuid.uuid4().hex


def django_engine(alias: str) -> Engine:
    """The engine whose every connection is ``_Connection`` over Django's connection of ``alias`` in the calling
    thread: no pool (each ``connect`` asks Django again), and no reset on return, which would roll Django's transaction
    back."""
    url, options = _dialect(connections[alias])
    with _LOCK:
        held = _ENGINES.get(alias)
        if held is not None and held[0] == url:
            return held[1]

        def creator() -> _Connection:
            connections[alias].ensure_connection()
            return _Connection(alias)

        engine = create_engine(url, creator=creator, poolclass=NullPool, pool_reset_on_return=None, **options)
        _ENGINES[alias] = (url, engine)
        return engine


def _dialect(wrapper: BaseDatabaseWrapper) -> tuple[URL, dict[str, object]]:
    """The SQLAlchemy URL and engine options for Django's database. The URL names the dialect (``_VENDORS``) and, as
    its database, a digest of the alias and the settings that decide what the database holds (``_IDENTITY``), so an
    alias whose settings change gets a new engine (``django_engine``), and with it a new pool, of which the caches'
    keys are unless the app passes a ``cache_namespace``; the engine never connects by it.

    Raises:
        SchemaError: the database is not SQLite, PostgreSQL, MySQL or MariaDB.
    """
    settings_dict = cast('Mapping[str, object]', wrapper.settings_dict)
    # The alias too: two aliases of equal settings can be two databases (SQLite's `:memory:`, one per connection)
    identity = repr([wrapper.alias, _of_process(settings_dict), *(settings_dict.get(name) for name in _IDENTITY)])
    database = hashlib.sha256(identity.encode()).hexdigest()
    vendor = _VENDORS.get(wrapper.vendor)
    if vendor is None:
        raise SchemaError(
            f'DjangoTable answers from SQLite, PostgreSQL, MySQL and MariaDB; this database is {wrapper.vendor}. '
            'Answer it with SQLTable over SQLAlchemy (docs/django.md).'
        )
    driver, options = vendor(wrapper)
    return URL.create(driver, database=database), options


def _of_process(settings: Mapping[str, object]) -> str:
    plain = _PLAIN.issuperset(cast('Mapping[str, object]', settings.get('OPTIONS') or {}))
    return '' if plain and not re.search(':memory:|mode=memory', str(settings.get('NAME'))) else _PROCESS


def _sqlite(_: BaseDatabaseWrapper) -> tuple[str, dict[str, object]]:
    """SQLite writes ``%s`` binds, which Django's SQLite cursor turns into its own."""
    return 'sqlite+pysqlite', {'paramstyle': 'format'}


def _postgresql(wrapper: BaseDatabaseWrapper) -> tuple[str, dict[str, object]]:
    """PostgreSQL uses the driver Django uses, without hstore, which would register a type on Django's connection,
    through ``_DjangoPsycopg`` or ``_DjangoPsycopg2``."""
    driver = cast('_Backend', cast('object', wrapper)).Database.__name__  # psycopg or psycopg2
    return f'postgresql+{_PSYCOPG if driver == "psycopg" else _PSYCOPG2}', {'use_native_hstore': False}


def _mysql(wrapper: BaseDatabaseWrapper) -> tuple[str, dict[str, object]]:
    """MySQL and MariaDB, which Django's MySQL backend serves through mysqlclient alone, use ``_DjangoMySQLdb`` under
    the dialect of the server Django connected to."""
    return f'{"mariadb" if is_mariadb(wrapper.alias) else "mysql"}+{_MYSQLDB}', {}


#: What Django asks a server for before it writes some SQL (an aggregate's on MySQL), as answered by one that takes
#: everything, by vendor
_TAKES_ALL: dict[str, dict[str, object]] = {
    'mysql': {
        'mysql_server_data': {
            'version': '99.0.0-MariaDB',
            'sql_mode': '',
            'default_storage_engine': 'InnoDB',
            'sql_auto_is_null': False,
            'lower_case_table_names': False,
            'has_zoneinfo_database': True,
        }
    },
    'postgresql': {'pg_version': 990000},
}
_BUILDING: ContextVar[bool] = ContextVar('dtb_building', default=False)


@contextmanager
def without_a_server() -> Generator[None]:
    """While a table is built, its SQL is written only to be checked, and no server is asked for it: a view's module
    builds the table on import, which can be in an event loop, before a fork or while the database is down."""
    before = _BUILDING.set(True)
    try:
        yield
    finally:
        _BUILDING.reset(before)


def is_building() -> bool:
    return _BUILDING.get()


def writes_for(alias: str) -> BaseDatabaseWrapper:
    """The connection that Django writes SQL for: its own of ``alias``, or while a table is built another of the same
    settings, which is told the server's answers and never connects."""
    wrapper = connections[alias]
    told = _TAKES_ALL.get(wrapper.vendor)
    if told is None or not is_building():
        return wrapper
    apart = connections.create_connection(alias)
    vars(apart).update(told)
    return apart


def is_mariadb(alias: str) -> bool:
    """Whether Django's server is MariaDB; no while a table is built, as each request asks again."""
    wrapper = connections[alias]
    if wrapper.vendor != 'mysql' or is_building():
        return False
    wrapper.ensure_connection()  # `mysql_is_mariadb` reads the open connection, else opens one of its own
    return cast('_MySQLBackend', cast('object', wrapper)).mysql_is_mariadb


#: Each Django database vendor the table answers from, and how it names the SQLAlchemy driver and its engine options
_VENDORS: dict[str, Callable[[BaseDatabaseWrapper], tuple[str, dict[str, object]]]] = {
    'sqlite': _sqlite,
    'postgresql': _postgresql,
    'mysql': _mysql,
}


#: The name ``_DjangoPsycopg`` is registered under, as the driver of a ``postgresql+...`` URL
_PSYCOPG = 'dtb_django_psycopg'


class _DjangoPsycopgCompiler(PGCompiler_psycopg):
    """SQLAlchemy's psycopg 3 compiler, but with each value in parentheses before its cast. Unless its settings ask for
    ``server_side_binding``, Django's cursor writes the values into the SQL, and PostgreSQL reads
    ``-32768::SMALLINT`` as the negative of 32768, which no ``SMALLINT`` holds."""

    @override
    def render_bind_cast(self, type_: TypeEngine[object], dbapi_type: TypeEngine[object], sqltext: str) -> str:
        return super().render_bind_cast(type_, dbapi_type, f'({sqltext})')  # pyright: ignore[reportUnknownMemberType]


class _DjangoPsycopg(PGDialect_psycopg):
    """SQLAlchemy's psycopg 3 dialect with ``_DjangoPsycopgCompiler``."""

    statement_compiler: type[PGCompiler_psycopg] = _DjangoPsycopgCompiler
    supports_statement_cache: bool = True


registry.register(f'postgresql.{_PSYCOPG}', __name__, _DjangoPsycopg.__name__)

#: The name ``_DjangoPsycopg2`` is registered under, as the driver of a ``postgresql+...`` URL
_PSYCOPG2 = 'dtb_django_psycopg2'


class _DjangoPsycopg2Context(PGExecutionContext_psycopg2):
    """The psycopg2 dialect's execution context, but leaving the connection's notices to Django: its ``post_exec``
    would read and empty them through the cursor's ``connection``."""

    @override
    def post_exec(self) -> None:
        return None


class _DjangoPsycopg2(PGDialect_psycopg2):
    """SQLAlchemy's psycopg2 dialect, but for a connection Django set up: its ``on_connect`` would register UUIDs on
    the connection (``extras.register_uuid``, which psycopg2 refuses on ``_Connection``, and which Django's psycopg2
    backend does for the whole process itself), a client encoding and JSON loaders, none of which the table may
    change on Django's connection."""

    execution_ctx_cls: type[PGExecutionContext_psycopg2] = _DjangoPsycopg2Context
    supports_statement_cache: bool = True

    @override
    def on_connect(self) -> None:
        return None


registry.register(f'postgresql.{_PSYCOPG2}', __name__, _DjangoPsycopg2.__name__)

#: The name ``_DjangoMySQLdb`` is registered under, as the driver of a ``mysql+...`` or ``mariadb+...`` URL
_MYSQLDB = 'dtb_django_mysqldb'


class _DjangoMySQLdb(MySQLDialect_mysqldb):
    """SQLAlchemy's mysqlclient dialect, but for a connection Django set up: its ``on_connect`` would send ``SET NAMES``
    on Django's connection, and the character set is read by SQL instead of by mysqlclient's
    ``character_set_name()``, a call ``_Connection`` does not pass on (SQLAlchemy would warn and assume latin1)."""

    supports_statement_cache: bool = True

    @override
    def on_connect(self) -> Callable[[DBAPIConnection], None]:
        return _dropped

    @override
    def _detect_charset(self, connection: SAConnection) -> str:
        """The connection's character set, which ``character_set_name()`` reads from the same session variable."""
        return str(connection.exec_driver_sql('SELECT @@character_set_client').scalar())


class _DjangoMariaDBMySQLdb(MariaDBDialect, _DjangoMySQLdb):  # pyright: ignore[reportUnsafeMultipleInheritance]  # as SQLAlchemy's own mariadb.loader builds MariaDBDialect_mysqldb
    """``_DjangoMySQLdb`` as SQLAlchemy's ``mariadb`` dialect, as ``mariadb+mysqldb`` makes it."""

    supports_statement_cache: bool = True


registry.register(f'mysql.{_MYSQLDB}', __name__, _DjangoMySQLdb.__name__)
registry.register(f'mariadb.{_MYSQLDB}', __name__, _DjangoMariaDBMySQLdb.__name__)


class _Backend(Protocol):
    """A Django database backend's wrapper: ``Database`` is its driver module."""

    Database: ModuleType


class _MySQLBackend(Protocol):
    """Django's MySQL backend's wrapper, which serves MySQL and MariaDB alike and tells which it is connected to."""

    mysql_is_mariadb: bool


class _Connection:
    """What SQLAlchemy is given as its DBAPI connection: cursors are Django's own (``connections[alias].cursor()``), so
    Django's transaction, error wrapping and query log see every statement; a call that would end, close or change
    Django's connection is dropped (SQLAlchemy's rollback on first connect and on close, a SQLite ``create_function``,
    a psycopg notice handler), and any other call is refused by name, so a SQLAlchemy that starts calling something
    new fails loudly instead of reaching Django's connection."""

    _DROPPED: frozenset[str] = frozenset({'commit', 'rollback', 'close', 'create_function', 'add_notice_handler'})

    def __init__(self, alias: str) -> None:
        object.__setattr__(self, '_alias', alias)

    def cursor(self, *_args: object, **_kwargs: object) -> _Cursor:
        wrapper = connections[cast('str', object.__getattribute__(self, '_alias'))]
        return _Cursor(wrapper.cursor(), _AS_READ.get(wrapper.vendor))

    def __getattr__(self, name: str) -> object:
        if name in self._DROPPED:
            return _dropped
        wrapper = connections[cast('str', object.__getattribute__(self, '_alias'))]
        value = cast('object', getattr(cast('object', wrapper.connection), name))
        if callable(value):
            raise AttributeError(f"DjangoTable does not pass {name}() to Django's connection")
        return value

    @override
    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError(f"DjangoTable does not set {name} on Django's connection")


def _dropped(*_args: object, **_kwargs: object) -> None:
    """A call on Django's connection the table does not pass on."""


class _DjangoCursor(Protocol):
    description: object
    rowcount: int

    def execute(self, sql: str, params: object = ...) -> object: ...
    def fetchone(self) -> Sequence[object] | None: ...
    def fetchmany(self, size: int = ...) -> Sequence[Sequence[object]]: ...
    def fetchall(self) -> Sequence[Sequence[object]]: ...
    def close(self) -> None: ...


class _Cursor:
    """Django's cursor as SQLAlchemy reads it: each value as the driver alone would give it, by ``as_read``
    (``_AS_READ``), where Django's driver settings already turned it into a Python value."""

    def __init__(self, cursor: object, as_read: Callable[[object], object] | None) -> None:
        self._cursor: _DjangoCursor = cast('_DjangoCursor', cursor)
        self._as_read: Callable[[object], object] | None = as_read

    @property
    def description(self) -> object:
        return self._cursor.description

    @property
    def rowcount(self) -> int:
        return self._cursor.rowcount

    def execute(self, sql: str, params: object = None) -> object:
        return self._cursor.execute(sql) if params is None else self._cursor.execute(sql, params)

    def fetchone(self) -> Sequence[object] | None:
        row = self._cursor.fetchone()
        return None if row is None else self._row(row)

    def fetchmany(self, size: int | None = None) -> Sequence[Sequence[object]]:
        rows = self._cursor.fetchmany() if size is None else self._cursor.fetchmany(size)
        return [self._row(row) for row in rows]

    def fetchall(self) -> Sequence[Sequence[object]]:
        return [self._row(row) for row in self._cursor.fetchall()]

    def close(self) -> None:
        self._cursor.close()

    def _row(self, row: Sequence[object]) -> Sequence[object]:
        return row if self._as_read is None else tuple(map(self._as_read, row))


def _iso(value: object) -> object:
    match value:
        case datetime():
            return value.isoformat(' ')
        case date() | time():
            return value.isoformat()
        case _:
            return value


def _duration(value: object) -> object:
    if not isinstance(value, time):
        return value
    return timedelta(hours=value.hour, minutes=value.minute, seconds=value.second, microseconds=value.microsecond)


#: How a value Django's cursor gives becomes the one SQLAlchemy's types read, by Django's vendor. SQLite: a date or a
#: datetime, which Django reads itself (``detect_types``), as its ISO text. MySQL and MariaDB: a ``time``, which Django
#: has mysqlclient read, as the ``timedelta`` mysqlclient gives of itself
_AS_READ: dict[str, Callable[[object], object]] = {'sqlite': _iso, 'mysql': _duration}
