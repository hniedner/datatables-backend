"""The names the dead-code hook (vulture, in .pre-commit-config.yaml) takes as used, each with the reason it is used.

vulture reads this file with the package and never runs it: a name here counts as used wherever it is defined, so
each is a bare name, defined in the package and not here (pyproject.toml and the comment below let ruff and
basedpyright pass that). The hook's ``--ignore-decorators`` and ``--ignore-names`` cover the hooks a library calls
through a decorator or reads as a class attribute; what they do not cover is listed here. A name joins only with its
reason, and leaves once it needs none.

The limit: a name here hides every definition of that name, so a new dead function called ``fetch`` or ``sort``
passes the hook. Keep the list to names a reviewer would not reuse for something else.
"""

# pyright: reportUndefinedVariable=false, reportUnusedExpression=false

# The public API: an app calls or reads them, and scripts/check_api.py guards them
fetch  # SQLTable, SearchTable, MongoTable, DjangoTable and the AsyncTable protocol
check_vector_search  # SQLTable, SearchTable, DjangoTable
check_mapping  # SearchTable
check_mapping_sync  # SearchTable
query_failed  # DTResponse
to_dict  # DTResponse
recordsTotal  # DTResponse's fields, which every dump writes
recordsFiltered
recordsFilteredBounded
viewCount  # PaneModes: a field SearchPanes sends, which parsing checks

# Parameters a signature must have: a Protocol's, which states the call a client or table answers, and __exit__'s
handle  # SyncTable.fetch_sync, AsyncTable.fetch
using  # DjangoQuery.get_compiler
elide_empty
include_unmapped  # _opensearch.clients: elasticsearch-py's field_caps (SyncFieldsCaps, AsyncFieldsCaps)
include_defaults  # _opensearch.clients: elasticsearch-py's indices.get_field_mapping (DefaultsMappings)
exc_type  # Mistakes.__exit__
traceback

# A TypedDict's keys, read by subscript or passed as keywords (`find(**query)`), which vulture does not see
sort  # mongodb._Find
skip
matched_queries  # _opensearch.clients.Hit
inner_hits  # _opensearch.clients.Hit: the row fields' nested inner hit (#681)
doc_count  # _opensearch.lists: a terms aggregation's answer
key_as_string
buckets
sum_other_doc_count
doc_count_error_upper_bound

# Named only in a quoted cast, `cast('Name', value)`, which ruff's TC006 asks for and vulture does not read
Selected  # _django.source, and its import in _django.declaration
_Related  # _django.source
_Backend  # _django.connection
_MySQLBackend
SearchAnswer  # _opensearch.clients, and their imports in opensearch
CountAnswer
_BooleanBucket  # _opensearch.lists

# Read by a library
_bindparams  # _django.source._DjangoSQL: SQLAlchemy's TextClause builds its cache key from it (_traverse_internals)
statement_compiler  # _django.connection._DjangoPsycopg: SQLAlchemy writes its statements by it
rounding  # _mongodb.query: decimal's Context rounds by it

# Read outside the package
_event_loop  # _adapters.testing: an autouse fixture of pytest
fold  # _adapters.nodes.InList: an adapter reads it
note  # _backends.Entry: scripts/backends_table.py writes it into the README's backend table

# A TypeDecorator's stored type, which SQLAlchemy reads as a class attribute
impl  # _sqlalchemy.mssql_vec._JsonKeys
