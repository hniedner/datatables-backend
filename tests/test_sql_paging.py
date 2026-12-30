"""Ordering, counts and paging on the SQL backend through the public API (PRD-O, PRD-A, PRD-C), on the rows and the table of
tests/test_sql.py."""

import asyncio
from collections.abc import Callable
import math
from pathlib import Path
import re
import sqlite3
import time
from typing import Any

import pytest
from sqlalchemy import case
from sqlalchemy import create_engine
from sqlalchemy import event
from sqlalchemy import false
from sqlalchemy import select
from sqlalchemy import text
from sqlalchemy import true
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import Pool
from sqlalchemy.pool import StaticPool
from sqlalchemy.sql.expression import ColumnElement

from datatables_backend import Column
from datatables_backend import DTParams
from datatables_backend import DTResponse
from datatables_backend import OptionsCache
from datatables_backend import TotalCache
from datatables_backend.sqlalchemy import SQLTable

from .conftest import ROWS
from .conftest import async_engine
from .conftest import people
from .conftest import request
from .test_sql import ALL
from .test_sql import COLUMNS
from .test_sql import EVE
from .test_sql import counts_then_page
from .test_sql import every_row
from .test_sql import ids
from .test_sql import refused
from .test_sql import table

# -- ordering and the API (PRD-O, PRD-A) ---


@pytest.mark.parametrize(
    'order',
    [
        [{'column': 6, 'dir': 'asc'}, {'column': 3, 'dir': 'asc'}],
        [{'column': 3, 'dir': 'asc'}, {'column': 6, 'dir': 'asc'}],
    ],
    ids=['first', 'second'],
)
def test_an_order_list_is_refused_whole_wherever_the_refused_entry_stands(
    session: Session, order: list[dict[str, Any]]
):
    """SPEC-O1.8: `team` is unorderable for the server and the request calls it orderable; `age` is fine."""
    refused(table.fetch_sync(request(*ALL, order=order), session))


def test_the_page_walk_of_an_order_with_ties_holds_every_row_once_and_descending_is_its_reverse(session: Session):
    """SPEC-O3.2: Ann and Cy tie at 31 and row 3 has no age; for every length from 1 to 6 the pages joined give each
    row once, in the order of one big page, and descending gives exactly the reverse. Ages are numbers: no collation
    decides this order."""

    def walk(direction: str, length: int) -> list[int]:
        order = [{'column': 3, 'dir': direction}]
        pages = [
            ids(table.fetch_sync(request(*ALL, start=s, length=length, order=order), session))
            for s in range(0, 5, length)
        ]
        return [row for page in pages for row in page]

    whole = {
        direction: ids(table.fetch_sync(request(*ALL, order=[{'column': 3, 'dir': direction}]), session))
        for direction in ('asc', 'desc')
    }
    assert sorted(whole['asc']) == [1, 2, 3, 4, 5]
    assert whole['desc'] == whole['asc'][::-1]
    for length in range(1, 7):
        assert walk('asc', length) == whole['asc'], length
        assert walk('desc', length) == whole['desc'], length


def test_a_string_column_is_ordered_as_the_database_orders_it_with_no_collation_of_the_librarys(session: Session):
    """SPEC-O6.1: the names come in the database's own order for `ORDER BY name`, whichever collation it uses. On SQLite
    that is the code-point order, with `anna_100%` last, where an order that folded case would put it second."""
    ordered = ids(table.fetch_sync(request(*ALL, order=[{'column': 1, 'dir': 'asc'}]), session))
    assert ordered == [row.id for row in session.execute(select(people.c.id).order_by(people.c.name, people.c.id))]
    if session.get_bind().dialect.name == 'sqlite':
        assert ordered == [1, 2, 4, 5, 3]  # a case-folding order gives [1, 3, 2, 4, 5]


def test_the_order_by_of_a_string_column_holds_no_collate_clause(session: Session):
    """SPEC-O6.2: the library adds no collation of its own to a string column's ORDER BY."""
    statements: list[str] = []
    event.listen(session.get_bind(), 'before_cursor_execute', lambda *args: statements.append(args[2]))
    table.fetch_sync(request(*ALL, order=[{'column': 1, 'dir': 'asc'}]), session)
    order_by = [statement for statement in statements if 'ORDER BY' in statement]
    assert order_by
    assert all('COLLATE' not in statement.upper() for statement in order_by)


LIMITS: dict[str, tuple[Any, list[int]]] = {
    'a boolean column': (people.c.active, [1, 4]),
    'a case': (case((people.c.team == 'red', True), else_=False), [1, 3]),
    'an "or" in SQL text': (text("id = 2 OR team = 'red'"), [1, 2, 3]),
    'true': (true(), [1, 2, 3, 4, 5]),
    'false': (false(), []),
}


@pytest.mark.parametrize(('limit', 'kept'), LIMITS.values(), ids=LIMITS)
def test_every_database_takes_a_limit_in_parentheses(session: Session, limit: Any, kept: list[int]):
    """PRD-F31: each kind of limit alone, and as either of two. SQL Server and Oracle take no bare value for a
    condition. Catches `(active)` or `(1)` sent to them, and an OR in SQL text that lets a row past the other limit."""
    params, beyond = request('id'), people.c.id > 1
    alone = table.fetch_sync(params, session, scope=limit)
    assert (sorted(ids(alone)), alone.recordsTotal) == (kept, len(kept))
    for base, scope in ((limit, beyond), (beyond, limit)):
        answer = SQLTable(people, COLUMNS, base_filter=base).fetch_sync(params, session, scope=scope)
        assert (sorted(ids(answer)), answer.recordsTotal) == ([key for key in kept if key > 1], len(set(kept) - {1}))


def test_one_table_answers_the_same_request_the_same_after_another(session: Session):
    """SPEC-A1.1: request X, then Y (a column search and an order), then X again: the two answers to X are equal."""
    x = request(*ALL, search={'value': 'red'})
    y = request(*ALL, column_search={'team': {'value': 'blue'}}, order=[{'column': 3, 'dir': 'desc'}])
    first = table.fetch_sync(x, session)
    answer_y = table.fetch_sync(y, session)
    assert table.fetch_sync(x, session) == first
    assert answer_y != first
    assert ids(answer_y) == [5, 2]


def _varied_requests(count: int) -> list[DTParams]:
    words = ['red', 'ann', 'example', 'zzz', '']
    return [
        request(
            *ALL, search={'value': words[number % 5]}, order=[{'column': 3, 'dir': 'desc' if number % 2 else 'asc'}]
        )
        for number in range(count)
    ]


async def test_one_table_answers_100_requests_and_20_concurrent_ones_as_a_fresh_table_does(
    session: Session, database: tuple[str, str]
):
    """SPEC-A2.1: each answer equals the one of a table built for that request; the concurrent ones each run on their
    own `AsyncConnection`."""
    for params in _varied_requests(100):
        assert table.fetch_sync(params, session) == SQLTable(people, COLUMNS).fetch_sync(params, session)
    engine = async_engine(database[1])

    async def answer(params: DTParams) -> DTResponse:
        async with engine.connect() as connection:
            return await table.fetch(params, connection)

    try:
        concurrent = _varied_requests(20)
        answers = await asyncio.gather(*(answer(params) for params in concurrent))
    finally:
        await engine.dispose()
    assert answers == [SQLTable(people, COLUMNS).fetch_sync(params, session) for params in concurrent]


def test_building_a_table_touches_no_database_and_the_first_statement_runs_inside_fetch(session: Session):
    """SPEC-A3.1: the constructor takes no connection, so there is none to touch."""
    statements: list[str] = []
    event.listen(session.get_bind(), 'before_cursor_execute', lambda *args: statements.append(args[2]))
    built = SQLTable(people, COLUMNS)
    assert statements == []
    built.fetch_sync(request(*ALL), session)
    assert statements


async def test_an_async_session_and_an_async_connection_answer_the_base_request(async_session: AsyncSession):
    """SPEC-A4.1."""
    assert ids(await table.fetch(request(*ALL), async_session)) == [1, 2, 3, 4, 5]
    assert ids(await table.fetch(request(*ALL), await async_session.connection())) == [1, 2, 3, 4, 5]


def test_a_session_and_a_connection_answer_the_base_request(session: Session):
    """SPEC-A5.1."""
    assert ids(table.fetch_sync(request(*ALL), session)) == [1, 2, 3, 4, 5]
    assert ids(table.fetch_sync(request(*ALL), session.connection())) == [1, 2, 3, 4, 5]


# -- counts and paging (PRD-C) ---


def test_a_page_shorter_than_the_filtered_set_still_counts_the_whole_set(session: Session):
    """SPEC-C2.1: `red` finds Ann and Anna; with a length of 1 the page holds one row and `recordsFiltered` stays 2."""
    whole = table.fetch_sync(request(*ALL, search={'value': 'red'}), session)
    assert (whole.recordsTotal, whole.recordsFiltered, ids(whole)) == (5, 2, [1, 3])
    page = table.fetch_sync(request(*ALL, search={'value': 'red'}, length=1), session)
    assert (page.recordsTotal, page.recordsFiltered, ids(page)) == (5, 2, [1])


def test_a_search_that_finds_nothing_has_filtered_zero_and_the_total_intact(session: Session):
    """SPEC-C2.2."""
    response = table.fetch_sync(request(*ALL, search={'value': 'zzz'}), session)
    assert (response.recordsTotal, response.recordsFiltered, response.data, response.error) == (5, 0, [], None)


def test_a_start_equal_to_the_row_count_is_an_empty_page_with_both_counts(session: Session):
    """SPEC-C3.1: the page after the last row is empty, not an error."""
    response = table.fetch_sync(request(*ALL, start=5, length=10), session)
    assert (response.recordsTotal, response.recordsFiltered, response.data, response.error) == (5, 5, [], None)


@pytest.mark.parametrize(
    ('body', 'counts'),
    [({}, [True]), ({'search': {'value': 'example'}}, [True, True])],
    ids=['unfiltered', 'filtered'],
)
def test_a_start_at_or_past_the_counted_end_runs_no_page(session: Session, body: dict[str, Any], counts: list[bool]):
    """SPEC-C3.4: the counts run first, so a `start` at or past the filtered count answers the empty page without
    its statement, which sorted every matching row to skip them all."""
    statements: list[str] = []
    event.listen(session.get_bind(), 'before_cursor_execute', lambda *args: statements.append(args[2]))
    response = table.fetch_sync(request(*ALL, start=5, length=10, **body), session)
    assert (response.data, response.error) == ([], None)
    assert counts_then_page(statements) == counts


@pytest.mark.parametrize(
    ('params', 'counts'),
    [
        (request(*ALL, start=5, length=10, search={'value': 'example'}), [True]),
        (every_row(5, start=5), [True]),
        (every_row(5, search={'value': 'example'}), [True, False]),
    ],
    ids=['filtered, past the end', 'all rows, past the end', 'all rows of a search'],
)
def test_a_stored_total_adds_no_statement_to_a_count_taken_here(session: Session, params: DTParams, counts: list[bool]):
    """SPEC-C3.4, SPEC-C8.5 on a table whose cache holds the total: a search, and a request for all rows, take a count of
    their own, so a `start` past it runs no page; a search for all rows still reads its total from the cache. Catches a
    page that sorts every matching row to skip them all, and a total counted though it is stored."""
    cached = SQLTable(people, COLUMNS, total_cache=TotalCache(ttl=math.inf))
    cached.fetch_sync(request(*ALL), session, cache_namespace='app')
    statements: list[str] = []
    event.listen(session.get_bind(), 'before_cursor_execute', lambda *args: statements.append(args[2]))
    assert cached.fetch_sync(params, session, cache_namespace='app').error is None
    assert counts_then_page(statements) == counts


def test_a_start_past_a_stored_total_still_runs_its_page(session: Session):
    """SPEC-C3.4: an unfiltered request's filtered count is the total, which a total cache may hold from before
    rows were added: the page runs, so the rows that are there are shown."""
    cached = SQLTable(people, COLUMNS, total_cache=TotalCache(ttl=math.inf))
    statements: list[str] = []
    event.listen(session.get_bind(), 'before_cursor_execute', lambda *args: statements.append(args[2]))
    _ = cached.fetch_sync(request(*ALL), session, cache_namespace='app')
    response = cached.fetch_sync(request(*ALL, start=5, length=10), session, cache_namespace='app')
    assert (response.recordsFiltered, response.data) == (5, [])
    assert counts_then_page(statements) == [True, False, False]


def test_a_negated_column_search_counts_with_count_statements_and_keeps_the_null_row(session: Session):
    """SPEC-C4.1: `!ann` on the email column leaves out Ann only: Bob's NULL email passes. Both counts are
    `count(*)` statements, and `recordsFiltered` is the number of rows the page returns."""
    statements: list[str] = []
    event.listen(session.get_bind(), 'before_cursor_execute', lambda *args: statements.append(args[2]))
    response = table.fetch_sync(request(*ALL, column_search={'email': {'value': '!ann'}}), session)
    assert ids(response) == [2, 3, 4, 5]
    assert (response.recordsTotal, response.recordsFiltered) == (5, 4)
    counts = [s for s in statements if 'dtb_test_people' in s and 'count(' in s.lower()]
    assert len(counts) == 2  # not the statements a first connection runs to learn the dialect


def test_the_page_statement_limits_the_rows_in_the_database(session: Session):
    """SPEC-C5.1: start 1, length 2 gives rows 2 and 3, and the page statement limits them itself: `LIMIT` on SQLite,
    PostgreSQL and MySQL (`LIMIT x, y` there), `OFFSET ... FETCH` on SQL Server, whichever the leg is."""
    statements: list[str] = []
    event.listen(session.get_bind(), 'before_cursor_execute', lambda *args: statements.append(args[2]))
    assert ids(table.fetch_sync(request(*ALL, start=1, length=2), session)) == [2, 3]
    page = [s for s in statements if 'dtb_test_people' in s and 'count(' not in s.lower()]
    assert page
    assert re.search(r'\b(LIMIT|FETCH|TOP)\b', page[-1].upper())


def test_the_page_statement_selects_no_undeclared_column(session: Session):
    """SPEC-C6.1: `secret`, `active` and `seen_tz` are not declared: the page statement names none and no row has one."""
    statements: list[str] = []
    event.listen(session.get_bind(), 'before_cursor_execute', lambda *args: statements.append(args[2]))
    response = table.fetch_sync(request(*ALL), session)
    page = [s for s in statements if 'dtb_test_people' in s and 'count(' not in s.lower()][-1].lower()
    assert not any(name in page for name in ('secret', 'active', 'seen_tz'))
    assert all(not {'secret', 'active', 'seen_tz'} & set(row) for row in response.data)


_AGED = people.c.age.is_not(None)  # rows 1, 2, 4 and 5: row 3 has no age
#: The table, the scope and the request's body; the statements run (whether each is a count) and the two counts.
_Asked = tuple[SQLTable, ColumnElement[bool] | None, dict[str, Any]]
_REUSE_CASES = pytest.mark.parametrize(
    ('asked', 'ran', 'counts'),
    [
        ((table, None, {}), [True, False], (5, 5)),
        ((SQLTable(people, COLUMNS, base_filter=_AGED), None, {}), [True, False], (4, 4)),
        ((table, _AGED, {}), [True, False], (4, 4)),
        ((table, None, {'search': {'value': 'red'}}), [True, True, False], (5, 2)),
    ],
    ids=['no-filter', 'base-filter', 'scope', 'global-search'],
)


@_REUSE_CASES
def test_with_nothing_beyond_the_base_filter_and_the_scope_one_count_answers_both(
    session: Session, asked: _Asked, ran: list[bool], counts: tuple[int, int]
):
    """SPEC-C8.3: with no filter, with the base filter `age` not null and with that scope, one `count(*)` runs, then
    the page, and its count is both `recordsTotal` and `recordsFiltered`; a global search `red` runs two. Catches a
    total counted apart when nothing filters, and a reuse that also takes the filtered count of a search for the
    total."""
    counted, scope, body = asked
    statements: list[str] = []
    event.listen(session.get_bind(), 'before_cursor_execute', lambda *args: statements.append(args[2]))
    response = counted.fetch_sync(request(*ALL, **body), session, scope=scope)
    assert (response.recordsTotal, response.recordsFiltered) == counts
    assert counts_then_page(statements) == ran


@_REUSE_CASES
async def test_the_async_fetch_answers_both_counts_with_one_count_when_nothing_filters(
    async_session: AsyncSession, asked: _Asked, ran: list[bool], counts: tuple[int, int]
):
    """SPEC-C8.3 through `fetch`, which runs its counts by its own lines."""
    counted, scope, body = asked
    statements: list[str] = []
    event.listen(async_session.get_bind(), 'before_cursor_execute', lambda *args: statements.append(args[2]))
    response = await counted.fetch(request(*ALL, **body), async_session, scope=scope)
    assert (response.recordsTotal, response.recordsFiltered) == counts
    assert counts_then_page(statements) == ran


#: A table with three columns declared `options=True`, each read for its list by two statements (PRD-R8)
LISTED_THREE = SQLTable(people, [Column('id'), *(Column(name, options=True) for name in ('name', 'team', 'age'))])
LISTED_NAMES = ('id', 'name', 'team', 'age')
#: A request that names a pane the table does not declare: refused with `invalid_filter` (PRD-E7)
UNDECLARED_PANE = {'searchPanes': {'nope': ['x']}}


@pytest.mark.parametrize(
    ('asked', 'answer'),
    [
        ((table, {}), (None, 2)),  # the count, which answers both (PRD-C8), and the page
        ((table, {'search': {'value': 'red'}}), (None, 3)),  # the total, the filtered count, the page
        ((LISTED_THREE, {'searchPanes_options': {'viewCount': True}}), (None, 8)),  # a count, the page, 2 per list
        (
            (
                LISTED_THREE,
                {
                    'searchPanes': {'name': ['Ann'], 'team': ['red'], 'age': ['31']},
                    'searchPanes_options': {'cascade': True, 'viewCount': True},
                },
            ),
            (None, 9),  # the total, the filtered count, the page, and each pane's list with its counts in 2
        ),
        ((LISTED_THREE, UNDECLARED_PANE), ('invalid_filter', 6)),  # ColumnControl's lists alone (PRD-R8)
    ],
    ids=['plain', 'filtered', 'option-lists', 'cascade-3-panes', 'refused-with-lists'],
)
@pytest.mark.parametrize('mode', ['sync', 'async'])
async def test_an_ordinary_request_sends_todays_statements_and_no_more(
    session: Session,
    async_session: AsyncSession,
    mode: str,
    asked: tuple[SQLTable, dict[str, Any]],
    answer: tuple[str | None, int],
):
    """Every statement each ordinary request sends, through either fetch, once the connection is open, beside the
    code it is answered with: a count of them all, not only those that name the table, so a probe of the server's
    version or settings counts too. Catches a rework that adds a round trip to the counts, the page, the lists or a
    refusal. The other tests that read the statements pin their text, their order on the table or what a cache saves,
    and fail on an added one only where it changes what they read, which a rework may change with it."""
    on, body = asked
    statements: list[str] = []
    names = LISTED_NAMES if on is LISTED_THREE else ALL
    if mode == 'sync':
        session.connection()  # a first connection learns the dialect, which is no statement of the request
        event.listen(session.get_bind(), 'before_cursor_execute', lambda *args: statements.append(args[2]))
        response = on.fetch_sync(request(*names, **body), session)
    else:
        await async_session.connection()
        event.listen(async_session.get_bind(), 'before_cursor_execute', lambda *args: statements.append(args[2]))
        response = await on.fetch(request(*names, **body), async_session)
    assert (response.errorCode, len(statements)) == answer, statements


def test_a_cached_total_answers_both_counts_of_an_unfiltered_request_and_no_count_runs(session: Session):
    """SPEC-C8.4: the first request counts once and caches it; after row 6 is inserted the same request runs only the
    page and answers 5 and 5, the two stale together. Catches a filtered count run beside a cached total (a sixth row
    counted under a total of 5, or a count the cache was meant to save), and a first request that counts twice."""
    statements: list[str] = []
    event.listen(session.get_bind(), 'before_cursor_execute', lambda *args: statements.append(args[2]))
    cached = SQLTable(people, COLUMNS, total_cache=TotalCache(ttl=60))
    first = cached.fetch_sync(request(*ALL), session, cache_namespace='app')
    ran_first = counts_then_page(statements)
    session.execute(people.insert(), EVE)
    statements.clear()
    second = cached.fetch_sync(request(*ALL), session, cache_namespace='app')
    assert [(first.recordsTotal, first.recordsFiltered), (second.recordsTotal, second.recordsFiltered)] == [
        (5, 5), (5, 5),
    ]  # fmt: skip
    assert (ran_first, counts_then_page(statements)) == ([True, False], [False])


async def test_the_async_fetch_answers_both_counts_of_an_unfiltered_request_from_the_cache(
    async_session: AsyncSession,
):
    """SPEC-C8.4 through `fetch`, which reads and fills the cache in code of its own."""
    statements: list[str] = []
    event.listen(async_session.get_bind(), 'before_cursor_execute', lambda *args: statements.append(args[2]))
    cached = SQLTable(people, COLUMNS, total_cache=TotalCache(ttl=60))
    first = await cached.fetch(request(*ALL), async_session, cache_namespace='app')
    ran_first = counts_then_page(statements)
    await async_session.execute(people.insert(), EVE)
    statements.clear()
    second = await cached.fetch(request(*ALL), async_session, cache_namespace='app')
    assert [(first.recordsTotal, first.recordsFiltered), (second.recordsTotal, second.recordsFiltered)] == [
        (5, 5), (5, 5),
    ]  # fmt: skip
    assert (ran_first, counts_then_page(statements)) == ([True, False], [False])


def test_all_rows_always_count_against_the_rows_there_are_and_cache_that_count(session: Session):
    """SPEC-C8.5: a cache filled with 5, then row 6 inserted: all rows read with `max_length` 5 run one count and are
    refused with 6 and 6 and no page; the cached 5 would have let the first 5 rows through. The unfiltered request after
    it runs only the page and answers 6 and 6: the fresh count was cached. Catches all rows taking the cached total
    (answered, cut short), a refusal that does not write its count (5 and 5, or a count, after it), and a second count
    beside it."""
    statements: list[str] = []
    event.listen(session.get_bind(), 'before_cursor_execute', lambda *args: statements.append(args[2]))
    cached = SQLTable(people, COLUMNS, total_cache=TotalCache(ttl=60))
    cached.fetch_sync(request(*ALL), session, cache_namespace='app')
    session.execute(people.insert(), EVE)
    statements.clear()
    response = cached.fetch_sync(every_row(5), session, cache_namespace='app')
    refused(response, 'page_out_of_range')
    ran_all = counts_then_page(statements)
    statements.clear()
    after = cached.fetch_sync(request(*ALL), session, cache_namespace='app')
    assert [(response.recordsTotal, response.recordsFiltered), (after.recordsTotal, after.recordsFiltered)] == [
        (6, 6), (6, 6),
    ]  # fmt: skip
    assert (ran_all, counts_then_page(statements)) == ([True], [False])


async def test_the_async_fetch_counts_all_rows_always_and_caches_that_count(async_session: AsyncSession):
    """SPEC-C8.5 through `fetch`, which decides on its own lines whether to read the cache."""
    statements: list[str] = []
    event.listen(async_session.get_bind(), 'before_cursor_execute', lambda *args: statements.append(args[2]))
    cached = SQLTable(people, COLUMNS, total_cache=TotalCache(ttl=60))
    await cached.fetch(request(*ALL), async_session, cache_namespace='app')
    await async_session.execute(people.insert(), EVE)
    statements.clear()
    response = await cached.fetch(every_row(5), async_session, cache_namespace='app')
    refused(response, 'page_out_of_range')
    ran_all = counts_then_page(statements)
    statements.clear()
    after = await cached.fetch(request(*ALL), async_session, cache_namespace='app')
    assert [(response.recordsTotal, response.recordsFiltered), (after.recordsTotal, after.recordsFiltered)] == [
        (6, 6), (6, 6),
    ]  # fmt: skip
    assert (ran_all, counts_then_page(statements)) == ([True], [False])


def test_all_rows_of_a_filtered_request_take_the_total_from_the_cache(session: Session):
    """SPEC-C8.5: all rows are counted afresh only where nothing filters, as that count decides the answer. With a
    search the filtered count decides it, so the total is the cached 5 after a sixth row. Catches a filtered request for
    all rows counting the total again."""
    cached = SQLTable(people, COLUMNS, total_cache=TotalCache(ttl=60))
    params = request(*ALL, search={'value': 'red'}, length=-1)
    assert cached.fetch_sync(params, session, cache_namespace='app').recordsTotal == 5
    session.execute(people.insert(), EVE)
    assert cached.fetch_sync(params, session, cache_namespace='app').recordsTotal == 5


def test_a_cached_total_is_counted_once_between_two_requests_within_the_ttl(session: Session):
    """SPEC-C14.1: with a search the total is a count of its own; the second request runs the filtered count and the
    page only, and both answer the same total."""
    statements: list[str] = []
    event.listen(session.get_bind(), 'before_cursor_execute', lambda *args: statements.append(args[2]))
    cached = SQLTable(people, COLUMNS, total_cache=TotalCache(ttl=60))
    first = cached.fetch_sync(request(*ALL, search={'value': 'red'}), session, cache_namespace='app')
    ran_first = len([s for s in statements if 'dtb_test_people' in s])
    second = cached.fetch_sync(request(*ALL, search={'value': 'red'}), session, cache_namespace='app')
    ran_second = len([s for s in statements if 'dtb_test_people' in s]) - ran_first
    assert (first.recordsTotal, second.recordsTotal) == (5, 5)
    assert (ran_first, ran_second) == (3, 2)  # total, filtered count, page; then the last two


async def test_the_async_fetch_counts_a_cached_total_once_between_two_requests_within_the_ttl(
    async_session: AsyncSession,
):
    """SPEC-C14.1 through `fetch`: the async path reads and fills the cache as `fetch_sync` does."""
    statements: list[str] = []
    event.listen(async_session.get_bind(), 'before_cursor_execute', lambda *args: statements.append(args[2]))
    cached = SQLTable(people, COLUMNS, total_cache=TotalCache(ttl=60))
    first = await cached.fetch(request(*ALL, search={'value': 'red'}), async_session, cache_namespace='app')
    ran_first = len([s for s in statements if 'dtb_test_people' in s])
    second = await cached.fetch(request(*ALL, search={'value': 'red'}), async_session, cache_namespace='app')
    ran_second = len([s for s in statements if 'dtb_test_people' in s]) - ran_first
    assert (first.recordsTotal, second.recordsTotal) == (5, 5)
    assert (ran_first, ran_second) == (3, 2)  # total, filtered count, page; then the last two


@pytest.mark.usefixtures('no_full_collection')
def test_the_cached_total_is_counted_again_after_the_ttl(session: Session):
    """SPEC-C14.2: a row inserted at once is not seen; a request after the TTL (0.3 s, waited out) counts again."""
    cached = SQLTable(people, COLUMNS, total_cache=TotalCache(ttl=0.3))
    params = request(*ALL, search={'value': 'red'})
    assert cached.fetch_sync(params, session, cache_namespace='app').recordsTotal == 5
    session.execute(people.insert(), {'id': 6, 'name': 'Eve', 'team': 'red', 'secret': 's6'})
    assert cached.fetch_sync(params, session, cache_namespace='app').recordsTotal == 5
    time.sleep(0.35)
    assert cached.fetch_sync(params, session, cache_namespace='app').recordsTotal == 6


def _bounded_asker(session: Session, cache: TotalCache) -> Callable[[int], tuple[int, int]]:
    """Asks the table whose base filter is `id <= bound` (a total of `bound`) over the shared cache, and answers its
    `recordsTotal` and the statements the request ran: 3 on a miss (total, filtered count, page), 2 on a hit."""
    statements: list[str] = []
    event.listen(session.get_bind(), 'before_cursor_execute', lambda *args: statements.append(args[2]))

    def ask(bound: int) -> tuple[int, int]:
        before = len([s for s in statements if 'dtb_test_people' in s])
        table_for_bound = SQLTable(people, COLUMNS, base_filter=people.c.id <= bound, total_cache=cache)
        response = table_for_bound.fetch_sync(request(*ALL, search={'value': 'red'}), session, cache_namespace='app')
        return response.recordsTotal, len([s for s in statements if 'dtb_test_people' in s]) - before

    return ask


def test_a_full_cache_drops_the_oldest_total_and_a_read_does_not_make_one_newer(session: Session):
    """SPEC-C14.4: with room for two, the third total drops the first; reading the second changes nothing; the fifth
    drops the second and the sixth still finds the third. Breaks if the cache has no bound, a wrong bound, drops the
    newest, or reorders on a read (the last request would count)."""
    ask = _bounded_asker(session, TotalCache(ttl=60, max_entries=2))
    answers = [ask(bound) for bound in (1, 2, 3, 2, 1, 3)]
    assert answers == [(1, 3), (2, 3), (3, 3), (2, 2), (1, 3), (3, 2)]


@pytest.mark.usefixtures('no_full_collection')
def test_a_total_counted_again_after_its_expiry_is_the_newest(session: Session):
    """SPEC-C14.5: both totals expire; the first is counted again and so is newer than the second, which the third
    then drops. Breaks if a total stored again keeps its old place (the third would drop the one just counted)."""
    ask = _bounded_asker(session, TotalCache(ttl=0.3, max_entries=2))
    answers = [ask(1), ask(2)]
    time.sleep(0.35)
    answers += [ask(bound) for bound in (1, 3, 1)]
    assert answers == [(1, 3), (2, 3), (1, 3), (3, 3), (1, 2)]


def test_a_cache_with_no_room_is_refused_when_built_and_the_default_is_10000():
    """SPEC-C14.6: a bound below 1 would silently cache nothing; the message names the parameter. Without a bound
    the cache holds 10,000 totals (PRD-C14 states the number), and for the 300 s the refusal of a `ttl` names."""
    for bound in (0, -1):
        with pytest.raises(ValueError, match=r'^max_entries must'):
            TotalCache(max_entries=bound)
    default = TotalCache()
    assert (default.max_entries, default.ttl) == (10_000, 300)


@pytest.mark.parametrize('cache', [TotalCache, OptionsCache])
def test_a_cache_ttl_that_is_no_number_above_zero_fails_when_built(cache: type[TotalCache | OptionsCache]):
    """SPEC-C14.8: a TTL of 0 or less keeps nothing while the cache looks switched on, NaN never lets one expire (no
    comparison with it holds), and `'5m'` fails only at the first lookup; each found at start-up, naming `ttl`. An
    infinite TTL is a choice, not a mistake."""
    for ttl in (0, -1, math.nan):
        with pytest.raises(ValueError, match='ttl'):
            cache(ttl=ttl)
    wrong: tuple[Any, ...] = ('5m', True)
    for ttl in wrong:
        with pytest.raises(TypeError, match='ttl'):
            cache(ttl=ttl)
    bound = 'max_entries' if cache is TotalCache else 'max_values'
    bounds: tuple[Any, ...] = (True, 2.5)
    for value in bounds:
        with pytest.raises(TypeError, match=f'^{bound} must'):
            cache(**{bound: value})


def test_a_total_ends_when_it_is_as_old_as_the_ttl(monkeypatch: pytest.MonkeyPatch):
    """SPEC-C14.2: on a clock of the test's own, a total of 60 s is read until it is 60 s old and not from then on. The
    clock starts at 10, as on a computer that has just started, where a total is older than the clock was when it was
    stored: an age read off anything but the difference would keep it."""
    now = 10.0
    monkeypatch.setattr(time, 'monotonic', lambda: now)
    cache = TotalCache(ttl=60)
    cache.put('key', 5)
    now = 69.5
    assert cache.get('key') == 5
    now = 70.0
    assert cache.get('key') is None


def test_a_total_cache_of_infinite_ttl_keeps_a_total_as_time_passes(monkeypatch: pytest.MonkeyPatch):
    """SPEC-C14.8: an infinite TTL is a choice for rows that do not change; an expiry that read it as already past, or
    as NaN, would keep nothing while the cache looked switched on."""
    cache, now = TotalCache(ttl=math.inf), time.monotonic()
    cache.put('key', 5)
    monkeypatch.setattr(time, 'monotonic', lambda: now + 1e9)
    assert cache.get('key') == 5


#: Engines of two SQLite databases, by how the URL says (or does not say) which: each built for a file of its own,
#: of which the in-memory spellings use none
BUILT: dict[str, tuple[str, bool]] = {
    'url': ('sqlite:///{path}', False),
    'creator': ('sqlite+pysqlite://', True),  # as the connectors of cloud databases build one
    'creator-with-query': ('dtb_named+pysqlite://?timeout=5', True),  # another dialect's name: a driver option only
    'memory': ('sqlite:///:memory:', False),
    'memory-uri': ('sqlite:///file:people?mode=memory&uri=true', False),  # one database per engine's pool
    'memory-uri-unnamed': ('sqlite:///file::memory:?uri=true', False),
    'memdb': ('sqlite:///file:people?vfs=memdb&uri=true', False),  # SQLite's in-memory VFS, named like a file
    'memory-other-dialect': ('dtb_named+pysqlite:///:memory:', False),  # `:memory:` as DuckDB's URL spells it too
    'temporary-uri': ('sqlite:///file:?uri=true', False),  # an empty URI filename: a private temporary database
    'temporary-uri-fragment': ('sqlite:///file:#x?uri=true', False),  # so is one of a fragment alone
    'temporary-uri-host': ('sqlite:///file://localhost?uri=true', False),  # and one of an authority alone
}


def _engine(path: Path, built: str) -> Engine:
    """An engine of the SQLite database at ``path`` (or in memory), built as ``BUILT`` says."""
    url, created = BUILT[built]
    if created:
        return create_engine(url, creator=lambda: sqlite3.connect(path))
    return create_engine(url.format(path=path), poolclass=None if built == 'url' else StaticPool)


def test_an_engine_that_ended_hands_its_total_to_no_later_one():
    """SPEC-C15.20, PRD-C15: an engine whose URL names no database keeps its own totals, for as long as it lives. An app
    that makes one per request gets each new one at the address of the last. Catches the total of one that ended told
    of a later one, as by a key made of where the pool is stored."""
    cached = SQLTable(people, COLUMNS, total_cache=TotalCache(ttl=60))
    totals = []
    for count in range(1, 6):
        with Session(create_engine('sqlite://', poolclass=StaticPool)) as database_session:
            people.metadata.create_all(database_session.connection())
            database_session.execute(people.insert(), ROWS[:count])
            answer = cached.fetch_sync(request(*ALL, search={'value': 'red'}), database_session, cache_namespace='app')
            totals.append(answer.recordsTotal)
    assert totals == [1, 2, 3, 4, 5]


@pytest.mark.parametrize('built', list(BUILT))
def test_one_table_and_one_cache_never_share_a_total_between_two_databases(tmp_path: Path, built: str):
    """SPEC-C15.2: two SQLite files holding 4 and 2 rows. The key holds the database URL on every dialect, so
    this proves it for all; under a URL that names no database it holds the engine, whose second database answered
    the first one's total."""
    cache = TotalCache(ttl=60)
    cached = SQLTable(people, COLUMNS, total_cache=cache)
    totals: list[int] = []
    for name, rows in (('four.db', ROWS[:4]), ('two.db', ROWS[:2])):
        engine = _engine(tmp_path / name, built)
        people.metadata.create_all(engine)
        with engine.begin() as connection:
            connection.execute(people.insert(), rows)
        with Session(engine) as database_session:
            totals.append(
                cached.fetch_sync(
                    request(*ALL, search={'value': 'red'}), database_session, cache_namespace='app'
                ).recordsTotal
            )
        engine.dispose()
    assert totals == [4, 2]


def test_the_total_is_cached_until_the_ttl(session: Session):
    """SPEC-C16.1: with a global search `red` (rows 1 and 3), so that the total is a count of its own (PRD-C8), a write
    is not seen until `clear()`; the filtered count is always live."""
    cache, params = TotalCache(ttl=60), request(*ALL, search={'value': 'red'})
    cached = SQLTable(people, COLUMNS, total_cache=cache)
    assert cached.fetch_sync(params, session, cache_namespace='app').recordsTotal == 5
    session.execute(people.insert(), EVE)  # a sixth row, `red` too
    response = cached.fetch_sync(params, session, cache_namespace='app')
    assert (response.recordsTotal, response.recordsFiltered) == (5, 3)  # the cached total, the live filtered count
    cache.clear()
    assert cached.fetch_sync(params, session, cache_namespace='app').recordsTotal == 6


def test_two_scopes_passed_to_fetch_never_share_a_total(session: Session):
    """SPEC-C15.8: one table without a base filter and one cache, and the scopes `team = 'red'` (rows 1 and 3) then
    `green` (row 4) on the same request. A key built from the table alone shows `green` the total of `red`."""
    cache, params = TotalCache(ttl=60), request('id', 'name', search={'value': 'e'})
    cached = SQLTable(people, [Column('id'), Column('name')], total_cache=cache)
    totals = [
        cached.fetch_sync(params, session, scope=people.c.team == team, cache_namespace='app').recordsTotal
        for team in ('red', 'green')
    ]
    assert totals == [2, 1]


@pytest.mark.parametrize(
    ('shape', 'namespace', 'shared'),
    [
        ('two engines of one URL', 'people', True),  # as processes sharing a store do, under the app's name
        ('two engines of one URL', None, False),  # nothing is shared that the app did not name: a URL may mislead
        ('one engine of a creator', 'people', True),  # one engine keeps its key across its requests
    ],
    ids=['named', 'unnamed', 'one-engine'],
)
def test_a_total_is_shared_across_engines_only_under_the_apps_namespace(
    tmp_path: Path, shape: str, namespace: str | None, shared: bool
):
    """SPEC-C15.12: two rows are added after the first count, so a second answer of 4 shows the cached total. Two
    engines share it only under one `cache_namespace`: a URL cannot tell two servers behind one address apart, nor
    two in-memory databases. One engine keeps its key across its requests, or its total would never be read again."""
    path = tmp_path / 'people.db'
    seeded = create_engine(f'sqlite:///{path}')
    people.metadata.create_all(seeded)
    with seeded.begin() as connection:
        connection.execute(people.insert(), ROWS[:4])
    built = 'url' if shape == 'two engines of one URL' else 'creator'
    first = _engine(path, built)
    cached = SQLTable(people, COLUMNS, total_cache=TotalCache(ttl=60))
    params = request(*ALL, search={'value': 'red'})
    with Session(first) as database_session:
        before = cached.fetch_sync(params, database_session, cache_namespace=namespace).recordsTotal
    with seeded.begin() as connection:
        connection.execute(people.insert(), ROWS[4:6])
    second = _engine(path, built) if shape == 'two engines of one URL' else first
    with Session(second) as database_session:
        after = cached.fetch_sync(params, database_session, cache_namespace=namespace).recordsTotal
    assert (before, after) == (4, 4 if shared else len(ROWS[:6]))


@pytest.mark.parametrize(('given', 'error'), [(7, TypeError), ('', ValueError), ('  ', ValueError)])
def test_a_cache_namespace_that_is_no_name_is_refused(session: Session, given: object, error: type[Exception]):
    """SPEC-C15.18: the namespace is the app's name for the data source, given in code: a non-text or blank one is
    the integrator's mistake, raised at the call."""
    with pytest.raises(error, match='cache_namespace'):
        table.fetch_sync(request(*ALL), session, cache_namespace=given)  # pyright: ignore[reportArgumentType]


def test_one_cache_keeps_the_totals_of_two_schemas_a_translate_map_picks_apart(tmp_path: Path):
    """SPEC-C15.14: `schema_translate_map`, SQLAlchemy's way to run one tenant per schema, is applied when a statement
    runs, not when it is compiled, so the compiled count of `other` was the main schema's and its cached total, 4, was
    answered for the 2 rows of `other`. The map is part of the key, so two tenants' schemas are told apart too."""
    main = create_engine(f'sqlite:///{tmp_path / "main.db"}')

    @event.listens_for(main, 'connect')
    def attach(connection: Any, _: Any) -> None:  # the test's own engine: a second schema on every connection
        for tenant in ('other', 'third'):
            connection.execute(f"ATTACH DATABASE '{tmp_path / f'{tenant}.db'}' AS {tenant}")

    people.metadata.create_all(main)
    with main.begin() as connection:
        connection.execute(people.insert(), ROWS[:4])
        for tenant, held in (('other', 2), ('third', 3)):
            connection.execute(
                text(f'CREATE TABLE {tenant}.{people.name} AS SELECT * FROM {people.name} WHERE id <= {held}')  # noqa: S608  # the test's own table names
            )
    cached = SQLTable(people, COLUMNS, total_cache=TotalCache(ttl=60))
    params = request(*ALL, search={'value': 'red'})
    totals = []
    mapped = [main.execution_options(schema_translate_map={None: tenant}) for tenant in ('other', 'third')]
    for engine in (main, *mapped):
        with Session(engine) as database_session:
            totals.append(cached.fetch_sync(params, database_session, cache_namespace='app').recordsTotal)
    assert totals == [4, 2, 3]


def test_a_schema_map_keys_its_total_alike_before_and_after_sqlalchemy_first_runs_under_it(session: Session):
    """SPEC-C15.14: SQLAlchemy adds a key of its own (`'_none'`) to a `schema_translate_map` when it first runs a
    statement under it, so the first request keyed its total without it and every later one with it: the second
    request counted again and kept a second entry. The map is keyed as the app wrote it."""
    cached = SQLTable(people, COLUMNS, total_cache=TotalCache(ttl=60))
    ran: list[str] = []
    engine = session.get_bind()
    assert isinstance(engine, Engine)  # the fixture's session is bound to an engine

    def record(*arguments: Any) -> None:
        ran.append(arguments[2])

    event.listen(engine, 'before_cursor_execute', record)
    try:
        with engine.connect() as connection:
            mapped = connection.execution_options(schema_translate_map={None: None})
            for _ in range(2):
                cached.fetch_sync(request(*ALL, search={'value': 'red'}), mapped, cache_namespace='app')
    finally:
        event.remove(engine, 'before_cursor_execute', record)
    totals = [statement for statement in ran if 'count(' in statement.lower() and 'WHERE' not in statement]
    assert len(totals) == 1, totals


def test_a_schema_map_set_on_the_sessions_connection_is_in_the_key(tmp_path: Path):
    """SPEC-C15.14 for a map set on the Session's own connection (`session.connection(execution_options=...)`): the
    Session's bind is the engine, which does not hold it, so `other` was answered the main schema's cached total."""
    main = create_engine(f'sqlite:///{tmp_path / "main.db"}')

    @event.listens_for(main, 'connect')
    def attach(connection: Any, _: Any) -> None:
        connection.execute(f"ATTACH DATABASE '{tmp_path / 'other.db'}' AS other")

    people.metadata.create_all(main)
    with main.begin() as connection:
        connection.execute(people.insert(), ROWS[:4])
        connection.execute(text(f'CREATE TABLE other.{people.name} AS SELECT * FROM {people.name} WHERE id <= 2'))  # noqa: S608  # the test's own table names
    cached = SQLTable(people, COLUMNS, total_cache=TotalCache(ttl=60))
    params = request(*ALL, search={'value': 'red'})
    totals = []
    for translated in ({}, {'schema_translate_map': {None: 'other'}}):
        with Session(main) as database_session:
            database_session.connection(execution_options=translated)
            totals.append(cached.fetch_sync(params, database_session, cache_namespace='app').recordsTotal)
    assert totals == [4, 2]


async def test_a_schema_map_set_on_an_async_sessions_connection_is_in_the_key(tmp_path: Path):
    """SPEC-C15.14 under `fetch` on an `AsyncSession` whose own connection carries the map (SQLAlchemy's recipe of one
    tenant per schema): the key read the engine's options, so `other` was answered the main schema's cached total."""
    import aiosqlite  # the async driver, present wherever the async tests run

    main = create_engine(f'sqlite:///{tmp_path / "main.db"}')
    people.metadata.create_all(main)
    with main.begin() as connection:
        connection.execute(people.insert(), ROWS[:4])
    other = create_engine(f'sqlite:///{tmp_path / "other.db"}')
    people.metadata.create_all(other)
    with other.begin() as connection:
        connection.execute(people.insert(), ROWS[:2])

    async def attached() -> Any:
        connection = await aiosqlite.connect(tmp_path / 'main.db')
        await connection.execute(f"ATTACH DATABASE '{tmp_path / 'other.db'}' AS other")
        return connection

    engine = create_async_engine('sqlite+aiosqlite:///main.db', async_creator=attached)
    cached = SQLTable(people, COLUMNS, total_cache=TotalCache(ttl=60))
    params = request(*ALL, search={'value': 'red'})
    totals = []
    for translated in ({}, {'schema_translate_map': {None: 'other'}}):
        async with AsyncSession(engine) as database_session:
            await database_session.connection(execution_options=translated)
            totals.append((await cached.fetch(params, database_session, cache_namespace='app')).recordsTotal)
    await engine.dispose()
    assert totals == [4, 2]


def test_an_engine_and_its_copies_with_other_options_share_a_token(tmp_path: Path):
    """SPEC-C15.15: an engine whose URL names no database keys its totals by a token; `execution_options()` makes a copy
    of the engine on the same pool, which an app may make per request. Keyed by the engine object, each copy missed
    the cache and left a token behind; keyed by the pool, the copy reads the total the engine cached (4, though two
    rows were added after it)."""
    path = tmp_path / 'people.db'
    seeded = create_engine(f'sqlite:///{path}')
    people.metadata.create_all(seeded)
    with seeded.begin() as connection:
        connection.execute(people.insert(), ROWS[:4])
    engine = _engine(path, 'creator')
    cached = SQLTable(people, COLUMNS, total_cache=TotalCache(ttl=60))
    params = request(*ALL, search={'value': 'red'})
    with Session(engine) as database_session:
        before = cached.fetch_sync(params, database_session, cache_namespace='app').recordsTotal
    with seeded.begin() as connection:
        connection.execute(people.insert(), ROWS[4:6])
    with Session(engine.execution_options(isolation_level='SERIALIZABLE')) as database_session:
        after = cached.fetch_sync(params, database_session, cache_namespace='app').recordsTotal
    assert (before, after) == (4, 4)


async def test_one_table_and_one_cache_never_share_a_total_between_two_async_connections_of_creators(tmp_path: Path):
    """SPEC-C15.2 under `fetch` on an `AsyncConnection`, whose engine is an `AsyncEngine`: two SQLite files of 4 and 2
    rows, each engine built by an `async_creator` under a URL that names no database."""
    import aiosqlite  # the async driver, present wherever the async tests run

    cache = TotalCache(ttl=60)
    cached = SQLTable(people, COLUMNS, total_cache=cache)
    totals: list[int] = []
    for name, rows in (('four.db', ROWS[:4]), ('two.db', ROWS[:2])):
        path = tmp_path / name
        seeded = create_engine(f'sqlite:///{path}')
        people.metadata.create_all(seeded)
        with seeded.begin() as connection:
            connection.execute(people.insert(), rows)
        seeded.dispose()
        engine = create_async_engine('sqlite+aiosqlite://', async_creator=lambda path=path: aiosqlite.connect(path))
        async with engine.connect() as connection:
            response = await cached.fetch(request(*ALL, search={'value': 'red'}), connection, cache_namespace='app')
        totals.append(response.recordsTotal)
        await engine.dispose()
    assert totals == [4, 2]


def _listeners(*targets: Any) -> dict[tuple[str, str], int]:
    """How many listeners each event of each target has: an engine, a pool, or the classes themselves."""
    snapshot: dict[tuple[str, str], int] = {}
    for target in targets:
        label = f'class {target.__name__}' if isinstance(target, type) else f'{type(target).__name__} {id(target)}'
        for name in target.dispatch._event_names:
            collection = getattr(target.dispatch, name)
            levels = getattr(collection, '_clslevel', None)
            snapshot[label, name] = (
                sum(len(each) for each in levels.values()) if levels is not None else len(collection)
            )
    return snapshot


def test_building_and_using_a_table_and_a_cache_registers_no_listener(session: Session):
    """SPEC-C16.2: engine and pool, and the classes every engine and pool shares, hold the same listeners before and
    after a table and a cache are built and a cached request is answered (PRD-C16: a total is as old as its TTL)."""
    engine = session.get_bind().engine
    targets = (engine, engine.pool, Engine, Pool)
    before = _listeners(*targets)

    def spy(*args: Any) -> None:
        pass

    event.listen(engine, 'before_cursor_execute', spy)  # the snapshot sees a listener at all
    assert _listeners(*targets) != before
    event.remove(engine, 'before_cursor_execute', spy)
    assert _listeners(*targets) == before
    built = SQLTable(people, COLUMNS, total_cache=TotalCache(ttl=60))
    assert _listeners(*targets) == before
    built.fetch_sync(request(*ALL, search={'value': 'red'}), session, cache_namespace='app')
    assert _listeners(*targets) == before
