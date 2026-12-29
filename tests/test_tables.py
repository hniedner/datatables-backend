"""PRD-A12: every table answers a request through the same call, and its options are named alike on every table.

The signatures are read with ``inspect`` and the two Protocols are checked by the type checker: a table that loses or
retypes a parameter fails here before an application that serves either backend through one function does.
"""

from collections.abc import Mapping
import inspect
from inspect import Parameter
import json
from typing import TYPE_CHECKING
from typing import Any

import pytest

from datatables_backend import Column
from datatables_backend import SchemaError
from datatables_backend.mongodb import MongoTable
from datatables_backend.opensearch import IndexColumn
from datatables_backend.opensearch import SearchTable
from datatables_backend.sqlalchemy import SQLTable

from .conftest import many
from .conftest import people

if TYPE_CHECKING:
    from opensearchpy import AsyncOpenSearch
    from opensearchpy import OpenSearch
    from pymongo.asynchronous.database import AsyncDatabase
    from pymongo.database import Database
    from sqlalchemy import ColumnElement
    from sqlalchemy import Connection
    from sqlalchemy.ext.asyncio import AsyncConnection
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.orm import Session

    from datatables_backend import AsyncTable
    from datatables_backend import DTParams
    from datatables_backend import SyncTable
    from datatables_backend.opensearch import AsyncMappingClient
    from datatables_backend.opensearch import AsyncSearchClient
    from datatables_backend.opensearch import MappingClient
    from datatables_backend.opensearch import SearchClient
    from datatables_backend.sqlalchemy import AsyncSource
    from datatables_backend.sqlalchemy import SyncSource

TABLES = [SQLTable, SearchTable, MongoTable]

# The one place to find every way the tables differ, each with its reason. A new option that is in neither list must be
# on both tables, with the same name and default.
# Options only some backends have, with the tables that have them and why:
OPTIONS_OF_ONE_TABLE = {
    'max_result_window': (
        {SearchTable},
        'OpenSearch refuses a page past `index.max_result_window`; MongoDB has no cap',
    ),
    'max_filtered_count': (
        {SQLTable, MongoTable},
        'a count reads every match on SQL and MongoDB; on OpenSearch the exact count costs milliseconds (decision 019)',
    ),
    'vector_search': (
        {SQLTable, SearchTable},
        'a search by meaning runs where the vectors are stored: PostgreSQL with pgvector, OpenSearch and '
        'Elasticsearch (PRD-D25); MongoDB has none',
    ),
    'full_text_search': (
        {SQLTable, SearchTable},
        'a full-text ranking (PRD-F50) on SQL and the search engines, alone or fused with search by meaning; '
        "DjangoTable's is in its own module, and MongoTable builds none on MongoDB's `$text`",
    ),
    'child_vectors': (
        {SQLTable},
        "a child table's vectors (PRD-D26) on SQL: DjangoTable names them by vector_search's path across a reverse "
        "foreign key, and the search engines' are a nested field of the mapping, `nested_vectors`",
    ),
    'child_text': (
        {SQLTable},
        "a child table's texts (PRD-F50, #643) on SQL: DjangoTable has none, and on the search engines the app's query "
        'is a `nested` one',
    ),
    'nested_vectors': (
        {SearchTable},
        "a document's vectors in a `nested` field of the mapping (PRD-D26), the search engines' form of SQL's "
        '`child_vectors`; MongoDB has no vector search',
    ),
}
# Options both have, with the same name and default, that mean something else on one (the test cannot see meaning; the
# list records it so that a reviewer finds it here):
OPTIONS_OF_ANOTHER_MEANING = {
    'unique_key': (
        "None means the source's primary key on SQL and `_id` on MongoDB; OpenSearch has none, so a key is required there"
    )
}
# Keyword options of `fetch` and `fetch_sync` only some tables have, after the common ones, with why; the Protocols
# leave them out (PRD section 5):
FETCH_OPTIONS_OF_ONE_TABLE = {
    SQLTable: ['query_vector', 'query_text'],  # with `vector_search` and `full_text_search`, above
    SearchTable: ['query_vector', 'query_text'],
}
# Public methods only some backends have:
METHODS_OF_ONE_TABLE = {
    SearchTable: {
        'check_mapping',  # the start-up check of PRD-D8: SQL has no mapping to read
        'check_mapping_sync',
        'check_vector_search',  # PRD-D25's check, outside the Protocols (goal 2), as SQLTable's
        'check_vector_search_sync',
    },
    SQLTable: {'check_vector_search', 'check_vector_search_sync'},  # PRD-D25's check, outside the Protocols (goal 2)
}


def conforming(sql: SQLTable, search: SearchTable, mongo: MongoTable):
    """Never called: basedpyright checks each assignment, a table with its own handle and scope types (SPEC-A12.3).
    Catches a table that loses its ``scope``, or retypes its handle or its scope."""
    sql_sync: SyncTable[Session | Connection, ColumnElement[bool]] = sql
    sql_async: AsyncTable[AsyncSession | AsyncConnection, ColumnElement[bool]] = sql
    search_sync: SyncTable[OpenSearch, Mapping[str, Any]] = search
    search_async: AsyncTable[AsyncOpenSearch, Mapping[str, Any]] = search
    mongo_sync: SyncTable[Database[Any], Mapping[str, Any]] = mongo
    mongo_async: AsyncTable[AsyncDatabase[Any], Mapping[str, Any]] = mongo
    return sql_sync, sql_async, search_sync, search_async, mongo_sync, mongo_async


def adopter_wrappers(sql: SQLTable, search: SearchTable, params: 'DTParams'):
    """Never called: basedpyright checks that an adopter annotates a wrapper (or a test fake) with the public handle
    names and passes it to `fetch`, `fetch_sync` and `check_mapping`, with no private name imported (SPEC-A12.5)."""

    def sql_sync(source: 'SyncSource'):
        return sql.fetch_sync(params, source)

    async def sql_async(source: 'AsyncSource'):
        return await sql.fetch(params, source)

    def search_sync(client: 'SearchClient', mapping: 'MappingClient'):
        return search.fetch_sync(params, client), search.check_mapping_sync(mapping)

    async def search_async(client: 'AsyncSearchClient', mapping: 'AsyncMappingClient'):
        return await search.fetch(params, client), await search.check_mapping(mapping)

    return sql_sync, sql_async, search_sync, search_async


def public_methods(table: type) -> set[str]:
    return {name for name, value in vars(table).items() if inspect.isfunction(value) and not name.startswith('_')}


def call_shape(table: type, method: str) -> list[tuple[object, Any]]:
    """The kind and default of each parameter of a method after ``self``, whatever the handle is named."""
    parameters = list(inspect.signature(getattr(table, method)).parameters.values())[1:]
    return [(parameter.kind, parameter.default) for parameter in parameters]


@pytest.mark.parametrize('table', TABLES)
def test_both_tables_have_the_same_public_methods(table: type):
    """SPEC-A12.1: a method one table offers and the other lacks cannot be called through the shared Protocols, so
    beyond `fetch` and `fetch_sync` a table has only the methods listed as its own."""
    assert public_methods(table) == {'fetch', 'fetch_sync', *METHODS_OF_ONE_TABLE.get(table, set())}


@pytest.mark.parametrize('method', ['fetch', 'fetch_sync'])
@pytest.mark.parametrize('table', [SQLTable, SearchTable, MongoTable])
def test_a_table_takes_the_params_and_the_handle_by_position_and_the_scope_by_keyword(table: type, method: str):
    """SPEC-A12.1, PRD-F48: ``fetch(params, handle, /, *, scope=None, cache_namespace=None, ranked=None)`` on every
    table, then only the keyword options `FETCH_OPTIONS_OF_ONE_TABLE` lists, each None by default. The handle is named
    ``source`` on SQLTable, ``client`` on SearchTable and ``database`` on MongoTable, so only its position is common: a
    caller who passes it by name does not serve them all."""
    own = FETCH_OPTIONS_OF_ONE_TABLE.get(table, [])
    assert call_shape(table, method) == [
        (Parameter.POSITIONAL_ONLY, Parameter.empty),
        (Parameter.POSITIONAL_ONLY, Parameter.empty),
        *[(Parameter.KEYWORD_ONLY, None)] * (3 + len(own)),
    ]
    named = list(inspect.signature(getattr(table, method)).parameters)[3:]
    assert named == ['scope', 'cache_namespace', 'ranked', *own]


def constructor_options(table: type) -> dict[str, Any]:
    """The keyword-only constructor options with their defaults."""
    parameters = inspect.signature(table).parameters.values()
    return {parameter.name: parameter.default for parameter in parameters if parameter.kind is Parameter.KEYWORD_ONLY}


def test_a_constructor_option_has_the_same_name_and_default_on_every_table_unless_it_is_listed():
    """SPEC-A12.2: an option that is not specific to one backend is named and defaulted alike on every table. The test
    compares names and defaults only; the lists above also record the differences of meaning it cannot see, and it
    holds them honest: an option listed as some tables' is on those tables only, and one listed as of another meaning
    is on all."""
    options = {table: constructor_options(table) for table in TABLES}
    names = set().union(*options.values())
    for name in names:
        owners = {table for table in TABLES if name in options[table]}
        if name in OPTIONS_OF_ONE_TABLE:
            assert owners == OPTIONS_OF_ONE_TABLE[name][0], name
        else:
            assert owners == set(TABLES), name
            assert len({repr(options[table][name]) for table in TABLES}) == 1, name
    assert set(OPTIONS_OF_ONE_TABLE) <= names
    assert set(OPTIONS_OF_ANOTHER_MEANING) <= names


def built(table: type, **options: Any) -> object:
    """A SQL or MongoDB table of one column, built with ``options``."""
    if table is SQLTable:
        return SQLTable(people, [Column('id')], **options)
    return MongoTable('people', [Column('id')], **options)


@pytest.mark.parametrize(
    ('count', 'error'),
    [(0, ValueError), (-1, ValueError), ('5', TypeError), (5.0, TypeError), (True, TypeError)],
    ids=['zero', 'negative', 'text', 'float', 'bool'],
)
@pytest.mark.parametrize('table', [SQLTable, MongoTable])
def test_a_max_filtered_count_that_is_no_positive_whole_number_fails_when_the_table_is_built(
    table: type, count: object, error: type[Exception]
):
    """SPEC-C20.7: A bound below 1 would answer every search as cut, and `'5'`, `5.0` or `True` would compare as
    something other than the bound the integrator meant; found at start-up, not on a user's request. A bound of 1
    builds, so the errors are the option's own, not Python's for a keyword the table does not take."""
    built(table, max_filtered_count=1)
    with pytest.raises(error, match='max_filtered_count must'):
        built(table, max_filtered_count=count)


def test_only_a_mongodb_table_takes_a_column_of_several_values():
    """SPEC-D24.1, #489: a column declared `many=True` reads a field that holds several values; SQL and OpenSearch do
    not answer one yet, so their tables refuse it when built, naming the column and the keyword, instead of matching the
    cell as one value. A MongoDB table of the same column builds, and the column is one each table takes without `many`.
    Catches a `many` that SQL or OpenSearch silently ignore, and a refusal that reaches MongoDB too."""
    MongoTable('people', [Column('id'), many('name')])
    with pytest.raises(SchemaError, match=r'"name".*many=True'):
        SQLTable(people, [Column('id'), many('name')])
    with pytest.raises(SchemaError, match=r'"name".*many=True'):
        SearchTable('docs', [IndexColumn('id', text='keyword'), many('name')], unique_key='id')


@pytest.mark.parametrize('table', TABLES)
def test_a_table_is_built_from_two_positional_arguments(table: type):
    """SPEC-A12.2: the source (or index) and the columns come first, by position, on every table."""
    positional = [p for p in inspect.signature(table).parameters.values() if p.kind is not Parameter.KEYWORD_ONLY]
    assert len(positional) == 2


def test_a_type_that_is_none_of_the_four_is_a_schema_error_that_names_the_field_and_the_accepted_ones():
    """A `Literal` checks nothing at run time. Catches a message that names a field the column does not have, which
    sends the integrator looking for it."""
    said = r'"name" declares type=\'text\', which is not a type\. Declare one of string, number, date, boolean\.'
    with pytest.raises(SchemaError, match=said):
        SQLTable(people, [Column('id'), Column('name', type=json.loads('"text"'))])
