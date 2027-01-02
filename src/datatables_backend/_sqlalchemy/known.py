"""Whether a limit is made of parts that answer everybody alike, so that a cache may keep what is counted under it
(PRD-C15): SQLAlchemy's own elements, functions and operators by name. Whatever is not on these lists is counted again
on each request, which is slower and never wrong. ``session.py`` reads the SQL itself besides, for what a walk does not
see: the source, a view, the conditions of a relationship's join."""

from __future__ import annotations

from collections.abc import Iterable
from collections.abc import Iterator
from itertools import chain
from typing import TYPE_CHECKING
from typing import cast

from sqlalchemy.sql import functions
from sqlalchemy.sql.elements import ClauseElement
from sqlalchemy.types import TypeDecorator
from sqlalchemy.types import TypeEngine

from .limits import plain_element
from .open_text import CLASSES
from .open_text import class_of
from .open_text import is_of_the_app
from .open_text import is_text
from .open_text import own_operator
from .open_text import parts_of
from .open_text import text_of
from .session import FOR_ALL
from .session import OPERATORS
from .stored import defines
from .stored import types_within

if TYPE_CHECKING:
    from sqlalchemy.engine import Dialect
    from sqlalchemy.sql import FromClause

#: The methods by which a type writes SQL
_WRITERS = frozenset(('bind_expression', 'column_expression'))
#: The method by which one stands for another type
_STANDS = frozenset(('load_dialect_impl',))
#: What SQLAlchemy writes as text itself, in an ``exists()`` and a ``count()``
_WRITTEN = frozenset(('*', '1'))


class _Writers:
    """Which types of a limit may write SQL around a value: of a class of the app's that does, or that stands for such
    a one on ``dialect`` (``load_dialect_impl``), as the usual type for a UUID stands for the database's own. What that
    method gives is what SQLAlchemy keeps and writes the statement with; it is asked once the database is connected,
    since one asked before gives the app's own statements other SQL ever after."""

    def __init__(self, dialect: Dialect) -> None:
        self._dialect: Dialect = dialect
        #: The types seen so far, by ``id``, each held so that no other gets its ``id``
        self._seen: dict[int, tuple[TypeEngine[object], bool]] = {}

    def holds(self, kind: object) -> bool:
        if not isinstance(kind, TypeEngine):
            return False
        held = cast('TypeEngine[object]', kind)
        if id(held) not in self._seen:
            self._seen[id(held)] = held, self._writes(held)
        return self._seen[id(held)][1]

    def _writes(self, kind: TypeEngine[object]) -> bool:
        try:
            return any(defines(each, _WRITERS) for each in chain((kind,), self._stood_for(kind)))
        except Exception:  # a type for another database, which SQLAlchemy does not ask here
            return True

    def _stood_for(self, kind: TypeEngine[object]) -> Iterator[TypeEngine[object]]:
        """What each type of the app's in ``kind`` stands for, with all that it stands for in turn."""
        decorators = (each for each in types_within(kind) if isinstance(each, TypeDecorator))
        return (each.dialect_impl(self._dialect) for each in decorators if defines(each, _STANDS))


def unknown_part(limits: Iterable[object], own: frozenset[FromClause], dialect: Dialect) -> str | None:
    """The first part of ``limits`` that may answer two users differently, in words for the log; None for none. ``own``
    are the tables of the source, which ``session.py`` reads; ``dialect`` is that of the database, once connected."""
    elements = (part for part in map(plain_element, limits) if isinstance(part, ClauseElement))
    parts = chain.from_iterable(parts_of(each, own) for each in elements)
    writers = _Writers(dialect)
    return next(filter(None, (_unknown(part, writers) for part in parts)), None)


def _unknown(part: object, writers: _Writers) -> str | None:
    if is_text(part):
        return None if text_of(part) in _WRITTEN else 'SQL text in a limit'
    if isinstance(part, functions.FunctionElement):
        return _unknown_function(cast('object', part))
    return _unknown_element(part, writers)


def _unknown_element(part: object, writers: _Writers) -> str | None:
    kind, operator, written = class_of(part), own_operator(part), cast('object', getattr(part, 'type', None))
    if kind not in CLASSES:
        return f'a limit with a {kind.__name__}'
    if writers.holds(written):
        return f'a limit with a value or column of the type {type(written).__name__}'
    return None if operator is None or _is_known(operator) else f'the operator {operator}'


def _is_known(operator: str) -> bool:
    return operator in OPERATORS or FOR_ALL.issuperset(operator.lower().split())


def _unknown_function(called: object) -> str | None:
    name = str(getattr(called, 'name', class_of(called).__name__)).lower()
    plain = not is_of_the_app(called) and not getattr(called, 'packagenames', ())
    return None if plain and name in FOR_ALL else f'the function {name}'
