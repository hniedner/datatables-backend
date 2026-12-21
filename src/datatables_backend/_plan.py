"""A request checked against the declared columns, as typed filters every backend compiles the same way.

What the user can get wrong is found here and while a backend builds its query, before anything runs, as an
``InvalidFilterError`` with a reason that never quotes their input. No mistake stops the checking: each is kept in a
``Mistakes`` collector, and the one that decides the answer is raised when the build is complete.
"""

from __future__ import annotations

from collections.abc import Callable
from collections.abc import Iterable
from collections.abc import Mapping
from collections.abc import Sequence
from collections.abc import Set as AbstractSet
from collections.abc import Sized
from dataclasses import dataclass
from dataclasses import field
from dataclasses import replace
from datetime import date
from datetime import time
from datetime import timedelta
from decimal import Decimal
from decimal import InvalidOperation
from fractions import Fraction
from functools import partial
import html
import logging
import math
from numbers import Real
import re
import struct
import sys
from typing import Literal
from typing import assert_never
from typing import cast
from typing import get_args
import unicodedata

from .cache import KeptList
from .cache import check_at_least_one
from .columns import Column
from .columns import ColumnType
from .columns import FullTextSearch
from .columns import VectorSearch
from .columns import VectorType
from .protocol import ALL_ROWS
from .protocol import BuilderCriterion
from .protocol import BuilderGroup
from .protocol import BuilderLists
from .protocol import Condition
from .protocol import DTColumn
from .protocol import DTOrder
from .protocol import DTParams
from .protocol import DTResponse
from .protocol import ErrorCode
from .protocol import GroupedSearch
from .protocol import InvalidFilterError
from .protocol import ListOption
from .protocol import PaneLists
from .protocol import PaneOption
from .protocol import SchemaError
from .protocol import Search
from .protocol import values_taken

log = logging.getLogger('datatables_backend')

# The reasons. Each is written for the person at the table, in plain words: what is wrong, and what to do about it
# as far as that is known here. A reason never holds what they typed (PRD-E4): it names a column only by its
# declared name, and a limit only when the server holds it. The reasons with a column's name are built where they
# are raised.
SEARCH_CONTROL_CHARACTER = (
    'The search box holds an invisible control character, such as a tab. Delete its text and type it again.'
)
SEARCH_REGEX = 'The search box does not take regular expressions. Search for plain text.'
# Only a client that builds its own request sends a list here, so this one tells the integrator what to send
SEARCH_VALUES = 'The search box takes text, not a list of values. Send the text as the search value.'
NO_SEARCHABLE_COLUMN = (
    'No column of this table can be searched from the search box. Clear it and use a column filter instead.'
)
# A fixed or grouped search is set by the page's code, not typed, so these tell whoever wrote the page (PRD-F46)
FIXED_CONTROL_CHARACTER = (
    'A fixed or grouped search set by the page holds an invisible control character, such as a tab. Remove it from '
    'that search.'
)
FIXED_NO_SEARCHABLE_COLUMN = (
    'No column of a fixed or grouped search set by the page can be searched for text. Remove that search, or give it '
    'columns that can be.'
)
# The bounds of a request's structure (PRD-F38). A request beyond one is refused as a whole, before it is read further
MAX_DEPTH = 8  # groups of a SearchBuilder tree, the root counted as 1
MAX_CRITERIA = 64  # in the whole tree
MAX_LIST_VALUES = 256  # in one categorical filter or `multi_values` list
MAX_VALUES = 512  # in all the lists of one request
MAX_COLUMN_SEARCHES = 64  # column searches that hold a value
#: The budget of conditions of one request (PRD-C17): one word on one column, one list value and one range each count
#: one. Measured in docs/decisions/005: a request of this many is answered by every supported database.
MAX_CONDITIONS = 960
# The bounds of a value and of search text (PRD-F14)
MAX_VALUE_LENGTH = 255  # code points of any value the client sends, as sent (a SearchBuilder value as PRD-F27 reads it)
MAX_SEARCH_WORDS = 16  # counted after the split; a word that reduces to nothing is not counted
SEARCH_DEPTH = f'The search builder nests more than {MAX_DEPTH} groups. Nest at most {MAX_DEPTH} groups.'
SEARCH_CRITERIA = f'The search builder holds more than {MAX_CRITERIA} criteria. Use at most {MAX_CRITERIA} criteria.'
TOO_MANY_VALUES = f'The filters hold more than {MAX_VALUES} values in all. Remove some values.'
TOO_MANY_COLUMN_SEARCHES = f'The request searches more than {MAX_COLUMN_SEARCHES} columns. Clear some column searches.'
SEARCH_TOO_LONG = (
    f'The search text holds more than {MAX_VALUE_LENGTH} characters. Shorten it to at most {MAX_VALUE_LENGTH}.'
)
SEARCH_TOO_MANY_WORDS = (
    f'The search text holds more than {MAX_SEARCH_WORDS} words. Search for at most {MAX_SEARCH_WORDS} words.'
)
REQUEST_TOO_LARGE = (
    f'The request is too large: it holds more than {MAX_CONDITIONS} conditions (each search word counts once per '
    'column searched, each selected value and each range once). Search for fewer words, search fewer columns, or '
    'select fewer values.'
)
SORT_NOT_OFFERED = 'The table was asked to sort by a column the server does not offer. Sort by another column.'
FILTER_NOT_OFFERED = 'A filter is on a column the server does not offer. Remove that filter.'
_HOLDS: Mapping[ColumnType, str] = {
    'string': 'text',
    'number': 'numbers',
    'date': 'dates',
    'boolean': 'true or false',
}

#: Every mistake a user can make, by the fixed name it is logged under: the ``errorCode`` it is answered with, and
#: its step in the order that decides which of a request's mistakes is answered (PRD-E3). The names are stable
#: from 1.0 (docs/usage.md). ``parse_request`` logs a malformed request under two more:
#: ``datatables_request_malformed`` and ``datatables_length_refused``.
MISTAKES: Mapping[str, tuple[ErrorCode, int]] = {
    'datatables_control_character': ('invalid_character', 1),
    'datatables_tree_too_deep': ('invalid_filter', 1),
    'datatables_too_many_criteria': ('invalid_filter', 1),
    'datatables_list_too_long': ('invalid_filter', 1),
    'datatables_too_many_values': ('invalid_filter', 1),
    'datatables_too_many_column_searches': ('invalid_filter', 1),
    'datatables_value_too_long': ('value_too_long', 1),
    'datatables_too_many_words': ('too_many_words', 1),
    'datatables_request_too_large': ('request_too_large', 1),  # last of step 1: it is checked after all the others
    'datatables_number_unreadable': ('invalid_number', 2),
    'datatables_number_too_large': ('invalid_number', 2),  # too large for a float: no column reads it (PRD-E3)
    'datatables_date_unreadable': ('invalid_date', 2),
    'datatables_number_out_of_range': ('invalid_number', 3),
    'datatables_date_out_of_range': ('invalid_date', 3),
    'datatables_name_not_declared': ('invalid_filter', 4),
    'datatables_order_refused': ('invalid_filter', 4),
    'datatables_search_refused': ('invalid_filter', 4),  # a column, or a kind of match, the declaration does not allow
    'datatables_no_searchable_column': ('invalid_filter', 4),
    'datatables_regex_refused': ('invalid_filter', 4),
    'datatables_values_refused': ('invalid_filter', 4),  # a list of values where none belongs
    'datatables_condition_refused': ('invalid_filter', 4),
    'datatables_value_surplus': ('invalid_filter', 4),  # more values than the condition takes
    'datatables_boolean_unreadable': ('invalid_filter', 4),
    'datatables_uuid_unreadable': ('invalid_filter', 4),  # a value of a SQL `Uuid` column that is no UUID
    'datatables_page_out_of_range': ('page_out_of_range', 5),
    'datatables_all_rows_refused': ('page_out_of_range', 5),  # more rows match than `length` -1 is answered with
}


def mistake(event: str, reason: str, column: Column | None = None) -> InvalidFilterError:
    """The user's mistake ``event``, to raise inside ``Mistakes.part``. ``column`` is named in the log, so it must
    be a declared one."""
    code, step = MISTAKES[event]
    return InvalidFilterError(reason, code=code, step=step, event=event, column=column.name if column else None)


class Mistakes:
    """The user's mistakes in one request.

    The plan and a backend's build run each part of the request (an order entry, a search, a criterion, a clause)
    inside ``part()``. A mistake raised there is kept and the part is left out of what is built, whole, so nothing
    built later holds half of it; the other parts are still checked. ``raise_first`` is the only way a mistake leaves
    the build: it raises the one of the lowest step, and of those the first found.
    """

    def __init__(self) -> None:
        self._found: list[InvalidFilterError] = []

    def part(self) -> Mistakes:
        """The ``with`` of one part: it keeps an ``InvalidFilterError`` raised inside it and lets any other exception
        go."""
        return self

    def __enter__(self) -> None:
        return None

    def __exit__(self, exc_type: object, exc: BaseException | None, traceback: object) -> bool:
        """Declared ``-> bool``, which is why this is a class and not a ``@contextmanager`` generator: a type checker
        takes such a ``with`` to possibly swallow an exception, so it reads the code after ``with mistakes.part():
        return ...`` as reachable. A generator's ``__exit__`` is typed ``bool | None``, which it takes to never
        swallow, and it calls that code unreachable."""
        if isinstance(exc, InvalidFilterError):
            self._found.append(exc)
            return True
        return False

    def raise_first(self) -> None:
        if self._found:
            raise min(self._found, key=lambda found: found.step)


def refused(params: DTParams, found: InvalidFilterError) -> DTResponse:
    """The answer to the user's mistake, logged once: never their text, and a column only by its declared name."""
    log.warning(found.event, extra={'error_code': found.code, 'column': found.column})
    return DTResponse(draw=params.draw, error=str(found), errorCode=found.code)


def refused_with_counts(
    params: DTParams, found: InvalidFilterError, total: int, filtered: int, bounded: bool | None = None
) -> DTResponse:
    """``refused``, carrying the real counts, and whether the filtered count is bounded where the table bounds it
    (PRD-C20): a page the counts decided, which a client can still offer a way back from (PRD-C12)."""
    counts = {'recordsTotal': total, 'recordsFiltered': filtered, 'recordsFilteredBounded': bounded}
    return refused(params, found).model_copy(update=counts)


def too_many_rows(
    params: DTParams, total: int, filtered: int, maximum: int, bounded: bool | None = None
) -> DTResponse | None:
    """The refusal of a request for all rows (``length`` -1) when more than ``maximum`` match from ``start``, with
    the counts (PRD-C12); None for one whose rows fit, one past the end (PRD-C3) and any other length. All rows are
    never cut short: with paging off, the rows past a cut could not be reached. So a ``bounded`` count (PRD-C20), whose
    ``filtered`` is the bound and not every match, refuses them from any ``start`` before it, and the text names the
    smaller of the two numbers, which is then the most rows all rows are answered for. The text offers no page length,
    which a table with paging off does not have."""
    if params.length != ALL_ROWS or params.start >= filtered:
        return None
    if bounded:
        maximum = min(maximum, filtered)
    elif filtered - params.start <= maximum:
        return None
    found = mistake(
        'datatables_all_rows_refused',
        f'This table shows all its rows only when at most {maximum:,} match. Narrow the search so fewer rows match.',
    )
    return refused_with_counts(params, found, total, filtered, bounded)


def check_max_filtered_count(max_filtered_count: object) -> int | None:
    """``max_filtered_count``, None (every match is counted) or a whole number of at least 1: a setting of the
    server, raised when the table is built (PRD-C20)."""
    if max_filtered_count is None:
        return None
    return check_at_least_one('max_filtered_count', max_filtered_count, 'the most matches a search counts, or None')


def bounded_count(counted: int, bound: int | None, *, filters: bool) -> tuple[int, bool | None]:
    """``recordsFiltered`` and ``recordsFilteredBounded`` of a filtered count that read at most ``bound`` + 1 matches
    (PRD-C20): past the bound, the bound and True; else the count and False, and so whenever the request ``filters``
    nothing beyond the base filter and the scope, whose count is the total (PRD-C8). None for a table with no bound,
    whose answer has no such key."""
    if bound is None:
        return counted, None
    if filters and counted > bound:
        return bound, True
    return counted, False


def bounded_length(length: int, start: int, bound: int | None, *, filters: bool) -> int:
    """How many rows a page of ``length`` from ``start`` reads when its search's pages end at the ``bound``
    (PRD-C20): none from the bound on. A request that ``filters`` nothing is not bounded."""
    if bound is None or not filters:
        return length
    return max(0, min(length, bound - start))


_STRING_CONDITIONS = frozenset(
    {'=', '!=', 'contains', '!contains', 'starts', '!starts', 'ends', '!ends', 'null', '!null'}
)
_NUMBER_CONDITIONS = frozenset({'=', '!=', '<', '<=', '>', '>=', 'between', '!between', 'null', '!null'})
_DATE_CONDITIONS = _NUMBER_CONDITIONS | {'contains', '!contains'}
#: What a boolean takes (it holds no part to match) and what a hooked column takes (PRD-D18: a part of a transformed
#: value means nothing)
_EQUALITY_AND_EMPTY = frozenset({'=', '!=', 'null', '!null'})
#: What a string column that is analysed text only takes (PRD-D19): no whole string to equal or to anchor on
_CONTAINS_AND_EMPTY = frozenset({'contains', '!contains', 'null', '!null'})
_CONDITIONS: Mapping[ColumnType, frozenset[str]] = {
    'string': _STRING_CONDITIONS,
    'number': _NUMBER_CONDITIONS,
    'date': _DATE_CONDITIONS,
    'boolean': _EQUALITY_AND_EMPTY,
}
_BOOLEANS: Mapping[str, bool] = {'true': True, '1': True, 'false': False, '0': False}
#: The quotes that enclose a phrase, opening and closing: a word shorter than this holds no pair
_QUOTE_MARKS = 2
_DECEMBER = 12
_REGEX_SPECIAL = frozenset('.*+?[]{}()^$|')
#: The characters a categorical filter's regex may escape: the set of DataTables' ``util.escapeRegex`` (PRD-F19)
_REGEX_ESCAPED = frozenset('/.*+?|()[]{}\\$^-')
#: What counts as a space in search text (PRD-F6, PRD-F7): U+0020, LF, CR, U+2028 and U+2029
_SPACES = ' \n\r' + chr(0x2028) + chr(0x2029)
_AS_SPACE = str.maketrans(dict.fromkeys(_SPACES, ' '))
#: DataTables' smart-search split (3.1.5 ``dataTables.mjs``, :5924): a phrase is read where a word begins
_SPLIT = re.compile(r'!?["\u201C][^"\u201D]+["\u201D]|[^ ]+')
# How a number and a day are written (PRD-F25, PRD-F21, PRD-F22). `[0-9]`, not `\d`, which takes the digits of
# every script. Each pattern matches a text in one way only, so one that does not fit is refused in linear time.
#: The most digits after the decimal point a database takes in a number: PostgreSQL's `numeric` (its manual, Table 8.2,
#: https://www.postgresql.org/docs/current/datatype-numeric.html, fetched 2026-11-24); a number with more, a fraction's
#: trailing zeros not counted and zero having none, is the user's mistake, never the driver's error
_MAX_FRACTION_DIGITS = 16383
_NUMBER = re.compile(r'[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?')
_DAY = re.compile(
    r'(?P<year>[0-9]{4})-(?P<month>[0-9]{2})-(?P<day>[0-9]{2})'
    r'(?:[ T](?P<hour>[0-9]{2}):(?P<minute>[0-9]{2})(?::(?P<second>[0-9]{2})(?:\.[0-9]+)?)?)?'
)
_YEAR_OR_MONTH = re.compile(r'(?P<year>[0-9]{4})(?:-(?P<month>[0-9]{2}))?')


@dataclass(frozen=True)
class Capabilities:
    """What a backend can do with a column, which the plan needs to know to decide for every backend alike.

    ``type`` is how its filters are built. ``orderable`` says whether it can be sorted by, and ``searched`` whether it
    takes part in the global search; a number or date column that does not is one value to match in a column search
    (OpenSearch, which has no text of a number to search in), one that does is text (SQL). ``whole_string``
    says whether the column holds a whole string to match exactly, to anchor on and to compare a hook's value with: not
    a string that is analysed text only (PRD-D19, PRD-D20)."""

    type: ColumnType
    orderable: bool
    searched: bool
    whole_string: bool


@dataclass(frozen=True)
class Contains:
    """A search for a word of the user's text in one column. A hooked column is never searched for words (PRD-D17)."""

    column: Column
    value: str


@dataclass(frozen=True)
class Equals:
    """The column equals ``value``. A backend matches ``Equals()`` and reads ``type`` to tell the kinds apart, which
    narrows ``value`` to the kind's type (``AnyEquals``)."""

    column: Column


@dataclass(frozen=True)
class TextEquals(Equals):
    """A string column equals ``value``: the user's text, or whatever the column's ``search_value`` hook made of it."""

    value: object
    type: Literal['string'] = field(default='string', init=False)


@dataclass(frozen=True)
class NumberEquals(Equals):
    value: int | Decimal
    type: Literal['number'] = field(default='number', init=False)


@dataclass(frozen=True)
class BooleanEquals(Equals):
    value: bool
    type: Literal['boolean'] = field(default='boolean', init=False)


type AnyEquals = TextEquals | NumberEquals | BooleanEquals


@dataclass(frozen=True)
class OneOf:
    """A multi-select: the column equals one of ``values``, read as for ``Equals``; on a date column they are days,
    each matched as ``=`` matches a day. ``empty`` says the list also holds an empty entry, which matches a row
    without a value (PRD-F17, PRD-F20) and is never among ``values``, which may then be none at all. As with
    ``Equals``, ``type`` narrows ``values`` (``AnyOneOf``)."""

    column: Column


@dataclass(frozen=True)
class TextOneOf(OneOf):
    """``blank`` says the empty entry also matches the value ``''`` where PRD-F26's "empty" does not already, on
    OpenSearch: for a SearchPanes selection, whose empty option a form body cannot tell from ``''`` (PRD-F47), and for
    a ColumnControl list, whose empty entry stands for both (PRD-F45)."""

    values: tuple[object, ...]
    empty: bool = False
    blank: bool = False
    type: Literal['string'] = field(default='string', init=False)


@dataclass(frozen=True)
class NumberOneOf(OneOf):
    values: tuple[int | Decimal, ...]
    empty: bool = False
    type: Literal['number'] = field(default='number', init=False)


@dataclass(frozen=True)
class BooleanOneOf(OneOf):
    values: tuple[bool, ...]
    empty: bool = False
    type: Literal['boolean'] = field(default='boolean', init=False)


@dataclass(frozen=True)
class DateOneOf(OneOf):
    values: tuple[date, ...]
    empty: bool = False
    type: Literal['date'] = field(default='date', init=False)


type AnyOneOf = TextOneOf | NumberOneOf | BooleanOneOf | DateOneOf


@dataclass(frozen=True)
class Part:
    """A string column holds ``value``, the user's text: anywhere, or at its ``start`` or its ``end``. A hooked column
    takes no part to match (PRD-D18)."""

    column: Column
    value: str
    where: Literal['any', 'start', 'end']


#: How one end of a ``Range`` compares: OpenSearch's ``range`` keys, and MongoDB's operators without their ``$``
type Comparison = Literal['gte', 'gt', 'lte', 'lt']


@dataclass(frozen=True)
class Bound:
    """One end of a ``Range``."""

    value: int | Decimal
    included: bool


@dataclass(frozen=True)
class Range:
    """A number column lies between ``lower`` and ``upper``, each included or not as the condition says; either may be
    open."""

    column: Column
    lower: Bound | None
    upper: Bound | None

    def comparisons(self) -> list[tuple[Comparison, int | Decimal]]:
        """Each end that is not open as its comparison and value, the lower first: ``gte`` or ``gt``, then ``lte`` or
        ``lt``, as each end is included or not."""
        ends: tuple[tuple[Bound | None, Comparison, Comparison], ...] = (
            (self.lower, 'gte', 'gt'),
            (self.upper, 'lte', 'lt'),
        )
        return [(included if end.included else excluded, end.value) for end, included, excluded in ends if end]


@dataclass(frozen=True)
class Days:
    """A date column's day lies from ``start``, included, up to ``end``, not included; either may be open. A condition
    on a date is always whole days, so ``=`` is the day and the one after it (PRD-F21)."""

    column: Column
    start: date | None
    end: date | None


@dataclass(frozen=True)
class Empty:
    """The column has no value (PRD-F26)."""

    column: Column
    type: ColumnType


@dataclass(frozen=True)
class Not:
    """A negative condition: every row ``node`` does not match. Each backend compiles it in one place."""

    node: Contains | AnyEquals | Part | Range | Days | Empty

    @property
    def column(self) -> Column:
        return self.node.column


# -- rules every backend applies the same way ---


#: The column classes that declare what one backend reads, as a message names them (``for_one_backend``)
_FOR_ONE_BACKEND: dict[type[Column], str] = {}


def for_one_backend(kind: type[Column], described: str) -> None:
    """Record that ``kind`` declares what one backend reads, ``described`` as a message names it, so another backend
    refuses it (``one_backend``) without importing that backend."""
    _FOR_ONE_BACKEND[kind] = described


def one_backend(column: Column) -> str | None:
    """What ``column`` declares for one backend, as ``for_one_backend`` described it; None for a plain column."""
    return next((_FOR_ONE_BACKEND[kind] for kind in type(column).__mro__ if kind in _FOR_ONE_BACKEND), None)


def folds(column: Column) -> bool:
    """Whether an exact match on the column ignores case, as far as the declaration says: not when it is declared
    ``fold_case=False`` (a SearchPanes selection too, PRD-F47) or a hook transforms what is searched for, whose result
    is then sent plain and the source decides (PRD-D21, PRD-F9). A backend adds what its source's type says."""
    return column.fold_case and column.search_value is None


def value_at(document: Mapping[str, object], path: str) -> object:
    """``document[path]``, or the value at a dotted path through nested mappings (a document's sub-documents or a
    JSON source's objects); None where it is missing."""
    if path in document:
        return document[path]
    node = document
    *parents, last = path.split('.')
    for part in parents:
        child = node.get(part)
        if not isinstance(child, Mapping):
            return None
        node = cast('Mapping[str, object]', child)  # a JSON object's or a BSON document's keys are text
    return node.get(last)


#: One condition on one column
type Filter = Contains | AnyEquals | AnyOneOf | Part | Range | Days | Empty | Not


def by_kind[R](
    node: Filter,
    wrapper: Callable[[Not | Empty], R],
    text: Callable[[Contains | Part], R],
    values: Callable[[AnyEquals | AnyOneOf], R],
    ranged: Callable[[Range | Days], R],
) -> R:
    """What the family of ``node``'s kind builds of it: every backend builds a filter by its kind, and this match and
    each family of several kinds end in ``assert_never``, so a kind the plan gains and no arm handles is a type error,
    not a runtime miss."""
    match node:
        case Not() | Empty():
            return wrapper(node)
        case Contains() | Part():
            return text(node)
        case Equals() | OneOf():
            return values(node)
        case Range() | Days():
            return ranged(node)
        case _:  # pragma: no cover  # unreachable: the arms above name every kind (assert_never checks it)
            assert_never(node)


@dataclass(frozen=True)
class Group:
    """A SearchBuilder group that holds at least one criterion."""

    logic: str
    items: tuple[Filter | Group, ...]


@dataclass(frozen=True)
class Order:
    column: Column
    descending: bool


@dataclass(frozen=True)
class Plan:
    """What one request asks for: the global search with its fixed and grouped searches (PRD-F1, PRD-F46) and the
    column searches with their fixed ones (PRD-F2), whose words are nodes of their own, and the SearchBuilder tree, all
    joined by AND."""

    #: The global searches, then the column searches, then the SearchBuilder tree, each a filter of its own
    filters: tuple[Filter | Group, ...]
    order: tuple[Order, ...]
    #: The pane ``searchPanesLast`` names, by its key, and its selection, which is also one of ``filters``: its own
    #: list's counts leave it out (PRD-R8). None when it names no pane holding a value
    last_pane: tuple[str, Filter | Group] | None
    #: The app's ranked list (PRD-F48), each key once at its first place; None without one
    ranked: tuple[object, ...] | None = None

    @property
    def filtered(self) -> bool:
        """Whether the request narrows the rows beyond the table's base filter and the scope."""
        return bool(self.filters) or self.ranked is not None

    @property
    def key_descending(self) -> bool:
        """The unique key's direction, the tie-breaker of every order: its first applied entry's, ascending without
        one (PRD-O3, PRD-O4), so a descending order is the exact reverse of the ascending one."""
        return bool(self.order) and self.order[0].descending

    @property
    def by_rank(self) -> bool:
        """Whether the rows come in the ranked list's order: there is a list, and no order applies (PRD-O9)."""
        return self.ranked is not None and not self.order


def check_type(column: Column) -> None:
    """Raise ``SchemaError`` for a ``type`` that is none of the four: a ``Literal`` checks nothing at run time, and the
    table would build and then fail on a filter. The message names the column, the type written and the accepted ones;
    the name and the value are the server's, never the client's."""
    accepted = get_args(cast('object', ColumnType.__value__))  # typeshed types TypeAliasType.__value__ as Any
    check_one_of(column, 'type', column.type, accepted, 'type')


def check_one_of(column: Column, field_name: str, written: str | None, accepted: tuple[str, ...], noun: str) -> None:
    """Raise ``SchemaError`` for a ``Literal`` field written as none of ``accepted`` (``None``: not declared), naming
    the column, what was written and the accepted values, each a ``noun``."""
    if written is not None and written not in accepted:
        raise SchemaError(
            f'The column "{column.name}" declares {field_name}={written!r}, which is not a {noun}. Declare one of '
            f'{", ".join(accepted)}.'
        )


def check_name(column: Column) -> None:
    """Raise ``SchemaError`` for a ``name`` or ``field`` that is not a string, or is empty or only white space. On
    OpenSearch an empty name with no ``field`` built a table that sent an empty field name (``null`` for ``None``); on
    both backends an empty ``field`` was silently read as the name, and on SQL an empty or blank name with no ``field``,
    or a blank ``field``, was refused only as a missing column (``None`` raised SQLAlchemy's ``ArgumentError``). A name
    or ``field`` that is not a string raised ``AttributeError``: a dataclass field checks nothing at run time. The
    message says which was written."""
    name = cast('object', column.name)  # declared str, but nothing checks it at run time
    field = cast('object', column.field)
    if name is not None and not isinstance(name, str):
        raise SchemaError(f'A column is declared with name={name!r}, which is not a string. Give it a string.')
    if field is not None and not isinstance(field, str):
        raise SchemaError(
            f'The column "{name}" declares field={field!r}, which is not a string. Drop field=, or give the '
            "source's name as a string."
        )
    if not column.name or column.name.isspace():
        raise SchemaError(
            f'A column is declared with name={column.name!r}, which is empty or only white space. Give it a '
            'non-empty name.'
        )
    if column.field is not None and (not column.field or column.field.isspace()):
        raise SchemaError(
            f'The column "{column.name}" declares field={column.field!r}, which is empty or only white space. Drop '
            "field=, or give the source's name."
        )


def check_flags(column: Column) -> None:
    """Raise ``SchemaError`` for a ``searchable``, ``orderable``, ``fold_case``, ``options`` or ``many`` that is not a
    bool (``orderable`` may be ``None`` too): a dataclass field checks nothing at run time, and a truthy or falsy
    stand-in such as ``'no'`` or ``0`` would build a table that reads it as the opposite or silently as a bool."""
    flags = (
        ('searchable', column.searchable, False),
        ('orderable', column.orderable, True),
        ('fold_case', column.fold_case, False),
        ('options', column.options, False),
        ('many', column.many, False),
    )
    for name, value, may_be_none in flags:
        if not isinstance(value, bool) and not (may_be_none and value is None):
            accepted = 'True, False or None' if may_be_none else 'True or False'
            raise SchemaError(
                f'The column "{column.name}" declares {name}={value!r}, which is not a bool. Declare {accepted}.'
            )


def check_single_values(columns: Sequence[Column]) -> None:
    """Raise ``SchemaError`` for a column declared ``many=True`` on a table that reads one value per field (#489)."""
    for column in columns:
        if column.many:
            raise SchemaError(
                f'The column "{column.name}" declares many=True, which only a MongoTable takes. Remove it, or show the '
                'values from a column the table does not search, through a row hook.'
            )


def check_hook(column: Column) -> None:
    """Raise ``SchemaError`` for a ``search_value`` that cannot be called. On a string column that holds a whole
    string the table would build, and the first request that compared a search value with the column (``=``, ``!=``, a
    column search or the global search) would raise ``TypeError``, or, for a falsy value such as ``''`` or ``0``, the
    column would silently be compared by whole value with the text unchanged; on any other column the hook was already
    refused (PRD-D14, PRD-D20)."""
    if column.search_value is not None and not callable(column.search_value):
        raise SchemaError(
            f'The column "{column.name}" declares a search_value that is not callable. Pass a function that takes the '
            'search text and returns the value to compare.'
        )


def check_hook_is_searched(column: Column) -> None:
    """Raise ``SchemaError`` for a ``search_value`` on a column that is declared unsearchable. No search reaches such a
    column (a column search and a criterion on it are refused, and the global search leaves it out), so the hook would
    never run. OpenSearch holds its document id unsearchable too, but its own check says so first."""
    if column.search_value is not None and not column.searchable:
        raise SchemaError(
            f'The column "{column.name}" has a search_value hook but is declared searchable={column.searchable!r}, so '
            'no search reaches it and the hook never runs. Remove the hook, or declare the column searchable.'
        )


def check_declaration(columns: Sequence[Column], describe: Callable[[Column], Capabilities]) -> None:
    """Raise ``SchemaError`` for a declaration the table cannot answer from: no column (PRD-D1), two of one name, whose
    second would silently replace the first (PRD-D1), a ``type`` that is none of the four, an empty or blank name or
    ``field``, a flag that is not a bool, a search-value hook that cannot be called, or a search-value hook on a column
    that is no string (PRD-D14), holds no
    whole string to compare with (PRD-D20) or is declared unsearchable. The messages name only declared columns.
    ``describe`` is the backend's: SQL reads the type of a column it did not declare one for from the source."""
    if not columns:
        raise SchemaError('No column is declared. Declare at least one Column.')
    _check_names(columns)
    _check_hooks(columns, describe)


def _check_names(columns: Sequence[Column]) -> None:
    """Raise ``SchemaError`` for the first column, in order, whose type, name, flags or hook cannot be used, or whose
    name an earlier column has."""
    names: set[str] = set()
    for column in columns:
        check_type(column)
        check_name(column)
        check_flags(column)
        check_hook(column)
        if column.name in names:
            raise SchemaError(
                f'Two columns are declared with the name "{column.name}". Give each its own name: '
                'Column(name, field=...) reads one field under another name.'
            )
        names.add(column.name)


def _check_hooks(columns: Sequence[Column], describe: Callable[[Column], Capabilities]) -> None:
    """Raise ``SchemaError`` for the first column, in order, whose ``search_value`` hook the column cannot take."""
    for column in columns:
        if column.search_value is None:
            continue
        able = describe(column)
        if able.type != 'string':
            raise SchemaError(
                f'The column "{column.name}" has a search_value hook but is a {able.type} column. Only a string column '
                'takes one: remove the hook.'
            )
        if not able.whole_string:
            # On an unsearchable column a keyword field would only lead to ``check_hook_is_searched``: say the one fix
            fix = (
                'Declare it text="keyword" or "text+keyword", or remove the hook.'
                if column.searchable
                else 'Remove the hook.'
            )
            raise SchemaError(
                f'The column "{column.name}" has a search_value hook but holds analysed text only, which a hook '
                f'compares by equality. {fix}'
            )
        check_hook_is_searched(column)


def declared_key(columns: Sequence[Column], key: str | Sequence[str]) -> tuple[Column, ...]:
    """The declared columns a table's ``unique_key`` names (PRD-D11), one name or several. Raises ``SchemaError`` for an
    empty key or a name that is no declared column. The messages name only what the server declared."""
    names = (key,) if isinstance(key, str) else tuple(key)
    if not any(names):  # `()` and `''` alike
        raise SchemaError(
            f'unique_key={key!r} names no column. Name at least one declared column whose values are unique.'
        )
    by_name = {column.name: column for column in columns}
    if unknown := [name for name in names if name not in by_name]:
        raise SchemaError(
            f'unique_key names {", ".join(map(repr, unknown))}, which no declared column has as its name. Name a '
            'declared column: unique_key reads the name the column is declared with, not its field.'
        )
    return tuple(by_name[name] for name in names)


def plan(
    params: DTParams,
    columns: Sequence[Column],
    describe: Callable[[Column], Capabilities],
    mistakes: Mistakes,
    ranked: tuple[object, ...] | None = None,
) -> Plan:
    """Check ``params`` against ``columns`` and return what it asks for. ``describe`` says what the backend can do
    with a column, so that a skip or a refusal is decided here, for every backend alike. One refusal is left to a
    backend, which alone knows what it needs: SQL's of a whole number its column cannot hold or be compared with.
    ``ranked`` is the app's list as ``ranked_keys`` returns it; each of its keys takes one condition of the budget.

    It raises nothing for the user's mistakes: a name that is not declared, a sort or search the declaration does not
    allow, a regex, a control character, a SearchBuilder condition the column's type does not take or a value it
    cannot read are kept in ``mistakes``, and the plan holds only the parts that had none. The caller builds its
    query from it and then calls ``mistakes.raise_first()``, before anything runs.
    """
    declared = {column.name: column for column in columns}
    order = _orders(params, declared, describe, mistakes)
    global_searches = _global_searches(params, declared, describe, mistakes)
    column_searches, listed, searched = _column_searches(params, declared, describe, mistakes)
    by_origin = _by_origin(params, declared)
    selections = _pane_selections(params, by_origin, describe, mistakes, (listed, searched))
    column_searches += selections.values()
    last = params.searchPanesLast
    last_pane = (last, selections[last]) if last is not None and last in selections else None
    search_builder = None
    if params.searchBuilder:
        with mistakes.part():
            _within_the_bounds(params.searchBuilder)  # before `_node` recurses into it
            search_builder = _node(params.searchBuilder, by_origin, describe, mistakes)
    filters = (*global_searches, *column_searches, *([search_builder] if search_builder is not None else []))
    # Of step 1, before any mistake a build finds: build none (PRD-C17)
    if _too_many_conditions(filters, mistakes, keys=len(ranked or ())):
        return Plan(filters=(), order=tuple(order), last_pane=None, ranked=ranked)
    return Plan(filters=filters, order=tuple(order), last_pane=last_pane, ranked=ranked)


def resolved_name(requested: DTColumn, declared: Mapping[str, Column]) -> str:
    """The name of the declared column a request column is: the one its ``name`` names, else the one its ``data``
    names (PRD-P15). With neither declared, its own key, which no declared column has."""
    for name in (requested.name, requested.data):
        if name in declared:
            return name
    return requested.key


def _by_origin(params: DTParams, declared: Mapping[str, Column]) -> Mapping[str, Column]:
    """The declared columns by the names a SearchBuilder ``origData`` may use (PRD-D6): the ``data`` of a request
    column names the declared column the first request column with that ``data`` is (PRD-P15), and any other name
    the declared column of that name. A ``data`` whose column resolves to none is itself undeclared, so it stays
    unknown."""
    found = dict(declared)
    seen: set[str] = set()
    for requested in params.columns:
        if requested.data and requested.data not in seen:
            seen.add(requested.data)
            if (column := declared.get(resolved_name(requested, declared))) is not None:
                found[requested.data] = column
    return found


def _hooked(column: Column, text: str) -> object:
    """``text`` as ``column`` compares it: through its ``search_value`` hook when it has one (PRD-D14). The result is
    whatever the hook returns, so it is an ``object`` here."""
    return text if column.search_value is None else column.search_value(text)  # a hook may be false as a bool


def _orders(
    params: DTParams, declared: Mapping[str, Column], describe: Callable[[Column], Capabilities], mistakes: Mistakes
) -> list[Order]:
    """The entries of the request's order, in order. An entry is left out when it is skipped, when it is a mistake
    (kept in ``mistakes``), or when an earlier entry already sorts by its field."""
    order: list[Order] = []
    for item in params.order:
        with mistakes.part():
            if (entry := _order_entry(item, params.columns[item.column], declared, describe)) is None:
                continue  # skipped, without a word: DataTables sends its default order on every request
            # A field sorts by its first entry, also when two declared columns read it
            if all(entry.column.source != earlier.column.source for earlier in order):
                order.append(entry)
    return order


def _column_searches(
    params: DTParams,
    declared: Mapping[str, Column],
    describe: Callable[[Column], Capabilities],
    mistakes: Mistakes,
) -> tuple[list[Filter | Group], int, int]:
    """The filters of the column searches and ColumnControl's entries, in the order PRD-E3 reads them; one with a
    mistake (kept in ``mistakes``) or with nothing to add is left out. Also the values their lists hold and the column
    searches they are, which PRD-F38 bounds together with the SearchPanes panes."""
    column_searches: list[Filter | Group] = []
    listed = 0
    parts = _column_parts(params, declared, mistakes)
    for key, part in parts:
        with mistakes.part():
            if isinstance(part, BuilderCriterion):
                built = _criterion(part, declared, describe)
            else:
                listed = _within_the_list_size(_list_size(part), declared.get(key), listed)
                built = _column_filter(part, key, declared, describe)
            if built is not None:
                column_searches.append(built)
    return column_searches, listed, len(parts)


def _pane_selections(
    params: DTParams,
    declared: Mapping[str, Column],
    describe: Callable[[Column], Capabilities],
    mistakes: Mistakes,
    held: tuple[int, int],
) -> dict[str, Filter | Group]:
    """The filters of SearchPanes' panes that hold a value, by pane key, each the list of its values (PRD-F47), after
    the column searches in PRD-E3's order. ``declared`` names the columns by a request column's ``data`` as for an
    ``origData`` (PRD-D6). A pane counts as a list and as one of the column searches PRD-F38 bounds; ``held`` is the
    values the column searches list and the column searches there are."""
    listed, searched = held
    panes = [(key, values) for key, values in params.searchPanes.items() if values]
    if searched + len(panes) > MAX_COLUMN_SEARCHES:
        with mistakes.part():
            raise mistake('datatables_too_many_column_searches', TOO_MANY_COLUMN_SEARCHES)
        return {}
    selections: dict[str, Filter | Group] = {}
    for key, values in panes:
        with mistakes.part():
            column = declared.get(key)
            texts = [value for value in values if value is not None]
            _no_control_character(texts, column)
            _within_the_length(texts, column, search=False)
            listed = _within_the_list_size(len(values), column, listed)
            selections[key] = _pane(values, _filterable(declared.get(key)), describe)
    return selections


def _pane(values: Sequence[str | None], column: Column, describe: Callable[[Column], Capabilities]) -> AnyOneOf:
    """A pane's values as the list of exact values it selects: compared as sent, through the column's hook, with no
    case folding (PRD-F47, PRD-D21). ``''`` and ``None`` are the empty option."""
    held = [value for value in values if value]
    return _exact_list(held, replace(column, fold_case=False), describe(column), len(held) < len(values), blank=True)


def _column_filter(
    part: Search,
    key: str,
    declared: Mapping[str, Column],
    describe: Callable[[Column], Capabilities],
) -> Filter | Group | None:
    """The filter of one column search. It checks the control characters and the bounds first, since they come before
    every refusal of step 4 (PRD-E3), then the column."""
    if isinstance(part, _FixedTerm) and has_control_character([part.value]):
        raise mistake('datatables_control_character', FIXED_CONTROL_CHARACTER, declared.get(key))
    _no_control_character([part.value, *(part.multi_values or [])], declared.get(key))
    _within_the_bounds_of(part, declared.get(key), describe)  # before step 4 can hide them
    column = _filterable(declared.get(key))
    return _column_search(part, column, describe(column))


def _node(
    item: BuilderGroup | BuilderCriterion,
    declared: Mapping[str, Column],
    describe: Callable[[Column], Capabilities],
    mistakes: Mistakes,
) -> Filter | Group | None:
    """The filter of a SearchBuilder group or criterion. A criterion with a mistake (kept in ``mistakes``) is left
    out, like an empty group, which adds nothing. The recursion is as deep as the tree, which ``_within_the_bounds``
    checked."""
    if isinstance(item, BuilderCriterion):
        with mistakes.part():
            return _criterion(item, declared, describe)
        return None
    children = (_node(child, declared, describe, mistakes) for child in item.criteria)
    built = [part for part in children if part is not None]
    if not built:
        return None  # an empty group adds nothing
    return built[0] if len(built) == 1 else Group(item.logic, tuple(built))


def _too_many_conditions(parts: Sequence[Filter | Group], mistakes: Mistakes, keys: int) -> bool:
    """Whether the request, with the ``keys`` of a ranked list, is over ``MAX_CONDITIONS`` conditions, a mistake then
    kept in ``mistakes``. It runs last, so that within step 1 every other mistake is found first (PRD-E3). A part left
    out for a mistake is not counted: such a request is answered with that mistake, and with this one once it is
    fixed."""
    if keys + sum(_conditions(part) for part in parts) <= MAX_CONDITIONS:
        return False
    with mistakes.part():
        raise mistake('datatables_request_too_large', REQUEST_TOO_LARGE)
    return True


def ranked_key_column[K](key: Sequence[K], name: str = 'ranked') -> K:
    """The one column of a table's unique key that a ranked list, or the nearest rows of a query vector (``name``), is
    matched on (PRD-F48, PRD-F49).

    Raises:
        ValueError: the key has several columns.
    """
    if len(key) != 1:
        raise ValueError(
            f"{name} needs a unique key of one column, and this table's has {len(key)}: declare unique_key= with one "
            'column whose values are unique for every row.'
        )
    return key[0]


def ranked_keys(ranked: object, key_of: Callable[[int, object], object]) -> tuple[object, ...]:
    """The app's ranked list (PRD-F48) as each key once, at its first place, in the form the backend ranks the rows
    by. ``key_of`` is the backend's word on one key and its place in the list: that form, which is hashable, or
    ``TypeError`` or ``ValueError`` for a key the key column cannot hold. Duplicates are removed in that form, so two
    spellings of one key are one key, and no key is hashed as the app passed it (PRD-O9).

    Raises:
        TypeError: the list is no sequence or is text or bytes, or a key is None or is refused.
        ValueError: a key is refused, or more than ``MAX_LIST_VALUES`` keys are left once duplicates are removed.
    """
    keys = _ranked_sequence(ranked)
    unique = tuple(dict.fromkeys(_ranked_key(place, key, key_of) for place, key in enumerate(keys)))
    if len(unique) > MAX_LIST_VALUES:
        raise ValueError(
            f'ranked holds {len(unique)} different keys, and a list holds at most {MAX_LIST_VALUES}: pass the best '
            f'{MAX_LIST_VALUES}.'
        )
    return unique


def _ranked_sequence(ranked: object) -> Sequence[object]:
    """``ranked`` as a sequence of keys; ``TypeError`` for text, bytes and anything that is no sequence: a set, whose
    order is no rank, a generator, or an array, which is none of the sequences ``collections.abc`` names."""
    name = type(ranked).__name__
    if isinstance(ranked, str | bytes | bytearray | memoryview):
        raise TypeError(f'ranked takes a list of row keys, best first, not one {name}: pass [key] for one key.')
    if not isinstance(ranked, Sequence):
        raise TypeError(
            f'ranked takes a list or a tuple of row keys, best first, and got a {name}, which is neither: pass '
            'list(...) of the keys in the order of their rank.'
        )
    return ranked


def _ranked_key(place: int, key: object, key_of: Callable[[int, object], object]) -> object:
    """A key of a ranked list in the backend's form; ``TypeError`` for None, which is no row key."""
    if key is None:
        raise TypeError(
            f'ranked[{place}] is None, which is no row key: leave a key out of the list when it has no row.'
        )
    return key_of(place, key)


def ranked_rows[R](rows: Sequence[R], ranked: Sequence[object], key_of: Callable[[R], object]) -> list[R]:
    """``rows``, read in the tie-breaker's ascending order, in the order of the ranked list (PRD-O9): each row at the
    first place of its key, and a row whose key the database matched under another spelling after every ranked row,
    in the order it was read."""
    place = {key: index for index, key in enumerate(ranked)}
    last = len(place)
    return sorted(rows, key=lambda row: place.get(key_of(row), last))


#: The largest magnitude a vector element is stored with, single precision's largest as PRD-F49 writes it: pgvector's
#: ``vector`` and the search engines' vector fields store single-precision numbers
LARGEST_VECTOR_ELEMENT = 3.4028235e38


def query_vector(
    vector: object, declaration: VectorSearch | None, *, ranked: bool
) -> tuple[VectorSearch, tuple[float, ...]]:
    """The app's query vector (PRD-F49), not None, as floats, checked against the table's declaration of its vector
    column, with that declaration. No message quotes the vector or an element of it.

    Raises:
        TypeError: the table declares no vector column; ``ranked`` is passed beside it; or the vector is no sized,
            ordered iterable of real numbers: text, bytes, a mapping, a set, an iterator, or an element that is a bool
            or no ``numbers.Real``.
        ValueError: its length is not the declared dimensions; an element is NaN, infinite or larger in magnitude
            than ``LARGEST_VECTOR_ELEMENT``, or under ``vector_type='halfvec'`` one halfvec cannot hold; or it is the
            zero vector under cosine once rounded to the type the distance is computed in.
    """
    if declaration is None:
        raise TypeError(
            'query_vector needs a table that declares a vector column: build the table with '
            'vector_search=VectorSearch(field, dimensions).'
        )
    if ranked:
        raise TypeError(
            'query_vector and ranked were both passed, and a request takes one of them: pass query_vector for the '
            'nearest rows the database finds, or ranked for the keys the app found.'
        )
    return declaration, _stored_vector(vector, declaration)


def vector_declaration(vector_search: object) -> VectorSearch | None:
    """A table's ``vector_search``, a ``VectorSearch`` or None (PRD-D25); ``TypeError`` for anything else."""
    if vector_search is None or isinstance(vector_search, VectorSearch):
        return vector_search
    raise TypeError(
        f'vector_search must be a VectorSearch, not {type(vector_search).__name__}: pass '
        'VectorSearch(field, dimensions) for the vector column.'
    )


def full_text_declaration(
    full_text_search: object, vector_search: object, builds: str
) -> FullTextSearch[object] | None:
    """A table's ``full_text_search``, a ``FullTextSearch`` beside a vector declaration, or None (PRD-F50); ``builds``
    ends the message with what the backend's callable builds from the text.

    Raises:
        TypeError: it is no ``FullTextSearch``, or it is declared without ``vector_search``.
    """
    if full_text_search is None:
        return None
    if not isinstance(full_text_search, FullTextSearch):
        raise TypeError(
            f'full_text_search must be a FullTextSearch, not {type(full_text_search).__name__}: pass '
            f'FullTextSearch(query), query building {builds}'
        )
    if vector_search is None:
        raise TypeError(
            'full_text_search is fused with the nearest rows of a query vector: build the table with vector_search too.'
        )
    return full_text_search


def read_query_text(text: object, *, declared: bool, vector: bool, ranked: bool) -> str | None:
    """The app's query text (PRD-F50), as it is fused with a query vector; None for none, and for a text that is empty
    once trimmed and that the search text's reading does not refuse. The user's mistakes in it are
    ``check_query_text``'s.

    Raises:
        TypeError: the table declares no full-text ranking, the text is no ``str``, or it is passed without a query
            vector or beside ``ranked``.
    """
    if text is None:
        return None
    _query_text_taken(text, declared=declared)
    if not cast('str', text).strip():  # an empty box: none, unless the search text's reading refuses it (answered)
        return cast('str', text) if refused_query_text(cast('str', text)) else None
    if ranked:
        raise TypeError(
            'query_text and ranked were both passed, and query_text is fused with a query_vector: pass query_vector '
            'with it, not ranked.'
        )
    if not vector:
        raise TypeError(
            'query_text is fused with the nearest rows of a query_vector, and none was passed: pass query_vector, the '
            'vector of the same words, with it.'
        )
    return cast('str', text)


def _query_text_taken(text: object, *, declared: bool) -> None:
    """``TypeError`` unless the table declares a full-text ranking and ``text`` is a ``str`` (PRD-F50)."""
    if not declared:
        raise TypeError(
            'query_text needs a table that declares its full-text ranking: build the table with '
            'full_text_search=FullTextSearch(query) beside vector_search.'
        )
    if not isinstance(text, str):
        raise TypeError(f'query_text must be a str, not {type(text).__name__}: pass the text the user typed.')


def refused_query_text(text: str) -> bool:
    """Whether the user's text is refused as the search text is: a control character, or more than
    ``MAX_VALUE_LENGTH`` code points (``check_query_text``), which wins over its being empty once trimmed."""
    return has_control_character([text]) or len(text) > MAX_VALUE_LENGTH


def check_query_text(text: str | None) -> None:
    """The user's mistakes in a query text, read as the search text is (PRD-F50, PRD-F14, PRD-F15): a control
    character, or more than ``MAX_VALUE_LENGTH`` code points; none without a text. Raise inside ``Mistakes.part``."""
    if text is None:
        return
    if has_control_character([text]):
        raise mistake('datatables_control_character', SEARCH_CONTROL_CHARACTER)
    if len(text) > MAX_VALUE_LENGTH:
        raise mistake('datatables_value_too_long', SEARCH_TOO_LONG)


#: The constant of reciprocal rank fusion, as decision 029 measured it (PRD-F50)
FUSION_K = 60


def fused[K](nearest: Sequence[K], matched: Sequence[K], top_k: int) -> list[K]:
    """The keys of the ``top_k`` best rows when the ``nearest`` rows and the text ``matched`` rows, each best first,
    are fused by reciprocal rank (PRD-F50, PRD-O11): each row scores ``1/(FUSION_K + place)`` for each list it is in,
    its place counted from 1, the sum exact; a tie goes by the place among the nearest rows (a row missing from them
    after every row in them), then among the matched rows. Keys are never compared with each other: each list's order
    is the database's."""
    near = _first_places(nearest)
    text = _first_places(matched)
    missing = len(nearest) + len(matched) + 1  # past every place, a repeated key's included

    def rank(key: K) -> tuple[Fraction, int, int]:
        score = sum((Fraction(1, FUSION_K + places[key]) for places in (near, text) if key in places), Fraction(0))
        return -score, near.get(key, missing), text.get(key, missing)

    return sorted({**near, **text}, key=rank)[:top_k]


def _first_places[K](keys: Sequence[K]) -> dict[K, int]:
    """Each key's first place in ``keys``, counted from 1: a search over several indices whose ids repeat can list one
    id twice (PRD-F50, section 5)."""
    places: dict[K, int] = {}
    for place, key in enumerate(keys, start=1):
        _ = places.setdefault(key, place)
    return places


def draw_window[K](drawn: Sequence[K], window: tuple[int, int], *, by_rank: bool) -> Sequence[K]:
    """The keys of a draw a page reads (PRD-F49): in the draw's order the window's alone, which the page puts in the
    draw's order (``ranked_rows``); under an applied order every key, the page cutting its own window."""
    start, length = window
    return drawn[start : start + length] if by_rank else drawn


def lost_rows(lost: int, key: str | None, cause: str) -> None:
    """The WARNING ``datatables_nearest_rows_lost``: a page found ``lost`` rows fewer than the draw kept for it
    (PRD-F49), whose ``recordsFiltered`` still counts them. ``key`` is what the rows are found again by, a name the
    server declared, and ``cause`` says what loses a row on this backend."""
    log.warning(
        'datatables_nearest_rows_lost: %d of the nearest rows were not found again by %s: %s',
        lost,
        key,
        cause,
        extra={'lost': lost, 'key_column': key},
    )


def _stored_vector(vector: object, declaration: VectorSearch) -> tuple[float, ...]:
    """The query vector's elements as floats, each one that pgvector stores in the declared ``vector_type``, and not
    the zero vector under cosine once pgvector has rounded them so (PRD-F49). The floats are the app's own: pgvector
    rounds them as ``_stored`` does."""
    values = _vector_values(vector, declaration.dimensions)
    floats = tuple(_vector_element(place, value, declaration.vector_type) for place, value in enumerate(values))
    if declaration.distance == 'cosine' and not any(_stored(number, declaration.vector_type) for number in floats):
        raise ValueError(
            'query_vector is the zero vector once rounded to the precision the column holds, and its cosine distance '
            'to any vector is no number: pass a vector with a number other than 0.'
        )
    return floats


def _vector_values(vector: object, dimensions: int) -> list[object]:
    """The elements of a query vector, read once, ``dimensions`` of them (PRD-F49)."""
    name = type(vector).__name__
    unordered = isinstance(vector, str | bytes | bytearray | memoryview | Mapping | AbstractSet)
    if unordered or not isinstance(vector, Sized) or not isinstance(vector, Iterable):
        raise TypeError(
            f'query_vector takes {dimensions} real numbers in order, and got a {name}: pass a list '
            'or a tuple of floats, or array.tolist() for an array.'
        )
    values = list(cast('Iterable[object]', vector))
    if len(values) != dimensions:
        raise ValueError(
            f'query_vector holds {len(values)} numbers, and the vector column has {dimensions} dimensions: pass a '
            "vector made by the model that made the column's vectors."
        )
    return values


def _vector_element(place: int, value: object, vector_type: VectorType) -> float:
    """An element of a query vector as a float that pgvector stores in ``vector_type`` (PRD-F49)."""
    number = _real_number(place, value)
    if math.isnan(number):
        raise ValueError(
            f'query_vector[{place}] is NaN, to which no distance is a number: pass the vector the model made.'
        )
    if math.isinf(number):
        raise ValueError(f'query_vector[{place}] is infinite: pass the vector the model made.')
    if abs(number) > LARGEST_VECTOR_ELEMENT:
        raise ValueError(
            f'query_vector[{place}] is larger in magnitude than {LARGEST_VECTOR_ELEMENT}, the largest single-precision '
            'number, in which vectors are stored: pass the vector the model made.'
        )
    if _stored(number, vector_type) is None:
        raise ValueError(
            f'query_vector[{place}] is larger in magnitude than halfvec holds (65504, once pgvector has rounded '
            "it), and vector_type is 'halfvec': pass the vector the model made."
        )
    return number


def _stored(number: float, vector_type: VectorType) -> float | None:
    """``number``, at most ``LARGEST_VECTOR_ELEMENT`` in magnitude, rounded to float4 and, under ``'halfvec'``, then to
    half precision, as pgvector reads the text (decision 029); None where halfvec cannot hold it. Whether pgvector
    refuses the element or stores 0 is decided alike; the value itself can differ at a float4 midpoint, as pgvector
    rounds the decimal text and this the float, which only that decision reads."""
    single: float = struct.unpack('f', struct.pack('f', number))[0]
    if vector_type == 'vector':
        return single
    try:
        return struct.unpack('e', struct.pack('e', single))[0]
    except OverflowError:
        return None


def _real_number(place: int, value: object) -> float:
    """An element of a query vector read through ``float()``: a ``numbers.Real`` that is no bool, so a NumPy number
    passes without the library importing NumPy. A whole number or a fraction too large for a float reads as the
    largest float, which is larger than pgvector stores."""
    if isinstance(value, bool) or not isinstance(value, Real):
        kind = (
            'a bool, which is no number of a vector'
            if isinstance(value, bool)
            else f'of type {type(value).__name__}, which is no real number'
        )
        raise TypeError(
            f'query_vector[{place}] is {kind}: pass a list of floats, such as array.tolist() for an array of numbers '
            '(an array of bools converted to floats first).'
        )
    try:
        return float(value)
    except OverflowError:
        return sys.float_info.max


def _conditions(node: Filter | Group) -> int:
    """The conditions ``node`` holds, as the budget counts them (PRD-C17): a word on a column, a value of a list (the
    empty entry too) and a range each count one, whatever the database makes of them. The tree is at most
    ``MAX_DEPTH`` groups deep, so the recursion is short."""
    match node:
        case Group():
            return sum(_conditions(item) for item in node.items)
        case Not():
            return _conditions(node.node)
        case OneOf():
            return max(1, len(node.values) + node.empty)
        case _:
            return 1


def _global_searches(
    params: DTParams,
    declared: Mapping[str, Column],
    describe: Callable[[Column], Capabilities],
    mistakes: Mistakes,
) -> tuple[Filter | Group, ...]:
    """The global search, its fixed searches and the grouped searches, in the order PRD-E3 reads them, each one more
    filter joined by AND (PRD-F46); one with a mistake (kept in ``mistakes``) or with nothing to add is left out.

    Once those built are over ``MAX_CONDITIONS``, each further one is built over one of its columns: it finds the same
    mistakes of step 1, which come before ``request_too_large``, and the request is refused, so the conditions it would
    add over every column are never built (a search costs words times columns; PRD-C17)."""
    found = _searchable_columns(params, declared, describe)
    parts: list[_Part] = [
        (params.search, found, _GLOBAL_REASONS, _nothing),
        *((Search(value=fixed.term), found, _FIXED_REASONS, _nothing) for fixed in params.search.fixed),
        *(_group_part(group, params, declared, describe) for group in params.search.grouped),
    ]
    built: list[Filter | Group] = []
    counted = 0
    for search, columns, reasons, offered in parts:
        within = counted <= MAX_CONDITIONS
        with mistakes.part():
            made = _smart_search(
                search, columns if within else _one_of(columns), *reasons, offered if within else _nothing
            )
            if made is not None:
                built.append(made)
                counted += _conditions(made)
    return tuple(built)


#: A search of the global row: its value, its columns, the reasons of its control character and of its having no
#: column, and the refusal of a column it may not be on
type _Part = tuple[Search, Sequence[Column], tuple[str, str], Callable[[], None]]
#: The reasons of the global search's control character and of its having no column to search
_GLOBAL_REASONS = (SEARCH_CONTROL_CHARACTER, NO_SEARCHABLE_COLUMN)
#: The reasons of a fixed or grouped search's control character and of its having no column to search
_FIXED_REASONS = (FIXED_CONTROL_CHARACTER, FIXED_NO_SEARCHABLE_COLUMN)


def _nothing() -> None:
    """No column to refuse."""


def _one_of(columns: Sequence[Column]) -> list[Column]:
    """One of ``columns``, a plain one where there is one, so that the cap of words is decided as over all of them
    (PRD-D12 lifts it only where every column is hooked)."""
    plain = [column for column in columns if column.search_value is None]
    return (plain or list(columns))[:1]


def _group_part(
    group: GroupedSearch,
    params: DTParams,
    declared: Mapping[str, Column],
    describe: Callable[[Column], Capabilities],
) -> _Part:
    """A grouped search: the global search's rules over the request columns it lists, each once (PRD-F46). A column
    the server did not declare, or declares unsearchable, is refused as a column search on it is (PRD-F41), once the
    term is known to add something; the request's ``searchable`` is not read, since the server decides."""
    keys = dict.fromkeys(resolved_name(params.columns[index], declared) for index in group.columns)
    listed = [declared.get(key) for key in keys]

    def offered() -> None:
        for column in listed:
            _ = _filterable(column)

    found = [column for column in listed if column is not None and column.searchable and describe(column).searched]
    return Search(value=group.term), found, _FIXED_REASONS, offered


def _smart_search(
    search: Search,
    found: Sequence[Column],
    control_character: str,
    no_column: str,
    offered: Callable[[], None],
) -> Filter | Group | None:
    """A smart search over the row of ``found``: every word found in some column, or the whole text equal to the value
    of a hooked column; none for text with no word. ``control_character`` and ``no_column`` are the reasons of those
    two refusals; ``offered`` raises the refusal of a column the search may not be on. Raises the user's mistakes."""
    text = search.value
    if has_control_character([text]):
        raise mistake('datatables_control_character', control_character)
    if len(text) > MAX_VALUE_LENGTH:  # before every refusal of step 4 that would hide it (PRD-E3)
        raise mistake('datatables_value_too_long', SEARCH_TOO_LONG)
    searched_words = _words(text)
    plain = [column for column in found if column.search_value is None]
    if plain or not found:  # the cap is lifted where every searchable column is hooked (PRD-D12)
        _within_the_words(searched_words, None, in_column=False)
    if not _adds_something(search, searched_words, found, no_column, offered):
        return None
    return _alternatives_of(plain, found, searched_words, text)


def _searchable_columns(
    params: DTParams, declared: Mapping[str, Column], describe: Callable[[Column], Capabilities]
) -> list[Column]:
    """The declared columns the global search looks in, each once."""
    found: list[Column] = []
    covered: set[str] = set()  # a column the request names again is searched once (PRD-F38)
    for requested in params.columns:
        # A column the server did not declare takes no part, like one that only renders: refusing it would
        # fail every search of a table that shows such a column
        column = declared.get(resolved_name(requested, declared)) if requested.searchable else None
        # Nor does a column the backend cannot search for text: a boolean on every backend ("true" as search
        # text is nothing a user reads in the cell), a number or a date on OpenSearch
        if column is not None and column.searchable and describe(column).searched and column.name not in covered:
            covered.add(column.name)
            found.append(column)
    return found


def _adds_something(
    search: Search,
    searched_words: Sequence[tuple[str, bool]],
    found: Sequence[object],
    no_column: str,
    offered: Callable[[], None],
) -> bool:
    """Whether a smart search adds anything: False for text with no word (PRD-F6). Raises its refusals of step 4
    (PRD-E3), after the cap on words, in this order: a list, then, where the text has a word, a regex, then a column it
    may not be on (``offered``), then no column to search (``no_column`` says so)."""
    if search.multi_values:  # refused as a form, so its entries are never read
        raise mistake('datatables_values_refused', SEARCH_VALUES)
    if not searched_words:  # text with no word adds nothing (PRD-F6)
        return False
    if search.regex:
        raise mistake('datatables_regex_refused', SEARCH_REGEX)
    offered()
    if not found:
        raise mistake('datatables_no_searchable_column', no_column)
    return True


def _alternatives_of(
    plain: Sequence[Column],
    found: Sequence[Column],
    searched_words: Sequence[tuple[str, bool]],
    text: str,
) -> Filter | Group | None:
    """The global search as a filter: the words of the text matched in the plain columns (``_word``), or, for a hooked
    column, the whole text equal to its value; None where there is neither."""
    alternatives: list[Filter | Group] = []
    if plain:
        alternatives.append(_all('AND', [_word(plain, word, negated) for word, negated in searched_words]))
    # A hooked column equals the whole text, trimmed and transformed once (PRD-D12): no words, and no PRD-F7 rewrite
    # of a line break. Python's strip is Unicode White_Space for admitted text (as for a column search, below)
    if whole := text.strip():
        alternatives.extend(
            TextEquals(column, _hooked(column, whole)) for column in found if column.search_value is not None
        )
    # Text of White_Space beyond PRD-F7's five has a word for the other columns and none for the hooked ones
    return _all('OR', alternatives) if alternatives else None


def _words(text: str) -> list[tuple[str, bool]]:
    """The words of search text and whether each is negated, as DataTables' smart search reads them (PRD-F3 to
    PRD-F7, PRD-F35): a phrase is read only where a word begins, a negated word keeps its quotes unless a matching
    pair encloses it, and a word that reduces to nothing is dropped."""
    found: list[tuple[str, bool]] = []
    for token in cast('list[str]', _SPLIT.findall(text.translate(_AS_SPACE))):  # `_SPLIT` holds no group: str matches
        negated = token.startswith('!')
        word = _unquoted(token[1:] if negated else token)
        if negated and _counts_when_negated(word):
            found.append((word, True))
        elif not negated and (word := word.replace('"', '')):
            found.append((word, False))
    return found


def _unquoted(word: str) -> str:
    """``word`` without the matching pair of quotes that encloses it, if one does."""
    for opening, closing in (('"', '"'), ('“', '”')):
        if len(word) >= _QUOTE_MARKS and word.startswith(opening) and word.endswith(closing):
            return word[1:-1]
    return word


def _counts_when_negated(word: str) -> bool:
    """Whether a negated ``word`` excludes anything. DataTables measures the word escaped for a regular expression,
    so `!-` excludes and `!x` does not."""
    return len(word) + sum(char in _REGEX_ESCAPED for char in word) > 1


def _word(columns: Sequence[Column], word: str, negated: bool) -> Filter | Group:
    """One word of the global search: found in some column, or, negated, in none of them."""
    if negated:
        return _all('AND', [Not(Contains(column, word)) for column in columns])
    return _all('OR', [Contains(column, word) for column in columns])


def _all(logic: Literal['AND', 'OR'], items: Sequence[Filter | Group]) -> Filter | Group:
    """``items`` joined by ``logic``; one item stands for itself."""
    return items[0] if len(items) == 1 else Group(logic, tuple(items))


def _within_the_length(texts: Iterable[str], column: Column | None, *, search: bool) -> None:
    """No value of a column's filter holds more than ``MAX_VALUE_LENGTH`` code points (PRD-F14). ``search`` says the
    text is the column's search, not a value of a list or a criterion. ``column`` is the declared column the filter
    is on, which the reason names; None for a name the server did not declare, which it never does."""
    if any(len(text) > MAX_VALUE_LENGTH for text in texts):
        if search:
            where = f'The search on "{column.name}"' if column else 'A column search'
            reason = f'{where} holds more than {MAX_VALUE_LENGTH} characters. Shorten it to at most {MAX_VALUE_LENGTH}.'
        else:
            where = f'A value in the filter on "{column.name}"' if column else 'A value in a column filter'
            reason = (
                f'{where} holds more than {MAX_VALUE_LENGTH} characters. '
                f'Shorten each value to at most {MAX_VALUE_LENGTH}.'
            )
        raise mistake('datatables_value_too_long', reason, column)


def _within_the_words(words: Sequence[tuple[str, bool]], column: Column | None, *, in_column: bool) -> None:
    """No search text holds more than ``MAX_SEARCH_WORDS`` words (PRD-F14). ``in_column`` says it is a column's
    search, whose reason names ``column``, the declared column it is on (None for a name the server did not
    declare, which it never does); else it is the global search."""
    if len(words) > MAX_SEARCH_WORDS:
        if not in_column:
            raise mistake('datatables_too_many_words', SEARCH_TOO_MANY_WORDS)
        where = f'The search on "{column.name}"' if column else 'A column search'
        reason = f'{where} holds more than {MAX_SEARCH_WORDS} words. Search for at most {MAX_SEARCH_WORDS} words.'
        raise mistake('datatables_too_many_words', reason, column)


def _is_search(search: Search, column: Column | None) -> bool:
    """Whether a column search holds anything: a list, or text that adds something (``_idle_text``). ``column`` is
    the declared column it is on; None for a name the server did not declare."""
    if not (search.value or search.multi_values):
        return False
    if not (search.regex or search.multi_values) and len(search.value) > MAX_VALUE_LENGTH:
        return True  # blank or not, it is refused as too long (PRD-F14)
    return bool(search.multi_values) or not _idle_text(search, column)


def _idle_text(search: Search, column: Column | None) -> bool:
    """Whether a column search's text adds nothing (PRD-F6): no text; with ``regex`` false, spaces only, or text that
    reduces to no word (a lone `"`, a bare `!`, `!x`). As a regex any other text is a categorical value (PRD-F16), and
    a hooked column's text has no grammar, only a whole value (PRD-D17). Text with a control character is never idle:
    it is refused (PRD-F15). ``column`` as for ``_is_search``."""
    if search.regex:
        return not search.value
    if not search.value.strip(_SPACES):
        return True
    if has_control_character([search.value]):  # `!` and a tab reduce to no word, yet must be refused (PRD-F15)
        return False
    return (column is None or column.search_value is None) and not _words(search.value)


class _FixedTerm(Search):
    """A column's fixed search (PRD-F46), searched as its column search is; the page set it, so a refusal tells the
    page's author."""


class _ControlList(Search):
    """A ColumnControl list (PRD-F45), searched as ``multi_values`` are, but for its empty entry, which also matches a
    stored ``''`` where PRD-F26's "empty" does not already."""


#: The name a ColumnControl criterion carries for a column that has none. A criterion with no column adds nothing
#: (PRD-F30), which an active filter must not; no declared column is called this, so ``_criterion`` refuses it as an
#: undeclared name, after the checks of step 1 (PRD-E3).
_NO_COLUMN = '\x00'

#: What each of ColumnControl's logics asks, as the SearchBuilder condition that answers it (PRD-F45): the rules of a
#: type are stated once, there. ``contains`` is the column search and is not here.
_COLUMNCONTROL_CONDITIONS: Mapping[str, Condition] = {
    'notContains': '!contains',
    'equal': '=',
    'notEqual': '!=',
    'starts': 'starts',
    'ends': 'ends',
    'empty': 'null',
    'notEmpty': '!null',
    'greater': '>',
    'greaterOrEqual': '>=',
    'less': '<',
    'lessOrEqual': '<=',
}


def _column_parts(
    params: DTParams, declared: Mapping[str, Column], mistakes: Mistakes
) -> list[tuple[str, Search | BuilderCriterion]]:
    """The filters the request's columns hold, each with the request's name for its column, in the order PRD-E3 reads
    them: for each column its search, then its fixed searches (PRD-F46), then its ColumnControl search, then its
    ColumnControl list. A ColumnControl ``contains`` is a column search and its list the ``multi_values`` of one; every
    other logic is the SearchBuilder
    criterion it names, with the control's text as its value. ``null`` and ``!null`` ignore what they carry (PRD-F36),
    so the text left in the input of ``empty`` and ``notEmpty`` is neither read nor measured. An idle one holds
    nothing. None if there are more than PRD-F38 allows: the request is refused as a whole, and nothing of it is
    read."""
    held: list[tuple[str, Search | BuilderCriterion]] = []
    for requested in params.columns:
        key = resolved_name(requested, declared)
        searches = [requested.search, *(_FixedTerm(value=fixed.term) for fixed in requested.search.fixed)]
        held.extend((key, search) for search in searches if _is_search(search, declared.get(key)))
        held.extend(_control_entries(requested, declared))
    if len(held) <= MAX_COLUMN_SEARCHES:
        return held
    with mistakes.part():
        raise mistake('datatables_too_many_column_searches', TOO_MANY_COLUMN_SEARCHES)
    return []


def _control_entries(
    requested: DTColumn, declared: Mapping[str, Column]
) -> list[tuple[str, Search | BuilderCriterion]]:
    """The filters a column's ColumnControl holds, in the order PRD-E3 reads them: its search, then its list."""
    held: list[tuple[str, Search | BuilderCriterion]] = []
    control = requested.columnControl
    key = resolved_name(requested, declared)
    if control.search.logic in ('', 'contains'):
        contains = Search(value=control.search.value)
        if _is_search(contains, declared.get(key)):
            held.append((key, contains))
    elif control.search.value or control.search.logic in ('empty', 'notEmpty'):
        condition = _COLUMNCONTROL_CONDITIONS[control.search.logic]
        named = key or _NO_COLUMN
        # Built unvalidated: SearchBuilder's HTML escapes are read back on parsing (PRD-F27), a ColumnControl value is
        # read as sent
        criterion = BuilderCriterion.model_construct(condition=condition, origData=named, value=[control.search.value])
        held.append((key, criterion))
    if control.list:
        held.append((key, _ControlList(multi_values=control.list)))
    return held


def _list_size(search: Search) -> int:
    """The exact values a column search lists: its ``multi_values``, or the alternatives of a categorical regex; none
    for any other search. A regex that is no categorical form is refused where it is read."""
    if search.multi_values:
        return len(search.multi_values)
    alternatives = _alternatives(search.value) if search.regex else None
    return len(alternatives) if alternatives is not None else 0


def _within_the_bounds_of(search: Search, column: Column | None, describe: Callable[[Column], Capabilities]) -> None:
    """Raise the mistake of a column search beyond PRD-F14's bounds: a value over ``MAX_VALUE_LENGTH`` code points, as
    sent (the text, each entry of a list, each alternative of a categorical regex), or text over
    ``MAX_SEARCH_WORDS`` words where it is split into them. It runs before any refusal of step 4 (PRD-E3). A
    boolean, and a number or date that is one value to match, are no words; nor is a hooked column's text (PRD-D17)."""
    texts = list(search.multi_values or [])
    if search.regex:
        texts += _alternatives(search.value) or []  # a regex that is no categorical form is refused where it is read
    else:
        texts.append(search.value)
    listed = bool(search.multi_values or search.regex)
    _within_the_length(texts, column, search=not listed)
    if listed:
        return
    if column is None or (
        column.search_value is None
        and (able := describe(column)).type != 'boolean'
        and not (not able.searched and able.type in ('number', 'date'))
    ):
        _within_the_words(_words(search.value), column, in_column=True)


def _within_the_list_size(size: int, column: Column | None, listed: int) -> int:
    """The values listed so far, ``listed``, and the ``size`` of one more list, if they are within PRD-F38's bounds.
    ``column`` is the declared column the list is on, which the reason names; None for a name the server did not
    declare."""
    if size > MAX_LIST_VALUES:
        where = f'The filter on "{column.name}"' if column else 'A column filter'
        raise mistake(
            'datatables_list_too_long',
            f'{where} holds more than {MAX_LIST_VALUES} values. Select at most {MAX_LIST_VALUES} values.',
            column,
        )
    if listed + size > MAX_VALUES:
        raise mistake('datatables_too_many_values', TOO_MANY_VALUES)
    return listed + size


def _within_the_bounds(root: BuilderGroup) -> None:
    """Raise the mistake of a SearchBuilder tree beyond PRD-F38's bounds. No call recurses, so no depth can exhaust
    the stack: the depth is checked first and stops at the first group below level ``MAX_DEPTH``, and the criteria
    are counted only in a tree that passed, stopping at one too many."""
    _check_depth(root)
    _check_criteria(root)


def _check_depth(root: BuilderGroup) -> None:
    """Raise the mistake of a tree with a group below level ``MAX_DEPTH``, found without recursion."""
    groups = [(root, 1)]
    while groups:
        group, depth = groups.pop()
        if depth > MAX_DEPTH:
            raise mistake('datatables_tree_too_deep', SEARCH_DEPTH)
        groups.extend((child, depth + 1) for child in group.criteria if isinstance(child, BuilderGroup))


def _check_criteria(root: BuilderGroup) -> None:
    """Raise the mistake of a tree with more than ``MAX_CRITERIA`` criteria, counted without recursion."""
    criteria = 0
    pending = [root]
    while pending:
        for child in pending.pop().criteria:
            if isinstance(child, BuilderGroup):
                pending.append(child)
                continue
            criteria += 1
            if criteria > MAX_CRITERIA:
                raise mistake('datatables_too_many_criteria', SEARCH_CRITERIA)


def _order_entry(
    item: DTOrder,
    requested: DTColumn,
    declared: Mapping[str, Column],
    describe: Callable[[Column], Capabilities],
) -> Order | None:
    """One order entry, None for one that is skipped, or the mistake it reports. The server decides what can be
    sorted by; the request's ``orderable`` only says whether an entry that cannot apply is a mistake or DataTables'
    default order, which it sends whatever the column's ``orderable`` says.

    Skipped: an entry on a column that only renders (no name, or ``function``, how DataTables sends a function
    ``data``, unless the server declares that name), and one the request marks unorderable on a name the server did
    not declare or declares unorderable."""
    column = declared.get(resolved_name(requested, declared))
    if column is None:
        nameless = not requested.name and requested.data in (None, '', 'function')
        if nameless or not requested.orderable:
            return None
        raise mistake('datatables_name_not_declared', SORT_NOT_OFFERED)  # never by its name: the client's text
    if not describe(column).orderable:
        if not requested.orderable:
            return None
        raise mistake(
            'datatables_order_refused',
            f'The table cannot be sorted by "{column.name}". Sort by another column.',
            column,
        )
    return Order(column, item.dir == 'desc')


def _filterable(column: Column | None) -> Column:
    """``column``, which a column search, a pane or a criterion is on, unless the server did not declare it (None) or
    declares it unsearchable."""
    if column is None:  # never logged or answered by its name: that is the client's text
        raise mistake('datatables_name_not_declared', FILTER_NOT_OFFERED)
    if not column.searchable:
        raise mistake(
            'datatables_search_refused',
            f'The column "{column.name}" cannot be filtered. Remove the filter on it.',
            column,
        )
    return column


def has_control_character(texts: Iterable[str]) -> bool:
    """Whether a value the request reads holds a control character (Unicode category Cc) other than LF and CR."""
    return any(unicodedata.category(char) == 'Cc' and char not in '\n\r' for text in texts for char in text)


def _no_control_character(texts: Iterable[str], column: Column | None) -> None:
    """No value of a column's filter holds a control character. ``column`` is the declared column the filter is on,
    which the reason names; None for a name the server did not declare, which it never does."""
    if has_control_character(texts):
        where = f'The filter on "{column.name}"' if column else 'A column filter'
        raise mistake(
            'datatables_control_character',
            f'{where} holds an invisible control character, such as a tab. Delete its value and type it again.',
            column,
        )


def _criterion(
    item: BuilderCriterion,
    declared: Mapping[str, Column],
    describe: Callable[[Column], Capabilities],
) -> Filter | None:
    """One criterion, the one mistake it reports, or None when it is unfinished and adds nothing (PRD-F30): it has no
    condition, no column, or fewer values than its condition takes, a blank one counting as missing.
    The checks run in this order: no condition or no column, nothing else is looked at; a control character in the
    values the condition reads; a name that is not declared, or one the server declares unsearchable; a condition the
    column's type does not take, reported without the value being read (so ``contains`` with ``abc`` on a number
    column is no number mistake); a value of the wrong format, or a date out of range, among the values there are;
    more values than the condition takes (PRD-F36), which are never read, also when some are blank; then a value that
    is missing, which leaves the criterion out. ``null`` and ``!null`` take none and ignore whatever they carry. A
    whole number outside the range of its SQL column is found only later, when the query is built."""
    condition = item.condition
    if condition is None or not item.origData:
        return None
    needed = values_taken(condition)
    # A blank value is the empty text, which SearchBuilder's own client does not apply either (PRD-F30); one space is
    # a value. Kept out here, it counts as missing below
    texts = [text for text in item.value[:needed] if text]
    column = declared.get(item.origData)
    _no_control_character(texts, column)
    _within_the_length(texts, column, search=False)
    column = _filterable(column)
    able = describe(column)
    _allowed(condition, column, able)
    positive = _positive(column, able.type, condition, texts, partial(_complete, item, needed, column, texts))
    if positive is None:
        return None
    return Not(positive) if condition.startswith('!') else positive


def _allowed(condition: Condition, column: Column, able: Capabilities) -> None:
    """Raise the mistake of a condition ``column`` does not take: its type's, then its hook's (PRD-D18), then its
    analysed text's (PRD-D19)."""
    kind = able.type
    if condition not in _CONDITIONS[kind]:
        # The condition is one of the protocol's literals, never free text
        raise mistake(
            'datatables_condition_refused',
            f'The condition "{condition}" cannot be used on "{column.name}", which holds {_HOLDS[kind]}. '
            'Choose another condition.',
            column,
        )
    if column.search_value is not None and condition not in _EQUALITY_AND_EMPTY:  # PRD-D18, a protocol literal again
        raise mistake(
            'datatables_condition_refused',
            f'The condition "{condition}" cannot be used on "{column.name}", whose search value is transformed '
            'before it is compared. Choose =, !=, null or !null.',
            column,
        )
    if not able.whole_string and condition not in _CONTAINS_AND_EMPTY:  # PRD-D19
        raise mistake(
            'datatables_condition_refused',
            f'The condition "{condition}" cannot be used on "{column.name}", which holds analysed text only. Search '
            'the column for words, or choose contains, !contains, null or !null.',
            column,
        )


def _condition_days(condition: Condition, texts: Sequence[str], column: Column, *, listed: bool) -> tuple[date, ...]:
    """The days of a condition other than ``contains``. ``>`` the last day there is asks for a later day, a mistake of
    step 3 (PRD-F24), raised here, as the values are read, so that it comes before a mistake of step 4 (PRD-E3)."""
    days = parse_days(texts, column, listed=listed)
    if condition == '>' and date.max in days:
        raise _last_day(column)
    return days


def _complete(item: BuilderCriterion, needed: int, column: Column, texts: Sequence[str]) -> bool:
    """Whether the criterion holds every value its condition takes (``needed``), ``texts`` being those it holds; or the
    mistake of one with more values than that, which are never read. Each kind calls it right after reading its
    values, so that an unreadable value is the mistake answered, then a surplus, and a missing value leaves the
    criterion out."""
    if needed and len(item.value) > needed:
        raise mistake(
            'datatables_value_surplus',
            f'The filter on "{column.name}" holds more values than its condition takes. Remove the filter and set '
            'it again.',
            column,
        )
    return len(texts) >= needed


type _PartCondition = Literal['contains', '!contains', 'starts', '!starts', 'ends', '!ends']
type _RangeCondition = Literal['between', '!between', '<', '<=', '>', '>=']


def _positive(
    column: Column, kind: ColumnType, condition: Condition, texts: Sequence[str], complete: Callable[[], bool]
) -> AnyEquals | Part | Range | Days | Empty | None:
    """What a condition matches, or for a negative one what it does not; None when a value it takes is missing. Each
    family of conditions reads ``texts`` as the column's type reads them, then asks ``complete`` (``_complete``)."""
    match condition:
        case 'null' | '!null':  # takes no value, so none is surplus or missing
            return Empty(column, kind)
        case '=' | '!=':
            return _equality(column, kind, texts, complete)
        case 'contains' | '!contains' | 'starts' | '!starts' | 'ends' | '!ends':
            return _part(column, kind, condition, texts, complete)
        case 'between' | '!between' | '<' | '<=' | '>' | '>=':
            return _range(column, kind, condition, texts, complete)
        case _:  # pragma: no cover  # unreachable: the four cases hold every condition, the type checker checks it
            assert_never(condition)


def _equality(
    column: Column, kind: ColumnType, texts: Sequence[str], complete: Callable[[], bool]
) -> AnyEquals | Days | None:
    """What ``=`` matches: the value as the column's type reads it, a string's through its hook (PRD-D14); on a date
    column the whole day (PRD-F21)."""
    match kind:
        case 'string':
            values = [_hooked(column, text) for text in texts]
            return TextEquals(column, values[0]) if complete() else None
        case 'number':
            numbers = [parse_number(text, column) for text in texts]
            return NumberEquals(column, numbers[0]) if complete() else None
        case 'boolean':
            booleans = [parse_boolean(text, column) for text in texts]
            return BooleanEquals(column, booleans[0]) if complete() else None
        case 'date':
            days = parse_days(texts, column, listed=False)
            return Days(column, *day_bounds(days[0])) if complete() else None
        case _:  # pragma: no cover  # unreachable: the four cases hold every type
            assert_never(kind)


def _part(
    column: Column, kind: ColumnType, condition: _PartCondition, texts: Sequence[str], complete: Callable[[], bool]
) -> Part | Days | None:
    """What a ``contains``, ``starts`` or ``ends`` condition matches: the user's text anywhere, at the start or at the
    end; a hooked column takes none of them (PRD-D18). On a date column, which takes only ``contains``
    (``_allowed``), the span a year, a month or a day names."""
    if kind == 'date':
        spans = [_day_span(text, column) for text in texts]
        return Days(column, *spans[0]) if complete() else None
    return _where(column, condition, texts[0]) if complete() else None


def _where(column: Column, condition: _PartCondition, value: str) -> Part:
    """Where a ``contains``, ``starts`` or ``ends`` condition finds ``value``: anywhere, at the start or at the end."""
    match condition:
        case 'contains' | '!contains':
            return Part(column, value, 'any')
        case 'starts' | '!starts':
            return Part(column, value, 'start')
        case 'ends' | '!ends':
            return Part(column, value, 'end')
        case _:  # pragma: no cover  # unreachable: the three cases hold every condition of the type
            assert_never(condition)


def _range(
    column: Column, kind: ColumnType, condition: _RangeCondition, texts: Sequence[str], complete: Callable[[], bool]
) -> Range | Days | None:
    """What a ``between``, ``<``, ``<=``, ``>`` or ``>=`` condition matches, on a number column or, in whole days, on a
    date column; any other type refuses these conditions (``_allowed``). The two values of a ``between`` may come in
    either order, as SearchBuilder's own filter takes them."""
    listed = condition in ('between', '!between')
    if kind == 'date':
        days = sorted(_condition_days(condition, texts, column, listed=listed))
        return _day_range(column, condition, days) if complete() else None
    numbers = sorted(parse_number(text, column, listed=listed) for text in texts)
    return _number_range(column, condition, numbers) if complete() else None


def _day_range(column: Column, condition: _RangeCondition, days: Sequence[date]) -> Days:
    """The days a range condition on a date column matches: from one, included, up to another, not included."""
    first, last = days[0], days[-1]
    start = None if condition in ('<', '<=') else day_after(first) if condition == '>' else first
    end = None if condition in ('>', '>=') else first if condition == '<' else day_after(last)
    return Days(column, start, end)


def _number_range(column: Column, condition: _RangeCondition, numbers: Sequence[int | Decimal]) -> Range:
    """The bounds of a range condition on a number column, included or not as the condition says."""
    match condition:
        case 'between' | '!between':
            return Range(column, Bound(numbers[0], True), Bound(numbers[1], True))
        case '<' | '<=':
            return Range(column, None, Bound(numbers[0], condition == '<='))
        case '>' | '>=':
            return Range(column, Bound(numbers[0], condition == '>='), None)
        case _:  # pragma: no cover  # unreachable: the three cases hold every condition of the type
            assert_never(condition)


def parse_number(text: str, column: Column, *, listed: bool = False) -> int | Decimal:
    """The number ``text`` names in a filter on ``column``: an ``int`` when it is a whole number written without a point
    or an exponent, else a ``Decimal``, which keeps every digit written (but see the limit below). ``listed`` says the
    text is one of several values (a list, or the two of a ``between``), where the reason must not ask for one number.

    A number is written as PRD-F25 says: in ASCII, an optional sign, digits with an optional point, an optional
    exponent, white space around it ignored. Python's own parsers take more (digits of other scripts, ``1_000``,
    ``inf``), so the spelling is checked first. A number is finite when a float holds it (``1e400`` is not), which is
    also what decides whether a backend that compares as a float can take it (a number too small for a float reaches it
    as 0, see docs/databases.md). It has at most 16,383 digits after the decimal point (16,383 is the most PostgreSQL's
    ``numeric`` takes, so ``1e-20000`` is refused). The limit is of the value: a fraction's trailing zeros are not
    counted and zero has no fraction, so ``1.0e-16383`` and ``0e-16384`` are accepted here, with their zeros dropped (a
    number within the limit is returned as written: no backend can tell, see docs/decisions/010-decimal-numbers.md). An
    exponent beyond what a ``Decimal`` holds is refused, zero included: with the limit's reason when the number is not
    zero and its exponent is negative, as too large when it is not zero and its exponent is positive, and as no number
    a filter can use when it is zero."""
    stripped = text.strip()
    if not _NUMBER.fullmatch(stripped):
        raise number_unreadable(column, listed=listed)
    if stripped.lstrip('+-').isdigit():  # neither a point nor an exponent; at most 255 characters, so `int` converts it
        return int(stripped)
    try:
        number = Decimal(stripped)
    except InvalidOperation:  # an exponent beyond what a Decimal holds
        raise _beyond_a_decimal(stripped, column, listed=listed) from None
    if not math.isfinite(float(number)):
        raise _too_large(column, listed=listed)
    return _within_the_fraction_limit(number, column, listed=listed)


def _within_the_fraction_limit(number: Decimal, column: Column, *, listed: bool) -> Decimal:
    """``number``, without its fraction's trailing zeros when it is written with more than 16,383 digits after the
    point, if that brings it within the limit (why: decision 010); else the user's mistake."""
    if int(number.as_tuple().exponent) < -_MAX_FRACTION_DIGITS:
        number = without_trailing_zeros(number)  # the limit is of the value, not of how it is written
    if int(number.as_tuple().exponent) < -_MAX_FRACTION_DIGITS:
        raise _too_many_fraction_digits(column, listed=listed)
    return number


def filter_needs(column: Column, kind: Literal['number', 'date', 'UUID'], *, listed: bool, article: str = 'a') -> str:
    """The opening of a reason that asks for a ``kind`` in a filter on ``column``: for each value where it holds several
    (``listed``: a list, or the two of a ``between``), else for its one value, with ``article`` before ``kind``."""
    if listed:
        return f'Each value in the filter on "{column.name}" must be a {kind}'
    return f'The filter on "{column.name}" needs {article} {kind}'


def _too_many_fraction_digits(column: Column, *, listed: bool) -> InvalidFilterError:
    """The mistake of a number of more than 16,383 digits after the decimal point, in a filter on ``column``."""
    needed = filter_needs(column, 'number', listed=listed)
    return mistake(
        'datatables_number_out_of_range',
        f'{needed} with at most {_MAX_FRACTION_DIGITS} digits after the decimal point.',
        column,
    )


def _beyond_a_decimal(text: str, column: Column, *, listed: bool) -> InvalidFilterError:
    """The mistake of ``text``, a number whose exponent no ``Decimal`` holds: a nonzero one with a negative exponent has
    more than 16,383 digits after the point, and one with a positive exponent is too large; a zero, which has no
    fraction to count and is not large, is no number a filter can use."""
    mantissa, _, exponent = text.lower().partition('e')
    if not mantissa.strip('+-.0'):  # zero, which is neither too large nor has a fraction to count
        return number_unreadable(column, listed=listed)
    if exponent.startswith('-'):
        return _too_many_fraction_digits(column, listed=listed)
    return _too_large(column, listed=listed)


def _too_large(column: Column, *, listed: bool) -> InvalidFilterError:
    """The mistake of a number too large for a float, ``1e400`` or ``-1e400``, in a filter on ``column``. The bound
    in the reason is rounded down, so it is true of every number refused."""
    needed = filter_needs(column, 'number', listed=listed)
    return mistake('datatables_number_too_large', f'{needed} between -1.7e308 and 1.7e308.', column)


def without_trailing_zeros(value: Decimal) -> Decimal:
    """``value`` without the zeros at the end of its fraction, and no other change: ``0.310`` is ``0.31``, and any zero
    is ``0``. The 16,383 digits after the point and SQL Server's 38 digits both count the number, not its spelling, so
    each needs it, and every database then gets the same number. A number without fraction digits keeps its exponent:
    ``1E+2`` is not turned into ``100``, nor ``100`` into ``1E+2`` (as ``Decimal.normalize`` would, which also rounds to
    the context's 28 digits), which changes nothing for a database."""
    sign, digits, point = value.as_tuple()
    exponent = int(point)  # a finite number's
    if not any(digits):  # zero has no digits to keep, however long its fraction is written
        return Decimal(0)
    while exponent < 0 and digits[-1] == 0:
        digits, exponent = digits[:-1], exponent + 1
    return Decimal((sign, digits, exponent))


def number_unreadable(column: Column, *, listed: bool) -> InvalidFilterError:
    """The mistake of a value in a filter on ``column`` that is no number, or a zero whose exponent no ``Decimal``
    holds (``_beyond_a_decimal`` tells which)."""
    needed = filter_needs(column, 'number', listed=listed, article='one')
    return mistake('datatables_number_unreadable', f'{needed}, written like 42 or -3.5.', column)


def parse_boolean(text: str, column: Column) -> bool:
    """The boolean ``text`` names in a filter on ``column``: ``true`` or ``false`` in any case, or ``1`` or ``0``."""
    value = _BOOLEANS.get(text.strip().lower())
    if value is None:
        raise mistake(
            'datatables_boolean_unreadable',
            f'The filter on "{column.name}" needs true or false (1 or 0 also work).',
            column,
        )
    return value


def _last_day(column: Column) -> InvalidFilterError:
    """The mistake of ``>`` the last day there is (PRD-F24). The day in the reason is the calendar's own limit, never
    read from what the user typed."""
    return mistake(
        'datatables_date_out_of_range',
        f'The filter on "{column.name}" asks for a day after 9999-12-31, the last day there is. '
        'Use >= 9999-12-31 or an earlier date.',
        column,
    )


def parse_days(texts: Sequence[str], column: Column, *, listed: bool) -> tuple[date, ...]:
    """The days ``texts`` name in a filter on ``column``, each written as ``_written_day`` reads it, white space
    around it ignored. ``listed`` says they are several values (a list, or the two of a ``between``), where the
    reason must not ask for one date.

    Every day that exists is read, the last one there is, 9999-12-31, too (PRD-F24, ``day_after``)."""
    days: list[date] = []
    for text in texts:
        day = _written_day(text.strip())
        if day is None:
            needed = filter_needs(column, 'date', listed=listed)
            raise mistake(
                'datatables_date_unreadable', f'{needed} that exists, written as YYYY-MM-DD, like 2024-03-05.', column
            )
        days.append(day)
    return tuple(days)


def _written_day(value: str) -> date | None:
    """The day ``value`` writes as PRD-F21 says, or None: ``YYYY-MM-DD`` in ASCII digits, and after it, at most, a
    space or a ``T`` and a time of day that exists (``HH:MM`` or ``HH:MM:SS``, the seconds with an optional
    fraction), which is ignored. SearchBuilder sends such a time; a zone or an offset after it is refused, since the
    instant it names can fall on another UTC day."""
    form = _DAY.fullmatch(value)
    if form is None:
        return None
    try:
        # raises ValueError for a time of day that does not exist
        _ = time(int(form['hour'] or 0), int(form['minute'] or 0), int(form['second'] or 0))
        return date(int(form['year']), int(form['month']), int(form['day']))
    except ValueError:  # a day or a time of day that does not exist
        return None


def day_bounds(day: date) -> tuple[date, date | None]:
    """The whole day ``day`` as ``Days`` takes it, as ``=`` gives it: from it, included, up to the day after, not
    included, and open after the last day there is (``day_after``)."""
    return day, day_after(day)


def day_after(day: date) -> date | None:
    """The day after ``day``, where a range of days ends, not included; None after the last day there is, 9999-12-31,
    where the range is left open (PRD-F24): Python holds no later day."""
    return None if day == date.max else day + timedelta(days=1)


def _day_span(text: str, column: Column) -> tuple[date, date | None]:
    """The days a date "contains" on ``column`` names, from the first up to, not including, the second: ``YYYY`` a
    year, ``YYYY-MM`` a month, both in ASCII digits, or a day as ``_written_day`` reads it, so `contains` and `=`
    take the same day. A span that holds the last day there is has no end (``day_after``)."""
    value = text.strip()
    form = _YEAR_OR_MONTH.fullmatch(value)
    if (start := _span_start(value, form)) is None:
        raise mistake(
            'datatables_date_unreadable',
            f'The filter on "{column.name}" needs a year, a month or a day that exists, written as YYYY, YYYY-MM '
            'or YYYY-MM-DD, like 2024-03.',
            column,
        )
    if form is None:
        return start, day_after(start)
    return start, _span_end(start, by_month=bool(form['month']))


def _span_start(value: str, form: re.Match[str] | None) -> date | None:
    """The first day of ``value``, a year or a month as ``_YEAR_OR_MONTH`` matched it (``form``), else a day as
    ``_written_day`` reads it; None when it names no day that exists or is written in none of these forms."""
    try:
        return date(int(form['year']), int(form['month'] or 1), 1) if form else _written_day(value)
    except ValueError:  # the year 0000, or a month that does not exist
        return None


def _span_end(start: date, *, by_month: bool) -> date | None:
    """The day after the year, or the month if ``by_month``, that starts on ``start``: the span's end, not included,
    or None for the span that holds the last day there is (``day_after``)."""
    last = start.month if by_month else _DECEMBER
    if last != _DECEMBER:
        return date(start.year, last + 1, 1)
    return day_after(date(start.year, _DECEMBER, 31))


def _column_search(search: Search, column: Column, able: Capabilities) -> Filter | Group | None:
    """One column's search: a list of exact values (``multi_values`` or a multi-select regex), or the words of its text
    that the column must hold, which is nothing when the text has none.
    On a boolean column a plain value is an exact value too, and so is one on a number or date column where the
    backend has no text of it to search in: one number, or the span a year, a month or a day names. On a date
    column each entry of a list is a day. A hooked column (a string, PRD-D14) is searched for its whole text, trimmed,
    by equality, and for its list entries by equality (PRD-D15, PRD-D17)."""
    _refuse_text_and_list(search, column)
    if not (search.multi_values or search.regex):
        return _plain_text_search(search, column, able)
    return _one_of_node(_list_texts(search, column), column, able, blank=isinstance(search, _ControlList))


def _refuse_text_and_list(search: Search, column: Column) -> None:
    """Raise the mistake of a column search that holds both a list and text that adds something."""
    if search.multi_values and not _idle_text(search, column):  # text that adds nothing (`_idle_text`, PRD-F6)
        # Only a client that builds its own request sends both, so this one tells the integrator what to send
        raise mistake(
            'datatables_values_refused',
            f'The filter on "{column.name}" holds both text and a list of values. Send only one of them.',
            column,
        )


def _plain_text_search(search: Search, column: Column, able: Capabilities) -> Filter | Group | None:
    """A column search that holds text only: a hooked column's whole text, a single value where the column is
    searched for one, else the words of the text. ``_is_search`` leaves out text that adds nothing (PRD-F6) before
    this is called, so the text holds a word here, or, on a hooked column (PRD-D17), is not spaces only."""
    if column.search_value is not None:  # before the words: its text has no grammar, only a whole value (PRD-D17)
        # Python's strip is Unicode White_Space for admitted text: the characters it adds (U+001C to U+001F) are
        # control characters, which `has_control_character` refuses
        whole = search.value.strip()
        return TextEquals(column, _hooked(column, whole)) if whole else None
    single = _single_value(search.value, column, able)
    if single is not None:
        return single
    return _all('AND', [_word([column], word, negated) for word, negated in _words(search.value)])


def _single_value(text: str, column: Column, able: Capabilities) -> Filter | None:
    """The exact value (for a date, the span) a boolean column's text, or a number or date column's where the backend
    has no text of it to search in, names; None for a column searched for words."""
    kind = able.type
    if kind == 'boolean':
        return BooleanOneOf(column, (parse_boolean(text, column),))
    if not able.searched and kind == 'number':
        return NumberEquals(column, parse_number(text, column))
    if not able.searched and kind == 'date':
        return Days(column, *_day_span(text, column))
    return None


def _list_texts(search: Search, column: Column) -> Sequence[str]:
    """The exact values a list search names: its ``multi_values``, or the alternatives of its categorical regex."""
    if search.multi_values:
        return search.multi_values
    alternatives = _alternatives(search.value)
    if alternatives is None:
        raise mistake(
            'datatables_regex_refused',
            f'The filter on "{column.name}" does not take regular expressions. Remove these characters and '
            'search for plain text: . * + ? [ ] { } ( ) ^ $ | \\',
            column,
        )
    return alternatives


def _one_of_node(texts: Sequence[str], column: Column, able: Capabilities, *, blank: bool) -> AnyOneOf:
    """The list of exact values ``texts`` as a filter on ``column``; ``blank`` as ``_exact_list`` reads it."""
    kind = able.type
    # An entry that holds nothing is no value: it matches a row without one (PRD-F17, PRD-F20), and no hook is
    # given it (PRD-D16). A string column takes an entry of white space as that exact value; on any other type
    # it holds nothing either
    held = [text for text in texts if (text if kind == 'string' else text.strip())]
    return _exact_list(held, column, able, len(held) < len(texts), blank=blank)


def _exact_list(held: Sequence[str], column: Column, able: Capabilities, empty: bool, *, blank: bool) -> AnyOneOf:
    """The entries ``held`` as the exact values of a list on ``column``, and ``empty`` as ``OneOf`` holds it; on a
    string column ``blank`` makes the empty entry also match ``''`` (``TextOneOf.blank``). Each caller decides which of
    its entries hold nothing. Raises the user's mistake of a list on a column that is analysed text only."""
    if held and not able.whole_string:  # analysed text holds no whole string to match exactly (PRD-D19)
        raise mistake(
            'datatables_search_refused',
            f'The column "{column.name}" can be searched only for text it contains, not for a list of exact values. '
            'Type the text to search for instead.',
            column,
        )
    node = _listed_values(held, column, able.type, empty)
    return replace(node, blank=node.empty) if blank and isinstance(node, TextOneOf) else node


def _listed_values(held: Sequence[str], column: Column, kind: ColumnType, empty: bool) -> AnyOneOf:
    """The entries of a list read as the values of a ``kind`` column, and ``empty`` as ``OneOf`` holds it."""
    match kind:
        case 'boolean':
            return BooleanOneOf(column, tuple(parse_boolean(text, column) for text in held), empty)
        case 'date':
            return DateOneOf(column, parse_days(held, column, listed=True), empty)
        case 'number':
            return NumberOneOf(column, tuple(parse_number(text, column, listed=True) for text in held), empty)
        case 'string':
            return TextOneOf(column, tuple(_hooked(column, text) for text in held), empty)
        case _:  # pragma: no cover  # unreachable: the four cases hold every type
            assert_never(kind)


def _alternatives(pattern: str) -> list[str] | None:
    """The exact values of a categorical filter's regex, in one of the four forms of PRD-F16: ``abc``, ``a|b``,
    ``^a$`` or ``^(a|b)$``; None for any other regex. Alternatives need the group once the anchors are there
    (``^a|b$`` anchors each value at one end only), and a backslash escapes only a character of PRD-F19's set
    (``\\d`` is a class, not the letter d). An alternative that holds nothing is the value ``''``, which means
    empty (PRD-F17): ``^(|a)$``, ``a|``, ``^()$``, ``^$``, a bare ``|``."""
    body, alone = _unanchored(pattern)
    return _split_on_bars(body, alone)


def _unanchored(pattern: str) -> tuple[str, bool]:
    """``pattern`` without its anchors and the group inside them, and whether it is anchored without a group, which
    holds one value."""
    # A `$` at the end is taken for the anchor also after a backslash: after escaped backslashes it is one (the
    # value `C:\` is written `^C:\\$`), and were it escaped itself, what is left would end in a lone backslash,
    # which `_split_on_bars` refuses, as it refuses the unanchored `^`
    if not (pattern.startswith('^') and pattern.endswith('$')):
        return pattern, False
    body = pattern[1:-1]
    if body.startswith('(') and body.endswith(')'):
        return body[1:-1], False
    return body, True


#: One character of a categorical regex: an escaped one (group 1) or any other (group 2), a lone final backslash too
_REGEX_TOKEN = re.compile(r'\\(.)|(.)', re.DOTALL)


def _split_on_bars(body: str, alone: bool) -> list[str] | None:
    """The values ``body`` holds, split at each bar that is not escaped, in one pass; None for a backslash at the end or
    before a character PRD-F19 does not allow, for any other regex character that is not escaped, and for a bar where
    ``alone`` says there is one value. What decides the answer is kept and nothing more, so a long regex costs no more
    than its length (PRD-P22): no more than ``MAX_LIST_VALUES`` + 1 values, which the list's bound refuses, and of a
    value its first ``MAX_VALUE_LENGTH`` + 1 characters, which the length's bound refuses, and every control character
    after them, which comes first (PRD-E3)."""
    values: list[str] = []
    current: list[str] = []
    for found in _REGEX_TOKEN.finditer(body):
        char = _literal(found)
        if char is None or (char == _BAR and alone):
            return None
        if char == _BAR:
            _keep(values, current)
            current = []
        elif len(current) <= MAX_VALUE_LENGTH or has_control_character([char]):
            current.append(char)
    _keep(values, current)
    return values


#: What ``_literal`` gives for a bar that is not escaped: two characters, so no literal character is it
_BAR = '||'


def _literal(found: re.Match[str]) -> str | None:
    """The character a token of a categorical regex stands for, ``_BAR`` for a bar that is not escaped, or None for one
    that makes it no categorical regex: an escape PRD-F19 does not allow, a final backslash, another special one."""
    escaped, char = cast('tuple[str | None, str | None]', found.groups())
    if escaped is not None:
        return escaped if escaped in _REGEX_ESCAPED else None
    if char == '\\' or char is None:
        return None
    if char in _REGEX_SPECIAL:
        return _BAR if char == '|' else None
    return char


def _keep(values: list[str], current: list[str]) -> None:
    """Keep the value ``current`` holds, unless the list already holds one more than its bound, which refuses it."""
    if len(values) <= MAX_LIST_VALUES:
        values.append(''.join(current))


# -- option lists (PRD-R8) ---------------------------------------------------------------------------------------------

#: The most entries of one option list a table answers unless it is given another ``max_options``
MAX_OPTIONS = 1000


def check_max_options(max_options: object) -> int:
    """``max_options``, a whole number of at least 1: a setting of the server, raised when the table is built."""
    return check_at_least_one('max_options', max_options, 'the most entries a list holds')


def check_searchbuilder_options(searchbuilder_options: object) -> bool:
    """``searchbuilder_options``, a bool: a setting of the server, raised when the table is built."""
    if not isinstance(searchbuilder_options, bool):
        raise TypeError(
            f'searchbuilder_options must be True or False, not {searchbuilder_options!r}: pass True when the '
            "page's SearchBuilder offers only columns declared options=True and dates."
        )
    return searchbuilder_options


def check_options(
    columns: Sequence[Column], describe: Callable[[Column], Capabilities], unlistable: Callable[[Column], str | None]
) -> None:
    """Raise ``SchemaError`` for a column declared ``options=True`` whose values cannot be listed and selected
    (PRD-R8): an unsearchable one, whose option could not be selected; a hooked one, whose stored text the hook would
    change again; a date, whose grouping and equality are not shown to agree; and, asked first, one the backend's
    ``unlistable`` gives a reason for, which completes the sentence "The column ... declares options=True but ..."."""
    for column in columns:
        if column.options and (reason := unlistable(column) or _not_listed(column, describe)) is not None:
            raise SchemaError(f'The column "{column.name}" declares options=True but {reason}. Remove options=True.')


def _not_listed(column: Column, describe: Callable[[Column], Capabilities]) -> str | None:
    """Why no backend lists ``column``'s values, or None."""
    if not column.searchable:
        return 'is declared searchable=False, so an option could not be selected'
    if column.search_value is not None:
        return 'has a search_value hook, which would change the listed stored value again'
    if describe(column).type == 'date':
        return 'is a date, which an option list does not take yet'
    return None


@dataclass(frozen=True)
class Listing:
    """The option lists an answer carries (PRD-R8), each by the key it goes under: SearchPanes' (``panes``) and
    SearchBuilder's (``builder``) by the request column's ``data``, ColumnControl's (``controls``) by its ``name``,
    else its ``data``. Each list is of the request column's declared column (PRD-P15); the first request column of a
    key wins."""

    panes: Mapping[str, Column]
    controls: Mapping[str, Column]
    builder: Mapping[str, Column]

    def columns(self, *, refused: bool) -> list[Column]:
        """The columns whose lists are read, each once: on a refused answer only ColumnControl's."""
        keyed = [self.controls] if refused else [self.panes, self.controls, self.builder]
        found = {column.name: column for lists in keyed for column in lists.values()}
        return list(found.values())


def listing(params: DTParams, columns: Sequence[Column], *, builder: bool) -> Listing:
    """The option lists of the request: SearchPanes' when it holds ``searchPanes_options``, ColumnControl's always, as
    its requests do not say which columns have one, and SearchBuilder's when the table is built with ``builder``."""
    declared = {column.name: column for column in columns}
    resolved = [(requested, declared.get(resolved_name(requested, declared))) for requested in params.columns]
    by_data = _listed((requested.data, column) for requested, column in resolved)
    # ColumnControl's search is its request column's own, named by no key: the first listed column of a key wins
    listed = [(requested, column) for requested, column in resolved if column is not None and column.options]
    controls = _listed((requested.name or requested.data, column) for requested, column in listed)
    return Listing(by_data if params.searchPanes_options is not None else {}, controls, by_data if builder else {})


def _listed(keyed: Iterable[tuple[str, Column | None]]) -> dict[str, Column]:
    """Each key's first column, listed only when it is declared with ``options=True``: a later column of the key is
    never listed in its place. A pane's or a criterion's ``data`` names the first request column of that ``data``
    (PRD-F47, PRD-D6), so its list is that column's or none."""
    found: dict[str, Column | None] = {}
    for key, column in keyed:
        if key and key not in found:
            found[key] = column
    return {key: column for key, column in found.items() if column is not None and column.options}


def extension_lists(response: DTResponse, listing: Listing, kept: Mapping[str, KeptList]) -> DTResponse:
    """``response`` with ColumnControl's lists, and on an answer that is not refused SearchBuilder's, from ``kept``,
    each column's list by its name (PRD-R8). A column over ``max_options`` has no entry."""
    if listing.controls:
        response.columnControl = _plain_lists(listing.controls, kept, empty=True)
    if listing.builder and response.errorCode is None:
        response.searchBuilder = BuilderLists(options=_plain_lists(listing.builder, kept, empty=False))
    return response


def _plain_lists(
    keyed: Mapping[str, Column], kept: Mapping[str, KeptList], *, empty: bool
) -> dict[str, list[ListOption]]:
    """The ``{label, value}`` lists of the ``keyed`` columns, with ColumnControl's empty entry ``{label: '', value:
    ''}`` when ``empty``, else without one."""
    lists: dict[str, list[ListOption]] = {}
    for key, column in keyed.items():
        entries = kept[column.name].entries
        if entries is not None:
            lists[key] = [_plain(value) for value, _ in entries if value is not None or empty]
    return lists


def _plain(value: str | None) -> ListOption:
    text = '' if value is None else value
    return ListOption(label=html.escape(text, quote=True), value=text)


@dataclass(frozen=True)
class Counted:
    """What a backend read of one column's values: each distinct value but the empty ones with the rows that hold it,
    the rows PRD-F47's empty option finds, and whether there are more values than it read (``over``)."""

    values: Sequence[tuple[object, int]]
    empty: int
    over: bool = False


def kept_list(column: Column, found: Counted, max_options: int) -> KeptList:
    """A column's list from what was ``found``, in the answer's order: its values by ``_order``, then the empty entry.
    A column with more than ``max_options`` entries gets none, with one WARNING, logged here as the column is read."""
    values = sorted(((_exact(value), total) for value, total in found.values), key=lambda item: _order(item[0]))
    entries = [(_value_text(value), total) for value, total in values]
    listed: list[tuple[str | None, int]] = [*entries, *([(None, found.empty)] if found.empty else [])]
    if found.over or len(listed) > max_options:
        log.warning('datatables_too_many_options', extra={'column': column.name, 'max_options': max_options})
        return KeptList(None)
    return KeptList(tuple(listed))


def option_lists(
    panes: Mapping[str, Column], kept: Mapping[str, KeptList], counted: Mapping[str, KeptList]
) -> PaneLists | None:
    """SearchPanes' option lists, each by the key of ``panes`` it goes under, from its column's list in ``kept``, by
    the column's name; None when no column has one. A key in ``counted`` takes each entry's ``count`` from it, 0 for a
    value it does not hold, and a value only it holds is left out; one whose counts were over the cap gets no list
    (PRD-R8). A key not in it has ``count`` equal to ``total``."""
    lists: dict[str, list[PaneOption]] = {}
    for key, column in panes.items():
        found = kept[column.name]
        if found.entries is None:
            continue
        if key not in counted:
            lists[key] = [_option(value, total, total) for value, total in found.entries]
            continue
        counts = counted[key].entries
        if counts is not None:
            by_value = dict(counts)
            lists[key] = [_option(value, total, by_value.get(value, 0)) for value, total in found.entries]
    return PaneLists(options=lists) if lists else None


def _option(value: str | None, total: int, count: int) -> PaneOption:
    label = '' if value is None else html.escape(value, quote=True)
    return PaneOption(label=label, value=value, total=total, count=count)


def counts_asked(params: DTParams, *, filtered: bool) -> bool:
    """Whether the request asks for counts that can differ from the totals: it sets ``cascade`` or ``viewTotal`` and
    filters something (PRD-R8)."""
    modes = params.searchPanes_options
    return modes is not None and modes.counted and filtered


def last_pane_apart[C](request: Plan, built: Sequence[tuple[Filter | Group, C]]) -> tuple[str, C, list[C]] | None:
    """The pane ``searchPanesLast`` names (PRD-R8): its key, the clause of its selection, and every other clause of the
    request, its own list's counts being read without the selection; each clause of ``built`` beside the plan's node it
    was built from. None when it names no pane holding a value."""
    if request.last_pane is None:
        return None
    key, node = request.last_pane
    selection = next(clause for each, clause in built if each is node)
    return key, selection, [clause for each, clause in built if each is not node]


def _exact(value: object) -> object:
    """A float, which a SQL ``Numeric(asdecimal=False)`` hands back, as the decimal its shortest text names, so it is
    listed and ordered as a decimal is (``-2``, not ``-2.0``; ``Infinity``, not ``inf``); any other value as it is."""
    return Decimal(repr(value)) if isinstance(value, float) else value


def _value_text(value: object) -> str:
    """A listed value as the text a selection sends back and the column's declared type reads (PRD-F47)."""
    match value:
        case bool():
            return 'true' if value else 'false'
        case Decimal() if value.is_finite():
            return format(without_trailing_zeros(value), 'f')
        case _:  # a PostgreSQL `numeric` NaN or infinity as `NaN`, `Infinity`, `-Infinity`
            return str(value)


def _order(value: object) -> tuple[int, bool, object]:
    """The order of a column's values: numbers as numbers (a boolean false first; a NaN, which compares with no
    number, last, as PostgreSQL orders it), text by code point."""
    match value:
        case str():
            return (1, False, value)
        case Decimal() if value.is_nan():
            return (0, True, None)
        case _:
            return (0, False, value)
