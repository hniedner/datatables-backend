"""A view, or a table under a row policy, that reads a setting of the session shares no total and no list between two
users, though its SQL shows nothing (PRD-C15): the library reads the database's catalogue. Through ``fetch_sync`` and
``fetch``, on SQLite and on the database of DTB_SQL_URL, against the database's own answer.

It owns what is named ``dtb_test_seen_...``, dropped before and after each test, also a schema (a database on MySQL and
MariaDB), a user (there) and a role (PostgreSQL, never committed). On Oracle the user needs EXECUTE on DBMS_RLS for the
row policy, and the other schema is the user ``dtb_test_other``'s.
"""

from collections.abc import AsyncIterator
from collections.abc import Callable
from collections.abc import Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from dataclasses import field
from inspect import isawaitable
import re
from typing import Any
from typing import NamedTuple

import pytest
from sqlalchemy import Column as SQLColumn
from sqlalchemy import Integer
from sqlalchemy import MetaData
from sqlalchemy import Table
from sqlalchemy import create_engine
from sqlalchemy import event
from sqlalchemy import make_url
from sqlalchemy import select
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from datatables_backend import Column
from datatables_backend import DTResponse
from datatables_backend import OptionsCache
from datatables_backend import TotalCache
from datatables_backend import cache
from datatables_backend.sqlalchemy import SQLTable

from .conftest import DJANGO_VENDOR
from .conftest import SQL_URLS
from .conftest import Store
from .conftest import async_engine
from .conftest import request
from .test_django import django_table
from .test_limits_ledger import WHO

URLS = SQL_URLS if SQL_URLS[0] else ('sqlite://', 'sqlite+aiosqlite://')
_DIALECT = make_url(URLS[0]).get_dialect()()
ON = _DIALECT.name
ON_MYSQL = ON in ('mysql', 'mariadb')
quoted = _DIALECT.identifier_preparer.quote_identifier

ROWS, HELD, WHO_ASKS = 'dtb_test_seen_rows', 'dtb_test_seen_held', 'dtb_test_seen_who'
MINE, PLAIN, OVER, TWIN = 'dtb_test_seen_mine', 'dtb_test_seen_plain', 'dtb_test_seen_over', 'dtb_test_seen_twin'
MIXED, SYNONYM, READER = 'Dtb_Test_Seen_Mixed', 'dtb_test_seen_synonym', 'dtb_test_seen_reader'
RULE, OTHER = 'dtb_test_seen_rule', 'dtb_test_other' if ON == 'oracle' else 'dtb_test_seen_other'

#: A view of MySQL and MariaDB may name no variable, so a function reads it there
ASKS = f'tenant = {make_url(URLS[0]).database}.{WHO_ASKS}()' if ON_MYSQL else f'tenant = {WHO[ON][1]}'
#: A text and a function that answer everybody alike, each of which a database writes into its catalogue in its own way
ASKS_NOBODY = "lower(kind) = 'seen'"


def rows(name: str) -> tuple[str, ...]:
    """A table of a row of the user 1 and two of the user 2."""
    made = f'CREATE TABLE {name} (id integer PRIMARY KEY, tenant integer, kind varchar(9))'
    return made, *(f"INSERT INTO {name} VALUES ({each}, 'seen')" for each in ('1, 1', '2, 2', '3, 2'))  # noqa: S608


def view(name: str, of: str = ROWS, where: str = ASKS_NOBODY, given: str = '') -> str:
    return f'CREATE VIEW {name} {given} AS SELECT id, tenant, kind FROM {of} WHERE {where}'  # noqa: S608


#: A row policy on ``HELD``. PostgreSQL's superuser, as CI's user is, reads past it, so another role asks
POLICY = {
    'postgresql': (f'ALTER TABLE {HELD} ENABLE ROW LEVEL SECURITY', f'CREATE POLICY mine ON {HELD} USING ({ASKS})'),
    'mssql': (
        f'CREATE FUNCTION dbo.{RULE}(@tenant integer) RETURNS TABLE WITH SCHEMABINDING AS RETURN SELECT 1 x WHERE @{ASKS}',
        f'CREATE SECURITY POLICY dbo.{RULE}s ADD FILTER PREDICATE dbo.{RULE}(tenant) ON dbo.{HELD} WITH (STATE = ON)',
    ),
    'oracle': (
        f"CREATE FUNCTION {RULE}(s IN VARCHAR2, o IN VARCHAR2) RETURN VARCHAR2 AS BEGIN RETURN q'[{ASKS}]'; END;",
        f"BEGIN DBMS_RLS.ADD_POLICY(object_name => '{HELD}', policy_name => '{RULE}s', policy_function => '{RULE}'); END;",
    ),
}.get(ON, ())


def as_the_app(*names: str) -> tuple[str, ...]:
    granted = f'GRANT SELECT ON {", ".join(names)} TO dtb_test_seen_app'
    asked = 'CREATE ROLE dtb_test_seen_app', granted, 'SET LOCAL ROLE dtb_test_seen_app'
    return asked if ON == 'postgresql' else ()


_ON_ORACLE, _ON_MSSQL = ON == 'oracle', ON == 'mssql'
#: What drops all that a test may have left, a thing before what it reads
DROPS = [
    *(f'DROP VIEW IF EXISTS {each}' for each in (quoted(MIXED), OVER, MINE, PLAIN, TWIN)),
    *[f'DROP SYNONYM IF EXISTS {SYNONYM}'] * (_ON_MSSQL or _ON_ORACLE),
    *[f'DROP SECURITY POLICY IF EXISTS {RULE}s', f'DROP FUNCTION IF EXISTS {RULE}'] * _ON_MSSQL,
    *(f'DROP TABLE IF EXISTS {each}' for each in (ROWS, HELD)),
    *[f'DROP FUNCTION IF EXISTS {RULE}'] * _ON_ORACLE,
    *[f'DROP FUNCTION IF EXISTS {WHO_ASKS}', f'DROP DATABASE IF EXISTS {OTHER}'] * ON_MYSQL,
    *[f'DROP USER IF EXISTS {READER}'] * (ON_MYSQL or _ON_MSSQL),
]
ANEW = [*DROPS, *rows(ROWS), *[f'CREATE FUNCTION {WHO_ASKS}() RETURNS integer NO SQL RETURN {WHO[ON][1]}'] * ON_MYSQL]

#: The total, the list and the rows
type Shown = tuple[int, list[str], list[int]]
RIGHT = {1: (1, ['1'], [1]), 2: (2, ['2'], [2, 3])}
ALL = (3, ['1', '2'], [1, 2, 3])
WHOLE = request('id', 'tenant', order=[{'column': 0, 'dir': 'asc'}])


@dataclass
class Database:
    connection: Any  # a Connection or an AsyncConnection
    sent: list[str] = field(default_factory=list[str])  # by the last request
    #: Where set, any other statement than these fails in the database, but for those of a savepoint
    allowed: list[str] | None = None

    def heard(self, _connection: Any, _cursor: Any, sql: str, given: Any, *_more: Any) -> tuple[str, Any]:
        self.sent.append(sql)
        if self.allowed is None or sql in self.allowed or re.match('(?i)SAVE|RELEASE|ROLLBACK', sql):
            return sql, given
        return 'SELECT * FROM dtb_test_seen_nowhere', type(given)()

    async def _do[T](self, asked: Callable[[Any], T]) -> T:
        opened = self.connection
        return await opened.run_sync(asked) if isinstance(opened, AsyncConnection) else asked(opened)

    async def run(self, *statements: str) -> None:
        for each in statements:
            await self._do(lambda opened, sql=each: opened.exec_driver_sql(sql))

    async def become(self, u: int) -> None:
        if ON != 'sqlite':
            return await self.run(WHO[ON][0].format(u=u))
        await self._do(lambda opened: opened.connection.create_function('dtb_who', 0, lambda: u))

    async def own(self, source: Any, limit: Any = None) -> Shown:
        """The database's own answer, as ``ask`` gives the table's."""
        asked = select(source.c.id, source.c.tenant).where(*[] if limit is None else [limit])
        found = sorted(await self._do(lambda opened: [(row[0], row[1]) for row in opened.execute(asked)]))
        return len(found), sorted({str(tenant) for _, tenant in found}), [key for key, _ in found]

    async def alone(self, name: str) -> list[str]:
        """The statements of a table without a cache."""
        await self.ask(table_of(named(name), kept=False))
        return list(self.sent)

    async def ask(self, table: SQLTable, **options: Any) -> Shown:
        self.sent.clear()
        fetch: Any = table.fetch if isinstance(self.connection, AsyncConnection) else table.fetch_sync
        return shown(await done(fetch(WHOLE, self.connection, **options)))


def shown(answer: DTResponse) -> Shown:
    given = answer.to_dict()
    listed = [entry['value'] for entry in given['columnControl']['tenant']]
    return given['recordsTotal'], listed, [row['id'] for row in given['data']]


async def done(given: Any) -> Any:
    return await given if isawaitable(given) else given


@asynccontextmanager
async def opened_as(way: str, username: str | None = None) -> AsyncIterator[Database]:
    """A connection of an engine of its own, which has asked the catalogue nothing."""
    url = make_url(URLS[way == 'fetch'])
    given = (url.set(username=username) if username else url).render_as_string(hide_password=False)
    engine: Any = async_engine(given) if way == 'fetch' else create_engine(given)
    database = Database(await done(engine.connect()))
    event.listen(getattr(engine, 'sync_engine', engine), 'before_cursor_execute', database.heard, retval=True)
    try:
        yield database
    finally:
        await done(database.connection.close())
        await done(engine.dispose())


@pytest.fixture(params=['fetch_sync', 'fetch'])
def way(request: pytest.FixtureRequest) -> str:
    _ = request.param == 'fetch' and async_engine(URLS[1])  # skips where the database has no async driver
    return request.param


@pytest.fixture
async def db(way: str, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Database]:
    monkeypatch.setattr(cache, '_uncached_logged', set[tuple[str, str]]())  # which other tests may have filled
    async with opened_as(way) as database:
        await database.run(*ANEW)
        yield database
        await done(database.connection.rollback())
        await database.run(*DROPS)
        await done(database.connection.commit())


def told(caplog: pytest.LogCaptureFixture) -> list[str]:
    """What decided it, by each WARNING ``datatables_cache_unused``."""
    return [each.__dict__['asked'] for each in caplog.records if 'datatables_cache_unused' in each.getMessage()]


def named(name: str, schema: str | None = None) -> Table:
    columns = SQLColumn('id', Integer, primary_key=True), SQLColumn('tenant', Integer)
    return Table(name, MetaData(), *columns, schema=schema)


def in_text(name: str) -> Any:
    written = text(f'SELECT s.id, s.tenant FROM {name} s')  # noqa: S608
    return written.columns(id=Integer, tenant=Integer).subquery('written')


def table_of(source: Any, limit: Any = None, *, kept: bool = True) -> SQLTable:
    caches: dict[str, Any] = {'total_cache': TotalCache(600), 'options_cache': OptionsCache(600)} if kept else {}
    columns = [Column('id'), Column('tenant', options=True)]
    return SQLTable(source, columns, unique_key='id', base_filter=limit, **caches)


class Case(NamedTuple):
    name: str  # what decides, as the statement names it
    made: tuple[str, ...]
    source: Callable[[str], Any] = named
    in_a_limit: bool = False  # a table over ``ROWS`` reads it in its limit

    def read(self) -> tuple[Any, Any]:
        """The table's source and its limit."""
        asked, held = self.source(self.name), named(ROWS)
        return (held, held.c.id.in_(select(asked.c.id))) if self.in_a_limit else (asked, None)


def forms(name: str, where: str) -> dict[str, Case]:
    """The ways to name the view ``name``."""
    made = view(name, where=where)
    return {
        'a view': Case(name, (made,)),
        'a view over it': Case(OVER, (made, view(OVER, name))),
        'its alias': Case(name, (made,), lambda name: named(name).alias('x')),
        'a quoted name': Case(MIXED, (view(quoted(MIXED), where=where),)),
        'SQL text over it': Case(name, (made,), in_text),
        'a limit that reads it': Case(name, (made,), in_a_limit=True),
    }


ASKING, ASKING_NOBODY = forms(MINE, ASKS), {'a table': Case(ROWS, ()), **forms(PLAIN, ASKS_NOBODY)}
if POLICY:
    _held = (*rows(HELD), *POLICY)
    _invoker = 'WITH (security_invoker = true)' if ON == 'postgresql' else ''  # else its owner's rows, a superuser's
    ASKING['a row policy'] = Case(HELD, (*_held, *as_the_app(HELD)))
    ASKING['a view over a row policy'] = Case(OVER, (*_held, view(OVER, HELD, given=_invoker), *as_the_app(HELD, OVER)))
    if ON != 'postgresql':
        synonym = f'CREATE SYNONYM {SYNONYM} FOR '
        ASKING['a synonym of a view'] = Case(SYNONYM, (view(MINE, where=ASKS), synonym + MINE))
        ASKING['a synonym of a row policy'] = Case(SYNONYM, (*_held, synonym + HELD))
        ASKING_NOBODY['a synonym'] = Case(SYNONYM, (view(PLAIN), synonym + PLAIN))


@pytest.mark.parametrize('case', ASKING.values(), ids=ASKING)
async def test_what_asks_who_the_user_is_shares_nothing(db: Database, case: Case, caplog: pytest.LogCaptureFixture):
    """PRD-C15: catches one user's total and list shown to the next, and a cache that keeps nothing without a word."""
    await db.run(*case.made)
    source, limit = case.read()
    table, answers = table_of(source, limit), []
    for u in (1, 2, 1):
        await db.become(u)
        assert await db.own(source, limit) == RIGHT[u]  # or the case has come apart from this database
        answers.append(await db.ask(table))
    assert answers == [RIGHT[1], RIGHT[2], RIGHT[1]]
    assert [case.name in each for each in told(caplog)] == [True], told(caplog)


@pytest.mark.parametrize('case', ASKING_NOBODY.values(), ids=ASKING_NOBODY)
async def test_what_asks_nobody_keeps_its_cache(db: Database, case: Case, caplog: pytest.LogCaptureFixture):
    """PRD-C15: catches a guard that takes every view, or a definition as this database writes it, for one that asks:
    the second request then counts and lists again."""
    await db.run(*case.made)
    table = table_of(*case.read())
    assert [await db.ask(table), await db.ask(table)] == [ALL, ALL]
    assert len(db.sent) == 1, db.sent  # the page
    assert told(caplog) == []


@pytest.fixture
def other_schema() -> Iterator[tuple[str, ...]]:
    """What makes the schema ``OTHER`` with a table and, in it, a view that asks."""
    twin, held = f'{OTHER}.{TWIN}', f'{OTHER}.{ROWS}'
    if not _ON_ORACLE:
        made = f'CREATE {"DATABASE" if ON_MYSQL else "SCHEMA"} {OTHER}'
        made = f"ATTACH ':memory:' AS {OTHER}" if ON == 'sqlite' else made
        # a view of an attached database names its own tables without the database
        yield made, *rows(held), view(twin, ROWS if ON == 'sqlite' else held, ASKS)
        return
    url = make_url(URLS[0])
    engine = create_engine(url.set(username=OTHER), isolation_level='AUTOCOMMIT')
    drops = f'DROP VIEW IF EXISTS {twin}', f'DROP TABLE IF EXISTS {held}'
    with engine.connect() as connection:
        for each in (*drops, *rows(held), view(twin, held, ASKS), f'GRANT SELECT ON {twin} TO {url.username}'):
            connection.exec_driver_sql(each)
        yield ()
        for each in drops:
            connection.exec_driver_sql(each)
    engine.dispose()


async def test_a_name_in_two_schemas_is_asked_of_each(db: Database, other_schema: tuple[str, ...]):
    """PRD-C15: one name, of a view that asks in another schema and of one that asks nobody in the default one. Catches
    a question by the name alone, which shares the one's total or keeps nothing of the other."""
    await db.run(*other_schema, view(TWIN))
    asks, alike, answers = table_of(named(TWIN, OTHER)), table_of(named(TWIN)), []
    for u in (1, 2):
        await db.become(u)
        answers.append((await db.ask(asks), await db.ask(alike)))
    assert answers == [(RIGHT[1], ALL), (RIGHT[2], ALL)]
    assert len(db.sent) == 1, db.sent  # the page


async def test_under_a_namespace_nothing_is_asked_and_the_cache_is_used(db: Database):
    """PRD-C15: catches the remedy taken away, by a question or by a cache unused in spite of it."""
    await db.run(view(MINE, where=ASKS))
    await db.become(1)
    alone, table = await db.alone(MINE), table_of(named(MINE))
    await db.ask(table, cache_namespace='app:1')
    assert db.sent == alone
    assert await db.ask(table, cache_namespace='app:1') == RIGHT[1]
    assert len(db.sent) == 1, db.sent  # the page


@pytest.mark.parametrize(('name', 'where'), [(MINE, ASKS), (PLAIN, ASKS_NOBODY)], ids=['a view that asks', 'a view'])
async def test_the_catalogue_is_asked_once_for_a_name_and_only_for_a_cache(db: Database, name: str, where: str):
    """PRD-C15: catches a question on every request, for each table over one name, or for a table without a cache."""
    await db.run(view(name, where=where))
    await db.become(1)
    alone = await db.alone(name)
    assert all(name in each for each in alone), alone
    await db.ask(table_of(named(name)))
    assert set(db.sent) > set(alone), 'the catalogue was not asked'
    await db.ask(table_of(named(name)))  # another table, whose caches are empty
    assert db.sent == alone


@pytest.mark.skipif(ON == 'duckdb', reason='any failure ends a transaction there, which has no savepoints')
async def test_a_question_that_fails_leaves_the_transaction(db: Database, caplog: pytest.LogCaptureFixture):
    """PRD-C15: each statement but the table's own fails in the database, as where the user may not read the
    catalogue. Catches a failure raised or taken for "asks nobody", and the app's transaction ended with it."""
    await db.run(view(PLAIN))
    alone, table, totals = await db.alone(PLAIN), table_of(named(PLAIN)), []
    for key in (4, 5):
        await db.run(f"INSERT INTO {ROWS} VALUES ({key}, 2, 'seen')")  # noqa: S608
        db.allowed = alone
        totals.append((await db.ask(table))[0])
        db.allowed = None
    assert totals == [4, 5]
    assert (await db.own(named(ROWS)))[0] == 5
    assert [PLAIN in each for each in told(caplog)] == [True], told(caplog)


@pytest.mark.skipif(not ON_MYSQL and not _ON_MSSQL, reason='every definition can be read there')
async def test_a_definition_not_to_be_read_keeps_nothing(db: Database, way: str, caplog: pytest.LogCaptureFixture):
    """PRD-C15: MySQL and MariaDB show a user without SHOW VIEW an empty definition, SQL Server none of an encrypted
    view. Catches one taken for a definition that asks nobody."""
    user = f"CREATE USER {READER} IDENTIFIED BY '{make_url(URLS[0]).password}'"
    await db.run(view(PLAIN, given='WITH ENCRYPTION' * _ON_MSSQL))
    await db.run(*[user, f'GRANT SELECT ON {PLAIN} TO {READER}'] * ON_MYSQL)
    await done(db.connection.commit())
    table = table_of(named(PLAIN))
    async with opened_as(way, READER if ON_MYSQL else None) as asker:
        assert [await asker.ask(table), await asker.ask(table)] == [ALL, ALL]
        assert len(asker.sent) > 1, 'the total and the list were kept'
        assert [PLAIN in each for each in told(caplog)] == [True], told(caplog)


@pytest.mark.skipif(not _ON_MSSQL, reason='elsewhere a user who reads a table sees whether it has a policy')
async def test_a_policy_not_to_be_seen_keeps_nothing(db: Database, caplog: pytest.LogCaptureFixture):
    """PRD-C15: SQL Server shows a user who may read a table neither its policy nor that it has one. Catches such a user's
    table taken for one without, a line in the log without the way back, and the cache kept from one who may see it."""
    await db.run(*rows(HELD), *POLICY, f'CREATE USER {READER} WITHOUT LOGIN')
    await db.run(f'GRANT SELECT ON {HELD} TO {READER}', f'GRANT SELECT ON {ROWS} TO {READER}')
    await db.run(f"EXECUTE AS USER = '{READER}'")
    policed, plain, answers = table_of(named(HELD)), table_of(named(ROWS)), []
    for u in (1, 2):
        await db.become(u)
        answers.append((await db.ask(policed), await db.ask(plain)))
    assert answers == [(RIGHT[1], ALL), (RIGHT[2], ALL)]
    assert [name in each for name, each in zip((HELD, ROWS), told(caplog), strict=True)] == [True, True], told(caplog)
    assert all("cache_namespace=f'app:{tenant}'; or" in each for each in told(caplog)), told(caplog)
    assert all('GRANT VIEW DEFINITION TO' in each for each in told(caplog)), told(caplog)
    await db.run('REVERT', f'GRANT VIEW DEFINITION TO {READER}', f"EXECUTE AS USER = '{READER}'")
    async with opened_as('fetch' if isinstance(db.connection, AsyncConnection) else 'fetch_sync') as again:
        await done(db.connection.commit())
        await again.run(f"EXECUTE AS USER = '{READER}'")
        table = table_of(named(ROWS))
        assert [await again.ask(table), await again.ask(table)] == [ALL, ALL]
        assert len(again.sent) == 1, again.sent  # the page
        policed, answers = table_of(named(HELD)), []
        for u in (1, 2):
            await again.become(u)
            answers.append(await again.ask(policed))
        assert answers == [RIGHT[1], RIGHT[2]]
        await again.run('REVERT')
    await db.run('REVERT')


@pytest.mark.skipif(DJANGO_VENDOR != ON, reason='Django does not connect to this database with its driver')
@pytest.mark.parametrize('asks', [True, False], ids=['a view that asks', 'a view'])
def test_a_django_table_keeps_the_cache_of_a_view_that_asks_nobody_alone(django_configured: None, asks: bool):
    """PRD-C15, PRD-J1: catches one user's total and list shown to the next through a model over a view, and a cache
    that Django's quoted names keep out for good."""
    from django.db import connection
    from django.db import models

    name, where = (MINE, ASKS) if asks else (PLAIN, ASKS_NOBODY)
    meta = type('Meta', (), {'app_label': 'dtb_test_dj', 'managed': False, 'db_table': name})
    fields = {'id': models.IntegerField(primary_key=True), 'tenant': models.IntegerField()}
    model: Any = type(f'Seen{asks}', (models.Model,), {'__module__': __name__, 'Meta': meta, **fields})
    store, columns, answers = Store(), [Column('id'), Column('tenant', options=True)], []
    table = django_table(model, columns, total_cache=store, options_cache=OptionsCache(600))
    with connection.cursor() as cursor:
        for each in (*ANEW, view(name, where=where)):
            cursor.execute(each)
        for u in (1, 2):
            if ON == 'sqlite':
                connection.connection.create_function('dtb_who', 0, lambda u=u: u)
            else:
                cursor.execute(WHO[ON][0].format(u=u))
            answers.append(shown(table.fetch_sync(WHOLE, model.objects.all())))
        for each in DROPS:
            cursor.execute(each)
    assert answers == ([RIGHT[1], RIGHT[2]] if asks else [ALL, ALL])
    assert store.puts == (0 if asks else 1)
