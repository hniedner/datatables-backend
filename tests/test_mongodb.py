"""The MongoDB backend (PRD-M1): the calls it makes on the database, and the rows it builds from the documents given.

A recording database stands in for the server and answers each `find` with the documents it was given, each
`count_documents` with a number it computes and each `aggregate` with the groups a test gives it, keeping the options
the `aggregate` was sent with. It evaluates no filter: an emulator would repeat the code's own
assumptions, so these tests pin what is sent; whether MongoDB reads the documents as intended is what the measurements
named in v1.2.0's `spec/api.md` (SPEC-M1.4, SPEC-M1.5) and the later live tests are for.
"""

from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from decimal import FloatOperation
from decimal import Inexact
from decimal import localcontext
import json
import logging
from pathlib import Path
import re
import subprocess
import sys
from typing import Any
import uuid

from bson import DEFAULT_CODEC_OPTIONS
from bson import Binary
from bson import Code
from bson import CodecOptions
from bson import DBRef
from bson import Decimal128
from bson import MinKey
from bson import ObjectId
from bson import Regex
from bson import Timestamp
from bson.binary import UuidRepresentation
from bson.codec_options import TypeDecoder
from bson.codec_options import TypeRegistry
from bson.datetime_ms import DatetimeMS
from bson.int64 import Int64
from bson.son import SON
from hypothesis import given
from hypothesis import strategies as st
import pytest

from datatables_backend import Column
from datatables_backend import DTParams
from datatables_backend import DTResponse
from datatables_backend import OptionsCache
from datatables_backend import RowHooks
from datatables_backend import SchemaError
from datatables_backend import TotalCache
from datatables_backend import cache
from datatables_backend import parse_request
from datatables_backend.mongodb import MongoTable

from .conftest import Store
from .conftest import Wrapped
from .conftest import WrappedModel
from .conftest import columncontrol_list
from .conftest import criterion
from .conftest import many
from .conftest import ranking
from .conftest import refusal
from .conftest import request

COLUMNS = [
    Column('name'),
    Column('city', field='address.city'),
    Column('age', type='number'),
    Column('born', type='date'),
    Column('active', type='boolean'),
    Column('code', fold_case=False),
    Column('secret', search_value=str.upper),
]
NAMES = tuple(column.name for column in COLUMNS)
table = MongoTable('people', COLUMNS)


def rx(word: str, fold: str = 'i') -> dict[str, Any]:
    return {'$regex': re.escape(word), '$options': fold}


def folded(pattern: str) -> Regex[str]:
    return Regex(pattern, 'i')


def no_search_counter(query: Mapping[str, Any]) -> int:
    """A count of the whole collection, or 3 for a filter that searches."""
    return 3 if '$regex' in repr(query) else 40


def no_groups(_: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return []


class Calls:
    """What the table asked of the database, in order, and the answers it was given."""

    def __init__(
        self,
        name: str,
        documents: Sequence[Mapping[str, Any]],
        counter: Callable[[Mapping[str, Any]], int],
        groups: Callable[[list[dict[str, Any]]], list[dict[str, Any]]],
    ) -> None:
        self.name = name
        self.documents = list(documents)
        self.counter = counter
        self.groups = groups
        self.collections: list[str] = []
        self.calls: list[tuple[str, Any]] = []
        self.aggregate_options: list[dict[str, Any]] = []  # the keyword options of each `aggregate`, in order
        self.count_options: list[dict[str, Any]] = []  # the keyword options of each `count_documents`, in order

    @property
    def finds(self) -> list[dict[str, Any]]:
        return [value for kind, value in self.calls if kind == 'find']

    @property
    def counts(self) -> list[Mapping[str, Any]]:
        return [value for kind, value in self.calls if kind == 'count']

    @property
    def aggregates(self) -> list[list[dict[str, Any]]]:
        return [value for kind, value in self.calls if kind == 'aggregate']

    def limits_counts(self) -> list[Mapping[str, Any]]:
        """The counts that carry no search: the ones of `recordsTotal`."""
        return [query for query in self.counts if '$regex' not in repr(query)]


class Collection:
    def __init__(self, calls: Calls) -> None:
        self.calls = calls

    def find(self, **keywords: Any) -> Any:
        assert set(keywords) == {'filter', 'projection', 'sort', 'skip', 'limit'}
        self.calls.calls.append(('find', keywords))
        return self.cursor()

    def cursor(self) -> Any:
        return iter(self.calls.documents)

    def count(self, query: Mapping[str, Any], options: dict[str, Any]) -> int:
        """The counter's number, at most the ``limit`` the count was sent with, as MongoDB answers it (0 is none)."""
        self.calls.calls.append(('count', query))
        self.calls.count_options.append(options)
        counted, limit = self.calls.counter(query), options.get('limit')
        return min(counted, limit) if limit else counted

    def count_documents(self, query: Mapping[str, Any], **options: Any) -> int:
        return self.count(query, options)

    def aggregate(self, pipeline: list[dict[str, Any]], **options: Any) -> Any:
        self.calls.calls.append(('aggregate', pipeline))
        self.calls.aggregate_options.append(options)
        return iter(self.calls.groups(pipeline))


class AsyncCursor:
    def __init__(self, documents: Sequence[Mapping[str, Any]]) -> None:
        self.documents = list(documents)

    async def to_list(self, length: int | None = None) -> list[Mapping[str, Any]]:
        assert length is None
        return self.documents


class AsyncCollection(Collection):
    """`find` is a plain call that returns a cursor, as PyMongo's is: awaiting it would fail."""

    def cursor(self) -> Any:
        return AsyncCursor(self.calls.documents)

    async def count_documents(self, query: Mapping[str, Any], **options: Any) -> int:  # type: ignore[override]
        return self.count(query, options)

    async def aggregate(self, pipeline: list[dict[str, Any]], **options: Any) -> Any:  # type: ignore[override]
        """PyMongo 4.13+: awaiting `aggregate` gives the cursor, whose `to_list` is awaited again."""
        self.calls.calls.append(('aggregate', pipeline))
        self.calls.aggregate_options.append(options)
        return AsyncCursor(self.calls.groups(pipeline))


class Database(Calls):
    collection_type = Collection

    def __init__(
        self,
        documents: Sequence[Mapping[str, Any]] = (),
        *,
        name: str = 'dtb',
        counter: Callable[[Mapping[str, Any]], int] = no_search_counter,
        groups: Callable[[list[dict[str, Any]]], list[dict[str, Any]]] = no_groups,
        codec_options: CodecOptions[Any] = DEFAULT_CODEC_OPTIONS,
    ) -> None:
        super().__init__(name, documents, counter, groups)
        self.codec_options = codec_options  # PyMongo's own attribute: how the client encodes a value

    def __getitem__(self, collection: str) -> Collection:
        self.collections.append(collection)
        return self.collection_type(self)


class AsyncDatabase(Database):
    collection_type = AsyncCollection


def database(mode: str, *documents: Mapping[str, Any], **keywords: Any) -> Database:
    return (AsyncDatabase if mode == 'async' else Database)(documents, **keywords)


async def fetch(
    mongo: MongoTable,
    params: DTParams,
    db: Database,
    scope: Mapping[str, Any] | None = None,
    cache_namespace: str | None = 'app',
    **extra: Any,
) -> DTResponse:
    """``mongo``'s answer through `fetch` on an `AsyncDatabase`, else `fetch_sync`; ``extra`` holds the keywords of a
    ranked list (`ranking`)."""
    if isinstance(db, AsyncDatabase):
        return await mongo.fetch(params, db, scope=scope, cache_namespace=cache_namespace, **extra)  # type: ignore[arg-type]
    return mongo.fetch_sync(params, db, scope=scope, cache_namespace=cache_namespace, **extra)  # type: ignore[arg-type]


def squashed(clause: Any) -> Any:
    """A `$and` or `$or` of one item is the item, at every depth."""
    if isinstance(clause, list):
        return [squashed(item) for item in clause]
    if not isinstance(clause, dict):
        return clause
    for key in ('$and', '$or'):
        if set(clause) == {key} and len(clause[key]) == 1:
            return squashed(clause[key][0])
    return {key: squashed(value) for key, value in clause.items()}


def flat(clause: Any) -> list[Any]:
    """The items of a `$and`, nested ones too: `$and` is associative."""
    if isinstance(clause, dict) and set(clause) == {'$and'}:
        return [part for item in clause['$and'] for part in flat(item)]
    return [squashed(clause)]


def clauses(db: Database) -> list[Any]:
    """The clauses of the last find, below the top `$and`. The plan decides how it groups words, and the documents that
    matter are the ones inside, so a nested `$and` is read flat and a `$and` or `$or` of one as its item."""
    [*_, last] = db.finds
    assert set(last['filter']) == {'$and'}, last['filter']
    return flat(last['filter'])


MODES = pytest.mark.parametrize('mode', ['sync', 'async'])


# -- the base request ---


@MODES
async def test_the_base_request_is_one_find_and_one_count(mode: str):
    """SPEC-M1.1: the collection of the table's name is read with the empty filter, the declared fields (a field inside
    another projected one is not named again, `_id` is left out), the unique key as the sort, and `start` and `length`
    as `skip` and `limit`; one count answers both totals. Catches a find that names the wrong keyword or collection, an
    `_id` that leaks into the row, and a second count for an unfiltered request."""
    db = database(mode, {'name': 'Ann', 'address': {'city': 'Oslo'}}, counter=lambda _: 7)
    nested = MongoTable('people', [Column('name'), Column('address'), Column('city', field='address.city')])
    response = await fetch(nested, request('name', 'address', 'city', start=5, length=5), db)
    assert set(db.collections) == {'people'}
    assert db.counts == [{}]
    assert db.finds == [
        {
            'filter': {},
            'projection': {'name': 1, 'address': 1, '_id': 0},
            'sort': [('_id', 1)],
            'skip': 5,
            'limit': 5,
        }
    ]
    assert (response.recordsTotal, response.recordsFiltered) == (7, 7)


@pytest.mark.parametrize(
    ('body', 'calls'),
    [({}, ['count', 'find']), ({'search': {'value': 'ann'}}, ['count', 'count', 'find'])],
    ids=['plain', 'filtered'],
)
@MODES
async def test_an_ordinary_request_sends_todays_calls_and_no_more(mode: str, body: dict[str, Any], calls: list[str]):
    """Every call a request makes on the database, through either fetch, in any order: one count answers both totals
    (PRD-C8), a search adds the filtered count; a call of another kind fails on the collection, which has none.
    Catches a rework that adds a round trip, such as an `aggregate` on a request that lists nothing, which the base
    request's test above passes, as it reads the finds and the counts alone."""
    db = database(mode, {'name': 'Ann'})
    response = await fetch(table, request(*NAMES, **body), db)
    assert response.error is None, response.error
    assert sorted(kind for kind, _ in db.calls) == calls


@MODES
async def test_a_column_that_reads_the_id_keeps_it_in_the_projection(mode: str):
    """SPEC-M1.1: `_id` is excluded unless a column's field is `_id` or inside it; catches an `_id: 0` that hides a
    column the adopter declared."""
    db = database(mode)
    for field in ('_id', '_id.part'):
        await fetch(MongoTable('people', [Column('key', field=field)]), request('key'), db)
        assert db.finds[-1]['projection'] == {field: 1}


# -- the page and the sort ---


@MODES
async def test_the_sort_is_the_request_then_the_unique_key_in_the_first_direction(mode: str):
    """SPEC-M1.8: the request's order in its fields, then `_id` in the direction of the first applied entry; a declared
    `unique_key` replaces `_id` by its field. Catches a tie-breaker missing (pages that repeat or lose rows), one in the
    wrong direction, and a key named instead of its field."""
    db = database(mode)
    order = [{'column': 0, 'dir': 'desc'}, {'column': 1, 'dir': 'asc'}]
    await fetch(table, request(*NAMES, order=order), db)
    assert db.finds[-1]['sort'] == [('name', -1), ('address.city', 1), ('_id', -1)]
    keyed = MongoTable('people', [Column('name'), Column('sku', field='stock.sku')], unique_key='sku')
    await fetch(keyed, request('name', 'sku', order=[{'column': 0, 'dir': 'desc'}]), db)
    assert db.finds[-1]['sort'] == [('name', -1), ('stock.sku', -1)]


@MODES
async def test_a_field_is_sorted_once_by_its_first_entry(mode: str):
    """SPEC-M1.8: the key, and a second column on one field, are not named again once the order names their field:
    PyMongo keeps the last pair of a field, so a repeated `_id` would undo the direction the client asked for. Catches
    a column on `_id` sorted the key's way, and a key of several columns cut to its first."""
    db = database(mode)
    ids = MongoTable('people', [Column('name'), Column('id', field='_id')])
    await fetch(ids, request('name', 'id', order=[{'column': 0, 'dir': 'asc'}, {'column': 1, 'dir': 'desc'}]), db)
    assert db.finds[-1]['sort'] == [('name', 1), ('_id', -1)]
    pair = MongoTable('people', [Column('name'), Column('a'), Column('b')], unique_key=('a', 'b'))
    await fetch(pair, request('name', 'a', 'b', order=[{'column': 1, 'dir': 'desc'}]), db)
    assert db.finds[-1]['sort'] == [('a', -1), ('b', -1)]


@MODES
async def test_an_order_by_more_fields_than_mongodb_sorts_by_is_refused_before_any_call(mode: str):
    """PRD-C17: MongoDB sorts by at most 32 fields, the unique key among them. An order by 31 columns, or by 32 of which
    one is the key, is sent; one more is the user's mistake, where the server's own error failed the request, and the message says how
    many columns to sort by at most."""
    names = [f'c{place}' for place in range(32)]
    mongo = MongoTable('people', [Column('id', field='_id'), *map(Column, names)])

    async def ordered(*by: str) -> tuple[object, int]:
        db = database(mode)
        order = [{'column': ['id', *names].index(name), 'dir': 'asc'} for name in by]
        response = await fetch(mongo, request('id', *names, order=order), db)
        if response.error:
            assert 'at most 31. Sort' in response.error
        return response.errorCode, len(db.finds[-1]['sort']) if db.calls else 0

    assert await ordered(*names[:31]) == (None, 32)
    assert await ordered('id', *names[:31]) == (None, 32)
    assert await ordered(*names) == ('request_too_large', 0)
    assert await ordered('id', *names) == ('request_too_large', 0)


def test_the_refusal_of_a_long_order_counts_each_field_of_the_unique_key():
    """PRD-C17: catches an order by 31 columns refused with "at most 31", as a key of two fields takes two places."""
    names = [f'c{place}' for place in range(31)]
    mongo = MongoTable('people', [Column('a'), Column('b'), *map(Column, names)], unique_key=('a', 'b'))
    order = [{'column': place, 'dir': 'asc'} for place in range(2, 33)]
    db: Any = database('sync')
    response = mongo.fetch_sync(request('a', 'b', *names, order=order), db)
    assert response.error is not None and 'at most 30. Sort' in response.error


@MODES
async def test_all_rows_beyond_the_maximum_are_refused_with_the_counts_and_no_find(mode: str):
    """SPEC-M1.8: more rows than the request's maximum are refused with `page_out_of_range` and the real counts, before
    any `find`. Catches all rows read without a bound."""
    db = database(mode, counter=lambda _: 7)
    params = parse_request({'draw': 1, 'start': 0, 'length': -1, 'columns': [{'data': 'name'}]}, max_length=5)
    response = await fetch(MongoTable('people', [Column('name')]), params, db)
    assert (response.errorCode, response.recordsTotal, response.recordsFiltered) == ('page_out_of_range', 7, 7)
    assert db.finds == []


@MODES
async def test_a_mistake_is_answered_before_any_call(mode: str):
    """SPEC-M1.1: a request the plan refuses (here a regex search) is answered with its code and sends nothing."""
    db = database(mode)
    response = await fetch(table, request(*NAMES, search={'value': 'a.*', 'regex': True}), db)
    assert response.errorCode is not None
    assert db.calls == []


@MODES
async def test_all_rows_read_what_is_left_after_start_and_never_limit_minus_one(mode: str):
    """SPEC-M1.8: `length` -1 counts first, then reads `filtered - start` rows from `start`: MongoDB takes a negative
    limit as a single batch and 0 as no limit. Catches the request's -1 passed on, and a limit that is not the rest."""
    db = database(mode, counter=lambda _: 8)
    await fetch(table, request(*NAMES, start=3, length=-1), db)
    assert [kind for kind, _ in db.calls] == ['count', 'find']
    assert (db.finds[0]['skip'], db.finds[0]['limit']) == (3, 5)


@pytest.mark.parametrize('start', [7, 9], ids=['at the end', 'past the end'])
@MODES
async def test_a_start_at_the_end_is_the_empty_page_with_no_find(mode: str, start: int):
    """SPEC-M1.8: with `start` at or past the filtered count the page is empty and the server is not asked for rows.
    Catches a `find` with a limit of 0 or a negative one."""
    db = database(mode, {'name': 'x'}, counter=lambda _: 7)
    response = await fetch(table, request(*NAMES, start=start, length=-1), db)
    assert db.finds == []
    assert (response.data, response.recordsFiltered, response.error) == ([], 7, None)


# -- limits, counts and the total cache ---


@MODES
async def test_base_filter_scope_and_search_are_joined_and_only_the_limits_make_the_total(mode: str):
    """SPEC-M1.2: base filter, then scope, then the plan's filters, in one `$and` also for one clause; `recordsTotal`
    counts the limits alone and `recordsFiltered` the whole filter. Catches a scope left out of the count (a total that
    shows another tenant's rows) and a total that counts the search."""
    base, scope = {'tenant': 'a'}, {'team': {'$in': [1, 2]}}
    limited = MongoTable('people', COLUMNS, base_filter=base)
    db = database(mode)
    response = await fetch(limited, request(*NAMES, column_search={'name': {'value': 'ann'}}), db, scope)
    assert db.finds[0]['filter'] == {'$and': [base, scope, {'name': rx('ann')}]}
    assert db.limits_counts() == [{'$and': [base, scope]}]
    assert (response.recordsTotal, response.recordsFiltered) == (40, 3)


@MODES
async def test_no_limits_and_no_search_leave_the_filter_empty(mode: str):
    """SPEC-M1.2: a request with neither adds nothing: `{}`, not `{'$and': []}`, which MongoDB refuses."""
    db = database(mode)
    await fetch(table, request(*NAMES), db, None)
    assert db.finds[0]['filter'] == {}


@MODES
async def test_a_total_cache_is_shared_only_by_the_same_limits(mode: str):
    """SPEC-M1.2: a second filtered request of the same table, database name, collection and scope reads the total from
    the cache; another scope, collection or database name counts its own. Catches a key that leaves one of them out
    (the total of one tenant shown for another) and a cache that is never read."""
    cache = TotalCache(60)
    mine = MongoTable('people', COLUMNS, total_cache=cache)
    others = MongoTable('pets', COLUMNS, total_cache=cache)
    params = request(*NAMES, column_search={'name': {'value': 'ann'}})
    db = database(mode)
    answers = [await fetch(mine, params, db, {'t': 1}) for _ in range(2)]
    assert [answer.recordsTotal for answer in answers] == [40, 40]
    assert len(db.limits_counts()) == 1
    await fetch(mine, params, db, {'t': 2})
    await fetch(others, params, db, {'t': 1})
    assert len(db.limits_counts()) == 3
    other = database(mode, name='other')
    await fetch(mine, params, other, {'t': 1})
    assert len(other.limits_counts()) == 1


class Client:
    """A stand-in for the client PyMongo's databases name (`Database.client`)."""


# whose classes alone a cache serves (`sends_as_written`)
for stands_in in (Calls, Database, AsyncDatabase, Client):
    stands_in.__module__ = 'pymongo.stand_in'


@MODES
async def test_two_handles_of_one_client_share_a_total(mode: str):
    """SPEC-M1.2, PRD-C15: PyMongo gives a new database object each time an app names one (`client['dtb']`), so a view that
    does so per request passes another object with the same client: its second filtered request reads the first one's
    total. Catches a key of the database object, under which no request would ever find a total."""
    cached = MongoTable('people', COLUMNS, total_cache=TotalCache(60))
    client = Client()
    handles = [database(mode), database(mode)]
    for db in handles:
        db.client = client  # type: ignore[attr-defined]
        await fetch(cached, request(*NAMES, column_search={'name': {'value': 'ann'}}), db)
    assert [len(db.limits_counts()) for db in handles] == [1, 0]


@MODES
@pytest.mark.parametrize('around', ['a subclass', 'a wrapper'])
async def test_a_database_inside_a_class_of_the_apps_shares_no_cache_entry(
    mode: str, around: str, caplog: pytest.LogCaptureFixture
):
    """PRD-C15: a class of the app's around the database adds the user's tenant to each query, after the key was made.
    Catches one user's total shown to the next, under one client and under a namespace, and the cache unused in silence."""
    cached = MongoTable(f'of_{mode}_{around}', COLUMNS, total_cache=TotalCache(60))  # told once for each
    client = Client()
    for namespace in (None, 'people-db'):
        totals = []
        for rows in (1, 3):
            db = database(mode, counter=lambda _query, rows=rows: rows)
            db.client = client  # type: ignore[attr-defined]
            given: Any = Around(db)
            if around == 'a subclass':
                given = type('OfTenant', (type(db),), {'__getitem__': type(db).__getitem__})(counter=db.counter)
                given.client = client
            params = request(*NAMES, column_search={'name': {'value': 'ann'}})
            if mode == 'async':
                answer = await cached.fetch(params, given, cache_namespace=namespace)
            else:
                answer = cached.fetch_sync(params, given, cache_namespace=namespace)
            totals.append(answer.recordsTotal)
        assert totals == [1, 3]
    assert 'datatables_cache_unused' in caplog.text


@MODES
async def test_a_limit_by_the_roles_of_the_clients_user_shares_no_total_under_a_namespace(
    mode: str, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
):
    """PRD-C15: `$$USER_ROLES` is another for each client's user, and a `cache_namespace` stands for several clients.
    Catches one user's total shown to the next, and a log that names no variable of MongoDB's."""
    monkeypatch.setattr(cache, '_uncached_logged', set[tuple[str, str]]())  # which other tests may have filled
    cached = MongoTable('by_role', COLUMNS, total_cache=TotalCache(60))
    mine = {'$expr': {'$in': ['$tenant', '$$USER_ROLES.role']}}
    searched = request(*NAMES, column_search={'name': {'value': 'ann'}})
    totals = []
    for rows in (1, 3):
        db = database(mode, counter=lambda _query, rows=rows: rows)
        totals.append((await fetch(cached, searched, db, mine, cache_namespace='people-db')).recordsTotal)
    assert totals == [1, 3]
    assert [record.__dict__['asked'] for record in caplog.records if 'asked' in record.__dict__] == ['$$USER_ROLES']


class Around:
    """A class of the app's that hands on what it lacks."""

    def __init__(self, database: Database) -> None:
        self._database = database

    def __getattr__(self, name: str) -> Any:
        return getattr(self._database, name)

    def __getitem__(self, name: str) -> Any:
        return self._database[name]


@MODES
async def test_a_request_that_filters_nothing_counts_afresh_and_renews_the_cached_total(mode: str):
    """SPEC-M1.2, PRD-C18: with nothing filtered the one count is both totals, so it is made though the cache holds a
    total, and it replaces that total. Catches a page whose counts are as old as the cache where the count had to be
    made for `recordsFiltered` anyway, and a cache left at the old total."""
    held = {'rows': 40}
    db = database(mode, counter=lambda query: 3 if '$regex' in repr(query) else held['rows'])
    cached = MongoTable('people', COLUMNS, total_cache=TotalCache(60))
    searched = request(*NAMES, column_search={'name': {'value': 'ann'}})
    totals = []
    for params, rows in ((searched, 40), (searched, 41), (request(*NAMES), 41), (searched, 42)):
        held['rows'] = rows
        answer = await fetch(cached, params, db)
        totals.append((answer.recordsTotal, answer.recordsFiltered))
    assert totals == [(40, 3), (40, 3), (41, 41), (41, 3)]


@MODES
@pytest.mark.parametrize(('namespace', 'counts'), [(None, [1, 1]), ('people-db', [1, 0])])
async def test_two_clients_share_a_total_only_under_the_apps_namespace(
    mode: str, namespace: str | None, counts: list[int]
):
    """SPEC-C15.20: two clients reach databases of one name, which may be two servers: each counts its own total, unless
    the app names them one source with `cache_namespace`. Catches a key that is only the database and collection
    names, which answered one server's total for another."""
    cache = TotalCache(60)
    mine = MongoTable('people', COLUMNS, total_cache=cache)
    params = request(*NAMES, column_search={'name': {'value': 'ann'}})
    databases = [database(mode), database(mode)]
    for db in databases:
        await fetch(mine, params, db, cache_namespace=namespace)
    assert [len(db.limits_counts()) for db in databases] == counts


@MODES
async def test_two_clients_that_compare_equal_never_share_a_total(mode: str):
    """SPEC-C15.21: PyMongo's clients compare equal by their hosts alone, though two users' clients of one cluster, whose
    credentials see different documents, are two. Catches the second user answered the first one's total, where the app
    names nothing or each user."""
    pymongo = pytest.importorskip('pymongo')
    cached = MongoTable('people', COLUMNS, total_cache=TotalCache(60))
    params = request(*NAMES, column_search={'name': {'value': 'ann'}})
    databases = [database(mode), database(mode)]
    clients = [
        pymongo.MongoClient('db.example', 27017, username=user, password=user, connect=False)
        for user in ('alice', 'bob')
    ]
    assert clients[0] == clients[1]  # the premise: equal, and not the same object
    for db, client, user in zip(databases, clients, ('alice', 'bob'), strict=True):
        db.client = client  # type: ignore[attr-defined]
        await fetch(cached, params, db, cache_namespace=None)
        await fetch(cached, params, db, cache_namespace=f'people:{user}')
        client.close()
    assert [len(db.limits_counts()) for db in databases] == [2, 2]


# -- a bounded filtered count (`max_filtered_count`) ---

#: A search: `no_search_counter` counts 3 matches for it, of 40 documents
SEARCH: dict[str, Any] = {'search': {'value': 'ann'}}
BOUNDED = 'recordsFilteredBounded'


def bounded(count: int) -> MongoTable:
    """`table`'s columns, its filtered count bounded at ``count``. The option goes in through a mapping so that a table
    without it fails each test at this one call, with Python's own ``unexpected keyword argument``."""
    options: dict[str, Any] = {'max_filtered_count': count}
    return MongoTable('people', COLUMNS, **options)


@MODES
@pytest.mark.parametrize(
    ('bound', 'answer'),
    [(2, (40, 2, True)), (3, (40, 3, False)), (4, (40, 3, False))],
    ids=['more-than-the-bound', 'exactly-the-bound', 'fewer-than-the-bound'],
)
async def test_a_bounded_search_counts_at_most_one_more_than_the_bound(
    mode: str, bound: int, answer: tuple[int, int, bool]
):
    """SPEC-C20.1, SPEC-C20.2: the filtered count of a search is sent `limit` one more than the bound, so it reads no
    more matches than it needs; the total's count is sent none. 3 matches, bounded at 2, answer `recordsFiltered` 2 and
    the key true; bounded at 3 or 4 the exact count and false. Catches a full count, a bounded total, a limit at the bound
    itself, which could not tell N matches from more, and an off-by-one that calls exactly N bounded."""
    db = database(mode)
    response = (await fetch(bounded(bound), request(*NAMES, **SEARCH), db)).to_dict()
    sent = [(query == {}, options) for query, options in zip(db.counts, db.count_options, strict=True)]
    assert sorted(sent, key=lambda pair: pair[0]) == [(False, {'limit': bound + 1}), (True, {})]
    assert (response['recordsTotal'], response['recordsFiltered'], response.get(BOUNDED)) == answer


@MODES
async def test_a_request_that_filters_nothing_beyond_the_scope_counts_once_without_a_limit_and_pages_past_the_bound(
    mode: str,
):
    """SPEC-C20.3, PRD-C8: with nothing beyond the base filter and the scope, the one count is the total, sent no limit,
    and the key says it is not cut; a page past the bound is read as asked. Catches a bound on the total, a scope taken
    for a search, and a page cut at the bound when the count was not."""
    db = database(mode, {'name': 'Ann'})
    response = (await fetch(bounded(2), request(*NAMES, start=5, length=10), db, {'tenant': 'a'})).to_dict()
    assert db.count_options == [{}]
    assert [(find['skip'], find['limit']) for find in db.finds] == [(5, 10)]
    assert (response['recordsTotal'], response['recordsFiltered'], response.get(BOUNDED)) == (40, 40, False)


@MODES
@pytest.mark.parametrize(
    ('bound', 'start', 'length', 'limit'),
    [(2, 1, 10, 1), (2, 0, 1, 1), (3, 1, 1, 1), (5, 1, 10, 4)],
    ids=['cut-at-the-bound', 'shorter-than-the-bound', 'a-middle-page', 'all-left-before-the-bound'],
)
async def test_the_find_of_a_search_ends_at_the_bound(mode: str, bound: int, start: int, length: int, limit: int):
    """SPEC-C20.4: a search's page is cut at the bound: bounded at 2, from `start` 1 it reads 1 document; a page shorter
    than the cut keeps its `length`; a middle page (bounded at 3, `start` 1, `length` 1) reads its one document. Catches
    a page that reads past the count it answers with, which a pager could not reach, a cut that ignores `length`, and a
    cut measured from the first document instead of `start`."""
    db = database(mode)
    await fetch(bounded(bound), request(*NAMES, start=start, length=length, **SEARCH), db)
    assert (db.finds[0]['skip'], db.finds[0]['limit']) == (start, limit)


@MODES
@pytest.mark.parametrize('start', [2, 3], ids=['at-the-bound', 'past-the-bound'])
async def test_a_page_of_a_search_at_the_bound_is_empty_and_reads_no_documents(mode: str, start: int):
    """SPEC-C20.4, PRD-C3: `start` 2 or 3 on a search bounded at 2 is the empty page with both counts and the key,
    though more documents match, and no `find` is sent. Catches the documents past the bound answered, and a `find` with
    the limit 0, which MongoDB reads as no limit, or a negative one."""
    db = database(mode, {'name': 'Ann'})
    response = (await fetch(bounded(2), request(*NAMES, start=start, length=10, **SEARCH), db)).to_dict()
    assert db.finds == []
    assert (response['data'], response['recordsTotal'], response['recordsFiltered'], response.get(BOUNDED)) == (
        [],
        40,
        2,
        True,
    )


@MODES
@pytest.mark.parametrize(
    ('bound', 'answer'),
    [(2, ('page_out_of_range', 2, True, [])), (3, (None, 3, False, [3]))],
    ids=['bounded', 'exact'],
)
async def test_all_rows_of_a_bounded_search_are_refused_and_of_an_exact_one_answered(
    mode: str, bound: int, answer: tuple[str | None, int, bool, list[int]]
):
    """SPEC-C20.5, PRD-P13: all rows (`length` -1) are never cut short, so a search whose count was cut at 2 is refused
    with `page_out_of_range`, the counts and the key, and no `find`, though 2 rows are far below the request's maximum
    of 1000; one whose exact 3 fit reads them. Catches all rows answered with the first N matches, and all rows refused
    whenever the table is bounded."""
    db = database(mode, {'name': 'Ann'})
    response = (await fetch(bounded(bound), request(*NAMES, length=-1, **SEARCH), db)).to_dict()
    found = (response.get('errorCode'), response['recordsFiltered'], response.get(BOUNDED))
    assert (*found, [find['limit'] for find in db.finds]) == answer
    assert response['recordsTotal'] == 40


# -- the clauses ---


async def filtered(mongo: MongoTable, mode: str = 'sync', **body: Any) -> list[Any]:
    db = database(mode)
    await fetch(mongo, request(*NAMES, **body), db)
    return clauses(db)


def number_text(field: str) -> dict[str, Any]:
    """SPEC-M1.3: a number field's text, `$toString` of a number and None for a value of any other type."""
    return {'$cond': [{'$isNumber': f'${field}'}, {'$toString': f'${field}'}, None]}


def holds(text: Any, word: str) -> dict[str, Any]:
    """SPEC-M1.3: ``text`` holds ``word``, a substring test."""
    return {'$expr': {'$gte': [{'$indexOfCP': [text, word]}, 0]}}


NEVER = {'$expr': False}


async def test_a_word_is_an_escaped_case_blind_match_and_the_global_search_reaches_number_and_date_columns_as_text():
    """SPEC-M1.3: each word of the global search is an `$or` over the string, number and date columns, the words are
    joined by `$and`; a string column is matched by `$regex`, a number and a date column by a substring test of the
    lowercased word in their text (PRD-F23), lowercased only for a word with a letter, and by nothing (`$expr` False)
    for a word their text cannot hold: `a.b` in neither, `E` in a number's (`1e+16`) and not in a day's. A boolean
    column is not searched. The date's text is left to the live test of SPEC-M1.20, which reads it on the server.
    Catches an unescaped word (a regex the client writes), a number or a date column left out of the global search, a
    boolean column searched, a word that holds a letter compared in the case it was typed, and words joined by `$or`."""
    searched = MongoTable('people', COLUMNS[:5])
    [digit, dotted, letter] = await filtered(searched, search={'value': '7 a.b E'})
    assert [next(iter(each)) for each in digit['$or']] == ['name', 'address.city', '$expr', '$expr']
    *strings_and_number, born = digit['$or']
    assert strings_and_number == [{'name': rx('7')}, {'address.city': rx('7')}, holds(number_text('age'), '7')]
    indexed, zero = born['$expr']['$gte']
    day_text, word = indexed['$indexOfCP']
    assert (word, zero) == ('7', 0)
    assert "'$dateToString'" in repr(day_text)
    assert "'$born'" in repr(day_text)
    # a later date reads as 9999-12-31 (the live test of SPEC-M1.23), and no date of an earlier day does
    [after] = [case['case']['$gt'][1] for case in day_text['$switch']['branches'] if '$gt' in case['case']]
    assert after >= datetime(9999, 12, 30, 23, 59, 59, 999000)
    assert dotted == {'$or': [{'name': rx('a.b')}, {'address.city': rx('a.b')}, NEVER, NEVER]}
    assert letter == {
        '$or': [{'name': rx('E')}, {'address.city': rx('E')}, holds({'$toLower': number_text('age')}, 'e'), NEVER]
    }


async def test_the_words_of_a_column_search_are_joined_by_and():
    """SPEC-M1.3: a column search with two words is one clause per word on that column."""
    assert await filtered(table, column_search={'name': {'value': 'a.b c'}}) == [{'name': rx('a.b')}, {'name': rx('c')}]


async def test_too_many_words_on_a_column_the_server_does_not_declare_are_refused_saying_where():
    """PRD-E4, PRD-D6: 17 words in the search of an undeclared column are answered `too_many_words`, and the text says that
    a column's search holds them, not which column, whose name is the client's. Catches a text that tells the user
    nothing of where to look, and one that shows the name."""
    db = database('sync')
    words = {'secret_field': {'value': ' '.join(['w'] * 17)}}
    response = await fetch(table, request('name', 'secret_field', column_search=words), db)
    assert (response.errorCode, db.calls) == ('too_many_words', [])
    assert response.error is not None
    assert response.error.startswith('A column search holds')
    assert 'secret_field' not in response.error


@pytest.mark.parametrize(
    ('condition', 'pattern'),
    [('contains', 'a\\.b'), ('starts', '\\Aa\\.b'), ('ends', 'a\\.b\\z'), ('=', '\\Aa\\.b\\z')],
)
async def test_searchbuilder_anchors_the_escaped_value(condition: str, pattern: str):
    """SPEC-M1.4: `starts` and `ends` anchor with `\\A` and `\\z`, not `^` and `$` (which also match before a final
    newline), and `=` anchors both ends, each with `i`. Catches the wrong anchor and an unescaped dot."""
    assert await filtered(table, **criterion('name', condition, 'a.b')) == [
        {'name': {'$regex': pattern, '$options': 'i'}}
    ]


async def test_a_list_on_a_folding_column_is_in_of_anchored_patterns():
    """SPEC-M1.4: a multi-value list on a string column is `$in` of `bson.Regex` objects, each anchored at both ends,
    with `i`. Catches a list sent as plain strings (case-sensitive) or as one joined pattern."""
    search = {'name': {'multi_values': ['red', 'a.b']}}
    assert await filtered(table, column_search=search) == [
        {'name': {'$in': [folded('\\Ared\\z'), folded('\\Aa\\.b\\z')]}}
    ]


async def test_a_list_sent_as_a_regex_is_split_at_its_bars_alone():
    """PRD-F16: a column filter's list comes as `^(a|b)$`. Catches a letter outside ASCII, whose code point is above the
    bar's, read as a bar too, so that `café` is looked for as `caf` and an empty value."""
    search = {'name': {'value': '^(café|naïve~x)$', 'regex': True}}
    assert await filtered(table, column_search=search) == [
        {'name': {'$in': [folded(r'\Acafé\z'), folded(rf'\A{re.escape("naïve~x")}\z')]}}
    ]


async def test_an_exact_comparison_sends_the_value_as_it_is():
    """SPEC-M1.4: a `fold_case=False` column, a column with a `search_value` hook and a SearchPanes selection compare
    by `$eq` or `$in` with the value untouched. Catches a hook's result put through a regex, which would match the
    wrong rows and read the value as a pattern."""
    assert await filtered(table, **criterion('code', '=', 'A.b')) == [{'code': {'$eq': 'A.b'}}]
    assert await filtered(table, column_search={'code': {'multi_values': ['x', 'Y']}}) == [
        {'code': {'$in': ['x', 'Y']}}
    ]
    assert await filtered(table, column_search={'secret': {'value': 'abc'}}) == [{'secret': {'$eq': 'ABC'}}]
    assert await filtered(table, searchPanes={'name': ['Ann', 'Bo']}) == [{'name': {'$in': ['Ann', 'Bo']}}]


async def test_empty_and_negative_conditions():
    """SPEC-M1.7: empty is missing or null, and also `''` on a string column; not empty is the reverse; any other
    negative condition is `$nor` of its positive one, so a missing value passes it; a list with an empty entry is the
    values or empty. Catches `{field: None}` on a string column (misses `''`), a `$ne` that drops the missing rows, and
    a lost empty entry."""
    assert await filtered(table, **criterion('name', 'null')) == [{'name': {'$in': [None, '']}}]
    assert await filtered(table, **criterion('age', 'null')) == [{'age': {'$eq': None}}]
    assert await filtered(table, **criterion('name', '!null')) == [{'name': {'$nin': [None, '']}}]
    assert await filtered(table, **criterion('age', '!null')) == [{'age': {'$ne': None}}]
    assert await filtered(table, **criterion('name', '!contains', 'a.b')) == [{'$nor': [{'name': rx('a.b')}]}]
    assert await filtered(table, **criterion('age', '!=', '5')) == [{'$nor': [{'age': {'$eq': 5}}]}]
    both = await filtered(table, column_search={'name': {'multi_values': ['x', '']}})
    assert both == [{'$or': [{'name': {'$in': [folded('\\Ax\\z')]}}, {'name': {'$in': [None, '']}}]}]


# -- numbers, dates and booleans ---


async def test_a_whole_number_within_int64_is_an_int():
    """SPEC-M1.5: whole numbers, also a whole `Decimal` and the largest int64, are ints, in `=`, a list and a range.
    Catches a float for a whole number (inexact above 2**53) and the bounds kept as text."""
    top = 2**63 - 1
    assert await filtered(table, **criterion('age', '=', str(top))) == [{'age': {'$eq': top}}]
    assert await filtered(table, column_search={'age': {'multi_values': ['1', '2']}}) == [{'age': {'$in': [1, 2]}}]
    assert await filtered(table, **criterion('age', 'between', '3', '9')) == [{'age': {'$gte': 3, '$lte': 9}}]
    assert await filtered(table, **criterion('age', '<', '9')) == [{'age': {'$lt': 9}}]
    assert await filtered(table, **criterion('age', '>', '-9')) == [{'age': {'$gt': -9}}]
    bottom = -(2**63)
    assert await filtered(table, **criterion('age', '=', str(bottom))) == [{'age': {'$eq': bottom}}]
    [whole] = await filtered(table, **criterion('age', '=', '5.0'))
    assert type(whole['age']['$eq']) is int


EXACT = ['int', 'long', 'decimal']


def branches(exact: dict[str, Any], double: dict[str, Any]) -> dict[str, Any]:
    """A number condition in its two branches (SPEC-M1.5): ints, longs and Decimal128s compared with the number
    itself, doubles with its nearest double."""
    return {'$or': [{'age': {'$type': EXACT, **exact}}, {'age': {'$type': 'double', **double}}]}


async def test_any_other_number_is_compared_exactly_with_exact_types_and_as_a_double_with_doubles():
    """SPEC-M1.5: a fraction, or a whole number beyond int64, is the Decimal128 for ints, longs and Decimal128s and the
    nearest double for doubles (`1.01` as a double is not the Decimal128 `1.01`, measured), and a range holds one branch
    each with an int bound kept an int. Catches a fraction sent as one type only, which finds half of the stored
    numbers, a nearest double compared with a Decimal128 or an int it only rounds to (`= 12345678901234567.89` finding
    the Decimal128 12345678901234568, found by the reference property on MongoDB 9.0), and a bound that is lost."""
    assert await filtered(table, **criterion('age', '=', '1.01')) == [
        branches({'$in': [Decimal128('1.01')]}, {'$in': [1.01]})
    ]
    beyond = 2**63
    assert await filtered(table, **criterion('age', '=', str(beyond))) == [
        branches({'$in': [Decimal128(str(beyond))]}, {'$in': [float(beyond)]})
    ]
    assert await filtered(table, column_search={'age': {'multi_values': ['1', '2.5']}}) == [
        branches({'$in': [1, Decimal128('2.5')]}, {'$in': [1, 2.5]})
    ]
    assert await filtered(table, **criterion('age', 'between', '1', '2.5')) == [
        branches({'$gte': 1, '$lte': Decimal128('2.5')}, {'$gte': 1, '$lte': 2.5})
    ]
    below = -(2**63) - 1
    assert await filtered(table, **criterion('age', '=', str(below))) == [
        branches({'$in': [Decimal128(str(below))]}, {'$in': [float(below)]})
    ]
    assert await filtered(table, **criterion('age', '>', '2.5')) == [branches({'$gt': Decimal128('2.5')}, {'$gt': 2.5})]


async def test_a_number_of_more_than_34_digits_is_bounded_by_the_decimal128_next_to_it():
    """SPEC-M1.5: no Decimal128 equals it, so a lower bound is `$gte` the one above it and an upper bound `$lte` the one
    below it, each included, and `=` lists no exact value. Catches a rounded bound that wrongly includes or excludes a
    stored number at the edge."""
    digits = '12345678901234567890123456789012345'
    below = Decimal128(Decimal('1234567890123456789012345678901234E1'))
    above = Decimal128(Decimal('1234567890123456789012345678901235E1'))
    assert await filtered(table, **criterion('age', '>=', digits)) == [
        branches({'$gte': above}, {'$gte': float(digits)})
    ]
    assert await filtered(table, **criterion('age', '<=', digits)) == [
        branches({'$lte': below}, {'$lte': float(digits)})
    ]
    assert await filtered(table, **criterion('age', '>', digits)) == [branches({'$gte': above}, {'$gt': float(digits)})]
    assert await filtered(table, **criterion('age', '=', digits)) == [branches({'$in': []}, {'$in': [float(digits)]})]


async def test_a_number_nearer_to_zero_than_a_decimal128_holds_equals_no_decimal128():
    """SPEC-M1.5: `1e-6176` is the least Decimal128 above zero and is sent as it is; `1e-6177` is none, so `=` lists no
    exact value for it. Catches the smaller one sent as the Decimal128 it rounds to, zero, which would find every zero,
    and the least one taken for a number no Decimal128 holds."""
    assert await filtered(table, **criterion('age', '=', '1e-6176')) == [
        branches({'$in': [Decimal128('1E-6176')]}, {'$in': [0.0]})
    ]
    assert await filtered(table, **criterion('age', '=', '1e-6177')) == [branches({'$in': []}, {'$in': [0.0]})]


#: A fresh interpreter whose app sets `decimal`'s defaults before it imports the library, as Python's documentation tells
#: an app to set them for all its threads; it prints the filter sent for `=` each of two numbers
UNDER_THE_APPS_DECIMAL_DEFAULTS = """
import asyncio
from decimal import DefaultContext, Inexact
DefaultContext.traps[Inexact] = True
DefaultContext.Emax = 99
from tests.conftest import criterion
from tests.test_mongodb import filtered, table
for number in ('0.' + '3' * 35, '1.5e300'):
    print(asyncio.run(filtered(table, **criterion('age', '=', number))))
"""


def test_the_apps_decimal_defaults_change_no_number_sent():
    """SPEC-M1.5: an app may trap `Inexact` and bound the exponent for the whole process (`decimal.DefaultContext`): a
    number of 35 digits is still answered, as equal to no Decimal128, and `1.5e300` is still sent as one. Catches a
    context that takes what it does not set from the app's defaults: a user's number then raises, or finds no
    Decimal128 that equals it."""
    ran = subprocess.run(  # noqa: S603  # the running interpreter, on the test's own script
        [sys.executable, '-c', UNDER_THE_APPS_DECIMAL_DEFAULTS],
        cwd=Path(__file__).resolve().parent.parent,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert ran.returncode == 0, ran.stderr
    assert ran.stdout.splitlines() == [
        str([branches({'$in': []}, {'$in': [float('0.' + '3' * 35)]})]),
        str([branches({'$in': [Decimal128('1.5E+300')]}, {'$in': [1.5e300]})]),
    ]


def day(of_march: int) -> datetime:
    return datetime(2024, 3, of_march)


async def test_a_date_is_a_span_of_utc_midnights():
    """SPEC-M1.6: `=` is `$gte` the day and `$lt` the next; `>` starts the day after and `<` ends before the day;
    `between` includes its last day; a list is an `$or` of spans; a condition that holds every date is the type test.
    Catches an end that is included, a timezone on the datetimes and a condition that bounds nothing sent as a bound."""
    assert await filtered(table, **criterion('born', '=', '2024-03-05')) == [{'born': {'$gte': day(5), '$lt': day(6)}}]
    assert await filtered(table, **criterion('born', '>', '2024-03-05')) == [{'born': {'$gte': day(6)}}]
    assert await filtered(table, **criterion('born', '<', '2024-03-05')) == [{'born': {'$lt': day(5)}}]
    assert await filtered(table, **criterion('born', 'between', '2024-03-05', '2024-03-07')) == [
        {'born': {'$gte': day(5), '$lt': day(8)}}
    ]
    assert await filtered(table, column_search={'born': {'multi_values': ['2024-03-05', '2024-03-09']}}) == [
        {'$or': [{'born': {'$gte': day(5), '$lt': day(6)}}, {'born': {'$gte': day(9), '$lt': day(10)}}]}
    ]
    assert await filtered(table, **criterion('born', '<=', '9999-12-31')) == [{'born': {'$type': 'date'}}]


async def test_a_boolean_is_compared_as_a_boolean():
    """SPEC-M1.6: on a boolean column `=` is `$eq` and a list `$in`, with True and False, not their text."""
    assert await filtered(table, **criterion('active', '=', 'true')) == [{'active': {'$eq': True}}]
    assert await filtered(table, column_search={'active': {'multi_values': ['true', 'false']}}) == [
        {'active': {'$in': [True, False]}}
    ]


# -- the rows ---


@MODES
async def test_a_row_reads_each_field_by_its_path_and_turns_bson_values_into_python_ones(mode: str):
    """SPEC-M1.9: a dotted field reads through sub-documents, a missing path is None, an `ObjectId` is its hex text and
    a `Decimal128` a `Decimal`, also inside a sub-document or a list. Catches a row that hands the adopter BSON types
    (not JSON serialisable) and a path read as a flat key."""
    key, ref = ObjectId(), ObjectId()
    document = {
        '_id': key,
        'name': 'Ann',
        'amount': Decimal128('7.5'),
        'address': {'city': 'Oslo', 'ref': ref, 'prices': [Decimal128('1.25'), {'ref': ref}]},
    }
    rows = MongoTable(
        'people',
        [
            Column('id', field='_id'),
            Column('name'),
            Column('city', field='address.city'),
            Column('amount', type='number'),
            Column('address'),
            Column('missing', field='nope.deeper'),
        ],
    )
    db = database(mode, document)
    response = await fetch(rows, request('id', 'name', 'city', 'amount', 'address', 'missing'), db)
    assert response.error is None
    assert response.data == [
        {
            'id': str(key),
            'name': 'Ann',
            'city': 'Oslo',
            'amount': Decimal('7.5'),
            'address': {'city': 'Oslo', 'ref': str(ref), 'prices': [Decimal('1.25'), {'ref': str(ref)}]},
            'missing': None,
        }
    ]


@MODES
async def test_a_bson_value_with_no_json_form_is_shown_as_mongodb_extended_json(mode: str):
    """SPEC-M1.25: binary data that is no UTF-8, a regular expression, a timestamp, MinKey and a date outside
    Python's (`DatetimeMS`) have no JSON form, so a row shows each as MongoDB's relaxed Extended JSON, also inside a
    sub-document, and a DBRef as its document (its ObjectId as text, as SPEC-M1.9 shows one). Binary data of subtype
    0 that is UTF-8 stays as it was, which the response writes as its text; another subtype (a UUID) is Extended JSON
    whatever its bytes, so one field has one shape. Catches a row the response cannot be written from:
    each one made the answer a server error."""
    ref = ObjectId()
    document = {
        '_id': 1,
        'blob': b'\x00\xff',
        'text': b'ok',
        'uid': Binary(b'0123456789abcdef', 4),
        'meta': {
            'pattern': Regex('^a.b', 'i'),
            'stamp': Timestamp(1_700_000_000, 2),
            'low': MinKey(),
            'link': DBRef('people', ref),
            'far': DatetimeMS(-62_198_755_200_000),  # the year -1
        },
    }
    columns = [Column('id', field='_id', type='number'), *map(Column, ('blob', 'text', 'uid', 'meta'))]
    params = request('id', 'blob', 'text', 'uid', 'meta')
    response = await fetch(MongoTable('people', columns), params, database(mode, document))
    assert response.error is None
    assert json.loads(response.model_dump_json())['data'] == [
        {
            'id': 1,
            'blob': {'$binary': {'base64': 'AP8=', 'subType': '00'}},
            'text': 'ok',
            'uid': {'$binary': {'base64': 'MDEyMzQ1Njc4OWFiY2RlZg==', 'subType': '04'}},
            'meta': {
                'pattern': {'$regularExpression': {'pattern': '^a.b', 'options': 'i'}},
                'stamp': {'$timestamp': {'t': 1_700_000_000, 'i': 2}},
                'low': {'$minKey': 1},
                'link': {'$ref': 'people', '$id': str(ref)},
                'far': {'$date': {'$numberLong': '-62198755200000'}},
            },
        }
    ]


@MODES
async def test_a_row_hook_receives_bson_values_as_pymongo_gives_them(mode: str):
    """SPEC-M1.25: the Extended JSON is written after the hooks, so a hook that already turned binary data or a
    regular expression into text of its own keeps working (it received PyMongo's values in 1.5.0)."""
    seen: list[dict[str, Any]] = []

    def shape(row: dict[str, Any]) -> dict[str, Any]:
        seen.append(dict(row))
        return {'id': row['id'], 'blob': row['blob'].hex()}

    table = MongoTable(
        'people',
        [Column('id', field='_id', type='number'), Column('blob'), Column('pattern')],
        row_hooks=RowHooks(shape=shape),
    )
    document = {'_id': 1, 'blob': b'\x00\xff', 'pattern': Regex('^a', 'i')}
    response = await fetch(table, request('id', 'blob', 'pattern'), database(mode, document))
    assert seen == [{'id': 1, 'blob': b'\x00\xff', 'pattern': Regex('^a', 'i')}]
    assert response.data == [{'id': 1, 'blob': '00ff'}]


#: What `written_cell` answers for a cell whose dump fails with an error that names the column and the fix
REFUSED = 'refused, naming the column and RowHooks(shape=...)'

#: Cells a row hook may return, each holding bytes that are no UTF-8 (no JSON form as they are), by what they are, with
#: what the answer writes for each: the bytes as hex (PRD-R1), or REFUSED inside a dataclass or a model, which the
#: library does not look into
HOOK_CELLS: dict[str, tuple[Callable[[], object], object]] = {
    'bytes': (lambda: b'\x00\xff', '00ff'),
    'binary-of-text': (lambda: Binary(b'ok'), 'ok'),
    'set': (lambda: {b'\x00\xff'}, ['00ff']),
    'frozenset': (lambda: frozenset({b'\x00\xff'}), ['00ff']),
    'dict-bytes-key': (lambda: {b'\x00\xff': 1}, {'00ff': 1}),
    'dataclass': (lambda: Wrapped(b'\x00\xff'), REFUSED),
    'model': (lambda: WrappedModel(blob=b'\x00\xff'), REFUSED),
}


def written_cell(fetch: Callable[[], Any], column: str) -> object:
    """What the answer of ``fetch`` writes for ``column`` in its first row by `model_dump_json()`, after `to_dict()`
    did not fail either; REFUSED where the fetch or the dump fails with an error that names the ``column`` and the fix.
    Any other error is raised."""
    try:
        response = fetch()
        response.to_dict()
        written = json.loads(response.model_dump_json())
    except Exception as error:  # a refusal is one outcome; any other error is the test's failure
        if refusal(error, column) is None:
            return REFUSED
        raise
    return written['data'][0][column]


#: Where a MongoTable writes a hook's cell otherwise: bytes as Extended JSON, as it does BSON binary data (#540)
MONGO_WRITES = {'bytes': {'$binary': {'base64': 'AP8=', 'subType': '00'}}}


@pytest.mark.parametrize('cell', HOOK_CELLS)
def test_a_cell_a_row_hook_returns_is_written_or_refused_with_the_fix(cell: str):
    """SPEC-R1.3: a hook returns a cell holding bytes that are not UTF-8 (bytes, a set or frozenset of them, a dict
    keyed by them, a dataclass or a model that holds them), and MongoDB's Extended JSON runs after the hook: bytes alone
    are Extended JSON, as BSON binary data is, while in a set or as a mapping's key they are hex (PRD-R1); a `Binary` of
    PyMongo's default subtype that holds UTF-8 is its text, as the same bytes are; a dataclass or a model that holds them fails the dump with an error that names the declared
    column and `RowHooks(shape=...)`, never Pydantic's bare serialisation error."""
    hooked = MongoTable(
        'people',
        [Column('id', field='_id', type='number'), Column('blob')],
        row_hooks=RowHooks(shape=lambda row: {**row, 'blob': HOOK_CELLS[cell][0]()}),
    )
    document = {'_id': 1, 'blob': 'x'}
    db = database('sync', document)
    written = written_cell(lambda: hooked.fetch_sync(request('id', 'blob'), db), 'blob')  # type: ignore[arg-type]
    assert written == MONGO_WRITES.get(cell, HOOK_CELLS[cell][1])


# -- a column of several values (`many=True`, #489) ---

#: The test of the scalar branch: a field that holds a value that is no array (a missing one included)
NOT_ARRAY = {'$not': {'$type': 'array'}}
MANY_NAMES = ('name', 'tags', 'n', 'd')


def many_table() -> MongoTable:
    """A string, a number and a date column of several values beside a plain string column, built when a test runs: a
    table without `many` then fails that test at `many`, not the module's collection."""
    return MongoTable('people', [Column('name'), many('tags'), many('n', type='number'), many('d', type='date')])


async def many_filtered(**body: Any) -> list[Any]:
    """The clauses of a request for `many_table`'s columns."""
    db = database('sync')
    await fetch(many_table(), request(*MANY_NAMES, **body), db)
    return [unordered(clause) for clause in clauses(db)]


def one_element(field: str, ops: dict[str, Any]) -> list[dict[str, Any]]:
    """The two branches that hold ``ops`` on one value of a field of several (#489): one element of an array, through
    `$elemMatch`, or the field itself when it is no array, as `$elemMatch` matches no scalar."""
    return [{field: {'$elemMatch': ops}}, {field: {**ops, **NOT_ARRAY}}]


def alternatives(items: list[Any]) -> list[Any]:
    """The branches of an `$or` or a `$nor`, an `$or` among them read as its own branches."""
    nested = [item['$or'] if isinstance(item, dict) and set(item) == {'$or'} else None for item in items]
    return [
        branch
        for item, inner in zip(items, nested, strict=True)
        for branch in (alternatives(inner) if inner else [item])
    ]


def unordered(clause: Any) -> Any:
    """``clause`` with the alternatives of each `$or` and `$nor` flattened (`alternatives`) and in a fixed order: which
    branch comes first, and how they nest, decides nothing."""
    if isinstance(clause, list):
        return [unordered(item) for item in clause]
    if not isinstance(clause, dict):
        return clause
    return {
        key: sorted(map(unordered, alternatives(value)), key=repr) if key in ('$or', '$nor') else unordered(value)
        for key, value in clause.items()
    }


def either(*branches: dict[str, Any]) -> Any:
    return unordered({'$or': list(branches)})


async def test_a_range_on_a_many_column_holds_on_one_element_or_on_a_scalar():
    """SPEC-D24.2, #489: `between` on a number or date column of several values is `$elemMatch` of both bounds, so one
    element holds both ([1, 10] is not between 4 and 6), beside the same bounds on a field that is no array, as a scalar
    is an array of one and `$elemMatch` matches no scalar; a fractional bound keeps the two number branches (SPEC-M1.5),
    each inside its own `$elemMatch`; a date's `=` and each day of a list are spans and so ranges too. Catches bounds
    that two elements meet apart, a type test met by one element and a bound by another, and a scalar left out."""
    assert await many_filtered(**criterion('n', 'between', '4', '6')) == [
        either(*one_element('n', {'$gte': 4, '$lte': 6}))
    ]
    exact = {'$type': EXACT, '$gte': Decimal128('1.5'), '$lte': Decimal128('5.25')}
    double = {'$type': 'double', '$gte': 1.5, '$lte': 5.25}
    assert await many_filtered(**criterion('n', 'between', '1.5', '5.25')) == [
        either(*one_element('n', exact), *one_element('n', double))
    ]
    listed = {'$type': EXACT, '$in': [Decimal128('1.5')]}, {'$type': 'double', '$in': [1.5]}
    assert await many_filtered(**criterion('n', '=', '1.5')) == [
        either(*(branch for ops in listed for branch in one_element('n', ops)))
    ]
    assert await many_filtered(**criterion('d', 'between', '2024-03-05', '2024-03-07')) == [
        either(*one_element('d', {'$gte': day(5), '$lt': day(8)}))
    ]
    assert await many_filtered(**criterion('d', '=', '2024-03-05')) == [
        either(*one_element('d', {'$gte': day(5), '$lt': day(6)}))
    ]
    assert await many_filtered(column_search={'d': {'multi_values': ['2024-03-05', '2024-03-09']}}) == [
        either(*one_element('d', {'$gte': day(5), '$lt': day(6)}), *one_element('d', {'$gte': day(9), '$lt': day(10)}))
    ]


async def test_empty_on_a_many_column_is_no_element_that_is_not_empty():
    """SPEC-D24.3, #489, PRD-F26: "empty" on a column of several values is the complement of "not empty", which is one element that
    is not empty or a scalar that is not: so missing, null, `[]` and an array of `''` only are empty, and `['', 'a']` is
    not. A list's empty entry is the same test. Catches `{field: {'$in': [None, '']}}`, which finds `['', 'a']` by its
    `''` and misses `[]`, and a not-empty that keeps `[]` (`$nin` holds on an empty array)."""
    filled = either(*one_element('tags', {'$nin': [None, '']}))
    empty = unordered({'$nor': one_element('tags', {'$nin': [None, '']})})
    assert await many_filtered(**criterion('tags', 'null')) == [empty]
    assert await many_filtered(**criterion('tags', '!null')) == [filled]
    assert await many_filtered(**criterion('n', 'null')) == [unordered({'$nor': one_element('n', {'$ne': None})})]
    assert await many_filtered(**criterion('n', '!null')) == [either(*one_element('n', {'$ne': None}))]
    assert await many_filtered(column_search={'tags': {'multi_values': ['x', '']}}) == [
        either({'tags': {'$in': [folded('\\Ax\\z')]}}, empty)
    ]


async def test_the_global_search_skips_a_number_or_date_many_column_whose_column_search_is_one_exact_value():
    """SPEC-D24.4, #489: the text search of a number or a date (PRD-F23, #463) is not applied to a column of several
    values in this version: the global search reaches only the string columns, and a column search takes one number,
    matched by an element equal to it, or one day, matched by an element within it. Catches a `$toString` or
    `$dateToString` of an array (which fails the query on 8.0 or finds nothing) and a number column search read as text.
    """
    assert await many_filtered(search={'value': '7'}) == [either({'name': rx('7')}, {'tags': rx('7')})]
    assert await many_filtered(column_search={'n': {'value': '7'}}) == [{'n': {'$eq': 7}}]
    assert await many_filtered(column_search={'d': {'value': '2024-03-05'}}) == [
        either(*one_element('d', {'$gte': day(5), '$lt': day(6)}))
    ]


@MODES
async def test_the_value_of_a_many_column_is_always_a_list(mode: str):
    """SPEC-D24.5, #489: in a row a column of several values is a list: a scalar is a list of one, a missing field, null
    and `[]` are `[]`, and each element is converted as any value is (an `ObjectId` to its text, a `Decimal128` to a
    `Decimal`). Catches a scalar or a None handed on as it is, which a client's join in `render` cannot read, and
    elements left as BSON types."""
    key = ObjectId()
    documents = [
        {'name': 'a', 'tags': 'x', 'n': Decimal128('2.5')},
        {'name': 'b'},
        {'name': 'c', 'tags': None, 'n': None},
        {'name': 'd', 'tags': [key, 'y'], 'n': [Decimal128('1.5'), 3]},
        {'name': 'e', 'tags': [], 'n': []},
    ]
    response = await fetch(many_table(), request(*MANY_NAMES), database(mode, *documents))
    assert response.error is None, response.error
    assert [(row['tags'], row['n'], row['d']) for row in response.data] == [
        (['x'], [Decimal('2.5')], []),
        ([], [], []),
        ([], [], []),
        ([str(key), 'y'], [Decimal('1.5'), 3], []),
        ([], [], []),
    ]


async def test_a_many_column_is_not_orderable_and_declaring_it_orderable_is_refused():
    """SPEC-D24.6, #489: MongoDB orders an array by its least or greatest element and `[]` before a missing value
    (SPEC-M1.18), which breaks PRD-O2, so `orderable=True` on a column of several values is refused when the table is
    built, and the default leaves it unorderable: an order on it, which DataTables marks orderable unless told
    otherwise, is refused as on any unorderable column (`invalid_filter`) and nothing is sent. `orderable=False` builds.
    Catches a column sorted by MongoDB's array order, declared or by default."""
    MongoTable('people', [Column('name'), many('tags', orderable=False)])
    with pytest.raises(SchemaError, match=r'"tags".*orderable=True'):
        MongoTable('people', [Column('name'), many('tags', orderable=True)])
    db = database('sync')
    response = await fetch(
        MongoTable('people', [Column('name'), many('tags')]),
        request('name', 'tags', order=[{'column': 1, 'dir': 'asc'}]),
        db,
    )
    assert (response.errorCode, db.calls) == ('invalid_filter', [])


def test_many_is_a_bool():
    """SPEC-D24.6: `many='no'` would build a column of several values, as `'no'` is truthy; it is refused when the
    table is built, as the other flags are (SPEC-D23.20). Catches `many` left out of the flags checked."""
    with pytest.raises(SchemaError, match=r'"tags" declares many=.no., which is not a bool'):
        MongoTable('people', [Column('name'), many('tags', many='no')])


# -- the option lists ---

LISTED = [
    Column('name', options=True),
    Column('city', field='address.city', options=True),
    Column('age', type='number', options=True),
    Column('active', type='boolean', options=True),
    Column('born', type='date'),
]
LISTED_NAMES = tuple(column.name for column in LISTED)
#: The fields of `LISTED`'s listed columns, and the type each is listed as
LISTED_KINDS = {'name': 'string', 'address.city': 'string', 'age': 'number', 'active': 'boolean'}
#: What SearchPanes sends on every request; the cascade mode asks for counts under the request's filters
PANES: dict[str, Any] = {'searchPanes_options': {'cascade': False, 'viewCount': True, 'viewTotal': False}}
CASCADE: dict[str, Any] = {'searchPanes_options': {'cascade': True, 'viewCount': True, 'viewTotal': False}}
_TYPES: dict[str, Any] = {'string': 'string', 'number': ['int', 'long', 'double', 'decimal'], 'boolean': 'bool'}


def pipeline(
    field: str, kind: str, limits: Sequence[Mapping[str, Any]] = (), max_options: int = 1000
) -> list[dict[str, Any]]:
    """The `aggregate` of one listed column (SPEC-M1.11), written out: what is sent, not how the table builds it."""
    empty = {field: {'$in': [None, '']}} if kind == 'string' else {field: {'$eq': None}}
    return [
        {
            '$match': {
                '$and': [
                    *limits,
                    {'$or': [{field: {'$type': _TYPES[kind]}}, empty]},
                    {'$expr': {'$not': {'$isArray': f'${field}'}}},
                ]
            }
        },
        {
            '$group': {
                '_id': {'$cond': [{'$in': [{'$ifNull': [f'${field}', None]}, [None, '']]}, None, f'${field}']},
                'n': {'$sum': 1},
            }
        },
        {'$limit': (3 if kind == 'number' else 1) * max_options + 2},
    ]


def field_of(stages: list[dict[str, Any]]) -> str:
    """The field a list's `aggregate` groups by."""
    return stages[1]['$group']['_id']['$cond'][2][1:]


def group(value: Any, n: int) -> dict[str, Any]:
    return {'_id': value, 'n': n}


def answering(
    lists: Mapping[str, list[dict[str, Any]]],
    counts: Mapping[str, list[dict[str, Any]]] | None = None,
    *,
    limits: int = 0,
) -> Callable[[list[dict[str, Any]]], list[dict[str, Any]]]:
    """The groups of each `aggregate`, by its field: `lists` for a list under the limits (a `$match` of the `limits` and
    the two type clauses), `counts` for one that holds more clauses, the request's filters."""

    def answer(stages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        under_filters = len(stages[0]['$match']['$and']) > limits + 2
        return list(((counts or {}) if under_filters else lists).get(field_of(stages), []))

    return answer


def pipelines(db: Database) -> dict[str, list[list[dict[str, Any]]]]:
    """Every `aggregate` sent, by the field it groups."""
    found: dict[str, list[list[dict[str, Any]]]] = {}
    for stages in db.aggregates:
        found.setdefault(field_of(stages), []).append(stages)
    return found


def pane_options(response: DTResponse, key: str) -> dict[str | None, tuple[int, int]]:
    """A SearchPanes list as `{value: (total, count)}`, in the order of the entries."""
    assert response.error is None, response.error
    assert response.searchPanes is not None, 'the answer carries no SearchPanes lists'
    return {entry.value: (entry.total, entry.count) for entry in response.searchPanes.options[key]}


NAME_GROUPS = [group('ann', 1), group('a<b', 2), group('Bo', 2), group(None, 3)]
AGE_GROUPS = [
    group(10, 1),
    group(1, 3),
    group(1.0, 1),
    group(Decimal128('1'), 4),
    group(1.01, 3),
    group(Decimal128('1.01'), 2),
    group(9, 1),
    group(None, 5),
]
LIST_ANSWERS = {
    'name': NAME_GROUPS,
    'address.city': [group('Oslo', 4)],
    'age': AGE_GROUPS,
    'active': [group(True, 2), group(False, 1)],
}


@MODES
async def test_a_listed_column_is_one_aggregate_after_the_page_and_the_counts_under_the_limits(mode: str):
    """SPEC-M1.11: each listed column, whichever extensions ask for it (SearchPanes, ColumnControl and SearchBuilder
    here), is one `aggregate` on the collection, sent after the `find` and the counts, with the type of its declaration,
    the base filter and the scope as limits and the request's search left out. Catches a list read before the page, a
    field named by its column name, a search in the limits (the list changes as the user types), a limit that cannot
    tell a whole list from a cut one, and a column read once per extension."""
    base, scope = {'tenant': 'a'}, {'team': 7}
    listed = MongoTable('people', LISTED, base_filter=base, searchbuilder_options=True)
    db = database(mode, groups=answering(LIST_ANSWERS, limits=2))
    await fetch(listed, request(*LISTED_NAMES, search={'value': 'x'}, **PANES), db, scope)
    assert set(db.collections) == {'people'}
    assert [kind for kind, _ in db.calls] == ['find', 'count', 'count', *['aggregate'] * 4]
    assert pipelines(db) == {field: [pipeline(field, kind, [base, scope])] for field, kind in LISTED_KINDS.items()}


@MODES
async def test_lists_are_in_order_with_one_entry_per_text_and_the_empty_entry_last(mode: str):
    """SPEC-M1.11, PRD-R8: SearchPanes, ColumnControl and SearchBuilder read the groups as PRD-R8 says: code-point
    order of text, numeric order of numbers, the empty group last (`value` None; `''` for ColumnControl, none for
    SearchBuilder), the label escaped. An int 1, a double 1.0 and a Decimal128 `1` are one entry of the summed total,
    as a double 1.01 and the Decimal128 `1.01` are. Catches numbers listed once per BSON type (selecting one would find
    only part of what the pane shows), text order for numbers (`10` before `9`) and a label written as markup."""
    listed = MongoTable('people', LISTED, searchbuilder_options=True)
    db = database(mode, groups=answering(LIST_ANSWERS))
    response = await fetch(listed, request(*LISTED_NAMES, **PANES), db)
    assert pane_options(response, 'name') == {'Bo': (2, 2), 'a<b': (2, 2), 'ann': (1, 1), None: (3, 3)}
    assert pane_options(response, 'age') == {'1': (8, 8), '1.01': (5, 5), '9': (1, 1), '10': (1, 1), None: (5, 5)}
    assert pane_options(response, 'active') == {'false': (1, 1), 'true': (2, 2)}
    assert response.searchPanes is not None
    assert response.searchPanes.options['name'][1].label == 'a&lt;b'
    assert response.columnControl is not None
    assert [(entry.label, entry.value) for entry in response.columnControl['name']] == [
        ('Bo', 'Bo'),
        ('a&lt;b', 'a<b'),
        ('ann', 'ann'),
        ('', ''),
    ]
    assert [entry.value for entry in response.columnControl['age']] == ['1', '1.01', '9', '10', '']
    assert response.searchBuilder is not None
    assert [entry.value for entry in response.searchBuilder.options['age']] == ['1', '1.01', '9', '10']


@MODES
async def test_a_many_column_is_listed_from_its_elements_unwound_after_the_limits(mode: str):
    """SPEC-D24.12: PRD-D24, PRD-R8, #493: a column of several values declared `options=True` builds, and its list is one
    `aggregate` that matches the limits first and unwinds the elements before it groups them, so an array is listed
    by its elements (`tests/test_mongodb_live.py` pins what the server counts); the groups it answers are the entries,
    the empty group last. Catches the refusal of `options=True` kept, the pipeline of a column of one value, which
    leaves out every array, and a list read beyond the base filter."""
    base = {'tenant': 'a'}
    listed = MongoTable('people', [Column('name'), many('tags', options=True)], base_filter=base)
    db = database(mode, groups=lambda _: [group('b', 2), group('a', 3), group(None, 1)])
    response = await fetch(listed, request('name', 'tags', **PANES), db)
    assert pane_options(response, 'tags') == {'a': (3, 3), 'b': (2, 2), None: (1, 1)}
    [stages] = db.aggregates
    operators = [next(iter(stage)) for stage in stages]
    assert operators[0] == '$match' and base in flat(stages[0]['$match']), stages
    assert '$unwind' in operators and '$group' in operators[operators.index('$unwind') :], operators


@pytest.mark.parametrize(('kind', 'asked'), [(None, True), ('number', False), ('boolean', False)])
async def test_an_empty_text_is_an_empty_element_of_a_string_column_alone(kind: Any, asked: bool):
    """PRD-F26, PRD-D24: `''` is empty on a string column only, so the list of a number or a boolean column of several
    values does not ask for it: a document holding `['']` there has a value of another type, which no entry counts, and
    which selecting the empty entry does not find either. Catches such a document counted in the empty entry."""
    db = database('sync')
    await fetch(MongoTable('people', [many('v', type=kind, options=True)]), request('v'), db)
    [stages] = db.aggregates
    assert ("''" in repr(stages)) is asked


def test_a_column_over_max_options_gets_no_list_and_one_warning(caplog: pytest.LogCaptureFixture):
    """SPEC-M1.11, PRD-R8: with `max_options` 2 the `aggregate` asks for 4 groups; 4 mean more than the bound, so the
    column has no list under any key and the WARNING is logged once, while a column of 2 values is listed whole. Catches
    a list cut at the bound, a missing `$limit` (the whole collection's values read), and a column that is warned about
    once per extension."""
    capped = MongoTable(
        'people', [Column('name', options=True), Column('active', type='boolean', options=True)], max_options=2
    )
    groups = {
        'name': [group('a', 1), group('b', 1), group('c', 1), group(None, 1)],
        'active': [group(True, 1), group(False, 1)],
    }
    db = Database(groups=answering(groups))
    with caplog.at_level(logging.DEBUG, logger='datatables_backend'):
        response = capped.fetch_sync(request('name', 'active', **PANES), db)  # type: ignore[arg-type]
    assert pipelines(db)['name'] == [pipeline('name', 'string', max_options=2)]
    assert response.searchPanes is not None
    assert set(response.searchPanes.options) == {'active'}
    assert response.columnControl is not None
    assert set(response.columnControl) == {'active'}
    [record] = [record for record in caplog.records if record.msg == 'datatables_too_many_options']
    assert (record.__dict__['column'], record.__dict__['max_options']) == ('name', 2)


async def test_cascade_counts_are_read_under_the_whole_filter_without_the_last_panes_own_selection():
    """SPEC-M1.12, PRD-R8: with `cascade` and a request that filters, each listed pane is read twice, its list under the
    limits and its counts under the limits and every filter of the request, the pane `searchPanesLast` names without its
    own selection. An entry the counts do not hold has `count` 0. Catches counts read under the limits alone (every
    count equals its total), the last pane's own selection kept (its other options drop to 0), and a pane that is
    counted without its own selection when it is not the last."""
    scope = {'team': 7}
    selected = {'searchPanes': {'name': ['Bo'], 'active': ['true']}, 'searchPanesLast': 'active'}
    counts = {
        'name': [group('Bo', 1)],
        'address.city': [],
        'age': [group(1, 1)],
        'active': [group(True, 1)],
    }
    db = database('sync', groups=answering(LIST_ANSWERS, counts, limits=1))
    listed = MongoTable('people', LISTED)
    response = await fetch(listed, request(*LISTED_NAMES, **selected, **CASCADE), db, scope)
    [*_, whole] = [find['filter'] for find in db.finds]
    assert whole['$and'][0] == scope
    [*filters] = whole['$and'][1:]
    without_active = [clause for clause in filters if 'active' not in repr(clause)]
    assert (len(filters), len(without_active)) == (2, 1)
    expected = {'name': filters, 'address.city': filters, 'age': filters, 'active': without_active}
    for field, kind in LISTED_KINDS.items():
        found = pipelines(db)[field]
        assert len(found) == 2
        assert pipeline(field, kind, [scope]) in found
        assert pipeline(field, kind, [scope, *expected[field]]) in found
    assert [kind for kind, _ in db.calls] == ['find', 'count', 'count', *['aggregate'] * 8]
    assert pane_options(response, 'name') == {'Bo': (2, 1), 'a<b': (2, 0), 'ann': (1, 0), None: (3, 0)}
    assert pane_options(response, 'active') == {'false': (1, 0), 'true': (2, 1)}


@MODES
async def test_the_last_panes_list_is_grouped_once_when_its_own_selection_is_the_only_filter(mode: str):
    """PRD-R8, SPEC-M1.12, through `fetch_sync` and `fetch`: with `active` `true` selected and changed last and nothing
    else filtering, `active`'s counts leave out its own selection and so are its totals: it is read by one `aggregate`,
    its list's, and each other pane by two, its list and its counts under that selection. Catches the counts' `aggregate`
    sent again with the list's own pipeline, and counts that then differ from the totals."""
    db = database(mode, groups=answering(LIST_ANSWERS, {'name': [group('Bo', 1)]}))
    body = {'searchPanes': {'active': ['true']}, 'searchPanesLast': 'active'}
    response = await fetch(MongoTable('people', LISTED), request(*LISTED_NAMES, **body, **CASCADE), db)
    assert {field: len(sent) for field, sent in pipelines(db).items()} == {
        'name': 2,
        'address.city': 2,
        'age': 2,
        'active': 1,
    }
    assert pane_options(response, 'active') == {'false': (1, 1), 'true': (2, 2)}
    assert pane_options(response, 'name') == {'Bo': (2, 1), 'a<b': (2, 0), 'ann': (1, 0), None: (3, 0)}


async def test_a_pane_whose_counts_are_over_max_options_gets_no_list():
    """SPEC-M1.12, PRD-R8: a pane whose counts hold more groups than the bound is left out, though its list fits, and the
    other panes keep theirs. Catches counts that are cut at the bound, and counts over the cap that fail the answer."""
    capped = MongoTable('people', LISTED[:1] + LISTED[3:4], max_options=2)
    lists = {'name': [group('a', 1), group('b', 1)], 'active': [group(True, 2), group(False, 1)]}
    counts = {'name': [group('a', 1), group('b', 1), group('c', 1), group(None, 1)], 'active': [group(True, 1)]}
    db = database('sync', groups=answering(lists, counts))
    body = {'searchPanes': {'name': ['a'], 'active': ['true']}, 'searchPanesLast': 'active'}
    response = await fetch(capped, request('name', 'active', **body, **CASCADE), db)
    assert response.searchPanes is not None
    assert set(response.searchPanes.options) == {'active'}
    assert pane_options(response, 'active') == {'false': (1, 0), 'true': (2, 1)}


async def test_a_cached_list_is_read_once_per_scope_collection_and_database_and_counts_never_are():
    """SPEC-M1.13, SPEC-M1.12, PRD-C19: with an `OptionsCache` a second request makes no `aggregate` for the column and
    answers the same list; another scope, collection or database name reads its own; the counts of a cascade request are
    read on each request. Catches a cache that is ignored, a key that leaves out the scope or the collection or the
    database (one tenant's values shown to another), and counts served from the cache."""
    cache = OptionsCache(60)
    names = [Column('name', options=True)]
    mine, pets = (MongoTable(collection, names, options_cache=cache) for collection in ('people', 'pets'))
    db = database('sync', groups=answering(LIST_ANSWERS))
    sent: list[int] = []
    answers = []
    for table, handle, scope in [(mine, db, None), (mine, db, None), (mine, db, {'t': 2}), (pets, db, None)]:
        answers.append(await fetch(table, request('name', **PANES), handle, scope))
        sent.append(len(db.aggregates))
    other = database('sync', name='other', groups=answering(LIST_ANSWERS))
    await fetch(mine, request('name', **PANES), other)
    assert sent == [1, 1, 2, 3]
    assert len(other.aggregates) == 1
    assert answers[1].searchPanes == answers[0].searchPanes
    assert answers[0].searchPanes is not None
    assert pane_options(answers[1], 'name') == {'Bo': (2, 2), 'a<b': (2, 2), 'ann': (1, 1), None: (3, 3)}
    counted = database('sync', groups=answering(LIST_ANSWERS, {'name': [group('Bo', 1)]}))
    asked = request('name', searchPanes={'name': ['Bo']}, searchPanesLast='name', **CASCADE)
    asked_again = request(
        'name', search={'value': 'x'}, searchPanes={'name': ['Bo']}, searchPanesLast='name', **CASCADE
    )
    for params in (asked, asked_again):
        await fetch(MongoTable('people', names, options_cache=cache), params, counted, {'t': 3})
    assert len(counted.aggregates) == 3  # the list once, the counts of each request


class Hidden(TypeDecoder):
    """An app's decoder, which shows a text of the database as three stars."""

    bson_type = str  # pyright: ignore[reportAssignmentType, reportIncompatibleMethodOverride]  # as PyMongo's guide

    def transform_bson(self, value: Any) -> Any:
        return '***'


@MODES
async def test_a_cached_list_is_shared_only_by_databases_that_read_values_alike(mode: str):
    """PRD-C19: one client, one database and one collection, read with the codec options of two kinds of user, one of
    which hides names. Catches the names of the first shown to the second. Two handles with equal options share."""
    cached = MongoTable('people', [Column('name', options=True)], options_cache=OptionsCache(60))
    client = Database()  # any object a weak reference can follow
    hidden = CodecOptions(type_registry=TypeRegistry([Hidden()]))
    first = database(mode, codec_options=CodecOptions(), groups=answering({'name': [group('Ann', 1)]}))
    first.client = client  # type: ignore[attr-defined]
    for options, wanted in ((hidden, '***'), (CodecOptions(tz_aware=True), 'aware'), (CodecOptions(), 'Ann')):
        db = database(mode, codec_options=options, groups=answering({'name': [group(wanted, 1)]}))
        db.client = client  # type: ignore[attr-defined]
        assert pane_options(await fetch(cached, request('name', **PANES), first), 'name') == {'Ann': (1, 1)}
        assert pane_options(await fetch(cached, request('name', **PANES), db), 'name') == {wanted: (1, 1)}
        assert len(db.aggregates) == (wanted != 'Ann')


@MODES
@pytest.mark.parametrize('through', ['decoder', 'document class'])
async def test_a_list_that_a_decoder_of_the_apps_reads_is_not_kept(mode: str, through: str):
    """PRD-C19: a `TypeDecoder` or a `document_class` hides a value by who asks, under one client and one registry. Catches the first user's
    values shown to the second."""
    shown = ['Ann']

    class ByWhoAsks(Hidden):
        def transform_bson(self, value: Any) -> Any:
            return shown[0]

    class DocumentByWhoAsks(dict[str, Any]):
        pass

    options = CodecOptions(type_registry=TypeRegistry([ByWhoAsks()]))
    if through == 'document class':
        options = CodecOptions(document_class=DocumentByWhoAsks)
    cached = MongoTable('people', [Column('name', options=True)], options_cache=OptionsCache(60))
    client = Client()
    for shown[0] in ('Ann', '***'):
        db = database(mode, codec_options=options, groups=answering({'name': [group(shown[0], 1)]}))
        db.client = client  # type: ignore[attr-defined]
        assert pane_options(await fetch(cached, request('name', **PANES), db), 'name') == {shown[0]: (1, 1)}


@MODES
async def test_two_clients_share_a_list_and_a_total_under_one_namespace(mode: str):
    """PRD-C15: a key under a `cache_namespace` holds nothing of the client that made it. Catches a token of an object
    in it, by which a store that several processes share would answer none but the first."""
    cached = MongoTable(
        'people', [Column('name', options=True)], options_cache=OptionsCache(60), total_cache=TotalCache(60)
    )
    asked = []
    for _ in range(2):
        db = database(mode, groups=answering({'name': [group('Ann', 1)]}))
        await fetch(cached, request('name', search={'value': 'an'}, **PANES), db, cache_namespace='people-db')
        asked.append((len(db.aggregates), len(db.limits_counts())))
    assert asked == [(1, 1), (0, 0)]


async def test_a_word_that_a_request_repeats_is_sent_once():
    """PRD-F46, PRD-C17: 64 fixed searches of one text, or one word 16 times, ask what one asks. Catches each sent to
    the database, which reads every document's text again for each: 10 s instead of 0.2 s for 30,000 documents. The
    text a hook of the app's gave is compared as often as it was asked for, since a hook may give two values."""
    plain = [each for each in COLUMNS if each.search_value is None]
    found = []
    for text, fixed in (('an !be', []), ('an !be', [{'term': 'an !be'}] * 64), ('an !be an !be an', [])):
        db = database('sync')
        params = request(*(each.name for each in plain), search={'value': text, 'fixed': fixed})
        await fetch(MongoTable('people', plain), params, db)
        found.append(db.finds[0]['filter'])
    assert found[0] == found[1] == found[2]
    for text in ('an', 'an an'):
        db = database('sync')
        await fetch(MongoTable('people', plain), request(*(each.name for each in plain), search={'value': text}), db)
        found.append(db.finds[0]['filter'])
    assert found[3] == found[4]
    hooked = [Column('name', search_value=lambda text: text)]
    db = database('sync')
    await fetch(MongoTable('people', hooked), request('name', search={'value': 'an', 'fixed': [{'term': 'an'}]}), db)
    assert db.finds[0]['filter'] == {'$and': [{'name': {'$eq': 'an'}}, {'name': {'$eq': 'an'}}]}


async def test_a_column_a_request_names_a_thousand_times_has_its_list_four_times():
    """PRD-R8: each key a request makes up for one column got its own list and, with counts, its own `aggregate`: 1,000
    lists and 51 MB for a request of 35 KB. Catches a list, a pane's count or ColumnControl's list for every key."""
    db = database('sync', groups=answering({'name': [group('Bo', 1)]}))
    columns = [{'name': 'name', 'data': f'k{n}'} for n in range(1000)]
    params = parse_request(
        {'draw': 1, 'columns': columns, 'search': {'value': 'b'}, 'searchPanes_options': {'cascade': True}}
    )
    listed = MongoTable('people', [Column('name', options=True)], searchbuilder_options=True)
    answer = await fetch(listed, params, db)
    assert answer.searchPanes is not None
    assert answer.searchBuilder is not None
    assert list(answer.searchPanes.options or {}) == list(answer.searchBuilder.options) == ['k0', 'k1', 'k2', 'k3']
    assert len(db.aggregates) == 5  # the list, and four panes' counts
    named = [{'name': f'k{n}', 'data': 'name'} for n in range(1000)]
    answer = await fetch(listed, parse_request({'draw': 1, 'columns': named}), db)
    assert list(answer.columnControl or {}) == ['k0', 'k1', 'k2', 'k3']


@MODES
async def test_a_client_no_cache_can_follow_reads_its_own_lists_on_every_request(mode: str):
    """PRD-C15, PRD-C19: a client Python can hold no weak reference to (a stand-in of an app's own with `__slots__`)
    has no key in a cache, so with an `OptionsCache` each request reads its own lists. Catches two such clients sharing one
    entry, which shows one server's values to the other's users."""
    cached = MongoTable('people', [Column('name', options=True)], options_cache=OptionsCache(60))
    found = []
    for name in ('Ann', 'Bo'):
        db = database(mode, groups=answering({'name': [group(name, 1)]}))
        db.client = object()  # type: ignore[attr-defined]  # it takes no weak reference
        found.append(pane_options(await fetch(cached, request('name', **PANES), db), 'name'))
    assert found == [{'Ann': (1, 1)}, {'Bo': (1, 1)}]


async def test_the_last_panes_counts_keep_a_columncontrol_list_of_the_same_values():
    """PRD-F47, PRD-F45, PRD-R8: on a column that folds no case a pane's selection and ColumnControl's list of the same value
    are alike as filters. The pane `searchPanesLast` names is counted without its own selection and with the list, which
    is another filter of the request. Catches both left out, so that the pane counts rows the table does not show."""
    exact = MongoTable('people', [Column('name', fold_case=False, options=True)])
    db = database('sync', groups=answering(LIST_ANSWERS, {'name': [group('Bo', 2)]}))
    selected = {'searchPanes': {'name': ['Bo']}, 'searchPanesLast': 'name'}
    params = request('name', flags=columncontrol_list('name', ['Bo']), **selected, **CASCADE)
    response = await fetch(exact, params, db)
    listed = {'name': {'$in': ['Bo']}}
    assert db.finds[0]['filter'] == {'$and': [listed, listed]}
    assert pipelines(db)['name'] == [pipeline('name', 'string'), pipeline('name', 'string', [listed])]
    assert pane_options(response, 'name') == {'Bo': (2, 2), 'a<b': (2, 0), 'ann': (1, 0), None: (3, 0)}


async def test_a_refused_answer_reads_no_list_that_only_another_extension_would_show():
    """PRD-R8: of two request columns of one `name`, ColumnControl's lists hold the first alone, and a refused answer
    carries ColumnControl's lists only, so the second column's list is not read, though SearchPanes and SearchBuilder,
    which go by `data`, would list both. Catches an `aggregate` over a whole collection whose result no key carries."""
    listed = MongoTable('people', LISTED, searchbuilder_options=True)
    columns = [{'data': 'name', 'name': 'same'}, {'data': 'active', 'name': 'same'}]
    db = database('sync', groups=answering(LIST_ANSWERS))
    body = {'draw': 1, 'columns': columns, 'searchPanes': {'nope': ['x']}, **PANES}
    response = await fetch(listed, parse_request(body), db)
    assert response.errorCode == 'invalid_filter'
    assert list(pipelines(db)) == ['name']


@pytest.mark.parametrize('refusal', ['mistake', 'page_out_of_range'])
@MODES
async def test_a_refused_answer_carries_column_controls_lists_only_read_under_the_limits(mode: str, refusal: str):
    """SPEC-M1.11, PRD-R8: an answer without ColumnControl's key empties its list on the client, so a refusal carries it,
    read by one `aggregate` per column under the base filter and the scope, after the counts when the refusal has them;
    no SearchPanes or SearchBuilder list, and no second read for the other keys. Catches a refusal with no lists, one that
    reads the page's lists too, and a list read without the scope."""
    scope = {'team': 7}
    listed = MongoTable('people', LISTED, searchbuilder_options=True)
    db = database(mode, counter=lambda _: 7, groups=answering(LIST_ANSWERS, limits=1))
    if refusal == 'mistake':
        params = request(*LISTED_NAMES, searchPanes={'nope': ['x']}, **PANES)
        kinds = ['aggregate'] * 4
    else:
        columns = [{'data': name} for name in LISTED_NAMES]
        body = {'draw': 1, 'start': 0, 'length': -1, 'columns': columns, **PANES}
        params = parse_request(body, max_length=5)
        kinds = ['count', *['aggregate'] * 4]
    response = await fetch(listed, params, db, scope)
    assert response.errorCode == ('invalid_filter' if refusal == 'mistake' else 'page_out_of_range')
    assert [kind for kind, _ in db.calls] == kinds
    assert pipelines(db) == {field: [pipeline(field, kind, [scope])] for field, kind in LISTED_KINDS.items()}
    assert response.columnControl is not None
    assert set(response.columnControl) == set(LISTED_NAMES) - {'born'}
    assert (response.searchPanes, response.searchBuilder) == (None, None)


#: The hint of a list read in the collection's own order, and what `hints` records for an `aggregate` sent without one
NATURAL = {'$natural': 1}
NO_HINT = 'no hint'


def hints(db: Database) -> list[tuple[str, int, Any]]:
    """Each `aggregate` sent, in order, as the field it groups, the number of clauses its `$match` holds besides the two
    type tests (the limits, then the request's filters) and its `hint` option, `NO_HINT` when it has none, so that a
    `hint` of None is told from no `hint`."""
    return [
        (field_of(stages), len(stages[0]['$match']['$and']) - 2, options.get('hint', NO_HINT))
        for stages, options in zip(db.aggregates, db.aggregate_options, strict=True)
    ]


@pytest.mark.parametrize('cached', [False, True], ids=['no cache', 'an options cache'])
@MODES
async def test_a_list_with_no_clause_is_read_in_the_collections_natural_order(mode: str, cached: bool):
    """#478: with no base filter, no scope and no filter, each list's `aggregate` is hinted `{'$natural': 1}`: with an
    index on the listed field MongoDB's planner otherwise walks the whole index and fetches every document, 4 times
    slower than reading the collection. Catches a list sent without the hint, and a hint sent only for some
    extensions' lists or only without an `OptionsCache`."""
    listed = MongoTable(
        'people', LISTED, searchbuilder_options=True, options_cache=OptionsCache(60) if cached else None
    )
    db = database(mode, groups=answering(LIST_ANSWERS))
    await fetch(listed, request(*LISTED_NAMES, **PANES), db)
    assert hints(db) == [(field, 0, NATURAL) for field in LISTED_KINDS]


@pytest.mark.parametrize('cached', [False, True], ids=['no cache', 'an options cache'])
@pytest.mark.parametrize('limit', ['base_filter', 'scope'])
@MODES
async def test_a_list_under_a_limit_is_sent_without_a_hint(mode: str, limit: str, cached: bool):
    """#478: a list under the base filter or the scope is sent with no `hint`, so that the planner may read the limit
    by its index (5 to 20 times faster than reading the collection, as measured in the issue). Catches a hint sent on
    every list, one decided by the base filter alone (a tenant's scope then scans the whole collection), and a `hint`
    of None (PyMongo puts it into the command as a null hint)."""
    clause = {'team': 7}
    base = clause if limit == 'base_filter' else None
    cache = OptionsCache(60) if cached else None
    listed = MongoTable('people', LISTED, base_filter=base, searchbuilder_options=True, options_cache=cache)
    db = database(mode, groups=answering(LIST_ANSWERS, limits=1))
    await fetch(listed, request(*LISTED_NAMES, **PANES), db, clause if limit == 'scope' else None)
    assert hints(db) == [(field, 1, NO_HINT) for field in LISTED_KINDS]


@MODES
async def test_searchpanes_counts_under_the_requests_filters_are_sent_without_a_hint(mode: str):
    """#478: with `cascade` and a selection, and no base filter or scope, each pane's counts are read under the
    request's filters with no `hint`, though the lists beside them have no clause; two panes are selected, so that the
    one `searchPanesLast` names, counted without its own selection, still has a clause. Catches a hint decided by the limits
    (the base filter and the scope) instead of the clauses the `aggregate` holds."""
    selected = {'searchPanes': {'name': ['Bo'], 'active': ['true']}, 'searchPanesLast': 'active'}
    db = database(mode, groups=answering(LIST_ANSWERS, {'name': [group('Bo', 1)]}))
    await fetch(MongoTable('people', LISTED), request(*LISTED_NAMES, **selected, **CASCADE), db)
    counts = [(field, hint) for field, clauses, hint in hints(db) if clauses]
    assert counts == [(field, NO_HINT) for field in LISTED_KINDS]


# -- the declaration ---


@pytest.mark.parametrize('field', ['$where', 'a.$b', 'a..b', '.a'])
def test_a_field_mongodb_would_not_read_as_one_is_refused(field: str):
    """SPEC-M1.10: a part starting with `$` would be read as an operator, an empty part as no field. Catches a
    declaration that sends an operator where a field belongs."""
    with pytest.raises(SchemaError, match='does not read as a field'):
        MongoTable('people', [Column('name', field=field)])


def test_a_date_column_cannot_declare_options():
    """SPEC-M1.11: a date raises as on every backend, with the reason the shared check gives. Catches a table that lists
    values without the check, one that still refuses every `options=True` with its old message, and one that knows a
    date only by the text its own code holds, not by the equal text an app reads from a setting."""
    for day in ('date', json.loads('"date"')):
        with pytest.raises(SchemaError, match='declares options=True but is a date'):
            MongoTable('people', [Column('born', type=day, options=True)])


async def test_a_type_read_from_a_setting_is_the_type_of_that_name():
    """PRD-D7: an app may read a column's type from a setting or a file, which gives a text equal to the type's name and not
    the same object. Every request sends what it sends for the types written in the code. Catches a type known only
    by the text the library's own code holds: an empty text missed, a number searched as a date, a boolean searched."""

    def tables(read: Callable[[str], Any]) -> tuple[MongoTable, MongoTable]:
        kinds = ('string', 'number', 'date', 'boolean')
        return (
            MongoTable('people', [Column(kind, type=read(kind), options=kind != 'date') for kind in kinds]),
            MongoTable('people', [many(kind, type=read(kind), options=kind != 'date') for kind in kinds]),
        )

    names = ('string', 'number', 'date', 'boolean')
    bodies: list[dict[str, Any]] = [
        {'search': {'value': '7'}, **PANES},
        *(criterion(name, condition) for name in names for condition in ('null', '!null')),
    ]
    for written, read in zip(tables(str), tables(lambda kind: json.loads(json.dumps(kind))), strict=True):
        for body in bodies:
            sent = [database('sync'), database('sync')]
            for table_, db in zip((written, read), sent, strict=True):
                assert (await fetch(table_, request(*names, **body), db)).error is None
            assert sent[1].calls == sent[0].calls


def test_a_nan_or_an_infinity_is_listed_by_its_text():
    """SPEC-M1.11, PRD-R8: a double NaN and a Decimal128 NaN are one entry `NaN`, listed last of the numbers, before a
    text the field also holds, and an
    infinity is `Infinity` or `-Infinity`. Catches a number column holding one of them failing the whole request."""
    table_ = MongoTable('people', [Column('age', type='number', options=True)])
    groups = {
        'age': [
            group(float('nan'), 1),
            group(Decimal128('NaN'), 2),
            group(float('inf'), 3),
            group(Decimal128('-Infinity'), 4),
            group(5, 5),
            group('unknown', 6),
        ]
    }
    response = table_.fetch_sync(request('age', **PANES), Database(groups=answering(groups)))  # type: ignore[arg-type]
    told = {'-Infinity': (4, 4), '5': (5, 5), 'Infinity': (3, 3), 'NaN': (3, 3), 'unknown': (6, 6)}
    assert pane_options(response, 'age') == told
    assert response.searchPanes is not None
    listed = [entry.value for entry in response.searchPanes.options['age']]
    assert listed == ['-Infinity', '5', 'Infinity', 'NaN', 'unknown']


def test_numbers_merged_into_max_options_entries_keep_their_list():
    """SPEC-M1.11, PRD-R8: a number column reads three groups per entry, as an int, a double and a Decimal128 may hold
    one text; four groups that merge into two entries are a whole list under `max_options` 2, and the `$limit` is 8.
    Catches the cap counted on groups (no list for a column that fits)."""
    capped = MongoTable('people', [Column('age', type='number', options=True)], max_options=2)
    groups = {
        'age': [group(1.01, 1), group(Decimal128('1.01'), 2), group(1.02, 3), group(Decimal128('1.02'), 4)],
    }
    db = Database(groups=answering(groups))
    response = capped.fetch_sync(request('age', **PANES), db)  # type: ignore[arg-type]
    assert pane_options(response, 'age') == {'1.01': (3, 3), '1.02': (7, 7)}
    assert db.aggregates[0][-1] == {'$limit': 8}


@MODES
async def test_a_value_only_the_clients_codec_encodes_keys_the_caches(mode: str):
    """SPEC-M1.13: a scope or a base filter holding a UUID, which PyMongo sends under the client's
    `uuidRepresentation`, is encoded for the cache keys with the database's own codec options: the total cache and an
    option list answer, as the same table without them does. Catches a key encoded with bson's defaults, which refuse a
    native UUID and fail the request after its page was read."""
    codec = CodecOptions(uuid_representation=UuidRepresentation.STANDARD)
    owner = uuid.UUID(int=7)
    cached = MongoTable('people', COLUMNS, total_cache=TotalCache(60))
    listed = MongoTable('people', [Column('name', options=True)], base_filter={'tenant': owner})
    db = database(mode, codec_options=codec)
    filtered_request = request(*NAMES, column_search={'name': {'value': 'ann'}})
    assert (await fetch(cached, filtered_request, db, {'owner': owner})).errorCode is None
    assert (await fetch(listed, request('name'), db)).columnControl is not None
    kept = MongoTable(
        'people', [Column('name', options=True)], base_filter={'tenant': owner}, options_cache=OptionsCache(60)
    )
    for _ in range(2):
        assert (await fetch(kept, request('name'), db)).columnControl is not None
    assert len(db.aggregates) == 2  # one for `listed`, one for `kept`: its second answer came from the cache


# -- a ranked list of keys (PRD-F48, PRD-O9, #550) ---
# The reference property (tests/test_reference_mongodb.py) holds a list against the other filters, the list's order,
# a key listed twice or held by no row, an empty list, an applied order, each spelling of no order and a bounded count
# on a live server; tests/test_mongodb_live.py holds what MongoDB matches for each kind of key. These tests pin what is
# sent, and how the rows the stand-in gives are ranked.

#: A text key of 24 hex digits, in upper case: it binds as itself and as the ObjectId of that text (PRD-F48)
HEX = '507F1F77BCF86CD799439011'


def sent_keys(query: Mapping[str, Any], field: str = '_id') -> tuple[set[Any], list[Any]]:
    """The values of the one `$in` on ``field`` among the items of ``query``'s `$and` (`flat`), and the other items.
    The values are a set: the order of an `$in`'s values decides nothing."""
    parts = flat(query)
    listed = [
        part
        for part in parts
        if isinstance(part, dict)
        and set(part) == {field}
        and isinstance(part[field], dict)
        and set(part[field]) == {'$in'}
    ]
    assert len(listed) == 1, parts
    return set(listed[0][field]['$in']), [part for part in parts if part is not listed[0]]


def under_a_list(matches: int) -> Callable[[Mapping[str, Any]], int]:
    """A counter: ``matches`` for a count that holds an `$in` (the list's; no other filter of these tests holds one),
    else 40."""
    return lambda query: matches if "'$in'" in repr(query) else 40


@MODES
async def test_a_ranked_list_is_one_in_on_the_key_under_every_count_and_its_page_is_cut_from_the_ranked_matches(
    mode: str,
):
    """PRD-F48, PRD-O9: the list is one `$in` on the key's field (`_id` by default) in the `$and` beside the base
    filter and the scope, in the page's `find` and the filtered count, and not in the total's count; though it is the
    only filter, `recordsFiltered` is counted (PRD-C8's shortcut is not taken). With no order, the page's `find` reads
    every match (`skip` 0, `limit` 0: no limit) in the tie-breaker's order, with `_id` projected for the ranking though
    no column reads it, and the page is the window of the ranked rows; all rows (`length` -1) count first and read every
    match too. No row, nor the shape hook, sees `_id`. Catches a list left out of a count or put into the total's, the
    window sent as `skip` and `limit` (the page of the tie-breaker's order, then ranked), `_id: 0` kept (no key to rank
    by), the key leaking into the row, and all rows left in the tie-breaker's order."""
    base, scope = {'tenant': 'a'}, {'team': 7}
    seen: list[list[str]] = []

    def shape(row: dict[str, Any]) -> dict[str, Any]:
        seen.append(sorted(row))
        return row

    keyed = MongoTable(
        'people', [Column('name'), Column('age', type='number')], base_filter=base, row_hooks=RowHooks(shape=shape)
    )
    documents = [{'_id': key, 'name': name, 'age': key} for key, name in enumerate('abcd', 1)]
    db = database(mode, *documents, counter=under_a_list(4))
    response = await fetch(keyed, request('name', 'age', start=1, length=2), db, scope, **ranking([3, 1, 4, 2]))
    [find] = db.finds
    assert {key: value for key, value in find.items() if key != 'filter'} == {
        'projection': {'name': 1, 'age': 1, '_id': 1},
        'sort': [('_id', 1)],
        'skip': 0,
        'limit': 0,
    }
    assert sent_keys(find['filter']) == ({3, 1, 4, 2}, [base, scope])
    assert db.counts == [find['filter'], {'$and': [base, scope]}]
    assert (response.recordsTotal, response.recordsFiltered) == (40, 4)
    assert response.data == [{'name': 'a', 'age': 1}, {'name': 'd', 'age': 4}]
    assert seen == [['age', 'name']] * 2
    every = database(mode, *documents, counter=under_a_list(4))
    response = await fetch(keyed, request('name', 'age', start=1, length=-1), every, scope, **ranking([3, 1, 4, 2]))
    assert [kind for kind, _ in every.calls] == ['count', 'count', 'find']
    assert [(find['skip'], find['limit']) for find in every.finds] == [(0, 0)]
    assert [row['name'] for row in response.data] == ['a', 'd', 'b']


@MODES
async def test_with_an_applied_order_a_ranked_list_only_filters(mode: str):
    """PRD-O9: with an order, the list is the `$in` beside the request's filters and nothing else changes: the
    `find` sorts by the order and the key, pages by `skip` and `limit`, projects no `_id`, and the rows come as read.
    Catches the rows ranked against the user's order, and the page read whole when the order pages it."""
    db = database(mode, {'name': 'b'}, {'name': 'a'}, counter=under_a_list(5))
    params = request('name', start=1, length=2, order=[{'column': 0, 'dir': 'desc'}])
    response = await fetch(MongoTable('people', [Column('name')]), params, db, **ranking([1, 2, 3, 4, 5]))
    [find] = db.finds
    assert {key: value for key, value in find.items() if key != 'filter'} == {
        'projection': {'name': 1, '_id': 0},
        'sort': [('name', -1), ('_id', -1)],
        'skip': 1,
        'limit': 2,
    }
    assert sent_keys(find['filter']) == ({1, 2, 3, 4, 5}, [])
    assert [row['name'] for row in response.data] == ['b', 'a']


def test_a_text_key_of_24_hex_digits_binds_as_itself_and_its_object_id_and_any_other_key_as_it_is():
    """PRD-F48: on a key field of the app's own (`unique_key`), a text key of 24 hex digits is sent as the text, in the
    case given, and as the ObjectId of that text, so the two spellings `507F...` and `507f...` share one ObjectId; an
    ObjectId key, text that is no 24 hex digits, an int and a UUID (under a codec that encodes one) are sent as they
    are, an ObjectId without its text. Catches a hex key sent as one of its two forms only (no row of the other found),
    a key lowercased or otherwise folded, an ObjectId key also sent as its text, and the rule kept to `_id`."""
    other = ObjectId('65a1b2c3d4e5f60718293a4b')
    owner = uuid.UUID(int=7)
    keys = [HEX, HEX.lower(), other, HEX[:23], HEX + 'ab', 'g' + HEX[1:], 'z' * 24, 5, owner]
    codes = MongoTable('people', [Column('code'), Column('label')], unique_key='code')
    db = Database(codec_options=CodecOptions(uuid_representation=UuidRepresentation.STANDARD))
    response = codes.fetch_sync(request('code', 'label'), db, **ranking(keys))  # type: ignore[arg-type]
    assert response.error is None, response.error
    [find] = db.finds
    assert sent_keys(find['filter'], 'code') == (
        {HEX, HEX.lower(), ObjectId(HEX), other, HEX[:23], HEX + 'ab', 'g' + HEX[1:], 'z' * 24, 5, owner},
        [],
    )
    assert find['sort'] == [('code', 1)]


#: A table whose key has two columns
PAIR = MongoTable('people', [Column('a'), Column('b')], unique_key=('a', 'b'))
#: A table whose key is a column of several values
MANY_KEYED = MongoTable('people', [many('tags')], unique_key='tags')

#: What the message about a key of no key kind names besides its type: the kinds a key is (PRD-F48)
KEY_KINDS = ('ObjectId', 'UUID')


@dataclass(frozen=True)
class RankedMistake:
    """One of PRD-F48's mistakes of the app on MongoDB: the list, the table it is passed to, the exception, what its
    message names beside `ranked`, so that the app knows what to change, what it must not say (the key's value), and
    whether it is chained from the encoder's error."""

    keys: object
    error: type[Exception]
    named: tuple[str, ...]
    unsaid: tuple[str, ...] = ()
    on: MongoTable = table
    names: tuple[str, ...] = NAMES
    chained: bool = False


def kind_mistake(key: object, *unsaid: str) -> RankedMistake:
    """A list whose second key is ``key``, of no key kind: a `TypeError` naming its place, its type and the kinds."""
    return RankedMistake([1, key], TypeError, ('ranked[1]', type(key).__name__, *KEY_KINDS), unsaid)


def number_mistake(key: object, *unsaid: str) -> RankedMistake:
    """A list whose second key is ``key``, a number of no key kind, which rows of doubles and Decimal128s carry: a
    `TypeError` naming its place, its type and the fix, an int."""
    return RankedMistake([1, key], TypeError, ('ranked[1]', type(key).__name__, 'int(key)'), unsaid)


#: PRD-F48's mistakes of the app on MongoDB: the list's own (shared with SQL), a key of no key kind (each element type
#: PyMongo writes that is no ObjectId, text, whole number or UUID), a whole number past signed 64 bits, and a key the
#: database's codec options do not encode (text with a lone surrogate, a UUID under PyMongo's default representation)
RANKED_MONGO_MISTAKES = [
    pytest.param(RankedMistake({2, 1}, TypeError, ('set',)), id='a set, which is no sequence'),
    pytest.param(RankedMistake('12', TypeError, ('str',)), id='a str'),
    pytest.param(RankedMistake([1, None], TypeError, ('ranked[1]', 'None')), id='a None key'),
    pytest.param(number_mistake(7.25, '7.25'), id='a float'),
    pytest.param(number_mistake(5.0, '5.0'), id='a whole float, as a row of doubles carries it'),
    pytest.param(kind_mistake(True), id='a bool'),
    pytest.param(number_mistake(Decimal('7.25'), '7.25'), id='a Decimal'),
    pytest.param(number_mistake(Decimal128('7')), id='a Decimal128'),
    pytest.param(kind_mistake(b'ab'), id='bytes'),
    pytest.param(kind_mistake(Binary(uuid.UUID(int=7).bytes, 4)), id='a Binary'),
    pytest.param(kind_mistake(datetime(2024, 3, 5)), id='a datetime'),
    pytest.param(kind_mistake({'a': 1}), id='a document'),
    pytest.param(kind_mistake([1]), id='a list'),
    pytest.param(kind_mistake(Code('kept-secret'), 'kept-secret'), id='a Code, which MongoDB holds as JavaScript'),
    pytest.param(
        RankedMistake([1, 2**63], ValueError, ('ranked[1]', '-9223372036854775808', '9223372036854775807')),
        id='an int past signed 64 bits',
    ),
    pytest.param(
        RankedMistake([-(2**63) - 1], ValueError, ('ranked[0]', '9223372036854775807'), ('9223372036854775809',)),
        id='an int below signed 64 bits',
    ),
    pytest.param(
        RankedMistake(['ok', 'kept-secret\ud800'], ValueError, ('ranked[1]',), ('kept-secret', '\ud800'), chained=True),
        id='text with a lone surrogate',
    ),
    pytest.param(
        RankedMistake(
            [uuid.UUID(int=7)], ValueError, ('ranked[0]',), (str(uuid.UUID(int=7)), uuid.UUID(int=7).hex), chained=True
        ),
        id='a UUID under the default codec options',
    ),
    pytest.param(RankedMistake(list(range(257)), ValueError, ('256',)), id='257 keys'),
    pytest.param(
        RankedMistake([1], ValueError, ('unique_key=',), on=PAIR, names=('a', 'b')), id='a key of two columns'
    ),
    pytest.param(
        RankedMistake([1], ValueError, ('unique_key=', 'many=True'), on=MANY_KEYED, names=('tags',)),
        id='a key of several values',
    ),
]


@pytest.mark.parametrize('mistake', RANKED_MONGO_MISTAKES)
async def test_an_apps_mistake_in_a_ranked_list_raises_before_any_call_and_says_what_to_change(
    mistake: RankedMistake,
):
    """PRD-F48: each mistake of the app in a list raises `TypeError` or `ValueError` from `fetch_sync` and from `fetch`
    before any call to the database, with a message that names `ranked`, the key's place and the fix, never the key's
    value, and, for a key the codec options refuse, chained from the encoder's error. Catches a key of another kind
    sent (a float, a Decimal or a date the server compares by its own rules, a bool MongoDB never equals to 1), a
    number PyMongo fails to encode after the page was asked for, a UUID that fails in the driver, a refusal on one path
    only, an error the app cannot act on (no place, no kind), and the key quoted in the message (it may be the app's
    secret)."""
    synced_db, fetched_db = Database(), AsyncDatabase()
    params = request(*mistake.names)
    with pytest.raises(mistake.error) as synced:
        mistake.on.fetch_sync(params, synced_db, **ranking(mistake.keys))  # type: ignore[arg-type]
    with pytest.raises(mistake.error) as fetched:
        await mistake.on.fetch(params, fetched_db, **ranking(mistake.keys))  # type: ignore[arg-type]
    assert (synced_db.calls, fetched_db.calls) == ([], [])
    for raised in (synced, fetched):
        message = str(raised.value)
        assert 'ranked' in message, message
        assert [name for name in mistake.named if name not in message] == [], message
        assert [word for word in mistake.unsaid if word in message] == [], message
        if mistake.chained:
            assert isinstance(raised.value.__cause__, ValueError), repr(raised.value.__cause__)


class DecimalDecoded(TypeDecoder):
    """PyMongo's documented decoder of a Decimal128 as a `Decimal`: a key a document holds then reads as a type of the
    app's choice."""

    @property
    def bson_type(self) -> type:
        return Decimal128

    def transform_bson(self, value: Any) -> Any:
        return value.to_decimal()


class Stringified(dict[str, Any]):
    """A document class of the app's own that stores an ObjectId as its text as it is set, as an app may make its
    documents ready for JSON: the key a document holds changes as it is decoded."""

    def __setitem__(self, key: str, value: Any) -> None:
        super().__setitem__(key, str(value) if isinstance(value, ObjectId) else value)


def without_codec_options(db: Database) -> Database:
    """``db`` without PyMongo's `codec_options`, as a database of the app's own may be."""
    del db.codec_options
    return db


@MODES
async def test_a_ranked_list_needs_a_database_that_decodes_bson_into_pymongos_own_types(mode: str):
    """PRD-F48: a list is refused before any call when the database's codec options hold a `TypeDecoder` or a
    `document_class` of the app's own (a `ValueError` naming the way out, a database without it) and when the database
    has no `codec_options` (a `TypeError`); without a list each answers, as before, and PyMongo's own `SON` takes a
    list. Catches the rows ranked by what a decoder or a document class made of their keys (MEASURED on the builds
    before: the document matched for a key after every ranked row, the list's order lost, no error), defaults assumed
    for a database whose codec options cannot be read, and `codec_options` read for a request without a list."""
    decoding = CodecOptions(type_registry=TypeRegistry([DecimalDecoded()]))
    cases: list[tuple[Database, type[Exception], str]] = [
        (database(mode, codec_options=decoding), ValueError, 'type_registry=TypeRegistry()'),
        (database(mode, codec_options=CodecOptions(document_class=Stringified)), ValueError, 'document_class=dict'),
        (without_codec_options(database(mode)), TypeError, 'codec_options'),
    ]
    for db, error, named in cases:
        with pytest.raises(error) as raised:
            await fetch(table, request(*NAMES), db, **ranking([1, 2]))
        assert named in str(raised.value)
        assert db.calls == []
        assert (await fetch(table, request(*NAMES), db)).error is None
    son = database(mode, codec_options=CodecOptions(document_class=SON))
    assert (await fetch(table, request(*NAMES), son, **ranking([1, 2]))).error is None


#: Values a document's key may hold, as PyMongo decodes them: every kind a list ranks and many it cannot, numbers at
#: their edges (NaN, a signalling NaN, infinities, the largest exponents) and nested ones
KEY_VALUES = st.recursive(
    st.none()
    | st.booleans()
    | st.integers(-(2**63), 2**63 - 1)
    | st.integers(-(2**63), 2**63 - 1).map(Int64)
    | st.floats()
    | st.text(max_size=4)
    | st.binary(max_size=4)
    | st.binary(min_size=12, max_size=12).map(ObjectId)
    | st.uuids()
    | st.builds(Code, st.text(max_size=3))
    | st.integers(-(10**33), 10**33).map(lambda number: Decimal128(str(number)))
    | st.sampled_from(
        [
            Decimal128(text)
            for text in ('NaN', '-NaN', 'sNaN', 'Infinity', '-Infinity', '-0', '0E+6111', '5.000', '7E+0', '1E-6176')
        ]
        + [Decimal128('9.999999999999999999999999999999999E+6144'), Regex('a'), MinKey(), datetime(2024, 3, 5)]
    ),
    lambda children: st.lists(children, max_size=3) | st.dictionaries(st.text(max_size=2), children, max_size=2),
    max_leaves=6,
)


@given(st.lists(KEY_VALUES, max_size=6))
def test_reading_the_key_a_document_holds_never_fails_a_ranked_request(keys: list[Any]):
    """PRD-F48, PRD-O9: whatever the key the database matched holds, under a decimal context that traps
    `FloatOperation` and `Inexact`, the ranked page is answered and holds every document read, a row the list cannot
    rank after the ranked ones. Catches a read of the row's key that raises after the `find` (MEASURED on the build
    before: a double read through `Decimal` under the `FloatOperation` trap), and one that drops a row."""
    keyed = MongoTable('people', [Column('n', type='number')])
    documents = [{'_id': key, 'n': number} for number, key in enumerate(keys)]
    db = Database(documents, counter=under_a_list(len(documents)))
    with localcontext() as context:
        context.traps[FloatOperation] = context.traps[Inexact] = True
        response = keyed.fetch_sync(request('n', length=10), db, **ranking([7, 'x', 0, ObjectId(HEX)]))  # type: ignore[arg-type]
    assert sorted(row['n'] for row in response.data) == list(range(len(documents)))


def test_the_ranked_find_reads_the_whole_key_field_where_a_column_reads_a_part_of_it():
    """PRD-F48, PRD-O9: with a column reading `_id.x` and the default key `_id`, the ranked page's `find` reads the
    whole `_id` (MongoDB refuses `_id` beside `_id.x`), so a document whose `_id` is no sub-document still ranks, and the
    column reads its part from the whole field; with an order the projection is the columns' own. Catches the key
    read through the column's part only (a scalar `_id` then comes back without it and goes last) and a projection
    MongoDB refuses."""
    parts = MongoTable('people', [Column('x', field='_id.x'), Column('n', type='number')])
    db = Database([{'_id': 1, 'n': 1}, {'_id': {'x': 'b'}, 'n': 2}, {'_id': 3, 'n': 3}], counter=under_a_list(3))
    response = parts.fetch_sync(request('x', 'n'), db, **ranking([3, 1]))  # type: ignore[arg-type]
    assert db.finds[0]['projection'] == {'n': 1, '_id': 1}
    assert [(row['x'], row['n']) for row in response.data] == [(None, 3), (None, 1), ('b', 2)]
    ordered = Database(counter=under_a_list(3))
    parts.fetch_sync(request('x', 'n', order=[{'column': 1, 'dir': 'asc'}]), ordered, **ranking([3, 1]))  # type: ignore[arg-type]
    assert ordered.finds[0]['projection'] == {'_id.x': 1, 'n': 1}


#: PRD-C17's budget of conditions
BUDGET = 960


def test_each_ranked_key_takes_one_condition_of_the_budget_though_a_hex_key_sends_two_values():
    """PRD-C17, PRD-F48: beside 256 hex keys (each sent as its text and its ObjectId, and two repeated, which count
    once), a request of 704 conditions is answered, and one of 705 is answered `request_too_large` with no call; without
    the list the 705 are answered. Catches keys left out of the budget, a key counted by the values it sends (512), keys
    counted with their duplicates, and the budget counted after a call went out."""
    keys = [f'{number:024x}' for number in range(256)]
    keys += keys[:2]

    def wide(columns: int) -> tuple[MongoTable, DTParams]:
        names = [f'e{number}' for number in range(columns)]
        return MongoTable('people', [Column(name, field='name') for name in names]), request(
            *names, search={'value': 'ann'}
        )

    within_table, within = wide(BUDGET - 256)
    db = Database()
    assert within_table.fetch_sync(within, db, **ranking(keys)).errorCode is None  # type: ignore[arg-type]
    over_table, over = wide(BUDGET - 255)
    assert over_table.fetch_sync(over, Database()).errorCode is None  # type: ignore[arg-type]
    refused = Database()
    response = over_table.fetch_sync(over, refused, **ranking(keys))  # type: ignore[arg-type]
    assert (response.errorCode, response.data, refused.calls) == ('request_too_large', [], [])


def test_the_cap_of_256_keys_counts_each_key_as_passed_once():
    """PRD-F48: the cap counts the keys once duplicates are removed on the key as passed: 254 ints, the two spellings of
    one hex key and repeats are 256 keys and answered; one more int makes 257, refused with a `ValueError` naming 256.
    Catches the cap counted over the list as passed (a vector store's repeats refused), and duplicates removed on what
    a key is sent as, which takes `507F...` and `507f...` for one key and lets 257 through."""
    keys: list[object] = [*range(254), HEX, HEX.lower(), 3, HEX]
    assert table.fetch_sync(request(*NAMES), Database(), **ranking(keys)).error is None  # type: ignore[arg-type]
    with pytest.raises(ValueError, match='256'):
        table.fetch_sync(request(*NAMES), Database(), **ranking([*keys, 254]))  # type: ignore[arg-type]


#: A key's rows as the stand-in reads them, in the tie-breaker's order: each kind PyMongo decodes, labelled
MIXED_KEYS: list[dict[str, Any]] = [
    {'k': 1.5, 'label': 'fraction'},
    {'k': 1.25, 'label': 'lower-fraction'},
    {'k': True, 'label': 'bool'},
    {'k': 5.0, 'label': 'double'},
    {'k': Decimal128('7'), 'label': 'decimal'},
    {'k': Decimal128('0E+6111'), 'label': 'zero'},
    {'k': Decimal128('9000000000000000001'), 'label': 'nineteen-digits'},
    {'k': HEX, 'label': 'text'},
    {'k': [7], 'label': 'array'},
    {'k': {'a': 1}, 'label': 'document'},
    {'k': float('nan'), 'label': 'nan'},
    {'k': Decimal128('NaN'), 'label': 'decimal-nan'},
    {'k': float('inf'), 'label': 'infinity'},
    {'k': ObjectId(HEX), 'label': 'oid'},
]


@MODES
async def test_a_row_ranks_at_the_first_place_of_its_key_as_mongodb_found_it_equal_and_any_other_comes_last(mode: str):
    """PRD-O9, PRD-F48: each row is ranked by the key it holds as PyMongo decodes it: the Decimal128 `7` at the place of
    7, a zero of any exponent at the place of 0, one of 19 digits at the place of that int, the double 5.0 at the place of 5, the text and the ObjectId of one hex text at the place of the first key that
    holds either (the text, not the later ObjectId key), in the order read; a key that no listed key is (a fraction, a
    bool, whatever 1 equals in Python, an array, a document, a NaN, an infinity) comes after every ranked row in the order
    read, and none raises. Catches keys compared by Python's equality (the bool `True` ranked as 1), a fraction cut to
    the whole number listed first, each form of a key
    mapped to its last key (the ObjectId after the double), the ObjectId row mapped by no key, and a row's key that
    cannot be hashed or made an int (a list, a document, a NaN, an infinity) failing the request."""
    keyed = MongoTable('people', [Column('k'), Column('label')], unique_key='k')
    db = database(mode, *MIXED_KEYS, counter=under_a_list(len(MIXED_KEYS)))
    response = await fetch(
        keyed, request('k', 'label', length=20), db, **ranking([1, 7, HEX, 5, ObjectId(HEX), 0, 9 * 10**18 + 1])
    )
    assert response.error is None, response.error
    assert [row['label'] for row in response.data] == [
        'decimal',
        'text',
        'oid',
        'double',
        'zero',
        'nineteen-digits',
        'fraction',
        'lower-fraction',
        'bool',
        'array',
        'document',
        'nan',
        'decimal-nan',
        'infinity',
    ]
    assert [(find['sort'], find['skip'], find['limit']) for find in db.finds] == [([('k', 1)], 0, 0)]


@MODES
async def test_the_pages_of_a_bounded_count_are_the_first_matches_in_the_lists_order(mode: str):
    """PRD-O9, PRD-C20: bounded at 2, three keys that match answer `recordsFiltered` 2 and the key true, and the pages
    are the first two matches in the list's order: from `start` 0 the keys 3 and 1, from 1 the key 1, from 2 none, with
    no `find`. Each page that reads reads every match. Catches the bound taken in the tie-breaker's order (a `limit` of
    2, then ranked: 1 and 2), and the ranked rows past the bound answered."""
    documents = [{'_id': key, 'name': name} for key, name in enumerate('abc', 1)]
    answers: list[tuple[list[str], tuple[int, int, bool | None], list[tuple[int, int]]]] = []
    for start in (0, 1, 2):
        db = database(mode, *documents, counter=under_a_list(3))
        response = await fetch(bounded(2), request(*NAMES, start=start), db, **ranking([3, 1, 2]))
        counted = (response.recordsTotal, response.recordsFiltered, response.recordsFilteredBounded)
        answers.append(([row['name'] for row in response.data], counted, [(f['skip'], f['limit']) for f in db.finds]))
    assert answers == [
        (['c', 'a'], (40, 2, True), [(0, 0)]),
        (['a'], (40, 2, True), [(0, 0)]),
        ([], (40, 2, True), []),
    ]


def unordered_match(stages: list[dict[str, Any]]) -> str:
    """An option list's `aggregate` with the items of its `$match` in a fixed order: their order decides nothing."""
    items = sorted(map(repr, stages[0]['$match']['$and']))
    return repr([items, stages[1:]])


async def test_searchpanes_counts_are_read_under_a_ranked_list_and_totals_are_not():
    """PRD-F48, PRD-R8: in the cascade mode each pane's counts are read under the list beside the request's filters,
    the pane `searchPanesLast` names without its own selection but with the list, while each list (the totals) stays
    under the limits. Catches counts read without the list, the last pane's counts rebuilt without it, and totals cut by
    it."""
    selected = {'searchPanes': {'name': ['Bo'], 'active': ['true']}, 'searchPanesLast': 'active'}
    db = database('sync', groups=answering(LIST_ANSWERS, {'name': [group('Bo', 1)], 'active': [group(True, 1)]}))
    await fetch(MongoTable('people', LISTED), request(*LISTED_NAMES, **selected, **CASCADE), db, **ranking([1, 2]))
    [find] = db.finds
    keys, selections = sent_keys(find['filter'])
    assert (keys, len(selections)) == ({1, 2}, 2)
    whole = find['filter']['$and']
    without_active = [clause for clause in whole if 'active' not in clause]
    assert len(without_active) == 2
    for field, kind in LISTED_KINDS.items():
        counted = without_active if field == 'active' else whole
        assert {unordered_match(stages) for stages in pipelines(db)[field]} == {
            unordered_match(pipeline(field, kind)),
            unordered_match(pipeline(field, kind, counted)),
        }, field


async def test_searchpanes_counts_are_read_under_a_ranked_list_that_is_the_requests_only_filter():
    """PRD-F48, PRD-R8: in the cascade mode, with no selection and no search, the list alone makes the counts differ
    from the totals, so each pane's counts are read under it. Catches counts taken as the totals because the request
    itself filters nothing (the shortcut a request without a filter may take, which a list must not)."""
    db = database('sync', groups=answering(LIST_ANSWERS))
    await fetch(MongoTable('people', LISTED), request(*LISTED_NAMES, **CASCADE), db, **ranking([4, 2]))
    [find] = db.finds
    assert sent_keys(find['filter']) == ({4, 2}, [])
    for field, kind in LISTED_KINDS.items():
        assert {unordered_match(stages) for stages in pipelines(db)[field]} == {
            unordered_match(pipeline(field, kind)),
            unordered_match(pipeline(field, kind, find['filter']['$and'])),
        }, field


def test_two_ranked_lists_share_one_cached_total_and_each_is_counted():
    """PRD-F48, PRD-C8, PRD-C15: a list is a filter, so under a cached total its `recordsFiltered` is still counted,
    and no cache key holds it: a request without a list and two with different lists put one total, under one key.
    Catches a list's count answered by the cached total (40 where 2 match), and a total cached per list."""
    store = Store()
    cached = MongoTable('people', COLUMNS, total_cache=store)

    def counter(query: Mapping[str, Any]) -> int:
        return len(sent_keys(query)[0]) if "'$in'" in repr(query) else 40

    db = Database(counter=counter)
    answers = [
        cached.fetch_sync(request(*NAMES), db, cache_namespace='app', **extra)  # type: ignore[arg-type]
        for extra in ({}, ranking([2, 1]), ranking([5, 4, 3]))
    ]
    assert [(answer.recordsTotal, answer.recordsFiltered) for answer in answers] == [(40, 40), (40, 2), (40, 3)]
    assert store.puts == 1
    assert len(set(store.keys)) == 1


def test_two_ranked_lists_share_the_cached_option_lists():
    """PRD-F48, PRD-C19: in SearchPanes' default mode a second, different list is answered from the option lists the
    first cached, with no `aggregate` of its own, and the same lists. Catches a list in the options cache's key, which
    reads and caches the lists again for every list a vector store answers."""
    listing = MongoTable('people', [Column('name', options=True)], options_cache=OptionsCache(60))
    db = Database(groups=answering(LIST_ANSWERS))
    first = listing.fetch_sync(request('name', **PANES), db, cache_namespace='app', **ranking([1, 2]))  # type: ignore[arg-type]
    read = len(db.aggregates)
    other = listing.fetch_sync(request('name', **PANES), db, cache_namespace='app', **ranking([5, 4, 3]))  # type: ignore[arg-type]
    assert (read, len(db.aggregates)) == (1, 1)
    assert other.searchPanes == first.searchPanes


# -- an answer that must not be the wrong one ---


@MODES
async def test_a_text_that_a_hook_knows_no_value_for_finds_no_document(mode: str):
    """PRD-D15: a `search_value` that answers None says that no document holds the text. Breaks when None is sent, which
    MongoDB takes for a missing field."""
    hooked = MongoTable('people', [Column('name', search_value=lambda _: None)])
    either: list[dict[str, Any]] = [{'search': {'value': 'x'}}, {'column_search': {'name': {'multi_values': ['x']}}}]
    for asked in either:
        db = database(mode)
        await fetch(hooked, request('name', **asked), db)
        assert clauses(db) == [{'name': {'$in': []}}]


@MODES
async def test_a_whole_double_is_listed_in_every_digit(mode: str):
    """PRD-F47: a listed number is sent back as text and compared as the whole number it is. Breaks when a large double is
    listed by its shortest text, 1000000000000000100, which no document holds."""
    listed = MongoTable('people', LISTED)
    db = database(mode, groups=answering({'age': [group(1000000000000000128.0, 2), group(1e300, 1)]}))
    options = pane_options(await fetch(listed, request(*LISTED_NAMES, **PANES), db), 'age')
    assert options['1000000000000000128'] == (2, 2)
    asked = request(*LISTED_NAMES, searchPanes={'age': ['1000000000000000128']})
    db = database(mode)
    await fetch(listed, asked, db)
    assert clauses(db) == [{'age': {'$in': [1000000000000000128]}}]


@MODES
async def test_the_counts_of_values_that_a_collation_takes_for_one_go_to_the_listed_one(mode: str):
    """PRD-R8: where a collection's collation ignores case, a group is named by any of its spellings, and the counts may
    name another one than the list. Breaks when the two are compared here: the pane shows 0 beside a row that is there.
    The second read asks MongoDB, which knows the collation."""

    def answer(stages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if any('$set' in stage for stage in stages):
            return [group('LAB', 1)]
        return [group('lab', 1)] if len(stages[0]['$match']['$and']) > 2 else [group('LAB', 2)]

    listed = MongoTable('people', [Column('name', options=True), Column('age', type='number')])
    db = database(mode, groups=answer)
    asked = request('name', 'age', column_search={'age': {'value': '3'}}, **CASCADE)
    assert pane_options(await fetch(listed, asked, db), 'name') == {'LAB': (2, 1)}
    [renamed] = [stage['$set'] for stages in db.aggregates for stage in stages if '$set' in stage]
    assert renamed['_id']['$let']['vars'] == {'at': {'$indexOfArray': [{'$literal': ['LAB']}, '$_id']}}


@MODES
async def test_a_list_read_before_a_clear_is_not_kept_after_it(mode: str):
    """PRD-C19: breaks when a request that was reading a list as the app called `clear()` keeps the old one."""
    kept = OptionsCache(ttl=60)

    def answer(stages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if len(reads) == 0:
            kept.clear()
        reads.append(1)
        return [group('ann', 1)]

    reads: list[int] = []
    listed = MongoTable('people', [Column('name', options=True)], options_cache=kept)
    db = database(mode, groups=answer)
    for expected in (1, 2, 2):
        await fetch(listed, request('name', **PANES), db)
        assert len(reads) == expected
