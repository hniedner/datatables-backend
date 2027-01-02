"""What an app may pass as the limit of a table of documents (PRD-F31), on MongoDB and on the search engines: a mapping,
or None for no limit. A limit that comes out as something else, or as one of no clauses, would show every document.

It runs against clients that record what they are sent; tests/test_opensearch_live.py holds what the engines answer."""

import json
import re
from types import MappingProxyType
from typing import Any

from bson import Decimal128
import pytest

from datatables_backend import SchemaError
from datatables_backend._mongodb.limits import filter_limit
from datatables_backend._opensearch.limits import query_limit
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
async def test_none_adds_nothing(kind: str, entry: str):
    """PRD-F31: None, the one way to pass no limit, is sent as a request without a scope is."""
    expected = await answer(kind, entry, table(kind))
    assert (await answer(kind, entry, table(kind), scope=None))[1] == expected[1]
    assert expected[1]


#: MongoDB's operators that give a list, which is true, also an empty one
GIVING_LISTS = [
    '$concatArrays',
    '$firstN',
    '$lastN',
    '$map',
    '$maxN',
    '$minN',
    '$objectToArray',
    '$range',
    '$regexFindAll',
    '$reverseArray',
    '$setDifference',
    '$setIntersection',
    '$setUnion',
    '$slice',
    '$sortArray',
    '$split',
    '$zip',
]

_OWNER_IS = {'term': {'owner': 7}}
#: What reads as a limit and is met by every document
_ANY: dict[str, list[dict[str, Any]]] = {
    'mongodb': [
        {},
        {'$comment': 'the tenant'},
        {'$expr': True},
        {'$expr': [1, 'yes']},
        {'$expr': []},
        {'$expr': ['$tenant', 1]},
        {'$expr': ''},
        {'$expr': {}},
        {'$expr': {'$and': []}},
        {'$expr': {'owner': 7}},
        # An object of two fields is no operator, even where its first name reads as one
        {'$expr': {'$eq': ['$tenant', 1], 'owner': 7}},
        {'$expr': {'$and': [{'owner': 7}]}},
        {'$expr': {'$or': [{'$eq': ['$owner', 7]}, {'tenant': 1}]}},
        {'$expr': {'$literal': True}},
        {'$expr': {'$literal': '$owner'}},
        {'$expr': '$$ROOT'},
        {'$expr': '$$CURRENT'},
        *({'$expr': {name: ['$teams', [1, 2]]}} for name in GIVING_LISTS),
        {'$expr': {'$mergeObjects': []}},
        {'$expr': {'$arrayToObject': [[]]}},
        {'$expr': {'$allElementsTrue': [[]]}},
        {'$expr': {'$allElementsTrue': [[True, {'$and': []}]]}},
        {'$expr': {'$anyElementTrue': [[{'$eq': ['$tenant', 1]}, 1]]}},
        {'$expr': {'$not': [False]}},
        {'$expr': {'$not': None}},
        {'$or': [{'tenant': 1}, {'$expr': {'$allElementsTrue': [[]]}}]},
        {'$jsonSchema': {}},
        {'$jsonSchema': {'title': 'docs', 'bsonType': 'object', 'properties': {}}},
        {'$jsonSchema': {'description': 'any', 'type': 'object', 'patternProperties': {}, 'dependencies': {}}},
        {'$expr': {'$and': [{'$filter': {'input': '$teams', 'cond': {'$eq': ['$$this', 1]}}}]}},
        {'$expr': Decimal128('sNaN')},
        {'$expr': {'$or': [{'$eq': ['$tenant', 1]}, {'$and': [True]}]}},
        {'$or': [{'tenant': 1}, {}]},
        {'$and': [{}, {'$comment': 'x'}]},
        {'$or': [{'tenant': 1}, {'$and': [{}]}]},
        {'readers': {'$elemMatch': {}}},
        {'readers': {'$elemMatch': {'$or': [{'user': 1}, {}]}}},
    ],
    'search': [
        {'script_score': {'query': {'bool': {}}, 'script': {'source': '1'}}},
        {},
        {'bool': {}},
        {'bool': {'must': [], 'filter': []}},
        {'bool': {'boost': 2}},
        {'bool': {'filter': [{'bool': {'filter': []}}]}},
        {'bool': {'must': {'bool': {}}}},
        {'constant_score': {'filter': {'bool': {}}}},
        {'dis_max': {'queries': [{'term': {'a': 1}}, {'bool': {}}]}},
        {'boosting': {'positive': {'bool': {}}, 'negative': {'term': {'a': 1}}, 'negative_boost': 0.5}},
        {'function_score': {'query': {'bool': {'filter': []}}, 'boost': 2}},
        {'function_score': {'query': None}},
        {'function_score': {'functions': [], 'min_score': None}},
        {'nested': {'path': 'readers', 'query': {'bool': {}}}},
        {'hybrid': {'queries': [{'term': {'a': 1}}, {'bool': {}}]}},
        {'pinned': {'ids': ['1'], 'organic': {'bool': {}}}},
        {'function_score': {'functions': []}},
        {'bool': {'should': [{'term': {'a': 1}}, {'bool': {'filter': []}}]}},
        # As read from a settings file: its texts equal the library's own names without being the same objects
        json.loads('{"function_score": {"boost": 2}}'),
    ],
}


@ENTRIES
@pytest.mark.parametrize(
    ('kind', 'limit'), [(kind, limit) for kind, given in _ANY.items() for limit in given], ids=repr
)
async def test_a_limit_that_asks_for_nothing_is_refused_before_anything_is_sent(
    kind: str, entry: str, limit: dict[str, Any]
):
    """PRD-F31: a filter that somebody built from parts, none of which was there, shows every document. Catches it
    taken for no limit, as a scope and as a base filter. The message says that None means so."""
    refused, sent = await answer(kind, entry, table(kind), scope=limit)
    assert isinstance(refused, SchemaError), refused
    assert 'every document would be shown. Leave an empty part out. Pass None' in str(refused)
    assert sent == []
    with pytest.raises(SchemaError, match=r'^base_filter holds no condition'):
        table(kind, base_filter=limit)


@pytest.mark.parametrize(
    'limit',
    [
        {'$or': None},
        {'$or': []},
        {'tenant': 1, '$or': []},
        {'$and': None},
        {'$or': [{'$and': {'tenant': 1}}]},
        {'readers': {'$elemMatch': {'$or': None}}},
    ],
    ids=repr,
)
async def test_an_or_of_no_list_is_refused_with_the_argument_named(limit: dict[str, Any]):
    """PRD-F31: `{'$or': teams}` where the user's teams are None. Catches Python's own error, which names nothing."""
    refused, sent = await answer('mongodb', 'fetch', table('mongodb'), scope=limit)
    assert (type(refused), sent) == (SchemaError, [])
    assert str(refused).startswith('scope holds an $and or an $or of something else')


@pytest.mark.parametrize(
    'limit',
    [
        {'tenant': 1, '$or': [{'owner': 1}, {}]},
        {'$and': [{'tenant': 1}, {'$or': [{'owner': 1}, {'$comment': 'x'}]}]},
        {'$or': [{'tenant': 1, '$or': [{'owner': 1}, {}]}, {'owner': 2}]},
        {'tenant': 1, '$expr': {'$or': [{'$eq': ['$owner', 2]}, {'$and': []}]}},
        {'tenant': 1, '$expr': {'$and': [{'$eq': ['$owner', 2]}, {'$or': [{'$eq': ['$level', 2]}, True]}]}},
        {'tenant': 1, '$expr': {'$or': True}},
        {'readers': {'$elemMatch': {'level': 1, '$or': [{'user': 1}, {}]}}},
        # A field whose name sorts before every operator's
        {'tenant': 1, '#readers': {'$elemMatch': {'$or': [{'user': 1}, {}]}}},
        {'readers': {'$all': [{'$elemMatch': {'user': 1}}, {'$elemMatch': {'level': 1, '$or': [{'user': 1}, {}]}}]}},
        {'tenant': 1, 'readers': {'$elemMatch': {'parts': {'$elemMatch': {'level': 1, '$or': [{}, {'user': 1}]}}}}},
        # "not private, unless it is mine", and "one of these" by two denials
        {'tenant': 1, '$nor': [{'private': True, '$nor': [{}]}]},
        {'tenant': 1, '$nor': [{'$and': [{'private': True}, {'$nor': [{'owner': 1}, {}]}]}]},
        {'tenant': 1, '$nor': [{'$nor': [{'$or': [{'owner': 1}, {}]}]}]},
        {'readers': {'$elemMatch': {'level': 1, '$nor': [{'user': 1, '$nor': [{}]}]}}},
        {'tenant': 1, 'readers': {'$not': {'$elemMatch': {'blocked': True, '$nor': [{}]}}}},
        {'tenant': 1, '$nor': [{'private': True, 'readers': {'$not': {'$elemMatch': {}}}}]},
        {'tenant': 1, '$nor': [{'readers': {'$not': {'$elemMatch': {'level': 1, '$or': [{'user': 1}, {}]}}}}]},
    ],
    ids=repr,
)
async def test_an_or_with_a_part_that_asks_for_nothing_is_refused_beside_another_condition(limit: dict[str, Any]):
    """PRD-F31: catches the whole tenant shown for "mine, or those of my teams" where the user has no team."""
    refused, sent = await answer('mongodb', 'fetch', table('mongodb'), scope=limit)
    assert isinstance(refused, SchemaError), refused
    assert 'one part of which asks for nothing' in str(refused)
    assert sent == []


@pytest.mark.parametrize(
    'limit',
    [
        {'$comment': 'x', 'tenant': 1},
        {'$expr': {'$eq': ['$tenant', 1]}},
        {'$expr': {'$ne': ['$tenant', 1]}},
        {'tenant': 1, '$expr': {'$and': [True]}},
        {'$expr': '$visible'},
        {'readers': {'$elemMatch': {'user': 1}}},
        {'levels': {'$elemMatch': {'$gt': 1}}},
        {'readers': {'$elemMatch': {'level': 1, '$or': [{'user': 1}, {'user': 2}]}}},
        {'tenant': 1, '$expr': {'$or': [{'$eq': ['$owner', 1]}, {'$eq': ['$owner', 2]}, False]}},
        {'tenant': 1, '$expr': {'$and': {'$or': [{'$eq': ['$owner', 1]}, 0]}}},
        {'readers': {'$elemMatch': {}, '$size': 2}},
        {'tenant': 1, '$and': [{}]},
        {'$expr': {'$or': []}},
        {'$expr': {'$literal': False}},
        {'$expr': {'$or': [{'$eq': ['staff', 'admin']}, {'$eq': ['$owner', 7]}]}},
        {'$expr': {'$eq': [{'$getField': 'a.b'}, 1]}},
        {'$expr': {'$gt': [{'$size': {'$setIntersection': ['$teams', [1, 2]]}}, 0]}},
        {'$expr': {'$in': ['admin', '$$USER_ROLES.role']}},
        {'$expr': {'$cond': [{'$eq': ['$tenant', 1]}, True, {'$literal': 0}]}},
        {'levels': {'$all': [{'$elemMatch': {'$gt': 1}}, {'$elemMatch': {'$lt': 5}}]}},
        {'$expr': 0},
        {'$expr': Decimal128('0')},
        {'$expr': None},
        {'$expr': {'$and': [{'$eq': ['$tenant', 1]}, True]}},
        {'$expr': False},
        {'$or': [{'tenant': 1}, {'$and': [{}, {'tenant': 2}]}]},
        {'$nor': [{}]},
        {'tenant': 1, '$nor': [{'private': True, '$nor': [{'owner': 1}]}]},
        {'tenant': 1, '$nor': [{'$or': [{'owner': 1}, {}]}]},
        {'$nor': [{'$nor': [{'$nor': [{}]}]}]},
        {'tenant': 1, 'readers': {'$not': {'$elemMatch': {'blocked': True, '$nor': [{'owner': 1}]}}}},
        {'tenant': 1, 'readers': {'$not': {'$elemMatch': {'level': 1, '$or': [{'user': 1}, {}]}}}},
        {'tenant': {'$not': {'$in': [2]}}},
        {'tenant': 1, '$expr': {'$not': ['$private']}},
        {'tenant': 1, 'readers': {'$not': {'$elemMatch': {}}}},
        {'tenant': 1, '$nor': [{'private': True, 'readers': {'$not': {'$elemMatch': {'user': 1}}}}]},
        {'$jsonSchema': {'properties': {'owner': {'enum': [1]}}}},
        {'$jsonSchema': {'title': 'docs', 'required': ['owner']}},
        {'$jsonSchema': {'not': {}}},
        {'$expr': {'$allElementsTrue': [[{'$eq': ['$tenant', 1]}, True]]}},
        {'$expr': {'$allElementsTrue': ['$approvals']}},
        {'$expr': {'$anyElementTrue': ['$approvals']}},
        {'$expr': {'$round': ['$score', 0]}},
        {'$expr': {'$anyElementTrue': [[]]}},
        {'$expr': {'$anyElementTrue': {'$literal': [False]}}},
        {'$expr': {'$not': ['$hidden']}},
        {'$expr': {'$not': [True]}},
        {'$expr': {'$not': [[]]}},
        {'$alwaysFalse': 1},
        {'$and': ['no filter, which MongoDB refuses']},
    ],
    ids=repr,
)
async def test_a_filter_that_asks_for_something_is_sent_as_it_is(limit: dict[str, Any]):
    """PRD-F31: catches a right filter refused for a part of it that asks for nothing."""
    answered, sent = await answer('mongodb', 'fetch', table('mongodb'), scope=limit)
    assert not isinstance(answered, Exception), answered
    assert sent


class Owner:
    """A record of the app's, passed by mistake in place of its `id`."""

    def to_dict(self) -> dict[str, Any]:
        return {'id': 7}


class Vector:
    """A value that has no truth of its own, as an array of numpy's."""

    def __bool__(self) -> bool:
        raise ValueError('the truth value of an array is ambiguous')


@pytest.mark.parametrize(
    ('kind', 'limit'),
    [
        ('mongodb', {'owner': {'$ne': Owner()}}),
        ('mongodb', {'owner': Owner()}),
        ('search', {'term': {'owner': Owner()}}),
        ('search', {'bool': {'filter': [{'knn': {'v': {'vector': Vector(), 'k': 5}}}]}}),
        ('search', {'knn': {'field': 'v', 'query_vector': Vector(), 'k': 5, 'filter': {'term': {'tenant': 1}}}}),
    ],
    ids=['denied', 'equal', 'term', 'vector', 'query-vector'],
)
def test_a_value_of_the_apps_own_is_handed_on_as_it_is(kind: str, limit: dict[str, Any]):
    """PRD-F31: catches a record with a `to_dict` of its own written as a document, which no stored value equals, so that
    `$ne` of it shows everything where the client refuses the record itself; and a value asked for its truth."""
    read = filter_limit(limit, 'scope') if kind == 'mongodb' else query_limit(limit, 'scope')
    assert repr(read) == repr(limit)


@TABLES
@ENTRIES
async def test_what_a_client_changes_in_a_query_it_sends_changes_no_later_request(kind: str, entry: str):
    """PRD-F31: a hook of the app's client that adds to a body, or empties a part of it, as a tracing one may. Catches
    the table's own `base_filter` inside the body, which then limits otherwise for everybody after."""
    limit: dict[str, Any] = {'tenant': {'$in': [1]}} if kind == 'mongodb' else {'terms': {'tenant': [1]}}
    limited = table(kind, base_filter=limit)
    _, first = await answer(kind, entry, limited)
    before = json.dumps(_queries(first), default=str)
    for query in _queries(first):
        _emptied(query)
    _, second = await answer(kind, entry, limited)
    assert json.dumps(_queries(second), default=str) == before


def _queries(sent: Any) -> list[Any]:
    """The queries of what was sent: a collection's filters and pipelines, or a search's bodies."""
    return [
        each
        if isinstance(each, dict)
        else {'filters': getattr(each, 'finds', []), 'pipelines': getattr(each, 'aggregates', [])}
        for each in sent
    ]


def _emptied(part: Any) -> None:
    """Every list inside ``part`` made empty."""
    held = part.values() if isinstance(part, dict) else part if isinstance(part, list) else []
    for each in list(held):
        _emptied(each)
    if isinstance(part, list):
        part.clear()


@TABLES
def test_a_limit_is_the_one_that_was_passed_whatever_the_app_changes_later(kind: str):
    """PRD-F31: a list inside a base filter that grows after the table is built, or a scope that two requests share and
    change while one waits, widens nothing. Catches the limit's inner lists and mappings kept as the app's own."""
    teams, inner = ['mine'], {'x': ['mine']}
    limit = (
        {'$and': [{'team': {'$in': teams}}, inner]}
        if kind == 'mongodb'
        else {'bool': {'filter': [{'terms': {'team': teams}}, inner]}}
    )
    on = table(kind, base_filter=limit)
    teams.append('theirs')
    inner['x'].append('theirs')
    limit.clear()
    client: Any = database('sync') if kind == 'mongodb' else Client()
    on.fetch_sync(request('id'), client)
    sent = repr([client.finds, client.counts] if kind == 'mongodb' else client.searches)
    assert 'mine' in sent
    assert 'theirs' not in sent


#: One of no clauses, alone and at every place a query may hold it; what a query builder leaves of it, too
_NONE: dict[str, Any] = {'bool': {'should': []}}
_OWNER: dict[str, Any] = {'term': {'owner': 'me'}}
ONE_OF_NONE: list[Any] = [
    _NONE,
    {'bool': {'should': (), 'minimum_should_match': 1}},
    {'bool': {'should': None}},
    {'bool': {'should': [], 'boost': 2, '_name': 'teams', 'adjust_pure_negative': True}},
    {'bool': {'minimum_should_match': 1}},
    {'bool': {'should': [], 'minimum_should_match': 1, 'must_not': [{'term': {'deleted': True}}]}},
    {'bool': {'should': [], 'must_not': [{'term': {'deleted': True}}]}},
    {'bool': {'should': [], 'mustNot': [{'term': {'deleted': True}}]}},
    {'bool': {'should': [], 'minimum_should_match': '100%', 'filter': [_OWNER]}},
    {'bool': {'should': [], 'filter': [_OWNER]}},
    {'bool': {'should': [], 'must': [_OWNER], 'must_not': []}},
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


#: What reads as a limit and limits nothing, and the word its message has
NO_LIMIT: list[tuple[dict[str, Any], str]] = [
    ({'bool': {'filter': [_OWNER], 'should': [{'term': {'team': 1}}]}}, 'minimum_should_match'),
    ({'bool': {'must': _OWNER, 'should': [{'term': {'team': 1}}], 'must_not': []}}, 'minimum_should_match'),
    ({'bool': {'filter': None}}, 'None in place of clauses'),
    (
        {'nested': {'path': 'teams', 'query': {'bool': {'must': None, 'must_not': [_OWNER]}}}},
        'None in place of clauses',
    ),
    ({'range': {'level': {'lte': None}}}, 'None for a bound'),
    ({'range': {'level': {'from': 1, 'to': None}}}, 'None for a bound'),
    ({'range': {'level': {'from': None, 'to': 3}}}, 'None for a bound'),
    (
        {'bool': {'filter': [{'term': {'a': 1}}], 'should': [{'term': {'b': 1}}], 'minimumShouldMatch': 0}},
        'limits nothing',
    ),
    ({'range': {'level': {}}}, 'no bound at all'),
    (
        {'bool': {'filter': [{'term': {'a': 1}}], 'should': [{'term': {'b': 1}}], 'minimum_should_match': 0}},
        'limits nothing',
    ),
    (
        {'bool': {'must': [{'term': {'a': 1}}], 'should': [{'term': {'b': 1}}], 'minimum_should_match': '-100%'}},
        'limits nothing',
    ),
    (
        {'bool': {'must': [{'term': {'a': 1}}], 'should': [{'term': {'b': 1}}], 'minimum_should_match': -1}},
        'limits nothing',
    ),
    (
        {'bool': {'must': [{'term': {'a': 1}}], 'should': [{'term': {'b': 1}}], 'minimum_should_match': '50%'}},
        'limits nothing',
    ),
    (
        {'bool': {'must': [{'term': {'a': 1}}], 'should': [{'term': {'b': 1}}], 'minimum_should_match': '0<0'}},
        'limits nothing',
    ),
    (
        {'bool': {'must': [{'term': {'a': 1}}], 'should': [{'term': {'b': 1}}], 'minimum_should_match': '0<-1 3<1'}},
        'limits nothing',
    ),
    (
        {'bool': {'must': [{'term': {'a': 1}}], 'should': [{'term': {'b': 1}}], 'minimum_should_match': ' 0 <0 3< 1'}},
        'limits nothing',
    ),
    ({'bool': {'must': [_OWNER], 'should': [{'term': {'b': 1}}, {'term': {'c': 1}}]}}, 'limits nothing'),
    (
        {'bool': {'must': [_OWNER], 'should': [{'term': {'b': 1}}, {'term': {'c': 1}}], 'minimum_should_match': -5}},
        'limits nothing',
    ),
    ({'bool': {'must': [_OWNER], 'should': [{'term': {'b': 1}}], 'minimum_should_match': '99%'}}, 'limits nothing'),
    ({'range': {'level': {'format': 'yyyy'}}}, 'no bound at all'),
    (
        {'bool': {'filter': [_OWNER], 'should': [_OWNER, {'bool': {}}], 'minimum_should_match': 1}},
        'one part of whose should',
    ),
    ({'bool': {'must_not': [_OWNER], 'should': [_OWNER, {'bool': {}}]}}, 'one part of whose should'),
    ({'bool': {'filter': [{'range': {'level': {'gte': 1, 'lt': None}}}]}}, 'None for a bound'),
    ({'wrapper': {'query': 'eyJtYXRjaF9hbGwiOnt9fQ=='}}, 'wrapper'),
    ({'wrapper': {'query': 'e30=', 'boost': 1}}, 'wrapper'),
]


@ENTRIES
@pytest.mark.parametrize(('limit', 'word'), NO_LIMIT, ids=repr)
async def test_a_query_that_only_reads_as_a_limit_is_refused(entry: str, limit: Any, word: str):
    """PRD-F31: a `should` beside a `filter` only scores, a bound or a clause list of None is none, and a `wrapper` cannot
    be read; the engines answer each with more documents than it says (tests/test_opensearch_live.py). Catches one sent."""
    refused, sent = await answer('search', entry, table('search'), scope=limit)
    assert isinstance(refused, SchemaError), refused
    assert str(refused).startswith('scope holds a ')
    assert word in str(refused)
    assert 'pass None as the limit' not in str(refused)  # which would take the rest of the limit away too
    assert sent == []
    with pytest.raises(SchemaError, match=r'^base_filter holds a '):
        table('search', base_filter=limit)


#: What an app builds of a list that is empty for a user, which every document meets, by itself or among its children
_OPEN: list[dict[str, Any]] = [
    {'bool': {}},
    {'bool': {'filter': []}},
    {'bool': {'must': [], 'must_not': []}},
    {'bool': {'should': [{'term': {'b': 1}}, {'bool': {'filter': []}}]}},
    {'constant_score': {'filter': {'bool': {'filter': []}}}},
    {'nested': {'path': 'readers', 'query': {'bool': {'filter': []}}}},
    {'has_child': {'type': 'grant', 'query': {'bool': {'filter': []}}}},
    {'has_parent': {'parent_type': 'folder', 'query': {'bool': {'filter': []}}}},
    {'bool': {'filter': [{'has_child': {'type': 'grant', 'query': {'bool': {'filter': []}}}}]}},
]
#: "One of these", as the engines take it
_ONE_OF: list[Any] = [
    lambda one, other: {'bool': {'should': [one, other]}},
    lambda one, other: {'bool': {'should': [other, one], 'minimum_should_match': 1}},
    lambda one, other: {'bool': {'should': (one, other)}},
    lambda one, other: {'bool': {'should': [one, _OWNER, other], 'minimum_should_match': 2}},
    lambda one, other: {'dis_max': {'queries': [one, other]}},
    lambda one, other: {'hybrid': {'queries': [one, other]}},
    lambda one, other: {'bool': {'must_not': [{'bool': {'must_not': [one, other]}}]}},
    # "not what is not one, unless it is the other"
    lambda one, other: {'bool': {'must_not': {'bool': {'must': {'bool': {'must_not': one}}, 'mustNot': other}}}},
]
#: Where an app writes "one of these" in a limit, beside what limits otherwise
_AROUND_ONE_OF: list[Any] = [
    lambda one_of: {'bool': {'filter': [_OWNER, one_of]}},
    lambda one_of: {'bool': {'must': one_of, 'filter': [_OWNER]}},
    lambda one_of: {'bool': {'filter': [_OWNER, {'bool': {'must': [one_of]}}]}},
    lambda one_of: {'bool': {'filter': [_OWNER], 'must_not': [{'bool': {'must_not': [one_of]}}]}},
    lambda one_of: {'bool': {'should': [{'bool': {'filter': [_OWNER, one_of]}}, {'term': {'tenant': 2}}]}},
    lambda one_of: {'constant_score': {'filter': {'bool': {'filter': [_OWNER, one_of]}}}},
    lambda one_of: {'bool': {'filter': [_OWNER, {'constant_score': {'filter': one_of}}]}},
    lambda one_of: {'bool': {'filter': [_OWNER, {'nested': {'path': 'readers', 'query': one_of}}]}},
    lambda one_of: {'function_score': {'query': {'bool': {'filter': [_OWNER, one_of]}}}},
]


@ENTRIES
@pytest.mark.parametrize('around', _AROUND_ONE_OF)
@pytest.mark.parametrize('one_of', _ONE_OF)
@pytest.mark.parametrize('part', _OPEN, ids=repr)
async def test_one_of_with_an_open_part_is_refused_wherever_it_stands(entry: str, around: Any, one_of: Any, part: Any):
    """PRD-F31: "the tenant's documents that are public or mine" for a user whose list is empty, which the engines answer
    with all of the tenant (tests/test_opensearch_live.py). Catches one sent, however deep it stands and whatever
    stands beside it."""
    limit = around(one_of({'term': {'public': True}}, part))
    refused, sent = await answer('search', entry, table('search'), scope=limit)
    assert isinstance(refused, SchemaError), refused
    assert re.search(
        r'holds a (bool|dis_max|hybrid) query one part of whose (should|queries|must_not|mustNot) asks', str(refused)
    )
    assert sent == []
    with pytest.raises(SchemaError, match=r'^base_filter holds a \w+ query one part of whose'):
        table('search', base_filter=limit)


@pytest.mark.parametrize(
    'limit',
    [
        {'has_child': {'type': 'grant', 'query': {'bool': {}}}},
        {'bool': {'filter': [{'has_parent': {'parent_type': 'folder', 'query': {'bool': {}}}}]}},
        # A child asked for in what only scores limits nothing
        {
            'function_score': {
                'query': {'bool': {}},
                'functions': [{'filter': {'has_child': {'type': 'grant', 'query': _OWNER_IS}}, 'weight': 2}],
            }
        },
        {
            'boosting': {
                'positive': {'bool': {'filter': []}},
                'negative': {'has_child': {'type': 'grant', 'query': _OWNER_IS}},
                'negative_boost': 0.5,
            }
        },
    ],
    ids=repr,
)
async def test_a_child_of_which_nothing_is_asked_is_refused_with_the_way_out(limit: dict[str, Any]):
    """PRD-F31: catches it sent, which shows every document with a child, or every one where the child only scores; and
    the way out refused."""
    refused, sent = await answer('search', 'fetch', table('search'), scope=limit)
    assert (type(refused), sent) == (SchemaError, [])
    assert '{"match_all": {}}' in str(refused)
    meant = {'has_child': {'type': 'grant', 'query': {'match_all': {}}}}
    assert query_limit(meant, 'scope') == meant


_LOOKUP = {'index': 'teams', 'path': 'owner'}
AT_LEAST = {'minimum_should_match': 1}


@pytest.mark.parametrize(
    ('limit', 'word'),
    [
        # the score decides what is found, and a field named as what only scores
        (
            {
                'function_score': {
                    'query': _OWNER,
                    'functions': [{'filter': {'bool': {'should': [_OWNER, {'bool': {}}]}}, 'weight': 2}],
                    'min_score': 2,
                }
            },
            'whose should',
        ),
        (
            {'knn': {'functions': {'vector': [1], 'k': 2, 'filter': {'dis_max': {'queries': [_OWNER, {'bool': {}}]}}}}},
            'whose queries',
        ),
        *(
            (
                {
                    kind: {
                        field: {
                            'k': 2,
                            'filter': {'bool': {'filter': [_OWNER], 'should': [_OWNER, {'bool': {}}]} | AT_LEAST},
                        }
                    }
                },
                'whose should',
            )
            for kind, field in (('knn', 'shape'), ('knn', 'match'), ('neural', 'prefix'), ('neural', 'terms'))
        ),
        (
            {
                'knn': {
                    'field': 'shape',
                    'k': 2,
                    'filter': [{'bool': {'should': [_OWNER, {'bool': {}}]}}],
                }
            },
            'whose should',
        ),
        # values looked up to be left out, of which too few are found
        (
            {
                'bool': {
                    'must_not': {
                        'terms': {'team': {**_LOOKUP, 'query': {'bool': {'must': _OWNER, 'must_not': {'bool': {}}}}}}
                    }
                }
            },
            'whose must_not',
        ),
        # each part open, so that asking for all of them asks for nothing
        (
            {'bool': {'filter': [_OWNER, {'bool': {'should': [{'bool': {}}] * 2, 'minimum_should_match': 2}}]}},
            'whose should',
        ),
        ({'bool': {'filter': [_OWNER, {'pinned': {'ids': ['1'], 'organic': {'bool': {}}}}]}}, 'whose organic'),
        (
            {'bool': {'filter': [_OWNER, {'dis_max': {'queries': [_OWNER, {'rule': {'organic': {'bool': {}}}}]}}]}},
            'a dis_max',
        ),
        (
            {'bool': {'filter': [_OWNER, {'terms': {'team': {**_LOOKUP, 'query': {'bool': {}}}}}]}},
            'looks its values up',
        ),
        ({'terms': {'team': {**_LOOKUP, 'query': {'bool': {'should': []}}}}}, 'an empty should'),
        (
            {
                'terms': {
                    'team': {
                        **_LOOKUP,
                        'query': {'bool': {'filter': [_OWNER, {'bool': {'should': [_OWNER, {'bool': {}}]}}]}},
                    }
                }
            },
            'whose should',
        ),
    ],
    ids=repr,
)
async def test_other_queries_that_an_open_part_opens_are_refused(limit: Any, word: str):
    """PRD-F31: the queries only one of the engines knows. Catches one that passes unread."""
    refused, sent = await answer('search', 'fetch', table('search'), scope=limit)
    assert (type(refused), sent) == (SchemaError, [])
    assert word in str(refused)


@pytest.mark.parametrize('around', _AROUND_ONE_OF)
@pytest.mark.parametrize('one_of', _ONE_OF)
@pytest.mark.parametrize(
    'part',
    [
        {'terms': {'owner': []}},
        {'match_all': {}},
        {'bool': {'must_not': [_OWNER]}},
        {'bool': {'filter': [_OWNER, {'bool': {}}]}},
        {'nested': {'path': 'readers', 'query': {'term': {'readers.user': 1}}}},
        {'has_child': {'type': 'grant', 'query': {'match_all': {}}}},
        {'terms': {'team': {**_LOOKUP, 'query': {'term': {'user': 7}}}}},
    ],
    ids=repr,
)
async def test_one_of_whose_parts_all_ask_for_something_is_sent(around: Any, one_of: Any, part: Any):
    """PRD-F31: catches a right limit refused, as by a list that is empty and says so, or a `match_all` somebody wrote."""
    found, sent = await answer(
        'search', 'fetch_sync', table('search'), scope=around(one_of({'term': {'public': True}}, part))
    )
    assert not isinstance(found, Exception), found
    assert sent


@pytest.mark.parametrize(
    'limit',
    [
        {'bool': {'must_not': [{'term': {'tenant': 2}}], 'should': [{'term': {'tenant': 1}}]}},
        {'bool': {'filter': [{'term': {'tenant': 1}}], 'should': [{'term': {'team': 1}}], 'minimum_should_match': 1}},
        {'range': {'level': {'lte': 3}}},
        {'term': {'range': {'value': None}}},
        {'term': {'bool': {'value': 'a field of that name'}}},
        {'match': {'bool': {'query': 'a field of that name', 'minimum_should_match': 2}}},
        {'script_score': {'query': {'match_all': {}}, 'script': {'source': '1', 'params': {'bool': {'should': []}}}}},
        {'bool': {'should': [{'term': {'tenant': 1}}]}},
        {'bool': {'should': {'term': {'tenant': 1}}}},
        {'terms': {'tenant': []}},
        # a field, or a rule of another query, named as a query is
        {'match': {'wrapper': {'query': 'x'}}},
        {'knn': {'range': {'vector': [1], 'k': 2, 'filter': _OWNER}}},
        {'knn': {'bool': {'vector': [1], 'k': 2, 'filter': {'bool': {'should': [_OWNER], 'must_not': _OWNER}}}}},
        {'intervals': {'range': {'match': {'query': 'x'}}}},
        {'geo_shape': {'range': {'shape': {'type': 'point', 'coordinates': [1, 2]}}}},
        {'percolate': {'field': 'q', 'document': {'range': {'min': 1}}}},
        {'bool': {'filter': [{'term': {'a': 1}}], 'minimum_should_match': 0}},
        # without a must or a filter the engines ask for one clause all the same
        {'bool': {'should': [{'term': {'b': 1}}], 'minimum_should_match': 0}},
        {'bool': {'should': [{'term': {'b': 1}}], 'must_not': [{'term': {'c': 1}}], 'minimum_should_match': '50%'}},
        {'bool': {'filter': [{'term': {'a': 1}}, {'bool': {}}]}},
        # an open part that leaves the others to limit, that only scores, or that leaves out everything
        {'bool': {'filter': [_OWNER, {'bool': {'should': [_OWNER, {'bool': {}}], 'minimum_should_match': 2}}]}},
        {
            'bool': {
                'filter': [
                    {'bool': {'should': [_OWNER, {'term': {'a': 1}}, {'bool': {}}], 'minimumShouldMatch': 3}},
                    _OWNER,
                ]
            }
        },
        {
            'function_score': {
                'query': _OWNER,
                'functions': [{'filter': {'bool': {'should': [_OWNER, {'bool': {}}]}}, 'weight': 2}],
            }
        },
        {
            'boosting': {
                'positive': _OWNER,
                'negative': {'dis_max': {'queries': [_OWNER, {'bool': {}}]}},
                'negative_boost': 0.5,
            }
        },
        {'bool': {'must_not': [{'bool': {}}]}},
        {'bool': {'must_not': [{'bool': {'must_not': [{'bool': {'must_not': [{'bool': {}}]}}]}}]}},
        # of two clauses all but one, half, all as neither rule is for so few, and what the engine reads or refuses itself
        *(
            {
                'bool': {
                    'must': [_OWNER],
                    'should': [{'term': {'b': 1}}, {'term': {'c': 1}}],
                    'minimum_should_match': wanted,
                }
            }
            for wanted in (-1, '50%', '3<0', 'x<0', 'most')
        ),
        {'bool': {'must': [_OWNER], 'should': [{'term': {'b': 1}}], 'minimum_should_match': '-30%'}},
        {'bool': {'must_not': [_OWNER]}},
        {'bool': {'mustNot': [_OWNER]}},
        # what limits, or is the engine's to refuse
        {'function_score': {'query': _OWNER, 'boost': 2}},
        {'function_score': {'functions': [], 'min_score': 1}},
        {'constant_score': {'boost': 1}},
        {'dis_max': {'tie_breaker': 1}},
        {'bool': {'another': 1}},
        {'bool': {}, 'term': {'a': 1}},
        {'bool': []},
        {'wrapper': {}},
        {'match_all': {}},
        {'rank_feature': {'field': 'range', 'range': {}}},
        {'bool': {'should': [{'term': {'b': 1}}, {'match_all': {}}]}},
        {'bool': {'filter': [{'term': {'a': 1}}], 'should': [{'term': {'b': 1}}], 'minimum_should_match': '1<75%'}},
        # read from the app's settings, so each key is a text of its own
        json.loads('{"script": {"script": {"source": "1", "params": {"bool": {"should": []}}}}}'),
    ],
    ids=repr,
)
async def test_a_query_that_is_no_empty_should_is_sent_as_it_is(limit: Any):
    """PRD-F31: a query builder writes every clause list, empty ones too, and a `bool` that asks for nothing adds nothing
    beside another clause that must hold. Catches a refusal of it."""
    found, sent = await answer('search', 'fetch_sync', table('search'), scope=limit)
    assert found.error is None
    assert repr(limit) in repr(sent[0])
