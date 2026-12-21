"""DataTables from an OpenSearch or Elasticsearch index, with the sync or the async client.

    reports = SearchTable('reports', [IndexColumn('title', text='text'), IndexColumn('id', text='keyword'),
                                      Column('created', type='date')], unique_key='id')
    response = await reports.fetch(params, AsyncOpenSearch(...))

Requests are plain bodies (``client.search(index=..., body=...)``): no DSL library is needed, and any client with
that call shape works: opensearch-py's and elasticsearch-py's (``datatables_backend.elasticsearch`` offers the same
names).
"""

from __future__ import annotations

from collections.abc import Awaitable
from collections.abc import Callable
from collections.abc import Collection
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from dataclasses import replace
import inspect
import logging
from typing import TYPE_CHECKING
from typing import Protocol
from typing import SupportsFloat
from typing import TypedDict
from typing import cast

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
from ._opensearch.clients import ask_info
from ._opensearch.clients import ask_info_async
from ._opensearch.clients import forbidden
from ._opensearch.clients import from_elasticsearch
from ._opensearch.clients import hit_id
from ._opensearch.clients import is_elastic
from ._opensearch.clients import is_partial
from ._opensearch.clients import lower_bound
from ._opensearch.clients import unread_parts
from ._opensearch.clients import whole_number
from ._opensearch.columns import DOCUMENT_ID
from ._opensearch.columns import IndexColumn
from ._opensearch.columns import NumberKind
from ._opensearch.columns import TextKind
from ._opensearch.columns import describe
from ._opensearch.columns import keyword_field
from ._opensearch.columns import type_of
from ._opensearch.columns import unlistable
from ._opensearch.declaration import check_number_kinds
from ._opensearch.declaration import check_orderable
from ._opensearch.declaration import check_unused_kinds
from ._opensearch.declaration import checked_key
from ._opensearch.declaration import held_column
from ._opensearch.lists import ListBody
from ._opensearch.lists import Terms
from ._opensearch.lists import bucket_value
from ._opensearch.mapping import ELASTIC_FIELD_CAPS_PRIVILEGE
from ._opensearch.mapping import FIELD_CAPS_PRIVILEGE
from ._opensearch.mapping import FieldCaps
from ._opensearch.mapping import index_mismatch
from ._opensearch.mapping import key_mismatch
from ._opensearch.mapping import keyword_mismatch
from ._opensearch.mapping import list_mismatch
from ._opensearch.mapping import sort_mismatch
from ._opensearch.mapping import type_mismatch
from ._opensearch.query import Query
from ._opensearch.query import all_of
from ._opensearch.query import any_of
from ._opensearch.query import compile_node
from ._opensearch.query import empty_option
from ._opensearch.query import sort_entries
from ._opensearch.ranked import first_place
from ._opensearch.ranked import ranked_clause
from ._opensearch.ranked import ranked_key
from ._opensearch.vector import LOST_DOCUMENTS
from ._opensearch.vector import Draw
from ._opensearch.vector import Nearest
from ._opensearch.vector import Vector
from ._opensearch.vector import check_nested
from ._opensearch.vector import draw_of
from ._opensearch.vector import engine_full_text
from ._opensearch.vector import engine_vector
from ._opensearch.vector import text_query
from ._opensearch.vector import within_ids
from ._opensearch.vector_check import ELASTICSEARCH
from ._opensearch.vector_check import NOT_ASKED
from ._opensearch.vector_check import OPENSEARCH
from ._opensearch.vector_check import UNCHECKED
from ._opensearch.vector_check import Engine
from ._opensearch.vector_check import engine_of
from ._opensearch.vector_check import parent_paths
from ._opensearch.vector_check import path_findings
from ._opensearch.vector_check import shape_text
from ._opensearch.vector_check import unreported_by_index
from ._opensearch.vector_check import vector_mappings
from ._opensearch.vector_check import vector_mismatch
from ._opensearch.vector_check import vector_shape
from ._opensearch.vector_check import version_warning
from ._plan import MAX_OPTIONS
from ._plan import Counted
from ._plan import Filter
from ._plan import Group
from ._plan import Listing
from ._plan import Mistakes
from ._plan import Plan
from ._plan import check_declaration
from ._plan import check_max_options
from ._plan import check_options
from ._plan import check_query_text
from ._plan import check_searchbuilder_options
from ._plan import check_single_values
from ._plan import counts_asked
from ._plan import draw_window
from ._plan import extension_lists
from ._plan import fused
from ._plan import kept_list
from ._plan import last_pane_apart
from ._plan import listing
from ._plan import lost_rows
from ._plan import mistake
from ._plan import option_lists
from ._plan import plan
from ._plan import query_vector
from ._plan import ranked_key_column
from ._plan import ranked_keys
from ._plan import ranked_rows
from ._plan import read_query_text
from ._plan import refused
from ._plan import refused_with_counts
from ._plan import too_many_rows
from ._plan import value_at
from .cache import AsyncTotalStore
from .cache import AsyncWaits
from .cache import KeptList
from .cache import OptionsCache
from .cache import SyncWaits
from .cache import TotalStore
from .cache import cache_identity
from .cache import cache_key
from .cache import check_at_least_one
from .cache import check_cache_namespace
from .cache import check_options_cache
from .cache import check_total_cache
from .cache import drive
from .cache import exact_json
from .cache import lists_of
from .cache import require_sync_store
from .cache import stored_total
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
#: The aggregation of the counts search that holds the selection of the pane changed last (PRD-R8)
_SELECTED = 'selected'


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


def _ask_field_caps(client: MappingClient | AsyncMappingClient, index: str, fields: list[str]) -> object:
    """Call ``client.field_caps`` for ``fields`` with ``include_unmapped``, without which OpenSearch leaves out the
    ``unmapped`` entry of a field some indices do not map (MEASURED by CI on 3.10.0 and 2.19.7, #418), which the key is
    checked for. It is asked with keywords when its signature declares ``fields`` (elasticsearch-py, where one
    comma-joined string would be one field name), else through ``params`` (opensearch-py, and a client written for
    1.0)."""
    if 'fields' in inspect.signature(client.field_caps).parameters:
        return cast('SyncFieldsCaps', client).field_caps(index=index, fields=fields, include_unmapped=True)
    params = {'fields': ','.join(fields), 'include_unmapped': 'true'}
    return cast('SyncParamsCaps', client).field_caps(index=index, params=params)


class _SyncOS(SyncWaits):
    """``fetch_sync``'s client in the one flow: each call answers at once."""

    def __init__(self, client: SearchClient, namespace: str | None = None) -> None:
        self.client: SearchClient = client
        self.namespace: str | None = namespace

    @property
    def identity(self) -> str | None:
        """Whose documents a cache key is of: the app's ``cache_namespace``, else this client (PRD-C15); None for a
        client no weak reference can follow, which then reads and keeps nothing in a cache."""
        return cache_identity(self.namespace, self.client)

    async def search(self, *, index: str, body: Mapping[str, object]) -> Mapping[str, object]:
        answer = self.client.search(index=index, body=cast('dict[str, object]', body))
        return cast('Mapping[str, object]', answer_body(answer))

    async def count(self, *, index: str, body: Mapping[str, object]) -> Mapping[str, object]:
        answer = self.client.count(index=index, body=cast('dict[str, object]', body))
        return cast('Mapping[str, object]', answer_body(answer))


class _AsyncOS(AsyncWaits):
    """``fetch``'s client in the one flow: each call is awaited."""

    def __init__(self, client: AsyncSearchClient, namespace: str | None = None) -> None:
        self.client: AsyncSearchClient = client
        self.namespace: str | None = namespace

    @property
    def identity(self) -> str | None:
        """As ``_SyncOS.identity``."""
        return cache_identity(self.namespace, self.client)

    async def search(self, *, index: str, body: Mapping[str, object]) -> Mapping[str, object]:
        answer = await self.client.search(index=index, body=cast('dict[str, object]', body))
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
    {'query': Query, 'from': int, 'size': int, 'track_total_hits': bool, '_source': list[str], 'sort': list[Query]},
)


class _CountBody(TypedDict):
    query: Query


@dataclass(frozen=True)
class _Request:
    search: _SearchBody
    count: _CountBody | None  # None: nothing filters, so the filtered count is the total
    #: The counts run first (PRD-C11): the page is past the result window, or all rows (`length` -1) are asked for,
    #: which the filtered count sizes
    counted: bool
    flipped: list[Query]  # the sort of a reversed page (PRD-C10), if counted
    #: The exact JSON of the total's count (the base filter and this request's scope), which the total cache's key is
    #: built from. It belongs to the request, since two async requests of one table run half way together. None: not
    #: cached (no cache, or no exact text)
    key: str | None
    #: Every list the answer carries (PRD-R8)
    listing: Listing
    #: The query every list is read under: the base filter and the scope
    list_query: Query
    #: The counts of PRD-R8 are asked for and can differ from the totals
    counts_asked: bool
    #: The pane ``searchPanesLast`` names, by key, the clause of its selection, which its own list's counts leave out,
    #: and the search's query without it; None when it names no pane holding a value
    last_pane: tuple[str, Query, Query] | None
    #: The app's ranked list, each key once (PRD-F48): its search reads the window from the first row, and the page is
    #: cut from it; None without one
    ranked: tuple[object, ...] | None = None
    #: The rows come in the list's order (PRD-O9)
    by_rank: bool = False
    #: The query vector's draw (PRD-F49); None without one
    nearest: Nearest | None = None

    @property
    def filtered_count(self) -> _CountBody:
        """The count of the search's own query: the filtered set, exact where a search's total may be a lower bound."""
        return {'query': self.search['query']}


class _Counting(TypedDict):
    """The parts of ``_Request`` that say what is counted (``SearchTable._counting``)."""

    count: _CountBody | None
    counted: bool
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


def _paging(params: DTParams, request: Plan, drawn: bool, window: int) -> tuple[bool, int, int]:
    """Whether the counts run first, and the page's ``from`` and ``size``. The counts run first for a page past the
    result window or all rows (``length`` -1), the last step of PRD-E3, so any other mistake won (PRD-C10, PRD-C11);
    not for a draw, whose count is its own. A ranked list reads the window from the first row, and its page is cut from
    that (``_response``), so none is counted."""
    if request.ranked is not None:
        return False, 0, window
    within = params.length != ALL_ROWS and params.start + params.length <= window
    return not (drawn or within), params.start, params.length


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
        max_result_window: The index's ``max_result_window``. A page beyond it that ends within that many rows of
            the last row is read by a reversed sort after the counts (PRD-C10); any other is refused with the real
            counts, or answered empty when ``start`` is past the last row. Raises ``TypeError`` or ``ValueError``
            unless a whole number of at least 1.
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
            mapping's (``check_vector_search`` compares them; the mapping's space ranks). ``TypeError`` unless a
            ``VectorSearch`` or None; ``ValueError`` when it sets ``max_exact_rows`` or ``extension_schema``, sets
            ``vector_type='halfvec'``, names ``_id``, or has a ``top_k`` above ``max_result_window``.
        full_text_search: The index's full-text ranking, a ``FullTextSearch`` beside ``vector_search``, whose ranking
            of a ``query_text`` passed to ``fetch`` is fused with the nearest documents (PRD-F50). Its ``query`` takes
            the text and returns a query, which the text half puts in ``bool.must`` beside the request's filters in
            ``bool.filter``; it is called here once, with a text of its own, to check that. Raises ``TypeError`` unless
            a ``FullTextSearch`` or None, beside no ``vector_search``, or when its ``query`` raises or returns no
            mapping.
        nested_vectors: The ``nested`` field that holds the documents' vectors, any number per document, whose path
            ``vector_search``'s ``field`` is under (``'chunks'`` for ``'chunks.embedding'``, PRD-D26): a document's
            distance is that of its nearest vector. On OpenSearch the draw is a ``nested`` query around the ``knn``
            query; on Elasticsearch it changes no request and tells the check what the mapping must hold. Raises
            ``TypeError`` unless a ``str`` or None, or beside no ``vector_search``, and ``ValueError`` when empty or
            when ``field`` is not under it.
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
        nested_vectors: str | None = None,
    ) -> None:
        self._options_cache: OptionsCache | None = check_options_cache(options_cache)
        self._searchbuilder_options: bool = check_searchbuilder_options(searchbuilder_options)
        self._index: str = index
        self._columns: tuple[Column, ...] = tuple(held_column(column) for column in columns)
        self._base_filter: dict[str, object] | None = dict(base_filter) if base_filter else None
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
        self._nested: str | None = check_nested(nested_vectors, self._vector_search)
        self._full_text: FullTextSearch[Mapping[str, object]] | None = engine_full_text(
            full_text_search, self._vector_search
        )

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
        Column hooks do not apply to it. ``None``, and an empty mapping, add nothing. Requests with equal scopes may
        share a cached total; those with different ones never do (PRD-C15).

        A mistake the user can fix is answered with its ``errorCode`` (see ``DTResponse``) and logged once; only a
        page beyond the result window and a request for all rows (``length`` -1) send anything first, the counts of
        PRD-C11, and then the search the filtered count sizes, a reversed one for a page near the end, none for a
        refusal or the empty page. All rows are answered when they are at most the smaller of the ``max_length`` the
        request was read with and ``max_result_window``, and otherwise refused with ``page_out_of_range`` and the
        counts. Any other failure raises, a partial
        answer as ``PartialResultError``.

        ``ranked`` is a list of row keys, best first, such as a semantic search or a k-NN query answers: the documents
        are those whose unique key it holds, together with every other filter, and with no applied order they come in
        the list's order (PRD-F48, PRD-O9). It is a filter, so ``recordsTotal`` and both caches' keys do not change.
        The key column's declared type decides a key's kind: a ``str`` for a string column, matched on its keyword
        field, an ``int`` within its kind's range for a number column of a whole-number kind (``byte`` to
        ``unsigned_long``). Each key is a ``term`` clause of its own, and a document ranks at the first place of a key
        the cluster reports it matched, whatever its ``_source`` holds. The search reads the matching documents from
        the first, at most ``max_result_window`` of them, and the page is cut from those; no count runs first. At most
        256 different keys, each taking one condition of the request's budget. A key is compared as it is stored,
        never through the column's ``search_value``.

        ``query_vector`` is a vector, such as a model makes of the user's words, on a table built with
        ``vector_search``: the documents are at most ``top_k`` of those every other filter leaves, the engine's nearest
        to it by the mapping's space, and with no applied order they come nearest first, a tie broken by the key
        (PRD-F49, PRD-O10, PRD-C21). It is a filter, so ``recordsTotal`` and the caches' keys do not change, and
        ``recordsFiltered`` is the number of hits kept. One search draws them, every filter inside its ``knn`` clause;
        the page and the counts find them again by ``_id`` under the same filters. It is checked as ``SQLTable.fetch``
        checks it, before any request; the draw takes the form of the engine the client serves.

        ``query_text`` is the user's text beside the vector, on a table built with ``full_text_search``: the documents
        are at most ``top_k``, the best when the text's matches and the nearest documents are fused by reciprocal rank,
        each half under every filter (PRD-F50, PRD-O11). It is read and refused as ``SQLTable.fetch`` reads it.

        Raises:
            TypeError: ``cache_namespace`` is not a ``str``; or ``ranked`` is given for a key column of another type
                (a float kind, ``scaled_float``, a number column that declares no kind, a date, a boolean), or is no
                sequence, is text or bytes, or holds a key that is None or of another kind than the key column's (a
                ``bool``, a ``uuid.UUID``, a ``float``, a ``Decimal`` among them).
            ValueError: ``cache_namespace`` is empty; or ``ranked`` holds a whole number outside the key column's
                kind's range, or text that does not encode as UTF-8, or more than 256 different keys or more than
                ``max_result_window``; or the table's unique key has several columns; or ``query_vector`` is
                refused as ``SQLTable.fetch`` refuses it; or ``query_text`` is given for a table without
                ``full_text_search``, without ``query_vector``, beside ``ranked``, or is no ``str``.
        """
        text = self._query_text(query_text, query_vector, ranked)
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
        lists = listing(params, self._columns, builder=self._searchbuilder_options)
        try:
            request = self._request(params, (scope, *beside), lists)
        except InvalidFilterError as found:
            kept = await self._read(lists.columns(refused=True), self._limits_query(scope), waits)
            return extension_lists(refused(params, found), lists, kept)
        if request.nearest is not None:
            return await self._fetch_nearest(params, request, request.nearest, waits)
        if request.counted:
            return await self._fetch_counted(params, request, waits)
        return await self._fetch_within(params, request, waits)

    async def _fetch_counted(self, params: DTParams, request: _Request, waits: _Waits) -> DTResponse:
        """A page the counts decide: the filtered count runs first, and the total's when ``_total`` needs one
        (PRD-C11). Then comes the search they size (``_counted_page``) or, when there is none, its answer."""
        filtered = self._count(await waits.count(index=self._index, body=request.filtered_count))
        total = await self._total(waits, request, filtered)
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
        answer = await waits.search(index=self._index, body=request.search)
        filtered = self._filtered(answer)
        if lower_bound(answer):
            filtered = self._count(await waits.count(index=self._index, body=request.filtered_count))
        total = await self._total(waits, request, filtered)
        if request.ranked is None:
            response = self._response(params, answer, total, filtered)
        else:  # all rows of a list are refused over the maximum as any others (`_counted_page`)
            maximum = min(params.max_length, self._max_result_window)
            response = too_many_rows(params, total, filtered, maximum) or self._ranked_response(
                params, answer, (total, filtered), request
            )
        return await self._with_lists(response, request, waits)

    async def _fetch_nearest(self, params: DTParams, request: _Request, nearest: Nearest, waits: _Waits) -> DTResponse:
        """A query vector's page (PRD-F49, PRD-C21): the draw first, whose hits are the rows kept and their count; then
        the total (``_total``), the page, which finds the draw's ids again under the request's filters, and the lists.
        All rows are refused over the maximum as any others (``_counted_page``)."""
        drawn = await self._drawn(waits, nearest.draw)
        total = await self._total(waits, request, len(drawn))
        maximum = min(params.max_length, self._max_result_window)
        response = too_many_rows(params, total, len(drawn), maximum)
        if response is None:
            rows = await self._nearest_page(params, request, nearest, drawn, waits)
            response = DTResponse(draw=params.draw, recordsTotal=total, recordsFiltered=len(drawn), data=rows)
        return await self._with_lists(response, request, waits, drawn)

    async def _drawn(self, waits: _Waits, draw: Draw) -> list[str]:
        """The ids a draw keeps: its nearest documents' (``_hit_ids``), fused with its text half's matches when there
        is a query text (PRD-F50)."""
        nearest, matched = draw
        ids = await self._hit_ids(waits, nearest, 'nearest documents')
        if matched is None:
            return ids
        return fused(ids, await self._hit_ids(waits, matched, 'text matches'), cast('int', nearest['size']))

    async def _hit_ids(self, waits: _Waits, body: Query, what: str) -> list[str]:
        """The ids of a search's hits, in its order (PRD-F49): never its ``hits.total``, which counts about ``k`` per
        shard on a ``knn`` search (decision 029)."""
        hits = self._hits(await waits.search(index=self._index, body=body), what)
        return [hit_id(hit) for hit in hits]

    def _hits(self, answer: Mapping[str, object], what: str) -> list[Hit]:
        """The hits of a search's ``answer`` of ``what``; ``PartialResultError`` unless it covers every shard."""
        if partial_answer(answer, index=self._index):
            raise PartialResultError(f'The search of the {what} of {self._index} did not cover every shard.')
        return cast('SearchAnswer', answer)['hits']['hits']

    async def _nearest_page(
        self, params: DTParams, request: _Request, nearest: Nearest, drawn: Sequence[str], waits: _Waits
    ) -> list[dict[str, object]]:
        """The page of a query vector's documents (PRD-F49): in the draw's order the search finds the window's ids and
        the hits are put in the draw's order; under an applied order it finds every id of the draw, sorted, and cuts
        its own window. A page that finds fewer documents than the window's ids logs ``lost_rows``."""
        shown = (params.start, len(drawn) - params.start if params.length == ALL_ROWS else params.length)
        window = draw_window(drawn, shown, by_rank=True)
        if not window:
            return []
        body: _SearchBody = {
            **request.search,
            'query': within_ids(draw_window(drawn, shown, by_rank=nearest.by_rank), nearest.within),
            'from': 0 if nearest.by_rank else params.start,
            'size': len(window),
            'track_total_hits': False,
        }
        hits = self._hits(await waits.search(index=self._index, body=body), 'nearest page')
        if nearest.by_rank:
            hits = ranked_rows(hits, window, hit_id)
        if len(hits) < len(window):
            lost_rows(len(window) - len(hits), DOCUMENT_ID, LOST_DOCUMENTS)
        return [self._row_hooks.apply(self._row(hit)) for hit in hits]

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
        text = self._query_text(query_text, query_vector, ranked)
        vector = self._query_vector(query_vector, ranked, client)
        keys = self._ranked(ranked)
        waits = _SyncOS(client, check_cache_namespace(cache_namespace))
        return drive(self._fetch(params, waits, scope, (keys, vector, text)))

    def _query_text(self, text: object, vector: object, ranked: object) -> str | None:
        """The app's query text, fused with its query vector (PRD-F50): the app's mistakes raise here, the user's are
        answered (``_request``)."""
        declared = self._full_text is not None
        return read_query_text(text, declared=declared, vector=vector is not None, ranked=ranked is not None)

    def _query_vector(self, vector: object, ranked: object, client: object) -> Vector | None:
        """The app's query vector as floats, with the table's declaration and whether the client serves
        Elasticsearch, whose draw has its own form (PRD-F49, ``_knn``)."""
        if vector is None:
            return None
        declaration, floats = query_vector(vector, self._vector_search, ranked=ranked is not None)
        return Vector(declaration, floats, elastic=is_elastic(client), nested=self._nested)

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
        try:
            answer = await cast('Awaitable[object]', _ask_field_caps(client, self._index, self._mapped_fields()))
        except Exception as error:
            if not forbidden(error):
                raise
            return self._not_checked(error)
        return self._fits(answer)

    def check_mapping_sync(self, client: MappingClient, /) -> bool:
        """``check_mapping`` with a sync client (``OpenSearch`` or ``Elasticsearch``)."""
        try:
            answer = _ask_field_caps(client, self._index, self._mapped_fields())
        except Exception as error:
            if not forbidden(error):
                raise
            return self._not_checked(error)
        return self._fits(answer)

    async def check_vector_search(self, client: AsyncVectorMappingClient, /) -> bool:
        """Check, reading the mapping with an async client, that the index can answer the table's ``vector_search``
        and that the mapping agrees with it (PRD-D25): optional, at start-up, and nothing else depends on it. One
        ``indices.get_field_mapping`` call reads the vector field in every index ``index`` names; for a dotted field
        one ``field_caps`` call, when the client has it, reads the types of the object fields on its path against
        ``nested_vectors`` (PRD-D26); with ``nested_vectors`` on OpenSearch one ``info()`` call reads the server's
        version, as before 3.5.0 a nested search finds no row under a filter other than exact values. A WARNING is
        logged for each finding that leaves something unchecked, before any raise.

        Returns:
            False when it logged a WARNING (the server refused a call with a 403, a mapping reports no space or no
            dimension, which is then not checked, the client has no ``field_caps`` for a dotted field's path, on
            Elasticsearch the path contradicts ``nested_vectors``, or with ``nested_vectors`` on OpenSearch the
            server runs a version before 3.5.0 or its version could not be read), True when it found nothing.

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
        declaration, engine = self._vector_declared(), engine_of(client)
        try:
            answer = await cast('Awaitable[object]', _ask_field_mapping(client, self._index, declaration.field))
        except Exception as error:
            if not forbidden(error):
                raise
            return self._vector_not_checked(engine)
        caps = await self._path_caps_async(client, declaration.field, engine)
        version = NOT_ASKED
        if self._nested is not None and engine is OPENSEARCH:
            version = await ask_info_async(client)
        return self._vector_fits(engine, declaration, answer, caps, version)

    def check_vector_search_sync(self, client: VectorMappingClient, /) -> bool:
        """``check_vector_search`` with a sync client (``OpenSearch``).

        Returns:
            As ``check_vector_search`` returns.

        Raises:
            TypeError: as ``check_vector_search`` raises it.
            SchemaError: as ``check_vector_search`` raises it.
        """
        declaration, engine = self._vector_declared(), engine_of(client)
        try:
            answer = _ask_field_mapping(client, self._index, declaration.field)
        except Exception as error:
            if not forbidden(error):
                raise
            return self._vector_not_checked(engine)
        caps = self._path_caps(client, declaration.field, engine)
        version = ask_info(client) if self._nested is not None and engine is OPENSEARCH else NOT_ASKED
        return self._vector_fits(engine, declaration, answer, caps, version)

    def _vector_declared(self) -> VectorSearch:
        """The table's ``vector_search``, which the check reads the mapping for."""
        if self._vector_search is None:
            raise TypeError(
                'check_vector_search checks a table built with vector_search: pass vector_search=VectorSearch(field, '
                'dimensions) to SearchTable, or do not call it.'
            )
        return self._vector_search

    def _vector_not_checked(self, engine: Engine) -> bool:
        """Log that the server refused (403) to read the vector field's mapping, naming the index and the privilege
        ``engine`` asks for it."""
        log.warning(
            'datatables_vector_search_check: the server refused (403) to read the mapping of "%s", so vector_search '
            'is not checked against it. The user may lack %s, or may not reach that index.',
            self._index,
            engine.privilege,
            extra={'index': self._index, 'privilege': engine.privilege},
        )
        return False

    def _path_caps(self, client: object, field: str, engine: Engine) -> object:
        """The ``field_caps`` answer on the object fields of a dotted ``field``'s path (PRD-D26): None for a field
        without a dot, ``UNCHECKED`` when they cannot be read (``_path_asked``, ``_path_refused``)."""
        if not (parents := parent_paths(field)):
            return None
        if (asked := self._path_asked(client, parents)) is None:
            return UNCHECKED
        try:
            return asked()
        except Exception as error:
            return self._path_refused(error, engine)

    async def _path_caps_async(self, client: object, field: str, engine: Engine) -> object:
        """``_path_caps`` with an async client."""
        if not (parents := parent_paths(field)):
            return None
        if (asked := self._path_asked(client, parents)) is None:
            return UNCHECKED
        try:
            return await cast('Awaitable[object]', asked())
        except Exception as error:
            return self._path_refused(error, engine)

    def _path_asked(self, client: object, parents: list[str]) -> Callable[[], object] | None:
        """The call that reads the types of a dotted vector field's ``parents`` with the client's ``field_caps``
        (PRD-D26); None, after a WARNING that the path is not checked, for a client without it."""
        if not callable(getattr(client, 'field_caps', None)):
            log.warning(
                'datatables_vector_search_check: the client has no field_caps, so the path of the vector field in '
                '"%s" is not checked: on OpenSearch a nested field on it needs nested_vectors.',
                self._index,
                extra={'index': self._index},
            )
            return None
        # an object field is answered only under a pattern: `chunks` alone gets no entry (MEASURED on 3.10.0, #615)
        return lambda: _ask_field_caps(cast('MappingClient', client), self._index, [f'{parents[0]}*'])

    def _path_refused(self, error: Exception, engine: Engine) -> object:
        """``UNCHECKED`` after a WARNING when the server refused (403) to read the path's types, which leaves the
        rest of the check to run; any other error is raised."""
        if not forbidden(error):
            raise error
        privilege = ELASTIC_FIELD_CAPS_PRIVILEGE if engine is ELASTICSEARCH else FIELD_CAPS_PRIVILEGE
        log.warning(
            'datatables_vector_search_check: the server refused (403) to read the field types of "%s", so the path of '
            'the vector field is not checked. The user may lack %s.',
            self._index,
            privilege,
            extra={'index': self._index, 'privilege': privilege},
        )
        return UNCHECKED

    def _vector_fits(
        self, engine: Engine, declaration: VectorSearch, answer: object, caps: object, version: object
    ) -> bool:
        """Log each WARNING of the mapping's ``answer``, for a dotted field of its path's types in ``caps``
        (``path_findings``; ``UNCHECKED`` when they could not be read, None for a field without a path), and under
        ``nested_vectors`` on OpenSearch of the server's ``version`` (``version_warning``), then raise
        ``SchemaError`` listing every finding against ``declaration``; True when there is neither."""
        mappings = vector_mappings(answer, declaration.field)
        if not mappings:
            raise SchemaError(
                f'No index matches "{self._index}", so its vector field cannot be checked. Name an index, an alias or '
                'a pattern that matches one.'
            )
        errors = self._vector_errors(engine, declaration, mappings)
        unchecked = unreported_by_index(engine, declaration.field, mappings)
        mapped = {index for index, mapping in mappings.items() if mapping is not None}
        path_errors, path_warnings = path_findings(engine, declaration, (self._nested, mapped), caps)
        errors.extend(path_errors)
        if (older := version_warning(version)) is not None:
            path_warnings.append(older)
        for warning in path_warnings:
            log.warning('datatables_vector_search_check: %s', warning, extra={'vector_field': declaration.field})
        if errors:
            listed = '\n'.join(f'- {problem}' for problem in errors)
            raise SchemaError(f'The mapping of "{self._index}" does not fit vector_search:\n{listed}')
        return not unchecked and not path_warnings and caps is not UNCHECKED

    def _vector_errors(
        self, engine: Engine, declaration: VectorSearch, mappings: Mapping[str, Mapping[str, object] | None]
    ) -> list[str]:
        """Every finding against ``declaration`` in the vector field's ``mappings``, by index, and one for a field
        mapped two ways across them."""
        errors = [
            problem
            for index, mapping in mappings.items()
            for problem in vector_mismatch(engine, declaration, index, mapping)
        ]
        if len({vector_shape(engine, mapping) for mapping in mappings.values()}) > 1:
            each = '; '.join(f'"{index}" {shape_text(engine, mapping)}' for index, mapping in mappings.items())
            errors.append(
                f'"{declaration.field}" is mapped two ways across the indices of "{self._index}" ({each}): map it '
                'alike in each.'
            )
        return errors

    def _checked(self) -> list[Column]:
        """The columns whose field a query reaches: by a filter, an order or the key. One for the document id is
        held unsearchable and unorderable, so it is never among them."""
        return [
            column
            for column in self._columns
            if column.searchable or describe(column).orderable or column in self._unique_key
        ]

    def _mapped_fields(self) -> list[str]:
        """The fields the check asks about, each once: each checked column's field and the keyword sub-field of a
        ``text+keyword`` one."""
        fields = [
            field for column in self._checked() for field in (column.source, keyword_field(column)) if field is not None
        ]
        return list(dict.fromkeys(fields))

    def _not_checked(self, refusal: Exception) -> bool:
        """Log that the check could not run, naming the privilege of the server that refused: Elasticsearch's when
        elasticsearch-py raised the refusal, else OpenSearch's. Elasticsearch's 403 carries no ``x-elastic-product``
        header (MEASURED 2026-12-17 on 9.5.7 with security on), so the client's error decides: elasticsearch-py
        serves only Elasticsearch (it refuses another server's first 2xx answer, READ). The server's reason is not
        logged: it holds the user's name."""
        elastic = type(refusal).__module__.partition('.')[0] == 'elasticsearch'
        privilege = ELASTIC_FIELD_CAPS_PRIVILEGE if elastic else FIELD_CAPS_PRIVILEGE
        log.warning(
            'datatables_mapping_not_checked: the server refused (403) to read the field types of "%s", so the '
            'declaration is not checked against its mapping. The user may lack %s, or may not reach that index.',
            self._index,
            privilege,
            extra={'index': self._index, 'privilege': privilege},
        )
        return False

    def _fits(self, answer: object) -> bool:
        """Raise ``SchemaError`` listing every column whose field does not fit it; True when none. An answer from
        Elasticsearch lets a ``wildcard`` field sort (``sort_mismatch``)."""
        elastic = from_elasticsearch(answer)
        answer = cast('Mapping[str, object]', answer_body(answer))
        if not answer.get('indices'):
            raise SchemaError(
                f'No index matches "{self._index}", so its mapping cannot be checked. Name an index, an alias or a '
                'pattern that matches one.'
            )
        fields = cast('FieldCaps', answer.get('fields') or {})
        found = [
            problem for column in self._checked() if (problem := self._mismatch(column, fields, elastic)) is not None
        ]
        if found:
            listed = '\n'.join(f'- {problem}' for problem in found)
            raise SchemaError(f'The mapping of "{self._index}" does not fit the declaration:\n{listed}')
        return True

    def _mismatch(self, column: Column, fields: FieldCaps, elastic: bool) -> str | None:
        """What does not fit between ``column`` and the mapping of its field, or None: the type first, then the
        keyword sub-field of a ``text+keyword`` column, then whether a filter can search it, then whether an order or
        the key can sort by it (``elastic``: the answer is Elasticsearch's)."""
        return (
            type_mismatch(column, fields, key=column in self._unique_key)
            or keyword_mismatch(column, fields)
            or index_mismatch(column, fields)
            or sort_mismatch(column, fields, key=column in self._unique_key, elastic=elastic)
            or key_mismatch(column, fields, key=column in self._unique_key)
            or list_mismatch(column, fields)
        )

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
        counted, start, size = _paging(params, request, vector is not None, self._max_result_window)
        # A query vector filters: its count is the draw's, the total is counted, and so are the panes (PRD-F49, PRD-R8)
        filters = request.filtered or vector is not None
        apart = last_pane_apart(request, clauses)
        last_pane = None if apart is None else (apart[0], apart[1], all_of([*limits, *listed, *apart[2]]))
        nearest = None if vector is None else self._nearest((vector, text), must, last_pane, (request, lists))
        return _Request(
            search=self._search_body(request, all_of(must), start, size),
            **self._counting(params, request, limits, filters=filters, counted=counted),
            listing=lists,
            last_pane=last_pane,
            ranked=request.ranked,
            by_rank=request.by_rank,
            nearest=nearest,
        )

    def _ranked_clauses(self, request: Plan) -> list[Query]:
        """The clause of the app's ranked list on the key's whole field, or none without one (PRD-F48)."""
        key = self._unique_key[0]
        return [] if request.ranked is None else [ranked_clause(keyword_field(key) or key.source, request.ranked)]

    def _search_body(self, request: Plan, query: Query, start: int, size: int) -> _SearchBody:
        """The page's search: the documents ``query`` matches from ``start``, ``size`` of them (all rows:
        ``_counted_page`` sets it from the filtered count), in the plan's order."""
        return {
            'query': query,
            'from': start,
            'size': size,
            'track_total_hits': True,
            # The id is in the hit, not in `_source`; the key is a column of another field, so the list is never empty
            '_source': [column.source for column in self._columns if column.source != DOCUMENT_ID],
            'sort': sort_entries(request, self._unique_key),
        }

    def _counting(
        self, params: DTParams, request: Plan, limits: Sequence[Query], *, filters: bool, counted: bool
    ) -> _Counting:
        """What the request counts: the filtered count's body when it filters (else the total answers it), the reversed
        sort of a page counted first (PRD-C10), the total's cache key (None: not cached), the lists' query and whether
        the counts of PRD-R8 are asked for."""
        limited = all_of(limits)
        return {
            'count': {'query': limited} if filters else None,
            'counted': counted,
            'flipped': sort_entries(request, self._unique_key, flip=True) if counted else [],
            'key': exact_json(limits) if self._total_cache is not None else None,
            'list_query': limited,
            'counts_asked': counts_asked(params, filtered=filters),
        }

    def _nearest(
        self,
        asked: tuple[Vector, str | None],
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
            last = pane, draw_of(vector, matched, without, key), without
        return Nearest(draw_of(vector, matched, within, key), within, not request.order, last)

    def _limits(self, scope: Mapping[str, object] | None) -> list[Query]:
        """The base filter and the scope, which limit every count; an empty mapping is no clause, which OpenSearch would
        refuse."""
        return [limit for limit in (self._base_filter, dict(scope) if scope else None) if limit]

    def _limits_query(self, scope: Mapping[str, object] | None) -> Query:
        """The query of the base filter and the scope, the one option lists are read under (PRD-R8)."""
        return all_of(self._limits(scope))

    def _list_body(self, lists: Sequence[tuple[str, Column]], query: Query) -> ListBody:
        """One search of the option lists under ``query``, the base filter and the scope (PRD-R8): for each listed
        column a ``terms`` aggregation of one more bucket than ``max_options``, so that a full list is told from a cut
        one, and a ``filter`` aggregation of the documents its empty option selects (PRD-F47)."""
        aggs: dict[str, Query] = {}
        for index, (_, column) in enumerate(lists):
            aggs |= self._column_aggs(index, column)
        return {'query': query, 'size': 0, 'aggs': aggs}

    def _column_aggs(self, index: int, column: Column) -> dict[str, Query]:
        """A listed column's two aggregations: a ``terms`` aggregation of its values, one more bucket than
        ``max_options``, and a ``filter`` aggregation of the documents its empty option selects (PRD-F47)."""
        field = cast('str', keyword_field(column))  # a listed string has a keyword field; any other column, its own
        empty = empty_option(column, blank=type_of(column) == 'string')
        return {
            f'values{index}': {'terms': {'field': field, 'size': self._max_options + 1}},
            f'empty{index}': {'filter': any_of(empty) if len(empty) > 1 else empty[0]},
        }

    def _counts_body(self, counted: Sequence[tuple[str, Column]], request: _Request) -> ListBody:
        """One search of the counts of PRD-R8 for the ``counted`` columns. Its query is the whole request's, but for
        the selection of the pane ``searchPanesLast`` names when that pane is counted: its aggregations are at the top,
        and one ``filter`` aggregation of its selection wraps every other column's, so the selection is held once."""
        last = request.last_pane
        if last is None or last[0] not in {key for key, _ in counted}:
            return self._list_body(counted, request.search['query'])
        key, selection, without = last
        aggs: dict[str, Query] = {}
        others: dict[str, Query] = {}
        for index, (each, column) in enumerate(counted):
            (aggs if each == key else others).update(self._column_aggs(index, column))
        if others:
            aggs[_SELECTED] = {'filter': selection, 'aggs': others}
        return {'query': without, 'size': 0, 'aggs': aggs}

    # -- running ----------------------------------------------------------------------------------------------------

    def _filtered(self, answer: Mapping[str, object]) -> int:
        if partial_answer(answer, index=self._index):
            raise PartialResultError(f'The search of {self._index} did not cover every shard.')
        total = cast('SearchAnswer', answer)['hits']['total']
        # track_total_hits asks for it exact (lower_bound catches a server that does not); an older engine may still
        # answer a bare number
        return int(total['value'] if isinstance(total, Mapping) else total)

    async def _total(self, waits: _Waits, request: _Request, filtered: int) -> int:
        """``recordsTotal``: ``filtered`` when the request filters nothing, else the store's, else a count of the
        limits. Every total not read from the store is written to it: the page's on each request that filters
        nothing, and a count's."""
        body = request.count

        async def count() -> int:
            return filtered if body is None else self._count(await waits.count(index=self._index, body=body))

        key = self._key(waits, request.key) if self._total_cache is not None else None
        return await stored_total(waits, self._total_cache, key, count, fresh=body is None)

    def _key(self, waits: _Waits, sent: str | None, facts: str = '') -> str | None:
        """The cache key of what is ``sent`` (its exact JSON), whose documents (``waits.identity``) and from which
        index, with ``facts`` that shape the answer; None where it has no exact text, which is then not cached."""
        identity = waits.identity
        return None if sent is None or identity is None else cache_key('opensearch', identity, self._index, facts, sent)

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
        length = filtered - params.start if params.length == ALL_ROWS else params.length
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
            f'This table can be paged through its first {self._max_result_window:,} rows only. Go back to an earlier '
            'page, or narrow the search so fewer rows match.',
        )
        return refused_with_counts(params, beyond, total, filtered)

    async def _with_lists(
        self, response: DTResponse, request: _Request, waits: _Waits, drawn: Sequence[str] = ()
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
            body = self._list_body(missing, query)
            kept |= self._lists(await waits.search(index=self._index, body=body), missing, query, waits)
        return kept

    async def _pane_counts(
        self, counted: Sequence[tuple[str, Column]], request: _Request, waits: _Waits, drawn: Sequence[str]
    ) -> dict[str, KeptList]:
        """The counts of PRD-R8 for the ``counted`` columns, by key: in one search (``_counts_body``); with a query
        vector each within a draw (``_nearest_counts``)."""
        if request.nearest is None:
            answer = await waits.search(index=self._index, body=self._counts_body(counted, request))
            return self._counts(answer, counted)
        return await self._nearest_counts(counted, request.nearest, waits, drawn)

    async def _nearest_counts(
        self, counted: Sequence[tuple[str, Column]], nearest: Nearest, waits: _Waits, drawn: Sequence[str]
    ) -> dict[str, KeptList]:
        """The counts within a draw (PRD-R8): every column's within ``drawn``, the request's draw, but that of the pane
        ``searchPanesLast`` names, which takes its own draw without its selection, as on SQL."""
        pane, draw, without = nearest.last or ('', ({}, None), {})
        others = [(key, column) for key, column in counted if key != pane]
        counts = await self._counted_within(others, within_ids(drawn, nearest.within), waits)
        if len(others) < len(counted):
            own = [(key, column) for key, column in counted if key == pane]
            counts |= await self._counted_within(own, within_ids(await self._drawn(waits, draw), without), waits)
        return counts

    async def _counted_within(
        self, counted: Sequence[tuple[str, Column]], query: Query, waits: _Waits
    ) -> dict[str, KeptList]:
        """The counts of the ``counted`` columns under ``query``, in one search; none for no column."""
        if not counted:
            return {}
        answer = await waits.search(index=self._index, body=self._list_body(counted, query))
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
        top = aggregations_of(answer)
        if top is None:
            return {key: KeptList(()) for key, _ in counted}
        inner = cast('Mapping[str, Mapping[str, object]]', top.get(_SELECTED, {}))
        counts: dict[str, KeptList] = {}
        for index, (key, column) in enumerate(counted):
            counts[key] = self._read_list(top if f'values{index}' in top else inner, index, column)
        return counts

    def _cached(
        self, columns: Sequence[Column], query: Query, waits: _Waits
    ) -> tuple[dict[str, KeptList], list[tuple[str, Column]]]:
        """The lists under ``query`` the options cache holds, by the column's name, and the other columns by theirs,
        which are searched for."""
        kept: dict[str, KeptList] = {}
        missing: list[tuple[str, Column]] = []
        cache = self._options_cache
        for column in columns:
            key = self._list_key(column, query, waits) if cache is not None else None
            found = lists_of(cache).get(key) if cache is not None and key is not None else None
            if found is None:
                missing.append((column.name, column))
            else:
                kept[column.name] = found
        return kept, missing

    def _list_key(self, column: Column, query: Query, waits: _Waits) -> str | None:
        """The options cache's key of a column's list: the column's own list search under ``query``, the base filter
        and the scope, so two scopes never share a list (PRD-C19), and how the column reads its values; None where the
        search has no exact text."""
        body = self._list_body((('', column),), query)
        return self._key(waits, exact_json(body), repr((column.type, column.fold_case, column.many, self._max_options)))

    def _lists(
        self, answer: Mapping[str, object], lists: Sequence[tuple[str, Column]], query: Query, waits: _Waits
    ) -> dict[str, KeptList]:
        """The option lists of the list search's ``answer``, by key, each kept in the options cache. Raises
        ``PartialResultError`` for an answer not known to cover every shard; an aggregation or a count missing from it
        raises ``KeyError``, never reads as none, unless the answer has no shard at all, where every list is empty."""
        if partial_answer(answer, index=self._index):
            raise PartialResultError(f'The option lists of {self._index} did not cover every shard.')
        aggregations = aggregations_of(answer)
        kept: dict[str, KeptList] = {}
        for index, (key, column) in enumerate(lists):
            kept[key] = KeptList(()) if aggregations is None else self._read_list(aggregations, index, column)
            if self._options_cache is not None and (stored := self._list_key(column, query, waits)) is not None:
                lists_of(self._options_cache).put(stored, kept[key])
        return kept

    def _read_list(self, aggregations: Mapping[str, Mapping[str, object]], index: int, column: Column) -> KeptList:
        """The list of the ``index``-th column of a list search from its ``aggregations``."""
        terms = cast('Terms', aggregations[f'values{index}'])
        empty = int(cast('int', aggregations[f'empty{index}']['doc_count']))
        return kept_list(column, self._counted(column, terms, empty), self._max_options)

    def _counted(self, column: Column, terms: Terms, empty: int) -> Counted:
        """One column's values from its ``terms`` aggregation. The list is over the bound when a value was left out
        (``sum_other_doc_count`` above 0) or one bucket more than ``max_options`` came back; it then gets no list, so
        its counts are not read. A list within the bound must be exact: a ``doc_count_error_upper_bound`` above 0
        raises ``PartialResultError``."""
        values = [
            (bucket_value(column, bucket), int(bucket['doc_count']))
            for bucket in terms['buckets']
            if bucket['key'] != ''  # `''` is counted with the empty documents
        ]
        if terms['sum_other_doc_count'] > 0 or len(values) > self._max_options:
            return Counted(values, empty, over=True)
        if terms['doc_count_error_upper_bound'] != 0:
            raise PartialResultError(f'The option counts of {self._index} may be wrong: a shard did not count all.')
        return Counted(values, empty)

    def _response(
        self, params: DTParams, answer: Mapping[str, object], total: int, filtered: int, *, reverse: bool = False
    ) -> DTResponse:
        hits = cast('SearchAnswer', answer)['hits']['hits']
        if reverse:  # a reversed page comes back from the end: the rows are shown in the order asked
            hits = hits[::-1]
        data = [self._row_hooks.apply(self._row(hit)) for hit in hits]
        return DTResponse(draw=params.draw, recordsTotal=total, recordsFiltered=filtered, data=data)

    def _ranked_response(
        self, params: DTParams, answer: Mapping[str, object], counts: tuple[int, int], request: _Request
    ) -> DTResponse:
        """The page of a ranked list, cut from the hits of its one search, which read the window from the first row:
        in the list's order when no order applies (PRD-O9), each hit at the lowest place among the keys the cluster
        reports it matched, else as the search sorted them."""
        hits = cast('SearchAnswer', answer)['hits']['hits']
        if request.by_rank:
            hits = ranked_rows(hits, range(len(request.ranked or ())), first_place)
        end = None if params.length == ALL_ROWS else params.start + params.length
        data = [self._row_hooks.apply(self._row(hit)) for hit in hits[params.start : end]]
        total, filtered = counts
        return DTResponse(draw=params.draw, recordsTotal=total, recordsFiltered=filtered, data=data)

    def _row(self, hit: Hit) -> dict[str, object]:
        source = hit.get('_source') or {}
        return {
            column.name: hit.get(DOCUMENT_ID) if column.source == DOCUMENT_ID else value_at(source, column.source)
            for column in self._columns
        }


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
    shards = fields.get('_shards')
    shard_fields: Mapping[str, object] = cast('Mapping[str, object]', shards) if isinstance(shards, Mapping) else {}
    counts = {name: whole_number(shard_fields.get(name), 0) for name in ('total', 'successful', 'failed')}
    if is_partial(fields, counts, index):
        return True
    if unreadable := unread_parts(fields, counts):
        log.error('opensearch_answer_unverifiable', extra={'index': index, 'unreadable': unreadable})
        return True
    if counts['total'] == 0:
        log.warning('opensearch_answer_no_shard', extra={'index': index})
    return False
