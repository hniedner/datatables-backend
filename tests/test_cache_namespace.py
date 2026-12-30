"""A cache keeps something only under a ``cache_namespace``, by which the app says whose data it is (PRD-C15). Every way
that is known to have shared one user's total and option list with another in 2.8.3, or in a repair of it, shares nothing
without a name: views, row policies, foreign tables, names that a database reads in its own way, SQL that hides a table.
Through ``fetch_sync`` and ``fetch``, on SQLite and on the database of DTB_SQL_URL, against the database's own answer.

It owns what is named ``dtb_test_seen_...``, and the view ``x_dtb_test_seen``, dropped before and after each test, also a
schema (a database on MySQL and MariaDB) and a role (PostgreSQL, never committed). On Oracle the user needs EXECUTE on
DBMS_RLS for the row policy.
"""

from collections.abc import AsyncIterator
from collections.abc import Callable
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
from sqlalchemy.exc import DBAPIError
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
MINE, PLAIN, OVER, QUOTED = 'dtb_test_seen_mine', 'dtb_test_seen_plain', 'dtb_test_seen_over', 'Dtb_Test_Seen_Table'
#: Whose signs are in quotes, some of them twice, and one that starts like no other here
TWICE, FIRST = 'DDtb_Test_Seen_OF' + '"' * (ON != 'oracle') + ']' * (ON == 'mssql') + 'BoSS', 'x_dtb_test_seen'
MIXED, SYNONYM = 'Dtb_Test_Seen_Mixed', 'dtb_test_seen_synonym'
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
    'after a query in parentheses': 'SELECT s.id, s.tenant FROM {1} s JOIN ((SELECT id FROM {1}) a JOIN {0} t ON a.id = t.id) ON s.id = t.id',
    'in a query in a query': 'SELECT q.id, q.tenant FROM (SELECT p.id, p.tenant FROM (SELECT * FROM {0}) p) q',
}
if ON not in ('mssql', 'oracle'):  # where it is a word of SQL
    PLACES['after an alias minus'] = 'SELECT minus.id, minus.tenant FROM {1} minus JOIN {0} t ON minus.id = t.id'
if ON == 'postgresql':
    PLACES['in an array'] = (
        'SELECT s.id, s.tenant FROM {1} s WHERE s.id = ANY(ARRAY(SELECT id FROM {0}) || ARRAY[(SELECT min(id) FROM {0})])'
    )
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
if _ON_ORACLE:  # which hides from an app's user what may show two users two things
    NO_TABLES |= {f'plain, {name}': case for name, case in TABLES.items() if case.name != MINE}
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
    # as the extension anon, which is not to be had here, labels the column tenant
    _label = f"'{HELD}'::regclass, 'pg_class'::regclass, 2, 'anon', 'MASKED WITH VALUE NULL'"
    _labelled = f'INSERT INTO pg_seclabel VALUES ({_label})'  # noqa: S608
    NO_TABLES['a table with a masked column'] = Case(HELD, (*rows(HELD), _labelled))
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


#: Every case, a plain table too: only the app knows that all may see the same
CASES = ASKING | {f'nobody asked, {name}': case for name, case in (TABLES | NO_TABLES).items()}


@pytest.mark.parametrize('case', CASES.values(), ids=CASES)
async def test_without_a_name_nothing_is_kept(db: Database, case: Case, caplog: pytest.LogCaptureFixture):
    """PRD-C15: catches one user's total and list shown to the next, a cache asked or filled, a statement of the
    library's own, and a cache that keeps nothing without a word on the way back."""
    await db.run(*case.made)
    source, limit = case.read()
    table, uncached, shown_to = table_of(source, limit), table_of(source, limit, kept=False), []
    for u in (1, 2, 1):
        await db.become(u)
        right = await db.own(source, limit)
        assert await db.ask(uncached) == right
        alone = list(db.sent)
        assert await db.ask(table) == right
        assert db.sent == alone
        shown_to.append(right)
    if case in ASKING.values():
        assert shown_to == [RIGHT[1], RIGHT[2], RIGHT[1]]  # or the case has come apart from this database
    assert ["cache_namespace=f'app:{tenant}'" in each for each in told(caplog)] == [True], told(caplog)


@pytest.mark.parametrize('case', ASKING.values(), ids=ASKING)
async def test_a_name_with_the_tenant_keeps_each_tenants_own(
    db: Database, case: Case, caplog: pytest.LogCaptureFixture
):
    """PRD-C15, the first right example of docs/usage.md: catches the way back taken away, and one tenant's total shown to
    the other under a name each."""
    await db.run(*case.made)
    table, answers = table_of(*case.read()), []
    for u in (1, 2, 1, 2):
        await db.become(u)
        answers.append(await db.ask(table, cache_namespace=f'app:{u}'))
    assert answers == [RIGHT[1], RIGHT[2]] * 2
    assert len(db.sent) == 1, db.sent  # the page
    assert told(caplog) == []


async def test_one_name_is_right_beside_a_scope_and_wrong_where_the_database_decides(db: Database):
    """PRD-C15, the other two examples of docs/usage.md. The wrong one is today's result: the second tenant is shown the
    first one's total and list, over rows that are right. Catches the guide's warning going wrong."""
    await db.run(view(MINE, where=ASKS))
    source = named(ROWS)
    scoped, asking = table_of(source), table_of(named(MINE))
    right, wrong = [], []
    for u in (1, 2):
        await db.become(u)
        right.append(await db.ask(scoped, cache_namespace='app', scope=source.c.tenant == u))
        wrong.append(await db.ask(asking, cache_namespace='app'))
    assert right == [RIGHT[1], RIGHT[2]]
    assert wrong == [RIGHT[1], (*RIGHT[1][:2], RIGHT[2][2])]


@pytest.mark.skipif(ON not in ('postgresql', 'mysql', 'mariadb', 'duckdb'), reason='no schema for a session there')
async def test_a_schema_that_the_session_chooses_shares_nothing(db: Database):
    """PRD-C15: a schema for each tenant, by the ``search_path`` or ``USE``, behind one table without a schema. Catches one
    tenant's total and list shown to the next, and lost under a name each."""
    twin, use = f'{OTHER}.{ROWS}', 'SET search_path = {}' if ON == 'postgresql' else 'USE {}'
    made = f'CREATE {"DATABASE" if ON_MYSQL else "SCHEMA"} {OTHER}'
    await db.run(made, *rows(twin), f'DELETE FROM {twin} WHERE id = 1')  # noqa: S608
    here = make_url(URLS[0]).database if ON_MYSQL else db.connection.dialect.default_schema_name
    table, unnamed, by_name = table_of(named(ROWS)), [], []
    for schema in (here, OTHER, here, OTHER):
        await db.run(use.format(schema))
        unnamed.append(await db.ask(table))
        by_name.append(await db.ask(table, cache_namespace=f'app:{schema}'))
    await db.run(use.format(here))
    assert unnamed == by_name == [ALL, (2, ['2'], [2, 3])] * 2


async def test_a_view_that_was_not_there_shares_nothing(db: Database):
    """PRD-C15: a request that fails, as its view is not made yet, as during a deployment, and the next ones, once it is.
    Catches something learnt from the first."""
    table, answers = table_of(named(MINE)), []
    with pytest.raises(DBAPIError):
        await db.ask(table)
    await done(db.connection.rollback())
    await db.run(*ANEW, view(MINE, where=ASKS))
    for u in (1, 2):
        await db.become(u)
        answers.append(await db.ask(table))
    assert answers == [RIGHT[1], RIGHT[2]]


@pytest.mark.skipif(DJANGO_VENDOR != ON, reason='Django does not connect to this database with its driver')
@pytest.mark.parametrize('by_name', [True, False], ids=['a name each', 'no name'])
def test_a_django_table_keeps_a_cache_under_a_name_alone(django_configured: None, by_name: bool):
    """PRD-C15, PRD-J1: catches one user's total and list shown to the next through a model over a view, and a cache
    unused under a name."""
    from django.db import connection
    from django.db import models

    meta = type('Meta', (), {'app_label': 'dtb_test_dj', 'managed': False, 'db_table': MINE})
    fields = {'id': models.IntegerField(primary_key=True), 'tenant': models.IntegerField()}
    model: Any = type(f'Seen{by_name}', (models.Model,), {'__module__': __name__, 'Meta': meta, **fields})
    store, columns, answers = Store(), [Column('id'), Column('tenant', options=True)], []
    table = django_table(model, columns, total_cache=store, options_cache=OptionsCache(600))
    with connection.cursor() as cursor:
        for each in (*ANEW, view(MINE, where=ASKS)):
            cursor.execute(each)
        for u in (1, 2):
            if ON == 'sqlite':
                connection.connection.create_function('dtb_who', 0, lambda u=u: u)
            else:
                cursor.execute(WHO[ON][0].format(u=u))
            answers.append(
                shown(table.fetch_sync(WHOLE, model.objects.all(), cache_namespace=f'app:{u}' if by_name else None))
            )
        for each in DROPS:
            cursor.execute(each)
    assert answers == [RIGHT[1], RIGHT[2]]
    assert store.puts == (2 if by_name else 0)
