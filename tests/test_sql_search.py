"""The smart search on the SQL backend through the public API (PRD-F1 to F7, F14, F35): words, phrases, `!`, and the
bounds of search text. Its last part holds the filters that reach the last day there is (PRD-F24).

The spec statements cited speak of their own four-row fixture; the rows here are the same cases on this table. A
case that needs a row of its own inserts it into a table of one searchable column, `team`, which a base filter
limits to the rows the test inserted (ids from 11, named by their position in the list given).
"""

from collections.abc import Callable
from collections.abc import Iterator
from collections.abc import Sequence
from datetime import date
from datetime import datetime
from datetime import time as day_time
from datetime import timedelta
from decimal import Decimal
import ipaddress
import re
from typing import Any
import uuid

import pytest
from sqlalchemy import CHAR
from sqlalchemy import BigInteger
from sqlalchemy import ColumnElement
from sqlalchemy import Date
from sqlalchemy import DateTime
from sqlalchemy import Enum
from sqlalchemy import Float
from sqlalchemy import FromClause
from sqlalchemy import Integer
from sqlalchemy import Interval
from sqlalchemy import MetaData
from sqlalchemy import Numeric
from sqlalchemy import Select
from sqlalchemy import String
from sqlalchemy import Table
from sqlalchemy import Time
from sqlalchemy import TypeDecorator
from sqlalchemy import Unicode
from sqlalchemy import Uuid
from sqlalchemy import case
from sqlalchemy import cast
from sqlalchemy import create_engine
from sqlalchemy import event
from sqlalchemy import func
from sqlalchemy import literal
from sqlalchemy import literal_column
from sqlalchemy import select
from sqlalchemy import type_coerce
from sqlalchemy.dialects import mssql
from sqlalchemy.dialects import mysql
from sqlalchemy.dialects import oracle
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects import sqlite
from sqlalchemy.engine import Dialect
from sqlalchemy.exc import StatementError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session
from sqlalchemy.schema import Column as SQLColumn
from sqlalchemy.types import NullType
from sqlalchemy.types import TypeEngine
from sqlalchemy.types import UserDefinedType

from datatables_backend import Column
from datatables_backend import DTParams
from datatables_backend import DTResponse
from datatables_backend import FullTextSearch
from datatables_backend import OptionsCache
from datatables_backend import TotalCache
from datatables_backend.sqlalchemy import SQLTable

from .conftest import LARGEST_WORDS
from .conftest import columncontrol
from .conftest import columncontrol_list
from .conftest import criterion
from .conftest import people
from .conftest import request
from .test_sql import Compiling
from .test_sql import mariadb_dialect

ALL = ('id', 'name', 'email', 'age', 'born', 'seen', 'team')
table = SQLTable(
    people,
    [
        Column('id'),
        Column('name'),
        Column('email', field='email_address'),
        Column('age'),
        Column('born'),
        Column('seen'),
        Column('team'),
    ],
)
#: One searchable column, over the rows a test inserts
teams = SQLTable(people, [Column('id', searchable=False), Column('team')], base_filter=people.c.id > 10)


def hook(text: str) -> str:
    return f's{text}'


#: The search value hook of `secret` is no smart search (PRD-D12): one searchable column hooked, one not
mixed = SQLTable(people, [Column('id', searchable=False), Column('name'), Column('secret', search_value=hook)])
only_hooked = SQLTable(people, [Column('id', searchable=False), Column('secret', search_value=hook)])
unsearchable = SQLTable(people, [Column('id', searchable=False), Column('team', searchable=False)])
SPACES = [' ', '\n', '\r', chr(0x2028), chr(0x2029)]


def ids(response: DTResponse) -> list[int]:
    assert response.error is None, response.error
    return [row['id'] for row in response.data]


def refused(response: DTResponse, code: str = 'invalid_filter') -> str:
    assert response.errorCode == code
    assert response.error is not None
    return response.error


def glob(text: str) -> dict[str, Any]:
    return {'search': {'value': text}}


def column(text: str, name: str = 'team') -> dict[str, Any]:
    return {'column_search': {name: {'value': text}}}


def found_by(session: Session, rows: Sequence[str | None], *bodies: dict[str, Any]) -> list[list[int]]:
    """For each of ``bodies``, the positions (from 1) of the rows of ``rows`` that it finds in ``teams``; the rows are
    inserted once."""
    session.execute(people.insert(), [{'id': 10 + n, 'team': text, 'secret': 's'} for n, text in enumerate(rows, 1)])
    return [
        [row_id - 10 for row_id in ids(teams.fetch_sync(request('id', 'team', **body), session))] for body in bodies
    ]


def found(session: Session, rows: Sequence[str | None], body: dict[str, Any]) -> list[int]:
    """The positions (from 1) of the rows of ``rows`` that ``body`` finds in ``teams``."""
    return found_by(session, rows, body)[0]


def words(count: int) -> str:
    return ' '.join(f'q{n}' for n in range(count))


# -- words and the row as the unit (PRD-F1, PRD-F2, PRD-F3) ---


@pytest.mark.parametrize(('text', 'expected'), [('red 31', [1]), ('31 red', [1]), ('bob blue', [2])])
def test_every_word_must_be_found_in_some_column_and_not_always_the_same_one(
    session: Session, text: str, expected: list[int]
):
    """SPEC-F1.2, SPEC-F3.1: `red` is in the team and `31` in the age of row 1 only. Matching the whole text, or
    all words in one column, finds nothing."""
    assert ids(table.fetch_sync(request(*ALL, **glob(text)), session)) == expected


@pytest.mark.parametrize(
    ('name', 'text', 'expected'),
    [
        ('name', 'anna 100', [3]),
        ('email', 'example org', [1, 4, 5]),
        ('name', 'ann example', []),  # `example` is in the email of row 1: a column search stays in its column
    ],
)
def test_a_column_search_needs_every_word_in_that_column(session: Session, name: str, text: str, expected: list[int]):
    """SPEC-F2.1, SPEC-F2.2."""
    assert ids(table.fetch_sync(request(*ALL, **column(text, name)), session)) == expected


@pytest.mark.parametrize(
    ('text', 'expected'),
    [('"a" "b"x', [1, 5, 6]), ('x"b"y', [3]), ('x"a b"', [5]), ('"a""b"', [1, 2, 5, 6])],
)
def test_a_phrase_is_read_only_where_a_word_begins(session: Session, text: str, expected: list[int]):
    """SPEC-F3.2: each input is split in its own way, so a change to the rule moves one of the four answers."""
    rows = ['a b x', 'a b', 'xby', 'x b y', 'xa b', 'x a b']
    assert found(session, rows, glob(text)) == expected


# -- phrases and quotes (PRD-F4) and `!` (PRD-F5, PRD-F6, PRD-F35) ---


@pytest.mark.parametrize(
    ('rows', 'body', 'expected'),
    [
        (['red apple', 'x'], glob('"red apple"'), [1]),
        (['red apple'], glob('"apple red"'), []),  # one word, not two: split, `red` and `apple` are both in the row
        (['red apple', 'x'], glob('“red apple”'), [1]),
        (['a b”', 'a b', '“a b'], glob('"a b”'), [1]),
        (['a b”', 'a b', '“a b'], glob('“a b"'), [3]),
        (['50 plum', '5"'], column('50"'), [1]),
        (['plum', 'x'], column('"plum'), [1]),
        (['5" pipe', '50', 'x'], glob('!5"'), [2, 3]),
        (['x “abc', 'abc'], glob('“abc'), [1]),
        (['"a b”', 'a b”'], glob('!"a b”'), [2]),
        ([' a ', 'xax', 'a'], glob('" a "'), [1]),
    ],
)
def test_a_phrase_is_one_word_with_its_quotes_read_as_datatables_reads_them(
    session: Session, rows: list[str | None], body: dict[str, Any], expected: list[int]
):
    """SPEC-F4.1, SPEC-F4.2, SPEC-F4.3, SPEC-F4.4, SPEC-F4.5, SPEC-F4.6, SPEC-F4.7, SPEC-F4.8. The last row: a phrase
    keeps the spaces inside its quotes."""
    assert found(session, rows, body) == expected


def test_an_unclosed_quote_opens_no_phrase_and_each_word_after_it_matches_alone(session: Session):
    """SPEC-F4.9: `"apple red` is the words `apple` and `red`, which row 1 holds in the other order; read as a phrase
    to the end of the text it finds no row (as `"apple red"` does, SPEC-F4.1)."""
    rows = ['red apple', 'apple', 'red']
    assert found_by(session, rows, glob('"apple red'), glob('apple red'), glob('"apple red"')) == [[1], [1], []]


@pytest.mark.parametrize(
    ('rows', 'body', 'expected'),
    [
        (['red apple', 'reddish pear', 'blue', 'pipe', None], glob('!reddish'), [1, 3, 4, 5]),
        (['red apple', 'reddish pear', 'blue', 'RED pipe'], glob('red !apple'), [2, 4]),
        (['red apple', 'red', 'x apple red'], glob('!"red apple"'), [2, 3]),
        (['pipe', 'x', None], column('!pipe'), [2, 3]),  # NULL contains no word, so it passes
        (['a-b', 'a.b', 'abc'], glob('!-'), [2, 3]),
        (['a-b', 'a.b', 'abc'], glob('!.'), [1, 3]),
        (['x', 'y', None], glob('!x'), [1, 2, 3]),  # a word of one character adds nothing
    ],
)
def test_a_word_with_a_bang_excludes_the_rows_that_hold_it(
    session: Session, rows: list[str | None], body: dict[str, Any], expected: list[int]
):
    """SPEC-F5.1, SPEC-F5.2, SPEC-F5.3, SPEC-F6.1, SPEC-F35.1, SPEC-F35.2: a NULL column passes, and `!x` is no
    condition."""
    assert found(session, rows, body) == expected


def test_an_empty_quote_next_to_other_words_adds_nothing(session: Session):
    """SPEC-F6.5: the empty quote is dropped, so the row whose `team` is NULL still passes `!pipe` (kept as an empty
    word it would be a condition the NULL cannot meet)."""
    rows = ['pipe', 'x', None]
    assert found_by(session, rows, column('!pipe ""'), column('!pipe')) == [[2, 3], [2, 3]]


def test_a_negated_word_is_looked_for_in_the_text_of_a_date_too(session: Session):
    """SPEC-F35.1: every row with a date holds `-` in its day text, so only row 3, which has none, is left."""
    assert ids(table.fetch_sync(request(*ALL, **glob('!-')), session)) == [3]


@pytest.mark.parametrize('kind', [glob, column])
@pytest.mark.parametrize('text', ['"', '"""', '!""', '""', '!', '!x'])
def test_text_that_reduces_to_no_word_finds_every_row(session: Session, kind: Any, text: str):
    """SPEC-F6.2: kept as a condition, an empty word would drop the row whose `team` is NULL (and `"` finds only the
    row that holds one)."""
    assert found(session, ['x', None, '5"'], kind(text)) == [1, 2, 3]


@pytest.mark.parametrize('name', ['active', 'age', 'born'])
@pytest.mark.parametrize('text', ['"', '!x'])
def test_text_with_no_word_adds_nothing_on_a_column_of_any_type(session: Session, name: str, text: str):
    """SPEC-F6.2 for PRD-F6's "column of any type": a boolean column must not ask for `true` or `false` of it."""
    typed = SQLTable(people, [Column('id'), Column(name)])
    assert ids(typed.fetch_sync(request('id', name, **column(text, name)), session)) == [1, 2, 3, 4, 5]


#: A column search with `regex` false whose text PRD-F6 reduces to no word
NO_WORD = ['   ', '"', '""', '"""', '!""', '!', '!x']
#: Where a column search with a word is refused: the table, the request's columns, the searched one, its other fields
#: and what the search holds beside the text
REFUSING = {
    'undeclared': (table, ('id', 'extra'), 'extra', {}, {}),
    'nameless': (table, ('id', ''), '', {'': {'data': None}}, {}),
    'unsearchable': (unsearchable, ('id', 'team'), 'team', {}, {}),
    'beside multi_values': (table, ALL, 'team', {}, {'multi_values': ['red']}),
}


@pytest.mark.parametrize('place', REFUSING)
@pytest.mark.parametrize(
    ('search', 'idle'), [*(({'value': text}, True) for text in NO_WORD), ({'value': '   ', 'regex': True}, False)]
)
def test_a_column_search_with_no_word_is_idle_where_a_word_would_be_refused(
    session: Session, place: str, search: dict[str, Any], idle: bool
):
    """SPEC-F6.6: the text adds nothing, so the request answers as without it (beside a list, as the list alone);
    with `regex: true` spaces are a categorical value (SPEC-F6.4) and stay refused."""
    source, names, name, flags, beside = REFUSING[place]

    def answer(text: dict[str, Any]) -> DTResponse:
        return source.fetch_sync(request(*names, column_search={name: {**beside, **text}}, flags=flags), session)

    if idle:
        assert ids(answer(search)) == ids(answer({}))
    else:
        refused(answer(search))


@pytest.mark.parametrize('place', ['undeclared', 'unsearchable'])
@pytest.mark.parametrize('text', ['   ', '!x'])
def test_a_columncontrol_search_with_no_word_is_idle_where_a_word_would_be_refused(
    session: Session, place: str, text: str
):
    """SPEC-F6.6 for ColumnControl's `contains`, which is a column search (PRD-F45): text with no word adds nothing, so
    it is answered as without it where the same text with a word is refused (SPEC-F45.12). Catches a `contains` that
    is kept for its text alone, whatever the text reduces to."""
    source, names, name, _, _ = REFUSING[place]
    assert ids(source.fetch_sync(request(*names, flags=columncontrol(name, 'contains', text)), session)) == ids(
        source.fetch_sync(request(*names), session)
    )
    refused(source.fetch_sync(request(*names, flags=columncontrol(name, 'contains', 'red')), session))


def test_text_with_no_word_beside_a_list_is_refused_on_a_hooked_column(session: Session):
    """PRD-D17: a hooked column's text has no grammar, so `!x` is a whole value, not text with no word as on any other
    column (SPEC-F6.6), and beside a list it is refused as both. Catches the text being measured as for a column
    without a hook."""
    params = request('id', 'name', 'secret', column_search={'secret': {'value': '!x', 'multi_values': ['x']}})
    message = refused(mixed.fetch_sync(params, session))
    assert message == 'The filter on "secret" holds both text and a list of values. Send only one of them.'


def test_a_columncontrol_search_on_a_hooked_column_answers_as_the_column_search(session: Session):
    """PRD-F45, PRD-D17: ColumnControl's `contains` is the column search, so on a hooked column `!x` is a whole value
    for it too, and finds what the column search finds (nothing: no `secret` is `s!x`), not every row as text with no
    word would. Catches the text of the control measured as for a column without a hook."""
    names = ('id', 'name', 'secret')
    control = mixed.fetch_sync(request(*names, flags=columncontrol('secret', 'contains', '!x')), session)
    plain = mixed.fetch_sync(request(*names, **column('!x', 'secret')), session)
    assert ids(control) == ids(plain) == []


def test_a_list_beside_the_regex_flag_and_no_text_is_the_list(session: Session):
    """SPEC-F16.4, PRD-F20: empty text with the flag is idle, so the list answers as it does without the flag. Catches
    the regex read first, as the one empty value it would make of the empty text, which finds nothing."""
    listed = {'team': {'multi_values': ['red']}}
    flagged = {'team': {'value': '', 'regex': True, 'multi_values': ['red']}}
    expected = ids(table.fetch_sync(request(*ALL, column_search=listed), session))
    assert expected
    assert ids(table.fetch_sync(request(*ALL, column_search=flagged), session)) == expected


@pytest.mark.parametrize('name', ['team', 'extra'])
@pytest.mark.parametrize('text', ['!\x01', '!\t', '\t'])
def test_a_column_search_with_no_word_but_a_control_character_is_refused(session: Session, name: str, text: str):
    """SPEC-F6.6 with PRD-F15: for `!` + U+0001 and `!` + tab the word is dropped, but the control character is refused
    first, on a declared column and on an undeclared one alike. A bare tab is no space character (`_SPACES`), so it is
    refused too, never idle. ColumnControl's `contains` is refused alike (SPEC-F45.11)."""
    params = request('id', 'team', 'extra', column_search={name: {'value': text}})
    refused(table.fetch_sync(params, session), 'invalid_character')
    control = request('id', 'team', 'extra', flags=columncontrol(name, 'contains', text))
    refused(table.fetch_sync(control, session), 'invalid_character')


def test_a_search_with_no_word_asks_for_no_searchable_column(session: Session):
    """SPEC-F6.2 with PRD-F13: a refusal for lack of a column is for a search that has a word."""
    assert ids(unsearchable.fetch_sync(request('id', 'team', **glob('!x')), session)) == [1, 2, 3, 4, 5]


def test_a_search_with_a_word_on_a_table_with_no_searchable_column_is_refused(session: Session):
    """SPEC-F13.1: nothing can answer `red`, so it is the user's mistake and not an empty page."""
    refused(unsearchable.fetch_sync(request('id', 'team', **glob('red')), session))


@pytest.mark.parametrize('text', ['', '   ', '"'])
def test_an_empty_search_on_a_table_with_no_searchable_column_asks_for_nothing(session: Session, text: str):
    """SPEC-F13.3, SPEC-F13.4: no word, so no column is needed and every row is answered (`!x` is the other such text,
    in the test above). Catches a lone `"` counted as a word, which is refused for want of a column."""
    assert ids(unsearchable.fetch_sync(request('id', 'team', **glob(text)), session)) == [1, 2, 3, 4, 5]


@pytest.mark.parametrize('space', SPACES)
def test_each_of_the_five_space_characters_splits_words(session: Session, space: str):
    """SPEC-F7.3: `aa bb` finds the row holding `aa` and `bb` apart and the row holding `aabb`, never `bb` alone."""
    assert found(session, ['aa bb', 'aabb', 'bb'], glob(f'aa{space}bb')) == [1, 2]


@pytest.mark.parametrize('space', SPACES)
def test_a_line_break_in_search_text_is_a_space(session: Session, space: str):
    """SPEC-F7.1: `red` and `apple` split by any of the five are the words of `red apple`."""
    rows = ['red apple', 'red', 'apple']
    assert found_by(session, rows, glob(f'red{space}apple'), glob('red apple')) == [[1], [1]]


def test_an_exact_value_with_a_line_break_is_never_rewritten(session: Session):
    """SPEC-F7.2: `a` + LF + `b` is that value and not `a b`, in `multi_values` and in SearchBuilder `=`."""
    rows = ['a\nb', 'a b']
    listed = {'column_search': {'team': {'multi_values': ['a\nb']}}}
    assert found_by(session, rows, listed, criterion('team', '=', 'a\nb')) == [[1], [1]]


def test_a_leading_minus_is_part_of_the_word(session: Session):
    """SPEC-F8.2: `-red` is searched as text, so `red` alone does not match."""
    assert found(session, ['-red', 'red', 'blue'], glob('-red')) == [1]


@pytest.mark.parametrize(('text', 'expected'), [('red*', [1]), ('re?', [4])])
def test_wildcard_characters_in_search_text_are_text(session: Session, text: str, expected: list[int]):
    """SPEC-F8.3: `*` and `?` match themselves and no other character."""
    assert found(session, ['red*', 'red', 'redx', 're?', 'rex'], glob(text)) == expected


def test_a_star_in_contains_is_text(session: Session):
    """SPEC-F8.4: `a*b` is found inside `xa*by` and not in `xaby`."""
    assert found(session, ['xa*by', 'xaby'], criterion('team', 'contains', 'a*b')) == [1]


@pytest.mark.parametrize(('value', 'rows'), [('x_y', ['x_y', 'xay']), ('50%', ['50%', '50 plum'])])
def test_the_like_wildcards_in_contains_are_text(session: Session, value: str, rows: list[str]):
    """SPEC-F8.5: `_` and `%` match themselves; SQL's `LIKE` would match `xay` and `50 plum` too."""
    assert found(session, rows, criterion('team', 'contains', value)) == [1]


@pytest.mark.parametrize(
    ('body', 'rows'),
    [
        (glob('50%'), ['Blue 50% plum', '50 plum']),  # SPEC-F11.1: `%` is text in a word of the global search
        (column('x_y'), ['x_y', 'xay']),  # SPEC-F11.2: and `_` in a word of a column search
        (column('50%'), ['50%', '50 plum']),
        (glob('x_y'), ['x_y', 'xay']),
    ],
)
def test_the_like_wildcards_in_a_word_of_a_search_are_text(session: Session, body: dict[str, Any], rows: list[str]):
    """SPEC-F11.1, SPEC-F11.2: a word is escaped for `LIKE` too, on the path of the search words, which the
    SearchBuilder test above does not take: `50%` would find `50 plum`, `x_y` would find `xay`."""
    assert found(session, rows, body) == [1]


def test_brackets_and_a_backslash_in_a_word_are_text(session: Session):
    """SPEC-F11.3: `[a]` is the text and no character class (SQL Server reads one), and `a\\b` is the text and no
    escape. On SQL Server only the first half can fail; the other databases hold both."""
    rows = ['[a]', 'a', 'a\\b', 'ab']
    assert found_by(session, rows, column('[a]'), column('a\\b')) == [[1], [3]]


def test_a_word_matches_inside_a_longer_value(session: Session):
    """SPEC-F11.5: `ple` is found in the middle of `apples`, at the start of `plex` and at the end of `maple`, and not
    in `pie`: a match anchored at either end, or on the whole value, would miss one of the three."""
    assert found(session, ['apples', 'plex', 'maple', 'pie'], glob('ple')) == [1, 2, 3]


@pytest.mark.parametrize('text', ['red NOT apple', 'red not apple'])
def test_not_is_a_word_and_negates_nothing(session: Session, text: str):
    """SPEC-F8.6: only the row holding `not` is found; as a negation `red NOT apple` would find row 2."""
    assert found(session, ['red apple', 'red', 'apple', 'red not apple'], glob(text)) == [4]


# -- a hooked column in the global search (PRD-D12) ---

TWENTY = ' '.join(
    'abcdefghijklmnopqrst'
)  # twenty one-letter words: 39 characters, within `secret`'s 50 with the hook's `s`
#: Stored as the hook `s{text}` would make them: a superset of `1`, a padded `1`, the bare marks of the grammar, a line
#: feed beside the same letters with a space, a negated word, and twenty words
HOOKED_ROWS = {
    11: 's1x',
    12: 's 1 ',
    13: 's"1"',
    14: 's!x',
    15: 's"',
    16: 'sa\nb',
    17: 'sa b',
    18: 's!ab',
    19: f's{TWENTY}',
}
PADDED = f'{chr(0xA0)} {chr(0x3000)}'  # White_Space that PRD-F7 does not count as a space
NAMES = {'mixed': ('id', 'name', 'secret'), 'hooked': ('id', 'secret')}


def recording() -> tuple[list[str], dict[str, SQLTable]]:
    """The texts a hook is given, and `mixed` and `only_hooked` over a hook that records them."""
    seen: list[str] = []

    def recorded(text: str) -> str:
        seen.append(text)
        return hook(text)

    return seen, {
        'mixed': SQLTable(
            people, [Column('id', searchable=False), Column('name'), Column('secret', search_value=recorded)]
        ),
        'hooked': SQLTable(people, [Column('id', searchable=False), Column('secret', search_value=recorded)]),
    }


@pytest.mark.parametrize(
    ('text', 'expected'),
    [
        ('1', [1]),  # not row 11, whose `s1x` holds `s1`
        (f'{PADDED}1{PADDED}', [1]),  # SPEC-D12.3: Unicode White_Space, not only the five of PRD-F7; not row 12
        (' 1 ', [1]),
        ('"1"', [13]),  # SPEC-D12.1: no grammar, so the quotes are part of the value
        ('!ab', [18]),  # a negated word excludes nothing by the hooked column: the whole text is compared
        ('a\nb', [16]),  # SPEC-D12.7: PRD-F7's rewriting of a line break does not apply
        (TWENTY, [19]),  # SPEC-D12.5: no word cap where every searchable column is hooked
    ],
)
def test_a_hooked_column_is_equality_on_the_trimmed_whole_text_in_the_global_search(
    session: Session, text: str, expected: list[int]
):
    """SPEC-D12.1, SPEC-D12.3, SPEC-D12.5, SPEC-D12.7, SPEC-D12.9 on a table whose every searchable column is hooked,
    so the equality alone decides. A match on a part of the value finds more rows (`1` also row 11), and one that did not
    trim hands the hook the padding."""
    session.execute(people.insert(), [{'id': row, 'secret': stored} for row, stored in HOOKED_ROWS.items()])
    assert ids(only_hooked.fetch_sync(request('id', 'secret', **glob(text)), session)) == expected


def test_a_hooked_column_beside_other_columns_is_equality_on_the_whole_text(session: Session):
    """SPEC-D12.1 on a mixed table: `1` finds row 1 by equality and row 3, whose name `anna_100%` holds it, but not
    row 11 (`s1x`); `1x` finds row 11, which only the hooked column holds whole."""
    session.execute(people.insert(), [{'id': 11, 'secret': 's1x'}])
    assert ids(mixed.fetch_sync(request(*NAMES['mixed'], **glob('1')), session)) == [1, 3]
    assert ids(mixed.fetch_sync(request(*NAMES['mixed'], **glob('1x')), session)) == [11]


def test_the_words_of_the_text_are_not_spread_over_a_hooked_column(session: Session):
    """SPEC-D12.2: `anna` is in the name of row 3 and `3` is the hooked `s3`, but the whole text `anna 3` is neither
    found in the name nor equal to a hooked value. A hooked column matched word by word finds row 3."""
    assert ids(mixed.fetch_sync(request(*NAMES['mixed'], **glob('anna 3')), session)) == []


def test_a_negated_word_excludes_no_row_by_a_hooked_column(session: Session):
    """SPEC-D12.4: `!s3` leaves out the rows whose name holds `s3`, and never row 21, whose hooked value is `ss3`,
    which is what the hook makes of `s3`."""
    session.execute(people.insert(), [{'id': 21, 'name': 'zed', 'secret': 'ss3'}])
    assert ids(mixed.fetch_sync(request(*NAMES['mixed'], **glob('!s3')), session)) == [1, 2, 3, 4, 5, 21]


@pytest.mark.parametrize('shape', ['mixed', 'hooked'])
@pytest.mark.parametrize('text', ['  Alpha  ', f'{PADDED}Alpha{PADDED}', 'Alpha beta', '!Alpha'])
def test_the_hook_is_given_the_trimmed_whole_text_once(session: Session, shape: str, text: str):
    """SPEC-D12.3, SPEC-D12.4: one call, with the text trimmed and not split into words. `!Alpha` is compared whole,
    so its hook sees the `!`."""
    seen, tables = recording()
    tables[shape].fetch_sync(request(*NAMES[shape], **glob(text)), session)
    assert seen == [text.strip()]


@pytest.mark.parametrize('shape', ['mixed', 'hooked'])
@pytest.mark.parametrize('text', ['""', '!x', '!"', '"', '!', '   '])
def test_text_with_no_word_adds_nothing_to_a_hooked_column_in_the_global_search(
    session: Session, shape: str, text: str
):
    """SPEC-F6.2, SPEC-D12.9: text whose every token adds nothing adds nothing here either, on a table of hooked
    columns only as on a mixed one, and the hook is not called (it would turn `!x` into `s!x`, which no row holds)."""
    seen, tables = recording()
    assert ids(tables[shape].fetch_sync(request(*NAMES[shape], **glob(text)), session)) == [1, 2, 3, 4, 5]
    assert seen == []


def test_text_of_white_space_beyond_the_five_adds_nothing_to_the_hooked_side(session: Session):
    """SPEC-F6.3 with PRD-D12's trimming: trimmed to nothing, the text is blank for the hooked column, so with no
    other column every row is found and the hook is not called. The other columns read it as PRD-F6 does, where
    U+00A0 is a word that no name holds."""
    seen, tables = recording()
    assert ids(tables['hooked'].fetch_sync(request(*NAMES['hooked'], **glob(chr(0xA0))), session)) == [1, 2, 3, 4, 5]
    assert ids(tables['mixed'].fetch_sync(request(*NAMES['mixed'], **glob(chr(0xA0))), session)) == []
    assert seen == []


# -- a column search on a hooked column (PRD-D17) ---


@pytest.mark.parametrize(
    ('text', 'expected'),
    [
        ('1', [1]),  # not row 11, whose `s1x` holds `s1`
        (' 1 ', [1]),  # not row 12: the hook is given `1`, not ` 1 `
        (f'{chr(0xA0)}1{chr(0x3000)}', [1]),  # SPEC-D17.1: Unicode White_Space, not only the five of PRD-F7
        (f'{chr(0x2003)}1{chr(0x2003)}', [1]),
        ('1x', [11]),
        ('"1"', [13]),  # SPEC-D17.1: no grammar, so the quotes are part of the value
        ('!x', [14]),  # ... and `!` too: it is no negation, and the text is no "no word"
        ('"', [15]),
        ('a\nb', [16]),  # SPEC-D17.3: PRD-F7's rewriting of a line break does not apply
        ('a b', [17]),
    ],
)
def test_a_column_search_on_a_hooked_column_is_equality_on_the_trimmed_whole_text(
    session: Session, text: str, expected: list[int]
):
    """SPEC-D17.1, SPEC-D17.3. A search that took the text apart into words or matched a part of it finds more rows
    here (`1` also row 11, `!x` every row), and one that did not trim hands the hook the padding."""
    session.execute(people.insert(), [{'id': row, 'secret': stored} for row, stored in HOOKED_ROWS.items()])
    assert ids(mixed.fetch_sync(request('id', 'name', 'secret', **column(text, 'secret')), session)) == expected


@pytest.mark.parametrize('blank', [chr(0xA0), chr(0x3000), chr(0x2003)])
def test_a_column_search_on_a_hooked_column_of_blank_text_adds_nothing(session: Session, blank: str):
    """SPEC-F6.3 with PRD-D12's trimming: text of only White_Space beyond PRD-F7's five is blank too, so every row
    is found; handed to the hook it would be the value `s` plus the space, which no row holds."""
    assert ids(mixed.fetch_sync(request('id', 'name', 'secret', **column(blank, 'secret')), session)) == [
        1,
        2,
        3,
        4,
        5,
    ]


@pytest.mark.parametrize(
    'search',
    [
        {'multi_values': ['1', '2']},
        {'value': '^(1|2)$', 'regex': True},
    ],
)
def test_a_list_of_values_on_a_hooked_column_gives_the_hook_each_value_once(session: Session, search: dict[str, Any]):
    """SPEC-D15.1: `multi_values` and a categorical filter find the rows whose stored value is the hook's answer for
    either value, and the hook is called for `1` and for `2` once each. A list given to the hook whole, or a value
    transformed twice, shows in what it saw."""
    seen, tables = recording()
    response = tables['hooked'].fetch_sync(request('id', 'secret', column_search={'secret': search}), session)
    assert ids(response) == [1, 2]
    assert seen == ['1', '2']


# -- the bounds of search text (PRD-F14), each with its own code (PRD-E2) ---

EMOJI = chr(0x1F600)
TABLES = {'all': (table, ALL), 'mixed': (mixed, ('id', 'name', 'secret')), 'hooked': (only_hooked, ('id', 'secret'))}


@pytest.mark.parametrize(
    ('which', 'body', 'bound'),
    [
        ('all', glob(words(16)), None),
        ('all', glob(f'{words(16)} !x "" !"" "'), None),  # tokens that reduce to no word are not counted
        ('all', glob(f'{words(15)} "a b"'), None),  # a phrase is one word
        ('all', glob(f'{words(16)} "a b"'), '16'),
        ('all', column(words(16), 'name'), None),
        (
            'all',
            column(f'{words(16)} !x "" !"" "', 'name'),
            None,
        ),  # blank tokens and `!` are no words in a column either
        ('all', column(f'{words(15)} "a b"', 'name'), None),  # a phrase is one word there too
        ('all', column(f'{words(16)} "a b"', 'name'), '16'),
        ('all', glob('a' * 255), None),
        ('all', glob(' ' * 256), '255'),  # the raw text is measured, blank or not
        ('all', column(' ' * 256, 'name'), '255'),
        ('all', glob(EMOJI * 255), None),  # code points, not UTF-16 units or bytes
        ('all', glob(EMOJI * 256), '255'),
        ('mixed', glob(words(17)), '16'),  # PRD-D12: otherwise the whole request is refused
        ('hooked', glob(words(17)), None),  # ... and the cap is lifted when every searchable column is hooked
        ('hooked', glob('a' * 256), '255'),
        ('hooked', column(words(20), 'secret'), None),  # SPEC-D17.2: no word cap on a hooked column's own search
        ('hooked', column('a' * 256, 'secret'), '255'),
        # SPEC-D12.8: `Alpha` and 251 spaces around it, so 5 characters after trimming: the raw text is measured
        ('hooked', glob(' ' * 125 + 'Alpha' + ' ' * 126), '255'),
    ],
)
def test_search_text_is_bound_in_code_points_and_words(
    session: Session, which: str, body: dict[str, Any], bound: str | None
):
    """SPEC-F14.1, SPEC-F14.2, SPEC-F14.3, SPEC-D12.6, SPEC-D12.8, SPEC-D17.2. A refusal names its bound and echoes
    nothing sent."""
    source, names = TABLES[which]
    response = source.fetch_sync(request(*names, **body), session)
    if bound is None:
        assert response.error is None
    else:
        message = refused(response, 'value_too_long' if bound == '255' else 'too_many_words')
        assert bound in message
        assert 'q0' not in message
        assert 'aaa' not in message


def test_search_text_over_the_word_bound_is_counted_with_no_column_to_search(session: Session):
    """PRD-F14, PRD-F13: with no searchable column the cap is not lifted (nothing is hooked), so the words are the
    mistake and not the missing column."""
    response = unsearchable.fetch_sync(request('id', 'team', **glob(words(17))), session)
    assert refused(response, 'too_many_words')


def test_a_day_after_the_last_day_is_answered_before_a_search_box_with_no_column_to_search(session: Session):
    """PRD-E3: no column to search is a mistake of step 4, so the day of step 3 is answered though it is read
    last."""
    unmarked: dict[str, dict[str, Any]] = {name: {'searchable': False} for name in ALL}  # read by the search box only
    body = {**glob('x'), **criterion('born', '>', '9999-12-31')}
    response = table.fetch_sync(request(*ALL, flags=unmarked, **body), session)
    assert refused(response, 'invalid_date')


def test_a_trailing_blank_is_part_of_the_text_a_substring_condition_matches(session: Session):
    """SPEC-F11.10 (#263): PRD-F11 matches a substring, so a blank at the end of a stored value counts: `ends` `a`
    finds `a` but not `a `, and `contains` and `ends` a blank find the two values that end in one. SQL Server's LIKE
    lets the stored value end in blanks beyond the end of the pattern (`team` is a VARCHAR there), so `ends` `a` also
    finds `a ` (MEASURED, CI run 46284003996; PRD section 5): today's result, pinned."""
    conditions = [criterion('team', 'ends', 'a'), criterion('team', '!ends', 'a')]
    conditions += [criterion('team', 'contains', ' '), criterion('team', 'ends', ' ')]
    ends = ([1, 3], [2]) if session.get_bind().dialect.name == 'mssql' else ([3], [1, 2])
    assert found_by(session, ['a ', ' ', 'a'], *conditions) == [*ends, [1, 2], [1, 2]]


# -- ColumnControl's per-column search and list (PRD-F45) --------------------------------------------------------------


def _found(*, flags: dict[str, dict[str, Any]], session: Session, using: SQLTable = table, **body: Any) -> list[Any]:
    return sorted(ids(using.fetch_sync(request(*ALL, flags=flags, **body), session)))


def _refusal(*, flags: dict[str, dict[str, Any]], session: Session, using: SQLTable = table, **body: Any) -> str:
    response = using.fetch_sync(request(*ALL, flags=flags, **body), session)
    assert response.errorCode is not None
    return response.errorCode


def test_columncontrol_contains_gives_the_rows_of_a_column_search(session: Session):
    """SPEC-F45.2: the control's own `contains` is the column search it sits beside (PRD-F2): the same words, the same
    rows, on a column of text, of numbers and of days."""
    for column, words in (('name', 'an'), ('team', 'RED'), ('age', '31'), ('born', '2001')):
        plain = sorted(ids(table.fetch_sync(request(*ALL, column_search={column: {'value': words}}), session)))
        assert plain
        assert _found(flags=columncontrol(column, 'contains', words), session=session) == plain


@pytest.mark.parametrize(
    ('column', 'logic', 'value', 'expected'),
    [
        ('team', 'equal', 'RED', [1, 3]),
        ('team', 'notEqual', 'red', [2, 4, 5]),
        ('team', 'starts', 'bl', [2, 5]),
        ('team', 'ends', 'en', [4]),
        ('team', 'notContains', 'lu', [1, 3, 4]),
        ('email', 'empty', '', [2, 3]),
        ('email', 'notEmpty', '', [1, 4, 5]),
    ],
)
def test_columncontrol_logics_answer_as_the_searchbuilder_condition_they_name(
    session: Session, column: str, logic: str, value: str, expected: list[int]
):
    """SPEC-F45.3, SPEC-F45.4: `equal`, `notEqual`, `starts`, `ends`, `notContains` and `empty` give the rows of `=`,
    `!=`, `starts`, `ends`, `!contains` and `null`, and `notEmpty` those of `!null`: a NULL and the empty text are both
    empty on SQL (PRD-F26)."""
    conditions = {'equal': '=', 'notEqual': '!=', 'notContains': '!contains', 'empty': 'null', 'notEmpty': '!null'}
    flags = columncontrol(column, logic, value)
    assert _found(flags=flags, session=session) == expected
    as_criterion = criterion(column, conditions.get(logic, logic), *([value] if value else []))
    assert _found(flags={}, session=session, **as_criterion) == expected


def test_a_columncontrol_list_answers_as_a_list_of_exact_values(session: Session):
    """SPEC-F45.5: a list of values is the exact values of `multi_values` (PRD-F20), the empty entry meaning empty."""
    assert _found(flags=columncontrol_list('team', ['RED', 'green']), session=session) == [1, 3, 4]
    assert _found(flags=columncontrol_list('email', ['', 'ann@example.org']), session=session) == [1, 2, 3]


def test_a_plain_search_a_columncontrol_search_and_a_list_on_one_column_all_apply(session: Session):
    """SPEC-F45.6: three filters of one column are ANDed; PRD-F39 refuses a value beside a list in one search, not
    across them."""
    flags = {'name': {'search': {'value': 'an', 'regex': False}, **columncontrol('name', 'starts', 'anna')['name']}}
    assert _found(flags=flags, session=session) == [3]
    search = columncontrol('team', 'notEqual', 'blue')['team']['columnControl']['search']
    both = {'team': {'columnControl': {'search': search, 'list': {'0': 'red', '1': 'blue'}}}}
    assert _found(flags=both, session=session) == [1, 3]


@pytest.mark.parametrize('text', ['x', 'x' * 300])
def test_the_text_left_in_the_input_of_an_empty_search_is_neither_read_nor_measured(session: Session, text: str):
    """SPEC-F45.7: `empty` and `notEmpty` take no value, so the text ColumnControl leaves in its input is no
    `value_too_long` and no search."""
    assert _found(flags=columncontrol('email', 'empty', text), session=session) == [2, 3]
    assert _found(flags=columncontrol('email', 'notEmpty', text), session=session) == [1, 4, 5]


@pytest.mark.parametrize(
    ('column', 'logic', 'value'),
    [('age', 'starts', '3'), ('age', 'ends', '1'), ('age', 'notContains', '3'), ('born', 'starts', '2001')],
)
def test_a_columncontrol_logic_the_columns_type_does_not_take_is_refused(
    session: Session, column: str, logic: str, value: str
):
    """SPEC-F45.8: the condition a logic names is refused on a number or a date as SearchBuilder refuses it (PRD-F27)."""
    assert _refusal(flags=columncontrol(column, logic, value), session=session) == 'invalid_filter'


def test_a_columncontrol_number_that_is_no_number_is_invalid_number(session: Session):
    """SPEC-F45.8: the number rules of a condition come with it (PRD-F25): `equal` `abc` on a number column."""
    assert _refusal(flags=columncontrol('age', 'equal', 'abc'), session=session) == 'invalid_number'
    assert _refusal(flags=columncontrol_list('age', ['abc']), session=session) == 'invalid_number'


def test_columncontrol_on_a_hooked_column_is_equality_or_refused(session: Session):
    """SPEC-F45.9: `contains` is the whole text through the hook (PRD-D17), `equal` is the hooked value, `starts` is
    refused (PRD-D18), and `empty` is answered."""
    hooked = SQLTable(people, [Column('id'), Column('secret', search_value=lambda text: f's{text}')])
    columns = ('id', 'secret')

    def found(flags: dict[str, dict[str, Any]]) -> list[Any]:
        return sorted(ids(hooked.fetch_sync(request(*columns, flags=flags), session)))

    assert found(columncontrol('secret', 'contains', '1')) == [1]
    assert found(columncontrol('secret', 'equal', '2')) == [2]
    assert found(columncontrol_list('secret', ['3', '4'])) == [3, 4]
    assert found(columncontrol('secret', 'empty')) == []
    assert found(columncontrol('secret', 'notEmpty')) == [1, 2, 3, 4, 5]
    refused = hooked.fetch_sync(request(*columns, flags=columncontrol('secret', 'starts', '1')), session)
    assert refused.errorCode == 'invalid_filter'


def test_a_columncontrol_list_holds_at_most_256_values_and_512_in_all(session: Session):
    """SPEC-F45.10: a list of 256 is answered and one of 257 refused; three lists of 256 are over the request's 512."""
    names = [f'v{number}' for number in range(255)]
    assert _found(flags=columncontrol_list('team', ['red', *names]), session=session) == [1, 3]
    assert _refusal(flags=columncontrol_list('team', ['red', *names, 'v255']), session=session) == 'invalid_filter'
    three = {column: columncontrol_list(column, ['red', *names])[column] for column in ('team', 'name', 'email')}
    assert _refusal(flags=three, session=session) == 'invalid_filter'


def _wide_control_request(words_on: int, *, extra_word: bool) -> tuple[SQLTable, DTParams]:
    """``words_on`` columns that read `email_address`, each with a ColumnControl `contains` of 16 words (16
    conditions), and one more with a word, which is the 961st condition when ``words_on`` is 60."""
    names = [f'e{number}' for number in range(words_on + extra_word)]
    wide = SQLTable(people, [Column(name, field='email_address') for name in names])
    flags: dict[str, dict[str, Any]] = {}
    for number, name in enumerate(names):
        flags |= columncontrol(name, 'contains', LARGEST_WORDS if number < words_on else 'ann')
    return wide, request(*names, flags=flags)


def test_columncontrol_searches_count_toward_the_budget_of_conditions(session: Session):
    """SPEC-F45.10: 60 searches of 16 words are exactly the budget and answered; one more word is `request_too_large`,
    with nothing run."""
    wide, params = _wide_control_request(60, extra_word=False)
    assert wide.fetch_sync(params, session).error is None
    sent: list[str] = []
    event.listen(session.get_bind(), 'before_cursor_execute', lambda *args: sent.append(args[2]))
    wide, params = _wide_control_request(60, extra_word=True)
    assert wide.fetch_sync(params, session).errorCode == 'request_too_large'
    assert sent == []


def test_columncontrol_filters_count_toward_the_64_column_searches(session: Session):
    """SPEC-F45.10: a search and a list of one column are two of the 64 (PRD-F38): 32 columns of both are answered, and
    a 33rd column's search makes 65."""
    names = [f'e{number}' for number in range(33)]
    wide = SQLTable(people, [Column(name, field='email_address') for name in names])
    flags: dict[str, dict[str, Any]] = {}
    for name in names[:32]:
        flags[name] = {
            'columnControl': {**columncontrol(name, 'equal', 'x')[name]['columnControl'], 'list': {'0': 'y'}}
        }
    assert wide.fetch_sync(request(*names, flags=flags), session).error is None
    flags |= columncontrol(names[32], 'equal', 'x')
    assert wide.fetch_sync(request(*names, flags=flags), session).errorCode == 'invalid_filter'


def test_the_idle_columncontrol_parts_of_a_wide_table_count_for_nothing(session: Session):
    """SPEC-F45.10: ColumnControl sends an idle search and an empty list for every column on every request, so 70 of
    them are no 70 column searches (PRD-F38) and the request is answered."""
    names = [f'e{number}' for number in range(70)]
    wide = SQLTable(people, [Column(name, field='email_address') for name in names])
    flags = {
        name: {'columnControl': {**columncontrol(name, 'contains')[name]['columnControl'], 'list': {}}}
        for name in names
    }
    assert wide.fetch_sync(request(*names, flags=flags), session).error is None


def test_a_columncontrol_value_is_checked_for_a_control_character_and_for_its_length_first(session: Session):
    """SPEC-F45.11: a control character is `invalid_character` and a value over 255 code points `value_too_long`, each
    before the `invalid_filter` of another column's refused logic (PRD-E3 step 1 against step 4)."""
    refused_logic = columncontrol('age', 'starts', '3')
    for flags, code in (
        (columncontrol('name', 'contains', 'a\x07'), 'invalid_character'),
        (columncontrol('name', 'equal', 'a\x07'), 'invalid_character'),
        (columncontrol_list('team', ['red\x07']), 'invalid_character'),
        (columncontrol('name', 'equal', 'a' * 256), 'value_too_long'),
        (columncontrol('name', 'contains', 'a' * 256), 'value_too_long'),
    ):
        assert _refusal(flags={**refused_logic, **flags}, session=session) == code


@pytest.mark.parametrize('logic', ['equal', 'empty'])
def test_a_columncontrol_search_on_a_column_the_server_does_not_offer_is_refused(session: Session, logic: str):
    """SPEC-F45.12: a column the server declares unsearchable, one it does not declare and one with no name are refused
    as a column search on them is (PRD-F41), and never dropped."""
    closed = SQLTable(people, [Column('id'), Column('team', searchable=False)])
    names = ('id', 'team', 'nope', '')
    part = columncontrol('any', logic, 'x')['any']  # the column's ColumnControl part, whichever column holds it
    for name in ('team', 'nope', ''):
        flags: dict[str, dict[str, Any]] = {'': {'data': None}}  # the column with no name renders only
        flags[name] = {**flags.get(name, {}), **part}
        response = closed.fetch_sync(request(*names, flags=flags), session)
        assert response.errorCode == 'invalid_filter', name
    listed = closed.fetch_sync(request(*names, flags=columncontrol_list('team', ['red'])), session)
    assert listed.errorCode == 'invalid_filter'


@pytest.mark.parametrize(
    ('value', 'code'), [('a\x07', 'invalid_character'), ('a' * 300, 'value_too_long')], ids=['control', 'long']
)
def test_a_columncontrol_value_on_a_nameless_column_is_checked_before_the_refusals_of_later_steps(
    session: Session, value: str, code: str
):
    """SPEC-F45.12, SPEC-F45.11: the control character and the length are step 1 of PRD-E3, whichever column holds the
    value; the refusal of a column with no name is step 4, so another column's number mistake (step 2) does not hide
    them either."""
    names = ('id', 'age', '')
    nameless = {'': {'data': None, **columncontrol('', 'equal', value)['']}}
    for flags in (nameless, {**nameless, **columncontrol('age', 'greater', 'abc')}):
        response = table.fetch_sync(request(*names, flags=flags), session)
        assert response.errorCode == code


def test_what_a_column_refuses_is_answered_in_the_order_plain_search_then_columncontrol_search(session: Session):
    """SPEC-F45.6, PRD-E3: a plain search and a ColumnControl search of one column that are both refused at step 4 are
    answered with the plain search's message."""
    plain = {'value': '.*', 'regex': True}
    flags = {'age': {'search': plain, **columncontrol('age', 'starts', '3')['age']}}
    error = table.fetch_sync(request(*ALL, flags=flags), session).error
    assert error is not None
    assert 'regular expressions' in error
    assert _refusal(flags=columncontrol('age', 'starts', '3'), session=session) == 'invalid_filter'


def test_a_columncontrol_value_of_white_space_is_a_value_and_not_dropped(session: Session):
    """SPEC-F45.3, PRD-F30: `equal` two spaces matches the rows that hold exactly that, here none, and the request is
    not answered as if the filter were absent."""
    assert _found(flags=columncontrol('team', 'equal', '  '), session=session) == []
    assert _found(flags=columncontrol('team', 'notEqual', '  '), session=session) == [1, 2, 3, 4, 5]


@pytest.mark.parametrize(
    ('logic', 'value', 'expected'),
    [
        ('greater', '31', [2, 5]),
        ('greaterOrEqual', '45', [2, 5]),
        ('less', '45', [1, 4]),
        ('lessOrEqual', '45', [1, 2, 4]),
    ],
)
def test_columncontrol_number_logics_answer_as_a_comparison_and_leave_null_out(
    session: Session, logic: str, value: str, expected: list[int]
):
    """SPEC-F45.13: `greater`, `greaterOrEqual`, `less` and `lessOrEqual` compare, as `>`, `>=`, `<` and `<=`; the row
    with no age is in none of them (the stated difference, section 5)."""
    assert _found(flags=columncontrol('age', logic, value), session=session) == expected


def test_columncontrol_number_logics_follow_the_number_rules_and_the_type(session: Session):
    """SPEC-F45.14: a text that is no number is `invalid_number`; the four are refused on text as their conditions are
    (PRD-F27)."""
    assert _refusal(flags=columncontrol('age', 'greater', 'abc'), session=session) == 'invalid_number'
    assert _refusal(flags=columncontrol('team', 'greater', 'a'), session=session) == 'invalid_filter'


def test_columncontrol_not_equal_lets_a_null_through(session: Session):
    """SPEC-F45.15: `notEqual` is `!=`, which keeps the row with no value (PRD-F37), on a number as on text."""
    assert _found(flags=columncontrol('age', 'notEqual', '31'), session=session) == [2, 3, 5]


@pytest.mark.parametrize(
    ('logic', 'expected'),
    [('greater', [4]), ('greaterOrEqual', [1, 4]), ('less', [2, 5]), ('lessOrEqual', [1, 2, 5])],
)
def test_columncontrol_comparisons_on_a_date_compare_days(session: Session, logic: str, expected: list[int]):
    """SPEC-F45.16: sent with `type` `text`, the four answer as `>`, `>=`, `<` and `<=` on the date column, compared
    as days; row 1 holds the day itself, and row 3, with no date, is in none. On text they are refused (PRD-F27).
    Catches the four refused, dropped or read as numbers on a date column, and the bound day put on the wrong side."""
    assert _found(flags=columncontrol('born', logic, '1994-03-01'), session=session) == expected
    assert _refusal(flags=columncontrol('team', logic, 'red'), session=session) == 'invalid_filter'


@pytest.mark.parametrize(
    ('logic', 'value', 'mask', 'expected'),
    [
        ('equal', '1994-03-01', '', [1]),
        ('notEqual', '1994-03-01', '', [2, 3, 4, 5]),
        ('greater', '1994-03-01', '', [4]),
        ('less', '1994-03-01', '', [2, 5]),
        ('empty', '', '', [3]),
        ('notEmpty', '', '', [1, 2, 4, 5]),
        ('greater', '1994-03-01 10:30', '', [4]),  # PRD-F21: the time after the day is read and ignored
        ('equal', '1994-03-01 10:30', 'YYYY-MM-DD hh:mm', [1]),
        ('less', '1994-03-01', 'YYYY-MM-DD', [2, 5]),
    ],
)
def test_columncontrol_date_control_answers_as_its_text_form_on_whole_days(
    session: Session, logic: str, value: str, mask: str, expected: list[int]
):
    """SPEC-F45.17: sent with `type` `date` and a mask of a whole day (`''`, or one holding `YYYY`, `MM` and `DD`),
    `equal`, `notEqual`, `greater`, `less`, `empty` and `notEmpty` give the rows the same logic gives with `type`
    `text`: `=`, `!=`, `>` and `<` on whole days, a time after the day ignored, and `null` and `!null`; `notEqual` keeps
    row 3, with no date (PRD-F37). Catches the date control refused, dropped, or read otherwise than its text form."""
    date_control = columncontrol('born', logic, value, type='date', mask=mask)
    assert _found(flags=date_control, session=session) == expected
    assert _found(flags=columncontrol('born', logic, value), session=session) == expected


@pytest.mark.parametrize('value', ['1994-03-01T10:30:00Z', 'Jan 5 2024'])
@pytest.mark.parametrize('logic', ['equal', 'notEqual', 'greater', 'less'])
def test_columncontrol_date_control_value_that_is_no_day_is_invalid_date(session: Session, logic: str, value: str):
    """SPEC-F45.17: a value PRD-F21 cannot read as a day, one with a zone (the default control is a free-text input)
    or free text, is the user's mistake, answered `invalid_date` and not raised. Catches it answered by a reading of
    its own (the zone dropped, a parser that guesses) or raised as a malformed request."""
    flags = columncontrol('born', logic, value, type='date', mask='')
    assert _refusal(flags=flags, session=session) == 'invalid_date'


def test_a_refusals_log_record_carries_its_code_and_its_column(session: Session, caplog: pytest.LogCaptureFixture):
    """PRD-E13: the record's fields, as docs/usage.md's structlog example shows them. Catches a refusal told without
    the column or the code, which an operator then cannot count or find."""
    assert table.fetch_sync(request(*ALL, **criterion('age', '=', 'x')), session).errorCode == 'invalid_number'
    told = [record.__dict__ for record in caplog.records if record.name == 'datatables_backend']
    assert [(each['error_code'], each['column']) for each in told] == [('invalid_number', 'age')]


def duckdb_dialect() -> Any:
    return pytest.importorskip('duckdb_engine').Dialect()


@pytest.mark.parametrize(
    ('dialect', 'sql_type', 'written'),
    [
        (mssql.dialect, DateTime(), 'CONVERT(VARCHAR(10), dtb_test_tags.n, 23)'),
        (oracle.dialect, DateTime(), "to_char(dtb_test_tags.n, 'YYYY-MM-DD')"),
        (duckdb_dialect, DateTime(), 'CAST(CAST(dtb_test_tags.n AS DATE) AS VARCHAR)'),
        (postgresql.dialect, DateTime(timezone=True), "(dtb_test_tags.n AT TIME ZONE 'UTC')"),
        (duckdb_dialect, DateTime(timezone=True), "(dtb_test_tags.n AT TIME ZONE 'UTC')"),
        (oracle.dialect, oracle.TIMESTAMP(timezone=True), 'SYS_EXTRACT_UTC(dtb_test_tags.n)'),
        # SQLAlchemy creates a `DATE` for this type, which stores no offset to take out
        (oracle.dialect, DateTime(timezone=True), "to_char(dtb_test_tags.n, 'YYYY-MM-DD')"),
        (mssql.dialect, Float(), "FORMAT(dtb_test_tags.n, 'R', 'en-US')"),
        (oracle.dialect, Float(), "TO_CHAR(dtb_test_tags.n, 'TM9')"),
        (oracle.dialect, Numeric(10, 2), "TO_CHAR(dtb_test_tags.n, 'TM9')"),
        (oracle.dialect, oracle.BINARY_DOUBLE(), 'ROUND(CAST(dtb_test_tags.n AS NUMBER), 14 - FLOOR'),
        (oracle.dialect, oracle.BINARY_FLOAT(), 'ROUND(CAST(dtb_test_tags.n AS NUMBER), 6 - FLOOR'),
    ],
    ids=[
        'mssql-day',
        'oracle-day',
        'duckdb-day',
        'postgresql-utc-day',
        'duckdb-utc-day',
        'oracle-utc-day',
        'oracle-date-under-a-zoned-type',
        'mssql-float',
        'oracle-float',
        'oracle-numeric',
        'oracle-15-digits',
        'oracle-7-digits',
    ],
)
def test_a_search_reads_a_day_or_a_number_as_each_database_writes_it(dialect: Any, sql_type: Any, written: str):
    """PRD-F23, PRD-F42, compiled: a day is `YYYY-MM-DD`, in UTC for a column with a zone, and a number is text as the
    table shows it, a `BINARY_DOUBLE` to 15 significant digits and a `BINARY_FLOAT` to 7. Catches the generic cast, which
    writes a day or a number otherwise there, and a row a search then misses."""
    stamps = Table('dtb_test_tags', MetaData(), SQLColumn('id', Integer, primary_key=True), SQLColumn('n', sql_type))
    table = SQLTable(stamps, [Column('id'), Column('n')])
    source: Any = Compiling(dialect())
    assert table.fetch_sync(request('id', 'n', column_search={'n': {'value': '05'}}), source).error is None
    assert [statement for statement in source.statements if written in statement]


def _one_column(sql_type: Any) -> Table:
    return Table('dtb_test_tags', MetaData(), SQLColumn('id', Integer, primary_key=True), SQLColumn('n', sql_type))


@pytest.mark.parametrize(
    ('dialect', 'sql_type', 'value', 'answered'),
    [
        (oracle.dialect(), Numeric(), '1.5', True),
        (oracle.dialect(), Float(), '1.5', True),
        (oracle.dialect(), Float(), '1e126', False),
        (oracle.dialect(), Numeric(), '1' * 40, True),
        (oracle.dialect(), Numeric(), '1' * 41, False),
        (oracle.dialect(), Float(), '1e127', False),
        (oracle.dialect(), Numeric(), '1e-131', False),
        (oracle.dialect(), Numeric(), '1e-130', True),
        (oracle.dialect(), Numeric(), '0', True),
        (oracle.dialect(), oracle.BINARY_DOUBLE(), '1e200', True),
        (mysql.dialect(), Float(), '1e200', True),
        (postgresql.dialect(), Float(), '1e200', True),
    ],
    ids=[
        'number',
        'float',
        'too-large',
        '40-digits',
        '41-digits',
        'larger-still',
        'too-small',
        'smallest',
        'zero',
        'binary-double',
        'mysql',
        'postgresql',
    ],
)
def test_only_oracle_refuses_a_number_that_its_number_type_cannot_hold(
    dialect: Dialect, sql_type: Any, value: str, answered: bool
):
    """SPEC-F25.18, compiled: python-oracledb binds no size of 1e126 or more and no more than 40 significant digits, but
    a `BINARY_DOUBLE` binds a float of its own, and another database takes the number. Catches the limit left out, set
    on another database, or a number within it refused, which the Oracle leg alone shows."""
    source: Any = Compiling(dialect)
    table = SQLTable(_one_column(sql_type), [Column('id'), Column('n')])
    response = table.fetch_sync(request('id', 'n', **criterion('n', '=', value)), source)
    if answered:
        assert response.error is None
    else:
        assert 'The filter on "n" needs' in refused(response, 'invalid_number')


@pytest.mark.parametrize(
    ('dialect', 'compared'),
    [(mysql.dialect(), True), (mssql.dialect(), True), (postgresql.dialect(), True), (oracle.dialect(), False)],
    ids=['mysql', 'mssql', 'postgresql', 'oracle'],
)
@pytest.mark.parametrize('condition', ['null', '!null'])
def test_empty_compares_the_empty_string_on_every_database_but_oracle(condition: str, dialect: Dialect, compared: bool):
    """PRD-F26, compiled: Oracle stores `''` as NULL and `= ''` is never true there, so its "empty" is NULL alone; its
    "not empty" would otherwise find no row. Catches `''` compared there, or left out on another database."""
    source: Any = Compiling(dialect)
    table = SQLTable(_one_column(String(20)), [Column('id'), Column('n')])
    assert table.fetch_sync(request('id', 'n', **criterion('n', condition)), source).error is None
    assert ('' in source.values) is compared


@pytest.mark.parametrize(
    ('dialect', 'pattern'),
    [(oracle.dialect(), '%[a]%'), (mssql.dialect(), '%\\[a]%')],
    ids=['oracle', 'mssql'],
)
def test_a_bracket_is_escaped_in_a_pattern_on_every_database_but_oracle(dialect: Dialect, pattern: str):
    """PRD-F11, compiled: SQL Server reads `[a]` as a character class unless the bracket is escaped, and Oracle refuses
    an escape before it (ORA-01424). Catches the bracket escaped for Oracle, where every such search then fails."""
    source: Any = Compiling(dialect)
    table = SQLTable(_one_column(String(20)), [Column('id'), Column('n')])
    assert table.fetch_sync(request('id', 'n', column_search={'n': {'value': '[a]'}}), source).error is None
    assert pattern in source.values


@pytest.mark.parametrize('sql_type', [Float(), None], ids=['a-float', 'no-type'])
def test_a_column_that_is_not_exact_is_sent_a_float_however_long_the_number(sql_type: Any):
    """SPEC-F25.4, SPEC-F25.12, compiled for SQL Server: its limit of 38 digits is an exact column's. A float column, and
    an expression without a type, take the nearest float. Catches the number bound as a decimal, and refused."""
    numbers: Any = _one_column(sql_type or Integer)
    if sql_type is None:
        numbers = select(numbers.c.id, literal_column('n').label('n')).subquery()
    source: Any = Compiling(mssql.dialect())
    table = SQLTable(numbers, [Column('id'), Column('n', type='number')])
    assert table.fetch_sync(request('id', 'n', **criterion('n', '=', '1e38')), source).error is None
    assert {type(value) for value in source.values if value == 1e38} == {float}
    assert source.decimals == []


def test_a_whole_number_that_no_float_holds_is_found_in_an_expression_without_a_type():
    """PRD-F25 on SQLite: within 64 bits a whole number is sent as that integer. Catches it sent as the nearest float,
    which finds the row next to it."""
    engine = create_engine('sqlite://')
    numbers = _one_column(Integer)
    with Session(engine) as database_session:
        numbers.create(database_session.connection())
        database_session.execute(numbers.insert(), [{'id': 1, 'n': 2**53}, {'id': 2, 'n': 2**53 + 1}])
        untyped = select(numbers.c.id, literal_column('n').label('n')).subquery()
        table = SQLTable(untyped, [Column('id'), Column('n', type='number')])
        response = table.fetch_sync(request('id', 'n', **criterion('n', '=', str(2**53 + 1))), database_session)
    engine.dispose()
    assert ids(response) == [2]


def test_the_lowest_whole_number_of_64_bits_is_sent_as_an_integer():
    """PRD-F25, compiled: -2^63 is a signed 64-bit integer, and goes as one. As a float it is the numbers next to it too
    where the database compares floats, which the PostgreSQL leg alone shows."""
    source: Any = Compiling(postgresql.dialect())
    table = SQLTable(_one_column(Float), [Column('id'), Column('n')])
    assert table.fetch_sync(request('id', 'n', **criterion('n', '=', str(-(2**63)))), source).error is None
    assert {type(value) for value in source.values if value == -(2**63)} == {int}


@pytest.mark.parametrize(
    'body',
    [criterion('n', '=', '2024-03-05'), {'column_search': {'n': {'value': '03-05'}}}],
    ids=['a-day', 'a-part-of-its-text'],
)
def test_a_reflected_datetimeoffset_is_compared_by_its_utc_day(body: dict[str, Any]):
    """PRD-F21, compiled: SQL Server's own type, which a reflected table has, does not say `timezone=True`. Catches its
    day read in the offset it was stored with, which the SQL Server leg alone shows."""
    source: Any = Compiling(mssql.dialect())
    table = SQLTable(_one_column(mssql.DATETIMEOFFSET()), [Column('id'), Column('n', type='date')])
    assert table.fetch_sync(request('id', 'n', **body), source).error is None
    if 'column_search' in body:
        assert any('SWITCHOFFSET' in statement for statement in source.statements)
    else:
        bounds = [bound for bound in source.values if isinstance(bound, datetime)]
        assert bounds
        assert all(bound.tzinfo for bound in bounds)


class Cents(TypeDecorator[Decimal]):
    """An amount of the app's, stored as whole cents."""

    impl = Numeric(10, 0)
    cache_ok = True

    def process_bind_param(self, value: Decimal | None, dialect: Dialect) -> Decimal | None:
        return None if value is None else value * 100


def test_a_type_of_the_apps_over_a_duckdb_decimal_is_given_the_number():
    """PRD-D15, SPEC-F25.17 on DuckDB in memory: a `TypeDecorator` converts what it is given. Catches the number cast
    past it, which finds no row."""
    pytest.importorskip('duckdb_engine')
    engine = create_engine('duckdb:///:memory:')
    amounts = Table(
        'dtb_test_numbers',
        MetaData(),
        SQLColumn('id', Integer, primary_key=True, autoincrement=False),
        SQLColumn('n', Cents()),
    )
    with Session(engine) as database_session:
        amounts.create(database_session.connection())
        database_session.execute(amounts.insert().values(id=1, n=Decimal('1.5')))
        table = SQLTable(amounts, [Column('id'), Column('n')])
        response = table.fetch_sync(request('id', 'n', **criterion('n', '=', '1.5')), database_session)
    engine.dispose()
    assert ids(response) == [1]


@pytest.mark.parametrize('by', ['process_bind_param', 'bind_expression'])
@pytest.mark.parametrize('name', ['AmountInCents', 'WideCents', 'cents'])
def test_a_type_of_the_apps_over_a_duckdb_hugeint_is_given_a_number_wider_than_64_bits(name: str, by: str):
    """PRD-D15, PRD-F25 on DuckDB in memory: a `TypeDecorator` converts what it is given, whatever its name. Catches the
    number cast past it, which finds no row."""
    datatypes = pytest.importorskip('duckdb_engine.datatypes')

    def hundredfold(_kind: Any, value: Any, *_dialect: Any) -> Any:
        return None if value is None else value * 100

    parts = {'impl': datatypes.HugeInteger, 'cache_ok': True, by: hundredfold}
    kind: type[TypeDecorator[int]] = type(name, (TypeDecorator,), parts)
    engine = create_engine('duckdb:///:memory:')
    amounts = Table(
        'dtb_test_numbers',
        MetaData(),
        SQLColumn('id', Integer, primary_key=True, autoincrement=False),
        SQLColumn('n', kind()),
    )
    with Session(engine) as database_session:
        amounts.create(database_session.connection())
        database_session.execute(amounts.insert().values(id=1, n=2**70))
        table = SQLTable(amounts, [Column('id'), Column('n')])
        response = table.fetch_sync(request('id', 'n', **criterion('n', '=', str(2**70))), database_session)
    engine.dispose()
    assert ids(response) == [1]


def test_a_native_enum_that_validates_its_strings_is_sent_only_its_labels():
    """PRD-F9, compiled for PostgreSQL: a client's text that is no label matches nothing and is not sent. Catches it
    sent, where the enum's own binder raises and the request fails."""
    sizes = _one_column(Enum('SMALL', 'LARGE', name='size', validate_strings=True))
    source: Any = Compiling(postgresql.dialect())
    table = SQLTable(sizes, [Column('id'), Column('n', fold_case=False)])
    assert table.fetch_sync(request('id', 'n', **criterion('n', '=', 'medium')), source).error is None
    assert 'medium' not in source.values


class DayNumber(UserDefinedType[date]):
    """A day of the app's, stored as its number."""

    cache_ok = True

    def get_col_spec(self, **_: Any) -> str:
        return 'INTEGER'

    def bind_processor(self, dialect: Dialect) -> Any:
        def number(value: date | None) -> int | None:
            return None if value is None else value.toordinal()

        return number


def test_the_last_day_there_is_is_compared_through_a_type_of_the_apps():
    """PRD-F21 on SQLite: the day a filter asks for goes through the column's own type, the last one too. Catches that
    day sent past the type, which finds no row."""
    engine = create_engine('sqlite://')
    days = _one_column(DayNumber())
    with Session(engine) as database_session:
        days.create(database_session.connection())
        database_session.execute(days.insert(), [{'id': 1, 'n': date(2024, 3, 5)}, {'id': 2, 'n': date.max}])
        table = SQLTable(days, [Column('id'), Column('n', type='date')])
        response = table.fetch_sync(request('id', 'n', **criterion('n', '=', '9999-12-31')), database_session)
    engine.dispose()
    assert ids(response) == [2]


def test_a_duckdb_varint_is_compared_with_a_number_wider_than_the_driver_binds():
    """PRD-F25 on DuckDB in memory: a `VARINT` holds whole numbers of any length, and DuckDB's driver binds 128 bits.
    Catches a filter for a longer number, which any client can send, ending in the driver's error, and one compared as
    a rounded float, which finds the neighbour."""
    datatypes = pytest.importorskip('duckdb_engine.datatypes')
    engine = create_engine('duckdb:///:memory:')
    wide = Table(
        'dtb_test_numbers',
        MetaData(),
        SQLColumn('id', Integer, primary_key=True, autoincrement=False),
        SQLColumn('n', datatypes.VarInt()),
    )
    table = SQLTable(wide, [Column('id'), Column('n')])
    with Session(engine) as database_session:
        wide.create(database_session.connection())
        stored = literal_column(f"'{2**200}'")
        database_session.execute(wide.insert().values(id=1, n=5))
        database_session.execute(wide.insert().values(id=2, n=stored))
        found = {
            (condition, value): ids(
                table.fetch_sync(request('id', 'n', **criterion('n', condition, str(value))), database_session)
            )
            for condition, value in [
                ('=', 5),
                ('=', 2**200),
                ('=', 2**200 + 1),
                ('<', 2**200),
                ('>', -(2**200)),
                ('>=', 2**128),
            ]
        }
        listed = table.fetch_sync(
            request('id', 'n', flags=columncontrol_list('n', ['5', str(2**200)])), database_session
        )
    engine.dispose()
    assert list(found.values()) == [[1], [2], [], [1], [1, 2], [2]]
    assert ids(listed) == [1, 2]


def test_an_exact_match_that_keeps_case_on_an_interval_column_compares_its_text():
    """PRD-D22, compiled for PostgreSQL: undeclared, an interval is a string to a filter, and its `INTERVAL` compares with
    no text, so the column is compared as its text. Catches a client's text sent beside the interval, which fails the
    query there."""
    source: Any = Compiling(postgresql.dialect())
    table = SQLTable(_one_column(Interval), [Column('id'), Column('n', fold_case=False)])
    assert table.fetch_sync(request('id', 'n', **criterion('n', '=', 'soon')), source).error is None
    assert [statement for statement in source.statements if 'CAST(dtb_test_tags.n AS VARCHAR) =' in statement]


class Guid(TypeDecorator[uuid.UUID]):
    """The recipe of SQLAlchemy's guide: a `UUID` on PostgreSQL, 32 digits elsewhere."""

    impl = CHAR
    cache_ok = True

    def load_dialect_impl(self, dialect: Dialect) -> TypeEngine[Any]:
        return dialect.type_descriptor(postgresql.UUID() if dialect.name == 'postgresql' else CHAR(32))

    def process_bind_param(self, value: Any, dialect: Dialect) -> str | None:
        if value is None:
            return None
        read = value if isinstance(value, uuid.UUID) else uuid.UUID(value)
        return str(read) if dialect.name == 'postgresql' else read.hex


class PlainOverUuid(TypeDecorator[uuid.UUID]):
    """A type of the app's over a `Uuid`, which converts nothing."""

    impl = Uuid
    cache_ok = True


class OneOfTwo(TypeDecorator[str]):
    """A type of the app's that takes two texts, over a native enum on PostgreSQL."""

    impl = Enum('small', 'large', name='dtb_test_size')
    cache_ok = True

    def process_bind_param(self, value: str | None, dialect: Dialect) -> str | None:
        if value not in ('small', 'large', None):
            raise ValueError(f'no size {value}')
        return value


@pytest.mark.parametrize('dialect', [sqlite.dialect(), postgresql.dialect()], ids=['sqlite', 'postgresql'])
@pytest.mark.parametrize('kind', [Guid(), PlainOverUuid(), OneOfTwo()], ids=['guid', 'over-uuid', 'one-of-two'])
@pytest.mark.parametrize('how', ['=', 'list'])
def test_a_text_that_a_type_of_the_apps_does_not_take_is_the_users_mistake(kind: Any, dialect: Dialect, how: str):
    """PRD-F9: a user may write anything into a filter, and `process_bind_param` tells by a `ValueError` that the column
    holds no such value. Catches the request failing as a fault of the app's, and the value or the type's own words
    shown."""
    source: Any = Compiling(dialect)
    table = SQLTable(_one_column(kind), [Column('id'), Column('n', fold_case=False)])
    asked = criterion('n', '=', 'junk') if how == '=' else {'column_search': {'n': {'multi_values': ['junk', 'more']}}}
    response = table.fetch_sync(request('id', 'n', **asked), source)
    assert response.errorCode == 'invalid_filter'
    assert '"n"' in str(response.error)
    assert not re.search('junk|size', str(response.error))


class TextOverUuid(TypeDecorator[str]):
    """A type of the app's over a `Uuid` that it writes and reads as a text."""

    impl = Uuid(as_uuid=False)
    cache_ok = True


def test_a_text_that_is_no_uuid_fails_only_where_the_database_has_uuids():
    """PRD-F9: on SQLite, which stores digits, it is compared as any text, as in every release before; PostgreSQL would
    refuse the statement. Catches a filter refused that was answered, and one that fails the request."""
    engine = create_engine('sqlite://')
    held = _one_column(TextOverUuid())
    held.create(engine)
    table = SQLTable(held, [Column('id'), Column('n', fold_case=False)])
    with Session(engine) as session:
        session.execute(held.insert(), [{'id': 1, 'n': 'f81d4fae-7dec-11d0-a765-00a0c91e6bf6'}])
        for condition, found in (('=', []), ('!=', [1])):
            assert ids(table.fetch_sync(request('id', 'n', **criterion('n', condition, 'junk')), session)) == found
    source: Any = Compiling(postgresql.dialect())
    refused = table.fetch_sync(request('id', 'n', **criterion('n', '!=', 'junk')), source)
    assert refused.errorCode == 'invalid_filter'


def test_a_fault_in_a_type_of_the_apps_is_raised_as_sqlalchemy_raises_it(session: Session):
    """PRD-F9: only a `ValueError` tells that the value is wrong. Catches a bug of the app's type told to the user as
    their mistake, which hides it from the app's log."""

    class Faulty(TypeDecorator[str]):
        impl = String
        cache_ok = True

        def process_bind_param(self, value: str | None, dialect: Dialect) -> str | None:
            return {'kiwi': 'kiwi'}[str(value)]

    people = Table(
        'dtb_test_people', MetaData(), SQLColumn('id', Integer, primary_key=True), SQLColumn('name', Faulty())
    )
    table = SQLTable(people, [Column('id'), Column('name', fold_case=False)])
    with pytest.raises(StatementError, match='KeyError'):
        table.fetch_sync(request('id', 'name', **criterion('name', '=', 'plum')), session)


def test_a_text_that_a_type_of_the_apps_takes_is_sent():
    """PRD-F9: the other half of the refusal above, with the UUID in another spelling."""
    source: Any = Compiling(postgresql.dialect())
    table = SQLTable(_one_column(Guid()), [Column('id'), Column('n', fold_case=False)])
    asked = criterion('n', '=', 'F81D4FAE7DEC11D0A76500A0C91E6BF6')
    assert table.fetch_sync(request('id', 'n', **asked), source).error is None


def test_a_time_on_sqlite_is_found_by_the_text_its_cell_shows():
    """PRD-F23, PRD-D22: SQLAlchemy stores a `Time` on SQLite as `12:30:00.000000`, and the cell shows `12:30:00`.
    Catches a whole second that `=` and a list find only as the text nobody sees, and a fraction cut off."""
    engine = create_engine('sqlite://')
    shifts = Table(
        'dtb_test_shifts', MetaData(), SQLColumn('id', Integer, primary_key=True), SQLColumn('starts', Time())
    )
    table = SQLTable(shifts, [Column('id'), Column('starts')])
    with Session(engine) as database_session:
        shifts.create(database_session.connection())
        times = [day_time(12, 30), day_time(12, 30, 0, 500000), None]
        database_session.execute(shifts.insert(), [{'id': i, 'starts': at} for i, at in enumerate(times, 1)])
        shown = [row['starts'] for row in table.fetch_sync(request('id', 'starts'), database_session).to_dict()['data']]
        found = [
            ids(table.fetch_sync(request('id', 'starts', **body), database_session))
            for body in (
                criterion('starts', '=', shown[0]),
                criterion('starts', '=', shown[1]),
                {'flags': columncontrol_list('starts', [shown[0]])},
                criterion('starts', 'contains', '12:30:00'),
            )
        ]
    engine.dispose()
    assert (shown, found) == (['12:30:00', '12:30:00.500000', None], [[1], [2], [1], [1, 2]])


def test_a_number_past_mysqls_mediumint_is_the_users_mistake():
    """SPEC-F25.20: MySQL's `MEDIUMINT` holds 24 bits. Catches it read as a wider integer, which sends the database a
    number its column cannot hold."""
    declared = Table(
        'dtb_test_numbers',
        MetaData(),
        SQLColumn('id', Integer, primary_key=True),
        SQLColumn('n', mysql.MEDIUMINT()),
    )
    table = SQLTable(declared, [Column('id'), Column('n')])
    source: Any = Compiling(mysql.dialect())
    codes = [
        table.fetch_sync(request('id', 'n', **criterion('n', '=', str(value))), source).errorCode
        for value in (-(2**23) - 1, -(2**23), 2**23 - 1, 2**23)
    ]
    assert codes == ['invalid_number', None, None, 'invalid_number']


@pytest.mark.parametrize(
    ('dialect', 'taken'),
    [
        (mssql.dialect, 'substring(replace(CAST(dtb_test_tags.ref AS VARCHAR(max))'),
        (oracle.dialect, 'substr(replace(CAST(dtb_test_tags.ref AS VARCHAR2(4000 CHAR))'),
    ],
    ids=['SQL Server', 'Oracle'],
)
def test_a_uuid_is_taken_apart_by_the_function_the_database_has(dialect: Callable[[], Dialect], taken: str):
    """PRD-F23: SQL Server has no `SUBSTR` and Oracle no `SUBSTRING`, and Oracle's `CAST` needs a length. Catches a
    search of a UUID column that the database refuses, or one that looks for the hyphens in the stored digits."""
    refs = Table(
        'dtb_test_tags',
        MetaData(),
        SQLColumn('id', Integer, primary_key=True),
        SQLColumn('ref', Uuid(native_uuid=False)),
    )
    table = SQLTable(refs, [Column('id'), Column('ref')])
    source: Any = Compiling(dialect())
    assert table.fetch_sync(request('id', 'ref', column_search={'ref': {'value': 'ab'}}), source).error is None
    assert [statement for statement in source.statements if taken in statement]


@pytest.mark.parametrize('dialect', [mysql.dialect, mariadb_dialect])
def test_mysql_and_mariadb_are_sent_a_day_as_the_first_ten_characters_of_its_text(dialect: Callable[[], Dialect]):
    """PRD-F23: under the dialect name `mysql` and `mariadb` alike. Catches a `mariadb+` URL sent the generic cast to
    `VARCHAR(10)`, which is not MariaDB's own form."""
    table = SQLTable(people, [Column('id'), Column('born')])
    source: Any = Compiling(dialect())
    assert table.fetch_sync(request('id', 'born', column_search={'born': {'value': '2024'}}), source).error is None
    assert [statement for statement in source.statements if 'LEFT(CAST(dtb_test_people.born AS CHAR), 10)' in statement]


# -- the last day there is, 9999-12-31, however a row stores it (PRD-F24) ---

LAST = '9999-12-31'
LAST_DAY = date.max
#: A day as a row stores it, and the day it counts as: `infinity` and a later day, which PostgreSQL alone holds, count as
#: the last one
type Stored = tuple[str | None, date | None]
STORED_DAYS: list[Stored] = [
    ('0001-01-01', date.min),
    ('2024-03-05', date(2024, 3, 5)),
    ('2024-03-06', date(2024, 3, 6)),
    ('9999-12-30', date(9999, 12, 30)),
    (LAST, LAST_DAY),
    ('infinity', LAST_DAY),
    ('10000-01-05', LAST_DAY),
    (None, None),
]
STORED_TIMES: list[Stored] = [
    ('2024-03-05 13:00:00', date(2024, 3, 5)),
    ('2024-03-06 00:00:00', date(2024, 3, 6)),
    ('9999-12-30 23:30:00', date(9999, 12, 30)),
    ('9999-12-31 00:00:00', LAST_DAY),
    ('9999-12-31 18:30:00', LAST_DAY),
    ('infinity', LAST_DAY),
    ('10000-01-05 00:00:00', LAST_DAY),
    (None, None),
]
#: Days the driver under test stores itself
OWN_DAYS = [date.min, date(2024, 3, 5), date(2024, 3, 6), date(9999, 12, 30), date.max, None]
#: What a filter finds, by the day a row counts as; None is a row without a value
type Finds = Callable[[date | None], bool]


def _until(condition: str, *values: str) -> dict[str, Any]:
    return criterion('until', condition, *values)


def _listed(*values: str) -> dict[str, Any]:
    return {'column_search': {'until': {'multi_values': list(values)}}}


def _pane(*values: str) -> dict[str, Any]:
    return {'searchPanes': {'until': list(values)}}


def _any_of(*days: date | None) -> Finds:
    return lambda day: day in days


def _valued(finds: Callable[[date], bool]) -> Finds:
    """A condition that leaves out a row without a value."""
    return lambda day: day is not None and finds(day)


def _negative(finds: Callable[[date], bool]) -> Finds:
    """A negative condition, which finds a row without a value."""
    return lambda day: day is None or not finds(day)


#: Each filter that reaches the last day, or the one before it (whose end is the last day), and two of ordinary days
LAST_DAY_FILTERS: dict[str, tuple[dict[str, Any], Finds]] = {
    '=': (_until('=', LAST), _any_of(LAST_DAY)),
    '!=': (_until('!=', LAST), _negative(lambda day: day == LAST_DAY)),
    '<': (_until('<', LAST), _valued(lambda day: day < LAST_DAY)),
    '<=': (_until('<=', LAST), _valued(lambda _: True)),
    '>=': (_until('>=', LAST), _any_of(LAST_DAY)),
    'between': (_until('between', '2024-03-06', LAST), _valued(lambda day: day >= date(2024, 3, 6))),
    'between it and it': (_until('between', LAST, LAST), _any_of(LAST_DAY)),
    '!between': (_until('!between', '2024-03-06', LAST), _negative(lambda day: day >= date(2024, 3, 6))),
    'contains the year': (_until('contains', '9999'), _valued(lambda day: day.year == 9999)),
    'contains the day': (_until('contains', LAST), _any_of(LAST_DAY)),
    '!contains the day': (_until('!contains', LAST), _negative(lambda day: day == LAST_DAY)),
    '= the day before': (_until('=', '9999-12-30'), _any_of(date(9999, 12, 30))),
    '!= the day before': (_until('!=', '9999-12-30'), _negative(lambda day: day == date(9999, 12, 30))),
    '<= the day before': (_until('<=', '9999-12-30'), _valued(lambda day: day < LAST_DAY)),
    '> the day before': (_until('>', '9999-12-30'), _any_of(LAST_DAY)),
    'between to the day before': (
        _until('between', '2024-03-06', '9999-12-30'),
        _valued(lambda day: date(2024, 3, 6) <= day < LAST_DAY),
    ),
    'list': (_listed(LAST), _any_of(LAST_DAY)),
    'list with others': (
        _listed('2024-03-05', LAST, '9999-12-30'),
        _any_of(date(2024, 3, 5), date(9999, 12, 30), LAST_DAY),
    ),
    'list with empty': (_listed('', LAST), _any_of(None, LAST_DAY)),
    'list with others and empty': (_listed(LAST, '', '2024-03-05'), _any_of(None, date(2024, 3, 5), LAST_DAY)),
    'list without it': (_listed('2024-03-05', '9999-12-30'), _any_of(date(2024, 3, 5), date(9999, 12, 30))),
    'columncontrol list': ({'flags': columncontrol_list('until', [LAST])}, _any_of(LAST_DAY)),
    'pane': (_pane(LAST), _any_of(LAST_DAY)),
    'pane with others': (_pane('2024-03-05', LAST), _any_of(date(2024, 3, 5), LAST_DAY)),
    'pane with empty': (_pane(LAST, ''), _any_of(None, LAST_DAY)),
    '= an ordinary day': (_until('=', '2024-03-05'), _any_of(date(2024, 3, 5))),
    '> an ordinary day': (_until('>', '2024-03-05'), _valued(lambda day: day > date(2024, 3, 5))),
}
#: The first day there is, whose stored form asyncpg changes too (`-infinity`)
FIRST_DAY_FILTERS: dict[str, tuple[dict[str, Any], Finds]] = {
    '= the first': (_until('=', '0001-01-01'), _any_of(date.min)),
    '!= the first': (_until('!=', '0001-01-01'), _negative(lambda day: day == date.min)),
    '< the first': (_until('<', '0001-01-01'), _any_of()),
    '>= the first': (_until('>=', '0001-01-01'), _valued(lambda _: True)),
    'list with the first': (_listed('0001-01-01', '2024-03-05'), _any_of(date.min, date(2024, 3, 5))),
    'searched, the first': ({'column_search': {'until': {'value': '0001-01'}}}, _any_of(date.min)),
}
#: A search of the day's text, as the cell shows it
SEARCHED: dict[str, tuple[dict[str, Any], Finds]] = {
    'searched, the year': ({'column_search': {'until': {'value': '9999'}}}, _valued(lambda day: day.year == 9999)),
    'searched, the day': ({'column_search': {'until': {'value': LAST}}}, _any_of(LAST_DAY)),
    'searched, everywhere': ({'search': {'value': LAST}}, _any_of(LAST_DAY)),
    'searched, an ordinary day': ({'column_search': {'until': {'value': '2024-03-05'}}}, _any_of(date(2024, 3, 5))),
}


class Kept(TypeDecorator[date]):
    """A day of the app's, stored as it is."""

    impl = Date
    cache_ok = True


class StoredTheDayBefore(TypeDecorator[date]):
    """A day of the app's, stored as the day before it: 9999-12-31 is stored as 9999-12-30."""

    impl = Date
    cache_ok = True

    def process_bind_param(self, value: date | None, dialect: Dialect) -> date | None:
        return None if value is None else value - timedelta(days=1)


def _stamps(until: TypeEngine[Any]) -> Table:
    return Table(
        'dtb_test_stamps',
        MetaData(),
        SQLColumn('id', Integer, primary_key=True, autoincrement=False),
        SQLColumn('tenant', Integer),
        SQLColumn('until', until),
    )


def _held(stored: list[Stored], *, on_postgresql: bool) -> Iterator[tuple[int, str | None, date | None]]:
    """The rows of ``stored`` the database can hold, by their ids 1, 2, ...: PostgreSQL alone holds a day after
    9999-12-31."""
    for key, (text, day) in enumerate(stored, 1):
        if on_postgresql or text is None or not text.startswith(('infinity', '10000')):
            yield key, text, day


def _store(session: Session, until: Date | DateTime, stored: list[Stored], tenants: int = 1) -> None:
    """``stored`` as the rows of tenant 1, and again with 100 added to each id as those of tenant 2. On PostgreSQL each
    goes as text that the server casts, so that no driver turns it: asyncpg would send 9999-12-31 as `infinity`."""
    stamps = _stamps(until)
    stamps.create(session.connection())
    on_postgresql = session.get_bind().dialect.name == 'postgresql'

    def value(text: str) -> object:
        if on_postgresql:
            return cast(literal(text, String), until)
        return date.fromisoformat(text) if isinstance(until, Date) else datetime.fromisoformat(text)

    for tenant in range(tenants):
        for key, text, _ in _held(stored, on_postgresql=on_postgresql):
            row = {'id': key + 100 * tenant, 'tenant': tenant + 1, 'until': None if text is None else value(text)}
            session.execute(stamps.insert().values(row))


class Leg:
    """The sync session with `fetch_sync`, or the async one with `fetch`, whose page leaves ``until`` out: psycopg and
    Python cannot read `infinity` or a day after 9999-12-31, and a row carries every declared column. So the statement
    of the page alone gets a NULL in the column's place; its conditions, its order and its limit are the library's."""

    def __init__(self, session: Session, async_session: AsyncSession, mode: str) -> None:
        self.session, self.async_session, self.mode = session, async_session, mode
        bind: Any = (session if mode == 'sync' else async_session).get_bind()
        self.on_postgresql = bind.dialect.name == 'postgresql'
        event.listen(bind, 'before_execute', _without_until, retval=True)

    async def run(self, work: Callable[[Session], None]) -> None:
        if self.mode == 'sync':
            work(self.session)
        else:
            await self.async_session.run_sync(work)

    async def answered(self, table: SQLTable, params: DTParams, **limits: Any) -> DTResponse:
        if self.mode == 'sync':
            return table.fetch_sync(params, self.session, **limits)
        return await table.fetch(params, self.async_session, **limits)

    async def wrong(
        self,
        source: FromClause,
        stored: list[Stored],
        filters: dict[str, tuple[dict[str, Any], Finds]],
        *,
        panes: dict[str, list[str]] | None = None,
        **limits: Any,
    ) -> dict[str, str]:
        """Each of ``filters`` that does not find the rows of tenant 1 that ``stored`` says, with what it found.
        ``panes`` are selected beside it, and ``limits`` holds a `scope` or a `base_filter`."""
        declared = [Column('id'), Column('tenant'), Column('until', type='date')]
        table = SQLTable(source, declared, unique_key='id', base_filter=limits.pop('base_filter', None))
        held = [(key, day) for key, _, day in _held(stored, on_postgresql=self.on_postgresql)]
        wrong: dict[str, str] = {}
        for name, (body, finds) in filters.items():
            asked = {**body, 'searchPanes': {**body.get('searchPanes', {}), **(panes or {})}}
            response = await self.answered(table, request('id', 'tenant', 'until', length=50, **asked), **limits)
            expected = [key for key, day in held if finds(day)]
            if (ids(response), response.recordsFiltered) != (expected, len(expected)):
                wrong[name] = f'found {ids(response)}, not {expected}'
        return wrong


def _without_until(_conn: object, statement: Any, multiparams: Any, params: Any, _options: object) -> Any:
    if isinstance(statement, Select) and 'until' in statement.selected_columns:
        shown = [
            literal_column('NULL').label('until') if each.key == 'until' else each
            for each in statement.selected_columns
        ]
        statement = statement.with_only_columns(*shown, maintain_column_froms=True)
    return statement, multiparams, params


@pytest.fixture(params=['sync', 'async'])
def leg(session: Session, async_session: AsyncSession, request: pytest.FixtureRequest) -> Leg:
    return Leg(session, async_session, request.param)


async def test_a_filter_that_reaches_the_last_day_finds_it_however_a_date_column_stores_it(leg: Leg):
    """PRD-F24: a `Date` column's plain 9999-12-31, `infinity` and 10000-01-05 are the last day to every filter, through
    every driver. Catches asyncpg's `infinity` sent for the day, which misses the plain one (and shows it for `<`, `!=`
    and the day before), a list or a pane that compares with the one day, which misses the two later forms, and a search
    of the text that PostgreSQL makes of them, where the cell shows 9999-12-31."""
    await leg.run(lambda session: _store(session, Date(), STORED_DAYS))
    assert await leg.wrong(_stamps(Date()), STORED_DAYS, LAST_DAY_FILTERS | FIRST_DAY_FILTERS | SEARCHED) == {}


@pytest.mark.parametrize('beside', ['scope', 'base_filter', 'pane'])
async def test_a_filter_that_reaches_the_last_day_stays_within_the_condition_beside_it(leg: Leg, beside: str):
    """PRD-F24, PRD-F31: tenant 2 holds the same rows as tenant 1 (ids from 101), and no filter shows them beside a
    limit, or a user's own selection, of tenant 1. Catches an OR for the forms of the last day, or for a list's empty
    entry, that takes in the condition beside it."""
    await leg.run(lambda session: _store(session, Date(), STORED_DAYS, tenants=2))
    stamps = _stamps(Date())
    given: dict[str, Any] = {'panes': {'tenant': ['1']}} if beside == 'pane' else {beside: stamps.c.tenant == 1}
    assert await leg.wrong(stamps, STORED_DAYS, LAST_DAY_FILTERS, **given) == {}


@pytest.mark.parametrize('decorated', [Kept(), StoredTheDayBefore()], ids=['kept', 'shifted'])
async def test_a_filter_that_reaches_the_last_day_goes_through_a_type_of_the_apps(leg: Leg, decorated: Any):
    """PRD-F24 on a `TypeDecorator` over `Date`. A shifted type stores the last day as 9999-12-30, so a row that holds
    9999-12-30 or any later day counts as it. Catches the day compared past the type, which misses the 9999-12-30."""
    rows = STORED_DAYS
    if isinstance(decorated, StoredTheDayBefore):
        # A stored 9999-12-31 is a day after the app's last one, which only PostgreSQL's rows are to answer for
        rows = [
            (text, day if day in (None, LAST_DAY) else day + timedelta(days=1))
            for text, day in STORED_DAYS
            if leg.on_postgresql or text != LAST
        ]
    await leg.run(lambda session: _store(session, Date(), rows))
    assert await leg.wrong(_stamps(decorated), rows, LAST_DAY_FILTERS) == {}


@pytest.mark.parametrize('expression', ['a-day', 'a-time'])
async def test_a_filter_that_reaches_the_last_day_reads_an_expression_without_a_type(leg: Leg, expression: str):
    """PRD-F24 on an expression that has no SQL type and is declared a date: `date(...)`, and one that holds a time,
    where 9999-12-31 18:30 is the last day too. Catches asyncpg's `infinity` for the day, and an equality with the day
    in place of the open range, which misses its times."""
    stamps = _stamps(DateTime())
    if expression == 'a-day' and leg.session.get_bind().dialect.name in ('mssql', 'oracle'):
        pytest.skip('SQL Server and Oracle have no function DATE()')
    until: ColumnElement[Any] = (
        func.date(stamps.c.until) if expression == 'a-day' else type_coerce(stamps.c.until, NullType())
    )
    source = select(stamps.c.id, stamps.c.tenant, until.label('until')).subquery()
    assert isinstance(source.c.until.type, NullType)
    await leg.run(lambda session: _store(session, DateTime(), STORED_TIMES))
    assert await leg.wrong(source, STORED_TIMES, LAST_DAY_FILTERS) == {}


@pytest.mark.parametrize('aware', [False, True], ids=['naive', 'aware'])
async def test_a_datetime_after_the_last_day_counts_as_it(leg: Leg, aware: bool):
    """PRD-F24 on PostgreSQL's `timestamp` and `timestamptz`, whose rows after 9999-12-31 tests/test_sql.py's test of the
    last day does not hold. Catches a change for `Date` columns that reaches these."""
    if not leg.on_postgresql:
        pytest.skip('only PostgreSQL holds infinity or a later day')
    stored = [(text and f'{text}+00' if aware and text != 'infinity' else text, day) for text, day in STORED_TIMES]
    await leg.run(lambda session: _store(session, DateTime(timezone=aware), stored))
    assert await leg.wrong(_stamps(DateTime(timezone=aware)), stored, LAST_DAY_FILTERS | SEARCHED) == {}


async def test_the_days_a_driver_stored_itself_answer_every_filter_through_it(leg: Leg):
    """PRD-F24: rows stored through the driver that reads them. asyncpg stores Python's first and last day as `-infinity`
    and `infinity`, and every answer about them is right. Catches a day sent plain to rows that hold it so, which no
    longer finds 0001-01-01."""
    stored: list[Stored] = [(None if day is None else day.isoformat(), day) for day in OWN_DAYS]
    stamps = _stamps(Date())

    def store(session: Session) -> None:
        stamps.create(session.connection())
        session.execute(
            stamps.insert(), [{'id': key, 'tenant': 1, 'until': day} for key, day in enumerate(OWN_DAYS, 1)]
        )

    await leg.run(store)
    assert await leg.wrong(stamps, stored, LAST_DAY_FILTERS | FIRST_DAY_FILTERS | SEARCHED) == {}


class LoadsAddress(TypeDecorator[str]):
    """Text of the app's that PostgreSQL stores as an address."""

    impl = String
    cache_ok = True

    def load_dialect_impl(self, dialect: Dialect) -> TypeEngine[Any]:
        return dialect.type_descriptor(postgresql.INET() if dialect.name == 'postgresql' else String(40))


class HoldsAddress(TypeDecorator[str]):
    """The same by a variant of the type inside."""

    impl = String(40).with_variant(postgresql.INET(), 'postgresql')
    cache_ok = True


class FromHost(HoldsAddress):
    """The same, which finds the address of a host by its name."""

    cache_ok = True

    def process_bind_param(self, value: str | None, dialect: Dialect) -> str | None:
        return '10.0.0.1' if value == 'gate' else value


class AsAddress(HoldsAddress):
    """The same, which binds the driver's own object."""

    cache_ok = True

    def process_bind_param(self, value: str | None, dialect: Dialect) -> Any:
        # psycopg2 takes no such object
        takes = dialect.name == 'postgresql' and dialect.driver != 'psycopg2'
        return ipaddress.ip_address(value) if takes and value and value[0].isdigit() else value


class Size(TypeDecorator[str]):
    """A PostgreSQL enum under a type of the app's."""

    impl = Enum('small', 'large', name='dtb_test_size', validate_strings=False)
    cache_ok = True


class Wide(TypeDecorator[int]):
    """A whole number that is wider on some databases."""

    impl = Integer().with_variant(BigInteger(), 'postgresql', 'sqlite', 'mysql', 'mariadb', 'mssql')
    cache_ok = True


@pytest.mark.parametrize(
    ('kind', 'held', 'found', 'missed'),
    [
        (LoadsAddress(), '10.0.0.1', '10.0.0.1', 'abc'),
        (HoldsAddress(), '10.0.0.1', '10.0.0.1', 'abc'),
        (FromHost(), '10.0.0.1', 'gate', 'abc'),
        (AsAddress(), '10.0.0.1', '10.0.0.1', 'abc'),
        (Size(), 'small', 'small', 'abc'),
    ],
    ids=['loads-inet', 'holds-inet', 'converts-to-inet', 'binds-an-address', 'enum'],
)
def test_a_text_no_row_can_hold_finds_none_under_a_type_of_the_apps(
    session: Session, kind: TypeEngine[Any], held: str, found: str, missed: str
):
    """PRD-F9, SPEC-F9.22: PostgreSQL refuses to compare an `INET` or an enum with any other text. Catches the type the
    app's own stores not seen, so that anyone's search for `abc` ends in the database's error; and an empty entry
    compared with text there."""
    tags = Table(
        'dtb_test_tags',
        MetaData(),
        SQLColumn('id', Integer, primary_key=True, autoincrement=False),
        SQLColumn('kind', kind),
    )
    tags.create(session.connection())
    session.execute(tags.insert(), [{'id': 1, 'kind': held}, {'id': 2, 'kind': None}])
    by_kind = SQLTable(tags, [Column('id'), Column('kind')])
    answers = {
        (condition, *values): ids(
            by_kind.fetch_sync(request('id', 'kind', **criterion('kind', condition, *values)), session)
        )
        for condition, *values in (('=', found), ('=', missed), ('!=', missed), ('null',))
    }
    listed = by_kind.fetch_sync(request('id', 'kind', flags=columncontrol_list('kind', [found, missed])), session)
    assert list(answers.values()) == [[1], [], [1, 2], [2]]
    assert ids(listed) == [1]


def test_a_number_that_a_variant_inside_a_type_of_the_apps_holds_is_found(session: Session):
    """SPEC-F25.20: catches a row's own number refused by the range of the type the variant takes the place of."""
    if session.get_bind().dialect.name in {'oracle', 'duckdb'}:
        pytest.skip('the type has no variant there')
    tags = Table(
        'dtb_test_tags',
        MetaData(),
        SQLColumn('id', Integer, primary_key=True, autoincrement=False),
        SQLColumn('wide', Wide()),
    )
    tags.create(session.connection())
    session.execute(tags.insert().values(id=1, wide=5_000_000_000))
    by_number = SQLTable(tags, [Column('id'), Column('wide')])
    assert ids(by_number.fetch_sync(request('id', 'wide', **criterion('wide', '=', '5000000000')), session)) == [1]


class Shouted(TypeDecorator[str]):
    """A PostgreSQL enum under a type of the app's, which writes a label from what the client sends."""

    impl = Enum('SMALL', 'LARGE', name='dtb_test_size')
    cache_ok = True

    def process_bind_param(self, value: str | None, dialect: Dialect) -> str | None:
        return None if value is None else value.upper()


class ShoutedOnPostgresql(TypeDecorator[str]):
    """A text that is `Shouted` on PostgreSQL."""

    impl = String().with_variant(Shouted(), 'postgresql')
    cache_ok = True


class ShoutedWithin(TypeDecorator[str]):
    """`Shouted` under one more type of the app's."""

    impl = Shouted
    cache_ok = True


@pytest.mark.parametrize('kind', [ShoutedOnPostgresql(), ShoutedWithin()], ids=['a-variant', 'a-type-in-a-type'])
def test_an_enum_deeper_in_the_apps_types_is_sent_what_their_binders_are_to_convert(kind: TypeEngine[str]):
    """PRD-D15: the type that writes the label may be the variant for the database, or stand under another of the app's.
    Catches its binder passed over, so that the value is taken for no label and its row is not found."""
    sizes = Table('dtb_test_tags', MetaData(), SQLColumn('id', Integer, primary_key=True), SQLColumn('n', kind))
    source: Any = Compiling(postgresql.dialect())
    by_size = SQLTable(sizes, [Column('id'), Column('n', fold_case=False)])
    assert by_size.fetch_sync(request('id', 'n', **criterion('n', '=', 'small')), source).error is None
    assert 'small' in source.values


class Unsaid(UserDefinedType[str]):
    """A type of the app's that does not say which Python type it reads as, as none did before SQLAlchemy 2.1."""

    cache_ok = True

    @property
    def python_type(self) -> type[str]:
        raise NotImplementedError

    def get_col_spec(self, **_: Any) -> str:
        return 'VARCHAR(10)'


def test_a_column_whose_type_names_no_python_type_is_matched_as_its_text(session: Session):
    """SPEC-F9.22: catches the type's `NotImplementedError` raised to the caller in place of the matching row."""
    tags = Table(
        'dtb_test_tags',
        MetaData(),
        SQLColumn('id', Integer, primary_key=True, autoincrement=False),
        SQLColumn('kind', Unsaid()),
    )
    tags.create(session.connection())
    session.execute(tags.insert(), [{'id': 1, 'kind': 'ash'}, {'id': 2, 'kind': 'oak'}])
    table = SQLTable(tags, [Column('id'), Column('kind')])
    assert ids(table.fetch_sync(request('id', 'kind', **criterion('kind', '=', 'oak')), session)) == [2]


def test_a_column_control_whose_text_is_empty_is_idle_also_on_a_column_nobody_declared(session: Session):
    """PRD-F45: ColumnControl sends its condition also while its input is empty, for the page's own columns too. Catches
    a request refused for a column that the server did not declare, though the user has set no filter."""
    asked = request('id', 'name', 'buttons', flags=columncontrol('buttons', 'equal'))
    answer = SQLTable(people, [Column('id'), Column('name')]).fetch_sync(asked, session)
    assert (answer.errorCode, answer.recordsFiltered) == (None, answer.recordsTotal)


# -- what a filter must not miss, or find too much of ---


def test_a_negated_emoji_leaves_out_the_rows_that_hold_it(session: Session):
    """PRD-F35: JavaScript counts an emoji as two characters, so DataTables excludes by it. Breaks when it is counted as
    one: the word is dropped and `!🧬` shows every row."""
    marked = SQLTable(
        select(people.c.id, case((people.c.id == 2, literal('🧬 lab')), else_=literal('lab')).label('note')).subquery(),
        [Column('id'), Column('note')],
        unique_key='id',
    )
    assert ids(marked.fetch_sync(request('id', 'note', **glob('!🧬')), session)) == [1, 3, 4, 5]
    assert ids(marked.fetch_sync(request('id', 'note', **glob('!l')), session)) == [1, 2, 3, 4, 5]
    assert ids(marked.fetch_sync(request('id', 'note', **glob('🧬')), session)) == [2]  # not every row, on SQL Server
    assert ids(marked.fetch_sync(request('id', 'note', **criterion('note', 'starts', '🧬 LAB')), session)) == [2]


def test_an_emoji_is_found_in_a_column_of_each_kind_of_text(session: Session):
    """PRD-F9: on SQL Server a `VARCHAR` keeps an emoji only under a UTF-8 collation. Breaks when the text is compared under
    another one, where each emoji becomes `??`: 🧬 finds no row, or 🧪 too. The older sign ✅ is no different."""
    utf8 = 'Latin1_General_100_CI_AS_SC_UTF8' if session.get_bind().dialect.name == 'mssql' else None
    kept = Table(
        'dtb_test_shown',
        MetaData(),
        SQLColumn('id', Integer, primary_key=True),
        SQLColumn('wide', Unicode(40)),
        SQLColumn('narrow', String(40, collation=utf8)),
    )
    kept.drop(session.connection(), checkfirst=True)
    kept.create(session.connection())
    for key, held in enumerate(('🧬 lab', '🧪 lab', '✅ lab', 'lab'), 1):
        both = {name: literal(held, Unicode(40)) for name in ('wide', 'narrow')}
        session.execute(kept.insert().values(id=key, **both))
    for name in ('wide', 'narrow'):
        table = SQLTable(kept, [Column('id', searchable=False), Column(name)])
        for sign, key in (('🧬', 1), ('🧪', 2), ('✅', 3)):
            assert ids(table.fetch_sync(request('id', name, **glob(sign)), session)) == [key], (name, sign)
            others = table.fetch_sync(request('id', name, **criterion(name, '!contains', sign)), session)
            assert ids(others) == [each for each in (1, 2, 3, 4) if each != key], (name, sign)


@pytest.mark.parametrize(
    ('asked', 'found'),
    [
        (glob('nobody'), []),
        ({'column_search': {'secret': {'value': 'nobody'}}}, []),
        ({'column_search': {'secret': {'multi_values': ['nobody']}}}, []),
        ({'column_search': {'secret': {'multi_values': ['nobody', '1']}}}, [1]),
        ({'searchPanes': {'secret': ['nobody']}}, []),
        (criterion('secret', '=', 'nobody'), []),
        (criterion('secret', '!=', 'nobody'), [1, 2, 3, 4, 5, 11]),
        (criterion('secret', 'null'), [11]),
    ],
)
def test_a_text_that_a_hook_knows_no_value_for_finds_no_row(session: Session, asked: dict[str, Any], found: list[int]):
    """PRD-D15: a `search_value` that answers None, as one that looks a name up does, says that no row holds the text.
    Breaks when None is compared as SQL's NULL, which finds the rows without a value."""
    session.execute(people.insert(), [{'id': 11, 'secret': None}])
    looked_up = SQLTable(people, [Column('id', searchable=False), Column('secret', search_value={'1': 's1'}.get)])
    assert ids(looked_up.fetch_sync(request('id', 'secret', **asked), session)) == found


def test_a_finished_condition_on_a_column_without_data_is_refused(session: Session):
    """PRD-F30: a page column with `data: null` and a title gives SearchBuilder no name to send, only the title. Breaks
    when such a condition is dropped: every row is shown as if each met it."""
    table = SQLTable(people, [Column('id'), Column('name')])
    asked = {'condition': '=', 'origData': '', 'data': 'Name', 'value': ['Ann']}
    tree = {'logic': 'AND', 'criteria': [asked]}
    assert 'columns.data' in refused(table.fetch_sync(request('id', 'name', searchBuilder=tree), session))
    tree['criteria'] = [{**asked, 'value': ['']}, {**asked, 'condition': ''}]  # not finished, so nothing is asked yet
    assert ids(table.fetch_sync(request('id', 'name', searchBuilder=tree), session)) == [1, 2, 3, 4, 5]


@pytest.mark.parametrize('native', [True, False], ids=['Uuid', 'digits everywhere'])
def test_a_uuid_stored_as_text_is_found_in_the_letters_its_cell_shows(session: Session, native: bool):
    """PRD-D15: `Uuid(as_uuid=False)` keeps the capitals an app writes on a database without a UUID type, and shows small
    letters. Breaks when the shown text is compared with the small letters alone, which finds no row."""
    kept = Table(
        'dtb_test_shown',
        MetaData(),
        SQLColumn('id', Integer, primary_key=True),
        SQLColumn('ref', Uuid(as_uuid=False, native_uuid=native)),
    )
    kept.drop(session.connection(), checkfirst=True)
    kept.create(session.connection())
    refs = ['F81D4FAE-7DEC-11D0-A765-00A0C91E6BF6', 'f81d4fae-7dec-11d0-a765-00a0c91e6bf7']
    session.execute(kept.insert(), [{'id': key, 'ref': ref} for key, ref in enumerate(refs, 1)])
    table = SQLTable(kept, [Column('id'), Column('ref')])
    for key, row in enumerate(table.fetch_sync(request('id', 'ref'), session).data, 1):
        for asked in (criterion('ref', '=', row['ref']), {'column_search': {'ref': {'multi_values': [row['ref']]}}}):
            assert ids(table.fetch_sync(request('id', 'ref', **asked), session)) == [key]
        others = table.fetch_sync(request('id', 'ref', **criterion('ref', '!=', row['ref'])), session)
        assert ids(others) == [3 - key]


def test_a_uuid_stored_in_mixed_letters_is_found_by_contains(session: Session):
    """PRD-F9: the exception that `docs/databases.md` states: no exact match finds digits stored in mixed letters where
    the database tells them apart, `!=` shows the row, and `contains` finds it."""
    kept = Table(
        'dtb_test_shown',
        MetaData(),
        SQLColumn('id', Integer, primary_key=True),
        SQLColumn('ref', Uuid(as_uuid=False)),
    )
    kept.drop(session.connection(), checkfirst=True)
    kept.create(session.connection())
    session.execute(kept.insert(), [{'id': 1, 'ref': 'F81d4FAE-7dec-11D0-a765-00A0C91E6BF6'}])
    table = SQLTable(kept, [Column('id'), Column('ref')])
    shown = 'f81d4fae-7dec-11d0-a765-00a0c91e6bf6'
    assert ids(table.fetch_sync(request('id', 'ref', **criterion('ref', 'contains', shown)), session)) == [1]
    missed = session.get_bind().dialect.name in {'sqlite', 'oracle'}
    for condition, right in (('=', [1]), ('!=', [])):
        found = ids(table.fetch_sync(request('id', 'ref', **criterion('ref', condition, shown)), session))
        assert (condition, found == right) == (condition, not missed)


def test_a_time_stamp_declared_as_text_is_searched_by_its_whole_text(session: Session):
    """PRD-F9: the declared type decides. Breaks when the search box reads the day alone of a column that is declared
    text: SearchBuilder's `contains` finds 23:59 and the box finds nothing."""
    declared = SQLTable(people, [Column('id', searchable=False), Column('seen', type='string')])
    held = {row['id']: row['seen'] for row in declared.fetch_sync(request('id', 'seen'), session).data}
    for written in ('2026-07-15', '23:59'):
        shown = [key for key, seen in held.items() if seen and written in str(seen)]
        assert shown
        for asked in (
            criterion('seen', 'contains', written),
            glob(written),
            {'column_search': {'seen': {'value': written}}},
        ):
            assert ids(declared.fetch_sync(request('id', 'seen', **asked), session)) == shown


def test_a_row_that_a_joined_search_index_finds_several_times_takes_one_place(session: Session):
    """PRD-F50: a full-text search may match in a table of its own that holds several entries of one row. Breaks when the
    best `top_k` entries are taken before they are counted as one row: the row after them is lost."""
    entries = Table(
        'dtb_test_tags',
        MetaData(),
        SQLColumn('id', Integer, primary_key=True),
        SQLColumn('person', Integer),
        SQLColumn('score', Integer),
    )
    entries.drop(session.connection(), checkfirst=True)
    entries.create(session.connection())
    held = [(1, 1, 9), (2, 1, 8), (3, 2, 7), (4, 3, 1)]
    session.execute(entries.insert(), [dict(zip(('id', 'person', 'score'), row, strict=True)) for row in held])
    search = FullTextSearch(lambda text: (entries.c.person == people.c.id, entries.c.score), top_k=2)
    table = SQLTable(people, [Column('id'), Column('name')], full_text_search=search)
    answer = table.fetch_sync(request('id', 'name'), session, query_text='any')
    assert (ids(answer), answer.recordsFiltered) == ([1, 2], 2)


def test_what_was_read_before_a_clear_is_not_kept_after_it(session: Session):
    """PRD-C18, PRD-C19: an app writes and calls `clear()` while another request is reading the total and a list. Breaks
    when that request keeps its old answer afterwards: the write stays unseen until the `ttl` ends."""
    totals, lists = TotalCache(ttl=60), OptionsCache(ttl=60)
    table = SQLTable(people, [Column('id'), Column('team', options=True)], total_cache=totals, options_cache=lists)
    asked = request('id', 'team', searchPanes_options={'cascade': False, 'viewCount': True, 'viewTotal': False})

    def written(connection: Any, cursor: Any, statement: str, *_: Any) -> None:
        if 'count(' in statement.lower():  # the read is done and its answer not yet kept
            totals.clear()
            lists.clear()

    engine = session.get_bind()
    event.listen(engine, 'after_cursor_execute', written)
    try:
        table.fetch_sync(asked, session, cache_namespace='app')
    finally:
        event.remove(engine, 'after_cursor_execute', written)
    session.execute(people.insert(), [{'id': 99, 'team': 'new'}])
    answer = table.fetch_sync(asked, session, cache_namespace='app')
    assert answer.recordsTotal == 6
    assert answer.searchPanes is not None
    assert 'new' in [entry.value for entry in answer.searchPanes.options['team']]
    session.execute(people.delete().where(people.c.id == 99))
    assert table.fetch_sync(asked, session, cache_namespace='app').recordsTotal == 6  # kept, as nothing was cleared


def test_a_finished_condition_on_a_list_without_a_name_is_refused_too(session: Session):
    """PRD-F30: SearchBuilder's `without` on a list column that the page gives no `data`. Breaks when it is dropped as one
    that is not finished: the rows that the user leaves out are shown."""
    table = SQLTable(people, [Column('id'), Column('name')])
    asked = {'condition': 'without', 'type': 'array', 'origData': '', 'data': 'Tags', 'value': ['red']}
    tree = {'logic': 'AND', 'criteria': [asked]}
    assert 'columns.data' in refused(table.fetch_sync(request('id', 'name', searchBuilder=tree), session))
    for unfinished in ({'value': ['']}, {'data': ''}):
        tree['criteria'] = [{**asked, **unfinished}]
        assert ids(table.fetch_sync(request('id', 'name', searchBuilder=tree), session)) == [1, 2, 3, 4, 5]
