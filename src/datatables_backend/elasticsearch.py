"""DataTables from an Elasticsearch index, with the sync or the async client.

    reports = SearchTable('reports', [IndexColumn('title', text='text'), IndexColumn('id', text='keyword'),
                                      Column('created', type='date')], unique_key='id')
    response = await reports.fetch(params, AsyncElasticsearch(...))

The names are those of ``datatables_backend.opensearch``, the same objects: one backend answers both servers, and
``docs/databases.md`` states where the two differ.
"""

from __future__ import annotations

from . import opensearch
from .opensearch import *  # noqa: F403  # every name of opensearch.__all__, below

__all__: list[str] = []
__all__ += opensearch.__all__  # the same names: one backend answers both servers
