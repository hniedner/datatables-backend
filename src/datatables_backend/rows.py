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
        shaped = _checked(self.shape(row)) if self.shape else row
        _add(shaped, 'DT_RowId', self.row_id, _is_row_id)
        _add(shaped, 'DT_RowData', self.row_data, bool)
        return shaped


def _checked(shaped: object) -> Row:
    """What ``shape`` returned, a row; else a ``TypeError`` that shows no value, as Pydantic's own error would."""
    if not isinstance(shaped, dict):
        raise TypeError(
            f'RowHooks(shape=...) returned a {type(shaped).__name__}: return a dict, of a model its model_dump().'
        )
    if not all(isinstance(key, str) for key in cast('dict[object, object]', shaped)):
        raise TypeError('RowHooks(shape=...) returned a row with a key that is no text: name each key with a str.')
    return cast('Row', shaped)


def _add(row: Row, key: str, hook: Callable[[Row], object] | None, adds: Callable[[object], bool]) -> None:
    """Puts what ``hook`` returns for ``row`` under ``key``, where there is a hook and what it returns ``adds``."""
    if hook and adds(value := hook(row)):
        row[key] = value


def _is_row_id(value: object) -> bool:
    """Whether ``value`` is a row's id: ``None`` and ``''`` are none, and ``0`` is one (PRD-R3)."""
    return value is not None and value != ''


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
