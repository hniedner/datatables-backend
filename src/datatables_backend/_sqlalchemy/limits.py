"""Whether the app's SQL conditions limit the table's own rows (PRD-F31). One that reads another table, which nothing
joins to the source, is paired with every row of that table and limits nothing.

Another table is joined only by a condition that must hold and is one comparison (``_JOINING``), each side of which
reads exactly one table, a different one on each side: the source or one already joined, and the other. Beside it, an
``or_()`` joins what each of its parts does, and a table function's rows are joined to what its arguments read. Every
other way of naming a table outside the source is refused; a subquery is the way out.

The check is for the mistake an app makes by accident. A comparison that holds for every pair of rows passes."""

from __future__ import annotations

from collections.abc import Callable
from collections.abc import Hashable
from collections.abc import Iterable
from collections.abc import Iterator
from collections.abc import Mapping
from itertools import chain
from itertools import filterfalse
from itertools import permutations
from typing import TYPE_CHECKING
from typing import cast

from sqlalchemy import BinaryExpression
from sqlalchemy import Boolean
from sqlalchemy import ColumnClause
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
from sqlalchemy import TypeDecorator
from sqlalchemy import UnaryExpression
from sqlalchemy.sql import operators
from sqlalchemy.sql.elements import BooleanClauseList
from sqlalchemy.sql.elements import ClauseElement
from sqlalchemy.sql.elements import Grouping
from sqlalchemy.sql.functions import FunctionElement
from sqlalchemy.sql.selectable import FromGrouping
from sqlalchemy.sql.visitors import iterate
from sqlalchemy.types import NullType
from sqlalchemy.types import TypeEngine

from ..protocol import SchemaError
from .open_text import conditions_read
from .open_text import is_of_the_app
from .open_text import is_text
from .open_text import parts_of
from .open_text import refuse_open_text
from .open_text import text_of
from .open_text import written_alone
from .stored import impl_of

if TYPE_CHECKING:
    from sqlalchemy.engine import Dialect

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
UNNAMED = 'an unnamed subquery or alias'
#: What a message adds to a table named as the source is, as one made from another ``MetaData``
_ANOTHER = (
    ' (another table object of that name than the source; .params() copies a subquery, so give a value of a limit by '
    'bindparam(name, value) or write the value itself)'
)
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
            no conditions, or is a value and no condition, True or an ``and_()`` of no conditions.
    """
    if _is_a_bool_or_none(limit, argument):
        return own
    condition = _condition(limit, argument, own)
    read = frozenset(chain(_tables(condition), *(_tables(_element(each, argument)) for each in beside)))
    _refuse_one_of_none((condition, *(read - own)), argument)
    _refuse_not_of_nothing(condition, argument)
    refuse_open_text(condition, argument, own)
    apart = _apart(read - own, [*_links(condition), *map(_called, read)])
    if apart:
        raise SchemaError(_told(apart, own, argument))
    return own | read


def joined_by(limits: Iterable[ClauseElement], source: FromClause) -> frozenset[FromClause]:
    """The tables that ``limits`` join to ``source``."""
    return frozenset(chain.from_iterable(map(_tables, limits))) - own_tables(source)


def refuse_a_table_tied(given: Mapping[str, object], source: FromClause, dialect: Dialect) -> None:
    """Raise ``SchemaError`` where one of the limits ``given`` joins a table to ``source`` and a subquery of another
    reads that table: SQLAlchemy ties the subquery to the joined row, so a ``not_in()`` or a ``~exists()`` there looks
    at that row alone and hides less than it does without the first. What a construct of the app's reads is not seen, so
    any subquery in one is taken for one of that table."""
    for (joins, one), (reads, other) in permutations(given.items(), 2):
        if tied := _tied(plain_element(one), plain_element(other), source, dialect):
            raise SchemaError(_told_tied(joins, reads, ', '.join(sorted(map(name_of, tied)))))


def _tied(joins: object, reads: object, source: FromClause, dialect: Dialect) -> frozenset[FromClause]:
    if not isinstance(joins, ClauseElement) or not isinstance(reads, ClauseElement):  # None or a bool
        return frozenset()
    joined = joined_by((joins,), source) - joined_by((reads,), source)
    return joined if joined and _hides_a_subquery(reads, dialect) else joined.intersection(_read_inside(reads))


def _hides_a_subquery(limit: ClauseElement, dialect: Dialect) -> bool:
    """Whether a construct of the app's in ``limit`` writes one, or may: some are written only inside a statement."""
    own = filter(is_of_the_app, cast('Iterable[ClauseElement]', iterate(limit)))
    written = (written_alone(each, dialect).lower() for each in own)
    return any(not said or 'select' in said for said in written)


def _read_inside(limit: ClauseElement) -> Iterator[FromClause]:
    """The tables that the subqueries of ``limit`` select from."""
    selects = (cast('Select[tuple[object]]', each) for each in iterate(limit) if isinstance(each, Select))
    return chain.from_iterable(map(own_tables, chain.from_iterable(each.get_final_froms() for each in selects)))


def _told_tied(joins: str, reads: str, named: str) -> str:
    return (
        f'{joins} joins {named} to the source, and a subquery of {reads} reads the same table, which SQLAlchemy then '
        f'ties to the one joined row: rows that {reads} is to leave out would be shown. Read an alias of the table in '
        'the subquery, as in other = shares.alias(), or join none: key.in_(select(...)). The '
        'library cannot see what a subquery in a construct of your own reads, so join none beside one.'
    )


def _is_a_bool_or_none(limit: object, argument: str) -> bool:
    if limit is True:
        raise _shows_all(argument, 'is True')
    return limit is None or limit is False


def _told(apart: frozenset[FromClause], own: frozenset[FromClause], argument: str) -> str:
    """The message of a limit that reads tables ``apart``."""
    names = ', '.join(sorted(name_of(table) + _hint(table, own) for table in apart))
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
    made = sorted(name_of(each) for each in own if _shows(each, table))
    if made:
        return f" (which the source is made from: for the source's own rows use the columns of {' or '.join(made)})"
    if isinstance(table, Lateral):
        return _LATERAL
    return _ANOTHER * (name_of(table) in set(map(name_of, own)) - {UNNAMED})


def _shows(source: FromClause, table: FromClause) -> bool:
    """Whether a column of ``source`` is one of ``table``, through any number of aliases and subqueries. A
    join shows only its sides' columns, and each side stands beside it."""
    columns = chain.from_iterable(column.proxy_set for column in source.c)
    return not isinstance(source, Join) and any(getattr(column, 'table', None) is table for column in columns)


def _element(expression: object, argument: str) -> ClauseElement:
    """``expression`` as SQLAlchemy's own element: a mapped attribute stands for its column."""
    element = plain_element(expression)
    if isinstance(element, SQLColumnExpression | TextClause):
        return cast('ClauseElement', element)
    raise _no_condition(expression, argument)


def plain_element(expression: object) -> object:
    """``expression``, a mapped attribute as its column."""
    while not isinstance(expression, ClauseElement) and hasattr(expression, '__clause_element__'):
        expression = cast('Callable[[], object]', getattr(expression, '__clause_element__', None))()
    return expression


def _condition(limit: object, argument: str, own: frozenset[FromClause]) -> ClauseElement:
    """``limit`` as an element, and no subquery's value: a ``select()`` of keys that no ``in_()`` holds."""
    element = _element(limit, argument)
    if isinstance(element, ScalarSelect) and not isinstance(cast('ScalarSelect[object]', element).type, Boolean):
        raise _no_condition(limit, argument)
    condition = cast('ClauseElement', cast('object', element))
    _refuse_a_bare_value(condition, argument, own)
    return condition


#: The operators of a number that may stand for a condition, a flag among its bits
_BITS = frozenset((operators.bitwise_and_op, operators.bitwise_or_op, operators.bitwise_xor_op))
_NEGATIONS = frozenset((operators.inv, operators.is_false))
#: What takes a condition and gives another: ``not_()``, and SQLAlchemy's reading of a value as one
_OF_A_CONDITION = _NEGATIONS | {operators.is_true}


def _refuse_a_bare_value(limit: ClauseElement, argument: str, own: frozenset[FromClause]) -> None:
    """Raise ``SchemaError`` for a value where a condition stands, in the limit or in a subquery of it: one of a type
    known to be no boolean, a comparison somebody left out, for which SQLite, DuckDB and MySQL show every row whose
    value is not 0; or a limit that a bound ``True`` makes hold for every row."""
    _refuse_every_row(limit, argument)
    for part in filterfalse(_may_be_a_flag, _all_conditions(limit, own)):
        kind = impl_of(cast('TypeEngine[object]', getattr(part, 'type', _UNKNOWN)))
        if not isinstance(kind, Boolean | NullType):
            raise SchemaError(
                f'{argument} is or holds a value of type {type(kind).__name__} in place of a condition: a database may '
                'show every row whose value is not 0. Compare it with what it must be, as in people.c.tenant == 7, '
                'and a number that stands for true or false with 1, or with 0 in place of a not_().'
            )


def _refuse_every_row(limit: ClauseElement, argument: str) -> None:
    if is_text(limit) and not text_of(limit).strip():
        raise _shows_all(argument, 'is SQL text without a condition')
    if _always_holds(limit):
        raise _shows_all(argument, 'is or holds a bound True')


def _always_holds(limit: ClauseElement) -> bool:
    """Whether a bound ``True`` alone decides ``limit``: itself, one part of an ``or_()`` or all of an ``and_()``."""
    held = tuple(_joined_in(limit) or ())
    if not held:
        return _is_a_bound_true(limit)
    operator = getattr(limit, 'operator', None)
    decides = any if operator is operators.or_ else all
    return operator not in _NEGATIONS and decides(map(_always_holds, held))


def _is_a_bound_true(limit: ClauseElement) -> bool:
    """Whether ``limit`` is a value SQLAlchemy sends as true: ``True``, and a 1 whose type is a ``Boolean``."""
    value: object = getattr(limit, 'value', None)
    if value is True:
        return True
    return _is_boolean(getattr(limit, 'type', None)) and isinstance(value, Hashable) and bool(value == 1)


def _is_boolean(kind: object) -> bool:
    while isinstance(kind, TypeDecorator):
        kind = cast('object', kind.impl_instance)
    return isinstance(kind, Boolean)


#: The type of what SQLAlchemy knows none of, such as SQL text
_UNKNOWN = NullType()


def _may_be_a_flag(part: ClauseElement) -> bool:
    """Whether ``part`` is one of bits, or an operator of the app's, which has the type of its left side."""
    operator = cast('object', getattr(part, 'operator', None))
    return isinstance(operator, operators.custom_op) or operator in _BITS


def _all_conditions(limit: ClauseElement, own: frozenset[FromClause]) -> Iterator[ClauseElement]:
    selects = (cast('Select[tuple[object]]', each) for each in parts_of(limit, own) if isinstance(each, Select))
    read = chain.from_iterable(chain.from_iterable(map(conditions_read, selects)))
    return chain.from_iterable(map(_conditions, chain((limit,), read)))


def _conditions(limit: ClauseElement) -> Iterator[ClauseElement]:
    """The conditions that ``limit`` is made of by any ``and_()``, ``or_()`` and ``not_()``, or ``limit`` itself."""
    held = _joined_in(limit)
    if held is None:
        yield limit
    else:
        yield from chain.from_iterable(map(_conditions, held))


def _joined_in(limit: ClauseElement) -> Iterable[ClauseElement] | None:
    if isinstance(limit, BooleanClauseList):
        return cast('Iterable[ClauseElement]', limit.clauses)
    if isinstance(limit, Grouping | Label) or (
        isinstance(limit, UnaryExpression) and limit.operator in _OF_A_CONDITION
    ):
        return (cast('ClauseElement', limit.element),)
    return None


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


def _shows_all(argument: str, what: str) -> SchemaError:
    return SchemaError(
        f'{argument} {what}, so every row would be shown. Pass None for a user who may see every row, as in '
        'None if user.is_admin else people.c.tenant == user.tenant, and false() for one who may see none.'
    )


def _refuse_not_of_nothing(limit: ClauseElement, argument: str) -> None:
    """Raise ``SchemaError`` for an ``and_()`` of no conditions, which SQLAlchemy leaves out, and for a ``not_()``
    around one, which it writes as a syntax error."""
    if _is_nothing(limit):
        raise _shows_all(argument, 'is an and_() of no conditions')
    if any(isinstance(each, UnaryExpression) and _is_nothing(each.element) for each in iterate(limit)):
        raise SchemaError(
            f'{argument} holds a not_() around an and_() of no conditions. None is the way to pass no limit.'
        )


def _is_nothing(element: object) -> bool:
    return isinstance(element, BooleanClauseList) and not element.clauses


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


def name_of(table: FromClause) -> str:
    """The table's name, with its schema; one SQLAlchemy names only in the statement has none yet."""
    name = str(getattr(table, 'fullname', None) or getattr(table, 'name', '%('))
    return UNNAMED if name.startswith('%(') else name
