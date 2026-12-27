"""The last and the first day of Python in a limit through asyncpg (PRD-F31).

asyncpg sends ``date.max`` and ``datetime.max`` as PostgreSQL's ``infinity`` and ``date.min`` and ``datetime.min`` as
``-infinity``. A row that holds the plain day 9999-12-31 is not the same as one that holds ``infinity``, so ``until !=
date.max`` shows rows it is to hide. Written as SQL text the day is the plain one, and wrong for the rows that asyncpg
stored. The library cannot tell which kind the rows are, as asyncpg reads both as one day: it lets through the forms
known to be right for both, and refuses any other.

What it cannot see: a day the database makes (``make_date(9999, 12, 31)``), one in a view or a policy, one joined from
pieces of text, and an asyncpg codec of the app's own."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from collections.abc import Iterator
from collections.abc import Mapping
from datetime import UTC
from datetime import date
from datetime import datetime
from itertools import chain
from typing import TYPE_CHECKING
from typing import cast

from sqlalchemy import BinaryExpression
from sqlalchemy import BindParameter
from sqlalchemy import Cast
from sqlalchemy import Date
from sqlalchemy import DateTime
from sqlalchemy.sql import operators
from sqlalchemy.sql.elements import ExpressionClauseList
from sqlalchemy.sql.elements import Grouping
from sqlalchemy.sql.functions import FunctionElement

from ..protocol import SchemaError
from .compiled import compiled_once
from .last_day_text import day_named
from .last_day_text import days_in_text
from .open_text import is_text
from .sent import sent_as
from .shared_names import QUERY_TEXT
from .stored import impl_of

if TYPE_CHECKING:
    from sqlalchemy.engine import Dialect
    from sqlalchemy.sql.cache_key import CacheKey
    from sqlalchemy.sql.compiler import SQLCompiler
    from sqlalchemy.sql.elements import ClauseElement
    from sqlalchemy.types import TypeEngine

    from .last_day_text import End

type _Bind = BindParameter[object]
#: The ends of time in each value of a statement, by the value's ``id()``
type _Ends = Mapping[int, frozenset[End]]

_WRITE: dict[End, str] = {
    'last': 'date(9999, 1, 1) for the last day: until < date(9999, 1, 1) for what has ended, >= for what is open',
    'first': 'date(2, 1, 1) for the first day: since < date(2, 1, 1) for what has no beginning, >= for the rest',
}


def refuse_the_last_day(statements: Iterable[tuple[str, ClauseElement]], dialect: Dialect) -> None:
    """Raise ``SchemaError`` where one of ``statements``, each with the name of the app's argument it holds, compares
    with the last or the first day through asyncpg in a form not known to be right for both kinds of rows."""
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
    """The end of time that ``statement`` holds in a form not known to be right, None for none."""
    compiled, key = compiled_once(statement, dialect)
    written = days_in_text(str(compiled))
    if written:
        return written[0]
    # The values alone first, as nearly no limit holds such a day and the rest costs more
    given = _values_of(cast('SQLCompiler', compiled), key)
    return _unsure_value(statement, dialect) if any(_may_name(*each, dialect) for each in given) else None


def _values_of(compiled: SQLCompiler, key: CacheKey | None) -> Iterator[tuple[_Bind, object]]:
    """Each value of this request: those of ``key``, as ``compiled`` may be kept from another request."""
    binds = cast('Iterable[_Bind]', compiled.bind_names if key is None else key.bindparams)
    params = cast('Mapping[str, object]', getattr(key, 'params', None) or {})  # SQLAlchemy 2.1's of ``.params()``
    return ((bind, params.get(bind.key, _own_value(bind))) for bind in binds)


def _may_name(bind: _Bind, value: object, dialect: Dialect) -> bool:
    return bool(_ends_sent(bind, value, dialect)) or any(map(day_named, _items(value)))


def _own_value(bind: _Bind) -> object:
    return cast('object', bind.effective_value)


# -- the values ---


def _unsure_value(statement: ClauseElement, dialect: Dialect) -> End | None:
    """The end of time among the values of ``statement`` that stands at a place where it is not known to be right."""
    given = _values_given(statement, dialect)
    ends = {id(bind): _ends_sent(bind, value, dialect) for bind, value in given.items()}
    return next(chain(_read_as_days(statement, given), _not_right(statement, ends)), None)


def _not_right(statement: ClauseElement, ends: _Ends) -> Iterator[End]:
    """The ends of time that are values themselves, where one place of the value is not among those that are right, or
    is not seen, as in a construct of the app's."""
    right = Counter(chain.from_iterable(_right_in(each, ends) for each in _comparisons(statement)))
    places = Counter(id(bind) for _, bind in _places(statement))
    return chain.from_iterable(found for each, found in ends.items() if not 0 < places[each] <= right[each])


def _values_given(statement: ClauseElement, dialect: Dialect) -> dict[_Bind, object]:
    """Each value of ``statement``, compiled anew for this request's own; the text of a query is the user's."""
    fresh = cast('SQLCompiler', statement.compile(dialect=dialect))
    values = cast('Mapping[str, object]', fresh.construct_params({QUERY_TEXT: None}, escape_names=False))
    return {bind: values[name] for bind, name in cast('Mapping[_Bind, str]', fresh.bind_names).items()}


def _read_as_days(statement: ClauseElement, given: Mapping[_Bind, object]) -> Iterator[End]:
    """The days among the values that are texts, where the database may read one as a day: in SQL text, and in a cast to
    one. Beside a column of texts it is a text."""
    read = (given.get(bind) for parent, bind in _places(statement) if is_text(parent) or _is_a_cast_to_days(parent))
    return _known(map(day_named, chain.from_iterable(map(_items, read))))


def _known(ends: Iterable[End | None]) -> Iterator[End]:
    return (end for end in ends if end is not None)


def _is_a_cast_to_days(element: ClauseElement) -> bool:
    return isinstance(element, Cast) and isinstance(impl_of(cast('TypeEngine[object]', element.type)), Date | DateTime)


def _places(element: ClauseElement) -> Iterator[tuple[ClauseElement, _Bind]]:
    """Each value in ``element`` at each place it stands, with what holds it."""
    for child in element.get_children():
        yield from _places(child)
        held: object = child
        if isinstance(held, BindParameter):
            yield element, cast('_Bind', held)


def _comparisons(element: ClauseElement) -> Iterator[BinaryExpression[object]]:
    found: object = element
    if isinstance(found, BinaryExpression):
        yield cast('BinaryExpression[object]', found)
    for child in element.get_children():
        yield from _comparisons(child)


def _ends_sent(bind: _Bind, value: object, dialect: Dialect) -> frozenset[End]:
    """The ends of time in what asyncpg is given for ``value``, after the column's type."""
    try:
        sent = sent_as(bind, value, dialect)
    except Exception:  # what the type does not take, which SQLAlchemy raises for as it sends it
        sent = value
    in_moments = isinstance(impl_of(bind.type), DateTime)
    days = (each for each in _items(sent) if isinstance(each, date))
    return frozenset(_known(_end_of(day, in_moments=in_moments) for day in days))


def _items(value: object) -> Iterator[object]:
    """``value``, or what a list, a tuple or a range holds, at any depth."""
    if isinstance(value, list | tuple | set | frozenset):
        yield from chain.from_iterable(map(_items, cast('Iterable[object]', value)))
    elif hasattr(value, 'lower') and hasattr(value, 'upper') and not isinstance(value, str | bytes):
        yield from _items([getattr(value, 'lower', None), getattr(value, 'upper', None)])
    else:
        yield value


def _end_of(value: date, *, in_moments: bool) -> End | None:
    """The end asyncpg may take ``value`` for: by the moment, and by the day alone unless it is sent as a moment."""
    moment = _MOMENTS.get(_in_utc(value)) if isinstance(value, datetime) else None
    return moment if moment is not None or in_moments else _DAYS.get(value.toordinal())


_DAYS: dict[int, End] = {date.max.toordinal(): 'last', date.min.toordinal(): 'first'}
_MOMENTS: dict[datetime, End] = {datetime.max: 'last', datetime.min: 'first'}


def _in_utc(value: datetime) -> datetime:
    try:
        return (value if value.tzinfo is None else value.astimezone(UTC)).replace(tzinfo=None)
    except OverflowError:  # past the end in UTC, which asyncpg cannot send
        return value.replace(tzinfo=None)


# -- the forms that are right ---


#: The comparisons that read alike for a row of the day itself and one of infinity, by the end on their right
_RIGHT: dict[End, tuple[object, ...]] = {'last': (operators.le, operators.gt), 'first': (operators.ge, operators.lt)}
#: Each comparison from its other side
_TURNED: dict[object, object] = {
    operators.le: operators.ge,
    operators.ge: operators.le,
    operators.lt: operators.gt,
    operators.gt: operators.lt,
    operators.eq: operators.eq,
    operators.ne: operators.ne,
}


def _right_in(comparison: BinaryExpression[object], ends: _Ends) -> Iterator[int]:
    """The ``id()`` of each value that stands in ``comparison`` where it is right for both kinds of rows."""
    left, right = _bare(comparison.left), _bare(comparison.right)
    operator = cast('object', comparison.operator)
    if operator is operators.between_op:
        yield from _right_between(right, ends)
    elif operator in _TURNED:
        yield from _right_beside(left, operator, right, ends)
        yield from _right_beside(right, _TURNED[operator], left, ends)


def _right_beside(column: object, operator: object, value: object, ends: _Ends) -> Iterator[int]:
    """``column <= date.max`` and its like; and the last day in place of none, ``coalesce(until, date.max) >= day``,
    compared with an ordinary day."""
    if not _is_plain(value):
        return
    found = ends.get(id(value), frozenset())
    if any(operator in _RIGHT[end] for end in found):
        yield id(value)
    elif not found:
        yield from map(id, filter(_is_plain, _defaults(column)))


def _defaults(column: object) -> Iterable[object]:
    """What a ``coalesce()`` takes."""
    if not isinstance(column, FunctionElement):
        return ()
    function = cast('FunctionElement[object]', column)
    named = cast('object', getattr(function, 'name', ''))
    return cast('Iterable[object]', function.clauses) if str(named).lower() == 'coalesce' else ()


def _right_between(pair: object, ends: _Ends) -> Iterator[int]:
    """``between(day, date.max)`` and ``between(date.min, day)``."""
    held = cast('Iterable[object]', pair.clauses) if isinstance(pair, ExpressionClauseList) else ()
    rights: tuple[frozenset[End], ...] = (frozenset(('first',)), frozenset(('last',)))
    for bound, right in zip(map(_bare, held), rights, strict=False):
        if _is_plain(bound) and ends.get(id(bound)) == right:
            yield id(bound)


def _is_plain(element: object) -> bool:
    """Whether ``element`` is one value sent as it is: not one written into the SQL, where the last day is no infinity,
    nor a function's, which may give another when it is sent."""
    if not isinstance(element, BindParameter):
        return False
    bind = cast('_Bind', element)
    return not (bind.literal_execute or bind.expanding or bind.callable)


def _bare(element: object) -> object:
    while isinstance(element, Grouping):
        element = cast('object', element.element)
    return element
