"""A ranked list of keys on the SQL backend through the public API (PRD-F48, PRD-O9, PRD-C6, #547).

It runs on SQLite, or on the database DTB_SQL_URL names, as tests/test_sql.py does, whose table and helpers it uses.
"""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any
import uuid

import pytest
from sqlalchemy import CHAR
from sqlalchemy import Column as SQLColumn
from sqlalchemy import Date
from sqlalchemy import Integer
from sqlalchemy import MetaData
from sqlalchemy import Numeric
from sqlalchemy import String
from sqlalchemy import Table
from sqlalchemy import Uuid
from sqlalchemy import create_engine
from sqlalchemy import event
from sqlalchemy.dialects import postgresql
from sqlalchemy.engine import Dialect
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session
from sqlalchemy.types import TypeDecorator
from sqlalchemy.types import TypeEngine

from datatables_backend import Column
from datatables_backend import OptionsCache
from datatables_backend import RowHooks
from datatables_backend.sqlalchemy import SQLTable

from .conftest import Store
from .conftest import exact_values
from .conftest import people
from .conftest import ranking
from .conftest import request
from .test_sql import ALL
from .test_sql import BUDGET
from .test_sql import CASCADE
from .test_sql import COLUMNS
from .test_sql import PANE_OPTIONS
from .test_sql import ids
from .test_sql import listed
from .test_sql import table
from .test_sql import wide_request

# -- a ranked list of keys (PRD-F48, PRD-O9, PRD-C6, #547) ------------------------------------------------------------
# The reference property (tests/test_reference_properties.py) holds a list against the other filters, the list's order,
# a key listed twice or held by no row, an empty list, an applied order, each spelling of no order and a bounded count,
# on both drivers and through DjangoTable; these tests hold what it leaves out.

#: A table whose key has two columns. It is never created: a list is refused before any statement runs
pairs = Table(
    'dtb_test_pairs',
    MetaData(),
    SQLColumn('a', Integer, primary_key=True),
    SQLColumn('b', Integer, primary_key=True),
)
pair_table = SQLTable(pairs, [Column('a'), Column('b')])


def keyed_source(sql_type: TypeEngine[Any]) -> Table:
    """`dtb_test_tags` keyed by a column `k` of ``sql_type``, beside a `label`; created only by a test that loads it, so
    a mistake the library misses in a list for one never created fails as the database's missing table."""
    return Table(
        'dtb_test_tags', MetaData(), SQLColumn('k', sql_type, primary_key=True), SQLColumn('label', String(10))
    )


def labels_table(sql_type: TypeEngine[Any]) -> SQLTable:
    """The table of `keyed_source` with only `label` declared, so its key is read to rank alone (PRD-C6)."""
    return SQLTable(keyed_source(sql_type), [Column('label')])


def loaded(sql_type: TypeEngine[Any], rows: dict[Any, str], session: Session) -> SQLTable:
    """`labels_table` of ``sql_type``, its table created and loaded with ``rows`` (each key with its label)."""
    source = keyed_source(sql_type)
    source.create(session.connection())
    session.execute(source.insert(), [{'k': key, 'label': label} for key, label in rows.items()])
    return SQLTable(source, [Column('label')])


def ranked_labels(listing: SQLTable, keys: list[Any], session: Session) -> list[str]:
    """The labels `fetch_sync` answers, in order, for a request with the list ``keys`` and no order."""
    response = listing.fetch_sync(request('label'), session, **ranking(keys))
    assert response.error is None, response.error
    return [row['label'] for row in response.data]


@dataclass(frozen=True)
class RankedMistake:
    """One of PRD-F48's mistakes of the app: the list, the table it is passed to, the request's columns, the exception,
    and what its message names beside `ranked`, so that the app knows what to change."""

    keys: object
    on: SQLTable
    names: tuple[str, ...]
    error: type[Exception]
    named: str


#: PRD-F48's mistakes. A key not of the type the key column reads back names the type it should be; a whole number
#: outside the integer key's range names the range
RANKED_MISTAKES = [
    pytest.param(RankedMistake({2, 1}, table, ALL, TypeError, 'set'), id='a set, which is no sequence'),
    pytest.param(RankedMistake('12', table, ALL, TypeError, 'str'), id='a str'),
    pytest.param(RankedMistake(b'12', table, ALL, TypeError, 'bytes'), id='bytes'),
    pytest.param(RankedMistake(bytearray(b'12'), table, ALL, TypeError, 'bytearray'), id='a bytearray'),
    pytest.param(RankedMistake(memoryview(b'12'), table, ALL, TypeError, 'memoryview'), id='a memoryview'),
    pytest.param(
        RankedMistake([1], labels_table(String(10)), ('label',), TypeError, 'str'), id='an int key of a text key column'
    ),
    pytest.param(
        RankedMistake([str(uuid.UUID(int=1))], labels_table(Uuid()), ('label',), TypeError, 'UUID'),
        id='a str key of a UUID key column',
    ),
    pytest.param(
        RankedMistake([datetime(2024, 3, 5)], labels_table(Date()), ('label',), TypeError, 'date'),
        id='a datetime key of a date key column',
    ),
    pytest.param(
        RankedMistake(['3'], labels_table(Numeric(10, 2)), ('label',), TypeError, 'Decimal'),
        id='a str key of a decimal key column',
    ),
    pytest.param(RankedMistake([1, 2**70], table, ALL, ValueError, 'range'), id='a key outside the integer range'),
    pytest.param(RankedMistake([1, None], table, ALL, TypeError, 'None'), id='a None key'),
    pytest.param(RankedMistake([1, [2]], table, ALL, TypeError, 'hash'), id='a key that cannot be hashed'),
    pytest.param(RankedMistake([1, '2'], table, ALL, TypeError, 'str'), id='a str key of an integer key column'),
    pytest.param(RankedMistake([1, True], table, ALL, TypeError, 'bool'), id='a bool key of an integer key column'),
    pytest.param(RankedMistake([1, 2.0], table, ALL, TypeError, 'float'), id='a float key of an integer key column'),
    pytest.param(RankedMistake(list(range(1, 258)), table, ALL, ValueError, '256'), id='257 keys'),
    pytest.param(RankedMistake([1], pair_table, ('a', 'b'), ValueError, 'unique_key='), id='a key of two columns'),
]


@pytest.mark.parametrize('mistake', RANKED_MISTAKES)
async def test_an_apps_mistake_in_a_ranked_list_raises_before_any_statement_and_says_what_to_change(
    session: Session, async_session: AsyncSession, mistake: RankedMistake
):
    """PRD-F48: each mistake of the app in a list raises `TypeError` or `ValueError` from `fetch_sync` and from `fetch`
    before anything is queried, with a message that names `ranked` and the mistake. Catches a mistake answered as a
    user's (an `errorCode`), left to the database or the driver (a `str` key that SQLite compares as text and finds
    nothing, a set whose order is lost, a `datetime` a date column's driver truncates, a number no integer column
    holds), a type checked on integer and text key columns only, raised after the counts ran, checked on one of the two
    paths only, or told with a message the app cannot act on."""
    sent: list[str] = []
    event.listen(session.get_bind(), 'before_cursor_execute', lambda *args: sent.append(args[2]))
    event.listen(async_session.get_bind(), 'before_cursor_execute', lambda *args: sent.append(args[2]))
    params = request(*mistake.names)
    with pytest.raises(mistake.error) as synced:
        mistake.on.fetch_sync(params, session, **ranking(mistake.keys))
    with pytest.raises(mistake.error) as fetched:
        await mistake.on.fetch(params, async_session, **ranking(mistake.keys))
    assert sent == []
    for raised in (synced, fetched):
        message = str(raised.value)
        assert 'ranked' in message, message
        assert mistake.named in message, message


def test_a_ranked_list_of_256_keys_and_their_duplicates_is_answered(session: Session):
    """PRD-F48: the cap of 256 counts the keys after duplicates are removed, so 256 distinct keys and three repeated
    are answered, in the order of each key's first place (PRD-O9); 257 are refused (the mistakes above). Catches a cap
    counted over the list as passed, which refuses a list a vector store answers with repeats."""
    keys = [*range(256, 0, -1), 5, 1, 5]
    assert ids(table.fetch_sync(request(*ALL), session, **ranking(keys))) == [5, 4, 3, 2, 1]


def test_each_ranked_key_takes_one_condition_of_the_budget(session: Session):
    """PRD-C17, PRD-F48: beside 256 keys (and two repeated, which count once), a request of 704 conditions is
    answered, and one of 705 is answered `request_too_large` with no statement run; without the list the 705 are
    answered. Catches keys left out of the budget (so a request reaches SQL Server's parameter limit), keys counted
    with their duplicates, going over raised instead of answered, and the budget counted after a statement went
    out."""
    keys = [*range(1, 257), 1, 2]
    within_table, within = wide_request(BUDGET - 256, search='ann')
    answered = within_table.fetch_sync(within, session, **ranking(keys))
    assert (answered.errorCode, answered.recordsFiltered) == (None, 1)
    over_table, over = wide_request(BUDGET - 255, search='ann')
    assert over_table.fetch_sync(over, session).errorCode is None
    sent: list[str] = []
    event.listen(session.get_bind(), 'before_cursor_execute', lambda *args: sent.append(args[2]))
    response = over_table.fetch_sync(over, session, **ranking(keys))
    assert response.errorCode == 'request_too_large'
    assert response.data == []
    assert sent == []


def test_ranked_keys_count_among_no_list_of_the_request(session: Session):
    """PRD-F48, PRD-F38: the keys bound no list of the client's: two lists of 256 values, the 512 one request may send,
    are answered beside 256 keys (768 conditions, within the budget). Catches keys counted among the request's lists,
    which refuses with `invalid_filter` a request the client cannot shorten."""
    searches = {
        'name': {'multi_values': exact_values(256, 'Ann')},
        'email': {'multi_values': exact_values(256, 'ann@example.org')},
    }
    response = table.fetch_sync(request(*ALL, column_search=searches), session, **ranking(list(range(256, 0, -1))))
    assert ids(response) == [1]


async def test_a_ranked_list_of_none_answers_as_no_list(session: Session, async_session: AsyncSession):
    """PRD-F48: `None`, the default, adds nothing, through `fetch_sync` and `fetch`, on a table with a bound of the
    filtered count: a request that filters nothing keeps PRD-C8's exact total, the key false, and one that filters
    keeps its answer. Catches `None` read as an empty list (no row) or as a filter (a bounded count where none is
    due)."""
    bounded = SQLTable(people, COLUMNS, max_filtered_count=2)
    unfiltered = request(*ALL, order=[{'column': 3, 'dir': 'desc'}])
    filtered = request(*ALL, search={'value': 'a'}, start=1, length=2)
    assert bounded.fetch_sync(unfiltered, session).recordsFilteredBounded is False
    for params in (unfiltered, filtered):
        assert bounded.fetch_sync(params, session, **ranking(None)) == bounded.fetch_sync(params, session)
        assert await bounded.fetch(params, async_session, **ranking(None)) == await bounded.fetch(params, async_session)


def test_a_ranked_key_outside_the_base_filter_or_the_scope_shows_no_row(session: Session):
    """PRD-F48: the list limits the rows together with the base filter and the scope, and `recordsTotal` stays theirs:
    of the keys 4 (out of the scope), 2 (out of the base filter), 5 and 1, rows 5 and 1 are answered, of 3 in all.
    Catches a list that replaces the base filter or the scope (a stale or another tenant's key shows its row) or
    shrinks `recordsTotal` to the list."""
    kept = SQLTable(people, COLUMNS, base_filter=people.c.id != 2)
    response = kept.fetch_sync(request(*ALL), session, scope=people.c.team != 'green', **ranking([4, 2, 5, 1]))
    assert ids(response) == [5, 1]
    assert (response.recordsTotal, response.recordsFiltered) == (3, 2)


def test_all_rows_come_in_the_ranked_lists_order(session: Session):
    """PRD-O9, PRD-P13: a request for all rows (`length` -1) with a list and no order answers every match in the list's
    order. Catches a ranking applied to paged requests only, the all-rows path keeping the tie-breaker's order."""
    response = table.fetch_sync(request(*ALL, length=-1), session, **ranking([5, 3, 9, 1]))
    assert ids(response) == [5, 3, 1]
    assert response.recordsFiltered == 3


def test_the_key_ranks_the_rows_and_never_reaches_a_row_or_its_hook(session: Session):
    """PRD-C6, PRD-O9: with the list's order the key is read to rank the rows, and a row holds only the declared
    columns, the key included only when a column declares it; the shape hook sees the same. Catches the key, or its
    private label, left in the row or handed to the row hooks, and a key that ranks only when a column declares it."""
    seen: list[list[str]] = []

    def shape(row: dict[str, Any]) -> dict[str, Any]:
        seen.append(sorted(row))
        return row

    unkeyed = SQLTable(people, [Column('name'), Column('team')], row_hooks=RowHooks(shape=shape))
    response = unkeyed.fetch_sync(request('name', 'team'), session, **ranking([3, 1, 4]))
    assert response.data == [
        {'name': 'anna_100%', 'team': 'red'},
        {'name': 'Ann', 'team': 'red'},
        {'name': 'Cy', 'team': 'green'},
    ]
    assert seen == [['name', 'team']] * 3
    keyed = SQLTable(people, [Column('id'), Column('name')])
    assert keyed.fetch_sync(request('id', 'name'), session, **ranking([3, 1])).data == [
        {'id': 3, 'name': 'anna_100%'},
        {'id': 1, 'name': 'Ann'},
    ]


#: Codes that SQLite's `NOCASE` compares without case (no table of the leg: an in-memory database of its own)
nocase_codes = Table(
    'codes',
    MetaData(),
    SQLColumn('code', String(collation='NOCASE'), primary_key=True),
    SQLColumn('label', String),
)


def test_a_row_matched_under_another_spelling_of_a_listed_key_comes_after_every_ranked_row():
    """PRD-O9, PRD-F48: under a key column that ignores case, the listed `xyz` and `abc` match the rows `XYZ` and
    `ABC`, which come after the ranked rows `c` and `b`, in the tie-breaker's ascending order; `d`, not listed, is
    left out. Catches such a row dropped (keys matched in Python, not by the database, which also drops the case the
    collation folds), ranked at the place of the spelling that matched it, or put first. A collation that folds case
    cannot show folding added to the comparison: the next test does."""
    engine = create_engine('sqlite://')
    nocase_codes.metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(
            nocase_codes.insert(), [{'code': code, 'label': code.lower()} for code in ('ABC', 'b', 'c', 'XYZ', 'd')]
        )
    codes = SQLTable(nocase_codes, [Column('code'), Column('label')])
    with Session(engine) as database_session:
        response = codes.fetch_sync(request('code', 'label'), database_session, **ranking(['xyz', 'c', 'abc', 'b']))
    engine.dispose()
    assert [row['code'] for row in response.data] == ['c', 'b', 'ABC', 'XYZ']
    assert (response.recordsTotal, response.recordsFiltered) == (5, 4)


def test_a_ranked_key_of_text_finds_no_row_of_another_case_where_the_key_column_tells_case_apart():
    """PRD-F48, PRD-D21: no case folding is added to the key's comparison: under SQLite's default `BINARY` collation
    (an in-memory database of its own, since a leg's collation may fold) the listed `abc` finds no row `ABC`, and `b`
    finds `b`. Catches the keys or the key column folded to compare them, as PRD-F9 folds a search."""
    engine = create_engine('sqlite://')
    try:
        with Session(engine) as database_session:
            codes = loaded(String(10), {'ABC': 'upper', 'b': 'lower'}, database_session)
            labels = ranked_labels(codes, ['abc', 'b'], database_session)
    finally:
        engine.dispose()
    assert labels == ['lower']


#: Three keys of 128 bits whose ascending order, the tie-breaker's, is not the lists' below
UUIDS = [uuid.UUID(int=number) for number in (1, 2, 3)]


class GUID(TypeDecorator[uuid.UUID]):
    """SQLAlchemy's documented "Backend-agnostic GUID Type": PostgreSQL's UUID there, else CHAR(32) of hex digits; it
    binds a `uuid.UUID` or its text and reads back a `uuid.UUID`."""

    impl = CHAR
    cache_ok = True

    def load_dialect_impl(self, dialect: Dialect) -> TypeEngine[Any]:
        if dialect.name == 'postgresql':
            return dialect.type_descriptor(postgresql.UUID())
        return dialect.type_descriptor(CHAR(32))

    def process_bind_param(self, value: Any, dialect: Dialect) -> Any:
        if value is None or dialect.name == 'postgresql':
            return None if value is None else str(value)
        return f'{(value if isinstance(value, uuid.UUID) else uuid.UUID(value)).int:032x}'

    def process_result_value(self, value: Any, dialect: Dialect) -> Any:
        return value if value is None or isinstance(value, uuid.UUID) else uuid.UUID(value)


def test_ranked_uuid_keys_of_a_uuid_key_column_come_in_the_lists_order(session: Session):
    """PRD-F48, PRD-O9: a `Uuid` key column reads back `uuid.UUID`, so it takes those keys and ranks by them, on each
    leg (a native UUID on PostgreSQL and SQL Server, 32 hex digits elsewhere). Catches a UUID key refused, or ranked by
    another form than the one read back (its text), so the rows come in the tie-breaker's order."""
    rows = dict(zip(UUIDS, ['one', 'two', 'three'], strict=True))
    assert ranked_labels(loaded(Uuid(), rows, session), [UUIDS[2], UUIDS[0]], session) == ['three', 'one']


def test_ranked_text_keys_of_a_custom_uuid_type_are_ranked_as_it_reads_them_back(session: Session):
    """PRD-F48, PRD-O9: a column of a custom type takes the keys its own conversion takes, and ranks them as it reads
    them back: the documented GUID type takes a UUID's text, with or without its dashes, and reads back a `uuid.UUID`,
    so the text keys of rows 3 and 1 rank them in that order. Catches the keys ranked as passed (text that equals no
    `uuid.UUID` read back, so the rows lose the list's order or drop out), or refused because the type's impl is text
    of 32 characters."""
    rows = dict(zip(UUIDS, ['one', 'two', 'three'], strict=True))
    assert ranked_labels(loaded(GUID(), rows, session), [str(UUIDS[2]), UUIDS[0].hex], session) == ['three', 'one']


def test_ranked_keys_follow_the_key_columns_variant_on_the_requests_database():
    """PRD-F48: a key is of the type the key column reads back on the request's database, its variant included:
    `String(32).with_variant(Uuid(), 'sqlite')` reads back a `uuid.UUID` on SQLite (an in-memory database of its own,
    the variant's), so it takes and ranks those keys, and refuses their text as it does on a `Uuid` column. Catches the
    key's type read from the column's base type (`str`), which refuses the keys the column reads back, and both types
    taken."""
    engine = create_engine('sqlite://')
    rows = dict(zip(UUIDS, ['one', 'two', 'three'], strict=True))
    try:
        with Session(engine) as database_session:
            variant = loaded(String(32).with_variant(Uuid(), 'sqlite'), rows, database_session)
            labels = ranked_labels(variant, [UUIDS[1], UUIDS[2], UUIDS[0]], database_session)
            with pytest.raises(TypeError, match='UUID'):
                variant.fetch_sync(request('label'), database_session, **ranking([str(UUIDS[0])]))
    finally:
        engine.dispose()
    assert labels == ['two', 'three', 'one']


def test_a_decimal_key_column_ranks_whole_number_and_decimal_keys(session: Session):
    """PRD-F48, PRD-O9: a `Numeric` key column takes an `int` or a `Decimal` key (it reads back a `Decimal`), and ranks
    each by its value: 3 and 1 find 3.00 and 1.00, and 2.5 and 3 find 2.50 and 3.00, in the list's order. Catches a
    decimal key column that refuses a whole number, or that ranks a key by its form, so 2.5 does not rank 2.50."""
    rows = {Decimal('1.00'): 'one', Decimal('2.50'): 'half', Decimal('3.00'): 'three'}
    decimals = loaded(Numeric(10, 2), rows, session)
    assert ranked_labels(decimals, [3, 1], session) == ['three', 'one']
    assert ranked_labels(decimals, [Decimal('2.5'), Decimal(3)], session) == ['half', 'three']


def test_searchpanes_counts_are_read_under_a_ranked_list_and_totals_are_not(session: Session):
    """PRD-F48, PRD-R8: in the cascade mode the counts are read under the list, the pane `searchPanesLast` names
    without its own selection but with the list, while each `total` stays under the base filter and the scope. With
    team `red` selected last and the keys 2, 1 and 4: team's counts are those of rows 2, 1 and 4, active's those of row
    1. Catches counts read without the list, the last pane's counts rebuilt without it, and totals cut by it."""
    panes = SQLTable(
        people, [Column('id'), Column('name'), Column('team', options=True), Column('active', options=True)]
    )
    params = request('id', 'name', 'team', 'active', searchPanes={'team': ['red']}, searchPanesLast='team', **CASCADE)
    response = panes.fetch_sync(params, session, **ranking([2, 1, 4]))
    assert ids(response) == [1]
    lists = {
        name: {entry['value']: (entry['total'], entry['count']) for entry in entries}
        for name, entries in listed(response).items()
    }
    assert lists == {
        'team': {'blue': (2, 1), 'green': (1, 1), 'red': (2, 1)},
        'active': {'false': (2, 0), 'true': (2, 1), None: (1, 0)},
    }


def test_searchpanes_counts_are_read_under_a_ranked_list_that_is_the_requests_only_filter(session: Session):
    """PRD-F48, PRD-R8: in the cascade mode, with no pane selected, no search and only the keys 4 and 2, the counts are
    those of rows 4 and 2 and each `total` that of every row. Catches counts taken as the totals because the request
    itself filters nothing (the shortcut a request without a filter may take, which a list must not)."""
    panes = SQLTable(
        people, [Column('id'), Column('name'), Column('team', options=True), Column('active', options=True)]
    )
    response = panes.fetch_sync(request('id', 'name', 'team', 'active', **CASCADE), session, **ranking([4, 2]))
    assert ids(response) == [4, 2]
    lists = {
        name: {entry['value']: (entry['total'], entry['count']) for entry in entries}
        for name, entries in listed(response).items()
    }
    assert lists == {
        'team': {'blue': (2, 1), 'green': (1, 1), 'red': (2, 0)},
        'active': {'false': (2, 1), 'true': (2, 1), None: (1, 0)},
    }


def test_two_ranked_lists_share_one_cached_total_and_each_is_counted(session: Session):
    """PRD-F48, PRD-C8, PRD-C15: a list is a filter, so under a cached total its `recordsFiltered` is still counted (the
    shortcut of PRD-C8 is not taken), and no cache key holds it: a request without a list and two with different lists
    put one total, under one key. Catches a list's count answered by the cached total (5 rows where 2 match), and a
    total cached per list."""
    store = Store()
    cached = SQLTable(people, COLUMNS, total_cache=store)
    answers = [
        cached.fetch_sync(request(*ALL), session, **extra) for extra in ({}, ranking([2, 1]), ranking([5, 4, 3]))
    ]
    assert [(answer.recordsTotal, answer.recordsFiltered, ids(answer)) for answer in answers] == [
        (5, 5, [1, 2, 3, 4, 5]),
        (5, 2, [2, 1]),
        (5, 3, [5, 4, 3]),
    ]
    assert store.puts == 1
    assert len(set(store.keys)) == 1


def test_two_ranked_lists_share_the_cached_option_lists(session: Session):
    """PRD-F48, PRD-C19: in SearchPanes' default mode a second list is answered from the option lists the first cached,
    with the same statements as the first list again, and the same lists. Catches a list in the options cache's key,
    which reads and caches the lists again for every list a vector store answers."""
    listing = SQLTable(people, [Column('id'), Column('team', options=True)], options_cache=OptionsCache(ttl=60))
    params = request('id', 'team', **PANE_OPTIONS)
    sent: list[str] = []
    event.listen(session.get_bind(), 'before_cursor_execute', lambda *args: sent.append(args[2]))
    first = listing.fetch_sync(params, session, **ranking([1, 2]))
    read = len(sent)
    sent.clear()
    listing.fetch_sync(params, session, **ranking([1, 2]))
    served = len(sent)
    sent.clear()
    other = listing.fetch_sync(params, session, **ranking([5, 4, 3]))
    assert served < read
    assert len(sent) == served
    assert other.searchPanes == first.searchPanes
