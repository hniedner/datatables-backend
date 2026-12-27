"""Filters on a column whose type is the app's own (a `TypeDecorator`) and stores another value than it shows: an amount
as whole cents, a moment of UTC without its zone. The user asks for what the table shows."""

from __future__ import annotations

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
from sqlalchemy import Float
from sqlalchemy import Integer
from sqlalchemy import MetaData
from sqlalchemy import Numeric
from sqlalchemy import String
from sqlalchemy import Table
from sqlalchemy import create_engine
from sqlalchemy import func
from sqlalchemy import select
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


class Quantized(Exact):
    """The same, which takes a `Decimal` alone, as `quantize` does."""

    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Dialect) -> Decimal | None:
        return None if value is None else value.quantize(Decimal('0.001'))


@pytest.mark.parametrize('mode', ['sync', 'async'])
@pytest.mark.parametrize('kind', [Exact, Quantized])
async def test_a_number_is_not_rounded_to_the_places_of_the_type(
    session: Session, async_session: AsyncSession, mode: str, kind: Any
):
    """PRD-F25: catches asyncpg's cast of the number to NUMERIC(12, 2), which makes 1.26 of 1.255, and a whole number
    sent as an `int` to a type that takes a `Decimal`."""
    wrong = {}
    if mode == 'sync':
        table = _held(session, kind, Numeric(12, 2), AMOUNTS)
    else:
        table = await async_session.run_sync(_held, kind, Numeric(12, 2), AMOUNTS)
    for condition, compare in MEANT.items():
        for value in ('1', '1.25', '1.255', '1.264'):
            asked = request('id', 'n', **criterion('n', condition, value))
            answer = table.fetch_sync(asked, session) if mode == 'sync' else await table.fetch(asked, async_session)
            right = [key for key, held in enumerate(AMOUNTS, 1) if compare(held, Decimal(value))]
            if ids(answer) != right:
                wrong[f'{condition} {value}'] = (ids(answer), right)
    assert wrong == {}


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
    its third."""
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
        long = request('id', 'n', **criterion('n', '>', '1' * 60))
        assert table.fetch_sync(long, session).errorCode == 'invalid_number'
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
    assert table.fetch_sync(request('id', 'n', **criterion('n', '<', '1.25')), source).error is None


class NotBelowZero(Cents):
    """Cents of a price, which is never below zero."""

    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Dialect) -> int | None:
        if value is not None and value < 0:
            raise ValueError(f'{value} is below zero')
        return super().process_bind_param(value, dialect)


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
        return value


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


@pytest.mark.parametrize('kind', [AsText, AsSeconds])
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


class LeavesTheZone(Moment):
    """One that converts to UTC and leaves the zone on, which the column drops."""

    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        return None if value is None else value.astimezone(UTC)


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
    'kind', [Moment, Disallowed, Converted, InTokyo, OnlyWritten, Silent, ChosenHere, InHavana, LeavesTheZone, OnlyRead]
)
def test_a_day_on_a_moment_kept_without_its_zone_is_the_day_the_table_shows(
    session: Session, monkeypatch: pytest.MonkeyPatch, kind: Any
):
    """PRD-F21: catches the day's midnight handed over without a zone, for which SQLAlchemy's own recipe raises and
    another type moves the day by the process's zone, a wrong answer without an error."""
    monkeypatch.setenv('TZ', 'America/Los_Angeles')
    time.tzset()
    try:
        _days_are_found(session, _moments(session, kind))
    finally:
        monkeypatch.undo()
        time.tzset()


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
