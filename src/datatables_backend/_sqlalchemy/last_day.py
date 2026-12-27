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
from functools import partial
from itertools import chain
from typing import TYPE_CHECKING
from typing import NamedTuple
from typing import TypeGuard
from typing import cast

from sqlalchemy import Alias
from sqlalchemy import BinaryExpression
from sqlalchemy import BindParameter
from sqlalchemy import Column
from sqlalchemy import Date
from sqlalchemy import DateTime
from sqlalchemy import String
from sqlalchemy import Table
from sqlalchemy.sql import operators
from sqlalchemy.sql.elements import ClauseElement
from sqlalchemy.sql.elements import ExpressionClauseList
from sqlalchemy.sql.elements import Grouping
from sqlalchemy.sql.functions import FunctionElement
from sqlalchemy.sql.selectable import ScalarValues
from sqlalchemy.sql.selectable import Values

from ..protocol import SchemaError
from .compiled import compiled_once
from .last_day_text import day_named
from .last_day_text import days_in_text
from .open_text import is_of_the_app
from .sent import sent_as
from .shared_names import QUERY_TEXT
from .stored import defines
from .stored import stored_on

if TYPE_CHECKING:
    from sqlalchemy.engine import Dialect
    from sqlalchemy.sql.cache_key import CacheKey
    from sqlalchemy.sql.compiler import SQLCompiler
    from sqlalchemy.types import TypeEngine

    from .last_day_text import End

type _Bind = BindParameter[object]
#: What each value of a statement is sent as, by the value's ``id()``
type _Values = Mapping[int, _Sent]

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
    return _unsure_value(statement, dialect) if any(_sent(*each, dialect).ends for each in given) else None


def _values_of(compiled: SQLCompiler, key: CacheKey | None) -> Iterator[tuple[_Bind, object]]:
    """Each value of this request: those of ``key``, as ``compiled`` may be kept from another request, and those of
    ``compiled``, as the key holds none of a relationship's own condition."""
    binds = chain(cast('Iterable[_Bind]', compiled.bind_names), () if key is None else key.bindparams)
    params = cast('Mapping[str, object]', getattr(key, 'params', None) or {})  # SQLAlchemy 2.1's of ``.params()``
    return ((bind, params.get(bind.key, _own_value(bind))) for bind in binds)


def _own_value(bind: _Bind) -> object:
    return cast('object', bind.effective_value)


# -- the values ---


def _unsure_value(statement: ClauseElement, dialect: Dialect) -> End | None:
    """The end of time among the values of ``statement`` that stands at a place where it is not known to be right."""
    given = _values_given(statement, dialect)
    sent = {id(bind): _sent(bind, value, dialect) for bind, value in given.items()}
    held = _elements(statement)
    right = Counter[int]() if any(map(_hides, held)) else _right_places(held, sent, dialect)
    places = Counter(map(id, chain.from_iterable(map(_children, held))))
    unsure = (found.ends for each, found in sent.items() if not 0 < places[each] <= right[each])
    return next(chain.from_iterable(unsure), None)


def _children(element: ClauseElement) -> Iterable[ClauseElement]:
    return element.get_children()


def _hides(element: ClauseElement) -> bool:
    """Whether a value may stand in ``element`` unseen: in a construct of the app's and in ``values()``."""
    return is_of_the_app(element) or isinstance(element, Values | ScalarValues)


def _right_places(held: Iterable[object], sent: _Values, dialect: Dialect) -> Counter[int]:
    """At how many places of the elements ``held`` each value is right, by its ``id()``."""
    comparisons = (cast('BinaryExpression[object]', each) for each in held if isinstance(each, BinaryExpression))
    return Counter(chain.from_iterable(_right_in(each, sent, dialect) for each in comparisons))


def _values_given(statement: ClauseElement, dialect: Dialect) -> dict[_Bind, object]:
    """Each value of ``statement``, compiled anew for this request's own; the text of a query is the user's."""
    fresh = cast('SQLCompiler', statement.compile(dialect=dialect))
    values = cast('Mapping[str, object]', fresh.construct_params({QUERY_TEXT: None}, escape_names=False))
    return {bind: values[name] for bind, name in cast('Mapping[_Bind, str]', fresh.bind_names).items()}


def _elements(statement: ClauseElement) -> list[ClauseElement]:
    """``statement`` and all it is made of, each once, though a ``cte()`` may stand in it many times."""
    found, waiting = dict[int, ClauseElement](), [statement]
    while waiting:
        each = waiting.pop()
        if id(each) not in found:
            found[id(each)] = each
            waiting.extend(each.get_children())
    return list(found.values())


class _Sent(NamedTuple):
    """What asyncpg is given for a value: the ends of time that a day, a moment or a text in it falls on, at any depth;
    the end that it is surely sent as infinity for; whether it is a text; and whether it is one moment that is surely
    sent as itself."""

    ends: frozenset[End]
    infinite: End | None
    is_text: bool
    is_a_moment: bool


def _sent(bind: _Bind, value: object, dialect: Dialect) -> _Sent:
    held = list(_items(_as_given(bind, value, dialect)))
    ends = frozenset(cast('Iterator[End]', chain.from_iterable(map(_end_of, held))))
    alone = held[0] if len(held) == 1 and not _is_a_list(value) else None
    kind = stored_on(bind.type, dialect)
    is_text = any(isinstance(each, str) for each in held)
    return _Sent(ends, _infinite(alone, kind), is_text, isinstance(kind, DateTime) and _is_itself(alone))


def _as_given(bind: _Bind, value: object, dialect: Dialect) -> object:
    try:
        return sent_as(bind, value, dialect)
    except Exception:  # what the type does not take, which SQLAlchemy raises for as it sends it
        return value


def _is_a_list(value: object) -> TypeGuard[Iterable[object]]:
    return isinstance(value, list | tuple | set | frozenset)


def _items(value: object) -> Iterator[object]:
    """``value``, or what a list, a tuple or a range holds, at any depth."""
    if _is_a_list(value):
        yield from chain.from_iterable(map(_items, value))
    elif hasattr(value, 'lower') and hasattr(value, 'upper') and not isinstance(value, str | bytes):
        yield from _items([getattr(value, 'lower', None), getattr(value, 'upper', None)])
    else:
        yield value


def _end_of(value: object) -> Iterator[End]:
    """The end whose day ``value`` falls on, as it is written or in UTC, or that it names as a text."""
    days = _days_of(value)
    ends: list[End | None] = [_DAYS.get(day.toordinal()) for day in days] if days else [day_named(value)]
    return (end for end in ends if end is not None)


def _days_of(value: object) -> tuple[date, ...]:
    if isinstance(value, datetime):
        return value, _in_utc(value)
    return (value,) if isinstance(value, date) else ()


_DAYS: dict[int, End] = {date.max.toordinal(): 'last', date.min.toordinal(): 'first'}
_MOMENTS: dict[datetime, End] = {datetime.max: 'last', datetime.min: 'first'}


def _infinite(value: object, kind: TypeEngine[object]) -> End | None:
    """The end for which asyncpg surely sends ``value`` as infinity: any time of the day as a ``Date``, the one moment
    as a ``DateTime``, with a time zone where the type has one."""
    if isinstance(kind, Date) and isinstance(value, date):
        return _DAYS.get(value.toordinal())
    return _infinite_moment(value, kind) if isinstance(kind, DateTime) and isinstance(value, datetime) else None


def _is_itself(value: object) -> bool:
    """Whether asyncpg sends the moment ``value`` as itself: a naive last moment is infinity also where the type has a
    time zone."""
    return isinstance(value, datetime) and _MOMENTS.keys().isdisjoint((_in_utc(value), value.replace(tzinfo=None)))


def _infinite_moment(value: datetime, kind: DateTime) -> End | None:
    return _MOMENTS.get(_in_utc(value)) if kind.timezone == (value.tzinfo is not None) else None


def _in_utc(value: datetime) -> datetime:
    try:
        return (value if value.tzinfo is None else value.astimezone(UTC)).replace(tzinfo=None)
    except OverflowError:  # past the end in UTC, which asyncpg cannot send
        return value.replace(tzinfo=None)


_ORDINARY = _Sent(frozenset(), None, is_text=False, is_a_moment=False)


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


def _right_in(comparison: BinaryExpression[object], sent: _Values, dialect: Dialect) -> Iterator[int]:
    """The ``id()`` of each value that stands in ``comparison`` where it is right for both kinds of rows."""
    left, right = _bare(comparison.left), _bare(comparison.right)
    operator = cast('object', comparison.operator)
    if _is_a_column_of_a_table(left) and operators.is_comparison(comparison.operator):
        yield from _a_text_or_a_moment(left, right, sent, dialect)
    if operator is operators.between_op:
        yield from _right_between(right, sent)
    elif operator in _TURNED:
        yield from _right_beside(left, operator, right, sent)
        yield from _right_beside(right, _TURNED[operator], left, sent)


def _is_a_column_of_a_table(element: object) -> TypeGuard[Column[object]]:
    """Whether ``element`` is a column of a table, or of an alias of one, whose type is what the database holds: not one
    of a subquery, a union or SQL text, which may be made of another."""
    if not isinstance(element, Column) or element.is_literal:
        return False
    table: object = element.table
    while isinstance(table, Alias):
        table = cast('object', table.element)
    return isinstance(table, Table)


_WRITES_SQL = frozenset(('bind_expression',))


def _a_text_or_a_moment(column: Column[object], value: object, sent: _Values, dialect: Dialect) -> Iterator[int]:
    """A text beside a column of texts, and a moment beside one of moments that asyncpg does not send as infinity: these
    are no day there. A type of the app's that writes SQL around its text may make a day of it."""
    if defines(column.type, _WRITES_SQL) or _writes_sql(value):
        return
    if _is_no_day(sent.get(id(value), _ORDINARY), stored_on(column.type, dialect), plain=_is_plain(value)):
        yield id(value)


def _is_no_day(found: _Sent, kind: object, *, plain: bool) -> bool:
    if found.is_text:
        return isinstance(kind, String)
    return isinstance(kind, DateTime) and found.is_a_moment and plain


def _right_beside(column: object, operator: object, value: object, sent: _Values) -> Iterator[int]:
    """``column <= date.max`` and its like; and the last day in place of none, ``coalesce(until, date.max) >= day``,
    compared with an ordinary day."""
    found = sent.get(id(value), _ORDINARY)
    if not _is_plain(value):
        return
    if found.infinite is not None and operator in _RIGHT[found.infinite]:
        yield id(value)
    if not found.ends:
        yield from map(id, filter(partial(_is_infinite, sent), _defaults(column)))


def _is_infinite(sent: _Values, value: object) -> bool:
    return _is_plain(value) and sent.get(id(value), _ORDINARY).infinite is not None


def _defaults(column: object) -> Iterable[object]:
    """What a ``coalesce()`` takes."""
    if not isinstance(column, FunctionElement):
        return ()
    function = cast('FunctionElement[object]', column)
    named = cast('object', getattr(function, 'name', ''))
    return cast('Iterable[object]', function.clauses) if str(named).lower() == 'coalesce' else ()


def _right_between(pair: object, sent: _Values) -> Iterator[int]:
    """``between(day, date.max)`` and ``between(date.min, day)``."""
    held = cast('Iterable[object]', pair.clauses) if isinstance(pair, ExpressionClauseList) else ()
    for bound, end in zip(map(_bare, held), ('first', 'last'), strict=False):
        if _is_plain(bound) and sent.get(id(bound), _ORDINARY).infinite == end:
            yield id(bound)


def _writes_sql(value: object) -> bool:
    return isinstance(value, BindParameter) and defines(cast('_Bind', value).type, _WRITES_SQL)


def _is_plain(element: object) -> bool:
    """Whether ``element`` is one value sent as it is: not one written into the SQL, where the last day is no infinity,
    nor a function's, which may give another when it is sent, nor one that a type of the app's writes SQL around."""
    if not isinstance(element, BindParameter):
        return False
    bind = cast('_Bind', element)
    return not (bind.literal_execute or bind.expanding or bind.callable or _writes_sql(bind))


def _bare(element: object) -> object:
    while isinstance(element, Grouping):
        element = cast('object', element.element)
    return element
