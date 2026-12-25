"""The app's limits as the library's statements hold them, so that each means beside the others what it means alone
(PRD-F31): in parentheses, with values of its own, and apart from the tables the library joins itself."""

from __future__ import annotations

from collections.abc import Callable
from collections.abc import Container
from collections.abc import Iterable
from collections.abc import Iterator
from collections.abc import Mapping
from functools import partial
from itertools import chain
from itertools import filterfalse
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
from .running import compiled_once
from .session import has_or

if TYPE_CHECKING:
    from sqlalchemy.engine import Compiled
    from sqlalchemy.engine import Dialect

type _Read = Select[tuple[object]]
type _Condition = ColumnElement[bool]
type _Held = frozenset[FromClause]
_NONE: _Held = frozenset()


def joined_limit[Limit](
    limit: Limit, dialect: Dialect, children: Iterable[FromClause] = (), held: _Held = _NONE
) -> Limit:
    """``limit`` as a statement takes it beside another one, over a source whose ``children`` a draw may join, and which
    is or holds ``held``: these stay as they are in ``limit``, as SQLAlchemy takes a copy for another table."""
    return grouped(apart_from(children, with_own_binds(limit, dialect, held=held), held), held)


def held_by(source: FromClause) -> _Held:
    """``source``, and every subquery, alias and common table expression in it."""
    return frozenset(each for each in iterate(source) if isinstance(each, FromClause))


# -- copies ---


type _Replace = Callable[[ClauseElement], ClauseElement | None]


def _copied(limit: ClauseElement, replace: _Replace, held: _Held) -> ClauseElement:
    """A copy of ``limit``, but of what is ``held``, with what ``replace`` gives for an element in its place.
    SQLAlchemy's ``replacement_traverse()`` passes over what a relationship's ``any()`` or ``has()`` holds, so a value
    named there stayed shared with another limit's, and SQL text there had no parentheses."""
    copies: dict[int, ClauseElement] = {}

    def copy(element: ClauseElement, **how: Any) -> ClauseElement:  # noqa: ANN401  # pyright: ignore[reportAny, reportExplicitAny]
        if _stays(element, held):
            return element
        found = _first_of((replace, lambda each: copies.get(id(each)), how.get('replace', _nothing)), element)
        if found is None:
            copies[id(element)] = found = element._clone(**how)  # pyright: ignore[reportPrivateUsage]
            found._copy_internals(clone=copy, **how)  # pyright: ignore[reportPrivateUsage, reportAny]
        return copies.setdefault(id(element), found)

    def later(element: ClauseElement) -> ClauseElement:
        return _copied(element, replace, held)

    return copy(limit, deferred_copy_internals=later)


def _stays(element: object, held: _Held) -> bool:
    """Whether ``element`` is no part of a statement's SQL (an ORM option, which a subquery ignores) or is ``held``."""
    return not isinstance(element, ClauseElement) or (isinstance(element, FromClause) and element in held)


def _first_of(given: Iterable[_Replace], element: ClauseElement) -> ClauseElement | None:
    """What the first of ``given`` has for ``element``: the limit's own, a copy made before, and the column of a copied
    table, which SQLAlchemy asks for as ``replace``."""
    return next((found for each in given if (found := each(element)) is not None), None)


def _nothing(_element: ClauseElement) -> None:
    """No column of a copy, where no table was copied."""


# -- parentheses ---


def grouped[Limit](limit: Limit, held: _Held = _NONE) -> Limit:
    """``limit`` in parentheses. SQLAlchemy writes what it cannot read (SQL text, an operator or a construct of the
    app's) as it is, so an OR in it would let rows past every other limit. All limits get them, since a list of the
    kinds that need none was wrong before."""
    element = plain_element(limit)
    if not isinstance(element, ColumnElement | TextClause) or isinstance(element, True_ | False_):
        return limit  # a bool of either language, which SQLAlchemy writes for each database
    element = _with_grouped_texts(cast('ClauseElement', element), held)
    whole = element.self_group(against=operators.and_)  # a column as a condition, `= 1` where a database has no boolean
    return cast('Limit', whole if _stands_alone(whole) else Grouping(cast('_Condition', whole)))


def _stands_alone(element: object) -> bool:
    """Whether ``element`` has its parentheses, or is an ``and_()`` of nothing, which is not written at all."""
    return isinstance(element, Grouping) or (isinstance(element, BooleanClauseList) and not element.clauses)


def _with_grouped_texts(limit: ClauseElement, held: _Held) -> ClauseElement:
    """``limit`` with parentheses around what is one of its conditions and SQLAlchemy writes as it is, which never means
    to end the condition around it: ``and_(text('a OR b'), c)`` is no ``a OR (b AND c)``."""
    whole = {id(part) for element in iterate(limit) for part in _written_as_they_are(element)}

    def with_parentheses(element: object) -> ClauseElement | None:
        if id(element) not in whole:
            return None
        inside = _with_grouped_texts(
            cast('ClauseElement', _unwrapped(element)), held
        )  # which the traversal passes over
        return Grouping(cast('_Condition', inside))

    return _copied(limit, with_parentheses, held) if whole else limit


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


def with_own_binds[Expression](
    expression: Expression, dialect: Dialect, keep: str = '', held: _Held = _NONE
) -> Expression:
    """``expression`` with each named value as one of its own, but ``keep``, which the table fills. SQLAlchemy sends one
    value for a name, the last: ``:id`` in the scope would take the place of ``:id`` in the base filter. A value that
    ``expression`` names twice stays one, as PostgreSQL tells ``$1 IS NULL OR tenant = $1`` from two."""
    element = plain_element(expression)
    if not isinstance(element, ClauseElement):
        return expression
    found = [each for each in _named_in(element, {}, held) if each[0].key != keep]
    owned = _own_binds(found)
    copied = _copied(element, lambda each: owned.get(id(each)), held)
    _refuse_unread({named.key for named, _ in found}, element)
    _keep_params(copied, _kept(copied, _by_name_of(_valued(found, owned)), dialect, held))
    return cast('Expression', copied)


def _valued(found: list[_Found], owned: Mapping[int, _Named]) -> Iterator[tuple[str, object]]:
    return ((named.key, owned[id(named)].value) for named, _ in found)


def _kept(limit: ClauseElement, values: Mapping[str, list[object]], dialect: Dialect, held: _Held) -> set[str]:
    """The names of ``values``, those that the own binds of ``limit`` have now, that SQLAlchemy keeps where they stand.

    Raises:
        SchemaError: such a name has another value there, which SQLAlchemy may send for it.
    """
    if values.keys().isdisjoint(bind.key for bind in _written(compiled_once(limit, dialect)[0])):
        return set()
    given = _by_params(limit)
    written = _by_name(_not_of_the_source(limit.compile(dialect=dialect), held))
    kept = values.keys() & written.keys()
    for name in kept:
        _refuse_several(name, [*values[name], *(given.get(name) or _values(written[name]))])
    return kept


def _refuse_several(name: str, values: list[object]) -> None:
    if _several(values):
        raise _two_values(name)


def _not_of_the_source(compiled: Compiled, held: _Held) -> list[_Named]:
    """The binds of ``compiled``, a limit alone, that no table of the source holds, which a limit alone reads whole."""
    held_there = {id(each) for each in chain.from_iterable(map(iterate, held))}
    return [bind for bind in _written(compiled) if id(bind) not in held_there]


def _keep_params(limit: ClauseElement, kept: set[str]) -> None:
    """Take what ``.params()`` gave from ``limit``, whose binds have it now, but for the ``kept`` names, by which these
    get their value."""
    for each in filter(_params_of, iterate(limit)):
        setattr(each, _PARAMS, {name: value for name, value in _params_of(each).items() if name in kept})


def _two_values(name: str) -> SchemaError:
    return SchemaError(
        f'Two values of the limits and the source are named "{name}", and SQLAlchemy sends one value for a name. Give '
        'each a name of its own, or write the value itself: owner == user.id. In a construct of your own use '
        'bindparam(..., unique=True).'
    )


def _refuse_unread(names: set[str], limit: ClauseElement) -> None:
    """Raise ``SchemaError`` where ``.params()`` gives a value to a name that is not among those read in ``limit``: a
    part that SQLAlchemy does not show would keep its default."""
    for name in chain.from_iterable(map(_params_of, iterate(limit))):
        if name not in names:
            raise SchemaError(
                f'A limit gives "{name}" a value by params(), and no part of it that can be read has that name. Leave '
                'the name out, or write the value where it is used: owner == user.id.'
            )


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
            raise _two_values(named.key)


def _named_in(element: ClauseElement, given: _Given, held: _Held) -> Iterator[_Found]:
    """Each named value in ``element``, with the values that ``.params()`` gave around it: the outermost one's counts,
    as in SQLAlchemy, so that a request's value takes the place of a default."""
    own = _params_of(element)
    given = {**own, **given} if own else given
    if isinstance(element, BindParameter) and not element.unique:
        yield cast('_Named', element), given
    for child in filterfalse(partial(_stays, held=held), element.get_children()):
        yield from _named_in(child, given, held)


def _which(named: _Named, given: _Given) -> _Which:
    """What tells one named value from another: SQLAlchemy copies a bind to give it a type, and keeps its value."""
    return named.key, id(given.get(named.key, named.callable or named.value))


#: Where SQLAlchemy 2.1 keeps the values ``.params()`` gives a ``text()`` or a ``select()``, for the whole statement
_PARAMS = '_params'


def _params_of(element: object) -> _Given:
    return cast('_Given', getattr(element, _PARAMS, None) or {})


def _own_bind(same: list[_Named], given: _Given) -> _Named:
    """One bind for the ``same`` named value, of the type that any of them has."""
    _refuse_unset(same, given)
    last = same[-1]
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
    """Raise ``SchemaError`` where two values of ``statement`` have one name: SQLAlchemy sends the last for both. The
    names a limit can be seen to hold were made its own (``with_own_binds``). SQLAlchemy keeps some as they are, such
    as those of ``join(relation.and_(...))`` and of an ``aliased()`` class over a subquery, and a construct of the
    app's may write one that it does not show. So this reads, for every statement, the values that are written, and
    those of its cache key, from which SQLAlchemy takes what it sends by their names."""
    compiled, key = compiled_once(statement, dialect)
    if all(bind.unique for bind in _written(compiled)):
        return  # no name but SQLAlchemy's own, as with every limit whose names were made its own
    written = _by_name(_written(statement.compile(dialect=dialect)))  # with this request's values
    listed = _by_name(cast('Iterable[_Named]', getattr(key, 'bindparams', ())))
    given = _by_params(statement)
    for name, same in written.items():
        _refuse_unset(same, given)
        if _are_shared(same, listed.get(name, []), given.get(name, [])):
            raise _two_values(name)


def _are_shared(written: list[_Named], listed: list[_Named], given: list[object]) -> bool:
    """Whether the binds of one name, in a statement and in its cache key, and what ``.params()`` gave it, are not one
    value."""
    return (len(written) > 1 and bool(given)) or _several(given) or _several(_values([*written, *listed]))


def _by_params(statement: ClauseElement) -> dict[str, list[object]]:
    """The values that ``.params()`` gives anywhere in ``statement``, by name."""
    return _by_name_of(chain.from_iterable(_params_of(each).items() for each in iterate(statement)))


def _refuse_unset(same: list[_Named], given: Container[str]) -> None:
    """Raise ``SchemaError`` for a named value that has none, which SQLAlchemy sends as NULL where it kept the statement
    of a request that had it."""
    last = same[-1]
    if last.required and last.key not in given:
        raise SchemaError(
            f'A limit names the value "{last.key}" and gives none. Give it one with the condition, as in '
            f'text(...).bindparams({last.key}=user.id).'
        )


def _values(binds: list[_Named]) -> list[object]:
    return [bind.effective_value for bind in binds]


def _several(values: list[object]) -> bool:
    """Whether ``values`` are not all one."""
    return any(value is not values[0] and value != values[0] for value in values)


def _written(compiled: Compiled) -> Iterable[_Named]:
    return cast('Mapping[_Named, str]', getattr(compiled, 'bind_names', {}))


def _by_name(binds: Iterable[_Named]) -> dict[str, list[_Named]]:
    return _by_name_of((bind.key, bind) for bind in binds)


def _by_name_of[Held](pairs: Iterable[tuple[str, Held]]) -> dict[str, list[Held]]:
    named: dict[str, list[Held]] = {}
    for name, held in pairs:
        named.setdefault(name, []).append(held)
    return named


# -- the tables the library joins ---


def apart_from[Limit](children: Iterable[FromClause], limit: Limit, held: _Held = _NONE) -> Limit:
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

    return cast('Limit', _copied(element, untied, held))


def _untied(read: _Read, joined: frozenset[FromClause]) -> _Read:
    """``read``, tied to anything around it but the tables of ``joined`` that it reads itself."""
    found = joined.intersection(read.get_final_froms())
    if not found or not read._auto_correlate:  # pyright: ignore[reportPrivateUsage]  # told by nothing else
        return read
    return read.correlate_except(*found)
