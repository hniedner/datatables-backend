"""What a column stores on a dialect: its type through its decorators and variants, and an integer type's range; with
the expression types the other modules read."""

from __future__ import annotations

from collections.abc import Iterable
from collections.abc import Mapping
from itertools import chain
from typing import TYPE_CHECKING
from typing import cast

from sqlalchemy import BigInteger
from sqlalchemy import Enum
from sqlalchemy import Integer
from sqlalchemy import Interval
from sqlalchemy import Numeric
from sqlalchemy import SmallInteger
from sqlalchemy import String
from sqlalchemy import type_coerce
from sqlalchemy.sql import Select
from sqlalchemy.sql.elements import ColumnClause
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.sql.elements import TypeCoerce
from sqlalchemy.types import TypeDecorator
from sqlalchemy.types import TypeEngine

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sqlalchemy.engine import Dialect

#: A column or an expression. No code relies on its static value type (the T of ColumnElement[T]); where the SQL type
#: matters, the code reads ``column.type`` at run time. SQLTable reads its columns through a plain FromClause, whose
#: columns SQLAlchemy types ``KeyedColumnElement[Any]``, so they fit
type Expr = ColumnElement[object]
#: The SELECT of a page: one value per declared column
type RowsSelect = Select[*tuple[object, ...]]


def impl_of(declared: TypeEngine[object]) -> TypeEngine[object]:
    """The type ``declared`` stores: a ``TypeDecorator``'s own, else itself."""
    while isinstance(declared, TypeDecorator):  # one may decorate another
        declared = cast('TypeEngine[object]', declared.impl_instance)
    return declared


def types_within(kind: object) -> Iterator[TypeEngine[object]]:
    """``kind`` and every type inside it, whatever it calls them: a decorator's, a variant's for each database, an
    array's items', those of a list of tuples."""
    seen, waiting = set[int](), [kind]
    while waiting:
        each = waiting.pop()
        if isinstance(each, TypeEngine) and id(cast('object', each)) not in seen:
            seen.add(id(cast('object', each)))
            yield cast('TypeEngine[object]', each)
            waiting.extend(chain.from_iterable(map(_listed, vars(cast('object', each)).values())))


def _listed(held: object) -> Iterable[object]:
    """What an attribute of a type holds, in a list or a mapping or by itself."""
    if isinstance(held, Mapping):
        return cast('Mapping[object, object]', held).values()
    return cast('Iterable[object]', held) if isinstance(held, list | tuple) else (held,)


def defines(kind: TypeEngine[object], methods: frozenset[str]) -> bool:
    """Whether a class of the app's in ``kind``, at any depth, defines one of ``methods``."""
    classes = chain.from_iterable(type(each).__mro__ for each in types_within(kind))
    written = (each for each in classes if not each.__module__.startswith(('sqlalchemy.', 'sqlmodel.')))
    return any(not methods.isdisjoint(vars(each)) for each in written)


def as_variant(column: Expr, dialect: Dialect) -> Expr:
    """The column as the type it has on ``dialect`` where ``with_variant`` gives it another there (a ``String`` that
    is PostgreSQL's ``INET``), which is what the database stores and compares; the SQL is the same. An integer whose
    variant is an integer takes the variant's range only where it holds the declared one: ``Integer().with_variant(
    BigInteger(), 'sqlite')`` is 64 bits there; ``BigInteger().with_variant(Integer(), 'sqlite')``, SQLAlchemy's
    recipe for a key SQLite autoincrements, stays 64 bits, and an unsigned type whose variant is signed (a database
    with no unsigned type) stays unsigned. SQLAlchemy keeps the variants in
    ``_variant_mapping`` (2.0 and 2.1), which no public name reads for one dialect."""
    variant = _variant_of(column.type, dialect)
    if variant is None or _narrows(column.type, variant):
        return column
    return cast('Expr', type_coerce(column, variant))


def variant_on(declared: TypeEngine[object], dialect: Dialect) -> TypeEngine[object]:
    """``declared``, or its variant on ``dialect``."""
    return _variant_of(declared, dialect) or declared


def _variant_of(declared: TypeEngine[object], dialect: Dialect) -> TypeEngine[object] | None:
    variants = cast('Mapping[str, TypeEngine[object]]', getattr(declared, '_variant_mapping', None) or {})
    return variants.get(dialect.name)


def _narrows(declared: TypeEngine[object], variant: TypeEngine[object]) -> bool:
    """Whether both types are integers and ``variant`` misses a number ``declared`` holds (``integer_range``)."""
    if not (is_integer(declared) and is_integer(variant)):
        return False
    (low, high), (lowest, highest) = integer_range(declared), integer_range(variant)
    return not (lowest <= low and high <= highest)


def stored_type(column: Expr) -> TypeEngine[object]:
    """The type the column stores, seen through every ``TypeDecorator`` around it but an ``Interval``, which stores a
    date-time where the database has no interval type and is no date (PRD-D22)."""
    stored = column.type
    while isinstance(stored, TypeDecorator) and not isinstance(stored, Interval):
        stored = stored.impl_instance
    return stored


def stored_on(declared: TypeEngine[object], dialect: Dialect) -> TypeEngine[object]:
    """The type ``declared`` stores on ``dialect``, seen through every ``TypeDecorator`` and variant in it, an
    ``Interval`` as in ``stored_type``. An integer keeps the wider range of the two, as in ``as_variant``."""
    variant = _variant_of(declared, dialect)
    if variant is not None and not _narrows(declared, variant):
        return stored_on(variant, dialect)
    if isinstance(declared, TypeDecorator) and not isinstance(declared, Interval):
        return stored_on(cast('TypeEngine[object]', declared.load_dialect_impl(dialect)), dialect)
    return declared


def as_stored(column: Expr) -> Expr:
    """The column as its option list reads it: an ``Enum`` as the text it stores, which a selection is compared with
    (PRD-F47), not as the member SQLAlchemy makes of it, whose name need not be that text (``values_callable``). The
    SQL is the same."""
    return type_coerce(column, String()) if isinstance(stored_type(column), Enum) else column


def sql_type_name(sql_type: TypeEngine[object]) -> str:
    """The SQL type's name, as the integrator wrote it: an ``Interval`` compiles to ``DATETIME`` by default."""
    return 'INTERVAL' if isinstance(sql_type, Interval) else str(sql_type)


def is_integer(sql_type: TypeEngine[object]) -> bool:
    """Whether a type holds whole numbers: an ``Integer`` that is no ``Numeric`` (Oracle's ``NUMBER`` is both, and
    holds fractions)."""
    return isinstance(sql_type, Integer) and not isinstance(sql_type, Numeric)


#: The bits, and whether they are unsigned, of the integer types a dialect names for itself, by class name: MySQL's
#: (whose ``unsigned`` flag decides the sign) and duckdb_engine's, which are plain ``Integer`` subclasses
_INTEGER_TYPES: dict[str, tuple[int, bool]] = {
    'TINYINT': (8, True),  # SQL Server's and Sybase's hold 0 to 255; MySQL's says itself whether it is unsigned
    'MEDIUMINT': (24, False),
    'TinyInteger': (8, False),
    'UTinyInteger': (8, True),
    'UInt8': (8, True),
    'USmallInteger': (16, True),
    'UInt16': (16, True),
    'UInteger': (32, True),
    'UInt32': (32, True),
    'UBigInteger': (64, True),
    'UInt64': (64, True),
    'HugeInteger': (128, False),
    'UHugeInteger': (128, True),
    'VarInt': (1024, False),  # DuckDB's has no range; this one holds every number a request may carry (255 digits)
}


#: The signed 64 bits that SQLite holds in every integer column, and a sum of integers on every database
_IN_64_BITS = (-(2**63), 2**63 - 1)


def held_range(column: Expr, dialect: Dialect) -> tuple[int, int]:
    """The lowest and the highest whole number an integer column holds on ``dialect``: its type's (``integer_range``),
    and 64 bits at least on SQLite, whatever width the column declares, and for a value the source computes:
    SQLAlchemy types the sum of an ``Integer`` as an ``Integer``, and the database gives it more bits. An unsigned type
    holds no negative number there either, and a type of another database's own keeps its range on SQLite."""
    kind = stored_on(column.type, dialect)
    low, high = integer_range(kind)
    on_sqlite = dialect.name == 'sqlite' and type(kind).__name__ not in _INTEGER_TYPES
    if on_sqlite or _is_computed(column):
        return min(low, _IN_64_BITS[0]) if low else 0, max(high, _IN_64_BITS[1])
    return low, high


def _is_computed(column: Expr) -> bool:
    """Whether ``column`` is, at the root of the source's subqueries, anything but a column: a sum, a product."""
    while isinstance(column, TypeCoerce):  # `as_variant` writes one
        column = cast('Expr', column.clause)
    return any(not isinstance(root, ColumnClause) or root.is_literal for root in column.base_columns)


def integer_range(sql_type: TypeEngine[object]) -> tuple[int, int]:
    """The lowest and the highest number an integer type holds: by the dialect's own name where it has one
    (``_INTEGER_TYPES``), else 16 bits for a ``SmallInteger``, 64 for a ``BigInteger`` and 32 for any other
    ``Integer``; from zero up where the type is unsigned: by its own ``unsigned`` flag where it has one (MySQL's),
    else by the name."""
    default = 16 if isinstance(sql_type, SmallInteger) else 64 if isinstance(sql_type, BigInteger) else 32
    bits, unsigned = _INTEGER_TYPES.get(type(sql_type).__name__, (default, False))
    if getattr(sql_type, 'unsigned', unsigned):
        return 0, 2**bits - 1
    return -(2 ** (bits - 1)), 2 ** (bits - 1) - 1


def python_type_of(sql_type: TypeEngine[object]) -> type | None:
    """The Python type a SQL type's values read as, or None where the type does not say."""
    try:
        return sql_type.python_type
    except NotImplementedError:
        return None
