"""What a search by meaning on the SQL backend sends and reads back, whatever the database (PRD-F49, PRD-F50, PRD-R8,
#602): on SQLite with sqlite-vec, and compiled for SQL Server and MySQL with canned answers, as no server runs here. The
databases' own files hold their answers."""

from collections.abc import Iterator
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Column as SQLColumn
from sqlalchemy import Integer
from sqlalchemy import LargeBinary
from sqlalchemy import MetaData
from sqlalchemy import String
from sqlalchemy import Table
from sqlalchemy import create_engine
from sqlalchemy.dialects import mssql
from sqlalchemy.dialects import mysql
from sqlalchemy.dialects import sqlite
from sqlalchemy.engine import Dialect

from datatables_backend import Column
from datatables_backend import FullTextSearch
from datatables_backend import VectorSearch
from datatables_backend.sqlalchemy import ChildVectors
from datatables_backend.sqlalchemy import SQLTable

from .conftest import VecEngines
from .conftest import nearest
from .conftest import request
from .reference_evaluator import pgvector_distance
from .test_sql import CASCADE
from .test_sql import ByStatement
from .test_sql import ids
from .test_sql_vector_sqlite import QUERY
from .test_sql_vector_sqlite import answered
from .test_sql_vector_sqlite import instr
from .test_sql_vector_sqlite import row
from .test_sql_vector_sqlite import stored
from .test_sql_vector_sqlite import vectors

NEAR = {1: [1, 0, 0], 2: [0, 1, 0], 3: [3, 1, 1]}


async def test_a_rows_distance_is_read_by_its_key_wherever_the_key_is_declared(sqlite_vec: VecEngines):
    """#602: a table that declares its key after other columns carries each row's own distance. Catches the distances
    asked for by the first declared column, which finds none."""
    stored(sqlite_vec, [row(key, 'red', vector) for key, vector in NEAR.items()])
    table = SQLTable(
        vectors,
        [Column('label'), Column('team'), Column('id')],
        vector_search=VectorSearch('embedding', 3, top_k=3, distance_column='gap'),
    )
    expected = {key: pgvector_distance('cosine', vector, QUERY) for key, vector in NEAR.items()}
    for response in await answered(table, sqlite_vec, request('label', 'team', 'id'), **nearest(QUERY)):
        assert {row['id']: row['gap'] for row in response.data} == pytest.approx(expected)


async def test_a_query_vector_alone_runs_no_text_ranking(sqlite_vec: VecEngines):
    """PRD-F50: a table that declares `full_text_search` too answers a query vector without a text by the draw alone.
    Catches the app's ranking run without a text, one more statement on every such request."""
    stored(sqlite_vec, [row(key, 'red', vector) for key, vector in NEAR.items()])
    table = SQLTable(
        vectors, [Column('id')], vector_search=VectorSearch('embedding', 3), full_text_search=FullTextSearch(instr)
    )
    for response in await answered(table, sqlite_vec, request('id'), **nearest(QUERY)):
        assert ids(response) == [1, 3, 2]
    assert not [statement for statement in sqlite_vec.statements() if 'instr' in statement]


async def test_the_check_runs_on_a_connection_as_on_a_session(sqlite_vec: VecEngines):
    """PRD-D25: `check_vector_search` takes an `AsyncConnection`, and its sync twin a `Connection`, which route no
    statement. Catches a session's keyword passed to a connection: a `TypeError` at the app's start."""
    stored(sqlite_vec, [row(key, 'red', vector) for key, vector in NEAR.items()])
    table = SQLTable(vectors, [Column('id')], vector_search=VectorSearch('embedding', 3))
    with sqlite_vec.engine.connect() as connection:
        assert table.check_vector_search_sync(connection) is True
    async with sqlite_vec.async_engine.connect() as connection:
        assert await table.check_vector_search(connection) is True


def test_a_query_vector_opens_no_connection_but_those_its_statements_run_on(sqlite_vec: VecEngines, tmp_path: Path):
    """#591 for a query vector: a session that sends each `Select` to one engine and anything else to another answers by
    the first alone, as every statement of the request is a `Select`. Catches a connection opened beside them, which
    fails the request where the other database is away."""
    stored(sqlite_vec, [row(key, 'red', vector) for key, vector in NEAR.items()])
    away = create_engine(f'sqlite:///{tmp_path / "no such directory" / "away.db"}')
    table = SQLTable(vectors, [Column('id')], vector_search=VectorSearch('embedding', 3))
    with ByStatement(sqlite_vec.engine, away) as routed:
        assert ids(table.fetch_sync(request('id'), routed, **nearest(QUERY))) == [1, 3, 2]
    away.dispose()


def test_child_vectors_takes_its_options_by_name_alone():
    """PRD-D26: `columns` and `unique_key` are named, so that a field added later cannot take another's place in an
    app's call."""
    for further in (([Column('body')],), ((), 'id')):
        with pytest.raises(TypeError, match='positional'):
            ChildVectors(vectors, 'id', *further)  # pyright: ignore[reportCallIssue]


class Rows:
    """The canned rows of one statement, read as a SQLAlchemy result is."""

    def __init__(self, rows: Sequence[Any]) -> None:
        self.rows = rows

    def __iter__(self) -> Iterator[Any]:
        return iter(self.rows)

    def all(self) -> Sequence[Any]:
        return self.rows

    def one(self) -> Any:
        return self.rows[0]

    def scalar_one(self) -> Any:
        return self.rows[0][0]

    def scalars(self) -> 'Rows':
        return Rows([each[0] for each in self.rows])


class Canned:
    """A source that keeps each statement as `dialect` would send it and answers it as a table of 5 rows, whose rows 1
    and 2 every draw keeps."""

    def __init__(self, dialect: Dialect) -> None:
        self.dialect = dialect
        self.statements: list[str] = []

    def execute(self, statement: Any, values: Any = None, **_: Any) -> Rows:
        sql = str(
            statement.params(values or {}).compile(dialect=self.dialect, compile_kwargs={'render_postcompile': True})
        )
        self.statements.append(sql)
        if 'dtb_rank' in sql and 'VECTOR_DISTANCE' in sql:  # the nearest child's columns
            return Rows([(1, 0.1, 'x'), (2, 0.2, 'y')])
        if 'dtb_ranked_key' in sql:  # the page: its declared columns and the key
            return Rows([(1, 'a', 'red', 1), (2, 'b', 'red', 2)])
        if 'row_count' in sql:  # a pane's values
            return Rows([('red', 5, 2)])
        if sql.count('count(') > 1:  # a pane's empty entry
            return Rows([(0, 0)])
        return Rows([(5,)]) if 'count(' in sql else Rows([(1, 0.1), (2, 0.2)])


def unknown_database() -> Dialect:
    dialect = sqlite.dialect()
    dialect.name = 'z_database'
    return dialect


def sql_server_2025() -> Dialect:
    dialect = mssql.dialect()
    dialect.server_version_info = (17, 0, 1000, 7)  # as a connection reads it
    return dialect


#: A table of a label and a team, and a child table of vectors and texts, neither created
parents = Table(
    'dtb_test_vec_items',
    MetaData(),
    SQLColumn('id', Integer, primary_key=True),
    SQLColumn('label', String(20)),
    SQLColumn('team', String(10)),
)
chunks = Table(
    'dtb_test_vec_chunks',
    MetaData(),
    SQLColumn('id', Integer, primary_key=True),
    SQLColumn('parent_id', Integer),
    SQLColumn('body', String(40)),
    SQLColumn('embedding', LargeBinary),
)


@pytest.mark.parametrize(
    ('dialect', 'asked', 'unsuited'),
    [
        pytest.param(sql_server_2025, nearest([1, 0, 0]), ' IN (:', id='SQL Server, a query vector'),
        pytest.param(sql_server_2025, {'query_text': 'kiwi'}, 'ANY (', id='SQL Server, a query text'),
        pytest.param(mysql.dialect, {'query_text': 'kiwi'}, 'ANY (', id='MySQL, a query text'),
        pytest.param(unknown_database, {'query_text': 'kiwi'}, 'ANY (', id='a database the library does not know'),
    ],
)
def test_every_statement_that_takes_a_draws_keys_takes_them_in_a_form_the_database_suits(
    dialect: Any, asked: dict[str, Any], unsuited: str
):
    """PRD-F49, PRD-F50, PRD-R8, #602: the page, the row fields and a pane's counts each find a draw's rows by its keys.
    On SQL Server no statement of a query vector lists them one by one, so its text is the same for any number of keys;
    MySQL and a database the library does not know, which have no arrays, are sent no `ANY` of one; and no statement
    says where NULL goes, for which SQL Server and MySQL have no words. Catches a statement compiled again for each
    number of rows a draw keeps, and one the database cannot run."""
    declared: dict[str, Any] = {
        'vector_search': VectorSearch('embedding', 3, top_k=5),
        'child_vectors': ChildVectors(chunks, 'parent_id', columns=[Column('chunk', field='body')]),
    }
    if 'query_text' in asked:
        declared = {'full_text_search': FullTextSearch(lambda text: (parents.c.label.contains(text), parents.c.id))}
    table = SQLTable(parents, [Column('id'), Column('label'), Column('team', options=True)], **declared)
    source: Any = Canned(dialect())
    response = table.fetch_sync(request('id', 'label', 'team', **CASCADE), source, **asked)
    assert (response.error, ids(response), response.recordsFiltered) == (None, [1, 2], 2)
    assert not [statement for statement in source.statements if unsuited in statement or 'NULLS' in statement]
