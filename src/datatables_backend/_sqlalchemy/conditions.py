"""A plan's filters as SQL conditions, each number as its column compares it (PRD-F25)."""

from __future__ import annotations

from collections.abc import Callable
from collections.abc import Container
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC
from datetime import date
from datetime import datetime
from datetime import timedelta
from decimal import Decimal
import ipaddress
import math
import re
import struct
from typing import TYPE_CHECKING
from typing import assert_never
from typing import cast
from typing import override
import unicodedata
import uuid

from sqlalchemy import BigInteger
from sqlalchemy import Boolean
from sqlalchemy import Date
from sqlalchemy import DateTime
from sqlalchemy import Enum
from sqlalchemy import Float
from sqlalchemy import Integer
from sqlalchemy import Interval
from sqlalchemy import Numeric
from sqlalchemy import String
from sqlalchemy import Time
from sqlalchemy import Unicode
from sqlalchemy import Uuid
from sqlalchemy import and_
from sqlalchemy import cast as sql_cast
from sqlalchemy import false
from sqlalchemy import func
from sqlalchemy import literal
from sqlalchemy import not_
from sqlalchemy import or_
from sqlalchemy import type_coerce
from sqlalchemy.dialects.mssql import DATETIMEOFFSET
from sqlalchemy.dialects.oracle import BINARY_DOUBLE
from sqlalchemy.dialects.oracle import BINARY_FLOAT
from sqlalchemy.dialects.postgresql import INTERVAL
from sqlalchemy.sql import operators
from sqlalchemy.sql.elements import ClauseElement
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.types import NullType
from sqlalchemy.types import TypeDecorator
from sqlalchemy.types import TypeEngine

from .._plan import AnyEquals
from .._plan import AnyOneOf
from .._plan import Bound
from .._plan import Comparison
from .._plan import Contains
from .._plan import DateOneOf
from .._plan import Days
from .._plan import Empty
from .._plan import Equals
from .._plan import Filter
from .._plan import Not
from .._plan import NumberOneOf
from .._plan import OneOf
from .._plan import Part
from .._plan import Range
from .._plan import TextEquals
from .._plan import TextOneOf
from .._plan import by_kind
from .._plan import day_bounds
from .._plan import filter_needs
from .._plan import folds
from .._plan import mistake
from .._plan import without_trailing_zeros
from .converted import AsStored
from .converted import raises_for_a_plain_moment
from .converted import whole_beside
from .functions import DayStart
from .functions import cast_text
from .functions import day_text
from .functions import has_uuids
from .functions import number_text
from .functions import utc
from .functions import utc_midnight
from .sent import NoMemberError
from .sent import bound_by_the_app
from .shown import shown_as_empty
from .shown import shown_condition
from .shown import values_for
from .stored import Expr
from .stored import held_range
from .stored import integer_range
from .stored import is_integer
from .stored import python_type_of
from .stored import stored_on
from .stored import stored_type

if TYPE_CHECKING:
    from sqlalchemy.engine import Dialect

    from ..columns import Column
    from ..columns import ColumnType
    from ..protocol import InvalidFilterError

#: A number as a column compares it (``_number``): a Python value, or a bound parameter that carries its own type
type _Compared = int | float | Decimal | Expr

#: The digits SQL Server's decimal type holds at most. Its ODBC driver refuses to bind a longer number (measured)
_MSSQL_DECIMAL_DIGITS = 38
#: The most digits a DuckDB DECIMAL holds
_DUCKDB_DECIMAL_DIGITS = 38
#: What an Oracle NUMBER holds, and so what python-oracledb binds as one (a float too): a size below 1e126, none
#: nearer to zero than 1e-130 but zero itself, and 40 significant digits (MEASURED, python-oracledb 26.2.0, thin mode)
_ORACLE_NUMBER_BELOW = Decimal('1e126')
_ORACLE_NUMBER_FROM = Decimal('1e-130')
_ORACLE_NUMBER_DIGITS = 40


def _escape_like(value: str, dialect: Dialect) -> str:
    """``value`` with LIKE's wildcards escaped by ``\\``: ``%``, ``_``, and ``[`` (a character class on SQL Server)
    except on Oracle, which refuses an escape before any character but ``%``, ``_`` and the escape (ORA-01424)."""
    escaped = value.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
    return escaped if dialect.name == 'oracle' else escaped.replace('[', '\\[')


def _is_text(column: Expr) -> bool:
    """Whether the column holds text: a string type, or one whose values read as ``str`` itself. A subclass of ``str``
    is no text type's (PostgreSQL's ``BIT`` reads as SQLAlchemy's ``BitString``, and compares with no text), and a
    ``TypeDecorator`` without ``python_type`` is not assumed to hold text."""
    return isinstance(column.type, String) or python_type_of(column.type) is str


def filter_condition(node: Filter, column: Expr, dialect: Dialect) -> ColumnElement[bool]:
    """One condition on its column, built by the family of its kind (``by_kind``).

    Raises:
        InvalidFilterError: a number of the condition is one the column cannot be compared with (``_number``).
    """
    return shown_condition(node, column, dialect, lambda other: _stored_condition(other, column, dialect))


def _stored_condition(node: Filter, column: Expr, dialect: Dialect) -> ColumnElement[bool]:
    """One condition on what the column stores."""
    return by_kind(
        node,
        lambda wrapper: _wrapper_condition(wrapper, column, dialect),
        lambda text: _text_condition(text, column, dialect),
        lambda values: _values_condition(values, column, dialect),
        lambda ranged: _range_condition(ranged, column, dialect),
    )


def _wrapper_condition(node: Not | Empty, column: Expr, dialect: Dialect) -> ColumnElement[bool]:
    match node:
        case Not():
            negated = not_(filter_condition(node.node, column, dialect))
            # NULL is not equal to, does not contain and is not between anything, so it passes every negative
            # condition (PRD-F37), where SQL's own NOT would drop it. "Not empty" is the one it does not pass
            return negated if isinstance(node.node, Empty) else or_(negated, column.is_(None))
        case Empty():
            return empty_condition(column, node.type, dialect)
        case _:  # pragma: no cover  # unreachable, as in filter_condition
            assert_never(node)


def _text_condition(node: Contains | Part, column: Expr, dialect: Dialect) -> ColumnElement[bool]:
    match node:
        case Contains():
            return _contains_condition(node, column, dialect)
        case Part():
            return _part_condition(node, column, dialect)
        case _:  # pragma: no cover  # unreachable, as in filter_condition
            assert_never(node)


def _values_condition(node: AnyEquals | AnyOneOf, column: Expr, dialect: Dialect) -> ColumnElement[bool]:
    match node:
        case Equals():
            return _equals_condition(node, column, dialect)
        case OneOf():
            return _list_condition(node, column, dialect)
        case _:  # pragma: no cover  # unreachable, as in filter_condition
            assert_never(node)


def _contains_condition(node: Contains, column: Expr, dialect: Dialect) -> ColumnElement[bool]:
    pattern = f'%{_escape_like(node.value, dialect)}%'
    sql_type = _day_type(column, dialect)
    whole = _like(_text(column), pattern, dialect)
    if not isinstance(sql_type, Date | DateTime):
        return whole
    aware = _aware(sql_type)
    day = _like(day_text(utc(column) if aware else column), pattern, dialect)
    if node.column.type != 'string':
        return day
    # SearchBuilder's `contains` reads the whole text, which begins with the day; with a zone maybe not the day in UTC
    return or_(day, whole) if aware else whole


def _like(text: ColumnElement[str], pattern: str, dialect: Dialect) -> ColumnElement[bool]:
    """``text`` is like ``pattern`` in any case. SQL Server's older collations, the default one too, take an emoji for
    no character at all, so every text holds it: such a pattern is compared by code points, in ``NVARCHAR``, as a
    ``VARCHAR`` would lose the emoji under another collation."""
    if dialect.name == 'mssql' and any(map(_is_a_sign, pattern)):
        text = sql_cast(text, Unicode()).collate('Latin1_General_100_BIN2')
    return text.ilike(pattern, escape='\\')


def _is_a_sign(char: str) -> bool:
    """Whether ``char`` is past U+FFFF, or a sign as the older emoji are, but none of Latin-1, as °."""
    return char > '\uffff' or (char > '\u2000' and unicodedata.category(char) == 'So')


def _part_condition(node: Part, column: Expr, dialect: Dialect) -> ColumnElement[bool]:
    escaped = _escape_like(node.value, dialect)
    pattern = {'any': f'%{escaped}%', 'start': f'{escaped}%', 'end': f'%{escaped}'}[node.where]
    return _like(_text(column), pattern, dialect)


def _equals_condition(node: AnyEquals, column: Expr, dialect: Dialect) -> ColumnElement[bool]:
    if node.type == 'number':
        if _left_out(column, node.value, node.column, dialect):
            return false()
        number = _number(column, node.value, node.column, dialect, listed=False)
        single = _in_single(column, number, dialect)
        return column == number if single is None else column.in_([number, single])
    if node.type == 'boolean':
        return column == _boolean(column, node.value)
    return _text_equals(node, column, dialect)


def _text_equals(node: TextEquals, column: Expr, dialect: Dialect) -> ColumnElement[bool]:
    """A string column equals the value: folded where the column folds (``_folds``), else as sent (``_sent``)."""
    # The value is folded by the database too: Python lowers letters that SQLite's lower() leaves alone
    if _folds(node.column, column):
        return _lower(column) == func.lower(node.value)
    compared, sent = _sent(node.column, column, (node.value,), dialect, listed=False)
    return compared.in_(sent) if len(sent) > 1 else compared == sent[0] if sent else false()


def _list_condition(node: AnyOneOf, column: Expr, dialect: Dialect) -> ColumnElement[bool]:
    """A list of exact values, and the rows without a value where the list holds an empty entry (PRD-F17, PRD-F20),
    which is never one of its values."""
    parts = _listed(node, column, dialect) if node.values else []
    if node.empty:
        parts.append(empty_condition(column, node.type, dialect))
    return or_(false(), *parts)


def _listed(node: AnyOneOf, column: Expr, dialect: Dialect) -> list[ColumnElement[bool]]:
    """The conditions of a list's values, of which there is one at least, each compared as ``=`` compares it."""
    if node.type == 'number':
        return [_numbers_in(node, column, dialect)]
    if node.type == 'string':
        return [_texts_in(node, column, dialect)]
    if node.type == 'boolean':
        return [column.in_([_boolean(column, value) for value in node.values])]
    return _dates_in(node, column, dialect)


def _range_condition(node: Range | Days, column: Expr, dialect: Dialect) -> ColumnElement[bool]:
    match node:
        case Range():
            several = node.lower is not None and node.upper is not None  # the two values of a `between`
            lower, upper = _whole_bounds(node, column, dialect)
            return _between(
                column,
                replace(node, lower=lower, upper=upper).comparisons(),
                lambda value: _number(column, value, node.column, dialect, listed=several),
                dialect,
            )
        case Days():
            return _days(column, node.start, node.end, node.column, dialect)
        case _:  # pragma: no cover  # unreachable, as in filter_condition
            assert_never(node)


def _whole_bounds(node: Range, column: Expr, dialect: Dialect) -> tuple[Bound | None, Bound | None]:
    """The bounds of a number range. On a plain integer column a bound with a fraction is the whole number next to it
    inside the range, which every database compares exactly: ``< 7.5`` is ``<= 7`` and ``> 7.5`` is ``>= 8``. A float
    of the fraction may equal a whole number (8.0000000000000000001 is 8.0), and SQL Server's driver refuses a decimal
    of more than 38 digits. Under a ``TypeDecorator`` it is the whole number stored next to it (``whole_beside``)."""
    if not is_integer(stored_on(column.type, dialect)):
        return node.lower, node.upper
    return _inward(node, node.lower, 1, column, dialect), _inward(node, node.upper, 0, column, dialect)


def _inward(node: Range, bound: Bound | None, side: int, column: Expr, dialect: Dialect) -> Bound | None:
    """What the column stores on that ``side`` of ``bound`` (``_stored_beside``), included unless it is the bound
    itself."""
    if bound is None:
        return None
    beside = _stored_beside(column, bound.value, node.column, dialect)
    return Bound(beside[side], bound.included or beside[0] != beside[1])


def _stored_beside(
    column: Expr, value: int | Decimal, declared: Column, dialect: Dialect
) -> tuple[int | Decimal, int | Decimal]:
    """What an integer column stores at or below ``value`` and at or above it; ``value`` itself, which is then compared
    as a float where it has a fraction (``_integer``), under a type of the app's that converts nothing or does not
    tell. A fraction that such a type does not take is the user's mistake."""
    if not isinstance(column.type, TypeDecorator):
        return math.floor(value), math.ceil(value)
    try:
        return whole_beside(column.type, value, dialect) or (value, value)
    except ValueError:
        raise _not_taken(declared) from None


def _left_out(column: Expr, value: int | Decimal, declared: Column, dialect: Dialect) -> bool:
    """Whether ``value`` is a number that no row of an integer column equals, as one with a fraction: ``=`` matches
    nothing and a list leaves it out. Sent, it would be rounded on the way: PostgreSQL's cast to INTEGER makes 31.4 31,
    and a float makes 8.0000000000000000001 8. A type of the app's may hold it all the same, as 1.25 in cents, or hold
    no 1500, as one that keeps thousands."""
    if not is_integer(stored_on(column.type, dialect)):
        return False
    below, above = _stored_beside(column, value, declared, dialect)
    return below != above or _fraction(below)


def _number(column: Expr, value: int | Decimal, declared: Column, dialect: Dialect, *, listed: bool) -> _Compared:
    """``value`` as the column compares it, by the type the column stores (PRD-F25).

    An integer column has a range (as SQL Server's and PostgreSQL's integers have it): 16 bits for a ``SmallInteger``,
    64 for a ``BigInteger``, 32 for any other ``Integer``, from zero up where the type says it is unsigned (MySQL's);
    on SQLite, and for a value the source computes, 64 at least (``held_range``). On SQL Server a ``Numeric`` column
    takes a number of at most 38 digits in all, before and after the decimal point (a fraction's trailing zeros not
    counted), whatever the column declares: its driver refuses a longer one (measured). A
    number outside the integer range or past the 38 digits is the user's mistake, as is one wider than DuckDB compares
    with the column (``_duckdb_decimal``) or one an Oracle ``NUMBER`` cannot hold (``_oracle_number``). No other
    database bounds a ``Numeric`` column here: ``< 1000`` on a ``Numeric(5, 2)`` is a fair question, and they answer
    it.

    A number goes as the column compares. To an exact ``Numeric`` column it goes as a ``Decimal`` with every digit
    written but a fraction's trailing zeros, when it has a point or an exponent or lies outside the signed 64-bit range
    that a driver sends a whole number in. A plain integer column never gets a fraction (``_whole_bounds``,
    ``_left_out``); under a ``TypeDecorator`` that converts it, it goes as what the type stores for it (``AsStored``),
    under any other a range bound with one goes as the nearest float. A whole number written with a point (``8.0``) goes
    to an integer column as that whole number.
    To any other column (a ``Float``, an expression without a type) it goes as the nearest float, which holds every
    number a request may carry (at most 255 characters, below 1.8e308).

    The reason names ``declared`` and the bounds, which are the column's, not the user's; ``listed`` says the value is
    one of several (a list, or the two of a ``between``), as for ``parse_number``."""
    sql_type = stored_on(column.type, dialect)
    needed = filter_needs(declared, 'number', listed=listed)
    if is_integer(sql_type):
        return _integer(column, value, needed, declared, dialect)
    if isinstance(sql_type, Numeric) and not isinstance(sql_type, Float):  # a Float is a Numeric in SQLAlchemy 2.0
        compared = _exact_number(column, value, needed, declared, dialect)
        _refuse_unless_taken(declared, column.type, compared, dialect)
        return compared
    bound = value if _in_64_bits(value) else float(value)
    _refuse_unless_taken(declared, column.type, bound, dialect)
    return _oracle_number(bound, sql_type, needed, declared, dialect)


def _exact_number(column: Expr, value: int | Decimal, needed: str, declared: Column, dialect: Dialect) -> _Compared:
    """``value`` for a column that compares exactly (``_number`` says how), without a fraction's trailing zeros."""
    value = _oracle_number(value, stored_type(column), needed, declared, dialect)
    if isinstance(value, Decimal):
        value = without_trailing_zeros(value)
    if dialect.name == 'duckdb' and not isinstance(column.type, TypeDecorator):  # a decorator converts what it gets
        return _duckdb_decimal(column, value, needed, declared)
    return _decimal(column, value, needed, declared, dialect)


def _in_single(column: Expr, number: _Compared, dialect: Dialect) -> float | None:
    """What a column of single precision stores for ``number`` and shows as it, as 0.699999988 for 0.7; None where that
    is the number itself, or the column is of another type. Both are compared: a model may say single where the
    database holds double."""
    if not isinstance(number, float) or not _is_single(column.type, dialect):
        return None
    try:
        single: float = struct.unpack('f', struct.pack('f', number))[0]
    except OverflowError:  # no such column holds it
        return None
    return None if single in {number, 0.0} else single  # a number too small for the column is not its 0


#: What each database calls a type of single precision; ``FLOAT(p)`` is one up to 24 bits on all of them
_SINGLES = {
    'postgresql': {'REAL'},
    'mssql': {'REAL'},
    'mysql': {'FLOAT'},
    'mariadb': {'FLOAT'},
    'duckdb': {'FLOAT', 'REAL'},
}
_OF_BITS = re.compile(r'FLOAT\(([0-9]+)(?:, ?[0-9]+)?\)')


def _is_single(kind: TypeEngine[object], dialect: Dialect) -> bool:
    if dialect.name not in _SINGLES or not isinstance(kind, Float):
        return False
    name = kind.compile(dialect=dialect).upper()
    bits = _OF_BITS.match(name)
    return name.split(' ')[0] in _SINGLES[dialect.name] or (bits is not None and int(bits[1]) <= _SINGLE_BITS)


_SINGLE_BITS = 24


def _in_64_bits(value: object) -> bool:
    """Whether ``value`` is an ``int`` within the signed 64 bits a driver sends a whole number in."""
    return isinstance(value, int) and -(2**63) <= value < 2**63


def _oracle_number[N: int | float | Decimal](
    value: N, sql_type: TypeEngine[object], needed: str, declared: Column, dialect: Dialect
) -> N:
    """``value``, as it is bound. On Oracle a number a NUMBER cannot hold raises ``invalid_number``, as the user's
    mistake: python-oracledb would refuse to bind it (``DPY-4003``), a float too (``_check_oracle_number``). On
    another database, and on a ``BINARY_DOUBLE`` or ``BINARY_FLOAT`` column, which binds a float of its own type, any
    number a request may carry is bound."""
    if dialect.name != 'oracle' or isinstance(sql_type.dialect_impl(dialect), BINARY_DOUBLE | BINARY_FLOAT):
        return value
    _check_oracle_number(value, needed, declared)
    return value


def _check_oracle_number(value: float | Decimal, needed: str, declared: Column) -> None:
    """``invalid_number`` for a number an Oracle NUMBER cannot hold: of a size from 1e126, or nearer to zero than
    1e-130 but zero itself, or of more than 40 significant digits. A float, as the driver writes it, has at most 17,
    so only its size is refused."""
    exact = Decimal(repr(value)) if isinstance(value, float) else Decimal(value)  # a float as the driver writes it
    if exact and not _ORACLE_NUMBER_FROM <= abs(exact) < _ORACLE_NUMBER_BELOW:
        raise mistake(
            'datatables_number_out_of_range',
            f'{needed} whose size is below 1e126 and, unless it is 0, at least 1e-130.',
            declared,
        )
    significant = ''.join(map(str, exact.as_tuple().digits)).strip('0')  # no Decimal.normalize: it rounds to 28
    if len(significant) > _ORACLE_NUMBER_DIGITS:
        raise mistake(
            'datatables_number_out_of_range',
            f'{needed} of at most {_ORACLE_NUMBER_DIGITS} significant digits; shorten the number.',
            declared,
        )


def _integer(column: Expr, value: int | Decimal, needed: str, declared: Column, dialect: Dialect) -> _Compared:
    """``value`` for an integer column: a whole number must lie in the column's range (``_number`` says how)."""
    beside = _beside(column, value, dialect)
    if beside is not None:
        return _stored(column, beside[0], needed, declared, dialect)
    # Only a bound of a range under a TypeDecorator has a fraction here (`_whole_bounds`, `_left_out`). It is bound
    # as a float of its own: as the decorator's type, psycopg 3 and asyncpg would cast it to the impl's INTEGER,
    # which rounds 7.5 to 8
    if _fraction(value):
        return literal(_oracle_number(float(value), stored_type(column), needed, declared, dialect), Float())
    _refuse_unless_taken(declared, column.type, int(value), dialect)
    return _in_range(column, int(value), needed, declared, dialect)  # 8.0 is the whole number 8


def _in_range(column: Expr, number: int, needed: str, declared: Column, dialect: Dialect) -> _Compared:
    low, high = held_range(column, dialect)
    if not low <= number <= high:
        raise mistake('datatables_number_out_of_range', f'{needed} between {low} and {high}.', declared)
    if dialect.name == 'duckdb' and not _in_64_bits(number):
        return _duckdb_varint(column, number)
    kind = stored_on(column.type, dialect)
    return number if _declares(kind, number) else literal(number, BigInteger())


def _declares(kind: TypeEngine[object], number: int) -> bool:
    """Whether ``number`` lies in the range of ``kind``. One that only ``held_range`` allows is bound as 64 bits:
    psycopg 3 and asyncpg would cast it to the declared type."""
    low, high = integer_range(kind)
    return low <= number <= high


def _beside(column: Expr, value: int | Decimal, dialect: Dialect) -> tuple[AsStored, AsStored] | None:
    return (value, value) if isinstance(value, AsStored) else whole_beside(column.type, value, dialect)


def _stored(column: Expr, number: AsStored, needed: str, declared: Column, dialect: Dialect) -> Expr:
    """``number``, which a type of the app's made, as the integer column under it stores it, if that holds it."""
    kind = stored_on(column.type, dialect)
    low, high = held_range(column, dialect)
    if not low <= number <= high:
        raise mistake('datatables_number_out_of_range', f'{needed} that the column can hold.', declared)
    return literal(int(number), kind if _declares(kind, int(number)) else BigInteger())


def _duckdb_varint(column: Expr, number: int) -> _Compared:
    """``number``, wider than 64 bits, for a DuckDB integer column: for a ``VARINT``, which holds whole numbers of any
    length, as a cast of its text, since the driver binds at most 128 bits (MEASURED, DuckDB 2.0.1); for a narrower
    type, and under a ``TypeDecorator``, which converts what it is given, as it is."""
    if type(column.type).__name__ != 'VarInt':
        return number
    return sql_cast(literal(str(number), String()), column.type)


def _fraction(value: int | Decimal) -> bool:
    """Whether ``value`` has a fraction, which no whole number equals."""
    return isinstance(value, Decimal) and value != value.to_integral_value()


def _decimal(
    column: Expr, value: int | Decimal, needed: str, declared: Column, dialect: Dialect
) -> int | Decimal | Expr:
    """``value``, already without a fraction's trailing zeros (``_exact_number``), for a column that compares exactly:
    an ``int`` within 64 bits as that ``int`` (the driver's own integer), any other number as a ``Decimal`` with every
    digit written. SQL Server refuses a number of more than 38 digits in all, counted without those zeros, which is the
    user's mistake here (``_number``)."""
    if dialect.name == 'mssql' and _digits(value) > _MSSQL_DECIMAL_DIGITS:
        raise mistake(
            'datatables_number_out_of_range',
            f'{needed} with at most {_MSSQL_DECIMAL_DIGITS} digits in all, before and after the decimal point; '
            'shorten the number.',
            declared,
        )
    if _in_64_bits(value):
        return value
    if isinstance(column.type, TypeDecorator):  # it converts what it is given, so the column's own type must see it
        return Decimal(value)
    # Bound as a scale-free NUMERIC: asyncpg would cast a Decimal compared with the column to the column's own
    # NUMERIC(p, s), and a number with more digits than that overflowed it
    return literal(Decimal(value), Numeric())


def _duckdb_decimal(column: Expr, value: int | Decimal, needed: str, declared: Column) -> Expr:
    """``value`` for a DuckDB ``DECIMAL`` column, as a cast of its text, so that no driver turns it into a float
    (duckdb-engine leaves SQLAlchemy's ``supports_native_decimal`` off, which binds a ``Decimal`` as one).

    DuckDB compares two decimals in one type that holds both, of at most 38 digits: the more digits before the point of
    the two and the more after it. A comparison that needs more fails the query (MEASURED, DuckDB 2.0.1), so such a
    number is the user's mistake here."""
    column_whole, column_scale = _duckdb_digits(stored_type(column))
    exact = without_trailing_zeros(Decimal(value))
    _, digits, exponent = exact.as_tuple()
    scale = max(-int(exponent), 0)
    whole = max(len(digits) + int(exponent), 0) if any(digits) else 0
    if max(whole, column_whole) + max(scale, column_scale) > _DUCKDB_DECIMAL_DIGITS:
        raise mistake(
            'datatables_number_out_of_range',
            f'{needed} of at most {_DUCKDB_DECIMAL_DIGITS} digits, where the column counts {column_whole} digits '
            f'before the decimal point and {column_scale} after it; shorten the number.',
            declared,
        )
    return sql_cast(literal(f'{exact:f}', String()), Numeric(max(whole + scale, 1), scale))


def _duckdb_digits(stored: TypeEngine[object]) -> tuple[int, int]:
    """The digits a DuckDB ``DECIMAL`` column of the type ``stored`` holds before its point and after it. A ``NUMERIC``
    without a precision is DuckDB's ``DECIMAL(18, 3)``."""
    precision: int | None = getattr(stored, 'precision', None)
    scale_of_column: int | None = getattr(stored, 'scale', None)
    column_scale = (scale_of_column or 0) if precision else 3
    return (precision or 18) - column_scale, column_scale


def _digits(value: int | Decimal) -> int:
    """The digits of ``value`` before and after the decimal point, as SQL Server's decimal counts them (at most 38),
    the zeros at the end of a whole number included."""
    if isinstance(value, int):
        return len(str(abs(value))) if value else 0
    _, digits, point = value.as_tuple()
    exponent = int(point)  # a finite number's
    return max(len(digits) + exponent, 0) + max(-exponent, 0)


def _boolean(column: Expr, value: bool) -> bool | int:
    """``value`` as the column holds it: 1 or 0 for a number column declared boolean (a MySQL ``TINYINT(1)``), which
    PostgreSQL does not compare with a boolean."""
    return value if isinstance(stored_type(column), Boolean) else int(value)


def empty_condition(column: Expr, declared: ColumnType, dialect: Dialect) -> ColumnElement[bool]:
    """ "Empty" (PRD-F26): no value, and the empty string too where the column stores text, whatever type it is
    declared as. What it stores is its SQL type on this database, seen through every ``TypeDecorator`` around it:
    one may store another type on another database, as SQLAlchemy's GUID recipe does (a ``CHAR`` here, a ``UUID``
    on PostgreSQL). A string type holds text, and an ``Enum`` only when ``''`` is one of its values, since
    PostgreSQL refuses to compare a native enum with any other text. A column of another type (a ``Uuid``, a
    number, a date) is never compared with text. Only for an expression without a SQL type does the declaration
    decide. Oracle stores ``''`` as NULL, so there "empty" is NULL alone.

    The empty string is compared with what is stored, not sent through a ``TypeDecorator``, whose conversion is
    written for the values of its column and may refuse ``''``."""
    shown = shown_as_empty(column, dialect)
    if shown is not None:
        return shown
    stored = stored_on(column.type, dialect)
    # Oracle stores '' as no value, and `= ''` is never true there
    if not _holds_empty_text(stored, declared) or dialect.name == 'oracle':
        return column.is_(None)
    text = type_coerce(column, stored) if isinstance(column.type, TypeDecorator) else column
    return or_(column.is_(None), text == '')


def _holds_empty_text(stored: TypeEngine[object], declared: ColumnType) -> bool:
    """Whether a column that stores the type ``stored`` can hold ``''``, as ``empty_condition`` says."""
    if isinstance(stored, Enum):
        return '' in stored.enums
    if isinstance(stored, NullType):
        return declared == 'string'
    return isinstance(stored, String)


def _between(
    column: Expr,
    comparisons: Sequence[tuple[Comparison, int | Decimal]],
    value: Callable[[int | Decimal], _Compared],
    dialect: Dialect,
) -> ColumnElement[bool]:
    """The column lies between the bounds, each compared as it says (``Range.comparisons``); one of them may be open.
    ``value`` gives a bound's value as the column compares it."""
    return _all_of(column, [_end(comparison, column, value(bound), dialect) for comparison, bound in comparisons])


def _end(comparison: Comparison, column: Expr, bound: _Compared, dialect: Dialect) -> ColumnElement[bool]:
    """One end of a range. The number that a single-precision column stores for ``bound`` is that bound
    (``_in_single``), whichever side of it it lies on."""
    single, beyond = _in_single(column, bound, dialect), _COMPARED[comparison](column, bound)
    if single is None:
        return beyond
    return or_(beyond, column == single) if comparison in {'gte', 'lte'} else and_(beyond, column != single)


#: Each end's comparison as SQLAlchemy writes it
_COMPARED: dict[Comparison, Callable[[Expr, _Compared], ColumnElement[bool]]] = {
    'gte': lambda column, bound: column >= bound,
    'gt': lambda column, bound: column > bound,
    'lte': lambda column, bound: column <= bound,
    'lt': lambda column, bound: column < bound,
}


def _all_of(column: Expr, parts: list[ColumnElement[bool]]) -> ColumnElement[bool]:
    """Every one of a range's conditions on its ends; with both ends open (``<=`` the last day there is, PRD-F24)
    every row with a value."""
    if not parts:
        return column.is_not(None)
    return and_(*parts)  # one part compiles as that part alone


def _folds(declared: Column, column: Expr) -> bool:
    """Whether an exact match on a string column ignores case: its own SQL type is a string type (``String`` and
    its family, an ``Enum`` among them) or one that holds no text and is compared as its text (``_NO_TEXT``), it is
    not declared ``fold_case=False``, and no hook transforms what is searched for. Otherwise the comparison is sent
    plain (``_as_sent``), and the column's collation decides (PRD-D21, PRD-F9).

    A column with a type of its own (a ``TypeDecorator``, SQLAlchemy's ``Uuid``) is never folded: such a type
    converts values and compares them in its own way, which a fold would bypass. Neither is an expression declared
    without a type, which the library cannot know to be text."""
    return folds(declared) and isinstance(column.type, (String, *_NO_TEXT))


#: The SQL types of a column that holds no text and has no conversion of its own: a number, a boolean, a date or a time,
#: a PostgreSQL ``INTERVAL``, and SQLAlchemy's ``Interval``, a ``TypeDecorator`` that takes a ``timedelta`` alone
_NO_TEXT = (Integer, Numeric, Boolean, Date, DateTime, Time, INTERVAL, Interval)


#: The SQL types an exact match sends the value to as it is, as any text is one they can hold or a value they read:
#: text, an ``Enum``, a ``Uuid`` (whose value ``_typed`` reads), a ``TypeDecorator`` (which converts it itself) and an
#: expression without a type
_SENT_AS_IS = (String, Uuid, TypeDecorator, NullType)


#: An address as PostgreSQL's ``inet`` and ``cidr`` read it: digits, dots and colons, and a prefix length
_ADDRESS = re.compile(r'[0-9A-Fa-f:.]+(?:/[0-9]{1,3})?')


class _Addresses(Container[object]):
    """The values a PostgreSQL ``INET`` or ``CIDR`` column can match: an address as Python's ``ipaddress`` reads it
    (a network with no host bits set, for a ``CIDR``). PostgreSQL refuses any other text with an error, and the text of
    an address always carries its mask (``10.0.0.1/32``), so neither the text nor the column's own binder serves."""

    def __init__(self, network: bool) -> None:
        self._network: bool = network

    @override
    def __contains__(self, value: object) -> bool:
        if not _ADDRESS.fullmatch(str(value)):  # Python reads a netmask (`/255.0.0.0`) and a scope (`%eth0`) too
            return False
        try:
            _ = ipaddress.ip_network(str(value)) if self._network else ipaddress.ip_interface(str(value))
        except ValueError:
            return False
        return True


def _as_sent(declared: Column, column: Expr, dialect: Dialect) -> tuple[Expr, Container[object] | None]:
    """What a string column's exact match compares a value with, as sent, and the only values that can match, or
    None for any. A client's text never reaches a binder or a database that refuses it (#534).

    Only a type any text suits is sent the value as it is (``_SENT_AS_IS``), and a binary one its UTF-8 bytes
    (``_typed``). Any other column is compared as its text, as a search reads it: a number, a boolean or a date, which
    PostgreSQL refuses beside text, MySQL turns ``abc`` into 0 for, and SQL Server fails converting, and a type the
    library does not know, which may refuse text too (PostgreSQL's ``JSONB``, ``MONEY`` and ``BIT``, an ``ARRAY``):
    there a match is the column's text, and the database uses no index for it. A PostgreSQL ``INET`` or ``CIDR`` is
    compared as it is, with an address alone (``_Addresses``). PostgreSQL refuses to compare a native enum with any
    text that is none of its labels, and matches a label exactly, so only a label is sent there; elsewhere an
    ``Enum`` is text, and its collation decides (PRD-D21). A hook's result is sent as the hook returns it."""
    if declared.search_value is not None:
        return column, None
    sql_type: TypeEngine[object] = column.type
    labels = _known_labels(sql_type, dialect)
    return (column if labels is not None else _beside_text(column)), labels


def _beside_text(column: Expr) -> Expr:
    """``column`` as any text is compared with it (``_as_sent``)."""
    if not _takes_text(column.type):
        return cast('Expr', _text(column))
    return type_coerce(column, String()) if _is_strict(column.type) else column


def _is_strict(sql_type: TypeEngine[object]) -> bool:
    """Whether the type is an ``Enum`` that raises for a text that is none of its members."""
    return isinstance(sql_type, Enum) and bool(getattr(sql_type, 'validate_strings', False))


class _Converted(Container[object]):
    """The values that a type of the app's makes one of ``labels`` of."""

    def __init__(self, labels: Container[object], kind: TypeDecorator[object], dialect: Dialect) -> None:
        self._labels: Container[object] = labels
        self._kind: TypeDecorator[object] = kind
        self._dialect: Dialect = dialect

    @override
    def __contains__(self, value: object) -> bool:
        try:
            return bound_by_the_app(self._kind, value, self._dialect) in self._labels
        except NoMemberError:
            return not _is_strict(stored_on(self._kind, self._dialect))
        except Exception:  # what the app's own code raises is told by ``_typed``, or as the value is sent
            return True


def _known_labels(sql_type: TypeEngine[object], dialect: Dialect) -> Container[object] | None:
    """The only values a column of the type ``sql_type`` can match, or None for any, as ``_as_sent`` says: on PostgreSQL
    an ``INET``'s or a ``CIDR``'s addresses and a native enum's labels, also where a ``TypeDecorator`` stores one; on
    any database the members of a strict ``Enum`` that a ``TypeDecorator`` stores."""
    stored = stored_on(sql_type, dialect)
    labels = _labels_of(stored) if dialect.name == 'postgresql' else None
    if not isinstance(sql_type, TypeDecorator):
        return labels
    labels = cast('Enum', stored).enums if _is_strict(stored) else labels
    return None if labels is None else _Converted(labels, sql_type, dialect)


def _labels_of(sql_type: TypeEngine[object]) -> Container[object] | None:
    name = type(sql_type).__name__
    if name in {'INET', 'CIDR'}:
        return _Addresses(network=name == 'CIDR')
    if isinstance(sql_type, Enum) and bool(getattr(sql_type, 'native_enum', False)):
        return cast('Enum', sql_type).enums
    return None


def _takes_text(sql_type: TypeEngine[object]) -> bool:
    """Whether an exact match sends a value to a column of this type (``_SENT_AS_IS``, ``_binary``); SQLAlchemy's
    ``Interval`` is a ``TypeDecorator`` that takes no text."""
    return _binary(sql_type) or (isinstance(sql_type, _SENT_AS_IS) and not isinstance(sql_type, Interval))


def _binary(sql_type: TypeEngine[object]) -> bool:
    """Whether a type holds bytes, which an exact match sends the value's UTF-8 bytes (``_typed``)."""
    return python_type_of(sql_type) is bytes and not isinstance(sql_type, TypeDecorator)


def _text(column: Expr) -> ColumnElement[str]:
    """The column as text, for a search or a fold: itself when it holds text, else converted by a SQL ``CAST``. An
    ``Enum`` is cast too, and a ``Uuid`` read as text (``as_uuid=False``): PostgreSQL stores each as a type of its own,
    which has no text functions. A float column
    (``Float``, ``REAL``, ``DOUBLE``, also under a ``TypeDecorator``; a ``Numeric`` is none) is written by
    ``number_text``, so that no database writes it with fewer digits than the table shows (PRD-F23)."""
    if _is_text(column) and not isinstance(column.type, Enum) and not isinstance(stored_type(column), Uuid):
        return cast('ColumnElement[str]', column)  # its type's Python type is str or a subclass (`_is_text`)
    if isinstance(stored_type(column), Float):
        return number_text(column)
    return cast_text(column)


def _lower(column: Expr) -> Expr:
    """The column in lower case, as the database folds it, so that a case-sensitive collation matches too."""
    return func.lower(_text(column))


def _days(
    column: Expr, start: date | None, end: date | None, declared: Column, dialect: Dialect
) -> ColumnElement[bool]:
    """The column's day lies from ``start``, included, up to ``end``, not included, either of them open, whether it
    holds dates or datetimes."""
    parts: list[ColumnElement[bool]] = []
    if start is not None:
        parts.append(_from_day(column, start, declared, dialect))
    if end is not None:
        parts.append(not_(_from_day(column, end, declared, dialect)))
    return _all_of(column, parts)


#: The days asyncpg sends as PostgreSQL's ``-infinity`` and ``infinity``, which a row holds only where asyncpg stored it
_ENDS = (date.min, date.max)
_LAST_BUT_ONE = date.max - timedelta(days=1)


def _from_day(column: Expr, day: date, declared: Column, dialect: Dialect) -> ColumnElement[bool]:
    """The column's day is ``day`` or a later one. A ``Date`` column of the last day there is lies after the day before
    it, since asyncpg would send that day as ``infinity`` (``_ENDS``)."""
    if day == date.max and isinstance(_day_type(column, dialect), Date):
        return column > _LAST_BUT_ONE
    return column >= _start(column, day, declared, dialect)


def _start(column: Expr, day: date, declared: Column, dialect: Dialect) -> date | DayStart:
    """Where ``day`` begins as the column compares it: its midnight for a datetime, in UTC where the column carries a
    zone; and on PostgreSQL that of the last day there is for what has no type and may hold a time (``_ENDS``)."""
    sql_type = _day_type(column, dialect)
    if isinstance(sql_type, DateTime):
        return _midnight_of(column, day, declared, dialect)
    if (day, dialect.name) == (date.max, 'postgresql'):
        return DayStart(literal(datetime(day.year, day.month, day.day), DateTime()))
    _refuse_unless_taken(declared, column.type, day, dialect)
    return day


def _midnight_of(column: Expr, day: date, declared: Column, dialect: Dialect) -> DayStart:
    """The midnight that begins ``day``, in UTC where the datetime ``column`` carries a zone. A type of the app's that
    takes a moment without a zone is given the bare midnight and says which one it is; for one that raises for it, the
    midnight is the one that the column stores."""
    kind, midnight = column.type, datetime(day.year, day.month, day.day)
    if not isinstance(kind, TypeDecorator):
        return _bound(column, midnight, declared, dialect, aware=_aware(_day_type(column, dialect)))
    aware, stored = _aware(stored_type(column)), stored_on(kind, dialect)
    if aware or not raises_for_a_plain_moment(kind, midnight, dialect):
        return _bound(column, midnight, declared, dialect, aware=aware)
    return (
        DayStart(literal(midnight, stored))
        if _is_plain(stored)
        else _bound(column, midnight, declared, dialect, aware=True)
    )


def _is_plain(stored: TypeEngine[object]) -> bool:
    return isinstance(stored, DateTime) and not _aware(stored)


def _bound(column: Expr, midnight: datetime, declared: Column, dialect: Dialect, *, aware: bool) -> DayStart:
    if aware:
        return DayStart(utc_midnight(_given(column, midnight.replace(tzinfo=UTC), declared, dialect)))
    return DayStart(_given(column, midnight, declared, dialect))


def _given(column: Expr, value: datetime, declared: Column, dialect: Dialect) -> Expr:
    """``value`` as one of the column's own type."""
    _refuse_unless_taken(declared, column.type, value, dialect)
    return literal(value, column.type)


def _dates_in(node: DateOneOf, column: Expr, dialect: Dialect) -> list[ColumnElement[bool]]:
    """The row's day is one of the list's days. A column whose SQL type is a ``Date`` holds a day and nothing else, so
    its days are one IN list, but for the first and the last there is (``_ENDS``). Each of these, and each day of a
    column of any other type, a datetime or one only declared a date, which may hold a time, gets the day's two bounds,
    as ``=`` gives it: two parameters each, which PRD-F38's bounds keep within every database's limit (PRD-C17)."""
    held = _listed_as_days(column, node.values, dialect)
    for day in held:
        _refuse_unless_taken(node.column, column.type, day, dialect)
    ranges = [_days(column, *day_bounds(day), node.column, dialect) for day in node.values if day not in held]
    return [column.in_(held), *ranges] if held else ranges


def _listed_as_days(column: Expr, days: Sequence[date], dialect: Dialect) -> list[date]:
    return [day for day in days if day not in _ENDS] if isinstance(_day_type(column, dialect), Date) else []


def _numbers_in(node: NumberOneOf, column: Expr, dialect: Dialect) -> ColumnElement[bool]:
    # Each number is typed as `=` types it, by the column's own rules for a value of its Python type.
    # SQLAlchemy would type a whole list by its first entry: `1, 18446744073709551616` made both an INTEGER on
    # PostgreSQL, and SQLite binds no Decimal. A fraction on an integer column is left out (`_left_out`)
    held = [
        _number(column, value, node.column, dialect, listed=True)
        for value in node.values
        if not _left_out(column, value, node.column, dialect)
    ]
    return _is_one_of(column, held, dialect) if held else false()


def _is_one_of(column: Expr, numbers: Sequence[_Compared], dialect: Dialect) -> ColumnElement[bool]:
    singles = [_in_single(column, number, dialect) for number in numbers]
    sent = [*numbers, *(single for single in singles if single is not None)]
    return column.in_([typed_number(column, value) for value in sent])


def typed_number(column: Expr, value: object) -> object:
    """A number of an IN list typed as ``=`` types it, by the column's own rules for a value of its Python type: an
    IN list is typed by its first entry, and `1, 18446744073709551616` made both an INTEGER on PostgreSQL."""
    if isinstance(value, ClauseElement):
        return value
    return literal(value, column.type.coerce_compared_value(operators.eq, value))


def _texts_in(node: TextOneOf, column: Expr, dialect: Dialect) -> ColumnElement[bool]:
    """A string column is one of the list's values, compared as ``_text_equals`` compares one."""
    if _folds(node.column, column):
        return _lower(column).in_([func.lower(value) for value in node.values])
    compared, sent = _sent(node.column, column, node.values, dialect, listed=True)
    return compared.in_(sent) if sent else false()


def _sent(
    declared: Column, column: Expr, values: Sequence[object], dialect: Dialect, *, listed: bool
) -> tuple[Expr, list[object]]:
    """What a string column's exact match compares (``_as_sent``), and the values it sends, as the column takes them
    (``_typed``): those of ``values`` that can match."""
    compared, labels = _as_sent(declared, column, dialect)
    if declared.search_value is not None:
        return compared, list(values)
    held = values_for(column.type, values, dialect)
    held = held if labels is None else filter(labels.__contains__, held)
    typed = [_typed(declared, column, value, dialect, listed=listed) for value in held]
    return compared, [*typed, *map(_in_capitals, typed)] if _keeps_case(column.type, dialect) else typed


def _in_capitals(value: object) -> str:
    return str(value).upper()


def _keeps_case(kind: TypeEngine[object], dialect: Dialect) -> bool:
    """Whether a ``Uuid`` is stored as a text in the case that the app wrote it in, which its cell does not show: one of
    texts (``as_uuid=False``), where the column is not of the database's own UUID type."""
    return not has_uuids(kind, dialect) and isinstance(kind, Uuid) and not kind.as_uuid


def _typed(declared: Column, column: Expr, value: object, dialect: Dialect, *, listed: bool) -> object:
    """``value`` of an exact match as a ``Uuid`` column's type takes it (#517): the ``uuid.UUID`` it reads as, or
    that UUID's text where the type takes text (``as_uuid=False``), so a UUID in any case and spelling Python's
    ``uuid`` reads is compared as the one UUID. Sent as text, it fails the query where the type stores 32 hex digits
    (SQLite, MySQL), and its case and dashes would decide the match. A value of any other column, and a hook's
    result, go as sent (PRD-D15).

    Raises:
        InvalidFilterError: the value is no UUID, or none that a type of the app's takes: no row holds it, and the
            query fails on it.
    """
    sql_type = column.type
    if declared.search_value is not None or not isinstance(value, str):
        return value
    if isinstance(sql_type, Uuid):
        return _read_uuid(declared, value, as_uuid=sql_type.as_uuid, listed=listed)
    _refuse_unless_taken(declared, sql_type, value, dialect)
    return value.encode() if _binary(sql_type) else value


def _refuse_unless_taken(declared: Column, kind: TypeEngine[object], value: object, dialect: Dialect) -> None:
    if isinstance(kind, TypeDecorator) and not _is_taken(kind, value, dialect):
        raise _not_taken(declared)


def _not_taken(declared: Column) -> InvalidFilterError:
    fix = 'holds a value that the column cannot hold. Write it as the table shows it.'
    return mistake('datatables_value_not_of_its_type', f'The filter on "{declared.name}" {fix}', declared)


def _is_taken(kind: TypeDecorator[object], value: object, dialect: Dialect) -> bool:
    """Whether a type of the app's takes ``value``, which it tells by a ``ValueError``, as SQLAlchemy's GUID recipe does
    of a text that is no UUID; and whether what it makes of it is a UUID where a ``Uuid`` fails on another text
    (``_asks_for_a_uuid``). Any other error is the app's own, and is raised as SQLAlchemy sends the value."""
    try:
        made = bound_by_the_app(kind, value, dialect)
        if isinstance(made, str) and _asks_for_a_uuid(stored_on(kind, dialect), dialect):
            _ = uuid.UUID(made)
    except ValueError:
        return False
    except Exception:
        return True
    return True


def _asks_for_a_uuid(stored: TypeEngine[object], dialect: Dialect) -> bool:
    """Whether a text that is no UUID fails the request on a ``Uuid``: where SQLAlchemy takes a ``uuid.UUID`` alone, or
    the column is of the database's own UUID type. Elsewhere it is compared with the stored digits, and equals none."""
    return has_uuids(stored, dialect) or (isinstance(stored, Uuid) and stored.as_uuid)


def _read_uuid(declared: Column, value: str, *, as_uuid: bool, listed: bool) -> uuid.UUID | str:
    """``value`` as a ``Uuid`` column takes it: the ``uuid.UUID`` it spells where the type reads one (``as_uuid``),
    else that UUID's text (``_typed``)."""
    try:
        read = uuid.UUID(value)
    except ValueError:
        needed = filter_needs(declared, 'UUID', listed=listed)
        raise mistake('datatables_uuid_unreadable', f'{needed}, such as {_A_UUID}.', declared) from None
    return read if as_uuid else str(read)


#: The UUID a refusal shows as an example: RFC 4122's own
_A_UUID = 'f81d4fae-7dec-11d0-a765-00a0c91e6bf6'


def _day_type(column: Expr, dialect: Dialect) -> TypeEngine[object]:
    """What the column stores on ``dialect``, or what it stores by default where that is no day: a type of the app's may
    keep a moment as a text or a number on some databases, and takes a moment there too."""
    stored = stored_on(column.type, dialect)
    return stored if isinstance(stored, Date | DateTime) else stored_type(column)


def _aware(sql_type: TypeEngine[object]) -> bool:
    """Whether a column of this type carries a time zone (PRD-F21): a ``DateTime(timezone=True)``, or SQL Server's
    own ``DATETIMEOFFSET``, which a reflected table has and which does not set that flag."""
    return isinstance(sql_type, DATETIMEOFFSET) or (
        isinstance(sql_type, DateTime) and bool(getattr(sql_type, 'timezone', False))
    )
