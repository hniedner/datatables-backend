"""Search by meaning on Elasticsearch, the exact side (PRD-C21, #727, decision 042): under a filter its ``knn`` search
can fill the page with documents that are not the nearest, so the documents the filters leave are counted and, up to
``max_exact_rows`` of them, each is scored."""

from __future__ import annotations

from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
import logging
from typing import TYPE_CHECKING
from typing import cast
from weakref import WeakSet

from .clients import aggregations_of
from .clients import bad_request
from .fields import exact_script
from .query import Query
from .query import all_of

if TYPE_CHECKING:
    from ..columns import VectorSearch
    from .query_vector import Vector

log = logging.getLogger('datatables_backend')

#: The most a search's ``track_total_hits`` can count to, less the one above the bound
_LARGEST_COUNT = 2**31 - 2
#: The names of the aggregation that counts nested vectors
_VECTORS, _HELD = 'vectors', 'held'
#: What a cluster's refusal of a script's score says, and what allows it: the setting it names, that no inline script
#: runs there (both MEASURED on 8.19.26 and 9.5.7), or none in a score (READ in ``ScriptService``, 8.19.0)
_REFUSALS = {
    'search.allow_expensive_queries': 'Set search.allow_expensive_queries to true',
    'cannot execute [inline] scripts': 'Allow inline scripts (script.allowed_types)',
    'cannot execute scripts using [score] context': 'Allow scripts in a score (script.allowed_contexts)',
}
#: The clusters that refused, which no table asks again (``Vector.cluster``); held here, as a table must pickle
_REFUSING: WeakSet[object] = WeakSet()


@dataclass(frozen=True)
class Exact:
    """The exact side of a draw: the count of the vectors it would score, cut past ``most``, the search that scores
    them, and the draw's vector, which a WARNING names."""

    counted: Query
    search: Query
    vector: Vector

    @property
    def most(self) -> int:
        """The most vectors it scores (``_most``)."""
        return _most(self.vector.declaration)


def answers_exactly(declaration: VectorSearch) -> bool:
    """Whether Elasticsearch scores each document of a filtered request that few enough match: not where the app sets
    ``candidates`` without ``max_exact_rows``, which asks for the ``knn`` search alone."""
    return declaration.candidates is None or declaration.max_exact_rows is not None


def exact_refusal(declaration: VectorSearch, *, elastic: bool) -> str | None:
    """Why the engine cannot take ``declaration``'s ``max_exact_rows``, None where it can: OpenSearch's own search
    under a filter is the only one the library sends there (PRD-D25). The table learns its engine from the client."""
    if elastic or declaration.max_exact_rows is None:
        return None
    return (
        'max_exact_rows is set on vector_search, and on OpenSearch the engine answers the nearest documents at every '
        'size, with no exact side: leave max_exact_rows unset there.'
    )


def exact_draw(vector: Vector, query: Query, sizes: Mapping[str, object]) -> Exact | None:
    """The exact side of ``vector``'s draw under ``query``, whose size, sort and options are ``sizes``. None on
    OpenSearch, without a filter, and where the declaration sets ``candidates`` alone (``answers_exactly``)."""
    if not vector.elastic or not answers_exactly(vector.declaration) or query == all_of(()):
        return None
    has_vector: Query = {'exists': {'field': vector.declaration.field}}
    return Exact(_counted(vector, query, has_vector), {**sizes, 'query': _scored(vector, query, has_vector)}, vector)


def _scored(vector: Vector, query: Query, has_vector: Query) -> Query:
    """The documents under ``query``, each scored by its distance to ``vector``, under nested vectors by its nearest."""
    if vector.nested is None:
        kept = {'bool': {'filter': [query, has_vector]}}
        return {'script_score': {'query': kept, 'script': exact_script(vector)}}
    scored: Query = {'script_score': {'query': has_vector, 'script': exact_script(vector)}}
    # without ``ignore_unmapped``: of several indices one that maps a plain object there fails, and the ``knn`` search,
    # which finds its vectors, answers; ignored, its documents would be missing with nothing logged
    nearest = {'nested': {'path': vector.nested, 'score_mode': 'max', 'query': scored}}
    return {'bool': {'filter': [query], 'must': [nearest]}}


def _counted(vector: Vector, query: Query, has_vector: Query) -> Query:
    """The search that counts the vectors an exact draw would score (``counted``): the documents with one, the count cut
    past ``max_exact_rows``, and under nested vectors every nested object with one, by an aggregation, which finds none
    where the mapping has no such nested field, as a query for them fails there (MEASURED on 8.19.26 and 9.5.7)."""
    if vector.nested is None:
        return {
            'size': 0,
            'query': {'bool': {'filter': [query, has_vector]}},
            'track_total_hits': _most(vector.declaration) + 1,
        }
    held = {_VECTORS: {'nested': {'path': vector.nested}, 'aggs': {_HELD: {'filter': has_vector}}}}
    return {'size': 0, 'query': {'bool': {'filter': [query]}}, 'track_total_hits': False, 'aggs': held}


def _most(declaration: VectorSearch) -> int:
    """The most vectors a request is answered exactly for: ``max_exact_rows`` in effect (PRD-C21)."""
    return min(declaration.exact_up_to, _LARGEST_COUNT)


def nested_count(answer: Mapping[str, object]) -> int:
    """The number of nested vectors ``_counted`` asked for; 0 for an answer of no shard, which holds none."""
    found = cast('Mapping[str, Mapping[str, Mapping[str, int]]] | None', aggregations_of(answer))
    return 0 if found is None else found[_VECTORS][_HELD]['doc_count']


def refusal(error: Exception) -> str | None:
    """What allows the script, where the cluster refused the search for it: a 400 as many others, told apart by its
    reason, which elasticsearch-py's error shows; None for another error, and for one that cannot show itself."""
    try:
        told = str(error)  # raises where a proxy's answer has null for the cause
    except (AttributeError, LookupError, TypeError):
        return None
    return next((allow for reason, allow in _REFUSALS.items() if reason in told), None)


def refuses_scripts(vector: Vector) -> bool:
    """Whether ``vector``'s cluster has refused a script's score (``remember_refusal``)."""
    return vector.cluster in _REFUSING


def remember_refusal(vector: Vector, allow: str) -> None:
    """Remember that ``vector``'s cluster refuses scripts, told once though requests under way at once each meet it."""
    if refuses_scripts(vector):
        return
    _REFUSING.add(vector.cluster)
    extra = {**_told(vector), 'cause': 'refused', 'fix': refused(allow)}
    log.warning('datatables_nearest_rows_approximate', extra=extra)


def error_type(error: Exception) -> str:
    """The engine's name for ``error``, never its reason, which can quote a request's values."""
    body = cast('Mapping[str, Mapping[str, Sequence[Mapping[str, object]]]]', getattr(error, 'body', None))
    try:
        return str(body['error']['root_cause'][0]['type'])
    except (LookupError, TypeError):
        return type(error).__name__


def refused(allow: str) -> str:
    """What a cluster that refuses scripts leaves the app to do, also as ``check_vector_search`` says it."""
    return (
        'the cluster refuses scripts, so a filtered search by meaning cannot score each matching document and can miss '
        f'most of the nearest under a filter whose documents lie far from the query. {allow} and restart the '
        'application, or set candidates on VectorSearch, without max_exact_rows, to accept that and end this WARNING.'
    )


def log_unscored(vector: Vector, error: str) -> None:
    """The same WARNING of an exact draw the engine failed for another reason, of type ``error``, on each request."""
    extra = {**_told(vector), 'cause': 'refused', 'error': error, 'fix': unscored(error)}
    log.warning('datatables_nearest_rows_approximate', extra=extra)


def unscored(error: str) -> str:
    """What an exact draw that failed with ``error`` leaves the app to do, also as ``check_vector_search`` says it."""
    return (
        f'Elasticsearch could not score the matching documents ({error}), so the index answers under the filter, and '
        'the documents can be far from the nearest. The log of Elasticsearch has the reason; check_vector_search finds '
        'a mapping that does not fit. Set candidates on VectorSearch, without max_exact_rows, to accept these answers '
        'and end this WARNING.'
    )


def log_failure(vector: Vector, error: Exception) -> None:
    """Log why the engine failed an exact draw, and remember a cluster that refuses scripts. The count ran under the
    same filters, so a 400 is the script's; any other ``error`` is raised."""
    if not bad_request(error):
        raise error
    allow = refusal(error)
    if allow is None:
        log_unscored(vector, error_type(error))
    else:
        remember_refusal(vector, allow)


def log_approximate(vector: Vector, found: int) -> None:
    """The WARNING ``datatables_nearest_rows_approximate`` of a filtered draw of ``found`` documents above
    ``max_exact_rows``: nothing in the answer tells how many of them are the nearest. As on SQL, a number the app sets
    is its own bound, and nothing is logged above it."""
    if vector.declaration.max_exact_rows is not None:
        return
    counted = 'documents with a vector' if vector.nested is None else 'nested vectors'
    fix = (
        f'More than {vector.declaration.exact_up_to:,} {counted} match, so the index answered under the filter, and '
        "the documents can be far from the nearest. Narrow them with another filter or a scope, or, where the server's "
        f'memory holds the full vectors, set max_exact_rows on VectorSearch above the {counted} the filter leaves; '
        'max_exact_rows=10_000 accepts these answers and ends this WARNING.'
    )
    log.warning(
        'datatables_nearest_rows_approximate', extra={**_told(vector), 'rows': found, 'cause': 'filtered', 'fix': fix}
    )


def _told(vector: Vector) -> dict[str, object]:
    declaration = vector.declaration
    return {
        'vector_field': declaration.field,
        'max_exact_rows': declaration.exact_up_to,
        'top_k': declaration.top_k,
    }
