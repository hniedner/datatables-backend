"""Whether a limit is made of parts that answer everybody alike, so that a cache may keep what is counted under it
(PRD-C15): SQLAlchemy's own elements, functions and operators by name. Whatever is not on these lists is counted again
on each request, which is slower and never wrong. ``session.py`` reads the SQL itself besides, for what a walk does not
see: the source, a view, the conditions of a relationship's join."""

from __future__ import annotations

from collections.abc import Iterable
from collections.abc import Iterator
from typing import cast

from sqlalchemy.dialects import postgresql
from sqlalchemy.sql import elements
from sqlalchemy.sql import functions
from sqlalchemy.sql import schema
from sqlalchemy.sql import selectable
from sqlalchemy.sql.elements import ClauseElement
from sqlalchemy.sql.visitors import iterate
from sqlalchemy.types import TypeEngine

from .limits import plain_element
from .open_text import class_of
from .open_text import is_of_the_app
from .open_text import is_text
from .open_text import own_operator
from .open_text import text_of
from .session import FOR_ALL
from .session import OPERATORS
from .stored import defines

#: The classes a limit may be of, by their names in the modules they are of, as the versions of SQLAlchemy differ
_CLASSES = frozenset(
    kind
    for module, names in (
        (schema, 'Column Table'),
        (postgresql, 'array'),
        (
            elements,
            'ColumnClause BindParameter BinaryExpression UnaryExpression BooleanClauseList ExpressionClauseList '
            'OperatorExpression ClauseList Grouping Tuple Case Cast TryCast TypeCoerce Extract Label Null True_ '
            'False_ CollationClause CollectionAggregate Over FrameClause FunctionFilter WithinGroup AsBoolean '
            'AggregateOrderBy OrderByList',
        ),
        (
            selectable,
            'TableClause Alias Subquery CTE Join Select CompoundSelect ScalarSelect Exists SelectStatementGrouping '
            'FromGrouping TableSample Values ScalarValues Lateral',
        ),
    )
    for name in names.split()
    if (kind := cast('object', getattr(module, name, None))) is not None
)


#: The methods by which a type writes SQL, or stands for another that may
_WRITERS = frozenset(('bind_expression', 'column_expression', 'load_dialect_impl'))
#: What SQLAlchemy writes as text itself, in an ``exists()`` and a ``count()``
_WRITTEN = frozenset(('*', '1'))


def asks_when_sent(parts: Iterable[object]) -> bool:
    """Whether ``parts`` hold a ``bindparam(callable_=...)``. Where SQLAlchemy kept the statement of the same limit with
    a plain value, it sends NULL for the function's, so such a statement is compiled for each request."""
    return any(getattr(each, 'callable', None) is not None for each in _elements(parts))


def unknown_part(limits: Iterable[object]) -> str | None:
    """The first part of ``limits`` that may answer two users differently, in words for the log; None for none."""
    return next(filter(None, map(_unknown, _elements(limits))), None)


def _elements(parts: Iterable[object]) -> Iterator[object]:
    for part in map(plain_element, parts):
        if isinstance(part, ClauseElement):
            yield from cast('Iterable[object]', iterate(part))


def _unknown(part: object) -> str | None:
    if is_text(part):
        return None if text_of(part) in _WRITTEN else 'SQL text in a limit'
    if isinstance(part, functions.FunctionElement):
        return _unknown_function(cast('object', part))
    return _unknown_element(part)


def _unknown_element(part: object) -> str | None:
    kind, operator, written = class_of(part), own_operator(part), cast('object', getattr(part, 'type', None))
    if kind not in _CLASSES:
        return f'a limit with a {kind.__name__}'
    if _writes_sql(written):
        return f'a limit with a value or column of the type {type(written).__name__}'
    return None if operator is None or _is_known(operator) else f'the operator {operator}'


def _writes_sql(kind: object) -> bool:
    """Whether a type of the app's may write SQL around a value. It is read from the classes alone: SQLAlchemy keeps
    what a type answers, and one asked before it met a database gives its values other SQL ever after, in the app's own
    statements too."""
    return isinstance(kind, TypeEngine) and defines(cast('TypeEngine[object]', kind), _WRITERS)


def _is_known(operator: str) -> bool:
    return operator in OPERATORS or FOR_ALL.issuperset(operator.lower().split())


def _unknown_function(called: object) -> str | None:
    name = str(getattr(called, 'name', class_of(called).__name__)).lower()
    plain = not is_of_the_app(called) and not getattr(called, 'packagenames', ())
    return None if plain and name in FOR_ALL else f'the function {name}'
