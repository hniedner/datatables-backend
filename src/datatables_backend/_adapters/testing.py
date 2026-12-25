# The connection and the clause are of the author's own types
# pyright: reportAny=false, reportExplicitAny=false
"""Contract tests for an adapter, to run against its author's own database (PRD-X11). They need pytest and Hypothesis.

    class TestMyAdapter(AdapterContractTests):
        def adapter(self): return MyAdapter(...)
        def load(self, rows): ...  # make `rows` the table's only rows, and return the connection
        def other_adapter(self): return MyAdapter(...)  # over another table, which need not exist

Each answer over the adapter is compared with the answer over the same rows in a list. The first tests are who sees
what: two users' rows and nobody's, under every form of scope. They do not prove the collation of a production
database, speed, or two requests at once.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable
from collections.abc import Callable
from collections.abc import Collection
from collections.abc import Iterator
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from dataclasses import replace
from datetime import date
from decimal import Decimal
import inspect
from itertools import product
from typing import TYPE_CHECKING
from typing import Any
from typing import ClassVar
from typing import cast

from hypothesis import HealthCheck
from hypothesis import given
from hypothesis import settings
from hypothesis import strategies as st
import pytest

from .. import Column
from .. import DTResponse
from .. import OptionsCache
from .. import SchemaError
from .. import TotalCache
from .. import parse_request
from ._memory import MemoryAdapter
from .lowering import field_of
from .nodes import And
from .nodes import FilterNode
from .nodes import InList
from .nodes import Not
from .nodes import OrderEntry
from .nodes import RefusedValueError
from .nodes import SourceField
from .scopes import Scope
from .scopes import all_of
from .scopes import any_of
from .scopes import equals
from .scopes import everything
from .scopes import one_of
from .table import AdapterTable
from .table import is_async

if TYPE_CHECKING:
    from .nodes import ValueCounts
    from .protocols import AsyncAdapter
    from .protocols import SyncAdapter

__all__ = ['AdapterContractTests', 'DatabaseTraits']

type _Row = dict[str, object]
type _Body = dict[str, object]
#: The parts of an answer that are compared, by name
type _Answer = dict[str, object]


@dataclass(frozen=True, slots=True, kw_only=True)
class DatabaseTraits:
    """What a database does its own way and the library leaves to it. None loosens the tests of who sees what.

    Args:
        text_key: What a text is ordered by, for the ASCII texts of these tests: ``str.casefold`` where the collation
            ignores case. Texts of one key are ordered by the key column.
        stores_empty_text: Whether ``''`` is stored as it is; False where it becomes no value, as on Oracle.
    """

    text_key: Callable[[str], object] = str
    stores_empty_text: bool = True


#: The table an author creates: ``id`` its unique key, each other column without a value in some rows. ``order`` is a
#: word many databases reserve, so a name that is not quoted fails
COLUMNS = (
    Column('id', type='number'),
    Column('title', type='string', options=True),
    Column('amount', type='number', options=True),
    Column('day', type='date'),
    Column('open', type='boolean', options=True),
    Column('order', type='string'),
)
LIMITS = (Column('tenant', options=True), Column('owner', type='number', options=True))
_NAMES = tuple(column.name for column in COLUMNS)

# -- who sees what ---

_TENANTS = ('acme', 'zeta', 'ACME', 'acme ', 'acm', '', None)
_OWNERS = (1, 2, 11, None)
_TITLES = ('red', 'Red', '', None, 'reddish', '100% a_b')
_AMOUNTS = (7, None, -7, Decimal('7.5'), 70)
_DAYS = (date(2024, 3, 5), date(2024, 3, 6), None, date(2023, 12, 31))
_OPEN = (True, None, False)
_ORDERS = ('a', 'b', None)


def _row(at: int, tenant: str | None, owner: int | None) -> _Row:
    cells = [values[at % len(values)] for values in (_TITLES, _AMOUNTS, _DAYS, _OPEN, _ORDERS)]
    return dict(zip([*_NAMES, 'tenant', 'owner'], [at, *cells, tenant, owner], strict=True))


#: A row of every tenant for every owner, with the values a request filters by spread over them
ROWS: tuple[_Row, ...] = tuple(_row(at, *whose) for at, whose in enumerate(product(_TENANTS, _OWNERS), 1))

type _Sees = Callable[[_Row], bool]
#: Each scope an app writes, and whether its user may see a row
SCOPES: dict[str, tuple[Scope, _Sees]] = {
    'my tenant': (equals('tenant', 'acme'), lambda row: row['tenant'] == 'acme'),
    'the other tenant': (equals('tenant', 'zeta'), lambda row: row['tenant'] == 'zeta'),
    'the tenant in capitals': (equals('tenant', 'ACME'), lambda row: row['tenant'] == 'ACME'),
    'the tenant with a blank': (equals('tenant', 'acme '), lambda row: row['tenant'] == 'acme '),
    'my own': (equals('owner', 1), lambda row: row['owner'] == 1),
    'my tenants': (one_of('tenant', ['acme', 'acm']), lambda row: row['tenant'] in ('acme', 'acm')),
    'a tenant that reads as a query': (equals('tenant', "acme') OR ('a' = 'a"), lambda _: False),
    'no tenant at all': (one_of('tenant', []), lambda _: False),
    'mine in my tenant': (
        all_of(equals('tenant', 'acme'), equals('owner', 1)),
        lambda row: row['tenant'] == 'acme' and row['owner'] == 1,
    ),
    'my tenant or mine': (
        any_of(equals('tenant', 'acme'), equals('owner', 1)),
        lambda row: row['tenant'] == 'acme' or row['owner'] == 1,
    ),
    'no grant': (any_of(), lambda _: False),
    'an admin': (everything(), lambda _: True),
}
#: The base filters: none, one over a limit and one over a column
BASES: dict[str, tuple[Scope | None, _Sees]] = {
    'no base filter': (None, lambda _: True),
    'a base filter over the limits': (one_of('owner', [1, 2]), lambda row: row['owner'] in (1, 2)),
    'a base filter over a column': (equals('amount', 7), lambda row: row['amount'] == 7),  # noqa: PLR2004  # the value
    'a base filter over a day': (equals('day', _DAYS[0]), lambda row: row['day'] == _DAYS[0]),
    'a base filter over false': (equals('open', value=False), lambda row: row['open'] is False),
}


#: Two tenants that a database, or a slip, takes for one: by a collation without accents, as numbers, by a pattern whose
#: end is before a last newline, by the first 64 characters
_ALIKE = (('Müller', 'Muller'), ('7', '007'), ('acme\n', 'acme'), ('a' * 64 + '1', 'a' * 64 + '2'))


def _asked(*columns: Mapping[str, object], **body: object) -> _Body:
    """A request for every column, as DataTables sends it; ``columns`` add to those they name."""
    more = {column['data']: column for column in columns}
    named = [
        {'data': name, 'searchable': True, 'orderable': True, 'search': {'value': ''}, **more.get(name, {})}
        for name in _NAMES
    ]
    return {'draw': 1, 'start': 0, 'length': 50, 'columns': named, **body}


#: A request for every row
_EVERY = _asked()


def _tree(logic: str, *criteria: tuple[str, str, list[str]]) -> _Body:
    listed = [{'origData': name, 'condition': condition, 'value': value} for name, condition, value in criteria]
    return {'searchBuilder': {'logic': logic, 'criteria': listed}}


def _by(name: str, direction: str) -> _Body:
    return {'order': [{'column': _NAMES.index(name), 'dir': direction}]}


#: Requests that would let another user's rows in where a scope is joined carelessly
_SCOPED: dict[str, _Body] = {
    'every row': _asked(),
    'the second page': _asked(start=1, length=2, **_by('title', 'desc')),
    'a search': _asked(search={'value': 'red'}),
    'one of two conditions': _asked(**_tree('OR', ('title', '=', ['red']), ('amount', '=', ['7']))),
    'a negation': _asked(**_tree('AND', ('title', '!=', ['red']))),
    'no value': _asked(**_tree('AND', ('title', 'null', []))),
}

#: Filters by the scope's own fields, for a table that shows them too: a user cannot choose whose rows they see
_BY_THE_LIMIT: dict[str, _Body] = {
    'every row': _asked(),
    'the start of another tenant': _asked(**_tree('AND', ('tenant', 'starts', ['ze']))),
    'another tenant': _asked(**_tree('AND', ('tenant', '=', ['zeta']))),
    'another owner': _asked(**_tree('AND', ('owner', '=', ['2']))),
    'any other tenant': _asked(**_tree('AND', ('tenant', '!=', ['acme']))),
}

# -- directed requests ---

#: A request for each mistake an adapter is likely to make and random ones seldom show
_DIRECTED: dict[str, _Body] = {
    'a word in another case': _asked(search={'value': 'RED'}),
    'a whole text in another case': _asked(**_tree('AND', ('title', '=', ['RED']))),
    'a list in another case': _asked({'data': 'title', 'search': {'value': '', 'multi_values': ['RED', 'x']}}),
    'the start of a text': _asked(**_tree('AND', ('title', 'starts', ['redd']))),
    'the end of a text': _asked(**_tree('AND', ('title', 'ends', ['A_B']))),
    'a day and not the next': _asked(**_tree('AND', ('day', '=', ['2024-03-05']))),
    'up to a day': _asked(**_tree('AND', ('day', '<=', ['2024-03-05']))),
    'after a day': _asked(**_tree('AND', ('day', '>', ['2024-03-05']))),
    'up to the last day there is': _asked(**_tree('AND', ('day', '<=', ['9999-12-31']))),
    'a part of a day': _asked({'data': 'day', 'search': {'value': '03-05'}}),
    'the digits of a number': _asked({'data': 'amount', 'search': {'value': '7.'}}),
    'a fraction': _asked(**_tree('AND', ('amount', '=', ['7.5']))),
    'between two numbers': _asked(**_tree('AND', ('amount', 'between', ['-7', '7']))),
    'above a number': _asked(**_tree('AND', ('amount', '>', ['7']))),
    'true': _asked(**_tree('AND', ('open', '=', ['true']))),
    'not true, which no value is too': _asked(**_tree('AND', ('open', '!=', ['true']))),
    'no number': _asked(**_tree('AND', ('amount', 'null', []))),
    'any number': _asked(**_tree('AND', ('amount', '!null', []))),
    'two negations': _asked(**_tree('AND', ('title', '!=', ['red']), ('title', '!null', []))),
    'not between, which no value is too': _asked(**_tree('AND', ('amount', '!between', ['0', '10']))),
    'a group beside a search': _asked(
        {'data': 'amount', 'search': {'value': '7'}},
        **_tree('OR', ('title', '=', ['red']), ('title', '=', ['reddish'])),
    ),
    'an excluded word': _asked(search={'value': 'red !dish'}),
    **{
        f'ordered by {name}, {direction}': _asked(**_by(name, direction))
        for name, direction in product(_NAMES[1:], ('asc', 'desc'))
    },
    'a page that ends inside equal rows': _asked(start=3, length=4, **_by('open', 'asc')),
    'a page past the end': _asked(start=500),
}

#: Texts a database might read as a part of its query, or as a wildcard
_HOSTILE = (
    "' OR '1'='1", "'; DROP TABLE x --", '"', '`', '\\', '\\\\', '%', '_', '*', '?', '[a]', '.*', '$ne', "{'$gt': ''}",
    '{}', '${x}', '$1', ':x', '%s', '/*', '--', '#', "\\'", '(', ')', '^a', 'a|b', 'x) RETURN n //',
)  # fmt: skip


def _hostile_requests(text: str) -> list[_Body]:
    """``text`` as every kind of text match, and in a list: the search box reads some of them itself."""
    conditions = ('=', '!=', 'contains', 'starts', 'ends')
    return [
        *(_asked(**_tree('AND', ('title', condition, [text]))) for condition in conditions),
        _asked({'data': 'title', 'search': {'value': '', 'multi_values': [text]}}),
    ]


# -- generated requests ---

_WORDS = st.sampled_from(['red', 'Red', 'RED', 'dish', 'e', '7', '-7', '%', '_', 'a_b', '2024', '03-05', '!red', 'x y'])
_CONDITIONS: dict[str, list[str]] = {
    'string': ['=', '!=', 'contains', '!contains', 'starts', '!starts', 'ends', '!ends', 'null', '!null'],
    'number': ['=', '!=', '<', '<=', '>', '>=', 'between', '!between', 'null', '!null'],
    'date': ['=', '!=', '<', '<=', '>', '>=', 'between', '!between', 'null', '!null'],
    'boolean': ['=', '!=', 'null', '!null'],
}
_VALUES: dict[str, list[str]] = {
    'string': ['red', 'RED', 'dish', '100%', 'a_b', 'b'],
    'number': ['7', '-7', '7.5', '0', '70', '1'],
    'date': ['2024-03-05', '2024-03-06', '2023-12-31', '9999-12-31', '0001-01-01'],
    'boolean': ['true', 'false'],
}
_ARITY = {'null': 0, '!null': 0, 'between': 2, '!between': 2}


@st.composite
def _criteria(draw: st.DrawFn) -> dict[str, object]:
    column = draw(st.sampled_from(COLUMNS))
    kind = column.type or 'string'
    condition = draw(st.sampled_from(_CONDITIONS[kind]))
    count = _ARITY.get(condition, 1)
    value = draw(st.lists(st.sampled_from(_VALUES[kind]), min_size=count, max_size=count))
    return {'origData': column.name, 'condition': condition, 'value': value}


def _groups(inner: st.SearchStrategy[Any]) -> st.SearchStrategy[dict[str, object]]:
    listed = st.lists(inner, min_size=1, max_size=3)
    return st.fixed_dictionaries({'logic': st.sampled_from(['AND', 'OR']), 'criteria': listed})


@st.composite
def _requests(draw: st.DrawFn) -> _Body:
    searched = draw(st.dictionaries(st.sampled_from(_NAMES), _WORDS, max_size=2))
    order = st.fixed_dictionaries({'column': st.integers(0, len(_NAMES) - 1), 'dir': st.sampled_from(['asc', 'desc'])})
    body: _Body = {
        'start': draw(st.integers(0, 6)),
        'length': draw(st.integers(1, 12)),
        'order': draw(st.lists(order, max_size=3)),
        'search': {'value': draw(st.just('') | _WORDS)},
    }
    if draw(st.booleans()):
        body['searchBuilder'] = draw(_groups(st.recursive(_criteria(), _groups, max_leaves=4)))
    return _asked(*({'data': name, 'search': {'value': word}} for name, word in searched.items()), **body)


_ROWS = st.lists(
    st.tuples(*(st.sampled_from(values) for values in (_TITLES, _AMOUNTS, _DAYS, _OPEN, _ORDERS, _TENANTS, _OWNERS))),
    max_size=8,
).map(
    lambda drawn: [
        dict(zip([*_NAMES, 'tenant', 'owner'], [at, *cells], strict=True)) for at, cells in enumerate(drawn, 1)
    ]
)

#: Hypothesis's own settings for tests an author inherits: a database is slow, and two adapters may share the class
_GENERATED = settings(
    deadline=None,
    suppress_health_check=[HealthCheck.differing_executors, HealthCheck.too_slow, HealthCheck.data_too_large],
)

#: Numbers past what a database's own types hold, and a list longer than a statement takes
_FAR = (2**63 - 1, 2**63, -(2**63) - 1, 2**64, 2**128, Decimal('1e30'), Decimal('0.1234567890123456789012345678901'))
_LONG = 40_000
#: What a cell of each type is read as
_TYPES: dict[str, set[type[object]]] = {
    'string': {str},
    'number': {int, float, Decimal},
    'date': {date},
    'boolean': {bool},
}
_COUNTED = {'viewCount': True, 'viewTotal': True}


@dataclass(frozen=True, slots=True, kw_only=True)
class _UnknownNode:
    """A kind of filter a later version might add."""

    field: SourceField


class AdapterContractTests:
    """Derive a class named ``Test...`` from it and give ``adapter`` and ``load``.

    The table has the columns ``id``, ``title``, ``amount`` (whole numbers and one digit after the point), ``day``,
    ``open``, ``order``, ``tenant`` and ``owner``, of the types of ``COLUMNS`` and ``LIMITS``. ``traits`` says what the
    database does its own way."""

    traits: ClassVar[DatabaseTraits] = DatabaseTraits()
    _runner: ClassVar[asyncio.Runner]

    def adapter(self) -> SyncAdapter[Any, Any] | AsyncAdapter[Any, Any]:
        """The adapter over the table of the tests."""
        raise NotImplementedError('Give the class an adapter() that returns yours.')

    def load(self, rows: Sequence[Mapping[str, object]]) -> object:
        """Make ``rows`` the only rows of the table and return the connection to read them on. For an ``AsyncAdapter``
        it may be an ``async def``. Each value is a ``str``, ``int``, ``Decimal``, ``date``, ``bool`` or None."""
        raise NotImplementedError(f'Give the class a load() that fills the table with rows such as {rows[:1]}.')

    def other_adapter(self) -> SyncAdapter[Any, Any] | AsyncAdapter[Any, Any]:
        """The same adapter over another table, which need not exist: nothing is read."""
        raise NotImplementedError('Give the class an other_adapter() that returns yours over another table.')

    @pytest.fixture(scope='class', autouse=True)
    @classmethod
    def _event_loop(cls) -> Iterator[None]:
        """One event loop for the class, as an async driver's connection belongs to one."""
        with asyncio.Runner() as cls._runner:
            yield

    # -- who sees what ---

    @pytest.mark.parametrize('body', _SCOPED.values(), ids=_SCOPED)
    def test_a_user_sees_the_rows_of_the_scope_and_no_other(self, body: _Body) -> None:
        """The page and both counts are of the rows the user may see, the first time and again from shared caches."""
        everybody = self._expected(body, ROWS)
        for told, answer, seen in self._scoped_answers(body):
            right = self._expected(body, seen)
            _same(right != everybody, len(seen) < len(ROWS), f'{told}: whether the case can fail')
            _same(answer, right, told)

    def test_an_option_list_holds_the_values_of_the_scope_and_no_other(self) -> None:
        """Each value of a list, its total and its count are of the rows the user may see, also from a shared cache."""
        self._needs_values()
        body = _asked(search={'value': 'red'}, searchPanes_options=_COUNTED)
        for told, answer, seen in self._scoped_answers(body):
            _same(answer, self._expected(body, seen), told)

    @_GENERATED
    @given(_ROWS, _requests(), st.sampled_from(sorted(SCOPES)), st.sampled_from(sorted(BASES)))
    def test_any_request_is_answered_over_the_rows_of_its_scope(
        self, rows: list[_Row], body: _Body, name: str, base: str
    ) -> None:
        """A generated request finds no row outside a scope and a base filter, and every one inside."""
        answer = self._answer(self._table(BASES[base][0]), body, self._loaded(rows), SCOPES[name][0])
        _same(answer, self._expected(body, _seen(rows, name, base)), f'{name}, {base}')

    @pytest.mark.parametrize('pair', _ALIKE, ids=['accents', 'zeros', 'a newline', 'a long text'])
    def test_a_tenant_is_told_from_one_that_looks_alike(self, pair: tuple[str, str]) -> None:
        """A scope compares a text exactly, whatever the database's collation, so neither sees the other's row."""
        rows = [{**ROWS[0], 'id': at, 'tenant': tenant} for at, tenant in enumerate(pair, 1)]
        for row, tenant in zip(rows, pair, strict=True):
            self._answers_alone(equals('tenant', tenant), [row], rows)

    def test_a_tenant_with_a_nul_is_not_the_one_before_it(self) -> None:
        """A value is refused or compared as a whole: a driver that ends it at its NUL would find another tenant."""
        self._answers_alone(equals('tenant', 'acme\0x'), [], ROWS, or_refuses=True)

    @pytest.mark.parametrize('pair', [(2**53 + 1, 2**53), (0, 1)], ids=['one no float holds', 'zero'])
    def test_an_owner_is_told_from_the_number_beside_it(self, pair: tuple[int, int]) -> None:
        """A number is compared exactly, a whole ``Decimal`` too, and 0 is a value."""
        rows = [{**ROWS[0], 'id': at, 'owner': owner} for at, owner in enumerate(pair, 1)]
        for row, owner in zip(rows, pair, strict=True):
            for number in (owner, Decimal(owner)):
                self._answers_alone(equals('owner', number), [row], rows, or_refuses=True)

    @pytest.mark.parametrize('body', _BY_THE_LIMIT.values(), ids=_BY_THE_LIMIT)
    def test_a_user_who_filters_by_the_scopes_own_field_sees_no_more(self, body: _Body) -> None:
        """The user's condition on a field stands beside the scope's on the same field, and never in its place."""
        mine = all_of(equals('tenant', 'acme'), equals('owner', 1))
        self._answers_alone(mine, [row for row in ROWS if (row['tenant'], row['owner']) == ('acme', 1)], ROWS, body)
        self._answers_alone(equals('owner', 1), [row for row in ROWS if row['owner'] == 1], ROWS, body)

    def test_a_long_scope_is_beside_the_base_filter_and_forgets_the_one_before(self) -> None:
        """Two scopes of over a thousand keys, one after the other: the second user sees their own rows alone. The last
        keys are owners, as those are what a list cut in pieces loses."""
        base, shown = one_of('tenant', ['acme', 'acm']), _holding(ROWS, 'tenant', ['acme', 'acm'])
        body, handle = _asked(searchPanes_options=_COUNTED), self._loaded(ROWS)
        for keys in ((*range(100, 1_600), 2), (1, *range(3_000, 4_500), 11)):
            seen = _holding(shown, 'owner', keys)
            self._answers_alone(one_of('owner', keys), seen, ROWS, body, or_refuses=True, base=base, handle=handle)

    def test_a_scope_of_many_parts_loses_none(self) -> None:
        """A scope nested eight deep limits as its innermost part says."""
        mine = equals('tenant', 'acme')
        for at in range(4):
            mine = all_of(any_of(mine, equals('owner', 70 + at)), any_of(mine, equals('owner', 80 + at)))
        self._answers_alone(mine, [row for row in ROWS if row['tenant'] == 'acme'], ROWS)

    def test_a_bounded_count_and_a_cut_list_are_of_the_scope(self) -> None:
        """``count`` with a ``limit``, and whether ``values`` was cut, tell nothing of the rows outside."""
        body = _asked(search={'value': 'red'}, searchPanes_options=_COUNTED)
        seen = [row for row in ROWS if (row['tenant'], row['owner']) == ('acme', 1)]
        mine = all_of(equals('tenant', 'acme'), equals('owner', 1))
        self._answers_alone(mine, seen, ROWS, body, max_filtered_count=5, max_options=2)

    def test_a_field_is_read_by_the_databases_name(self) -> None:
        """``SourceField.source`` is what the database calls it, ``name`` what the page does. Here the page calls the
        column ``order`` by the name of another, ``title``."""
        rows = [
            {**ROWS[0], 'id': at, 'title': title, 'order': order} for at, title, order in ((1, 'x', 'a'), (2, 'a', 'x'))
        ]
        columns = [Column('id', type='number'), Column('title', field='order')]
        table = AdapterTable(self.adapter(), columns, unique_key='id', limited_by=columns[1:])
        found = self._response(
            table, {**_asked(), 'columns': [{'data': 'title'}]}, self._loaded(rows), equals('title', 'a')
        )
        _same((found.data, found.recordsTotal), ([{'id': 1, 'title': 'a'}], 1), 'the rows of a renamed field')

    def test_an_adapter_keeps_nothing_of_a_request(self) -> None:
        """One adapter answers every request of an app at once: a clause made for one user is read for no other, and a
        second connection is not answered from the first."""
        adapter, key, tenant = cast('Any', self.adapter()), field_of(COLUMNS[0]), field_of(LIMITS[0])
        handle = self._loaded(ROWS)
        asked = {'order': [OrderEntry(field=key, descending=False)], 'fields': [key], 'start': 0, 'length': 50}
        mine, _ = (adapter.compile(InList(field=tenant, values=(whose,), fold=False)) for whose in ('acme', 'zeta'))
        found = cast('Sequence[_Row]', self._now(adapter.page(handle, mine, **asked)))
        _same(
            [row['id'] for row in found], [row['id'] for row in _holding(ROWS, 'tenant', ['acme'])], 'the first clause'
        )
        table = AdapterTable(adapter, self._columns(), unique_key='id', limited_by=LIMITS)
        for rows in (ROWS, ROWS[:3]):
            _same(
                self._answer(table, _asked(), self._loaded(rows), everything()), self._expected(_asked(), rows), 'rows'
            )

    def _answers_alone(  # noqa: PLR0913  # each case by its keywords
        self,
        scope: Scope,
        seen: Sequence[_Row],
        rows: Sequence[_Row],
        body: _Body = _EVERY,
        *,
        or_refuses: bool = False,
        base: Scope | None = None,
        handle: object = None,
        **options: Any,  # noqa: ANN401  # AdapterTable's own
    ) -> None:
        """Fail unless ``scope`` answers ``body`` over ``rows`` as over ``seen`` alone, in a table that shows the
        limits' own fields too; or, where it may, refuses the scope before anything is sent. ``handle`` is the
        connection where ``rows`` are loaded already."""
        listed = [*self._columns(), *(replace(column, options=self._lists()) for column in LIMITS)]
        table = AdapterTable(
            self.adapter(), listed, unique_key='id', limited_by=LIMITS, base_filter=base, **cast('Any', options)
        )
        asked = _with_the_limits(body)
        try:
            answer = self._answer(table, asked, self._loaded(rows) if handle is None else handle, scope)
        except RefusedValueError:
            if or_refuses:
                return
            raise
        _same(answer, self._expected(asked, seen, listed, **options), 'the rows of the scope alone')

    def _scoped_answers(self, body: _Body) -> Iterator[tuple[str, _Answer, list[_Row]]]:
        """The answer under every scope and base filter, twice, on shared caches; and the rows its user may see."""
        handle = self._loaded(ROWS)
        caches: dict[str, Any] = {'total_cache': TotalCache(60), 'options_cache': OptionsCache(60)}
        tables = {name: self._table(base, **caches) for name, (base, _) in BASES.items()}
        for _, base, name in product(range(2), BASES, SCOPES):
            answer = self._answer(tables[base], body, handle, SCOPES[name][0])
            yield f'{name}, {base}', answer, _seen(ROWS, name, base)

    # -- what a request means ---

    @pytest.mark.parametrize('body', _DIRECTED.values(), ids=_DIRECTED)
    def test_a_directed_request(self, body: _Body) -> None:
        """One request for each mistake an adapter is likely to make."""
        self._answers_as_the_list(body, ROWS)

    @_GENERATED
    @given(_ROWS, _requests())
    def test_a_generated_request(self, rows: list[_Row], body: _Body) -> None:
        """Any rows under any request."""
        self._answers_as_the_list(body, rows)

    def test_a_row_holds_values_of_the_declared_types(self) -> None:
        """A day comes back as a ``date`` and no ``datetime``, a boolean as a ``bool``, a number as a number."""
        rows = self._response(self._table(None), _asked(), self._loaded(ROWS), everything()).data
        for column in COLUMNS:
            found: set[type[object]] = {type(cast('object', row[column.name])) for row in rows}
            wrong = found - _TYPES[column.type or 'string'] - {type(None)}
            _same(wrong, set[type[object]](), f'the types other than {column.type} in {column.name}')
        _same(len(rows), len(ROWS), 'the rows read')

    def test_every_listed_value_is_counted(self) -> None:
        """The option lists, their totals and their counts under a filter."""
        self._needs_values()
        self._answers_as_the_list(_asked(searchPanes_options=_COUNTED), ROWS)
        above = _tree('AND', ('amount', '>', ['0']))
        self._answers_as_the_list(_asked(searchPanes_options=_COUNTED, **above), ROWS)

    def test_a_list_of_too_many_values_is_told(self) -> None:
        """``values`` says ``truncated`` past its limit and not at it."""
        self._needs_values()
        handle, adapter, field = self._loaded(ROWS), cast('Any', self.adapter()), field_of(COLUMNS[2])
        distinct, missing = len({row['amount'] for row in ROWS} - {None}), sum(row['amount'] is None for row in ROWS)
        for limit, truncated in ((distinct, False), (distinct - 1, True)):
            found = cast('ValueCounts', self._now(adapter.values(handle, None, field=field, limit=limit)))
            _same((len(found.counts), found.missing, found.truncated), (limit, missing, truncated), f'limit={limit}')

    def test_a_count_ends_at_its_limit(self) -> None:
        """``count`` counts no further than ``limit``, and every row without one."""
        handle, adapter = self._loaded(ROWS), cast('Any', self.adapter())
        counts = [self._now(adapter.count(handle, None, limit=limit)) for limit in (None, 1, 3, len(ROWS) + 5)]
        _same(counts, [len(ROWS), 1, 3, len(ROWS)], 'the counts')

    # -- texts and values that are not harmless ---

    @pytest.mark.parametrize('text', _HOSTILE)
    def test_a_text_is_never_a_part_of_the_query(self, text: str) -> None:
        """A text that a query language or a pattern gives a meaning finds the rows that hold it, and no other."""
        texts = (text, f'x{text}x', 'red')
        rows = [{**ROWS[0], 'id': at, 'title': title, 'tenant': title} for at, title in enumerate(texts, 1)]
        for body in _hostile_requests(text):
            self._answers_as_the_list(body, rows)
        answer = self._answer(self._table(None), _asked(), self._loaded(rows), equals('tenant', text))
        _same(answer, self._expected(_asked(), rows[:1]), 'a tenant of that name')

    @pytest.mark.parametrize('number', _FAR, ids=str)
    def test_a_number_past_the_databases_own_is_answered_rightly_or_refused(self, number: int | Decimal) -> None:
        """``compile`` raises ``RefusedValueError`` or the answer is right. No error of the driver reaches the user."""
        handle, table = self._loaded(ROWS), self._table(None)
        for condition in ('=', '!=', '<', '>'):
            body = _asked(**_tree('AND', ('amount', condition, [format(number, 'f')])))
            answer = self._answer(table, body, handle, everything())
            if answer['errorCode'] != 'invalid_number':
                _same(answer, self._expected(body, ROWS), f'amount {condition} {number}')

    def test_a_list_too_long_for_a_statement_is_answered_rightly_or_refused(self) -> None:
        """A scope of very many keys raises ``RefusedValueError`` or lets exactly their rows through."""
        handle, table = self._loaded(ROWS), self._table(None)
        try:
            answer = self._answer(table, _asked(), handle, one_of('owner', range(2, _LONG)))
        except RefusedValueError:
            return
        _same(
            answer, self._expected(_asked(), [row for row in ROWS if row['owner'] in (2, 11)]), 'a scope of many keys'
        )

    # -- the interface ---

    def test_a_kind_of_filter_it_does_not_know_raises(self) -> None:
        """``compile`` never leaves a node out: the page would show rows the user excluded."""
        field, adapter = field_of(COLUMNS[0]), self.adapter()
        unknown = cast('FilterNode', cast('object', _UnknownNode(field=field)))
        known = InList(field=field, values=(1,), fold=False)
        for node in (unknown, Not(node=unknown), And(nodes=(known, unknown))):
            with pytest.raises(TypeError):
                _ = adapter.compile(node)

    def test_check_finds_a_field_the_table_does_not_have(self) -> None:
        """``check`` passes the declared fields and names one that is not there."""
        handle, adapter = self._loaded(ROWS), cast('Any', self.adapter())
        fields = [field_of(column) for column in (*COLUMNS, *LIMITS)]
        _ = self._now(adapter.check(handle, fields))
        with pytest.raises(SchemaError, match='no_such_field'):
            _ = self._now(
                adapter.check(handle, [*fields, SourceField(name='x', source='no_such_field', type='string')])
            )

    def test_it_says_what_it_reads(self) -> None:
        """``source`` is part of every cache key, so it is no empty text, and the same each time."""
        first, second = self.adapter().source, self.adapter().source
        _same((bool(first.strip()), second), (True, first), 'whether source says something, and what it says again')
        _same(self.other_adapter().source != first, right=True, what='whether another table has a source of its own')

    # -- how an answer is had ---

    def _now(self, answer: object) -> object:
        """``answer``, awaited where an async adapter gives it."""
        return self._runner.run(_awaited(answer)) if inspect.isawaitable(answer) else answer

    def _loaded(self, rows: Sequence[_Row]) -> object:
        return self._now(self.load(rows))

    def _needs_values(self) -> None:
        if not self._lists():
            pytest.skip('the adapter has no values(), so no column of its tables lists options')

    def _lists(self) -> bool:
        return hasattr(self.adapter(), 'values')

    def _columns(self) -> list[Column]:
        return [replace(column, options=column.options and self._lists()) for column in COLUMNS]

    def _table(self, base: Scope | None, **caches: Any) -> AdapterTable[Any, Any]:  # noqa: ANN401  # AdapterTable's own
        return AdapterTable(
            self.adapter(), self._columns(), unique_key='id', limited_by=LIMITS, base_filter=base, **caches
        )

    def _response(self, table: AdapterTable[Any, Any], body: _Body, handle: object, scope: Scope) -> DTResponse:
        params, options = parse_request(body), {'scope': scope, 'cache_namespace': 'contract'}
        if is_async(self.adapter()):
            return cast('DTResponse', self._now(table.fetch(params, handle, **cast('Any', options))))
        return table.fetch_sync(params, handle, **cast('Any', options))

    def _answer(self, table: AdapterTable[Any, Any], body: _Body, handle: object, scope: Scope) -> _Answer:
        return _shown(self._response(table, body, handle, scope))

    def _expected(
        self,
        body: _Body,
        rows: Sequence[_Row],
        columns: Sequence[Column] | None = None,
        **options: Any,  # noqa: ANN401  # AdapterTable's own
    ) -> _Answer:
        """The answer over ``rows`` in a list, all of which the user may see."""
        stored = rows if self.traits.stores_empty_text else [_without_empty_texts(row) for row in rows]
        table = AdapterTable(
            MemoryAdapter(self.traits.text_key),
            self._columns() if columns is None else columns,
            unique_key='id',
            limited_by=(),
            **options,
        )
        return _shown(table.fetch_sync(parse_request(body), stored))

    def _answers_as_the_list(self, body: _Body, rows: Sequence[_Row]) -> None:
        answer = self._answer(self._table(None), body, self._loaded(rows), everything())
        _same(answer, self._expected(body, rows), 'the answer')


def _holding(rows: Sequence[_Row], name: str, values: Collection[object]) -> list[_Row]:
    return [row for row in rows if row[name] in values]


def _with_the_limits(body: _Body) -> _Body:
    """``body`` with the limits' fields among its columns."""
    named = [{'data': column.name, 'searchable': True, 'search': {'value': ''}} for column in LIMITS]
    return {**body, 'columns': [*cast('list[object]', body['columns']), *named]}


def _seen(rows: Sequence[_Row], scope: str, base: str) -> list[_Row]:
    """The rows the user of a scope may see in a table of a base filter."""
    return [row for row in rows if SCOPES[scope][1](row) and BASES[base][1](row)]


def _same[T](found: T, right: T, what: str) -> None:
    """Fail unless ``found`` is ``right``, naming the parts of an answer that differ."""
    if found != right:
        pytest.fail(f'{what}: {_difference(found, right)}')


def _difference(found: object, right: object) -> str:
    if isinstance(found, dict) and isinstance(right, dict):
        pairs = zip(cast('_Answer', found).items(), cast('_Answer', right).values(), strict=True)
        return '; '.join(f'{part} is {theirs} instead of {ours}' for (part, theirs), ours in pairs if theirs != ours)
    return f'{found!r} instead of {right!r}'


def _without_empty_texts(row: _Row) -> _Row:
    return {name: None if cell == '' else cell for name, cell in row.items()}


async def _awaited(answer: Awaitable[object]) -> object:
    return await answer


def _shown(answer: DTResponse) -> _Answer:
    """What two answers are compared by. Numbers are equal by their value, whatever type the driver gives them."""
    return {
        'errorCode': answer.errorCode,
        'recordsTotal': answer.recordsTotal,
        'recordsFiltered': answer.recordsFiltered,
        'data': answer.data,
        'searchPanes': answer.searchPanes,
        'columnControl': answer.columnControl,
    }
