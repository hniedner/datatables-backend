"""The option lists every backend answers (PRD-R8): the table's settings for them, the lists a request asks for, and the
entries a backend's read of a column's values becomes.
"""

from __future__ import annotations

from collections.abc import Callable
from collections.abc import Iterable
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from enum import Enum
import html
import logging
from typing import TYPE_CHECKING
from typing import TypeGuard
from typing import cast

from ._plan import Capabilities
from ._plan import Filter
from ._plan import Group
from ._plan import Plan
from ._plan import resolved_name
from ._plan import without_trailing_zeros
from .cache import KeptList
from .cache import check_at_least_one
from .protocol import BuilderLists
from .protocol import DTColumn
from .protocol import DTParams
from .protocol import DTResponse
from .protocol import ListOption
from .protocol import PaneLists
from .protocol import PaneOption
from .protocol import SchemaError

if TYPE_CHECKING:
    from .columns import Column

log = logging.getLogger('datatables_backend')


#: The most entries of one option list a table answers unless it is given another ``max_options``
MAX_OPTIONS = 1000


def check_max_options(max_options: object) -> int:
    """``max_options``, a whole number of at least 1: a setting of the server, raised when the table is built."""
    return check_at_least_one('max_options', max_options, 'the most entries a list holds')


def check_searchbuilder_options(searchbuilder_options: object) -> bool:
    """``searchbuilder_options``, a bool: a setting of the server, raised when the table is built."""
    if not isinstance(searchbuilder_options, bool):
        raise TypeError(
            f'searchbuilder_options must be True or False, not {searchbuilder_options!r}: pass True when the '
            "page's SearchBuilder offers only columns declared options=True and dates."
        )
    return searchbuilder_options


def check_options(
    columns: Sequence[Column], describe: Callable[[Column], Capabilities], unlistable: Callable[[Column], str | None]
) -> None:
    """Raise ``SchemaError`` for a column declared ``options=True`` whose values cannot be listed and selected
    (PRD-R8): an unsearchable one, whose option could not be selected; a hooked one, whose stored text the hook would
    change again; a date, whose grouping and equality are not shown to agree; and, asked first, one the backend's
    ``unlistable`` gives a reason for, which completes the sentence "The column ... declares options=True but ..."."""
    for column in columns:
        if column.options and (reason := unlistable(column) or _not_listed(column, describe)) is not None:
            raise SchemaError(f'The column "{column.name}" declares options=True but {reason}. Remove options=True.')


def _not_listed(column: Column, describe: Callable[[Column], Capabilities]) -> str | None:
    """Why no backend lists ``column``'s values, or None."""
    if not column.searchable:
        return 'is declared searchable=False, so an option could not be selected'
    if column.search_value is not None:
        return 'has a search_value hook, which would change the listed stored value again'
    if describe(column).type == 'date':
        return 'is a date, which an option list does not take yet'
    return None


@dataclass(frozen=True)
class Listing:
    """The option lists an answer carries (PRD-R8), each by the key it goes under: SearchPanes' (``panes``) and
    SearchBuilder's (``builder``) by the request column's ``data``, ColumnControl's (``controls``) by its ``name``,
    else its ``data``. Each list is of the request column's declared column (PRD-P15); the first request column of a
    key wins."""

    panes: Mapping[str, Column]
    controls: Mapping[str, Column]
    builder: Mapping[str, Column]

    def columns(self, *, refused: bool) -> list[Column]:
        """The columns whose lists are read, each once: on a refused answer only ColumnControl's."""
        keyed = [self.controls] if refused else [self.panes, self.controls, self.builder]
        found = {column.name: column for lists in keyed for column in lists.values()}
        return list(found.values())


def listing(params: DTParams, columns: Sequence[Column], *, builder: bool) -> Listing:
    """The option lists of the request: SearchPanes' when it holds ``searchPanes_options``, ColumnControl's always, as
    its requests do not say which columns have one, and SearchBuilder's when the table is built with ``builder``."""
    resolved = _resolved(params, columns)
    by_data = _listed((requested.data, column) for requested, column in resolved)
    controls = _controls(resolved)
    return Listing(by_data if params.searchPanes_options is not None else {}, controls, by_data if builder else {})


def _resolved(params: DTParams, columns: Sequence[Column]) -> list[tuple[DTColumn, Column | None]]:
    """Each request column with the declared column it is (PRD-P15), None for one it is not."""
    declared = {column.name: column for column in columns}
    return [(requested, declared.get(resolved_name(requested, declared))) for requested in params.columns]


def _controls(resolved: Iterable[tuple[DTColumn, Column | None]]) -> dict[str, Column]:
    """ColumnControl's lists, by the request column's ``name``, else its ``data``: its search is its request column's
    own, named by no key, so the first listed column of a key wins."""
    return _listed((requested.name or requested.data, column) for requested, column in resolved if _listable(column))


#: The most keys of one answer a column's list goes under. A row holds a column under its own name, so a page has one
#: or two; a request that names one column 1,000 times got 1,000 lists, 51 MB from a table of 2,000 rows (PRD-C17)
_MAX_KEYS = 4


def _listed(keyed: Iterable[tuple[str, Column | None]]) -> dict[str, Column]:
    """Each key's first column, listed only when it is declared with ``options=True``: a later column of the key is
    never listed in its place. A pane's or a criterion's ``data`` names the first request column of that ``data``
    (PRD-F47, PRD-D6), so its list is that column's or none."""
    found: dict[str, Column | None] = {}
    for key, column in keyed:
        if key:
            _ = found.setdefault(key, column)
    return _first_keys({key: column for key, column in found.items() if _listable(column)})


def _first_keys(listed: Mapping[str, Column]) -> dict[str, Column]:
    """The keys of ``listed``, each column's first ``_MAX_KEYS``."""
    keys: dict[str, list[str]] = {}
    for key, column in listed.items():
        keys.setdefault(column.name, []).append(key)
    return {key: column for key, column in listed.items() if key in keys[column.name][:_MAX_KEYS]}


def _listable(column: Column | None) -> TypeGuard[Column]:
    """Whether ``column`` is a declared column whose values are listed: one declared with ``options=True``."""
    return column is not None and column.options


def extension_lists(response: DTResponse, listing: Listing, kept: Mapping[str, KeptList]) -> DTResponse:
    """``response`` with ColumnControl's lists, and on an answer that is not refused SearchBuilder's, from ``kept``,
    each column's list by its name (PRD-R8). A column over ``max_options`` has no entry."""
    if listing.controls:
        response.columnControl = _plain_lists(listing.controls, kept, empty=True)
    if listing.builder and response.errorCode is None:
        response.searchBuilder = BuilderLists(options=_plain_lists(listing.builder, kept, empty=False))
    return response


def _plain_lists(
    keyed: Mapping[str, Column], kept: Mapping[str, KeptList], *, empty: bool
) -> dict[str, list[ListOption]]:
    """The ``{label, value}`` lists of the ``keyed`` columns, with ColumnControl's empty entry ``{label: '', value:
    ''}`` when ``empty``, else without one."""
    lists: dict[str, list[ListOption]] = {}
    for key, column in keyed.items():
        entries = kept[column.name].entries
        if entries is not None:
            lists[key] = _plain_options(entries, empty=empty)
    return lists


def _plain_options(entries: Sequence[tuple[str | None, int]], *, empty: bool) -> list[ListOption]:
    """One column's ``{label, value}`` list from its list's ``entries``, the empty entry only when ``empty``."""
    return [_plain(value) for value, _ in entries if value is not None or empty]


def _plain(value: str | None) -> ListOption:
    text = '' if value is None else value
    return ListOption(label=html.escape(text, quote=True), value=text)


@dataclass(frozen=True)
class Counted:
    """What a backend read of one column's values: each distinct value but the empty ones with the rows that hold it,
    the rows PRD-F47's empty option finds, and whether there are more values than it read (``over``)."""

    values: Sequence[tuple[object, int]]
    empty: int
    over: bool = False


def kept_list(column: Column, found: Counted, max_options: int) -> KeptList:
    """A column's list from what was ``found``, in the answer's order: its values by ``_order``, then the empty entry.
    A column with more than ``max_options`` entries gets none, with one WARNING, logged here as the column is read."""
    values = sorted(found.values, key=lambda item: _order(_exact(item[0])))
    entries = [(value_text(value), total) for value, total in values]
    listed: list[tuple[str | None, int]] = [*entries, *([(None, found.empty)] if found.empty else [])]
    if found.over or len(listed) > max_options:
        log.warning('datatables_too_many_options', extra={'column': column.name, 'max_options': max_options})
        return KeptList(None)
    return KeptList(tuple(listed))


def option_lists(
    panes: Mapping[str, Column], kept: Mapping[str, KeptList], counted: Mapping[str, KeptList]
) -> PaneLists | None:
    """SearchPanes' option lists, each by the key of ``panes`` it goes under, from its column's list in ``kept``, by
    the column's name; None when no column has one. A key in ``counted`` takes each entry's ``count`` from it, 0 for a
    value it does not hold, and a value only it holds is left out; one whose counts were over the cap gets no list
    (PRD-R8). A key not in it has ``count`` equal to ``total``."""
    lists: dict[str, list[PaneOption]] = {}
    for key, column in panes.items():
        entries = kept[column.name].entries
        if entries is None:
            continue
        options = _pane_options(entries, counted.get(key))
        if options is not None:
            lists[key] = options
    return PaneLists(options=lists) if lists else None


def _pane_options(entries: Sequence[tuple[str | None, int]], counts: KeptList | None) -> list[PaneOption] | None:
    """One pane's options from its list's ``entries``: each ``count`` its ``total`` without ``counts``, else from
    them, 0 for a value they do not hold; None when the counts were over the cap."""
    if counts is None:
        return [_option(value, total, total) for value, total in entries]
    if counts.entries is None:
        return None
    by_value = dict(counts.entries)
    return [_option(value, total, by_value.get(value, 0)) for value, total in entries]


def _option(value: str | None, total: int, count: int) -> PaneOption:
    label = '' if value is None else html.escape(value, quote=True)
    return PaneOption(label=label, value=value, total=total, count=count)


def counts_asked(params: DTParams, *, filtered: bool) -> bool:
    """Whether the request asks for counts that can differ from the totals: it sets ``cascade`` or ``viewTotal`` and
    filters something (PRD-R8)."""
    modes = params.searchPanes_options
    return modes is not None and modes.counted and filtered


def last_pane_apart[C](request: Plan, built: Sequence[tuple[Filter | Group, C]]) -> tuple[str, C, list[C]] | None:
    """The pane ``searchPanesLast`` names (PRD-R8): its key, the clause of its selection, and every other clause of the
    request, its own list's counts being read without the selection; each clause of ``built`` beside the plan's node it
    was built from. None when it names no pane holding a value."""
    if request.last_pane is None:
        return None
    key, node = request.last_pane
    selection: list[C] = []
    others: list[C] = []
    for each, clause in built:
        (selection if each is node else others).append(clause)
    return key, selection[0], others


def _exact(value: object) -> object:
    """A float, which a SQL ``Numeric(asdecimal=False)`` hands back, as the decimal its shortest text names, so it is
    listed and ordered as a decimal is (``-2``, not ``-2.0``; ``Infinity``, not ``inf``); an enum's member as its value,
    which a cell shows; any other value as it is."""
    held = cast('object', value.value) if isinstance(value, Enum) else value
    return Decimal(repr(held)) if isinstance(held, float) else held


def value_text(value: object) -> str:
    """A listed value as the text a selection sends back and the column's declared type reads (PRD-F47)."""
    value = _exact(value)
    match value:
        case None:  # a member whose value is None, which a cell shows as no value
            return ''
        case bool():
            return 'true' if value else 'false'
        case Decimal() if value.is_finite():
            return format(without_trailing_zeros(value), 'f')
        case _:  # a PostgreSQL `numeric` NaN or infinity as `NaN`, `Infinity`, `-Infinity`
            return str(value)


def _order(value: object) -> tuple[int, bool, object]:
    """The order of a column's values: numbers as numbers (a boolean false first; a NaN, which compares with no
    number, last, as PostgreSQL orders it), text by code point."""
    match value:
        case str():
            return (1, False, value)
        case Decimal() if value.is_nan():
            return (0, True, None)
        case _:
            return (0, False, value)
