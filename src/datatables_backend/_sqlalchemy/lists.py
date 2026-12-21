"""The option lists' statements and what is read from them (PRD-R8)."""

from __future__ import annotations

from typing import cast

from sqlalchemy.sql import Select

from ..cache import KeptList
from ..columns import Column

#: A list's statements: its column, the count of its empty rows and its values grouped with their rows
type _Grouped = Select[object, int]
type Listed = tuple[Column, Select[int], _Grouped]
#: The same with a second count per row, the rows under the request (PRD-R8)
type Counts = tuple[Column, Select[int, int], Select[object, int, int]]
#: A list's key in the options cache and the list the cache holds there, if any (``_held``)
type Held = tuple[str, KeptList | None]


def whole_count(value: object) -> int:
    """A count read from a row of untyped values."""
    return int(cast('int', value))


def over_cap(held: Held) -> bool:
    """Whether the options cache holds the column's list as over the cap, so it is neither read nor counted."""
    return held[1] is not None and held[1].entries is None
