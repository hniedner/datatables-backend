"""What an adapter provides (PRD-X1), for a sync and for an async connection."""

from __future__ import annotations

from collections.abc import Mapping
from collections.abc import Sequence
from typing import TYPE_CHECKING
from typing import Protocol

if TYPE_CHECKING:
    from .nodes import FilterNode
    from .nodes import OrderEntry
    from .nodes import SourceField
    from .nodes import ValueCounts


class _Compiles[Clause](Protocol):
    """The half of an adapter that sends nothing. One adapter answers every request of an app, at once too: keep nothing
    of a request on it.

    ``source`` says exactly which rows are read, such as the file and the table, and any option of the adapter that
    leaves rows out: it is part of every cache key, and two adapters that read different rows never give the same
    (PRD-X7). It knows no connection, so what depends on one, as a role, a schema or a tenant's own database, belongs in
    the ``cache_namespace`` of each request, or the table has no cache. ``supports`` names what a later version of this
    package added and the adapter takes; there is nothing to name yet (PRD-X5)."""

    @property
    def source(self) -> str: ...

    @property
    def supports(self) -> frozenset[str]: ...

    def compile(self, node: FilterNode) -> Clause:
        """``node`` in the database's own form, with its values bound and never written into the text of a query. Each
        part of an ``And`` or an ``Or`` stands by itself, in parentheses or a list: two of them may be about one field.
        Text and numbers are compared exactly but where the node says otherwise, whatever the database's collation is.

        Raises:
            RefusedValueError: The database cannot hold or compare one of its values, or not so many of them.
            TypeError: A kind of filter it does not know.
        """
        ...


class SyncAdapter[Handle, Clause](_Compiles[Clause], Protocol):
    """An adapter for a connection that answers at once. ``clause`` is the whole filter of a request, the scope and the
    base filter in it, or None where every row is asked for: test ``clause is None`` and never its truth, as an empty
    mapping may be a filter. A driver's error goes on as it came."""

    def page(  # noqa: PLR0913  # what a page is read by, each by its keyword
        self,
        handle: Handle,
        clause: Clause | None,
        *,
        order: Sequence[OrderEntry],
        fields: Sequence[SourceField],
        start: int,
        length: int,
    ) -> Sequence[Mapping[str, object]]:
        """The rows from ``start``, ``length`` of them at most, in ``order``: each a mapping that holds every one of
        ``fields`` by its ``source``, with a value of the declared type, or None where the row has none."""
        ...

    def count(self, handle: Handle, clause: Clause | None, *, limit: int | None) -> int:
        """The number of rows, counted no further than ``limit``."""
        ...

    def check(self, handle: Handle, fields: Sequence[SourceField]) -> None:
        """Ask the database whether it can read ``fields``. The app calls it, at its start or in a test.

        Raises:
            SchemaError: It cannot; the message names the field.
        """
        ...


class SyncOptionsAdapter[Handle, Clause](SyncAdapter[Handle, Clause], Protocol):
    """A ``SyncAdapter`` that lists a field's values too, for columns declared ``options=True``."""

    def values(self, handle: Handle, clause: Clause | None, *, field: SourceField, limit: int) -> ValueCounts:
        """The distinct values of ``field``, ``limit`` of them at most; ``truncated`` where there are more.
        The missing ones are counted beside them and take no place of the ``limit``."""
        ...


class AsyncAdapter[Handle, Clause](_Compiles[Clause], Protocol):
    """``SyncAdapter`` for a connection that is awaited. Its methods are seen to be ``async def``; a
    decorator that hides that marks what it returns with ``inspect.markcoroutinefunction``."""

    async def page(  # noqa: PLR0913  # as SyncAdapter.page
        self,
        handle: Handle,
        clause: Clause | None,
        *,
        order: Sequence[OrderEntry],
        fields: Sequence[SourceField],
        start: int,
        length: int,
    ) -> Sequence[Mapping[str, object]]:
        """``SyncAdapter.page``, awaited."""
        ...

    async def count(self, handle: Handle, clause: Clause | None, *, limit: int | None) -> int:
        """``SyncAdapter.count``, awaited."""
        ...

    async def check(self, handle: Handle, fields: Sequence[SourceField]) -> None:
        """``SyncAdapter.check``, awaited."""
        ...


class AsyncOptionsAdapter[Handle, Clause](AsyncAdapter[Handle, Clause], Protocol):
    """An ``AsyncAdapter`` that lists a field's values too."""

    async def values(self, handle: Handle, clause: Clause | None, *, field: SourceField, limit: int) -> ValueCounts:
        """``SyncOptionsAdapter.values``, awaited."""
        ...
