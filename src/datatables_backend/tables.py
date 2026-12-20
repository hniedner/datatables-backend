"""The call every table answers, for an application that serves either backend through one function (PRD-A12).

``SQLTable`` and ``SearchTable`` both satisfy these Protocols, each with its own handle and scope types, so one generic
function is typed once and checked for both:

    async def answer[H, S](table: AsyncTable[H, S], params: DTParams, handle: H, scope: S | None) -> DTResponse:
        return await table.fetch(params, handle, scope=scope)

The handle is positional-only because the tables name it for what it is (``source`` on SQL, ``client`` on OpenSearch).
A Protocol sees a method that is lost or retyped, not one that is gained, and not the constructor: a test compares the
tables' constructor options (``tests/test_tables.py``). They are not ``runtime_checkable``, which would test the name
of a method and nothing else.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from typing import Protocol

if TYPE_CHECKING:
    from collections.abc import Sequence

    from .protocol import DTParams
    from .protocol import DTResponse


class SyncTable[Handle, Scope](Protocol):
    """A table that ``fetch_sync`` answers a request on, with a ``Handle`` such as a ``Session`` and an optional
    ``Scope`` limiting the rows for this request only (PRD-F31)."""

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
        """Answer one request on ``handle``; ``ranked`` is the app's list of row keys, best first (PRD-F48)."""
        ...


class AsyncTable[Handle, Scope](Protocol):
    """``SyncTable`` for ``fetch``, which awaits: a table whose ``Handle`` is an ``AsyncSession``, an
    ``AsyncConnection`` or an async client."""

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
        """Answer one request on ``handle``."""
        ...
