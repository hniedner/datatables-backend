"""The app's limits as the library's statements hold them, so that each means beside the others what it means alone
(PRD-F31): in parentheses, with values of its own, and apart from the tables the library joins itself."""

from __future__ import annotations

from collections.abc import Callable
from collections.abc import Iterable
from collections.abc import Iterator
from collections.abc import Mapping
from itertools import chain
from typing import TYPE_CHECKING
from typing import Any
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


# -- copies ---


type _Replace = Callable[[ClauseElement], ClauseElement | None]


def _copied(limit: ClauseElement, replace: _Replace) -> ClauseElement:
    """A copy of ``limit`` with what ``replace`` gives for an element in its place. SQLAlchemy's
    ``replacement_traverse()`` passes over what a relationship's ``any()`` or ``has()`` holds, so a value named there
    stayed shared with another limit's, and SQL text there had no parentheses."""
    copies: dict[int, ClauseElement] = {}

    def copy(element: ClauseElement, **how: Any) -> ClauseElement:  # noqa: ANN401  # pyright: ignore[reportAny, reportExplicitAny]
        found = _first_of((replace, lambda each: copies.get(id(each)), how.get('replace', _nothing)), element)
        if found is None:
            copies[id(element)] = found = element._clone(**how)  # pyright: ignore[reportPrivateUsage]
            found._copy_internals(clone=copy, **how)  # pyright: ignore[reportPrivateUsage, reportAny]
        return copies.setdefault(id(element), found)

    def later(element: ClauseElement) -> ClauseElement:
        return _copied(element, replace)

    return copy(limit, deferred_copy_internals=later)


def _first_of(given: Iterable[_Replace], element: ClauseElement) -> ClauseElement | None:
    """What the first of ``given`` has for ``element``: the limit's own, a copy made before, and the column of a copied
    table, which SQLAlchemy asks for as ``replace``."""
    return next((found for each in given if (found := each(element)) is not None), None)


def _nothing(_element: ClauseElement) -> None:
    """No column of a copy, where no table was copied."""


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

    def with_parentheses(element: object) -> ClauseElement | None:
        if id(element) not in whole:
            return None
        inside = _with_grouped_texts(cast('ClauseElement', _unwrapped(element)))  # which the traversal passes over
        return Grouping(cast('_Condition', inside))

    return _copied(limit, with_parentheses) if whole else limit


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
    return _own_operator(element) is not None or not _module(element).startswith('sqlalchemy.')


def _module(element: object) -> str:
    """Where the class of ``element`` is from. SQLAlchemy makes one of its own for what a relationship's ``any()`` or
    ``has()`` takes."""
    return type(cast('object', getattr(element, '_Annotated__element', element))).__module__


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
    if _module(held).startswith('sqlalchemy.'):
        return held is not element and isinstance(held, BooleanClauseList)
    return isinstance(getattr(held, 'type', None), Boolean)


# -- values ---


type _Named = BindParameter[object]
type _Which = tuple[str, int]
#: The values that ``.params()`` gives, by name
type _Given = Mapping[str, object]
#: A named value of a limit, with those given around it
type _Found = tuple[_Named, _Given]


def with_own_binds[Expression](expression: Expression, keep: str = '') -> Expression:
    """``expression`` with each named value as one of its own, but ``keep``, which the table fills. SQLAlchemy sends one
    value for a name, the last: ``:id`` in the scope would take the place of ``:id`` in the base filter. A value that
    ``expression`` names twice stays one, as PostgreSQL tells ``$1 IS NULL OR tenant = $1`` from two."""
    element = plain_element(expression)
    if not isinstance(element, ClauseElement):
        return expression
    owned = _own_binds([found for found in _named_in(element, {}) if found[0].key != keep])
    copied = _copied(element, lambda each: owned.get(id(each)))
    for each in filter(_params_of, iterate(copied)):  # now in the values themselves
        setattr(each, _PARAMS, {})
    return cast('Expression', copied)


def _own_binds(found: list[_Found]) -> dict[int, _Named]:
    """The bind of its own for each named value of a limit, by its identity: one for all of a name and a value."""
    _refuse_two_values(found)
    shared: dict[_Which, list[_Found]] = {}
    for named, given in found:
        shared.setdefault(_which(named, given), []).append((named, given))
    return dict(chain.from_iterable(map(_one_for_all, shared.values())))


def _one_for_all(same: list[_Found]) -> Iterable[tuple[int, _Named]]:
    own = _own_bind([named for named, _ in same], same[-1][1])
    return ((id(named), own) for named, _ in same)


def _refuse_two_values(found: list[_Found]) -> None:
    """Raise ``SchemaError`` for one bind that stands in two places with two values, by a ``params()`` around each."""
    first: dict[int, _Given] = {}
    for named, given in found:
        one, other = first.setdefault(id(named), given).get(named.key, first), given.get(named.key, first)
        if one is not other and one != other:
            raise SchemaError(
                f'A limit reads one expression with two values of "{named.key}", each given by a params() of its own, '
                'and SQLAlchemy sends one value for a name. Build the expression once for each value, with the value '
                'in it: owner == user.id.'
            )


def _named_in(element: ClauseElement, given: _Given) -> Iterator[_Found]:
    """Each named value in ``element``, with the values that ``.params()`` gave around it: the outermost one's counts,
    as in SQLAlchemy, so that a request's value takes the place of a default."""
    own = _params_of(element)
    given = {**own, **given} if own else given
    if isinstance(element, BindParameter) and not element.unique:
        yield cast('_Named', element), given
    for child in element.get_children():
        yield from _named_in(child, given)


def _which(named: _Named, given: _Given) -> _Which:
    """What tells one named value from another: SQLAlchemy copies a bind to give it a type, and keeps its value."""
    return named.key, id(given.get(named.key, named.callable or named.value))


#: Where SQLAlchemy 2.1 keeps the values ``.params()`` gives a ``text()`` or a ``select()``, for the whole statement
_PARAMS = '_params'


def _params_of(element: object) -> _Given:
    return cast('_Given', getattr(element, _PARAMS, None) or {})


def _own_bind(same: list[_Named], given: _Given) -> _Named:
    """One bind for the ``same`` named value, of the type that any of them has."""
    last = same[-1]
    if last.required and last.key not in given:
        raise SchemaError(
            f'A limit names the value "{last.key}" and gives none. Give it one with the condition, as in '
            f'text(...).bindparams({last.key}=user.id).'
        )
    typed = next((each for each in same if not isinstance(each.type, NullType)), last)
    return bindparam(
        last.key,
        given.get(last.key, last.effective_value),  # a callable's now: SQLAlchemy forgets a renamed one's
        typed.type,
        unique=True,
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
    return not _module(element).startswith(('sqlalchemy.', 'datatables_backend.'))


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

    def untied(element: object) -> ClauseElement | None:
        return _untied(cast('_Read', element), joined) if isinstance(element, Select) else None

    return cast('Limit', _copied(element, untied))


def _untied(read: _Read, joined: frozenset[FromClause]) -> _Read:
    """``read``, tied to anything around it but the tables of ``joined`` that it reads itself."""
    found = joined.intersection(read.get_final_froms())
    if not found or not read._auto_correlate:  # pyright: ignore[reportPrivateUsage]  # told by nothing else
        return read
    return read.correlate_except(*found)
