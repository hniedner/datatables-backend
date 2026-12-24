"""docs/usage.md's section "Graph data inside a SQL database" as the engines' live tests run it (#735): its blocks as
printed, over tables of the tests' own, the people and edges the section speaks of, and what its tables answer.

tests/test_sql_vector_sqlserver.py and tests/test_sql_vector_oracle.py create the tables with the section's own SQL and
insert `PEOPLE` and `KNOWS`; the expected rows are reckoned by hand from these two lists."""

from pathlib import Path
import re
from typing import Any

from datatables_backend import DTParams
from datatables_backend import DTResponse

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
#: Who knows whom, since when: three people know Cy (3), so a pattern that ends at a person gives Cy three times
KNOWS = [(1, 2, 2019), (1, 3, 2020), (2, 3, 2021), (4, 3, 2022), (3, 4, 2023)]

PERSON_NAMES = ('id', 'name', 'age', 'team')
FRIEND_NAMES = ('person_id', 'friend_id', 'name', 'age', 'team', 'since')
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
    """The names the section's Python for ``engine`` defines, with `known` and `friends_of`, which both engines share."""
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


#: Requests of the pairs, each with the pairs it answers and its filtered count; the total is always 5. A tie follows
#: the key in the direction of the order, and a person without an age comes lowest
PAIR_CASES: list[tuple[str, DTParams, list[tuple[int, int]], int]] = [
    ('as they are', request(*FRIEND_NAMES), [(1, 2), (1, 3), (2, 3), (3, 4), (4, 3)], 5),
    ('a page', request(*FRIEND_NAMES, start=2, length=2), [(2, 3), (3, 4)], 5),
    ('a search', request(*FRIEND_NAMES, search={'value': 'cy'}), [(1, 3), (2, 3), (4, 3)], 3),
    ("an edge's column", request(*FRIEND_NAMES, **criterion('since', '>', '2021')), [(3, 4), (4, 3)], 2),
    ('no age', request(*FRIEND_NAMES, **criterion('age', 'null')), [(1, 2)], 1),
    (
        'the youngest first',
        request(*FRIEND_NAMES, **by(FRIEND_NAMES, 'age', 'asc')),
        [(1, 2), (1, 3), (2, 3), (4, 3), (3, 4)],
        5,
    ),
    (
        'the oldest first',
        request(*FRIEND_NAMES, **by(FRIEND_NAMES, 'age', 'desc')),
        [(3, 4), (4, 3), (2, 3), (1, 3), (1, 2)],
        5,
    ),
]
#: A search beside every pane's list with its counts
PANES = {'searchPanes_options': {'cascade': True, 'viewCount': True, 'viewTotal': True}, 'search': {'value': 'cy'}}


def panes(response: DTResponse) -> list[tuple[str | None, int, int]]:
    """The team pane's entries: value, rows in all, rows under the request."""
    options = response.to_dict()['searchPanes']['options']['team']
    return [(entry['value'], entry['total'], entry['count']) for entry in options]


#: The team pane under `PANES`: over the pairs, and over the people somebody knows, where Cy counts once
PAIR_PANES = [('blue', 1, 0), ('red', 3, 3), (None, 1, 0)]
KNOWN_PANES = [('blue', 1, 0), ('red', 1, 1), (None, 1, 0)]
