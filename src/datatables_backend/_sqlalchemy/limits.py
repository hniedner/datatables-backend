"""Whether the app's SQL conditions limit the table's own rows (PRD-F31): one that reads another table, which no
condition joins to the source, is paired with every row of that table and limits nothing."""

from __future__ import annotations

from collections.abc import Iterable
from collections.abc import Iterator
from itertools import chain
from typing import cast

from sqlalchemy import ColumnClause
from sqlalchemy import FromClause
from sqlalchemy import Join
from sqlalchemy import Lateral
from sqlalchemy import ScalarSelect
from sqlalchemy import SelectBase
from sqlalchemy import SQLColumnExpression
from sqlalchemy import TableValuedAlias
from sqlalchemy import TextClause
from sqlalchemy.sql import operators
from sqlalchemy.sql.elements import BooleanClauseList
from sqlalchemy.sql.elements import ClauseElement
from sqlalchemy.sql.elements import Grouping
from sqlalchemy.sql.elements import UnaryExpression
from sqlalchemy.sql.functions import FunctionElement
from sqlalchemy.sql.visitors import iterate

from ..protocol import SchemaError

type _Condition = SQLColumnExpression[bool] | SQLColumnExpression[object] | TextClause
#: The tables one condition reads together, which it joins
type _Link = frozenset[FromClause]

#: The comparisons that hold for all rows but a few, so they pair rows and join none
_UNEQUAL = (operators.ne, operators.is_not, operators.is_distinct_from)


def check_limits(
    sources: tuple[FromClause, ...], conditions: tuple[_Condition | None, ...], argument: str, *beside: _Condition
) -> None:
    """Raise ``SchemaError`` for the app's ``argument`` where one of ``conditions``, which apply together, or an
    expression ``beside`` them reads a table that is none of ``sources`` and that no condition joins to them. What a
    subquery reads is its own, and ``text()`` cannot be read."""
    given = [_element(condition) for condition in conditions if condition is not None]
    read = dict.fromkeys(chain.from_iterable(map(_tables, (*given, *map(_element, beside)))))
    links = [*chain.from_iterable(map(_links, given)), *map(_lateral, read)]
    if apart := _apart(_others(read, sources), links):
        names = ', '.join(map(_name, apart))
        raise SchemaError(
            f'{argument} reads {names}, which is not the source of this table and which no condition joins to it. The '
            f'database would pair each row of the table with every row of {names}, so rows the condition is to leave '
            "out are shown, or rows repeat. Use the columns of the source itself (of a subquery, the subquery's: "
            'rows.c.tenant), or read the other table in a subquery, such as exists() or in_(select(...)).'
        )


def _others(read: Iterable[FromClause], sources: tuple[FromClause, ...]) -> list[FromClause]:
    """Those of the tables ``read`` that are not the table's own."""
    own = set(chain.from_iterable(map(_sides, sources)))
    return [table for table in read if table not in own]


def _apart(others: list[FromClause], links: list[_Link]) -> list[FromClause]:
    """Those of ``others`` that no link joins to a source, directly or through another joined one."""
    apart = [table for table in others if not _joined(table, others, links)]
    return apart if len(apart) == len(others) else _apart(apart, links)


def _joined(table: FromClause, others: list[FromClause], links: list[_Link]) -> bool:
    """Whether a link holds ``table`` and one that is not, or no longer, among ``others``."""
    return any(table in link and link.difference(others) for link in links)


def _element(expression: object) -> ClauseElement:
    """``expression`` as SQLAlchemy's own element: a mapped attribute stands for its column."""
    written = getattr(expression, '__clause_element__', None)
    return cast('ClauseElement', expression if written is None else written())


def _sides(source: FromClause) -> Iterator[FromClause]:
    """``source``, and of a join each table in it."""
    yield source
    if isinstance(source, Join):
        yield from _sides(source.left)
        yield from _sides(source.right)


def _tables(element: ClauseElement) -> Iterator[FromClause]:
    """The tables whose columns ``element`` reads outside its subqueries."""
    if (table := _table(element)) is not None:
        yield table
    elif not isinstance(element, SelectBase | ScalarSelect):
        for child in element.get_children():
            yield from _tables(child)


def _table(element: ClauseElement) -> FromClause | None:
    """The table of a column, and a table itself; a function is a table to SQLAlchemy, but here a value."""
    if isinstance(element, ColumnClause):
        return element.table
    return element if isinstance(element, FromClause) and not isinstance(element, FunctionElement) else None


def _lateral(table: FromClause) -> _Link:
    """``table`` with those it is computed from for each of their rows, as a function's rows and a ``lateral()`` are."""
    inside = iterate(table.element) if isinstance(table, Lateral | TableValuedAlias) else ()
    return frozenset((table, *(read for each in inside for read in _tables(cast('ClauseElement', each)))))


def _links(condition: ClauseElement) -> set[_Link]:
    """The tables that ``condition`` joins. A ``not_()`` and an inequality join none, as rows pass that match in no
    way."""
    if isinstance(condition, Grouping):
        return _links(cast('ClauseElement', condition.element))
    if isinstance(condition, BooleanClauseList):
        return _links_of_all(condition)
    unequal = getattr(condition, 'operator', None) in _UNEQUAL
    return set() if unequal or isinstance(condition, UnaryExpression) else {frozenset(_tables(condition))}


def _links_of_all(conditions: BooleanClauseList) -> set[_Link]:
    """What any part of an ``and_()`` joins, and what every part of an ``or_()`` does."""
    first, *rest = (_links(part) for part in conditions.clauses)
    return first.union(*rest) if conditions.operator is operators.and_ else first.intersection(*rest)


def _name(table: FromClause) -> str:
    """The table's name; one SQLAlchemy names only in the statement has none yet."""
    name = str(getattr(table, 'name', '%('))
    return 'an unnamed subquery or alias' if name.startswith('%(') else name
