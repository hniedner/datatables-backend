"""docs/usage.md's route without FastAPI runs as written: it is the whole route for every other framework, so a renamed
export or a changed refusal fails here. The block runs on SQLite (sync), with the table it calls `users` supplied.
Its DuckDB route in an async app runs too, where the `duckdb` group is installed."""

import asyncio
from collections.abc import Iterator
import json
from pathlib import Path
import re
from typing import Any
from urllib.parse import urlencode

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from datatables_backend import Column
from datatables_backend import parse_request
from datatables_backend.sqlalchemy import SQLTable

USAGE = (Path(__file__).parents[1] / 'docs' / 'usage.md').read_text()
SECTION = USAGE.split('## A route without FastAPI\n', 1)[1].split('\n## ', 1)[0]
(BLOCK,) = re.findall(r'```python\n(.*?)```', SECTION, re.DOTALL)
REQUEST = {
    'draw': 7,
    'start': 0,
    'length': 10,
    'columns': [{'data': name, 'searchable': True, 'orderable': True} for name in ('id', 'email')],
    'order': [{'column': 0, 'dir': 'desc'}],
    'search': {'value': 'example.org'},
}
FORM = urlencode(
    {
        'draw': 7,
        'start': 0,
        'length': 10,
        'order[0][column]': 0,
        'order[0][dir]': 'desc',
        'search[value]': 'example.org',
        'columns[0][data]': 'id',
        'columns[1][data]': 'email',
    }
)
ROWS = [{'id': 2, 'email': 'bob@example.org'}, {'id': 1, 'email': 'ann@example.org'}]


@pytest.fixture
def answer() -> Iterator[Any]:
    """The block's `users_table_answer`, bound to a session on a SQLite table of two users."""
    metadata = sa.MetaData()
    table = sa.Table('users', metadata, sa.Column('id', sa.Integer, primary_key=True), sa.Column('email', sa.String))
    engine = sa.create_engine('sqlite://')
    metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(sa.insert(table), ROWS)
    scope: dict[str, Any] = {'__name__': 'routes', 'users': SQLTable(table, [Column('id'), Column('email')])}
    exec(compile(BLOCK, 'docs/usage.md', 'exec'), scope)  # noqa: S102
    with Session(engine) as session:
        yield lambda body, query='': scope['users_table_answer'](body, query, session)
    engine.dispose()


def test_a_form_a_json_body_and_a_query_string_get_the_same_answer(answer: Any):
    """DataTables' default form post, `submitAs: 'json'` (whose Content-Type the function never reads) and a GET."""
    expected = (200, {'draw': 7, 'recordsTotal': 2, 'recordsFiltered': 2, 'data': ROWS})
    assert answer(FORM.encode()) == expected
    assert answer(json.dumps(REQUEST).encode()) == expected
    assert answer(b'', FORM) == expected


def test_a_request_the_library_cannot_read_is_a_422_with_its_draw_and_no_value(answer: Any):
    assert answer(json.dumps({**REQUEST, 'length': 'many'}).encode()) == (
        422,
        {
            'detail': {
                'message': 'Invalid length parameter: send a whole number, as DataTables does.',
                'event': 'datatables_request_malformed',
                'parameter': 'length',
                'draw': 7,
            }
        },
    )
    malformed = {
        'detail': {
            'message': 'The table request is malformed: send it as a JSON object or as a form.',
            'event': 'datatables_request_malformed',
        }
    }
    assert answer(b'\xff=1') == (422, malformed)  # not UTF-8
    assert answer('&'.join(['a=1'] * 32_769).encode()) == (422, malformed)  # over the field limit
    nested = b'{"a":' * 100_000 + b'1' + b'}' * 100_000  # too deep for json.loads: read as a form, as the adapter does
    assert answer(nested) == (
        422,
        {
            'detail': {
                'message': 'The table request holds no DataTables parameter: send them as a JSON object or as a form.',
                'event': 'datatables_request_malformed',
            }
        },
    )


DUCKDB_SECTION = USAGE.split('## DuckDB in an async app\n', 1)[1].split('\n## ', 1)[0]
(DUCKDB_BLOCK,) = re.findall(r'```python\n(.*?)```', DUCKDB_SECTION, re.DOTALL)


async def test_the_duckdb_route_answers_eight_requests_at_once_each_in_its_own_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """docs/usage.md's DuckDB route as written, on a DuckDB file of two events: eight calls of the route at once, each in
    a thread of its own, each answered whole, so no call trips over another's connection; then one request through the
    app. `amount` is a DECIMAL past a float's digits, so the block's `supports_native_decimal` line is what keeps it in
    the row. It needs the `duckdb` group (CI's 3.14 tests leg)."""
    pytest.importorskip('duckdb_engine', reason='docs/usage.md runs its DuckDB block with the duckdb group')
    from fastapi.testclient import TestClient

    metadata = sa.MetaData()
    events_table = sa.Table(
        'events',
        metadata,
        sa.Column('id', sa.Integer, primary_key=True, autoincrement=False),
        sa.Column('kind', sa.String),
        sa.Column('amount', sa.Numeric(20, 2)),
    )
    monkeypatch.chdir(tmp_path)  # the block's `analytics.duckdb` is made there
    scope: dict[str, Any] = {'__name__': 'routes', 'events_table': events_table}
    exec(compile(DUCKDB_BLOCK, 'docs/usage.md', 'exec'), scope)  # noqa: S102
    engine: sa.Engine = scope['engine']
    metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(sa.text("INSERT INTO events VALUES (1, 'open', 12345678901234567.89), (2, 'close', 0.50)"))
    body = {'draw': 1, 'start': 0, 'length': 10, 'columns': [{'data': name} for name in ('id', 'kind', 'amount')]}
    answers = await asyncio.gather(*(scope['events_table_route'](parse_request(body)) for _ in range(8)))
    # to_dict() holds a Decimal as its text, every digit of it
    assert [row['amount'] for row in answers[0]['data']] == ['12345678901234567.89', '0.50']
    assert all(answer == answers[0] for answer in answers)
    with TestClient(scope['app']) as client:
        assert client.post('/events/table', json=body).json()['recordsTotal'] == 2
    engine.dispose()


RANKED_SECTION = USAGE.split('## Rows found by meaning: pass their keys to `fetch`\n', 1)[1].split('\n## ', 1)[0]
RANKED_ROUTE = re.findall(r'```python\n(.*?)```', RANKED_SECTION, re.DOTALL)[0]
#: The stand-in semantic search's answer, best first, as a vector store gives ids: as text. `4` is the other
#: tenant's, and `99` no row's
NEAREST = ['3', '4', '99', '1']


@pytest.fixture
def ranked_answer() -> Iterator[Any]:
    """docs/usage.md's route of a ranked list as written, behind FastAPI on an aiosqlite table of four documents of two
    tenants, for tenant 1, with the app's semantic search supplied: it answers `NEAREST` whatever the text, and keeps
    each text it is called with."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import StaticPool

    metadata = sa.MetaData()
    documents_table = sa.Table(
        'documents',
        metadata,
        sa.Column('id', sa.Integer, primary_key=True),
        sa.Column('tenant_id', sa.Integer),
        sa.Column('title', sa.String),
    )
    engine = create_async_engine('sqlite+aiosqlite://', poolclass=StaticPool)
    titles = ['Alpha report', 'Beta notes', 'Gamma survey', 'Delta memo']

    async def create() -> None:
        async with engine.begin() as connection:
            await connection.run_sync(metadata.create_all)
            rows = [
                {'id': key, 'tenant_id': 2 if key == 4 else 1, 'title': title} for key, title in enumerate(titles, 1)
            ]
            await connection.execute(sa.insert(documents_table), rows)

    asyncio.run(create())
    calls: list[str] = []

    async def nearest_keys(session: AsyncSession, text: str, tenant: int, limit: int) -> list[str]:
        calls.append(text)
        return NEAREST

    async def get_session() -> Any:
        async with AsyncSession(engine) as session:
            yield session

    scope: dict[str, Any] = {
        '__name__': 'routes',
        'app': FastAPI(),
        'get_session': get_session,
        'current_tenant': lambda: 1,
        'documents_table': documents_table,
        'documents': SQLTable(documents_table, [Column('id'), Column('title')]),
        'nearest_keys': nearest_keys,
    }
    exec(compile(RANKED_ROUTE, 'docs/usage.md', 'exec'), scope)  # noqa: S102
    with TestClient(scope['app']) as client:
        yield lambda **body: (client.post('/documents/table', json=ranked_body(**body)).json(), calls)
    asyncio.run(engine.dispose())


def ranked_body(**body: Any) -> dict[str, Any]:
    columns = [{'data': name, 'searchable': True, 'orderable': True} for name in ('id', 'title')]
    return {'draw': 1, 'start': 0, 'length': 10, 'columns': columns, **body}


def test_the_ranked_route_answers_the_tenants_rows_of_the_list_in_its_order_and_the_text_is_not_matched(
    ranked_answer: Any,
):
    """PRD-F48, PRD-O9: the route of docs/usage.md as written. With no order the rows are the tenant's listed rows in
    the list's order, though no title holds the text; the ids the store gave as text are converted; the other tenant's
    key and a key of no row show nothing; the total is the tenant's. Catches a recipe that leaves the text to be matched
    too (no row), passes the ids as text (`TypeError`), or drops the scope."""
    answer, calls = ranked_answer(search={'value': 'quarterly figures'}, order=[])
    assert [row['id'] for row in answer['data']] == [3, 1]
    assert (answer['recordsTotal'], answer['recordsFiltered']) == (3, 2)
    assert calls == ['quarterly figures']


def test_the_ranked_route_with_a_column_order_only_filters(ranked_answer: Any):
    """PRD-O9: a click on a header orders the listed rows by that column."""
    answer, _ = ranked_answer(search={'value': 'figures'}, order=[{'column': 1, 'dir': 'asc'}])
    assert [row['title'] for row in answer['data']] == ['Alpha report', 'Gamma survey']


def test_the_ranked_route_embeds_no_text_without_a_word_or_past_the_bound(ranked_answer: Any):
    """The recipe's bound: a search without a word is the table as it is, and a text past 255 characters is refused
    with `value_too_long` by `fetch`, each with no call of the semantic search. Catches a recipe that embeds any text a
    client sends."""
    answer, calls = ranked_answer(search={'value': '  '})
    assert [row['id'] for row in answer['data']] == [1, 2, 3]
    answer, calls = ranked_answer(search={'value': 'x' * 256})
    assert answer['errorCode'] == 'value_too_long'
    assert calls == []
