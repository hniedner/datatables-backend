"""Search by meaning on Elasticsearch, the exact side (PRD-C21, #727, decision 042): under a filter its ``knn`` search
can fill the page with documents that are not the nearest, so the documents the filters leave are counted and, up to
``EXACT_DOCUMENTS`` of them, each is scored."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import logging
from typing import TYPE_CHECKING
from typing import cast

from .clients import aggregations_of
from .fields import exact_script
from .query import Query
from .query import all_of

if TYPE_CHECKING:
    from .query_vector import Vector

log = logging.getLogger('datatables_backend')

#: The most documents with a vector, or nested vectors, a filtered draw is answered exactly for (PRD-C21, decision 042)
EXACT_DOCUMENTS = 200_000
#: The names of the aggregation that counts nested vectors
_VECTORS, _HELD = 'vectors', 'held'
#: What a cluster's refusal of a script's score says (MEASURED on 8.19.26 and 9.5.7): the setting it names, or that no
#: inline script runs there
_REFUSALS = ('search.allow_expensive_queries', 'cannot execute [inline] scripts')


@dataclass(frozen=True)
class Exact:
    """The exact side of a draw: the count of the documents it would score, cut past ``EXACT_DOCUMENTS``, the search
    that scores them, and the draw's vector, which a WARNING names."""

    counted: Query
    search: Query
    vector: Vector


def exact_draw(vector: Vector, query: Query, sizes: Mapping[str, object]) -> Exact | None:
    """The exact side of ``vector``'s draw under ``query``, whose size, sort and options are ``sizes``. None on
    OpenSearch, without a filter, and where the declaration sets ``candidates``, which asks for the ``knn`` search."""
    if not vector.elastic or vector.declaration.candidates is not None or query == all_of(()):
        return None
    has_vector: Query = {'exists': {'field': vector.declaration.field}}
    return Exact(_counted(vector, query, has_vector), {**sizes, 'query': _scored(vector, query, has_vector)}, vector)


def _scored(vector: Vector, query: Query, has_vector: Query) -> Query:
    """The documents under ``query``, each scored by its distance to ``vector``, under nested vectors by its nearest."""
    if vector.nested is None:
        kept = {'bool': {'filter': [query, has_vector]}}
        return {'script_score': {'query': kept, 'script': exact_script(vector)}}
    scored: Query = {'script_score': {'query': has_vector, 'script': exact_script(vector)}}
    nearest = {'nested': {'path': vector.nested, 'score_mode': 'max', 'query': scored}}
    return {'bool': {'filter': [query], 'must': [nearest]}}


def _counted(vector: Vector, query: Query, has_vector: Query) -> Query:
    """The search that counts the vectors an exact draw would score (``counted``): the documents with one, the count cut
    past ``EXACT_DOCUMENTS``, and under nested vectors every nested object with one, by an aggregation, which finds none
    where the mapping has no such nested field, as a query for them fails there (MEASURED on 8.19.26 and 9.5.7)."""
    if vector.nested is None:
        return {
            'size': 0,
            'query': {'bool': {'filter': [query, has_vector]}},
            'track_total_hits': EXACT_DOCUMENTS + 1,
        }
    held = {_VECTORS: {'nested': {'path': vector.nested}, 'aggs': {_HELD: {'filter': has_vector}}}}
    return {'size': 0, 'query': {'bool': {'filter': [query]}}, 'track_total_hits': False, 'aggs': held}


def nested_count(answer: Mapping[str, object]) -> int:
    """The number of nested vectors ``_counted`` asked for; 0 for an answer of no shard, which holds none."""
    found = cast('Mapping[str, Mapping[str, Mapping[str, int]]] | None', aggregations_of(answer))
    return 0 if found is None else found[_VECTORS][_HELD]['doc_count']


def scripts_refused(error: Exception) -> bool:
    """Whether the cluster refused the search for its script: a 400 as many others, told apart by its reason."""
    told = f'{error} {getattr(error, "body", "")}'
    return any(refusal in told for refusal in _REFUSALS)


#: What a cluster that refuses scripts leaves the app to do, also as ``check_vector_search`` says it
REFUSED = (
    'the cluster refuses scripts, so a filtered search by meaning cannot score each matching document and can miss '
    'most of the nearest under a filter whose documents lie far from the query. Allow inline scripts and set '
    'search.allow_expensive_queries to true, or set candidates on VectorSearch to accept that and end this WARNING.'
)


def log_refused(vector: Vector) -> None:
    """The WARNING ``datatables_nearest_rows_approximate`` of a cluster that refuses scripts, logged once a table."""
    log.warning('datatables_nearest_rows_approximate', extra={**_told(vector), 'cause': 'refused', 'fix': REFUSED})


def log_approximate(vector: Vector, found: int) -> None:
    """The WARNING ``datatables_nearest_rows_approximate`` of a filtered draw of ``found`` documents above
    ``EXACT_DOCUMENTS``: nothing in the answer tells how many of them are the nearest."""
    fix = (
        f'More than {EXACT_DOCUMENTS:,} documents with a vector match, too many to score each, so the index answered '
        'under the filter, and the documents can be far from the nearest. Narrow them with another filter or a scope, '
        'or set candidates on VectorSearch to choose how many neighbours are asked for.'
    )
    log.warning(
        'datatables_nearest_rows_approximate', extra={**_told(vector), 'rows': found, 'cause': 'filtered', 'fix': fix}
    )


def _told(vector: Vector) -> dict[str, object]:
    return {'vector_field': vector.declaration.field, 'top_k': vector.declaration.top_k}
