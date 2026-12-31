"""A column whose value the app sees as an enum member or as true/false: the text of its cell, the entries of its option
lists and what a filter takes are one text, whatever the database stores for it (PRD-R8, PRD-F9)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from enum import Enum
from enum import IntEnum
from enum import StrEnum
from typing import TYPE_CHECKING
from typing import Any
from typing import ClassVar
from typing import get_args

import pytest
from sqlalchemy import Column as SQLColumn
from sqlalchemy import Double
from sqlalchemy import Enum as SQLEnum
from sqlalchemy import Float
from sqlalchemy import Integer
from sqlalchemy import MetaData
from sqlalchemy import String
from sqlalchemy import Table
from sqlalchemy import Unicode
from sqlalchemy import cast
from sqlalchemy import event
from sqlalchemy import select
from sqlalchemy import type_coerce
from sqlalchemy.exc import StatementError
from sqlalchemy.types import TypeDecorator

from datatables_backend import Column
from datatables_backend import Condition
from datatables_backend import OptionsCache
from datatables_backend.sqlalchemy import SQLTable

from .conftest import columncontrol
from .conftest import columncontrol_list
from .conftest import criterion
from .conftest import request
from .test_sql import ids

if TYPE_CHECKING:
    from sqlalchemy.engine import Dialect
    from sqlalchemy.orm import Session

PANES = {'cascade': False, 'viewCount': True, 'viewTotal': False}
CASCADE = {'cascade': True, 'viewCount': True, 'viewTotal': False}


def _source(kind: Any) -> Table:
    return Table('dtb_test_shown', MetaData(), SQLColumn('id', Integer, primary_key=True), SQLColumn('n', kind))


def _held(
    session: Session, kind: Any, rows: Sequence[object], *, stored: Any = None, max_options: int = 1000, **column: Any
) -> SQLTable:
    """The rows 1, 2, ... hold ``rows``, written as the type ``kind`` writes them, or past it as a ``stored``."""
    written = _source(kind if stored is None else stored)
    # A database that commits a CREATE TABLE at once still has the table of the test before
    written.drop(session.connection(), checkfirst=True)
    written.create(session.connection())
    session.execute(written.insert(), [{'id': key, 'n': held} for key, held in enumerate(rows, 1)])
    declared = {'options': True, **column}
    return SQLTable(
        _source(kind), [Column('id'), Column('n', **declared)], max_options=max_options, searchbuilder_options=True
    )


def _found(session: Session, table: SQLTable, **asked: Any) -> list[int]:
    return sorted(ids(table.fetch_sync(request('id', 'n', **asked), session)))


def _text(cell: object) -> str | None:
    """A cell of the JSON answer as a list writes it: true and false in small letters, a number as its digits."""
    if cell is None:
        return None
    return str(cell).lower() if isinstance(cell, bool) else str(cell)


def _pick(value: object) -> dict[str, Any]:
    """What the client sends for a ticked entry of a pane."""
    return {'searchPanes': {'n': {'0': value}}}


def _listed(*values: str) -> dict[str, Any]:
    return {'column_search': {'n': {'multi_values': list(values)}}}


def _totals(session: Session, table: SQLTable) -> list[tuple[str | None, int]]:
    """The entries of the pane with their totals, in order. Asserts what every column here must hold: ColumnControl and
    SearchBuilder list the same values, and each entry, picked in the pane, ticked in ColumnControl or chosen in
    SearchBuilder, finds the rows whose cell shows it, as many as its total."""
    answer = table.fetch_sync(request('id', 'n', searchPanes_options=PANES), session).to_dict()
    assert 'error' not in answer, answer['error']
    shown = {row['id']: _text(row['n']) for row in answer['data']}
    entries = [(entry['value'], entry['total']) for entry in answer['searchPanes']['options']['n']]
    values = [value for value, _ in entries]
    assert [entry['value'] or None for entry in answer['columnControl']['n']] == values
    assert [entry['value'] for entry in answer['searchBuilder']['options']['n']] == [each for each in values if each]
    for value, total in entries:
        right = [key for key, cell in shown.items() if (cell or None) == value]
        picked = _found(session, table, **_pick('' if value is None else value))
        assert (value, total, picked) == (value, len(right), right)
        if value is None:
            continue
        folded = [key for key, cell in shown.items() if cell is not None and cell.lower() == value.lower()]
        assert (value, _found(session, table, flags=columncontrol_list('n', [value]))) == (value, folded)
        assert (value, _found(session, table, **criterion('n', '=', value))) == (value, folded)
    return entries


# -- SQLAlchemy's own Enum, which stores the names ---


class Color(Enum):
    RED = 'light red'
    GREEN = 'Dark green'
    BLUE = 'azure'


class TextColor(str, Enum):  # noqa: UP042  # its str() is `TextColor.RED`, where a StrEnum's is the value
    RED = 'light red'
    GREEN = 'Dark green'
    BLUE = 'azure'


class StrColor(StrEnum):
    RED = 'light red'
    GREEN = 'Dark green'
    BLUE = 'azure'


COLORS = (Color, TextColor, StrColor)
#: The rows 1 to 5, by the members' names
NAMES = ('RED', 'RED', 'GREEN', 'BLUE', None)
#: By code point, where the names' own order is azure, Dark green, light red
OF_COLORS = [('Dark green', 1), ('azure', 1), ('light red', 2), (None, 1)]


def _named(kind: Any, **options: Any) -> SQLEnum:
    return SQLEnum(kind, name='dtb_test_shown_kind', **options)


def _members(kind: Any, names: Sequence[str | None]) -> list[object]:
    return [None if name is None else kind[name] for name in names]


@pytest.mark.parametrize('native', [True, False], ids=['native', 'not-native'])
@pytest.mark.parametrize('kind', COLORS)
def test_every_list_of_an_enum_holds_the_values_that_the_cells_show(session: Session, kind: Any, native: bool):
    """PRD-R8: catches a list of the stored names (`RED`) beside cells that show the values (`light red`), one ordered by
    the names, and an entry whose pick finds other rows than its total counts."""
    table = _held(session, _named(kind, native_enum=native), _members(kind, NAMES))
    assert _totals(session, table) == OF_COLORS


@pytest.mark.parametrize(
    ('asked', 'found'),
    [
        pytest.param(criterion('n', '=', 'light red'), [1, 2], id='='),
        pytest.param(criterion('n', '=', 'LIGHT Red'), [1, 2], id='= in other letters'),
        pytest.param(criterion('n', '!=', 'Light red'), [3, 4, 5], id='!='),
        pytest.param(criterion('n', 'contains', 'L'), [1, 2], id='contains, and BLUE does'),
        pytest.param(criterion('n', '!contains', 'dark'), [1, 2, 4, 5], id='!contains'),
        pytest.param(criterion('n', 'starts', 'LIGHT'), [1, 2], id='starts'),
        pytest.param(criterion('n', '!starts', 'a'), [1, 2, 3, 5], id='!starts'),
        pytest.param(criterion('n', 'ends', 'URE'), [4], id='ends'),
        pytest.param(criterion('n', '!ends', 'ure'), [1, 2, 3, 5], id='!ends'),
        pytest.param(_listed('azure', 'LIGHT RED'), [1, 2, 4], id='a list'),
        pytest.param({'column_search': {'n': {'value': 'light'}}}, [1, 2], id='the search of the column'),
        pytest.param({'search': {'value': 'dark', 'regex': False}}, [3], id='the search box'),
        pytest.param({'flags': columncontrol('n', 'notContains', 'dark')}, [1, 2, 4, 5], id='ColumnControl'),
    ],
)
def test_a_filter_on_an_enum_compares_what_the_table_shows(session: Session, asked: dict[str, Any], found: list[int]):
    """PRD-F9: catches a text that the user reads in the table compared with the stored name, where `= light red` finds no
    row; one compared in its own case alone; and a row without a value lost to a negative condition."""
    table = _held(session, _named(Color), _members(Color, NAMES))
    assert _found(session, table, **asked) == found


def test_a_percent_sign_on_an_enum_is_a_text(session: Session):
    """PRD-F9, PRD-F11: holds today; catches the wildcard let through where the shown values are searched in SQL."""
    table = _held(session, _named(Color), _members(Color, NAMES))
    assert _found(session, table, **criterion('n', 'contains', '%')) == []


@pytest.mark.parametrize(
    ('asked', 'found'),
    [
        pytest.param(criterion('n', '=', 'light red'), [1, 2], id='='),
        pytest.param(criterion('n', '=', 'Light red'), [], id='= in other letters'),
        pytest.param(criterion('n', '!=', 'light red'), [3, 4, 5], id='!='),
        pytest.param(criterion('n', '!=', 'Light red'), [1, 2, 3, 4, 5], id='!= in other letters'),
        pytest.param(_listed('azure', 'Light red'), [4], id='a list'),
        pytest.param(criterion('n', '=', 'RED'), [1, 2], id='the stored name'),
    ],
)
def test_an_enum_declared_without_folding_is_compared_in_its_own_letters(
    session: Session, asked: dict[str, Any], found: list[int]
):
    """PRD-F9: catches `fold_case=False` lost on the way from the shown value to the stored name."""
    table = _held(session, _named(Color), _members(Color, NAMES), fold_case=False)
    assert _found(session, table, **asked) == found


@pytest.mark.parametrize(
    ('asked', 'found'),
    [
        pytest.param(criterion('n', '=', 'RED'), [1, 2], id='='),
        pytest.param(criterion('n', '=', 'red'), [1, 2], id='= in other letters'),
        pytest.param(criterion('n', '!=', 'RED'), [3, 4, 5], id='!='),
        pytest.param(_pick('RED'), [1, 2], id='a pick'),
        pytest.param(_listed('RED', 'BLUE'), [1, 2, 4], id='a list'),
    ],
)
def test_the_stored_name_of_an_enum_is_still_found(session: Session, asked: dict[str, Any], found: list[int]):
    """PRD-F9: holds today; catches a saved filter or a link that names the stored text finding no row any more."""
    table = _held(session, _named(Color), _members(Color, NAMES))
    assert _found(session, table, **asked) == found


def test_a_list_may_name_one_member_as_shown_and_another_as_stored(session: Session):
    """PRD-F9: catches the names tried only where no value of the whole list is shown."""
    table = _held(session, _named(Color), _members(Color, NAMES))
    assert _found(session, table, **_listed('azure', 'RED')) == [1, 2, 4]


class Swapped(Enum):
    A = 'B'
    B = 'A'


@pytest.mark.parametrize(
    ('asked', 'found'),
    [
        pytest.param(criterion('n', '=', 'A'), [2, 3], id='='),
        pytest.param(criterion('n', '=', 'a'), [2, 3], id='= in other letters'),
        pytest.param(criterion('n', '!=', 'A'), [1], id='!='),
        pytest.param(criterion('n', 'contains', 'A'), [2, 3], id='contains'),
        pytest.param(_pick('A'), [2, 3], id='a pick'),
        pytest.param(_listed('A'), [2, 3], id='a list'),
        pytest.param(_listed('A', 'azure'), [2, 3], id='a list with a text of no member'),
    ],
)
def test_the_shown_value_wins_over_a_name_of_the_same_text(session: Session, asked: dict[str, Any], found: list[int]):
    """PRD-F9: the rows 2 and 3 show `A` and store `B`. Catches the name compared too, or first, which finds the row that
    shows `B`."""
    table = _held(session, _named(Swapped), [Swapped.A, Swapped.B, Swapped.B])
    assert _found(session, table, **asked) == found


class Perhaps(Enum):
    NONE = ''
    SOME = 'some'


@pytest.mark.parametrize(
    ('asked', 'found'),
    [
        pytest.param(criterion('n', 'null'), [1, 3], id='empty'),
        pytest.param(criterion('n', '!null'), [2], id='not empty'),
        pytest.param(criterion('n', '!=', 'some'), [1, 3], id='!='),
        pytest.param(_pick(''), [1, 3], id='a pick of the empty entry'),
    ],
)
def test_a_member_whose_value_is_the_empty_text_is_empty(session: Session, asked: dict[str, Any], found: list[int]):
    """PRD-F9: the first row stores `NONE` and shows nothing. Catches a cell that shows nothing found by "not empty"."""
    table = _held(session, _named(Perhaps), [Perhaps.NONE, Perhaps.SOME, None])
    assert _found(session, table, **asked) == found


def test_a_member_whose_value_is_the_empty_text_is_counted_with_the_empty_entry(session: Session):
    """PRD-R8: catches an entry `NONE`, or an entry of an empty text beside the empty one."""
    table = _held(session, _named(Perhaps), [Perhaps.NONE, Perhaps.SOME, None])
    assert _totals(session, table) == [('some', 1), (None, 2)]


class Unknown(Enum):
    NONE = None
    SOME = 'some'


def test_a_member_whose_value_is_none_is_counted_with_the_empty_entry(session: Session):
    """PRD-R8: the cell of such a member is `null`. Catches an entry `None` that the table shows nowhere."""
    table = _held(session, _named(Unknown), [Unknown.NONE, Unknown.SOME, None])
    assert _totals(session, table) == [('some', 1), (None, 2)]


class Cased(Enum):
    LOWER = 'red'
    UPPER = 'RED'


def test_two_values_that_differ_in_case_are_two_entries_and_one_folded_match(session: Session):
    """PRD-R8, PRD-F9: catches the two entries counted as one, a pick of one that finds the other's rows, and `= red` that
    stops at the first member it fits."""
    table = _held(session, _named(Cased), [Cased.LOWER, Cased.UPPER, Cased.UPPER])
    assert _totals(session, table) == [('RED', 2), ('red', 1)]
    assert _found(session, table, **criterion('n', '=', 'Red')) == [1, 2, 3]


class Level(Enum):
    LOW = 1
    MID = 2
    TOP = 3


class IntLevel(IntEnum):
    LOW = 1
    MID = 2
    TOP = 3


@pytest.mark.parametrize('kind', [Level, IntLevel])
def test_an_enum_of_whole_numbers_is_listed_and_found_by_its_digits(session: Session, kind: Any):
    """PRD-R8, PRD-F9: catches the number of the member compared with a text, which finds no row or raises, and the names
    in the list."""
    table = _held(session, _named(kind), _members(kind, ('TOP', 'LOW', 'TOP', 'MID', None)))
    cells = table.fetch_sync(request('id', 'n'), session).to_dict()['data']
    assert [row['n'] for row in cells] == [3, 1, 3, 2, None]
    assert _totals(session, table) == [('1', 1), ('2', 1), ('3', 2), (None, 1)]
    assert _found(session, table, **criterion('n', '!=', '3')) == [2, 4, 5]
    assert _found(session, table, **criterion('n', 'starts', '3')) == [1, 3]


class Code(Enum):
    TWO = '2'
    TEN = '10'


class Share(Enum):
    TEN = Decimal(10)
    TWO = 2.5


def test_an_enum_of_fractions_is_listed_in_the_order_of_numbers(session: Session):
    """PRD-R8: catches the order of the texts, 10 before 2.5."""
    table = _held(session, _named(Share), [Share.TWO, Share.TEN])
    assert _totals(session, table) == [('2.5', 1), ('10', 1)]


def test_an_enum_of_texts_is_listed_in_the_order_of_texts(session: Session):
    """PRD-R8: catches texts that happen to be digits put in the order of numbers."""
    table = _held(session, _named(Code), [Code.TWO, Code.TEN])
    assert _totals(session, table) == [('10', 1), ('2', 1)]


class Price(Enum):
    LOW = Decimal('1.50')
    HIGH = Decimal('2.00')


def test_an_enum_of_decimals_is_listed_and_found_with_its_places(session: Session):
    """PRD-R8, PRD-F9: the cell is `1.50`. Catches an entry `1.5`, which a filter for what the cell shows misses."""
    table = _held(session, _named(Price), [Price.LOW, Price.HIGH, None])
    assert _totals(session, table) == [('1.50', 1), ('2.00', 1), (None, 1)]
    assert _found(session, table, **criterion('n', 'contains', '.50')) == [1]


class Quarter(Enum):
    FIRST = date(2026, 1, 1)
    SECOND = date(2026, 4, 1)


def test_an_enum_of_days_keeps_its_names_in_the_lists_and_filters(session: Session):
    """PRD-R8: holds in 2.8.3 too. Catches a value that is no plain one listed in a form of its own."""
    table = _held(session, _named(Quarter), [Quarter.FIRST, Quarter.SECOND])
    answer = table.fetch_sync(request('id', 'n'), session).to_dict()
    assert [entry['value'] for entry in answer['columnControl']['n']] == ['FIRST', 'SECOND']
    assert _found(session, table, **criterion('n', '=', 'SECOND')) == [2]


class Grown(Enum):
    """`Color` with one member more, as an app has it before its database's type is changed."""

    RED = 'light red'
    GREEN = 'Dark green'
    BLUE = 'azure'
    LATE = 'late red'


def test_a_member_that_the_databases_type_lacks_yet_fails_no_filter(session: Session):
    """PRD-F9: catches a label sent to PostgreSQL's own type, which refuses one that it does not know."""
    table = _held(session, _named(Grown), _members(Color, NAMES), stored=_named(Color))
    assert _found(session, table, **criterion('n', 'contains', 'red')) == [1, 2]
    assert _found(session, table, **_listed('late red')) == []


def test_an_enum_read_as_text_is_shown_listed_and_found_by_its_names(session: Session):
    """PRD-R8: the guide's way for an app that shows the names. Catches a value in one of the three places."""
    _ = _held(session, _named(Color), _members(Color, NAMES))
    items = _source(_named(Color))
    text = (
        cast(items.c.n, String) if session.get_bind().dialect.name == 'postgresql' else type_coerce(items.c.n, String)
    )
    names = select(items.c.id, text.label('n')).subquery()
    table = SQLTable(names, [Column('id'), Column('n', options=True)], searchbuilder_options=True)
    assert _totals(session, table) == [('BLUE', 1), ('GREEN', 1), ('RED', 2), (None, 1)]
    assert _found(session, table, **criterion('n', 'contains', 're')) == [1, 2, 3]


class Aliased(Enum):
    RED = 'red'
    CRIMSON = 'red'  # an alias, which SQLAlchemy reads where omit_aliases=False
    BLUE = 'blue'


def test_an_enum_whose_two_names_show_one_value_is_as_before(session: Session):
    """PRD-R8: with `omit_aliases=False` rows hold either name of `red`. Catches a list with two entries `red`,
    which nobody could tell apart: the names go on being listed."""
    kind = _named(Aliased, native_enum=False, length=10, omit_aliases=False)
    table = _held(session, kind, ['RED', 'CRIMSON', 'BLUE'], stored=String(10))
    answer = table.fetch_sync(request('id', 'n', searchPanes_options=PANES), session)
    assert answer.searchPanes is not None
    entries = answer.searchPanes.options['n']
    assert [(entry.value, entry.total) for entry in entries] == [('BLUE', 1), ('CRIMSON', 1), ('RED', 1)]


def _values(kind: Any) -> list[str]:
    return [each.value for each in kind]


@pytest.mark.parametrize(
    ('kind', 'rows'),
    [
        pytest.param(_named(Color, values_callable=_values), _members(Color, NAMES), id='values_callable'),
        pytest.param(
            SQLEnum('light red', 'Dark green', 'azure', name='dtb_test_shown_kind'),
            ['light red', 'light red', 'Dark green', 'azure', None],
            id='plain texts',
        ),
    ],
)
def test_an_enum_that_stores_what_it_shows_is_as_before(session: Session, kind: Any, rows: list[object]):
    """PRD-R8, PRD-F9: holds today; catches a name of the class taken where the column does not store it, and an enum
    without a class that raises."""
    table = _held(session, kind, rows)
    assert _totals(session, table) == OF_COLORS
    assert _found(session, table, **criterion('n', '=', 'LIGHT red')) == [1, 2]
    assert _found(session, table, **criterion('n', 'contains', 'dark')) == [3]
    assert _found(session, table, **criterion('n', '=', 'RED')) == []


@pytest.mark.parametrize(
    'asked',
    [
        pytest.param(criterion('n', '=', 'first'), id='='),
        pytest.param({'column_search': {'n': {'value': 'first'}}}, id='the search of the column'),
    ],
)
def test_a_search_value_hook_on_an_enum_still_gives_the_stored_name(session: Session, asked: dict[str, Any]):
    """PRD-F9: holds today. The hook gives `A`, which row 1 stores and the others show. Catches the result of a hook,
    which is what the column stores, read as a shown value."""
    rows = [Swapped.A, Swapped.B, Swapped.B]
    table = _held(session, _named(Swapped), rows, options=False, search_value=lambda _: 'A')
    assert _found(session, table, **asked) == [1]


# -- a type of the app's that gives enum members ---


class _OfColor(TypeDecorator[Any]):
    """Stores the value of a member; takes a member or its value."""

    impl = String(20)
    cache_ok = True
    kind: Any = Color

    def process_bind_param(self, value: Any, dialect: Dialect) -> str | None:
        return None if value is None else self.kind(value).value

    def process_result_value(self, value: str | None, dialect: Dialect) -> Any:
        return None if value is None else self.kind(value)


class OfTextColor(_OfColor):
    cache_ok = True
    kind = TextColor


class OfStrColor(_OfColor):
    cache_ok = True
    kind = StrColor


#: What the rows 1 to 5 store
STORED = ('light red', 'light red', 'Dark green', 'azure', None)


@pytest.mark.parametrize('kind', [_OfColor, OfTextColor, OfStrColor])
def test_a_type_of_the_apps_that_gives_members_is_listed_and_found_by_their_values(session: Session, kind: Any):
    """PRD-R8, PRD-F9: catches every request failing because members have no order, and an entry `Color.RED`."""
    table = _held(session, kind, STORED, stored=String(20))
    assert _totals(session, table) == OF_COLORS
    assert _found(session, table, **criterion('n', '!=', 'light red')) == [3, 4, 5]
    assert _found(session, table, **_listed('azure', 'light red')) == [1, 2, 4]


class Trusting(TypeDecorator[Any]):
    """Reads what is stored as an app may read its own data, by code that must never get a stranger's."""

    impl = String(40)
    cache_ok = True
    read: ClassVar[list[str]] = []

    def process_result_value(self, value: str | None, dialect: Dialect) -> str | None:
        self.read.append(str(value))
        return value


class TrustingWithBind(Trusting):
    """The same with a word of its own for what it stores, so the library asks it more."""

    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Dialect) -> str | None:
        return None if value is None else str(value)


class TrustingAmount(TypeDecorator[Any]):
    """Whole cents shown as an amount, which records what it is given to read."""

    impl = Integer
    cache_ok = True
    read: ClassVar[list[object]] = []

    def process_bind_param(self, value: Any, dialect: Dialect) -> int | None:
        return None if value is None else round(float(value) * 100)

    def process_result_value(self, value: int | None, dialect: Dialect) -> float | None:
        self.read.append(value)
        return None if value is None else value / 100


LOGICS = [
    'contains',
    'notContains',
    'equal',
    'notEqual',
    'starts',
    'ends',
    'empty',
    'notEmpty',
    'greater',
    'greaterOrEqual',
    'less',
    'lessOrEqual',
]


def _every_way_to_send(text: str) -> list[dict[str, Any]]:
    """A request for each place in which a client may put ``text`` for the column ``n``."""
    builder = [criterion('n', each, text, text) for each in get_args(Condition.__value__)]
    control = [{'flags': columncontrol('n', each, text)} for each in LOGICS]
    panes = {'searchPanes_options': PANES | {'cascade': True}, 'searchPanesLast': 'n'}
    return [
        *builder,
        *control,
        {'flags': columncontrol_list('n', [text])},
        {'search': {'value': text}},
        {'search': {'value': '', 'fixed': [{'term': text}], 'groups': [{'columns': [1], 'term': text}]}},
        {'search': {'value': '', 'groupsFixed': [{'columns': [1], 'term': text}]}},
        {'column_search': {'n': {'value': text, 'fixed': [{'term': text}]}}},
        _listed(text, 'a'),
        _pick(text),
        _pick(text) | panes,
    ]


def _send_all(session: Session, table: SQLTable, text: str) -> int:
    """Sends ``text`` in every way, twice for what a cache kept; how many requests were answered without an error."""
    answers = [
        table.fetch_sync(request('id', 'n', **asked), session).to_dict() for asked in _every_way_to_send(text) * 2
    ]
    return sum('error' not in answer for answer in answers)


@pytest.mark.parametrize('kind', [Trusting(), TrustingWithBind()], ids=['reads only', 'converts too'])
@pytest.mark.parametrize('sent', ['__import__', 'true1', 'light red'])
def test_a_text_of_the_client_is_never_read_as_a_stored_value(session: Session, kind: Trusting, sent: str):
    """PRD-F9: catches a text of any part of a request given to `process_result_value`, which may unpickle or run what
    it reads."""
    table = _held(session, kind, ['a', 'b'], stored=String(40))
    Trusting.read.clear()
    assert _send_all(session, table, sent) > 30
    assert set(Trusting.read) == {'a', 'b'}


def test_the_words_true_and_false_alone_are_read_as_the_type_stores_them(session: Session):
    """PRD-F9: the exception to the test before, by which the library learns whether a type takes them as a text."""
    table = _held(session, TrustingWithBind(), ['a', 'b'], stored=String(40))
    Trusting.read.clear()
    assert _send_all(session, table, 'fAlSe') > 30
    assert {text.lower() for text in Trusting.read} == {'a', 'b', 'false'}


@pytest.mark.parametrize('sent', ['7.25', '__import__'])
def test_a_type_over_an_integer_reads_nothing_but_whole_numbers(session: Session, sent: str):
    """PRD-F9: the library asks such a type how it reads the number that it stores for the user's. Catches anything but
    that number given to it, as the text the client sent."""
    table = _held(session, TrustingAmount(), [100, 725], stored=Integer)
    TrustingAmount.read.clear()
    assert _send_all(session, table, sent) > 0
    assert {type(value) for value in TrustingAmount.read} == {int}
    assert set(TrustingAmount.read) <= {100, 724, 725, 726}


def test_two_enums_of_one_name_share_no_list(session: Session):
    """PRD-C19: two classes with the same names and other values, over one table and one options cache. Catches the
    second table's list filled with the values of the first."""
    colors, others = Enum('Color', {'RED': 'light red'}), Enum('Color', {'RED': 'rouge'})
    kept = OptionsCache(ttl=60)
    _ = _held(session, _named(colors, native_enum=False), [colors['RED']])
    for kind, shown in ((colors, 'light red'), (others, 'rouge')):
        source = _source(_named(kind, native_enum=False))
        table = SQLTable(source, [Column('id'), Column('n', options=True)], options_cache=kept)
        answer = table.fetch_sync(request('id', 'n'), session, cache_namespace='app').to_dict()
        assert [entry['value'] for entry in answer['columnControl']['n']] == [shown]


def test_a_search_over_a_long_enum_stays_within_every_databases_parameters(session: Session):
    """PRD-F38: 300 members and the nine words of one search. Catches a parameter for each member and word, more than
    SQL Server's 2,100."""
    long: Any = Enum('Land', {f'L{number}': f'Republic of {number}' for number in range(300)})
    table = _held(session, _named(long, native_enum=False, length=10), [long['L7'], long['L70'], long['L8']])
    sent: list[int] = []

    def count(_c: Any, _cursor: Any, _sql: Any, parameters: Any, *_: Any) -> None:
        sent.append(len(parameters))

    engine = session.get_bind()
    event.listen(engine, 'before_cursor_execute', count)
    try:
        assert _found(session, table, search={'value': 'r e p u b l i c 7'}) == [1, 2]
    finally:
        event.remove(engine, 'before_cursor_execute', count)
    assert max(sent) < 40


def test_two_names_that_differ_in_case_alone_are_two_where_the_column_tells_them_apart(session: Session):
    """PRD-F9: the names are compared by the column's own collation. Catches a cast to text, which takes the one of the
    connection or the database and finds both."""
    dialect = session.get_bind().dialect.name
    binary = {'mysql': 'utf8mb4_bin', 'mariadb': 'utf8mb4_bin', 'mssql': 'Latin1_General_BIN2'}.get(dialect)
    colors: Any = Enum('colors', {'a': 'red', 'A': 'green'})
    table = _held(session, _named(colors), ['a', 'A'], stored=String(9, collation=binary))
    assert [_found(session, table, **criterion('n', '=', shown)) for shown in ('red', 'green')] == [[1], [2]]


def test_a_name_of_any_signs_is_written_as_it_is(session: Session):
    """PRD-F9: the names go into the SQL as texts of its own. Catches a sign that a driver or the database reads there: a
    quote, a backslash, a percent sign, a parameter's name, or a letter outside the database's code page."""
    names = ["O'Neil", 'a\\', "a\\'b", '50%', '%s', '%(id_1)s', ':id_1', '?', '$1', 'ŁÓDŹ', 'x']
    signs: Any = Enum('Signs', {name: f'value {number}' for number, name in enumerate(names)})
    kind = SQLEnum(signs, name='dtb_test_shown_signs', native_enum=False, length=20)
    written = String(20) if session.get_bind().dialect.name != 'mssql' else Unicode(20)
    table = _held(session, kind, names, stored=written)
    for number in range(len(names)):
        beside = criterion('n', '=', f'value {number}')
        assert _found(session, table, **beside, search={'value': 'value'}) == [number + 1]


# -- a type of the app's that gives true and false ---


class YesNo(TypeDecorator[bool]):
    """A flag kept as a letter, which takes any text for true."""

    impl = String(10)
    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Dialect) -> str | None:
        return None if value is None else 'Y' if value else 'N'

    def process_result_value(self, value: str | None, dialect: Dialect) -> Any:
        return None if value is None else value == 'Y'


class YesNoOfEither(YesNo):
    """The guide's, which takes the flag and the text that the table shows."""

    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Dialect) -> str | None:
        return None if value is None else 'Y' if value in (True, 'true') else 'N'


class YesNoOfText(YesNo):
    """One that takes the text alone."""

    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Dialect) -> str | None:
        return None if value is None else {'true': 'Y', 'false': 'N'}[value]


class YesNoOfFlag(YesNo):
    """One that takes the flag alone."""

    cache_ok = True
    raised: type[Exception] = ValueError

    def process_bind_param(self, value: Any, dialect: Dialect) -> str | None:
        if not isinstance(value, bool | None):
            raise self.raised('a flag is needed')
        return super().process_bind_param(value, dialect)


class YesNoOfFlagByTypeError(YesNoOfFlag):
    cache_ok = True
    raised = TypeError


@pytest.mark.parametrize(
    'kind',
    [
        pytest.param(YesNo, id='that takes any text for true'),
        pytest.param(YesNoOfEither, id='that takes the flag and the text'),
        pytest.param(YesNoOfText, id='that takes the text alone'),
        pytest.param(YesNoOfFlag, id='that raises a ValueError for a text'),
        pytest.param(YesNoOfFlagByTypeError, id='that raises a TypeError for a text'),
    ],
)
def test_a_flag_of_the_apps_is_found_by_the_true_and_false_that_the_table_shows(session: Session, kind: Any):
    """PRD-R8, PRD-F9: catches the text `false` taken for true, which finds the rows of true without an error; and the
    flag handed to a type that takes the text alone."""
    table = _held(session, kind, ['Y', 'N', 'N', None], stored=String(10))
    assert _totals(session, table) == [('false', 2), ('true', 1), (None, 1)]
    assert _found(session, table, **criterion('n', '!=', 'false')) == [1, 4]
    assert _found(session, table, **criterion('n', '!=', 'true')) == [2, 3, 4]
    assert _found(session, table, **_listed('false')) == [2, 3]
    assert _found(session, table, **_listed('true', 'false')) == [1, 2, 3]


@pytest.mark.parametrize('kind', [YesNo, YesNoOfFlag])
def test_true_and_false_are_found_in_any_letters(session: Session, kind: Any):
    """PRD-F9: a user writes them in SearchBuilder. Catches the boolean given for the small letters alone."""
    table = _held(session, kind, ['Y', 'N', 'N', None], stored=String(10))
    assert _found(session, table, **criterion('n', '=', 'FALSE')) == [2, 3]
    assert _found(session, table, **criterion('n', '=', 'True')) == [1]


class Answer(TypeDecorator[Any]):
    """Yes, no, or a word: true and false are two answers of several. It takes what the table shows."""

    impl = String(10)
    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Dialect) -> Any:
        return {'true': 'Y', 'false': 'N'}.get(value, value)

    def process_result_value(self, value: str | None, dialect: Dialect) -> Any:
        return {'Y': True, 'N': False}.get(value or '', value)


class Passed(TypeDecorator[str]):
    """A text of the app's, of which the type makes nothing else."""

    impl = String(10)
    cache_ok = True


@pytest.mark.parametrize(
    ('kind', 'stored'),
    [
        pytest.param(Answer, ['Y', 'N', 'N', 'maybe', None], id='a flag or a word'),
        pytest.param(Passed, ['true', 'false', 'false', 'maybe', None], id='texts that read true and false'),
    ],
)
def test_true_and_false_beside_other_answers_are_as_before(session: Session, kind: Any, stored: list[object]):
    """PRD-R8, PRD-F9: holds today; catches the type taken for a flag because one of its answers is one, or because a
    text of the column reads `true`."""
    table = _held(session, kind, stored, stored=String(10))
    entries = _totals(session, table)
    assert dict(entries) == {'true': 1, 'false': 2, 'maybe': 1, None: 1}
    assert _found(session, table, **criterion('n', '!=', 'false')) == [1, 4, 5]
    assert _found(session, table, **_listed('maybe', 'true')) == [1, 4]


class Marked(TypeDecorator[Any]):
    """Shows its text between two signs."""

    impl = String(10)
    cache_ok = True

    def __init__(self, sign: str) -> None:
        super().__init__()
        self.sign: str = sign

    def process_bind_param(self, value: Any, dialect: Dialect) -> str | None:
        return None if value is None else str(value)

    def process_result_value(self, value: str | None, dialect: Dialect) -> str | None:
        return None if value is None else f'{self.sign}{value}{self.sign}'


@pytest.mark.parametrize('sign', ['"', '~'])
def test_the_word_true_stays_a_text_for_a_type_that_shows_more_than_it(session: Session, sign: str):
    """PRD-F9: holds in 2.8.3 too. Catches the boolean given to a type that shows neither as `true`: it stores `True`
    for it, and the row is not found."""
    table = _held(session, Marked(sign), ['true', 'false', 'other'], stored=String(10))
    assert _found(session, table, **criterion('n', '=', 'true')) == [1]
    assert _found(session, table, **_listed('false', 'other')) == [2, 3]


def test_a_search_value_hook_on_a_flag_of_the_apps_still_gives_the_flag(session: Session):
    """PRD-F9: holds today; catches the result of a hook turned into another value on its way to the type."""
    rows = ['Y', 'N', 'N', None]
    table = _held(session, YesNo, rows, stored=String(10), options=False, search_value=lambda text: text == 'yes')
    assert _found(session, table, **criterion('n', '=', 'yes')) == [1]
    assert _found(session, table, **criterion('n', '=', 'no')) == [2, 3]


class Given(YesNo):
    """Records what it is given to store."""

    cache_ok = True
    given: ClassVar[list[object]] = []

    def process_bind_param(self, value: Any, dialect: Dialect) -> str | None:
        self.given.append(value)
        return super().process_bind_param(value, dialect)


def test_the_text_that_a_search_value_hook_gives_goes_to_the_type_as_it_is(session: Session):
    """PRD-F9: catches the boolean put in the place of a hook's own `false`."""
    table = _held(session, Given, ['Y'], stored=String(10), options=False, search_value=lambda _: 'false')
    Given.given.clear()
    _ = _found(session, table, **criterion('n', '=', 'no'))
    assert set(Given.given) == {'false'}


@pytest.mark.parametrize(
    ('kind', 'rows', 'shown', 'cached'),
    [
        pytest.param(
            _named(Color, native_enum=False), [Color.RED, Color.GREEN], ['Dark green', 'light red'], True, id='enum'
        ),
        pytest.param(_OfColor(), [Color.RED, Color.GREEN], ['Dark green', 'light red'], False, id='members'),
        pytest.param(YesNo(), [True, False], ['false', 'true'], False, id='yes and no'),
    ],
)
def test_a_list_beside_a_cache_holds_what_one_without_does(
    session: Session, kind: Any, rows: list[Any], shown: list[str], cached: bool
):
    """PRD-C19: catches a cached list of the stored texts. The rows are gone before the last request, so an enum's list
    comes from the cache; that of a type of the app's is kept in none, as its code may answer two users differently."""
    fresh = _held(session, kind, rows)
    source = _source(kind)
    kept = SQLTable(source, [Column('id'), Column('n', options=True)], options_cache=OptionsCache(ttl=60))

    def listed(table: SQLTable) -> list[str]:
        answer = table.fetch_sync(request('id', 'n'), session, cache_namespace='app').to_dict()
        return [entry['value'] for entry in answer['columnControl']['n']]

    assert listed(fresh) == listed(kept) == listed(kept) == shown
    session.execute(source.delete())
    assert listed(kept) == (shown if cached else [])


def test_a_fraction_in_single_precision_is_found_as_its_cell_shows_it(session: Session):
    """PRD-F25: a column of single precision stores 0.699999988 for 0.7 and shows 0.7, and 0.800000012 for 0.8. Breaks
    when the number is compared with the double 0.7 alone: `=` misses the row, `!=` shows it, and a range that ends at
    the number leaves it out or takes it in wrongly."""
    if session.get_bind().dialect.name not in {'postgresql', 'mysql', 'mariadb', 'mssql', 'duckdb'}:
        pytest.skip('PRD-F25: this database has no single precision column')
    table = _held(session, Float(24), [0.7, 1.5, None, 0.8, 0], options=False)
    asked: dict[tuple[str, ...], list[int]] = {
        ('=', '0.7'): [1],
        ('=', '1.5'): [2],
        ('!=', '0.7'): [2, 3, 4, 5],
        ('>=', '0.7'): [1, 2, 4],
        ('>', '0.7'): [2, 4],
        ('<=', '0.8'): [1, 4, 5],
        ('<', '0.8'): [1, 5],
        ('between', '0.7', '0.8'): [1, 4],
        ('!between', '0.7', '0.8'): [2, 3, 5],
        ('=', '1e300'): [],
        ('>', '-1e-50'): [1, 2, 4, 5],
        ('=', '1e-50'): [],
        ('<', '1e300'): [1, 2, 4, 5],
    }
    assert {each: _found(session, table, **criterion('n', *each)) for each in asked} == asked
    assert _found(session, table, **_listed('0.7', '0.8')) == [1, 4]


def test_a_number_in_a_double_is_not_taken_for_its_neighbour(session: Session):
    """PRD-F25: only the one number a single would hold is added, where the model says single and the database holds
    double. Breaks when a range is widened for such a column."""
    if session.get_bind().dialect.name not in {'postgresql', 'mysql', 'mariadb', 'mssql', 'duckdb'}:
        pytest.skip('PRD-F25: this database has no single precision column')
    table = _held(session, Float(24), [0.7, 0.69999999, 0.70000001], stored=Double(), options=False)
    assert _found(session, table, **criterion('n', '=', '0.7')) == [1]
    assert _found(session, table, **criterion('n', '>=', '0.7')) == [1, 3]


@pytest.mark.parametrize('own', [False, True], ids=['Enum', 'TypeDecorator'])
def test_a_saved_choice_of_an_enum_that_lacks_it_now_finds_no_row(session: Session, own: bool):
    """PRD-F47: a pane's saved state may name a value that the app has removed since. Breaks when it is bound as the
    `Enum` itself, which raises with `validate_strings=True`: every request fails until the state is deleted."""
    phase = SQLEnum('open', 'closed', native_enum=False, validate_strings=True, name='dtb_test_phase')

    class Phase(TypeDecorator[str]):
        impl = phase
        cache_ok = True

    table = _held(session, Phase() if own else phase, ['open', 'closed', None])
    assert _found(session, table, **_pick('retired')) == []
    assert _found(session, table, **_pick('open')) == [1]
    assert _found(session, table, **criterion('n', '!=', 'retired')) == [1, 2, 3]
    assert _found(session, table, **_listed('retired', 'closed')) == [2]


def test_an_error_in_the_code_of_a_type_over_a_strict_enum_is_raised(session: Session):
    """PRD-F47: only what the `Enum` itself says of a text means that no row holds it. Breaks when a `KeyError` of the
    app's own conversion is taken for that: the page then shows no rows, and nobody learns of the fault."""
    codes = {'closed': 'closed', 'retired': 'retired'}

    class Phase(TypeDecorator[str]):
        impl = SQLEnum('open', 'closed', native_enum=False, validate_strings=True, name='dtb_test_phase')
        cache_ok = True

        def process_bind_param(self, value: str | None, dialect: Dialect) -> str | None:
            return None if value is None else codes[value]

    table = _held(session, Phase(), ['open', 'closed'], stored=String(10), options=False)
    assert _found(session, table, **_pick('closed')) == [2]
    assert _found(session, table, **_pick('retired')) == []
    with pytest.raises(StatementError, match='KeyError'):
        _ = _found(session, table, **_pick('open'))


def test_the_list_of_an_int_enum_is_in_the_order_of_its_numbers(session: Session):
    """PRD-R8: numbers are listed as numbers. Breaks when the shown values are ordered as texts: 1, 10, 2."""

    class Level(IntEnum):
        LOW = 1
        MID = 2
        TOP = 10

    table = _held(session, SQLEnum(Level, native_enum=False, name='dtb_test_level'), [Level.TOP, Level.LOW, Level.MID])
    assert _totals(session, table) == [('1', 1), ('2', 1), ('10', 1)]
