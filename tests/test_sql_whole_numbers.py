"""Whole numbers past 32 bits on the SQL backend through the public API (PRD-F25), on the helpers of
tests/test_sql.py."""

from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import BigInteger
from sqlalchemy import Column as SQLColumn
from sqlalchemy import Integer
from sqlalchemy import MetaData
from sqlalchemy import SmallInteger
from sqlalchemy import Table
from sqlalchemy import cast
from sqlalchemy import func
from sqlalchemy import select
from sqlalchemy.dialects import postgresql
from sqlalchemy.engine import Dialect
from sqlalchemy.orm import Session
from sqlalchemy.types import TypeDecorator

from datatables_backend import Column
from datatables_backend.sqlalchemy import SQLTable

from .conftest import criterion
from .conftest import request
from .test_sql import WORDED
from .test_sql import Compiling
from .test_sql import ids
from .test_sql import numbers_table
from .test_sql import refused
from .test_sql import worded


@pytest.mark.parametrize(
    ('body', 'text'),
    [
        (
            criterion('age', '>', '40000'),  # one bound, so it is not told that each of its values must be a number
            'The filter on "age" needs a number between -32768 and 32767.',
        ),
        (
            criterion('age', '=', '32768'),
            'The filter on "age" needs a number between -32768 and 32767.',
        ),
        (
            criterion('age', '=', '-32769'),
            'The filter on "age" needs a number between -32768 and 32767.',
        ),
        (
            criterion('id', '=', '-2147483649'),
            'The filter on "id" needs a number between -2147483648 and 2147483647.',
        ),
        (
            criterion('id', '=', '2147483648'),
            'The filter on "id" needs a number between -2147483648 and 2147483647.',
        ),
        (
            {'column_search': {'age': {'multi_values': ['7', '70000']}}},
            'Each value in the filter on "age" must be a number between -32768 and 32767.',
        ),
        (
            criterion('age', 'between', '1', '70000'),
            'Each value in the filter on "age" must be a number between -32768 and 32767.',
        ),
    ],
)
def test_a_number_outside_the_width_an_integer_column_declares_is_told_its_bounds(body: dict[str, Any], text: str):
    """SPEC-E4.9, SPEC-E4.26: the bounds are those of the column's own 16 or 32 bits, in the list form for a list and
    for the two of a `between`. Asked of PostgreSQL's dialect, as SQLite holds 64 bits in each (the test below)."""
    source: Any = Compiling(postgresql.dialect())
    assert refused(worded.fetch_sync(request(*WORDED, **body), source), 'invalid_number') == text


class Thousandths(TypeDecorator[int]):
    """A whole number held in thousandths."""

    impl = Integer
    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Dialect) -> Any:
        return None if value is None else value * 1000

    def process_result_value(self, value: Any, dialect: Dialect) -> Any:
        return None if value is None else value // 1000


def _sizes(session: Session) -> SQLTable:
    """Three folders with the sum of their files' sizes, the last two past 32 bits, and a count."""
    files = Table(
        'dtb_test_tags',
        MetaData(),
        SQLColumn('id', Integer, primary_key=True),
        SQLColumn('folder', Integer),
        SQLColumn('size', Integer),
    )
    files.create(session.connection())
    sizes = [(1, 7), (2, 2_000_000_000), (2, 2_000_000_000), (3, 2_000_000_000), (3, 2_000_000_000), (3, 1)]
    rows = [{'id': key, 'folder': folder, 'size': size} for key, (folder, size) in enumerate(sizes, 1)]
    session.execute(files.insert(), rows)
    total: Any = func.sum(files.c.size)  # an Integer to SQLAlchemy
    if session.get_bind().dialect.name == 'mssql':  # whose sum of an INT is an INT, and fails past 32 bits
        total = func.sum(cast(files.c.size, BigInteger), type_=Integer)
    summed = select(files.c.folder.label('id'), total.label('size')).group_by(files.c.folder).subquery()
    return SQLTable(summed, [Column('id'), Column('size', options=True)], unique_key='id')


@pytest.mark.parametrize(
    ('condition', 'values', 'expected'),
    [
        ('=', ['4000000000'], [2]),
        ('!=', ['4000000000'], [1, 3]),
        ('>', ['4000000000'], [3]),
        ('<', ['4000000001'], [1, 2]),
        ('<', ['4000000000.5'], [1, 2]),
        ('between', ['8', '4000000000'], [2]),
    ],
)
def test_a_sum_past_32_bits_is_filtered_by_the_number_it_shows(
    session: Session, condition: str, values: list[str], expected: list[int]
):
    """PRD-F25: SQLAlchemy types the sum of an `Integer` as an `Integer`, and every database gives it more bits. Catches
    a filter on a number the cell shows refused as out of range, and one that a driver casts to 32 bits."""
    response = _sizes(session).fetch_sync(request('id', 'size', **criterion('size', condition, *values)), session)
    assert (response.errorCode, sorted(ids(response))) == (None, expected)


def test_every_option_of_a_sum_finds_its_rows(session: Session):
    """PRD-F47, PRD-F25: catches an option the library lists itself and then refuses, as one of several too."""
    table = _sizes(session)
    answer = table.fetch_sync(request('id', 'size', searchPanes_options={'cascade': False}), session).to_dict()
    values = [str(option['value']) for option in answer['searchPanes']['options']['size']]
    assert sorted(values) == ['4000000000', '4000000001', '7']
    chosen = request('id', 'size', searchPanes={'size': {str(place): value for place, value in enumerate(values)}})
    assert sorted(ids(table.fetch_sync(chosen, session))) == [1, 2, 3]


def test_a_sum_is_refused_past_64_bits(session: Session):
    """PRD-F25, PRD-E2: catches a number no driver binds sent to the database."""
    asked = request('id', 'size', **criterion('size', '<', str(2**63)))
    assert str(2**63 - 1) in refused(_sizes(session).fetch_sync(asked, session), 'invalid_number')


@pytest.mark.parametrize(
    ('sql_type', 'shown'),
    [(Integer(), '3000000000'), (SmallInteger(), '3000000000'), (Thousandths(), '3000000')],
    ids=['integer', 'small', 'decorated'],
)
def test_sqlite_holds_64_bits_in_every_integer_column(tmp_path: Path, sql_type: Any, shown: str):
    """PRD-F25: SQLite's integers hold 64 bits whatever the column declares, so a filter on a number the cell shows is
    answered. Catches the declared width asked, through a type of the app's too."""
    engine, numbers = numbers_table(tmp_path, sql_type, [3_000_000_000, 7000], stored_type=Integer)
    table = SQLTable(numbers, [Column('id'), Column('n', type='number')])
    with Session(engine) as database_session:
        answers = [
            table.fetch_sync(request('id', 'n', **criterion('n', condition, shown)), database_session)
            for condition in ('=', '<', '>=')
        ]
    engine.dispose()
    assert [(each.errorCode, ids(each)) for each in answers] == [(None, [1]), (None, [2]), (None, [1])]
