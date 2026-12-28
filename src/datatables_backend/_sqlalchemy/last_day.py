"""The last and the first day of Python in a limit through asyncpg (PRD-F31).

asyncpg sends ``date.max`` and ``datetime.max`` as PostgreSQL's ``infinity`` and the first day as ``-infinity``, and
reads both kinds of rows, that and the plain day, as one day. So one question is asked of each limit: can it show more
rows than the plain reading of the day? ``until < date.max`` can, and is refused. ``until <= date.max`` cannot, and
passes. ``until == date.max`` can only miss rows, and passes with a WARNING. What is of none of the few shapes below is
refused, as nobody can tell. A form that proves wrong leaves the shapes: no analysis is added here.

What it does not see stands in ``docs/databases.md``."""

from __future__ import annotations

from collections.abc import Callable
from collections.abc import Collection
from collections.abc import Iterable
from collections.abc import Iterator
from datetime import UTC
from datetime import date
from datetime import datetime
from itertools import chain
from itertools import repeat
import logging
from typing import TYPE_CHECKING
from typing import Literal
from typing import TypeGuard
from typing import cast

from sqlalchemy import BinaryExpression
from sqlalchemy import BindParameter
from sqlalchemy import CompoundSelect
from sqlalchemy import Date
from sqlalchemy import DateTime
from sqlalchemy import FromClause
from sqlalchemy import Integer
from sqlalchemy import Join
from sqlalchemy import Numeric
from sqlalchemy import Select
from sqlalchemy import String
from sqlalchemy import Uuid
from sqlalchemy import literal
from sqlalchemy import select
from sqlalchemy.sql import functions
from sqlalchemy.sql import operators
from sqlalchemy.sql.elements import BooleanClauseList
from sqlalchemy.sql.elements import ClauseElement
from sqlalchemy.sql.elements import ColumnClause
from sqlalchemy.sql.elements import Grouping
from sqlalchemy.sql.elements import Label
from sqlalchemy.sql.selectable import AliasedReturnsRows
from sqlalchemy.sql.selectable import FromGrouping
from sqlalchemy.sql.selectable import SelectStatementGrouping
from sqlalchemy.sql.visitors import cloned_traverse

from ..protocol import SchemaError
from .open_text import class_of
from .open_text import is_text
from .open_text import text_of
from .sent import is_of_the_app
from .sent import sent_as
from .shared_names import params_of
from .stored import defines
from .stored import stored_on
from .stored import types_within

if TYPE_CHECKING:
    from sqlalchemy.engine import Dialect

    from .declaration import Limit

log = logging.getLogger('datatables_backend')

type End = Literal['last', 'first']
#: Of a part of a limit: right for both kinds of rows, short of rows, with rows too many, or not to be told
type Verdict = Literal['right', 'misses', 'shows', 'unsure']

_DAYS: dict[int, End] = {date.max.toordinal(): 'last', date.min.toordinal(): 'first'}
_MOMENTS: dict[datetime, End] = {datetime.max: 'last', datetime.min: 'first'}
_ENDS: tuple[End, End] = ('first', 'last')
_JOINS = (operators.and_, operators.or_)
_LIKE = (operators.eq, operators.in_op)
_UNLIKE = (operators.ne, operators.not_in_op, operators.is_distinct_from)
#: What ``column <operator> day`` is, by the end; any other operator is not to be told
_VERDICTS: dict[tuple[End | None, object], Verdict] = {
    **dict.fromkeys((('last', each) for each in (operators.le, operators.gt)), 'right'),
    **dict.fromkeys((('last', each) for each in (operators.ge, *_LIKE)), 'misses'),
    **dict.fromkeys((('last', each) for each in (operators.lt, *_UNLIKE)), 'shows'),
    **dict.fromkeys((('first', each) for each in (operators.ge, operators.lt)), 'right'),
    **dict.fromkeys((('first', each) for each in (operators.le, *_LIKE)), 'misses'),
    **dict.fromkeys((('first', each) for each in (operators.gt, *_UNLIKE)), 'shows'),
}
#: Of a comparison that is right the opposite is right too
_BETWEEN = (operators.between_op, operators.not_between_op)
_ORDERS = (operators.lt, operators.le, operators.gt, operators.ge, operators.eq, operators.ne)
#: Each order from its other side; the other operators read alike from both
_TURNED: dict[object, object] = {
    operators.lt: operators.gt,
    operators.gt: operators.lt,
    operators.le: operators.ge,
    operators.ge: operators.le,
}
#: What the database takes for today
_NOW = (functions.current_date, functions.current_timestamp, functions.localtimestamp, functions.now)
_WRITES_SQL = frozenset(('bind_expression',))
_ELSE = (
    'Compare the column alone with a day: until < date(9999, 1, 1) has an end, until >= date(9999, 1, 1) has none; at '
    'the other end since >= date(2, 1, 1) has a beginning, since < date(2, 1, 1) has none; a missing day is in '
    'neither. For a missing day, two columns and other forms see '
    'https://hniedner.github.io/datatables-backend/databases/#asyncpg-sends-the-day-9999-12-31-as-infinity'
)
#: What stands around the line to write, by the operator it replaces: {0} is the column
_AROUND: dict[object, str] = {
    operators.is_distinct_from: 'or_({0}.is_(None), {1})',
    operators.not_in_op: '{1} (and a {0}.not_in() of the other values beside it)',
}
#: The days that no time zone moves to an end
_FIRST_USUAL, _LAST_USUAL = date.min.toordinal() + 3, date.max.toordinal() - 3
#: The types of SQLAlchemy that hold no day, so that a long list of keys is not read
_NO_DAYS = (Integer, String, Numeric, Uuid)
_KINDS = ({'day'}, {'moment'}, {'zoned'})
type _ReadsAnEnd = Callable[[object], End | None]


class ToldOfTheLastDay:
    """The WARNING of one table for its limits by the last or the first day, once for each argument."""

    def __init__(self, table: str) -> None:
        self._table: str = table
        self._arguments: set[str] = set()
        #: The sources judged already: a table's never change
        self.sources: set[str] = set()

    def tell(self, argument: str) -> None:
        if argument in self._arguments:
            return
        self._arguments.add(argument)
        log.warning(
            'datatables_limit_by_the_last_day: the %s of the table over %s holds 9999-12-31 or 0001-01-01, which '
            'asyncpg sends as infinity or -infinity: rows that hold the other of the two are missed, or shown where '
            'SQL text or a source excludes the day. Compare the column alone: < date(9999, 1, 1) for what has ended, '
            '>= for what has no end; >= date(2, 1, 1) and < at the other end; in SQL text 9999-01-01 and 0002-01-01',
            argument,
            self._table,
            extra={'table': self._table, 'argument': argument},
        )


def refuse_the_last_day(
    given: Iterable[tuple[str, Limit | FromClause]],
    own: frozenset[FromClause],
    dialect: Dialect,
    told: ToldOfTheLastDay,
) -> None:
    """Raise ``SchemaError`` where one of ``given``, the app's sources and limits by their arguments' names, may show
    rows too many by the last or the first day through asyncpg. ``own``: the tables of the sources, which a limit
    reads and its subqueries may name again."""
    if dialect.driver != 'asyncpg':
        return
    for argument, limit in given:
        if not isinstance(limit, FromClause):
            _look_at_a_limit(argument, limit, own, dialect, told)
        elif argument not in told.sources:
            _look_at_a_source(argument, limit, dialect, told)
            told.sources.add(argument)


def _look_at_a_limit(
    argument: str, limit: Limit, own: frozenset[FromClause], dialect: Dialect, told: ToldOfTheLastDay
) -> None:
    condition = _with_its_params(cast('ClauseElement', select(literal(1)).where(limit).whereclause), own)
    verdicts = dict(_judged(part, dialect) for part in _parts(condition) if _holds_a_day(part, own, dialect))
    _refuse(argument, verdicts.get('shows', verdicts.get('unsure')))
    if 'misses' in verdicts or _is_written(_elements(condition, own)):
        told.tell(argument)


def _look_at_a_source(argument: str, source: FromClause, dialect: Dialect, told: ToldOfTheLastDay) -> None:
    """What the app's own select shows is its own, so only what surely shows rows too many is refused in it."""
    source = _with_its_params(source, frozenset())
    own = frozenset(filter(_is_a_table, _elements(source, frozenset())))
    settled = frozenset(part for part in _conditions_of(source) if _is_settled(argument, part, own, dialect))
    if _days_in(_elements(source, settled), dialect) or _is_written(_elements(source, frozenset())):
        told.tell(argument)


def _is_settled(argument: str, part: ClauseElement, own: frozenset[FromClause], dialect: Dialect) -> bool:
    """Whether ``part`` of a source holds no day, or is right by it."""
    if not _holds_a_day(part, own, dialect):
        return True
    verdict, line = _judged(part, dialect)
    _refuse(argument, line if verdict == 'shows' else None)
    return verdict == 'right'


def _refuse(argument: str, line: str | None) -> None:
    if line is not None:
        raise SchemaError(
            f'{argument} compares with 9999-12-31 or 0001-01-01, the last and the first day there are, which asyncpg '
            f'sends as infinity and -infinity: it may show rows that it is to hide. {line}'
        )


# -- the parts of a limit and of a source ---


def _elements(condition: ClauseElement, own: frozenset[ClauseElement]) -> Iterator[ClauseElement]:
    """Everything in ``condition`` and the tables of its columns, which it may join, but for ``own``."""
    waiting, seen = [condition], set[ClauseElement](own)
    while waiting:
        element = waiting.pop()
        if element not in seen:
            seen.add(element)
            yield element
            waiting.extend(chain(element.get_children(), filter(_is_a_table, (getattr(element, 'table', None),))))


def _with_its_params[Condition: ClauseElement](condition: Condition, own: frozenset[FromClause]) -> Condition:
    """``condition`` with what ``.params()`` gave a statement in it in the place of each name, where SQLAlchemy 2.0 puts
    it and 2.1 does not. The outermost one's counts, and one name has one value (``shared_names``)."""
    given = dict(chain.from_iterable(params_of(each).items() for each in reversed([*_elements(condition, own)])))

    def fill(bind: BindParameter[object]) -> None:
        if bind.key in given:
            bind.value = given[bind.key]

    options = {'maintain_key': True, 'detect_subquery_cols': True, 'stop_on': own}
    return cloned_traverse(condition, options, {'bindparam': fill}) if given else condition


def _is_a_table(element: object) -> TypeGuard[FromClause]:
    return isinstance(element, FromClause) and not isinstance(element, functions.FunctionElement)


def _parts(condition: object) -> Iterator[ClauseElement]:
    """The conditions that ``condition`` joins by AND and OR alone: where none shows a row too many, it shows none."""
    held = _bare(condition)
    if class_of(held) is BooleanClauseList and cast('BooleanClauseList', held).operator in _JOINS:
        yield from chain.from_iterable(map(_parts, cast('Iterable[object]', cast('BooleanClauseList', held).clauses)))
    elif held is not None:
        yield cast('ClauseElement', held)


def _conditions_of(source: object) -> Iterator[ClauseElement]:
    """The parts of each condition that the selects and the joins of ``source`` put its rows under."""
    if isinstance(source, AliasedReturnsRows | FromGrouping | SelectStatementGrouping):
        yield from _conditions_of(cast('object', source.element))
    elif isinstance(source, Join):
        yield from chain(_parts(source.onclause), _conditions_of(source.left), _conditions_of(source.right))
    elif isinstance(source, CompoundSelect):
        yield from chain.from_iterable(map(_conditions_of, cast('Iterable[object]', source.selects)))
    elif isinstance(source, Select):
        held = cast('Select[int]', source)
        yield from chain(_parts(held.whereclause), chain.from_iterable(map(_conditions_of, held.get_final_froms())))


def _bare(element: object) -> object:
    while isinstance(element, Grouping | Label):
        element = cast('object', element.element)
    return element


# -- the values ---


def _sent_as_infinity(value: object) -> End | None:
    """The end that asyncpg sends ``value`` for: a day, or the one moment, by UTC where it has a zone."""
    return _MOMENTS.get(_in_utc(value)) if isinstance(value, datetime) else _on_an_end(value)


def _on_an_end(value: object) -> End | None:
    return _DAYS.get(value.toordinal()) if isinstance(value, date) else None


def _may_be_an_end(value: object) -> End | None:
    """The same where nobody can tell what stands beside ``value``: any moment of the day, which is the day itself
    beside a column of days."""
    return _sent_as_infinity(value) or _on_an_end(value)


def _in_utc(value: datetime) -> datetime:
    try:
        return (value if value.tzinfo is None else value.astimezone(UTC)).replace(tzinfo=None)
    except (OverflowError, ValueError):  # past the end in UTC, or of a zone that has no offset
        return value.replace(tzinfo=None)


def _holds_a_day(part: ClauseElement, own: frozenset[FromClause], dialect: Dialect) -> bool:
    """Whether ``part`` holds the last or the first day: beside a column of days any moment of it, and beside one of
    moments that alone which asyncpg sends as infinity."""
    compared = _compared_in(part)
    alone = all(isinstance(each, ColumnClause | BindParameter) or class_of(each) in _NOW for each in compared)
    reads = _READS.get(_kind_of_columns(compared, dialect), _may_be_an_end) if alone else _may_be_an_end
    return bool(_days_in(_elements(part, own), dialect, reads))


def _kind_of_columns(compared: Iterable[object], dialect: Dialect) -> str | None:
    kinds = {_kind(stored_on(each.type, dialect)) for each in compared if _is_a_column(each)}
    return kinds.pop() if len(kinds) == 1 else None


def _compared_in(part: object) -> list[object]:
    if not isinstance(part, BinaryExpression):
        return []
    left, right = _bare(part.left), _bare(part.right)
    return [left, *map(_bare, cast('Iterable[object]', getattr(right, 'clauses', (right,))))]


#: What reads an end beside a column, by its kind
_READS: dict[str | None, _ReadsAnEnd] = {'day': _on_an_end, 'moment': _sent_as_infinity, 'zoned': _sent_as_infinity}


def _days_in(elements: Iterable[ClauseElement], dialect: Dialect, end_of: _ReadsAnEnd = _may_be_an_end) -> set[int]:
    """The ``id()`` of each value among ``elements`` that is the last or the first day, by ``end_of``."""
    binds = (cast('BindParameter[object]', each) for each in elements if isinstance(each, BindParameter))
    return {id(bind) for bind in binds if any(map(end_of, _sent(bind, dialect)))}


def _is_written(elements: Iterable[ClauseElement]) -> bool:
    """Whether SQL text among ``elements`` holds one of the days as it is mostly written."""
    texts = ''.join(text_of(element) for element in elements if is_text(element))
    return '9999-12-31' in texts or '0001-01-01' in texts


def _sent(bind: BindParameter[object], dialect: Dialect) -> list[object]:
    """The values asyncpg is given for ``bind``. A function's is not asked: it may give another one to the query."""
    if bind.callable is not None or isinstance(bind.type, _NO_DAYS):
        return []
    try:
        sent = sent_as(bind, bind.value, dialect) if any(map(is_of_the_app, types_within(bind.type))) else bind.value
    except Exception:  # what the type does not take, which SQLAlchemy raises for as it sends it
        return []
    return list(chain.from_iterable(map(_listed, _listed(sent))))


def _listed(value: object) -> Collection[object]:
    return cast('Collection[object]', value) if isinstance(value, list | tuple | set | frozenset) else (value,)


# -- the shapes ---


def _judged(part: ClauseElement, dialect: Dialect) -> tuple[Verdict, str]:
    """What ``part``, which holds the last or the first day, comes to, and what to write in its place."""
    if not isinstance(part, BinaryExpression):
        return 'unsure', _ELSE
    comparison = cast('BinaryExpression[object]', part)
    left, right, operator = _bare(comparison.left), _bare(comparison.right), cast('object', comparison.operator)
    turned = _TURNED.get(operator, operator)
    found = _between if operator in _BETWEEN else _compared
    return found(left, operator, right, dialect) or _compared(right, turned, left, dialect) or ('unsure', _ELSE)


def _compared(one: object, operator: object, other: object, dialect: Dialect) -> tuple[Verdict, str] | None:
    """``column <operator> day``, and ``coalesce(column, day)`` beside a usual day."""
    if _is_open_ended(one, dialect):
        return ('right', '') if operator in _ORDERS and _is_usual(other, dialect) else None
    end = _end_beside(one, other, dialect)
    verdict = _VERDICTS.get((end, operator))
    return verdict and (verdict, _line(cast('ColumnClause[object]', one), operator, end, dialect))


def _between(one: object, _: object, pair: object, dialect: Dialect) -> tuple[Verdict, str] | None:
    """``column.between(day, last)``, and a usual day between two columns, open-ended or not."""
    bounds = [_bare(each) for each in cast('Iterable[object]', getattr(pair, 'clauses', ()))]
    fits = _bounds_a_column if _is_a_column(one) else _is_between_columns
    right = len(bounds) == len(_ENDS) and all(map(fits, bounds, _ENDS, repeat(one), repeat(dialect)))
    return ('right', '') if right else None


def _bounds_a_column(bound: object, end: End, column: object, dialect: Dialect) -> bool:
    return _is_usual(bound, dialect) or _end_beside(column, bound, dialect) == end


def _is_between_columns(bound: object, _: End, day: object, dialect: Dialect) -> bool:
    known = _is_usual(bound, dialect) or _is_a_column(bound) or _is_open_ended(bound, dialect)
    return known and _is_usual(day, dialect)


def _is_a_column(element: object) -> TypeGuard[ColumnClause[object]]:
    return isinstance(element, ColumnClause) and not element.is_literal


def _is_open_ended(element: object, dialect: Dialect) -> bool:
    """Whether it is ``coalesce(column, last)``, or the first: beyond every usual day as infinity and as itself."""
    if class_of(element) is not functions.coalesce:
        return False
    column, *others = map(_bare, cast('Iterable[object]', cast('functions.coalesce[object]', element).clauses))
    values = _values(others[0], dialect) if len(others) == 1 else []
    return _is_a_column(column) and len(values) == 1 and _on_an_end(values[0]) is not None


def _is_usual(element: object, dialect: Dialect) -> bool:
    """Whether it is today, or one day or moment that no time zone moves to an end."""
    values = _values(element, dialect)
    return class_of(element) in _NOW or (len(values) == 1 and _FIRST_USUAL <= _ordinal(values[0]) <= _LAST_USUAL)


def _ordinal(value: object) -> int:
    return value.toordinal() if isinstance(value, date) else 0


def _end_beside(column: object, element: object, dialect: Dialect) -> End | None:
    """The end that ``element`` is beside ``column``, where both are days, or moments with a zone or without: of two
    unlike ones the database moves one."""
    values = list(filter(None, _values(element, dialect)))
    end = _one_end(values)
    if end is None or not _is_a_column(column):
        return None
    types = column.type, cast('BindParameter[object]', element).type
    kinds = {_kind(stored_on(each, dialect)) for each in types}.union(map(_kind_of, values))
    return end if kinds in _KINDS else None


def _one_end(values: Iterable[object]) -> End | None:
    ends = {end for value in values if (end := _sent_as_infinity(value))}
    return next((end for end in _ENDS if ends == {end}), None)


def _kind(stored: object) -> str | None:
    if isinstance(stored, DateTime):
        return 'zoned' if stored.timezone else 'moment'
    return 'day' if isinstance(stored, Date) else None


def _kind_of(value: object) -> str | None:
    if isinstance(value, datetime):
        return 'moment' if value.tzinfo is None else 'zoned'
    return 'day' if isinstance(value, date) else None


def _values(element: object, dialect: Dialect) -> list[object]:
    """The values of a parameter that is sent as it is: no type of the app's writes SQL around it, nor SQLAlchemy the
    value into the SQL."""
    if not isinstance(element, BindParameter):
        return []
    bind = cast('BindParameter[object]', element)
    return [] if bind.literal_execute or defines(bind.type, _WRITES_SQL) else _sent(bind, dialect)


def _line(column: ColumnClause[object], operator: object, end: End | None, dialect: Dialect) -> str:
    """The line to write in place of ``column <operator> day``."""
    kind = _kind(stored_on(column.type, dialect))
    sign, day = ('<', '9999, 1, 1') if end == 'last' else ('>=', '2, 1, 1')
    made = {'day': f'date({day})', 'moment': f'datetime({day})', 'zoned': f'datetime({day}, tzinfo=UTC)'}.get(str(kind))
    line = _AROUND.get(operator, '{1}').format(column.name, f'{column.name} {sign} {made}')
    return f'Write {line}, which is right for every row'
