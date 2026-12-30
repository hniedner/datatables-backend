"""A view, or a table under a row policy, that reads a setting of the session shares no total and no list between two
users, though its SQL shows nothing (PRD-C15): the library asks the database's catalogue, and a plain table alone keeps
a cache. Through ``fetch_sync`` and
``fetch``, on SQLite and on the database of DTB_SQL_URL, against the database's own answer.

It owns what is named ``dtb_test_seen_...``, and the view ``x_dtb_test_seen``, dropped before and after each test, also a
schema (a database on MySQL and MariaDB), a user (there) and a role (PostgreSQL, never committed). On Oracle the user
needs EXECUTE on DBMS_RLS for the row policy, and the other schema is the user ``dtb_test_other``'s.
"""

from collections.abc import AsyncIterator
from collections.abc import Callable
from collections.abc import Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from dataclasses import field
from inspect import isawaitable
import re
import time
from typing import Any
from typing import NamedTuple

import pytest
from sqlalchemy import Column as SQLColumn
from sqlalchemy import Integer
from sqlalchemy import MetaData
from sqlalchemy import String
from sqlalchemy import Table
from sqlalchemy import create_engine
from sqlalchemy import event
from sqlalchemy import make_url
from sqlalchemy import select
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection

from datatables_backend import Column
from datatables_backend import DTResponse
from datatables_backend import OptionsCache
from datatables_backend import TotalCache
from datatables_backend import cache
from datatables_backend._sqlalchemy import catalogue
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
MINE, PLAIN, OVER, QUOTED = 'dtb_test_seen_mine', 'dtb_test_seen_plain', 'dtb_test_seen_over', 'Dtb_Test_Seen_Table'
#: Whose signs are in quotes, some of them twice, and one that starts like no other here
TWICE, FIRST = 'DDtb_Test_Seen_OF' + '"' * (ON != 'oracle') + ']' * (ON == 'mssql') + 'BoSS', 'x_dtb_test_seen'
MIXED, SYNONYM, READER = 'Dtb_Test_Seen_Mixed', 'dtb_test_seen_synonym', 'dtb_test_seen_reader'
#: Letters that each database, and Python, lowers in its own way; and signs that part names elsewhere
LETTERS, SIGNS = 'Dtb_Test_Seen_ÜİΣ', 'Dtb Test.Seen, x'
LONG = 'dtb_test_seen_' + 'of_a_name_that_postgresql_cuts_' * 2  # 76 bytes, of which it keeps 63
SEQUENCE = 'dtb_test_seen_numbers'
RULE, OTHER = 'dtb_test_seen_rule', 'dtb_test_other' if ON == 'oracle' else 'dtb_test_seen_other'

#: A view of MySQL and MariaDB may name no variable, so a function reads it there
ASKS = f'tenant = {make_url(URLS[0]).database}.{WHO_ASKS}()' if ON_MYSQL else f'tenant = {WHO[ON][1]}'
#: What answers everybody alike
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
    *(
        f'DROP VIEW IF EXISTS {each}'
        for each in (quoted(MIXED), quoted(TWICE), quoted(LETTERS), quoted(SIGNS), FIRST, OVER, MINE, PLAIN)
    ),
    *[f'DROP VIEW IF EXISTS {LONG}', f'DROP SEQUENCE IF EXISTS {SEQUENCE}'] * (ON == 'postgresql'),
    *[f'DROP SEQUENCE IF EXISTS {SEQUENCE}'] * (ON == 'mariadb'),
    *[f'DROP SYNONYM IF EXISTS {SYNONYM}'] * (_ON_MSSQL or _ON_ORACLE),
    *[f'DROP SECURITY POLICY IF EXISTS {RULE}s', f'DROP FUNCTION IF EXISTS {RULE}'] * _ON_MSSQL,
    *(f'DROP TABLE IF EXISTS {each}' for each in (ROWS, HELD, quoted(QUOTED), quoted(LETTERS), quoted(SIGNS))),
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


def beside_a_text(name: str) -> Any:
    written = text(f"SELECT s.id, s.tenant FROM {name} s WHERE 'x' <> '{MINE}'")  # noqa: S608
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
        'a quoted name of double signs': Case(TWICE, (view(quoted(TWICE), where=where),)),
        'a quoted name of other letters': Case(LETTERS, (view(quoted(LETTERS), where=where),)),
        'a quoted name with a point, a comma and a space': Case(SIGNS, (view(quoted(SIGNS), where=where),)),
        'a name of another start': Case(FIRST, (view(FIRST, where=where),)),
        'SQL text over it': Case(name, (made,), in_text),
        'a limit that reads it': Case(name, (made,), in_a_limit=True),
    }


ASKING = forms(MINE, ASKS)
if ON == 'postgresql':
    ASKING['a name too long'] = Case(LONG, (view(LONG, where=ASKS),))
#: Where a table may stand in SQL text beside ``ROWS``, of which each takes the rows that ``{0}`` shows
PLACES = {
    'after a comma': 'SELECT s.id, s.tenant FROM {1} s, {0} t WHERE s.id = t.id',
    'after a join': 'SELECT s.id, s.tenant FROM {1} s JOIN {0} t ON s.id = t.id',
    'after a join in parentheses': 'SELECT s.id, s.tenant FROM ({1} s CROSS JOIN {1} u) JOIN {0} t ON s.id = t.id AND u.id = t.id',
    'in an EXISTS': 'SELECT s.id, s.tenant FROM {1} s WHERE EXISTS (SELECT 1 FROM {0} t WHERE s.id = t.id)',
    'in a value': 'SELECT s.id, s.tenant FROM {1} s WHERE (SELECT count(*) FROM {0} t WHERE s.id = t.id) = 1',
    'in a union': 'SELECT s.id, s.tenant FROM {1} s WHERE 1 = 0 UNION ALL SELECT t.id, t.tenant FROM {0} t',
    'in a query in a query': 'SELECT q.id, q.tenant FROM (SELECT p.id, p.tenant FROM (SELECT * FROM {0}) p) q',
}
if ON != 'mssql':  # which takes no WITH in a subquery
    PLACES |= {
        'in a WITH': 'WITH a AS (SELECT * FROM {1}), b AS (SELECT * FROM {0}) SELECT a.id, a.tenant FROM a JOIN b ON a.id = b.id',
        'in the WITH that takes its name': 'WITH {0} AS (SELECT * FROM {1}), b AS (SELECT * FROM {0}) SELECT id, tenant FROM b',
    }


def in_place(written: str) -> Callable[[str], Any]:
    return lambda name: text(written.format(name, ROWS)).columns(id=Integer, tenant=Integer).subquery('written')


_of_names = PLACES.pop('in the WITH that takes its name', None)
ASKING |= {
    f'SQL text, {where}': Case(MINE, (view(MINE, where=ASKS),), in_place(each)) for where, each in PLACES.items()
}
if ON in ('sqlite', 'mssql'):
    ASKING['SQL text with its name in brackets'] = ASKING['SQL text over it']._replace(
        source=lambda name: in_text(f'[{name}]')
    )
TABLES = {
    'a table': Case(ROWS, ()),
    'its alias': Case(ROWS, (), lambda name: named(name).alias('x')),
    'a quoted name': Case(QUOTED, rows(quoted(QUOTED))),
    'SQL text over it': Case(ROWS, (), in_text),
    "SQL text with a view's name as a value": Case(ROWS, (view(MINE, where=ASKS),), beside_a_text),
    'a limit that reads another': Case(HELD, rows(HELD), in_a_limit=True),
    'a quoted name of other letters': Case(LETTERS, rows(quoted(LETTERS))),
    'a quoted name with a point, a comma and a space': Case(SIGNS, rows(quoted(SIGNS))),
} | {f'SQL text, {where}': Case(HELD, rows(HELD), in_place(each)) for where, each in PLACES.items()}
if _of_names:
    TABLES["SQL text with a view's name for a query of its own"] = Case(
        MINE, (view(MINE, where=ASKS),), in_place(_of_names)
    )
#: What is no plain table, though it asks nobody
NO_TABLES = {'a view': Case(PLAIN, (view(PLAIN),))}
if ON == 'postgresql':  # of rows that a program writes, as a second server is not to be had here
    _server = (
        'CREATE EXTENSION IF NOT EXISTS file_fdw',
        'CREATE SERVER dtb_test_seen_server FOREIGN DATA WRAPPER file_fdw',
    )
    _written = "OPTIONS (program 'printf \"1,1\\n2,2\\n3,2\\n\"', format 'csv')"
    _foreign = f'CREATE FOREIGN TABLE {HELD} (id integer, tenant integer) SERVER dtb_test_seen_server {_written}'
    NO_TABLES['a foreign table'] = Case(HELD, (*_server, _foreign))
    _below = f'CREATE FOREIGN TABLE {HELD}_below'
    _parted = f'CREATE TABLE {HELD} (id integer, tenant integer) PARTITION BY LIST (tenant)'
    _part = f'CREATE TABLE {HELD}_part PARTITION OF {HELD} DEFAULT PARTITION BY LIST (tenant)'
    _of_the_part = f'{_below} PARTITION OF {HELD}_part DEFAULT SERVER dtb_test_seen_server {_written}'
    _heir = f'{_below} () INHERITS ({HELD}) SERVER dtb_test_seen_server {_written}'
    NO_TABLES['a table over a foreign partition'] = Case(HELD, (*_server, _parted, _part, _of_the_part))
    NO_TABLES['a table with a foreign heir'] = Case(
        HELD, (*_server, f'CREATE TABLE {HELD} (id integer, tenant integer)', _heir)
    )
if ON != 'mssql':  # whose temporary tables have a sign that the library does not read
    _kind, _ends = ('GLOBAL TEMPORARY', 'ON COMMIT DELETE ROWS') if ON == 'oracle' else ('TEMPORARY', '')
    _made, *_filled = rows(HELD)
    NO_TABLES['a temporary table'] = Case(HELD, (f'{_made.replace("TABLE", f"{_kind} TABLE", 1)} {_ends}', *_filled))
#: What a statement can read as a table and is of no kind the library knows
NO_KIND = {
    'postgresql': (SEQUENCE, f'CREATE SEQUENCE {SEQUENCE}'),
    'mariadb': (SEQUENCE, f'CREATE SEQUENCE {SEQUENCE}'),
    'sqlite': ('pragma_encoding',),
}.get(ON)
if NO_KIND:
    _one = ' UNION ALL '.join(f'SELECT {each} AS tenant FROM {{0}} k' for each in ('1 AS id, 1', '2, 2', '3, 2'))  # noqa: S608
    NO_TABLES['what is of another kind'] = Case(NO_KIND[0], NO_KIND[1:], in_place(_one))
if POLICY:
    _held = (*rows(HELD), *POLICY)
    _invoker = 'WITH (security_invoker = true)' if ON == 'postgresql' else ''  # else its owner's rows, a superuser's
    ASKING['a row policy'] = Case(HELD, (*_held, *as_the_app(HELD)))
    ASKING['a view over a row policy'] = Case(OVER, (*_held, view(OVER, HELD, given=_invoker), *as_the_app(HELD, OVER)))
    if ON != 'postgresql':
        synonym = f'CREATE SYNONYM {SYNONYM} FOR '
        ASKING['a synonym of a view'] = Case(SYNONYM, (view(MINE, where=ASKS), synonym + MINE))
        ASKING['a synonym of a row policy'] = Case(SYNONYM, (*_held, synonym + HELD))
        NO_TABLES['a synonym'] = Case(SYNONYM, (synonym + ROWS,))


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


@pytest.mark.parametrize('case', TABLES.values(), ids=TABLES)
async def test_a_table_keeps_its_cache(db: Database, case: Case, caplog: pytest.LogCaptureFixture):
    """PRD-C15: catches a guard that takes a plain table for more: the second request then counts and lists again."""
    await db.run(*case.made)
    table = table_of(*case.read())
    assert [await db.ask(table), await db.ask(table)] == [ALL, ALL]
    assert len(db.sent) == 1, db.sent  # the page
    assert told(caplog) == []


@pytest.mark.parametrize('case', NO_TABLES.values(), ids=NO_TABLES)
async def test_what_is_no_table_keeps_nothing_without_a_namespace(
    db: Database, case: Case, caplog: pytest.LogCaptureFixture
):
    """PRD-C15: a view or a synonym is not followed to what it reads. Catches one kept, and a line in the log without
    the name and the way back, which is tried here."""
    await db.run(*case.made)
    table = table_of(*case.read())
    assert [await db.ask(table), await db.ask(table)] == [ALL, ALL]
    assert len(db.sent) > 1, 'the total and the list were kept'
    assert [case.name in each and 'cache_namespace' in each for each in told(caplog)] == [True], told(caplog)
    assert ['GRANT VIEW DEFINITION' in each for each in told(caplog)] == [_ON_MSSQL]
    assert [await db.ask(table, cache_namespace='app') for _ in 'ab'] == [ALL, ALL]
    assert len(db.sent) == 1, db.sent  # the page


@pytest.fixture
def other_schema() -> Iterator[tuple[str, ...]]:
    """What makes the schema ``OTHER`` with a table and, in it, a view that asks, by the name of a table here."""
    twin, held = f'{OTHER}.{ROWS}', f'{OTHER}.{HELD}'
    if not _ON_ORACLE:
        made = f'CREATE {"DATABASE" if ON_MYSQL else "SCHEMA"} {OTHER}'
        made = f"ATTACH ':memory:' AS {OTHER}" if ON == 'sqlite' else made
        # a view of an attached database names its own tables without the database
        yield made, *rows(held), view(twin, HELD if ON == 'sqlite' else held, ASKS)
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


async def test_a_name_in_two_schemas_is_asked_of_each(
    db: Database, other_schema: tuple[str, ...], caplog: pytest.LogCaptureFixture
):
    """PRD-C15: one name, of a view that asks in another schema and of a table in the default one. Catches a question by
    the name alone, which shares the one's total or keeps nothing of the other."""
    await db.run(*other_schema)
    here = db.connection.dialect.default_schema_name
    asks, alike, answers = table_of(named(ROWS, OTHER)), table_of(named(ROWS, here)), []
    if not _ON_ORACLE:  # whose user may read the view alone there
        held = table_of(named(HELD, OTHER))
        assert [await db.ask(held), await db.ask(held)] == [ALL, ALL]
        assert len(db.sent) == 1, db.sent  # the page
    for u in (1, 2):
        await db.become(u)
        answers.append((await db.ask(asks), await db.ask(alike)))
    assert answers == [(RIGHT[1], ALL), (RIGHT[2], ALL)]
    assert len(db.sent) == 1, db.sent  # the page
    assert len(told(caplog)) == 1, told(caplog)


@pytest.mark.skipif(ON == 'sqlite', reason='a connection has one order in which it looks for a name there')
async def test_a_bare_name_that_two_schemas_hold_keeps_nothing(db: Database, caplog: pytest.LogCaptureFixture):
    """PRD-C15: which of two tables a name without a schema reads is the connection's state (a ``search_path``, a ``USE``),
    which one pool may set for each tenant. Catches one tenant's total and list shown to the next, and a line in the log
    that does not say to name the schema."""
    if _ON_ORACLE:
        pytest.skip('the other schema is of another user there, who makes no table for this one')
    twin = f'{OTHER}.{ROWS}'
    await db.run(
        f'CREATE {"DATABASE" if ON_MYSQL else "SCHEMA"} {OTHER}',
        *rows(twin),
        f'DELETE FROM {twin} WHERE id = 1',  # noqa: S608
    )
    table = table_of(named(ROWS))
    here = make_url(URLS[0]).database if ON_MYSQL else db.connection.dialect.default_schema_name
    answers = [await db.ask(table)]
    if not _ON_MSSQL:  # where a user's default schema is no state of the session
        await db.run(f'USE {OTHER}' if ON_MYSQL or ON == 'duckdb' else f'SET search_path = {OTHER}')
        answers.append(await db.ask(table))
        await db.run(f'USE {here}' if ON_MYSQL or ON == 'duckdb' else f'SET search_path = {here}')
        assert answers.pop() == (2, ['2'], [2, 3])
    answers.append(await db.ask(table))
    assert answers == [ALL, ALL]
    assert len(db.sent) > 1, 'the total and the list were kept'
    assert ['name the schema' in each for each in told(caplog)] == [True], told(caplog)


async def test_a_name_that_was_not_there_is_no_table(db: Database):
    """PRD-C15: a request that fails, as its view is not made yet, as during a deployment, and the next ones, once it is.
    Catches what was not found taken for a plain table, for five minutes."""
    table, answers = table_of(named(MINE)), []
    with pytest.raises(DBAPIError):
        await db.ask(table)
    await done(db.connection.rollback())
    await db.run(*ANEW, view(MINE, where=ASKS))
    for u in (1, 2):
        await db.become(u)
        answers.append(await db.ask(table))
    assert answers == [RIGHT[1], RIGHT[2]]


@pytest.mark.skipif(ON != 'sqlite', reason='the library reads the names, not the database')
@pytest.mark.parametrize('real', ['seen_other', 'seen.other'])
@pytest.mark.parametrize('written', ['mine', None], ids=['a schema', 'no schema'])
async def test_a_translated_schema_is_asked_by_its_own_name(db: Database, real: str, written: str | None):
    """PRD-C15: catches a view in a schema that a ``schema_translate_map`` names, taken for a table, as for the one of its
    name in the default schema."""
    await db.run(f'ATTACH \':memory:\' AS "{real}"', *rows(f'"{real}".{HELD}'))
    await db.run(view(f'"{real}".{ROWS}', HELD, ASKS))
    await done(db.connection.execution_options(schema_translate_map={written: real}))
    table, answers = table_of(named(ROWS, written)), []
    for u in (1, 2):
        await db.become(u)
        answers.append(await db.ask(table))
    assert answers == [RIGHT[1], RIGHT[2]]


@pytest.mark.skipif(ON != 'sqlite', reason='elsewhere a name without a schema is found in another way')
@pytest.mark.parametrize('schema', ['temp', 'main'])
async def test_a_name_in_several_databases_of_sqlite_is_the_one_sqlite_reads(db: Database, schema: str):
    """PRD-C15: SQLite looks for a bare name among the temporary ones, then in the main database, then in one attached.
    Catches a view that hides a table, or that a table elsewhere has the name of, taken for that table."""
    table, view_of_it = ('main', 'temp') if schema == 'temp' else ('zoo', 'main')
    await db.run("ATTACH ':memory:' AS zoo", *rows(f'{table}.{MIXED}'), view(f'{view_of_it}.{MIXED}', ROWS, ASKS))
    asked, answers = table_of(named(MIXED)), []
    for u in (1, 2):
        await db.become(u)
        answers.append(await db.ask(asked))
    await db.run(f'DROP VIEW {view_of_it}.{MIXED}', f'DROP TABLE {table}.{MIXED}')
    assert answers == [RIGHT[1], RIGHT[2]]


@pytest.mark.skipif(ON != 'sqlite', reason='the library keeps the names, not the database')
async def test_the_names_known_do_not_grow_for_ever(db: Database, monkeypatch: pytest.MonkeyPatch):
    """PRD-C15: an app with ever new names, as a schema for each tenant. Catches a memory that only grows: past its bound
    all are forgotten, and a table is asked for anew."""
    monkeypatch.setattr(catalogue, '_MOST_KNOWN', 2)
    await db.run(*rows(HELD))
    alone, again = await db.alone(HELD), []
    await db.ask(table_of(named(HELD)))
    for name in (ROWS, ROWS.upper(), ROWS.title()):
        await db.ask(table_of(in_text(name)))
    for _ in 'ab':
        await db.ask(table_of(named(HELD)))
        again.append(len(db.sent) > len(alone))
    assert again == [True, False]


async def test_a_name_is_asked_again_after_five_minutes(db: Database, monkeypatch: pytest.MonkeyPatch):
    """PRD-C15: a policy may be made while the app runs. Catches a table that is asked for once and never again, and one
    asked for on each request."""
    passed, now = [0], time.monotonic
    monkeypatch.setattr(time, 'monotonic', lambda: now() + passed[0])
    alone, asked = await db.alone(ROWS), []
    for passed[0] in (0, 290, 310, 590):
        await db.ask(table_of(named(ROWS)))  # another table, whose caches are empty
        asked.append(len(db.sent) > len(alone))
    assert asked == [True, False, True, False]


async def test_under_a_namespace_nothing_is_asked_and_the_cache_is_used(db: Database):
    """PRD-C15: catches the remedy taken away, by a question or by a cache unused in spite of it."""
    await db.run(view(MINE, where=ASKS))
    await db.become(1)
    alone, table = await db.alone(MINE), table_of(named(MINE))
    await db.ask(table, cache_namespace='app:1')
    assert db.sent == alone
    assert await db.ask(table, cache_namespace='app:1') == RIGHT[1]
    assert len(db.sent) == 1, db.sent  # the page


@pytest.mark.parametrize(('name', 'where'), [(MINE, ASKS), (ROWS, None)], ids=['a view', 'a table'])
async def test_the_catalogue_is_asked_once_for_a_name_and_only_for_a_cache(db: Database, name: str, where: str | None):
    """PRD-C15: catches a question on every request, for each table over one name, or for a table without a cache."""
    await db.run(*[] if where is None else [view(name, where=where)])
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
    alone, table, totals = await db.alone(ROWS), table_of(named(ROWS)), []
    for key in (4, 5):
        await db.run(f"INSERT INTO {ROWS} VALUES ({key}, 2, 'seen')")  # noqa: S608
        db.allowed = alone
        totals.append((await db.ask(table))[0])
        db.allowed = None
    assert totals == [4, 5]
    assert (await db.own(named(ROWS)))[0] == 5
    assert [ROWS in each for each in told(caplog)] == [True], told(caplog)


@pytest.mark.skipif(not ON_MYSQL, reason='a user who may read a view alone needs a login of its own')
async def test_a_view_over_what_the_user_may_not_see_shares_nothing(db: Database, way: str):
    """PRD-C15: a user with a right to one view alone, over another that asks. The database hides that one. Catches it
    taken for a table."""
    password = make_url(URLS[0]).password
    await db.run(view(MINE, where=ASKS), view(OVER, MINE), f"CREATE USER {READER} IDENTIFIED BY '{password}'")
    await db.run(f'GRANT SELECT, SHOW VIEW ON {OVER} TO {READER}')
    await done(db.connection.commit())
    table, answers = table_of(named(OVER)), []
    async with opened_as(way, READER) as asker:
        for u in (1, 2):
            await asker.become(u)
            answers.append(await asker.ask(table))
    assert answers == [RIGHT[1], RIGHT[2]]


@pytest.mark.skipif(not _ON_MSSQL, reason='elsewhere a name of three is of the same database')
async def test_a_table_of_another_database_keeps_nothing(db: Database, caplog: pytest.LogCaptureFixture):
    """PRD-C15: SQL Server's catalogue tells of one database alone. Catches another's table taken for a plain one, by
    any way to name it, and one of this database, named in full, that keeps no cache."""
    here = quoted(str(make_url(URLS[0]).database))
    named_so = ('master.dbo.spt_values', 1), ('master..spt_values', 1), (f'{here}.dbo.{ROWS}', 0)
    for number, (written, databases) in enumerate(named_so):
        caplog.clear()
        columns = 'number id, status tenant' if databases else 'id, tenant'
        some = "WHERE type = 'P' AND number < 3" if databases else ''
        asked = text(f'SELECT {columns} FROM {written} {some}').columns(id=Integer, tenant=Integer)  # noqa: S608
        table = table_of(asked.subquery(f'written_{number}'))  # a line in the log is told once for each name
        assert [(await db.ask(table))[0] for _ in 'ab'] == [3, 3]
        assert ['another database' in each for each in told(caplog)] == [True] * databases, told(caplog)
        assert (len(db.sent) == 1) == (not databases), db.sent


@pytest.mark.skipif(not _ON_MSSQL, reason='elsewhere a name of three is of the same database')
@pytest.mark.parametrize('kept', [True, False], ids=['a schema', 'a schema of another database'])
async def test_a_translated_schema_may_name_another_database(
    db: Database, kept: bool, caplog: pytest.LogCaptureFixture
):
    """PRD-C15: catches a table of another database that only the ``schema_translate_map`` names, taken for a plain one,
    and the map's own name for a schema taken for a database."""
    keys = (
        SQLColumn('id' if kept else 'number', Integer, key='id'),
        SQLColumn('tenant' if kept else 'status', Integer, key='tenant'),
    )
    name = ROWS if kept else 'spt_values'
    source = Table(name, MetaData(), *keys, SQLColumn('kind' if kept else 'type', String(9), key='kind'), schema='mine')
    table = table_of(source, None if kept else (source.c.kind == 'P') & (source.c.id < 3))
    await done(db.connection.execution_options(schema_translate_map={'mine': 'dbo' if kept else 'master.dbo'}))
    assert [(await db.ask(table))[0] for _ in 'ab'] == [3, 3]
    assert ['another database' in each for each in told(caplog)] == [True] * (not kept), told(caplog)
    assert (len(db.sent) == 1) == kept, db.sent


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
    assert all("cache_namespace=f'app:{tenant}'" in each for each in told(caplog)), told(caplog)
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
@pytest.mark.parametrize('asks', [True, False], ids=['a view that asks', 'a table'])
def test_a_django_table_keeps_the_cache_of_a_table_alone(django_configured: None, asks: bool):
    """PRD-C15, PRD-J1: catches one user's total and list shown to the next through a model over a view, and a cache
    that Django's quoted names keep out for good."""
    from django.db import connection
    from django.db import models

    name = MINE if asks else ROWS
    meta = type('Meta', (), {'app_label': 'dtb_test_dj', 'managed': False, 'db_table': name})
    fields = {'id': models.IntegerField(primary_key=True), 'tenant': models.IntegerField()}
    model: Any = type(f'Seen{asks}', (models.Model,), {'__module__': __name__, 'Meta': meta, **fields})
    store, columns, answers = Store(), [Column('id'), Column('tenant', options=True)], []
    table = django_table(model, columns, total_cache=store, options_cache=OptionsCache(600))
    with connection.cursor() as cursor:
        for each in (*ANEW, *[view(MINE, where=ASKS)] * asks):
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
