"""docs/other-databases.md's blocks run as written: `SQLTable` and the page's check of a database on a SQLAlchemy dialect
the library does not list, and the answer from a Python list beside `SQLTable`'s over the same rows.

The dialect is SQLite's own under another name, so it needs no server and the library sends it the general form of every
statement, where SQLite gets forms of its own."""

import logging
from pathlib import Path
import re
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy import event
from sqlalchemy.dialects import registry
from sqlalchemy.dialects.sqlite.pysqlite import SQLiteDialect_pysqlite
from sqlalchemy.exc import OperationalError

from datatables_backend import Column
from datatables_backend import parse_request
from datatables_backend._sqlalchemy import running
from datatables_backend.sqlalchemy import SQLTable

PAGE = (Path(__file__).parents[1] / 'docs' / 'other-databases.md').read_text(encoding='utf-8')
ROUTE, CHECK, LIST = re.findall(r'```python\n(.*?)```', PAGE, re.DOTALL)
COLUMNS = [{'data': name, 'searchable': True, 'orderable': True} for name in ('id', 'name', 'people')]


class UnlistedDialect(SQLiteDialect_pysqlite):
    """SQLite's dialect under a name the library does not know."""

    name = 'dtb_unlisted'
    supports_statement_cache = True


registry.register('dtb_unlisted', __name__, 'UnlistedDialect')


def run(block: str, **names: Any) -> dict[str, Any]:
    """The names a block of the page defines, run with ``names`` supplied."""
    scope: dict[str, Any] = {'__name__': 'page', **names}
    exec(compile(block, 'docs/other-databases.md', 'exec'), scope)  # noqa: S102
    return scope


def request(**body: Any) -> dict[str, Any]:
    return {'draw': 3, 'start': 0, 'length': 10, 'columns': COLUMNS, **body}


def cities_table(engine: sa.Engine, rows: list[dict[str, Any]]) -> sa.Table:
    """The page's cities as a table that holds ``rows``."""
    cities = sa.Table(
        'cities',
        sa.MetaData(),
        sa.Column('id', sa.Integer, primary_key=True),
        sa.Column('name', sa.String(20)),
        sa.Column('people', sa.Integer),
    )
    cities.create(engine)
    with engine.begin() as connection:
        connection.execute(cities.insert(), rows)
    return cities


def test_a_table_on_an_unlisted_dialect_answers_and_warns_once(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
):
    """PRD-A14: the page's first block on the unlisted dialect searches, orders with NULL lowest and pages, and two
    answers log one warning that names the dialect. Catches a table that refuses a dialect it does not know."""
    monkeypatch.setattr(running, '_untested_logged', set())
    url = f'dtb_unlisted:///{tmp_path / "cities.db"}'
    engine = sa.create_engine(url)
    cities = cities_table(engine, run(LIST)['CITIES'])
    scope = run(ROUTE, DATABASE_URL=url, cities_table=cities)
    with caplog.at_level(logging.WARNING, logger='datatables_backend'):
        ordered = scope['cities_answer'](request(order=[{'column': 2, 'dir': 'asc'}], length=2))
        searched = scope['cities_answer'](request(search={'value': 'OSL'}))
    assert [row['name'] for row in ordered['data']] == ['Bergen', 'Porto']
    assert (ordered['recordsTotal'], ordered['recordsFiltered']) == (4, 4)
    assert [row['name'] for row in searched['data']] == ['Oslo']
    (warning,) = caplog.messages
    assert warning.startswith("datatables_untested_backend: the SQL dialect 'dtb_unlisted' with the driver 'pysqlite'")
    scope['engine'].dispose()
    engine.dispose()


@pytest.mark.parametrize(
    ('dialect', 'expected'),
    [
        ('sqlite', {'a search ignores case beyond ASCII': [], 'a decimal is found with its last zero': []}),
        (
            'dtb_unlisted',
            {
                'a search ignores case beyond ASCII': [],
                'a decimal is found with its last zero': [],
                'a time of day is not searched': [1],
            },
        ),
    ],
)
def test_the_check_of_a_database_names_the_rules_it_does_not_keep(
    tmp_path: Path, dialect: str, expected: dict[str, list[int]]
):
    """The page's script finds SQLite's two known differences, and a third where the same database gets the general form
    of a day's text, whose length SQLite does not enforce. It leaves no table behind. Catches a script that reports a
    rule that is kept, or misses one that is not."""
    engine = sa.create_engine(f'{dialect}:///{tmp_path / "check.db"}')
    assert run(CHECK)['differences'](engine) == expected
    assert sa.inspect(engine).get_table_names() == []
    engine.dispose()


def test_the_check_reports_a_statement_the_database_refuses_and_goes_on(tmp_path: Path):
    """A dialect whose SQL the database cannot read, as the page tells of chDB, is reported rule by rule and not raised:
    here every statement with a `LIKE` is broken. Catches a script that stops at the first error."""
    engine = sa.create_engine(f'sqlite:///{tmp_path / "check.db"}')

    @event.listens_for(engine, 'before_cursor_execute', retval=True)
    def broken(_connection: Any, _cursor: Any, statement: str, parameters: Any, *_: Any) -> tuple[str, Any]:
        return statement.replace('ESCAPE', 'ESCAPE ESCAPE'), parameters

    found = run(CHECK)['differences'](engine)
    assert len(found) == 9
    assert all(answer.startswith('OperationalError: ') and '\n' not in answer for answer in found.values())
    engine.dispose()


def test_the_check_names_a_database_that_takes_no_escaped_bracket(tmp_path: Path):
    """A `[` is sent escaped, which a database that allows an escape before `%`, `_` and the escape alone refuses: only a
    search that holds one fails there. Catches a script that never sends a `[`, and so finds nothing wrong."""
    engine = sa.create_engine(f'sqlite:///{tmp_path / "check.db"}')

    @event.listens_for(engine, 'before_cursor_execute')
    def strict(_connection: Any, _cursor: Any, _statement: str, parameters: Any, *_: Any) -> None:
        if '\\[' in str(parameters):
            raise ValueError('an escape before another character')

    found = run(CHECK)['differences'](engine)
    assert found['a [ is searched as itself'] == 'ValueError: an escape before another character'
    assert len(found) == 3  # and SQLite's own two
    engine.dispose()


def test_the_check_still_reports_where_its_table_cannot_be_dropped(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    """A dialect that fails on `DROP TABLE` loses nothing of the report, and the user is told to drop the table."""
    engine = sa.create_engine(f'sqlite:///{tmp_path / "check.db"}')

    @event.listens_for(engine, 'before_cursor_execute')
    def undroppable(_connection: Any, _cursor: Any, statement: str, *_: Any) -> None:
        if 'DROP TABLE' in statement:
            raise ValueError('no DROP here')

    assert set(run(CHECK)['differences'](engine)) == {
        'a search ignores case beyond ASCII',
        'a decimal is found with its last zero',
    }
    assert 'drop dtb_check yourself' in capsys.readouterr().out
    engine.dispose()


@pytest.mark.parametrize(
    ('zone', 'expected'),
    [
        ('UTC', {}),
        ('America/Los_Angeles', {'a day is the UTC day': [1]}),
        ('Asia/Tokyo', {'a day is the UTC day': [2]}),
    ],
)
def test_the_check_finds_a_day_read_in_the_sessions_time_zone(
    tmp_path: Path, zone: str, expected: dict[str, list[int]]
):
    """PRD-F42 is not kept on an unlisted dialect: DuckDB under another name reads a time-zone-aware column's day in the
    session's zone, west and east of UTC. Catches a script that is silent about it. It needs the `duckdb` group."""
    duckdb_engine = pytest.importorskip(
        'duckdb_engine', reason='an unlisted database with time zones: the duckdb group'
    )

    class UnlistedDuckDB(duckdb_engine.Dialect):
        name = 'dtb_unlisted_zoned'
        supports_statement_cache = True

    registry.impls['dtb_unlisted_zoned'] = lambda: UnlistedDuckDB
    engine = sa.create_engine(f'dtb_unlisted_zoned:///{tmp_path / "check.duckdb"}')

    @event.listens_for(engine, 'connect')
    def set_zone(connection: Any, _record: Any) -> None:
        connection.execute(f"SET TimeZone = '{zone}'")

    found = run(CHECK)['differences'](engine)
    # the time of day is found too, as DuckDB does not enforce a text's length
    assert found == {'a time of day is not searched': [1], **expected}
    engine.dispose()


def test_the_check_leaves_a_table_of_its_name_alone(tmp_path: Path):
    """An app's own `dtb_check` stops the script and stays. Catches a script that drops what it did not create."""
    engine = sa.create_engine(f'sqlite:///{tmp_path / "check.db"}')
    with engine.begin() as connection:
        connection.execute(sa.text('CREATE TABLE dtb_check (id INTEGER)'))
    with pytest.raises(OperationalError, match='already exists'):
        run(CHECK)['differences'](engine)
    assert sa.inspect(engine).get_table_names() == ['dtb_check']
    engine.dispose()


@pytest.mark.parametrize(
    'body',
    [
        {},
        {'search': {'value': ' L '}, 'order': [{'column': 1, 'dir': 'desc'}]},
        {'search': {'value': 'none'}},
        {'order': [{'column': 2, 'dir': 'asc'}], 'length': 2},
        {'order': [{'column': 2, 'dir': 'desc'}], 'start': 2, 'length': 2},
        {'order': [{'column': 1, 'dir': 'asc'}, {'column': 0, 'dir': 'desc'}], 'start': 1, 'length': -1},
        # a display name, which is no declared column's: the `data` names the column
        {'columns': [{'data': 'name', 'name': 'City'}], 'search': {'value': 'osl'}, 'order': [{'column': 0}]},
        # DataTables' default order on a first column that only renders
        {'columns': [{'data': None, 'orderable': False}, *COLUMNS], 'order': [{'column': 0, 'dir': 'asc'}]},
        {'columns': [{'data': 'buttons', 'orderable': False}, *COLUMNS], 'order': [{'column': 0}]},
        {'columns': [{'data': None}, *COLUMNS], 'order': [{'column': 0}, {'column': 2, 'dir': 'desc'}]},
    ],
)
def test_the_answer_from_a_list_is_the_tables_answer_over_the_same_rows(body: dict[str, Any]):
    """The page's list answers the search box, the order (NULL lowest) and the pages as `SQLTable` does, `recordsTotal`
    and `recordsFiltered` included. Catches an example that answers in another format or by other rules."""
    page = run(LIST)
    engine = sa.create_engine('sqlite://', poolclass=sa.StaticPool)
    table = SQLTable(cities_table(engine, page['CITIES']), [Column(name) for name in page['COLUMNS']])
    with engine.connect() as connection:
        expected = table.fetch_sync(parse_request(request(**body)), connection).to_dict()
    assert page['cities_answer'](request(**body)) == expected
    engine.dispose()


@pytest.mark.parametrize(
    'body',
    [
        {'searchBuilder': {'criteria': [{'origData': 'id', 'condition': '=', 'value': ['1']}]}},
        {'searchPanes': {'name': ['Oslo']}},
        {'columns': [{**COLUMNS[0], 'search': {'value': '1'}}]},
        {'columns': [{**COLUMNS[0], 'columnControl': {'list': ['1']}}]},
        {'search': {'value': 'O.*', 'regex': True}},
        {'search': {'fixed': [{'name': 'mine', 'term': 'Oslo'}]}},
        {'columns': [{'data': 'secret'}], 'order': [{'column': 0, 'dir': 'asc'}]},
        {'columns': [{'data': 'secret'}], 'search': {'value': 'osl'}},
        {'columns': [{'data': 'name', 'searchable': False}], 'search': {'value': 'osl'}},
    ],
)
def test_the_answer_from_a_list_refuses_what_it_does_not_read(body: dict[str, Any]):
    """A filter the list does not read, an order by a name it does not have, or a search with no column to search, is
    refused and shows no row. Catches an
    example that leaves a filter out and shows rows the user filtered away."""
    answer = run(LIST)['cities_answer'](request(**body))
    assert (answer['draw'], answer['errorCode'], answer['data']) == (3, 'invalid_filter', [])
