"""A key of a ranked list or of a draw as the key column stores it (PRD-F48)."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from inspect import getattr_static
import math
from numbers import Integral
from typing import TYPE_CHECKING
from typing import Literal
from typing import cast
import uuid

from sqlalchemy import Enum
from sqlalchemy import Float
from sqlalchemy import Integer
from sqlalchemy import Numeric
from sqlalchemy import String
from sqlalchemy import Uuid
from sqlalchemy import type_coerce
from sqlalchemy.types import NullType
from sqlalchemy.types import TypeDecorator
from sqlalchemy.types import TypeEngine

from .conditions import typed_number
from .stored import Expr
from .stored import as_variant
from .stored import integer_range
from .stored import is_integer

if TYPE_CHECKING:
    from collections.abc import Callable

    from sqlalchemy.engine import Dialect

type _KeyKind = Literal['whole number', 'text', 'UUID']

#: What a key column of each kind stores, and what a ranked list's key is to be for it (PRD-F48)
_KEY_FORM: dict[_KeyKind, tuple[str, str]] = {
    'whole number': ('whole numbers', 'an int'),
    'text': ('text', 'a str'),
    'UUID': ('UUIDs', 'a uuid.UUID or its text'),
}
#: What a ``TypeDecorator`` of a key column may define of ``TypeDecorator``'s own: its stored type and the conversion
#: of a value in Python. Anything else (a processor of its own, SQL around the bound value or the column, another
#: comparison) a list bound in the stored type would bypass, and one SQLAlchemy adds later is refused until named
_DECORATOR_TAKES = frozenset(
    {
        'impl',
        'cache_ok',
        'load_dialect_impl',
        'process_bind_param',
        'process_result_value',
        'process_literal_param',
        'copy',
        'coerce_to_is_types',
        'compare_values',
        'sort_key_function',
    }
)
#: The whole numbers a ranked list takes, whatever the key column declares: signed 64 bits, which every driver binds
#: alike as an integer
_KEY_RANGE = (-(2**63), 2**63 - 1)


@dataclass(frozen=True)
class RankedKey:
    """How a ranked list meets the table's key column on one database (PRD-F48): the column as the type it stores
    there, which the list is bound in; the column as the driver reads it, with no conversion of SQLAlchemy's, which the
    page reads the key back as (a decimal type of a driver with no decimals of its own reads a whole number through a
    float); the kind of key the stored type holds; and the ``TypeDecorator`` whose bind conversion each key passes
    first, once, where the column's type has one."""

    column: Expr
    raw: Expr
    stored: TypeEngine[object]
    kind: _KeyKind
    converter: TypeDecorator[object] | None
    dialect: Dialect

    def key(self, place: int, key: object) -> object:
        """``key``, at ``place`` in the list, in the form the rows are ranked by: an ``int``, a ``str`` or a
        ``uuid.UUID``.

        Raises:
            TypeError: the key is not of the column's kind, or the decorator's conversion raises for it.
            ValueError: a whole number outside the integer column's range, a ``Decimal`` that is no whole number,
                or text that is no UUID.
        """
        value = self._converted(place, key)
        given = f'ranked[{place}] is of type {type(key).__name__}'
        if value is not key:
            given += f', which {type(self.converter).__name__} binds as type {type(value).__name__}'
        stores, form = _KEY_FORM[self.kind]
        wrong = f'{given}, and the key column stores {stores}: pass each key as {form}.'
        if self.kind == 'whole number':
            return self._whole_number(place, value, wrong)
        if self.kind == 'UUID':
            return _uuid_key(place, value, wrong)
        return _text_key(place, value, wrong)

    def _converted(self, place: int, key: object) -> object:
        """``key`` as the decorator's bind conversion makes it, where the column's type has one."""
        if self.converter is None:
            return key
        try:
            return cast('object', self.converter.process_bind_param(key, self.dialect))  # typed Any
        except Exception as refused:  # whatever the app's conversion raises; its message may hold the key
            raise TypeError(
                f'ranked[{place}] is of type {type(key).__name__}, which the key column type '
                f'{type(self.converter).__name__} does not convert, as its conversion raised {type(refused).__name__}: '
                'pass each key as a value that type binds.'
            ) from refused

    def _whole_number(self, place: int, value: object, wrong: str) -> int:
        """``value`` as the ``int`` it is, within what the column and its database hold."""
        if isinstance(value, bool) or not isinstance(value, Integral | Decimal):
            raise TypeError(wrong)
        number = _whole_decimal(place, value) if isinstance(value, Decimal) else int(value)
        _check_whole_number(place, number, self.stored)  # before int(), which takes long for a Decimal of 1E+5000000
        return int(number)

    def bound(self, key: object) -> object:
        """A key in the form ``key`` returns, as the list binds it in the stored type. A whole number is bound as the
        search binds one in a list (``typed_number``), each on its own, since SQLAlchemy types an IN list of ``int``
        by its first entry."""
        if isinstance(key, uuid.UUID):
            return key if getattr(self.stored, 'as_uuid', True) else str(key)
        return typed_number(self.column, key) if isinstance(key, int) else key

    def read(self, value: object) -> object:
        """A key the page read back as the driver reads it, in the form ``key`` returns: a whole number as an ``int``
        (a decimal column's ``Decimal`` too), a UUID's text as the ``uuid.UUID`` it spells, and text as a ``str``, also
        where the database holds another type under a column declared text (SQLite's INTEGER, DuckDB's UUID)."""
        form, read = _READ_AS[self.kind]
        return value if isinstance(value, form) else read(value)


#: The form a key of each kind is read back in, and how a value in another form is read as one (``RankedKey.read``)
_READ_AS: dict[_KeyKind, tuple[type, Callable[[object], object]]] = {
    'whole number': (int, lambda value: int(cast('int | Decimal', value))),
    'UUID': (uuid.UUID, lambda value: uuid.UUID(str(value))),
    'text': (str, str),
}


def _whole_decimal(place: int, value: Decimal) -> Decimal:
    """``value``, a ``Decimal`` that is a whole number; ``ValueError`` for one that is not, or is not finite."""
    if not value.is_finite() or value != value.to_integral_value():
        raise ValueError(
            f'ranked[{place}] is a Decimal that is no whole number, and the key column stores whole numbers: '
            'pass each key as an int.'
        )
    return value


def _uuid_key(place: int, value: object, wrong: str) -> uuid.UUID:
    """``value`` as the ``uuid.UUID`` it is or spells (any spelling ``uuid.UUID`` reads)."""
    if isinstance(value, uuid.UUID):
        return value
    if not isinstance(value, str):
        raise TypeError(wrong)
    try:
        return uuid.UUID(value)
    except ValueError:
        raise ValueError(
            f'ranked[{place}] is text that is no UUID, and the key column stores UUIDs: pass each key as '
            f'{_KEY_FORM["UUID"][1]}.'
        ) from None


def _check_whole_number(place: int, number: int | Decimal, stored: TypeEngine[object]) -> None:
    """``ValueError`` for a whole number outside the range the key column's declared type holds (an integer type's,
    ``integer_range``, or a ``Numeric(p, 0)``'s ``p`` digits), or outside the signed 64 bits a ranked list takes
    (``_KEY_RANGE``), compared as numbers."""
    declared = _declared_range(stored)
    if declared is not None:
        lowest, highest, held, wider = declared
        if not lowest <= number <= highest:
            raise ValueError(
                f'ranked[{place}] is a whole number outside the range the key column declares, {held}: leave it '
                f'out, or declare the column {wider} where it holds wider numbers.'
            )
    if not _KEY_RANGE[0] <= number <= _KEY_RANGE[1]:
        raise ValueError(
            f'ranked[{place}] is a whole number outside the signed 64 bits ranked takes, {_KEY_RANGE[0]} to '
            f'{_KEY_RANGE[1]}: leave it out.'
        )


def _declared_range(stored: TypeEngine[object]) -> tuple[int, int, str, str] | None:
    """The lowest and the highest whole number the key column's declared type holds, as a message writes that range,
    and the wider type a message suggests; None for a ``Numeric(scale=0)``, which declares no digits."""
    if is_integer(stored):
        lowest, highest = integer_range(stored)
        return lowest, highest, f'{lowest} to {highest}', 'a BigInteger'
    precision = cast('int | None', getattr(stored, 'precision', None))
    if precision is None:
        return None
    highest = cast('int', 10**precision) - 1  # a precision is never negative
    return -highest, highest, f'at most {precision} digits', 'with more digits'


def _text_key(place: int, value: object, wrong: str) -> str:
    """``value`` as the text it is: text every database binds, which encodes as UTF-8 (no lone surrogate) and holds no
    NUL, which PostgreSQL stores in no text."""
    if not isinstance(value, str):
        raise TypeError(wrong)
    try:
        _ = value.encode()
    except UnicodeEncodeError:
        bindable = False
    else:
        bindable = '\x00' not in value
    if not bindable:
        raise ValueError(
            f'ranked[{place}] is text every database cannot bind: pass each key as text that encodes as UTF-8 and '
            'holds no NUL character.'
        )
    return value


def ranked_key(column: Expr, dialect: Dialect, name: str = 'ranked') -> RankedKey:
    """How a ranked list, or the nearest rows of a query vector (``name``, which the messages name), meets ``column``,
    the table's key, on ``dialect`` (``RankedKey``).

    Raises:
        TypeError: the column stores no whole number, text or UUID (``key_kind``), or a type of the app's own
            (``_check_library_type``), or its type is a decorator a list bound in the stored type would bypass
            (``_stored_key_type``).
    """
    stored, converter = _stored_key_type(column, dialect, name)
    _check_library_type(stored, dialect, name)
    kind = key_kind(stored)
    if kind is None:
        numeric = ' Declare a whole-number one as Integer, BigInteger or Numeric(p, 0).'
        raise TypeError(
            f"{name} needs a key column that stores whole numbers, text or UUIDs, and this table's "
            f'key stores {type(stored).__name__}: key the table by a column of one of those kinds.'
            f'{numeric if isinstance(stored, Numeric) and not isinstance(stored, Float) else ""}'
        )
    if _loses_digits(stored, dialect):
        raise TypeError(_DIGITS.format(name=name))
    coerced = cast('Expr', type_coerce(column, stored))
    return RankedKey(coerced, cast('Expr', type_coerce(column, NullType())), stored, kind, converter, dialect)


#: The digits of a whole number that a float holds, each of them
_OF_A_FLOAT = 15
_DIGITS = (
    '{name} finds rows by their key, and duckdb-engine sends this one, a decimal of more than 15 digits, through a '
    'float, which would find another row: set engine.dialect.supports_native_decimal = True right after create_engine, '
    'or store the key as BigInteger.'
)


def _loses_digits(stored: TypeEngine[object], dialect: Dialect) -> bool:
    """Whether the driver may change a key of the type ``stored`` on its way: duckdb-engine's decimals."""
    is_sent_as_float = dialect.name == 'duckdb' and not dialect.supports_native_decimal
    return is_sent_as_float and isinstance(stored, Numeric) and (stored.precision or math.inf) > _OF_A_FLOAT


def _stored_key_type(
    column: Expr, dialect: Dialect, name: str
) -> tuple[TypeEngine[object], TypeDecorator[object] | None]:
    """The type ``column`` stores on ``dialect``: its type there, a variant included, and for a ``TypeDecorator`` the
    type it loads there, its variant there included; and the decorator where it converts a key as it binds it
    (``RankedKey.converter``).

    Raises:
        TypeError: the decorator loads another decorator, or defines more of ``TypeDecorator``'s own than
            ``_DECORATOR_TAKES``.
    """
    declared = as_variant(column, dialect).type
    if not isinstance(declared, TypeDecorator):
        return declared, None
    type_name = type(declared).__name__
    loaded = cast('TypeEngine[object]', declared.load_dialect_impl(dialect))
    stored = as_variant(cast('Expr', type_coerce(column, loaded)), dialect).type
    if isinstance(stored, TypeDecorator):
        raise TypeError(
            f'{name} needs a key column that stores whole numbers, text or UUIDs, and its type {type_name} is a '
            f'TypeDecorator over another, {type(stored).__name__}: key the table by a column of a plain type or of '
            'one TypeDecorator over it.'
        )
    own = _own_definitions(declared)
    if own:
        raise TypeError(
            f'{name} needs a key column that stores whole numbers, text or UUIDs in a type whose keys bind and compare '
            f'as its rows do, and its type {type_name} defines {", ".join(own)}, which a list of keys bound in the '
            'type it stores would bypass: key the table by a column of a plain type, or of a TypeDecorator that '
            'converts in process_bind_param and process_result_value alone.'
        )
    return stored, declared if _overrides(declared, 'process_bind_param') else None


def _own_definitions(decorator: TypeDecorator[object]) -> list[str]:
    """The public names of ``TypeDecorator``'s own that the class of ``decorator`` defines anew and
    ``_DECORATOR_TAKES`` does not name, sorted."""
    return sorted(
        attribute
        for attribute in vars(TypeDecorator)
        if not attribute.startswith('_') and attribute not in _DECORATOR_TAKES and _overrides(decorator, attribute)
    )


def _check_library_type(stored: TypeEngine[object], dialect: Dialect, name: str) -> None:
    """``TypeError`` for a stored type whose class SQLAlchemy or the dialect's own package does not define: a type of
    the app's own may convert a value as it binds or reads it, which a list bound and read in the stored type would
    bypass. A ``TypeDecorator`` over a type of SQLAlchemy's is no such type (``_stored_key_type``)."""
    module = type(stored).__module__
    if module.startswith('sqlalchemy.') or module.split('.')[0] == type(dialect).__module__.split('.')[0]:
        return
    raise TypeError(
        f'{name} needs a key column that stores whole numbers, text or UUIDs in a type of SQLAlchemy or of its '
        f"dialect, and this table's key stores "
        f'{type(stored).__name__} of {module}: declare the key column with the SQLAlchemy type it is stored as, or '
        'with a TypeDecorator over that type.'
    )


def key_kind(stored: TypeEngine[object]) -> _KeyKind | None:
    """The kind of key a column of the type ``stored`` holds (PRD-F48), None for none: a ``Numeric`` holds whole
    numbers only with a scale of 0, or with none and a precision (SQL's ``NUMERIC(p)`` is ``NUMERIC(p, 0)``), and is
    decided first, as Oracle's ``NUMBER`` is an ``Integer`` too; a ``Float`` (a ``Numeric`` with a precision and no
    scale) holds fractions; an integer type holds keys where its range fits in 64 bits, signed or not
    (``integer_range``: DuckDB's wider ones are bound by no driver alike); an ``Enum`` is a ``String`` of a few
    values, and no key."""
    if issubclass(type(stored), Integer | Numeric):  # a Float is a Numeric
        return 'whole number' if _holds_whole_keys(stored) else None
    return next((kind for sql_type, kind in _KEY_KINDS if isinstance(stored, sql_type)), None)


#: The kind of key each SQL type that holds no number holds, the first that fits deciding (``key_kind``)
_KEY_KINDS: tuple[tuple[type, _KeyKind | None], ...] = ((Uuid, 'UUID'), (Enum, None), (String, 'text'))


def _holds_whole_keys(stored: TypeEngine[object]) -> bool:
    """Whether an integer or decimal type holds whole-number keys, as ``key_kind`` says."""
    if isinstance(stored, Float):
        return False
    if issubclass(type(stored), Numeric):
        scale = cast('int | None', getattr(stored, 'scale', None))
        return scale == 0 if scale is not None else getattr(stored, 'precision', None) is not None
    lowest, highest = integer_range(stored)
    return lowest >= -(2**63) and highest <= 2**64 - 1


def _overrides(decorator: TypeDecorator[object], name: str) -> bool:
    """Whether the class of ``decorator`` gives ``name`` a definition of its own over ``TypeDecorator``'s."""
    return getattr_static(type(decorator), name) is not getattr_static(TypeDecorator, name)
