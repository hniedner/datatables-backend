"""docs/usage.md's route without FastAPI runs as written: it is the whole route for every other framework, so a renamed
export or a changed refusal fails here. The block runs on SQLite (sync), with the table it calls `users` supplied.
Its DuckDB route in an async app runs too, where the `duckdb` group is installed, and so does its function for a caller
without a DataTables client, on SQLite and, with a vector, through sqlite-vec."""

import asyncio
from collections.abc import Iterator
import json
from pathlib import Path
import re
import struct
from typing import Any
from urllib.parse import urlencode

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from datatables_backend import Column
from datatables_backend import FullTextSearch
from datatables_backend import VectorSearch
from datatables_backend import parse_request
from datatables_backend.sqlalchemy import SQLTable

from .conftest import VecEngines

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


GRAPH_SECTION = USAGE.split('## A table linked to a graph view\n', 1)[1].split('\n## ', 1)[0]
GRAPH_BLOCKS = re.findall(r'```python\n(.*?)```', GRAPH_SECTION, re.DOTALL)
#: The documents of tenant 1, by their ids, and those of tenant 2 after them
OWN, OTHERS = range(1, 1_301), range(1_301, 1_311)
#: Two titles that a SearchBuilder value tells apart only while its HTML escapes are read back once
TITLES = {2: 'even &lt;', 4: 'even <'}
#: What document 50 has below it: itself, 1,200 of tenant 1's documents and all of tenant 2's
BELOW = [50, *range(101, 1_311)]
#: The closure's rows, each an ancestor and a descendant: `BELOW` 50, and 101, a leaf, with itself
CLOSURE = [*((50, key) for key in BELOW), (101, 101)]
#: Whether the routes' `current_tenant` refuses the user, which a test sets for its own length
TENANT = {'refused': False}


def known_tenant() -> int:
    """The routes' `current_tenant`: tenant 1, or a 401 while `TENANT` says so."""
    from fastapi import HTTPException

    if TENANT['refused']:
        raise HTTPException(401)
    return 1


def linked_rows() -> list[dict[str, Any]]:
    """The documents of both tenants, titled `odd` or `even` by their id but for `TITLES`."""
    return [
        {'id': key, 'tenant_id': 1 if key in OWN else 2, 'title': TITLES.get(key, 'odd' if key % 2 else 'even')}
        for key in (*OWN, *OTHERS)
    ]


@pytest.fixture
def linked(request: pytest.FixtureRequest) -> Iterator[Any]:
    """docs/usage.md's routes of a table linked to a graph view as written, behind FastAPI on an aiosqlite table,
    for tenant 1: a call posts a body to a route and gives its status and its answer. A test's parameter is the table's
    `max_filtered_count`."""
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

    async def get_session() -> Any:
        async with AsyncSession(engine) as session:
            yield session

    scope: dict[str, Any] = {
        '__name__': 'routes',
        'app': FastAPI(),
        'metadata': metadata,
        'get_session': get_session,
        'current_tenant': known_tenant,
        'documents_table': documents_table,
        'documents': SQLTable(
            documents_table, [Column('id'), Column('title')], max_filtered_count=getattr(request, 'param', None)
        ),
    }
    for block in GRAPH_BLOCKS:
        exec(compile(block, 'docs/usage.md', 'exec'), scope)  # noqa: S102

    async def create() -> None:
        async with engine.begin() as connection:
            await connection.run_sync(metadata.create_all)
            await connection.execute(sa.insert(documents_table), linked_rows())
            closure = [{'ancestor': above, 'descendant': key, 'depth': int(key != above)} for above, key in CLOSURE]
            await connection.execute(sa.insert(metadata.tables['document_closure']), closure)

    asyncio.run(create())

    def post(path: str, body: Any) -> tuple[int, Any]:
        content = body if isinstance(body, str) else json.dumps(body)
        answer = client.post(path, content=content, headers={'Content-Type': 'application/json'})
        return answer.status_code, answer.json()

    with TestClient(scope['app']) as client:
        yield post
    asyncio.run(engine.dispose())


def shown(answered: tuple[int, Any]) -> tuple[list[int], int, int]:
    """The ids of the rows a table's route answered, and its two counts."""
    status, answer = answered
    assert (status, answer.get('error')) == (200, None), answer
    return [row['id'] for row in answer['data']], answer['recordsTotal'], answer['recordsFiltered']


def test_the_linked_table_shows_the_picked_nodes_of_the_tenant_as_a_list_or_as_a_stored_selection(linked: Any):
    """The recipe of docs/usage.md: a few picked nodes come in their own order and leave `recordsTotal` whole; a stored
    selection of 300 is the whole table, in the key's order; another tenant's keys show nothing either way, an empty
    list and an empty selection show no row, and no key at all shows the table as it is. Catches a recipe that drops
    the tenant's scope when nodes are picked, reads an empty list as none, or stores a selection it does not read."""
    assert shown(linked('/documents/table', ranked_body(nodes=[7, 1_301, 3]))) == ([7, 3], 1_300, 2)
    assert shown(linked('/documents/table', ranked_body(nodes=[])))[0] == []
    assert shown(linked('/documents/table', ranked_body())) == (list(range(1, 11)), 1_300, 1_300)
    keys = [*reversed(OTHERS), *range(1_300, 1_010, -1)]
    _, stored = linked('/documents/selection', {'nodes': keys})
    assert shown(linked('/documents/table', ranked_body(**stored))) == (list(range(1_011, 1_021)), 290, 290)
    _, empty = linked('/documents/selection', {'nodes': []})
    assert shown(linked('/documents/table', ranked_body(**empty))) == ([], 0, 0)


def test_the_linked_table_shows_a_picked_node_and_everything_below_it(linked: Any):
    """The recipe's subtree: the picked document and the tenant's 1,200 below it are the whole table, in the key's
    order, and a search shrinks only `recordsFiltered`; a node with nothing below it shows itself alone. Catches a route
    that drops the tenant's scope, reads the closure from the wrong end, or leaves the picked node out."""
    path = '/documents/below/{}/table'
    assert shown(linked(path.format(50), ranked_body())) == ([50, *range(101, 110)], 1_201, 1_201)
    odd = ranked_body(search={'value': 'odd'})
    assert shown(linked(path.format(50), odd)) == (list(range(101, 121, 2)), 1_201, 600)
    assert shown(linked(path.format(101), ranked_body())) == ([101], 1, 1)


@pytest.mark.parametrize(
    ('path', 'picked'),
    [
        ('/documents/table', {'nodes': list(range(257))}),
        ('/documents/table', {'nodes': ['7']}),
        ('/documents/table', {'nodes': [True]}),
        ('/documents/table', {'nodes': [2**31]}),
        ('/documents/table', {'selection': 'x' * 32}),
        ('/documents/selection', {'nodes': list(range(10_001))}),
        ('/documents/selection', {'nodes': [2**31]}),
    ],
    ids=['257 nodes', 'text', 'a boolean', 'out of range', 'no selection id', '10,001 nodes', 'out of range, stored'],
)
def test_the_linked_routes_refuse_a_picked_node_the_app_must_not_trust(linked: Any, path: str, picked: dict[str, Any]):
    """The recipe's checks of what the browser sent: each wrong selection is a 422, where `ranked` would raise and the
    route answer 500, or the database would be handed an unbounded list. Catches a recipe that leaves a check out."""
    assert linked(path, ranked_body(**picked) if path.endswith('table') else picked) == (
        422,
        {'detail': 'nodes or selection is not valid'},
    )


def test_the_selection_route_reads_no_body_before_the_user_is_known_and_none_past_its_limit(
    linked: Any, monkeypatch: pytest.MonkeyPatch
):
    """The recipe's route that stores a selection: a body past 256 KiB is a 413, and an unknown user's is refused by
    `current_tenant` though it is no JSON. Catches a body read whole before its size is checked, and a body parameter,
    which FastAPI reads and decodes before the user is known: it answers 422 to a stranger."""
    assert linked('/documents/selection', {'nodes': [], 'more': 'x' * 300_000})[0] == 413
    monkeypatch.setitem(TENANT, 'refused', True)
    assert linked('/documents/selection', '{')[0] == 401


def up_to(number: int) -> dict[str, Any]:
    """A SearchBuilder condition that keeps the documents up to the id ``number``."""
    criterion = {'condition': '<=', 'origData': 'id', 'type': 'num', 'value': [str(number)]}
    return {'searchBuilder': {'logic': 'AND', 'criteria': [criterion]}}


def test_the_graph_gets_every_key_that_matches_or_is_told_that_too_many_do(linked: Any):
    """The recipe's request for the graph, sent the parameters of the table's third page in descending order, with a
    picked node among them: 1,000 matches, the cap, give all their keys, and 1,001 give none, their number and
    `too_many`, with no `error`. With no filter `matched` is the `total`, the tenant's 1,300, by which the page leaves
    out its notice. A filter's mistake is an `error` and not `too_many`, and a filter that matches nothing an empty
    list. Catches a recipe that cuts the set, keeps the page's `start` or `length`, reads under the default maximum in
    place of the cap's, narrows by the selection, drops the filters, or answers a mistake as too many matches."""
    page = ranked_body(start=20, order=[{'column': 0, 'dir': 'desc'}], nodes=[7])
    told = {'bounded': False, 'total': 1_300, 'too_many': False, 'error': None}
    assert linked('/documents/graph', {**page, **up_to(1_000)}) == (
        200,
        {'nodes': list(range(1, 1_001)), 'matched': 1_000, **told},
    )
    assert linked('/documents/graph', {**page, **up_to(1_001)}) == (
        200,
        {'nodes': None, 'matched': 1_001, **told, 'too_many': True},
    )
    assert linked('/documents/graph', {**page, **up_to(0)}) == (200, {'nodes': [], 'matched': 0, **told})
    _, unfiltered = linked('/documents/graph', page)
    assert (unfiltered['too_many'], unfiltered['matched'], unfiltered['total']) == (True, 1_300, 1_300)
    _, mistaken = linked('/documents/graph', {**page, 'search': {'value': 'x' * 256}})
    assert (mistaken['nodes'], mistaken['too_many'], mistaken['total']) == (None, False, 0)
    assert 'more than 255 characters' in mistaken['error']


@pytest.mark.parametrize('linked', [500], indirect=True)
def test_the_graph_is_told_that_a_bounded_count_is_not_the_number_of_matches(linked: Any):
    """PRD-C20 in the recipe: on a table with `max_filtered_count` 500, a filter that matches 501 is `too_many` with the
    bound as `matched` and `bounded` true, and with no filter the count is whole and equals the `total`. Catches an answer
    that gives the bound as the number of matches."""
    _, filtered = linked('/documents/graph', {**ranked_body(), **up_to(501)})
    assert (filtered['too_many'], filtered['matched'], filtered['bounded'], filtered['total']) == (
        True,
        500,
        True,
        1_300,
    )
    _, unfiltered = linked('/documents/graph', ranked_body())
    assert (unfiltered['matched'], unfiltered['bounded'], unfiltered['total']) == (1_300, False, 1_300)


def test_the_graphs_request_reads_a_searchbuilder_value_as_the_tables_does(linked: Any):
    """The recipe copies the parsed request: a SearchBuilder value that DataTables escaped finds the title `even &lt;`
    in the table and in the graph alike. Catches a recipe that parses the request a second time, which undoes the
    escape twice and finds `even <`."""
    escaped = {'condition': 'contains', 'origData': 'title', 'type': 'string', 'value': ['&amp;lt;']}
    built = {**ranked_body(), 'searchBuilder': {'logic': 'AND', 'criteria': [escaped]}}
    assert shown(linked('/documents/table', built))[0] == [2]
    assert linked('/documents/graph', built)[1]['nodes'] == [2]


@pytest.mark.usefixtures('sqlite_vec')
async def test_the_sqlite_vec_block_loads_the_extension_on_each_connection_of_both_its_engines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """PRD-D25 on SQLite (decision 030, point 6): docs/usage.md's block that loads sqlite-vec, run as printed in a
    folder of its own (its `app.db`), gives each connection of its sync engine and of its async engine sqlite-vec's
    functions. Every test of search by meaning on SQLite runs the block's two listeners (`sqlite_vec`, which also
    skips where this Python cannot load an extension); this one runs the block's own engines. Catches a listener the
    block attaches to the wrong engine (the async engine's own, not its `sync_engine`), the sync listener on the
    async engine, and `sqlite_vec.load()` on aiosqlite's connection, which never awaits its call (`no such
    function`)."""
    from .conftest import SQLITE_VEC_BLOCK

    monkeypatch.chdir(tmp_path)
    scope: dict[str, Any] = {'__name__': 'app'}
    exec(compile(SQLITE_VEC_BLOCK, 'docs/usage.md', 'exec'), scope)  # noqa: S102
    engine: sa.Engine = scope['engine']
    async_engine = scope['async_engine']
    try:
        with engine.connect() as connection:
            synced = connection.exec_driver_sql('SELECT vec_version()').scalar_one()
        async with async_engine.connect() as async_connection:
            fetched = (await async_connection.exec_driver_sql('SELECT vec_version()')).scalar_one()
    finally:
        engine.dispose()
        await async_engine.dispose()
    assert synced == fetched
    assert str(synced).startswith('v'), synced


CALLER_SECTION = USAGE.split('## A table called from your own code\n', 1)[1].split('\n## ', 1)[0]
(CALLER_BLOCK,) = re.findall(r'```python\n(.*?)```', CALLER_SECTION, re.DOTALL)
#: Five documents of tenant 1 and one of tenant 2, each with its title and a 2-dimensional vector; under `'l2'` to
#: `[5, 0]` tenant 1's are nearest in the order 3, 1, 5, 4, 2, which is not the key's, and tenant 2's is nearer still
DOCUMENTS = [
    (1, 1, 'Annual report', (4.0, 0.0)),
    (2, 1, 'Board minutes', (1.0, 0.0)),
    (3, 1, 'Quarterly report', (5.0, 0.0)),
    (4, 1, 'Travel policy', (2.0, 0.0)),
    (5, 1, 'Report archive', (3.0, 0.0)),
    (6, 2, 'Annual report', (5.0, 0.0)),
]


def stored_documents(engine: sa.Engine) -> sa.Table:
    """`DOCUMENTS` in a table `documents` made on ``engine``, each vector a BLOB as sqlite-vec reads it."""
    metadata = sa.MetaData()
    documents_table = sa.Table(
        'documents',
        metadata,
        sa.Column('id', sa.Integer, primary_key=True, autoincrement=False),
        sa.Column('tenant_id', sa.Integer),
        sa.Column('title', sa.String),
        sa.Column('embedding', sa.LargeBinary),
    )
    metadata.create_all(engine)
    rows = [
        {'id': key, 'tenant_id': tenant, 'title': title, 'embedding': struct.pack('2f', *vector)}
        for key, tenant, title, vector in DOCUMENTS
    ]
    with engine.begin() as connection:
        connection.execute(sa.insert(documents_table), rows)
    return documents_table


def list_documents(engine: sa.Engine) -> Any:
    """docs/usage.md's `list_documents` as written, for tenant 1, on `DOCUMENTS` in a table made on ``engine``, with
    `top_k` 3: each call opens a session of its own."""
    documents_table = stored_documents(engine)
    documents = SQLTable(
        documents_table,
        [Column('id'), Column('title')],
        vector_search=VectorSearch('embedding', 2, distance='l2', top_k=3),
    )
    scope: dict[str, Any] = {'__name__': 'tools', 'documents_table': documents_table, 'documents': documents}
    exec(compile(CALLER_BLOCK, 'docs/usage.md', 'exec'), scope)  # noqa: S102

    def call(**arguments: Any) -> dict[str, Any]:
        with Session(engine) as session:
            return scope['list_documents'](session, 1, **arguments)

    return call


def test_the_recipe_without_a_client_pages_filters_the_tenants_rows_and_returns_a_refusal_as_its_error():
    """docs/usage.md's function for a caller without DataTables, as written, on SQLite: `offset` and `limit` page the
    tenant's rows by the key, `total` counts the matches, a title filter keeps the tenant's matching rows only, and a
    filter past the 255 code points comes back as the error and its code. Catches a recipe whose `start` and `length`
    are swapped or whose `total` is `recordsTotal` (the filtered call's total would be 5), one that drops the scope
    (tenant 2's row), and one that reads a refusal as an empty page."""
    engine = sa.create_engine('sqlite://', poolclass=sa.StaticPool)
    call = list_documents(engine)
    assert call(offset=1, limit=2) == {
        'total': 5,
        'rows': [{'id': 2, 'title': 'Board minutes'}, {'id': 3, 'title': 'Quarterly report'}],
    }
    assert call(title='report') == {
        'total': 3,
        'rows': [
            {'id': 1, 'title': 'Annual report'},
            {'id': 3, 'title': 'Quarterly report'},
            {'id': 5, 'title': 'Report archive'},
        ],
    }
    assert call(title='x' * 256) == {
        'error': 'The search on "title" holds more than 255 characters. Shorten it to at most 255.',
        'error_code': 'value_too_long',
    }
    engine.dispose()


async def test_the_recipe_without_a_client_pages_the_tenants_nearest_rows_up_to_top_k(sqlite_vec: VecEngines):
    """The same function with a vector, through sqlite-vec: the rows are tenant 1's `top_k` nearest, nearest first,
    and `total` is `top_k`, not the tenant's five. Catches a recipe that sends an order (the page would follow the key:
    3, 5), drops the scope (tenant 2's row would lead: 3, 1) or does not pass the vector (5 rows by the key)."""
    call = list_documents(sqlite_vec.engine)
    assert call(vector=[5.0, 0.0], offset=1, limit=5) == {
        'total': 3,
        'rows': [{'id': 1, 'title': 'Annual report'}, {'id': 5, 'title': 'Report archive'}],
    }


VECTOR_SECTION = USAGE.split('## Rows found by meaning: the table runs the search\n', 1)[1].split('\n## ', 1)[0]
#: The section's route of a query vector fused with a query text: the block that passes `query_text`
(FUSED_ROUTE,) = [
    block for block in re.findall(r'```python\n(.*?)```', VECTOR_SECTION, re.DOTALL) if 'query_text=text' in block
]


async def test_the_fused_route_embeds_a_query_text_of_up_to_1000_characters_and_passes_it_as_query_text(
    sqlite_vec: VecEngines,
):
    """PRD-F50: docs/usage.md's fused route as printed, called for tenant 1 on `DOCUMENTS` through sqlite-vec (`top_k`
    3 under l2, the stand-in model's vector `[5, 0]`, a full-text query of the titles that hold the text). `Board`
    answers 3, 2, 1: the nearest rows 3, 1, 5 fused with the text's one match, 2 (3 and 2 at 1/61, 3 first by its
    nearest place). A text of 300 characters, past the search box's 255, is embedded and answered (no title holds it:
    the nearest rows); one of 1,001 is not embedded, and `fetch` answers `value_too_long`. Catches a route that bounds
    the text by the base route's 255 (the 300 characters answered `value_too_long`), passes the text as a filter
    (`Board` alone: 2) or not at all (3, 1, 5), drops the scope (tenant 2's 6 first), or embeds any text."""
    from fastapi import FastAPI
    from sqlalchemy.ext.asyncio import AsyncSession

    documents_table = stored_documents(sqlite_vec.engine)
    title = documents_table.c.title
    calls: list[str] = []

    async def embed(text: str) -> list[float]:
        calls.append(text)
        return [5.0, 0.0]

    scope: dict[str, Any] = {
        '__name__': 'routes',
        'app': FastAPI(),
        'get_session': lambda: None,
        'current_tenant': lambda: 1,
        'documents_table': documents_table,
        'documents': SQLTable(
            documents_table,
            [Column('id'), Column('title')],
            vector_search=VectorSearch('embedding', 2, distance='l2', top_k=3),
            full_text_search=FullTextSearch(lambda text: (sa.func.instr(title, text) > 0, -sa.func.instr(title, text))),
        ),
        'embed': embed,
    }
    exec(compile(FUSED_ROUTE, 'docs/usage.md', 'exec'), scope)  # noqa: S102

    async def answer(text: str) -> dict[str, Any]:
        body = {**ranked_body(search={'value': text}), 'order': []}
        async with AsyncSession(sqlite_vec.async_engine) as session:
            return await scope['documents_route'](parse_request(body), session, 1)

    assert [row['id'] for row in (await answer('Board'))['data']] == [3, 2, 1]
    assert calls == ['Board']
    sentence = ('Board ' * 50).strip()
    long_answer = await answer(sentence)
    assert (long_answer.get('errorCode'), [row['id'] for row in long_answer['data']]) == (None, [3, 1, 5])
    assert calls[-1] == sentence
    too_long = await answer('x' * 1001)
    assert too_long['errorCode'] == 'value_too_long', too_long
    assert len(calls) == 2
