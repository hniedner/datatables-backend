"""Filters on a column whose type is the app's own (a `TypeDecorator`) and stores another value than it shows: an amount
as whole cents, a moment of UTC without its zone. The user asks for what the table shows."""

from __future__ import annotations

from calendar import timegm
from collections.abc import Callable
from collections.abc import Sequence
from datetime import UTC
from datetime import date
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from decimal import Decimal
from enum import Enum
from enum import IntEnum
from enum import StrEnum
import operator
import time
from typing import TYPE_CHECKING
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import BigInteger
from sqlalchemy import Column as SQLColumn
from sqlalchemy import Date
from sqlalchemy import DateTime
from sqlalchemy import Enum as SQLEnum
from sqlalchemy import Float
from sqlalchemy import Integer
from sqlalchemy import MetaData
from sqlalchemy import Numeric
from sqlalchemy import String
from sqlalchemy import Table
from sqlalchemy import Uuid
from sqlalchemy import create_engine
from sqlalchemy import func
from sqlalchemy import select
from sqlalchemy import type_coerce
from sqlalchemy.dialects import mssql
from sqlalchemy.dialects import oracle
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session
from sqlalchemy.types import TypeDecorator

from datatables_backend import Column
from datatables_backend.sqlalchemy import SQLTable

from .conftest import criterion
from .conftest import request
from .test_sql import Compiling
from .test_sql import ids
from .test_sql import refused

if TYPE_CHECKING:
    from sqlalchemy.engine import Dialect
    from sqlalchemy.ext.asyncio import AsyncSession

# -- amounts ---


class Cents(TypeDecorator[Decimal]):
    """An amount kept as whole cents, rounded to the nearest."""

    impl = Integer
    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Dialect) -> int | None:
        return None if value is None else round(Decimal(value) * 100)

    def process_result_value(self, value: Any, dialect: Dialect) -> Decimal | None:
        return None if value is None else Decimal(value) / 100


class CutCents(Cents):
    """The same, cut to the cent below."""

    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Dialect) -> int | None:
        return None if value is None else int(Decimal(value) * 100 // 1)


class FloatCents(Cents):
    """The same, read as a float."""

    cache_ok = True

    def process_result_value(self, value: Any, dialect: Dialect) -> Any:
        return None if value is None else value / 100


class LooseCents(Cents):
    """The same, whose own code keeps a part of a cent that the column cannot hold."""

    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Dialect) -> Any:
        cents = None if value is None else Decimal(value) * 100
        return int(cents) if cents is not None and cents == int(cents) else cents


class FloatsAlone(Cents):
    """The same, which takes no `Decimal`."""

    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Dialect) -> int | None:
        return None if value is None else round(value * 100.0)


class BelowByAFloat(Cents):
    """The same, whose float falls below some cents: 1.15 * 100 is 114.99999999999999."""

    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Dialect) -> int | None:
        return None if value is None else int(float(value) * 100)


class UnroundedFloat(BelowByAFloat):
    """The same, not cut: 1.15 is made 114.99999999999999, and 1.1 is made 110.00000000000001."""

    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Dialect) -> Any:
        return None if value is None else float(value) * 100


class CentsOnThisDatabase(Cents):
    """The same, whose integer is chosen for the database and stands behind a decimal."""

    impl = Numeric(10, 2)
    cache_ok = True

    def load_dialect_impl(self, dialect: Dialect) -> Any:
        return dialect.type_descriptor(Integer())


class DecimalOnThisDatabase(TypeDecorator[Decimal]):
    """An amount kept as it is, whose decimal is chosen for the database and stands behind an integer."""

    impl = Integer
    cache_ok = True

    def load_dialect_impl(self, dialect: Dialect) -> Any:
        return dialect.type_descriptor(Numeric(10, 2))

    def process_bind_param(self, value: Any, dialect: Dialect) -> Any:
        return value


class AmountOverCents(TypeDecorator[Decimal]):
    """A type of the app's over `Cents`: the integer is two steps away."""

    impl = Cents
    cache_ok = True


class WrittenCents(Cents):
    """The same, around whose value the type writes SQL."""

    cache_ok = True

    def bind_expression(self, bindparam: Any) -> Any:
        return func.abs(bindparam, type_=Integer)


AMOUNTS = tuple(map(Decimal, ('0.1', '0.99', '1', '1.25', '1.26', '2', '-1.25', '1.15', '1.1')))
MEANT: dict[str, Callable[[Any, Any], bool]] = {
    '=': operator.eq,
    '!=': operator.ne,
    '<': operator.lt,
    '<=': operator.le,
    '>': operator.gt,
    '>=': operator.ge,
}


def _table(kind: Any, **key: Any) -> Table:
    return Table('dtb_test_tags', MetaData(), SQLColumn('id', Integer, primary_key=True, **key), SQLColumn('n', kind))


def _held(session: Session, kind: Any, stored: Any, rows: Sequence[object], *, options: bool = False) -> SQLTable:
    """The rows 1, 2, ... hold ``rows``, each written as a ``stored``, past the type ``kind`` that reads them."""
    plain = Table('dtb_test_tags', MetaData(), SQLColumn('id', Integer, primary_key=True), SQLColumn('n', stored))
    plain.create(session.connection())
    session.execute(plain.insert(), [{'id': key, 'n': held} for key, held in enumerate(rows, 1)])
    held = Table('dtb_test_tags', MetaData(), SQLColumn('id', Integer, primary_key=True), SQLColumn('n', kind))
    return SQLTable(held, [Column('id'), Column('n', options=options)])


def _amounts(session: Session, kind: Any, *, options: bool = False) -> SQLTable:
    return _held(session, kind, Integer, [int(amount * 100) for amount in AMOUNTS], options=options)


def _wrong(session: Session, table: SQLTable, shown: Sequence[Any], asked: Sequence[str]) -> dict[str, Any]:
    """Each condition with a number of ``asked`` that finds other rows than those whose number ``shown`` meets it."""
    wrong: dict[str, Any] = {}
    for condition, compare in MEANT.items():
        for value in asked:
            right = [key for key, held in enumerate(shown, 1) if compare(held, Decimal(value))]
            found = ids(table.fetch_sync(request('id', 'n', **criterion('n', condition, value)), session))
            if found != right:
                wrong[f'{condition} {value}'] = (found, right)
    return wrong


ASKED = ('0.1', '1.1', '0.985', '1', '1.0', '1.15', '1.25', '1.251', '1.255', '1.259', '2.5', '3', '-1.255', '-1.25')
OF_CENTS = (
    Cents, CutCents, FloatCents, LooseCents, FloatsAlone, BelowByAFloat, UnroundedFloat, CentsOnThisDatabase, AmountOverCents,
)  # fmt: skip


@pytest.mark.parametrize('kind', OF_CENTS)
def test_a_filter_on_an_amount_kept_as_cents_finds_what_the_table_shows(session: Session, kind: Any):
    """PRD-F25: catches a fraction compared with the stored cents, where `> 1.25` finds every row and `= 1.25` none,
    beside `> 1` that is right; and one between two cents, as 1.255, taken for the cent the type rounds or cuts it to."""
    table = _amounts(session, kind)
    assert _wrong(session, table, AMOUNTS, ASKED) == {}
    between = request('id', 'n', **criterion('n', 'between', '0.985', '1.255'))
    assert ids(table.fetch_sync(between, session)) == [2, 3, 4, 8, 9]
    listed = request('id', 'n', column_search={'n': {'multi_values': ['1.25', '1.255', '2']}})
    assert ids(table.fetch_sync(listed, session)) == [4, 6]


def test_an_amount_kept_as_it_is_where_the_type_names_an_integer_first(session: Session):
    """PRD-F25: catches a column taken for an integer one by the type's default, not by what it stores on this
    database, where `>= 1.25` misses 1.25."""
    table = _held(session, DecimalOnThisDatabase, Numeric(10, 2), AMOUNTS)
    assert _wrong(session, table, AMOUNTS, ASKED) == {}


class Thousands(TypeDecorator[int]):
    """A number kept in thousands, rounded."""

    impl = Integer
    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Dialect) -> int | None:
        return None if value is None else round(Decimal(value) / 1000)

    def process_result_value(self, value: Any, dialect: Dialect) -> int | None:
        return None if value is None else value * 1000


def test_a_whole_number_between_two_that_the_type_stores_equals_neither(session: Session):
    """PRD-F25: catches 1500 taken for the 2000 that the type rounds it to."""
    table = _held(session, Thousands, Integer, [1, 2, 3])
    assert (
        _wrong(session, table, [1000, 2000, 3000], ['1000', '1500', '1500.5', '2499', '2000', '2000.5', '4000']) == {}
    )


class Priced(Cents):
    """Cents that the table shows as a text."""

    cache_ok = True

    def process_result_value(self, value: Any, dialect: Dialect) -> Any:
        return None if value is None else f'${value / 100:.2f}'


class OnlyBound(TypeDecorator[Decimal]):
    """Cents that nothing reads back."""

    impl = Integer
    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Dialect) -> int | None:
        return None if value is None else round(Decimal(value) * 100)


@pytest.mark.parametrize('kind', [Priced, OnlyBound])
def test_a_number_that_the_type_does_not_read_back_is_the_one_it_stores(session: Session, kind: Any):
    """PRD-F25: catches a fraction compared with the cents, where the type tells one way only."""
    table = _amounts(session, kind)
    assert _wrong(session, table, AMOUNTS, ['0.1', '1', '1.15', '1.25', '2.5', '-1.25']) == {}


class Cut(TypeDecorator[int]):
    """A whole number of the app's, made one of whatever it is given."""

    impl = Integer
    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Dialect) -> int | None:
        return None if value is None else int(value)


class Rounded(Cut):
    """The same, rounded."""

    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Dialect) -> int | None:
        return None if value is None else round(value)


class Limited(Cut):
    """The same, kept within 0 and 8."""

    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Dialect) -> int | None:
        return None if value is None else max(0, min(8, int(value)))


class Strict(IntEnum):
    LOW = 7
    HIGH = 8


class OneOfTwo(Cut):
    """One that takes a member's number alone."""

    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Dialect) -> int | None:
        return None if value is None else Strict(value).value


class Level(Enum):
    LOW = 7
    HIGH = 8


class Levels(Cut):
    """The same, which the table shows as a member of an enum."""

    cache_ok = True

    def process_result_value(self, value: Any, dialect: Dialect) -> Any:
        return None if value is None else Level(value)


@pytest.mark.parametrize('kind', [Cut, Rounded, Limited, OneOfTwo, Levels])
def test_a_fraction_equals_no_whole_number_that_the_type_cuts_it_to(session: Session, kind: Any):
    """PRD-F25: catches 7.5 taken for the 7 or the 8 that a type makes of it and does not read back."""
    table = _held(session, kind, Integer, [7, 8])
    assert _wrong(session, table, [7, 8], ['7', '7.5', '7.6', '6.5', '8', '8.5']) == {}


def test_the_smallest_amount_that_a_type_does_not_read_back_is_the_one_it_stores(session: Session):
    """PRD-F25: catches 0.01, stored as 1, taken for a number between 0 and 1 that the type cut."""
    table = _held(session, OnlyBound, Integer, [0, 1, 2])
    shown = [Decimal(0), Decimal('0.01'), Decimal('0.02')]
    assert _wrong(session, table, shown, ['0', '0.01', '0.02', '1']) == {}


def test_an_amount_at_the_end_of_the_columns_range_is_answered(session: Session):
    """PRD-F25: the last cents that 32 bits hold. Catches either end refused with those beyond it."""
    shown = [Decimal('-21474836.48'), Decimal('21474836.47')]
    table = _held(session, Cents, Integer, [-(2**31), 2**31 - 1])
    assert _wrong(session, table, shown, ['-21474836.48', '21474836.47']) == {}


class Plain(TypeDecorator[int]):
    """A whole number of the app's, of which the type makes nothing else."""

    impl = Integer
    cache_ok = True


def test_a_fraction_that_a_float_does_not_tell_from_a_whole_number_equals_none(session: Session):
    """PRD-F25: catches 8.0000000000000000001 sent as the float 8.0 under a type that converts nothing."""
    table = _held(session, Plain, Integer, [7, 8])
    assert _wrong(session, table, [7, 8], ['7.5', '8']) == {}
    for asked in (
        criterion('n', '=', '8.0000000000000000001'),
        {'column_search': {'n': {'multi_values': ['7.5', '8.0000000000000000001']}}},
    ):
        assert ids(table.fetch_sync(request('id', 'n', **asked), session)) == []


class FloatOnly(TypeDecorator[float]):
    """A measure of the app's that takes no `Decimal`."""

    impl = Float
    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Dialect) -> float | None:
        if not isinstance(value, float | int | None):
            raise ValueError('a float is needed')
        return value


def test_a_type_over_a_float_is_given_a_float(session: Session):
    """PRD-F9, PRD-F25: catches the type asked about another value than the one it is sent, and the filter refused."""
    table = _held(session, FloatOnly, Float, [1.25, 2.5])
    assert _wrong(session, table, [1.25, 2.5], ['1.25', '1.5', '2', '2.5']) == {}


def test_every_amount_of_the_pane_finds_its_rows(session: Session):
    """PRD-F47: catches an option the library lists itself and then finds no row for."""
    table = _amounts(session, Cents, options=True)
    panes = table.fetch_sync(request('id', 'n', searchPanes_options={'cascade': False}), session).to_dict()
    options = panes['searchPanes']['options']['n']
    assert len(options) == len(AMOUNTS)
    for option in options:
        chosen = table.fetch_sync(request('id', 'n', searchPanes={'n': {'0': option['value']}}), session)
        assert chosen.recordsFiltered == option['total'], option


@pytest.mark.parametrize('value', ['30000000', '30000000.5', '-30000000'])
def test_an_amount_whose_cents_the_column_cannot_hold_is_the_users_mistake(value: str):
    """PRD-F25, PRD-E2: catches the range asked of 30000000 where 3000000000 cents are sent, which PostgreSQL's drivers
    refuse, so that any user could make the request fail."""
    held = Table('dtb_test_tags', MetaData(), SQLColumn('id', Integer, primary_key=True), SQLColumn('n', Cents))
    source: Any = Compiling(postgresql.asyncpg.dialect())
    asked = request('id', 'n', **criterion('n', '<', value))
    response = SQLTable(held, [Column('id'), Column('n')]).fetch_sync(asked, source)
    assert refused(response, 'invalid_number') == 'The filter on "n" needs a number that the column can hold.'


def test_a_type_that_writes_sql_around_its_value_is_not_asked_for_the_cents():
    """PRD-F25: what such SQL makes of the value only the database knows, so the fraction goes as a float, as it did."""
    held = Table('dtb_test_tags', MetaData(), SQLColumn('id', Integer, primary_key=True), SQLColumn('n', WrittenCents))
    source: Any = Compiling(postgresql.asyncpg.dialect())
    asked = request('id', 'n', **criterion('n', '>', '1.25'))
    assert SQLTable(held, [Column('id'), Column('n')]).fetch_sync(asked, source).error is None
    assert 1.25 in source.values


class NoFractions(TypeDecorator[int]):
    """A whole number of the app's that takes no other."""

    impl = Integer
    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Dialect) -> int | None:
        if value is not None and (value != int(value) or value == 13):
            raise ValueError(f'not {value}')
        return value


def test_a_number_that_the_type_does_not_take_is_the_users_mistake(session: Session):
    """PRD-F9, PRD-F25: catches the request failing by the type's `ValueError`; a fraction is still compared as a
    number."""
    held = Table('dtb_test_tags', MetaData(), SQLColumn('id', Integer, primary_key=True), SQLColumn('n', NoFractions))
    held.create(session.connection())
    session.execute(held.insert(), [{'id': 1, 'n': 8}])
    table = SQLTable(held, [Column('id'), Column('n')])
    for asked in (criterion('n', '=', '13'), {'column_search': {'n': {'multi_values': ['8', '13']}}}):
        assert table.fetch_sync(request('id', 'n', **asked), session).errorCode == 'invalid_filter'
    assert ids(table.fetch_sync(request('id', 'n', **criterion('n', '>', '7.5')), session)) == [1]


class Exact(TypeDecorator[Decimal]):
    """An amount kept as it is, in a decimal of two places."""

    impl = Numeric(12, 2)
    cache_ok = True


@pytest.mark.parametrize('mode', ['sync', 'async'])
async def test_a_decimal_read_as_a_plain_one_is_compared_with_every_place(
    session: Session, async_session: AsyncSession, mode: str
):
    """PRD-F25: what docs/databases.md and the changelog say to write where asyncpg rounds a number for a type of the
    app's to the places of the column."""
    held = _table(Exact, autoincrement=False)
    stored = [{'id': key, 'n': Decimal(text)} for key, text in enumerate(('1.25', '1.26', '1.27'), 1)]
    rows = select(held.c.id, type_coerce(held.c.n, Numeric(12, 2)).label('n')).subquery()
    table = SQLTable(rows, [Column('id'), Column('n')])
    asked = {value: request('id', 'n', **criterion('n', *value.split())) for value in ('= 1.255', '> 1.255', '= 1.25')}
    if mode == 'sync':
        held.create(session.connection())
        session.execute(held.insert(), stored)
        found = {value: ids(table.fetch_sync(params, session)) for value, params in asked.items()}
    else:
        await (await async_session.connection()).run_sync(held.create)
        await async_session.execute(held.insert(), stored)
        found = {value: ids(await table.fetch(params, async_session)) for value, params in asked.items()}
    assert found == {'= 1.255': [], '> 1.255': [2, 3], '= 1.25': [1]}


class Thirds(TypeDecorator[Decimal]):
    """A number kept as a third of it, for which Python makes 28 digits."""

    impl = Numeric(18, 2)
    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Dialect) -> Decimal | None:
        return None if value is None else Decimal(value) / 3

    def process_result_value(self, value: Any, dialect: Dialect) -> Decimal | None:
        return None if value is None else Decimal(value) * 3


def test_a_number_that_the_type_makes_longer_is_answered_on_duckdb():
    """PRD-F25 on DuckDB in memory, which compares decimals of 38 digits in all: catches `> 5` refused for the digits of
    its third, and those digits cut, where a number equals one that it is not."""
    pytest.importorskip('duckdb_engine')
    engine = create_engine('duckdb:///:memory:')
    with Session(engine) as session:
        plain = _table(Numeric(18, 2), autoincrement=False)
        plain.create(session.connection())
        session.execute(plain.insert(), [{'id': 1, 'n': Decimal('1.66')}, {'id': 2, 'n': Decimal('1.67')}])
        table = SQLTable(_table(Thirds, autoincrement=False), [Column('id'), Column('n')])
        for condition, found in (('>', [2]), ('<', [1]), ('=', [])):
            asked = request('id', 'n', **criterion('n', condition, '5'))
            assert ids(table.fetch_sync(asked, session)) == found
    engine.dispose()


class WrittenExact(Exact):
    """An amount around which the type writes SQL."""

    cache_ok = True

    def bind_expression(self, bindparam: Any) -> Any:
        return func.abs(bindparam, type_=Numeric(12, 2))


@pytest.mark.parametrize('dialect', [mssql.dialect(), oracle.dialect()], ids=['mssql', 'oracle'])
def test_a_number_that_the_driver_does_not_send_is_refused_under_a_type_that_writes_sql(dialect: Dialect):
    """PRD-F25: catches 1e200 handed to a driver that refuses it, a failed request."""
    source: Any = Compiling(dialect)
    table = SQLTable(_table(WrittenExact), [Column('id'), Column('n')])
    assert table.fetch_sync(request('id', 'n', **criterion('n', '<', '1e200')), source).errorCode == 'invalid_number'
    for value in ('1.25', '1.25' + '0' * 40):
        assert table.fetch_sync(request('id', 'n', **criterion('n', '<', value)), source).error is None


class AtMostAHundred(TypeDecorator[int]):
    """Keeps a larger number as 100, and says nothing of how it is read."""

    impl = Integer
    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Dialect) -> int | None:
        return None if value is None else min(int(value), 100)


@pytest.mark.parametrize('value', ['150', '150.5'])
def test_a_number_is_looked_for_as_the_type_stores_it(session: Session, value: str):
    """PRD-F25: as SQLAlchemy sends the value of a comparison. Catches 150 looked for as it is, which no row holds."""
    held = Table(
        'dtb_test_tags', MetaData(), SQLColumn('id', Integer, primary_key=True), SQLColumn('n', AtMostAHundred)
    )
    held.create(session.connection())
    session.execute(held.insert(), [{'id': 1, 'n': 8}, {'id': 2, 'n': 150}])
    table = SQLTable(held, [Column('id'), Column('n')])
    assert ids(table.fetch_sync(request('id', 'n', **criterion('n', '=', value)), session)) == [2]


class FromOne(TypeDecorator[int]):
    """Takes whole numbers from one on, and says nothing of how they are read."""

    impl = Integer
    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Dialect) -> int | None:
        if value is not None and value <= 0:
            raise ValueError('not from one on')
        return None if value is None else int(value)


class Rank(TypeDecorator[int]):
    """Counts from nought what the app counts from one."""

    impl = Integer
    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Dialect) -> int | None:
        return None if value is None else round(value) - 1


class Debt(Cents):
    """An amount kept as cents below nought, by way of a float."""

    def process_bind_param(self, value: Any, dialect: Dialect) -> Any:
        return None if value is None else float(value) * -100

    def process_result_value(self, value: Any, dialect: Dialect) -> Decimal | None:
        return None if value is None else Decimal(value) / -100


class KnownPairs(TypeDecorator[int]):
    """Keeps two numbers as two others, and any other as none."""

    impl = Integer
    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Dialect) -> int | None:
        return {1: 10, 2: 20}.get(value)


@pytest.mark.parametrize(
    ('kind', 'rows', 'asked', 'found'),
    [
        (FromOne, [1, 2, 3], '> 0.5', [1, 2, 3]),
        (Rank, [6, 7, 8], '= 7.6', [2]),
        (Rank, [6, 7, 8], '< 7.6', [1]),
        (Debt, [-110, -111, -109], '= 1.1', [1]),
        (KnownPairs, [10, 20], '= 2.0', [2]),
        (KnownPairs, [10, 20], '= 8.0', []),
    ],
)
def test_a_number_is_compared_as_an_unusual_type_stores_it(
    session: Session, kind: Any, rows: list[int], asked: str, found: list[int]
):
    """PRD-F25: types that refuse some numbers, count from another one or turn the order round. Catches the number beside
    it found, an error of Python's own, and a number no row holds told as a mistake."""
    answer = _held(session, kind, Integer, rows).fetch_sync(
        request('id', 'n', **criterion('n', *asked.split())), session
    )
    assert (answer.errorCode, ids(answer)) == (None, found)


def test_of_two_values_that_no_row_can_hold_the_first_is_answered():
    """PRD-E3: a value that a type of the app's refuses and a text that is no UUID are mistakes of one step. Catches the
    second one named."""
    source: Any = Compiling(postgresql.dialect())
    keys = MetaData(), SQLColumn('id', Integer, primary_key=True), SQLColumn('n', BelowTen), SQLColumn('u', Uuid)
    table = SQLTable(Table('dtb_test_tags', *keys), [Column('id'), Column('n'), Column('u')])
    panes = {'n': {'0': '12'}, 'u': {'0': 'no uuid'}}
    assert '"n"' in (table.fetch_sync(request('id', 'n', 'u', searchPanes=panes), source).error or '')


def test_a_value_that_the_type_does_not_take_comes_after_a_number_out_of_range():
    """PRD-E3: of two mistakes in a request the one of the earlier step is answered, whichever is read first."""
    source: Any = Compiling(postgresql.dialect())
    table = SQLTable(_table(BelowTen), [Column('n'), Column('id')])
    not_taken = {'n': {'0': '12'}}
    for panes, code in ((not_taken, 'invalid_filter'), ({**not_taken, 'id': {'0': '9' * 30}}, 'invalid_number')):
        assert table.fetch_sync(request('n', 'id', searchPanes=panes), source).errorCode == code


class NotBelowZero(Cents):
    """Cents of a price, which is never below zero."""

    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Dialect) -> int | None:
        if value is not None and value < 0:
            raise ValueError(f'{value} is below zero')
        return super().process_bind_param(value, dialect)


class BelowTen(Cents):
    """Cents of a price, which is below ten."""

    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Dialect) -> int | None:
        if value is not None and value >= 10:
            raise ValueError(f'{value} is too much')
        return super().process_bind_param(value, dialect)


class UnitsAlone(Cents):
    """Cents of a price in whole units, which takes no fraction."""

    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Dialect) -> int | None:
        if value is not None and value != int(value):
            raise ValueError(f'{value} is no whole price')
        return super().process_bind_param(value, dialect)


@pytest.mark.parametrize('condition', ['=', '!=', '<', '>=', '>'])
@pytest.mark.parametrize(('kind', 'value'), [(BelowTen, '12.5'), (BelowTen, '12'), (UnitsAlone, '1.5')])
def test_a_number_beyond_those_that_a_converting_type_takes_is_the_users_mistake(kind: Any, value: str, condition: str):
    """PRD-F9, PRD-F25: catches 12.5 or 1.5 compared with the cents, a wrong answer without an error."""
    source: Any = Compiling(postgresql.dialect())
    table = SQLTable(_table(kind), [Column('id'), Column('n')])
    response = table.fetch_sync(request('id', 'n', **criterion('n', condition, value)), source)
    assert response.errorCode == 'invalid_filter'


@pytest.mark.parametrize('condition', ['=', '!=', '<', '>='])
def test_a_fraction_that_a_converting_type_does_not_take_is_the_users_mistake(condition: str):
    """PRD-F9, PRD-F25: catches the fraction compared with the cents, a wrong answer without an error."""
    held = Table('dtb_test_tags', MetaData(), SQLColumn('id', Integer, primary_key=True), SQLColumn('n', NotBelowZero))
    source: Any = Compiling(postgresql.dialect())
    table = SQLTable(held, [Column('id'), Column('n')])
    for value in ('-1.25', '-1'):
        response = table.fetch_sync(request('id', 'n', **criterion('n', condition, value)), source)
        assert response.errorCode == 'invalid_filter'
        assert '-1' not in str(response.error)


# -- moments ---


class Moment(TypeDecorator[datetime]):
    """SQLAlchemy's recipe: UTC in a column without a zone. It takes no moment without a zone."""

    impl = DateTime
    cache_ok = True
    without_a_zone: type[Exception] | None = TypeError
    zone = UTC

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None and self.without_a_zone is not None:
            raise self.without_a_zone('tzinfo is required')
        return value.astimezone(self.zone).replace(tzinfo=None)

    def process_result_value(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        return None if value is None else value.replace(tzinfo=self.zone)


class Disallowed(Moment):
    """As sqlalchemy-utc tells it."""

    cache_ok = True
    without_a_zone = ValueError


class Converted(Moment):
    """One that reads a moment without a zone in the process's own zone, without a word."""

    cache_ok = True
    without_a_zone = None


class InTokyo(Moment):
    """One that keeps, and shows, Tokyo's time."""

    cache_ok = True
    zone = timezone(timedelta(hours=9))


class OnlyWritten(Moment):
    """One that shows what is stored, without a zone."""

    cache_ok = True

    def process_result_value(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        return value


class Silent(Moment):
    """One that converts without a word and shows what is stored, without a zone."""

    cache_ok = True
    without_a_zone = None

    def process_result_value(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        return None if value is None else value.replace(fold=0)  # another object of the same time


class Spelled(Silent):
    """The same, which the table shows as a text."""

    cache_ok = True

    def process_result_value(self, value: Any, dialect: Dialect) -> Any:
        return None if value is None else value.isoformat()


class AsText(Moment):
    """One that this database keeps as a text of UTC."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def load_dialect_impl(self, dialect: Dialect) -> Any:
        return dialect.type_descriptor(String(40))

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> Any:
        return None if value is None else value.astimezone(UTC).isoformat()

    def process_result_value(self, value: Any, dialect: Dialect) -> datetime | None:
        return None if value is None else datetime.fromisoformat(value)


class AsSeconds(Moment):
    """One that this database keeps as the seconds since 1970."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def load_dialect_impl(self, dialect: Dialect) -> Any:
        return dialect.type_descriptor(BigInteger())

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> Any:
        return None if value is None else int(value.timestamp())

    def process_result_value(self, value: Any, dialect: Dialect) -> datetime | None:
        return None if value is None else datetime.fromtimestamp(value, UTC)


class AsPlainSeconds(AsSeconds):
    """The same of a moment without a zone."""

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> Any:
        return None if value is None else timegm(value.timetuple())


class AsTextOfUtc(AsText):
    """The same text, by a type that has no zone in its name and raises for a moment without one."""

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> Any:
        if value is not None and value.tzinfo is None:
            raise TypeError('tzinfo is required')
        return super().process_bind_param(value, dialect)


class AsSecondsOfUtc(AsSeconds):
    """The same seconds, by a type that has no zone in its name and raises for a moment without one."""

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> Any:
        if value is not None and value.tzinfo is None:
            raise TypeError('tzinfo is required')
        return super().process_bind_param(value, dialect)


@pytest.mark.parametrize('kind', [AsText, AsTextOfUtc, AsSeconds, AsSecondsOfUtc, AsPlainSeconds])
def test_a_day_is_given_as_a_moment_to_a_type_that_this_database_keeps_as_something_else(session: Session, kind: Any):
    """PRD-F21, on SQLite, whose types take any value: catches the bare day given to the type, for which the request
    fails."""
    if session.get_bind().dialect.name != 'sqlite':
        pytest.skip('a text and a number are compared with no TIMESTAMP elsewhere')
    held = _table(kind)
    held.create(session.connection())
    rows = [None if moment is None else moment.replace(tzinfo=UTC) for moment in STORED]
    session.execute(held.insert(), [{'id': key, 'n': moment} for key, moment in enumerate(rows, 1)])
    table = SQLTable(held, [Column('id'), Column('n', type='date')])
    for condition, day, found in (('=', '2024-03-05', [1, 2]), ('>', '2024-03-05', [3]), ('<=', '2024-03-05', [1, 2])):
        assert ids(table.fetch_sync(request('id', 'n', **criterion('n', condition, day)), session)) == found


class ChosenHere(Silent):
    """`Silent`, over a moment that is chosen for the database, and a new one each time it is asked."""

    cache_ok = True

    def load_dialect_impl(self, dialect: Dialect) -> Any:
        return dialect.type_descriptor(DateTime())


class InHavana(Moment):
    """One that keeps the time of Havana and does not say so. There the clock jumps from 0:00 to 1:00 on 10 March 2024."""

    cache_ok = True
    zone = ZoneInfo('America/Havana')

    def process_result_value(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        return value


class HoursLater(Moment):
    """One that keeps a time two hours before the one that the table shows."""

    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        return None if value is None else value - timedelta(hours=2)

    def process_result_value(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        return None if value is None else value + timedelta(hours=2)


def test_a_moment_that_the_table_shows_moved_is_found_by_the_day_shown(session: Session):
    """PRD-F21: the third row is stored at 2:00 and shown at 4:00, the second at 23:59:59 and shown on the next day.
    Catches the type passed over."""
    table = _moments(session, HoursLater)
    assert ids(table.fetch_sync(request('id', 'v', **criterion('v', '=', '2024-03-05')), session)) == [1]
    assert ids(table.fetch_sync(request('id', 'v', **criterion('v', '=', '2024-03-06')), session)) == [2, 3]


class HoursBefore(Moment):
    """One that keeps a time two hours after the one that the table shows."""

    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        return None if value is None else value + timedelta(hours=2)

    def process_result_value(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        return None if value is None else value - timedelta(hours=2)


def test_a_moment_that_the_table_shows_earlier_is_found_by_the_day_shown(session: Session):
    """PRD-F21: the first row is stored at 0:00 and shown on the day before."""
    table = _moments(session, HoursBefore)
    assert ids(table.fetch_sync(request('id', 'v', **criterion('v', '=', '2024-03-04')), session)) == [1]
    assert ids(table.fetch_sync(request('id', 'v', **criterion('v', '=', '2024-03-05')), session)) == [2]
    assert ids(table.fetch_sync(request('id', 'v', **criterion('v', '=', '2024-03-06')), session)) == [3]


class WrittenMoment(TypeDecorator[datetime]):
    """One around whose value the type writes SQL."""

    impl = DateTime
    cache_ok = True

    def bind_expression(self, bindparam: Any) -> Any:
        return func.date_trunc('hour', bindparam)


def test_the_sql_that_a_type_writes_around_a_moment_stands_around_the_midnight():
    """PRD-F21: only the database knows what such SQL makes of it. Catches the type passed over."""
    source: Any = Compiling(postgresql.dialect())
    table = SQLTable(_table(WrittenMoment), [Column('id'), Column('n')])
    assert table.fetch_sync(request('id', 'n', **criterion('n', '>=', '2024-03-05')), source).error is None
    assert any('date_trunc' in statement for statement in source.statements)


class OnlyRead(Moment):
    """One that adds the zone as it reads, and stores what it is given."""

    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        if value is not None and value.tzinfo is not None:
            raise TypeError('store it without a zone')
        return value


#: As stored: the first and the last second of a day, a moment of the next one, and none
STORED = (datetime(2024, 3, 5), datetime(2024, 3, 5, 23, 59, 59), datetime(2024, 3, 6, 2), None)


def _moments(session: Session, kind: Any) -> SQLTable:
    """The rows 1 to 4 hold STORED, each written past the type."""
    plain = Table('dtb_test_tags', MetaData(), SQLColumn('id', Integer, primary_key=True), SQLColumn('v', DateTime))
    plain.create(session.connection())
    session.execute(plain.insert(), [{'id': key, 'v': moment} for key, moment in enumerate(STORED, 1)])
    held = Table('dtb_test_tags', MetaData(), SQLColumn('id', Integer, primary_key=True), SQLColumn('v', kind))
    assert session.scalar(select(func.count(held.c.v))) == 3
    return SQLTable(held, [Column('id'), Column('v')])


@pytest.mark.parametrize(
    ('process', 'kind'),
    [
        ('America/Los_Angeles', Moment),
        ('America/Los_Angeles', Disallowed),
        ('America/Los_Angeles', InTokyo),
        ('America/Los_Angeles', OnlyWritten),
        ('America/Los_Angeles', InHavana),
        ('America/Los_Angeles', OnlyRead),
        ('UTC', Converted),
        ('UTC', Silent),
        ('UTC', Spelled),
        ('UTC', ChosenHere),
    ],
)
def test_a_day_on_a_moment_kept_without_its_zone_is_the_day_the_table_shows(
    session: Session, monkeypatch: pytest.MonkeyPatch, process: str, kind: Any
):
    """PRD-F21: catches the day's midnight handed over without a zone to a type that raises for it, as SQLAlchemy's own
    recipe does, and one of the process's zone for such a type. Another type reads it itself, `Converted` and those
    after it in the zone of the process, which the guide says to keep at UTC then."""
    monkeypatch.setenv('TZ', process)
    time.tzset()
    try:
        _days_are_found(session, _moments(session, kind))
    finally:
        monkeypatch.undo()
        time.tzset()


class InBerlin(TypeDecorator[datetime]):
    """One that takes a moment without a zone for Berlin's time, keeps UTC and shows Berlin's time with its zone."""

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        return (value if value.tzinfo else value.replace(tzinfo=BERLIN)).astimezone(UTC).replace(tzinfo=None)

    def process_result_value(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        return None if value is None else value.replace(tzinfo=UTC).astimezone(BERLIN)


BERLIN = ZoneInfo('Europe/Berlin')


def test_a_type_that_takes_a_moment_without_a_zone_says_which_midnight_begins_the_day(session: Session):
    """PRD-F21: the second row is stored at 23:59:59 and shown at 0:59:59 on the next day. Catches the midnight as
    stored given in place of the type's, which finds a row of the next day and leaves one out: 2.8.2 was right."""
    table = _moments(session, InBerlin)
    for day, found in (('2024-03-05', [1]), ('2024-03-06', [2, 3])):
        assert ids(table.fetch_sync(request('id', 'v', **criterion('v', '=', day)), session)) == found


class ZonedOnPostgresql(InBerlin):
    """`InBerlin` over a moment that PostgreSQL keeps with its zone."""

    cache_ok = True

    def load_dialect_impl(self, dialect: Dialect) -> Any:
        return dialect.type_descriptor(DateTime(timezone=dialect.name == 'postgresql'))


class ZonedAndRaising(Moment):
    """The recipe over a moment that PostgreSQL keeps with its zone."""

    cache_ok = True

    def load_dialect_impl(self, dialect: Dialect) -> Any:
        return dialect.type_descriptor(DateTime(timezone=dialect.name == 'postgresql'))


class ZonedAlone(Moment):
    """A moment with a zone by its name, in Tokyo's time, that this database keeps without one."""

    impl = DateTime(timezone=True)
    cache_ok = True
    zone = timezone(timedelta(hours=9))

    def load_dialect_impl(self, dialect: Dialect) -> Any:
        return dialect.type_descriptor(DateTime())


class NoMoment(Moment):
    """One that stores nothing for a moment without a zone."""

    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        return None if value is None or value.tzinfo is None else value.astimezone(UTC).replace(tzinfo=None)


@pytest.mark.parametrize(
    ('kind', 'given'),
    [
        pytest.param(ZonedOnPostgresql, datetime(2024, 3, 5), id='it takes a moment without a zone'),
        pytest.param(ZonedAndRaising, datetime(2024, 3, 5, tzinfo=UTC), id='it raises for one'),
        pytest.param(ZonedAlone, datetime(2024, 3, 5, tzinfo=UTC), id='with a zone by its name'),
        pytest.param(NoMoment, datetime(2024, 3, 5), id='it makes nothing of one'),
    ],
)
def test_the_midnight_a_type_is_given_is_that_of_the_release_before(kind: Any, given: datetime):
    """PRD-F21: what 2.8.2 gave, but for the type that raised. Catches a day moved in a patch release where what the
    type is over and what the database keeps differ by the zone, and a type that makes nothing taken for one that
    raises."""
    source: Any = Compiling(postgresql.dialect())
    table = SQLTable(_table(kind), [Column('id'), Column('n')])
    assert table.fetch_sync(request('id', 'n', **criterion('n', '>=', '2024-03-05')), source).error is None
    moments = [value for value in source.values if isinstance(value, datetime)]
    assert {(value, value.tzinfo) for value in moments} == {(given, given.tzinfo)}


def test_a_day_whose_midnight_the_types_zone_leaves_out_begins_where_it_is_stored(session: Session):
    """PRD-F21: catches the bound moved to 23:00 of the day before, or to a midnight of UTC."""
    plain = Table('dtb_test_tags', MetaData(), SQLColumn('id', Integer, primary_key=True), SQLColumn('v', DateTime))
    plain.create(session.connection())
    stored = [
        datetime(2024, 3, 9, 23, 30),
        datetime(2024, 3, 10, 1),
        datetime(2024, 3, 10, 23),
        datetime(2024, 3, 11, 1),
    ]
    session.execute(plain.insert(), [{'id': key, 'v': moment} for key, moment in enumerate(stored, 1)])
    held = Table('dtb_test_tags', MetaData(), SQLColumn('id', Integer, primary_key=True), SQLColumn('v', InHavana))
    table = SQLTable(held, [Column('id'), Column('v')])
    assert ids(table.fetch_sync(request('id', 'v', **criterion('v', '=', '2024-03-10')), session)) == [2, 3]


def _days_are_found(session: Session, table: SQLTable) -> None:
    for condition, days, found in (
        ('=', ['2024-03-05'], [1, 2]),
        ('!=', ['2024-03-05'], [3, 4]),
        ('>', ['2024-03-05'], [3]),
        ('<=', ['2024-03-05'], [1, 2]),
        ('between', ['2024-03-06', '2024-03-07'], [3]),
    ):
        asked = request('id', 'v', **criterion('v', condition, *days))
        assert (condition, ids(table.fetch_sync(asked, session))) == (condition, found)
    listed = request('id', 'v', column_search={'v': {'multi_values': ['2024-03-06', '2024-03-04']}})
    assert ids(table.fetch_sync(listed, session)) == [3]
    assert ids(table.fetch_sync(request('id', 'v', column_search={'v': {'value': '2024-03-05'}}), session)) == [1, 2]


class NoSunday(TypeDecorator[date]):
    """A day of the app's that is no Sunday."""

    impl = Date
    cache_ok = True

    def process_bind_param(self, value: date | None, dialect: Dialect) -> date | None:
        if value is not None and value.weekday() == 6:
            raise ValueError('a Sunday')
        return value


@pytest.mark.parametrize(
    'asked', [criterion('v', '>=', '2024-03-10'), {'column_search': {'v': {'multi_values': ['2024-03-10']}}}]
)
def test_a_day_that_the_type_does_not_take_is_the_users_mistake(asked: dict[str, Any]):
    """PRD-F9, PRD-F21: catches the request failing by the type's `ValueError`."""
    held = Table('dtb_test_tags', MetaData(), SQLColumn('id', Integer, primary_key=True), SQLColumn('v', NoSunday))
    source: Any = Compiling(postgresql.dialect())
    response = SQLTable(held, [Column('id'), Column('v')]).fetch_sync(request('id', 'v', **asked), source)
    assert response.errorCode == 'invalid_filter'
    assert 'Sunday' not in str(response.error)


# -- values shown ---


class YesNo(TypeDecorator[bool]):
    """A flag kept as a letter."""

    impl = String(1)
    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Dialect) -> str | None:
        return None if value is None else 'Y' if value else 'N'

    def process_result_value(self, value: str | None, dialect: Dialect) -> bool | None:
        return None if value is None else value == 'Y'


class YesNoAsShown(YesNo):
    """The guide's, which takes the text that the table shows."""

    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Dialect) -> str | None:
        return None if value is None else 'Y' if value in (True, 'true') else 'N'


class Size(StrEnum):
    SMALL = 'small'
    LARGE = 'large'


class Sized(TypeDecorator[Size]):
    """The guide's way for an enum of the app's."""

    impl = String(10)
    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Dialect) -> str | None:
        return None if value is None else Size(value).value

    def process_result_value(self, value: str | None, dialect: Dialect) -> Size | None:
        return None if value is None else Size(value)


class Shade(Enum):
    DARK = 'dark'
    PALE = 'pale'


OF_SQLALCHEMY = SQLEnum(Shade, native_enum=False, length=10, values_callable=lambda kind: [each.value for each in kind])


@pytest.mark.parametrize(
    ('kind', 'stored', 'shown'),
    [
        pytest.param(YesNoAsShown, ['Y', 'N', 'N'], {'true': [1], 'false': [2, 3]}, id='that takes the text shown'),
        pytest.param(Sized, ['small', 'large', 'large'], {'small': [1], 'large': [2, 3]}, id='an enum of texts'),
        pytest.param(OF_SQLALCHEMY, ['dark', 'pale', 'pale'], {'dark': [1], 'pale': [2, 3]}, id="SQLAlchemy's enum"),
    ],
)
def test_a_pick_finds_the_rows_that_its_list_counts_on_a_type_of_the_apps(
    session: Session, kind: Any, stored: list[str], shown: dict[str, list[int]]
):
    """PRD-R8: catches an entry whose pick finds other rows than it counts, by the ways that the guide gives."""
    table = _held(session, kind, String(10), stored, options=True)
    panes = {'cascade': False, 'viewCount': True, 'viewTotal': False}
    answer = table.fetch_sync(request('id', 'n', searchPanes_options=panes), session)
    assert answer.searchPanes is not None
    assert {entry.value: entry.total for entry in answer.searchPanes.options['n']} == {
        value: len(found) for value, found in shown.items()
    }
    for value, found in shown.items():
        assert ids(table.fetch_sync(request('id', 'n', searchPanes={'n': [value]}), session)) == found
