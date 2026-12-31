"""The SQL functions written for each dialect (``@compiles``): a column's UTC time, a day's bounds and text, and a
value's text (PRD-F21, PRD-F23, PRD-F42). They register when this module is imported, which ``conditions`` does."""

from __future__ import annotations

from datetime import datetime
from functools import reduce
from typing import TYPE_CHECKING
from typing import cast

from sqlalchemy import DOUBLE_PRECISION
from sqlalchemy import TIMESTAMP
from sqlalchemy import Date
from sqlalchemy import DateTime
from sqlalchemy import Float
from sqlalchemy import Numeric
from sqlalchemy import String
from sqlalchemy import Time
from sqlalchemy import Uuid
from sqlalchemy import case
from sqlalchemy import cast as sql_cast
from sqlalchemy import func
from sqlalchemy import literal_column
from sqlalchemy.dialects.oracle import BINARY_DOUBLE
from sqlalchemy.dialects.oracle import BINARY_FLOAT
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.sql.expression import FunctionElement

from .stored import stored_type

if TYPE_CHECKING:
    from sqlalchemy import ColumnElement
    from sqlalchemy import Dialect
    from sqlalchemy.sql.compiler import SQLCompiler
    from sqlalchemy.types import TypeEngine

#: The size from which PostgreSQL writes a `real` with an exponent: 1234567 as 1.234567e+06 is measured, the size
#: itself is INFERRED from its six digits of precision
_EXPONENT_FROM = 1_000_000


class utc(FunctionElement[datetime]):  # noqa: N801
    """A timezone-aware column as its UTC time, where the database would otherwise give its day in another zone
    (PRD-F42): PostgreSQL and DuckDB in the session's, SQL Server and Oracle in the offset the value was stored with.
    Elsewhere it is the column itself: SQLite and a MySQL ``DATETIME`` store no offset, and a MySQL ``TIMESTAMP`` is
    read through the session's ``time_zone``, which the app sets (PRD-F21)."""

    type: TypeEngine[datetime] = DateTime()
    inherit_cache: bool | None = True


@compiles(utc)
def _utc_default(element: utc, compiler: SQLCompiler, **kw: object) -> str:
    return compiler.process(element.clauses, **kw)


@compiles(utc, 'postgresql')
@compiles(utc, 'duckdb')
def _utc_postgresql(element: utc, compiler: SQLCompiler, **kw: object) -> str:
    return f"({compiler.process(element.clauses, **kw)} AT TIME ZONE 'UTC')"


@compiles(utc, 'oracle')
def _utc_oracle(element: utc, compiler: SQLCompiler, **kw: object) -> str:
    """A ``TIMESTAMP WITH TIME ZONE`` in UTC. SQLAlchemy writes a ``DateTime(timezone=True)`` on Oracle as a ``DATE``,
    which stores no offset, so it is the column itself; an Oracle ``TIMESTAMP(timezone=True)`` stores one."""
    value = compiler.process(element.clauses, **kw)
    return f'SYS_EXTRACT_UTC({value})' if _zoned_on_oracle(element, compiler) else value


def _zoned_on_oracle(element: utc | utc_midnight, compiler: SQLCompiler) -> bool:
    """Whether the expression ``element`` wraps is an Oracle ``TIMESTAMP WITH TIME ZONE``, not the ``DATE`` that
    SQLAlchemy creates for a ``DateTime(timezone=True)``."""
    stored = stored_type(element.clauses.clauses[0]).dialect_impl(compiler.dialect)
    return isinstance(stored, TIMESTAMP) and bool(stored.timezone)


@compiles(utc, 'mssql')
def _utc_mssql(element: utc, compiler: SQLCompiler, **kw: object) -> str:
    return f"SWITCHOFFSET({compiler.process(element.clauses, **kw)}, '+00:00')"


class utc_midnight(FunctionElement[datetime]):  # noqa: N801
    """A UTC midnight that bounds a timezone-aware column's day (``_days``), bound as it is, as the column's type.
    python-oracledb writes an aware datetime's wall time without its offset, which Oracle then reads in the session's
    zone (MEASURED 2026-12-16, python-oracledb 26.2.0), so on Oracle a midnight for a ``TIMESTAMP WITH TIME ZONE`` is
    given UTC back. The ``DATE`` SQLAlchemy creates for a ``DateTime(timezone=True)`` there stores the UTC wall time
    (PRD-F21) and gets the midnight as it is."""

    type: TypeEngine[datetime] = DateTime(timezone=True)
    inherit_cache: bool | None = True


@compiles(utc_midnight)
def _utc_midnight_default(element: utc_midnight, compiler: SQLCompiler, **kw: object) -> str:
    return compiler.process(element.clauses, **kw)


@compiles(utc_midnight, 'oracle')
def _utc_midnight_oracle(element: utc_midnight, compiler: SQLCompiler, **kw: object) -> str:
    midnight = compiler.process(element.clauses, **kw)
    return f"FROM_TZ(CAST({midnight} AS TIMESTAMP), '+00:00')" if _zoned_on_oracle(element, compiler) else midnight


class DayStart(FunctionElement[datetime]):
    """The midnight that bounds a datetime column's day (``_days``), bound as the column's type. SQLite holds a datetime
    as text, which SQLAlchemy writes as ``2024-03-05 00:00:00.000000``, Django, raw SQL and most other writers as
    ``2024-03-05 00:00:00``, and some as the bare day ``2024-03-05``; each sorts before the one before it. So on SQLite
    a bound in SQLAlchemy's default layout is cut to its day, which sorts at or before every spelling of that midnight
    and after every time of the day before. A bound in any other layout, a type's own ``storage_format`` among them, is
    left as it is (#494)."""

    type: TypeEngine[datetime] = DateTime()
    inherit_cache: bool | None = True


@compiles(DayStart)
def _day_start_default(element: DayStart, compiler: SQLCompiler, **kw: object) -> str:
    return compiler.process(element.clauses, **kw)


@compiles(DayStart, 'sqlite')
def _day_start_sqlite(element: DayStart, compiler: SQLCompiler, **kw: object) -> str:
    bound = compiler.process(element.clauses, **kw)
    return f"CASE WHEN substr({bound}, 11) = ' 00:00:00.000000' THEN substr({bound}, 1, 10) ELSE {bound} END"


class day_text(FunctionElement[str]):  # noqa: N801
    """A date or datetime column as ``YYYY-MM-DD`` text, so a free-text search can match a day."""

    type: TypeEngine[str] = String()
    inherit_cache: bool | None = True


@compiles(day_text)
def _day_text_default(element: day_text, compiler: SQLCompiler, **kw: object) -> str:
    return f'CAST({compiler.process(element.clauses, **kw)} AS VARCHAR(10))'


@compiles(day_text, 'sqlite')
def _day_text_sqlite(element: day_text, compiler: SQLCompiler, **kw: object) -> str:
    """``date(x)``, which SQLite documents as ``strftime('%Y-%m-%d', x)``: no ``%`` in the SQL, which a driver or
    wrapper with ``%s`` placeholders would read as one (Django's query log formats it, #499)."""
    return f'date({compiler.process(element.clauses, **kw)})'


@compiles(day_text, 'mssql')
def _day_text_mssql(element: day_text, compiler: SQLCompiler, **kw: object) -> str:
    return f'CONVERT(VARCHAR(10), {compiler.process(element.clauses, **kw)}, 23)'


@compiles(day_text, 'oracle')
def _day_text_oracle(element: day_text, compiler: SQLCompiler, **kw: object) -> str:
    return f"to_char({compiler.process(element.clauses, **kw)}, 'YYYY-MM-DD')"


@compiles(day_text, 'postgresql')
def _day_text_postgresql(element: day_text, compiler: SQLCompiler, **kw: object) -> str:
    """A day after the last one Python holds, or before the first, as that one (PRD-F24): ``to_char`` writes nothing for
    ``infinity`` and ``-infinity``, which asyncpg stores for those two days and reads as them."""
    day = compiler.process(element.clauses, **kw)
    return (
        f"CASE WHEN {day} > '9999-12-31' THEN '9999-12-31' WHEN {day} < '0001-01-01' THEN '0001-01-01' "
        f"ELSE to_char({day}, 'YYYY-MM-DD') END"
    )


@compiles(day_text, 'duckdb')
def _day_text_duckdb(element: day_text, compiler: SQLCompiler, **kw: object) -> str:
    """DuckDB's ``CAST(... AS VARCHAR(10))`` keeps a timestamp's time, as the length is not enforced (MEASURED,
    DuckDB 2.0.1); its day, as a date, is written ``YYYY-MM-DD``."""
    return f'CAST(CAST({compiler.process(element.clauses, **kw)} AS DATE) AS VARCHAR)'


@compiles(day_text, 'mysql')
@compiles(day_text, 'mariadb')
def _day_text_mysql(element: day_text, compiler: SQLCompiler, **kw: object) -> str:
    """The first ten characters of the value's text, which MySQL and MariaDB write as ``YYYY-MM-DD ...`` for a date,
    a ``DATETIME`` and a ``TIMESTAMP`` (in the session's zone). No ``DATE_FORMAT``: its ``%`` is written ``%%`` for a
    driver with ``%s`` placeholders, and a driver with ``?`` ones sends it doubled, which reads as literal text."""
    return f'LEFT(CAST({compiler.process(element.clauses, **kw)} AS CHAR), 10)'


class number_text(FunctionElement[str]):  # noqa: N801
    """A float column as text, so a free-text search can match the number as the table shows it (PRD-F23). The
    database's own cast, except on SQL Server, whose ``CAST`` keeps six digits (``1.23457e+006`` for 1234567), and on
    PostgreSQL, whose ``real`` text writes 1234567 as ``1.234567e+06``: either would lose the row to a search for the
    number shown. Not on a ``Numeric``, which every database writes whole."""

    type: TypeEngine[str] = String()
    inherit_cache: bool | None = True


@compiles(number_text)
def _number_text_default(element: number_text, compiler: SQLCompiler, **kw: object) -> str:
    return compiler.process(sql_cast(element.clauses.clauses[0], String), **kw)


class cast_text(FunctionElement[str]):  # noqa: N801
    """A column that holds no text and no float, as text: the database's own ``CAST``, except on Oracle
    (``_oracle_text``), for a ``Uuid`` that may be stored as 32 hexadecimal digits (``_uuid_text``) and for a time of
    day on SQLite (``_cast_text_sqlite``)."""

    type: TypeEngine[str] = String()
    inherit_cache: bool | None = True


@compiles(cast_text)
def _cast_text_default(element: cast_text, compiler: SQLCompiler, **kw: object) -> str:
    column = element.clauses.clauses[0]
    if _maybe_digits(column, compiler.dialect):
        return compiler.process(_uuid_text(column, compiler.dialect), **kw)
    return compiler.process(sql_cast(column, String), **kw)


@compiles(cast_text, 'mssql')
def _cast_text_mssql(element: cast_text, compiler: SQLCompiler, **kw: object) -> str:
    """A date and a datetime by ISO 8601's order, as every other database writes one: SQL Server's own ``CAST`` writes
    ``Jul 15 2026 11:59PM``."""
    column = element.clauses.clauses[0]
    if isinstance(stored_type(column), Date | DateTime):
        return f'CONVERT(VARCHAR(40), {compiler.process(column, **kw)}, 121)'
    return _cast_text_default(element, compiler, **kw)


@compiles(cast_text, 'sqlite')
def _cast_text_sqlite(element: cast_text, compiler: SQLCompiler, **kw: object) -> str:
    """SQLAlchemy stores a ``Time`` on SQLite as text that always has six digits after the second
    (``12:30:00.000000``); a cell shows a whole second without them, so they are taken off its text."""
    text = _cast_text_default(element, compiler, **kw)
    if isinstance(stored_type(element.clauses.clauses[0]), Time):
        return f"replace({text}, '.000000', '')"
    return text


def _maybe_digits(column: ColumnElement[object], dialect: Dialect) -> bool:
    """Whether ``column`` is a ``Uuid``, also under a ``TypeDecorator``, that its database may store as 32 hexadecimal
    digits: any but one of a database's own UUID type. Only a database that always has the type is taken to use it, as
    SQLAlchemy's ``supports_native_uuid`` says no for SQL Server through pyodbc, whose column is a
    ``UNIQUEIDENTIFIER``, and for MariaDB up to SQLAlchemy 2.0, where Django creates its own ``UUID``."""
    kind = stored_type(column)
    return not has_uuids(kind, dialect) and isinstance(kind, Uuid)


def has_uuids(kind: TypeEngine[object], dialect: Dialect) -> bool:
    """Whether the column of a ``Uuid`` is surely of the database's own UUID type."""
    return isinstance(kind, Uuid) and kind.native_uuid and dialect.name in _WITH_UUIDS


#: The databases whose own UUID type a ``Uuid`` is, unless declared ``native_uuid=False``
_WITH_UUIDS = frozenset({'postgresql', 'mssql', 'duckdb'})

#: Where the five groups of a UUID's text begin in its 32 hexadecimal digits, and how long each is
_UUID_GROUPS = ((1, 8), (9, 4), (13, 4), (17, 4), (21, 12))


def _uuid_text(column: ColumnElement[object], dialect: Dialect) -> ColumnElement[str]:
    """The text of a UUID with the hyphens the table shows and a user types, whether the database stores them or not:
    the hyphens its text has are taken out first, then the five groups are joined."""
    part = func.substring if dialect.name == 'mssql' else func.substr  # SQL Server has no SUBSTR, Oracle no SUBSTRING
    stored = sql_cast(column, _ORACLE_TEXT if dialect.name == 'oracle' else String)
    digits = func.replace(stored, literal_column("'-'"), literal_column("''"), type_=String)
    groups = [part(digits, *map(literal_column, map(str, group)), type_=String) for group in _UUID_GROUPS]
    return reduce(lambda text, group: text.concat(literal_column("'-'")).concat(group), groups)


#: The significant digits Oracle's text of a BINARY_DOUBLE and of a BINARY_FLOAT keeps (``_oracle_text``)
_ORACLE_FLOAT_DIGITS = {BINARY_DOUBLE: 15, BINARY_FLOAT: 7}

#: The type Oracle casts a value to text as: its ``CAST`` needs a length (ORA-00906 without one). SQLAlchemy 2.1 gives a
#: lengthless ``String`` 4000, the most a ``VARCHAR2`` holds by default; 2.0 writes a bare ``VARCHAR2`` (#698). So the
#: length is given here, and both write ``VARCHAR2(4000 CHAR)``
_ORACLE_TEXT = String(4000)


@compiles(number_text, 'oracle')
@compiles(cast_text, 'oracle')
def _oracle_text(element: number_text | cast_text, compiler: SQLCompiler, **kw: object) -> str:
    """Oracle's text of a value, by a fixed format: its ``CAST`` writes a date by the session's ``NLS_DATE_FORMAT``
    (``05-MAR-24``), a number without the zero before its point (``.7``) and a ``BINARY_DOUBLE`` with an exponent
    (``1.7E+001``), MEASURED on Oracle Database Free 23.26. A date is written ``YYYY-MM-DD``, a date-time
    ``YYYY-MM-DD HH24:MI:SS``. A number is written whole (``TM9``), with its leading zero; a ``BINARY_DOUBLE`` is
    rounded to 15 significant digits and a ``BINARY_FLOAT`` to 7 first, as Oracle has no shortest text of a binary
    float and its full one writes 0.7 as ``.69999999999999996``. Oracle's ``FLOAT``, ``REAL`` and ``DOUBLE PRECISION``
    are decimal numbers, written whole."""
    column = element.clauses.clauses[0]
    stored = stored_type(column).dialect_impl(compiler.dialect)
    value = compiler.process(column, **kw)
    if isinstance(stored, DateTime):
        return f"TO_CHAR({value}, 'YYYY-MM-DD HH24:MI:SS')"
    if isinstance(stored, Date):
        return f"TO_CHAR({value}, 'YYYY-MM-DD')"
    if _maybe_digits(column, compiler.dialect):
        return compiler.process(_uuid_text(column, compiler.dialect), **kw)
    if not isinstance(stored, Numeric | Float):  # a Float is no Numeric in SQLAlchemy 2.1
        return compiler.process(sql_cast(column, _ORACLE_TEXT), **kw)
    return _oracle_number_text(value, cast('TypeEngine[object]', stored))


def _oracle_number_text(value: str, stored: TypeEngine[object]) -> str:
    """The compiled number ``value`` as Oracle text, with its leading zero, as ``_oracle_text`` says."""
    text = f"TO_CHAR({value}, 'TM9')"
    digits = next((kept for kind, kept in _ORACLE_FLOAT_DIGITS.items() if isinstance(stored, kind)), None)
    if digits is not None:
        # Rounded as a NUMBER, which a CASE would turn back into a binary float. NaN, infinity and a size a NUMBER
        # does not hold (the cast overflows, ORA-01426, or rounds to 0) have no NUMBER, and zero has no logarithm: they
        # keep Oracle's own text (`Nan`, `Inf`, `0`, `9.9999999999999997E+199`)
        rounded = f'ROUND(CAST({value} AS NUMBER), {digits - 1} - FLOOR(LOG(10, ABS({value}))))'
        special = f'{value} IS NAN OR {value} IS INFINITE OR {value} = 0 OR NOT ABS({value}) BETWEEN 1e-125 AND 1e125'
        text = f"CASE WHEN {special} THEN TO_CHAR({value}) ELSE TO_CHAR({rounded}, 'TM9') END"
    return f"REGEXP_REPLACE({text}, '^(-?)\\.', '\\10.')"


# A `real` of a million or more is written with an exponent (1.234567e+06), so it is widened to a double, whose text
# writes it whole. A smaller one keeps its own text: a double writes a `real` by its binary value (0.7 as
# 0.699999988079071). A double column's text is the same in both branches
@compiles(number_text, 'postgresql')
def _number_text_postgresql(element: number_text, compiler: SQLCompiler, **kw: object) -> str:
    number = element.clauses.clauses[0]
    widened = sql_cast(sql_cast(number, DOUBLE_PRECISION), String)
    return compiler.process(case((func.abs(number) < _EXPONENT_FROM, sql_cast(number, String)), else_=widened), **kw)


# FORMAT without a culture follows the session's language (Microsoft's documentation, not run here); with 'de-DE' it
# writes a comma, and it refuses 'invariant' (measured, docs/decisions/006)
@compiles(number_text, 'mssql')
def _number_text_mssql(element: number_text, compiler: SQLCompiler, **kw: object) -> str:
    return f"FORMAT({compiler.process(element.clauses, **kw)}, 'R', 'en-US')"
