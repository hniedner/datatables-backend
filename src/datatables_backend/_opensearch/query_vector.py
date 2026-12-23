"""Search by meaning, a request's query vector on the search engines (PRD-F49)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..columns import VectorSearch


@dataclass(frozen=True)
class Vector:
    """A query vector as floats, with the table's declaration (``query_vector``)."""

    declaration: VectorSearch
    floats: tuple[float, ...]
    #: The client is elasticsearch-py's: the draw takes Elasticsearch's form (``_knn``)
    elastic: bool
    #: The nested field that holds the vectors (PRD-D26), else None
    nested: str | None = None
    #: What stands for the cluster, whose refusal of scripts the table remembers: elasticsearch-py's transport, which
    #: the copies its ``options()`` makes of a client share
    cluster: object = None
