"""What a client answers: the search and count answers as the table reads them."""

from __future__ import annotations

from collections.abc import Mapping
from collections.abc import Sequence
from typing import TypedDict


class _Total(TypedDict):
    value: int
    relation: str


class Hit(TypedDict, total=False):
    _id: str
    _source: Mapping[str, object]
    #: The names of the named queries the hit matched: a list, or a mapping by name where the scores are asked for
    matched_queries: Sequence[str] | Mapping[str, object]


class _Hits(TypedDict):
    total: _Total | int
    hits: list[Hit]


class SearchAnswer(TypedDict):
    """The keys of a search answer read here; ``partial_answer`` checks ``_shards`` and ``timed_out``."""

    hits: _Hits


class CountAnswer(TypedDict):
    count: int
