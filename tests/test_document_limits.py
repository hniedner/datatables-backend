"""What an app may pass as the limit of a table of documents (PRD-F31), on MongoDB and on the search engines: a mapping,
or None for no limit. A limit that comes out as something else, or as one of no clauses, would show every document.

It runs against clients that record what they are sent; tests/test_opensearch_live.py holds what the engines answer."""

import json
from types import MappingProxyType
from typing import Any

import pytest

from datatables_backend import SchemaError
from datatables_backend.mongodb import MongoTable
from datatables_backend.opensearch import IndexColumn
from datatables_backend.opensearch import SearchTable

from .conftest import request
from .test_mongodb import database
from .test_opensearch import AsyncClient
from .test_opensearch import Client

COLUMNS = [IndexColumn('id'), IndexColumn('tenant')]
#: What `user.tenant and {...}` gives where the user has no tenant, by the type of the tenant, and other slips
NO_MAPPING = [False, True, '', 0, [], [('tenant', 1)], 'tenant:1']
ENTRIES = pytest.mark.parametrize('entry', ['fetch_sync', 'fetch'])
TABLES = pytest.mark.parametrize('kind', ['mongodb', 'search'])


def table(kind: str, **options: Any) -> Any:
    return (
        MongoTable('docs', COLUMNS, unique_key='id', **options)
        if kind == 'mongodb'
        else SearchTable('docs', COLUMNS, unique_key='id', **options)
    )


async def answer(kind: str, entry: str, on: Any, **options: Any) -> tuple[Any, list[Any]]:
    """The answer of a request through ``entry``, and everything the client was sent."""
    if kind == 'mongodb':
        client: Any = database('async' if entry == 'fetch' else 'sync')
    else:
        client = AsyncClient() if entry == 'fetch' else Client()
    params = request('id', 'tenant')
    try:
        found = (
            await on.fetch(params, client, **options) if entry == 'fetch' else on.fetch_sync(params, client, **options)
        )
    except (TypeError, SchemaError) as refused:
        found = refused
    sent = client.collections if kind == 'mongodb' else [*client.searches, *client.counts]
    return found, sent


@TABLES
@ENTRIES
@pytest.mark.parametrize('limit', NO_MAPPING, ids=repr)
async def test_a_scope_that_is_no_mapping_is_refused_before_anything_is_sent(kind: str, entry: str, limit: object):
    """PRD-F31: `scope=user.tenant and {'tenant': user.tenant}` is `''` for a user without a tenant; taken for no limit it
    would show everyone's documents. `TypeError` names the argument, what it is and None, the one way to pass no limit.
    Catches a falsy limit dropped, a list of pairs read as a document, and one of the two entry points left out."""
    refused, sent = await answer(kind, entry, table(kind), scope=limit)
    assert isinstance(refused, TypeError), refused
    assert str(refused).startswith(f'scope is a {type(limit).__name__}: pass a mapping'), refused
    assert 'None for no limit' in str(refused)
    assert sent == []


@TABLES
@pytest.mark.parametrize('limit', NO_MAPPING, ids=repr)
def test_a_base_filter_that_is_no_mapping_is_refused_when_the_table_is_built(kind: str, limit: object):
    """PRD-F31: the same as a base filter, found at start-up. Catches the check made for the scope alone."""
    with pytest.raises(TypeError, match=f'^base_filter is a {type(limit).__name__}: pass a mapping'):
        table(kind, base_filter=limit)


@TABLES
@ENTRIES
@pytest.mark.parametrize('limit', [None, {}], ids=repr)
async def test_none_and_an_empty_mapping_add_nothing(kind: str, entry: str, limit: object):
    """PRD-F31: both are sent as a request without a scope is, as documented. Catches a refusal of either."""
    expected = await answer(kind, entry, table(kind))
    assert (await answer(kind, entry, table(kind), scope=limit))[1] == expected[1]
    assert expected[1]


#: One of no clauses, alone and at every place a query may hold it; what a query builder leaves of it, too
_NONE: dict[str, Any] = {'bool': {'should': []}}
_OWNER = {'term': {'owner': 'me'}}
ONE_OF_NONE: list[Any] = [
    _NONE,
    {'bool': {'should': (), 'minimum_should_match': 1}},
    {'bool': {'should': None}},
    {'bool': {'should': [], 'boost': 2, '_name': 'teams', 'adjust_pure_negative': True}},
    {'bool': {'minimum_should_match': 1}},
    {'bool': {'must': [], 'should': [], 'filter': None, 'must_not': []}},
    {'bool': {'filter': [{'term': {'public': True}}, _NONE]}},
    {'bool': {'filter': [{'bool': {'must': {'bool': {'filter': [_NONE]}}}}]}},
    {'bool': {'should': [_OWNER, _NONE]}},
    {'bool': {'must_not': [_NONE]}},
    {'constant_score': {'filter': _NONE}},
    {'nested': {'path': 'teams', 'query': _NONE}},
    {'dis_max': {'queries': (_OWNER, _NONE)}},
    {'bool': MappingProxyType({'should': []})},
    MappingProxyType({'bool': MappingProxyType({'filter': [MappingProxyType(_NONE)]})}),
]


@ENTRIES
@pytest.mark.parametrize('limit', ONE_OF_NONE, ids=repr)
async def test_a_bool_query_of_an_empty_should_is_refused_before_anything_is_sent(entry: str, limit: Any):
    """PRD-F31: `{'bool': {'should': [term(team) for team in user.teams]}}` for a user of no team matches every document
    (tests/test_opensearch_live.py). `SchemaError` names the `terms` query, whose empty list matches none; as a base
    filter it is raised when the table is built. Catches it sent, wherever it stands: beside "mine" in a `should` it
    lets every document through, too."""
    refused, sent = await answer('search', entry, table('search'), scope=limit)
    assert isinstance(refused, SchemaError), refused
    assert str(refused).startswith('scope holds a bool query'), refused
    assert '"terms"' in str(refused)
    assert sent == []
    with pytest.raises(SchemaError, match=r'^base_filter holds a bool query'):
        table('search', base_filter=limit)


@pytest.mark.parametrize(
    'limit',
    [
        {'bool': {'must': [{'term': {'tenant': 1}}], 'should': [], 'filter': []}},
        {'bool': {'must_not': [{'term': {'tenant': 2}}], 'should': []}},
        {'bool': {'filter': [{'term': {'tenant': 1}}], 'should': []}},
        {'bool': {'must': [], 'filter': []}},
        {'bool': {}},
        {'term': {'bool': {'value': 'a field of that name'}}},
        {'match': {'bool': {'query': 'a field of that name', 'minimum_should_match': 2}}},
        {'script_score': {'query': {'match_all': {}}, 'script': {'source': '1', 'params': {'bool': {'should': []}}}}},
        {'bool': {'should': [{'term': {'tenant': 1}}]}},
        {'bool': {'should': {'term': {'tenant': 1}}}},
        {'terms': {'tenant': []}},
        # read from the app's settings, so each key is a text of its own
        json.loads('{"script": {"script": {"source": "1", "params": {"bool": {"should": []}}}}}'),
    ],
    ids=repr,
)
async def test_a_query_that_is_no_empty_should_is_sent_as_it_is(limit: Any):
    """PRD-F31: a query builder writes every clause list, empty ones too: an empty `should` beside another clause is
    none, and a `bool` that asks for nothing adds nothing, as `{}` does. Catches a refusal of either."""
    found, sent = await answer('search', 'fetch_sync', table('search'), scope=limit)
    assert found.error is None
    assert repr(limit) in repr(sent[0])
