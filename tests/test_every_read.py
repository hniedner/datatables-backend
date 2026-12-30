"""What one request reads, it reads under one set of limits and from one database, and each row is the row of its own
key: every query a request sends, on each kind of backend, and the sources and keys that would tell a row by another's
(PRD-F31, PRD-D11, PRD-F49, PRD-J1). SQLite, DuckDB in memory, and recorders for the search engines and MongoDB; the
Django tests run on the leg's database, as tests/test_django.py, and own there the views ``dtb_test_every_runs``,
``dtb_test_every_codes`` and ``dtb_test_every_parts`` and the table ``dtb_test_every_own_codes``."""

from collections.abc import Iterator
from collections.abc import Mapping
from contextlib import contextmanager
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
from sqlalchemy import String
from sqlalchemy import Table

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
    from django.db import connection
    from django.db import models

    fields = {
        'sample': models.IntegerField(primary_key=True),
        'run': models.CharField(max_length=9),
        'confirmed': models.BooleanField(),
    }
    meta = type('Meta', (), {'app_label': 'dtb_test_dj', 'managed': False, 'db_table': 'dtb_test_every_runs'})
    model: Any = type('EveryRun', (models.Model,), {'__module__': __name__, 'Meta': meta, **fields})
    each = " UNION ALL SELECT 7, 'B', false UNION ALL SELECT 7, 'C', true"
    with connection.cursor() as cursor:
        cursor.execute('DROP VIEW IF EXISTS dtb_test_every_runs')
        cursor.execute(f"CREATE VIEW dtb_test_every_runs AS SELECT 7 AS sample, 'A' AS run, true AS confirmed{each}")
        yield model.objects.filter(confirmed=True)
        cursor.execute('DROP VIEW dtb_test_every_runs')


KEYS: dict[str, Any] = {
    'a column': {'unique_key': 'run'},
    'an annotation': {'unique_key': 'named', 'annotations': {'named': 'run'}},
    'two columns': {'unique_key': ('sample', 'run')},
}


@pytest.mark.parametrize('key', KEYS)
@pytest.mark.parametrize('grouped', [False, True])
def test_a_view_that_repeats_its_primary_key_is_read_by_the_declared_key(runs: Any, key: str, *, grouped: bool):
    """PRD-J1: over such a view with a ``unique_key``. Catches a QuerySet that groups, filters on a window function or
    holds SQL text read again by the primary key, which brings back the rows it leaves out."""
    from django.db import models
    from django.db.models import functions

    declared: dict[str, Any] = {'annotations': {}, **KEYS[key]}
    annotations: dict[str, Any] = {name: models.F(path) for name, path in declared['annotations'].items()}
    if grouped:
        annotations['counted'] = models.Count('confirmed')
    columns = [Column('sample'), Column('run'), *map(Column, annotations)]
    table = django_table(runs.model, columns, unique_key=declared['unique_key'], annotations=annotations)
    window = models.Window(functions.RowNumber(), order_by=models.F('run').asc())
    for right in (
        runs,
        runs.distinct(),
        runs.annotate(n=models.Count('run')).filter(n=1),
        runs.extra(where=['confirmed']),
        runs.annotate(place=window).filter(place__lte=2),
    ):
        answer = table.fetch_sync(request('run'), right)
        assert ([row['run'] for row in answer.data], answer.recordsTotal) == (['A', 'C'], 2), str(right.query)


def _coded(name: str, *, managed: bool, **managers: Any) -> Any:
    """A model over the view ``dtb_test_every_codes``, or a managed one over a table: a primary key, and a code."""
    from django.db import models

    table = 'dtb_test_every_own_codes' if managed else 'dtb_test_every_codes'
    meta = type('Meta', (), {'app_label': 'dtb_test_dj', 'managed': managed, 'db_table': table})
    fields = {'id': models.IntegerField(primary_key=True), 'code': models.CharField(max_length=9, null=True)}
    return type(name, (models.Model,), {'__module__': __name__, 'Meta': meta, **fields, **managers})


@contextmanager
def _codes(first: str, second: str, alias: str = 'default') -> Iterator[None]:
    from django.db import connections

    with connections[alias].cursor() as cursor:
        cursor.execute('DROP VIEW IF EXISTS dtb_test_every_codes')
        rows = f'SELECT 1 AS id, {first} AS code UNION ALL SELECT 2, {second}'
        cursor.execute(f'CREATE VIEW dtb_test_every_codes AS {rows}')
        yield
        cursor.execute('DROP VIEW dtb_test_every_codes')


@contextmanager
def _a_table_of_codes(cursor: Any) -> Iterator[None]:
    """The same as a table: PostgreSQL groups by the primary key alone, as Django asks it to, only where a table declares
    one."""
    cursor.execute('DROP TABLE IF EXISTS dtb_test_every_own_codes')
    cursor.execute('CREATE TABLE dtb_test_every_own_codes (id INTEGER PRIMARY KEY, code VARCHAR(9))')
    cursor.execute("INSERT INTO dtb_test_every_own_codes VALUES (1, 'A'), (2, NULL)")
    yield
    cursor.execute('DROP TABLE dtb_test_every_own_codes')


def _papers(name: str, *, managed: bool) -> tuple[Any, Any]:
    """The model of the codes, and one of its parts over the view ``dtb_test_every_parts``."""
    from django.db import models

    paper = _coded(name, managed=managed)
    meta = type('Meta', (), {'app_label': 'dtb_test_dj', 'managed': managed, 'db_table': 'dtb_test_every_parts'})
    fields = {'paper': models.ForeignKey(paper, models.DO_NOTHING, related_name='parts'), 'body': models.TextField()}
    return paper, type(f'{name}Part', (models.Model,), {'__module__': __name__, 'Meta': meta, **fields})


@contextmanager
def _parts() -> Iterator[None]:
    """One part, of the second code."""
    from django.db import connection

    with connection.cursor() as cursor:
        cursor.execute('DROP VIEW IF EXISTS dtb_test_every_parts')
        cursor.execute("CREATE VIEW dtb_test_every_parts AS SELECT 5 AS id, 2 AS paper_id, 'gene' AS body")
        yield
        cursor.execute('DROP VIEW dtb_test_every_parts')


def test_a_key_that_is_not_unique_leaves_the_primary_key_in_force(django_configured: None):
    """PRD-J1: an unmanaged model with a primary key that names one row, and a ``unique_key`` that by mistake does not.
    Catches a row that the QuerySet leaves out brought back by the value it shares."""
    from django.db import models

    model = _coded('EveryCode', managed=False)
    table = django_table(model, [Column('id'), Column('code')], unique_key='code')
    with _codes("'A'", "'A'"):
        right = model.objects.filter(id=1).annotate(n=models.Count('code'))
        assert [row['id'] for row in table.fetch_sync(request('id', 'code'), right).data] == [1]


def test_a_row_of_an_ordinary_model_needs_no_value_in_the_declared_key(django_configured: None):
    """PRD-J1: Django keeps the primary key of a managed model unique, so it alone chooses the rows. Catches a row
    without a value in the ``unique_key`` left out where the QuerySet groups."""
    from django.db import connection
    from django.db import models

    model = _coded('ManagedCode', managed=True)
    table = django_table(model, [Column('id'), Column('code')], unique_key='code')
    with connection.cursor() as cursor:
        with _a_table_of_codes(cursor):
            answer = table.fetch_sync(request('id', 'code'), model.objects.annotate(n=models.Count('id')))
        assert sorted(row['id'] for row in answer.data) == [1, 2]


COMPUTED: dict[str, Any] = {
    'an expression': lambda models: {'made': models.F('id') + 10},
    'an annotation of another': lambda models: {'one': models.F('code'), 'made': functions().Lower('one')},
    'another name of an annotation': lambda models: {'one': models.F('code'), 'made': models.F('one')},
    'an aggregate': lambda models: {'made': models.Max('id')},
}


def functions() -> Any:
    from django.db.models import functions

    return functions


@pytest.mark.parametrize('key', COMPUTED)
def test_a_computed_key_of_a_view_is_not_read_a_second_time(django_configured: None, key: str):
    """PRD-J1: a key that an annotation computes may have another value over the rows read again. Catches a guess there,
    and a refusal of a QuerySet that only filters, or of a managed model."""
    from django.db import connection
    from django.db import models

    annotations = COMPUTED[key](models)
    columns = [Column('id'), *map(Column, annotations)]
    unmanaged, managed = _coded('ComputedCode', managed=False), _coded('ComputedOwnCode', managed=True)
    with _codes("'A'", "'B'"):
        table = django_table(unmanaged, columns, unique_key='made', annotations=annotations)
        rows = unmanaged.objects.filter(id=1)
        assert [row['id'] for row in table.fetch_sync(request('id'), rows).data] == [1]
        for refused in (rows.annotate(n=models.Count('id')), rows.extra(where=['1 = 1'])):
            with pytest.raises(SchemaError, match='stored column'):
                table.fetch_sync(request('id'), refused)
    with connection.cursor() as cursor, _a_table_of_codes(cursor):
        table = django_table(managed, columns, unique_key='made', annotations=annotations)
        rows = managed.objects.filter(id=1)
        for right in (rows, rows.annotate(n=models.Count('id')), rows.extra(where=['1 = 1'])):
            assert [row['id'] for row in table.fetch_sync(request('id'), right).data] == [1]


def test_a_query_text_beside_a_computed_key_goes_by_the_primary_key(django_configured: None):
    """PRD-F50, PRD-J1: over an unmanaged model whose primary key is unique. Catches a table that cannot be built or
    searched for its key."""
    from django.db import models

    model = _coded('SearchedCode', managed=False)
    by_code = FullTextSearch(lambda words: (models.Q(code=words), models.Value(1)))
    columns, made = [Column('id'), Column('made')], {'made': models.F('id') + 10}
    table = django_table(model, columns, unique_key='made', annotations=made, full_text_search=by_code)
    with _codes("'A'", "'B'"):
        assert table.fetch_sync(request('id'), model.objects.all(), query_text='B').data == [{'id': 2, 'made': 12}]


def test_a_proxy_is_read_as_the_model_it_stands_for(runs: Any):
    """PRD-J1: Django calls a proxy managed, also one of an unmanaged model. Catches its rows read by the primary key
    that repeats."""
    from django.db import models

    meta = type('Meta', (), {'app_label': 'dtb_test_dj', 'proxy': True})
    proxy: Any = type('RunProxy', (runs.model,), {'__module__': __name__, 'Meta': meta})
    by_run = FullTextSearch(lambda words: (models.Q(run=words), models.Value(1)))
    table = django_table(proxy, [Column('run')], unique_key='run', full_text_search=by_run)
    right = proxy.objects.filter(confirmed=True)
    assert [row['run'] for row in table.fetch_sync(request('run'), right).data] == ['A', 'C']
    assert [row['run'] for row in table.fetch_sync(request('run'), right, query_text='C').data] == ['C']
    for refused in (right.annotate(n=models.Count('run')), right.extra(where=['1 = 1'])):
        with pytest.raises(SchemaError, match='the model of the view itself'):
            table.fetch_sync(request('run'), refused)


def test_a_grouping_default_manager_leaves_a_plain_request_alone(django_configured: None):
    """PRD-J1: a table is built on the default manager's rows, and read on the request's. Catches a table with a
    computed key refused for a manager that no request uses."""
    from django.db import models

    class Counting(models.Manager[Any]):
        def get_queryset(self) -> Any:
            return super().get_queryset().annotate(counted=models.Count('id'))

    model = _coded('ManagerCode', managed=False, counted=Counting(), objects=models.Manager())
    table = django_table(
        model, [Column('id'), Column('made')], unique_key='made', annotations=COMPUTED['an expression'](models)
    )
    with _codes("'A'", "'B'"):
        assert [row['id'] for row in table.fetch_sync(request('id'), model.objects.filter(id=1)).data] == [1]
        with pytest.raises(SchemaError, match='stored column'):
            table.fetch_sync(request('id'), model.counted.all())


@pytest.mark.parametrize(
    ('beside', 'cause'),
    [
        ('an aggregate of the table', r'distinct over a join beside .* or an aggregate of the table'),
        ('a window of the table', r'distinct over a join beside a window function \(its own or of the table\)'),
        ('a window of its own', r'distinct over a join beside a window function \(its own or of the table\)'),
        ('named fields', 'distinct on named fields'),
    ],
)
def test_a_distinct_queryset_beside_a_computed_key_is_refused_by_its_cause(
    django_configured: None, beside: str, cause: str
):
    """PRD-J1: the table reads the rows of such a QuerySet again. Catches a message that names no cause the app can
    see."""
    from django.db import models

    paper, _ = _papers(f'Joined{beside.title().replace(" ", "")}', managed=False)
    number = models.Window(functions().RowNumber(), order_by=models.F('id').asc())
    counted = {'an aggregate of the table': {'n': models.Count('parts')}, 'a window of the table': {'n': number}}
    made: dict[str, Any] = {'made': models.F('id') + 10, **counted.get(beside, {})}
    table = django_table(paper, [Column('id'), *map(Column, made)], unique_key='made', annotations=made)
    joined = paper.objects.filter(parts__body='gene')
    refused = {
        'a window of its own': joined.annotate(place=number).filter(place__lte=2).distinct(),
        'named fields': paper.objects.distinct('code'),
    }
    with _codes("'A'", "'B'"), _parts(), pytest.raises(SchemaError, match=cause):
        table.fetch_sync(request('id'), refused.get(beside, joined.distinct()))


@pytest.mark.parametrize('unique_key', [None, 'id'])
def test_a_text_of_related_rows_goes_by_the_primary_key(django_configured: None, unique_key: str | None):
    """PRD-F50, PRD-J1: ``child_text`` beside a ``unique_key`` that names the primary key of an unmanaged model. Catches
    a table that cannot be built."""
    from django.db import models

    paper, _ = _papers(f'Paper{unique_key}', managed=False)
    by_body = FullTextSearch(lambda words: (models.Q(body=words), models.Value(1)))
    table = django_table(paper, [Column('id')], unique_key=unique_key, child_text='parts', full_text_search=by_body)
    with _codes("'A'", "'B'"), _parts():
        assert table.fetch_sync(request('id'), paper.objects.all(), query_text='gene').data == [{'id': 2}]


def test_a_view_is_read_on_the_one_database_of_the_request(one_after_the_other: list[str]):
    """PRD-J1: over an unmanaged model with a ``unique_key``. Catches the rows read by both keys written for another
    database than that of the request."""
    from django.db import models

    model = _coded('RoutedCode', managed=False)
    table = django_table(model, [Column('code')], unique_key='code')
    with _codes("'A'", "'B'", IN_MEMORY[0]), _codes("'A'", "'B'", IN_MEMORY[1]):
        one_after_the_other.clear()
        answer = table.fetch_sync(request('code'), model.objects.annotate(n=models.Count('id')))
        assert (len(one_after_the_other), len(answer.data)) == (1, 2)


@pytest.mark.parametrize('key', ['a column', 'an annotation'])
def test_a_query_text_finds_a_row_of_a_view_by_the_declared_key(runs: Any, key: str):
    """PRD-F50, PRD-J1: over such a view. Catches a match of one row taken for each row of its primary key."""
    from django.db import models

    declared = KEYS[key]
    annotations = {name: models.F(path) for name, path in declared.get('annotations', {}).items()}
    by_run = FullTextSearch(lambda words: (models.Q(run=words), models.Value(1)))
    columns = [Column('run'), *map(Column, annotations)]
    table = django_table(
        runs.model, columns, unique_key=declared['unique_key'], annotations=annotations, full_text_search=by_run
    )
    for right in (runs, runs.annotate(n=models.Count('run'))):
        assert [row['run'] for row in table.fetch_sync(request('run'), right, query_text='C').data] == ['C']
        assert table.fetch_sync(request('run'), right, query_text='B').data == []
    assert [row['run'] for row in table.fetch_sync(request('run'), runs, ranked=['C']).data] == ['C']
