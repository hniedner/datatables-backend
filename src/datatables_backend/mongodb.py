"""DataTables from a MongoDB collection, with PyMongo's sync or async client (PRD-M1).

    people = MongoTable('people', [Column('name'), Column('city', field='address.city'), Column('born', type='date')])
    response = await people.fetch(params, AsyncMongoClient(...)['app'])

The handle is a PyMongo database, ``Database`` for ``fetch_sync`` and ``AsyncDatabase`` for ``fetch``; the table reads
the collection of its name from it on each request. A collection has no schema, so each column's declared ``type``
decides how it is compared (a string when none is declared).
"""

from __future__ import annotations

from collections.abc import Callable
from collections.abc import Collection
from collections.abc import Iterable
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING
from typing import Any
from typing import Protocol
from typing import TypedDict
from typing import cast

import bson
from bson import Binary
from bson import DBRef
from bson import Decimal128
from bson import MaxKey
from bson import MinKey
from bson import ObjectId
from bson import Regex
from bson import Timestamp
from bson import json_util
from bson.datetime_ms import DatetimeMS

from ._limits import copied
from ._lists import MAX_OPTIONS
from ._lists import Counted
from ._lists import Listing
from ._lists import check_max_options
from ._lists import check_options
from ._lists import check_searchbuilder_options
from ._lists import counts_asked
from ._lists import extension_lists
from ._lists import kept_list
from ._lists import last_pane_apart
from ._lists import listing
from ._lists import option_lists
from ._meaning import ranked_key_column
from ._meaning import ranked_keys
from ._meaning import ranked_rows
from ._mongodb.limits import filter_limit
from ._mongodb.lists import group_limit
from ._mongodb.lists import list_pipeline
from ._mongodb.lists import list_value
from ._mongodb.lists import named_as
from ._mongodb.query import Query
from ._mongodb.query import all_of
from ._mongodb.query import clause_of
from ._mongodb.query import type_of
from ._mongodb.ranked import ANOTHER_SPELLING
from ._mongodb.ranked import decoding_codec
from ._mongodb.ranked import key_forms
from ._mongodb.ranked import ranked_filter
from ._mongodb.ranked import ranked_key
from ._mongodb.ranked import ranked_value
from ._mongodb.ranked import read_as
from ._plan import Capabilities
from ._plan import Filter
from ._plan import Group
from ._plan import Mistakes
from ._plan import Plan
from ._plan import bounded_count
from ._plan import bounded_length
from ._plan import check_declaration
from ._plan import check_max_filtered_count
from ._plan import declared_key
from ._plan import mistake
from ._plan import plan
from ._plan import refused
from ._plan import too_many_rows
from ._plan import value_at
from .cache import AsyncTotalStore
from .cache import AsyncWaits
from .cache import KeptList
from .cache import OptionsCache
from .cache import SyncWaits
from .cache import TotalStore
from .cache import cache_key
from .cache import check_cache_namespace
from .cache import check_options_cache
from .cache import check_total_cache
from .cache import drive
from .cache import lists_of
from .cache import named_data
from .cache import note_uncached
from .cache import require_sync_store
from .cache import sends_as_written
from .cache import stored_total
from .columns import Column
from .protocol import ALL_ROWS
from .protocol import DTParams
from .protocol import DTResponse
from .protocol import InvalidFilterError
from .protocol import SchemaError
from .rows import RowHooks
from .rows import check_row_hooks

if TYPE_CHECKING:
    from pymongo.asynchronous.database import AsyncDatabase
    from pymongo.synchronous.database import Database

__all__ = ['MongoTable']

#: The document id, and the unique key when the table names none: every collection's documents have a unique one
_DOCUMENT_ID = '_id'


class _Find(TypedDict):
    """The keywords of one ``find``: the filter, the fields read, the order and the page."""

    filter: Query
    projection: Query
    sort: list[tuple[str, int]]
    skip: int
    limit: int


class _Waits(Protocol):
    """The database a flow sends its calls through, and the total store it reads through."""

    def key(self, collection: str, document: Query) -> str | None:
        """A cache key of ``document`` under this database (``_Mongo.key``)."""
        ...

    def list_key(self, collection: str, pipeline: list[Query]) -> str | None:
        """That of a column's list (``_Mongo.list_key``)."""
        ...

    async def find(self, collection: str, query: _Find) -> Sequence[Mapping[str, object]]: ...

    async def count(self, collection: str, flt: Query, limit: int | None = None) -> int:
        """The documents ``flt`` matches, at most ``limit`` of them when it is given."""
        ...

    async def aggregate(
        self, collection: str, pipeline: list[Query], *, natural: bool
    ) -> Sequence[Mapping[str, object]]: ...

    async def read_total(self, store: TotalStore | AsyncTotalStore, key: str) -> int | None: ...

    async def write_total(self, store: TotalStore | AsyncTotalStore, key: str, total: int) -> None: ...


# A list's ``aggregate`` with no clause reads the collection in its natural order: its ``$match`` (the field's type or
# empty value) can use an index on the field, and the planner then walks that whole index and fetches every document
# through it, 4.5 times slower than a scan of the collection (#478); a clause keeps the planner, which an index on the
# clause's field serves (#478, decision 025). The list of a column of several values matches the clauses alone, and
# reads every document they leave either way.
_NATURAL: Query = {'$natural': 1}


#: PyMongo's classes
_PACKAGES = frozenset(('pymongo',))


class _Mongo[DB: Database[Any] | AsyncDatabase[Any]]:
    """What ``fetch``'s and ``fetch_sync``'s databases share: the database, and the cache key of a document under it."""

    def __init__(self, database: DB, namespace: str | None) -> None:
        self.database: DB = database
        self.namespace: str | None = namespace

    def key(self, collection: str, document: Query, read: str = '') -> str | None:
        """A key of the total cache or the options cache (PRD-C15): whose documents (the app's ``cache_namespace``;
        no key without one), the database's name, the collection and ``document`` (the limits, or a list's pipeline) as
        BSON, so that two values of different types (an ObjectId and its text) never
        share one. The document is encoded with the database's own codec options, as PyMongo sends it: a value only
        they encode (a UUID under a ``uuidRepresentation``, a type of a ``TypeRegistry``) is keyed, never refused.
        ``read`` says how a list's values are read, so that two ways share none."""
        named = named_data(self.namespace, collection)
        if named is None:
            return None
        encoded = bson.encode(document, codec_options=self.database.codec_options)
        if asked := self._changes(encoded):
            return note_uncached(collection, asked)
        return cache_key('mongodb', named, self.database.name, collection, encoded.hex(), read)

    def list_key(self, collection: str, pipeline: list[Query]) -> str | None:
        """The key of a column's list by its ``pipeline`` (``key``); None where code of the app's reads the values."""
        read = read_as(self.database.codec_options)
        if read is None:
            return note_uncached(collection, 'a TypeDecoder or a document_class of your own')
        return self.key(collection, {'pipeline': pipeline}, read)

    @property
    def _client(self) -> object:
        return getattr(self.database, 'client', self.database)

    def _changes(self, encoded: bytes) -> str | None:
        """What may answer two users of one key differently, in words for the log: a class of the app's around the
        database, or the roles of the client's own user, as the ``cache_namespace`` may stand for several clients."""
        if not all(sends_as_written(each, _PACKAGES) for each in (self.database, self._client)):
            return f'the class {type(self.database).__name__} of your own'
        return '$$USER_ROLES' if b'$$USER_ROLES' in encoded else None


class _SyncMongo[D: Mapping[str, object]](_Mongo['Database[D]'], SyncWaits):
    """``fetch_sync``'s database in the one flow: each call answers at once."""

    async def find(self, collection: str, query: _Find) -> Sequence[Mapping[str, object]]:
        cursor = self.database[collection].find(**query)
        return list(cursor)

    async def count(self, collection: str, flt: Query, limit: int | None = None) -> int:
        found = self.database[collection]
        return found.count_documents(flt) if limit is None else found.count_documents(flt, limit=limit)

    async def aggregate(
        self, collection: str, pipeline: list[Query], *, natural: bool
    ) -> Sequence[Mapping[str, object]]:
        found = self.database[collection]
        return list(found.aggregate(pipeline, hint=_NATURAL) if natural else found.aggregate(pipeline))


class _AsyncMongo[D: Mapping[str, object]](_Mongo['AsyncDatabase[D]'], AsyncWaits):
    """``fetch``'s database in the one flow: each call is awaited."""

    async def find(self, collection: str, query: _Find) -> Sequence[Mapping[str, object]]:
        cursor = self.database[collection].find(**query)
        return await cursor.to_list()

    async def count(self, collection: str, flt: Query, limit: int | None = None) -> int:
        found = self.database[collection]
        return await (found.count_documents(flt) if limit is None else found.count_documents(flt, limit=limit))

    async def aggregate(
        self, collection: str, pipeline: list[Query], *, natural: bool
    ) -> Sequence[Mapping[str, object]]:
        found = self.database[collection]
        cursor = await (found.aggregate(pipeline, hint=_NATURAL) if natural else found.aggregate(pipeline))
        return await cursor.to_list()


@dataclass(frozen=True)
class _Request:
    #: The page's ``find``, whose filter is the whole request's: the limits and the user's filters
    find: _Find
    #: The limits alone, the base filter and the scope, which ``recordsTotal`` counts
    within: Query
    #: The request narrows the rows beyond the limits
    filtered: bool
    #: The total cache's key; empty when the table has no cache. It belongs to the request, since two async requests
    #: of one table run half way together.
    key: str | None
    #: The base filter and the scope, which every list is read under (PRD-R8)
    limits: list[Query]
    #: Every list the answer carries (PRD-R8)
    listing: Listing
    #: The counts of PRD-R8 are asked for and can differ from the totals
    counts_asked: bool
    #: The clauses SearchPanes' counts are read under: the limits and every filter of the request
    clauses: list[Query]
    #: The pane ``searchPanesLast`` names, by key, with the clauses its own counts are read under, without its
    #: selection; empty when it names no pane holding a value
    last_pane: dict[str, list[Query]]
    #: In the ranked list's order (PRD-O9): how the rows the page's ``find`` reads are ranked; None otherwise
    ranking: _Ranking | None


class MongoTable:
    """A DataTables view of a MongoDB collection. Build it once; ``fetch`` answers each request.

    Args:
        collection: The name of the collection (or view) to read, in the database passed to ``fetch``.
        columns: The columns the client may see, search and sort on; only their fields are read. A ``field`` may be a
            dotted path into sub-documents (``address.city``). ``type`` decides each comparison, a string when it is
            ``None``, and a number or a date is searched as its text (PRD-F23); a field holding an array needs a column
            declared ``many=True``.
        unique_key: The name of a declared column, or of several, whose values are unique for every document: the
            tie-breaker of every order (PRD-O3). ``None`` breaks ties on the document id ``_id``, which every
            document has and which is unique in a collection (a view that repeats it needs a key of its own).
        base_filter: A filter document that limits the documents the table shows at all; it applies to
            ``recordsTotal`` too. For a filter that differs per request, such as a user's documents, pass ``scope`` to
            ``fetch`` instead.
        row_hooks: Hooks that shape each row and add ``DT_RowId`` / ``DT_RowData``; a ``RowHooks``, else ``TypeError``.
        total_cache: Keeps ``recordsTotal`` for requests that filter: a ``TotalCache``, or any ``TotalStore``
            (``AsyncTotalStore`` for ``fetch`` only), PRD-C18; without a callable ``get`` and ``put``, ``TypeError``.
        max_options: The most entries of one option list (PRD-R8). Raises ``TypeError`` or ``ValueError`` unless a
            whole number of at least 1.
        options_cache: Keeps each option list for its TTL (PRD-C19); an ``OptionsCache``, else ``TypeError``.
        searchbuilder_options: Whether every answer that is not refused carries SearchBuilder's option lists (PRD-R8),
            of its columns declared ``options=True``. Raises ``TypeError`` unless a bool.
        max_filtered_count: Bounds the filtered count of a request that filters (PRD-C20): past this many matches,
            ``recordsFiltered`` is this number, ``recordsFilteredBounded`` is True, and the pages are the first this
            many matches; ``count_documents`` then stops one match past it. ``None``, the default, counts every match
            and leaves the key out. Raises ``TypeError`` or ``ValueError`` unless None or a whole number of at least 1.
    """

    def __init__(  # noqa: PLR0913  # public constructor: two positional arguments, every option keyword-only with a default
        self,
        collection: str,
        columns: Sequence[Column],
        *,
        unique_key: str | Sequence[str] | None = None,
        base_filter: Mapping[str, object] | None = None,
        row_hooks: RowHooks | None = None,
        total_cache: TotalStore | AsyncTotalStore | None = None,
        max_options: int = MAX_OPTIONS,
        options_cache: OptionsCache | None = None,
        searchbuilder_options: bool = False,
        max_filtered_count: int | None = None,
    ) -> None:
        self._options_cache: OptionsCache | None = check_options_cache(options_cache)
        self._searchbuilder_options: bool = check_searchbuilder_options(searchbuilder_options)
        self._bound: int | None = check_max_filtered_count(max_filtered_count)
        self._collection: str = collection
        self._columns: tuple[Column, ...] = tuple(columns)
        self._base_filter: Query | None = filter_limit(base_filter, 'base_filter')
        self._row_hooks: RowHooks = check_row_hooks(row_hooks)
        self._total_cache: TotalStore | AsyncTotalStore | None = check_total_cache(total_cache)
        self._max_options: int = check_max_options(max_options)
        check_declaration(self._columns, _describe)
        for column in self._columns:
            _check_field(column)
        check_options(self._columns, _describe, _unlistable)
        self._unique_key: tuple[Column, ...] = (
            (Column(_DOCUMENT_ID),) if unique_key is None else declared_key(self._columns, unique_key)
        )
        self._projection: Query = _projection(column.source for column in self._columns)

    async def fetch[D: Mapping[str, object]](
        self,
        params: DTParams,
        database: AsyncDatabase[D],
        /,
        *,
        scope: Mapping[str, object] | None = None,
        cache_namespace: str | None = None,
        ranked: Sequence[object] | None = None,
    ) -> DTResponse:
        """Answer one request on a database of PyMongo's ``AsyncMongoClient``.

        ``scope`` is a filter document that limits the documents for this request only, together with the table's
        ``base_filter``, to ``recordsTotal``, ``recordsFiltered`` and the page alike (PRD-F31). It is written in the
        terms of the stored fields, as ``base_filter`` is, and built by the server from the authenticated user and
        never from the request: a scope taken from the request would let a client choose another user's documents.
        Column hooks do not apply to it. ``None`` adds nothing; an empty mapping raises ``SchemaError``; anything else
        that is no mapping raises ``TypeError``. Requests with equal scopes may
        share a cached total; those with different ones never do (PRD-C15).

        A mistake the user can fix is answered with its ``errorCode`` (see ``DTResponse``) and logged once, before
        the page or a count is read; a refused answer then reads only ColumnControl's lists (PRD-R8). The page
        is read first, then the counts; a request for all rows (``length`` -1) counts first (PRD-C11) and is answered
        when at most the ``max_length`` the request was read with match, else refused with ``page_out_of_range`` and
        the counts. Any other failure raises, as PyMongo raises it.

        ``ranked`` is a list of row keys, best first, such as a semantic search answers: the documents are those whose
        unique key it holds, together with every other filter, and with no applied order they come in the list's
        order (PRD-F48, PRD-O9). It is a filter, so ``recordsTotal`` and both caches' keys do not change. A field
        declares no type, so each key is sent as it is: an ``ObjectId``, a ``str``, an ``int`` within signed 64 bits
        or a ``uuid.UUID``, and a key of another kind than the stored values matches no document, but an
        ``int`` also matches a double or a ``Decimal128`` equal to it, and a ``str`` of 24 hex digits also matches the
        ``ObjectId`` of that text, as a row shows an ``ObjectId``. At most 256 different keys, each taking one
        condition of the request's budget.

        Raises:
            TypeError: ``cache_namespace`` is not a ``str``; or ``ranked`` is given for a database without PyMongo's
                ``codec_options``, or is no sequence, is text or bytes, or holds a key that is None or of none of the
                kinds above (a ``bool``, a ``bson.Code``, a ``float``, a ``Decimal`` among them).
            ValueError: ``cache_namespace`` is empty; or ``ranked`` is given for a database whose codec options hold
                a ``TypeDecoder`` or a ``document_class`` other than ``dict``, ``SON``, ``OrderedDict`` and
                ``RawBSONDocument``, which may change the key a document holds, or holds an ``int`` outside
                signed 64 bits or a key the database's codec options do not encode (text that does not encode as
                UTF-8, a ``uuid.UUID`` without a ``uuidRepresentation``), or more than 256 different keys; or the
                table's unique key has several columns or is a column declared ``many=True``.
        """
        keys = self._ranked(ranked, database)
        return await self._fetch(params, _AsyncMongo(database, check_cache_namespace(cache_namespace)), scope, keys)

    def fetch_sync[D: Mapping[str, object]](
        self,
        params: DTParams,
        database: Database[D],
        /,
        *,
        scope: Mapping[str, object] | None = None,
        cache_namespace: str | None = None,
        ranked: Sequence[object] | None = None,
    ) -> DTResponse:
        """``fetch`` on a database of PyMongo's ``MongoClient``, with the same ``scope``, ``cache_namespace`` and
        ``ranked``.

        Raises:
            TypeError: the table's ``total_cache`` is an ``AsyncTotalStore``, which only ``fetch`` can await, or as
                ``fetch`` raises it.
            ValueError: as ``fetch`` raises it.
        """
        if self._total_cache is not None:
            require_sync_store(self._total_cache)
        keys = self._ranked(ranked, database)
        return drive(self._fetch(params, _SyncMongo(database, check_cache_namespace(cache_namespace)), scope, keys))

    def _ranked(self, ranked: object, database: object) -> tuple[object, ...] | None:
        """The app's ranked list, each key once, checked against the database's codec options (PRD-F48,
        ``ranked_key``). Without a list nothing of the database is read.

        Raises:
            ValueError: the key is no one column of one value per document.
        """
        if ranked is None:
            return None
        column = ranked_key_column(self._unique_key)
        if column.many:
            raise ValueError(
                f'ranked needs a unique key of one value per document, and this table\'s, "{column.name}", is declared '
                'many=True: declare unique_key= with one column whose values are unique for every document.'
            )
        return ranked_keys(ranked, ranked_key(decoding_codec(database)))

    async def _fetch(
        self, params: DTParams, waits: _Waits, scope: Mapping[str, object] | None, ranked: tuple[object, ...] | None
    ) -> DTResponse:
        """``fetch`` and ``fetch_sync``, written once: each call to the database goes through ``waits``. The lists come
        after the page and the counts, or after a refusal, which carries ColumnControl's only (PRD-R8)."""
        lists = listing(params, self._columns, builder=self._searchbuilder_options)
        limits = [limit for limit in (copied(self._base_filter), filter_limit(scope, 'scope')) if limit]
        try:
            request = self._request(params, (limits, ranked), lists, waits)
        except InvalidFilterError as found:
            kept = await self._read(lists.columns(refused=True), limits, waits)
            return extension_lists(refused(params, found), lists, kept)
        if params.length == ALL_ROWS:
            response = await self._all_rows(params, request, waits)
        else:
            response = await self._page(params, request, waits)
        return await self._with_lists(response, request, waits)

    async def _page(self, params: DTParams, request: _Request, waits: _Waits) -> DTResponse:
        """A page and its counts. A page of a bounded search ends at the bound (PRD-C20), and one that starts at or
        past it reads no document: PyMongo reads ``limit`` 0 as no limit."""
        length = bounded_length(params.length, params.start, self._bound, filters=request.filtered)
        documents: Sequence[Mapping[str, object]] = ()
        if length and request.ranking is not None:
            documents = await request.ranking.window(waits, self._collection, request.find, (params.start, length))
        elif length:
            documents = await waits.find(self._collection, {**request.find, 'limit': length})
        counted, total = await self._counts(waits, request)
        return self._response(params, documents, total, self._bounded(request, counted))

    def _request(
        self, params: DTParams, limited: tuple[list[Query], tuple[object, ...] | None], lists: Listing, waits: _Waits
    ) -> _Request:
        """What one request sends, built before anything is: ``limited`` is the limits and the app's ranked list.

        Raises:
            InvalidFilterError: the one of the user's mistakes that decides the answer, from the plan.
        """
        limits, ranked = limited
        request, compiled = self._compiled(params, ranked)
        # The ranked list is a filter as any other, under every count (PRD-F48)
        field = self._unique_key[0].source
        listed = ranked_filter(field, request.ranked)
        clauses = [*limits, *(clause for _, clause in compiled), *listed]
        ranking = None if request.ranked is None or not request.by_rank else _Ranking(field, request.ranked)
        return _Request(
            find=self._find(params, request, clauses, ranking),
            within=all_of(limits),
            filtered=request.filtered,
            key=waits.key(self._collection, {'limits': limits}) if self._total_cache is not None else None,
            limits=limits,
            listing=lists,
            counts_asked=counts_asked(params, filtered=request.filtered),
            clauses=clauses,
            last_pane=_last_pane(request, compiled, limits, listed),
            ranking=ranking,
        )

    def _compiled(
        self, params: DTParams, ranked: tuple[object, ...] | None
    ) -> tuple[Plan, list[tuple[Filter | Group, Query]]]:
        """The request's plan, and each of its filters beside its clause: every mistake of the plan and of the clauses
        is found before one is answered (``Mistakes``).

        Raises:
            InvalidFilterError: the one of the user's mistakes that decides the answer.
        """
        mistakes = Mistakes()
        request = plan(params, self._columns, _describe, mistakes, ranked)
        compiled: list[tuple[Filter | Group, Query]] = []
        for node in request.filters:
            with mistakes.part():
                compiled.append((node, clause_of(node)))
        with mistakes.part():
            _check_order(_sort(request, self._unique_key), len(self._unique_key))
        mistakes.raise_first()
        return request, compiled

    def _find(self, params: DTParams, request: Plan, clauses: list[Query], ranking: _Ranking | None) -> _Find:
        """The page's ``find``: the whole request's filter, the columns' fields, the order and the page. In the ranked
        list's order it reads the whole key field too, which ranks the rows (PRD-O9); the row is built from the
        declared columns, so the key goes no further."""
        return {
            'filter': all_of(clauses),
            'projection': (
                self._projection
                if ranking is None
                else _projection([*(column.source for column in self._columns), ranking.field])
            ),
            'sort': _sort(request, self._unique_key),
            'skip': params.start,
            'limit': params.length,  # all rows: `_all_rows` sets it from the filtered count
        }

    async def _all_rows(self, params: DTParams, request: _Request, waits: _Waits) -> DTResponse:
        """All rows (``length`` -1): the counts first (PRD-C11), then the ``filtered - start`` rows from ``start``. The
        empty page when ``start`` is at or past the end, with no ``find`` (PRD-C3); a refusal with the counts when more
        rows match than the request's maximum, or when the count is bounded (PRD-C12, PRD-C20). PyMongo reads
        ``limit`` 0 as no limit, which an empty page must not ask for."""
        counted, total = await self._counts(waits, request)
        filtered, bounded = self._bounded(request, counted)
        if params.start >= filtered:
            return self._response(params, [], total, (filtered, bounded))
        if (refusal := too_many_rows(params, total, filtered, params.max_length, bounded)) is not None:
            return refusal
        window = (params.start, filtered - params.start)
        documents = (
            await waits.find(self._collection, {**request.find, 'limit': window[1]})
            if request.ranking is None
            else await request.ranking.window(waits, self._collection, request.find, window)
        )
        return self._response(params, documents, total, (filtered, bounded))

    def _bounded(self, request: _Request, counted: int) -> tuple[int, bool | None]:
        """``recordsFiltered`` and ``recordsFilteredBounded`` of a filtered count (``bounded_count``, PRD-C20)."""
        return bounded_count(counted, self._bound, filters=request.filtered)

    def _response(
        self, params: DTParams, documents: Sequence[Mapping[str, object]], total: int, counted: tuple[int, bool | None]
    ) -> DTResponse:
        """The answer: ``counted`` is ``recordsFiltered`` and ``recordsFilteredBounded`` (``_bounded``)."""
        data = [
            cast('dict[str, object]', _walked(self._row_hooks.apply(self._row(document)), _json_ready))
            for document in documents
        ]
        filtered, bounded = counted
        return DTResponse(
            draw=params.draw, recordsTotal=total, recordsFiltered=filtered, recordsFilteredBounded=bounded, data=data
        )

    async def _counts(self, waits: _Waits, request: _Request) -> tuple[int, int]:
        """``recordsFiltered`` and ``recordsTotal``. A request that filters nothing counts once, and that count is
        written to the total store; one that filters counts its whole filter, at most one match past a bound (PRD-C20),
        and takes the total from the store, else counts the limits and writes it."""

        async def count() -> int:
            return await waits.count(self._collection, request.within)

        if not request.filtered:
            total = await stored_total(waits, self._total_cache, request.key, count, fresh=True)
            return total, total
        limit = None if self._bound is None else self._bound + 1
        filtered = await waits.count(self._collection, request.find['filter'], limit)
        return filtered, await stored_total(waits, self._total_cache, request.key, count)

    async def _with_lists(self, response: DTResponse, request: _Request, waits: _Waits) -> DTResponse:
        """``response`` with the option lists it carries (PRD-R8): a refusal ColumnControl's only. SearchPanes' counts
        are read when the request asks for them, for each pane that has a list, never from the options cache."""
        refusal = response.errorCode is not None
        kept = await self._read(request.listing.columns(refused=refusal), request.limits, waits)
        panes = request.listing.panes
        if panes and not refusal:
            response.searchPanes = option_lists(panes, kept, await self._pane_counts(request, kept, waits))
        return extension_lists(response, request.listing, kept)

    async def _pane_counts(self, request: _Request, kept: dict[str, KeptList], waits: _Waits) -> dict[str, KeptList]:
        """The counts of each pane that has a list, under the whole request; the pane ``searchPanesLast`` names
        without its own selection. None are read unless the request asks for them."""
        counts: dict[str, KeptList] = {}
        if not request.counts_asked:
            return counts
        for key, column in request.listing.panes.items():
            if kept[column.name].entries is not None:
                clauses = request.last_pane.get(key, request.clauses)
                counts[key] = await self._pane_count(column, clauses, (kept[column.name], request.limits), waits)
        return counts

    async def _pane_count(
        self, column: Column, clauses: list[Query], listed: tuple[KeptList, list[Query]], waits: _Waits
    ) -> KeptList:
        """One pane's counts under ``clauses``. Where they are the limits alone (the pane ``searchPanesLast`` names,
        filtered by its own selection alone) the counts are the totals: its list, read in this request without an
        options cache, is them, and no second ``aggregate`` runs. Else, and from a cache (counts are never cached),
        they are read by their own ``aggregate``."""
        kept, limits = listed
        if clauses == limits and self._options_cache is None:
            return kept
        pipeline = list_pipeline(column, clauses, self._max_options)
        counted = await self._aggregated(column, pipeline, waits, natural=not clauses)
        names = _names_of(kept)
        if type_of(column) != 'string' or _names_of(counted) <= names:
            return counted
        # a collation that ignores case names a group by any of its spellings: MongoDB finds the list's
        return await self._aggregated(column, [*pipeline, named_as(sorted(names))], waits, natural=not clauses)

    async def _read(self, columns: Sequence[Column], limits: list[Query], waits: _Waits) -> dict[str, KeptList]:
        """Each column's list under the ``limits``, by its name (``_list_of``)."""
        return {column.name: await self._list_of(column, limits, waits) for column in columns}

    async def _list_of(self, column: Column, limits: list[Query], waits: _Waits) -> KeptList:
        """A column's list under the ``limits``: from the options cache, else by its ``aggregate``, whose result the
        cache then keeps (PRD-C19)."""
        pipeline = list_pipeline(column, limits, self._max_options)
        cache = self._options_cache
        key = None if cache is None else waits.list_key(self._collection, pipeline)
        if cache is None or key is None:
            return await self._aggregated(column, pipeline, waits, natural=not limits)
        key = lists_of(cache).since_now(key)
        found = lists_of(cache).get(key)
        if found is None:
            found = await self._aggregated(column, pipeline, waits, natural=not limits)
            lists_of(cache).put(key, found)
        return found

    async def _aggregated(self, column: Column, pipeline: list[Query], waits: _Waits, *, natural: bool) -> KeptList:
        """A column's list by its ``aggregate``: the empty group apart, and the values whose text is one merged, their
        rows summed (``list_value``); over the cap when the read was cut at ``group_limit``. A read under the limit
        holds every value, and ``kept_list`` counts its entries against the cap."""
        groups = await waits.aggregate(self._collection, pipeline, natural=natural)
        values: dict[object, int] = {}
        empty = 0
        for group in groups:
            rows = cast('int', group['n'])
            if group['_id'] is None:
                empty += rows
            else:
                value = list_value(group['_id'])
                values[value] = values.get(value, 0) + rows
        counted = Counted(list(values.items()), empty, over=len(groups) >= group_limit(column, self._max_options))
        return kept_list(column, counted, self._max_options)

    def _row(self, document: Mapping[str, object]) -> dict[str, object]:
        return {column.name: _cell(column, value_at(document, column.source)) for column in self._columns}


def _names_of(listed: KeptList) -> set[str]:
    """The values of a list, without its empty entry."""
    return {value for value, _ in listed.entries or () if value is not None}


# -- a ranked list of keys (PRD-F48, PRD-O9) ---


@dataclass(frozen=True)
class _Ranking:
    """How the documents of a page in the ranked list's order are read and ranked (PRD-O9)."""

    #: The key's field
    field: str
    #: The app's list, each key once at its first place
    ranked: tuple[object, ...]

    async def window(
        self, waits: _Waits, collection: str, find: _Find, window: tuple[int, int]
    ) -> list[Mapping[str, object]]:
        """The documents of ``window``, a start and a length, in the list's order: ``find`` reads every match, at most
        a few for each key, in the tie-breaker's order (``limit`` 0 is PyMongo's no limit), and they are ranked here,
        each at the first place of a key that holds its key's value."""
        found = await waits.find(collection, {**find, 'skip': 0, 'limit': 0})
        first: dict[object, object] = {}
        for key in self.ranked:
            for form in key_forms(key):
                _ = first.setdefault(form, key)
        rows = ranked_rows(
            found,
            self.ranked,
            lambda document: first.get(ranked_value(value_at(document, self.field)), ANOTHER_SPELLING),
        )
        start, length = window
        return rows[start : start + length]


def _cell(column: Column, value: object) -> object:
    """A row's value of ``column``: on a column of several values always a list, a scalar as a list of one and a
    missing or null value as an empty list (#489)."""
    if not column.many:
        return _walked(value, _plain)
    if value is None:
        return []
    values: list[object] = cast('list[object]', value) if isinstance(value, list) else [value]
    return _walked(values, _plain)


def _check_field(column: Column) -> None:
    """Raise ``SchemaError`` for a field MongoDB would read as an operator (a part starting with ``$``) or as no field
    (an empty part of a dotted path), and for a column of several values declared orderable (#489)."""
    if column.many and column.orderable:
        raise SchemaError(
            f'The column "{column.name}" declares many=True and orderable=True, but MongoDB orders a field of several '
            'values by its least or greatest element and an empty array before a missing value: declare it without '
            'orderable=True.'
        )
    if any(part[:1] in {'', '$'} for part in column.source.split('.')):
        raise SchemaError(
            f'The column "{column.name}" reads the field {column.source!r}, which MongoDB does not read as a field: '
            'name it without a leading "$" and without an empty part between dots.'
        )


def _projection(fields: Iterable[str]) -> Query:
    """Each field once, but one inside another that is read (``_outermost``). The document id is left out unless a
    field read is it or inside it."""
    kept = _outermost(dict.fromkeys(fields))
    projection: Query = dict.fromkeys(kept, 1)
    if _DOCUMENT_ID not in {field.partition('.')[0] for field in kept}:
        projection[_DOCUMENT_ID] = 0
    return projection


def _outermost(fields: Collection[str]) -> list[str]:
    """Each field but one inside another of them (``a.b`` when ``a`` is one): MongoDB refuses the two together, and
    the outer one holds the inner."""
    return [field for field in fields if not any(field.startswith(f'{other}.') for other in fields)]


def _unlistable(column: Column) -> str | None:
    """Why MongoDB cannot list the column's values beyond the reasons every backend has: none."""
    del column
    return None


def _describe(column: Column) -> Capabilities:
    """Every column can be sorted by unless declared not to, holds a whole value, and is searched as its text, as on
    SQL (PRD-F23), unless it is a boolean, whose text is nothing a user reads in the cell. A column of several values
    is not sorted by, and only a string one is searched as text: a number or a date one takes one value (#489)."""
    kind = type_of(column)
    orderable = not column.many if column.orderable is None else column.orderable
    searched = kind == 'string' if column.many else kind != 'boolean'
    return Capabilities(kind, orderable, searched=searched, whole_string=True)


def _last_pane(
    request: Plan, compiled: list[tuple[Filter | Group, Query]], limits: list[Query], listed: list[Query]
) -> dict[str, list[Query]]:
    """The pane ``searchPanesLast`` names, by key, with the clauses its own counts are read under: the limits, every
    other filter's clause and the ranked list's (``last_pane_apart``); empty when it names no pane holding a value."""
    apart = last_pane_apart(request, compiled)
    return {} if apart is None else {apart[0]: [*limits, *apart[2], *listed]}


# -- order and rows ---

#: PyMongo's direction of an ascending entry and of a descending one
_DIRECTION = {False: 1, True: -1}


def _sort(request: Plan, key: tuple[Column, ...]) -> list[tuple[str, int]]:
    """The user's order, then the unique key (PRD-O3) in the direction of the first applied entry, ascending when
    there is none (PRD-O4). A field is named once, by its first entry: PyMongo keeps the last pair of a field, so a
    key on a field the order names (``_id`` under a column that reads it) would undo the direction asked for. MongoDB
    sorts a missing or null value lowest, as PRD-O2 asks."""
    descending = request.key_descending
    entries = [(item.column.source, item.descending) for item in request.order]
    entries += [(column.source, descending) for column in key]
    first: dict[str, bool] = {}
    for field, falling in entries:
        _ = first.setdefault(field, falling)
    return [(field, _DIRECTION[falling]) for field, falling in first.items()]


#: The most fields MongoDB sorts by (MEASURED on 8.0.40: 33 fail, "too many compound keys")
_MAX_SORTED = 32


def _check_order(order: list[tuple[str, int]], of_the_key: int) -> None:
    """Raise the user's mistake for an order by more fields than MongoDB sorts by, ``of_the_key`` of them the key's."""
    if len(order) > _MAX_SORTED:
        most = _MAX_SORTED - of_the_key
        raise mistake(
            'datatables_request_too_large',
            f'The request sorts by too many columns: this table sorts by at most {most}. Sort by fewer.',
        )


def _walked(value: object, convert: Callable[[object], object]) -> object:
    """``value`` with ``convert`` applied to each value in it that is no sub-document and no list, inside
    sub-documents and lists too."""
    match value:
        case Mapping():
            return {key: _walked(each, convert) for key, each in cast('Mapping[str, object]', value).items()}
        case list():
            return [_walked(each, convert) for each in cast('list[object]', value)]
        case _:
            return convert(value)


def _plain(value: object) -> object:
    """A value of the row the hooks receive (``_walked``): an ``ObjectId`` as its hex text and a ``Decimal128`` as a
    ``Decimal``."""
    match value:
        case ObjectId():
            return str(value)
        case Decimal128():
            return value.to_decimal()
        case _:
            return value


#: The BSON values no response can be written from: a regular expression, a timestamp, MinKey, MaxKey, a date outside
#: Python's (``DatetimeMS``, under the codec option ``datetime_conversion``) and binary data of a subtype other than 0
#: (a ``Binary``); binary data of subtype 0, which PyMongo gives as ``bytes``, too unless it is UTF-8, which the
#: response writes as its text.
_EXTENDED_JSON = (bytes, Regex, Timestamp, MinKey, MaxKey, DatetimeMS)


def _json_ready(value: object) -> object:
    """A value of a shaped row (``RowHooks.apply``, ``_walked``) as the response writes it: a BSON value no response
    can be written from as MongoDB's relaxed Extended JSON (``_EXTENDED_JSON``) and a ``DBRef`` as its document; any
    other as it is. It runs after the hooks, so a hook receives these values as PyMongo gives them, and a value that
    was answered before is answered the same."""
    if isinstance(value, DBRef):
        return _walked(_walked(value.as_doc(), _plain), _json_ready)
    if not isinstance(value, _EXTENDED_JSON) or (isinstance(value, bytes) and _text(value)):
        return value
    return cast('object', json_util.default(value, json_options=json_util.RELAXED_JSON_OPTIONS))


def _text(data: bytes) -> bool:
    """Whether ``data`` is binary data of subtype 0 that is UTF-8, which the response writes as its text."""
    if isinstance(data, Binary) and data.subtype != 0:
        return False
    try:
        _ = data.decode()
    except UnicodeDecodeError:
        return False
    return True
