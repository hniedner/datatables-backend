"""The option lists' statements and what is read from them (PRD-R8)."""

from __future__ import annotations

from typing import TYPE_CHECKING
from typing import cast

from sqlalchemy.sql import Select

from .._lists import Counted
from .._lists import kept_list
from ..cache import KeptList
from ..columns import Column
from .vector import NEAREST_KEYS

if TYPE_CHECKING:
    from collections.abc import Sequence
    from collections.abc import Sized

    from .running import Waits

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


async def read_list(waits: Waits, listed: Listed, max_options: int) -> KeptList:
    """A column's values with their rows, read by its two statements, the second only when the first is within the
    cap; no list when they are over it."""
    column, empty, grouped = listed
    values = [(value, rows) for value, rows in await waits.execute(grouped)]
    if (over := _over(column, values, max_options)) is not None:
        return over
    return kept_list(column, Counted(values, (await waits.execute(empty)).scalar_one()), max_options)


async def read_counted(
    waits: Waits, counts: Counts, keys: Sequence[object] | None, max_options: int
) -> tuple[KeptList, KeptList]:
    """A column's list and its counts under the request, read in one statement (PRD-R8); the caller keeps the list
    in the options cache in place of the one it holds. With a query vector the counts take ``keys``, a draw's."""
    column, empty, grouped = counts
    if keys is not None:
        empty, grouped = empty.params({NEAREST_KEYS: list(keys)}), grouped.params({NEAREST_KEYS: list(keys)})
    rows = [tuple(row) for row in await waits.execute(grouped)]
    over = _over(column, rows, max_options)
    if over is not None:
        return over, over
    return _both(column, rows, tuple((await waits.execute(empty)).one()), max_options)


def _both(
    column: Column, rows: Sequence[tuple[object, ...]], empty: tuple[object, ...], max_options: int
) -> tuple[KeptList, KeptList]:
    """The list and the counts of one read: each group's value with its total, and with its count. A column over the
    cap gets no list and so no counts, and its WARNING once."""
    totals = kept_list(
        column, Counted([(row[0], whole_count(row[1])) for row in rows], whole_count(empty[0])), max_options
    )
    if totals.entries is None:  # over the cap: no list, so nothing is counted
        return totals, totals
    counts = Counted([(row[0], whole_count(row[2])) for row in rows], whole_count(empty[1]))
    return totals, kept_list(column, counts, max_options)


def _over(column: Column, groups: Sized, max_options: int) -> KeptList | None:
    """No list, with its WARNING, for a column whose grouped values alone are over the cap, or None: counting its
    empty rows, a full scan where the column has no index (decision 021), could not give it one. With exactly
    ``max_options`` values the empty entry decides, so they are counted."""
    if len(groups) <= max_options:
        return None
    return kept_list(column, Counted((), 0, over=True), max_options)
