"""The MongoDB backend (PRD-M1): the calls it makes on the database, and the rows it builds from the documents given.

A recording database stands in for the server and answers each `find` with the documents it was given and each
`count_documents` with a number it computes. It evaluates no filter: an emulator would repeat the code's own
assumptions, so these tests pin what is sent; whether MongoDB reads the documents as intended is what the measurements
named in `spec/api.md` (SPEC-M1.4, SPEC-M1.5) and the later live tests are for.
"""

from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal
import re
from typing import Any

from bson import Decimal128
from bson import ObjectId
from bson import Regex
import pytest

from datatables_backend import Column
from datatables_backend import DTParams
from datatables_backend import DTResponse
from datatables_backend import SchemaError
from datatables_backend import TotalCache
from datatables_backend import parse_request
from datatables_backend.mongodb import MongoTable

from .conftest import criterion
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


class Calls:
    """What the table asked of the database, in order, and the answers it was given."""

    def __init__(
        self, name: str, documents: Sequence[Mapping[str, Any]], counter: Callable[[Mapping[str, Any]], int]
    ) -> None:
        self.name = name
        self.documents = list(documents)
        self.counter = counter
        self.collections: list[str] = []
        self.calls: list[tuple[str, Any]] = []

    @property
    def finds(self) -> list[dict[str, Any]]:
        return [value for kind, value in self.calls if kind == 'find']

    @property
    def counts(self) -> list[Mapping[str, Any]]:
        return [value for kind, value in self.calls if kind == 'count']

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

    def count(self, query: Mapping[str, Any]) -> int:
        self.calls.calls.append(('count', query))
        return self.calls.counter(query)

    def count_documents(self, query: Mapping[str, Any]) -> int:
        return self.count(query)


class AsyncCursor:
    def __init__(self, documents: list[Mapping[str, Any]]) -> None:
        self.documents = documents

    async def to_list(self, length: int | None = None) -> list[Mapping[str, Any]]:
        assert length is None
        return self.documents


class AsyncCollection(Collection):
    """`find` is a plain call that returns a cursor, as PyMongo's is: awaiting it would fail."""

    def cursor(self) -> Any:
        return AsyncCursor(self.calls.documents)

    async def count_documents(self, query: Mapping[str, Any]) -> int:  # type: ignore[override]
        return self.count(query)


class Database(Calls):
    collection_type = Collection

    def __init__(
        self,
        documents: Sequence[Mapping[str, Any]] = (),
        *,
        name: str = 'dtb',
        counter: Callable[[Mapping[str, Any]], int] = no_search_counter,
    ) -> None:
        super().__init__(name, documents, counter)

    def __getitem__(self, collection: str) -> Collection:
        self.collections.append(collection)
        return self.collection_type(self)


class AsyncDatabase(Database):
    collection_type = AsyncCollection


def database(mode: str, *documents: Mapping[str, Any], **keywords: Any) -> Database:
    return (AsyncDatabase if mode == 'async' else Database)(documents, **keywords)


async def fetch(
    mongo: MongoTable, params: DTParams, db: Database, scope: Mapping[str, Any] | None = None
) -> DTResponse:
    if isinstance(db, AsyncDatabase):
        return await mongo.fetch(params, db, scope=scope)  # type: ignore[arg-type]
    return mongo.fetch_sync(params, db, scope=scope)  # type: ignore[arg-type]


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
    limit as a single batch and 0 as no limit. Catches the request's -1 passed on."""
    db = database(mode, counter=lambda _: 7)
    await fetch(table, request(*NAMES, start=2, length=-1), db)
    assert [kind for kind, _ in db.calls] == ['count', 'find']
    assert (db.finds[0]['skip'], db.finds[0]['limit']) == (2, 5)


@MODES
async def test_a_start_at_the_end_is_the_empty_page_with_no_find(mode: str):
    """SPEC-M1.8: with `start` at or past the filtered count the page is empty and the server is not asked for rows.
    Catches a `find` with a limit of 0 or a negative one."""
    db = database(mode, {'name': 'x'}, counter=lambda _: 7)
    response = await fetch(table, request(*NAMES, start=7, length=-1), db)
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
    await fetch(table, request(*NAMES), db, {})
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


# -- the clauses ---


async def filtered(mongo: MongoTable, mode: str = 'sync', **body: Any) -> list[Any]:
    db = database(mode)
    await fetch(mongo, request(*NAMES, **body), db)
    return clauses(db)


async def test_a_word_is_an_escaped_case_blind_regex_and_the_global_search_reaches_string_columns_only():
    """SPEC-M1.3: each word of the global search is an `$or` over the string columns, the words are joined by `$and`;
    a number, date or boolean column is not searched. Catches an unescaped word (a regex the client writes), a search
    that reaches the number column, and words joined by `$or`."""
    searched = MongoTable('people', COLUMNS[:5])
    assert await filtered(searched, search={'value': 'a.b c'}) == [
        {'$or': [{'name': rx('a.b')}, {'address.city': rx('a.b')}]},
        {'$or': [{'name': rx('c')}, {'address.city': rx('c')}]},
    ]


async def test_the_words_of_a_column_search_are_joined_by_and():
    """SPEC-M1.3: a column search with two words is one clause per word on that column."""
    assert await filtered(table, column_search={'name': {'value': 'a.b c'}}) == [{'name': rx('a.b')}, {'name': rx('c')}]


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


async def test_any_other_number_is_a_double_and_a_decimal128():
    """SPEC-M1.5: a fraction, or a whole number beyond int64, equals the double or the Decimal128 (`1.01` as a double is
    not the Decimal128 `1.01`, measured), and a range holds one branch per number type with an int bound kept an int.
    Catches a fraction sent as one type only, which finds half of the stored numbers, and a bound that is lost."""
    assert await filtered(table, **criterion('age', '=', '1.01')) == [{'age': {'$in': [1.01, Decimal128('1.01')]}}]
    beyond = 2**63
    assert await filtered(table, **criterion('age', '=', str(beyond))) == [
        {'age': {'$in': [float(beyond), Decimal128(str(beyond))]}}
    ]
    assert await filtered(table, **criterion('age', 'between', '1', '2.5')) == [
        {
            '$or': [
                {'age': {'$type': 'decimal', '$gte': 1, '$lte': Decimal128('2.5')}},
                {'age': {'$type': ['int', 'long', 'double'], '$gte': 1, '$lte': 2.5}},
            ]
        }
    ]
    below = -(2**63) - 1
    assert await filtered(table, **criterion('age', '=', str(below))) == [
        {'age': {'$in': [float(below), Decimal128(str(below))]}}
    ]
    assert await filtered(table, **criterion('age', '>', '2.5')) == [
        {
            '$or': [
                {'age': {'$type': 'decimal', '$gt': Decimal128('2.5')}},
                {'age': {'$type': ['int', 'long', 'double'], '$gt': 2.5}},
            ]
        }
    ]


async def test_a_number_of_more_than_34_digits_is_bounded_by_the_decimal128_next_to_it():
    """SPEC-M1.5: no Decimal128 equals it, so a lower bound is `$gte` the one above it and an upper bound `$lte` the one
    below it, each included. Catches a rounded bound that wrongly includes or excludes a stored number at the edge."""
    digits = '12345678901234567890123456789012345'
    below = Decimal128(Decimal('1234567890123456789012345678901234E1'))
    above = Decimal128(Decimal('1234567890123456789012345678901235E1'))
    assert await filtered(table, **criterion('age', '>=', digits)) == [
        {
            '$or': [
                {'age': {'$type': 'decimal', '$gte': above}},
                {'age': {'$type': ['int', 'long', 'double'], '$gte': float(digits)}},
            ]
        }
    ]
    assert await filtered(table, **criterion('age', '<=', digits)) == [
        {
            '$or': [
                {'age': {'$type': 'decimal', '$lte': below}},
                {'age': {'$type': ['int', 'long', 'double'], '$lte': float(digits)}},
            ]
        }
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


# -- what the table does not do yet ---


def test_a_list_of_values_is_refused_until_the_lists_come():
    """SPEC-M1.10: `options=True` on a column and `searchbuilder_options=True` on the table raise `SchemaError` when the
    table is built, not an answer without the lists that the client waits for (#460)."""
    with pytest.raises(SchemaError):
        MongoTable('people', [Column('name', options=True)])
    with pytest.raises(SchemaError):
        MongoTable('people', COLUMNS, searchbuilder_options=True)


@pytest.mark.parametrize('field', ['$where', 'a.$b', 'a..b', '.a'])
def test_a_field_mongodb_would_not_read_as_one_is_refused(field: str):
    """SPEC-M1.10: a part starting with `$` would be read as an operator, an empty part as no field. Catches a
    declaration that sends an operator where a field belongs."""
    with pytest.raises(SchemaError, match='does not read as a field'):
        MongoTable('people', [Column('name', field=field)])
