"""A cache never changes an answer, nor the app's transaction (PRD-C15, PRD-C19): the cache transparency oracle. Every
way to hand an `SQLTable` its source (an engine's Session, a Session whose own connection carries options, a Session
over an engine copy, a Connection, a scoped Session, and their async forms), each reading two schemas of one database
through `schema_translate_map` at another level, is answered through one shared TotalCache and OptionsCache exactly as
without a cache; and a request refused before any statement leaves the session's transaction as it was. Every finding
of the attacks on the cache key was a case of this property.
"""

from collections.abc import AsyncIterator
from collections.abc import Callable
from collections.abc import Iterator
from contextlib import asynccontextmanager
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Column as SQLColumn
from sqlalchemy import Select
from sqlalchemy import Table
from sqlalchemy import create_engine
from sqlalchemy import event
from sqlalchemy import select
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.ext.asyncio import async_scoped_session
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.orm import Session
from sqlalchemy.orm import scoped_session
from sqlalchemy.orm import sessionmaker

from datatables_backend import Column
from datatables_backend import OptionsCache
from datatables_backend import TotalCache
from datatables_backend.sqlalchemy import SQLTable

from .conftest import ROWS
from .conftest import people
from .conftest import request

OTHER = {'schema_translate_map': {None: 'other'}}
COLUMNS = [Column('id'), Column('name'), Column('team', options=True)]
#: A request of each kind a cache serves: a total and the SearchPanes lists, unfiltered and searched
REQUESTS = [
    {'searchPanes_options': {'viewCount': True}},
    {'search': {'value': 'a'}, 'searchPanes_options': {'viewCount': True}},
]


def answer(response: Any) -> tuple[Any, ...]:
    panes = response.searchPanes.options if response.searchPanes is not None else None
    return response.recordsTotal, response.recordsFiltered, response.data, panes, response.errorCode


@pytest.fixture
def database(tmp_path: Path) -> Iterator[tuple[Path, Engine]]:
    """A database whose `main` schema holds 6 people and whose `other` schema 2, the second attached on connecting."""
    path = tmp_path / 'main.db'
    engine = create_engine(f'sqlite:///{path}')
    event.listen(
        engine, 'connect', lambda connection, _: connection.execute(f"ATTACH '{tmp_path / 'other.db'}' AS other")
    )
    people.metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(people.insert(), ROWS[:6])
        connection.execute(text(f'CREATE TABLE other.{people.name} AS SELECT * FROM {people.name} WHERE id > 4'))  # noqa: S608  # the test's own tables
    yield tmp_path, engine
    engine.dispose()


def _session_on_connection(session: Any, mapped: bool) -> Any:
    session.connection(execution_options=OTHER if mapped else {})
    return session


@contextmanager
def _opened(source: Any) -> Iterator[Any]:
    try:
        yield source
    finally:
        (source.remove if hasattr(source, 'remove') else source.close)()


def _connection(engine: Engine, mapped: bool) -> Any:
    connection = engine.connect()
    return connection.execution_options(**OTHER) if mapped else connection


#: Each way to hand the table its source, as a context that yields it with the map set at that level or not
SYNC_SOURCES: dict[str, Callable[[Engine, bool], Any]] = {
    'session': lambda engine, mapped: Session(engine.execution_options(**OTHER) if mapped else engine),
    'session-connection': lambda engine, mapped: _session_on_connection(Session(engine), mapped),
    'connection': _connection,
    'scoped-session': lambda engine, mapped: _session_on_connection(scoped_session(sessionmaker(engine)), mapped),
}


@pytest.mark.parametrize('kind', list(SYNC_SOURCES))
def test_a_cache_answers_every_source_as_no_cache_does(database: tuple[Path, Engine], kind: str):
    """SPEC-C15.16: each request in each schema, through one shared cache, after the other schema filled it."""
    _, engine = database
    cached = SQLTable(people, COLUMNS, total_cache=TotalCache(ttl=60), options_cache=OptionsCache(ttl=60))
    plain = SQLTable(people, COLUMNS)
    for body in REQUESTS:
        for mapped in (False, True, False, True):
            params = request('id', 'name', 'team', **body)
            with _opened(SYNC_SOURCES[kind](engine, mapped)) as source:
                expected = answer(plain.fetch_sync(params, source, cache_namespace='app'))
            with _opened(SYNC_SOURCES[kind](engine, mapped)) as source:
                assert answer(cached.fetch_sync(params, source, cache_namespace='app')) == expected, (
                    kind,
                    mapped,
                    body,
                )


class Base(DeclarativeBase):
    pass


class Person(Base):
    __table__ = Table(
        'dtb_test_people', Base.metadata, *(SQLColumn(c.name, c.type, primary_key=c.primary_key) for c in people.c)
    )


@pytest.mark.parametrize('by', ['mapper', 'statement'])
def test_a_cache_follows_a_session_that_chooses_the_database_by_what_it_is_asked(
    database: tuple[Path, Engine], by: str
):
    """PRD-C15: a session of the app's sends a mapped class, or any `select()`, to the database of the tenant and all
    else to a shared one (SQLAlchemy's custom vertical partitioning). Catches the key read from the shared one, which
    gives the second tenant the total and the lists of the first."""
    _, engine = database
    tenants = {False: engine, True: engine.execution_options(**OTHER)}

    class Routed(Session):
        def get_bind(self, mapper: Any = None, *, clause: Any = None, **_kw: Any) -> Any:
            chosen = mapper is not None if by == 'mapper' else isinstance(clause, Select)
            return tenants[self.info['mapped']] if chosen else engine

    source = select(Person).subquery('persons') if by == 'mapper' else people
    cached = SQLTable(source, COLUMNS, total_cache=TotalCache(ttl=60), options_cache=OptionsCache(ttl=60))
    totals = []
    for body in REQUESTS:
        for mapped in (False, True):
            with Routed(info={'mapped': mapped}) as session:
                response = cached.fetch_sync(request('id', 'name', 'team', **body), session, cache_namespace='app')
            with Session(tenants[mapped]) as session:
                assert answer(response) == answer(
                    SQLTable(people, COLUMNS).fetch_sync(
                        request('id', 'name', 'team', **body), session, cache_namespace='app'
                    )
                )
            totals.append(response.recordsTotal)
    assert totals == [5, 1, 5, 1]


def test_a_session_that_chooses_the_database_by_the_mapper_is_asked_with_it(database: tuple[Path, Engine]):
    """PRD-C15: a session of the app's finds a mapped class's database by its mapper alone. Catches a connection of a
    cache key asked for without it, so that a request reaches for a database none of its statements runs on."""
    path, engine = database
    down = create_engine(f'sqlite:///{path / "gone" / "main.db"}')

    class ByMapper(Session):
        def get_bind(self, mapper: Any = None, **_kw: Any) -> Any:
            return down if mapper is None else engine

    cached = SQLTable(select(Person).subquery(), [Column('id')], total_cache=TotalCache(ttl=60))
    with ByMapper() as session:
        assert cached.fetch_sync(request('id'), session, cache_namespace='app').recordsTotal == 5


def _filled(path: Path, held: int) -> Any:
    """An async engine of a SQLite file that holds the first ``held`` people."""
    engine = create_engine(f'sqlite:///{path}')
    with engine.begin() as connection:
        people.metadata.create_all(connection)
        connection.execute(people.insert(), ROWS[:held])
    engine.dispose()
    return create_async_engine(f'sqlite+aiosqlite:///{path}')


async def test_a_cache_follows_an_async_session_that_chooses_the_database(tmp_path: Path):
    """PRD-C15: as above, through an `AsyncSession` over two databases. Catches the key read from the shared one."""
    engines = {name: _filled(tmp_path / f'{name}.db', held) for name, held in (('shared', 1), ('one', 3), ('two', 2))}

    class Routed(Session):
        def get_bind(self, mapper: Any = None, *, clause: Any = None, **_kw: Any) -> Any:
            return engines[self.info['tenant'] if isinstance(clause, Select) else 'shared'].sync_engine

    cached = SQLTable(people, COLUMNS, total_cache=TotalCache(ttl=60), options_cache=OptionsCache(ttl=60))
    totals = []
    for tenant in ('one', 'two', 'one'):
        async with AsyncSession(sync_session_class=Routed, info={'tenant': tenant}) as session:
            totals.append(
                (await cached.fetch(request('id', search={'value': '1'}), session, cache_namespace='app')).recordsTotal
            )
    for engine in engines.values():
        await engine.dispose()
    assert totals == [3, 2, 3]


@asynccontextmanager
async def _async_source(tmp_path: Path, kind: str, mapped: bool, ran: list[str] | None = None) -> AsyncIterator[Any]:
    async def attached() -> Any:
        import aiosqlite  # the async driver, present wherever the async tests run

        connection = await aiosqlite.connect(tmp_path / 'main.db')
        await connection.execute(f"ATTACH DATABASE '{tmp_path / 'other.db'}' AS other")
        return connection

    engine = create_async_engine('sqlite+aiosqlite:///main.db', async_creator=attached)
    if ran is not None:
        event.listen(engine.sync_engine, 'before_cursor_execute', lambda *arguments: ran.append(arguments[2]))
    options = OTHER if mapped else {}
    try:
        if kind == 'async-connection':
            async with engine.connect() as connection:
                yield await connection.execution_options(**options)
        elif kind == 'async-scoped-session':
            scoped = async_scoped_session(async_sessionmaker(engine), scopefunc=lambda: 'one')
            await scoped.connection(execution_options=options)
            yield scoped
            await scoped.remove()
        else:
            async with AsyncSession(engine) as session:
                await session.connection(execution_options=options)
                yield session
    finally:
        await engine.dispose()


@pytest.mark.parametrize('kind', ['async-session-connection', 'async-connection', 'async-scoped-session'])
async def test_a_cache_answers_every_async_source_as_no_cache_does(database: tuple[Path, Engine], kind: str):
    """SPEC-C15.16 under `fetch`."""
    tmp_path, _ = database
    cached = SQLTable(people, COLUMNS, total_cache=TotalCache(ttl=60), options_cache=OptionsCache(ttl=60))
    plain = SQLTable(people, COLUMNS)
    for body in REQUESTS:
        for mapped in (False, True, False, True):
            params = request('id', 'name', 'team', **body)
            async with _async_source(tmp_path, kind, mapped) as source:
                expected = answer(await plain.fetch(params, source, cache_namespace='app'))
            async with _async_source(tmp_path, kind, mapped) as source:
                assert answer(await cached.fetch(params, source, cache_namespace='app')) == expected, (
                    kind,
                    mapped,
                    body,
                )


async def test_a_refused_request_leaves_an_async_sessions_transaction_as_no_cache_does(database: tuple[Path, Engine]):
    """SPEC-C15.17: a request refused (a search of 17 words) leaves the session's transaction as the same table
    without a cache does; awaiting the session's connection for the key, before the refusal, began it where no cache
    did, so the app's later `session.begin()` failed."""
    tmp_path, _ = database
    refused = request('id', 'name', search={'value': ' '.join(['w'] * 17)})
    began = []
    unlisted = COLUMNS[:2]  # a column declared `options=True` is listed for ColumnControl on a refusal too
    for table in (SQLTable(people, unlisted), SQLTable(people, unlisted, total_cache=TotalCache(ttl=60))):
        engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "main.db"}')
        async with AsyncSession(engine) as session:
            assert (await table.fetch(refused, session)).errorCode == 'too_many_words'
            began.append(session.in_transaction())
        async with AsyncSession(engine, autobegin=False) as session:  # the refusal needs no transaction
            assert (await table.fetch(refused, session)).errorCode == 'too_many_words'
        await engine.dispose()
    assert began[0] == began[1]


#: The request whose second run a cache serves: its total and its SearchPanes list
SEARCHED = request('id', 'name', 'team', **REQUESTS[1])


@pytest.mark.parametrize('kind', list(SYNC_SOURCES))
def test_a_cache_is_read_through_every_source(database: tuple[Path, Engine], kind: str):
    """SPEC-C15.23: the second identical request runs fewer statements, through each source. A cache that is never
    read answers as no cache does, so the property above holds for it too: an `AsyncConnection`, whose options were
    looked for where it has none, read and kept nothing."""
    _, engine = database
    cached = SQLTable(people, COLUMNS, total_cache=TotalCache(ttl=60), options_cache=OptionsCache(ttl=60))
    ran: list[str] = []
    event.listen(engine, 'before_cursor_execute', lambda *arguments: ran.append(arguments[2]))
    counts = []
    for _ in range(2):
        before = len(ran)
        with _opened(SYNC_SOURCES[kind](engine, False)) as source:
            _ = cached.fetch_sync(SEARCHED, source, cache_namespace='app')
        counts.append(len(ran) - before)
    assert counts[1] < counts[0], counts


@pytest.mark.parametrize('kind', ['async-session-connection', 'async-connection', 'async-scoped-session'])
async def test_a_cache_is_read_through_every_async_source(database: tuple[Path, Engine], kind: str):
    """SPEC-C15.23 under `fetch`."""
    tmp_path, _ = database
    cached = SQLTable(people, COLUMNS, total_cache=TotalCache(ttl=60), options_cache=OptionsCache(ttl=60))
    ran: list[str] = []
    counts = []
    async with _async_source(tmp_path, kind, False, ran) as source:  # one engine: a key is of its pool
        for _ in range(2):
            before = len(ran)
            _ = await cached.fetch(SEARCHED, source, cache_namespace='app')
            counts.append(len(ran) - before)
    assert counts[1] < counts[0], counts


def test_a_total_that_comes_after_a_clear_leaves_what_was_kept_since():
    """PRD-C18: between the count of one request and the moment its total is kept, the app clears the cache and another
    request keeps a new total. Breaks when the old total is given to anyone, or when the new one is lost."""
    engine = create_engine('sqlite://')
    people.metadata.create_all(engine)
    statements: list[str] = []
    event.listen(engine, 'before_cursor_execute', lambda *args: statements.append(args[2]))

    after: list[bool] = []

    class Late:
        """The cache's lock, which another thread gets first when the old total is to be kept."""

        def __enter__(self) -> None:
            if statements and not after:
                after.append(True)
                cache.clear()
                session.execute(people.insert(), ROWS[:2])
                assert total_of() == 2

        def __exit__(self, *_: object) -> None: ...

    cache = TotalCache(ttl=60)
    vars(cache)['_lock'] = Late()
    counted = SQLTable(people, COLUMNS, total_cache=cache)

    def total_of() -> int:
        params = request('id', search={'value': 'x'})
        return counted.fetch_sync(params, session, cache_namespace='app').recordsTotal

    with Session(engine) as session:
        assert total_of() == 0
        sent = len(statements)
        assert total_of() == 2
        kept = len(statements) - sent
        sent = len(statements)
        _ = SQLTable(people, COLUMNS).fetch_sync(request('id', search={'value': 'x'}), session)
        assert len(statements) - sent == kept + 1  # the count of the total, which the kept one saves
