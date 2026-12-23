"""Search by meaning, the request side: a query vector's draw and a query text's half (PRD-F49, PRD-F50, PRD-D26)."""

from __future__ import annotations

from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING
from typing import cast

from .._meaning import full_text_declaration
from .._meaning import text_top_k
from .._meaning import vector_declaration
from ..columns import MOST_CANDIDATES
from .columns import DOCUMENT_ID
from .exact import exact_draw
from .query import Query
from .query import all_of

if TYPE_CHECKING:
    from ..columns import FullTextSearch
    from ..columns import VectorSearch
    from .exact import Exact
    from .query_vector import Vector

#: The neighbours a draw under a filter asks OpenSearch for, the most it takes (#704, decision 042): it walks its graph
#: from the query and keeps what passes the filter, so where the documents that pass lie far from the query a search of
#: few neighbours stops before it has met the nearest of them, and fills the page with others
MOST_NEIGHBOURS = MOST_CANDIDATES
#: The least it asks for without a filter: with 10, OpenSearch 2.19 missed all of the 10 nearest for some queries
LEAST_NEIGHBOURS = 500
#: The least a draw asks Elasticsearch for, with a filter or without: its default mappings search rounded vectors, so
#: the nearest are found only among many scored again from the stored floats, each a read that can miss the memory
#: (#721, decision 042)
LEAST_SCORED_AGAIN = 2_000


@dataclass(frozen=True)
class Draw:
    """The search of the nearest documents, and with a query text the search of its matches, whose ids are fused with
    the nearest ones (PRD-F50)."""

    nearest: Query | None
    matched: Query | None
    #: The exact side, which answers first where there is one (``exact_draw``)
    exact: Exact | None = None


@dataclass(frozen=True)
class Nearest:
    """A query vector's draw (PRD-F49, decision 029): the search of the nearest documents under the request's filters,
    ``within``, under which the page and the counts find its hits' ids again, and the draw of the pane
    ``searchPanesLast`` names (PRD-R8)."""

    draw: Draw
    within: Query
    #: The rows come in the draw's order (PRD-O10): no order applies
    by_rank: bool
    #: The pane's key, its own draw and the filters it is drawn under (the request's without its selection); None when
    #: the request names no listed pane holding a value
    last: tuple[str, Draw, Query] | None
    #: The query vector, which the page's row fields are read by (#681); None for a query text alone
    vector: Vector | None = None


#: What loses a nearest document between the draw and the page (``lost_rows``)
LOST_DOCUMENTS = 'a document changed or was deleted between the draw and the page.'


def engine_vector(vector_search: object, window: int) -> VectorSearch | None:
    """A search engine's ``vector_search``, a ``VectorSearch`` it takes, or None (PRD-D25).

    Raises:
        TypeError: it is neither.
        ValueError: it sets what the engine has not (``_engine_refusals``).
    """
    declaration = vector_declaration(vector_search)
    if declaration is not None and (found := _engine_refusals(declaration, window)):
        raise ValueError(
            f'vector_search does not fit a search engine: {"; ".join(found)}. Pass VectorSearch(field, dimensions, '
            'distance=..., top_k=...) naming the knn_vector field, with a top_k of at most max_result_window.'
        )
    return declaration


def _engine_refusals(declaration: VectorSearch, window: int) -> list[str]:
    """What a search engine's table refuses in ``declaration``, each with its reason (PRD-D25): SQL's exact side and
    pgvector's settings, the document id, and a draw larger than a search reads."""
    found = (
        (
            declaration.max_exact_rows is not None,
            'max_exact_rows is set, and the engine answers the nearest documents at every size, with no exact side',
        ),
        (declaration.extension_schema is not None, "extension_schema is set, and it names pgvector's schema"),
        (declaration.vector_type != 'vector', f"vector_type is '{declaration.vector_type}', a type of pgvector's"),
        (declaration.field == DOCUMENT_ID, 'field is _id, the document id, which holds no vector'),
        (
            declaration.top_k > window,
            f'top_k is {declaration.top_k}, above max_result_window, {window}, the most hits a search reads',
        ),
    )
    return [reason for refused, reason in found if refused]


def _draw_body(vector: Vector, query: Query, key: list[Query]) -> Query:
    """The search of a query vector's nearest documents under ``query`` (PRD-F49, decision 029): one query-level
    ``knn`` clause with the filters inside it (none when nothing filters), of which ``size`` takes ``top_k`` however
    many neighbours the clause asks for (``_neighbours``), sorted by the score and then the key, which orders ties
    (measured in 219 of 219 runs); no ``_source``, as only the ids are read, and no total, which counts about ``k`` per
    shard."""
    return {**_sizes(vector, key), **_knn(vector, query)}


def _sizes(vector: Vector, key: list[Query]) -> Query:
    return {
        'size': vector.declaration.top_k,
        'sort': [{'_score': {'order': 'desc'}}, *key],
        '_source': False,
        'track_total_hits': False,
    }


def _knn(vector: Vector, query: Query) -> Query:
    """A draw's ``knn`` clause in its engine's form, with the filters inside it: OpenSearch's query-level ``knn``
    {field: {vector, k, filter}}, Elasticsearch's top-level ``knn`` {field, query_vector, k, num_candidates,
    rescore_vector, filter} (decision 029). There ``k`` and ``num_candidates`` are one number and the ``oversample``
    1.0: 8.19 to 9.2 score ``num_candidates`` times ``oversample`` vectors again, 9.3 and later ``k`` times (READ in
    ``KnnSearchBuilder``), and a mapping's own ``oversample`` would multiply it."""
    declaration = vector.declaration
    filtered = query != all_of(())
    knn: Query = {'k': _neighbours(vector, filtered=filtered)}
    if filtered:
        knn['filter'] = query
    if vector.elastic:
        again = {'num_candidates': knn['k'], 'rescore_vector': {'oversample': 1.0}}
        return {'knn': {'field': declaration.field, 'query_vector': list(vector.floats), **again, **knn}}
    clause: Query = {'knn': {declaration.field: {'vector': list(vector.floats), **knn}}}
    if vector.nested is None:
        return {'query': clause}
    # without the wrapper OpenSearch answers a nested field's knn with no hit and no error (MEASURED, #601)
    return {'query': {'nested': {'path': vector.nested, 'score_mode': 'max', 'query': clause}}}


def _neighbours(vector: Vector, *, filtered: bool) -> int:
    """How many neighbours a draw asks each shard for: the declaration's ``candidates``, or where it sets none what its
    engine needs (decision 042): on OpenSearch ``MOST_NEIGHBOURS`` under a filter, else twice ``top_k`` and at least
    ``LEAST_NEIGHBOURS``; on Elasticsearch six times ``top_k``, as many as 8.19 to 9.2 scored again by themselves
    under a ``bbq`` mapping when they were asked for twice ``top_k``, and at least ``LEAST_SCORED_AGAIN``."""
    declaration = vector.declaration
    if declaration.candidates is not None:
        return declaration.candidates
    if vector.elastic:
        return max(6 * declaration.top_k, LEAST_SCORED_AGAIN)
    return MOST_NEIGHBOURS if filtered else max(2 * declaration.top_k, LEAST_NEIGHBOURS)


def check_nested(nested_vectors: object, vector_search: VectorSearch | None) -> str | None:
    """``nested_vectors``, the nested field ``vector_search``'s field is under (a ``NestedVectors``' path), or None
    (PRD-D26).

    Raises:
        TypeError: it is neither a ``str`` nor a ``NestedVectors``, or it is set without ``vector_search``.
        ValueError: it is empty, or the field is not under it.
    """
    if nested_vectors is None:
        return None
    if not isinstance(nested_vectors, str):
        raise TypeError(
            f'nested_vectors must be a str or a NestedVectors, not {type(nested_vectors).__name__}: name the nested '
            'field.'
        )
    if vector_search is None:
        raise TypeError(
            'nested_vectors names where the vectors of vector_search are, and vector_search is not set: pass '
            "vector_search=VectorSearch('chunks.embedding', dimensions) with nested_vectors='chunks'."
        )
    return _under_nested(nested_vectors, vector_search)


def _under_nested(nested_vectors: str, vector_search: VectorSearch) -> str:
    """``nested_vectors``, when ``vector_search``'s field is under it (PRD-D26).

    Raises:
        ValueError: it is empty, or the field is not under it.
    """
    if not nested_vectors:
        raise ValueError("nested_vectors is empty: name the nested field that holds the vectors, as 'chunks'.")
    if not vector_search.field.startswith(f'{nested_vectors}.'):
        raise ValueError(
            f'vector_search names {vector_search.field}, which is not under nested_vectors {nested_vectors}: name the '
            f"vector field by its full path in the nested field, as '{nested_vectors}.embedding'."
        )
    return nested_vectors


def engine_full_text(
    full_text_search: object, vector_search: VectorSearch | None, window: int
) -> FullTextSearch[Mapping[str, object]] | None:
    """A search engine's ``full_text_search``, checked once with a text of its own, or None (PRD-F50).

    Raises:
        TypeError: it is no ``FullTextSearch``, or its ``query`` raises or returns no mapping.
        ValueError: its ``top_k`` is other than ``vector_search``'s, or above ``window``, ``max_result_window``.
    """
    found = full_text_declaration(
        full_text_search, vector_search, "a query from the text, such as {'match': {'title': text}}."
    )
    if found is None:
        return None
    declared = cast('FullTextSearch[Mapping[str, object]]', found)
    if (top_k := text_top_k(found, vector_search)) > window:
        raise ValueError(
            f"full_text_search's top_k is {top_k}, above max_result_window, {window}, the most hits a search reads: "
            'set top_k to at most max_result_window.'
        )
    _ = text_query(declared, 'text')
    return declared


def text_query(full_text: FullTextSearch[Mapping[str, object]], text: str) -> Query:
    """The app's query of ``text`` (PRD-F50); no message shows it or what the callable returned.

    Raises:
        TypeError: the callable raises or returns no mapping.
    """
    try:
        built = cast('object', full_text.query(text))  # the app's callable may return anything
    except Exception as error:
        raise TypeError(
            f"full_text_search's query raised {type(error).__name__} when it was called with a text: build a query "
            "from it, such as {'match': {'title': text}}."
        ) from error
    if not isinstance(built, Mapping):
        raise TypeError(
            f"full_text_search's query returned a {type(built).__name__}, and it returns a query, a mapping such as "
            "{'match': {'title': text}}."
        )
    return dict(cast('Mapping[str, object]', built))


def draw_of(vector: Vector | None, matched: Query | None, query: Query, key: list[Query], top_k: int) -> Draw:
    """The draw under ``query``: the nearest documents' search, none for a query text alone, and with the app's query
    of a text (``matched``) the search of its matches (``_text_body``), its best ``top_k``, built from one call of the
    app's callable per request."""
    text = None if matched is None else _text_body(matched, query, key, top_k)
    if vector is None:
        return Draw(None, text)
    return Draw(_draw_body(vector, query, key), text, exact_draw(vector, query, _sizes(vector, key)))


def _text_body(matched: Query, query: Query, key: list[Query], top_k: int) -> Query:
    """The search of a query text's matches under ``query``, the request's filters (PRD-F50): the app's query in
    ``bool.must``, so that only it scores, and the filters in ``bool.filter`` (none when nothing filters), the best
    ``top_k`` by the score and then the key, with no ``_source`` and no total, as the draw's."""
    combined: Query = {'must': [matched]}
    if query != all_of(()):
        combined['filter'] = [query]
    return {
        'size': top_k,
        'query': {'bool': combined},
        'sort': [{'_score': {'order': 'desc'}}, *key],
        '_source': False,
        'track_total_hits': False,
    }


def within_ids(ids: Sequence[str], query: Query) -> Query:
    """The documents of a draw whose ids are ``ids``, found again under ``query``, the filters they were drawn under,
    so that a document of another index that shares an id, one outside the scope among them, never comes back
    (PRD-F49)."""
    return {'bool': {'filter': [{'ids': {'values': list(ids)}}, query]}}
