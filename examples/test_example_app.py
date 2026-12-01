"""The example application answers the requests its pages send, so it cannot rot unnoticed.

The application has a page per tested DataTables major and extension: ColumnControl (``dt3.html``, ``dt2.html``),
SearchPanes (``dt3_panes.html``, ``dt2_panes.html``) and SearchBuilder (``dt3_builder.html``, ``dt2_builder.html``),
each extension with its own route. Their requests are DataTables' own: ``page_requests_<page>.json`` holds those a
person's gestures made on that page with its pinned files in jsdom. ``page_request``, ``panes_request`` and
``builder_request`` build the same bodies, and the first two tests pin them to the captures, so every other test speaks
for both majors; the others use them for the requests of a person using a page. The expected rows and counts are
computed here from ``SEED``, in plain Python, never by the library.

Run it with the rest: ``uv run pytest``. It is not in the wheel or the sdist (``examples/`` ships in neither).
"""

from collections.abc import Callable
from collections.abc import Iterator
from collections.abc import Mapping
from datetime import date
import json
from pathlib import Path
import re
from typing import Any
from urllib.parse import urlencode

from fastapi.testclient import TestClient
import pytest

import example_app

HERE = Path(__file__).parent
MAJORS = ('dt3', 'dt2')  # the current DataTables major and the one before it, each a page of its own
ROUTES = {'': '/items/table', '_panes': '/items/panes', '_builder': '/items/builder'}  # by the page's suffix
PAGES = [f'{major}{suffix}' for suffix in ROUTES for major in MAJORS]
CAPTURES = {page: json.loads((HERE / f'page_requests_{page}.json').read_text(encoding='utf-8')) for page in PAGES}
CAPTURED = {page: capture['requests'] for page, capture in CAPTURES.items()}
COLUMNS = ['id', 'label', 'colour', 'size', 'added', 'status']
FORM = 'application/x-www-form-urlencoded; charset=UTF-8'  # what DataTables sends, `submitAs: 'json'` included
KEYS = {'draw', 'recordsTotal', 'recordsFiltered', 'data'}  # an answer holds no `error: null`


def page_request(
    draw: int = 1,
    *,
    search: str = '',
    colour: str = '',
    statuses: tuple[str, ...] = (),
    order: tuple[tuple[int, str], ...] = ((0, 'asc'),),
) -> dict[str, Any]:
    """The request either page builds (DataTables 3.1.6 and 2.3.8 alike), as the nested object it serialises: the first
    ten rows (`start` 0, `length` 10), which a test that reads another page overrides with
    `| {'start': ..., 'length': ...}`."""
    columns: list[dict[str, Any]] = []
    for index, name in enumerate(COLUMNS):
        column: dict[str, Any] = {
            'data': name,
            'name': '',
            'searchable': True,
            'orderable': True,
            'search': {'value': colour if index == 2 else '', 'regex': False},
        }
        if index == 5 and statuses:  # ColumnControl's list: its ticked values, keyed by position
            column['columnControl'] = {'list': {str(position): value for position, value in enumerate(statuses)}}
        columns.append(column)
    return {
        'draw': draw,
        'columns': columns,
        'order': [{'column': column, 'dir': direction, 'name': ''} for column, direction in order],
        'start': 0,
        'length': 10,
        'search': {'value': search, 'regex': False},
    }


def pairs(value: Any, prefix: str = '') -> Iterator[tuple[str, str]]:
    """DataTables' form serialisation, jQuery's: brackets for nesting, a list of plain values as ``key[]=``, ``true``
    and ``false``, nothing for an empty object."""
    if isinstance(value, Mapping):
        for key, inner in value.items():  # type: ignore[reportUnknownVariableType]
            yield from pairs(inner, f'{prefix}[{key}]' if prefix else str(key))  # type: ignore[reportUnknownArgumentType]
    elif isinstance(value, list):
        for position, inner in enumerate(value):  # type: ignore[reportUnknownVariableType]
            plain = not isinstance(inner, Mapping | list)
            yield from pairs(inner, f'{prefix}[]' if plain else f'{prefix}[{position}]')
    else:
        yield prefix, str(value).lower() if isinstance(value, bool) else str(value)


def as_form(body: dict[str, Any]) -> str:
    return urlencode(list(pairs(body)))


def panes_request(
    draw: int = 1, *, selected: Mapping[str, tuple[str, ...]] | None = None, last: str = ''
) -> dict[str, Any]:
    """The request the SearchPanes pages build (SearchPanes 3.0.1 and 2.3.5 alike): `page_request`'s, the `selected`
    values of each pane (in the pane's order, as it sends them), the pane changed `last`, and the page's settings."""
    body = page_request(draw)
    if selected:
        body['searchPanes'] = {data: dict(enumerate(values)) for data, values in selected.items()}
        body['searchPanes_null'] = {data: dict.fromkeys(range(len(values)), False) for data, values in selected.items()}
        body['searchPanesLast'] = last
    body['searchPanes_options'] = {'cascade': False, 'viewCount': True, 'viewTotal': True}
    return body


Criterion = tuple[str, str, str, str]  # SearchBuilder's condition, the column's data, the column's type, the value
# A criterion's second value, unset for these conditions: SearchBuilder 2.1.1 (DataTables 3) sends it as the text
# `undefined`, 1.8.4 (DataTables 2) leaves it out
UNSET_VALUE2 = {'dt3': {'value2': 'undefined'}, 'dt2': {}}


def builder_request(
    draw: int = 1, *, major: str, criteria: tuple[Criterion, ...] = (), logic: str = 'AND'
) -> dict[str, Any]:
    """The request the SearchBuilder pages build: `page_request`'s and, once a criterion is complete, the builder's
    `criteria` joined by `logic`, each by the column's header and its `data`."""
    body = page_request(draw)
    if criteria:
        body['searchBuilder'] = {
            'criteria': [
                {'condition': condition, 'data': data.capitalize(), 'origData': data, 'type': kind}
                | {'value': [value], 'value1': value}
                | UNSET_VALUE2[major]
                for condition, data, kind, value in criteria
            ],
            'logic': logic,
        }
    return body


# The panes' gestures: a click on red in Colour, a Ctrl+click on blue there, then a click on open in Status
PANE_STEPS: dict[str, tuple[dict[str, tuple[str, ...]], str]] = {
    'first_draw': ({}, ''),
    'colour_red': ({'colour': ('red',)}, 'colour'),
    'colour_red_or_blue': ({'colour': ('blue', 'red')}, 'colour'),
    'colour_red_or_blue_and_status_open': ({'colour': ('blue', 'red'), 'status': ('open',)}, 'status'),
}
# The builder's gestures, each criterion with what it holds in plain Python: Colour equals red, Size greater than 50,
# Added before 2026-06-01, all three joined by And; then the logic switched to Or
RED: Criterion = ('=', 'colour', 'string', 'red')
OVER_50: Criterion = ('>', 'size', 'num', '50')
BEFORE_JUNE: Criterion = ('<', 'added', 'date', '2026-06-01')
HOLDS: dict[Criterion, Callable[[dict[str, Any]], bool]] = {
    RED: lambda row: row['colour'] == 'red',
    OVER_50: lambda row: row['size'] > 50,
    BEFORE_JUNE: lambda row: row['added'] < date(2026, 6, 1),
}
BUILDER_STEPS: dict[str, tuple[tuple[Criterion, ...], str]] = {
    'first_draw': ((), 'AND'),
    'colour_red': ((RED,), 'AND'),
    'and_size_over_50': ((RED, OVER_50), 'AND'),
    'and_added_before_june': ((RED, OVER_50, BEFORE_JUNE), 'AND'),
    'any_of_the_three': ((RED, OVER_50, BEFORE_JUNE), 'OR'),
}


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(example_app.app) as running:  # the lifespan creates and seeds the database
        yield running


def post(
    client: TestClient, body: dict[str, Any], *, as_json: bool = False, route: str = '/items/table'
) -> dict[str, Any]:
    """What the page does: a POST to its own `ajax` url, with the cache-buster DataTables 3 adds."""
    data = json.dumps(body) if as_json else as_form(body)
    response = client.post(f'{route}?_=1764000000000', content=data, headers={'Content-Type': FORM})
    assert response.status_code == 200
    answer: dict[str, Any] = response.json()
    assert answer['draw'] == body['draw']
    return answer


@pytest.mark.parametrize('major', MAJORS)
def test_the_extension_builders_make_the_requests_their_pages_send(major: str):
    """Each SearchPanes and SearchBuilder page's captured requests, from jsdom, are the builders': so the two majors
    differ only in SearchBuilder's unset `value2`, and a change of the wire form is seen when a capture is renewed."""
    for draw, (name, (selected, last)) in enumerate(PANE_STEPS.items(), start=1):
        assert as_form(panes_request(draw, selected=selected, last=last)) == CAPTURED[f'{major}_panes'][name], name
    for draw, (name, (criteria, logic)) in enumerate(BUILDER_STEPS.items(), start=1):
        built = builder_request(draw, major=major, criteria=criteria, logic=logic)
        assert as_form(built) == CAPTURED[f'{major}_builder'][name], name


@pytest.mark.parametrize('major', MAJORS)
def test_the_builder_makes_the_requests_the_page_sends(major: str):
    """Each page's four captured requests, from jsdom, are the builder's: so the majors send one wire form, a change of
    it that the test would not see is seen when a capture is renewed, and the test's other requests are both pages'."""
    captured = CAPTURED[major]
    assert as_form(page_request(1)) == captured['first_draw']
    assert as_form(page_request(2, colour='red')) == captured['colour_red']
    assert as_form(page_request(3, colour='red', statuses=('open',))) == captured['colour_red_and_status_open']
    assert as_form(page_request(4, order=((2, 'asc'), (3, 'desc')))) == captured['colour_asc_size_desc']


@pytest.mark.parametrize('as_json', [False, True], ids=['form', 'json'])
def test_the_first_draw_is_the_first_page_of_every_row(client: TestClient, as_json: bool):
    """The page's first request, as a form and as the JSON of `submitAs: 'json'` (which keeps the form's
    Content-Type). The answer holds the four keys DataTables reads and no `error: null`."""
    answer = post(client, page_request(1), as_json=as_json)
    assert set(answer) == KEYS
    assert answer['recordsTotal'] == answer['recordsFiltered'] == len(example_app.SEED)
    assert [row['id'] for row in answer['data']] == list(range(1, 11))
    assert all(set(row) == set(COLUMNS) for row in answer['data'])
    assert all(re.fullmatch(r'\d{4}-\d{2}-\d{2}', row['added']) for row in answer['data'])


def seeded(**held: Any) -> list[dict[str, Any]]:
    return [row for row in example_app.SEED if all(check(row[name]) for name, check in held.items())]


@pytest.mark.parametrize('as_json', [False, True], ids=['form', 'json'])
@pytest.mark.parametrize(
    ('body', 'expected'),
    [
        pytest.param({'search': 'amber'}, lambda: seeded(label=lambda label: 'amber' in label), id='the global search'),
        pytest.param({'colour': 'red'}, lambda: seeded(colour=lambda colour: 'red' in colour), id='the column filter'),
        pytest.param(
            {'statuses': ('open',)}, lambda: seeded(status=lambda status: status == 'open'), id='the list, one value'
        ),
        pytest.param({'statuses': ('open', 'closed')}, lambda: example_app.SEED, id='the list, both values'),
        pytest.param(
            {'search': 'amber', 'colour': 'red', 'statuses': ('closed',), 'order': ((3, 'desc'),)},
            lambda: seeded(
                label=lambda label: 'amber' in label,
                colour=lambda colour: colour == 'red',
                status=lambda s: s == 'closed',
            ),
            id='all three, sorted by size',
        ),
    ],
)
def test_a_person_using_the_page_gets_the_rows_that_match(
    client: TestClient, body: dict[str, Any], expected: Any, as_json: bool
):
    """The global search, the column filter and the list, alone and together: the counts are those of the seed, and
    every row on the page matches. It catches a page and an app that no longer agree on a column's name, a filter
    that no longer reaches the database, and an answer that no longer has DataTables' keys."""
    wanted = expected()
    assert wanted  # a request of this test finds something
    answer = post(client, page_request(2, **body) | {'length': 200}, as_json=as_json)
    assert set(answer) == KEYS
    assert answer['recordsFiltered'] == len(wanted)
    assert answer['recordsTotal'] == len(example_app.SEED)
    assert sorted(row['id'] for row in answer['data']) == sorted(row['id'] for row in wanted)


def test_the_second_page_in_descending_size_order(client: TestClient):
    """The page's sort click and its next page: the sizes are the seed's, sorted, from the eleventh to the twentieth.
    A tie is no matter: the sizes do not depend on how the database orders it."""
    answer = post(client, page_request(3, order=((3, 'desc'),)) | {'start': 10})
    sizes = sorted((row['size'] for row in example_app.SEED), reverse=True)
    assert [row['size'] for row in answer['data']] == sizes[10:20]


@pytest.mark.parametrize('as_json', [False, True], ids=['form', 'json'])
def test_a_shift_click_orders_by_colour_then_size(client: TestClient, as_json: bool):
    """The page's click on Colour and two Shift+clicks on Size: every row by colour ascending, then size descending,
    a tie by the unique key in the first entry's direction (docs/rules.md, Columns and ordering): `id` ascending."""
    answer = post(client, page_request(4, order=((2, 'asc'), (3, 'desc'))) | {'length': 200}, as_json=as_json)
    wanted = sorted(example_app.SEED, key=lambda row: (row['colour'], -row['size'], row['id']))
    assert [row['id'] for row in answer['data']] == [row['id'] for row in wanted]


def seed_values(data: str) -> list[Any]:
    return sorted({row[data] for row in example_app.SEED})


@pytest.mark.parametrize('step', PANE_STEPS)
def test_a_pane_selection_finds_its_rows_and_each_value_counts_them(client: TestClient, step: str):
    """The panes' gestures: the rows are those of every pane's selection, and each listed value counts its rows in the
    table (`total`) and under the request (`count`, which viewTotal shows), the pane changed last leaving out its own
    selection in its own list (docs/usage.md, Cascade and view total). It catches a selection that no longer filters,
    a list or a count that no longer reaches the pane, and a pane whose column has no list."""
    selected, last = PANE_STEPS[step]
    answer = post(client, panes_request(2, selected=selected, last=last) | {'length': 200}, route='/items/panes')

    def held(row: dict[str, Any], *, but: str = '') -> bool:
        return all(row[data] in values for data, values in selected.items() if data != but)

    assert set(answer) == KEYS | {'searchPanes', 'columnControl'}
    assert sorted(row['id'] for row in answer['data']) == [row['id'] for row in example_app.SEED if held(row)]
    assert answer['recordsFiltered'] == len(answer['data'])
    shown = {
        data: {entry['value']: (entry['count'], entry['total']) for entry in entries}
        for data, entries in answer['searchPanes']['options'].items()
    }
    assert shown == {
        data: {
            value: (
                sum(row[data] == value and held(row, but=data if data == last else '') for row in example_app.SEED),
                sum(row[data] == value for row in example_app.SEED),
            )
            for value in seed_values(data)
        }
        for data in ('colour', 'status')
    }


@pytest.mark.parametrize('major', MAJORS)
@pytest.mark.parametrize('step', BUILDER_STEPS)
def test_a_builder_criterion_finds_its_rows_and_the_builder_gets_its_lists(client: TestClient, step: str, major: str):
    """The builder's gestures on each major: the rows are those the criteria hold, joined by the logic, and every
    answer carries the values of each listed column, which SearchBuilder shows in a select for Equals. It catches a
    criterion that no longer filters, either major's wire form no longer read, and a list no longer sent."""
    criteria, logic = BUILDER_STEPS[step]
    body = builder_request(2, major=major, criteria=criteria, logic=logic) | {'length': 200}
    answer = post(client, body, route='/items/builder')
    joined = all if logic == 'AND' else any
    wanted = [row['id'] for row in example_app.SEED if not criteria or joined(HOLDS[held](row) for held in criteria)]
    assert set(answer) == KEYS | {'searchBuilder', 'columnControl'}
    assert sorted(row['id'] for row in answer['data']) == wanted
    assert answer['recordsFiltered'] == len(wanted)
    assert answer['searchBuilder']['options'] == {
        data: [{'label': str(value), 'value': str(value)} for value in seed_values(data)]
        for data in ('colour', 'size', 'status')
    }


def test_a_user_mistake_is_the_error_the_page_shows(client: TestClient):
    """Seventeen words in the search are the user's mistake: HTTP 200 with the text the page puts in `#items-error`
    and the code, and no rows (docs/rules.md)."""
    answer = post(client, page_request(4, search=' '.join('abcdefghijklmnopq')))
    assert answer['errorCode'] == 'too_many_words'
    assert answer['error']
    assert answer['data'] == []


def test_the_index_links_every_page(client: TestClient):
    """`GET /` links one page per tested major and extension, and each link is served (the next test reads what it
    holds)."""
    response = client.get('/')
    assert response.status_code == 200
    links = re.findall(r'href="(/[^"]*)"', response.text)
    assert links == [f'/{page.replace("_", "/")}/' for page in PAGES]


def served(client: TestClient, page: str) -> str:
    response = client.get(f'/{page.replace("_", "/")}/')
    assert response.status_code == 200
    assert response.headers['content-type'].startswith('text/html')
    return response.text


@pytest.mark.parametrize('page', PAGES)
def test_the_page_is_served_and_names_what_the_app_answers(client: TestClient, page: str):
    """`GET /<major>/[<extension>/]` is the page; it pins the versions its capture was taken with (a pin moved without
    renewing the capture is seen; the `-dt` packages hold only the styling), its `ajax` url is the route the test posts
    to, and its columns are the table's own."""
    text = served(client, page)
    pins = {(name, version) for name, version in re.findall(r'cdn\.jsdelivr\.net/npm/([^@/]+)@([^/]+)/', text)}
    assert {pin for pin in pins if not pin[0].endswith('-dt')} == set(CAPTURES[page]['versions'].items())
    route = ROUTES[page.removeprefix(page[:3])]
    assert re.search(rf"ajax:\s*\{{\s*url:\s*'{route}',\s*type:\s*'POST'", text)
    assert re.findall(r"data:\s*'(\w+)'", text) == COLUMNS


@pytest.mark.parametrize('major', MAJORS)
def test_the_status_list_offers_values_the_seed_holds(client: TestClient, major: str):
    """The ColumnControl list's static options are values the seed holds: a list shows only the options the page gives
    it."""
    options = re.findall(r"value:\s*'(\w+)'", served(client, major))
    assert options
    assert set(options) <= {row['status'] for row in example_app.SEED}


@pytest.mark.parametrize(('page', 'key'), [(f'{major}_{ext}', ext) for major in MAJORS for ext in ('panes', 'builder')])
def test_the_extension_offers_the_columns_the_app_lists(client: TestClient, page: str, key: str):
    """The panes the page shows are the columns whose lists the answer to its first request carries, and the builder
    offers those and the date, which it picks from a calendar: a pane without a list shows "No data available in
    table", and a builder column without one breaks the select of the others (docs/usage.md)."""
    setting = re.search(r'search(?:Panes|Builder): \{ columns: \[([\d, ]+)\]', served(client, page))
    assert setting
    offered = {COLUMNS[int(index)] for index in setting[1].split(',')}
    response = client.post(f'/items/{key}', content=CAPTURED[page]['first_draw'], headers={'Content-Type': FORM})
    assert response.status_code == 200
    lists = response.json()['searchPanes' if key == 'panes' else 'searchBuilder']['options']
    assert offered == set(lists) | ({'added'} if key == 'builder' else set())
