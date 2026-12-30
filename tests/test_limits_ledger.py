"""The ways in which a limit of a `SQLTable` was found to show a row or a count it leaves out (PRD-F31), up to 2.8.2,
each asked again: two users in turn, through one total and one options
cache, as the base filter and as the scope, and beside a table's child texts. The answer is the database's own to each
limit alone, read by SQLAlchemy without its cache of statements; a limit may also be refused. It runs on SQLite and on
the database of DTB_SQL_URL. Those that need a session's setting, a type of the app's, a vector or another source are
tests/test_sql_scope.py's (PRD-C15, PRD-F49).
"""

from collections import Counter
from collections.abc import Callable
from collections.abc import Iterator
from contextlib import contextmanager
from contextlib import suppress
from random import Random
import re
from typing import Any
from typing import NamedTuple

import pytest
from sqlalchemy import Boolean
from sqlalchemy import Column as SQLColumn
from sqlalchemy import Connection
from sqlalchemy import Integer
from sqlalchemy import MetaData
from sqlalchemy import String
from sqlalchemy import Table
from sqlalchemy import TypeDecorator
from sqlalchemy import and_
from sqlalchemy import bindparam
from sqlalchemy import cast
from sqlalchemy import column as sql_column
from sqlalchemy import event
from sqlalchemy import exists
from sqlalchemy import func
from sqlalchemy import literal
from sqlalchemy import literal_column
from sqlalchemy import not_
from sqlalchemy import or_
from sqlalchemy import select
from sqlalchemy import text
from sqlalchemy import true
from sqlalchemy import type_coerce
from sqlalchemy.exc import DatabaseError
from sqlalchemy.exc import StatementError
from sqlalchemy.orm import aliased

from datatables_backend import Column
from datatables_backend import DTResponse
from datatables_backend import FullTextSearch
from datatables_backend import OptionsCache
from datatables_backend import SchemaError
from datatables_backend import TotalCache
from datatables_backend._sqlalchemy.sent import written_out
from datatables_backend.sqlalchemy import ChildText
from datatables_backend.sqlalchemy import SQLTable

from .conftest import OLD_NAMES
from .conftest import request
from .limit_kinds import SIX_ROWS
from .test_limits_sql import EitherOwner
from .test_limits_sql import Hidden
from .test_limits_sql import Leg
from .test_limits_sql import Reader
from .test_limits_sql import Sharing
from .test_limits_sql import chunks
from .test_limits_sql import docs
from .test_limits_sql import filled
from .test_limits_sql import leg as leg  # noqa: PLC0414  # the fixture, for this module
from .test_limits_sql import shares
from .test_limits_sql import store_of
from .test_limits_sql import users

SEEDS = [0, 7, 14, 33, 58]
_OF: Any = docs.c
_OPEN = 'tenant = {u} OR owner = 3'

type Written = Callable[[int], Any]


class Found(NamedTuple):
    """A find: what the base filter and the scope of the user ``u`` (1 or 2) are, and whether they are refused now."""

    base: Written
    scope: Written
    refused: bool = False


def _tenant(u: int) -> Any:
    return _OF.tenant == u


def _pinned(_u: int) -> Any:
    return _OF.owner <= 2


def _only(u: Any) -> Any:
    return aliased(Reader, select(Reader).where(Reader.user_id == u).subquery())


def _joined(u: Any) -> Any:
    only = _only(u)
    return _OF.id.in_(select(Sharing.shared_id).join(only, only.user_id == Sharing.reader))


def _conditioned(u: Any) -> Any:
    return _OF.id.in_(select(Sharing.shared_id).join(Sharing.user.and_(Reader.user_id == u)))


def _unread(u: int) -> Any:
    """The rows without a chunk of an author of the realm, by a subquery over the chunks and another table."""
    author = users.alias()
    return _OF.id.not_in(select(chunks.c.doc_id).where(chunks.c.author == author.c.user_id, author.c.realm == u))


def _tied_to_nothing(u: int) -> Any:
    twin = chunks.alias()
    words = select(chunks.c.body).where(chunks.c.author == u, chunks.c.doc_id == _OF.id)
    return _OF.id.not_in(select(twin.c.doc_id).where(twin.c.doc_id == _OF.id, twin.c.body.in_(words)))


def _default(u: int) -> Any:
    twin = docs.alias()
    mine = select(shares.c.shared_id).where(shares.c.reader == bindparam('me')).params(me=3)
    return _OF.id.in_(select(twin.c.id).where(twin.c.id.in_(mine)).params(me=u))


def _of_shares(condition: Any) -> Any:
    read = select(shares.c.shared_id).where(condition, shares.c.level > 0).distinct().subquery('read')
    return read.c.shared_id == _OF.id


def _cte(name: str | None) -> Written:
    def written(u: int) -> Any:
        read = select(shares.c.shared_id).where(shares.c.reader == u).cte(name)
        return _OF.id.in_(select(read.c.shared_id))

    return written


#: The finds, by the name the notes of the check have for them
FOUND: dict[str, Found] = {
    # two limits side by side
    'S1: text with an OR beside a limit': Found(_pinned, lambda u: text(_OPEN.format(u=u))),
    'S1: a literal column': Found(_pinned, lambda u: literal_column(_OPEN.format(u=u), Boolean)),
    'S1: an own construct': Found(_tenant, lambda u: EitherOwner(_OF.owner)),
    'S1: an own operator': Found(_pinned, lambda u: _tenant(u).op('OR', precedence=20, return_type=Boolean())(_OF.owner == 3)),
    'V1: one name in two limits': Found(
        lambda u: text('owner <= :id').bindparams(id=2), lambda u: text('tenant = :id').bindparams(id=u + 2), refused=True),
    'reads: two names the other way round': Found(
        lambda u: text('tenant = :a OR owner = :b').bindparams(a=u, b=3 - u), _pinned),
    'V1: one name for one value': Found(lambda u: _OF.owner <= bindparam('id', u), lambda u: _OF.tenant == bindparam('id', u)),
    'round 2: a name inside any()': Found(
        lambda u: _OF.owner <= bindparam('id', 3),
        lambda u: _OF.id.in_(select(Sharing.shared_id).where(Sharing.user.has(Reader.user_id == bindparam('id', u)))), refused=True),
    'round 3: a name in a join': Found(
        lambda u: _conditioned(bindparam('id', 3)), lambda u: _conditioned(bindparam('id', u)), refused=True),
    'round 3: a name in a joined class': Found(
        lambda u: _joined(bindparam('id', 3)), lambda u: _joined(bindparam('id', u)), refused=True),
    'round 3: a name in both kinds of join': Found(
        lambda u: _conditioned(bindparam('id', 3)), lambda u: _joined(bindparam('id', u)), refused=True),
    # inside one limit
    'V2: text with an OR in an and_()': Found(_pinned, lambda u: and_(text(_OPEN.format(u=u)), _OF.pinned), refused=True),
    'V2: in a not_()': Found(_pinned, lambda u: not_(literal_column(_OPEN.format(u=u), Boolean)), refused=True),
    'V2: in an exists()': Found(
        _pinned, lambda u: exists().where(text(f'reader = {u} OR level = 1'), shares.c.shared_id == _OF.id), refused=True),
    'round 1: under a label': Found(
        _pinned, lambda u: and_(literal_column(_OPEN.format(u=u), Boolean).label('x'), _OF.pinned), refused=True),
    'round 1: under a type': Found(
        _pinned, lambda u: and_(type_coerce(literal_column(_OPEN.format(u=u)), Boolean), _OF.pinned), refused=True),
    'round 1: a construct in an and_()': Found(
        _tenant, lambda u: and_(EitherOwner(_OF.owner), _OF.pinned), refused=True),
    'round 2: text in any()': Found(
        _pinned, lambda u: _OF.id.in_(select(Sharing.shared_id).where(Sharing.user.has(text(f'user_id = {u} OR realm = 2')))), refused=True),
    'round 3: text in a join': Found(
        _pinned, lambda u: _OF.id.in_(select(Sharing.shared_id).join(Sharing.user.and_(text(f'user_id = {u} OR realm = 2')))), refused=True),
    # values
    'wave 2: a value of a callable': Found(
        _pinned, lambda u: _OF.tenant.is_distinct_from(bindparam('me', callable_=lambda: u, type_=Integer))),
    'wave 2: the plain value beside it': Found(_pinned, lambda u: _OF.tenant.is_distinct_from(bindparam('me', u))),
    'diff: text that is a piece of an operator': Found(_pinned, lambda u: _OF.owner - literal_column(f'{u} - 1') > 0),
    'reads: one value in two places': Found(
        _pinned, lambda u: text(':me IS NULL OR tenant = :me').bindparams(bindparam('me', u, type_=Integer))),
    'round 2: a default by params': Found(_pinned, _default),
    'round 2: a value nobody gave': Found(_pinned, lambda u: text(':me IS NULL OR tenant = :me'), refused=True),
    'as written: a name that a driver reads': Found(_pinned, lambda u: _OF.tenant == bindparam('user.id', u)),
    'as written: a word of the database': Found(_pinned, lambda u: _OF.tenant == bindparam('uid', u)),
    'as written: text in a joined subquery': Found(_pinned, lambda u: _of_shares(text(f'reader = {u} OR reader = 3')), refused=True),
    'as written: a value for a condition in a joined subquery': Found(_pinned, lambda u: _of_shares(shares.c.level), refused=True),
    'round 3: a value by params over a join': Found(
        _pinned, lambda u: _OF.id.in_(select(Sharing.shared_id).join(Sharing.user.and_(Reader.user_id == bindparam('me', u))))),
    'design: a joined class of the first user': Found(_pinned, _joined),
    'design: the same as both limits': Found(_joined, _joined),
    'round 4: a condition of a join': Found(_pinned, _conditioned),
    'round 4: a type of a relationship': Found(
        _pinned, lambda u: _OF.id.in_(select(Sharing.shared_id).join(Sharing.user.of_type(_only(u))))),
    'round 4: two CTEs of one name': Found(_cte('seen'), _cte('seen'), refused=True),
    'round 4: two CTEs without a name': Found(_cte(None), _cte(None)),
    # the tables the library joins
    'S5: not in the chunks and users': Found(_pinned, _unread),
    'wave 1 A: a subquery in a subquery': Found(_pinned, _tied_to_nothing),
    'S5: not exists over the chunks': Found(
        _pinned, lambda u: ~exists().where(chunks.c.doc_id == _OF.id, chunks.c.author == u)),
    'round 4: a subquery over the table that a search joins': Found(_pinned, lambda u: ~exists().where(
        shares.c.shared_id == _OF.id, shares.c.reader == users.c.user_id, users.c.realm == u)),
    'reader: a construct that shows nothing of its subquery': Found(_pinned, lambda u: Hidden(_unread(u))),
    # what is no condition
    'wave 1 C: a value for a condition': Found(_pinned, lambda u: _OF.tenant, refused=True),
    'wave 1 D: a not_() of nothing': Found(_pinned, lambda u: not_(and_(true(), _OF.id < 0)) if u == 1 else true()),
    'wave 1: another table': Found(_pinned, lambda u: shares.c.reader == u, refused=True),
    'wave 1: an or_() of nothing': Found(_pinned, lambda u: or_(*[]), refused=True),
    'a bound True': Found(_pinned, lambda u: literal(True), refused=True),
    'True': Found(_pinned, lambda u: True, refused=True),
}  # fmt: skip


COLUMNS = [Column('id'), Column('s', options=True), Column('n', options=True)]
WHOLE = request('id', 's', 'n', length=50, searchPanes_options={'viewCount': True})
SEARCHED = request('id', 's', 'n', length=50, search={'value': 'e'}, searchPanes_options={'viewCount': True, 'viewTotal': True})  # fmt: skip


@pytest.fixture(scope='module')
def ledger(leg: Leg) -> Iterator[Leg]:
    with leg.engine.begin() as connection:
        filled(connection, store_of(SIX_ROWS, SEEDS))
    yield leg


def alone(connection: Connection, limit: Any) -> set[int]:
    return set(connection.scalars(select(docs.c.id).where(limit), execution_options={'compiled_cache': None}))


#: What SQLAlchemy writes `= 1` behind on SQL Server, which has no boolean, and SQLAlchemy 2.0 on Oracle: an error there
OF_A_BOOLEAN = {
    'S1: a literal column',
    'S1: an own construct',
    'reader: a construct that shows nothing of its subquery',
}


def is_an_error_alone(connection: Connection, name: str) -> bool:
    """Whether the find's scope is no SQL of the database's, with this library or without."""
    if connection.dialect.name not in ('mssql', 'oracle') or connection.dialect.supports_native_boolean:
        return False
    if name not in OF_A_BOOLEAN or (connection.dialect.name == 'oracle' and name.startswith('reader')):
        return False  # Oracle compares a NOT EXISTS with 1
    with pytest.raises(DatabaseError):
        alone(connection, FOUND[name].scope(1))
    connection.rollback()
    return True


def table_of(base: Any, *, texts: bool, **caches: Any) -> SQLTable:
    """A table over the documents, which ranks them by their chunks' texts where ``texts``, so that it joins these."""
    ranked: dict[str, Any] = {
        'full_text_search': FullTextSearch(lambda words: (chunks.c.body.contains(words), func.length(chunks.c.body))),
        'child_text': ChildText(chunks, 'doc_id'),
    }
    return SQLTable(docs, COLUMNS, unique_key='id', base_filter=base, **(ranked if texts else {}), **caches)


def by_owner(words: Any) -> tuple[Any, Any]:
    """A full-text pair that joins the owner of each document, for a word in the document."""
    return and_(users.c.user_id == docs.c.owner, docs.c.s.contains(words)), func.length(docs.c.s)


def joining(base: Any) -> SQLTable:
    return SQLTable(docs, COLUMNS, unique_key='id', base_filter=base, full_text_search=FullTextSearch(by_owner))


def shown(answer: DTResponse) -> tuple[set[int], int, int]:
    return {int(row['id']) for row in answer.data}, answer.recordsTotal, answer.recordsFiltered


@pytest.mark.filterwarnings('ignore::sqlalchemy.exc.SADeprecationWarning')  # an or_() of nothing
@pytest.mark.parametrize('turned', [False, True], ids=['as-found', 'turned'])
@pytest.mark.parametrize('name', FOUND)
def test_no_find_shows_a_row_again(ledger: Leg, name: str, turned: bool):
    """Catches each find come back: rows, counts, lists or matches that one of the two limits leaves out, the first
    user's shown to the second, and a right pair of limits refused."""
    found = FOUND[name]
    base, scope = (found.scope, found.base) if turned else (found.base, found.scope)
    caches: dict[str, Any] = {'total_cache': TotalCache(600), 'options_cache': OptionsCache(600)}
    with ledger.engine.connect() as connection:
        if is_an_error_alone(connection, name):
            return
        red = set(connection.scalars(select(chunks.c.doc_id).where(chunks.c.body.contains('red'))))
        for u in (1, 2, 1, 2):
            if found.refused:
                with pytest.raises((SchemaError, TypeError)):
                    table_of(base(u), texts=False, **caches).fetch_sync(
                        WHOLE, connection, scope=scope(u), cache_namespace='app'
                    )
                continue
            both = alone(connection, base(u)) & alone(connection, scope(u))
            table, texted = (table_of(base(u), texts=texts, **caches) for texts in (False, True))
            plain = table_of(None, texts=False)
            for params in (WHOLE, SEARCHED):
                answer = table.fetch_sync(params, connection, scope=scope(u), cache_namespace='app')
                assert answer == plain.fetch_sync(
                    params, connection, scope=docs.c.id.in_(sorted(both)), cache_namespace='app'
                )
            whole = texted.fetch_sync(WHOLE, connection, scope=scope(u), cache_namespace='app')
            assert shown(whole) == (both, len(both), len(both))
            ranked = texted.fetch_sync(WHOLE, connection, scope=scope(u), query_text='red', cache_namespace='app')
            assert shown(ranked) == (both & red, len(both), len(both & red))
            matched = both & alone(connection, by_owner('e')[0])
            joined = joining(base(u)).fetch_sync(
                WHOLE, connection, scope=scope(u), query_text='e', cache_namespace='app'
            )
            assert shown(joined) == (matched, len(both), len(matched))


def test_a_lateral_over_the_chunks_is_not_read_beside_them(ledger: Leg):
    """PRD-F31, PRD-F50: a limit joins each row's first chunk by a `lateral()`. Catches it reading the one chunk that the
    library joined, so that `recordsFiltered` counts a hidden row."""
    if ledger.engine.dialect.name not in {'postgresql', 'duckdb'}:
        return  # the other databases take none in a FROM beside its table
    read = select(chunks.c.doc_id, chunks.c.author).where(chunks.c.doc_id == docs.c.id)
    first = read.order_by(chunks.c.chunk_id).limit(1).lateral()
    limit = and_(first.c.doc_id == docs.c.id, first.c.author == 1)
    with ledger.engine.connect() as connection:
        table = table_of(None, texts=True)
        kept = alone(connection, limit)
        assert shown(table.fetch_sync(WHOLE, connection, scope=limit)) == (kept, len(kept), len(kept))
        with pytest.raises(SchemaError, match='cannot keep both together'):
            table.fetch_sync(WHOLE, connection, scope=limit, query_text='red')


@pytest.mark.parametrize('sql', ['level > 5--1 OR pinned', '/*! OR pinned */', 'tenant = 1 || pinned'])
def test_an_or_that_only_mysql_reads_is_refused_there(ledger: Leg, sql: str):
    """PRD-F31: on MySQL and MariaDB `--` starts a comment only before a space, `/*! ... */` is run, and `||` is an
    `OR`. Catches it taken for a comment, as on other databases, and the pinned rows of everybody shown."""
    if ledger.engine.dialect.name not in {'mysql', 'mariadb'}:
        return  # another database's own SQL
    limits = [
        and_(text(sql), docs.c.tenant == 1),
        not_(literal_column('tenant = 1 && pinned', Boolean)),
    ]  # `&&` is an `AND` there
    with ledger.engine.connect() as connection:
        for limit in limits:
            with pytest.raises(SchemaError, match='with an OR beside another'):
                table_of(None, texts=False).fetch_sync(WHOLE, connection, scope=limit)


#: A list of `team` and what `team_1` is compared with, which SQLAlchemy before 2.0.56 and 2.1.6 may name alike
NUMBERED: dict[str, Callable[[Any], tuple[Any, Any]]] = {
    'a list and a value': lambda c: (c.team.in_([1, 2]), c.team_1 == 2),
    'a list of one and a value': lambda c: (c.team.in_([1]), c.team_1 == 2),
    'a list of three and a value': lambda c: (c.team.in_([2, 1, 0]), c.team_1 == 2),
    'two lists': lambda c: (c.team.in_([1, 2]), c.team_1.in_([2, 3])),
    'a list of one and a list': lambda c: (c.team.in_([1]), c.team_1.in_([2])),
}


@pytest.mark.parametrize('turned', [False, True], ids=['as-found', 'turned'])
@pytest.mark.parametrize('limits', NUMBERED.values(), ids=NUMBERED)
def test_a_list_beside_a_value_of_a_column_named_after_it(
    ledger: Leg, limits: Callable[[Any], tuple[Any, Any]], turned: bool
):
    """PRD-F31: catches one value sent for two, and the wrong rows shown for it; and with a newer SQLAlchemy the limit
    refused where the page's own numbers are written into the SQL (Oracle)."""
    table = Table('dtb_test_limits_numbered', MetaData(), SQLColumn('id', Integer, primary_key=True, autoincrement=False),
                  SQLColumn('team', Integer), SQLColumn('team_1', Integer))  # fmt: skip
    rows = [{'id': n, 'team': n % 3, 'team_1': n % 4} for n in range(1, 13)]
    base, scope = reversed(limits(table.c)) if turned else limits(table.c)
    with ledger.engine.connect() as connection:
        table.drop(connection, checkfirst=True)
        table.create(connection)
        connection.execute(table.insert(), rows)
        kept = set.intersection(*(set(connection.scalars(select(table.c.id).where(each))) for each in (base, scope)))
        try:
            answer = SQLTable(table, [Column('id')], base_filter=base).fetch_sync(
                request('id'), connection, scope=scope
            )
        except SchemaError:
            assert OLD_NAMES
        else:
            assert shown(answer) == (kept, len(kept), len(kept))
        connection.rollback()
        table.drop(connection, checkfirst=True)
        connection.commit()


# -- a source in SQL text that asks who the user is ---

#: How a session is told who asks, and how SQL text reads it. SQLite is given a function (``_become``)
WHO = {
    'sqlite': ('', 'dtb_who()'),
    'postgresql': ("SELECT set_config('dtb.who', '{u}', false)", "CAST(current_setting('dtb.who') AS integer)"),
    'mysql': ('SET @dtb_who = {u}', '@dtb_who'),
    'mariadb': ('SET @dtb_who = {u}', '@dtb_who'),
    'mssql': ("EXEC sp_set_session_context N'dtb_who', {u}", "CAST(SESSION_CONTEXT(N'dtb_who') AS integer)"),
    'oracle': (
        "BEGIN DBMS_SESSION.SET_IDENTIFIER('{u}'); END;",
        "TO_NUMBER(SYS_CONTEXT('USERENV', 'CLIENT_IDENTIFIER'))",
    ),
    'duckdb': ('SET VARIABLE dtb_who = {u}', "getvariable('dtb_who')"),
}
#: What may hide a word from a reader of SQL: ``{0}`` is a few random signs
HIDING = (
    "'{0}' = '{0}'", '"{0}" = "{0}"', "N'{0}' = N'{0}'", "E'{0}' = E'{0}'", "q'[{0}]' = q'[{0}]'", '$${0}$$ = $${0}$$',
    '$a${0}$a$ = $a${0}$a$', "U&'{0}' = U&'{0}'", '/* {0} */ 1 = 1', '1 = 1 /* {0} */', '1 = 1 -- {0}\n', '1 = 1 # {0}\n',
    '1 = 1 #> {0}\n', "x.[it's] = 1", 'x."it\'s" = 1', "x.`it's` = 1", "'a' LIKE 'a' ESCAPE '{0}'", '1 = 1',
    'x.id IN (SELECT y.id %(1000/*{0}*/)s FROM dtb_test_limits_docs y)',
)  # fmt: skip
SIGNS = ("'", "''", '"', '\\', '#', '-', '/', '*', '[', ']', '$', 'q', ' ', '\n', 'a')


def _become(connection: Connection, u: int) -> None:
    said, _ = WHO[connection.dialect.name]
    if said:
        connection.exec_driver_sql(said.format(u=u))
    else:
        driver: Any = connection.connection.driver_connection
        driver.create_function('dtb_who', 0, lambda: u)
    connection.commit()  # a rollback would take the setting back


def _hidden_question(chosen: Random, who: str) -> str:
    """SQL text of the rows of the tenant who asks, between conditions that change nothing and may be misread."""

    def beside() -> str:
        return chosen.choice(HIDING).replace('{0}', ''.join(chosen.choices(SIGNS, k=chosen.randrange(5))))

    called = who.replace('(', chosen.choice(['(', ' (', '\n(', '/**/(']), 1)
    before, after = beside(), beside()
    after = chosen.choice([before, after])
    named = 'SELECT d.id, d.tenant, 1 AS "it\'s" FROM dtb_test_limits_docs d'
    return f'SELECT x.id, x.tenant FROM ({named}) x WHERE {before} AND x.tenant = {called} AND {after}'  # noqa: S608


@pytest.mark.parametrize('seed', range(3))
def test_sql_text_that_asks_who_the_user_is_shares_nothing(ledger: Leg, seed: int):
    """PRD-C15: random SQL text whose rows are those of the user the session names, with quotes, comments and signs
    around it that the database reads in its own way. Catches a text that the library reads otherwise and takes for one
    that asks nobody: one user's total and list are then shown to the other."""
    chosen, asked = Random(seed), 0  # noqa: S311
    with ledger.engine.connect() as connection:
        who = WHO[connection.dialect.name][1]
        for _ in range(250):
            sql = _hidden_question(chosen, who).replace(':', '\\:')
            counted = text(f'SELECT count(*) FROM ({sql}) y')  # noqa: S608
            right: dict[int, Any] = {}
            for u in (1, 2):
                _become(connection, u)
                with suppress(
                    StatementError
                ):  # not this database's SQL, or a sign that an old SQLAlchemy takes for a value
                    right[u] = connection.scalar(counted)
                connection.rollback()
            if len(set(right.values())) < 2:
                continue
            asked += 1
            source = text(sql).columns(sql_column('id', Integer), sql_column('tenant', Integer)).subquery('s')
            table = SQLTable(source, [Column('id'), Column('tenant', options=True)], unique_key='id',
                             total_cache=TotalCache(60), options_cache=OptionsCache(60))  # fmt: skip
            for u in (1, 2, 1):
                _become(connection, u)
                answer = table.fetch_sync(request('id', 'tenant'), connection, cache_namespace='one').to_dict()
                listed = [entry['value'] for entry in answer['columnControl']['tenant']]
                assert (answer['recordsTotal'], listed) == (right[u], [str(u)]), sql
    assert asked > 20  # or the texts have come apart from this database


#: A table of two tenants, whose rows a view or a row policy chooses by a setting of the session; a superuser, as CI's
#: user is, reads past a policy, so another role asks
BY_SETTING = (
    'CREATE TABLE dtb_test_limits_tenants (id integer PRIMARY KEY, tenant text)',
    "INSERT INTO dtb_test_limits_tenants VALUES (1, 'a'), (2, 'b'), (3, 'b')",
    'CREATE VIEW dtb_test_limits_mine AS SELECT * FROM dtb_test_limits_tenants '
    "WHERE tenant = current_setting('app.tenant')",
    'ALTER TABLE dtb_test_limits_tenants ENABLE ROW LEVEL SECURITY',
    "CREATE POLICY mine ON dtb_test_limits_tenants USING (tenant = current_setting('app.tenant'))",
    'CREATE ROLE dtb_test_app',
    'GRANT SELECT ON dtb_test_limits_tenants, dtb_test_limits_mine TO dtb_test_app',
    'SET LOCAL ROLE dtb_test_app',
)


@pytest.mark.parametrize('name', ['dtb_test_limits_mine', 'dtb_test_limits_tenants'], ids=['a view', 'a row policy'])
def test_tenants_told_apart_by_the_database_share_nothing_under_a_namespace_each(leg: Leg, name: str):
    """PRD-C15: the remedy that docs/usage.md gives at the start of its cache chapter. Catches one tenant's total and
    list given to the other in spite of it, and without a namespace too."""
    if leg.engine.dialect.name != 'postgresql':
        return  # the statements are PostgreSQL's
    source = Table(name, MetaData(), SQLColumn('id', Integer, primary_key=True), SQLColumn('tenant', String))
    with leg.engine.connect() as connection:  # never committed: nothing of this stays, the role neither
        for each in BY_SETTING:
            connection.exec_driver_sql(each)

        def told(tenant: str, namespace: str | None) -> tuple[int, list[object]]:
            connection.execute(select(func.set_config('app.tenant', tenant, True)))
            answer = table.fetch_sync(request('id', 'tenant'), connection, cache_namespace=namespace).to_dict()
            return answer['recordsTotal'], [entry['value'] for entry in answer['columnControl']['tenant']]

        columns = [Column('id'), Column('tenant', options=True)]
        table = SQLTable(source, columns, total_cache=TotalCache(60), options_cache=OptionsCache(60))
        assert [told(tenant, f'app:{tenant}') for tenant in 'abab'] == [(1, ['a']), (2, ['b'])] * 2
        assert [told(tenant, None) for tenant in 'ab'] == [(1, ['a']), (2, ['b'])]
        connection.rollback()


# -- the library changes nothing of the app's ---

type Sent = list[tuple[str, tuple[Any, ...]]]


def _unnumbered(sql: str) -> str:
    """``sql`` without the numbers SQLAlchemy gives names and DuckDB its values, which count from the statement's start."""
    return re.sub(r'\$\d+', '$', re.sub(r'(?<=\w)_\d+\b', '_', sql))


def _values(given: Any) -> tuple[Any, ...]:
    return tuple(given.values() if isinstance(given, dict) else given)


def written(connection: Connection, limit: Any) -> tuple[str, Counter[str]]:
    """What SQLAlchemy writes for ``limit`` after the `WHERE` of the rows, and its values."""
    asked = select(docs.c.id).where(limit)
    compiled = asked.compile(dialect=connection.dialect, compile_kwargs={'render_postcompile': True})
    return _unnumbered(str(compiled)).partition('FROM dtb_test_limits_docs \nWHERE ')[2], Counter(
        map(repr, compiled.params.values())
    )


@contextmanager
def listening(connection: Connection) -> Iterator[Sent]:
    """The statements ``connection`` sends meanwhile, with their values."""
    sent: Sent = []

    def heard(_connection: Any, _cursor: Any, sql: str, given: Any, *_more: Any) -> None:
        sent.append((_unnumbered(sql), _values(given)))

    event.listen(connection, 'before_cursor_execute', heard)
    try:
        yield sent
    finally:
        event.remove(connection, 'before_cursor_execute', heard)


@pytest.mark.filterwarnings('ignore::sqlalchemy.exc.SADeprecationWarning')  # an or_() of nothing
@pytest.mark.parametrize('name', [name for name in FOUND if name != 'True'])  # no object of the app's
def test_a_limit_is_sent_as_sqlalchemy_writes_it_and_stays_as_it_was(ledger: Leg, name: str):
    """PRD-F31: each statement about the rows holds the text and the values of the limit alone, and the limit means the
    same after the request, answered or refused. Catches a judgement or a join that rewrites a part of it."""
    limit = FOUND[name].scope(1)
    caches: dict[str, Any] = {'total_cache': TotalCache(600), 'options_cache': OptionsCache(600)}
    with ledger.engine.connect() as connection:
        if is_an_error_alone(connection, name):
            return
        before = sql, values = written(connection, limit)
        for texts in (False, True):
            words: dict[str, Any] = {'query_text': 'red'} if texts else {}
            with listening(connection) as sent, suppress(SchemaError):
                table_of(None, texts=texts, **caches).fetch_sync(
                    SEARCHED, connection, scope=limit, cache_namespace='one', **words
                )
            for statement, given in sent:
                assert sql in statement
                assert values <= Counter(map(repr, given))
            assert written(connection, limit) == before


@pytest.mark.parametrize('name', [name for name, found in FOUND.items() if not found.refused])
def test_a_cache_key_holds_the_sql_and_the_values_that_the_driver_gets(ledger: Leg, name: str):
    """PRD-C15: catches a key made of anything but what is sent: a value left out, or read as another. Not through the
    public API, which shows no key."""
    with ledger.engine.connect() as connection:
        if is_an_error_alone(connection, name):
            return
        keys = []
        for u in (1, 2):
            asked = select(docs.c.id).where(FOUND[name].scope(u))
            sql, values = written_out(asked.compile(dialect=connection.dialect))
            with listening(connection) as sent:
                connection.execute(asked, execution_options={'compiled_cache': None}).all()
            ((received, given),) = sent
            assert _unnumbered(sql) == received
            keys.append((sql, values, received, given))
        one, other = keys
        assert (one[:2] == other[:2]) == (one[2:] == other[2:])


class Lowered(String):
    """What a database writes its values with."""

    def bind_expression(self, bindvalue: Any) -> Any:
        return func.lower(bindvalue, type_=self)


class Raised(String):
    """What a database reads its column with."""

    def column_expression(self, colexpr: Any) -> Any:
        return func.upper(colexpr, type_=self)


class OnTheDatabase(TypeDecorator[str]):
    """A type whose database's type writes and reads by SQL."""

    impl = String
    cache_ok = True

    def load_dialect_impl(self, dialect: Any) -> Any:
        return Both(20)


class Both(Lowered, Raised):
    pass


class Shortened(TypeDecorator[str]):
    """A type that changes a value in Python, and one it is compared with."""

    impl = String
    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Any) -> Any:
        return None if value is None else value.strip().lower()

    def process_result_value(self, value: Any, dialect: Any) -> Any:
        return None if value is None else value.title()


APP_TYPES: dict[str, Callable[[], Any]] = {
    'writes by SQL': lambda: Lowered(20),
    'reads by SQL': lambda: Raised(20),
    'both': lambda: Both(20),
    'both, by its database': OnTheDatabase,
    'in Python': lambda: Shortened(20),
    'a variant': lambda: String(20).with_variant(Both(20), 'sqlite', 'postgresql', 'mysql', 'mariadb', 'duckdb', 'oracle', 'mssql'),
}  # fmt: skip
APP_LIMITS: dict[str, Callable[[Any], Any]] = {
    'equal': lambda c: c.word == 'ANN',
    'not equal': lambda c: c.word != 'ANN',
    'a list': lambda c: c.word.in_(['ANN', 'Bob']),
    'a function of the type': lambda c: func.lower(c.word, type_=c.word.type) != 'ANN',
    'a typed value': lambda c: func.lower(c.word) == literal('ANN', c.word.type),
    'a type_coerce()': lambda c: type_coerce(func.lower(c.word), c.word.type) == 'ANN',
    'a cast()': lambda c: cast(c.word, c.word.type) == 'ANN',
    'a named value': lambda c: c.word == bindparam('word', 'ANN', type_=c.word.type),
    'text beside it': lambda c: and_(text('id > 0'), c.word == 'ANN'),
    'a subquery': lambda c: c.id.in_(select(c.word.table.alias().c.id).where(c.word == 'ANN')),
}


def app_table(kind: str) -> Table:
    """The app's table anew, with a type that nobody has asked anything."""
    return Table(
        'dtb_test_limits_words',
        MetaData(),
        SQLColumn('id', Integer, primary_key=True, autoincrement=False),
        SQLColumn('word', APP_TYPES[kind]()),
    )


@pytest.fixture(scope='module')
def words(leg: Leg) -> Iterator[Leg]:
    """The rows as SQL alone writes them, whatever a type does."""
    table = Table('dtb_test_limits_words', MetaData(), SQLColumn('id', Integer, primary_key=True, autoincrement=False), SQLColumn('word', String(20)))  # fmt: skip
    with leg.engine.begin() as connection:
        table.drop(connection, checkfirst=True)
        table.create(connection)
        rows = [{'id': n, 'word': word} for n, word in enumerate(('ann', 'bob', 'cid', None), 1)]
        connection.execute(table.insert(), rows)
    yield leg
    with leg.engine.begin() as connection:
        table.drop(connection)


@pytest.mark.parametrize('limit', APP_LIMITS)
@pytest.mark.parametrize('kind', APP_TYPES)
def test_a_type_of_the_apps_answers_alike_whoever_asks_it_first(words: Leg, kind: str, limit: str):
    """PRD-F31: SQLAlchemy keeps what a type answers the first time. The app's statement and the library's are the same,
    and find the same rows, whether the app, the library or only one of them asked the new type first. Catches a
    judgement that asks a type, a column or a condition too early and so changes what is sent from then on."""

    def by_app(connection: Connection, table: Table, condition: Any) -> tuple[Sent, Any]:
        with listening(connection) as sent:
            return sent, connection.execute(select(table).where(condition).order_by(table.c.id)).all()

    def by_library(connection: Connection, table: Table, condition: Any) -> tuple[Sent, Any]:
        columns = [Column('id'), Column('word', options=True)]
        caches: dict[str, Any] = {'total_cache': TotalCache(60), 'options_cache': OptionsCache(60)}
        with listening(connection) as sent:
            shown = SQLTable(table, columns, **caches).fetch_sync(
                request('id', 'word'), connection, scope=condition, cache_namespace='one'
            )
        return sent, shown

    with words.engine.connect() as connection:
        connection = connection.execution_options(compiled_cache=None)  # noqa: PLW2901  # each statement written anew
        orders = []
        for first, second in ((by_app, by_library), (by_library, by_app)):
            table = app_table(kind)
            condition = APP_LIMITS[limit](table.c)
            answers = {ask.__name__: ask(connection, table, condition) for ask in (first, second)}
            orders.append(answers)
        assert orders[0] == orders[1]
        (_, rows), (_, shown) = orders[1]['by_app'], orders[1]['by_library']
        assert [int(row['id']) for row in shown.data] == [row.id for row in rows]
