"""docs/usage.md's section "Graph data inside a SQL database" as the engines' live tests run it (#735): its blocks as
printed, over tables of the tests' own, the people and edges the section speaks of, and what its tables answer.

tests/test_sql_vector_sqlserver.py and tests/test_sql_vector_oracle.py create the tables with the section's own SQL,
insert `PEOPLE` and `KNOWS` and run each of `CHECKS`; the expected rows are reckoned by hand from these two lists."""

from collections.abc import Awaitable
from collections.abc import Callable
from pathlib import Path
import re
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.ext.asyncio import AsyncSession

from datatables_backend import Column
from datatables_backend import DTParams
from datatables_backend import DTResponse
from datatables_backend import SchemaError
from datatables_backend.sqlalchemy import SQLTable

from .conftest import criterion
from .conftest import request

_USAGE = (Path(__file__).parents[1] / 'docs' / 'usage.md').read_text()
_SECTION = _USAGE.split('## Graph data inside a SQL database\n', 1)[1].split('\n## ', 1)[0]

#: Each person's id, name, age and team: no age, no team, and one (Eve) nobody knows
PEOPLE = [
    (1, 'Ann', 31, 'red'),
    (2, 'Bob', None, 'blue'),
    (3, 'Cy', 31, 'red'),
    (4, 'Dee', 60, None),
    (5, 'Eve', 45, 'green'),
]
#: The edges: a key, who knows whom, since when. Three people know Cy (3), Ann (1) by two edges, so a pattern that ends at
#: a person gives Cy four times. The year tells the edges apart
KNOWS = [(1, 1, 2, 2019), (2, 1, 3, 2020), (3, 2, 3, 2021), (4, 4, 3, 2022), (5, 3, 4, 2023), (6, 1, 3, 2024)]

PERSON_NAMES = ('id', 'name', 'age', 'team')
FRIEND_NAMES = ('edge_id', 'person_id', 'friend_id', 'name', 'age', 'team', 'since')
KNOWN_NAMES = ('friend_id', 'name', 'age', 'team')


def _owned(text: str) -> str:
    """``text`` over the tests' own tables and graph: `person`, `knows` and `people` as `dtb_test_graph_...`."""
    return re.sub(r'\b(person|knows|people)\b', r'dtb_test_graph_\1', text)


def _blocks(heading: str, language: str) -> list[str]:
    """The ``language`` blocks under the section's ``heading``."""
    part = _SECTION.split(f'### {heading}\n', 1)[1].split('\n### ', 1)[0]
    return [_owned(block) for block in re.findall(rf'```{language}\n(.*?)```', part, re.DOTALL)]


def ddl(engine: str) -> list[str]:
    """The section's statements that create ``engine``'s tables and graph, in their order."""
    (block,) = _blocks(f'On {engine}', 'sql')
    return [statement.strip() for statement in block.split(';') if statement.strip()]


def declared(engine: str) -> dict[str, Any]:
    """The names the section's Python for ``engine`` defines, with those of the parts that follow, which
    every engine shares."""
    scope: dict[str, Any] = {'__name__': 'recipe'}
    shared = [
        *_blocks('The key names a match, not a node', 'python'),
        *_blocks("One user's part of the graph", 'python'),
    ]
    for block in (*_blocks(f'On {engine}', 'python'), *shared):
        exec(compile(block, 'docs/usage.md', 'exec'), scope)  # noqa: S102
    return scope


def rows(response: DTResponse, *names: str) -> list[tuple[Any, ...]]:
    """``response``'s rows, each as its values of ``names``."""
    return [tuple(row[name] for name in names) for row in response.data]


def by(names: tuple[str, ...], column: str, direction: str) -> dict[str, Any]:
    """The part of a request that orders by ``column``."""
    return {'order': [{'column': names.index(column), 'dir': direction}]}


#: Requests of the edges, each with the years of those it answers, one a row; the total is always 6. A tie follows the
#: edge's key in the direction of the order, and a person without an age comes lowest
EDGE_CASES: list[tuple[str, DTParams, list[int], int]] = [
    ('as they are', request(*FRIEND_NAMES), [2019, 2020, 2021, 2022, 2023, 2024], 6),
    ('a page', request(*FRIEND_NAMES, start=2, length=2), [2021, 2022], 6),
    ('a search', request(*FRIEND_NAMES, search={'value': 'cy'}), [2020, 2021, 2022, 2024], 4),
    ("an edge's column", request(*FRIEND_NAMES, **criterion('since', '>', '2021')), [2022, 2023, 2024], 3),
    ('no age', request(*FRIEND_NAMES, **criterion('age', 'null')), [2019], 1),
    ('youngest', request(*FRIEND_NAMES, **by(FRIEND_NAMES, 'age', 'asc')), [2019, 2020, 2021, 2022, 2024, 2023], 6),
    ('oldest', request(*FRIEND_NAMES, **by(FRIEND_NAMES, 'age', 'desc')), [2023, 2024, 2022, 2021, 2020, 2019], 6),
]
#: A search beside every pane's list with its counts
PANES = {'searchPanes_options': {'cascade': True, 'viewCount': True, 'viewTotal': True}, 'search': {'value': 'cy'}}


def panes(response: DTResponse) -> list[tuple[str | None, int, int]]:
    """The team pane's entries: value, rows in all, rows under the request."""
    options = response.to_dict()['searchPanes']['options']['team']
    return [(entry['value'], entry['total'], entry['count']) for entry in options]


#: The team pane under `PANES`: over the edges, and over the people somebody knows, where Cy counts once
EDGE_PANES = [('blue', 1, 0), ('red', 4, 4), (None, 1, 0)]
KNOWN_PANES = [('blue', 1, 0), ('red', 1, 1), (None, 1, 0)]

#: A table's answers to a request through `fetch_sync` and `fetch`
type Answered = Callable[..., Awaitable[list[DTResponse]]]


async def edges_are_searched_ordered_paged_counted_and_listed(
    recipe: dict[str, Any], answered: Answered, engine: AsyncEngine
) -> None:
    """PRD-D11, PRD-F23, PRD-F26, PRD-O3, PRD-O6, PRD-R8: the section's `friends_table` answers each of `EDGE_CASES`:
    the page, the search, a condition on the edge's own column, "empty", both directions with a person of no age lowest
    and ties by the edge, two between the same people among them, and the team pane's entries with their totals and
    counts. Catches a recipe that no longer runs as printed (its SQL, its columns' names or types), and a source of SQL
    text that the library wraps, counts or groups wrongly."""
    for case, params, years, matched in EDGE_CASES:
        for response in await answered(recipe['friends_table'], params):
            assert [year for (year,) in rows(response, 'since')] == years, case
            assert (response.recordsTotal, response.recordsFiltered) == (6, matched), case
    for response in await answered(recipe['friends_table'], request(*FRIEND_NAMES, **PANES)):
        assert panes(response) == EDGE_PANES


async def a_person_of_several_edges_is_one_row_only_where_the_select_gives_each_once(
    recipe: dict[str, Any], answered: Answered, engine: AsyncEngine
) -> None:
    """PRD-D11: the trap the section states, its way out and its query for repeated keys. Over the edges with
    `unique_key='friend_id'`, which is not unique, nothing raises, and the three people somebody knows are counted as 6,
    Cy (3) in four rows; `known_table` counts 3 and shows Cy once, and its pane counts `red` once. `repeated` names no
    edge, Ann and Cy (1, 3) for the key of two columns, and Cy for the friend alone. Without a key the table is refused.
    Catches a guide whose wrong count is not real, a `known` that does not give each person once, and a query that
    misses a repeated key."""
    known = [Column('friend_id'), Column('name'), Column('age'), Column('team', options=True)]
    wrong = SQLTable(recipe['friends'], known, unique_key='friend_id')
    for table, total, friends, counted in (
        (wrong, 6, [2, 3, 3, 3, 3, 4], EDGE_PANES),
        (recipe['known_table'], 3, [2, 3, 4], KNOWN_PANES),
    ):
        for response in await answered(table, request(*KNOWN_NAMES)):
            assert (response.recordsTotal, [key for (key,) in rows(response, 'friend_id')]) == (total, friends)
        for response in await answered(table, request(*KNOWN_NAMES, **PANES)):
            assert panes(response) == counted
    async with AsyncSession(engine) as session:
        for key, twice in ((('edge_id',), []), (('person_id', 'friend_id'), [(1, 3)]), (('friend_id',), [(3,)])):
            found = await session.execute(recipe['repeated'](recipe['friends'], *key))
            assert [tuple(row) for row in found] == twice, key
    with pytest.raises(SchemaError, match='unique_key'):
        SQLTable(recipe['friends'], known)


async def a_scope_gives_one_persons_part_where_it_is_on_the_tables_own_source(
    recipe: dict[str, Any], answered: Answered, engine: AsyncEngine
) -> None:
    """PRD-F31: the section's two functions: Ann (1) has three edges, one to Bob and two to Cy, and knows two people. The
    edges' scope on the table of people is joined to nothing and shows everybody, each three times, as the section
    warns. Catches a scope that does not reach the select's own column, a total over every person, and a warning about
    a mistake that is none."""
    async with AsyncSession(engine) as session:
        for name, names, expected in (
            ('friends_of', FRIEND_NAMES, ['Bob', 'Cy', 'Cy']),
            ('known_by', KNOWN_NAMES, ['Bob', 'Cy']),
        ):
            answer = await recipe[name](request(*names), session, 1)
            assert (answer['recordsTotal'], [row['name'] for row in answer['data']]) == (len(expected), expected), name
    unjoined = recipe['friends'].c.person_id == 1
    for response in await answered(recipe['known_table'], request(*KNOWN_NAMES), scope=unjoined):
        assert (response.recordsTotal, rows(response, 'friend_id')) == (9, [(key,) for key in (2, 3, 4) for _ in '123'])


#: What each engine's test runs over the section's names for it (`declared`)
CHECKS = [
    edges_are_searched_ordered_paged_counted_and_listed,
    a_person_of_several_edges_is_one_row_only_where_the_select_gives_each_once,
    a_scope_gives_one_persons_part_where_it_is_on_the_tables_own_source,
]
