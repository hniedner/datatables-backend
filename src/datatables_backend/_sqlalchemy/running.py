"""How a statement runs and which database it reaches: the handles of the one flow, the library's cache of compiled
statements, and what a cache key reads of the connection (PRD-C15, PRD-C17, PRD-A14)."""

from __future__ import annotations

from collections.abc import Iterator
from collections.abc import Mapping
import logging
import re
from typing import TYPE_CHECKING
from typing import cast
from weakref import WeakSet

from sqlalchemy import select
from sqlalchemy.engine import Connection
from sqlalchemy.engine import Dialect
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from .._backends import supported
from ..cache import AsyncWaits
from ..cache import SyncWaits
from ..cache import cache_identity
from ..cache import cache_key
from ..cache import note_uncached
from ..cache import sends_as_written
from .catalogue import asks_behind
from .compiled import COMPILED
from .compiled import asks_a_function
from .inside import called
from .sent import written_out
from .session import asks_the_session
from .shared_names import LIBRARY_NAMES
from .shared_names import refuse_shared_names
from .stored import defines

if TYPE_CHECKING:
    from sqlalchemy.engine import URL
    from sqlalchemy.engine import Result
    from sqlalchemy.ext.asyncio import AsyncConnection
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.sql import ClauseElement
    from sqlalchemy.sql import FromClause
    from sqlalchemy.sql import Select
    from sqlalchemy.sql.selectable import TypedReturnsRows

    from .stored import Expr

log = logging.getLogger('datatables_backend')

#: The handles ``fetch`` and ``fetch_sync`` take: ``sqlalchemy.AsyncSource`` and ``sqlalchemy.SyncSource``, written
#: again here, as a private module never imports its public one
type AsyncSource = AsyncSession | AsyncConnection
type SyncSource = Session | Connection

#: The untested dialects and drivers this process has logged (PRD-A14)
_untested_logged: set[tuple[str, str]] = set()


#: How every statement of the library runs: with its own cache of compiled statements, which an execution's options
#: may name without changing the caller's connection
_OWN_CACHE: Mapping[str, object] = {'compiled_cache': COMPILED}
#: The same without a cache, for a statement that asks a function for a value (``asks_a_function``)
ANEW: Mapping[str, object] = {'compiled_cache': None}


class SyncSQL(SyncWaits):
    """``fetch_sync``'s handle in the one flow: each statement runs at once. On a session, a statement that names no
    table of the app's (the catalogue, the settings: ``beside``) runs with a select of ``table``, the table's source,
    as its bind clause, so that the session's ``get_bind`` routes it as the table's own selects, where the table's
    rows are (a session may bind each table to its own engine, or route by the kind of statement); every other
    statement reaches ``get_bind`` as itself."""

    def __init__(self, source: SyncSource, table: FromClause, namespace: str | None = None) -> None:
        self.source: SyncSource = source
        self.table: FromClause = table
        #: The app's name for the data source, which a cache key holds in place of the engine's pool (PRD-C15)
        self.namespace: str | None = namespace
        #: What of the request's limits may ask who the user is (``unknown_part``), so that nothing is kept
        self.unknown: str | None = None
        #: Its database's (``connected``)
        self.dialect: Dialect

    async def running(self, statement: ClauseElement) -> Engine | Connection | AsyncConnection | None:
        """What ``statement`` runs on, whose options the cache key reads, asked for only when a cache is read: a
        session's own connection (any object with ``get_bind``, scoped sessions included), else the connection
        itself; None for a source of another kind, which then reads no cache (``_running``)."""
        if callable(getattr(self.source, 'get_bind', None)):
            return cast('Session', self.source).connection(bind_arguments=bound_by(statement))
        return _running(self.source)

    async def execute[*Ts](
        self, statement: TypedReturnsRows[*Ts], values: Mapping[str, object] | None = None, *, beside: bool = False
    ) -> Result[*Ts]:
        options = _OWN_CACHE if beside else await _checked(self, statement)
        if beside and callable(getattr(self.source, 'get_bind', None)):
            session = cast('Session', self.source)
            return session.execute(
                statement, _own(values), execution_options=options, bind_arguments=_beside(self.table)
            )
        return self.source.execute(statement, _own(values), execution_options=options)


class AsyncSQL(AsyncWaits):
    """``fetch``'s handle in the one flow: each statement is awaited."""

    def __init__(self, source: AsyncSource, table: FromClause, namespace: str | None = None) -> None:
        self.source: AsyncSource = source
        #: As ``SyncSQL.table``
        self.table: FromClause = table
        #: As ``SyncSQL.namespace``
        self.namespace: str | None = namespace
        #: As ``SyncSQL.unknown``
        self.unknown: str | None = None
        #: As ``SyncSQL.dialect``
        self.dialect: Dialect

    async def running(self, statement: ClauseElement) -> Engine | Connection | AsyncConnection | None:
        """As ``SyncSQL.running``, the session's connection awaited."""
        if callable(getattr(self.source, 'get_bind', None)):
            return await cast('AsyncSession', self.source).connection(bind_arguments=bound_by(statement))
        return _running(self.source)

    async def execute[*Ts](
        self, statement: TypedReturnsRows[*Ts], values: Mapping[str, object] | None = None, *, beside: bool = False
    ) -> Result[*Ts]:
        options = _OWN_CACHE if beside else await _checked(self, statement)
        if beside and callable(getattr(self.source, 'get_bind', None)):
            session = cast('AsyncSession', self.source)
            return await session.execute(
                statement, _own(values), execution_options=options, bind_arguments=_beside(self.table)
            )
        return await self.source.execute(statement, _own(values), execution_options=options)


async def _checked(waits: Waits, statement: ClauseElement) -> Mapping[str, object]:
    """How ``statement`` runs: ``ANEW`` if it asks a function for a value. Refused where one name has two values
    (``refuse_shared_names``). Each statement that holds anything of the app's is asked as it is sent, so that no place
    in which an app writes SQL is left out."""
    dialect = waits.dialect if waits.dialect in _CONNECTED else await connected(waits)
    return ANEW if asks_a_function(*refuse_shared_names(statement, dialect, LIBRARY_NAMES)) else _OWN_CACHE


def _own(values: Mapping[str, object] | None) -> dict[str, object] | None:
    """The library's own ``values`` by name, given as the statement runs: ``.params()`` of SQLAlchemy 2.0 would copy the
    app's limits, and a copy of some means something else (``joined_limits``)."""
    return None if values is None else dict(values)


def _beside(table: FromClause) -> dict[str, object]:
    """The bind arguments of a statement that names no table of the app's: a select of ``table`` as the clause, which
    a session's ``get_bind`` routes as the table's own selects."""
    return {'clause': select(table)}


#: The handle a flow runs its statements and reads its stores through; ``source`` is the caller's own, which the
#: cache keys and the dialect are read from
type Waits = SyncSQL | AsyncSQL
#: A statement of a total or of a list with its counts
type _Counted = Select[int] | Select[object, int]


def schema_map(bind: Engine | Connection | AsyncConnection, source: AsyncSource | SyncSource) -> str:
    """The ``schema_translate_map`` the statements run under, which SQLAlchemy applies when a statement runs, not when
    it is compiled, so the key holds it (PRD-C15): the connection's, and that of the session ``source`` itself, which an
    app may change after the session took its connection."""
    of_connection, of_session = _maps(bind, source)
    return repr([_map_text(of_connection), _map_text(of_session)]) if of_connection or of_session else ''


def _maps(
    bind: Engine | Connection | AsyncConnection, source: AsyncSource | SyncSource
) -> tuple[Mapping[object, object], Mapping[object, object]]:
    of_session = getattr(getattr(source, 'sync_session', source), 'execution_options', None)
    return _map_of(synced_bind(bind).get_execution_options()), _map_of(of_session)


def _map_of(options: object) -> Mapping[object, object]:
    """The map in ``options``, none for a source that has no options (a connection's are a method)."""
    given = cast('Mapping[str, object]', options).get('schema_translate_map') if isinstance(options, Mapping) else None
    return cast('Mapping[object, object]', given or {})


def _map_text(translated: Mapping[object, object]) -> list[str]:
    written = dict(translated)
    if None in written:  # SQLAlchemy adds '_none' beside None when it first runs under the map: the map as written
        _ = written.pop('_none', None)
    return sorted(map(repr, written.items()))


def pool_of(bind: Engine | Connection | AsyncConnection) -> object:
    """The pool behind ``bind``, which an engine's copies made by ``execution_options()`` share: whose data a key is
    of when the app names no namespace (``cache_identity``)."""
    return synced_bind(bind).engine.pool


#: What a URL may add behind its ``?`` that is neither a secret nor a text of several settings, in which one may stand
_PLAIN = frozenset({
    'host', 'hostaddr', 'port', 'user', 'dbname', 'service_name', 'sid', 'schema', 'role', 'warehouse', 'unix_socket',
    'driver', 'sslmode', 'ssl_mode', 'encrypt', 'trustservercertificate', 'trusted_connection', 'charset', 'collation',
    'client_encoding', 'use_unicode', 'application_name', 'connect_timeout', 'timeout', 'target_session_attrs', 'uri',
    'mode', 'cache', 'check_same_thread',
})  # fmt: skip
#: Under which a URL may name its database behind the ``?``
_DATABASES = ('dbname', 'service_name', 'sid')


def _address(bind: Engine | Connection | AsyncConnection) -> str | None:
    """Which database ``bind`` reaches and as whom, as its URL names them: two binds of one session are two databases
    also under one ``cache_namespace``, which stands for the same database in several processes. Where the URL names
    none (a ``creator``), or holds what may be a secret or tell two databases apart (``options``, ``odbc_connect``, a
    token), the engine's pool stands for it, which no other process shares: no part of a URL is taken out of a key."""
    engine = synced_bind(bind).engine
    url = engine.url
    if not _names_a_database(url) or {name.lower() for name in url.query} - _PLAIN:
        return cache_identity(None, engine.pool)
    return repr((url.username, url.host, url.port, url.database, sorted(url.query.items())))


def _names_a_database(url: URL) -> bool:
    """Whether ``url`` names one that another engine of it reaches too, and nothing beside it: each engine has a
    ``:memory:`` of its own, and DuckDB's may hold a token, ``md:db?motherduck_token=...``."""
    named = ' '.join(str(name) for name in (url.database, *map(url.query.get, _DATABASES)) if name)
    return bool(named) and not re.search('[?=;]|:memory:', named) and url.query.get('mode') != 'memory'


def translated_schema(schema: str | None, running: Engine | Connection | AsyncConnection | None) -> str | None:
    """A table's schema as the connection's ``schema_translate_map`` gives it, as the requests read it; as declared
    where ``running`` is None."""
    if running is None:
        return schema
    translate = synced_bind(running).get_execution_options().get('schema_translate_map')
    return cast('str | None', cast('Mapping[object, object]', translate or {}).get(schema, schema))


def synced_bind(bind: Engine | Connection | AsyncConnection) -> Engine | Connection:
    """The sync engine or connection of ``bind``; an async one wraps one."""
    return cast('Engine | Connection', getattr(bind, 'sync_connection', None) or getattr(bind, 'sync_engine', bind))


def _running(source: object) -> Engine | Connection | AsyncConnection | None:
    """A connection the caller passed, whose options the cache key reads: one with an ``engine`` and its execution
    options (``Connection``, or an ``AsyncConnection``, whose sync connection holds them); None for anything else,
    which then reads no cache."""
    synced = getattr(source, 'sync_connection', None) or source
    has_options = callable(getattr(synced, 'get_execution_options', None))
    return cast('Connection | AsyncConnection', source) if has_options and hasattr(source, 'engine') else None


def bind_of(source: AsyncSource | SyncSource, table: FromClause) -> Engine | Connection | AsyncConnection:
    """The engine or connection behind a session for ``table`` (a session may bind each table to its own engine), or
    the connection itself."""
    get_bind = getattr(source, 'get_bind', None)  # a Session or an AsyncSession
    # A source without `get_bind` is one of the two connections; AsyncConnection is imported for the checker only, so
    # no isinstance can tell it
    return get_bind(clause=select(table)) if get_bind else cast('Connection | AsyncConnection', source)


#: The dialects a connection was made with. SQLAlchemy learns the server's version by it, and keeps for good what a type
#: of the app's answers for a dialect, so one asked before (``load_dialect_impl``) would give the app's own statements
#: other SQL ever after
_CONNECTED: WeakSet[Dialect] = WeakSet()


def dialect_of(waits: Waits) -> Dialect:
    """The dialect of the database ``waits`` reads, connected or not: for its name alone (``connected``)."""
    return bind_of(waits.source, waits.table).dialect


async def connected(waits: Waits) -> Dialect:
    """The dialect of the database ``waits`` reads, once it is connected, which ``waits`` holds from then on: nothing of
    the app's is compiled, and no type of its asked, for another or before."""
    dialect = dialect_of(waits)
    if dialect not in _CONNECTED and (running := await waits.running(select(waits.table))) is not None:
        dialect = synced_bind(running).dialect
        _CONNECTED.add(dialect)
    waits.dialect = dialect
    return dialect


#: SQLAlchemy's classes, and the sessions of SQLModel and Flask-SQLAlchemy, which send each statement as it is
_PACKAGES = frozenset(('sqlalchemy', 'sqlmodel', 'flask_sqlalchemy'))
#: The execution option by which a table over this one says why nothing may be kept (``DjangoTable``)
UNKEPT = 'datatables_unkept'


def _session_changes(source: object) -> str | None:
    """What of the app's may change a statement on its way through the session, as one that adds the user's tenant to
    each, in words for the log; None for nothing. Each object from ``source`` to the session it stands for is asked."""
    if not sends_as_written(source, _PACKAGES):
        return f'the class {type(source).__name__} of your own'
    scoped = getattr(source, 'registry', None)
    held = cast('object', scoped() if callable(scoped) else getattr(source, 'sync_session', source))
    if held is not source:
        return _session_changes(held)
    listens = getattr(getattr(source, 'dispatch', None), 'do_orm_execute', False)
    return 'a do_orm_execute listener of the session' if listens else None


def _engine_changes(running: Engine | Connection | AsyncConnection) -> str | None:
    """The same of the engine or the connection. A listener of ``before_cursor_execute``, by which every tool that
    traces statements works, is not asked for, nor what a dialect does."""
    synced = synced_bind(running)
    if getattr(synced.dispatch, 'before_execute', False):
        return 'a before_execute listener of the engine'
    # the engine and its pool too: either may pick the tenant's connection, which is SQLAlchemy's own
    asked = (running, synced, *_with_its_originals(synced.engine), synced.engine.pool)
    own = next((each for each in asked if not sends_as_written(each, _PACKAGES)), None)
    told = synced.get_execution_options().get(UNKEPT)
    return cast('str | None', told) if own is None else f'the class {type(own).__name__} of your own'


def _with_its_originals(engine: Engine) -> Iterator[Engine]:
    """``engine`` and the one it is a copy of with ``execution_options()``, whose pool the copy takes."""
    asked: Engine | None = engine
    while asked is not None:
        yield asked
        asked = getattr(asked, '_proxied', None)


async def statements_key(waits: Waits, statement: _Counted, *others: _Counted, facts: str = '') -> str | None:
    """Whose data (the app's ``cache_namespace``, else the engine's pool) and the statements as this database runs
    them, under the schema map they run under, with every bound value of the table's source, the base filter and the
    request's scope written exactly, and ``facts`` that shape the answer: two scopes that differ only in a value never
    share a total, nor a list (PRD-C15, PRD-C19). None for a source whose connection the table does not recognise or a
    bound value that has no exact text, and for a statement that may read the session's state (``asks_the_session``),
    whatever the ``cache_namespace``, which says whose data it is: the request reads and keeps nothing in a cache."""
    # what a limit holds may ask who the user is (``unknown_part``), and so may what is added after this key
    running = await waits.running(statement)
    if running is None or _changes(waits, running):
        return None
    written = _written(waits, running, (statement, *others))
    if written is None or await _asks_behind(waits, running, (statement, *others)):
        return None
    return _statements_key(waits, running, written, facts)


def _changes(waits: Waits, running: Engine | Connection | AsyncConnection) -> bool:
    """Whether what the statements go through, or a limit in them, may answer by who asks."""
    unknown = _session_changes(waits.source) or waits.unknown or _engine_changes(running)
    if unknown is not None:
        note_uncached(called(waits.table), unknown)
    return unknown is not None


def _written(
    waits: Waits, running: Engine | Connection | AsyncConnection, statements: tuple[_Counted, ...]
) -> list[tuple[str, str]] | None:
    """The SQL and the values of each statement (``_key_text``); None where one of them has none."""
    dialect = synced_bind(running).dialect
    written = [_key_text(each, dialect, called(waits.table)) for each in statements]
    return None if None in written else list(filter(None, written))


async def _asks_behind(
    waits: Waits, running: Engine | Connection | AsyncConnection, read: tuple[_Counted, ...]
) -> bool:
    """Whether what stands behind a name in the SQL of ``read`` may answer by who asks (``asks_behind``). Not asked
    under a ``cache_namespace``, by which the app says whose data it is."""
    if waits.namespace is not None:
        return False
    statements = [_as_sent(each, running, waits.source) for each in read]
    if isinstance(running, Connection):
        asked = asks_behind(running, statements)
    else:
        asked = await cast('AsyncConnection', running).run_sync(asks_behind, statements)
    if asked is not None:
        note_uncached(called(waits.table), asked)
    return asked is not None


def _as_sent(
    statement: _Counted, running: Engine | Connection | AsyncConnection, source: AsyncSource | SyncSource
) -> str:
    """The SQL of ``statement`` with the schemas in it that its ``schema_translate_map`` gives."""
    of_connection, of_session = _maps(running, source)
    schemas, dialect = {**of_connection, **of_session}, synced_bind(running).dialect
    return written_out(
        statement.compile(dialect=dialect, schema_translate_map=schemas, render_schema_translate=bool(schemas))
    )[0]


def _statements_key(
    waits: Waits, running: Engine | Connection | AsyncConnection, written: list[tuple[str, str]], facts: str
) -> str | None:
    identity = cache_identity(waits.namespace, pool_of(running))
    address = _address(running)
    if identity is None or address is None:
        return None
    return cache_key(
        'sql',
        identity,
        address,
        synced_bind(running).dialect.name,
        schema_map(running, waits.source),
        facts,
        *(f'{sql} {values}' for sql, values in written),
    )


def bound_by(statement: ClauseElement) -> dict[str, object]:
    """The bind arguments by which a session finds the engine ``statement`` runs on, as ``Session.execute`` gives them
    to ``get_bind``: the statement itself, and the mapper it was written with."""
    subject: object = getattr(statement, '_propagate_attrs', {}).get('plugin_subject')
    mapper: object = getattr(subject, 'mapper', None)
    return {'clause': statement} | ({} if mapper is None else {'mapper': mapper})


def _key_text(statement: _Counted, dialect: Dialect, table: str) -> tuple[str, str] | None:
    """A statement as a cache key writes it: the SQL, and all the values the database is sent for it, exact
    (``written_out``), of this request's statement, compiled anew; None where one has no exact text or is asked of a
    function when it is sent, and for SQL that may ask the session."""
    compiled = statement.compile(dialect=dialect)
    sql, values = written_out(compiled)
    asked = 'a bindparam() with callable_' if asks_a_function(compiled, None) else asks_the_session(sql, dialect.name)
    if asked is not None:
        note_uncached(table, asked)
        return None
    return None if values is None else (sql, values)


#: The methods by which a type changes a value it reads, or stands for another that may
_READERS = frozenset(('process_result_value', 'result_processor', 'load_dialect_impl'))


def is_shown_alike(column: Expr) -> bool:
    """Whether every user reads the same from ``column``'s values, so that a cache may keep its option list: not where a
    type of the app's, at any depth, changes them in Python, which may read who asks (a mask)."""
    return not defines(column.type, _READERS)


def note_untested(dialect: Dialect) -> None:
    """Log ``datatables_untested_backend`` the first time this process answers from a dialect and driver that is not
    a supported entry (PRD-A14). Two fetches that start together may both log it: no lock guards the set, as a repeated
    line costs less than a lock on every fetch."""
    key = (dialect.name, dialect.driver)
    if key in _untested_logged or supported('sqlalchemy', *key):
        return
    _untested_logged.add(key)
    log.warning(
        "datatables_untested_backend: the SQL dialect %r with the driver %r is not one the library's tests run. Where "
        'the library writes SQL for one engine, this one gets the generic form, which it may answer differently. The '
        'backends the library supports: https://github.com/hniedner/datatables-backend#backends',
        *key,
        extra={'dialect': dialect.name, 'driver': dialect.driver},
    )
