"""The last and the first day of Python in a limit through asyncpg (PRD-F31).

asyncpg sends ``date.max`` and ``datetime.max`` as PostgreSQL's ``infinity`` and ``date.min`` and ``datetime.min`` as
``-infinity``. A row that holds the plain day 9999-12-31 is not the same as one that holds ``infinity``, so ``until !=
date.max`` shows rows it is to hide, and asyncpg reads both as one day. So a limit that holds such a day is refused,
wherever it stands. Only a comparison of one of the shapes of ``_is_safe`` is cut out first, as a whole: it is as true
for the one kind of row as for the other, so it may stand anywhere.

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
from typing import TYPE_CHECKING
from typing import TypeGuard
from typing import cast

from sqlalchemy import Alias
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
from sqlalchemy.sql.elements import ClauseElement
from sqlalchemy.sql.elements import ExpressionClauseList
from sqlalchemy.sql.elements import Grouping
from sqlalchemy.sql.visitors import cloned_traverse

from ..protocol import SchemaError
from .compiled import compiled_once
from .last_day_text import day_named
from .open_text import class_of
from .open_text import is_of_the_app
from .open_text import parts_of
from .sent import sent_as
from .shared_names import QUERY_TEXT
from .stored import defines
from .stored import stored_on

if TYPE_CHECKING:
    from sqlalchemy.engine import Dialect
    from sqlalchemy.sql.cache_key import CacheKey
    from sqlalchemy.sql.compiler import SQLCompiler

    from .last_day_text import End

type _Bind = BindParameter[object]
#: What asyncpg is given for each value of a statement, by the value's key: one, or more where that is a list or a range
type _Values = Mapping[str, list[object]]

_WRITE: dict[End, str] = {
    'last': 'date(9999, 1, 1) for the last day: until < date(9999, 1, 1) for what has ended, >= for what is open',
    'first': 'date(2, 1, 1) for the first day: since < date(2, 1, 1) for what has no beginning, >= for the rest',
}


def refuse_the_last_day(statements: Iterable[tuple[str, ClauseElement]], dialect: Dialect) -> None:
    """Raise ``SchemaError`` where one of ``statements``, each with the name of the app's argument it holds, holds the
    last or the first day through asyncpg outside the shapes that are safe."""
    if dialect.driver != 'asyncpg':
        return
    for argument, statement in statements:
        found = _unsure(statement, dialect)
        if found is not None:
            raise SchemaError(
                f'{argument} compares with the {found} day there is, which asyncpg sends as infinity and reads back '
                'as that day: the limit may show rows that it is to hide, by whether a row holds the day itself or '
                f'infinity. Write {_WRITE[found]}. That is right for both.'
            )


def _unsure(statement: ClauseElement, dialect: Dialect) -> End | None:
    """The end of time that ``statement`` holds, in its text or outside the safe shapes, None for none."""
    compiled, key = compiled_once(statement, dialect)
    written = day_named(str(compiled))
    if written is not None:
        return written
    # The values alone first, as nearly no limit holds such a day and the rest costs more
    held = _first_end(_values_of(cast('SQLCompiler', compiled), key), dialect)
    return None if held is None else _outside_the_shapes(statement, held, dialect)


def _outside_the_shapes(statement: ClauseElement, held: End, dialect: Dialect) -> End | None:
    """The end of time that is left in ``statement`` once each comparison of a safe shape is cut out of a copy of it;
    ``held``, which it holds, where that cannot be told: a construct of the app's writes its parts as it likes, and of
    some statements, as of one with ``with_loader_criteria()``, SQLAlchemy makes no copy."""
    if any(map(_writes_its_parts, parts_of(statement, frozenset()))):
        return held
    try:
        given = {bind.key: list(_as_given(bind, value, dialect)) for bind, value in _values_sent(statement, dialect)}
        rest = cloned_traverse(statement, {'maintain_key': True}, {'binary': partial(_cut, given, dialect)})
        return _first_end(_values_sent(rest, dialect), dialect)
    except Exception:
        return held


def _writes_its_parts(element: ClauseElement) -> bool:
    """Whether ``element`` is a construct of the app's, but for a select of another class, as SQLModel's, that
    SQLAlchemy writes: one without ``@compiles``."""
    kind = class_of(element)
    by_the_app = hasattr(kind, '_compiler_dispatcher') or not issubclass(kind, Select)
    return by_the_app and is_of_the_app(element)


def _cut(given: _Values, dialect: Dialect, copied: BinaryExpression[object]) -> None:
    """Make ``column = column`` of a comparison that is safe. The column stays, as a join may start from its table; and
    it is no ``true()``, beside which an ``or_()`` drops its other parts."""
    if class_of(copied) is BinaryExpression and _is_safe(copied, given, dialect):
        sides = (_bare(copied.left), _bare(copied.right))
        column = next(filter(_is_a_column, chain.from_iterable((side, *_taken_by(side)) for side in sides)))
        copied.left, copied.operator, copied.right = column, operators.eq, column


# -- the values ---


def _values_sent(statement: ClauseElement, dialect: Dialect) -> Iterator[tuple[_Bind, object]]:
    """Each value that ``statement`` sends, compiled anew, as a value of a relationship has another key each time; the
    text of a query is the user's."""
    compiled = cast('SQLCompiler', statement.compile(dialect=dialect))
    values = cast('Mapping[str, object]', compiled.construct_params({QUERY_TEXT: None}, escape_names=False))
    return ((bind, values[name]) for bind, name in cast('Mapping[_Bind, str]', compiled.bind_names).items())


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


def _items(value: object) -> Iterator[object]:
    """``value``, or what a list, a tuple or a range holds, at any depth."""
    if isinstance(value, list | tuple | set | frozenset):
        yield from chain.from_iterable(map(_items, cast('Iterable[object]', value)))
    elif hasattr(value, 'lower') and hasattr(value, 'upper') and not isinstance(value, str | bytes):
        yield from _items([getattr(value, 'lower', None), getattr(value, 'upper', None)])
    else:
        yield value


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
    except (OverflowError, ValueError):  # past the end in UTC, which asyncpg cannot send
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
    end = _end_at(value, given, dialect)
    return _is_no_day_beside(one, value, given, dialect) if end is None else operator in _ALIKE[end]


def _is_between(column: object, pair: object, given: _Values, dialect: Dialect) -> bool:
    if not (_is_a_column(column) and isinstance(pair, ExpressionClauseList)):
        return False
    lower, upper = map(_bare, cast('Iterable[object]', pair.clauses))
    return _is_bound(lower, 'first', given, dialect) and _is_bound(upper, 'last', given, dialect)


def _is_bound(element: object, end: End, given: _Values, dialect: Dialect) -> bool:
    return _is_ordinary(element, given) or _end_at(element, given, dialect) == end


def _is_open_ended(element: object, given: _Values, dialect: Dialect) -> bool:
    """Whether ``element`` is ``coalesce(column, last)``, or the first day."""
    taken = _taken_by(element)
    return (
        len(taken) == _A_COLUMN_AND_A_DAY and _is_a_column(taken[0]) and _end_at(taken[1], given, dialect) is not None
    )


def _taken_by(element: object) -> list[object]:
    """What a ``coalesce()`` takes; nothing for anything else, as for a function of the app's by that name."""
    if class_of(element) is not functions.coalesce:
        return []
    return [_bare(each) for each in cast('Iterable[object]', cast('functions.coalesce[object]', element).clauses)]


def _is_ordinary(element: object, given: _Values) -> bool:
    """Whether ``element`` is one day or moment that is no end of time."""
    value = _value(element, given)
    return isinstance(value, date) and not _ends_at(value)


def _end_at(element: object, given: _Values, dialect: Dialect) -> End | None:
    """The end of time for which asyncpg surely sends ``element`` as infinity: a day as a ``Date``, the one moment as a
    ``DateTime``, with a time zone where the type has one."""
    value = _value(element, given)
    if not isinstance(value, date):
        return None
    kind = stored_on(cast('_Bind', element).type, dialect)
    if isinstance(value, datetime):
        return _end_of_moments(value, kind)
    return _DAYS.get(value.toordinal()) if isinstance(kind, Date) else None


def _end_of_moments(value: datetime, kind: object) -> End | None:
    fits = isinstance(kind, DateTime) and kind.timezone == (value.tzinfo is not None)
    return _MOMENTS.get(_in_utc(value)) if fits else None


def _is_no_day_beside(column: object, element: object, given: _Values, dialect: Dialect) -> bool:
    """Whether ``element`` is a text, or a list of them, beside a column of texts, or beside one of moments a moment
    without a fraction of a second, which ``datetime.max`` has: these are no end of time there. A type of the app's that
    writes SQL may make a day of it."""
    if not _is_a_column(column) or defines(column.type, _WRITES_SQL):
        return False
    kind = stored_on(column.type, dialect)
    return _are_texts(element, given) if isinstance(kind, String) else _is_a_whole_second(element, kind, given)


def _are_texts(element: object, given: _Values) -> bool:
    if not isinstance(element, BindParameter) or _is_made_as_sent(cast('_Bind', element)):
        return False
    return all(isinstance(each, str) for each in given.get(cast('_Bind', element).key, [None]))


def _is_a_whole_second(element: object, kind: object, given: _Values) -> bool:
    value = _value(element, given)
    return isinstance(kind, DateTime) and isinstance(value, datetime) and value.year > 1 and not value.microsecond


def _value(element: object, given: _Values) -> object:
    """What ``element`` is sent as, where it is one value sent as it is, else None."""
    if not isinstance(element, BindParameter) or _is_sent_otherwise(cast('_Bind', element)):
        return None
    held = given.get(cast('_Bind', element).key, [])
    return held[0] if len(held) == 1 else None


def _is_sent_otherwise(bind: _Bind) -> bool:
    """Whether ``bind`` is a list, or written into the SQL, where the last day is no infinity, or made as it is sent."""
    return bind.literal_execute or bind.expanding or _is_made_as_sent(bind)


def _is_made_as_sent(bind: _Bind) -> bool:
    """Whether another value than the one seen may be sent: a function's, or one a type of the app's writes SQL
    around."""
    return bind.callable is not None or defines(bind.type, _WRITES_SQL)


def _is_a_column(element: object) -> TypeGuard[Column[object]]:
    """Whether ``element`` is a column of a table, or of an alias of one, whose type is what the database holds: not one
    of a subquery, a union or SQL text, which may be made of another."""
    if not isinstance(element, Column) or element.is_literal:
        return False
    table: object = element.table
    while isinstance(table, Alias):
        table = cast('object', table.element)
    return isinstance(table, Table)


def _bare(element: object) -> object:
    while isinstance(element, Grouping):
        element = cast('object', element.element)
    return element
