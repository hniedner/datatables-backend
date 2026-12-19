"""The SQL backend through the public API only: a request in, a response out.

It runs on SQLite, or on the database DTB_SQL_URL names (the database jobs of ci.yml).
"""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from dataclasses import replace
from datetime import UTC
from datetime import date
from datetime import datetime
from datetime import time as day_time
from datetime import timedelta
from datetime import timezone
from decimal import Decimal
import enum
import gc
import json
import logging
import math
import os
from pathlib import Path
import re
import sqlite3
import time
import tracemalloc
from typing import Any
from typing import get_args
import uuid
import warnings
import weakref

from pydantic import BaseModel
import pytest
from sqlalchemy import CHAR
from sqlalchemy import JSON
from sqlalchemy import BigInteger
from sqlalchemy import Boolean
from sqlalchemy import Column as SQLColumn
from sqlalchemy import Date
from sqlalchemy import DateTime
from sqlalchemy import Double
from sqlalchemy import Enum
from sqlalchemy import Float
from sqlalchemy import Integer
from sqlalchemy import Interval
from sqlalchemy import LargeBinary
from sqlalchemy import MetaData
from sqlalchemy import Numeric
from sqlalchemy import PickleType
from sqlalchemy import PrimaryKeyConstraint
from sqlalchemy import SmallInteger
from sqlalchemy import String
from sqlalchemy import Table
from sqlalchemy import Text
from sqlalchemy import Time
from sqlalchemy import Unicode
from sqlalchemy import UnicodeText
from sqlalchemy import Uuid
from sqlalchemy import and_
from sqlalchemy import case
from sqlalchemy import cast
from sqlalchemy import create_engine
from sqlalchemy import event
from sqlalchemy import func
from sqlalchemy import literal_column
from sqlalchemy import select
from sqlalchemy import text
from sqlalchemy import true
from sqlalchemy import type_coerce
from sqlalchemy import union_all
from sqlalchemy import values as sql_values
from sqlalchemy.dialects import mssql
from sqlalchemy.dialects import mysql
from sqlalchemy.dialects import oracle
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects import registry
from sqlalchemy.dialects import sqlite
from sqlalchemy.dialects.mysql import mariadbconnector
from sqlalchemy.dialects.postgresql import Range
from sqlalchemy.dialects.sqlite.pysqlite import SQLiteDialect_pysqlite
from sqlalchemy.engine import Dialect
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import OperationalError
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.orm import Mapped
from sqlalchemy.orm import Session
from sqlalchemy.orm import aliased
from sqlalchemy.orm import mapped_column
from sqlalchemy.pool import Pool
from sqlalchemy.pool import StaticPool
from sqlalchemy.sql.compiler import SQLCompiler
from sqlalchemy.sql.expression import ColumnElement
from sqlalchemy.types import TypeDecorator
from sqlalchemy.types import TypeEngine
from sqlalchemy.types import UserDefinedType

from datatables_backend import USER_ERROR_CODES
from datatables_backend import Column
from datatables_backend import DTParams
from datatables_backend import DTResponse
from datatables_backend import OptionsCache
from datatables_backend import RowHooks
from datatables_backend import SchemaError
from datatables_backend import TotalCache
from datatables_backend import _backends as backends
from datatables_backend import parse_request
from datatables_backend import sqlalchemy as sqlalchemy_backend
from datatables_backend._backends import Entry
from datatables_backend.opensearch import IndexColumn
from datatables_backend.protocol import ErrorCode
from datatables_backend.sqlalchemy import SQLTable

from .conftest import ERROR_CODES
from .conftest import LARGEST_WORDS
from .conftest import NO_ASYNC_DRIVER
from .conftest import ROWS
from .conftest import AsyncStore
from .conftest import AwaitingStore
from .conftest import EmptyStore
from .conftest import Store
from .conftest import async_engine
from .conftest import checked_database
from .conftest import columncontrol
from .conftest import columncontrol_list
from .conftest import cost
from .conftest import criterion
from .conftest import exact_values
from .conftest import flat
from .conftest import form_request
from .conftest import labelled
from .conftest import nested
from .conftest import people
from .conftest import ranking
from .conftest import request
from .conftest import unwritten
from .conftest import unwritten_async
from .conftest import zones_back_on_oracle

ALL = ('id', 'name', 'email', 'age', 'born', 'seen', 'team')
COLUMNS = [
    Column('id'),
    Column('name'),
    Column('email', field='email_address'),
    Column('age'),
    Column('born'),
    Column('seen'),
    Column('team', orderable=False),
]
table = SQLTable(people, COLUMNS)


def ids(response: DTResponse) -> list[Any]:
    assert response.error is None, response.error
    return [row['id'] for row in response.data]


def refused(response: DTResponse, code: str = 'invalid_filter') -> str:
    """The text of an answered user error. SPEC-E2.1: every refusal of these tests is checked against the eight codes,
    so a case that expects another code, `query_failed` among them, fails here."""
    assert code in ERROR_CODES
    assert response.errorCode == code
    assert response.data == []
    assert response.error is not None
    return response.error


def counts_then_page(statements: list[str]) -> list[bool]:
    """For each statement run on `dtb_test_people`, in order, whether it is a `count(*)`: the statements a first
    connection runs to learn the dialect are left out."""
    return ['count(' in statement.lower() for statement in statements if 'dtb_test_people' in statement]


# -- paging, counts, rows ---------------------------------------------------------------------------------------------


def test_the_suite_runs_on_the_database_it_was_given(session: Session):
    """A container job names its dialect, so a run that silently fell back to SQLite fails."""
    assert session.get_bind().dialect.name == os.environ.get('DTB_SQL_DIALECT', 'sqlite')


async def test_the_async_suite_runs_on_the_database_it_was_given(async_session: AsyncSession):
    assert async_session.get_bind().dialect.name == os.environ.get('DTB_SQL_DIALECT', 'sqlite')


@pytest.mark.parametrize('name', ['people', 'staging', 'dtbx', 'dtb_testx', None])
def test_the_suite_refuses_a_database_it_does_not_own(name: str | None):
    """The fixtures drop and create tables, so a real database must be named for the tests; checked before any DDL."""
    with pytest.raises(RuntimeError, match='dtb_test'):
        checked_database('postgresql+psycopg://user@host/' + (name or ''))


@pytest.mark.parametrize('name', ['dtb', 'dtb_test', 'dtb_test_local'])
def test_the_suite_runs_on_a_database_named_for_it(name: str):
    assert checked_database(f'mssql+pyodbc://sa:pw@localhost:1433/{name}?driver=x') == name


def test_a_page_comes_with_both_counts(session: Session):
    """SPEC-C1.1: with no filter the total is every row."""
    response = table.fetch_sync(request(*ALL, start=1, length=2, draw=7), session)
    assert response.draw == 7
    assert (response.recordsTotal, response.recordsFiltered) == (5, 5)
    assert ids(response) == [2, 3]  # no order asked: the primary key orders the rows


def every_row(max_length: int, **body: Any) -> DTParams:
    """A request for all rows (`length` -1), read under ``max_length``."""
    columns = [{'data': name, 'searchable': True, 'orderable': True} for name in ALL]
    return parse_request({'draw': 1, 'start': 0, 'length': -1, 'columns': columns, **body}, max_length=max_length)


@pytest.mark.parametrize(
    ('max_length', 'body', 'rows'),
    [
        (
            1000,
            {'order': [{'column': 3, 'dir': 'desc'}]},
            [5, 2, 4, 1, 3],
        ),  # every row, in the order asked (the key breaks the tie desc)
        (5, {}, [1, 2, 3, 4, 5]),  # exactly the maximum
        (3, {'start': 2}, [3, 4, 5]),  # the rows from `start` fit, though the table holds more than the maximum
        (3, {'start': 7}, []),  # past the end: the empty page of PRD-C3
    ],
    ids=['fits', 'exactly-the-maximum', 'from-start', 'past-the-end'],
)
def test_all_rows_are_answered_when_they_fit_under_the_maximum(
    session: Session, max_length: int, body: dict[str, Any], rows: list[int]
):
    """SPEC-C12.6: `length` -1 is every row from `start`, never cut short, when they are at most the `max_length`
    the request was read with; a page of -1 rows, or one cut at the maximum, fails here. The page asks for at most the
    maximum, never `LIMIT -1`, which SQLite reads as no limit and the other databases refuse."""
    sent: list[tuple[str, Any]] = []
    event.listen(session.get_bind(), 'before_cursor_execute', lambda *args: sent.append((args[2], args[3])))
    response = table.fetch_sync(every_row(max_length, **body), session)
    assert (response.recordsTotal, response.recordsFiltered, ids(response)) == (5, 5, rows)
    pages = [(text, values) for text, values in sent if 'count(' not in text.lower()]
    if body.get('start', 0) >= 5:  # past the counted end: the empty page runs no statement (SPEC-C3.4)
        assert pages == []
        return
    page, values = pages[0]
    bound = list(values.values() if isinstance(values, dict) else values)
    assert -1 not in bound
    assert max_length in bound or re.search(rf'\b{max_length}\b', page)


def test_all_rows_survive_the_validations_an_app_may_put_the_request_through(session: Session):
    """SPEC-P13.9: a request read with `max_length` 4 passes as it is through `DTParams.model_validate` and through a
    field of an app's model, the two ways an app validates an instance again, and keeps that maximum: its 5 rows are
    refused against 4. Held to the default 1000 instead, they would be answered (a maximum of 5 could not tell the
    two apart on 5 rows)."""

    class Outer(BaseModel):
        p: DTParams

    params = every_row(4)
    for again in (DTParams.model_validate(params), Outer(p=params).p):
        assert 'at most 4 match' in refused(table.fetch_sync(again, session), 'page_out_of_range')


def test_all_rows_over_the_maximum_are_refused_with_the_counts_and_no_page(session: Session):
    """SPEC-C12.7, SPEC-C11.2, SPEC-E7.1: one row over the maximum is refused, never cut short (with paging off the
    rows past a cut could not be reached), with the real counts, and only the counts run: one, as nothing filters
    (PRD-C8). A second count, or a page, fails here."""
    statements: list[str] = []
    event.listen(session.get_bind(), 'before_cursor_execute', lambda *args: statements.append(args[2]))
    response = table.fetch_sync(every_row(4), session)
    assert refused(response, 'page_out_of_range') == (
        'This table shows all its rows only when at most 4 match. Narrow the search so fewer rows match.'
    )
    assert (response.recordsTotal, response.recordsFiltered) == (5, 5)
    assert counts_then_page(statements) == [True]


async def test_the_async_fetch_answers_all_rows_and_refuses_them_over_the_maximum(async_session: AsyncSession):
    """SPEC-C12.6, SPEC-C12.7 through `fetch`, which runs its statements by its own lines; the maximum is held against
    the filtered count, not the total (3 of the 5 rows hold `example`)."""
    searched = {'search': {'value': 'example'}}
    assert ids(await table.fetch(every_row(3, **searched), async_session)) == [1, 4, 5]
    response = await table.fetch(every_row(2, **searched), async_session)
    refused(response, 'page_out_of_range')
    assert (response.recordsTotal, response.recordsFiltered) == (5, 3)


def test_a_filter_mistake_comes_before_a_refusal_of_all_rows(session: Session):
    """SPEC-E3.16: a mistake of the plan (step 2) is answered before the refusal of all rows (step 5), and nothing
    runs."""
    statements: list[str] = []
    event.listen(session.get_bind(), 'before_cursor_execute', lambda *args: statements.append(args[2]))
    refused(table.fetch_sync(every_row(1, **criterion('age', '=', 'abc')), session), 'invalid_number')
    assert statements == []


# -- a bounded filtered count (`max_filtered_count`) ---

#: The search 3 of the 5 rows match (their e-mail addresses), ordered by age, highest first: rows 5, 4, 1
EXAMPLE = {'search': {'value': 'example'}, 'order': [{'column': 3, 'dir': 'desc'}]}
BOUNDED = 'recordsFilteredBounded'


def bounded(count: int, **options: Any) -> SQLTable:
    """`table`'s columns, its filtered count bounded at ``count``. The option goes in through ``options`` so that a
    table without it fails each test at this one call, with Python's own ``unexpected keyword argument``."""
    options['max_filtered_count'] = count
    return SQLTable(people, COLUMNS, **options)


def ids_of(answer: dict[str, Any]) -> list[int]:
    """The ids of an answer's rows, as `to_dict` gives them."""
    assert 'error' not in answer, answer['error']
    return [row['id'] for row in answer['data']]


@pytest.mark.parametrize(
    ('bound', 'answer'),
    [(2, (5, 2, True, [5, 4])), (3, (5, 3, False, [5, 4, 1]))],
    ids=['more-than-the-bound', 'exactly-the-bound'],
)
def test_a_search_that_more_rows_match_than_the_bound_answers_the_bound_and_says_so(
    session: Session, bound: int, answer: tuple[int, int, bool, list[int]]
):
    """SPEC-C20.1: A search 3 rows match, on a table bounded at 2, answers `recordsFiltered` 2 and
    `recordsFilteredBounded` true, and its page is the first 2 matches in the request's order; bounded at 3 it is the
    exact count and false. Catches the bound ignored, one applied to `recordsTotal`, a key that does not say whether the
    count was cut, and an off-by-one that calls exactly N matches bounded."""
    response = bounded(bound).fetch_sync(request(*ALL, **EXAMPLE), session).to_dict()
    assert (response['recordsTotal'], response['recordsFiltered'], response.get(BOUNDED), ids_of(response)) == answer


def test_the_bounded_filtered_count_reads_at_most_one_row_more_than_the_bound(session: Session):
    """SPEC-C20.2: The filtered count of a table bounded at 2 is a count of at most 3 matching rows, so a broad search
    over a large table costs what its page costs: it binds 3 (`LIMIT`, `TOP` or `FETCH FIRST`, bound or written in), and
    a full count, or one cut at the bound itself, which could not tell 2 matches from more, fails here. The count with a
    `WHERE` is the filtered one; the total has none."""
    sent: list[tuple[str, Any]] = []
    event.listen(session.get_bind(), 'before_cursor_execute', lambda *args: sent.append((args[2], args[3])))
    bounded(2).fetch_sync(request(*ALL, **EXAMPLE), session)
    [(statement, values)] = [
        (text, values) for text, values in sent if 'count(' in text.lower() and 'where' in text.lower()
    ]
    bound = list(values.values() if isinstance(values, dict) else values)
    assert 3 in bound or re.search(r'\b3\b', statement), statement
    [(total, total_values)] = [
        (text, values) for text, values in sent if 'count(' in text.lower() and 'where' not in text.lower()
    ]
    total_bound = list(total_values.values() if isinstance(total_values, dict) else total_values)
    assert 3 not in total_bound and not re.search(r'\b3\b', total), total


def test_a_request_that_filters_nothing_beyond_the_scope_counts_every_row_and_pages_past_the_bound(session: Session):
    """SPEC-C20.3: PRD-C8: with nothing beyond the base filter and the scope, the filtered count is the total, exact
    whatever the bound, and the key says it is not cut; the pages past the bound are read. Catches a bound on the total,
    a scope taken for a search, and a page cut at the bound when the count was not."""
    response = bounded(2).fetch_sync(request(*ALL, start=3, length=2), session, scope=people.c.id > 0).to_dict()
    assert (response['recordsTotal'], response['recordsFiltered'], response.get(BOUNDED)) == (5, 5, False)
    assert ids_of(response) == [4, 5]


@pytest.mark.parametrize(
    ('bound', 'start', 'length', 'rows'),
    [(2, 1, 10, [4]), (2, 2, 10, []), (2, 0, 1, [5]), (3, 1, 1, [4]), (1, 2, 10, [])],
    ids=['cut-at-the-bound', 'start-at-the-bound', 'shorter-than-the-bound', 'a-middle-page', 'start-past-the-bound'],
)
def test_the_pages_of_a_bounded_search_end_at_the_bound(
    session: Session, bound: int, start: int, length: int, rows: list[int]
):
    """SPEC-C20.4: the pages of a search 3 rows match (5, 4, 1) are the request's order cut at the bound: bounded at 2,
    from `start` 1 one row, and from `start` 2, the bound, the empty page with both counts and the key (PRD-C3), though a third row
    matches; a page shorter than the cut keeps its `length`; a middle page (bounded at 3, `start` 1, `length` 1) is its
    own row; and from past the bound (bounded at 1, `start` 2) the page is empty. Catches a page that reads past the
    count it answers with, which a pager could not reach, a cut that ignores `length`, a cut measured from the first row
    instead of `start`, and a negative limit, which SQLite reads as none."""
    response = bounded(bound).fetch_sync(request(*ALL, start=start, length=length, **EXAMPLE), session).to_dict()
    counts = (response['recordsTotal'], response['recordsFiltered'], response.get(BOUNDED))
    assert counts == (5, bound, bound < 3)
    assert ids_of(response) == rows


@pytest.mark.parametrize(
    ('bound', 'answer'),
    [(2, ('page_out_of_range', 2, True, [])), (3, (None, 3, False, [1, 4, 5]))],
    ids=['bounded', 'exact'],
)
def test_all_rows_of_a_bounded_search_are_refused_and_of_an_exact_one_answered(
    session: Session, bound: int, answer: tuple[str | None, int, bool, list[int]]
):
    """SPEC-C20.5: PRD-P13: all rows (`length` -1) are never cut short, so a search whose count was cut at 2 is refused
    with `page_out_of_range`, the counts and the key, though 2 rows are far below the request's maximum of 1000; one
    whose exact 3 fit is answered with every row. Catches all rows answered with the first N matches, and all rows
    refused whenever the table is bounded."""
    response = bounded(bound).fetch_sync(every_row(1000, search={'value': 'example'}), session).to_dict()
    found = (response.get('errorCode'), response['recordsFiltered'], response.get(BOUNDED))
    assert (*found, [row['id'] for row in response['data']]) == answer
    assert response['recordsTotal'] == 5


def test_all_rows_of_a_bounded_search_from_the_bound_on_are_the_empty_page(session: Session):
    """SPEC-C20.5: PRD-C3 wins over PRD-C12: all rows of a search bounded at 2, from `start` 2, are the empty page with
    both counts and the key, as a page from there is. Catches the refusal sent where the client can only page back."""
    response = bounded(2).fetch_sync(every_row(1000, start=2, search={'value': 'example'}), session).to_dict()
    assert (response['recordsFiltered'], response.get(BOUNDED), ids_of(response)) == (2, True, [])


def test_a_cached_total_that_answers_both_counts_carries_the_key(session: Session):
    """SPEC-C20.6: PRD-C8, PRD-C14: the second request that filters nothing reads both counts from the total cache and
    runs no count, yet its answer carries the table's counts, so the key, false. Catches a key tied to a count having
    run."""
    cached = bounded(2, total_cache=TotalCache(ttl=60))
    cached.fetch_sync(request(*ALL), session)
    sent: list[str] = []
    event.listen(session.get_bind(), 'before_cursor_execute', lambda *args: sent.append(args[2]))
    response = cached.fetch_sync(request(*ALL), session).to_dict()
    assert [text for text in sent if 'count(' in text.lower()] == []
    assert (response['recordsFiltered'], response.get(BOUNDED)) == (5, False)


def test_the_bounded_key_is_left_out_where_no_count_ran_and_by_a_table_without_the_bound(session: Session):
    """SPEC-C20.6: The key goes with a count: a bounded table's answer to a mistake, which runs no count and carries 0
    and 0, has none, and a table without the bound never sends it, so the wire is unchanged by default; its refusal of
    all rows included, whose counts a shared refusal builds. Catches a key that defaults to false on every answer."""
    mistake = bounded(2).fetch_sync(request(*ALL, **criterion('age', '=', 'abc')), session).to_dict()
    assert (mistake['errorCode'], mistake['recordsFiltered']) == ('invalid_number', 0)
    assert BOUNDED not in mistake
    over = table.fetch_sync(every_row(2, search={'value': 'example'}), session).to_dict()
    assert (over['errorCode'], over['recordsFiltered']) == ('page_out_of_range', 3)
    assert BOUNDED not in over


def test_rows_carry_only_the_declared_columns_under_their_client_names(session: Session):
    """SPEC-R1.1: `email` reads the stored `email_address`, which never reaches the client under its own name."""
    row = table.fetch_sync(request(*ALL, length=1), session).data[0]
    assert set(row) == set(ALL)
    assert row['email'] == 'ann@example.org'


async def test_the_async_fetch_answers_like_the_sync_one(session: Session, async_session: AsyncSession):
    params = request(*ALL, search={'value': 'example'}, order=[{'column': 3, 'dir': 'desc'}])
    assert (await table.fetch(params, async_session)) == table.fetch_sync(params, session)


@pytest.mark.usefixtures('item_rows')
async def test_fetch_sync_answers_on_the_session_an_async_sessions_run_sync_hands_over(
    session: Session, async_session: AsyncSession, database: tuple[str, str]
):
    """`AsyncSession.run_sync` hands its function a sync `Session` whose every statement switches to a greenlet that
    awaits the async driver: `fetch_sync` on it answers as on a plain `Session`, with both caches, the counts and the
    option lists read. A leg without an async driver has no such session."""
    if not database[1]:
        pytest.skip(NO_ASYNC_DRIVER)
    session.commit()  # the async session reads the rows too

    def cached() -> SQLTable:
        return item_table(
            options=('colour', 'active'), total_cache=TotalCache(ttl=60), options_cache=OptionsCache(ttl=60)
        )

    params = item_request(searchPanes={'active': ['true']}, searchPanesLast='active', **CASCADE)
    expected = cached().fetch_sync(params, session)
    assert expected.searchPanes is not None
    table = cached()
    for _ in range(2):  # the second draw is served by the caches
        assert await async_session.run_sync(lambda sync: table.fetch_sync(params, sync)) == expected


async def test_an_async_connection_works_too(async_session: AsyncSession):
    connection = await async_session.connection()
    assert ids(await table.fetch(request(*ALL), connection)) == [1, 2, 3, 4, 5]


def test_a_sync_connection_works_too(session: Session):
    assert ids(table.fetch_sync(request(*ALL), session.connection())) == [1, 2, 3, 4, 5]


async def test_the_drivers_of_this_run_are_supported_and_log_no_untested_backend(
    session: Session, database: tuple[str, str], caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
):
    """SPEC-A14.1: on every leg, so a leg whose driver the registry lacks fails here. The event is logged once per
    process, so the record of what was logged starts empty: an earlier test on the same driver would have used it up.
    A leg without an async driver (DuckDB's) checks its sync one."""
    monkeypatch.setattr(sqlalchemy_backend, '_untested_logged', set())
    with caplog.at_level(logging.WARNING, logger='datatables_backend'):
        assert ids(table.fetch_sync(request(*ALL), session)) == [1, 2, 3, 4, 5]
        if database[1]:
            engine = async_engine(database[1])
            async with AsyncSession(engine) as async_session:
                assert ids(await table.fetch(request(*ALL), async_session)) == [1, 2, 3, 4, 5]
            await engine.dispose()
    assert 'datatables_untested_backend' not in library_log(caplog)


class UntestedDriver(SQLiteDialect_pysqlite):
    """SQLite's own dialect under a driver name no test leg runs (SPEC-A14.2)."""

    driver = 'dtb_untested'
    supports_statement_cache = True


class ListedUntestedDriver(SQLiteDialect_pysqlite):
    """SQLite's own dialect under a driver name the test lists as untested (SPEC-A14.2)."""

    driver = 'dtb_listed'
    supports_statement_cache = True


registry.register('sqlite.dtb_untested', __name__, 'UntestedDriver')
registry.register('sqlite.dtb_listed', __name__, 'ListedUntestedDriver')
registry.register('dtb_named.pysqlite', 'sqlalchemy.dialects.sqlite.pysqlite', 'SQLiteDialect_pysqlite')


def test_an_untested_driver_is_logged_once_naming_the_dialect_and_the_driver(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
):
    """SPEC-A14.2: one driver not listed and one listed as untested, each answering two tables. The record of what was
    logged starts empty, so the test also holds when it runs twice in one process. The async `fetch` reads the same
    dialect object as `fetch_sync`, so the sync run stands for both."""
    monkeypatch.setattr(sqlalchemy_backend, '_untested_logged', set())
    listed = Entry('sqlalchemy', 'sqlite', 'dtb_listed', 'untested', 'dtb_listed')
    monkeypatch.setattr(backends, 'ENTRIES', (*backends.ENTRIES, listed))
    with caplog.at_level(logging.WARNING, logger='datatables_backend'):
        for driver in ('dtb_untested', 'dtb_listed'):
            engine = create_engine(f'sqlite+{driver}:///{tmp_path / driver}.db')
            with engine.begin() as connection:
                people.create(connection)
                connection.execute(people.insert(), ROWS)
            with Session(engine) as untested:
                for each in (SQLTable(people, COLUMNS), SQLTable(people, COLUMNS)):
                    assert ids(each.fetch_sync(request(*ALL), untested)) == [1, 2, 3, 4, 5]
            engine.dispose()
    events = [record for record in caplog.records if record.getMessage().startswith('datatables_untested_backend')]
    assert [(record.name, record.levelno) for record in events] == [('datatables_backend', logging.WARNING)] * 2
    for record, driver in zip(events, ('dtb_untested', 'dtb_listed'), strict=True):
        assert "'sqlite'" in record.getMessage()
        assert f"'{driver}'" in record.getMessage()


def test_a_session_that_binds_each_table_works_too(database: tuple[str, str]):
    """A session with no default bind finds its engine by the table (`Session(binds=...)`, as an app with several
    databases has it): asked without the table, SQLAlchemy raises UnboundExecutionError before any statement runs."""
    engine = create_engine(database[0])
    cached = SQLTable(people, COLUMNS, total_cache=TotalCache(ttl=60), options_cache=OptionsCache(ttl=60))
    with Session(binds={people: engine}) as bound:
        assert ids(cached.fetch_sync(request(*ALL), bound)) == [1, 2, 3, 4, 5]
    engine.dispose()


async def test_an_async_session_that_binds_each_table_works_too(database: tuple[str, str]):
    engine = async_engine(database[1])
    cached = SQLTable(people, COLUMNS, total_cache=TotalCache(ttl=60))
    async with AsyncSession(binds={people: engine}) as bound:
        assert ids(await cached.fetch(request(*ALL), bound)) == [1, 2, 3, 4, 5]
    await engine.dispose()


def test_the_base_filter_limits_the_total_too(session: Session):
    """SPEC-C1.1: a base filter limits the total. SPEC-C1.2: a search narrows the filtered count, not the total.
    SPEC-F31.1: with no search the rows are the base filter's, and both counts are its."""
    reds = SQLTable(people, COLUMNS, base_filter=people.c.team == 'red')
    response = reds.fetch_sync(request(*ALL), session)
    assert (response.recordsTotal, response.recordsFiltered, ids(response)) == (2, 2, [1, 3])
    response = reds.fetch_sync(request(*ALL, search={'value': 'ann'}), session)
    assert (response.recordsTotal, response.recordsFiltered) == (2, 2)
    response = reds.fetch_sync(request(*ALL, search={'value': 'anna'}), session)
    assert (response.recordsTotal, response.recordsFiltered, ids(response)) == (2, 1, [3])


def test_a_scope_limits_the_total_the_count_and_the_page_together_with_the_base_filter(session: Session):
    """SPEC-F31.2: the base filter `team = 'red'` alone gives rows 1 and 3, and the scope `id > 1` alone rows 2 to 5; the
    two apply together, to the total and to the filtered set (its count and its page come from one statement). A scope
    that replaced the base filter shows rows 2 to 5, one that missed the total a total of 2, and one that missed the
    filtered set rows 1 and 3. SPEC-F31.3: a scope of `None` answers as no scope does."""
    reds, scope = SQLTable(people, COLUMNS, base_filter=people.c.team == 'red'), people.c.id > 1
    response = reds.fetch_sync(request(*ALL), session, scope=scope)
    assert (response.recordsTotal, response.recordsFiltered, ids(response)) == (1, 1, [3])
    response = reds.fetch_sync(request(*ALL, search={'value': 'ann'}), session, scope=scope)
    assert (response.recordsTotal, response.recordsFiltered, ids(response)) == (1, 1, [3])  # row 1 holds `ann` too
    params = request(*ALL, search={'value': 'ann'})
    assert reds.fetch_sync(params, session, scope=None) == reds.fetch_sync(params, session)


@pytest.mark.parametrize('given', ['id > 1', people, select(people.c.id)], ids=['text', 'table', 'select'])
def test_a_base_filter_that_is_no_condition_fails_when_the_table_is_built(given: Any):
    """SPEC-F31.4: SQLAlchemy refuses plain text, a table or a `select()` as a condition only when the first request
    runs it, so the mistake would reach a user; found at start-up, naming the fix."""
    with pytest.raises(TypeError, match=r'base_filter.*sqlalchemy\.text'):
        SQLTable(people, COLUMNS, base_filter=given)


class _Mapped(DeclarativeBase):
    pass


class MappedPerson(_Mapped):
    """A mapped class over `dtb_test_people`, which an app may pass where the table belongs."""

    __tablename__ = people.name
    id: Mapped[int] = mapped_column(primary_key=True)


@pytest.mark.parametrize(
    ('given', 'fix'),
    [(MappedPerson, r'MappedPerson\.__table__'), (select(people), r'\.subquery\(\)')],
    ids=['mapped-class', 'select'],
)
def test_a_source_that_is_no_table_join_or_subquery_fails_when_the_table_is_built_naming_the_fix(given: Any, fix: str):
    """SPEC-A7.2: a mapped class or a `select()` as the source raised SQLAlchemy's bare `AttributeError` ("has no
    attribute 'columns'"), which names neither the argument nor the fix; it is a `TypeError` naming `source` and how to
    pass a table (`Model.__table__`) or a subquery (`select(...).subquery()`)."""
    with pytest.raises(TypeError, match=rf'source.*{fix}'):
        SQLTable(given, [Column('id')])


def test_sql_text_and_a_mapped_attribute_are_conditions_of_the_whole_answer(session: Session):
    """SPEC-F31.4: SQL text in `text()` limits every statement the answer is built from, which are built apart: the
    total, the filtered count, an option list and the total cache's key (two filters sharing a cache would otherwise
    share a total). A scope in `text()` limits too, and a mapped class's boolean attribute, which is no SQL
    expression itself, is a base filter."""
    cache = TotalCache(ttl=60)
    listed_team = [*COLUMNS[:-1], Column('team', orderable=False, options=True)]
    above_one = SQLTable(people, listed_team, base_filter=text('id > 1'), total_cache=cache)
    above_three = SQLTable(people, COLUMNS, base_filter=text('id > 3'), total_cache=cache)
    found = above_one.fetch_sync(request(*ALL, search={'value': 'bob'}, **PANE_OPTIONS), session)
    assert (found.recordsTotal, found.recordsFiltered, ids(found)) == (4, 1, [2])
    assert listed(found)['team'] == [option('blue', 2), option('green'), option('red')]
    assert above_three.fetch_sync(request(*ALL), session).recordsTotal == 2
    assert above_one.fetch_sync(request(*ALL), session).recordsTotal == 4
    scoped = table.fetch_sync(request(*ALL), session, scope=text('id > 3'))
    assert (scoped.recordsTotal, scoped.recordsFiltered, ids(scoped)) == (2, 2, [4, 5])

    class Base(DeclarativeBase):
        pass

    class Person(Base):
        __tablename__ = people.name
        id: Mapped[int] = mapped_column(primary_key=True)
        active: Mapped[bool] = mapped_column()

    mapped = SQLTable(Person.__table__, [Column('id')], base_filter=Person.active)
    assert ids(mapped.fetch_sync(request('id'), session)) == [1, 4]


def test_row_hooks_shape_rows_and_add_row_id_and_data(session: Session):
    hooked = SQLTable(
        people,
        COLUMNS,
        row_hooks=RowHooks(
            shape=lambda row: {'id': row['id'], 'label': row['name'].upper()},
            row_id=lambda row: f'person-{row["id"]}',
            row_data=lambda row: {'pk': row['id']} if row['id'] == 1 else None,
        ),
    )
    first, second = hooked.fetch_sync(request(*ALL, length=2), session).data
    assert first == {'id': 1, 'label': 'ANN', 'DT_RowId': 'person-1', 'DT_RowData': {'pk': 1}}
    assert 'DT_RowData' not in second


def test_a_row_shaped_through_a_model_carries_the_field_the_model_adds(session: Session):
    """SPEC-R2.1: `shape` maps each row through a Pydantic model that adds `label`; every row carries it."""
    shaped = SQLTable(people, COLUMNS, row_hooks=labelled('name'))
    rows = shaped.fetch_sync(request(*ALL), session).data
    assert [(row['id'], row['label']) for row in rows] == [
        (1, 'label Ann'), (2, 'label Bob'), (3, 'label anna_100%'), (4, 'label Cy'), (5, 'label Dee'),
    ]  # fmt: skip
    assert all(set(row) == {*ALL, 'label'} for row in rows)


def test_the_row_id_hook_adds_dt_rowid_and_without_it_no_row_has_one(session: Session):
    """SPEC-R3.1: a hook returning `row_<id>` gives each row its `DT_RowId`; the plain table adds none."""
    hooked = SQLTable(people, COLUMNS, row_hooks=RowHooks(row_id=lambda row: f'row_{row["id"]}'))
    rows = hooked.fetch_sync(request(*ALL), session).data
    assert [row['DT_RowId'] for row in rows] == [f'row_{number}' for number in range(1, 6)]
    assert all('DT_RowId' not in row for row in table.fetch_sync(request(*ALL), session).data)


def test_a_row_id_of_0_is_kept_and_none_or_empty_adds_none(session: Session):
    """SPEC-R3.2: an integer key starts at 0 in many tables; a test of truth drops that row's id, and only that one."""
    hooked = SQLTable(people, COLUMNS, row_hooks=RowHooks(row_id=lambda row: [0, False, None, '', 'e'][row['id'] - 1]))
    rows = hooked.fetch_sync(request(*ALL), session).data
    assert [row.get('DT_RowId', 'none') for row in rows] == [0, False, 'none', 'none', 'e']


def test_the_row_data_hook_adds_dt_rowdata_and_without_it_no_row_has_any(session: Session):
    """SPEC-R4.1: a hook returning `{"pk": id}` gives each row its `DT_RowData`; the plain table adds none."""
    hooked = SQLTable(people, COLUMNS, row_hooks=RowHooks(row_data=lambda row: {'pk': row['id']}))
    rows = hooked.fetch_sync(request(*ALL), session).data
    assert [row['DT_RowData'] for row in rows] == [{'pk': number} for number in range(1, 6)]
    assert all('DT_RowData' not in row for row in table.fetch_sync(request(*ALL), session).data)


def test_a_declared_column_the_source_lacks_fails_at_construction():
    """SPEC-D2.2: a column whose field the source has not is the integrator's mistake, raised when the table is built."""
    with pytest.raises(SchemaError, match='nope'):
        SQLTable(people, [Column('id'), Column('nope')])


def test_the_total_is_cached_until_the_ttl(session: Session):
    """SPEC-C16.1: with a global search `red` (rows 1 and 3), so that the total is a count of its own (PRD-C8), a write
    is not seen until `clear()`; the filtered count is always live."""
    cache, params = TotalCache(ttl=60), request(*ALL, search={'value': 'red'})
    cached = SQLTable(people, COLUMNS, total_cache=cache)
    assert cached.fetch_sync(params, session).recordsTotal == 5
    session.execute(people.insert(), EVE)  # a sixth row, `red` too
    response = cached.fetch_sync(params, session)
    assert (response.recordsTotal, response.recordsFiltered) == (5, 3)  # the cached total, the live filtered count
    cache.clear()
    assert cached.fetch_sync(params, session).recordsTotal == 6


def _scoped_by_base_filter(team: str, cache: TotalCache) -> SQLTable:
    return SQLTable(people, [Column('id'), Column('name')], base_filter=people.c.team == team, total_cache=cache)


def _scoped_in_a_subquery(team: str, cache: TotalCache) -> SQLTable:
    scoped = select(people).where(people.c.team == team).subquery('scoped')
    return SQLTable(scoped, [Column('id'), Column('name')], total_cache=cache)


def _scoped_in_a_join(team: str, cache: TotalCache) -> SQLTable:
    other = people.alias('other')
    joined = people.join(other, and_(other.c.id == people.c.id, other.c.team == team))
    columns = [Column('id', field='dtb_test_people_id'), Column('name', field='dtb_test_people_name')]
    return SQLTable(joined, columns, total_cache=cache)


@pytest.mark.parametrize('scoped', [_scoped_by_base_filter, _scoped_in_a_subquery, _scoped_in_a_join])
def test_two_scopes_that_differ_only_in_a_bound_value_never_share_a_total(
    scoped: Callable[[str, TotalCache], SQLTable], session: Session
):
    """SPEC-C15.1, SPEC-C15.5, SPEC-C15.6: one cache, and the team `red` (rows 1 and 3) then `green` (row 4). A key
    that leaves out a bound value, of the base filter or of the source, shows `green` the total of `red`."""
    cache, params = TotalCache(ttl=60), request('id', 'name', search={'value': 'e'})
    totals = [scoped(team, cache).fetch_sync(params, session).recordsTotal for team in ('red', 'green')]
    assert totals == [2, 1]


async def test_the_async_fetch_keeps_two_scopes_apart_too(async_session: AsyncSession):
    """SPEC-C15.5 through `fetch`, which reads and fills the cache in code of its own."""
    cache, params = TotalCache(ttl=60), request('id', 'name', search={'value': 'e'})
    totals = [
        (await _scoped_in_a_subquery(team, cache).fetch(params, async_session)).recordsTotal
        for team in ('red', 'green')
    ]
    assert totals == [2, 1]


def test_two_scopes_passed_to_fetch_never_share_a_total(session: Session):
    """SPEC-C15.8: one table without a base filter and one cache, and the scopes `team = 'red'` (rows 1 and 3) then
    `green` (row 4) on the same request. A key built from the table alone shows `green` the total of `red`."""
    cache, params = TotalCache(ttl=60), request('id', 'name', search={'value': 'e'})
    cached = SQLTable(people, [Column('id'), Column('name')], total_cache=cache)
    totals = [cached.fetch_sync(params, session, scope=people.c.team == team).recordsTotal for team in ('red', 'green')]
    assert totals == [2, 1]


async def test_the_async_fetch_keeps_two_scopes_apart_too_when_they_are_passed_to_fetch(async_session: AsyncSession):
    """SPEC-C15.8 through `fetch`, which reads and fills the cache in code of its own."""
    cache, params = TotalCache(ttl=60), request('id', 'name', search={'value': 'e'})
    cached = SQLTable(people, [Column('id'), Column('name')], total_cache=cache)
    totals = [
        (await cached.fetch(params, async_session, scope=people.c.team == team)).recordsTotal
        for team in ('red', 'green')
    ]
    assert totals == [2, 1]


class _every_row(ColumnElement[bool]):  # noqa: N801
    """A condition with a handler for each database the tests run on and none for SQLAlchemy's default dialect, as
    an application's own construct or MySQL's ``MATCH`` has."""

    inherit_cache = True


@compiles(_every_row, 'sqlite')
@compiles(_every_row, 'postgresql')
@compiles(_every_row, 'mysql')
@compiles(_every_row, 'mariadb')
@compiles(_every_row, 'mssql')
@compiles(_every_row, 'duckdb')
@compiles(_every_row, 'oracle')
def _every_row_sql(element: _every_row, compiler: SQLCompiler, **kw: Any) -> str:
    return '1 = 1'


def test_a_base_filter_only_its_database_can_compile_works_with_a_cache(session: Session):
    """SPEC-C15.7: a cache key compiled for another dialect than the session's raises on every request."""
    cached = SQLTable(people, COLUMNS, base_filter=_every_row(), total_cache=TotalCache(ttl=60))
    assert cached.fetch_sync(request(*ALL), session).recordsTotal == 5


SCOPE_VALUE = 'tenant-zq-4711'


def test_a_store_that_is_no_total_cache_serves_the_second_draw_and_sees_only_digests(session: Session):
    """SPEC-C18.1: a plain class with `get` and `put`. A row deleted between two draws leaves the total at 5, so the
    second is served from it. Every key it was given is a SHA-256 digest: the scope's bound value is in the count that
    makes the key, and never reaches the store."""
    store = Store()
    cached = SQLTable(people, COLUMNS, total_cache=store)
    scope = people.c.team != SCOPE_VALUE
    assert cached.fetch_sync(request(*ALL), session, scope=scope).recordsTotal == 5
    session.execute(people.delete().where(people.c.id == 5))
    assert cached.fetch_sync(request(*ALL), session, scope=scope).recordsTotal == 5
    assert store.keys
    assert all(re.fullmatch('[0-9a-f]{64}', key) for key in store.keys)
    assert not any(SCOPE_VALUE in key for key in store.keys)


async def test_an_async_store_serves_the_second_async_draw_and_sees_only_digests(async_session: AsyncSession):
    """SPEC-C18.2: the same through `fetch` with a store whose methods are coroutines."""
    store = AsyncStore()
    cached = SQLTable(people, COLUMNS, total_cache=store)
    scope = people.c.team != SCOPE_VALUE
    assert (await cached.fetch(request(*ALL), async_session, scope=scope)).recordsTotal == 5
    await async_session.execute(people.delete().where(people.c.id == 5))
    assert (await cached.fetch(request(*ALL), async_session, scope=scope)).recordsTotal == 5
    assert store.keys
    assert all(re.fullmatch('[0-9a-f]{64}', key) for key in store.keys)
    assert not any(SCOPE_VALUE in key for key in store.keys)


async def test_a_store_whose_methods_return_awaitables_is_awaited_too(async_session: AsyncSession):
    """SPEC-C18.2: `fetch` awaits what `get` and `put` return, whichever way the store is written."""
    store = AwaitingStore()
    cached = SQLTable(people, COLUMNS, total_cache=store)
    scope = people.c.team != SCOPE_VALUE
    assert (await cached.fetch(request(*ALL), async_session, scope=scope)).recordsTotal == 5
    await async_session.execute(people.delete().where(people.c.id == 5))
    assert (await cached.fetch(request(*ALL), async_session, scope=scope)).recordsTotal == 5
    assert store.keys
    assert all(re.fullmatch('[0-9a-f]{64}', key) for key in store.keys)
    assert not any(SCOPE_VALUE in key for key in store.keys)


def test_a_store_that_says_it_is_empty_is_used_all_the_same(session: Session):
    """SPEC-C18.3: a store is in use because it was given, not because it is truthy."""
    cached = SQLTable(people, COLUMNS, total_cache=EmptyStore())
    assert cached.fetch_sync(request(*ALL), session).recordsTotal == 5
    session.execute(people.delete().where(people.c.id == 5))
    assert cached.fetch_sync(request(*ALL), session).recordsTotal == 5


async def test_the_async_fetch_uses_a_store_that_says_it_is_empty_too(async_session: AsyncSession):
    """SPEC-C18.3 through `fetch`, which reads and fills the store in code of its own."""
    cached = SQLTable(people, COLUMNS, total_cache=EmptyStore())
    assert (await cached.fetch(request(*ALL), async_session)).recordsTotal == 5
    await async_session.execute(people.delete().where(people.c.id == 5))
    assert (await cached.fetch(request(*ALL), async_session)).recordsTotal == 5


def test_a_cached_total_is_read_and_not_written_again(session: Session):
    """SPEC-C14.7: two unfiltered draws put the total once; the second reads it and does not put it again."""
    store = Store()
    cached = SQLTable(people, COLUMNS, total_cache=store)
    for _ in range(2):
        cached.fetch_sync(request(*ALL), session)
    assert store.puts == 1


async def test_the_async_fetch_reads_a_cached_total_and_does_not_write_it_again(async_session: AsyncSession):
    """SPEC-C14.7 through `fetch`, which reads and writes the store in a copy of its own."""
    store = AsyncStore()
    cached = SQLTable(people, COLUMNS, total_cache=store)
    for _ in range(2):
        await cached.fetch(request(*ALL), async_session)
    assert store.inner.puts == 1


def test_fetch_sync_with_an_async_store_raises_before_any_statement_runs(session: Session):
    """SPEC-C18.4: the message names the condition and the fix, and the database saw nothing."""
    statements: list[str] = []
    event.listen(session.get_bind(), 'before_cursor_execute', lambda *args: statements.append(args[2]))
    cached = SQLTable(people, COLUMNS, total_cache=AsyncStore())
    with pytest.raises(TypeError, match='call fetch'):
        cached.fetch_sync(request(*ALL), session)
    assert not [s for s in statements if 'dtb_test_people' in s]


def test_fetch_sync_with_a_store_returning_awaitables_raises(session: Session):
    """SPEC-C18.4: `get` returns an awaitable the sync path cannot use; it is an error, not a total."""
    cached = SQLTable(people, COLUMNS, total_cache=AwaitingStore())
    with pytest.raises(TypeError, match='call fetch'):
        cached.fetch_sync(request(*ALL), session)


@pytest.mark.parametrize(
    'given', [object(), {}, OptionsCache(), TotalCache], ids=['plain-object', 'dict', 'options-cache', 'the-class']
)
def test_a_total_cache_without_get_and_put_fails_when_the_table_is_built(given: Any):
    """SPEC-C18.5: an object without `get` and `put` would fail only at the first request that counts, a `dict` (it
    has `get`) only when a total is put, an `OptionsCache` (whose `get` and `put` keep lists) at its first hit, and the
    class `TotalCache` (its methods unbound) at every request; found at start-up, naming the argument."""
    with pytest.raises(TypeError, match='total_cache'):
        SQLTable(people, COLUMNS, total_cache=given)


def test_row_hooks_that_are_no_row_hooks_fail_when_the_table_is_built():
    """SPEC-R2.2: a dict of hooks would fail only when the first row is shaped; found at start-up, naming the class to
    give."""
    hooks: Any = {'shape': dict}
    with pytest.raises(TypeError, match=r'^row_hooks must be a RowHooks'):
        SQLTable(people, COLUMNS, row_hooks=hooks)


# -- ordering ---


def test_order_follows_the_requests_columns_then_the_primary_key(session: Session):
    params = request(*ALL, order=[{'column': 3, 'dir': 'asc'}])  # age; Ann and Cy tie at 31; row 3's age is NULL
    assert [row for row in ids(table.fetch_sync(params, session)) if row != 3] == [1, 4, 2, 5]


def test_null_comes_first_in_an_ascending_order(session: Session):
    """SPEC-O2.1, SPEC-O2.4: PostgreSQL's proof, which puts NULL last ascending when left to itself; the other
    databases order NULL lowest themselves."""
    params = request(*ALL, order=[{'column': 3, 'dir': 'asc'}])
    assert ids(table.fetch_sync(params, session))[0] == 3


def test_a_descending_order_is_the_reverse_of_the_ascending_one(session: Session):
    """SPEC-O3.1, and SPEC-O2.1 descending: Ann and Cy tie at 31, and the key breaks the tie in the order's own
    direction, so Cy (4) comes before Ann (1). Row 3's NULL is last: PostgreSQL would put it first."""
    params = request(*ALL, order=[{'column': 3, 'dir': 'desc'}])
    assert ids(table.fetch_sync(params, session)) == [5, 2, 4, 1, 3]


def test_the_key_follows_the_first_of_several_order_entries(session: Session):
    """SPEC-O3.1 with two applied entries: Ann (1) and Cy (4) tie on `age` and on `active`, and the key breaks the
    tie as `age` runs, descending, not as the last entry does."""
    several = SQLTable(people, [Column('id'), Column('age'), Column('active')])
    params = request('id', 'age', 'active', order=[{'column': 1, 'dir': 'desc'}, {'column': 2, 'dir': 'asc'}])
    assert ids(several.fetch_sync(params, session)) == [5, 2, 4, 1, 3]


def test_null_placement_is_written_only_where_the_database_needs_it(session: Session):
    """PRD-O2: `id` cannot hold NULL and is ordered plainly, so an index on it still serves the order; `age` can,
    and gets its placement on a database that would put NULL elsewhere (PostgreSQL, DuckDB and Oracle put it last).
    MySQL and SQL Server do not take the clause."""
    statements: list[str] = []
    event.listen(session.get_bind(), 'before_cursor_execute', lambda *args: statements.append(args[2]))
    table.fetch_sync(request(*ALL, order=[{'column': 0, 'dir': 'desc'}, {'column': 3, 'dir': 'asc'}]), session)
    order_by = statements[-1][statements[-1].rindex('ORDER BY') :]
    written = ['NULLS FIRST'] if session.get_bind().dialect.name in ('postgresql', 'duckdb', 'oracle') else []
    assert re.findall(r'NULLS \w+', order_by) == written
    # The same `id` through a join: an outer join gives NULL for a column that holds none, so no column of a join
    # is taken to be free of it
    other = people.alias('other')
    joined = SQLTable(people.join(other, people.c.age == other.c.age), [Column('id', field='dtb_test_people_id')])
    joined.fetch_sync(request('id', order=[{'column': 0, 'dir': 'asc'}]), session)
    order_by = statements[-1][statements[-1].rindex('ORDER BY') :]
    assert ('NULLS FIRST' in order_by) == (session.get_bind().dialect.name in ('postgresql', 'duckdb', 'oracle'))


def test_an_order_the_server_does_not_allow_is_refused(session: Session):
    """`team` is declared not orderable, whatever the request claims."""
    refused(table.fetch_sync(request(*ALL, order=[{'column': 6, 'dir': 'asc'}]), session))


def test_an_order_the_request_marks_unorderable_is_answered(session: Session):
    """SPEC-O1.3: the server decides. DataTables sends its default order whatever the column's `orderable` says."""
    params = request(*ALL, flags={'id': {'orderable': False}}, order=[{'column': 0, 'dir': 'desc'}])
    assert ids(table.fetch_sync(params, session)) == [5, 4, 3, 2, 1]


@pytest.mark.parametrize(
    ('names', 'flags', 'order', 'expected'),
    [
        # SPEC-O1.4, SPEC-O8.3, SPEC-O3.3: unorderable on both sides. `age` is then the primary order, and the key
        # follows its direction: following the skipped entry's would put Cy (4) before Ann (1)
        (
            ALL,
            {'team': {'orderable': False}},
            [{'column': 6, 'dir': 'desc'}, {'column': 3, 'dir': 'asc'}],
            [3, 1, 4, 2, 5],
        ),
        # SPEC-O1.5, SPEC-O1.7, SPEC-O4.2: a name the server did not declare, marked unorderable. With every entry
        # skipped the rows come in the key's ascending order, not in the skipped entry's direction
        (('extra', *ALL), {'extra': {'orderable': False}}, [{'column': 0, 'dir': 'desc'}], [1, 2, 3, 4, 5]),
        # SPEC-O1.6: a column that only renders, whatever its `orderable`
        (('', *ALL), {'': {'data': None}}, [{'column': 0, 'dir': 'desc'}], [1, 2, 3, 4, 5]),
        # SPEC-P21.2: how DataTables sends a column whose `data` is a function
        (('function', *ALL), {}, [{'column': 0, 'dir': 'desc'}], [1, 2, 3, 4, 5]),
    ],
    ids=['unorderable-on-both-sides', 'undeclared-and-unorderable', 'nameless', 'function'],
)
def test_an_order_entry_that_cannot_apply_is_skipped(
    session: Session,
    names: tuple[str, ...],
    flags: dict[str, dict[str, Any]],
    order: list[dict[str, Any]],
    expected: list[int],
):
    assert ids(table.fetch_sync(request(*names, flags=flags, order=order), session)) == expected


def test_an_order_on_an_undeclared_name_is_refused_also_when_its_data_is_empty(session: Session):
    """SPEC-O1.5, PRD-P21: a column with a name is not one that only renders, whatever its `data` holds."""
    params = request('', *ALL, flags={'': {'name': 'extra'}}, order=[{'column': 0, 'dir': 'asc'}])
    refused(table.fetch_sync(params, session))


def test_a_column_the_server_names_function_is_ordered_by(session: Session):
    """SPEC-P21.2: `function` is a column that only renders unless the server declares that name."""
    named = SQLTable(people, [Column('function', field='id'), Column('name')])
    response = named.fetch_sync(request('function', 'name', order=[{'column': 0, 'dir': 'desc'}]), session)
    assert [row['function'] for row in response.data] == [5, 4, 3, 2, 1]


def test_a_column_ordered_twice_is_ordered_by_its_first_entry(session: Session):
    """SPEC-O8.4: 2,000 entries on one column are one. SQLite refuses an ORDER BY of that many terms."""
    order = [{'column': 3, 'dir': 'desc'}, *[{'column': 3, 'dir': 'asc'}] * 1999]
    assert ids(table.fetch_sync(request(*ALL, order=order), session)) == [5, 2, 4, 1, 3]


def test_a_skipped_order_entry_or_column_logs_nothing(session: Session, caplog: pytest.LogCaptureFixture):
    """SPEC-E13.2, SPEC-P21.1: a column that only renders and DataTables' default order on it are every request's
    traffic. Each skip there is, is in this request: an order on a column that only renders, on an undeclared one
    and on `team`, which both sides mark unorderable, a column ordered twice, and the two columns the global search
    leaves out."""
    params = request(
        '',
        'extra',
        *ALL,
        flags={'': {'data': None}, 'extra': {'orderable': False}, 'team': {'orderable': False}},
        order=[{'column': index, 'dir': 'asc'} for index in (0, 1, 8, 2, 2)],  # nameless, extra, team, id, id
        search={'value': 'ann'},
    )
    with caplog.at_level(logging.DEBUG, logger='datatables_backend'):
        assert ids(table.fetch_sync(params, session)) == [1, 3]
    assert library_log(caplog) == ''


def test_a_start_at_the_bound_is_an_empty_page_with_both_counts(session: Session):
    """SPEC-P10.1, SPEC-C3.2: the largest `start` reaches each database as an offset it takes."""
    response = table.fetch_sync(request(*ALL, start=2**53 - 1), session)
    assert (response.recordsTotal, response.recordsFiltered, ids(response)) == (5, 5, [])


# -- searches ---


def test_the_global_search_is_a_case_insensitive_substring_over_searchable_columns(session: Session):
    """SPEC-F9.1: `ANN` finds `Ann` and `anna_100%`, a substring in another case."""
    assert ids(table.fetch_sync(request(*ALL, search={'value': 'ANN'}), session)) == [1, 3]


def test_like_wildcards_in_a_search_are_literal(session: Session):
    assert ids(table.fetch_sync(request(*ALL, search={'value': '0%'}), session)) == [3]
    assert ids(table.fetch_sync(request(*ALL, search={'value': 'a_1'}), session)) == [3]


def test_the_global_search_matches_a_date_by_its_day_text(session: Session):
    """SPEC-F23.3: the text of a date column, and of a datetime column, is searched."""
    assert ids(table.fetch_sync(request(*ALL, search={'value': '2026-07-1'}), session)) == [1, 2, 5]
    assert ids(table.fetch_sync(request(*ALL, search={'value': '1980-07'}), session)) == [2]  # a Date column


def test_the_global_search_matches_a_number_by_its_text(session: Session):
    """SPEC-F23.1."""
    assert ids(table.fetch_sync(request(*ALL, search={'value': '45'}), session)) == [2]


@pytest.mark.parametrize(
    ('column', 'text', 'expected'),
    [
        ('age', '1', [1, 4]),  # SPEC-F23.1: a number column searched by its text, a substring: `31`
        ('age', '45', [2]),
        ('born', '1980-07', [2]),  # SPEC-F23.2: a date column's text is `YYYY-MM-DD`
        ('born', '07-15', [2]),  # an infix of it
        ('born', '03-01', [1]),
    ],
)
def test_a_column_search_on_a_number_or_a_date_reads_its_text(
    session: Session, column: str, text: str, expected: list[int]
):
    """SPEC-F23.1, SPEC-F23.2 (on SQL, a number and a date are text to a search)."""
    assert ids(table.fetch_sync(request(*ALL, column_search={column: {'value': text}}), session)) == expected


def test_a_search_on_a_date_time_column_reads_its_day_not_its_time(session: Session):
    """SPEC-F23.2: row 1 was seen at 23:59 on 2026-07-15. A column search and the global search match the day text of
    a `DateTime` column, as they do a `Date` column's, so the time of day finds no row."""
    assert ids(table.fetch_sync(request(*ALL, column_search={'seen': {'value': '07-15'}}), session)) == [1]
    for params in (
        request(*ALL, column_search={'seen': {'value': '23:59'}}),
        request(*ALL, search={'value': '23:59'}),
    ):
        assert ids(table.fetch_sync(params, session)) == []


@pytest.mark.parametrize('column', ['double', 'single', 'decimal'])
@pytest.mark.parametrize(
    ('text', 'expected'),
    [('7', [1, 3, 5]), ('12.5', [2]), ('1234567', [3]), ('-3.25', [4]), ('0.7', [5])],
    ids=['a-digit-of-two', 'a-fraction', 'seven-digits', 'a-negative-fraction', 'no-binary-fraction'],
)
def test_a_number_as_the_table_shows_it_finds_its_row(session: Session, column: str, text: str, expected: list[int]):
    """SPEC-F23.4, PRD-F23: a double-precision column, a single-precision one and a decimal one hold 17, 12.5, 1234567,
    -3.25 and 0.7. A database that cast a float to text with six digits (SQL Server's `CAST`: `1.23457e+006`) or with
    an exponent (PostgreSQL's `real`: `1.234567e+06`) would lose the row of 1234567 to the search `1234567`, and one
    that wrote a `real` by its binary value (`0.699999988079071`, as a cast to double precision does) would lose 0.7.
    MySQL and MariaDB keep six digits of a single-precision `FLOAT`, in its text and in what the driver returns
    (`1234570`, docs/decisions/006), so the table shows no 1234567 there and the search finds nothing: today's result,
    pinned."""
    numbers = Table(
        'dtb_test_tags',
        MetaData(),
        SQLColumn('id', Integer, primary_key=True, autoincrement=False),
        # Oracle's FLOAT counts binary digits and is a decimal number; its IEEE types are BINARY_DOUBLE and BINARY_FLOAT
        SQLColumn('double', Float(53).with_variant(oracle.BINARY_DOUBLE(), 'oracle')),
        SQLColumn('single', Float(24).with_variant(oracle.BINARY_FLOAT(), 'oracle')),
        SQLColumn('decimal', Numeric(10, 2)),
    )
    numbers.create(session.connection())
    session.execute(
        numbers.insert(),
        [
            {'id': id_, 'double': value, 'single': value, 'decimal': Decimal(str(value))}
            for id_, value in enumerate((17, 12.5, 1234567, -3.25, 0.7), start=1)
        ],
    )
    shown = SQLTable(numbers, [Column('id'), Column('double'), Column('single'), Column('decimal')])
    params = request('id', column, column_search={column: {'value': text}})
    six_digits = column == 'single' and text == '1234567' and session.get_bind().dialect.name in ('mysql', 'mariadb')
    assert ids(shown.fetch_sync(params, session)) == ([] if six_digits else expected)


def test_a_column_search_narrows_by_that_column(session: Session):
    params = request(*ALL)
    params.columns[6].search.value = 'RED'
    params.columns[1].search.value = 'ann'
    assert ids(table.fetch_sync(params, session)) == [1, 3]


def test_a_multi_select_matches_its_values_exactly(session: Session):
    params = request(*ALL)
    params.columns[6].search.value = '^(blue|green)$'
    params.columns[6].search.regex = True
    assert ids(table.fetch_sync(params, session)) == [2, 4, 5]


def test_a_multi_select_on_a_number_column_compares_numbers(session: Session):
    params = request(*ALL)
    params.columns[3].search.multi_values = ['31', '60']
    assert ids(table.fetch_sync(params, session)) == [1, 4, 5]


def test_an_undeclared_column_cannot_be_searched_or_sorted(session: Session):
    """SPEC-D6.1 (a value), SPEC-D6.2 (a criterion), SPEC-O1.5 (an order entry): an undeclared name is refused."""
    params = request(*ALL, 'secret')
    params.columns[7].search.value = 's1'
    reason = refused(table.fetch_sync(params, session))
    assert 'secret' not in reason
    refused(table.fetch_sync(request(*ALL, 'secret', order=[{'column': 7, 'dir': 'asc'}]), session))
    refused(table.fetch_sync(request(*ALL, **criterion('secret', '=', 's1')), session))


@pytest.mark.parametrize('name', ['Name', 'name ', 'email_address'])
def test_a_name_must_be_a_declared_name_exactly(session: Session, name: str):
    """SPEC-P15.2: another case, a space after it, and the source field of the renamed `email` name no column."""
    refused(table.fetch_sync(request(*ALL, name, column_search={name: {'value': 'a'}}), session))


#: Each way of asking for the rows of one column, given the column's `data`: the column's own fields and the request's,
#: and the rows `age` gives. An order, a column search, the global search, a ColumnControl search and a SearchBuilder
#: criterion, which names its column by its `data`, as SearchBuilder does
ON_ONE_COLUMN: dict[str, tuple[Callable[[str], tuple[dict[str, Any], dict[str, Any]]], list[int]]] = {
    'order': (lambda _: ({}, {'order': [{'column': 0, 'dir': 'asc'}]}), [3, 1, 4, 2, 5]),
    'column-search': (lambda _: ({'search': {'value': '45', 'regex': False}}, {}), [2]),
    'global-search': (lambda _: ({}, {'search': {'value': '45'}}), [2]),
    'columncontrol': (lambda data: (columncontrol(data, 'equal', '31')[data], {}), [1, 4]),
    'searchbuilder': (lambda data: ({}, criterion(data, '<', '40')), [1, 4]),
}


def _one_column(data: str, name: str, asked: str) -> DTParams:
    """A page of the column (`data`, `name`) and `name`, asking as ``asked`` says."""
    fields, body = ON_ONE_COLUMN[asked][0](data)
    return request(data, 'name', flags={data: {'name': name, **fields}}, **body)


@pytest.mark.parametrize('asked', ON_ONE_COLUMN)
@pytest.mark.parametrize(
    ('data', 'name'),
    [('age', 'years'), ('id', 'age'), ('years', 'age')],
    ids=['only-data-declared', 'both-declared', 'only-name-declared'],
)
def test_a_request_column_is_its_name_when_declared_and_else_its_data(
    session: Session, data: str, name: str, asked: str
):
    """SPEC-P15.2, SPEC-P15.3, SPEC-D6.4: `data` says where the page reads the cell; the server reads `name` when it
    names a declared column, and `data` when it does not. Whichever names `age`, all five ways of asking act on `age`,
    each row holds `age`, and a SearchBuilder criterion, which names its column by `data`, follows the column to `age`.
    The page's other column, `name`, holds no `45`. Acting on `id` instead would give rows 1 to 5 in order, none for
    `45` and for `31`, and every row for `< 40`; an undeclared column would be refused, or left out of the global
    search (rows none)."""
    response = table.fetch_sync(_one_column(data, name, asked), session)
    assert ids(response) == ON_ONE_COLUMN[asked][1]
    assert all('age' in row for row in response.data)


@pytest.mark.parametrize('asked', ON_ONE_COLUMN)
def test_a_request_column_whose_name_and_data_are_both_undeclared_is_refused(session: Session, asked: str):
    """SPEC-P15.4: neither `years` nor `yrs` is declared, so each way of asking is refused, but the global search, which
    leaves the column out (`name` holds no `45`)."""
    response = table.fetch_sync(_one_column('years', 'yrs', asked), session)
    if asked == 'global-search':
        assert ids(response) == []
    else:
        refused(response)


def test_a_criterion_names_the_first_request_column_whose_data_it_is(session: Session):
    """SPEC-D6.4: two columns read `id`; the first is named `age`, so a criterion on `id` is on `age` (rows 1, 4),
    not on the second column, `id` (rows 1 to 5)."""
    columns = [
        {'data': 'id', 'name': name, 'searchable': True, 'orderable': True, 'search': {'value': '', 'regex': False}}
        for name in ('age', '')
    ]
    params = parse_request({'draw': 1, 'start': 0, 'length': 10, 'columns': columns, **criterion('id', '<', '40')})
    assert ids(table.fetch_sync(params, session)) == [1, 4]


def test_a_columncontrol_search_stays_on_its_own_column(session: Session):
    """SPEC-D6.5: column A reads `team` and is named `age`; column B reads `age` and is named `id`. ColumnControl's
    `equal` `31` on A is on `age` (rows 1, 4); resolved again through the `data` its column name matches, it would be
    on B's `id` (rows none)."""
    flags = {'team': {'name': 'age', **columncontrol('team', 'equal', '31')['team']}, 'age': {'name': 'id'}}
    assert ids(table.fetch_sync(request('team', 'age', flags=flags), session)) == [1, 4]


def test_a_column_with_data_and_no_name_is_the_declared_column_of_that_name(session: Session):
    """SPEC-P15.1: `data` `name` with an empty `name` is `name`: a column search on it finds Bob only."""
    assert ids(table.fetch_sync(request(*ALL, column_search={'name': {'value': 'bob'}}), session)) == [2]


def test_an_order_entry_is_decided_by_its_column_index_not_its_name(session: Session):
    """SPEC-P16.1: column 3 is `age`; the entry's `name` `id` is not read. By `id` the rows would come 1 to 5."""
    order = [{'column': 3, 'dir': 'asc', 'name': 'id'}]
    assert ids(table.fetch_sync(request(*ALL, order=order), session)) == [3, 1, 4, 2, 5]


@pytest.mark.parametrize(('name', 'found'), [('name', [2]), ('', None)], ids=['named', 'nameless'])
def test_a_column_whose_data_is_an_object_is_known_by_its_name(session: Session, name: str, found: list[int] | None):
    """SPEC-P18.1: `data` `{"_": "name", "sort": "name"}` with `name` `name` is the declared column; with no `name` it
    is nameless, and a column search on it is refused (PRD-P21)."""
    flags = {'name': {'data': {'_': 'name', 'sort': 'name'}, 'name': name}}
    response = table.fetch_sync(request(*ALL, flags=flags, column_search={'name': {'value': 'bob'}}), session)
    if found is None:
        refused(response)
    else:
        assert ids(response) == found


def test_a_data_of_the_integer_zero_is_a_column_named_zero(session: Session):
    """SPEC-P20.2: DataTables' default `data` is the index, which a JSON body carries as the number 0; a column
    declared `'0'` is that column."""
    zero = SQLTable(people, [Column('0', field='id', type='number'), Column('name')])
    params = request('0', 'name', flags={'0': {'data': 0}}, column_search={'0': {'value': '3'}})
    response = zero.fetch_sync(params, session)
    assert response.error is None, response.error
    assert [row['0'] for row in response.data] == [3]


def test_a_column_search_on_a_nameless_column_is_refused(session: Session):
    """SPEC-P21.3: a column that only renders has no field to search."""
    params = request('', *ALL, flags={'': {'data': None}}, column_search={'': {'value': 'x'}})
    refused(table.fetch_sync(params, session))


def test_the_global_search_leaves_out_a_column_the_server_did_not_declare(session: Session):
    """SPEC-F41.1, SPEC-D6.3: a column the page only renders must not fail every search."""
    assert ids(table.fetch_sync(request('extra', *ALL, search={'value': 'ANN'}), session)) == [1, 3]


def test_a_global_search_over_no_searchable_column_is_refused(session: Session):
    params = request(*ALL)
    for column in params.columns:
        column.searchable = False
    refused(
        table.fetch_sync(params.model_copy(update={'search': params.search.model_copy(update={'value': 'a'})}), session)
    )


def test_a_search_value_hook_transforms_what_the_user_typed(session: Session):
    hooked = SQLTable(people, [Column('id'), Column('secret', search_value=lambda text: f's{text}')])
    params = request('id', 'secret')
    params.columns[1].search.multi_values = ['4']
    assert ids(hooked.fetch_sync(params, session)) == [4]


# -- exact matches in any case (PRD-F9) ---
#
# The spec statements cited speak of their own four-row fixture; the rows here are the same cases on this table.

CASED = ('id', 'kind', 'wrapped', 'ref', 'secret', 'size', 'plain')
#: A collation that tells `red` from `RED`, where the database's default does not. PostgreSQL's and SQLite's do.
CASE_SENSITIVE = {'mysql': 'utf8mb4_bin', 'mariadb': 'utf8mb4_bin', 'mssql': 'Latin1_General_CS_AS'}


class Wrapped(TypeDecorator[str]):
    """Text behind a type of the app's own, as an app declares one to convert values."""

    impl = String
    cache_ok = True


class Nested(TypeDecorator[str]):
    """A type of the app's own over another one: what is stored is two steps away."""

    impl = Wrapped
    cache_ok = True


class Guid(TypeDecorator[str]):
    """A UUID after SQLAlchemy's documented recipe ("Backend-agnostic GUID Type"): PostgreSQL stores it in its own
    `UUID` type, every other database as its 32 hex digits in a `CHAR(32)`. The type converts a value on its way
    into a statement, so `1f960000-0000-...` is compared as `1f9600000000...` there, and back on its way out."""

    impl = CHAR
    cache_ok = True

    def load_dialect_impl(self, dialect: Dialect) -> TypeEngine[Any]:
        if dialect.name == 'postgresql':
            return dialect.type_descriptor(postgresql.UUID())
        return dialect.type_descriptor(CHAR(32))

    def process_bind_param(self, value: str | None, dialect: Dialect) -> str | None:
        if value is None:
            return None
        return str(uuid.UUID(value)) if dialect.name == 'postgresql' else uuid.UUID(value).hex

    def process_result_value(self, value: Any, dialect: Dialect) -> str | None:
        return None if value is None else str(uuid.UUID(str(value)))


def ref(row: int) -> str:
    """The UUID of a row of the `cased` table, as a client writes it."""
    return f'{row}f960000-0000-4000-8000-00000000000{row}'


@pytest.mark.parametrize(
    ('sql_type', 'declared', 'fits', 'named', 'escape'),
    [
        (String(20), 'number', 'string', 'VARCHAR', 'by a cast) a number type'),
        (String(20), 'date', 'string', 'VARCHAR', 'by a cast) a date type'),
        (String(20), 'boolean', 'string', 'VARCHAR', 'by a cast) a boolean type'),
        (Date(), 'number', 'date', 'DATE', 'by a cast) a number type'),
        (DateTime(), 'number', 'date', 'DATETIME', 'by a cast) a number type'),
        (Wrapped(20), 'number', 'string', 'VARCHAR', 'by a cast) a number type'),
        (Boolean(), 'number', 'boolean', 'BOOLEAN', 'cast(column, Integer)'),
        (Boolean(), 'date', 'boolean', 'BOOLEAN', 'cast(column, Integer)'),
        (Integer(), 'date', 'number', 'INTEGER', 'an expression that yields a date'),
        (Numeric(10, 2), 'date', 'number', 'NUMERIC(10, 2)', 'an expression that yields a date'),
        (Float(), 'date', 'number', 'FLOAT', 'an expression that yields a date'),
    ],
)
def test_a_declared_type_that_can_never_match_the_sql_type_fails_at_construction(
    sql_type: TypeEngine[Any], declared: Any, fits: str, named: str, escape: str
):
    """SPEC-D22.1: the column finds no row for any value, or the server refuses the comparison, so the declaration is
    the integrator's mistake, found when the table is built. The message names the column and both types, says what
    to declare instead and how to keep the declared type. A `TypeDecorator` is judged by the type it stores."""
    source = Table(
        'dtb_test_tags', MetaData(), SQLColumn('id', Integer, primary_key=True), SQLColumn('amount', sql_type)
    )
    with pytest.raises(SchemaError) as raised:
        SQLTable(source, [Column('id'), Column('amount', type=declared)])
    message = str(raised.value)
    assert f'"amount" is declared {declared}' in message
    assert f'its SQL type is {named}' in message
    assert f'declare it {fits}' in message
    assert escape in message


def test_a_declared_type_that_can_match_or_is_not_judged_constructs_and_answers(session: Session):
    """SPEC-D22.2: an integer or a boolean column declared `string`, an integer declared `boolean`, an expression
    without a type declared `number`, a `Uuid` declared `string` and a `Date` or a `DateTime` column declared `string`
    or `boolean` are the declarations a mismatch rule must leave alone: some answer today, and the database decides the
    others. The escapes the message names are judged by their own type, not the column's: a boolean cast to an integer
    declared `number` answers, and an integer column given a date type declared `date` builds (the engine's function
    that reads a date stored as a number is not portable, so it is not run)."""
    tags = Table(
        'dtb_test_tags',
        MetaData(),
        SQLColumn('id', Integer, primary_key=True, autoincrement=False),
        SQLColumn('n', Integer, nullable=True),
        SQLColumn('flag', Boolean, nullable=True),
        SQLColumn('uid', Uuid, nullable=True),
        SQLColumn('day', Date, nullable=True),
        SQLColumn('stamp', DateTime, nullable=True),
    )
    tags.create(session.connection())
    session.execute(
        tags.insert(),
        [
            {'id': 1, 'n': 5, 'flag': True, 'uid': uuid.UUID(ref(1)), 'day': date(2024, 3, 5),
             'stamp': datetime(2024, 3, 5, 10, 0)},
            {'id': 2, 'n': None, 'flag': None, 'uid': None, 'day': None, 'stamp': None},
        ],
    )  # fmt: skip
    table = SQLTable(
        tags,
        [
            Column('id'),
            Column('n', type='string'),
            Column('flag', type='string'),
            Column('n_boolean', field='n', type='boolean'),
            Column('uid', type='string'),
            Column('day_string', field='day', type='string'),
            Column('day_boolean', field='day', type='boolean'),
            Column('stamp_string', field='stamp', type='string'),
            Column('stamp_boolean', field='stamp', type='boolean'),
        ],
    )
    for name in ('n', 'flag', 'n_boolean', 'uid', 'day_string', 'day_boolean', 'stamp_string', 'stamp_boolean'):
        found = table.fetch_sync(request('id', name, **criterion(name, 'null')), session)
        assert ids(found) == [2], name
    cast_flag = SQLTable(
        select(tags.c.id, cast(tags.c.flag, Integer).label('flag_number')).subquery(),
        [Column('id'), Column('flag_number', type='number')],
    )
    assert ids(cast_flag.fetch_sync(request('id', **criterion('flag_number', '=', '1')), session)) == [1]
    SQLTable(
        select(tags.c.id, type_coerce(tags.c.n, Date).label('n_day')).subquery(),
        [Column('id'), Column('n_day', type='date')],
    )
    untyped = SQLTable(
        select(tags.c.id, literal_column('n').label('untyped')).subquery(),
        [Column('id'), Column('untyped', type='number')],
    )
    assert ids(untyped.fetch_sync(request('id', 'untyped', **criterion('untyped', '=', '5')), session)) == [1]


#: The columns of `stored_as_other_types` that hold no text, with their values in rows 1 and 2; a PostgreSQL `INTERVAL`
#: is added on PostgreSQL, the one engine that has it
NO_TEXT_COLUMNS: dict[str, tuple[TypeEngine[Any], object, object]] = {
    'n': (Integer(), 5, 0),
    'amount': (Numeric(10, 2), Decimal('1.50'), Decimal('0.00')),
    'flag': (Boolean(), True, False),
    'day': (Date(), date(2024, 3, 5), date(2024, 3, 6)),
    'stamp': (DateTime(), datetime(2024, 3, 5, 10, 0), datetime(2024, 3, 6, 10, 0)),
    'clock': (Time(), day_time(10, 30), day_time(11, 30)),  # not `at`: DuckDB reads `at TIME` as `AT TIME ZONE`
}


@pytest.fixture
def stored_as_other_types(session: Session) -> tuple[SQLTable, dict[str, str]]:
    """The columns of `NO_TEXT_COLUMNS` declared `string`, beside an `Enum` declared `fold_case=False`, and the text
    this database casts each of row 1's values to."""
    columns = dict(NO_TEXT_COLUMNS)
    if session.get_bind().dialect.name == 'postgresql':
        columns['span'] = (postgresql.INTERVAL(), timedelta(days=1, hours=2), timedelta(minutes=5))
    if session.get_bind().dialect.name == 'oracle':
        del columns['clock']  # Oracle has no type for a time of day
    tags = Table(
        'dtb_test_tags',
        MetaData(),
        SQLColumn('id', Integer, primary_key=True, autoincrement=False),
        *(SQLColumn(name, sql_type, nullable=True) for name, (sql_type, _, _) in columns.items()),
        SQLColumn('size', Enum('Small', 'LARGE', name='dtb_test_size'), nullable=True),
    )
    tags.create(session.connection())
    session.execute(
        tags.insert(),
        [
            {'id': 1, 'size': 'Small', **{name: first for name, (_, first, _) in columns.items()}},
            {'id': 2, 'size': 'LARGE', **{name: second for name, (_, _, second) in columns.items()}},
            {'id': 3, 'size': None, **dict.fromkeys(columns)},
        ],
    )
    texts = dict(
        zip(
            columns,
            session.execute(select(*(cast(tags.c[name], String) for name in columns)).where(tags.c.id == 1)).one(),
            strict=True,
        )
    )
    if session.get_bind().dialect.name == 'oracle':  # its CAST writes a date as the session's NLS_DATE_FORMAT says
        texts |= {'day': '2024-03-05', 'stamp': '2024-03-05 10:00:00'}
    table = SQLTable(
        tags,
        [
            Column('id'),
            *(Column(name, type='string') for name in columns),
            Column('size', fold_case=False, options=True),
        ],
    )
    return table, texts


@pytest.mark.parametrize('name', [*NO_TEXT_COLUMNS, 'span'])
def test_an_exact_match_on_a_column_declared_string_compares_the_text_the_database_gives_it(
    session: Session, stored_as_other_types: tuple[SQLTable, dict[str, str]], name: str
):
    """SPEC-D22.4: a column that stores a number, a boolean, a date, a time or (on PostgreSQL) an interval declared
    `string` is matched exactly on its text, as a search reads it. The value was compared with the column as it is
    stored: PostgreSQL has no operator for an integer and text and refuses `abc` as a date, so every value raised;
    MySQL turned `abc` into 0 and found the row holding 0; SQL Server failed converting it. Upper case is folded, as
    on any string column."""
    table, texts = stored_as_other_types
    if name not in texts:
        pytest.skip(f'this database has no type for the column {name!r}: SPEC-D22.4 reads the types it has')
    text = texts[name]
    for body, expected in [
        (criterion(name, '=', text.upper()), [1]),
        (criterion(name, '=', 'abc'), []),
        (criterion(name, '!=', 'abc'), [1, 2, 3]),
        ({'column_search': {name: {'multi_values': [text, 'abc']}}}, [1]),
        ({'flags': columncontrol_list(name, [text, 'abc'])}, [1]),
    ]:
        assert ids(table.fetch_sync(request('id', name, **body), session)) == expected, (body, text)


def test_an_exact_match_on_an_enum_compared_as_sent_finds_no_row_for_a_value_it_does_not_hold(
    session: Session, stored_as_other_types: tuple[SQLTable, dict[str, str]]
):
    """SPEC-D21.4: an `Enum` declared `fold_case=False`, and any `Enum` in a SearchPanes selection (PRD-F47), compare
    a value as sent; one that matches none of its labels holds no row. PostgreSQL read it as the native enum type and
    refused it ("invalid input value for enum"), so the request raised. A label in other letters is the column's to
    decide (PRD-D21): the case-insensitive default collations of MySQL, MariaDB and SQL Server match it, PostgreSQL's
    enum and SQLite's text do not."""
    table, _ = stored_as_other_types
    case_insensitive = session.get_bind().dialect.name in ('mysql', 'mariadb', 'mssql')
    for body, expected in [
        (criterion('size', '=', 'Small'), [1]),
        (criterion('size', '=', 'small'), [1] if case_insensitive else []),
        (criterion('size', '=', 'huge'), []),
        (criterion('size', '!=', 'huge'), [1, 2, 3]),
        ({'column_search': {'size': {'multi_values': ['LARGE', 'huge']}}}, [2]),
        ({'flags': columncontrol_list('size', ['huge'])}, []),
        ({'searchPanes': {'size': ['huge']}}, []),
        ({'searchPanes': {'size': ['huge', 'Small']}}, [1]),
    ]:
        assert ids(table.fetch_sync(request('id', 'size', **body), session)) == expected, body


@pytest.mark.parametrize('sql_type', [Interval(), postgresql.INTERVAL()], ids=['Interval', 'postgresql.INTERVAL'])
@pytest.mark.parametrize('declared', ['number', 'date'])
def test_an_interval_column_declared_a_number_or_a_date_fails_at_construction_with_its_fixes(
    sql_type: TypeEngine[Any], declared: Any
):
    """SPEC-D22.3: an interval is a span of time, no point in it, and SQLAlchemy's `Interval` stores it as the
    date-time that far after 1970 where the database has no interval type, so neither declaration compares it as the
    user means. The message names what the integrator wrote (`INTERVAL`), not the storage SQLAlchemy picked
    (`DATETIME`), and the fixes."""
    source = Table('dtb_test_tags', MetaData(), SQLColumn('id', Integer, primary_key=True), SQLColumn('span', sql_type))
    with pytest.raises(SchemaError) as raised:
        SQLTable(source, [Column('id'), Column('span', type=declared)])
    message = str(raised.value)
    assert '"span"' in message
    assert 'INTERVAL' in message
    assert 'DATETIME' not in message
    assert 'searchable=False' in message
    assert 'leave the type unset' in message
    assert 'yields a number' in message


def test_an_interval_column_declared_a_string_or_a_boolean_or_undeclared_answers_as_a_string(session: Session):
    """SPEC-D22.3, PRD-D8: undeclared, an interval is a string, not the date SQLAlchemy's `Interval` stores, so a
    range condition is the user's mistake and a text search runs. The text each engine gives an interval differs, so
    the searches are checked to answer, not for the rows they find."""
    tags = Table(
        'dtb_test_tags',
        MetaData(),
        SQLColumn('id', Integer, primary_key=True, autoincrement=False),
        SQLColumn('span', Interval, nullable=True),
    )
    tags.create(session.connection())
    session.execute(
        tags.insert(), [{'id': 1, 'span': timedelta(days=1, hours=2)}, {'id': 2, 'span': timedelta(minutes=5)}]
    )
    SQLTable(
        tags,
        [
            Column('id'),
            Column('as_string', field='span', type='string'),
            Column('as_boolean', field='span', type='boolean'),
        ],
    )
    spans = SQLTable(tags, [Column('id'), Column('span')])
    assert ids(spans.fetch_sync(request('id', 'span', **criterion('span', 'null')), session)) == []
    refused(spans.fetch_sync(request('id', 'span', **criterion('span', '<', '1')), session))
    ids(spans.fetch_sync(request('id', 'span', search={'value': '1', 'regex': False}), session))
    ids(spans.fetch_sync(request('id', 'span', **criterion('span', 'contains', '1')), session))


@pytest.fixture
def tags(session: Session) -> Table:
    """A table whose text columns are case-sensitive on every database: `kind` holds `red` in two cases, `wrapped`
    the same values behind a `TypeDecorator`, `ref` a UUID the type `Guid` converts, `secret` is stored transformed
    (a search-value hook prefixes `enc:`), `size` is an enum (a native type on PostgreSQL and MySQL), `uid` is the
    row's UUID in SQLAlchemy's own `Uuid` type, and `uid_text` the same UUID in a `Uuid` that takes and gives text."""
    collation = CASE_SENSITIVE.get(session.get_bind().dialect.name)
    tags = Table(
        'dtb_test_tags',
        MetaData(),
        SQLColumn('id', Integer, primary_key=True, autoincrement=False),
        SQLColumn('kind', String(20, collation=collation)),
        SQLColumn('wrapped', Wrapped(20, collation=collation)),
        SQLColumn('nested', Nested(20), nullable=True),
        SQLColumn('ref', Guid(32)),
        SQLColumn('secret', String(20, collation=collation)),
        SQLColumn('size', Enum('Small', 'LARGE', name='dtb_test_size'), nullable=True),
        SQLColumn('uid', Uuid, nullable=True),
        SQLColumn('uid_text', Uuid(as_uuid=False), nullable=True),
    )
    tags.create(session.connection())
    rows = [
        {'id': 1, 'kind': 'red', 'secret': 'enc:Alpha', 'size': 'Small'},
        {'id': 2, 'kind': 'reddish', 'secret': 'enc:Beta', 'size': 'LARGE'},
        {'id': 3, 'kind': 'blue', 'secret': 'enc:Gamma', 'size': None},
        {'id': 4, 'kind': 'RED', 'secret': 'enc:Delta', 'size': 'Small'},
        {'id': 5, 'kind': 'ÄPFEL', 'secret': 'enc:Eta', 'size': 'LARGE'},
    ]
    session.execute(
        tags.insert(),
        [
            {
                **row,
                'wrapped': row['kind'],
                'nested': row['kind'],
                'ref': ref(row['id']),
                'uid': uuid.UUID(ref(row['id'])),
                'uid_text': ref(row['id']),
            }
            for row in rows
        ],
    )
    same_case = session.execute(select(func.count()).select_from(tags).where(tags.c.kind == 'RED')).scalar_one()
    assert same_case == 1, (
        'The column `kind` is not case-sensitive in this database, so the tests of this fixture would pass on it '
        'without the library folding anything.'
    )
    return tags


@pytest.fixture
def cased(tags: Table) -> SQLTable:
    """The table `tags` declared: `secret` is searched through a hook that prefixes `enc:`, and `uid` has no column."""
    return SQLTable(
        tags,
        [
            Column('id'),
            Column('kind'),
            Column('wrapped'),
            Column('ref'),
            Column('secret', search_value=lambda text: f'enc:{text}'),
            Column('size'),
            Column('plain', field='kind', fold_case=False),  # the same stored values, compared as sent (PRD-D21)
        ],
    )


@pytest.mark.parametrize(
    ('body', 'expected'),
    [
        (criterion('kind', '=', 'Red'), [1, 4]),  # SPEC-F9.2
        (criterion('kind', '!=', 'Red'), [2, 3, 5]),
        ({'column_search': {'kind': {'multi_values': ['rEd', 'BLUE']}}}, [1, 3, 4]),  # SPEC-F9.3, SPEC-F20.1
        # The database folds both sides: SQLite's lower() leaves `Ä` alone, where Python's would make it `ä`
        (criterion('kind', '=', 'ÄPFEL'), [5]),
        ({'column_search': {'kind': {'multi_values': ['ÄPFEL']}}}, [5]),
    ],
)
def test_an_exact_match_on_a_string_column_ignores_case(
    session: Session, cased: SQLTable, body: dict[str, Any], expected: list[int]
):
    """PRD-F9, also under a case-sensitive collation (SPEC-F9.5). A categorical filter is the same list as
    `multi_values` once the request is read."""
    assert ids(cased.fetch_sync(request(*CASED, **body), session)) == expected


@pytest.mark.parametrize(
    ('typed', 'value', 'expected'), [(String, 'rEd', [1, 4]), (None, 'rEd', []), (None, 'RED', [1, 4])]
)
def test_an_exact_match_on_an_expression_ignores_case_once_it_has_a_string_type(
    session: Session, tags: Table, typed: type[String] | None, value: str, expected: list[int]
):
    """PRD-F9 with PRD-D10 (SPEC-F9.12): `upper(kind)` is `RED` for rows 1 and 4. Without a type the library cannot
    know the expression is text, and compares it as sent."""
    shouted = select(tags.c.id, literal_column('upper(kind)', typed).label('up')).subquery()
    table = SQLTable(shouted, [Column('id'), Column('up')])
    assert ids(table.fetch_sync(request('id', 'up', **criterion('up', '=', value)), session)) == expected


@pytest.mark.parametrize(
    ('body', 'expected'),
    [
        # An exact match is the plain comparison, which sends the value through the column's own type
        (criterion('ref', '=', ref(1).upper()), [1]),
        (criterion('ref', '!=', ref(1)), [2, 3, 4, 5]),
        ({'column_search': {'ref': {'multi_values': [ref(1), ref(4)]}}}, [1, 4]),
        # A search looks at the stored text, and its pattern is no value for the type to convert
        (criterion('ref', 'contains', '2F96'), [2]),
        ({'search': {'value': 'reddish'}}, [2]),  # every searchable column takes part, `ref` and `size` too
        ({'search': {'value': 'SMA'}}, [1, 4]),  # the enum column, searched as text
    ],
)
def test_a_column_with_a_type_of_its_own_is_compared_as_its_type_compares(
    session: Session, cased: SQLTable, body: dict[str, Any], expected: list[int]
):
    """PRD-F9: the library folds only a column whose SQL type is a string type. A `TypeDecorator` that converts
    values keeps its own comparison, and a search on it or on an `Enum` reads the stored text."""
    assert ids(cased.fetch_sync(request(*CASED, **body), session)) == expected


@pytest.mark.parametrize(
    'body', [criterion('secret', '=', 'alpha'), {'column_search': {'secret': {'multi_values': ['alpha']}}}]
)
def test_an_exact_match_on_a_hooked_column_adds_no_folding(session: Session, cased: SQLTable, body: dict[str, Any]):
    """PRD-F9, PRD-D15, PRD-D18: the stored `enc:Alpha` is not what `alpha` transforms to, and the column's own
    collation, case-sensitive here, is all that compares them."""
    assert ids(cased.fetch_sync(request(*CASED, **body), session)) == []


@pytest.mark.parametrize(
    ('body', 'expected'),
    [
        (criterion('plain', '=', 'Red'), []),  # with the fold: rows 1 and 4
        (criterion('plain', '=', 'red'), [1]),
        ({'column_search': {'plain': {'multi_values': ['RED']}}}, [4]),  # with the fold: rows 1 and 4
    ],
)
def test_an_exact_match_on_a_column_declared_without_the_fold_is_compared_as_sent(
    session: Session, cased: SQLTable, body: dict[str, Any], expected: list[int]
):
    """SPEC-D21.1: a case-sensitive collation tells `Red`, `red` and `RED` apart."""
    assert ids(cased.fetch_sync(request(*CASED, **body), session)) == expected


@pytest.mark.parametrize(('text', 'expected'), [('alpha', []), ('Alpha', [1])])
def test_a_column_search_on_a_hooked_column_compares_exactly(
    session: Session, cased: SQLTable, text: str, expected: list[int]
):
    """SPEC-F9.8: the library adds no folding on a hooked column, so the collation, case-sensitive here, compares
    `enc:alpha` with the stored `enc:Alpha`."""
    params = request(*CASED, column_search={'secret': {'value': text}})
    assert ids(cased.fetch_sync(params, session)) == expected


@pytest.mark.parametrize(
    ('text', 'expected'),
    [
        ('Alpha', [1]),
        ('  Alpha  ', [1]),  # trimmed before the hook
        ('alpha', []),  # the collation is case-sensitive here, and a hooked column adds no folding
        ('Alph', []),  # the whole value, not a part of it
    ],
)
def test_the_global_search_on_a_hooked_column_compares_exactly(
    session: Session, cased: SQLTable, text: str, expected: list[int]
):
    """SPEC-D12.1, SPEC-D12.3, PRD-F9, PRD-D21: the stored `enc:Alpha` is found by the whole text only, on every
    database; the other searchable columns hold none of these words."""
    assert ids(cased.fetch_sync(request(*CASED, search={'value': text}), session)) == expected


def test_an_exact_match_on_an_enum_column_ignores_case(session: Session, cased: SQLTable):
    """PostgreSQL stores an `Enum` as a type of its own, which has no `lower()`, and MySQL as an `ENUM`; the column
    is cast to text first on every database."""
    params = request(*CASED, column_search={'size': {'multi_values': ['small']}})
    assert ids(cased.fetch_sync(params, session)) == [1, 4]


def with_blank_rows(session: Session, tags: Table) -> Table:
    """The `tags` table with two more rows: row 6 holds `''` in `kind` and `wrapped`, row 7 NULL; `ref`, `size`
    and `uid` are NULL in both."""
    blank, absent = dict.fromkeys(('kind', 'wrapped', 'nested'), ''), dict.fromkeys(('kind', 'wrapped', 'nested'))
    session.execute(tags.insert(), [{'id': 6, **blank}, {'id': 7, **absent}])
    return tags


@pytest.mark.parametrize(
    ('column', 'expected'),
    [
        ('wrapped', [6, 7]),  # a `TypeDecorator` over a string type stores text
        ('nested', [6, 7]),  # and so does one over that
        ('ref', [6, 7]),  # `''` is compared with what is stored: the type `Guid` itself refuses to convert it
        # An enum without `''` among its values: PostgreSQL refuses to compare a native enum with it. Only the
        # `postgresql` leg proves this row: the other databases answer the comparison, with the same rows
        ('size', [3, 6, 7]),
        ('uid', [6, 7]),  # a type that stores no text is never compared with `''`
    ],
)
def test_empty_is_the_empty_string_too_where_the_column_stores_text(
    session: Session, tags: Table, column: str, expected: list[int]
):
    """SPEC-F26.3: what the column stores decides, seen through a `TypeDecorator`."""
    with_blank_rows(session, tags)
    stored = SQLTable(
        tags,
        [
            Column('id'),
            Column('wrapped'),
            Column('nested'),
            Column('ref'),
            Column('size'),
            Column('uid'),
        ],
    )
    assert ids(stored.fetch_sync(request('id', column, **criterion(column, 'null')), session)) == expected


@pytest.mark.parametrize('column', ['ref', 'uid'])
def test_an_empty_entry_on_a_column_with_a_type_of_its_own_is_never_sent_as_a_value(
    session: Session, tags: Table, column: str
):
    """SPEC-F26.4: both types refuse to convert `''`, so as a value of the list it failed the query."""
    with_blank_rows(session, tags)
    typed = SQLTable(tags, [Column('id'), Column('ref'), Column('uid')])
    params = request('id', column, column_search={column: {'multi_values': ['']}})
    assert ids(typed.fetch_sync(params, session)) == [6, 7]


def exact(column: str, kind: str, values: list[str]) -> dict[str, Any]:
    """An exact match on ``column`` of each kind a request sends: a SearchBuilder condition, a `multi_values` list or a
    SearchPanes selection."""
    if kind == 'multi_values':
        return {'column_search': {column: {'multi_values': values}}}
    if kind == 'searchPanes':
        return {'searchPanes': {column: values}}
    return criterion(column, kind, *values)


@pytest.mark.parametrize('column', ['uid', 'uid_text'])
@pytest.mark.parametrize(
    ('match', 'expected'),
    [
        (('=', [ref(1)]), [1]),
        (('=', [ref(1).upper()]), [1]),  # a UUID, not its text: any case and any spelling Python's `uuid` reads
        (('=', [ref(1).replace('-', '')]), [1]),
        (('!=', [ref(1)]), [2, 3, 4, 5]),
        (('multi_values', [ref(1), ref(4).upper()]), [1, 4]),
        (('searchPanes', [ref(2)]), [2]),
    ],
)
def test_an_exact_match_on_a_uuid_column_compares_uuids(
    session: Session, tags: Table, column: str, match: tuple[str, list[str]], expected: list[int]
):
    """#517, PRD-F9: a `Uuid` column compares as its type compares, so the value reaches the type as the UUID it
    stands for. Breaks when it reaches it as sent: where the type stores 32 hex digits (SQLite, MySQL) `uid` fails
    the query, and `uid_text` finds no row for a value whose case or dashes differ from the stored text."""
    table = SQLTable(tags, [Column('id'), Column(column)])
    assert ids(table.fetch_sync(request('id', column, **exact(column, *match)), session)) == expected


@pytest.mark.parametrize('column', ['uid', 'uid_text'])
@pytest.mark.parametrize(
    ('match', 'needs'),
    [
        (('=', ['1f96']), 'needs a UUID'),
        (('!=', [f'{ref(1)}0']), 'needs a UUID'),
        (('multi_values', [ref(1), 'red']), 'must be a UUID'),
    ],
)
def test_a_value_that_is_no_uuid_on_a_uuid_column_is_refused_naming_the_fix(
    session: Session, tags: Table, column: str, match: tuple[str, list[str]], needs: str
):
    """#517, PRD-E3 step 4: no row holds such a value, and PostgreSQL's and SQL Server's own UUID types fail the query
    on it. Breaks when the value is sent: the app gets an exception instead of the code."""
    table = SQLTable(tags, [Column('id'), Column(column)])
    message = refused(table.fetch_sync(request('id', column, **exact(column, *match)), session))
    assert f'"{column}"' in message
    assert needs in message


@pytest.mark.parametrize(('column', 'expected'), [('text', [6, 7]), ('day', [7])])
def test_empty_on_an_expression_without_a_type_follows_its_declaration(
    session: Session, tags: Table, column: str, expected: list[int]
):
    """SPEC-F26.3: the library cannot know what such an expression stores. Declared a string (the default) it is
    compared with `''`; declared a date it is not, as a date expression would refuse the comparison. Oracle stores
    row 6's `''` as NULL, so there both find it."""
    with_blank_rows(session, tags)
    untyped = select(tags.c.id, literal_column('wrapped').label('text')).subquery()
    declared = SQLTable(untyped, [Column('id'), Column('text'), Column('day', field='text', type='date')])
    if session.get_bind().dialect.name == 'oracle':
        expected = [6, 7]
    assert ids(declared.fetch_sync(request('id', column, **criterion(column, 'null')), session)) == expected


@pytest.mark.parametrize(
    ('expression', 'empty', 'present'),
    [
        pytest.param(lambda email: func.nullif(email, 'NULL'), [2, 3, 6], [1, 4, 5, 7], id='nullif'),
        pytest.param(
            lambda email: case((email.in_(['NULL', '-']), None), else_=email), [2, 3, 6, 7], [1, 4, 5], id='case'
        ),
    ],
)
def test_a_text_that_stands_for_a_missing_value_is_empty_when_the_source_turns_it_into_null(
    session: Session, expression: Callable[[Any], Any], empty: list[int], present: list[int]
):
    """SPEC-F26.5: the recipe of docs/rules.md. A load wrote `NULL` (row 6) and `-` (row 7) for what is missing; the
    column is declared over `NULLIF` or a `CASE` that turns the sentinel into NULL, so the cell, `null` and `!null`, an
    empty list entry and the order all agree. A plain column keeps the sentinel a value: `null` does not find it. Breaks
    if the library stopped reading an expression column's NULLs as empty, or treated a stored sentinel as empty by
    default."""
    session.execute(
        people.insert(),
        [
            {'id': 6, 'name': 'Eve', 'team': 'red', 'secret': 's6', 'email_address': 'NULL'},
            {'id': 7, 'name': 'Fay', 'team': 'red', 'secret': 's7', 'email_address': '-'},
        ],
    )
    source = select(people.c.id, expression(people.c.email_address).label('email')).subquery()
    cleaned = SQLTable(source, [Column('id'), Column('email')])
    columns = ('id', 'email')

    def found(**body: Any) -> list[Any]:
        return sorted(ids(cleaned.fetch_sync(request(*columns, **body), session)))

    assert found(**criterion('email', 'null')) == empty
    assert found(**criterion('email', '!null')) == present
    assert found(column_search={'email': {'multi_values': ['']}}) == empty
    shown = {row['id']: row['email'] for row in cleaned.fetch_sync(request(*columns), session).data}
    assert shown[6] is None  # the cell shows what the filter finds
    assert (shown[7] is None) == (7 in empty)
    ordered = ids(cleaned.fetch_sync(request(*columns, order=[{'column': 1, 'dir': 'asc'}]), session))
    assert sorted(ordered[: len(empty)]) == empty  # the rows that are empty come first, as NULLs do
    plain = SQLTable(people, [Column('id'), Column('email', field='email_address')])
    kept = ids(plain.fetch_sync(request(*columns, **criterion('email', 'null')), session))
    assert sorted(kept) == [2, 3]  # the sentinels are values on the plain column


def test_empty_on_an_enum_is_the_empty_string_only_when_that_is_one_of_its_values(session: Session):
    """SPEC-F26.3: an enum that names `''` as a value can hold it, so there it is empty."""
    levels = Table(
        'dtb_test_tags',
        MetaData(),
        SQLColumn('id', Integer, primary_key=True, autoincrement=False),
        SQLColumn('level', Enum('', 'high', name='dtb_test_level'), nullable=True),
    )
    levels.create(session.connection())
    session.execute(levels.insert(), [{'id': 1, 'level': 'high'}, {'id': 2, 'level': ''}, {'id': 3, 'level': None}])
    levelled = SQLTable(levels, [Column('id'), Column('level')])
    assert ids(levelled.fetch_sync(request('id', 'level', **criterion('level', 'null')), session)) == [2, 3]


# -- SearchBuilder ---


@pytest.mark.parametrize(
    ('column', 'condition', 'values', 'expected'),
    [
        ('name', '=', ['Bob'], [2]),
        ('name', '!=', ['Bob'], [1, 3, 4, 5]),
        ('name', 'contains', ['NN'], [1, 3]),
        ('name', '!contains', ['nn'], [2, 4, 5]),
        ('name', 'starts', ['an'], [1, 3]),
        ('name', 'ends', ['%'], [3]),
        ('email', 'null', [], [2, 3]),  # NULL and the empty string
        ('email', '!null', [], [1, 4, 5]),
        ('age', '=', ['31'], [1, 4]),
        ('age', '>', ['31'], [2, 5]),
        ('age', '<', ['45'], [1, 4]),
        ('age', '<=', ['31.0'], [1, 4]),
        ('age', 'between', ['40', '60'], [2, 5]),
        ('age', '!between', ['40', '60'], [1, 3, 4]),  # row 3 has no age (PRD-F37)
        ('age', 'null', [], [3]),
        ('born', '!null', [], [1, 2, 4, 5]),  # a date's emptiness is no span of days
        ('born', '=', ['1980-07-15'], [2]),
        ('born', '<', ['1980-07-15'], [5]),
        ('born', '<=', ['1980-07-15'], [2, 5]),
        ('born', '>', ['1980-07-15'], [1, 4]),
        ('born', '>=', ['1980-07-15'], [1, 2, 4]),
        ('born', 'between', ['1980-01-01', '1994-03-01'], [1, 2]),
        ('born', 'contains', ['1980'], [2]),
        ('born', 'contains', ['2001-12'], [4]),
        ('born', 'contains', ['1980-07-15'], [2]),  # a full day is a span of one day
        ('born', 'contains', ['1980-07-14'], []),  # SPEC-F22.1: and of no more, so the day before Bob's holds nobody
        # SPEC-F25.3: the spellings of a number beside plain digits: a sign, a point at the end, a point first and an
        # exponent
        ('age', '=', ['+31'], [1, 4]),
        ('age', '=', ['31.'], [1, 4]),
        ('age', '=', ['.31E+2'], [1, 4]),
        ('age', '=', [' 31 '], [1, 4]),  # white space around a value is ignored, here and for the dates below
        ('born', 'contains', [' 1980 '], [2]),
        # SPEC-F21.9: a time of day after the day is ignored: after a space, with seconds and a fraction, as
        # SearchBuilder sends it for a formatted column; after a `T`, without seconds
        ('born', '=', ['1980-07-15 10:00:00.250'], [2]),
        ('born', '=', ['1980-07-15T23:59'], [2]),
        ('born', 'contains', ['1980-07-15 10:00:00'], [2]),  # SPEC-F22.5: `contains` reads a day as `=` does
        ('seen', '=', ['2026-07-15'], [1]),  # a datetime column compares by day
        ('seen', '>', ['2026-07-15'], [2]),
        ('seen', '>=', ['2026-07-15'], [1, 2]),
        ('seen', 'between', ['2026-07-14', '2026-07-15'], [1, 5]),
        # PRD-F37 (SPEC-F37.1): NULL passes every negative condition, where SQL's NOT drops it. `email` is NULL in
        # row 2 and `''` in row 3. "Not empty" above is the one negation it does not pass
        ('email', '!=', ['ann@example.org'], [2, 3, 4, 5]),
        ('email', '!ends', ['org'], [2, 3]),
        ('email', '!contains', ['example'], [2, 3]),
        ('age', '!=', ['31'], [2, 3, 5]),  # SPEC-F37.2: row 3 has no age
    ],
)
def test_searchbuilder_conditions(
    session: Session, column: str, condition: str, values: list[str], expected: list[int]
):
    """SPEC-F21.1 (the six conditions on the date column `born`), SPEC-F21.4 (`seen` is a naive datetime, compared by
    day), SPEC-F26.1 (`null` on `email` finds NULL and the empty text, `!null` the rest), SPEC-F27.6 (a strict `<`,
    `between` and `!between` on a number, where row 3 has no age)."""
    assert ids(table.fetch_sync(request(*ALL, **criterion(column, condition, *values)), session)) == expected


@pytest.mark.parametrize(
    ('column', 'condition', 'values', 'expected'),
    [
        ('age', 'between', ['45', '9'], [1, 2, 4]),  # as text `45` comes first, as a number last
        ('age', '!between', ['45', '9'], [3, 5]),  # row 3 has no age, which passes (PRD-F37)
        ('born', 'between', ['1994-03-01', '1980-07-15'], [1, 2]),  # both ends are whole days, the later one too
    ],
)
def test_the_two_values_of_between_are_a_range_in_either_order(
    session: Session, column: str, condition: str, values: list[str], expected: list[int]
):
    """SPEC-F27.9: catches reversed bounds being read as an empty range, which gave `between` no row and `!between`
    every row, and bounds ordered by their text rather than their number or day."""
    assert ids(table.fetch_sync(request(*ALL, **criterion(column, condition, *values)), session)) == expected


@pytest.mark.parametrize(
    ('condition', 'value', 'expected'),
    [
        ('=', 'AT&amp;T', [6]),  # SearchBuilder 2 writes `&` as `&amp;`
        ('contains', '&quot;Q&quot; &lt;R&gt;', [8]),
        ('=', 'a&amp;lt;b', [7]),  # one pass: the text `a&lt;b`, not `a<b`
        ('=', 'AT&T', [6]),  # SearchBuilder 1 turns the four back into characters itself
        ('=', '&quot;' * 45, [9]),  # 270 code points as sent, 45 once read: PRD-F14 measures the read value
        ('=', 'it&#39;s &copy; &amp', [10]),  # only the four, each with its `;`: not HTML's whole set
    ],
)
def test_a_searchbuilder_value_is_read_after_its_html_escapes(
    session: Session, condition: str, value: str, expected: list[int]
):
    """SPEC-F27.10: catches a SearchBuilder 2 value read as sent, so that `= AT&T` from DataTables 3 found no row, and a
    decoding run twice or measured before it is read."""
    names = {6: 'AT&T', 7: 'a&lt;b', 8: 'say "Q" <R>', 9: '"' * 45, 10: 'it&#39;s &copy; &amp'}
    session.execute(people.insert(), [{'id': key, 'name': name, 'secret': f's{key}'} for key, name in names.items()])
    assert ids(table.fetch_sync(request(*ALL, **criterion('name', condition, value)), session)) == expected


def test_the_second_value_of_a_searchbuilder_range_is_read_after_its_html_escapes_too(session: Session):
    """SPEC-F27.10: catches only the first value being read back. 60 `&amp;` are 300 code points as sent, which
    PRD-F14 refuses as too long, and 60 once read, which is no number."""
    params = request(*ALL, **criterion('age', 'between', '9', '&amp;' * 60))
    refused(table.fetch_sync(params, session), 'invalid_number')


@pytest.mark.parametrize(
    'flags',
    [columncontrol('name', 'equal', 'AT&amp;T'), columncontrol('name', 'starts', 'AT&amp;'), {}],
)
def test_only_searchbuilder_values_have_their_html_escapes_read_back(session: Session, flags: dict[str, Any]):
    """SPEC-F27.10: catches the read-back reaching a ColumnControl search or a column search, which send the text as
    typed: each finds the row holding `AT&amp;T` as text, not the one holding `AT&T`."""
    session.execute(
        people.insert(), [{'id': 6, 'name': 'AT&T', 'secret': 's6'}, {'id': 7, 'name': 'AT&amp;T', 'secret': 's7'}]
    )
    column_search = {} if flags else {'name': {'value': 'AT&amp;T'}}
    assert ids(table.fetch_sync(request(*ALL, flags=flags, column_search=column_search), session)) == [7]


#: `seen_tz` holds 23:59 UTC on the 15th (row 1), 00:00 UTC on the 16th (row 2), nothing (row 3), noon on 2025-01-01
#: (row 4) and 20:00 on the 14th (row 5): the instants of rows 1 and 2 are a minute apart, their UTC days are not
AWARE_CASES = [
    ('=', ['2026-07-15'], [1]),
    ('>', ['2026-07-15'], [2]),
    ('<', ['2026-07-15'], [4, 5]),
    ('>=', ['2026-07-16'], [2]),
    ('>=', ['2026-07-15'], [1, 2]),
    ('<=', ['2026-07-15'], [1, 4, 5]),
    ('between', ['2026-07-15', '2026-07-15'], [1]),  # both ends are whole days
    ('between', ['2026-07-14', '2026-07-15'], [1, 5]),
    ('!between', ['2026-07-15', '2026-07-15'], [2, 3, 4, 5]),  # row 3 has no value, which passes (PRD-F37)
    ('contains', ['2026-07-16'], [2]),  # a span of a UTC day, and of a UTC month
    ('contains', ['2026-07'], [1, 2, 5]),
]


@pytest.mark.parametrize(('condition', 'values', 'expected'), AWARE_CASES)
def test_a_timezone_aware_column_compares_by_utc_day(
    session: Session, condition: str, values: list[str], expected: list[int]
):
    """SPEC-F21.2, SPEC-F21.3, SPEC-F21.11, SPEC-F22.3: every condition compares the UTC day. The day bounds are UTC
    midnights. Every container job runs Python in a zone far from UTC (TZ, America/Adak, UTC-10/-9), which catches a
    bound built from local time; the guard fails a job that forgot it. The PostgreSQL jobs also catch naive bounds
    through their session zone (PGTZ, UTC+14), which reads a naive bound as local to it. SQL Server and MySQL cannot
    tell a naive bound from a UTC one, so there the test shows the column works and that no bound is local. A
    developer machine whose local zone is not UTC catches local-time bounds on SQLite too."""
    if os.environ.get('DTB_SQL_URL'):  # a container job; SQLite and local runs are not held to a zone
        assert datetime.now().astimezone().utcoffset(), (
            'Set TZ to a zone far from UTC, or local-time bounds go unchecked.'
        )
    if session.get_bind().dialect.name == 'postgresql':
        zone = session.execute(select(func.current_setting('TimeZone'))).scalar()
        assert zone not in ('UTC', 'Etc/UTC'), 'Set PGTZ to a zone far from UTC, or this test checks nothing.'
    aware = SQLTable(people, [Column('id'), Column('seen_tz')])
    assert ids(aware.fetch_sync(request('id', 'seen_tz', **criterion('seen_tz', condition, *values)), session)) == (
        expected
    )


@pytest.mark.parametrize(('condition', 'values', 'expected'), AWARE_CASES)
async def test_a_timezone_aware_column_compares_by_utc_day_through_the_async_fetch(
    async_session: AsyncSession, condition: str, values: list[str], expected: list[int]
):
    """SPEC-F21.3, SPEC-F21.11 through the async driver. asyncpg ignores PGTZ, so its session was UTC beside the sync one in
    UTC+14, and the one case that tells a naive bound from a UTC one went unchecked on that leg: the zone is asserted
    here as it is there, and the conftest asks asyncpg for it."""
    if async_session.get_bind().dialect.name == 'postgresql':
        zone = (await async_session.execute(select(func.current_setting('TimeZone')))).scalar()
        assert zone not in ('UTC', 'Etc/UTC'), 'The async session is in UTC, so this test checks nothing.'
    aware = SQLTable(people, [Column('id'), Column('seen_tz')])
    response = await aware.fetch(request('id', 'seen_tz', **criterion('seen_tz', condition, *values)), async_session)
    assert ids(response) == expected


def test_a_mysql_timestamp_is_read_through_the_session_time_zone(session: Session):
    """SPEC-F21.12 (PRD-F21): a TIMESTAMP is stored as UTC and read back in the session's `time_zone`, and the library
    adds no conversion, so `=` finds it by the day of that zone. 23:30 UTC on the 15th, written in a UTC session, is
    01:30 on the 16th in a session at +02:00, which the 16th finds and the 15th does not; back in UTC the 15th finds
    it. A free-text search reads the day text in the same zone (SPEC-F23.2), which catches a day text that leaves the
    session's zone. The zone is set on this session's own connection and restored."""
    dialect = session.get_bind().dialect.name
    if dialect not in ('mysql', 'mariadb'):
        pytest.skip('SPEC-F21.12 is about a MySQL or MariaDB TIMESTAMP, which no other engine has')
    stamps = Table(
        'dtb_test_stamps', MetaData(), SQLColumn('id', Integer, primary_key=True), SQLColumn('at', mysql.TIMESTAMP)
    )
    stamps.create(session.connection())
    original = session.execute(text('SELECT @@session.time_zone')).scalar_one()
    try:
        session.execute(text("SET time_zone = '+00:00'"))
        session.execute(stamps.insert(), [{'id': 1, 'at': datetime(2026, 7, 15, 23, 30)}])
        table = SQLTable(stamps, [Column('id'), Column('at')])

        def found(day: str) -> list[Any]:
            return ids(table.fetch_sync(request('id', 'at', **criterion('at', '=', day)), session))

        def searched(day: str) -> list[Any]:  # the day text of a free-text search (SPEC-F23.2)
            return ids(table.fetch_sync(request('id', 'at', column_search={'at': {'value': day}}), session))

        session.execute(text("SET time_zone = '+02:00'"))
        assert (found('2026-07-16'), found('2026-07-15')) == ([1], [])
        assert (searched('2026-07-16'), searched('07-15')) == ([1], [])
        session.execute(text("SET time_zone = '+00:00'"))
        assert (found('2026-07-15'), found('2026-07-16')) == ([1], [])
        assert (searched('2026-07-15'), searched('07-16')) == ([1], [])
    finally:
        session.execute(text('SET time_zone = :zone'), {'zone': original})


def test_an_aware_value_written_with_an_offset_is_read_without_it_on_sqlite(session: Session):
    """SPEC-F21.8: SQLite stores the text it is given, so 01:00 at +02:00 on the 16th, which is 23:00 UTC on the 15th,
    reads as 01:00 UTC on the 16th (PRD-F21: the app must write UTC there). Row 2 is 00:00 UTC on the 16th."""
    if session.get_bind().dialect.name != 'sqlite':
        pytest.skip('SPEC-F21.8 is about SQLite, which stores the offset as text and reads it back as written')
    session.execute(
        text(
            'INSERT INTO dtb_test_people (id, name, team, secret, seen_tz) '
            "VALUES (6, 'Eve', 'red', 's6', '2026-07-16 01:00:00+02:00')"
        )
    )
    aware = SQLTable(people, [Column('id'), Column('seen_tz')])
    on_the_16th = request('id', 'seen_tz', **criterion('seen_tz', '=', '2026-07-16'))
    on_the_15th = request('id', 'seen_tz', **criterion('seen_tz', '=', '2026-07-15'))
    assert ids(aware.fetch_sync(on_the_16th, session)) == [2, 6]
    assert ids(aware.fetch_sync(on_the_15th, session)) == [1]


def test_the_global_search_finds_a_timezone_aware_column_by_its_utc_day(session: Session):
    """SPEC-F42.1, PostgreSQL's proof: in the job's session zone (UTC+14) the day text of row 1, 23:59 UTC on the
    15th, is the 16th, and row 5's is the 15th. A column search runs the same expression; the test below goes
    through one."""
    aware = SQLTable(people, [Column('id'), Column('seen_tz')])
    assert ids(aware.fetch_sync(request('id', 'seen_tz', search={'value': '2026-07-15'}), session)) == [1]


@pytest.mark.xfail(
    os.environ.get('DTB_SQL_DIALECT') == 'duckdb',
    strict=True,
    raises=ProgrammingError,
    reason='duckdb-engine cannot reflect a table under SQLAlchemy 2.1: it reads pg_catalog.pg_collation (#440)',
)
def test_a_column_search_finds_a_value_stored_at_another_offset_by_its_utc_day(session: Session):
    """SPEC-F42.2, SQL Server's and Oracle's proof, on the table as the database describes it: 2026-08-01 23:00 at
    -05:00 is 2026-08-02 04:00 UTC, and the day text of a `DATETIMEOFFSET` is the day in the offset it was stored with.
    A reflected `DATETIMEOFFSET` is SQLAlchemy's SQL Server type, which does not say `timezone=True`, so this is also
    the proof that such a column is known to carry a zone.

    The row is added in this test's transaction only. SQLite and MySQL store no offset (PRD-F21), so there it is
    written as its UTC time, as such a column holds it, and the test only shows the search works. On PostgreSQL it
    passes with the session-zone text as well, since UTC+14 puts 04:00 UTC on the same day: PostgreSQL's proof is
    the test above. Oracle's `TIMESTAMP WITH TIME ZONE` keeps the offset too, and this is its proof."""
    stored = datetime(2026, 8, 1, 23, 0, tzinfo=timezone(timedelta(hours=-5)))
    if session.get_bind().dialect.name not in ('postgresql', 'mssql', 'oracle'):
        stored = stored.astimezone(UTC)
    session.execute(people.insert(), {'id': 6, 'name': 'Eve', 'team': 'red', 'secret': 's6', 'seen_tz': stored})
    zones_back_on_oracle(session, '-05:00', from_id=6)
    reflected = Table(people.name, MetaData(), autoload_with=session.connection())
    aware = SQLTable(reflected, [Column('id'), Column('seen_tz')])
    params = request('id', 'seen_tz', column_search={'seen_tz': {'value': '2026-08-02'}})
    assert ids(aware.fetch_sync(params, session)) == [6]


def test_a_zoned_type_the_database_stores_without_its_zone_compares_the_day_it_stores(session: Session):
    """PRD-F21: a `DateTime(timezone=True)` written in UTC is matched by that day on every database, also where it
    stores no offset (SQLite, a MySQL `DATETIME`, and on Oracle a `DATE`). On Oracle a bound given UTC with `FROM_TZ`
    made the `DATE` read in the session's zone (UTC-10 in CI), and 23:59 on the 15th fell on the 16th."""
    stamps = Table(
        'dtb_test_stamps',
        MetaData(),
        SQLColumn('id', Integer, primary_key=True, autoincrement=False),
        SQLColumn('aware', DateTime(timezone=True)),
    )
    stamps.create(session.connection())
    session.execute(stamps.insert(), [{'id': 1, 'aware': datetime(2026, 7, 15, 23, 59, tzinfo=UTC)}])
    shown = SQLTable(stamps, [Column('id'), Column('aware')])
    assert ids(shown.fetch_sync(request('id', 'aware', **criterion('aware', '=', '2026-07-15')), session)) == [1]
    assert ids(shown.fetch_sync(request('id', 'aware', **criterion('aware', '=', '2026-07-16')), session)) == []


def test_the_day_text_of_a_column_without_a_zone_is_the_day_it_stores(session: Session):
    """PRD-F42 changes only a timezone-aware column. PostgreSQL's proof: were a `timestamp` taken to UTC like a
    `timestamptz`, the job's session zone (UTC+14) would render row 1, stored as 23:59 on the 15th, on the 16th,
    and row 5, stored as 20:00 on the 14th, on the 15th."""
    naive = SQLTable(people, [Column('id'), Column('seen')])
    assert ids(naive.fetch_sync(request('id', 'seen', search={'value': '2026-07-15'}), session)) == [1]


@pytest.mark.parametrize(
    ('column', 'search', 'expected'),
    [
        # A column with a time, through the categorical regex: each entry is its day, not the instant of midnight,
        # and on a timezone-aware column the day is bounded by UTC midnights
        ('seen_tz', {'value': '^(2026-07-15|2025-01-01)$', 'regex': True}, [1, 4]),
        # SPEC-F21.7 beside a day on a date column: an entry of only white space is empty, the row without a date,
        # and joins the day, around which white space is ignored as around any value
        ('born', {'multi_values': [' ', ' 1980-07-15 ']}, [2, 3]),
    ],
)
def test_a_list_on_a_date_column_matches_each_entry_as_a_day(
    session: Session, column: str, search: dict[str, Any], expected: list[int]
):
    """SPEC-F21.5, SPEC-F21.7, and SPEC-F21.9's white space: a categorical value or `multi_values` entry is a day
    and matches as `=` does."""
    dated = SQLTable(people, [Column('id'), Column('born'), Column('seen_tz')])
    params = request('id', 'born', 'seen_tz', column_search={column: search})
    assert ids(dated.fetch_sync(params, session)) == expected


def test_a_list_on_a_column_only_declared_a_date_matches_by_day_too(session: Session):
    """SPEC-F21.5 on an expression without a SQL type, declared a date, whose values hold a time: an entry is the
    day `=` matches, not a value the column must equal."""
    source = select(people.c.id, literal_column('seen').label('stamp')).subquery()
    stamped = SQLTable(source, [Column('id'), Column('stamp', type='date')])
    params = request('id', 'stamp', column_search={'stamp': {'multi_values': ['2026-07-15']}})
    assert ids(stamped.fetch_sync(params, session)) == [1]


# -- a boolean column ---
#
# `active` is a SQLAlchemy `Boolean` declared without a type (BOOLEAN, also on SQLite, which stores 1 and 0; BIT on
# SQL Server; TINYINT(1) on MySQL): true for ids 1 and 4, false for 2 and 5, NULL for 3. The spec statements cited
# speak of their own four-row fixture; the rows here are the same cases on this one.

FLAGGED = ('id', 'name', 'active')
flagged = SQLTable(people, [Column('id'), Column('name'), Column('active')])


def library_log(caplog: pytest.LogCaptureFixture) -> str:
    """Everything the library's records hold: message, arguments and extra fields."""
    return ' '.join(repr(vars(record)) for record in caplog.records if record.name.startswith('datatables_backend'))


@pytest.mark.parametrize(
    ('value', 'expected'),
    [
        ('TRUE', [1, 4]),
        ('1', [1, 4]),
        ('false', [2, 5]),
        ('0', [2, 5]),
        (' true ', [1, 4]),  # SPEC-F43.4: surrounding whitespace is ignored, as for numbers and dates
    ],
)
def test_searchbuilder_equality_on_a_boolean_column(session: Session, value: str, expected: list[int]):
    """SPEC-F43.1, SPEC-F43.4, and SPEC-D8.1 for `active`: a `Boolean` column is boolean without being declared so."""
    assert ids(flagged.fetch_sync(request(*FLAGGED, **criterion('active', '=', value)), session)) == expected


@pytest.mark.parametrize(
    ('condition', 'values', 'expected'),
    [
        ('!=', ['true'], [2, 3, 5]),  # NULL is not true (PRD-F37)
        ('null', [], [3]),
        ('!null', [], [1, 2, 4, 5]),
    ],
)
def test_the_other_conditions_a_boolean_column_takes(
    session: Session, condition: str, values: list[str], expected: list[int]
):
    """SPEC-F43.2."""
    assert ids(flagged.fetch_sync(request(*FLAGGED, **criterion('active', condition, *values)), session)) == expected


@pytest.mark.parametrize(
    ('condition', 'values'),
    [
        ('=', ['yes']),  # each of the three is a value some reading of "boolean" would take
        ('=', ['2']),
        ('=', ['t']),
        ('<', ['true']),  # a number's condition
        ('contains', ['true']),  # a string's condition
    ],
)
def test_a_value_or_condition_a_boolean_column_does_not_take_is_refused(
    session: Session, caplog: pytest.LogCaptureFixture, condition: str, values: list[str]
):
    """SPEC-F43.3, and SPEC-D8.1's `<`: answered as `invalid_filter`, never a database error. For the value `yes`,
    neither the reason nor the log record of the refusal holds it."""
    with caplog.at_level(logging.DEBUG, logger='datatables_backend'):
        reason = refused(flagged.fetch_sync(request(*FLAGGED, **criterion('active', condition, *values)), session))
    if values == ['yes']:
        assert 'yes' not in reason
        assert 'yes' not in library_log(caplog)


def test_the_global_search_skips_a_boolean_column(session: Session):
    """SPEC-F44.1: a table whose only searchable column is boolean has no usable column for a global search
    (PRD-F13). Were the column searched, the request would be answered."""
    only = SQLTable(people, [Column('id', searchable=False), Column('active')])
    refused(only.fetch_sync(request('id', 'active', search={'value': 'x'}), session))


def test_a_skipped_boolean_column_logs_nothing(session: Session, caplog: pytest.LogCaptureFixture):
    """SPEC-E13.2 for what is idle or left out by type: the boolean column the global search skips, an idle SearchPanes
    pane and an idle ColumnControl search, which a client sends on every request."""
    idle = {'columnControl': {'search': {'value': '', 'logic': 'contains'}}}
    body = {
        'draw': 1,
        'search': {'value': 'ann'},
        'searchPanes': {'name': []},
        'columns': [{'data': name, **idle} for name in FLAGGED],
    }
    with caplog.at_level(logging.DEBUG, logger='datatables_backend'):
        assert ids(flagged.fetch_sync(parse_request(body), session)) == [1, 3]
    assert library_log(caplog) == ''


@pytest.mark.parametrize(
    ('search', 'expected'),
    [
        ({'value': 'false'}, [2, 5]),  # SPEC-F44.2: the value itself, not text the cell contains
        ({'value': '^(true|0)$', 'regex': True}, [1, 2, 4, 5]),  # SPEC-F44.3
        ({'multi_values': ['TRUE']}, [1, 4]),  # SPEC-F44.3
    ],
)
def test_a_column_search_on_a_boolean_column_matches_its_values_exactly(
    session: Session, search: dict[str, Any], expected: list[int]
):
    """A plain value, a categorical filter and `multi_values` each take the values of SPEC-F43.1."""
    params = request(*FLAGGED)
    params.columns[2].search = params.columns[2].search.model_copy(update=search)
    assert ids(flagged.fetch_sync(params, session)) == expected


EVERY_TYPE = ('id', 'email', 'age', 'born', 'team', 'active')
every_type = SQLTable(
    people,
    [
        Column('id'),
        Column('email', field='email_address'),
        Column('age'),
        Column('born'),
        Column('team'),
        Column('active'),
    ],
)
#: The forms SPEC-F18.1 names: a metacharacter that is no structure of a categorical filter, or an escape PRD-F19's
#: set does not hold
REGEXES = ['^a|b$', 'a.b', 'a*', '(a)', '[ab]', 'a{2}', r'\d', r'\w', r'\n', 'a+', 'a?', '^(a|b)']
#: Every character PRD-F6 counts as a space: U+0020, LF, CR, U+2028 and U+2029
SPACES = ' \n\r' + chr(0x2028) + chr(0x2029)


@pytest.mark.parametrize(
    ('column', 'search', 'expected'),
    [
        # `email` is NULL in row 2 and `''` in row 3. An empty alternative beside a value, a group that holds
        # nothing else, anchors around nothing, and a bar between nothing (PRD-F17)
        ('email', {'value': r'^(|ann@example\.org)$', 'regex': True}, [1, 2, 3]),
        ('email', {'value': '^()$', 'regex': True}, [2, 3]),
        ('email', {'value': '^$', 'regex': True}, [2, 3]),
        ('email', {'value': '|', 'regex': True}, [2, 3]),
        ('email', {'value': r'ann@example\.org|', 'regex': True}, [1, 2, 3]),  # at the end, unanchored
        ('email', {'value': r'^(ann@example\.org||cy@example\.org)$', 'regex': True}, [1, 2, 3, 4]),
        ('email', {'multi_values': ['', 'ann@example.org']}, [1, 2, 3]),  # SPEC-F20.2
        ('team', {'value': '^(|red)$', 'regex': True}, [1, 3]),  # SPEC-F17.2: no row holds an empty `team`
        ('age', {'multi_values': [' ', '31']}, [1, 3, 4]),  # white space holds nothing either (PRD-F33)
        ('active', {'multi_values': [' ', '1']}, [1, 3, 4]),  # SPEC-F44.3, SPEC-F44.4
    ],
)
def test_an_empty_alternative_or_entry_matches_the_rows_without_a_value(
    session: Session, column: str, search: dict[str, Any], expected: list[int]
):
    """SPEC-F17.1 (the first case, a NULL, an empty text and a value), SPEC-F17.2, SPEC-F17.3 (`^()$`), SPEC-F17.4,
    SPEC-F20.2, SPEC-F33.5, SPEC-F44.4: on a column of any type. The date column's row is in
    test_a_list_on_a_date_column_matches_each_entry_as_a_day."""
    params = request(*EVERY_TYPE, column_search={column: search})
    assert ids(every_type.fetch_sync(params, session)) == expected


def test_white_space_is_a_value_on_a_string_column(session: Session):
    """SPEC-F20.4: an exact value is never rewritten, so an entry of one space is that value, not an empty
    entry, which would find row 2's NULL too. No row holds a space. SQL Server compares strings without their
    trailing spaces (MEASURED on the `sqlserver` leg, run 45044380547), so there the space equals the `''` of
    row 3. So does MariaDB's default collation `utf8mb4_uca1400_ai_ci`, which is PAD SPACE (MEASURED 2026-11-24 on
    12.3.3: `information_schema.COLLATIONS` says `uca1400_ai_ci` is `PAD SPACE`, `uca1400_nopad_ai_ci` `NO PAD`),
    unlike MySQL's `utf8mb4_0900_ai_ci`, which is NO PAD."""
    params = request(*EVERY_TYPE, column_search={'email': {'multi_values': [' ']}})
    found = [3] if session.get_bind().dialect.name in ('mssql', 'mariadb') else []
    assert ids(every_type.fetch_sync(params, session)) == found


@pytest.mark.parametrize(
    'pattern',
    [*REGEXES, '^red|blue$', r'r\ed', '^red', 'red$', '^(red|blue$', 'red\\', r'^red\$', r'^(red|blue\)$'],
)
def test_a_regex_that_is_no_categorical_filter_is_refused(session: Session, pattern: str):
    """SPEC-F18.1: each form the statement names, and more: anchors without the group anchor each value at one end
    only, a backslash escapes only the characters of PRD-F19 (`\\e` is no `e`), an anchor at one end alone or a group
    left open is no form of PRD-F16, and a backslash left at the end escapes nothing. Some of these, read as values,
    would find rows."""
    params = request(*EVERY_TYPE, column_search={'team': {'value': pattern, 'regex': True}})
    refused(every_type.fetch_sync(params, session))


def test_a_long_regex_that_is_no_categorical_filter_is_refused_as_a_regex(session: Session):
    """SPEC-F14.6: PRD-F14 measures a categorical alternative after unescaping, not the raw pattern; a long
    non-categorical regex measured as raw text answers `value_too_long` instead. PRD-F15 has no such clause: a
    control character in a regex column search stops being found if the regex is refused first as a form."""
    params = request(*EVERY_TYPE, column_search={'team': {'value': 'a.' + 'x' * 256, 'regex': True}})
    refused(every_type.fetch_sync(params, session))
    params = request(*EVERY_TYPE, column_search={'team': {'value': 'a.\x01', 'regex': True}})
    refused(every_type.fetch_sync(params, session), 'invalid_character')


@pytest.mark.parametrize('pattern', [r'^C:\\$', r'^(C:\\)$', r'C:\\'])
def test_a_value_that_ends_in_an_escaped_backslash_is_read_in_every_form(session: Session, pattern: str):
    r"""SPEC-F19.2: row 6 holds `C:\`. In the form `^v$` the `$` after `C:\\` is the anchor, not an escaped `$`;
    taken for one, the filter was refused as a regex."""
    session.execute(people.insert(), [{'id': 6, 'name': 'Eve', 'team': 'C:\\', 'secret': 's6'}])
    params = request(*EVERY_TYPE, column_search={'team': {'value': pattern, 'regex': True}})
    assert ids(every_type.fetch_sync(params, session)) == [6]


@pytest.mark.parametrize('value', ['red', '^(red)$'])
def test_a_regex_global_search_with_a_word_is_refused(session: Session, value: str):
    """SPEC-F18.2: the categorical forms are column searches only, so any regex in the global search is "any other"."""
    refused(every_type.fetch_sync(request(*EVERY_TYPE, search={'value': value, 'regex': True}), session))


@pytest.mark.parametrize('value', ['', '   ', '"'])
def test_a_regex_global_search_with_no_word_is_idle(session: Session, value: str):
    """SPEC-F18.3: PRD-F6 reduces these to nothing, so the flag has nothing to refuse and every row is answered."""
    params = request(*EVERY_TYPE, search={'value': value, 'regex': True})
    assert ids(every_type.fetch_sync(params, session)) == [1, 2, 3, 4, 5]


@pytest.mark.parametrize(
    ('value', 'expected'),
    [
        ('red', [1, 4]),  # SPEC-F16.1: an exact match, in any case (PRD-F9); not row 2, `reddish`
        ('red|blue', [1, 3, 4]),  # SPEC-F16.2
        ('^red$', [1, 4]),
        ('^(red|blue)$', [1, 3, 4]),
    ],
)
def test_a_categorical_filter_matches_whole_values(session: Session, cased: SQLTable, value: str, expected: list[int]):
    """SPEC-F16.1, SPEC-F16.2: the four forms of PRD-F16 are one IN list, never a substring."""
    params = request(*CASED, column_search={'kind': {'value': value, 'regex': True}})
    assert ids(cased.fetch_sync(params, session)) == expected


@pytest.mark.parametrize('pattern', [r'^(a-b/c)$', r'^(a\-b\/c)$'])
def test_a_hyphen_and_a_slash_are_read_escaped_or_not(session: Session, pattern: str):
    """SPEC-F16.3: PRD-F16 accepts `-` and `/` either way."""
    session.execute(people.insert(), [{'id': 6, 'name': 'Eve', 'team': 'a-b/c', 'secret': 's6'}])
    params = request(*EVERY_TYPE, column_search={'team': {'value': pattern, 'regex': True}})
    assert ids(every_type.fetch_sync(params, session)) == [6]


@pytest.mark.parametrize('search', [{'value': '', 'regex': True}, {'value': '', 'multi_values': []}])
def test_an_empty_categorical_filter_or_list_is_idle(session: Session, search: dict[str, Any]):
    """SPEC-F16.4, SPEC-F20.3: no value, so no filter, with or without the flag and the empty list. An idle search is
    not counted either: 65 columns that hold one are answered (PRD-F38 counts the searches that hold a value)."""
    params = request(*EVERY_TYPE, column_search={'team': search})
    assert ids(every_type.fetch_sync(params, session)) == [1, 2, 3, 4, 5]
    many = request(*(('team',) * 65), column_search={'team': search})
    assert ids(every_type.fetch_sync(many, session)) == [1, 2, 3, 4, 5]


def test_every_character_of_the_escape_set_matches_itself_escaped(session: Session):
    """SPEC-F19.1: the whole set of PRD-F19 in one value, which no other row holds."""
    whole_set = '/.*+?|()[]{}\\$^-'
    session.execute(people.insert(), [{'id': 6, 'name': 'Eve', 'team': whole_set, 'secret': 's6'}])
    escaped = ''.join('\\' + character for character in whole_set)
    params = request(*EVERY_TYPE, column_search={'team': {'value': f'^({escaped})$', 'regex': True}})
    assert ids(every_type.fetch_sync(params, session)) == [6]


@pytest.mark.parametrize(
    ('condition', 'value', 'expected'),
    [
        ('contains', 'NN', [1, 3]),
        ('!contains', 'NN', [2, 4, 5]),
        ('starts', 'AN', [1, 3]),
        ('!starts', 'AN', [2, 4, 5]),
        ('ends', 'EE', [5]),
        ('!ends', 'EE', [1, 2, 3, 4]),
        ('ends', 'NN', [1]),
    ],
)
def test_a_string_condition_ignores_case_and_its_negation_is_the_complement(
    session: Session, condition: str, value: str, expected: list[int]
):
    """SPEC-F9.4: names are `Ann`, `Bob`, `anna_100%`, `Cy` and `Dee`; the value is in another case than stored."""
    assert ids(table.fetch_sync(request(*ALL, **criterion('name', condition, value)), session)) == expected


@pytest.mark.parametrize(
    ('condition', 'value', 'expected'),
    [
        ('starts', 'anna_', [3]),
        ('ends', '00%', [3]),
        ('!starts', 'anna_', [1, 2, 4, 5, 6, 7, 8]),
        ('!ends', '00%', [1, 2, 4, 5, 6, 7, 8]),
        ('starts', 'a[b', [7]),
    ],
)
def test_a_wildcard_in_a_starts_or_ends_value_is_text(
    session: Session, condition: str, value: str, expected: list[int]
):
    """SPEC-F11.8: row 6 matches `anna_` and `00%` only if `_` and `%` are wildcards, rows 7 and 8 `a[b` only if `[`
    opens a set. (The `[` row is proved on SQL Server by CI.)"""
    session.execute(
        people.insert(),
        [
            {'id': 6, 'name': 'annaX100Y', 'team': 'x', 'secret': 's6'},
            {'id': 7, 'name': 'a[bc', 'team': 'x', 'secret': 's7'},
            {'id': 8, 'name': 'abc', 'team': 'x', 'secret': 's8'},
        ],
    )
    assert ids(table.fetch_sync(request(*ALL, **criterion('name', condition, value)), session)) == expected


@pytest.mark.parametrize('text', ['nan', 'NaN', 'inf', '-inf', 'Infinity'])
def test_a_non_finite_number_is_refused_as_no_number(session: Session, text: str):
    """SPEC-F25.9: Python's `float` reads each as a number, and no database column holds one; the integer column
    here and the float column of `wide` both refuse them."""
    refused(table.fetch_sync(request(*ALL, **criterion('age', '=', text)), session), 'invalid_number')
    params = request(*WIDE, **criterion('ratio', '=', text))
    refused(wide(session).fetch_sync(params, session), 'invalid_number')


@pytest.mark.parametrize(
    ('body', 'expected'),
    [
        ({'column_search': {'team': {'value': 'red'}}, **criterion('age', '=', '31')}, [1]),
        (  # the group is a part of the request: row 3 is `red` too, and `anna_100%` has no age
            {
                'column_search': {'team': {'value': 'blue'}},
                'searchBuilder': {
                    'logic': 'OR',
                    'criteria': [
                        {'condition': '=', 'origData': 'age', 'value': ['45']},
                        {'condition': '=', 'origData': 'name', 'value': ['Cy']},
                    ],
                },
            },
            [2],
        ),
    ],
)
def test_a_column_search_and_the_searchbuilder_tree_combine_with_and(
    session: Session, body: dict[str, Any], expected: list[int]
):
    """SPEC-F12.3: each half alone answers more rows (the column search 1, 3 and 2, 5; the tree 1, 4 and 2, 4), so
    the answer is their intersection."""
    assert ids(table.fetch_sync(request(*ALL, **body), session)) == expected


def test_two_column_searches_combine_with_and(session: Session):
    """SPEC-F12.1: `red` on `team` alone finds rows 1 and 3, `example` on `email` rows 1, 4 and 5; both → row 1."""
    team = {'team': {'value': 'red'}}
    email = {'email': {'value': 'example'}}
    answers = [ids(table.fetch_sync(request(*ALL, column_search=search), session)) for search in (team, email)]
    assert answers == [[1, 3], [1, 4, 5]]
    assert ids(table.fetch_sync(request(*ALL, column_search={**team, **email}), session)) == [1]


@pytest.mark.parametrize(('search', 'expected'), [('example', [5]), ('cy', [])])
def test_a_column_search_and_the_global_search_combine_with_and(session: Session, search: str, expected: list[int]):
    """SPEC-F12.2: `blue` on `team` alone finds rows 2 and 5. The global search finds rows 1, 4 and 5 for `example`
    and row 4 for `cy`, so the answer is the intersection, and not the union."""
    body = {'column_search': {'team': {'value': 'blue'}}, 'search': {'value': search}}
    assert ids(table.fetch_sync(request(*ALL, **body), session)) == expected


def test_a_column_the_request_marks_unsearchable_is_left_out_of_the_global_search_only(session: Session):
    """SPEC-F41.3: the library declares `name` searchable, so only the global search listens to the request's flag;
    row 3 is the only one holding `anna` in any column."""
    flags = {'name': {'searchable': False}}
    assert ids(table.fetch_sync(request(*ALL, search={'value': 'anna'}, flags=flags), session)) == []
    params = request(*ALL, column_search={'name': {'value': 'anna'}}, flags=flags)
    assert ids(table.fetch_sync(params, session)) == [3]


@pytest.mark.parametrize('search', [{'value': 'x'}, {'multi_values': ['x']}])
def test_a_filter_with_a_value_on_an_undeclared_column_is_refused_and_an_empty_one_is_not(
    session: Session, search: dict[str, Any]
):
    """SPEC-F41.4: a value, or a list that holds one, on `extra`, which the table does not declare; an empty list is
    no filter (PRD-D6)."""
    names = (*ALL, 'extra')
    refused(table.fetch_sync(request(*names, column_search={'extra': search}), session))
    params = request(*names, column_search={'extra': {'multi_values': []}})
    assert ids(table.fetch_sync(params, session)) == [1, 2, 3, 4, 5]


#: What each database does with accents, for the claims of SPEC-F9.6, SPEC-F9.7, SPEC-F10.1 and SPEC-F10.2. MySQL's and
#: SQL Server's column is declared with the collation the statement names; SQLite and PostgreSQL keep their default.
ACCENT_COLLATION = {
    'mysql': 'utf8mb4_0900_ai_ci',
    'mariadb': 'utf8mb4_uca1400_ai_ci',
    'mssql': 'Latin1_General_CI_AS',
}


@pytest.fixture
def accented(session: Session) -> SQLTable:
    """Row 1 holds `Apple`, row 4 `Äpfel`."""
    collation = ACCENT_COLLATION.get(session.get_bind().dialect.name)
    fruits = Table(
        'dtb_test_tags',
        MetaData(),
        SQLColumn('id', Integer, primary_key=True, autoincrement=False),
        SQLColumn('name', String(20, collation=collation)),
    )
    fruits.create(session.connection())
    session.execute(fruits.insert(), [{'id': 1, 'name': 'Apple'}, {'id': 4, 'name': 'Äpfel'}])
    return SQLTable(fruits, [Column('id'), Column('name')])


def folds_letters_beyond_ascii(session: Session) -> bool:
    """Whether the database folds `Ä` to `ä` on its own: SQLite folds ASCII only, PostgreSQL does in a UTF-8 locale
    (the official image's `en_US.utf8`) and not in the `C` locale, MySQL's, MariaDB's and SQL Server's collations do."""
    dialect = session.get_bind().dialect.name
    if dialect == 'sqlite':
        return False
    if dialect == 'postgresql':
        collate = session.execute(text('SELECT datcollate FROM pg_database WHERE datname = current_database()'))
        return collate.scalar_one() not in ('C', 'POSIX')
    return True


def test_the_global_search_finds_a_capital_beyond_ascii_by_its_own_case_and_a_small_one_where_the_database_folds(
    session: Session, accented: SQLTable
):
    """SPEC-F9.6, SPEC-F9.7: `ÄPFEL` is the stored `Äpfel` in another case that no database misses; `äpfel` needs the
    database to fold `Ä` to `ä`, which SQLite does not (it folds ASCII only) and the others do, PostgreSQL in a UTF-8
    locale (SPEC-F9.7 reads its setting too). SQL Server's and PostgreSQL's cases are proved by CI."""
    capital = accented.fetch_sync(request('id', 'name', search={'value': 'ÄPFEL'}), session)
    small = accented.fetch_sync(request('id', 'name', search={'value': 'äpfel'}), session)
    assert (ids(capital), ids(small)) == ([4], [4] if folds_letters_beyond_ascii(session) else [])


def test_the_library_folds_no_accent_the_collation_does_not(session: Session, accented: SQLTable):
    """SPEC-F10.1, SPEC-F10.2: `apfel` finds `Äpfel` only where the collation ignores accents: MySQL's
    `utf8mb4_0900_ai_ci` and MariaDB's default `utf8mb4_uca1400_ai_ci` (SQL Server's `Latin1_General_CI_AS` does not,
    SQLite and PostgreSQL's default do not)."""
    found = [4] if session.get_bind().dialect.name in ('mysql', 'mariadb') else []
    assert ids(accented.fetch_sync(request('id', 'name', search={'value': 'apfel'}), session)) == found


def test_an_empty_entry_is_not_given_to_the_search_value_hook(session: Session):
    """SPEC-D16.1: "empty" is about what is stored, not text to transform. The hook sees the other entry only."""
    seen: list[str] = []

    def stored(text: str) -> str:
        seen.append(text)
        return text

    hooked = SQLTable(people, [Column('id'), Column('email', field='email_address', search_value=stored)])
    params = request('id', 'email', column_search={'email': {'multi_values': ['', 'ann@example.org']}})
    assert ids(hooked.fetch_sync(params, session)) == [1, 2, 3]
    assert set(seen) == {'ann@example.org'}  # however often the query is built


@pytest.mark.parametrize(
    ('body', 'expected'),
    [
        ({'column_search': {'active': {'value': SPACES}}}, [1, 2, 3, 4, 5]),  # also no value a boolean must read
        ({'search': {'value': SPACES}}, [1, 2, 3, 4, 5]),
        # With `regex: true` the spaces are a categorical value, which no row holds
        ({'column_search': {'team': {'value': SPACES, 'regex': True}}}, []),
        ({'column_search': {'age': {'value': SPACES, 'regex': True}}}, [3]),  # SPEC-F6.4: on a number, empty
    ],
)
def test_search_text_of_spaces_only_adds_nothing(session: Session, body: dict[str, Any], expected: list[int]):
    """SPEC-F6.3, for every character that counts as a space (PRD-F7): a user who types a space gets every row."""
    assert ids(every_type.fetch_sync(request(*EVERY_TYPE, **body), session)) == expected


@pytest.mark.xfail(
    os.environ.get('DTB_SQL_DIALECT') == 'duckdb',
    strict=True,
    raises=ProgrammingError,
    reason='duckdb-engine cannot reflect a table under SQLAlchemy 2.1: it reads pg_catalog.pg_collation (#440)',
)
def test_a_reflected_boolean_column_is_typed_by_what_the_database_reports(session: Session):
    """SPEC-D8.1 and SPEC-D8.2 on the table as the database describes it, `active` declared without a type.

    SQLite, PostgreSQL, SQL Server (whose `BIT` is a SQLAlchemy `Boolean`) and Oracle run the first branch: the column is
    boolean. MySQL runs the second: its `TINYINT(1)` is a number until it is declared boolean, and both halves are
    asserted there. Any other dialect fails."""
    reflected = Table(people.name, MetaData(), autoload_with=session.connection())
    undeclared = SQLTable(reflected, [Column('id'), Column('active')])
    dialect = session.get_bind().dialect.name
    if dialect in ('sqlite', 'postgresql', 'mssql', 'oracle'):
        assert ids(undeclared.fetch_sync(request('id', 'active', **criterion('active', '=', 'true')), session)) == [
            1,
            4,
        ]
    elif dialect in ('mysql', 'mariadb'):
        assert ids(undeclared.fetch_sync(request('id', 'active', **criterion('active', '<', '1')), session)) == [2, 5]
        declared = SQLTable(reflected, [Column('id'), Column('active', type='boolean')])
        assert ids(declared.fetch_sync(request('id', 'active', **criterion('active', '=', 'true')), session)) == [1, 4]
    else:
        pytest.fail(f'no expectation for the dialect {dialect}')


def test_an_integer_column_declared_boolean_is_compared_with_one_and_zero(session: Session):
    """A column that stores 1 and 0 as integers, declared boolean (SPEC-D8.2's case on every database): the value
    reaches the database as a number. PostgreSQL has no `integer = boolean`, so a `true` sent as a boolean fails this
    test there; the other databases read one as the other, and so cannot tell."""
    source = select(people.c.id, cast(people.c.active, Integer).label('flag')).subquery()
    declared = SQLTable(source, [Column('id'), Column('flag', type='boolean')])
    assert ids(declared.fetch_sync(request('id', 'flag', **criterion('flag', '=', 'true')), session)) == [1, 4]
    assert ids(declared.fetch_sync(request('id', 'flag', **criterion('flag', '!=', 'true')), session)) == [2, 3, 5]
    params = request('id', 'flag')
    params.columns[1].search.multi_values = ['1']
    assert ids(declared.fetch_sync(params, session)) == [1, 4]


@pytest.mark.parametrize(('direction', 'expected'), [('asc', [2, 5, 1, 4]), ('desc', [1, 4, 2, 5])])
def test_false_sorts_before_true(session: Session, direction: str, expected: list[int]):
    """The boolean part of SPEC-O2.3, SPEC-O8.1 and SPEC-O8.2, measured on each database: `active`, then `id`
    ascending, over the rows that have a value. Where NULL goes and which way the key runs are PRD-O2's and PRD-O3's."""
    params = request(*FLAGGED, order=[{'column': 2, 'dir': direction}, {'column': 0, 'dir': 'asc'}])
    assert [row for row in ids(flagged.fetch_sync(params, session)) if row != 3] == expected


@pytest.mark.parametrize(
    ('declared', 'kind'),
    [
        (Column('age', search_value=str.upper), 'number'),
        (Column('born', search_value=str.upper), 'date'),
        (Column('seen', search_value=str.upper), 'date'),
        (Column('active', search_value=str.upper), 'boolean'),
        (Column('team', type='number', search_value=str.upper), 'number'),  # the declared type decides
    ],
)
def test_a_search_value_hook_on_a_column_that_is_no_string_is_a_schema_error(declared: Column, kind: str):
    """SPEC-D14.1: the hook transforms text the user types. The message names the declared column and the fix."""
    with pytest.raises(SchemaError) as raised:
        SQLTable(people, [Column('id'), declared])
    assert str(raised.value) == (
        f'The column "{declared.name}" has a search_value hook but is a {kind} column. Only a string column takes '
        'one: remove the hook.'
    )


def test_two_columns_with_one_name_are_a_schema_error():
    """SPEC-D1.2: the name keys the request and each row, so the second column would silently replace the first."""
    with pytest.raises(SchemaError) as raised:
        SQLTable(people, [Column('id'), Column('team'), Column('team', field='name')])
    assert str(raised.value) == (
        'Two columns are declared with the name "team". Give each its own name: Column(name, field=...) reads one '
        'field under another name.'
    )


def test_a_table_without_columns_is_a_schema_error():
    """SPEC-D1.2: a table that has none answers every request with empty rows."""
    with pytest.raises(SchemaError) as raised:
        SQLTable(people, [])
    assert str(raised.value) == 'No column is declared. Declare at least one Column.'


def test_an_index_column_on_a_sql_table_is_a_schema_error():
    """An IndexColumn declares an OpenSearch field; a SQL table would ignore what it adds and look as if it used it."""
    with pytest.raises(SchemaError) as raised:
        SQLTable(people, [Column('id'), IndexColumn('team', text='text')])
    assert str(raised.value) == (
        'The column "team" is an IndexColumn, which declares an OpenSearch field, and a SQL table ignores what it '
        'adds. Declare it as Column("team", ...) instead.'
    )


def test_a_type_outside_the_four_is_a_schema_error_on_a_sql_table_too():
    """SPEC-D23.10: the check is the core's, so both backends refuse the misspelled type when the table is built, where
    it used to build and fail on every SearchBuilder condition with a `KeyError`."""
    misspelled: Any = 'numbr'
    with pytest.raises(SchemaError, match=r'"id".*\'numbr\'.*boolean'):
        SQLTable(people, [Column('id', type=misspelled)])


def test_a_search_value_that_cannot_be_called_is_a_schema_error_on_a_sql_table_too():
    """SPEC-D23.14: the check is the core's, shared with OpenSearch."""
    hook: Any = 'x'
    with pytest.raises(SchemaError, match=r'"secret".*search_value.*callable'):
        SQLTable(people, [Column('id'), Column('secret', search_value=hook)])


NO_NAME: Any = None
NOT_TEXT: Any = 5


@pytest.mark.parametrize(
    ('column', 'written', 'fix'),
    [
        (lambda: Column(''), "name=''", 'Give it a non-empty name'),
        (lambda: Column(NO_NAME), 'name=None', 'Give it a non-empty name'),
        (lambda: Column(' '), "name=' '", 'Give it a non-empty name'),
        (lambda: Column('name', field=' '), "field=' '", 'Drop field='),
        (lambda: Column(NOT_TEXT), 'name=5', 'string'),
        (lambda: Column('name', field=NOT_TEXT), 'field=5', 'string'),
    ],
    ids=['empty', 'none', 'blank', 'blank-field', 'number', 'number-field'],
)
def test_an_empty_name_is_a_schema_error_that_says_what_to_give_on_a_sql_table_too(
    column: Callable[[], Column], written: str, fix: str
):
    """SPEC-D23.15: checked before the missing-column check, which says only that the table has no column of that
    name, and before SQLAlchemy's `ArgumentError` for a name of `None`. A name or `field` that is no string raised
    `AttributeError` from the check of white space; it is told to give a string."""
    with pytest.raises(SchemaError) as raised:
        SQLTable(people, [Column('id'), column()])
    assert written in str(raised.value)
    assert fix in str(raised.value)


@pytest.mark.parametrize(
    ('flag', 'value', 'accepted'),
    [
        ('searchable', 'no', 'True or False'),
        ('orderable', 0, 'True, False or None'),
        ('fold_case', None, 'True or False'),
    ],
)
def test_a_flag_that_is_not_a_bool_is_a_schema_error_on_a_sql_table_too(flag: str, value: Any, accepted: str):
    """SPEC-D23.20: the check is the core's, shared with OpenSearch. `'no'` would have made the column searchable."""
    with pytest.raises(SchemaError) as raised:
        SQLTable(people, [Column('id'), Column('name', **{flag: value})])
    assert f'"name" declares {flag}={value!r}, which is not a bool' in str(raised.value)
    assert accepted in str(raised.value)


def test_a_search_value_on_an_unsearchable_column_is_a_schema_error_on_a_sql_table_too():
    """SPEC-D23.16: the check is the core's, shared with OpenSearch: no search reaches the column, so the hook never
    runs."""
    with pytest.raises(SchemaError, match=r'"secret".*search_value.*searchable=False.*never runs') as raised:
        SQLTable(people, [Column('id'), Column('secret', searchable=False, search_value=str.upper)])
    assert 'Remove the hook, or declare the column searchable' in str(raised.value)


HOOKED = SQLTable(people, [Column('id'), Column('secret', search_value=lambda text: f's{text}')])


@pytest.mark.parametrize(
    ('condition', 'values', 'expected'),
    [
        ('=', ['4'], [4]),  # the hook turns `4` into the stored `s4`
        ('!=', ['4'], [1, 2, 3, 5, 6]),  # PRD-F37: row 6, with no value, is not equal to `s4`
        ('null', [], [6]),  # row 6 holds no secret; the rows that hold one are not empty
        ('!null', [], [1, 2, 3, 4, 5]),
    ],
)
def test_searchbuilder_on_a_hooked_column_answers_equality_and_empty(
    session: Session, condition: str, values: list[str], expected: list[int]
):
    """SPEC-D18.1 (PRD-D18): `=` and `!=` give the value to the hook; `null` and `!null` take none."""
    session.execute(people.insert(), [{'id': 6, 'secret': None}])
    assert (
        ids(HOOKED.fetch_sync(request('id', 'secret', **criterion('secret', condition, *values)), session)) == expected
    )


@pytest.mark.parametrize('condition', ['contains', '!contains', 'starts', '!starts', 'ends', '!ends'])
def test_searchbuilder_on_a_hooked_column_refuses_a_part_of_the_value(session: Session, condition: str):
    """SPEC-D18.2: a part of a transformed value means nothing. The message names the condition (a protocol literal)
    and the declared column, never the value."""
    response = HOOKED.fetch_sync(request('id', 'secret', **criterion('secret', condition, 'zzz')), session)
    assert refused(response) == (
        f'The condition "{condition}" cannot be used on "secret", whose search value is transformed before it is '
        'compared. Choose =, !=, null or !null.'
    )


@pytest.mark.parametrize(
    ('column', 'condition', 'value', 'code'),
    [('age', '=', 'abc', 'invalid_number'), ('born', '>', '9999-12-31', 'invalid_date')],
)
def test_a_number_or_date_mistake_is_reported_before_a_boolean_one(
    session: Session, column: str, condition: str, value: str, code: str
):
    """SPEC-E3.3 (a format, step 2) and SPEC-E3.7 (a range, step 3) come before a boolean value outside the set
    (step 4), whichever the request names first."""
    typed = SQLTable(people, [Column('id'), Column('age'), Column('born'), Column('active')])
    params = request('id', 'age', 'born', 'active', **criterion(column, condition, value))
    params.columns[3].search.value = 'yes'
    assert typed.fetch_sync(params, session).to_dict()['errorCode'] == code


@pytest.mark.parametrize(
    ('condition', 'values', 'expected'),
    [
        ('!=', ['1980-07-15'], [1, 3, 4, 5]),
        ('!between', ['1980-01-01', '1994-03-01'], [3, 4, 5]),
        ('!contains', ['1980'], [1, 3, 4, 5]),
    ],
)
def test_negated_date_conditions(session: Session, condition: str, values: list[str], expected: list[int]):
    """SPEC-F37.3: each is the days outside a span. Row 3 has no date, and passes them all (PRD-F37)."""
    assert ids(table.fetch_sync(request(*ALL, **criterion('born', condition, *values)), session)) == expected


def test_searchbuilder_groups_nest_and_empty_groups_add_nothing(session: Session):
    tree = {
        'logic': 'OR',
        'criteria': [
            {'logic': 'AND', 'criteria': [
                {'condition': '=', 'origData': 'team', 'value': ['red']},
                {'condition': '>', 'origData': 'age', 'value': ['30']},
            ]},
            {'condition': '=', 'origData': 'name', 'value': ['Dee']},
            {'logic': 'AND', 'criteria': []},
        ],
    }  # fmt: skip
    assert ids(table.fetch_sync(request(*ALL, searchBuilder=tree), session)) == [1, 5]


BLUE = {'condition': '=', 'origData': 'team', 'data': 'team', 'value': ['blue']}  # rows 2 and 5


@pytest.mark.parametrize(
    'unfinished',
    [
        pytest.param({'origData': 'name', 'value': ['Ann']}, id='no condition'),
        pytest.param({'condition': '', 'origData': 'name', 'value': ['Ann']}, id='empty condition'),
        pytest.param({'condition': '=', 'value': ['Ann']}, id='no column'),
        pytest.param({'condition': '=', 'origData': '', 'data': '', 'value': ['Ann']}, id='empty column'),
        pytest.param({'condition': '=', 'origData': 'name'}, id='equals without a value key'),
        pytest.param({'condition': '=', 'origData': 'name', 'value': []}, id='equals with no value'),
        pytest.param({'condition': 'between', 'origData': 'age', 'value': ['5']}, id='between with one value'),
        pytest.param({'condition': 'between', 'origData': 'age'}, id='between without a value key'),
        # SearchBuilder's client does not apply a criterion with an empty input (SPEC-F30.5)
        pytest.param({'condition': '=', 'origData': 'name', 'value': ['']}, id='equals with an empty value'),
        pytest.param({'condition': '=', 'origData': 'age', 'value': ['']}, id='number equals with an empty value'),
        pytest.param({'condition': '=', 'origData': 'born', 'value': ['']}, id='date equals with an empty value'),
        pytest.param({'condition': 'between', 'origData': 'age', 'value': ['', '5']}, id='between with an empty first'),
        pytest.param({'condition': 'between', 'origData': 'age', 'value': ['5', '']}, id='between with an empty last'),
    ],
)
def test_an_unfinished_criterion_adds_nothing(session: Session, unfinished: dict[str, Any]):
    """SPEC-F30.1, SPEC-F30.2 (`no column` and `empty column`), SPEC-F30.3 and SPEC-F30.5 (PRD-F30), as an empty group
    does (SPEC-F28.3). Alone it leaves every
    row; beside `team = blue` it leaves that criterion's rows in an AND group and in an OR group: read as true it would
    give every row in the OR group, and read as false none in the AND group."""
    alone = {'logic': 'AND', 'criteria': [unfinished]}
    assert ids(table.fetch_sync(request(*ALL, searchBuilder=alone), session)) == [1, 2, 3, 4, 5]
    for logic in ('AND', 'OR'):
        tree = {'logic': logic, 'criteria': [BLUE, unfinished]}
        assert ids(table.fetch_sync(request(*ALL, searchBuilder=tree), session)) == [2, 5], logic


RANGES = ('<', '<=', '>', '>=')


@pytest.mark.parametrize(
    ('column', 'conditions', 'values'),
    [
        ('name', (*RANGES, 'between', '!between'), ['b', 'm']),  # SPEC-F27.1: no order on text
        ('age', ('contains', '!contains', 'starts', '!starts', 'ends', '!ends'), ['3']),  # SPEC-F27.2
        ('born', ('starts', 'ends', '!starts', '!ends'), ['19']),  # SPEC-F27.3, SPEC-F27.8
    ],
)
def test_a_condition_the_type_does_not_take_is_refused(
    session: Session, column: str, conditions: tuple[str, ...], values: list[str]
):
    """SPEC-F27.1, SPEC-F27.2, SPEC-F27.3, SPEC-F27.8: every condition outside the type's set is `invalid_filter`, and
    the text is asserted once, in test_a_user_error_says_what_is_wrong_and_what_to_do. `between` reads two values."""
    for condition in conditions:
        body = criterion(column, condition, *(values if 'between' in condition else values[:1]))
        refused(table.fetch_sync(request(*ALL, **body), session))
    assert ids(table.fetch_sync(request(*ALL, **criterion('born', 'contains', '1980')), session)) == [2]  # SPEC-F27.3


@pytest.mark.parametrize(
    ('tree', 'expected'),
    [
        (  # SPEC-F28.1: an OR group is a union
            {
                'logic': 'OR',
                'criteria': [
                    {'condition': '=', 'origData': 'team', 'value': ['blue']},
                    {'condition': '=', 'origData': 'age', 'value': ['31']},
                ],
            },
            [1, 2, 4, 5],
        ),
        (  # SPEC-F28.2: blue is rows 2 and 5; the nested group keeps 45 (row 2) and no age (row 3), so only row 2
            {
                'logic': 'AND',
                'criteria': [
                    {'condition': '=', 'origData': 'team', 'value': ['blue']},
                    {
                        'logic': 'OR',
                        'criteria': [
                            {'condition': '=', 'origData': 'age', 'value': ['45']},
                            {'condition': 'null', 'origData': 'age', 'value': []},
                        ],
                    },
                ],
            },
            [2],  # dropping the nested group gives 2 and 5; OR throughout gives 2, 3 and 5
        ),
    ],
)
def test_searchbuilder_groups_join_their_criteria_by_their_logic(
    session: Session, tree: dict[str, Any], expected: list[int]
):
    """SPEC-F28.1, SPEC-F28.2."""
    assert ids(table.fetch_sync(request(*ALL, searchBuilder=tree), session)) == expected


@pytest.mark.parametrize(
    ('condition', 'values', 'expected'),
    [
        ('>', ['30.5'], [1, 2, 4, 5]),  # the two 31s are above 30.5, as is everyone older
        ('<', ['30.5'], []),
        ('>', ['31.5'], [2, 5]),
        ('<', ['31.5'], [1, 4]),
        ('=', ['31.0'], [1, 4]),
        ('=', ['31.5'], []),
        ('between', ['30.5', '31.5'], [1, 4]),
    ],
)
def test_a_number_with_a_fraction_is_compared_as_that_number_on_an_integer_column(
    session: Session, condition: str, values: list[str], expected: list[int]
):
    """SPEC-F25.10: `age` is a `SmallInteger`; a fraction is no whole number, so `=` finds nothing and a range sits
    between two whole numbers. Row 3 has no age."""
    assert ids(table.fetch_sync(request(*ALL, **criterion('age', condition, *values)), session)) == expected


@pytest.mark.parametrize(
    'search',
    [{'value': '^(31|60)$', 'regex': True}, {'multi_values': ['31', '60']}],
    ids=['categorical', 'multi_values'],
)
def test_a_categorical_filter_on_a_number_column_matches_its_numbers(session: Session, search: dict[str, Any]):
    """SPEC-F33.3: the number column's values equal the numbers listed, as `=` does, not their text."""
    assert ids(table.fetch_sync(request(*ALL, column_search={'age': search}), session)) == [1, 4, 5]


def test_a_list_leaves_out_a_number_with_a_fraction_on_an_integer_column(session: Session):
    """SPEC-F25.10: 31.4 is no whole number, and PostgreSQL's cast to an integer would round it to 31, so it is left
    out of the list as `=` leaves it to match nothing, and only 60 is found. It catches a fraction that reaches the
    list; SQLite compares it as it is, so only the servers can fail it. A fraction of 39 digits, which SQL Server's
    driver takes as no decimal, is left out before it is read as one, so it does not refuse the list there."""
    search = {'multi_values': ['31.4', '8.' + '1' * 38, '60.0']}
    assert ids(table.fetch_sync(request(*ALL, column_search={'age': search}), session)) == [5]


def test_a_value_that_is_there_but_unreadable_is_refused_not_left_out(session: Session):
    """SPEC-F30.4: only a missing value is unfinished; an unreadable one is the user's mistake."""
    refused(table.fetch_sync(request(*ALL, **criterion('age', 'between', 'abc')), session), 'invalid_number')


def test_white_space_is_a_value_not_a_blank_one(session: Session):
    """SPEC-F30.5: only the empty text is blank, as in SearchBuilder's client; `=` with one space still asks for the
    rows whose name is one space, of which there are none."""
    assert ids(table.fetch_sync(request(*ALL, **criterion('name', '=', ' ')), session)) == []


def test_a_surplus_value_is_refused_also_when_it_is_blank(session: Session):
    """SPEC-F30.5, SPEC-F36.1: the surplus is checked before a blank value counts as missing."""
    refused(table.fetch_sync(request(*ALL, **criterion('name', '=', '', '')), session))
    refused(table.fetch_sync(request(*ALL, **criterion('age', 'between', '', '5', '6')), session))


def flat_request(criteria: list[dict[str, str]], logic: str) -> DTParams:
    """The request DataTables 3 sends as a form: `undefined` is written as that word, an empty `value` list as no key
    at all, and value1 and value2 beside it (SPEC-F30.6)."""
    pairs: list[tuple[str, str]] = [('draw', '1'), ('start', '0'), ('length', '10')]
    for index, name in enumerate(ALL):
        pairs += [
            (f'columns[{index}][data]', name),
            (f'columns[{index}][name]', ''),
            (f'columns[{index}][searchable]', 'true'),
            (f'columns[{index}][orderable]', 'true'),
            (f'columns[{index}][search][value]', ''),
            (f'columns[{index}][search][regex]', 'false'),
        ]
    pairs.append(('searchBuilder[logic]', logic))
    for index, criterion_ in enumerate(criteria):
        for key, value in criterion_.items():
            suffix = '[value][]' if key == 'value[]' else f'[{key}]'  # a list sends one key per entry
            pairs.append((f'searchBuilder[criteria][{index}]{suffix}', value))
    return parse_request(pairs)


FLAT_BLUE = {
    'condition': '=',
    'data': 'team',
    'origData': 'team',
    'type': 'string',
    'value[]': 'blue',
    'value1': 'blue',
    'value2': 'undefined',
}


@pytest.mark.parametrize(
    'fresh',
    [
        pytest.param(  # "Add condition" was clicked: nothing is chosen yet
            {
                'condition': 'undefined',
                'data': 'undefined',
                'origData': 'undefined',
                'type': '',
                'value1': 'undefined',
                'value2': 'undefined',
            },
            id='a new criterion',
        ),
        pytest.param(  # a column is chosen, no condition yet
            {
                'condition': 'undefined',
                'data': 'name',
                'origData': 'name',
                'type': 'string',
                'value1': 'undefined',
                'value2': 'undefined',
            },
            id='a column chosen',
        ),
        pytest.param(  # a condition is chosen, no value typed: the empty `value` list sends no key
            {
                'condition': '=',
                'data': 'name',
                'origData': 'name',
                'type': 'string',
                'value1': 'undefined',
                'value2': 'undefined',
            },
            id='a condition chosen',
        ),
    ],
)
def test_a_criterion_a_form_sends_before_it_is_finished_adds_nothing(session: Session, fresh: dict[str, str]):
    """SPEC-F30.6: every draw after the user clicks "Add condition" carries such a criterion; it must neither be
    malformed nor change the rows, alone or beside another criterion in an AND or an OR group."""
    assert ids(table.fetch_sync(flat_request([fresh], 'AND'), session)) == [1, 2, 3, 4, 5]
    for logic in ('AND', 'OR'):
        assert ids(table.fetch_sync(flat_request([FLAT_BLUE, fresh], logic), session)) == [2, 5], logic


@pytest.mark.parametrize('encoding', ['json', 'form'])
@pytest.mark.parametrize(
    'unfinished',
    [
        pytest.param({'origData': 'name', 'value': ['Ann']}, id='no condition'),
        pytest.param({'condition': '', 'origData': 'name', 'value': ['Ann']}, id='empty condition'),
        pytest.param({'condition': 'undefined', 'origData': 'name', 'value': ['Ann']}, id='undefined condition'),
        pytest.param({'condition': '=', 'value': ['Ann']}, id='no column'),
        pytest.param({'condition': '=', 'origData': 'name', 'value': []}, id='equals with no value'),
        pytest.param({'condition': '=', 'origData': 'name', 'value': ['']}, id='equals with an empty value'),
        pytest.param({'condition': 'between', 'origData': 'age', 'value': ['5']}, id='between with one value'),
        pytest.param({'condition': 'without', 'origData': 'name', 'value': []}, id='without with no value'),
    ],
)
def test_an_unfinished_criterion_of_the_array_type_still_adds_nothing(
    session: Session, unfinished: dict[str, Any], encoding: str
):
    """SPEC-P5.11 (PRD-F30), the boundary of SPEC-P5.10: the array type is refused only once the criterion is
    finished, so the draws before it are answered with every row. `name` stands for the spec's `colour` and `age` for
    its `price`."""
    criterion_ = {**unfinished, 'type': 'array'}
    if encoding == 'json':
        params = request(*ALL, searchBuilder={'logic': 'AND', 'criteria': [criterion_]})
    else:
        flat = {key: value for key, value in criterion_.items() if key != 'value'}
        for value in criterion_.get('value', []):  # at most one here
            flat['value[]'] = value
        params = flat_request([flat], 'AND')
    assert ids(table.fetch_sync(params, session)) == [1, 2, 3, 4, 5]


def test_the_extra_values_a_client_sends_beside_value_are_ignored(session: Session):
    """SPEC-F27.7: SearchBuilder sends value1 and value2 beside value; a criterion that carries them is still answered."""
    tree = {'criteria': [{'condition': '=', 'origData': 'name', 'value': ['Bob'], 'value1': 'x', 'value2': 'y'}]}
    assert ids(table.fetch_sync(request(*ALL, searchBuilder=tree), session)) == [2]


def test_the_declared_type_decides_not_the_clients(session: Session):
    """SPEC-D7.1, SPEC-F27.4: a client that calls a number column a string still gets a numeric comparison, and cannot
    run 'contains'."""
    tree = {'criteria': [{'condition': '>', 'origData': 'age', 'type': 'string', 'value': ['9']}]}
    assert ids(table.fetch_sync(request(*ALL, searchBuilder=tree), session)) == [1, 2, 4, 5]
    tree = {'criteria': [{'condition': 'contains', 'origData': 'age', 'type': 'string', 'value': ['3']}]}
    refused(table.fetch_sync(request(*ALL, searchBuilder=tree), session))


FULL_WIDTH = {ord('0') + digit: 0xFF10 + digit for digit in range(10)}  # the digits U+FF10 to U+FF19


@pytest.mark.parametrize(
    ('column', 'condition', 'values', 'code'),
    [
        ('age', '>', ['1e999'], 'invalid_number'),  # SPEC-F25.1: written as a number, and no column holds infinity
        ('age', 'between', ['old'], 'invalid_number'),  # the value there is, not the one missing
        # SPEC-F25.1: an exponent no decimal holds, which a float read as infinity or as zero
        ('age', '>', ['1e9999999999999999999999'], 'invalid_number'),
        ('age', '<', ['1e-9999999999999999999999'], 'invalid_number'),
        # SPEC-F25.3: spellings Python's own parsers read as 31, and PRD-F25 does not
        ('age', '=', ['3_1'], 'invalid_number'),
        ('age', '=', ['--3.5'], 'invalid_number'),  # a second sign, which `float` refuses with an exception
        ('age', '=', ['31'.translate(FULL_WIDTH)], 'invalid_number'),
        # SPEC-F21.10: text after the day, another ISO form, an offset (its instant may be another UTC day), and a
        # time of day that does not exist
        ('born', '=', ['1980-07-15xyz'], 'invalid_date'),
        ('born', '=', ['1980-07-15T10:00Z'], 'invalid_date'),
        ('born', '=', ['  '], 'invalid_date'),  # only in a list is a blank value an empty entry
        ('born', '=', ['19800715'], 'invalid_date'),
        ('born', '=', ['1980-07-15T10:00+02:00'], 'invalid_date'),
        ('born', '=', ['1980-07-15 24:00'], 'invalid_date'),
        ('born', '=', ['1980-07-15T10'], 'invalid_date'),  # an hour is no time of day
        ('born', '=', ['1980-07-15T' + '10:00'.translate(FULL_WIDTH)], 'invalid_date'),  # the time in other digits
        ('born', 'contains', ['1980'.translate(FULL_WIDTH)], 'invalid_date'),  # SPEC-F22.5: a year in other digits
        ('born', 'contains', ['1980-07-15xyz'], 'invalid_date'),  # and a day as `=` reads it, to its end
        ('born', 'contains', ['2024-00'], 'invalid_date'),  # no month 00: it is not read as January
        ('born', 'contains', ['2024-03-00'], 'invalid_date'),  # nor a day 00 as the first
        ('born', 'contains', ['0000'], 'invalid_date'),  # nor the year 0000 as the year 1
        # SPEC-F22.2: a month, a year and a day that are not written in full
        ('born', 'contains', ['1980-7'], 'invalid_date'),
        ('born', 'contains', ['80'], 'invalid_date'),
        ('born', 'contains', ['1980-07-1'], 'invalid_date'),
        # SPEC-F21.10: a full day in full-width digits: `contains` reads a day as `=` does, in ASCII digits only
        ('born', 'contains', ['2024-03-05'.translate(FULL_WIDTH)], 'invalid_date'),
        ('age', 'contains', ['abc'], 'invalid_filter'),  # SPEC-E3.8: the value is never read
    ],
)
def test_a_value_the_column_cannot_take_is_refused_with_its_code_without_echoing_it(
    session: Session, column: str, condition: str, values: list[str], *, code: str
):
    """SPEC-E4.1 and the cases the test of the texts below does not hold: each has its code (PRD-E3, steps 2 to 4),
    and the text never holds the value."""
    message = refused(table.fetch_sync(request(*ALL, **criterion(column, condition, *values)), session), code)
    assert all(value not in message for value in values)


def test_a_whole_number_is_compared_as_the_integer_it_writes(session: Session):
    """SPEC-F25.2, SPEC-F25.10: on an integer column a whole number, written with or without a point, reaches the query
    as an integer. Read as a float, which holds 53 bits, -9223372036854775807 is -9223372036854775808: in the column's
    range, and no row."""
    source = select(people.c.id, (cast(people.c.id, BigInteger) - 9223372036854775807 - 1).label('big')).subquery()
    wide = SQLTable(source, [Column('id'), Column('big')])
    params = request('id', 'big', **criterion('big', '=', '-9223372036854775807'))
    assert ids(wide.fetch_sync(params, session)) == [1]
    # A whole number written with a point is the same integer, not a float that loses its low digits
    pointed = request('id', 'big', **criterion('big', '=', '-9223372036854775807.0'))
    assert ids(wide.fetch_sync(pointed, session)) == [1]


LAST = '9999-12-31'


@pytest.mark.parametrize('column', ['day', 'naive', 'aware'])
@pytest.mark.parametrize(
    ('search', 'expected'),
    [
        (criterion('at', '=', LAST), [2]),
        (criterion('at', '!=', LAST), [1, 3]),
        (criterion('at', '<', LAST), [1]),
        (criterion('at', '<=', LAST), [1, 2]),
        (criterion('at', '>=', LAST), [2]),
        (criterion('at', 'between', '2024-01-01', LAST), [1, 2]),
        (criterion('at', '!between', '2025-01-01', LAST), [1, 3]),
        (criterion('at', 'contains', '9999'), [2]),
        (criterion('at', 'contains', '9999-12'), [2]),
        (criterion('at', 'contains', LAST), [2]),
        (criterion('at', '!contains', '9999'), [1, 3]),
        (criterion('at', 'contains', '9999-11'), []),
        ({'column_search': {'at': {'multi_values': [LAST]}}}, [2]),
        ({'column_search': {'at': {'multi_values': ['2024-03-05', LAST]}}}, [1, 2]),
    ],
)
def test_a_condition_that_reaches_the_last_day_has_no_upper_bound(
    session: Session, column: str, search: dict[str, Any], expected: list[int]
):
    """SPEC-F24.1: 9999-12-31 is the last day there is, so a condition that reaches it is answered with no upper bound,
    on a `Date`, a `DateTime` and a time-zone-aware one alike. Row 2 holds the open-end marker 9999-12-31 (at midnight,
    so no session's zone reads it past the year 9999), row 1 a day in 2024 and row 3 nothing. `<=` alone has no bound at
    all and finds every row with a day. It catches the last day refused, a next day computed past it (OverflowError),
    and an open range that also finds the row without a day."""
    stamps = Table(
        'dtb_test_stamps',
        MetaData(),
        SQLColumn('id', Integer, primary_key=True, autoincrement=False),
        SQLColumn('day', Date),
        SQLColumn('naive', DateTime),
        SQLColumn('aware', DateTime(timezone=True)),
    )
    stamps.create(session.connection())
    session.execute(
        stamps.insert(),
        [
            {
                'id': 1,
                'day': date(2024, 3, 5),
                'naive': datetime(2024, 3, 5, 12),
                'aware': datetime(2024, 3, 5, 12, tzinfo=UTC),
            },
            {'id': 2, 'day': date.max, 'naive': datetime(9999, 12, 31), 'aware': datetime(9999, 12, 31, tzinfo=UTC)},
            {'id': 3, 'day': None, 'naive': None, 'aware': None},
        ],
    )
    shown = SQLTable(stamps, [Column('id'), Column('at', field=column)])
    assert ids(shown.fetch_sync(request('id', 'at', **search), session)) == expected


@pytest.mark.parametrize('field', ['naive', 'aware'])
@pytest.mark.parametrize(
    ('search', 'expected'),
    [
        (criterion('at', '=', '2024-03-05'), [1, 2, 5]),
        (criterion('at', '<', '2024-03-05'), [4]),
        (criterion('at', '>=', '2024-03-06'), [3, 6]),
        (criterion('at', 'between', '2024-03-05', '2024-03-06'), [1, 2, 3, 5, 6]),
        ({'column_search': {'at': {'multi_values': ['2024-03-05']}}}, [1, 2, 5]),
    ],
)
def test_a_sqlite_datetime_stored_without_a_fraction_keeps_its_day_at_midnight(
    session: Session, field: str, search: dict[str, Any], expected: list[int]
):
    """#494, PRD-F21: SQLite holds a datetime as text, and writers spell midnight three ways: SQLAlchemy as
    `2024-03-05 00:00:00.000000`, Django and raw SQL as `2024-03-05 00:00:00`, some as the bare day `2024-03-05`.
    Rows 1 and 3 hold midnight with no fraction, row 5 with one, row 6 as the bare day, row 2 noon and row 4 the
    evening before; each must fall on its own day, on a naive and an aware column. Catches a day's bound sent as
    `00:00:00.000000`, which sorts after the shorter spellings and moves their midnight to the day before."""
    if session.get_bind().dialect.name != 'sqlite':
        pytest.skip('#494 is about the text SQLite stores; the other databases store a datetime as a datetime')
    stamps = Table(
        'dtb_test_stamps',
        MetaData(),
        SQLColumn('id', Integer, primary_key=True, autoincrement=False),
        SQLColumn('naive', DateTime),
        SQLColumn('aware', DateTime(timezone=True)),
    )
    stamps.create(session.connection())
    stored = [
        '2024-03-05 00:00:00',
        '2024-03-05 12:00:00',
        '2024-03-06 00:00:00',
        '2024-03-04 23:00:00',
        '2024-03-05 00:00:00.000000',
        '2024-03-06',
    ]
    for key, at in enumerate(stored, 1):
        session.execute(text('INSERT INTO dtb_test_stamps VALUES (:id, :at, :at)'), {'id': key, 'at': at})
    shown = SQLTable(stamps, [Column('id'), Column('at', field=field)])
    assert ids(shown.fetch_sync(request('id', 'at', **search), session)) == expected


def test_a_sqlite_datetime_of_a_storage_format_of_its_own_keeps_its_day(session: Session):
    """#494: the bound of a day is cut to its day only in SQLAlchemy's own layout; a type with a `storage_format` of
    its own, here one whose day starts past the 10th character, is compared as its type writes it. Catches a bound cut
    whatever its layout, which here cuts both bounds of the day to the same text and finds no row."""
    if session.get_bind().dialect.name != 'sqlite':
        pytest.skip('#494 is about the text SQLite stores; the other databases store a datetime as a datetime')
    stored = sqlite.DATETIME(
        storage_format='stored at time %(year)04d-%(month)02d-%(day)02d %(hour)02d:%(minute)02d:%(second)02d',
        regexp=r'stored at time (\d+)-(\d+)-(\d+) (\d+):(\d+):(\d+)',
    )
    stamps = Table(
        'dtb_test_stamps',
        MetaData(),
        SQLColumn('id', Integer, primary_key=True, autoincrement=False),
        SQLColumn('at', DateTime().with_variant(stored, 'sqlite')),
    )
    stamps.create(session.connection())
    session.execute(
        stamps.insert(),
        [{'id': 1, 'at': datetime(2024, 3, 5)}, {'id': 2, 'at': datetime(2024, 3, 4, 23)}],
    )
    shown = SQLTable(stamps, [Column('id'), Column('at', type='date')])
    assert ids(shown.fetch_sync(request('id', 'at', **criterion('at', '=', '2024-03-05')), session)) == [1]


def test_a_day_after_the_last_day_is_refused(session: Session):
    """SPEC-F24.1, SPEC-E4.10: `>` 9999-12-31 asks for a day there is not, a mistake of the user's, as a number past
    its column's range is. It is of step 3, so a second value, which `>` does not take (step 4), does not hide it
    (PRD-E3): that catches the refusal made after the surplus is checked."""
    for values in ([LAST], [LAST, '2024-01-01']):
        response = table.fetch_sync(request(*ALL, **criterion('born', '>', *values)), session)
        assert refused(response, 'invalid_date') == LAST_DAY


def test_the_user_error_codes_are_the_eight_of_the_prd_and_no_other():
    """SPEC-E2.2: the codes a frontend maps are stable; a ninth, or one renamed or dropped, is a change that is made
    on purpose, together with the PRD and its documentation. The runtime set and the type hold the same codes."""
    assert USER_ERROR_CODES == ERROR_CODES == set(get_args(ErrorCode.__value__))


def test_a_user_error_is_an_answer_with_the_draw_and_nothing_else(session: Session):
    """SPEC-E1.1, SPEC-R5.2, SPEC-R6.1: what a caller sends on for a mistake the user can fix."""
    response = table.fetch_sync(request(*ALL, draw=7, **criterion('age', '=', 'abc')), session)
    assert response.error  # its wording is asserted once, in the test of the texts below
    assert response.to_dict() == {
        'draw': 7,
        'recordsTotal': 0,
        'recordsFiltered': 0,
        'data': [],
        'error': response.error,
        'errorCode': 'invalid_number',
    }


WORDED = ('id', 'name', 'age', 'born', 'active', 'secret', 'big', 'team')
worded = SQLTable(
    select(
        people.c.id,  # an INTEGER
        people.c.name,
        people.c.age,  # a SMALLINT
        people.c.born,
        people.c.active,
        people.c.secret,
        cast(people.c.id, BigInteger).label('big'),
        people.c.team,
    ).subquery(),
    [
        Column('id'),
        Column('name'),
        Column('age'),
        Column('born'),
        Column('active'),
        Column('secret', searchable=False),
        Column('big'),
        Column('team', orderable=False),
    ],
)
UNDECLARED = (*WORDED, 'extra')
CONTROL = 'holds an invisible control character, such as a tab. Delete its'
CONDITION = 'Choose another condition.'
SPAN = (
    'The filter on "born" needs a year, a month or a day that exists, written as YYYY, YYYY-MM or YYYY-MM-DD, like '
    '2024-03.'
)
LAST_DAY = (
    'The filter on "born" asks for a day after 9999-12-31, the last day there is. Use >= 9999-12-31 or an earlier date.'
)


@pytest.mark.parametrize(
    ('column', 'edge'),
    [
        ('age', -32768),
        ('age', 32767),
        ('id', -2147483648),
        ('id', 2147483647),
        ('big', -9223372036854775808),
        ('big', 9223372036854775807),
    ],
)
def test_the_lowest_and_the_highest_number_of_an_integer_column_are_answered(session: Session, column: str, edge: int):
    """SPEC-E4.9: a 16-bit, a 32-bit and a 64-bit column each take their own lowest and highest number, and find no
    row; the refusals one step beyond each bound are in the cases below."""
    response = worded.fetch_sync(request(*WORDED, **criterion(column, '=', str(edge))), session)
    assert response.error is None, response.error
    assert response.data == []


@pytest.mark.parametrize(
    ('names', 'body', 'code', 'text'),
    [
        # SPEC-E4.3, SPEC-E4.4, SPEC-E4.5: the owner's case, a tab nobody sees, and where it is
        (
            WORDED,
            {'search': {'value': 'a\tb'}},
            'invalid_character',
            f'The search box {CONTROL} text and type it again.',
        ),
        (
            WORDED,
            {'column_search': {'name': {'value': 'a\tb'}}},
            'invalid_character',
            f'The filter on "name" {CONTROL} value and type it again.',
        ),
        (
            WORDED,
            criterion('name', '=', 'a\tb'),  # the criterion finds its column by another route than a column search
            'invalid_character',
            f'The filter on "name" {CONTROL} value and type it again.',
        ),
        (
            UNDECLARED,
            {'column_search': {'extra': {'value': 'a\tb'}}},
            'invalid_character',
            f'A column filter {CONTROL} value and type it again.',
        ),
        (
            UNDECLARED,
            criterion('extra', '=', 'a\tb'),  # the control character is answered before the name that is not declared
            'invalid_character',
            f'A column filter {CONTROL} value and type it again.',
        ),
        # SPEC-E4.6, SPEC-E4.7, SPEC-E4.8, and SPEC-E4.25 for a list of values, which must not be told to hold one number
        (
            WORDED,
            criterion('age', '=', 'abc'),
            'invalid_number',
            'The filter on "age" needs one number, written like 42 or -3.5.',
        ),
        (
            WORDED,
            {'column_search': {'age': {'multi_values': ['31', 'abc']}}},
            'invalid_number',
            'Each value in the filter on "age" must be a number, written like 42 or -3.5.',
        ),
        (
            WORDED,
            criterion('age', 'between', '1', 'abc'),  # a `between` reads two values, so it is not told to hold one
            'invalid_number',
            'Each value in the filter on "age" must be a number, written like 42 or -3.5.',
        ),
        (
            WORDED,
            criterion('born', '=', '15/07/1980'),
            'invalid_date',
            'The filter on "born" needs a date that exists, written as YYYY-MM-DD, like 2024-03-05.',
        ),
        # SPEC-E4.27, and SPEC-F21.6's code: a list of days, and the two of a `between`, are not told to be one date
        (
            WORDED,
            {'column_search': {'born': {'multi_values': ['1980-07-15', '2024-13-01']}}},  # a day that does not exist
            'invalid_date',
            'Each value in the filter on "born" must be a date that exists, written as YYYY-MM-DD, like 2024-03-05.',
        ),
        (
            WORDED,
            # PRD-E3 within one filter: the second value's format is answered, not the first value's range
            criterion('born', 'between', '9999-12-31', 'abc'),
            'invalid_date',
            'Each value in the filter on "born" must be a date that exists, written as YYYY-MM-DD, like 2024-03-05.',
        ),
        (WORDED, criterion('born', 'contains', '1980-13'), 'invalid_date', SPAN),
        # A day that does not exist: `contains` also takes a year or a month, so its text must say so
        (WORDED, criterion('born', 'contains', '1980-02-30'), 'invalid_date', SPAN),
        # SPEC-E4.9: the bounds are those of the column's own width
        (
            WORDED,
            criterion('age', '=', '32768'),
            'invalid_number',
            'The filter on "age" needs a number between -32768 and 32767.',
        ),
        (
            WORDED,
            criterion('age', '=', '-32769'),
            'invalid_number',
            'The filter on "age" needs a number between -32768 and 32767.',
        ),
        (
            WORDED,
            criterion('id', '=', '-2147483649'),
            'invalid_number',
            'The filter on "id" needs a number between -2147483648 and 2147483647.',
        ),
        (
            WORDED,
            criterion('big', '=', '-9223372036854775809'),
            'invalid_number',
            'The filter on "big" needs a number between -9223372036854775808 and 9223372036854775807.',
        ),
        (
            WORDED,
            criterion('id', '=', '2147483648'),
            'invalid_number',
            'The filter on "id" needs a number between -2147483648 and 2147483647.',
        ),
        (
            WORDED,
            criterion('big', '=', '9223372036854775808'),
            'invalid_number',
            'The filter on "big" needs a number between -9223372036854775808 and 9223372036854775807.',
        ),
        # SPEC-E4.26: the list form of the range text, for a list of values and for the two of a `between`
        (
            WORDED,
            {'column_search': {'age': {'multi_values': ['7', '70000']}}},
            'invalid_number',
            'Each value in the filter on "age" must be a number between -32768 and 32767.',
        ),
        (
            WORDED,
            criterion('age', 'between', '1', '70000'),
            'invalid_number',
            'Each value in the filter on "age" must be a number between -32768 and 32767.',
        ),
        # SPEC-E4.10, SPEC-F24.1: a day after the last day there is
        (WORDED, criterion('born', '>', '9999-12-31'), 'invalid_date', LAST_DAY),
        # SPEC-E4.11, SPEC-E4.12, SPEC-E4.2: a name the server did not declare is never given
        (
            UNDECLARED,
            {'order': [{'column': 8, 'dir': 'asc'}]},
            'invalid_filter',
            'The table was asked to sort by a column the server does not offer. Sort by another column.',
        ),
        (
            UNDECLARED,
            {'column_search': {'extra': {'value': 'x'}}},
            'invalid_filter',
            'A filter is on a column the server does not offer. Remove that filter.',
        ),
        # SPEC-E4.13, SPEC-E4.14, SPEC-E4.15
        (
            WORDED,
            {'order': [{'column': 7, 'dir': 'asc'}]},
            'invalid_filter',
            'The table cannot be sorted by "team". Sort by another column.',
        ),
        (
            WORDED,
            {'column_search': {'secret': {'value': 'x'}}},
            'invalid_filter',
            'The column "secret" cannot be filtered. Remove the filter on it.',
        ),
        (
            WORDED,
            criterion('secret', '=', 'x'),  # SPEC-F41.2: a criterion finds its column by another route
            'invalid_filter',
            'The column "secret" cannot be filtered. Remove the filter on it.',
        ),
        (
            ('active',),  # the only column asked for is a boolean, which the search box skips
            {'search': {'value': 'x'}},
            'invalid_filter',
            'No column of this table can be searched from the search box. Clear it and use a column filter instead.',
        ),
        # SPEC-E4.16, SPEC-E4.17
        (
            WORDED,
            {'search': {'value': 'a.*', 'regex': True}},
            'invalid_filter',
            'The search box does not take regular expressions. Search for plain text.',
        ),
        (
            WORDED,
            {'column_search': {'name': {'value': 'A.+', 'regex': True}}},
            'invalid_filter',
            'The filter on "name" does not take regular expressions. Remove these characters and search for plain '
            'text: . * + ? [ ] { } ( ) ^ $ | \\',
        ),
        # SPEC-E4.18, SPEC-E4.19, SPEC-F40.1, SPEC-F39.1: only a client that builds its own request makes these. The
        # second is SPEC-E3.8 on a number column too: the form is refused, and `abc`, which is no number, never read
        (
            WORDED,
            {'search': {'value': '', 'multi_values': ['Bob']}},
            'invalid_filter',
            'The search box takes text, not a list of values. Send the text as the search value.',
        ),
        (
            WORDED,
            {'column_search': {'age': {'value': 'abc', 'multi_values': ['x']}}},
            'invalid_filter',
            'The filter on "age" holds both text and a list of values. Send only one of them.',
        ),
        # SPEC-E4.20: what the column holds, by its declared type
        (
            WORDED,
            criterion('name', '<', 'm'),
            'invalid_filter',
            f'The condition "<" cannot be used on "name", which holds text. {CONDITION}',
        ),
        (
            WORDED,
            criterion('age', 'contains', '3'),
            'invalid_filter',
            f'The condition "contains" cannot be used on "age", which holds numbers. {CONDITION}',
        ),
        (
            WORDED,
            criterion('born', 'starts', '19'),
            'invalid_filter',
            f'The condition "starts" cannot be used on "born", which holds dates. {CONDITION}',
        ),
        (
            WORDED,
            criterion('active', '<', '1'),
            'invalid_filter',
            f'The condition "<" cannot be used on "active", which holds true or false. {CONDITION}',
        ),
        # SPEC-E4.22
        (
            WORDED,
            criterion('active', '=', 'yes'),
            'invalid_filter',
            'The filter on "active" needs true or false (1 or 0 also work).',
        ),
        # PRD-F36 (SPEC-F36.1): one value more than the condition takes
        (
            WORDED,
            criterion('name', '=', 'Bob', 'Ann'),
            'invalid_filter',
            'The filter on "name" holds more values than its condition takes. Remove the filter and set it again.',
        ),
        # PRD-F38 (SPEC-E4.31, SPEC-E4.32, SPEC-E4.33, SPEC-E4.34, SPEC-E4.35): each bound names itself, and a list on a name that is not declared is not
        # named
        (
            WORDED,
            {'searchBuilder': nested(9, 'name')},
            'invalid_filter',
            'The search builder nests more than 8 groups. Nest at most 8 groups.',
        ),
        (
            WORDED,
            {'searchBuilder': flat(65, 'name')},
            'invalid_filter',
            'The search builder holds more than 64 criteria. Use at most 64 criteria.',
        ),
        (
            WORDED,
            {'column_search': {'name': {'multi_values': exact_values(257, 'Ann')}}},
            'invalid_filter',
            'The filter on "name" holds more than 256 values. Select at most 256 values.',
        ),
        (
            UNDECLARED,
            {'column_search': {'extra': {'multi_values': exact_values(257, 'Ann')}}},
            'invalid_filter',
            'A column filter holds more than 256 values. Select at most 256 values.',
        ),
        (
            WORDED,
            {
                'column_search': {
                    'name': {'multi_values': exact_values(256, 'Ann')},
                    'team': {'multi_values': exact_values(256, 'red')},
                    'age': {'multi_values': ['31']},
                }
            },
            'invalid_filter',
            'The filters hold more than 512 values in all. Remove some values.',
        ),
        (
            ('name',) * 65,
            {'column_search': {'name': {'value': 'Ann'}}},
            'invalid_filter',
            'The request searches more than 64 columns. Clear some column searches.',
        ),
    ],
)
def test_a_user_error_says_what_is_wrong_and_what_to_do(
    session: Session, names: tuple[str, ...], body: dict[str, Any], *, code: str, text: str
):
    """SPEC-E4.3, SPEC-E4.4, SPEC-E4.5, SPEC-E4.6, SPEC-E4.7, SPEC-E4.8, SPEC-E4.9, SPEC-E4.10, SPEC-E4.11,
    SPEC-E4.12, SPEC-E4.13, SPEC-E4.14, SPEC-E4.15, SPEC-E4.16, SPEC-E4.17, SPEC-E4.18, SPEC-E4.19, SPEC-E4.20,
    SPEC-E4.22, SPEC-E4.25, SPEC-E4.26, SPEC-E4.27, SPEC-E4.28, SPEC-E4.31, SPEC-E4.32, SPEC-E4.33, SPEC-E4.34 and
    SPEC-E4.35: each mistake has a text of its own, which names the condition and the fix, and a column only by the
    name the server declared (SPEC-E4.2: a text on the undeclared `extra` is equal to the fixed one, so it does not
    hold the name). A text is asserted here and nowhere else. The rows are also the proof of their codes: SPEC-E1.2,
    SPEC-F21.6, SPEC-F24.1, SPEC-F25.1, SPEC-F25.2, SPEC-F39.1, SPEC-F40.1."""
    assert refused(worded.fetch_sync(request(*names, **body), session), code) == text


@pytest.mark.parametrize('entry', ['a\x01', 'x' * 256], ids=['control-character', 'too-long'])
def test_a_global_search_list_is_refused_without_its_entries_being_read(session: Session, entry: str):
    """SPEC-F40.2: the list on the global search is a form PRD-F40 refuses, so it answers `invalid_filter` though its
    entry holds a control character or is too long. Catches the entries of a refused global list being read first,
    so that `invalid_character` or `value_too_long` of step 1 answers instead."""
    refused(table.fetch_sync(request(*ALL, search={'value': '', 'multi_values': [entry]}), session))


def test_a_global_search_list_is_not_counted_against_the_bounds_on_lists(session: Session):
    """SPEC-F40.3: a global list of 600 entries is over PRD-F38's 256 per list and 512 per request, but its entries are
    neither read nor counted (PRD-F40), so the number mistake of step 2 beside it answers, and alone it answers its own
    refusal. Catches the global list counted against PRD-F38's bounds, which answers `invalid_filter` of step 1
    instead."""
    search = {'value': '', 'multi_values': ['red'] * 600}
    refused(table.fetch_sync(request(*ALL, search=search, **criterion('age', '=', 'abc')), session), 'invalid_number')
    refused(table.fetch_sync(request(*ALL, search=search), session))


@pytest.mark.parametrize(
    ('column', 'condition', 'values', 'code'),
    [
        ('age', 'between', ['30', '40', '50'], 'invalid_filter'),  # SPEC-F36.1, beside the two a `between` takes
        ('name', '=', ['Bob', 'a\x00'], 'invalid_filter'),  # the surplus value is not read: no invalid_character
        ('age', '=', ['abc', '1'], 'invalid_number'),  # the value the condition reads is checked first (PRD-E3)
        ('age', 'between', ['abc', '1', '2'], 'invalid_number'),  # so on each kind, which reads its own values
        ('born', '=', ['abc', '2024-01-01'], 'invalid_date'),
        ('born', 'contains', ['abc', '2024'], 'invalid_date'),
    ],
)
def test_a_criterion_with_more_values_than_its_condition_takes_is_refused(
    session: Session, column: str, condition: str, values: list[str], code: str
):
    """SPEC-F36.1, SPEC-F36.4: using the first value alone would answer another question than the one asked. The text is in
    test_a_user_error_says_what_is_wrong_and_what_to_do."""
    refused(table.fetch_sync(request(*ALL, **criterion(column, condition, *values)), session), code)


WIDE = ('id', 'ratio', 'exact', 'count', 'untyped')
TWO_64 = 2**64


def wide(session: Session) -> SQLTable:
    """A table of number columns that are no plain integers. Row 1 holds 2^64 in `ratio` (a float), in `exact` (a
    `Numeric(32, 2)`). Its `count` holds the largest
    value the column takes: the column is declared MySQL's unsigned BIGINT, which only MySQL and MariaDB create
    unsigned, so 2^64 - 1 there and 2^63 - 1 elsewhere. `untyped` is `ratio` as an expression without a SQL type,
    declared a number. Row 2 holds NULL."""
    dialect = session.get_bind().dialect.name
    numbers = Table(
        'dtb_test_tags',
        MetaData(),
        SQLColumn('id', Integer, primary_key=True, autoincrement=False),
        SQLColumn('ratio', Float),
        SQLColumn('exact', Numeric(32, 2)),
        SQLColumn('count', mysql.BIGINT(unsigned=True).with_variant(BigInteger(), 'oracle')),  # Oracle has no BIGINT
    )
    numbers.create(session.connection())
    largest = TWO_64 - 1 if dialect in ('mysql', 'mariadb') else 2**63 - 1
    session.execute(
        numbers.insert(),
        [
            {'id': 1, 'ratio': 2.0**64, 'exact': Decimal(TWO_64), 'count': largest},
            {'id': 2, 'ratio': None, 'exact': None, 'count': None},
        ],
    )
    source = select(*numbers.c, literal_column('ratio').label('untyped')).subquery()
    return SQLTable(
        source,
        [
            Column('id'),
            Column('ratio'),
            Column('exact'),
            Column('count'),
            Column('untyped', type='number'),
        ],
    )


@pytest.mark.parametrize(
    'body',
    [
        criterion('ratio', '=', str(TWO_64)),
        {'column_search': {'ratio': {'multi_values': [str(TWO_64)]}}},  # the list reads its values in its own place
        criterion('untyped', '=', str(TWO_64)),  # a column without a number type of its own compares as a float too
        criterion('exact', '=', str(TWO_64)),
    ],
)
def test_a_whole_number_outside_64_bits_is_answered_on_a_column_that_is_no_integer(
    session: Session, body: dict[str, Any]
):
    """SPEC-F25.4, SPEC-F25.5: a driver sends a whole number as a 64-bit integer, so this one failed the request on
    SQLite, PostgreSQL and SQL Server. It goes as the column compares: the nearest float, a decimal to a `Numeric`
    column."""
    assert ids(wide(session).fetch_sync(request(*WIDE, **body), session)) == [1]


def test_the_first_whole_number_outside_64_bits_is_answered_too(session: Session):
    """SPEC-F25.4: 2^63 is one more than a signed 64-bit integer holds. No row holds it."""
    params = request(*WIDE, **criterion('ratio', '=', str(2**63)))
    assert ids(wide(session).fetch_sync(params, session)) == []


def test_a_whole_number_outside_64_bits_is_compared_exactly_with_a_numeric_column(session: Session):
    """SPEC-F25.5: 2^64 + 1 is not the 2^64 the row holds, though as floats they are the same number. SQLite is the
    stated exception (PRD section 5): SQLAlchemy binds a decimal as a float there, so it finds the row."""
    params = request(*WIDE, **criterion('exact', '=', str(TWO_64 + 1)))
    found = [1] if session.get_bind().dialect.name == 'sqlite' else []
    assert ids(wide(session).fetch_sync(params, session)) == found


def test_a_numeric_column_is_not_bounded_by_its_declared_precision(session: Session):
    """SPEC-F25.5: `exact` holds 30 digits before the point, and "below a number of 31 digits" is still a fair
    question, which every database answers: the row."""
    params = request(*WIDE, **criterion('exact', '<', '9' * 31))
    assert ids(wide(session).fetch_sync(params, session)) == [1]


async def test_a_numeric_column_is_not_bounded_by_its_declared_precision_through_the_async_fetch_too(
    session: Session, async_session: AsyncSession
):
    """SPEC-F25.5: the same question, asked through `fetch`. asyncpg casts a `Decimal` compared with a column to the
    column's own `NUMERIC(32, 2)`, so a number of 31 digits overflowed it and the request raised
    `numeric field overflow` there, while the sync drivers answered."""
    numbers = wide(session)
    session.commit()
    params = request(*WIDE, **criterion('exact', '<', '9' * 31))
    assert ids(await numbers.fetch(params, async_session)) == [1]


@pytest.mark.parametrize(
    ('value', 'text'),
    [
        (
            '9' * 39,
            'The filter on "exact" needs a number with at most 38 digits in all, before and after the decimal point; shorten the number.',
        ),
        (
            '1e39',
            'The filter on "exact" needs a number with at most 38 digits in all, before and after the decimal point; shorten the number.',
        ),
    ],
)
def test_a_numeric_column_takes_38_digits_on_sql_server(session: Session, value: str, text: str):
    """SPEC-F25.5 and the text of SPEC-E4.29, asserted here only: SQL Server's decimal holds 38 digits in all, and its
    driver refuses to send a longer number (MEASURED: HY104), so there such a number is the user's
    mistake, written as a whole number or with an exponent. DuckDB refuses it too, as its comparison needs more than
    38 digits (SPEC-F25.17). The other databases take it, and no row holds it."""
    response = wide(session).fetch_sync(request(*WIDE, **criterion('exact', '=', value)), session)
    dialect = session.get_bind().dialect.name
    if dialect == 'mssql':
        assert refused(response, 'invalid_number') == text
    elif dialect == 'duckdb':
        assert 'of at most 38 digits' in refused(response, 'invalid_number')
    else:
        assert ids(response) == []


EXACT = ('12345678901234567.89', '12345678901234567.90', '12345678901234568.00', '0.30', '0.31', '0.00')


def exactly(session: Session) -> SQLTable:
    """A table of one `Numeric(20, 2)` column, `n`, whose rows 1 to 3 are three numbers of 17 digits that a float
    cannot tell apart (they are one float) and whose rows 4 to 6 are 0.30, 0.31 and 0.00."""
    numbers = Table(
        'dtb_test_tags',
        MetaData(),
        SQLColumn('id', Integer, primary_key=True, autoincrement=False),
        SQLColumn('n', Numeric(20, 2)),
    )
    numbers.create(session.connection())
    session.execute(numbers.insert(), [{'id': row, 'n': Decimal(value)} for row, value in enumerate(EXACT, 1)])
    return SQLTable(numbers, [Column('id'), Column('n')])


@pytest.mark.parametrize(
    ('where', 'found', 'sqlite'),
    [
        (('=', '12345678901234567.89'), [1], [1, 2, 3]),
        (('=', '12345678901234567.90'), [2], [1, 2, 3]),
        (('between', '12345678901234567.89', '12345678901234567.89'), [1], [1, 2, 3]),
        (('<', '12345678901234567.90'), [1, 4, 5, 6], [4, 5, 6]),
        (('>', '12345678901234567.89'), [2, 3], []),
        (('=', '12345678901234567.891'), [], [1, 2, 3]),
    ],
)
async def test_a_number_with_a_point_is_compared_exactly_with_a_numeric_column(
    session: Session,
    async_session: AsyncSession,
    where: tuple[str, ...],
    found: list[int],
    sqlite: list[int],
):
    """SPEC-F25.11, PRD-F25: a number written with a point is sent to a `Numeric` column as a decimal, so numbers of
    17 digits are told apart, as the sync and the async driver answer alike. It catches a number sent as a float,
    which is one number for all three rows. SQLite is the stated exception (PRD section 5): it stores the column as
    a float or an integer, so the three rows are one number there."""
    numbers = exactly(session)
    session.commit()
    expected = sqlite if session.get_bind().dialect.name == 'sqlite' else found
    params = request('id', 'n', **criterion('n', *where))
    assert ids(numbers.fetch_sync(params, session)) == expected
    assert ids(await numbers.fetch(params, async_session)) == expected


async def test_a_fraction_longer_than_the_scale_matches_no_row_of_a_numeric_column(
    session: Session, async_session: AsyncSession
):
    """SPEC-F25.11: 0.305 is no number of a `Numeric(20, 2)` column, so `=` finds nothing and `>` stops short of 0.30.
    asyncpg casts a decimal compared with a column to the column's own scale and would round it to 0.31."""
    numbers = exactly(session)
    session.commit()
    for condition, expected in (('=', []), ('>', [1, 2, 3, 5])):
        params = request('id', 'n', **criterion('n', condition, '0.305'))
        assert ids(numbers.fetch_sync(params, session)) == expected
        assert ids(await numbers.fetch(params, async_session)) == expected


@pytest.mark.parametrize(
    ('value', 'found', 'duckdb_answers'),
    [
        ('0.' + '1' * 38, [6], False),
        ('1' * 20 + '.' + '1' * 18, [1, 2, 3, 4, 5, 6], True),
        ('0.31' + '0' * 44, [4, 6], True),
        ('1' * 38, [1, 2, 3, 4, 5, 6], False),
        ('0.30e0', [6], True),
        ('3.1e-1', [4, 6], True),
    ],
)
async def test_a_numeric_column_takes_a_number_of_38_digits_on_every_database(
    session: Session, async_session: AsyncSession, value: str, found: list[int], duckdb_answers: bool
):
    """SPEC-F25.12: 38 digits in all, the most SQL Server's decimal holds, are answered on both of its drivers
    (pyodbc and aioodbc), a fraction that ends in zeros counting only up to its last digit that is not one. On DuckDB
    two of them are wider than it compares with `n`, and are refused (SPEC-F25.17)."""
    numbers = exactly(session)
    session.commit()
    params = request('id', 'n', **criterion('n', '<', value))
    if session.get_bind().dialect.name == 'duckdb' and not duckdb_answers:
        refused(numbers.fetch_sync(params, session), 'invalid_number')
        refused(await numbers.fetch(params, async_session), 'invalid_number')
        return
    assert ids(numbers.fetch_sync(params, session)) == found
    assert ids(await numbers.fetch(params, async_session)) == found


@pytest.mark.parametrize('value', ['0.' + '1' * 39, '1' * 20 + '.' + '1' * 19, '-0.' + '1' * 39])
@pytest.mark.parametrize('condition', ['=', '<', 'between'])
def test_a_number_of_more_than_38_digits_is_refused_on_sql_server(session: Session, condition: str, value: str):
    """SPEC-F25.12, SPEC-E4.29: on SQL Server a number of 39 digits in all is the user's mistake, as `invalid_number`
    for every condition, and never the driver's HY104. DuckDB refuses it too (SPEC-F25.17). The other databases take
    it. It catches a long number reaching the driver."""
    numbers = exactly(session)
    values = [value, value] if condition == 'between' else [value]
    response = numbers.fetch_sync(request('id', 'n', **criterion('n', condition, *values)), session)
    if session.get_bind().dialect.name in ('mssql', 'duckdb'):
        assert 'at most 38 digits' in refused(response, 'invalid_number')
    else:
        assert response.error is None


@pytest.mark.parametrize(
    ('value', 'duckdb_answers'),
    [('0.' + '1' * 20, True), ('0.' + '1' * 21, False), ('1' * 36, True), ('1' * 37, False)],
)
@pytest.mark.parametrize('condition', ['=', '<'])
def test_a_number_duckdb_cannot_compare_with_the_column_is_refused_there(
    session: Session, condition: str, value: str, duckdb_answers: bool
):
    """SPEC-F25.17: `n` is a `Numeric(20, 2)`, 18 digits before the point and 2 after. DuckDB compares two decimals in
    one type of at most 38 digits, the more digits before the point of the two and the more after it, and fails the
    query past that; there such a number is `invalid_number`, naming the column's digits. 20 digits after the point
    and 36 before fit; 21 and 37 do not. Every other database answers all four. It catches the query failing."""
    response = exactly(session).fetch_sync(request('id', 'n', **criterion('n', condition, value)), session)
    if session.get_bind().dialect.name == 'duckdb' and not duckdb_answers:
        assert refused(response, 'invalid_number') == (
            'The filter on "n" needs a number of at most 38 digits, where the column counts 18 digits before the '
            'decimal point and 2 after it; shorten the number.'
        )
    else:
        assert response.error is None


@pytest.mark.parametrize(
    ('value', 'duckdb_answers'), [('1' * 15 + '.' + '1' * 23, True), ('1' * 16 + '.' + '1' * 23, False)]
)
def test_a_numeric_column_without_a_precision_counts_as_duckdbs_default(
    session: Session, value: str, duckdb_answers: bool
):
    """SPEC-F25.17: a `Numeric` without a precision is DuckDB's `DECIMAL(18, 3)`, 15 digits before the point and 3
    after, so a number of 15 before and 23 after fits (38) and one of 16 before and 23 after does not (39). SQL Server
    refuses that one too, by its own 38 digits in all (SPEC-F25.12); every other database answers both."""
    plain = Table(
        'dtb_test_tags',
        MetaData(),
        SQLColumn('id', Integer, primary_key=True, autoincrement=False),
        SQLColumn('n', Numeric()),
    )
    plain.create(session.connection())
    session.execute(plain.insert(), [{'id': 1, 'n': Decimal('1.5')}])
    response = SQLTable(plain, [Column('id'), Column('n')]).fetch_sync(
        request('id', 'n', **criterion('n', '<', value)), session
    )
    dialect = session.get_bind().dialect.name
    if dialect == 'duckdb' and not duckdb_answers:
        assert 'counts 15 digits before the decimal point and 3 after it' in refused(response, 'invalid_number')
    elif dialect == 'mssql' and not duckdb_answers:
        assert 'at most 38 digits in all' in refused(response, 'invalid_number')
    else:
        assert ids(response) == [1]


ORACLE_RANGE = 'The filter on "ratio" needs a number whose size is below 1e126 and, unless it is 0, at least 1e-130.'
ORACLE_DIGITS = 'The filter on "exact" needs a number of at most 40 significant digits; shorten the number.'


@pytest.mark.parametrize(
    ('column', 'value', 'oracle_refuses'),
    [
        ('ratio', '9.9e125', None),
        ('ratio', '1e126', ORACLE_RANGE),
        ('ratio', '-1e126', ORACLE_RANGE),
        ('ratio', '1e-130', None),
        ('ratio', '-1e-131', ORACLE_RANGE),
        ('ratio', '1' * 41, None),
        ('exact', '1' * 40, None),
        ('exact', '1' * 41, ORACLE_DIGITS),
        ('exact', '1' * 40 + '0' * 5, None),
    ],
)
def test_a_number_an_oracle_number_cannot_hold_is_refused_there(
    session: Session, column: str, value: str, oracle_refuses: str | None
):
    """SPEC-F25.18: an Oracle NUMBER, which Oracle's `FLOAT` (`ratio`) is too, holds no size of 1e126 or more, none
    nearer to zero than 1e-130 but zero, and 40 significant digits; python-oracledb refuses to bind such a number, as
    a float too. There it is `invalid_number`; a float, which has 17 digits at most, is read by its size only, and
    trailing zeros of a whole number are no significant digits. The other databases answer each, but SQL Server and
    DuckDB, which refuse a number of more than 38 digits on `exact` by their own limit (SPEC-F25.12). It catches the
    driver's DPY-4003."""
    response = wide(session).fetch_sync(request(*WIDE, **criterion(column, '=', value)), session)
    dialect = session.get_bind().dialect.name
    if dialect == 'oracle' and oracle_refuses:
        assert refused(response, 'invalid_number') == oracle_refuses
    elif dialect in ('mssql', 'duckdb') and column == 'exact':
        assert 'at most 38 digits' in refused(response, 'invalid_number')
    else:
        assert ids(response) == []


def test_a_double_beyond_what_a_decimal_holds_is_searched_and_compared(session: Session):
    """SPEC-F25.18, SPEC-F23.4: a double-precision column (on Oracle a `BINARY_DOUBLE`) holding 0, 1e200 and -1e-200.
    Oracle writes a binary float's search text through a NUMBER, which holds neither of the last two, and the search
    failed the query (ORA-01426); a `BINARY_DOUBLE` binds a float of its own, so `=` `1e200` is no mistake there. On
    every database a search reads each row's text without failing, `0` finds the zero, and `=` `1e200` finds its row."""
    doubles = Table(
        'dtb_test_tags',
        MetaData(),
        SQLColumn('id', Integer, primary_key=True, autoincrement=False),
        SQLColumn('double', Float(53).with_variant(oracle.BINARY_DOUBLE(), 'oracle')),
    )
    doubles.create(session.connection())
    session.execute(
        doubles.insert(), [{'id': 1, 'double': 0.0}, {'id': 2, 'double': 1e200}, {'id': 3, 'double': -1e-200}]
    )
    table = SQLTable(doubles, [Column('id'), Column('double')])
    assert ids(table.fetch_sync(request('id', 'double', column_search={'double': {'value': 'xyz'}}), session)) == []
    assert 1 in ids(table.fetch_sync(request('id', 'double', column_search={'double': {'value': '0'}}), session))
    assert ids(table.fetch_sync(request('id', 'double', **criterion('double', '=', '1e200')), session)) == [2]


def test_a_number_reaches_the_database_exactly_where_the_driver_binds_a_decimal_as_a_float(
    database: tuple[str, str],
):
    """SPEC-F25.17: duckdb-engine leaves SQLAlchemy's `supports_native_decimal` off, which binds a `Decimal` as a
    float, and DuckDB compares a float with the column as floats: `=` 12345678901234567.89 would also find
    12345678901234567.90, the same float. The tests turn the flag on for their own rows (`tests/conftest.py`); here it
    is DuckDB's default again, and the rows are written in SQL. On the other databases the flag is left as their driver
    sets it."""
    engine = create_engine(database[0])
    if engine.dialect.name == 'duckdb':
        engine.dialect.supports_native_decimal = False
    with Session(engine) as untouched:
        numbers = exactly(untouched)
        untouched.execute(text('DELETE FROM dtb_test_tags'))
        untouched.execute(text('INSERT INTO dtb_test_tags (id, n) VALUES (1, 12345678901234567.89)'))
        untouched.execute(text('INSERT INTO dtb_test_tags (id, n) VALUES (2, 12345678901234567.90)'))
        params = request('id', 'n', **criterion('n', '=', '12345678901234567.89'))
        response = numbers.fetch_sync(params, untouched)
    engine.dispose()
    assert ids(response) == ([1, 2] if engine.dialect.name == 'sqlite' else [1])  # SQLite stores both as one float
    if engine.dialect.name == 'duckdb':
        # Today's read, pinned: duckdb-engine reads the row's DECIMAL through a float too (docs/databases.md)
        assert response.data[0]['n'] == Decimal(12345678901234568)


class Compiling:
    """A source that runs nothing: it keeps the `Decimal` parameters of each statement as `dialect` would send them."""

    def __init__(self, dialect: Dialect) -> None:
        self.dialect = dialect
        self.decimals: list[Decimal] = []
        self.types: list[Any] = []
        self.statements: list[str] = []

    def execute(self, statement: Any, **_: Any) -> Any:  # execution_options, as a Session takes them
        compiled = statement.compile(dialect=self.dialect, compile_kwargs={'render_postcompile': True})
        binds = [bind for bind in compiled.binds.values() if isinstance(bind.value, Decimal)]
        self.decimals += [bind.value for bind in binds]
        self.statements.append(str(compiled))
        self.types += [bind.type for bind in binds]
        return self

    def scalar_one(self) -> int:
        return 1  # a row counted, so the page is not past the end and runs (SPEC-C3.4)

    def mappings(self) -> Any:
        return self

    def all(self) -> list[Any]:
        return []


@pytest.mark.parametrize(
    ('value', 'sent'),
    [
        ('0.31' + '0' * 44, Decimal('0.31')),  # a fraction's trailing zeros are left out
        ('100.00', Decimal(100)),
        ('1e37', Decimal('1E+37')),  # an exponent stays as written, 38 digits
        ('3.1e-1', Decimal('3.1E-1')),
        ('0.' + '1' * 38, Decimal('0.' + '1' * 38)),
        ('1' * 20 + '.' + '1' * 18, Decimal('1' * 20 + '.' + '1' * 18)),
        ('0.' + '0' * 40, Decimal(0)),  # zero has no digits, however long its fraction is written
        ('0e-50', Decimal(0)),
        ('0e40', Decimal(0)),
        ('0.' + '1' * 39, None),
        ('1e38', None),  # 39 digits
        ('1' * 39, None),
        ('0.' + '1' * 38 + '0' * 5 + '1', None),
    ],
)
def test_the_38_digits_of_sql_server_are_counted_as_it_counts_them(value: str, sent: Decimal | None):
    """SPEC-F25.12, SPEC-E4.29: compiled for SQL Server, a number of 38 digits in all goes as a `Decimal` with its
    fraction's trailing zeros left out and an exponent as written, and one of 39 is `invalid_number`, named by its limit
    and its fix; the zero before the point of `0.` and 38 digits is no digit. Another database takes the longer number.
    It catches the count and the zeros, which the SQL Server leg shows only with the driver."""
    numbers = Table(
        'dtb_test_tags', MetaData(), SQLColumn('id', Integer, primary_key=True), SQLColumn('n', Numeric(20, 2))
    )
    table = SQLTable(numbers, [Column('id'), Column('n')])
    params = request('id', 'n', **criterion('n', '<', value))
    source: Any = Compiling(mssql.dialect())
    response = table.fetch_sync(params, source)
    if sent is None:
        text = refused(response, 'invalid_number')
        assert 'at most 38 digits in all' in text
        assert source.decimals == []
        other: Any = Compiling(postgresql.dialect())
        assert table.fetch_sync(params, other).error is None
        assert other.decimals
    else:
        assert response.error is None
        assert {str(sent_value) for sent_value in source.decimals} == {str(sent)}  # the same digits and exponent
        # no precision and no scale: asyncpg casts a decimal to the type it is bound as, and the column's own
        # `NUMERIC(20, 2)` would round a longer fraction and overflow a longer whole number
        assert all(isinstance(kind, Numeric) and (kind.precision, kind.scale) == (None, None) for kind in source.types)


def test_the_mysql_day_text_holds_no_percent_sign_a_driver_could_leave_doubled():
    """SPEC-F23.2: SQLAlchemy writes `%` as `%%` for MySQL, which a `%s` driver turns back into `%` and a `?` driver
    (`mariadb+mariadbconnector`) sends as it is, where `DATE_FORMAT` reads `%%Y-%%m-%%d` as that literal text: a search
    over a date column would then find no date. No CI leg runs such a driver, so the day text compiled for it is
    checked: it holds no `%` at all, and the MySQL and MariaDB legs show it finds the days."""
    table = SQLTable(people, [Column('id'), Column('born')])
    source: Any = Compiling(mariadbconnector.dialect())
    assert table.fetch_sync(request('id', 'born', column_search={'born': {'value': '2024'}}), source).error is None
    assert source.statements
    assert not [statement for statement in source.statements if '%' in statement]


def integer_numbers() -> SQLTable:
    numbers = Table('dtb_test_tags', MetaData(), SQLColumn('id', Integer, primary_key=True), SQLColumn('i', Integer))
    return SQLTable(numbers, [Column('id'), Column('i')])


class Hundredths(TypeDecorator[Decimal]):
    """A number held in hundredths: the column stores 150 for 1.5."""

    impl = Numeric(20, 0)
    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Dialect) -> Any:
        return None if value is None else value * 100

    def process_result_value(self, value: Any, dialect: Dialect) -> Any:
        return None if value is None else Decimal(value) / 100


def test_a_converting_numeric_type_sees_the_number_a_filter_asks_for(session: Session):
    """SPEC-F25.13: a `TypeDecorator` over `Numeric` converts what it is given, so the number goes through the
    column's own type, as any other comparison does: with a column that holds hundredths, `= 1.5` finds 150 and `= 2`
    and `= 2.0` find 200. It catches a bind that bypasses the decorator, which compared 1.5 with 150. (On asyncpg
    the decimal is cast as the decorator's impl says; only a server shows it.)"""
    numbers = Table('dtb_test_tags', MetaData(), SQLColumn('id', Integer, primary_key=True), SQLColumn('n', Hundredths))
    numbers.create(session.connection())
    session.execute(numbers.insert(), [{'id': 1, 'n': Decimal('1.5')}, {'id': 2, 'n': Decimal(2)}])
    table = SQLTable(numbers, [Column('id'), Column('n')])
    for value, found in (('1.5', [1]), ('2', [2]), ('2.0', [2]), ('3.5', [])):
        assert ids(table.fetch_sync(request('id', 'n', **criterion('n', '=', value)), session)) == found


class Counted(TypeDecorator[int]):
    """A whole number that converts nothing."""

    impl = Integer
    cache_ok = True


def test_a_fraction_on_a_converting_integer_type_is_compared_as_a_float(session: Session):
    """SPEC-F25.10: a `TypeDecorator` over an integer sees no `Decimal` of a fraction: it gets the nearest float, as
    it always did, so `> 7.5` finds 8 and `= 7.5` finds nothing."""
    numbers = Table('dtb_test_tags', MetaData(), SQLColumn('id', Integer, primary_key=True), SQLColumn('i', Counted))
    numbers.create(session.connection())
    session.execute(numbers.insert(), [{'id': 1, 'i': 8}])
    table = SQLTable(numbers, [Column('id'), Column('i')])
    assert ids(table.fetch_sync(request('id', 'i', **criterion('i', '>', '7.5')), session)) == [1]
    assert ids(table.fetch_sync(request('id', 'i', **criterion('i', '=', '7.5')), session)) == []
    # SPEC-F25.18: that float is bound as an Oracle NUMBER, which holds nothing this near to zero
    tiny = table.fetch_sync(request('id', 'i', **criterion('i', '>', '1.5e-200')), session)
    if session.get_bind().dialect.name == 'oracle':
        assert 'at least 1e-130' in refused(tiny, 'invalid_number')
    else:
        assert ids(tiny) == [1]


class CountedBig(TypeDecorator[int]):
    """A 64-bit whole number that converts nothing."""

    impl = BigInteger
    cache_ok = True


class CountedBigTwice(TypeDecorator[int]):
    """A type of the app's own over `CountedBig`: the `BigInteger` it stores is two steps away."""

    impl = CountedBig
    cache_ok = True


@pytest.mark.parametrize('decorated', [CountedBig, CountedBigTwice], ids=['one-decorator', 'two-decorators'])
def test_an_integer_type_under_a_type_decorator_keeps_its_range(session: Session, decorated: type[TypeDecorator[int]]):
    """SPEC-F25.2: a `TypeDecorator` over a `BigInteger` holds 64 bits, so `= 2^40` and `> 2^39` are answered and
    `= 2^63` is refused with the 64-bit bounds, however many decorators stand between the column and what it stores.
    It catches the range read from the decorator itself, which is no `BigInteger` and so gets the 32-bit default, and
    a decorator over a decorator read as text, which refuses `>`."""
    numbers = Table('dtb_test_tags', MetaData(), SQLColumn('id', Integer, primary_key=True), SQLColumn('b', decorated))
    numbers.create(session.connection())
    session.execute(numbers.insert(), [{'id': 1, 'b': 2**40}])
    table = SQLTable(numbers, [Column('id'), Column('b')])
    assert ids(table.fetch_sync(request('id', 'b', **criterion('b', '=', str(2**40))), session)) == [1]
    assert ids(table.fetch_sync(request('id', 'b', **criterion('b', '>', str(2**39))), session)) == [1]
    beyond = table.fetch_sync(request('id', 'b', **criterion('b', '=', str(2**63))), session)
    assert f'between {-(2**63)} and {2**63 - 1}' in refused(beyond, 'invalid_number')


@pytest.mark.parametrize(
    ('condition', 'value', 'expected'),
    [
        ('=', '8.0000000000000000001', []),
        ('<', '8.0000000000000000001', [1, 2, 3]),
        ('>', '7.9999999999999999999', [3]),
        ('<=', '7.9999999999999999999', [1, 2]),
        ('>=', '8.0000000000000000001', []),
        ('=', '1e-16383', []),
        ('<', '1e-16383', [1, 2]),
        ('>', '-1e-16383', [2, 3]),
        ('=', '8.' + '1' * 38, []),
        ('<', '8.' + '1' * 38, [1, 2, 3]),
        ('<', '-0.5', [1]),
    ],
)
def test_a_fraction_on_an_integer_column_is_compared_exactly_on_every_database(
    session: Session, condition: str, value: str, expected: list[int]
):
    """SPEC-F25.10: no whole number equals a fraction, one lies below `x` when it is at most `x` rounded down and above it
    when it is at least `x` rounded up, so an integer column is compared with the whole number next to the fraction,
    never with a float or a decimal of it. The rows hold -1, 0 and 8. It catches a fraction bound as the nearest float,
    which finds 8 for `= 8.0000000000000000001` on SQLite and misses it for `> 7.9999999999999999999`, zero for
    `= 1e-16383` on SQLite, MySQL and MariaDB, and a fraction of 39 digits refused on SQL Server, whose driver takes no
    longer decimal. `< -0.5` catches a bound cut toward zero (`<= 0`) instead of rounded down."""
    numbers = Table('dtb_test_tags', MetaData(), SQLColumn('id', Integer, primary_key=True), SQLColumn('i', Integer))
    numbers.create(session.connection())
    session.execute(numbers.insert(), [{'id': 1, 'i': -1}, {'id': 2, 'i': 0}, {'id': 3, 'i': 8}])
    table = SQLTable(numbers, [Column('id'), Column('i')])
    assert ids(table.fetch_sync(request('id', 'i', **criterion('i', condition, value)), session)) == expected


def test_a_fraction_rounded_past_an_integer_columns_range_is_refused():
    """SPEC-F25.10: `> 2147483647.5` is `>= 2147483648`, outside an `Integer`'s range, so it is refused as `> 2147483648`
    is. It catches a rounded bound that skips the range check and reaches the database."""
    source: Any = Compiling(postgresql.dialect())
    beyond = integer_numbers().fetch_sync(request('id', 'i', **criterion('i', '>', '2147483647.5')), source)
    assert 'between -2147483648 and 2147483647' in refused(beyond, 'invalid_number')


@pytest.mark.parametrize('dialect', [postgresql.psycopg.dialect, postgresql.asyncpg.dialect])
def test_a_fraction_on_a_converting_integer_type_is_not_cast_to_an_integer(dialect: Callable[[], Dialect]):
    """SPEC-F25.10: psycopg 3 and asyncpg cast a value bound as a `TypeDecorator`'s type to its impl, and PostgreSQL's
    `7.5::INTEGER` is 8, so `> 7.5` would miss 8 (psycopg 2 renders no cast, which is why the live test passes there).
    The fraction is bound as a float instead, so no `INTEGER` is rendered. MEASURED as a compile; the rounding of the
    cast is INFERRED."""
    numbers = Table('dtb_test_tags', MetaData(), SQLColumn('id', Integer, primary_key=True), SQLColumn('i', Counted))
    source: Any = Compiling(dialect())
    SQLTable(numbers, [Column('id'), Column('i')]).fetch_sync(request('id', 'i', **criterion('i', '>', '7.5')), source)
    conditions = [text.split('WHERE')[1].split('ORDER BY')[0] for text in source.statements if 'WHERE' in text]
    assert conditions  # the page's own LIMIT and OFFSET are cast, and are no part of the condition
    assert not any('INTEGER' in condition for condition in conditions)


@pytest.mark.parametrize('kind', [Counted, Float])
@pytest.mark.parametrize('value', ['8.' + '1' * 38, '1e-16383'])
def test_sql_servers_38_digits_do_not_bound_a_column_that_compares_a_float(kind: Any, value: str):
    """SPEC-F25.12, SPEC-F25.14: only a number on a `Numeric` column is bounded there, so a `TypeDecorator` over an
    integer and a `Float` column take a number of more than 38 digits as the nearest float. It catches the check moved before the float is chosen, which refuses valid filters on these columns."""
    numbers = Table('dtb_test_tags', MetaData(), SQLColumn('id', Integer, primary_key=True), SQLColumn('n', kind))
    source: Any = Compiling(mssql.dialect())
    response = SQLTable(numbers, [Column('id'), Column('n')]).fetch_sync(
        request('id', 'n', **criterion('n', '<', value)), source
    )
    assert response.error is None, response.error


def test_a_number_of_more_than_16383_digits_after_the_point_is_refused():
    """SPEC-F25.14, SPEC-F25.16: 1e-16383 is the smallest positive number PostgreSQL's `numeric` takes (its manual,
    Table 8.2, fetched 2026-11-24), so one with more digits after the point is `invalid_number`, never the driver's
    error; it was a float that read as zero. That `1e-16383` itself is answered is shown on a `Numeric` column by the
    live test of SPEC-F25.16 (except on SQL Server, with its 38 digits). `1.5e-16383` has a digit past the limit though
    its first digit is not: it catches the limit read from the size of the number instead of from its last digit. A list
    entry and the bound of a `between` are refused too, with the wording for a value among several (`listed`). The
    `mssql` leg adds that this refusal comes before SQL Server's 38 digits."""
    single = 'The filter on "i" needs a number with at most 16383 digits after the decimal point.'
    among = 'Each value in the filter on "i" must be a number with at most 16383 digits after the decimal point.'
    for dialect in (postgresql.dialect, mssql.dialect):
        for value in ('1e-16384', '1.0e-16384', '-1.0e-16384', '1.5e-16383'):
            source: Any = Compiling(dialect())
            found = integer_numbers().fetch_sync(request('id', 'i', **criterion('i', '=', value)), source)
            assert refused(found, 'invalid_number') == single
        listed = request('id', 'i', column_search={'i': {'multi_values': ['7', '1e-16384']}})
        ranged = request('id', 'i', **criterion('i', 'between', '7', '1e-16384'))
        for params in (listed, ranged):
            compiling: Any = Compiling(dialect())
            found = integer_numbers().fetch_sync(params, compiling)
            assert refused(found, 'invalid_number') == among


@pytest.mark.parametrize(
    ('value', 'reason'),
    [
        ('1e-9999999999999999999', 'fraction'),
        ('1E-9999999999999999999', 'fraction'),  # SPEC-F25.14: also with `E`
        ('-1.5e-9999999999999999999', 'fraction'),
        ('0.5e-9999999999999999999', 'fraction'),  # nonzero though it starts with a zero
        ('1e9999999999999999999', 'range'),  # no Decimal holds it; told the reason of `1e400` (SPEC-F25.1)
        ('-1E+9999999999999999999', 'range'),  # and so is a negative one, spelled with `E` and `+`
        ('0e-9999999999999999999', 'unreadable'),  # zero has no fraction to count, whatever its spelling
        ('-0.0e-9999999999999999999', 'unreadable'),
        ('+0e-9999999999999999999', 'unreadable'),
    ],
)
def test_an_exponent_no_decimal_holds_is_refused_with_the_reason_that_is_true(value: str, reason: str):
    """SPEC-F25.14: a nonzero number whose negative exponent is beyond what a `Decimal` holds is one of more than 16383
    digits after the point, so the refusal says that, as it does for `1e-16384`; one with a positive exponent is too
    large, so it gets the reason of `1e400`, the range a float holds (SPEC-F25.1); zero has no fraction, so it gets
    'needs one number', the reason for a number no filter can use. A bound of a `between` gets the wording for a value
    among several. It catches the first kind told 'needs one number', which says nothing of the limit it is past, a
    too large one told it is not written as a number, a zero told it is past a limit, a spelling with `E` missed, and
    the wording of one value for a `between` bound."""
    reasons = {
        'fraction': (
            'needs a number with at most 16383 digits after the decimal point.',
            'must be a number with at most 16383 digits after the decimal point.',
        ),
        'range': ('needs a number between -1.7e308 and 1.7e308.', 'must be a number between -1.7e308 and 1.7e308.'),
        'unreadable': ('needs one number, written like 42 or -3.5.', 'must be a number, written like 42 or -3.5.'),
    }
    single, among = reasons[reason]
    source: Any = Compiling(postgresql.dialect())
    found = integer_numbers().fetch_sync(request('id', 'i', **criterion('i', '=', value)), source)
    assert refused(found, 'invalid_number') == f'The filter on "i" {single}'
    ranged: Any = Compiling(postgresql.dialect())
    found = integer_numbers().fetch_sync(request('id', 'i', **criterion('i', 'between', '7', value)), ranged)
    assert refused(found, 'invalid_number') == f'Each value in the filter on "i" {among}'


@pytest.mark.parametrize(
    ('value', 'sql_server_answers'),
    [('1e-16383', False), ('1.0e-16383', False), ('100e-16385', False), ('0e-16384', True)],
)
def test_the_16383_digit_limit_is_read_by_the_value_not_the_spelling(
    session: Session, value: str, sql_server_answers: bool
):
    """SPEC-F25.16: `1e-16383`, `1.0e-16383` and `100e-16385` are one number and zero is another with no fraction, all
    within the limit, so each is answered on every database, except the first three on SQL Server, whose 38 digits
    refuse them (SPEC-F25.12), on DuckDB, whose comparison holds 38 (SPEC-F25.17), and on Oracle, whose NUMBER holds
    none nearer to zero than 1e-130 (SPEC-F25.18). `1e-16383`, the plain spelling, is the control; on PostgreSQL its live send also shows
    that the database takes a fraction of 16383 digits (SQLite gets a float, PRD section 5). It catches the limit read
    from the exponent as written, which refuses the others."""
    response = wide(session).fetch_sync(request(*WIDE, **criterion('exact', '=', value)), session)
    if session.get_bind().dialect.name in ('mssql', 'duckdb', 'oracle') and not sql_server_answers:
        refused(response, 'invalid_number')
    else:
        assert response.error is None


@pytest.mark.parametrize(
    ('value', 'sent'),
    [
        ('-1.0e-16383', '-1E-16383'),
        # 34 digits written, three trailing zeros among them: `Decimal.normalize` would round the 31 left to 28
        ('1234567890123456789012345678901000e-16386', '1.234567890123456789012345678901E-16353'),
    ],
)
def test_a_number_at_the_16383_digit_limit_reaches_postgresql_with_its_sign_and_digits(value: str, sent: str):
    """SPEC-F25.16: PostgreSQL gets a negative number with its sign and one of 31 significant digits with all of them,
    so the driver never sees a fraction of more than 16383 digits. It catches a sign lost while the zeros are dropped,
    which makes `< -1.0e-16383` include the rows holding 0, and digits rounded away by `Decimal.normalize`."""
    exact = SQLTable(
        Table('dtb_test_tags', MetaData(), SQLColumn('id', Integer, primary_key=True), SQLColumn('n', Numeric(20, 2))),
        [Column('id'), Column('n')],
    )
    source: Any = Compiling(postgresql.dialect())
    assert exact.fetch_sync(request('id', 'n', **criterion('n', '=', value)), source).error is None
    assert {str(bound) for bound in source.decimals} == {sent}  # each statement of the page binds it


@pytest.mark.parametrize('column', ['ratio', 'exact', 'untyped'])
def test_a_number_no_float_holds_is_refused_on_every_number_column(session: Session, column: str):
    """SPEC-F25.1: `1e400` is written as a number, and no column holds infinity, which a float of it would be. The
    decimal that keeps its digits must not let it through to a column compared as a float. The refusal names the range
    a number must be in, since the number is written correctly: one value is told it needs such a number, a list entry
    and a `between` bound are told each value must be one. It catches 'needs one number, written like 42' for a number
    written just so, a negative one (`-1e999`) told another reason, and the wording of one value for a value among
    several."""
    numbers = wide(session)
    single = f'The filter on "{column}" needs a number between -1.7e308 and 1.7e308.'
    among = f'Each value in the filter on "{column}" must be a number between -1.7e308 and 1.7e308.'
    for value in ('1e400', '-1e999'):
        response = numbers.fetch_sync(request(*WIDE, **criterion(column, '<', value)), session)
        assert refused(response, 'invalid_number') == single
    listed = request(*WIDE, column_search={column: {'multi_values': ['7', '-1e400']}})
    ranged = request(*WIDE, **criterion(column, 'between', '7', '1e999'))
    for params in (listed, ranged):
        assert refused(numbers.fetch_sync(params, session), 'invalid_number') == among


def test_the_longest_whole_number_a_request_may_hold_is_compared_as_a_float(session: Session):
    """SPEC-F25.4: a float holds every whole number of up to 308 digits and a value is at most 255 characters
    (PRD-F14), so the longest is answered, with no row. A longer one is `value_too_long`, which another test asserts.
    Oracle's `FLOAT` is a NUMBER, which holds no size of 1e126 or more, so it refuses the number (SPEC-F25.18)."""
    numbers = wide(session)
    found = numbers.fetch_sync(request(*WIDE, **criterion('ratio', '=', '9' * 255)), session)
    if session.get_bind().dialect.name == 'oracle':
        refused(found, 'invalid_number')
    else:
        assert ids(found) == []


def test_a_list_holds_a_whole_number_outside_64_bits(session: Session):
    """SPEC-F25.7: a list entry is sent to a decimal column as a single value is. SQLite binds no `Decimal` and
    raised `ProgrammingError` for the entry; it compares a `Numeric` as a float, so it gets the nearest float."""
    params = request(*WIDE, column_search={'exact': {'multi_values': ['1', str(TWO_64)]}})
    assert ids(wide(session).fetch_sync(params, session)) == [1]


def test_an_unsigned_integer_column_is_bounded_from_zero_up(session: Session):
    """SPEC-F25.6: MySQL's unsigned BIGINT takes 0 to 2^64 - 1, which the type says of itself. A negative number is
    outside it on every database; the largest value is found on MySQL and MariaDB, the only databases that store it
    (MEASURED 2026-11-24 on MariaDB 12.3.3: `bigint(20) unsigned` holds 18446744073709551615)."""
    numbers = wide(session)
    refused(numbers.fetch_sync(request(*WIDE, **criterion('count', '=', '-1')), session), 'invalid_number')
    # The declared type's lowest number, 0, is answered; 2^64, one above the highest the declared type takes, is
    # refused with the type's range, on every database
    assert numbers.fetch_sync(request(*WIDE, **criterion('count', '=', '0')), session).error is None
    above = numbers.fetch_sync(request(*WIDE, **criterion('count', '=', str(TWO_64))), session)
    assert refused(above, 'invalid_number') == (f'The filter on "count" needs a number between 0 and {TWO_64 - 1}.')
    if session.get_bind().dialect.name in ('mysql', 'mariadb'):
        assert ids(numbers.fetch_sync(request(*WIDE, **criterion('count', '=', str(TWO_64 - 1))), session)) == [1]


@pytest.mark.parametrize(
    ('first', 'second'),
    [
        # SPEC-E3.4: step 3 before step 4, though the condition is refused by the plan and the number's range only
        # later, against the SQL column (`age` is a SMALLINT)
        (('name', '<', 'a'), ('age', '=', '40000')),
        # step 2 before step 3: a number of the wrong format before a day after the last day there is
        (('born', '>', '9999-12-31'), ('age', '=', 'abc')),
    ],
    ids=['range-before-condition', 'format-before-range'],
)
def test_the_step_of_a_mistake_decides_not_its_place_in_the_request(
    session: Session, first: tuple[str, str, str], second: tuple[str, str, str]
):
    """PRD-E3: in each row the second criterion's mistake is of the lower step, and both rows answer for it."""
    tree = {
        'criteria': [
            {'condition': condition, 'origData': column, 'value': [value]}
            for column, condition, value in (first, second)
        ]
    }
    refused(table.fetch_sync(request(*ALL, searchBuilder=tree), session), 'invalid_number')


@pytest.mark.parametrize('found_in_the_build', ['a list value that is no number', 'a number outside the range'])
def test_a_mistake_found_while_the_query_is_built_waits_for_an_earlier_step_of_the_plan(
    session: Session, found_in_the_build: str
):
    """PRD-E3 across the two places a mistake is found: one from the build must not be raised on the spot, since the
    plan may hold one of a lower step. Each row's build mistake alone would answer `invalid_number`."""
    if found_in_the_build == 'a list value that is no number':  # step 2, beside a control character (step 1)
        params = request(*ALL, column_search={'age': {'multi_values': ['abc']}}, **criterion('name', '=', 'a\x00b'))
        expected = 'invalid_character'
    else:  # step 3, beside a date of the wrong format (step 2)
        tree = {
            'criteria': [
                {'condition': '=', 'origData': 'age', 'value': ['40000']},
                {'condition': '=', 'origData': 'born', 'value': ['xx']},
            ]
        }
        params, expected = request(*ALL, searchBuilder=tree), 'invalid_date'
    refused(table.fetch_sync(params, session), expected)


def test_a_group_left_with_no_criterion_by_range_mistakes_is_left_out_whole(session: Session):
    """A criterion that holds a mistake is left out of what is built. A group whose criteria all are must go with
    them: an AND or OR of nothing is no condition SQLAlchemy takes without complaint."""
    tree = {
        'criteria': [
            {'condition': '=', 'origData': 'name', 'value': ['Bob']},
            {
                'logic': 'OR',
                'criteria': [
                    {'condition': '=', 'origData': 'age', 'value': ['40000']},
                    {'condition': '>', 'origData': 'age', 'value': ['50000']},
                ],
            },
        ]
    }
    with warnings.catch_warnings():
        warnings.simplefilter('error')
        refused(table.fetch_sync(request(*ALL, searchBuilder=tree), session), 'invalid_number')


def logged(caplog: pytest.LogCaptureFixture) -> list[str]:
    """The event of each record, after checking that each is a WARNING of the library's logger (SPEC-E12.1)."""
    assert all((record.name, record.levelname) == ('datatables_backend', 'WARNING') for record in caplog.records), (
        caplog.records
    )
    return [record.msg for record in caplog.records]


@pytest.mark.parametrize(
    'body',
    [
        {'search': {'value': 'a\x00b'}},
        {'search': {'value': 'a\tb'}},  # a control character that is also white space
        {'search': {'value': 'a\x7fb'}},  # and one above the first 32
        {'column_search': {'name': {'value': 'a\x00b'}}},
        {'column_search': {'name': {'value': '^(x|a\x00b)$', 'regex': True}}},
        # On a number column, where the entry would otherwise be refused as no number, with another code
        {'column_search': {'age': {'multi_values': ['31', 'a\x00b']}}},
        criterion('name', '=', 'a\x00b'),
    ],
    ids=['global-nul', 'global-tab', 'global-delete', 'column', 'categorical', 'multi_values', 'criterion'],
)
def test_a_control_character_is_refused_wherever_a_value_is_read(session: Session, body: dict[str, Any]):
    """SPEC-F15.1, SPEC-F15.2: a NUL once cut a LIKE pattern short on SQLite and matched the wrong rows."""
    refused(table.fetch_sync(request(*ALL, **body), session), 'invalid_character')


def test_a_line_break_in_a_search_is_not_a_control_character_to_refuse(session: Session):
    """SPEC-F15.3: LF and CR are what a pasted search holds."""
    assert ids(table.fetch_sync(request(*ALL, search={'value': 'zz\nzz\r'}), session)) == []


def test_a_value_a_condition_does_not_read_is_not_checked(session: Session):
    """SPEC-F36.2's part of PRD-F15: `null` reads no value, so one holding a NUL cannot be the user's mistake."""
    assert ids(table.fetch_sync(request(*ALL, **criterion('age', 'null', 'a\x00b')), session)) == [3]


def test_a_control_character_comes_before_a_number_mistake_and_is_the_one_logged(
    session: Session, caplog: pytest.LogCaptureFixture
):
    """SPEC-E3.1, SPEC-E13.3: step 1 before step 2, and a request holding two mistakes is logged once, for the one
    answered. The number mistake is the one found first: its criterion comes before the one holding the NUL."""
    tree = {
        'criteria': [
            {'condition': '=', 'origData': 'age', 'value': ['abc']},
            {'condition': '=', 'origData': 'name', 'value': ['a\x00b']},
        ]
    }
    with caplog.at_level(logging.DEBUG):
        refused(table.fetch_sync(request(*ALL, searchBuilder=tree), session), 'invalid_character')
    assert logged(caplog) == ['datatables_control_character']


@pytest.mark.parametrize('bound', ['words', 'length', 'depth'])
def test_text_or_a_tree_over_the_bounds_comes_before_a_date_or_number_mistake(session: Session, bound: str):
    """SPEC-E3.2: step 1 before step 2, each bound with its own code."""
    code = 'invalid_filter'
    if bound == 'words':
        code = 'too_many_words'
        params = request(*ALL, search={'value': ' '.join(['w'] * 17)}, **criterion('born', '=', '2024-13-01'))
    elif bound == 'length':
        code = 'value_too_long'
        params = request(*ALL, search={'value': 'w' * 256}, **criterion('born', '=', '2024-13-01'))
    else:
        tree: dict[str, Any] = {'criteria': [{'condition': '=', 'origData': 'age', 'value': ['abc']}]}
        for _ in range(9):
            tree = {'criteria': [tree]}
        params = request(*ALL, searchBuilder=tree)
    refused(table.fetch_sync(params, session), code)


def test_within_one_step_the_mistake_read_first_is_answered(session: Session):
    """SPEC-E3.10: two mistakes of step 2 are answered in step 1's read order, the request's column order and then the
    tree. Catches an answer that prefers one code (a number before a date, or the reverse), that follows the declared
    column order instead of the request's, or that reads the tree before the column searches."""
    both = {'age': {'multi_values': ['abc']}, 'born': {'multi_values': ['2024-13-01']}}
    refused(table.fetch_sync(request(*ALL, column_search=both), session), 'invalid_number')
    born_first = ('id', 'name', 'email', 'born', 'age', 'seen', 'team')
    refused(table.fetch_sync(request(*born_first, column_search=both), session), 'invalid_date')
    params = request(*ALL, column_search={'born': both['born']}, **criterion('age', '=', 'abc'))
    refused(table.fetch_sync(params, session), 'invalid_date')


def test_a_refused_order_entry_comes_after_a_number_mistake(session: Session):
    """SPEC-E3.11: `team` is declared unorderable, so the order on it is refused, at step 4; a number mistake of step 2
    in the tree is answered before it, though the order entry is read first. Catches an order refusal answered as soon
    as it is found."""
    order = [{'column': ALL.index('team'), 'dir': 'asc'}]
    refused(table.fetch_sync(request(*ALL, order=order), session))
    refused(table.fetch_sync(request(*ALL, order=order, **criterion('age', '=', 'abc')), session), 'invalid_number')


def test_a_filter_on_an_unsearchable_column_is_refused_without_its_value_being_read(session: Session):
    """SPEC-E3.12: the server declared `age` unsearchable, so a filter on it is `invalid_filter`, whatever its value.
    Catches a value read as a number before the column's refusal, which would answer `invalid_number`."""
    closed = SQLTable(people, [Column('id'), Column('age', searchable=False)])
    refused(closed.fetch_sync(request('id', 'age', **criterion('age', '=', 'abc')), session))
    params = request('id', 'age', column_search={'age': {'multi_values': ['abc']}})
    refused(closed.fetch_sync(params, session))


def test_within_step_3_the_last_day_comes_before_a_number_outside_its_integer_column(session: Session):
    """SPEC-E3.13: `age` is a SMALLINT, so 40000 is outside its own type, and `> 9999-12-31` asks for a day after
    the last day every date column has; both are of step 3, and the day after the last day is answered in either order. Catches
    step 3 answered in read order alone, which answers `invalid_number` when the number is read first."""
    number = {'condition': '=', 'origData': 'age', 'value': ['40000']}
    day = {'condition': '>', 'origData': 'born', 'value': ['9999-12-31']}
    refused(table.fetch_sync(request(*ALL, searchBuilder={'criteria': [number]}), session), 'invalid_number')
    for criteria in ([number, day], [day, number]):
        refused(table.fetch_sync(request(*ALL, searchBuilder={'criteria': criteria}), session), 'invalid_date')


def test_a_criterion_without_its_value_is_still_refused_for_its_column_or_its_condition(session: Session):
    """SPEC-E3.14: with no value the criterion is unfinished (PRD-F30), but its column and its condition can still be
    checked, and a refusal of either is reported without a value (`SPEC-E3.8`); with no condition nothing can be
    checked, so it adds nothing, on a refused column and on an undeclared one alike. Catches a criterion without its
    value dropped before its column or condition is checked, which answers every row, and one without a condition
    refused for its column."""
    closed = SQLTable(people, [Column('id'), Column('name'), Column('age', searchable=False)])
    names = ('id', 'name', 'age')
    refused(closed.fetch_sync(request(*names, **criterion('age', '=')), session))
    refused(closed.fetch_sync(request(*names, **criterion('name', '<')), session))
    for condition in ({}, {'condition': ''}, {'condition': 'undefined'}):
        for column in ('age', 'extra'):
            tree = {'criteria': [{**condition, 'origData': column, 'value': ['x']}]}
            assert ids(closed.fetch_sync(request(*names, searchBuilder=tree), session)) == [1, 2, 3, 4, 5]


@pytest.mark.parametrize(
    ('tree', 'answered'),
    [
        (nested(8, 'name'), True),
        (nested(9, 'name'), False),
        (flat(64, 'name'), True),
        (flat(65, 'name'), False),
        # The 65 are counted over the whole tree, and 9 groups side by side are not 9 deep
        ({'logic': 'AND', 'criteria': [flat(32, 'name'), flat(33, 'name')]}, False),
        ({'logic': 'AND', 'criteria': [flat(1, 'name') for _ in range(9)]}, True),
        # The depth is that of the deepest branch, whichever of the groups side by side it is
        ({'logic': 'AND', 'criteria': [flat(1, 'name'), nested(8, 'name')]}, False),
        ({'logic': 'AND', 'criteria': [nested(8, 'name'), flat(1, 'name')]}, False),
    ],
    ids=[
        'depth-8',
        'depth-9',
        'criteria-64',
        'criteria-65',
        'criteria-65-in-two-groups',
        'nine-groups-side-by-side',
        'depth-9-in-the-second-group',
        'depth-9-in-the-first-group',
    ],
)
def test_a_search_builder_tree_is_answered_up_to_8_groups_deep_and_64_criteria(
    session: Session, tree: dict[str, Any], *, answered: bool
):
    """SPEC-F38.1, SPEC-F38.2: the bound is where the statements say, in each direction; a tree past it is
    refused as `invalid_filter` and never reaches the database."""
    response = table.fetch_sync(request(*ALL, searchBuilder=tree), session)
    if answered:
        assert ids(response) == [1]
    else:
        refused(response)


@pytest.mark.parametrize('form', ['multi_values', 'regex'])
@pytest.mark.parametrize(('count', 'answered'), [(256, True), (257, False)])
def test_a_list_of_exact_values_is_answered_up_to_256_values(
    session: Session, form: str, count: int, *, answered: bool
):
    """SPEC-F38.3: a `multi_values` list and a categorical regex are each bounded at 256 values."""
    values = exact_values(count, 'Ann')
    search = {'multi_values': values} if form == 'multi_values' else {'value': f'^({"|".join(values)})$', 'regex': True}
    response = table.fetch_sync(request(*ALL, column_search={'name': search}), session)
    if answered:
        assert ids(response) == [1]
    else:
        refused(response)


@pytest.mark.parametrize(('last', 'answered'), [(0, True), (1, False)], ids=['512', '513'])
def test_the_lists_of_one_request_together_hold_at_most_512_values(session: Session, last: int, *, answered: bool):
    """SPEC-F38.5: two lists of 256 (each within SPEC-F38.3) are answered; one more value in a third list is not.
    A bound on each list alone lets a request send 64 lists of 256."""
    lists = {
        'name': exact_values(256, 'Ann'),
        'email': exact_values(256, 'ann@example.org'),
        'team': ['red'] if last else [],
    }
    searches = {name: {'multi_values': values} for name, values in lists.items() if values}
    response = table.fetch_sync(request(*ALL, column_search=searches), session)
    if answered:
        assert ids(response) == [1]
    else:
        refused(response)


@pytest.mark.parametrize(
    ('searched', 'unsearched', 'answered'),
    [(64, 0, True), (65, 0, False), (64, 50, True)],
    ids=['64', '65', '64-among-columns-with-no-search'],
)
def test_a_request_searches_at_most_64_columns(session: Session, searched: int, unsearched: int, *, answered: bool):
    """SPEC-F38.6: the count is of column searches that hold a value, so the column `name` named 65 times is 65, and
    a column without a search, or with one of spaces only (PRD-F6), is none."""
    names = ('name',) * searched + ('id', 'team') * unsearched
    searches = {'name': {'value': 'Ann'}, 'team': {'value': '  '}}
    response = table.fetch_sync(request(*names, column_search=searches), session)
    if answered:
        assert ids(response) == [1, 3]
    else:
        refused(response)


@pytest.mark.parametrize(('searched', 'answered'), [(63, True), (64, False)], ids=['63-and-a-pane', '64-and-a-pane'])
def test_a_searchpanes_pane_is_one_of_the_64_column_searches(session: Session, searched: int, *, answered: bool):
    """SPEC-F47.8, PRD-F38: a pane holding a value counts as a column search, so a client cannot add 64 panes, each
    a list of 256 values, beside 64 column searches."""
    names = ('name',) * searched
    params = request(*names, column_search={'name': {'value': 'Ann'}}, searchPanes={'name': ['Ann']})
    response = table.fetch_sync(params, session)
    if answered:
        assert ids(response) == [1]
    else:
        refused(response)


@pytest.mark.parametrize(('plain', 'answered'), [(958, True), (959, False)], ids=['960', '961'])
def test_a_searchpanes_value_is_a_condition_of_the_budget(session: Session, plain: int, *, answered: bool):
    """SPEC-F47.8, PRD-C17: one word over ``plain`` columns and the hooked `secret` is ``plain`` + 1 conditions, and a
    pane value one more: 960 are answered, 961 refused before any query, as SQL Server's parameter limit needs."""
    wide, params = hooked_wide_request(plain, search='ann', searchPanes={'e0': ['a']})
    response = wide.fetch_sync(params, session)
    assert response.errorCode == (None if answered else 'request_too_large')


def test_the_global_search_covers_a_column_once_however_often_the_request_names_it(session: Session):
    """SPEC-F38.7: the column `name` named 1,000 times asks the database the same as when it is named once."""
    statements: list[str] = []
    event.listen(session.get_bind(), 'before_cursor_execute', lambda *args: statements.append(args[2]))
    table.fetch_sync(request('name', search={'value': 'ann'}), session)
    once, statements[:] = statements[:], []
    table.fetch_sync(request(*('name',) * 1000, search={'value': 'ann'}), session)
    same = statements == once  # not asserted inline: a failure would print a thousand terms
    assert same


def test_the_global_search_covers_a_column_named_twice_if_either_entry_is_searchable(session: Session):
    """SPEC-F38.8: `Bob` is only in `name`, and `id` is marked not searchable, so the row is found only if `name` is
    searched; with both of its entries marked not searchable no column is left (PRD-F13). Catches the first or the last
    entry of the name deciding alone."""

    def named_twice(*searchable: bool) -> DTParams:
        columns = [
            {'data': name, 'name': '', 'searchable': flag, 'orderable': True, 'search': {'value': '', 'regex': False}}
            for name, flag in (('id', False), *(('name', flag) for flag in searchable))
        ]
        return parse_request({'draw': 1, 'start': 0, 'length': 10, 'columns': columns, 'search': {'value': 'Bob'}})

    assert ids(table.fetch_sync(named_twice(True, False), session)) == [2]
    assert ids(table.fetch_sync(named_twice(False, True), session)) == [2]
    refused(table.fetch_sync(named_twice(False, False), session))


@pytest.mark.parametrize(
    ('names', 'body', 'event'),
    [
        # A column search with a value, on a name the server did not declare
        (
            (*ALL, 'MARKER_NAME'),
            {'column_search': {'MARKER_NAME': {'value': 'MARKER_VALUE'}}},
            'datatables_name_not_declared',
        ),
        (ALL, criterion('age', '=', 'MARKER_VALUE'), 'datatables_number_unreadable'),
    ],
    ids=['undeclared-column', 'number'],
)
def test_a_user_error_is_logged_exactly_once_without_what_the_client_sent(
    session: Session, caplog: pytest.LogCaptureFixture, names: tuple[str, ...], body: dict[str, Any], event: str
):
    """SPEC-E13.1, SPEC-E10.1, SPEC-E11.1: one WARNING per refusal, under an event of its own that the same case
    logs again, and neither the record nor the reason holds the value or the undeclared name."""
    params = request(*names, **body)
    with caplog.at_level(logging.DEBUG):
        first, second = table.fetch_sync(params, session), table.fetch_sync(params, session)
    assert first.errorCode is not None
    assert first == second
    assert logged(caplog) == [event, event]
    assert 'MARKER' not in str(first.error)
    assert 'MARKER' not in repr([vars(record) for record in caplog.records])


async def test_the_async_fetch_answers_and_logs_a_user_error_too(
    async_session: AsyncSession, caplog: pytest.LogCaptureFixture
):
    """SPEC-E1.1 says `fetch` and `fetch_sync`: each has its own place where the mistake becomes an answer."""
    with caplog.at_level(logging.DEBUG, logger='datatables_backend'):
        response = await table.fetch(request(*ALL, **criterion('age', '=', 'abc')), async_session)
    assert refused(response, 'invalid_number')
    assert logged(caplog) == ['datatables_number_unreadable']


def test_a_user_error_runs_no_statement(session: Session):
    """SPEC-E7.1, SPEC-A6.1: also when the mistake is found only while the query is built (the number's range)."""
    statements: list[str] = []
    event.listen(session.get_bind(), 'before_cursor_execute', lambda *args: statements.append(args[2]))
    refused(table.fetch_sync(request(*ALL, **criterion('age', '=', '40000')), session), 'invalid_number')
    assert statements == []


def test_a_failure_that_is_not_the_users_raises(session: Session):
    """SPEC-E5.2, SPEC-E8.1: a table the database does not have is the server's failure; it is never answered, as
    `query_failed` or as an empty page."""
    missing = Table('dtb_test_tags', MetaData(), SQLColumn('code', String(5), primary_key=True))
    with pytest.raises(DBAPIError):
        SQLTable(missing, [Column('code')]).fetch_sync(request('code'), session)


def refuse_every_statement(*_: Any) -> None:
    raise OperationalError('SELECT 1', {}, Exception('connection lost'))


def test_a_connection_that_fails_raises_through_the_sync_fetch(session: Session):
    """SPEC-E8.2: the database's own error reaches the caller; it is not answered as a user error or an empty page."""
    event.listen(session.get_bind(), 'before_cursor_execute', refuse_every_statement)
    with pytest.raises(OperationalError):
        table.fetch_sync(request(*ALL), session)


async def test_a_connection_that_fails_raises_through_the_async_fetch(async_session: AsyncSession):
    """SPEC-E8.2 through `fetch`, which has its own place where the statements run."""
    event.listen(async_session.sync_session.get_bind(), 'before_cursor_execute', refuse_every_statement)
    with pytest.raises(OperationalError):
        await table.fetch(request(*ALL), async_session)


def test_an_exception_of_a_search_value_hook_propagates_unchanged(session: Session):
    """SPEC-E8.4: a hook is the caller's code, so its failure is the caller's to see; answered as `invalid_filter`
    it would send the user to fix a filter that was right."""
    failure = ValueError('the hook failed')

    def fail(_: str) -> str:
        raise failure

    hooked = SQLTable(people, [Column('id'), Column('name', search_value=fail)])
    with pytest.raises(ValueError, match='the hook failed') as raised:
        hooked.fetch_sync(request('id', 'name', column_search={'name': {'value': 'Ann'}}), session)
    assert raised.value is failure


@pytest.mark.parametrize('hook', ['shape', 'row_id', 'row_data'])
def test_an_exception_of_a_row_hook_propagates_unchanged(session: Session, hook: str):
    """SPEC-E8.4: each of the three row hooks, over a row that was found."""
    failure = ValueError('the hook failed')

    def fail(_: Any) -> Any:
        raise failure

    hooked = SQLTable(people, [Column('id'), Column('name')], row_hooks=RowHooks(**{hook: fail}))
    with pytest.raises(ValueError, match='the hook failed') as raised:
        hooked.fetch_sync(request('id', 'name'), session)
    assert raised.value is failure


def test_row_values_come_back_as_the_database_gives_them(session: Session):
    """SPEC-R7.1: no HTML escaping and no conversion to text. A date stays a date, a number a number, NULL None."""
    session.execute(people.update().where(people.c.id == 3).values(name='<b>x</b> & "y"', born=date(2024, 3, 5)))
    response = table.fetch_sync(request(*ALL, start=2, length=1), session)
    assert response.data == [
        {
            'id': 3,
            'name': '<b>x</b> & "y"',
            'email': None if session.get_bind().dialect.name == 'oracle' else '',  # Oracle stores '' as NULL
            'age': None,
            'born': date(2024, 3, 5),
            'seen': None,
            'team': 'red',
        }
    ]


# -- the budget of conditions (PRD-C17, issue #89) ---------------------------------------------------------------------

#: PRD-C17's budget: the conditions one request may hold. The number is measured (docs/decisions/005): a request of
#: this many must be answered by every supported database, and one more is refused before any query.
BUDGET = 960


def wide_request(columns: int, *, search: str, **body: Any) -> tuple[SQLTable, DTParams]:
    """A table of ``columns`` columns that all read `email_address`, and a request whose global search of ``search``
    covers every one of them."""
    wide = SQLTable(people, [Column(f'e{number}', field='email_address') for number in range(columns)])
    return wide, request(*(f'e{number}' for number in range(columns)), search={'value': search}, **body)


def worst_binds_request(*, one_more: bool = False) -> tuple[SQLTable, DTParams]:
    """BUDGET conditions that bind nearly the most parameters: 511 days in two lists on columns that may hold a time
    (two each), 64 ranges (two each), and 385 words of column searches (one each), which is 1,535 parameters. One
    day short of the most the bounds allow (1,536), so that ``one_more`` can add an empty entry to a full list, which
    is 512 entries in all, the bound of PRD-F38, and so BUDGET + 1 conditions."""
    emails = [f'e{number}' for number in range(25)]
    wide = SQLTable(
        people,
        [Column('id'), *(Column(name, field='email_address') for name in emails), Column('seen'), Column('seen_tz')],
    )
    days = [(date(2000, 1, 1) + timedelta(days=offset)).isoformat() for offset in range(255)] + ['2026-07-15']
    between = {'condition': 'between', 'origData': 'id', 'value': ['0', '99']}
    names = ['id', *emails, 'seen', 'seen_tz']
    searched = {name: {'value': LARGEST_WORDS if number < 24 else 'ann'} for number, name in enumerate(emails)}
    listed = {'seen': {'multi_values': days}, 'seen_tz': {'multi_values': [*days[1:], ''] if one_more else days[1:]}}
    criteria = {'logic': 'AND', 'criteria': [between] * 64}
    return wide, request(*names, column_search={**searched, **listed}, searchBuilder=criteria)


def test_a_request_of_the_most_binds_the_budget_allows_is_answered(session: Session):
    """SPEC-C17.1, PRD-C17: BUDGET conditions of the kind that bind two parameters each (days of a column that may
    hold a time, ranges) up to the bounds, which is 1,535 and, with the page's two, within SQL Server's measured
    2,097. It catches a budget that counts a condition as less than the parameters it binds."""
    wide, params = worst_binds_request()
    assert ids(wide.fetch_sync(params, session)) == [1]


def test_a_request_of_the_deepest_expression_the_budget_allows_is_answered(session: Session):
    """SPEC-C17.1, PRD-C17: one negated word of the global search over BUDGET columns, the deepest expression a
    request of BUDGET conditions makes (a chain of BUDGET terms, each `NOT ... OR ... IS NULL`), which SQLite refuses
    from "maximum depth 1000". It catches a budget set so high that the expression outgrows SQLite's depth."""
    wide, params = wide_request(BUDGET, search='!ann')
    response = wide.fetch_sync(params, session)
    assert response.error is None
    assert response.recordsFiltered == 4  # a row without an email passes a negation


def test_a_request_far_over_the_budget_is_refused_without_building_its_conditions(session: Session):
    """SPEC-C17.5: 40 columns, and a global search, 64 fixed searches, 64 groups and 64 fixed groups of 16 words each
    over all of them: 123,520 conditions in about 30 KB. Every condition was built before the refusal, about 8
    microseconds each, so this took about a second on SQLite and grows with the columns; the plan alone takes a
    fraction of that. Its function calls are counted, not timed, so a slow runner cannot fail it: about 180,000 with
    the searches past the budget built over one column each, 810,000 with every search built over every column."""
    names = [f'e{number}' for number in range(40)]
    wide = SQLTable(people, [Column(name, field='email_address') for name in names])
    every = list(range(40))
    terms = [{'name': f'f{number}', 'term': LARGEST_WORDS} for number in range(64)]
    groups = [{'columns': every, 'term': LARGEST_WORDS} for _ in range(64)]
    search = {'value': LARGEST_WORDS, 'fixed': terms, 'groups': groups, 'groupsFixed': groups}
    params = request(*names, search=search)
    answers: list[DTResponse] = []
    calls = cost(lambda: answers.append(wide.fetch_sync(params, session)))[1]
    assert answers[0].errorCode == 'request_too_large'
    assert calls < 400_000


def test_the_plan_stops_building_a_global_search_once_it_is_over_the_budget(session: Session):
    """SPEC-C17.6: 1,024 columns and a global search and 64 fixed searches of 16 words each over all of them, 23 KB:
    the plan built all 1,064,960 conditions (1.5 s, 105 MB) before it counted them. Once the searches built are over
    the budget, each further one is built over one column, which finds the same mistakes of step 1, so the answer is
    the same. Memory is measured, as it does not depend on the machine: the plan held about 100 MB."""
    names = [f'e{number}' for number in range(1024)]
    wide = SQLTable(people, [Column(name, field='email_address') for name in names])
    terms = [{'name': f'f{number}', 'term': LARGEST_WORDS} for number in range(64)]
    params = request(*names, search={'value': LARGEST_WORDS, 'fixed': terms})
    tracemalloc.start()
    try:
        response = wide.fetch_sync(params, session)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert response.errorCode == 'request_too_large'
    assert peak < 20_000_000


def test_a_mistake_of_step_1_after_the_budget_is_passed_is_still_the_answer(session: Session):
    """SPEC-C17.6 with PRD-E3: a fixed search after the budget is passed is still read, so its control character is
    the answer and not `request_too_large`, which comes last in step 1."""
    names = [f'e{number}' for number in range(120)]
    wide = SQLTable(people, [Column(name, field='email_address') for name in names])
    terms = [{'name': 'f', 'term': 'ann'}, {'name': 'g', 'term': 'a\u0007b'.encode().decode('unicode_escape')}]
    response = wide.fetch_sync(request(*names, search={'value': LARGEST_WORDS, 'fixed': terms}), session)
    assert response.errorCode == 'invalid_character'


@pytest.mark.parametrize(
    'shape',
    [
        pytest.param(lambda: wide_request(BUDGET + 1, search='ann'), id='one word over a column too many'),
        pytest.param(lambda: wide_request(BUDGET + 1, search='!ann'), id='a negated word over a column too many'),
        pytest.param(
            lambda: worst_binds_request(one_more=True), id='the most binds the budget allows, and an empty entry'
        ),
    ],
)
def test_a_request_one_condition_over_the_budget_is_refused_before_any_query(
    session: Session, shape: Callable[[], tuple[SQLTable, DTParams]]
):
    """SPEC-C17.2, PRD-C17, PRD-E2: a request of BUDGET + 1 conditions is answered `request_too_large` with nothing
    run, on every database. The first shape counts the words of the global search; the second a negated word, which
    SQLite's depth would refuse at 992 columns, a client-causable failure; the third adds days of lists and ranges
    and an empty entry of a list, so it catches a budget that leaves those kinds out of the count, which SQL Server's
    limit would show only later. It also catches a budget that is counted after a statement has gone out."""
    sent: list[str] = []
    event.listen(session.get_bind(), 'before_cursor_execute', lambda *args: sent.append(args[2]))
    wide, params = shape()
    response = wide.fetch_sync(params, session)
    assert response.errorCode == 'request_too_large'
    assert response.data == []
    assert sent == []


def hooked_wide_request(plain: int, *, search: str, **body: Any) -> tuple[SQLTable, DTParams]:
    """A table of ``plain`` columns that all read `email_address` and a hooked `secret`, and a request whose global
    search of ``search`` covers every one of them."""
    columns = [Column(f'e{number}', field='email_address') for number in range(plain)]
    wide = SQLTable(people, [*columns, Column('secret', search_value=lambda text: f's{text}')])
    return wide, request(*(f'e{number}' for number in range(plain)), 'secret', search={'value': search}, **body)


def test_a_hooked_column_in_the_global_search_is_one_condition_however_many_words(session: Session):
    """SPEC-C17.1, PRD-C17, PRD-D12: two words over 479 columns are 958, a word of a column search is 959, and the
    hooked column's equality is the 960th, where one condition per word would make it 961 and be refused."""
    wide, params = hooked_wide_request(479, search='ann bob', column_search={'e0': {'value': 'ann'}})
    assert wide.fetch_sync(params, session).error is None


def test_a_hooked_column_in_the_global_search_is_counted_in_the_budget(session: Session):
    """SPEC-C17.2, PRD-C17, PRD-D12: two words over 480 columns are exactly BUDGET, and the hooked column's equality
    is the one condition over it, answered `request_too_large`."""
    wide, params = hooked_wide_request(480, search='ann bob')
    assert wide.fetch_sync(params, session).errorCode == 'request_too_large'


def test_the_budget_message_defines_a_condition_and_says_how_to_fix_it(session: Session):
    """SPEC-E4.36, PRD-E4: the reason says what is too large, what counts as a condition and what to change, in the
    words of a person at the table, and quotes neither the search nor a column's name. It catches a reason a user
    cannot act on, or one that echoes the request."""
    wide, params = wide_request(BUDGET + 1, search='ann')
    error = wide.fetch_sync(params, session).error
    assert error == (
        'The request is too large: it holds more than 960 conditions (each search word counts once per column '
        'searched, each selected value and each range once). Search for fewer words, search fewer columns, or select '
        'fewer values.'
    )
    assert 'ann' not in error
    assert 'e0' not in error


@pytest.mark.parametrize(
    ('criteria', 'column_search', 'code'),
    [
        pytest.param(['1', 'abc'], {}, 'request_too_large', id='the budget before a number mistake of step 2'),
        pytest.param(['abc'], {}, 'invalid_number', id='a part with a mistake is not counted'),
        pytest.param(['1'], {'e0': {'value': 'a' * 256}}, 'value_too_long', id='the budget after a mistake of step 1'),
    ],
)
def test_the_budget_is_the_last_mistake_of_step_1(
    session: Session, criteria: list[str], column_search: dict[str, Any], code: str
):
    """SPEC-E3.9, PRD-E3: BUDGET conditions of the global search, `id` out of it, and criteria on `id`. A request over
    the budget is answered with it unless a mistake of step 1 was found first, and before a mistake of step 2; a
    criterion with a mistake is left out of the plan and so is not counted. It catches a budget checked at another
    place in the order, or one that counts a part the plan dropped."""
    wide = SQLTable(people, [Column('id'), *(Column(f'e{number}', field='email_address') for number in range(BUDGET))])
    names = ['id', *(f'e{number}' for number in range(BUDGET))]
    tree = {
        'logic': 'AND',
        'criteria': [{'condition': '=', 'origData': 'id', 'value': [value]} for value in criteria],
    }
    params = request(
        *names,
        flags={'id': {'searchable': False}},
        search={'value': 'ann'},
        column_search=column_search,
        searchBuilder=tree,
    )
    assert wide.fetch_sync(params, session).errorCode == code


class ParameterRecorder:
    """A source that runs nothing: it counts the parameters of each statement as ``dialect`` would send them, in
    ``sent``."""

    def __init__(self, dialect: Dialect, sent: list[int]) -> None:
        self.dialect = dialect
        self.sent = sent

    def execute(self, statement: Any, **_: Any) -> Any:  # execution_options, as a Session takes them
        compiled = statement.compile(dialect=self.dialect, compile_kwargs={'render_postcompile': True})
        self.sent.append(len(compiled.params))
        return self

    def scalar_one(self) -> int:
        return 1  # a row counted, so the page is not past the end and runs (SPEC-C3.4)

    def mappings(self) -> Any:
        return self

    def all(self) -> list[Any]:
        return []


@pytest.mark.parametrize('dialect', [sqlite.dialect, postgresql.dialect, mysql.dialect, mssql.dialect])
@pytest.mark.parametrize(
    ('body', 'conditions'),
    [
        pytest.param({'search': {'value': 'ann'}}, 7, id='a word of the global search, once per column'),
        pytest.param({'search': {'value': '!ann'}}, 7, id='a negated word of the global search'),
        pytest.param({'column_search': {'email': {'value': 'ann'}}}, 1, id='a word of a column search'),
        pytest.param({'column_search': {'name': {'multi_values': list('abcde')}}}, 5, id='five strings'),
        pytest.param({'column_search': {'name': {'multi_values': ['a', '']}}}, 2, id='a string and an empty entry'),
        pytest.param({'column_search': {'age': {'multi_values': list('12345')}}}, 5, id='five numbers'),
        pytest.param(
            {'column_search': {'born': {'multi_values': [f'2024-01-0{day}' for day in range(1, 6)]}}},
            5,
            id='five days of a Date column',
        ),
        pytest.param(
            {'column_search': {'seen': {'multi_values': [f'2024-01-0{day}' for day in range(1, 6)]}}},
            5,
            id='five days of a column that may hold a time',
        ),
        *(
            pytest.param(criterion(column, condition, *values), 1, id=f'{column} {condition}')
            for column, condition, values in [
                ('name', 'contains', ('a',)),
                ('name', '!contains', ('a',)),
                ('name', 'starts', ('a',)),
                ('name', 'ends', ('a',)),
                ('name', '=', ('a',)),
                ('name', '!=', ('a',)),
                ('name', 'null', ()),
                ('name', '!null', ()),
                ('age', '=', ('1',)),
                ('age', '<=', ('1',)),
                ('age', '>', ('1',)),
                ('age', 'between', ('1', '2')),
                ('age', '!between', ('1', '2')),
                ('born', '=', ('2024-01-01',)),
                ('born', '<', ('2024-01-01',)),
                ('born', 'contains', ('2024',)),
                ('seen', 'between', ('2024-01-01', '2024-02-01')),
                ('seen', '!between', ('2024-01-01', '2024-02-01')),
            ]
        ),
    ],
)
def test_a_condition_binds_at_most_two_parameters(
    dialect: Callable[[], Dialect], body: dict[str, Any], conditions: int
):
    """SPEC-C17.4, PRD-C17: the budget counts a condition as one, which holds only while a condition binds at most two
    parameters (a day of a column that may hold a time, a range): the budget times two, and the page's two, must stay
    within SQL Server's 2,100. It catches a new kind of condition, or a change to one, that binds three, which the
    SQL Server leg shows only if the largest request holds that kind."""
    sent: list[int] = []
    source: Any = ParameterRecorder(dialect(), sent)
    table.fetch_sync(request(*ALL, **body), source)
    total, filtered, page = sent
    assert total == 0
    assert 0 < filtered <= 2 * conditions
    assert page == filtered + 2


def test_a_value_the_number_column_cannot_hold_matches_nothing(session: Session):
    """44.6 on a SMALLINT column matches nothing, as it does on every database: a conversion that failed would fail
    the whole query, and one that rounded would find row 2, which holds 45 (a cast to INTEGER on PostgreSQL does)."""
    params = request(*ALL, column_search={'age': {'multi_values': ['31', '44.6']}})
    assert ids(table.fetch_sync(params, session)) == [1, 4]
    alone = request(*ALL, column_search={'age': {'multi_values': ['44.6']}})  # nothing left to compare with
    assert ids(table.fetch_sync(alone, session)) == []


def test_a_value_longer_than_the_string_column_is_not_cut_to_match(session: Session):
    """`name` is VARCHAR(50). Cut to 50 characters this value is 'Bob' and spaces, which SQL Server compares equal to
    'Bob'."""
    params = request(*ALL, column_search={'name': {'multi_values': ['Bob' + ' ' * 47 + 'x']}})
    assert ids(table.fetch_sync(params, session)) == []


def test_an_order_by_the_key_of_a_join_names_the_key_once(session: Session):
    """PRD-O3 on a join, whose columns are named `<table>_<column>`: the tie-breaker must know the key the user
    already orders by. SQL Server refuses a column named twice in an ORDER BY."""
    other = people.alias('other')
    joined = SQLTable(people.join(other, people.c.id == other.c.id), [Column('id', field='dtb_test_people_id')])
    statements: list[str] = []
    event.listen(session.get_bind(), 'before_cursor_execute', lambda *args: statements.append(args[2]))
    assert ids(joined.fetch_sync(request('id', order=[{'column': 0, 'dir': 'desc'}]), session)) == [5, 4, 3, 2, 1]
    assert statements[-1][statements[-1].rindex('ORDER BY') :].count('dtb_test_people.id') == 1


def test_two_columns_on_one_field_are_ordered_by_once(session: Session):
    """SPEC-O8.4 for two declared columns that read the same field: the second entry is the first one's repeat."""
    twice = SQLTable(people, [Column('id'), Column('name'), Column('label', field='name')])
    statements: list[str] = []
    event.listen(session.get_bind(), 'before_cursor_execute', lambda *args: statements.append(args[2]))
    params = request('id', 'name', 'label', order=[{'column': 1, 'dir': 'desc'}, {'column': 2, 'dir': 'asc'}])
    assert len(ids(twice.fetch_sync(params, session))) == 5  # answered: SQL Server refuses a column named twice
    assert statements[-1][statements[-1].rindex('ORDER BY') :].count('dtb_test_people.name') == 1


def test_a_join_works_as_a_source(session: Session):
    other = people.alias('other')
    joined = people.join(other, people.c.age == other.c.age)
    paired = SQLTable(joined, [Column('id', field='dtb_test_people_id'), Column('name', field='other_name')])
    response = paired.fetch_sync(request('id', 'name'), session)
    assert response.recordsTotal == len(session.execute(select(people.c.id).select_from(joined)).all())


def test_ties_are_broken_by_the_primary_key_not_by_storage_order(session: Session):
    tags = Table(
        'dtb_test_tags', MetaData(), SQLColumn('code', String(5), primary_key=True), SQLColumn('kind', String(5))
    )
    tags.create(session.connection())
    session.execute(tags.insert(), [{'code': c, 'kind': 'k'} for c in ('c', 'a', 'b')])  # stored in this order
    tagged = SQLTable(tags, [Column('code'), Column('kind')])
    response = tagged.fetch_sync(request('code', 'kind', order=[{'column': 1, 'dir': 'asc'}]), session)
    assert [row['code'] for row in response.data] == ['a', 'b', 'c']


# -- the declared unique key (PRD-D11, PRD-O3) ---


def keyed(source: Any, columns: list[Column], key: str | tuple[str, ...]) -> SQLTable:
    return SQLTable(source, columns, unique_key=key)


def tags_without_a_key() -> Table:
    """The table of SPEC-O3.5: no primary key, as a reflected view has none."""
    return Table(
        'dtb_test_tags',
        MetaData(),
        SQLColumn('id', Integer),
        SQLColumn('person_id', Integer),
        SQLColumn('tag', String(5)),
    )


def tagged_people() -> tuple[Table, Any, list[Column]]:
    tags = tags_without_a_key()
    joined = people.join(tags, people.c.id == tags.c.person_id)
    columns = [
        Column('id', field='dtb_test_people_id'),
        Column('age', field='dtb_test_people_age'),
        Column('tag_id', field='dtb_test_tags_id'),
    ]
    return tags, joined, columns


def test_a_declared_key_breaks_ties_on_a_join_without_a_primary_key(session: Session):
    """SPEC-O3.5: Ann (1) has two tags and ties with Cy (4) on `age`. The join's SQLAlchemy primary key is
    `people.id` alone, which repeats, so the tie-breaker must be the declared `tag_id`, whatever the storage order."""
    tags, joined, columns = tagged_people()
    tags.create(session.connection())
    rows = [(4, 5), (3, 4), (2, 1), (1, 1)]  # stored in this order: (tag id, person id)
    session.execute(tags.insert(), [{'id': t, 'person_id': p, 'tag': 'x'} for t, p in rows])
    paired = keyed(joined, columns, 'tag_id')

    def tag_ids(direction: str) -> list[Any]:
        response = paired.fetch_sync(request('id', 'age', 'tag_id', order=[{'column': 1, 'dir': direction}]), session)
        return [row['tag_id'] for row in response.data]

    assert tag_ids('asc') == [1, 2, 3, 4]
    assert tag_ids('desc') == [4, 3, 2, 1]


def test_a_key_of_several_columns_follows_the_first_entrys_direction(session: Session):
    """SPEC-D11.4: ties on `active` are broken by `team`, then `id`, in the direction `active` runs. The declared key
    wins over the primary key (v1.2.0's spec/README.md, "Declared key"): Ann (red, 1) and Cy (green, 4) tie on
    `active`, and `team` puts Cy first ascending, which the primary key `id` would not. Bob (2) and Dee (5) tie on
    `team` as well, so only the second name of the key tells them apart."""
    several = keyed(people, [Column('id'), Column('active'), Column('team')], ('team', 'id'))
    for direction, expected in (('asc', [3, 2, 5, 4, 1]), ('desc', [1, 4, 5, 2, 3])):
        params = request('id', 'active', 'team', order=[{'column': 1, 'dir': direction}])
        assert ids(several.fetch_sync(params, session)) == expected


def composite() -> Table:
    return Table(
        'dtb_test_tags',
        MetaData(),
        SQLColumn('a', Integer, primary_key=True),
        SQLColumn('b', Integer, primary_key=True),
        SQLColumn('c', String(5)),
    )


@pytest.mark.parametrize(
    ('key', 'expected'),
    [
        (('a', 'b'), [(1, 1), (1, 2), (2, 1)]),
        (('b', 'a'), [(1, 1), (2, 1), (1, 2)]),  # the constraint's order, not the columns' or the alphabet's
    ],
)
def test_a_composite_primary_key_of_the_source_breaks_ties_in_key_order(
    session: Session, key: tuple[str, str], expected: list[tuple[int, int]]
):
    """SPEC-D11.4, PRD-O3: with no declared key, the source's own primary key breaks ties on `c`, in the order of its
    constraint and in the direction `c` runs. The rows are inserted as (1, 2), (1, 1), (2, 1) and each case runs both
    directions. Where tied rows come back in the same order whichever way `c` runs (seen: insertion order on SQLite,
    key order under a clustered key on MySQL and SQL Server), a key cut to its first column fails one of the two
    directions, since the expected order flips; elsewhere it may pass both. A key read in another order fails both
    directions on every database, because the full key is unique."""
    source = Table(
        'dtb_test_tags',
        MetaData(),
        SQLColumn('a', Integer),
        SQLColumn('b', Integer),
        SQLColumn('c', String(5)),
        PrimaryKeyConstraint(*key),
    )
    source.create(session.connection())
    session.execute(source.insert(), [{'a': a, 'b': b, 'c': 'x'} for a, b in ((1, 2), (1, 1), (2, 1))])
    keyed_by_the_source = SQLTable(source, [Column('a'), Column('b'), Column('c')])
    for direction, rows in (('asc', expected), ('desc', expected[::-1])):
        params = request('a', 'b', 'c', order=[{'column': 2, 'dir': direction}])
        response = keyed_by_the_source.fetch_sync(params, session)
        assert [(row['a'], row['b']) for row in response.data] == rows


def part_of_a_composite_key() -> Any:
    source = composite()
    return select(source.c.a, source.c.c).subquery()


def join_of_part_of_a_composite_key() -> Any:
    """A subquery that selects only `a` of the key (a, b), inside a join: the join's reduced key holds `a` and the
    other table's key, which two rows of the subquery can share."""
    source = composite()
    part = select(source.c.a, source.c.c).subquery('part')
    other = Table('dtb_test_people', MetaData(), SQLColumn('id', Integer, primary_key=True))
    return part.join(other, part.c.a == other.c.id)


def subquery_over_a_join_with_a_table_without_a_key() -> Any:
    """Only the keyed table's column is selected, so SQLAlchemy reports its key: but each person repeats once for
    every tag the other table holds for them."""
    _, joined, _ = tagged_people()
    return select(people.c.id).select_from(joined).subquery()


def subquery_of_no_table() -> Any:
    return select(literal_column('1').label('one')).subquery()


def union_of_a_table_with_itself() -> Any:
    """SQLAlchemy reports the first branch's key for the union, and every id now shows twice."""
    return union_all(select(people.c.id), select(people.c.id)).subquery()


def subquery_over_a_union() -> Any:
    return select(union_of_a_table_with_itself()).subquery()


def subquery_over_a_join_of_a_union() -> Any:
    union = union_of_a_table_with_itself()
    return select(union.c.id).select_from(union.join(people, union.c.id == people.c.id)).subquery()


def alias_of_a_union() -> Any:
    return union_of_a_table_with_itself().alias('again')


def self_join_keeping_one_key() -> Any:
    """Each person beside every person of their team: the source keeps the first side's key alone, which repeats once
    for every teammate (#528: an alias read as its table, whose key was kept)."""
    other = people.alias('other')
    joined = people.join(other, other.c.team == people.c.team)
    return select(people.c.id, people.c.name).select_from(joined).subquery()


def join_of_a_table_valued_function() -> Any:
    """One row per element of each person's JSON list: a table-valued function has no key (#528: it was not counted)."""
    elements = func.json_each(people.c.name).table_valued('value')
    return select(people.c.id, elements.c.value).select_from(people.join(elements, true())).subquery()


def join_of_values() -> Any:
    """Each person once per row of a VALUES list, which has no key."""
    listed = sql_values(SQLColumn('n', Integer), name='listed').data([(1,), (2,)])
    return select(people.c.id, listed.c.n).select_from(people.join(listed, true())).subquery()


@pytest.mark.parametrize(
    'make_source',
    [
        tags_without_a_key,  # a table, or a reflected view
        lambda: tagged_people()[1],  # a join of a table without a key
        lambda: select(tags_without_a_key().c.id).subquery(),
        part_of_a_composite_key,  # SPEC-D11.3
        join_of_part_of_a_composite_key,  # SPEC-D11.3, under a join too
        subquery_over_a_join_with_a_table_without_a_key,  # SPEC-D11.2: a key is reported, and repeats
        subquery_of_no_table,  # SPEC-D11.2: no table, so no key at all
        union_of_a_table_with_itself,  # SPEC-D11.3: a key is reported, and repeats
        subquery_over_a_union,  # SPEC-D11.3: the union is found inside another subquery too
        subquery_over_a_join_of_a_union,  # SPEC-D11.3: and on a side of a join under it
        alias_of_a_union,
        self_join_keeping_one_key,  # SPEC-D11.3: the alias's key is not kept
        join_of_a_table_valued_function,  # SPEC-D11.2
        join_of_values,  # SPEC-D11.2
        lambda: self_join_keeping_one_key().alias('again'),  # SPEC-D11.3: found under an alias of the subquery too
    ],
    ids=[
        'table',
        'join',
        'subquery',
        'part-of-a-composite-key',
        'join-of-part-of-a-composite-key',
        'subquery-over-a-join-with-a-table-without-a-key',
        'subquery-of-no-table',
        'union',
        'subquery-over-a-union',
        'subquery-over-a-join-of-a-union',
        'alias-of-a-union',
        'self-join-keeping-one-key',
        'join-of-a-table-valued-function',
        'join-of-values',
        'alias-of-a-self-join',
    ],
)
def test_a_source_that_has_no_unique_key_needs_one_declared(make_source: Callable[[], Any]):
    """SPEC-D11.2, SPEC-D11.3: SQLAlchemy reports no key, a part of one, or one that a union repeats, and the
    tie-breaker would not be unique. The message names the fix."""
    source = make_source()
    first = next(iter(source.columns.keys()))  # a join keys its columns `<table>_<column>`
    with pytest.raises(SchemaError, match=r'unique_key='):
        SQLTable(source, [Column(first)])
    keyed(source, [Column(first)], first)  # declared, it is accepted


def test_a_source_with_its_whole_primary_key_needs_no_declared_key():
    """SPEC-D11.2, SPEC-D11.3: the check is not a blanket ban on subqueries, joins or unions. A join on the key of both
    tables keeps one of the two columns (SQLAlchemy reduces them as equal), and is unique all the same; a union that
    only filters, in a `WHERE`, shows each row once, and so does an alias that only filters (#528's check of an
    alias as a table of its own is on the path the rows come from)."""
    source = composite()
    SQLTable(source, [Column('a')])
    SQLTable(select(source.c.a, source.c.b).subquery(), [Column('a')])
    other = Table('dtb_test_tags', MetaData(), SQLColumn('id', Integer, primary_key=True))
    SQLTable(people.join(other, people.c.id == other.c.id), [Column('id', field='dtb_test_people_id')])
    filtered = select(people).where(people.c.id.in_(union_of_a_table_with_itself().select())).subquery()
    SQLTable(filtered, [Column('id')])
    SQLTable(people.alias('again'), [Column('id')])
    SQLTable(select(aliased(MappedPerson)).subquery(), [Column('id')])  # an ORM entity's alias, annotated
    again = people.alias('again')
    SQLTable(select(people).where(people.c.id.in_(select(again.c.id))).subquery(), [Column('id')])  # filters only
    other = people.alias('other')
    both = select(people.c.id, other.c.id.label('other_id')).select_from(
        people.join(other, other.c.team == people.c.team)
    )
    SQLTable(both.subquery(), [Column('id')])


@pytest.mark.parametrize('key', ['nope', ('a', 'nope')])  # `()`: the test below
def test_a_unique_key_the_source_cannot_use_is_a_schema_error(key: str | tuple[str, ...]):
    """SPEC-D11.1: the key must name a declared column."""
    with pytest.raises(SchemaError, match='unique_key'):
        keyed(composite(), [Column('a'), Column('c')], key)


@pytest.mark.parametrize(
    ('key', 'said'),
    [
        ('', "unique_key='' names no column"),
        ((), 'unique_key=() names no column'),
        (('a', ' '), "unique_key names ' ', which no declared column has"),
    ],
)
def test_an_empty_or_blank_unique_key_says_what_was_written(key: str | tuple[str, ...], said: str):
    """SPEC-D11.2: `''` was reported as naming an unknown column of no name, and a blank name could not be read."""
    with pytest.raises(SchemaError) as raised:
        keyed(composite(), [Column('a'), Column('c')], key)
    assert said in str(raised.value)


def test_a_form_encoded_multi_values_list_is_read(session: Session):
    """The only request that sends ``multi_values`` as a form does (``...[multi_values][]``): were the key dropped or
    read as no list, this global search would be idle and answered."""
    params = parse_request([('columns[0][data]', 'name'), ('search[multi_values][]', 'Bob')])
    refused(table.fetch_sync(params, session))


# -- the bounds of every value (PRD-F14), answered with their own codes (PRD-E2, PRD-E3) ---

SEVENTEEN = ' '.join(f'q{number}' for number in range(17))  # distinct, so an echo of any word shows
OVER_THE_BOUNDS: list[tuple[dict[str, Any], str]] = [
    ({'column_search': {'age': {'value': '1' * 256}}}, 'value_too_long'),  # SQL searches a number's text
    ({'column_search': {'name': {'multi_values': ['a', 'b' * 256]}}}, 'value_too_long'),
    ({'column_search': {'born': {'multi_values': ['2024-01-01', '1' * 256]}}}, 'value_too_long'),
    ({'column_search': {'name': {'value': f'^(a|{"b" * 256})$', 'regex': True}}}, 'value_too_long'),
    (criterion('name', '=', 'a' * 256), 'value_too_long'),
    (criterion('name', 'contains', 'a' * 256), 'value_too_long'),
    (criterion('name', 'starts', 'a' * 256), 'value_too_long'),
    (criterion('age', '=', '1' * 256), 'value_too_long'),
    # SPEC-F14.4: the length comes before the number is read, so no `invalid_number` and no conversion: Python refuses
    # an int of more than 4,300 digits, and a long run of zeros costs a parse
    (criterion('age', '=', '1' * 4301), 'value_too_long'),
    (criterion('age', '=', '0' * 5000), 'value_too_long'),
    (criterion('age', 'between', '1', '2' * 256), 'value_too_long'),
    (criterion('born', '=', '2024-01-01' + ' ' * 250), 'value_too_long'),
    (criterion('born', 'contains', '2024' + ' ' * 252), 'value_too_long'),
    # the length comes before the name: `active` is no column of this table
    (criterion('active', '=', 'true' + ' ' * 252), 'value_too_long'),
    # PRD-E3: step 1 comes before every step it hides, in the same part of the request as in another
    (criterion('age', '=', 'x' * 300), 'value_too_long'),  # no number, and too long
    (criterion('born', '=', '2024-13-01' + ' ' * 250), 'value_too_long'),
    ({'search': {'value': SEVENTEEN, 'regex': True}}, 'too_many_words'),
    ({'column_search': {'extra': {'value': SEVENTEEN}}}, 'too_many_words'),  # no column to lift the cap
    ({'column_search': {'name': {'value': ' '.join(['abcdefghij'] * 30)}}}, 'value_too_long'),  # 30 words, length first
    # PRD-E3, within one filter: a control character in any value, then the length of any value
    ({'column_search': {'name': {'multi_values': ['a' * 256, 'b\x01']}}}, 'invalid_character'),
    (criterion('age', 'between', '1' * 256, '2\x01'), 'invalid_character'),
    ({'search': {'value': 'a' * 256, 'multi_values': ['x']}}, 'value_too_long'),
    ({'column_search': {'extra': {'value': 'a' * 256}}}, 'value_too_long'),  # not a name the server declares
    ({'column_search': {'name': {'value': 'a' * 256, 'multi_values': ['x']}}}, 'value_too_long'),
    ({'search': {'value': 'a' * 256 + '\x00'}}, 'invalid_character'),
    ({'search': {'value': ' '.join(['abcdefghij'] * 30)}}, 'value_too_long'),  # 30 words too, and the length first
    (
        {'search': {'value': SEVENTEEN}, 'column_search': {'name': {'value': 'a' * 256}}},
        'too_many_words',
    ),  # reading order
    ({'search': {'value': 'a' * 256}, **criterion('age', '=', 'abc')}, 'value_too_long'),
]


@pytest.mark.parametrize(('body', 'code'), OVER_THE_BOUNDS)
def test_a_value_over_the_bounds_is_refused_with_its_code_and_echoes_nothing(
    session: Session, body: dict[str, Any], code: str
):
    """PRD-F14, PRD-E3 (SPEC-F14.1, SPEC-F14.2, SPEC-F14.3, SPEC-F14.4, SPEC-F14.5, SPEC-E3.2): the same refusal for
    every kind of value and part of the request, with a text that holds none of what was sent."""
    names = (*ALL, 'extra') if 'extra' in str(body) else ALL
    message = refused(table.fetch_sync(request(*names, **body), session), code)
    assert not any(sent in message for sent in ('aaa', 'bbb', 'xxx', 'abc', '111', *SEVENTEEN.split()))


@pytest.mark.parametrize(
    'body',
    [
        {'column_search': {'name': {'value': 'a' * 255}}},
        {'column_search': {'name': {'multi_values': ['a', 'b' * 255]}}},
        {'column_search': {'name': {'value': f'^(a|{"b" * 255})$', 'regex': True}}},
        criterion('name', '=', 'a' * 255),
        criterion('name', 'contains', 'a' * 255),
        criterion('name', 'starts', 'a' * 255),
        criterion('age', '=', '0' * 255),  # 255 digits, a number the column holds
        criterion('age', 'between', '1', '0' * 252 + '100'),  # the second value is 255 characters, and 100
        criterion('born', '=', '2024-01-01' + ' ' * 245),
        criterion('age', 'null', '1' * 300),  # a value the condition does not read is not measured
    ],
)
def test_a_value_within_the_bounds_is_answered(session: Session, body: dict[str, Any]):
    """SPEC-F14.4: the bound is at 255 code points, not below."""
    assert table.fetch_sync(request(*ALL, **body), session).error is None


@pytest.mark.parametrize(('padding', 'code'), [(251, None), (252, 'value_too_long')])
def test_a_boolean_value_is_measured_at_255_code_points(session: Session, padding: int, code: str | None):
    """SPEC-F14.4: `true` and its padding are 255 characters and are read as `true`; one more is too long. The boolean
    column is declared here, which the bounds table above does not do."""
    response = flagged.fetch_sync(request(*FLAGGED, **criterion('active', '=', 'true' + ' ' * padding)), session)
    if code is None:
        assert ids(response) == [1, 4]
    else:
        refused(response, code)


def test_a_surplus_value_is_not_measured_and_stays_the_mistake_it_is(session: Session):
    """PRD-F14, PRD-F36: only the values a condition reads are measured."""
    refused(table.fetch_sync(request(*ALL, **criterion('name', '=', 'Bob', 'a' * 300)), session))


@pytest.mark.parametrize(
    ('body', 'code', 'text'),
    [
        (
            {'search': {'value': 'a' * 256}},
            'value_too_long',
            'The search text holds more than 255 characters. Shorten it to at most 255.',
        ),
        (
            {'column_search': {'name': {'value': 'a' * 256}}},
            'value_too_long',
            'The search on "name" holds more than 255 characters. Shorten it to at most 255.',
        ),
        (
            {'column_search': {'name': {'multi_values': ['a' * 256]}}},
            'value_too_long',
            'A value in the filter on "name" holds more than 255 characters. Shorten each value to at most 255.',
        ),
        (
            criterion('name', '=', 'a' * 256),
            'value_too_long',
            'A value in the filter on "name" holds more than 255 characters. Shorten each value to at most 255.',
        ),
        (
            {'search': {'value': SEVENTEEN}},
            'too_many_words',
            'The search text holds more than 16 words. Search for at most 16 words.',
        ),
        (
            {'column_search': {'name': {'value': SEVENTEEN}}},
            'too_many_words',
            'The search on "name" holds more than 16 words. Search for at most 16 words.',
        ),
    ],
)
def test_the_text_of_each_bound_names_the_condition_and_the_fix(
    session: Session, body: dict[str, Any], code: str, text: str
):
    """SPEC-E4.30: each text is fixed, names only a declared column, and says what to shorten."""
    assert refused(table.fetch_sync(request(*ALL, **body), session), code) == text


def test_words_are_not_counted_on_a_boolean_column(session: Session):
    """PRD-F14: a boolean's value is one value to read, not words, so 17 of them are no `too_many_words` but the
    value that is no boolean (PRD-E3 (4))."""
    flags = SQLTable(people, [Column('id'), Column('active')])
    response = flags.fetch_sync(request('id', 'active', column_search={'active': {'value': SEVENTEEN}}), session)
    assert refused(response) == 'The filter on "active" needs true or false (1 or 0 also work).'


# -- column declaration (PRD-D1 to PRD-D11, PRD-D13, PRD-D21) ---


@pytest.mark.parametrize('names', [('team', 'id'), ('id',), tuple(reversed(ALL))], ids=['subset', 'one', 'reversed'])
def test_a_request_naming_some_columns_gets_rows_with_every_declared_column(session: Session, names: tuple[str, ...]):
    """SPEC-D1.1: the request may name the declared columns in any order or only some; each row holds them all."""
    rows = table.fetch_sync(request(*names), session).data
    assert [row['id'] for row in rows] == [1, 2, 3, 4, 5]
    assert all(set(row) == set(ALL) for row in rows)


def test_a_request_with_no_columns_search_or_order_answers_every_row(session: Session):
    """SPEC-D1.3: nothing is asked of the columns, so every row comes, and filtered equals total."""
    response = table.fetch_sync(parse_request({'draw': 1, 'start': 0, 'length': 10}), session)
    assert (response.recordsTotal, response.recordsFiltered) == (5, 5)
    assert ids(response) == [1, 2, 3, 4, 5]
    assert all(set(row) == set(ALL) for row in response.data)


def test_a_renamed_column_is_searched_by_its_stored_field_and_reaches_the_client_by_its_name(session: Session):
    """SPEC-D2.1: `email` reads `email_address`: a search on it finds Cy, and the row has `email` and never the field."""
    response = table.fetch_sync(request(*ALL, column_search={'email': {'value': 'cy@'}}), session)
    assert ids(response) == [4]
    assert response.data[0]['email'] == 'cy@example.org'
    assert 'email_address' not in response.data[0]


def test_the_declared_type_decides_the_comparison(session: Session):
    """SPEC-D3.1: `<` on `age` (a number) compares numbers, and on `name` (a string) is refused."""
    assert ids(table.fetch_sync(request(*ALL, **criterion('age', '<', '40')), session)) == [1, 4]
    refused(table.fetch_sync(request(*ALL, **criterion('name', '<', 'm')), session))


def test_a_column_declared_unsearchable_is_left_out_of_every_search(session: Session):
    """SPEC-D4.1: with `name` unsearchable, the global search does not find Ann through it and a column search on it is
    refused."""
    unsearchable = SQLTable(people, [Column('id'), Column('name', searchable=False), Column('team')])
    assert ids(unsearchable.fetch_sync(request('id', 'name', 'team', search={'value': 'ann'}), session)) == []
    refused(unsearchable.fetch_sync(request('id', 'name', column_search={'name': {'value': 'ann'}}), session))


def test_a_column_search_on_an_undeclared_name_is_refused_with_a_value_and_answered_without_one(session: Session):
    """SPEC-D6.1."""
    assert ids(table.fetch_sync(request(*ALL, 'extra'), session)) == [1, 2, 3, 4, 5]
    refused(table.fetch_sync(request(*ALL, 'extra', column_search={'extra': {'value': 'x'}}), session))


def test_a_criterion_on_an_undeclared_name_is_refused_at_any_depth_beside_a_matching_one(session: Session):
    """SPEC-D6.2: in a nested group, in an OR group, next to a criterion that matches rows."""
    tree = {
        'logic': 'OR',
        'criteria': [
            {'condition': '=', 'origData': 'name', 'value': ['Ann']},
            {'logic': 'AND', 'criteria': [{'condition': '=', 'origData': 'secret', 'value': ['s1']}]},
        ],
    }
    refused(table.fetch_sync(request(*ALL, searchBuilder=tree), session))


class Hook:
    """A hook object that keeps what it was called with, and is true or false as a bool as it is told."""

    def __init__(self, true: bool) -> None:
        self.true = true
        self.seen: list[str] = []

    def __call__(self, text: str) -> str:
        self.seen.append(text)
        return f'enc:{text}'

    def __bool__(self) -> bool:
        return self.true


@pytest.mark.parametrize('true', [True, False], ids=['hook', 'hook-false-as-a-bool'])
def test_a_column_search_calls_the_hook_once_with_what_was_typed(session: Session, tags: Table, true: bool):
    """SPEC-D9.1: `Alpha` reaches the hook once, and matches the stored `enc:Alpha`. A hook object that is false as a
    bool was skipped, and `Alpha` compared as typed."""
    hook = Hook(true)
    hooked = SQLTable(tags, [Column('id'), Column('secret', search_value=hook)])
    assert ids(hooked.fetch_sync(request('id', 'secret', column_search={'secret': {'value': 'Alpha'}}), session)) == [1]
    assert hook.seen == ['Alpha']


def test_a_column_over_an_expression_is_ordered_and_searched_by_it(session: Session, tags: Table):
    """SPEC-D10.1: a column over `-id` is ordered as the database orders that expression, which is not the order of the
    key on any database (a collation would decide for `lower(kind)`, and PostgreSQL's and SQL Server's order it as
    `kind`); a search on one over `lower(kind)` finds `red` in every case."""
    over = SQLTable(
        select(tags.c.id, (-tags.c.id).label('neg'), func.lower(tags.c.kind).label('low')).subquery(),
        [Column('id'), Column('neg'), Column('low')],
    )
    ordered = ids(over.fetch_sync(request('id', 'neg', 'low', order=[{'column': 1, 'dir': 'asc'}]), session))
    by_database = [row.id for row in session.execute(select(tags.c.id).order_by(-tags.c.id))]
    assert ordered == by_database
    assert ordered != sorted(ordered)  # the key's own order, which an order that was ignored would give
    found = over.fetch_sync(request('id', 'neg', 'low', column_search={'low': {'value': 'red'}}), session)
    assert ids(found) == [1, 2, 4]


def test_a_column_declared_without_the_fold_still_searches_ignoring_case(session: Session, cased: SQLTable):
    """SPEC-D21.3: `contains` `RED` on `plain` (`fold_case=False`) finds `red`, `reddish` and `RED`, as on `kind`."""
    for column in ('plain', 'kind'):
        assert ids(cased.fetch_sync(request(*CASED, **criterion(column, 'contains', 'RED')), session)) == [1, 2, 4]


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


def test_a_join_and_a_subquery_are_tables_too(session: Session, tags: Table):
    """SPEC-A7.1: a join of `people` to the rows of `dtb_test_tags` whose size is LARGE, its columns named
    `<table>_<column>`, answers the two people it joins; a table over the subquery of the red people answers them."""
    joined = people.join(tags, and_(people.c.id == tags.c.id, tags.c.size == 'LARGE'))
    over_join = SQLTable(
        joined, [Column('id', field='dtb_test_people_id'), Column('name', field='dtb_test_people_name')]
    )
    assert ids(over_join.fetch_sync(request('id', 'name'), session)) == [2, 5]
    reds = select(people).where(people.c.team == 'red').subquery()
    assert ids(SQLTable(reds, [Column('id'), Column('team')]).fetch_sync(request('id', 'team'), session)) == [1, 3]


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


def test_a_start_past_a_stored_total_still_runs_its_page(session: Session):
    """SPEC-C3.4: an unfiltered request's filtered count is the total, which a total cache may hold from before
    rows were added: the page runs, so the rows that are there are shown."""
    cached = SQLTable(people, COLUMNS, total_cache=TotalCache(ttl=math.inf))
    statements: list[str] = []
    event.listen(session.get_bind(), 'before_cursor_execute', lambda *args: statements.append(args[2]))
    _ = cached.fetch_sync(request(*ALL), session)
    response = cached.fetch_sync(request(*ALL, start=5, length=10), session)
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


EVE = {'id': 6, 'name': 'Eve', 'team': 'red', 'secret': 's6'}


def test_a_cached_total_answers_both_counts_of_an_unfiltered_request_and_no_count_runs(session: Session):
    """SPEC-C8.4: the first request counts once and caches it; after row 6 is inserted the same request runs only the
    page and answers 5 and 5, the two stale together. Catches a filtered count run beside a cached total (a sixth row
    counted under a total of 5, or a count the cache was meant to save), and a first request that counts twice."""
    statements: list[str] = []
    event.listen(session.get_bind(), 'before_cursor_execute', lambda *args: statements.append(args[2]))
    cached = SQLTable(people, COLUMNS, total_cache=TotalCache(ttl=60))
    first = cached.fetch_sync(request(*ALL), session)
    ran_first = counts_then_page(statements)
    session.execute(people.insert(), EVE)
    statements.clear()
    second = cached.fetch_sync(request(*ALL), session)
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
    first = await cached.fetch(request(*ALL), async_session)
    ran_first = counts_then_page(statements)
    await async_session.execute(people.insert(), EVE)
    statements.clear()
    second = await cached.fetch(request(*ALL), async_session)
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
    cached.fetch_sync(request(*ALL), session)
    session.execute(people.insert(), EVE)
    statements.clear()
    response = cached.fetch_sync(every_row(5), session)
    refused(response, 'page_out_of_range')
    ran_all = counts_then_page(statements)
    statements.clear()
    after = cached.fetch_sync(request(*ALL), session)
    assert [(response.recordsTotal, response.recordsFiltered), (after.recordsTotal, after.recordsFiltered)] == [
        (6, 6), (6, 6),
    ]  # fmt: skip
    assert (ran_all, counts_then_page(statements)) == ([True], [False])


async def test_the_async_fetch_counts_all_rows_always_and_caches_that_count(async_session: AsyncSession):
    """SPEC-C8.5 through `fetch`, which decides on its own lines whether to read the cache."""
    statements: list[str] = []
    event.listen(async_session.get_bind(), 'before_cursor_execute', lambda *args: statements.append(args[2]))
    cached = SQLTable(people, COLUMNS, total_cache=TotalCache(ttl=60))
    await cached.fetch(request(*ALL), async_session)
    await async_session.execute(people.insert(), EVE)
    statements.clear()
    response = await cached.fetch(every_row(5), async_session)
    refused(response, 'page_out_of_range')
    ran_all = counts_then_page(statements)
    statements.clear()
    after = await cached.fetch(request(*ALL), async_session)
    assert [(response.recordsTotal, response.recordsFiltered), (after.recordsTotal, after.recordsFiltered)] == [
        (6, 6), (6, 6),
    ]  # fmt: skip
    assert (ran_all, counts_then_page(statements)) == ([True], [False])


def test_a_cached_total_is_counted_once_between_two_requests_within_the_ttl(session: Session):
    """SPEC-C14.1: with a search the total is a count of its own; the second request runs the filtered count and the
    page only, and both answer the same total."""
    statements: list[str] = []
    event.listen(session.get_bind(), 'before_cursor_execute', lambda *args: statements.append(args[2]))
    cached = SQLTable(people, COLUMNS, total_cache=TotalCache(ttl=60))
    first = cached.fetch_sync(request(*ALL, search={'value': 'red'}), session)
    ran_first = len([s for s in statements if 'dtb_test_people' in s])
    second = cached.fetch_sync(request(*ALL, search={'value': 'red'}), session)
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
    first = await cached.fetch(request(*ALL, search={'value': 'red'}), async_session)
    ran_first = len([s for s in statements if 'dtb_test_people' in s])
    second = await cached.fetch(request(*ALL, search={'value': 'red'}), async_session)
    ran_second = len([s for s in statements if 'dtb_test_people' in s]) - ran_first
    assert (first.recordsTotal, second.recordsTotal) == (5, 5)
    assert (ran_first, ran_second) == (3, 2)  # total, filtered count, page; then the last two


@pytest.mark.usefixtures('no_full_collection')
def test_the_cached_total_is_counted_again_after_the_ttl(session: Session):
    """SPEC-C14.2: a row inserted at once is not seen; a request after the TTL (0.3 s, waited out) counts again."""
    cached = SQLTable(people, COLUMNS, total_cache=TotalCache(ttl=0.3))
    params = request(*ALL, search={'value': 'red'})
    assert cached.fetch_sync(params, session).recordsTotal == 5
    session.execute(people.insert(), {'id': 6, 'name': 'Eve', 'team': 'red', 'secret': 's6'})
    assert cached.fetch_sync(params, session).recordsTotal == 5
    time.sleep(0.35)
    assert cached.fetch_sync(params, session).recordsTotal == 6


def _bounded_asker(session: Session, cache: TotalCache) -> Callable[[int], tuple[int, int]]:
    """Asks the table whose base filter is `id <= bound` (a total of `bound`) over the shared cache, and answers its
    `recordsTotal` and the statements the request ran: 3 on a miss (total, filtered count, page), 2 on a hit."""
    statements: list[str] = []
    event.listen(session.get_bind(), 'before_cursor_execute', lambda *args: statements.append(args[2]))

    def ask(bound: int) -> tuple[int, int]:
        before = len([s for s in statements if 'dtb_test_people' in s])
        table_for_bound = SQLTable(people, COLUMNS, base_filter=people.c.id <= bound, total_cache=cache)
        response = table_for_bound.fetch_sync(request(*ALL, search={'value': 'red'}), session)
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
    the cache holds 10,000 totals (PRD-C14 states the number)."""
    for bound in (0, -1):
        with pytest.raises(ValueError, match='max_entries'):
            TotalCache(max_entries=bound)
    assert TotalCache().max_entries == 10_000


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
        with pytest.raises(TypeError, match=bound):
            cache(**{bound: value})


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
            totals.append(cached.fetch_sync(request(*ALL, search={'value': 'red'}), database_session).recordsTotal)
        engine.dispose()
    assert totals == [4, 2]


@pytest.mark.parametrize(
    ('shape', 'namespace', 'shared'),
    [
        ('two engines of one URL', 'people', True),  # as processes sharing a store do, under the app's name
        ('two engines of one URL', None, False),  # nothing is shared that the app did not name: a URL may mislead
        ('one engine of a creator', None, True),  # one engine keeps its key across its requests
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
    answered for the 2 rows of `other`. The map is part of the key."""
    main = create_engine(f'sqlite:///{tmp_path / "main.db"}')

    @event.listens_for(main, 'connect')
    def attach(connection: Any, _: Any) -> None:  # the test's own engine: a second schema on every connection
        connection.execute(f"ATTACH DATABASE '{tmp_path / 'other.db'}' AS other")

    people.metadata.create_all(main)
    with main.begin() as connection:
        connection.execute(people.insert(), ROWS[:4])
        connection.execute(text(f'CREATE TABLE other.{people.name} AS SELECT * FROM {people.name} WHERE id <= 2'))  # noqa: S608  # the test's own table names
    cached = SQLTable(people, COLUMNS, total_cache=TotalCache(ttl=60))
    params = request(*ALL, search={'value': 'red'})
    totals = []
    for engine in (main, main.execution_options(schema_translate_map={None: 'other'})):
        with Session(engine) as database_session:
            totals.append(cached.fetch_sync(params, database_session).recordsTotal)
    assert totals == [4, 2]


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
                cached.fetch_sync(request(*ALL, search={'value': 'red'}), mapped)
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
            totals.append(cached.fetch_sync(params, database_session).recordsTotal)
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
            totals.append((await cached.fetch(params, database_session)).recordsTotal)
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
        before = cached.fetch_sync(params, database_session).recordsTotal
    with seeded.begin() as connection:
        connection.execute(people.insert(), ROWS[4:6])
    with Session(engine.execution_options(isolation_level='SERIALIZABLE')) as database_session:
        after = cached.fetch_sync(params, database_session).recordsTotal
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
            response = await cached.fetch(request(*ALL, search={'value': 'red'}), connection)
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
    built.fetch_sync(request(*ALL, search={'value': 'red'}), session)
    assert _listeners(*targets) == before


# -- ColumnControl's per-column search and list (PRD-F45) --------------------------------------------------------------


def _found(*, flags: dict[str, dict[str, Any]], session: Session, using: SQLTable = table, **body: Any) -> list[Any]:
    return sorted(ids(using.fetch_sync(request(*ALL, flags=flags, **body), session)))


def _refusal(*, flags: dict[str, dict[str, Any]], session: Session, using: SQLTable = table, **body: Any) -> str:
    response = using.fetch_sync(request(*ALL, flags=flags, **body), session)
    assert response.errorCode is not None
    return response.errorCode


def test_columncontrol_contains_gives_the_rows_of_a_column_search(session: Session):
    """SPEC-F45.2: the control's own `contains` is the column search it sits beside (PRD-F2): the same words, the same
    rows, on a column of text, of numbers and of days."""
    for column, words in (('name', 'an'), ('team', 'RED'), ('age', '31'), ('born', '2001')):
        plain = sorted(ids(table.fetch_sync(request(*ALL, column_search={column: {'value': words}}), session)))
        assert plain
        assert _found(flags=columncontrol(column, 'contains', words), session=session) == plain


@pytest.mark.parametrize(
    ('column', 'logic', 'value', 'expected'),
    [
        ('team', 'equal', 'RED', [1, 3]),
        ('team', 'notEqual', 'red', [2, 4, 5]),
        ('team', 'starts', 'bl', [2, 5]),
        ('team', 'ends', 'en', [4]),
        ('team', 'notContains', 'lu', [1, 3, 4]),
        ('email', 'empty', '', [2, 3]),
        ('email', 'notEmpty', '', [1, 4, 5]),
    ],
)
def test_columncontrol_logics_answer_as_the_searchbuilder_condition_they_name(
    session: Session, column: str, logic: str, value: str, expected: list[int]
):
    """SPEC-F45.3, SPEC-F45.4: `equal`, `notEqual`, `starts`, `ends`, `notContains` and `empty` give the rows of `=`,
    `!=`, `starts`, `ends`, `!contains` and `null`, and `notEmpty` those of `!null`: a NULL and the empty text are both
    empty on SQL (PRD-F26)."""
    conditions = {'equal': '=', 'notEqual': '!=', 'notContains': '!contains', 'empty': 'null', 'notEmpty': '!null'}
    flags = columncontrol(column, logic, value)
    assert _found(flags=flags, session=session) == expected
    as_criterion = criterion(column, conditions.get(logic, logic), *([value] if value else []))
    assert _found(flags={}, session=session, **as_criterion) == expected


def test_a_columncontrol_list_answers_as_a_list_of_exact_values(session: Session):
    """SPEC-F45.5: a list of values is the exact values of `multi_values` (PRD-F20), the empty entry meaning empty."""
    assert _found(flags=columncontrol_list('team', ['RED', 'green']), session=session) == [1, 3, 4]
    assert _found(flags=columncontrol_list('email', ['', 'ann@example.org']), session=session) == [1, 2, 3]


def test_a_plain_search_a_columncontrol_search_and_a_list_on_one_column_all_apply(session: Session):
    """SPEC-F45.6: three filters of one column are ANDed; PRD-F39 refuses a value beside a list in one search, not
    across them."""
    flags = {'name': {'search': {'value': 'an', 'regex': False}, **columncontrol('name', 'starts', 'anna')['name']}}
    assert _found(flags=flags, session=session) == [3]
    search = columncontrol('team', 'notEqual', 'blue')['team']['columnControl']['search']
    both = {'team': {'columnControl': {'search': search, 'list': {'0': 'red', '1': 'blue'}}}}
    assert _found(flags=both, session=session) == [1, 3]


@pytest.mark.parametrize('text', ['x', 'x' * 300])
def test_the_text_left_in_the_input_of_an_empty_search_is_neither_read_nor_measured(session: Session, text: str):
    """SPEC-F45.7: `empty` and `notEmpty` take no value, so the text ColumnControl leaves in its input is no
    `value_too_long` and no search."""
    assert _found(flags=columncontrol('email', 'empty', text), session=session) == [2, 3]
    assert _found(flags=columncontrol('email', 'notEmpty', text), session=session) == [1, 4, 5]


@pytest.mark.parametrize(
    ('column', 'logic', 'value'),
    [('age', 'starts', '3'), ('age', 'ends', '1'), ('age', 'notContains', '3'), ('born', 'starts', '2001')],
)
def test_a_columncontrol_logic_the_columns_type_does_not_take_is_refused(
    session: Session, column: str, logic: str, value: str
):
    """SPEC-F45.8: the condition a logic names is refused on a number or a date as SearchBuilder refuses it (PRD-F27)."""
    assert _refusal(flags=columncontrol(column, logic, value), session=session) == 'invalid_filter'


def test_a_columncontrol_number_that_is_no_number_is_invalid_number(session: Session):
    """SPEC-F45.8: the number rules of a condition come with it (PRD-F25): `equal` `abc` on a number column."""
    assert _refusal(flags=columncontrol('age', 'equal', 'abc'), session=session) == 'invalid_number'
    assert _refusal(flags=columncontrol_list('age', ['abc']), session=session) == 'invalid_number'


def test_columncontrol_on_a_hooked_column_is_equality_or_refused(session: Session):
    """SPEC-F45.9: `contains` is the whole text through the hook (PRD-D17), `equal` is the hooked value, `starts` is
    refused (PRD-D18), and `empty` is answered."""
    hooked = SQLTable(people, [Column('id'), Column('secret', search_value=lambda text: f's{text}')])
    columns = ('id', 'secret')

    def found(flags: dict[str, dict[str, Any]]) -> list[Any]:
        return sorted(ids(hooked.fetch_sync(request(*columns, flags=flags), session)))

    assert found(columncontrol('secret', 'contains', '1')) == [1]
    assert found(columncontrol('secret', 'equal', '2')) == [2]
    assert found(columncontrol_list('secret', ['3', '4'])) == [3, 4]
    assert found(columncontrol('secret', 'empty')) == []
    assert found(columncontrol('secret', 'notEmpty')) == [1, 2, 3, 4, 5]
    refused = hooked.fetch_sync(request(*columns, flags=columncontrol('secret', 'starts', '1')), session)
    assert refused.errorCode == 'invalid_filter'


def test_a_columncontrol_list_holds_at_most_256_values_and_512_in_all(session: Session):
    """SPEC-F45.10: a list of 256 is answered and one of 257 refused; three lists of 256 are over the request's 512."""
    names = [f'v{number}' for number in range(255)]
    assert _found(flags=columncontrol_list('team', ['red', *names]), session=session) == [1, 3]
    assert _refusal(flags=columncontrol_list('team', ['red', *names, 'v255']), session=session) == 'invalid_filter'
    three = {column: columncontrol_list(column, ['red', *names])[column] for column in ('team', 'name', 'email')}
    assert _refusal(flags=three, session=session) == 'invalid_filter'


def _wide_control_request(words_on: int, *, extra_word: bool) -> tuple[SQLTable, DTParams]:
    """``words_on`` columns that read `email_address`, each with a ColumnControl `contains` of 16 words (16
    conditions), and one more with a word, which is the 961st condition when ``words_on`` is 60."""
    names = [f'e{number}' for number in range(words_on + extra_word)]
    wide = SQLTable(people, [Column(name, field='email_address') for name in names])
    flags: dict[str, dict[str, Any]] = {}
    for number, name in enumerate(names):
        flags |= columncontrol(name, 'contains', LARGEST_WORDS if number < words_on else 'ann')
    return wide, request(*names, flags=flags)


def test_columncontrol_searches_count_toward_the_budget_of_conditions(session: Session):
    """SPEC-F45.10: 60 searches of 16 words are exactly the budget and answered; one more word is `request_too_large`,
    with nothing run."""
    wide, params = _wide_control_request(60, extra_word=False)
    assert wide.fetch_sync(params, session).error is None
    sent: list[str] = []
    event.listen(session.get_bind(), 'before_cursor_execute', lambda *args: sent.append(args[2]))
    wide, params = _wide_control_request(60, extra_word=True)
    assert wide.fetch_sync(params, session).errorCode == 'request_too_large'
    assert sent == []


def test_columncontrol_filters_count_toward_the_64_column_searches(session: Session):
    """SPEC-F45.10: a search and a list of one column are two of the 64 (PRD-F38): 32 columns of both are answered, and
    a 33rd column's search makes 65."""
    names = [f'e{number}' for number in range(33)]
    wide = SQLTable(people, [Column(name, field='email_address') for name in names])
    flags: dict[str, dict[str, Any]] = {}
    for name in names[:32]:
        flags[name] = {
            'columnControl': {**columncontrol(name, 'equal', 'x')[name]['columnControl'], 'list': {'0': 'y'}}
        }
    assert wide.fetch_sync(request(*names, flags=flags), session).error is None
    flags |= columncontrol(names[32], 'equal', 'x')
    assert wide.fetch_sync(request(*names, flags=flags), session).errorCode == 'invalid_filter'


def test_the_idle_columncontrol_parts_of_a_wide_table_count_for_nothing(session: Session):
    """SPEC-F45.10: ColumnControl sends an idle search and an empty list for every column on every request, so 70 of
    them are no 70 column searches (PRD-F38) and the request is answered."""
    names = [f'e{number}' for number in range(70)]
    wide = SQLTable(people, [Column(name, field='email_address') for name in names])
    flags = {
        name: {'columnControl': {**columncontrol(name, 'contains')[name]['columnControl'], 'list': {}}}
        for name in names
    }
    assert wide.fetch_sync(request(*names, flags=flags), session).error is None


def test_a_columncontrol_value_is_checked_for_a_control_character_and_for_its_length_first(session: Session):
    """SPEC-F45.11: a control character is `invalid_character` and a value over 255 code points `value_too_long`, each
    before the `invalid_filter` of another column's refused logic (PRD-E3 step 1 against step 4)."""
    refused_logic = columncontrol('age', 'starts', '3')
    for flags, code in (
        (columncontrol('name', 'contains', 'a\x07'), 'invalid_character'),
        (columncontrol('name', 'equal', 'a\x07'), 'invalid_character'),
        (columncontrol_list('team', ['red\x07']), 'invalid_character'),
        (columncontrol('name', 'equal', 'a' * 256), 'value_too_long'),
        (columncontrol('name', 'contains', 'a' * 256), 'value_too_long'),
    ):
        assert _refusal(flags={**refused_logic, **flags}, session=session) == code


@pytest.mark.parametrize('logic', ['equal', 'empty'])
def test_a_columncontrol_search_on_a_column_the_server_does_not_offer_is_refused(session: Session, logic: str):
    """SPEC-F45.12: a column the server declares unsearchable, one it does not declare and one with no name are refused
    as a column search on them is (PRD-F41), and never dropped."""
    closed = SQLTable(people, [Column('id'), Column('team', searchable=False)])
    names = ('id', 'team', 'nope', '')
    part = columncontrol('any', logic, 'x')['any']  # the column's ColumnControl part, whichever column holds it
    for name in ('team', 'nope', ''):
        flags: dict[str, dict[str, Any]] = {'': {'data': None}}  # the column with no name renders only
        flags[name] = {**flags.get(name, {}), **part}
        response = closed.fetch_sync(request(*names, flags=flags), session)
        assert response.errorCode == 'invalid_filter', name
    listed = closed.fetch_sync(request(*names, flags=columncontrol_list('team', ['red'])), session)
    assert listed.errorCode == 'invalid_filter'


@pytest.mark.parametrize(
    ('value', 'code'), [('a\x07', 'invalid_character'), ('a' * 300, 'value_too_long')], ids=['control', 'long']
)
def test_a_columncontrol_value_on_a_nameless_column_is_checked_before_the_refusals_of_later_steps(
    session: Session, value: str, code: str
):
    """SPEC-F45.12, SPEC-F45.11: the control character and the length are step 1 of PRD-E3, whichever column holds the
    value; the refusal of a column with no name is step 4, so another column's number mistake (step 2) does not hide
    them either."""
    names = ('id', 'age', '')
    nameless = {'': {'data': None, **columncontrol('', 'equal', value)['']}}
    for flags in (nameless, {**nameless, **columncontrol('age', 'greater', 'abc')}):
        response = table.fetch_sync(request(*names, flags=flags), session)
        assert response.errorCode == code


def test_what_a_column_refuses_is_answered_in_the_order_plain_search_then_columncontrol_search(session: Session):
    """SPEC-F45.6, PRD-E3: a plain search and a ColumnControl search of one column that are both refused at step 4 are
    answered with the plain search's message."""
    plain = {'value': '.*', 'regex': True}
    flags = {'age': {'search': plain, **columncontrol('age', 'starts', '3')['age']}}
    error = table.fetch_sync(request(*ALL, flags=flags), session).error
    assert error is not None
    assert 'regular expressions' in error
    assert _refusal(flags=columncontrol('age', 'starts', '3'), session=session) == 'invalid_filter'


def test_a_columncontrol_value_of_white_space_is_a_value_and_not_dropped(session: Session):
    """SPEC-F45.3, PRD-F30: `equal` two spaces matches the rows that hold exactly that, here none, and the request is
    not answered as if the filter were absent."""
    assert _found(flags=columncontrol('team', 'equal', '  '), session=session) == []
    assert _found(flags=columncontrol('team', 'notEqual', '  '), session=session) == [1, 2, 3, 4, 5]


@pytest.mark.parametrize(
    ('logic', 'value', 'expected'),
    [
        ('greater', '31', [2, 5]),
        ('greaterOrEqual', '45', [2, 5]),
        ('less', '45', [1, 4]),
        ('lessOrEqual', '45', [1, 2, 4]),
    ],
)
def test_columncontrol_number_logics_answer_as_a_comparison_and_leave_null_out(
    session: Session, logic: str, value: str, expected: list[int]
):
    """SPEC-F45.13: `greater`, `greaterOrEqual`, `less` and `lessOrEqual` compare, as `>`, `>=`, `<` and `<=`; the row
    with no age is in none of them (the stated difference, section 5)."""
    assert _found(flags=columncontrol('age', logic, value), session=session) == expected


def test_columncontrol_number_logics_follow_the_number_rules_and_the_type(session: Session):
    """SPEC-F45.14: a text that is no number is `invalid_number`; the four are refused on text as their conditions are
    (PRD-F27)."""
    assert _refusal(flags=columncontrol('age', 'greater', 'abc'), session=session) == 'invalid_number'
    assert _refusal(flags=columncontrol('team', 'greater', 'a'), session=session) == 'invalid_filter'


def test_columncontrol_not_equal_lets_a_null_through(session: Session):
    """SPEC-F45.15: `notEqual` is `!=`, which keeps the row with no value (PRD-F37), on a number as on text."""
    assert _found(flags=columncontrol('age', 'notEqual', '31'), session=session) == [2, 3, 5]


@pytest.mark.parametrize(
    ('logic', 'expected'),
    [('greater', [4]), ('greaterOrEqual', [1, 4]), ('less', [2, 5]), ('lessOrEqual', [1, 2, 5])],
)
def test_columncontrol_comparisons_on_a_date_compare_days(session: Session, logic: str, expected: list[int]):
    """SPEC-F45.16: sent with `type` `text`, the four answer as `>`, `>=`, `<` and `<=` on the date column, compared
    as days; row 1 holds the day itself, and row 3, with no date, is in none. On text they are refused (PRD-F27).
    Catches the four refused, dropped or read as numbers on a date column, and the bound day put on the wrong side."""
    assert _found(flags=columncontrol('born', logic, '1994-03-01'), session=session) == expected
    assert _refusal(flags=columncontrol('team', logic, 'red'), session=session) == 'invalid_filter'


@pytest.mark.parametrize(
    ('logic', 'value', 'mask', 'expected'),
    [
        ('equal', '1994-03-01', '', [1]),
        ('notEqual', '1994-03-01', '', [2, 3, 4, 5]),
        ('greater', '1994-03-01', '', [4]),
        ('less', '1994-03-01', '', [2, 5]),
        ('empty', '', '', [3]),
        ('notEmpty', '', '', [1, 2, 4, 5]),
        ('greater', '1994-03-01 10:30', '', [4]),  # PRD-F21: the time after the day is read and ignored
        ('equal', '1994-03-01 10:30', 'YYYY-MM-DD hh:mm', [1]),
        ('less', '1994-03-01', 'YYYY-MM-DD', [2, 5]),
    ],
)
def test_columncontrol_date_control_answers_as_its_text_form_on_whole_days(
    session: Session, logic: str, value: str, mask: str, expected: list[int]
):
    """SPEC-F45.17: sent with `type` `date` and a mask of a whole day (`''`, or one holding `YYYY`, `MM` and `DD`),
    `equal`, `notEqual`, `greater`, `less`, `empty` and `notEmpty` give the rows the same logic gives with `type`
    `text`: `=`, `!=`, `>` and `<` on whole days, a time after the day ignored, and `null` and `!null`; `notEqual` keeps
    row 3, with no date (PRD-F37). Catches the date control refused, dropped, or read otherwise than its text form."""
    date_control = columncontrol('born', logic, value, type='date', mask=mask)
    assert _found(flags=date_control, session=session) == expected
    assert _found(flags=columncontrol('born', logic, value), session=session) == expected


@pytest.mark.parametrize('value', ['1994-03-01T10:30:00Z', 'Jan 5 2024'])
@pytest.mark.parametrize('logic', ['equal', 'notEqual', 'greater', 'less'])
def test_columncontrol_date_control_value_that_is_no_day_is_invalid_date(session: Session, logic: str, value: str):
    """SPEC-F45.17: a value PRD-F21 cannot read as a day, one with a zone (the default control is a free-text input)
    or free text, is the user's mistake, answered `invalid_date` and not raised. Catches it answered by a reading of
    its own (the zone dropped, a parser that guesses) or raised as a malformed request."""
    flags = columncontrol('born', logic, value, type='date', mask='')
    assert _refusal(flags=flags, session=session) == 'invalid_date'


# -- DataTables' fixed and grouped searches (PRD-F46) ------------------------------------------------------------------

#: Where a fixed or grouped search is set, with `term` on the table `ALL` (a group is over `name` and `team`)
PLACES: dict[str, Callable[[str], dict[str, Any]]] = {
    'search.fixed': lambda term: {'search': {'fixed': _fixed(term)}},
    'column.fixed': lambda term: {'column_search': {'team': {'fixed': _fixed(term)}}},
    'groups': lambda term: {'search': _group('groups', term, 'name', 'team')},
    'groupsFixed': lambda term: {'search': _group('groupsFixed', term, 'name', 'team')},
}
CONTROL_CHARACTER = (
    'A fixed or grouped search set by the page holds an invisible control character, such as a tab. Remove it from '
    'that search.'
)


def _fixed(*terms: str) -> list[dict[str, str]]:
    return [{'name': f'f{number}', 'term': term} for number, term in enumerate(terms)]


def _group(kind: str, term: str, *columns: str, among: tuple[str, ...] = ALL) -> dict[str, Any]:
    """The `search` part of a group (``kind`` `groups` or `groupsFixed`) over the columns ``columns``, which are named
    by the position they have among the request's columns ``among``."""
    entry: dict[str, Any] = {'columns': [among.index(column) for column in columns], 'term': term}
    return {kind: [{**entry, **({'name': 'g'} if kind == 'groupsFixed' else {})}]}


def _asked(session: Session, *, using: SQLTable = table, among: tuple[str, ...] = ALL, **body: Any) -> DTResponse:
    return using.fetch_sync(request(*among, **body), session)


def _rows(session: Session, **body: Any) -> list[Any]:
    return sorted(ids(_asked(session, **body)))


@pytest.mark.parametrize(
    ('search', 'fixed', 'expected'),
    [
        pytest.param('', ['blue'], [2, 5], id='alone'),
        pytest.param('example', ['blue'], [5], id='with the global search: and, not or'),
        pytest.param('', ['red', 'example'], [1], id='two fixed terms'),
    ],
)
def test_a_fixed_search_narrows_the_rows_as_one_more_global_search(
    session: Session, search: str, fixed: list[str], expected: list[int]
):
    """SPEC-F46.2, SPEC-F41.1: `blue` is in the team of rows 2 and 5, `example` in the email of rows 1, 4 and 5, `red`
    in the team of rows 1 and 3. Alone it is the global search of the same text; beside another search it is ANDed
    (an OR, or a fixed search that replaced the global one, answers another set)."""
    assert _rows(session, search={'value': search, 'fixed': _fixed(*fixed)}) == expected
    if not search and len(fixed) == 1:
        assert _rows(session, search={'value': fixed[0]}) == expected


def test_a_fixed_search_of_a_column_is_searched_as_that_columns_search(session: Session):
    """SPEC-F46.3, SPEC-F2.2: `red` is in the team of rows 1 and 3; `red example` finds none, since both words must be
    in the team (row 1 holds `example` in its email, which a search of the row would find); beside a column search of
    `example` on `email` (rows 1, 4, 5) it is ANDed."""
    team = {'team': {'fixed': _fixed('red')}}
    assert _rows(session, column_search=team) == _rows(session, column_search={'team': {'value': 'red'}}) == [1, 3]
    assert _rows(session, column_search={'team': {'fixed': _fixed('red example')}}) == []
    both = {**team, 'email': {'value': 'example'}}
    assert _rows(session, column_search=both) == [1]


@pytest.mark.parametrize('kind', ['groups', 'groupsFixed'])
@pytest.mark.parametrize(
    ('term', 'columns', 'expected'),
    [
        pytest.param('anna red', ('name', 'team'), [3], id='words in different columns of the group'),
        pytest.param('example', ('name', 'team'), [], id='the email is not a column of the group'),
        pytest.param('bob', ('name', 'name'), [2], id='a column listed twice'),
    ],
)
def test_a_group_is_a_global_search_over_only_its_columns(
    session: Session, kind: str, term: str, columns: tuple[str, ...], expected: list[int]
):
    """SPEC-F46.4: `anna` is in the name of row 3 and `red` in its team; `example` is in the emails of rows 1, 4 and 5,
    which the global search finds and a group over `name` and `team` does not look into. A `groupsFixed` entry answers
    as a `groups` one does."""
    assert _rows(session, search=_group(kind, term, *columns)) == expected


def test_a_group_a_fixed_term_and_the_global_search_combine_with_and(session: Session):
    """SPEC-F46.4: the group over `name` and `team` with `red` finds rows 1 and 3, the global search `example` rows 1, 4
    and 5, and a fixed term `example` the same: each pair, and the three, are ANDed (an OR is rows 1, 3, 4, 5)."""
    group = _group('groups', 'red', 'name', 'team')
    assert _rows(session, search={'value': 'example', **group}) == [1]
    assert _rows(session, search={**group, 'fixed': _fixed('example')}) == [1]
    assert _rows(session, search={'value': 'ann', **group, 'fixed': _fixed('example')}) == [1]
    assert _rows(session, search=group) == [1, 3]  # the group alone finds rows beyond that one


def test_a_group_over_a_hooked_column_matches_the_whole_term_through_the_hook(session: Session):
    """SPEC-F46.5, SPEC-D12.1: `secret` is searched as `s` and the whole term. `3` is the stored `s3`, so row 3 is
    found; `s3` would be a substring of it but is the value `ss3`, which no row holds. Catches a group that searches the
    hooked column as text."""
    hooked = SQLTable(
        people, [Column('id', searchable=False), Column('name'), Column('secret', search_value=lambda text: f's{text}')]
    )
    names = ('id', 'name', 'secret')
    for term, expected in (('3', [3]), ('s3', [])):
        search = _group('groups', term, 'name', 'secret', among=names)
        assert sorted(ids(_asked(session, using=hooked, among=names, search=search))) == expected


@pytest.mark.parametrize('term', ['   ', '!', '""'], ids=['spaces', 'bang', 'empty-quote'])
@pytest.mark.parametrize('place', PLACES)
def test_a_term_that_reduces_to_no_word_adds_nothing(session: Session, place: str, term: str):
    """SPEC-F46.5, SPEC-F6.2: the global search `red` finds rows 1 and 3, and a term of spaces only, `!` or `""` beside
    it leaves them. Kept as a condition, an empty word would find no row, or only the rows with no value."""
    body = PLACES[place](term)
    body['search'] = {'value': 'red', **body.get('search', {})}
    assert _rows(session, **body) == [1, 3]


@pytest.mark.parametrize(
    ('text', 'code'),
    [
        pytest.param('zqx\tzqx', 'invalid_character', id='control-character'),
        pytest.param(('zqx' * 86)[:256], 'value_too_long', id='256-code-points'),
        pytest.param(' '.join(f'zqx{number}' for number in range(17)), 'too_many_words', id='17-words'),
    ],
)
@pytest.mark.parametrize('place', PLACES)
def test_a_term_of_a_fixed_or_grouped_search_is_checked_like_search_text(
    session: Session, place: str, text: str, code: str
):
    """SPEC-F46.6, SPEC-F14.1, SPEC-F14.2, SPEC-F15.1: a tab, 256 code points and 17 words are refused with their own
    codes in each of the four places, and the reason names no part of the term (`zqx` is in none of the texts a
    reason holds). A control character's reason says it is a search the page set."""
    error = refused(_asked(session, **PLACES[place](text)), code)
    assert 'zqx' not in error
    if code == 'invalid_character':
        assert error == CONTROL_CHARACTER


@pytest.mark.parametrize('place', PLACES)
def test_the_search_box_is_read_before_the_fixed_and_grouped_terms(session: Session, place: str):
    """SPEC-F46.11, PRD-E3: a tab in the global search and one in a fixed or grouped term are both
    `invalid_character`; the search box is read first, so its reason is the one answered."""
    box = refused(_asked(session, search={'value': 'a\tb'}), 'invalid_character')
    assert box != CONTROL_CHARACTER
    body = PLACES[place]('a\tb')
    body['search'] = {'value': 'a\tb', **body.get('search', {})}
    assert refused(_asked(session, **body), 'invalid_character') == box


TAB, LONG = 'a\tb', 'a' * 256
READ_ORDER = [
    # (what is searched, the code of the mistake read first)
    pytest.param(
        {'search': {'value': LONG, 'fixed': _fixed(TAB)}}, 'value_too_long', id='global search before its fixed terms'
    ),
    pytest.param(
        {'search': {'fixed': _fixed(LONG), **_group('groups', TAB, 'name', 'team')}},
        'value_too_long',
        id='fixed terms before the groups',
    ),
    pytest.param(
        {'search': {**_group('groups', LONG, 'name', 'team'), **_group('groupsFixed', TAB, 'name', 'team')}},
        'value_too_long',
        id='groups before the fixed groups',
    ),
    pytest.param(
        {'search': _group('groups', TAB, 'name', 'team'), 'column_search': {'name': {'value': LONG}}},
        'invalid_character',
        id='a group before a column search',
    ),
    pytest.param(
        {'search': _group('groupsFixed', TAB, 'name', 'team'), 'column_search': {'name': {'value': LONG}}},
        'invalid_character',
        id='a fixed group before a column search',
    ),
    pytest.param(
        {'column_search': {'team': {'value': LONG, 'fixed': _fixed(TAB)}}},
        'value_too_long',
        id='a column search before its fixed terms',
    ),
    pytest.param(
        {
            'column_search': {'team': {'fixed': _fixed(TAB)}},
            'flags': columncontrol('team', 'contains', LONG),
        },
        'invalid_character',
        id='a column fixed term before its ColumnControl search',
    ),
]


@pytest.mark.parametrize(('body', 'code'), READ_ORDER)
def test_the_first_mistake_of_step_1_is_the_one_read_first(session: Session, body: dict[str, Any], code: str):
    """SPEC-F46.11, PRD-E3: each case holds a control character (`invalid_character`) and a value of 256 code points
    (`value_too_long`), so the code says which was read first. The spec names the global search, a group, a column's
    fixed term and its plain search; the others follow PRD-E3's read order."""
    assert _asked(session, **body).errorCode == code


def _wide(columns: int) -> tuple[SQLTable, tuple[str, ...]]:
    """A table of ``columns`` string columns that all read `email_address`, with their names."""
    names = tuple(f'e{number}' for number in range(columns))
    return SQLTable(people, [Column(name, field='email_address') for name in names]), names


@pytest.mark.parametrize('kind', ['fixed', 'groups', 'groupsFixed'])
def test_a_fixed_or_grouped_term_counts_in_the_budget_of_conditions(session: Session, kind: str):
    """SPEC-F46.7, SPEC-C17.1, SPEC-C17.2: on 60 columns, the global search of 16 words is 960 conditions, so one word
    of a fixed term (60 more) or of a group over two columns (2 more) is `request_too_large` with nothing run; beside
    15 words (900) they are 960 and 902 and answered. Catches a term left out of the count, which a database would
    refuse later, and one counted again."""
    wide, names = _wide(60)
    extra = (
        {'fixed': _fixed('ann')}
        if kind == 'fixed'
        else _group(kind, 'ann', names[0], names[1], among=names)  # a group over two of the columns
    )
    sent: list[str] = []
    event.listen(session.get_bind(), 'before_cursor_execute', lambda *args: sent.append(args[2]))
    fifteen = ' '.join(LARGEST_WORDS.split()[:15])
    assert wide.fetch_sync(request(*names, search={'value': fifteen, **extra}), session).error is None
    sent.clear()
    over = wide.fetch_sync(request(*names, search={'value': LARGEST_WORDS, **extra}), session)
    assert over.errorCode == 'request_too_large'
    assert over.data == []
    assert sent == []


def test_a_column_fixed_term_counts_as_one_of_the_64_column_searches(session: Session):
    """SPEC-F46.7, PRD-F38: 63 column searches with a value and one fixed term are 64 and answered; 64 with a value
    and a fixed term on another column are 65, `invalid_filter`."""
    wide, names = _wide(65)
    fixed = {names[64]: {'fixed': _fixed('ann')}}
    values = {name: {'value': 'ann'} for name in names}
    assert (
        wide.fetch_sync(request(*names, column_search={**dict(list(values.items())[:63]), **fixed}), session).error
        is None
    )
    over = wide.fetch_sync(request(*names, column_search={**dict(list(values.items())[:64]), **fixed}), session)
    assert refused(over)
    # An idle fixed term holds nothing, so it is no 65th column search (SPEC-F46.5)
    idle = {names[64]: {'fixed': _fixed('   ')}}
    answered = wide.fetch_sync(request(*names, column_search={**dict(list(values.items())[:64]), **idle}), session)
    assert answered.error is None


@pytest.mark.parametrize('kind', ['groups', 'groupsFixed'])
def test_a_group_over_a_column_the_server_does_not_search_is_refused(session: Session, kind: str):
    """SPEC-F46.8, PRD-F41: `email` is declared unsearchable here and `extra` is not declared, so a group that lists one
    of them is `invalid_filter`, as a column search on it is, and the same for a column's fixed term on `email`. Catches
    a group that searches a column the server keeps closed, or drops it unseen."""
    closed = SQLTable(
        people,
        [Column('id'), Column('name'), Column('email', field='email_address', searchable=False), Column('team')],
    )
    names = ('id', 'name', 'email', 'team', 'extra')
    for column in ('email', 'extra'):
        group = _group(kind, 'ann', 'name', column, among=names)
        assert refused(_asked(session, using=closed, among=names, search=group))
    fixed = {'email': {'fixed': _fixed('ann')}}
    assert refused(_asked(session, using=closed, among=names, column_search=fixed))


def test_the_server_and_not_the_requests_searchable_flag_decides_which_columns_a_group_or_fixed_term_searches(
    session: Session,
):
    """SPEC-F46.8, SPEC-F41.3: `name` is declared searchable and the request marks it unsearchable (the global search
    would skip it): a group over `name` and `team` with `anna`, and a fixed term of the column, still find row 3."""
    flags = {'name': {'searchable': False}}
    assert _rows(session, search=_group('groups', 'anna', 'name', 'team'), flags=flags) == [3]
    assert _rows(session, column_search={'name': {'fixed': _fixed('anna')}}, flags=flags) == [3]


def test_a_search_none_of_whose_columns_can_be_searched_for_text_is_refused(session: Session):
    """SPEC-F46.9, SPEC-F13.1: `active` is a boolean, which the global search skips, so a group over it alone, and a
    fixed term on a table whose only searchable column it is, are `invalid_filter` with a reason that says what to do.
    A group of `name` and `active` is answered, by the name (the boolean is skipped, not a mistake)."""
    reason = (
        'No column of a fixed or grouped search set by the page can be searched for text. Remove that search, or give '
        'it columns that can be.'
    )
    names = ('id', 'name', 'active')
    booleans = SQLTable(people, [Column('id'), Column('name'), Column('active')])
    only = _group('groups', 'true', 'active', among=names)
    assert refused(_asked(session, using=booleans, among=names, search=only)) == reason
    only_boolean = SQLTable(people, [Column('id', searchable=False), Column('active')])
    fixed = {'fixed': _fixed('true')}
    assert refused(_asked(session, using=only_boolean, among=('id', 'active'), search=fixed)) == reason
    mixed = _group('groups', 'ann', 'name', 'active', among=names)
    assert sorted(ids(_asked(session, using=booleans, among=names, search=mixed))) == [1, 3]


# -- SearchPanes: selections (PRD-F47) and option lists (PRD-R8) ---

#: The spec's `items` rows (v1.2.0's spec/README.md) on `dtb_test_people`, from id 11, so that the base filter
#: `id > 10` keeps them apart from ROWS: `colour` is `team`, `price` `age`, `made` `born`, `at` `seen_tz`, `note`
#: `email_address`.
#: Row n of the spec is id 10 + n.
ITEM_ROWS: list[dict[str, Any]] = [
    {'id': 11, 'name': 'Red Apple', 'team': 'red', 'age': 7, 'born': date(2024, 3, 5),
     'seen_tz': datetime(2024, 3, 5, 23, 30, tzinfo=UTC), 'active': True, 'email_address': None,
     'secret': 'enc:Alpha'},
    {'id': 12, 'name': 'reddish pear', 'team': 'reddish', 'age': 17, 'born': date(2024, 12, 31),
     'seen_tz': datetime(2024, 3, 6, 0, 30, tzinfo=UTC), 'active': False, 'email_address': '',
     'secret': 'enc:Beta'},
    {'id': 13, 'name': 'Blue 50% plum', 'team': 'blue', 'age': 8, 'born': None, 'seen_tz': None, 'active': None,
     'email_address': 'x_y', 'secret': 'enc:Gamma'},
    {'id': 14, 'name': 'ÄPFEL', 'team': 'RED', 'age': None, 'born': date(2023, 1, 1),
     'seen_tz': datetime(2023, 1, 1, 12, 0, tzinfo=UTC), 'active': True, 'email_address': '5" pipe',
     'secret': 'enc:Delta'},
]  # fmt: skip
ITEMS = ('id', 'name', 'colour', 'price', 'made', 'at', 'active', 'note', 'secret')
ITEM_FIELDS = {'colour': 'team', 'price': 'age', 'made': 'born', 'at': 'seen_tz', 'note': 'email_address'}
#: What SearchPanes sends on every request (decision 020): the request asks for the option lists
PANE_OPTIONS: dict[str, Any] = {'searchPanes_options': {'cascade': False, 'viewCount': True, 'viewTotal': False}}


#: Each `item_table`'s twin with no column declared `options=True` (`unlisted`)
UNLISTED: weakref.WeakKeyDictionary[SQLTable, SQLTable] = weakref.WeakKeyDictionary()


def item_table(
    *,
    options: tuple[str, ...] = ('colour', 'price', 'active', 'note'),
    unsearchable: tuple[str, ...] = (),
    base_filter: ColumnElement[bool] | None = None,
    **settings: Any,
) -> SQLTable:
    """The `items` table of the spec, `options` declared on the columns ``options``; ``settings`` are `SQLTable`'s
    own (`max_options`, `options_cache`, `searchbuilder_options`)."""
    columns = [
        Column(name, field=ITEM_FIELDS.get(name), options=name in options, searchable=name not in unsearchable)
        for name in ITEMS[:-1]
    ]
    columns.append(Column('secret', search_value=lambda text: f'enc:{text}', orderable=False))
    kept = people.c.id > 10 if base_filter is None else and_(people.c.id > 10, base_filter)
    table = SQLTable(people, columns, base_filter=kept, **settings)
    UNLISTED[table] = SQLTable(people, [replace(column, options=False) for column in columns], base_filter=kept)
    return table


items = item_table()


@pytest.fixture
def item_rows(session: Session) -> None:
    session.execute(people.insert(), ITEM_ROWS)
    zones_back_on_oracle(session, from_id=11)


def case_folded_by_collation(session: Session) -> bool:
    """MySQL's and MariaDB's default collations and SQL Server's `Latin1_General_CI_AS` compare `red` and `RED` as
    equal; SQLite and PostgreSQL tell them apart."""
    return session.get_bind().dialect.name in ('mysql', 'mariadb', 'mssql')


def item_ids(response: DTResponse) -> list[int]:
    """The spec's row numbers of the rows answered."""
    return [row_id - 10 for row_id in ids(response)]


def item_request(*, names: tuple[str, ...] = ITEMS, **body: Any) -> DTParams:
    return request(*names, **body)


def item_form(*pairs: tuple[str, str]) -> DTParams:
    """The base request for ITEMS as a form body, with ``pairs`` added."""
    form = [('draw', '1'), ('start', '0'), ('length', '10')]
    for index, name in enumerate(ITEMS):
        form += [(f'columns[{index}][data]', name), (f'columns[{index}][searchable]', 'true')]
    return parse_request([*form, *pairs])


def selected(session: Session, panes: dict[str, Any], table: SQLTable = items, **body: Any) -> list[int]:
    """The spec's rows the selection ``panes`` finds."""
    return item_ids(table.fetch_sync(item_request(searchPanes=panes, **body), session))


def listed(response: DTResponse) -> dict[str, list[dict[str, Any]]]:
    """The option lists of an answer, each entry as a dict."""
    assert response.error is None, response.error
    assert response.searchPanes is not None, 'the answer carries no option lists'
    return {name: [entry.model_dump() for entry in entries] for name, entries in response.searchPanes.options.items()}


def option(value: str, total: int = 1, label: str | None = None) -> dict[str, Any]:
    return {'label': value if label is None else label, 'value': value, 'total': total, 'count': total}


def empty_option(total: int) -> dict[str, Any]:
    return {'label': '', 'value': None, 'total': total, 'count': total}


@pytest.mark.usefixtures('item_rows')
@pytest.mark.parametrize(('value', 'apart'), [('red', [1]), ('RED', [4])])
def test_a_pane_selection_compares_as_the_database_compares_the_column_and_adds_no_case_folding(
    session: Session, value: str, apart: list[int]
):
    """SPEC-F47.1, PRD-D21: a selection is plain equality, so its rows are the count its option lists (PRD-R8);
    folded, `red` would find rows 1 and 4 while its option says 1. Where the collation ignores case, it is the
    database that finds both. The multi-select `red` on the same column still folds (PRD-F9): the pane's rule must
    not leak into it."""
    expected = [1, 4] if case_folded_by_collation(session) else apart
    assert selected(session, {'colour': [value]}) == expected
    multi = items.fetch_sync(item_request(column_search={'colour': {'multi_values': ['red']}}), session)
    assert item_ids(multi) == [1, 4]


@pytest.mark.usefixtures('item_rows')
def test_the_values_of_a_pane_are_ored_and_panes_and_other_filters_are_anded(session: Session):
    """SPEC-F47.2: an AND inside a pane finds nothing, an OR across panes too much, and a selection that ignored the
    global search finds row 1."""
    folded = case_folded_by_collation(session)
    assert selected(session, {'colour': ['red', 'blue']}) == ([1, 3, 4] if folded else [1, 3])
    assert selected(session, {'colour': ['red'], 'active': ['true']}) == ([1, 4] if folded else [1])
    assert selected(session, {'colour': ['red']}, search={'value': 'pear'}) == []


@pytest.mark.usefixtures('item_rows')
def test_a_pane_names_the_request_column_by_its_data_and_only_a_declared_searchable_column(session: Session):
    """SPEC-F47.3, PRD-D6: request column 2 is sent as `data` `tint` and `name` `colour`, so the pane `tint` is the
    declared `colour`. A pane on a column the server did not declare, or declares unsearchable, is refused as a column
    search on it is, never dropped (which would answer every row)."""
    tint = {'colour': {'data': 'tint', 'name': 'colour'}}
    assert item_ids(items.fetch_sync(item_request(flags=tint, searchPanes={'tint': ['blue']}), session)) == [3]
    refused(items.fetch_sync(item_request(searchPanes={'nope': ['blue']}), session))
    closed = item_table(options=(), unsearchable=('colour',))  # an option list on it is refused (SPEC-R8.9)
    refused(closed.fetch_sync(item_request(searchPanes={'colour': ['blue']}), session))


@pytest.mark.usefixtures('item_rows')
@pytest.mark.parametrize(
    ('panes', 'expected'),
    [
        ({'price': ['7']}, [1]),
        ({'price': ['7.0']}, [1]),  # a number, not the text `7`
        ({'active': ['true']}, [1, 4]),
        ({'active': ['1']}, [1, 4]),
        ({'active': [True]}, [1, 4]),  # a JSON boolean
        ({'made': ['2024-03-05']}, [1]),
        ({'at': ['2024-03-05']}, [1]),  # row 1's UTC day; row 2 is 00:30 UTC on the 6th
    ],
    ids=['number', 'number-spelled-otherwise', 'boolean-text', 'boolean-digit', 'boolean-json', 'date', 'date-time'],
)
def test_a_pane_value_is_read_by_the_declared_type_of_its_column(
    session: Session, panes: dict[str, Any], expected: list[int]
):
    """SPEC-F47.4: compared as text, `7.0` finds nothing and `true` no boolean; a date-time compared with the day's
    text finds nothing."""
    assert selected(session, panes) == expected


@pytest.mark.usefixtures('item_rows')
@pytest.mark.parametrize(
    ('panes', 'code'), [({'price': ['abc']}, 'invalid_number'), ({'active': ['yes']}, 'invalid_filter')]
)
def test_a_pane_value_its_column_cannot_read_is_refused(session: Session, panes: dict[str, Any], code: str):
    """SPEC-F47.4: answered as no row, the user would not learn that the value was no number or boolean."""
    refused(items.fetch_sync(item_request(searchPanes=panes), session), code)


@pytest.mark.usefixtures('item_rows')
def test_the_empty_option_selects_null_and_the_empty_string_in_a_form_and_in_json(session: Session):
    """SPEC-F47.5, PRD-F26: SearchPanes sends the empty option as `''` in a form and as `null` in JSON (decision 020);
    either alone (NULL or `''`) would miss a row the option counts."""
    assert item_ids(items.fetch_sync(item_form(('searchPanes[note][0]', '')), session)) == [1, 2]
    assert selected(session, {'note': [None]}) == [1, 2]
    assert selected(session, {'note': ['']}) == [1, 2]
    assert selected(session, {'price': ['']}) == [4]
    assert selected(session, {'note': ['', 'x_y']}) == [1, 2, 3]


@pytest.mark.usefixtures('item_rows')
def test_a_pane_on_a_hooked_column_goes_through_the_hook(session: Session):
    """SPEC-F47.6, PRD-D9: every value a client sends for a hooked column goes through the hook, so `Alpha` finds the
    stored `enc:Alpha`, and the stored text itself finds nothing."""
    assert selected(session, {'secret': ['Alpha']}) == [1]
    assert selected(session, {'secret': ['enc:Alpha']}) == []


@pytest.mark.usefixtures('item_rows')
def test_a_json_selection_is_read_by_its_values_and_never_by_the_null_flag(session: Session):
    """SPEC-F47.7, decision 020: SearchPanes sends an object keyed by index, an idle empty pane, and a
    `searchPanes_null` flag that is false here; a JSON `0` or `false` on a string column is its JSON text, which the
    flag would wrongly call the empty option."""
    body: dict[str, Any] = {
        'searchPanes': {'colour': {'0': 'blue'}, 'note': {}},
        'searchPanes_null': {'colour': {'0': False}, 'note': {}},
    }
    assert item_ids(items.fetch_sync(item_request(**body), session)) == [3]
    session.execute(
        people.insert(), [{'id': 15, 'team': '0', 'secret': 's'}, {'id': 16, 'team': 'false', 'secret': 's'}]
    )
    assert selected(session, {'colour': [0]}) == [5]
    assert selected(session, {'colour': [False]}) == [6]


@pytest.mark.usefixtures('item_rows')
@pytest.mark.parametrize(
    ('panes', 'code'),
    [
        ({'colour': [f'v{n}' for n in range(257)]}, 'invalid_filter'),
        ({'colour': [f'v{n}' for n in range(256)], 'note': [f'v{n}' for n in range(257)]}, 'invalid_filter'),
        ({'colour': ['a' * 256]}, 'value_too_long'),
        ({'colour': ['a\tb']}, 'invalid_character'),
    ],
    ids=['257-values', '256-and-257', '256-code-points', 'tab'],
)
def test_a_pane_is_bounded_as_any_list_and_value_the_client_sends(session: Session, panes: dict[str, Any], code: str):
    """SPEC-F47.8, PRD-F38, PRD-F14, PRD-F15: unbounded, a pane is query work without limit, and a control character
    once cut a pattern short on SQLite."""
    refused(items.fetch_sync(item_request(searchPanes=panes), session), code)


@pytest.mark.usefixtures('item_rows')
def test_panes_count_among_the_lists_of_a_request(session: Session):
    """SPEC-F47.8, PRD-F38: two panes of 256 values are answered, and a third list of one value takes the request over
    the 512 values all lists hold together. Not counted, panes would let a request past the bound."""
    full = {'colour': ['red', *(f'v{n}' for n in range(255))], 'note': [f'v{n}' for n in range(256)]}
    assert selected(session, full) == []  # `note` holds none of its values
    one_more: dict[str, Any] = {'column_search': {'name': {'multi_values': ['Red Apple']}}}
    refused(items.fetch_sync(item_request(searchPanes=full, **one_more), session))


async def test_the_async_fetch_answers_a_selection_and_its_lists(async_session: AsyncSession):
    """SPEC-F47.1, SPEC-R8.1 through `fetch`, which runs its statements by its own lines."""
    await async_session.execute(people.insert(), ITEM_ROWS)
    dialect = async_session.get_bind().dialect.name
    response = await items.fetch(item_request(searchPanes={'colour': ['blue']}, **PANE_OPTIONS), async_session)
    assert item_ids(response) == [3]
    colour = listed(response)['colour']
    if dialect in ('mysql', 'mariadb', 'mssql'):
        assert len(colour) == 3
    else:
        assert colour == [option('RED'), option('blue'), option('red'), option('reddish')]


@pytest.mark.usefixtures('item_rows')
def test_an_option_list_holds_each_distinct_value_with_its_rows_in_code_point_order(session: Session):
    """SPEC-R8.1: `RED` before `blue` is code-point order, not the collation's, and each `label` is its `value` (no
    markup to escape). Under a case-insensitive collation `red` and `RED` are one value of the database, so one entry
    of 2 rows; which spelling the database gives is not stated (PRD-R8), so the test takes either."""
    colour = listed(items.fetch_sync(item_request(**PANE_OPTIONS), session))['colour']
    if not case_folded_by_collation(session):
        assert colour == [option('RED'), option('blue'), option('red'), option('reddish')]
        return
    values = [entry['value'] for entry in colour]
    assert len(values) == 3
    assert values == sorted(values)
    assert {entry['value'].lower(): entry['total'] for entry in colour} == {'red': 2, 'blue': 1, 'reddish': 1}
    assert all(entry['count'] == entry['total'] and entry['label'] == entry['value'] for entry in colour)


@pytest.mark.usefixtures('item_rows')
def test_option_lists_are_ordered_by_type_with_the_empty_entry_last_and_labels_escaped(session: Session):
    """SPEC-R8.2: numbers as numbers (`17` after `8`), booleans as `false` and `true`, NULL and `''` one empty entry
    last with `value` None; `"` escaped in the label and kept in the value, which a selection sends back."""
    lists = listed(items.fetch_sync(item_request(**PANE_OPTIONS), session))
    assert lists['price'] == [option('7'), option('8'), option('17'), empty_option(1)]
    assert lists['active'] == [option('false'), option('true', 2), empty_option(1)]
    assert lists['note'] == [option('5" pipe', label='5&quot; pipe'), option('x_y'), empty_option(2)]


@pytest.mark.usefixtures('item_rows')
def test_a_label_is_html_escaped_and_its_value_selects_the_row(session: Session):
    """SPEC-R8.3, PRD-R7: SearchPanes writes a label into the page as HTML (decision 020), so stored markup must not
    become markup there; the value stays the stored text, or selecting it would find nothing."""
    markup = '<b>&\'"'
    session.execute(people.insert(), [{'id': 15, 'team': markup, 'secret': 's'}])
    colour = listed(items.fetch_sync(item_request(**PANE_OPTIONS), session))['colour']
    assert option(markup, label='&lt;b&gt;&amp;&#x27;&quot;') in colour
    assert selected(session, {'colour': [markup]}) == [5]


@pytest.mark.usefixtures('item_rows')
@pytest.mark.parametrize('limited_by', ['base-filter', 'scope'])
def test_option_lists_read_the_base_filter_and_the_scope_and_nothing_else(session: Session, limited_by: str):
    """SPEC-R8.4: a list that ignored the base filter would offer values the user may not see; one that read the
    request's search would change under the user while they type."""
    keep = people.c.age > 7
    table = item_table(base_filter=keep) if limited_by == 'base-filter' else items
    scope = keep if limited_by == 'scope' else None
    for search in ('', 'apple'):
        params = item_request(search={'value': search}, **PANE_OPTIONS)
        colour = listed(table.fetch_sync(params, session, scope=scope))['colour']
        assert colour == [option('blue'), option('reddish')], search


@pytest.mark.usefixtures('item_rows')
def test_option_lists_are_keyed_by_data_and_only_where_the_request_asks_for_them(session: Session):
    """SPEC-R8.6: SearchPanes reads a list by the column's `data` (decision 020); a list under the declared name, one
    for a column the request does not show, or lists for a request that did not ask, would be answered for nothing
    (or, by name, not found)."""
    tint = {'colour': {'data': 'tint', 'name': 'colour'}}
    keyed = listed(items.fetch_sync(item_request(flags=tint, **PANE_OPTIONS), session))
    assert 'tint' in keyed
    assert 'colour' not in keyed
    shown = listed(items.fetch_sync(item_request(names=('id', 'colour'), **PANE_OPTIONS), session))
    assert set(shown) == {'colour'}
    for response in (
        items.fetch_sync(item_request(), session),
        items.fetch_sync(item_request(names=('id', 'name'), **PANE_OPTIONS), session),
    ):
        assert response.error is None
        assert response.searchPanes is None
        assert 'searchPanes' not in response.to_dict()


@pytest.mark.usefixtures('item_rows')
def test_a_column_over_max_options_gets_no_list_and_one_warning(session: Session, caplog: pytest.LogCaptureFixture):
    """SPEC-R8.7: a list is sent whole or not at all, never cut, and the operator learns which column and which bound.
    Under a case-insensitive collation `RED` is `red`, so a fifth colour keeps `colour` at 4 entries there."""
    if case_folded_by_collation(session):
        session.execute(people.insert(), [{'id': 15, 'team': 'green', 'secret': 's'}])
    capped = item_table(options=('colour', 'active'), max_options=3)
    with caplog.at_level(logging.DEBUG, logger='datatables_backend'):
        lists = listed(capped.fetch_sync(item_request(**PANE_OPTIONS), session))
    assert set(lists) == {'active'}
    assert logged(caplog) == ['datatables_too_many_options']
    [record] = caplog.records
    assert (getattr(record, 'column', None), getattr(record, 'max_options', None)) == ('colour', 3)
    only_colour = item_table(options=('colour',), max_options=3)
    assert only_colour.fetch_sync(item_request(**PANE_OPTIONS), session).searchPanes is None
    roomy = item_table(options=('colour',), max_options=4)
    assert len(listed(roomy.fetch_sync(item_request(**PANE_OPTIONS), session))['colour']) == 4


@pytest.mark.usefixtures('item_rows')
@pytest.mark.parametrize('counted', [False, True], ids=['lists', 'counts'])
async def test_a_column_whose_values_alone_are_over_the_cap_does_not_count_its_empty_rows(
    session: Session, async_session: AsyncSession, counted: bool
):
    """SPEC-R8.7: `colour`'s grouped statement finds 4 values, over `max_options=3`, so the column gets no list
    whatever its empty rows number; counting them anyway is a full scan where the column has no index (decision 021).
    `active` holds exactly 2 values under `max_options=2`: its empty rows decide, so they are counted, and its empty
    entry makes a third entry, over the cap. The same with the counts of `cascade`, read for a filtered request, and
    through `fetch` as through `fetch_sync`."""
    if case_folded_by_collation(session):  # `red` and `RED` are one entry: a fourth value keeps `colour` over the cap
        session.execute(people.insert(), [{'id': 15, 'team': 'green', 'secret': 's'}])
    session.commit()
    modes = CASCADE if counted else PANE_OPTIONS
    for name, max_options, statements in (('colour', 3, 1), ('active', 2, 2)):
        table = item_table(options=(name,), max_options=max_options)
        answered, read = lists_read(session, table, modes=modes, search={'value': 'apple'})
        assert (answered.searchPanes, len(read)) == (None, statements), name
        answered, read = await async_lists_read(async_session, table, modes=modes, search={'value': 'apple'})
        assert (answered.searchPanes, len(read)) == (None, statements), name


class StoredLevel(enum.Enum):
    """An enum stored by its members' values, SQLAlchemy's `values_callable`: `LOW` is stored as `low`."""

    LOW = 'low'
    HIGH = 'high'


def test_an_enum_column_storing_member_values_lists_and_selects_the_stored_text(session: Session):
    """SPEC-R8.23, PRD-R8: a selection is compared as sent with the stored text (PRD-F47), so the list must offer the
    stored `low`, not the member's name `LOW`, which finds no row (and on a native PostgreSQL enum is no label); the
    list read with the counts of `cascade` too."""
    levels = Table(
        'dtb_test_tags',
        MetaData(),
        SQLColumn('id', Integer, primary_key=True, autoincrement=False),
        SQLColumn(
            'level',
            Enum(StoredLevel, values_callable=lambda kind: [member.value for member in kind], native_enum=False),
        ),
    )
    levels.create(session.connection())
    session.execute(levels.insert(), [{'id': 1, 'level': StoredLevel.LOW}, {'id': 2, 'level': StoredLevel.HIGH}])
    table = SQLTable(levels, [Column('id'), Column('level', options=True)])
    lists = listed(table.fetch_sync(request('id', 'level', **PANE_OPTIONS), session))
    assert lists['level'] == [option('high'), option('low')]
    chosen = table.fetch_sync(request('id', 'level', searchPanes={'level': ['low']}, **CASCADE), session)
    assert ids(chosen) == [1]
    assert [(entry['value'], entry['count']) for entry in listed(chosen)['level']] == [('high', 0), ('low', 1)]


@pytest.mark.parametrize('asdecimal', [True, False], ids=['decimal', 'float'])
def test_a_numeric_column_holding_infinity_or_nan_lists_them_as_text_and_refuses_their_selection(
    session: Session, asdecimal: bool
):
    """SPEC-R8.24, PRD-R8: PostgreSQL's `numeric` holds `NaN`, `Infinity` and `-Infinity` and SQLite stores an
    infinity; listing one raised (no plain notation, no order with a NaN), so the column had no list on any request,
    with or without counts. Each is listed as its text in PostgreSQL's order, and selecting one is refused as `=` on
    it is (PRD-F25), while a finite entry still selects its row. A `Numeric(asdecimal=False)` hands back floats, which
    listed `-2.0` and `inf`: it is listed as the same column holding decimals, and its `1e-12` as written in plain
    notation, not cut to the 10 places SQLite's decimals keep (so it is left out of the decimal case there)."""
    dialect = session.get_bind().dialect.name
    if dialect not in ('sqlite', 'postgresql'):
        pytest.skip('SPEC-R8.24 is about NaN and infinity, which only PostgreSQL and SQLite hold in a decimal column')
    numbers = Table(
        'dtb_test_tags',
        MetaData(),
        SQLColumn('id', Integer, primary_key=True, autoincrement=False),
        SQLColumn('n', Numeric(asdecimal=asdecimal)),
    )
    numbers.create(session.connection())
    nan = ['NaN'] if dialect == 'postgresql' else []  # SQLite stores a NaN as NULL
    tiny = ['0.000000000001'] if dialect == 'postgresql' or not asdecimal else []
    stored = ['Infinity', '1.5', '-Infinity', '-2', *nan, *tiny]
    if dialect == 'postgresql':  # psycopg2 writes every non-finite Decimal as NaN: the database reads the text instead
        written = [{'id': row, 'n': value} for row, value in enumerate(stored, 1)]
        session.execute(text('INSERT INTO dtb_test_tags (id, n) VALUES (:id, CAST(:n AS NUMERIC))'), written)
    else:
        session.execute(numbers.insert(), [{'id': row, 'n': Decimal(value)} for row, value in enumerate(stored, 1)])
    table = SQLTable(numbers, [Column('id'), Column('n', options=True)])
    ordered = ['-Infinity', '-2', *tiny, '1.5', 'Infinity', *nan]
    assert listed(table.fetch_sync(request('id', 'n', **PANE_OPTIONS), session))['n'] == [
        option(value) for value in ordered
    ]
    chosen = table.fetch_sync(request('id', 'n', searchPanes={'n': ['1.5']}, **CASCADE), session)
    assert ids(chosen) == [2]
    assert {entry['value']: entry['count'] for entry in listed(chosen)['n']} == {
        value: int(value == '1.5') for value in ordered
    }
    for value in tiny:
        assert ids(table.fetch_sync(request('id', 'n', searchPanes={'n': [value]}), session)) == [len(stored)]
    for special in (value for value in ordered if not Decimal(value).is_finite()):
        refused(table.fetch_sync(request('id', 'n', searchPanes={'n': [special]}), session), 'invalid_number')


@pytest.mark.parametrize(
    ('max_options', 'error'), [(0, ValueError), ('5', TypeError), (True, TypeError)], ids=['zero', 'text', 'bool']
)
def test_max_options_that_is_no_positive_whole_number_fails_when_the_table_is_built(max_options: Any, error: type):
    """SPEC-R8.7: 0 would leave out every list with a warning per request, and `'5'` or `True` would compare as
    something other than the bound the integrator meant; found at start-up, not on a user's request."""
    with pytest.raises(error):
        SQLTable(people, [Column('id'), Column('team', options=True)], max_options=max_options)


@pytest.mark.usefixtures('item_rows')
def test_a_refused_request_reads_only_column_controls_lists_and_an_answered_one_reads_its_lists_after_the_page(
    session: Session,
):
    """SPEC-R8.8, SPEC-R8.20, PRD-E7: SearchPanes' and SearchBuilder's lists and the counts of a refused request would
    be work for an answer nobody reads, while ColumnControl empties its list and drops the user's ticks from an answer
    without its key (decision 023). So with `cascade` and `searchbuilder_options=True`, the request refused with
    `invalid_filter` runs exactly the list statements of an answered one (two per listed column, no count), the one
    refused with `page_out_of_range` runs them after its counts, and an answered one after the page."""
    table = item_table(searchbuilder_options=True)  # `colour`, `price`, `active` and `note` listed

    def statements_of(on: SQLTable, params: DTParams) -> tuple[DTResponse, list[str]]:
        sent: list[str] = []
        listen = lambda *args: sent.append(args[2])  # noqa: E731
        event.listen(session.get_bind(), 'before_cursor_execute', listen)
        try:
            response = on.fetch_sync(params, session)
        finally:
            event.remove(session.get_bind(), 'before_cursor_execute', listen)
        return response, [statement for statement in sent if 'dtb_test_people' in statement]

    _, list_statements = lists_read(session, table, modes={})
    assert len(list_statements) == 8
    mistake, mistake_sent = statements_of(table, item_request(searchPanes={'nope': ['x']}, **CASCADE))
    refused(mistake)
    assert (mistake.searchPanes, mistake.searchBuilder) == (None, None)
    assert set(column_control(mistake)) == {'colour', 'price', 'active', 'note'}
    assert sorted(mistake_sent) == sorted(list_statements)
    columns = [{'data': name, 'searchable': True, 'orderable': True} for name in ITEMS]
    beyond = {'draw': 1, 'start': 0, 'length': -1, 'columns': columns}
    _, plain_sent = statements_of(unlisted(table), parse_request(beyond, max_length=2))
    too_many, too_many_sent = statements_of(table, parse_request({**beyond, **CASCADE}, max_length=2))
    refused(too_many, 'page_out_of_range')
    assert (too_many.searchPanes, too_many.searchBuilder) == (None, None)
    assert set(column_control(too_many)) == {'colour', 'price', 'active', 'note'}
    assert too_many_sent[: len(plain_sent)] == plain_sent
    assert sorted(too_many_sent[len(plain_sent) :]) == sorted(list_statements)
    _, page_sent = statements_of(unlisted(table), item_request())
    answered, answered_sent = statements_of(table, item_request(**PANE_OPTIONS))
    assert listed(answered)
    assert answered_sent[: len(page_sent)] == page_sent
    assert len(answered_sent) > len(page_sent)


#: The SQL types `options=True` is declared on (SPEC-R8.9): never created, only declared
OPTION_TYPES = Table(
    'dtb_test_option_types',
    MetaData(),
    SQLColumn('id', Integer, primary_key=True),
    SQLColumn('text', String(20)),
    SQLColumn('kind', Enum('a', 'b', name='dtb_test_option_kind')),
    SQLColumn('whole', Integer),
    SQLColumn('exact', Numeric(10, 2)),
    SQLColumn('flag', Boolean),
    SQLColumn('real', Float),
    SQLColumn('doc', postgresql.JSON),
    SQLColumn('day', Date),
)


@pytest.mark.parametrize(
    ('source', 'column'),
    [
        (OPTION_TYPES, Column('text', searchable=False, options=True)),
        (OPTION_TYPES, Column('text', search_value=lambda text: f'enc:{text}', options=True)),
        (OPTION_TYPES, Column('day', options=True)),
        (OPTION_TYPES, Column('real', options=True)),
        (OPTION_TYPES, Column('doc', type='string', options=True)),
        (
            select(OPTION_TYPES.c.id, literal_column('text').label('untyped')).subquery(),
            Column('untyped', type='string', options=True),
        ),
        (OPTION_TYPES, Column('whole', type='string', options=True)),
    ],
    ids=['unsearchable', 'hooked', 'date', 'float', 'json', 'untyped-expression', 'integer-declared-string'],
)
def test_options_on_a_column_whose_values_cannot_be_listed_and_selected_fails_when_the_table_is_built(
    source: Any, column: Column
):
    """SPEC-R8.9: an unsearchable column's option could not be selected, a hooked one lists stored text the hook would
    change again, and a float's, a date's, a JSON's or an untyped expression's grouping and equality are not shown to
    agree (PRD-R8); an integer declared `string` would be selected as text. Each found at start-up, naming the column."""
    with pytest.raises(SchemaError, match=f'"{column.name}"'):
        SQLTable(source, [Column('id'), column])


def test_options_on_a_string_enum_integer_numeric_or_boolean_column_builds():
    """SPEC-R8.9: the types PRD-R8 accepts; a rule that refused one would leave a supported column without its list."""
    accepted = [Column(name, options=True) for name in ('text', 'kind', 'whole', 'exact', 'flag')]
    SQLTable(OPTION_TYPES, [Column('id'), *accepted])


# -- the options cache (PRD-C19) ---


def unlisted(table: SQLTable) -> SQLTable:
    """``table``, made by `item_table`, with no column declared `options=True`: it runs the same page statements and
    reads no list."""
    return UNLISTED[table]


def lists_read(
    session: Session,
    table: SQLTable,
    *,
    scope: ColumnElement[bool] | None = None,
    modes: dict[str, Any] = PANE_OPTIONS,
    **body: Any,
) -> tuple[DTResponse, list[str]]:
    """The answer to the `items` request ``body`` with the `searchPanes_options` ``modes``, and the statements it ran
    beyond the same request on the table with no list (`unlisted`): its list statements, which run after the page
    (SPEC-R8.8), and its counts. ColumnControl's lists are read on every request (SPEC-R8.18), so the request without
    ``modes`` is no baseline: it reads the lists, and warms the options cache."""
    sent: list[str] = []
    listen = lambda *args: sent.append(args[2])  # noqa: E731
    event.listen(session.get_bind(), 'before_cursor_execute', listen)
    try:
        unlisted(table).fetch_sync(item_request(**body), session, scope=scope)
        plain = [statement for statement in sent if 'dtb_test_people' in statement]
        sent.clear()
        response = table.fetch_sync(item_request(**body, **modes), session, scope=scope)
    finally:
        event.remove(session.get_bind(), 'before_cursor_execute', listen)
    asked = [statement for statement in sent if 'dtb_test_people' in statement]
    assert asked[: len(plain)] == plain
    return response, asked[len(plain) :]


async def async_lists_read(
    async_session: AsyncSession,
    table: SQLTable,
    *,
    scope: ColumnElement[bool] | None = None,
    modes: dict[str, Any] = PANE_OPTIONS,
    **body: Any,
) -> tuple[DTResponse, list[str]]:
    """`lists_read` through `fetch`."""
    sent: list[str] = []
    listen = lambda *args: sent.append(args[2])  # noqa: E731
    event.listen(async_session.get_bind(), 'before_cursor_execute', listen)
    try:
        await unlisted(table).fetch(item_request(**body), async_session, scope=scope)
        plain = [statement for statement in sent if 'dtb_test_people' in statement]
        sent.clear()
        response = await table.fetch(item_request(**body, **modes), async_session, scope=scope)
    finally:
        event.remove(async_session.get_bind(), 'before_cursor_execute', listen)
    asked = [statement for statement in sent if 'dtb_test_people' in statement]
    assert asked[: len(plain)] == plain
    return response, asked[len(plain) :]


#: SPEC-C19.1's requests: two plain ones, then one with a global search
THREE_DRAWS: tuple[dict[str, Any], ...] = ({}, {}, {'search': {'value': 'apple'}})


@pytest.mark.usefixtures('item_rows')
def test_a_cached_option_list_answers_the_next_request_without_reading_the_column(session: Session):
    """SPEC-C19.1: the lists SearchPanes asks for on every draw are read once per TTL (PRD-C19); the second and third
    requests answer the first's lists and run no grouped or empty count, also with a global search, which never changes
    a list (SPEC-R8.4). Catches an `options_cache` that is ignored, and one keyed by the request's search (the third
    request would read again)."""
    table = item_table(options=('colour', 'active'), options_cache=OptionsCache(ttl=60))
    answers = [lists_read(session, table, **body) for body in THREE_DRAWS]
    first = listed(answers[0][0])
    assert set(first) == {'colour', 'active'}
    assert [listed(response) for response, _ in answers] == [first, first, first]
    assert [len(read) for _, read in answers] == [4, 0, 0]  # each column's grouped and empty count, once


async def test_the_async_fetch_answers_a_cached_option_list_without_reading_the_column(async_session: AsyncSession):
    """SPEC-C19.1 through `fetch`, which reads its lists by its own lines."""
    await async_session.execute(people.insert(), ITEM_ROWS)
    table = item_table(options=('colour', 'active'), options_cache=OptionsCache(ttl=60))
    answers = [await async_lists_read(async_session, table, **body) for body in THREE_DRAWS]
    first = listed(answers[0][0])
    assert set(first) == {'colour', 'active'}
    assert [listed(response) for response, _ in answers] == [first, first, first]
    assert [len(read) for _, read in answers] == [4, 0, 0]


@pytest.mark.usefixtures('item_rows', 'no_full_collection')
def test_a_cached_option_list_is_read_again_after_the_ttl(session: Session):
    """SPEC-C19.2: a row of the new colour `teal` is not listed at once (the list is up to the TTL old, PRD-C19); a
    request after the TTL (0.3 s, waited out) reads the column again and lists it. Catches a list that never expires,
    and one that is not cached at all (`teal` listed at once)."""
    table = item_table(options=('colour',), options_cache=OptionsCache(ttl=0.3))
    params = item_request(**PANE_OPTIONS)
    first = listed(table.fetch_sync(params, session))['colour']
    session.execute(people.insert(), [{'id': 15, 'team': 'teal', 'secret': 's'}])
    assert listed(table.fetch_sync(params, session))['colour'] == first
    time.sleep(0.35)
    assert listed(table.fetch_sync(params, session))['colour'] == [*first, option('teal')]


#: SPEC-R8.4's `colour` list where `price` is above 7, and above 8
ABOVE_7 = [option('blue'), option('reddish')]
ABOVE_8 = [option('reddish')]


@pytest.mark.usefixtures('item_rows')
def test_one_options_cache_keeps_the_lists_of_each_scope_base_filter_and_column_apart(session: Session):
    """SPEC-C19.3, PRD-C15: a list shared across scopes or base filters that differ only in a bound value would show a
    user values from rows they may not see, and one keyed by the table alone would answer one column's list for
    another. The base filters are `price >= 8` and `>= 9` (the rows of the scopes), so that their statements are not
    the scopes' statements, which may share a list by PRD-C19. A key without the column would answer `active`'s list
    for `colour`, or read `active` again."""
    cache = OptionsCache(ttl=60)
    scoped = item_table(options=('colour',), options_cache=cache)
    asked = [
        lists_read(session, scoped, scope=people.c.age > 7),
        lists_read(session, scoped, scope=people.c.age > 8),
        lists_read(session, item_table(options=('colour',), base_filter=people.c.age >= 8, options_cache=cache)),
        lists_read(session, item_table(options=('colour',), base_filter=people.c.age >= 9, options_cache=cache)),
    ]
    assert [listed(response)['colour'] for response, _ in asked] == [ABOVE_7, ABOVE_8, ABOVE_7, ABOVE_8]
    assert [len(read) for _, read in asked] == [2, 2, 2, 2]
    both = item_table(options=('colour', 'active'), options_cache=cache)
    _, active_read = lists_read(session, both, names=('id', 'active'))
    response, colour_read = lists_read(session, both, names=('id', 'colour', 'active'))
    assert set(listed(response)) == {'colour', 'active'}
    assert len(active_read) == 2
    assert len(colour_read) == 2
    assert all('team' in statement and 'active' not in statement for statement in colour_read), colour_read


@pytest.mark.usefixtures('item_rows')
def test_a_cached_column_over_max_options_is_not_read_again_and_warns_once_per_ttl(
    session: Session, caplog: pytest.LogCaptureFixture
):
    """SPEC-C19.4, PRD-R8: the column over `max_options` is kept as such, so the second request neither reads it nor
    logs the WARNING again (a warning per draw floods the log), and still answers no list for it. Catches an
    over-the-bound column left out of the cache (read and logged on every request) and a cached one answered as an
    empty list."""
    if case_folded_by_collation(session):
        session.execute(people.insert(), [{'id': 15, 'team': 'green', 'secret': 's'}])
    table = item_table(options=('colour', 'active'), max_options=3, options_cache=OptionsCache(ttl=60))
    with caplog.at_level(logging.DEBUG, logger='datatables_backend'):
        first, first_read = lists_read(session, table)
        warned = logged(caplog)
        caplog.clear()
        second, second_read = lists_read(session, table)
    assert (warned, logged(caplog)) == (['datatables_too_many_options'], [])
    assert (set(listed(first)), set(listed(second))) == ({'active'}, {'active'})
    assert (len(first_read), second_read) == (3, [])  # `colour` one statement (SPEC-R8.7), `active` two


@pytest.mark.usefixtures('item_rows')
@pytest.mark.parametrize(
    ('column', 'entries', 'max_values', 'reads'),
    [('colour', 4, 6, [2, 2, 2]), ('colour', 4, 8, [2, 2, 0]), ('active', 3, 5, [2, 2, 2])],
    ids=['over', 'room', 'empty-entry-counts'],
)
def test_a_full_options_cache_drops_the_oldest_list(
    session: Session, column: str, entries: int, max_values: int, reads: list[int]
):
    """SPEC-C19.5: `colour` (4 entries) listed by two tables whose base filters differ (both keep every row): with room
    for 6 values T2's list drops T1's, which T1 then reads again; with room for 8 both stay. `active` (`false`, `true`
    and the empty entry, 3) with room for 5 shows that the empty entry counts (2 + 2 would fit). Breaks if the cache
    has no bound, counts lists rather than values, or leaves the empty entry out of the count."""
    if case_folded_by_collation(session):
        session.execute(people.insert(), [{'id': 15, 'team': 'green', 'secret': 's'}])
    cache = OptionsCache(ttl=60, max_values=max_values)
    first = item_table(options=(column,), base_filter=people.c.id > 0, options_cache=cache)
    second = item_table(options=(column,), base_filter=people.c.id > 1, options_cache=cache)
    asked = [lists_read(session, table) for table in (first, second, first)]
    assert [len(listed(response)[column]) for response, _ in asked] == [entries] * 3
    assert [len(read) for _, read in asked] == reads


@pytest.mark.parametrize('max_values', [0, -1])
def test_an_options_cache_bound_below_one_fails_when_it_is_built(max_values: int):
    """SPEC-C19.6: a cache that can hold no value would read every list on every request while it looked switched on;
    found at start-up, naming the argument. The default bound and TTL are those PRD-C19 states."""
    with pytest.raises(ValueError, match='max_values'):
        OptionsCache(max_values=max_values)
    default = OptionsCache()
    assert (default.max_values, default.ttl) == (100_000, 300)


@pytest.mark.parametrize('given', [TotalCache(), object()], ids=['total-cache', 'plain-object'])
def test_an_options_cache_that_is_no_options_cache_fails_when_the_table_is_built(given: Any):
    """SPEC-C19.6: a `TotalCache` given as `options_cache` (the two read alike) would fail on the first request that
    asks for lists, or never cache; found at start-up, naming the class to give."""
    with pytest.raises(TypeError, match='OptionsCache'):
        SQLTable(people, [Column('id'), Column('team', options=True)], options_cache=given)


@pytest.mark.usefixtures('item_rows')
def test_a_cleared_options_cache_reads_the_lists_again(session: Session):
    """SPEC-C19.6: `clear()` is how an application shows a change at once (PRD-C19); one that kept the lists would
    answer them until the TTL. Read, cached, cleared, read again, cached again: `active`'s 3 values fill the bound, so
    a `clear()` that forgot the values it held would drop the list read after it."""
    cache = OptionsCache(ttl=60, max_values=3)
    table = item_table(options=('active',), options_cache=cache)
    reads = [len(lists_read(session, table)[1]), len(lists_read(session, table)[1])]
    cache.clear()
    reads += [len(lists_read(session, table)[1]), len(lists_read(session, table)[1])]
    assert reads == [2, 0, 2, 0]


@pytest.mark.usefixtures('item_rows')
def test_without_an_options_cache_every_request_reads_its_lists(session: Session):
    """SPEC-C19.1, PRD-C19: the cache is off unless given; a table that cached by default would answer a list up to a
    TTL old that nobody asked to keep."""
    table = item_table(options=('colour',))
    asked = [lists_read(session, table) for _ in range(2)]
    assert listed(asked[0][0]) == listed(asked[1][0])
    assert [len(read) for _, read in asked] == [2, 2]


async def test_the_async_fetch_keeps_the_lists_of_two_scopes_apart(async_session: AsyncSession):
    """SPEC-C19.3 through `fetch`, which keys its lists by its own lines: a key without the scope would answer the
    first scope's values to the second."""
    await async_session.execute(people.insert(), ITEM_ROWS)
    table = item_table(options=('colour',), options_cache=OptionsCache(ttl=60))
    asked = [await async_lists_read(async_session, table, scope=people.c.age > above) for above in (7, 8)]
    assert [listed(response)['colour'] for response, _ in asked] == [ABOVE_7, ABOVE_8]
    assert [len(read) for _, read in asked] == [2, 2]


@pytest.mark.usefixtures('item_rows')
def test_a_list_longer_than_max_values_is_not_kept_and_drops_no_other(session: Session):
    """SPEC-C19.5: with room for 3 values, `active` (3) is kept and `colour` (4) cannot be; storing it must neither
    keep it (over the bound) nor empty the cache of `active` on its way out."""
    if case_folded_by_collation(session):
        session.execute(people.insert(), [{'id': 15, 'team': 'green', 'secret': 's'}])
    cache = OptionsCache(ttl=60, max_values=3)
    active = item_table(options=('active',), options_cache=cache)
    colour = item_table(options=('colour',), options_cache=cache)
    asked = [lists_read(session, table) for table in (active, colour, active, colour)]
    assert [len(read) for _, read in asked] == [2, 2, 0, 2]
    assert len(listed(asked[3][0])['colour']) == 4


@pytest.mark.usefixtures('item_rows')
def test_an_empty_list_counts_against_max_values(session: Session):
    """SPEC-C19.5: a scope that keeps no row has a list with no entry, which still counts one, so the lists of many
    empty scopes cannot pile up beyond the bound: with room for 1, the second drops the first."""
    cache = OptionsCache(ttl=60, max_values=1)
    table = item_table(options=('colour',), options_cache=cache)
    scopes = (people.c.age > 100, people.c.age > 101, people.c.age > 100)
    asked = [lists_read(session, table, scope=scope) for scope in scopes]
    assert [len(read) for _, read in asked] == [2, 2, 2]


@pytest.mark.usefixtures('item_rows')
def test_tables_with_different_max_options_keep_their_own_lists(session: Session):
    """SPEC-C19.7: with one cache, the table whose `max_options` is 3 keeps `colour` as over the bound; a table over
    the same rows with the default must still list it, not answer the other's "no list"."""
    if case_folded_by_collation(session):
        session.execute(people.insert(), [{'id': 15, 'team': 'green', 'secret': 's'}])
    cache = OptionsCache(ttl=60)
    capped = lists_read(session, item_table(options=('colour',), max_options=3, options_cache=cache))
    whole = lists_read(session, item_table(options=('colour',), options_cache=cache))
    assert capped[0].searchPanes is None
    assert len(listed(whole[0])['colour']) == 4
    assert [len(read) for _, read in (capped, whole)] == [1, 2]  # over the cap: no empty count (SPEC-R8.7)


# -- SearchPanes' cascade and view-total counts (PRD-R8) ---

#: SearchPanes' `searchPanes_options` in its cascade mode, its view-total mode and both (decision 022)
CASCADE: dict[str, Any] = {'searchPanes_options': {'cascade': True, 'viewCount': True, 'viewTotal': False}}
VIEW_TOTAL: dict[str, Any] = {'searchPanes_options': {'cascade': False, 'viewCount': True, 'viewTotal': True}}
BOTH_MODES: dict[str, Any] = {'searchPanes_options': {'cascade': True, 'viewCount': True, 'viewTotal': True}}
#: The `items` table listing `colour` and `active` (SPEC-R8.11)
counted_items = item_table(options=('colour', 'active'))

#: An expected list: (`total`, `count`) by value, None the empty entry
Counts = dict[str | None, tuple[int, int]]


def counts_of(response: DTResponse, folded: bool) -> dict[str, Counts]:
    """Each list's (`total`, `count`) by value. Where the collation ignores case (``folded``) by the lower-case value,
    as the spelling the database lists for `red` and `RED` is not stated (PRD-R8)."""
    return {
        name: {
            (entry['value'].lower() if folded and entry['value'] is not None else entry['value']): (
                entry['total'],
                entry['count'],
            )
            for entry in entries
        }
        for name, entries in listed(response).items()
    }


def case_folded(expected: Counts) -> Counts:
    """``expected`` where the collation ignores case: `red` and `RED` are one value, whose total and count are the
    sums of theirs. Holds only for a request whose filters do not tell `red` from `RED`."""
    merged: Counts = {}
    for value, (total, count) in expected.items():
        key = value.lower() if value is not None else None
        before = merged.get(key, (0, 0))
        merged[key] = (before[0] + total, before[1] + count)
    return merged


#: `colour` and `active` of SPEC-R8.11: the pane `active` `true` is the one changed last
ACTIVE_LAST_COLOUR: Counts = {'RED': (1, 1), 'blue': (1, 0), 'red': (1, 1), 'reddish': (1, 0)}
ACTIVE_LAST_ACTIVE: Counts = {'false': (1, 1), 'true': (2, 2), None: (1, 1)}


@pytest.mark.usefixtures('item_rows')
@pytest.mark.parametrize('modes', [CASCADE, VIEW_TOTAL, BOTH_MODES], ids=['cascade', 'view-total', 'both'])
def test_an_option_counts_its_rows_under_the_request_and_the_last_pane_leaves_out_its_own_selection(
    session: Session, modes: dict[str, Any]
):
    """SPEC-R8.11: SearchPanes shows `count` in these modes and hides an option whose count is 0 (decision 022). A
    count equal to `total` would offer `blue` and `reddish`, which no row with `active` `true` holds; a count under
    `active`'s own selection would leave `active` showing `true` alone, so a second value could not be added. The
    page still finds the rows of the selection."""
    params = item_request(searchPanes={'active': ['true']}, searchPanesLast='active', **modes)
    response = counted_items.fetch_sync(params, session)
    folded = case_folded_by_collation(session)
    assert counts_of(response, folded) == {
        'colour': case_folded(ACTIVE_LAST_COLOUR) if folded else ACTIVE_LAST_COLOUR,
        'active': ACTIVE_LAST_ACTIVE,
    }
    assert item_ids(response) == [1, 4]


@pytest.mark.usefixtures('item_rows')
@pytest.mark.parametrize(
    ('body', 'colour', 'active'),
    [
        (
            {'search': {'value': 'apple'}},
            {'RED': (1, 0), 'blue': (1, 0), 'red': (1, 1), 'reddish': (1, 0)},
            {'false': (1, 0), 'true': (2, 1), None: (1, 0)},
        ),
        (
            criterion('price', '>', '7'),
            {'RED': (1, 0), 'blue': (1, 1), 'red': (1, 0), 'reddish': (1, 1)},
            {'false': (1, 1), 'true': (2, 0), None: (1, 1)},
        ),
        (
            {'column_search': {'note': {'value': 'x_y'}}},
            {'RED': (1, 0), 'blue': (1, 1), 'red': (1, 0), 'reddish': (1, 0)},
            {'false': (1, 0), 'true': (2, 0), None: (1, 1)},
        ),
        (
            {'flags': {'note': {'columnControl': {'search': {'value': 'pipe', 'logic': 'contains', 'type': 'text'}}}}},
            {'RED': (1, 1), 'blue': (1, 0), 'red': (1, 0), 'reddish': (1, 0)},
            {'false': (1, 0), 'true': (2, 1), None: (1, 0)},
        ),
    ],
    ids=['global-search', 'searchbuilder', 'column-search', 'columncontrol'],
)
def test_every_filter_of_the_request_counts(session: Session, body: dict[str, Any], colour: Counts, active: Counts):
    """SPEC-R8.12: SearchPanes, counting the rows itself, counts under the whole table's search (decision 022); a
    count under the panes' selections only (SpryMedia's server, PRD section 5) would leave every count equal to its
    total here, where no pane is selected. `total` stays the rows under the base filter (SPEC-R8.1, SPEC-R8.2)."""
    response = counted_items.fetch_sync(item_request(**body, **CASCADE), session)
    folded = case_folded_by_collation(session)
    assert counts_of(response, folded) == {'colour': case_folded(colour) if folded else colour, 'active': active}


#: SPEC-R8.13's lists, by what `searchPanesLast` names, where case is told apart and where it is not: `colour` `red`
#: and `reddish` select `RED` too where the collation ignores case
LAST_PANE_COUNTS: dict[str, tuple[dict[str, Counts], dict[str, Counts]]] = {
    'colour': (
        {
            'colour': {'RED': (1, 1), 'blue': (1, 0), 'red': (1, 1), 'reddish': (1, 0)},
            'active': {'false': (1, 0), 'true': (2, 1), None: (1, 0)},
        },
        {
            'colour': {'blue': (1, 0), 'red': (2, 2), 'reddish': (1, 0)},
            'active': {'false': (1, 0), 'true': (2, 2), None: (1, 0)},
        },
    ),
    'active': (
        {
            'colour': {'RED': (1, 0), 'blue': (1, 0), 'red': (1, 1), 'reddish': (1, 0)},
            'active': {'false': (1, 1), 'true': (2, 1), None: (1, 0)},
        },
        {
            'colour': {'blue': (1, 0), 'red': (2, 2), 'reddish': (1, 0)},
            'active': {'false': (1, 1), 'true': (2, 2), None: (1, 0)},
        },
    ),
    'none': (
        {
            'colour': {'RED': (1, 0), 'blue': (1, 0), 'red': (1, 1), 'reddish': (1, 0)},
            'active': {'false': (1, 0), 'true': (2, 1), None: (1, 0)},
        },
        {
            'colour': {'blue': (1, 0), 'red': (2, 2), 'reddish': (1, 0)},
            'active': {'false': (1, 0), 'true': (2, 2), None: (1, 0)},
        },
    ),
}


@pytest.mark.usefixtures('item_rows')
@pytest.mark.parametrize(
    ('last', 'expected'),
    [
        ({'searchPanesLast': 'colour'}, 'colour'),
        ({'searchPanesLast': 'active'}, 'active'),
        ({}, 'none'),
        ({'searchPanesLast': 'nope'}, 'none'),
        ({'searchPanesLast': 'Colour'}, 'none'),
    ],
    ids=['colour', 'active', 'absent', 'no-such-pane', 'other-case'],
)
def test_only_the_pane_searchpanes_last_names_leaves_out_its_own_selection(
    session: Session, last: dict[str, Any], expected: str
):
    """SPEC-R8.13, SPEC-F47.9: with two panes selected, only the pane changed last counts without its own selection
    (decision 022): every pane leaving out its own would keep options in `colour` that SearchPanes hides, and none
    would stop a second value being added to the last pane. The name is matched as text to the pane keys, so `Colour`
    and an unknown name leave nothing out. `searchPanesLast` never changes the rows found: dropping the last pane's
    selection from the page would find row 4 (or rows 2 and 4)."""
    panes = {'colour': ['red', 'reddish'], 'active': ['true']}
    response = counted_items.fetch_sync(item_request(searchPanes=panes, **last, **CASCADE), session)
    folded = case_folded_by_collation(session)
    apart, together = LAST_PANE_COUNTS[expected]
    assert counts_of(response, folded) == (together if folded else apart)
    assert item_ids(response) == ([1, 4] if folded else [1])


@pytest.mark.usefixtures('item_rows')
def test_a_last_pane_with_no_list_leaves_nothing_out(session: Session):
    """SPEC-R8.13: `searchPanesLast` naming a selected pane that has no list (`price` is not declared `options=True`)
    leaves its selection in every list's counts, since no list is that pane's own. Leaving it out of the others would
    count `RED` and `true` (2) under `active` alone."""
    params = item_request(searchPanes={'active': ['true'], 'price': ['7']}, searchPanesLast='price', **CASCADE)
    response = counted_items.fetch_sync(params, session)
    folded = case_folded_by_collation(session)
    colour: Counts = {'RED': (1, 0), 'blue': (1, 0), 'red': (1, 1), 'reddish': (1, 0)}
    assert counts_of(response, folded) == {
        'colour': case_folded(colour) if folded else colour,
        'active': {'false': (1, 0), 'true': (2, 1), None: (1, 0)},
    }
    assert item_ids(response) == [1]


# -- SearchPanes keyed by a `data` that holds a dot or is a whole number (nested-object and array rows) ---

#: (declared columns, request `data` of each column, (pane key, selected value), first column's values answered): the
#: request column of each `data` is the declared column of that name (SPEC-P20.2), whose `field` is a real column
DATA_KEYED_SELECTIONS = [
    pytest.param(
        [Column('id'), Column('user.name', field='name')], ('id', 'user.name'), ('user.name', 'Bob'), [2], id='dotted'
    ),
    pytest.param(
        [Column('0', field='id', type='number'), Column('1', field='team')], ('0', '1'), ('1', 'blue'), [2, 5],
        id='integer-text',
    ),
    pytest.param(
        [Column('0', field='id', type='number'), Column('1', field='team')], ('0', '1'), ('0', '3'), [3],
        id='integer-number',
    ),
]  # fmt: skip


def data_keyed_requests(datas: tuple[str, ...], selection: tuple[str, str]) -> list[DTParams]:
    """The selection as the form DataTables posts it (with `searchPanes_null` and `searchPanesLast`, as captured) and
    as its JSON spelling."""
    pane, value = selection
    form = form_request(
        datas, (f'searchPanes[{pane}][0]', value), (f'searchPanes_null[{pane}][0]', 'false'), ('searchPanesLast', pane)
    )
    return [form, request(*datas, searchPanes={pane: {'0': value}}, searchPanesLast=pane)]


@pytest.mark.parametrize(('columns', 'datas', 'selection', 'expected'), DATA_KEYED_SELECTIONS)
def test_a_selection_keyed_by_a_dotted_or_integer_data_finds_its_rows_as_a_form_and_as_json(
    session: Session, columns: list[Column], datas: tuple[str, ...], selection: tuple[str, str], expected: list[Any]
):
    """SPEC-F47.10: a table whose rows are nested objects (`data: 'user.name'`) or arrays (`data: 1`) filters by
    SearchPanes' selection; before, the form that DataTables posts for it was a 422 (#390). A JSON body answers the
    same rows, so a form that parses but is read as another key does not pass."""
    keyed = SQLTable(people, columns)
    for params in data_keyed_requests(datas, selection):
        response = keyed.fetch_sync(params, session)
        assert response.error is None, response.error
        assert [row[datas[0]] for row in response.data] == expected


@pytest.mark.parametrize(('columns', 'datas', 'selection', 'expected'), DATA_KEYED_SELECTIONS)
async def test_the_async_fetch_finds_the_rows_of_a_selection_keyed_by_a_dotted_or_integer_data_too(
    async_session: AsyncSession,
    columns: list[Column],
    datas: tuple[str, ...],
    selection: tuple[str, str],
    expected: list[Any],
):
    """SPEC-F47.10 through `fetch`, which builds its query by its own lines."""
    keyed = SQLTable(people, columns)
    for params in data_keyed_requests(datas, selection):
        response = await keyed.fetch(params, async_session)
        assert response.error is None, response.error
        assert [row[datas[0]] for row in response.data] == expected


@pytest.mark.parametrize(
    ('id_data', 'team_data', 'active_data'), [('id', 'user.name', 'active'), ('0', '1', '2')], ids=['dotted', 'integer']
)
def test_a_last_pane_keyed_by_a_dotted_or_integer_data_leaves_out_its_own_selection_in_its_list(
    session: Session, id_data: str, team_data: str, active_data: str
):
    """SPEC-R8.25: SearchPanes' cascade names the pane changed last by that `data` in `searchPanesLast`, so the counts
    of its list do not hold its own selection. Compared with the same request on columns whose `data` is plain
    (`team`, `active`), whose rows are checked by SPEC-R8.13: a pane key that is read as no pane leaves the list
    counting its own selection. The integer case keys both panes by a whole number, as an array-row table sends
    them: an integer key beside a text key already parses."""
    plain = SQLTable(people, [Column('id'), Column('team', options=True), Column('active', options=True)])
    keyed = SQLTable(
        people,
        [
            Column(id_data, field='id'),
            Column(team_data, field='team', options=True),
            Column(active_data, field='active', options=True),
        ],
    )
    cascade = [
        ('searchPanes_options[cascade]', 'true'),
        ('searchPanes_options[viewCount]', 'true'),
        ('searchPanes_options[viewTotal]', 'false'),
    ]
    form = form_request(
        (id_data, team_data, active_data),
        (f'searchPanes[{team_data}][0]', 'red'),
        (f'searchPanes[{active_data}][0]', 'true'),
        ('searchPanesLast', team_data),
        *cascade,
    )
    panes = {'team': ['red'], 'active': ['true']}
    names = ('id', 'team', 'active')
    last = request(*names, searchPanes=panes, searchPanesLast='team', **CASCADE)
    expected = listed(plain.fetch_sync(last, session))
    unlast = listed(plain.fetch_sync(request(*names, searchPanes=panes, **CASCADE), session))
    assert expected['team'] != unlast['team']  # the comparison can tell the last pane from the others
    got = listed(keyed.fetch_sync(form, session))
    assert (got[team_data], got[active_data]) == (expected['team'], expected['active'])


def tinted(*, first_lists: bool, **settings: Any) -> SQLTable:
    """`team` and `name` are the declared columns of two request columns sent with the one `data` `tint`; ``settings``
    are `SQLTable`'s own."""
    columns = [Column('id'), Column('team', options=first_lists), Column('name', options=True)]
    return SQLTable(people, columns, **settings)


TINTS: dict[str, Any] = {
    'columns': [
        {'data': 'id', 'name': '', 'searchable': True},
        {'data': 'tint', 'name': 'team', 'searchable': True},
        {'data': 'tint', 'name': 'name', 'searchable': True},
    ],
}


@pytest.mark.parametrize('first_lists', [False, True], ids=['first-without-options', 'first-with-options'])
def test_a_pane_names_the_first_request_column_of_its_data_for_its_selection_and_for_its_list(
    session: Session, first_lists: bool
):
    """SPEC-F47.11, SPEC-R8.26: the selection filters the first request column sharing the `data` (`team`: rows 1 and
    3), and the list must be that column's, never the second's (`name`, whose options the first lacks): else the pane
    offers `Ann`, `Bob`, ... and selecting one of them filters `team` and finds nothing. With options on the first
    column the pane lists its values. SearchBuilder's list, keyed by `data` as a criterion's `origData` names its
    column (PRD-D6), follows the same rule."""
    keyed = tinted(first_lists=first_lists, searchbuilder_options=True)
    params = parse_request(
        {'draw': 1, 'start': 0, 'length': 10, **TINTS, 'searchPanes': {'tint': ['red']}, **PANE_OPTIONS}
    )
    response = keyed.fetch_sync(params, session)
    assert response.error is None, response.error
    assert [row['id'] for row in response.data] == [1, 3]
    if first_lists:
        assert [entry['value'] for entry in listed(response)['tint']] == ['blue', 'green', 'red']
        assert response.searchBuilder is not None
        assert [entry.value for entry in response.searchBuilder.options['tint']] == ['blue', 'green', 'red']
    else:
        assert (response.searchPanes, response.searchBuilder) == (None, None)


#: SPEC-R8.27's request columns: `tone` and `shade` are both the declared `colour`, by their `name`, and neither
#: `data` is the column's name
SHADED: list[dict[str, Any]] = [
    {'data': data, 'name': name, 'searchable': True}
    for data, name in [('id', ''), ('tone', 'colour'), ('shade', 'colour'), ('active', '')]
]
#: SPEC-R8.27's lists with `cascade`: only `blue` (row 3) is under both selections; `shade`, changed last, counts
#: under `tone`'s selection alone (rows 2 and 3)
SHADED_COUNTS: dict[str, Counts] = {
    'tone': {'RED': (1, 0), 'blue': (1, 1), 'red': (1, 0), 'reddish': (1, 0)},
    'shade': {'RED': (1, 0), 'blue': (1, 1), 'red': (1, 0), 'reddish': (1, 1)},
    'active': {'false': (1, 0), 'true': (2, 0), None: (1, 1)},
}


@pytest.mark.usefixtures('item_rows')
@pytest.mark.parametrize('counted', [True, False], ids=['cascade', 'no-counts'])
async def test_two_panes_of_one_column_each_carry_its_list_with_their_own_counts(
    session: Session, async_session: AsyncSession, *, counted: bool
):
    """SPEC-R8.27, through `fetch_sync` and `fetch`: a pane's list is read for its declared column and its counts for
    its own key. A list kept or looked up by the pane's key, or counts by the column's name, would fail, leave the
    counts equal to the totals, or give both panes the same counts."""
    session.commit()  # the async session reads the rows too
    params = parse_request(
        {
            'draw': 1,
            'start': 0,
            'length': 10,
            'columns': SHADED,
            'searchPanes': {'tone': ['reddish', 'blue'], 'shade': ['blue']},
            'searchPanesLast': 'shade',
            **(CASCADE if counted else PANE_OPTIONS),
        }
    )
    folded = case_folded_by_collation(session)
    expected = {key: case_folded(counts) if folded else counts for key, counts in SHADED_COUNTS.items()}
    if not counted:
        expected = {
            key: {value: (total, total) for value, (total, _) in counts.items()} for key, counts in expected.items()
        }
    for response in (counted_items.fetch_sync(params, session), await counted_items.fetch(params, async_session)):
        assert counts_of(response, folded) == expected
        assert item_ids(response) == [3]


#: A SQLite table whose `colour` ignores case, as MySQL's and SQL Server's default collations do
nocase_tints = Table(
    'dtb_test_nocase_tints',
    MetaData(),
    SQLColumn('id', Integer, primary_key=True),
    SQLColumn('colour', String(collation='NOCASE')),
    SQLColumn('active', Boolean),
)


@pytest.mark.parametrize('active', ['true', 'false'])
def test_a_count_belongs_to_its_entry_whichever_spelling_the_database_groups_by(active: str):
    """SPEC-R8.17: under a collation that ignores case `red` and `RED` are one entry, and the database may
    name a group by either spelling, a different one for the rows under the request than for every row. A count matched
    to its entry by the text would then read 0 for one of the two filters here (each keeps one spelling); each is 1.
    Run on SQLite's `NOCASE`, as CI's MySQL, MariaDB and SQL Server legs first showed it."""
    engine = create_engine('sqlite://')
    nocase_tints.metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(
            nocase_tints.insert(),
            [{'id': 1, 'colour': 'red', 'active': True}, {'id': 2, 'colour': 'RED', 'active': False}],
        )
    table = SQLTable(nocase_tints, [Column('id'), Column('colour', options=True), Column('active')])
    params = request('id', 'colour', 'active', searchPanes={'active': [active]}, searchPanesLast='active', **CASCADE)
    with Session(engine) as database_session:
        response = table.fetch_sync(params, database_session)
    engine.dispose()
    [entry] = listed(response)['colour']
    assert (entry['value'].lower(), entry['total'], entry['count']) == ('red', 2, 1)


@pytest.mark.usefixtures('item_rows')
def test_counts_are_read_only_when_they_can_differ_from_the_totals(session: Session):
    """SPEC-R8.14: a count is a second grouping under the request's filters, joined to the list's on the value
    (decision 022), work that a request filtering nothing, or one in the default mode, does not need: there `count`
    equals `total` and the list statements are the plain ones. A filtered request in cascade mode reads each list with
    its counts: per listed column one grouped statement and one of the empty rows, no more. Catches counts read on
    every request, counts never read, and counts read in statements of their own beside the lists (which a collation
    that ignores case would group by another spelling, SPEC-R8.11)."""
    unfiltered, unfiltered_read = lists_read(session, counted_items, modes=CASCADE)
    default, default_read = lists_read(session, counted_items, search={'value': 'apple'})
    cascade, cascade_read = lists_read(session, counted_items, modes=CASCADE, search={'value': 'apple'})
    for response in (unfiltered, default):
        assert all(entry['count'] == entry['total'] for entries in listed(response).values() for entry in entries)
    assert (len(unfiltered_read), len(default_read)) == (4, 4)
    assert not any('JOIN' in statement.upper() for statement in default_read), default_read
    assert len(cascade_read) == 4
    assert not set(cascade_read) & set(default_read), cascade_read
    assert sum('JOIN' in statement.upper() for statement in cascade_read) == 2, cascade_read
    assert cascade.error is None


@pytest.mark.usefixtures('item_rows')
def test_counts_are_read_on_every_request_and_attached_to_a_cached_list(session: Session):
    """SPEC-C19.9: on SQL a filtered request with `cascade` reads each list with its counts (decision 022), so
    neither comes from the cache: a cached count would show the first request's numbers, and a cached list
    beside fresh counts could name a group by another spelling. The list it reads replaces the cached one: `teal`,
    added since, is listed, and the request after it that filters nothing reads nothing and answers that list's totals
    as counts."""
    table = item_table(options=('colour', 'active'), options_cache=OptionsCache(ttl=60))
    body: dict[str, Any] = {'searchPanes': {'active': ['true']}, 'searchPanesLast': 'active'}
    _, first_read = lists_read(session, table, modes=CASCADE, **body)
    session.execute(
        people.insert(),
        [
            {'id': 15, 'team': 'red', 'active': True, 'secret': 's'},
            {'id': 16, 'team': 'teal', 'active': True, 'secret': 's'},
        ],
    )
    second, second_read = lists_read(session, table, modes=CASCADE, **body)
    assert (len(first_read), len(second_read)) == (4, 4)
    folded = case_folded_by_collation(session)
    colour: Counts = {'RED': (1, 1), 'blue': (1, 0), 'red': (2, 2), 'reddish': (1, 0), 'teal': (1, 1)}
    assert counts_of(second, folded) == {
        'colour': case_folded(colour) if folded else colour,
        'active': {'false': (1, 1), 'true': (4, 4), None: (1, 1)},
    }
    unfiltered, unfiltered_read = lists_read(session, table, modes=CASCADE)
    assert unfiltered_read == []
    cached: Counts = {'RED': (1, 1), 'blue': (1, 1), 'red': (2, 2), 'reddish': (1, 1), 'teal': (1, 1)}
    assert counts_of(unfiltered, folded) == {
        'colour': case_folded(cached) if folded else cached,
        'active': {'false': (1, 1), 'true': (4, 4), None: (1, 1)},
    }


async def test_the_async_fetch_reads_a_list_with_its_counts_and_keeps_it(async_session: AsyncSession):
    """SPEC-C19.9 through `fetch`, which reads and keeps its lists by its own lines: a filtered request with `cascade`
    reads `colour` and `active` with their counts (two statements each) and keeps the lists, so the unfiltered request
    after it reads none; a column the cache holds as over the cap is neither read nor counted."""
    await async_session.execute(people.insert(), ITEM_ROWS)
    table = item_table(options=('colour', 'active'), options_cache=OptionsCache(ttl=60))
    body: dict[str, Any] = {'searchPanes': {'active': ['true']}, 'searchPanesLast': 'active'}
    counted, read = await async_lists_read(async_session, table, modes=CASCADE, **body)
    assert len(read) == 4
    assert sum('JOIN' in statement.upper() for statement in read) == 2, read
    assert {entry['value']: entry['count'] for entry in listed(counted)['active']} == {'false': 1, 'true': 2, None: 1}
    _, unfiltered_read = await async_lists_read(async_session, table, modes=CASCADE)
    assert unfiltered_read == []
    capped = item_table(options=('colour', 'active'), options_cache=OptionsCache(ttl=60), max_options=2)
    await async_lists_read(async_session, capped)
    response, capped_read = await async_lists_read(async_session, capped, modes=CASCADE, **body)
    assert len(capped_read) == 0
    assert response.searchPanes is None


@pytest.mark.usefixtures('item_rows')
def test_a_column_the_cache_holds_as_over_the_cap_is_not_counted(session: Session):
    """SPEC-C19.9: a column the options cache holds as over `max_options` is neither read nor counted by a filtered
    request with `cascade`: reading it with its counts on every such draw would scan the columns with the
    most values again, which the cache is there to stop. `active` (3 entries) is still read with its counts."""
    if case_folded_by_collation(session):  # `red` and `RED` are one entry: a fourth value keeps `colour` over the cap
        session.execute(people.insert(), [{'id': 15, 'team': 'green', 'secret': 's'}])
    table = item_table(options=('colour', 'active'), options_cache=OptionsCache(ttl=60), max_options=3)
    lists_read(session, table)
    response, read = lists_read(session, table, modes=CASCADE, search={'value': 'apple'})
    assert len(read) == 2
    assert sum('JOIN' in statement.upper() for statement in read) == 1, read
    assert set(listed(response)) == {'active'}


@pytest.mark.usefixtures('item_rows')
def test_a_column_over_the_cap_read_with_its_counts_warns_once(session: Session, caplog: pytest.LogCaptureFixture):
    """SPEC-R8.7, SPEC-R8.16: with no cache, a filtered request with `cascade` reads `colour` (4 entries) with its
    counts and finds it over `max_options=3`: no list, and one WARNING, not a second for its counts."""
    if case_folded_by_collation(session):  # `red` and `RED` are one entry: a fourth value keeps `colour` over the cap
        session.execute(people.insert(), [{'id': 15, 'team': 'green', 'secret': 's'}])
    table = item_table(options=('colour', 'active'), max_options=3)
    with caplog.at_level('WARNING', logger='datatables_backend'):
        response, _ = lists_read(session, table, modes=CASCADE, search={'value': 'apple'})
    assert set(listed(response)) == {'active'}
    assert [record.message for record in caplog.records] == ['datatables_too_many_options']


# -- ColumnControl's and SearchBuilder's option lists (PRD-R8) ---

#: The columns SPEC-R8.18 to SPEC-R8.21 declare `options=True`
EXTENSION_LISTED = ('colour', 'active', 'note')
#: The empty entry of a ColumnControl list: ColumnControl sends `''` back, which PRD-F45 reads as empty
EMPTY_ENTRY: dict[str, Any] = {'label': '', 'value': ''}


def entry(value: str, label: str | None = None) -> dict[str, Any]:
    return {'label': value if label is None else label, 'value': value}


#: SPEC-R8.18's ColumnControl lists of `active` and `note`, and SPEC-R8.21's SearchBuilder lists (no empty entry)
CC_ACTIVE = [entry('false'), entry('true'), EMPTY_ENTRY]
CC_NOTE = [entry('5" pipe', label='5&quot; pipe'), entry('x_y'), EMPTY_ENTRY]
SB_ACTIVE = CC_ACTIVE[:-1]
SB_NOTE = CC_NOTE[:-1]


def column_control(response: DTResponse) -> dict[str, list[dict[str, Any]]]:
    """ColumnControl's lists of an answer, refused or not, each entry as a dict."""
    assert response.columnControl is not None, 'the answer carries no ColumnControl lists'
    return {key: [option.model_dump() for option in entries] for key, entries in response.columnControl.items()}


def search_builder(response: DTResponse) -> dict[str, list[dict[str, Any]]]:
    """SearchBuilder's lists of an answer, each entry as a dict."""
    assert response.error is None, response.error
    assert response.searchBuilder is not None, 'the answer carries no SearchBuilder lists'
    return {key: [option.model_dump() for option in entries] for key, entries in response.searchBuilder.options.items()}


def assert_colour_entries(session: Session, entries: list[dict[str, Any]]) -> None:
    """`colour`'s entries in code-point order, as SPEC-R8.1's; under a collation that ignores case `red` and `RED` are
    one entry, whose spelling is not stated (PRD-R8)."""
    if not case_folded_by_collation(session):
        assert entries == [entry('RED'), entry('blue'), entry('red'), entry('reddish')]
        return
    assert len(entries) == 3
    assert all(option['label'] == option['value'] for option in entries)


@pytest.mark.usefixtures('item_rows')
def test_column_control_lists_each_listed_column_on_every_answer_with_an_empty_text_entry(session: Session):
    """SPEC-R8.18: ColumnControl sends no sign that a column has a list (decision 023), so a request without
    `searchPanes_options` gets them: `{label, value}`, the label escaped as SearchPanes' (PRD-R7), and the empty entry
    `''`, which ColumnControl sends back and PRD-F45 reads as empty (a `null` value would show no Empty button). With
    `searchPanes_options` too, ColumnControl's lists are the same and SearchPanes' keep their own form (`value` None,
    `total` and `count`): one read feeds both, and neither may take the other's entries."""
    table = item_table(options=EXTENSION_LISTED)
    response = table.fetch_sync(item_request(), session)
    assert response.error is None, response.error
    lists = column_control(response)
    assert set(lists) == set(EXTENSION_LISTED)
    assert_colour_entries(session, lists['colour'])
    assert (lists['active'], lists['note']) == (CC_ACTIVE, CC_NOTE)
    assert (response.searchPanes, response.searchBuilder) == (None, None)
    both = table.fetch_sync(item_request(**PANE_OPTIONS), session)
    assert column_control(both) == lists
    panes = listed(both)
    assert panes['active'] == [option('false'), option('true', 2), empty_option(1)]
    assert panes['note'] == [option('5" pipe', label='5&quot; pipe'), option('x_y'), empty_option(2)]


@pytest.mark.usefixtures('item_rows')
def test_column_control_lists_are_keyed_by_name_else_data_and_the_first_request_column_of_a_key_wins(
    session: Session, caplog: pytest.LogCaptureFixture
):
    """SPEC-R8.19: ColumnControl looks a list up by the column's `name`, then its `data` (decision 023); keyed by
    `data` alone, a column sent with a `name` finds no list. Two request columns of one `name` share one key, the first
    one's. A request listing no `options` column gets no key, and a column over `max_options` no entry, which hides the
    list, with the one WARNING of PRD-R8."""
    colour = item_table(options=('colour',))

    def keys(flags: dict[str, dict[str, Any]]) -> set[str]:
        return set(column_control(colour.fetch_sync(item_request(flags=flags), session)))

    assert keys({'colour': {'name': 'shade'}}) == {'shade'}
    assert keys({'colour': {'data': 'tint', 'name': 'colour'}}) == {'colour'}
    assert keys({'colour': {'name': ''}}) == {'colour'}
    named_x = {'note': {'name': 'x'}, 'colour': {'name': 'x'}}
    both = item_table(options=('colour', 'note'))
    shared = both.fetch_sync(item_request(names=('id', 'note', 'colour'), flags=named_x), session)
    assert column_control(shared) == {'x': CC_NOTE}
    unlisted_columns = items.fetch_sync(item_request(names=('id', 'name')), session)
    assert unlisted_columns.error is None, unlisted_columns.error
    assert (unlisted_columns.columnControl, 'columnControl' in unlisted_columns.to_dict()) == (None, False)
    if case_folded_by_collation(session):  # `red` and `RED` are one entry: a fifth colour keeps `colour` at 4
        session.execute(people.insert(), [{'id': 15, 'team': 'green', 'secret': 's'}])
    capped = item_table(options=('colour',), max_options=3)
    with caplog.at_level(logging.DEBUG, logger='datatables_backend'):
        over = capped.fetch_sync(item_request(), session)
    assert (over.columnControl, over.to_dict()['columnControl']) == ({}, {})
    assert logged(caplog) == ['datatables_too_many_options']


#: The requests SPEC-R8.20 refuses before the page: an undeclared pane (`invalid_filter`) and SearchBuilder's `price`
#: `=` `abc` (`invalid_number`, SPEC-E1.1)
REFUSED_BEFORE_THE_PAGE: list[tuple[dict[str, Any], str]] = [
    ({'searchPanes': {'nope': ['x']}}, 'invalid_filter'),
    (criterion('price', '=', 'abc'), 'invalid_number'),
]


@pytest.mark.usefixtures('item_rows')
@pytest.mark.parametrize('limited_by', ['base-filter', 'scope'])
def test_a_refused_answer_carries_column_controls_lists_under_the_base_filter_and_the_scope(
    session: Session, limited_by: str
):
    """SPEC-R8.20: an answer without ColumnControl's key empties its list and drops the user's ticks from the next
    request (decision 023), so a refusal carries the lists, read under the base filter and the scope as every list
    (SPEC-R8.4): one read without them would offer values the user may not see. `price` above 7 keeps `blue` and
    `reddish`."""
    keep = people.c.age > 7
    table = item_table(options=('colour',), base_filter=keep if limited_by == 'base-filter' else None)
    scope = keep if limited_by == 'scope' else None
    for body, code in REFUSED_BEFORE_THE_PAGE:
        response = table.fetch_sync(item_request(**body), session, scope=scope)
        refused(response, code)
        assert column_control(response) == {'colour': [entry('blue'), entry('reddish')]}, code
    columns = [{'data': name, 'searchable': True, 'orderable': True} for name in ITEMS]
    beyond = parse_request({'draw': 1, 'start': 0, 'length': -1, 'columns': columns}, max_length=1)
    too_many = table.fetch_sync(beyond, session, scope=scope)
    refused(too_many, 'page_out_of_range')
    assert column_control(too_many) == {'colour': [entry('blue'), entry('reddish')]}


@pytest.mark.usefixtures('item_rows')
def test_a_refused_request_answers_column_controls_lists_from_the_options_cache_without_a_statement(
    session: Session,
):
    """SPEC-R8.20, PRD-C19: a refusal reads the lists as an answer does, so a list the options cache holds is not read
    again; a refusal that bypassed the cache would read every listed column on each mistake the user types."""
    table = item_table(options=('colour',), options_cache=OptionsCache(ttl=60))
    first = table.fetch_sync(item_request(), session)
    sent: list[str] = []
    listen = lambda *args: sent.append(args[2])  # noqa: E731
    event.listen(session.get_bind(), 'before_cursor_execute', listen)
    try:
        mistake = table.fetch_sync(item_request(searchPanes={'nope': ['x']}), session)
    finally:
        event.remove(session.get_bind(), 'before_cursor_execute', listen)
    refused(mistake)
    assert column_control(mistake) == column_control(first)
    assert [statement for statement in sent if 'dtb_test_people' in statement] == []


async def test_the_async_fetch_answers_a_refusals_column_control_lists_from_the_options_cache(
    async_session: AsyncSession,
):
    """SPEC-R8.20, PRD-C19 through `fetch`, which reads ColumnControl's lists by its own lines: a list the options cache
    holds is not read again for a refusal."""
    await async_session.execute(people.insert(), ITEM_ROWS)
    table = item_table(options=('colour',), options_cache=OptionsCache(ttl=60))
    first = await table.fetch(item_request(), async_session)
    sent: list[str] = []

    def listen(*args: Any) -> None:
        sent.append(args[2])

    event.listen(async_session.get_bind(), 'before_cursor_execute', listen)
    try:
        mistake = await table.fetch(item_request(searchPanes={'nope': ['x']}), async_session)
    finally:
        event.remove(async_session.get_bind(), 'before_cursor_execute', listen)
    refused(mistake)
    assert column_control(mistake) == column_control(first)
    assert [statement for statement in sent if 'dtb_test_people' in statement] == []


@pytest.mark.usefixtures('item_rows')
def test_searchbuilder_lists_come_with_searchbuilder_options_keyed_by_data_without_an_empty_entry(
    session: Session,
):
    """SPEC-R8.21: SearchBuilder reads a list by `data` (decision 017), so `tint`, not the `name` `colour` that keys
    ColumnControl's; its own `null` condition selects the empty rows, so an empty entry would be a second way that
    SearchBuilder cannot send back. With `max_options=3` `colour` has no entry, and the others keep theirs. Without
    the table option there is no key: SearchBuilder breaks when one offered column has a list and the next none, and
    only the app knows which columns it offers."""
    table = item_table(options=EXTENSION_LISTED, searchbuilder_options=True)
    tint = {'colour': {'data': 'tint', 'name': 'colour'}}
    lists = search_builder(table.fetch_sync(item_request(flags=tint), session))
    assert set(lists) == {'tint', 'active', 'note'}
    assert_colour_entries(session, lists['tint'])
    assert (lists['active'], lists['note']) == (SB_ACTIVE, SB_NOTE)
    if case_folded_by_collation(session):  # `red` and `RED` are one entry: a fifth colour keeps `colour` at 4
        session.execute(people.insert(), [{'id': 15, 'team': 'green', 'secret': 's'}])
    capped = item_table(options=EXTENSION_LISTED, searchbuilder_options=True, max_options=3)
    assert search_builder(capped.fetch_sync(item_request(), session)) == {'active': SB_ACTIVE, 'note': SB_NOTE}
    off = item_table(options=EXTENSION_LISTED).fetch_sync(item_request(), session)
    assert off.error is None, off.error
    assert (off.searchBuilder, 'searchBuilder' in off.to_dict()) == (None, False)


@pytest.mark.parametrize('given', ['yes', 1], ids=['text', 'one'])
def test_searchbuilder_options_that_is_no_bool_fails_when_the_table_is_built(given: Any):
    """SPEC-R8.21: `'yes'` or `1` read as true would send lists the app did not mean to; found at start-up, naming
    the option."""
    with pytest.raises(TypeError, match='searchbuilder_options'):
        SQLTable(people, [Column('id'), Column('team', options=True)], searchbuilder_options=given)


@pytest.mark.usefixtures('item_rows')
def test_an_answer_holds_exactly_the_keys_of_the_lists_it_carries(session: Session):
    """SPEC-R5.2: a key DataTables' extensions do not read is drift; SearchPanes' lists come with ColumnControl's,
    SearchBuilder's with the table option, and each holds only its own `options`."""
    base = {'draw', 'recordsTotal', 'recordsFiltered', 'data'}
    panes = items.fetch_sync(item_request(**PANE_OPTIONS), session).to_dict()
    assert set(panes) == base | {'searchPanes', 'columnControl'}
    assert set(panes['searchPanes']) == {'options'}
    builder = item_table(searchbuilder_options=True).fetch_sync(item_request(), session).to_dict()
    assert set(builder) == base | {'columnControl', 'searchBuilder'}
    assert set(builder['searchBuilder']) == {'options'}


@pytest.mark.usefixtures('item_rows')
def test_one_read_per_listed_column_feeds_searchpanes_columncontrol_and_searchbuilder(session: Session):
    """SPEC-R8.22: the three keys come from one read of each listed column, two statements each (SPEC-R8.10); a read
    per key would double or triple the cost of every draw, which decision 021 measured at up to 70 times the rest of
    an unfiltered one. With an options cache holding the lists, none is read."""
    table = item_table(options=('colour', 'active'), searchbuilder_options=True)
    response, read = lists_read(session, table)
    assert len(read) == 4
    assert (
        set(listed(response)) == set(column_control(response)) == set(search_builder(response)) == {'colour', 'active'}
    )
    cached = item_table(options=('colour', 'active'), searchbuilder_options=True, options_cache=OptionsCache(ttl=60))
    lists_read(session, cached)
    response, read = lists_read(session, cached)
    assert read == []
    assert (
        set(listed(response)) == set(column_control(response)) == set(search_builder(response)) == {'colour', 'active'}
    )


async def test_the_async_fetch_answers_column_control_and_searchbuilder_lists_and_a_refusals_lists(
    async_session: AsyncSession,
):
    """SPEC-R8.18, SPEC-R8.20, SPEC-R8.21 through `fetch`, which reads its lists and answers its refusals by its own
    lines."""
    await async_session.execute(people.insert(), ITEM_ROWS)
    table = item_table(options=EXTENSION_LISTED, searchbuilder_options=True)
    answered = await table.fetch(item_request(), async_session)
    assert (column_control(answered)['note'], search_builder(answered)['note']) == (CC_NOTE, SB_NOTE)
    scope = people.c.age > 7
    mistake = await table.fetch(item_request(searchPanes={'nope': ['x']}), async_session, scope=scope)
    refused(mistake)
    assert mistake.searchBuilder is None
    assert column_control(mistake)['colour'] == [entry('blue'), entry('reddish')]
    columns = [{'data': name, 'searchable': True, 'orderable': True} for name in ITEMS]
    beyond = parse_request({'draw': 1, 'start': 0, 'length': -1, 'columns': columns}, max_length=1)
    too_many = await table.fetch(beyond, async_session, scope=scope)
    refused(too_many, 'page_out_of_range')
    assert column_control(too_many)['colour'] == [entry('blue'), entry('reddish')]


@pytest.mark.parametrize(
    ('value', 'code'),
    [
        ('a' * 1_000_000, 'value_too_long'),
        ('a|' * 500_000, 'invalid_filter'),
        ('^(a|' + 'b' * 1_000_000 + ')$', 'value_too_long'),
    ],
    ids=['one-long-value', 'many-values', 'anchored'],
)
def test_a_long_categorical_regex_is_read_in_memory_linear_in_its_length(session: Session, value: str, code: str):
    """SPEC-F16.9: a regex column search was tokenized into a list of pairs, one per character, before its values'
    length and count were checked: 1 MB held 82 MB, 4 MB 330 MB. Its values are read in one pass, keeping no more of a
    value than its bound needs and no more values than the list's bound; the answer is the same refusal."""
    params = request(*ALL, column_search={'name': {'value': value, 'regex': True}})
    tracemalloc.start()
    try:
        response = table.fetch_sync(params, session)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert response.errorCode == code
    assert peak < 15_000_000  # the 1 MB value itself, a copy or two, and no more


def test_requests_of_their_own_shapes_hold_a_bounded_cache_of_compiled_statements(tmp_path: Path):
    """SPEC-C17.7: a request decides its statements' shape (its columns, its order, its conditions), and SQLAlchemy
    kept each shape compiled in the engine's cache, 500 to 750 of them for the life of the process: a shape of a wide
    table compiles to about half a megabyte, so 600 orders of 300 columns held 380 MB. The library's statements are
    kept in a cache of their own, bounded by the SQL it holds: 240 orders of 150 columns, each a shape of its own (a
    permutation), hold a fifth of what the engine's cache kept of them."""
    engine = create_engine(f'sqlite:///{tmp_path / "wide.db"}')
    names = [f'c{number}' for number in range(150)]
    columns = Table(
        'dtb_test_wide',
        MetaData(),
        SQLColumn('id', Integer, primary_key=True),
        *(SQLColumn(name, String) for name in names),
    )
    columns.metadata.create_all(engine)
    wide = SQLTable(columns, [Column(name) for name in names], unique_key='c0')
    orders = [[(shift + 11 * place) % len(names) for place in range(len(names))] for shift in range(240)]
    with Session(engine) as database_session:
        wide.fetch_sync(request(*names), database_session)  # what every request shares is built once
        gc.collect()
        tracemalloc.start()
        try:
            before = tracemalloc.get_traced_memory()[0]
            for order in orders:
                by = [{'column': column, 'dir': 'asc'} for column in order]
                wide.fetch_sync(request(*names, order=by), database_session)
            gc.collect()
            held = tracemalloc.get_traced_memory()[0] - before
        finally:
            tracemalloc.stop()
    engine.dispose()
    assert held < 20_000_000, held  # about 8 MB; 40 MB in the engine's cache


def test_requests_of_long_lists_hold_a_bounded_cache_of_compiled_statements(tmp_path: Path):
    """SPEC-C17.7 for bound parameters: a list value costs about 690 bytes of compiled state for 3 characters of SQL,
    so a cache bounded by its SQL text alone held 88 MB for 60 requests of two lists of 200 to 250 numbers over 12
    columns. An entry weighs its bound parameters too."""
    engine = create_engine(f'sqlite:///{tmp_path / "lists.db"}')
    names = [f'c{number}' for number in range(12)]
    numbers = Table(
        'dtb_test_wide',
        MetaData(),
        SQLColumn('id', Integer, primary_key=True),
        *(SQLColumn(name, Integer) for name in names),
    )
    numbers.metadata.create_all(engine)
    listed = SQLTable(numbers, [Column('id'), *(Column(name, type='number') for name in names)])

    def lists(shape: int) -> DTParams:
        first, second = names[shape % 12], names[(shape * 5 + 3) % 12]
        values = '|'.join(str(value) for value in range(200 + shape % 50))
        searches = {name: {'value': values, 'regex': True} for name in (first, second)}
        return request('id', *names, column_search=searches, order=[{'column': 1 + shape % 12, 'dir': 'asc'}])

    with Session(engine) as database_session:
        listed.fetch_sync(lists(0), database_session)
        gc.collect()
        tracemalloc.start()
        try:
            before = tracemalloc.get_traced_memory()[0]
            for shape in range(1, 121):
                listed.fetch_sync(lists(shape), database_session)
            gc.collect()
            held = tracemalloc.get_traced_memory()[0] - before
        finally:
            tracemalloc.stop()
    engine.dispose()
    assert held < 25_000_000, held  # about 15 MB


def test_a_repeated_request_of_many_conditions_is_compiled_once(tmp_path: Path):
    """SPEC-C17.7: a statement kept in the library's cache is compiled once however many conditions it holds; compiled
    afresh each time, a one-word search over 300 columns cost its full compile on every draw."""
    engine = create_engine(f'sqlite:///{tmp_path / "people.db"}')
    people.metadata.create_all(engine)
    names = [f'e{number}' for number in range(59)]
    wide = SQLTable(people, [Column(name, field='email_address') for name in names])
    hits: list[bool] = []

    @event.listens_for(engine, 'before_cursor_execute')
    def record(*arguments: Any) -> None:  # the test's own engine: whether each statement came from a cache
        hits.append(arguments[4].cache_hit == engine.dialect.CACHE_HIT)

    params = request(*names, search={'value': ' '.join(LARGEST_WORDS.split()[:16])})
    with Session(engine) as database_session:
        wide.fetch_sync(params, database_session)
        first = len(hits)
        wide.fetch_sync(params, database_session)
    engine.dispose()
    assert hits[first:] == [True] * (len(hits) - first) and len(hits) > first, hits


def _numbers_table(
    tmp_path: Path, sql_type: Any, values: list[Any], stored_type: Any = Numeric
) -> tuple[Engine, Table]:
    """A table of one number column holding ``values`` on SQLite, which stores what it is given, and the same table
    declared with ``sql_type``, as the app would reflect or declare it on its own database."""
    tmp_path.mkdir(exist_ok=True)
    engine = create_engine(f'sqlite:///{tmp_path / "numbers.db"}')
    stored = Table(
        'dtb_test_numbers', MetaData(), SQLColumn('id', Integer, primary_key=True), SQLColumn('n', stored_type)
    )
    stored.metadata.create_all(engine)  # SQLite writes no other dialect's type
    with engine.begin() as connection:
        connection.execute(stored.insert(), [{'id': index, 'n': value} for index, value in enumerate(values, 1)])
    declared = Table(
        'dtb_test_numbers', MetaData(), SQLColumn('id', Integer, primary_key=True), SQLColumn('n', sql_type)
    )
    return engine, declared


@pytest.mark.parametrize('sql_type', [oracle.NUMBER(10, 2), oracle.NUMBER()], ids=['NUMBER(10,2)', 'NUMBER'])
def test_an_oracle_number_is_compared_as_the_decimal_it_holds(tmp_path: Path, sql_type: Any):
    """SPEC-F25.19 (#533): SQLAlchemy's `oracle.NUMBER`, which Oracle's reflection gives every NUMBER column, is both
    a `Numeric` and an `Integer`; read as a 32-bit integer, `< 7.5` became `<= 7` and found nothing, `> 7.2` became
    `>= 8`, and `= 3000000000` was refused. It is compared as a decimal."""
    engine, numbers = _numbers_table(tmp_path, sql_type, [Decimal('12.50'), Decimal('7.25'), 3_000_000_000])
    table = SQLTable(numbers, [Column('id'), Column('n')])
    with Session(engine) as database_session:
        found = {
            condition: ids(table.fetch_sync(request('id', 'n', **criterion('n', condition, value)), database_session))
            for condition, value in (('<', '7.5'), ('>', '7.2'), ('=', '3000000000'))
        }
    engine.dispose()
    assert found == {'<': [2], '>': [1, 2, 3], '=': [3]}


def test_duckdbs_wide_and_unsigned_integers_take_their_own_range(tmp_path: Path):
    """SPEC-F25.20 (#533): duckdb_engine's UBIGINT and HUGEINT are plain `Integer`s with no unsigned flag; read as
    32-bit, `= 3000000000` was refused. Each takes its own range: 3000000000 is found, and a negative number is no
    UBIGINT's, which is the user's mistake."""
    datatypes = pytest.importorskip('duckdb_engine.datatypes')
    for sql_type in (datatypes.UBigInteger(), datatypes.HugeInteger(), datatypes.VarInt()):
        engine, numbers = _numbers_table(tmp_path / type(sql_type).__name__, sql_type, [3_000_000_000, 7])
        table = SQLTable(numbers, [Column('id'), Column('n')])
        with Session(engine) as database_session:
            assert ids(table.fetch_sync(request('id', 'n', **criterion('n', '=', '3000000000')), database_session)) == [
                1
            ]
            negative = table.fetch_sync(request('id', 'n', **criterion('n', '=', '-1')), database_session)
        engine.dispose()
        assert negative.errorCode == ('invalid_number' if isinstance(sql_type, datatypes.UBigInteger) else None)


@pytest.mark.parametrize(
    ('sql_type', 'held', 'refused'), [(mssql.TINYINT(), 200, -1), (mysql.TINYINT(), -100, 200)], ids=['mssql', 'mysql']
)
def test_a_tinyint_takes_its_own_dialects_range(tmp_path: Path, sql_type: Any, held: int, refused: int):
    """SPEC-F25.21 (#533): SQL Server's TINYINT (`mssql.TINYINT`) holds 0 to 255, MySQL's of the same name -128 to
    127 unless it says it is unsigned. Read as MySQL's, SQL Server's `= 200` was refused although a row holds it."""
    engine, numbers = _numbers_table(tmp_path, sql_type, [held, 7], stored_type=Integer)
    table = SQLTable(numbers, [Column('id'), Column('n')])
    with Session(engine) as database_session:
        found = ids(table.fetch_sync(request('id', 'n', **criterion('n', '=', str(held))), database_session))
        outside = table.fetch_sync(request('id', 'n', **criterion('n', '=', str(refused))), database_session)
    engine.dispose()
    assert (found, outside.errorCode) == ([1], 'invalid_number')


@pytest.mark.parametrize('exact', ['^abc$', 'searchBuilder'])
def test_an_exact_match_on_a_binary_column_compares_the_texts_bytes(tmp_path: Path, exact: str):
    """SPEC-F9.21 (#534): a `LargeBinary` column was sent the client's text for its binder, which takes bytes and
    raised (a `TypeError` in memoryview): a request became a server error. It is sent the text's UTF-8 bytes, so the
    row that holds them matches, on every engine that compares bytes (Oracle's `BLOB` does not: docs/databases.md)."""
    engine, values = _numbers_table(tmp_path, LargeBinary(), [b'abc', b'xyz'], LargeBinary())
    table = SQLTable(values, [Column('id'), Column('n', type='string')])
    body = (
        criterion('n', '=', 'abc')
        if exact == 'searchBuilder'
        else {'column_search': {'n': {'value': exact, 'regex': True}}}
    )
    with Session(engine) as database_session:
        response = table.fetch_sync(request('id', 'n', **body), database_session)
    engine.dispose()
    assert (response.errorCode, ids(response)) == (None, [1])


@pytest.mark.parametrize(
    'sql_type',
    [BigInteger().with_variant(Integer(), 'sqlite'), Integer().with_variant(BigInteger(), 'sqlite')],
    ids=['narrower-variant', 'wider-variant'],
)
def test_an_integer_variant_takes_the_wider_range(tmp_path: Path, sql_type: Any):
    """SPEC-F25.22: SQLAlchemy's recipe for a key that autoincrements on SQLite, `BigInteger().with_variant(Integer(),
    'sqlite')`, keeps the 64-bit range it declares (SQLite's INTEGER holds 64 bits), and an `Integer` whose variant is
    a `BigInteger` takes the variant's. Read as the narrower one, `= 3000000000` was refused as outside a 32-bit
    integer."""
    engine, values = _numbers_table(tmp_path, sql_type, [3_000_000_000, 1])
    table = SQLTable(values, [Column('id'), Column('n', type='number')])
    with Session(engine) as database_session:
        response = table.fetch_sync(request('id', 'n', **criterion('n', '=', '3000000000')), database_session)
    engine.dispose()
    assert (response.errorCode, ids(response)) == (None, [1])


def test_the_lists_of_a_column_follow_its_variant(session: Session):
    """SPEC-F9.22: a `String` whose variant on PostgreSQL is `INET`, declared `options=True`: its list's empty count
    compared the column with `''`, which PostgreSQL refuses for an `INET`, so every answer, which carries
    ColumnControl's lists, was a server error. Elsewhere the column is text and lists the same."""
    stamps = Table(
        'dtb_test_stamps',
        MetaData(),
        SQLColumn('id', Integer, primary_key=True, autoincrement=False),
        SQLColumn('address', String(40).with_variant(postgresql.INET(), 'postgresql')),
    )
    stamps.create(session.connection())
    session.execute(stamps.insert(), [{'id': 1, 'address': '10.0.0.1'}, {'id': 2, 'address': None}])
    listed = SQLTable(stamps, [Column('id'), Column('address', type='string', options=True)])
    response = listed.fetch_sync(request('id', 'address'), session)
    assert response.error is None
    assert response.columnControl is not None
    assert [entry.value for entry in response.columnControl['address']] == ['10.0.0.1', '']


def test_a_binary_column_is_answered_whatever_its_bytes(tmp_path: Path):
    """SPEC-R1.2: a `LargeBinary` column holding bytes that are not UTF-8 made the answer a server error when it was
    written; such a cell is hex, and one that is UTF-8 its text, as before."""
    engine, values = _numbers_table(tmp_path, LargeBinary(), [b'\x00\xff', b'ok'], LargeBinary())
    table = SQLTable(values, [Column('id'), Column('n', type='string')])
    with Session(engine) as database_session:
        response = table.fetch_sync(request('id', 'n'), database_session)
    engine.dispose()
    assert [row['n'] for row in json.loads(response.model_dump_json())['data']] == ['00ff', 'ok']


class Opaque(UserDefinedType[Any]):
    """A type of the app's own that says nothing of its values (no `python_type`), stored as text."""

    cache_ok = True

    def get_col_spec(self, **_: Any) -> str:
        return 'VARCHAR(20)'


def _types_of(dialect: str) -> list[TypeEngine[Any]]:
    """Column types of ``dialect`` whose binder or server may refuse a client's text, or that the library does not
    know: every database's float and binary types, and each server's own."""
    own: dict[str, list[TypeEngine[Any]]] = {
        'postgresql': [
            postgresql.INET(),
            postgresql.CIDR(),
            postgresql.MACADDR(),
            postgresql.BIT(3),
            postgresql.MONEY(),
            postgresql.JSON(),
            postgresql.JSONB(),
            postgresql.ARRAY(String(10)),
            postgresql.INTERVAL(),
        ],
        'mysql': [mysql.YEAR(), mysql.BIT(3), mysql.JSON(), mysql.SET('a', 'b')],
        'mssql': [mssql.MONEY(), mssql.BIT()],
        'oracle': [oracle.BINARY_DOUBLE(), oracle.RAW(16), oracle.INTERVAL()],
        'sqlite': [JSON()],
    }
    own['mariadb'] = own['mysql']
    kept = [] if dialect == 'oracle' else [LargeBinary()]  # Oracle's BLOB is a stated exception (docs/databases.md)
    # A type whose variant for the database is another: the variant is what the database stores and compares
    variants = [String(40).with_variant(postgresql.INET(), 'postgresql').with_variant(oracle.BINARY_DOUBLE(), 'oracle')]
    return [Float(), Opaque(), *kept, *variants, *own.get(dialect, [])]


def test_an_exact_match_with_any_text_on_a_column_of_any_type_answers_and_never_raises(session: Session):
    """SPEC-F9.22 (#534): the client's text `abc`, an address, and addresses Python reads and PostgreSQL does not (a
    netmask, an IPv6 scope) reach a column of each type through a regex column
    search, a SearchBuilder `=` and a pane selection: each is answered, with rows, none or a user error's code, and
    none raises. Sent as it
    is, a type the library does not know reached its binder or the server, which refused it (a binary column's
    binder, PostgreSQL's `INET`, `JSONB` and `MONEY`, Oracle's `BINARY_DOUBLE`): a server error caused by a value.
    A `String` whose variant on the database is `INET` or `BINARY_DOUBLE` was classed by the `String`."""
    sql_types = _types_of(session.get_bind().dialect.name)
    values = Table(
        'dtb_test_stamps',
        MetaData(),
        SQLColumn('id', Integer, primary_key=True, autoincrement=False),
        *(SQLColumn(f'c{number}', sql_type) for number, sql_type in enumerate(sql_types)),
    )
    values.create(session.connection())
    session.execute(values.insert(), [{'id': 1}])
    session.commit()  # kept when a case fails and its transaction is rolled back
    names = [f'c{number}' for number in range(len(sql_types))]
    table = SQLTable(values, [Column('id'), *(Column(name, type='string') for name in names)])
    cases = [
        (sql_type, body)
        for name, sql_type in zip(names, sql_types, strict=True)
        for value in ('abc', '10.0.0.1', '10.0.0.1/255.0.0.0', 'fe80::1%1')
        for body in (
            {'column_search': {name: {'value': f'^{value}$', 'regex': True}}},
            criterion(name, '=', value),
            {'searchPanes': {name: [value]}},
        )
    ]
    raised, codes = [], set()
    for sql_type, body in cases:
        try:
            codes.add(table.fetch_sync(request('id', *names, **body), session).errorCode)
        except DBAPIError as error:  # every type's failure in one run
            session.rollback()
            raised.append((repr(sql_type), body, str(error.orig)[:80]))
    assert (raised, codes <= {None, *ERROR_CODES}) == ([], True), (raised, codes)


#: A column of `_storable` the server fills in itself (a rowversion), so the row is inserted without it
GENERATED = object()


def _storable(dialect: str, driver: str) -> list[tuple[TypeEngine[Any], object]]:
    """Every column type that ``dialect``'s SQLAlchemy module exports and a table can hold, each with one real value to
    store: the generic types and the dialect's own. Left out, as they cannot be created or hold a value without more
    than the table, or not on every server of the leg: PostgreSQL's HSTORE and CITEXT (an extension), its ENUM and
    DOMAIN (a named type that outlives the table; the generic Enum is not native for that reason); SQL Server's
    SQL_VARIANT (pyodbc reads none), and TEXT, NTEXT and IMAGE (deprecated, and the driver reads them as text or bytes
    as the types above do); Oracle's LONG, ROWID and BFILE, and VECTOR (Oracle 23ai; SQLAlchemy 2.0.31 has
    none); MariaDB's INET4 and INET6 (the MySQL legs share its list); SQLite's JSONB (SQLite 3.45; SQLAlchemy 2.0.31 has none); DuckDB's STRUCT, MAP and UNION (a type with
    parameters of its own); the generic Time on Oracle, which has no TIME type. SQLAlchemy has no multirange adapter for
    psycopg2, so a multirange is stored there from its text (and psycopg2 reads it as text)."""

    def multirange(*ranges: Range[Any]) -> object:
        if driver != 'psycopg2':
            return list(ranges)
        return '{' + ','.join(f'["{each.lower}","{each.upper}")' for each in ranges) + '}'

    stamp, day, clock = datetime(2026, 7, 14, 20, 0, 5), date(2026, 7, 14), day_time(20, 0, 5)
    aware = stamp.replace(tzinfo=UTC)
    token = uuid.UUID('12345678-1234-5678-1234-567812345678')
    blob = b'\x00\xff\x00\x01'
    generic: list[tuple[TypeEngine[Any], object]] = [
        (Integer(), 1),
        (BigInteger(), 3_000_000_000),
        (SmallInteger(), 7),
        (Float(), 1.5),
        (Double(), 2.5),
        (Numeric(10, 2), Decimal('12.50')),
        (Boolean(), True),
        (String(20), 'text'),
        (Text(), 'long text'),
        (Unicode(20), 'ünï'),
        (UnicodeText(), 'ünï long'),
        (Date(), day),
        (DateTime(), stamp),
        (Time(), clock),
        (Interval(), timedelta(days=1, seconds=5)),
        (LargeBinary(), blob),
        (JSON(), {'a': [1, 2]}),
        (Uuid(), token),
        (Enum('low', 'high', name='dtb_test_stamps_level', create_constraint=True, native_enum=False), 'low'),
        (PickleType(), {b'\x00\xff'}),  # what it unpickles to is the app's own object: here a set that holds bytes
    ]
    if dialect in ('postgresql', 'oracle', 'sqlite'):
        generic.append((DateTime(timezone=True), aware))
    own: dict[str, list[tuple[TypeEngine[Any], object]]] = {
        'postgresql': [
            (postgresql.INET(), '10.0.0.1'),
            (postgresql.CIDR(), '10.0.0.0/8'),
            (postgresql.MACADDR(), '08:00:2b:01:02:03'),
            (postgresql.MACADDR8(), '08:00:2b:01:02:03:04:05'),
            (postgresql.BIT(3), '101'),
            (postgresql.MONEY(), '1.50'),
            (postgresql.JSON(), {'a': 1}),
            (postgresql.JSONB(), {'a': 1}),
            (postgresql.ARRAY(String(10)), ['a', 'b']),
            (postgresql.ARRAY(Integer()), [1, 2]),
            (postgresql.INTERVAL(), timedelta(days=1)),
            (postgresql.INT4RANGE(), Range(1, 5)),
            (postgresql.INT8RANGE(), Range(1, 5)),
            (postgresql.NUMRANGE(), Range(Decimal('1.5'), Decimal('2.5'))),
            (postgresql.TSRANGE(), Range(stamp, stamp + timedelta(days=1))),
            (postgresql.TSTZRANGE(), Range(aware, aware + timedelta(days=1))),
            (postgresql.DATERANGE(), Range(day, day + timedelta(days=3))),
            (postgresql.INT4MULTIRANGE(), multirange(Range(1, 3), Range(5, 9))),
            (postgresql.INT8MULTIRANGE(), multirange(Range(1, 3), Range(5, 9))),
            (postgresql.NUMMULTIRANGE(), multirange(Range(Decimal('1.5'), Decimal('2.5')))),
            (postgresql.TSMULTIRANGE(), multirange(Range(stamp, stamp + timedelta(days=1)))),
            (postgresql.TSTZMULTIRANGE(), multirange(Range(aware, aware + timedelta(days=1)))),
            (postgresql.DATEMULTIRANGE(), multirange(Range(day, day + timedelta(days=3)))),
            (postgresql.UUID(), token),
            (postgresql.TSVECTOR(), 'a b'),
            (postgresql.TSQUERY(), 'a & b'),
            (postgresql.REGCLASS(), 'pg_class'),
            (postgresql.REGCONFIG(), 'english'),
            (postgresql.JSONPATH(), '$.a'),
            (postgresql.OID(), 12),
            (postgresql.BYTEA(), blob),
            (postgresql.DOUBLE_PRECISION(), 1.5),
            (postgresql.REAL(), 1.5),
        ],
        'mysql': [
            (mysql.YEAR(), 2026),
            (mysql.BIT(3), 5),
            (mysql.JSON(), {'a': 1}),
            (mysql.SET('a', 'b'), {'a', 'b'}),
            (mysql.ENUM('a', 'b'), 'a'),
            (mysql.BINARY(4), blob),
            (mysql.VARBINARY(4), blob),
            (mysql.TINYBLOB(), blob),
            (mysql.BLOB(), blob),
            (mysql.MEDIUMBLOB(), blob),
            (mysql.LONGBLOB(), blob),
            (mysql.TINYTEXT(), 'tiny'),
            (mysql.MEDIUMTEXT(), 'medium'),
            (mysql.LONGTEXT(), 'long'),
            (mysql.TINYINT(), 3),
            (mysql.MEDIUMINT(), 3),
            (mysql.DOUBLE(), 1.5),
            (mysql.DECIMAL(10, 2), Decimal('1.50')),
            (mysql.DATETIME(fsp=6), stamp),
            (mysql.TIMESTAMP(), stamp),
            (mysql.TIME(), timedelta(hours=20, seconds=5)),
        ],
        'mssql': [
            (mssql.MONEY(), Decimal('1.50')),
            (mssql.SMALLMONEY(), Decimal('1.50')),
            (mssql.BIT(), True),
            (mssql.UNIQUEIDENTIFIER(), token),
            (mssql.DATETIMEOFFSET(), aware),
            (mssql.DATETIME2(), stamp),
            (mssql.SMALLDATETIME(), stamp.replace(second=0)),
            (mssql.TIME(), clock),
            (mssql.TINYINT(), 3),
            (mssql.REAL(), 1.5),
            (mssql.VARBINARY(None), blob),
            (mssql.BINARY(4), blob),
            (mssql.XML(), '<a/>'),
            (mssql.JSON(), {'a': 1}),
            (mssql.ROWVERSION(), GENERATED),  # no insert can write one: the answer carries the server's own
        ],
        'oracle': [
            (oracle.BINARY_DOUBLE(), 1.5),
            (oracle.BINARY_FLOAT(), 1.5),
            (oracle.RAW(16), blob),
            (oracle.INTERVAL(), timedelta(days=1, seconds=5)),
            (oracle.BLOB(), blob),
            (oracle.CLOB(), 'clob'),
            (oracle.NCLOB(), 'nclob'),
            (oracle.NUMBER(10, 2), Decimal('12.50')),
            (oracle.VARCHAR2(20), 'varchar2'),
            (oracle.NVARCHAR2(20), 'nvarchar2'),
            (oracle.DATE(), stamp),
            (oracle.TIMESTAMP(timezone=True), aware),
        ],
        'sqlite': [(sqlite.JSON(), {'a': 1}), (sqlite.DATETIME(), stamp), (sqlite.DATE(), day), (sqlite.TIME(), clock)],
    }
    own['mariadb'] = own['mysql']
    if dialect == 'duckdb':
        from duckdb_engine import datatypes as duck  # pyright: ignore[reportMissingImports]  # the duckdb group

        own['duckdb'] = [
            (duck.UTinyInteger(), 3),
            (duck.USmallInteger(), 3),
            (duck.UInteger(), 3),
            (duck.UBigInteger(), 3),
            (duck.HugeInteger(), 3),
        ]
    kept = [
        (sql_type, value) for sql_type, value in generic if not (dialect == 'oracle' and isinstance(sql_type, Time))
    ]
    return [*kept, *own.get(dialect, [])]


def _stamped(session: Session) -> tuple[Table, list[str], list[TypeEngine[Any]]]:
    """`dtb_test_stamps` with one column of each storable type and one row holding the values, committed."""
    dialect = session.get_bind().dialect
    cases = _storable(dialect.name, dialect.driver)
    stamped = Table(
        'dtb_test_stamps',
        MetaData(),
        SQLColumn('id', Integer, primary_key=True, autoincrement=False),
        *(SQLColumn(f'c{number}', sql_type) for number, (sql_type, _) in enumerate(cases)),
    )
    stamped.create(session.connection())
    session.execute(
        stamped.insert(),
        [{'id': 1, **{f'c{number}': value for number, (_, value) in enumerate(cases) if value is not GENERATED}}],
    )
    session.commit()  # kept when a case fails and its transaction is rolled back
    return stamped, [f'c{number}' for number in range(len(cases))], [sql_type for sql_type, _ in cases]


def test_every_column_type_of_a_dialect_answers_a_page_that_serialises_or_fails_with_the_fix(session: Session):
    """SPEC-R1.3: a table with a column of every type the dialect's SQLAlchemy module exports and a table can hold
    (`_storable`), each holding a real value, answers a page that `model_dump_json()` and `to_dict()` write, or the
    fetch fails with an error that names the declared column and `RowHooks(shape=...)` (or the cast in SQL): never
    Pydantic's bare serialisation error. Which of the two each type gets is not pinned here: the driver decides what
    Python value it reads. Each type is fetched alone, so one failure does not hide another; the run collects them
    all."""
    stamped, names, sql_types = _stamped(session)
    failures = []
    for name, sql_type in zip(names, sql_types, strict=True):
        columns = SQLTable(stamped, [Column('id'), Column(name)])
        problem = unwritten(lambda columns=columns, name=name: columns.fetch_sync(request('id', name), session), name)
        if problem:
            session.rollback()
            failures.append((repr(sql_type), problem))
    assert failures == []


async def test_every_column_type_of_a_dialect_answers_an_async_page_that_serialises_or_fails_with_the_fix(
    session: Session, async_session: AsyncSession
):
    """SPEC-R1.3: the same table through an `AsyncSession`: the async driver gives other Python values for some types
    (asyncpg's `BitString` and `Range`, aiomysql's and asyncmy's own), and each is written or refused with the fix."""
    stamped, names, sql_types = _stamped(session)
    failures = []
    for name, sql_type in zip(names, sql_types, strict=True):
        columns = SQLTable(stamped, [Column('id'), Column(name)])
        problem = await unwritten_async(
            lambda columns=columns, name=name: columns.fetch(request('id', name), async_session), name
        )
        if problem:
            await async_session.rollback()
            failures.append((repr(sql_type), problem))
    assert failures == []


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


@dataclass(frozen=True)
class RankedMistake:
    """One of PRD-F48's mistakes of the app: the list, the table it is passed to, the request's columns, the exception,
    and what its message names beside `ranked`, so that the app knows what to change."""

    keys: object
    on: SQLTable
    names: tuple[str, ...]
    error: type[Exception]
    named: str


#: PRD-F48's mistakes. A `bool` or a `float` for an integer key is #549's reading of "a type the key column cannot hold"
RANKED_MISTAKES = [
    pytest.param(RankedMistake({2, 1}, table, ALL, TypeError, 'set'), id='a set, which is no sequence'),
    pytest.param(RankedMistake('12', table, ALL, TypeError, 'str'), id='a str'),
    pytest.param(RankedMistake(b'12', table, ALL, TypeError, 'bytes'), id='bytes'),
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
    nothing, a set whose order is lost), raised after the counts ran, checked on one of the two paths only, or told
    with a message the app cannot act on."""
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
    left out. Catches such a row dropped (keys matched in Python, not by the database), ranked at the place of the
    spelling that matched it, or put first, and case folding added to the comparison (PRD-D21) or missing from it."""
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
