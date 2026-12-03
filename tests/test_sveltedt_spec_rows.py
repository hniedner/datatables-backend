"""SvelteDT's connection helper's request examples read as the spec states them (#48, partial).

Source: SvelteDT spec/connection.md, CONN-02 and CONN-06 (the base request), CONN-07, CONN-09, CONN-10 and CONN-12,
at commit 980e65e (text unchanged since a6917bb; 1c61e47 is identical); re-pin deliberately. The rows are copied here
as literals, since CI has no SvelteDT checkout. The gate of #48, every request the helper sends read alike in its three
forms and answered, is tests/test_sveltedt_fixtures.py, over the helper's own fixture file; this module keeps the
spec's rows that file does not hold.

The spec's map M is three columns, `{ data: 'name', name: 'n' }`, `{ data: 'code', name: 'c' }` and
`{ data: 'status', name: 's' }`: the server matches a column by its `name` when it has one, so a table for this helper
declares `n`, `c` and `s`. The other statements of that spec need no row here: the server's side of CONN-03 (the
request's `searchable` and `orderable` flags) is read by test_an_order_the_request_marks_unorderable_is_answered and
test_a_column_the_request_marks_unsearchable_is_left_out_of_the_global_search_only, CONN-08's by the order tests of
test_sql.py, and CONN-13 to 16 say when the helper sends a request and what it holds back, which only the client sees.
"""

import json
from typing import Any

import pytest
from sqlalchemy import Column as SQLColumn
from sqlalchemy import Integer
from sqlalchemy import MetaData
from sqlalchemy import String
from sqlalchemy import Table
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from datatables_backend import Column
from datatables_backend import parse_request
from datatables_backend.sqlalchemy import SQLTable

# CONN-02, first row: the request of M and the initial query Q0 (sort name ascending, no filter, no search, offset 0,
# limit 10), in the bracketed form, 26 pairs
Q0_BRACKETED = [
    ('draw', '1'),
    ('start', '0'),
    ('length', '10'),
    ('search[value]', ''),
    ('search[regex]', 'false'),
    *[
        pair
        for index, (data, name) in enumerate([('name', 'n'), ('code', 'c'), ('status', 's')])
        for pair in [
            (f'columns[{index}][data]', data),
            (f'columns[{index}][name]', name),
            (f'columns[{index}][searchable]', 'true'),
            (f'columns[{index}][orderable]', 'true'),
            (f'columns[{index}][search][value]', ''),
            (f'columns[{index}][search][regex]', 'false'),
        ]
    ],
    ('order[0][column]', '0'),
    ('order[0][dir]', 'asc'),
    ('order[0][name]', 'n'),
]

# CONN-06: the plain object a DataTables 2.x client builds for the same request
Q0_JSON: dict[str, Any] = {
    'draw': 1, 'start': 0, 'length': 10, 'search': {'value': '', 'regex': False},
    'columns': [
        {'data': 'name', 'name': 'n', 'searchable': True, 'orderable': True, 'search': {'value': '', 'regex': False}},
        {'data': 'code', 'name': 'c', 'searchable': True, 'orderable': True, 'search': {'value': '', 'regex': False}},
        {'data': 'status', 'name': 's', 'searchable': True, 'orderable': True, 'search': {'value': '', 'regex': False}},
    ],
    'order': [{'column': 0, 'dir': 'asc', 'name': 'n'}],
}  # fmt: skip


metadata = MetaData()
items = Table(
    'items',
    metadata,
    SQLColumn('id', Integer, primary_key=True),
    SQLColumn('name', String(20)),
    SQLColumn('code', String(20)),
    SQLColumn('status', String(20)),
)
ROWS = [
    (1, 'Beta', 'k1', 'active'),
    (2, 'Alpha', 'k2', 'inactive'),
    (3, 'axb', 'k3', 'a|b'),  # a decoy for the text `a.b`, and the one value `a|b`
    (4, 'a.b', 'k4', 'a'),
    (5, 'Gamma', 'k5', 'b'),
]
table = SQLTable(items, [Column('n', field='name'), Column('c', field='code'), Column('s', field='status')])


@pytest.fixture
def session():
    engine = create_engine('sqlite://', poolclass=StaticPool)
    metadata.create_all(engine)
    with Session(engine) as session:
        session.execute(items.insert(), [dict(zip(('id', 'name', 'code', 'status'), row, strict=True)) for row in ROWS])
        yield session
    engine.dispose()


def answer(
    session: Session, *, column: int | None = None, value: str = '', regex: bool = False, glob: str = ''
) -> list[str]:
    """The codes answered for Q0's request with `value` as one column's filter and `glob` as the global search."""
    body = json.loads(json.dumps(Q0_JSON))
    body['search']['value'] = glob
    if column is not None:
        body['columns'][column]['search'] = {'value': value, 'regex': regex}
    return sorted(row['c'] for row in table.fetch_sync(parse_request(body), session).data)


@pytest.mark.parametrize(
    ('text', 'expected'),
    [
        ('Beta ', ['k1']),  # CONN-09: the space is kept in what is sent, and it is no part of the word
        ('a.b', ['k4']),  # CONN-09: a dot is text, so not `axb`
    ],
)
def test_a_text_filter_and_a_global_search_are_sent_as_given_and_read_as_text(
    session: Session, text: str, expected: list[str]
):
    """CONN-09 and CONN-12: `columns[0][search][value]` and `search[value]` with `regex` false, for the two texts of
    the spec's tables that no other test holds."""
    assert answer(session, column=0, value=text) == expected
    assert answer(session, glob=text) == expected


@pytest.mark.parametrize(
    ('value', 'expected'),
    [
        (r'^(a\|b)$', ['k3']),  # CONN-10: a pipe inside a value is escaped, so it is one value `a|b`, not `a` or `b`
        ('^(a|b)$', ['k4', 'k5']),  # the same text without the backslash is two values
    ],
)
def test_a_pipe_in_a_selected_value_is_one_value_only_when_it_is_escaped(
    session: Session, value: str, expected: list[str]
):
    """CONN-10's `['a|b']` row: the helper sends `^(a\\|b)$` (backslash, then pipe) with `regex` true."""
    assert answer(session, column=2, value=value, regex=True) == expected


@pytest.mark.parametrize(
    ('start', 'length', 'expected'),
    [
        ('0', '10', ['k2', 'k1', 'k5', 'k4', 'k3']),  # CONN-07's first row
        ('20', '25', []),  # its second row: past the 5 rows, an empty page
        ('30', '10', []),  # its third row, after `pager.onpage(30)`
        ('1', '2', ['k1', 'k5']),  # the offset skips one row and the limit keeps two
        ('3', '10', ['k4', 'k3']),  # the offset skips three and the limit is not reached
    ],
)
def test_start_is_the_offset_and_length_the_limit(session: Session, start: str, length: str, expected: list[str]):
    """CONN-07: `start` and `length` as the decimal text of the form are the offset and the limit of the page of Q0 (name
    ascending: Alpha, Beta, Gamma, a.b, axb), and read as the JSON form's numbers do; `recordsFiltered` stays 5."""
    pairs = [(key, start if key == 'start' else length if key == 'length' else value) for key, value in Q0_BRACKETED]
    params = parse_request(pairs)
    assert params == parse_request({**Q0_JSON, 'start': int(start), 'length': int(length)})
    response = table.fetch_sync(params, session)
    assert [row['c'] for row in response.data] == expected
    assert response.recordsFiltered == 5
