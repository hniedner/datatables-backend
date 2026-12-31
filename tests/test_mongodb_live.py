"""The MongoDB backend on a live server (SPEC-M1.15 to SPEC-M1.24): what the recording tests of `tests/test_mongodb.py`
assume about MongoDB, checked where it decides the answer. The reference property (`tests/test_reference_mongodb.py`)
covers the rules of the PRD; this module pins the server's own readings: the anchors of an exact match, case folding
beyond ASCII, numbers of two types, the order of an empty array, arrays in a list, a collection's collation, and the
text a word finds in a number or a date (PRD-F23), with values of another type and dates beyond Python's range,
what a filter on a column of several values (`many=True`, #489) finds in arrays and scalars, what the lists of such
a column count (#493), what a string column over ObjectIds shows, finds and lists (#526), and which rows a ranked list
of keys of each kind matches (PRD-F48, #550).

Runs only when DTB_MONGODB_URL names a server (`mongodb_live` in `tests/conftest.py`). The collections
`dtb_test_live` and `dtb_test_live_folded` of the database `dtb_test` are this module's own: dropped first and at the end.
One test switches on the database's profiler for its own request and reads `system.profile`, which it drops first; one
opens clients of its own that record each command they send.
"""

from collections.abc import Iterator
from datetime import datetime
from datetime import timedelta
import os
from typing import Any
import uuid

from bson import Binary
from bson import Code
from bson import CodecOptions
from bson import DatetimeMS
from bson import Decimal128
from bson import Int64
from bson import MaxKey
from bson import MinKey
from bson import ObjectId
from bson import Regex
from bson import Timestamp
from bson.binary import UuidRepresentation
from pymongo import AsyncMongoClient
from pymongo import MongoClient
from pymongo import monitoring
import pytest

from datatables_backend import Column
from datatables_backend import DTParams
from datatables_backend import DTResponse
from datatables_backend import parse_request
from datatables_backend.mongodb import MongoTable

from .conftest import MONGODB_DATABASE
from .conftest import MONGODB_URL
from .conftest import columncontrol
from .conftest import criterion
from .conftest import many
from .conftest import mongodb_live
from .conftest import ranking
from .conftest import request

pytestmark = mongodb_live()

COLLECTION = 'dtb_test_live'
FOLDED = 'dtb_test_live_folded'  # created with a case-insensitive default collation


@pytest.fixture(scope='module')
def database() -> Iterator[Any]:
    client: MongoClient[dict[str, Any]] = MongoClient(MONGODB_URL)
    db = client[MONGODB_DATABASE]
    try:
        for name in (COLLECTION, FOLDED):
            db.drop_collection(name)
        db.create_collection(FOLDED, collation={'locale': 'en', 'strength': 2})
        yield db
    finally:
        for name in (COLLECTION, FOLDED):
            db.drop_collection(name)
        client.close()


def holding(db: Any, *documents: dict[str, Any], collection: str = COLLECTION) -> Any:
    """``db`` with the collection holding exactly ``documents``, each given an `id` by its place."""
    db[collection].delete_many({})
    db[collection].insert_many([{'id': key, **document} for key, document in enumerate(documents, 1)])
    return db


def ids(table: MongoTable, db: Any, **body: Any) -> list[int]:
    """The ids of the page a request for the columns `id` and `v` answers."""
    return [row['id'] for row in table.fetch_sync(request('id', 'v', **body), db).data]


def test_the_server_is_the_version_the_leg_names(database: Any):
    """SPEC-M1.14: CI's leg runs the server it names (DTB_MONGODB_VERSION), so the measurements of this module hold for
    that version. Catches a tag that no longer names the digest's server."""
    wanted = os.environ.get('DTB_MONGODB_VERSION')
    if wanted is None:
        pytest.skip('DTB_MONGODB_VERSION is not set: no version is asked for')
    assert database.client.server_info()['version'] == wanted


KELVIN, LONG_S = chr(0x212A), chr(0x017F)
TEXT = MongoTable(COLLECTION, [Column('id', type='number'), Column('v')], unique_key='id')


def test_an_exact_match_and_ends_do_not_find_a_value_before_a_final_newline(database: Any):
    """SPEC-M1.15: `=` and `ends` anchor at the end of the whole string (`\\z`): `abc` does not find `abc` followed by a
    newline, which `^...$` and `\\Z` would. Catches an anchor that matches before a final newline."""
    db = holding(database, {'v': 'abc'}, {'v': 'abc\n'}, {'v': 'xabc'})
    assert ids(TEXT, db, **criterion('v', '=', 'ABC')) == [1]
    assert ids(TEXT, db, **criterion('v', 'ends', 'bc')) == [1, 3]
    assert ids(TEXT, db, **criterion('v', 'starts', 'ab')) == [1, 2]


def test_none_in_a_scope_shows_the_documents_without_a_tenant(database: Any):
    """PRD-F31, today's result: MongoDB reads `{'v': None}` as null or missing, so a user without a tenant sees what nobody
    owns, as docs/usage.md warns. Catches the warning going wrong."""
    db = holding(database, {'v': 'acme'}, {'v': None}, {})
    answer = TEXT.fetch_sync(request('id'), db, scope={'v': None})
    assert ([row['id'] for row in answer.data], answer.recordsTotal) == ([2, 3], 2)


def test_a_search_folds_letters_by_simple_case_folding(database: Any):
    """SPEC-M1.16: the `i` option folds a letter outside ASCII (`É` finds `é`) and by simple case folding (`k` finds the
    Kelvin sign, `s` the long s), but not to several letters (`ss` does not find `ß`) nor a dotted capital `İ` from
    `i`. Catches a server that folds otherwise than PRD section 5 states."""
    db = holding(database, {'v': 'café'}, {'v': KELVIN}, {'v': LONG_S}, {'v': 'straße'}, {'v': 'İ'}, {'v': 'plain'})
    assert ids(TEXT, db, search={'value': 'CAFÉ'}) == [1]
    assert ids(TEXT, db, **criterion('v', '=', 'k')) == [2]
    assert ids(TEXT, db, **criterion('v', '=', 's')) == [3]
    assert ids(TEXT, db, search={'value': 'strasse'}) == []
    assert ids(TEXT, db, **criterion('v', '=', 'i')) == []


NUMBERS = MongoTable(COLLECTION, [Column('id', type='number'), Column('v', type='number')], unique_key='id')


def test_a_fraction_finds_its_double_and_its_decimal128_and_nothing_it_only_rounds_to(database: Any):
    """SPEC-M1.17: `= 1.01` finds the double 1.01 and the Decimal128 `1.01`, which do not equal each other; `<= 1.01`
    finds both and not 1.02; `= 12345678901234567.89` finds neither the Decimal128 nor the int 12345678901234568 that
    its nearest double equals. Catches a number sent as one type, or a double compared with an exact type."""
    db = holding(
        database,
        {'v': 1.01},
        {'v': Decimal128('1.01')},
        {'v': 1.02},
        {'v': Decimal128('12345678901234568')},
        {'v': 12345678901234568},
        {'v': Decimal128('12345678901234567.89')},
    )
    assert ids(NUMBERS, db, **criterion('v', '=', '1.01')) == [1, 2]
    assert ids(NUMBERS, db, **criterion('v', '<=', '1.01')) == [1, 2]
    assert ids(NUMBERS, db, **criterion('v', '=', '12345678901234567.89')) == [6]
    assert ids(NUMBERS, db, **criterion('v', '=', '12345678901234568')) == [4, 5]


def test_an_empty_array_sorts_before_a_missing_value(database: Any):
    """SPEC-M1.18: MongoDB sorts an empty array before null and a missing field, and an array by its least element
    ascending: the stated exception to PRD-O2 for a field that holds arrays, which the table does not support. Pins the
    order the docs state."""
    db = holding(database, {'v': 'b'}, {}, {'v': []}, {'v': None}, {'v': ['a', 'c']})
    order = [{'column': 1, 'dir': 'asc'}]
    assert ids(TEXT, db, order=order) == [3, 2, 4, 5, 1]


LISTED = MongoTable(
    COLLECTION,
    [Column('id', type='number'), Column('v', field='a.b', options=True), Column('n', type='number', options=True)],
    unique_key='id',
)


def test_an_order_by_as_many_fields_as_the_library_sends_is_answered(database: Any):
    """PRD-C17: the server sorts by the 31 columns and the key that the library allows (tests/test_mongodb.py)."""
    names = [f'c{place}' for place in range(31)]
    db = holding(database, {'c30': 2}, {'c30': 1})
    mongo = MongoTable(COLLECTION, [Column('id'), *map(Column, names)], unique_key='id')
    order = [{'column': place, 'dir': 'asc'} for place in range(1, 32)]
    assert [row['id'] for row in mongo.fetch_sync(request('id', *names, order=order), db).data] == [2, 1]


def test_a_list_leaves_out_arrays_and_merges_a_number_of_three_types(database: Any):
    """SPEC-M1.11 on the server: a value reached through an array of sub-documents is in no entry, and an int 7, a
    double 7.0 and a Decimal128 `7` are one entry whose selection finds all three. Catches an array grouped as a value
    (an entry no selection finds) and one entry per number type."""
    db = holding(
        database,
        {'a': {'b': 'x'}, 'n': 7},
        {'a': [{'b': 'x'}, {'b': 'y'}], 'n': 7.0},
        {'a': {'b': 'y'}, 'n': Decimal128('7')},
    )
    names = ['id', 'v', 'n']
    answer = LISTED.fetch_sync(request(*names, searchPanes_options={'viewCount': True}), db)
    assert answer.searchPanes is not None
    lists = answer.searchPanes.options
    assert [(entry.value, entry.total) for entry in lists['v']] == [('x', 1), ('y', 1)]
    assert [(entry.value, entry.total) for entry in lists['n']] == [('7', 3)]
    assert LISTED.fetch_sync(request(*names, searchPanes={'n': ['7']}), db).recordsFiltered == 3


def test_a_list_with_no_clause_reads_the_collection_and_not_the_index_of_its_field(database: Any):
    """#478 on the server: with an index on a listed field and no base filter, scope or filter, the list's `aggregate`
    examines no index key: walking the whole index and fetching each document was 4.5 times slower than reading the
    collection. The profiler records the `aggregate` the table sent, so what is measured is the table's own read; the
    list is still right. Catches a hint the server ignores or reads otherwise, and a list read through the index."""
    db = holding(database, *({'v': f'v{key % 3}'} for key in range(20)))
    db[COLLECTION].create_index('v')
    table = MongoTable(COLLECTION, [Column('id', type='number'), Column('v', options=True)], unique_key='id')
    db.drop_collection('system.profile')
    db.command('profile', 2)
    try:
        answer = table.fetch_sync(request('id', 'v', searchPanes_options={'viewCount': True}), db)
    finally:
        db.command('profile', 0)
        db[COLLECTION].drop_index('v_1')
    aggregates = db['system.profile'].find({'ns': f'{db.name}.{COLLECTION}', 'command.aggregate': COLLECTION})
    [read] = [entry for entry in aggregates if '$cond' in repr(entry['command']['pipeline'])]  # not a count's
    assert (read['planSummary'], read['keysExamined']) == ('COLLSCAN', 0)
    assert answer.searchPanes is not None
    assert [(entry.value, entry.total) for entry in answer.searchPanes.options['v']] == [
        ('v0', 7),
        ('v1', 7),
        ('v2', 6),
    ]


#: The id is no number text a word could find: only `v` is searched
SEARCHED = MongoTable(
    COLLECTION, [Column('id', type='number', searchable=False), Column('v', type='number')], unique_key='id'
)
DATED = MongoTable(
    COLLECTION, [Column('id', type='number', searchable=False), Column('v', type='date')], unique_key='id'
)


def test_a_number_is_searched_as_the_text_mongodb_writes_for_it(database: Any):
    """SPEC-M1.19, PRD-F23: a word finds a number by `$toString`'s text, in the global and the column search: `7`
    finds the ints 7 and 17, the double 7.0 (`7`), a long 2**40 (`1099511627776`) and the double 17.5; `12.50` finds
    the Decimal128 `12.50` and not the double 12.5 (`12.5`), and `2.5` both; `1E+3` finds the Decimal128 `1E+3`, which
    `1000` does not, as it finds the Decimal128 `1000`; `nan` finds NaN, `INF` both infinities and `-inf` the negative
    one. Catches a number column left out of the global search, a column search that still reads one number (`12.50`
    would find the double, `1000` both Decimal128s), a text other than the server's (a double spelt `7.0`, a Decimal128
    without its trailing zeros or its exponent), and a word of `NaN` or `-Infinity` taken for one no number holds."""
    db = holding(
        database,
        {'v': 7},
        {'v': 17},
        {'v': 7.0},
        {'v': 2**40},
        {'v': 17.5},
        {'v': 12.5},
        {'v': Decimal128('12.50')},
        {'v': Decimal128('1E+3')},
        {'v': Decimal128('1000')},
        {'v': 25},
        {'v': float('nan')},
        {'v': float('inf')},
        {'v': float('-inf')},
    )
    assert ids(SEARCHED, db, search={'value': '7'}) == [1, 2, 3, 4, 5]
    assert ids(SEARCHED, db, column_search={'v': {'value': '7'}}) == [1, 2, 3, 4, 5]
    assert ids(SEARCHED, db, column_search={'v': {'value': '12.50'}}) == [7]
    assert ids(SEARCHED, db, search={'value': '2.5'}) == [6, 7]
    assert ids(SEARCHED, db, column_search={'v': {'value': '1E+3'}}) == [8]
    assert ids(SEARCHED, db, column_search={'v': {'value': '1000'}}) == [9]
    assert ids(SEARCHED, db, search={'value': 'nan'}) == [11]
    assert ids(SEARCHED, db, column_search={'v': {'value': 'INF'}}) == [12, 13]
    assert ids(SEARCHED, db, column_search={'v': {'value': '-inf'}}) == [13]


def test_a_date_is_searched_as_its_day_in_utc(database: Any):
    """SPEC-M1.20, PRD-F23: a word finds a date by its day `YYYY-MM-DD` in UTC, in the global and the column search:
    `2024-03` finds 2024-03-05T23:59:59 UTC, `03-05` finds that and 2023-03-05, and no word finds the time of day.
    Catches a date column left out of the global search, a column search that still reads one date term (`03-05` is
    none), a day taken in another zone (23:59:59 UTC is the next day east of UTC) and a date searched as its whole
    timestamp."""
    db = holding(
        database, {'v': datetime(2024, 3, 5, 23, 59, 59)}, {'v': datetime(2024, 4, 1)}, {'v': datetime(2023, 3, 5)}
    )
    assert ids(DATED, db, search={'value': '2024-03'}) == [1]
    assert ids(DATED, db, column_search={'v': {'value': '03-05'}}) == [1, 3]
    assert ids(DATED, db, search={'value': '59'}) == []


def test_columncontrol_contains_and_a_fixed_search_on_a_number_column_answer_as_its_column_search(database: Any):
    """SPEC-M1.21, PRD-F45, PRD-F46: ColumnControl's `contains` `7` and a column's fixed term `7` on a number column find
    7 and 17 by their text, as its column search does. Catches either read as one number, which finds 7 only."""
    db = holding(database, {'v': 7}, {'v': 17}, {'v': 25})
    assert ids(SEARCHED, db, flags=columncontrol('v', 'contains', '7')) == [1, 2]
    assert ids(SEARCHED, db, column_search={'v': {'fixed': [{'name': 'f', 'term': '7'}]}}) == [1, 2]


#: Values of another type in a declared number or date field: a string holding `17`, an array, a sub-document, a null
#: and a missing field
STRAYS: list[dict[str, Any]] = [{'v': 'text17'}, {'v': [17]}, {'v': {'a': 17}}, {'v': None}, {}]


@pytest.mark.parametrize(('table', 'value'), [(SEARCHED, 17), (DATED, datetime(2017, 7, 7))], ids=['number', 'date'])
def test_a_value_of_another_type_fails_nothing_no_word_finds_it_and_a_negated_word_keeps_it(
    database: Any, table: MongoTable, value: Any
):
    """SPEC-M1.22, PRD-F23, PRD-F37: in a number or a date field, a string `text17`, an array `[17]`, a sub-document,
    null and a missing field have no text: `17` finds the number 17 or the date 2017-07-07 only, without the query
    failing; `!17` leaves out that 17 or that date and keeps every one of them, and `!abc`, which no number's or date's
    text can hold, keeps all. Catches a `$toString` or `$dateToString` that reads such a value (`text17` found, or a
    query that fails: `$toString` of an array fails on 8.0, `$dateToString` of a non-date everywhere), a negated word
    that drops the documents with no text, and a negation of a word that matches nothing which drops documents."""
    db = holding(database, {'v': value}, *STRAYS)
    assert ids(table, db, search={'value': '17'}) == [1]
    assert ids(table, db, column_search={'v': {'value': '!17'}}) == [2, 3, 4, 5, 6]
    assert ids(table, db, column_search={'v': {'value': '!abc'}}) == [1, 2, 3, 4, 5, 6]


def milliseconds(moment: datetime) -> int:
    """``moment``, read as UTC, as a BSON date holds it: milliseconds since 1970."""
    return (moment - datetime(1970, 1, 1)) // timedelta(milliseconds=1)


DAY_MS = 86_400_000
#: BSON dates Python's datetime cannot hold: one in the year 10000, after 9999-12-31, and one in the year -10, before
#: 0001-01-01
AFTER_THE_LAST_DAY = DatetimeMS(milliseconds(datetime(9999, 12, 31)) + 200 * DAY_MS)
BEFORE_THE_FIRST_DAY = DatetimeMS(milliseconds(datetime(1, 1, 1)) - 4000 * DAY_MS)


def test_a_date_after_the_last_day_is_found_as_that_day_and_one_before_the_first_fails_nothing(database: Any):
    """SPEC-M1.23, PRD-F24: a stored date after 9999-12-31 is found by `9999-12-31`, and one before 0001-01-01 has no
    text, so `-` (in every day's text) does not find it and `!9999` keeps it; no query fails. The first and the last
    instant Python holds keep their own day. PyMongo cannot read the dates outside them back, so each request reads a
    page of one document that holds neither and counts the rest (`recordsFiltered`). Catches a `$dateToString` that is
    not guarded, which fails the whole query on a year outside 0 to 9999 (MEASURED on 9.0.9 and 8.0.40), a later date
    that is not counted as the last day, and a guard that also takes the first instant."""
    db = holding(
        database,
        {'v': datetime(9999, 12, 31, 12)},
        {'v': AFTER_THE_LAST_DAY},
        {'v': BEFORE_THE_FIRST_DAY},
        {'v': datetime(2024, 3, 5)},
        {'v': datetime(1, 1, 1)},
        {'v': datetime(9999, 12, 31, 23, 59, 59, 999000)},
    )

    def counted(order: str, **body: Any) -> tuple[int, list[int]]:
        answer = DATED.fetch_sync(request('id', 'v', length=1, order=[{'column': 0, 'dir': order}], **body), db)
        assert answer.error is None, answer.error
        return answer.recordsFiltered, [row['id'] for row in answer.data]

    assert counted('asc', search={'value': '9999-12-31'}) == (3, [1])
    assert counted('asc', search={'value': '0001-01-01'}) == (1, [5])
    assert counted('desc', column_search={'v': {'value': '-'}}) == (5, [6])
    assert counted('desc', column_search={'v': {'value': '!9999'}}) == (3, [5])


def test_a_collections_collation_decides_an_exact_match_that_does_not_fold(database: Any):
    """SPEC-M1.18: on a collection whose default collation ignores case, a column declared `fold_case=False` and a
    SearchPanes selection match `abc` and `ABC` alike, and its list holds one entry for both, as `fold_case` says
    ("as the column's collation decides"); a search folds either way. Catches a list and its selection that
    disagree."""
    table = MongoTable(
        FOLDED, [Column('id', type='number'), Column('v', fold_case=False, options=True)], unique_key='id'
    )
    db = holding(database, {'v': 'abc'}, {'v': 'ABC'}, {'v': 'x'}, collection=FOLDED)
    assert ids(table, db, **criterion('v', '=', 'abc')) == [1, 2]
    answer = table.fetch_sync(request('id', 'v', searchPanes_options={'viewCount': True}), db)
    assert answer.searchPanes is not None
    [entry, other] = answer.searchPanes.options['v']
    assert (entry.total, other.value) == (2, 'x')
    assert ids(table, db, searchPanes={'v': [entry.value]}) == [1, 2]


def test_the_counts_of_a_folded_collection_go_to_the_entry_of_the_list(database: Any):
    """PRD-R8: the list names `LAB` and `lab` by one of them, and the rows a filter leaves may hold the other alone.
    Breaks when the server does not find the listed spelling by the collation: a count of 0 beside a row that is there."""
    table = MongoTable(
        FOLDED,
        [Column('id', type='number'), Column('v', options=True), Column('n', type='number')],
        unique_key='id',
    )
    documents = [
        {'v': 'LAB', 'n': 1},
        {'v': 'lab', 'n': 2},
        {'v': 'Lab', 'n': 3},
        {'v': None, 'n': 3},
        {'v': 'x', 'n': 4},
    ]
    db = holding(database, *documents, collection=FOLDED)
    for n, counts in ((1, (1, 0, 0)), (2, (1, 0, 0)), (3, (1, 0, 1)), (4, (0, 1, 0))):
        asked = request('id', 'v', 'n', searchPanes_options={'cascade': True}, column_search={'n': {'value': str(n)}})
        answer = table.fetch_sync(asked, db)
        assert answer.searchPanes is not None
        entries = {(entry.value or '').lower(): (entry.total, entry.count) for entry in answer.searchPanes.options['v']}
        assert entries == {'lab': (3, counts[0]), 'x': (1, counts[1]), '': (1, counts[2])}, n


@pytest.mark.parametrize('many', [False, True])
def test_a_large_whole_double_is_found_by_the_entry_of_its_list(database: Any, many: bool):
    """PRD-F47: 1000000000000000128 stored as a double. Breaks when the list names it by its shortest text, which no
    document holds, also in an array."""
    declared: dict[str, Any] = {'many': True} if many else {}
    table = MongoTable(
        COLLECTION, [Column('id', type='number'), Column('v', type='number', options=True, **declared)], unique_key='id'
    )
    whole = 1000000000000000128
    held = [float(whole), whole + 1, 0.5]
    db = holding(database, *({'v': [each] if many else each} for each in held))
    answer = table.fetch_sync(request('id', 'v', searchPanes_options={'viewCount': True}), db)
    assert answer.searchPanes is not None
    values = [entry.value for entry in answer.searchPanes.options['v']]
    assert values == ['0.5', str(whole), str(whole + 1)]
    assert [ids(table, db, searchPanes={'v': [value]}) for value in values] == [[3], [1], [2]]


# -- a column of several values (`many=True`, #489) ---


def many_table(kind: Any = None) -> MongoTable:
    """`id` and a column `v` of several values of ``kind`` (a string when None), built when a test runs: a table
    without `many` then fails that test at `many`, not the module's collection."""
    return MongoTable(
        COLLECTION, [Column('id', type='number', searchable=False), many('v', type=kind)], unique_key='id'
    )


def test_a_word_an_exact_value_and_a_list_find_a_document_when_any_element_matches(database: Any):
    """SPEC-D24.7, #489: on a string column of several values a word, `=`, `starts`, `ends`, a `multi_values` list and a
    SearchPanes selection find a document when any element matches, in any case where the scalar column folds, and a
    scalar is an array of one (`RED`); `[]` and a missing field match none. Catches a filter that reads the array as one
    value, and one that reads arrays only (`$elemMatch` alone, which matches no scalar)."""
    db = holding(database, {'v': ['Red', 'blue']}, {'v': ['green']}, {'v': 'RED'}, {'v': []}, {}, {'v': ['reddish']})
    table = many_table()
    assert ids(table, db, search={'value': 'red'}) == [1, 3, 6]
    assert ids(table, db, column_search={'v': {'value': 'BLU'}}) == [1]
    assert ids(table, db, **criterion('v', '=', 'red')) == [1, 3]
    assert ids(table, db, **criterion('v', 'starts', 'GR')) == [2]
    assert ids(table, db, **criterion('v', 'ends', 'dish')) == [6]
    assert ids(table, db, column_search={'v': {'multi_values': ['BLUE', 'green']}}) == [1, 2]
    assert ids(table, db, searchPanes={'v': ['green']}) == [2]


def test_a_negation_keeps_a_document_none_of_whose_elements_match_and_a_missing_field(database: Any):
    """SPEC-D24.8, #489, PRD-F37: `!word`, `!=` and `!contains` on a string column of several values keep a document
    none of whose elements match, `[]` and a missing field among them, and drop one with a single matching element.
    Catches a negation of each element (`$not` inside `$elemMatch`, which keeps `['Red', 'blue']` by `blue` and drops
    `[]`), and one that drops the documents with no value."""
    db = holding(database, {'v': ['Red', 'blue']}, {'v': ['green']}, {'v': 'RED'}, {'v': []}, {}, {'v': ['reddish']})
    table = many_table()
    assert ids(table, db, column_search={'v': {'value': '!red'}}) == [2, 4, 5]
    assert ids(table, db, **criterion('v', '!=', 'red')) == [2, 4, 5, 6]
    assert ids(table, db, **criterion('v', '!contains', 'blu')) == [2, 3, 4, 5, 6]


def test_empty_is_a_field_with_no_element_that_is_not_empty(database: Any):
    """SPEC-D24.9, #489, PRD-F26: "empty" on a string column of several values finds a missing field, null, `[]`, an array of `''`
    only and the scalar `''`, and not `['', 'a']`; `!null` finds the rest; a list's empty entry finds what `null` does,
    beside its values. Catches `$in: [None, '']`, which finds `['', 'a']` by its `''` and misses `[]`, a not-empty that
    keeps `[]`, and a scalar left out of either."""
    db = holding(
        database,
        {'v': ['', '']},
        {'v': ['', 'a']},
        {'v': []},
        {'v': None},
        {},
        {'v': ''},
        {'v': 'a'},
        {'v': ['b', 'c']},
    )
    table = many_table()
    assert ids(table, db, **criterion('v', 'null')) == [1, 3, 4, 5, 6]
    assert ids(table, db, **criterion('v', '!null')) == [2, 7, 8]
    assert ids(table, db, column_search={'v': {'multi_values': ['', 'C']}}) == [1, 3, 4, 5, 6, 8]


def test_a_number_range_holds_on_one_element_and_an_exact_number_on_any(database: Any):
    """SPEC-D24.10, #489: on a number column of several values `between` finds a document when one element is within
    both bounds ([1, 10] is not between 4 and 6), with whole and fractional bounds; a fractional bound compares each
    element with the branch of its own type ([0, 1.01] is not above 1.01: its int is no double, its double is not
    above); `=`, a list and a column search find a document when any element equals the number (`5` does not find 15);
    `!between` keeps the documents with no element within the bounds; the scalar 5 is an array of one. Catches bounds
    that two elements meet apart, a type test met by one element and a bound by another, and a column search read as
    text."""
    db = holding(
        database,
        {'v': [1, 10]},
        {'v': [5]},
        {'v': 5},
        {'v': [1, 5.5]},
        {'v': [Decimal128('4.5'), 100]},
        {'v': []},
        {},
        {'v': [3, 7]},
        {'v': [Decimal128('1'), 6.0]},
        {'v': [15]},
        {'v': [0, 1.01]},
    )
    table = many_table('number')
    assert ids(table, db, **criterion('v', 'between', '4', '6')) == [2, 3, 4, 5, 9]
    assert ids(table, db, **criterion('v', 'between', '1.5', '5.25')) == [2, 3, 5, 8]
    assert ids(table, db, **criterion('v', '>', '1.01')) == [1, 2, 3, 4, 5, 8, 9, 10]
    assert ids(table, db, **criterion('v', '!between', '4', '6')) == [1, 6, 7, 8, 10, 11]
    assert ids(table, db, **criterion('v', '=', '5.5')) == [4]
    assert ids(table, db, column_search={'v': {'multi_values': ['7', '100']}}) == [5, 8]
    assert ids(table, db, column_search={'v': {'value': '5'}}) == [2, 3]


def test_a_day_holds_on_one_element_of_a_date_column_of_several_values(database: Any):
    """SPEC-D24.11, #489: on a date column of several values `=` a day and `between` two days find a document when one
    element is within the span (2024-03-01 and 2024-03-10 together are not on 2024-03-05), a scalar date is an array of
    one, and a column search takes one day. Catches a span whose start and end two elements meet apart."""
    db = holding(
        database,
        {'v': [datetime(2024, 3, 1), datetime(2024, 3, 10)]},
        {'v': [datetime(2024, 3, 5)]},
        {'v': datetime(2024, 3, 5)},
        {'v': []},
        {},
        {'v': [datetime(2024, 3, 5, 23, 59, 59)]},
    )
    table = many_table('date')
    assert ids(table, db, **criterion('v', '=', '2024-03-05')) == [2, 3, 6]
    assert ids(table, db, **criterion('v', 'between', '2024-03-04', '2024-03-06')) == [2, 3, 6]
    assert ids(table, db, column_search={'v': {'value': '2024-03-01'}}) == [1]


# -- the lists of a column of several values (#493) ---


def listed_many(kind: Any = None) -> MongoTable:
    """`id`, a plain string column `name` and a listed column `v` of several values of ``kind`` (a string when None),
    with SearchBuilder's lists on; built when a test runs, as `many_table` is."""
    return MongoTable(
        COLLECTION,
        [Column('id', type='number', searchable=False), Column('name'), many('v', type=kind, options=True)],
        unique_key='id',
        searchbuilder_options=True,
    )


def entries(table: MongoTable, db: Any, **body: Any) -> dict[str | None, tuple[int, int]]:
    """The SearchPanes list of `v` as `{value: (total, count)}`, the empty entry's value None."""
    answer = table.fetch_sync(request('id', 'name', 'v', **body), db)
    assert answer.error is None, answer.error
    assert answer.searchPanes is not None, 'the answer carries no SearchPanes lists'
    return {entry.value: (entry.total, entry.count) for entry in answer.searchPanes.options['v']}


def selected(table: MongoTable, db: Any, value: str | None) -> int:
    """The documents a SearchPanes selection of ``value`` on `v` finds (`recordsFiltered`)."""
    return table.fetch_sync(request('id', 'name', 'v', searchPanes={'v': [value]}), db).recordsFiltered


def test_a_document_counts_once_for_each_distinct_element_and_a_scalar_is_one_element(database: Any):
    """SPEC-D24.13: PRD-D24, PRD-R8, #493: a list of a string column of several values has one entry per distinct element, and an
    entry's total is the documents that selecting it finds: `['a', 'a']` counts once, the scalar `'a'` is an element,
    and the totals add up to more than the documents. ColumnControl's and SearchBuilder's lists are those entries.
    Catches elements counted one by one (`a` 4, `b` 3: no de-duplication per document), a list that leaves out the
    arrays (the pipeline of a column of one value: `a` 1), and a scalar left out of the elements."""
    db = holding(database, {'v': ['a', 'a']}, {'v': ['a', 'b']}, {'v': 'a'}, {'v': ['b', 'b', 'c']})
    table = listed_many()
    assert entries(table, db, searchPanes_options={'viewCount': True}) == {'a': (3, 3), 'b': (2, 2), 'c': (1, 1)}
    assert [selected(table, db, value) for value in ('a', 'b', 'c')] == [3, 2, 1]
    answer = table.fetch_sync(request('id', 'name', 'v'), db)
    assert answer.columnControl is not None
    assert [option.value for option in answer.columnControl['v']] == ['a', 'b', 'c']
    assert answer.searchBuilder is not None
    assert [option.value for option in answer.searchBuilder.options['v']] == ['a', 'b', 'c']


def test_numbers_of_three_types_in_one_document_are_one_element(database: Any):
    """SPEC-D24.14: PRD-D24, PRD-R8, #493: on a number column of several values the elements are merged as a list of one value
    merges them (SPEC-M1.11) before they are counted, per document: `[1, 1.0, Decimal128('1')]` counts once in `1`, and
    `[1.01, Decimal128('1.01')]`, a double and a Decimal128 MongoDB does not call equal, once in `1.01`; each total is
    what selecting it finds. Catches a document de-duplicated by MongoDB's equality alone (`1.01` 2: the double and
    the Decimal128 grouped apart, then merged by their text), and elements counted one by one (`1` 4)."""
    db = holding(
        database,
        {'v': [1, 1.0, Decimal128('1')]},
        {'v': [1.01, Decimal128('1.01')]},
        {'v': [Decimal128('1.0'), 2]},
        {'v': 7},
        {'v': [7.0]},
    )
    table = listed_many('number')
    assert entries(table, db, searchPanes_options={'viewCount': True}) == {
        '1': (2, 2),
        '1.01': (1, 1),
        '2': (1, 1),
        '7': (2, 2),
    }
    assert [selected(table, db, value) for value in ('1', '1.01', '2', '7')] == [2, 1, 1, 2]


def test_empty_elements_are_dropped_and_the_empty_entry_is_the_documents_with_no_element(database: Any):
    """SPEC-D24.15: PRD-D24, PRD-F26, PRD-R8, #493: empty elements are dropped before the elements are counted, so `['', 'a']` and
    `['a', None]` are in `a` and not in the empty entry, and no entry is `''`; the empty entry is exactly the documents
    PRD-D24 calls empty (`['', '']`, `[]`, `[None]`, null, a missing field and the scalar `''`), what selecting it
    finds. Catches an empty element grouped as the empty entry (a document in both `a` and the empty entry), an empty
    array that `$unwind` drops from the empty entry, and an empty entry that is not what its selection finds."""
    db = holding(
        database,
        {'v': ['', 'a']},
        {'v': ['', '']},
        {'v': []},
        {'v': None},
        {},
        {'v': ''},
        {'v': ['a', None]},
        {'v': [None]},
    )
    table = listed_many()
    assert entries(table, db, searchPanes_options={'viewCount': True}) == {'a': (2, 2), None: (6, 6)}
    assert [selected(table, db, value) for value in ('a', None)] == [2, 6]
    answer = table.fetch_sync(request('id', 'name', 'v'), db)
    assert answer.columnControl is not None
    assert [option.value for option in answer.columnControl['v']] == ['a', '']


def test_cascade_and_view_total_counts_count_each_document_once_under_the_requests_filters(database: Any):
    """SPEC-D24.16: PRD-R8, PRD-D24, #493: the counts of the cascade and the view-total mode are the documents under the request's
    filters, each once per distinct element: under `name` = `x` `a` counts 2 (`['a', 'a']` once) and `c` 0; under the
    pane's own selection `a`, `b` counts the 1 document that holds both, which a column of one value never has. The
    totals stay the whole collection's. Catches counts read without the request's filters (each count its total), and
    counts that count each element (`a` 3)."""
    db = holding(
        database,
        {'name': 'x', 'v': ['a', 'b']},
        {'name': 'x', 'v': ['a', 'a']},
        {'name': 'y', 'v': ['b', 'c']},
        {'name': 'x', 'v': []},
    )
    table = listed_many()
    cascade = {'searchPanes_options': {'viewCount': True, 'cascade': True}}
    assert entries(table, db, column_search={'name': {'value': 'x'}}, **cascade) == {
        'a': (2, 2),
        'b': (2, 1),
        'c': (1, 0),
        None: (1, 1),
    }
    view_total = {'searchPanes_options': {'viewCount': True, 'viewTotal': True}}
    assert entries(table, db, searchPanes={'v': ['a']}, **view_total) == {
        'a': (2, 2),
        'b': (2, 1),
        'c': (1, 0),
        None: (1, 0),
    }


OBJECT_ID = '65a1b2c3d4e5f60718293a4b'
IDS = MongoTable(COLLECTION, [Column('id', type='number'), Column('v', options=True)], unique_key='id')


def test_a_string_column_over_object_ids_shows_and_sorts_them_and_no_text_condition_or_list_reads_them(database: Any):
    """SPEC-M1.24 (#526): a string column over a field of ObjectIds shows each as its text and sorts by the field (an
    ObjectId after every string, as MongoDB orders types), but its text conditions are `$regex`, which matches strings
    only, and its lists read strings only: `=` and contains find the string `65a1...` and not the ObjectId of the same
    hex, and the list holds the string alone. docs/databases.md states this as not supported. Catches a server that
    matches a `$regex` on an ObjectId, which would make the statement false, and a change that shows or sorts such a
    column otherwise."""
    db = holding(database, {'v': ObjectId(OBJECT_ID)}, {'v': OBJECT_ID}, {'v': 'zz'})
    shown = IDS.fetch_sync(request('id', 'v', order=[{'column': 1, 'dir': 'desc'}]), db)
    assert shown.errorCode is None
    assert {row['id']: row['v'] for row in shown.data} == {1: OBJECT_ID, 2: OBJECT_ID, 3: 'zz'}
    assert [row['id'] for row in shown.data] == [
        1,
        3,
        2,
    ]  # descending: the ObjectId first, as MongoDB sorts it after every string
    assert ids(IDS, db, **criterion('v', '=', OBJECT_ID)) == [2]
    assert ids(IDS, db, search={'value': '65a1'}) == [2]
    listed = IDS.fetch_sync(request('id', 'v', searchPanes_options={'viewCount': True}), db)
    assert listed.searchPanes is not None
    assert [entry.value for entry in listed.searchPanes.options['v']] == [OBJECT_ID, 'zz']
    assert [entry.total for entry in listed.searchPanes.options['v']] == [1, 1]
    hooked = MongoTable(
        COLLECTION, [Column('id', type='number'), Column('v', search_value=as_object_id)], unique_key='id'
    )
    assert ids(hooked, db, **criterion('v', '=', OBJECT_ID)) == [1]  # the way out docs/databases.md names


def as_object_id(text: str) -> object:
    """A `search_value` hook: a 24-digit hex text as the ObjectId it writes, any other text as it is."""
    return ObjectId(text) if ObjectId.is_valid(text) else text


# -- a ranked list of keys (PRD-F48, PRD-O9, #550) ---
# The invariant: a key ranks the row the database matched for it at its place, or is refused before any command. The
# walk holds it for every BSON type a key field can hold, with the keys in the form the rows carry them; the tests after
# it hold a key field of mixed types, a collection's collation and the default key `_id`.

#: A table keyed by a field `k` of its own, beside a `label`; `k` is shown as the table answers it, the form a list takes
KEYED = MongoTable(COLLECTION, [Column('k'), Column('label')], unique_key='k')
#: The codec options under which PyMongo encodes and decodes a `uuid.UUID` as binary data of subtype 4
STANDARD: CodecOptions[dict[str, Any]] = CodecOptions(uuid_representation=UuidRepresentation.STANDARD)
UUIDS = [
    uuid.UUID('0a1b2c3d-4e5f-4a6b-8c7d-9e0fa1b2c3d4'),
    uuid.UUID('f0e1d2c3-b4a5-4968-8776-655443322110'),
    uuid.UUID('7c6b5a49-3827-4165-a4b3-c2d1e0f9a8b7'),
]
#: The outcome of a list that ranks every row it lists, in the list's order
RANKS = 'ranks'


class Commands(monitoring.CommandListener):
    """The names of the commands a client sends, as each starts."""

    def __init__(self) -> None:
        self.names: list[str] = []

    def started(self, event: monitoring.CommandStartedEvent) -> None:
        self.names.append(event.command_name)

    def succeeded(self, event: monitoring.CommandSucceededEvent) -> None:
        pass

    def failed(self, event: monitoring.CommandFailedEvent) -> None:
        pass


#: Each BSON type a key field can hold, as `(name, values, codec options, outcomes)`: the documents' keys, the codec
#: options of the database they are written and read through (None: PyMongo's default), and what a list of the keys as
#: the rows carry them may answer (PRD-F48): `RANKS`, or the exception it is refused with. A key is an ObjectId (which a
#: row carries as its hex text), text, a whole number of 64 bits or a UUID (under a codec that encodes one); a `Code`,
#: text to Python, is refused, as MongoDB holds JavaScript
KEY_KINDS: list[tuple[str, list[Any], CodecOptions[dict[str, Any]] | None, tuple[object, ...]]] = [
    ('double, whole', [1.0, 2.0, -3.0], None, (TypeError,)),
    ('double, fraction', [1.5, -2.25], None, (TypeError,)),
    ('string', ['b', 'a', 'É'], None, (RANKS,)),
    (
        'ObjectId',
        [
            ObjectId('65a1b2c3d4e5f60718293a4b'),
            ObjectId('0123456789abcdef01234567'),
            ObjectId('fedcba9876543210fedcba98'),
        ],
        None,
        (RANKS,),
    ),
    ('int32', [3, -1, 2], None, (RANKS,)),
    ('int64', [Int64(2**62), Int64(-(2**63)), Int64(2**63 - 1)], None, (RANKS,)),
    ('Decimal128, whole', [Decimal128('1'), Decimal128('20')], None, (TypeError,)),
    ('Decimal128, fraction', [Decimal128('1.5'), Decimal128('-2.25')], None, (TypeError,)),
    ('bool', [True, False], None, (TypeError,)),
    ('date', [datetime(2024, 3, 5), datetime(1999, 1, 1)], None, (TypeError,)),
    ('null', [None], None, (TypeError,)),
    ('binary, subtype 0', [b'ok', b'\x00\xff'], None, (TypeError,)),
    ('binary, subtype 4, standard UUIDs', UUIDS, STANDARD, (RANKS,)),
    ('binary, subtype 4, default codec', [Binary(key.bytes, 4) for key in UUIDS], None, (TypeError,)),
    ('regex', [Regex('a'), Regex('b', 'i')], None, (TypeError,)),
    ('timestamp', [Timestamp(1_700_000_000, 1), Timestamp(1_700_000_000, 2)], None, (TypeError,)),
    ('MinKey and MaxKey', [MinKey(), MaxKey()], None, (TypeError,)),
    ('document', [{'a': 1}, {'a': 2}], None, (TypeError,)),
    ('array', [[1], [2, 3]], None, (TypeError,)),
    ('code', [Code('x'), Code('y')], None, (TypeError,)),
]


def refused_as(error: Exception, sent: list[str]) -> object:
    """The exception a list is refused with, when it is refused before any command and its message names `ranked`;
    else what went wrong."""
    if sent:
        return f'{type(error).__name__} after the commands {sent}: {str(error)[:80]}'
    if 'ranked' not in str(error):
        return f'{type(error).__name__} that does not name ranked: {str(error)[:80]}'
    return ValueError if isinstance(error, ValueError) else TypeError


def labels_of(response: DTResponse) -> object:
    """The labels of an answer's rows in order, or the error it was answered with."""
    return [row['label'] for row in response.data] if response.error is None else f'answered {response.error}'


async def outcomes(db: Any, async_db: Any, keys: list[Any], commands: Commands) -> list[object]:
    """What `fetch_sync` and `fetch` make of the list ``keys`` on `KEYED`: `labels_of` the answer, or `refused_as`."""
    found: list[object] = []
    for path in ('fetch_sync', 'fetch'):
        commands.names.clear()
        try:
            if path == 'fetch_sync':
                response = KEYED.fetch_sync(request('k', 'label'), db, **ranking(keys))
            else:
                response = await KEYED.fetch(request('k', 'label'), async_db, **ranking(keys))
        except (TypeError, ValueError) as error:
            found.append(refused_as(error, commands.names))
        else:
            found.append(labels_of(response))
    return found


async def test_every_kind_of_key_ranks_its_rows_in_the_lists_order_or_is_refused_before_any_command():
    """PRD-F48, PRD-O9: for each BSON type a key field can hold (`KEY_KINDS`), the keys as the rows carry them (what
    the table answers for the field: an ObjectId as its hex text, an int64 as an `Int64`, a Decimal128 as a `Decimal`, a
    UUID as a `uuid.UUID` under standard UUIDs and as Extended JSON under the default codec), listed in the reverse of
    the tie-breaker's order, either rank every row in the list's order through `fetch_sync` and `fetch`, or are refused
    with the `TypeError` or `ValueError` the rule names, naming `ranked`, before any command reaches the server; a
    `uuid.UUID` under the default codec is refused with a `ValueError`. Catches a key MongoDB matches otherwise than the
    ranking reads it (a hex text that finds no ObjectId, an `Int64` refused or read back as no int, a UUID ranked as
    binary data), a key of another kind sent to the server, an error of PyMongo's (an unencodable UUID, an unhashable
    `Code`) after a command or not naming `ranked`, and a kind refused that the rule takes."""
    commands = Commands()
    client: MongoClient[dict[str, Any]] = MongoClient(MONGODB_URL, event_listeners=[commands])
    async_client: AsyncMongoClient[dict[str, Any]] = AsyncMongoClient(MONGODB_URL, event_listeners=[commands])
    wrong: list[tuple[str, list[Any], object]] = []
    try:
        for name, values, codec, allowed in KEY_KINDS:
            db = client.get_database(MONGODB_DATABASE, codec_options=codec)
            async_db = async_client.get_database(MONGODB_DATABASE, codec_options=codec)
            holding(db, *({'k': value, 'label': f'{name} {place}'} for place, value in enumerate(values)))
            carried = [(row['k'], row['label']) for row in KEYED.fetch_sync(request('k', 'label'), db).data]
            assert len(carried) == len(values), name
            keys = [key for key, _ in reversed(carried)]
            ranked = [label for _, label in reversed(carried)]
            lists: list[tuple[list[Any], tuple[object, ...]]] = [(keys, allowed)]
            if name == 'binary, subtype 4, default codec':
                lists.append((list(UUIDS), (ValueError,)))
            for listed, expected in lists:
                answers = [ranked if answer == RANKS else answer for answer in expected]
                wrong += [
                    (name, listed, got) for got in await outcomes(db, async_db, listed, commands) if got not in answers
                ]
    finally:
        client.close()
        await async_client.close()
    assert wrong == [], '\n'.join(map(repr, wrong))


async def ranked_both(
    table: MongoTable, names: tuple[str, ...], db: Any, keys: list[Any], **body: Any
) -> list[list[str]]:
    """The labels `fetch_sync` and `fetch` answer, in order, for a request of the columns ``names`` with the list
    ``keys`` and no order, through a client of the test's own for `fetch`."""
    async_client: AsyncMongoClient[dict[str, Any]] = AsyncMongoClient(MONGODB_URL)
    try:
        answers = [
            table.fetch_sync(request(*names, **body), db, **ranking(keys)),
            await table.fetch(request(*names, **body), async_client[MONGODB_DATABASE], **ranking(keys)),
        ]
    finally:
        await async_client.close()
    for answer in answers:
        assert answer.error is None, answer.error
    return [[row['label'] for row in answer.data] for answer in answers]


#: A hex text whose ObjectId, text and text in upper case a field of mixed types holds
MIXED_HEX = '65a1b2c3d4e5f60718293a4b'


async def test_a_hex_key_and_a_whole_number_rank_every_row_mongodb_finds_equal_at_the_first_place_holding_it(
    database: Any,
):
    """PRD-F48, PRD-O9: on a key field holding the ObjectId of one hex text, that text in lower and in upper case, the
    int 5, the double 5.0 and the Decimal128 `5`: the upper-case text ranks its own row and the ObjectId's at its place
    (text before ObjectId, the tie-breaker's order), 5 ranks the three numbers at its place, and the lower-case text,
    listed last, ranks its own row only, as the ObjectId took the first place holding it; an ObjectId key finds the
    ObjectId alone. Catches a hex text that finds one of its two forms only, an ObjectId's place taken from the last key
    holding it, a number MongoDB finds equal to the key ranked as another spelling, a hex text folded to lower case
    (the upper-case row then missed), and an ObjectId key also sent as its text."""
    db = holding(
        database,
        {'k': ObjectId(MIXED_HEX), 'label': 'oid'},
        {'k': MIXED_HEX, 'label': 'lower'},
        {'k': MIXED_HEX.upper(), 'label': 'upper'},
        {'k': 5, 'label': 'int'},
        {'k': 5.0, 'label': 'double'},
        {'k': Decimal128('5'), 'label': 'decimal'},
        {'k': 'other', 'label': 'other'},
    )
    for labels in await ranked_both(KEYED, ('k', 'label'), db, [MIXED_HEX.upper(), 5, MIXED_HEX]):
        assert (labels[:2], set(labels[2:5]), labels[5:]) == (['upper', 'oid'], {'int', 'double', 'decimal'}, ['lower'])
    assert await ranked_both(KEYED, ('k', 'label'), db, [ObjectId(MIXED_HEX)]) == [['oid'], ['oid']]


async def test_a_row_a_collations_case_folding_matched_comes_after_every_ranked_row(database: Any):
    """PRD-O9, PRD-F48: on a collection whose default collation ignores case, the listed `abc` also matches `ABC`, which
    comes after the ranked rows `abc` and `y`, though it sorts before `y`; nothing is folded by the library. Catches such a
    row dropped (keys matched in Python), ranked at the place of the key that matched it, or put first."""
    folded = MongoTable(FOLDED, [Column('k'), Column('label')], unique_key='k')
    db = holding(
        database,
        {'k': 'abc', 'label': 'lower'},
        {'k': 'ABC', 'label': 'upper'},
        {'k': 'y', 'label': 'y'},
        {'k': 'z', 'label': 'z'},
        collection=FOLDED,
    )
    assert await ranked_both(folded, ('k', 'label'), db, ['abc', 'y']) == [['lower', 'y', 'upper']] * 2


async def test_the_default_key_ranks_its_rows_though_no_column_reads_it(database: Any):
    """PRD-F48, PRD-O9: with the default key `_id` and no column that reads it, ObjectIds listed as their text
    and as themselves rank their rows on a page, a later page and all rows (`length` -1), and no row holds `_id`.
    Catches `_id` left out of the projection (every row then ranked last, in the tie-breaker's order), the window cut
    before the rows are ranked, and the key leaking into the row."""
    db = holding(database, *({'label': label} for label in 'abcd'))
    ids = [document['_id'] for document in db[COLLECTION].find({}, sort=[('_id', 1)])]
    keys = [str(ids[2]), ids[0], str(ids[3])]
    labels = MongoTable(COLLECTION, [Column('label')])
    assert await ranked_both(labels, ('label',), db, keys) == [['c', 'a', 'd']] * 2
    assert await ranked_both(labels, ('label',), db, keys, start=1, length=1) == [['a']] * 2
    assert await ranked_both(labels, ('label',), db, keys, length=-1) == [['c', 'a', 'd']] * 2
    assert labels.fetch_sync(request('label'), db, **ranking(keys)).data == [
        {'label': 'c'},
        {'label': 'a'},
        {'label': 'd'},
    ]


# -- a table linked to a graph view (docs/usage.md, PRD-F31, PRD-P13, #734) ---


async def both(table: MongoTable, params: DTParams, db: Any, scope: dict[str, Any] | None = None) -> list[DTResponse]:
    """The answers of `fetch_sync` and of `fetch`, through a client of the test's own for `fetch`."""
    async_client: AsyncMongoClient[dict[str, Any]] = AsyncMongoClient(MONGODB_URL)
    try:
        other = await table.fetch(params, async_client[MONGODB_DATABASE], scope=scope)
    finally:
        await async_client.close()
    return [table.fetch_sync(params, db, scope=scope), other]


#: 5,000 documents keyed by `_id`, an odd one labelled `open` and an even one `closed`
NODES = [{'_id': number, 'label': 'open' if number % 2 else 'closed'} for number in range(1, 5_001)]
GRAPHED = MongoTable(COLLECTION, [Column('node', field='_id', type='number'), Column('label')])


async def test_a_scope_of_one_in_keeps_the_documents_of_257_and_of_4000_keys(database: Any):
    """PRD-F31 on the server: a scope of one `$in`, the form docs/usage.md gives above 256 keys, makes the selected
    documents the table: `recordsTotal` is their number, a search shrinks only `recordsFiltered`, and the rows come in
    the key's order though the keys are listed in the reverse one. Catches a server that refuses that many keys in the
    page or in a count, and a scope left out of either."""
    db = holding(database, *NODES)
    everything, searched = request('node', 'label'), request('node', 'label', search={'value': 'open'})
    for count in (257, 4_000):
        keys = list(range(5_001 - count, 5_001))
        opened = [key for key in keys if key % 2]
        for params, rows in ((everything, keys), (searched, opened)):
            for response in await both(GRAPHED, params, db, {'_id': {'$in': keys[::-1]}}):
                assert [row['node'] for row in response.data] == rows[:10], response.error
                assert (response.recordsTotal, response.recordsFiltered) == (count, len(rows))


async def test_all_rows_are_every_match_at_the_maximum_and_refused_with_the_counts_over_it(database: Any):
    """PRD-P13, PRD-C12 on the server: all rows (`length` -1) of a search that matches 2,500 documents, more than one
    batch of a cursor holds, are answered whole under a maximum of 2,500, and refused with both counts under 2,499.
    Catches a cursor read to its first batch only, a limit one below the maximum, and a refusal at the maximum."""
    db = holding(database, *NODES)
    columns = [{'data': name, 'searchable': True, 'orderable': True} for name in ('node', 'label')]
    body = {'draw': 1, 'start': 0, 'length': -1, 'columns': columns, 'search': {'value': 'open'}}
    for maximum, code, rows in ((2_500, None, list(range(1, 5_001, 2))), (2_499, 'page_out_of_range', [])):
        for response in await both(GRAPHED, parse_request(body, max_length=maximum), db):
            assert (response.errorCode, [row['node'] for row in response.data]) == (code, rows)
            assert (response.recordsTotal, response.recordsFiltered) == (5_000, 2_500)
