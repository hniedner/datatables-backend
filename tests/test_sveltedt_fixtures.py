"""The requests SvelteDT's connection helper sends, read and answered here: the release gate for 1.0.0 (#48).

`fixtures/sveltedt/connection-requests.json` is SvelteDT's `test/fixtures/connection-requests.json` (its CONN-37),
copied unchanged at the commit `REQUESTS_PIN` names. Each of its 14 states holds one request in the three forms the
helper sends: bracketed and dotted form pairs, with their form-encoded `body`, and the JSON object. SvelteDT's own
test fails when what the helper sends and that file differ; here the copy is checked against the pin's checksum, so a
new pin is a deliberate change: copy the file at the new commit and update `REQUESTS_PIN`.

`fixtures/sveltedt/answers.json` is what this library answers: every state, and one request for each user-error code
and one refused with 422, on the table below, and three requests whose search text the route answers with a ranked
list of keys (PRD-F48), which SvelteDT's browser proof of the list's order reads (hniedner/sveltedt#1730). SvelteDT copies it at a pinned commit of this repository and reads each
answer with its answer mapper (its #327). The same file must come out of SQLite here and out of OpenSearch in the live
job, so a change of an answer on either backend fails. After a deliberate change of an answer, rewrite the file with
`DTB_WRITE_ANSWERS=1 uv run pytest tests/test_sveltedt_fixtures.py` and review its diff as a change of the wire.
"""

from collections.abc import Awaitable
from collections.abc import Callable
from collections.abc import Iterator
import copy
from datetime import date
import hashlib
import json
import os
from pathlib import Path
from typing import Annotated
from typing import Any

from fastapi import Depends
from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import Column as SQLColumn
from sqlalchemy import Date
from sqlalchemy import Integer
from sqlalchemy import MetaData
from sqlalchemy import String
from sqlalchemy import Table
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from datatables_backend import USER_ERROR_CODES
from datatables_backend import Column
from datatables_backend import DTParams
from datatables_backend import DTResponse
from datatables_backend import parse_request
from datatables_backend.fastapi import datatables_request_parser
from datatables_backend.fastapi import parse_datatables_request
from datatables_backend.opensearch import IndexColumn
from datatables_backend.opensearch import SearchTable
from datatables_backend.sqlalchemy import SQLTable

from .conftest import opensearch_live
from .conftest import search_client

FIXTURES = Path(__file__).parent / 'fixtures' / 'sveltedt'
REQUESTS_PIN = {
    'repository': 'hniedner/sveltedt',
    'commit': '003742d0980d49cd6b67f8c9677a5f582cab5557',
    'path': 'test/fixtures/connection-requests.json',
    'sha256': '5ad2a40b42ac92d4bab125c163194ac2b5a4205603bb6b9562f7944e36008ed3',
}
REQUESTS_FILE = FIXTURES / 'connection-requests.json'
ANSWERS_FILE = FIXTURES / 'answers.json'
STATES: list[dict[str, Any]] = json.loads(REQUESTS_FILE.read_text(encoding='utf-8'))['states']

# One row for each value a state selects, and decoys: `axb` for the categorical `a.b`, and `Beta Gamma` beside `Beta`.
# Two rows have no `s`, for the empty option; none stores `''`, which is empty on SQL and a value on OpenSearch
# (PRD-F26), so the two would answer it apart. Two rows share the code `k06`, which the second key of the two-key sort
# orders against the tie-break of the one-key sort. Ids are text so both backends order them alike.
ROWS: list[dict[str, Any]] = [
    {'id': 'r01', 'name': 'Beta', 'code': 'k01', 'status': 'active', 'day': '2024-01-05', 'pages': 10},
    {'id': 'r02', 'name': 'Alpha', 'code': 'k06', 'status': 'inactive', 'day': '2024-02-10', 'pages': 20},
    {'id': 'r03', 'name': 'Gamma', 'code': 'k03', 'status': 'a|b', 'day': '2024-03-15', 'pages': 30},
    {'id': 'r04', 'name': 'Zoë', 'code': 'a+b&c=d%', 'status': None, 'day': '2024-04-20', 'pages': 40},
    {'id': 'r05', 'name': 'Delta', 'code': 'k05', 'status': None, 'day': '2024-05-25', 'pages': 50},
    {'id': 'r06', 'name': 'Beta Gamma', 'code': 'k06', 'status': ' x  y ', 'day': '2024-06-30', 'pages': 60},
    {'id': 'r07', 'name': 'Epsilon', 'code': 'k07', 'status': 'a.b', 'day': '2024-07-04', 'pages': 70},
    {'id': 'r08', 'name': 'Eta', 'code': 'k08', 'status': '*+?[]{}\\$^', 'day': '2024-08-08', 'pages': 80},
    {'id': 'r09', 'name': 'Theta', 'code': 'k09', 'status': 'axb', 'day': '2024-09-12', 'pages': 90},
    {'id': 'r10', 'name': 'Iota', 'code': 'k10', 'status': 'x-(1)', 'day': '2024-10-16', 'pages': 100},
]
# The helper's map names `n`, `c` and `s`; `d` and `p` serve the refusals of a date and a number. The wide table's 61
# columns, all reading `name`, take a global search of 16 words to 976 conditions, over PRD-C17's 960.
WIDE = [f'w{number}' for number in range(61)]
FEW = 3  # the most rows a page may ask for on the route `few`, so that all 10 rows are refused (PRD-C12)

# The answer set's routes, each with what a reader of the file is told about it
ROUTES = {
    'items': 'the table id, n, c, s, d, p over `rows`',
    'few': f'the same table, its pages held to {FEW} rows (datatables_request_parser(max_length={FEW}))',
    'wide': 'a table of the 61 columns w0 to w60, each reading the name',
    'ranked': (
        'the table of `items`, whose search text a stand-in semantic search answers with a ranked list of ids '
        '(`semantic` below), the text cleared before `fetch`, as docs/usage.md shows'
    ),
}
#: The stand-in semantic search of the route `ranked`: each text's ids, best first; `r99` is a key no row holds
SEMANTIC: dict[str, list[str]] = {'greek letters': ['r07', 'r03', 'r99', 'r01'], 'nothing alike': []}

sql_metadata = MetaData()
sql_items = Table(
    'items',
    sql_metadata,
    SQLColumn('id', String(3), primary_key=True),
    *(SQLColumn(name, String(20)) for name in ('name', 'code', 'status')),
    SQLColumn('day', Date),
    SQLColumn('pages', Integer),
)
SQL_TABLES = {
    'items': SQLTable(
        sql_items,
        [
            Column('id', searchable=False),
            Column('n', field='name'),
            Column('c', field='code'),
            Column('s', field='status'),
            Column('d', field='day', type='date'),
            Column('p', field='pages', type='number'),
        ],
    ),
    'wide': SQLTable(sql_items, [Column('id', searchable=False), *(Column(name, field='name') for name in WIDE)]),
}
INDEX = 'dtb-test-docs-sveltedt'  # owned by this module: deleted and recreated on every run
INDEX_MAPPING = {
    'properties': {
        'id': {'type': 'keyword'},
        'name': {'type': 'text', 'fields': {'keyword': {'type': 'keyword'}}},
        'code': {'type': 'keyword'},
        'status': {'type': 'keyword'},
        'day': {'type': 'date', 'format': 'strict_date'},
        'pages': {'type': 'integer'},
    }
}
SEARCH_TABLES = {
    'items': SearchTable(
        INDEX,
        [
            IndexColumn('id', text='keyword', searchable=False),
            IndexColumn('n', field='name'),
            IndexColumn('c', field='code', text='keyword'),
            IndexColumn('s', field='status', text='keyword'),
            Column('d', field='day', type='date'),
            IndexColumn('p', field='pages', type='number', number='integer'),
        ],
        unique_key='id',
    ),
    'wide': SearchTable(
        INDEX,
        [IndexColumn('id', text='keyword', searchable=False), *(IndexColumn(name, field='name') for name in WIDE)],
        unique_key='id',
    ),
}

#: Answers a request of a route: the route's name, the parsed request and the app's ranked list in, the response out
Backend = Callable[[str, DTParams, list[str] | None], DTResponse]


def server(backend: Backend, heard: list[DTParams] | None = None) -> TestClient:
    """The routes of ROUTES behind the library's FastAPI dependency, each answering through ``backend``; each request
    read is added to ``heard``."""
    app = FastAPI()
    parsers = {'items': parse_datatables_request, 'few': datatables_request_parser(max_length=FEW)}
    for route in ROUTES:
        app.add_api_route(f'/{route}', endpoint(backend, route, parsers.get(route, parse_datatables_request), heard),
                          methods=['GET', 'POST'])  # fmt: skip
    return TestClient(app)


def endpoint(
    backend: Backend, route: str, parser: Callable[..., Awaitable[DTParams]], heard: list[DTParams] | None
) -> Callable[[DTParams], dict[str, Any]]:
    """The handler of ``route``: the request read by ``parser``, answered by ``backend`` on the route's table (`few`
    reads the table of `items`)."""
    table = 'wide' if route == 'wide' else 'items'

    def answer(params: Annotated[DTParams, Depends(parser)]) -> dict[str, Any]:
        if heard is not None:
            heard.append(params)
        ranked = None
        if route == 'ranked' and (text := params.search.value.strip()):
            ranked = SEMANTIC.get(text, [])
            params.search = params.search.model_copy(update={'value': ''})
        return backend(table, params, ranked).to_dict()

    return answer


@pytest.fixture
def sqlite() -> Iterator[Backend]:
    # One connection the test client's worker thread may use too
    engine = create_engine('sqlite://', poolclass=StaticPool, connect_args={'check_same_thread': False})
    sql_metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(sql_items.insert(), [{**row, 'day': date.fromisoformat(row['day'])} for row in ROWS])

    def backend(route: str, params: DTParams, ranked: list[str] | None) -> DTResponse:
        with Session(engine) as session:
            return SQL_TABLES[route].fetch_sync(params, session, ranked=ranked)

    yield backend
    engine.dispose()


def stated(request: dict[str, Any]) -> dict[str, Any]:
    """What a request states, in the JSON form: its paging, its searches and its columns, and the order as column and
    direction (the order's `name` is matched to a column by the parser and kept nowhere)."""
    return {
        'draw': request['draw'],
        'start': request['start'],
        'length': request['length'],
        'search': {'value': request['search']['value'], 'regex': request['search']['regex']},
        'columns': [
            {
                key: column[key]
                for key in ('data', 'name', 'searchable', 'orderable')
                if key in column  # the JSON form names every key; a parsed column holds them all
            }
            | {'search': {'value': column['search']['value'], 'regex': column['search']['regex']}}
            for column in request['columns']
        ],
        'order': [{'column': entry['column'], 'dir': entry['dir']} for entry in request.get('order', [])],
    }


@pytest.mark.parametrize('state', STATES, ids=[state['name'] for state in STATES])
def test_every_form_of_a_state_is_read_as_the_request_the_fixture_states(state: dict[str, Any], sqlite: Backend):
    """#48: the bracketed and the dotted form, each posted as a form and sent as a query string, and the JSON object
    posted as JSON, are read through the FastAPI dependency as one request, and it is the request the JSON object
    states: no blank value dropped, white space and `+`, `&`, `=`, `%`, `|` and `ë` kept, no order for no sort."""
    heard: list[DTParams] = []
    client = server(sqlite, heard)
    form = {'content-type': 'application/x-www-form-urlencoded'}
    for kind in ('bracketed', 'dotted'):
        body = state[kind]['body']
        assert client.post('/items', content=body, headers=form).status_code == 200
        assert client.get(f'/items?{body}').status_code == 200
    assert client.post('/items', json=state['json']).status_code == 200
    expected = parse_request(state['json'])
    assert heard == [expected] * 5
    assert stated(expected.model_dump()) == stated(state['json'])


def answer_set(client: TestClient) -> dict[str, Any]:
    """The answers of ``client``'s server to every state and to each refusal, as the answer set holds them."""

    def sent(route: str, request: dict[str, Any]) -> dict[str, Any]:
        response = client.post(f'/{route}', json=request)
        return {'route': route, 'status': response.status_code, 'body': response.json()}

    answers = [{'state': state['name'], **sent('items', state['json'])} for state in STATES]
    refusals = [{'refusal': name, **sent(route, request), 'request': request} for name, route, request in REFUSALS]
    ranked = [{'ranked': name, **sent('ranked', request), 'request': request} for name, request in RANKED]
    return {
        'about': (
            "datatables-backend's answers to SvelteDT's request fixtures (datatables-backend#48): each state of the "
            'requests file answered, then one request for each user-error code and one refused with 422, then three '
            'requests of a ranked list of keys (PRD-F48, hniedner/sveltedt#1730). The routes are described in '
            '`routes`; each answer is the HTTP status and the JSON body the route sent.'
        ),
        'requests': REQUESTS_PIN,
        'routes': ROUTES,
        'semantic': SEMANTIC,
        'rows': ROWS,
        'answers': answers,
        'refusals': refusals,
        'ranked': ranked,
    }


def refusal(change: Callable[[dict[str, Any]], object]) -> dict[str, Any]:
    """The first state's request with the columns `d` and `p` added, then changed by ``change``."""
    request = copy.deepcopy(STATES[0]['json'])
    request['columns'] += [
        {'data': data, 'name': '', 'searchable': True, 'orderable': True, 'search': {'value': '', 'regex': False}}
        for data in ('d', 'p')
    ]
    change(request)
    return request


def criterion(column: str, value: str) -> dict[str, Any]:
    """A SearchBuilder tree of one equality ``column = value``."""
    leaf = {'condition': '=', 'data': column, 'origData': column, 'type': 'string', 'value': [value]}
    return {'searchBuilder': {'logic': 'AND', 'criteria': [leaf]}}


def wide_request() -> dict[str, Any]:
    """The 61 columns of the wide table, searched for 16 words."""
    column = {'name': '', 'searchable': True, 'orderable': True, 'search': {'value': '', 'regex': False}}
    words = ' '.join(f'w{number}' for number in range(16))
    return {
        'draw': 1,
        'start': 0,
        'length': 10,
        'search': {'value': words, 'regex': False},
        'columns': [{'data': name, **column} for name in WIDE],
    }


# (the refusal's name, its route, its request), in PRD-E2's order of the codes, then the 422
REFUSALS: list[tuple[str, str, dict[str, Any]]] = [
    ('invalid_filter', 'items', refusal(lambda r: r['columns'][2].update(search={'value': '^(a|b', 'regex': True}))),
    ('invalid_character', 'items', refusal(lambda r: r['search'].update(value='a\x01b'))),
    ('value_too_long', 'items', refusal(lambda r: r['search'].update(value='x' * 256))),
    ('too_many_words', 'items', refusal(lambda r: r['search'].update(value=' '.join('abcdefghijklmnopq')))),
    ('request_too_large', 'wide', wide_request()),
    ('invalid_date', 'items', refusal(lambda r: r.update(criterion('d', '2024-02-30')))),
    ('invalid_number', 'items', refusal(lambda r: r.update(criterion('p', 'ten')))),
    ('page_out_of_range', 'few', refusal(lambda r: r.update(length=-1))),
    ('malformed (422)', 'items', refusal(lambda r: r.update(start='first'))),
]


def searched(text: str, order: list[dict[str, Any]]) -> dict[str, Any]:
    """The first state's request with the global search ``text`` and the ``order``."""
    request = copy.deepcopy(STATES[0]['json'])
    request['search']['value'] = text
    request['order'] = order
    return request


# (the request's name, the request) of the route `ranked`: with no order the rows come in the list's order (PRD-O9),
# with one the list only filters, and a search that found nothing is an empty list, which matches no row
RANKED: list[tuple[str, dict[str, Any]]] = [
    ('a search answered by a list, no order', searched('greek letters', [])),
    ('the same, ordered by n', searched('greek letters', [{'column': 0, 'dir': 'asc', 'name': 'n'}])),
    ('a search answered by an empty list', searched('nothing alike', [])),
]


def checked_answers(client: TestClient) -> None:
    """``client``'s answers are the answer set; with DTB_WRITE_ANSWERS=1 they are written to it first."""
    found = answer_set(client)
    if os.environ.get('DTB_WRITE_ANSWERS') == '1':
        ANSWERS_FILE.write_text(json.dumps(found, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
    assert found == json.loads(ANSWERS_FILE.read_text(encoding='utf-8'))


def test_the_requests_file_is_the_pinned_copy():
    """#48: the requests are SvelteDT's file at the pinned commit, unchanged, so the states read here are the ones its
    helper's test pins; an edit of the copy, or a new copy without a new pin, fails."""
    assert hashlib.sha256(REQUESTS_FILE.read_bytes()).hexdigest() == REQUESTS_PIN['sha256']


def test_sql_gives_the_checked_in_answers(sqlite: Backend):
    """#48: SQLite answers every state and every refusal as the answer set says, so the set SvelteDT reads is what this
    library sends; and each answer is one of DataTables' shapes."""
    checked_answers(server(sqlite))
    answers = json.loads(ANSWERS_FILE.read_text(encoding='utf-8'))
    codes = [entry['body'].get('errorCode') for entry in answers['refusals']]
    assert codes == [name for name, _, _ in REFUSALS[:-1]] + [None]
    assert set(codes[:-1]) == USER_ERROR_CODES  # a code added to the library needs a refusal here
    assert not any('errorCode' in entry['body'] for entry in answers['answers'])  # every state is answered
    for entry in answers['answers'] + answers['refusals'][:-1]:
        assert entry['status'] == 200
        assert {'draw', 'recordsTotal', 'recordsFiltered', 'data'} <= entry['body'].keys()
    assert answers['refusals'][-1]['status'] == 422
    assert answers['refusals'][-1]['body']['detail'].keys() == {'message', 'event', 'parameter', 'draw'}
    # PRD-O9: the list's order without an order, the order with one, no row for an empty list; the stale key is ignored
    ranked = [[row['id'] for row in entry['body']['data']] for entry in answers['ranked']]
    assert ranked == [['r07', 'r03', 'r01'], ['r01', 'r07', 'r03'], []]
    assert [entry['body']['recordsFiltered'] for entry in answers['ranked']] == [3, 3, 0]


@opensearch_live()
def test_opensearch_gives_the_checked_in_answers():
    """#48: a live OpenSearch answers every state and every refusal as SQLite does, byte for byte in the JSON."""
    client = search_client()
    try:
        if client.indices.exists(index=INDEX):  # left by an interrupted run
            client.indices.delete(index=INDEX)
        client.indices.create(index=INDEX, body={'mappings': INDEX_MAPPING, 'settings': {'number_of_replicas': 0}})
        for row in ROWS:
            client.index(
                index=INDEX, id=row['id'], body={key: value for key, value in row.items() if value is not None}
            )
        client.indices.refresh(index=INDEX)

        def backend(route: str, params: DTParams, ranked: list[str] | None) -> DTResponse:
            return SEARCH_TABLES[route].fetch_sync(params, client, ranked=ranked)

        found = answer_set(server(backend))
        assert found == json.loads(ANSWERS_FILE.read_text(encoding='utf-8'))
        client.indices.delete(index=INDEX)
    finally:
        client.close()
