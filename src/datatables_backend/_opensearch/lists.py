"""The option lists' search and its buckets (PRD-R8)."""

from __future__ import annotations

from typing import TYPE_CHECKING
from typing import TypedDict
from typing import cast

from .columns import type_of

if TYPE_CHECKING:
    from ..columns import Column
    from .query import Query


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
