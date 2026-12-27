"""The last and the first day of Python in a limit through asyncpg (PRD-F31).

asyncpg sends ``date.max`` and ``datetime.max`` as PostgreSQL's ``infinity`` and ``date.min`` and ``datetime.min`` as
``-infinity``. A row that holds the plain day 9999-12-31 is not the same as one that holds ``infinity``, so ``until !=
date.max`` shows rows it is to hide, and asyncpg reads both as one day. So a limit that holds such a day is refused,
wherever it stands. Only a comparison of one of the shapes of ``_is_safe`` is cut out first, as a whole: it is as true
for the one kind of row as for the other, so it may stand anywhere. And one that can only miss rows, as ``until ==
date.max`` (``_only_misses``), passes with a WARNING where it is a part of ``base_filter`` or ``scope`` that nothing
negates: it works where asyncpg stored the rows, and never shows one that it is to hide.

What it cannot see: a day the database makes (``make_date(9999, 12, 31)``), one in a view or a policy, one joined from
pieces of text, and an asyncpg codec of the app's own."""

from __future__ import annotations

from collections.abc import Iterable
from collections.abc import Iterator
from collections.abc import Mapping
from datetime import UTC
from datetime import date
from datetime import datetime
from functools import partial
from itertools import chain
import logging
from typing import TYPE_CHECKING
from typing import Protocol
from typing import TypeGuard
from typing import cast
from typing import runtime_checkable

from sqlalchemy import BinaryExpression
from sqlalchemy import BindParameter
from sqlalchemy import Column
from sqlalchemy import Date
from sqlalchemy import DateTime
from sqlalchemy import Select
from sqlalchemy import String
from sqlalchemy import Table
from sqlalchemy.sql import functions
from sqlalchemy.sql import operators
from sqlalchemy.sql.elements import BooleanClauseList
from sqlalchemy.sql.elements import ClauseElement
from sqlalchemy.sql.elements import ExpressionClauseList
from sqlalchemy.sql.elements import Grouping
from sqlalchemy.sql.elements import Label
from sqlalchemy.sql.selectable import AliasedReturnsRows
from sqlalchemy.sql.visitors import cloned_traverse

from ..protocol import SchemaError
from .compiled import compiled_once
from .last_day_text import day_named
from .last_day_text import day_written
from .open_text import class_of
from .open_text import is_text
from .open_text import own_operator
from .open_text import parts_of
from .sent import sent_as
from .shared_names import QUERY_TEXT
from .stored import defines
from .stored import stored_on

if TYPE_CHECKING:
    from sqlalchemy import ColumnElement
    from sqlalchemy.engine import Dialect
    from sqlalchemy.sql.cache_key import CacheKey
    from sqlalchemy.sql.compiler import SQLCompiler
    from sqlalchemy.types import TypeEngine

    from .declaration import Limit
    from .last_day_text import End

log = logging.getLogger('datatables_backend')

type _Bind = BindParameter[object]
#: What asyncpg is given for each value of a statement, by the value's key: one, or more where that is a list or a range
type _Values = Mapping[str, list[object]]

_WRITE: dict[End, str] = {
    'last': 'date(9999, 1, 1) for the last day: until < date(9999, 1, 1) for what has ended, >= for what is open',
    'first': 'date(2, 1, 1) for the first day: since < date(2, 1, 1) for what has no beginning, >= for the rest',
}


_ELSE: dict[End, str] = {
    'last': "In SQL text write '9999-01-01'. A text that is no day passes where a column of texts alone is compared "
    'with it.',
    'first': "In SQL text write '0002-01-01'. A text that is no day passes where a column of texts alone is compared "
    'with it.',
}


_MISSED = (
    'The limit compares with 9999-12-31 or 0001-01-01, which asyncpg sends as infinity: it leaves out the rows that '
    'hold the day itself. Compare with date(9999, 1, 1), >= for no end, or with date(2, 1, 1), < for no beginning.'
)


class Missed:
    """The WARNING of one table for its limits that can only miss rows, once for each argument."""

    def __init__(self, table: str) -> None:
        self._table: str = table
        self._told: set[str] = set()

    def tell(self, argument: str) -> None:
        if argument in self._told:
            return
        self._told.add(argument)
        log.warning(
            'datatables_limit_misses_the_last_day: the %s of the table over %s compares with 9999-12-31 or 0001-01-01, '
            'which asyncpg sends as infinity, and leaves out the rows that hold the day itself',
            argument,
            self._table,
            extra={'table': self._table, 'argument': argument, 'fix': _MISSED},
        )


def refuse_the_last_day(
    statements: Iterable[tuple[str, Select[int], Limit | None]],
    dialect: Dialect,
    missed: Missed,
) -> None:
    """Raise ``SchemaError`` where one of ``statements``, each with the name of the app's argument it holds, holds the
    last or the first day through asyncpg outside the shapes that are safe. The limit beside a statement is the
    ``base_filter`` or the ``scope`` that it is to be put under: what can only miss rows there passes, and ``missed``
    tells of it."""
    if dialect.driver != 'asyncpg':
        return
    for argument, statement, limit in statements:
        found = _unsure(statement, dialect) if limit is None else _shown_by(argument, statement, limit, dialect, missed)
        if found is not None:
            raise SchemaError(
                f'{argument} compares with the {found} day there is, which asyncpg sends as infinity and reads back '
                'as that day: the limit may show rows that it is to hide, by whether a row holds the day itself or '
                f'infinity. Write {_WRITE[found]}. That is right for both. {_ELSE[found]}'
            )


def _under(statement: Select[int], conditions: Iterable[Limit | ClauseElement]) -> Select[int]:
    return statement.where(*cast('Iterable[ColumnElement[bool]]', conditions))


def _shown_by(argument: str, statement: Select[int], limit: Limit, dialect: Dialect, missed: Missed) -> End | None:
    """The end of time that ``limit``, put under ``statement``, may show too many rows by. What can only miss rows is
    left out, and told of by ``missed``."""
    limited = _under(statement, [limit])
    found = _unsure(limited, dialect)
    if found is None:
        return None
    held = cast('ClauseElement', limited.whereclause)  # a hybrid property's comparison, where the limit is the property
    found = _unsure(_under(statement, _parts_that_show(held, dialect)), dialect)
    if found is None:
        missed.tell(argument)
    return found


def _unsure(statement: ClauseElement, dialect: Dialect) -> End | None:
    """The end of time that ``statement`` holds, in its text or outside the safe shapes, None for none."""
    compiled, key = compiled_once(statement, dialect)
    written = day_written(str(compiled))
    if written is not None:
        return written
    # The values alone first, as nearly no limit holds such a day and the rest costs more
    held = _first_end(_values_of(cast('SQLCompiler', compiled), key), dialect)
    return None if held is None else _outside_the_shapes(statement, held, dialect)


def _outside_the_shapes(statement: ClauseElement, held: End, dialect: Dialect) -> End | None:
    """The end of time that is left in ``statement`` once each comparison of a safe shape is cut out of a copy of it;
    ``held``, which it holds, where that cannot be told: a construct of the app's writes its parts as it likes, and of
    some statements, as of one with ``with_loader_criteria()``, SQLAlchemy makes no copy."""
    if any(map(_is_written_by_the_app, parts_of(statement, frozenset()))):
        return held
    try:
        given = _given_in(statement, dialect)
        rest = cloned_traverse(statement, {'maintain_key': True}, {'binary': partial(_cut, given, dialect)})
        return _first_end(_values_sent(rest, dialect), dialect)
    except Exception:
        return held


def _is_written_by_the_app(element: ClauseElement) -> bool:
    """Whether SQL of the app's (``@compiles``) stands for ``element``. SQLAlchemy writes any other class whole, as the
    ``select()`` of SQLModel."""
    return hasattr(class_of(element), '_compiler_dispatcher')


def _cut(given: _Values, dialect: Dialect, copied: BinaryExpression[object]) -> None:
    """Make ``column = column`` of a comparison that is safe. The column stays, as a join may start from its table; and
    it is no ``true()``, beside which an ``or_()`` drops its other parts."""
    if _is_safe(copied, given, dialect):
        sides = (_bare(copied.left), _bare(copied.right))
        column = next(filter(_is_a_column, chain.from_iterable((side, *_taken_by(side)) for side in sides)))
        copied.left, copied.operator, copied.right = column, operators.eq, column


# -- what can only miss rows ---


_JOINS = (operators.and_, operators.or_)


def _parts_that_show(limit: ClauseElement, dialect: Dialect) -> list[ClauseElement]:
    """The parts of ``limit`` that are left once those are taken out that can only miss rows (``_only_misses``): all of
    it where a part holds SQL of the app's, which may open what another closes, or where a part cannot be read."""
    if any(map(_holds_sql_of_the_app, parts_of(limit, frozenset()))):
        return [limit]
    try:
        given = _given_in(limit, dialect)
        return [part for part in _joined_by(limit) if not _only_misses(part, given, dialect)]
    except Exception:
        return [limit]


def _holds_sql_of_the_app(part: ClauseElement) -> bool:
    """Whether ``part`` may hold a word of SQL that the app wrote, an operator of its own (``.op()``) too."""
    return is_text(part) or _is_written_by_the_app(part) or any(map(str.isalpha, own_operator(part) or ''))


def _joined_by(limit: object) -> Iterator[ClauseElement]:
    """The conditions that ``limit`` joins by AND and OR alone, so that a row which one of them misses can be missed by
    ``limit`` and never shown. Nothing under a NOT, a CASE or a subquery."""
    held = _bare(limit)
    while isinstance(held, Label):  # a mapped class's own name for the condition
        held = _bare(cast('object', held.element))
    if class_of(held) is BooleanClauseList and getattr(held, 'operator', None) in _JOINS:
        yield from chain.from_iterable(
            map(_joined_by, cast('Iterable[object]', cast('BooleanClauseList', held).clauses))
        )
    else:
        yield cast('ClauseElement', held)


def _only_misses(part: object, given: _Values, dialect: Dialect) -> bool:
    """Whether ``part`` is ``column == day``, ``column.in_([day, ...])``, ``column >= last`` or ``column <= first``:
    asyncpg sends the day as infinity, which no row of the day itself equals or passes."""
    if not isinstance(part, BinaryExpression):
        return False
    comparison = cast('BinaryExpression[object]', part)
    left, right, operator = _bare(comparison.left), _bare(comparison.right), cast('object', comparison.operator)
    if operator is operators.in_op:
        return _are_days_beside(left, right, given, dialect)
    turned = _TURNED.get(operator)
    return _misses(left, operator, right, given, dialect) or _misses(right, turned, left, given, dialect)


#: The comparisons that miss the rows of the day itself, by the end on their right
_MISSING: dict[End, tuple[object, ...]] = {
    'last': (operators.eq, operators.ge),
    'first': (operators.eq, operators.le),
}


def _misses(column: object, operator: object, value: object, given: _Values, dialect: Dialect) -> bool:
    end = _end_beside(column, value, given, dialect)
    return end is not None and operator in _MISSING[end]


def _are_days_beside(column: object, element: object, given: _Values, dialect: Dialect) -> bool:
    """Whether ``element`` is a list of values that ``column`` holds as they are: days beside days, moments beside
    moments."""
    values = _values_as_sent(element, given)
    if not (values and _is_a_column(column)):
        return False
    kept, sent = _stored_by(column, element, dialect)
    return all(value is None or _holds_both(kept, sent, value) for value in values)  # nothing equals a None


# -- the values ---


def _values_sent(statement: ClauseElement, dialect: Dialect) -> Iterator[tuple[_Bind, object]]:
    """Each value that ``statement`` sends, compiled anew, as a value of a relationship has another key each time; the
    text of a query is the user's."""
    compiled = cast('SQLCompiler', statement.compile(dialect=dialect))
    values = cast('Mapping[str, object]', compiled.construct_params({QUERY_TEXT: None}, escape_names=False))
    return ((bind, values[name]) for bind, name in cast('Mapping[_Bind, str]', compiled.bind_names).items())


def _given_in(statement: ClauseElement, dialect: Dialect) -> _Values:
    return {bind.key: list(_as_given(bind, value, dialect)) for bind, value in _values_sent(statement, dialect)}


def _values_of(compiled: SQLCompiler, key: CacheKey | None) -> Iterator[tuple[_Bind, object]]:
    """Each value of this request: those of ``key``, and of ``compiled`` those that no key holds, as of a relationship's
    own condition: it may be kept from another request, whose values, and whose functions, are not asked again."""
    params = cast('Mapping[str, object]', getattr(key, 'params', None) or {})  # SQLAlchemy 2.1's of ``.params()``
    binds = chain(_values_without_a_key(compiled), _values_in(key))
    return ((bind, params.get(bind.key, cast('object', bind.effective_value))) for bind in binds)


def _values_without_a_key(compiled: SQLCompiler) -> Iterator[_Bind]:
    kept = frozenset(bind.key for bind in _values_in(compiled.cache_key))
    return (bind for bind in cast('Iterable[_Bind]', compiled.bind_names) if bind.key not in kept)


def _values_in(key: CacheKey | None) -> Iterable[_Bind]:
    return () if key is None else key.bindparams


def _first_end(values: Iterable[tuple[_Bind, object]], dialect: Dialect) -> End | None:
    return next(chain.from_iterable(_ends_of(_as_given(*each, dialect)) for each in values), None)


def _as_given(bind: _Bind, value: object, dialect: Dialect) -> Iterator[object]:
    try:
        return _items(sent_as(bind, value, dialect))
    except Exception:  # what the type does not take, which SQLAlchemy raises for as it sends it
        return _items(value)


@runtime_checkable
class _SizedIterable(Protocol):
    def __len__(self) -> int: ...
    def __iter__(self) -> Iterator[object]: ...


#: How deep an array of arrays or a composite in one is read: PostgreSQL's arrays have at most 6 dimensions
_DEEPEST = 8


def _items(value: object, depth: int = _DEEPEST) -> Iterator[object]:
    """``value``, or what an array, a composite or a range holds. No deeper than ``depth``, as a value may hold itself:
    a member of an ``enum.IntFlag`` does."""
    held = _held_in(value) if depth else None
    if held is None:
        yield value
    else:
        yield from chain.from_iterable(_items(each, depth - 1) for each in held)


def _held_in(value: object) -> Iterable[object] | None:
    """What ``value`` holds, None for one value: asyncpg takes any sized iterable for an array, and a mapping for a
    composite."""
    if isinstance(value, str | bytes | bytearray | memoryview):
        return None
    if isinstance(value, _SizedIterable):
        return cast('Mapping[object, object]', value).values() if isinstance(value, Mapping) else value
    return _bounds_of(value)


def _bounds_of(value: object) -> list[object] | None:
    """The ends of a range, None for another value and for a range without an end."""
    bounds = [cast('object', getattr(value, name, None)) for name in ('lower', 'upper')]
    return bounds if any(bound is not None for bound in bounds) else None


def _ends_of(values: Iterable[object]) -> Iterator[End]:
    """The ends of time that ``values`` fall on, as they are written or in UTC, or name as texts."""
    return chain.from_iterable(map(_ends_at, chain.from_iterable(map(_items, values))))


def _ends_at(value: object) -> list[End]:
    days = _days_of(value)
    ends: list[End | None] = [_DAYS.get(day.toordinal()) for day in days] if days else [day_named(value)]
    return [end for end in ends if end is not None]


def _days_of(value: object) -> tuple[date, ...]:
    if isinstance(value, datetime):
        return value, _in_utc(value)
    return (value,) if isinstance(value, date) else ()


_DAYS: dict[int, End] = {date.max.toordinal(): 'last', date.min.toordinal(): 'first'}
_MOMENTS: dict[datetime, End] = {datetime.max: 'last', datetime.min: 'first'}


def _in_utc(value: datetime) -> datetime:
    try:
        return (value if value.tzinfo is None else value.astimezone(UTC)).replace(tzinfo=None)
    except OverflowError:  # past the end in UTC, which asyncpg cannot send
        return value.replace(tzinfo=None)


# -- the shapes that are safe ---

#: The comparisons that read alike for a row of the day itself and one of infinity, by the end on their right
_ALIKE: dict[End, tuple[object, ...]] = {'last': (operators.le, operators.gt), 'first': (operators.ge, operators.lt)}
#: Each comparison from its other side
_TURNED: dict[object, object] = {
    operators.le: operators.ge,
    operators.ge: operators.le,
    operators.lt: operators.gt,
    operators.gt: operators.lt,
    operators.eq: operators.eq,
    operators.ne: operators.ne,
}
#: What the database takes for today
_NOW = (functions.current_date, functions.current_timestamp, functions.localtimestamp, functions.now)
_WRITES_SQL = frozenset(('bind_expression',))
_A_COLUMN_AND_A_DAY = 2


def _is_safe(comparison: BinaryExpression[object], given: _Values, dialect: Dialect) -> bool:
    """``column <= last``, ``column.between(day, last)``, ``coalesce(column, last) <op> day``, their like for the first
    day, and a text or a moment beside a column of its own kind."""
    left, right, operator = _bare(comparison.left), _bare(comparison.right), cast('object', comparison.operator)
    if operator is operators.between_op:
        return _is_between(left, right, given, dialect)
    if operator in _TURNED:
        turned = _TURNED[operator]
        return _reads_alike(left, operator, right, given, dialect) or _reads_alike(right, turned, left, given, dialect)
    return operator in (operators.in_op, operators.not_in_op) and _is_no_day_beside(left, right, given, dialect)


def _reads_alike(one: object, operator: object, value: object, given: _Values, dialect: Dialect) -> bool:
    if not _is_a_column(one):
        return _is_open_ended(one, given, dialect) and (class_of(value) in _NOW or _is_ordinary(value, given))
    end = _end_beside(one, value, given, dialect)
    return _is_no_day_beside(one, value, given, dialect) if end is None else operator in _ALIKE[end]


def _is_between(column: object, pair: object, given: _Values, dialect: Dialect) -> bool:
    if not (_is_a_column(column) and isinstance(pair, ExpressionClauseList)):
        return False
    lower, upper = map(_bare, cast('Iterable[object]', pair.clauses))
    return all(
        _is_ordinary(bound, given) or _end_beside(column, bound, given, dialect) == end
        for bound, end in ((lower, 'first'), (upper, 'last'))
    )


def _is_open_ended(element: object, given: _Values, dialect: Dialect) -> bool:
    """Whether ``element`` is ``coalesce(column, last)``, or the first day, or a moment of it that is sent as itself."""
    taken = _taken_by(element)
    if len(taken) != _A_COLUMN_AND_A_DAY:
        return False
    column, day = taken
    if _end_beside(column, day, given, dialect) is not None:
        return True
    return any(beside(column, day, given, dialect) for beside in (_is_no_day_beside, _is_the_moment_beside_a_day))


def _is_the_moment_beside_a_day(column: object, element: object, given: _Values, dialect: Dialect) -> bool:
    """Whether ``element`` is ``datetime.max`` or ``datetime.min`` for the missing day of ``column``, which any driver
    sends as a moment beyond every ordinary day."""
    if not _is_a_column(column) or _value(element, given) not in _MOMENTS:
        return False
    kept, sent = _stored_by(column, element, dialect)
    return isinstance(kept, Date) and isinstance(sent, DateTime)


def _taken_by(element: object) -> list[object]:
    """What a ``coalesce()`` takes; nothing for anything else, as for a function of the app's by that name."""
    if class_of(element) is not functions.coalesce:
        return []
    return [_bare(each) for each in cast('Iterable[object]', cast('functions.coalesce[object]', element).clauses)]


def _is_ordinary(element: object, given: _Values) -> bool:
    """Whether ``element`` is one day or moment that is no end of time, nor a moment that a zone may move to one."""
    value = _value(element, given)
    return isinstance(value, date) and not _ends_at(value) and not _is_near_an_end(value)


def _is_near_an_end(value: date) -> bool:
    """Whether ``value`` is a moment with a time zone, which the database compares in the session's, within two days of
    an end."""
    aware = isinstance(value, datetime) and value.tzinfo is not None
    return aware and not date.min.toordinal() + 2 < value.toordinal() < date.max.toordinal() - 2


def _end_beside(column: object, element: object, given: _Values, dialect: Dialect) -> End | None:
    """The end of time that ``element`` is beside ``column``, where asyncpg surely sends it as infinity and any other
    driver means the end by it too: a day beside days, and the one moment, by UTC where it has a zone, beside moments
    with a zone or without one, as it has. ``date.max`` beside a moment is that day's midnight elsewhere."""
    value = _value(element, given)
    if not (isinstance(value, date) and _is_a_column(column)):
        return None
    return _end_sent_for(value) if _holds_both(*_stored_by(column, element, dialect), value) else None


def _end_sent_for(value: date) -> End | None:
    """The end that asyncpg sends as infinity for a day, or for the one moment."""
    return _MOMENTS.get(_in_utc(value)) if isinstance(value, datetime) else _DAYS.get(value.toordinal())


def _stored_by(column: Column[object], element: object, dialect: Dialect) -> tuple[object, object]:
    """What ``column`` and the value ``element`` are to the database."""
    return stored_on(column.type, dialect), stored_on(cast('_Bind', element).type, dialect)


def _holds_both(kept: object, sent: object, value: object) -> bool:
    return isinstance(value, date) and _holds_such(kept, value) and _holds_such(sent, value)


def _holds_such(kind: object, value: date) -> bool:
    if isinstance(value, datetime):
        return isinstance(kind, DateTime) and kind.timezone == (value.tzinfo is not None)
    return isinstance(kind, Date)


def _is_no_day_beside(column: object, element: object, given: _Values, dialect: Dialect) -> bool:
    """Whether ``element`` is a text, or a list of them, beside a column of texts, or beside one of moments a moment
    without a fraction of a second, which ``datetime.max`` has, or a list of them: these are no end of time there. A
    type of the app's that writes SQL may make a day of it."""
    values = _values_as_sent(element, given)
    if not (values and _is_a_column(column)) or defines(column.type, _WRITES_SQL):
        return False
    kept, sent = _stored_by(column, element, dialect)
    return _are_texts(values, kept) or _are_whole_seconds(values, kept, sent)


def _values_as_sent(element: object, given: _Values) -> list[object]:
    if not isinstance(element, BindParameter) or _is_made_as_sent(cast('_Bind', element)):
        return []
    return given.get(cast('_Bind', element).key, [])


def _are_texts(values: Iterable[object], kept: object) -> bool:
    return isinstance(kept, String) and all(isinstance(value, str) for value in values)


def _are_whole_seconds(values: Iterable[object], kept: object, sent: object) -> bool:
    return _are_moments_alike(kept, sent) and all(map(_is_a_whole_second, values))


def _are_moments_alike(kept: object, sent: object) -> bool:
    """Whether both are moments with a time zone, or both without one: of two unlike ones the database moves one by the
    session's zone, past the end of the last day too."""
    return isinstance(kept, DateTime) and isinstance(sent, DateTime) and kept.timezone == sent.timezone


def _is_a_whole_second(value: object) -> bool:
    return isinstance(value, datetime) and value.year > 1 and not value.microsecond


def _value(element: object, given: _Values) -> object:
    """What ``element`` is sent as, where it is one value sent as it is, else None."""
    held = _values_as_sent(element, given)
    # Written into the SQL the last day is no infinity
    return held[0] if len(held) == 1 and not cast('_Bind', element).literal_execute else None


def _is_made_as_sent(bind: _Bind) -> bool:
    """Whether another value than the one seen may be sent: a function's, or one a type of the app's writes SQL
    around."""
    return bind.callable is not None or defines(bind.type, _WRITES_SQL)


def _is_a_column(element: object) -> TypeGuard[Column[object]]:
    """Whether ``element`` is a column whose type is what the database holds: one of a table, or one that each select
    between hands on as it is. Not one that a select makes of another, nor of a union or SQL text."""
    if not isinstance(element, Column):
        return False
    kind = cast('Column[object]', element).type
    return all(_hands_on(each, kind) for each in cast('Iterable[ColumnElement[object]]', element.proxy_set))


def _hands_on(step: ColumnElement[object], kind: TypeEngine[object]) -> bool:
    """Whether ``step``, one of those from a table's column to that of a subquery, leaves the value and its type."""
    if step.type is not kind or _is_written_by_the_app(step):
        return False
    return isinstance(step, Label) or (isinstance(step, Column) and _is_of_a_table_or_a_select(step.table))


def _is_of_a_table_or_a_select(source: object) -> bool:
    while isinstance(source, AliasedReturnsRows):
        source = cast('object', source.element)
    return isinstance(source, Table) or (
        isinstance(source, Select) and not _is_written_by_the_app(cast('ClauseElement', source))
    )


def _bare(element: object) -> object:
    while isinstance(element, Grouping):
        element = cast('object', element.element)
    return element
