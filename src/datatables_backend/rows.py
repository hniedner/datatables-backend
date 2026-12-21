"""How a row from the source becomes a row of the response."""

from __future__ import annotations

from collections.abc import Callable
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from typing import cast

#: `Any`, not `object`: a hook reads a row's values as the source's own types (`Model(**row)`) without a cast
type Row = dict[str, Any]  # pyright: ignore[reportExplicitAny]  # the reason is above


@dataclass(frozen=True, kw_only=True)
class RowHooks:
    """Optional hooks applied to each row, keyed by the columns' client-facing names.

    Args:
        shape: Returns the row the client receives, for example ``lambda row: Model(**row).model_dump(mode='json')``.
        row_id: Returns the row's ``DT_RowId`` (the ``id`` of its ``<tr>``); ``None`` or ``''`` adds nothing, and
            ``0`` is an id.
        row_data: Returns the row's ``DT_RowData`` (jQuery ``data()`` on its ``<tr>``); a falsy result adds nothing.
    """

    shape: Callable[[Row], Row] | None = None
    row_id: Callable[[Row], object] | None = None
    row_data: Callable[[Row], Mapping[str, object] | None] | None = None

    def apply(self, row: Row) -> Row:
        shaped = self.shape(row) if self.shape else row
        if self.row_id and (row_id := self.row_id(shaped)) is not None and row_id != '':  # 0 is an id (PRD-R3)
            shaped['DT_RowId'] = row_id
        if self.row_data and (row_data := self.row_data(shaped)):
            shaped['DT_RowData'] = row_data
        return shaped


def check_row_hooks(row_hooks: object) -> RowHooks:
    """``row_hooks`` as a table keeps it, ``RowHooks()`` for None; any other object but a ``RowHooks`` raises
    ``TypeError``."""
    if row_hooks is None:
        return RowHooks()
    if isinstance(row_hooks, RowHooks):
        return row_hooks
    raise TypeError(
        f'row_hooks must be a RowHooks, not {type(row_hooks).__name__}: '
        'pass RowHooks(shape=..., row_id=..., row_data=...).'
    )


def value_at(document: Mapping[str, object], path: str) -> object:
    """``document[path]``, or the value at a dotted path through nested mappings (a document's sub-documents or a
    JSON source's objects); None where it is missing."""
    if path in document:
        return document[path]
    node = document
    *parents, last = path.split('.')
    for part in parents:
        child = node.get(part)
        if not isinstance(child, Mapping):
            return None
        node = cast('Mapping[str, object]', child)  # a JSON object's or a BSON document's keys are text
    return node.get(last)
