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
from sqlalchemy import func
from sqlalchemy import select
from sqlalchemy.dialects import mssql
from sqlalchemy.dialects import mysql
from sqlalchemy.dialects import oracle
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects import sqlite
from sqlalchemy.dialects.oracle import oracledb
from sqlalchemy.engine import Dialect

from datatables_backend import Column
from datatables_backend import FullTextSearch
from datatables_backend import VectorSearch
from datatables_backend.sqlalchemy import ChildText
from datatables_backend.sqlalchemy import ChildVectors
from datatables_backend.sqlalchemy import SQLTable

from .conftest import VecEngines
from .conftest import nearest
from .conftest import request
from .reference_evaluator import pgvector_distance
from .test_sql import CASCADE
from .test_sql import ByStatement
from .test_sql import ids
from .test_sql import mariadb_dialect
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

    def one_or_none(self) -> Any:
        return self.rows[0] if self.rows else None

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
        if 'dtb_rank' in sql and '_DISTANCE' in sql:  # the nearest child's columns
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


def mysql_url_to_mariadb() -> Dialect:
    dialect = mysql.dialect()
    dialect.is_mariadb = True  # as a connection to a MariaDB server reads it
    dialect.server_version_info = (11, 8, 2)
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
        pytest.param(sql_server_2025, {'query_text': 'kiwi'}, 'OPENJSON', id='SQL Server, a query text, no OPENJSON'),
        pytest.param(mariadb_dialect, nearest([1, 0, 0]), 'ANY (', id='MariaDB, a query vector'),
        pytest.param(mysql_url_to_mariadb, nearest([1, 0, 0]), 'ANY (', id='MariaDB under a mysql URL'),
    ],
)
def test_every_statement_that_takes_a_draws_keys_takes_them_in_a_form_the_database_suits(
    dialect: Any, asked: dict[str, Any], unsuited: str
):
    """PRD-F49, PRD-F50, PRD-R8, #602: the page, the row fields and a pane's counts each find a draw's rows by its keys.
    On SQL Server no statement of a query vector lists them one by one, so its text is the same for any number of keys,
    and a query text alone needs no `OPENJSON`, which a database below compatibility level 130 lacks; MariaDB is searched
    by meaning under either name SQLAlchemy gives it;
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


@pytest.mark.parametrize(
    'dialect', [sql_server_2025, mysql.dialect, mariadb_dialect], ids=['SQL Server', 'MySQL', 'MariaDB']
)
def test_an_order_on_a_column_that_holds_null_does_not_say_where_null_goes(dialect: Any):
    """PRD-O10: SQL Server, MySQL and MariaDB order NULL lowest themselves and have no words for its place. Catches
    one of them sent `NULLS FIRST` or `NULLS LAST`, which fails every such request there."""
    table = SQLTable(
        parents,
        [Column('id'), Column('label'), Column('team')],
        full_text_search=FullTextSearch(lambda text: (parents.c.label.contains(text), parents.c.id)),
    )
    source: Any = Canned(dialect())
    ordered = request('id', 'label', 'team', order=[{'column': 1, 'dir': 'desc'}])
    assert table.fetch_sync(ordered, source, query_text='kiwi').error is None
    assert [statement for statement in source.statements if 'ORDER BY' in statement]
    assert not [statement for statement in source.statements if 'NULLS' in statement]


@pytest.mark.parametrize(
    ('dialect', 'clause'),
    [(mariadb_dialect, 'LIMIT'), (sql_server_2025, 'TOP'), (oracle.dialect, 'FETCH')],
    ids=['MariaDB', 'SQL Server', 'Oracle'],
)
def test_a_child_tables_scores_are_grouped_without_a_limit_of_their_own(dialect: Any, clause: str):
    """PRD-F50, #643: SQLite alone needs a `LIMIT -1` to keep the scores from being folded into the grouping. Catches it
    written for a database that refuses a negative limit, or takes no row under one."""
    table = SQLTable(
        parents,
        [Column('id'), Column('label'), Column('team')],
        child_text=ChildText(chunks, 'parent_id'),
        full_text_search=FullTextSearch(lambda text: (chunks.c.body == text, chunks.c.id)),
    )
    source: Any = Canned(dialect())
    assert table.fetch_sync(request('id', 'label', 'team'), source, query_text='kiwi').error is None
    [grouped] = [statement for statement in source.statements if 'max(' in statement]
    assert grouped.count(clause) == 1


@pytest.mark.parametrize(
    ('max_exact_rows', 'fetched'),
    [(None, 'FETCH EXACT FIRST'), (3, 'FETCH APPROX FIRST')],
    ids=['exact', 'from-the-index'],
)
def test_oracle_is_asked_for_exact_rows_unless_the_table_sets_a_bound_its_index_serves(
    max_exact_rows: int | None, fetched: str
):
    """PRD-C21, #691: Oracle serves a plain `FETCH FIRST` ordered by a distance from a vector index, approximate, so the
    exact draw says `EXACT`; above a `max_exact_rows` the table sets the index answers. Catches near rows left out
    unasked, and an index never read."""
    declaration = VectorSearch('embedding', 3, top_k=2, max_exact_rows=max_exact_rows)
    table = SQLTable(chunks, [Column('id'), Column('parent_id'), Column('body')], vector_search=declaration)
    source: Any = Canned(oracle.oracledb.dialect())  # its driver binds a vector
    assert table.fetch_sync(request('id', 'parent_id', 'body'), source, **nearest([1, 0, 0])).error is None
    assert [statement for statement in source.statements if fetched in statement]


class Catalogue:
    """A PostgreSQL source that answers the declaration check's reads of the catalogue: pgvector 0.8.1, a `vector(3)`
    column of a table, and two indexes under other operator classes than the cosine distance's."""

    dialect = postgresql.dialect()
    sql = ''

    def execute(self, statement: Any, *_: Any, **__: Any) -> 'Catalogue':
        self.sql = str(statement.compile(dialect=self.dialect))
        return self

    def one_or_none(self) -> tuple[Any, ...]:
        return ('0.8.1', 'public') if 'pg_extension' in self.sql else ('vector(3)', 'vector', 3, 'r')

    def one(self) -> tuple[Any, ...]:
        return ('relaxed_order', 'relaxed_order', 'app', 'app', True)

    def scalar_one(self) -> str:
        return 'public'

    def all(self) -> list[tuple[Any, ...]]:
        return [('hnsw', f'vector_{name}_ops', 'vector(3)', 3, True, True) for name in ('l2', 'ip')]


def test_the_checks_warning_names_each_index_and_its_record_the_vector_column(caplog: pytest.LogCaptureFixture):
    """PRD-D25: the WARNING of a column whose indexes serve no draw names each one's operator class, and its record the
    column, by which an app tells its tables apart. Catches a class named that does not exist, and the field lost."""
    table = SQLTable(chunks, [Column('id')], vector_search=VectorSearch('embedding', 3))
    source: Any = Catalogue()
    assert table.check_vector_search_sync(source) is False
    [record] = [each for each in caplog.records if str(each.msg).startswith('datatables_vector_search_check')]
    assert 'under vector_ip_ops over vector(3), vector_l2_ops over vector(3),' in record.getMessage()
    assert vars(record)['vector_field'] == 'embedding'


#: A table of items, and one of their vectors beside it
items = Table(
    'dtb_test_vec_items', MetaData(), SQLColumn('id', Integer, primary_key=True), SQLColumn('team', String(10))
)
item_vectors = Table(
    'dtb_test_vec_keys',
    MetaData(),
    SQLColumn('item', Integer, primary_key=True),
    SQLColumn('embedding', LargeBinary),
)


class AboveTheBound(Canned):
    """``Canned`` where every count is more than an exact draw takes, so that the index serves the draw."""

    def execute(self, statement: Any, values: Any = None, **_: Any) -> Rows:
        answer = super().execute(statement, values)
        if 'current_setting' in self.statements[-1]:  # read after a short draw: an iterative scan is on
            return Rows([('strict_order', 'relaxed_order', 'app', 'app', True)])
        if 'pg_index' in self.statements[-1]:  # the indexes a probe needs, read where a table can be probed: none
            return Rows([])
        if self.statements[-1].startswith('SELECT count('):
            return Rows([(10**6,)])
        return Rows([]) if 'dtb_ranked_key' in self.statements[-1] else answer


def joined_to_its_vectors(key: Any, vector: Any) -> Any:
    both = items.join(item_vectors, item_vectors.c.item == items.c.id)
    return select(key.label('id'), items.c.team, vector.label('embedding')).select_from(both).subquery('s')


@pytest.mark.parametrize(
    ('key', 'vector', 'probed'),
    [
        pytest.param(items.c.id, items.c.id, True, id='both of one table'),
        pytest.param(items.c.id, item_vectors.c.embedding, False, id='of two tables'),
        pytest.param(items.c.id, func.coalesce(item_vectors.c.embedding, None), False, id='a computed vector'),
        pytest.param(items.c.id + 0, func.coalesce(item_vectors.c.embedding, None), False, id='both computed'),
    ],
)
def test_the_nearest_rows_are_probed_only_where_one_table_holds_the_key_and_the_vector(
    key: Any, vector: Any, probed: bool
):
    """PRD-C21: under a filter, a probe of the stored table's nearest rows stands in only where the source's key and
    vector are columns of one table, as a row's key and its vector must be of one row. Catches a table asked for a
    column of another, and a request over a computed column that fails."""
    table = SQLTable(
        joined_to_its_vectors(key, vector),
        [Column('id'), Column('team')],
        unique_key='id',
        vector_search=VectorSearch('embedding', 3, top_k=2),
    )
    source: Any = AboveTheBound(postgresql.dialect())
    params = request('id', 'team', column_search={'team': {'value': 'a'}})
    assert table.fetch_sync(params, source, **nearest([1, 0, 0])).error is None
    assert bool([statement for statement in source.statements if 'pg_index' in statement]) is probed


@pytest.mark.parametrize(('distance', 'operator'), [('cosine', '<=>'), ('l2', '<->'), ('inner_product', '<#>')])
def test_postgresql_is_sent_pgvectors_operator_of_the_declared_distance(distance: Any, operator: str):
    """PRD-D25: each distance by pgvector's own operator. Catches a distance the statement cannot be built for, and an
    operator the server does not have."""
    declaration = VectorSearch('embedding', 3, distance=distance)
    table = SQLTable(chunks, [Column('id')], vector_search=declaration)
    source: Any = AboveTheBound(postgresql.dialect())
    assert table.fetch_sync(request('id'), source, **nearest([1, 0, 0])).error is None
    assert [statement for statement in source.statements if f' {operator} CAST(' in statement]


#: A table with a vector column of its own, not created
embedded = Table(
    'dtb_test_vec_embedded',
    MetaData(),
    SQLColumn('id', Integer, primary_key=True),
    SQLColumn('label', String(20)),
    SQLColumn('team', String(10)),
    SQLColumn('embedding', LargeBinary),
)


@pytest.mark.parametrize(
    ('options', 'of_children', 'draws'),
    [
        pytest.param({'max_exact_rows': 3}, False, ['approximate'], id='above the bound the index answers alone'),
        pytest.param({'max_exact_rows': 3, 'top_k': 3}, False, ['approximate', 'exact'], id='the index finds too few'),
        pytest.param({'max_exact_rows': 5}, False, ['exact'], id='at the bound'),
        pytest.param({'max_exact_rows': 6}, False, ['exact'], id='below the bound'),
        pytest.param({}, False, ['exact'], id='no bound set'),
        pytest.param({'max_exact_rows': 3}, True, ['exact'], id='child vectors'),
    ],
)
def test_on_oracle_a_set_max_exact_rows_draws_from_the_index_for_the_tables_own_vector_column_alone(
    options: dict[str, Any], of_children: bool, draws: list[str]
):
    """PRD-C21, PRD-D26 on Oracle (#691): where more rows than a set `max_exact_rows` have a vector, one `FETCH APPROX`
    draw answers if it finds `top_k` rows, else the exact draw follows; at or below the bound, with the bound unset,
    and under child vectors, the exact draw is the only one. Catches an index never asked, one asked unbidden, and an exact draw sent beside a
    full answer of the index, or rows without a vector counted against the bound."""
    declared: dict[str, Any] = {'vector_search': VectorSearch('embedding', 3, **{'top_k': 2, **options})}
    if of_children:
        declared['child_vectors'] = ChildVectors(chunks, 'parent_id')
    table = SQLTable(parents if of_children else embedded, [Column('id'), Column('label'), Column('team')], **declared)
    source: Any = Canned(oracledb.dialect())
    response = table.fetch_sync(request('id', 'label', 'team'), source, **nearest([1, 0, 0]))
    assert (response.error, ids(response)) == (None, [1, 2])
    assert oracle_draws(source) == draws, source.statements
    bounded = [each for each in source.statements if 'count(' in each and 'FETCH FIRST 4 ROWS' in each]
    assert all('embedding IS NOT NULL' in each for each in bounded), bounded  # only rows with a vector are counted


def oracle_draws(source: Canned) -> list[str]:
    drawn = [each for each in source.statements if 'VECTOR_DISTANCE' in each and 'count(' not in each]
    return ['approximate' if 'FETCH APPROX' in each else 'exact' for each in drawn]


class Catalogued(Canned):
    """``Canned`` whose catalogue shows a unique key and an HNSW index, or neither."""

    def __init__(self, dialect: Dialect, shown: int) -> None:
        super().__init__(dialect)
        self.shown = shown

    def execute(self, statement: Any, values: Any = None, **options: Any) -> Rows:
        if 'all_ind' not in str(statement).lower():
            return super().execute(statement, values, **options)
        return Rows([(self.shown, self.shown)])


@pytest.mark.parametrize(
    ('shown', 'draws'), [(1, ['approximate']), (0, ['exact'])], ids=['with an index', 'without an index']
)
@pytest.mark.parametrize('by_source', [False, True], ids=["the request's filter", "the source's own filter"])
def test_on_oracle_a_filtered_draw_takes_the_index_only_where_the_catalogue_shows_one_to_probe(
    by_source: bool, shown: int, draws: list[str]
):
    """PRD-C21 on Oracle (#691): under a filter, of the request or inside the source, the index is probed only where the
    catalogue shows a unique key and an HNSW index, else the exact draw answers. Catches a probe that measures every
    row for want of an index, an index there is never read, and a filtered source drawn from as if it were whole."""
    table = SQLTable(
        select(embedded).where(embedded.c.team == 'a').subquery('s') if by_source else embedded,
        [Column('id'), Column('label'), Column('team')],
        unique_key='id',
        vector_search=VectorSearch('embedding', 3, top_k=2, max_exact_rows=3),
    )
    source: Any = Catalogued(oracledb.dialect(), shown)
    filters = {} if by_source else {'column_search': {'team': {'value': 'a'}}}
    params = request('id', 'label', 'team', **filters)
    assert table.fetch_sync(params, source, **nearest([1, 0, 0])).error is None
    assert oracle_draws(source) == draws, source.statements


class Crowded(Catalogued):
    """``Catalogued`` over 500 rows, more than any bound the test below sets."""

    def execute(self, statement: Any, values: Any = None, **options: Any) -> Rows:
        answer = super().execute(statement, values, **options)
        return Rows([(500,)]) if answer.rows == [(5,)] else answer


@pytest.mark.parametrize(
    ('source', 'top_k'),
    [
        pytest.param(
            select(
                embedded.c.id,
                embedded.c.label,
                embedded.c.team,
                func.coalesce(embedded.c.embedding, None).label('embedding'),
            ).subquery('s'),
            2,
            id='a computed vector column',
        ),
        pytest.param(embedded, 101, id='more rows than a probe is asked for'),
    ],
)
def test_on_oracle_a_filtered_draw_that_no_probe_serves_measures_every_row(source: Any, top_k: int):
    """PRD-C21 on Oracle (#691): above a set `max_exact_rows`, a filtered request whose source holds no stored rows to
    probe (its vector is computed), or whose `top_k` is above 100, is answered by the exact draw although the catalogue shows an index. Catches
    the request failing for want of a probe, and a probe taken for more rows than it can be relied on to find."""
    table = SQLTable(
        source,
        [Column('id'), Column('label'), Column('team')],
        unique_key='id',
        vector_search=VectorSearch('embedding', 3, top_k=top_k, max_exact_rows=top_k),
    )
    canned: Any = Crowded(oracledb.dialect(), 1)
    params = request('id', 'label', 'team', column_search={'team': {'value': 'a'}})
    assert table.fetch_sync(params, canned, **nearest([1, 0, 0])).error is None
    assert oracle_draws(canned) == ['exact'], canned.statements


class Unindexed(Canned):
    """``Canned`` whose catalogue shows a column of 3 FLOAT32 values in a table without a vector index."""

    def execute(self, statement: Any, values: Any = None, **options: Any) -> Rows:
        rows = super().execute(statement, values, **options)
        asked = self.statements[-1].lower()
        if 'all_tab_columns' not in asked:
            return rows
        return Rows([(0, 1)] if 'case when' in asked else [('VECTOR', 'VECTOR(3,FLOAT32,DENSE)')])


@pytest.mark.parametrize(('of_children', 'indexed_draw'), [(False, True), (True, False)], ids=['its own', "a child's"])
def test_on_oracle_the_check_asks_for_an_index_only_where_a_draw_would_take_one(
    caplog: pytest.LogCaptureFixture, of_children: bool, indexed_draw: bool
):
    """PRD-D25, PRD-D26 on Oracle (#691): with `max_exact_rows` set, the check of a column without an HNSW index warns
    and returns False for the table's own vector column, and passes under child vectors, whose draw takes no index.
    Catches an app not told that every request reads the whole table, and one sent to build an index no request takes."""
    declared: dict[str, Any] = {'vector_search': VectorSearch('embedding', 3, max_exact_rows=100)}
    if of_children:
        declared['child_vectors'] = ChildVectors(chunks, 'parent_id')
    table = SQLTable(parents if of_children else embedded, [Column('id')], **declared)
    source: Any = Unindexed(oracledb.dialect())
    assert table.check_vector_search_sync(source) is not indexed_draw
    assert ('HNSW' in caplog.text) is indexed_draw, caplog.text


class Full(Canned):
    """``Canned`` over 500 rows with a vector, whose index draw finds 300 of them."""

    def execute(self, statement: Any, values: Any = None, **options: Any) -> Rows:
        rows = super().execute(statement, values, **options)
        asked = self.statements[-1]
        if rows.rows == [(5,)]:
            return Rows([(500,)])
        return Rows([(key, 0.1) for key in range(1, 301)]) if 'FETCH APPROX' in asked else rows


def test_on_oracle_an_index_draw_that_finds_all_of_a_large_top_k_answers_alone():
    """PRD-C21 on Oracle (#691): an index draw that finds `top_k` rows answers, however large `top_k` is. Catches the
    count of the rows found compared with `top_k` by identity, so that every row is measured after all."""
    columns = [Column('id'), Column('label'), Column('team')]
    declared = VectorSearch('embedding', 3, top_k=300, max_exact_rows=300)
    source: Any = Full(oracledb.dialect())
    table = SQLTable(embedded, columns, vector_search=declared)
    assert table.fetch_sync(request('id', 'label', 'team'), source, **nearest([1, 0, 0])).error is None
    assert oracle_draws(source) == ['approximate'], source.statements
