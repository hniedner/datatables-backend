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
import re
from typing import TYPE_CHECKING
from typing import Protocol
from typing import SupportsFloat
from typing import TypedDict
from typing import cast

from ._opensearch.columns import DOCUMENT_ID
from ._opensearch.columns import NUMBER_KINDS
from ._opensearch.columns import IndexColumn
from ._opensearch.columns import NumberKind
from ._opensearch.columns import TextKind
from ._opensearch.columns import can_sort
from ._opensearch.columns import describe
from ._opensearch.columns import keyword_field
from ._opensearch.columns import text_kind
from ._opensearch.columns import type_of
from ._opensearch.columns import unlistable
from ._opensearch.declaration import check_number_kinds
from ._opensearch.declaration import check_unused_kinds
from ._opensearch.declaration import held_column
from ._opensearch.query import Query
from ._opensearch.query import all_of
from ._opensearch.query import any_of
from ._opensearch.query import compile_node
from ._opensearch.query import empty_option
from ._opensearch.query import sort_entries
from ._opensearch.ranked import first_place
from ._opensearch.ranked import ranked_clause
from ._opensearch.ranked import ranked_key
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
from ._plan import declared_key
from ._plan import draw_window
from ._plan import extension_lists
from ._plan import fused
from ._plan import kept_list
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
from ._plan import vector_declaration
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
from .columns import Column
from .columns import Distance
from .columns import FullTextSearch
from .columns import VectorSearch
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
#: The header Elasticsearch sends on every answer, and elasticsearch-py checks (``_from_elasticsearch``)
_PRODUCT = 'x-elastic-product'
#: The aggregation of the counts search that holds the selection of the pane changed last (PRD-R8)
_SELECTED = 'selected'


#: The client protocols give the body as a ``dict``, which elasticsearch-py's ``Dict[str, Any]`` takes (as do
#: opensearch-py's ``Any`` and a wrapper typed ``Mapping``), and type the answer ``object``: opensearch-py answers a
#: dict, elasticsearch-py an ``ObjectApiResponse``, which is no ``Mapping`` and holds the answer in ``body``
#: (``_body``). Each reader casts the answer to the shape above once
class SearchClient(Protocol):
    """What ``fetch_sync`` takes: ``OpenSearch``, ``Elasticsearch`` or a wrapper with the same two calls."""

    def search(self, *, index: str, body: dict[str, object]) -> object: ...
    def count(self, *, index: str, body: dict[str, object]) -> object: ...


class AsyncSearchClient(Protocol):
    """What ``fetch`` takes: ``AsyncOpenSearch``, ``AsyncElasticsearch`` or a wrapper with the same two calls."""

    def search(self, *, index: str, body: dict[str, object]) -> Awaitable[object]: ...
    def count(self, *, index: str, body: dict[str, object]) -> Awaitable[object]: ...


#: What the start-up check asks of a client: `_field_caps` only, so a client for requests need not offer it.
#: opensearch-py's signature has ``params``, and its ``fields`` keyword is read by a decorator, which a type checker
#: does not see; elasticsearch-py's declares ``fields``, a field of the request body, and deprecates ``params``. So a
#: client is asked the way its ``field_caps`` declares (``_ask_field_caps``)
class _SyncParamsCaps(Protocol):
    def field_caps(self, *, index: str, params: Mapping[str, str]) -> object: ...


class _SyncFieldsCaps(Protocol):
    def field_caps(self, *, index: str, fields: list[str], include_unmapped: bool) -> object: ...


class _AsyncParamsCaps(Protocol):
    def field_caps(self, *, index: str, params: Mapping[str, str]) -> Awaitable[object]: ...


class _AsyncFieldsCaps(Protocol):
    def field_caps(self, *, index: str, fields: list[str], include_unmapped: bool) -> Awaitable[object]: ...


#: What ``check_mapping_sync`` takes: a client with either form of ``field_caps``
type MappingClient = _SyncParamsCaps | _SyncFieldsCaps
#: What ``check_mapping`` takes
type AsyncMappingClient = _AsyncParamsCaps | _AsyncFieldsCaps


#: What the vector check asks of a client's ``indices``: ``get_field_mapping``, on Elasticsearch with the keyword
#: ``include_defaults`` (``_ask_field_mapping``)
class _PlainMappings(Protocol):
    def get_field_mapping(self, *, fields: str, index: str) -> object: ...


class _DefaultsMappings(Protocol):
    def get_field_mapping(self, *, fields: str, index: str, include_defaults: bool) -> object: ...


class _AsyncPlainMappings(Protocol):
    def get_field_mapping(self, *, fields: str, index: str) -> Awaitable[object]: ...


class _AsyncDefaultsMappings(Protocol):
    def get_field_mapping(self, *, fields: str, index: str, include_defaults: bool) -> Awaitable[object]: ...


class VectorMappingClient(Protocol):
    """What ``check_vector_search_sync`` takes: ``OpenSearch``, ``Elasticsearch`` or a wrapper whose ``indices`` has
    ``get_field_mapping``. For a dotted vector field the check also reads the path's types through the client's
    ``field_caps`` when it has one, and with ``nested_vectors`` on OpenSearch the server's version through its
    ``info()``; it logs what it could not read when the client has neither (PRD-D26)."""

    @property
    def indices(self) -> _PlainMappings | _DefaultsMappings: ...


class AsyncVectorMappingClient(Protocol):
    """What ``check_vector_search`` takes: ``AsyncOpenSearch``, ``AsyncElasticsearch`` or a wrapper whose ``indices``
    has ``get_field_mapping``. For a dotted vector field the check also reads the path's types through the client's
    ``field_caps`` when it has one, and with ``nested_vectors`` on OpenSearch the server's version through its
    ``info()``; it logs what it could not read when the client has neither (PRD-D26)."""

    @property
    def indices(self) -> _AsyncPlainMappings | _AsyncDefaultsMappings: ...


def _ask_field_caps(client: MappingClient | AsyncMappingClient, index: str, fields: list[str]) -> object:
    """Call ``client.field_caps`` for ``fields`` with ``include_unmapped``, without which OpenSearch leaves out the
    ``unmapped`` entry of a field some indices do not map (MEASURED by CI on 3.10.0 and 2.19.7, #418), which the key is
    checked for. It is asked with keywords when its signature declares ``fields`` (elasticsearch-py, where one
    comma-joined string would be one field name), else through ``params`` (opensearch-py, and a client written for
    1.0)."""
    if 'fields' in inspect.signature(client.field_caps).parameters:
        return cast('_SyncFieldsCaps', client).field_caps(index=index, fields=fields, include_unmapped=True)
    params = {'fields': ','.join(fields), 'include_unmapped': 'true'}
    return cast('_SyncParamsCaps', client).field_caps(index=index, params=params)


def _body(answer: object) -> object:
    """An answer as the mapping it holds: itself when it is one, else its ``body`` when that is one (elasticsearch-py's
    ``ObjectApiResponse``), else itself, which ``partial_answer`` then calls unverifiable."""
    if isinstance(answer, Mapping):
        return cast('Mapping[str, object]', answer)
    body: object = getattr(answer, 'body', None)
    return cast('Mapping[str, object]', body) if isinstance(body, Mapping) else answer


def _from_elasticsearch(answer: object) -> bool:
    """Whether an answer says it comes from Elasticsearch: elasticsearch-py checks the header on every answer, and
    keeps the headers in ``meta``. A plain mapping carries none, so it reads as OpenSearch."""
    headers: object = getattr(getattr(answer, 'meta', None), 'headers', None)
    return isinstance(headers, Mapping) and cast('Mapping[str, object]', headers).get(_PRODUCT) == 'Elasticsearch'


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
        return cast('Mapping[str, object]', _body(answer))

    async def count(self, *, index: str, body: Mapping[str, object]) -> Mapping[str, object]:
        answer = self.client.count(index=index, body=cast('dict[str, object]', body))
        return cast('Mapping[str, object]', _body(answer))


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
        return cast('Mapping[str, object]', _body(answer))

    async def count(self, *, index: str, body: Mapping[str, object]) -> Mapping[str, object]:
        answer = await self.client.count(index=index, body=cast('dict[str, object]', body))
        return cast('Mapping[str, object]', _body(answer))


#: The client a flow sends its calls and reads its stores through
type _Waits = _SyncOS | _AsyncOS

#: What a request carries beside its parameters: the app's ranked list, its query vector and its query text
type _Beside = tuple[tuple[object, ...] | None, _Vector | None, str | None]
#: A draw: the search of the nearest documents, and with a query text the search of its matches, whose ids are fused
#: with the nearest ones (PRD-F50)
type _Draw = tuple[Query, Query | None]


#: The body of a search (``from`` is a keyword, hence the functional form)
_SearchBody = TypedDict(
    '_SearchBody',
    {'query': Query, 'from': int, 'size': int, 'track_total_hits': bool, '_source': list[str], 'sort': list[Query]},
)


class _CountBody(TypedDict):
    query: Query


class _ListBody(TypedDict):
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


class _Terms(TypedDict):
    buckets: list[_Bucket]
    sum_other_doc_count: int
    doc_count_error_upper_bound: int


@dataclass(frozen=True)
class _Vector:
    """A query vector as floats, with the table's declaration (``query_vector``)."""

    declaration: VectorSearch
    floats: tuple[float, ...]
    #: The client is elasticsearch-py's: the draw takes Elasticsearch's form (``_knn``)
    elastic: bool
    #: The nested field that holds the vectors (PRD-D26), else None
    nested: str | None = None


@dataclass(frozen=True)
class _Nearest:
    """A query vector's draw (PRD-F49, decision 029): the search of the nearest documents under the request's filters,
    ``within``, under which the page and the counts find its hits' ids again, and the draw of the pane
    ``searchPanesLast`` names (PRD-R8)."""

    draw: _Draw
    within: Query
    #: The rows come in the draw's order (PRD-O10): no order applies
    by_rank: bool
    #: The pane's key, its own draw and the filters it is drawn under (the request's without its selection); None when
    #: the request names no listed pane holding a value
    last: tuple[str, _Draw, Query] | None


@dataclass(frozen=True)
class _Request:
    search: _SearchBody
    count: _CountBody | None  # None: nothing filters, so the filtered count is the total
    #: The counts run first (PRD-C11): the page is past the result window, or all rows (`length` -1) are asked for,
    #: which the filtered count sizes
    counted: bool
    flipped: list[Query]  # the sort of a reversed page (PRD-C10), if counted
    #: The total cache's key: the index, the base filter and this request's scope. It belongs to the request, since two
    #: async requests of one table run half way together. Empty when the table has no cache.
    #: The exact JSON of the total's count, which the cache key holds; None: not cached (no cache, or no exact text)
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
    nearest: _Nearest | None = None

    @property
    def filtered_count(self) -> _CountBody:
        """The count of the search's own query: the filtered set, exact where a search's total may be a lower bound."""
        return {'query': self.search['query']}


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
        if unique_key is None:
            raise SchemaError(
                'An index has no primary key to break ties with. Declare one: SearchTable(..., unique_key="id") with '
                'the name of a declared column whose values are unique (a tuple of names for a key of several).'
            )
        self._unique_key: tuple[Column, ...] = declared_key(self._columns, unique_key)
        if any(column.source == DOCUMENT_ID for column in self._unique_key):
            raise SchemaError(
                'The server deprecates sorting on `_id` (field data). Copy the id into a `keyword` field of the '
                'documents and name that column as the key.'
            )
        if unkeyable := [column.name for column in self._unique_key if not can_sort(column)]:
            raise SchemaError(
                f'unique_key {", ".join(unkeyable)}: analysed text has no whole string to sort by. Declare the '
                'column IndexColumn(..., text="keyword") (or "text+keyword"), or name a number or a date.'
            )
        unsortable = [column.name for column in self._columns if column.orderable and not can_sort(column)]
        if unsortable:
            raise SchemaError(
                f'{", ".join(unsortable)}: analysed text has no whole string to sort by, so it cannot be orderable'
            )
        check_unused_kinds(self._columns, self._unique_key)
        check_number_kinds(self._columns)
        check_options(self._columns, describe, unlistable)
        self._vector_search: VectorSearch | None = _engine_vector(vector_search, self._max_result_window)
        self._nested: str | None = _check_nested(nested_vectors, self._vector_search)
        self._full_text: FullTextSearch[Mapping[str, object]] | None = _engine_full_text(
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
        if _lower_bound(answer):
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

    async def _fetch_nearest(self, params: DTParams, request: _Request, nearest: _Nearest, waits: _Waits) -> DTResponse:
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

    async def _drawn(self, waits: _Waits, draw: _Draw) -> list[str]:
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
        return [_hit_id(hit) for hit in hits]

    def _hits(self, answer: Mapping[str, object], what: str) -> list[Hit]:
        """The hits of a search's ``answer`` of ``what``; ``PartialResultError`` unless it covers every shard."""
        if partial_answer(answer, index=self._index):
            raise PartialResultError(f'The search of the {what} of {self._index} did not cover every shard.')
        return cast('SearchAnswer', answer)['hits']['hits']

    async def _nearest_page(
        self, params: DTParams, request: _Request, nearest: _Nearest, drawn: Sequence[str], waits: _Waits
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
            'query': _within(draw_window(drawn, shown, by_rank=nearest.by_rank), nearest.within),
            'from': 0 if nearest.by_rank else params.start,
            'size': len(window),
            'track_total_hits': False,
        }
        hits = self._hits(await waits.search(index=self._index, body=body), 'nearest page')
        if nearest.by_rank:
            hits = ranked_rows(hits, window, _hit_id)
        if len(hits) < len(window):
            lost_rows(len(window) - len(hits), DOCUMENT_ID, _LOST_DOCUMENTS)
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

    def _query_vector(self, vector: object, ranked: object, client: object) -> _Vector | None:
        """The app's query vector as floats, with the table's declaration and whether the client serves
        Elasticsearch, whose draw has its own form (PRD-F49, ``_knn``)."""
        if vector is None:
            return None
        declaration, floats = query_vector(vector, self._vector_search, ranked=ranked is not None)
        return _Vector(declaration, floats, elastic=_elastic(client), nested=self._nested)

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
            if not _forbidden(error):
                raise
            return self._not_checked(error)
        return self._fits(answer)

    def check_mapping_sync(self, client: MappingClient, /) -> bool:
        """``check_mapping`` with a sync client (``OpenSearch`` or ``Elasticsearch``)."""
        try:
            answer = _ask_field_caps(client, self._index, self._mapped_fields())
        except Exception as error:
            if not _forbidden(error):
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
        declaration, engine = self._vector_declared(), _engine(client)
        try:
            answer = await cast('Awaitable[object]', _ask_field_mapping(client, self._index, declaration.field))
        except Exception as error:
            if not _forbidden(error):
                raise
            return self._vector_not_checked(engine)
        caps = await self._path_caps_async(client, declaration.field, engine)
        version = _NOT_ASKED
        if self._nested is not None and engine is _OPENSEARCH:
            version = await _ask_info_async(client)
        return self._vector_fits(engine, declaration, answer, caps, version)

    def check_vector_search_sync(self, client: VectorMappingClient, /) -> bool:
        """``check_vector_search`` with a sync client (``OpenSearch``).

        Returns:
            As ``check_vector_search`` returns.

        Raises:
            TypeError: as ``check_vector_search`` raises it.
            SchemaError: as ``check_vector_search`` raises it.
        """
        declaration, engine = self._vector_declared(), _engine(client)
        try:
            answer = _ask_field_mapping(client, self._index, declaration.field)
        except Exception as error:
            if not _forbidden(error):
                raise
            return self._vector_not_checked(engine)
        caps = self._path_caps(client, declaration.field, engine)
        version = _ask_info(client) if self._nested is not None and engine is _OPENSEARCH else _NOT_ASKED
        return self._vector_fits(engine, declaration, answer, caps, version)

    def _vector_declared(self) -> VectorSearch:
        """The table's ``vector_search``, which the check reads the mapping for."""
        if self._vector_search is None:
            raise TypeError(
                'check_vector_search checks a table built with vector_search: pass vector_search=VectorSearch(field, '
                'dimensions) to SearchTable, or do not call it.'
            )
        return self._vector_search

    def _vector_not_checked(self, engine: _Engine) -> bool:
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

    def _path_caps(self, client: object, field: str, engine: _Engine) -> object:
        """The ``field_caps`` answer on the object fields of a dotted ``field``'s path (PRD-D26): None for a field
        without a dot, ``_UNCHECKED`` when they cannot be read (``_path_asked``, ``_path_refused``)."""
        if not (parents := _parents(field)):
            return None
        if (asked := self._path_asked(client, parents)) is None:
            return _UNCHECKED
        try:
            return asked()
        except Exception as error:
            return self._path_refused(error, engine)

    async def _path_caps_async(self, client: object, field: str, engine: _Engine) -> object:
        """``_path_caps`` with an async client."""
        if not (parents := _parents(field)):
            return None
        if (asked := self._path_asked(client, parents)) is None:
            return _UNCHECKED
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

    def _path_refused(self, error: Exception, engine: _Engine) -> object:
        """``_UNCHECKED`` after a WARNING when the server refused (403) to read the path's types, which leaves the
        rest of the check to run; any other error is raised."""
        if not _forbidden(error):
            raise error
        privilege = _ELASTIC_FIELD_CAPS_PRIVILEGE if engine is _ELASTICSEARCH else _FIELD_CAPS_PRIVILEGE
        log.warning(
            'datatables_vector_search_check: the server refused (403) to read the field types of "%s", so the path of '
            'the vector field is not checked. The user may lack %s.',
            self._index,
            privilege,
            extra={'index': self._index, 'privilege': privilege},
        )
        return _UNCHECKED

    def _vector_fits(
        self, engine: _Engine, declaration: VectorSearch, answer: object, caps: object, version: object
    ) -> bool:
        """Log each WARNING of the mapping's ``answer``, for a dotted field of its path's types in ``caps``
        (``_path_findings``; ``_UNCHECKED`` when they could not be read, None for a field without a path), and under
        ``nested_vectors`` on OpenSearch of the server's ``version`` (``_version_warning``), then raise
        ``SchemaError`` listing every finding against ``declaration``; True when there is neither."""
        mappings = _vector_mappings(answer, declaration.field)
        if not mappings:
            raise SchemaError(
                f'No index matches "{self._index}", so its vector field cannot be checked. Name an index, an alias or '
                'a pattern that matches one.'
            )
        errors = self._vector_errors(engine, declaration, mappings)
        unchecked = _unchecked(engine, declaration.field, mappings)
        mapped = {index for index, mapping in mappings.items() if mapping is not None}
        path_errors, path_warnings = _path_findings(engine, declaration, (self._nested, mapped), caps)
        errors.extend(path_errors)
        if (older := _version_warning(version)) is not None:
            path_warnings.append(older)
        for warning in path_warnings:
            log.warning('datatables_vector_search_check: %s', warning, extra={'vector_field': declaration.field})
        if errors:
            listed = '\n'.join(f'- {problem}' for problem in errors)
            raise SchemaError(f'The mapping of "{self._index}" does not fit vector_search:\n{listed}')
        return not unchecked and not path_warnings and caps is not _UNCHECKED

    def _vector_errors(
        self, engine: _Engine, declaration: VectorSearch, mappings: Mapping[str, Mapping[str, object] | None]
    ) -> list[str]:
        """Every finding against ``declaration`` in the vector field's ``mappings``, by index, and one for a field
        mapped two ways across them."""
        errors = [
            problem
            for index, mapping in mappings.items()
            for problem in _vector_mismatch(engine, declaration, index, mapping)
        ]
        if len({_vector_shape(engine, mapping) for mapping in mappings.values()}) > 1:
            each = '; '.join(f'"{index}" {_shape_text(engine, mapping)}' for index, mapping in mappings.items())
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
        privilege = _ELASTIC_FIELD_CAPS_PRIVILEGE if elastic else _FIELD_CAPS_PRIVILEGE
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
        Elasticsearch lets a ``wildcard`` field sort (``_sort_mismatch``)."""
        elastic = _from_elasticsearch(answer)
        answer = cast('Mapping[str, object]', _body(answer))
        if not answer.get('indices'):
            raise SchemaError(
                f'No index matches "{self._index}", so its mapping cannot be checked. Name an index, an alias or a '
                'pattern that matches one.'
            )
        fields = cast('_FieldCaps', answer.get('fields') or {})
        found = [
            problem for column in self._checked() if (problem := self._mismatch(column, fields, elastic)) is not None
        ]
        if found:
            listed = '\n'.join(f'- {problem}' for problem in found)
            raise SchemaError(f'The mapping of "{self._index}" does not fit the declaration:\n{listed}')
        return True

    def _mismatch(self, column: Column, fields: _FieldCaps, elastic: bool) -> str | None:
        """What does not fit between ``column`` and the mapping of its field, or None: the type first, then the
        keyword sub-field of a ``text+keyword`` column, then whether a filter can search it, then whether an order or
        the key can sort by it (``elastic``: the answer is Elasticsearch's)."""
        return (
            _type_mismatch(column, fields, key=column in self._unique_key)
            or _keyword_mismatch(column, fields)
            or _index_mismatch(column, fields)
            or _sort_mismatch(column, fields, key=column in self._unique_key, elastic=elastic)
            or _key_mismatch(column, fields, key=column in self._unique_key)
            or _list_mismatch(column, fields)
        )

    # -- building ---------------------------------------------------------------------------------------------------

    def _request(
        self,
        params: DTParams,
        limited: tuple[Mapping[str, object] | None, tuple[object, ...] | None, _Vector | None, str | None],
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
        clauses: list[tuple[Filter | Group, Query]] = []
        for node in request.filters:
            with mistakes.part():  # a number the field refuses (step 3) waits for the plan's own, earlier mistakes
                clauses.append((node, compile_node(node)))
        with mistakes.part():
            check_query_text(text)
        mistakes.raise_first()
        # The ranked list is a filter as any other, under every count but the total's (PRD-F48)
        key = self._unique_key[0]
        listed = [] if request.ranked is None else [ranked_clause(keyword_field(key) or key.source, request.ranked)]
        must = [*limits, *(clause for _, clause in clauses), *listed]
        # The last step of PRD-E3, so any other mistake won. A ranked list reads the window from the first row, and its
        # page is cut from that (`_response`), so none is counted
        within = params.length != ALL_ROWS and params.start + params.length <= self._max_result_window
        counted = request.ranked is None and vector is None and not within
        start, size = (0, self._max_result_window) if request.ranked is not None else (params.start, params.length)
        search: _SearchBody = {
            'query': all_of(must),
            'from': start,
            'size': size,  # all rows: `_counted_page` sets it from the filtered count
            'track_total_hits': True,
            # The id is in the hit, not in `_source`; the key is a column of another field, so the list is never empty
            '_source': [column.source for column in self._columns if column.source != DOCUMENT_ID],
            'sort': sort_entries(request, self._unique_key),
        }
        count: _CountBody = {'query': all_of(limits)}
        flipped = sort_entries(request, self._unique_key, flip=True) if counted else []
        cached = exact_json(limits) if self._total_cache is not None else None  # None: the request is not cached
        # A query vector filters: its count is the draw's, the total is counted, and so are the panes (PRD-F49, PRD-R8)
        filters = request.filtered or vector is not None
        asked = counts_asked(params, filtered=filters)
        last_pane = _last_pane(request, [*limits, *listed], clauses)
        filtered = count if filters else None
        nearest = None if vector is None else self._nearest((vector, text), must, last_pane, (request, lists))
        return _Request(
            search=search,
            count=filtered,
            counted=counted,
            flipped=flipped,
            key=cached,
            listing=lists,
            list_query=count['query'],
            counts_asked=asked,
            last_pane=last_pane,
            ranked=request.ranked,
            by_rank=request.by_rank,
            nearest=nearest,
        )

    def _nearest(
        self,
        asked: tuple[_Vector, str | None],
        must: Sequence[Query],
        last_pane: tuple[str, Query, Query] | None,
        shown: tuple[Plan, Listing],
    ) -> _Nearest:
        """A query vector's draw under ``must``, every filter of the request, and, when ``searchPanesLast`` names a
        listed pane, that pane's own draw under ``last_pane``'s query without its selection (PRD-R8). ``shown`` is the
        plan, whose order says whether the rows come in the draw's order, and the lists the answer carries. A draw is
        sorted by the score and then the key, ascending as without an order (``sort_entries``); with a query text,
        ``asked``'s second half, each draw holds its text half too (``_draw_of``)."""
        request, lists = shown
        key = sort_entries(replace(request, order=()), self._unique_key)
        vector, text = asked
        matched = None if text is None or self._full_text is None else _text_query(self._full_text, text)
        within = all_of(must)
        last = None
        if last_pane is not None and last_pane[0] in lists.panes:
            pane, _, without = last_pane
            last = pane, _draw_of(vector, matched, without, key), without
        return _Nearest(_draw_of(vector, matched, within, key), within, not request.order, last)

    def _limits(self, scope: Mapping[str, object] | None) -> list[Query]:
        """The base filter and the scope, which limit every count; an empty mapping is no clause, which OpenSearch would
        refuse."""
        return [limit for limit in (self._base_filter, dict(scope) if scope else None) if limit]

    def _limits_query(self, scope: Mapping[str, object] | None) -> Query:
        """The query of the base filter and the scope, the one option lists are read under (PRD-R8)."""
        return all_of(self._limits(scope))

    def _list_body(self, lists: Sequence[tuple[str, Column]], query: Query) -> _ListBody:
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

    def _counts_body(self, counted: Sequence[tuple[str, Column]], request: _Request) -> _ListBody:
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
        # track_total_hits asks for it exact (_lower_bound catches a server that does not); an older engine may still
        # answer a bare number
        return int(total['value'] if isinstance(total, Mapping) else total)

    async def _total(self, waits: _Waits, request: _Request, filtered: int) -> int:
        """``recordsTotal``: ``filtered`` when the request filters nothing, else the store's, else a count of the
        limits. Every total not read from the store is written to it: the page's on each request that filters
        nothing, and a count's."""
        if request.count is None:
            total = filtered
        else:
            key = self._key(waits, request.key)
            cached = await waits.read_total(self._total_cache, key) if self._total_cache is not None and key else None
            if cached is not None:
                return cached
            total = self._count(await waits.count(index=self._index, body=request.count))
        if self._total_cache is not None and (key := self._key(waits, request.key)):
            await waits.write_total(self._total_cache, key, total)
        return total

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
        self, counted: Sequence[tuple[str, Column]], nearest: _Nearest, waits: _Waits, drawn: Sequence[str]
    ) -> dict[str, KeptList]:
        """The counts within a draw (PRD-R8): every column's within ``drawn``, the request's draw, but that of the pane
        ``searchPanesLast`` names, which takes its own draw without its selection, as on SQL."""
        pane, draw, without = nearest.last or ('', ({}, None), {})
        others = [(key, column) for key, column in counted if key != pane]
        counts = await self._counted_within(others, _within(drawn, nearest.within), waits)
        if len(others) < len(counted):
            own = [(key, column) for key, column in counted if key == pane]
            counts |= await self._counted_within(own, _within(await self._drawn(waits, draw), without), waits)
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
        top = _aggregations(answer)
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
        aggregations = _aggregations(answer)
        kept: dict[str, KeptList] = {}
        for index, (key, column) in enumerate(lists):
            kept[key] = KeptList(()) if aggregations is None else self._read_list(aggregations, index, column)
            if self._options_cache is not None and (stored := self._list_key(column, query, waits)) is not None:
                lists_of(self._options_cache).put(stored, kept[key])
        return kept

    def _read_list(self, aggregations: Mapping[str, Mapping[str, object]], index: int, column: Column) -> KeptList:
        """The list of the ``index``-th column of a list search from its ``aggregations``."""
        terms = cast('_Terms', aggregations[f'values{index}'])
        empty = int(cast('int', aggregations[f'empty{index}']['doc_count']))
        return kept_list(column, self._counted(column, terms, empty), self._max_options)

    def _counted(self, column: Column, terms: _Terms, empty: int) -> Counted:
        """One column's values from its ``terms`` aggregation. The list is over the bound when a value was left out
        (``sum_other_doc_count`` above 0) or one bucket more than ``max_options`` came back; it then gets no list, so
        its counts are not read. A list within the bound must be exact: a ``doc_count_error_upper_bound`` above 0
        raises ``PartialResultError``."""
        values = [
            (_bucket_value(column, bucket), int(bucket['doc_count']))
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
            column.name: hit.get(DOCUMENT_ID) if column.source == DOCUMENT_ID else _get(source, column.source)
            for column in self._columns
        }


# -- a query vector (PRD-F49, PRD-D25, decision 029) ---


#: What loses a nearest document between the draw and the page (``lost_rows``)
_LOST_DOCUMENTS = 'a document changed or was deleted between the draw and the page.'


def _engine_vector(vector_search: object, window: int) -> VectorSearch | None:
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


def _elastic(client: object) -> bool:
    """Whether ``client`` is elasticsearch-py's, which serves Elasticsearch alone (``_not_checked``)."""
    return type(client).__module__.partition('.')[0] == 'elasticsearch'


def _draw_body(vector: _Vector, query: Query, key: list[Query]) -> Query:
    """The search of a query vector's nearest documents under ``query`` (PRD-F49, decision 029): one query-level
    ``knn`` clause of ``k`` = ``top_k`` with the filters inside it (none when nothing filters), sorted by the score and
    then the key, which orders ties (measured in 219 of 219 runs); no ``_source``, as only the ids are read, and no
    total, which counts about ``k`` per shard."""
    return {
        'size': vector.declaration.top_k,
        **_knn(vector, query),
        'sort': [{'_score': {'order': 'desc'}}, *key],
        '_source': False,
        'track_total_hits': False,
    }


def _knn(vector: _Vector, query: Query) -> Query:
    """A draw's ``knn`` clause in its engine's form, with the filters inside it: OpenSearch's query-level ``knn``
    {field: {vector, k, filter}}, Elasticsearch's top-level ``knn`` {field, query_vector, k, num_candidates, filter}
    (decision 029)."""
    declaration = vector.declaration
    knn: Query = {'k': declaration.top_k}
    if query != all_of(()):
        knn['filter'] = query
    if vector.elastic:
        candidates = {'num_candidates': _candidates(declaration.top_k)}
        return {'knn': {'field': declaration.field, 'query_vector': list(vector.floats), **candidates, **knn}}
    clause: Query = {'knn': {declaration.field: {'vector': list(vector.floats), **knn}}}
    if vector.nested is None:
        return {'query': clause}
    # without the wrapper OpenSearch answers a nested field's knn with no hit and no error (MEASURED, #601)
    return {'query': {'nested': {'path': vector.nested, 'score_mode': 'max', 'query': clause}}}


def _check_nested(nested_vectors: object, vector_search: VectorSearch | None) -> str | None:
    """``nested_vectors``, the nested field ``vector_search``'s field is under, or None (PRD-D26).

    Raises:
        TypeError: it is no ``str``, or it is set without ``vector_search``.
        ValueError: it is empty, or the field is not under it.
    """
    if nested_vectors is None:
        return None
    if not isinstance(nested_vectors, str):
        raise TypeError(f'nested_vectors must be a str, not {type(nested_vectors).__name__}: name the nested field.')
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


def _engine_full_text(
    full_text_search: object, vector_search: VectorSearch | None
) -> FullTextSearch[Mapping[str, object]] | None:
    """A search engine's ``full_text_search``, checked once with a text of its own, or None (PRD-F50).

    Raises:
        TypeError: it is no ``FullTextSearch``, it is declared without ``vector_search``, or its ``query`` raises or
            returns no mapping.
    """
    if full_text_search is None:
        return None
    if not isinstance(full_text_search, FullTextSearch):
        raise TypeError(
            f'full_text_search must be a FullTextSearch, not {type(full_text_search).__name__}: pass '
            "FullTextSearch(query), query building a query from the text, such as {'match': {'title': text}}."
        )
    if vector_search is None:
        raise TypeError(
            'full_text_search is fused with the nearest rows of a query vector: build the table with vector_search too.'
        )
    declared = cast('FullTextSearch[Mapping[str, object]]', full_text_search)
    _ = _text_query(declared, 'text')
    return declared


def _text_query(full_text: FullTextSearch[Mapping[str, object]], text: str) -> Query:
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


def _draw_of(vector: _Vector, matched: Query | None, query: Query, key: list[Query]) -> _Draw:
    """The draw under ``query``: the nearest documents' search, and with the app's query of a text (``matched``) the
    search of its matches (``_text_body``), built from one call of the app's callable per request."""
    nearest = _draw_body(vector, query, key)
    return nearest, None if matched is None else _text_body(matched, query, key, vector.declaration.top_k)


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


def _candidates(top_k: int) -> int:
    """Elasticsearch's ``num_candidates`` for a draw of ``top_k``: twice it, at least 100 and at most 10,000, as the
    spike measured (recall 0.96 to 1.0; decision 029), where Elasticsearch's own default is 1.5 times ``k``."""
    return min(max(2 * top_k, 100), 10_000)


def _within(ids: Sequence[str], query: Query) -> Query:
    """The documents of a draw whose ids are ``ids``, found again under ``query``, the filters they were drawn under,
    so that a document of another index that shares an id, one outside the scope among them, never comes back
    (PRD-F49)."""
    return {'bool': {'filter': [{'ids': {'values': list(ids)}}, query]}}


@dataclass(frozen=True)
class _Engine:
    """How one search engine maps a vector field, as ``check_vector_search`` reads it (PRD-D25)."""

    #: The engine's name, as a message names it
    name: str
    #: The field type a vector field is mapped as
    kind: str
    #: The mapping's key of the vector's length
    dimension: str
    #: What the engine calls the measure a field ranks by
    space_word: str
    #: The library's distances by the engine's names of its spaces
    spaces: Mapping[str, Distance]
    #: The space a mapping ranks by, None where it reports none
    space: Callable[[Mapping[str, object]], object]
    #: What the mapping stores or indexes that a query vector cannot be compared with, as a finding (``_stored``)
    stored: Callable[[str, str, Mapping[str, object]], str | None]
    #: What the check compares across indices, each with its name (``_vector_shape``)
    shape: Callable[[Mapping[str, object]], tuple[tuple[str, object], ...]]
    #: The privilege ``indices.get_field_mapping`` needs
    privilege: str


def _knn_param(mapping: Mapping[str, object], key: str) -> object:
    """A ``knn_vector`` parameter, ``space_type`` or ``engine``: the field's own, else its method's; None where neither
    is set."""
    method = cast('Mapping[str, object]', mapping.get('method', {}))
    return mapping.get(key, method.get(key))


def _knn_space(mapping: Mapping[str, object]) -> object:
    """The space a ``knn_vector`` mapping ranks by (``_knn_param``)."""
    return _knn_param(mapping, 'space_type')


def _knn_stored(index: str, field: str, mapping: Mapping[str, object]) -> str | None:
    """A ``data_type`` other than ``float``, which a query vector of floats is not compared with, or the ``nmslib``
    engine, which refuses a filter inside the ``knn`` clause."""
    data_type = str(mapping.get('data_type', 'float'))
    if data_type.lower() != 'float':  # OpenSearch spells a type it reports in capitals (BYTE)
        return f'In "{index}", "{field}" stores {data_type} vectors, and a query vector is floats: map it as float.'
    if _knn_param(mapping, 'engine') == 'nmslib':
        return (
            f'In "{index}", "{field}" is indexed by nmslib, which refuses a filter inside the knn query: map it with '
            'the lucene or the faiss engine.'
        )
    return None


def _knn_shape(mapping: Mapping[str, object]) -> tuple[tuple[str, object], ...]:
    return (
        ('type', mapping.get('type')),
        ('dimension', mapping.get('dimension')),
        ('data_type', str(mapping.get('data_type', 'float')).lower()),
        ('engine', _knn_param(mapping, 'engine') or 'default'),
        ('space', _knn_space(mapping)),
    )


def _dense_shape(mapping: Mapping[str, object]) -> tuple[tuple[str, object], ...]:
    return (
        ('type', mapping.get('type')),
        ('dims', mapping.get('dims')),
        ('element_type', mapping.get('element_type', 'float')),
        ('index', mapping.get('index', True)),
        ('similarity', mapping.get('similarity')),
    )


def _dense_space(mapping: Mapping[str, object]) -> object:
    return mapping.get('similarity')


def _dense_stored(index: str, field: str, mapping: Mapping[str, object]) -> str | None:
    """An ``element_type`` that holds no floats (``byte``, ``bit``), which a query vector of floats is not compared
    with, or a field mapped ``index: false``, which no ``knn`` search reaches. ``bfloat16`` (Elasticsearch 9.3) holds
    floats of less precision, as ``float`` does in full."""
    element_type = mapping.get('element_type', 'float')
    if element_type not in ('float', 'bfloat16'):
        return f'In "{index}", "{field}" stores {element_type} vectors, and a query vector is floats: map it as float.'
    if mapping.get('index') is False:
        return f'In "{index}", "{field}" is mapped index: false, which no knn search reaches: map it index: true.'
    return None


#: OpenSearch's ``knn_vector`` (PRD-D25)
_OPENSEARCH = _Engine(
    'OpenSearch',
    'knn_vector',
    'dimension',
    'space',
    {'cosinesimil': 'cosine', 'l2': 'l2', 'innerproduct': 'inner_product'},
    _knn_space,
    _knn_stored,
    _knn_shape,
    'indices:admin/mappings/fields/get',
)
#: Elasticsearch's ``dense_vector`` (PRD-D25): ``dot_product`` ranks as the inner product of unit-length vectors, the
#: only ones it takes, a rule Elasticsearch enforces itself (PRD-F49)
_ELASTICSEARCH = _Engine(
    'Elasticsearch',
    'dense_vector',
    'dims',
    'similarity',
    {'cosine': 'cosine', 'l2_norm': 'l2', 'max_inner_product': 'inner_product', 'dot_product': 'inner_product'},
    _dense_space,
    _dense_stored,
    _dense_shape,
    # READ 2026-12-20: the get field mapping API reference, "Required authorization"
    'view_index_metadata',
)


def _engine(client: object) -> _Engine:
    """The engine ``client`` serves: Elasticsearch for elasticsearch-py's (``_elastic``), else OpenSearch."""
    return _ELASTICSEARCH if _elastic(client) else _OPENSEARCH


def _ask_field_mapping(client: VectorMappingClient | AsyncVectorMappingClient, index: str, field: str) -> object:
    """Call ``client.indices.get_field_mapping`` for ``field``: on Elasticsearch with its defaults, which report the
    similarity a field leaves to the engine (``cosine``); on OpenSearch without, as its defaults report no space for
    such a field (``undefined``) and nothing else the check reads, and 2.19.7 answers them with a 404 for a field
    mapped by its length alone (MEASURED by CI, docs/databases.md)."""
    if _elastic(client):
        indices = cast('_DefaultsMappings', client.indices)
        return indices.get_field_mapping(index=index, fields=field, include_defaults=True)
    return cast('_PlainMappings', client.indices).get_field_mapping(index=index, fields=field)


#: A dotted vector field's path whose types could not be read (``_path_asked``, ``_path_refused``)
_UNCHECKED = object()
#: The server's version, not asked: no ``nested_vectors``, or Elasticsearch (``_version_warning``)
_NOT_ASKED = object()
#: The first OpenSearch whose nested ``knn`` query applies a filter other than exact values on the document's fields:
#: 2.19.7, 2.19.9, 3.0.0, 3.1.0, 3.2.0 and 3.4.0 find no document under one, 3.5.0, 3.6.0 and 3.10.0 answer right
#: (MEASURED 2026-12-20, #615; the fix is k-NN #2990, READ 2026-12-20)
_NESTED_FILTERS_FROM = (3, 5)
#: What an older OpenSearch does to a nested search by meaning, as the WARNING says it
_NESTED_FILTERS_LIMIT = (
    'before OpenSearch 3.5.0 a search by meaning over nested_vectors finds no row under any filter other than exact '
    "values: a search text, a range or a test for a value finds nothing, the table's base_filter and scope included."
)


#: ``info()`` could not be asked: the client has none, or the server does not serve it (404, as a serverless
#: collection may not, INFERRED); or the server refused it (403) (``_version_warning``)
_NO_INFO = object()
_INFO_REFUSED = object()
#: The privilege OpenSearch asks for ``info()`` (``GET /``)
_INFO_PRIVILEGE = 'cluster:monitor/main'
_NOT_SERVED = 404
#: Why an ``info()`` could not be read, by what ``_ask_info`` left
_INFO_UNREAD = (
    (
        _INFO_REFUSED,
        f'the server refused (403) info(), so its version is not checked; the user may lack {_INFO_PRIVILEGE}',
    ),
    (_NO_INFO, 'the client has no info(), or the server does not serve it, so its version is not checked'),
)


def _ask_info(client: object) -> object:
    """The server's ``info()`` answer, ``_NO_INFO`` when the client has none or the server does not serve it, or
    ``_INFO_REFUSED`` for a 403; any other failure raises."""
    info = getattr(client, 'info', None)
    if not callable(info):
        return _NO_INFO
    try:
        return info()
    except Exception as error:
        return _info_failed(error)


async def _ask_info_async(client: object) -> object:
    """``_ask_info`` with an async client."""
    info = getattr(client, 'info', None)
    if not callable(info):
        return _NO_INFO
    try:
        return await cast('Awaitable[object]', info())
    except Exception as error:
        return _info_failed(error)


def _info_failed(error: Exception) -> object:
    """What a failed ``info()`` call leaves (``_ask_info``): a refusal or an unserved call, else ``error`` raised."""
    if _forbidden(error):
        return _INFO_REFUSED
    if getattr(error, 'status_code', None) == _NOT_SERVED:
        return _NO_INFO
    raise error


def _version_warning(version: object) -> str | None:
    """The WARNING of an OpenSearch server's ``info()`` answer under ``nested_vectors`` (PRD-D26): one before 3.5.0,
    and one when the version could not be read, saying why; None for 3.5.0 or later, or when it was not asked."""
    if version is _NOT_ASKED:
        return None
    if (why := next((text for unread, text in _INFO_UNREAD if unread is version), None)) is not None:
        return f'{why}: {_NESTED_FILTERS_LIMIT}'
    found = _opensearch_version(version)
    if found is None:
        return f'the server version was not read, so nested_vectors is not checked against it: {_NESTED_FILTERS_LIMIT}'
    number, major_minor = found
    if major_minor >= _NESTED_FILTERS_FROM:
        return None
    return f'the server runs OpenSearch {number}, and {_NESTED_FILTERS_LIMIT} Upgrade to 3.5.0 or later.'


def _opensearch_version(answer: object) -> tuple[str, tuple[int, int]] | None:
    """The version number of OpenSearch's ``info()`` ``answer`` and its major and minor, None for none or another
    distribution."""
    body = _body(answer)
    found = cast('Mapping[str, object]', body).get('version') if isinstance(body, Mapping) else None
    if not isinstance(found, Mapping):
        return None
    found = cast('Mapping[str, object]', found)
    number = found.get('number')
    if found.get('distribution') != 'opensearch' or not isinstance(number, str):
        return None
    parsed = re.match(r'(\d+)\.(\d+)', number)
    return None if parsed is None else (number, (int(parsed[1]), int(parsed[2])))


def _parents(field: str) -> list[str]:
    """The object fields on the path of ``field``, outermost first: ``chunks`` for ``chunks.embedding``."""
    parts = field.split('.')
    return ['.'.join(parts[:depth]) for depth in range(1, len(parts))]


def _path_findings(
    engine: _Engine, declaration: VectorSearch, declared: tuple[str | None, set[str]], caps: object
) -> tuple[list[str], list[str]]:
    """The errors and the WARNINGs of a dotted vector field's path in each index of a ``field_caps`` answer ``caps``
    on its object fields against ``nested``, ``nested_vectors`` (PRD-D26); none when the path was not read. A nested
    field inside another is not supported on either engine; a nested field ``nested`` does not name, or ``nested``
    naming one that is not nested, is an error on OpenSearch, whose requests find no row or are refused, and a WARNING
    on Elasticsearch, which answers either way. ``field_caps`` tells a nested field from an object, which
    ``get_field_mapping`` answers alike (MEASURED on OpenSearch 3.10.0 and 2.19.7, Elasticsearch 9.5.7 and 8.19.26,
    #601). ``declared`` is ``nested_vectors`` and the indices that map the vector field: under ``nested_vectors`` an
    index of them whose path the answer leaves out is a WARNING that the path is not checked there, as it is mapped.
    """
    errors: list[str] = []
    warnings: list[str] = []
    if caps is None or caps is _UNCHECKED:
        return errors, warnings
    parents = _parents(declaration.field)
    for index, kinds in _kinds_by_index(caps, parents).items():
        problem = _index_path_problem(index, (parents, kinds), declaration.field, declared)
        if problem is not None:
            unsupported, text = problem
            (errors if unsupported or (engine is _OPENSEARCH and unsupported is False) else warnings).append(text)
    return errors, warnings


def _index_path_problem(
    index: str, path: tuple[list[str], list[str | None]], field: str, declared: tuple[str | None, set[str]]
) -> tuple[bool | None, str] | None:
    """``_path_problem`` of one index, the types of the ``path``'s object fields in it, or a WARNING (None as the
    first item) under ``nested_vectors`` when the answer leaves out the path of an index that maps the vector field;
    None for no finding, or an index that does not map the path (``get_field_mapping``'s findings name it)."""
    parents, kinds = path
    nested, mapped = declared
    if kinds[0] is None:
        if nested is not None and index in mapped:
            return None, f'field_caps gives no type of {parents[0]} in "{index}", so its path is not checked.'
        return None
    found = [parent for parent, kind in zip(parents, kinds, strict=True) if kind == 'nested']
    return _path_problem(index, field, nested, found)


def _kinds_by_index(caps: object, fields: list[str]) -> dict[str, list[str | None]]:
    """Each index of a ``field_caps`` answer with the type of each of ``fields`` in it, None where it does not map
    one: an entry by type lists its ``indices`` only when the indices differ, else it holds for all."""
    body = cast('Mapping[str, object]', _body(caps))
    indices = [str(index) for index in cast('list[object]', body.get('indices') or [])]
    entries = cast('_FieldCaps', body.get('fields') or {})
    return {index: [_kind_in(entries.get(name, {}), index) for name in fields] for index in indices}


def _kind_in(by_type: Mapping[str, Mapping[str, object]], index: str) -> str | None:
    """The type a ``field_caps`` entry gives a field in ``index``, None for none or ``unmapped``."""
    for kind, entry in by_type.items():
        listed = cast('list[object] | None', entry.get('indices'))
        if listed is None or index in listed:
            return None if kind == 'unmapped' else kind
    return None


def _path_problem(index: str, field: str, nested: str | None, found: list[str]) -> tuple[bool, str] | None:
    """What contradicts ``nested`` among the nested fields ``found`` on ``field``'s path in ``index``, and whether it
    is unsupported on both engines; None for no contradiction."""
    if len(found) > 1:
        return True, (
            f'In "{index}", {found[1]} is a nested field inside the nested field {found[0]}, on the path of {field}: '
            'a nested field inside another is not supported. Map the vectors in one nested field.'
        )
    mapped = found[0] if found else None
    if mapped == nested:
        return None
    if mapped is not None:
        return False, (
            f'In "{index}", {mapped} is a nested field and nested_vectors does not name it, so on OpenSearch every '
            f'request finds no document: declare nested_vectors={mapped!r}.'
        )
    return False, (
        f'In "{index}", {nested} is mapped as an object, not as a nested field, and nested_vectors names it, so '
        f'OpenSearch refuses every request: map {nested} as "type": "nested", or leave nested_vectors unset.'
    )


def _vector_mappings(answer: object, field: str) -> dict[str, Mapping[str, object] | None]:
    """The vector field's mapping in each index of ``get_field_mapping``'s ``answer``, None where the index does not
    map it."""
    found: dict[str, Mapping[str, object] | None] = {}
    for index, entry in cast('Mapping[str, Mapping[str, Mapping[str, object]]]', _body(answer)).items():
        mapped = cast('Mapping[str, Mapping[str, object]]', entry.get('mappings', {})).get(field, {})
        leaves = cast('Mapping[str, Mapping[str, object]]', mapped.get('mapping', {}))
        found[index] = next(iter(leaves.values()), None)
    return found


def _unchecked(
    engine: _Engine, field: str, mappings: Mapping[str, Mapping[str, object] | None]
) -> list[tuple[str, str, str]]:
    """What a vector mapping of the field leaves unreported, by index, so the declaration is not checked for it: a
    space the index sets (OpenSearch's ``index.knn.space_type``), and a dimension a trained model holds (``model_id``),
    each logged as a WARNING."""
    unreported = ((engine.space_word, 'distance', engine.space), ('dimension', 'dimensions', _dimension_of(engine)))
    found = [
        (index, what, declared)
        for index, mapping in mappings.items()
        if mapping is not None and mapping.get('type') == engine.kind
        for what, declared, reported in unreported
        if reported(mapping) is None
    ]
    for index, what, declared in found:
        log.warning(
            'datatables_vector_search_check: the mapping of "%s" in "%s" reports no %s, so %s is not checked.',
            field,
            index,
            what,
            declared,
            extra={'vector_field': field, 'index': index},
        )
    return found


def _dimension_of(engine: _Engine) -> Callable[[Mapping[str, object]], object]:
    """How a mapping of ``engine`` gives the vector's length; None for one a trained model holds."""
    return lambda mapping: mapping.get(engine.dimension)


def _vector_shape(engine: _Engine, mapping: Mapping[str, object] | None) -> tuple[tuple[str, object], ...]:
    """What the check compares across the indices of a vector field's mappings; nothing where an index does not map
    it."""
    return () if mapping is None else engine.shape(mapping)


def _shape_text(engine: _Engine, mapping: Mapping[str, object] | None) -> str:
    """How an index maps the vector field, as the finding of a field mapped two ways names it."""
    if mapping is None:
        return 'does not map it'
    return 'maps ' + ', '.join(f'{key} {value}' for key, value in engine.shape(mapping))


def _vector_mismatch(
    engine: _Engine, declaration: VectorSearch, index: str, mapping: Mapping[str, object] | None
) -> list[str]:
    """What does not fit between ``declaration`` and its field's ``mapping`` in ``index``, each with the fix."""
    field, kind = declaration.field, engine.kind
    if mapping is None:
        return [f'"{index}" does not map "{field}": map it as a {kind} of {declaration.dimensions} dimensions.']
    if mapping.get('type') != kind:
        return [f'In "{index}", "{field}" is a {mapping.get("type")}, no {kind}: name the {kind} field.']
    found = (
        _dimension_mismatch(engine, declaration, index, mapping),
        engine.stored(index, field, mapping),
        _space_mismatch(engine, declaration, index, mapping),
    )
    return [problem for problem in found if problem is not None]


def _dimension_mismatch(
    engine: _Engine, declaration: VectorSearch, index: str, mapping: Mapping[str, object]
) -> str | None:
    dimension = mapping.get(engine.dimension)
    if dimension is None or dimension == declaration.dimensions:
        return None
    return (
        f'In "{index}", "{declaration.field}" has {dimension} dimensions, and vector_search declares '
        f'{declaration.dimensions}: declare dimensions={dimension}.'
    )


def _space_mismatch(
    engine: _Engine, declaration: VectorSearch, index: str, mapping: Mapping[str, object]
) -> str | None:
    """A space other than ``distance`` names; one the mapping does not report is a WARNING (``_unchecked``)."""
    space = engine.space(mapping)
    fits = engine.spaces.get(cast('str', space))
    if space is None or fits == declaration.distance:
        return None
    *others, last = engine.spaces
    fix = f"declare distance='{fits}'" if fits else f'map the field with {", ".join(others)} or {last}'
    return (
        f'In "{index}", "{declaration.field}" is ranked by the {engine.space_word} {space}, and vector_search '
        f"declares distance='{declaration.distance}': {fix}."
    )


def _hit_id(hit: Hit) -> str:
    return cast('str', hit.get(DOCUMENT_ID))


def _last_pane(
    request: Plan, limits: Sequence[Query], clauses: Sequence[tuple[Filter | Group, Query]]
) -> tuple[str, Query, Query] | None:
    """The pane ``searchPanesLast`` names: its key, the clause of its selection and the search's query without it,
    ``limits`` and the other ``clauses``, each with the plan's node it was built from."""
    if request.last_pane is None:
        return None
    key, node = request.last_pane
    selection = next(clause for each, clause in clauses if each is node)
    return key, selection, all_of([*limits, *(clause for each, clause in clauses if each is not node)])


# -- a ranked list of keys (PRD-F48, PRD-O9) ---


def _lower_bound(answer: Mapping[str, object]) -> bool:
    """Whether the search's total says only "at least this many" (PRD-C9): ``track_total_hits`` is sent, but a server
    or a proxy in between may not honour it."""
    total = cast('SearchAnswer', answer)['hits']['total']
    return isinstance(total, Mapping) and total.get('relation') == 'gte'


# -- the start-up check (PRD-D8, decision 013) ---

#: The privilege ``_field_caps`` needs (MEASURED, decision 013): the ``read`` action group has it, ``search`` not
_FIELD_CAPS_PRIVILEGE = 'indices:data/read/field_caps'
#: What Elasticsearch grants for it: the index privilege ``view_index_metadata`` or ``read`` (READ 2026-12-16, the
#: "Required privileges" of its field capabilities API page)
_ELASTIC_FIELD_CAPS_PRIVILEGE = 'view_index_metadata or read'
_FORBIDDEN = 403
#: A ``_field_caps`` answer's ``fields``: each field's entries by mapped type
type _FieldCaps = Mapping[str, Mapping[str, Mapping[str, object]]]
#: The mapping types each declaration reads; ``match_only_text`` is ``text`` without positions or scores
_TEXT_TYPES = frozenset({'text', 'match_only_text'})
#: ``wildcard`` answers every search of a keyword column, though not its descending sort (MEASURED, decision 013)
_KEYWORD_TYPES = frozenset({'keyword', 'constant_keyword', 'wildcard'})
_DATE_TYPES = frozenset({'date', 'date_nanos'})
#: The declaration that reads a field of each mapping type; a type that is not here no column type reads
_FITTING: dict[str, str] = {
    **dict.fromkeys(_KEYWORD_TYPES, 'IndexColumn(..., text="keyword")'),
    **dict.fromkeys(
        _TEXT_TYPES, 'IndexColumn(..., text="text"), or text="text+keyword" if the field has a keyword sub-field'
    ),
    **{kind: f'IndexColumn(..., type="number", number="{kind}")' for kind in NUMBER_KINDS},
    **dict.fromkeys(_DATE_TYPES, 'Column(..., type="date")'),
    'boolean': 'Column(..., type="boolean")',
}


def _forbidden(error: Exception) -> bool:
    """Whether the server refused the call with a 403, as for a privilege the user lacks: opensearch-py's
    ``AuthorizationException`` carries 403; any other error whose ``status_code`` is 403 counts too."""
    status: object = getattr(error, 'status_code', None)
    return status == _FORBIDDEN


def _types(fields: _FieldCaps, field: str) -> dict[str, Mapping[str, object]]:
    """The types ``field`` is mapped as. ``unmapped`` marks the indices that lack it, whose documents just do not
    match, so it is no type."""
    return {kind: entry for kind, entry in fields.get(field, {}).items() if kind != 'unmapped'}


def _expected(column: Column) -> frozenset[str]:
    """The mapping types that fit ``column``'s declaration."""
    kind = column.number if isinstance(column, IndexColumn) else None
    return {
        'string': _KEYWORD_TYPES if text_kind(column) == 'keyword' else _TEXT_TYPES,
        'number': frozenset({kind} if kind else NUMBER_KINDS),
        'date': _DATE_TYPES,
        'boolean': frozenset({'boolean'}),
    }[type_of(column)]


def _steps(flags: list[str], *, key: bool) -> str:
    """The fix that takes a column out of what it cannot serve: declare each of ``flags`` False, and for the key, name
    another key, which is the whole fix when no flag is left to declare."""
    declare = f'Declare it {", ".join(f"{flag}=False" for flag in flags)}' if flags else ''
    if not key:
        return declare
    return f'{declare} and name another key' if declare else 'Name another key'


def _type_mismatch(column: Column, fields: _FieldCaps, *, key: bool) -> str | None:
    """Whether ``column``'s field is mapped once, as a type its declaration reads."""
    where = f'The column "{column.name}" reads the field "{column.source}"'
    types = _types(fields, column.source)
    if not types:
        return f"{where}, which is not mapped. Map the field, or correct the column's field=."
    if len(types) > 1:
        each = '; '.join(
            f'{kind} in {", ".join(cast("list[str]", entry.get("indices", [])))}' for kind, entry in types.items()
        )
        return f'{where}, which is mapped as {each}. No declaration fits each; map it one way in every index.'
    [mapped] = types
    if mapped in _expected(column):
        return None
    fix = _FITTING.get(mapped)
    if fix is None:
        reached = {'searchable': column.searchable, 'orderable': describe(column).orderable}
        flags = [flag for flag, set_ in reached.items() if set_]
        return f'{where}, mapped as {mapped}, which no column type reads. {_steps(flags, key=key)}.'
    return f'{where}, mapped as {mapped}, which its declaration does not read. Declare it {fix}.'


def _keyword_mismatch(column: Column, fields: _FieldCaps) -> str | None:
    """Whether a ``text+keyword`` column's keyword sub-field exists: without it an exact match, a wildcard and an
    order would find nothing or fail."""
    if type_of(column) != 'string' or text_kind(column) != 'text+keyword':
        return None
    sub = f'{column.source}.keyword'
    if set(_types(fields, sub)) <= _KEYWORD_TYPES and _types(fields, sub):
        return None
    return (
        f'The column "{column.name}" is read as text with a keyword sub-field, but "{column.source}" has no keyword '
        f'sub-field "{sub}". Declare it IndexColumn(..., text="text"), or map the sub-field.'
    )


def _searched(entry: Mapping[str, object], *, string: bool) -> bool:
    """Whether a filter answers on a field of this ``_field_caps`` entry. One mapped ``index: false`` answers
    ``searchable: false``; a number, date or boolean filter is then answered from doc values (``aggregatable``), and
    a string column's substring search finds nothing (MEASURED, decision 013)."""
    return entry.get('searchable') is not False or (not string and entry.get('aggregatable') is not False)


def _index_mismatch(column: Column, fields: _FieldCaps) -> str | None:
    """Whether every field a filter of ``column`` reads can be searched; a column no filter reaches reads none."""
    if not column.searchable:
        return None
    string = type_of(column) == 'string'
    read = [column.source, *([sub] if (sub := keyword_field(column)) else [])]
    for name in dict.fromkeys(read):
        if not all(_searched(entry, string=string) for entry in _types(fields, name).values()):
            return (
                f'The column "{column.name}" searches the field "{name}", which is not indexed, so a filter on it '
                'fails or finds nothing. Declare it searchable=False, or map the field with index: true.'
            )
    return None


def _sort_mismatch(column: Column, fields: _FieldCaps, *, key: bool, elastic: bool) -> str | None:
    """Whether the field an order or the key sorts ``column`` by can be sorted: one without doc values answers
    ``aggregatable: false``, and a sort on it fails the whole search; a ``wildcard`` field sorts descending in
    ascending order on OpenSearch 3 (MEASURED on 3.10.0, decision 013), and a page read from the end sorts descending
    even for an ascending order. Elasticsearch (``elastic``) sorts it right both ways (MEASURED 2026-12-16 on 9.5.7 and
    8.19.26), so there it fits."""
    if not (key or describe(column).orderable):
        return None
    field = keyword_field(column) or column.source
    types = _types(fields, field)
    fix = _steps(['orderable'] if describe(column).orderable else [], key=key)
    if 'wildcard' in types and not elastic:
        return f'The column "{column.name}" is sorted by "{field}", a wildcard field, which sorts wrongly. {fix}.'
    if all(entry.get('aggregatable') is not False for entry in types.values()):
        return None
    return (
        f'The column "{column.name}" is sorted by "{field}", which cannot be sorted (it has no doc values). {fix}, '
        'or map the field with doc values.'
    )


def _key_mismatch(column: Column, fields: _FieldCaps, *, key: bool) -> str | None:
    """Whether every index maps the field the key sorts ``column`` by. An order on another column names the type an
    index without its field assumes (``_unmapped_type``); the key does not, so that a key some documents lack fails
    loudly instead of leaving their order to chance, and a search fails on an index that does not map it."""
    field = keyword_field(column) or column.source
    unmapped = fields.get(field, {}).get('unmapped')
    if not key or unmapped is None:
        return None
    indices = ', '.join(cast('list[str]', unmapped.get('indices', [])))
    return (
        f'The column "{column.name}" is the key, sorted by "{field}", which is not mapped in {indices}, so every '
        'search fails on them. Map the field in every index (an index template does it, also for an index a rollover '
        'creates before its first document), or name another key.'
    )


def _list_mismatch(column: Column, fields: _FieldCaps) -> str | None:
    """Whether the field ``column``'s option list reads can be listed: one without doc values answers ``aggregatable:
    false``, and a ``terms`` aggregation on a ``wildcard`` field returns wrong buckets (OpenSearch issue 22992, open on
    2026-11-30)."""
    if not column.options:
        return None
    field = keyword_field(column) or column.source
    types = _types(fields, field)
    if 'wildcard' in types:
        return (
            f'The column "{column.name}" lists the values of "{field}", a wildcard field, whose counts OpenSearch gets '
            'wrong (Elasticsearch is not tested for them). Remove options=True, or map the field as keyword.'
        )
    if all(entry.get('aggregatable') is not False for entry in types.values()):
        return None
    return (
        f'The column "{column.name}" lists the values of "{field}", which has no doc values to count. Remove '
        'options=True, or map the field with doc values.'
    )


def _bucket_value(column: Column, bucket: _Bucket) -> object:
    """A ``terms`` bucket's value as the column's type holds it: a boolean's key is 1 or 0, its text ``true`` or
    ``false``."""
    if type_of(column) == 'boolean':
        return cast('_BooleanBucket', bucket)['key_as_string'] == 'true'
    return bucket['key']


# -- query building ---


def _get(source: Mapping[str, object], path: str) -> object:
    """``source[path]``, or the value at a dotted path through nested objects."""
    if path in source:
        return source[path]
    node = source
    *parents, last = path.split('.')
    for part in parents:
        child = node.get(part)
        if not isinstance(child, Mapping):
            return None
        node = cast('Mapping[str, object]', child)  # a JSON object's keys are text
    return node.get(last)


# -- answers ---


def _whole_number(value: object, minimum: int) -> int | None:
    return value if type(value) is int and value >= minimum else None


def _aggregations(answer: Mapping[str, object]) -> Mapping[str, Mapping[str, object]] | None:
    """The aggregations of a complete answer; None for one with no shard (a pattern that matches no index), which holds
    none (RUN on OpenSearch 3.10.0), so every list it reads is empty. Any other answer without them raises
    ``KeyError``, never reads as no lists."""
    if cast('Mapping[str, object]', answer['_shards'])['total'] == 0:
        return None
    return cast('Mapping[str, Mapping[str, object]]', answer['aggregations'])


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
    answer = _body(answer)
    if not isinstance(answer, Mapping):
        log.error('opensearch_answer_unverifiable', extra={'index': index, 'unreadable': ['answer']})
        return True
    fields = cast('Mapping[str, object]', answer)
    shards = fields.get('_shards')
    shard_fields: Mapping[str, object] = cast('Mapping[str, object]', shards) if isinstance(shards, Mapping) else {}
    counts = {name: _whole_number(shard_fields.get(name), 0) for name in ('total', 'successful', 'failed')}
    if _partial(fields, counts, index):
        return True
    if unreadable := _unread(fields, counts):
        log.error('opensearch_answer_unverifiable', extra={'index': index, 'unreadable': unreadable})
        return True
    if counts['total'] == 0:
        log.warning('opensearch_answer_no_shard', extra={'index': index})
    return False


def _partial(fields: Mapping[str, object], counts: Mapping[str, int | None], index: str) -> bool:
    """Whether the answer says it is partial (``partial_answer``), logged at ERROR when it is."""
    total, successful, failed = counts['total'], counts['successful'], counts['failed']
    # A shard may be missing from the answer without being counted as failed
    missing = total is not None and successful is not None and successful < total
    timed_out = fields.get('timed_out') is True
    if not (failed or missing or timed_out or _lost_clusters(fields)):
        return False
    log.error(
        'opensearch_answer_partial',
        extra={
            'index': index,
            'timed_out': timed_out,
            'shards_total': total,
            'shards_successful': successful,
            'shards_failed': failed,
        },
    )
    return True


def _lost_clusters(fields: Mapping[str, object]) -> bool:
    """Whether a cross-cluster search did not get a whole answer from every cluster: one was skipped, or (as
    Elasticsearch reports) failed, answered in part or is still running, whose shards may be in no count of
    ``_shards``; or fewer clusters answered than it searched, whatever the others are called."""
    clusters = fields.get('_clusters')
    if not isinstance(clusters, Mapping):
        return False
    counts = cast('Mapping[str, object]', clusters)
    total, successful = counts.get('total'), counts.get('successful')
    if type(total) is int and type(successful) is int and successful < total:
        return True
    lost = ('skipped', 'failed', 'partial', 'running')
    return any(type(count := counts.get(name)) is int and count > 0 for name in lost)


def _unread(fields: Mapping[str, object], counts: Mapping[str, int | None]) -> list[str]:
    """What of the answer could not be read, by its path: ``_shards`` or its counts, and ``timed_out``."""
    if isinstance(fields.get('_shards'), Mapping):
        unreadable = [f'_shards.{name}' for name, value in counts.items() if value is None]
    else:
        unreadable = ['_shards']
    if 'timed_out' in fields and not isinstance(fields['timed_out'], bool):
        unreadable.append('timed_out')
    return unreadable
