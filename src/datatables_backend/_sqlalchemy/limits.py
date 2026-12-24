"""Whether the app's SQL conditions limit the table's own rows (PRD-F31). One that reads another table, which nothing
joins to the source, is paired with every row of that table and limits nothing.

Another table is joined only by a condition that must hold and is one comparison, each side of which reads exactly one
table, a different one on each side: the source or one already joined, and the other. ``!=``, a negation and ``in_()``
are no join. Every other way of naming a table outside the source is refused; a subquery is always the way out."""

from __future__ import annotations

from collections.abc import Iterator
from itertools import chain
from typing import cast

from sqlalchemy import BinaryExpression
from sqlalchemy import Boolean
from sqlalchemy import ColumnClause
from sqlalchemy import FromClause
from sqlalchemy import Join
from sqlalchemy import Label
from sqlalchemy import Lateral
from sqlalchemy import ScalarSelect
from sqlalchemy import SelectBase
from sqlalchemy import TableValuedAlias
from sqlalchemy.sql import operators
from sqlalchemy.sql.elements import BooleanClauseList
from sqlalchemy.sql.elements import ClauseElement
from sqlalchemy.sql.elements import Grouping
from sqlalchemy.sql.functions import FunctionElement
from sqlalchemy.sql.selectable import FromGrouping

from ..protocol import SchemaError

#: A table, after those that join it once they are joined themselves: the other side of a comparison, or the tables a
#: function's arguments read, for each of whose rows it is called
type _Link = tuple[frozenset[FromClause], FromClause]

#: The comparisons that hold for most pairs of rows, by SQLAlchemy's names, beside those that start with ``not_``; and
#: ``in_()``, which one value of its list may satisfy alone
_NO_JOIN = frozenset(('ne', 'is_not', 'is_distinct_from', 'in_op'))
#: The comparisons that SQLAlchemy gives no boolean type
_UNTYPED = frozenset(('between_op', 'regexp_match_op'))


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
        SchemaError: ``limit`` or one ``beside`` it reads a table that nothing joins, or ``limit`` is an ``or_()`` of no
            conditions, or holds one as a part that must hold.
    """
    if limit is None or isinstance(limit, bool):
        return own
    condition = _element(limit, argument)
    _refuse_one_of_none(condition, argument)
    read = frozenset(chain(_tables(condition), *(_tables(_element(each, argument)) for each in beside)))
    apart = _apart(read - own, [*_links(condition), *map(_called, read)])
    if apart:
        names = ', '.join(sorted(map(_name, apart)))
        raise SchemaError(
            f'{argument} reads {names}, which is not the source of this table and which no comparison that this check '
            f'can read joins to it. A table that nothing joins is paired with every row of the source, so rows the '
            "condition is to leave out are shown. Use the columns of the source itself (of a subquery, the subquery's: "
            'rows.c.tenant), or read the other table in a subquery tied to the source: key.in_(select(...)), an '
            "exists() whose where() compares its column with the source's, or a scalar_subquery() for one value."
        )
    return own | read


def _element(expression: object, argument: str) -> ClauseElement:
    """``expression`` as SQLAlchemy's own element: a mapped attribute stands for its column."""
    while not isinstance(expression, ClauseElement):
        written = getattr(expression, '__clause_element__', None)
        if written is None:
            raise TypeError(
                f'{argument} must be a SQL expression, not {type(expression).__name__}: build it from the columns '
                "(people.c.active == True), or wrap SQL text in sqlalchemy.text('...')."
            )
        expression = cast('object', written())
    return expression


# -- one of no conditions ---


def _refuse_one_of_none(condition: ClauseElement, argument: str) -> None:
    if _one_of_none(condition):
        raise SchemaError(
            f'{argument} holds an or_() of no conditions, which SQLAlchemy leaves out: every row would be shown. For a '
            'list that may be empty use column.in_(values): an empty list then matches no row. None is the way to pass '
            'no limit.'
        )


def _one_of_none(condition: ClauseElement) -> bool:
    """Whether ``condition``, or a part of an ``and_()`` in it, is an ``or_()`` of no conditions."""
    condition = _unwrapped(condition)
    if not isinstance(condition, BooleanClauseList):
        return False
    if condition.operator is operators.or_:
        return not condition.clauses
    return any(map(_one_of_none, condition.clauses))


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
    while isinstance(called, TableValuedAlias | Lateral):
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
    if not isinstance(condition, BinaryExpression) or not _compares(cast('BinaryExpression[object]', condition)):
        return frozenset()
    return _both_ways(*(frozenset(_tables(side)) for side in (condition.left, condition.right)))


def _both_ways(left: frozenset[FromClause], right: frozenset[FromClause]) -> frozenset[_Link]:
    """Each side by the other, where each reads exactly one table."""
    if len(left) != 1 or len(right) != 1:
        return frozenset()
    return frozenset((*((left, table) for table in right), *((right, table) for table in left)))


def _compares(condition: BinaryExpression[object]) -> bool:
    """Whether the comparison holds for few pairs of rows (``_NO_JOIN``). An operator of the app's own is taken to."""
    operator = condition.operator
    if isinstance(operator, operators.custom_op):
        return operator.opstring not in ('!=', '<>')
    name = str(getattr(operator, '__name__', 'not_'))
    boolean = isinstance(condition.type, Boolean) or name in _UNTYPED
    return boolean and name not in _NO_JOIN and not name.startswith('not_')


def _unwrapped(condition: ClauseElement) -> ClauseElement:
    """``condition`` without parentheses and a label, which leave its answer as it is."""
    while isinstance(condition, Grouping | Label):
        condition = cast('ClauseElement', condition.element)
    return condition


def _name(table: FromClause) -> str:
    """The table's name, with its schema; one SQLAlchemy names only in the statement has none yet."""
    name = str(getattr(table, 'fullname', None) or getattr(table, 'name', '%('))
    return 'an unnamed subquery or alias' if name.startswith('%(') else name
