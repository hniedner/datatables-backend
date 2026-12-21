"""How a statement runs and which database it reaches: the handles of the one flow, the library's cache of compiled
statements, and what a cache key reads of the connection (PRD-C15, PRD-C17, PRD-A14)."""

from __future__ import annotations

from collections import OrderedDict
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
from weakref import WeakKeyDictionary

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
from ..cache import exact_json

if TYPE_CHECKING:
    from sqlalchemy.engine import Compiled
    from sqlalchemy.engine import Result
    from sqlalchemy.ext.asyncio import AsyncConnection
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.sql import FromClause
    from sqlalchemy.sql import Select
    from sqlalchemy.sql.compiler import SQLCompiler
    from sqlalchemy.sql.selectable import TypedReturnsRows

log = logging.getLogger('datatables_backend')

#: The handles ``fetch`` and ``fetch_sync`` take: ``sqlalchemy.AsyncSource`` and ``sqlalchemy.SyncSource``, written
#: again here, as a private module never imports its public one
type AsyncSource = AsyncSession | AsyncConnection
type SyncSource = Session | Connection
#: A table's statements as its cache keys write them (``statements_key``), by the dialect that compiled them, then by
#: the statements' name: ``''`` the total's, a column's name its list's. A table keeps them for its requests without a
#: scope, whose statements are the same on every request; an entry goes with its dialect
type Texts = WeakKeyDictionary[Dialect, dict[str, tuple[str, ...] | None]]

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


#: How every statement of the library runs: with its own cache of compiled statements (``_CompiledStatements``), which
#: an execution's options may name without changing the caller's connection
_OWN_CACHE: Mapping[str, object] = {'compiled_cache': _CompiledStatements(_COMPILED_TEXT)}


class SyncSQL(SyncWaits):
    """``fetch_sync``'s handle in the one flow: each statement runs at once. On a session, a statement that names no
    table of the app's (the catalogue, the settings: ``beside``) runs with a select of ``table``, the table's source,
    as its bind clause, so that the session's ``get_bind`` routes it as the table's own selects, where the table's
    rows are (a session may bind each table to its own engine, or route by the kind of statement); every other
    statement reaches ``get_bind`` as itself."""

    def __init__(
        self, source: SyncSource, table: FromClause, namespace: str | None = None, texts: Texts | None = None
    ) -> None:
        self.source: SyncSource = source
        self.table: FromClause = table
        #: The app's name for the data source, which a cache key holds in place of the engine's pool (PRD-C15)
        self.namespace: str | None = namespace
        #: The table's ``Texts``, which the cache keys read and fill; None for a request with a scope
        self.texts: Texts | None = texts

    async def running(self, table: FromClause) -> Engine | Connection | AsyncConnection | None:
        """What the statements run on, whose options the cache key reads, asked for only when a cache is read: a
        session's own connection (any object with ``get_bind``, scoped sessions included), else the connection
        itself; None for a source of another kind, which then reads no cache (``_running``)."""
        if callable(getattr(self.source, 'get_bind', None)):
            return cast('Session', self.source).connection(bind_arguments={'clause': table})
        return _running(self.source)

    async def execute[*Ts](self, statement: TypedReturnsRows[*Ts], *, beside: bool = False) -> Result[*Ts]:
        if beside and callable(getattr(self.source, 'get_bind', None)):
            session = cast('Session', self.source)
            return session.execute(statement, execution_options=_OWN_CACHE, bind_arguments=_beside(self.table))
        return self.source.execute(statement, execution_options=_OWN_CACHE)


class AsyncSQL(AsyncWaits):
    """``fetch``'s handle in the one flow: each statement is awaited."""

    def __init__(
        self, source: AsyncSource, table: FromClause, namespace: str | None = None, texts: Texts | None = None
    ) -> None:
        self.source: AsyncSource = source
        #: As ``SyncSQL.table``
        self.table: FromClause = table
        #: As ``SyncSQL.namespace``
        self.namespace: str | None = namespace
        #: As ``SyncSQL.texts``
        self.texts: Texts | None = texts

    async def running(self, table: FromClause) -> Engine | Connection | AsyncConnection | None:
        """As ``SyncSQL.running``, the session's connection awaited."""
        if callable(getattr(self.source, 'get_bind', None)):
            return await cast('AsyncSession', self.source).connection(bind_arguments={'clause': table})
        return _running(self.source)

    async def execute[*Ts](self, statement: TypedReturnsRows[*Ts], *, beside: bool = False) -> Result[*Ts]:
        if beside and callable(getattr(self.source, 'get_bind', None)):
            session = cast('AsyncSession', self.source)
            return await session.execute(statement, execution_options=_OWN_CACHE, bind_arguments=_beside(self.table))
        return await self.source.execute(statement, execution_options=_OWN_CACHE)


def _beside(table: FromClause) -> dict[str, object]:
    """The bind arguments of a statement that names no table of the app's: a select of ``table`` as the clause, which
    a session's ``get_bind`` routes as the table's own selects."""
    return {'clause': select(table)}


#: The handle a flow runs its statements and reads its stores through; ``source`` is the caller's own, which the
#: cache keys and the dialect are read from
type Waits = SyncSQL | AsyncSQL


def schema_map(bind: Engine | Connection | AsyncConnection) -> str:
    """The ``schema_translate_map`` the statements run under, which SQLAlchemy applies when a statement runs, not when
    it is compiled, so the key holds it (PRD-C15)."""
    synced = synced_bind(bind)
    translated = cast('Mapping[object, object]', synced.get_execution_options().get('schema_translate_map') or {})
    # SQLAlchemy adds '_none' beside None to the map when it first runs under it: the map as the app wrote it
    written = {key: value for key, value in translated.items() if key != '_none' or None not in translated}
    return repr(sorted(map(repr, written.items()))) if written else ''


def pool_of(bind: Engine | Connection | AsyncConnection) -> object:
    """The pool behind ``bind``, which an engine's copies made by ``execution_options()`` share: whose data a key is
    of when the app names no namespace (``cache_identity``)."""
    return synced_bind(bind).engine.pool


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
    return get_bind(clause=table) if get_bind else cast('Connection | AsyncConnection', source)


def dialect_of(source: AsyncSource | SyncSource, table: FromClause) -> Dialect:
    return bind_of(source, table).dialect


async def statements_key(
    waits: Waits, table: FromClause, *statements: Select[int] | Select[object, int], facts: str = '', of: str = ''
) -> str | None:
    """Whose data (the app's ``cache_namespace``, else the engine's pool) and the statements as this database runs
    them, under the schema map they run under, with every bound value of ``table`` (the table's source), the base
    filter and the request's scope written exactly, and ``facts`` that shape the answer: two scopes that differ only in
    a value never share a total, nor a list (PRD-C15, PRD-C19). None for a source whose connection the table does not
    recognise or a bound value that has no exact text: the request reads and keeps nothing in a cache. ``of`` names
    the statements in the table's ``Texts`` (``waits.texts``), which spare a request without a scope their compiling."""
    running = await waits.running(table)
    if running is None:
        return None
    dialect = bind_of(waits.source, table).dialect
    kept = {} if waits.texts is None else waits.texts.setdefault(dialect, {})  # under a scope, for this request alone
    texts = _texts(statements, dialect, kept, of)
    if texts is None:
        return None
    identity = cache_identity(waits.namespace, pool_of(running))
    parts = (dialect.name, schema_map(running), facts, *texts)
    return None if identity is None else cache_key('sql', identity, *parts)


def _texts(
    statements: Sequence[Select[int] | Select[object, int]],
    dialect: Dialect,
    kept: dict[str, tuple[str, ...] | None],
    name: str,
) -> tuple[str, ...] | None:
    """The statements as ``dialect`` compiles them, each with its bound values written exactly, None where a value
    has no exact text: from ``kept`` under ``name``, else compiled and kept there, unless a bound value is computed each
    time a statement runs (``_computed``)."""
    if name not in kept:
        compiled = [statement.compile(dialect=dialect) for statement in statements]
        texts = _written(compiled)
        if _computed(compiled):
            return texts
        kept[name] = texts
    return kept[name]


def _written(compiled: Sequence[SQLCompiler]) -> tuple[str, ...] | None:
    """Each compiled statement with its bound values written exactly; None where a value has no exact text."""
    texts: list[str] = []
    for each in compiled:
        values = exact_json(sorted(each.params.items(), key=lambda item: item[0]))
        if values is None:
            return None
        texts.append(f'{each} {values}')
    return tuple(texts)


def _computed(compiled: Sequence[SQLCompiler]) -> bool:
    """Whether a bound value of the statements is computed each time one runs (a ``callable_``, such as a moment ago),
    which a request may change: their text is then not kept."""
    return any(bind.callable is not None for each in compiled for bind in each.binds.values())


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
