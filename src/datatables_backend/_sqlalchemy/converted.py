"""What a type of the app's (a ``TypeDecorator``) stores for a number with a fraction and for the start of a day: a
column may hold 1.25 as 125 cents, or a moment with its zone as UTC without one (PRD-F21, PRD-F25)."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC
from datetime import datetime
from decimal import Decimal
from decimal import InvalidOperation
import math
from typing import TYPE_CHECKING
from typing import TypeGuard

from sqlalchemy.types import TypeDecorator
from sqlalchemy.types import TypeEngine

from .sent import bound_by_the_app
from .sent import converts
from .sent import read_by_the_app
from .stored import defines

if TYPE_CHECKING:
    from sqlalchemy.engine import Dialect

#: SQL of the type's own around a value, of which only the database knows what it makes
_WRITES_SQL = frozenset(('bind_expression',))


class AsStored(int):
    """A whole number as the column stores it, which the column's type has converted already."""


def whole_beside(kind: TypeEngine[object], value: int | Decimal, dialect: Dialect) -> tuple[AsStored, AsStored] | None:
    """The whole numbers that a column of the app's type ``kind`` stores next to ``value``, at or below it and at or
    above it: one and the same where a row can hold ``value`` itself. A type may round what it cannot store, so what it
    makes is read back. None where the type converts nothing, or does not tell."""
    if not _is_converting(kind) or defines(kind, _WRITES_SQL):
        return None
    made = _number(_tried(bound_by_the_app, kind, value, dialect))
    return None if made is None else _next_to(made, kind, Decimal(value), dialect)


def _next_to(
    made: Decimal, kind: TypeDecorator[object], asked: Decimal, dialect: Dialect
) -> tuple[AsStored, AsStored] | None:
    """The whole numbers next to ``made``, which ``kind`` makes of ``asked``."""
    if made != made.to_integral_value():
        return AsStored(math.floor(made)), AsStored(math.ceil(made))
    return _around(int(made), asked, _number(_tried(read_by_the_app, kind, int(made), dialect)))


def _is_converting(kind: TypeEngine[object]) -> TypeGuard[TypeDecorator[object]]:
    return isinstance(kind, TypeDecorator) and converts(kind)


def _around(stored: int, asked: Decimal, read: Decimal | None) -> tuple[AsStored, AsStored] | None:
    """``stored``, which reads as ``read``, and its neighbour on the other side of ``asked``."""
    if read is None:
        return None
    return AsStored(stored - (read > asked)), AsStored(stored + (read < asked))


def _number(value: object) -> Decimal | None:
    """``value`` as it is written, so that a float 0.1 is 0.1; None for what is no finite number."""
    try:
        read = Decimal(str(value))
    except InvalidOperation:
        return None
    return read if read.is_finite() else None


def as_taken(kind: TypeEngine[object], midnight: datetime, dialect: Dialect) -> datetime:
    """``midnight``, which a column without a time zone stores, as a value that a type of the app's takes for it: with
    the zone the type reads it with, or in UTC where the type refuses one without. A type that is given none may read
    it in the process's own zone, which moves the day."""
    if not _is_converting(kind):
        return midnight
    read = _tried(read_by_the_app, kind, midnight, dialect)
    if _has_a_zone(read) and _tried(bound_by_the_app, kind, read, dialect) == midnight:
        return read
    return midnight if _tried(bound_by_the_app, kind, midnight, dialect) else midnight.replace(tzinfo=UTC)


def _has_a_zone(value: object) -> TypeGuard[datetime]:
    return isinstance(value, datetime) and value.tzinfo is not None


def _tried(
    convert: Callable[[TypeDecorator[object], object, Dialect], object],
    kind: TypeDecorator[object],
    value: object,
    dialect: Dialect,
) -> object:
    """What the app's code makes of ``value``; None where it raises, as for a value that it does not take."""
    try:
        return convert(kind, value, dialect)
    except Exception:
        return None
