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
from .sent import reads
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
    makes is read back; one that reads nothing back, or no number, is taken at its word. None where the type converts
    nothing or writes SQL of its own, and for a whole number that it does not take.

    Raises:
        ValueError: ``value`` has a fraction that the type does not take, though it changes the whole numbers it takes.
    """
    if not _is_converting(kind) or defines(kind, _WRITES_SQL):
        return None
    made = _made(kind, value, dialect)
    if made is not None:
        return _around(made, kind, Decimal(value), dialect)
    return None if value == int(value) else _beside_the_fraction(kind, value, dialect)


def _around(made: Decimal, kind: TypeDecorator[object], asked: Decimal, dialect: Dialect) -> tuple[AsStored, AsStored]:
    """The whole numbers next to ``asked``, of which ``kind`` makes ``made``."""
    below, above = AsStored(math.floor(made)), AsStored(math.ceil(made))
    read = _read(kind, below, dialect)
    if read is None:
        return _untold(below, above, kind, asked, dialect)
    if asked in (read, _read(kind, above, dialect)):  # a float on its way falls just beside it
        return (below, below) if read == asked else (above, above)
    return (below, above) if below != above else _next_to(below, read, kind, asked, dialect)


def _untold(
    below: AsStored, above: AsStored, kind: TypeDecorator[object], asked: Decimal, dialect: Dialect
) -> tuple[AsStored, AsStored]:
    """The same where ``kind`` does not say how it reads them: next to a fraction the whole numbers beside it, if
    ``kind`` stores those as they are, else what it makes of ``asked``."""
    whole = AsStored(math.floor(asked)), AsStored(math.ceil(asked))
    return whole if whole[0] != whole[1] and _keeps(kind, whole, dialect) else (below, above)


def _next_to(
    stored: AsStored, read: Decimal, kind: TypeDecorator[object], asked: Decimal, dialect: Dialect
) -> tuple[AsStored, AsStored]:
    """``stored``, which reads as ``read``, and the whole number on the other side of ``asked``."""
    other = AsStored(stored + (1 if read < asked else -1))
    if _read(kind, other, dialect) == asked:
        return other, other
    return min(stored, other), max(stored, other)


def _is_converting(kind: TypeEngine[object]) -> TypeGuard[TypeDecorator[object]]:
    return isinstance(kind, TypeDecorator) and converts(kind)


def _made(kind: TypeDecorator[object], value: int | Decimal, dialect: Dialect) -> Decimal | None:
    """The number that ``kind`` makes of ``value``, or of the float next to it where it takes no ``Decimal``."""
    made = _number(_tried(bound_by_the_app, kind, value, dialect))
    return _number(_tried(bound_by_the_app, kind, float(value), dialect)) if made is None else made


def _beside_the_fraction(
    kind: TypeDecorator[object], value: int | Decimal, dialect: Dialect
) -> tuple[AsStored, AsStored]:
    """The whole numbers next to ``value``, a fraction that ``kind`` does not take, where it stores them as they are."""
    whole = AsStored(math.floor(value)), AsStored(math.ceil(value))
    if not _keeps(kind, whole, dialect):
        raise ValueError
    return whole


def _keeps(kind: TypeDecorator[object], whole: tuple[AsStored, AsStored], dialect: Dialect) -> bool:
    """Whether ``kind`` stores each number of ``whole`` as it is."""
    return all(_made(kind, int(number), dialect) == number for number in whole)


def _read(kind: TypeDecorator[object], stored: int, dialect: Dialect) -> Decimal | None:
    """The number that the table shows for ``stored``; None where ``kind`` leaves it as it is, or makes no number."""
    return _number(_tried(read_by_the_app, kind, int(stored), dialect)) if reads(kind) else None


def _number(value: object) -> Decimal | None:
    """``value`` as it is written, so that a float 0.1 is 0.1; None for what is no finite number."""
    try:
        read = Decimal(str(value))
    except InvalidOperation:
        return None
    return read if read.is_finite() else None


def as_taken(kind: TypeEngine[object], midnight: datetime, dialect: Dialect) -> datetime:
    """``midnight``, which a column without a time zone stores, as a value of which a type of the app's makes it: with
    the zone the type reads it with, without one, or in UTC. A type that is given none may read it in the process's own
    zone, which moves the day. One that makes it of none of the three is given ``midnight``, or UTC's where it refuses
    that."""
    if not _is_converting(kind):
        return midnight
    in_utc = midnight.replace(tzinfo=UTC)
    for value in (*_read_with_a_zone(kind, midnight, dialect), midnight, in_utc):
        if _is_stored_as(_tried(bound_by_the_app, kind, value, dialect), midnight):
            return value
    return in_utc if _tried(bound_by_the_app, kind, midnight, dialect) is None else midnight


def _is_stored_as(made: object, midnight: datetime) -> bool:
    """Whether ``made`` is ``midnight`` in a column that keeps no zone."""
    return isinstance(made, datetime) and made.replace(tzinfo=None) == midnight


def _read_with_a_zone(kind: TypeDecorator[object], midnight: datetime, dialect: Dialect) -> list[datetime]:
    """What ``kind`` reads ``midnight`` as, where it adds a zone."""
    read = _tried(read_by_the_app, kind, midnight, dialect)
    return [read] if isinstance(read, datetime) and read.tzinfo is not None else []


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
