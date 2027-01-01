"""A plan's filters as a filter document, with the number rules across BSON's number types."""

from __future__ import annotations

from collections.abc import Mapping
from collections.abc import Sequence
from datetime import date
from datetime import datetime
from decimal import ROUND_CEILING
from decimal import ROUND_FLOOR
from decimal import Context
from decimal import Decimal
from decimal import Inexact
import re
from typing import TYPE_CHECKING
from typing import assert_never
from typing import cast

from bson import Decimal128
from bson import Regex

from .._plan import AnyEquals
from .._plan import AnyOneOf
from .._plan import Contains
from .._plan import Days
from .._plan import Empty
from .._plan import Equals
from .._plan import Filter
from .._plan import Group
from .._plan import Not
from .._plan import OneOf
from .._plan import Part
from .._plan import Range
from .._plan import by_kind
from .._plan import day_bounds
from .._plan import folds

if TYPE_CHECKING:
    from ..columns import Column
    from ..columns import ColumnType

#: A filter document, a clause of one, or a projection, as PyMongo sends it
type Query = dict[str, object]

#: The int64 range: a whole number within it is sent as an int, which MongoDB compares exactly with every number type
INT64 = (-(2**63), 2**63 - 1)

#: Decimal128's own arithmetic (IEEE 754-2008 decimal128), with no trap: a value it cannot hold is rounded, and the
#: ``Inexact`` flag says so
_DECIMAL128 = Context(prec=34, Emin=-6143, Emax=6144, clamp=1, traps=[])

#: The number types a Decimal128 compares with exactly; a double is compared with a double
_EXACT_NUMBERS = ['int', 'long', 'decimal']

_DIGITS = '0123456789'

#: The last instant of 9999-12-31 a BSON date holds, and the first of 0001-01-01, which Python's dates span
_LAST_INSTANT = datetime(9999, 12, 31, 23, 59, 59, 999000)
_FIRST_INSTANT = datetime(1, 1, 1)


def type_of(column: Column) -> ColumnType:
    return column.type or 'string'


def all_of(clauses: Sequence[Query]) -> Query:
    """Every clause; with none, the filter that matches every document."""
    return {'$and': list(clauses)} if clauses else {}


def _pattern(value: str, *, start: bool, end: bool) -> str:
    """``value`` as a pattern that matches it and nothing else, anchored at the ``start`` and the ``end`` of the whole
    string by ``\\A`` and ``\\z``: ``^``, ``$`` and ``\\Z`` also match at a line's end (MEASURED 2026-12-17). Python's
    ``re.escape`` writes a backslash before every character PCRE reads as syntax, and never before a letter or a
    digit, where PCRE reads a class."""
    return f'{r"\A" if start else ""}{re.escape(value)}{r"\z" if end else ""}'


def _matches(field: str, value: str, *, start: bool = False, end: bool = False) -> Query:
    return {field: {'$regex': _pattern(value, start=start, end=end), '$options': 'i'}}


#: The operator that joins the items of a group of each logic
_LOGIC = {'AND': '$and', 'OR': '$or'}


def clause_of(node: Filter | Group) -> Query:
    """The clause of one node of the plan; on a column of several values a range, a span or a typed number holds on
    one element (``_on_one_element``)."""
    if isinstance(node, Group):
        return {_LOGIC[node.logic]: [clause_of(item) for item in node.items]}
    clause = _filter_clause(node)
    if node.column.many and isinstance(node, Range | Days | Equals | OneOf):
        return _on_one_element(clause, node.column.source)
    return clause


#: The operators of a condition that must hold on one element of a field of several values together: a bound, and the
#: type test of a number's branch (SPEC-M1.5)
_ONE_ELEMENT = frozenset({'$gt', '$gte', '$lt', '$lte', '$type'})


def _on_one_element(clause: Query, field: str) -> Query:
    """``clause`` with each condition on ``field`` that holds bounds or a type test held by one element of an array,
    through ``$elemMatch``, or by the field itself when it holds no array, as ``$elemMatch`` matches no scalar (#489):
    so ``[1, 10]`` is not between 4 and 6. An equality or a list (``$eq``, ``$in``) already matches any element."""
    if set(clause) == {'$or'}:
        return {
            '$or': [_on_one_element(cast('Query', branch), field) for branch in cast('list[object]', clause['$or'])]
        }
    ops = clause.get(field)
    if isinstance(ops, dict) and _ONE_ELEMENT & ops.keys():
        return {'$or': _one_element(field, cast('Query', ops))}
    return clause


def _one_element(field: str, ops: Query) -> list[Query]:
    """The two branches that hold ``ops`` on one value of a field of several: an element of an array, or the field
    when it is a scalar."""
    return [{field: {'$elemMatch': ops}}, {field: {**ops, '$not': {'$type': 'array'}}}]


def _filter_clause(node: Filter) -> Query:
    """The clause of one filter, built by the family of its kind (``by_kind``)."""
    return by_kind(node, _wrapper_clause, _text_clause, _values_clause, _range_clause)


def _wrapper_clause(node: Not | Empty) -> Query:
    """A negation or an empty test. "Empty" is a missing or null field, and on a string column ``''`` too (PRD-F26);
    any other negation keeps the documents its condition does not match, a missing or null value among them
    (PRD-F37)."""
    match node:
        case Not(node=Empty() as empty):
            return _filled(empty.column, empty.type)
        case Not():
            return {'$nor': [clause_of(node.node)]}
        case Empty():
            return empty_clause(node.column, node.type)
        case _:  # pragma: no cover  # unreachable, as in clause_of
            assert_never(node)


def empty_clause(column: Column, kind: ColumnType) -> Query:
    """A missing or null value, and ``''`` on a string column (PRD-F26); on a column of several values no element that
    is not empty (#489), so ``[]`` and ``['']`` are empty and ``['', 'a']`` is not."""
    field = column.source
    if column.many:
        return {'$nor': _one_element(field, _filled_ops(kind))}
    return {field: {'$in': [None, '']}} if kind == 'string' else {field: {'$eq': None}}


def _filled(column: Column, kind: ColumnType) -> Query:
    """The complement of ``empty_clause``: a value that is not empty, on a column of several values one such element."""
    if column.many:
        return {'$or': _one_element(column.source, _filled_ops(kind))}
    return {column.source: _filled_ops(kind)}


def _filled_ops(kind: ColumnType) -> Query:
    return {'$nin': [None, '']} if kind == 'string' else {'$ne': None}


def _text_clause(node: Contains | Part) -> Query:
    """A word or a part of a string, in any case (PRD-F9): the plan lets no hooked column through to one."""
    field = node.column.source
    match node:
        case Contains() if type_of(node.column) in ('number', 'date'):
            return _in_text(field, type_of(node.column), node.value)
        case Contains():
            return _matches(field, node.value)
        case Part():
            return _matches(field, node.value, start=node.where == 'start', end=node.where == 'end')
        case _:  # pragma: no cover  # unreachable, as in clause_of
            assert_never(node)


def _in_text(field: str, kind: ColumnType, value: str) -> Query:
    """A word in the text of a number or a date (PRD-F23), in any case: a number as ``$toString`` writes it, a date as
    its UTC day, ``YYYY-MM-DD``. A word that text cannot hold matches nothing and is not tested against it. The test
    is ``$indexOfCP``, which took half the time ``$regexMatch`` did; no index serves either (decision 025)."""
    word = value.lower()
    if not _can_hold(kind, word):
        return {'$expr': False}
    path = f'${field}'
    text = _number_text(path) if kind == 'number' else _day_text(path)
    if word.strip(_DIGITS + '.-+'):  # a letter, of an exponent, ``NaN`` or ``Infinity``, which may be upper case
        text = {'$toLower': text}
    return {'$expr': {'$gte': [{'$indexOfCP': [text, word]}, 0]}}


def _can_hold(kind: ColumnType, word: str) -> bool:
    """Whether the text of a ``kind`` value can hold ``word``, lowercased: a number's holds digits, a point, a sign and
    the ``e`` of an exponent, or is ``nan``, ``infinity`` or ``-infinity``, so the word is made of those or is part of
    one of these words; a date's holds digits and dashes."""
    if kind == 'date':
        return not word.strip(_DIGITS + '-')
    return not word.strip(_DIGITS + '.-+e') or any(word in special for special in ('nan', '-infinity'))


def _number_text(path: str) -> Query:
    """A number's text as ``$toString`` writes it; none for a value of another type, which it would convert or fail
    on (an array, on 8.0)."""
    return {'$cond': [{'$isNumber': path}, {'$toString': path}, None]}


def _day_text(path: str) -> Query:
    """A date's UTC day as ``YYYY-MM-DD``: a day after 9999-12-31 as that day (PRD-F24), and none for a day before
    0001-01-01 or a value of another type. ``$dateToString`` fails the whole command on a year outside 0 to 9999."""
    return {
        '$switch': {
            'branches': [
                {'case': {'$ne': [{'$type': path}, 'date']}, 'then': None},
                {'case': {'$gt': [path, _LAST_INSTANT]}, 'then': '9999-12-31'},
                {'case': {'$lt': [path, _FIRST_INSTANT]}, 'then': None},
            ],
            'default': {'$dateToString': {'date': path, 'format': '%Y-%m-%d'}},
        }
    }


def _values_clause(node: AnyEquals | AnyOneOf) -> Query:
    match node:
        case Equals():
            return _equals_clause(node)
        case OneOf():
            return _one_of(node)
        case _:  # pragma: no cover  # unreachable, as in _filter_clause
            assert_never(node)


def _equals_clause(node: AnyEquals) -> Query:
    field = node.column.source
    match node.type:
        case 'number':
            return _number_equals(field, node.value)
        case 'boolean':
            return {field: {'$eq': node.value}}
        case 'string' if folds(node.column):
            return _matches(field, str(node.value), start=True, end=True)
        case 'string':  # the hook's result, or the text, as it is (PRD-D15, PRD-D21)
            return {field: {'$eq': node.value}}


def _one_of(node: AnyOneOf) -> Query:
    """A list of exact values, and the documents with no value where the list holds an empty entry (PRD-F17,
    PRD-F20), which is never one of the values."""
    if node.empty and not node.values:
        return empty_clause(node.column, node.type)
    clauses = _listed(node)  # no value, as a hook may leave: an ``$in`` that finds no document
    if node.empty:
        clauses.append(empty_clause(node.column, node.type))
    return clauses[0] if len(clauses) == 1 else {'$or': clauses}


def _listed(node: AnyOneOf) -> list[Query]:
    """The clauses of a list's values: a day each as ``=`` gives it, else one (``_values_in``)."""
    if node.type == 'date':
        return [_days_clause(node.column.source, *day_bounds(day)) for day in node.values]
    return [_values_in(node)]


def _values_in(node: AnyOneOf) -> Query:
    """The one clause of a list of values that are no days: of every number each value is sent as (``_number_in``),
    else one ``$in``, of patterns on a string column that folds."""
    field = node.column.source
    match node.type:
        case 'number':
            return _number_in(field, node.values)
        case 'string' if folds(node.column):
            return {field: {'$in': [Regex(_pattern(str(value), start=True, end=True), 'i') for value in node.values]}}
        case _:
            return {field: {'$in': list(node.values)}}


def _days_clause(field: str, start: date | None, end: date | None) -> Query:
    """The days from ``start``, included, up to ``end``, not included, as BSON dates at UTC midnight; with both open
    (``<=`` the last day there is, PRD-F24) every document whose field is a date."""
    if start is None and end is None:
        return {field: {'$type': 'date'}}
    bounds: Query = {}
    if start is not None:
        bounds['$gte'] = _midnight(start)
    if end is not None:
        bounds['$lt'] = _midnight(end)
    return {field: bounds}


def _midnight(day: date) -> datetime:
    """``day``'s start as PyMongo sends a date: a naive datetime, read as UTC."""
    return datetime(day.year, day.month, day.day)  # PyMongo reads a naive datetime as UTC


# -- numbers ---


def _whole(value: int | Decimal) -> int | None:
    """``value`` as an int when it is a whole number within int64, which MongoDB compares exactly with every number
    type; else None."""
    if isinstance(value, Decimal):
        if value != value.to_integral_value():
            return None
        value = int(value)
    return value if INT64[0] <= value <= INT64[1] else None


def _apart(values: Sequence[int | Decimal]) -> tuple[list[int], list[Decimal]]:
    """The whole numbers within int64 of ``values`` as ints (``_whole``), and the others as Decimals, each in their
    order."""
    wholes: list[int] = []
    others: list[Decimal] = []
    for value in values:
        whole = _whole(value)
        if whole is None:
            others.append(Decimal(value))
        else:
            wholes.append(whole)
    return wholes, others


def _exact_decimals(values: Sequence[Decimal]) -> list[Decimal128]:
    """Each of ``values`` 34 digits hold exactly, as a Decimal128; no Decimal128 equals any other."""
    exact: list[Decimal128] = []
    for value in values:
        context = _DECIMAL128.copy()
        rounded = context.create_decimal(value)
        if not context.flags[Inexact]:
            exact.append(Decimal128(rounded))
    return exact


def _by_number_type(field: str, exact: Mapping[str, object], double: Mapping[str, object]) -> Query:
    """The documents whose field is an int, a long or a Decimal128 that meets ``exact``, or a double that meets
    ``double``."""
    return {
        '$or': [
            {field: {'$type': list(_EXACT_NUMBERS), **exact}},
            {field: {'$type': 'double', **double}},
        ]
    }


def _number_equals(field: str, value: int | Decimal) -> Query:
    """``=``: a whole number within int64 as one ``$eq``, compared exactly with every number type; any other as
    ``_number_in`` sends a list of one."""
    whole = _whole(value)
    return {field: {'$eq': whole}} if whole is not None else _number_in(field, [value])


def _number_in(field: str, values: Sequence[int | Decimal]) -> Query:
    """A list of numbers. Whole numbers within int64 alone are one ``$in``. With any other number, the field's
    doubles are compared with each number's nearest double (as a double field compares on the other backends, and
    unless it overflows), and its ints, longs and Decimal128s with the number itself, as a Decimal128 where 34 digits
    hold it: a double does not equal a Decimal128 of the same text (1.01, MEASURED 2026-12-17), and a nearest double
    would find an int or a Decimal128 that only rounds to it."""
    wholes, others = _apart(values)
    if not others:
        return {field: {'$in': wholes}}
    doubles = (double for value in others if abs(double := float(value)) != float('inf'))
    return _by_number_type(field, {'$in': [*wholes, *_exact_decimals(others)]}, {'$in': [*wholes, *doubles]})


def _range_clause(node: Range | Days) -> Query:
    """A range of days (``_days_clause``) or of numbers (``_number_range``)."""
    if isinstance(node, Days):
        return _days_clause(node.column.source, node.start, node.end)
    return _number_range(node)


def _number_range(node: Range) -> Query:
    """A number between bounds. Whole bounds within int64 are compared exactly, as one condition. A bound of any other
    number is compared as a Decimal128 with the field's ints, longs and Decimal128s (``_exact_bound``) and as its
    nearest double with its doubles, as ``_number_in`` compares a list."""
    field = node.column.source
    exact = dict(_exact_bound(f'${comparison}', value) for comparison, value in node.comparisons())
    if all(isinstance(bound, int) for bound in exact.values()):  # every bound is whole within int64
        return {field: exact}
    doubles = {f'${comparison}': _nearest_double(value) for comparison, value in node.comparisons()}
    return _by_number_type(field, exact, doubles)


def _exact_bound(op: str, value: int | Decimal) -> tuple[str, int | Decimal128]:
    """``op`` against ``value`` as a condition on the field's ints, longs and Decimal128s: a whole number within int64
    as itself (``_whole``), any other as a Decimal128. A value 34 digits do not hold is no Decimal128, so no
    Decimal128 equals it: a lower bound is the next Decimal128 above it, included, and an upper bound the next one
    below it, included."""
    whole = _whole(value)
    if whole is not None:
        return op, whole
    lower = op in {'$gt', '$gte'}
    context = _DECIMAL128.copy()
    context.rounding = ROUND_CEILING if lower else ROUND_FLOOR
    rounded = context.create_decimal(Decimal(value))
    if not context.flags[Inexact]:
        return op, Decimal128(rounded)
    return ('$gte' if lower else '$lte'), Decimal128(rounded)


def _nearest_double(value: int | Decimal) -> int | float:
    """``value`` as the field's doubles are compared with it: a whole number within int64 as itself (``_whole``), any
    other as its nearest double."""
    whole = _whole(value)
    return float(Decimal(value)) if whole is None else whole
