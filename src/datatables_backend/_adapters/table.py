"""The table over an adapter (PRD-X2): everything of a request but the database's own part."""

from __future__ import annotations

from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
import inspect
from itertools import chain
from typing import TYPE_CHECKING
from typing import Protocol
from typing import cast

from .._lists import MAX_OPTIONS
from .._lists import Counted
from .._lists import Listing
from .._lists import check_max_options
from .._lists import check_options
from .._lists import check_searchbuilder_options
from .._lists import counts_asked
from .._lists import extension_lists
from .._lists import kept_list
from .._lists import last_pane_apart
from .._lists import listing
from .._lists import option_lists
from .._plan import Capabilities
from .._plan import Filter
from .._plan import Group
from .._plan import Mistakes
from .._plan import Plan
from .._plan import bounded_count
from .._plan import bounded_length
from .._plan import check_declaration
from .._plan import check_max_filtered_count
from .._plan import declared_key
from .._plan import mistake
from .._plan import one_backend
from .._plan import plan
from .._plan import refused
from .._plan import too_many_rows
from ..cache import AsyncTotalStore
from ..cache import AsyncWaits
from ..cache import KeptList
from ..cache import OptionsCache
from ..cache import SyncWaits
from ..cache import TotalStore
from ..cache import cache_identity
from ..cache import cache_key
from ..cache import check_cache_namespace
from ..cache import check_options_cache
from ..cache import check_total_cache
from ..cache import drive
from ..cache import lists_of
from ..cache import require_sync_store
from ..cache import stored_total
from ..columns import Column
from ..protocol import ALL_ROWS
from ..protocol import DTParams
from ..protocol import DTResponse
from ..protocol import InvalidFilterError
from ..protocol import SchemaError
from ..rows import RowHooks
from ..rows import check_row_hooks
from .answers import checked_count
from .answers import checked_rows
from .answers import checked_values
from .answers import fields_of
from .lowering import field_of
from .lowering import joined
from .lowering import lowered
from .nodes import FilterNode
from .nodes import OrderEntry
from .nodes import RefusedValueError
from .nodes import SourceField
from .nodes import ValueCounts
from .scopes import Scope
from .scopes import checked
from .scopes import lowered_scope

if TYPE_CHECKING:
    from .protocols import AsyncAdapter
    from .protocols import AsyncOptionsAdapter
    from .protocols import SyncAdapter
    from .protocols import SyncOptionsAdapter

#: What a later version adds to what an adapter is handed, by the name the adapter takes it under (PRD-X5)
SUPPORTED: frozenset[str] = frozenset()
#: What a message says of an adapter whose ``async def`` cannot be seen
_MARKED = 'If its methods are async inside a decorator, mark them with inspect.markcoroutinefunction().'
#: The event of a value an adapter refuses, by its field's type; its code is in ``MISTAKES``
_REFUSED = {'number': 'datatables_number_out_of_range', 'date': 'datatables_date_out_of_range'}


@dataclass(frozen=True)
class _Page:
    """What one page is read by."""

    order: Sequence[OrderEntry]
    fields: Sequence[SourceField]
    start: int
    length: int


class _Waits[Clause](Protocol):
    """The adapter on its connection, sync or async, and the total store, as one flow awaits them."""

    async def page(self, clause: Clause | None, asked: _Page) -> Sequence[Mapping[str, object]]: ...
    async def count(self, clause: Clause | None, limit: int | None) -> int: ...
    async def values(self, clause: Clause | None, field: SourceField, limit: int) -> ValueCounts: ...
    async def read_total(self, store: TotalStore | AsyncTotalStore, key: str) -> int | None: ...
    async def write_total(self, store: TotalStore | AsyncTotalStore, key: str, total: int) -> None: ...


class _SyncAdapted[Handle, Clause](SyncWaits):
    def __init__(self, adapter: SyncAdapter[Handle, Clause], handle: Handle) -> None:
        self.adapter: SyncAdapter[Handle, Clause] = adapter
        self.handle: Handle = handle

    async def page(self, clause: Clause | None, asked: _Page) -> Sequence[Mapping[str, object]]:
        return _at_once(
            self.adapter.page(
                self.handle, clause, order=asked.order, fields=asked.fields, start=asked.start, length=asked.length
            )
        )

    async def count(self, clause: Clause | None, limit: int | None) -> int:
        return _at_once(self.adapter.count(self.handle, clause, limit=limit))

    async def values(self, clause: Clause | None, field: SourceField, limit: int) -> ValueCounts:
        adapter = cast('SyncOptionsAdapter[Handle, Clause]', self.adapter)
        return _at_once(adapter.values(self.handle, clause, field=field, limit=limit))


class _AsyncAdapted[Handle, Clause](AsyncWaits):
    def __init__(self, adapter: AsyncAdapter[Handle, Clause], handle: Handle) -> None:
        self.adapter: AsyncAdapter[Handle, Clause] = adapter
        self.handle: Handle = handle

    async def page(self, clause: Clause | None, asked: _Page) -> Sequence[Mapping[str, object]]:
        return await self.adapter.page(
            self.handle, clause, order=asked.order, fields=asked.fields, start=asked.start, length=asked.length
        )

    async def count(self, clause: Clause | None, limit: int | None) -> int:
        return await self.adapter.count(self.handle, clause, limit=limit)

    async def values(self, clause: Clause | None, field: SourceField, limit: int) -> ValueCounts:
        adapter = cast('AsyncOptionsAdapter[Handle, Clause]', self.adapter)
        return await adapter.values(self.handle, clause, field=field, limit=limit)


@dataclass(frozen=True)
class _Under[Clause]:
    """The rows a statement reads: a filter, None for every row, and the clause the adapter made of it."""

    node: FilterNode | None
    clause: Clause | None


@dataclass(frozen=True)
class _Limits[Clause](_Under[Clause]):
    """The base filter and the scope, which ``recordsTotal`` and every option list are read under."""

    #: Whose rows they are, for the caches (PRD-X7); None without a cache
    owner: str | None

    def key(self, source: str, *what: str) -> str | None:
        """A key of either cache: whose rows, what the adapter reads, which rows, and ``what``."""
        return None if self.owner is None else cache_key('adapter', self.owner, source, repr(self.node), *what)


@dataclass(frozen=True)
class _Request[Clause]:
    limits: _Limits[Clause]
    #: The limits and every filter of the request
    whole: _Under[Clause]
    #: The request narrows the rows beyond the limits
    filtered: bool
    order: Sequence[OrderEntry]
    #: The pane ``searchPanesLast`` names, by key, with what its own counts are read under (PRD-R8)
    last_pane: dict[str, _Under[Clause]]


class AdapterTable[Handle, Clause]:
    """A DataTables view over an adapter for a database this package does not ship. Build it once; ``fetch`` or
    ``fetch_sync`` answers each request.

    Args:
        adapter: The database's part. One with ``async def`` methods answers ``fetch``, any other ``fetch_sync``.
        columns: The columns the client may see, search and sort on; only their fields are read. Each declares its
            ``type``, a string where it is None; one of several values (``many=True``) is refused.
        unique_key: The name of a declared column, or of several, whose values are unique for every row: the
            tie-breaker of every order (PRD-O3).
        limited_by: The fields a ``scope`` may name, each a ``Column``; ``()`` where the table is not
            limited per user. With any, every request needs a scope. They are in no row unless ``columns`` has them.
        base_filter: A ``Scope`` that limits the rows the table shows at all, ``recordsTotal`` too. It may name the
            columns beside the fields of ``limited_by``.
        row_hooks: Hooks that shape each row and add ``DT_RowId`` / ``DT_RowData``.
        total_cache: Keeps ``recordsTotal`` for requests that filter (PRD-C18).
        max_options: The most entries of one option list (PRD-R8).
        options_cache: Keeps each option list for its TTL (PRD-C19).
        searchbuilder_options: Whether every answer carries SearchBuilder's option lists (PRD-R8).
        max_filtered_count: Bounds the filtered count of a request that filters (PRD-C20).

    Raises:
        SchemaError: A declaration the table cannot answer from, a column declared ``options=True`` over an
            adapter without ``values``, or a name in the adapter's ``supports`` that this version does not know.
        TypeError: An option of another type.
        RefusedValueError: The adapter refuses a value of ``base_filter``.
    """

    def __init__(  # noqa: PLR0913  # public constructor: two positional arguments, every option keyword-only
        self,
        adapter: SyncAdapter[Handle, Clause] | AsyncAdapter[Handle, Clause],
        columns: Sequence[Column],
        *,
        unique_key: str | Sequence[str],
        limited_by: Sequence[Column],
        base_filter: Scope | None = None,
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
        self._row_hooks: RowHooks = check_row_hooks(row_hooks)
        self._total_cache: TotalStore | AsyncTotalStore | None = check_total_cache(total_cache)
        self._max_options: int = check_max_options(max_options)
        self._adapter: SyncAdapter[Handle, Clause] | AsyncAdapter[Handle, Clause] = adapter
        _check_supports(adapter.supports)
        _check_source(adapter.source)
        self._columns: tuple[Column, ...] = _declared(columns, 'columns')
        check_declaration(self._columns, _describe)
        check_options(self._columns, _describe, self._unlistable)
        self._key: tuple[SourceField, ...] = tuple(map(field_of, declared_key(self._columns, unique_key)))
        limits = _declared(limited_by, 'limited_by')
        if limits:
            check_declaration(limits, _describe)
        self._limited_by: dict[str, SourceField] = _fields(limits)
        _check_sources([*self._columns, *limits])
        _check_names(self._limited_by, _fields(self._columns))
        self._base: FilterNode | None = self._based(base_filter)

    async def fetch(
        self,
        params: DTParams,
        handle: Handle,
        /,
        *,
        scope: Scope | None = None,
        cache_namespace: str | None = None,
        ranked: Sequence[object] | None = None,
    ) -> DTResponse:
        """Answer one request on ``handle``, through an adapter with ``async def`` methods.

        ``scope`` limits the rows for this request only, together with ``base_filter``, to every count, list and page
        alike. A table with ``limited_by`` needs one with every request, ``scopes.everything()`` for no limit; one
        without takes none. Build it from the authenticated user, never from the request.

        A mistake the user can fix is answered with its ``errorCode`` and logged once, before anything is sent. Any
        other failure raises, as the driver raises it.

        Raises:
            TypeError: The scope is missing, is none, or is given to a table without ``limited_by``; the adapter is a
                sync one; or a cache is set and the connection takes no weak reference, so that nothing says whose rows
                they are: pass ``cache_namespace``.
            ValueError: ``ranked`` is given, which a table over an adapter does not answer yet; or a value of the scope
                is empty.
            SchemaError: The scope names a field that is not declared.
            RefusedValueError: The adapter refuses a value of the scope.
        """
        if not is_async(self._adapter):
            raise TypeError(f"The table's adapter is a sync one: call fetch_sync(). {_MARKED}")
        waits = _AsyncAdapted(cast('AsyncAdapter[Handle, Clause]', self._adapter), handle)
        return await self._fetch(params, waits, self._limits(scope, ranked, self._owner(handle, cache_namespace)))

    def fetch_sync(
        self,
        params: DTParams,
        handle: Handle,
        /,
        *,
        scope: Scope | None = None,
        cache_namespace: str | None = None,
        ranked: Sequence[object] | None = None,
    ) -> DTResponse:
        """``fetch`` through an adapter whose methods answer at once.

        Raises:
            TypeError: The adapter is an async one; the ``total_cache`` is an ``AsyncTotalStore``; or as ``fetch``.
            ValueError, SchemaError: As ``fetch`` raises them.
        """
        if is_async(self._adapter):
            raise TypeError("The table's adapter is an async one: await fetch(), or give the table a SyncAdapter.")
        if self._total_cache is not None:
            require_sync_store(self._total_cache)
        waits = _SyncAdapted(cast('SyncAdapter[Handle, Clause]', self._adapter), handle)
        return drive(self._fetch(params, waits, self._limits(scope, ranked, self._owner(handle, cache_namespace))))

    # -- before anything is sent

    def _unlistable(self, column: Column) -> str | None:
        del column
        return None if hasattr(self._adapter, 'values') else "the table's adapter has no values() to list them with"

    def _based(self, base_filter: Scope | None) -> FilterNode | None:
        """The base filter, compiled once so that a value the adapter refuses is found when the table is built."""
        if base_filter is None:
            return None
        fields = {**_fields(self._columns), **self._limited_by}
        node = lowered_scope(checked(base_filter, 'base_filter'), fields, self._key[0])
        _ = self._under(node)
        return node

    def _limits(self, scope: Scope | None, ranked: Sequence[object] | None, owner: str | None) -> _Limits[Clause]:
        """The base filter and the scope as one filter."""
        if ranked is not None:
            raise ValueError('A table over an adapter does not answer ranked yet: pass the keys in a scope.')
        limit = self._scoped(scope)
        under = self._under(joined(node for node in (self._base, limit) if node is not None))
        return _Limits(under.node, under.clause, owner)

    def _scoped(self, scope: Scope | None) -> FilterNode | None:
        """The request's scope as a filter (PRD-X9)."""
        if not self._limited_by:
            if scope is not None:
                raise TypeError('The table is limited by no field, so it takes no scope: declare limited_by=.')
            return None
        if scope is None:
            raise TypeError(
                f'The table is limited by {", ".join(self._limited_by)}, so every request needs a scope: pass '
                "scope=scopes.equals(...) with the user's value, or scopes.everything() to show every row."
            )
        return lowered_scope(checked(scope, 'scope'), self._limited_by, self._key[0])

    def _owner(self, handle: Handle, namespace: str | None) -> str | None:
        """Whose rows the caches hold, None without a cache (PRD-X7)."""
        named = check_cache_namespace(namespace)
        if self._total_cache is None and self._options_cache is None:
            return None
        identity = cache_identity(named, handle)
        if identity is None:
            raise TypeError(
                f'The table has a cache, and a {type(handle).__name__} takes no weak reference, so nothing says whose '
                'rows it reads: pass cache_namespace= with a name of the database.'
            )
        return identity

    def _under(self, node: FilterNode | None) -> _Under[Clause]:
        if node is None:
            return _Under(None, None)
        clause = self._adapter.compile(node)
        if clause is None:
            raise TypeError(
                f"The adapter's compile() gave None for a filter ({type(node).__name__}), which would ask for every "
                'row: return the clause.'
            )
        return _Under(node, clause)

    @property
    def _source(self) -> str:
        """What the adapter reads, for the caches (PRD-X7): its class too, as another may show other rows of a table."""
        kind = type(self._adapter)
        return repr((kind.__module__, kind.__qualname__, self._adapter.source))

    def _request(self, params: DTParams, limits: _Limits[Clause]) -> _Request[Clause]:
        """What the request sends, with every mistake found before one is answered.

        Raises:
            InvalidFilterError: The one of the user's mistakes that decides the answer.
        """
        mistakes = Mistakes()
        request = plan(params, self._columns, _describe, mistakes)
        nodes = [(node, lowered(node)) for node in request.filters]
        for _, node in nodes:
            with mistakes.part():
                _ = self._asked(node)
        mistakes.raise_first()
        return _Request(
            limits=limits,
            whole=self._within(limits, [node for _, node in nodes]),
            filtered=request.filtered,
            order=self._ordered(request),
            last_pane=self._last_pane(request, limits, nodes),
        )

    def _asked(self, node: FilterNode) -> _Under[Clause]:
        """``node``, with a filter of the request in it, compiled: a value the adapter refuses is the user's mistake."""
        try:
            return self._under(node)
        except RefusedValueError as found:
            column = next((column for column in self._columns if column.name == found.field.name), None)
            if column is None:  # a field of the scope, which the user cannot see or change
                reason = 'The filters hold more values together than the source takes. Remove some of them.'
                raise mistake('datatables_search_refused', reason) from None
            event = _REFUSED.get(found.field.type, 'datatables_search_refused')
            raise mistake(event, str(found), column) from None

    def _within(self, limits: _Limits[Clause], nodes: Sequence[FilterNode]) -> _Under[Clause]:
        """The limits and ``nodes`` as one filter. The adapter took the limits alone, so what it refuses here, as
        too many values for one statement, is the request's."""
        whole = joined([*([] if limits.node is None else [limits.node]), *nodes])
        return limits if whole is None or not nodes else self._asked(whole)

    def _last_pane(
        self, request: Plan, limits: _Limits[Clause], nodes: Sequence[tuple[Filter | Group, FilterNode]]
    ) -> dict[str, _Under[Clause]]:
        apart = last_pane_apart(request, nodes)
        return {} if apart is None else {apart[0]: self._within(limits, apart[2])}

    def _ordered(self, request: Plan) -> list[OrderEntry]:
        """The user's order, then the unique key; a field stands once, at its first place (PRD-X4)."""
        entries = [(field_of(item.column), item.descending) for item in request.order]
        entries += [(field, request.key_descending) for field in self._key]
        first: dict[str, OrderEntry] = {}
        for field, descending in entries:
            _ = first.setdefault(field.source, OrderEntry(field=field, descending=descending))
        return list(first.values())

    # -- the answer

    async def _fetch(self, params: DTParams, waits: _Waits[Clause], limits: _Limits[Clause]) -> DTResponse:
        """``fetch`` and ``fetch_sync``, written once. The lists come after the page and the counts, or after a
        refusal, which carries ColumnControl's only (PRD-R8)."""
        lists = listing(params, self._columns, builder=self._searchbuilder_options)
        try:
            request = self._request(params, limits)
        except InvalidFilterError as found:
            kept = await self._read(lists.columns(refused=True), limits, waits)
            return extension_lists(refused(params, found), lists, kept)
        response = await (self._all_rows if params.length == ALL_ROWS else self._page)(params, request, waits)
        return await self._with_lists((params, response), request, lists, waits)

    async def _with_lists(
        self,
        answered: tuple[DTParams, DTResponse],
        request: _Request[Clause],
        lists: Listing,
        waits: _Waits[Clause],
    ) -> DTResponse:
        """The answer with the option lists it carries (PRD-R8): a refusal ColumnControl's only."""
        params, response = answered
        refusal = response.errorCode is not None
        kept = await self._read(lists.columns(refused=refusal), request.limits, waits)
        if lists.panes and not refusal:
            asked = counts_asked(params, filtered=request.filtered)
            counts = await self._pane_counts(request, lists, kept, waits) if asked else {}
            response.searchPanes = option_lists(lists.panes, kept, counts)
        return extension_lists(response, lists, kept)

    async def _page(self, params: DTParams, request: _Request[Clause], waits: _Waits[Clause]) -> DTResponse:
        """A page, then its counts. A page of a bounded search ends at the bound (PRD-C20), and one that starts at or
        past it asks for no row."""
        length = bounded_length(params.length, params.start, self._bound, filters=request.filtered)
        rows: Sequence[Mapping[str, object]] = ()
        if length:
            rows = await self._rows(request, params.start, length, waits)
        counted, total = await self._counts(request, waits)
        return self._response(params, rows, total, bounded_count(counted, self._bound, filters=request.filtered))

    async def _all_rows(self, params: DTParams, request: _Request[Clause], waits: _Waits[Clause]) -> DTResponse:
        """All rows (``length`` -1): the counts first (PRD-C11), then the rows from ``start``; none are asked for past
        the end, and a refusal with the counts where more match than the request's maximum (PRD-C12)."""
        counted, total = await self._counts(request, waits)
        filtered, bounded = bounded_count(counted, self._bound, filters=request.filtered)
        if params.start >= filtered:
            return self._response(params, [], total, (filtered, bounded))
        if (refusal := too_many_rows(params, total, filtered, params.max_length, bounded)) is not None:
            return refusal
        rows = await self._rows(request, params.start, filtered - params.start, waits)
        return self._response(params, rows, total, (filtered, bounded))

    async def _rows(
        self, request: _Request[Clause], start: int, length: int, waits: _Waits[Clause]
    ) -> Sequence[Mapping[str, object]]:
        """A page's rows, with the fields of the limits beside the columns, by which each is checked."""
        limit = request.limits.node
        fields = {field.source: field for field in chain(map(field_of, self._columns), fields_of(limit))}
        asked = _Page(request.order, tuple(fields.values()), start, length)
        return checked_rows(await waits.page(request.whole.clause, asked), limit, length)

    def _response(
        self,
        params: DTParams,
        rows: Sequence[Mapping[str, object]],
        total: int,
        counted: tuple[int, bool | None],
    ) -> DTResponse:
        data = [self._row_hooks.apply({column.name: row[column.source] for column in self._columns}) for row in rows]
        filtered, bounded = counted
        return DTResponse(
            draw=params.draw, recordsTotal=total, recordsFiltered=filtered, recordsFilteredBounded=bounded, data=data
        )

    async def _counts(self, request: _Request[Clause], waits: _Waits[Clause]) -> tuple[int, int]:
        """``recordsFiltered`` and ``recordsTotal``. A request that filters nothing counts once, and that count is
        written to the total store; one that filters takes the total from the store, else counts the limits."""
        limits = request.limits

        async def count() -> int:
            return checked_count(await waits.count(limits.clause, None))

        key = None if self._total_cache is None else limits.key(self._source, 'total')
        if not request.filtered:
            total = await stored_total(waits, self._total_cache, key, count, fresh=True)
            return total, total
        bound = None if self._bound is None else self._bound + 1
        filtered = checked_count(await waits.count(request.whole.clause, bound))
        return filtered, await stored_total(waits, self._total_cache, key, count)

    # -- option lists (PRD-R8)

    async def _pane_counts(
        self, request: _Request[Clause], lists: Listing, kept: Mapping[str, KeptList], waits: _Waits[Clause]
    ) -> dict[str, KeptList]:
        """The counts of each pane that has a list, under the whole request; the pane ``searchPanesLast`` names
        without its own selection. They are never cached. What several keys show of one column is read once."""
        limits, cached = request.limits, self._options_cache is not None
        read = {} if cached else {(name, id(limits)): found for name, found in kept.items()}
        return {
            key: await self._once(read, column, request.last_pane.get(key, request.whole), waits)
            for key, column in lists.panes.items()
            if kept[column.name].entries is not None
        }

    async def _once(
        self, read: dict[tuple[str, int], KeptList], column: Column, under: _Under[Clause], waits: _Waits[Clause]
    ) -> KeptList:
        """A column's list, from ``read`` where this request read it under the same clause."""
        asked = column.name, id(under)
        if asked not in read:
            read[asked] = await self._listed(column, under, waits)
        return read[asked]

    async def _read(
        self, columns: Sequence[Column], limits: _Limits[Clause], waits: _Waits[Clause]
    ) -> dict[str, KeptList]:
        """Each column's list under the limits, by its name."""
        return {column.name: await self._kept(column, limits, waits) for column in columns}

    async def _kept(self, column: Column, limits: _Limits[Clause], waits: _Waits[Clause]) -> KeptList:
        """A column's list from the options cache, else read and then kept there (PRD-C19)."""
        cache = self._options_cache
        key = limits.key(self._source, 'list', repr(field_of(column)), str(self._max_options))
        if cache is None or key is None:
            return await self._listed(column, limits, waits)
        found = lists_of(cache).get(key)
        if found is None:
            found = await self._listed(column, limits, waits)
            lists_of(cache).put(key, found)
        return found

    async def _listed(self, column: Column, under: _Under[Clause], waits: _Waits[Clause]) -> KeptList:
        asked = await waits.values(under.clause, field_of(column), self._max_options)
        found = checked_values(asked, self._max_options)
        return kept_list(column, Counted(found.counts, found.missing, over=found.truncated), self._max_options)


# -- the declaration ---


def _check_supports(supports: frozenset[str]) -> None:
    """Raise ``SchemaError`` for a name in an adapter's ``supports`` that this version does not know (PRD-X5)."""
    if unknown := sorted(supports - SUPPORTED):
        raise SchemaError(
            f'The adapter supports {", ".join(unknown)}, which this version of datatables-backend does not know: '
            'upgrade datatables-backend, or take the name out of supports.'
        )


def _check_source(source: str) -> None:
    """Raise ``SchemaError`` for an adapter whose ``source`` says nothing (PRD-X7)."""
    if not source.strip():
        raise SchemaError(
            "The adapter's source is blank, and two adapters of one class that read different rows would share their "
            'totals and lists in a cache: name the database and the table it reads.'
        )


def is_async(adapter: object) -> bool:
    """Whether the adapter's ``page`` is an ``async def`` or marked as one. A decorator says so itself, as
    ``functools.wraps`` tells what it wraps and not what it returns."""
    return inspect.iscoroutinefunction(getattr(adapter, 'page', None))


def _at_once[T](answer: T) -> T:
    """``answer``, which a sync adapter gave.

    Raises:
        TypeError: It is a coroutine: the method stands in a decorator that hides its ``async def``.
    """
    if not inspect.iscoroutine(answer):
        return answer
    answer.close()
    raise TypeError(f'The adapter answered with a coroutine, so it is an async one. {_MARKED}')


def _declared(given: Sequence[Column], argument: str) -> tuple[Column, ...]:
    """The columns ``argument`` was given, of which an adapter reads one value per row.

    Raises:
        TypeError: It is no list of columns; None is no way to say that a table is limited by no field.
    """
    columns: tuple[object, ...] = tuple(given) if hasattr(type(given), '__iter__') else (None,)
    if not all(isinstance(column, Column) for column in columns):
        raise TypeError(f'{argument} takes a list of Column(...), and () for none.')
    declared = cast('tuple[Column, ...]', columns)
    for column in declared:
        _check_plain(column)
    return declared


def _check_plain(column: Column) -> None:
    """Raise ``SchemaError`` for a column of another kind than an adapter reads: one plain value per row."""
    if (described := one_backend(column)) is not None:
        raise SchemaError(
            f'The column "{column.name}" is {described}, and a table over an adapter ignores what it adds. Declare '
            f'it as Column("{column.name}", ...) instead.'
        )
    if column.many:
        raise SchemaError(
            f'The column "{column.name}" declares many=True, which a table over an adapter does not answer: '
            'declare a column of one value per row.'
        )


def _check_sources(columns: Sequence[Column]) -> None:
    """Raise ``SchemaError`` for a field two columns read as different types: a row holds it once, as one of them."""
    types: dict[str, SourceField] = {}
    for field in map(field_of, columns):
        if types.setdefault(field.source, field).type != field.type:
            raise SchemaError(
                f'The columns "{types[field.source].name}" and "{field.name}" read one field as different types: '
                'declare one type for both.'
            )


def _check_names(limits: Mapping[str, SourceField], columns: Mapping[str, SourceField]) -> None:
    """Raise ``SchemaError`` for a name that means one field in ``limited_by`` and another in the columns: a
    ``base_filter`` that names it could mean either."""
    for name, field in limits.items():
        if columns.get(name, field) != field:
            raise SchemaError(
                f'limited_by and the columns declare "{name}" as different fields: give both the same field and type, '
                'or one of them another name.'
            )


def _fields(columns: Sequence[Column]) -> dict[str, SourceField]:
    return {column.name: field_of(column) for column in columns}


def _describe(column: Column) -> Capabilities:
    """Every column holds one whole value; each but a boolean is searched as its text, as on SQL (PRD-F23)."""
    kind = column.type or 'string'
    orderable = column.orderable is not False
    return Capabilities(kind, orderable, searched=kind != 'boolean', whole_string=True)
