# Two cells of one type are compared, whichever it is
# pyright: reportAny=false, reportExplicitAny=false
"""An adapter over rows in a list: the plainest reading of the interface, which the contract tests compare an author's
adapter with (PRD-X11). This repository holds it to the reference evaluator, as it holds the shipped tables."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from collections.abc import Iterable
from collections.abc import Mapping
from collections.abc import Sequence
from datetime import date
import operator
from typing import TYPE_CHECKING
from typing import Any

from .nodes import And
from .nodes import FilterNode
from .nodes import InList
from .nodes import Missing
from .nodes import Not
from .nodes import Or
from .nodes import Range
from .nodes import SourceField
from .nodes import TextMatch
from .nodes import ValueCounts

if TYPE_CHECKING:
    from .nodes import OrderEntry
    from .nodes import RangeEnd

type Row = Mapping[str, object]
type Matches = Callable[[Row], bool]

#: How a text match reads the field's text and the user's, both in one case
_WHERE: dict[str, Callable[[str, str], bool]] = {
    'any': operator.contains,
    'start': str.startswith,
    'end': str.endswith,
    'whole': operator.eq,
}


def _every_row(_: Row) -> bool:
    return True


class MemoryAdapter:
    """A list of rows, each a mapping by the fields' names, is the connection. ``text_key`` is what a text
    is ordered by."""

    source: str = 'memory'
    supports: frozenset[str] = frozenset()

    def __init__(self, text_key: Callable[[str], object] = str) -> None:
        self._text_key: Callable[[str], object] = text_key

    def compile(self, node: FilterNode) -> Matches:
        match node:
            case And():
                return _any_or_all(all, map(self.compile, node.nodes))
            case Or():
                return _any_or_all(any, map(self.compile, node.nodes))
            case Not():
                part = self.compile(node.node)
                return lambda row: not part(row)
            case _:
                return _condition(node)

    def page(  # noqa: PLR0913  # as SyncAdapter.page
        self,
        handle: Sequence[Row],
        clause: Matches | None,
        *,
        order: Sequence[OrderEntry],
        fields: Sequence[SourceField],
        start: int,
        length: int,
    ) -> list[Row]:
        rows = _kept(handle, clause)
        for entry in reversed(order):  # a sort keeps the order of equal rows, so the first entry decides last
            rows.sort(key=lambda row, entry=entry: self._place(row.get(entry.field.source)), reverse=entry.descending)
        return [{field.source: row.get(field.source) for field in fields} for row in rows[start : start + length]]

    def _place(self, value: object) -> tuple[object, ...]:
        """What a cell is ordered by: no value below every value."""
        if value is None:
            return (False,)
        return True, self._text_key(value) if isinstance(value, str) else value

    def count(self, handle: Sequence[Row], clause: Matches | None, *, limit: int | None) -> int:
        found = len(_kept(handle, clause))
        return found if limit is None else min(found, limit)

    def values(self, handle: Sequence[Row], clause: Matches | None, *, field: SourceField, limit: int) -> ValueCounts:
        cells = [row.get(field.source) for row in _kept(handle, clause)]
        counts = Counter(cell for cell in cells if not _is_missing(field, cell))
        missing = sum(_is_missing(field, cell) for cell in cells)
        return ValueCounts(counts=counts.most_common(limit), missing=missing, truncated=len(counts) > limit)

    def check(self, handle: Sequence[Row], fields: Sequence[SourceField]) -> None:
        """Every name is a field here: a row without it has no value."""
        del handle, fields


def _any_or_all(holds: Callable[[Iterable[bool]], bool], parts: Iterable[Matches]) -> Matches:
    listed = list(parts)
    return lambda row: holds(part(row) for part in listed)


def _kept(rows: Sequence[Row], clause: Matches | None) -> list[Row]:
    return list(filter(clause or _every_row, rows))


def _is_missing(field: SourceField, cell: object) -> bool:
    return cell is None or (field.type == 'string' and cell == '')


def _condition(node: TextMatch | InList | Range | Missing) -> Matches:
    field = node.field
    if isinstance(node, Missing):
        return lambda row: _is_missing(field, row.get(field.source))
    holds = _holds(node)

    def matches(row: Row) -> bool:
        cell = row.get(field.source)
        return cell is not None and holds(cell)

    return matches


def _holds(node: TextMatch | InList | Range) -> Callable[[object], bool]:
    """What a cell with a value is asked."""
    match node:
        case TextMatch():
            compares, text = _WHERE[node.where], node.value.casefold()
            return lambda cell: compares(_text(cell), text)
        case InList():
            fold = _folded if node.fold else _as_it_is
            values = set(map(fold, node.values))
            return lambda cell: fold(cell) in values
        case _:
            return _between(node)


def _between(node: Range) -> Callable[[object], bool]:
    ends = [*_end(node.lower, operator.ge, operator.gt), *_end(node.upper, operator.le, operator.lt)]
    return lambda cell: all(end(cell) for end in ends)


type _Compares = Callable[[Any, Any], bool]


def _end(end: RangeEnd | None, included: _Compares, excluded: _Compares) -> list[Callable[[object], bool]]:
    if end is None:
        return []
    compares, value = included if end.included else excluded, end.value
    return [lambda cell: compares(cell, value)]


def _text(cell: object) -> str:
    """A cell as it is searched: a day as ``YYYY-MM-DD``."""
    return cell.isoformat() if isinstance(cell, date) else str(cell).casefold()


def _folded(value: object) -> object:
    return value.casefold() if isinstance(value, str) else value


def _as_it_is(value: object) -> object:
    return value
