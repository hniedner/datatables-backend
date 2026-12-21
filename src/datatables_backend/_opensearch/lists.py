"""The option lists' search and its buckets (PRD-R8)."""

from __future__ import annotations

from collections.abc import Mapping
from collections.abc import Sequence
from typing import TYPE_CHECKING
from typing import TypedDict
from typing import cast

from .._lists import Counted
from .._lists import kept_list
from ..cache import KeptList
from ..protocol import PartialResultError
from .columns import keyword_field
from .columns import type_of
from .query import any_of
from .query import empty_option

if TYPE_CHECKING:
    from ..columns import Column
    from .query import Query

#: The aggregation of the counts search that holds the selection of the pane changed last (PRD-R8)
_SELECTED = 'selected'


class ListBody(TypedDict):
    """The search of the option lists (PRD-R8): no hits, an aggregation of each listed column's values and one of its
    empty documents."""

    query: Query
    size: int
    aggs: dict[str, Query]


class _Bucket(TypedDict):
    key: object
    doc_count: int


class _BooleanBucket(_Bucket):
    """A boolean field's bucket, whose ``key`` is 1 or 0."""

    key_as_string: str


class Terms(TypedDict):
    buckets: list[_Bucket]
    sum_other_doc_count: int
    doc_count_error_upper_bound: int


def bucket_value(column: Column, bucket: _Bucket) -> object:
    """A ``terms`` bucket's value as the column's type holds it: a boolean's key is 1 or 0, its text ``true`` or
    ``false``."""
    if type_of(column) == 'boolean':
        return cast('_BooleanBucket', bucket)['key_as_string'] == 'true'
    return bucket['key']


def list_body(lists: Sequence[tuple[str, Column]], query: Query, max_options: int) -> ListBody:
    """One search of the option lists under ``query``, the base filter and the scope (PRD-R8): for each listed column
    a ``terms`` aggregation of one more bucket than ``max_options``, so that a full list is told from a cut one, and a
    ``filter`` aggregation of the documents its empty option selects (PRD-F47)."""
    aggs: dict[str, Query] = {}
    for index, (_, column) in enumerate(lists):
        aggs |= _column_aggs(index, column, max_options)
    return {'query': query, 'size': 0, 'aggs': aggs}


def _column_aggs(index: int, column: Column, max_options: int) -> dict[str, Query]:
    """A listed column's two aggregations: a ``terms`` aggregation of its values, one more bucket than
    ``max_options``, and a ``filter`` aggregation of the documents its empty option selects (PRD-F47)."""
    field = cast('str', keyword_field(column))  # a listed string has a keyword field; any other column, its own
    empty = empty_option(column, blank=type_of(column) == 'string')
    return {
        f'values{index}': {'terms': {'field': field, 'size': max_options + 1}},
        f'empty{index}': {'filter': any_of(empty) if len(empty) > 1 else empty[0]},
    }


def counts_body(
    counted: Sequence[tuple[str, Column]], last_pane: tuple[str, Query, Query] | None, query: Query, max_options: int
) -> ListBody:
    """One search of the counts of PRD-R8 for the ``counted`` columns under ``query``, the whole request's, but for
    the selection of the pane ``searchPanesLast`` names when that pane is counted (``last_pane``: its key, its
    selection and the query without it, ``_held_once``)."""
    if last_pane is None or last_pane[0] not in {key for key, _ in counted}:
        return list_body(counted, query, max_options)
    return _held_once(counted, last_pane, max_options)


def _held_once(
    counted: Sequence[tuple[str, Column]], last_pane: tuple[str, Query, Query], max_options: int
) -> ListBody:
    """The counts search under the query without the last pane's selection: that pane's aggregations are at the top,
    and one ``filter`` aggregation of its selection wraps every other column's, so the selection is held once."""
    key, selection, without = last_pane
    aggs: dict[str, Query] = {}
    others: dict[str, Query] = {}
    for index, (each, column) in enumerate(counted):
        (aggs if each == key else others).update(_column_aggs(index, column, max_options))
    if others:
        aggs[_SELECTED] = {'filter': selection, 'aggs': others}
    return {'query': without, 'size': 0, 'aggs': aggs}


def pane_apart[C](counted: Sequence[tuple[str, C]], pane: str) -> tuple[list[tuple[str, C]], list[tuple[str, C]]]:
    """The ``counted`` columns of ``pane``, the one ``searchPanesLast`` names, and the others, each in order."""
    own = [(key, column) for key, column in counted if key == pane]
    return own, [(key, column) for key, column in counted if key != pane]


def read_lists(
    aggregations: Mapping[str, Mapping[str, object]] | None,
    lists: Sequence[tuple[str, Column]],
    *,
    max_options: int,
    index: str,
) -> dict[str, KeptList]:
    """Each list of a list or counts search's ``aggregations``, by key: from the top, or from under the last pane's
    selection (``counts_body``); every list empty for an answer with no shard (None). An aggregation or a count
    missing from them raises ``KeyError``, never reads as none. ``index`` is the table's, as a message names it."""
    if aggregations is None:
        return {key: KeptList(()) for key, _ in lists}
    inner = cast('Mapping[str, Mapping[str, object]]', aggregations.get(_SELECTED, {}))
    return {
        key: _read_list(aggregations if f'values{place}' in aggregations else inner, place, column, max_options, index)
        for place, (key, column) in enumerate(lists)
    }


def _read_list(
    aggregations: Mapping[str, Mapping[str, object]], place: int, column: Column, max_options: int, index: str
) -> KeptList:
    """The list of the ``place``-th column of a list search from its ``aggregations``. The list is over the bound when
    a value was left out (``sum_other_doc_count`` above 0) or one bucket more than ``max_options`` came back; it then
    gets no list, so its counts are not read. A list within the bound must be exact: a
    ``doc_count_error_upper_bound`` above 0 raises ``PartialResultError``."""
    terms = cast('Terms', aggregations[f'values{place}'])
    empty = int(cast('int', aggregations[f'empty{place}']['doc_count']))
    values = _values(column, terms)
    over = terms['sum_other_doc_count'] > 0 or len(values) > max_options
    if not over and terms['doc_count_error_upper_bound'] != 0:
        raise PartialResultError(f'The option counts of {index} may be wrong: a shard did not count all.')
    return kept_list(column, Counted(values, empty, over=over), max_options)


def _values(column: Column, terms: Terms) -> list[tuple[object, int]]:
    """One column's values and their counts from its ``terms`` aggregation, but ``''``'s, which is counted with the
    empty documents."""
    return [
        (bucket_value(column, bucket), int(bucket['doc_count'])) for bucket in terms['buckets'] if bucket['key'] != ''
    ]
