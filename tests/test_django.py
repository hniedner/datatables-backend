"""DjangoTable (#442): a DataTables view over the request's Django QuerySet, answered by the SQL backend through
Django's own connection and cursor (#496, #497).

The tests run on a SQLite file, or on the leg's PostgreSQL where DTB_SQL_URL names one (tests/conftest.py,
`django_configured`). The `books` fixture recreates the app's tables (tests/djangoapp/models.py) and their rows before
each test. Where a test needs to see what reaches the database driver, `recorder` puts a recording stand-in in the
place Django keeps its driver connection (`DatabaseWrapper.connection`), which every statement and every call on the
connection passes, whichever way the library reaches it.
"""

from collections.abc import Callable
from collections.abc import Iterator
from contextlib import AbstractContextManager
from contextlib import contextmanager
from datetime import UTC
from datetime import date
from datetime import datetime
from decimal import Decimal
import importlib
from types import ModuleType
from typing import Any
from typing import cast

import pytest
import sqlalchemy as sa
from sqlalchemy import event
from sqlalchemy.orm import Session

from datatables_backend import Column
from datatables_backend import DTParams
from datatables_backend import DTResponse
from datatables_backend import SchemaError
from datatables_backend.sqlalchemy import SQLTable

from .conftest import DJANGO_ON_POSTGRESQL
from .conftest import SQL_URLS
from .conftest import criterion
from .conftest import request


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


@pytest.fixture
def books(django_configured: None) -> None:
    """The app's tables, dropped and created again, with six books, four authors and two tags. A title holds `%`, `'`
    and non-ASCII letters, an author's name `'`, `%` and a colon, one book has no author, one is stamped at midnight
    UTC, Zoë wrote two books and the book Plain has both tags."""
    from django.db import connection

    models = app()
    tables = connection.introspection.table_names()
    with connection.schema_editor() as editor:
        for model in (models.Book, models.Tag, models.Author):  # Book's own drops its many-to-many table
            if model._meta.db_table in tables:
                editor.delete_model(model)
        for model in (models.Author, models.Tag, models.Book):
            editor.create_model(model)
    zoe, obrien, pure, colon = (
        models.Author.objects.create(name=name) for name in ('Zoë', "O'Brien", '100% Pure', 'a:b')
    )
    rows = [
        {'title': '50% off', 'author': pure, 'price': Decimal('12.30'), 'published': date(2024, 3, 5),
             'stamped': datetime(2024, 3, 5, 0, 0, tzinfo=UTC), 'in_print': True, 'pages': 10, 'meta': {'k': 'v'}, 'code': 'abc'},
        {'title': "It's café", 'author': zoe, 'price': Decimal('0.31'), 'published': date(2024, 3, 6),
             'stamped': datetime(2024, 3, 5, 23, 30, 0, 250000, tzinfo=UTC), 'in_print': False, 'pages': 200},
        {'title': 'Plain', 'author': obrien, 'price': None, 'published': None, 'stamped': datetime(2024, 3, 6, 0, 0, tzinfo=UTC),
             'in_print': None, 'pages': None},
        {'title': 'a:b zzz', 'author': colon, 'price': Decimal('99999999.99'), 'published': date(2023, 1, 1),
             'stamped': datetime(2024, 3, 4, 23, 59, 59, tzinfo=UTC), 'in_print': True, 'pages': 3},
        {'title': 'No author', 'author': None, 'price': Decimal('1.00'), 'published': date(2024, 12, 31), 'stamped': None,
             'in_print': False, 'pages': 7},
        {'title': 'Zoë again', 'author': zoe, 'price': Decimal('2.50'), 'published': date(2024, 1, 2),
             'stamped': datetime(2024, 1, 2, 12, 0, tzinfo=UTC), 'in_print': True, 'pages': 12},
    ]  # fmt: skip
    for row in rows:
        models.Book.objects.create(**row)
    models.Book.objects.get(title='Plain').tags.add(*(models.Tag.objects.create(name=name) for name in ('t1', 't2')))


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
    """Whether the driver connection has a transaction open, as the driver itself tells (sqlite3, psycopg 3)."""
    if DJANGO_ON_POSTGRESQL:
        return raw.info.transaction_status.name != 'IDLE'
    return raw.in_transaction


def is_read(sql: str) -> bool:
    """Whether a statement only reads: a SELECT (or WITH), a SHOW, or a PRAGMA that sets no value."""
    statement = sql.lstrip().upper()
    return statement.startswith(('SELECT', 'WITH', 'SHOW')) or (statement.startswith('PRAGMA') and '=' not in statement)


@pytest.mark.parametrize('django_commits', [True, False], ids=['django commits', 'django rolls back'])
def test_inside_atomic_a_fetch_sees_the_blocks_write_and_django_decides_its_fate(books: None, django_commits: bool):
    """Breaks when SQLAlchemy ends Django's transaction (a rollback on its first connect or when it gives the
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


def test_a_fetch_reaches_djangos_connection_only_for_cursors_runs_only_reads_and_leaves_it_as_found(books: None):
    """The recording test per engine: the first fetch on an alias (so SQLAlchemy's first connect, its dialect's
    `initialize`, runs under the recorder) calls nothing on Django's driver connection but ``cursor()``: no commit,
    rollback or close, no ``create_function`` (SQLite) or ``add_notice_handler`` (psycopg), no attribute set; every
    statement it runs reads; and afterwards Django holds the same connection, with no transaction open, and can use
    it. Breaks when a SQLAlchemy upgrade or a change to the connection proxy lets a new call or a session statement
    through. Only this test uses the alias `recorded`, so only its first run in a process sees the first connect."""
    from django.db import connections

    book = app().Book
    table = django_table(book, COLUMNS, annotations=annotations())
    wrapper = connections['recorded']
    with recorder('recorded') as recording:
        answer = table.fetch_sync(every(*NAMES, search={'value': 'café'}), book.objects.using('recorded').all())
        assert answered(answer) == [2]
        assert [call for call in recording.calls if call != 'cursor'] == []
        assert recording.statements
        assert [sql for sql in recording.statements if not is_read(sql)] == []
        assert wrapper.connection is recording
        assert not in_transaction(recording.driver)
    assert book.objects.using('recorded').count() == 6


def test_django_sees_every_statement_a_fetch_runs(books: None):
    """Every statement the fetch runs on Django's driver connection passes Django's cursor, so `execute_wrapper`,
    `connection.queries` under DEBUG, `assertNumQueries` and the debug toolbar see the library's queries. Breaks when
    the library runs its statements on a cursor of the driver's own."""
    from django.db import connection

    seen: list[str] = []

    def wrapper(execute: Callable[..., Any], sql: str, params: Any, many: bool, context: Any) -> Any:
        seen.append(sql)
        return execute(sql, params, many, context)

    table = books_table()
    with recorder('default') as recording, connection.execute_wrapper(wrapper):
        answer = table.fetch_sync(every(*NAMES, search={'value': 'café'}), app().Book.objects.all())
    assert answered(answer) == [2]
    assert recording.statements
    assert seen == recording.statements


def test_a_database_error_in_a_fetch_reaches_the_app_as_djangos_and_the_atomic_block_rolls_back(books: None):
    """A statement of the fetch fails at the database (its table is missing) inside ``atomic()``: the app gets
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
            where=["dtb_test_dj_book.title <> '50%% off'", "dtb_test_dj_book.title <> 'a:b zzz'"]
        ),
        id='exclude, and SQL of its own with a literal percent sign (%% to Django) and a colon',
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
]


def orm() -> Any:
    """The names the QuerySets of QUERYSETS use: the app's models, Q and Length."""
    from django.db.models import Q
    from django.db.models.functions import Length

    models = app()
    return type('Orm', (), {'Book': models.Book, 'Q': Q, 'Length': Length})


@pytest.mark.parametrize('queryset', QUERYSETS)
def test_the_requests_queryset_gives_the_rows_and_the_total_as_django_evaluates_it(
    books: None, queryset: Callable[[Any], Any]
):
    """Breaks when the QuerySet's own SQL is changed on its way to the database (a parameter misplaced, a ``%`` or a
    colon read as a placeholder, a value bound with another type) or replaced (the model's table, the default
    manager), so that rows outside an app's manager or permission filter are shown."""
    table = books_table()
    rows = queryset(orm())
    expected = list(rows.order_by('pk').values_list('pk', flat=True))
    answer = table.fetch_sync(every(*NAMES), rows)
    assert answered(answer) == expected
    assert answer.recordsTotal == len(expected)


def in_utc(dbapi_connection: Any, _: Any) -> None:
    """A new PostgreSQL connection's session in UTC, as Django sets its own when USE_TZ is on. A ``-c timezone``
    connect option is not enough: where PGTZ is set (CI sets a zone far from UTC), the session ran in that zone."""
    cursor = dbapi_connection.cursor()
    cursor.execute("SET TIME ZONE 'UTC'")
    cursor.close()
    dbapi_connection.commit()


def sqltable_answer(params: DTParams) -> DTResponse:
    """What SQLTable answers over the same rows, the books outer-joined to their authors, with each column of the type
    the model declares; on PostgreSQL in a UTC session, as Django's is."""
    from django.db import connection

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
            book.c.in_print, book.c.pages, sa.func.length(book.c.title, type_=sa.Integer).label('title_len'),
        )
        .select_from(book.outerjoin(author, book.c.author_id == author.c.id))
        .subquery()
    )  # fmt: skip
    plain = SQLTable(rows, [Column(name) for name in NAMES], unique_key='id')
    if DJANGO_ON_POSTGRESQL:
        engine = sa.create_engine(SQL_URLS[0])
        event.listen(engine, 'connect', in_utc)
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
    """Breaks when a model field is given the wrong SQL type (a Decimal read as a float, a date or datetime left as
    the text SQLite stores or as the object Django's SQLite converters make, an aware datetime read as naive on
    PostgreSQL), or the foreign key's path is joined so that a book without an author drops out."""
    table = books_table()
    params = every(*NAMES, **body)
    answer = table.fetch_sync(params, app().Book.objects.all())
    assert answered(answer)
    assert answer.model_dump_json() == sqltable_answer(params).model_dump_json()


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
    """Breaks when a path is checked only when a QuerySet runs it (an unknown one fails on the first request instead
    of at start-up), or a to-many path is let through, which repeats a row for each related row."""
    with pytest.raises(SchemaError, match='ghostly'):
        django_table(getattr(app(), model), [Column('id'), Column('ghostly', field=field)])


@pytest.mark.parametrize('field', ['meta', 'code'], ids=['a JSONField', 'a custom field with from_db_value'])
def test_a_field_with_a_converter_of_its_own_is_refused_naming_the_cast_or_rowhooks_fix_and_the_cast_works(
    books: None, field: str
):
    """A field whose class defines ``from_db_value`` gives other values through the ORM than its column holds, and
    the library's SQL does not run that converter. Breaks when such a field is let through (its rows would differ
    from the ORM's silently), or the fix the message names does not answer."""
    from django.db.models import TextField
    from django.db.models.functions import Cast

    book = app().Book
    with pytest.raises(SchemaError) as refused:
        django_table(book, [Column('id'), Column('converted', field=field)])
    assert all(name in str(refused.value) for name in ('converted', 'Cast', 'RowHooks'))

    cast = {'converted': Cast(field, output_field=TextField())}
    fixed = django_table(book, [Column('id'), Column('converted')], annotations=cast)
    answer = fixed.fetch_sync(every('id', 'converted'), book.objects.all())
    assert answered(answer) == list(book.objects.order_by('pk').values_list('pk', flat=True))
    expected = list(book.objects.annotate(**cast).order_by('pk').values_list('converted', flat=True))
    assert [row['converted'] for row in answer.data] == expected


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
    ],
)
def test_a_queryset_that_repeats_rows_is_refused_naming_distinct_and_answers_each_row_once_when_distinct(
    books: None, model: str, queryset: Callable[[Any], Any]
):
    """A QuerySet joined over a many-valued relation gives a row once for each related row, so the primary key no
    longer tells the rows apart (PRD-O3) and the counts and pages are wrong. Breaks when such a QuerySet is answered
    with its repeated rows, or when ``.distinct()``, the fix the message names with ``Exists``, is refused too."""
    from django.db.models import F

    models = app()
    names = type('Orm', (), {'Book': models.Book, 'Author': models.Author, 'F': F})
    rows = queryset(names)
    keys = list(rows.values_list('pk', flat=True))
    assert len(keys) > len(set(keys))  # the case is real: the ORM gives a row twice
    table = django_table(getattr(models, model), [Column('id'), Column('name' if model == 'Author' else 'title')])
    with pytest.raises(SchemaError, match=r'(?s)(?=.*\.distinct\(\)).*Exists'):
        table.fetch_sync(every('id', 'name' if model == 'Author' else 'title'), rows)
    answer = table.fetch_sync(every('id', 'name' if model == 'Author' else 'title'), rows.distinct())
    assert answered(answer) == sorted(set(keys))
    assert answer.recordsTotal == len(set(keys))


# -- the key, async and the core's options ---------------------------------------------------------------------------


def test_rows_that_tie_on_the_order_come_in_the_order_of_the_primary_key_which_no_column_declares(books: None):
    """The model's primary key ends every order, in the direction of the first entry, though no column declares it,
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


async def test_fetch_answers_as_fetch_sync(books: None):
    """`fetch` runs the sync path in a thread, as Django's async ORM does. Breaks when it runs Django's database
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


def test_an_option_of_the_core_is_passed_on(books: None):
    """`max_filtered_count` bounds the filtered count as SQLTable's does. Breaks when DjangoTable drops an option of
    SQLTable's on the way."""
    book = app().Book
    assert book.objects.filter(title__icontains='o').count() == 3  # three matches, so a bound of two cuts the count
    table = django_table(book, [Column('id'), Column('title')], max_filtered_count=2)
    answer = table.fetch_sync(every('id', 'title', search={'value': 'o'}), book.objects.all())
    assert (answer.recordsFiltered, answer.recordsFilteredBounded) == (2, True)
