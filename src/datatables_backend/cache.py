"""A cache for ``recordsTotal`` and one for the option lists: each reads every row of a large table on every draw."""

from __future__ import annotations

from collections.abc import Awaitable
from collections.abc import Callable
from collections.abc import Collection
from collections.abc import Coroutine
from collections.abc import Iterable
from dataclasses import dataclass
import datetime
from decimal import Decimal
import enum
from functools import lru_cache
from functools import partial
import hashlib
import inspect
import json
import logging
import threading
import time
from types import CodeType
from typing import Protocol
from typing import TypeGuard
from typing import cast
import uuid
import weakref


def _live[T](entries: dict[str, tuple[T, float]], lock: threading.Lock, key: str, ttl: float) -> T | None:
    """What ``entries`` keeps under ``key``, or None if it keeps nothing there or kept it ``ttl`` seconds ago or
    more."""
    with lock:
        entry = entries.get(key)
    if entry is None or time.monotonic() - entry[1] >= ttl:
        return None
    return entry[0]


class TotalStore(Protocol):
    """Where a table keeps ``recordsTotal``: any object with these two methods. ``TotalCache`` is the in-process one.

    The key is an opaque string, the SHA-256 digest of what the table's total depends on, so a store never sees a bound
    value. It is the same in two processes under one ``cache_namespace`` of ``fetch`` and ``fetch_sync``, the app's name
    for whose data it is; without one the store is not asked at all. It may change between releases of this library,
    which gives a miss and never a wrong total. The store decides when a total ends; the library registers no hook that
    would tell it about a write, so an application that must show a write at once gives the table a store of its own and
    empties it after the write. A request that was counting at that moment still hands the store the older total, and
    nothing tells the store that it is old: let it ignore ``put`` for a moment after it was emptied, or use a
    ``TotalCache`` and its ``clear``, after which the library does not store such a total.

    An exception from ``get`` or ``put`` propagates and the request fails (a Redis that is down, say). A caller who
    prefers to count again catches it inside the store and returns None from ``get``. Under ``fetch`` a sync store runs
    inline and blocks the event loop on every draw: give ``fetch`` an ``AsyncTotalStore``.
    """

    def get(self, key: str, /) -> int | None:
        """The total kept under ``key``, or None if there is none (or it has ended). The library passes ``key`` by
        position, so a store names its parameters as it likes."""
        ...

    def put(self, key: str, total: int, /) -> None:
        """Keep ``total`` under ``key``."""
        ...


class AsyncTotalStore(Protocol):
    """``TotalStore`` with coroutine methods, for ``fetch``. ``fetch_sync`` refuses it with a ``TypeError``: before
    anything is queried when ``get`` or ``put`` is a coroutine function, at the first store call when a plain method
    returns an awaitable."""

    async def get(self, key: str, /) -> int | None:
        """The total kept under ``key``, or None if there is none (or it has ended)."""
        ...

    async def put(self, key: str, total: int, /) -> None:
        """Keep ``total`` under ``key``."""
        ...


class TotalCache:
    """The in-process ``TotalStore``: keeps each table's unfiltered total for ``ttl`` seconds. Share one instance
    between tables and requests.

    Nothing outside the process tells it about writes: a total can be up to ``ttl`` seconds old. Call ``clear`` after a
    write that must show at once.

    A total is kept only where ``fetch`` or ``fetch_sync`` is given a ``cache_namespace``, which says whose data it is:
    it holds all that decides what a user may see and does not stand in ``base_filter`` or ``scope``, as the tenant, the
    role or the ``search_path`` of the session, and which cluster it is, where the app has several. All who are given
    one name share a total. Without a name each request counts, and the WARNING ``datatables_cache_unused`` says so
    once.

    Beside the name the key holds what the table sends, exactly: on SQL the count with every bound value (the request's
    ``scope`` included), on OpenSearch the index's name and the query, on MongoDB the collection and the query.

    A request with a bound value that has no exact text (a set, a numpy array) reads and keeps nothing. It keeps a key
    as given: the backends hand it the key's digest, so
    no bound value is kept. A caller who uses it directly passes a key of their own choosing.

    It holds at most ``max_entries`` totals (10,000 by default, about 2.6 MB). When it is full, the total stored
    longest ago is dropped: with one ``ttl`` that is the one nearest its expiry, and a read changes nothing. A total
    counted again after it expired is the newest. With more distinct totals inside one ``ttl`` than ``max_entries``
    (one per user or tenant that has its own scope), most requests count again: set ``max_entries`` to at least that
    number.

    Args:
        ttl: Seconds a total is kept, above 0; ``math.inf`` keeps it until it is dropped for room or ``clear`` is
            called.
        max_entries: The most totals kept; at least 1.

    Raises:
        ValueError: ``max_entries`` is below 1, which would cache nothing, or ``ttl`` is not above 0.
        TypeError: ``max_entries`` is not an ``int``, or ``ttl`` not an ``int`` or a ``float`` (``True`` for either).
    """

    #: How often ``clear`` was called. Of the class, for a subclass that keeps its totals elsewhere
    _cleared: int = 0

    def __init__(self, ttl: float = 300.0, *, max_entries: int = 10_000) -> None:
        self.ttl: float = check_ttl(ttl)
        self.max_entries: int = check_at_least_one(
            'max_entries', max_entries, 'how many totals to keep, 10000 by default'
        )
        self._entries: dict[str, tuple[int, float]] = {}
        self._lock: threading.Lock = threading.Lock()

    def get(self, key: str) -> int | None:
        return _live(self._entries, self._lock, key, self.ttl)

    def put(self, key: str, total: int) -> None:
        self._keep(key, total, None)

    def _keep(self, key: str, total: int, cleared: int | None) -> None:
        """Keep ``total``, unless ``clear`` was called since it had been called ``cleared`` times: it may be the old one
        then."""
        with self._lock:
            if cleared not in {None, self._cleared}:
                return
            _ = self._entries.pop(key, None)  # a total stored again is the newest, which keeps the dict in age order
            self._entries[key] = (total, time.monotonic())
            if len(self._entries) > self.max_entries:  # one put adds one entry, so one drop is enough
                del self._entries[next(iter(self._entries))]

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._cleared += 1


@dataclass(frozen=True)
class KeptList:
    """One column's option list as a table reads it, before it becomes the answer's entries: each entry's value text
    (``None`` for the empty entry) with its rows, in the answer's order; ``entries`` is ``None`` when the column has
    more entries than ``max_options`` and so gets no list (PRD-R8)."""

    entries: tuple[tuple[str | None, int], ...] | None

    @property
    def values(self) -> int:
        """What the list counts against ``OptionsCache.max_values``: one per entry, one for a column over the cap or
        with no entry, so every kept list counts."""
        return 1 if not self.entries else len(self.entries)


class OptionsCache:
    """Keeps each column's option list (PRD-R8) for ``ttl`` seconds, so a table reads it once per ``ttl`` instead of on
    every request that asks for lists (PRD-C19). Share one instance between tables and requests.

    Nothing outside the process tells it about writes: a list can be up to ``ttl`` seconds old, listing a value no row
    holds any more, or a ``total`` other than the rows its selection finds. Call ``clear`` after a write that must show
    at once. A column with more entries than the table's ``max_options`` is kept as such, so it is read, and its
    WARNING logged, once per ``ttl``.

    A list is kept only under a ``cache_namespace`` of ``fetch``, as a total is (``TotalCache``), with the column's
    declaration and what the table reads the list with: on SQL the list's statements with every bound value (the
    request's ``scope`` included), on OpenSearch the index and the query, on MongoDB the collection and the pipeline;
    the key is their SHA-256 digest. The lists hold the column's stored values, in this process's memory.

    It holds at most ``max_values`` listed values in all (an entry counts one, a column over ``max_options`` or with no
    entry one; 100,000 by default, about 15 MB for values of 40 characters and 37 MB at 255). A list stored when it is
    full drops the lists stored longest ago until the rest fit; a list of more than ``max_values`` entries is not kept,
    and drops only the older list of its own key. A read changes nothing.

    The constructor, ``clear``, ``ttl`` and ``max_values`` are the API. ``KeptList`` serves the tables and may change
    in any release. There is no store protocol for the lists; one is designed when an
    application asks for it (decision 021).

    Args:
        ttl: Seconds a list is kept, above 0; ``math.inf`` keeps it until it is dropped for room or ``clear`` is
            called.
        max_values: The most listed values kept; at least 1.

    Raises:
        ValueError: ``max_values`` is below 1, which would cache nothing, or ``ttl`` is not above 0.
        TypeError: ``max_values`` is not an ``int``, or ``ttl`` not an ``int`` or a ``float`` (``True`` for either).
    """

    def __init__(self, ttl: float = 300.0, *, max_values: int = 100_000) -> None:
        _LISTS[self] = ListStore(
            check_ttl(ttl),
            check_at_least_one('max_values', max_values, 'how many listed values to keep, 100000 by default'),
        )

    @property
    def ttl(self) -> float:
        """Seconds a list is kept."""
        return lists_of(self).ttl

    @property
    def max_values(self) -> int:
        """The most listed values kept."""
        return lists_of(self).max_values

    def clear(self) -> None:
        """Drops every list."""
        lists_of(self).clear()


class ListStore:
    """The lists an ``OptionsCache`` keeps, which the tables read and keep through ``lists_of``: kept apart, so that
    how they do so is no part of ``OptionsCache``'s API."""

    def __init__(self, ttl: float, max_values: int) -> None:
        self.ttl: float = ttl
        self.max_values: int = max_values
        self._entries: dict[str, tuple[KeptList, float]] = {}
        self._held: int = 0
        self._cleared: int = 0
        self._lock: threading.Lock = threading.Lock()

    def since_now(self, key: str) -> str:
        """``key`` for a list that is read from now on. After a ``clear`` that list would be the old one, so ``put``
        keeps nothing under it."""
        return f'{self._cleared} {key}'

    def get(self, key: str) -> KeptList | None:
        """The list kept under ``key``, or None if there is none (or it has ended)."""
        return _live(self._entries, self._lock, key, self.ttl)

    def put(self, key: str, kept: KeptList) -> None:
        """Keep ``kept`` under ``key``, the newest list."""
        with self._lock:
            self._drop(key)  # a list stored again is the newest, which keeps the dict in age order
            if not key.startswith(f'{self._cleared} '):  # read before a ``clear`` (``since_now``)
                return
            if kept.values > self.max_values:  # it could not fit even alone: kept, it would only empty the cache
                return
            self._entries[key] = (kept, time.monotonic())
            self._held += kept.values
            while self._held > self.max_values:
                self._drop(next(iter(self._entries)))

    def clear(self) -> None:
        """Drops every list."""
        with self._lock:
            self._entries.clear()
            self._held = 0
            self._cleared += 1

    def _drop(self, key: str) -> None:
        entry = self._entries.pop(key, None)
        if entry is not None:
            self._held -= entry[0].values


def check_at_least_one(name: str, value: object, meaning: str) -> int:
    """``value``, a whole number of at least 1: a setting of the server named ``name``, raised when it is given, with a
    message that ends with ``meaning``, what to pass."""
    fix = f'{name} must be a whole number of at least 1, not {value!r}: pass {meaning}.'
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(fix)
    if value < 1:
        raise ValueError(fix)
    return value


def check_ttl(ttl: object) -> float:
    """``ttl``, a number of seconds above 0: 0 or less would keep nothing while the cache looks switched on, and NaN
    would keep everything, as no comparison with it holds. ``math.inf`` keeps an entry until the bound drops it."""
    fix = f'ttl must be a number of seconds above 0, not {ttl!r}: pass how long an entry is kept, 300 by default.'
    if isinstance(ttl, bool) or not isinstance(ttl, int | float):
        raise TypeError(fix)
    if not ttl > 0:
        raise ValueError(fix)
    return ttl


def check_total_cache(total_cache: object) -> TotalStore | AsyncTotalStore | None:
    """``total_cache`` as a table keeps it; an ``OptionsCache`` (its ``get`` and ``put`` read lists, not totals), a
    class (its methods are unbound) and an object without a callable ``get`` and ``put`` raise ``TypeError``."""
    if isinstance(total_cache, OptionsCache):
        raise TypeError(
            'total_cache must keep totals, not option lists: pass TotalCache(ttl=...), not an OptionsCache.'
        )
    if isinstance(total_cache, type):
        raise TypeError(
            f'total_cache must be an instance, not the class {total_cache.__name__}: pass TotalCache(ttl=...), '
            'or an instance of your own store.'
        )
    methods = (getattr(total_cache, 'get', None), getattr(total_cache, 'put', None))
    if total_cache is None or all(map(callable, methods)):
        return cast('TotalStore | AsyncTotalStore | None', total_cache)
    raise TypeError(
        f'total_cache must have a get and a put method, not {type(total_cache).__name__}: pass TotalCache(ttl=...), '
        'which keeps the totals, or a TotalStore of your own.'
    )


def check_options_cache(options_cache: object) -> OptionsCache | None:
    """``options_cache`` as a table keeps it; any object but an ``OptionsCache`` or None raises ``TypeError``."""
    if options_cache is None or isinstance(options_cache, OptionsCache):
        return options_cache
    raise TypeError(
        f'options_cache must be an OptionsCache, not {type(options_cache).__name__}: pass OptionsCache(ttl=...), '
        'which keeps the option lists.'
    )


#: Each ``OptionsCache``'s lists, held as long as the cache is
_LISTS: weakref.WeakKeyDictionary[OptionsCache, ListStore] = weakref.WeakKeyDictionary()


def lists_of(cache: OptionsCache) -> ListStore:
    """The lists ``cache`` keeps, for the tables."""
    return _LISTS[cache]


def key_digest(key: str) -> str:
    """A key holds bound values, which can be personal data or a long list: a store is handed only its digest."""
    return hashlib.sha256(key.encode()).hexdigest()


#: The format of every cache key, in each key: a key of another format is never read, a miss and never a wrong answer
KEY_FORMAT = 'datatables-backend cache key 2'


def check_cache_namespace(namespace: object) -> str | None:
    """``namespace`` as ``fetch`` and ``fetch_sync`` take it (PRD-C15): None, or the app's name for whose data it is.

    Raises:
        TypeError: ``namespace`` is not a ``str``.
        ValueError: ``namespace`` is empty or blank.
    """
    if namespace is None:
        return None
    if not isinstance(namespace, str):
        raise TypeError(
            f'cache_namespace is a {type(namespace).__name__}: pass a str that names the database, cluster or '
            'deployment the table reads (and the tenant, where the database decides who sees what).'
        )
    if not namespace.strip():
        raise ValueError('cache_namespace is empty: pass a name for the data source, or None to share nothing.')
    return namespace


#: A token of each engine's pool whose URL does not say which database it reaches, for as long as it lives
_TOKENS: weakref.WeakKeyDictionary[object, str] = weakref.WeakKeyDictionary()


def cache_identity(namespace: str | None, owner: object) -> str:
    """What a key names a data source by: the app's ``namespace``, else a token of ``owner``, an engine's pool, which
    nothing outside the process shares (PRD-C15)."""
    if namespace is not None:
        return f'namespace {namespace!r}'
    return f'process {_TOKENS.setdefault(owner, uuid.uuid4().hex)}'


log = logging.getLogger('datatables_backend')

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
        'it may answer two users differently, by %s. What to do about it: '
        'https://hniedner.github.io/datatables-backend/usage/#a-shared-total-cache',
        table,
        asked,
        extra={'table': table, 'asked': asked},
    )


#: Of which a class of a driver's may be made besides
_PLAIN = frozenset(('builtins', 'typing', 'abc', 'collections'))


#: What decides it where the app names nothing, for the log
_UNNAMED = (
    'what the library cannot see: fetch() was given no cache_namespace. To keep a cache, give one that names all that '
    "decides what a user may see, as cache_namespace=f'app:{tenant}', or any name where every user sees the same rows"
)


def named_data(namespace: str | None, table: str) -> str | None:
    """Whose data a key of ``table`` is of, by the app's ``namespace`` (PRD-C15); None where the app gives none, as only
    the app knows whether its database shows two users the same."""
    return note_uncached(table, _UNNAMED) if namespace is None else cache_identity(namespace, None)


def sends_as_written(handle: object, packages: frozenset[str]) -> bool:
    """Whether ``handle``, through which a table sends its statements, is known to hand them on as they are: each class
    it is made of is of ``packages`` (``'sqlalchemy'``), and none of its methods is replaced on the object itself. A
    class of the app's may add each user's tenant to a statement after the key of a cache was made of it (PRD-C15). What
    it does is not asked: whatever is not known is answered without a cache, which is slower and never wrong."""
    made_of = {each.__module__.partition('.')[0] for each in type(handle).__mro__}
    known = made_of <= packages | _PLAIN and not made_of.isdisjoint(packages)
    return known and not has_a_method_replaced(handle)


#: What Python or a type checker writes into every class, and ``__init__``: what it sets on the object is asked there
_OF_EVERY_CLASS = frozenset((
    '__module__', '__doc__', '__qualname__', '__init__', '__annotations__', '__annotate_func__',
    '__annotations_cache__', '__firstlineno__', '__static_attributes__', '__dict__', '__weakref__', '__slots__',
    '__orig_bases__', '__parameters__',
))  # fmt: skip


def only_adds_names(handle: object, packages: frozenset[str], read: frozenset[str]) -> bool:
    """Whether the classes of the app's in that of ``handle`` only add names to those of ``packages``, which ask for
    none of them: no name that these have or that their code names, as an attribute they set on the object, none of
    ``read``, which the library asks of any handle, and no ``__getattr__``."""
    theirs = _classes_of(handle, lambda package: package in packages | _PLAIN)
    had = read.union({'__getattr__', '__getattribute__'}, *map(_names_in, theirs)) - _OF_EVERY_CLASS
    added = frozenset[str]().union(*map(vars, _classes_of(handle, lambda package: package not in packages | _PLAIN)))
    known = type(type(handle)) is type and any(_classes_of(handle, packages.__contains__))
    return known and added.isdisjoint(had) and not has_a_method_replaced(handle)


@lru_cache(maxsize=64)
def _names_in(kind: type) -> frozenset[str]:
    """The names that ``kind`` has, and those in the code of its methods."""
    codes = map(_code_of, cast('Iterable[object]', vars(kind).values()))
    return frozenset(vars(kind)).union(*(code.co_names for code in codes if code is not None))


def _code_of(held: object) -> CodeType | None:
    """The code of a method, a property or a class method, behind what decorates it; None for anything else."""
    written = cast('object', getattr(held, 'fget', None) or getattr(held, '__func__', held))
    plain = cast('object', inspect.unwrap(written)) if callable(written) else None
    code = cast('object', getattr(plain, '__code__', None))
    return code if isinstance(code, CodeType) else None


def _classes_of(handle: object, of: Callable[[str], bool]) -> list[type]:
    """The classes that ``handle`` is made of, of the packages that ``of`` holds for."""
    return [each for each in type(handle).__mro__ if of(each.__module__.partition('.')[0])]


def has_a_method_replaced(handle: object) -> bool:
    """Whether a method of ``handle``'s class was set on the object itself, as a patch does."""
    return any(map(partial(_is_a_method, type(handle)), _own_names(handle)))


def _own_names(handle: object) -> Iterable[str]:
    return cast('Iterable[str]', getattr(handle, '__dict__', ()))


def _is_a_method(kind: type, name: str) -> bool:
    return callable(cast('object', getattr(kind, name, None)))


def cache_key(backend: str, identity: str, *parts: str) -> str:
    """The digest of a key of ``backend``: the format, whose data it is, and what was sent, exactly."""
    return key_digest(' '.join((KEY_FORMAT, backend, identity, *parts)))


#: The key under which ``exact_json`` writes a value JSON has no form for, with its type
_TAG = '\u0000dtb'


class _InexactError(Exception):
    """A value of a key that has no exact text."""


def exact_json(value: object) -> str | None:
    """``value`` as JSON in which no two values that differ share a text: a ``Decimal``, a date, a time, a ``UUID``,
    bytes and an ``Enum`` member are written with their type; None when a value has no exact text (a numpy array's
    ``repr`` shortens it), so the request reads and keeps nothing in a cache."""
    try:
        _check_keys(value)
        return json.dumps(value, sort_keys=True, default=_exact)
    except (_InexactError, TypeError, ValueError, RecursionError):  # RecursionError: nested past Python's depth
        return None


def _check_keys(value: object) -> None:
    """Raises ``_InexactError`` for a mapping key JSON would write as another's text (``1`` and ``'1'``, ``True`` and
    ``'true'``) or as a tagged value (``_TAG``), at any depth."""
    if isinstance(value, dict):
        mapping = cast('dict[object, object]', value)
        if _inexact_keys(mapping):
            raise _InexactError
        _check_each(mapping.values())
    elif isinstance(value, list | tuple):
        _check_each(cast('Collection[object]', value))


def _check_each(items: Collection[object]) -> None:
    """``_check_keys`` of each of ``items``, where one of them holds others: a list of values may be long, and its few
    types are told faster than its items."""
    if any(issubclass(kind, dict | list | tuple) for kind in set(map(type, items))):
        for item in items:
            _check_keys(item)


def _inexact_keys(mapping: dict[object, object]) -> bool:
    """Whether a key of ``mapping`` is no ``str`` (JSON would write ``1`` as ``'1'``, ``True`` as ``'true'``), or is
    ``_TAG``."""
    return any(type(key) is not str or key == _TAG for key in mapping)


def _exact(value: object) -> object:
    match value:
        case Decimal() | uuid.UUID():
            return {_TAG: [type(value).__name__, str(value)]}
        case datetime.datetime() | datetime.date() | datetime.time():
            return {_TAG: [type(value).__name__, value.isoformat()]}
        case bytes():
            return {_TAG: ['bytes', value.hex()]}
        case enum.Enum():
            return {_TAG: [f'{type(value).__module__}.{type(value).__qualname__}', value.name]}
        case _:  # a set (whose order varies), a numpy array, any object: no exact text
            raise _InexactError


_ASYNC_STORE = (
    'total_cache is an AsyncTotalStore (its get or put returns an awaitable), which fetch_sync cannot await: pass a '
    'TotalStore, or call fetch.'
)


def require_sync_store(store: TotalStore | AsyncTotalStore) -> None:
    """Refuses a store whose methods are coroutine functions, before a query runs.

    Raises:
        TypeError: ``get`` or ``put`` is a coroutine function.
    """
    if inspect.iscoroutinefunction(store.get) or inspect.iscoroutinefunction(store.put):
        raise TypeError(_ASYNC_STORE)


def _sync_result[T](result: T | Awaitable[T]) -> T:
    """What a sync store returned; an awaitable (a store written in any async way) is no answer."""
    if inspect.isawaitable(result):
        if inspect.iscoroutine(result):
            result.close()  # never awaited, so Python would warn
        raise TypeError(_ASYNC_STORE)
    return result


class SyncWaits:
    """What a table's one ``async def`` flow awaits, on a sync handle: each answer at once, so ``drive`` runs the flow
    to its end without an event loop. A backend's sync adapter adds its own calls. A store that answers with an
    awaitable is refused with ``TypeError`` at the call (``AsyncTotalStore``)."""

    async def read_total(self, store: TotalStore | AsyncTotalStore, key: str) -> int | None:
        return _sync_result(store.get(key))

    async def write_total(self, store: TotalStore | AsyncTotalStore, key: str, total: int) -> None:
        _sync_result(store.put(key, total))


class AsyncWaits:
    """What a table's one ``async def`` flow awaits, on an async handle: a store's answer is awaited when it is an
    awaitable. A backend's async adapter adds its own calls."""

    async def read_total(self, store: TotalStore | AsyncTotalStore, key: str) -> int | None:
        result = store.get(key)
        return await result if inspect.isawaitable(result) else result

    async def write_total(self, store: TotalStore | AsyncTotalStore, key: str, total: int) -> None:
        result = store.put(key, total)
        if inspect.isawaitable(result):
            await result


class TotalWaits(Protocol):
    """What ``stored_total`` asks of a flow's adapter: ``SyncWaits``' and ``AsyncWaits``' store calls."""

    async def read_total(self, store: TotalStore | AsyncTotalStore, key: str) -> int | None: ...
    async def write_total(self, store: TotalStore | AsyncTotalStore, key: str, total: int) -> None: ...


def _as_total(stored: object) -> int | None:
    """``stored``, which a store of the app's gave, where it is a total: a whole number that is not negative, also as
    the float a store of JSON or of scores gives."""
    whole = int(stored) if isinstance(stored, float) and stored.is_integer() else stored
    return whole if type(whole) is int and whole >= 0 else None


def times_cleared(store: TotalStore | AsyncTotalStore | None) -> int | None:
    """How often ``clear`` was called on a ``TotalCache``, to be asked before the search or the count that gives a total
    (``keep_total``); None for a store of the app's, which does not tell."""
    return cast('int', getattr(store, '_cleared', 0)) if isinstance(store, TotalCache) else None


async def stored_total(
    waits: TotalWaits,
    store: TotalStore | AsyncTotalStore | None,
    key: str | None,
    count: Callable[[], Awaitable[int]],
    *,
    fresh: bool = False,
) -> int:
    """``recordsTotal`` (PRD-C18): the store's under ``key``, else ``count``'s, which is then stored (``keep_total``).
    ``fresh`` counts without reading the store, where the count decides the answer, and stores it too. Without a store
    or a key (a client no weak reference follows) it counts and keeps nothing."""
    if store is None or key is None:
        return await count()
    cached = None if fresh else _as_total(await waits.read_total(store, key))
    if cached is not None:
        return cached
    cleared = times_cleared(store)
    total = await count()
    await keep_total(waits, store, (key, total), cleared)
    return total


async def keep_total(
    waits: TotalWaits, store: TotalStore | AsyncTotalStore | None, kept: tuple[str | None, int], cleared: int | None
) -> None:
    """Store a total under its key, both in ``kept``, unless ``clear`` was called since ``cleared`` was asked for
    (``times_cleared``)."""
    key, total = kept
    if store is None or key is None:
        return
    if _uses_builtin_put(store):
        store._keep(key, total, cleared)  # pyright: ignore[reportPrivateUsage]  # this module's own
    elif times_cleared(store) == cleared:  # a class of the app's keeps a total in its own way
        await waits.write_total(store, key, total)


def _uses_builtin_put(store: TotalStore | AsyncTotalStore) -> TypeGuard[TotalCache]:
    return isinstance(store, TotalCache) and type(store).put is TotalCache.put and 'put' not in vars(store)


def drive[T](flow: Coroutine[object, object, T]) -> T:
    """The result of ``flow``, run on a ``SyncWaits`` adapter, whose awaits all answer at once.

    Raises:
        RuntimeError: ``flow`` suspended, which only an awaitable outside the adapter does: a bug, not the caller's.
    """
    result: list[T] = []

    async def kept() -> None:
        result.append(await flow)

    step = kept()
    try:
        step.send(None)
    except StopIteration:
        return result[0]
    step.close()
    raise RuntimeError('A sync fetch awaited something that is not answered at once.')
