"""Search by meaning on the OpenSearch backend through the public API (PRD-D25, PRD-F49, PRD-O10, PRD-C11, PRD-C21,
PRD-R8, #577).

`SearchTable(..., vector_search=VectorSearch(...))` and `fetch` / `fetch_sync(..., query_vector=...)` against
`Cluster`, a stand-in that evaluates the part of the query DSL the backend sends over a few documents, each with the
score a knn query gives it for the test's vector: a `knn` query is answered with the nearest documents its `filter`
leaves, sorted as the body asks and cut at its `k`; any other search with the documents its query matches, sorted
and cut by its `sort`, `from` and `size` (10 when it sends none, as OpenSearch). Where decision 029 measured that the
cluster answers a knn request otherwise than its rows, the stand-in answers as measured: `track_total_hits: false`
answers no total, and a `_count` or an aggregation of a knn query counts `k` times the shards. So a wrong body shows
in the rows and the counts, and the bodies are pinned only where the requirement names them: the draw's size, `k`,
vector, filter, sort and `_source`; the page's `ids` and its filters; the page's sort, `from` and `size` under an
applied order. Then the declaration check, `check_vector_search` and `check_vector_search_sync`, against recorded
answers of `indices.get_field_mapping`. Last, Elasticsearch (#578): elasticsearch-py's real clients, whose `search`,
`count` and `indices` a stand-in answers (`ElasticCluster`, `ElasticIndices`), so that the engine is told from the
client as an adopter's is; only what differs from OpenSearch is tested there (the draw's form, `num_candidates`, the
pane's own draw, the `dense_vector` findings). What the cluster makes of the bodies is tested in
tests/test_opensearch_live.py.

Every table that declares `vector_search` is built inside a test, so that each test, and not the module's import,
fails while `SearchTable` does not take it.
"""

import asyncio
from collections import Counter
from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from dataclasses import field
from dataclasses import replace
import fnmatch
from fractions import Fraction
import inspect
import json
import logging
from typing import Any
from typing import cast

from elastic_transport import ApiResponseMeta
from elasticsearch import AsyncElasticsearch
from elasticsearch import AuthorizationException as ElasticAuthorizationException
from elasticsearch import Elasticsearch
from opensearchpy import AsyncOpenSearch
from opensearchpy import OpenSearch
from opensearchpy.exceptions import AuthorizationException
from opensearchpy.exceptions import NotFoundError
import pytest

from datatables_backend import Column
from datatables_backend import DTParams
from datatables_backend import DTResponse
from datatables_backend import SchemaError
from datatables_backend import VectorSearch
from datatables_backend import parse_request
from datatables_backend.opensearch import IndexColumn
from datatables_backend.opensearch import SearchTable

from .conftest import Store
from .conftest import elastic_answer
from .conftest import logged_text
from .conftest import nearest
from .conftest import ranking
from .conftest import request

SHARDS = {'total': 2, 'successful': 2, 'failed': 0}
PUBLISHED = {'term': {'published': True}}
SCOPE = {'term': {'tenant': 'a'}}
#: The vector field the tables declare, of 3 dimensions
FIELD = 'embedding'
NAMES = ('id', 'team', 'label', 'active')
COLUMNS: list[Column] = [
    IndexColumn('id', text='keyword'),
    IndexColumn('team', text='keyword', options=True),
    IndexColumn('label', text='keyword'),
    Column('active', type='boolean', options=True),
]
#: A query vector of numbers that are no floats and that no JSON encoder writes, and the floats they are
QUERY: tuple[object, ...] = (Fraction(1, 2), 2, -1.5)
QUERY_FLOATS = [0.5, 2.0, -1.5]
#: Numbers no log line may quote (PRD-F49: a message never quotes the vector)
SECRET = [0.123456789, 0.987654321, 1.0]


def vector_table(
    *,
    unique_key: str | tuple[str, ...] = 'id',
    vector: Mapping[str, Any] | None = None,
    index: str = 'docs',
    **options: Any,
) -> SearchTable:
    """`COLUMNS` on ``index`` declaring the vector field `embedding` of 3 dimensions, `top_k` 4 unless ``vector`` says
    otherwise, under PUBLISHED unless ``options`` give another base filter."""
    options.setdefault('base_filter', PUBLISHED)
    declared: dict[str, Any] = {'top_k': 4, **(vector or {})}
    return SearchTable(
        index, COLUMNS, unique_key=unique_key, vector_search=VectorSearch(FIELD, 3, **declared), **options
    )


def plain_table(**options: Any) -> SearchTable:
    """`vector_table` without `vector_search`."""
    options.setdefault('base_filter', PUBLISHED)
    return SearchTable('docs', COLUMNS, unique_key='id', **options)


# -- the stand-in cluster ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Stored:
    """A document: its `_id`, its `_source`, the score a knn query of the test's vector gives it (None: it holds no
    vector, so no knn query finds it), and its index. A `gone` document is found by the draw and deleted before the
    page: no other search finds it."""

    doc_id: str
    source: Mapping[str, Any]
    score: float | None
    index: str = 'docs-1'
    gone: bool = False


def stored(doc_id: str, key: str, team: str, label: str, score: float | None, **fields: Any) -> Stored:
    """A document of index `docs-1`, published, active and of tenant `a` unless ``fields`` say otherwise."""
    source = {'id': key, 'team': team, 'label': label, 'active': True, 'published': True, 'tenant': 'a', **fields}
    return Stored(doc_id, source, score)


#: The documents, stored in the order of their `_id`, which is neither the key's order nor the draw's. Under PUBLISHED
#: and SCOPE six documents count (`recordsTotal` 6), five of them with a vector; `top_k` 4 draws k2, k5, then k3 and k4,
#: tied in score, by the key (`k4` is stored first). k7 and k8 score highest and are outside the base filter and the
#: scope
DOCUMENTS = [
    stored('doc-1', 'k1', 'red', 'f', 0.40),
    stored('doc-2', 'k2', 'blue', 'b', 0.95, active=False),
    stored('doc-3', 'k4', 'red', 'a', 0.70),
    stored('doc-4', 'k3', 'red', 'c', 0.70, active=False),
    stored('doc-5', 'k5', 'blue', 'e', 0.90),
    stored('doc-6', 'k6', 'red', 'd', None),
    stored('doc-7', 'k7', 'red', 'g', 0.99, published=False),
    stored('doc-8', 'k8', 'red', 'h', 0.98, tenant='b'),
]
#: The draw of `DOCUMENTS` under PUBLISHED and SCOPE with `top_k` 4, by key and by `_id`
DRAWN = ['k2', 'k5', 'k3', 'k4']
DRAWN_IDS = ['doc-2', 'doc-5', 'doc-4', 'doc-3']


def listed(value: object) -> list[Mapping[str, Any]]:
    """A `bool` clause list, which OpenSearch also takes as one clause."""
    if isinstance(value, Mapping):
        return [cast('Mapping[str, Any]', value)]
    return list(cast('list[Mapping[str, Any]]', value))


def held(document: Stored, name: str) -> Any:
    """The value a field holds: a `.keyword` sub-field holds its field's."""
    return document.source.get(name.removesuffix('.keyword'))


def bool_matches(spec: Mapping[str, Any], document: Stored) -> bool:
    required = [*listed(spec.get('must', [])), *listed(spec.get('filter', []))]
    if not all(matches(clause, document) for clause in required):
        return False
    if any(matches(clause, document) for clause in listed(spec.get('must_not', []))):
        return False
    should = listed(spec.get('should', []))
    least = spec.get('minimum_should_match', 0 if required else 1)
    return not should or sum(matches(clause, document) for clause in should) >= least


def leaf(spec: Mapping[str, Any]) -> tuple[str, Any, bool]:
    """A `term` or `wildcard` clause's field, value and whether it ignores case."""
    [(name, value)] = spec.items()
    options = cast('Mapping[str, Any]', value) if isinstance(value, Mapping) else {'value': value}
    return name, options['value'], bool(options.get('case_insensitive', False))


def term_matches(spec: Mapping[str, Any], document: Stored) -> bool:
    name, wanted, fold = leaf(spec)
    value = held(document, name)
    if fold and isinstance(value, str) and isinstance(wanted, str):
        return value.lower() == wanted.lower()
    return value == wanted


def wildcard_matches(spec: Mapping[str, Any], document: Stored) -> bool:
    name, pattern, fold = leaf(spec)
    value = held(document, name)
    if not isinstance(value, str):
        return False
    return fnmatch.fnmatchcase(value.lower(), pattern.lower()) if fold else fnmatch.fnmatchcase(value, pattern)


def terms_matches(spec: Mapping[str, Any], document: Stored) -> bool:
    [(name, values)] = spec.items()
    return held(document, name) in values


#: The queries `Cluster` evaluates, by kind; any other fails the test that sends it
EVALUATED: dict[str, Callable[[Mapping[str, Any], Stored], bool]] = {
    'match_all': lambda _spec, _document: True,
    'bool': bool_matches,
    'ids': lambda spec, document: document.doc_id in spec['values'],
    'exists': lambda spec, document: held(document, spec['field']) is not None,
    'term': term_matches,
    'terms': terms_matches,
    'wildcard': wildcard_matches,
}


def matches(query: Mapping[str, Any], document: Stored) -> bool:
    [(kind, spec)] = query.items()
    assert kind in EVALUATED, f'Cluster evaluates no {kind} query: {query}'
    return EVALUATED[kind](spec, document)


def sort_entry(entry: object) -> tuple[str, str]:
    """A sort entry's field and direction, in each form OpenSearch takes."""
    if isinstance(entry, str):
        return entry, 'desc' if entry == '_score' else 'asc'
    [(name, spec)] = cast('Mapping[str, Any]', entry).items()
    if isinstance(spec, str):
        return name, spec
    return name, cast('Mapping[str, str]', spec).get('order', 'desc' if name == '_score' else 'asc')


def sort_fields(sort: Sequence[object]) -> list[tuple[str, str]]:
    return [sort_entry(entry) for entry in sort]


def sorted_by(documents: Sequence[Stored], sort: Sequence[object]) -> list[Stored]:
    """``documents`` in the order ``sort`` asks, a missing value lowest; with no sort, as stored."""
    ordered = list(documents)
    for name, order in reversed(sort_fields(sort)):

        def value(document: Stored, name: str = name) -> tuple[bool, Any]:
            found = document.score if name == '_score' else held(document, name)
            return found is not None, found

        ordered.sort(key=value, reverse=order == 'desc')
    return ordered


def bucket(value: object, count: int) -> dict[str, Any]:
    """A `terms` bucket as OpenSearch answers it: a boolean's key is 1 or 0 with `key_as_string`."""
    if isinstance(value, bool):
        return {'key': int(value), 'key_as_string': str(value).lower(), 'doc_count': count}
    return {'key': value, 'doc_count': count}


def aggregated(aggregations: Mapping[str, Any], documents: Sequence[Stored]) -> dict[str, Any]:
    """The answer of ``aggregations`` over ``documents``: `terms` and `filter` aggregations, the latter with any held
    within it."""
    answered: dict[str, Any] = {}
    for name, aggregation in aggregations.items():
        inner = aggregation.get('aggs', aggregation.get('aggregations'))
        if 'terms' in aggregation:
            counted = Counter(held(document, aggregation['terms']['field']) for document in documents)
            buckets = [bucket(value, count) for value, count in counted.most_common() if value is not None]
            answered[name] = {'doc_count_error_upper_bound': 0, 'sum_other_doc_count': 0, 'buckets': buckets}
        else:
            kept = [document for document in documents if matches(aggregation['filter'], document)]
            answered[name] = {'doc_count': len(kept), **(aggregated(inner, kept) if inner else {})}
    return answered


def answer(hits: list[dict[str, Any]], total: int | None, **extra: Any) -> dict[str, Any]:
    found: dict[str, Any] = {'max_score': None, 'hits': hits}
    if total is not None:
        found['total'] = {'value': total, 'relation': 'eq'}
    return {'timed_out': False, '_shards': SHARDS, 'hits': found, **extra}


def hit(document: Stored, *, source: bool = True) -> dict[str, Any]:
    shown = {'_source': dict(document.source)} if source else {}
    return {'_index': document.index, '_id': document.doc_id, '_score': document.score, **shown}


def aggregations_of(body: Mapping[str, Any]) -> Mapping[str, Any] | None:
    return body.get('aggs', body.get('aggregations'))


class Cluster:
    """Answers the searches and counts of the index `docs` over ``documents`` as the module docstring says, and keeps
    every body it was sent."""

    def __init__(self, documents: Sequence[Stored] = DOCUMENTS):
        self.documents = list(documents)
        self.searches: list[Mapping[str, Any]] = []
        self.counts: list[Mapping[str, Any]] = []

    def found(self, query: Mapping[str, Any]) -> list[Stored]:
        return [document for document in self.documents if not document.gone and matches(query, document)]

    def search(self, *, index: str, body: Mapping[str, Any]) -> Mapping[str, Any]:
        assert index == 'docs'
        json.dumps(body)  # a client sends JSON: a value no encoder writes fails here
        self.searches.append(body)
        if 'knn' in body['query']:
            return self.drawn(body)
        found = self.found(body['query'])
        aggregations = aggregations_of(body)
        if aggregations:
            return answer([], len(found), aggregations=aggregated(aggregations, found))
        ordered = sorted_by(found, body.get('sort', []))
        start = body.get('from', 0)
        return answer([hit(document) for document in ordered[start : start + body.get('size', 10)]], len(found))

    def drawn(self, body: Mapping[str, Any]) -> Mapping[str, Any]:
        """A knn search: the `k` nearest documents its filter leaves, in the order its sort asks (by score alone
        without one), at most `size` of them; an aggregation beside it counts them once per shard (decision 029)."""
        spec = knn_of(body)
        pool = [
            document
            for document in self.documents
            if document.score is not None and matches(spec.get('filter', {'match_all': {}}), document)
        ]
        kept = sorted_by(pool, body.get('sort', ['_score']))[: spec['k']]
        aggregations = aggregations_of(body)
        if aggregations:
            return answer([], None, aggregations=aggregated(aggregations, kept * SHARDS['total']))
        hits = [hit(document, source=body.get('_source') is not False) for document in kept[: body.get('size', 10)]]
        return answer(hits, None if body.get('track_total_hits') is False else len(kept) * SHARDS['total'])

    def count(self, *, index: str, body: Mapping[str, Any]) -> Mapping[str, Any]:
        assert index == 'docs'
        self.counts.append(body)
        if 'knn' in body['query']:  # a `_count` of a knn query is k times the shards (decision 029)
            return {'count': knn_of(body)['k'] * SHARDS['total'], '_shards': SHARDS}
        return {'count': len(self.found(body['query'])), '_shards': SHARDS}


class AsyncCluster(Cluster):
    async def search(self, *, index: str, body: Mapping[str, Any]) -> Mapping[str, Any]:  # type: ignore[override]
        return Cluster.search(self, index=index, body=body)

    async def count(self, *, index: str, body: Mapping[str, Any]) -> Mapping[str, Any]:  # type: ignore[override]
        return Cluster.count(self, index=index, body=body)


#: Each test of a request runs through `fetch_sync` and through `fetch`, which share the flow but not its entry
THROUGH = pytest.mark.parametrize('through', ['sync', 'async'])


def cluster(through: str, documents: Sequence[Stored] = DOCUMENTS) -> Cluster:
    return (AsyncCluster if through == 'async' else Cluster)(documents)


async def fetched(searched: SearchTable, params: DTParams, client: Cluster, **keywords: Any) -> DTResponse:
    """The answer of `fetch` for a client whose `search` is a coroutine, else of `fetch_sync`."""
    if inspect.iscoroutinefunction(client.search):
        return await searched.fetch(params, cast('Any', client), **keywords)
    return searched.fetch_sync(params, client, **keywords)


def knn_of(body: Mapping[str, Any]) -> Mapping[str, Any]:
    """The knn clause of a draw's query, on the declared field."""
    [(name, spec)] = body['query']['knn'].items()
    assert name == FIELD
    return spec


def draws(client: Cluster) -> list[Mapping[str, Any]]:
    """The knn searches, in the order sent."""
    return [body for body in client.searches if 'knn' in body['query']]


def pages(client: Cluster) -> list[Mapping[str, Any]]:
    """The searches that read rows: neither a draw nor a search of aggregations."""
    return [body for body in client.searches if 'knn' not in body['query'] and not aggregations_of(body)]


def conjuncts(query: Mapping[str, Any]) -> list[str]:
    """The clauses a document must all match, each as JSON, sorted: a `bool` of `must` and `filter` clauses alone is
    read as its clauses, nested ones too, so neither the form that joins them nor their order is pinned."""
    inner = query.get('bool')
    if isinstance(inner, Mapping) and inner and set(cast('Mapping[str, Any]', inner)) <= {'must', 'filter'}:
        spec = cast('Mapping[str, Any]', inner)
        clauses = [*listed(spec.get('must', [])), *listed(spec.get('filter', []))]
        return sorted(each for clause in clauses for each in conjuncts(clause))
    return [json.dumps(query, sort_keys=True)]


def split_ids(query: Mapping[str, Any]) -> tuple[list[str], list[str]]:
    """A page's query as the `_id`s of its one `ids` clause, sorted, and its other clauses (`conjuncts`)."""
    clauses = conjuncts(query)
    found = [json.loads(clause)['ids'] for clause in clauses if set(json.loads(clause)) == {'ids'}]
    assert len(found) == 1, clauses
    others = [clause for clause in clauses if set(json.loads(clause)) != {'ids'}]
    return sorted(found[0]['values']), others


def plain_page(params: DTParams, **keywords: Any) -> Mapping[str, Any]:
    """The search `plain_table` sends for ``params``: the request's query and order without a query vector."""
    client = Cluster()
    plain_table().fetch_sync(params, client, **keywords)
    [body] = pages(client)
    return body


def row_keys(response: DTResponse) -> list[Any]:
    assert response.error is None, response.error
    return [row['id'] for row in response.data]


# -- the declaration (PRD-D25) ----------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ('declared', 'options', 'named'),
    [
        pytest.param({'max_exact_rows': 100}, {}, ('max_exact_rows',), id='max_exact_rows'),
        pytest.param({'extension_schema': 'extensions'}, {}, ('extension_schema',), id='extension_schema'),
        pytest.param({'vector_type': 'halfvec'}, {}, ('halfvec',), id='halfvec'),
        pytest.param(
            {'top_k': 6}, {'max_result_window': 5}, ('top_k', 'max_result_window'), id='top_k-above-the-window'
        ),
        pytest.param({'field': '_id'}, {}, ('_id',), id='the-document-id'),
    ],
)
def test_a_vector_declaration_the_search_engine_cannot_answer_raises_value_error_when_the_table_is_built(
    declared: dict[str, Any], options: dict[str, Any], named: tuple[str, ...]
):
    """PRD-D25: on `SearchTable` a set `max_exact_rows` or `extension_schema`, `vector_type='halfvec'`, a `top_k`
    above the table's `max_result_window`, and the `field` `_id` raise `ValueError` when the table is built, naming
    what to change: the engines have no exact side, no extension and no half precision in this release, a draw past
    the window fails on the cluster, and `_id` is no vector field. Catches a declaration taken and ignored (a
    `max_exact_rows` that promises exact rows the engine does not give) and one left to fail at the first request."""
    vector = {'field': FIELD, 'dimensions': 3, **declared}
    declaration = VectorSearch(vector.pop('field'), vector.pop('dimensions'), **vector)
    with pytest.raises(ValueError) as raised:
        SearchTable('docs', COLUMNS, unique_key='id', vector_search=declaration, **options)
    message = str(raised.value)
    assert [name for name in named if name not in message] == [], message


def test_a_vector_search_that_is_no_declaration_raises_type_error_naming_vectorsearch():
    """PRD-D25: `vector_search` given the field's name, not a `VectorSearch`, raises `TypeError` when `SearchTable` is
    built, naming what to pass. Catches the name taken for a declaration and failing later without the fix."""
    with pytest.raises(TypeError) as raised:
        SearchTable('docs', COLUMNS, unique_key='id', vector_search=cast('Any', FIELD))
    assert 'VectorSearch(' in str(raised.value), str(raised.value)


def test_a_top_k_at_the_tables_max_result_window_is_built_and_drawn_whole():
    """PRD-D25: the other side of the window's bound: a `top_k` equal to `max_result_window` is built, and the draw
    asks for that many hits. Catches the bound off by one."""
    client = Cluster()
    vector_table(vector={'top_k': 5}, max_result_window=5).fetch_sync(
        request(*NAMES), client, scope=SCOPE, **nearest(QUERY)
    )
    [draw] = draws(client)
    assert (draw['size'], knn_of(draw)['k']) == (5, 5)


@THROUGH
async def test_any_unique_key_serves_one_of_several_columns_included_and_the_draw_breaks_ties_by_each(through: str):
    """PRD-D25, PRD-O10: the rows are found again by the hit's `_id`, so a key of two columns, which SQL refuses beside
    a query vector, serves: the draw sorts by the score, then by each key column ascending, and the rows come nearest
    first. Catches the SQL key rule applied to the engines, and a draw that breaks ties by the first key column only."""
    client = cluster(through)
    response = await fetched(
        vector_table(unique_key=('team', 'id')), request(*NAMES), client, scope=SCOPE, **nearest(QUERY)
    )
    assert row_keys(response) == DRAWN
    [draw] = draws(client)
    assert sort_fields(draw['sort']) == [('_score', 'desc'), ('team', 'asc'), ('id', 'asc')]


# -- the app's mistakes (PRD-F49, PRD-D25) ----------------------------------------------------------------------------


@THROUGH
@pytest.mark.parametrize(
    ('declared', 'keywords', 'error', 'named'),
    [
        pytest.param(True, nearest([1.0, 2.0]), ValueError, 'dimensions', id='a-wrong-length'),
        pytest.param(True, {**nearest([1.0, 2.0, 3.0]), **ranking(['k1'])}, TypeError, 'ranked', id='ranked-beside-it'),
        pytest.param(False, nearest([1.0, 2.0, 3.0]), TypeError, 'vector_search=', id='a-table-without-vector-search'),
    ],
)
async def test_an_apps_mistake_with_a_query_vector_raises_before_any_request(
    through: str, declared: bool, keywords: dict[str, Any], error: type[Exception], named: str
):
    """PRD-F49: `SearchTable` refuses the app's mistakes with the shared rules, through `fetch_sync` and `fetch`,
    before anything is sent: a length other than `dimensions` (`ValueError`), `ranked` beside the vector, and a
    query vector for a table that declares none (`TypeError`), each message naming `query_vector` and the fix. The
    other mistakes of PRD-F49 are the same code, tested on SQL (tests/test_sql_vector.py). Catches the vector sent
    unchecked (the cluster's 400 would carry the request's values), or checked after the draw ran."""
    client = cluster(through)
    searched = vector_table() if declared else plain_table()
    with pytest.raises(error) as raised:
        await fetched(searched, request(*NAMES), client, **keywords)
    message = str(raised.value)
    assert 'query_vector' in message, message
    assert named in message, message
    assert (client.searches, client.counts) == ([], [])


# -- the draw and the counts (PRD-F49, PRD-O10, PRD-C11) --------------------------------------------------------------


@THROUGH
async def test_the_draw_is_one_knn_search_of_top_k_with_every_filter_inside_sorted_by_the_score_then_the_key(
    through: str,
):
    """PRD-F49, PRD-O10, PRD-F1, decision 029 point 5: a request with a global search, under the base filter and a
    scope, sends one knn search on the declared field: `size` and `k` are `top_k`, the vector is the app's numbers as
    floats (Fractions here, which no JSON encoder writes), the knn `filter` holds exactly the clauses the request's
    query holds without a vector (the base filter, the scope and the search: the search text keeps its meaning), the
    sort is the score descending, then the key ascending, and it asks for no `_source` and no total. The rows are the
    nearest red documents. Catches a filter applied after the draw (a `post_filter`, or the page's alone: a short
    page while nearer matching rows exist), a filter that drops the scope or the search, the vector sent as the app
    passed it, a draw sized by the page, ties left to the engine, and a draw that reads every document's source."""
    params = request(*NAMES, search={'value': 'red'})
    client = cluster(through)
    response = await fetched(vector_table(), params, client, scope=SCOPE, **nearest(QUERY))
    assert row_keys(response) == ['k3', 'k4', 'k1']
    [draw] = draws(client)
    spec = knn_of(draw)
    assert (draw['size'], spec['k']) == (4, 4)
    assert list(spec['vector']) == QUERY_FLOATS
    assert conjuncts(spec['filter']) == conjuncts(plain_page(params, scope=SCOPE)['query'])
    assert sort_fields(draw['sort']) == [('_score', 'desc'), ('id', 'asc')]
    assert (draw['_source'], draw['track_total_hits']) == (False, False)


def test_a_draw_under_no_filter_at_all_carries_none():
    """PRD-F49: with no base filter, no scope and nothing the request filters, the knn clause holds no `filter`, and
    the nearest documents of the whole index come back. Catches an empty `bool` or a `match_all` sent as the filter,
    which turns OpenSearch's approximate search into a filtered one."""
    client = Cluster()
    response = vector_table(base_filter=None).fetch_sync(request(*NAMES), client, **nearest(QUERY))
    assert row_keys(response) == ['k7', 'k8', 'k2', 'k5']
    [draw] = draws(client)
    assert 'filter' not in knn_of(draw)


@THROUGH
async def test_records_filtered_is_the_draws_hits_and_records_total_the_count_of_the_limits(through: str):
    """PRD-F49, PRD-C8, PRD-C9: with the vector the request's only filter, `recordsFiltered` is the number of hits of
    the draw (4) and `recordsTotal` the count of the base filter and the scope alone (6): one `_count`, of the limits.
    Catches the draw's `hits.total` read (absent when no total is tracked, and k times the shards otherwise), a
    `_count` of the knn query (k times the shards), the matching documents counted instead of those kept (5), and
    PRD-C8's shortcut taken because nothing else filters (6 of 4 answered 4 of 4)."""
    client = cluster(through)
    response = await fetched(vector_table(), request(*NAMES), client, scope=SCOPE, **nearest(QUERY))
    assert (response.recordsTotal, response.recordsFiltered) == (6, 4)
    assert client.counts == [{'query': {'bool': {'must': [PUBLISHED, SCOPE]}}}]


@THROUGH
async def test_a_query_vector_of_none_sends_what_a_table_without_vector_search_sends(through: str):
    """PRD-F49: `query_vector=None`, the default, adds nothing: a table that declares a vector field answers as one
    that does not, with the same bodies. Catches None read as a vector, and a declaration that changes every
    request."""
    params = request(*NAMES, search={'value': 'red'})
    declared, undeclared = cluster(through), cluster(through)
    answered = await fetched(vector_table(), params, declared, scope=SCOPE, **nearest(None))
    expected = await fetched(plain_table(), params, undeclared, scope=SCOPE)
    assert answered == expected
    assert (declared.searches, declared.counts) == (undeclared.searches, undeclared.counts)


def test_two_query_vectors_share_one_cached_total_and_each_is_counted():
    """PRD-F49, PRD-C15, PRD-C8: a query vector is a filter, so no cache key holds it: a request without a vector puts
    the total under one key, and two with different vectors read it there (no count runs), each answering its own
    hits as `recordsFiltered`. Catches a total cached per vector, and the vector's count answered by the cached
    total."""
    store = Store()
    client = Cluster()
    searched = vector_table(total_cache=store)
    answers = [
        searched.fetch_sync(request(*NAMES), client, scope=SCOPE, **extra)
        for extra in ({}, nearest(QUERY), nearest(SECRET))
    ]
    assert [(each.recordsTotal, each.recordsFiltered) for each in answers] == [(6, 6), (6, 4), (6, 4)]
    assert store.puts == 1
    assert len(set(store.keys)) == 1
    assert client.counts == []


# -- the page (PRD-F49, PRD-O10, PRD-C11) -----------------------------------------------------------------------------


@THROUGH
async def test_with_no_applied_order_the_page_finds_the_windows_hits_by_id_and_answers_them_nearest_first(
    through: str,
):
    """PRD-O10, PRD-F49: with no applied order (`order: []`) the page is one search of the window's hits alone, by
    `_id`, beside the same filters as the draw; the rows come in the draw's order, the tie of k3 and k4 broken by the
    key, whatever order the cluster finds them in (it keeps its own, here k3 before k5). Catches the page read in the
    cluster's or the key's order (k3, k5), every hit read for a page of two, the rows found again by the key column's
    values instead of `_id`, and the page's filters dropped."""
    client = cluster(through)
    response = await fetched(vector_table(), request(*NAMES, order=[]), client, scope=SCOPE, **nearest(QUERY))
    assert row_keys(response) == DRAWN
    window = cluster(through)
    params = request(*NAMES, order=[], start=1, length=2)
    response = await fetched(vector_table(), params, window, scope=SCOPE, **nearest(QUERY))
    assert row_keys(response) == ['k5', 'k3']
    assert (response.recordsTotal, response.recordsFiltered) == (6, 4)
    [draw] = draws(window)
    [page] = pages(window)
    found, filters = split_ids(page['query'])
    assert found == ['doc-4', 'doc-5']
    assert filters == conjuncts(knn_of(draw)['filter'])


@THROUGH
async def test_with_an_applied_order_the_page_sorts_every_hit_by_it_and_cuts_its_own_window(through: str):
    """PRD-O10: with an applied order the query vector only filters: the page searches every hit of the draw by `_id`
    beside its filters, sorted as the request without a vector is (the label descending, then the key), from
    `start` for `length`, and the rows come as the cluster sorted them: k5, k3, k2, k4 by label, so k3 and k2 from
    `start` 1. Catches the nearest-first order kept under the user's order (k5, k3), the window's hits alone sorted
    (k3, k5 of the nearest-first window), and the window cut twice."""
    params = request(*NAMES, order=[{'column': 2, 'dir': 'desc'}], start=1, length=2)
    client = cluster(through)
    response = await fetched(vector_table(), params, client, scope=SCOPE, **nearest(QUERY))
    assert row_keys(response) == ['k3', 'k2']
    assert (response.recordsTotal, response.recordsFiltered) == (6, 4)
    [page] = pages(client)
    found, _ = split_ids(page['query'])
    assert found == sorted(DRAWN_IDS)
    assert page['sort'] == plain_page(params, scope=SCOPE)['sort']
    assert (page.get('from', 0), page['size']) == (1, 2)


def test_a_document_outside_the_scope_never_comes_back_for_a_hit_that_shares_its_id():
    """PRD-F49: `_id` is unique within an index only, so over an alias of two indices another tenant's document can
    share the `_id` of a hit; the page finds the hits again under the request's filters, so it never comes back.
    The twin is stored first and its key sorts first, so that a page cut at the window's size reaches it in any
    order. Catches a page of the `ids` alone (`a2` among the rows, a nearest row cut off)."""
    twin = replace(stored('doc-2', 'a2', 'blue', 'b', None, tenant='b'), index='docs-2')
    response = vector_table().fetch_sync(request(*NAMES), Cluster([twin, *DOCUMENTS]), scope=SCOPE, **nearest(QUERY))
    assert row_keys(response) == DRAWN
    assert response.recordsFiltered == 4


def test_a_document_inside_the_scope_that_shares_a_hits_id_takes_its_place_a_stated_limit():
    """PRD-F49, section 5 (today's result, pinned): a twin of the hit `a0`'s `_id` in another index, inside the scope
    and with no vector, passes the page's `ids` query and its filters, so it takes a nearest row's place unnoticed:
    `k5` drops out and no row is logged lost. A page that tells the indices apart turns this red: then pin the fix."""
    twin = replace(stored('doc-2', 'a0', 'blue', 'b', None), index='docs-2')
    response = vector_table().fetch_sync(request(*NAMES), Cluster([twin, *DOCUMENTS]), scope=SCOPE, **nearest(QUERY))
    assert 'a0' in row_keys(response)
    assert response.recordsFiltered == 4


def asked(max_length: int, *, start: int = 0, length: int = -1) -> DTParams:
    """A request of `NAMES` read under ``max_length``, for all rows unless ``length`` says otherwise."""
    columns = [{'data': name, 'searchable': True, 'orderable': True} for name in NAMES]
    body = {'draw': 1, 'start': start, 'length': length, 'columns': columns, 'order': []}
    return parse_request(body, max_length=max_length)


def test_the_draws_hits_decide_a_request_for_all_rows_and_a_start_past_them_is_the_empty_page():
    """PRD-C11, PRD-P13, PRD-C3: with a query vector the filtered count is the draw's hits, so a request for all rows
    (`length` -1) read under a maximum of 4 answers the 4 hits, nearest first; under a maximum of 3 it is refused
    `page_out_of_range` with the counts 6 and 4 and no page searched; a `start` at the last hit answers the empty page
    with both counts. Catches all rows decided by the documents the filters leave (5) and the page searched before the
    refusal."""
    within = Cluster()
    response = vector_table().fetch_sync(asked(4), within, scope=SCOPE, **nearest(QUERY))
    assert row_keys(response) == DRAWN
    over = Cluster()
    refused = vector_table().fetch_sync(asked(3), over, scope=SCOPE, **nearest(QUERY))
    assert (refused.errorCode, refused.recordsTotal, refused.recordsFiltered, refused.data) == (
        'page_out_of_range',
        6,
        4,
        [],
    )
    assert pages(over) == []
    past = vector_table().fetch_sync(asked(10, start=4, length=2), Cluster(), scope=SCOPE, **nearest(QUERY))
    assert (past.error, past.recordsTotal, past.recordsFiltered, past.data) == (None, 6, 4, [])


def test_a_hit_the_page_cannot_find_again_is_logged_and_still_counted(caplog: pytest.LogCaptureFixture):
    """PRD-F49: a document the draw found and the page did not (deleted between the two searches) leaves the page a
    row short: the page holds the three found, nearest first, `recordsFiltered` the four drawn, and one WARNING
    `datatables_nearest_rows_lost` gives the number lost, never the vector. Catches a lost row dropped without a word,
    and a log line that quotes the vector."""
    documents = [replace(each, gone=True) if each.doc_id == 'doc-5' else each for each in DOCUMENTS]
    caplog.set_level(logging.DEBUG, logger='datatables_backend')
    response = vector_table().fetch_sync(request(*NAMES), Cluster(documents), scope=SCOPE, **nearest(SECRET))
    assert (row_keys(response), response.recordsFiltered) == (['k2', 'k3', 'k4'], 4)
    told = [record for record in caplog.records if record.getMessage().startswith('datatables_nearest_rows_lost')]
    assert [(record.levelname, getattr(record, 'lost', None)) for record in told] == [('WARNING', 1)]
    assert [number for number in ('0.123456789', '0.987654321') if number in logged_text(caplog)] == []


@THROUGH
async def test_a_users_mistake_beside_a_query_vector_is_answered_before_any_draw(through: str):
    """PRD-A6, PRD-C11, PRD-E3: a mistake the plan finds is answered with its code before the draw, a query vector
    beside it or not: a search of 256 characters is `value_too_long`, no knn search runs, and what is sent and
    answered is what a table without `vector_search` sends and answers (the option lists a refused answer carries,
    under the limits). Catches the draw sent before the plan's refusal (a half-run request), and a refusal that
    drops its lists."""
    client, undeclared = cluster(through), cluster(through)
    params = request(*NAMES, search={'value': 'x' * 256})
    response = await fetched(vector_table(), params, client, scope=SCOPE, **nearest(QUERY))
    expected = await fetched(plain_table(), params, undeclared, scope=SCOPE)
    assert (response.errorCode, response.data) == ('value_too_long', [])
    assert response == expected
    assert (client.searches, client.counts) == (undeclared.searches, undeclared.counts)


# -- SearchPanes under a query vector (PRD-R8) ------------------------------------------------------------------------

#: Six documents for the panes, all published in tenant `a`, nearest first by `id`: `top_k` 3 under team `red` draws
#: k1, k3, k4, and without that selection k1, k2, k3
PANE_DOCUMENTS = [
    stored('p-6', 'k6', 'green', 'f', 0.4),
    stored('p-5', 'k5', 'blue', 'e', 0.5),
    stored('p-4', 'k4', 'red', 'd', 0.6),
    stored('p-3', 'k3', 'red', 'c', 0.7, active=False),
    stored('p-2', 'k2', 'blue', 'b', 0.8, active=False),
    stored('p-1', 'k1', 'red', 'a', 0.9),
]
CASCADE: dict[str, Any] = {'searchPanes_options': {'cascade': True, 'viewCount': True, 'viewTotal': False}}
PANE_OPTIONS: dict[str, Any] = {'searchPanes_options': {'cascade': False, 'viewCount': True, 'viewTotal': False}}


def pane_counts(response: DTResponse) -> dict[str, dict[str | None, tuple[int, int]]]:
    """Each SearchPanes list's (`total`, `count`) by value."""
    assert response.error is None, response.error
    assert response.searchPanes is not None, 'the answer carries no option lists'
    return {
        name: {entry.value: (entry.total, entry.count) for entry in entries}
        for name, entries in response.searchPanes.options.items()
    }


@THROUGH
async def test_searchpanes_counts_are_read_within_the_nearest_rows_and_the_last_pane_within_its_own_draw(
    through: str,
):
    """PRD-R8, PRD-F49: in the cascade mode, with team `red` selected last and `top_k` 3, the rows are the 3 nearest
    red documents (k1, k3, k4); `active`'s counts are read within them, and team's, the pane `searchPanesLast` names,
    within its own draw: a second knn search whose filter is the first's without that selection (k1, k2, k3: red 2,
    blue 1, green 0); each `total` stays every document's. In SearchPanes' default mode one draw runs and each count
    is its total. Catches counts read without the vector (active true 3), the counts of an aggregation attached to
    the knn search (doubled), the last pane counted within the request's draw (blue 0) or over every document its
    filters leave (red 3), the other panes counted within the last pane's draw (active false 2), totals cut by the
    vector, and a second draw in the default mode, where PRD-R8 reads no count."""
    params = request(*NAMES, searchPanes={'team': ['red']}, searchPanesLast='team', **CASCADE)
    client = cluster(through, PANE_DOCUMENTS)
    response = await fetched(vector_table(vector={'top_k': 3}), params, client, **nearest(QUERY))
    assert row_keys(response) == ['k1', 'k3', 'k4']
    assert pane_counts(response) == {
        'team': {'blue': (2, 1), 'green': (1, 0), 'red': (3, 2)},
        'active': {'false': (2, 1), 'true': (4, 2)},
    }
    assert len(draws(client)) == 2
    without, own = sorted((conjuncts(knn_of(draw).get('filter', {'match_all': {}})) for draw in draws(client)), key=len)
    assert [clause for clause in without if clause not in own] == []
    assert len([clause for clause in own if clause not in without]) == 1  # the selection of team `red`
    default = cluster(through, PANE_DOCUMENTS)
    plain = await fetched(
        vector_table(vector={'top_k': 3}),
        request(*NAMES, searchPanes={'team': ['red']}, searchPanesLast='team', **PANE_OPTIONS),
        default,
        **nearest(QUERY),
    )
    assert row_keys(plain) == ['k1', 'k3', 'k4']
    assert len(draws(default)) == 1
    assert [
        (name, value) for name, entries in pane_counts(plain).items() for value, (total, count) in entries.items()
        if total != count
    ] == []  # fmt: skip


@THROUGH
async def test_a_query_vector_alone_is_a_filter_whose_nearest_rows_the_counts_are_read_within(through: str):
    """PRD-R8, PRD-F49: in the cascade mode a query vector with no other filter still filters, so the counts are read
    within its 3 nearest documents (k1, k2, k3) and each `total` stays every document's. Catches the counts skipped
    as for an unfiltered request (each count its total), the most common request of a search by meaning."""
    client = cluster(through, PANE_DOCUMENTS)
    response = await fetched(vector_table(vector={'top_k': 3}), request(*NAMES, **CASCADE), client, **nearest(QUERY))
    assert row_keys(response) == ['k1', 'k2', 'k3']
    assert pane_counts(response) == {
        'team': {'blue': (2, 1), 'green': (1, 0), 'red': (3, 2)},
        'active': {'false': (2, 2), 'true': (4, 1)},
    }
    assert len(draws(client)) == 1


# -- the declaration check, `check_vector_search` and `check_vector_search_sync` (PRD-D25) ---------------------------


def knn_mapping(
    dimension: int = 3, *, space: str | None = 'cosinesimil', engine: str = 'lucene', top: bool = False, **extra: Any
) -> dict[str, Any]:
    """A `knn_vector` field's mapping as `get_field_mapping` answers it: HNSW on ``engine``, the space in the method,
    or at the field's top level (``top``), or nowhere (``space`` None)."""
    mapping: dict[str, Any] = {'type': 'knn_vector', 'dimension': dimension, **extra}
    method: dict[str, Any] = {'name': 'hnsw', 'engine': engine}
    if space is not None:
        (mapping if top else method)['space_type'] = space
    mapping['method'] = method
    return mapping


def mappings(by_index: Mapping[str, Mapping[str, Any] | None]) -> dict[str, Any]:
    """A `get_field_mapping` answer for `embedding`: each index with the field's mapping, or with none (None)."""
    return {
        index: {'mappings': {} if mapping is None else {FIELD: {'full_name': FIELD, 'mapping': {FIELD: mapping}}}}
        for index, mapping in by_index.items()
    }


@dataclass
class Indices:
    """`client.indices` with a `get_field_mapping` of opensearch-py's signature (its query parameters, such as
    `include_defaults`, through ``params``), that answers ``answer`` (or raises ``error``) and keeps the index and the
    fields of each call, and its ``params`` in ``defaults``."""

    answer: Any
    error: Exception | None = None
    asked: list[tuple[object, list[str]]] = field(default_factory=list)
    defaults: list[object] = field(default_factory=list)

    def get_field_mapping(self, *, fields: Any, index: Any = None, params: Any = None, headers: Any = None) -> Any:
        return self.answered(index, fields, params)

    def answered(self, index: object, fields: Any, defaults: object) -> Any:
        self.asked.append((index, fields.split(',') if isinstance(fields, str) else list(fields)))
        self.defaults.append(defaults)
        if self.error is not None:
            raise self.error
        return self.answer


@dataclass
class AsyncIndices:
    """`Indices` behind an async `get_field_mapping`."""

    inner: Indices

    async def get_field_mapping(
        self, *, fields: Any, index: Any = None, params: Any = None, headers: Any = None
    ) -> Any:
        return self.inner.get_field_mapping(fields=fields, index=index, params=params, headers=headers)


class Mapped:
    """A client whose `indices.get_field_mapping` answers as `Indices` says."""

    def __init__(self, answer: Mapping[str, Any], *, error: Exception | None = None):
        self.indices = Indices(answer, error)


class AsyncMapped:
    """`Mapped` behind an async `get_field_mapping`."""

    def __init__(self, answer: Mapping[str, Any], *, error: Exception | None = None):
        self.indices = AsyncIndices(Indices(answer, error))


def conforming(
    sync: OpenSearch, asynchronous: AsyncOpenSearch, elastic: Elasticsearch, async_elastic: AsyncElasticsearch
):
    """Never called: basedpyright checks that both libraries' clients fit `VectorMappingClient` and
    `AsyncVectorMappingClient`, so that a protocol asking for an argument a real `get_field_mapping` does not declare
    fails here, not in an adopter's type check."""
    searched = vector_table()
    return (
        searched.check_vector_search_sync(sync),
        searched.check_vector_search(asynchronous),
        searched.check_vector_search_sync(elastic),
        searched.check_vector_search(async_elastic),
    )


def check(answer: Mapping[str, Any], *, distance: str = 'cosine', **options: Any) -> bool:
    searched = vector_table(vector={'distance': distance})
    return searched.check_vector_search_sync(cast('Any', Mapped(answer, **options)))


FITTING = mappings({'docs-1': knn_mapping()})


@pytest.mark.parametrize(
    ('distance', 'answer'),
    [
        pytest.param('cosine', FITTING, id='the-space-in-the-method'),
        pytest.param('cosine', mappings({'docs-1': knn_mapping(top=True)}), id='the-space-at-the-top-level'),
        pytest.param('l2', mappings({'docs-1': knn_mapping(space='l2')}), id='l2'),
        pytest.param('inner_product', mappings({'docs-1': knn_mapping(space='innerproduct')}), id='inner_product'),
        pytest.param('cosine', mappings({'docs-1': knn_mapping(engine='faiss')}), id='faiss'),
        pytest.param('cosine', mappings({'docs-1': knn_mapping(data_type='float')}), id='data_type-float'),
        pytest.param('cosine', mappings({'docs-1': knn_mapping(), 'docs-2': knn_mapping()}), id='two-indices'),
    ],
)
async def test_a_fitting_mapping_is_read_with_one_call_and_returns_true(
    distance: str, answer: dict[str, Any], caplog: pytest.LogCaptureFixture
):
    """PRD-D25: one `get_field_mapping` call on the table's index for the vector field reads its mapping, on
    OpenSearch without its defaults (they report no space for a field mapped without one, measured); a `knn_vector` of the declared dimensions, of floats, on Lucene or Faiss, in the space the declared
    distance names (`cosinesimil`, `l2`, `innerproduct`; in the method or at the field's top level), in every index,
    returns True through both checks and logs nothing. Catches a fitting mapping refused (the space read from one
    place only, a distance's name compared with the engine's, Faiss taken for nmslib, an explicit `float` taken for
    another type), a check that asks for more than the vector field, and one that asks OpenSearch for its defaults,
    whose `undefined` values a recorded answer below shows."""
    searched = vector_table(vector={'distance': distance})
    client, async_client = Mapped(answer), AsyncMapped(answer)
    caplog.set_level(logging.DEBUG, logger='datatables_backend')
    assert searched.check_vector_search_sync(cast('Any', client)) is True
    assert await searched.check_vector_search(cast('Any', async_client)) is True
    assert client.indices.asked == async_client.indices.inner.asked == [('docs', [FIELD])]
    assert client.indices.defaults == async_client.indices.inner.defaults == [None]
    assert caplog.records == []


@pytest.mark.parametrize(
    ('distance', 'answer', 'named'),
    [
        pytest.param('cosine', {}, ('no index matches',), id='no-index-matches'),
        pytest.param('cosine', mappings({'docs-2': None}), ('docs-2', 'knn_vector'), id='not-mapped'),
        pytest.param('cosine', mappings({'docs-1': {'type': 'float'}}), ('float', 'knn_vector'), id='no-knn-vector'),
        pytest.param('cosine', mappings({'docs-1': knn_mapping(4)}), ('4', 'dimension'), id='other-dimensions'),
        pytest.param('cosine', mappings({'docs-1': knn_mapping(data_type='byte')}), ('byte', 'float'), id='byte'),
        pytest.param('cosine', mappings({'docs-1': knn_mapping(data_type='binary')}), ('binary', 'float'), id='binary'),
        pytest.param('cosine', mappings({'docs-1': knn_mapping(engine='nmslib')}), ('nmslib',), id='nmslib'),
        pytest.param('cosine', mappings({'docs-1': knn_mapping(space='l2')}), ("distance='l2'",), id='l2-under-cosine'),
        pytest.param(
            'cosine',
            mappings({'docs-1': knn_mapping(space='innerproduct', top=True)}),
            ("distance='inner_product'",),
            id='innerproduct-under-cosine',
        ),
        pytest.param('l2', FITTING, ("distance='cosine'",), id='cosinesimil-under-l2'),
        pytest.param(
            'cosine', mappings({'docs-1': knn_mapping(space='l1')}), ('l1', 'cosinesimil, l2 or innerproduct'), id='l1'
        ),
        pytest.param(
            'cosine',
            mappings({'docs-1': knn_mapping(), 'docs-2': knn_mapping(space='l2')}),
            ('docs-1', 'docs-2'),
            id='mapped-two-ways',
        ),
    ],
)
def test_each_finding_is_a_schema_error_naming_the_declaration_that_fits(
    distance: str, answer: dict[str, Any], named: tuple[str, ...]
):
    """PRD-D25: through both checks, each finding by which a request would raise or the mapping contradicts the
    declaration raises `SchemaError` that names it and what fits: an `index` that matches no index, a field an index
    does not map, a field that is no `knn_vector`, other dimensions, a `data_type` other than `float`, the `nmslib`
    engine (which refuses a filter inside the knn query), another space than `distance` names (with the `distance=`
    that fits), and a field mapped two ways across the indices. Catches a finding passed as a fit (a `distance` the
    mapping contradicts goes unnoticed otherwise: no request names it), and a message without the fix."""
    searched = vector_table(vector={'distance': distance})
    for raising in (
        lambda: searched.check_vector_search_sync(cast('Any', Mapped(answer))),
        lambda: asyncio.run(searched.check_vector_search(cast('Any', AsyncMapped(answer)))),
    ):
        with pytest.raises(SchemaError) as raised:
            raising()
        message = str(raised.value)
        assert [name for name in named if name.lower() not in message.lower()] == [], message


def test_every_finding_is_listed_in_one_schema_error():
    """PRD-D25: the adopter fixes the declaration once: other dimensions, another space and the `nmslib` engine are
    one `SchemaError` that names all three. Catches a check that stops at the first finding."""
    with pytest.raises(SchemaError) as raised:
        check(mappings({'docs-1': knn_mapping(4, space='l2', engine='nmslib')}))
    message = str(raised.value)
    assert ['4' in message, "distance='l2'" in message, 'nmslib' in message] == [True, True, True], message


#: opensearch-py's 403, whose reason holds the user's name
REFUSAL = AuthorizationException(
    403,
    'security_exception',
    {'error': {'type': 'security_exception', 'reason': 'no permissions for [indices:admin/mappings/fields/get] and '
               'User [name=secret-user, backend_roles=[], requestedTenant=null]'}, 'status': 403},
)  # fmt: skip


async def test_a_refused_call_returns_false_and_logs_one_warning_naming_the_index(caplog: pytest.LogCaptureFixture):
    """PRD-D25: a 403 of `get_field_mapping` does not fail start-up: each check returns False and logs one WARNING
    `datatables_vector_search_check` that names the index, never the server's reason, which holds the user's name.
    Catches the refusal raised, swallowed without a word, or logged with the user's name."""
    searched = vector_table(index='vector-docs-alias')
    caplog.set_level(logging.DEBUG, logger='datatables_backend')
    assert searched.check_vector_search_sync(cast('Any', Mapped({}, error=REFUSAL))) is False
    assert await searched.check_vector_search(cast('Any', AsyncMapped({}, error=REFUSAL))) is False
    assert [(record.levelname, record.getMessage().split(':')[0]) for record in caplog.records] == [
        ('WARNING', 'datatables_vector_search_check')
    ] * 2
    for record in caplog.records:
        assert 'vector-docs-alias' in record.getMessage(), record.getMessage()
        assert 'secret-user' not in repr(vars(record))


#: A `knn_vector` as OpenSearch 3.10.0 answers `get_field_mapping` with `include_defaults` (CI, PR #597's first run):
#: the keys and values of its answer for a field mapped by its length alone, which add `undefined` for the unset
#: top-level space and engine and spell the data type `FLOAT`, here with a declared method in place of its `null`
DEFAULTS_3_10 = {
    'type': 'knn_vector',
    'store': False,
    'doc_values': False,
    'dimension': 3,
    'data_type': 'FLOAT',
    'meta': {},
    'method': {'name': 'hnsw', 'engine': 'lucene', 'space_type': 'cosinesimil', 'parameters': {}},
    'model_id': None,
    'mode': None,
    'compression_level': '',
    'space_type': 'undefined',
    'engine': 'undefined',
    'ignore_malformed': False,
}


def test_a_mapping_read_with_its_defaults_is_read_past_their_undefined_values(caplog: pytest.LogCaptureFixture):
    """PRD-D25: a `knn_vector` mapping as OpenSearch 3.10.0 answers it with its defaults fits by its method's space,
    and one mapped by its length alone (`method` null, space `undefined`) reports no space: False and one WARNING, no
    crash. Catches `undefined` read as a space (a finding naming it), `FLOAT` read as another data type, and a null
    method read as a mapping."""
    caplog.set_level(logging.DEBUG, logger='datatables_backend')
    assert check(mappings({'docs-1': DEFAULTS_3_10})) is True
    assert caplog.records == []
    bare = DEFAULTS_3_10 | {'method': None}
    assert check(mappings({'docs-1': bare})) is False
    [record] = caplog.records
    assert 'distance' in record.getMessage(), record.getMessage()


def test_a_mapping_that_reports_no_space_returns_false_and_warns_that_distance_is_not_checked(
    caplog: pytest.LogCaptureFixture,
):
    """PRD-D25: an older index sets the space as `index.knn.space_type`, so its field mapping names none: the check
    returns False and logs one WARNING `datatables_vector_search_check` that `distance` is not checked. Catches a
    missing space taken for a fit, or for a mismatch."""
    caplog.set_level(logging.DEBUG, logger='datatables_backend')
    assert check(mappings({'docs-1': knn_mapping(space=None)})) is False
    [record] = caplog.records
    assert (record.levelname, record.getMessage().split(':')[0]) == ('WARNING', 'datatables_vector_search_check')
    assert 'distance' in record.getMessage(), record.getMessage()


def test_a_mapping_of_a_trained_model_returns_false_and_warns_that_dimensions_is_not_checked(
    caplog: pytest.LogCaptureFixture,
):
    """PRD-D25: a `knn_vector` mapped by a trained model (`model_id`) holds no `dimension` of its own: the check
    returns False and logs one WARNING `datatables_vector_search_check` that `dimensions` is not checked. Catches the
    missing dimension raised as other dimensions, whose fix would read `dimensions=None`."""
    caplog.set_level(logging.DEBUG, logger='datatables_backend')
    model = {key: value for key, value in knn_mapping().items() if key != 'dimension'} | {'model_id': 'trained'}
    assert check(mappings({'docs-1': model})) is False
    [record] = caplog.records
    assert (record.levelname, record.getMessage().split(':')[0]) == ('WARNING', 'datatables_vector_search_check')
    assert 'dimensions' in record.getMessage(), record.getMessage()


async def test_the_check_of_a_table_without_vector_search_raises_type_error_before_any_call():
    """PRD-D25: a table that declares no vector field has nothing to check: both checks raise `TypeError` naming
    `vector_search`, and ask nothing. Catches a check that returns True for a table that cannot search by meaning."""
    client, async_client = Mapped(FITTING), AsyncMapped(FITTING)
    with pytest.raises(TypeError, match='vector_search'):
        plain_table().check_vector_search_sync(cast('Any', client))
    with pytest.raises(TypeError, match='vector_search'):
        await plain_table().check_vector_search(cast('Any', async_client))
    assert client.indices.asked == async_client.indices.inner.asked == []


def test_any_other_failure_of_the_check_raises_as_it_comes():
    """PRD-D25: only a refusal (403) means "not checked"; a missing index or a cluster out of reach would otherwise be
    reported as a declaration that fits or one that is not checked."""
    with pytest.raises(NotFoundError):
        check(FITTING, error=NotFoundError(404, 'index_not_found_exception', {'status': 404}))


# -- Elasticsearch (PRD-D25, PRD-F49, PRD-C21, #578) ------------------------------------------------------------------

#: An address no client reaches: every call of the Elasticsearch clients below is answered by a stand-in
UNREACHABLE = 'http://127.0.0.1:9'
#: The most candidates Elasticsearch takes in a knn search (decision 029); it refuses fewer than `k` too
MAX_CANDIDATES = 10_000


def elastic_knn(body: Mapping[str, Any]) -> Mapping[str, Any]:
    """A top-level `knn` search's one clause, on the declared field, with the `num_candidates` Elasticsearch takes."""
    spec = body['knn']
    assert isinstance(spec, Mapping), f'one knn clause, not a list of them: {spec}'
    spec = cast('Mapping[str, Any]', spec)
    assert spec['field'] == FIELD, spec
    assert spec['k'] <= spec['num_candidates'] <= MAX_CANDIDATES, f'Elasticsearch refuses this knn search: {spec}'
    return spec


class ElasticCluster(Cluster):
    """`Cluster` as Elasticsearch answers (decision 029): a draw is a search with a top-level `knn` {field,
    query_vector, k, num_candidates, filter}, answered with the `k` nearest documents its filter (one query or a list)
    leaves, sorted as the body asks, at most `size` of them, and `hits.total` `k` when a total is tracked. What
    Elasticsearch refuses or answers otherwise fails the test that sends it: OpenSearch's query-level `knn` (no such
    query there), a `query` beside the top-level `knn` (whose matches Elasticsearch adds to the hits), a
    `num_candidates` below `k` or above 10,000, and a `_count` of a knn search."""

    def search(self, *, index: str, body: Mapping[str, Any]) -> Mapping[str, Any]:
        if 'knn' not in body:
            assert 'knn' not in body['query'], f'Elasticsearch has no OpenSearch knn query: {body["query"]}'
            return Cluster.search(self, index=index, body=body)
        assert index == 'docs'
        json.dumps(body)
        self.searches.append(body)
        assert 'query' not in body, f'a query beside the knn search adds its own matches on Elasticsearch: {body}'
        spec = elastic_knn(body)
        filters = listed(spec.get('filter', []))
        pool = [
            document
            for document in self.documents
            if document.score is not None and all(matches(clause, document) for clause in filters)
        ]
        kept = sorted_by(pool, body.get('sort', ['_score']))[: spec['k']]
        aggregations = aggregations_of(body)
        if aggregations:
            return answer([], None, aggregations=aggregated(aggregations, kept))
        hits = [hit(document, source=body.get('_source') is not False) for document in kept[: body.get('size', 10)]]
        return answer(hits, None if body.get('track_total_hits') is False else spec['k'])

    def count(self, *, index: str, body: Mapping[str, Any]) -> Mapping[str, Any]:
        assert 'knn' not in body and 'knn' not in body['query'], f'a _count of a knn search counts k: {body}'
        return Cluster.count(self, index=index, body=body)


class AsyncElasticCluster(ElasticCluster):
    async def search(self, *, index: str, body: Mapping[str, Any]) -> Mapping[str, Any]:  # type: ignore[override]
        return ElasticCluster.search(self, index=index, body=body)

    async def count(self, *, index: str, body: Mapping[str, Any]) -> Mapping[str, Any]:  # type: ignore[override]
        return ElasticCluster.count(self, index=index, body=body)


async def elastic_fetched(
    searched: SearchTable, params: DTParams, through: str, documents: Sequence[Stored] = DOCUMENTS, **keywords: Any
) -> tuple[DTResponse, ElasticCluster]:
    """The answer of `fetch_sync` (``through`` 'sync') or `fetch` with elasticsearch-py's client of that kind, whose
    `search` and `count` an `ElasticCluster` of ``documents`` answers, and that stand-in."""
    if through == 'sync':
        recorded = ElasticCluster(documents)
        client = Elasticsearch(UNREACHABLE)
        vars(client).update(search=recorded.search, count=recorded.count)
        try:
            return searched.fetch_sync(params, client, **keywords), recorded
        finally:
            client.close()
    async_recorded = AsyncElasticCluster(documents)
    async_client = AsyncElasticsearch(UNREACHABLE)
    vars(async_client).update(search=async_recorded.search, count=async_recorded.count)
    try:
        return await searched.fetch(params, async_client, **keywords), async_recorded
    finally:
        await async_client.close()


def elastic_draws(client: Cluster) -> list[Mapping[str, Any]]:
    """The top-level knn searches, in the order sent."""
    return [body for body in client.searches if 'knn' in body]


def knn_filters(spec: Mapping[str, Any]) -> list[str]:
    """The clauses of a top-level knn clause's `filter`, one query or a list, as `conjuncts` reads them."""
    return conjuncts({'bool': {'filter': listed(spec.get('filter', []))}})


@THROUGH
async def test_on_elasticsearch_the_draw_is_one_top_level_knn_search_and_records_filtered_its_hits(through: str):
    """PRD-D25, PRD-F49, PRD-C21, decision 029: with elasticsearch-py's client the draw takes Elasticsearch's form:
    one search whose top-level `knn` names the field, the app's numbers as floats in `query_vector`, `k` = `top_k`,
    `num_candidates` 100 and as `filter` exactly the clauses the request's query holds without a vector (the base
    filter, the scope, the search for `red`), beside `size` `top_k`, the score then the key as the sort, no `_source`
    and no total; the page finds the 3 hits again by `_id` under the same filters, and `recordsFiltered` is those 3
    hits, not the `k` (4) Elasticsearch reports as `hits.total`. Catches OpenSearch's query-level knn sent to
    Elasticsearch (refused there), the filters sent as a `query` beside the knn (whose matches Elasticsearch adds to the
    hits) or dropped, no `num_candidates` (Elasticsearch's own default, 1.5 times k, below the measured recall), and
    `hits.total` read as the filtered count."""
    params = request(*NAMES, search={'value': 'red'})
    response, client = await elastic_fetched(vector_table(), params, through, scope=SCOPE, **nearest(QUERY))
    assert row_keys(response) == ['k3', 'k4', 'k1']
    assert (response.recordsTotal, response.recordsFiltered) == (6, 3)
    [draw] = elastic_draws(client)
    spec = elastic_knn(draw)
    assert sorted(spec) == ['field', 'filter', 'k', 'num_candidates', 'query_vector']
    assert (list(spec['query_vector']), spec['k'], spec['num_candidates']) == (QUERY_FLOATS, 4, 100)
    assert knn_filters(spec) == conjuncts(plain_page(params, scope=SCOPE)['query'])
    assert (draw['size'], draw['_source'], draw['track_total_hits']) == (4, False, False)
    assert sort_fields(draw['sort']) == [('_score', 'desc'), ('id', 'asc')]
    [page] = [body for body in client.searches if 'knn' not in body and not aggregations_of(body)]
    found, filters = split_ids(page['query'])
    assert found == ['doc-1', 'doc-3', 'doc-4']
    assert filters == knn_filters(spec)


@pytest.mark.parametrize(
    ('top_k', 'candidates'),
    [
        pytest.param(10, 100, id='at-least-100'),
        pytest.param(51, 102, id='twice-top_k-just-past-the-floor'),
        pytest.param(300, 600, id='twice-top_k'),
        pytest.param(1000, 2000, id='the-largest-top_k'),
    ],
)
def test_on_elasticsearch_num_candidates_is_twice_top_k_and_at_least_100(top_k: int, candidates: int):
    """PRD-C21: Elasticsearch considers `min(max(2 * top_k, 100), 10,000)` candidates: 100 for a `top_k` up to 50,
    twice `top_k` above it, up to 2,000 at the largest `top_k` (1,000), so the cap of 10,000 is never reached by a
    `top_k` the declaration takes and is not tested. Under no filter at all the knn clause is exactly the field, the
    vector, `k` and `num_candidates`, with no `filter`. Catches the floor or the factor off (1.5 times k, Elasticsearch's
    default, or the floor taken for a ceiling), `num_candidates` below `k` (refused), and an empty filter sent."""
    response, client = asyncio.run(
        elastic_fetched(
            vector_table(vector={'top_k': top_k}, base_filter=None), request(*NAMES), 'sync', **nearest(QUERY)
        )
    )
    assert response.error is None, response.error
    [draw] = elastic_draws(client)
    assert dict(draw['knn']) == {'field': FIELD, 'query_vector': QUERY_FLOATS, 'k': top_k, 'num_candidates': candidates}
    assert draw['size'] == top_k


@THROUGH
async def test_on_elasticsearch_the_last_panes_own_draw_is_a_top_level_knn_search_too(through: str):
    """PRD-R8, PRD-D25: the pane `searchPanesLast` names takes its own draw, without its own selection, and on
    Elasticsearch that draw has Elasticsearch's form too: two top-level knn searches, the rows the 3 nearest red
    documents and the counts those of OpenSearch's test of the same request. Catches the pane's draw left in
    OpenSearch's form (refused by Elasticsearch: the request fails at the pane), and its filter keeping the selection
    (blue 0)."""
    params = request(*NAMES, searchPanes={'team': ['red']}, searchPanesLast='team', **CASCADE)
    response, client = await elastic_fetched(
        vector_table(vector={'top_k': 3}), params, through, PANE_DOCUMENTS, **nearest(QUERY)
    )
    assert row_keys(response) == ['k1', 'k3', 'k4']
    assert pane_counts(response) == {
        'team': {'blue': (2, 1), 'green': (1, 0), 'red': (3, 2)},
        'active': {'false': (2, 1), 'true': (4, 2)},
    }
    without, own = sorted((knn_filters(elastic_knn(draw)) for draw in elastic_draws(client)), key=len)
    assert [clause for clause in without if clause not in own] == []
    assert len([clause for clause in own if clause not in without]) == 1  # the selection of team `red`


def dense_mapping(dims: int = 3, *, similarity: str | None = 'cosine', **extra: Any) -> dict[str, Any]:
    """A `dense_vector` field's mapping as Elasticsearch's `get_field_mapping` answers it with its defaults: indexed,
    of floats, quantized by `bbq_hnsw`, under ``similarity`` (None: none reported)."""
    mapping: dict[str, Any] = {
        'type': 'dense_vector',
        'dims': dims,
        'index': True,
        'element_type': 'float',
        'index_options': {'type': 'bbq_hnsw', 'm': 16, 'ef_construction': 100, 'rescore_vector': {'oversample': 3.0}},
    }
    if similarity is not None:
        mapping['similarity'] = similarity
    return mapping | extra


@dataclass
class ElasticIndices(Indices):
    """`Indices` with elasticsearch-py's signature of `get_field_mapping`, which declares `include_defaults`; it keeps
    that keyword in ``defaults``."""

    def get_field_mapping(  # type: ignore[override]
        self, *, fields: Any, index: Any = None, include_defaults: Any = None
    ) -> Any:
        return self.answered(index, fields, include_defaults)


@dataclass
class AsyncElasticIndices:
    """`ElasticIndices` behind an async `get_field_mapping`."""

    inner: ElasticIndices

    async def get_field_mapping(self, *, fields: Any, index: Any = None, include_defaults: Any = None) -> Any:
        return self.inner.get_field_mapping(fields=fields, index=index, include_defaults=include_defaults)


def elastic_check_sync(
    searched: SearchTable, answer: Mapping[str, Any], error: Exception | None = None
) -> tuple[bool, ElasticIndices]:
    """`check_vector_search_sync` with elasticsearch-py's client, whose `indices` answers ``answer`` as Elasticsearch
    does (an `ObjectApiResponse`) or raises ``error``, and that `indices`."""
    indices = ElasticIndices(elastic_answer(answer), error)
    client = Elasticsearch(UNREACHABLE)
    vars(client)['indices'] = indices
    try:
        return searched.check_vector_search_sync(client), indices
    finally:
        client.close()


async def elastic_check(
    searched: SearchTable, answer: Mapping[str, Any], error: Exception | None = None
) -> tuple[bool, ElasticIndices]:
    """`elastic_check_sync` through `check_vector_search` with the async client."""
    indices = ElasticIndices(elastic_answer(answer), error)
    client = AsyncElasticsearch(UNREACHABLE)
    vars(client)['indices'] = AsyncElasticIndices(indices)
    try:
        return await searched.check_vector_search(client), indices
    finally:
        await client.close()


@pytest.mark.parametrize(
    ('distance', 'answer'),
    [
        pytest.param('cosine', mappings({'docs-1': dense_mapping()}), id='cosine'),
        pytest.param('l2', mappings({'docs-1': dense_mapping(similarity='l2_norm')}), id='l2_norm'),
        pytest.param(
            'inner_product',
            mappings({'docs-1': dense_mapping(similarity='max_inner_product')}),
            id='max_inner_product',
        ),
        pytest.param('inner_product', mappings({'docs-1': dense_mapping(similarity='dot_product')}), id='dot_product'),
        pytest.param('cosine', mappings({'docs-1': dense_mapping(element_type='bfloat16')}), id='bfloat16'),
        pytest.param('cosine', mappings({'docs-1': dense_mapping(), 'docs-2': dense_mapping()}), id='two-indices'),
    ],
)
async def test_on_elasticsearch_a_fitting_dense_vector_returns_true_asked_with_its_defaults(
    distance: str, answer: dict[str, Any], caplog: pytest.LogCaptureFixture
):
    """PRD-D25, PRD-F49: with elasticsearch-py's client the check reads the field with one `get_field_mapping` call,
    passing `include_defaults=True` (the keyword its signature declares); an indexed `dense_vector` of the declared
    `dims`, of floats (`float`, or `bfloat16`, floats of less precision), under the similarity the distance names
    (`cosine`, `l2_norm`, and `max_inner_product` or `dot_product` for `'inner_product'`), whatever its
    quantization, in every index, returns True through both checks and logs nothing: `dot_product`'s unit length is
    Elasticsearch's to refuse, so it is no warning. Catches a `dense_vector` judged as a `knn_vector` (no knn_vector,
    or `dims` read as no dimension), one of the two inner-product similarities refused, `bfloat16` taken for bytes,
    a warning for `dot_product`, and the defaults not asked for (a similarity Elasticsearch sets by default is then
    not reported)."""
    searched = vector_table(vector={'distance': distance})
    caplog.set_level(logging.DEBUG, logger='datatables_backend')
    synced, indices = elastic_check_sync(searched, answer)
    asynced, async_indices = await elastic_check(searched, answer)
    assert (synced, asynced) == (True, True)
    assert indices.asked == async_indices.asked == [('docs', [FIELD])]
    assert indices.defaults == async_indices.defaults == [True]
    assert caplog.records == []


@pytest.mark.parametrize(
    ('distance', 'answer', 'named'),
    [
        # One index alone, so that no finding of a field mapped two ways names `dense_vector` for it
        pytest.param('cosine', mappings({'docs-1': None}), ('docs-1', 'dense_vector'), id='not-mapped'),
        pytest.param(
            'cosine', mappings({'docs-1': {'type': 'float'}}), ('float', 'dense_vector'), id='no-dense-vector'
        ),
        pytest.param('cosine', mappings({'docs-1': dense_mapping(4)}), ('dimensions=4',), id='other-dims'),
        pytest.param('cosine', mappings({'docs-1': dense_mapping(element_type='byte')}), ('byte', 'float'), id='byte'),
        pytest.param('cosine', mappings({'docs-1': dense_mapping(element_type='bit')}), ('bit', 'float'), id='bit'),
        pytest.param('cosine', mappings({'docs-1': dense_mapping(index=False)}), ('index', 'true'), id='index-false'),
        pytest.param(
            'cosine', mappings({'docs-1': dense_mapping(similarity='l2_norm')}), ("distance='l2'",), id='l2_norm'
        ),
        pytest.param(
            'cosine',
            mappings({'docs-1': dense_mapping(similarity='max_inner_product')}),
            ("distance='inner_product'",),
            id='max_inner_product',
        ),
        pytest.param(
            'cosine',
            mappings({'docs-1': dense_mapping(similarity='dot_product')}),
            ("distance='inner_product'",),
            id='dot_product',
        ),
        pytest.param('inner_product', mappings({'docs-1': dense_mapping()}), ("distance='cosine'",), id='cosine'),
        pytest.param(
            'inner_product',
            mappings(
                {
                    'docs-1': dense_mapping(similarity='max_inner_product'),
                    'docs-2': dense_mapping(similarity='dot_product'),
                }
            ),
            ('docs-1', 'docs-2'),
            id='mapped-two-ways',
        ),
    ],
)
async def test_on_elasticsearch_each_dense_vector_finding_is_a_schema_error_naming_the_declaration_that_fits(
    distance: str, answer: dict[str, Any], named: tuple[str, ...]
):
    """PRD-D25: with elasticsearch-py's client, through both checks, each finding raises `SchemaError` naming it and
    what fits: a field an index does not map or that is no `dense_vector`, other `dims` (`dimensions=4`), an
    `element_type` of `byte` or `bit`, a field mapped `index: false` (no knn search reaches it), another similarity
    than `distance` names (with the `distance=` that fits), and a field mapped two ways: the two inner-product
    similarities each fit `'inner_product'`, but scored apart across two indices their hits do not merge, so that
    case holds no other finding. Catches a finding passed as a fit, an OpenSearch fix named to an Elasticsearch user
    (map it as a knn_vector), and a message without the fix."""
    searched = vector_table(vector={'distance': distance})
    with pytest.raises(SchemaError) as raised:
        elastic_check_sync(searched, answer)
    with pytest.raises(SchemaError) as async_raised:
        await elastic_check(searched, answer)
    for each in (raised, async_raised):
        message = str(each.value)
        assert [name for name in named if name.lower() not in message.lower()] == [], message


def test_on_elasticsearch_a_mapping_that_reports_no_similarity_returns_false_and_warns_that_distance_is_not_checked(
    caplog: pytest.LogCaptureFixture,
):
    """PRD-D25: a `dense_vector` whose mapping reports no similarity leaves `distance` unchecked: the check returns
    False and logs one WARNING `datatables_vector_search_check` that `distance` is not checked. Catches the missing
    similarity taken for a fit, or for a mismatch."""
    caplog.set_level(logging.DEBUG, logger='datatables_backend')
    result, _ = elastic_check_sync(vector_table(), mappings({'docs-1': dense_mapping(similarity=None)}))
    assert result is False
    [record] = caplog.records
    assert (record.levelname, record.getMessage().split(':')[0]) == ('WARNING', 'datatables_vector_search_check')
    assert 'distance' in record.getMessage(), record.getMessage()


async def test_on_elasticsearch_a_refused_call_returns_false_and_warns_naming_view_index_metadata(
    caplog: pytest.LogCaptureFixture,
):
    """PRD-D25: elasticsearch-py's 403 (its own `AuthorizationException`, which carries no `x-elastic-product` header)
    returns False through both checks and logs one WARNING `datatables_vector_search_check` each, naming the index
    and the privilege Elasticsearch asks for, `view_index_metadata`, not OpenSearch's action name, which no
    Elasticsearch role holds, and never the server's reason, which holds the user's name. Catches the refusal raised,
    and a warning that sends the adopter after a privilege Elasticsearch does not have."""
    meta = elastic_answer({}, product=None).meta
    reason = {'type': 'security_exception', 'reason': 'action [indices:admin/mappings/fields/get] is unauthorized for '
              'user [secret-user]'}  # fmt: skip
    refusal = ElasticAuthorizationException(
        'security_exception',
        ApiResponseMeta(403, '1.1', meta.headers, 0.0, meta.node),
        {'error': reason, 'status': 403},
    )
    searched = vector_table(index='vector-docs-alias')
    caplog.set_level(logging.DEBUG, logger='datatables_backend')
    synced, _ = elastic_check_sync(searched, {}, refusal)
    asynced, _ = await elastic_check(searched, {}, refusal)
    assert (synced, asynced) == (False, False)
    assert [(record.levelname, record.getMessage().split(':')[0]) for record in caplog.records] == [
        ('WARNING', 'datatables_vector_search_check')
    ] * 2
    for record in caplog.records:
        message = record.getMessage()
        assert ['vector-docs-alias' in message, 'view_index_metadata' in message] == [True, True], message
        assert 'indices:admin/mappings/fields/get' not in message, message
        assert 'secret-user' not in repr(vars(record))
