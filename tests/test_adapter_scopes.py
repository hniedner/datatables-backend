"""Who sees what on an `AdapterTable`: the filter per user of `datatables_backend.adapters.scopes` (PRD-X8, PRD-X9).

The right answer to a scoped request is the reference evaluator's over the rows that user may see, picked here by plain
Python (`SCOPES`), so a scope is never compared with the code that applies it. The rows belong to two users and to
nobody, and their tenants are the ones a loose comparison confuses: another case, a blank at the end, a part of another
name, `''` and NULL. Every scope is answered on one total cache and one options cache, twice, so that a key that
leaves a scope out shows one user another's.
"""

import asyncio
from collections.abc import Callable
from collections.abc import Iterator
from collections.abc import Sequence
from datetime import UTC
from datetime import date
from datetime import datetime
from decimal import Decimal
from enum import IntEnum
from itertools import product
import sqlite3
from typing import Any
from typing import cast

from hypothesis import event
from hypothesis import given
from hypothesis import strategies as st
import pytest

from datatables_backend import Column
from datatables_backend import DTParams
from datatables_backend import DTResponse
from datatables_backend import OptionsCache
from datatables_backend import SchemaError
from datatables_backend import TotalCache
from datatables_backend import parse_request
from datatables_backend._adapters import AdapterTable
from datatables_backend._adapters import And
from datatables_backend._adapters import FilterNode
from datatables_backend._adapters import InList
from datatables_backend._adapters import Missing
from datatables_backend._adapters import Not
from datatables_backend._adapters import Or
from datatables_backend._adapters import Range
from datatables_backend._adapters import RangeEnd
from datatables_backend._adapters import RefusedValueError
from datatables_backend._adapters import SourceField
from datatables_backend._adapters import TextMatch
from datatables_backend._adapters._memory import MemoryAdapter
from datatables_backend._adapters.scopes import Scope
from datatables_backend._adapters.scopes import all_of
from datatables_backend._adapters.scopes import any_of
from datatables_backend._adapters.scopes import equals
from datatables_backend._adapters.scopes import everything
from datatables_backend._adapters.scopes import one_of
from datatables_backend.opensearch import IndexColumn

from .adapter_sqlite import AsyncSqliteAdapter
from .adapter_sqlite import SqliteAdapter
from .conftest import columncontrol_list
from .conftest import criterion
from .conftest import request
from .conftest import server_examples
from .reference_evaluator import Answer
from .reference_evaluator import Declared
from .reference_evaluator import Kind
from .reference_evaluator import evaluate
from .reference_evaluator import matched
from .reference_evaluator import option_list
from .test_adapters import COLUMNS
from .test_adapters import MODES
from .test_adapters import Handle
from .test_adapters import Recording
from .test_adapters import fetch
from .test_adapters import squashed
from .test_adapters import table_of
from .test_reference_adapters import INTEGERS
from .test_reference_adapters import READING
from .test_reference_adapters import TABLE
from .test_reference_adapters import Case
from .test_reference_adapters import Rows
from .test_reference_adapters import columns_of
from .test_reference_adapters import is_of_no_float
from .test_reference_properties import DECLARED
from .test_reference_properties import KINDS
from .test_reference_properties import answer_of
from .test_reference_properties import cases
from .test_reference_properties import request_of
from .test_reference_properties import tree_of

type Sees = Callable[[Any, Any], bool]

TENANTS = ['acme', 'zeta', 'ACME', 'acme ', 'acm', '', None]
OWNERS = [1, 2, 11, None]
LIMITED_BY = [Column('tenant'), Column('owner', type='number')]

#: Each scope an app writes, and whether a row of a tenant and an owner is among those its user may see
SCOPES: dict[str, tuple[Scope, Sees]] = {
    'my tenant': (equals('tenant', 'acme'), lambda tenant, _: tenant == 'acme'),
    'the other tenant': (equals('tenant', 'zeta'), lambda tenant, _: tenant == 'zeta'),
    'the tenant in capitals': (equals('tenant', 'ACME'), lambda tenant, _: tenant == 'ACME'),
    'the tenant with a blank': (equals('tenant', 'acme '), lambda tenant, _: tenant == 'acme '),
    'my own': (equals('owner', 1), lambda _, owner: owner == 1),
    'my tenants': (one_of('tenant', ['acme', 'acm']), lambda tenant, _: tenant in ('acme', 'acm')),
    'one tenant named like a list of two': (equals('tenant', "acme', 'acm"), lambda *_: False),
    'no tenant at all': (one_of('tenant', []), lambda *_: False),
    'mine in my tenant': (
        all_of(equals('tenant', 'acme'), equals('owner', 1)), lambda tenant, owner: tenant == 'acme' and owner == 1),
    'my tenant or mine': (
        any_of(equals('tenant', 'acme'), equals('owner', 1)), lambda tenant, owner: tenant == 'acme' or owner == 1),
    'an admin among my tenants': (
        all_of(everything(), one_of('tenant', ['acme'])), lambda tenant, _: tenant == 'acme'),
    'mine, or a tenant I have none of': (
        any_of(one_of('tenant', []), equals('owner', 1)), lambda _, owner: owner == 1),
    'nested': (
        any_of(all_of(equals('tenant', 'zeta'), equals('owner', 2)), all_of(equals('tenant', 'acme'), any_of())),
        lambda tenant, owner: tenant == 'zeta' and owner == 2),
    'no grant': (any_of(), lambda *_: False),
    'an admin': (everything(), lambda *_: True),
    'an admin or mine': (any_of(everything(), equals('owner', 1)), lambda *_: True),
}  # fmt: skip
#: The base filters a table is built with: none, one over the limits' fields and one over a column of the page
BASES: dict[str, tuple[Scope | None, Callable[[dict[str, Any]], bool]]] = {
    'no base filter': (None, lambda _: True),
    'a base filter on owners': (one_of('owner', [1, 2]), lambda row: row['owner'] in (1, 2)),
    'a base filter on a column': (equals('n', 7), lambda row: row['n'] == 7),
}

ADAPTER = SqliteAdapter('memory', TABLE, integers=INTEGERS)


@pytest.fixture(scope='module')
def stored() -> Iterator[Rows]:
    rows = Rows()
    yield rows
    rows.connection.close()


def visible(rows: list[dict[str, Any]], sees: Sees, base: Callable[[dict[str, Any]], bool]) -> list[dict[str, Any]]:
    return [row for row in rows if sees(row['tenant'], row['owner']) and base(row)]


def answers(table: AdapterTable[Any, Any], params: DTParams, rows: Rows, scope: Scope | None, mode: str) -> DTResponse:
    asked = {'scope': scope, 'cache_namespace': 'memory'}
    if mode == 'sync':
        return table.fetch_sync(params, rows.connection, **asked)
    return asyncio.run(table.fetch(params, rows.connection, **asked))


def tables(columns: Sequence[Column], mode: str, **options: Any) -> dict[str, AdapterTable[Any, Any]]:
    """A table for each of `BASES`, all on one total cache and one options cache."""
    adapter = ADAPTER if mode == 'sync' else AsyncSqliteAdapter(ADAPTER)
    caches = {'total_cache': TotalCache(60), 'options_cache': OptionsCache(60)}
    return {
        name: AdapterTable(
            adapter, columns, unique_key='id', limited_by=LIMITED_BY, base_filter=base, **caches, **options
        )
        for name, (base, _) in BASES.items()
    }


#: One row of every tenant for every owner, with the values a request filters by spread over them
OWNED: list[dict[str, Any]] = [
    {**dict.fromkeys(KINDS), 'id': key, 'tenant': tenant, 'owner': owner,
     's': ['red', 'Red', '', None, 'x'][key % 5], 'n': [7, -7, None][key % 3]}
    for key, (tenant, owner) in enumerate(product(TENANTS, OWNERS), 1)
]  # fmt: skip

#: Requests that would let another user's rows in where a scope is joined carelessly
ASKED: dict[str, dict[str, Any]] = {
    'every row': request_of({'data': 's'}, length=100),
    'the second page': request_of({'data': 's'}, start=1, length=2, order=[{'column': 0, 'dir': 'desc'}]),
    'all rows': request_of({'data': 's'}, length=-1),
    'a search': request_of({'data': 's'}, {'data': 'n'}, length=100, search={'value': 'red'}),
    # Without parentheses `tenant = ? AND a OR b` finds the rows of every tenant that match `b`
    'one of two conditions': request_of({'data': 's'}, length=100, searchBuilder={
        **tree_of(('s', '=', ['red']), ('n', '=', ['7'])), 'logic': 'OR'}),
    'a negation': request_of({'data': 's'}, length=100, searchBuilder=tree_of(('s', '!=', ['red']))),
    'no value': request_of({'data': 's'}, length=100, searchBuilder=tree_of(('s', 'null', []))),
}  # fmt: skip


@MODES
@pytest.mark.parametrize('body', ASKED.values(), ids=ASKED)
def test_a_user_sees_the_rows_of_the_scope_and_no_other(stored: Rows, body: dict[str, Any], mode: str):
    """PRD-X8, PRD-X7: for each scope and base filter the page and both counts are the evaluator's over the rows that
    user may see, the first time and again from the shared caches. Catches a tenant compared in any case, without its
    blanks or by a part of it, `''` and NULL taken for a value, an OR of the request that escapes the scope, a scope
    that replaces the base filter, and a total kept for one user and shown to another. Each limit changes the answer
    here, so a scope that is left out is seen."""
    params = parse_request(body, max_length=100)
    stored.load(OWNED)
    whole = evaluate(DECLARED, OWNED, page_of(params), READING)
    made = tables(columns_of(DECLARED), mode)
    for _ in range(2):
        for (called, table), (name, (scope, sees)) in product(made.items(), SCOPES.items()):
            seen = visible(OWNED, sees, BASES[called][1])
            expected = evaluate(DECLARED, seen, page_of(params), READING)
            assert (expected != whole) == (len(seen) < len(OWNED)), f'{name}, {called} proves nothing'
            assert answer_of(answers(table, params, stored, scope, mode)) == expected, f'{name}, {called}'


def page_of(params: DTParams) -> DTParams:
    """The request as the evaluator reads it, which knows no `length` -1: all rows are a page as long as they are."""
    return params.model_copy(update={'length': len(OWNED)}) if params.length == -1 else params


@st.composite
def owned_cases(draw: st.DrawFn) -> tuple[Case, str, str]:
    """A case of the reference property whose rows belong to somebody, a scope and a base filter."""
    rows, decl, body = draw(cases())
    owned = [{**row, 'tenant': draw(st.sampled_from(TENANTS)), 'owner': draw(st.sampled_from(OWNERS))} for row in rows]
    return (owned, decl, body), draw(st.sampled_from(sorted(SCOPES))), draw(st.sampled_from(sorted(BASES)))


@server_examples(200)
@given(owned_cases())
def test_any_request_is_answered_over_the_rows_of_its_scope(stored: Rows, drawn: tuple[Case, str, str]):
    """PRD-X8: the property of `tests/test_reference_adapters.py` with a scope and a base filter: the answer is the
    evaluator's over the rows left. Catches a filter of the request, in a combination no hand-written case lists, under
    which a row outside the scope is found."""
    (rows, decl, body), name, called = drawn
    (scope, sees), (base, holds) = SCOPES[name], BASES[called]
    params = parse_request(body)
    seen = visible(rows, sees, holds)
    expected = evaluate(decl, seen, params, READING)
    if isinstance(expected, Answer):
        same = expected == evaluate(decl, rows, params, READING)
        event('the scope changes nothing' if same else 'the scope changes the answer')
    table = AdapterTable(ADAPTER, columns_of(decl), unique_key='id', limited_by=LIMITED_BY, base_filter=base)
    stored.load(rows)
    answer = table.fetch_sync(params, stored.connection, scope=scope)
    assert is_of_no_float(answer) or answer_of(answer) == expected


# -- option lists and their counts ---

LISTS: dict[str, Kind] = {'s': 'string', 'n': 'number'}
LIST_COLUMNS = [
    Column('id', type='number'), Column('s', options=True), Column('n', type='number', options=True)]  # fmt: skip
LIST_DECLARED: tuple[Declared, ...] = (
    ('id', 'number', True, True), ('s', 'string', True, True), ('n', 'number', True, True))  # fmt: skip


@MODES
def test_the_lists_and_their_counts_hold_the_values_of_the_scope_alone(stored: Rows, mode: str):
    """PRD-X8, PRD-X7: every value a list shows, its total and its count under the request's filter are those of the
    rows that user may see, also from the shared options cache, and also ColumnControl's lists on a refused answer.
    Catches lists read without the scope, which show one tenant the values of another, and one user's list kept for
    all."""
    stored.load(OWNED)
    modes: dict[str, Any] = {'searchPanes_options': {'viewCount': True, 'viewTotal': True}}
    params = request('id', 's', 'n', search={'value': '7'}, **modes)
    refused = request('id', 's', 'n', searchPanes={'nope': ['x']}, **modes)
    made = tables(LIST_COLUMNS, mode, searchbuilder_options=True)
    shown: set[str] = set()
    for _ in range(2):
        for (called, table), (name, (scope, sees)) in product(made.items(), SCOPES.items()):
            seen = visible(OWNED, sees, BASES[called][1])
            lists = lists_over(seen, params)
            answer = answers(table, params, stored, scope, mode)
            panes = {} if answer.searchPanes is None else answer.searchPanes.options
            found = {key: [(one.value, one.total, one.count) for one in entries] for key, entries in panes.items()}
            assert found == lists, f'{name}, {called}'
            values = {
                key: ['' if value is None else value for value, _, _ in entries] for key, entries in lists.items()
            }
            assert controls(answer) == values, f'{name}, {called}'
            mistaken = answers(table, refused, stored, scope, mode)
            assert mistaken.errorCode == 'invalid_filter'
            assert controls(mistaken) == values, f'{name}, {called}, refused'
            shown.add(repr(lists))
    assert len(shown) > len(SCOPES), 'too many scopes list the same, so a shared list would not be seen'


def lists_over(rows: list[dict[str, Any]], params: DTParams) -> dict[str, list[tuple[str | None, int, int]]]:
    """PRD-R8 over ``rows``: each column's entries as value, total, and count among the rows ``params`` keeps."""
    kept = cast('Sequence[dict[str, Any]]', matched(LIST_DECLARED, rows, params, READING))
    lists: dict[str, list[tuple[str | None, int, int]]] = {}
    for name, kind in LISTS.items():
        counts = dict(option_list(kind, name, kept, READING))
        entries = option_list(kind, name, rows, READING)
        lists[name] = [(value, total, counts.get(value, 0)) for value, total in entries]
    return lists


def controls(answer: DTResponse) -> dict[str, list[str]]:
    return {key: [one.value for one in entries] for key, entries in (answer.columnControl or {}).items()}


# -- what a scope becomes ---

TENANT = SourceField(name='tenant', source='org', type='string')
OWNER = SourceField(name='owner', source='owner', type='number')
KEY = SourceField(name='id', source='id', type='number')
NOTHING = And(nodes=(Missing(field=KEY), Not(node=Missing(field=KEY))))
#: `tenant` reads another field than its name
LIMITS = [Column('tenant', field='org'), Column('owner', type='number')]


def holds(field: SourceField, *values: object) -> InList:
    return InList(field=field, values=values, fold=False)


NODES: dict[str, tuple[Scope, FilterNode | None]] = {
    'one value': (equals('tenant', 'acme'), holds(TENANT, 'acme')),
    'a list': (one_of('owner', (1, Decimal(2))), holds(OWNER, 1, Decimal(2))),
    'both': (all_of(equals('tenant', 'a'), equals('owner', 1)), And(nodes=(holds(TENANT, 'a'), holds(OWNER, 1)))),
    'either': (any_of(equals('tenant', 'a'), equals('owner', 1)), Or(nodes=(holds(TENANT, 'a'), holds(OWNER, 1)))),
    'an empty list': (one_of('tenant', []), NOTHING),
    'none of nothing': (any_of(), NOTHING),
    'everything': (everything(), None),
    'everything or one value': (any_of(equals('owner', 1), everything()), None),
}  # fmt: skip


@MODES
@pytest.mark.parametrize(('scope', 'node'), NODES.values(), ids=NODES)
async def test_a_scope_reaches_the_adapter_as_exact_lists(mode: str, scope: Scope, node: FilterNode | None):
    """PRD-X8, PRD-X3: a scope is lowered to lists that do not fold case, by the field the database reads; no row is a
    contradiction and never an empty list, which SQL refuses; every row is no clause. It limits the total, and joined
    with the base filter and the request's filter the page and its count. Catches a scope that an adapter could forget,
    as it would if it came beside the filter, and one that is a text search."""
    kept = Recording()
    table = table_of(kept, mode, limited_by=LIMITS, base_filter=equals('age', 7))
    await fetch(table, request('id', **criterion('name', 'starts', 'A')), mode, scope=scope)
    age = holds(SourceField(name='age', source='age', type='number'), 7)
    limits = squashed(age if node is None else And(nodes=(age, node)))
    search = TextMatch(field=SourceField(name='name', source='name', type='string'), value='A', where='start')
    whole = squashed(And(nodes=(age, search) if node is None else (age, node, search)))
    assert [squashed(given['clause']) for given in kept.called('page')] == [whole]
    assert {squashed(given['clause']) for given in kept.called('count')} == {whole, limits}


@MODES
async def test_a_scope_of_everything_adds_no_clause(mode: str):
    """PRD-X8, PRD-X9: with no base filter and no filter of the request, `everything()` hands the adapter no clause.
    Catches a condition that is always true, which costs a scan and which an adapter could get wrong."""
    kept = Recording()
    await fetch(table_of(kept, mode, limited_by=LIMITS), request('id'), mode, scope=everything())
    assert [given['clause'] for _, given in kept.calls] == [None, None]


TYPED: dict[str, tuple[Column, object, object]] = {
    'a text': (Column('owner'), 'Ann', 'ann'),
    'a number': (Column('owner', type='number'), 7, 8),
    'a decimal': (Column('owner', type='number'), Decimal('7.5'), 7),
    'a day': (Column('owner', type='date'), date(2024, 3, 5), date(2024, 3, 6)),
    'a boolean': (Column('owner', type='boolean'), False, True),
}


@pytest.mark.parametrize(('column', 'mine', 'other'), TYPED.values(), ids=TYPED)
def test_a_limit_may_be_a_field_of_any_type(stored: Rows, column: Column, mine: object, other: object):
    """PRD-X8: a scope on a text, a number, a day or a boolean finds the rows of that value alone. Catches a type whose
    values the table refuses, and `False` or a day taken for no value."""
    stored.load([{'id': 1, 'owner': mine}, {'id': 2, 'owner': other}, {'id': 3, 'owner': None}])
    adapter = SqliteAdapter('memory', TABLE)
    table = AdapterTable(adapter, [Column('id', type='number')], unique_key='id', limited_by=[column])
    assert table.fetch_sync(request('id'), stored.connection, scope=equals('owner', mine)).data == [{'id': 1}]


def test_a_day_of_a_scope_is_a_range_as_a_day_of_a_request_is():
    """PRD-X3, PRD-X8: a scope of days reaches the adapter as ranges of whole days. Catches a day handed over as one
    exact value: a database that stores a time with it holds no row of that value, and the user sees none of theirs."""
    since = Column('since', type='date')
    first, last = date(2024, 3, 5), date.max
    kept = Recording()
    table_of(kept, limited_by=[since]).fetch_sync(request('id'), Handle(), scope=one_of('since', [first, last]))
    field = SourceField(name='since', source='since', type='date')
    lower, upper = RangeEnd(value=first, included=True), RangeEnd(value=date(2024, 3, 6), included=False)
    assert kept.called('page')[0]['clause'] == Or(
        nodes=(
            Range(field=field, lower=lower, upper=upper),
            Range(field=field, lower=RangeEnd(value=last, included=True)),
        )
    )


@pytest.mark.parametrize('limit', [Column('id', field='org', type='number'), Column('id', type='string')])
def test_a_name_that_means_two_fields_is_refused_when_the_table_is_built(limit: Column):
    """PRD-X8: a limit and a column of one name must be one field of one type. Catches a base filter over that name that
    limits another field than its author reads in the columns."""
    with pytest.raises(SchemaError, match='"id"'):
        AdapterTable(ADAPTER, [Column('id', type='number')], unique_key='id', limited_by=[limit])


BAD_LIMITS: dict[str, list[Column]] = {
    'several values': [Column('tenant', many=True)],
    'of a search engine': [IndexColumn('tenant', text='text')],
    'one name twice': [Column('tenant', field='org'), Column('tenant', field='region')],
    'no such type': [Column('tenant', type=cast('Any', 'text'))],
    'a blank field': [Column('tenant', field=' ')],
}


@pytest.mark.parametrize('limits', BAD_LIMITS.values(), ids=BAD_LIMITS)
def test_a_limit_is_declared_as_strictly_as_a_column(limits: list[Column]):
    """PRD-X2, PRD-X8: what no column may be, no limit may. Catches a scope compared with a whole array, and of two limits
    of one name the last taken without a word, which shows one tenant another's rows."""
    with pytest.raises(SchemaError, match='tenant'):
        AdapterTable(ADAPTER, [Column('id', type='number')], unique_key='id', limited_by=limits)


class Level(IntEnum):
    ONE = 1


class Day(date):
    pass


class Amount(Decimal):
    pass


@pytest.mark.parametrize(
    ('column', 'given', 'plain'),
    [
        (Column('level', type='number'), Level.ONE, 1),
        (Column('level', type='number'), Amount('1.5'), Decimal('1.5')),
        (Column('since', type='date'), Day(2024, 3, 5), date(2024, 3, 5)),
    ],
)
def test_a_value_of_a_subclass_reaches_the_adapter_as_its_plain_type(column: Column, given: object, plain: object):
    """PRD-X8: a driver and a cache key are given the type they know. Catches an enum's member bound as an object."""
    kept = Recording()
    table_of(kept, limited_by=[column]).fetch_sync(request('id'), Handle(), scope=equals(column.name, given))
    clause = kept.called('page')[0]['clause']
    value = cast('Any', clause.lower).value if isinstance(clause, Range) else clause.values[0]
    assert (type(value), value) == (type(plain), plain)


def test_two_limits_of_one_name_never_share_a_total():
    """PRD-X7, PRD-X8: on one cache, two tables whose `tenant` is another field of the database each count their own
    rows under equal scopes. Catches a cache key made of the scope as the app wrote it, not of what is read."""
    cache, kept = TotalCache(60), Recording()
    params = request('id', search={'value': 'a'})
    for field in ('org', 'region', 'org'):
        table = table_of(kept, limited_by=[Column('tenant', field=field)], total_cache=cache)
        table.fetch_sync(params, Handle(), scope=equals('tenant', 'acme'), cache_namespace='x')
    # Two counts for each of the first two requests; the third takes its total from the first
    assert len(kept.called('count')) == 5


# -- the fields a scope names are the app's ---


def test_the_fields_of_a_limit_are_in_no_row_and_no_search(stored: Rows):
    """PRD-X8: a field of `limited_by` is in no row and a client that names it is refused; declared as a column too it is
    shown. Catches a page that tells a user the owner of each row, and a search box or a
    ColumnControl list by which a client reads or chooses another tenant."""
    stored.load(OWNED)
    names = [Column('id', type='number'), Column('s')]
    table = AdapterTable(ADAPTER, names, unique_key='id', limited_by=LIMITED_BY)
    mine = equals('tenant', 'acme')
    answer = table.fetch_sync(request('id', 'tenant'), stored.connection, scope=mine)
    assert {frozenset(row) for row in answer.data} == {frozenset({'id', 's'})}
    asked = [
        criterion('tenant', '=', 'zeta'),
        {'column_search': {'tenant': {'value': 'zeta'}}},
        {'flags': columncontrol_list('tenant', ['zeta'])},
        {'searchPanes': {'tenant': ['zeta']}},
        {'order': [{'column': 1, 'dir': 'asc'}]},
    ]
    for body in asked:
        refused = table.fetch_sync(request('id', 'tenant', **body), stored.connection, scope=mine)
        assert refused.errorCode == 'invalid_filter', body
    shown = AdapterTable(ADAPTER, [*names, Column('tenant')], unique_key='id', limited_by=LIMITED_BY)
    rows = shown.fetch_sync(request('id'), stored.connection, scope=mine).data
    assert {row['tenant'] for row in rows} == {'acme'}


def test_a_scope_passes_no_hook_and_folds_no_case_of_its_column():
    """PRD-X8, PRD-F31: a field that is a limit and a column with a `search_value` hook is compared with the scope's
    own value. Catches a scope built by the column's rules, which would encode the value twice."""
    kept = Recording()
    column = Column('tenant', field='org', search_value=lambda text: text[::-1])
    table = table_of(kept, columns=[Column('id', type='number'), column], limited_by=[column])
    table.fetch_sync(request('id'), Handle(), scope=equals('tenant', 'acme'))
    assert squashed(kept.called('page')[0]['clause']) == holds(TENANT, 'acme')


def test_a_base_filter_over_the_columns_asks_for_no_scope(stored: Rows):
    """PRD-X9: with `limited_by=()` a base filter over a column limits the rows and the total, and no scope is asked
    for. Catches a table that asks every app for a scope once it has a base filter."""
    stored.load(OWNED)
    table = AdapterTable(
        ADAPTER, columns_of(DECLARED), unique_key='id', limited_by=(), base_filter=equals('s', 'red')
    )  # fmt: skip
    answer = table.fetch_sync(request('id', length=100), stored.connection)
    assert [row['id'] for row in answer.data] == [row['id'] for row in OWNED if row['s'] == 'red']
    assert answer.recordsTotal == len(answer.data)


# -- the table's own check of each row, behind the adapter's filter ---

MINE, OTHER = 'Zyx-mine', 'Qwv-other'
FIRST_DAY, SECOND_DAY = date(2024, 3, 5), date(2024, 3, 6)
#: What the tables below may be limited by: names that are not the database's, and none a column of the page
GUARDED = [
    Column('team', field='tenant'), Column('holder', field='owner', type='number'),
    Column('share', field='m', type='number'), Column('since', field='d', type='date'),
    Column('shared', field='b', type='boolean')]  # fmt: skip
PAGE_COLUMNS = [Column('id', type='number'), Column('s')]


class Leaky(SqliteAdapter):
    """Counts under the filter, and reads the pages that start at `since` or later without it."""

    since = 0

    def page(self, handle: Any, clause: Any, *, start: int, **rest: Any) -> Any:  # pyright: ignore[reportIncompatibleMethodOverride]
        return super().page(handle, clause if start < self.since else None, start=start, **rest)


class LeakyLater(Leaky):
    since = 2


class ByKeyAlone(SqliteAdapter):
    """Reads the keys of a page under the filter, then the rows that have one of them."""

    def page(self, handle: Any, clause: Any, *, order: Any, fields: Any, **rest: Any) -> Any:  # pyright: ignore[reportIncompatibleMethodOverride]
        key = order[-1].field
        keys = [row[key.source] for row in super().page(handle, clause, order=order, fields=[key], **rest)]
        found = self.compile(InList(field=key, values=tuple(keys), fold=False))
        return super().page(handle, found, order=order, fields=fields, start=0, length=None)


def guarded(
    adapter: SqliteAdapter, mode: str, base: Scope | None = None, columns: Sequence[Column] = PAGE_COLUMNS
) -> AdapterTable[Any, Any]:
    given = adapter if mode == 'sync' else AsyncSqliteAdapter(adapter)
    return AdapterTable(given, columns, unique_key='id', limited_by=GUARDED, base_filter=base)


type Cells = dict[str, Any]
#: A scope, a base filter, a row inside both, what another row holds instead, and the limit's name the error says. Each
#: other value is one a loose comparison takes for the right one, or the limit is one that is easily left out
OUTSIDE: dict[str, tuple[Scope, Scope | None, Cells, Cells, str]] = {
    'another tenant': (equals('team', MINE), None, {'tenant': MINE}, {'tenant': OTHER}, 'team'),
    'another case': (equals('team', MINE), None, {'tenant': MINE}, {'tenant': MINE.upper()}, 'team'),
    'a blank at the end': (equals('team', MINE), None, {'tenant': MINE}, {'tenant': f'{MINE} '}, 'team'),
    'nobody': (equals('team', MINE), None, {'tenant': MINE}, {'tenant': None}, 'team'),
    'the number before, equal as a float': (
        equals('holder', 2**53 + 1), None, {'owner': 2**53 + 1}, {'owner': 2**53}, 'holder'),
    'a decimal beside one': (
        equals('share', Decimal('0.3')), None, {'m': Decimal('0.3')}, {'m': 0.30000000000000004}, 'share'),
    'the day after': (equals('since', FIRST_DAY), None, {'d': FIRST_DAY}, {'d': SECOND_DAY}, 'since'),
    'no day': (equals('since', FIRST_DAY), None, {'d': FIRST_DAY}, {'d': None}, 'since'),
    'true for false': (equals('shared', False), None, {'b': False}, {'b': True}, 'shared'),
    'no value for false': (equals('shared', False), None, {'b': False}, {'b': None}, 'shared'),
    'none of a list': (one_of('holder', [31415, 27182]), None, {'owner': 27182}, {'owner': 16180}, 'holder'),
    'the base filter alone': (everything(), equals('holder', 31415), {'owner': 31415}, {'owner': 16180}, 'holder'),
    'a base filter over a column': (everything(), equals('s', 'crimson'), {'s': 'crimson'}, {'s': 'Crimson'}, '"s"'),
    'the scope beside a base filter': (
        equals('team', MINE), equals('holder', 31415), {'tenant': MINE, 'owner': 31415}, {'tenant': OTHER}, 'team'),
    'the base filter beside a scope': (
        equals('team', MINE), equals('holder', 31415), {'tenant': MINE, 'owner': 31415}, {'owner': 16180}, 'holder'),
    'one of two that must both hold': (
        all_of(equals('team', MINE), equals('holder', 31415)), None,
        {'tenant': MINE, 'owner': 31415}, {'owner': 16180}, 'holder'),
    'neither of two': (
        any_of(equals('team', MINE), equals('team', 'Zyx-too')), None, {'tenant': MINE}, {'tenant': OTHER}, 'team'),
}  # fmt: skip


def texts_of(*rows: Cells) -> set[str]:
    """What no message may hold of ``rows``: each cell's text, a day's year for it, as a day has several spellings."""
    cells = [value for row in rows for value in row.values() if value is not None and not isinstance(value, bool)]
    return {str(value.year) if isinstance(value, date) else str(value).strip() for value in cells}


@MODES
@pytest.mark.parametrize('case', OUTSIDE.values(), ids=OUTSIDE)
async def test_a_row_outside_the_limits_raises_and_is_not_shown(
    stored: Rows, mode: str, case: tuple[Scope, Scope | None, Cells, Cells, str]
):
    """PRD-X8: an adapter that reads its page without the filter raises, with the limit's name and no value of a row or
    of the scope, though the limit is no column of the page; over the right adapter the same request shows the user's
    row, without the limit's field. Catches a foreign row shown because an adapter lost the filter, a check that
    compares in any case, as floats or by truth, one that knows the scope or the base filter alone, and one that reads a
    row by the limit's name and not by the database's."""
    scope, base, mine, instead, field = case
    stored.load([{'id': 1, 's': 'x', **mine}, {'id': 2, 's': 'x', **mine, **instead}])
    leaky = guarded(Leaky('memory', TABLE, integers=INTEGERS), mode, base)
    with pytest.raises(Exception, match='outside') as found:
        await fetch(leaky, request('id', 's'), mode, stored.connection, scope=scope)
    message = str(found.value)
    assert field in message
    assert [text for text in texts_of(mine, instead) if text in message] == []
    right = await fetch(guarded(ADAPTER, mode, base), request('id', 's'), mode, stored.connection, scope=scope)
    assert right.data == [{'id': 1, 's': mine.get('s', 'x')}]


@MODES
async def test_a_row_shown_to_a_user_without_any_right_raises(stored: Rows, mode: str):
    """PRD-X8: under `any_of()`, which no row is inside, each row an adapter shows raises. Catches a check that has no
    field to look at and so lets every row through."""
    stored.load([{'id': 1, 'tenant': MINE}])
    leaky = guarded(Leaky('memory', TABLE), mode)
    with pytest.raises(Exception, match='outside'):
        await fetch(leaky, request('id'), mode, stored.connection, scope=any_of())


@MODES
@pytest.mark.parametrize('length', [2, -1], ids=['a page', 'all rows'])
async def test_every_page_is_checked_and_not_the_first_alone(stored: Rows, mode: str, length: int):
    """PRD-X8: an adapter that is right on the first page and loses the filter after it answers the first and raises on
    the second, read as a page and as all that is left. Catches a check that is made once for a table, or for one of the
    two ways rows are read."""
    stored.load(
        [{'id': 1, 'tenant': MINE}, {'id': 2, 'tenant': MINE}, {'id': 3, 'tenant': OTHER}, {'id': 4, 'tenant': MINE}]
    )
    table, mine = guarded(LeakyLater('memory', TABLE), mode), equals('team', MINE)
    first = await fetch(table, request('id', length=2), mode, stored.connection, scope=mine)
    assert [row['id'] for row in first.data] == [1, 2]
    second = parse_request(request_of({'data': 'id'}, start=2, length=length), max_length=100)
    with pytest.raises(Exception, match='outside'):
        await fetch(table, second, mode, stored.connection, scope=mine)


def test_a_key_that_two_tenants_share_shows_no_row_of_the_other():
    """PRD-X8, PRD-X4: an adapter that reads the keys under the filter and then the rows by key alone raises where the
    `unique_key` is not unique. Catches the one mistake the contract tests cannot find, as their table's key is."""
    connection = sqlite3.connect(':memory:')
    connection.execute('CREATE TABLE things (id INTEGER, tenant TEXT)')
    connection.executemany('INSERT INTO things VALUES (?, ?)', [(1, MINE), (1, OTHER)])
    columns, limits = [Column('id', type='number')], [Column('tenant')]
    table = AdapterTable(ByKeyAlone('memory', 'things'), columns, unique_key='id', limited_by=limits)
    with pytest.raises(Exception, match='outside'):
        table.fetch_sync(request('id'), connection, scope=equals('tenant', MINE))
    connection.close()


#: A scope, a base filter, rows, and the ids inside: what a check that is too strict takes for a row outside
INSIDE: dict[str, tuple[Scope, Scope | None, list[Cells], list[int]]] = {
    'a float is its shortest decimal': (equals('share', Decimal('0.1')), None, [{'m': 0.1}, {'m': 0.2}], [1]),
    'a zero at the end': (equals('share', Decimal('7.50')), None, [{'m': 7.5}, {'m': 7}], [1]),
    'a whole number as a decimal': (equals('holder', Decimal(7)), None, [{'owner': 7}, {'owner': 8}], [1]),
    'a number past the whole floats': (equals('holder', 2**53 + 1), None, [{'owner': 2**53 + 1}], [1]),
    'a float past the whole floats': (equals('share', Decimal('1e22')), None, [{'m': 1e22}], [1]),
    'zero and a negative number': (one_of('holder', [0, -7]), None, [{'owner': 0}, {'owner': -7}, {'owner': 7}], [1, 2]),
    'days': (
        one_of('since', [FIRST_DAY, date.max]), None, [{'d': FIRST_DAY}, {'d': SECOND_DAY}, {'d': date.max}], [1, 3]),
    'false': (equals('shared', False), None, [{'b': False}, {'b': True}, {}], [1]),
    'no value in the field that does not decide': (
        any_of(equals('since', FIRST_DAY), equals('team', MINE), equals('share', 7), equals('holder', 1)), None,
        [{'d': FIRST_DAY}, {'tenant': MINE}, {'m': 7}, {'owner': 1}, {}], [1, 2, 3, 4]),
    'a base filter and a scope': (
        equals('team', MINE), one_of('holder', [1, 2]),
        [{'tenant': MINE, 'owner': 1}, {'tenant': OTHER, 'owner': 1}, {'tenant': MINE, 'owner': 3}], [1]),
    'a base filter over a column': (
        equals('team', MINE), equals('s', 'red'), [{'tenant': MINE, 's': 'red'}, {'tenant': MINE, 's': 'Red'}], [1]),
    'everything': (everything(), None, [{'tenant': MINE}, {'tenant': OTHER}, {}], [1, 2, 3]),
    'everything under a base filter': (
        everything(), equals('holder', 1), [{'tenant': MINE, 'owner': 1}, {'owner': 1}, {'owner': 2}], [1, 2]),
}  # fmt: skip


@MODES
@pytest.mark.parametrize('case', INSIDE.values(), ids=INSIDE)
async def test_no_row_of_a_right_adapter_raises(
    stored: Rows, mode: str, case: tuple[Scope, Scope | None, list[Cells], list[int]]
):
    """PRD-X8: over the right adapter each row inside the limits is shown, whatever number type the driver gives and
    whatever field has no value, also where a limit is a column too. Catches a check that compares a float with a
    decimal by its binary value, fails on a missing value, or takes `everything()` for a limit."""
    scope, base, rows, ids = case
    stored.load([{'id': at, **row} for at, row in enumerate(rows, 1)])
    for columns in (PAGE_COLUMNS, [*PAGE_COLUMNS, GUARDED[0], GUARDED[2]]):
        answer = await fetch(
            guarded(ADAPTER, mode, base, columns), request('id', 's'), mode, stored.connection, scope=scope
        )
        assert [row['id'] for row in answer.data] == ids
        assert {frozenset(row) for row in answer.data} == {frozenset(column.name for column in columns)}


@pytest.mark.parametrize('held', [7, 7.0, Decimal(7), Decimal('7.00')], ids=repr)
@pytest.mark.parametrize('asked', [7, Decimal(7), Decimal('7.0')], ids=repr)
def test_a_number_is_inside_whatever_type_a_driver_gives_it(held: Any, asked: Any):
    """PRD-X8, PRD-X4: a row whose number the driver reads as a whole number, a float or a decimal is inside a scope of
    that number in either type. Catches a check that compares the types or the texts."""
    table = AdapterTable(MemoryAdapter(), PAGE_COLUMNS, unique_key='id', limited_by=[Column('holder', type='number')])
    rows = [{'id': 1, 's': 'x', 'holder': held}]
    assert table.fetch_sync(request('id'), rows, scope=equals('holder', asked)).data == [{'id': 1, 's': 'x'}]


READ: dict[str, tuple[Scope, Scope | None, set[str]]] = {
    'a scope': (equals('tenant', 'acme'), None, {'org'}),
    'a base filter': (everything(), equals('owner', 1), {'owner'}),
    'both, one a column': (equals('tenant', 'acme'), all_of(equals('age', 7), equals('owner', 1)), {'org', 'owner'}),
    'everything': (everything(), None, set()),
}


@MODES
@pytest.mark.parametrize(('scope', 'base', 'more'), READ.values(), ids=READ)
async def test_a_page_reads_the_fields_of_its_limits_once(mode: str, scope: Scope, base: Scope | None, more: set[str]):
    """PRD-X8: beside the columns a page is asked for each field the base filter and the scope name, once, and for no
    other limit. Catches a check without the field it needs, a field asked for twice, which some databases refuse, and
    every declared limit read with every page."""
    kept = Recording()
    await fetch(table_of(kept, mode, limited_by=LIMITS, base_filter=base), request('id'), mode, scope=scope)
    read = [field.source for field in kept.called('page')[0]['fields']]
    assert sorted(read) == sorted({*(column.source for column in COLUMNS), *more})


# -- the numbers of a scope on the example adapter ---


def test_a_whole_decimal_finds_its_own_rows(stored: Rows):
    """PRD-X8, PRD-X6: a scope of 2^53 + 1 as a `Decimal`, as a driver gives a user's number, finds the rows of that
    owner alone, on a field of whole numbers and on one of any. Catches it bound as a float, which is the number before
    it: one user is shown another's rows."""
    owner = 2**53 + 1
    stored.load([{'id': 1, 'owner': owner, 'm': owner}, {'id': 2, 'owner': owner - 1, 'm': owner - 1}])
    for limit in ('holder', 'share'):
        found = guarded(ADAPTER, 'sync').fetch_sync(
            request('id'), stored.connection, scope=equals(limit, Decimal(owner))
        )
        assert ([row['id'] for row in found.data], found.recordsTotal) == ([1], 1), limit


@pytest.mark.parametrize('number', [Decimal('0.1234567890123456789'), Decimal(2**64 + 1), 2**64 + 1], ids=str)
def test_a_number_a_float_does_not_hold_is_refused(stored: Rows, number: Any):
    """PRD-X6: a number SQLite can take as a float alone, and that no float is, raises in a scope, with the field's name
    and no value, and nothing is sent. Catches it rounded to the number of another row."""
    stored.load([])
    with pytest.raises(RefusedValueError) as found:
        guarded(ADAPTER, 'sync').fetch_sync(request('id'), stored.connection, scope=equals('share', number))
    assert 'share' in str(found.value)
    assert str(number) not in str(found.value)
    assert stored.sent == []


# -- the mistakes of an app ---

CALLED: dict[str, tuple[Callable[..., Scope], tuple[Any, ...], type[Exception]]] = {
    'a text as the list': (one_of, ('tenant', 'acme'), TypeError),
    'bytes as the list': (one_of, ('tenant', b'acme'), TypeError),
    'a mapping as the list': (one_of, ('tenant', {'acme': 1}), TypeError),
    'None as the list': (one_of, ('tenant', None), TypeError),
    'a number as the list': (one_of, ('owner', 1), TypeError),
    'all of None': (all_of, (None,), TypeError),
    'all of a list of scopes': (all_of, ([everything()],), TypeError),
    'any of one scope and a text': (any_of, (everything(), 'tenant'), TypeError),
    'all of nothing': (all_of, (), ValueError),
}


@pytest.mark.parametrize(('make', 'given', 'raised'), CALLED.values(), ids=CALLED)
def test_a_scope_that_says_nothing_clear_is_never_made(
    make: Callable[..., Scope], given: tuple[Any, ...], raised: type[Exception]
):
    """PRD-X8: the call itself raises, where the app made the mistake. Catches a text read as the list of its letters,
    which shows the tenants `a`, `c`, `m` and `e`, and `all_of()` of an empty list, which would limit nothing."""
    with pytest.raises(raised) as found:
        make(*given)
    assert 'acme' not in str(found.value)


class Mine(Scope):
    """A scope an app made itself."""


@pytest.mark.parametrize('own', [Scope(), Mine()], ids=['the class to annotate with', 'a class of the app'])
def test_a_scope_no_function_made_is_refused(own: Scope):
    """PRD-X8, PRD-X9: only what the functions return is a scope, as a scope, inside one and as a base filter. Catches an
    object that names no limit taken for "every row"."""
    table = AdapterTable(ADAPTER, [Column('id', type='number')], unique_key='id', limited_by=LIMITED_BY)
    with pytest.raises(TypeError):
        table.fetch_sync(request('id'), cast('Any', Handle()), scope=own)
    with pytest.raises(TypeError):
        all_of(own)
    with pytest.raises(TypeError):
        AdapterTable(ADAPTER, [Column('id', type='number')], unique_key='id', limited_by=(), base_filter=own)


def test_limits_from_a_generator_are_limits(stored: Rows):
    """PRD-X9: `limited_by` may be any iterable. Catches one read twice, whose second reading is empty: a table without a
    limit, which asks for no scope and shows every row."""
    limits: Any = (column for column in LIMITED_BY)
    table = AdapterTable(ADAPTER, [Column('id', type='number')], unique_key='id', limited_by=limits)
    with pytest.raises(TypeError, match='needs a scope'):
        table.fetch_sync(request('id'), stored.connection)


class Token(str):
    """A text that does not print itself, as a wrapper of secrets."""

    __slots__: tuple[str, ...] = ()

    def __repr__(self) -> str:
        return 'Token(***)'

    __str__ = __repr__


def test_two_values_that_print_alike_share_no_total_and_reach_the_adapter_plain():
    """PRD-X7, PRD-X8: a value is read as its plain type. Catches a cache key made of what the value prints, by which one
    tenant is told the other's total, and an adapter handed a text that prints as another."""
    kept, params = Recording(), request('id', search={'value': 'a'})
    table = table_of(kept, limited_by=[Column('tenant')], total_cache=TotalCache(60))
    for name in ('acme', 'zeta'):
        table.fetch_sync(params, Handle(), scope=equals('tenant', Token(name)), cache_namespace='x')
    assert len(kept.called('count')) == 4
    assert "'zeta'" in repr(kept.called('page')[-1]['clause'])


UNSAID = 'Zyx-secret'  # a value no message may hold
#: A scope whose field or value is wrong: made without an error, since only a table knows the types; the field its
#: message names
WRONG: dict[str, tuple[Scope, type[Exception], str]] = {
    'a field nobody declared': (equals('team', UNSAID), SchemaError, 'team'),
    'a field nobody declared, inside': (
        any_of(equals('owner', 1), all_of(equals('team', UNSAID))), SchemaError, 'team'),
    'a field nobody declared, with no value': (one_of('team', []), SchemaError, 'team'),
    'None': (equals('tenant', None), TypeError, 'tenant'),
    'a list as the value': (equals('tenant', [UNSAID]), TypeError, 'tenant'),
    'a number for a text': (equals('tenant', 31415), TypeError, 'tenant'),
    'a text for a number': (equals('owner', UNSAID), TypeError, 'owner'),
    'True for a number': (equals('owner', True), TypeError, 'owner'),
    'a number for a boolean': (equals('open', 1), TypeError, 'open'),
    'a time for a day': (equals('since', datetime(2024, 3, 5, tzinfo=UTC)), TypeError, 'since'),
    'a text for a day': (equals('since', '2024-03-05'), TypeError, 'since'),
    'an empty text': (equals('tenant', ''), ValueError, 'tenant'),
    'an empty text in a list': (one_of('tenant', [UNSAID, '']), ValueError, 'tenant'),
    'None in a list': (one_of('tenant', [UNSAID, None]), TypeError, 'tenant'),
    'no number': (equals('owner', Decimal('NaN')), ValueError, 'owner'),
    'an infinite number': (equals('owner', Decimal('-Infinity')), ValueError, 'owner'),
}  # fmt: skip
ALL_LIMITS = [*LIMITS, Column('since', type='date'), Column('open', type='boolean')]


def says(error: BaseException, field: str) -> bool:
    """Whether the message names the field and holds no value."""
    return field in str(error) and not any(value in str(error) for value in (UNSAID, '31415', '2024'))


@MODES
@pytest.mark.parametrize(('scope', 'raised', 'field'), WRONG.values(), ids=WRONG)
async def test_a_scope_of_a_wrong_field_or_value_raises_before_anything_is_sent(
    mode: str, scope: Scope, raised: type[Exception], field: str
):
    """PRD-X8, PRD-E4: the request raises, naming the field and never the value, and the adapter is not asked. Catches
    a value a database compares loosely (`True` is 1, `''` is the rows of nobody), a missing one that finds the rows
    without an owner, and a field that is passed over, which limits nothing."""
    kept = Recording()
    with pytest.raises(raised) as found:
        await fetch(table_of(kept, mode, limited_by=ALL_LIMITS), request('id'), mode, scope=scope)
    assert says(found.value, field), found.value
    assert kept.calls == []


@pytest.mark.parametrize(('base', 'raised', 'field'), WRONG.values(), ids=WRONG)
def test_a_wrong_base_filter_raises_when_the_table_is_built(base: Scope, raised: type[Exception], field: str):
    """PRD-X8: a base filter is checked as a scope is, when the table is built. Catches a mistake that waits for the
    first request."""
    with pytest.raises(raised) as found:
        table_of(Recording(), limited_by=ALL_LIMITS, base_filter=base)
    assert says(found.value, field), found.value


def test_a_scope_names_the_limits_alone_and_a_base_filter_the_columns_too():
    """PRD-X8: a column of the page that is no limit raises `SchemaError` in a scope, and a base filter takes it.
    Catches a scope on a field nobody declared to be the app's."""
    kept = Recording()
    table = table_of(kept, limited_by=LIMITS, base_filter=all_of(equals('name', 'Ann'), equals('tenant', 'acme')))
    with pytest.raises(SchemaError, match='name'):
        table.fetch_sync(request('id'), Handle(), scope=equals('name', 'Ann'))
    assert kept.calls == []


#: What an app passes where it has no scope, or has made one with something else than the functions
NO_SCOPE: dict[str, Any] = {
    'None': None,
    'False': False,
    'an empty text': '',
    'an empty mapping': {},
    'a query': "tenant = 'acme'",
    'a mapping': {'tenant': 'acme'},
    'a list of scopes': [equals('tenant', 'acme')],
    'a function not called': everything,
    'a node of the filter': holds(TENANT, 'acme'),
}


@MODES
@pytest.mark.parametrize('scope', NO_SCOPE.values(), ids=NO_SCOPE)
async def test_a_table_with_limits_takes_a_scope_with_every_request(mode: str, scope: Any):
    """PRD-X9, PRD-X8: with `limited_by`, no scope and anything that is no `Scope` raise `TypeError` before anything is
    sent, also beside a mistake of the user's. Catches a forgotten scope, which shows every row and which nothing on
    the page tells, and a falsy one read as "no limit"."""
    kept = Recording()
    table = table_of(kept, mode, limited_by=LIMITS, base_filter=equals('tenant', 'acme'))
    for params in (request('id'), request('id', searchPanes={'nope': ['x']})):
        with pytest.raises(TypeError, match='scope'):
            await fetch(table, params, mode, scope=scope)
    assert kept.calls == []


def test_the_scope_may_not_be_left_out():
    """PRD-X9: a call without `scope=` raises as one with None does, and the message says how no limit is written.
    Catches a default that shows every row."""
    kept = Recording()
    with pytest.raises(TypeError, match='everything'):
        table_of(kept, limited_by=LIMITS).fetch_sync(request('id'), Handle())
    assert kept.calls == []


@MODES
@pytest.mark.parametrize('scope', [equals('tenant', 'acme'), everything()], ids=['a limit', 'everything'])
async def test_a_table_without_limits_refuses_a_scope(mode: str, scope: Scope):
    """PRD-X9: with `limited_by=()` any scope raises `TypeError` before anything is sent. Catches a scope that is
    passed over, by an app that believes its rows are limited."""
    kept = Recording()
    with pytest.raises(TypeError, match='limited_by'):
        await fetch(table_of(kept, mode), request('id'), mode, scope=scope)
    assert kept.calls == []


@pytest.mark.parametrize('base', [value for value in NO_SCOPE.values() if value is not None], ids=list(NO_SCOPE)[1:])
def test_a_base_filter_is_a_scope(base: Any):
    """PRD-X8: a base filter that is no `Scope` raises `TypeError` when the table is built, a falsy one too. Catches a
    filter in the database's own language that is passed over."""
    with pytest.raises(TypeError):
        table_of(Recording(), limited_by=LIMITS, base_filter=base)


REFUSED: dict[str, Scope] = {
    'a number past 64 bits': equals('owner', 2**70),
    'more values than a statement takes': one_of('tenant', [f'{UNSAID}{number}' for number in range(4)]),
    'inside': any_of(equals('tenant', 'acme'), equals('owner', 2**70)),
}


@MODES
@pytest.mark.parametrize('limit', REFUSED.values(), ids=REFUSED)
@pytest.mark.parametrize('place', ['scope', 'base_filter'])
def test_a_limit_the_adapter_refuses_is_raised_and_not_answered(stored: Rows, mode: str, limit: Scope, place: str):
    """PRD-X6, PRD-X8: a value of a scope or a base filter that the database cannot hold raises the adapter's
    `RefusedValueError`, which names the field and not the value, with nothing sent, also beside a mistake of the
    user's. Catches the app's mistake answered as the user's, `invalid_number` on every page."""
    adapter = SqliteAdapter('memory', TABLE, integers=INTEGERS, most_values=3)
    limits: dict[str, Any] = {'scope': everything(), 'base_filter': None, place: limit}
    stored.load([])
    for params in (request('id'), request('id', searchPanes={'nope': ['x']})):
        with pytest.raises(RefusedValueError) as found:
            answers(
                AdapterTable(
                    adapter if mode == 'sync' else AsyncSqliteAdapter(adapter),
                    [Column('id', type='number')],
                    unique_key='id',
                    limited_by=LIMITED_BY,
                    base_filter=limits['base_filter'],
                ),
                params,
                stored,
                limits['scope'],
                mode,
            )
        message = str(found.value)
        assert 'tenant' in message or 'owner' in message
        assert UNSAID not in message
        assert str(2**70) not in message
    assert stored.sent == []
