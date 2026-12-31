"""DjangoTable (#442): a DataTables view over the request's Django QuerySet, answered by the SQL backend through
Django's own connection and cursor (#496, #497).

The tests run on a SQLite file, or on the leg's PostgreSQL where DTB_SQL_URL names one (tests/conftest.py,
`django_configured`). The `books` fixture recreates the app's tables (tests/djangoapp/models.py) and their rows before
each test. Where a test needs to see what reaches the database driver, `recorder` puts a recording stand-in in the
place Django keeps its driver connection (`DatabaseWrapper.connection`), which every statement and every call on the
connection passes, whichever way the library reaches it.
"""

import asyncio
from collections.abc import Callable
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager
from contextlib import contextmanager
from datetime import UTC
from datetime import date
from datetime import datetime
from decimal import Decimal
import importlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import threading
from types import ModuleType
from types import SimpleNamespace
from typing import Any
from typing import cast
from uuid import UUID
import warnings

import pytest
import sqlalchemy as sa
from sqlalchemy import event
from sqlalchemy.exc import SAWarning
from sqlalchemy.orm import Session

from datatables_backend import Column
from datatables_backend import DTParams
from datatables_backend import DTResponse
from datatables_backend import FullTextSearch
from datatables_backend import OptionsCache
from datatables_backend import RowHooks
from datatables_backend import SchemaError
from datatables_backend import TotalCache
from datatables_backend import VectorSearch
from datatables_backend import parse_request
from datatables_backend.sqlalchemy import SQLTable

from .conftest import DJANGO_ON_MYSQL
from .conftest import DJANGO_ON_POSTGRESQL
from .conftest import DJANGO_OTHER_DATABASE
from .conftest import DJANGO_VENDOR
from .conftest import IN_MEMORY
from .conftest import SQL_URLS
from .conftest import UNREACHABLE
from .conftest import Store
from .conftest import by_child_text
from .conftest import criterion
from .conftest import ranking
from .conftest import request
from .conftest import words_search

#: A case that only PostgreSQL's SQL can state (a `::` cast, a text search configuration)
ON_POSTGRESQL_ONLY = pytest.mark.skipif(
    not DJANGO_ON_POSTGRESQL, reason="PostgreSQL's SQL (a :: cast, a text search configuration), which the others lack"
)


def django_table(*args: Any, **kwargs: Any) -> Any:
    """`DjangoTable(*args, **kwargs)`, imported when a test runs: Django's models are importable only once Django is
    set up (the `books` fixture)."""
    from datatables_backend.django import DjangoTable

    return DjangoTable(*args, **kwargs)


def atomic() -> AbstractContextManager[Any]:
    """Django's ``transaction.atomic()``; typed, since without stubs its decorator reads as returning `object`."""
    from django.db import transaction

    return cast('AbstractContextManager[Any]', transaction.atomic())


def app() -> ModuleType:
    """The test app's models; importable only once Django is set up (the `books` fixture)."""
    return importlib.import_module('tests.djangoapp.models')


COLUMNS = [
    Column('id'),
    Column('title'),
    Column('author', field='author__name'),
    Column('price'),
    Column('published'),
    Column('stamped'),
    Column('in_print'),
    Column('pages'),
    Column('title_len'),
]
NAMES = tuple(column.name for column in COLUMNS)


def annotations() -> dict[str, Any]:
    from django.db.models.functions import Length

    return {'title_len': Length('title')}


def recreate_tables(alias: str) -> None:
    """The app's tables and Django's content types on the database of ``alias``, dropped and created again, empty."""
    from django.contrib.contenttypes.models import ContentType
    from django.db import connections

    connection = connections[alias]
    models = app()
    order = [ContentType, *(getattr(models, name) for name in RELATED_MODELS)]
    tables = connection.introspection.table_names()
    with connection.schema_editor() as editor:
        for model in reversed(order):  # Book's own drops its many-to-many table
            if model._meta.db_table in tables:
                editor.delete_model(model)
        for model in order:
            editor.create_model(model)
    ContentType.objects.clear_cache()  # its ids are of the dropped table


#: The app's models in the order their tables can be created (each after those it refers to)
RELATED_MODELS = (
    'Author', 'Profile', 'Tag', 'Shelf', 'Book', 'Placement', 'Novel', 'Note', 'Coded', 'CodedChild', 'Slugged', 'CodedLink',
)  # fmt: skip


@pytest.fixture
def books(django_configured: None) -> None:
    """The app's tables, dropped and created again, with six books, four authors and two tags. A title holds `%`, `'`,
    non-ASCII letters and a colon after a space (`a :b zzz`, which SQL of an app's own holds as a literal), an
    author's name `'`, `%` and a colon, one book has no author, one is stamped at midnight UTC, Zoë wrote two books and
    the book Plain has both tags."""
    models = app()
    recreate_tables('default')
    zoe, obrien, pure, colon = (
        models.Author.objects.create(name=name) for name in ('Zoë', "O'Brien", '100% Pure', 'a:b')
    )
    rows = [
        {'title': '50% off', 'author': pure, 'price': Decimal('12.30'), 'published': date(2024, 3, 5),
             'stamped': datetime(2024, 3, 5, 0, 0, tzinfo=UTC), 'in_print': True, 'pages': 10, 'meta': {'k': 'v'}, 'code': 'abc',
             'ref': UUID('6f1c2a4e-9b7d-4e2a-a1f0-3c5d8e9b0a12')},
        {'title': "It's café", 'author': zoe, 'price': Decimal('0.31'), 'published': date(2024, 3, 6),
             'stamped': datetime(2024, 3, 5, 23, 30, 0, 250000, tzinfo=UTC), 'in_print': False, 'pages': 200},
        {'title': 'Plain', 'author': obrien, 'price': None, 'published': None, 'stamped': datetime(2024, 3, 6, 0, 0, tzinfo=UTC),
             'in_print': None, 'pages': None},
        {'title': 'a :b zzz', 'author': colon, 'price': Decimal('99999999.99'), 'published': date(2023, 1, 1),
             'stamped': datetime(2024, 3, 4, 23, 59, 59, tzinfo=UTC), 'in_print': True, 'pages': 3},
        {'title': 'No author', 'author': None, 'price': Decimal('1.00'), 'published': date(2024, 12, 31), 'stamped': None,
             'in_print': False, 'pages': 7},
        {'title': 'Zoë again', 'author': zoe, 'price': Decimal('2.50'), 'published': date(2024, 1, 2),
             'stamped': datetime(2024, 1, 2, 12, 0, tzinfo=UTC), 'in_print': True, 'pages': 12},
    ]  # fmt: skip
    for row in rows:
        models.Book.objects.create(**row)
    models.Book.objects.get(title='Plain').tags.add(*(models.Tag.objects.create(name=name) for name in ('t1', 't2')))


@pytest.fixture
def relations(books: None) -> None:
    """The books with a relation of each kind: Plain is on two shelves (a `through` model) and has two notes (a
    GenericRelation), 50% off is on one shelf and has one note; Zoë and O'Brien have a profile (one to one); and the
    novel Saga, a book by multi-table inheritance."""
    models = app()
    s1, s2 = (models.Shelf.objects.create(name=name) for name in ('s1', 's2'))
    plain, off = models.Book.objects.get(title='Plain'), models.Book.objects.get(title='50% off')
    for position, (book, shelf) in enumerate([(plain, s1), (plain, s2), (off, s1)]):
        models.Placement.objects.create(book=book, shelf=shelf, position=position)
    for book, text in [(plain, 'n1'), (plain, 'n2'), (off, 'n3')]:
        models.Note.objects.create(content_object=book, text=text)
    for name, city in [('Zoë', 'Oslo'), ("O'Brien", 'Cork')]:
        models.Profile.objects.create(author=models.Author.objects.get(name=name), city=city)
    models.Novel.objects.create(title='Saga', genre='saga', pages=500)


def books_table() -> Any:
    """The books with their author's name across the foreign key and an annotation."""
    return django_table(app().Book, COLUMNS, annotations=annotations())


def every(*names: str, **body: Any) -> DTParams:
    """A request for every row (none of the tests has more than ten), ordered by the first column unless ``body``
    orders."""
    return request(*names, **{'order': [{'column': 0, 'dir': 'asc'}], **body})


def answered(answer: DTResponse) -> list[Any]:
    """The first declared column of each row, once the answer is known not to be refused."""
    assert answer.errorCode is None, answer.error
    return [next(iter(row.values())) for row in answer.data]


# -- Django's connection (#496) -----------------------------------------------------------------------------------


class RecordingCursor:
    """A driver cursor that records the SQL of each statement run on it."""

    def __init__(self, cursor: Any, statements: list[str]) -> None:
        self._cursor = cursor
        self._statements = statements

    def execute(self, sql: str, *args: Any, **kwargs: Any) -> Any:
        self._statements.append(sql)
        return self._cursor.execute(sql, *args, **kwargs)

    def executemany(self, sql: str, *args: Any, **kwargs: Any) -> Any:
        self._statements.append(sql)
        return self._cursor.executemany(sql, *args, **kwargs)

    def __iter__(self) -> Iterator[Any]:
        return iter(self._cursor)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._cursor, name)


class RecordingConnection:
    """A driver connection that records the name of each method called on it and each attribute set, and passes them
    on; each cursor it opens records its statements. Exhaustive for calls and statements on the connection by
    construction; it cannot see a call on an object read from it (``connection.info``), nor a second connection."""

    _OWN = frozenset({'driver', 'calls', 'statements'})

    def __init__(self, driver: Any) -> None:
        self.driver = driver  # the driver connection it stands in for
        self.calls: list[str] = []
        self.statements: list[str] = []

    def __getattr__(self, name: str) -> Any:
        value = getattr(self.driver, name)
        if not callable(value):
            return value

        def call(*args: Any, **kwargs: Any) -> Any:
            self.calls.append(name)
            result = value(*args, **kwargs)
            return RecordingCursor(result, self.statements) if name == 'cursor' else result

        return call

    def __setattr__(self, name: str, value: Any) -> None:
        if name in self._OWN:
            object.__setattr__(self, name, value)
            return
        self.calls.append(f'setattr {name}')
        setattr(self.driver, name, value)


@contextmanager
def recorder(alias: str) -> Iterator[RecordingConnection]:
    """Django's driver connection of ``alias`` replaced by a `RecordingConnection` on it while the block runs."""
    from django.db import connections

    wrapper = connections[alias]
    wrapper.ensure_connection()
    raw = wrapper.connection
    recording = RecordingConnection(raw)
    wrapper.connection = recording
    try:
        yield recording
    finally:
        wrapper.connection = raw


def in_transaction(raw: Any) -> bool:
    """Whether the driver connection has a transaction open, as the driver itself tells (sqlite3, psycopg 3), or as
    the server tells on MySQL and MariaDB, where mysqlclient does not: MariaDB's `@@in_transaction`, and on MySQL the
    session's open transaction outside autocommit in the performance schema (both MEASURED 2026-12-18 on 8.4.13 and
    12.3.3: 1 after a read under `autocommit(False)` or `START TRANSACTION`, 0 after a commit or rollback and in
    autocommit). InnoDB's `innodb_trx` still listed the transaction right after a rollback (MEASURED), so it is not
    used."""
    if DJANGO_ON_POSTGRESQL:
        return raw.info.transaction_status.name != 'IDLE'
    if DJANGO_ON_MYSQL:
        cursor = raw.cursor()
        try:
            cursor.execute(
                'SELECT @@in_transaction'
                if DJANGO_VENDOR == 'mariadb'
                else 'SELECT COUNT(*) FROM performance_schema.events_transactions_current WHERE THREAD_ID = '
                "PS_CURRENT_THREAD_ID() AND STATE = 'ACTIVE' AND AUTOCOMMIT = 'NO'"
            )
            return bool(cursor.fetchone()[0])
        finally:
            cursor.close()
    return raw.in_transaction


def is_read(sql: str) -> bool:
    """Whether a statement only reads: a SELECT (or WITH), a SHOW, or a PRAGMA that sets no value."""
    statement = sql.lstrip().upper()
    return statement.startswith(('SELECT', 'WITH', 'SHOW')) or (statement.startswith('PRAGMA') and '=' not in statement)


@pytest.mark.parametrize('django_commits', [True, False], ids=['django commits', 'django rolls back'])
def test_inside_atomic_a_fetch_sees_the_blocks_write_and_django_decides_its_fate(books: None, django_commits: bool):
    """SPEC-J1.2: Breaks when SQLAlchemy ends Django's transaction (a rollback on its first connect or when it gives the
    connection back erases the write; a commit keeps a write Django rolls back), or reads on a connection of its own,
    which cannot see the uncommitted write."""
    from django.db import transaction

    table = books_table()
    book = app().Book
    with atomic():
        book.objects.create(title='written in the block')
        answer = table.fetch_sync(every(*NAMES, search={'value': 'written in the block'}), book.objects.all())
        assert answered(answer)
        assert [row['title'] for row in answer.data] == ['written in the block']
        assert book.objects.filter(title='written in the block').exists()  # the fetch left the transaction as it was
        transaction.set_rollback(not django_commits)
    assert book.objects.filter(title='written in the block').exists() is django_commits


def test_a_fetch_reaches_djangos_connection_only_for_cursors_runs_only_reads_and_leaves_it_as_found(
    books: None, caplog: pytest.LogCaptureFixture
):
    """SPEC-J1.2: The recording test per engine: the first fetch on an alias (so SQLAlchemy's first connect, its dialect's
    `initialize`, runs under the recorder) calls nothing on Django's driver connection but ``cursor()``: no commit,
    rollback or close, no ``create_function`` (SQLite) or ``add_notice_handler`` (psycopg), no attribute set; every
    statement it runs reads; and afterwards Django holds the same connection, with no transaction open, and can use
    it. Breaks when a SQLAlchemy upgrade or a change to the connection proxy lets a new call or a session statement
    through. SQLAlchemy warns of nothing either: a dialect that falls back where the proxy refuses a call (MySQL's
    character set, read by `character_set_name()`) or that cannot cache its statements would warn in the app's log on
    every new engine; nor does it log an error, as its pool does for a connection it cannot close, on every request. Only this test uses the alias `recorded`, so only its first run in a process sees the first
    connect."""
    from django.db import connections

    book = app().Book
    table = django_table(book, COLUMNS, annotations=annotations())
    wrapper = connections['recorded']
    with recorder('recorded') as recording, warnings.catch_warnings():
        warnings.simplefilter('error', SAWarning)
        answer = table.fetch_sync(every(*NAMES, search={'value': 'café'}), book.objects.using('recorded').all())
        assert answered(answer) == [2]
        assert [call for call in recording.calls if call != 'cursor'] == []
        assert recording.statements
        assert [sql for sql in recording.statements if not is_read(sql)] == []
        assert wrapper.connection is recording
        assert not in_transaction(recording.driver)
    assert [record.getMessage() for record in caplog.records if record.name.startswith('sqlalchemy')] == []
    assert book.objects.using('recorded').count() == 6


def test_django_sees_every_statement_a_fetch_runs(books: None):
    """SPEC-J1.2: Every statement the fetch runs on Django's driver connection passes Django's cursor, so
    `execute_wrapper` and Django's query log (`connection.queries`, which `CaptureQueriesContext` and
    `TestCase.assertNumQueries` read) see the library's queries. Breaks when the library runs its statements on a
    cursor of the driver's own."""
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    seen: list[str] = []

    def wrapper(execute: Callable[..., Any], sql: str, params: Any, many: bool, context: Any) -> Any:
        seen.append(sql)
        return execute(sql, params, many, context)

    table = books_table()
    params = every(*NAMES, search={'value': 'café'})  # a date column's text is searched too: SQL holding no `%`
    table.fetch_sync(params, app().Book.objects.all())  # SQLAlchemy's first connect asks the server's settings, once
    with recorder('default') as recording, connection.execute_wrapper(wrapper):
        answer = table.fetch_sync(params, app().Book.objects.all())
    assert answered(answer) == [2]
    assert recording.statements
    assert seen == recording.statements
    with CaptureQueriesContext(connection) as logged:  # DEBUG's cursor, which formats each statement with its values
        assert answered(table.fetch_sync(params, app().Book.objects.all())) == [2]
    assert len(logged.captured_queries) == len(seen)


@pytest.mark.parametrize(
    ('body', 'rows', 'sent'),
    [({}, 6, 2), ({'search': {'value': 'café'}}, 1, 3)],
    ids=['plain', 'filtered'],
)
def test_an_ordinary_request_sends_todays_statements_and_no_more(
    books: None, body: dict[str, Any], rows: int, sent: int
):
    """Every statement a request sends on Django's connection once SQLAlchemy has connected to it: the count and the
    page (PRD-C8), and with a search the total, the filtered count and the page. Catches a rework that adds a round
    trip, such as a statement on the connection before the table answers, which the tests above pass, as they look at
    the calls and the kinds of statement only. `fetch` runs `fetch_sync` in a worker thread, so it sends the same."""
    table = books_table()
    table.fetch_sync(every(*NAMES), app().Book.objects.all())  # SQLAlchemy's first connect, no statement of the request
    with recorder('default') as recording:
        answer = table.fetch_sync(every(*NAMES, **body), app().Book.objects.all())
    assert len(answered(answer)) == rows
    assert len(recording.statements) == sent, recording.statements


def test_sixteen_requests_at_once_wait_for_no_connection_but_their_own(books: None):
    """SPEC-J1.2: Django gives each thread a connection of its own and sets no limit on them, so sixteen requests under a
    threaded server run at once: each holds its first statement until all sixteen have sent theirs. Breaks when SQLAlchemy
    keeps a pool of its own over Django's connections, whose limit (15 by default) makes a request wait for another
    one and fail after 30 seconds."""
    from django.db import connection

    table, book, count = books_table(), app().Book, 16
    expected = answered(table.fetch_sync(every(*NAMES), book.objects.all()))  # SQLAlchemy's first connect is done
    together = threading.Barrier(count, timeout=10)

    def ask(_: int) -> list[Any]:
        sent: list[str] = []

        def hold(execute: Callable[..., Any], sql: str, *args: Any) -> Any:
            if not sent:
                together.wait()
            sent.append(sql)
            return execute(sql, *args)

        try:
            with connection.execute_wrapper(hold):
                return answered(table.fetch_sync(every(*NAMES), book.objects.all()))
        finally:
            connection.close()  # the thread's own

    with ThreadPoolExecutor(count) as threads:
        assert list(threads.map(ask, range(count))) == [expected] * count


def test_a_database_error_in_a_fetch_reaches_the_app_as_djangos_and_the_atomic_block_rolls_back(books: None):
    """SPEC-J1.2: A statement of the fetch fails at the database (its table is missing) inside ``atomic()``: the app gets
    Django's `DatabaseError`, which its own handlers and middleware catch, and the block's earlier write is not
    committed. Breaks when the driver's or SQLAlchemy's exception escapes instead of Django's, or when the library
    swallows the failure into an answer, so that the block commits."""
    from django.db import DatabaseError

    models = app()
    ghosts = django_table(models.Ghost, [Column('name')])
    with pytest.raises(DatabaseError), atomic():
        models.Book.objects.create(title='written before the failure')
        ghosts.fetch_sync(every('name'), models.Ghost.objects.all())
    assert not models.Book.objects.filter(title='written before the failure').exists()


# -- the QuerySet as the rows (#497) ------------------------------------------------------------------------------

#: QuerySets an app passes, each answered as the ORM evaluates it
QUERYSETS: list[Any] = [
    pytest.param(lambda m: m.Book.in_print_books.all(), id='a manager that filters'),
    pytest.param(
        lambda m: m.Book.objects.filter(
            m.Q(title__contains='%') | m.Q(author__name="O'Brien") | m.Q(author__name__startswith='Zoë')
        ),
        id="%, ' and a non-ASCII letter across a forward foreign key",
    ),
    pytest.param(lambda m: m.Book.objects.filter(title__contains='café'), id='a non-ASCII value'),
    pytest.param(
        lambda m: m.Book.objects.exclude(pages=3).extra(
            where=[
                "dtb_test_dj_book.title <> '50%% off'",
                "dtb_test_dj_book.title <> 'a :b zzz'",
                "dtb_test_dj_book.title <> ':b'",
            ]
        ),
        id='exclude, and SQL of its own with a literal percent sign (%% to Django) and a colon after a space and a quote',
    ),
    pytest.param(
        lambda m: m.Book.objects.extra(
            where=["dtb_test_dj_book.title LIKE '%%s%%' AND dtb_test_dj_book.title LIKE '%%s%%'"]
        ),
        id='SQL of its own whose text between two percent signs is the letter of a placeholder',
    ),
    pytest.param(
        lambda m: m.Book.objects.extra(where=['dtb_test_dj_book.stamped = %s'], params=[datetime(2024, 3, 5)]),
        id='a datetime parameter of SQL of its own, which Django sends to the driver as it is',
    ),
    pytest.param(lambda m: m.Book.objects.annotate(tl=m.Length('title')).filter(tl__gt=7), id='an annotation filter'),
    pytest.param(
        lambda m: m.Book.objects.filter(published__gte=date(2024, 3, 5), price__lt=Decimal(13)),
        id='a date and a Decimal value',
    ),
    pytest.param(
        lambda m: m.Book.objects.filter(stamped__gte=datetime(2024, 3, 5, 0, 0, tzinfo=UTC)),
        id='an aware datetime value',
    ),
    pytest.param(lambda m: m.Book.objects.filter(in_print=False), id='a boolean value'),
    pytest.param(
        lambda m: m.Book.objects.filter(pages__gt=m.RawSQL('%s::int', (5,))),
        id='a parameter cast with :: in SQL of its own',
        marks=ON_POSTGRESQL_ONLY,
    ),
    pytest.param(
        lambda m: m.english_match(m.Book.objects.all(), 'plains'),
        id='a full-text match in a configuration, which Django casts with ::regconfig',
        marks=ON_POSTGRESQL_ONLY,
    ),
]


def english_match(rows: Any, words: str) -> Any:
    """``rows`` whose title matches ``words`` in PostgreSQL's English text search configuration."""
    from django.contrib.postgres.search import SearchQuery
    from django.contrib.postgres.search import SearchVector

    return rows.alias(found=SearchVector('title', config='english')).filter(found=SearchQuery(words, config='english'))


def orm() -> Any:
    """The names the QuerySets of the tests use: the app's models, Django's expressions they need and
    `english_match`."""
    from django.db import models as db
    from django.db.models.expressions import RawSQL
    from django.db.models.functions import Length

    models = app()
    names: dict[str, Any] = {name: getattr(models, name) for name in RELATED_MODELS}
    names |= {
        'Q': db.Q, 'F': db.F, 'Count': db.Count, 'Exists': db.Exists, 'OuterRef': db.OuterRef,
        'Subquery': db.Subquery,
        'FilteredRelation': db.FilteredRelation, 'Length': Length, 'RawSQL': RawSQL,
        'english_match': staticmethod(english_match),
    }  # fmt: skip
    return type('Orm', (), names)


@pytest.mark.parametrize('queryset', QUERYSETS)
def test_the_requests_queryset_gives_the_rows_and_the_total_as_django_evaluates_it(
    books: None, queryset: Callable[[Any], Any]
):
    """SPEC-J1.1: Breaks when the QuerySet's own SQL is changed on its way to the database (a parameter misplaced, a ``%`` or a
    colon read as a placeholder, a value bound with another type) or replaced (the model's table, the default
    manager), so that rows outside an app's manager or permission filter are shown."""
    answers_as_django(queryset(orm()))


def answers_as_django(rows: Any) -> None:
    """The books table answers ``rows`` with Django's rows, each once, and counts them for both totals."""
    expected = list(rows.order_by('pk').values_list('pk', flat=True))
    assert expected  # an empty QuerySet would agree with an answer that dropped every row
    assert len(set(expected)) == len(expected)  # the case is real: Django gives each row once
    answer = books_table().fetch_sync(every(*NAMES), rows)
    assert answered(answer) == expected
    assert (answer.recordsTotal, answer.recordsFiltered) == (len(expected), len(expected))


#: QuerySets across a relation that never repeat a row: Django writes a subquery, joins a single-valued relation,
#: or groups by the model's fields
def count_of(path: str) -> Any:
    from django.db.models import Count

    return Count(path)


def place_of_each_author() -> Any:
    """A book's place among its author's, the newest first."""
    from django.db.models import F
    from django.db.models import Window
    from django.db.models.functions import RowNumber

    return Window(RowNumber(), partition_by='author', order_by=F('id').desc())


SINGLE_ROW_QUERYSETS: list[Any] = [
    pytest.param(lambda m: m.Book.objects.exclude(tags__name='t1'), id='exclude across a many-to-many (a subquery)'),
    pytest.param(
        lambda m: m.Book.objects.filter(m.Exists(m.Tag.objects.filter(book=m.OuterRef('pk')))),
        id='a filter with Exists over a many-to-many',
    ),
    pytest.param(lambda m: m.Book.objects.filter(pk__in=m.Placement.objects.values('book')), id='pk__in a subquery'),
    pytest.param(
        lambda m: m.Book.objects.filter(author__profile__city='Oslo'),
        id='a forward foreign key, then a reverse one-to-one',
    ),
    pytest.param(
        lambda m: m.Book.objects.filter(novel__genre='saga'), id="multi-table inheritance, from the parent's side"
    ),
    pytest.param(lambda m: m.Book.objects.select_related('author').defer('price'), id='select_related and defer'),
    pytest.param(
        lambda m: m.Book.objects.annotate(n=m.Count('tags')).filter(n__gt=0),
        id='a filter on an aggregate over a many-to-many, grouped by the book',
    ),
    pytest.param(
        lambda m: m.Book.objects.annotate(n=m.Count('tags')).filter(n__gt=0, shelves__name__startswith='s'),
        id='the grouped QuerySet filtered across a many-to-many too: still grouped by the book',
    ),
    pytest.param(
        lambda m: m.Book.objects.annotate(n=m.Count('tags'), shelf=m.F('shelves__name')),
        id="grouped, with a value across a many-to-many beside it that the table does not select (Django's objects "
        'repeat; the table groups by the book and its own columns)',
    ),
    pytest.param(
        lambda m: m.Book.objects.alias(shelf=m.F('shelves__name')).annotate(n=m.Count('tags')),
        id='grouped, with an alias() across a many-to-many',
    ),
    pytest.param(
        lambda m: m.Book.objects.annotate(place=place_of_each_author()).filter(place=1),
        id='filter on a window function, the newest of each author',
    ),
]


GROUPED_BY_MORE: dict[str, Callable[[Any], Any]] = {
    'a value across': lambda m: m.Book.objects.annotate(tag=m.F('tags__name'), n=m.Count('tags')).filter(n__gt=1),
    'one of one': lambda m: m.Book.objects.annotate(tag=m.F('tags__name'), n=m.Count('tags')).filter(n=1),
    'in a subquery': lambda m: m.Book.objects.annotate(
        named=m.Exists(m.Tag.objects.filter(name=m.OuterRef('tags__name'), name__gt='t1')), n=m.Count('tags')
    ).filter(n=1),
    'beside a limit': lambda m: m.Book.objects.annotate(tag=m.F('tags__name'), n=m.Count('shelves')).filter(
        m.Q(tag='t1') | m.Q(title='Plain'), n__gt=1
    ),
    'in a subquery alone': lambda m: m.Book.objects.annotate(
        named=m.Subquery(m.Tag.objects.filter(pk=m.OuterRef('tags__pk')).values('name')[:1]), n=m.Count('tags')
    ).filter(n__gt=1),
    'in a query alone': lambda m: m.Book.objects.annotate(
        named=m.Tag.objects.filter(pk=m.OuterRef('tags__pk')).values('name')[:1], n=m.Count('tags')
    ).filter(n__gt=1),
    'in the filter': lambda m: m.Book.objects.annotate(n=m.Count('tags')).filter(
        m.Q(n__gt=2) | m.Q(shelves__name__startswith='s')
    ),
    'compared in the filter': lambda m: m.Book.objects.annotate(n=m.Count('tags')).filter(n__gt=m.F('shelves__pk')),
    'by its author': lambda m: m.Book.objects.annotate(who=m.F('author__name'), n=m.Count('tags')).filter(n__gt=1),
}


@pytest.mark.parametrize('name', GROUPED_BY_MORE)
def test_a_grouped_queryset_shows_the_rows_that_django_gives(relations: None, name: str):
    """PRD-F31, PRD-J1: a limit on an aggregate counts within the groups that the QuerySet's own annotations make.
    Catches these left out of the groups, so that the table shows and counts rows the QuerySet hides."""
    book = app().Book
    queryset = GROUPED_BY_MORE[name](orm())
    given = {each.pk for each in queryset}
    answer = django_table(book, [Column('id')]).fetch_sync(every('id'), queryset)
    assert ([row['id'] for row in answer.data], answer.recordsTotal) == (sorted(given), len(given))
    assert len(given) < book.objects.count()
    advised = book.objects.filter(pk__in=[each.pk for each in queryset])  # what the advisory says for older versions
    assert books_table().fetch_sync(every(*NAMES), advised).recordsTotal == len(given)


@pytest.mark.parametrize('shown', ['an aggregate', 'a window function'])
def test_a_grouped_queryset_keeps_its_filters_beside_what_the_table_computes(relations: None, shown: str):
    """PRD-F31: catches an `exclude()` that MySQL 8.4 loses in a subquery that groups, where the table's annotations
    aggregate, and a filter on an aggregate that MariaDB 12.3 loses beside a window function of the table's."""
    from django.db.models import Count
    from django.db.models import F
    from django.db.models import Window
    from django.db.models.functions import RowNumber

    book = app().Book
    for number in range(40):  # MySQL's semijoin needs some rows
        made = book.objects.create(title=f'b{number}', author=app().Author.objects.order_by('pk')[number % 2])
        made.tags.set(app().Tag.objects.order_by('pk')[: number % 4])
    computed = Count('tags') if shown == 'an aggregate' else Window(RowNumber(), order_by=F('id').asc())
    table = django_table(
        book, [Column('id'), Column('who', field='author__name'), Column('n')], annotations={'n': computed}
    )
    limited = book.objects.annotate(c=Count('tags'))
    for queryset in (
        limited.filter(c__gt=1),
        limited.exclude(tags__name__startswith='t2').filter(author__book__title__contains='b'),
    ):
        given = sorted({each.pk for each in queryset})
        answer = table.fetch_sync(every('id', 'who', 'n', length=-1), queryset)
        assert ([row['id'] for row in answer.data], answer.recordsTotal) == (given, len(given))
        assert 0 < len(given) < book.objects.count()


def test_a_place_among_the_groups_of_a_queryset_chooses_the_rows_that_django_gives(relations: None):
    """PRD-F31: a QuerySet that groups by a tag's name and keeps the second row of each author, beside a window function
    that the table shows. Catches the tag left out, so that the second book is taken for the second row."""
    queryset = app().Book.objects.annotate(tag=orm().F('tags__name'), n=count_of('tags'), place=place_of_each_author())
    table = django_table(app().Book, [Column('id'), Column('own')], annotations={'own': place_of_each_author()})
    differ = 0
    for place in (1, 2, 3):
        given = sorted({each.pk for each in queryset.filter(place=place)})
        answer = table.fetch_sync(every('id', 'own'), queryset.filter(place=place))
        assert [row['id'] for row in answer.data] == given
        plain = app().Book.objects.annotate(place=place_of_each_author()).filter(place=place)
        differ += given != sorted(each.pk for each in plain)
    assert differ  # the case is real


@pytest.mark.parametrize('mariadb', [False, True])
def test_a_filter_on_an_aggregate_beside_a_window_function_is_refused_on_mariadb(
    relations: None, monkeypatch: pytest.MonkeyPatch, mariadb: bool
):
    """PRD-F31: MariaDB 12.3 can leave the filter out of a QuerySet that has both, and which rows it then gives turns on
    the order. Catches these rows shown, and the QuerySet refused on the others."""
    mariadb = mariadb or DJANGO_VENDOR == 'mariadb'
    counted = app().Book.objects.annotate(n=count_of('tags')).filter(n__gt=1)
    answers_as_django(counted)
    answers_as_django(
        app().Book.objects.annotate(n=count_of('tags'), place=place_of_each_author())
    )  # no filter to lose
    if mariadb and DJANGO_VENDOR != 'mariadb':  # as Django's MySQL backend tells of a MariaDB server
        from django.db import connections

        monkeypatch.setattr(connections['default'], 'vendor', 'mysql')
        monkeypatch.setattr(connections['default'], 'mysql_is_mariadb', True, raising=False)
    shown = counted.annotate(place=place_of_each_author())
    filtered_on = counted.alias(place=place_of_each_author()).filter(place=1)  # the window in the filter alone
    for placed in (shown, filtered_on):
        if mariadb:
            with pytest.raises(SchemaError, match='MariaDB can leave out that filter'):
                books_table().fetch_sync(every(*NAMES), placed)
        else:
            answers_as_django(placed)


@contextmanager
def no_server() -> Iterator[None]:
    """Django's `default` connection replaced by one like it that has not asked the server anything and cannot."""
    from django.db import connections

    def refused(_: Any) -> None:
        raise AssertionError('a connection was opened')

    kept = connections['default']
    connections['default'] = kept.copy()
    try:
        with pytest.MonkeyPatch.context() as patched:
            patched.setattr(type(kept), 'connect', refused)
            yield
    finally:
        connections['default'] = kept


def _on_the_servers_version() -> Any:
    """An expression whose SQL turns on the server's version, as Django's own `UUID7` is written."""
    from django.db.models import Func
    from django.db.models import IntegerField

    class ByVersion(Func):
        template = '(%(expressions)s)'

        def as_postgresql(self, compiler: Any, connection: Any) -> Any:
            assert connection.pg_version >= 140000
            return self.as_sql(compiler, connection)

        def as_mysql(self, compiler: Any, connection: Any) -> Any:
            assert connection.mysql_version >= (8,)
            return self.as_sql(compiler, connection)

    return ByVersion('pages', output_field=IntegerField())


def _that_not_every_server_takes() -> Any:
    """An expression of Django's own that it refuses for some servers, or has the server's driver write: so nothing can
    be assumed of a server that is not asked."""
    import django
    from django.db import models
    from django.db.models.functions import Cast
    from django.db.models.functions import JSONObject

    if DJANGO_ON_POSTGRESQL:
        return importlib.import_module('django.contrib.postgres.search').SearchHeadline('title', 'plain', start_sel='<')
    if DJANGO_VENDOR == 'mysql' and django.VERSION >= (6,):  # MariaDB has none
        return cast('Any', models).AnyValue('tags__name')
    return Cast(JSONObject(pages='pages'), models.CharField(max_length=80))


def _with_default_rows(monkeypatch: pytest.MonkeyPatch, rows: Callable[[Any], Any]) -> None:
    """Let Book's default manager give `rows` of its QuerySet, as an app's own does."""
    from django.db.models import Manager

    class Chosen(Manager[Any]):
        def get_queryset(self) -> Any:
            return rows(super().get_queryset())

    chosen = Chosen()
    chosen.model = app().Book
    monkeypatch.setitem(vars(app().Book._meta), 'default_manager', chosen)


@pytest.mark.parametrize(
    'rows', ['plain', 'filtered by an aggregate beside a window', 'none by a window', 'chosen by SQL text', 'locked']
)
@pytest.mark.parametrize('shown', ['an aggregate', 'by version', 'not everywhere', 'SQL text'])
def test_a_table_is_built_without_a_connection(relations: None, monkeypatch: pytest.MonkeyPatch, shown: str, rows: str):
    """PRD-J1: a view's module builds its table when it is imported: in Django's async server that is inside the first
    request, where Django refuses to connect, and before a fork the workers would share the connection. Catches a
    table that asks the server which SQL to write, that takes another server's answer for it and refuses what this one
    has, that lets the server read the default manager's rows, or that Django's own error for an empty one ends."""
    from django.db.models import IntegerField
    from django.db.models.expressions import RawSQL

    added = {
        'an aggregate': count_of('tags'),
        'by version': _on_the_servers_version(),
        'not everywhere': _that_not_every_server_takes(),
        'SQL text': RawSQL('pages + 0', (), IntegerField()),
    }
    chosen: dict[str, Callable[[Any], Any]] = {
        'plain': lambda every_row: every_row,
        'filtered by an aggregate beside a window': lambda every_row: every_row.annotate(
            n=count_of('tags'), place=place_of_each_author()
        ).filter(n__gt=1),
        'none by a window': lambda every_row: every_row.annotate(place=place_of_each_author()).filter(place__in=[]),
        'chosen by SQL text': lambda every_row: every_row.extra(where=['pages > 5']),
        'locked': lambda every_row: every_row.select_for_update(),
    }
    book = app().Book

    async def built_in_a_loop() -> Any:
        return django_table(book, [Column('id'), Column('extra')], annotations={'extra': added[shown]})

    with monkeypatch.context() as patched, no_server():
        _with_default_rows(patched, chosen[rows])
        _ = asyncio.run(built_in_a_loop())
        table = django_table(book, [Column('id'), Column('extra')], annotations={'extra': added[shown]})
    expected = list(book.objects.annotate(extra=added[shown]).order_by('pk').values_list('pk', 'extra'))
    answer = table.fetch_sync(every('id', 'extra'), book.objects.all())
    assert [(row['id'], row['extra']) for row in answer.data] == expected


def test_an_annotation_may_read_one_of_the_default_managers(books: None, monkeypatch: pytest.MonkeyPatch):
    """PRD-J1: as a manager that computes a total for every page of an app. Catches a table that is built over the
    model's own rows, which have no such name, so that the module cannot be imported."""
    from django.db.models import F

    book = app().Book
    _with_default_rows(monkeypatch, lambda every_row: every_row.annotate(double=F('pages') * 2))
    table = django_table(book, [Column('id'), Column('more')], annotations={'more': F('double') + 1})
    answer = table.fetch_sync(every('id', 'more', search={'value': '401'}), book._default_manager.all())
    assert [row['more'] for row in answer.data] == [401]


def test_a_database_the_table_does_not_answer_from_is_refused_naming_it(
    relations: None, monkeypatch: pytest.MonkeyPatch
):
    """PRD-J1: as SQL Server through another project's backend, whose vendor sorts before `mysql`. Catches it asked
    whether it is MariaDB, which only Django's MySQL backend tells, so that the app gets an `AttributeError` for the
    refusal."""
    from django.db import connections

    monkeypatch.setattr(connections['default'], 'vendor', 'microsoft')
    placed = app().Book.objects.annotate(n=count_of('tags'), place=place_of_each_author()).filter(n__gt=1)
    with pytest.raises(SchemaError, match='this database is microsoft'):
        books_table().fetch_sync(every(*NAMES), placed)


def test_sql_text_in_a_queryset_reads_the_tables_of_that_queryset(relations: None):
    """PRD-J1 #523: the view filters across the tags and names their table in `extra(where=...)` or `RawSQL`, and the table
    counts the tags, so the rows are found by the QuerySet's keys. Catches those in a subquery whose tables Django
    renames and the text does not: it then reads the table's own join, here counting one tag of three, and with two
    keys to one model showing the rows of another owner."""
    from django.db.models import Count

    m = orm()
    counted = django_table(app().Book, [Column('title'), Column('n')], annotations={'n': Count('tags__name')})
    tagged = m.Book.objects.filter(tags__name__isnull=False)
    wanted = [(book.title, book.tags.count()) for book in m.Book.objects.filter(tags__name='t1').order_by('title')]
    assert max(count for _, count in wanted) > 1
    for rows in (
        tagged.extra(where=['dtb_test_dj_tag.name = %s'], params=['t1']).distinct(),
        tagged.annotate(tag=m.RawSQL('dtb_test_dj_tag.name', [])).filter(tag='t1').distinct(),
    ):
        answer = counted.fetch_sync(every('title', 'n'), rows)
        assert [(row['title'], row['n']) for row in answer.data] == wanted


@pytest.fixture
def deeds(books: None) -> Iterator[Any]:
    """Deeds of two authors, each created by the other or by its owner."""
    from django.db import connection

    model = app().Deed
    with connection.schema_editor() as editor:
        if model._meta.db_table in connection.introspection.table_names():
            editor.delete_model(model)
        editor.create_model(model)
    first, second = app().Author.objects.order_by('id')[:2]
    for owner, creator in ((first, second), (second, first), (first, first), (second, first)):
        model.objects.create(owner=owner, creator=creator).readers.add(first, second)
    yield model
    with connection.schema_editor() as editor:
        editor.delete_model(model)


#: How a view joins the owner, whose table its SQL text then names
JOINED = {
    'select_related': lambda rows: rows.select_related('owner'),
    'an order': lambda rows: rows.order_by('owner__name', 'id'),
    'a filter': lambda rows: rows.filter(owner__name__isnull=False),
    'a distinct': lambda rows: rows.select_related('owner').distinct(),
}
_OWNER = 'dtb_test_dj_author.name'


def _written(rows: Any, name: str, how: str) -> Any:
    """``rows`` whose owner has ``name``, in each way Django takes a piece of SQL from an app."""
    from django import VERSION
    from django.db.models import BooleanField
    from django.db.models import Exists
    from django.db.models import Func
    from django.db.models import Subquery
    from django.db.models import Value
    from django.db.models.expressions import CombinedExpression
    from django.db.models.functions import Coalesce
    from django.db.models.functions import Lower

    class Ours(BooleanField):  # pyright: ignore[reportMissingTypeArgument]  # no generic when it runs
        """A field class of the app's, which writes SQL around its value."""

        if VERSION >= (6, 1):

            def get_placeholder_sql(
                self, value: object, compiler: object, connection: object
            ) -> tuple[str, tuple[object]]:
                return f"(%s AND {_OWNER} = '{name}')", (value,)

        else:  # the one hook Django 5.2 knows

            def get_placeholder(self, value: object, compiler: object, connection: object) -> str:
                return f"(%s AND {_OWNER} = '{name}')"

    class IsOwner(Lower):
        """An expression of the app's, which needs to give Django nothing."""

        def as_sql(self, *_how: Any, **_kw: Any) -> tuple[str, list[Any]]:
            return f"({_OWNER} = '{name}')", []

    m, flag = orm(), BooleanField()
    alone: Any = Value(True, output_field=flag)
    alone.as_sql = lambda *_, **__: (f"({_OWNER} = '{name}')", ())
    names = app().Author.objects.filter(name=name)
    # each as `rows` came, never evaluated: an evaluated QuerySet knows its joins, one a view passes does not
    return {
        'extra': lambda: rows.extra(where=[f'{_OWNER} = %s'], params=[name]),  # noqa: S610  # the app's own SQL
        'raw': lambda: rows.filter(m.RawSQL(f'{_OWNER} = %s', [name], output_field=flag)),
        'template': lambda: rows.filter(Func(Value(name), template=f'({_OWNER} = %(expressions)s)', output_field=flag)),
        'function': lambda: rows.filter(Func(Value(name), function=f'{_OWNER} = ', output_field=flag)),
        'joiner': lambda: rows.filter(
            Coalesce(Value(1), Value(name), function='', arg_joiner=f' = 1 AND {_OWNER} = ', output_field=flag)
        ),
        'function alone': lambda: rows.filter(
            Coalesce(Value(name), Value(name), function=f'{_OWNER} = COALESCE', output_field=flag)
        ),
        'joiner alone': lambda: rows.filter(
            Coalesce(Value(None), Value(name), arg_joiner=f', {_OWNER} = ', output_field=flag)
        ),
        'a class': lambda: rows.filter(IsOwner(Value(name), output_field=flag)),
        'connector': lambda: rows.filter(
            CombinedExpression(Value(1), f'= 1 AND {_OWNER} =', Value(name), output_field=flag)
        ),
        'a field': lambda: rows.filter(Coalesce(Value(True, output_field=Ours()), Value(False), output_field=flag)),
        'one instance': lambda: rows.filter(Coalesce(alone, Value(False), output_field=flag)),
        'exists': lambda: rows.filter(
            Exists(names, template=f"({_OWNER} = '{name}' AND EXISTS(%(subquery)s))")  # no quote in a name
        ),
        'subquery': lambda: rows.filter(
            Subquery(names.values('name'), template=f'({_OWNER} IN (%(subquery)s))', output_field=flag)
        ),
    }[how]()


WRITTEN = (
    'extra', 'raw', 'template', 'function', 'joiner', 'connector', 'exists', 'subquery', 'a field', 'one instance',
    'function alone', 'joiner alone', 'a class',
)  # fmt: skip


@pytest.mark.parametrize('how', WRITTEN)
@pytest.mark.parametrize('joined', JOINED)
def test_sql_text_reads_the_joins_of_the_queryset_it_stands_in(deeds: Any, joined: str, how: str):
    """PRD-J1: a view shows a user the deeds they own, by SQL text that names the owner's table, and the table has a
    column of the creator, also an author. Catches the owner's join left out: the creator's then takes its name, and
    the user sees the deeds they created and others own."""
    from django.db.models import Count

    name = app().Author.objects.order_by('id')[0].name
    wanted = sorted(deeds.objects.filter(owner__name=name).values_list('pk', flat=True))
    assert len(wanted) == 2
    by = [Column('id'), Column('by', field='creator__name')]
    plain = django_table(deeds, by)
    counting = django_table(deeds, [*by, Column('n')], annotations={'n': Count('readers')})
    for table, names in ((plain, ['id', 'by']), (counting, ['id', 'by', 'n'])):
        answer = table.fetch_sync(every(*names), _written(JOINED[joined](deeds.objects.all()), name, how))
        assert (sorted(row['id'] for row in answer.data), answer.recordsTotal) == (wanted, 2)
        assert {row.get('n', 2) for row in answer.data} == {2}


def test_the_keys_of_the_rows_themselves_are_those_that_the_text_lets_through(deeds: Any):
    """What the advisory tells an app that cannot upgrade: read the rows, not `values_list()`, which leaves the owner's
    join out. Catches advice that shows another owner's rows."""
    owner = deeds.objects.order_by('pk').first().owner
    rows = deeds.objects.select_related('owner').order_by('creator__name')
    rows = rows.extra(where=[f'{_OWNER} = %s'], params=[owner.name])  # noqa: S610  # the app's own SQL
    kept = deeds.objects.filter(pk__in=[row.pk for row in rows])
    right = set(deeds.objects.filter(owner=owner).values_list('pk', flat=True))
    assert set(kept.values_list('pk', flat=True)) == right


def test_sql_text_that_names_a_table_the_queryset_does_not_join_is_an_error_as_in_django(deeds: Any):
    """PRD-J1: Django alone fails on it. Catches the text answered by a join of the table's own column."""
    from django.db import DatabaseError
    from django.db import transaction
    from django.db.models import IntegerField
    from sqlalchemy.exc import DBAPIError

    name = app().Author.objects.order_by('id')[0].name
    rows = _written(deeds.objects.all(), name, 'extra')
    with pytest.raises(DatabaseError), transaction.atomic():
        _ = list(rows)
    table = django_table(deeds, [Column('id'), Column('by', field='creator__name')])
    with pytest.raises((DBAPIError, DatabaseError)), transaction.atomic():
        table.fetch_sync(every('id', 'by'), _written(deeds.objects.all(), name, 'extra'))
    # a column of SQL text names the rows' own table, which then cannot get another name
    twice = {'twice': orm().RawSQL('dtb_test_dj_deed.id * 2', [], output_field=IntegerField())}
    table = django_table(deeds, [Column('id'), Column('by', field='creator__name'), Column('twice')], annotations=twice)
    with pytest.raises((DBAPIError, DatabaseError)), transaction.atomic():
        table.fetch_sync(every('id', 'by', 'twice'), _written(deeds.objects.all(), name, 'extra'))
    joined = _written(deeds.objects.select_related('owner'), name, 'extra')
    answer = table.fetch_sync(every('id', 'by', 'twice'), joined)
    wanted = sorted(deeds.objects.filter(owner__name=name).values_list('pk', flat=True))
    assert sorted((row['id'], row['twice']) for row in answer.data) == [(key, key * 2) for key in wanted]
    # Django runs no SQL for none(), so nothing is wrong with it
    assert table.fetch_sync(every('id'), _written(deeds.objects.none(), name, 'extra')).recordsTotal == 0


def _sqlite_orders_by_no_outer_column() -> bool:
    """Whether the tests run on a SQLite that finds no column of the statement around a subquery in the subquery's own
    ORDER BY: 3.46.1 does not, 3.53.1 does."""
    from django.db import connection

    if connection.vendor != 'sqlite':
        return False
    inner = 'SELECT 1 FROM (SELECT 1 AS n) AS held ORDER BY around.k LIMIT 1'
    try:
        with sqlite3.connect(':memory:') as plain:
            _ = plain.execute(f'SELECT ({inner}) FROM (SELECT 1 AS k) AS around')  # noqa: S608  # the test's own SQL
    except sqlite3.OperationalError:
        return True
    return False


@pytest.mark.parametrize('how', ['its order', 'its columns', 'a combined one'])
def test_sql_text_of_a_subquery_reads_the_joins_of_the_queryset_around_it(deeds: Any, how: str):
    """PRD-J1: text in a part of a subquery that is no condition of it names the owner of the row around it. Catches a
    part of a query that is not looked into, where the text reads the creator, a column of the table."""
    from django.db import DatabaseError
    from django.db import transaction
    from django.db.models import CharField
    from django.db.models import Subquery

    owner = app().Author.objects.order_by('id')[0].name
    for name in ('first', 'second'):
        app().Tag.objects.create(name=name, book=app().Book.objects.order_by('pk')[0])
    tags, told = app().Tag.objects.filter(name__in=['first', 'second']), orm().RawSQL(_OWNER, [])
    turned = orm().RawSQL(f'CASE WHEN {_OWNER} = %s THEN id ELSE -id END', [owner])
    inner, value = {
        'its order': (tags.order_by(turned).values('name')[:1], 'first'),
        'its columns': (tags.extra(select={'told': _OWNER}).values('told')[:1], owner),  # noqa: S610  # the app's own SQL
        'a combined one': (tags.filter(pk=0).values('name').union(tags.annotate(told=told).values('told')), owner),
    }[how]
    rows = deeds.objects.select_related('owner').annotate(told=Subquery(inner, output_field=CharField()))
    wanted = sorted(deeds.objects.filter(owner__name=owner).values_list('pk', flat=True))
    table = django_table(deeds, [Column('id'), Column('by', field='creator__name')])
    if how == 'its order' and _sqlite_orders_by_no_outer_column():
        # Django alone fails there too: the table hands its error on and shows no row
        with pytest.raises(DatabaseError, match='no such column'), transaction.atomic():
            _ = list(rows.filter(told=value))
        with pytest.raises(DatabaseError, match='no such column'), transaction.atomic():
            _ = table.fetch_sync(every('id', 'by'), rows.filter(told=value))
        return
    answer = table.fetch_sync(every('id', 'by'), rows.filter(told=value))
    assert sorted(row['id'] for row in answer.data) == wanted


def test_a_name_that_django_gives_a_column_is_refused_beside_sql_text(deeds: Any):
    """PRD-J1: beside SQL text the keys are read by the names Django gives the columns, `col1` first. Catches another
    column of that name read as the key, which shows other rows. Any other name answers."""
    from django.db.models import Value

    owner = app().Author.objects.order_by('id')[0]
    limited = deeds.objects.select_related('owner').extra(where=[f'{_OWNER} = %s'], params=[owner.name])  # noqa: S610  # the app's own SQL
    table = django_table(deeds, [Column('id'), Column('by', field='creator__name')])
    for taken in ('col1', 'COL1'):  # one name to SQLite and MySQL
        with pytest.raises(SchemaError, match='Give that column another name'):
            table.fetch_sync(every('id', 'by'), limited.extra(select={taken: 'dtb_test_dj_deed.owner_id'}))  # noqa: S610
    answer = table.fetch_sync(every('id', 'by'), limited.extra(select={'mine': 'dtb_test_dj_deed.owner_id'}))
    assert answer.recordsTotal == deeds.objects.filter(owner=owner).count() == 2
    wide = limited.annotate(**{f'n{at}': Value(at) for at in range(300)})  # more columns than CPython interns
    assert table.fetch_sync(every('id', 'by'), wide).recordsTotal == 2


def test_what_django_writes_itself_is_no_sql_text(django_configured: None):
    """PRD-J1: an ordinary QuerySet keeps its plan. Catches one sent the slower way, by its keys."""
    from django.db.models import Case
    from django.db.models import Count
    from django.db.models import Exists
    from django.db.models import F
    from django.db.models import FilteredRelation
    from django.db.models import IntegerField
    from django.db.models import OuterRef
    from django.db.models import Q
    from django.db.models import Value
    from django.db.models import When
    from django.db.models import Window
    from django.db.models.expressions import Col
    from django.db.models.functions import Coalesce
    from django.db.models.functions import Concat
    from django.db.models.functions import Lower
    from django.db.models.functions import RowNumber
    from django.db.models.functions import TruncDate

    from datatables_backend._django.sql_text import expression_holds_text
    from datatables_backend._django.sql_text import holds_sql_text

    books, tags = app().Book.objects, app().Tag.objects
    number: Any = F('id')
    ordinary = [
        books.select_related('author').filter(Q(title__icontains='a') | ~Q(price__gt=1)),
        books.filter(pk__in=books.filter(author__name='x').values('pk')).order_by(Lower('title').desc()),
        books.annotate(n=Count('tags', filter=Q(tags__name='t'), distinct=True)).filter(n__gt=0),
        books.annotate(at=TruncDate('stamped'), both=Concat('title', Value(' '), 'author__name')).filter(at=None),
        books.filter(Exists(tags.filter(book=OuterRef('pk')))),
        books.annotate(twice=F('price') * 2 + 1, bits=F('id').bitand(3)).filter(twice__gt=3),
        books.annotate(rank=Window(RowNumber(), order_by=F('title').asc())).filter(rank__lt=3),
        books.annotate(kind=Case(When(price=None, then=Value('free')), default=Coalesce('title', Value('')))),
        books.filter(stamped__date='2024-01-01', stamped__year=2024, title__regex='a').order_by('title', '-id'),
        books.annotate(less=F('price') - 1, part=F('price') / 2, power=F('id') ** 2, rest=F('id') % 2).filter(less=1),
        books.annotate(other=number.bitxor(1)).filter(other=1),
        books.annotate(one=F('id').bitor(1), two=F('id').bitleftshift(1), half=F('id').bitrightshift(1)).filter(one=1),
    ]
    assert [str(rows.query) for rows in ordinary if holds_sql_text(rows.query)] == []
    joined = FilteredRelation('author', condition=Q(author__name=orm().RawSQL('%s', ['x'])))
    assert holds_sql_text(books.annotate(of=joined).filter(of__isnull=False).query)

    class Ours(IntegerField):  # pyright: ignore[reportMissingTypeArgument]  # no generic when it runs
        def get_placeholder(self, *_given: Any) -> str:
            return '%s'

    assert expression_holds_text(Col('book', cast('Any', Ours())))


def test_what_the_advisory_says_to_write_for_sql_text_on_an_older_version_is_right(books: None):
    """The remedy of GHSA-5gm9-f46w-397w for such a QuerySet: the keys read first, which 2.8.1 answered rightly too
    (run there on 2026-12-24)."""
    from django.db.models import Count

    m = orm()
    counted = django_table(app().Book, [Column('title'), Column('n')], annotations={'n': Count('tags__name')})
    rows = m.Book.objects.filter(tags__name__isnull=False).extra(where=['dtb_test_dj_tag.name = %s'], params=['t1'])
    mine = m.Book.objects.filter(pk__in=list(rows.values_list('pk', flat=True)))
    wanted = [(book.title, book.tags.count()) for book in m.Book.objects.filter(tags__name='t1').order_by('title')]
    assert [(row['title'], row['n']) for row in counted.fetch_sync(every('title', 'n'), mine).data] == wanted


@pytest.mark.parametrize(
    'kind', ['extra', 'raw', 'func', 'of-a-column', 'in-a-when', 'in-an-or', 'in-a-subquery', 'now']
)
def test_a_queryset_that_asks_the_session_shares_no_cache_entry(books: None, kind: str):
    """PRD-C15: SQL text in a QuerySet, or a function of the database, wherever it stands and whatever it is given, may say who asks, and two users'
    statements are then the same. Catches one user's total and list shown to the next. `Now()` asks nobody, and the
    entry is kept."""
    from django.db import connection
    from django.db.models import Case
    from django.db.models import Func
    from django.db.models import IntegerField
    from django.db.models import Q
    from django.db.models import When
    from django.db.models.functions import Now

    asking = [1]
    connection.ensure_connection()
    if connection.vendor != 'sqlite':
        pytest.skip('the function of the database is made on SQLite')
    connection.connection.create_function('who_asks', -1, lambda *_given: asking[0])
    asked = Func(function='who_asks', output_field=IntegerField())
    m = orm()
    rows = {
        'extra': m.Book.objects.extra(where=['id <= who_asks()']),
        'raw': m.Book.objects.filter(id__lte=m.RawSQL('who_asks()', [])),
        'func': m.Book.objects.filter(id__lte=asked),
        'of-a-column': m.Book.objects.filter(id__lte=Func('id', function='who_asks', output_field=IntegerField())),
        'in-a-when': m.Book.objects.annotate(mine=Case(When(id__lte=asked, then=1), default=0)).filter(mine=1),
        'in-an-or': m.Book.objects.filter(Q(id__lte=asked) | Q(id__gt=99)),
        'in-a-subquery': m.Book.objects.filter(pk__in=m.Book.objects.extra(where=['id <= who_asks()'])),
        'now': m.Book.objects.filter(stamped__lte=Now()),
    }[kind]
    table = django_table(
        app().Book,
        [Column('id'), Column('title', options=True)],
        total_cache=TotalCache(60),
        options_cache=OptionsCache(60),
    )
    params = every('id', 'title', search={'value': 'zzz'})
    totals = []
    for asking[0] in (1, 3):
        answer = table.fetch_sync(params, rows, cache_namespace='app')
        totals.append((answer.recordsTotal, len((answer.columnControl or {}).get('title', []))))
    assert (totals == [(1, 1), (3, 3)]) == (kind != 'now'), totals
    if kind == 'now':
        m.Book.objects.filter(stamped__isnull=False).delete()
        assert table.fetch_sync(params, rows, cache_namespace='app').recordsTotal == totals[0][0] > 0


def test_a_wrapper_of_djangos_connection_shares_no_cache_entry(books: None):
    """PRD-C15: an `execute_wrapper` of the app's adds the user's rows to each statement, after the key was made. Catches
    one user's total shown to the next."""
    from django.db import connection

    if connection.vendor != 'sqlite':
        pytest.skip('the wrapper is written for the SQL of SQLite')
    table = django_table(app().Book, [Column('id')], total_cache=TotalCache(60))
    books_named, last = f'"{app().Book._meta.db_table}"', [1]

    def limited(execute: Any, sql: str, *given: Any) -> Any:
        mine = f'(SELECT * FROM {books_named} WHERE id <= {last[0]}) AS {books_named}'  # noqa: S608  # the test's own
        return execute(sql.replace(f'FROM {books_named}', f'FROM {mine}'), *given)

    totals = []
    for last[0] in (1, 3):
        with connection.execute_wrapper(limited):
            searched = every('id', column_search={'id': {'value': '1'}})
            totals.append(table.fetch_sync(searched, orm().Book.objects.all(), cache_namespace='app').recordsTotal)
    assert totals == [1, 3]


def test_a_method_replaced_on_djangos_connection_keeps_the_caches_out(books: None, monkeypatch: pytest.MonkeyPatch):
    """PRD-C15: as an app may do to add the user's rows to each statement. Catches a total kept under it, which the next
    user is shown; without it the total is kept."""
    from django.db import connection

    store = Store()
    table = django_table(app().Book, [Column('id')], total_cache=store)
    searched = every('id', column_search={'id': {'value': '1'}})
    with monkeypatch.context() as patched:
        patched.setattr(connection, 'cursor', connection.cursor)
        table.fetch_sync(searched, orm().Book.objects.all(), cache_namespace='app')
    assert store.puts == 0
    table.fetch_sync(searched, orm().Book.objects.all(), cache_namespace='app')
    assert store.puts == 1


def test_a_value_django_refuses_in_a_full_text_query_shows_no_text(books: None):
    """PRD-F50, PRD-E8: `isdigit()` holds for `4²`, which no number field takes. Catches Django's own error, whose message
    shows what the user typed."""
    from django.db.models import Q
    from django.db.models import Value

    table = django_table(
        app().Book,
        [Column('id'), Column('title')],
        full_text_search=FullTextSearch(
            lambda typed: (Q(pages=typed) if typed.isdigit() else Q(title=typed), Value(1.0))
        ),
    )
    with pytest.raises(TypeError, match='ValueError') as refused:
        table.fetch_sync(every('id'), orm().Book.objects.all(), query_text='4²')
    assert '4²' not in str(refused.value)
    assert refused.value.__suppress_context__


def test_the_ways_to_filter_across_a_many_valued_relation_that_are_advised_limit_the_rows(relations: None):
    """SPEC-J1.6: what docs/django.md and the messages advise instead of a join over a many-valued relation, the keys or an
    `Exists()` over `OuterRef('pk')`, shows and counts the books of one tag. Without `OuterRef`, today's result, it
    shows every book. Catches advice that is accepted and shows every row."""
    m, table = orm(), django_table(app().Book, [Column('title'), Column('id')])
    tagged = m.Tag.objects.filter(name='t1')
    books = m.Book.objects
    wanted = sorted(books.filter(tags__name='t1').values_list('title', flat=True))
    everything = sorted(books.values_list('title', flat=True))
    assert 0 < len(wanted) < len(everything)
    for rows, shown in (
        (books.filter(pk__in=tagged.values('book')), wanted),
        (books.filter(m.Exists(tagged.filter(book=m.OuterRef('pk')))), wanted),
        (books.filter(m.Exists(tagged)), everything),
    ):
        answer = table.fetch_sync(every('title'), rows)
        assert (sorted(answered(answer)), answer.recordsTotal, answer.recordsFiltered) == (
            shown,
            len(shown),
            len(shown),
        )


def test_a_path_two_columns_show_is_selected_for_each_under_a_window_filter(relations: None):
    """SPEC-J1.1: Django wraps a filter on a window function in a select that names each expression once. Breaks when two
    columns of one path are one expression to it: the second is missing, which the database refuses."""
    book = app().Book
    rows = book.objects.annotate(place=place_of_each_author()).filter(place=1)
    table = django_table(book, [Column('id'), Column('title'), Column('again', field='title')])
    answer = table.fetch_sync(every('id', 'title', 'again'), rows)
    expected = [(row.pk, row.title, row.title) for row in rows.order_by('pk')]
    assert [(row['id'], row['title'], row['again']) for row in answer.data] == expected


@pytest.mark.parametrize('queryset', SINGLE_ROW_QUERYSETS)
def test_a_queryset_across_a_relation_that_gives_each_row_once_is_answered_as_django_evaluates_it(
    relations: None, queryset: Callable[[Any], Any]
):
    """SPEC-J1.6: A false refusal costs an adopter as much as a missed one. Breaks when the check for repeated rows refuses a
    QuerySet whose relation Django turns into a subquery, a single-valued join or a grouping, or when such a QuerySet
    is answered with other rows or counts than Django's."""
    answers_as_django(queryset(orm()))


@pytest.mark.parametrize(
    ('model', 'columns', 'queryset'),
    [
        pytest.param(
            'Novel',
            [Column('id'), Column('title'), Column('genre')],
            lambda m: m.Novel.objects.all(),
            id="multi-table inheritance, from the child's side",
        ),
        pytest.param(
            'Profile',
            [Column('id'), Column('city'), Column('author', field='author__name')],
            lambda m: m.Profile.objects.all(),
            id='a forward one-to-one',
        ),
        pytest.param(
            'Note',
            [Column('id'), Column('text')],
            lambda m: m.Note.objects.filter(noted_book__title__contains='a'),
            id='a filter over the way back of a GenericRelation',
        ),
        pytest.param(
            'Book',
            [Column('id'), Column('author_key', field='author__pk')],
            lambda m: m.Book.objects.all(),
            id="a foreign key's primary key by Django's alias of it",
        ),
    ],
)
def test_a_model_over_a_single_valued_relation_is_answered_as_django_evaluates_it(
    relations: None, model: str, columns: list[Column], queryset: Callable[[Any], Any]
):
    """SPEC-J1.6: Breaks when a model that joins its parent's table (multi-table inheritance) or reads across a one-to-one is
    refused as repeating rows, or answered with other rows than Django's, and when `pk`, which names every model's
    primary key in a path, is looked up as a field of that name."""
    rows = queryset(orm())
    names = [column.name for column in columns]
    expected = [list(row) for row in rows.order_by('pk').values_list(*(column.source for column in columns))]
    assert expected
    answer = django_table(getattr(app(), model), columns).fetch_sync(every(*names), rows)
    assert [[row[name] for name in names] for row in answer.data] == expected
    assert (answer.recordsTotal, answer.recordsFiltered) == (len(expected), len(expected))


@pytest.mark.parametrize(
    ('grouped', 'also'),
    [
        pytest.param(False, lambda rows: rows, id='a row each'),
        pytest.param(True, lambda rows: rows, id='a table that aggregates'),
        pytest.param(False, lambda rows: rows.distinct(), id='distinct'),
        pytest.param(False, lambda rows: rows.annotate(shelved=count_of('shelves')).distinct(), id='grouped, distinct'),
    ],
)
def test_a_window_a_table_shows_is_counted_before_the_filter_on_it(
    relations: None, grouped: bool, also: Callable[[Any], Any]
):
    """SPEC-J1.1: a QuerySet filtered on a window function, and a table that shows one, answer the values Django does: each
    row's place among all its author's books, not among those the filter left. The key is shown too, and one path twice.
    Breaks when the rows are selected again by their keys, which counts the places anew, or when Django's SQL, which
    names an expression once, leaves out a column another one repeats (the database's error)."""
    from django.db.models import Count
    from django.db.models import F
    from django.db.models import Window
    from django.db.models.functions import RowNumber

    book = app().Book
    shown = {'place': place_of_each_author(), 'age': Window(RowNumber(), order_by=F('id').asc())}
    shown |= {'tagged': Count('tags')} if grouped else {}
    columns = [Column('id'), Column('title'), Column('again', field='title'), *(Column(name) for name in shown)]
    rows = also(book.objects.annotate(rank=place_of_each_author()).filter(rank=2))
    expected = [list(row) for row in rows.annotate(**shown).order_by('pk').values_list('id', 'title', *shown)]
    assert {row[2] for row in expected} == {2}  # the case is real: a second book of an author
    answer = django_table(book, columns, annotations=shown).fetch_sync(every('id', 'title', 'again', *shown), rows)
    assert answer.errorCode is None, answer.error
    assert [[row[name] for name in ('id', 'title', *shown)] for row in answer.data] == expected
    assert [row['again'] for row in answer.data] == [row['title'] for row in answer.data]


@pytest.mark.skipif(DJANGO_VENDOR == 'mariadb', reason='MariaDB refuses a filter on an aggregate beside a window')
@pytest.mark.parametrize(
    ('grouped', 'queryset'),
    [
        pytest.param(
            False, lambda rows: rows.annotate(n=count_of('tags')).filter(n__gte=0), id='a filter on its count'
        ),
        pytest.param(True, lambda rows: rows.annotate(n=count_of('author')), id='a table that aggregates'),
    ],
)
def test_a_window_a_table_shows_counts_the_chosen_rows_of_a_grouped_queryset(
    relations: None, grouped: bool, queryset: Callable[[Any], Any]
):
    """PRD-J1: a QuerySet grouped by an aggregate and filtered on a window function is read by its keys, so a window
    the table shows numbers the chosen rows alone. Breaks when the table selects from the QuerySet as it is, which
    numbers the rows before its filter."""
    from django.db.models import Count
    from django.db.models import F
    from django.db.models import Window
    from django.db.models.functions import RowNumber

    book = app().Book
    shown = {'age': Window(RowNumber(), order_by=F('id').asc())}
    shown |= {'tagged': Count('tags')} if grouped else {}
    rows = queryset(book.objects.all()).annotate(rank=place_of_each_author()).filter(rank=2)
    chosen = sorted(row.pk for row in rows)
    assert chosen and chosen[0] != min(book.objects.values_list('pk', flat=True))  # the case is real
    table = django_table(book, [Column('id'), *(Column(name) for name in shown)], annotations=shown)
    answer = table.fetch_sync(every('id', *shown), rows)
    assert answer.errorCode is None, answer.error
    assert [(row['id'], row['age']) for row in answer.data] == [(key, at) for at, key in enumerate(chosen, 1)]


def tagged(models: Any) -> Any:
    from django.db.models import Count

    return models.Book.objects.annotate(tagged=Count('tags'))


def numbered(models: Any) -> Any:
    from django.db.models import F
    from django.db.models import Window
    from django.db.models.functions import RowNumber

    return models.Book.objects.annotate(place=Window(RowNumber(), order_by=F('id').asc()))


@pytest.mark.parametrize(
    'queryset',
    [
        pytest.param(lambda m: m.Book.objects.none(), id='none()'),
        pytest.param(lambda m: m.Book.objects.filter(pk__in=[]), id='a filter on an empty list'),
        pytest.param(lambda m: tagged(m).filter(tagged__in=[]), id='a count in an empty list'),
        pytest.param(lambda m: tagged(m).filter(tagged__in=[], pages__gt=1), id='a count in none, and a field'),
        pytest.param(lambda m: numbered(m).filter(place__in=[]), id='a window function in an empty list'),
    ],
)
def test_a_queryset_django_knows_is_empty_answers_no_rows(books: None, queryset: Callable[[Any], Any]):
    """SPEC-J1.1: Django compiles no SQL for a QuerySet it knows selects nothing (it raises `EmptyResultSet`), as a view passes
    ``none()`` to a user who may see no row, or filters on a list that is empty. Breaks when that reaches the app as an
    exception instead of an answer with no rows and both counts 0."""
    answer = books_table().fetch_sync(every(*NAMES, search={'value': 'a'}), queryset(orm()))
    assert answer.errorCode is None, answer.error
    assert (answer.recordsTotal, answer.recordsFiltered, answer.data) == (0, 0, [])


def in_utc(dbapi_connection: Any, _: Any) -> None:
    """A new PostgreSQL connection's session in UTC, as Django sets its own when USE_TZ is on. A ``-c timezone``
    connect option is not enough: where PGTZ is set (CI sets a zone far from UTC), the session ran in that zone."""
    cursor = dbapi_connection.cursor()
    cursor.execute("SET TIME ZONE 'UTC'")
    cursor.close()
    dbapi_connection.commit()


def sqltable_answer(params: DTParams) -> DTResponse:
    """What SQLTable answers over the same rows, the books outer-joined to their authors, with each column of the type
    the model declares; on PostgreSQL in a UTC session, as Django's is. The title's length counts characters, as
    Django's `Length` does: MySQL's `LENGTH` counts bytes, its `CHAR_LENGTH` characters."""
    from django.db import connection

    length = sa.func.char_length if DJANGO_ON_MYSQL else sa.func.length
    metadata = sa.MetaData()
    book = sa.Table(
        'dtb_test_dj_book', metadata,
        sa.Column('id', sa.BigInteger, primary_key=True), sa.Column('title', sa.String(80)),
        sa.Column('author_id', sa.BigInteger), sa.Column('price', sa.Numeric(10, 2)), sa.Column('published', sa.Date),
        sa.Column('stamped', sa.DateTime(timezone=True)), sa.Column('in_print', sa.Boolean),
        sa.Column('pages', sa.Integer),
    )  # fmt: skip
    author = sa.Table(
        'dtb_test_dj_author',
        metadata,
        sa.Column('id', sa.BigInteger, primary_key=True),
        sa.Column('name', sa.String(50)),
    )
    rows = (
        sa.select(
            book.c.id, book.c.title, author.c.name.label('author'), book.c.price, book.c.published, book.c.stamped,
            book.c.in_print, book.c.pages, length(book.c.title, type_=sa.Integer).label('title_len'),
        )
        .select_from(book.outerjoin(author, book.c.author_id == author.c.id))
        .subquery()
    )  # fmt: skip
    plain = SQLTable(rows, [Column(name) for name in NAMES], unique_key='id')
    if DJANGO_ON_POSTGRESQL:
        engine = sa.create_engine(SQL_URLS[0])
        event.listen(engine, 'connect', in_utc)
    elif DJANGO_ON_MYSQL:
        engine = sa.create_engine(SQL_URLS[0])
    else:
        engine = sa.create_engine(f'sqlite:///{connection.settings_dict["NAME"]}')
    try:
        with Session(engine) as session:
            return plain.fetch_sync(params, session)
    finally:
        engine.dispose()


#: Requests whose answers, rows and values included, are SQLTable's over the same rows
REQUESTS: list[Any] = [
    pytest.param({}, id='every row: date, aware datetime, Decimal, boolean and annotation values'),
    pytest.param({'search': {'value': 'café'}}, id='a non-ASCII word'),
    pytest.param({'search': {'value': "O'B"}}, id='a quote'),
    pytest.param({'search': {'value': '50%'}}, id='a percent sign'),
    pytest.param({'search': {'value': '2024-03-05'}}, id='a date as text'),
    pytest.param({'search': {'value': '0.31'}}, id='a Decimal as text'),
    pytest.param(criterion('stamped', '=', '2024-03-05'), id='the day of an aware datetime, one at midnight UTC'),
    pytest.param(criterion('stamped', '<', '2024-03-05'), id='before a day of an aware datetime'),
    pytest.param(criterion('published', '>', '2024-03-05'), id='after a date'),
    pytest.param(criterion('price', '=', '12.3'), id='a Decimal equal'),
    pytest.param(criterion('price', '>', '1'), id='a Decimal greater'),
    pytest.param(criterion('in_print', '=', 'true'), id='a boolean'),
    pytest.param(criterion('in_print', 'null'), id='an empty boolean'),
    pytest.param(criterion('author', '=', 'zoë'), id='a name across the foreign key, folded'),
    pytest.param(criterion('title_len', '>', '7'), id='the annotation'),
    pytest.param({'order': [{'column': 5, 'dir': 'desc'}]}, id='ordered by the aware datetime'),
    pytest.param({'order': [{'column': 2, 'dir': 'asc'}]}, id='ordered by the name across the foreign key'),
    pytest.param({'order': [{'column': 3, 'dir': 'desc'}]}, id='ordered by the Decimal'),
]


@pytest.mark.parametrize('body', REQUESTS)
def test_rows_values_filters_and_orders_are_sqltables_over_the_same_rows(books: None, body: dict[str, Any]):
    """SPEC-J1.3: Breaks when a model field is given the wrong SQL type (a Decimal read as a float, a date or datetime left as
    the text SQLite stores or as the object Django's SQLite converters make), or the foreign key's path is joined so
    that a book without an author drops out. It cannot see whether a datetime is declared timezone-aware: Django's
    PostgreSQL session is in UTC and SQLite, MySQL's and MariaDB's `DATETIME` store no offset, so both declarations
    answer alike here (checked by mutation on SQLite and PostgreSQL, 2026-12-18), nor a defect DjangoTable shares with SQLTable (the test below states PRD-F21's rows)."""
    table = books_table()
    params = every(*NAMES, **body)
    answer = table.fetch_sync(params, app().Book.objects.all())
    assert answered(answer)
    assert answer.model_dump_json() == sqltable_answer(params).model_dump_json()


@pytest.mark.parametrize(
    ('condition', 'titles'),
    [
        pytest.param('=', ['50% off', "It's café"], id='on the day'),
        pytest.param('<', ['a :b zzz', 'Zoë again'], id='before the day'),
    ],
)
def test_the_day_of_an_aware_datetime_is_its_utc_day_with_its_midnight(books: None, condition: str, titles: list[str]):
    """PRD-F21's rows, stated directly: the comparison with SQLTable above cannot see a defect the two share. A book
    stamped at midnight UTC is on that day, one at 23:30 UTC on it too, one at the next midnight not, and one a
    second before midnight the day before. Breaks when a datetime at midnight is placed on the day before, or the day
    is read in another zone than UTC."""
    book = app().Book
    table = django_table(book, [Column('title'), Column('stamped')])
    answer = table.fetch_sync(
        every('title', 'stamped', **criterion('stamped', condition, '2024-03-05')), book.objects.all()
    )
    assert sorted(answered(answer)) == sorted(titles)


@ON_POSTGRESQL_ONLY
@pytest.mark.parametrize('zone', ['Pacific/Kiritimati', 'America/Adak'])
def test_the_day_of_an_aware_datetime_is_its_utc_day_whatever_the_sessions_zone(books: None, zone: str):
    """PRD-F21: Django's PostgreSQL session runs in the zone of the alias's TIME_ZONE setting, UTC unless an app sets it. A
    book's day is its UTC day there too. Breaks when the column is declared without a time zone: PostgreSQL then reads
    the day's midnights in the session's zone, 14 hours before UTC's or 10 after."""
    from django.db import connection

    book = app().Book
    table = django_table(book, [Column('title'), Column('stamped')])
    with connection.cursor() as cursor:
        cursor.execute("SELECT set_config('TimeZone', %s, false)", [zone])
    try:
        params = every('title', 'stamped', **criterion('stamped', '=', '2024-03-05'))
        assert sorted(answered(table.fetch_sync(params, book.objects.all()))) == ['50% off', "It's café"]
    finally:
        connection.close()  # the next connection is in UTC again


def cast_kinds() -> dict[str, Any]:
    """A `Cast` of a book's field to each field type the books hold none of, by a column's name."""
    from django.db import models as db
    from django.db.models.functions import Cast

    whole = ('AutoField', 'SmallAutoField', 'SmallIntegerField', 'PositiveIntegerField', 'PositiveSmallIntegerField',
             'PositiveBigIntegerField')  # fmt: skip
    kinds = {name.lower(): Cast('pages', output_field=getattr(db, name)()) for name in whole}
    return kinds | {
        'text': db.ExpressionWrapper(db.F('title'), output_field=db.TextField()),  # MySQL casts to no VARCHAR
        'slug': db.ExpressionWrapper(db.F('title'), output_field=db.SlugField()),
        'ratio': Cast('pages', output_field=db.FloatField()),
        'at': Cast('stamped', output_field=db.TimeField()),
    }


def test_a_value_of_every_field_type_is_the_one_django_reads(books: None):
    """SPEC-J1.3: a column of each of Django's plain field types, here the output field of an annotation, is answered with
    the ORM's values. Breaks when a field type is no longer read (the table is refused when it is built) or is read as
    another type (a time as its text; on MySQL and MariaDB, where Django's cursor gives a `time`, a time taken for the
    `timedelta` the driver itself gives, which fails the request)."""
    book, kinds = app().Book, cast_kinds()
    names = ('id', *kinds)
    table = django_table(book, [Column(name) for name in names], annotations=kinds)
    answer = table.fetch_sync(every(*names), book.objects.all())
    assert answered(answer)
    expected = [tuple(row) for row in book.objects.annotate(**kinds).order_by('pk').values_list(*names)]
    assert [tuple(row[name] for name in names) for row in answer.data] == expected


@pytest.mark.parametrize('kind', ['SmallIntegerField', 'IntegerField', 'BigIntegerField'])
def test_the_lowest_number_of_an_integer_field_is_found(books: None, kind: str):
    """PRD-F25 on Django's own connection: `=`, `!=`, a range, a list and a pane take the lowest number the field holds.
    Django's psycopg 3 backend writes a value into the SQL, where `-32768::SMALLINT` is the negative of a number that is
    no SMALLINT, so PostgreSQL refused the query. Breaks when such a value stands without parentheses before its cast."""
    from django.db import models as db
    from django.db.models.functions import Cast

    book, bits = app().Book, {'SmallIntegerField': 16, 'IntegerField': 32, 'BigIntegerField': 64}[kind]
    lowest = -(2 ** (bits - 1))
    held = book.objects.get(title='Plain').pk
    _ = book.objects.filter(pk=held).update(pages=max(lowest, -(2**31)))
    field = getattr(db, kind)()
    held_there = Cast('pages', output_field=field)
    # -2**31 * 2**32, in two steps: MySQL finds the product itself out of range, though a BIGINT holds it
    number = held_there * (2**32 - 1) + held_there if bits == 64 else held_there
    kinds = {'number': db.ExpressionWrapper(number, output_field=field)}
    table = django_table(book, [Column('id'), Column('number')], annotations=kinds)

    def found(**asked: Any) -> list[int]:
        return answered(table.fetch_sync(every('id', 'number', **asked), book.objects.all()))

    others = sorted(set(book.objects.values_list('pk', flat=True)) - {held})
    for condition, expected in (('=', [held]), ('<=', [held]), ('!=', others)):
        assert found(**criterion('number', condition, str(lowest))) == expected
    assert found(searchPanes={'number': [str(lowest), '5']}) == [held]


def test_a_ranked_key_of_more_digits_than_a_decimal_key_declares_is_refused(books: None):
    """PRD-F48: `max_digits` of a `DecimalField` reaches the key's type, so a whole number no such key can be raises
    `ValueError`, and one of as many digits is taken. Breaks when the field's digits are dropped on the way, which leaves
    the app's mistake a list that finds nothing."""
    from django.db.models import DecimalField
    from django.db.models.functions import Cast

    book = app().Book
    number = {'number': Cast('pages', output_field=DecimalField(max_digits=3, decimal_places=0))}
    table = django_table(book, [Column('title'), Column('number')], annotations=number, unique_key='number')
    rows, params = book.objects.filter(pages__isnull=False), request('title', 'number')
    assert answered(table.fetch_sync(params, rows, **ranking([999, 200]))) == ["It's café"]
    with pytest.raises(ValueError, match='ranked'):
        table.fetch_sync(params, rows, **ranking([1000]))


def test_a_uuid_fields_text_is_searched_as_the_table_shows_it(books: None):
    """PRD-F23: the search box finds a `UUIDField`'s row by its UUID as the table shows it, hyphens included, where Django
    stores 32 hex digits (SQLite, MySQL) too. Breaks when those digits are searched as they are stored."""
    book = app().Book
    table = django_table(book, [Column('title', searchable=False), Column('ref')])
    params = every('title', 'ref', search={'value': '9b7d-4E2A'})
    assert answered(table.fetch_sync(params, book.objects.all())) == ['50% off']


def test_an_exact_match_on_a_uuid_field_finds_its_row(books: None):
    """#517: Django stores a `UUIDField` as 32 hex digits where the database has no UUID type (SQLite, MySQL). Breaks
    when the field's type does not take the client's text as a UUID: the query fails there."""
    book = app().Book
    table = django_table(book, [Column('title'), Column('ref')])
    answer = table.fetch_sync(
        every('title', 'ref', **criterion('ref', '=', '6F1C2A4E-9B7D-4E2A-A1F0-3C5D8E9B0A12')), book.objects.all()
    )
    assert answered(answer) == ['50% off']


# -- what the table refuses when it is built (#497) -----------------------------------------------------------------


@pytest.mark.parametrize(
    ('model', 'field'),
    [
        pytest.param('Book', 'nope', id='an unknown field'),
        pytest.param('Book', 'author__nope', id='an unknown field across a foreign key'),
        pytest.param('Book', 'tags__name', id='across a many-to-many'),
        pytest.param('Author', 'book__title', id='across a reverse foreign key'),
    ],
)
def test_a_column_whose_path_is_unknown_or_to_many_is_refused_naming_the_column(
    django_configured: None, model: str, field: str
):
    """SPEC-J1.5: Breaks when a path is checked only when a QuerySet runs it (an unknown one fails on the first request instead
    of at start-up), or a to-many path is let through, which repeats a row for each related row."""
    with pytest.raises(SchemaError, match='ghostly'):
        django_table(getattr(app(), model), [Column('id'), Column('ghostly', field=field)])


@pytest.mark.parametrize(
    'field',
    ['meta', 'code', 'lower_code'],
    ids=['a JSONField', 'a custom field with from_db_value', 'a subclass that inherits from_db_value'],
)
def test_a_field_with_a_converter_of_its_own_is_refused_naming_the_cast_or_rowhooks_fix_and_the_cast_works(
    books: None, field: str
):
    """SPEC-J1.5: A field whose class defines or inherits ``from_db_value`` gives other values through the ORM than its column
    holds, and the library's SQL does not run that converter. Breaks when such a field is let through (its rows
    would differ from the ORM's silently; for the subclass, when only the field's own class is looked at), or the fix
    the message names does not answer."""
    from django.db.models import TextField
    from django.db.models.functions import Cast

    book = app().Book
    with pytest.raises(SchemaError) as refused:
        django_table(book, [Column('id'), Column('converted', field=field)])
    assert all(name in str(refused.value) for name in ('converted', 'Cast', 'RowHooks')), str(refused.value)

    cast = {'converted': Cast(field, output_field=TextField())}
    fixed = django_table(book, [Column('id'), Column('converted')], annotations=cast)
    answer = fixed.fetch_sync(every('id', 'converted'), book.objects.all())
    assert answered(answer) == list(book.objects.order_by('pk').values_list('pk', flat=True))
    expected = list(book.objects.annotate(**cast).order_by('pk').values_list('converted', flat=True))
    assert [row['converted'] for row in answer.data] == expected


def _key_of_a_link() -> dict[str, Any]:
    from django.db.models import OuterRef
    from django.db.models import Subquery

    links = app().CodedLink.objects.filter(pk=OuterRef('pk'))
    return {'shown': Subquery(links.values('coded')[:1])}


def _warned(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [each.getMessage() for each in caplog.records if each.name == 'datatables_backend']


@pytest.mark.parametrize('path', ['coded', 'coded_id', 'child', 'child__coded_ptr', 'slugged', 'a subquery'])
def test_a_relation_to_a_key_that_django_converts_is_answered_as_stored_and_warned_of(
    books: None, caplog: pytest.LogCaptureFixture, path: str
):
    """PRD-J1: the column holds the key of the other row as it is stored (`abc`), where Django gives `ABC`: an app that
    hides its ids shows them. Breaks when nothing says so, or when the warning names no column or no way out."""
    models = app()
    child = models.CodedChild.objects.create(code='abc')
    slugged = models.Slugged.objects.create(slug='abc')  # its key is a plain number; `to_field` names the slug
    models.CodedLink.objects.create(coded_id='abc', child=child, slugged=slugged)
    selected, column = (
        (_key_of_a_link(), Column('shown')) if path == 'a subquery' else ({}, Column('shown', field=path))
    )
    table = django_table(models.CodedLink, [Column('id'), column], annotations=selected)
    (warning,) = _warned(caplog)
    assert all(
        each in warning
        for each in ('"shown"', 'shows the stored value', 'leave the column out', 'Cast', 'searchable=False')
    ), warning
    (record,) = (each.__dict__ for each in caplog.records if each.name == 'datatables_backend')
    assert (record['column'], record['field']) == ('shown', column.source)
    answer = table.fetch_sync(every('id', 'shown'), models.CodedLink.objects.all())
    assert [row['shown'] for row in answer.data] == ['abc']
    assert len(_warned(caplog)) == 1


def test_a_nearest_chunks_relation_to_a_key_that_django_converts_is_warned_of(
    django_configured: None, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    """PRD-J1, PRD-D26: a column of the nearest chunk reads the stored key too. Breaks when only the table's own columns
    are looked at."""
    document = app().VecDocument

    def declared() -> None:
        django_table(
            document,
            [Column('label')],
            vector_search=VectorSearch('chunks__meaning', 3),
            nearest_child_columns=[Column('owner', field='chunks__document')],
        )

    declared()
    assert _warned(caplog) == []
    monkeypatch.setattr(document._meta.pk, 'from_db_value', lambda *_: None, raising=False)
    declared()
    (warning,) = _warned(caplog)
    assert ('"owner"' in warning, 'RowHooks' in warning, 'Cast' in warning) == (True, True, False), warning


def test_the_guides_table_over_such_a_key_hides_it(books: None):
    """The block of docs/django.md as it is printed, but for the names of the model, its field and the key's type. Breaks
    when a name in it is wrong, or when it shows the stored key."""
    from django.db.models import CharField
    from django.db.models.functions import Cast

    from datatables_backend.django import DjangoTable

    page = (Path(__file__).parents[1] / 'docs/django.md').read_text()
    (block,) = (each for each in re.findall(r'```python\n(.*?)```', page, re.DOTALL) if 'hidden(' in each)
    models = app()
    models.CodedLink.objects.create(coded=models.Coded.objects.create(code='abc'))
    names: dict[str, Any] = {
        'DjangoTable': DjangoTable, 'Order': models.CodedLink, 'Column': Column, 'RowHooks': RowHooks, 'Cast': Cast,
        'BigIntegerField': lambda: CharField(max_length=20), 'hidden': lambda stored: f'h{len(stored)}',
    }  # fmt: skip
    exec(block.replace("Cast('owner'", "Cast('coded'"), names)  # noqa: S102  # our own page
    answer = names['orders'].fetch_sync(every('id', 'owner_key'), models.CodedLink.objects.all())
    assert [row['owner_key'] for row in answer.data] == ['h3']


def test_a_key_that_is_a_relation_to_its_own_model_is_refused_by_django(django_configured: None):
    """PRD-J1: such a key names no value, and Django says so. Breaks when it is followed from itself to itself without
    an end, which stops the app's start without a word."""
    with pytest.raises(ValueError, match='output_field'):
        django_table(app().Ring, [Column('ring')])


def test_a_relation_to_an_ordinary_key_is_not_warned_of(relations: None, caplog: pytest.LogCaptureFixture):
    """PRD-J1: a foreign key, one to one, and one to a multi-table child, whose key is itself a relation. Breaks when
    every relation is warned of."""
    models = app()
    django_table(models.Book, [Column('id'), Column('author'), Column('author_id')])
    django_table(models.Profile, [Column('author')])
    django_table(models.Novel, [Column('id'), Column('book_ptr')])
    assert _warned(caplog) == []


def test_the_ways_out_of_a_key_that_django_converts(books: None, caplog: pytest.LogCaptureFixture):
    """PRD-J1: what the warning advises. A `Cast` shows, filters and orders the stored key on purpose; closed to searches
    and orders and shaped by a hook, it gives the client nothing of the stored key: not the value, not whether one
    exists. Neither is warned of."""
    from django.db.models import CharField
    from django.db.models.functions import Cast

    models = app()
    for code in ('abc', 'xyz'):
        models.CodedLink.objects.create(coded=models.Coded.objects.create(code=code))
    links, key = models.CodedLink.objects.all(), {'key': Cast('coded', CharField(max_length=20))}
    shown = django_table(models.CodedLink, [Column('id'), Column('key')], annotations=key)
    hidden = django_table(
        models.CodedLink,
        [Column('id'), Column('key', searchable=False, orderable=False)],
        annotations=key,
        row_hooks=RowHooks(shape=lambda row: {**row, 'key': row['key'].upper()}),
    )
    assert _warned(caplog) == []

    def asked(table: Any, **what: Any) -> Any:
        answer = table.fetch_sync(every('id', 'key', **what), links)
        return answer.errorCode or [row['key'] for row in answer.data]

    down = {'order': [{'column': 1, 'dir': 'desc'}]}
    assert asked(shown, **down) == ['xyz', 'abc']
    assert asked(shown, **criterion('key', '=', 'xyz')) == ['xyz']
    assert asked(hidden) == ['ABC', 'XYZ']
    asks = [down, criterion('key', '=', 'xyz'), criterion('key', '!null'), {'searchPanes': {'key': {'0': 'xyz'}}}]
    asks += [{'column_search': {'key': {'value': 'xyz'}}}, {'column_search': {'key': {'multi_values': ['xyz']}}}]
    assert [asked(hidden, **each) for each in asks] == ['invalid_filter'] * len(asks)
    assert asked(hidden, search={'value': 'xyz'}) == []


@pytest.mark.parametrize(
    'field',
    ['meta', 'code', 'lower_code'],
    ids=['a JSONField', 'a custom field with from_db_value', 'a subclass that inherits from_db_value'],
)
def test_an_annotation_whose_output_field_converts_in_python_is_refused_as_a_column_path_is(
    django_configured: None, field: str
):
    """SPEC-J1.5: An annotation's values pass its output field's ``from_db_value`` through the ORM as a field's do (``F('code')``
    is the field ``code``). Breaks when only a column's path is checked, so that the same field under an annotation
    gives other values than the ORM silently. The fix the message names, a Cast, is answered in the test above."""
    from django.db.models import F

    with pytest.raises(SchemaError) as refused:
        django_table(app().Book, [Column('id'), Column('converted')], annotations={'converted': F(field)})
    assert all(name in str(refused.value) for name in ('converted', 'Cast', 'RowHooks')), str(refused.value)


@pytest.mark.parametrize(
    ('declared', 'named'),
    [
        pytest.param(lambda db: {'x': db.F('ghostly')}, 'ghostly', id='an unknown field (FieldError)'),
        pytest.param(lambda db: {'title': db.Value('a')}, 'title', id="a field's name (ValueError)"),
    ],
)
def test_an_annotation_django_cannot_select_is_refused_when_the_table_is_built(
    django_configured: None, declared: Callable[[Any], dict[str, Any]], named: str
):
    """SPEC-J1.5: Breaks when an annotation Django refuses reaches the app as Django's own exception instead of the SchemaError
    every other mistake in the declaration raises, naming the field."""
    from django.db import models as db

    with pytest.raises(SchemaError, match=named):
        django_table(app().Book, [Column('id')], annotations=declared(db))


@pytest.mark.parametrize(
    ('act', 'named'),
    [
        pytest.param(lambda m: m.fetch(m.Book.objects.all()[:2]), 'sliced', id='a sliced QuerySet'),
        pytest.param(
            lambda m: m.fetch(m.Book.objects.filter(pages=3).union(m.Book.objects.filter(pages=7))),
            'combined',
            id='a combined QuerySet',
        ),
        pytest.param(lambda m: m.fetch(m.Author.objects.all()), 'Author', id="another model's QuerySet"),
        pytest.param(lambda m: django_table(m.Book, [Column('id'), Column('took')]), 'Cast', id='a DurationField'),
        pytest.param(lambda m: django_table(m.Book, [Column('id'), Column('blob')]), 'Cast', id='a BinaryField'),
    ],
)
def test_a_queryset_or_a_field_the_table_cannot_serve_is_refused_naming_the_fix(
    books: None, act: Callable[[Any], Any], named: str
):
    """SPEC-J1.5, SPEC-J1.6: Breaks when a check is dropped: another model's QuerySet that has the declared columns (here only `id`) is
    answered as this model's rows, and a field type the table has no SQL type for is read with a wrong one; a slice
    or a union fails inside Django instead (a TypeError or NotSupportedError that does not say to pass the QuerySet
    itself)."""
    names = orm()
    names.fetch = lambda rows: django_table(names.Book, [Column('id')]).fetch_sync(every('id'), rows)
    with pytest.raises(SchemaError, match=named):
        act(names)


def test_a_list_of_rows_is_refused_naming_the_queryset_it_takes(books: None):
    """SPEC-J1.6: Breaks when a list (a QuerySet already evaluated) is read as one, which fails with an AttributeError of the
    library's insides instead of naming what the table takes."""
    book = app().Book
    with pytest.raises(TypeError, match='QuerySet'):
        books_table().fetch_sync(every(*NAMES), list(book.objects.all()))


@pytest.mark.parametrize(
    'queryset',
    [
        pytest.param(lambda m: m.Book.objects.values('title'), id='values()'),
        pytest.param(lambda m: m.Book.objects.values_list('title'), id='values_list()'),
        pytest.param(lambda m: m.Book.objects.values('title').distinct(), id='values() made distinct'),
        pytest.param(lambda m: m.Book.objects.values('author').annotate(n=m.Count('id')), id='values() grouped'),
    ],
)
def test_a_queryset_that_selects_its_own_columns_is_refused(books: None, queryset: Callable[[Any], Any]):
    """SPEC-J1.6: A QuerySet of ``values()`` states its own rows (one per title, one per author), which the table, selecting the
    declared columns and the key itself, would read as the model's rows again. Breaks when such a QuerySet is
    answered (silently re-projected: a distinct or a grouping dropped). A QuerySet that only loads its model otherwise
    (``select_related``, ``defer``) is answered (SINGLE_ROW_QUERYSETS)."""
    with pytest.raises(SchemaError, match='values'):
        books_table().fetch_sync(every(*NAMES), queryset(orm()))


# -- to-many joins in the request's QuerySet (#497) ----------------------------------------------------------------


@pytest.mark.parametrize(
    ('model', 'queryset'),
    [
        pytest.param(
            'Book', lambda m: m.Book.objects.filter(tags__name__in=['t1', 't2']), id='filter across a many-to-many'
        ),
        pytest.param(
            'Author', lambda m: m.Author.objects.filter(book__pages__gt=5), id='filter across a reverse foreign key'
        ),
        pytest.param(
            'Book', lambda m: m.Book.objects.annotate(tag=m.F('tags__name')), id='annotate across a many-to-many'
        ),
        pytest.param('Book', lambda m: m.Book.objects.extra(tables=['dtb_test_dj_tag']), id='a table of its own'),
        pytest.param(
            'Book',
            lambda m: m.Book.objects.filter(shelves__name__startswith='s'),
            id='filter across a many-to-many through a model of its own',
        ),
        pytest.param(
            'Book', lambda m: m.Book.objects.filter(notes__text__startswith='n'), id='filter across a GenericRelation'
        ),
        pytest.param(
            'Book',
            lambda m: m.Book.objects.annotate(
                tagged=m.FilteredRelation('tags', condition=m.Q(tags__name__startswith='t'))
            ).filter(tagged__isnull=False),
            id='a FilteredRelation over a many-to-many',
        ),
    ],
)
def test_a_queryset_that_repeats_rows_is_refused_naming_distinct_and_answers_each_row_once_when_distinct(
    relations: None, model: str, queryset: Callable[[Any], Any]
):
    """SPEC-J1.6: A QuerySet joined over a many-valued relation gives a row once for each related row, so the primary key no
    longer tells the rows apart (PRD-O3) and the counts and pages are wrong. Each case takes another path through
    Django's query. Breaks when such a QuerySet is answered with its repeated rows, or when ``.distinct()``, the fix
    the message names with ``Exists``, is refused too."""
    models = app()
    rows = queryset(orm())
    keys = [row.pk for row in rows]  # the objects, as the app reads them (values_list would group otherwise)
    assert len(keys) > len(set(keys))  # the case is real: the ORM gives a row twice
    table = django_table(getattr(models, model), [Column('id'), Column('name' if model == 'Author' else 'title')])
    with pytest.raises(SchemaError, match=r'(?s)(?=.*\.distinct\(\)).*Exists.*OuterRef'):
        table.fetch_sync(every('id', 'name' if model == 'Author' else 'title'), rows)
    answer = table.fetch_sync(every('id', 'name' if model == 'Author' else 'title'), rows.distinct())
    assert answered(answer) == sorted(set(keys))
    assert answer.recordsTotal == len(set(keys))


@pytest.mark.parametrize('grouped', [False, True], ids=['a row each', 'a table that aggregates'])
def test_distinct_answers_each_row_once_under_a_window_filter_too(relations: None, grouped: bool):
    """SPEC-J1.6: Django applies `distinct()` inside the select it filters a window function in, where a repeated row has
    another place each time, so the ORM gives it twice. The table answers it once, as the message that names `distinct()`
    says, and without it refuses the QuerySet. Breaks when Django's rows are counted as they come."""
    from django.db.models import Count

    book = app().Book
    rows = book.objects.filter(tags__name__startswith='t').annotate(place=place_of_each_author()).filter(place__lte=3)
    keys = [row.pk for row in rows.distinct()]
    assert len(keys) > len(set(keys))  # the case is real: the ORM gives a row twice
    shown = {'tagged': Count('tags')} if grouped else {}
    table = django_table(book, [Column('id'), *(Column(name) for name in shown)], annotations=shown)
    with pytest.raises(SchemaError, match=r'\.distinct\(\)'):
        table.fetch_sync(every('id', *shown), rows)
    answer = table.fetch_sync(every('id', *shown), rows.distinct())
    assert answered(answer) == sorted(set(keys))
    assert answer.recordsTotal == len(set(keys))


def test_distinct_answers_each_row_once_beside_a_window_the_table_shows(relations: None):
    """SPEC-J1.6: a window function the table shows counts a row that a join repeats at another place each time, so the
    ORM's `distinct()` leaves it twice. The table shows each row once, with its place among the rows the QuerySet
    leaves. Breaks when such a row comes twice, under one key."""
    book = app().Book
    rows = book.objects.filter(tags__name__startswith='t').distinct()
    assert (
        len(rows.annotate(place=place_of_each_author()).values_list('pk', 'place')) > rows.count()
    )  # the case is real
    table = django_table(book, [Column('id'), Column('place')], annotations={'place': place_of_each_author()})
    answer = table.fetch_sync(every('id', 'place'), rows)
    left = list(book.objects.filter(pk__in=rows.values('pk')).annotate(place=place_of_each_author()).order_by('pk'))
    assert [(row['id'], row['place']) for row in answer.data] == [(row.pk, row.place) for row in left]
    assert answer.recordsTotal == rows.count()


def test_an_annotation_across_a_many_valued_relation_is_refused_and_an_aggregate_over_it_is_answered(books: None):
    """SPEC-J1.5: The table's own annotation ``F('tags__name')`` joins the tags, so a book with two tags comes twice, and
    ``.distinct()`` on the QuerySet cannot help: the tag differs. Breaks when such an annotation is answered with
    the repeated rows (only the request's QuerySet is checked for joins, not the table's annotations; or an aggregate
    beside it is taken to make every row one), or when an aggregate over the relation (``Count('tags')``, one row per
    book) is refused too."""
    from django.db.models import Count
    from django.db.models import F
    from django.db.models import OuterRef
    from django.db.models import Subquery
    from django.db.models.functions import Upper

    book = app().Book
    assert book.objects.annotate(tag=F('tags__name')).count() > book.objects.count()  # the case is real
    refused: list[dict[str, Any]] = [
        {'tag': F('tags__name')},
        {'n': Count('tags'), 'tag': F('tags__name')},  # beside an aggregate, which groups by the tag
        {'n': Count('tags'), 'tag': Upper('tags__name')},  # inside an expression
        {'n': Count('tags'), 'tag': Subquery(app().Tag.objects.filter(pk=OuterRef('tags__pk')).values('name')[:1])},
        {'n': Count('tags'), 'tag': app().Tag.objects.filter(pk=OuterRef('tags__pk')).values('name')[:1]},
    ]
    for declared in refused:
        with pytest.raises(SchemaError, match='tags'):
            tagged = django_table(book, [Column('id'), Column('tag')], annotations=declared)
            tagged.fetch_sync(every('id', 'tag'), book.objects.all())
    beside = {'n': Count('tags'), 'who': Upper('author__name')}  # across a single-valued relation: one row per book
    grouped = django_table(book, [Column('id'), Column('n'), Column('who')], annotations=beside)
    answer = grouped.fetch_sync(every('id', 'n', 'who'), book.objects.all())
    expected = book.objects.annotate(**beside).order_by('pk').values_list('pk', 'n', 'who')
    assert [(row['id'], row['n'], row['who']) for row in answer.data] == list(expected)
    counted = django_table(book, [Column('id'), Column('tag_count')], annotations={'tag_count': Count('tags')})
    answer = counted.fetch_sync(every('id', 'tag_count'), book.objects.all())
    expected = book.objects.annotate(tag_count=Count('tags')).order_by('pk').values_list('pk', 'tag_count')
    assert [(row['id'], row['tag_count']) for row in answer.data] == list(expected)
    assert answer.recordsTotal == book.objects.count()


# -- the key, async and the core's options ---------------------------------------------------------------------------


def test_rows_that_tie_on_the_order_come_in_the_order_of_the_primary_key_which_no_column_declares(books: None):
    """SPEC-J1.3: The model's primary key ends every order, in the direction of the first entry, though no column declares it,
    so a tie never splits across pages. Breaks when the key is not the tie-breaker (another column, or none, which
    leaves the order of a tie to the database) or must be declared."""
    book = app().Book
    created = [book.objects.create(title='Twin', pages=pages).pk for pages in (3, 1, 2)]
    table = django_table(book, [Column('pages'), Column('title')])
    pages = []
    for start in range(3):
        params = request(
            'pages', 'title', search={'value': 'Twin'}, order=[{'column': 1, 'dir': 'desc'}], start=start, length=1
        )
        pages += answered(table.fetch_sync(params, book.objects.all()))
    by_key = dict(zip(created, (3, 1, 2), strict=True))
    assert pages == [by_key[key] for key in sorted(created, reverse=True)]


def test_the_querysets_own_order_is_not_used(books: None):
    """SPEC-J1.3: the request orders, and with no order in it the rows come in the primary key's order (PRD-O4), what
    the QuerySet orders by. Breaks when the QuerySet's `order_by` reaches the page, so that the client's order and the
    tie-breaker no longer decide it."""
    book = app().Book
    by_key = list(book.objects.order_by('pk').values_list('pk', flat=True))
    assert by_key != list(book.objects.order_by('-title').values_list('pk', flat=True))  # the case is real
    answer = books_table().fetch_sync(request(*NAMES), book.objects.order_by('-title'))  # no order
    assert answered(answer) == by_key


async def test_fetch_answers_as_fetch_sync(books: None):
    """SPEC-J1.1: `fetch` runs the sync path in a thread, as Django's async ORM does. Breaks when it runs Django's database
    calls in the event loop (Django refuses them there: SynchronousOnlyOperation) or answers otherwise."""
    from asgiref.sync import sync_to_async
    from django.db import connections

    params = every(*NAMES, search={'value': 'a'})
    rows = app().Book.objects.filter(pages__gt=5)
    try:  # Django keeps a connection per thread: the one sync_to_async's thread opens is closed at the end
        table = await sync_to_async(books_table)()  # as an app builds it, when its module is imported: not in the loop
        expected = await sync_to_async(table.fetch_sync)(params, rows)
        answer = await table.fetch(params, rows)
    finally:
        await sync_to_async(connections.close_all)()
    assert answered(expected)
    assert answer.model_dump_json() == expected.model_dump_json()


def test_the_options_of_the_core_are_passed_on(books: None):
    """SPEC-J1.7: `max_filtered_count` bounds the filtered count, `max_options` an option list, `searchbuilder_options` adds
    SearchBuilder's lists, which an answer has none of without it, `unique_key` names the declared column that breaks ties instead
    of the primary key, and `row_hooks` shapes the rows, each as SQLTable's does. Breaks when DjangoTable drops one of
    SQLTable's options on the way."""
    book = app().Book
    assert book.objects.filter(title__icontains='o').count() == 3  # three matches, so a bound of two cuts the count
    bounded = django_table(book, [Column('id'), Column('title')], max_filtered_count=2)
    answer = bounded.fetch_sync(every('id', 'title', search={'value': 'o'}), book.objects.all())
    assert (answer.recordsFiltered, answer.recordsFilteredBounded) == (2, True)

    listed = [Column('id'), Column('title', options=True)]
    asking = every('id', 'title', searchPanes_options={'cascade': False, 'viewCount': True, 'viewTotal': False})
    whole = django_table(book, listed).fetch_sync(asking, book.objects.all())
    assert whole.searchPanes is not None
    assert (len(whole.searchPanes.options['title']), whole.searchBuilder) == (6, None)
    capped = django_table(book, listed, max_options=5)  # one title more than the cap
    assert capped.fetch_sync(asking, book.objects.all()).searchPanes is None
    building = django_table(book, listed, searchbuilder_options=True)
    assert building.fetch_sync(asking, book.objects.all()).searchBuilder is not None

    for title in ('Tie c', 'Tie a', 'Tie b'):  # created in this order, so the key's order is not the title's
        book.objects.create(title=title, pages=1000)
    keyed = django_table(book, [Column('pages'), Column('title')], unique_key='title')
    tied = every('pages', 'title', search={'value': 'Tie'}, order=[{'column': 0, 'dir': 'desc'}])
    assert [row['title'] for row in keyed.fetch_sync(tied, book.objects.all()).data] == ['Tie c', 'Tie b', 'Tie a']

    shaped = django_table(
        book, [Column('id'), Column('title')], row_hooks=RowHooks(shape=lambda row: {'loud': row['title'].upper()})
    )
    answer = shaped.fetch_sync(every('id', 'title', search={'value': 'Tie'}), book.objects.all())
    assert answer.data == [{'loud': 'TIE C'}, {'loud': 'TIE A'}, {'loud': 'TIE B'}]


class KeyedHooks(RowHooks):
    """An app's own `RowHooks`, built from what the app knows and not from the hooks."""

    def __init__(self, prefix: str) -> None:
        super().__init__(row_id=lambda row: f'{prefix}{row["id"]}')


def test_row_hooks_of_an_apps_own_class_are_used_as_they_are(books: None):
    """SPEC-J1.7: a table without a search by meaning adds no field to its rows, so it takes the app's `RowHooks` as
    SQLTable does, also one of a subclass with a constructor of its own. Breaks when the hooks are rebuilt where no
    field is to be added, which calls that constructor with the hooks' names (a `TypeError` when the table is built)."""
    book = app().Book
    table = django_table(book, [Column('id')], row_hooks=KeyedHooks('book-'))
    answer = table.fetch_sync(every('id'), book.objects.filter(title='Plain'))
    [key] = answered(answer)
    assert answer.data == [{'id': key, 'DT_RowId': f'book-{key}'}]


# -- a ranked list of keys (PRD-F48, PRD-O9, PRD-C6, #547) ------------------------------------------------------------
# The reference property answers each of its requests with a list through DjangoTable too, over a model whose key is
# declared; these tests hold Django's own key: `pk` that no column declares, `unique_key`, and the QuerySet.


def test_a_ranked_list_orders_by_the_primary_key_no_column_declares_and_keeps_it_out_of_the_row(books: None):
    """PRD-F48, PRD-O9, PRD-C6: the list names the model's primary key, which no column declares: the rows come in the
    list's order, a key no book holds is ignored, and a row holds only the declared columns. Catches a list compared
    with another column, refused because the key is not declared, or a key left in the row."""
    book = app().Book
    pk = dict(book.objects.values_list('title', 'pk'))
    table = django_table(book, [Column('title'), Column('pages')])
    answer = table.fetch_sync(
        request('title', 'pages'), book.objects.all(), **ranking([pk['Plain'], 999, pk['50% off']])
    )
    assert answered(answer)
    assert answer.data == [{'title': 'Plain', 'pages': None}, {'title': '50% off', 'pages': 10}]
    assert (answer.recordsTotal, answer.recordsFiltered) == (6, 2)


def test_a_ranked_list_names_the_unique_key_and_the_querysets_rows_only(books: None):
    """PRD-F48, PRD-D11: with `unique_key='title'` the list holds titles, and a listed book the QuerySet leaves out
    (Plain, no pages) shows no row, while `recordsTotal` is the QuerySet's. Catches a list compared with the primary
    key in place of the declared key, and one that reaches past the QuerySet."""
    book = app().Book
    keyed = django_table(book, [Column('title'), Column('pages')], unique_key='title')
    rows = book.objects.filter(pages__gt=5)
    answer = keyed.fetch_sync(request('title', 'pages'), rows, **ranking(['Plain', 'No author', '50% off']))
    assert answered(answer) == ['No author', '50% off']
    assert (answer.recordsTotal, answer.recordsFiltered) == (4, 2)


def test_an_apps_mistake_in_a_ranked_list_raises_before_django_runs_a_statement(books: None):
    """PRD-F48: a `str` key of the integer primary key raises `TypeError` naming it before any statement reaches Django's
    connection. Catches a mistake left to the database, which compares the text and finds nothing, and a check that
    `DjangoTable` skips on its way to the SQL backend."""
    book = app().Book
    with recorder('default') as recording, pytest.raises(TypeError) as raised:
        books_table().fetch_sync(request(*NAMES), book.objects.all(), **ranking(['1']))
    assert recording.statements == []
    assert 'ranked' in str(raised.value)
    assert 'str' in str(raised.value)


async def test_fetch_answers_a_ranked_list_as_fetch_sync(books: None):
    """PRD-F48, PRD-O9: `fetch` passes the list on as `fetch_sync` does. Catches the async path dropping it."""
    from asgiref.sync import sync_to_async
    from django.db import connections

    try:
        book = app().Book
        pk = await sync_to_async(lambda: dict(book.objects.values_list('title', 'pk')))()
        table = await sync_to_async(books_table)()
        keys = ranking([pk['Zoë again'], pk["It's café"]])
        expected = await sync_to_async(lambda: table.fetch_sync(request(*NAMES), book.objects.all(), **keys))()
        answer = await table.fetch(request(*NAMES), book.objects.all(), **keys)
    finally:
        await sync_to_async(connections.close_all)()
    assert [row['title'] for row in expected.data] == ['Zoë again', "It's café"]
    assert answer.model_dump_json() == expected.model_dump_json()


# -- a query text alone (PRD-F50, #603) -------------------------------------------------------------------------------


def by_title(text: str) -> tuple[Any, Any]:
    """A full-text ranking every Django backend runs (PRD-F50): a book matches where its title holds the text, and
    scores the higher the nearer the title's start the text is."""
    from django.db.models import Q
    from django.db.models import Value
    from django.db.models.functions import StrIndex

    return Q(title__contains=text), StrIndex('title', Value(text)) * Value(-1)


@pytest.mark.parametrize(
    ('body', 'kept', 'expected', 'total'),
    [
        # `a` at 1 in `a :b zzz`, 3 in Plain, 4 in No author, 5 in Zoë again, 7 in It's café; 50% off holds none
        pytest.param({}, {}, ['a :b zzz', 'Plain', 'No author'], 6, id='best score first, cut at top_k'),
        # the titles holding `o`: 50% off, No author, Zoë again; of them `a` matches No author (4), Zoë again (5)
        pytest.param(
            {'column_search': {'title': {'value': 'o'}}}, {}, ['No author', 'Zoë again'], 6, id='a column search'
        ),
        # of the four books of more than 5 pages, 50% off alone holds no `a`
        pytest.param({}, {'pages__gt': 5}, ['No author', 'Zoë again', "It's café"], 4, id="the QuerySet's own filter"),
    ],
)
async def test_a_query_text_alone_answers_the_top_k_matches_best_score_first(
    books: None, body: dict[str, Any], kept: dict[str, Any], expected: list[str], total: int
):
    """PRD-F50 (#603): `DjangoTable` without `vector_search`, with `FullTextSearch(by_title, top_k=3)`, answers the
    text `a` without a query vector through `fetch_sync` and `fetch` with the books its condition matches under the
    request's column search, best score first, at most 3, in that order (no applied order), `recordsTotal` the 6
    books and `recordsFiltered` those kept. Catches DjangoTable refusing a full-text ranking without `vector_search` or
    a text without a vector (the release before #603), passing the text on to SQLTable without its query built from
    it, the matches cut before the column search (No author alone), `recordsFiltered` read as the matches (5), and a value
    of the QuerySet's filter sent in place of one of the text's, or the reverse, as both select the rows."""
    from asgiref.sync import sync_to_async
    from django.db import connections

    book = app().Book
    params, rows = request('id', 'title', **body), book.objects.filter(**kept)
    try:  # Django keeps a connection per thread: the one sync_to_async's thread opens is closed at the end
        table = await sync_to_async(
            lambda: django_table(book, [Column('id'), Column('title')], full_text_search=words_search(by_title, 3))
        )()
        synced = await sync_to_async(lambda: table.fetch_sync(params, rows, query_text='a'))()
        fetched = await table.fetch(params, rows, query_text='a')
    finally:
        await sync_to_async(connections.close_all)()
    for response in (synced, fetched):
        assert response.error is None, response.error
        assert ([row['title'] for row in response.data], response.recordsTotal, response.recordsFiltered) == (
            expected,
            total,
            len(expected),
        )


# -- the distance column (#602) and the nearest chunk's columns (#682) ------------------------------------------------
# A query vector reaches DjangoTable on PostgreSQL only (tests/test_sql_vector.py holds its distances there); a plain
# request runs on every leg.

#: The vector tables of tests/djangoapp/models.py (`VecItem`, `VecDocument`, `VecChunk`) without their vector columns,
#: which a request without a query vector never reads, so every leg's database creates them
VEC_TABLES = (
    'CREATE TABLE dtb_test_vec_items (id INTEGER PRIMARY KEY, label VARCHAR(20), team VARCHAR(10), active BOOLEAN)',
    'CREATE TABLE dtb_test_vec_chunks (id INTEGER PRIMARY KEY, parent_id INTEGER, body VARCHAR(40), hidden BOOLEAN)',
)


@contextmanager
def vec_tables(items: list[tuple[Any, ...]], chunks: list[tuple[Any, ...]]) -> Iterator[None]:
    """`VEC_TABLES` on the database of `default`, holding ``items`` (key, label, team, active) and ``chunks`` (key,
    parent, body, hidden), dropped at the end."""
    from django.db import connections

    def dropped() -> None:
        with connections['default'].cursor() as cursor:
            for name in ('dtb_test_vec_chunks', 'dtb_test_vec_items'):
                cursor.execute(f'DROP TABLE IF EXISTS {name}')

    dropped()
    with connections['default'].cursor() as cursor:
        for statement in VEC_TABLES:
            cursor.execute(statement)
        cursor.executemany('INSERT INTO dtb_test_vec_items (id, label, team, active) VALUES (%s, %s, %s, %s)', items)
        cursor.executemany(
            'INSERT INTO dtb_test_vec_chunks (id, parent_id, body, hidden) VALUES (%s, %s, %s, %s)', chunks
        )
    try:
        yield
    finally:
        dropped()


@pytest.fixture
def vec_rows(django_configured: None) -> Iterator[None]:
    """`VEC_TABLES` with two rows of `dtb_test_vec_items` and a visible chunk of each (`vec_tables`)."""
    with vec_tables(
        [(1, 'item 1', 'red', True), (2, 'item 2', 'blue', False)],
        [(11, 1, 'chunk 11', False), (21, 2, 'chunk 21', False)],
    ):
        yield


@pytest.mark.parametrize(
    ('model', 'field'),
    [
        pytest.param('VecItem', 'v', id='its own vector field'),
        pytest.param('VecDocument', 'chunks__meaning', id='a path'),
    ],
)
def test_a_plain_request_carries_the_distance_column_as_none_on_every_row(vec_rows: None, model: str, field: str):
    """#602, PRD-D25, PRD-D26: `DjangoTable` passes `distance_column` on, over its own vector field and over the path to
    child vectors, so a request without a query vector answers each row with the field, None. Catches the declaration
    dropped on DjangoTable's way to SQLTable (rows without the field, unlike SQLTable's), and a field added only where a
    query vector was given."""
    declared = getattr(app(), model)
    columns = [Column('id'), Column('label'), Column('team')]
    table = django_table(declared, columns, vector_search=VectorSearch(field, 3, distance_column='distance'))
    answer = table.fetch_sync(request('id', 'label', 'team'), declared.objects.all())
    assert answer.data == [
        {'id': 1, 'label': 'item 1', 'team': 'red', 'distance': None},
        {'id': 2, 'label': 'item 2', 'team': 'blue', 'distance': None},
    ]


@pytest.mark.skipif(DJANGO_ON_POSTGRESQL, reason='DjangoTable runs a search by meaning on PostgreSQL (PRD-D25)')
@pytest.mark.parametrize(
    'asks',
    [
        pytest.param(
            lambda table, rows: table.fetch_sync(request('id'), rows, query_vector=[1, 0, 0]), id='fetch_sync'
        ),
        pytest.param(lambda table, rows: table.check_vector_search_sync(rows), id='check_vector_search_sync'),
    ],
)
@pytest.mark.parametrize('vendor', [None, 'mysql', 'oracle'], ids=['this-database', 'mysql', 'oracle'])
def test_a_search_by_meaning_on_another_database_than_postgresql_is_refused_before_any_statement(
    vec_rows: None, asks: Callable[[Any, Any], object], vendor: str | None, monkeypatch: pytest.MonkeyPatch
):
    """PRD-D25: on the leg's database, unless it is PostgreSQL, a request with a query vector and the declaration check
    raise `SchemaError`, naming PostgreSQL and `SQLTable`, and send nothing. Catches a database that `SQLTable` searches
    by meaning (MariaDB, #649) reached through DjangoTable, which has no test there and answered with the database's own
    error for a column that is no vector. A vendor named stands in for a database of it, whose name need not sort
    after PostgreSQL's."""
    from django.db import connections

    if vendor is not None:
        monkeypatch.setattr(connections['default'], 'vendor', vendor)
    item = app().VecItem
    table = django_table(item, [Column('id')], vector_search=VectorSearch('v', 3))
    sent: list[str] = []

    def record(_conn: object, _cursor: object, statement: str, *_rest: object) -> None:
        sent.append(statement)

    event.listen(sa.Engine, 'before_cursor_execute', record)
    try:
        with pytest.raises(SchemaError) as refused:
            asks(table, item.objects.all())
    finally:
        event.remove(sa.Engine, 'before_cursor_execute', record)
    assert all(named in str(refused.value) for named in ('PostgreSQL', 'SQLTable')), str(refused.value)
    assert sent == []


def nearest_leaf(path: str = 'leaves__embedding', **keywords: Any) -> Any:
    """DjangoTable over `Folder` with `vector_search` on ``path`` and ``keywords``: built, never answered, as no table of
    `Folder` exists."""
    return django_table(app().Folder, [Column('id'), Column('slug')], vector_search=VectorSearch(path, 3), **keywords)


@pytest.mark.parametrize(
    'keywords',
    [
        pytest.param(
            lambda m: {'nearest_child_columns': [Column('leaf_key', field='leaves__pk')]},
            id="the primary key by Django's alias of it",
        ),
        pytest.param(lambda m: {'nearest_child_filter': m.Q(pk__in=[])}, id='a filter Django knows keeps nothing'),
        pytest.param(
            lambda m: {'nearest_child_filter': m.Q(linked__slug='a')},
            id='a filter across a forward relation of one row that is no foreign key',
        ),
    ],
)
def test_a_nearest_childs_columns_and_filter_django_takes_are_taken(
    django_configured: None, keywords: Callable[[Any], dict[str, Any]]
):
    """PRD-D26, #682: the chunk's `pk`, which docs/django.md says to show where a field cannot be, a filter on an empty
    list (an app's setting that hides every chunk) and one across a single-valued `ForeignObject` build. Breaks when
    `pk` is looked up as a field of that name, when Django's `EmptyResultSet` reaches the app, or when a relation that
    gives one row is refused as repeating the chunks."""
    nearest_leaf(**keywords(orm()))


@pytest.mark.parametrize(
    ('model', 'path', 'field'),
    [
        pytest.param('Folder', 'leaves__embedding', 'keyed_leaves__label', id='a field across another relation'),
        pytest.param('Folder', 'leaves__embedding', 'leaves__linked', id='a relation that has no column'),
        pytest.param('Author', 'book__title', 'book__code', id='a text field that converts in Python'),
        pytest.param('Author', 'book__title', 'book__tags', id='a many-to-many relation'),
    ],
)
def test_a_nearest_childs_column_the_table_cannot_show_is_refused_when_it_is_built(
    django_configured: None, model: str, path: str, field: str
):
    """PRD-D26, #682: the relation must be `vector_search`'s, whichever of the two names sorts first, the field one the
    related model's table holds, and its values the column's own. Breaks when a field of other rows than the nearest
    chunk's is shown, or a text Django's `from_db_value` would change is shown as it is stored."""
    with pytest.raises(SchemaError, match='shown'):
        django_table(
            getattr(app(), model),
            [Column('id')],
            vector_search=VectorSearch(path, 3),
            nearest_child_columns=[Column('shown', field=field)],
        )


def test_child_vectors_beyond_other_relations_are_refused_by_the_last_of_them(django_configured: None):
    """PRD-D26: from `Leaf` the path crosses `folder`, `summary` and `source`, each of one row, before the leaves of that
    folder: the message names `source`, whose model the table is to be built on instead. Catches another part of the
    path named."""
    path = 'folder__summary__source__leaves__embedding'
    with pytest.raises(SchemaError, match='reaches its vectors through source first'):
        django_table(app().Leaf, [Column('id')], vector_search=VectorSearch(path, 3))


@pytest.mark.parametrize('reader', ['vector_search', 'a column'])
def test_an_unknown_path_is_told_of_child_vectors_only_where_it_names_vectors(django_configured: None, reader: str):
    """PRD-D10, PRD-D26: `vector_search` on a path the model does not know says how a path to child vectors is written; a
    column's `field` does not, as it takes none. Catches the advice lost, or given for the wrong argument."""
    vectors = {'vector_search': VectorSearch('leavez__embedding', 3)} if reader == 'vector_search' else {}
    columns = [Column('id')] if vectors else [Column('id'), Column('label', field='leavez__embedding')]
    with pytest.raises(SchemaError, match=r"reads 'leavez__embedding', which is no field path of Folder") as refused:
        django_table(app().Folder, columns, **vectors)
    assert ('chunks__embedding' in str(refused.value)) is (reader == 'vector_search'), str(refused.value)


def test_an_unknown_vector_field_of_child_vectors_is_told_how_such_a_path_is_written(django_configured: None):
    """PRD-D26: the relation is right and the field after it is not: the message still says how a path to child vectors is
    written. Catches the advice lost for the second part of the path."""
    with pytest.raises(SchemaError, match=r'is no field path of .*chunks__embedding'):
        django_table(app().Folder, [Column('id')], vector_search=VectorSearch('leaves__nosuch', 3))


@pytest.mark.parametrize('name', ['dtb_test_dj_a_leaf', 'dtb_test_dj_z_leaf'])
def test_a_vector_field_of_a_parents_table_is_refused_whatever_the_tables_are_named(
    django_configured: None, monkeypatch: pytest.MonkeyPatch, name: str
):
    """PRD-D26: child vectors are read from one table, so a vector field the related model inherits from a model of
    another table is refused. Breaks when it is taken for a pair of tables, which leaves the request to the database's
    error for a column the table lacks."""
    monkeypatch.setattr(app().InheritedLeaf._meta, 'db_table', name)
    with pytest.raises(SchemaError, match='LeafBase'):
        nearest_leaf('inherited_leaves__embedding')


@pytest.mark.parametrize('path', ['up__up__leaves', 'leaves__folder', 'leaves__embedding__x'])
def test_a_vector_path_that_ends_before_or_past_a_vector_field_is_refused(django_configured: None, path: str):
    """PRD-D26: a path that ends at a relation, two hops away or one, or goes on past the vector field raises
    `SchemaError`. Breaks when its last part is dropped or a foreign key is read as a vector, which leaves the request to
    the database, and when the message is built from a part the path does not have (an `IndexError`)."""
    with pytest.raises(SchemaError, match='vector_search'):
        nearest_leaf(path)


def test_a_zero_query_vector_is_refused_under_a_distance_read_from_a_setting(django_configured: None):
    """PRD-F49: under `cosine` a vector of zeros has no distance to anything, so it raises `ValueError` before any
    statement, on every database, also where the distance's name comes from a setting or a file and not from the app's
    code. Breaks when the name is compared by identity, so that the database answers with NaN distances."""
    item = app().VecItem
    table = django_table(item, [Column('id')], vector_search=VectorSearch('v', 3, distance=json.loads('"cosine"')))
    with pytest.raises(ValueError, match='zero vector'):
        table.fetch_sync(request('id'), item.objects.all(), query_vector=[0, 0, 0])


@pytest.fixture
def unreachable(django_configured: None, monkeypatch: pytest.MonkeyPatch) -> str:
    """The alias `UNREACHABLE` where psycopg 3 is the only PostgreSQL driver installed, as Django recommends, and the app
    imported a submodule of it first (`import psycopg.rows`): Python then names the module by a text cut from the
    submodule's name, equal to `'psycopg'` and not the same object."""
    psycopg = pytest.importorskip(
        'psycopg', reason='psycopg 3, which only the environments with the containers group have'
    )
    monkeypatch.setattr(psycopg, '__name__', 'psycopg.rows'.rpartition('.')[0])
    monkeypatch.setitem(sys.modules, 'psycopg2', None)  # an import of it fails
    return UNREACHABLE


def test_django_on_psycopg_3_needs_no_other_driver(unreachable: str):
    """SPEC-J1.9: a request on a PostgreSQL alias, whose server is not there, fails with Django's `OperationalError`: all
    that comes before the connection has run. Breaks when the engine is made for psycopg2, which CI has installed and
    an app on psycopg 3 has not: each of its requests fails with a `ModuleNotFoundError`."""
    from django.db import OperationalError

    with pytest.raises(OperationalError):
        books_table().fetch_sync(every(*NAMES), app().Book.objects.using(unreachable).all())


def test_a_nearest_childs_filter_is_read_on_the_querysets_database_and_not_by_the_declarations_check(unreachable: str):
    """PRD-D26, #682: an expression in `nearest_child_filter` that Django writes otherwise for each database (its
    `as_sql` is given the connection) is written for the QuerySet's, here a PostgreSQL alias beside a default database of
    any kind; `check_vector_search_sync` does not read it, as it looks the chunks' own table up. Breaks when the chunks
    are read on the default alias, whose SQL the QuerySet's database may refuse, when a table asks a server how to write
    the filter while it is built, when a request leaves the filter out,
    and when the check is given the filtered chunks, a select whose vector column and index it cannot look up."""
    from django.db import OperationalError
    from django.db.models import BooleanField
    from django.db.models import Func
    from django.db.models import Q

    written: list[str] = []

    class Written(Func):
        def as_sql(self, compiler: Any, connection: Any, **_: Any) -> tuple[str, list[Any]]:
            written.append(connection.alias)
            asked = {'postgresql': 'pg_version', 'mysql': 'mysql_version'}.get(connection.vendor)
            assert asked is None or getattr(connection, asked)
            return '1 = 1', []

    document = app().VecDocument
    with no_server():
        table = django_table(
            document,
            [Column('id')],
            vector_search=VectorSearch('chunks__meaning', 3),
            nearest_child_filter=Q(Written(output_field=BooleanField())),
        )
    rows = document.objects.using(unreachable).all()
    written.clear()  # the table was built on the default alias
    with pytest.raises(OperationalError):
        table.check_vector_search_sync(rows)
    assert written == []
    with pytest.raises(OperationalError):
        table.fetch_sync(request('id'), rows, query_vector=[1, 0, 0])
    assert set(written) == {unreachable}


def listed(row: dict[str, Any]) -> dict[str, Any]:
    """A `RowHooks` shape that answers the fields it is given, in their order."""
    return {'fields': list(row)}


@pytest.mark.parametrize(
    ('hooks', 'expected'),
    [
        pytest.param(
            None,
            [
                [('id', 1), ('label', 'item 1'), ('team', 'red'), ('distance', None), ('chunk_text', None),
                 ('chunk_id', None)],
                [('id', 2), ('label', 'item 2'), ('team', 'blue'), ('distance', None), ('chunk_text', None),
                 ('chunk_id', None)],
            ],
            id='each field None, the distance first',
        ),
        pytest.param(
            RowHooks(shape=listed),
            [[('fields', ['id', 'label', 'team', 'distance', 'chunk_text', 'chunk_id'])]] * 2,
            id='a shape hook sees them',
        ),
    ],
)  # fmt: skip
def test_a_plain_request_carries_the_nearest_chunks_columns_as_none_on_every_row(
    vec_rows: None, hooks: RowHooks | None, expected: list[list[tuple[str, Any]]]
):
    """#682, PRD-D26: `DjangoTable` over `VecDocument` with `chunks__meaning`, `distance_column`,
    `nearest_child_columns` (the chunk's `body` and primary key) and `nearest_child_filter=Q(hidden=False)` answers a
    request without a query vector, on every leg's database, with each row carrying the distance and then each chunk
    column, None, though every document has a visible chunk; a `RowHooks` shape is given the row with them. Catches
    the columns left out where no query vector is given (the rows' shape changing with the request, unlike SQLTable's),
    a chunk's text read without a query vector, and the fields added after the app's shape ran, which it never sees."""
    from django.db.models import Q

    document = app().VecDocument
    keywords: dict[str, Any] = {
        'nearest_child_columns': [Column('chunk_text', field='chunks__body'), Column('chunk_id', field='chunks__id')],
        'nearest_child_filter': Q(hidden=False),
    }
    table = django_table(
        document,
        [Column('id'), Column('label'), Column('team')],
        vector_search=VectorSearch('chunks__meaning', 3, distance_column='distance'),
        row_hooks=hooks,
        **keywords,
    )
    answer = table.fetch_sync(request('id', 'label', 'team'), document.objects.all())
    assert [list(row.items()) for row in answer.data] == expected


# -- a query text over the texts of a many-valued relation (PRD-F50, #678) --------------------------------------------
# `child_text` names a reverse foreign key or a many-to-many of the model; the full-text ranking's pair is then over the
# related model's own fields, and a row scores as its best-matching related row. These run on every leg with a ranking
# every Django backend runs (`StrIndex`); tests/test_sql_vector.py holds PostgreSQL's tsvector, the fusion with a query
# vector and the usage guide's recipe.


def words_in(field: str) -> Callable[[str], tuple[Any, Any]]:
    """`by_title` over ``field`` of the model the pair is read on: a row matches where the field holds the text, and
    scores the higher the nearer the field's start the text is."""

    def pair(text: str) -> tuple[Any, Any]:
        from django.db.models import Q
        from django.db.models import Value
        from django.db.models.functions import StrIndex

        return Q(**{f'{field}__contains': text}), StrIndex(field, Value(text)) * Value(-1)

    return pair


#: The documents (key, label, team, active) the child texts rank
CHILD_DOCUMENTS = [
    (key, f'item {key}', team, None) for key, team in enumerate(('red', 'blue', 'red', 'red', 'blue', 'red'), 1)
]
#: Their chunks (key, document, body, hidden). For `kiwi` a chunk scores minus the text's place in its body: document 1
#: by its second chunk (at 5; its first matches nothing), 2 by its first of two matches (at 1, the other at 3), 3 by its
#: second, of the higher key (at 3, its first at 7), 4 by its only one (at 3, tied with 3's best, of a lower key than
#: it); 5 has none, and 6 matches only by its hidden chunk (at 1)
CHILD_CHUNKS = [
    (11, 1, 'a fig', False),
    (12, 1, 'xxxxkiwi', False),
    (21, 2, 'kiwi', False),
    (22, 2, 'xxkiwi', False),
    (31, 3, 'xxxxxxkiwi', False),
    (39, 3, 'xxkiwi', False),
    (33, 4, 'xxkiwi', False),
    (61, 6, 'a plum', False),
    (62, 6, 'kiwi', True),
]


@pytest.fixture
def child_rows(django_configured: None) -> Iterator[None]:
    """`CHILD_DOCUMENTS` and `CHILD_CHUNKS` in `VEC_TABLES` (`vec_tables`)."""
    with vec_tables(CHILD_DOCUMENTS, CHILD_CHUNKS):
        yield


def by_chunk_text(relation: str, **keywords: Any) -> Any:
    """DjangoTable over `VecDocument`, its columns `id`, `label` and `team`, ranking a query text by `words_in('body')`
    over the rows of ``relation`` (`child_text`) with `top_k` 10, and ``keywords``."""
    return django_table(
        app().VecDocument,
        [Column('id'), Column('label'), Column('team')],
        full_text_search=words_search(words_in('body'), 10),
        **by_child_text(relation),
        **keywords,
    )


@pytest.mark.parametrize(
    ('relation', 'kept', 'expected', 'total'),
    [
        pytest.param('visible_chunks', {}, [2, 3, 4, 1], 6, id='through a soft-delete manager'),
        pytest.param('chunks', {}, [2, 6, 3, 4, 1], 6, id='through a manager that hides nothing'),
        pytest.param('visible_chunks', {'team': 'red'}, [3, 4, 1], 4, id="under the QuerySet's filter"),
    ],
)
async def test_a_query_text_over_child_texts_ranks_each_row_once_by_its_best_child(
    child_rows: None, relation: str, kept: dict[str, str], expected: list[int], total: int
):
    """PRD-F50, #678: `DjangoTable(VecDocument, ..., full_text_search=FullTextSearch(pair, top_k=10),
    child_text=relation)`, its pair over the chunk's own `body`, answers `kiwi` without a query vector through
    `fetch_sync` and `fetch` with the documents that have a matching chunk among those the QuerySet selects, each once,
    scored by its best chunk, best first, a tie by the document's key (`CHILD_CHUNKS`): 2, 3, 4, 1 through
    `visible_chunks`, whose model's default manager hides the hidden chunks, so document 6 does not match; 2, 6, 3, 4, 1
    through `chunks`, whose manager hides nothing; 3, 4, 1 under the QuerySet's `team='red'`; `recordsTotal` the
    QuerySet's documents and `recordsFiltered` those kept. Catches a document scored by its worst chunk or its first
    (2, 4, 1, 3), by the sum of its chunks (4, 2, 1, 3), a tie broken by the chunk's key (2, 4, 3, 1), a document repeated
    per matching chunk (2 twice), the chunks read past their model's default manager (6 second through
    `visible_chunks`), a document without a matching chunk kept (5), the QuerySet's filter left out of the text half
    (2 under `red`), and the counts taken in chunks."""
    from asgiref.sync import sync_to_async
    from django.db import connections

    params = request('id', 'label', 'team')
    rows = app().VecDocument.objects.filter(**kept)
    try:  # Django keeps a connection per thread: the one sync_to_async's thread opens is closed at the end
        table = await sync_to_async(lambda: by_chunk_text(relation))()
        synced = await sync_to_async(lambda: table.fetch_sync(params, rows, query_text='kiwi'))()
        fetched = await table.fetch(params, rows, query_text='kiwi')
    finally:
        await sync_to_async(connections.close_all)()
    for response in (synced, fetched):
        assert response.error is None, response.error
        assert ([row['id'] for row in response.data], response.recordsTotal, response.recordsFiltered) == (
            expected,
            total,
            len(expected),
        )


@pytest.mark.parametrize(
    ('alias', 'expected', 'total'),
    [
        pytest.param('default', ['Plain', 'Zoë again'], 6, id="the default database's"),
        pytest.param(IN_MEMORY[1], ['Other one'], 2, id="another alias's"),
    ],
)
def test_a_many_to_many_child_text_ranks_each_row_once_by_its_best_related_row_on_the_querysets_database(
    books: None, alias: str, expected: list[str], total: int
):
    """PRD-F50, #678: `child_text='tags'`, a many-to-many, with the pair over `Tag`'s own `name`, answers `t` with
    the books that have a matching tag, each once by its best, on the QuerySet's database: on `default`, Plain (its tags
    t1 and t2, both at 1) before Zoë again (`xt`, at 2), and not 50% off (`fig`); on `memory_two`, an in-memory SQLite
    database of its own on every leg, its book Other one (`xt`) alone. Catches a many-to-many refused, a book repeated
    per matching tag (Plain twice), and, on the PostgreSQL leg, the tags' statement compiled for the `default`
    database instead of the QuerySet's (PostgreSQL's SQL, whose `::` SQLite refuses); where `default` is SQLite or
    MySQL the same SQL runs on SQLite, so it cannot tell them apart."""
    models = app()
    if alias == 'default':
        models.Book.objects.get(title='Zoë again').tags.add(models.Tag.objects.create(name='xt'))
        models.Book.objects.get(title='50% off').tags.add(models.Tag.objects.create(name='fig'))
    else:
        recreate_tables(alias)
        other = models.Book.objects.using(alias).create(title='Other one')
        other.tags.add(models.Tag.objects.using(alias).create(name='xt'))
        models.Book.objects.using(alias).create(title='Other two')
    table = django_table(
        models.Book,
        [Column('title'), Column('id')],
        full_text_search=words_search(words_in('name'), 10),
        **by_child_text('tags'),
    )
    answer = table.fetch_sync(request('title', 'id'), models.Book.objects.using(alias).all(), query_text='t')
    assert answer.error is None, answer.error
    assert (answered(answer), answer.recordsTotal, answer.recordsFiltered) == (expected, total, len(expected))


#: Django's ORDER BY of `VecChunk`'s `Meta.ordering`, `document__label` first, in any database's quotes: its parent's
#: label, across the join Django adds for it (`-id` after it is the column's place, where the select holds it)
CHUNK_ORDER = re.compile(r'ORDER BY [`"]dtb_test_vec_items[`"]\.[`"]label[`"] ASC')


def test_the_child_texts_carry_no_order_of_the_related_models_meta(child_rows: None):
    """#678, PRD-F50: `VecChunk` declares `Meta.ordering` across its foreign key (asserted first: Django's SQL of its
    rows holds it); `child_text='chunks'` answers `kiwi` (2, 6, 3, 4, 1) with statements that read the chunk table and
    hold none of that order. Catches the related model's default order carried into the chunks' select: PostgreSQL
    does not flatten a subquery that sorts, so each request sorts the chunk table joined to its documents (the rows stay
    right, so only the statements tell)."""
    from django.db import connections

    models = app()
    held = CHUNK_ORDER.search(str(models.VecChunk.objects.values('id').query))
    assert held is not None, "VecChunk's Meta.ordering is no longer in Django's SQL of its rows"
    table = by_chunk_text('chunks')
    sent: list[str] = []

    def record(execute: Callable[..., Any], sql: str, *args: Any) -> Any:
        sent.append(sql)
        return execute(sql, *args)

    with connections['default'].execute_wrapper(record):
        answer = table.fetch_sync(request('id', 'label', 'team'), models.VecDocument.objects.all(), query_text='kiwi')
    assert answer.error is None, answer.error
    assert [row['id'] for row in answer.data] == [2, 6, 3, 4, 1]
    assert any('dtb_test_vec_chunks' in statement for statement in sent), sent
    assert [statement for statement in sent if CHUNK_ORDER.search(statement)] == []


def max_of(field: str) -> Callable[[str], tuple[Any, Any]]:
    """`words_in(field)` whose score is the related rows' own aggregate (`Max`), which the table computes itself."""

    def pair(text: str) -> tuple[Any, Any]:
        from django.db.models import Max
        from django.db.models import Q
        from django.db.models import Value
        from django.db.models.functions import StrIndex

        return Q(**{f'{field}__contains': text}), Max(StrIndex(field, Value(text)))

    return pair


#: A child text the table cannot rank by, refused when it is built: the model and `child_text`, the pair (None for no
#: `full_text_search`), the error and what its message names: the keyword and, for a relation, the name declared
CHILD_TEXT_REFUSALS = [
    pytest.param(('Book', 'author'), words_in('name'), SchemaError, ('child_text', 'author'), id='a forward foreign key'),
    pytest.param(('Book', 'title'), words_in('title'), SchemaError, ('child_text', 'title'), id='a field'),
    pytest.param(('Book', 'nope'), words_in('title'), SchemaError, ('child_text', 'nope'), id='no field of the model'),
    pytest.param(('Author', 'profile'), words_in('city'), SchemaError, ('child_text', 'profile'), id='a reverse one-to-one'),
    pytest.param(('Book', 'notes'), words_in('text'), SchemaError, ('child_text', 'notes'), id='a GenericRelation'),
    pytest.param(('Book', 'tags__book'), words_in('title'), SchemaError, ('child_text', 'tags__book', 'several hops'), id='two hops'),
    pytest.param(('Book', 'tags'), max_of('name'), SchemaError, ('full_text_search',), id='an aggregate in the pair'),
    pytest.param(
        ('Book', 'tags'), words_in('title'), SchemaError, ('child_text', 'tags'), id="a pair over the row's own field"
    ),
    pytest.param(('Book', 'tags'), None, TypeError, ('full_text_search',), id='no full_text_search'),
]  # fmt: skip


@pytest.mark.parametrize(('declared', 'query', 'error', 'named'), CHILD_TEXT_REFUSALS)
def test_a_child_text_the_table_cannot_rank_by_raises_when_it_is_built(
    django_configured: None,
    declared: tuple[str, str],
    query: Callable[[str], tuple[Any, Any]] | None,
    error: type[Exception],
    named: tuple[str, ...],
):
    """#678, PRD-F50, as PRD-D26 refuses child vectors of another shape: `child_text` that names no many-valued
    relation of the model (a forward foreign key, a field, an unknown name, a reverse one-to-one, which holds one row),
    a GenericRelation (whose join would leave out its content type), a path of two hops, or a pair whose score is an
    aggregate of its own (the table takes each row's best itself) raises `SchemaError` when the table is built, naming
    `child_text` and the name declared (the pair's: `full_text_search`); `child_text` without `full_text_search`
    raises `TypeError` naming it, which Python's own "unexpected keyword argument 'child_text'" does not. Catches each
    left to the first request with a text, answered as no child text, or raised without its fix. The shapes taken, a
    reverse foreign key and a many-to-many, are answered above."""
    model, relation = declared
    keywords: dict[str, Any] = {} if query is None else {'full_text_search': FullTextSearch(query)}
    try:
        django_table(getattr(app(), model), [Column('id')], **by_child_text(relation), **keywords)
    except Exception as found:  # the outcome, asserted below
        refusal: Exception | None = found
    else:
        refusal = None
    assert type(refusal) is error, repr(refusal)
    assert [name for name in named if name not in str(refusal)] == [], refusal


@pytest.mark.parametrize(
    ('keywords', 'error', 'named'),
    [
        pytest.param({'child_text': ['chunks']}, TypeError, ('child_text', 'str'), id='a child_text that is no str'),
        pytest.param(
            {'child_text': 'chunks', 'unique_key': 'label'},
            SchemaError,
            ('unique_key', 'child_text'),
            id='a unique_key other than the primary key',
        ),
        *(
            pytest.param(
                {'child_text': 'chunks', 'unique_key': key}, SchemaError, ('unique_key',), id=f'a unique_key of {held}'
            )
            for held, key in {
                'the primary key and another column': ['id', 'label'],
                'another column and the primary key': ['label', 'id'],
                'no declared column': 'nope',
                'no name': [],
            }.items()
        ),
    ],
)
def test_a_child_text_beside_a_mistake_of_its_own_raises_when_built(
    django_configured: None, keywords: dict[str, Any], error: type[Exception], named: tuple[str, ...]
):
    """#678, PRD-F50: `child_text` that is no `str` raises `TypeError`, and one beside a `unique_key` other than the
    primary key `SchemaError`, as PRD-D26 refuses that key beside child vectors, each naming both when the table is
    built. Catches a list taken for a name (Django's own error at the first request), and the related rows joined to
    the rows on the unique key, whose values their relation does not hold (rows ranked by other rows' texts)."""
    with pytest.raises(error) as caught:
        django_table(
            app().VecDocument,
            [Column('id'), Column('label')],
            full_text_search=words_search(words_in('body')),
            **keywords,
        )
    assert [name for name in named if name not in str(caught.value)] == [], caught.value


@pytest.mark.parametrize('length', [1, 3])
def test_a_full_text_query_that_returns_no_pair_is_refused_when_built(django_configured: None, length: int):
    """PRD-F50: the query returns the match condition and the score, so a tuple of one or of three raises `TypeError`
    naming `full_text_search`. Breaks when the third is dropped without a word, or the missing one is an `IndexError`."""
    returned = (*by_title('a'), 1)[:length]
    with pytest.raises(TypeError, match='full_text_search'):
        django_table(app().Book, [Column('id')], full_text_search=words_search(lambda _: returned))


@pytest.mark.parametrize('relation', ['chunks', 'proxy_notes'])
@pytest.mark.parametrize('model', ['VecNumbered', 'VecNumberedSub'])
@pytest.mark.parametrize(
    'keywords',
    [
        pytest.param(
            lambda name: {'full_text_search': words_search(words_in('body'), 10), **by_child_text(name)},
            id='child_text',
        ),
        pytest.param(lambda name: {'vector_search': VectorSearch(f'{name}__body', 3)}, id='vector_search'),
    ],
)
def test_child_rows_that_name_a_parent_whose_key_the_model_does_not_share_are_refused_when_built(
    django_configured: None, relation: str, model: str, keywords: Callable[[str], dict[str, Any]]
):
    """PRD-D26, PRD-F50: a multi-table subclass inherits its parent's relations, and one that declares a primary key of its
    own beside the pointer to its parent (`VecNumbered`, and `VecNumberedSub`, which is keyed as it is) has other key
    values than the parent's row, which the chunks' foreign key holds. The rows are joined to their chunks on the primary
    key, so the relation is refused as a foreign key to another column is, naming it. Breaks when the relation is taken
    because the foreign key points at a parent's primary key: with the subclass's keys 2 and 1 over the parent's 1 and 2,
    `kiwi` in the chunk of the row 2 answered the row 1; or because it names a proxy of the parent (`proxy_notes`). The
    message says which model to declare the table over."""
    with pytest.raises(SchemaError, match=f'{relation}.*declare the table over VecItem'):
        django_table(getattr(app(), model), [Column('number')], **keywords(relation))


#: A query text no message may show (PRD-F50)
UNSAID = 'kiwi-unsaid-678'


def test_a_query_that_takes_the_text_for_a_fields_name_raises_without_it(books: None):
    """PRD-F50: Django's own message would show the user's text and every field of the model."""
    from django.core.exceptions import FieldError

    def query(text: str) -> tuple[Any, Any]:
        return orm().Q(title=orm().F('title' if text != UNSAID else text)), orm().F('id')

    table = django_table(app().Book, [Column('id')], full_text_search=words_search(query))
    with pytest.raises(FieldError, match='names a field that Book does not have') as refused:
        table.fetch_sync(every('id'), app().Book.objects.all(), query_text=UNSAID)
    assert refused.value.__suppress_context__
    assert 'price' not in str(refused.value)
    assert UNSAID not in str(refused.value)


@pytest.mark.parametrize(
    ('relation', 'refused'),
    [
        pytest.param('tags', max_of('name'), id='an aggregate beside child_text'),
        pytest.param(None, words_in('tags__name'), id='across a many-valued relation without child_text'),
    ],
)
def test_a_pair_the_table_refuses_on_a_request_raises_without_the_query_text(
    books: None, relation: str | None, refused: Callable[[str], tuple[Any, Any]]
):
    """PRD-F50, #678: an app's query that returns a pair the table takes when it is built and, on a request, one it
    refuses (an aggregate beside `child_text='tags'`; a pair across the tags without it) raises `SchemaError` on that
    request, and its message holds no part of the query text, which is the user's. Catches the refused expression
    quoted in the message (its `Value` holds the text, as an annotation's refusal quotes its expressions), and a
    refusal made only when the table is built, which leaves the request to the database's own error."""
    calls: list[str] = []
    taken = words_in('name' if relation else 'title')

    def query(text: str) -> tuple[Any, Any]:
        calls.append(text)
        return taken(text) if len(calls) == 1 else refused(text)

    child: dict[str, Any] = {} if relation is None else by_child_text(relation)
    table = django_table(app().Book, [Column('id')], full_text_search=FullTextSearch(query), **child)
    try:
        table.fetch_sync(request('id'), app().Book.objects.all(), query_text=UNSAID)
    except Exception as found:  # the outcome, asserted below
        refusal: Exception | None = found
    else:
        refusal = None
    assert isinstance(refusal, SchemaError), repr(refusal)
    assert 'unsaid' not in str(refusal), refusal


class AsyncStore:
    """A total store whose methods are coroutines (an `AsyncTotalStore`), as one over an async cache client is."""

    async def get(self, key: str, /) -> int | None:
        return None

    async def put(self, key: str, total: int, /) -> None:
        return None


@pytest.mark.parametrize(
    'store',
    [
        pytest.param(AsyncStore(), id='both methods'),
        pytest.param(SimpleNamespace(get=AsyncStore().get, put=Store().put), id='get alone'),
        pytest.param(SimpleNamespace(get=Store().get, put=AsyncStore().put), id='put alone'),
    ],
)
def test_an_async_total_store_is_refused_when_the_table_is_built(django_configured: None, store: Any):
    """SPEC-J1.5: DjangoTable's ``fetch`` runs ``fetch_sync`` in a thread, which cannot await a store. Breaks when such a store is
    taken, so that every request fails at its first total instead of the table at start-up, with a message that does
    not say why ``fetch`` does not help."""
    with pytest.raises(TypeError, match=r'(?s)(?=.*fetch_sync).*thread'):
        django_table(app().Book, [Column('id')], total_cache=store)


@pytest.fixture
def other_books(books: None) -> None:
    """The database of the alias `other`, created on PostgreSQL when it is missing, with the app's tables and two
    books of its own."""
    from django.db import connection

    if DJANGO_ON_POSTGRESQL:
        with connection.cursor() as cursor:
            cursor.execute('SELECT 1 FROM pg_database WHERE datname = %s', [DJANGO_OTHER_DATABASE])
            if cursor.fetchone() is None:
                cursor.execute(f'CREATE DATABASE {DJANGO_OTHER_DATABASE}')
    elif DJANGO_ON_MYSQL:
        with connection.cursor() as cursor:
            cursor.execute(f'CREATE DATABASE IF NOT EXISTS {DJANGO_OTHER_DATABASE}')
    recreate_tables('other')
    for title in ('Other one', 'Other two'):
        app().Book.objects.using('other').create(title=title)


def test_an_alias_whose_database_changes_is_answered_and_cached_as_the_database_it_names(other_books: None):
    """SPEC-J1.8: An app that points an alias at another database while it runs (a database per tenant) changes its settings
    between two fetches. Breaks when the table keeps the engine of the alias's first settings, whose cache keys then
    answer the new database's total from the old one's."""
    from django.db import connections

    book = app().Book
    table = django_table(book, [Column('id')], total_cache=TotalCache(ttl=60))
    assert table.fetch_sync(every('id'), book.objects.using('other').all(), cache_namespace='app').recordsTotal == 2
    settings = connections['other'].settings_dict
    named = settings['NAME']
    connections['other'].close()
    settings['NAME'] = connections['default'].settings_dict['NAME']
    try:
        answer = table.fetch_sync(every('id'), book.objects.using('other').all(), cache_namespace='app')
    finally:
        connections['other'].close()
        settings['NAME'] = named
    assert answer.recordsTotal == book.objects.count()


@pytest.mark.parametrize(
    ('name', 'options', 'shared'),
    [
        ('books', {}, True),
        ('books', {'timeout': 9}, True),
        (
            'books',
            dict.fromkeys(
                (
                    'transaction_mode',
                    'isolation_level',
                    'charset',
                    'collation',
                    'sql_mode',
                    'use_unicode',
                    'sslmode',
                    'ssl_mode',
                    'connect_timeout',
                    'client_encoding',
                    'application_name',
                    'server_side_binding',
                    'pool',
                    'service',
                    'passfile',
                    'assume_role',
                ),
                False,
            ),
            True,
        ),
        ('books', {'init_command': "SET @pin = 'hunter2'"}, False),
        (':memory:', {}, False),
        ('file:books?mode=memory&cache=shared', {}, False),
    ],
)
def test_the_settings_of_an_alias_stand_in_a_shared_key_only_where_they_are_plain(
    books: None, monkeypatch: pytest.MonkeyPatch, name: str, options: dict[str, Any], shared: bool
):
    """PRD-C15: catches a digest of a secret in a key that a store shares, by which a guess at it can be tried: two
    processes then make one key of it. Or two databases in memory taken for one. Those with plain settings share."""
    from django.db import connections

    from datatables_backend._django import connection

    store, book = Store(), app().Book
    table = django_table(book, [Column('id')], total_cache=store)
    searched = every('id', column_search={'id': {'value': '1'}})
    monkeypatch.setitem(connections['default'].settings_dict, 'OPTIONS', options)
    monkeypatch.setitem(connections['default'].settings_dict, 'NAME', name)  # the open connection stays
    for process in ('one', 'two'):
        monkeypatch.setattr(connection, '_ENGINES', {})
        monkeypatch.setattr(connection, '_PROCESS', process, raising=False)
        table.fetch_sync(searched, book.objects.all(), cache_namespace='books')
    assert store.puts == (1 if shared else 2)


def test_two_aliases_under_one_namespace_share_no_total(other_books: None):
    """PRD-C15: an app with a database for each tenant, chosen by a router or `using()`, that names one `cache_namespace`.
    Catches one tenant's total shown to the next."""
    book = app().Book
    table = django_table(book, [Column('id')], total_cache=TotalCache(ttl=60))
    searched = every('id', column_search={'id': {'value': '1'}})
    totals = [
        table.fetch_sync(searched, book.objects.using(alias).all(), cache_namespace='books').recordsTotal
        for alias in ('default', 'other')
    ]
    assert totals == [book.objects.count(), 2]
    assert totals[0] != 2


def test_the_log_of_an_unused_cache_names_the_models_table(books: None, caplog: pytest.LogCaptureFixture):
    """PRD-C15: catches one name for every model, so that only the first of an app's tables is ever told of."""
    book = app().Book
    table = django_table(book, [Column('id')], total_cache=TotalCache(ttl=60))
    where = ['of_nobody_known(1) = 1']
    with pytest.raises(Exception, match='of_nobody_known'):  # the database has no such function: told before it runs
        table.fetch_sync(every('id'), book.objects.extra(where=where), cache_namespace='app')  # noqa: S610  # the app's own SQL
    assert [each.__dict__['table'] for each in caplog.records if 'asked' in each.__dict__] == [book._meta.db_table]


def test_shared_caches_keep_the_totals_and_lists_of_two_databases_apart(other_books: None):
    """SPEC-J1.8: One table, its `TotalCache` and its `OptionsCache` serve the QuerySets of two database aliases whose tables
    hold other rows. Breaks when the caches' keys do not tell the databases apart (the statements are the same), so
    that one database's total and option list answer for the other; or when the caches no longer keep anything
    (a book written later is in neither until they expire)."""
    book = app().Book
    table = django_table(
        book,
        [Column('id'), Column('title', options=True)],
        total_cache=TotalCache(ttl=60),
        options_cache=OptionsCache(ttl=60),
    )
    params = every('id', 'title', searchPanes_options={'cascade': False, 'viewCount': True, 'viewTotal': False})

    def total_and_titles(alias: str) -> tuple[int, list[str]]:
        answer = table.fetch_sync(params, book.objects.using(alias).all(), cache_namespace='app')
        assert answer.searchPanes is not None, answer.error
        return answer.recordsTotal, sorted(str(entry.value) for entry in answer.searchPanes.options['title'])

    held: dict[str, list[str]] = {}
    for alias in ('default', 'other'):
        held[alias] = sorted(book.objects.using(alias).values_list('title', flat=True))
        assert total_and_titles(alias) == (len(held[alias]), held[alias]), alias
        book.objects.using(alias).create(title='written after the fetch')
    for alias in ('default', 'other'):  # each from the caches, as their TTL allows
        assert total_and_titles(alias) == (len(held[alias]), held[alias]), alias


@pytest.mark.parametrize(
    ('name', 'value'),
    [
        ('ENGINE', 'app.backends.sqlite3'),
        ('NAME', 'another'),
        ('USER', 'tenant'),
        ('HOST', 'db2.example'),
        ('PORT', '5433'),
        ('OPTIONS', {'timeout': 9}),
    ],
)
def test_each_setting_that_tells_which_rows_an_alias_reads_keeps_its_cached_total_apart(
    books: None, name: str, value: object
):
    """SPEC-J1.8: an app that points an alias at another server, port, user, database, backend or search path (`OPTIONS`)
    while it runs reads other rows by it, so a total cached before is no longer the alias's. Once the app points it back, the alias finds its
    own total again. One in-memory database stands behind the alias throughout and gains a book before each request, so
    a total cached under the other settings shows. Breaks when a setting is left out of what an alias's engine is
    known by, or when an engine is kept because the new settings only sort after the old ones."""
    from django.db import connections

    alias, book = IN_MEMORY[0], app().Book
    recreate_tables(alias)
    table = django_table(book, [Column('id')], total_cache=TotalCache(ttl=60))

    def total() -> int:
        book.objects.using(alias).create(title='one more')
        return table.fetch_sync(every('id'), book.objects.using(alias).all(), cache_namespace='app').recordsTotal

    settings = connections[alias].settings_dict
    held = settings[name]
    totals = [total(), total()]  # the second from the cache
    settings[name] = value
    try:
        totals.append(total())
    finally:
        settings[name] = held
    assert [*totals, total()] == [1, 1, 3, 1]


async def test_a_cache_namespace_names_whose_totals_a_request_shares(books: None):
    """SPEC-J1.8, PRD-C15: `fetch_sync` and `fetch` under one `cache_namespace` share a cached total, and under another
    each counts its own. Breaks when DjangoTable drops the namespace on the way to the SQL backend, so that two databases
    an app names apart answer for each other."""
    from asgiref.sync import sync_to_async
    from django.db import connections

    book = app().Book
    totals = []
    try:  # Django keeps a connection per thread: the one sync_to_async's thread opens is closed at the end
        table = await sync_to_async(lambda: django_table(book, [Column('id')], total_cache=TotalCache(ttl=60)))()
        for namespace in ('one', 'two'):
            answers = [
                await sync_to_async(table.fetch_sync)(every('id'), book.objects.all(), cache_namespace=namespace)
            ]
            await sync_to_async(book.objects.create)(title=f'written after {namespace}')
            answers.append(await table.fetch(every('id'), book.objects.all(), cache_namespace=namespace))
            totals.append([answer.recordsTotal for answer in answers])
        fetched = await table.fetch(every('id'), book.objects.all(), cache_namespace='three')
    finally:
        await sync_to_async(connections.close_all)()
    assert (totals, fetched.recordsTotal) == ([[6, 6], [7, 7]], 8)


def test_two_aliases_of_equal_settings_keep_their_totals_apart(books: None):
    """SPEC-J1.8: two aliases of SQLite's `:memory:` have equal settings and two databases, one per connection, so a
    key of the settings alone would answer one's total from the other's under one `TotalCache`."""
    book = app().Book
    for alias, titles in zip(IN_MEMORY, (['one'], ['two', 'three', 'four']), strict=True):
        recreate_tables(alias)
        for title in titles:
            book.objects.using(alias).create(title=title)
    table = django_table(book, [Column('id')], total_cache=TotalCache(ttl=60))
    totals = [
        table.fetch_sync(every('id'), book.objects.using(alias).all(), cache_namespace='app').recordsTotal
        for alias in IN_MEMORY
    ]
    assert totals == [1, 3]


#: The columns and the request the psycopg2 test sends both ways: every type the books hold, a UUID among them, a
#: search that reaches the text of each searchable type, and an order
PSYCOPG2_COLUMNS = [*COLUMNS, Column('ref')]
PSYCOPG2_REQUEST: dict[str, Any] = {
    'draw': 1,
    'start': 0,
    'length': 10,
    'columns': [{'data': column.name, 'searchable': True, 'orderable': True} for column in PSYCOPG2_COLUMNS],
    'search': {'value': 'a'},
    'order': [{'column': 3, 'dir': 'desc'}],
}

#: Run by `test_django_on_psycopg2_answers_as_on_psycopg_3` in a process of its own, where psycopg cannot be imported,
#: so Django's PostgreSQL backend loads psycopg2: it prints the driver Django loaded, the answer to PSYCOPG2_REQUEST,
#: and inside `atomic()` whether a fetch sees the block's write and whether the write is gone after the block rolls
#: back
ON_PSYCOPG2 = """
import json
import os
import sys

sys.modules['psycopg'] = None  # an import of psycopg fails, as where only psycopg2 is installed

import warnings

from sqlalchemy.exc import SAWarning

warnings.simplefilter('error', SAWarning)  # a dialect SQLAlchemy cannot cache, say, fails the run

import django
from django.conf import settings

settings.configure(
    DATABASES={'default': json.loads(os.environ['DTB_DJANGO_DATABASE'])},
    INSTALLED_APPS=['django.contrib.contenttypes', 'tests.djangoapp'],
    DEFAULT_AUTO_FIELD='django.db.models.BigAutoField',
    USE_TZ=True,
)
django.setup()

from django.db import connection, transaction
from django.db.models.functions import Length

from datatables_backend import Column, parse_request
from datatables_backend import VectorSearch
from datatables_backend.django import DjangoTable
from tests.djangoapp.models import Book

print(connection.Database.__name__)
columns = [Column(name, field=field) for name, field in json.loads(os.environ['DTB_DJANGO_COLUMNS'])]
table = DjangoTable(Book, columns, annotations={'title_len': Length('title')})
params = parse_request(json.loads(os.environ['DTB_DJANGO_REQUEST']))
print(table.fetch_sync(params, Book.objects.all()).model_dump_json())
with transaction.atomic():
    Book.objects.create(title='written in the block')
    seen = table.fetch_sync(params, Book.objects.filter(title='written in the block')).recordsTotal
    transaction.set_rollback(True)
print(seen, Book.objects.filter(title='written in the block').count())
"""


@pytest.mark.skipif(not DJANGO_ON_POSTGRESQL, reason='psycopg2 is a PostgreSQL driver')
def test_django_on_psycopg2_answers_as_on_psycopg_3(books: None):
    """SPEC-J1.9: Django runs PostgreSQL on psycopg2 where psycopg 3 is not installed, as many projects older than
    Django 4.2 do. Breaks when such a Django is refused or fails (SQLAlchemy's psycopg2 dialect registers types on the
    connection it is given), answers otherwise than on psycopg 3 (a UUID read as text, a Decimal as a float), or
    leaves Django's transaction otherwise than it found it."""
    from django.db import connection

    settings = connection.settings_dict
    database = {key: settings[key] for key in ('ENGINE', 'NAME', 'USER', 'PASSWORD', 'HOST', 'PORT')}
    environment = {
        **os.environ,
        'DTB_DJANGO_DATABASE': json.dumps(database),
        'DTB_DJANGO_COLUMNS': json.dumps([[column.name, column.field] for column in PSYCOPG2_COLUMNS]),
        'DTB_DJANGO_REQUEST': json.dumps(PSYCOPG2_REQUEST),
    }
    root = Path(__file__).resolve().parent.parent
    ran = subprocess.run(  # noqa: S603  # the running interpreter, on the test's own script
        [sys.executable, '-c', ON_PSYCOPG2],
        cwd=root,
        env=environment,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    lines = ran.stdout.splitlines()
    assert lines[:1] == ['psycopg2'], ran.stderr  # the case is real: Django loaded psycopg2
    assert ran.returncode == 0, ran.stderr
    table = django_table(app().Book, PSYCOPG2_COLUMNS, annotations=annotations())
    on_psycopg_3 = table.fetch_sync(parse_request(PSYCOPG2_REQUEST), app().Book.objects.all())
    assert on_psycopg_3.recordsFiltered  # the case is real: the search finds rows
    assert lines[1:] == [on_psycopg_3.model_dump_json(), '1 0']


@pytest.mark.parametrize(
    ('rows', 'expected'),
    [
        pytest.param(  # the shelves joined: Plain counted 4
            lambda m: m.Book.objects.filter(shelves__name__startswith='s').distinct(),
            [('50% off', 0), ('Plain', 2)],
            id='another-relation',
        ),
        pytest.param(  # the tags joined: the count read only the tag the filter kept, 1
            lambda m: m.Book.objects.filter(tags__name='t1').distinct(), [('Plain', 2)], id='the-same-relation'
        ),
        pytest.param(  # the tags joined under the QuerySet's own count: Plain's is 2, and its filter drops it
            lambda m: m.Book.objects.annotate(own=m.Count('pk')).filter(own=1, title__in=['50% off', 'Plain']),
            [('50% off', 0), ('Plain', 2)],
            id='an-aggregate-of-its-own',
        ),
        pytest.param(  # each of the two shelves beside each tag: Plain counted 4
            lambda m: m.Book.objects.extra(tables=['dtb_test_dj_shelf']).filter(title='Plain').distinct(),
            [('Plain', 2)],
            id='a-table-of-its-own',
        ),
    ],
)
def test_an_aggregate_annotation_counts_over_the_rows_the_queryset_selects(
    relations: None, rows: Callable[[Any], Any], expected: list[tuple[str, int]]
):
    """SPEC-J1.10 (#523): the view filters across a many-valued relation and adds `.distinct()`, as Django's docs advise
    for such a filter; the table's `Count('tags')` was then computed on the joined rows: Plain, on two shelves, counted
    each tag twice, and under a filter on the tags counted only the matching one. The QuerySet selects the rows; the
    table's annotation is each row's own, as over `Book.objects.all()`, also where the QuerySet groups by an aggregate of
    its own or reads a table of its own (`extra()`)."""
    from django.db.models import Count

    book = app().Book
    counted = django_table(book, [Column('title'), Column('tag_count')], annotations={'tag_count': Count('tags')})
    answer = counted.fetch_sync(every('title', 'tag_count'), rows(orm()))
    assert [(row['title'], row['tag_count']) for row in answer.data] == expected
    assert (answer.recordsTotal, answer.recordsFiltered) == (len(expected), len(expected))


def test_an_aggregate_annotation_counts_on_the_querysets_own_database(books: None):
    """SPEC-J1.10: the QuerySet of another alias that filters across a many-valued relation is answered from that alias's
    rows. Breaks when the rows its keys select are read on the default database, which Django refuses (a subquery of
    another database)."""
    from django.db.models import Count

    alias, models = IN_MEMORY[1], app()
    recreate_tables(alias)
    plain = models.Book.objects.using(alias).create(title='Plain there')
    plain.tags.add(*(models.Tag.objects.using(alias).create(name=name) for name in ('t1', 't2', 't3')))
    columns = [Column('title'), Column('tag_count')]
    counted = django_table(models.Book, columns, annotations={'tag_count': Count('tags')})
    rows = models.Book.objects.using(alias).filter(tags__name='t1').distinct()
    answer = counted.fetch_sync(every('title', 'tag_count'), rows)
    assert answer.data == [{'title': 'Plain there', 'tag_count': 3}]


@pytest.mark.skipif(DJANGO_VENDOR != 'sqlite', reason="SQLite's in-memory aliases hold the database in another zone")
def test_rows_selected_by_key_are_read_in_the_zone_of_the_querysets_database(
    books: None, monkeypatch: pytest.MonkeyPatch
):
    """SPEC-J1.10: a database of another alias whose `TIME_ZONE` is not the default's, read by the QuerySet's keys.
    Breaks when the statement is written for the default database, which converts the stored times from its own zone
    and shows another day."""
    from django.db import connections
    from django.db.models import Count
    from django.db.models.functions import TruncDate

    alias, models = IN_MEMORY[0], app()
    monkeypatch.setitem(connections[alias].settings_dict, 'TIME_ZONE', 'America/Adak')
    for derived in ('timezone', 'timezone_name'):  # Django derives both from TIME_ZONE once
        monkeypatch.delitem(connections[alias].__dict__, derived, raising=False)
    try:
        recreate_tables(alias)
        there = models.Book.objects.using(alias)
        book = there.create(title='Plain there', stamped=datetime(2024, 3, 5, 8, 0, tzinfo=UTC))
        book.tags.add(models.Tag.objects.using(alias).create(name='t1'))
        shown = {'day': TruncDate('stamped'), 'tag_count': Count('tags')}
        table = django_table(models.Book, [Column('id'), Column('day'), Column('tag_count')], annotations=shown)
        answer = table.fetch_sync(every('id', 'day', 'tag_count'), there.filter(tags__name='t1').distinct())
        assert answer.data == [{'id': book.pk, 'day': date(2024, 3, 5), 'tag_count': 1}]
    finally:
        for derived in ('timezone', 'timezone_name'):
            connections[alias].__dict__.pop(derived, None)


@ON_POSTGRESQL_ONLY
def test_rows_selected_by_key_carry_no_default_order_of_the_model(books: None):
    """SPEC-J1.12 (#524): where the table selects the QuerySet's rows by key (a `DISTINCT ON` QuerySet), the model's
    `Meta.ordering` stays out of the rows' statement, as it does where the table reads the QuerySet itself: an ORDER BY
    there is a sort PostgreSQL cannot flatten into the table's own statements (#690's review). The rows are Django's.
    Catches the key path built from a fresh QuerySet that keeps the model's default order."""
    from django.db import connection

    seen: list[str] = []

    def wrapper(execute: Callable[..., Any], sql: str, params: Any, many: bool, context: Any) -> Any:
        seen.append(sql)
        return execute(sql, params, many, context)

    titled = app().TitledBook
    queryset = titled.objects.order_by('author', 'published').distinct('author')
    expected = sorted(queryset.values_list('pk', flat=True))
    with connection.execute_wrapper(wrapper):
        answer = django_table(titled, COLUMNS, annotations=annotations()).fetch_sync(every(*NAMES), queryset)
    assert sorted(answered(answer)) == expected
    assert seen
    assert [each for each in seen if '"title" DESC' in each] == [], seen


@pytest.mark.parametrize('where', ["title = ' :ab:'", r"title = '\:ab'", "title = ':ab'"])
def test_a_literal_with_a_colon_in_the_querysets_own_sql_finds_what_django_finds(books: None, where: str):
    """SPEC-J1.11 (#525): `extra()` holds SQL of the app's own. Its colons were escaped for SQLAlchemy's `text()`, which
    in ` :ab:` escaped `:a` alone and left a backslash in the literal, and which took the app's own backslash out of
    `\\:ab`: Django found the book and the table did not. A database that reads a backslash as an escape (MySQL) finds
    another title for the second, so the table is compared with Django."""
    book = app().Book
    for title in (' :ab:', '\\:ab', ':ab'):
        book.objects.create(title=title)
    queryset = book.objects.extra(where=[where])  # noqa: S610  # the app's own SQL is the case
    expected = sorted(queryset.values_list('title', flat=True))
    assert expected
    answer = django_table(book, [Column('title')]).fetch_sync(every('title'), queryset)
    assert sorted(answered(answer)) == expected


def _template(column: str) -> Any:
    from django.db.models import Func

    return Func(template=column)


def _last_first(column: str) -> Any:
    """An author's later book before the others, by a condition whose value is SQL text."""
    from django.db.models import Case
    from django.db.models import When

    later = f"CASE WHEN {column} > '2024-01-02' THEN dtb_test_dj_book.title ELSE '' END"
    return Case(When(orm().Q(title=orm().RawSQL(later, [])), then=0), default=1)  # the app's own SQL


@ON_POSTGRESQL_ONLY
@pytest.mark.parametrize('how', ['raw', 'template', 'extra', 'in a case'])
def test_distinct_on_keeps_the_rows_that_an_order_in_sql_text_picks(books: None, how: str):
    """PRD-J1: a view of each author's newest book, whose order is SQL text. Catches the QuerySet put into another, where
    Django renames its table and the text reads the outer one: another book of the author is then shown."""
    column, books_ = 'dtb_test_dj_book.published', app().Book.objects
    ordered = {
        'raw': lambda: books_.order_by('author', orm().RawSQL(column, []).desc()),
        'template': lambda: books_.order_by('author', _template(column).desc()),
        'extra': lambda: books_.extra(order_by=['author_id', f'-{column}']),
        'in a case': lambda: books_.order_by('author', _last_first(column)),
    }[how]()
    queryset = ordered.distinct('author')
    expected = sorted(queryset.values_list('pk', flat=True))
    assert expected != sorted(books_.order_by('author', 'published').distinct('author').values_list('pk', flat=True))
    assert sorted(answered(books_table().fetch_sync(every(*NAMES), queryset))) == expected


@ON_POSTGRESQL_ONLY
@pytest.mark.parametrize(('published', 'kept'), [('published', 'Zoë again'), ('-published', "It's café")])
def test_distinct_on_answers_the_row_its_order_picks(books: None, published: str, kept: str):
    """SPEC-J1.12 (#524): `DISTINCT ON (author)` keeps, of each author's books, the first in the QuerySet's order: Zoë's
    earlier one, or her later one. The table dropped that order for its own, so both orders ran the same SQL and kept
    the same row of hers, whichever the database's sort met first. Django's rows and the table's must be the same."""
    queryset = app().Book.objects.order_by('author', published).distinct('author')
    expected = sorted(queryset.values_list('pk', flat=True))
    assert app().Book.objects.get(title=kept).pk in expected  # the case is real: the order decides
    answer = books_table().fetch_sync(every(*NAMES), queryset)
    assert sorted(answered(answer)) == expected
    assert answer.recordsTotal == len(expected)


def _placed(table: Any, names: list[str], rows: Any) -> dict[str, bool]:
    """Whether the order by each of ``names``, descending, says where NULL goes."""
    placed: dict[str, bool] = {}
    for place, name in enumerate(names):
        statements: list[str] = []

        def record(_conn: object, _cursor: object, statement: str, *_rest: object, sent: Any = statements) -> None:
            sent.append(statement)

        event.listen(sa.Engine, 'before_cursor_execute', record)
        try:
            table.fetch_sync(request(*names, order=[{'column': place, 'dir': 'desc'}]), rows)
        finally:
            event.remove(sa.Engine, 'before_cursor_execute', record)
        assert 'ORDER BY' in statements[-1], 'no page was read'
        placed[name] = 'DESC NULLS LAST' in statements[-1]
    return placed


@ON_POSTGRESQL_ONLY
def test_null_placement_is_written_only_for_a_field_that_can_give_null(books: None):
    """PRD-O2, PRD-J1: no index in the default order serves an order that says where NULL goes. Catches a page of a large
    table that sorts it whole for a field declared without ``null=True``, and the placement left out where NULL can
    come: of a field declared so, of a related row that is missing, of an expression, of a parent model's field, and of
    an unmanaged model, whose view gives what the model does not say."""
    from django.db import connections
    from django.db.models import functions

    models = app()
    paths = {'id': 'id', 'title': 'title', 'pages': 'pages', 'author': 'author__name', 'least': 'least'}
    columns = [Column(name, field=path) for name, path in paths.items()]
    of_books = django_table(models.Book, columns, annotations={'least': functions.Lower('title')})
    given = {'id': False, 'title': False, 'pages': True, 'author': True, 'least': True}
    for rows in (models.Book.objects.all(), models.Book.objects.filter(author__name__startswith='Z')):
        assert _placed(of_books, list(paths), rows) == given
    assert _placed(django_table(models.TitledBook, [Column('title')]), ['title'], models.TitledBook.objects.all()) == {
        'title': False
    }
    models.Novel.objects.create(title='Inherited', genre='crime')
    of_novels = django_table(models.Novel, [Column('title'), Column('genre')])
    assert _placed(of_novels, ['title', 'genre'], models.Novel.objects.all()) == {'title': True, 'genre': False}
    of_a_view = django_table(models.Unfilled, [Column('id'), Column('title')])
    with connections['default'].cursor() as cursor:
        cursor.execute("CREATE VIEW dtb_test_dj_unfilled AS SELECT 1 AS id, 'a' AS title UNION ALL SELECT 2, NULL")
        try:
            assert _placed(of_a_view, ['title'], models.Unfilled.objects.all()) == {'title': True}
            proxied = models.UnfilledProxy
            of_a_proxy = django_table(proxied, [Column('title')])
            assert _placed(of_a_proxy, ['title'], proxied.objects.all()) == {'title': True}
            answer = of_a_view.fetch_sync(
                request('id', 'title', order=[{'column': 1, 'dir': 'desc'}]), models.Unfilled.objects.all()
            )
            assert [row['id'] for row in answer.data] == [1, 2]
        finally:
            cursor.execute('DROP VIEW dtb_test_dj_unfilled')


def test_a_generated_field_without_a_value_is_ordered_as_the_lowest(books: None):
    """PRD-O2, PRD-J1: a ``GeneratedField`` says that it is never NULL, and is where what it reads is. Catches it ordered
    as a filled field."""
    from django.db import connection

    model = app().Reckoned
    with connection.cursor() as cursor:
        cursor.execute(f'DROP TABLE IF EXISTS {model._meta.db_table}')
    with connection.schema_editor() as editor:
        editor.create_model(model)
    try:
        for n in (1, None, 2):
            model.objects.create(n=n)
        table = django_table(model, [Column('id'), Column('double')])
        for direction, expected in (('desc', [4, 2, None]), ('asc', [None, 2, 4])):
            answer = table.fetch_sync(
                request('id', 'double', order=[{'column': 1, 'dir': direction}]), model.objects.all()
            )
            assert [row['double'] for row in answer.data] == expected
    finally:
        with connection.schema_editor() as editor:
            editor.delete_model(model)


def test_a_score_is_no_field_of_the_same_name(books: None):
    """PRD-O2, PRD-F50: a row whose related text has no score comes last, also where the QuerySet has an annotation named
    as the function that chooses the best score. Catches the order of the scores taken for that of a filled field."""
    from django.db import models

    tag = app().Tag
    first, second = app().Book.objects.order_by('pk')[:2]
    first.tags.set([tag.objects.create(name='scoreless')])
    second.tags.set([tag.objects.create(name='scored')])
    score = models.Case(models.When(name='scored', then=1), default=None, output_field=models.IntegerField())
    by_name = FullTextSearch(lambda _: (models.Q(name__startswith='score'), score), top_k=1)
    table = django_table(app().Book, [Column('id')], child_text='tags', full_text_search=by_name)
    rows = app().Book.objects.annotate(max=models.F('id'))
    assert [row['id'] for row in table.fetch_sync(request('id'), rows, query_text='any').data] == [second.pk]


# -- values and joins that a table must read as Django does ---


def test_a_number_past_the_signed_range_in_a_positive_field_can_be_chosen(books: None):
    """PRD-F47: SQLite and MySQL hold 40000 in a PositiveSmallIntegerField, and a sum over a small integer field holds more
    than the field on every database. Breaks when the number that the list offers is refused as out of range."""
    from django.db import models as db
    from django.db.models.functions import Coalesce

    book, read = app().Book, app().Book.objects.all()
    book.objects.filter(title='Plain').update(pages=40000)
    total = db.Sum('pages', output_field=db.SmallIntegerField())
    alone = book.objects.filter(pk=db.OuterRef('pk')).order_by().values('pk').annotate(t=total).values('t')
    forms = {'total': total, 'inside': db.Subquery(alone), 'or_none': Coalesce(db.Subquery(alone), 0)}
    if DJANGO_VENDOR != 'postgresql':  # whose smallint ends at 32767
        forms['n'] = db.ExpressionWrapper(db.F('pages'), output_field=db.PositiveSmallIntegerField())
    tables = [{name: form} for name, form in forms.items()]
    tables.append({'place': db.Window(total, partition_by=db.F('pk'))})
    for computed in tables:
        [name] = computed
        names = ('id', 'title', name)
        table = django_table(book, [Column(each) for each in names], annotations=computed)
        answer = table.fetch_sync(every(*names, **criterion(name, '=', '40000')), read)
        assert (answer.error, [row['title'] for row in answer.data]) == (None, ['Plain'])


def test_an_annotation_over_many_rows_is_refused_under_a_default_manager_that_is_distinct(books: None):
    """SPEC-J1.5: a manager's `distinct()` keeps a book once for each of its tags. Breaks when it is taken to make every row
    one: the table shows the book twice."""
    from django.db.models import Count
    from django.db.models import F

    once = app().OnceBook
    with pytest.raises(SchemaError, match='many-valued relation'):
        django_table(once, [Column('id'), Column('tag')], annotations={'tag': F('tags__name')})
    table = django_table(once, [Column('id'), Column('n')], annotations={'n': Count('tags')})
    assert table.fetch_sync(every('id', 'n'), once.objects.all()).recordsTotal == app().Book.objects.count()


def test_a_filtered_relation_among_the_annotations_is_refused_with_what_to_do(books: None):
    """PRD-J1: breaks when Django's relation without a value ends in a bare `KeyError`."""
    from django.db.models import Count
    from django.db.models import FilteredRelation
    from django.db.models import Max
    from django.db.models import Q

    book = app().Book
    ours = FilteredRelation('tags', condition=Q(tags__name='t1'))
    with pytest.raises(SchemaError, match=r"'ours' is a FilteredRelation.*Max\('tags__name', filter=Q"):
        django_table(book, [Column('id'), Column('ours')], annotations={'ours': ours})
    advised = Max('tags__name', filter=Q(tags__name='t1'))
    table = django_table(book, [Column('id'), Column('ours')], annotations={'ours': advised})
    shown = [row['ours'] for row in table.fetch_sync(every('id', 'ours'), book.objects.all()).data]
    assert shown.count('t1') == book.objects.aggregate(n=Count('pk', filter=Q(tags__name='t1')))['n'] > 0


def test_a_related_models_key_is_no_unique_key_beside_a_child_text(books: None):
    """PRD-F50: the related rows are joined to their book on the book's own key. Breaks when an annotation that reads the
    author's key passes for it: a matching book is not found, or another one is."""
    author = orm().F('author__pk')
    with pytest.raises(SchemaError, match=r'unique_key names by.*child_text'):
        django_table(
            app().Book,
            [Column('id'), Column('by')],
            annotations={'by': author},
            unique_key='by',
            full_text_search=words_search(lambda _: (orm().Q(pk__gt=0), orm().F('pk'))),
            **by_child_text('placement'),
        )


def test_a_parents_key_of_the_same_model_is_no_unique_key_beside_child_vectors(django_configured: None):
    """PRD-D26: `F('up__pk')` has the output field of the model's own key and reads the row's foreign key. Breaks when the
    field alone is asked: the rows are joined to the vectors of another folder."""
    folder = app().Folder
    from django.db.models import Max
    from django.db.models.functions import Coalesce

    declared: dict[str, Any] = {'unique_key': 'by', 'vector_search': VectorSearch('leaves__embedding', 3)}
    of_another = ('up__pk', 'up_id', 'up__up__pk')
    for read in (*map(orm().F, of_another), Max('up__pk'), Coalesce(orm().F('up__pk'), orm().F('pk'))):
        with pytest.raises(SchemaError, match='unique_key names by'):
            django_table(folder, [Column('by')], annotations={'by': read}, **declared)
    for own in ('pk', 'id'):
        assert django_table(folder, [Column('by')], annotations={'by': orm().F(own)}, **declared)
    declared['vector_search'] = VectorSearch('chunks__body', 3)
    for own in ('pk', 'id', 'vecitem_ptr', 'vecitem_ptr__pk'):  # a multi-table child's, also in its parent's table
        assert django_table(app().VecMember, [Column('by')], annotations={'by': orm().F(own)}, **declared)


def test_a_parents_key_that_a_child_does_not_share_is_no_unique_key_beside_its_vectors(django_configured: None):
    """PRD-D26: `VecNumbered` has a key of its own beside its parent's `id`. Breaks when the inherited `id` passes for it:
    a row is shown with the text of another one."""
    numbered = app().VecNumbered
    declared: dict[str, Any] = {'vector_search': VectorSearch('texts__body', 3)}
    assert django_table(numbered, [Column('number')], unique_key='number', **declared)
    for inherited in ('id', 'label'):
        with pytest.raises(SchemaError, match=f'unique_key names {inherited}'):
            django_table(numbered, [Column(inherited)], unique_key=inherited, **declared)
    with pytest.raises(SchemaError, match='unique_key names by'):
        django_table(numbered, [Column('by')], annotations={'by': orm().F('id')}, unique_key='by', **declared)


def test_a_window_over_many_related_rows_is_refused_under_a_default_manager_that_is_distinct(books: None):
    """SPEC-J1.5: an aggregate with a window keeps every row it reads. Breaks when it is taken to make one row of them, as
    without a window: a book with two tags is shown twice."""
    from django.db import models as m
    from django.db.models.functions import Coalesce
    from django.db.models.functions import RowNumber

    once, by_book = app().OnceBook, {'partition_by': m.F('pk'), 'order_by': m.F('pk').asc()}
    running = m.Window(m.Sum('tags__id'), **by_book)
    with pytest.raises(SchemaError, match='many-valued relation'):
        django_table(once, [Column('id'), Column('n')], annotations={'n': running})
    whole = m.Window(m.Count('tags'), partition_by=m.F('pk'))  # one value for all rows of a book
    place = Coalesce(
        m.Window(RowNumber(), order_by=m.F('pk').asc()), 0
    )  # alone right, and not over the rows that `whole` joins
    for alone in (place, m.Window(RowNumber())):
        assert django_table(once, [Column('id'), Column('p')], annotations={'p': alone})
        with pytest.raises(SchemaError, match='many-valued relation'):
            django_table(once, [Column('id'), Column('n'), Column('p')], annotations={'n': whole, 'p': alone})
    table = django_table(once, [Column('id'), Column('n')], annotations={'n': whole})
    counts = {row.pk: row.n for row in app().Book.objects.annotate(n=m.Count('tags'))}
    answer = table.fetch_sync(every('id', 'n'), once.objects.all())
    assert sorted((row['id'], row['n']) for row in answer.data) == sorted(counts.items())


#: What each database holds in Django's positive fields, by the largest number of each
HELD = {
    'sqlite': (2**63 - 1, 2**63 - 1, 2**63 - 1),
    'postgresql': (2**15 - 1, 2**31 - 1, 2**63 - 1),
    'mysql': (2**16 - 1, 2**32 - 1, 2**64 - 1),
    'mariadb': (2**16 - 1, 2**32 - 1, 2**64 - 1),
}


def test_numbers_are_read_by_what_the_database_holds_of_their_fields(django_configured: None):
    """PRD-F25, PRD-F47: breaks when the largest number of a positive field is refused, or one past it is not; or when a
    `FloatField`, a double, is read as a single: `= 0.7` then finds 0.699999988 too, on MySQL and MariaDB."""
    from django.db import connection
    from django.db import models
    from django.db.models.functions import Coalesce

    fields = {
        'small': models.PositiveSmallIntegerField(),
        'plain': models.PositiveIntegerField(),
        'big': models.PositiveBigIntegerField(),
        'ratio': models.FloatField(),
    }
    meta = type('Meta', (), {'app_label': 'djangoapp', 'db_table': 'dtb_test_dj_numbers'})
    model: Any = type('Numbers', (models.Model,), {'__module__': __name__, 'Meta': meta, **fields})
    with connection.schema_editor() as editor:
        editor.create_model(model)
    try:
        largest = dict(zip(fields, HELD[DJANGO_VENDOR], strict=False))
        model.objects.create(**largest, ratio=0.7)
        model.objects.create(small=1, plain=1, big=1, ratio=0.699999988079071)  # what a single holds for 0.7
        names = ('id', *fields, 'or_none')
        annotations = {'or_none': Coalesce('small', models.Value(-1))}  # of the field's type, and past its range
        table = django_table(model, [Column(name) for name in names], annotations=annotations)

        def found(name: str, condition: str, number: object) -> Any:
            answer = table.fetch_sync(every(*names, **criterion(name, condition, str(number))), model.objects.all())
            return answer.errorCode or [row['id'] for row in answer.data]

        for name, number in largest.items():
            assert (found(name, '=', number), found(name, '=', number + 1)) == ([1], 'invalid_number')
        assert found('or_none', '>=', -1) == [1, 2]
        assert [found('ratio', condition, 0.7) for condition in ('=', '<', '!=')] == [[1], [2], [2]]
    finally:
        with connection.schema_editor() as editor:
            editor.delete_model(model)


@pytest.mark.skipif(
    DJANGO_VENDOR != 'postgresql', reason='PostgreSQL alone has a type for a condition and no max() of it'
)
def test_a_condition_ranks_the_texts_of_a_table_that_the_search_joins(books: None):
    """PRD-F50: Django joins the match and its score to the rows. Breaks when the best score is asked by a `max()` that
    the database does not have for a condition."""
    from django.db import models as m

    by_title = FullTextSearch(lambda _: (m.Q(pk__gt=0), m.ExpressionWrapper(m.Q(title='Plain'), m.BooleanField())))
    table = django_table(app().Book, [Column('id'), Column('title')], full_text_search=by_title)
    answer = table.fetch_sync(request('id', 'title'), app().Book.objects.all(), query_text='any')
    assert (answer.error, answer.data[0]['title']) == (None, 'Plain')
