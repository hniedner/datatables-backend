"""The limits' invariant on the document stores (PRD-F31, PRD-C15, PRD-C19): with a base filter and a scope, each absent
or any kind of limit, `MongoTable` and `SearchTable` answer a request exactly as a table without limits answers it over
a collection, or an index, that holds only the documents both let through.

The MongoDB property runs where DTB_MONGODB_URL names a server and the other where DTB_OPENSEARCH_URL names an OpenSearch
or an Elasticsearch cluster, else each is skipped (tests/conftest.py). The collections ``dtb_test_limits...`` and the
indices ``dtb-test-docs-limits...`` are this module's own: all documents, and those of each of two users.

The app may change its limit after it was passed (`emptied`): a base filter once the table is built, a scope while
`fetch` waits. A limit is what it was when it was passed.
"""

import asyncio
from collections import ChainMap
from collections import OrderedDict
from collections.abc import Callable
from collections.abc import Iterable
from collections.abc import Iterator
from copy import copy
from dataclasses import dataclass
from dataclasses import field
from dataclasses import replace
from datetime import date
from decimal import Decimal
import re
from types import MappingProxyType
from typing import Any

from bson import Regex
from elasticsearch import Elasticsearch
from hypothesis import example
from hypothesis import given
from hypothesis import strategies as st
from pymongo import AsyncMongoClient
from pymongo import MongoClient
import pytest

from datatables_backend import Column
from datatables_backend import DTParams
from datatables_backend import DTResponse
from datatables_backend import OptionsCache
from datatables_backend import SchemaError
from datatables_backend import TotalCache
from datatables_backend import VectorSearch
from datatables_backend.mongodb import MongoTable
from datatables_backend.opensearch import IndexColumn
from datatables_backend.opensearch import NestedVectors
from datatables_backend.opensearch import SearchTable

from .conftest import ELASTIC
from .conftest import MONGODB_DATABASE
from .conftest import MONGODB_URL
from .conftest import async_search_client
from .conftest import mongodb_live
from .conftest import opensearch_live
from .conftest import search_client
from .conftest import server_examples
from .limit_kinds import EACH_PART
from .limit_kinds import PANES
from .limit_kinds import Asked
from .limit_kinds import Kinds
from .limit_kinds import Limit
from .limit_kinds import LimitKind
from .limit_kinds import Reached
from .limit_kinds import Row
from .limit_kinds import allowed
from .limit_kinds import ask
from .limit_kinds import asked
from .limit_kinds import limits
from .limit_kinds import names_of
from .limit_kinds import spread
from .limit_kinds import with_likes
from .limit_kinds import written
from .test_reference_mongodb import stored

#: The drawn examples of each property under the `ci` profile, beside the pinned ones
EXAMPLES, SEARCH_EXAMPLES = 150, 90

# -- the documents ---

VECTORS: list[list[int] | None] = [[1, 0, 0], [0, 1, 0], [1, 1, 0], None, [0, 1, 2], [-1, 0, 1], [2, 1, 0]]


def owned(row: Row, seed: int) -> Row:
    """``row`` with what it belongs to, all read off one number: a tenant, none or two of them, an owner, a level, the
    users who may read it, and vectors of its own and of its parts."""
    readers = [{'user': user, 'level': 1 + (seed + user) % 3} for user in (1, 2, 3) if seed // user % 3 == 0]
    return {
        **row,
        'tenant': (1, 2, None, 'one', [1, 2])[seed % 5],
        'owner': 1 + seed % 3,
        'level': seed % 6,
        'org': {'team': ('north', 'south')[seed // 2 % 2]},
        'readers': readers,
        'vector': VECTORS[seed % len(VECTORS)],
        'parts': [
            {'word': f'part {place}', 'vector': VECTORS[(seed + place) % 3]} for place in range(seed % 3)
        ],
    }  # fmt: skip


def store_of(rows: list[Row], seeds: list[int]) -> list[Row]:
    return [owned(row, seeds[place % len(seeds)] + 7 * place) for place, row in enumerate(with_likes(rows))]


# -- a case ---


@dataclass(frozen=True)
class Case:
    """A request to one table under ``base`` by two users, each under a scope of their own, who share its caches.
    ``search``: the vector a search by meaning asks for, over the documents' own vectors or their parts'."""

    asked: Asked
    seeds: list[int]
    base: Limit | None
    scopes: tuple[Limit | None, Limit | None]
    search: tuple[str, list[int]] | None = None


@st.composite
def limited(draw: st.DrawFn, kinds: Kinds, *, searches: bool = False) -> Case:
    base, first, second = (draw(limits(kinds)) for _ in range(3))
    seeds = draw(st.lists(st.integers(0, 209), min_size=1, max_size=5))
    vectors = st.tuples(spread(['vector', 'parts']), spread([[1, 0, 0], [1, 2, 0], [0, 1, 1]]))
    search = draw(spread([True, False, False])) if searches else False
    return Case(draw(asked(ranks=search)), seeds, base, (first, second), draw(vectors) if search else None)


def own(part: Any) -> Any:
    """``part`` with mappings and lists of its own, since the kinds share some, each of the type it has."""
    if isinstance(part, dict):
        copied = copy(part)
        copied.update({name: own(each) for name, each in part.items()})
        return copied
    return [own(each) for each in part] if isinstance(part, list) else part


def emptied(part: Any) -> None:
    """Every mapping and list of a limit emptied, as an app does that fills one object again and again."""
    if isinstance(part, dict | list):
        for each in list(part.values() if isinstance(part, dict) else part):
            emptied(each)
        part.clear()


@dataclass
class Store:
    """One of the two stores as the property drives it, through the sync and the async client."""

    client: Any
    async_client: Any
    runner: asyncio.Runner
    kinds: Kinds
    joins: dict[str, Callable[..., Any]]
    #: The kinds that limit nothing though they read as a limit, which are refused
    refused: frozenset[str] = frozenset()
    #: A search by meaning may find fewer documents than there are, as on OpenSearch before 3.5 (docs/databases.md)
    loses_neighbours: bool = False

    def load(self, rows: list[Row], views: list[list[Row]]) -> None:
        """Fills the store with all documents, and each user's twin with the documents they may see."""
        raise NotImplementedError

    def table(self, given: Case, user: int | None, options: dict[str, Any]) -> Any:
        """The table over the store (None) or over a user's twin."""
        raise NotImplementedError

    def answer(self, table: Any, params: DTParams, **options: Any) -> DTResponse:
        return table.fetch_sync(params, self.client, cache_namespace='app', **options)

    def fetched(self, table: Any, params: DTParams, waiting: Callable[[], None], **options: Any) -> DTResponse:
        """`fetch`'s answer where the app calls ``waiting`` once the request waits for the server."""
        return self.runner.run(
            interrupted(table.fetch(params, self.async_client, cache_namespace='app', **options), waiting)
        )


def check(store: Store, given: Case, reached: Reached) -> None:
    rows = store_of(given.asked.rows, given.seeds)
    views = [allowed(rows, (given.base, scope), store.kinds) for scope in given.scopes]
    store.load(rows, views)
    caches = {'total_cache': TotalCache(600), 'options_cache': OptionsCache(600)}
    named = frozenset(name for limit in (given.base, *given.scopes) for name in names_of(limit))
    refusable = named & store.refused
    try:
        answers = limited_answers(store, given, caches)
    except SchemaError as error:
        assert refusable, error
        reached.see(*(f'refused: {name}' for name in refusable))
        return
    assert not refusable, f'{refusable} was taken for a limit'
    for user, answer in answers:
        expected = sent(store.answer, store.table(given, user, {}), given)
        if given.search and store.loses_neighbours:
            assert {row['id'] for row in answer['data']} <= {row['id'] for row in views[user]}
            assert answer['recordsFiltered'] <= len(views[user])
        else:
            assert answer == expected, f'base filter {given.base}, scope {given.scopes[user]}'
        if len(views[user]) < len(rows) and expected.get('error') is None:
            reached.see('answered with rows left out', *changed_by(given, user, views[user], expected))


def limited_answers(store: Store, given: Case, caches: dict[str, Any]) -> Iterator[tuple[int, dict[str, Any]]]:
    """What each user is answered through one table and its caches, the first one again through `fetch`, and the second
    with the base filter and the scope in each other's place."""
    first, second = given.scopes

    def limit(of: Limit | None) -> Any:
        return own(written(of, store.kinds, store.joins, None))

    def table(base: Limit | None) -> Any:
        passed = limit(base)
        built = store.table(given, None, {**caches, 'base_filter': passed})
        emptied(passed)
        return built

    on = table(given.base)
    answers = [(0, sent(store.answer, on, given, scope=limit(first)))]
    answers.append((1, sent(store.answer, on, given, scope=limit(second))))
    scope = limit(first)
    answers.append((0, sent(store.fetched, on, given, scope=scope, waiting=lambda: emptied(scope))))
    answers.append((1, sent(store.answer, table(second), given, scope=limit(given.base))))
    return iter(answers)


def sent(answer: Callable[..., DTResponse], table: Any, given: Case, **options: Any) -> dict[str, Any]:
    beside = {} if given.asked.ranked is None else {'ranked': given.asked.ranked}
    if given.search is not None:
        beside['query_vector'] = given.search[1]
    return answer(table, given.asked.params, **options, **beside).to_dict()


async def interrupted(request: Any, waiting: Callable[[], None]) -> DTResponse:
    """What ``request`` answers when the app calls ``waiting`` as soon as the request waits for the server."""
    task = asyncio.ensure_future(request)
    await asyncio.sleep(0)
    waiting()
    return await task


def changed_by(given: Case, user: int, view: list[Row], answer: dict[str, Any]) -> Iterator[str]:
    """What an answer that the limits changed was made of."""
    named = {f'limit: {name}' for limit in (given.base, given.scopes[user]) for name in names_of(limit)}
    parts = {
        'asked: panes': bool(answer.get('searchPanes')),
        'asked: a filter': 0 < answer['recordsFiltered'] < answer['recordsTotal'],
        'asked: ranked': bool(given.asked.ranked),
        f'search: {given.search and given.search[0]}': bool(given.search and answer['data']),
        **dict.fromkeys(sorted(named), bool(view)),
    }
    return (name for name, reached in parts.items() if reached)


ASKED = ['asked: panes', 'asked: a filter', 'asked: ranked']


def reachable(kinds: Kinds, keep_none: set[str], refused: Iterable[str] = ()) -> list[str]:
    left = [f'refused: {name}' for name in refused]
    return [*ASKED, *left, *(f'limit: {name}' for name in kinds if name not in {*keep_none, *refused})]


def pinned(cases: Iterable[Case]) -> Callable[[Callable[..., None]], Callable[..., None]]:
    def decorate(test: Callable[..., None]) -> Callable[..., None]:
        for each in reversed(list(cases)):
            test = example(each)(test)
        return test

    return decorate


SEEDS = [4, 11, 23, 32, 60]
_LISTS = {'searchPanes_options': {'viewCount': True, 'viewTotal': True}, 'searchPanes': {'b': ['true']}}
SEARCHED = ask('id', 's', 'n', 'b', search={'value': 're'}, **_LISTS)
UNFILTERED = ask('id', 's', 'n', 'b')


def each_kind(kinds: Kinds) -> Iterator[Case]:
    """Each kind of limit once, alone, beside a scope and inside one, so that none waits for a draw."""
    beside = ('or', 'an owner', 'a level')
    for name in kinds:
        yield Case(SEARCHED, SEEDS, name, (None, beside))
        yield Case(UNFILTERED, SEEDS, None, (('not', name), ('and', beside, name)))
    for part in EACH_PART:
        yield Case(part, SEEDS, None, ('an owner', 'a level'))


# -- MongoDB ---


def _tenants(row: Row) -> list[Any]:
    """What MongoDB and a search engine compare a tenant with: each value of a list."""
    tenant = row['tenant']
    return tenant if isinstance(tenant, list) else [tenant]


def _has(row: Row, *tenants: Any) -> bool:
    return any(each in tenants for each in _tenants(row))


def _reads(row: Row, user: int, *levels: int) -> bool:
    return any(each['user'] == user and each['level'] in (levels or (1, 2, 3)) for each in row['readers'])


MONGODB: Kinds = {
    'a value': LimitKind(lambda _: {'tenant': 1}, lambda row: _has(row, 1)),
    'eq': LimitKind(lambda _: {'tenant': {'$eq': 'one'}}, lambda row: _has(row, 'one')),
    'ne': LimitKind(lambda _: {'tenant': {'$ne': 1}}, lambda row: not _has(row, 1)),
    'in': LimitKind(lambda _: {'tenant': {'$in': [2, 'one']}}, lambda row: _has(row, 2, 'one')),
    'nin': LimitKind(lambda _: {'tenant': {'$nin': [2]}}, lambda row: not _has(row, 2)),
    'in nothing': LimitKind(lambda _: {'tenant': {'$in': []}}, lambda row: False),
    'none': LimitKind(lambda _: {'tenant': None}, lambda row: row['tenant'] is None),
    'a list': LimitKind(lambda _: {'tenant': [1, 2]}, lambda row: row['tenant'] == [1, 2]),
    'a missing field': LimitKind(lambda _: {'tenant': {'$exists': False}}, lambda row: row['tenant'] is None),
    'a type': LimitKind(lambda _: {'tenant': {'$type': 'string'}}, lambda row: _has(row, 'one')),
    'an owner': LimitKind(lambda _: {'owner': 1}, lambda row: row['owner'] == 1),
    'a level': LimitKind(lambda _: {'level': {'$gte': 2, '$lt': 5}}, lambda row: 2 <= row['level'] < 5),
    'two fields': LimitKind(lambda _: {'owner': 2, 'level': {'$lt': 4}}, lambda row: row['owner'] == 2 and row['level'] < 4),
    'and': LimitKind(lambda _: {'$and': [{'owner': {'$gt': 1}}, {'level': {'$gt': 1}}]},
                     lambda row: row['owner'] > 1 and row['level'] > 1),
    'or': LimitKind(lambda _: {'$or': [{'tenant': 1}, {'owner': 3}]}, lambda row: _has(row, 1) or row['owner'] == 3),
    'nor': LimitKind(lambda _: {'$nor': [{'tenant': 1}, {'level': 0}]}, lambda row: not _has(row, 1) and row['level'] > 0),
    'not': LimitKind(lambda _: {'tenant': {'$not': {'$eq': 1}}}, lambda row: not _has(row, 1)),
    'a dotted path': LimitKind(lambda _: {'org.team': 'north'}, lambda row: row['org']['team'] == 'north'),
    'a path in a list': LimitKind(lambda _: {'readers.user': 2}, lambda row: _reads(row, 2)),
    'one of a list': LimitKind(lambda _: {'readers': {'$elemMatch': {'user': 1, 'level': 2}}}, lambda row: _reads(row, 1, 2)),
    'a size': LimitKind(lambda _: {'readers': {'$size': 1}}, lambda row: len(row['readers']) == 1),
    'an expression': LimitKind(lambda _: {'$expr': {'$gt': ['$level', '$owner']}}, lambda row: row['level'] > row['owner']),
    'a regex': LimitKind(lambda _: {'org.team': {'$regex': '^NOR', '$options': 'i'}}, lambda row: row['org']['team'] == 'north'),
    'a compiled regex': LimitKind(lambda _: {'org.team': re.compile('^s')}, lambda row: row['org']['team'] == 'south'),
    'a bson regex': LimitKind(lambda _: {'tenant': Regex('^one$')}, lambda row: _has(row, 'one')),
    'a schema': LimitKind(lambda _: {'$jsonSchema': {'properties': {'owner': {'enum': [1, 2]}}}}, lambda row: row['owner'] < 3),
    'a remainder': LimitKind(lambda _: {'level': {'$mod': [2, 1]}}, lambda row: row['level'] % 2 == 1),
    'a filtered column': LimitKind(lambda _: {'n': 7}, lambda row: row['n'] == 7),
    'an ordered mapping': LimitKind(lambda _: OrderedDict(owner=3), lambda row: row['owner'] == 3),
    'a chain of mappings': LimitKind(lambda _: ChainMap[str, Any]({'owner': 1}, {'owner': 2, 'level': {'$lt': 3}}),
                                     lambda row: row['owner'] == 1 and row['level'] < 3),
    'a read-only mapping': LimitKind(lambda _: MappingProxyType({'owner': MappingProxyType({'$ne': 3})}),
                                     lambda row: row['owner'] != 3),
}  # fmt: skip
MONGODB_JOINS: dict[str, Callable[..., Any]] = {
    'and': lambda one, other: {'$and': [one, other]},
    'or': lambda one, other: {'$or': [one, other]},
    'not': lambda one: {'$nor': [one]},
}
#: All documents, and those of each user
OWN_COLLECTIONS = ['dtb_test_limits', 'dtb_test_limits_one', 'dtb_test_limits_two']


class MongoStore(Store):
    """The store of the three collections: its clients are the databases."""

    def dropped(self) -> None:
        for name in OWN_COLLECTIONS:
            self.client.drop_collection(name)

    def load(self, rows: list[Row], views: list[list[Row]]) -> None:
        for name, held in zip(OWN_COLLECTIONS, (rows, *views), strict=True):
            self.client[name].delete_many({})
            if held:
                self.client[name].insert_many([_stored(row) for row in held])

    def table(self, given: Case, user: int | None, options: dict[str, Any]) -> MongoTable:
        columns = given.asked.columns(lambda name: name)
        return MongoTable(
            OWN_COLLECTIONS[0 if user is None else 1 + user],
            [replace(column, type=None) if column.type == 'string' else column for column in columns],
            unique_key='id',
            max_filtered_count=given.asked.bound,
            searchbuilder_options=True,
            **options,
        )


def _stored(row: Row) -> dict[str, Any]:
    """``row`` as the collection holds it: a NULL cell is a field the document does not hold."""
    return {name: stored(value) for name, value in row.items() if value is not None}


@pytest.fixture(scope='module')
def mongodb() -> Iterator[Store]:
    async def opened() -> AsyncMongoClient[dict[str, Any]]:
        return AsyncMongoClient(MONGODB_URL)

    client: MongoClient[dict[str, Any]] = MongoClient(MONGODB_URL)
    with asyncio.Runner() as runner:
        async_client = runner.run(opened())
        store = MongoStore(client[MONGODB_DATABASE], async_client[MONGODB_DATABASE], runner, MONGODB, MONGODB_JOINS)
        store.dropped()
        yield store
        store.dropped()
        runner.run(async_client.close())
    client.close()


@mongodb_live()
def test_a_limited_collection_answers_as_one_of_the_allowed_documents_alone(mongodb: Store):
    """PRD-F31, PRD-C15, PRD-C19 on MongoDB: the invariant of the module's docstring for searches, SearchBuilder trees,
    panes, ColumnControl, ranked lists, a bound of the count, orders and pages, through `fetch_sync`, `fetch` and caches
    two users share. Catches a limit left out of a count or a list, one user's entry of a cache shown to another, and a
    limit that is still the app's own object when the request reads it."""
    reached = Reached()

    @server_examples(EXAMPLES)
    @given(limited(MONGODB))
    @pinned(each_kind(MONGODB))
    def holds(case: Case) -> None:
        check(mongodb, case, reached)

    holds()
    assert reached.lacks(reachable(MONGODB, {'in nothing'})) == []
    assert reached.lacks(['answered with rows left out'], least=100) == []


# -- OpenSearch and Elasticsearch ---


def _bool(**clauses: Any) -> dict[str, Any]:
    return {'bool': clauses}


_TENANT_1 = {'term': {'tenant': '1'}}
_OWNER_3 = {'term': {'owner': 3}}
_NORTH = {'term': {'org.team': 'north'}}


def _in_script(row: Row) -> bool:
    return row['level'] > 2


#: What reads as a limit and is none to the engine: `SchemaError`, wherever it stands. The predicate is what it reads as
NO_LIMIT: Kinds = {
    'one of nothing': LimitKind(lambda _: _bool(should=[]), lambda row: False),
    'one of nothing beside a must_not': LimitKind(lambda _: _bool(should=[], must_not=[_NORTH]), lambda row: False),
    'at least one of nothing': LimitKind(
        lambda _: _bool(should=[], minimum_should_match=1, filter=[_NORTH]), lambda row: False),
    'a should that scores': LimitKind(
        lambda _: _bool(filter=[_NORTH], should=[_OWNER_3]), lambda row: _north(row) and row['owner'] == 3),
    'none for a bound': LimitKind(lambda _: {'range': {'level': {'lte': None}}}, lambda row: False),
    'none for clauses': LimitKind(lambda _: _bool(filter=None), lambda row: False),
    'a wrapper': LimitKind(
        lambda _: {'wrapper': {'query': 'eyJ0ZXJtIjp7Im93bmVyIjozfX0='}}, lambda row: row['owner'] == 3),
}  # fmt: skip


def _north(row: Row) -> bool:
    return row['org']['team'] == 'north'


SEARCH: Kinds = {
    'a term': LimitKind(lambda _: {'term': {'tenant': 'one'}}, lambda row: _has(row, 'one')),
    'a term of a list': LimitKind(lambda _: {'term': {'tenant': {'value': '1'}}}, lambda row: _has(row, 1)),
    'terms': LimitKind(lambda _: {'terms': {'tenant': ['2', 'one']}}, lambda row: _has(row, 2, 'one')),
    'terms of nothing': LimitKind(lambda _: {'terms': {'tenant': []}}, lambda row: False),
    'an owner': LimitKind(lambda _: {'term': {'owner': 1}}, lambda row: row['owner'] == 1),
    'a level': LimitKind(lambda _: {'range': {'level': {'gte': 2, 'lt': 5}}}, lambda row: 2 <= row['level'] < 5),
    'a missing field': LimitKind(lambda _: _bool(must_not=[{'exists': {'field': 'tenant'}}]), lambda row: row['tenant'] is None),
    'a filter': LimitKind(lambda _: _bool(filter=[_NORTH, _TENANT_1]), lambda row: _north(row) and _has(row, 1)),
    'a must of one': LimitKind(lambda _: _bool(must=_NORTH, must_not=[]), _north),
    'a must_not': LimitKind(lambda _: _bool(must_not=[_TENANT_1, _OWNER_3]), lambda row: not _has(row, 1) and row['owner'] < 3),
    'a should': LimitKind(lambda _: _bool(should=[_TENANT_1, _OWNER_3]), lambda row: _has(row, 1) or row['owner'] == 3),
    'a should beside a must_not': LimitKind(
        lambda _: _bool(should=[_TENANT_1, _OWNER_3], must_not=[_NORTH]),
        lambda row: (_has(row, 1) or row['owner'] == 3) and not _north(row)),
    'a should that must match': LimitKind(
        lambda _: _bool(filter=[_NORTH], should=[_TENANT_1, _OWNER_3], minimum_should_match=1),
        lambda row: _north(row) and (_has(row, 1) or row['owner'] == 3)),
    'a constant score': LimitKind(lambda _: {'constant_score': {'filter': _NORTH}}, _north),
    'the best of two': LimitKind(lambda _: {'dis_max': {'queries': [_NORTH, _OWNER_3]}}, lambda row: _north(row) or row['owner'] == 3),
    'nested': LimitKind(
        lambda _: {'nested': {'path': 'readers', 'query': _bool(filter=[{'term': {'readers.user': 1}},
                                                                       {'range': {'readers.level': {'gte': 2}}}])}},
        lambda row: _reads(row, 1, 2, 3)),
    'a query string': LimitKind(lambda _: {'query_string': {'query': 'south OR one', 'fields': ['org.team', 'tenant']}},
                                lambda row: not _north(row) or _has(row, 'one')),
    'a match': LimitKind(lambda _: {'match': {'org.team': 'south'}}, lambda row: not _north(row)),
    'a prefix': LimitKind(lambda _: {'prefix': {'org.team': 'no'}}, _north),
    'a wildcard': LimitKind(lambda _: {'wildcard': {'tenant': {'value': 'o*'}}}, lambda row: _has(row, 'one')),
    'ids': LimitKind(lambda _: {'ids': {'values': [str(key) for key in range(1, 15)]}}, lambda row: row['id'] < 15),
    'a script': LimitKind(
        lambda _: {'script': {'script': {'source': "doc['level'].size() > 0 && doc['level'].value > params.least", 'params': {'least': 2}}}},
        _in_script),
    'a filtered column': LimitKind(lambda _: {'term': {'n': 7}}, lambda row: row['n'] == 7),
    'everything': LimitKind(lambda _: {'match_all': {}}, lambda row: True),
    'a read-only mapping': LimitKind(lambda _: MappingProxyType({'term': MappingProxyType({'owner': 2})}),
                                     lambda row: row['owner'] == 2),
}  # fmt: skip
SEARCH_JOINS: dict[str, Callable[..., Any]] = {
    'and': lambda one, other: _bool(filter=[one, other]),
    'or': lambda one, other: _bool(should=[one, other], minimum_should_match=1),
    'not': lambda one: _bool(must_not=[one]),
}
OWN_INDICES = ['dtb-test-docs-limits', 'dtb-test-docs-limits-one', 'dtb-test-docs-limits-two']
_VECTOR: dict[str, Any] = (
    {'type': 'dense_vector', 'dims': 3, 'similarity': 'l2_norm', 'index': True, 'index_options': {'type': 'hnsw'}}
    if ELASTIC
    else {
        'type': 'knn_vector',
        'dimension': 3,
        'method': {'name': 'hnsw', 'engine': 'lucene', 'space_type': 'l2'},
    }
)
MAPPING: dict[str, Any] = {
    'id': {'type': 'long'},
    's': {'type': 'keyword'},
    't': {'type': 'keyword'},
    'n': {'type': 'long'},
    'd': {'type': 'date', 'format': 'strict_date'},
    'b': {'type': 'boolean'},
    'm': {'type': 'double'},
    'tenant': {'type': 'keyword'},
    'owner': {'type': 'integer'},
    'level': {'type': 'integer'},
    'org': {'properties': {'team': {'type': 'keyword'}}},
    'readers': {'type': 'nested', 'properties': {'user': {'type': 'integer'}, 'level': {'type': 'integer'}}},
    'vector': _VECTOR,
    'parts': {'type': 'nested', 'properties': {'word': {'type': 'keyword'}, 'vector': _VECTOR}},
}


def _document(row: Row) -> dict[str, Any]:
    """``row`` as the index holds it: a NULL cell is a field the document does not hold."""
    cells = {name: _cell(value) for name, value in row.items() if value is not None}
    return {**cells, 'tenant': [str(each) for each in _tenants(row) if each is not None]}


def _cell(value: Any) -> Any:
    if isinstance(value, date):
        return value.isoformat()
    return float(value) if isinstance(value, Decimal) else value


@dataclass
class SearchStore(Store):
    """The store of the three indices, and the keys each holds."""

    held: dict[str, set[int]] = field(default_factory=lambda: {name: set() for name in OWN_INDICES})

    def created(self) -> None:
        settings = {'number_of_replicas': 0, **({} if ELASTIC else {'index.knn': True})}
        for name in self.held:
            self.client.indices.create(index=name, body={'mappings': {'properties': MAPPING}, 'settings': settings})

    def dropped(self) -> None:
        for name in self.held:
            if self.client.indices.exists(index=name):
                self.client.indices.delete(index=name)

    def load(self, rows: list[Row], views: list[list[Row]]) -> None:
        shown = zip(self.held, (rows, *views), strict=True)
        actions = [action for name, held in shown for action in self._replacing(name, held)]
        if actions and isinstance(self.client, Elasticsearch):  # which takes the actions as `operations`
            answer: Any = self.client.bulk(operations=actions, refresh=True)
            assert not answer['errors'], answer
        elif actions:
            answer = self.client.bulk(body=actions, params={'refresh': 'true'})
            assert not answer['errors'], answer

    def _replacing(self, name: str, rows: list[Row]) -> Iterator[dict[str, Any]]:
        keys = {row['id'] for row in rows}
        yield from ({'delete': {'_index': name, '_id': str(key)}} for key in self.held[name] - keys)
        for row in rows:
            yield from ({'index': {'_index': name, '_id': str(row['id'])}}, _document(row))
        self.held[name] = keys

    def table(self, given: Case, user: int | None, options: dict[str, Any]) -> SearchTable:
        return SearchTable(
            OWN_INDICES[0 if user is None else 1 + user],
            [_index_column(*declared) for declared in given.asked.declared],
            unique_key='id',
            searchbuilder_options=True,
            **_by_meaning(given.search),
            **options,
        )


@pytest.fixture(scope='module')
def search() -> Iterator[Store]:
    async def opened() -> Any:
        return async_search_client()

    client = search_client()
    with asyncio.Runner() as runner:
        async_client = runner.run(opened())
        version = tuple(map(int, client.info()['version']['number'].split('.')[:2]))
        store = SearchStore(client, async_client, runner, {**SEARCH, **NO_LIMIT}, SEARCH_JOINS, frozenset(NO_LIMIT))
        store.loses_neighbours = not ELASTIC and version < (3, 5)
        store.dropped()
        store.created()
        yield store
        store.dropped()
        runner.run(async_client.close())
    client.close()


def _index_column(name: str, kind: str, searchable: bool, orderable: bool) -> Column:
    """A column as an adopter of the mapping writes it: a `text=` or `number=` only where something reads it."""
    listed = searchable and name in PANES
    flags: dict[str, Any] = {'searchable': searchable, 'orderable': orderable, 'options': listed}
    if kind == 'string':
        return IndexColumn(name, text='keyword' if searchable or orderable else None, **flags)
    if kind in ('number', 'decimal'):
        number = 'double' if kind == 'decimal' else 'long'
        return IndexColumn(name, type='number', number=number if searchable or name == 'id' else None, **flags)
    return Column(name, type='date' if kind == 'date' else 'boolean', **flags)


def _by_meaning(search: tuple[str, list[int]] | None) -> dict[str, Any]:
    if search is None:
        return {}
    options: dict[str, Any] = {'distance': 'l2', 'top_k': 4, 'distance_column': 'distance'}
    if search[0] == 'vector':
        return {'vector_search': VectorSearch('vector', 3, **options)}
    parts = NestedVectors('parts', columns=[Column('part', field='parts.word')])
    return {'vector_search': VectorSearch('parts.vector', 3, **options), 'nested_vectors': parts}


@opensearch_live()
def test_a_limited_index_answers_as_one_of_the_allowed_documents_alone(search: Store):
    """PRD-F31, PRD-C15, PRD-C19, PRD-D25 on OpenSearch and Elasticsearch: the same, with a query vector over the
    documents' own vectors or their parts' now and then. Catches what the MongoDB one does, and a query that reads as a
    limit and limits nothing passed on to the engine, which `SchemaError` answers instead."""
    reached, kinds = Reached(), {**SEARCH, **NO_LIMIT}

    @server_examples(SEARCH_EXAMPLES)
    @given(limited(SEARCH, searches=True))
    @pinned([*each_kind(kinds), *_near_cases()])
    def holds(case: Case) -> None:
        check(search, case, reached)

    holds()
    wanted = [*reachable(kinds, {'terms of nothing'}, NO_LIMIT), 'search: vector', 'search: parts']
    assert reached.lacks(wanted) == []
    assert reached.lacks(['answered with rows left out'], least=100) == []


def _near_cases() -> list[Case]:
    return [Case(UNFILTERED, SEEDS, None, ('an owner', 'a level'), (kind, [1, 0, 0])) for kind in ('vector', 'parts')]
