"""The MongoDB backend on a live server (SPEC-M1.15 to SPEC-M1.18): what the recording tests of `tests/test_mongodb.py`
assume about MongoDB, checked where it decides the answer. The reference property (`tests/test_reference_mongodb.py`)
covers the rules of the PRD; this module pins the server's own readings: the anchors of an exact match, case folding
beyond ASCII, numbers of two types, the order of an empty array, arrays in a list and a collection's collation.

Runs only when DTB_MONGODB_URL names a server (`mongodb_live` in `tests/conftest.py`). The collections
`dtb_test_live` and `dtb_test_live_folded` of the database `dtb_test` are this module's own: dropped first and at the end.
One test switches on the database's profiler for its own request and reads `system.profile`, which it drops first.
"""

from collections.abc import Iterator
import os
from typing import Any

from bson import Decimal128
from pymongo import MongoClient
import pytest

from datatables_backend import Column
from datatables_backend.mongodb import MongoTable

from .conftest import MONGODB_DATABASE
from .conftest import MONGODB_URL
from .conftest import criterion
from .conftest import mongodb_live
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
