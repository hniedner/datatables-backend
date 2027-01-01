"""A ranked list of keys on the SQL backend through the public API (PRD-F48, PRD-O9, PRD-C6, #547).

It runs on SQLite, or on the database DTB_SQL_URL names, as tests/test_sql.py does, whose table and helpers it uses.
"""

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
import hashlib
import json
from typing import Any
import uuid

import pytest
from sqlalchemy import CHAR
from sqlalchemy import BigInteger
from sqlalchemy import Column as SQLColumn
from sqlalchemy import Date
from sqlalchemy import Enum
from sqlalchemy import Float
from sqlalchemy import Integer
from sqlalchemy import MetaData
from sqlalchemy import Numeric
from sqlalchemy import SmallInteger
from sqlalchemy import String
from sqlalchemy import Table
from sqlalchemy import Uuid
from sqlalchemy import case as sql_case
from sqlalchemy import create_engine
from sqlalchemy import event
from sqlalchemy import func
from sqlalchemy import select
from sqlalchemy.dialects import mssql
from sqlalchemy.dialects import mysql
from sqlalchemy.dialects import oracle
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects import registry
from sqlalchemy.dialects.sqlite.pysqlite import SQLiteDialect_pysqlite
from sqlalchemy.engine import Dialect
from sqlalchemy.exc import StatementError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import BindParameter
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.types import TypeDecorator
from sqlalchemy.types import TypeEngine

from datatables_backend import Column
from datatables_backend import DTResponse
from datatables_backend import OptionsCache
from datatables_backend import RowHooks
from datatables_backend.sqlalchemy import SQLTable

from .conftest import Store
from .conftest import exact_values
from .conftest import people
from .conftest import ranking
from .conftest import request
from .conftest import words_search
from .test_sql import ALL
from .test_sql import BUDGET
from .test_sql import CASCADE
from .test_sql import COLUMNS
from .test_sql import GENERATED
from .test_sql import PANE_OPTIONS
from .test_sql import Counted
from .test_sql import CountedBig
from .test_sql import CountedBigTwice
from .test_sql import ids
from .test_sql import listed
from .test_sql import storable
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
    a mistake the library misses in a list for one never created fails as the database's missing table. Each key is
    inserted, so an integer key is no identity (SQL Server) or serial (DuckDB) column."""
    return Table(
        'dtb_test_tags',
        MetaData(),
        SQLColumn('k', sql_type, primary_key=True, autoincrement=False),
        SQLColumn('label', String(10)),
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
    what its message names beside `ranked`, so that the app knows what to change, and what it must not say."""

    keys: object
    on: SQLTable
    names: tuple[str, ...]
    error: type[Exception]
    named: tuple[str, ...]
    unsaid: tuple[str, ...] = ()


#: What the message about a key column of no key kind names: the three kinds a key column stores (PRD-F48)
KINDS = ('whole number', 'text', 'UUID')


def wrong_kind(sql_type: TypeEngine[Any], key: object, *named: str) -> RankedMistake:
    """A list of one ``key`` for a key column of ``sql_type`` that stores no key kind (never created: it is refused
    before any statement), refused with a `TypeError` naming the kinds and ``named``."""
    return RankedMistake(
        [key], labels_table(sql_type), ('label',), TypeError, ('ranked needs a key column', *KINDS, *named)
    )


class Uppercased(String):
    """A text type of the app's own, no `TypeDecorator`: it stores text in upper case and reads it back in lower
    case, by processors of its own."""

    def bind_processor(self, dialect: Dialect) -> Any:
        return lambda value: value.upper() if isinstance(value, str) else value

    def result_processor(self, dialect: Dialect, coltype: object) -> Any:
        return lambda value: value.lower() if isinstance(value, str) else value


class Stringed(TypeDecorator[int]):
    """A whole number bound as its text: a conversion whose result is no whole number."""

    impl = Integer
    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Dialect) -> Any:
        return None if value is None else str(value)


class Shouted(String):
    """A type of an app's package whose name sorts before SQLAlchemy's and every dialect's."""

    __module__ = 'app.models'


#: PRD-F48's mistakes. A key not of the key column's kind names its own type and the kind, and the type a custom type
#: converted it to; a key column of no key kind names the kinds (a decimal one also the fix: an integer type, or a
#: scale of 0; a float one not); a decorator over a decorator names itself; a whole number outside the declared range
#: names the range and the wider type, and does not call the key one no row holds, since the column's database may
#: hold it; a mistake in a key names its place
RANKED_MISTAKES = [
    pytest.param(RankedMistake({2, 1}, table, ALL, TypeError, ('set',)), id='a set, which is no sequence'),
    pytest.param(RankedMistake('12', table, ALL, TypeError, ('str',)), id='a str'),
    pytest.param(RankedMistake(b'12', table, ALL, TypeError, ('bytes',)), id='bytes'),
    pytest.param(RankedMistake(bytearray(b'12'), table, ALL, TypeError, ('bytearray',)), id='a bytearray'),
    pytest.param(RankedMistake(memoryview(b'12'), table, ALL, TypeError, ('memoryview',)), id='a memoryview'),
    pytest.param(
        RankedMistake([1], labels_table(String(10)), ('label',), TypeError, ('int', 'stores text:', 'as a str.')),
        id='an int key of a text key column',
    ),
    pytest.param(
        RankedMistake(
            [1], labels_table(Uuid()), ('label',), TypeError, ('int', 'stores UUIDs:', 'as a uuid.UUID or its text.')
        ),
        id='an int key of a UUID key column',
    ),
    pytest.param(
        RankedMistake(['no-uuid'], labels_table(Uuid()), ('label',), ValueError, ('uuid.UUID or its text',)),
        id='text that is no UUID for a UUID key column',
    ),
    pytest.param(
        RankedMistake(['a\x00b'], labels_table(String(10)), ('label',), ValueError, ('UTF-8', 'NUL')),
        id='text with a NUL character',
    ),
    pytest.param(
        RankedMistake(['\ud800'], labels_table(String(10)), ('label',), ValueError, ('UTF-8', 'NUL')),
        id='text with a lone surrogate',
    ),
    pytest.param(
        RankedMistake([1, 10**10], labels_table(Numeric(10, 0)), ('label',), ValueError, ('ranked[1]', '10 digits')),
        id='a key wider than a Numeric(10, 0) declares',
    ),
    pytest.param(
        RankedMistake(
            [1], labels_table(CountedBigTwice()), ('label',), TypeError, ('CountedBigTwice', 'TypeDecorator')
        ),
        id='a key column of a decorator over a decorator',
    ),
    pytest.param(
        RankedMistake(['a'], labels_table(Uppercased(20)), ('label',), TypeError, ('Uppercased', 'SQLAlchemy type')),
        id="a key column of a type of the app's own",
    ),
    pytest.param(
        RankedMistake(
            [1, 2**63],
            labels_table(Numeric(38, 0)),
            ('label',),
            ValueError,
            ('ranked[1]', 'signed 64 bits', '-9223372036854775808 to 9223372036854775807'),
        ),
        id='a key past 64 bits for a Numeric(38, 0) key column',
    ),
    pytest.param(
        RankedMistake(
            [10**40], labels_table(Numeric(scale=0)), ('label',), ValueError, ('ranked[0]', 'signed 64 bits')
        ),
        id='a key past 64 bits for a whole-number Numeric of no precision',
    ),
    pytest.param(
        RankedMistake([Decimal('1E+5000000')], table, ALL, ValueError, ('ranked[0]', '-2147483648')),
        id='a Decimal of five million digits, refused at once',
    ),
    pytest.param(
        RankedMistake([5], labels_table(Stringed()), ('label',), TypeError, ('Stringed', 'str', 'whole number')),
        id='a key a custom type converts to text for a whole-number key column',
    ),
    pytest.param(
        RankedMistake(
            [date(2024, 3, 5)], labels_table(Date()), ('label',), TypeError, (*KINDS, 'Date'), ('Numeric(p, 0)',)
        ),
        id='a Date key column, even with a date key',
    ),
    pytest.param(wrong_kind(Numeric(10, 2), Decimal('1.50'), 'Integer'), id='a Numeric key column with a scale'),
    pytest.param(wrong_kind(Numeric(), 1, 'Integer'), id='a Numeric key column with no scale'),
    pytest.param(wrong_kind(Numeric(5, -2), 100, 'Integer'), id='a Numeric key column that rounds to hundreds'),
    pytest.param(
        RankedMistake(['a'], labels_table(Shouted(20)), ('label',), TypeError, ('Shouted', 'app.models')),
        id="a key column of a type of an app's package",
    ),
    pytest.param(
        RankedMistake(
            [1, -(2**63) - 1], labels_table(Numeric(38, 0)), ('label',), ValueError, ('ranked[1]', 'signed 64 bits')
        ),
        id='a key below 64 bits for a Numeric(38, 0) key column',
    ),
    pytest.param(
        RankedMistake([1.5], labels_table(Float()), ('label',), TypeError, KINDS, ('Integer',)), id='a Float key column'
    ),
    pytest.param(
        RankedMistake(
            [1, 2**70],
            table,
            ALL,
            ValueError,
            ('ranked[1]', '-2147483648', '2147483647', 'declare the column a BigInteger where'),
            ('no row holds',),
        ),
        id='a key outside the integer range',
    ),
    pytest.param(RankedMistake([1, None], table, ALL, TypeError, ('ranked[1]', 'None')), id='a None key'),
    pytest.param(
        RankedMistake([1, [2]], table, ALL, TypeError, ('ranked[1]', 'list', 'whole number')), id='a list as a key'
    ),
    pytest.param(
        RankedMistake([1, '2'], table, ALL, TypeError, ('str', 'stores whole numbers:', 'as an int.')),
        id='a str key of an integer key column',
    ),
    pytest.param(
        RankedMistake([1, True], table, ALL, TypeError, ('bool', 'whole number')),
        id='a bool key of an integer key column',
    ),
    pytest.param(
        RankedMistake([1, 2.0], table, ALL, TypeError, ('float', 'whole number')),
        id='a float key of an integer key column',
    ),
    pytest.param(
        RankedMistake([1, Decimal('1.5')], table, ALL, ValueError, ('whole number',)),
        id='a Decimal with a fraction for an integer key column',
    ),
    pytest.param(
        RankedMistake([1, Decimal('1.25')], table, ALL, ValueError, ('whole number',)),
        id='a Decimal that rounds down for an integer key column',
    ),
    pytest.param(
        RankedMistake([1, Decimal('sNaN')], table, ALL, ValueError, ('whole number',)),
        id='a signalling NaN for an integer key column',
    ),
    pytest.param(
        RankedMistake([1, Decimal('Infinity')], table, ALL, ValueError, ('whole number',)),
        id='a Decimal infinity for an integer key column',
    ),
    pytest.param(RankedMistake(list(range(1, 258)), table, ALL, ValueError, ('256',)), id='257 keys'),
    pytest.param(
        RankedMistake([1], pair_table, ('a', 'b'), ValueError, ('ranked needs', 'unique_key=')),
        id='a key of two columns',
    ),
]


@pytest.mark.parametrize('mistake', RANKED_MISTAKES)
async def test_an_apps_mistake_in_a_ranked_list_raises_before_any_statement_and_says_what_to_change(
    session: Session, async_session: AsyncSession, mistake: RankedMistake
):
    """PRD-F48: each mistake of the app in a list raises `TypeError` or `ValueError` from `fetch_sync` and from `fetch`
    before anything is queried, with a message that names `ranked`, the mistake and the fix. Catches a mistake answered
    as a user's (an `errorCode`), left to the database or the driver (a `str` key that SQLite compares as text and
    finds nothing, a set whose order is lost, a fraction no integer column holds, a date key column whose driver
    truncates a `datetime`; a key column the list is not refused for fails as the database's missing table), raised
    after the counts ran, checked on one of the two paths only, or told with a message the app cannot act on (the
    wrong type without the kind it should be, a decimal column without the type to declare, an out-of-range key
    called one no row holds)."""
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
        assert [name for name in mistake.named if name not in message] == [], message
        assert [word for word in mistake.unsaid if word in message] == [], message


class ReadKeys(list[int]):
    """A list that counts the keys read from it."""

    read = 0

    def __iter__(self) -> Iterator[int]:
        for key in super().__iter__():
            self.read += 1
            yield key


def test_a_ranked_list_far_too_long_is_refused_at_its_257th_key(session: Session):
    """PRD-C17, PRD-F48: whole numbers that share one hash make each further key slower to tell apart: 10,000 of them
    took 0.67 s before the refusal. Catches the whole list read before it is counted."""
    keys = ReadKeys(range(1, 10_001))
    with pytest.raises(ValueError, match='more than 256 different keys'):
        table.fetch_sync(request(*ALL), session, **ranking(keys))
    assert keys.read == 257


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


class Unhashed(str):
    """Text without a hash, as a class of an app's is that defines ``__eq__`` alone."""

    __slots__ = ()

    def __hash__(self) -> int:
        raise TypeError('unhashable type')


def test_a_ranked_key_of_a_text_class_of_the_apps_is_read_as_its_plain_text(session: Session):
    """PRD-F48, PRD-O9: a key whose class has no hash ranks its row as the same plain text does. Catches a list that
    fails the request with "unhashable type"."""
    served = loaded(String(10), {'a': 'first', 'b': 'second'}, session)
    response = served.fetch_sync(request('label'), session, **ranking([Unhashed('b'), Unhashed('a')]))
    assert [row['label'] for row in response.data] == ['second', 'first']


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


# -- the invariant over every key column type (PRD-F48) ---------------------------------------------------------------
# A key either ranks the row the database matched for it at the key's place, or is refused before any statement runs (a
# row matched under another spelling comes after the ranked rows, PRD-O9, which the walk's exact keys do not reach). The
# walk holds it for every type the dialect's module exports, with keys of each kind and the mistakes of each; the tests
# after it hold conversions the walk's types do not have (one that is not idempotent, one that takes text only, one that
# raises).

#: Three keys of 128 bits with letters in their hex digits; their ascending order, the tie-breaker's, is not the lists'
UUIDS = [
    uuid.UUID('0a1b2c3d-4e5f-4a6b-8c7d-9e0fa1b2c3d4'),
    uuid.UUID('f0e1d2c3-b4a5-4968-8776-655443322110'),
    uuid.UUID('7c6b5a49-3827-4165-a4b3-c2d1e0f9a8b7'),
]


class GUID(TypeDecorator[uuid.UUID]):
    """SQLAlchemy's documented "Backend-agnostic GUID Type": PostgreSQL's UUID there, else CHAR(32) of hex digits; it
    binds a `uuid.UUID` or its text in any spelling `uuid.UUID` reads, and reads back a `uuid.UUID`."""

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


class Lowered(TypeDecorator[str]):
    """Text stored in lower case: a conversion on the way in only, and one that is idempotent."""

    impl = String(20)
    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Dialect) -> Any:
        return value.lower() if isinstance(value, str) else value


class LowerBound(TypeDecorator[str]):
    """Text whose bound value is lowered in SQL: it compares the column with `lower(:value)`, which a key bound in the
    stored type would not."""

    impl = String(20)
    cache_ok = True

    def bind_expression(self, bindparam: BindParameter[str]) -> ColumnElement[str]:
        return func.lower(bindparam)


class LowerRead(TypeDecorator[str]):
    """Text read through `lower(...)` in SQL."""

    impl = String(20)
    cache_ok = True

    def column_expression(self, column: Any) -> Any:
        return func.lower(column)


class CaselessComparator(String.Comparator[str]):
    """Compares `lower(column)` with the lowered values."""

    def operate(self, op: Any, *other: Any, **kwargs: Any) -> Any:
        return op(func.lower(self.expr), *(func.lower(each) for each in other), **kwargs)


class Caseless(TypeDecorator[str]):
    """Text compared without case by its own comparator."""

    impl = String(20)
    cache_ok = True
    comparator_factory = CaselessComparator  # pyright: ignore[reportAssignmentType]  # documented by SQLAlchemy


class LowerProcessed(TypeDecorator[str]):
    """Text lowered by a bind processor of its own, which SQLAlchemy asks a decorator not to define."""

    impl = String(20)
    cache_ok = True

    def bind_processor(self, dialect: Dialect) -> Any:
        return lambda value: value.lower() if isinstance(value, str) else value


class CoercedToText(TypeDecorator[str]):
    """Text that has a value compared with it bound as plain text: a part of `TypeDecorator` that neither changes the
    comparison in SQL nor converts in Python, which a list must not take on trust either."""

    impl = String(20)
    cache_ok = True

    def coerce_compared_value(self, op: Any, value: Any) -> Any:
        return String()


class OverUppercased(TypeDecorator[str]):
    """A decorator that only converts in Python, over a type of the app's own (`Uppercased`)."""

    impl = Uppercased(20)
    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Dialect) -> Any:
        return value


#: Decorators a list bound in the stored type would bypass: no key column. Their parts: SQL around the bound value or
#: the column, a comparator, a bind processor of their own, and one no list of SQLAlchemy's names
BYPASSED = (LowerBound, LowerRead, Caseless, LowerProcessed, CoercedToText)

#: Key column types whose stored type is the app's own, not SQLAlchemy's: no key column, whatever it converts
APPS_OWN = (Uppercased, OverUppercased)

#: The answer to a list of keys: the labels of its rows in order, or the exception it is refused with
Expected = list[str] | type[Exception]


@dataclass(frozen=True)
class KeyCase:
    """A key column type, the kind it stores on the leg's database (None: no key kind), the rows a table keyed by it is
    loaded with (each key as inserted, with its label; none where every list is refused, so no table is needed), and
    each list with its answer."""

    sql_type: TypeEngine[Any]
    kind: str | None
    rows: dict[Any, str]
    lists: list[tuple[list[object], Expected]]


def variant(sql_type: TypeEngine[Any], dialect: Dialect) -> TypeEngine[Any]:
    """``sql_type``'s variant for ``dialect``, or ``sql_type``. SQLAlchemy keeps the variants in `_variant_mapping`,
    which no public name reads for one dialect."""
    variants: dict[str, TypeEngine[Any]] = getattr(sql_type, '_variant_mapping', None) or {}
    return variants.get(dialect.name, sql_type)


def stored_type(sql_type: TypeEngine[Any], dialect: Dialect) -> TypeEngine[Any]:
    """What a column of ``sql_type`` stores on ``dialect`` (PRD-F48): the declared type, its variant there included,
    and for a `TypeDecorator` the type it loads there, its variant included. The declared type, not the dialect's
    adaptation of it, gives an integer its range: Oracle adapts a `BigInteger` and a `SmallInteger` to its `INTEGER`."""
    stored = variant(sql_type, dialect)
    return variant(stored.load_dialect_impl(dialect), dialect) if isinstance(stored, TypeDecorator) else stored


#: The key kinds of PRD-F48 by the type stored, the first that matches deciding: a decorator over a decorator, and an
#: `Enum`, which is a `String`, store none; a `Numeric` is decided before, by its scale
STORED_KINDS: tuple[tuple[type, str | None], ...] = (
    (TypeDecorator, None),
    (Uuid, 'uuid'),
    (Enum, None),
    (String, 'text'),
    (Integer, 'int'),
)


def stored_kind(sql_type: TypeEngine[Any], dialect: Dialect) -> str | None:
    """The key kind ``sql_type`` stores on ``dialect``: whole numbers (an integer type whose range fits in 64 bits,
    signed or not, or a `Numeric` with a scale of 0 or with a precision and no scale, checked first since Oracle's
    `NUMBER` is both, but no `Float`, which is a `Numeric` with a precision and no scale), text, UUIDs, or None. A
    type of the app's own (`APPS_OWN`) or a decorator a list would bypass (`BYPASSED`) stores none."""
    if isinstance(sql_type, BYPASSED + APPS_OWN):
        return None
    stored = stored_type(sql_type, dialect)
    if isinstance(stored, Float):
        return None
    if isinstance(stored, Numeric):
        scale, precision = getattr(stored, 'scale', None), getattr(stored, 'precision', None)
        return 'int' if scale == 0 or (scale is None and precision is not None) else None
    if isinstance(stored, Integer):
        lowest, highest = integer_range(stored, dialect.name)
        return 'int' if lowest >= -(2**63) and highest <= 2**64 - 1 else None
    return next((kind for stored_class, kind in STORED_KINDS if isinstance(stored, stored_class)), None)


def signed(bits: int) -> tuple[int, int]:
    """The range of a signed integer of ``bits`` bits."""
    return -(2 ** (bits - 1)), 2 ** (bits - 1) - 1


def integer_ranges(dialect: str) -> list[tuple[type, tuple[int, int]]]:
    """The range each integer type of ``dialect`` declares, the most specific type first."""
    ranges: list[tuple[type, tuple[int, int]]] = []
    if dialect == 'duckdb':
        from duckdb_engine import datatypes as duck  # pyright: ignore[reportMissingImports]  # the duckdb group

        ranges += [
            (duck.UTinyInteger, (0, 2**8 - 1)),
            (duck.USmallInteger, (0, 2**16 - 1)),
            (duck.UInteger, (0, 2**32 - 1)),
            (duck.UBigInteger, (0, 2**64 - 1)),
            (duck.HugeInteger, signed(128)),
            (duck.UHugeInteger, (0, 2**128 - 1)),
            (duck.VarInt, signed(1024)),
        ]
    return [
        *ranges,
        (mssql.TINYINT, (0, 2**8 - 1)),
        (mysql.TINYINT, signed(8)),
        (mysql.MEDIUMINT, signed(24)),
        (BigInteger, signed(64)),
        (SmallInteger, signed(16)),
        (Integer, signed(32)),
    ]


def integer_range(stored: TypeEngine[Any], dialect: str) -> tuple[int, int]:
    """The range the integer type ``stored`` declares on ``dialect``: from zero up where it says it is unsigned
    (MySQL's)."""
    lowest, highest = next(bounds for integer, bounds in integer_ranges(dialect) if isinstance(stored, integer))
    return (0, 2 * highest + 1) if getattr(stored, 'unsigned', False) and lowest < 0 else (lowest, highest)


#: The keys no whole-number key column takes, of another type (`TypeError`) or no whole number (`ValueError`)
NO_WHOLE_NUMBER: list[tuple[list[object], Expected]] = [
    ([True], TypeError),
    ([2.0], TypeError),
    (['2'], TypeError),
    ([UUIDS[0]], TypeError),
    ([Decimal('1.5')], ValueError),
    ([Decimal('NaN')], ValueError),
    ([Decimal('-Infinity')], ValueError),
]


def whole_number_case(sql_type: TypeEngine[Any], stored: TypeEngine[Any], dialect: str) -> KeyCase:
    """A whole-number key column, loaded at both ends of the range a list takes for it: an integer type's declared
    range or a `Numeric(p, 0)`'s digits, within signed 64 bits (an unsigned BIGINT's keys stop at 2**63 - 1); the next
    numbers are refused. Its keys are `int` or a whole `Decimal`, as a `Numeric(p, 0)` row carries, and a key given both
    ways is one key."""
    if isinstance(stored, Numeric):
        precision = stored.precision
        assert precision is not None, 'each Numeric(p, 0) of the walk declares its digits'
        declared = (-(10**precision - 1), 10**precision - 1)
    else:
        declared = integer_range(stored, dialect)
    lowest, highest = max(declared[0], -(2**63)), min(declared[1], 2**63 - 1)
    outside: list[tuple[list[object], Expected]] = [
        ([key], ValueError) for key in (highest + 1, lowest - 1, Decimal(highest + 1))
    ]
    lists: list[tuple[list[object], Expected]] = [
        ([2, highest, 3, lowest, 1], ['two', 'max', 'min', 'one']),
        ([Decimal(highest), Decimal('2.00'), Decimal(lowest)], ['max', 'two', 'min']),
        ([Decimal(2), 1, 2], ['two', 'one']),
        *outside,
        *NO_WHOLE_NUMBER,
    ]
    return KeyCase(sql_type, 'int', {lowest: 'min', 1: 'one', 2: 'two', highest: 'max'}, lists)


#: Text keys: compared exactly (no row differs from another only in case, as a leg's collation may fold it), with one
#: held by no row, one longer than any text column of the walk declares (whose driver might cut it to the column's
#: length, or refuse it); and keys of another type
TEXT_ROWS = {'alpha': 'a', 'Beta': 'b', 'gamma': 'g'}
TEXT_LISTS: list[tuple[list[object], Expected]] = [
    (['gamma', 'zeta', 'Beta', 'alpha'], ['g', 'b', 'a']),
    (['alpha' + 'x' * 60, 'gamma'], ['g']),
    ([1], TypeError),
    ([UUIDS[0]], TypeError),
    ([b'alpha'], TypeError),
]

#: UUID keys as `uuid.UUID` and as text in other spellings `uuid.UUID` reads (braced, 32 hex digits, upper case, a
#: URN); one key in three spellings is one key
UUID_RANKS: list[tuple[list[object], Expected]] = [
    ([UUIDS[2], UUIDS[0], UUIDS[1]], ['three', 'one', 'two']),
    ([f'{{{UUIDS[1]}}}', UUIDS[2].hex.upper(), str(UUIDS[0]).upper()], ['two', 'three', 'one']),
    ([f'urn:uuid:{UUIDS[2]}', UUIDS[2], str(UUIDS[2])], ['three']),
]
UUID_MISTAKES: list[tuple[list[object], Expected]] = [(['no-uuid'], ValueError), ([1], TypeError), ([b'x'], TypeError)]


def uuid_rows(stored: TypeEngine[Any]) -> dict[Any, str]:
    """`UUIDS`' rows, as a `Uuid` column binds them: a `uuid.UUID`, or its text with ``as_uuid=False``."""
    as_uuid = getattr(stored, 'as_uuid', True)
    return {key if as_uuid else str(key): label for key, label in zip(UUIDS, ['one', 'two', 'three'], strict=True)}


def key_case(sql_type: TypeEngine[Any], sample: object, dialect: Dialect) -> KeyCase:
    """The case of a key column of ``sql_type`` on ``dialect``, by the kind it stores; a type of no key kind refuses
    a list of ``sample``, a value it holds, and lists of whole numbers and of text, whatever the keys."""
    kind = stored_kind(sql_type, dialect)
    stored = stored_type(sql_type, dialect)
    if kind is None:
        keys = [[1], ['alpha'], *([[sample]] if sample is not GENERATED else [])]
        return KeyCase(sql_type, None, {}, [(each, TypeError) for each in keys])
    if kind == 'text':
        return KeyCase(sql_type, kind, TEXT_ROWS, TEXT_LISTS)
    if kind == 'uuid':
        return KeyCase(sql_type, kind, uuid_rows(stored), [*UUID_RANKS, *UUID_MISTAKES])
    return whole_number_case(sql_type, stored, dialect.name)


def key_types(dialect: Dialect) -> list[tuple[TypeEngine[Any], object]]:
    """Every type the dialect's module exports (`storable`, each with a value it holds), and the key types it does not
    list: a `Numeric` of scale 0, of none with a precision and of neither, a `Float` with a precision, a `Uuid` of
    text, a variant for the leg's database that stores a key kind
    and one that stores none, and decorators over a type of each kind, of a decorator, over Oracle's `NUMBER`, and
    each a list would bypass (`BYPASSED`), and a type of the app's own, alone and under a decorator (`APPS_OWN`)."""
    name = dialect.name
    extra: list[tuple[TypeEngine[Any], object]] = [
        (Numeric(10, 0), 1),
        (Numeric(12), 1),
        (Numeric(), Decimal(1)),
        (Float(53), 1.5),
        (Uuid(as_uuid=False), str(UUIDS[0])),
        (Date().with_variant(Integer(), name), 1),
        (Integer().with_variant(Date(), name), date(2024, 3, 5)),
        (Lowered(), 'alpha'),
        *((decorator(), 'alpha') for decorator in BYPASSED),
        (Uppercased(20), 'alpha'),
        (OverUppercased(), 'alpha'),
        (Counted(), 1),
        (CountedBig(), 1),
        (CountedBigTwice(), 1),
    ]
    if name == 'oracle':
        extra.append((oracle.NUMBER(10, 0), 1))
    if name in ('mysql', 'mariadb'):
        extra.append((mysql.BIGINT(unsigned=True), 1))  # a common key type: Laravel's `id()`
    if name == 'duckdb':
        from duckdb_engine import datatypes as duck  # pyright: ignore[reportMissingImports]  # the duckdb group

        extra += [(duck.UHugeInteger(), 1), (duck.VarInt(), 1)]
    return [*storable(name, dialect.driver), *extra]


def key_cases(dialect: Dialect) -> list[KeyCase]:
    """The walk's cases: one for each of `key_types`, and the GUID type, which stores UUIDs on PostgreSQL and text
    elsewhere and takes any UUID spelling both ways; text that is no UUID its conversion refuses (`TypeError`) except
    on PostgreSQL, where it passes as text and is no UUID (`ValueError`)."""
    native = dialect.name == 'postgresql'
    guid = KeyCase(
        GUID(),
        'uuid' if native else 'text',
        uuid_rows(Uuid()),
        [*UUID_RANKS, (['no-uuid'], ValueError if native else TypeError)],
    )
    return [*(key_case(sql_type, sample, dialect) for sql_type, sample in key_types(dialect)), guid]


def keyed(case: KeyCase, session: Session) -> str | None:
    """`dtb_test_tags` keyed by the case's type and loaded with its rows, committed; or, where the database cannot
    create that key or hold those rows (a type that is no key there, such as a text of no length on MySQL or a CLOB on
    Oracle), the database's reason, with no table left. A case of no rows needs no table."""
    if not case.rows:
        return None
    source = keyed_source(case.sql_type)
    try:
        source.create(session.connection())
        session.execute(source.insert(), [{'k': key, 'label': label} for key, label in case.rows.items()])
        session.commit()
    except StatementError as error:
        session.rollback()
        source.drop(session.connection(), checkfirst=True)  # a database that commits DDL at once keeps the table
        session.commit()
        return str(error.orig or error)[:100]
    return None


def refused_as(error: Exception, sent: list[str]) -> object:
    """The exception a list is refused with, when it is refused before any statement and its message names `ranked`;
    else what went wrong."""
    if sent:
        return f'{type(error).__name__} after {len(sent)} statements: {str(error)[:80]}'
    if 'ranked' not in str(error):
        return f'{type(error).__name__} that does not name ranked: {str(error)[:80]}'
    return ValueError if isinstance(error, ValueError) else TypeError


def labels_of(response: DTResponse) -> object:
    """The labels of an answer's rows in order, or the error it was answered with."""
    return [row['label'] for row in response.data] if response.error is None else f'answered {response.error}'


def synced(listing: SQLTable, keys: list[object], session: Session, sent: list[str]) -> object:
    """What `fetch_sync` makes of ``keys``: `labels_of` the answer, `refused_as`, or the other error it raised."""
    sent.clear()
    try:
        response = listing.fetch_sync(request('label'), session, **ranking(keys))
    except (TypeError, ValueError) as error:
        return refused_as(error, sent)
    except Exception as error:  # every case's failure in one run; the rollback keeps the session usable for the next
        session.rollback()
        return f'{type(error).__name__}: {str(error)[:100]}'
    return labels_of(response)


async def fetched(listing: SQLTable, keys: list[object], async_session: AsyncSession, sent: list[str]) -> object:
    """What `fetch` makes of ``keys``, as `synced` says."""
    sent.clear()
    try:
        response = await listing.fetch(request('label'), async_session, **ranking(keys))
    except (TypeError, ValueError) as error:
        return refused_as(error, sent)
    except Exception as error:  # every case's failure in one run; the rollback keeps the session usable for the next
        await async_session.rollback()
        return f'{type(error).__name__}: {str(error)[:100]}'
    return labels_of(response)


def answers(got: object, expected: Expected) -> bool:
    """Whether ``got`` is the answer ``expected`` says."""
    return got == expected


async def misanswered(
    case: KeyCase, session: Session, async_session: AsyncSession, sent: list[str]
) -> list[tuple[str, list[object], str, object]]:
    """Each list of the case that `fetch_sync` or `fetch` answers otherwise than it should, with what it got."""
    listing = SQLTable(keyed_source(case.sql_type), [Column('label')])
    wrong = []
    for keys, expected in case.lists:
        for path, got in (
            ('fetch_sync', synced(listing, keys, session, sent)),
            ('fetch', await fetched(listing, keys, async_session, sent)),
        ):
            if not answers(got, expected):
                wrong.append((repr(case.sql_type), keys, path, got))
    return wrong


async def unkeyed(case: KeyCase, session: Session, async_session: AsyncSession) -> None:
    """The case's table dropped through the async session, once the sync session's reads have ended (a server waits
    for them to drop it): asyncpg keeps each statement it prepared, and the next case's table of the same name but
    another type makes them stale unless the drop goes through its own engine, which then clears them."""
    session.rollback()
    if case.rows:
        source = keyed_source(case.sql_type)
        await (await async_session.connection()).run_sync(source.drop)
        await async_session.commit()


async def test_every_key_column_type_ranks_each_key_or_refuses_the_list_before_any_statement(
    session: Session, async_session: AsyncSession
):
    """PRD-F48, PRD-O9: on every type the dialect's module exports and the key types it does not list (`key_cases`), a
    list in the form the app compares the key column with either ranks every row it matches in the list's order, through
    `fetch_sync` and `fetch`, or is refused with the `TypeError` or `ValueError` the rule names, naming `ranked`, before
    any statement: whole numbers at both ends of the declared range and as a whole `Decimal`, text exactly, a UUID in
    every spelling; a key column that stores no key kind (a date, a decimal with a scale or none, a float, binary, a
    boolean, an `Enum`, JSON, a decorator over a decorator or one that changes the comparison in SQL, an unknown type)
    refuses even a list of its own values. Catches a driver's error after a statement ran (a number its server's type
    cannot bind, a spelling a native UUID column refuses), a matched row ranked as no key or dropped, a key compared in
    another form than the stored one (a UUID's text, a whole `Decimal`, a `Numeric(p, 0)` row read back as a `Decimal`),
    a variant or a decorator classed by its base type, a decorator's SQL comparison bypassed in silence, and a key kind
    refused. A type the database cannot key or load (each named in the message of a failure) is left out: it is no key
    column there; the walk then still needs a case of each kind to have run."""
    sent: list[str] = []
    event.listen(session.get_bind(), 'before_cursor_execute', lambda *args: sent.append(args[2]))
    event.listen(async_session.get_bind(), 'before_cursor_execute', lambda *args: sent.append(args[2]))
    failures, unkeyable, exercised = [], [], set()
    for case in key_cases(session.get_bind().dialect):
        problem = keyed(case, session)
        if problem is not None:
            unkeyable.append((repr(case.sql_type), problem))
            continue
        exercised.add(case.kind)
        failures += await misanswered(case, session, async_session, sent)
        await unkeyed(case, session, async_session)
    unkeyed_text = '\n'.join(f'not a key column here: {each}' for each in unkeyable)
    assert failures == [], '\n'.join([*map(repr, failures), unkeyed_text])
    assert exercised == {None, 'int', 'text', 'uuid'}, unkeyed_text


#: Whole numbers of a `Numeric(38, 0)` key, each within the signed 64 bits a list takes: one past 53 bits (a
#: float's), and the largest
WIDE = {1: 'one', 2**55 + 1: 'k55', 2**63 - 1: 'max'}

#: The labels of `WIDE`'s rows for the list [2**63 - 1, 2**55 + 1, 1], by database where they are not in the list's
#: order. On SQLite, SQLAlchemy writes a `Numeric` through a float, so the rows inserted as 2**55 + 1 and 2**63 - 1
#: hold other numbers, which no key finds (`docs/databases.md`, SQLite)
WIDE_ANSWERS = {'sqlite': ['one']}


def test_whole_numbers_of_64_bits_rank_their_rows_on_a_wide_decimal_key(session: Session):
    """PRD-F48, PRD-O9: on a `Numeric(38, 0)` key column, the keys 2**63 - 1, 2**55 + 1 and 1 rank their rows in the
    list's order, on every database but SQLite (`WIDE_ANSWERS`); 2**63 is refused (the mistakes above). Catches a list
    typed by its first number (PostgreSQL's INTEGER for 2**63 - 1), a key bound through a float, and a decimal key
    column refused for a precision wider than 64 bits. The read-back through a float shows on SQLite alone, where the
    next test holds it."""
    wide = loaded(Numeric(38, 0), {Decimal(key): label for key, label in WIDE.items()}, session)
    answer = ranked_labels(wide, [2**63 - 1, 2**55 + 1, 1], session)
    assert answer == WIDE_ANSWERS.get(session.get_bind().dialect.name, ['max', 'k55', 'one'])
    smallest_first = ranked_labels(wide, [1, 2**55 + 1, 2**63 - 1], session)
    assert smallest_first == WIDE_ANSWERS.get(session.get_bind().dialect.name, ['one', 'k55', 'max'])


#: A key of SQLite's own `NUMERIC(18, 0)`, which SQLite holds as an integer (no table of the leg: an in-memory database)
sqlite_decimal_keys = Table(
    'decimal_keys',
    MetaData(),
    SQLColumn('k', Numeric(18, 0), primary_key=True),
    SQLColumn('label', String),
)


def test_an_unsigned_64_bit_key_column_is_ranked(session: Session):
    """PRD-F48: MySQL's `BIGINT UNSIGNED`, the usual key there, holds numbers up to 2^64 - 1, which 64 bits hold, so a
    list ranks its rows. Catches the column refused as wider than a key."""
    listing = loaded(mysql.BIGINT(unsigned=True).with_variant(BigInteger(), 'oracle'), {1: 'a', 2**62: 'b'}, session)
    assert ranked_labels(listing, [2**62, 1], session) == ['b', 'a']


class AppsInteger(Integer):
    """An integer type of the app's own."""


def test_a_key_column_of_an_apps_integer_type_is_ranked_where_its_variant_is_a_library_type(session: Session):
    """PRD-F48, PRD-D22: a key column is what its variant for the database says, so an app's own type, refused as a list
    would bypass what it converts, is ranked where `with_variant` stores a plain `Integer`, of the same range too.
    Catches a variant read only where its range is another, by which the app's fix for the refusal changes nothing."""
    declared = AppsInteger().with_variant(Integer(), session.get_bind().dialect.name)
    assert ranked_labels(loaded(declared, {1: 'a', 2: 'b'}, session), [2, 1], session) == ['b', 'a']


class OwnDialect(SQLiteDialect_pysqlite):
    """A dialect of a package outside SQLAlchemy, here this one, as DuckDB's is: SQLite under a driver of its own."""

    driver = 'dtb_own'
    supports_statement_cache = True


registry.register('sqlite.dtb_own', __name__, 'OwnDialect')


class OwnText(String):
    """A text type of the package of `OwnDialect`."""


class UHugeInteger(Integer):
    """An integer type of the package of `OwnDialect` named as DuckDB's unsigned one of 128 bits."""


def test_a_key_column_of_a_type_the_dialects_own_package_defines_is_ranked():
    """PRD-F48: a dialect outside SQLAlchemy (duckdb_engine's) defines column types in its own package, which its tables
    are reflected with, so such a type is no type of the app's and its rows are ranked; one that holds more than 64 bits
    is refused, as no driver binds it alike. Catches every table of such a dialect refused."""
    engine = create_engine('sqlite+dtb_own://')
    with Session(engine) as own_session:
        assert ranked_labels(loaded(OwnText(20), {'x': 'a', 'y': 'b'}, own_session), ['y', 'x'], own_session) == [
            'b',
            'a',
        ]
        with pytest.raises(TypeError, match='UHugeInteger'):
            labels_table(UHugeInteger()).fetch_sync(request('label'), own_session, **ranking([1]))
    engine.dispose()


class Careful(TypeDecorator[str]):
    """Text stored in lower case by a type that defines everything a list does not bypass: how a value is written into
    SQL text, copied, compared in Python and sorted, beside its conversion."""

    impl = String(20)
    cache_ok = True
    coerce_to_is_types = (type(None),)

    def process_bind_param(self, value: Any, dialect: Dialect) -> Any:
        return value.lower() if isinstance(value, str) else value

    def process_literal_param(self, value: Any, dialect: Dialect) -> str:
        return value.lower()

    def copy(self, **kw: Any) -> Any:
        return Careful()

    def compare_values(self, x: Any, y: Any) -> bool:
        return x == y

    @property
    def sort_key_function(self) -> Any:
        return str.lower


def test_a_key_type_may_define_what_a_list_does_not_bypass(session: Session):
    """PRD-F48: a list is bound in the stored type, so a custom type is refused for the parts that would bypass; these do
    not take part in a comparison in SQL. Catches a key column refused for one of them, which an app defines for its
    migrations or its unit of work."""
    listing = loaded(Careful(), {'x': 'a', 'y': 'b'}, session)
    assert ranked_labels(listing, ['Y', 'x'], session) == ['b', 'a']


def test_a_decimal_key_past_53_bits_ranks_its_row_as_the_database_holds_it():
    """PRD-F48, PRD-O9: on SQLite, a `Numeric(18, 0)` key holding 2**55 + 1 (written by SQLite itself, which keeps it
    an integer) ranks its row at the key's place, before the row of 7. Catches the key read back through SQLAlchemy's
    conversion of the column's type, which on a driver without decimals of its own (SQLite's, DuckDB's) goes through a
    float, reads 2**55 and ranks the row last."""
    engine = create_engine('sqlite://')
    sqlite_decimal_keys.metadata.create_all(engine)
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "INSERT INTO decimal_keys VALUES (36028797018963969, 'k55'), (7, 'seven')"
        )  # 2**55 + 1
    keys = SQLTable(sqlite_decimal_keys, [Column('label')])
    with Session(engine) as database_session:
        labels = ranked_labels(keys, [2**55 + 1, 7], database_session)
    engine.dispose()
    assert labels == ['k55', 'seven']


#: A text key declared over an INTEGER column of SQLite's, which the driver reads back as an `int` (no table of the
#: leg: an in-memory database)
sqlite_text_over_integers = Table(
    'text_keys',
    MetaData(),
    SQLColumn('k', String, primary_key=True),
    SQLColumn('label', String),
)


def test_a_text_key_ranks_its_row_when_the_driver_reads_the_key_as_another_type():
    """PRD-F48, PRD-O9: a key column declared `String` over SQLite's INTEGER column matches the text keys `3`, `1` and
    `2`, as the database compares them, and ranks their rows in the list's order, though the driver reads each key
    back as an `int`. Catches a row ranked against the key as the driver returns it, which no text key equals, so
    every matched row falls to the end in the tie-breaker's order with no error."""
    engine = create_engine('sqlite://')
    with engine.begin() as connection:
        connection.exec_driver_sql('CREATE TABLE text_keys (k INTEGER PRIMARY KEY, label TEXT)')
        connection.exec_driver_sql("INSERT INTO text_keys VALUES (1, 'one'), (2, 'two'), (3, 'three')")
    keys = SQLTable(sqlite_text_over_integers, [Column('label')])
    with Session(engine) as database_session:
        labels = ranked_labels(keys, ['3', '1', '2'], database_session)
    engine.dispose()
    assert labels == ['three', 'one', 'two']


#: The databases that pad a CHAR(n): they store `abc` in a CHAR(8) as `abc` and five blanks and match the key `abc`
#: without them, but its row reads back padded, so it comes after the ranked rows (PRD-O9). MEASURED 2026-12-20 in CI
#: on PostgreSQL, SQL Server and Oracle; MySQL and MariaDB read a CHAR back without its blanks, and SQLite and DuckDB
#: store no padding
PADDING = frozenset({'postgresql', 'mssql', 'oracle'})


def test_a_fixed_length_text_key_ranks_in_the_form_its_row_carries(session: Session):
    """PRD-F48, PRD-O9: on a CHAR(8) key column holding `abc` and `abcdefgh`, the keys exactly as the rows carry them
    (padded with blanks where the database pads) rank their rows in the list's order, both ways round; the keys as
    written, `abc` without its blanks first, come in the list's order where the database does not pad, and with `abc`
    last where it does (`PADDING`). Catches a fixed-length key the database does not match in the form its own rows carry, and
    a change in how a database or a driver compares a padded value, which turns the pin red."""
    source = keyed_source(CHAR(8))
    source.create(session.connection())
    session.execute(source.insert(), [{'k': 'abc', 'label': 'short'}, {'k': 'abcdefgh', 'label': 'full'}])
    carried = dict(session.execute(select(source.c.label, source.c.k)).all())
    listing = SQLTable(source, [Column('label')])
    assert ranked_labels(listing, [carried['short'], carried['full']], session) == ['short', 'full']
    assert ranked_labels(listing, [carried['full'], carried['short']], session) == ['full', 'short']
    unpadded = ranked_labels(listing, ['abc', 'abcdefgh'], session)
    assert unpadded == (['full', 'short'] if session.get_bind().dialect.name in PADDING else ['short', 'full'])


class Hashed(TypeDecorator[str]):
    """Text stored as its SHA-256 digest, which no row reads back as the text: a conversion that is not idempotent (a
    digest bound again is the digest of the digest), with none on the way out."""

    impl = String(64)
    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Dialect) -> Any:
        return hashlib.sha256(value.encode()).hexdigest() if isinstance(value, str) else value


def test_a_key_passes_a_conversion_that_is_not_idempotent_once(session: Session):
    """PRD-F48, PRD-O9: each key passes the custom type's conversion as it binds, once: the text keys of a column
    stored as their digests find and rank their rows (the list's order is not the digests'). Catches a key converted
    before it is bound, and so converted twice, which finds no row; and the rows ranked against the keys as passed
    instead of the stored form the page reads, which loses the list's order."""
    hashed = loaded(Hashed(), {'alpha': 'a', 'beta': 'b', 'gamma': 'g'}, session)
    assert ranked_labels(hashed, ['beta', 'alpha', 'gamma'], session) == ['b', 'a', 'g']


class Hexed(TypeDecorator[uuid.UUID]):
    """A UUID stored as its 32 hex digits, bound from its text only (`uuid.UUID(text).hex`, which a `uuid.UUID` makes
    raise) and read back as a `uuid.UUID`."""

    impl = CHAR(32)
    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Dialect) -> Any:
        return None if value is None else uuid.UUID(value).hex

    def process_result_value(self, value: Any, dialect: Dialect) -> Any:
        return None if value is None else uuid.UUID(value)


def test_text_keys_of_a_type_that_binds_only_text_rank_its_rows(session: Session):
    """PRD-F48, PRD-O9: a custom type's conversion on the way out is never applied to a key: a type that stores text,
    binds only text and reads back a `uuid.UUID` takes text keys in three spellings and ranks their rows. Catches the
    list bound as the type reads it back (a `uuid.UUID`, which its binding refuses with a driver's error) instead of
    as the app passed it, and the page's key read through that conversion, which matches no stored-form key."""
    rows = {str(key): label for key, label in zip(UUIDS, ['one', 'two', 'three'], strict=True)}
    keys = [f'{{{UUIDS[1]}}}', UUIDS[2].hex.upper(), str(UUIDS[0])]
    assert ranked_labels(loaded(Hexed(), rows, session), keys, session) == ['two', 'three', 'one']


#: The codes `LookedUp` stores its names as
CODES = {'alpha': 1, 'beta': 2, 'gamma': 3}


class LookedUp(TypeDecorator[str]):
    """A name stored as its code from a table of the app's own; a name the table lacks raises its `KeyError`."""

    impl = Integer
    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Dialect) -> Any:
        return None if value is None else CODES[value]


async def test_a_key_its_conversion_refuses_is_named_by_its_place_and_never_its_value(
    session: Session, async_session: AsyncSession
):
    """PRD-F48: whatever a custom type's conversion raises for a key is a `TypeError` from `fetch_sync` and `fetch`
    before any statement, naming `ranked`, the key's place in the list and the conversion, never the key, with the
    conversion's error chained; the names the conversion takes find and rank their rows. Catches an error other than
    `TypeError`, `ValueError` or `AttributeError` escaping as itself, a message that quotes the key (which may be the
    app's secret), the original error lost, and a list converted once before it is bound and again as it binds."""
    looked_up = loaded(LookedUp(), {'alpha': 'a', 'beta': 'b', 'gamma': 'g'}, session)
    session.commit()  # seen by the async session
    assert ranked_labels(looked_up, ['gamma', 'alpha'], session) == ['g', 'a']
    sent: list[str] = []
    event.listen(session.get_bind(), 'before_cursor_execute', lambda *args: sent.append(args[2]))
    event.listen(async_session.get_bind(), 'before_cursor_execute', lambda *args: sent.append(args[2]))
    keys = ['beta', 'gamma', 'kept-secret']
    with pytest.raises(TypeError) as synced_error:
        looked_up.fetch_sync(request('label'), session, **ranking(keys))
    with pytest.raises(TypeError) as fetched_error:
        await looked_up.fetch(request('label'), async_session, **ranking(keys))
    assert sent == []
    for raised in (synced_error, fetched_error):
        message = str(raised.value)
        assert 'ranked' in message, message
        assert 'conver' in message, message
        assert 'ranked[2]' in message, message
        assert 'kept-secret' not in message, message
        assert isinstance(raised.value.__cause__, KeyError)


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
        cached.fetch_sync(request(*ALL), session, cache_namespace='app', **extra)
        for extra in ({}, ranking([2, 1]), ranking([5, 4, 3]))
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
    first = listing.fetch_sync(params, session, cache_namespace='app', **ranking([1, 2]))
    read = len(sent)
    sent.clear()
    listing.fetch_sync(params, session, cache_namespace='app', **ranking([1, 2]))
    served = len(sent)
    sent.clear()
    other = listing.fetch_sync(params, session, cache_namespace='app', **ranking([5, 4, 3]))
    assert served < read
    assert len(sent) == served
    assert other.searchPanes == first.searchPanes


# -- a table linked to a graph view: more keys than a list holds (PRD-F31, #734) --------------------------------------
# The SQL of docs/usage.md's recipe on whatever DTB_SQL_URL names; tests/test_usage.py runs its routes on SQLite.

#: 5,000 nodes, an odd `id` labelled `open` and an even one `closed`, and the stored selections: `dtb_test_tags` and
#: `dtb_test_stamps` (dropped before each test), created by each test that loads them
nodes = Table(
    'dtb_test_tags',
    MetaData(),
    SQLColumn('id', Integer, primary_key=True, autoincrement=False),
    SQLColumn('label', String(10)),
)
selections = Table(
    'dtb_test_stamps',
    MetaData(),
    SQLColumn('selection', String(10), primary_key=True),
    SQLColumn('node_id', Integer, primary_key=True, autoincrement=False),
)
NODE_COLUMNS = [Column('id', type='number'), Column('label')]
NODES = 5_000


def loaded_nodes(session: Session) -> None:
    """`nodes` created and loaded, committed so the async session reads them."""
    nodes.create(session.connection())
    rows = [{'id': key, 'label': 'open' if key % 2 else 'closed'} for key in range(1, NODES + 1)]
    session.execute(nodes.insert(), rows)
    session.commit()


async def test_a_scope_over_a_selection_table_keeps_the_rows_of_257_and_of_4000_keys(
    session: Session, async_session: AsyncSession
):
    """PRD-F31, PRD-C15: a scope that reads the selected keys by a subquery, the form docs/usage.md gives above 256
    keys, makes the selected rows the table: `recordsTotal` is their number, a search shrinks only `recordsFiltered`,
    and the rows come in the key's order though the keys were stored in the reverse one. Each selection stores one
    total. Catches a scope whose subquery an engine refuses or reads otherwise at that size, one left out of a count,
    and two selections, which differ in one bound value inside the subquery, that share a cached total."""
    loaded_nodes(session)
    selections.create(session.connection())
    stored = {'small': range(NODES, NODES - 257, -1), 'large': range(NODES, NODES - 4_000, -1)}
    session.execute(
        selections.insert(), [{'selection': name, 'node_id': key} for name, keys in stored.items() for key in keys]
    )
    session.commit()
    store = Store()
    cached, uncached = SQLTable(nodes, NODE_COLUMNS, total_cache=store), SQLTable(nodes, NODE_COLUMNS)
    everything, searched = request('id', 'label'), request('id', 'label', search={'value': 'open'})
    for name, keys in stored.items():
        scope = nodes.c.id.in_(select(selections.c.node_id).where(selections.c.selection == name))
        ascending = sorted(keys)
        odd = [key for key in ascending if key % 2]
        for params, rows in ((everything, ascending), (searched, odd)):
            for response in (
                cached.fetch_sync(params, session, scope=scope, cache_namespace='app'),
                await uncached.fetch(params, async_session, scope=scope, cache_namespace='app'),
            ):
                assert ids(response) == rows[:10]
                assert (response.recordsTotal, response.recordsFiltered) == (len(keys), len(rows))
    assert store.puts == 2


# -- a query text alone: the rows the app's full-text ranking matches, best first (PRD-F50, #603) --------------------
# On whatever DTB_SQL_URL names, with a ranking every dialect runs: tests/test_sql_vector_sqlite.py holds SQLite's FTS5,
# child texts and what the statements carry.

#: The table of a text alone, created by each test that loads it: `dtb_test_tags` (dropped before each test) keyed by
#: `id`, each key inserted (no identity or serial column), with a label the text is matched in, a weight that scores
#: it and a team for the filters
labelled = Table(
    'dtb_test_tags',
    MetaData(),
    SQLColumn('id', Integer, primary_key=True, autoincrement=False),
    SQLColumn('label', String(20)),
    SQLColumn('weight', Integer),
    SQLColumn('team', String(10)),
)
LABELLED_COLUMNS = [Column('id'), Column('label'), Column('team')]
LABELLED = ('id', 'label', 'team')


def by_words(text: Any) -> tuple[Any, Any]:
    """The tests' full-text ranking on every dialect (PRD-F50): a row matches where its label holds the text, and
    scores its weight, 10 more where the label starts with the text, so that the score reads the bound text too.
    SQLAlchemy's `contains` and `startswith` write each dialect's LIKE and concatenation."""
    starts = labelled.c.label.startswith(text)
    return labelled.c.label.contains(text), sql_case((starts, labelled.c.weight + 10), else_=labelled.c.weight)


def loaded_labels(session: Session, rows: list[tuple[int, str, int, str]]) -> None:
    """`labelled` created and loaded with ``rows`` (id, label, weight, team), committed so the async session reads
    them."""
    labelled.create(session.connection())
    session.execute(
        labelled.insert(),
        [{'id': key, 'label': label, 'weight': weight, 'team': team} for key, label, weight, team in rows],
    )
    session.commit()


#: The rows of a text alone, (id, label, weight, team). `kiwi`'s score, its weight and 10 more at the label's start:
#: 9, 8 and 7 19, 6 17, 2 and 4 15, 1 12, 5 7 (`a kiwi`, its weight highest but for theirs); 3 matches no `kiwi`. Each
#: of 7, 8 and 9 is left out by one filter of the tests below: 7 by the base filter (`violet`), 8 by the scope, 9 by
#: the search `e` (`tan`: no column of it holds an `e`)
WORDS = [
    (1, 'kiwi', 2, 'red'),
    (2, 'kiwi tart', 5, 'blue'),
    (3, 'fig', 9, 'red'),
    (4, 'kiwi', 5, 'red'),
    (5, 'a kiwi', 7, 'red'),
    (6, 'kiwi', 7, 'blue'),
    (7, 'kiwi', 9, 'violet'),
    (8, 'kiwi', 9, 'red'),
    (9, 'kiwi', 9, 'tan'),
]
#: The rows the base filter and the scope leave: every row but 7 and 8
WORDS_TOTAL = 7
#: Each case's request and rows for `kiwi` (`top_k` 3), reckoned by hand from `WORDS`' scores, a tie by the key
WORDS_ALONE = [
    # 9 (19), 6 (17), 2 and 4 (15): the request filters nothing, so the text alone is what narrows it
    pytest.param({}, [9, 6, 2], id='no filter of the request'),
    # without 9: 6 (17), 2 and 4 (15). Without the text's part of the score, 5 and 6 (7) come first
    pytest.param({'search': {'value': 'e', 'regex': False}}, [6, 2, 4], id='a search, a tie by the key'),
    # blue rows 2 and 6: 6 (17), 2 (15)
    pytest.param({'column_search': {'team': {'value': 'blue'}}}, [6, 2], id='a column search, fewer rows than top_k'),
]


def text_alone(**options: Any) -> SQLTable:
    """`labelled` with the full-text ranking `by_words` and `top_k` 3, no `vector_search`, under the base filter `team`
    not `violet`, with ``options``."""
    return SQLTable(
        labelled,
        LABELLED_COLUMNS,
        base_filter=labelled.c.team != 'violet',
        full_text_search=words_search(by_words, 3),
        **options,
    )


@pytest.mark.parametrize(('body', 'expected'), WORDS_ALONE)
async def test_a_query_text_alone_answers_the_top_k_matches_best_score_first_under_every_filter_on_every_dialect(
    session: Session, async_session: AsyncSession, body: dict[str, Any], expected: list[int]
):
    """PRD-F50 (#603), PRD-F1, PRD-F31: on the leg's database, `fetch_sync` and `fetch` answer a query text without a
    query vector, on a table that declares no `vector_search`, with the rows the app's condition matches among those
    the base filter, the scope and the request's search or column search leave, best score first, a tie by the key,
    at most `top_k` (3), in that order (no applied order): `WORDS_ALONE` holds each case's reckoning; `recordsTotal` is
    the 7 rows the base filter and the scope leave, `recordsFiltered` the rows kept. Catches the text refused (the
    release before #603), the text half's statement or its binding of the text refused by the dialect, a filter left
    out (7, 8 or 9 first), the search text dropped (PRD-F1: 9 first), the score read without the text, a tie by the key
    descending (6, 4, 2), the cut not taken, and `recordsFiltered` read as the total (PRD-C8's shortcut, 7, where the
    request filters nothing else), as the matches or as `top_k`."""
    loaded_labels(session, WORDS)
    table = text_alone()
    params = request(*LABELLED, **body)
    scope = labelled.c.id != 8
    responses = [
        table.fetch_sync(params, session, scope=scope, query_text='kiwi'),
        await table.fetch(params, async_session, scope=scope, query_text='kiwi'),
    ]
    for response in responses:
        assert (ids(response), response.recordsTotal, response.recordsFiltered) == (
            expected,
            WORDS_TOTAL,
            len(expected),
        )


async def test_a_query_text_alones_rows_are_ordered_by_an_applied_order_and_paged_on_every_dialect(
    session: Session, async_session: AsyncSession
):
    """PRD-F50 (#603), PRD-O11: the rows `kiwi` keeps under the search `e` (6, 2, 4, `WORDS_ALONE`'s second case) come
    in an applied order, the key descending (6, 4, 2), and a page of one row from the second is the second row kept
    (2), `recordsFiltered` 3 in both, through `fetch_sync` and `fetch`. Catches an applied order ignored, one applied
    before the cut (the three largest keys that match, 6, 5, 4), and a page cut before the ranking or out of its
    order."""
    loaded_labels(session, WORDS)
    table = text_alone()
    searched = {'search': {'value': 'e', 'regex': False}}
    cases = [
        (request(*LABELLED, order=[{'column': 0, 'dir': 'desc'}], **searched), [6, 4, 2]),
        (request(*LABELLED, start=1, length=1, **searched), [2]),
    ]
    scope = labelled.c.id != 8
    for params, expected in cases:
        responses = [
            table.fetch_sync(params, session, scope=scope, query_text='kiwi'),
            await table.fetch(params, async_session, scope=scope, query_text='kiwi'),
        ]
        for response in responses:
            assert (ids(response), response.recordsFiltered) == (expected, 3)


def test_a_bounded_filtered_count_cuts_a_query_text_alones_rows_kept_on_every_dialect(session: Session):
    """PRD-F50 (#603), PRD-C20: under `max_filtered_count` 2 the text alone is a filter as a query vector is, so the
    3 rows `kiwi` keeps where the request filters nothing else (9, 6, 2) are counted as 2, bounded, and the page ends
    at the bound (9, 6); the 2 a column search keeps (6, 2) are counted exactly. Catches the text not taken for a
    filter (no bound applied: 3, unbounded, or the total, 7), and a page that reads past the bound."""
    loaded_labels(session, WORDS)
    table = text_alone(max_filtered_count=2)
    scope = labelled.c.id != 8
    answers = [
        table.fetch_sync(request(*LABELLED, **body), session, scope=scope, query_text='kiwi')
        for body in ({}, {'column_search': {'team': {'value': 'blue'}}})
    ]
    assert [(ids(each), each.recordsFiltered, each.recordsFilteredBounded) for each in answers] == [
        ([9, 6], 2, True),
        ([6, 2], 2, False),
    ]


def test_a_query_text_reaches_postgresql_as_text(session: Session):
    """PRD-F50: the app's query is given a parameter typed as text, so that a function of any type takes it (`concat`,
    `to_jsonb`). Catches a parameter without a type, which PostgreSQL refuses there ("could not determine data type of
    parameter")."""
    if session.get_bind().dialect.name != 'postgresql':
        pytest.skip('PostgreSQL alone types a parameter by what it is given to')
    loaded_labels(session, WORDS)
    whole_label = words_search(lambda text: (labelled.c.label == func.concat(text, ' tart'), labelled.c.weight))
    table = SQLTable(labelled, LABELLED_COLUMNS, full_text_search=whole_label)
    assert ids(table.fetch_sync(request(*LABELLED), session, query_text='kiwi')) == [2]


def test_a_full_text_query_of_three_expressions_is_refused_when_the_table_is_built():
    """PRD-F50: a query returns the condition and the score. Catches a third expression taken, which fails the first
    request instead."""
    with pytest.raises(TypeError, match='full_text_search'):
        SQLTable(
            labelled,
            LABELLED_COLUMNS,
            full_text_search=words_search(lambda text: (*by_words(text), labelled.c.weight)),
        )


def test_the_last_panes_counts_are_its_own_and_every_other_pane_reads_the_requests_rows(session: Session):
    """PRD-R8, PRD-F50: with `kiwi tart` selected last in the pane `label` and the text `kiwi` alone (`top_k` 3), the page
    is row 2; `label` is counted within the text's own 3 rows without its selection (7, 8, 9, each `kiwi`), and `team`,
    a pane whose name sorts after it, within row 2. The names of the panes are texts of the request's own, as parsed
    from its body. Catches another pane counted within the last pane's rows, and the last pane known only by the very
    object that names it."""
    loaded_labels(session, WORDS)
    table = SQLTable(
        labelled,
        [Column('id'), Column('label', options=True), Column('team', options=True)],
        full_text_search=words_search(by_words, 3),
    )
    names = json.loads('["label", "team"]')
    body = json.loads('{"searchPanes": {"label": ["kiwi tart"]}, "searchPanesLast": "label"}')
    response = table.fetch_sync(request('id', *names, **body, **CASCADE), session, query_text='kiwi')
    assert ids(response) == [2]
    assert {
        name: {entry['value']: (entry['total'], entry['count']) for entry in entries}
        for name, entries in listed(response).items()
    } == {
        'label': {'a kiwi': (1, 0), 'fig': (1, 0), 'kiwi': (6, 3), 'kiwi tart': (1, 0)},
        'team': {'blue': (2, 1), 'red': (5, 0), 'tan': (1, 0), 'violet': (1, 0)},
    }


#: 1,200 rows, each weight once and in no order of the keys (37 is a unit modulo the prime 1201); every tenth row's
#: label matches no `kiwi`, so 1,080 match, every match at the label's start
MANY_WORDS = [
    (key, f'fig {key}' if key % 10 == 0 else f'kiwi {key}', (37 * key) % 1201, 'red') for key in range(1, 1201)
]


async def test_a_query_text_alone_reads_its_1000_kept_rows_back_in_its_order_and_under_a_client_order(
    session: Session, async_session: AsyncSession, caplog: pytest.LogCaptureFixture
):
    """PRD-F50 (#603), PRD-O11: with `top_k` 1,000, the most a declaration takes, `kiwi` keeps 1,000 of its 1,080
    matches, the best weights first, and the page reads them all back in that order (`length` 1,000), through
    `fetch_sync` and `fetch`; under a client's order (the key, descending) the page reads every row kept and cuts its
    window (from 5, 10 rows) from them; and a `FullTextSearch` that leaves `top_k` out on a table without
    `vector_search` keeps 100, the default `VectorSearch` keeps, not every match. Catches a page whose statement the
    dialect refuses for 1,000 keys (Oracle's 1,000 expressions in a list, SQL Server's 2,100 parameters) or bound to
    `ranked`'s 256, the keys read back out of their order, a window cut from the whole table under an order, a text
    alone without a cap (1,080 rows), and a WARNING that rows were lost where each page read every row it asked for."""
    loaded_labels(session, MANY_WORDS)
    weights = {key: weight for key, label, weight, _ in MANY_WORDS if label.startswith('kiwi')}
    kept = sorted(weights, key=lambda key: -weights[key])[:1000]
    table = SQLTable(labelled, LABELLED_COLUMNS, full_text_search=words_search(by_words, 1000))
    every_kept = request(*LABELLED, length=1000)
    ordered = request(*LABELLED, order=[{'column': 0, 'dir': 'desc'}], start=5, length=10)
    for params, expected in ((every_kept, kept), (ordered, sorted(kept, reverse=True)[5:15])):
        responses = [
            table.fetch_sync(params, session, query_text='kiwi'),
            await table.fetch(params, async_session, query_text='kiwi'),
        ]
        for response in responses:
            assert (ids(response), response.recordsFiltered) == (expected, 1000)
    capped = SQLTable(labelled, LABELLED_COLUMNS, full_text_search=words_search(by_words))
    response = capped.fetch_sync(request(*LABELLED), session, query_text='kiwi')
    assert (ids(response), response.recordsFiltered) == (kept[:10], 100)
    assert 'datatables_nearest_rows_lost' not in caplog.text


def test_a_page_of_a_ranked_list_from_its_second_row_holds_that_many_rows(session: Session):
    """PRD-F48, PRD-C3: `start` and `length` cut the page from the ranked rows. Catches a page that ends at another
    place than `start` plus `length`."""
    listing = loaded(Integer(), {1: 'one', 2: 'two', 3: 'three'}, session)
    response = listing.fetch_sync(request('label', start=1, length=1), session, **ranking([3, 1, 2]))
    assert [row['label'] for row in response.data] == ['one']


class ReadCounted(list[object]):
    """A list that fails once it has been read 10,000 times."""

    reads = 0

    def __iter__(self) -> Any:
        ReadCounted.reads += 1
        assert ReadCounted.reads < 10_000, 'the types inside a type are read without end'
        return super().__iter__()


class Selfish(TypeDecorator[str]):
    """Text whose type holds itself in an attribute."""

    impl = String
    cache_ok = True


def test_a_column_of_a_type_that_holds_itself_gets_its_option_list(session: Session):
    """PRD-C19, PRD-R8: before it caches a column's list the library looks into every type the column's type holds, each
    once. Catches a type that holds itself looked into without end."""
    selfish = Selfish(10)
    selfish.itself = ReadCounted([selfish])  # pyright: ignore[reportAttributeAccessIssue]  # an app's own attribute
    declared = Table(
        'dtb_test_tags', MetaData(), SQLColumn('k', Integer, primary_key=True), SQLColumn('label', selfish)
    )
    declared.create(session.connection())
    session.execute(declared.insert(), [{'k': 1, 'label': 'a'}])
    listing = SQLTable(declared, [Column('label', options=True)], options_cache=OptionsCache(ttl=60))
    response = listing.fetch_sync(request('label', searchPanes_options=PANE_OPTIONS), session, cache_namespace='app')
    assert [entry['value'] for entry in listed(response)['label']] == ['a']
