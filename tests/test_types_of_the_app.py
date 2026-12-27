"""Filters on a column whose type is the app's own (a `TypeDecorator`) and stores another value than it shows: an amount
as whole cents, a moment of UTC without its zone. The user asks for what the table shows."""

from __future__ import annotations

from datetime import UTC
from datetime import date
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from decimal import Decimal
from typing import TYPE_CHECKING
from typing import Any

import pytest
from sqlalchemy import Column as SQLColumn
from sqlalchemy import Date
from sqlalchemy import DateTime
from sqlalchemy import Integer
from sqlalchemy import MetaData
from sqlalchemy import Table
from sqlalchemy import func
from sqlalchemy import select
from sqlalchemy.dialects import postgresql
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
    from sqlalchemy.orm import Session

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


class AmountOverCents(TypeDecorator[Decimal]):
    """A type of the app's over `Cents`: the integer is two steps away."""

    impl = Cents
    cache_ok = True


class WrittenCents(Cents):
    """The same, around whose value the type writes SQL."""

    cache_ok = True

    def bind_expression(self, bindparam: Any) -> Any:
        return func.abs(bindparam, type_=Integer)


AMOUNTS = (Decimal('0.1'), Decimal('0.99'), Decimal(1), Decimal('1.25'), Decimal('1.26'), Decimal(2), Decimal('-1.25'))


def _amounts(session: Session, kind: Any) -> SQLTable:
    """The rows 1 to 7 hold AMOUNTS."""
    held = Table('dtb_test_tags', MetaData(), SQLColumn('id', Integer, primary_key=True), SQLColumn('n', kind))
    held.create(session.connection())
    session.execute(held.insert(), [{'id': key, 'n': amount} for key, amount in enumerate(AMOUNTS, 1)])
    return SQLTable(held, [Column('id'), Column('n', options=True)])


@pytest.mark.parametrize('kind', [Cents, CutCents, FloatCents, LooseCents, AmountOverCents])
def test_a_filter_on_an_amount_kept_as_cents_finds_what_the_table_shows(session: Session, kind: Any):
    """PRD-F25: catches a fraction compared with the stored cents, where `> 1.25` finds every row and `= 1.25` none,
    beside `> 1` that is right; and one between two cents, as 1.255, taken for the cent the type rounds or cuts it to."""
    table = _amounts(session, kind)
    asked = [Decimal(text) for text in ('0.1', '0.985', '1', '1.0', '1.25', '1.251', '1.255', '1.259', '2.5', '-1.255')]
    meant = {
        '=': lambda held, value: held == value,
        '!=': lambda held, value: held != value,
        '<': lambda held, value: held < value,
        '<=': lambda held, value: held <= value,
        '>': lambda held, value: held > value,
        '>=': lambda held, value: held >= value,
    }
    wrong = {}
    for condition, compare in meant.items():
        for value in asked:
            right = [key for key, held in enumerate(AMOUNTS, 1) if compare(held, value)]
            found = ids(table.fetch_sync(request('id', 'n', **criterion('n', condition, str(value))), session))
            if found != right:
                wrong[f'{condition} {value}'] = (found, right)
    assert wrong == {}
    between = request('id', 'n', **criterion('n', 'between', '0.985', '1.255'))
    assert ids(table.fetch_sync(between, session)) == [2, 3, 4]
    listed = request('id', 'n', column_search={'n': {'multi_values': ['1.25', '1.255', '2']}})
    assert ids(table.fetch_sync(listed, session)) == [4, 6]


def test_every_amount_of_the_pane_finds_its_rows(session: Session):
    """PRD-F47: catches an option the library lists itself and then finds no row for."""
    table = _amounts(session, Cents)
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


@pytest.mark.parametrize('kind', [Moment, Disallowed, Converted, InTokyo, OnlyWritten, OnlyRead])
def test_a_day_on_a_moment_kept_without_its_zone_is_the_day_the_table_shows(session: Session, kind: Any):
    """PRD-F21: catches the day's midnight handed over without a zone, for which SQLAlchemy's own recipe raises and
    another type moves the day by the process's zone, a wrong answer without an error."""
    table = _moments(session, kind)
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
