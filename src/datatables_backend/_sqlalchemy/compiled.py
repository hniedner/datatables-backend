"""The library's own cache of compiled statements (PRD-C17)."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Iterable
from collections.abc import Iterator
from collections.abc import MutableMapping
from collections.abc import Sized
import threading
from typing import TYPE_CHECKING
from typing import cast
from typing import final
from typing import override

if TYPE_CHECKING:
    from sqlalchemy import BindParameter
    from sqlalchemy.engine import Compiled
    from sqlalchemy.engine import Dialect
    from sqlalchemy.sql import ClauseElement
    from sqlalchemy.sql.cache_key import CacheKey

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
COMPILED = _CompiledStatements(_COMPILED_TEXT)


def compiled_once(statement: ClauseElement, dialect: Dialect) -> tuple[Compiled, CacheKey | None]:
    """``statement`` compiled once per shape (SQLAlchemy's cache key, which leaves the values out), kept in
    ``COMPILED``, and its key; a statement without such a key, one of an element that declares none, is compiled each
    time. MEASURED (#666): a total's statement of three conditions on SQLite, 64 us to compile against 11 us to read
    from the cache."""
    key = statement._generate_cache_key()  # pyright: ignore[reportPrivateUsage]  # the key SQLAlchemy's own cache uses
    if key is None:
        return statement.compile(dialect=dialect), None
    kept = ('cache key', dialect, key.key)
    compiled = COMPILED.get(kept)
    if compiled is None:
        compiled = COMPILED[kept] = statement.compile(dialect=dialect, cache_key=key)
    return compiled, key


def asks_a_function(compiled: Compiled, key: CacheKey | None) -> bool:
    """Whether a value of the statement is a function's (``bindparam(callable_=...)``). Where SQLAlchemy kept the same
    statement with a plain value it sends NULL for the function's, so such a statement is compiled for each request."""
    listed = getattr(compiled, 'bind_names', ()) if key is None else key.bindparams
    return any(bind.callable is not None for bind in cast('Iterable[BindParameter[object]]', listed))
