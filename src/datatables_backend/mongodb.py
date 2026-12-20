"""DataTables from a MongoDB collection, with PyMongo's sync or async client (PRD-M1).

    people = MongoTable('people', [Column('name'), Column('city', field='address.city'), Column('born', type='date')])
    response = await people.fetch(params, AsyncMongoClient(...)['app'])

The handle is a PyMongo database, ``Database`` for ``fetch_sync`` and ``AsyncDatabase`` for ``fetch``; the table reads
the collection of its name from it on each request. A collection has no schema, so each column's declared ``type``
decides how it is compared (a string when none is declared).
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from datetime import datetime
from decimal import ROUND_CEILING
from decimal import ROUND_FLOOR
from decimal import Context
from decimal import Decimal
from decimal import Inexact
import math
import re
import string
from typing import TYPE_CHECKING
from typing import Protocol
from typing import TypedDict
from typing import assert_never
from typing import cast
from uuid import UUID

import bson
from bson import Binary
from bson import Code
from bson import DBRef
from bson import Decimal128
from bson import MaxKey
from bson import MinKey
from bson import ObjectId
from bson import Regex
from bson import Timestamp
from bson import json_util
from bson.codec_options import CodecOptions
from bson.datetime_ms import DatetimeMS
from bson.errors import InvalidDocument
from bson.raw_bson import RawBSONDocument
from bson.son import SON

from ._plan import MAX_OPTIONS
from ._plan import AnyEquals
from ._plan import AnyOneOf
from ._plan import Capabilities
from ._plan import Contains
from ._plan import Counted
from ._plan import Days
from ._plan import Empty
from ._plan import Equals
from ._plan import Filter
from ._plan import Group
from ._plan import Listing
from ._plan import Mistakes
from ._plan import Not
from ._plan import OneOf
from ._plan import Part
from ._plan import Plan
from ._plan import Range
from ._plan import bounded_count
from ._plan import bounded_length
from ._plan import check_declaration
from ._plan import check_max_filtered_count
from ._plan import check_max_options
from ._plan import check_options
from ._plan import check_searchbuilder_options
from ._plan import counts_asked
from ._plan import day_bounds
from ._plan import declared_key
from ._plan import extension_lists
from ._plan import kept_list
from ._plan import listing
from ._plan import option_lists
from ._plan import plan
from ._plan import ranked_key_column
from ._plan import ranked_keys
from ._plan import ranked_rows
from ._plan import refused
from ._plan import too_many_rows
from ._plan import without_trailing_zeros
from .cache import AsyncTotalStore
from .cache import AsyncWaits
from .cache import KeptList
from .cache import OptionsCache
from .cache import SyncWaits
from .cache import TotalStore
from .cache import cache_identity
from .cache import cache_key
from .cache import check_cache_namespace
from .cache import check_options_cache
from .cache import check_total_cache
from .cache import drive
from .cache import lists_of
from .cache import require_sync_store
from .columns import Column
from .columns import ColumnType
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

#: A filter document, a clause of one, or a projection, as PyMongo sends it
type _Query = dict[str, object]

#: The document id, and the unique key when the table names none: every collection's documents have a unique one
_DOCUMENT_ID = '_id'

#: The int64 range: a whole number within it is sent as an int, which MongoDB compares exactly with every number type
_INT64 = (-(2**63), 2**63 - 1)

#: The highest power of ten below 2**63, as ``Decimal.adjusted`` gives it: an int64 has at most 19 digits
_INT64_DIGITS = 18

#: Decimal128's own arithmetic (IEEE 754-2008 decimal128), with no trap: a value it cannot hold is rounded, and the
#: ``Inexact`` flag says so
_DECIMAL128 = Context(prec=34, Emin=-6143, Emax=6144, clamp=1, traps=[])

#: The number types a Decimal128 compares with exactly; a double is compared with a double
_EXACT_NUMBERS = ['int', 'long', 'decimal']

_DIGITS = '0123456789'

#: The last instant of 9999-12-31 a BSON date holds, and the first of 0001-01-01, which Python's dates span
_LAST_INSTANT = datetime(9999, 12, 31, 23, 59, 59, 999000)
_FIRST_INSTANT = datetime(1, 1, 1)


class _Find(TypedDict):
    """The keywords of one ``find``: the filter, the fields read, the order and the page."""

    filter: _Query
    projection: _Query
    sort: list[tuple[str, int]]
    skip: int
    limit: int


class _Waits(Protocol):
    """The database a flow sends its calls through, and the total store it reads through."""

    def key(self, collection: str, document: _Query) -> str | None:
        """A cache key of ``document`` (``_cache_key``) under this database."""
        ...

    async def find(self, collection: str, query: _Find) -> Sequence[Mapping[str, object]]: ...

    async def count(self, collection: str, flt: _Query, limit: int | None = None) -> int:
        """The documents ``flt`` matches, at most ``limit`` of them when it is given."""
        ...

    async def aggregate(
        self, collection: str, pipeline: list[_Query], *, natural: bool
    ) -> Sequence[Mapping[str, object]]: ...

    async def read_total(self, store: TotalStore | AsyncTotalStore, key: str) -> int | None: ...

    async def write_total(self, store: TotalStore | AsyncTotalStore, key: str, total: int) -> None: ...


# A list's ``aggregate`` with no clause reads the collection in its natural order: its ``$match`` (the field's type or
# empty value) can use an index on the field, and the planner then walks that whole index and fetches every document
# through it, 4.5 times slower than a scan of the collection (#478); a clause keeps the planner, which an index on the
# clause's field serves (#478, decision 025). The list of a column of several values matches the clauses alone, and
# reads every document they leave either way.
_NATURAL: _Query = {'$natural': 1}


def _cache_key(identity: str, database: str, collection: str, encoded: bytes) -> str:
    """A key of the total cache or the options cache: whose data (``identity``: the app's ``cache_namespace``, else the
    client), the database's name, the collection and a document (the limits, or a list's pipeline) as BSON, so that
    two values of different types (an ObjectId and its text) never share one. The document is encoded with the
    database's own codec options, as PyMongo sends it: a value only they encode (a UUID under a ``uuidRepresentation``,
    a type of a ``TypeRegistry``) is keyed, never refused."""
    return cache_key('mongodb', identity, database, collection, encoded.hex())


class _SyncMongo[D: Mapping[str, object]](SyncWaits):
    """``fetch_sync``'s database in the one flow: each call answers at once."""

    def __init__(self, database: Database[D], namespace: str | None = None) -> None:
        self.database: Database[D] = database
        self.namespace: str | None = namespace

    def key(self, collection: str, document: _Query) -> str | None:
        """The cache key of ``document``: whose documents (the app's ``cache_namespace``, else this client: a stand-in
        has none), which collection, and the document's exact BSON (PRD-C15)."""
        identity = cache_identity(self.namespace, getattr(self.database, 'client', self.database))
        return (
            None
            if identity is None
            else _cache_key(
                identity,
                self.database.name,
                collection,
                bson.encode(document, codec_options=self.database.codec_options),
            )
        )

    async def find(self, collection: str, query: _Find) -> Sequence[Mapping[str, object]]:
        cursor = self.database[collection].find(**query)
        return list(cursor)

    async def count(self, collection: str, flt: _Query, limit: int | None = None) -> int:
        found = self.database[collection]
        return found.count_documents(flt) if limit is None else found.count_documents(flt, limit=limit)

    async def aggregate(
        self, collection: str, pipeline: list[_Query], *, natural: bool
    ) -> Sequence[Mapping[str, object]]:
        found = self.database[collection]
        return list(found.aggregate(pipeline, hint=_NATURAL) if natural else found.aggregate(pipeline))


class _AsyncMongo[D: Mapping[str, object]](AsyncWaits):
    """``fetch``'s database in the one flow: each call is awaited."""

    def __init__(self, database: AsyncDatabase[D], namespace: str | None = None) -> None:
        self.database: AsyncDatabase[D] = database
        self.namespace: str | None = namespace

    def key(self, collection: str, document: _Query) -> str | None:
        """The cache key of ``document``: whose documents (the app's ``cache_namespace``, else this client: a stand-in
        has none), which collection, and the document's exact BSON (PRD-C15)."""
        identity = cache_identity(self.namespace, getattr(self.database, 'client', self.database))
        return (
            None
            if identity is None
            else _cache_key(
                identity,
                self.database.name,
                collection,
                bson.encode(document, codec_options=self.database.codec_options),
            )
        )

    async def find(self, collection: str, query: _Find) -> Sequence[Mapping[str, object]]:
        cursor = self.database[collection].find(**query)
        return await cursor.to_list()

    async def count(self, collection: str, flt: _Query, limit: int | None = None) -> int:
        found = self.database[collection]
        return await (found.count_documents(flt) if limit is None else found.count_documents(flt, limit=limit))

    async def aggregate(
        self, collection: str, pipeline: list[_Query], *, natural: bool
    ) -> Sequence[Mapping[str, object]]:
        found = self.database[collection]
        cursor = await (found.aggregate(pipeline, hint=_NATURAL) if natural else found.aggregate(pipeline))
        return await cursor.to_list()


@dataclass(frozen=True)
class _Request:
    #: The page's ``find``, whose filter is the whole request's: the limits and the user's filters
    find: _Find
    #: The limits alone, the base filter and the scope, which ``recordsTotal`` counts
    within: _Query
    #: The request narrows the rows beyond the limits
    filtered: bool
    #: The total cache's key; empty when the table has no cache. It belongs to the request, since two async requests
    #: of one table run half way together.
    key: str | None
    #: The base filter and the scope, which every list is read under (PRD-R8)
    limits: list[_Query]
    #: Every list the answer carries (PRD-R8)
    listing: Listing
    #: The counts of PRD-R8 are asked for and can differ from the totals
    counts_asked: bool
    #: The clauses SearchPanes' counts are read under: the limits and every filter of the request
    clauses: list[_Query]
    #: The pane ``searchPanesLast`` names, by key, and the clauses its own counts are read under, without its
    #: selection; None when it names no pane holding a value
    last_pane: tuple[str, list[_Query]] | None
    #: In the ranked list's order (PRD-O9): how the rows the page's ``find`` reads are ranked; None otherwise
    ranking: _Ranking | None


class MongoTable:
    """A DataTables view of a MongoDB collection. Build it once; ``fetch`` answers each request.

    Args:
        collection: The name of the collection (or view) to read, in the database passed to ``fetch``.
        columns: The columns the client may see, search and sort on; only their fields are read. A ``field`` may be a
            dotted path into sub-documents (``address.city``). ``type`` decides each comparison, a string when it is
            ``None``, and a number or a date is searched as its text (PRD-F23); a field holding an array is not
            supported (its elements would match one by one).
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
        searchbuilder_options: Whether every answer carries SearchBuilder's option lists (PRD-R8). Raises
            ``TypeError`` unless a bool.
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
        self._base_filter: _Query | None = dict(base_filter) if base_filter else None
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
        self._projection: _Query = _projection(self._columns)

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
        Column hooks do not apply to it. ``None``, and an empty mapping, add nothing. Requests with equal scopes may
        share a cached total; those with different ones never do (PRD-C15).

        A mistake the user can fix is answered with its ``errorCode`` (see ``DTResponse``) and logged once, before
        anything is sent. The page is read first, then the counts; a request for all rows (``length`` -1) counts first
        (PRD-C11) and is answered when at most the ``max_length`` the request was read with match, else refused with
        ``page_out_of_range`` and the counts. Any other failure raises, as PyMongo raises it.

        ``ranked`` is a list of row keys, best first, such as a semantic search answers: the documents are those whose
        unique key it holds, together with every other filter, and with no applied order they come in the list's
        order (PRD-F48, PRD-O9). It is a filter, so ``recordsTotal`` and both caches' keys do not change. A field
        declares no type, so each key is sent as it is: an ``ObjectId``, a ``str``, an ``int`` within signed 64 bits
        or a ``uuid.UUID``, and a key of another kind than the stored values matches no document. A ``str`` of 24 hex
        digits also matches the ``ObjectId`` of that text, as a row shows an ``ObjectId``. At most 256 different keys,
        each taking one condition of the request's budget.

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
        ``_ranked_key``). Without a list nothing of the database is read.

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
        return ranked_keys(ranked, _ranked_key(_decoding_codec(database)))

    async def _fetch(
        self, params: DTParams, waits: _Waits, scope: Mapping[str, object] | None, ranked: tuple[object, ...] | None
    ) -> DTResponse:
        """``fetch`` and ``fetch_sync``, written once: each call to the database goes through ``waits``. The lists come
        after the page and the counts, or after a refusal, which carries ColumnControl's only (PRD-R8)."""
        lists = listing(params, self._columns, builder=self._searchbuilder_options)
        limits = [limit for limit in (self._base_filter, dict(scope) if scope else None) if limit]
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
        self, params: DTParams, limited: tuple[list[_Query], tuple[object, ...] | None], lists: Listing, waits: _Waits
    ) -> _Request:
        """What one request sends, built before anything is: ``limited`` is the limits and the app's ranked list.

        Raises:
            InvalidFilterError: the one of the user's mistakes that decides the answer, from the plan.
        """
        limits, ranked = limited
        mistakes = Mistakes()
        request = plan(params, self._columns, _describe, mistakes, ranked)
        compiled: list[tuple[Filter | Group, _Query]] = []
        for node in request.filters:
            with mistakes.part():
                compiled.append((node, _compile(node)))
        mistakes.raise_first()
        # The ranked list is a filter as any other, under every count (PRD-F48)
        field = self._unique_key[0].source
        listed: list[_Query] = [] if request.ranked is None else [{field: {'$in': _sent(request.ranked)}}]
        clauses = [*limits, *(clause for _, clause in compiled), *listed]
        ranking = _Ranking(field, request.ranked) if request.ranked is not None and request.by_rank else None
        find: _Find = {
            'filter': _and(clauses),
            'projection': self._projection if ranking is None else _with_key(self._projection, field),
            'sort': _sort(request, self._unique_key),
            'skip': params.start,
            'limit': params.length,  # all rows: `_all_rows` sets it from the filtered count
        }
        last_pane = None
        if request.last_pane is not None:
            key, selection = request.last_pane
            last_pane = key, [*limits, *(clause for node, clause in compiled if node is not selection), *listed]
        return _Request(
            find=find,
            within=_and(limits),
            filtered=request.filtered,
            key=waits.key(self._collection, {'limits': limits}) if self._total_cache is not None else None,
            limits=limits,
            listing=lists,
            counts_asked=counts_asked(params, filtered=request.filtered),
            clauses=clauses,
            last_pane=last_pane,
            ranking=ranking,
        )

    async def _all_rows(self, params: DTParams, request: _Request, waits: _Waits) -> DTResponse:
        """All rows (``length`` -1): the counts first (PRD-C11), then the ``filtered - start`` rows from ``start``. The
        empty page when ``start`` is at or past the end, with no ``find`` (PRD-C3); a refusal with the counts when more
        rows match than the request's maximum, or when the count is bounded (PRD-C12, PRD-C20). PyMongo reads
        ``limit`` 0 as no limit, so it is never sent."""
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
            cast('dict[str, object]', _json_ready(self._row_hooks.apply(self._row(document)))) for document in documents
        ]
        filtered, bounded = counted
        return DTResponse(
            draw=params.draw, recordsTotal=total, recordsFiltered=filtered, recordsFilteredBounded=bounded, data=data
        )

    async def _counts(self, waits: _Waits, request: _Request) -> tuple[int, int]:
        """``recordsFiltered`` and ``recordsTotal``. A request that filters nothing counts once, and that count is
        written to the total store; one that filters counts its whole filter, at most one match past a bound (PRD-C20),
        and takes the total from the store, else counts the limits and writes it."""
        if not request.filtered:
            total = await waits.count(self._collection, request.within)
            if self._total_cache is not None and request.key is not None:
                await waits.write_total(self._total_cache, request.key, total)
            return total, total
        limit = None if self._bound is None else self._bound + 1
        filtered = await waits.count(self._collection, request.find['filter'], limit)
        if self._total_cache is None or request.key is None:  # no key: a client no weak reference follows
            return filtered, await waits.count(self._collection, request.within)
        cached = await waits.read_total(self._total_cache, request.key)
        if cached is not None:
            return filtered, cached
        total = await waits.count(self._collection, request.within)
        await waits.write_total(self._total_cache, request.key, total)
        return filtered, total

    async def _with_lists(self, response: DTResponse, request: _Request, waits: _Waits) -> DTResponse:
        """``response`` with the option lists it carries (PRD-R8): a refusal ColumnControl's only. SearchPanes' counts
        are read when the request asks for them, for each pane that has a list, never from the options cache."""
        refusal = response.errorCode is not None
        kept = await self._read(request.listing.columns(refused=refusal), request.limits, waits)
        panes = request.listing.panes
        if panes and not refusal:
            counts: dict[str, KeptList] = {}
            if request.counts_asked:
                for key, column in panes.items():
                    if kept[column.name].entries is not None:
                        counts[key] = await self._counts_of(key, column, request, waits)
            response.searchPanes = option_lists(panes, kept, counts)
        return extension_lists(response, request.listing, kept)

    async def _counts_of(self, key: str, column: Column, request: _Request, waits: _Waits) -> KeptList:
        """The counts of one pane under the whole request; the pane ``searchPanesLast`` names, without its own
        selection."""
        last = request.last_pane
        clauses = last[1] if last is not None and last[0] == key else request.clauses
        pipeline = _list_pipeline(column, clauses, self._max_options)
        groups = await waits.aggregate(self._collection, pipeline, natural=not clauses)
        return kept_list(column, self._counted(column, groups), self._max_options)

    async def _read(self, columns: Sequence[Column], limits: list[_Query], waits: _Waits) -> dict[str, KeptList]:
        """Each column's list under the ``limits``, by its name: from the options cache, else by its ``aggregate``,
        whose result the cache then keeps (PRD-C19)."""
        kept: dict[str, KeptList] = {}
        cache = self._options_cache
        for column in columns:
            pipeline = _list_pipeline(column, limits, self._max_options)
            key = waits.key(self._collection, {'pipeline': pipeline}) if cache is not None else None
            found = lists_of(cache).get(key) if cache is not None and key is not None else None
            if found is None:
                found = kept_list(
                    column,
                    self._counted(column, await waits.aggregate(self._collection, pipeline, natural=not limits)),
                    self._max_options,
                )
                if cache is not None and key is not None:
                    lists_of(cache).put(key, found)
            kept[column.name] = found
        return kept

    def _counted(self, column: Column, groups: Sequence[Mapping[str, object]]) -> Counted:
        """A column's values from its groups: the empty group apart, and the values whose text is one merged, their
        rows summed (``_list_value``); over the cap when the read was cut at ``_group_limit``. A read under the limit
        holds every value, and ``kept_list`` counts its entries against the cap."""
        values: dict[object, int] = {}
        empty = 0
        for group in groups:
            rows = cast('int', group['n'])
            if group['_id'] is None:
                empty += rows
            else:
                value = _list_value(group['_id'])
                values[value] = values.get(value, 0) + rows
        return Counted(list(values.items()), empty, over=len(groups) >= _group_limit(column, self._max_options))

    def _row(self, document: Mapping[str, object]) -> dict[str, object]:
        return {column.name: _cell(column, _get(document, column.source)) for column in self._columns}


# -- a ranked list of keys (PRD-F48, PRD-O9) ---

#: What a row's key is ranked as when no ranked key can equal it: a value of no key kind, such as a fraction, a NaN, a
#: bool, a document or an array. Its row, which the database matched under another spelling of a key, comes after
#: every ranked row (PRD-O9)
_ANOTHER_SPELLING = object()

_HEX_DIGITS = frozenset(string.hexdigits)

#: The hex digits of an ``ObjectId``'s text
_OBJECT_ID_DIGITS = 24

#: The kinds of key a ranked list holds on MongoDB (PRD-F48); a ``bool`` is an ``int`` to Python and a ``Code`` a
#: ``str``, and neither is one of them
type _Key = int | str | ObjectId | UUID


def _is_key(value: object) -> bool:
    """Whether ``value`` is of a kind of ``_Key``."""
    return isinstance(value, int | str | ObjectId | UUID) and not isinstance(value, bool | Code)


def _exact(value: _Key) -> _Key:
    """``value`` of exactly its kind's type: an ``int`` or a ``str`` whatever a subclass (``Int64``) adds, so that it
    hashes and equals as any key of its kind does."""
    if isinstance(value, int):
        return int.__int__(value)
    return str.__str__(value) if isinstance(value, str) else value


#: The document classes a ranked list is read through: PyMongo's own, which keep each value as bson decodes it. Any
#: other may change a value as it is set (a key's ObjectId stored as its text), so that the ranking misses it
_PLAIN_DOCUMENTS = (dict, SON, OrderedDict, RawBSONDocument)


def _decoding_codec(database: object) -> CodecOptions[Mapping[str, object]]:
    """The database's codec options, which decode BSON into PyMongo's own types, as the ranking reads a document's
    key (``_ranked_value``, PRD-F48).

    Raises:
        TypeError: the database has no ``CodecOptions``: it is no PyMongo database.
        ValueError: they hold a ``TypeDecoder``, or a ``document_class`` of none of ``_PLAIN_DOCUMENTS``, either of
            which may turn a key into a value of the app's own.
    """
    codec_options: object = getattr(database, 'codec_options', None)
    if not isinstance(codec_options, CodecOptions):
        raise TypeError(
            'ranked needs a PyMongo Database or AsyncDatabase, whose codec_options say how a key is sent and read, '
            'and this database has none: pass the database of a MongoClient or an AsyncMongoClient.'
        )
    options = cast('CodecOptions[Mapping[str, object]]', codec_options)
    # bson's own map of the decoders it applies, on every supported PyMongo: the public `codecs` came after 4.13
    if vars(options.type_registry)['_decoder_map']:
        raise ValueError(
            "ranked needs a database whose codec options decode BSON into PyMongo's own types, and this one's "
            'type_registry holds a TypeDecoder, which changes the type of the key a document holds: pass '
            'database.with_options(codec_options=database.codec_options.with_options(type_registry=TypeRegistry())).'
        )
    if options.document_class not in _PLAIN_DOCUMENTS:
        raise ValueError(
            "ranked needs a database whose codec options decode documents into PyMongo's own mappings, and this one's "
            f'document_class is {options.document_class.__name__}, which may change the key a document holds: '
            'pass database.with_options(codec_options=database.codec_options.with_options(document_class=dict)).'
        )
    return options


#: The number types a key of a ranked list is not, though rows may hold them: the key is the int they equal
_NUMBERS = (float, Decimal, Decimal128)


def _check_kind(place: int, key: object) -> None:
    """Raise ``TypeError`` for a key at ``place`` of none of the kinds of ``_Key``; for a number, which rows of
    doubles and Decimal128s carry, the message names the ``int`` that matches them."""
    if isinstance(key, _NUMBERS):
        raise TypeError(
            f'ranked[{place}] is of type {type(key).__name__}, and a number key of a ranked list on MongoDB is an int, '
            'which also matches the doubles and Decimal128s MongoDB finds equal to it: pass a whole number as '
            'int(key); a fraction is no key.'
        )
    if not _is_key(key):
        raise TypeError(
            f'ranked[{place}] is of type {type(key).__name__}, and a key of a ranked list on MongoDB is an int, a str, '
            'an ObjectId or a uuid.UUID: pass each key as the rows carry it.'
        )


def _ranked_key(codec_options: CodecOptions[Mapping[str, object]]) -> Callable[[int, object], object]:
    """The word on one key of a ranked list and its place (``ranked_keys``): the key as it is sent, of exactly its
    kind's type (``_exact``), once the database's codec options encode it as PyMongo would send it.

    Raises:
        TypeError: the key is of none of the kinds of ``_Key``.
        ValueError: an ``int`` outside signed 64 bits, or a key the codec options do not encode.
    """

    def key_of(place: int, key: object) -> object:
        _check_kind(place, key)
        sent = _exact(cast('_Key', key))
        if isinstance(sent, int) and not _INT64[0] <= sent <= _INT64[1]:
            raise ValueError(
                f'ranked[{place}] is a whole number outside the signed 64 bits MongoDB holds, {_INT64[0]} to '
                f'{_INT64[1]}: no document holds it, so leave it out.'
            )
        try:
            _ = bson.encode({'key': sent}, codec_options=codec_options)
        except (ValueError, InvalidDocument) as cause:
            raise ValueError(
                f"ranked[{place}] is a key of type {type(key).__name__} the database's codec options do not encode: "
                'pass text that encodes as UTF-8, and a uuid.UUID only through a client with a uuidRepresentation.'
            ) from cause
        return sent

    return key_of


def _forms(key: object) -> tuple[object, ...]:
    """The values a ranked key is sent as: itself, and for text of 24 hex digits the ``ObjectId`` of that text too,
    which a row shows as that text (PRD-F48)."""
    if isinstance(key, str) and len(key) == _OBJECT_ID_DIGITS and _HEX_DIGITS.issuperset(key):
        return key, ObjectId(key)
    return (key,)


def _sent(ranked: Sequence[object]) -> list[object]:
    """The values of the ranked list's ``$in``: each key's forms, each value once."""
    return list(dict.fromkeys(form for key in ranked for form in _forms(key)))


def _ranked_value(value: object) -> object:
    """A row's key in the form a ranked key equals it: of a kind of ``_Key`` as ``_exact`` gives it, and a whole double
    or a whole ``Decimal128`` as the ``int`` MongoDB finds equal to it; any other value, a ``bool`` and a ``Code``
    among them, as ``_ANOTHER_SPELLING``. It never raises, whatever the thread's decimal context traps: a value the
    list cannot rank only comes last."""
    if isinstance(value, float):
        return int(value) if math.isfinite(value) and value.is_integer() else _ANOTHER_SPELLING
    if isinstance(value, Decimal128):
        return _whole_key(value.to_decimal())
    return _exact(cast('_Key', value)) if _is_key(value) else _ANOTHER_SPELLING


def _whole_key(number: Decimal) -> object:
    """``number`` as the ``int`` it equals when it is a whole number of at most 19 digits, which every key within
    signed 64 bits is; else ``_ANOTHER_SPELLING``. The magnitude is read before ``int()``, which would write out every
    digit of an exponent of thousands, and nothing here rounds, so no trap of the decimal context is signalled."""
    if not number.is_finite() or (not number.is_zero() and number.adjusted() > _INT64_DIGITS):
        return _ANOTHER_SPELLING
    return int(number) if number == number.to_integral_value() else _ANOTHER_SPELLING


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
            for form in _forms(key):
                _ = first.setdefault(form, key)
        rows = ranked_rows(
            found, self.ranked, lambda document: first.get(_ranked_value(_get(document, self.field)), _ANOTHER_SPELLING)
        )
        start, length = window
        return rows[start : start + length]


def _with_key(projection: _Query, field: str) -> _Query:
    """``projection`` reading the whole key field too, which ranks the rows (PRD-O9): unchanged when it reads the field
    or a field the key is inside, as a declared key column's is; else (the document id) the field replaces its
    exclusion and the parts of it a column reads (``_id.x``), which MongoDB refuses beside it and which the whole field
    holds. The row is built from the declared columns, so the key goes no further."""
    if any(kept == 1 and (field == name or field.startswith(f'{name}.')) for name, kept in projection.items()):
        return projection
    inside = f'{field}.'
    return {
        **{name: kept for name, kept in projection.items() if name != field and not name.startswith(inside)},
        field: 1,
    }


def _cell(column: Column, value: object) -> object:
    """A row's value of ``column``: on a column of several values always a list, a scalar as a list of one and a
    missing or null value as an empty list (#489)."""
    if not column.many:
        return _plain(value)
    if value is None:
        return []
    values: list[object] = cast('list[object]', value) if isinstance(value, list) else [value]
    return _plain(values)


def _check_field(column: Column) -> None:
    """Raise ``SchemaError`` for a field MongoDB would read as an operator (a part starting with ``$``) or as no field
    (an empty part of a dotted path), and for a column of several values declared orderable (#489)."""
    if column.many and column.orderable:
        raise SchemaError(
            f'The column "{column.name}" declares many=True and orderable=True, but MongoDB orders a field of several '
            'values by its least or greatest element and an empty array before a missing value: declare it without '
            'orderable=True.'
        )
    parts = column.source.split('.')
    if any(not part or part.startswith('$') for part in parts):
        raise SchemaError(
            f'The column "{column.name}" reads the field {column.source!r}, which MongoDB does not read as a field: '
            'name it without a leading "$" and without an empty part between dots.'
        )


def _projection(columns: Sequence[Column]) -> _Query:
    """Each column's field, but one inside another that is read (``a.b`` when ``a`` is): MongoDB refuses the two
    together. The document id is left out unless a column reads it."""
    fields = list(dict.fromkeys(column.source for column in columns))
    kept = [field for field in fields if not any(field.startswith(f'{other}.') for other in fields)]
    projection: _Query = dict.fromkeys(kept, 1)
    if not any(field == _DOCUMENT_ID or field.startswith(f'{_DOCUMENT_ID}.') for field in kept):
        projection[_DOCUMENT_ID] = 0
    return projection


#: The BSON types a listed column's values are read from, by the column's type (a date is not listed)
_LISTED_TYPES: dict[ColumnType, str | list[str]] = {
    'string': 'string',
    'number': ['int', 'long', 'double', 'decimal'],
    'boolean': 'bool',
}


def _unlistable(column: Column) -> str | None:
    """Why MongoDB cannot list the column's values beyond the reasons every backend has: none."""
    del column
    return None


def _many_list_pipeline(column: Column, clauses: Sequence[_Query], max_options: int) -> list[_Query]:
    """The ``aggregate`` of the list of a column of several values (#493): each document under ``clauses`` gives its
    distinct elements of the column's type that are not empty, a scalar being one element, so an entry counts the
    documents its selection finds; a double is read as the decimal its text names (``$toString`` writes its shortest
    round-trip text, as ``_list_value`` reads it), so it is one element with an int or a Decimal128 of that value; a
    document with no element that is not empty is the one empty group (PRD-D24), and one whose only elements are of
    another type is in no group; and at most ``_group_limit`` groups."""
    path = f'${column.source}'
    kind = _type_of(column)
    types = _LISTED_TYPES[kind]
    elements = {'$cond': [{'$isArray': path}, path, [path]]}
    filled = {'$not': [{'$in': ['$$this', [None, '']]}]} if kind == 'string' else {'$ne': ['$$this', None]}
    typed = {'$in': [{'$type': '$$this'}, types if isinstance(types, list) else [types]]}
    listed: object = {'$filter': {'input': elements, 'cond': {'$and': [typed, filled]}}}
    if kind == 'number':
        as_decimal = {'$toDecimal': {'$toString': '$$this'}}
        listed = {
            '$map': {'input': listed, 'in': {'$cond': [{'$eq': [{'$type': '$$this'}, 'double']}, as_decimal, '$$this']}}
        }
    empty = {'$eq': [{'$size': {'$filter': {'input': elements, 'cond': filled}}}, 0]}
    return [
        {'$match': _and(clauses)},
        {'$project': {'_id': 0, 'v': {'$cond': [empty, [None], {'$setUnion': [listed]}]}}},
        {'$unwind': '$v'},
        {'$group': {'_id': '$v', 'n': {'$sum': 1}}},
        {'$limit': _group_limit(column, max_options)},
    ]


def _list_pipeline(column: Column, clauses: Sequence[_Query], max_options: int) -> list[_Query]:
    """The ``aggregate`` of a column's list under ``clauses``: the documents whose value is of the column's type or
    empty, and no array, also none reached through an array of sub-documents (a stated limit); their values grouped, a
    missing, null or ``''`` value as the one empty group (PRD-F47); and at most ``_group_limit`` groups. A column of
    several values has a pipeline of its own (``_many_list_pipeline``)."""
    if column.many:
        return _many_list_pipeline(column, clauses, max_options)
    field = column.source
    kind = _type_of(column)
    match: _Query = {
        '$and': [
            *clauses,
            {'$or': [{field: {'$type': _LISTED_TYPES[kind]}}, _empty(column, kind)]},
            {'$expr': {'$not': {'$isArray': f'${field}'}}},
        ]
    }
    value = f'${field}'
    empty = {'$in': [{'$ifNull': [value, None]}, [None, '']]}
    group: _Query = {'_id': {'$cond': [empty, None, value]}, 'n': {'$sum': 1}}
    return [{'$match': match}, {'$group': group}, {'$limit': _group_limit(column, max_options)}]


def _group_limit(column: Column, max_options: int) -> int:
    """The most groups a list is read with: one more than a full list can hold, so that a list over the cap is told
    from a full one, the empty group included. A number's text may be held by three groups (an int, a double and a
    Decimal128, which ``_list_value`` merges), so a number column reads three for each entry and the empty group: a
    read cut at the limit then holds more entries than ``max_options``, and one under it holds them all."""
    per_entry = 3 if _type_of(column) == 'number' else 1
    return per_entry * max_options + 2


#: The one NaN every NaN is listed as: a NaN equals nothing, not even itself, so each would be an entry of its own
_NAN = Decimal('NaN')


def _list_value(value: object) -> object:
    """A grouped value as the list holds it: a double or a Decimal128 as the decimal its text names, an int as it is
    (which equals that decimal and hashes as it does), so an int 1, a double 1.0 and a Decimal128 ``1`` are one entry,
    and a double 1.01 and a Decimal128 ``1.01`` another. A NaN is the one ``_NAN`` and an infinity its decimal, listed
    as ``NaN``, ``Infinity`` and ``-Infinity`` (PRD-R8). Any other value as it is."""
    match value:
        case float():
            number = Decimal(repr(value))
        case Decimal128():
            number = value.to_decimal()
        case _:
            return value
    if number.is_nan():
        return _NAN
    return without_trailing_zeros(number) if number.is_finite() else number


def _type_of(column: Column) -> ColumnType:
    return column.type or 'string'


def _describe(column: Column) -> Capabilities:
    """Every column can be sorted by unless declared not to, holds a whole value, and is searched as its text, as on
    SQL (PRD-F23), unless it is a boolean, whose text is nothing a user reads in the cell. A column of several values
    is not sorted by, and only a string one is searched as text: a number or a date one takes one value (#489)."""
    kind = _type_of(column)
    orderable = not column.many if column.orderable is None else column.orderable
    searched = kind == 'string' if column.many else kind != 'boolean'
    return Capabilities(kind, orderable, searched=searched, whole_string=True)


def _and(clauses: Sequence[_Query]) -> _Query:
    """Every clause; with none, the filter that matches every document."""
    return {'$and': list(clauses)} if clauses else {}


def _folds(column: Column) -> bool:
    """Whether an exact match ignores case: not when the column is declared ``fold_case=False`` (a SearchPanes
    selection is too, PRD-F47) or a hook transforms what is searched for (PRD-D21, PRD-F9)."""
    return column.fold_case and column.search_value is None


def _pattern(value: str, *, start: bool, end: bool) -> str:
    """``value`` as a pattern that matches it and nothing else, anchored at the ``start`` and the ``end`` of the whole
    string by ``\\A`` and ``\\z``: ``^``, ``$`` and ``\\Z`` also match at a line's end (MEASURED 2026-12-17). Python's
    ``re.escape`` writes a backslash before every character PCRE reads as syntax, and never before a letter or a
    digit, where PCRE reads a class."""
    return f'{r"\A" if start else ""}{re.escape(value)}{r"\z" if end else ""}'


def _matches(field: str, value: str, *, start: bool = False, end: bool = False) -> _Query:
    return {field: {'$regex': _pattern(value, start=start, end=end), '$options': 'i'}}


def _compile(node: Filter | Group) -> _Query:
    """The clause of one node of the plan; on a column of several values a range, a span or a typed number holds on
    one element (``_on_one_element``)."""
    if isinstance(node, Group):
        return {'$and' if node.logic == 'AND' else '$or': [_compile(item) for item in node.items]}
    clause = _filter_clause(node)
    if node.column.many and isinstance(node, Range | Days | Equals | OneOf):
        return _on_one_element(clause, node.column.source)
    return clause


#: The operators of a condition that must hold on one element of a field of several values together: a bound, and the
#: type test of a number's branch (SPEC-M1.5)
_ONE_ELEMENT = frozenset({'$gt', '$gte', '$lt', '$lte', '$type'})


def _on_one_element(clause: _Query, field: str) -> _Query:
    """``clause`` with each condition on ``field`` that holds bounds or a type test held by one element of an array,
    through ``$elemMatch``, or by the field itself when it holds no array, as ``$elemMatch`` matches no scalar (#489):
    so ``[1, 10]`` is not between 4 and 6. An equality or a list (``$eq``, ``$in``) already matches any element."""
    if set(clause) == {'$or'}:
        return {
            '$or': [_on_one_element(cast('_Query', branch), field) for branch in cast('list[object]', clause['$or'])]
        }
    ops = clause.get(field)
    if isinstance(ops, dict) and _ONE_ELEMENT & ops.keys():
        return {'$or': _one_element(field, cast('_Query', ops))}
    return clause


def _one_element(field: str, ops: _Query) -> list[_Query]:
    """The two branches that hold ``ops`` on one value of a field of several: an element of an array, or the field
    when it is a scalar."""
    return [{field: {'$elemMatch': ops}}, {field: {**ops, '$not': {'$type': 'array'}}}]


def _filter_clause(node: Filter) -> _Query:
    """The clause of one filter: the kind of ``node`` picks the family that builds it, and ``assert_never`` makes a
    kind the plan gains and no arm handles a type error."""
    match node:
        case Not() | Empty():
            return _wrapper_clause(node)
        case Contains() | Part():
            return _text_clause(node)
        case Equals() | OneOf():
            return _values_clause(node)
        case Range() | Days():
            return _range_clause(node)
        case _:  # pragma: no cover  # unreachable: the arms above name every kind (assert_never checks it)
            assert_never(node)


def _wrapper_clause(node: Not | Empty) -> _Query:
    """A negation or an empty test. "Empty" is a missing or null field, and on a string column ``''`` too (PRD-F26);
    any other negation keeps the documents its condition does not match, a missing or null value among them
    (PRD-F37)."""
    match node:
        case Not(node=Empty() as empty):
            return _filled(empty.column, empty.type)
        case Not():
            return {'$nor': [_compile(node.node)]}
        case Empty():
            return _empty(node.column, node.type)
        case _:  # pragma: no cover  # unreachable, as in _compile
            assert_never(node)


def _empty(column: Column, kind: ColumnType) -> _Query:
    """A missing or null value, and ``''`` on a string column (PRD-F26); on a column of several values no element that
    is not empty (#489), so ``[]`` and ``['']`` are empty and ``['', 'a']`` is not."""
    field = column.source
    if column.many:
        return {'$nor': _one_element(field, _filled_ops(kind))}
    return {field: {'$in': [None, '']}} if kind == 'string' else {field: {'$eq': None}}


def _filled(column: Column, kind: ColumnType) -> _Query:
    """The complement of ``_empty``: a value that is not empty, on a column of several values one such element."""
    if column.many:
        return {'$or': _one_element(column.source, _filled_ops(kind))}
    return {column.source: _filled_ops(kind)}


def _filled_ops(kind: ColumnType) -> _Query:
    return {'$nin': [None, '']} if kind == 'string' else {'$ne': None}


def _text_clause(node: Contains | Part) -> _Query:
    """A word or a part of a string, in any case (PRD-F9): the plan lets no hooked column through to one."""
    field = node.column.source
    match node:
        case Contains() if _type_of(node.column) in ('number', 'date'):
            return _in_text(field, _type_of(node.column), node.value)
        case Contains():
            return _matches(field, node.value)
        case Part():
            return _matches(field, node.value, start=node.where == 'start', end=node.where == 'end')
        case _:  # pragma: no cover  # unreachable, as in _compile
            assert_never(node)


def _in_text(field: str, kind: ColumnType, value: str) -> _Query:
    """A word in the text of a number or a date (PRD-F23), in any case: a number as ``$toString`` writes it, a date as
    its UTC day, ``YYYY-MM-DD``. A word that text cannot hold matches nothing and is not tested against it. The test
    is ``$indexOfCP``, which took half the time ``$regexMatch`` did; no index serves either (decision 025)."""
    word = value.lower()
    if not _can_hold(kind, word):
        return {'$expr': False}
    path = f'${field}'
    text = _number_text(path) if kind == 'number' else _day_text(path)
    if word.strip(_DIGITS + '.-+'):  # a letter, of an exponent, ``NaN`` or ``Infinity``, which may be upper case
        text = {'$toLower': text}
    return {'$expr': {'$gte': [{'$indexOfCP': [text, word]}, 0]}}


def _can_hold(kind: ColumnType, word: str) -> bool:
    """Whether the text of a ``kind`` value can hold ``word``, lowercased: a number's holds digits, a point, a sign and
    the ``e`` of an exponent, or is ``nan``, ``infinity`` or ``-infinity``, so the word is made of those or is part of
    one of these words; a date's holds digits and dashes."""
    if kind == 'date':
        return not word.strip(_DIGITS + '-')
    return not word.strip(_DIGITS + '.-+e') or any(word in special for special in ('nan', '-infinity'))


def _number_text(path: str) -> _Query:
    """A number's text as ``$toString`` writes it; none for a value of another type, which it would convert or fail
    on (an array, on 8.0)."""
    return {'$cond': [{'$isNumber': path}, {'$toString': path}, None]}


def _day_text(path: str) -> _Query:
    """A date's UTC day as ``YYYY-MM-DD``: a day after 9999-12-31 as that day (PRD-F24), and none for a day before
    0001-01-01 or a value of another type. ``$dateToString`` fails the whole command on a year outside 0 to 9999."""
    return {
        '$switch': {
            'branches': [
                {'case': {'$ne': [{'$type': path}, 'date']}, 'then': None},
                {'case': {'$gt': [path, _LAST_INSTANT]}, 'then': '9999-12-31'},
                {'case': {'$lt': [path, _FIRST_INSTANT]}, 'then': None},
            ],
            'default': {'$dateToString': {'date': path, 'format': '%Y-%m-%d'}},
        }
    }


def _values_clause(node: AnyEquals | AnyOneOf) -> _Query:
    match node:
        case Equals():
            return _equals_clause(node)
        case OneOf():
            return _one_of(node)
        case _:  # pragma: no cover  # unreachable, as in _filter_clause
            assert_never(node)


def _equals_clause(node: AnyEquals) -> _Query:
    field = node.column.source
    match node.type:
        case 'number':
            return _number_equals(field, node.value)
        case 'boolean':
            return {field: {'$eq': node.value}}
        case 'string' if _folds(node.column):
            return _matches(field, str(node.value), start=True, end=True)
        case 'string':  # the hook's result, or the text, as it is (PRD-D15, PRD-D21)
            return {field: {'$eq': node.value}}


def _one_of(node: AnyOneOf) -> _Query:
    """A list of exact values, and the documents with no value where the list holds an empty entry (PRD-F17,
    PRD-F20), which is never one of the values."""
    clauses = _listed(node) if node.values else []
    if node.empty:
        clauses.append(_empty(node.column, node.type))
    return clauses[0] if len(clauses) == 1 else {'$or': clauses}


def _listed(node: AnyOneOf) -> list[_Query]:
    """The clauses of a list's values: a day each as ``=`` gives it, else one ``$in``, of every number each value is
    sent as, or of patterns on a string column that folds."""
    field = node.column.source
    match node.type:
        case 'date':
            return [_days_clause(field, *day_bounds(day)) for day in node.values]
        case 'number':
            return [_number_in(field, node.values)]
        case 'string' if _folds(node.column):
            return [{field: {'$in': [Regex(_pattern(str(value), start=True, end=True), 'i') for value in node.values]}}]
        case _:
            return [{field: {'$in': list(node.values)}}]


def _days_clause(field: str, start: date | None, end: date | None) -> _Query:
    """The days from ``start``, included, up to ``end``, not included, as BSON dates at UTC midnight; with both open
    (``<=`` the last day there is, PRD-F24) every document whose field is a date."""
    if start is None and end is None:
        return {field: {'$type': 'date'}}
    bounds: _Query = {}
    if start is not None:
        bounds['$gte'] = _midnight(start)
    if end is not None:
        bounds['$lt'] = _midnight(end)
    return {field: bounds}


def _midnight(day: date) -> datetime:
    """``day``'s start as PyMongo sends a date: a naive datetime, read as UTC."""
    return datetime(day.year, day.month, day.day)  # PyMongo reads a naive datetime as UTC


# -- numbers ---


def _whole(value: int | Decimal) -> int | None:
    """``value`` as an int when it is a whole number within int64, which MongoDB compares exactly with every number
    type; else None."""
    if isinstance(value, Decimal):
        if value != value.to_integral_value():
            return None
        value = int(value)
    return value if _INT64[0] <= value <= _INT64[1] else None


def _exact_decimal(value: Decimal) -> Decimal128 | None:
    """``value`` as a Decimal128, when 34 digits hold it exactly; else None, as no Decimal128 equals it."""
    context = _DECIMAL128.copy()
    rounded = context.create_decimal(value)
    return None if context.flags[Inexact] else Decimal128(rounded)


def _number_equals(field: str, value: int | Decimal) -> _Query:
    """``=``: a whole number within int64 as one ``$eq``, compared exactly with every number type; any other as
    ``_number_in`` sends a list of one."""
    whole = _whole(value)
    return {field: {'$eq': whole}} if whole is not None else _number_in(field, [value])


def _number_in(field: str, values: Sequence[int | Decimal]) -> _Query:
    """A list of numbers. Whole numbers within int64 alone are one ``$in``. With any other number, the field's
    doubles are compared with each number's nearest double (as a double field compares on the other backends, and
    unless it overflows), and its ints, longs and Decimal128s with the number itself, as a Decimal128 where 34 digits
    hold it: a double does not equal a Decimal128 of the same text (1.01, MEASURED 2026-12-17), and a nearest double
    would find an int or a Decimal128 that only rounds to it."""
    wholes = [whole for value in values if (whole := _whole(value)) is not None]
    others = [Decimal(value) for value in values if _whole(value) is None]
    if not others:
        return {field: {'$in': wholes}}
    exact = [*wholes, *(found for value in others if (found := _exact_decimal(value)) is not None)]
    doubles = [*wholes, *(double for value in others if abs(double := float(value)) != float('inf'))]
    return {
        '$or': [
            {field: {'$type': list(_EXACT_NUMBERS), '$in': exact}},
            {field: {'$type': 'double', '$in': doubles}},
        ]
    }


def _range_clause(node: Range | Days) -> _Query:
    """A range of days (``_days_clause``) or of numbers (``_number_range``)."""
    if isinstance(node, Days):
        return _days_clause(node.column.source, node.start, node.end)
    return _number_range(node)


def _number_range(node: Range) -> _Query:
    """A number between bounds. Whole bounds within int64 are compared exactly, as one condition. A bound of any other
    number is compared as a Decimal128 with the field's ints, longs and Decimal128s and as its nearest double with its
    doubles, as ``_number_in`` compares a list."""
    field = node.column.source
    bounds = [
        (bound, op)
        for bound, op in (
            (node.lower, '$gte' if node.lower is not None and node.lower.included else '$gt'),
            (node.upper, '$lte' if node.upper is not None and node.upper.included else '$lt'),
        )
        if bound is not None
    ]
    if all(_whole(bound.value) is not None for bound, _ in bounds):
        return {field: {op: _whole(bound.value) for bound, op in bounds}}
    decimal: _Query = {'$type': list(_EXACT_NUMBERS)}
    binary: _Query = {'$type': 'double'}
    for bound, op in bounds:
        whole = _whole(bound.value)
        if whole is not None:
            decimal[op] = binary[op] = whole
            continue
        exact = Decimal(bound.value)
        binary[op] = float(exact)
        decimal_op, decimal_bound = _decimal_bound(exact, op)
        decimal[decimal_op] = decimal_bound
    return {'$or': [{field: decimal}, {field: binary}]}


def _decimal_bound(value: Decimal, op: str) -> tuple[str, Decimal128]:
    """``op`` against ``value`` as a condition on Decimal128 values. A value 34 digits do not hold is no Decimal128,
    so no Decimal128 equals it: a lower bound is the next Decimal128 above it, included, and an upper bound the next
    one below it, included."""
    lower = op in {'$gt', '$gte'}
    context = _DECIMAL128.copy()
    context.rounding = ROUND_CEILING if lower else ROUND_FLOOR
    rounded = context.create_decimal(value)
    if not context.flags[Inexact]:
        return op, Decimal128(rounded)
    return ('$gte' if lower else '$lte'), Decimal128(rounded)


# -- order and rows ---


def _sort(request: Plan, key: tuple[Column, ...]) -> list[tuple[str, int]]:
    """The user's order, then the unique key (PRD-O3) in the direction of the first applied entry, ascending when
    there is none (PRD-O4). A field is named once, by its first entry: PyMongo keeps the last pair of a field, so a
    key on a field the order names (``_id`` under a column that reads it) would undo the direction asked for. MongoDB
    sorts a missing or null value lowest, as PRD-O2 asks."""
    descending = bool(request.order) and request.order[0].descending
    entries = [(item.column.source, item.descending) for item in request.order]
    entries += [(column.source, descending) for column in key]
    first = dict(reversed(entries))  # each field with its first entry's direction, in the order of its first entry
    return [(field, -1 if first.pop(field) else 1) for field, _ in entries if field in first]


def _get(document: Mapping[str, object], path: str) -> object:
    """``document[path]``, or the value at a dotted path through sub-documents; None where it is missing."""
    if path in document:
        return document[path]
    node = document
    *parents, last = path.split('.')
    for part in parents:
        child = node.get(part)
        if not isinstance(child, Mapping):
            return None
        node = cast('Mapping[str, object]', child)  # a BSON document's keys are text
    return node.get(last)


def _plain(value: object) -> object:
    """``value`` with each ``ObjectId`` as its hex text and each ``Decimal128`` as a ``Decimal``, inside sub-documents
    and lists too: the row the hooks receive."""
    match value:
        case ObjectId():
            return str(value)
        case Decimal128():
            return value.to_decimal()
        case Mapping():
            return {key: _plain(each) for key, each in cast('Mapping[str, object]', value).items()}
        case list():
            return [_plain(each) for each in cast('list[object]', value)]
        case _:
            return value


#: The BSON values no response can be written from: a regular expression, a timestamp, MinKey, MaxKey, a date outside
#: Python's (``DatetimeMS``, under the codec option ``datetime_conversion``) and binary data of a subtype other than 0
#: (a ``Binary``); binary data of subtype 0, which PyMongo gives as ``bytes``, too unless it is UTF-8, which the
#: response writes as its text.
_EXTENDED_JSON = (bytes, Regex, Timestamp, MinKey, MaxKey, DatetimeMS)


def _json_ready(value: object) -> object:
    """A shaped row (``RowHooks.apply``) with each BSON value no response can be written from as MongoDB's relaxed
    Extended JSON (``_EXTENDED_JSON``) and a ``DBRef`` as its document, inside sub-documents and lists too. It runs
    after the hooks, so a hook receives these values as PyMongo gives them, and a value that was answered before is
    answered the same."""
    match value:
        case Mapping():
            return {key: _json_ready(each) for key, each in cast('Mapping[str, object]', value).items()}
        case list():
            return [_json_ready(each) for each in cast('list[object]', value)]
        case DBRef():
            return _json_ready(_plain(value.as_doc()))
        case _:
            return _extended_json(value)


def _extended_json(value: object) -> object:
    """``value`` as MongoDB's relaxed Extended JSON where it is one of ``_EXTENDED_JSON``, else as it is."""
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
