"""DataTables from an Elasticsearch index, with the sync or the async client.

    reports = SearchTable('reports', [IndexColumn('title', text='text'), IndexColumn('id', text='keyword'),
                                      Column('created', type='date')], unique_key='id')
    response = await reports.fetch(params, AsyncElasticsearch(...))

The names are those of ``datatables_backend.opensearch``, the same objects: one backend answers both servers, and
``docs/databases.md`` states where the two differ.
"""

from __future__ import annotations

from .opensearch import AsyncMappingClient
from .opensearch import AsyncSearchClient
from .opensearch import AsyncVectorMappingClient
from .opensearch import IndexColumn
from .opensearch import MappingClient
from .opensearch import NumberKind
from .opensearch import SearchClient
from .opensearch import SearchTable
from .opensearch import TextKind
from .opensearch import VectorMappingClient
from .opensearch import partial_answer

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
