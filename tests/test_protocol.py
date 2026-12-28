"""Reading a DataTables request: both encodings DataTables sends, and every way a request is refused."""

from collections.abc import Callable
from collections.abc import Iterator
from enum import StrEnum
import json
import logging
import tracemalloc
from typing import Any
from typing import NamedTuple

from pydantic import BaseModel
from pydantic import ConfigDict
from pydantic import Field
from pydantic import ValidationError
from pydantic import computed_field
from pydantic import field_serializer
from pydantic_core import PydanticSerializationError
import pytest

from datatables_backend import BuilderCriterion
from datatables_backend import BuilderGroup
from datatables_backend import DTColumn
from datatables_backend import DTOrder
from datatables_backend import DTParams
from datatables_backend import DTResponse
from datatables_backend import MalformedRequestError
from datatables_backend import PaneLists
from datatables_backend import PaneOption
from datatables_backend import Search
from datatables_backend import parse_request
from datatables_backend.protocol import InvalidFilterError

from .conftest import BRACKETED
from .conftest import JSON_ROW
from .conftest import PYTHON_ROW
from .conftest import Wrapped
from .conftest import WrappedModel
from .conftest import cost
from .conftest import form_request
from .conftest import logged_text
from .conftest import reshaped


def test_a_json_request_is_read():
    params = parse_request(
        {
            'draw': 3,
            'start': 20,
            'length': 10,
            'search': {'value': 'ann', 'regex': False},
            'columns': [{'data': 'name', 'name': '', 'searchable': True, 'orderable': True, 'search': {'value': ''}}],
            'order': [{'column': 0, 'dir': 'desc'}],
        }
    )
    assert (params.draw, params.start, params.length, params.search.value) == (3, 20, 10, 'ann')
    assert params.columns[0].key == 'name'  # name falls back to data
    assert params.order[0].dir == 'desc'
    # SPEC-P17.1: the types a caller reads
    assert isinstance(params, DTParams)
    assert isinstance(params.columns[0], DTColumn)
    assert isinstance(params.order[0], DTOrder)
    assert isinstance(params.search, Search)


def test_the_default_form_encoding_is_read():
    """DataTables' default ``ajax`` sends flat bracket keys, every value a string."""
    params = parse_request(
        [
            ('draw', '2'),
            ('start', '0'),
            ('length', '25'),
            ('columns[0][data]', 'name'),
            ('columns[0][searchable]', 'false'),
            ('columns[0][orderable]', 'true'),
            ('columns[0][search][value]', 'x'),
            ('columns[0][search][regex]', 'false'),
            ('columns[1][data]', 'age'),
            ('order[0][column]', '1'),
            ('order[0][dir]', 'asc'),
            ('searchBuilder[logic]', 'OR'),
            ('searchBuilder[criteria][0][condition]', 'between'),
            ('searchBuilder[criteria][0][origData]', 'age'),
            ('searchBuilder[criteria][0][value][]', '1'),
            ('searchBuilder[criteria][0][value][]', '9'),
        ]
    )
    assert params.length == 25
    assert params.columns[0].searchable is False
    assert params.columns[0].search.value == 'x'
    assert params.columns[1].key == 'age'
    assert params.searchBuilder is not None
    criterion = params.searchBuilder.criteria[0]
    assert isinstance(criterion, BuilderCriterion)
    assert criterion.value == ['1', '9']


def test_a_searchbuilder_tree_keeps_groups_and_criteria_apart():
    params = parse_request(
        {
            'searchBuilder': {
                'logic': 'AND',
                'criteria': [
                    # SPEC-P6.7: a criterion with each of its own keys, and a group with both of its own
                    {'condition': '=', 'data': 'name', 'origData': 'name', 'type': 'string', 'value': ['a']},
                    {'logic': 'OR', 'criteria': [{'condition': 'null', 'origData': 'email'}]},
                ],
            }
        }
    )
    assert params.searchBuilder is not None
    first, second = params.searchBuilder.criteria
    assert isinstance(first, BuilderCriterion)
    assert isinstance(second, BuilderGroup)
    assert isinstance(second.criteria[0], BuilderCriterion)  # SPEC-P17.1: a tree of groups and criteria


@pytest.mark.parametrize(
    ('body', 'message'),
    [
        ({'start': -5}, 'start'),
        ({'start': -1}, 'start'),  # SPEC-P9.1
        ({'start': 2**53}, 'start'),  # SPEC-P10.1: one above the largest start
        ({'start': 'ten'}, 'start'),
        ({'draw': -1}, 'draw'),  # SPEC-P9.2
        # SPEC-P8.2: a JSON boolean is no integer, in each of the four places one is read
        ({'draw': True}, 'draw'),
        ({'start': True}, 'start'),
        ({'start': False}, 'start'),  # which would read as 0, the first page
        ({'length': True}, 'length'),
        ({'columns': [{'data': 'a'}, {'data': 'b'}], 'order': [{'column': True, 'dir': 'asc'}]}, 'order'),
        ({'columns': [{'data': 'a'}], 'order': [{'column': 0, 'dir': 'sideways'}]}, 'order'),
        # SPEC-P6.5: exactly `asc` or `desc`
        *[
            ({'columns': [{'data': 'a'}], 'order': [{'column': 0, 'dir': wrong}]}, 'order')
            for wrong in ('up', 'ASC', '')
        ],
        ({'columns': 'name'}, 'columns'),
        # SPEC-P6.4, SPEC-F27.5: a condition that is none of SearchBuilder's
        *[
            ({'searchBuilder': {'criteria': [{'condition': wrong, 'origData': 'a'}]}}, 'searchBuilder')
            for wrong in ('like', 'without', 'regex')
        ],
        # SPEC-P6.6: a group's logic is AND or OR
        ({'searchBuilder': {'logic': 'XOR', 'criteria': []}}, 'searchBuilder'),
    ],
)
def test_a_malformed_request_names_the_parameter(body: dict[str, Any], message: str):
    with pytest.raises(MalformedRequestError, match=message):
        parse_request(body)


ONE_COLUMN = [{'data': 'a'}, {'data': 'b'}]
#: Where each integer is read: its request body, and the parameter a refusal names
INTEGER_PLACES = {
    'draw': (lambda value: {'draw': value}, 'draw'),
    'start': (lambda value: {'start': value}, 'start'),
    'length': (lambda value: {'length': value}, 'length'),
    'order': (lambda value: {'columns': ONE_COLUMN, 'order': [{'column': value, 'dir': 'asc'}]}, 'order'),
}


def as_pairs(body: dict[str, Any]) -> list[tuple[str, str]]:
    """The same body as the form DataTables posts: bracket keys, every value its text (dataTables.mjs:884-890)."""

    def walk(value: Any, key: str) -> list[tuple[str, str]]:
        if isinstance(value, dict):
            return [pair for name, item in value.items() for pair in walk(item, f'{key}[{name}]' if key else name)]
        if isinstance(value, list):
            return [pair for index, item in enumerate(value) for pair in walk(item, f'{key}[{index}]')]
        return [(key, '' if value is None else str(value).lower() if isinstance(value, bool) else str(value))]

    return walk(body, '')


@pytest.mark.parametrize('place', INTEGER_PLACES)
@pytest.mark.parametrize('value', ['1.0', ' 1', '+1', '1e0', '\u0661', 1.0, 1.5], ids=repr)
def test_an_integer_that_is_not_a_whole_number_in_digits_is_malformed(place: str, value: Any):
    """SPEC-P8.1: a fraction, even a zero one, a space, a plus sign, an exponent and non-ASCII digits are refused, as
    JSON and as form text; DataTables writes `String(n)`, so none of them is something it sends."""
    build, parameter = INTEGER_PLACES[place]
    body = build(value)
    for encoded in [body] + ([as_pairs(body)] if isinstance(value, str) else []):
        with pytest.raises(MalformedRequestError) as refused:
            parse_request(encoded)
        assert refused.value.parameter == parameter


@pytest.mark.parametrize('place', INTEGER_PLACES)
@pytest.mark.parametrize('value', [1, '1', '01'], ids=repr)
def test_an_integer_as_a_number_or_as_digits_is_read(place: str, value: Any):
    """SPEC-P8.3: what DataTables writes (a JSON integer, or digit text in a form), and leading zeros, which buy nothing
    to refuse."""
    build, _ = INTEGER_PLACES[place]
    body = build(value)
    assert parse_request(body) == parse_request(as_pairs(body))


#: Where each boolean is read, and the parameter a refusal names
BOOLEAN_PLACES = {
    'searchable': (lambda value: {'columns': [{'data': 'a', 'searchable': value}]}, 'columns'),
    'orderable': (lambda value: {'columns': [{'data': 'a', 'orderable': value}]}, 'columns'),
    'column regex': (lambda value: {'columns': [{'data': 'a', 'search': {'value': '', 'regex': value}}]}, 'columns'),
    'global regex': (lambda value: {'search': {'value': '', 'regex': value}}, 'search'),
}


@pytest.mark.parametrize('place', BOOLEAN_PLACES)
@pytest.mark.parametrize(
    'value', ['True', 'TRUE', 'yes', 'no', 'on', 'off', '1', '0', 't', 'y', '', 1, 0, 2, None], ids=repr
)
def test_a_boolean_that_is_not_true_or_false_is_malformed(place: str, value: Any):
    """SPEC-P14.1: a JSON boolean, or exactly the text `true` or `false` that DataTables writes for one; the other
    spellings a lax reader takes are not what it sends."""
    build, parameter = BOOLEAN_PLACES[place]
    body = build(value)
    for encoded in [body] + ([as_pairs(body)] if isinstance(value, str) else []):
        with pytest.raises(MalformedRequestError) as refused:
            parse_request(encoded)
        assert refused.value.parameter == parameter


@pytest.mark.parametrize('place', BOOLEAN_PLACES)
@pytest.mark.parametrize('value', [True, False, 'true', 'false'], ids=repr)
def test_a_boolean_as_json_or_as_its_text_is_read(place: str, value: Any):
    build, _ = BOOLEAN_PLACES[place]
    body = build(value)
    assert parse_request(body) == parse_request(as_pairs(body))


def test_an_integer_data_is_the_text_of_the_integer():
    """SPEC-P20.1: DataTables' default `data` is the column's index (dataTables.mjs:7923), which a JSON body carries as
    a number."""
    params = parse_request({'draw': 1, 'columns': [{'data': 0, 'name': ''}, {'data': 1, 'name': 'age'}]})
    assert [column.data for column in params.columns] == ['0', '1']
    assert [column.key for column in params.columns] == ['0', 'age']


@pytest.mark.parametrize('data', [True, 1.5, ['a']], ids=repr)
def test_a_data_that_is_no_text_integer_object_or_null_is_malformed(data: Any):
    with pytest.raises(MalformedRequestError) as refused:
        parse_request({'draw': 1, 'columns': [{'data': data}]})
    assert refused.value.parameter == 'columns'


@pytest.mark.parametrize('name, key', [('', ''), ('age', 'age')])
def test_an_object_data_is_read_in_json_and_in_a_form(name: str, key: str):
    """SPEC-P18.2: a column with orthogonal data sends an object (dataTables.mjs:5628); its identity is its name, and
    without one it is nameless."""
    body = {'draw': 1, 'columns': [{'data': {'_': 'x', 'display': 'y'}, 'name': name}]}
    for encoded in (body, as_pairs(body)):
        params = parse_request(encoded)
        assert (params.columns[0].data, params.columns[0].key) == ('', key)


def test_the_request_datatables_builds_is_read_as_json_and_as_a_form():
    """SPEC-P1.3. What `ajaxParameters` (dataTables.mjs:5618-5681) builds for three columns: the default integer `data`, a name, an
    object and null; booleans; `fixed`, `groups` and `groupsFixed` as empty arrays; an order entry with its `name`. A
    strict reader must refuse none of it, and the two encodings must read as one request."""
    sent = {
        'draw': 4,
        'columns': [
            {'data': 0, 'name': '', 'searchable': True, 'orderable': True, 'search': {'value': '', 'regex': False, 'fixed': []}},
            {'data': 'age', 'name': 'age', 'searchable': False, 'orderable': True,
             'search': {'value': 'x', 'regex': False, 'fixed': []}},
            {'data': {'_': 'a', 'display': 'b'}, 'name': '', 'searchable': True, 'orderable': False,
             'search': {'value': '', 'regex': True, 'fixed': []}},
            {'data': None, 'name': 'tag', 'searchable': True, 'orderable': True,
             'search': {'value': '', 'regex': False, 'fixed': []}},
        ],
        'order': [{'column': 1, 'dir': 'desc', 'name': 'age'}],
        'start': 20,
        'length': 10,
        'search': {'value': '', 'regex': False, 'fixed': [], 'groups': [], 'groupsFixed': []},
    }  # fmt: skip
    from_json, from_form = parse_request(sent), parse_request(as_pairs(sent))
    assert from_json == from_form
    assert [column.key for column in from_json.columns] == ['0', 'age', '', 'tag']
    assert (from_json.draw, from_json.start, from_json.length, from_json.order[0].column) == (4, 20, 10, 1)


def test_a_searchbuilder_criterion_with_value1_and_value2_is_read_as_without_them():
    """SPEC-P4.2: SearchBuilder sends `value1` and `value2` beside `value`; they are unknown fields (PRD-P4)."""
    criterion = {'condition': 'between', 'origData': 'age', 'type': 'num', 'value': ['1', '9']}
    plain = parse_request({'searchBuilder': {'logic': 'AND', 'criteria': [criterion]}})
    extra = {**criterion, 'value1': '1', 'value2': '9'}
    assert parse_request({'searchBuilder': {'logic': 'AND', 'criteria': [extra]}}) == plain


@pytest.mark.parametrize(
    ('body', 'message'),
    [
        ({'draw': 'x'}, 'Invalid draw parameter: send a whole number, as DataTables does.'),
        ({'draw': -1}, 'Invalid draw parameter: send a whole number from 0 to 2147483647.'),
        ({'start': 1.5}, 'Invalid start parameter: send a whole number, as DataTables does.'),
        ({'start': -5}, 'Invalid start parameter: send a whole number from 0 to 9007199254740991.'),
        ({'length': '10.0'}, 'Invalid length parameter: send a whole number, as DataTables does.'),
        # SPEC-P13.7: neither a page length nor all rows (-1)
        ({'length': 0}, 'Invalid length parameter: send -1 for all rows, or a whole number from 1 to 2147483647.'),
        ({'length': -2}, 'Invalid length parameter: send -1 for all rows, or a whole number from 1 to 2147483647.'),
        # PRD-P10: past the largest number too, the range is named and not the kind of number
        ({'draw': 2**31}, 'Invalid draw parameter: send a whole number from 0 to 2147483647.'),
        ({'start': 2**53}, 'Invalid start parameter: send a whole number from 0 to 9007199254740991.'),
        ({'length': 2**31}, 'Invalid length parameter: send -1 for all rows, or a whole number from 1 to 2147483647.'),
        (
            {'columns': [{'data': 'a'}, {'data': 'b'}], 'order': [{'column': 'x', 'dir': 'asc'}]},
            'Invalid order parameter: column must be a whole number.',
        ),
        (
            {'columns': [{'data': 'a'}], 'order': [{'column': 0, 'dir': 'up'}]},
            'Invalid order parameter: dir must be asc or desc.',
        ),
        (
            {'columns': [{'data': 'a', 'searchable': 'yes'}]},
            'Invalid columns parameter: searchable must be true or false.',
        ),
        (
            {'columns': [{'data': 'a', 'orderable': 1}]},
            'Invalid columns parameter: orderable must be true or false.',
        ),
        (
            {'columns': [{'data': 'a', 'search': {'regex': 'on'}}]},
            'Invalid columns parameter: regex must be true or false.',
        ),
        ({'search': {'regex': 'on'}}, 'Invalid search parameter: regex must be true or false.'),
        (
            {'columns': [{'data': True}]},
            'Invalid columns parameter: data must be text, a whole number, an object or null.',
        ),
        (  # a criterion's `data` takes text only: the column's rule would tell the integrator to send a number
            {'searchBuilder': {'criteria': [{'condition': '=', 'origData': 'a', 'data': 5, 'value': ['x']}]}},
            'Invalid searchBuilder parameter: data must be text.',
        ),
        ({'columns': 'name'}, 'Invalid columns parameter.'),
    ],
)
def test_a_malformed_request_says_what_to_send_and_never_shows_the_value(body: dict[str, Any], message: str):
    """SPEC-P12.2, the rule that an error says how to fix it: the parameter, what it must be, and the field inside
    it where that is one of the protocol's own (never a key or a value of the client)."""
    with pytest.raises(MalformedRequestError) as refused:
        parse_request(body)
    assert str(refused.value) == message


@pytest.mark.parametrize('index', [1, -1])
def test_an_order_on_a_column_the_request_does_not_hold_is_malformed(index: int):
    """SPEC-O1.1, SPEC-P12.1: only an integration bug sends one, so it is not answered as the user's mistake. The
    request holds one column, index 0."""
    with pytest.raises(MalformedRequestError) as refused:
        parse_request({'draw': 1, 'columns': [{'data': 'a'}], 'order': [{'column': index, 'dir': 'asc'}]})
    assert str(refused.value) == ("Invalid order parameter: column must be the index of one of the request's columns.")


@pytest.mark.parametrize('request_data', [[{'draw': 1}], [1], 7])
def test_a_top_level_value_that_is_neither_an_object_nor_pairs_is_malformed(request_data: Any):
    """SPEC-P6.1: a decoded JSON list of objects or of numbers, or a bare number, is refused as a request, not left to
    fail with whatever error reading it as pairs gives."""
    with pytest.raises(MalformedRequestError):
        parse_request(request_data)


def deeply_nested_json() -> dict[str, Any]:
    tree: dict[str, Any] = {'criteria': []}
    for _ in range(10_000):
        tree = {'criteria': [tree]}
    return {'draw': 9, 'searchBuilder': tree}


@pytest.mark.parametrize(
    'request_data',
    [[('draw', '9'), ('columns' + '[a]' * 3000, 'x')], deeply_nested_json()],
    ids=['flat-key', 'json'],
)
def test_a_request_nested_deeper_than_it_can_be_walked_is_malformed(request_data: Any):
    """PRD-P6, SPEC-F38.4: it is refused like any other structure that cannot be read, with its draw, and never
    surfaces as a `RecursionError`."""
    with pytest.raises(MalformedRequestError) as refused:
        parse_request(request_data)
    assert refused.value.draw == 9


@pytest.mark.parametrize(
    ('request_data', 'draw'),
    [
        ({'draw': '3', 'length': 'abc'}, 3),  # SPEC-E6.1: refused while the model is validated
        ({'draw': 0, 'length': 'abc'}, 0),  # the least draw a request may send
        ([('draw', '4'), ('columns[0]x', 'a')], 4),  # refused before that, while the flat keys are read
        (iter([('draw', '5'), ('length', 'abc')]), 5),  # pairs that can be read only once
        ({'draw': ['6'], 'columns[0][data]': ['a'], 'length': ['abc']}, 6),  # urllib's parse_qs: every value a list
        ({'draw': 'x'}, None),  # SPEC-E6.2: the draw itself is the malformed part
        ({'draw': 2147483648}, None),  # SPEC-E6.2, SPEC-P10.2: one above the largest draw
        ({'draw': -1}, None),  # SPEC-E6.2, PRD-P9: one below the smallest
        ({'length': 'abc'}, None),  # no draw sent
        ([('draw', '1'), ('draw', '2')], None),  # two draws: neither is the request's
        ({'draw': [3], 'length': 'abc'}, None),  # a JSON list is no draw: only a flat key's list holds its values
    ],
)
def test_a_malformed_request_carries_the_draw_it_could_read(request_data: Any, draw: int | None):
    with pytest.raises(MalformedRequestError) as refused:
        parse_request(request_data)
    assert refused.value.draw == draw


def test_a_key_that_is_no_text_is_refused():
    """PRD-P6: a pair whose key is no text is refused, where a text key that is not the request's own is left out.
    Catches a key read as its text form, which is left out and lets the rest of the request through."""
    with pytest.raises(MalformedRequestError):
        parse_request([('draw', '1'), (1, 'x')])  # pyright: ignore[reportArgumentType]  # what the test sends


@pytest.mark.parametrize('item', [('draw', '1', 'x'), ('draw',), ()], ids=['three', 'one', 'none'])
def test_an_item_of_other_than_two_is_no_pair_and_is_refused(item: tuple[str, ...]):
    """PRD-P6: a list of key-value pairs holds pairs only. Catches another item read as a pair, which fails to unpack
    instead of being refused."""
    with pytest.raises(MalformedRequestError):
        parse_request([item])  # pyright: ignore[reportArgumentType]  # what the test sends


def test_a_tuple_value_is_the_wrong_type_and_not_a_list_of_values():
    """PRD-P6: only a list holds several values of one flat key. Catches a tuple read as a list, whose single item
    would then be a valid ``start``."""
    with pytest.raises(MalformedRequestError):
        parse_request({'draw': '1', 'columns[0][data]': 'a', 'start': ('5',)})  # pyright: ignore[reportArgumentType]


@pytest.mark.parametrize(
    ('parameter', 'value'), [('draw', 2147483647), ('draw', 0), ('start', 0), ('start', 2**53 - 1)]
)
def test_a_paging_number_at_its_bound_is_read(parameter: str, value: int):
    """SPEC-P10.2's and SPEC-P10.1's other half, and SPEC-P9.1's and SPEC-P9.2's: a bound refuses nothing a client
    sends."""
    assert getattr(parse_request({parameter: value}), parameter) == value


def warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    """The event of each record, after checking that each is a WARNING of the library's logger (SPEC-E12.1)."""
    assert all((record.name, record.levelname) == ('datatables_backend', 'WARNING') for record in caplog.records), (
        caplog.records
    )
    return [record.msg for record in caplog.records]


@pytest.mark.parametrize(
    ('request_data', 'event', 'parameter'),
    [
        ({'draw': 2, 'start': 'ten'}, 'datatables_request_malformed', 'start'),
        ({'draw': 2, 'length': 1001}, 'datatables_length_refused', 'length'),
        ({'draw': 2, 'columns': [{'data': 'a'}], 'order': [{'column': 1}]}, 'datatables_request_malformed', 'order'),
        (
            {'draw': 2, 'columns': [{'data': 'a'}], 'search': {'groups': [{'columns': [1], 'term': 'x'}]}},
            'datatables_request_malformed',
            'search',
        ),
    ],
    ids=['wrong-type', 'length-limit', 'order-index', 'group-index'],
)
def test_a_malformed_request_is_logged_exactly_once(
    caplog: pytest.LogCaptureFixture, request_data: Any, event: str, parameter: str
):
    """SPEC-E13.1: one WARNING per refusal, under the event of its case. Every refusal is logged in one place; a
    field's refusal and the three checks of `DTParams` take their event from different tables, so these four stand
    for all of them. The record's `parameter` is the request parameter, by which an operator tells one from another:
    the event alone does not say what is wrong."""
    with caplog.at_level(logging.DEBUG), pytest.raises(MalformedRequestError):
        parse_request(request_data)
    assert warnings(caplog) == [event]
    assert [vars(record)['parameter'] for record in caplog.records] == [parameter]


@pytest.mark.parametrize('key', ['columns[0][searchable]', 'columns.0.searchable'])
def test_a_refused_value_names_the_parameter_and_never_the_key_or_the_value(caplog: pytest.LogCaptureFixture, key: str):
    """SPEC-P12.1, SPEC-E10.1: the path below the parameter is the client's own key when it sends dotted keys."""
    with caplog.at_level(logging.DEBUG), pytest.raises(MalformedRequestError) as refused:
        parse_request([('draw', '1'), (key, 'MARKER_V')])
    # The message names the protocol's own field, from a table of ours; the log record names none
    assert str(refused.value) == 'Invalid columns parameter: searchable must be true or false.'
    assert caplog.records
    logged = repr([vars(record) for record in caplog.records])
    assert 'MARKER_V' not in logged
    assert 'searchable' not in logged


def test_a_refusal_never_quotes_the_value():
    with pytest.raises(MalformedRequestError) as refused:
        parse_request({'start': 'secret-value'})
    assert 'secret-value' not in str(refused.value)


@pytest.mark.parametrize(
    'body',
    [{'search': {'value': '\ud800'}}, {'columns': [{'data': '\ud800'}]}],
    ids=['search', 'column data'],
)
def test_text_no_driver_can_encode_is_refused(body: dict[str, Any]):
    """SPEC-P11.1: a lone surrogate, in the global search and in a column's `data`."""
    with pytest.raises(MalformedRequestError):
        parse_request(body)


@pytest.mark.parametrize(
    'value',
    [[1], [None], [['a']], 1, {'a': 1}],
    ids=['number-in-list', 'null-in-list', 'list-in-list', 'number', 'object'],
)
def test_a_null_criterion_with_a_value_that_is_not_text_is_malformed(value: Any):
    """SPEC-F36.3: `null` reads no value, but a value that is no text is no SearchBuilder request."""
    tree = {'logic': 'AND', 'criteria': [{'condition': 'null', 'origData': 'a', 'value': value}]}
    with pytest.raises(MalformedRequestError, match='searchBuilder'):
        parse_request({'columns': [{'data': 'a'}], 'searchBuilder': tree})


@pytest.mark.parametrize(
    'body',
    [
        {'columns': [{'data': 'a', 'search': {'value': '\ud800'}}]},
        {
            'columns': [{'data': 'a'}],
            'searchBuilder': {'criteria': [{'condition': '=', 'origData': 'a', 'value': ['\ud800']}]},
        },
        {'columns': [{'data': 'a', 'search': {'multi_values': ['x', '\ud800']}}]},
    ],
    ids=['column-search', 'searchbuilder-value', 'multi-values-entry'],
)
def test_a_lone_surrogate_in_a_filter_value_is_malformed(body: dict[str, Any]):
    """SPEC-P11.3: every place a client's text reaches a database, not only the global search."""
    with pytest.raises(MalformedRequestError):
        parse_request(body)


def test_a_valid_surrogate_pair_is_the_one_character_it_writes():
    """SPEC-P11.2: JSON writes a character beyond U+FFFF as two escapes. Read as two lone surrogates it would be
    refused (SPEC-P11.1) or break the driver; it is the one character."""
    body = json.loads('{"search": {"value": "\\ud83d\\ude00"}}')
    assert parse_request(body).search.value == '\U0001f600'


def test_the_log_line_of_a_refused_length_holds_none_of_its_digits(caplog: pytest.LogCaptureFixture):
    """SPEC-E10.2: the number the client sent is the client's text, so the line names the parameter and not the
    number."""
    with caplog.at_level(logging.DEBUG), pytest.raises(MalformedRequestError):
        parse_request({'draw': 2, 'length': 123456})
    assert warnings(caplog) == ['datatables_length_refused']
    assert '123456' not in logged_text(caplog)


def test_a_structural_error_and_a_user_error_are_not_one_kind():
    """SPEC-E6.3: code that catches `MalformedRequestError` to answer 422 must not catch the user errors the library
    answers itself, nor the other way round."""
    assert not issubclass(MalformedRequestError, InvalidFilterError)
    assert not issubclass(InvalidFilterError, MalformedRequestError)


@pytest.mark.parametrize(
    'request_data',
    [
        [('draw', '1'), ('draw', '2')],
        [('columns[0][data]', 'a'), ('columns.0.data', 'b')],
        {'columns[0][data]': 'a', 'columns.0.data': 'b'},
    ],
    ids=['same key', 'bracket and dot, pairs', 'bracket and dot, mapping'],
)
def test_a_flat_key_given_twice_is_refused(request_data: Any):
    """SPEC-P6.2: the dotted and the bracketed spelling are one key, so two values for it are refused."""
    with pytest.raises(MalformedRequestError):
        parse_request(request_data)


def test_flat_indexes_with_a_gap_are_refused():
    """SPEC-P6.2: `columns[0]` and `columns[2]` with no `columns[1]`."""
    with pytest.raises(MalformedRequestError):
        parse_request({'columns[0][data]': 'a', 'columns[2][data]': 'b'})


@pytest.mark.parametrize('form', ['spring', 'dots', 'mixed'])
def test_the_dotted_form_reads_as_the_bracketed_one(form: str):
    dotted = [(reshaped(key, form), value) for key, value in BRACKETED]
    assert parse_request(dotted) == parse_request(BRACKETED)
    assert parse_request(dict(dotted)) == parse_request(dict(BRACKETED))


def test_keys_a_real_client_adds_are_ignored():
    """SPEC-P3.1, SPEC-P3.2: DataTables' GET cache-buster ``_``, an app's own ``ajax.data`` keys in either notation,
    and the keys of an extension, though some have the shape of a request parameter's."""
    extras = [
        ('_', '1763550000000'),
        ('_[x]', '1'),
        ('myApp.x', '1'),
        ('myAppKey', 'x'),
        ('status', 'open'),
        ('filter[owner]', 'me'),
        ('app.key', 'x'),
        ('filters[user.id]', '1'),
        ('app..key', 'x'),
    ]
    assert parse_request(BRACKETED + extras) == parse_request(BRACKETED)


def test_an_app_key_beside_a_json_body_is_ignored():
    """SPEC-P3.1: in a JSON body too."""
    body = {'draw': 1, 'columns': [{'data': 'name'}], 'search': {'value': 'ann'}}
    extras = {'filter[owner]': 'me', 'app.key': 'x', '_': '1', 'myAppKey': 'x'}
    assert parse_request({**body, **extras}) == parse_request(body)


def test_what_a_request_leaves_out_adds_nothing():
    """PRD-P4, PRD-P6: a client may send the parts it uses alone. What it leaves out reads as DataTables' own default:
    no search, no filter, a column that can be searched and sorted, ascending, and no counts of SearchPanes' modes.
    Another reading would sort, filter or refuse where the client asked for nothing."""
    params = parse_request(
        {
            'columns': [{}],
            'order': [{'column': 0}],
            'searchBuilder': {'criteria': [{}]},
            'searchPanes_options': {},
        }
    )
    column = params.columns[0]
    control = column.columnControl.search
    assert (params.draw, params.start, params.search.value, params.search.regex) == (0, 0, '', False)
    assert (column.data, column.name, column.searchable, column.orderable) == ('', '', True, True)
    assert (control.value, control.logic, control.type, control.mask) == ('', '', '', '')
    assert params.order[0].dir == 'asc'
    assert params.searchBuilder is not None
    [read] = params.searchBuilder.criteria
    assert isinstance(read, BuilderCriterion)
    assert (read.condition, read.origData, read.data, read.type, read.value) == (None, '', '', '', [])
    modes = params.searchPanes_options
    assert modes is not None
    assert (modes.cascade, modes.viewCount, modes.viewTotal) == (False, True, False)


def test_an_apps_strict_base_does_not_make_a_request_refuse_unknown_keys():
    """PRD-P3, PRD-P4: an app may add fields to `DTParams` on a base of its own that forbids unknown keys. DataTables'
    cache-buster `_` is still ignored; refused, every request of the table would be."""

    class Strict(BaseModel):
        model_config = ConfigDict(extra='forbid')

    class AppParams(Strict, DTParams):
        tenant: str = ''

    assert AppParams.model_validate({'draw': 1, 'tenant': 'a', '_': '1763550000000'}).draw == 1


def test_a_json_body_keyed_by_an_enum_is_read_as_one_keyed_by_text():
    """PRD-P1: an app that builds the body in Python may key it by a `StrEnum`, whose members are text. Taken for flat
    keys, its columns, a list of objects, would be refused as JSON mixed with a form."""

    class Key(StrEnum):
        DRAW = 'draw'
        COLUMNS = 'columns'

    body: dict[str, Any] = {Key.DRAW: 1, Key.COLUMNS: [{'data': 'a'}]}
    assert parse_request(body) == parse_request({'draw': 1, 'columns': [{'data': 'a'}]})


def test_unknown_fields_of_a_protocol_object_are_ignored():
    """SPEC-P4.1: `columns[0][foo]` and `search[smart]`, which a newer DataTables or a plug-in may send."""
    unknown = [('columns[0][foo]', 'x'), ('search[smart]', 'true')]
    assert parse_request(BRACKETED + unknown) == parse_request(BRACKETED)


# -- fixed and grouped searches (PRD-F46) ---

#: The base request of the spec's `items` table (SPEC-F46's indexes: `name` 1, `colour` 2, `note` 7)
ITEMS = ('id', 'name', 'colour', 'price', 'made', 'at', 'active', 'note', 'secret')
#: Where a fixed or grouped search is set, and the request parameter a refusal of it names
SEARCH_PLACES = {'fixed': 'search', 'column': 'columns', 'groups': 'search', 'groupsFixed': 'search'}


def _items(*, search: dict[str, Any] | None = None, colour: dict[str, Any] | None = None) -> dict[str, Any]:
    """The base request as JSON, with ``search`` merged into the global search and ``colour`` into the search of the
    third column."""
    columns = [{'data': name, 'search': {'value': ''}} for name in ITEMS]
    columns[2]['search'] |= colour or {}
    return {'draw': 1, 'start': 0, 'length': 10, 'columns': columns, 'search': {'value': '', **(search or {})}}


def _search_set(place: str, term: Any, *, name: str = 'f', columns: tuple[Any, ...] = (1, 7), count: int = 1) -> Any:
    """The JSON body that sets ``count`` searches of ``place`` with ``term``."""
    entry: dict[str, Any] = {'name': name, 'term': term}
    if place in ('groups', 'groupsFixed'):
        entry['columns'] = list(columns)
        if place == 'groups':
            del entry['name']
    if place == 'column':
        return _items(colour={'fixed': [entry] * count})
    return _items(search={place: [entry] * count})


def _search_form(place: str, term: str, *, columns: tuple[Any, ...] = (1, 7)) -> list[tuple[str, str]]:
    """The pairs DataTables adds to the form for one search of ``place``, in its own spelling (decision 018)."""
    prefix = {
        'fixed': 'search[fixed][0]',
        'column': 'columns[2][search][fixed][0]',
        'groups': 'search[groups][0]',
        'groupsFixed': 'search[groupsFixed][0]',
    }[place]
    pairs: list[tuple[str, str]] = []
    if place in ('groups', 'groupsFixed'):
        pairs += [(f'{prefix}[columns][]', str(index)) for index in columns]
    if place != 'groups':
        pairs.append((f'{prefix}[name]', 'f'))
    return [*pairs, (f'{prefix}[term]', term)]


@pytest.mark.parametrize('place', SEARCH_PLACES)
def test_a_fixed_or_grouped_search_is_read_from_json_and_from_the_form_datatables_writes(place: str):
    """SPEC-F46.1: the four places parse to the same `DTParams` in both encodings. The request differs from one without
    the search (it is not dropped, PRD-P5), from one with another term, and, for a group, with other columns; two
    requests that differ only in a search's `name` are equal (PRD-F46: a name is not read)."""
    kept = parse_request(_search_set(place, 'red'))
    assert kept == parse_request([*as_pairs(_items()), *_search_form(place, 'red')])
    assert kept != parse_request(_items())
    assert kept != parse_request(_search_set(place, 'blue'))
    assert kept == parse_request(_search_set(place, 'red', name='other'))
    if place in ('groups', 'groupsFixed'):
        assert kept != parse_request(_search_set(place, 'red', columns=(1, 2)))
        parse_request(_search_set(place, 'red', columns=(0, 8)))  # the first and the last of the nine columns


def test_empty_lists_of_fixed_and_grouped_searches_are_no_search():
    """SPEC-F46.1: DataTables omits an empty list (READ, PRD-P5) and another client may send `[]`, which parses to the
    request without it."""
    empty = _items(search={'fixed': [], 'groups': [], 'groupsFixed': []}, colour={'fixed': []})
    assert parse_request(empty) == parse_request(_items())


@pytest.mark.parametrize('encoding', ['json', 'form'])
@pytest.mark.parametrize('place', SEARCH_PLACES)
def test_a_function_term_is_refused_naming_where_it_was_set(place: str, encoding: str):
    """SPEC-F46.10: a function arrives as the text `function` (decision 018) and cannot run on the server; it is
    `MalformedRequestError`, not a search for that word. The message is the same whatever was sent."""
    encoded = (
        json.loads(json.dumps(_search_set(place, 'function')))  # decoded text, as a request holds it
        if encoding == 'json'
        else [*as_pairs(_items()), *_search_form(place, 'function')]
    )
    with pytest.raises(MalformedRequestError) as refused:
        parse_request(encoded)
    parameter = SEARCH_PLACES[place]
    assert refused.value.parameter == parameter
    assert str(refused.value) == (
        f'Invalid {parameter} parameter: a fixed or grouped search holds a function, which the server cannot run. '
        'Give it a text term.'
    )


@pytest.mark.parametrize('term', [5, None, ['a']], ids=['number', 'null', 'list'])
@pytest.mark.parametrize('place', SEARCH_PLACES)
def test_a_term_that_is_not_text_is_refused(place: str, term: Any):
    """SPEC-F46.10: DataTables always sends text (decision 018), so another type is an integration bug; a number is not
    searched as its digits. The spec words the message for `search`; for a column's term this reads it as
    `Invalid columns parameter: ...`, as the other two refusals of a column's term are."""
    with pytest.raises(MalformedRequestError) as refused:
        parse_request(_search_set(place, term))
    parameter = SEARCH_PLACES[place]
    assert refused.value.parameter == parameter
    assert str(refused.value) == f'Invalid {parameter} parameter: term must be text.'


@pytest.mark.parametrize('encoding', ['json', 'form'])
@pytest.mark.parametrize(
    'index', [9, 20, -1, 'x', True], ids=['past-the-last', 'far-past-it', 'negative', 'text', 'boolean']
)
@pytest.mark.parametrize('place', ['groups', 'groupsFixed'])
def test_a_group_over_a_column_the_request_does_not_have_is_refused(place: str, index: Any, encoding: str):
    """SPEC-F46.10: the request holds nine columns, so index 9 is outside it, as are 20, `-1`, a text and a JSON
    boolean (never 1); the last one (8) is read (SPEC-F46.1)."""
    columns = (1, index)
    encoded = (
        _search_set(place, 'red', columns=columns)
        if encoding == 'json'
        else [*as_pairs(_items()), *_search_form(place, 'red', columns=columns)]
    )
    with pytest.raises(MalformedRequestError) as refused:
        parse_request(encoded)
    assert refused.value.parameter == 'search'
    assert str(refused.value) == (
        "Invalid search parameter: a grouped search's columns must be indexes of the request's columns."
    )


@pytest.mark.parametrize('place', ['groups', 'groupsFixed'])
def test_a_grouped_search_under_a_column_is_refused(place: str):
    """SPEC-F46.10: DataTables sends grouped searches under `search` only (decision 018); one under a column would be
    a filter nobody reads, so it is refused rather than dropped."""
    entry = {'columns': [1], 'term': 'red', **({'name': 'g'} if place == 'groupsFixed' else {})}
    with pytest.raises(MalformedRequestError) as refused:
        parse_request(_items(colour={place: [entry]}))
    assert refused.value.parameter == 'columns'
    assert str(refused.value) == (
        'Invalid columns parameter: a column search holds a grouped search, which belongs under search. Send it there.'
    )
    parse_request(_items(colour={place: []}))


@pytest.mark.parametrize('place', SEARCH_PLACES)
def test_a_list_of_fixed_or_grouped_searches_holds_at_most_64(place: str):
    """SPEC-F46.10: 64 entries parse and 65 are `MalformedRequestError`, in each of the four lists; the reason names no
    term (the 65 entries hold a sentinel)."""
    parse_request(_search_set(place, 'red', count=64))
    with pytest.raises(MalformedRequestError) as refused:
        parse_request(_search_set(place, 'sentinel-term', count=65))
    parameter = SEARCH_PLACES[place]
    assert refused.value.parameter == parameter
    assert str(refused.value) == (
        f'Invalid {parameter} parameter: a list of fixed or grouped searches holds more than 64. Set at most 64.'
    )


@pytest.mark.parametrize(
    'key',
    [
        'columns[0][data',
        'columns[0]].data',
        'columns[0]data',
        'columns[0][name]x',
        'search..value',
        'search.value]',
        'search[value]x',
        'order.[0].dir',
        'order[0]]',
        'columns[0][search.value]',
        'search[a.b]',
        'search[value]]',
        'columns[0.x][data]',  # SPEC-P7.1
        'columns[0][data][]x',
        'columns[1234567890][data]',
    ],
)
def test_a_protocol_key_of_unknown_shape_is_refused(key: str):
    """SPEC-P7.1: each key alone over keys it cannot collide with, so only the shape rule can refuse it."""
    with pytest.raises(MalformedRequestError, match=r'^Invalid (columns|search|order) parameter\.$'):
        parse_request([('draw', '1'), (key, 'x')])


def test_a_refused_key_shape_names_the_parameter_and_never_the_key(caplog: pytest.LogCaptureFixture):
    with pytest.raises(MalformedRequestError) as refused:
        parse_request([*BRACKETED, ('columns[0][name]secret', 'x')])
    assert str(refused.value) == 'Invalid columns parameter.'
    assert 'secret' not in str(refused.value)
    assert all('secret' not in str(vars(record)) for record in caplog.records)


@pytest.mark.parametrize(('key', 'digit'), [('columns[\u00b2][data]', '\u00b2'), ('columns.\u0660.data', '\u0660')])
def test_a_non_ascii_digit_index_is_refused_without_quoting_it(key: str, digit: str):
    """SPEC-P7.1: superscript two and ARABIC-INDIC DIGIT ZERO are Unicode digits, not indexes."""
    with pytest.raises(MalformedRequestError) as refused:
        parse_request([(key, 'a')])
    assert digit not in str(refused.value)


@pytest.mark.parametrize(
    'pairs',
    [
        [('columns[00][data]', 'a')],
        [('columns.00.data', 'a')],
        [('columns[0][data]', 'a'), ('columns[01][data]', 'b')],
    ],
)
def test_an_index_with_a_leading_zero_is_refused(pairs: list[tuple[str, str]]):
    """SPEC-P7.1: `columns[01]` where a lenient parser would read column 1."""
    with pytest.raises(MalformedRequestError, match='columns'):
        parse_request(pairs)


#: The options SearchPanes sends on every request (decision 020), as a form and as JSON booleans
DEFAULT_OPTIONS_FORM = [
    ('searchPanes_options[cascade]', 'false'),
    ('searchPanes_options[viewCount]', 'true'),
    ('searchPanes_options[viewTotal]', 'false'),
]
DEFAULT_OPTIONS_JSON = {'searchPanes_options': {'cascade': False, 'viewCount': True, 'viewTotal': False}}


@pytest.mark.parametrize(
    'request_',
    [
        [*BRACKETED, *DEFAULT_OPTIONS_FORM],
        {'columns': [{'data': 'team'}], **DEFAULT_OPTIONS_JSON},
        [*BRACKETED, ('searchPanes[team][0]', 'red'), ('searchPanes_null[team][0]', 'false')],
        {'columns': [{'data': 'team'}], 'searchPanes': {'team': []}},
        {'columns': [{'data': 'team'}], 'searchPanes': {'team': {}}, 'searchPanes_null': {'team': {}}},
        [*BRACKETED, ('searchPanes_options[cascade]', 'true')],
        [*BRACKETED, ('searchPanes_options[viewTotal]', 'true')],
        {'columns': [{'data': 'team'}], 'searchPanes_options': {'cascade': True}},
    ],
    ids=[
        'default-options-form',
        'default-options-json',
        'selection',
        'empty-pane-list',
        'empty-pane-object',
        'cascade',
        'view-total',
        'json-cascade',
    ],
)
def test_what_searchpanes_sends_in_each_of_its_modes_parses(request_: list[tuple[str, str]] | dict[str, Any]):
    """SPEC-P5.2: the defaults SearchPanes sends on every request, a selection with its `searchPanes_null` flag, an
    empty pane, and the cascade and view-total modes, whose counts PRD-R8 answers. Refusing the defaults would refuse
    every request of a table with SearchPanes; refusing a selection is what the library did before PRD-F47, and
    refusing a mode what it did before #342."""
    parse_request(request_)


@pytest.mark.parametrize(
    'request_',
    [
        [*BRACKETED, ('searchPanes_options[viewCount]', 'maybe')],
        {'columns': [{'data': 'team'}], 'searchPanes_options': {'cascade': 1}},
        {'columns': [{'data': 'team'}], 'searchPanes_options': {'viewTotal': 'yes'}},
        [*BRACKETED, ('searchPanes_options[0]', 'true')],
    ],
    ids=['view-count-text', 'cascade-json-number', 'view-total-json-text', 'no-name'],
)
def test_a_searchpanes_option_that_is_neither_true_nor_false_is_malformed(
    request_: list[tuple[str, str]] | dict[str, Any],
):
    """SPEC-F47.9: SearchPanes sends `true` or `false` (decision 020); reading anything else as false would answer a
    mode the client may have asked for, and `viewCount`, though not read, is checked as the other two."""
    with pytest.raises(MalformedRequestError):
        parse_request(request_)


def test_searchpanes_null_is_not_read():
    """SPEC-F47.9: the flag is also true for a JSON `0` or `false` (decision 020), so the value decides, never the
    flag; a request with the flag and no selection is the base request. Reading it as an empty-option selection would
    filter the table with nothing selected. It is ignored like any unknown key, so `DTParams` holds no field for it
    (#358)."""
    flagged = [('searchPanes_null[team][0]', 'true')]
    assert parse_request(BRACKETED + flagged) == parse_request(BRACKETED)
    body = {'columns': [{'data': 'team'}]}
    parsed = parse_request({**body, 'searchPanes_null': {'team': {'0': True}}})
    assert parsed == parse_request(body)
    assert 'searchPanes_null' not in parsed.model_dump()


@pytest.mark.parametrize('last', [True, ['team']], ids=['boolean', 'list'])
def test_a_searchpanes_last_that_is_not_text_is_malformed_and_names_it(last: Any):
    """SPEC-F47.9: `searchPanesLast` decides which selection a count leaves out (PRD-R8), so it is read: a name that
    is no text or whole number cannot be matched to a pane key, and dropping it silently would count with a selection
    the client left out. A form's `searchPanesLast=team`, the only form SearchPanes sends, parses."""
    parse_request([*BRACKETED, ('searchPanesLast', 'team')])
    with pytest.raises(MalformedRequestError) as refused:
        parse_request({'columns': [{'data': 'team'}], 'searchPanesLast': last})
    assert refused.value.parameter == 'searchPanesLast'
    assert 'searchPanesLast' in str(refused.value)


def test_a_json_null_searchpanes_last_is_absent():
    """SPEC-F47.9: a JSON `null` names no pane, so it leaves nothing out, as no `searchPanesLast` does; refusing it
    would fail a client that clears the key by nulling it."""
    body = {'columns': [{'data': 'team'}], 'searchPanes': {'team': ['a']}}
    assert parse_request({**body, 'searchPanesLast': None}) == parse_request(body)


#: A column's `data` as a pane key, and the columns a request holds for it: dotted for nested-object rows, whole
#: numbers for array rows (decision 020's harness; DataTables 2 and 3, SearchPanes 2 and 3)
PANE_DATAS = [
    pytest.param(('user.name',), 'user.name', id='dotted'),
    pytest.param(('0', '1'), '1', id='integer'),
    pytest.param(('0', '1'), '0', id='integer-zero'),
]


def json_columns(datas: tuple[str, ...]) -> list[dict[str, Any]]:
    """The columns of a DataTables 3 JSON body: an integer `data` is a JSON number."""
    return [{'data': int(data) if data.isdigit() else data} for data in datas]


@pytest.mark.parametrize(('datas', 'pane'), PANE_DATAS)
@pytest.mark.parametrize('level', ['[0]', '[]'], ids=['indexed', 'appended'])
def test_a_form_selection_keyed_by_a_dotted_or_integer_data_is_the_selection_its_json_spelling_is(
    datas: tuple[str, ...], pane: str, level: str
):
    """SPEC-P7.3: the first segment under `searchPanes` is a column's `data` as sent, so the form
    DataTables posts for `data: 'user.name'` or `data: 1` (with `searchPanes_null` and `searchPanesLast`, as captured)
    parses. Refused (the keys of PRD-P7 read as a path), the table with SearchPanes on such a column is dead on a
    form body, and an integer key read as an index builds a list with a gap or one that is no object."""
    form = form_request(
        datas,
        (f'searchPanes[{pane}]{level}', 'ann'),
        (f'searchPanes_null[{pane}]{level}', 'false'),
        ('searchPanesLast', pane),
    )
    for selection in ({'0': 'ann'}, ['ann']):
        body = {'draw': 1, 'columns': json_columns(datas), 'searchPanes': {pane: selection}, 'searchPanesLast': pane}
        assert form == parse_request(body)
    assert form.searchPanes == {pane: ['ann']}
    assert form.searchPanesLast == pane


@pytest.mark.parametrize(
    'key',
    [
        'searchPanes[]',
        'searchPanes[a[b]][0]',
        'searchPanes[a[b][0]',
        'searchPanes[[b][0]',
        'searchPanes[a]b][0]',
        'searchPanes[user.name][01]',
        'searchPanes[user.name][1234567890]',
        'searchPanes[user.name][1]',
        'searchPanes[user.name][a.b]',
        'searchPanes[1][01]',
        'searchPanes[1][1]',
        'searchPanes_options[a.b]',
        'columns[0][user.name]',
        'order[0][user.name]',
        'searchBuilder[criteria][0][user.name]',
    ],
)
def test_only_the_first_segment_under_searchpanes_is_read_as_a_data_the_rest_keeps_its_shape_rules(key: str):
    """SPEC-P7.3: a missing data, a `[` or `]` inside the data segment, the index rules (no leading zero, nine digits, no gap) below
    it and every other key keep PRD-P7's refusal; reading the whole key leniently would half-read what it cannot. The
    accepted key is parsed first, so a request refused for its dotted data alone does not pass this test."""
    parse_request([('columns[0][data]', 'user.name'), ('searchPanes[user.name][0]', 'ann')])
    with pytest.raises(MalformedRequestError):
        parse_request([('columns[0][data]', 'user.name'), (key, 'x')])


def builder_criterion(orig_data: Any) -> dict[str, Any]:
    return {
        'searchBuilder': {
            'logic': 'AND',
            'criteria': [{'condition': '=', 'origData': orig_data, 'type': 'string', 'value': ['a']}],
        }
    }


def test_a_whole_number_naming_a_column_is_read_as_its_text_in_origdata_and_searchpanes_last():
    """SPEC-P20.3: `columns[i][data]` reads an integer as its text (SPEC-P20.1), so a client that builds its own
    request and names an array-row column by its number in `origData` or `searchPanesLast` means that column; refused,
    it gets a 422 for a request with the same meaning as `columns[i][data]`."""
    columns = {'columns': [{'data': 0}, {'data': 1}]}
    assert parse_request({**columns, **builder_criterion(1)}) == parse_request({**columns, **builder_criterion('1')})
    assert parse_request({**columns, 'searchPanesLast': 1}) == parse_request({**columns, 'searchPanesLast': '1'})
    assert parse_request({**columns, 'searchPanesLast': 1}).searchPanesLast == '1'


@pytest.mark.parametrize('value', [True, False, 1.5], ids=repr)
def test_a_boolean_or_fraction_naming_a_column_in_origdata_and_searchpanes_last_is_malformed(value: Any):
    """SPEC-P20.3: only a whole number is a column's number; a boolean would read as 1 or 0 and a fraction as no
    column, so each is refused and names its parameter. The whole number alongside parses, so a blanket refusal does
    not pass."""
    columns = {'columns': [{'data': 0}, {'data': 1}]}
    parse_request({**columns, **builder_criterion(1), 'searchPanesLast': 1})
    with pytest.raises(MalformedRequestError) as in_builder:
        parse_request({**columns, **builder_criterion(value)})
    assert in_builder.value.parameter == 'searchBuilder'
    with pytest.raises(MalformedRequestError) as in_last:
        parse_request({**columns, 'searchPanesLast': value})
    assert in_last.value.parameter == 'searchPanesLast'


def test_idle_searchpanes_and_columncontrol_parameters_are_accepted():
    """SPEC-P5.3: SearchPanes sends an empty pane, and ColumnControl an empty search, on every request."""
    idle = [
        ('columns[2][columnControl][search][value]', ''),
        ('columns[2][columnControl][search][logic]', 'contains'),
        ('columns[2][columnControl][search][type]', 'text'),
    ]
    without_column_control = {'columns': {'__all__': {'columnControl'}}}
    assert parse_request(BRACKETED + idle).model_dump(exclude=without_column_control) == parse_request(
        BRACKETED
    ).model_dump(exclude=without_column_control)
    body: dict[str, Any] = {'columns': [{'data': 'a', 'columnControl': {'list': {}}}], 'searchPanes': {}}
    assert parse_request(body).model_dump(exclude=without_column_control) == parse_request(
        {'columns': [{'data': 'a'}]}
    ).model_dump(exclude=without_column_control)


def test_an_index_too_long_for_a_number_is_refused():
    """SPEC-P7.1: a `MalformedRequestError`, not a `ValueError` from converting the index."""
    with pytest.raises(MalformedRequestError, match='columns'):
        parse_request([(f'columns[{"1" * 5000}][data]', 'a')])


def test_a_multi_dict_keeps_every_value_of_a_repeated_key():
    """Starlette's, Werkzeug's and Django's multi-dicts give one value per key through ``.items()``."""
    from starlette.datastructures import ImmutableMultiDict

    repeated: ImmutableMultiDict[str, str] = ImmutableMultiDict(
        [
            ('searchBuilder[criteria][0][condition]', 'between'),
            ('searchBuilder[criteria][0][origData]', 'age'),
            ('searchBuilder[criteria][0][value][]', '1'),
            ('searchBuilder[criteria][0][value][]', '9'),
        ]
    )
    builder = parse_request(repeated).searchBuilder
    assert builder is not None
    criterion = builder.criteria[0]
    assert isinstance(criterion, BuilderCriterion)
    assert criterion.value == ['1', '9']
    with pytest.raises(MalformedRequestError):
        parse_request(ImmutableMultiDict([('search[value]', 'a'), ('search[value]', 'b')]))


class FormOfAnotherFramework:
    """A multi-dict that is no `Mapping`: it iterates over its keys and gives a key's values through `getlist`."""

    def __init__(self, pairs: list[tuple[str, str]]) -> None:
        self._pairs = pairs

    def __iter__(self) -> Iterator[str]:
        return iter(dict(self._pairs))

    def getlist(self, key: str) -> list[str]:
        return [value for name, value in self._pairs if name == key]


def test_a_multi_dict_that_is_no_mapping_is_read_through_getlist():
    """PRD-P1: a framework's form that offers `getlist` is a multi-dict whatever its class inherits. Catches it read as
    the pairs it iterates over, which are its keys, so that every request of that framework is refused."""
    form: Any = FormOfAnotherFramework([('draw', '3'), ('columns[0][data]', 'name'), ('search[value]', 'ann')])
    params = parse_request(form)
    assert (params.draw, params.columns[0].data, params.search.value) == (3, 'name', 'ann')


@pytest.mark.parametrize(
    'request_data',
    [
        [
            ('searchBuilder[criteria][0][condition]', '='),
            ('searchBuilder[criteria][0][origData]', 'name'),
            ('searchBuilder[criteria][0][value][][x]', 'red'),
        ],
        [('searchBuilder[criteria][][condition]', '=')],
        {'searchBuilder': {'criteria': ['x']}},
    ],
)
def test_a_searchbuilder_part_of_the_wrong_kind_is_refused(request_data: Any):
    with pytest.raises(MalformedRequestError):
        parse_request(request_data)


@pytest.mark.parametrize('key', ['search[value]', 'columns[0][data]', 'searchBuilder[criteria][0][value]'])
@pytest.mark.parametrize('field_first', [True, False])
def test_a_field_and_a_value_under_one_append_are_refused_in_either_order(key: str, field_first: bool):
    pairs = [(f'{key}[][x]', '1'), (f'{key}[]', '2')]
    with pytest.raises(MalformedRequestError):
        parse_request(pairs if field_first else pairs[::-1])


@pytest.mark.parametrize('value_first', [True, False])
def test_a_value_and_a_field_under_one_key_are_refused_in_either_order(value_first: bool):
    """PRD-P6: keys that collide are refused wherever they stand. Catches a field read under a part that
    already holds a value and let through, which makes the refusal depend on the order of the keys."""
    pairs = [('draw', '1'), ('start', '0'), ('start[x]', '2')]
    with pytest.raises(MalformedRequestError):
        parse_request(pairs if value_first else [pairs[0], pairs[2], pairs[1]])


def _with_columncontrol(columncontrol: dict[str, Any]) -> dict[str, Any]:
    """A request whose third column holds ColumnControl's part, as the client's JSON body (`submitAs: 'json'`) has it;
    `as_pairs` writes the same as the form DataTables posts by default."""
    columns: list[dict[str, Any]] = [{'data': 'id'}, {'data': 'name'}, {'data': 'team', 'columnControl': columncontrol}]
    return {'draw': 4, 'start': 0, 'length': 10, 'columns': columns}


_CLIENT_SEARCH = {'value': '', 'logic': 'contains', 'type': 'text'}
#: What ColumnControl sends for a search or a list that is active (decision 007)
ACTIVE_COLUMNCONTROL = {
    'contains': {'search': {**_CLIENT_SEARCH, 'value': 'ann'}},
    'empty': {'search': {**_CLIENT_SEARCH, 'logic': 'empty'}},
    'notEmpty': {'search': {**_CLIENT_SEARCH, 'logic': 'notEmpty'}},
    'greater': {'search': {'value': '5', 'logic': 'greater', 'type': 'num'}},
    'lessOrEqual': {'search': {'value': '5', 'logic': 'lessOrEqual', 'type': 'num'}},
    'date': {'search': {'value': '2024-03-05', 'logic': 'greater', 'type': 'date', 'mask': 'YYYY-MM-DD'}},
    'list': {'list': {'0': 'a', '1': 'b'}},
}


@pytest.mark.parametrize('shape', ACTIVE_COLUMNCONTROL)
def test_an_active_columncontrol_filter_is_read_alike_as_json_and_as_a_form(shape: str):
    """SPEC-P5.4: the filter is kept, not dropped (the request differs from one without it), and the JSON body and the
    default form give equal requests."""
    body = _with_columncontrol(ACTIVE_COLUMNCONTROL[shape])
    from_json, from_form = parse_request(body), parse_request(as_pairs(body))
    assert from_json == from_form
    assert from_json != parse_request(_with_columncontrol({}))


def test_a_columncontrol_list_may_be_an_array_as_well_as_an_index_keyed_object():
    """SPEC-P5.4: the index-keyed object is what the client sends; an array is the same list."""
    assert parse_request(_with_columncontrol({'list': ['a', 'b']})) == parse_request(
        _with_columncontrol({'list': {'0': 'a', '1': 'b'}})
    )


def test_a_columncontrol_search_and_list_are_read_with_their_value_logic_and_entries():
    """SPEC-F45.1: the search keeps its value and logic; the list its entries, in index order, text as text and the
    empty text of the client's "Empty" option included."""
    body = _with_columncontrol({'search': ACTIVE_COLUMNCONTROL['contains']['search'], 'list': {'1': 'b', '0': ''}})
    for encoded in (body, as_pairs(body)):
        control = parse_request(encoded).columns[2].columnControl
        assert (control.search.value, control.search.logic) == ('ann', 'contains')
        assert control.list == ['', 'b']


@pytest.mark.parametrize(
    'idle',
    [
        {'search': {'value': '', 'logic': 'starts', 'type': 'text'}},
        {'search': {'value': '', 'logic': 'greater', 'type': 'num'}},
        {'search': {'value': '', 'logic': 'equal', 'type': 'date', 'mask': ''}},
        {'search': {'value': '', 'logic': '', 'type': 'text'}},
        {'list': {}},
    ],
    ids=['starts', 'greater', 'date', 'no-logic', 'list'],
)
def test_an_idle_columncontrol_filter_adds_nothing_as_json_and_as_a_form(idle: dict[str, Any]):
    """SPEC-P5.3: an empty value with a logic that needs none to be empty (`starts`, `greater`) or with no logic, the
    date control's idle shape and an empty list are what the client sends on every request; they filter nothing."""
    body = _with_columncontrol(idle)
    without = {'columns': {'__all__': {'columnControl'}}}
    for encoded in (body, as_pairs(body)):
        assert parse_request(encoded).model_dump(exclude=without) == parse_request(_with_columncontrol({})).model_dump(
            exclude=without
        )


_LOGIC_REFUSAL = (
    'Invalid columns parameter: a ColumnControl search sent a logic the server does not answer. Offer only contains, '
    'notContains, equal, notEqual, starts, ends, empty and notEmpty (a number control also greater, greaterOrEqual, '
    'less and lessOrEqual), or remove the control from the table.'
)
_LIST_REFUSAL = (
    'Invalid columns parameter: a ColumnControl list holds a value that is neither text nor a whole number. Give each '
    'option a text or whole-number value.'
)


@pytest.mark.parametrize('value', ['', 'SENTINEL-VALUE'])
@pytest.mark.parametrize('logic', ['like', 'SENTINEL-LOGIC', 'Contains'])
def test_a_columncontrol_logic_outside_the_set_is_refused_with_the_fix_and_none_of_the_text_sent(
    logic: str, value: str
):
    """SPEC-P5.5: the message names ColumnControl, says what to change, and is the same whatever was sent; so nothing
    sent is in it (PRD-E4)."""
    body = _with_columncontrol({'search': {'value': value, 'logic': logic, 'type': 'text'}})
    for encoded in (body, as_pairs(body)):
        with pytest.raises(MalformedRequestError) as refused:
            parse_request(encoded)
        assert str(refused.value) == _LOGIC_REFUSAL
        assert refused.value.parameter == 'columns'


_NO_LOGIC_REFUSAL = (
    "Invalid columns parameter: a ColumnControl search sent a value without a logic. Send the control's logic with its "
    'value.'
)


@pytest.mark.parametrize('search', [{'value': 'SENTINEL-VALUE', 'logic': '', 'type': 'text'}, {'value': 'SENTINEL'}])
def test_a_columncontrol_value_with_no_logic_is_refused_not_dropped(search: dict[str, Any]):
    """SPEC-P5.8: the client always sends a logic (decision 007), so a value without one is no search the library can
    answer; read as idle it would drop a filter with no sign."""
    body = _with_columncontrol({'search': search})
    for encoded in (body, as_pairs(body)):
        with pytest.raises(MalformedRequestError) as refused:
            parse_request(encoded)
        assert str(refused.value) == _NO_LOGIC_REFUSAL
        assert refused.value.parameter == 'columns'


def test_a_columncontrol_list_is_read_by_sorting_its_keys_not_by_building_a_list_as_long_as_the_largest():
    """SPEC-P5.9: a gap in the keys is closed up, and a key of nine digits costs no more than a key of one (counted,
    not timed: a list as long as the key held 8 GB, a walk to it made a billion calls)."""
    parsed: list[DTParams] = []
    peak, calls = cost(
        lambda: parsed.append(parse_request(_with_columncontrol({'list': {'999999999': 'b', '0': 'a'}})))
    )
    assert peak < 1_000_000  # a request without the list peaks at about 13 KB
    assert calls < 2_000  # and makes about 650 calls
    alone = parse_request(_with_columncontrol({'list': {'999999999': 'b'}}))
    assert parsed[0].columns[2].columnControl.list == ['a', 'b']
    assert alone.columns[2].columnControl.list == ['b']


def test_a_columncontrol_list_is_ordered_by_the_number_of_its_keys_not_by_their_text():
    """SPEC-P5.9: the keys 0, 2 and 10 read in that order; sorted as text, `10` would come before `2`."""
    listed = parse_request(_with_columncontrol({'list': {'10': 'c', '2': 'b', '0': 'a'}}))
    assert listed.columns[2].columnControl.list == ['a', 'b', 'c']


_LIST_KEY_REFUSAL = (
    'Invalid columns parameter: a ColumnControl list is neither an array nor an object keyed by whole-number indexes. '
    'Send an array, or an object keyed 0, 1, 2 and so on.'
)


@pytest.mark.parametrize('key', ['x', '1.5', '', ' 1', '\u0661', '-1', '01', '1' * 10])
def test_a_columncontrol_list_key_that_is_not_an_index_is_refused(key: str):
    """SPEC-P5.9: the object's keys are the client's indexes (`0`, or at most nine digits without a leading zero, as
    everywhere in a request), so any other key is no list the client sent, a negative one included."""
    with pytest.raises(MalformedRequestError) as refused:
        parse_request(_with_columncontrol({'list': {'0': 'a', key: 'b'}}))
    assert str(refused.value) == _LIST_KEY_REFUSAL


@pytest.mark.parametrize('scalar', ['x', 5, True, None], ids=repr)
def test_a_columncontrol_list_that_is_neither_an_array_nor_an_object_is_refused(scalar: Any):
    """SPEC-P5.9: the client sends an object, and `[list]=x` in a form is text."""
    with pytest.raises(MalformedRequestError) as refused:
        parse_request(_with_columncontrol({'list': scalar}))
    assert str(refused.value) == _LIST_KEY_REFUSAL


@pytest.mark.parametrize('entry', [True, None, 1.5, {}], ids=repr)
def test_a_columncontrol_list_entry_that_is_not_text_or_a_whole_number_is_refused(entry: Any):
    """SPEC-P5.6: a JSON boolean, null, fraction or object is no option value the library can match."""
    with pytest.raises(MalformedRequestError) as refused:
        parse_request(_with_columncontrol({'list': {'0': entry}}))
    assert str(refused.value) == _LIST_REFUSAL


def test_a_columncontrol_list_entry_that_is_a_whole_number_reads_as_its_text():
    """SPEC-P5.6: the client does not coerce option values, so the number 1 arrives as `1` in JSON and as the text `1`
    in a form, and both are the text `'1'`."""
    body = _with_columncontrol({'list': {'0': 1}})
    for encoded in (body, as_pairs(body)):
        assert parse_request(encoded).columns[2].columnControl.list == ['1']


@pytest.mark.parametrize('mask', ['YYYY-MM', 'YYYY', 'MM-DD', 'YYYY-DD', 'yyyy-mm-dd', 'SENTINEL-MASK-YYYY-MM'])
@pytest.mark.parametrize('logic', ['equal', 'notEqual', 'greater', 'less', 'greaterOrEqual'])
def test_a_columncontrol_date_comparison_with_a_mask_coarser_than_a_day_is_refused_naming_the_mask(
    mask: str, logic: str
):
    """SPEC-P5.7: the library answers the date control by whole day (PRD-F21), so a comparison under a mask without
    each of `YYYY`, `MM` and `DD` (case-sensitive, as the client checks it) asks for what it does not answer: a month,
    a year, a day of any year. The refusal names ColumnControl and the mask and quotes neither the mask nor the value
    sent (PRD-E4; the marked `SENTINEL` ones show it, since a fix may well name `YYYY`, `MM` and `DD` itself). The same
    mask on the idle search the client sends on every request, and on `empty` and `notEmpty`, which read no date,
    still parses. Catches a coarse mask answered as a day (a filter that silently means something else), a part of
    the mask left unchecked (`YYYY-DD` lacks only `MM`), a refusal that quotes what was sent, and one that also refuses
    the idle search, which would refuse every request of such a table, or the two that ignore the mask."""
    body = _with_columncontrol({'search': {'value': 'SENTINEL-VALUE', 'logic': logic, 'type': 'date', 'mask': mask}})
    for encoded in (body, as_pairs(body)):
        with pytest.raises(MalformedRequestError) as refused:
            parse_request(encoded)
        message = str(refused.value)
        assert message.startswith('Invalid columns parameter: ')
        assert 'ColumnControl' in message
        assert 'mask' in message
        assert 'SENTINEL' not in message  # the marked mask and value; a real mask's `YYYY` may name the fix
        assert refused.value.parameter == 'columns'
    for kept_logic, value in (('equal', ''), ('empty', ''), ('empty', 'ann'), ('notEmpty', 'ann')):
        kept = _with_columncontrol({'search': {'value': value, 'logic': kept_logic, 'type': 'date', 'mask': mask}})
        for encoded in (kept, as_pairs(kept)):
            assert parse_request(encoded).columns[2].columnControl.search.logic == kept_logic
    with pytest.raises(
        MalformedRequestError
    ):  # the body as a server decodes it: no text in it is the code's own object
        parse_request(json.loads(json.dumps(body)))


@pytest.mark.parametrize(
    'search',
    [
        {'type': 'text', 'mask': 'YYYY'},
        {'type': 'color', 'mask': 'YYYY'},
        {'mask': 'YYYY'},
        {'type': 'date'},
    ],
    ids=['text', 'type-of-a-plug-in', 'no-type', 'date-without-a-mask'],
)
def test_a_columncontrol_mask_refuses_only_a_date_search_that_has_one(search: dict[str, str]):
    """SPEC-P5.7, PRD-P5: the mask is the date control's, so on any other control it is ignored, and a date search that
    sends none compares whole days, which the library answers. Catches the refusal of a coarse mask reaching searches
    the library can answer."""
    body = _with_columncontrol({'search': {'value': '2024-03-05', 'logic': 'equal', **search}})
    for encoded in (body, as_pairs(body)):
        control = parse_request(encoded).columns[2].columnControl.search
        assert (control.value, control.logic) == ('2024-03-05', 'equal')


GROUP_KEYS = {'criteria': [{'condition': 'null', 'origData': 'leak_column'}], 'logic': 'OR'}
CRITERION_KEYS = {
    'condition': '=',
    'data': 'leak_column',
    'origData': 'leak_column',
    'type': 'leak_type',
    'value': ['leak_value'],
}


@pytest.mark.parametrize('place', ['top level', 'nested group'])
@pytest.mark.parametrize('criterion_key', CRITERION_KEYS)
@pytest.mark.parametrize('group_key', GROUP_KEYS)
def test_a_searchbuilder_node_that_is_both_a_group_and_a_criterion_is_malformed(
    group_key: str, criterion_key: str, place: str
):
    """SPEC-P6.7: a node holding a group's key and a criterion's is read as one of them, and the other's keys,
    a condition among them, are silently dropped, so the user is answered for a filter they did not ask. The text names
    the two kinds of keys and holds nothing the client sent. A plain group and a plain criterion still parse: see
    `test_a_searchbuilder_tree_keeps_groups_and_criteria_apart`."""
    node = {group_key: GROUP_KEYS[group_key], criterion_key: CRITERION_KEYS[criterion_key]}
    tree = node if place == 'top level' else {'logic': 'AND', 'criteria': [node]}
    with pytest.raises(MalformedRequestError) as refused:
        parse_request({'columns': [{'data': 'leak_column'}], 'searchBuilder': tree})
    message = str(refused.value)
    assert 'group' in message
    assert 'criterion' in message
    assert 'Send a group or a criterion' in message  # the fix, not only the condition
    assert 'leak' not in message


def test_a_searchbuilder_group_logic_refusal_keeps_its_own_message():
    """SPEC-P6.6: `logic` is also ColumnControl's field, so a refusal text keyed on the field name alone would change
    this one."""
    with pytest.raises(MalformedRequestError) as refused:
        parse_request({'searchBuilder': {'logic': 'XOR', 'criteria': []}})
    assert str(refused.value) == 'Invalid searchBuilder parameter.'


ARRAY_REFUSAL = (
    "Invalid searchBuilder parameter: a SearchBuilder condition is on a column of SearchBuilder's array type, which the "
    "server does not answer. Set the column's searchBuilderType to the type the server declares for it, such as "
    'string, or remove the condition.'
)


def _array_tree(criterion: dict[str, Any], place: str) -> dict[str, Any]:
    nested = {'logic': 'OR', 'criteria': [criterion]}
    return {'logic': 'AND', 'criteria': [criterion] if place == 'top level' else [nested]}


@pytest.mark.parametrize('encoding', ['json', 'form'])
@pytest.mark.parametrize('place', ['top level', 'nested group'])
@pytest.mark.parametrize(
    ('condition', 'value'),
    [
        ('=', ['red']),
        ('!=', ['red']),
        ('contains', ['red']),
        ('without', ['red']),
        ('null', []),
        ('!null', []),
        ('between', ['a', 'b']),
        ('!between', ['a', 'b']),
    ],
)
def test_a_finished_searchbuilder_criterion_of_the_array_type_is_refused_with_the_fix(
    condition: str, value: list[str], place: str, encoding: str
):
    """SPEC-P5.10: the server answers none of SearchBuilder's array conditions. The text is fixed, so it holds neither
    the `red` nor the `colour` the client sent."""
    criterion = {'condition': condition, 'origData': 'colour', 'data': 'colour', 'type': 'array', 'value': value}
    body = {'columns': [{'data': 'colour'}], 'searchBuilder': _array_tree(criterion, place)}
    with pytest.raises(MalformedRequestError, match='searchBuilder') as refused:
        parse_request(json.loads(json.dumps(body)) if encoding == 'json' else as_pairs(body))
    assert str(refused.value) == ARRAY_REFUSAL


@pytest.mark.parametrize('column', [{}, {'origData': ''}], ids=['missing', 'empty'])
def test_an_array_criterion_with_no_column_yet_is_read_as_unfinished(column: dict[str, Any]):
    """SPEC-P5.10, PRD-F30: the refusal of the array type waits for a finished criterion. One whose column the user has
    not picked is read, and its `without`, which is no condition of the protocol, as no condition yet; refused, the
    table would answer 422 while the user is still building the condition."""
    criterion = {'condition': 'without', 'type': 'array', 'value': ['red'], **column}
    # Through JSON text, so that the words are read as a request's are, not as this module's own objects
    builder = parse_request(
        json.loads(json.dumps({'searchBuilder': _array_tree(criterion, 'top level')}))
    ).searchBuilder
    assert builder is not None
    [read] = builder.criteria
    assert isinstance(read, BuilderCriterion)
    assert (read.condition, read.value) == (None, ['red'])


@pytest.mark.parametrize('value', ['red', 5, None, {'a': 'red'}], ids=repr)
def test_an_array_criterion_whose_value_is_no_list_is_malformed_as_any_criterion_is(value: Any):
    """PRD-P6: the check for a finished array criterion runs before the fields are read, so it meets whatever was
    sent. A value taken for a list there would raise a `TypeError` out of
    `parse_request`, a 500 for a bad request."""
    criterion = {'condition': '=', 'origData': 'colour', 'type': 'array', 'value': value}
    with pytest.raises(MalformedRequestError) as refused:
        parse_request({'searchBuilder': _array_tree(criterion, 'top level')})
    assert str(refused.value) == 'Invalid searchBuilder parameter.'


def test_an_array_criterion_on_the_column_whose_data_is_the_number_0_is_refused_too():
    """SPEC-P20.3, SPEC-P5.10: an `origData` of the JSON number 0 names column `0` (array rows), as `"0"` does; read as
    no column, the finished criterion would pass for unfinished and be answered as a plain `=` instead of refused."""
    for named in (0, '0'):
        criterion = {'condition': '=', 'origData': named, 'type': 'array', 'value': ['red']}
        body = {'columns': [{'data': 0}], 'searchBuilder': _array_tree(criterion, 'top level')}
        with pytest.raises(MalformedRequestError, match='searchBuilder') as refused:
            parse_request(body)
        assert str(refused.value) == ARRAY_REFUSAL


def test_a_without_condition_on_a_string_column_is_refused_but_not_as_an_array():
    """SPEC-P5.10, SPEC-P6.4: `without` stays refused for any type; the array text is for the array type."""
    criterion = {'condition': 'without', 'origData': 'colour', 'type': 'string', 'value': ['red']}
    with pytest.raises(MalformedRequestError, match='searchBuilder') as refused:
        parse_request({'columns': [{'data': 'colour'}], 'searchBuilder': _array_tree(criterion, 'top level')})
    assert str(refused.value) != ARRAY_REFUSAL


def test_an_answer_holds_only_what_datatables_reads():
    """SPEC-R5.2, SPEC-E5.1: the keys a caller sends on, for an ordinary answer and for the failure an app reports
    itself."""
    answer = DTResponse.model_validate({'draw': 5, 'recordsTotal': 9, 'recordsFiltered': 2})
    assert answer.to_dict() == {'draw': 5, 'recordsTotal': 9, 'recordsFiltered': 2, 'data': []}
    assert DTResponse.query_failed(5).to_dict() == {
        'draw': 5,
        'recordsTotal': 0,
        'recordsFiltered': 0,
        'data': [],
        'error': 'The table query failed.',
        'errorCode': 'query_failed',
    }


def test_an_answer_with_option_lists_holds_them_under_searchpanes_options_with_the_empty_entry_value_null():
    """SPEC-R5.2: the lists are the one key added, holding only `options`; the empty entry keeps `value: null`
    (PRD-R8), which SearchPanes reads as the empty option. Leaving out every None, as for `error`, would drop it."""
    lists = PaneLists(
        options={
            'colour': [
                PaneOption(label='red', value='red', total=2, count=2),
                PaneOption(label='', value=None, total=1, count=1),
            ]
        }
    )
    answer = DTResponse(draw=5, recordsTotal=3, recordsFiltered=3, searchPanes=lists)
    assert answer.to_dict() == {
        'draw': 5,
        'recordsTotal': 3,
        'recordsFiltered': 3,
        'data': [],
        'searchPanes': {
            'options': {
                'colour': [
                    {'label': 'red', 'value': 'red', 'total': 2, 'count': 2},
                    {'label': '', 'value': None, 'total': 1, 'count': 1},
                ]
            }
        },
    }


#: An answer with a SearchPanes list whose empty entry has the value None
WITH_EMPTY_ENTRY = DTResponse(
    draw=5,
    recordsTotal=3,
    recordsFiltered=3,
    searchPanes=PaneLists(options={'colour': [PaneOption(label='', value=None, total=1, count=1)]}),
)


@pytest.mark.parametrize(
    'answer',
    [DTResponse(draw=5, recordsTotal=9, recordsFiltered=2), DTResponse.query_failed(5), WITH_EMPTY_ENTRY],
    ids=['success', 'error', 'empty pane entry'],
)
def test_every_dump_of_an_answer_leaves_out_what_to_dict_leaves_out_and_validates_back(answer: DTResponse):
    """SPEC-R5.4: `to_dict()`'s keys are pinned by SPEC-R5.2. It catches a dump that sends `error: null` and the other
    unset keys (what FastAPI sends for a route annotated `-> DTResponse`), one that drops a set `error`, and one that
    drops every None, which takes the empty entry's `value: null` (PRD-R8) and so fails to validate back.
    `model_dump()` keeps the rows' Python values, where `to_dict()` holds their JSON (PRD-R5), so it is compared by its
    keys."""
    assert answer.model_dump().keys() == answer.to_dict().keys()
    assert json.loads(answer.model_dump_json()) == answer.to_dict()
    assert DTResponse.model_validate(answer.model_dump()) == answer


def test_an_answer_of_the_apps_own_keeps_its_unset_fields():
    """PRD-R5: only the answer's own optional fields are left out when unset. A field an app adds in a subclass is the
    app's, and its `None` reaches the client as null."""

    class Answer(DTResponse):
        note: str | None = None

    assert Answer(draw=1).to_dict() == {'draw': 1, 'recordsTotal': 0, 'recordsFiltered': 0, 'data': [], 'note': None}


def test_to_dict_holds_the_json_model_dump_json_writes_and_data_keeps_the_rows_values():
    """PRD-R5, PRD-R1: a row of Python values JSON holds in another form (`PYTHON_ROW`: dates, a time, a duration, a
    Decimal, a UUID, an enum member, a set, NaN and infinity, an integer past 2**64, -0.0, a mapping with keys that are
    not text, binary values) is, in `to_dict()`, what `model_dump_json()` writes, so the standard library's strict
    encoder writes it too, as any framework's does, with no encoder of its own. It catches a `to_dict()` that hands
    Python values on, which Flask, Django and `json.dumps` write each in their own form or refuse (a date, a set, NaN
    as `NaN`, which is not JSON), and one that changes the rows' own values: `data` still holds what the rows hold."""
    answer = DTResponse(draw=1, recordsTotal=1, recordsFiltered=1, data=[PYTHON_ROW])
    written = answer.to_dict()
    assert written == json.loads(answer.model_dump_json())
    assert written['data'] == [JSON_ROW]
    assert answer.data == [PYTHON_ROW]


@pytest.mark.parametrize('value', [[], {'a': 'x'}, [{'a': 'x'}]], ids=['empty-list', 'object', 'object-in-a-list'])
def test_an_empty_list_or_an_object_under_a_single_value_key_is_refused_naming_the_parameter(value: Any):
    """PRD-P6, SPEC-P12.1: a form decoder may give a key no value as an empty list; dropping the key would drop the
    filter. An object there is JSON mixed with a form. The message names the parameter, never the end of the key,
    which is the client's text."""
    with pytest.raises(MalformedRequestError) as refused:
        parse_request({**dict(BRACKETED), 'search[secret]': value})
    assert (str(refused.value), refused.value.parameter) == ('Invalid search parameter.', 'search')


def test_a_searchpanes_pane_that_is_not_an_object_or_list_is_refused():
    with pytest.raises(MalformedRequestError) as refused:
        parse_request({'searchPanes': {'team': 0}})
    assert str(refused.value) == 'Invalid searchPanes parameter.'


@pytest.mark.parametrize(
    'pairs',
    [
        [('columns[0][data]', 'a'), ('columns[0][]', 'x')],
        [('columns[0][search][multi_values][]', 'a'), ('columns[0][search][multi_values][0]', 'x')],
    ],
    ids=['field', 'index'],
)
def test_an_append_beside_a_field_or_an_index_is_refused(pairs: list[tuple[str, str]]):
    """PRD-P6: two spellings of one list collide. Read as the appended values alone, the other value would be a filter
    dropped with no sign."""
    with pytest.raises(MalformedRequestError):
        parse_request(pairs)


def test_a_key_repeated_in_a_multi_dict_is_refused():
    """A duplicated key in a multi-dict is refused, as in any other flat form."""
    from starlette.datastructures import ImmutableMultiDict

    duplicated: ImmutableMultiDict[str, str] = ImmutableMultiDict([('draw', '1'), ('start', '0'), ('start', '5')])
    with pytest.raises(MalformedRequestError):
        parse_request(duplicated)


def test_an_empty_list_for_an_append_key_is_accepted():
    params = parse_request(
        {
            'searchBuilder[criteria][0][condition]': 'null',
            'searchBuilder[criteria][0][origData]': 'name',
            'searchBuilder[criteria][0][value][]': [],
        }
    )
    assert params.searchBuilder is not None
    criterion = params.searchBuilder.criteria[0]
    assert isinstance(criterion, BuilderCriterion)
    assert criterion.value == []


@pytest.mark.parametrize(
    'request_data',
    [
        {'search': {'value': 'x'}, 'search[regex]': 'true'},  # a nested object among flat keys
        [(b'search[value]', 'x')],  # a key that is not text
        {1: 'x'},  # an int key in the mapping
        {'sEcho': '1', 'iDisplayStart': '0', 'iDisplayLength': '10', 'sSearch': 'x'},  # the legacy 1.9 form
        {},
        [],
    ],
    ids=['nested-in-flat', 'bytes-key', 'int-key', 'legacy', 'empty-mapping', 'empty-pairs'],
)
def test_a_request_that_is_not_a_datatables_request_is_refused(request_data: Any):
    """SPEC-P6.3: a flat value that is a dict, or a key that is not text; SPEC-P19.1: an empty request and DataTables
    1.9's."""
    with pytest.raises(MalformedRequestError):
        parse_request(request_data)


def test_the_base_request_reads_alike_in_every_form():
    """SPEC-P1.1: as nested JSON, as a mapping of flat keys, as a multi-dict and as a list of pairs."""
    from starlette.datastructures import ImmutableMultiDict

    body: dict[str, Any] = {
        'draw': 1,
        'start': 0,
        'length': 10,
        'columns': [{'data': 'name', 'name': '', 'searchable': True, 'orderable': True, 'search': {'value': '', 'regex': False}}],
        'search': {'value': '', 'regex': False},
    }  # fmt: skip
    pairs = as_pairs(body)
    assert parse_request(dict(pairs)) == parse_request(ImmutableMultiDict(pairs)) == parse_request(pairs)
    assert parse_request(body) == parse_request(pairs)


def test_a_repeated_multi_values_key_adds_its_values():
    """SPEC-P1.2, SPEC-P7.2: a multi-dict and a pair list repeating `columns[0][search][multi_values][]` read both
    values, in order; `[]` in place of an index is refused."""
    from starlette.datastructures import ImmutableMultiDict

    pairs = [
        ('columns[0][data]', 'colour'),
        ('columns[0][search][multi_values][]', 'red'),
        ('columns[0][search][multi_values][]', 'blue'),
    ]
    assert parse_request(pairs).columns[0].search.multi_values == ['red', 'blue']
    assert parse_request(ImmutableMultiDict(pairs)).columns[0].search.multi_values == ['red', 'blue']
    with pytest.raises(MalformedRequestError):
        parse_request([('columns[0][data]', 'a'), ('columns[][data]', 'x')])


def test_the_four_spellings_of_a_nested_key_are_one_request():
    """SPEC-P2.1."""
    spellings = [
        'columns[0][search][value]',
        'columns[0].search.value',
        'columns.0.search.value',
        'columns[0].search[value]',
    ]
    parsed = [parse_request([('columns[0][data]', 'a'), (key, 'x')]) for key in spellings]
    assert parsed[0].columns[0].search.value == 'x'
    assert all(other == parsed[0] for other in parsed)
    # The keys of `searchPanes`, whose first segment is read by a rule of its own (PRD-P7), are dotted alike
    panes = [
        parse_request([(key, 'x')]) for key in ('searchPanes[team][0]', 'searchPanes.team[0]', 'searchPanes.team.0')
    ]
    assert [params.searchPanes for params in panes] == [{'team': ['x']}] * 3


@pytest.mark.parametrize('length', [1, 1000])
def test_a_length_from_one_to_the_limit_is_read(length: int):
    """SPEC-P13.1."""
    assert parse_request({'length': length}).length == length


@pytest.mark.parametrize('request_', [{'length': -1}, [('length', '-1')]], ids=['json', 'form'])
def test_all_rows_is_read_from_json_and_from_a_form(request_: Any):
    """SPEC-P13.7: DataTables sends -1 whenever paging is off and for an "All" menu entry; refused, such a table got
    no answer at all."""
    assert parse_request(request_).length == -1


@pytest.mark.parametrize(
    'sent',
    [{'draw': 1, 'max_length': 5000}, [('draw', '1'), ('max_length', '5000')]],
    ids=['json', 'form'],
)
def test_a_request_cannot_raise_its_own_ceiling(sent: Any):
    """SPEC-P13.10: `max_length` is the server's setting, so a client's key of that name is ignored, never read as the
    limit; a model field of that name would let a request for all rows ask for every row of the table."""
    as_pairs = isinstance(sent, list)
    assert parse_request(sent, max_length=10).max_length == 10
    longer = [*sent, ('length', '11')] if as_pairs else {**sent, 'length': 11}
    with pytest.raises(MalformedRequestError):
        parse_request(longer, max_length=10)


def test_two_requests_are_equal_only_when_read_with_the_same_maximum():
    """SPEC-P13.11: the same request read under another `max_length` answers all rows differently, so it is not
    equal; an app that compares or deduplicates requests sees the difference."""
    assert parse_request({'length': 10}, max_length=50) != parse_request({'length': 10})
    assert parse_request({'length': 10}, max_length=50) == parse_request({'length': 10}, max_length=50)


@pytest.mark.parametrize('length', [0, -2, 1001])
def test_a_length_outside_one_to_the_default_limit_is_refused(length: int):
    """SPEC-P13.1: without a `max_length`, the limit is 1000; 0 and -2 are no page length and no "All"."""
    with pytest.raises(MalformedRequestError) as refused:
        parse_request({'length': length})
    assert refused.value.parameter == 'length'


def test_a_length_over_the_limit_is_refused_with_the_limit():
    """SPEC-P13.1: the message tells the integrator the number its `lengthMenu` must stay within, the caller's own."""
    with pytest.raises(MalformedRequestError) as refused:
        parse_request({'length': 51}, max_length=50)
    assert (refused.value.parameter, str(refused.value)) == (
        'length',
        'Invalid length parameter: at most 50 rows per request.',
    )


@pytest.mark.parametrize(
    ('max_length', 'error'),
    [(0, ValueError), (-1, ValueError), (True, TypeError), (1.5, TypeError), ('1000', TypeError), (None, TypeError)],
)
def test_a_max_length_that_is_no_whole_number_of_at_least_one_raises_as_the_servers_mistake(
    max_length: Any, error: type[Exception], caplog: pytest.LogCaptureFixture
):
    """SPEC-P13.6: a bad setting is the server's to fix, so it is never answered as the client's refusal (0 would refuse
    every page, `True` every page over one row) and never logged as one."""
    with pytest.raises(error, match=r'^max_length must be a whole number of at least 1') as raised:
        parse_request({'length': 10}, max_length=max_length)
    assert not isinstance(raised.value, MalformedRequestError)
    assert not caplog.records


@pytest.mark.parametrize(
    'context',
    [None, {'max_length': 50}, {'max_length': 5000}, 'an app context'],
    ids=['none', 'app-key-lower', 'app-key-higher', 'not-a-dict'],
)
def test_a_dtparams_validated_without_parse_request_is_held_to_the_default_limit(context: object):
    """SPEC-P13.2: code that validates `DTParams` itself gets the ceiling too; without it a page could ask the database
    for 2^31-1 rows. An app's own validation context, whatever it holds, neither lowers nor lifts it."""
    assert DTParams.model_validate({'length': 1000}, context=context).length == 1000
    with pytest.raises(ValidationError) as refused:
        DTParams.model_validate({'length': 1001}, context=context)
    assert refused.value.errors()[0]['msg'] == 'Invalid length parameter: at most 1000 rows per request.'


def test_a_dtparams_read_over_the_default_limit_stays_valid_in_a_model_of_the_apps():
    """SPEC-P13.4: an app that lets `parse_request` read 5000 rows and puts the result in a model of its own, or
    validates it again, keeps it; only its dumped data, validated anew, is held to the default."""

    class Job(BaseModel):
        params: DTParams

    read = parse_request({'length': 5000}, max_length=10000)
    assert Job(params=read).params.length == 5000
    assert DTParams.model_validate(read).length == 5000
    with pytest.raises(ValidationError) as refused:
        DTParams.model_validate(read.model_dump())
    assert refused.value.errors()[0]['type'] == 'page_too_long'


def test_a_dtparams_an_app_constructs_unchecked_is_held_to_the_default_limit():
    """PRD-P13: an app that builds the parameters of a request of its own with `model_construct` skips every check, and
    `fetch` still reads the most rows it may answer (`max_length`) from them. Catches the default left to validation
    alone, which fails such a request for all rows with an `AttributeError`."""
    assert DTParams.model_construct(length=-1).max_length == 1000


@pytest.mark.parametrize('index', [1, -1])
def test_a_dtparams_validated_without_parse_request_refuses_an_order_outside_its_columns(index: int):
    """SPEC-O1.9: index 1 of one column raised IndexError in `fetch`, and -1 sorted by the last column without a
    word."""
    with pytest.raises(ValidationError, match="index of one of the request's columns"):
        DTParams.model_validate({'columns': [{'data': 'a'}], 'order': [{'column': index}]})


@pytest.mark.parametrize(
    ('body', 'parameter'),
    [
        ({'start': 'x', 'length': 'y'}, 'start'),
        ({'columns': [{'searchable': 'yes'}], 'order': [{'column': 5}]}, 'columns'),
        ({'columns': [{'searchable': 'yes'}], 'length': 5000}, 'columns'),
        ({'order': [{'column': 5}], 'length': 5000}, 'order'),
    ],
    ids=['first-field', 'field-before-order', 'field-before-length', 'order-before-length'],
)
def test_of_two_malformed_parameters_the_earlier_check_is_named(body: dict[str, Any], parameter: str):
    """SPEC-P12.3: a field's own refusal first (the first field's of two), then an order index outside the columns, then the page length."""
    with pytest.raises(MalformedRequestError) as refused:
        parse_request(body)
    assert refused.value.parameter == parameter


def test_a_response_holds_exactly_the_fields_datatables_and_the_error_use():
    """SPEC-R5.1: a field added to the model would reach every client; a field dropped would break one."""
    assert list(DTResponse.model_fields) == [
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
    ]


@pytest.mark.parametrize('name', ['error_code', 'records_total', 'metadata'])
def test_an_answer_refuses_an_argument_it_does_not_have(name: str) -> None:
    """SPEC-R5.3: a name the answer does not have (the code's name before 0.5.0, a snake_case habit) would otherwise be
    dropped, and the answer would go out without its code or with a total of 0. The constructor validates as
    `model_validate` does."""
    with pytest.raises(ValidationError, match=f'(?s){name}.*Extra inputs are not permitted'):
        DTResponse.model_validate({'draw': 1, 'error': 'x', name: 'query_failed'})


def datatables_column(index: int) -> dict[str, Any]:
    """A column as DataTables 3.1.8 sends it with ColumnControl's search and a one-entry list: 15 values with the
    object (the example's capture holds the list's form)."""
    return {
        'data': f'c{index}',
        'name': '',
        'searchable': True,
        'orderable': True,
        'search': {'value': '', 'regex': False},
        'columnControl': {'search': {'value': 'x', 'logic': 'contains', 'type': 'text'}, 'list': ['open']},
    }


@pytest.mark.parametrize('form', ['json', 'flat'])
def test_a_request_of_more_than_1024_columns_is_refused(form: str):
    """SPEC-P22.1: a column is the costliest part to read (its model holds about 2.5 KB), so the request is refused
    before any is built; under JSON nothing bounded the count, and 40,000 empty columns held 96 MB."""
    columns = [{'data': f'c{index}'} for index in range(1025)]
    body: Any = {'draw': 4, 'columns': columns}
    if form == 'flat':
        body = [('draw', '4'), *((f'columns[{index}][data]', f'c{index}') for index in range(1025))]
    with pytest.raises(MalformedRequestError) as refused:
        parse_request(body)
    assert (str(refused.value), refused.value.parameter, refused.value.draw) == (
        'Invalid columns parameter: the request holds more than 1024 columns. Send at most 1024.',
        'columns',
        4,
    )


def test_a_request_of_1024_columns_as_datatables_sends_them_ordered_by_each_is_read():
    """SPEC-P22.1, SPEC-P22.2: the largest table the bounds take, in the form DataTables sends with ColumnControl, with
    an order entry on every column: 18,435 values, within the 32,768 (16,384 refused it)."""
    body = {
        'draw': 1,
        'columns': [datatables_column(index) for index in range(1024)],
        'order': [{'column': index, 'dir': 'asc'} for index in range(1024)],
    }
    params = parse_request(body)
    assert (len(params.columns), len(params.order)) == (1024, 1024)


@pytest.mark.parametrize(
    ('values', 'read'),
    [(32_768, True), (32_769, False)],
    ids=['32768', '32769'],
)
def test_a_request_of_more_than_32768_values_is_refused(values: int, read: bool):
    """SPEC-P22.2: every object, list and value under a request parameter counts one. The body here holds `draw` (1),
    `columns` (3: the list, the column and its `data`), `searchPanes` and its one list (2) and the list's values. Each
    part reads to a model or a value, so without a bound memory grew about 600 times the size of a JSON body."""
    body = {'draw': 5, 'columns': [{'data': 'a'}], 'searchPanes': {'a': ['x'] * (values - 6)}}
    if read:
        parse_request(body)
        return
    with pytest.raises(MalformedRequestError) as refused:
        parse_request(body)
    assert (str(refused.value), refused.value.parameter, refused.value.draw) == (
        'The table request is too large: it holds more than 32768 values. Send fewer columns, order entries or '
        'filter values.',
        None,
        5,
    )


@pytest.mark.parametrize(('values', 'read'), [(32_763, True), (32_764, False)], ids=['32768', '32769'])
def test_a_value_left_to_count_when_the_count_is_at_the_bound_is_counted(values: int, read: bool):
    """SPEC-P22.2: `columns`, its two columns, the last one's list with its values, and the first one's `data`. The count
    takes the last part first, so it stands at exactly 32,768 with a column still to open; stopped there, a request of
    any size could hide behind the first 32,768 values."""
    body: dict[str, Any] = {'columns': [{'data': 'a'}, {'app': ['x'] * values}]}
    if read:
        assert len(parse_request(body).columns) == 2
        return
    with pytest.raises(MalformedRequestError, match='too large'):
        parse_request(body)


@pytest.mark.parametrize(('values', 'read'), [(32_764, True), (32_765, False)], ids=['32768', '32769'])
def test_what_a_list_that_brings_the_count_to_the_bound_holds_is_counted(values: int, read: bool):
    """SPEC-P22.2: `columns`, its column, that column's list and its values, the first of them a list of one value. The
    outer list brings the count to 32,767 or 32,768, with the inner value still to count."""
    body: dict[str, Any] = {'columns': [{'app': [['x'], *['x'] * (values - 1)]}]}
    if read:
        assert len(parse_request(body).columns) == 1
        return
    with pytest.raises(MalformedRequestError, match='too large'):
        parse_request(body)


def test_an_order_list_over_the_values_is_refused_before_its_entries_are_read():
    """SPEC-P22.2: 12,000 order entries name a column the request does not hold; each refused entry kept an exception,
    and the request was refused only after all were read. Now the count refuses it first, as too large."""
    body = {'draw': 6, 'columns': [{'data': 'a'}], 'order': [{'column': 9, 'dir': 'asc'}] * 12_000}
    with pytest.raises(MalformedRequestError, match='too large'):
        parse_request(body)


def test_keys_outside_the_request_parameters_are_not_counted():
    """SPEC-P22.2 with SPEC-P3.1: an app's own `ajax.data` key is ignored, whatever it holds."""
    params = parse_request({'draw': 7, 'columns': [{'data': 'a'}], 'appState': list(range(20_000))})
    assert params.draw == 7


def test_a_form_of_more_request_keys_than_values_is_refused_before_it_is_unflattened():
    """SPEC-P22.3: a flat request is counted by its keys under a request parameter before it is put together, each key
    being at least one value. 100,000 keys (2.3 MB) were first put together into a tree, which held 62 MB and took a
    third of a second or more, and only then refused. Counted in function calls, which no runner's speed changes:
    about 16 a key now, 198 before."""
    pairs = [('draw', '1'), *((f'columns[{index}][data]', 'c') for index in range(100_000))]
    with pytest.raises(MalformedRequestError, match='too large'):
        parse_request(pairs)
    assert cost(lambda: parse_request(pairs))[1] < 30 * len(pairs)


def test_a_form_of_many_keys_of_the_app_is_read():
    """SPEC-P22.3 with SPEC-P3.1: keys that are not under a request parameter are not counted, as they are not read."""
    assert parse_request([('draw', '1'), ('columns[0][data]', 'a'), *(('app', 'x') for _ in range(40_000))]).draw == 1


@pytest.mark.parametrize('shape', ['list', 'tuple'])
def test_a_tuple_of_columns_from_a_caller_in_the_process_is_bounded_as_a_list(shape: str):
    """SPEC-P22.1: Pydantic reads a tuple as a list, so a tuple of 1,025 columns passed the bound a list met."""
    columns = [{'data': f'c{index}'} for index in range(1025)]
    with pytest.raises(MalformedRequestError, match='more than 1024 columns'):
        parse_request({'draw': 1, 'columns': columns if shape == 'list' else tuple(columns)})


@pytest.mark.parametrize('form', ['json', 'pairs'])
def test_a_flat_request_is_counted_by_the_segments_of_its_keys(form: str):
    """SPEC-P22.3: each segment of a flat key becomes an object or a value when the keys are put together, so a key is
    counted as its segments. 16,000 keys of 31 segments (1.8 MB, under a JSON body too, where no form parser limits
    the fields) were counted as 16,000 values, put together into half a million objects (180 MB), and only then
    refused, for their 16,000 columns; counted by segments they are too large before anything is put together."""
    pairs = [('draw', '1'), *((f'columns[{index}]' + '[a]' * 30, 'x') for index in range(16_000))]
    body: Any = dict(pairs) if form == 'json' else pairs
    with pytest.raises(MalformedRequestError, match='too large'):
        parse_request(body)


def widest_form() -> list[tuple[str, str]]:
    """The form DataTables sends for 1,024 columns with ColumnControl's search and a list, ordered by each."""
    pairs: list[tuple[str, str]] = [('draw', '1')]
    for index in range(1024):
        column = datatables_column(index)
        pairs += [
            (f'columns[{index}][{key}]', json.dumps(column[key]).strip('"'))
            for key in ('data', 'name', 'searchable', 'orderable')
        ]
        pairs += [(f'columns[{index}][search][value]', ''), (f'columns[{index}][search][regex]', 'false')]
        pairs += [
            (f'columns[{index}][columnControl][search][{key}]', value)
            for key, value in (('value', 'x'), ('logic', 'contains'), ('type', 'text'))
        ]
        pairs += [(f'columns[{index}][columnControl][list][0]', 'open')]
    pairs += [
        (f'order[{index}][{key}]', value)
        for index in range(1024)
        for key, value in (('column', str(index)), ('dir', 'asc'))
    ]
    return pairs


def test_a_form_of_1024_columns_as_datatables_sends_it_is_read_as_its_json_is():
    """SPEC-P22.3: the keys of one column share their first segments (`columns`, the index), which are built once, so a
    key is counted by the segments it does not share with the key before it. Counted whole, the form of 1,024 columns
    with ColumnControl's search was refused while its JSON was read."""
    assert len(parse_request(widest_form()).columns) == 1024


def test_a_multi_dict_is_read_in_the_order_its_lists_have():
    """SPEC-P1.1, SPEC-P22.3: Flask's `request.values` iterates its keys in no order, while its `lists()` keeps the
    form's. Read key by key, the keys of a column are no longer together, so each counts whole and the widest form is
    refused as too large."""

    class Unordered:
        """A multi-dict that iterates by the end of its keys, and has them as sent in ``lists()``."""

        def __init__(self, pairs: list[tuple[str, str]]) -> None:
            self.fields = {key: [value] for key, value in pairs}

        def __iter__(self) -> Iterator[str]:
            return iter(sorted(self.fields, key=lambda key: key[::-1]))

        def getlist(self, key: str) -> list[str]:
            return self.fields[key]

        def lists(self) -> list[tuple[str, list[str]]]:
            return list(self.fields.items())

    sent: Any = Unordered(widest_form())
    assert parse_request(sent) == parse_request(widest_form())


#: Pairs of a flat request that count much and build little, so that only the count of its pairs (PRD-P22) decides: the
#: pair of each number, and what it counts after the one before it. Two keys in turn share only `search`; an unknown
#: field of the search is ignored (PRD-P4)
COUNTED_PAIRS: dict[str, tuple[Callable[[int], tuple[str, Any]], int]] = {
    'one key, an empty list': (lambda _: ('search[b][x][]', []), 1),
    'two keys, an empty list': (lambda number: (f'search[{"ab"[number % 2]}][x][]', []), 3),
    'two keys, a value': (lambda number: (f'search[{"ab"[number % 2]}][x][]', 'v'), 3),
    'two keys, two values': (lambda number: (f'search[{"ab"[number % 2]}][x][]', ['v', 'v']), 4),
}


@pytest.mark.parametrize('shape', COUNTED_PAIRS)
def test_a_flat_request_is_read_up_to_the_bound_counted_by_its_keys_and_values(shape: str):
    """SPEC-P22.3: a request that counts exactly 32,768 is read, and one more pair refused. A pair counts the segments
    of its key that the key before it does not share, at least one, and one for each value after its first; a key of
    the app's own counts nothing. Each request holds fewer values than it counts, so the count of the values read
    (SPEC-P22.2) refuses none. Counting less lets keys build more than the bound; counting more refuses a request that
    fits."""
    pair, counts = COUNTED_PAIRS[shape]
    filler = ('search[b][x][]', [])  # counts 4 as the first key, and 1 after itself
    turns, left = divmod(32_768 - 1 - 4, counts)
    pairs = [*[('app', 'x')] * 10, ('draw', '1'), filler, *map(pair, range(turns)), *[filler] * left]
    assert parse_request(pairs).draw == 1
    with pytest.raises(MalformedRequestError, match='too large'):
        parse_request([*pairs, pairs[-1]])


@pytest.mark.parametrize(
    ('longest', 'over'),
    [
        ('columns[0]' + '[a]' * 61 + '[]', 'columns[0]' + '[a]' * 62 + '[]'),
        ('columns[0][' + 'a' * 1012 + ']', 'columns[0][' + 'a' * 1013 + ']'),
    ],
    ids=['64-segments', '1024-characters'],
)
def test_a_flat_key_at_its_bounds_is_read_and_one_past_them_refused(longest: str, over: str):
    """SPEC-P22.4's other half: 64 segments and 1,024 characters are read, as PRD-P22 states, one more is not."""
    assert parse_request([('draw', '1'), (longest, 'x')]).draw == 1
    with pytest.raises(MalformedRequestError, match='Send at most'):
        parse_request([('draw', '1'), (over, 'x')])


def test_a_flat_key_deeper_than_any_datatables_sends_is_refused():
    """SPEC-P22.4: DataTables' deepest key is a SearchBuilder criterion's, about 20 segments at the 8 levels PRD-F38
    allows, and its longest about 130 characters; a key of 900 segments with 10,000 values (53 KB) walked its 900
    levels once per value and was read after 2 s, and one of 1,000,000 segments (2 MB) was split into 195 MB before
    its refusal. A key of more than 64 segments, or longer than 1,024 characters, is refused before it is split."""
    with pytest.raises(MalformedRequestError) as refused:
        parse_request({'draw': 1, 'columns[0]' + '[a]' * 63 + '[]': ['x'] * 10_000})
    assert str(refused.value) == 'Invalid columns parameter: a key holds more than 64 parts. Send at most 64.'
    tracemalloc.start()
    try:
        with pytest.raises(MalformedRequestError) as refused:
            parse_request({'draw': 1, 'columns' + '.a' * 1_000_000: 'x'})
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert str(refused.value) == 'Invalid columns parameter: a key is longer than 1024 characters. Send at most 1024.'
    assert peak < 10_000_000


@pytest.mark.parametrize('form', ['list', 'pairs'])
def test_the_values_of_a_flat_key_are_counted_and_put_together_at_once(form: str):
    """SPEC-P22.3: a flat key's values were not counted, and each walked the key's path again: 30,000 values under a
    key of 60 segments took about a second, and 300,000 repeated `key[]` pairs four. Now each value counts one, so
    32,769 are too large before anything is put together, and a key's path is walked once for all its values. Counted
    in function calls, which no runner's speed changes: about 7 a value as a list and 30 as pairs now, 191 and 279
    before."""
    key = 'columns[0]' + '[a]' * 58 + '[]'
    body: Any = {'draw': 1, key: ['x'] * 30_000}
    if form == 'pairs':
        body = [('draw', '1'), *((key, 'x') for _ in range(30_000))]
    assert parse_request(body).draw == 1  # an unknown field under a column is ignored (PRD-P4)
    assert cost(lambda: parse_request(body))[1] < 60 * 30_000
    with pytest.raises(MalformedRequestError, match='too large'):
        parse_request({'draw': 1, 'search[fixed][]': ['x'] * 32_769})


def test_a_key_repeated_in_other_spellings_with_empty_lists_still_counts_each_pair():
    """SPEC-P22.3: one path spelled in many ways (`[a]` and `.a` mixed), each with an empty list, shared its whole path
    with the key before it and held no value, so it counted nothing: 120,000 such keys (22 MB) were walked and read.
    Each pair counts at least one."""
    spellings = (
        'columns[0]' + ''.join('[a]' if bit == '1' else '.a' for bit in f'{number:016b}') + '[]'
        for number in range(40_000)
    )
    with pytest.raises(MalformedRequestError, match='too large'):
        parse_request({'draw': 1, **{key: [] for key in spellings}})


def test_a_starlette_multi_dict_is_read_in_one_pass():
    """SPEC-P1.1: a multi-dict is read through `multi_items()` where it has one. `getlist` per key scans every pair of
    a Starlette multi-dict, so 20,000 keys of an app's own cost 2.9 s. The pairs scanned are counted, not timed: one
    pass reads each pair once, a `getlist` per key 400 million times."""
    from starlette.datastructures import QueryParams

    class Scanned(QueryParams):
        """A Starlette multi-dict that counts the pairs each read of it walks."""

        pairs = 0

        def multi_items(self) -> list[tuple[str, str]]:
            items = super().multi_items()
            Scanned.pairs += len(items)
            return items

        def getlist(self, key: Any) -> list[str]:
            Scanned.pairs += len(super().multi_items())
            return super().getlist(key)

    sent = [('draw', '1'), ('columns[0][data]', 'a'), *((f'app{number}', 'x') for number in range(20_000))]
    assert parse_request(Scanned(sent)).draw == 1
    assert Scanned.pairs == len(sent)


#: Binary cells and their JSON: text where the bytes are UTF-8, as Pydantic writes them, else hex. The overlong form
#: of NUL (`C0 80`) and an encoded surrogate (`ED A0 80`) are not UTF-8; SQL Server's rowversion `...0741` is (seven
#: control characters and `A`), `...07D1` is not, so a column that holds both shows both
BINARY_CELLS = [
    (b'ok', 'ok'),
    ('café'.encode(), 'café'),
    (b'\x00\xff', '00ff'),
    (b'\xc0\x80', 'c080'),
    (b'\xed\xa0\x80', 'eda080'),
    (bytes.fromhex('0000000000000741'), '\x00' * 6 + '\x07A'),
    (bytes.fromhex('00000000000007d1'), '00000000000007d1'),
]


@pytest.mark.parametrize(('cell', 'written'), BINARY_CELLS)
def test_a_binary_cell_is_written_as_its_text_or_as_hex(cell: bytes, written: str):
    """SPEC-R1.2: a row's binary value that is not UTF-8 made every dump of the answer raise, a server error on the
    first such row. It is written as hex; one that is UTF-8 as its text, as before. A `bytearray` and a `memoryview`
    (psycopg's `bytea`) are binary too, also inside a list or a mapping, and `to_dict()` gives the same text."""
    for value in (cell, bytearray(cell), memoryview(cell)):
        answer = DTResponse(draw=1, data=[{'b': value, 'nested': {'in': [value]}}])
        assert json.loads(answer.model_dump_json())['data'] == [{'b': written, 'nested': {'in': [written]}}]
        assert answer.to_dict()['data'] == [{'b': written, 'nested': {'in': [written]}}]


def test_the_binary_rule_leaves_the_answers_schema_as_it_is():
    """SPEC-R1.2: the serializer of `data` has no return type, which Pydantic would document in place of the field's
    own, in the OpenAPI answer of a route annotated `-> DTResponse` too (decision 014)."""
    dumped = DTResponse.model_json_schema(mode='serialization')['properties']['data']
    assert dumped == DTResponse.model_json_schema(mode='validation')['properties']['data']


def test_a_page_with_a_binary_cell_writes_its_other_cells_once():
    """SPEC-R1.2: an answer written twice, once as it is and again with its binary cells as text, would find a
    one-shot iterator a row hook returned spent the second time and write it as `[]`."""
    answer = DTResponse(draw=1, data=[{'ids': iter([1, 2]), 'b': b'\xff'}])
    assert json.loads(answer.model_dump_json())['data'] == [{'ids': [1, 2], 'b': 'ff'}]


def test_a_dumps_include_and_exclude_reach_inside_the_rows():
    """SPEC-R1.2: the binary rule writes the rows through Pydantic, so `include` and `exclude` inside `data` (and so
    FastAPI's `response_model_include`) still apply; a serializer that returned the rows itself dropped them."""
    answer = DTResponse(draw=1, data=[{'a': 1, 'b': b'\xff'}, {'a': 2, 'b': b'ok'}])
    assert answer.model_dump(exclude={'data': {'__all__': {'b'}}})['data'] == [{'a': 1}, {'a': 2}]
    assert answer.model_dump(include={'data': {0: {'b'}}})['data'] == [{'b': 'ff'}]


def test_a_cell_no_json_can_hold_is_refused_naming_its_column_its_type_and_the_fix():
    """SPEC-R1.3, PRD-R5: a value Pydantic cannot write made the dump fail with "Unable to serialize unknown type", which
    names neither the column nor what to do; the message names the column, the innermost value's type (inside a
    mapping, a list and a tuple) and the fix, wherever on the page the value is. `to_dict()` fails with it too: handing
    the value on left the app's encoder to fail with its own bare error (FastAPI's is Pydantic's). The value is never
    compared: a NumPy array, which a driver can return, has no truth value when it is, as here."""

    class Stamp:  # noqa: PLW1641  # no array has a hash either
        """A value of an app's own type that Pydantic does not know, compared as a NumPy array is."""

        def __eq__(self, other: object) -> bool:
            raise ValueError('The truth value of an array with more than one element is ambiguous')

    answer = DTResponse(
        draw=1,
        data=[{'id': 1, 'stamp': None, 'note': 'a'}, {'id': 2, 'stamp': {'at': [(Stamp(),)]}, 'note': 'b'}],
    )
    for dump in (answer.model_dump_json, answer.to_dict):
        with pytest.raises(PydanticSerializationError) as refused:
            dump()
        assert (
            'The column "stamp" holds a test_a_cell_no_json_can_hold_is_refused_naming_its_column_its_type_and_the_'
            'fix.<locals>.Stamp, which no JSON can hold. Cast the column in SQL (or the field in the index or '
            'collection) to a type the database writes as text or a number, or shape the value with '
            'RowHooks(shape=...).'
        ) in str(refused.value)


@pytest.mark.parametrize('blob', [b'\x00\xff', b'abc\xe2\x82'], ids=['not-utf-8', 'cut-utf-8'])
@pytest.mark.parametrize('holder', [Wrapped, WrappedModel], ids=['dataclass', 'model'])
def test_a_dataclass_or_a_model_holding_bytes_not_utf_8_is_refused_naming_its_column(holder: Any, blob: bytes):
    """SPEC-R1.3: the library does not look into a dataclass or a model, so bytes inside one that are not UTF-8 (or a
    UTF-8 sequence cut short, which Pydantic words otherwise) fail the dump naming the column and the fix, not with a
    bare UnicodeDecodeError."""
    answer = DTResponse(draw=1, data=[{'blob': holder(blob=blob)}])
    with pytest.raises(
        PydanticSerializationError, match=r'The column "blob" holds a Wrapped.*RowHooks\(shape=\.\.\.\)'
    ):
        answer.model_dump_json()


class Pair(NamedTuple):
    """A named tuple a row hook may return, or psycopg for a composite type."""

    left: object
    right: object


def test_a_set_and_a_mapping_key_of_binary_values_are_written_as_text():
    """SPEC-R1.3: a set or frozenset (a pickled value, a row hook's), a named tuple and a mapping's key hold binary
    values too, written as their text or as hex like any other (SPEC-R1.2), each alone in its row, so no other cell
    makes the row be walked; a key whose value is None too, and each value of a large document (2,000 entries, which left
    unread would fail the whole page). Two members of a set that read alike once they are text are both written."""
    answer = DTResponse(
        draw=1,
        data=[
            {'flags': {b'\xff'}},
            {'flags': frozenset({b'\xff'})},
            {'by': {b'\xff': 1}},
            {'by': {b'\xff': None}},
            {'pair': Pair(b'\xff', 1)},
            {'by': dict.fromkeys(range(2000), b'\xff')},
            {'flags': {b'a', 'a'}},
        ],
    )
    assert json.loads(answer.model_dump_json())['data'] == [
        {'flags': ['ff']},
        {'flags': ['ff']},
        {'by': {'ff': 1}},
        {'by': {'ff': None}},
        {'pair': ['ff', 1]},
        {'by': {str(key): 'ff' for key in range(2000)}},
        {'flags': ['a', 'a']},
    ]


def test_a_list_and_a_tuple_of_binary_values_keep_their_kind_in_a_python_dump():
    """PRD-R1: `model_dump()` gives the rows' own values but for binary ones, so a list stays a list and a tuple a tuple
    once the bytes in it are text. Catches either turned into the other, which an app that compares or hashes the dumped
    values meets."""
    answer = DTResponse(draw=1, data=[{'listed': [b'a', 1], 'paired': (b'a', 1)}])
    assert answer.model_dump()['data'] == [{'listed': ['a', 1], 'paired': ('a', 1)}]


def test_a_cell_nested_two_hundred_mappings_deep_is_written_with_its_binary_value_as_text():
    """SPEC-R1.2: a JSON cell nests as deep as an app's data does; one 200 mappings deep, well within what Pydantic
    writes, is written, its binary value as hex. Catches a walk of the cell that spends so many frames on each level
    that it raises RecursionError, and the page a 500, before Pydantic's own limit."""
    cell: object = b'\xff'
    for _ in range(200):
        cell = {'k': cell}
    written = json.loads(DTResponse(draw=1, data=[{'doc': cell}]).model_dump_json())['data'][0]['doc']
    for _ in range(200):
        written = written['k']
    assert written == 'ff'


def test_a_mapping_whose_keys_would_read_alike_as_text_is_refused_not_merged():
    """SPEC-R1.3: a binary key and a text key that read alike once the binary one is hex (`{b'\\xff': 1, 'ff': 2}`)
    would merge into one entry and drop the other; the mapping is left as it is, so the dump fails naming the column."""
    answer = DTResponse(draw=1, data=[{'by': {b'\xff': 1, 'ff': 2}}])
    with pytest.raises(PydanticSerializationError, match='The column "by" holds a bytes, which no JSON can hold'):
        answer.model_dump_json()


def test_an_apps_own_decode_error_in_to_dict_is_its_own_not_a_value_with_no_json_form():
    """SPEC-R1.3: a computed field of the app's that decodes stored bytes that are not UTF-8 fails `to_dict()` with the
    app's own UnicodeDecodeError, which Pydantic hands the serializer as it is; it is the app's bug, not a value with
    no JSON form (the stored bytes are not written), so it is not answered with advice to cast the column."""

    class Labelled(BaseModel):
        raw: bytes = Field(exclude=True)

        @computed_field
        @property
        def label(self) -> str:
            return self.raw.decode()

    with pytest.raises(PydanticSerializationError, match='unexpected end of data') as raised:
        DTResponse(draw=1, data=[{'item': Labelled(raw=b'caf\xe9')}]).to_dict()
    assert 'which no JSON can hold' not in str(raised.value)


def test_a_failure_inside_a_serializer_of_the_apps_own_is_pydantics_unchanged():
    """SPEC-R1.3: only a value with no JSON form is named as one; a serializer of the app's own that fails is the app's
    bug, and its own message reaches the developer, not advice to cast the column."""

    class Reading(BaseModel):
        value: int = 1

        @field_serializer('value')
        def _broken(self, value: int) -> int:
            raise ValueError('the reading cannot be written')

    with pytest.raises(PydanticSerializationError, match='the reading cannot be written') as raised:
        DTResponse(draw=1, data=[{'reading': Reading()}]).model_dump_json()
    assert 'which no JSON can hold' not in str(raised.value)


@pytest.mark.parametrize(
    'body',
    [
        pytest.param(lambda bad: {'searchBuilder': deep_tree(60, bad)}, id='a deep tree'),
        pytest.param(lambda bad: {'columns': bad}, id='columns'),
        pytest.param(lambda bad: {'columns': [{'data': 'a'}], 'order': bad}, id='order'),
        pytest.param(lambda bad: {'search': {'multi_values': bad}}, id='a list of values'),
    ],
)
def test_a_request_of_many_mistakes_is_read_up_to_the_first(body: Callable[[list[Any]], dict[str, Any]]):
    """PRD-P22: Pydantic kept every mistake with its whole path, 3.7 GB for a tree of 68 KB, outside Python's memory,
    which `tracemalloc` does not see. So the mistakes are counted. Catches a list of the protocol read to its end."""
    with pytest.raises(MalformedRequestError):
        parse_request(body([1] * 1000))
    with pytest.raises(ValidationError) as refused:
        DTParams.model_validate(body([1] * 1000))
    assert refused.value.error_count() == 1


def deep_tree(levels: int, criteria: list[Any]) -> dict[str, Any]:
    """A SearchBuilder tree of ``levels`` groups, one in the other, the last holding ``criteria``."""
    tree: dict[str, Any] = {'criteria': criteria}
    for _ in range(levels):
        tree = {'criteria': [tree]}
    return tree


def test_an_error_of_an_answer_the_app_builds_holds_no_value_of_it():
    """PRD-E8: an app that builds a `DTResponse` itself and errs in it. Catches a row's value in the error, which its
    log keeps."""
    with pytest.raises(ValidationError) as refused:
        DTResponse.model_validate({'draw': 1, 'recordsTotal': 1, 'recordsFiltered': 1, 'data': ['kiwi']})
    assert 'kiwi' not in str(refused.value)
