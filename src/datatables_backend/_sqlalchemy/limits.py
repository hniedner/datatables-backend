"""Whether the app's SQL conditions limit the table's own rows (PRD-F31): one that reads another table, which no
condition joins to the source, is paired with every row of that table and limits nothing.

What joins two tables is told by what is known to: a condition of a shape not named here joins none, so the mistake is
refused rather than passed on."""

from __future__ import annotations

from collections.abc import Iterable
from collections.abc import Iterator
from itertools import chain
from typing import cast

from sqlalchemy import BinaryExpression
from sqlalchemy import Boolean
from sqlalchemy import Case
from sqlalchemy import Cast
from sqlalchemy import ColumnClause
from sqlalchemy import FromClause
from sqlalchemy import Join
from sqlalchemy import Label
from sqlalchemy import Lateral
from sqlalchemy import ScalarSelect
from sqlalchemy import SelectBase
from sqlalchemy import SQLColumnExpression
from sqlalchemy import TableValuedAlias
from sqlalchemy import TextClause
from sqlalchemy import TypeCoerce
from sqlalchemy.sql import operators
from sqlalchemy.sql.elements import BooleanClauseList
from sqlalchemy.sql.elements import ClauseElement
from sqlalchemy.sql.elements import Grouping
from sqlalchemy.sql.elements import UnaryExpression
from sqlalchemy.sql.functions import FunctionElement
from sqlalchemy.sql.selectable import FromGrouping
from sqlalchemy.sql.visitors import iterate

from ..protocol import SchemaError

type _Condition = SQLColumnExpression[bool] | SQLColumnExpression[object] | TextClause
#: The tables one condition reads together, which it joins
type _Link = frozenset[FromClause]

#: The comparisons that hold for few pairs of rows, so they join the tables they read. Any other, a negated one above
#: all (``!=``, ``NOT IN``), holds for most pairs
_JOINING = frozenset(
    (
        operators.eq,
        operators.is_,
        operators.is_not_distinct_from,
        operators.lt,
        operators.le,
        operators.gt,
        operators.ge,
        operators.between_op,
        operators.in_op,
        operators.like_op,
        operators.ilike_op,
        operators.startswith_op,
        operators.endswith_op,
        operators.contains_op,
        operators.regexp_match_op,
        operators.match_op,
    )
)

#: The functions that answer one of their arguments, so a condition on one may hold by a table's own value alone
_CHOOSING = frozenset(('coalesce', 'ifnull', 'isnull', 'nvl', 'nvl2', 'iif', 'if', 'decode', 'greatest', 'least'))


def check_limits(
    sources: tuple[FromClause, ...], conditions: tuple[_Condition | None, ...], argument: str, *beside: _Condition
) -> None:
    """Raise ``SchemaError`` for the app's ``argument`` where one of ``conditions``, which apply together, or an
    expression ``beside`` them reads a table that is none of ``sources`` and that no condition joins to them, or where
    one is an ``or_()`` of nothing. What a subquery reads is its own, and ``text()`` cannot be read."""
    given = list(_elements(conditions))
    _refuse_one_of_none(given, argument)
    read = dict.fromkeys(chain.from_iterable(map(_tables, (*given, *_elements(beside)))))
    own = frozenset(chain.from_iterable(map(_sides, sources)))
    links = [*chain.from_iterable(map(_links, given)), *(_lateral(table) & (own | read.keys()) for table in read)]
    if apart := _apart([table for table in read if table not in own], links):
        names = ', '.join(map(_name, apart))
        raise SchemaError(
            f'{argument} reads {names}, which is not the source of this table and which no condition joins to it. The '
            f'database would pair each row of the table with every row of {names}, so rows the condition is to leave '
            "out are shown, or rows repeat. Use the columns of the source itself (of a subquery, the subquery's: "
            'rows.c.tenant), or read the other table in a subquery tied to the source: key.in_(select(...)), an '
            "exists() whose where() compares its column with the source's, or a scalar_subquery() for one value."
        )


def _refuse_one_of_none(conditions: list[ClauseElement], argument: str) -> None:
    if any(map(_one_of_none, conditions)):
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


def _apart(others: list[FromClause], links: list[_Link]) -> list[FromClause]:
    """Those of ``others`` that no link joins to a source, directly or through another joined one."""
    apart = [table for table in others if not _joined(table, others, links)]
    return apart if len(apart) == len(others) else _apart(apart, links)


def _joined(table: FromClause, others: list[FromClause], links: list[_Link]) -> bool:
    """Whether a link holds ``table`` and one that is not, or no longer, among ``others``."""
    return any(table in link and link.difference(others) for link in links)


def _elements(expressions: Iterable[object]) -> Iterator[ClauseElement]:
    """``expressions`` as SQLAlchemy's own elements: a mapped attribute stands for its column. What is no expression
    (None, a bool, an app's mistake) is left to SQLAlchemy."""
    for expression in expressions:
        written = getattr(expression, '__clause_element__', None)
        element = expression if written is None else cast('object', written())
        if isinstance(element, ClauseElement):
            yield element


def _sides(source: FromClause) -> Iterator[FromClause]:
    """``source``, and of a join each table in it."""
    if isinstance(source, FromGrouping):  # a join inside a join
        source = source.element
    yield source
    if isinstance(source, Join):
        yield from _sides(source.left)
        yield from _sides(source.right)


def _tables(element: ClauseElement) -> Iterator[FromClause]:
    """The tables whose columns ``element`` reads outside its subqueries."""
    if (table := _table(element)) is not None:
        yield table
    for child in _parts(element):
        yield from _tables(child)


def _table(element: ClauseElement) -> FromClause | None:
    """The table of a column, and a table itself; a function is a table to SQLAlchemy, but here a value."""
    if isinstance(element, ColumnClause):
        return element.table
    return element if isinstance(element, FromClause) and not isinstance(element, FunctionElement) else None


def _parts(element: ClauseElement) -> Iterable[ClauseElement]:
    """What ``element`` is made of; none for a column, a table and a subquery."""
    whole = _table(element) is not None or isinstance(element, SelectBase | ScalarSelect)
    return () if whole else element.get_children()


def _lateral(table: FromClause) -> _Link:
    """``table`` with those it is computed from for each of their rows, as a function's rows and a ``lateral()`` are."""
    if isinstance(table, Lateral):
        inside = [cast('ClauseElement', each) for each in iterate(table.element)]
    else:
        inside = [table.element] if isinstance(table, TableValuedAlias) else []
    return frozenset((table, *chain.from_iterable(map(_tables, inside))))


def _links(condition: ClauseElement) -> set[_Link]:
    """The tables that ``condition`` joins: those it reads together, where it compares them (``_JOINING``) or a function
    takes them, and no part of it holds by one of them alone (``_chooses``)."""
    condition = _unwrapped(condition)
    if isinstance(condition, BooleanClauseList):
        return _links_of_all(condition)
    return {frozenset(_tables(condition))} if _joins(condition) and not _holds_alone(condition) else set()


def _holds_alone(condition: ClauseElement) -> bool:
    """Whether one of the tables ``condition`` reads may satisfy it alone."""
    chosen = _in_mixed_list(condition) or _is_function_that_chooses(condition)
    return chosen or any(map(_chooses, _parts(condition)))


def _links_of_all(conditions: BooleanClauseList) -> set[_Link]:
    """What any part of an ``and_()`` joins, and what every part of an ``or_()`` does."""
    parts = [_links(part) for part in conditions.clauses] or [set[_Link]()]
    return parts[0].union(*parts) if conditions.operator is operators.and_ else parts[0].intersection(*parts)


def _unwrapped(condition: ClauseElement) -> ClauseElement:
    """``condition`` without what leaves its answer as it is: parentheses, a label, a type, and the test for true that
    ``and_()`` writes around one that is no comparison."""
    if isinstance(condition, Cast | TypeCoerce):
        return _unwrapped(cast('Cast[object]', condition).clause)
    if isinstance(condition, Grouping | Label) or _operator(condition) is operators.is_true:
        return _unwrapped(cast('Label[object]', condition).element)
    return condition


def _joins(condition: object) -> bool:
    """Whether ``condition`` is a function's answer or a comparison of a kind that joins what it compares."""
    if isinstance(condition, BinaryExpression):
        operator = _operator(cast('ClauseElement', condition))
        return operator in _JOINING or isinstance(operator, operators.custom_op)
    return isinstance(condition, FunctionElement)


def _in_mixed_list(condition: ClauseElement) -> bool:
    """Whether ``condition`` is an ``in_()`` over the columns of several tables: one of them alone may satisfy it."""
    return _operator(condition) is operators.in_op and _of_several(cast('BinaryExpression[object]', condition).right)


def _chooses(element: ClauseElement) -> bool:
    """Whether a part of ``element`` may be decided by one of several tables it reads: an ``or_()``, a negation, a
    ``case()``, a function that answers one of its arguments, or a condition whose answer is compared again."""
    return (_is_choice(element) and _of_several(element)) or any(map(_chooses, _parts(element)))


def _is_choice(element: object) -> bool:
    if isinstance(element, BinaryExpression):
        return isinstance(cast('object', element.type), Boolean)
    return isinstance(element, BooleanClauseList | UnaryExpression | Case) or _is_function_that_chooses(element)


def _is_function_that_chooses(element: object) -> bool:
    name = getattr(cast('object', element), 'name', None) if isinstance(element, FunctionElement) else None
    return str(cast('object', name)).lower() in _CHOOSING


def _operator(condition: ClauseElement) -> object:
    return cast('object', getattr(condition, 'operator', None))


def _of_several(element: ClauseElement) -> bool:
    return len(set(_tables(element))) > 1


def _name(table: FromClause) -> str:
    """The table's name, with its schema; one SQLAlchemy names only in the statement has none yet."""
    name = str(getattr(table, 'fullname', None) or getattr(table, 'name', '%('))
    return 'an unnamed subquery or alias' if name.startswith('%(') else name
