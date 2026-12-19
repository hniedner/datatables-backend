"""The README's code blocks run as written: the PyPI page is the first thing an adopter copies, so a renamed argument or
a removed export fails here. Each block is a fragment: SQL runs on SQLite (aiosqlite), OpenSearch on a recording client,
and the names a fragment takes from the reader's app (a table, a session, a request) are supplied."""

from collections.abc import AsyncIterator
import json
from pathlib import Path
import re
import textwrap
from typing import Annotated
from typing import Any

from fastapi import Depends
from fastapi.testclient import TestClient
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.ext.asyncio import create_async_engine

from datatables_backend import parse_request

BLOCKS = re.findall(r'```python\n(.*?)```', (Path(__file__).parents[1] / 'README.md').read_text(), re.DOTALL)
REQUEST = {
    'draw': 3,
    'start': 0,
    'length': 10,
    'columns': [{'data': name, 'searchable': True, 'orderable': True} for name in ('id', 'email', 'joined')],
}


def run(marker: str, **names: Any) -> Any:
    """Run the one block that holds ``marker``, wrapped in a function so its ``await`` and ``return`` work."""
    (block,) = (block for block in BLOCKS if marker in block)
    scope = dict(names)
    exec(compile('async def example():\n' + textwrap.indent(block, '    '), 'README.md', 'exec'), scope)  # noqa: S102
    return scope['example']()


def module(marker: str, **names: Any) -> dict[str, Any]:
    """Run the one block that holds ``marker`` as a module would, with ``names`` supplied, and return its names."""
    (block,) = (block for block in BLOCKS if marker in block)
    scope: dict[str, Any] = {'__name__': 'app', **names}
    exec(compile(block, 'README.md', 'exec'), scope)  # noqa: S102
    return scope


def test_the_readme_holds_the_three_examples_this_file_runs():
    assert len(BLOCKS) == 3


def test_the_quickstart_answers_a_json_post_and_a_form_post_from_its_table(tmp_path: Path):
    """The quickstart's route, given the reader's table and session dependency, serves the table's rows, searched and
    sorted, and reads DataTables' default POST (a form) as it reads `ajax.submitAs: 'json'`."""
    meta = sa.MetaData()
    users_table = sa.Table(
        'users',
        meta,
        sa.Column('id', sa.Integer, primary_key=True),
        sa.Column('email', sa.String),
        sa.Column('team', sa.String),
    )
    database = tmp_path / 'quickstart.db'
    seeding = sa.create_engine(f'sqlite:///{database}')
    with seeding.begin() as connection:
        meta.create_all(connection)
        connection.execute(
            sa.insert(users_table),
            [
                {'id': 1, 'email': 'ann@example.org', 'team': 'red'},
                {'id': 2, 'email': 'bob@example.org', 'team': 'blue'},
            ],
        )
    seeding.dispose()
    engine = create_async_engine(f'sqlite+aiosqlite:///{database}')

    async def session() -> AsyncIterator[AsyncSession]:
        async with AsyncSession(engine) as opened:
            yield opened

    app = module('SessionDep', users_table=users_table, SessionDep=Annotated[AsyncSession, Depends(session)])['app']
    sent = {
        **REQUEST,
        'columns': [
            {'data': name, 'name': '', 'searchable': True, 'orderable': True, 'search': {'value': '', 'regex': False}}
            for name in ('id', 'email', 'team')
        ],
        'order': [{'column': 1, 'dir': 'desc'}],
        'search': {'value': 'example.org', 'regex': False},
    }
    narrowed = {**sent, 'search': {'value': 'ann', 'regex': False}}
    with TestClient(app) as client:
        answer = client.post('/users/table', json=sent).json()  # `ajax.submitAs: 'json'`
        as_form = client.post('/users/table', data=bracketed(sent)).json()  # DataTables' default POST
        narrowed_form = client.post('/users/table', data=bracketed(narrowed)).json()
    assert [row['email'] for row in answer['data']] == ['bob@example.org', 'ann@example.org']
    assert as_form == answer
    assert [row['email'] for row in narrowed_form['data']] == ['ann@example.org']


async def test_the_sql_example_answers_a_request_on_sqlite(tmp_path: Path):
    meta = sa.MetaData()
    users_table = sa.Table(
        'users',
        meta,
        sa.Column('id', sa.Integer, primary_key=True),
        sa.Column('email_address', sa.String),
        sa.Column('joined', sa.Date),
        sa.Column('active', sa.Boolean),
    )
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "readme.db"}')
    async with engine.begin() as connection:
        await connection.run_sync(meta.create_all)
        await connection.execute(
            sa.insert(users_table),
            [
                {'id': 1, 'email_address': 'ann@example.org', 'active': True},
                {'id': 2, 'email_address': 'bob@example.org', 'active': False},
            ],
        )
    answer = json.loads(
        await run(
            'base_filter', users_table=users_table, request_json=REQUEST, AsyncSession=AsyncSession, engine=engine
        )
    )
    await engine.dispose()
    assert answer['draw'] == 3
    assert [row['email'] for row in answer['data']] == ['ann@example.org']


#: The mapping the OpenSearch example's declaration describes
MAPPED = {'id': 'integer', 'email': 'text', 'email.keyword': 'keyword', 'team': 'keyword'}


async def test_the_opensearch_example_searches_its_index():
    searches: list[dict[str, Any]] = []

    class RecordingClient:
        def __init__(self, hosts: list[str]):
            assert hosts

        async def search(self, *, index: str, body: dict[str, Any]) -> dict[str, Any]:
            searches.append({'index': index, **body})
            shards = {'total': 1, 'successful': 1, 'failed': 0}
            return {
                'timed_out': False,
                '_shards': shards,
                'hits': {'total': {'value': 0, 'relation': 'eq'}, 'hits': []},
            }

        count = search

        async def field_caps(self, *, index: str, params: dict[str, str]) -> dict[str, Any]:
            asked.append(params['fields'])
            return {'indices': [index], 'fields': {name: {kind: {'type': kind, 'aggregatable': kind != 'text'}}
                                                   for name, kind in MAPPED.items()}}  # fmt: skip

    asked: list[str] = []
    params = parse_request(REQUEST)
    await run('SearchTable(', params=params, AsyncOpenSearch=RecordingClient)
    assert searches[0]['index'] == 'users'
    assert asked == ['id,email,email.keyword,team']  # the example's check ran, and its declaration fits MAPPED


def bracketed(value: Any, key: str = '') -> dict[str, str]:
    """A request as DataTables' own form POST encodes it: ``columns[0][search][value]=...``, booleans as text."""
    if isinstance(value, dict | list):
        pairs = value.items() if isinstance(value, dict) else enumerate(value)
        return {
            k: v for name, item in pairs for k, v in bracketed(item, f'{key}[{name}]' if key else str(name)).items()
        }
    return {key: str(value).lower() if isinstance(value, bool) else str(value)}
