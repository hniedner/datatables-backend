"""How a statement runs and which database it reaches: the handles of the one flow, the library's cache of compiled
statements, and what a cache key reads of the connection (PRD-C15, PRD-C17, PRD-A14)."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable
from collections.abc import Iterator
from collections.abc import Mapping
from collections.abc import MutableMapping
from collections.abc import Sequence
from collections.abc import Sized
import logging
import threading
from typing import TYPE_CHECKING
from typing import cast
from typing import final
from typing import override
from weakref import WeakSet

from sqlalchemy import select
from sqlalchemy.engine import Connection
from sqlalchemy.engine import Dialect
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session
from sqlalchemy.types import TypeDecorator
from sqlalchemy.types import TypeEngine

from .._backends import supported
from ..cache import AsyncWaits
from ..cache import SyncWaits
from ..cache import cache_identity
from ..cache import cache_key
from ..cache import exact_json
from .limits import name_of
from .session import asks_the_session
from .stored import defines
from .stored import types_within

if TYPE_CHECKING:
    from sqlalchemy import BindParameter
    from sqlalchemy.engine import Compiled
    from sqlalchemy.engine import Result
    from sqlalchemy.ext.asyncio import AsyncConnection
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.sql import ClauseElement
    from sqlalchemy.sql import FromClause
    from sqlalchemy.sql import Select
    from sqlalchemy.sql.cache_key import CacheKey
    from sqlalchemy.sql.selectable import TypedReturnsRows

    from .stored import Expr

log = logging.getLogger('datatables_backend')

#: The handles ``fetch`` and ``fetch_sync`` take: ``sqlalchemy.AsyncSource`` and ``sqlalchemy.SyncSource``, written
#: again here, as a private module never imports its public one
type AsyncSource = AsyncSession | AsyncConnection
type SyncSource = Session | Connection

#: The untested dialects and drivers this process has logged (PRD-A14)
_untested_logged: set[tuple[str, str]] = set()


#: The most weight the library's cache of compiled statements holds: 81 to 114 bytes a unit, at most about 23 MB (a
#: select of 300 to 1,000 columns ordered by one, the worst shape measured)
_COMPILED_TEXT = 200_000
#: The weight of a bound parameter in characters of SQL: a compiled statement holds about 81 bytes per character of its
#: SQL and about 690 per bound parameter (MEASURED on SQLite, SQLAlchemy 2.1.10: 150 columns ordered by every one, and
#: lists of 200 to 250 numbers on two of 12 columns)
_BIND_WEIGHT = 9


@final
class _CompiledStatements(MutableMapping[object, 'Compiled']):
    """The library's own cache of compiled statements, which every table's statements run with (PRD-C17). A request
    decides its statements' shape (its columns, order and conditions), and the engine's cache, which keeps 500 to 750
    shapes for the life of the process, held about half a megabyte for each shape of a wide table. This one is bounded
    by the SQL and the bound parameters it holds, ``_COMPILED_TEXT``, and drops the statement used longest ago first.
    It is one for the process: a table's wide statements may drop another table's."""

    def __init__(self, limit: int) -> None:
        self._limit = limit
        self._entries: OrderedDict[object, tuple[Compiled, int]] = OrderedDict()
        self._size = 0
        self._lock = threading.Lock()

    @override
    def __getitem__(self, key: object) -> Compiled:
        with self._lock:
            compiled, _ = self._entries[key]
            self._entries.move_to_end(key)
            return compiled

    @override
    def __setitem__(self, key: object, compiled: Compiled) -> None:
        weight = len(compiled.string) + _BIND_WEIGHT * len(cast('Sized', getattr(compiled, 'binds', ())))
        with self._lock:
            self._drop(key)
            if weight > self._limit:
                return
            self._entries[key] = compiled, weight
            self._size += weight
            while self._size > self._limit:
                self._drop(next(iter(self._entries)))

    @override
    def __delitem__(self, key: object) -> None:
        with self._lock:
            self._drop(key)

    def _drop(self, key: object) -> None:
        entry = self._entries.pop(key, None)
        if entry is not None:
            self._size -= entry[1]

    @override
    def __iter__(self) -> Iterator[object]:
        return iter(list(self._entries))

    @override
    def __len__(self) -> int:
        return len(self._entries)


#: The library's cache of compiled statements (``_CompiledStatements``): the statements it runs, and those its cache
#: keys write (``_key_text``)
_COMPILED = _CompiledStatements(_COMPILED_TEXT)
#: How every statement of the library runs: with its own cache of compiled statements, which an execution's options
#: may name without changing the caller's connection
_OWN_CACHE: Mapping[str, object] = {'compiled_cache': _COMPILED}
#: The same without a cache, for a request whose limits ask a function for a value (``asks_when_sent``)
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
        #: How its statements run (``asks_when_sent``)
        self.options: Mapping[str, object] = _OWN_CACHE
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
        if beside and callable(getattr(self.source, 'get_bind', None)):
            session = cast('Session', self.source)
            return session.execute(
                statement, _own(values), execution_options=self.options, bind_arguments=_beside(self.table)
            )
        return self.source.execute(statement, _own(values), execution_options=self.options)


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
        #: As ``SyncSQL.options``
        self.options: Mapping[str, object] = _OWN_CACHE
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
        if beside and callable(getattr(self.source, 'get_bind', None)):
            session = cast('AsyncSession', self.source)
            return await session.execute(
                statement, _own(values), execution_options=self.options, bind_arguments=_beside(self.table)
            )
        return await self.source.execute(statement, _own(values), execution_options=self.options)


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


def schema_map(bind: Engine | Connection | AsyncConnection) -> str:
    """The ``schema_translate_map`` the statements run under, which SQLAlchemy applies when a statement runs, not when
    it is compiled, so the key holds it (PRD-C15)."""
    synced = synced_bind(bind)
    translated = cast('Mapping[object, object]', synced.get_execution_options().get('schema_translate_map') or {})
    written = dict(translated)
    if None in written:  # SQLAlchemy adds '_none' beside None when it first runs under the map: the map as written
        _ = written.pop('_none', None)
    return repr(sorted(map(repr, written.items()))) if written else ''


def pool_of(bind: Engine | Connection | AsyncConnection) -> object:
    """The pool behind ``bind``, which an engine's copies made by ``execution_options()`` share: whose data a key is
    of when the app names no namespace (``cache_identity``)."""
    return synced_bind(bind).engine.pool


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


async def statements_key(waits: Waits, statement: _Counted, *others: _Counted, facts: str = '') -> str | None:
    """Whose data (the app's ``cache_namespace``, else the engine's pool) and the statements as this database runs
    them, under the schema map they run under, with every bound value of the table's source, the base filter and the
    request's scope written exactly, and ``facts`` that shape the answer: two scopes that differ only in a value never
    share a total, nor a list (PRD-C15, PRD-C19). None for a source whose connection the table does not recognise or a
    bound value that has no exact text, and for a statement that may read the session's state (``asks_the_session``),
    whatever the ``cache_namespace``, which says whose data it is: the request reads and keeps nothing in a cache."""
    if waits.unknown is not None:  # what a limit holds may ask who the user is (``unknown_part``)
        note_uncached(name_of(waits.table), waits.unknown)
        return None
    running = await waits.running(statement)
    if running is None:
        return None
    return _statements_key(waits, running, (statement, *others), facts)


def _statements_key(
    waits: Waits, running: Engine | Connection | AsyncConnection, statements: tuple[_Counted, ...], facts: str
) -> str | None:
    dialect = synced_bind(running).dialect
    written = [_key_text(each, dialect, name_of(waits.table)) for each in statements]
    identity = cache_identity(waits.namespace, pool_of(running))
    if identity is None or None in written:
        return None
    return cache_key('sql', identity, dialect.name, schema_map(running), facts, *filter(None, written))


def bound_by(statement: ClauseElement) -> dict[str, object]:
    """The bind arguments by which a session finds the engine ``statement`` runs on, as ``Session.execute`` gives them
    to ``get_bind``: the statement itself, and the mapper it was written with."""
    subject: object = getattr(statement, '_propagate_attrs', {}).get('plugin_subject')
    mapper: object = getattr(subject, 'mapper', None)
    return {'clause': statement} | ({} if mapper is None else {'mapper': mapper})


def _key_text(statement: _Counted, dialect: Dialect, table: str) -> str | None:
    """A statement as a cache key writes it: its SQL as ``dialect`` compiles it, then every bound value exact, read
    from this request's statement (an app may change a bound value between requests, in place or by ``callable_``, and
    SQLAlchemy 2.1 keeps one ``.params()`` gives on the statement, handed over with its cache key);
    None for a value with no exact text and for SQL that may ask the session."""
    compiled, key = compiled_once(statement, dialect)
    if key is None:
        return _written(compiled, cast('Mapping[str, object]', compiled.params), table)
    # SQLAlchemy 2.1 keeps a value `.params()` gives on the statement and hands it over with the key; 2.0's key has none
    given = cast('Mapping[str, object] | None', getattr(key, 'params', None))
    values = compiled.construct_params(given, extracted_parameters=key.bindparams)
    # typed optional, it always returns a dict
    return _written(compiled, cast('Mapping[str, object]', values), table)


def compiled_once(statement: ClauseElement, dialect: Dialect) -> tuple[Compiled, CacheKey | None]:
    """``statement`` compiled once per shape (SQLAlchemy's cache key, which leaves the values out), kept in
    ``_COMPILED``, and its key; a statement without such a key, one of an element that declares none, is compiled each
    time. MEASURED (#666): a total's statement of three conditions on SQLite, 64 us to compile against 11 us to read
    from the cache."""
    key = statement._generate_cache_key()  # pyright: ignore[reportPrivateUsage]  # the key SQLAlchemy's own cache uses
    if key is None:
        return statement.compile(dialect=dialect), None
    kept = ('cache key', dialect, key.key)
    compiled = _COMPILED.get(kept)
    if compiled is None:
        compiled = _COMPILED[kept] = statement.compile(dialect=dialect, cache_key=key)
    return compiled, key


def _written(compiled: Compiled, values: Mapping[str, object], table: str) -> str | None:
    """The SQL of a key's statement and the values the database is sent for it, exact; None for one without. Where the
    SQL marks a value by its place alone (``?``), the names in the order of their places say which goes where."""
    sql = str(compiled)
    if (asked := asks_the_session(sql, compiled.dialect.name)) is not None:
        note_uncached(table, asked)
        return None
    places = cast('Sequence[str] | None', getattr(compiled, 'positiontup', None))
    exact = exact_json([places and list(places), sorted(_sent(compiled, values).items())])
    return None if exact is None else f'{sql} {exact}'


def _sent(compiled: Compiled, values: Mapping[str, object]) -> dict[str, object]:
    """What the database is sent for each value, by its name: what its type makes of it now, as the Python of a type of
    the app's may read who asks."""
    binds = cast('Mapping[BindParameter[object], str]', getattr(compiled, 'bind_names', {}))
    return {
        # the bind itself has no exact text, so nothing is kept
        name: bind if _is_written_by_the_app(bind) else _bound(bind, values[name], compiled.dialect)
        for bind, name in binds.items()
        if name in values
    }


def _bound(bind: BindParameter[object], value: object, dialect: Dialect) -> object:
    if not bind.expanding:
        return _processed(bind.type, value, dialect)
    listed = cast('Sequence[Sequence[object]]', value or ())
    kinds = cast('Sequence[TypeEngine[object]] | None', getattr(bind.type, 'types', None))
    return [_row(kinds, each, dialect) if kinds else _processed(bind.type, each, dialect) for each in listed]


def _is_written_by_the_app(bind: BindParameter[object]) -> bool:
    """Whether a type of the app's writes the value into the SQL itself, as its Python likes (``literal_execute``)."""
    return bind.literal_execute and any(map(is_of_the_app, types_within(bind.type)))


def _row(kinds: Sequence[TypeEngine[object]], row: Sequence[object], dialect: Dialect) -> list[object]:
    return [_processed(kind, part, dialect) for kind, part in zip(kinds, row, strict=False)]


def _processed(kind: TypeEngine[object], value: object, dialect: Dialect) -> object:
    """``value`` as ``kind`` sends it. What SQLAlchemy's or a driver's own type makes of one is the same for everybody
    and may have no exact text (psycopg's ``Jsonb``): the value itself then stands for it, beside the type's name."""
    here = kind.dialect_impl(dialect)
    if isinstance(here, TypeDecorator) and type(here).bind_processor is TypeDecorator.bind_processor:  # pyright: ignore[reportUnknownMemberType]
        return _decorated(here, value, dialect)
    process = cast('Callable[[object], object] | None', here.bind_processor(dialect))
    sent = value if process is None else process(value)
    return sent if _is_told_by(sent, here) else [type(here).__name__, value]


def _is_told_by(sent: object, kind: TypeEngine[object]) -> bool:
    return exact_json([sent]) is not None or any(map(is_of_the_app, types_within(kind)))


def _decorated(kind: TypeDecorator[object], value: object, dialect: Dialect) -> object:
    own = type(kind).process_bind_param is not TypeDecorator.process_bind_param  # pyright: ignore[reportUnknownMemberType]
    held = cast('object', kind.process_bind_param(value, dialect)) if own else value
    return _processed(kind.load_dialect_impl(dialect), held, dialect)


#: The methods by which a type changes a value it reads, or stands for another that may
_READERS = frozenset(('process_result_value', 'result_processor', 'load_dialect_impl'))


def is_shown_alike(column: Expr) -> bool:
    """Whether every user reads the same from ``column``'s values, so that a cache may keep its option list: not where a
    type of the app's, at any depth, changes them in Python, which may read who asks (a mask)."""
    return not defines(column.type, _READERS)


def is_of_the_app(kind: TypeEngine[object]) -> bool:
    """Whether a type is a class of the app's, whose Python changes a value on its way."""
    return not type(kind).__module__.startswith('sqlalchemy.')


#: What was told of which table, and how much at most: an app that writes a new text each time is told no more
_uncached_logged: set[tuple[str, str]] = set()
_MOST_TOLD = 100


def note_uncached(table: str, asked: str) -> None:
    """Log ``datatables_cache_unused`` the first time this process keeps nothing of ``table`` in a cache for what its
    SQL may ask (PRD-C15), and which word of it ``asked``: the answers stay right, and only their number of statements
    shows it. The SQL is not told, as a text of the app's may hold a value."""
    if (key := (table, asked)) in _uncached_logged or len(_uncached_logged) >= _MOST_TOLD:
        return
    _uncached_logged.add(key)
    log.warning(
        'datatables_cache_unused: a total or an option list of %s is read on every request and kept in no cache, since '
        'its SQL may ask the database who the user is, by %s',
        table,
        asked,
        extra={'table': table, 'asked': asked},
    )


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
