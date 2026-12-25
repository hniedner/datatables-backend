"""SQL that SQLAlchemy writes as the app gave it, in a limit: where its ``OR`` ends the condition around it, the limit
is refused (PRD-F31). ``and_(text('a OR b'), c)`` is written ``a OR b AND c``, which is ``a OR (b AND c)``. What a
construct of the app's (``@compiles``) writes is known once the database is, at the request."""

from __future__ import annotations

from collections.abc import Iterable
from collections.abc import Iterator
from itertools import chain
import re
from typing import TYPE_CHECKING
from typing import cast

from sqlalchemy import BinaryExpression
from sqlalchemy import Label
from sqlalchemy import Select
from sqlalchemy import TextClause
from sqlalchemy import TypeCoerce
from sqlalchemy import UnaryExpression
from sqlalchemy.sql import operators
from sqlalchemy.sql.elements import BooleanClauseList
from sqlalchemy.sql.elements import ClauseElement
from sqlalchemy.sql.visitors import iterate

from ..protocol import SchemaError

if TYPE_CHECKING:
    from sqlalchemy.engine import Dialect

#: A comment, a quoted text or name, a ``CASE`` with no other in it, and the innermost parentheses: what holds its
#: own ``OR``
_CLOSED = re.compile(
    r"""/\*.*?\*/|--[^\n]*|'(?:[^']|'')*'|"(?:[^"]|"")*"|`(?:[^`]|``)*`|\([^()'"`]*\)|\bcase\b(?:(?!\bcase\b)[^'"`()])*?\bend\b""",
    re.IGNORECASE | re.DOTALL,
)
_OR = r'\bx?or\b'
_AND_OR = r'\b(?:x?or|and)\b'
#: MySQL and MariaDB read ``||`` as an ``OR``, where others join texts by it
_MYSQL = ('mysql', 'mariadb')


def refuse_open_text(limit: ClauseElement, argument: str, dialect: Dialect | None = None) -> None:
    """Raise ``SchemaError`` where SQL text or an operator of the app's in ``limit`` ends the condition around it, and
    with a ``dialect``, for which it can be written, a construct of the app's too."""
    if any(_ends(part, beside, dialect) for beside, part in _parts(limit)):
        raise SchemaError(
            f'{argument} holds SQL text with an OR beside another condition, or in a not_() or an operator: a text(), '
            'an operator or a construct of your own. SQLAlchemy writes it as it is, so the OR ends the condition '
            'around it, and rows that this one is to leave out are shown. Put it in parentheses: '
            "text('(tenant = 1 OR public)')."
        )


def conditions_read(read: Select[tuple[object]]) -> tuple[Iterable[ClauseElement], Iterable[ClauseElement]]:
    """The conditions of a ``select()``'s ``where()`` and those of its ``having()``."""
    return read._where_criteria, read._having_criteria  # pyright: ignore[reportPrivateUsage]


def _parts(limit: ClauseElement) -> Iterator[tuple[object, object]]:
    """Each part of ``limit`` that SQLAlchemy writes beside something else, after what it is a part of."""
    for element in cast('Iterable[object]', iterate(limit)):
        yield from ((element, part) for part in _beside_others(element))


def _beside_others(element: object) -> Iterable[object]:
    """The parts of an ``and_()``, several conditions of a ``where()`` or a ``having()``, and what an operator takes."""
    if isinstance(element, Select):
        return _conditions_beside(cast('Select[tuple[object]]', element))
    if isinstance(element, BooleanClauseList):
        return _several(element.clauses) if element.operator is operators.and_ else ()
    return () if _is(element, operators.is_true) else _taken(element)


def _taken(element: object) -> Iterable[object]:
    return element.get_children() if isinstance(element, BinaryExpression | UnaryExpression) else ()


def _conditions_beside(read: Select[tuple[object]]) -> Iterable[object]:
    """The conditions of ``read`` that stand beside another. To those of a mapped class that shares its table with its
    parent (single-table inheritance) SQLAlchemy adds its own."""
    held = conditions_read(read)
    return chain.from_iterable(held if any(map(_shares_its_table, iterate(read))) else map(_several, held))


def _shares_its_table(element: object) -> bool:
    mapper = cast('object', getattr(element, '_annotations', {}).get('parentmapper'))
    return getattr(mapper, 'single', False) is True


def _several(parts: Iterable[object]) -> list[object]:
    held = list(parts)
    return held if len(held) > 1 else []


def _ends(part: object, beside: object, dialect: Dialect | None) -> bool:
    """Whether ``part`` is written with an ``OR`` outside parentheses; under a ``not_()``, which binds closer, with an
    ``AND`` too. A value that SQLAlchemy compares with 1, where a database has no boolean, may have one there: ``a OR
    b = 1`` is ``a OR b``, and what is around that is asked for it."""
    held, negated = _unwrapped(part), _is(beside, operators.inv, operators.is_false)
    if held is not part and isinstance(held, BooleanClauseList):  # which SQLAlchemy writes without its parentheses
        return len(held.clauses) > 1 and (negated or held.operator is operators.or_)
    return re.search(_words(dialect, negated=negated), _open(_said(held, dialect)), re.IGNORECASE) is not None


def _words(dialect: Dialect | None, *, negated: bool) -> str:
    words = _AND_OR if negated else _OR
    return words if dialect is None or dialect.name not in _MYSQL else words + r'|\|\|'


def _is(element: object, *any_of: object) -> bool:
    return isinstance(element, UnaryExpression) and element.operator in any_of


def _said(element: object, dialect: Dialect | None) -> str:
    """What of ``element`` is the app's own SQL; nothing where SQLAlchemy writes it all, or it cannot be known yet."""
    if is_text(element):
        return str(element)
    if is_of_the_app(element):
        return '' if dialect is None else _written_alone(cast('ClauseElement', element), dialect)
    return own_operator(element) or ''


def _written_alone(element: ClauseElement, dialect: Dialect) -> str:
    """The SQL of a construct of the app's; nothing for one that can only be written inside a statement."""
    try:
        return str(element.compile(dialect=dialect))
    except Exception:  # whatever the app's own function raises
        return ''


def _open(sql: str) -> str:
    """``sql`` without what is closed in itself."""
    said, count = sql, 1
    while count:
        said, count = _CLOSED.subn(' ? ', said)
    return said


def _unwrapped(element: object) -> object:
    """``element`` without a label or a ``type_coerce()``, neither of which writes anything around it, and as the value
    that SQLAlchemy compares with 1 where a database has no boolean: ``a OR b = 1`` is ``a OR b``."""
    while isinstance(element, Label | TypeCoerce) or _is(element, operators.is_true):
        element = cast('object', getattr(element, 'typed_expression' if isinstance(element, TypeCoerce) else 'element'))
    return element


def is_text(element: object) -> bool:
    return isinstance(element, TextClause) or getattr(element, 'is_literal', False) is True


def own_operator(element: object) -> str | None:
    """The text of an operator that SQLAlchemy does not know: the app's (``.op('OR')``), or a database's own."""
    operator = cast('object', getattr(element, 'operator', None))
    return operator.opstring if isinstance(operator, operators.custom_op) else None


def class_of(element: object) -> type:
    """The class of ``element``. SQLAlchemy makes one of its own for what a relationship or a mapped class holds."""
    return type(cast('object', getattr(element, '_Annotated__element', element)))


def is_of_the_app(element: object) -> bool:
    """Whether ``element`` is of a class of the app's."""
    return not class_of(element).__module__.startswith('sqlalchemy.')
