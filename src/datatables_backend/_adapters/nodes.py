"""What an adapter is given and what it gives back (PRD-X1, PRD-X3, PRD-X4): the kinds of filter, the order of a page,
the counts of an option list and the refusal of a value."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING
from typing import Literal

from ..protocol import DataTablesError

if TYPE_CHECKING:
    from datetime import date
    from decimal import Decimal

    from ..columns import ColumnType


@dataclass(frozen=True, slots=True, kw_only=True)
class SourceField:
    """A declared column as an adapter reads it.

    Args:
        name: The column's name, the one a message may hold.
        source: What the database calls it (``Column.field``, else its name).
        type: Its declared type, ``'string'`` where none is declared.
    """

    name: str
    source: str
    type: ColumnType


@dataclass(frozen=True, slots=True, kw_only=True)
class TextMatch:
    """The field's text holds ``value``, in any case: anywhere, at its start, at its end, or as the whole of it. On a
    number the text is its digits and on a date ``YYYY-MM-DD``, both with ``where='any'`` alone. No character of
    ``value`` is a wildcard."""

    field: SourceField
    value: str
    where: Literal['any', 'start', 'end', 'whole']


@dataclass(frozen=True, slots=True, kw_only=True)
class InList:
    """The field equals one of ``values``, of which there is at least one. ``fold`` says that text is compared in any
    case; without it the comparison is exact, in case and in blanks. The values are of the field's type, but for a
    column with a ``search_value`` hook: there they are what the hook returned, of any type, and never None."""

    field: SourceField
    values: tuple[object, ...]
    fold: bool


@dataclass(frozen=True, slots=True, kw_only=True)
class RangeEnd:
    """One end of a ``Range``: a number, or a day, and whether it belongs to the range."""

    value: int | Decimal | date
    included: bool


@dataclass(frozen=True, slots=True, kw_only=True)
class Range:
    """The field lies between two ends, of which at least one is given. Days run from one, included, up to another, not
    included."""

    field: SourceField
    lower: RangeEnd | None = None
    upper: RangeEnd | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class Missing:
    """The field has no value; on a string field ``''`` is none either."""

    field: SourceField


@dataclass(frozen=True, slots=True, kw_only=True)
class And:
    """Every one of ``nodes`` matches; there is at least one."""

    nodes: tuple[FilterNode, ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class Or:
    """Any one of ``nodes`` matches; there is at least one."""

    nodes: tuple[FilterNode, ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class Not:
    """Every row that ``node`` does not match, a row without a value among them."""

    node: FilterNode


#: Every kind of filter an adapter compiles
type FilterNode = TextMatch | InList | Range | Missing | And | Or | Not


@dataclass(frozen=True, slots=True, kw_only=True)
class OrderEntry:
    """One field a page is ordered by. A row without a value is the lowest, in both directions."""

    field: SourceField
    descending: bool


@dataclass(frozen=True, slots=True, kw_only=True)
class ValueCounts:
    """A field's distinct values with the number of rows that hold each, for an option list.

    Args:
        counts: Each value, of the field's declared type, with its rows; none that ``Missing`` matches.
        missing: The rows ``Missing`` matches.
        truncated: Whether the field has more values than were read.
    """

    counts: Sequence[tuple[object, int]]
    missing: int = 0
    truncated: bool = False


class RefusedValueError(DataTablesError, ValueError):
    """An adapter's ``compile`` raises it for a value its database cannot hold or compare (PRD-X6). The user's own is
    answered with the code of the field's type; one of a scope or a base filter is the app's mistake, and this error.

    Args:
        field: The field the value is compared with.
        takes: What the field takes, to end the sentence "The filter on ... needs": ``'a number between -5 and 5'``. It
            never holds the value.
    """

    def __init__(self, field: SourceField, takes: str) -> None:
        super().__init__(f'The filter on "{field.name}" needs {takes}.')
        self.field: SourceField = field
        self.takes: str = takes
