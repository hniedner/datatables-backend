"""The FastAPI dependency: every encoding DataTables can send, and a 422 that never quotes the request."""

from collections.abc import MutableMapping
import json
from typing import Annotated
from typing import Any
from urllib.parse import urlencode

from fastapi import Depends
from fastapi import FastAPI
from fastapi import Form
from fastapi import HTTPException
from fastapi import Request
from fastapi.testclient import TestClient
import pytest
from sqlalchemy.orm import Session

from datatables_backend import Column
from datatables_backend import DTParams
from datatables_backend import DTResponse
from datatables_backend.fastapi import DATATABLES_OPENAPI_REQUEST
from datatables_backend.fastapi import DATATABLES_OPENAPI_RESPONSES
from datatables_backend.fastapi import DataTablesParams
from datatables_backend.fastapi import datatables_request_parser
from datatables_backend.fastapi import parse_datatables_request
from datatables_backend.opensearch import IndexColumn
from datatables_backend.opensearch import SearchTable
from datatables_backend.sqlalchemy import SQLTable

from .conftest import PYTHON_ROW
from .conftest import criterion
from .conftest import people

app = FastAPI()


@app.api_route('/table', methods=['GET', 'POST'])
def table(params: DataTablesParams) -> dict[str, Any]:
    return {'length': params.length, 'columns': [column.key for column in params.columns]}


client = TestClient(app)


def test_a_json_body_is_read():
    response = client.post('/table', json={'length': 5, 'columns': [{'data': 'name'}]})
    assert response.json() == {'length': 5, 'columns': ['name']}


def test_a_get_query_string_is_read():
    response = client.get('/table', params={'length': '15', 'columns[0][data]': 'age'})
    assert response.json() == {'length': 15, 'columns': ['age']}


def test_a_form_post_is_read():
    response = client.post('/table', data={'length': '20', 'columns[0][data]': 'team'})
    assert response.json() == {'length': 20, 'columns': ['team']}


def test_a_malformed_request_answers_422_with_its_draw_naming_only_the_parameter():
    """SPEC-A10.1: FastAPI's own shape, the draw inside `detail`, so a client can still match the answer."""
    response = client.post('/table', data={'draw': '5', 'length': 'my-secret'})
    assert response.status_code == 422
    assert response.json() == {
        'detail': {
            'message': 'Invalid length parameter: send a whole number, as DataTables does.',
            'draw': 5,
            'event': 'datatables_request_malformed',
            'parameter': 'length',
        }
    }


@app.post('/plain')
def plain(params: DTParams) -> dict[str, int]:
    return {'length': params.length}


@pytest.mark.parametrize(
    ('body', 'message'),
    [
        ({'length': 1001}, 'Invalid length parameter: at most 1000 rows per request.'),
        (
            {'columns': [{'data': 'a'}], 'order': [{'column': 1}]},
            "Invalid order parameter: column must be the index of one of the request's columns.",
        ),
    ],
    ids=['length', 'order'],
)
def test_a_route_that_takes_dtparams_as_its_body_answers_fastapis_own_422(body: dict[str, Any], message: str):
    """SPEC-P13.3: FastAPI's validation answer, at the body as a whole, never a page over the ceiling nor a 500."""
    response = TestClient(app, raise_server_exceptions=False).post('/plain', json=body)
    assert response.status_code == 422
    [error] = response.json()['detail']
    assert (error['loc'], error['msg']) == (['body'], message)


def test_the_dependency_keeps_the_default_page_length_limit():
    """SPEC-P13.5: `DataTablesParams` has no setting for the limit, so 1001 rows are refused as `parse_request` refuses
    them."""
    response = client.post('/table', json={'draw': 6, 'length': 1001})
    assert (response.status_code, response.json()) == (
        422,
        {
            'detail': {
                'message': 'Invalid length parameter: at most 1000 rows per request.',
                'draw': 6,
                'event': 'datatables_length_refused',
                'parameter': 'length',
            }
        },
    )


@app.api_route('/wide-table', methods=['GET', 'POST'])
def wide_table(
    params: Annotated[DTParams, Depends(datatables_request_parser(max_length=5000))],
) -> dict[str, int]:
    return {'length': params.length, 'max_length': params.max_length}


@pytest.mark.parametrize('as_form', [False, True], ids=['json', 'form'])
def test_a_parser_made_with_a_higher_max_length_reads_that_many_rows_and_refuses_more(as_form: bool):
    """SPEC-P13.12: `datatables_request_parser(max_length=5000)` answers 5000 rows, as JSON and as a form, with the
    maximum on the params; 5001 is refused with its draw; a route on `DataTablesParams` in the same app still
    refuses 1001, so one route's setting does not leak into the others."""

    def post(path: str, length: int):
        body = {'draw': 6, 'length': length}
        return (
            client.post(path, data={key: str(value) for key, value in body.items()})
            if as_form
            else client.post(path, json=body)
        )

    allowed = post('/wide-table', 5000)
    assert (allowed.status_code, allowed.json()) == (200, {'length': 5000, 'max_length': 5000})
    refused = post('/wide-table', 5001)
    assert (refused.status_code, refused.json()) == (
        422,
        {
            'detail': {
                'message': 'Invalid length parameter: at most 5000 rows per request.',
                'draw': 6,
                'event': 'datatables_length_refused',
                'parameter': 'length',
            }
        },
    )
    assert post('/table', 1001).status_code == 422


@pytest.mark.parametrize(
    ('max_length', 'error'), [(0, ValueError), (True, TypeError), ('5000', TypeError)], ids=['zero', 'bool', 'string']
)
def test_a_parser_made_with_a_bad_max_length_raises_when_made_not_when_a_request_comes(
    max_length: Any, error: type[Exception]
):
    """SPEC-P13.13: the server's mistake surfaces at start-up, from the call itself, before any route is declared or
    request read, as `parse_request` raises it."""
    with pytest.raises(error, match=r'^max_length must be a whole number of at least 1'):
        datatables_request_parser(max_length=max_length)


def test_a_422_leaves_out_a_draw_that_could_not_be_read():
    """SPEC-A10.1: no `draw` key at all, rather than a null or a guess."""
    response = client.post('/table', data={'draw': 'x', 'length': '10'})
    assert (response.status_code, response.json()) == (
        422,
        {
            'detail': {
                'message': 'Invalid draw parameter: send a whole number, as DataTables does.',
                'event': 'datatables_request_malformed',
                'parameter': 'draw',
            }
        },
    )


@pytest.mark.parametrize(
    ('body', 'event', 'parameter'),
    [
        ({'length': 'abc'}, 'datatables_request_malformed', 'length'),
        ({'length': 1001}, 'datatables_length_refused', 'length'),
        ({'order': [{'column': 7}], 'columns': [{'data': 'a'}]}, 'datatables_request_malformed', 'order'),
    ],
    ids=['not a number', 'page too long', 'order column'],
)
def test_a_422_says_which_event_and_which_parameter(body: dict[str, Any], event: str, parameter: str):
    """SPEC-A10.2: a client branches on `detail.event` and `detail.parameter` rather than on the message's text, so the
    wording can improve without breaking it. The same fields `parse_request` logs and `MalformedRequestError` holds."""
    response = client.post('/table', json={'draw': 4, **body})
    assert response.status_code == 422
    detail = response.json()['detail']
    assert (detail['event'], detail['parameter'], detail['draw']) == (event, parameter, 4)
    assert isinstance(detail['message'], str)


@pytest.mark.parametrize('content', [b'{}', b'\xff\xfe'], ids=['no parameter', 'not UTF-8'])
def test_a_422_that_names_no_parameter_has_an_event_and_no_parameter_key(content: bytes):
    """SPEC-A10.3: `detail.event` is always there, also on the two refusals that name no request parameter (an empty
    request, a body that is no text), and `detail.parameter` is then absent, not null: a client tests the key."""
    response = client.post('/table', content=content, headers={'content-type': 'application/json'})
    assert response.status_code == 422
    detail = response.json()['detail']
    assert detail['event'] == 'datatables_request_malformed'
    assert 'parameter' not in detail


def test_a_422_never_carries_the_value_or_the_key_the_client_sent():
    """SPEC-A10.4: `event` and `parameter` are fixed names of the library's own, so a marker in a value and in a key
    the client chose reaches neither them nor any other part of the body."""
    response = client.post('/table', json={'draw': 1, 'length': 'VALUE-MARK', 'KEY-MARK': 1})
    assert response.status_code == 422
    assert 'MARK' not in response.text
    assert response.json()['detail']['parameter'] == 'length'


@app.api_route('/echo', methods=['GET', 'POST', 'PUT'])
def echo(params: DataTablesParams) -> dict[str, Any]:
    return {'draw': params.draw, 'search': params.search.value}


#: The request with `draw` 2 and the search `body`, and the one the query string must never contribute
SENT = {'draw': 2, 'search': {'value': 'body', 'regex': False}}
AS_JSON = json.dumps(SENT)
AS_FORM = 'draw=2&search%5Bvalue%5D=body&search%5Bregex%5D=false'
IN_THE_QUERY = 'draw=1&search%5Bvalue%5D=query&search%5Bregex%5D=false'
#: What `submitAs: 'json'` alone sends: DataTables' default Content-Type is the form's, and it sets JSON only if none is
#: set (dataTables.mjs:621, :643-645), so the JSON body travels under this one
FORM_TYPE = 'application/x-www-form-urlencoded; charset=UTF-8'
BODY_READ = {'draw': 2, 'search': 'body'}
NO_PARAMETER = 'The table request holds no DataTables parameter: send them as a JSON object or as a form.'
MALFORMED = 'The table request is malformed: send it as a JSON object or as a form.'


@pytest.mark.parametrize(
    'content_type',
    ['application/json', 'application/json; charset=utf-8', FORM_TYPE, 'text/plain', ''],
    ids=['json', 'json-charset', 'form-type', 'plain', 'none'],
)
def test_a_json_object_is_read_whatever_its_content_type(content_type: str):
    """SPEC-A9.2, SPEC-A9.4: DataTables' `submitAs: 'json'` keeps the form Content-Type unless the page sets one."""
    response = client.post('/echo', content=AS_JSON, headers={'content-type': content_type})
    assert (response.status_code, response.json()) == (200, BODY_READ)


@pytest.mark.parametrize(
    'content_type',
    ['application/x-www-form-urlencoded', FORM_TYPE, 'text/plain', ''],
    ids=['form', 'form-charset', 'plain', 'none'],
)
def test_a_form_body_is_read_whatever_its_content_type(content_type: str):
    """SPEC-A9.5: any body that is no JSON object is read as a form."""
    response = client.post('/echo', content=AS_FORM, headers={'content-type': content_type})
    assert (response.status_code, response.json()) == (200, BODY_READ)


@app.post('/ticked')
def ticked(params: DataTablesParams) -> list[list[str]]:
    return [column.columnControl.list for column in params.columns]


@pytest.mark.parametrize('content_type', ['text/plain', FORM_TYPE])
def test_a_form_value_of_empty_text_is_a_value(content_type: str):
    """SPEC-A9.5, SPEC-F45.1: ColumnControl sends a ticked "Empty" option as `[list][0]=`. Left out as blank, the only
    ticked option would be a filter dropped with no sign, and one beside others would leave a gap in the list."""
    fields = [('columns[0][data]', 'team'), ('columns[0][columnControl][list][0]', '')]
    response = client.post('/ticked', content=urlencode(fields), headers={'content-type': content_type})
    assert (response.status_code, response.json()) == (200, [['']])


def test_a_multipart_form_is_read():
    """SPEC-A9.5: a body under `multipart/form-data` goes through Starlette's parser, a file field beside it ignored."""
    response = client.post(
        '/echo', data={'draw': '2', 'search[value]': 'body'}, files={'upload': ('a.txt', b'x', 'text/plain')}
    )
    assert (response.status_code, response.json()) == (200, BODY_READ)


@pytest.mark.parametrize('body', [AS_JSON, AS_FORM], ids=['json', 'form'])
def test_the_body_is_read_and_the_query_string_is_never_merged_into_it(body: str):
    """SPEC-A9.1: DataTables appends its cache-buster `_` to the query of a POST; a merge would also apply the query's
    search, `query`, and empty the page. The `_` of DataTables' own request is in the query here."""
    response = client.post(f'/echo?_=1700&{IN_THE_QUERY}', content=body, headers={'content-type': FORM_TYPE})
    assert (response.status_code, response.json()) == (200, BODY_READ)


@pytest.mark.parametrize('method', ['GET', 'POST', 'PUT'])
@pytest.mark.parametrize('body', [b'', b' \n '], ids=['empty', 'white-space'])
def test_the_query_string_is_read_when_there_is_no_body(method: str, body: bytes):
    """SPEC-A9.3: for every method, and a body of white space is none."""
    response = client.request(method, f'/echo?{IN_THE_QUERY}', content=body)
    assert (response.status_code, response.json()) == (200, {'draw': 1, 'search': 'query'})


@pytest.mark.parametrize(
    'content_type', ['application/json', FORM_TYPE, 'text/plain', ''], ids=['json', 'form', 'plain', 'none']
)
@pytest.mark.parametrize(
    'body', ['{not json', '[1]', '"x"', 'null', '{"x": 1}', '{"draw":', '[["draw", "1"], ["length", "5"]]'], ids=repr
)
def test_a_body_that_is_no_json_object_and_no_form_answers_422_that_says_what_to_send(content_type: str, body: str):
    """SPEC-A9.6: it falls to the form rule, which finds no DataTables parameter."""
    response = client.post('/echo', content=body, headers={'content-type': content_type})
    assert (response.status_code, response.json()) == (
        422,
        {'detail': {'message': NO_PARAMETER, 'event': 'datatables_request_malformed'}},
    )


@pytest.mark.parametrize('content_type', ['application/json', FORM_TYPE, 'text/plain'], ids=['json', 'form', 'plain'])
@pytest.mark.parametrize(
    ('body', 'message'),
    [
        ('[' * 700_000, NO_PARAMETER),
        ('{"a":' * 150_000, NO_PARAMETER),
        # This one decodes on some Pythons and not on others, so the message is not compared
        ('{"draw": 1, "x": ' + '[' * 300_000 + ']' * 300_000 + '}', None),
    ],
    ids=['open-list', 'open-object', 'closed'],
)
def test_a_body_nested_deeper_than_it_can_be_decoded_answers_422_never_500(
    content_type: str, body: str, message: str | None
):
    """SPEC-A9.7: the decoder's `RecursionError` is a refusal, not a server error a client can cause; a body that does
    not decode falls to the form rule. Each body is under the 1 MB Starlette allows a form field."""
    response = TestClient(app, raise_server_exceptions=False).post(
        '/echo', content=body, headers={'content-type': content_type}
    )
    assert response.status_code == 422
    if message:
        assert response.json() == {'detail': {'message': message, 'event': 'datatables_request_malformed'}}


def test_a_body_of_two_megabytes_nested_deeper_than_it_can_be_decoded_answers_422_never_500():
    """SPEC-A9.7 for a body Starlette's form parser would refuse (HTTP 400): under a JSON Content-Type there is none."""
    response = TestClient(app, raise_server_exceptions=False).post(
        '/echo', content='{"a":' * 400_000, headers={'content-type': 'application/json'}
    )
    assert response.status_code == 422


def column_control_form(columns: int) -> list[tuple[str, str]]:
    """The fields DataTables posts for ``columns`` columns with a ColumnControl search and a list value each, ordered
    by each: 14 a column."""
    fields = [('draw', '2'), ('start', '0'), ('length', '10'), ('search[value]', ''), ('search[regex]', 'false')]
    for i in range(columns):
        column = f'columns[{i}]'
        fields += [
            (f'{column}[data]', f'c{i}'),
            (f'{column}[name]', ''),
            (f'{column}[searchable]', 'true'),
            (f'{column}[orderable]', 'true'),
            (f'{column}[search][value]', ''),
            (f'{column}[search][regex]', 'false'),
            (f'{column}[columnControl][search][value]', ''),
            (f'{column}[columnControl][search][logic]', 'contains'),
            (f'{column}[columnControl][search][type]', 'text'),
            (f'{column}[columnControl][list][0]', f'v{i}'),
            (f'{column}[columnControl][search][mask]', ''),
            (f'{column}[columnControl][search][negate]', 'false'),
            (f'order[{i}][column]', str(i)),
            (f'order[{i}][dir]', 'asc'),
        ]
    return fields


@pytest.mark.parametrize(('content_type', 'columns'), [('text/plain', 1024), (FORM_TYPE, 1024)])
def test_a_form_of_more_than_a_thousand_fields_is_read(content_type: str, columns: int):
    """SPEC-A9.8: a form is held to the values PRD-P22 allows, under any Content-Type. Starlette's limit of 1,000
    fields refused a form of 70 ColumnControl columns, which DataTables posts by default, while the same request was
    read as JSON. The 1,024 columns PRD-P22 allows, ordered by each, are 14,341 fields. A multipart form, which
    DataTables never posts, keeps Starlette's limit."""
    fields = column_control_form(columns)
    response = client.post('/echo', content=urlencode(fields), headers={'content-type': content_type})
    assert (len(column_control_form(1024)), response.status_code, response.json()) == (
        14_341,
        200,
        {'draw': 2, 'search': ''},
    )


@pytest.mark.parametrize('content_type', ['text/plain', FORM_TYPE])
def test_a_form_of_more_fields_than_values_allowed_is_refused(content_type: str):
    """SPEC-A9.8: a form of more fields than PRD-P22's 32,768 values is malformed, before the fields are read."""
    body = urlencode([('draw', '2'), *((f'x{i}', '') for i in range(32_768))])
    response = client.post('/echo', content=body, headers={'content-type': content_type})
    assert (response.status_code, response.json()) == (
        422,
        {'detail': {'message': MALFORMED, 'event': 'datatables_request_malformed'}},
    )


TWO_MEBIBYTES = 2 * 1024 * 1024


@app.post('/echo-body')
async def echo_body(params: DataTablesParams, request: Request) -> dict[str, Any]:
    return {'draw': params.draw, 'body': (await request.body()).decode(), 'form': dict(await request.form())}


@pytest.mark.parametrize('body', [AS_JSON, AS_FORM], ids=['json', 'form'])
def test_the_body_the_dependency_read_is_still_there_for_the_handler(body: str):
    """SPEC-A9.11: the dependency reads the body from its stream, which Starlette then holds as consumed: a handler
    that read it too, `request.body()` or `request.form()`, raised and answered 500."""
    response = client.post('/echo-body', content=body, headers={'content-type': FORM_TYPE})
    assert (response.status_code, response.json()['draw'], response.json()['body']) == (200, 2, body)


def query_only(query: bytes) -> Request:
    """A GET of ``query`` with no body, as a server hands it over: the test client refuses so long a URL."""

    async def receive() -> dict[str, Any]:
        return {'type': 'http.request', 'body': b'', 'more_body': False}

    return Request({'type': 'http', 'method': 'GET', 'path': '/', 'headers': [], 'query_string': query}, receive)


async def test_a_query_string_over_two_mebibytes_is_answered_413_before_it_is_read():
    """SPEC-A9.10 for a GET: the query string is held to the body's 2 MiB; 2.1 MB of `x=&` pairs held 101 MB. One of exactly
    2 MiB is read, as the message says."""
    query = b'draw=2&x='
    longest = query + b'a' * (TWO_MEBIBYTES - len(query))
    assert (await parse_datatables_request(query_only(longest))).draw == 2
    with pytest.raises(HTTPException):
        await parse_datatables_request(query_only(longest + b'a'))
    with pytest.raises(HTTPException) as refused:
        await parse_datatables_request(query_only(b'x=&' * 700_000))
    assert (refused.value.status_code, refused.value.detail) == (
        413,
        {
            'message': 'The table request is larger than 2 MiB: send fewer columns or shorter values.',
            'event': 'datatables_request_too_large',
        },
    )


@pytest.mark.parametrize('content_type', ['application/json', FORM_TYPE])
def test_a_body_over_two_mebibytes_is_answered_413_before_it_is_read(content_type: str):
    """SPEC-A9.10: the body is read up to 2 MiB and a longer one refused with 413: nothing bounded it, so keys the
    library ignores were decoded and re-encoded (3 MB of them held 80 MB). 1,024 columns as DataTables sends them with
    ColumnControl, ordered by each, are 272 KB as JSON and 582 KB as a form."""
    body = '{"draw": 2, "x": "' + 'a' * TWO_MEBIBYTES + '"}'
    response = client.post('/echo', content=body, headers={'content-type': content_type})
    assert (response.status_code, response.json()) == (
        413,
        {
            'detail': {
                'message': 'The table request is larger than 2 MiB: send fewer columns or shorter values.',
                'event': 'datatables_request_too_large',
            }
        },
    )


def test_a_body_of_exactly_two_mebibytes_is_read_and_one_byte_more_is_not():
    """SPEC-A9.10: the bound is the 2 MiB the message names, and a body at it, of many keys of the app's own, none sent
    twice, is read."""
    start = json.dumps({'draw': 2, **{f'app{number}': number for number in range(1_000)}})[:-1] + ', "x": "'
    body = start + 'a' * (TWO_MEBIBYTES - len(start) - 2) + '"}'
    assert len(body) == TWO_MEBIBYTES
    response = client.post('/echo', content=body, headers={'content-type': 'application/json'})
    assert (response.status_code, response.json()) == (200, {'draw': 2, 'search': ''})
    longer = client.post('/echo', content=body + ' ', headers={'content-type': 'application/json'})
    assert longer.status_code == 413


@pytest.mark.parametrize(
    'body', ['{"draw": 2, "length": 10, "length": 25}', '{"draw": 2, "search": {"value": "a", "value": "b"}}']
)
def test_a_json_body_that_repeats_a_key_is_answered_422(body: str):
    """SPEC-A9.9: a repeated key is refused, as in a form (SPEC-P6); JSON decoding kept the last, so the page or the
    search the server read could differ from what a proxy or a log in front of it read."""
    response = client.post('/echo', content=body, headers={'content-type': 'application/json'})
    assert (response.status_code, response.json()) == (
        422,
        {'detail': {'message': MALFORMED, 'event': 'datatables_request_malformed'}},
    )


@pytest.mark.parametrize('content_type', ['text/plain', FORM_TYPE])
def test_a_form_that_is_not_utf_8_is_answered_422(content_type: str):
    """A form is read as UTF-8 under any Content-Type: Starlette's parser read the form type's raw bytes as Latin-1,
    so `\\xff` reached the search as `ÿ`."""
    response = client.post('/echo', content=b'draw=2&search[value]=\xff', headers={'content-type': content_type})
    assert (response.status_code, response.json()) == (
        422,
        {'detail': {'message': MALFORMED, 'event': 'datatables_request_malformed'}},
    )


def test_a_multipart_form_starlette_refuses_is_answered_422():
    """SPEC-A9.8: a multipart form with a field longer than Starlette reads (1 MB); its parser answered its own HTTP
    400."""
    parts = f'--b\r\nContent-Disposition: form-data; name="draw"\r\n\r\n{"2" * 1_100_000}\r\n'
    response = client.post(
        '/echo', content=f'{parts}--b--\r\n', headers={'content-type': 'multipart/form-data; boundary=b'}
    )
    assert (response.status_code, response.json()) == (
        422,
        {'detail': {'message': MALFORMED, 'event': 'datatables_request_malformed'}},
    )


def test_a_json_body_over_a_megabyte_is_read_under_a_form_content_type():
    """SPEC-A9.4: a JSON body is read as JSON under the form Content-Type, whatever its size within PRD-P22's bounds;
    no form parser sees it, whose limit of fields would refuse 1,000 columns."""
    body = json.dumps({'draw': 2, 'columns': [{'data': f'{i:04}' + 'c' * 1100} for i in range(1000)]})
    assert len(body) > 1_048_576
    response = client.post('/echo', content=body, headers={'content-type': FORM_TYPE})
    assert (response.status_code, response.json()) == (200, {'draw': 2, 'search': ''})


docs = SearchTable(
    'docs',
    [Column('name'), Column('made', type='date'), IndexColumn('price', type='number', number='double')],
    unique_key='name',
    max_result_window=3,
)
no_server: Any = object()  # the cases of `wide` below are refused before a server would be asked


class CountsOnly:
    """A server that answers a count and nothing else: a page search on this path fails loudly (no `search`)."""

    def count(self, *, index: str, body: Any) -> dict[str, Any]:
        return {'count': 10, '_shards': {'total': 1, 'successful': 1, 'failed': 0}}


@app.post('/docs')
def answer(params: DataTablesParams) -> DTResponse:
    # Every case below is a mistake found before a server is asked, but a page out of range, which asks for counts
    return docs.fetch_sync(params, CountsOnly())  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ('extra', 'code'),
    [
        (criterion('name', '<', 'a'), 'invalid_filter'),
        ({'search': {'value': '\t'}}, 'invalid_character'),
        ({'search': {'value': 'a' * 256}}, 'value_too_long'),
        ({'search': {'value': ' '.join(['w'] * 17)}}, 'too_many_words'),
        (criterion('made', '=', '2024-13-01'), 'invalid_date'),
        (criterion('price', '=', 'abc'), 'invalid_number'),
        ({'start': 4, 'length': 3}, 'page_out_of_range'),
    ],
)
def test_a_user_error_of_each_code_answers_http_200_with_its_code(extra: dict[str, Any], code: str):
    """SPEC-A11.2: one case per code; the dependency takes no option that changes the status."""
    columns = [{'data': name, 'searchable': True, 'orderable': True} for name in ('name', 'made', 'price')]
    response = client.post('/docs', json={'draw': 3, 'columns': columns, **extra})
    assert response.status_code == 200
    assert (response.json()['draw'], response.json()['errorCode']) == (3, code)


wide = SearchTable('docs', [Column(f't{number}', field='title') for number in range(61)], unique_key='t0')


@app.post('/wide')
def answer_wide(params: DataTablesParams) -> DTResponse:
    return wide.fetch_sync(params, no_server)


def test_a_request_over_the_budget_answers_http_200_with_its_code():
    """SPEC-A11.3, PRD-A11, PRD-C17: 16 words over 61 columns are 976 conditions. It catches an adapter that answers
    a code it does not know with another status, which no other case here shows: the code is new."""
    columns = [{'data': f't{number}', 'searchable': True, 'orderable': True} for number in range(61)]
    body = {'draw': 4, 'columns': columns, 'search': {'value': ' '.join(f'w{number}' for number in range(16))}}
    response = client.post('/wide', json=body)
    assert response.status_code == 200
    assert (response.json()['draw'], response.json()['errorCode']) == (4, 'request_too_large')


def people_app(session: Session, **options: Any) -> FastAPI:
    """An app whose route returns the answer itself, annotated `-> DTResponse`, rather than `to_dict()`; its table is
    built with ``options``."""
    sql_app = FastAPI()
    people_table = SQLTable(people, [Column('id'), Column('age')], **options)

    @sql_app.post('/people')
    def answer_people(params: DataTablesParams) -> DTResponse:
        return people_table.fetch_sync(params, session)

    return sql_app


PEOPLE_COLUMNS = [{'data': name, 'searchable': True, 'orderable': True} for name in ('id', 'age')]


def test_a_user_error_over_sql_answers_http_200_with_the_whole_body(session: Session):
    """SPEC-A11.1, SPEC-R5.4: `=` `abc` on `age` is `invalid_number`, and the body is the 200 answer a client reads,
    without the unset option lists."""
    response = TestClient(people_app(session)).post(
        '/people', json={'draw': 3, 'columns': PEOPLE_COLUMNS, **criterion('age', '=', 'abc')}
    )
    assert response.status_code == 200
    body = response.json()
    assert isinstance(body['error'], str) and body['error']
    assert body == {
        'draw': 3,
        'recordsTotal': 0,
        'recordsFiltered': 0,
        'data': [],
        'error': body['error'],
        'errorCode': 'invalid_number',
    }


def test_a_route_annotated_dtresponse_answers_a_success_with_only_the_four_keys(session: Session):
    """SPEC-R5.4: it catches the `error: null`, `errorCode: null` and null option lists beside the rows, and a fix that
    overrides the `model_dump` methods, which FastAPI's serialiser never calls, instead of the model's serialiser."""
    response = TestClient(people_app(session)).post(
        '/people', json={'draw': 7, 'columns': PEOPLE_COLUMNS, **criterion('age', '=', '31')}
    )
    assert (response.status_code, response.json()) == (
        200,
        {'draw': 7, 'recordsTotal': 5, 'recordsFiltered': 2, 'data': [{'id': 1, 'age': 31}, {'id': 4, 'age': 31}]},
    )


def test_a_route_annotated_dtresponse_answers_a_bounded_count_with_its_key(session: Session):
    """SPEC-C20.8: A table bounded at 1 answers a search 2 rows match with `recordsFiltered` 1 and
    `recordsFilteredBounded` true in the body FastAPI sends, beside the four keys. Catches the key left out of the
    model's serializer, which FastAPI calls instead of `to_dict`."""
    options: dict[str, Any] = {'max_filtered_count': 1}
    response = TestClient(people_app(session, **options)).post(
        '/people', json={'draw': 7, 'columns': PEOPLE_COLUMNS, **criterion('age', '=', '31')}
    )
    assert (response.status_code, response.json()) == (
        200,
        {
            'draw': 7,
            'recordsTotal': 5,
            'recordsFiltered': 1,
            'data': [{'id': 1, 'age': 31}],
            'recordsFilteredBounded': True,
        },
    )


def test_a_route_annotated_dtresponse_still_documents_the_left_out_keys_as_optional(session: Session):
    """SPEC-R5.4, SPEC-C20.8: leaving the unset keys out of the dump must not take them out of the route's OpenAPI
    answer, which a client generator types from: it catches a serializer whose return type (`dict[str, Any]`, say)
    replaces the model's schema, and one that marks a left-out key required. `recordsFilteredBounded`, sent only by a
    table with a bound on its filtered count, is one of them."""
    document = people_app(session).openapi()
    schema = document['paths']['/people']['post']['responses']['200']['content']['application/json']['schema']
    if '$ref' in schema:  # an inline schema, which a serializer's return type gives, is checked as it is
        schema = document['components']['schemas'][schema['$ref'].removeprefix('#/components/schemas/')]
    left_out = {'error', 'errorCode', 'searchPanes', 'columnControl', 'searchBuilder', 'recordsFilteredBounded'}
    assert left_out <= set(schema.get('properties', {})), schema
    assert not left_out & set(schema.get('required', []))


#: An app answering the same page of `PYTHON_ROW` from a route with no return annotation that returns `to_dict()`, the
#: commonest way to write one, which FastAPI writes through its own `jsonable_encoder`, and as the answer itself under
#: `-> DTResponse`, which Pydantic writes
rows_app = FastAPI()


@rows_app.get('/unannotated')
def unannotated():  # the route under test has no return annotation
    return DTResponse(draw=1, recordsTotal=1, recordsFiltered=1, data=[PYTHON_ROW]).to_dict()


@rows_app.get('/as-answer')
def as_answer() -> DTResponse:
    return DTResponse(draw=1, recordsTotal=1, recordsFiltered=1, data=[PYTHON_ROW])


def test_a_route_without_annotation_returning_to_dict_sends_the_bytes_a_route_annotated_dtresponse_sends():
    """PRD-R5: a FastAPI route with no return annotation that returns `to_dict()` sends a page of dates, a duration, a
    Decimal, a set, NaN and the rest (`PYTHON_ROW`) as the same bytes as a route annotated `-> DTResponse`. FastAPI's
    `jsonable_encoder` wrote Python values its own way: a `Decimal` as a number, a duration as seconds, and NaN failed
    the route. A route annotated `-> dict[str, Any]` is written by Pydantic and sent these bytes already."""
    client_of_rows = TestClient(rows_app)
    unannotated_sent, as_answer_sent = client_of_rows.get('/unannotated'), client_of_rows.get('/as-answer')
    assert (unannotated_sent.status_code, as_answer_sent.status_code) == (200, 200)
    assert unannotated_sent.content == as_answer_sent.content


async def _answer_to_a_client_that_goes_away(messages: list[dict[str, Any]]) -> list[MutableMapping[str, Any]]:
    """The ASGI messages `app` sends for a POST whose client sends ``messages`` and then disconnects. Nothing is
    caught here: an exception that leaves the app fails the caller."""
    scope = {
        'type': 'http',
        'asgi': {'version': '3.0'},
        'http_version': '1.1',
        'method': 'POST',
        'scheme': 'http',
        'path': '/table',
        'raw_path': b'/table',
        'query_string': b'',
        'headers': [(b'content-type', b'application/json')],
        'client': ('testclient', 50000),
        'server': ('testserver', 80),
    }
    pending = iter(messages)
    sent: list[MutableMapping[str, Any]] = []

    async def receive() -> MutableMapping[str, Any]:
        return next(pending, {'type': 'http.disconnect'})

    async def send(message: MutableMapping[str, Any]) -> None:
        sent.append(message)

    await app(scope, receive, send)
    return sent


@pytest.mark.parametrize(
    'messages',
    [
        [],
        [{'type': 'http.request', 'body': b'{"length": 5, "columns": [{"da', 'more_body': True}],
    ],
    ids=['before the body', 'in the middle of the body'],
)
async def test_a_client_that_disconnects_while_the_body_is_read_is_answered_400_and_raises_nothing(
    messages: list[dict[str, Any]],
):
    """SPEC-A9.9: a disconnect is neither the integrator's nor the user's mistake, so it is no 422 (PRD-E6), and no
    exception leaves the dependency for the server to log as an unhandled error. The answer is HTTP 400 with a text
    that names no value and says what to do; its `detail` is that text alone, with no `draw`, since the body was never
    read (unlike the 422, PRD-A10)."""
    sent = await _answer_to_a_client_that_goes_away(messages)
    assert sent[0]['type'] == 'http.response.start'
    assert sent[0]['status'] == 400
    body = b''.join(message.get('body', b'') for message in sent[1:])
    assert json.loads(body) == {
        'detail': 'The request body could not be read: the client disconnected; send the request again.'
    }


documented = FastAPI()


@documented.post('/items/table', responses=DATATABLES_OPENAPI_RESPONSES, openapi_extra=DATATABLES_OPENAPI_REQUEST)
def documented_table(params: DataTablesParams) -> dict[str, Any]:
    """The README's route: the answer as `to_dict()` gives it, under a plain `dict` annotation."""
    return DTResponse(draw=params.draw).to_dict()


DOCUMENT = documented.openapi()
OPERATION = DOCUMENT['paths']['/items/table']['post']


def resolved(schema: dict[str, Any]) -> dict[str, Any]:
    """`schema`, or the component its `$ref` names."""
    while '$ref' in schema:
        schema = DOCUMENT['components']['schemas'][schema['$ref'].removeprefix('#/components/schemas/')]
    return schema


def documented_body(status: str) -> dict[str, Any]:
    return resolved(OPERATION['responses'][status]['content']['application/json']['schema'])


def conforms(value: object, schema: dict[str, Any]) -> bool:
    """Enough of JSON Schema for the error bodies: an object's required and allowed keys, recursively, and a type."""
    schema = resolved(schema)
    match schema.get('type'):
        case 'object':
            return (
                isinstance(value, dict)
                and set(schema.get('required', [])) <= set(value)
                and set(value) <= set(schema['properties'])
                and all(conforms(item, schema['properties'][key]) for key, item in value.items())
            )
        case 'string':
            return isinstance(value, str)
        case 'integer':
            return isinstance(value, int)
        case other:
            raise AssertionError(f'not modelled here: {other}')


@pytest.mark.parametrize(
    'form', [{'draw': '5', 'length': 'x'}, {'draw': 'x', 'length': '10'}], ids=['with draw', 'draw unreadable']
)
def test_the_documented_422_is_the_object_a_malformed_request_gets(form: dict[str, str]):
    """SPEC-A13.1: the document states the 422 the adapter sends, an object under `detail` with `message` and
    `draw` when it could be read, not FastAPI's default list of validation errors."""
    response = TestClient(documented).post('/items/table', data=form)
    assert response.status_code == 422
    assert conforms(response.json(), documented_body('422'))
    assert not conforms({'detail': [{'loc': ['body'], 'msg': 'x', 'type': 'x'}]}, documented_body('422'))


def test_the_documented_422_describes_event_and_parameter():
    """SPEC-A13.5: the 422 schema lists `event` (a string the body always has, so required) and `parameter` (a string,
    present only when the error names a request parameter), beside `message` and `draw`, so a generated client has
    the fields the adapter sends."""
    detail = resolved(documented_body('422')['properties']['detail'])
    assert {'message', 'draw', 'event', 'parameter'} <= set(detail['properties'])
    assert {'message', 'event'} <= set(detail['required'])
    assert not {'draw', 'parameter'} & set(detail['required'])
    sent = {'message': 'm', 'event': 'datatables_length_refused', 'parameter': 'length', 'draw': 1}
    assert conforms({'detail': sent}, documented_body('422'))


def test_the_documented_answer_is_the_response_with_its_error_code():
    """SPEC-A13.2: under the README's `-> dict[str, Any]` route, the 200 is the answer's own schema, with `errorCode`
    beside `error`, and the disconnect's 400 is documented too. The components, which a client generator turns into
    type names, have the library's public names (owner 2026-11-29), never a private class's."""
    assert set(OPERATION['responses']) == {'200', '400', '422'}
    assert set(documented_body('200')['properties']) == {
        'draw',
        'recordsTotal',
        'recordsFiltered',
        'recordsFilteredBounded',
        'data',
        'error',
        'errorCode',
        'searchPanes',
        'columnControl',
        'searchBuilder',
    }
    assert conforms({'detail': _DISCONNECTED_TEXT}, documented_body('400'))
    # OpenAPI's own keys only: a misspelt one leaves FastAPI's stock text ("Bad Request") in the document
    assert [set(answer) for answer in OPERATION['responses'].values()] == [{'description', 'content'}] * 3
    assert set(DOCUMENT['components']['schemas']) == {
        'DTResponse',
        'ErrorCode',
        'PaneLists',
        'PaneOption',
        'BuilderLists',
        'ListOption',
        'DataTablesDisconnected',
        'DataTablesMalformedRequest',
        'DataTablesMalformedRequestDetail',
    }


_DISCONNECTED_TEXT = 'The request body could not be read: the client disconnected; send the request again.'


def references(node: object) -> list[str]:
    if isinstance(node, dict):
        return [ref for key, value in node.items() for ref in ([value] if key == '$ref' else references(value))]
    return [ref for item in node for ref in references(item)] if isinstance(node, list) else []


def test_the_documented_request_is_the_json_object_and_the_forms_the_adapter_reads():
    """SPEC-A13.3: the JSON body is described by the request's own fields; a form, whose bracketed keys OpenAPI cannot
    type, as text fields; and every reference in the document resolves, since a route's extra OpenAPI cannot add
    components."""
    assert set(OPERATION['requestBody']) == {'description', 'content'}  # OpenAPI's own keys only
    content = OPERATION['requestBody']['content']
    assert set(content) == {'application/json', 'application/x-www-form-urlencoded', 'multipart/form-data'}
    assert set(content['application/json']['schema']['properties']) == set(DTParams.model_json_schema()['properties'])
    for form in ('application/x-www-form-urlencoded', 'multipart/form-data'):
        assert content[form]['schema'] == {'type': 'object', 'additionalProperties': {'type': 'string'}}
    components = DOCUMENT['components']['schemas']
    assert all(ref.removeprefix('#/components/schemas/') in components for ref in references(DOCUMENT))


def keys(node: object) -> set[str]:
    if isinstance(node, dict):
        return set(node) | {key for value in node.values() for key in keys(value)}
    return {key for item in node for key in keys(item)} if isinstance(node, list) else set()


def test_the_documented_json_request_is_typed_inside_and_cuts_only_the_nested_group():
    """SPEC-A13.4: the JSON schema is typed below its top level (a column's fields, a SearchBuilder criterion), a group
    inside a group is the one untyped object, and no bound is written in a keyword JSON Schema does not know, so a
    tool reads `draw`'s bounds as it reads `start`'s."""
    schema = OPERATION['requestBody']['content']['application/json']['schema']
    column = schema['properties']['columns']['items']['properties']
    assert {'data', 'name', 'searchable', 'orderable', 'search'} <= set(column)
    group = next(option for option in schema['properties']['searchBuilder']['anyOf'] if option.get('properties'))
    nested_group, criterion = group['properties']['criteria']['items']['oneOf']
    assert (nested_group['type'], set(nested_group)) == ('object', {'type', 'description'})  # it says why it is cut
    assert {'condition', 'origData', 'value'} <= set(criterion['properties'])
    assert schema['properties']['draw']['maximum'] == schema['properties']['length']['maximum']
    assert not keys(DOCUMENT) & {'ge', 'gt', 'le', 'lt'}
    assert '$defs' not in keys(DOCUMENT)  # every definition is written in place, so none is left over


@pytest.mark.parametrize('multipart', [False, True], ids=['urlencoded', 'multipart'])
def test_a_form_that_another_part_of_the_app_read_first_is_still_read(multipart: bool):
    """PRD-A9: a dependency of the app's, as one that checks a CSRF token, may read the form before the table's. Breaks
    when the body is asked for again, which is used up: the route fails."""
    own = FastAPI()

    async def checked(request: Request) -> None:
        assert 'csrf' in await request.form()

    @own.post('/table', dependencies=[Depends(checked)])
    def answer(params: DataTablesParams) -> dict[str, Any]:
        return {'length': params.length, 'columns': [column.key for column in params.columns]}

    sent = {'csrf': 'x', 'length': '20', 'columns[0][data]': 'team'}
    files: dict[str, Any] = {'files': [(key, (None, value)) for key, value in sent.items()]} if multipart else {}
    response = TestClient(own).post('/table', **(files or {'data': sent}))
    assert (response.status_code, response.json()) == (200, {'length': 20, 'columns': ['team']})


def test_a_json_body_is_read_after_a_form_was_asked_for():
    """PRD-A9: of a JSON body Starlette makes an empty form and leaves the body unread. Breaks when that empty form is
    taken for the request: its columns are lost."""
    own = FastAPI()

    async def asked(request: Request) -> None:
        await request.form()

    @own.post('/table', dependencies=[Depends(asked)])
    def answer(params: DataTablesParams) -> int:
        return len(params.columns)

    assert TestClient(own).post('/table', json={'columns': [{'data': 'name'}]}).json() == 1


def test_a_body_that_a_middleware_used_up_is_not_taken_for_an_empty_one():
    """PRD-A9: the query string is read for an empty body alone. Breaks when a form that a middleware read before, of which
    the route's own reader gets nothing, is answered with the table that the query string asks for."""
    own = FastAPI()

    async def asked(request: Request) -> None:
        await request.form()

    @own.middleware('http')
    async def first(request: Request, call_next: Any) -> Any:
        await request.form()
        return await call_next(request)

    @own.post('/table', dependencies=[Depends(asked)])
    def answer(params: DataTablesParams) -> int | None:
        return params.draw

    page = TestClient(own)
    refused = page.post('/table?draw=9', data={'draw': '7'})
    assert (refused.status_code, 'a middleware must call' in refused.text) == (422, True)
    form = {'content-type': 'application/x-www-form-urlencoded'}
    assert page.post('/table?draw=9', content=b'', headers=form).json() == 9


def test_json_that_a_form_reader_took_is_answered_with_what_to_set(caplog: pytest.LogCaptureFixture):
    """PRD-A9: `submitAs: 'json'` alone keeps a form's Content-Type, and Starlette keeps no body of a form that it read.
    Breaks when the answer asks for a JSON object, which the page did send; when the setting it names is no help; and when
    this refusal alone is not logged."""
    own = FastAPI()

    @own.post('/table')
    def answer(params: DataTablesParams, note: Annotated[str | None, Form()] = None) -> int:
        return len(params.columns)

    sent = b'{"columns": [{"data": "name"}]}'
    form, right = ({'content-type': kind} for kind in ('application/x-www-form-urlencoded', 'application/json'))
    refused = TestClient(own).post('/table', content=sent, headers=form)
    assert (refused.status_code, "contentType: 'application/json'" in refused.json()['detail']['message']) == (
        422,
        True,
    )
    assert [record.getMessage() for record in caplog.records if record.name == 'datatables_backend'] == [
        'datatables_request_malformed'
    ]
    assert TestClient(own).post('/table', content=sent, headers=right).json() == 1


@pytest.mark.parametrize(
    ('sent', 'answered'),
    [
        (b'{"columns": [{"data": "name"}]}', (200, ['name'])),
        (b'columns[0][data]=na%C3%AFve', (200, ['na\u00efve'])),
        ('columns[0][data]=na\u00efve'.encode(), (200, ['na\u00efve'])),
    ],
    ids=['json', 'escaped', 'raw utf-8'],
)
def test_a_body_that_was_read_before_its_form_is_read_as_any_other(sent: bytes, answered: tuple[int, Any]):
    """PRD-A9: DataTables sends JSON under a form's Content-Type (`submitAs: 'json'`), and a dependency that logs the body
    may read its form too. Breaks when Starlette's form is taken where the body itself is still there."""
    own = FastAPI()

    async def logged(request: Request) -> None:
        await request.body()
        await request.form()

    @own.post('/table', dependencies=[Depends(logged)])
    def answer(params: DataTablesParams) -> list[str]:
        return [column.key for column in params.columns]

    response = TestClient(own).post(
        '/table', content=sent, headers={'content-type': 'application/x-www-form-urlencoded'}
    )
    assert (response.status_code, response.json() if response.status_code == 200 else None) == answered
