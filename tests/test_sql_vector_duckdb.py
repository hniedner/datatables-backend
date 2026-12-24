"""Search by meaning on DuckDB, exact, through the public API (PRD-D25, PRD-D26, PRD-F49, PRD-F50, PRD-C21, PRD-O10,
#602, #648).

DuckDB computes the three distances in its core (`array_cosine_distance`, `array_distance`,
`array_negative_inner_product`), so a table on the `duckdb` dialect takes `vector_search`, and with it `child_vectors`,
`full_text_search` and `child_text`, with no extension and no index: every answer is exact. The vector column is any
list or array of FLOAT or DOUBLE (`KINDS`), declared `ARRAY(Float)` as an app declares a DuckDB list; each test creates
`dtb_test_vec_items` (and its child tables) in raw SQL in a DuckDB file of its own, so a stored value can be any of
those types, a NULL element or a list of another length. DuckDB has no async driver, so `fetch_sync` and
`check_vector_search_sync` alone run here. The expected rows come from the reference evaluator's `pgvector_distance`
over small whole numbers, whose order DuckDB's FLOAT and DOUBLE arrays share for these rows (checked by hand), and
reuse tests/test_sql_vector_sqlite.py's rows, reckonings and helpers where the vectors are the same (its `KEPT`,
`FAMILY_CHILDREN`, `NOTED_CHILDREN`, tests/test_sql_vector.py's `FUSED`, `CHILD_FUSED`, `ALONE`). DuckDB sorts NaN
after every number and before NULL, which the tests of rows without a distance lean on. A refusal is asserted on what
`raised` returns, never with `pytest.raises`; a setup a test leans on is asserted first with `precondition`. Without
the `duckdb` group (`uv sync --group duckdb`) the module skips, saying so.
"""

from collections.abc import Callable
from collections.abc import Iterator
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from dataclasses import field
from functools import partial
import logging
import math
from pathlib import Path
import re
from typing import Any
from typing import cast
import uuid

import pytest
from sqlalchemy import ARRAY
from sqlalchemy import Boolean
from sqlalchemy import Column as SQLColumn
from sqlalchemy import DateTime
from sqlalchemy import Engine
from sqlalchemy import Float
from sqlalchemy import Integer
from sqlalchemy import MetaData
from sqlalchemy import String
from sqlalchemy import Table
from sqlalchemy import Uuid
from sqlalchemy import create_engine
from sqlalchemy import event
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from datatables_backend import Column
from datatables_backend import DTParams
from datatables_backend import DTResponse
from datatables_backend import FullTextSearch
from datatables_backend import SchemaError
from datatables_backend import VectorSearch
from datatables_backend.sqlalchemy import ChildVectors
from datatables_backend.sqlalchemy import SQLTable

from .conftest import nearest
from .conftest import request
from .conftest import words_search
from .reference_evaluator import Distance
from .reference_evaluator import pgvector_distance
from .test_sql import ids
from .test_sql_vector import FUSED
from .test_sql_vector import FUSION_ROWS
from .test_sql_vector import ORIGIN
from .test_sql_vector import child_text
from .test_sql_vector import precondition
from .test_sql_vector import raised
from .test_sql_vector_sqlite import ALONE
from .test_sql_vector_sqlite import CHILD_FUSED
from .test_sql_vector_sqlite import CHILD_TEXTS
from .test_sql_vector_sqlite import COUNT
from .test_sql_vector_sqlite import CRIMSON
from .test_sql_vector_sqlite import CRIMSON_ROWS
from .test_sql_vector_sqlite import DISTANCE
from .test_sql_vector_sqlite import E_TEAMS
from .test_sql_vector_sqlite import FAMILY_CHILDREN
from .test_sql_vector_sqlite import FAMILY_PARENTS
from .test_sql_vector_sqlite import FUSION_CHILDREN
from .test_sql_vector_sqlite import FUSION_GAPS
from .test_sql_vector_sqlite import FUSION_NOTED
from .test_sql_vector_sqlite import FUSION_PARENTS
from .test_sql_vector_sqlite import KEPT
from .test_sql_vector_sqlite import LEFT_OUT
from .test_sql_vector_sqlite import NOTED_CHILDREN
from .test_sql_vector_sqlite import NOTED_COLUMNS
from .test_sql_vector_sqlite import NOTED_PARENTS
from .test_sql_vector_sqlite import QUERY
from .test_sql_vector_sqlite import SPREAD
from .test_sql_vector_sqlite import UNDISTANCED
from .test_sql_vector_sqlite import UNSAID
from .test_sql_vector_sqlite import UNSAID_TEXT
from .test_sql_vector_sqlite import UNSAID_VECTOR
from .test_sql_vector_sqlite import Child
from .test_sql_vector_sqlite import ChildShape
from .test_sql_vector_sqlite import Noted
from .test_sql_vector_sqlite import Parent
from .test_sql_vector_sqlite import close_to
from .test_sql_vector_sqlite import in_body
from .test_sql_vector_sqlite import instr
from .test_sql_vector_sqlite import label_of
from .test_sql_vector_sqlite import logged_by_library
from .test_sql_vector_sqlite import nearest_noted
from .test_sql_vector_sqlite import nearest_of
from .test_sql_vector_sqlite import nearest_parents
from .test_sql_vector_sqlite import parents
from .test_sql_vector_sqlite import passages

duckdb = pytest.importorskip('duckdb', reason='DuckDB is not installed: uv sync --group duckdb')
_ = pytest.importorskip('duckdb_engine', reason='duckdb-engine is not installed: uv sync --group duckdb')

#: The column types a vector of 3 dimensions is stored in, each answered alike without a change of schema (#648)
KINDS = ['FLOAT[3]', 'DOUBLE[3]', 'FLOAT[]', 'DOUBLE[]']
#: Every distance the declaration names, each answered on DuckDB (inner_product as pgvector's `<#>`, negated)
DISTANCES: list[Distance] = ['cosine', 'l2', 'inner_product']
#: A stored vector whose distance is no number under each distance: a zero vector under cosine, a NaN element
UNDISTANCED_CASES = [
    pytest.param('cosine', [0, 0, 0], id='a zero vector under cosine'),
    pytest.param('l2', [math.nan, 1, 0], id='a NaN element under l2'),
    pytest.param('inner_product', [math.nan, 1, 0], id='a NaN element under inner_product'),
]

CREATE = (
    'CREATE TABLE dtb_test_vec_items (id INTEGER PRIMARY KEY, label VARCHAR, team VARCHAR, active BOOLEAN, '
    'embedding {kind})'
)
INSERT = 'INSERT INTO dtb_test_vec_items (id, label, team, active, embedding) VALUES (?, ?, ?, ?, ?)'
CREATE_UNVECTORED = (
    'CREATE TABLE dtb_test_vec_items (id INTEGER PRIMARY KEY, label VARCHAR, team VARCHAR, active BOOLEAN)'
)
INSERT_PARENTS = 'INSERT INTO dtb_test_vec_items (id, label, team, active) VALUES (?, ?, ?, ?)'

vectors = Table(
    'dtb_test_vec_items',
    MetaData(),
    SQLColumn('id', Integer, primary_key=True, autoincrement=False),
    SQLColumn('label', String(20)),
    SQLColumn('team', String(10)),
    SQLColumn('active', Boolean),
    SQLColumn('embedding', ARRAY(Float)),
)
COLUMNS = [Column('id'), Column('label'), Column('team')]
NAMES = ('id', 'label', 'team')

type Stored = tuple[int, str, str, bool | None, object]


@dataclass
class Duck:
    """A DuckDB engine on a file of its own, and every statement it sends with its parameters (`sent`)."""

    engine: Engine
    sent: list[tuple[str, Any]] = field(default_factory=list)

    def statements(self) -> list[str]:
        """The text of every statement sent."""
        return [statement for statement, _ in self.sent]

    def run(self, statement: str, rows: Sequence[Sequence[object]] | None = None) -> None:
        """``statement`` in a transaction of its own, once, or for each of ``rows``; what that sent is forgotten."""
        with self.engine.begin() as connection:
            if rows is None:
                _ = connection.exec_driver_sql(statement)
            elif rows:
                _ = connection.exec_driver_sql(statement, cast('Any', list(rows)))
        self.sent.clear()


@pytest.fixture
def duck(tmp_path: Path) -> Iterator[Duck]:
    """`Duck` on a new DuckDB file under ``tmp_path``."""
    engine = create_engine(f'duckdb:///{tmp_path / "vectors.duckdb"}')
    duck = Duck(engine)

    def record(_conn: object, _cursor: object, statement: str, parameters: Any, _context: object, _many: bool) -> None:
        duck.sent.append((statement, parameters))

    event.listen(engine, 'before_cursor_execute', record)
    try:
        yield duck
    finally:
        engine.dispose()


def row(key: int, team: str, vector: object, *, active: bool = True, label: str | None = None) -> Stored:
    """A row of `dtb_test_vec_items`, its vector stored as it is (a list, None)."""
    return key, label or f'item {key}', team, active, vector


def stored(duck: Duck, rows: Sequence[Stored], kind: str = 'FLOAT[3]') -> None:
    """``rows`` in a new `dtb_test_vec_items` whose vector column is of the type ``kind``."""
    duck.run(CREATE.format(kind=kind))
    duck.run(INSERT, rows)


def searching(**options: Any) -> SQLTable:
    """`vectors` declaring its vector column `embedding` of 3 dimensions with ``options`` (PRD-D25)."""
    return SQLTable(vectors, COLUMNS, vector_search=VectorSearch('embedding', 3, **options))


def answered(table: SQLTable, duck: Duck, params: DTParams, **keywords: Any) -> DTResponse:
    """The answer of `fetch_sync` to ``params`` with ``keywords``, on a session of its own."""
    with Session(duck.engine) as session:
        return table.fetch_sync(params, session, **keywords)


def refused(table: SQLTable, duck: Duck, params: DTParams, **keywords: Any) -> Exception | None:
    """What `fetch_sync` raises for ``params`` with ``keywords`` (None for an answer)."""
    with Session(duck.engine) as session:
        return raised(lambda: table.fetch_sync(params, session, **keywords))


def checked(table: SQLTable, duck: Duck) -> object:
    """What `check_vector_search_sync` returns, or what it raises."""
    with Session(duck.engine) as session:
        try:
            return table.check_vector_search_sync(session)
        except Exception as error:  # the outcome, asserted by the caller
            return error


def label_at(text: Any) -> tuple[Any, Any]:
    """tests/test_sql_vector_sqlite.py's `instr` over `vectors`, DuckDB's `instr` alike: a row matches where its label
    holds the text, nearer its start scoring higher, so `FUSED`'s reckoning holds on DuckDB too."""
    return instr(text, vectors)


#: `KEPT` in `crimson` and active, and three rows at the query itself, each left out by one filter: 10 by the base
#: filter (inactive), 11 by the scope, 12 by the request's filter (`blue`); as tests/test_sql_vector_sqlite.py's
NEAR_ROWS = [
    *(row(key, 'crimson', vector, label=label_of(key)) for key, vector in KEPT.items()),
    row(10, 'crimson', QUERY, active=False),
    row(11, 'crimson', QUERY),
    row(12, 'blue', QUERY),
]


@pytest.mark.parametrize('kind', KINDS)
@pytest.mark.parametrize('distance', DISTANCES)
def test_a_query_vector_answers_the_top_k_nearest_rows_under_every_filter_paged_and_ordered_within_them(
    duck: Duck, distance: Distance, kind: str
):
    """PRD-D25, PRD-F49, PRD-O10, PRD-F31 on DuckDB (#648): `fetch_sync` with a query vector answers the `top_k` (4)
    rows nearest to it of those the base filter, the scope and the request's filter leave, by the declared distance
    (cosine, l2, and inner_product as pgvector's negated inner product), nearest first and a tie by the key (3 and 6),
    whichever list or array of FLOAT or DOUBLE holds the vectors; `recordsTotal` is the rows under the base filter and
    the scope (10), `recordsFiltered` the rows kept (4); `start` and `length` walk the draw, and a client's order sorts
    the draw's rows (by label) and then cuts its window. Each filter leaves out a row at the query itself, which would
    rank first or second. Catches DuckDB's refusal kept (today's `SchemaError` naming PostgreSQL and SQLite), a
    distance refused or computed as another (the inner product's sign), a column type the draw cannot read (a list
    passed where the functions take a fixed-size array, a FLOAT array compared with a DOUBLE vector), any filter
    dropped from the draw or applied after it, a tie broken otherwise, the page cut from the whole table, and a client's
    order that sorts every row the filters leave."""
    table = SQLTable(
        vectors,
        COLUMNS,
        base_filter=vectors.c.active.is_(True),
        vector_search=VectorSearch('embedding', 3, distance=distance, top_k=4),
    )
    stored(duck, NEAR_ROWS, kind)
    drawn = nearest_of(KEPT, distance, 4)
    precondition({3, 6} <= set(drawn), f'the draw {drawn} holds no tie')
    by_label = sorted(drawn, key=label_of)
    label_order = [{'column': 1, 'dir': 'asc'}]
    cases = [
        ('the whole draw', request(*NAMES, column_search=CRIMSON), drawn),
        ('its first page of 2', request(*NAMES, column_search=CRIMSON, length=2), drawn[:2]),
        ('its second page of 2', request(*NAMES, column_search=CRIMSON, start=2, length=2), drawn[2:]),
        ('ordered by label', request(*NAMES, column_search=CRIMSON, order=label_order), by_label),
        (
            'ordered by label from 1, 2 rows',
            request(*NAMES, column_search=CRIMSON, order=label_order, start=1, length=2),
            by_label[1:3],
        ),
    ]
    for case, params, expected in cases:
        response = answered(table, duck, params, scope=vectors.c.id != 11, **nearest(QUERY))
        assert (ids(response), response.recordsTotal, response.recordsFiltered) == (expected, 10, 4), case


@pytest.mark.parametrize('kind', KINDS)
@pytest.mark.parametrize(('distance', 'undistanced'), UNDISTANCED_CASES)
def test_a_row_without_a_vector_or_a_distance_takes_no_part_and_the_top_k_fills_from_the_usable_rows(
    duck: Duck, distance: Distance, undistanced: list[float], kind: str
):
    """PRD-F49 on DuckDB (#648): a row whose vector is NULL, and one whose distance is NaN (a zero vector under cosine,
    a NaN element), take no part, whichever type holds the vectors: of ten rows, four usable, `top_k` 3 answers the 3
    nearest usable rows, a full page though the six without a distance hold the lowest keys, and `top_k` 6 the 4 usable
    ones, nearest first, `recordsFiltered` the rows answered. Catches a NaN distance kept as a row of the answer and
    counted (DuckDB sorts NaN after every number, so it fills the draw's places the usable rows leave), a NULL vector
    left in the draw, and rows without a distance dropped after a draw that took their places (a short page)."""
    usable = {7: [1, 0, 0], 8: [4, 2, 0], 9: [0, 1, 0], 10: [2, 2, 0]}
    rows = [
        row(1, 'crimson', None),
        row(2, 'crimson', undistanced),
        row(3, 'crimson', None),
        row(4, 'crimson', undistanced),
        row(5, 'crimson', undistanced),
        row(6, 'crimson', undistanced),
        *(row(key, 'crimson', vector) for key, vector in usable.items()),
    ]
    stored(duck, rows, kind)
    for top_k in (3, 6):
        expected = nearest_of(usable, distance, top_k)
        response = answered(searching(distance=distance, top_k=top_k), duck, request(*NAMES), **nearest(QUERY))
        assert (ids(response), response.recordsFiltered) == (expected, len(expected)), top_k


@pytest.mark.parametrize(('top_k', 'max_exact_rows'), [(1, 1), (3, 3), (3, 50_000)])
def test_max_exact_rows_changes_nothing_on_duckdb_and_no_count_runs_beside_the_total(
    duck: Duck, top_k: int, max_exact_rows: int
):
    """PRD-C21 on DuckDB (#648): every answer is exact, with no index, so `max_exact_rows` at `top_k` (1 and 3, below
    the 11 rows with a vector) and far above it answers the exact `top_k` nearest rows, and the request counts once,
    the total, so no count of the rows with a vector runs before the draw. Catches the bound honoured as on PostgreSQL
    (the count, then a draw an index would serve: a short or refused answer), and a count that decides nothing sent on
    every request."""
    stored(duck, NEAR_ROWS)
    table = searching(top_k=top_k, max_exact_rows=max_exact_rows)
    with Session(duck.engine) as session:
        _ = session.connection()  # a first connection learns the dialect, which is no statement of the request
        duck.sent.clear()
        response = table.fetch_sync(request(*NAMES, column_search=CRIMSON), session, **nearest(QUERY))
    assert ids(response) == nearest_of(CRIMSON_ROWS, 'cosine', top_k)
    assert len([each for each in duck.statements() if COUNT.search(each)]) == 1, duck.statements()


@pytest.mark.parametrize(
    ('options', 'named'),
    [
        pytest.param({'extension_schema': 'extensions'}, ('extension_schema',), id='extension_schema'),
        pytest.param({'vector_type': 'halfvec'}, ('vector_type', 'halfvec'), id="vector_type='halfvec'"),
    ],
)
def test_a_pgvector_option_raises_on_duckdb_before_any_statement_naming_it_and_duckdb(
    duck: Duck, options: dict[str, Any], named: tuple[str, ...]
):
    """PRD-D25 on DuckDB (#648): `extension_schema` and `vector_type='halfvec'`, pgvector's features, raise
    `SchemaError` naming the option and DuckDB before any statement, from `fetch_sync` with a query vector and from
    `check_vector_search_sync`, and the same table answers a request without a query vector. Catches an option ignored
    (a halfvec distance answered in float), a refusal left to the database, a refusal that names neither the option nor
    the database (today's names PostgreSQL and SQLite), and the declaration refused for a request that needs no
    vector."""
    stored(duck, NEAR_ROWS)
    table = searching(**options)
    for outcome in (refused(table, duck, request(*NAMES), **nearest(QUERY)), checked(table, duck)):
        assert isinstance(outcome, SchemaError), repr(outcome)
        assert [name for name in (*named, 'DuckDB') if name not in str(outcome)] == [], str(outcome)
    assert duck.statements() == []
    assert ids(answered(table, duck, request(*NAMES))) == list(range(1, 11))


#: Stored values that are no vector of 3 dimensions (#648): a NULL element, which the distance functions refuse, a
#: list of another length, which only a list column holds, and a DOUBLE beyond FLOAT's range, which the cast to FLOAT
#: refuses (the distance is computed in FLOAT, as PRD-F49 bounds a query vector)
MALFORMED = [
    pytest.param('FLOAT[3]', [1, None, 0], id='a NULL element in FLOAT[3]'),
    pytest.param('DOUBLE[]', [None, 1, 0], id='a NULL element in DOUBLE[]'),
    pytest.param('FLOAT[]', [1, 0], id='a list of 2 in FLOAT[]'),
    pytest.param('DOUBLE[]', [1, 0, 0, 0], id='a list of 4 in DOUBLE[]'),
    pytest.param('FLOAT[]', [], id='an empty list in FLOAT[]'),
    pytest.param('DOUBLE[3]', [1e308, 0, 0], id='a number FLOAT cannot hold in DOUBLE[3]'),
]


@pytest.mark.parametrize(('kind', 'value'), MALFORMED)
def test_a_stored_vector_with_a_null_element_or_of_another_length_raises_the_databases_error_where_kept(
    duck: Duck, kind: str, value: list[float | None]
):
    """PRD-F49 on DuckDB (#648): a stored vector with a NULL element, or a list of another length than the declared
    dimensions, is the app's data mistake: a request whose filters keep its row raises the database's own error,
    unwrapped (SQLAlchemy's `DBAPIError` over DuckDB's), from `fetch_sync`, and one whose filters leave it out is
    answered. Catches the row dropped (which hides the mistake), the error wrapped in one of the library's
    (`SchemaError`) or answered with an error code, and a request refused for a row its filters leave out."""
    stored(duck, [row(1, 'blue', [1, 0, 0]), row(2, 'blue', [4, 2, 0]), row(3, 'crimson', value)], kind)
    table = searching()
    error = refused(table, duck, request(*NAMES, column_search=CRIMSON), **nearest(QUERY))
    assert isinstance(error, DBAPIError), repr(error)
    assert isinstance(error.orig, duckdb.Error), repr(error.orig)
    blue = request(*NAMES, column_search={'team': {'value': 'blue'}})
    assert ids(answered(table, duck, blue, **nearest(QUERY))) == nearest_of({1: [1, 0, 0], 2: [4, 2, 0]}, 'cosine', 2)


@pytest.mark.parametrize('kind', KINDS)
def test_the_check_returns_true_for_every_list_or_array_of_float_or_double_holding_vectors_or_null(
    duck: Duck, kind: str
):
    """PRD-D25 on DuckDB (#648): `check_vector_search_sync` returns True for a table whose vector column is any list
    or array of FLOAT or DOUBLE and holds vectors of the declared length, NULL, a zero vector and a NaN element (no
    distance, but no data mistake). Catches DuckDB's refusal kept (today's `SchemaError`), a column type of the four
    refused, and NULL, a zero vector or NaN counted as malformed."""
    rows = [
        row(1, 'blue', [1, 0, 0]),
        row(2, 'blue', None),
        row(3, 'crimson', [0, 0, 0]),
        row(4, 'crimson', [math.nan, 1, 0]),
    ]
    stored(duck, rows, kind)
    assert checked(searching(), duck) is True


@pytest.mark.parametrize(
    ('create', 'rows', 'named'),
    [
        pytest.param(CREATE_UNVECTORED, [], ('embedding',), id='no vector column'),
        pytest.param(CREATE.format(kind='VARCHAR'), [], ('embedding', 'VARCHAR'), id='a VARCHAR column'),
        pytest.param(CREATE.format(kind='INTEGER[3]'), [], ('embedding', 'INTEGER[3]'), id='an INTEGER[3] column'),
        pytest.param(
            CREATE.format(kind='FLOAT[4]'),
            [row(1, 'blue', [1, 0, 0, 0])],
            ('embedding',),
            id='a FLOAT[4] column holding a vector of 4',
        ),
        pytest.param(CREATE.format(kind='FLOAT[4]'), [], ('embedding', 'FLOAT[4]'), id='a FLOAT[4] column, no row'),
    ],
)
def test_the_check_reports_a_missing_vector_column_and_one_that_holds_no_vectors_of_float_or_double(
    duck: Duck, create: str, rows: list[Stored], named: tuple[str, ...]
):
    """PRD-D25 on DuckDB (#648): `check_vector_search_sync` raises `SchemaError` naming the vector column where the
    table lacks it, and naming the column and its type where that is no list or array of FLOAT or DOUBLE (VARCHAR,
    INTEGER[3]: on a table with no row), or an array of another length; each would fail every request with a query
    vector. Catches a check that counts malformed values alone (no row, no finding), one that takes any list, and a
    message that does not say which column and what it holds."""
    duck.run(create)
    if rows:
        duck.run(INSERT, rows)
    outcome = checked(searching(), duck)
    assert isinstance(outcome, SchemaError), repr(outcome)
    assert [name for name in named if name not in str(outcome)] == [], str(outcome)


#: Keys no message or log line may name: those of the malformed rows below
MALFORMED_KEYS = range(4201, 4207)
#: 6 values of a `FLOAT[]` column that are no vector of 3 dimensions, two in rows the base filter leaves out (4203,
#: 4206); the last both of another length and with a NULL element, so counted once
MALFORMED_ROWS = [
    row(key, 'crimson', value, active=key % 3 != 0)
    for key, value in zip(
        MALFORMED_KEYS, [[1, None, 0], [None, None, None], [1, 0], [1, 0, 0, 0], [], [None, 1]], strict=True
    )
]


def test_the_check_counts_every_malformed_vector_over_the_whole_table_and_its_condition_finds_them(
    duck: Duck, caplog: pytest.LogCaptureFixture
):
    """PRD-D25 on DuckDB (#648): `check_vector_search_sync` returns True for a `FLOAT[]` column of vectors, NULL, a zero
    vector and a NaN element, and once 6 values with a NULL element or of another length are added, 2 of them in rows
    the base filter leaves out, raises `SchemaError` with their count over the whole table, the vector column, and a
    condition that finds them, the message's end after `WHERE`, which finds exactly those 6 rows when run; neither the
    message nor a log line names a key. Catches a sample read instead of the table (one row aborts every request that
    keeps it), the count taken under the base filter, a value with both faults counted twice, a NULL element passed
    (DuckDB's `len` counts it), a condition that finds other rows or none, and a key named."""
    caplog.set_level(logging.DEBUG, logger='datatables_backend')
    clean = [
        row(1, 'blue', [1, 0, 0]),
        row(2, 'blue', None),
        row(3, 'crimson', [0, 0, 0]),
        row(4, 'blue', [math.nan, 1, 0]),
    ]
    stored(duck, clean, 'FLOAT[]')
    table = SQLTable(
        vectors, COLUMNS, base_filter=vectors.c.active.is_(True), vector_search=VectorSearch('embedding', 3)
    )
    clean_outcome = checked(table, duck)
    assert clean_outcome is True, repr(clean_outcome)
    duck.run(INSERT, MALFORMED_ROWS)
    outcome = checked(table, duck)
    assert isinstance(outcome, SchemaError), repr(outcome)
    message = str(outcome)
    assert re.search(r'(?<![\d.])6(?![\d.])', message), message
    assert 'embedding' in message, message
    assert [key for key in MALFORMED_KEYS if str(key) in message] == [], message
    assert [key for key in MALFORMED_KEYS if str(key) in logged_by_library(caplog)] == []
    precondition('WHERE ' in message, f'the message names no condition: {message}')
    condition = message.rsplit('WHERE ', 1)[1].rstrip().removesuffix('.')
    with duck.engine.connect() as connection:
        query = f'SELECT id FROM dtb_test_vec_items WHERE {condition} ORDER BY id'  # noqa: S608  # the library's own condition
        found = connection.exec_driver_sql(query)
        assert list(found.scalars()) == list(MALFORMED_KEYS), condition


@pytest.mark.parametrize(
    ('kind', 'value'),
    [
        pytest.param('FLOAT[]', [1, None, 0, 2], id='a list of 4 with a NULL element in FLOAT[]'),
        pytest.param('DOUBLE[]', [1, 1e39, 0, 2], id='a list of 4 with a number FLOAT cannot hold in DOUBLE[]'),
    ],
)
def test_the_check_counts_a_list_too_long_by_as_many_unusable_elements_as_it_has_extra(
    duck: Duck, kind: str, value: list[float | None]
):
    """PRD-D25 on DuckDB (#648, review of #687): a list one element too long whose extra element count is made up by
    a NULL element or a number FLOAT cannot hold (so its usable elements number `dimensions`) fails every request that
    keeps its row, and `check_vector_search_sync` counts it, its condition finding that row alone. Catches a check that
    counts only the usable elements, which passes such a row."""
    stored(duck, [row(1, 'blue', [1, 0, 0]), row(2, 'blue', value)], kind)
    table = searching()
    precondition(
        isinstance(refused(table, duck, request(*NAMES), **nearest(QUERY)), DBAPIError), 'the row fails no request'
    )
    outcome = checked(table, duck)
    assert isinstance(outcome, SchemaError), repr(outcome)
    condition = str(outcome).rsplit('WHERE ', 1)[1].rstrip().removesuffix('.')
    with duck.engine.connect() as connection:
        query = f'SELECT id FROM dtb_test_vec_items WHERE {condition} ORDER BY id'  # noqa: S608  # the library's own condition
        assert list(connection.exec_driver_sql(query).scalars()) == [2], condition


@pytest.mark.parametrize(
    'create',
    [
        pytest.param(
            'CREATE TABLE Dtb_Test_Vec_Items (Id INTEGER PRIMARY KEY, Label VARCHAR, Team VARCHAR, Active BOOLEAN, '
            'Embedding FLOAT[3])',
            id='names written in another case',
        ),
        pytest.param(CREATE.replace('CREATE TABLE', 'CREATE TEMP TABLE').format(kind='FLOAT[3]'), id='a temp table'),
    ],
)
def test_the_check_finds_the_vector_column_where_a_request_does(duck: Duck, create: str):
    """PRD-D25 on DuckDB (#648, review of #687): `check_vector_search_sync` reads the vector column of the table a
    request reads, as DuckDB resolves the names: a table and column written in another case (DuckDB's names are
    case-insensitive and keep their case) and a temp table, which a request answers, check True. Catches a check that
    looks the column up by its exact name in the catalogue of the connection's database, which finds neither."""
    with duck.engine.connect() as connection:
        _ = connection.exec_driver_sql(create)
        _ = connection.exec_driver_sql(INSERT, [row(1, 'blue', [1, 0, 0])])
        with Session(bind=connection) as session:
            table = searching()
            precondition(ids(table.fetch_sync(request(*NAMES), session, **nearest(QUERY))) == [1], 'no answer')
            assert table.check_vector_search_sync(session) is True


def test_the_checks_condition_names_the_stored_column_quoted_where_its_key_differs(duck: Duck):
    """PRD-D25 on DuckDB (#648, re-read of #687): the condition the check's message gives runs as printed where the
    vector column is declared under another key (`key='embedding'`) over a stored name that needs quoting
    (`"my embedding"`), and finds the malformed row alone. Catches a condition written with the declared key, which
    DuckDB cannot find, or with the name unquoted, which it cannot parse."""
    duck.run(
        'CREATE TABLE dtb_test_vec_items (id INTEGER PRIMARY KEY, label VARCHAR, team VARCHAR, "my embedding" FLOAT[])'
    )
    duck.run(
        'INSERT INTO dtb_test_vec_items (id, label, team, "my embedding") VALUES (?, ?, ?, ?)',
        [(1, 'a', 'blue', [1, 0, 0]), (2, 'b', 'blue', [1, 0])],
    )
    keyed = Table(
        'dtb_test_vec_items',
        MetaData(),
        SQLColumn('id', Integer, primary_key=True, autoincrement=False),
        SQLColumn('label', String(20)),
        SQLColumn('team', String(10)),
        SQLColumn('my embedding', ARRAY(Float), key='embedding'),
    )
    outcome = checked(SQLTable(keyed, COLUMNS, vector_search=VectorSearch('embedding', 3)), duck)
    assert isinstance(outcome, SchemaError), repr(outcome)
    condition = str(outcome).rsplit('WHERE ', 1)[1].rstrip().removesuffix('.')
    with duck.engine.connect() as connection:
        query = f'SELECT id FROM dtb_test_vec_items WHERE {condition} ORDER BY id'  # noqa: S608  # the library's own condition
        assert list(connection.exec_driver_sql(query).scalars()) == [2], condition


def test_the_check_counts_a_double_vector_float_cannot_hold_and_its_condition_finds_it(duck: Duck):
    """PRD-D25 on DuckDB (#648): in a `DOUBLE[3]` column, a vector with a number beyond FLOAT's range (1e308), which
    every request that keeps its row fails on (the distance is computed in FLOAT), is counted by
    `check_vector_search_sync`, and the condition its message ends with finds that row alone, beside a row of DOUBLE
    vectors FLOAT holds and one with an infinite element (a distance of infinity, no data mistake). Catches a check
    that casts the column and raises the database's own error, and a condition that misses the number or counts
    infinity."""
    rows = [row(1, 'blue', [1, 0, 0]), row(2, 'blue', [1e308, 0, 0]), row(3, 'crimson', [math.inf, 1, 0])]
    stored(duck, rows, 'DOUBLE[3]')
    outcome = checked(searching(), duck)
    assert isinstance(outcome, SchemaError), repr(outcome)
    message = str(outcome)
    assert re.search(r'(?<![\d.])1 rows', message), message
    precondition('WHERE ' in message, f'the message names no condition: {message}')
    condition = message.rsplit('WHERE ', 1)[1].rstrip().removesuffix('.')
    with duck.engine.connect() as connection:
        query = f'SELECT id FROM dtb_test_vec_items WHERE {condition} ORDER BY id'  # noqa: S608  # the library's own condition
        assert list(connection.exec_driver_sql(query).scalars()) == [2], condition


#: 1,200 integer keys, and their texts, whose vectors' l2 distances to the origin are 1 to 1,200 in no order of the
#: keys (tests/test_sql_vector_sqlite.py's `SPREAD`), so a draw of 1,000 leaves 200 rows out across the keys
TEXT_KEYED = Table(
    'dtb_test_vec_keys',
    MetaData(),
    SQLColumn('id', String(10), primary_key=True),
    SQLColumn('label', String(20)),
    SQLColumn('embedding', ARRAY(Float)),
)


@pytest.mark.parametrize('keyed', ['an integer key', 'a text key'])
def test_the_page_reads_a_draw_of_1000_keys_in_one_statement_in_its_order_and_under_a_client_order(
    duck: Duck, keyed: str
):
    """PRD-F49, PRD-D25 on DuckDB (#648): `top_k` 1,000 draws 1,000 keys, integers or texts, and the page reads them
    all back in one statement, nearest first (`length` 1,000); under a client's order (by key, descending, in the
    key's own order: text sorts `k999` before `k1000`) the page reads every key of the draw and cuts its window (from
    5, 10 rows); each request sends three statements: the total, the draw and the page. Catches a page bound to
    `ranked`'s 256 keys, a page read in batches, keys read back in another type (a text key compared as a number), and
    a window cut from the whole table under an order."""
    text = keyed == 'a text key'
    if text:
        duck.run('CREATE TABLE dtb_test_vec_keys (id VARCHAR PRIMARY KEY, label VARCHAR, embedding FLOAT[3])')
        duck.run(
            'INSERT INTO dtb_test_vec_keys (id, label, embedding) VALUES (?, ?, ?)',
            [(f'k{key}', f'item {key}', [value, 0, 0]) for key, value in SPREAD.items()],
        )
        table = SQLTable(
            TEXT_KEYED,
            [Column('id'), Column('label')],
            vector_search=VectorSearch('embedding', 3, distance='l2', top_k=1000),
        )
    else:
        stored(duck, [row(key, 'crimson', [value, 0, 0]) for key, value in SPREAD.items()])
        table = searching(distance='l2', top_k=1000)
    nearest_keys = sorted(SPREAD, key=SPREAD.__getitem__)[:1000]
    drawn: list[Any] = [f'k{key}' for key in nearest_keys] if text else nearest_keys
    ordered = sorted(drawn, reverse=True)
    cases = [
        ('nearest first', request('id', 'label', length=1000), drawn),
        (
            'by key, descending, from 5',
            request('id', 'label', order=[{'column': 0, 'dir': 'desc'}], start=5, length=10),
            ordered[5:15],
        ),
    ]
    for case, params, expected in cases:
        with Session(duck.engine) as session:
            _ = session.connection()  # a first connection learns the dialect, which is no statement of the request
            duck.sent.clear()
            response = table.fetch_sync(params, session, **nearest([0, 0, 0]))
        assert (ids(response), response.recordsFiltered) == (expected, 1000), case
        assert len(duck.sent) == 3, (case, len(duck.sent))


def test_the_check_of_a_select_in_the_apps_own_words_reports_a_column_its_table_lacks(duck: Duck):
    """PRD-D25 on DuckDB (#648): over a select written as text, whose table lacks the vector column, DuckDB says that a
    referenced column was not found, in other words than for a table: `check_vector_search_sync` raises `SchemaError`
    naming the vector column all the same. Catches DuckDB's own error passed on for the app's mistake."""
    duck.run(CREATE_UNVECTORED)
    named = {'id': Integer, 'label': String, 'team': String, 'embedding': ARRAY(Float)}
    written = text('SELECT id, label, team, embedding FROM dtb_test_vec_items').columns(**cast('Any', named))
    table = SQLTable(
        written.subquery('dtb_shown'), COLUMNS, unique_key='id', vector_search=VectorSearch('embedding', 3)
    )
    outcome = checked(table, duck)
    assert isinstance(outcome, SchemaError), repr(outcome)
    assert 'embedding' in str(outcome), str(outcome)


def test_a_text_key_declared_with_a_collation_is_read_back(duck: Duck):
    """PRD-F49 on DuckDB: the rows of a table whose text key is declared with a collation are drawn and read back.
    Catches the draw's keys cast to an array type with that collation, which no database takes."""
    duck.run('CREATE TABLE dtb_test_vec_keys (id VARCHAR PRIMARY KEY, embedding FLOAT[3])')
    duck.run('INSERT INTO dtb_test_vec_keys (id, embedding) VALUES (?, ?)', [('far', [2, 0, 0]), ('near', [1, 0, 0])])
    source = Table(
        'dtb_test_vec_keys',
        MetaData(),
        SQLColumn('id', String(10, collation='NOCASE'), primary_key=True),
        SQLColumn('embedding', ARRAY(Float)),
    )
    table = SQLTable(source, [Column('id')], vector_search=VectorSearch('embedding', 3, distance='l2'))
    assert ids(answered(table, duck, request('id'), **nearest([0, 0, 0]))) == ['near', 'far']


@pytest.mark.parametrize('native', [True, False], ids=['a UUID', '32 hex digits'])
def test_a_uuid_key_is_read_back_as_the_column_stores_it(duck: Duck, *, native: bool):
    """PRD-F49 on DuckDB (#647's review): a `Uuid` key, stored as DuckDB's `UUID` or as its 32 hexadecimal digits
    (`native_uuid=False`), is drawn and read back. Catches the drawn keys bound in another spelling than the stored
    one: an empty page beside a count of every row."""
    keys = [uuid.UUID(int=place) for place in (2, 1)]
    duck.run(f'CREATE TABLE dtb_test_vec_keys (id {"UUID" if native else "VARCHAR"} PRIMARY KEY, embedding FLOAT[3])')
    rows = [(str(key) if native else key.hex, [place, 0, 0]) for place, key in enumerate(keys, 1)]
    duck.run('INSERT INTO dtb_test_vec_keys (id, embedding) VALUES (?, ?)', rows)
    source = Table(
        'dtb_test_vec_keys',
        MetaData(),
        SQLColumn('id', Uuid(native_uuid=native), primary_key=True),
        SQLColumn('embedding', ARRAY(Float)),
    )
    table = SQLTable(source, [Column('id')], vector_search=VectorSearch('embedding', 3, distance='l2'))
    with Session(duck.engine) as session:
        response = table.fetch_sync(request('id'), session, **nearest([0, 0, 0]))
    assert (ids(response), response.recordsFiltered) == (keys, 2)


def binds(parameters: object, vector: Sequence[float]) -> bool:
    """Whether ``parameters`` hold ``vector`` as one bound value: a sequence of its numbers, in float32 or double."""
    if isinstance(parameters, Mapping):
        return any(binds(each, vector) for each in cast('Mapping[object, object]', parameters).values())
    if not isinstance(parameters, list | tuple):
        return False
    values = cast('Sequence[object]', parameters)
    if len(values) == len(vector) and all(isinstance(each, int | float) for each in values):
        return all(math.isclose(cast('float', a), b, rel_tol=1e-6) for a, b in zip(values, vector, strict=True))
    return any(binds(each, vector) for each in values)


#: The child table of texts, and of child vectors where they share it: `body` a text or NULL, `embedding` a vector or
#: NULL
texts = Table(
    'dtb_test_vec_chunks',
    MetaData(),
    SQLColumn('id', Integer, primary_key=True, autoincrement=False),
    SQLColumn('parent_id', Integer),
    SQLColumn('body', String(40)),
    SQLColumn('embedding', ARRAY(Float)),
)
CREATE_TEXTS = (
    'CREATE TABLE dtb_test_vec_chunks (id INTEGER PRIMARY KEY, parent_id INTEGER, body VARCHAR, embedding FLOAT[3])'
)
INSERT_TEXTS = 'INSERT INTO dtb_test_vec_chunks (id, parent_id, body, embedding) VALUES (?, ?, ?, ?)'
CREATE_PASSAGES = 'CREATE TABLE dtb_test_vec_passages (id INTEGER PRIMARY KEY, parent_id INTEGER, body VARCHAR)'


def test_the_query_vector_and_text_are_bound_and_no_statement_message_or_log_line_holds_them_or_a_search_value(
    duck: Duck, caplog: pytest.LogCaptureFixture
):
    """PRD-F49, PRD-F50, PRD-A6 on DuckDB (#648): through `fetch_sync`, a query vector, a search value (`qz7`) and a
    query text (`zq8`), which every label and every child text holds, are bound: each request binds the vector as one
    value and no statement's text holds any of them, over the table's rows and over a child table's texts
    (`child_text`); no log line of the library holds any, at DEBUG, nor does any message it answers or raises: a user's
    mistake beside the vector (a control character), and the refusal of `vector_type='halfvec'` and of
    `extension_schema`. The requests are answered (the rows are found). Catches the vector, the value or the text
    rendered into the SQL (a list literal, `literal_execute`), and any of them quoted by a log line or a message. It
    cannot see a log line or message of a path it does not run, nor the database's own error."""
    caplog.set_level(logging.DEBUG, logger='datatables_backend')
    rows = [row(key, 'crimson', [key * 0.25, 1.5, -0.75], label=f'qz7 {UNSAID_TEXT} item {key}') for key in range(1, 6)]
    stored(duck, rows)
    duck.run(CREATE_TEXTS)
    duck.run(INSERT_TEXTS, [(key, key, f'{UNSAID_TEXT} chunk', None) for key in range(1, 6)])
    fused = SQLTable(
        vectors, COLUMNS, vector_search=VectorSearch('embedding', 3, top_k=3), full_text_search=FullTextSearch(label_at)
    )
    by_child_text = SQLTable(
        vectors,
        COLUMNS,
        vector_search=VectorSearch('embedding', 3, top_k=3),
        full_text_search=FullTextSearch(partial(in_body, table=texts)),
        child_text=child_text(texts),
    )
    searched = request(*NAMES, search={'value': 'qz7', 'regex': False})
    asked = {**nearest(UNSAID_VECTOR), 'query_text': UNSAID_TEXT}
    bound: list[bool] = []
    for table, keywords in ((fused, asked), (by_child_text, asked), (fused, nearest(UNSAID_VECTOR))):
        start = len(duck.sent)
        response = answered(table, duck, searched, **keywords)
        precondition(len(ids(response)) == 3, f'answered {ids(response)}')
        bound.append(any(binds(parameters, UNSAID_VECTOR) for _, parameters in duck.sent[start:]))
    assert bound == [True, True, True], duck.statements()
    messages: list[str] = []
    mistaken = answered(fused, duck, request(*NAMES, search={'value': 'qz7\x01', 'regex': False}), **asked)
    precondition(mistaken.errorCode == 'invalid_character', f'answered {mistaken.errorCode}')
    messages.append(str(mistaken.error))
    for options in ({'vector_type': 'halfvec'}, {'extension_schema': 'extensions'}):
        outcome = refused(searching(**options), duck, searched, **nearest(UNSAID_VECTOR))
        precondition(isinstance(outcome, SchemaError), f'{options}: {outcome!r}')
        messages.append(str(outcome))
    statements = duck.statements()
    assert [(needle, each) for each in statements for needle in UNSAID if needle in each] == []
    logged = logged_by_library(caplog)
    assert [needle for needle in UNSAID if needle in logged] == []
    assert [(needle, each) for each in messages for needle in UNSAID if needle in each] == []


# -- full text beside the vector (PRD-F50, #642, #643, #603) ----------------------------------------------------------

#: tests/test_sql_vector.py's `FUSION_ROWS` as `dtb_test_vec_items` holds them
FUSION_STORED: list[Stored] = [
    (each['id'], each['label'], each['team'], each['active'], each['v']) for each in FUSION_ROWS
]


def fusing(query: Callable[[Any], Any] = label_at, **options: Any) -> SQLTable:
    """`vectors` under l2 with `top_k` 3 and the full-text ranking ``query``, as tests/test_sql_vector.py's `fusing`."""
    return SQLTable(
        vectors,
        COLUMNS,
        vector_search=VectorSearch('embedding', 3, distance='l2', top_k=3, **options),
        full_text_search=FullTextSearch(query),
    )


@pytest.mark.parametrize(('words', 'column_search', 'expected'), FUSED)
def test_a_query_text_and_a_query_vector_answer_the_top_k_rows_fused_by_reciprocal_rank_on_duckdb(
    duck: Duck, words: str, column_search: dict[str, dict[str, Any]], expected: list[int]
):
    """PRD-F50, PRD-O11 on DuckDB (#648): with a query text beside a query vector, `fetch_sync` answers the rows
    PostgreSQL and SQLite answer (tests/test_sql_vector.py's `FUSED`, reckoned by hand): the `top_k` best sums of
    1/(60 + place) over the text half (DuckDB's `instr`) and the nearest rows, a tie by the nearest place; a row
    without a vector (1) enters through the text; `recordsTotal` is every row, `recordsFiltered` the rows kept. Catches
    DuckDB's refusal kept (today's `SchemaError`), the halves not summed, a row without a vector dropped from the text
    half, and a filter applied to one half only."""
    stored(duck, FUSION_STORED)
    params = request(*NAMES, column_search=column_search)
    response = answered(fusing(), duck, params, **nearest(ORIGIN), query_text=words)
    assert (ids(response), response.recordsTotal, response.recordsFiltered) == (expected, 6, len(expected))


@pytest.mark.parametrize(('words', 'column_search', 'expected'), ALONE)
def test_a_query_text_alone_on_a_table_with_vector_search_answers_the_top_k_matches_on_duckdb(
    duck: Duck, words: str, column_search: dict[str, dict[str, Any]], expected: list[int]
):
    """PRD-F50 (#603) on DuckDB, a still-works guard of #648: a query text without a query vector on a table that
    declares `vector_search` beside its `full_text_search` is answered with the text half alone, `VectorSearch`'s
    `top_k` (3), as on SQLite (`ALONE`); `recordsTotal` every row, `recordsFiltered` the rows kept. Today's answer,
    pinned so that DuckDB's new vector path leaves it as it is. Catches the text alone sent down the vector's draw
    (refused without a vector, or every row), and the cut or the order lost."""
    stored(duck, FUSION_STORED)
    params = request(*NAMES, column_search=column_search)
    response = answered(fusing(), duck, params, query_text=words)
    assert (ids(response), response.recordsTotal, response.recordsFiltered) == (expected, 6, len(expected))


# -- child vectors: a parent's distance is its nearest child vector's (PRD-D26) -----------------------------------------

#: The child table of child vectors: any number per parent, `parent_id` holding the parent's key
chunks = Table(
    'dtb_test_vec_chunks',
    MetaData(),
    SQLColumn('id', Integer, primary_key=True, autoincrement=False),
    SQLColumn('parent_id', Integer),
    SQLColumn('embedding', ARRAY(Float)),
)
CREATE_CHUNKS = 'CREATE TABLE dtb_test_vec_chunks (id INTEGER PRIMARY KEY, parent_id INTEGER, embedding {kind})'
INSERT_CHUNKS = 'INSERT INTO dtb_test_vec_chunks (id, parent_id, embedding) VALUES (?, ?, ?)'


def family(
    duck: Duck,
    parent_rows: Sequence[Parent],
    children: Sequence[Child],
    *,
    kind: str = 'FLOAT[3]',
    tables: tuple[str, str] = (CREATE_UNVECTORED, CREATE_CHUNKS),
) -> None:
    """``parent_rows`` in a new `dtb_test_vec_items` and ``children`` in a new `dtb_test_vec_chunks`, created by
    ``tables``' two statements, a vector column of the type ``kind``."""
    for create in tables:
        duck.run(create.format(kind=kind))
    duck.run(INSERT_PARENTS, parent_rows)
    duck.run(INSERT_CHUNKS, children)


def by_children(**options: Any) -> SQLTable:
    """`parents` ranked by their nearest vector in `chunks`' column `embedding` of 3 dimensions, with ``options`` of
    `VectorSearch` (PRD-D26); `base_filter` and `full_text_search` go to the table."""
    table_options = {name: options.pop(name) for name in ('base_filter', 'full_text_search') if name in options}
    return SQLTable(
        parents,
        COLUMNS,
        vector_search=VectorSearch('embedding', 3, **options),
        child_vectors=ChildVectors(chunks, 'parent_id'),
        **table_options,
    )


@pytest.mark.parametrize('kind', ['FLOAT[3]', 'DOUBLE[]'])
@pytest.mark.parametrize(('distance', 'undistanced'), UNDISTANCED_CASES)
def test_child_vectors_rank_each_parent_once_by_its_nearest_numeric_child_under_every_filter_paged_and_ordered(
    duck: Duck, distance: Distance, undistanced: list[float], kind: str
):
    """PRD-D26, PRD-F49, PRD-O10, PRD-C21 on DuckDB (#648): `fetch_sync` with a query vector ranks each parent the base
    filter, the scope and the request's filter leave once, by its nearest child vector (cosine, l2, inner_product),
    exact, a tie by the parent's key (3 before 6, whose child has the lower key), at most `top_k` (4), in a fixed-size
    FLOAT array and in a DOUBLE list: a child whose vector is NULL, or whose distance is NaN (a zero vector under cosine,
    a NaN element), takes no part and never wins over a numeric sibling (7's), a parent with only such children (13)
    or with none (14) takes no part, so `top_k` 20 answers the 9 parents with a distance; `recordsTotal` counts parents
    under the base filter and the scope (12), `recordsFiltered` the parents kept; `start` and `length` walk the draw,
    and a client's order sorts the draw's parents (by label) and then cuts its window. Catches DuckDB's refusal kept
    (today's `SchemaError`), a NaN child that wins (DuckDB's `max` and a descending order take NaN first) or makes its
    parent's distance NaN, a parent of NaN children kept, a parent ranked by its farthest or average child or repeated
    per child, a filter dropped, and `top_k` or either count taken in child rows."""
    children = [*FAMILY_CHILDREN, (107, 5, None), (109, 7, undistanced), (113, 13, undistanced), (114, 13, None)]
    family(duck, FAMILY_PARENTS, children, kind=kind)
    active = parents.c.active.is_(True)
    drawn = nearest_parents(FAMILY_CHILDREN, set(range(1, 10)), distance, 4)
    precondition({3, 6} <= set(drawn), f'the draw {drawn} holds no tie')
    every = nearest_parents(FAMILY_CHILDREN, set(range(1, 10)), distance, 20)
    by_label = sorted(drawn, key=label_of)
    label_order = [{'column': 1, 'dir': 'asc'}]
    four, twenty = (
        by_children(distance=distance, top_k=4, base_filter=active),
        by_children(distance=distance, top_k=20, base_filter=active),
    )
    cases = [
        ('the whole draw', four, request(*NAMES, column_search=CRIMSON), drawn, 4),
        ('its second page of 2', four, request(*NAMES, column_search=CRIMSON, start=2, length=2), drawn[2:], 4),
        (
            'ordered by label from 1, 2 rows',
            four,
            request(*NAMES, column_search=CRIMSON, order=label_order, start=1, length=2),
            by_label[1:3],
            4,
        ),
        ('top_k 20', twenty, request(*NAMES, column_search=CRIMSON, length=20), every, 9),
    ]
    for case, table, params, expected, filtered in cases:
        response = answered(table, duck, params, scope=parents.c.id != 11, **nearest(QUERY))
        assert (ids(response), response.recordsTotal, response.recordsFiltered) == (expected, 12, filtered), case


#: Four parents; the three child rows nearest to `QUERY` under cosine are all parent 1's, so a draw of
#: `max_exact_rows` (3) child rows, PostgreSQL's above the bound, holds one parent
BOUND_PARENTS: list[Parent] = [(key, f'item {key}', 'crimson', True) for key in range(1, 5)]
BOUND_CHILDREN: list[Child] = [
    (1, 1, [4, 1, 0]),
    (2, 1, [8, 2, 0]),
    (3, 1, [4, 1, 1]),
    (4, 2, [1, 0, 0]),
    (5, 3, [0, 1, 0]),
    (6, 4, [-1, 0, 0]),
]


def test_max_exact_rows_changes_nothing_under_child_vectors_on_duckdb(duck: Duck):
    """PRD-D26, PRD-C21 on DuckDB (#648): with `max_exact_rows` at `top_k` (3) and six child rows, more than that,
    `fetch_sync` answers the exact 3 nearest parents and counts once, the total. Catches the bound honoured as on
    PostgreSQL (the count, then a draw of 3 child rows, which holds parent 1 alone: a capped answer of one parent)."""
    family(duck, BOUND_PARENTS, BOUND_CHILDREN)
    table = by_children(top_k=3, max_exact_rows=3)
    with Session(duck.engine) as session:
        _ = session.connection()  # a first connection learns the dialect, which is no statement of the request
        duck.sent.clear()
        response = table.fetch_sync(request(*NAMES), session, **nearest(QUERY))
    assert ids(response) == nearest_parents(BOUND_CHILDREN, {1, 2, 3, 4}, 'cosine', 3)
    assert len([each for each in duck.statements() if COUNT.search(each)]) == 1, duck.statements()


@pytest.mark.parametrize(
    ('tables', 'children', 'named'),
    [
        pytest.param(
            (CREATE_UNVECTORED, CREATE_CHUNKS),
            [(1, 1, [1, 0, 0]), (2, 1, None)],
            (),
            id='a fitting child beside a parent without the column',
        ),
        pytest.param(
            (CREATE, CREATE_CHUNKS),
            [(1, 1, [1, 0, 0]), (2, 1, None), (3, 1, [1, 0]), (4, 1, [1, None, 0]), (5, 2, []), (6, 2, [1, 0, 0, 0])],
            ('embedding',),
            id='four malformed values in the child beside a fitting parent',
        ),
        pytest.param(
            (CREATE, 'CREATE TABLE dtb_test_vec_chunks (id INTEGER PRIMARY KEY, parent_id INTEGER)'),
            [],
            ('embedding', 'dtb_test_vec_chunks'),
            id='a child without the column beside a parent with it',
        ),
    ],
)
def test_the_check_under_child_vectors_reads_the_childs_table(
    duck: Duck, tables: tuple[str, str], children: list[Child], named: tuple[str, ...]
):
    """PRD-D26, PRD-D25 on DuckDB (#648): under child vectors, `check_vector_search_sync` reads the vector column in
    the child's table (a `FLOAT[]` list): a fitting child (a vector and a NULL) beside a parent without the column
    returns True; four values in the child with a NULL element or of another length, beside a parent whose own column
    holds only NULL, raise `SchemaError` with their count and the column; a child without the column, beside a parent
    with it, raises `SchemaError` naming the column and the child's table. Catches DuckDB's refusal kept (today's
    `SchemaError`, which names none of these), and the parent's table checked in place of the child's."""
    family(
        duck,
        [(1, 'item 1', 'crimson', True), (2, 'item 2', 'crimson', True)],
        children,
        kind='FLOAT[]',
        tables=tables,
    )
    outcome = checked(by_children(), duck)
    if not named:
        assert outcome is True, repr(outcome)
        return
    assert isinstance(outcome, SchemaError), repr(outcome)
    message = str(outcome)
    assert [each for each in named if each not in message] == [], message
    if children:
        assert re.search(r'(?<![\d.])4(?![\d.])', message), message


def test_a_query_text_is_fused_with_the_nearest_parents_of_child_vectors_on_duckdb(duck: Duck):
    """PRD-F50, PRD-D26 on DuckDB (#648): with child vectors, a query text beside the query vector is fused with the
    nearest parents, each ranked once by its nearest child, through `fetch_sync`, as `FUSED`'s first case reckons it:
    `kiwi` answers 2, 4, 1 (parent 1, whose only child has no vector, entering through the text), `recordsTotal` the 6
    parents and `recordsFiltered` the 3 rows kept. Catches DuckDB's refusal kept (today's `SchemaError`), and the
    fusion fed child rows instead of parents."""
    family(duck, FUSION_PARENTS, FUSION_CHILDREN)
    table = by_children(distance='l2', top_k=3, full_text_search=FullTextSearch(partial(instr, table=parents)))
    response = answered(table, duck, request(*NAMES), **nearest(ORIGIN), query_text='kiwi')
    assert (ids(response), response.recordsTotal, response.recordsFiltered) == ([2, 4, 1], 6, 3)


# -- a query text over a child table: a parent scores as its best child text (PRD-F50, #643) ------------------------

OWN = "the parents' own vector column"
ANOTHER = 'child vectors in another table'
SAME = 'child vectors in the same table'


def child_texted(duck: Duck, shape: str) -> tuple[SQLTable, Table]:
    """tests/test_sql_vector_sqlite.py's `child_texted` on DuckDB: #643's rows in ``shape``'s tables, and the table
    over them (under l2 with `top_k` 3, the base filter `team` not `violet`, `in_body` over the child texts' table and
    `child_text` naming it) and its parents' table; the vectors are the parents' own (`OWN`) or child vectors in
    `dtb_test_vec_chunks` (`FUSION_CHILDREN`), beside the texts in `dtb_test_vec_passages` (`ANOTHER`) or among them
    (`SAME`)."""
    own = shape == OWN
    duck.run(CREATE.format(kind='FLOAT[3]') if own else CREATE_UNVECTORED)
    duck.run(CREATE_TEXTS)
    duck.run(CREATE_PASSAGES)
    if own:
        duck.run(INSERT, [*FUSION_STORED, *((*each, None) for each in LEFT_OUT)])
    else:
        duck.run(INSERT_PARENTS, [*FUSION_PARENTS, *LEFT_OUT])
        duck.run(INSERT_TEXTS, [(key, owner, None, vector) for key, owner, vector in FUSION_CHILDREN])
    if shape == ANOTHER:
        duck.run('INSERT INTO dtb_test_vec_passages (id, parent_id, body) VALUES (?, ?, ?)', CHILD_TEXTS)
    else:
        duck.run(INSERT_TEXTS, [(*each, None) for each in CHILD_TEXTS])
    source = vectors if own else parents
    child = passages if shape == ANOTHER else texts
    vectored: dict[str, Any] = (
        {} if own else {'child_vectors': ChildVectors(chunks if shape == ANOTHER else texts, 'parent_id')}
    )
    table = SQLTable(
        source,
        COLUMNS,
        base_filter=source.c.team != 'violet',
        vector_search=VectorSearch('embedding', 3, distance='l2', top_k=3),
        full_text_search=FullTextSearch(partial(in_body, table=child)),
        child_text=child_text(child),
        **vectored,
    )
    return table, source


@pytest.mark.parametrize('shape', [OWN, ANOTHER, SAME])
def test_a_query_text_over_child_texts_ranks_each_parent_once_by_its_best_child_on_duckdb(duck: Duck, shape: str):
    """#643, PRD-F50 over a child table on DuckDB (#648): with `child_text`, the text half is the parents with a
    matching child text under the base filter, the scope and the request's column search, each once and scored by its
    best text, fused by parent with the nearest rows: `kiwi` answers `CHILD_FUSED`'s reckoning, 4, 3, 2, through
    `fetch_sync`, `recordsTotal` the 7 parents under the base filter and the scope and `recordsFiltered` the 3 kept,
    with the parents' own vectors, and with child vectors in another table or in the texts' own (the vector alone
    answers 4, 2, 3: asserted first). Catches DuckDB's refusal kept (today's `SchemaError`), and each mistake
    `CHILD_FUSED` reckons (a parent by its worst or first text, repeated per text, `top_k` cut in texts, a tie by the
    text's key, a filter left out of the text half)."""
    table, source = child_texted(duck, shape)
    params = request(*NAMES, column_search=E_TEAMS)
    scope = source.c.id != 8
    precondition(
        ids(answered(table, duck, params, scope=scope, **nearest(ORIGIN))) == [4, 2, 3], 'the vector alone differs'
    )
    response = answered(table, duck, params, scope=scope, **nearest(ORIGIN), query_text='kiwi')
    assert (ids(response), response.recordsTotal, response.recordsFiltered) == (CHILD_FUSED, 7, 3)


def test_a_query_text_alone_over_child_texts_ranks_each_parent_once_by_its_best_child_on_duckdb(duck: Duck):
    """PRD-F50 over a child table (#643) alone (#603) on DuckDB, a still-works guard of #648: with `child_text` and no
    query vector, `kiwi` is answered with the parents that have a matching child text under every filter, each once by
    its best text, at most `top_k` (3): 3, 2, 4, `recordsTotal` 7 and `recordsFiltered` 3, as on SQLite. Today's
    answer, which no test held on DuckDB, pinned so that DuckDB's new path leaves it as it is. Catches a parent ranked
    by its worst text, repeated per text, the cut taken in texts, and a filter left out."""
    _, source = child_texted(duck, OWN)
    table = SQLTable(
        source,
        COLUMNS,
        base_filter=source.c.team != 'violet',
        full_text_search=words_search(partial(in_body, table=texts), 3),
        child_text=child_text(texts),
    )
    response = answered(table, duck, request(*NAMES, column_search=E_TEAMS), scope=source.c.id != 8, query_text='kiwi')
    assert (ids(response), response.recordsTotal, response.recordsFiltered) == ([3, 2, 4], 7, 3)


# -- the distance and the nearest child's columns as row fields (#602) ------------------------------------------------


def noted_table(key: str, *, with_parent: bool) -> Table:
    """The child table of the tests below, keyed by its column ``key``, with its parent where ``with_parent``: a
    parent, a text, a time and a vector."""
    return Table(
        'dtb_test_vec_chunks',
        MetaData(),
        SQLColumn(key, Integer, primary_key=True, autoincrement=False),
        SQLColumn('parent_id', Integer, primary_key=with_parent, autoincrement=False),
        SQLColumn('body', String(40)),
        SQLColumn('written', DateTime),
        SQLColumn('embedding', ARRAY(Float)),
    )


#: A key of its own, `id`, unique over the table: `ChildVectors` takes the primary key
OWN_KEY = ChildShape(
    'CREATE TABLE dtb_test_vec_chunks (id INTEGER PRIMARY KEY, parent_id INTEGER, body VARCHAR, written TIMESTAMP, '
    'embedding FLOAT[3])',
    noted_table('id', with_parent=False),
    'INSERT INTO dtb_test_vec_chunks (id, parent_id, body, written, embedding) VALUES (?, ?, ?, ?, ?)',
    lambda parent, key: parent * 100 + key,
    {},
)
#: Keyed by the parent and a position, which repeats across parents: `unique_key='position'`
POSITIONED = ChildShape(
    'CREATE TABLE dtb_test_vec_chunks (position INTEGER, parent_id INTEGER, body VARCHAR, written TIMESTAMP, '
    'embedding DOUBLE[], PRIMARY KEY (parent_id, position))',
    noted_table('position', with_parent=True),
    'INSERT INTO dtb_test_vec_chunks (position, parent_id, body, written, embedding) VALUES (?, ?, ?, ?, ?)',
    lambda _, key: key,
    {'unique_key': 'position'},
)
CHILD_SHAPES = [
    pytest.param(OWN_KEY, id="the child's key of one column, FLOAT[3]"),
    pytest.param(POSITIONED, id="a position unique among a parent's children, DOUBLE[]"),
]


def noted_family(
    duck: Duck, shape: ChildShape, parent_rows: Sequence[Parent], children: Sequence[Noted], undistanced: list[float]
) -> None:
    """``parent_rows`` in a new `dtb_test_vec_items` and ``children`` in a new `dtb_test_vec_chunks` of ``shape``, each
    `UNDISTANCED` vector stored as ``undistanced``."""
    duck.run(CREATE_UNVECTORED)
    duck.run(shape.create)
    duck.run(INSERT_PARENTS, parent_rows)
    duck.run(
        shape.insert,
        [
            (shape.stored_key(owner, key), owner, body, written, undistanced if vector == UNDISTANCED else vector)
            for key, owner, body, written, vector in children
        ],
    )


def by_nearest_child(shape: ChildShape, **options: Any) -> SQLTable:
    """`parents` over child vectors in ``shape``'s table, showing `NOTED_COLUMNS` of the nearest child and the distance
    (#602); `full_text_search` goes to the table, the rest of ``options`` to `VectorSearch`."""
    table_options = {name: options.pop(name) for name in ('full_text_search',) if name in options}
    return SQLTable(
        parents,
        COLUMNS,
        vector_search=VectorSearch('embedding', 3, distance_column=DISTANCE, **options),
        child_vectors=ChildVectors(shape.table, 'parent_id', columns=NOTED_COLUMNS, **shape.options),
        **table_options,
    )


@pytest.mark.parametrize('distance', DISTANCES)
def test_each_row_carries_its_distance_to_the_query_vector_under_every_order_and_page(duck: Duck, distance: Distance):
    """#602, PRD-D25, PRD-O10 on DuckDB (#648): a table that declares `distance_column` answers a query vector, through
    `fetch_sync`, with each row's distance under that name, as the declared distance defines it (cosine, l2, the
    negated inner product), nearest first, under a client's order (by label) and on each page of the draw. Catches the
    distance of another operator or sign, and a distance read from another row than its own."""
    table = SQLTable(
        vectors,
        COLUMNS,
        base_filter=vectors.c.active.is_(True),
        vector_search=VectorSearch('embedding', 3, distance=distance, top_k=4, distance_column=DISTANCE),
    )
    stored(duck, NEAR_ROWS)
    drawn = nearest_of(KEPT, distance, 4)
    by_label = sorted(drawn, key=label_of)
    label_order = [{'column': 1, 'dir': 'asc'}]
    cases = [
        ('the whole draw', request(*NAMES, column_search=CRIMSON), drawn),
        ('its second page of 2', request(*NAMES, column_search=CRIMSON, start=2, length=2), drawn[2:]),
        (
            'ordered by label from 1, 2 rows',
            request(*NAMES, column_search=CRIMSON, order=label_order, start=1, length=2),
            by_label[1:3],
        ),
    ]
    for case, params, keys in cases:
        expected = [(key, close_to(pgvector_distance(distance, KEPT[key], QUERY))) for key in keys]
        response = answered(table, duck, params, scope=vectors.c.id != 11, **nearest(QUERY))
        assert [(each['id'], each[DISTANCE]) for each in response.data] == expected, case


@pytest.mark.parametrize('shape', CHILD_SHAPES)
@pytest.mark.parametrize(('distance', 'undistanced'), UNDISTANCED_CASES)
def test_each_row_carries_its_nearest_numeric_childs_columns_and_distance_under_every_order_and_page(
    duck: Duck, shape: ChildShape, distance: Distance, undistanced: list[float]
):
    """#602, PRD-D26 on DuckDB (#648): under child vectors that declare child columns, each row of `fetch_sync`
    carries, in `to_dict()`'s JSON values, its distance and the columns of its nearest child whose distance is a
    number: a tie on distance by the child's key ascending (2's lower key, stored last), never a child whose vector is
    NULL or whose distance is NaN (3's, of the lower keys), with the child table's own key or a position unique among
    one parent's children (`unique_key`); nearest first, under a client's order, on a page from the second row; a
    parent with no such child (5) takes no part. Catches DuckDB's refusal kept (today's `SchemaError`), a NaN child
    that wins (DuckDB sorts NaN above every number, so a descending pick or `max` takes it), a child picked by the
    order it was stored or by the highest key, the position joined without its parent, and another row's fields."""
    noted_family(duck, shape, NOTED_PARENTS, NOTED_CHILDREN, undistanced)
    best = nearest_noted(NOTED_CHILDREN, distance)
    precondition(sorted(best) == [1, 2, 3, 4], f'the parents with a usable child are {sorted(best)}')
    drawn = sorted(best, key=lambda key: (best[key][0], key))
    by_label = sorted(drawn, key=label_of)
    label_order = [{'column': 1, 'dir': 'asc'}]
    cases = [
        ('nearest first', request(*NAMES), drawn),
        ('a page of 2 from the second', request(*NAMES, start=1, length=2), drawn[1:3]),
        ('ordered by label', request(*NAMES, order=label_order), by_label),
    ]
    table = by_nearest_child(shape, distance=distance)
    for case, params, keys in cases:
        expected = [
            {
                'id': key,
                'label': label_of(key),
                'team': 'crimson',
                DISTANCE: close_to(best[key][0]),
                'chunk_text': best[key][1][2],
                'written': best[key][1][3].replace(' ', 'T'),
            }
            for key in keys
        ]
        response = answered(table, duck, params, **nearest(QUERY))
        assert response.to_dict()['data'] == expected, case


FUSED_SHAPES = ['own column', 'child vectors']


@pytest.mark.parametrize('shape', FUSED_SHAPES)
def test_a_row_the_text_half_alone_finds_carries_its_own_distance_and_nearest_child_on_duckdb(duck: Duck, shape: str):
    """#602, PRD-F50 on DuckDB (#648): with a query text beside the query vector (`FUSED`'s `kiwi`, alone and among
    `red`), each row of `fetch_sync` carries its distance (and its nearest child's columns) whichever half found it: 5,
    which the text alone finds among `red`, its own (9, `near 5`); 1, which the text alone finds and has no usable
    vector (NULL on its own column; a NULL and a NaN element as its children), None for each field. Catches a row the
    text half found given None though it has a vector, and a row without a usable vector given a NaN distance or a
    child's columns."""
    if shape == 'own column':
        stored(duck, FUSION_STORED)
        table = fusing(distance_column=DISTANCE)
        shown: tuple[str, ...] = (DISTANCE,)
    else:
        noted_family(duck, OWN_KEY, FUSION_PARENTS, FUSION_NOTED, [math.nan, 1, 0])
        table = by_nearest_child(
            OWN_KEY, distance='l2', top_k=3, full_text_search=FullTextSearch(partial(instr, table=parents))
        )
        shown = (DISTANCE, 'chunk_text')
    red = {'team': {'value': 'red'}}
    for column_search, keys in (({}, [2, 4, 1]), (red, [2, 5, 3])):
        reckoned = {key: (close_to(FUSION_GAPS[key]), None if key == 1 else f'near {key}') for key in keys}
        expected = [(key, *reckoned[key][: len(shown)]) for key in keys]
        params = request(*NAMES, column_search=column_search)
        response = answered(table, duck, params, **nearest(ORIGIN), query_text='kiwi')
        assert [(each['id'], *(each[name] for name in shown)) for each in response.data] == expected


def test_a_distance_that_is_no_finite_number_is_none_in_the_rows_themselves(duck: Duck):
    """#602, PRD-R1 on DuckDB (#648): a distance that is no finite number (DuckDB's l2 from a vector with an infinite
    element, infinity) is None in `response.data` itself, through `fetch_sync`, beside the finite distance of the row
    at the query; the row stays in the answer, after it. Catches infinity passed on as the row's value, and the row
    dropped as a NaN distance is."""
    stored(duck, [row(1, 'crimson', [math.inf, 0, 0]), row(2, 'crimson', [0, 0, 0])], 'FLOAT[3]')
    table = searching(distance='l2', distance_column=DISTANCE)
    response = answered(table, duck, request(*NAMES), **nearest([0, 0, 0]))
    assert [(each['id'], each[DISTANCE]) for each in response.data] == [(2, 0.0), (1, None)]
