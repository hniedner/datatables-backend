"""The app's limits as the library's statements hold them, so that each means beside the others what it means alone
(PRD-F31): in parentheses, with values of its own, and apart from the tables the library joins itself."""

from __future__ import annotations

from collections.abc import Iterable
from collections.abc import Mapping
from itertools import chain
from typing import cast

from sqlalchemy import BinaryExpression
from sqlalchemy import BindParameter
from sqlalchemy import Boolean
from sqlalchemy import ColumnClause
from sqlalchemy import ColumnElement
from sqlalchemy import FromClause
from sqlalchemy import Select
from sqlalchemy import TextClause
from sqlalchemy import UnaryExpression
from sqlalchemy import bindparam
from sqlalchemy.sql import operators
from sqlalchemy.sql.elements import BooleanClauseList
from sqlalchemy.sql.elements import ClauseElement
from sqlalchemy.sql.elements import False_
from sqlalchemy.sql.elements import Grouping
from sqlalchemy.sql.elements import True_
from sqlalchemy.sql.functions import FunctionElement
from sqlalchemy.sql.visitors import iterate
from sqlalchemy.sql.visitors import replacement_traverse

from .limits import own_tables
from .limits import plain_element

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
    """``limit`` with parentheses around SQL text that is one of its conditions, which never means to end the condition
    around it: ``and_(text('a OR b'), c)`` is no ``a OR (b AND c)``."""
    texts = {id(text) for element in iterate(limit) for text in _texts(element)}

    def with_parentheses(element: object, **_: object) -> ClauseElement | None:
        return Grouping(cast('_Condition', element)) if id(element) in texts else None

    return cast('ClauseElement', replacement_traverse(limit, {}, with_parentheses)) if texts else limit


def _texts(element: object) -> Iterable[object]:
    """The SQL text that ``element`` holds as a condition: a part of an ``and_()``, an ``or_()`` or a ``where()``, or
    what a ``not_()`` or a comparison takes for a value."""
    if isinstance(element, Select):
        where = cast('_Read', element).whereclause
        return () if where is None else filter(_is_text, (where, *_texts(where)))
    if isinstance(element, BooleanClauseList | UnaryExpression | BinaryExpression):
        return filter(_is_text, cast('ClauseElement', element).get_children())
    return ()


def _is_text(element: object) -> bool:
    return isinstance(element, TextClause) or getattr(element, 'is_literal', False) is True


# -- values ---


def with_own_binds[Expression](expression: Expression, keep: str = '') -> Expression:
    """``expression`` with each named value as one of its own, but ``keep``, which the table fills. SQLAlchemy sends one
    value for a name, the last: ``:id`` in the scope would take the place of ``:id`` in the base filter."""
    element = plain_element(expression)
    if not isinstance(element, ClauseElement):
        return expression
    given = _given(element)

    def own(element: object, **_: object) -> ClauseElement | None:
        shared = isinstance(element, BindParameter) and not element.unique and element.key != keep
        return _own_bind(cast('BindParameter[object]', element), given) if shared else None

    copied = cast('ClauseElement', replacement_traverse(element, {}, own))
    for each in filter(_params_of, iterate(copied)):  # now in the values themselves
        setattr(each, _PARAMS, {})
    return cast('Expression', copied)


#: Where SQLAlchemy 2.1 keeps the values ``.params()`` gives a ``text()`` or a ``select()``, for the whole statement
_PARAMS = '_params'


def _params_of(element: object) -> Mapping[str, object]:
    return cast('Mapping[str, object]', getattr(element, _PARAMS, None) or {})


def _given(limit: ClauseElement) -> dict[str, object]:
    return {name: value for element in iterate(limit) for name, value in _params_of(element).items()}


def _own_bind(named: BindParameter[object], given: Mapping[str, object]) -> BindParameter[object]:
    return bindparam(
        named.key,
        given.get(named.key, named.value),
        named.type,
        unique=True,
        required=named.required and named.key not in given,
        callable_=None if named.key in given else named.callable,
        expanding=named.expanding,
        literal_execute=named.literal_execute,
    )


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


# -- who asks ---

#: The functions that answer the same whoever asks, also where they read no column
_FOR_ALL = frozenset(
    (
        *('count', 'row_number', 'rank', 'dense_rank', 'percent_rank', 'cume_dist', 'ntile'),
        *('now', 'current_timestamp', 'current_date', 'current_time', 'localtime', 'localtimestamp', 'sysdate'),
        *(
            'date',
            'datetime',
            'strftime',
            'make_interval',
            'lower',
            'upper',
            'trim',
            'coalesce',
            'char_length',
            'length',
        ),
    )
)


def may_read_the_session(statement: ClauseElement) -> bool:
    """Whether the rows of ``statement`` may depend on who asks, by what no bound value shows: a function that reads no
    column (``current_setting('app.tenant')``, ``current_user``) or a condition in SQL text, which may call one. Two
    users' statements are then the same, and so would be their entry in a cache."""
    return any(_is_condition_text(element) or _asks(element) for element in iterate(statement))


def _is_condition_text(element: object) -> bool:
    if isinstance(element, TextClause):
        return getattr(element, 'asks_the_session', True) is True  # `DjangoTable`'s text says whether it may
    kind: object = getattr(element, 'type', None)
    return _is_text(element) and isinstance(kind, Boolean)


def _asks(element: object) -> bool:
    asked = cast('ClauseElement', element)
    if not isinstance(element, FunctionElement) or getattr(asked, 'name', '') in _FOR_ALL:
        return False
    return not any(isinstance(each, ColumnClause) for each in iterate(asked))
