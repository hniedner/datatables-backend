"""DataTables from an OpenSearch or Elasticsearch index, with the sync or the async client.

    reports = SearchTable('reports', [IndexColumn('title', text='text'), IndexColumn('id', text='keyword'),
                                      Column('created', type='date')], unique_key='id')
    response = await reports.fetch(params, AsyncOpenSearch(...))

Requests are plain bodies (``client.search(index=..., body=...)``, and ``client.count`` in the same form): no DSL
library is needed, and any client with these two calls works: opensearch-py's and elasticsearch-py's
(``datatables_backend.elasticsearch`` offers the same names).
"""

from __future__ import annotations

from collections.abc import Awaitable
from collections.abc import Collection
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from dataclasses import replace
import logging
from typing import TYPE_CHECKING
from typing import NotRequired
from typing import Protocol
from typing import SupportsFloat
from typing import TypedDict
from typing import cast

from ._limits import copied
from ._lists import MAX_OPTIONS
from ._lists import Listing
from ._lists import check_max_options
from ._lists import check_options
from ._lists import check_searchbuilder_options
from ._lists import counts_asked
from ._lists import extension_lists
from ._lists import last_pane_apart
from ._lists import listing
from ._lists import option_lists
from ._meaning import check_query_text
from ._meaning import draw_window
from ._meaning import fused
from ._meaning import lost_rows
from ._meaning import query_vector
from ._meaning import ranked_key_column
from ._meaning import ranked_keys
from ._meaning import ranked_rows
from ._meaning import read_query_text
from ._meaning import text_top_k
from ._opensearch.clients import AsyncDefaultsMappings
from ._opensearch.clients import AsyncFieldsCaps
from ._opensearch.clients import AsyncParamsCaps
from ._opensearch.clients import AsyncPlainMappings
from ._opensearch.clients import DefaultsMappings
from ._opensearch.clients import PlainMappings
from ._opensearch.clients import SyncFieldsCaps
from ._opensearch.clients import SyncParamsCaps
from ._opensearch.clients import aggregations_of
from ._opensearch.clients import answer_body
from ._opensearch.clients import ask_field_caps
from ._opensearch.clients import ask_info
from ._opensearch.clients import ask_info_async
from ._opensearch.clients import day_not_held
from ._opensearch.clients import forbidden
from ._opensearch.clients import is_elastic
from ._opensearch.clients import is_partial
from ._opensearch.clients import lower_bound
from ._opensearch.clients import shard_counts
from ._opensearch.clients import sorted_as_text
from ._opensearch.clients import sorts_dates_as_text
from ._opensearch.clients import too_many_clauses
from ._opensearch.clients import unread_parts
from ._opensearch.clients import whole
from ._opensearch.columns import DOCUMENT_ID
from ._opensearch.columns import IndexColumn
from ._opensearch.columns import NumberKind
from ._opensearch.columns import TextKind
from ._opensearch.columns import describe
from ._opensearch.columns import unlistable
from ._opensearch.columns import whole_field
from ._opensearch.declaration import check_number_kinds
from ._opensearch.declaration import check_orderable
from ._opensearch.declaration import check_unused_kinds
from ._opensearch.declaration import checked_key
from ._opensearch.declaration import held_column
from ._opensearch.exact import Exact
from ._opensearch.exact import exact_refusal
from ._opensearch.exact import handle_failure
from ._opensearch.exact import log_approximate
from ._opensearch.exact import log_unscored
from ._opensearch.exact import nested_count
from ._opensearch.exact import refuses_scripts
from ._opensearch.fields import Document
from ._opensearch.fields import NestedVectors
from ._opensearch.fields import RowFields
from ._opensearch.fields import document_of
from ._opensearch.fields import fields_body
from ._opensearch.fields import found_fields
from ._opensearch.fields import nested_path
from ._opensearch.fields import row_fields
from ._opensearch.limits import query_limit
from ._opensearch.lists import counts_body
from ._opensearch.lists import list_body
from ._opensearch.lists import pane_apart
from ._opensearch.lists import read_lists
from ._opensearch.mapping import fits
from ._opensearch.mapping import mapped_fields
from ._opensearch.mapping import not_checked
from ._opensearch.query import Query
from ._opensearch.query import all_of
from ._opensearch.query import compile_node
from ._opensearch.query import needs_scores
from ._opensearch.query import sort_entries
from ._opensearch.query_vector import Vector
from ._opensearch.ranked import first_place
from ._opensearch.ranked import ranked_clause
from ._opensearch.ranked import ranked_key
from ._opensearch.vector import LOST_DOCUMENTS
from ._opensearch.vector import Draw
from ._opensearch.vector import Nearest
from ._opensearch.vector import check_nested
from ._opensearch.vector import draw_of
from ._opensearch.vector import engine_full_text
from ._opensearch.vector import engine_vector
from ._opensearch.vector import text_query
from ._opensearch.vector import within_draw
from ._opensearch.vector_check import NOT_ASKED
from ._opensearch.vector_check import VectorCheck
from ._opensearch.vector_check import VectorRead
from ._opensearch.vector_check import engine_of
from ._opensearch.vector_check import path_caps
from ._opensearch.vector_check import path_caps_async
from ._opensearch.vector_check import scripts_answered
from ._opensearch.vector_check import scripts_answered_async
from ._opensearch.vector_check import vector_fits
from ._opensearch.vector_check import vector_not_checked
from ._plan import DAY_NOT_HELD
from ._plan import TOO_LARGE_FOR_THE_CLUSTER
from ._plan import Filter
from ._plan import Group
from ._plan import Mistakes
from ._plan import Plan
from ._plan import check_declaration
from ._plan import check_single_values
from ._plan import mistake
from ._plan import plan
from ._plan import refused
from ._plan import refused_with_counts
from ._plan import too_many_rows
from ._plan import values_at
from .cache import AsyncTotalStore
from .cache import AsyncWaits
from .cache import KeptList
from .cache import OptionsCache
from .cache import SyncWaits
from .cache import TotalStore
from .cache import cache_key
from .cache import check_at_least_one
from .cache import check_cache_namespace
from .cache import check_options_cache
from .cache import check_total_cache
from .cache import drive
from .cache import exact_json
from .cache import keep_total
from .cache import lists_of
from .cache import named_data
from .cache import note_uncached
from .cache import require_sync_store
from .cache import sends_as_written
from .cache import stored_total
from .cache import times_cleared
from .protocol import ALL_ROWS
from .protocol import DTParams
from .protocol import DTResponse
from .protocol import InvalidFilterError
from .protocol import PartialResultError
from .protocol import SchemaError
from .rows import RowHooks
from .rows import check_row_hooks

if TYPE_CHECKING:
    from ._opensearch.clients import CountAnswer
    from ._opensearch.clients import Hit
    from ._opensearch.clients import SearchAnswer
    from .columns import Column
    from .columns import FullTextSearch
    from .columns import VectorSearch

__all__ = [
    'AsyncMappingClient',
    'AsyncSearchClient',
    'AsyncVectorMappingClient',
    'IndexColumn',
    'MappingClient',
    'NestedVectors',
    'NumberKind',
    'SearchClient',
    'SearchTable',
    'TextKind',
    'VectorMappingClient',
    'partial_answer',
]

log = logging.getLogger('datatables_backend')


#: OpenSearch's default ``index.max_result_window``: ``from + size`` beyond it fails the whole search
_MAX_RESULT_WINDOW = 10_000


#: The client protocols give the body as a ``dict``, which elasticsearch-py's ``Dict[str, Any]`` takes (as do
#: opensearch-py's ``Any`` and a wrapper typed ``Mapping``), and type the answer ``object``: opensearch-py answers a
#: dict, elasticsearch-py an ``ObjectApiResponse``, which is no ``Mapping`` and holds the answer in ``body``
#: (``answer_body``). Each reader casts the answer to the shape above once
class SearchClient(Protocol):
    """What ``fetch_sync`` takes: ``OpenSearch``, ``Elasticsearch`` or a wrapper with the same two calls."""

    def search(self, *, index: str, body: dict[str, object]) -> object: ...
    def count(self, *, index: str, body: dict[str, object]) -> object: ...


class AsyncSearchClient(Protocol):
    """What ``fetch`` takes: ``AsyncOpenSearch``, ``AsyncElasticsearch`` or a wrapper with the same two calls."""

    def search(self, *, index: str, body: dict[str, object]) -> Awaitable[object]: ...
    def count(self, *, index: str, body: dict[str, object]) -> Awaitable[object]: ...


#: What ``check_mapping_sync`` takes: a client with either form of ``field_caps``
type MappingClient = SyncParamsCaps | SyncFieldsCaps
#: What ``check_mapping`` takes
type AsyncMappingClient = AsyncParamsCaps | AsyncFieldsCaps


class VectorMappingClient(Protocol):
    """What ``check_vector_search_sync`` takes: ``OpenSearch``, ``Elasticsearch`` or a wrapper whose ``indices`` has
    ``get_field_mapping``. For a dotted vector field the check also reads the path's types through the client's
    ``field_caps`` when it has one, and with ``nested_vectors`` on OpenSearch the server's version through its
    ``info()``; it logs what it could not read when the client has neither (PRD-D26)."""

    @property
    def indices(self) -> PlainMappings | DefaultsMappings: ...


class AsyncVectorMappingClient(Protocol):
    """What ``check_vector_search`` takes: ``AsyncOpenSearch``, ``AsyncElasticsearch`` or a wrapper whose ``indices``
    has ``get_field_mapping``. For a dotted vector field the check also reads the path's types through the client's
    ``field_caps`` when it has one, and with ``nested_vectors`` on OpenSearch the server's version through its
    ``info()``; it logs what it could not read when the client has neither (PRD-D26)."""

    @property
    def indices(self) -> AsyncPlainMappings | AsyncDefaultsMappings: ...


#: The clients' own classes
_PACKAGES = frozenset(('opensearchpy', 'elasticsearch', 'elastic_transport'))


class _SyncOS(SyncWaits):
    """``fetch_sync``'s client in the one flow: each call answers at once."""

    def __init__(self, client: SearchClient, namespace: str | None = None) -> None:
        self.client: SearchClient = client
        self.namespace: str | None = namespace

    async def search(self, *, index: str, body: Mapping[str, object]) -> Mapping[str, object]:
        try:
            answer = self.client.search(index=index, body=cast('dict[str, object]', body))
        except Exception as error:
            if not sorts_dates_as_text(error):
                raise
            answer = self.client.search(index=index, body=sorted_as_text(body))
        return cast('Mapping[str, object]', answer_body(answer))

    async def count(self, *, index: str, body: Mapping[str, object]) -> Mapping[str, object]:
        answer = self.client.count(index=index, body=cast('dict[str, object]', body))
        return cast('Mapping[str, object]', answer_body(answer))


class _AsyncOS(AsyncWaits):
    """``fetch``'s client in the one flow: each call is awaited."""

    def __init__(self, client: AsyncSearchClient, namespace: str | None = None) -> None:
        self.client: AsyncSearchClient = client
        self.namespace: str | None = namespace

    async def search(self, *, index: str, body: Mapping[str, object]) -> Mapping[str, object]:
        try:
            answer = await self.client.search(index=index, body=cast('dict[str, object]', body))
        except Exception as error:
            if not sorts_dates_as_text(error):
                raise
            answer = await self.client.search(index=index, body=sorted_as_text(body))
        return cast('Mapping[str, object]', answer_body(answer))

    async def count(self, *, index: str, body: Mapping[str, object]) -> Mapping[str, object]:
        answer = await self.client.count(index=index, body=cast('dict[str, object]', body))
        return cast('Mapping[str, object]', answer_body(answer))


#: The client a flow sends its calls and reads its stores through
type _Waits = _SyncOS | _AsyncOS

#: What a request carries beside its parameters: the app's ranked list, its query vector and its query text
type _Beside = tuple[tuple[object, ...] | None, Vector | None, str | None]


#: The body of a search (``from`` is a keyword, hence the functional form)
_SearchBody = TypedDict(
    '_SearchBody',
    {
        'query': Query,
        'from': int,
        'size': int,
        'track_total_hits': bool,
        'track_scores': NotRequired[bool],
        '_source': list[str],
        'sort': list[Query],
    },
)


class _CountBody(TypedDict):
    query: Query


@dataclass(frozen=True)
class _Request:
    search: _SearchBody
    #: The count of the limits alone, ``recordsTotal``; None: nothing filters, so the filtered count is the total
    total_count: _CountBody | None
    #: The counts run first (PRD-C11): the page is past the result window, or all rows (`length` -1) are asked for,
    #: which the filtered count sizes
    counts_first: bool
    flipped: list[Query]  # the sort of a reversed page (PRD-C10), if ``counts_first``
    #: The exact JSON of the total's count (the base filter and this request's scope), which the total cache's key is
    #: built from. It belongs to the request, since two async requests of one table run half way together. None: not
    #: cached (no cache, or no exact text)
    key: str | None
    #: Every list the answer carries (PRD-R8)
    listing: Listing
    #: The request's own filters and their clauses, without the app's limits
    asked: list[tuple[Filter | Group, Query]]
    #: The query every list is read under: the base filter and the scope
    list_query: Query
    #: The counts of PRD-R8 are asked for and can differ from the totals
    counts_asked: bool
    #: The pane ``searchPanesLast`` names, by key, the clause of its selection, which its own list's counts leave out,
    #: and the search's query without it; None when it names no pane holding a value
    last_pane: tuple[str, Query, Query] | None
    #: The app's ranked list, each key once (PRD-F48); None without one
    ranked: tuple[object, ...] | None = None
    #: The rows come in the list's order (PRD-O9): the search reads the window from the first row, and the page is cut
    #: from it
    by_rank: bool = False
    #: The query vector's draw (PRD-F49); None without one
    nearest: Nearest | None = None

    @property
    def filtered_count(self) -> _CountBody:
        """The count of the search's own query: the filtered set, exact where a search's total may be a lower bound."""
        return {'query': self.search['query']}


class _Counting(TypedDict):
    """The parts of ``_Request`` that say what is counted (``SearchTable._counting``)."""

    total_count: _CountBody | None
    counts_first: bool
    flipped: list[Query]
    key: str | None
    list_query: Query
    counts_asked: bool


def _built(request: Plan, mistakes: Mistakes, text: str | None) -> list[tuple[Filter | Group, Query]]:
    """The clause of each filter of the plan, beside its node, once every clause is built; the query text is checked
    with them. Raises the one of the user's mistakes that decides the answer (``InvalidFilterError``)."""
    clauses: list[tuple[Filter | Group, Query]] = []
    for node in request.filters:
        with mistakes.part():  # a number the field refuses (step 3) waits for the plan's own, earlier mistakes
            clauses.append((node, compile_node(node)))
    with mistakes.part():
        check_query_text(text)
    mistakes.raise_first()
    return clauses


def _users_mistake(error: Exception, request: _Request) -> InvalidFilterError | None:
    """The user's mistake that the engine alone could find, as it knows its own bounds; None for any other error, as of
    a day that stands in the app's limits alone."""
    if too_many_clauses(error):
        return mistake('datatables_request_too_large', TOO_LARGE_FOR_THE_CLUSTER)
    day = day_not_held(error)
    if day is not None and f"'{day}'" in repr(request.asked):
        return mistake('datatables_date_out_of_range', DAY_NOT_HELD)
    return None


def _paging(params: DTParams, request: Plan, drawn: bool, window: int) -> tuple[bool, int, int]:
    """Whether the counts run first, and the page's ``from`` and ``size``. The counts run first for a page past the
    result window or all rows (``length`` -1), the last step of PRD-E3, so any other mistake won (PRD-C10, PRD-C11);
    not for a draw, whose count is its own. In a ranked list's order the search reads the window from the first row, and
    the page is cut from that (``_ranked_page``), so none is counted; under an applied order the list is one more
    filter."""
    if request.by_rank:
        return False, 0, window
    within = params.length != ALL_ROWS and params.start + params.length <= window
    return not (drawn or within), params.start, params.length


def _shown(params: DTParams, matched: int) -> int:
    """How many rows the page asks for of the ``matched`` ones: every row from ``start`` for all rows, else its
    length."""
    return matched - params.start if params.length == ALL_ROWS else params.length


def _nearest_body(
    search: _SearchBody, nearest: Nearest, drawn: Sequence[Document], window: tuple[int, int]
) -> _SearchBody:
    """The search of a query vector's page (PRD-F49) for the documents ``drawn`` under the request's filters, ``window``
    being the page's start and size: from the first one in the draw's order, as the page puts the hits in it, else
    from the start under the applied order."""
    start, size = window
    return {
        **search,
        'query': within_draw(drawn, nearest.within),
        'from': 0 if nearest.by_rank else start,
        'size': size,
        'track_total_hits': False,
    }


class SearchTable:
    """A DataTables view of an OpenSearch or Elasticsearch index. Build it once; ``fetch`` answers each request.

    Args:
        index: The index (or alias, or pattern) to search.
        columns: The columns the client may see, search and sort on; only their fields are fetched. A column whose
            field is the document id (``_id``) reads the hit's id but is neither searchable (whatever its
            ``searchable`` says) nor orderable (``orderable=True`` raises ``SchemaError``), and cannot be the key:
            the server deprecates sorting on ``_id``.
        unique_key: The name of a declared column, or of several, whose values are unique for every document: the
            tie-breaker of every order (an index has no primary key). It must be sortable, so not analysed text only.
            An index whose documents hold no unique field copies the id into a ``keyword`` field at ingest. Required:
            a table without one raises ``SchemaError``.
        base_filter: A query that limits the documents the table shows at all; it applies to ``recordsTotal`` too. For
            a filter that differs per request, such as a user's documents, pass ``scope`` to ``fetch`` instead.
        row_hooks: Hooks that shape each row and add ``DT_RowId`` / ``DT_RowData``; a ``RowHooks``, else ``TypeError``.
        total_cache: Keeps ``recordsTotal`` for requests that filter: a ``TotalCache``, or any ``TotalStore``
            (``AsyncTotalStore`` for ``fetch`` only), PRD-C18; without a callable ``get`` and ``put``, ``TypeError``.
            One store per cluster.
        max_result_window: The index's ``max_result_window``. A page beyond it that starts among the last that many rows
            is read by a reversed sort after the counts (PRD-C10); any other is refused with the real counts, or
            answered empty when ``start`` is past the last row. Raises ``TypeError`` or ``ValueError`` unless a whole
            number of at least 1.
        max_options: The most entries of one option list (PRD-R8); a column with more gets no list, and a WARNING
            ``datatables_too_many_options`` names it. Raises ``TypeError`` or ``ValueError`` unless a whole number of
            at least 1.
        options_cache: Keeps each option list for its TTL, so it is searched for once per TTL instead of on every
            request that asks for lists (PRD-C19); an ``OptionsCache``, else ``TypeError``. One cache per cluster.
        searchbuilder_options: Whether every answer that is not refused carries SearchBuilder's option lists
            (PRD-R8): set it when the page's SearchBuilder offers only columns declared ``options=True`` and dates.
            Raises ``TypeError`` unless a bool.
        vector_search: The index's vector field, a ``VectorSearch``, which a ``query_vector`` passed to ``fetch`` is
            compared with (PRD-D25): ``field`` names a ``knn_vector`` field, and ``dimensions`` and ``distance`` are its
            mapping's (``check_vector_search`` compares them; the mapping's space ranks). Its ``distance_column``
            names a row field holding each row's distance as ``distance`` defines it, read by one ``script_score``
            search of the page's documents after the page's (#681), so the cluster must allow inline scripts; a name a
            declared column has raises ``SchemaError``. ``TypeError`` unless a ``VectorSearch`` or None;
            ``ValueError`` when it sets ``extension_schema``, sets ``vector_type='halfvec'``, names ``_id``, or has a
            ``top_k`` above ``max_result_window``. ``max_exact_rows`` is Elasticsearch's alone: with a client of
            OpenSearch a request with a ``query_vector`` raises ``SchemaError``, before anything is sent.
        full_text_search: The index's full-text ranking, a ``FullTextSearch``, which ranks a ``query_text`` passed to
            ``fetch`` alone, or fused with the nearest documents beside a query vector (PRD-F50). Its ``query`` takes
            the text and returns a query, which the text half puts in ``bool.must`` beside the request's filters in
            ``bool.filter``; it is called here once, with a text of its own, to check that. Raises ``TypeError`` unless
            a ``FullTextSearch`` or None, or when its ``query`` raises or returns no mapping, and ``ValueError`` when
            its ``top_k`` is other than ``vector_search``'s or above ``max_result_window``.
        nested_vectors: The ``nested`` field that holds the documents' vectors, any number per document, whose path
            ``vector_search``'s ``field`` is under (``'chunks'`` for ``'chunks.embedding'``, PRD-D26): a document's
            distance is that of its nearest vector. On OpenSearch the draw is a ``nested`` query around the ``knn``
            query; on Elasticsearch a request with a filter counts and scores the nested vectors (PRD-C21), and the
            check reads what the mapping must hold. A
            ``NestedVectors('chunks', columns=[...])`` names it with columns of the nearest nested object (#681), read
            by the same search as the distance; a column named as a declared column or a row field raises
            ``SchemaError``. Raises ``TypeError`` unless a ``str``, a ``NestedVectors`` or None, or beside no
            ``vector_search``, and ``ValueError`` when empty or when ``field`` is not under it.
    """

    def __init__(  # noqa: PLR0913  # public constructor: two positional arguments, every option keyword-only with a default
        self,
        index: str,
        columns: Sequence[Column],
        *,
        unique_key: str | Sequence[str] | None = None,
        base_filter: Mapping[str, object] | None = None,
        row_hooks: RowHooks | None = None,
        total_cache: TotalStore | AsyncTotalStore | None = None,
        max_result_window: int = _MAX_RESULT_WINDOW,
        max_options: int = MAX_OPTIONS,
        options_cache: OptionsCache | None = None,
        searchbuilder_options: bool = False,
        vector_search: VectorSearch | None = None,
        full_text_search: FullTextSearch[Mapping[str, object]] | None = None,
        nested_vectors: str | NestedVectors | None = None,
    ) -> None:
        self._options_cache: OptionsCache | None = check_options_cache(options_cache)
        self._searchbuilder_options: bool = check_searchbuilder_options(searchbuilder_options)
        self._index: str = index
        self._columns: tuple[Column, ...] = tuple(held_column(column) for column in columns)
        self._base_filter: dict[str, object] | None = query_limit(base_filter, 'base_filter')
        self._row_hooks: RowHooks = check_row_hooks(row_hooks)
        self._total_cache: TotalStore | AsyncTotalStore | None = check_total_cache(total_cache)
        self._max_result_window: int = check_at_least_one(
            'max_result_window', max_result_window, "the index's index.max_result_window, 10000 by default"
        )
        self._max_options: int = check_max_options(max_options)
        check_declaration(self._columns, describe)
        check_single_values(self._columns)
        self._unique_key: tuple[Column, ...] = checked_key(self._columns, unique_key)
        check_orderable(self._columns)
        check_unused_kinds(self._columns, self._unique_key)
        check_number_kinds(self._columns)
        check_options(self._columns, describe, unlistable)
        self._vector_search: VectorSearch | None = engine_vector(vector_search, self._max_result_window)
        self._nested: str | None = check_nested(nested_path(nested_vectors), self._vector_search)
        #: The row fields (#681), and each row's before the fields search fills them: None for every one
        self._fields: RowFields = row_fields(self._columns, self._vector_search, nested_vectors)
        self._no_fields: Mapping[str, object] = self._fields.unread
        self._full_text: FullTextSearch[Mapping[str, object]] | None = engine_full_text(
            full_text_search, self._vector_search, self._max_result_window
        )
        #: The most rows a query text ranks (PRD-F50)
        self._text_top_k: int = text_top_k(cast('FullTextSearch[object] | None', self._full_text), self._vector_search)

    async def fetch(  # noqa: PLR0913  # public method: two positional arguments, every option keyword-only with a default
        self,
        params: DTParams,
        client: AsyncSearchClient,
        /,
        *,
        scope: Mapping[str, object] | None = None,
        cache_namespace: str | None = None,
        ranked: Sequence[object] | None = None,
        query_vector: Collection[SupportsFloat] | None = None,
        query_text: str | None = None,
    ) -> DTResponse:
        """Answer one request with an async client (``AsyncOpenSearch`` or ``AsyncElasticsearch``).

        ``scope`` is a query that limits the documents for this request only, together with the table's
        ``base_filter``, to ``recordsTotal``, ``recordsFiltered`` and the page alike (PRD-F31). It is written in the
        terms of the stored fields, as ``base_filter`` is, and built by the server from the authenticated user and
        never from the request: a scope taken from the request would let a client choose another user's documents.
        Column hooks do not apply to it. ``None`` adds nothing; an empty mapping raises ``SchemaError``; anything else
        that is no mapping raises ``TypeError``. Requests with equal scopes may
        share a cached total; those with different ones never do (PRD-C15).

        A mistake the user can fix is answered with its ``errorCode`` (see ``DTResponse``) and logged once; only a
        page beyond the result window and a request for all rows (``length`` -1) send anything first (a ``ranked``
        list's order aside, below): the counts of PRD-C11, and then the search the filtered count sizes, a reversed one
        for a page near the end, none for a refusal or the empty page. All rows are answered when they are at most the
        smaller of the ``max_length`` the request was read with and ``max_result_window``, and otherwise refused with
        ``page_out_of_range`` and the counts. Any other failure raises, a partial answer as ``PartialResultError``.

        ``ranked`` is a list of row keys, best first, such as a semantic search or a k-NN query answers: the documents
        are those whose unique key it holds, together with every other filter, and with no applied order they come in
        the list's order (PRD-F48, PRD-O9). It is a filter, so ``recordsTotal`` and both caches' keys do not change.
        The key column's declared type decides a key's kind: a ``str`` for a string column, matched on its keyword
        field, an ``int`` within its kind's range for a number column of a whole-number kind (``byte`` to
        ``unsigned_long``). Each key is a ``term`` clause of its own, and a document ranks at the first place of a key
        the cluster reports it matched, whatever its ``_source`` holds. In the list's order the search reads the
        matching documents from the first, at most ``max_result_window`` of them, and the page is cut from those; more
        matches, which a key several documents share can give, are refused with ``page_out_of_range`` and the counts.
        At most 256 different keys, each taking one condition of the request's budget. A key is compared as it is
        stored, never through the column's ``search_value``.

        ``query_vector`` is a vector, such as a model makes of the user's words, on a table built with
        ``vector_search``: the documents are at most ``top_k`` of those every other filter leaves, the engine's nearest
        to it by the mapping's space, and with no applied order they come nearest first, a tie broken by the key
        (PRD-F49, PRD-O10, PRD-C21). It is a filter, so ``recordsTotal`` and the caches' keys do not change, and
        ``recordsFiltered`` is the number of hits kept. One search draws them, every filter inside its ``knn`` clause;
        on Elasticsearch a request with a filter is counted first and, up to ``max_exact_rows`` matches, ranked by the
        distance of each. The page and the counts find them again by ``_id`` under the same filters. It is checked as
        ``SQLTable.fetch`` checks it, before any request; the draw takes the form of the engine the client serves. On a
        table that declares row fields (``distance_column``, ``NestedVectors`` columns), one ``script_score`` search of
        the page's documents after the page's fills them; every row of every other answer carries them as None (#681).

        ``query_text`` is the user's text, on a table built with ``full_text_search``: the documents are at most
        ``top_k``, the text's best matches alone, or beside a ``query_vector`` the best when the text's matches and the
        nearest documents are fused by reciprocal rank, each half under every filter (PRD-F50, PRD-O11). It is read and
        refused as ``SQLTable.fetch`` reads it.

        Raises:
            TypeError: ``cache_namespace`` is not a ``str``; or ``ranked`` is given for a key column of another type
                (a float kind, ``scaled_float``, a number column that declares no kind, a date, a boolean), or is no
                sequence, is text or bytes, or holds a key that is None or of another kind than the key column's (a
                ``bool``, a ``uuid.UUID``, a ``float``, a ``Decimal`` among them); or ``query_vector`` is given for a
                table without ``vector_search``, beside ``ranked``, or is no sized, ordered iterable of real numbers,
                as ``SQLTable.fetch`` refuses it; or ``query_text`` is given for a table without ``full_text_search``,
                beside ``ranked``, or is no ``str``.
            ValueError: ``cache_namespace`` is empty; or ``ranked`` holds a whole number outside the key column's
                kind's range, or text that does not encode as UTF-8, or more than 256 different keys or more than
                ``max_result_window``; or the table's unique key has several columns; or ``query_vector`` holds a value
                ``SQLTable.fetch`` refuses (another length than ``dimensions``, an element that is NaN, infinite or
                too large, the zero vector under cosine).
            SchemaError: ``query_vector`` is given with a client of OpenSearch, and ``vector_search`` sets
                ``max_exact_rows``.
        """
        text = self._query_text(query_text, ranked)
        vector = self._query_vector(query_vector, ranked, client)
        keys = self._ranked(ranked)
        waits = _AsyncOS(client, check_cache_namespace(cache_namespace))
        return await self._fetch(params, waits, scope, (keys, vector, text))

    def _ranked(self, ranked: object) -> tuple[object, ...] | None:
        """The app's ranked list, each key once, checked against the key column's declared type (PRD-F48,
        ``ranked_key``).

        Raises:
            ValueError: the key has several columns, or the list more different keys than ``max_result_window``.
        """
        if ranked is None:
            return None
        keys = ranked_keys(ranked, ranked_key(ranked_key_column(self._unique_key)))
        if len(keys) > self._max_result_window:
            raise ValueError(
                f'ranked holds {len(keys)} different keys, and this table reads at most {self._max_result_window} '
                'rows of a search (max_result_window): pass fewer keys, or declare max_result_window= as the '
                "index's index.max_result_window where it is larger."
            )
        return keys

    async def _fetch(
        self, params: DTParams, waits: _Waits, scope: Mapping[str, object] | None, beside: _Beside
    ) -> DTResponse:
        """``fetch`` and ``fetch_sync``, written once: each call to the cluster goes through ``waits``. Beside the
        request come the app's ranked list and its query vector, either or neither."""
        scope = query_limit(scope, 'scope')  # once, as the app may change its own while the request waits
        lists = listing(params, self._columns, builder=self._searchbuilder_options)
        try:
            request = self._request(params, (scope, *beside), lists)
        except InvalidFilterError as found:
            return await self._refused(params, found, (lists, scope), waits)
        try:
            return await self._answered(params, request, waits)
        except Exception as error:
            found = _users_mistake(error, request)
            if found is None:
                raise
            return await self._refused(params, found, (lists, scope), waits)

    async def _refused(
        self,
        params: DTParams,
        found: InvalidFilterError,
        beside: tuple[Listing, Mapping[str, object] | None],
        waits: _Waits,
    ) -> DTResponse:
        """The answer to the user's mistake, with ColumnControl's lists under the limits alone (PRD-R8)."""
        lists, scope = beside
        kept = await self._read(lists.columns(refused=True), self._limits_query(scope), waits)
        return extension_lists(refused(params, found), lists, kept)

    async def _answered(self, params: DTParams, request: _Request, waits: _Waits) -> DTResponse:
        """The answer to a request without a mistake, by the way its page is found."""
        if request.nearest is not None:
            return await self._fetch_nearest(params, request, request.nearest, waits)
        if request.counts_first:
            return await self._fetch_counted(params, request, waits)
        return await self._fetch_within(params, request, waits)

    async def _fetch_counted(self, params: DTParams, request: _Request, waits: _Waits) -> DTResponse:
        """A page the counts decide: the filtered count runs first, and the total's when ``_total`` needs one
        (PRD-C11). Then comes the search they size (``_counted_page``) or, when there is none, its answer."""
        cleared = times_cleared(self._total_cache)
        filtered = self._count(await waits.count(index=self._index, body=request.filtered_count))
        total = await self._total(waits, request, filtered, cleared)
        page = self._counted_page(params, request, total, filtered)
        if isinstance(page, DTResponse):
            return await self._with_lists(page, request, waits)
        body, reverse = page
        answer = await waits.search(index=self._index, body=body)
        _ = self._filtered(answer)  # raises on a partial answer; the counts reported are those that decided the page
        return await self._with_lists(self._response(params, answer, total, filtered, reverse=reverse), request, waits)

    async def _fetch_within(self, params: DTParams, request: _Request, waits: _Waits) -> DTResponse:
        """A page within the window: the search first; then a count of its query when the search's total is only a
        lower bound; then the total (``_total``)."""
        cleared = times_cleared(self._total_cache)
        answer = await waits.search(index=self._index, body=request.search)
        filtered = self._filtered(answer)
        if lower_bound(answer):
            filtered = self._count(await waits.count(index=self._index, body=request.filtered_count))
        total = await self._total(waits, request, filtered, cleared)
        if request.by_rank:
            response = self._ranked_page(params, answer, (total, filtered), request)
        else:
            response = self._response(params, answer, total, filtered)
        return await self._with_lists(response, request, waits)

    async def _fetch_nearest(self, params: DTParams, request: _Request, nearest: Nearest, waits: _Waits) -> DTResponse:
        """A query vector's page (PRD-F49, PRD-C21): the draw first, whose hits are the rows kept and their count; then
        the total (``_total``), the page, which finds the draw's documents again under the request's filters, and the
        lists. All rows are refused over the maximum as any others (``_counted_page``)."""
        cleared = times_cleared(self._total_cache)
        drawn = await self._drawn(waits, nearest.draw)
        total = await self._total(waits, request, len(drawn), cleared)
        maximum = min(params.max_length, self._max_result_window)
        response = too_many_rows(params, total, len(drawn), maximum)
        if response is None:
            rows = await self._nearest_page(params, request, nearest, drawn, waits)
            response = DTResponse(draw=params.draw, recordsTotal=total, recordsFiltered=len(drawn), data=rows)
        return await self._with_lists(response, request, waits, drawn)

    async def _drawn(self, waits: _Waits, draw: Draw) -> list[Document]:
        """The documents a draw keeps: its nearest, fused with its text half's matches when there is a query text
        (PRD-F50)."""
        found = await self._nearest_documents(waits, draw)
        if draw.matched is None:
            return found
        return fused(found, await self._documents(waits, draw.matched, 'text matches'), self._text_top_k)

    async def _nearest_documents(self, waits: _Waits, draw: Draw) -> list[Document]:
        """A draw's nearest documents, none for a query text alone: by its exact side where it has one and
        the cluster takes scripts (``_exact_documents``), else by the ``knn`` search."""
        if draw.nearest is None:
            return []
        if draw.exact is None or refuses_scripts(draw.exact.vector):
            return await self._documents(waits, draw.nearest, 'nearest documents')
        return await self._exact_documents(waits, draw.nearest, draw.exact)

    async def _exact_documents(self, waits: _Waits, nearest: Query, exact: Exact) -> list[Document]:
        """The documents of a filtered draw on Elasticsearch: by the score of each vector where few enough match
        (PRD-C21, #727), else by the ``knn`` search (``nearest``), with a WARNING where too many do. A count of no
        vector is left to it too: the table may not name the nested field that holds them."""
        matching = await self._vectors_matching(waits, exact)
        if 0 < matching <= exact.most:
            scored = await self._scored(waits, exact)
            if scored is not None:
                return scored
        found = await self._documents(waits, nearest, 'nearest documents')
        if matching > exact.most:
            log_approximate(exact.vector, len(found))
        return found

    async def _vectors_matching(self, waits: _Waits, exact: Exact) -> int:
        """How many vectors ``exact`` would score; 0 where the count does not cover every shard or timed out, which the
        ``knn`` search may."""
        answer = await waits.search(index=self._index, body=exact.counted)
        if not whole(answer):
            return 0
        if exact.vector.nested is None:
            return self._filtered(answer)
        _ = partial_answer(
            answer, index=self._index
        )  # whole, but told where it has no shard, as ``_filtered`` tells it
        return nested_count(answer)

    async def _scored(self, waits: _Waits, exact: Exact) -> list[Document] | None:
        """The documents of ``exact``'s search, a document without a distance, whose score is 0, left out; None, after a
        WARNING, where the engine refused it (``handle_failure``) or answered it in part: the ``knn`` search then
        answers what it always did."""
        try:
            answer = await waits.search(index=self._index, body=exact.search)
        except Exception as error:
            handle_failure(exact.vector, error)
            return None
        if not whole(answer):
            log_unscored(exact.vector, 'partial answer')
            return None
        return [document_of(hit) for hit in cast('SearchAnswer', answer)['hits']['hits'] if hit.get('_score')]

    async def _documents(self, waits: _Waits, body: Query, what: str) -> list[Document]:
        """The documents of a search's hits, in its order (PRD-F49): never its ``hits.total``, which counts about ``k``
        per shard on a ``knn`` search (decision 029)."""
        hits = self._hits(await waits.search(index=self._index, body=body), what)
        return [document_of(hit) for hit in hits]

    def _hits(self, answer: Mapping[str, object], what: str) -> list[Hit]:
        """The hits of a search's ``answer`` of ``what``; ``PartialResultError`` unless it covers every shard."""
        if partial_answer(answer, index=self._index):
            raise PartialResultError(f'The search of the {what} of {self._index} did not cover every shard.')
        return cast('SearchAnswer', answer)['hits']['hits']

    async def _nearest_page(
        self, params: DTParams, request: _Request, nearest: Nearest, drawn: Sequence[Document], waits: _Waits
    ) -> list[dict[str, object]]:
        """The page of a query vector's documents (PRD-F49): in the draw's order the search finds the window's documents
        and the hits are put in the draw's order; under an applied order it finds every document of the draw, sorted,
        and cuts its own window. A page that finds fewer than the window's logs ``lost_rows``."""
        shown = (params.start, _shown(params, len(drawn)))
        if not (window := draw_window(drawn, shown, by_rank=True)):
            return []
        read = draw_window(drawn, shown, by_rank=nearest.by_rank)
        body = _nearest_body(request.search, nearest, read, (params.start, len(window)))
        hits = self._hits(await waits.search(index=self._index, body=body), 'nearest page')
        if nearest.by_rank:
            hits = ranked_rows(hits, window, document_of)
        if len(hits) < len(window):
            lost_rows(len(window) - len(hits), DOCUMENT_ID, LOST_DOCUMENTS)
        return self._rows(hits, await self._row_fields(nearest, hits, waits))

    async def _row_fields(
        self, nearest: Nearest, hits: Sequence[Hit], waits: _Waits
    ) -> Mapping[Document, Mapping[str, object]]:
        """The row fields of the page's ``hits`` by document (#681), read by one search after the page's, for a request
        with a query vector on a table that declares them and a page that holds rows; else none."""
        vector = nearest.vector
        if not self._fields.names or vector is None or not hits:
            return {}
        body = fields_body(self._fields, vector, hits, nearest.within)
        answered = self._hits(await waits.search(index=self._index, body=body), 'row fields')
        return found_fields(self._fields, vector, answered)

    def fetch_sync(  # noqa: PLR0913  # public method: two positional arguments, every option keyword-only with a default
        self,
        params: DTParams,
        client: SearchClient,
        /,
        *,
        scope: Mapping[str, object] | None = None,
        cache_namespace: str | None = None,
        ranked: Sequence[object] | None = None,
        query_vector: Collection[SupportsFloat] | None = None,
        query_text: str | None = None,
    ) -> DTResponse:
        """``fetch`` with a sync client (``OpenSearch`` or ``Elasticsearch``), with the same ``scope``,
        ``cache_namespace``, ``ranked``, ``query_vector`` and ``query_text``.

        Raises:
            TypeError: the table's ``total_cache`` is an ``AsyncTotalStore``, which only ``fetch`` can await, or as
                ``fetch`` raises it.
            ValueError: as ``fetch`` raises it.
        """
        if self._total_cache is not None:
            require_sync_store(self._total_cache)
        text = self._query_text(query_text, ranked)
        vector = self._query_vector(query_vector, ranked, client)
        keys = self._ranked(ranked)
        waits = _SyncOS(client, check_cache_namespace(cache_namespace))
        return drive(self._fetch(params, waits, scope, (keys, vector, text)))

    def _query_text(self, text: object, ranked: object) -> str | None:
        """The app's query text, alone or fused with its query vector (PRD-F50): the app's mistakes raise here, the
        user's are answered (``_request``)."""
        declared = self._full_text is not None
        return read_query_text(text, declared=declared, ranked=ranked is not None)

    def _query_vector(self, vector: object, ranked: object, client: object) -> Vector | None:
        """The app's query vector as floats, with the table's declaration and whether the client serves
        Elasticsearch, whose draw has its own form (PRD-F49, ``_knn``).

        Raises:
            SchemaError: the declaration sets what the client's engine has not (``exact_refusal``).
        """
        if vector is None:
            return None
        declaration, floats = query_vector(vector, self._vector_search, ranked=ranked is not None)
        elastic = is_elastic(client)
        if refused := exact_refusal(declaration, elastic=elastic):
            raise SchemaError(refused)
        cluster: object = getattr(client, 'transport', client)
        return Vector(declaration, floats, elastic=elastic, nested=self._nested, cluster=cluster)

    # -- the start-up check -----------------------------------------------------------------------------------------

    async def check_mapping(self, client: AsyncMappingClient, /) -> bool:
        """Check the declaration against the index mapping once, at start-up, with an async client (PRD-D8).

        One ``_field_caps`` call reads the type of every field a filter, an order or the key reaches. A field whose
        mapping does not fit its column (a string column on a ``keyword`` field declared as a plain ``Column``, a
        number kind other than the field's, a date or a boolean field declared a string, a field mapped two ways
        across the indices, one that is not mapped, one that a filter of a string column needs and is not indexed,
        one that a filter of another column needs and has neither an index nor doc values, or one that an order needs
        and cannot sort, a ``wildcard`` field included) raises one
        ``SchemaError`` that lists every such column with the declaration that fits. A column that only shows its
        field is not checked. An index pattern that matches no index raises ``SchemaError`` too. Nothing else depends
        on the check: ``fetch`` answers from the declaration alone.

        Returns:
            True when the mapping fits. False when the server refuses the call because the user lacks the
            privilege ``indices:data/read/field_caps`` (a 403; the ``read`` action group has it, ``search`` does
            not; on Elasticsearch the index privilege ``view_index_metadata`` or ``read``): the check then logs one
            warning that names the index and the privilege, and the table answers as
            before. Any 403 counts, so an index outside the patterns the user may read (a misspelt name, say) is
            reported the same way. Any other failure of the call, such as a missing index or a cluster out of reach,
            raises.
        """
        fields = mapped_fields(self._columns, self._unique_key)
        try:
            answer = await cast('Awaitable[object]', ask_field_caps(client, self._index, fields))
        except Exception as error:
            if not forbidden(error):
                raise
            return not_checked(self._index, error)
        return fits(self._index, self._columns, self._unique_key, answer)

    def check_mapping_sync(self, client: MappingClient, /) -> bool:
        """``check_mapping`` with a sync client (``OpenSearch`` or ``Elasticsearch``)."""
        fields = mapped_fields(self._columns, self._unique_key)
        try:
            answer = ask_field_caps(client, self._index, fields)
        except Exception as error:
            if not forbidden(error):
                raise
            return not_checked(self._index, error)
        return fits(self._index, self._columns, self._unique_key, answer)

    async def check_vector_search(self, client: AsyncVectorMappingClient, /) -> bool:
        """Check, reading the mapping with an async client, that the index can answer the table's ``vector_search``
        and that the mapping agrees with it (PRD-D25): optional, at start-up, and nothing else depends on it. One
        ``indices.get_field_mapping`` call reads the vector field in every index ``index`` names; for a dotted field
        one ``field_caps`` call, when the client has it, reads the types of the object fields on its path against
        ``nested_vectors`` (PRD-D26); with ``nested_vectors`` on OpenSearch one ``info()`` call reads the server's
        version, as before 3.5.0 a nested search finds no row under a filter other than exact values; and on
        Elasticsearch, unless the declaration sets ``candidates`` alone, one search of no hits asks whether the cluster
        scores by a script, which a filtered request needs (PRD-C21). A WARNING is logged for each finding that leaves
        something unchecked, before any raise (the script's search is sent only once the mapping fits), and an INFO
        record, which is no finding, for each OpenSearch index whose mapping can have full vectors read again,
        while the declaration sets no ``candidates``, and on Elasticsearch for a declaration that sets it without
        ``max_exact_rows``, which gives up the exact answers under a filter.

        Returns:
            False when it logged a WARNING (the server refused a call with a 403, a mapping reports no space or no
            dimension, which is then not checked, the client has no ``field_caps`` for a dotted field's path, on
            Elasticsearch the path contradicts ``nested_vectors``, or the cluster or some of its shards refuse scripts,
            or with ``nested_vectors`` on OpenSearch the server runs a version before 3.5.0 or its version
            could not be read), True when it found nothing.

        Raises:
            TypeError: the table has no ``vector_search``.
            SchemaError: one, listing every finding, each with the declaration that fits: no index matches
                ``index``, or the field is not mapped, is no ``knn_vector`` (``dense_vector`` on Elasticsearch), has
                other dimensions, holds no floats, is indexed by ``nmslib`` (which refuses a filter inside the ``knn``
                clause) or mapped ``index: false``, is ranked by another space or similarity than ``distance`` names,
                or is mapped two ways across the indices; and on OpenSearch a nested field on the path that
                ``nested_vectors`` does not name, or ``nested_vectors`` naming an object field, and on either engine a
                nested field inside another.
        """
        check = self._vector_check(client)
        try:
            answer = await cast('Awaitable[object]', _ask_field_mapping(client, self._index, check.declaration.field))
        except Exception as error:
            if not forbidden(error):
                raise
            return vector_not_checked(check)
        caps = await path_caps_async(client, check)
        version = await ask_info_async(client) if check.asks_version else NOT_ASKED
        fits = vector_fits(check, VectorRead(answer, caps, version))
        return await scripts_answered_async(cast('AsyncSearchClient', cast('object', client)), check) and fits

    def check_vector_search_sync(self, client: VectorMappingClient, /) -> bool:
        """``check_vector_search`` with a sync client (``OpenSearch``).

        Returns:
            As ``check_vector_search`` returns.

        Raises:
            TypeError: as ``check_vector_search`` raises it.
            SchemaError: as ``check_vector_search`` raises it.
        """
        check = self._vector_check(client)
        try:
            answer = _ask_field_mapping(client, self._index, check.declaration.field)
        except Exception as error:
            if not forbidden(error):
                raise
            return vector_not_checked(check)
        caps = path_caps(client, check)
        version = ask_info(client) if check.asks_version else NOT_ASKED
        fits = vector_fits(check, VectorRead(answer, caps, version))
        return scripts_answered(cast('SearchClient', cast('object', client)), check) and fits

    def _vector_check(self, client: object) -> VectorCheck:
        """The check of the table's ``vector_search`` with ``client``, whose engine it reads the mapping of."""
        if self._vector_search is None:
            raise TypeError(
                'check_vector_search checks a table built with vector_search: pass vector_search=VectorSearch(field, '
                'dimensions) to SearchTable, or do not call it.'
            )
        return VectorCheck(self._index, self._vector_search, self._nested, engine_of(client))

    # -- building ---------------------------------------------------------------------------------------------------

    def _request(
        self,
        params: DTParams,
        limited: tuple[Mapping[str, object] | None, tuple[object, ...] | None, Vector | None, str | None],
        lists: Listing,
    ) -> _Request:
        """Both request bodies, built before either is sent: ``limited`` is the scope, the app's ranked list, its
        query vector, whose draw (``_nearest``) is built here too, and its query text, read in the draw.

        Raises:
            InvalidFilterError: the one of the user's mistakes that decides the answer, from the plan or from the
                clauses built here. It is raised in one place, once every clause is built. A page beyond the result
                window and too many rows for all rows are no raise: they are the last step of PRD-E3, decided once
                the counts have run first.
        """
        scope, ranked, vector, text = limited
        mistakes = Mistakes()
        request = plan(params, self._columns, describe, mistakes, ranked)
        limits = self._limits(scope)
        clauses = _built(request, mistakes, text)
        # The ranked list is a filter as any other, under every count but the total's (PRD-F48)
        listed = self._ranked_clauses(request)
        must = [*limits, *(clause for _, clause in clauses), *listed]
        drawn = (vector, text) != (None, None)
        counts_first, start, size = _paging(params, request, drawn, self._max_result_window)
        # A query vector or text filters: its count is the draw's, the total is counted, and so are the panes (PRD-F49,
        # PRD-F50, PRD-R8)
        filters = request.filtered or drawn
        apart = last_pane_apart(request, clauses)
        last_pane = None if apart is None else (apart[0], apart[1], all_of([*limits, *listed, *apart[2]]))
        nearest = None if not drawn else self._nearest((vector, text), must, last_pane, (request, lists))
        return _Request(
            search=self._search_body(request, all_of(must), start, size),
            **self._counting(params, request, limits, filters=filters, counts_first=counts_first),
            listing=lists,
            asked=clauses,
            last_pane=last_pane,
            ranked=request.ranked,
            by_rank=request.by_rank,
            nearest=nearest,
        )

    def _ranked_clauses(self, request: Plan) -> list[Query]:
        """The clause of the app's ranked list on the key's whole field, or none without one (PRD-F48)."""
        key = self._unique_key[0]
        return [] if request.ranked is None else [ranked_clause(whole_field(key), request.ranked)]

    def _search_body(self, request: Plan, query: Query, start: int, size: int) -> _SearchBody:
        """The page's search: the documents ``query`` matches from ``start``, ``size`` of them (all rows:
        ``_counted_page`` sets it from the filtered count), in the plan's order."""
        body: _SearchBody = {
            'query': query,
            'from': start,
            'size': size,
            'track_total_hits': True,
            # The id is in the hit, not in `_source`; the key is a column of another field, so the list is never empty
            '_source': [column.source for column in self._columns if column.source != DOCUMENT_ID],
            'sort': sort_entries(request, self._unique_key),
        }
        if needs_scores(request, self._unique_key):
            body['track_scores'] = True
        return body

    def _counting(
        self, params: DTParams, request: Plan, limits: Sequence[Query], *, filters: bool, counts_first: bool
    ) -> _Counting:
        """What the request counts: the total's body, under the limits alone, when it filters (else the filtered
        count answers it), the reversed sort of a page counted first (PRD-C10), the total's cache key (None: not
        cached), the lists' query and whether the counts of PRD-R8 are asked for."""
        limited = all_of(limits)
        return {
            'total_count': {'query': limited} if filters else None,
            'counts_first': counts_first,
            'flipped': sort_entries(request, self._unique_key, flip=True) if counts_first else [],
            'key': exact_json(limits) if self._total_cache is not None else None,
            'list_query': limited,
            'counts_asked': counts_asked(params, filtered=filters),
        }

    def _nearest(
        self,
        asked: tuple[Vector | None, str | None],
        must: Sequence[Query],
        last_pane: tuple[str, Query, Query] | None,
        shown: tuple[Plan, Listing],
    ) -> Nearest:
        """A query vector's draw under ``must``, every filter of the request, and, when ``searchPanesLast`` names a
        listed pane, that pane's own draw under ``last_pane``'s query without its selection (PRD-R8). ``shown`` is the
        plan, whose order says whether the rows come in the draw's order, and the lists the answer carries. A draw is
        sorted by the score and then the key, ascending as without an order (``sort_entries``); with a query text,
        ``asked``'s second half, each draw holds its text half too (``draw_of``)."""
        request, lists = shown
        key = sort_entries(replace(request, order=()), self._unique_key)
        vector, text = asked
        matched = None if text is None or self._full_text is None else text_query(self._full_text, text)
        within = all_of(must)
        last = None
        if last_pane is not None and last_pane[0] in lists.panes:
            pane, _, without = last_pane
            last = pane, draw_of(vector, matched, without, key, self._text_top_k), without
        return Nearest(draw_of(vector, matched, within, key, self._text_top_k), within, not request.order, last, vector)

    def _limits(self, scope: Mapping[str, object] | None) -> list[Query]:
        """The base filter and the scope, which ``_fetch`` copied, and which limit every count; an empty mapping is no
        clause, which OpenSearch would refuse."""
        return [dict(limit) for limit in (copied(self._base_filter), scope) if limit]

    def _limits_query(self, scope: Mapping[str, object] | None) -> Query:
        """The query of the base filter and the scope, the one option lists are read under (PRD-R8)."""
        return all_of(self._limits(scope))

    # -- running ----------------------------------------------------------------------------------------------------

    def _filtered(self, answer: Mapping[str, object]) -> int:
        if partial_answer(answer, index=self._index):
            raise PartialResultError(f'The search of {self._index} did not cover every shard.')
        total = cast('SearchAnswer', answer)['hits']['total']
        # track_total_hits asks for it exact (lower_bound catches a server that does not); an older engine may still
        # answer a bare number
        return int(total['value'] if isinstance(total, Mapping) else total)

    async def _total(self, waits: _Waits, request: _Request, filtered: int, cleared: int | None) -> int:
        """``recordsTotal``: ``filtered`` when the request filters nothing, else the store's, else a count of the
        limits. Every total not read from the store is written to it: the page's on each request that filters
        nothing, and a count's; not after a ``clear`` since ``cleared``."""
        body = request.total_count
        key = self._key(waits, request.key) if self._total_cache is not None else None
        if body is None:
            await keep_total(waits, self._total_cache, (key, filtered), cleared)
            return filtered

        async def count() -> int:
            return self._count(await waits.count(index=self._index, body=body))

        return await stored_total(waits, self._total_cache, key, count)

    def _key(self, waits: _Waits, sent: str | None, facts: str = '') -> str | None:
        """The cache key of what is ``sent`` (its exact JSON), whose documents (the app's ``cache_namespace``) and
        from which index, with ``facts`` that shape the answer; None without a name or an exact text, which is then not
        cached."""
        named = named_data(waits.namespace, self._index)
        if named is None or sent is None:
            return None
        for sending in (waits.client, getattr(waits.client, 'transport', waits.client)):
            if not sends_as_written(sending, _PACKAGES):
                return note_uncached(self._index, f'the class {type(sending).__name__} of your own')
        return cache_key('search', named, self._index, facts, sent)

    def _count(self, answer: Mapping[str, object]) -> int:
        if partial_answer(answer, index=self._index):
            raise PartialResultError(f'The count of {self._index} did not cover every shard.')
        return int(cast('CountAnswer', answer)['count'])

    def _counted_page(
        self, params: DTParams, request: _Request, total: int, filtered: int
    ) -> DTResponse | tuple[_SearchBody, bool]:
        """The search of a page the counts decide, and whether it is reversed; or, with no search, its answer: the
        empty page when ``start`` is at or past the end (PRD-C3 wins), else a refusal carrying the real counts, of all
        rows over their maximum or of a page in the middle beyond the window (PRD-C12).

        All rows are the ``filtered - start`` rows from ``start``, held to the smaller of the request's maximum and the
        window: as many as the window holds are always reached, the ordinary way or reversed, so all rows are never
        refused with the window's text, which sends the user to an earlier page they do not have. A page within the
        window is searched the ordinary way. One beyond it that the reverse sort reaches (PRD-C10): the rows ``start``
        to ``end - 1``, ``end`` being ``min(start + length, filtered)``, are the first ones of the flipped sort from
        position ``filtered - end``, and ``from`` plus ``size`` is ``filtered - start``, within the window."""
        if params.start >= filtered:
            return DTResponse(draw=params.draw, recordsTotal=total, recordsFiltered=filtered, data=[])
        maximum = min(params.max_length, self._max_result_window)
        if (refusal := too_many_rows(params, total, filtered, maximum)) is not None:
            return refusal
        length = _shown(params, filtered)
        if params.start + length <= self._max_result_window:  # only all rows: any other page is counted beyond it
            return {**request.search, 'size': length}, False
        if filtered - params.start <= self._max_result_window:
            end = min(params.start + length, filtered)
            body: _SearchBody = {
                **request.search,
                'from': filtered - end,
                'size': end - params.start,
                'sort': request.flipped,
            }
            return body, True
        beyond = mistake(
            'datatables_page_out_of_range',
            f'This table can be paged through its first and its last {self._max_result_window:,} rows only. Go to one '
            'of those pages, or narrow the search so fewer rows match.',
        )
        return refused_with_counts(params, beyond, total, filtered)

    async def _with_lists(
        self, response: DTResponse, request: _Request, waits: _Waits, drawn: Sequence[Document] = ()
    ) -> DTResponse:
        """``response`` with the option lists it carries (PRD-R8), read after the page; a refusal carries only
        ColumnControl's. A list the options cache holds is not searched for (PRD-C19). With a query vector the counts
        are taken within ``drawn``, the request's draw (``_pane_counts``)."""
        lists = request.listing.columns(refused=response.errorCode is not None)
        kept = await self._read(lists, request.list_query, waits)
        panes = request.listing.panes
        if panes and response.errorCode is None:
            counted = self._to_count(request, kept)
            counts: dict[str, KeptList] = {}
            if counted:
                counts = await self._pane_counts(counted, request, waits, drawn)
            response.searchPanes = option_lists(panes, kept, counts)
        return extension_lists(response, request.listing, kept)

    async def _read(self, columns: Sequence[Column], query: Query, waits: _Waits) -> dict[str, KeptList]:
        """Each column's list under ``query``, by its name: from the options cache, else in one search."""
        kept, missing = self._cached(columns, query, waits)
        if missing:
            body = list_body(missing, query, self._max_options)
            keys = {name: self._list_key(column, query, waits) for name, column in missing}  # before the lists are read
            kept |= self._lists(await waits.search(index=self._index, body=body), missing, keys)
        return kept

    async def _pane_counts(
        self, counted: Sequence[tuple[str, Column]], request: _Request, waits: _Waits, drawn: Sequence[Document]
    ) -> dict[str, KeptList]:
        """The counts of PRD-R8 for the ``counted`` columns, by key: in one search (``counts_body``); with a query
        vector each within a draw (``_nearest_counts``)."""
        if request.nearest is None:
            body = counts_body(counted, request.last_pane, request.search['query'], self._max_options)
            answer = await waits.search(index=self._index, body=body)
            return self._counts(answer, counted)
        return await self._nearest_counts(counted, request.nearest, waits, drawn)

    async def _nearest_counts(
        self, counted: Sequence[tuple[str, Column]], nearest: Nearest, waits: _Waits, drawn: Sequence[Document]
    ) -> dict[str, KeptList]:
        """The counts within a draw (PRD-R8): every column's within ``drawn``, the request's draw, but that of the pane
        ``searchPanesLast`` names, which takes its own draw without its selection, as on SQL."""
        pane, draw, without = nearest.last or ('', Draw(None, None), {})
        own, others = pane_apart(counted, pane)
        counts = await self._counted_within(others, within_draw(drawn, nearest.within), waits)
        if own:
            counts |= await self._counted_within(own, within_draw(await self._drawn(waits, draw), without), waits)
        return counts

    async def _counted_within(
        self, counted: Sequence[tuple[str, Column]], query: Query, waits: _Waits
    ) -> dict[str, KeptList]:
        """The counts of the ``counted`` columns under ``query``, in one search; none for no column."""
        if not counted:
            return {}
        answer = await waits.search(index=self._index, body=list_body(counted, query, self._max_options))
        return self._counts(answer, counted)

    def _to_count(self, request: _Request, kept: Mapping[str, KeptList]) -> list[tuple[str, Column]]:
        """The SearchPanes lists whose counts are read, by key: those whose column has a list in ``kept``, by its name,
        and none unless the request asks for counts (PRD-R8)."""
        if not request.counts_asked:
            return []
        return [(key, column) for key, column in request.listing.panes.items() if kept[column.name].entries is not None]

    def _counts(self, answer: Mapping[str, object], counted: Sequence[tuple[str, Column]]) -> dict[str, KeptList]:
        """The counts of the counts search's ``answer``, by key, as ``_lists`` reads a list; never cached. A column
        whose counts are over the cap gets no list."""
        if partial_answer(answer, index=self._index):
            raise PartialResultError(f'The option counts of {self._index} did not cover every shard.')
        return read_lists(aggregations_of(answer), counted, max_options=self._max_options, index=self._index)

    def _cached(
        self, columns: Sequence[Column], query: Query, waits: _Waits
    ) -> tuple[dict[str, KeptList], list[tuple[str, Column]]]:
        """The lists under ``query`` the options cache holds, by the column's name, and the other columns by theirs,
        which are searched for."""
        kept: dict[str, KeptList] = {}
        missing: list[tuple[str, Column]] = []
        for column in columns:
            if (found := self._stored_list(column, query, waits)) is None:
                missing.append((column.name, column))
            else:
                kept[column.name] = found
        return kept, missing

    def _stored_list(self, column: Column, query: Query, waits: _Waits) -> KeptList | None:
        """The column's list under ``query`` in the options cache; None without a cache, a key or a stored list."""
        key = self._list_key(column, query, waits)
        return None if key is None or self._options_cache is None else lists_of(self._options_cache).get(key)

    def _list_key(self, column: Column, query: Query, waits: _Waits) -> str | None:
        """The options cache's key of a column's list: the column's own list search under ``query``, the base filter
        and the scope, so two scopes never share a list (PRD-C19), and how the column reads its values; None without a
        cache, and where the search has no exact text."""
        if self._options_cache is None:
            return None
        body, facts = list_body((('', column),), query, self._max_options), (column.type, column.fold_case, column.many)
        key = self._key(waits, exact_json(body), repr((*facts, self._max_options)))
        return None if key is None else lists_of(self._options_cache).since_now(key)

    def _lists(
        self, answer: Mapping[str, object], lists: Sequence[tuple[str, Column]], keys: Mapping[str, str | None]
    ) -> dict[str, KeptList]:
        """The option lists of the list search's ``answer``, by key, each kept in the options cache under its
        one of ``keys``. Raises
        ``PartialResultError`` for an answer not known to cover every shard; an aggregation or a count missing from it
        raises ``KeyError``, never reads as none, unless the answer has no shard at all, where every list is empty.
        A list is kept once every list was read."""
        if partial_answer(answer, index=self._index):
            raise PartialResultError(f'The option lists of {self._index} did not cover every shard.')
        kept = read_lists(aggregations_of(answer), lists, max_options=self._max_options, index=self._index)
        if self._options_cache is not None:
            for key, _ in lists:
                if (stored := keys[key]) is not None:
                    lists_of(self._options_cache).put(stored, kept[key])
        return kept

    def _response(
        self, params: DTParams, answer: Mapping[str, object], total: int, filtered: int, *, reverse: bool = False
    ) -> DTResponse:
        hits = cast('SearchAnswer', answer)['hits']['hits']
        if reverse:  # a reversed page comes back from the end: the rows are shown in the order asked
            hits = hits[::-1]
        return DTResponse(draw=params.draw, recordsTotal=total, recordsFiltered=filtered, data=self._rows(hits))

    def _ranked_page(
        self, params: DTParams, answer: Mapping[str, object], counts: tuple[int, int], request: _Request
    ) -> DTResponse:
        """A page in a ranked list's order (PRD-O9), cut from the hits of its one search, which read the window from the
        first row: each hit at the lowest place among the keys the cluster reports it matched. More matches than the
        window, which takes a key several documents share, leave no page whose rows are known: refused with the counts
        (PRD-C12, #730), all rows over their maximum as any others (``_counted_page``)."""
        total, filtered = counts
        if (
            refusal := too_many_rows(params, total, filtered, min(params.max_length, self._max_result_window))
        ) is not None:
            return refusal
        if params.start < filtered and filtered > self._max_result_window:
            return refused_with_counts(params, self._unranked(), total, filtered)
        ranked = ranked_rows(
            cast('SearchAnswer', answer)['hits']['hits'], range(len(request.ranked or ())), first_place
        )
        data = self._rows(ranked[params.start : params.start + _shown(params, len(ranked))])
        return DTResponse(draw=params.draw, recordsTotal=total, recordsFiltered=filtered, data=data)

    def _unranked(self) -> InvalidFilterError:
        return mistake(
            'datatables_page_out_of_range',
            f'More than {self._max_result_window:,} rows match the ranked list, so they cannot be put in its order. '
            'Sort the table by a column, narrow the search so fewer rows match, or rank by a key that is unique in the '
            'index.',
        )

    def _rows(
        self, hits: Sequence[Hit], fields: Mapping[Document, Mapping[str, object]] | None = None
    ) -> list[dict[str, object]]:
        """The page's rows of ``hits``, in their order, each with its row fields (``fields`` holds those the fields
        search read, None for any other, #681), then shaped by the row hooks."""
        found = fields or {}
        return [self._row_hooks.apply({**self._row(hit), **found.get(document_of(hit), {})}) for hit in hits]

    def _row(self, hit: Hit) -> dict[str, object]:
        source = hit.get('_source') or {}
        shown = {
            column.name: hit.get(DOCUMENT_ID) if column.source == DOCUMENT_ID else values_at(source, column.source)
            for column in self._columns
        }
        return {**shown, **self._no_fields}


# -- the vector check's call of the client (PRD-D25) ---


def _ask_field_mapping(client: VectorMappingClient | AsyncVectorMappingClient, index: str, field: str) -> object:
    """Call ``client.indices.get_field_mapping`` for ``field``: on Elasticsearch with its defaults, which report the
    similarity a field leaves to the engine (``cosine``); on OpenSearch without, as its defaults report no space for
    such a field (``undefined``) and nothing else the check reads, and 2.19.7 answers them with a 404 for a field
    mapped by its length alone (MEASURED by CI, docs/databases.md)."""
    if is_elastic(client):
        indices = cast('DefaultsMappings', client.indices)
        return indices.get_field_mapping(index=index, fields=field, include_defaults=True)
    return cast('PlainMappings', client.indices).get_field_mapping(index=index, fields=field)


# -- rows and answers ---


def partial_answer(answer: object, *, index: str) -> bool:
    """Whether a search or count answer is not known to cover every shard, and so must not be shown as complete.

    Returns True for an unverifiable answer as well as a partial one. Partial: a shard failed, the search timed out
    (the server answers 200 with the shards that did answer), or a remote cluster gave no whole answer: it was
    skipped (``_clusters.skipped``, with ``skip_unavailable``), failed, answered in part or is still running
    (``failed``, ``partial``, ``running``, which Elasticsearch reports), or fewer than ``total`` are ``successful``.

    Unverifiable: ``_shards`` or its counts, or ``timed_out``, are missing or of the wrong type, or the answer is not a
    mapping and holds none in its ``body`` (elasticsearch-py's ``ObjectApiResponse`` does, and is read from it). It
    logs at ERROR when it returns True, with counts and names, never values. An answer with no shard at all (a pattern
    that matches no index) covers every shard there is: it returns False and logs one WARNING,
    ``opensearch_answer_no_shard``, naming the index. It is meant for the answers of ``search`` and ``count``.
    """
    answer = answer_body(answer)
    if not isinstance(answer, Mapping):
        log.error('opensearch_answer_unverifiable', extra={'index': index, 'unreadable': ['answer']})
        return True
    fields = cast('Mapping[str, object]', answer)
    counts = shard_counts(fields)
    if is_partial(fields, counts, index):
        return True
    if unreadable := unread_parts(fields, counts):
        log.error('opensearch_answer_unverifiable', extra={'index': index, 'unreadable': unreadable})
        return True
    if counts['total'] == 0:
        log.warning('opensearch_answer_no_shard', extra={'index': index})
    return False
