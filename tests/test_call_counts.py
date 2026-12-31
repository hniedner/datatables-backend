"""How often four typical requests call the package's own functions, and how many statements they send. The figures are
the same in every run and on every supported Python and SQLAlchemy, as no timing is. They show work that is repeated;
they do not show a slow statement (a missing index), a loop inside one function, a slower call into another library, or
repeated work that does not grow with the rows and stays within `MARGIN` (about 30 calls).

Each use runs over ``ROWS`` rows and over twice as many. A change that means to alter a figure alters it in `RECORDED`,
and its pull request says why."""

from collections import Counter
from cProfile import Profile
from pathlib import Path
from typing import Any
from typing import NamedTuple

import pytest
from sqlalchemy import Column as SQLColumn
from sqlalchemy import Integer
from sqlalchemy import MetaData
from sqlalchemy import Numeric
from sqlalchemy import String
from sqlalchemy import Table
from sqlalchemy import create_engine
from sqlalchemy import event
from sqlalchemy.orm import Session

import datatables_backend
from datatables_backend import Column
from datatables_backend import RowHooks
from datatables_backend import parse_request
from datatables_backend.sqlalchemy import SQLTable

from .conftest import request

PACKAGE = str(Path(datatables_backend.__file__).parent)
ROWS = 50
#: How far the calls that do not depend on the rows may move from the recorded ones, either way: a figure left too high
#: would hide a later rise. Of 58 merges that changed the package, 54 moved them by at most 2.8 %, four by 6.6 % or more
MARGIN = 0.05


class Figures(NamedTuple):
    fixed: int  # calls of the package's functions, whatever the number of rows
    per_row: float  # calls that each row adds
    statements: int


RECORDED = {
    'first page': Figures(700, 0, 4),
    'search': Figures(1255, 0, 5),
    'panes': Figures(1228, 14, 7),
    'all rows': Figures(601, 4, 4),
}
PANES = {'searchPanes': {'team': ['red']}, 'searchPanes_options': {'cascade': True, 'viewCount': True}}
PRICE = {'condition': '>', 'origData': 'price', 'type': 'num', 'value': ['1']}
ASKED: dict[str, dict[str, Any]] = {
    'first page': {'length': 25},
    'search': {'length': 25, 'search': {'value': 'ann 20'}, 'order': [{'column': 1, 'dir': 'desc'}]},
    'panes': {'length': 25, **PANES, 'searchBuilder': {'logic': 'AND', 'criteria': [PRICE]}},
    'all rows': {'length': -1},
}

people = Table(
    'people', MetaData(), SQLColumn('id', Integer, primary_key=True), SQLColumn('name', String),
    SQLColumn('team', String), SQLColumn('price', Numeric(10, 2, asdecimal=False)),
)  # fmt: skip


def counted(use: str, rows: int, hooks: RowHooks) -> tuple[Counter[str], int]:
    """The calls of each of the package's functions, and the statements, of one request that follows an equal one. The
    list of names that `panes` asks for has an option for each row."""
    engine, sent, profile = create_engine('sqlite://'), list[str](), Profile()
    people.metadata.create_all(engine)
    columns = [Column('id'), Column('name', options=use == 'panes'), Column('team', options=True), Column('price')]
    table = SQLTable(people, columns, row_hooks=hooks)
    asked = request('id', 'name', 'team', 'price', **ASKED[use]).model_dump(by_alias=True)
    with Session(engine) as session:
        session.execute(people.insert(), [
            {'id': key, 'name': f'Ann {2000 + key}', 'team': 'red', 'price': key + 2} for key in range(rows)
        ])  # fmt: skip
        table.fetch_sync(parse_request(asked), session)
        event.listen(engine, 'before_cursor_execute', lambda *args: sent.append(args[2]))
        answer = profile.runcall(lambda: table.fetch_sync(parse_request(asked), session).to_dict())
    engine.dispose()
    assert (answer.get('error'), len(answer['data'])) == (None, rows if use == 'all rows' else 25)
    calls = Counter[str]()
    for entry in profile.getstats():
        if not isinstance(entry.code, str) and entry.code.co_filename.startswith(PACKAGE):
            calls[f'{Path(entry.code.co_filename).name}:{entry.code.co_qualname}'] += entry.callcount
    return calls, len(sent)


def faults(use: str, hooks: RowHooks) -> list[str]:
    (once, sent), (twice, sent_twice) = counted(use, ROWS, hooks), counted(use, 2 * ROWS, hooks)
    per_row = (twice.total() - once.total()) / ROWS
    found, recorded = Figures(round(once.total() - per_row * ROWS), per_row, sent), RECORDED[use]
    grown = [f'{name}: {once[name]}, then {calls}' for name, calls in twice.items() if calls > 2 * once[name]]
    checks = {
        f'grows faster than the rows: {grown}': not grown,
        f'{sent_twice} statements for twice the rows, not {sent}': sent_twice == sent,
        f'{found}, recorded {recorded}; most called: {twice.most_common(8)}': (
            found[1:] == recorded[1:] and abs(found.fixed - recorded.fixed) <= MARGIN * recorded.fixed
        ),
    }
    return [fault for fault, passed in checks.items() if not passed]


@pytest.mark.parametrize('use', ASKED)
def test_a_request_does_the_recorded_work(use: str):
    assert faults(use, RowHooks(row_id=lambda row: row['id'])) == []


def test_work_repeated_for_each_row_is_refused():
    """The check itself: a hook that parses a request for each row."""
    (fault,) = faults('all rows', RowHooks(row_id=lambda row: parse_request({'draw': row['id'] + 1}).draw))
    assert fault.startswith('Figures(') and 'per_row=4.0,' not in fault
