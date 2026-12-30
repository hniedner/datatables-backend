"""What one request reads, it reads under one set of limits and from one database, and each row is the row of its own
key: every query a request sends, on each kind of backend, and the sources and keys that would tell a row by another's
(PRD-F31, PRD-D11, PRD-F49, PRD-J1). Offline: SQLite, DuckDB in memory, and recorders for the search engines and
MongoDB. It owns the view ``dtb_test_every_runs`` on Django's in-memory SQLite database, dropped after its test."""

from collections.abc import Iterator
from collections.abc import Mapping
from itertools import cycle
import json
import struct
from typing import Any

import pytest
from sqlalchemy import Column as SQLColumn
from sqlalchemy import ForeignKey
from sqlalchemy import Integer
from sqlalchemy import LargeBinary
from sqlalchemy import MetaData
from sqlalchemy import Numeric
from sqlalchemy import String
from sqlalchemy import Table
from sqlalchemy import create_engine
from sqlalchemy import func
from sqlalchemy import literal
from sqlalchemy import select

from datatables_backend import Column
from datatables_backend import FullTextSearch
from datatables_backend import SchemaError
from datatables_backend import VectorSearch
from datatables_backend.mongodb import MongoTable
from datatables_backend.opensearch import IndexColumn
from datatables_backend.opensearch import NestedVectors
from datatables_backend.opensearch import SearchTable
from datatables_backend.sqlalchemy import ChildText
from datatables_backend.sqlalchemy import ChildVectors
from datatables_backend.sqlalchemy import SQLTable

from .conftest import IN_MEMORY
from .conftest import VecEngines
from .conftest import request
from .test_django import app
from .test_django import django_table
from .test_django import recreate_tables
from .test_mongodb import Database as MongoDatabase

#: What the limits compare with, by which a query that has lost one is told
FIXED, SCOPED = 'the-tenant', 'the-reader'
CASCADE: dict[str, Any] = {'searchPanes_options': {'cascade': True, 'viewCount': True, 'viewTotal': True}}
#: The requests, together every part of an answer: the page, both counts, the lists, the panes' counts under a
#: selection, the last pane's own
ASKED: dict[str, dict[str, Any]] = {
    'a page': {},
    'a search': {'search': {'value': 'gene'}, **CASCADE},
    'a pane': {'searchPanes': {'kind': ['x']}, 'searchPanesLast': 'kind', **CASCADE},
    'an order': {'order': [{'column': 1, 'dir': 'desc'}], 'search': {'value': 'gene'}},
    'all rows': {'length': -1},
}

papers = Table(
    'papers', MetaData(), SQLColumn('id', String, primary_key=True), SQLColumn('kind', String),
    SQLColumn('tenant', String), SQLColumn('reader', String),
)  # fmt: skip
chunks = Table(
    'chunks', papers.metadata, SQLColumn('id', Integer, primary_key=True),
    SQLColumn('doc', String(collation='NOCASE'), ForeignKey(papers.c.id)), SQLColumn('body', String),
    SQLColumn('vec', LargeBinary),
)  # fmt: skip


def told(sent: Any) -> set[str]:
    """Which of the two limits ``sent`` holds."""
    return {each for each in (FIXED, SCOPED) if each in str(sent)}


def by_meaning(**options: Any) -> SQLTable:
    """``papers`` with every read that a query vector and a query text add."""
    return SQLTable(
        papers, [Column('id'), Column('kind', options=True)], base_filter=papers.c.tenant == FIXED,
        child_vectors=ChildVectors(chunks, 'doc', columns=[Column('body')]), child_text=ChildText(chunks, 'doc'),
        vector_search=VectorSearch('vec', 2, distance_column='distance'),
        full_text_search=FullTextSearch(lambda words: (chunks.c.body == words, chunks.c.id)), **options,
    )  # fmt: skip


QUERIES: dict[str, dict[str, Any]] = {
    'no query': {},
    'a vector': {'query_vector': [1, 0]},
    'a text': {'query_text': 'gene'},
    'both': {'query_vector': [1, 0], 'query_text': 'gene'},
    'a ranked list': {'ranked': ['a', 'A']},
}


@pytest.mark.parametrize('query', QUERIES)
@pytest.mark.parametrize('asked', ASKED)
def test_every_statement_of_a_request_holds_both_limits(sqlite_vec: VecEngines, asked: str, query: str):
    """PRD-F31: the page is read after the draw, and the fields of its rows after the page, by when a row may have left
    the limits. Catches a follow-up read by the keys alone."""
    papers.metadata.create_all(sqlite_vec.engine)
    rows = [{'id': each, 'kind': 'x', 'tenant': FIXED, 'reader': SCOPED} for each in ('a', 'b')]
    held = [{'id': n, 'doc': doc, 'body': 'gene', 'vec': struct.pack('ff', 1, n)} for n, doc in enumerate('ab')]
    with sqlite_vec.engine.begin() as connection:
        connection.execute(papers.insert(), rows)
        connection.execute(chunks.insert(), held)
        sqlite_vec.sent.clear()
        table = by_meaning()
        asking = request('id', 'kind', max_length=100, **ASKED[asked])
        table.fetch_sync(asking, connection, scope=papers.c.reader == SCOPED, **QUERIES[query])
    reads = [(sql, given) for sql, given, _ in sqlite_vec.sent if 'papers' in sql or 'chunks' in sql]
    assert reads
    assert [sql for sql, given in reads if told(given) != {FIXED, SCOPED}] == []


_COUNTED = {
    'doc_count': 1,
    'value': 1,
    'buckets': [],
    'sum_other_doc_count': 0,
    'doc_count_error_upper_bound': 0,
}


def _answered(asked: Mapping[str, Any]) -> dict[str, Any]:
    """An answer to each aggregation of ``asked``, at every depth."""
    return {name: {**_COUNTED, **_answered(each.get('aggs', {}))} for name, each in asked.items()}


class Reports:
    """A cluster of one document with one chunk, which leaves the limits once its page is read: from then on it is found
    only by a query that has lost one."""

    __module__ = 'opensearchpy.stand_in'

    def __init__(self) -> None:
        self.sent: list[Mapping[str, Any]] = []

    def count(self, *, index: str, body: Mapping[str, Any]) -> Mapping[str, Any]:
        self.sent.append(body)
        return {'_shards': {'total': 1, 'successful': 1, 'failed': 0}, 'count': 1}

    def search(self, *, index: str, body: Mapping[str, Any]) -> Mapping[str, Any]:
        left = any(each.get('_source') for each in self.sent) and told(body) == {FIXED, SCOPED}
        self.sent.append(body)
        chunk = {'_source': {'text': 'withdrawn'}}
        hit = {'_index': index, '_id': 'R', '_score': 1.0, '_source': {'id': 'R', 'kind': 'x'}, 'sort': [1]}
        hit['inner_hits'] = {'chunks': {'hits': {'hits': [chunk], 'total': {'value': 1, 'relation': 'eq'}}}}
        found = {'total': {'value': 1, 'relation': 'eq'}, 'max_score': 1.0, 'hits': [] if left else [hit]}
        shards = {'total': 1, 'successful': 1, 'failed': 0}
        return {'_shards': shards, 'timed_out': False, 'hits': found, 'aggregations': _answered(body.get('aggs', {}))}


@pytest.mark.parametrize('query', ['no query', 'a vector', 'a text', 'both'])
@pytest.mark.parametrize('asked', ASKED)
def test_every_search_of_a_request_holds_both_limits(asked: str, query: str):
    """PRD-F31: as on SQL. Catches the nested columns of a document read by its id alone: one that was withdrawn since,
    and stored anew under its id, showed its new text on the row."""
    columns = [IndexColumn('id', text='keyword'), IndexColumn('kind', text='keyword', options=True)]
    table = SearchTable(
        'reports', columns, unique_key='id', base_filter={'term': {'tenant': FIXED}},
        vector_search=VectorSearch('chunks.vec', 2, top_k=5, distance_column='distance'),
        nested_vectors=NestedVectors('chunks', columns=[Column('snippet', field='chunks.text')]),
        full_text_search=FullTextSearch(lambda words: {'match': {'body': words}}),
    )  # fmt: skip
    cluster: Any = Reports()
    asking = request('id', 'kind', max_length=100, **ASKED[asked])
    rows = table.fetch_sync(asking, cluster, scope={'term': {'reader': SCOPED}}, **QUERIES[query]).data
    assert cluster.sent
    assert [json.dumps(body) for body in cluster.sent if told(body) != {FIXED, SCOPED}] == []
    assert [row.get('snippet') for row in rows] == [None] * len(rows)


@pytest.mark.parametrize('asked', ASKED)
def test_every_query_of_a_request_to_mongodb_holds_both_limits(asked: str):
    """PRD-F31: the page, the counts, the lists and the panes' counts are queries of their own. Catches one without the
    limits."""
    db: Any = MongoDatabase([{'_id': 1, 'id': 'R', 'kind': 'x'}], counter=lambda _query: 1, groups=lambda _pipeline: [])
    columns = [Column('id'), Column('kind', options=True)]
    table = MongoTable('papers', columns, unique_key='id', base_filter={'tenant': FIXED})
    asking = request('id', 'kind', max_length=100, **ASKED[asked])
    table.fetch_sync(asking, db, scope={'reader': SCOPED})
    assert db.calls
    assert [call for call in db.calls if told(call) != {FIXED, SCOPED}] == []


@pytest.mark.parametrize('query', ['a text', 'a vector'])
def test_a_child_row_belongs_to_the_row_of_its_own_key(sqlite_vec: VecEngines, query: str):
    """PRD-D26, PRD-F50: two keys that differ in case alone, and a reference to them that ignores case. Catches the
    comparison by the reference's collation, which gives the text of one paper to the other."""
    papers.metadata.create_all(sqlite_vec.engine)
    with sqlite_vec.engine.begin() as connection:
        connection.execute(papers.insert(), [{'id': each, 'tenant': FIXED} for each in ('A', 'a')])
        connection.execute(chunks.insert(), {'doc': 'a', 'body': 'gene', 'vec': struct.pack('ff', 1, 0)})
        rows = by_meaning().fetch_sync(request('id'), connection, **QUERIES[query]).data
    assert [row['id'] for row in rows] == ['a']


people = Table(
    'people', MetaData(), SQLColumn('id', Integer, primary_key=True), SQLColumn('team', String),
    SQLColumn('name', String),
)  # fmt: skip


def _pairs(*selected: str) -> Any:
    """Each two people of one team: the columns of the first, and with ``other_`` before them of the second."""
    other = people.alias('other')
    named = {**{each.name: each for each in people.c}, **{f'other_{each.name}': each for each in other.c}}
    joined = people.join(other, people.c.team == other.c.team)
    return select(*(named[each].label(each) for each in selected)).select_from(joined).subquery('pairs')


def test_a_table_joined_with_itself_needs_the_key_of_each_side():
    """PRD-D11: an alias on the path of the rows counts as a table of its own. Catches the key of one side taken for that
    of both: a search for one row then shows each that has its key."""
    for selected in (('other_id', 'name'), ('id', 'other_name')):
        with pytest.raises(SchemaError, match='unique_key'):
            SQLTable(_pairs(*selected), [Column(each) for each in selected])
    whole = ('id', 'other_id', 'name')
    with create_engine('sqlite://').begin() as connection:
        people.create(connection)
        connection.execute(
            people.insert(), [{'id': 1, 'team': 'A', 'name': 'Ann'}, {'id': 2, 'team': 'A', 'name': 'Bob'}]
        )
        pairs = _pairs(*whole)
        by_name: Any = FullTextSearch(lambda words: (pairs.c.name == words, literal(1)))
        both = SQLTable(pairs, [Column(each) for each in whole])
        assert both.fetch_sync(request(*whole), connection).recordsTotal == 4
        declared = SQLTable(pairs, [Column(each) for each in whole], unique_key='other_id', full_text_search=by_name)
        assert declared.fetch_sync(request(*whole), connection).recordsTotal == 4
        alone = people.alias('alone')
        of_one = select(alone.c.id, alone.c.name).where(alone.c.id.in_(select(people.c.id))).subquery()
        assert SQLTable(of_one, [Column('id')]).fetch_sync(request('id'), connection).recordsTotal == 2


@pytest.mark.parametrize('asked', [{'query_text': 'target'}, {'ranked': [9007199254740993]}])
@pytest.mark.parametrize(
    ('url', 'digits', 'native', 'refused'),
    [
        ('duckdb:///:memory:', 20, False, True),
        ('duckdb:///:memory:', 16, False, True),
        ('duckdb:///:memory:', None, False, True),
        ('duckdb:///:memory:', 15, False, False),
        ('duckdb:///:memory:', 20, True, False),
        ('sqlite://', 20, False, False),
    ],
)
def test_a_decimal_key_too_long_for_a_float_is_refused_on_duckdb(
    url: str, digits: int | None, *, native: bool, refused: bool, asked: dict[str, Any]
):
    """PRD-F48, PRD-F50: duckdb-engine sends a decimal through a float, which holds 15 digits, so a longer key found the
    row of its neighbour. Catches that, and a key refused that a float holds, on an engine that keeps every digit, or on
    SQLite, where a key arrives whole."""
    if url.startswith('duckdb'):
        pytest.importorskip('duckdb_engine')
    docs = Table('docs', MetaData(), SQLColumn('id', Numeric(digits, 0), primary_key=True), SQLColumn('title', String))
    by_title = FullTextSearch(lambda words: (docs.c.title == words, func.length(docs.c.title)))
    table = SQLTable(docs, [Column('title')], full_text_search=by_title)
    engine = create_engine(url)
    if native:
        engine.dialect.supports_native_decimal = True
    high = 7 if digits == 15 else 9007199254740993
    if 'ranked' in asked:
        asked = {'ranked': [high]}
    with engine.begin() as connection:
        connection.exec_driver_sql('CREATE TABLE docs (id DECIMAL(20, 0) PRIMARY KEY, title VARCHAR)')
        connection.exec_driver_sql(f"INSERT INTO docs VALUES ({high - 1}, 'other'), ({high}, 'target')")  # noqa: S608
        if refused:
            with pytest.raises(TypeError, match='supports_native_decimal'):
                table.fetch_sync(request('title'), connection, **asked)
        else:
            assert table.fetch_sync(request('title'), connection, **asked).data == [{'title': 'target'}]


@pytest.fixture
def one_after_the_other(django_configured: None, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Django asks a router that names another database each time; the answers it gave."""
    from django.db import router

    given, aliases = [], cycle(IN_MEMORY)

    class Turns:
        def db_for_read(self, model: Any, **_hints: Any) -> str:
            given.append(next(aliases))
            return given[-1]

    monkeypatch.setattr(router, 'routers', [Turns()])
    return given


def test_a_django_table_reads_one_database_for_a_request(one_after_the_other: list[str]):
    """PRD-J1: a router may name another database each time it is asked, as one of several replicas. Catches a QuerySet
    written for one database, by its time zone and its quoting, and sent to another."""
    book = app().Book
    for alias in IN_MEMORY:
        recreate_tables(alias)
        book.objects.using(alias).create(title=alias)
    table = django_table(book, [Column('id'), Column('title', options=True)])
    for turn in range(2):
        one_after_the_other.clear()
        answer = table.fetch_sync(request('id', 'title', **CASCADE), book.objects.all())
        assert len(one_after_the_other) == 1, turn
        assert [row['title'] for row in answer.data] == one_after_the_other


@pytest.fixture
def runs(django_configured: None) -> Iterator[Any]:
    """An unmanaged model over a view that repeats its primary key: of the runs of one sample two are confirmed."""
    from django.db import connections
    from django.db import models

    fields = {
        'sample': models.IntegerField(primary_key=True),
        'run': models.CharField(max_length=9),
        'confirmed': models.BooleanField(),
    }
    meta = type('Meta', (), {'app_label': 'dtb_test_dj', 'managed': False, 'db_table': 'dtb_test_every_runs'})
    model: Any = type('EveryRun', (models.Model,), {'__module__': __name__, 'Meta': meta, **fields})
    alias = IN_MEMORY[0]
    each = " UNION ALL SELECT 7, 'B', 0 UNION ALL SELECT 7, 'C', 1"
    with connections[alias].cursor() as cursor:
        cursor.execute(f"CREATE VIEW dtb_test_every_runs AS SELECT 7 sample, 'A' run, 1 confirmed{each}")
        yield model.objects.using(alias).filter(confirmed=True)
        cursor.execute('DROP VIEW dtb_test_every_runs')


def test_a_view_that_repeats_its_primary_key_is_read_by_no_key(runs: Any):
    """PRD-J1: over such a view with a ``unique_key``. Catches a QuerySet that groups or holds SQL text read again by the
    primary key, which brings back the rows it leaves out, a query text that finds every row of a key, and a plain
    QuerySet refused."""
    from django.db import models

    table = django_table(runs.model, [Column('run')], unique_key='run')
    for right in (runs, runs.distinct()):
        assert [row['run'] for row in table.fetch_sync(request('run'), right).data] == ['A', 'C']
    assert table.fetch_sync(request('run'), runs, ranked=['C']).data == [{'run': 'C'}]
    for refused in (runs.annotate(n=models.Count('run')), runs.extra(where=['1 = 1'])):
        with pytest.raises(SchemaError, match='primary key'):
            table.fetch_sync(request('run'), refused)
    by_run = FullTextSearch(lambda words: (models.Q(run=words), models.Value(1)))
    with pytest.raises(SchemaError, match='primary key'):
        django_table(runs.model, [Column('run')], unique_key='run', full_text_search=by_run)


@pytest.mark.parametrize('unique_key', [None, 'title'])
def test_a_table_of_djangos_own_is_read_by_its_key(django_configured: None, unique_key: str | None):
    """PRD-J1: the primary key of a managed model names one row, whatever the ``unique_key``. Catches the refusal of a
    view that repeats its key brought to an ordinary model."""
    from django.db import models

    alias, book = IN_MEMORY[0], app().Book
    recreate_tables(alias)
    for title in ('one', 'two'):
        book.objects.using(alias).create(title=title)
    by_title = FullTextSearch(lambda words: (models.Q(title=words), models.Value(1)))
    table = django_table(book, [Column('id'), Column('title')], unique_key=unique_key, full_text_search=by_title)
    grouped = book.objects.using(alias).annotate(n=models.Count('tags')).filter(title='two')
    assert [row['title'] for row in table.fetch_sync(request('id', 'title'), grouped).data] == ['two']
    assert table.fetch_sync(request('id', 'title'), grouped, query_text='two').recordsFiltered == 1
