"""The ``aggregate`` of an option list, and the values it groups (PRD-R8)."""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal
from typing import TYPE_CHECKING

from bson import Decimal128

from .._plan import without_trailing_zeros
from .query import INT64
from .query import Query
from .query import all_of
from .query import empty_clause
from .query import type_of

if TYPE_CHECKING:
    from ..columns import Column
    from ..columns import ColumnType

#: The BSON types a listed column's values are read from, by the column's type (a date is not listed)
_LISTED_TYPES: dict[ColumnType, str | list[str]] = {
    'string': 'string',
    'number': ['int', 'long', 'double', 'decimal'],
    'boolean': 'bool',
}


def _many_list_pipeline(column: Column, clauses: Sequence[Query], max_options: int) -> list[Query]:
    """The ``aggregate`` of the list of a column of several values (#493): each document under ``clauses`` gives its
    distinct elements of the column's type that are not empty, a scalar being one element, so an entry counts the
    documents its selection finds; a double is read as ``list_value`` reads it, a whole one within int64 in every digit
    and any other as the decimal its text names (``$toString`` writes its shortest round-trip text),
    so it is one element with an int or a Decimal128 of that value; a
    document with no element that is not empty is the one empty group (PRD-D24), and one whose only elements are of
    another type is in no group; and at most ``group_limit`` groups."""
    path = f'${column.source}'
    kind = type_of(column)
    types = _LISTED_TYPES[kind]
    elements = {'$cond': [{'$isArray': path}, path, [path]]}
    filled = {'$not': [{'$in': ['$$this', [None, '']]}]} if kind == 'string' else {'$ne': ['$$this', None]}
    typed = {'$in': [{'$type': '$$this'}, types if isinstance(types, list) else [types]]}
    listed: object = {'$filter': {'input': elements, 'cond': {'$and': [typed, filled]}}}
    if kind == 'number':
        as_text: Query = {'$toDecimal': {'$toString': '$$this'}}
        in_range = [{'$gte': ['$$this', float(INT64[0])]}, {'$lt': ['$$this', -float(INT64[0])]}]
        whole = {'$and': [*in_range, {'$eq': ['$$this', {'$trunc': '$$this'}]}]}
        as_decimal = {'$cond': [whole, {'$toLong': '$$this'}, as_text]}
        listed = {
            '$map': {'input': listed, 'in': {'$cond': [{'$eq': [{'$type': '$$this'}, 'double']}, as_decimal, '$$this']}}
        }
    empty = {'$eq': [{'$size': {'$filter': {'input': elements, 'cond': filled}}}, 0]}
    return [
        {'$match': all_of(clauses)},
        {'$project': {'_id': 0, 'v': {'$cond': [empty, [None], {'$setUnion': [listed]}]}}},
        {'$unwind': '$v'},
        {'$group': {'_id': '$v', 'n': {'$sum': 1}}},
        {'$limit': group_limit(column, max_options)},
    ]


def list_pipeline(column: Column, clauses: Sequence[Query], max_options: int) -> list[Query]:
    """The ``aggregate`` of a column's list under ``clauses``: the documents whose value is of the column's type or
    empty, and no array, also none reached through an array of sub-documents (a stated limit); their values grouped, a
    missing, null or ``''`` value as the one empty group (PRD-F47); and at most ``group_limit`` groups. A column of
    several values has a pipeline of its own (``_many_list_pipeline``)."""
    if column.many:
        return _many_list_pipeline(column, clauses, max_options)
    field = column.source
    kind = type_of(column)
    match: Query = {
        '$and': [
            *clauses,
            {'$or': [{field: {'$type': _LISTED_TYPES[kind]}}, empty_clause(column, kind)]},
            {'$expr': {'$not': {'$isArray': f'${field}'}}},
        ]
    }
    value = f'${field}'
    empty = {'$in': [{'$ifNull': [value, None]}, [None, '']]}
    group: Query = {'_id': {'$cond': [empty, None, value]}, 'n': {'$sum': 1}}
    return [{'$match': match}, {'$group': group}, {'$limit': group_limit(column, max_options)}]


def named_as(names: list[str]) -> Query:
    """The stage that gives each group the one of ``names`` that the collection's collation takes for equal, if any."""
    among: Query = {'$literal': names}
    found: Query = {'$cond': [{'$gte': ['$$at', 0]}, {'$arrayElemAt': [among, '$$at']}, '$_id']}
    return {'$set': {'_id': {'$let': {'vars': {'at': {'$indexOfArray': [among, '$_id']}}, 'in': found}}}}


def group_limit(column: Column, max_options: int) -> int:
    """The most groups a list is read with: one more than a full list can hold, so that a list over the cap is told
    from a full one, the empty group included. A number's text may be held by three groups (an int, a double and a
    Decimal128, which ``list_value`` merges), so a number column reads three for each entry and the empty group: a
    read cut at the limit then holds more entries than ``max_options``, and one under it holds them all."""
    per_entry = 3 if type_of(column) == 'number' else 1
    return per_entry * max_options + 2


#: The one NaN every NaN is listed as: a NaN equals nothing, not even itself, so each would be an entry of its own
_NAN = Decimal('NaN')


def _decimal_of(value: float) -> Decimal:
    """``value`` as its option names it: a whole number within int64, which is sent back and compared exactly
    (``_number_equals``), in every digit, and any other by its shortest text."""
    whole = value.is_integer() and INT64[0] <= value <= INT64[1]
    return Decimal(int(value)) if whole else Decimal(repr(value))


def list_value(value: object) -> object:
    """A grouped value as the list holds it: a double or a Decimal128 as the decimal its text names, an int as it is
    (which equals that decimal and hashes as it does), so an int 1, a double 1.0 and a Decimal128 ``1`` are one entry,
    and a double 1.01 and a Decimal128 ``1.01`` another. A NaN is the one ``_NAN`` and an infinity its decimal, listed
    as ``NaN``, ``Infinity`` and ``-Infinity`` (PRD-R8). Any other value as it is."""
    match value:
        case float():
            number = _decimal_of(value)
        case Decimal128():
            number = value.to_decimal()
        case _:
            return value
    if number.is_nan():
        return _NAN
    return without_trailing_zeros(number) if number.is_finite() else number
