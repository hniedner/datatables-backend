"""The app's limits as the library's statements hold them, so that each means beside the others what it means alone
(PRD-F31): in parentheses, with values of its own, and apart from the tables the library joins itself."""

from __future__ import annotations

from collections.abc import Iterable
from collections.abc import Mapping
from functools import partial
from itertools import chain
from typing import TYPE_CHECKING
from typing import cast

from sqlalchemy import BinaryExpression
from sqlalchemy import BindParameter
from sqlalchemy import Boolean
from sqlalchemy import ColumnElement
from sqlalchemy import FromClause
from sqlalchemy import Label
from sqlalchemy import Select
from sqlalchemy import TextClause
from sqlalchemy import TypeCoerce
from sqlalchemy import UnaryExpression
from sqlalchemy import bindparam
from sqlalchemy.sql import operators
from sqlalchemy.sql.elements import BooleanClauseList
from sqlalchemy.sql.elements import ClauseElement
from sqlalchemy.sql.elements import False_
from sqlalchemy.sql.elements import Grouping
from sqlalchemy.sql.elements import True_
from sqlalchemy.sql.visitors import iterate
from sqlalchemy.sql.visitors import replacement_traverse
from sqlalchemy.types import NullType

from ..protocol import SchemaError
from .limits import conditions_read
from .limits import own_tables
from .limits import plain_element
from .session import has_or

if TYPE_CHECKING:
    from sqlalchemy.engine import Dialect

type _Read = Select[tuple[object]]
type _Condition = ColumnElement[bool]


def joined_limit[Limit](limit: Limit, children: Iterable[FromClause]) -> Limit:
    """``limit`` as a statement takes it beside another one, over a source whose ``children`` a draw may join."""
    return grouped(apart_from(children, with_own_binds(limit)))


# -- parentheses ---


def grouped[Limit](limit: Limit) -> Limit:
    """``limit`` in parentheses. SQLAlchemy writes what it cannot read (SQL text, an operator or a construct of the
    app's) as it is, so an OR in it would let rows past every other limit. All limits get them, since a list of the
    kinds that need none was wrong before."""
    element = plain_element(limit)
    if not isinstance(element, ColumnElement | TextClause) or isinstance(element, True_ | False_):
        return limit  # a bool of either language, which SQLAlchemy writes for each database
    element = _with_grouped_texts(cast('ClauseElement', element))
    whole = element.self_group(against=operators.and_)  # a column as a condition, `= 1` where a database has no boolean
    return cast('Limit', whole if _stands_alone(whole) else Grouping(cast('_Condition', whole)))


def _stands_alone(element: object) -> bool:
    """Whether ``element`` has its parentheses, or is an ``and_()`` of nothing, which is not written at all."""
    return isinstance(element, Grouping) or (isinstance(element, BooleanClauseList) and not element.clauses)


def _with_grouped_texts(limit: ClauseElement) -> ClauseElement:
    """``limit`` with parentheses around what is one of its conditions and SQLAlchemy writes as it is, which never means
    to end the condition around it: ``and_(text('a OR b'), c)`` is no ``a OR (b AND c)``."""
    whole = {id(part) for element in iterate(limit) for part in _written_as_they_are(element)}

    def with_parentheses(element: object, **_: object) -> ClauseElement | None:
        if id(element) not in whole:
            return None
        inside = _with_grouped_texts(cast('ClauseElement', _unwrapped(element)))  # which the traversal passes over
        return Grouping(cast('_Condition', inside))

    return cast('ClauseElement', replacement_traverse(limit, {}, with_parentheses)) if whole else limit


#: The operators of one condition: ``not_()``, and a value that SQLAlchemy takes for a condition or its opposite
_OF_A_CONDITION = (operators.inv, operators.is_true, operators.is_false)


def _written_as_they_are(element: object) -> Iterable[object]:
    """What ``element`` holds as a condition, a part of an ``and_()``, an ``or_()``, a ``where()`` or a ``having()`` or
    what a ``not_()`` takes, and SQLAlchemy writes without parentheses. A text beside another operator may be a piece
    of its syntax (``INTERVAL 7 DAY``, ``ANY(...)``, ``2 AND 5``), so it is one only where an ``OR`` ends the operator's
    own condition."""
    if isinstance(element, BinaryExpression | UnaryExpression) and element.operator not in _OF_A_CONDITION:
        return filter(_ends_its_operator, cast('ClauseElement', element).get_children())
    return filter(_is_unread, _conditions_of(cast('object', element)))


def _conditions_of(element: object) -> Iterable[object]:
    if isinstance(element, Select):
        return conditions_read(cast('_Read', element))
    return element.get_children() if isinstance(element, BooleanClauseList | UnaryExpression) else ()


def _unwrapped(element: object) -> object:
    """``element`` without a label or a ``type_coerce()``, neither of which writes anything around it."""
    while isinstance(element, Label | TypeCoerce):
        element = cast('object', element.element if isinstance(element, Label) else element.typed_expression)
    return element


def _is_unread(element: object) -> bool:
    """Whether SQLAlchemy writes ``element`` as it is: SQL text, a construct or an operator of the app's, and what a
    label or a ``type_coerce()`` hides from it."""
    held = _unwrapped(element)
    return held is not element or _is_text(held) or _is_of_the_app(held)


def _is_of_the_app(element: object) -> bool:
    """Whether ``element`` is a construct or an operator of the app's (``.op('OR', precedence=10)``)."""
    return _own_operator(element) is not None or not type(element).__module__.startswith('sqlalchemy.')


def _own_operator(element: object) -> str | None:
    operator = cast('object', getattr(element, 'operator', None))
    return operator.opstring if isinstance(operator, operators.custom_op) else None


def _is_text(element: object) -> bool:
    return isinstance(element, TextClause) or getattr(element, 'is_literal', False) is True


def _ends_its_operator(element: object) -> bool:
    """Whether ``element``, beside an operator, holds an ``OR`` that SQLAlchemy writes without parentheses, or is a
    condition of a construct of the app's, which may."""
    held = _unwrapped(element)
    said = str(held) if _is_text(held) else _own_operator(held)
    if said is not None:
        return has_or(said)
    if type(held).__module__.startswith('sqlalchemy.'):
        return held is not element and isinstance(held, BooleanClauseList)
    return isinstance(getattr(held, 'type', None), Boolean)


# -- values ---


type _Named = BindParameter[object]
type _Which = tuple[str, int]


def with_own_binds[Expression](expression: Expression, keep: str = '') -> Expression:
    """``expression`` with each named value as one of its own, but ``keep``, which the table fills. SQLAlchemy sends one
    value for a name, the last: ``:id`` in the scope would take the place of ``:id`` in the base filter. A value that
    ``expression`` names twice stays one, as PostgreSQL tells ``$1 IS NULL OR tenant = $1`` from two."""
    element = plain_element(expression)
    if not isinstance(element, ClauseElement):
        return expression
    owned = _own_binds(element, keep)

    def own(element: object, **_: object) -> ClauseElement | None:
        return owned.get(id(element))

    copied = cast('ClauseElement', replacement_traverse(element, {}, own))
    for each in filter(_params_of, iterate(copied)):  # now in the values themselves
        setattr(each, _PARAMS, {})
    return cast('Expression', copied)


def _own_binds(limit: ClauseElement, keep: str) -> dict[int, _Named]:
    """The bind of its own for each named one of ``limit``, by its identity: one for all of a name and a value."""
    given = _given(limit)
    shared: dict[_Which, list[_Named]] = {}
    for each in filter(partial(_is_named, keep), iterate(limit)):
        named = cast('_Named', each)
        shared.setdefault(_which(named, given), []).append(named)
    owned = ((same, _own_bind(same, given)) for same in shared.values())
    return {id(each): own for same, own in owned for each in same}


def _is_named(keep: str, element: object) -> bool:
    return isinstance(element, BindParameter) and not element.unique and element.key != keep


def _which(named: _Named, given: Mapping[str, object]) -> _Which:
    """What tells one named value from another: SQLAlchemy copies a bind to give it a type, and keeps its value."""
    return named.key, 0 if named.key in given else id(named.callable or named.value)


#: Where SQLAlchemy 2.1 keeps the values ``.params()`` gives a ``text()`` or a ``select()``, for the whole statement
_PARAMS = '_params'


def _params_of(element: object) -> Mapping[str, object]:
    return cast('Mapping[str, object]', getattr(element, _PARAMS, None) or {})


def _given(limit: ClauseElement) -> dict[str, object]:
    return {name: value for element in iterate(limit) for name, value in _params_of(element).items()}


def _own_bind(same: list[_Named], given: Mapping[str, object]) -> _Named:
    """One bind for the ``same`` named value, of the type that any of them has."""
    last = same[-1]
    typed = next((each for each in same if not isinstance(each.type, NullType)), last)
    return bindparam(
        last.key,
        given.get(last.key, last.effective_value),  # a callable's now: SQLAlchemy forgets a renamed one's
        typed.type,
        unique=True,
        required=last.required and last.key not in given,
        expanding=last.expanding,
        literal_execute=last.literal_execute,
    )


def refuse_shared_names(statement: ClauseElement, dialect: Dialect) -> None:
    """Raise ``SchemaError`` where two values of ``statement`` have one name: SQLAlchemy sends the last for both. A
    construct of the app's may write one that it does not show (a ``bindparam()`` made in its ``@compiles``), so what
    is written is read; only where the statement holds such a construct, as the library names all others apart."""
    if not any(map(_is_a_construct, iterate(statement))):
        return
    sent: dict[str, object] = {}
    binds = cast('Mapping[_Named, str]', getattr(statement.compile(dialect=dialect), 'bind_names', {}))
    for bind, name in binds.items():
        value = cast('object', bind.effective_value)
        if sent.setdefault(name, value) != value:
            raise SchemaError(
                f'Two values of the limits and the source are named "{bind.key}", one of them in a construct of your '
                'own, and SQLAlchemy sends one value for a name. Give the value there bindparam(..., unique=True).'
            )


def _is_a_construct(element: object) -> bool:
    return not type(element).__module__.startswith(('sqlalchemy.', 'datatables_backend.'))


# -- the tables the library joins ---


def apart_from[Limit](children: Iterable[FromClause], limit: Limit) -> Limit:
    """``limit`` whose subqueries read all rows of ``children``, the tables the library joins itself (``ChildVectors``,
    ``ChildText``). SQLAlchemy would tie a subquery's table to the statement's own, and the app cannot know of that
    join: a ``not_in()`` over the chunks would look at the one chunk of a joined row and hide nothing. It ties a
    ``select()`` to the one around it alone, so only the outermost ones meet the join, and those within stay as they
    are; so does one the app ties itself, by any ``correlate()``."""
    joined, element = frozenset(chain.from_iterable(map(own_tables, children))), plain_element(limit)
    if not joined or not isinstance(element, ClauseElement):
        return limit

    def untied(element: object, **_: object) -> ClauseElement | None:
        return _untied(cast('_Read', element), joined) if isinstance(element, Select) else None

    return cast('Limit', replacement_traverse(element, {}, untied))


def _untied(read: _Read, joined: frozenset[FromClause]) -> _Read:
    """``read``, tied to anything around it but the tables of ``joined`` that it reads itself."""
    found = joined.intersection(read.get_final_froms())
    if not found or not read._auto_correlate:  # pyright: ignore[reportPrivateUsage]  # told by nothing else
        return read
    return read.correlate_except(*found)
