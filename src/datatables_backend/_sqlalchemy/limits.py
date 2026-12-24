"""Whether the app's SQL conditions limit the table's own rows (PRD-F31). One that reads another table, which nothing
joins to the source, is paired with every row of that table and limits nothing.

Another table is joined only by a condition that must hold and is one comparison (``_JOINING``), each side of which
reads exactly one table, a different one on each side: the source or one already joined, and the other. Beside it, an
``or_()`` joins what each of its parts does, and a table function's rows are joined to what its arguments read. Every
other way of naming a table outside the source is refused; a subquery is the way out.

The check is for the mistake an app makes by accident. A comparison that holds for every pair of rows passes."""

from __future__ import annotations

from collections.abc import Callable
from collections.abc import Iterable
from collections.abc import Iterator
from itertools import chain
from typing import cast

from sqlalchemy import BinaryExpression
from sqlalchemy import Boolean
from sqlalchemy import ColumnClause
from sqlalchemy import ColumnElement
from sqlalchemy import FromClause
from sqlalchemy import Join
from sqlalchemy import Label
from sqlalchemy import Lateral
from sqlalchemy import ScalarSelect
from sqlalchemy import Select
from sqlalchemy import SelectBase
from sqlalchemy import SQLColumnExpression
from sqlalchemy import TableValuedAlias
from sqlalchemy import TextClause
from sqlalchemy.sql import operators
from sqlalchemy.sql.elements import BooleanClauseList
from sqlalchemy.sql.elements import ClauseElement
from sqlalchemy.sql.elements import False_
from sqlalchemy.sql.elements import Grouping
from sqlalchemy.sql.elements import True_
from sqlalchemy.sql.functions import FunctionElement
from sqlalchemy.sql.selectable import FromGrouping
from sqlalchemy.sql.visitors import iterate
from sqlalchemy.sql.visitors import replacement_traverse

from ..protocol import SchemaError

#: A table, after those that join it once they are joined themselves: the other side of a comparison, or the tables a
#: function's arguments read, for each of whose rows it is called
type _Link = tuple[frozenset[FromClause], FromClause]

#: The comparisons that join two tables, by the names SQLAlchemy gives them: those that hold for few pairs of rows. An
#: operator of the app's own is none, as its text cannot be judged, nor is ``in_()``, which one value of its list may
#: satisfy alone
_JOINING = frozenset(
    (
        'eq',
        'is_',
        'is_not_distinct_from',
        'lt',
        'le',
        'gt',
        'ge',
        'between_op',
        'like_op',
        'ilike_op',
        'contains_op',
        'icontains_op',
        'startswith_op',
        'istartswith_op',
        'endswith_op',
        'iendswith_op',
        'regexp_match_op',
        'match_op',
    )
)


#: What a message calls a table SQLAlchemy names only in the statement
_UNNAMED = 'an unnamed subquery or alias'
#: What a message adds to a table named as the source is, as one made from another ``MetaData``
_ANOTHER = ' (another table object of that name than the source)'
#: What it adds to a ``lateral()``. In an ``exists()`` SQLAlchemy writes one without its tie to the source, so it
#: holds for every row or for none, and nothing refuses that
_LATERAL = (
    " (a lateral(): compare one of its columns with the source's, or read the tables inside it in the subquery, not "
    'the lateral itself)'
)


def own_tables(source: FromClause) -> frozenset[FromClause]:
    """The tables whose columns are ``source``'s own: itself, and of a join each side."""
    if isinstance(source, FromGrouping):  # a join inside a join
        source = source.element
    sides = (source.left, source.right) if isinstance(source, Join) else ()
    return frozenset((source,)).union(*map(own_tables, sides))


def check_limit(own: frozenset[FromClause], limit: object, argument: str, *beside: object) -> frozenset[FromClause]:
    """``own``, the tables joined so far, with those that ``limit``, the app's ``argument``, joins to them. ``beside``
    are expressions of the same statement, which join none. What a subquery reads is its own, and ``text()`` cannot be
    read.

    Raises:
        TypeError: ``limit`` is no SQL expression, None or bool.
        SchemaError: ``limit`` or one ``beside`` it reads a table that nothing joins, or ``limit`` holds an ``or_()`` of
            no conditions.
    """
    if limit is None or isinstance(limit, bool):
        return own
    condition = _condition(limit, argument)
    read = frozenset(chain(_tables(condition), *(_tables(_element(each, argument)) for each in beside)))
    _refuse_one_of_none((condition, *(read - own)), argument)
    apart = _apart(read - own, [*_links(condition), *map(_called, read)])
    if apart:
        raise SchemaError(_told(apart, own, argument))
    return own | read


def grouped[Limit](limit: Limit) -> Limit:
    """``limit`` in parentheses, as it stands beside others. SQLAlchemy writes what it cannot read (SQL text, an
    operator or a construct of the app's) as it is, so an OR in it would let rows past every other limit. All limits get
    them, since a list of the kinds that need none was wrong before."""
    element = _plain(limit)
    if not isinstance(element, ColumnElement | TextClause) or isinstance(element, True_ | False_):
        return limit  # a bool of either language, which SQLAlchemy writes for each database
    whole = element.self_group(against=operators.and_)  # a column as a condition, `= 1` where a database has no boolean
    return cast('Limit', whole if _stands_alone(whole) else Grouping(cast('ColumnElement[bool]', whole)))


def apart_from[Limit](children: Iterable[FromClause], limit: Limit) -> Limit:
    """``limit`` whose subqueries read all rows of ``children``, the tables the library joins itself (``ChildVectors``,
    ``ChildText``). SQLAlchemy would tie a subquery's table to the statement's own, and the app cannot know of that
    join: a ``not_in()`` over the chunks would look at the one chunk of a joined row and hide nothing. A subquery the
    app ties itself, by ``correlate()``, stays as it is, as does one inside a subquery that reads the child already."""
    joined = frozenset(children)
    if not joined or not isinstance(element := _plain(limit), ClauseElement):
        return limit

    def untied(element: object, **_: object) -> ClauseElement | None:
        found = _froms(element) & joined
        return cast('Select[tuple[object]]', element).correlate_except(*found) if found else None

    return cast('Limit', replacement_traverse(element, {}, untied))


def _froms(element: object) -> frozenset[FromClause]:
    """The tables a ``select()`` reads that SQLAlchemy ties by itself; none for another element."""
    if not isinstance(element, Select):
        return frozenset()
    read = cast('Select[tuple[object]]', element)
    said = read._correlate or read._correlate_except is not None  # pyright: ignore[reportPrivateUsage]  # SQLAlchemy says it nowhere else
    return frozenset(() if said else read.get_final_froms())


def _stands_alone(element: object) -> bool:
    """Whether ``element`` has its parentheses, or is an ``and_()`` of nothing, which is not written at all."""
    return isinstance(element, Grouping) or (isinstance(element, BooleanClauseList) and not element.clauses)


def _told(apart: frozenset[FromClause], own: frozenset[FromClause], argument: str) -> str:
    """The message of a limit that reads tables ``apart``."""
    names = ', '.join(sorted(_name(table) + _hint(table, own) for table in apart))
    return (
        f'{argument} reads {names}, which is not the source of this table and which no comparison that this check can '
        'read joins to it. A table that nothing joins is paired with every row of the source, so rows the condition is '
        "to leave out are shown. Use the columns of the source itself (of a subquery, the subquery's: rows.c.tenant), "
        'or read the other table in a subquery: key.in_(select(...)) with a column of the source as the key and a '
        'select() that names the source nowhere, a scalar_subquery() for one value, or an exists() whose own where(), '
        'not a join or a subquery inside it, compares with a column of the source.'
    )


def _hint(table: FromClause, own: frozenset[FromClause]) -> str:
    """What to do about ``table``, where its name alone would mislead."""
    made = sorted(_name(each) for each in own if _shows(each, table))
    if made:
        return f" (which the source is made from: for the source's own rows use the columns of {' or '.join(made)})"
    if isinstance(table, Lateral):
        return _LATERAL
    return _ANOTHER * (_name(table) in set(map(_name, own)) - {_UNNAMED})


def _shows(source: FromClause, table: FromClause) -> bool:
    """Whether a column of ``source`` is one of ``table``, through any number of aliases and subqueries. A
    join shows only its sides' columns, and each side stands beside it."""
    columns = chain.from_iterable(column.proxy_set for column in source.c)
    return not isinstance(source, Join) and any(getattr(column, 'table', None) is table for column in columns)


def _element(expression: object, argument: str) -> ClauseElement:
    """``expression`` as SQLAlchemy's own element: a mapped attribute stands for its column."""
    element = _plain(expression)
    if isinstance(element, SQLColumnExpression | TextClause):
        return cast('ClauseElement', element)
    raise _no_condition(expression, argument)


def _plain(expression: object) -> object:
    while not isinstance(expression, ClauseElement) and hasattr(expression, '__clause_element__'):
        expression = cast('Callable[[], object]', getattr(expression, '__clause_element__', None))()
    return expression


def _condition(limit: object, argument: str) -> ClauseElement:
    """``limit`` as an element, and no subquery's value: a ``select()`` of keys that no ``in_()`` holds."""
    element = _element(limit, argument)
    if isinstance(element, ScalarSelect) and not isinstance(cast('ScalarSelect[object]', element).type, Boolean):
        raise _no_condition(limit, argument)
    return cast('ClauseElement', element)


def _no_condition(given: object, argument: str) -> TypeError:
    return TypeError(
        f'{argument} must be a SQL expression, not {type(given).__name__}: build it from the columns '
        '(people.c.active == True), read a select() by column.in_(select(...)), or wrap SQL text in '
        "sqlalchemy.text('...')."
    )


def _refuse_one_of_none(parts: Iterable[ClauseElement], argument: str) -> None:
    """Raise ``SchemaError`` for an ``or_()`` of no conditions anywhere in ``parts``, a limit and the subqueries whose
    columns it reads."""
    if any(isinstance(each, BooleanClauseList) and _is_empty_or(each) for part in parts for each in iterate(part)):
        raise SchemaError(
            f'{argument} holds an or_() of no conditions, itself or in a subquery that it reads. SQLAlchemy leaves it '
            'out, so every row would be shown. For a list that may be empty use column.in_(values): an empty list then '
            'matches no row. None is the way to pass no limit.'
        )


def _is_empty_or(conditions: BooleanClauseList) -> bool:
    return conditions.operator is operators.or_ and not conditions.clauses


# -- the tables, and what joins them ---


def _apart(others: frozenset[FromClause], links: list[_Link]) -> frozenset[FromClause]:
    """Those of ``others`` that no link joins to the source, directly or through another joined one."""
    joined = frozenset(table for by, table in links if by and by.isdisjoint(others))
    return _apart(others - joined, links) if others & joined else others


def _tables(element: ClauseElement) -> Iterator[FromClause]:
    """The tables whose columns ``element`` reads outside its subqueries."""
    table = _table(element)
    if table is not None:
        yield table
    elif not isinstance(element, SelectBase | ScalarSelect):
        yield from chain.from_iterable(map(_tables, element.get_children()))


def _table(element: ClauseElement) -> FromClause | None:
    """The table of a column, and a table itself. A function is a table to SQLAlchemy, but here a value."""
    if isinstance(element, ColumnClause):
        return element.table
    return element if isinstance(element, FromClause) and not isinstance(element, FunctionElement) else None


def _called(table: FromClause) -> _Link:
    """The link of a table function's rows, one by no table for any other table."""
    called: object = table
    while isinstance(called, TableValuedAlias):
        called = cast('object', called.element)
    return frozenset(_tables(cast('ClauseElement', called)) if isinstance(called, FunctionElement) else ()), table


def _links(condition: ClauseElement) -> frozenset[_Link]:
    """What ``condition`` joins: what any part of an ``and_()`` does, and what every part of an ``or_()`` does."""
    condition = _unwrapped(condition)
    if not isinstance(condition, BooleanClauseList):
        return _pair(condition)
    parts = [_links(part) for part in condition.clauses]
    if condition.operator is operators.and_:
        return frozenset[_Link]().union(*parts)
    return frozenset[_Link]().union(*parts[:1]).intersection(*parts)


def _pair(condition: ClauseElement) -> frozenset[_Link]:
    """The links of a comparison, none for any other condition."""
    name = getattr(getattr(condition, 'operator', None), '__name__', None)
    if not isinstance(condition, BinaryExpression) or name not in _JOINING:
        return frozenset()
    return _both_ways(*(frozenset(_tables(side)) for side in (condition.left, condition.right)))


def _both_ways(left: frozenset[FromClause], right: frozenset[FromClause]) -> frozenset[_Link]:
    """Each side by the other, where each reads exactly one table."""
    if len(left) != 1 or len(right) != 1:
        return frozenset()
    return frozenset((*((left, table) for table in right), *((right, table) for table in left)))


def _unwrapped(condition: ClauseElement) -> ClauseElement:
    """``condition`` without parentheses and a label, which leave its answer as it is."""
    while isinstance(condition, Grouping | Label):
        condition = cast('ClauseElement', condition.element)
    return condition


def _name(table: FromClause) -> str:
    """The table's name, with its schema; one SQLAlchemy names only in the statement has none yet."""
    name = str(getattr(table, 'fullname', None) or getattr(table, 'name', '%('))
    return _UNNAMED if name.startswith('%(') else name
