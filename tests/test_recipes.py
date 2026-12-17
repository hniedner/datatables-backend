"""The Flask and Django pages' views run as written, through each framework's test client on SQLite: a renamed export,
a changed refusal or a framework release that reads the request differently fails here. Flask and Django come from the
`recipes` dependency group (`uv sync --group recipes`); CI installs it on one leg."""

from collections.abc import Iterator
import datetime as dt
import json
from pathlib import Path
import re
import runpy
from typing import Any
from urllib.parse import urlencode

import pytest
import sqlalchemy as sa

DOCS = Path(__file__).parents[1] / 'docs'
REQUEST = {
    'draw': 7,
    'start': 0,
    'length': 10,
    'columns': [{'data': name, 'searchable': True, 'orderable': True} for name in ('id', 'email', 'joined')],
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
        'columns[2][data]': 'joined',
    }
)
FORM_TYPE = 'application/x-www-form-urlencoded; charset=UTF-8'
MATCHING = [
    {'id': 2, 'email': 'bob@example.org', 'joined': dt.date(2026, 12, 8)},
    {'id': 1, 'email': 'ann@example.org', 'joined': dt.date(2025, 1, 31)},
]
ROWS = [*MATCHING, {'id': 3, 'email': 'cy@other.com', 'joined': dt.date(2024, 6, 1)}]  # the search leaves out cy
ANSWER = {
    'draw': 7,
    'recordsTotal': 3,
    'recordsFiltered': 2,
    'data': [{**row, 'joined': row['joined'].isoformat()} for row in MATCHING],
}
LENGTH = {
    'detail': {
        'message': 'Invalid length parameter: send a whole number, as DataTables does.',
        'event': 'datatables_request_malformed',
        'parameter': 'length',
        'draw': 7,
    }
}
MALFORMED = {
    'detail': {
        'message': 'The table request is malformed: send it as a JSON object or as a form.',
        'event': 'datatables_request_malformed',
    }
}
# Too deep for json.loads where the C stack is small (macOS): a RecursionError the view answers 422. Where the stack
# is larger (Linux), it decodes, and the library refuses the object it holds: 422 too.
NESTED = b'{"a":' * 100_000 + b'1' + b'}' * 100_000
NO_PARAMETER = {
    'detail': {
        'message': 'The table request holds no DataTables parameter: send them as a JSON object or as a form.',
        'event': 'datatables_request_malformed',
    }
}


def page_scope(page: str, tmp_path: Path) -> dict[str, Any]:
    """The names the page's one Python block defines, run with `users_table` and `engine` on a SQLite table."""
    (block,) = re.findall(r'```python\n(.*?)```', (DOCS / page).read_text(encoding='utf-8'), re.DOTALL)
    metadata = sa.MetaData()
    table = sa.Table(
        'users',
        metadata,
        sa.Column('id', sa.Integer, primary_key=True),
        sa.Column('email', sa.String),
        sa.Column('joined', sa.Date),
    )
    engine = sa.create_engine('sqlite://', poolclass=sa.StaticPool)  # one connection: the in-memory data stays
    metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(sa.insert(table), ROWS)
    script = tmp_path / page.replace('.md', '_view.py')
    script.write_text(block, encoding='utf-8')
    return runpy.run_path(str(script), {'users_table': table, 'engine': engine}, run_name='views')


@pytest.fixture
def flask_client(tmp_path: Path) -> Iterator[Any]:
    pytest.importorskip('flask', reason='Flask is not installed: uv sync --group recipes')
    scope = page_scope('flask.md', tmp_path)
    yield scope['app'].test_client()
    scope['engine'].dispose()


@pytest.fixture(scope='module')
def django_settings() -> None:
    settings = pytest.importorskip('django.conf', reason='Django is not installed: uv sync --group recipes').settings
    if not settings.configured:
        settings.configure(ROOT_URLCONF=__name__, ALLOWED_HOSTS=['testserver'], MIDDLEWARE=[])


urlpatterns: list[Any] = []  # Django's URLconf for these tests: the page's view, added by the fixture


@pytest.fixture
def django_client(django_settings: None, tmp_path: Path) -> Iterator[Any]:
    urls = pytest.importorskip('django.urls')
    scope = page_scope('django.md', tmp_path)
    urlpatterns[:] = [urls.path('users/table', scope['users_table_view'])]
    urls.clear_url_caches()
    yield pytest.importorskip('django.test').Client()
    scope['engine'].dispose()


def test_flask_a_form_a_json_body_and_a_query_string_get_the_same_answer_with_iso_dates(flask_client: Any):
    """DataTables' default form post, `submitAs: 'json'` (which keeps the form's Content-Type), a GET, and a POST
    whose body is blank; Flask's own JSON would write the dates as HTTP dates."""
    for response in (
        flask_client.post('/users/table', data=FORM, content_type=FORM_TYPE),
        flask_client.post('/users/table', data=json.dumps(REQUEST), content_type=FORM_TYPE),
        flask_client.get(f'/users/table?{FORM}'),
        flask_client.post(f'/users/table?{FORM}', data=b' ', content_type=FORM_TYPE),
    ):
        assert (response.status_code, response.mimetype, response.get_json()) == (200, 'application/json', ANSWER)


def test_flask_a_request_the_library_cannot_read_is_a_422_and_flask_lets_any_number_of_fields_through(
    flask_client: Any,
):
    def post(body: bytes) -> tuple[int, Any]:
        response = flask_client.post('/users/table', data=body, content_type=FORM_TYPE)
        return response.status_code, response.get_json()

    assert post(json.dumps({**REQUEST, 'length': 'many'}).encode()) == (422, LENGTH)
    assert post(NESTED) in [(422, MALFORMED), (422, NO_PARAMETER)]
    assert post(b'a=1') == (422, NO_PARAMETER)  # no draw could be read, so the detail has none
    assert post('&'.join(['a=1'] * 1001).encode()) == (422, NO_PARAMETER)  # not Flask's 400 or 413, as the page says


def test_django_a_form_a_json_body_and_a_query_string_get_the_same_answer_with_iso_dates(django_client: Any):
    for response in (
        django_client.post('/users/table', data=FORM, content_type=FORM_TYPE),
        django_client.post('/users/table', data=json.dumps(REQUEST), content_type=FORM_TYPE),
        django_client.get(f'/users/table?{FORM}'),
        django_client.post(f'/users/table?{FORM}', data=b' ', content_type=FORM_TYPE),
    ):
        assert (response.status_code, response['Content-Type'], response.json()) == (200, 'application/json', ANSWER)


def test_django_a_request_the_library_cannot_read_is_a_422_and_too_many_fields_djangos_400(django_client: Any):
    def post(body: bytes) -> tuple[int, Any]:
        response = django_client.post('/users/table', data=body, content_type=FORM_TYPE)
        return response.status_code, response.json() if response.status_code == 422 else None

    assert post(json.dumps({**REQUEST, 'length': 'many'}).encode()) == (422, LENGTH)
    assert post(NESTED) in [(422, MALFORMED), (422, NO_PARAMETER)]
    assert post(b'a=1') == (422, NO_PARAMETER)  # no draw could be read, so the detail has none
    assert post('&'.join(['a=1'] * 1001).encode())[0] == 400
