"""Search by meaning on the OpenSearch backend through the public API (PRD-D25, PRD-F49, PRD-F50, PRD-O10, PRD-O11,
PRD-C11, PRD-C21, PRD-R8, #577, #599).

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
pane's own draw, the `dense_vector` findings). Last, a query text's half fused with the nearest documents (#599): the
stand-in's `match` query matches a field that holds the text and scores it by the text's position (`text_score`), so
that the fused orders are reckoned by hand. Last, nested vectors (PRD-D26, #601): `NestedCluster` holds the same
documents' vectors in the nested field `chunks`, answering as spike #601 measured, so that a nested table is compared
with a flat one request by request, and the check against recorded answers of the client's `field_caps`. What the cluster
makes of the bodies is tested in tests/test_opensearch_live.py.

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
from pathlib import Path
import re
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
from opensearchpy.exceptions import TransportError
import pytest

from datatables_backend import Column
from datatables_backend import DTParams
from datatables_backend import DTResponse
from datatables_backend import FullTextSearch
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
from .conftest import words_search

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
    field: str = FIELD,
    **options: Any,
) -> SearchTable:
    """`COLUMNS` on ``index`` declaring the vector field ``field`` (`embedding`) of 3 dimensions, `top_k` 4 unless
    ``vector`` says otherwise, under PUBLISHED unless ``options`` give another base filter."""
    options.setdefault('base_filter', PUBLISHED)
    declared: dict[str, Any] = {'top_k': 4, **(vector or {})}
    return SearchTable(
        index, COLUMNS, unique_key=unique_key, vector_search=VectorSearch(field, 3, **declared), **options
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


def match_position(spec: Mapping[str, Any], document: Stored) -> int | None:
    """Where the stand-in's `match` query finds its text in the field, counted from 0; None where it does not. The
    stand-in reads no words: a `match` is the text inside the field's value, so that each order is reckoned by hand."""
    [(name, text)] = spec.items()
    value = held(document, name)
    if not isinstance(value, str) or text not in value:
        return None
    return value.index(text)


#: The queries `Cluster` evaluates, by kind; any other fails the test that sends it
EVALUATED: dict[str, Callable[[Mapping[str, Any], Stored], bool]] = {
    'match_all': lambda _spec, _document: True,
    'bool': bool_matches,
    'ids': lambda spec, document: document.doc_id in spec['values'],
    'exists': lambda spec, document: held(document, spec['field']) is not None,
    'term': term_matches,
    'terms': terms_matches,
    'wildcard': wildcard_matches,
    'match': lambda spec, document: match_position(spec, document) is not None,
}


def matches(query: Mapping[str, Any], document: Stored) -> bool:
    [(kind, spec)] = query.items()
    assert kind in EVALUATED, f'Cluster evaluates no {kind} query: {query}'
    return EVALUATED[kind](spec, document)


def text_score(query: Mapping[str, Any], document: Stored) -> Fraction:
    """The `_score` a search that is no knn search gives a document it matches: a `match` scores 1/(1 + its position),
    the nearer the field's start the higher; a `bool` the sum of its `must` and its matching `should` clauses, its
    `filter` and `must_not` scoring nothing, as OpenSearch's do; every other query nothing."""
    [(kind, spec)] = query.items()
    if kind == 'match':
        position = match_position(spec, document)
        return Fraction(0) if position is None else Fraction(1, 1 + position)
    if kind != 'bool':
        return Fraction(0)
    scoring = [*listed(spec.get('must', [])), *(c for c in listed(spec.get('should', [])) if matches(c, document))]
    return sum((text_score(clause, document) for clause in scoring), Fraction(0))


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


def sorted_by(
    documents: Sequence[Stored], sort: Sequence[object], score: Callable[[Stored], object] = lambda each: each.score
) -> list[Stored]:
    """``documents`` in the order ``sort`` asks, a missing value lowest, `_score` read by ``score`` (the knn score
    unless it says otherwise); with no sort, as stored."""
    ordered = list(documents)
    for name, order in reversed(sort_fields(sort)):

        def value(document: Stored, name: str = name) -> tuple[bool, Any]:
            found = score(document) if name == '_score' else held(document, name)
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
        ordered = sorted_by(found, body.get('sort', []), lambda document: text_score(body['query'], document))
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


def is_text_half(body: Mapping[str, Any]) -> bool:
    """Whether a search is a query text's half (PRD-F50): a `bool` whose `must` holds a `match`, the app's query of the
    fusion tests, which nothing else the backend sends holds."""
    inner = body.get('query', {}).get('bool')
    return isinstance(inner, Mapping) and any('match' in clause for clause in listed(inner.get('must', [])))


def text_halves(client: Cluster) -> list[Mapping[str, Any]]:
    """The searches of a query text's matches, in the order sent."""
    return [body for body in client.searches if is_text_half(body)]


def pages(client: Cluster) -> list[Mapping[str, Any]]:
    """The searches that read rows: neither a draw, nor a text half, nor a search of aggregations."""
    return [
        body
        for body in client.searches
        if 'knn' not in body['query'] and not aggregations_of(body) and not is_text_half(body)
    ]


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
        # #602: the engines' rows carry no distance in this release
        pytest.param({'distance_column': 'distance'}, {}, ('distance_column',), id='distance_column'),
    ],
)
def test_a_vector_declaration_the_search_engine_cannot_answer_raises_value_error_when_the_table_is_built(
    declared: dict[str, Any], options: dict[str, Any], named: tuple[str, ...]
):
    """PRD-D25: on `SearchTable` a set `max_exact_rows` or `extension_schema`, `vector_type='halfvec'`, a `top_k`
    above the table's `max_result_window`, the `field` `_id` and a `distance_column` (#602) raise `ValueError` when
    the table is built, naming what to change: the engines have no exact side, no extension, no half precision and no
    distance column in this release, a draw past the window fails on the cluster, and `_id` is no vector field. Catches
    a declaration taken and ignored (a `max_exact_rows` that promises exact rows the engine does not give, a distance
    column whose field no row carries) and one left to fail at the first request."""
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


def object_paths(mapping: Mapping[str, Any], prefix: str = '') -> list[str]:
    """The paths of the object fields (those holding `properties`) in ``mapping``."""
    found: list[str] = []
    for name, node in mapping.get('properties', {}).items():
        if 'properties' in node:
            found.extend([f'{prefix}{name}', *object_paths(node, f'{prefix}{name}.')])
    return found


def field_caps_of(tree: Mapping[str, Any], fields: Sequence[str]) -> dict[str, Any]:
    """The `field_caps` answer (`include_unmapped`) for the patterns among ``fields`` (`chunks*`) of the indices whose mappings ``tree`` holds by
    index, as `get_mapping` would give them: a field's type `nested`, or `object` for an object without a `type`, or
    `unmapped`; an entry by type lists its `indices` only when the indices differ, as the engines answer (MEASURED on
    OpenSearch 3.10.0 and 2.19.7, Elasticsearch 9.5.7 and 8.19.26, #601's spike)."""
    indices = sorted(tree)
    answer: dict[str, Any] = {}
    # an object field is answered only under a pattern (MEASURED on OpenSearch 3.10.0, #615): `chunks*` names each
    # object field under `chunks`, `chunks` alone none
    asked = [
        name
        for pattern in fields
        if pattern.endswith('*')
        for name in sorted({path for index in indices for path in object_paths(tree[index]['mappings'])})
        if name.startswith(pattern[:-1])
    ]
    for name in asked:
        kinds: dict[str, list[str]] = {}
        for index in indices:
            node: Any = {'properties': tree[index]['mappings']['properties']}
            for part in name.split('.'):
                node = node.get('properties', {}).get(part)
                if node is None:
                    break
            kind = 'unmapped' if node is None else node.get('type', 'object')
            kinds.setdefault(kind, []).append(index)
        answer[name] = {
            kind: {'type': kind} | ({} if len(kinds) == 1 else {'indices': listed}) for kind, listed in kinds.items()
        }
    return {'indices': indices, 'fields': answer}


@dataclass
class Indices:
    """`client.indices` with a `get_field_mapping` of opensearch-py's signature (its query parameters, such as
    `include_defaults`, through ``params``), that answers ``answer`` (or raises ``error``) and keeps the index and the
    fields of each call, and its ``params`` in ``defaults``; and the answer of the client's `field_caps`
    (`caps`) to the mappings ``tree``, which keeps the index of each call in ``mapped`` (or raises ``caps_error``)."""

    answer: Any
    error: Exception | None = None
    tree: Any = None
    asked: list[tuple[object, list[str]]] = field(default_factory=list)
    defaults: list[object] = field(default_factory=list)
    mapped: list[object] = field(default_factory=list)
    caps_error: Exception | None = None

    def get_field_mapping(self, *, fields: Any, index: Any = None, params: Any = None, headers: Any = None) -> Any:
        return self.answered(index, fields, params)

    def answered(self, index: object, fields: Any, defaults: object) -> Any:
        self.asked.append((index, fields.split(',') if isinstance(fields, str) else list(fields)))
        self.defaults.append(defaults)
        if self.error is not None:
            raise self.error
        return self.answer

    def caps(self, index: object, fields: Any) -> Any:
        self.mapped.append(index)
        if self.caps_error is not None:
            raise self.caps_error
        assert self.tree is not None, 'the test gave field_caps no mappings'
        return field_caps_of(self.tree, fields.split(',') if isinstance(fields, str) else list(fields))


@dataclass
class AsyncIndices:
    """`Indices` behind an async `get_field_mapping`."""

    inner: Indices

    async def get_field_mapping(
        self, *, fields: Any, index: Any = None, params: Any = None, headers: Any = None
    ) -> Any:
        return self.inner.get_field_mapping(fields=fields, index=index, params=params, headers=headers)


def opensearch_info(version: str) -> dict[str, Any]:
    """OpenSearch's answer to `info()` for ``version``, the part the check reads."""
    return {'version': {'distribution': 'opensearch', 'number': version}}


#: The `info()` of the release the library is optimised for, which the stand-ins answer unless told otherwise
CURRENT_INFO = opensearch_info('3.10.0')


class Mapped:
    """A client whose `indices.get_field_mapping` answers as `Indices` says, whose `field_caps`, of
    opensearch-py's signature (``params``), answers its mappings ``tree``, and whose `info()` answers ``info`` (or
    raises it, an exception; a client without `info` for None); ``infos`` counts its calls."""

    def __init__(
        self,
        answer: Mapping[str, Any],
        *,
        error: Exception | None = None,
        tree: Any = None,
        caps_error: Exception | None = None,
        info: Any = CURRENT_INFO,
    ):
        self.indices = Indices(answer, error, tree, caps_error=caps_error)
        self.infos = 0
        if info is not None:

            def answered() -> Any:
                self.infos += 1
                if isinstance(info, Exception):
                    raise info
                return info

            self.info = answered

    def field_caps(self, *, index: Any = None, body: Any = None, params: Any = None, headers: Any = None) -> Any:
        return self.indices.caps(index, params['fields'])


class AsyncMapped:
    """`Mapped` behind an async `get_field_mapping`, `field_caps` and `info`."""

    def __init__(
        self,
        answer: Mapping[str, Any],
        *,
        error: Exception | None = None,
        tree: Any = None,
        caps_error: Exception | None = None,
        info: Any = CURRENT_INFO,
    ):
        self.indices = AsyncIndices(Indices(answer, error, tree, caps_error=caps_error))
        if info is not None:

            async def answered() -> Any:
                if isinstance(info, Exception):
                    raise info
                return info

            self.info = answered

    async def field_caps(self, *, index: Any = None, body: Any = None, params: Any = None, headers: Any = None) -> Any:
        return self.indices.inner.caps(index, params['fields'])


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
    OpenSearch without its defaults (they report no space for a field mapped without one, and 2.19 refuses them for
    such a field: measured); a `knn_vector` of the declared dimensions, of floats, on Lucene or Faiss, in the space the declared
    distance names (`cosinesimil`, `l2`, `innerproduct`; in the method or at the field's top level), in every index,
    returns True through both checks and logs nothing. Catches a fitting mapping refused (the space read from one
    place only, a distance's name compared with the engine's, Faiss taken for nmslib, an explicit `float` taken for
    another type), a check that asks for more than the vector field (also `field_caps` for a `field` without a dot,
    which has no object field on its path, PRD-D25), and one that asks OpenSearch for its defaults."""
    searched = vector_table(vector={'distance': distance})
    client, async_client = Mapped(answer), AsyncMapped(answer)
    caplog.set_level(logging.DEBUG, logger='datatables_backend')
    assert searched.check_vector_search_sync(cast('Any', client)) is True
    assert await searched.check_vector_search(cast('Any', async_client)) is True
    assert client.indices.asked == async_client.indices.inner.asked == [('docs', [FIELD])]
    assert client.indices.defaults == async_client.indices.inner.defaults == [None]
    assert client.indices.mapped == async_client.indices.inner.mapped == []  # no dot in `embedding`: no path to read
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


def elastic_knn(body: Mapping[str, Any], vector_field: str = FIELD) -> Mapping[str, Any]:
    """A top-level `knn` search's one clause, on the declared field, with the `num_candidates` Elasticsearch takes."""
    spec = body['knn']
    assert isinstance(spec, Mapping), f'one knn clause, not a list of them: {spec}'
    spec = cast('Mapping[str, Any]', spec)
    assert spec['field'] == vector_field, spec
    assert spec['k'] <= spec['num_candidates'] <= MAX_CANDIDATES, f'Elasticsearch refuses this knn search: {spec}'
    return spec


class ElasticCluster(Cluster):
    """`Cluster` as Elasticsearch answers (decision 029): a draw is a search with a top-level `knn` {field,
    query_vector, k, num_candidates, filter}, answered with the `k` nearest documents its filter (one query or a list)
    leaves, sorted as the body asks, at most `size` of them, and `hits.total` `k` when a total is tracked. What
    Elasticsearch refuses or answers otherwise fails the test that sends it: OpenSearch's query-level `knn` (no such
    query there), a `query` beside the top-level `knn` (whose matches Elasticsearch adds to the hits), a
    `num_candidates` below `k` or above 10,000, and a `_count` of a knn search. The vector field is ``vector_field``:
    a nested one (`chunks.embedding`, PRD-D26) the top-level `knn` ranks by each document's nearest vector on its own
    (spike #601), as the stand-in's scores are."""

    vector_field: str = FIELD

    def search(self, *, index: str, body: Mapping[str, Any]) -> Mapping[str, Any]:
        if 'knn' not in body:
            assert 'knn' not in body['query'], f'Elasticsearch has no OpenSearch knn query: {body["query"]}'
            return Cluster.search(self, index=index, body=body)
        assert index == 'docs'
        json.dumps(body)
        self.searches.append(body)
        assert 'query' not in body, f'a query beside the knn search adds its own matches on Elasticsearch: {body}'
        spec = elastic_knn(body, self.vector_field)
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
    searched: SearchTable,
    params: DTParams,
    through: str,
    documents: Sequence[Stored] = DOCUMENTS,
    *,
    vector_field: str = FIELD,
    **keywords: Any,
) -> tuple[DTResponse, ElasticCluster]:
    """The answer of `fetch_sync` (``through`` 'sync') or `fetch` with elasticsearch-py's client of that kind, whose
    `search` and `count` an `ElasticCluster` of ``documents`` and ``vector_field`` answers, and that stand-in."""
    if through == 'sync':
        recorded = ElasticCluster(documents)
        recorded.vector_field = vector_field
        client = Elasticsearch(UNREACHABLE)
        vars(client).update(search=recorded.search, count=recorded.count)
        try:
            return searched.fetch_sync(params, client, **keywords), recorded
        finally:
            client.close()
    async_recorded = AsyncElasticCluster(documents)
    async_recorded.vector_field = vector_field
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
    """`Indices` with elasticsearch-py's signature of `get_field_mapping`, which declares `include_defaults` (it keeps
    that keyword in ``defaults``); its `field_caps` answers come as Elasticsearch's (an `ObjectApiResponse`)."""

    def get_field_mapping(  # type: ignore[override]
        self, *, fields: Any, index: Any = None, include_defaults: Any = None
    ) -> Any:
        return self.answered(index, fields, include_defaults)

    def caps(self, index: object, fields: Any) -> Any:
        return elastic_answer(super().caps(index, fields))


@dataclass
class AsyncElasticIndices:
    """`ElasticIndices` behind an async `get_field_mapping`."""

    inner: ElasticIndices

    async def get_field_mapping(self, *, fields: Any, index: Any = None, include_defaults: Any = None) -> Any:
        return self.inner.get_field_mapping(fields=fields, index=index, include_defaults=include_defaults)


def elastic_indices(
    answer: Mapping[str, Any], error: Exception | None, tree: Mapping[str, Any] | None
) -> ElasticIndices:
    """`ElasticIndices` answering ``answer`` (and ``tree`` to the client's `field_caps`) as Elasticsearch does."""
    return ElasticIndices(elastic_answer(answer), error, tree)


def elastic_check_sync(
    searched: SearchTable,
    answer: Mapping[str, Any],
    error: Exception | None = None,
    tree: Mapping[str, Any] | None = None,
) -> tuple[bool, ElasticIndices]:
    """`check_vector_search_sync` with elasticsearch-py's client, whose `indices` answers ``answer`` (and ``tree`` to
    `field_caps`) as Elasticsearch does or raises ``error``, and that `indices`."""
    indices = elastic_indices(answer, error, tree)
    client = Elasticsearch(UNREACHABLE)
    vars(client)['indices'] = indices
    vars(client)['field_caps'] = lambda *, index=None, fields=None, include_unmapped=None: indices.caps(index, fields)
    try:
        return searched.check_vector_search_sync(client), indices
    finally:
        client.close()


async def elastic_check(
    searched: SearchTable,
    answer: Mapping[str, Any],
    error: Exception | None = None,
    tree: Mapping[str, Any] | None = None,
) -> tuple[bool, ElasticIndices]:
    """`elastic_check_sync` through `check_vector_search` with the async client."""
    indices = elastic_indices(answer, error, tree)
    client = AsyncElasticsearch(UNREACHABLE)
    vars(client)['indices'] = AsyncElasticIndices(indices)

    async def field_caps(*, index: Any = None, fields: Any = None, include_unmapped: Any = None) -> Any:
        return indices.caps(index, fields)

    vars(client)['field_caps'] = field_caps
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


# -- a full-text half fused with the nearest documents (PRD-F50, PRD-O11, #599) ---------------------------------------

#: Text no message may show (PRD-F50: a message never shows the text, nor what the app's query returned)
UNSHOWN = 'kiwi-unshown-41'


class Unshown:
    """What an app's query may return that no message may show: its repr and its text are `UNSHOWN`."""

    def __repr__(self) -> str:
        return UNSHOWN

    __str__ = __repr__


def by_label(text: str) -> dict[str, Any]:
    """The tests' full-text query on SearchTable (PRD-F50): a `match` of the label, which the stand-in scores by the
    text's position in it (`text_score`)."""
    return {'match': {'label': text}}


@dataclass
class Recorded:
    """An app's full-text query that records what each call is given."""

    query: Callable[[str], Any]
    given: list[Any] = field(default_factory=list)

    def __call__(self, text: str) -> Any:
        self.given.append(text)
        return self.query(text)


def fusing(query: Callable[[str], Any] = by_label, *, field: str = FIELD, **options: Any) -> SearchTable:
    """`COLUMNS` on `docs` declaring ``field`` (`embedding`) with `top_k` 3 and the full-text query ``query``, under
    PUBLISHED unless ``options`` give another base filter."""
    options.setdefault('base_filter', PUBLISHED)
    return SearchTable(
        'docs',
        COLUMNS,
        unique_key='id',
        vector_search=VectorSearch(field, 3, top_k=3),
        full_text_search=FullTextSearch(query),
        **options,
    )


def fused_text(text: object) -> dict[str, Any]:
    """The keyword of `fetch` and `fetch_sync` that passes a query text (PRD-F50), as ``**fused_text(text)``: through a
    mapping, since the tests also pass the app's mistakes (bytes), which its declared type would refuse."""
    return {'query_text': text}


#: The fusion tests' documents, stored in no order of their key: a label for the text half (`by_label`), a knn score
#: (the nearest are k4, k2, k3, k6, k5; k1 holds no vector), a team and a flag for the filters and the panes. k7 and k8
#: match `kiwi` best and are the nearest of all, outside the base filter and the scope. The same rows, by key, as
#: tests/test_sql_vector.py's `FUSION_ROWS`, so that its reckonings hold here
FUSION_DOCUMENTS = [
    stored('f-5', 'k5', 'red', 'a kiwi', 0.1),
    stored('f-1', 'k1', 'blue', 'kiwi', None),
    stored('f-8', 'k8', 'blue', 'kiwi fig', 0.98, tenant='b'),
    stored('f-3', 'k3', 'red', 'fig', 0.7),
    stored('f-6', 'k6', 'red', 'xfig', 0.2, active=False),
    stored('f-2', 'k2', 'red', 'xx kiwi', 0.8),
    stored('f-7', 'k7', 'red', 'kiwi', 0.99, published=False),
    stored('f-4', 'k4', 'blue', 'a fig', 0.9, active=False),
]

#: Each case's text, column search and fused rows, reckoned by hand (`top_k` 3; a row's sum is 1/(60 + place) for each
#: half it is in). The text half is ordered by the text's position in the label, then by the key
FUSED = [
    # text: k1 (at 0), k5 (at 2), k2 (at 3); nearest: k4, k2, k3. Sums: k2 = 1/62 + 1/63; k4 = 1/61 = k1, k4 first by
    # its nearest place; k5 = 1/62; k3 = 1/63
    pytest.param('kiwi', {}, ['k2', 'k4', 'k1'], id='both halves first, a tie by the nearest place, no vector kept'),
    # text: k3 (at 0), k6 (at 1), k4 (at 2); nearest: k4, k2, k3. Sums: k4 = 1/61 + 1/63 = k3, k4 first by its nearest
    # place; k2 = 1/62 = k6, k2 first as k6 is in no nearest place
    pytest.param('fig', {}, ['k4', 'k3', 'k2'], id='a tie by the nearest place, not the text place or the key'),
    # text: k1 and k3 at 1, k6 at 2, k4 and k5 at 3, k2 at 4, so k1, k3, k6 (k1 before k3 by the key); nearest: k4, k2,
    # k3. Sums: k3 = 1/62 + 1/63; k4 = 1/61 = k1; k2 = 1/62; k6 = 1/63
    pytest.param('i', {}, ['k3', 'k4', 'k1'], id='text matches of one score by the key, cut at top_k'),
    # red k2, k3, k5, k6: text: k5 (at 2), k2 (at 3); nearest: k2, k3, k6. Sums: k2 = 1/61 + 1/62; k5 = 1/61; k3 = 1/62
    pytest.param('kiwi', {'team': {'value': 'red'}}, ['k2', 'k5', 'k3'], id='a column search on both halves'),
    # blue k1, k4: text: k1; nearest: k4. Sums: k4 = 1/61 = k1, k4 first by its nearest place
    pytest.param('kiwi', {'team': {'value': 'blue'}}, ['k4', 'k1'], id='fewer rows than top_k'),
]


def raising(text: str) -> Any:
    raise ValueError(UNSHOWN)


def declared_with(full_text_search: object) -> Callable[[], SearchTable]:
    """`COLUMNS` on `docs` built with ``full_text_search`` beside `embedding`."""
    return lambda: SearchTable(
        'docs',
        COLUMNS,
        unique_key='id',
        vector_search=VectorSearch(FIELD, 3),
        full_text_search=cast('Any', full_text_search),
    )


@pytest.mark.parametrize(
    ('table', 'named'),
    [
        pytest.param(declared_with(by_label), ('FullTextSearch(',), id='the query itself, no FullTextSearch'),
        pytest.param(declared_with(FullTextSearch(raising)), ('full_text_search', 'query'), id='a query that raises'),
        pytest.param(
            declared_with(FullTextSearch(lambda text: Unshown())), ('full_text_search', 'mapping'), id='no mapping'
        ),
        pytest.param(
            declared_with(FullTextSearch(lambda text: [by_label(text)])),
            ('full_text_search', 'mapping'),
            id='a list of queries',
        ),
        pytest.param(declared_with(FullTextSearch(lambda text: None)), ('full_text_search', 'mapping'), id='None'),
    ],
)
def test_a_full_text_declaration_that_breaks_a_rule_raises_type_error_when_the_table_is_built(
    table: Callable[[], SearchTable], named: tuple[str, ...]
):
    """PRD-F50: `SearchTable` refuses with `TypeError` when it is built a `full_text_search` that is no
    `FullTextSearch`, and one whose query raises when called with a text, or returns no mapping (something else, a
    list of queries, None), with a message that says what to change and never shows what the query returned or
    raised. Catches a mistake left to the first request with a text (or to the cluster's 400), and a message that
    quotes the app's values."""
    with pytest.raises(TypeError) as raised:
        table()
    message = str(raised.value)
    assert [name for name in named if name not in message] == [], message
    assert UNSHOWN not in message, message


#: PRD-F50's mistakes of the app with a query text: whether the table declares `full_text_search` (all declare
#: `vector_search`), the keywords of `fetch`, and what the `TypeError`'s message names
TEXT_MISTAKES = [
    pytest.param(
        False,
        {**nearest(QUERY_FLOATS), **fused_text(UNSHOWN)},
        ('query_text', 'full_text_search'),
        id='a table without full_text_search',
    ),
    pytest.param(True, {**nearest(QUERY_FLOATS), **fused_text(UNSHOWN.encode())}, ('query_text', 'str'), id='bytes'),
    pytest.param(False, fused_text(UNSHOWN), ('query_text', 'full_text_search'), id='alone, without full_text_search'),
    pytest.param(True, {**ranking(['k1']), **fused_text(UNSHOWN)}, ('query_text', 'ranked'), id='beside ranked'),
]


@THROUGH
@pytest.mark.parametrize(('declared', 'keywords', 'named'), TEXT_MISTAKES)
async def test_an_apps_mistake_with_a_query_text_raises_type_error_before_any_request(
    through: str, declared: bool, keywords: dict[str, Any], named: tuple[str, ...]
):
    """PRD-F50: `SearchTable` raises each mistake of the app with a query text as `SQLTable` does, through
    `fetch_sync` and `fetch`, before anything is sent: a text for a table without `full_text_search`, with a query
    vector or alone, one that is no `str`, and one beside `ranked`. The message names `query_text` and what to change,
    and never shows the text. Catches the text ignored (the nearest documents, or every document, answered as if no
    text was given), bytes read as text, a mistake found after the draw ran, and a message that quotes the text."""
    client = cluster(through, FUSION_DOCUMENTS)
    searched = fusing() if declared else vector_table(vector={'top_k': 3})
    with pytest.raises(TypeError) as raised:
        await fetched(searched, request(*NAMES), client, scope=SCOPE, **keywords)
    message = str(raised.value)
    assert [name for name in named if name not in message] == [], message
    assert UNSHOWN not in message, message
    assert (client.searches, client.counts) == ([], [])


@THROUGH
@pytest.mark.parametrize(
    ('keywords', 'code'),
    [
        pytest.param({**nearest(QUERY), **fused_text('ki\x07wi')}, 'invalid_character', id='a control character'),
        pytest.param({**nearest(QUERY), **fused_text('k' * 1001)}, 'value_too_long', id='1,001 code points'),
        pytest.param(fused_text(' \x1f '), 'invalid_character', id='blank, a control character, no vector'),
        pytest.param(fused_text(' ' * 1001), 'value_too_long', id='1,001 spaces, no vector'),
        pytest.param(fused_text('ki\x07wi'), 'invalid_character', id='a control character, no vector'),
        pytest.param(fused_text('k' * 1001), 'value_too_long', id='1,001 code points, no vector'),
    ],
)
async def test_a_users_mistake_in_a_query_text_is_answered_before_any_draw_and_never_given_to_the_apps_query(
    through: str, keywords: dict[str, Any], code: str
):
    """PRD-F50, PRD-F14, PRD-F15, PRD-A6: a query text is read as the search text is (the bounds are tested on SQL,
    tests/test_sql_vector.py), so a control character is answered `invalid_character` and more than 1,000 code points
    (#645) `value_too_long`, through `fetch_sync` and `fetch`, with no row, no draw, no text half and no page, beside a query
    vector and without one (a text alone, #603), blank or not. The app's query is never called with the refused text
    (only once, when the table is built). Catches the text unchecked (its half sent, or the cluster's error), a text
    without a vector raised as the app's mistake (a `TypeError` for what the user typed: the release before #603 for
    a text of words), and the app's query given a text the request refuses (which may raise in the app's code)."""
    recorded = Recorded(by_label)
    searched = fusing(recorded)
    client = cluster(through, FUSION_DOCUMENTS)
    response = await fetched(searched, request(*NAMES), client, scope=SCOPE, **keywords)
    assert (response.errorCode, response.data) == (code, [])
    assert (draws(client), text_halves(client), pages(client)) == ([], [], [])
    assert len(recorded.given) == 1, recorded.given


@THROUGH
@pytest.mark.parametrize('words', ['', '   ', ' \r\n '])
async def test_a_query_text_empty_once_trimmed_is_no_text(through: str, words: str):
    """PRD-F50: a query text that is empty once trimmed is no text: beside a query vector, `fetch_sync` and `fetch`
    answer and send what the vector alone answers and sends, and without one, what a request without either does (an
    app passes the user's box as it is, and no vector for an empty box). Catches an empty text sent as a text half
    (which matches every label, so k1 enters beside the vector, and a text alone keeps 3 documents of 6), and one
    refused."""
    for vector in (nearest(QUERY), {}):
        alone, with_words = cluster(through, FUSION_DOCUMENTS), cluster(through, FUSION_DOCUMENTS)
        expected = await fetched(fusing(), request(*NAMES), alone, scope=SCOPE, **vector)
        answered = await fetched(fusing(), request(*NAMES), with_words, scope=SCOPE, **vector, **fused_text(words))
        assert answered == expected
        assert (with_words.searches, with_words.counts) == (alone.searches, alone.counts)


@THROUGH
@pytest.mark.parametrize(('words', 'column_search', 'expected'), FUSED)
async def test_a_query_text_and_a_query_vector_answer_the_top_k_documents_fused_by_reciprocal_rank(
    through: str, words: str, column_search: dict[str, dict[str, Any]], expected: list[str]
):
    """PRD-F50, PRD-O11: with a query text beside a query vector, `fetch_sync` and `fetch` answer the `top_k`
    documents of the best sum of 1/(60 + place) over the text half (the app's query's hits under every filter, best
    `_score` first, a tie by the key, at most `top_k`) and the nearest documents, in fused order: a tie by the place
    among the nearest, a document in none of them last. `recordsTotal` is every document the base filter and the scope
    leave (6), `recordsFiltered` those kept; the app's query was called once when the table was built, with a text of
    its own, and once with the request's text. `FUSED` holds each case's reckoning. Catches the halves not summed (a
    document in both not first), a document without a vector dropped, a tie broken by the key or the text place, the
    text half ordered otherwise (by the key alone, or with its query in a `filter`, which scores nothing) or not cut at
    `top_k`, a filter applied to one half only (k7 and k8, outside the limits, match and are nearest), and
    `recordsFiltered` read as `top_k`, as the nearest documents' or as the documents the filters leave."""
    recorded = Recorded(by_label)
    searched = fusing(recorded)
    client = cluster(through, FUSION_DOCUMENTS)
    params = request(*NAMES, column_search=column_search)
    response = await fetched(searched, params, client, scope=SCOPE, **nearest(QUERY), **fused_text(words))
    assert (row_keys(response), response.recordsTotal, response.recordsFiltered) == (expected, 6, len(expected))
    assert [type(given) for given in recorded.given[:1]] == [str]
    assert recorded.given[1:] == [words]


@THROUGH
async def test_the_text_half_is_one_search_of_top_k_with_the_apps_query_scoring_and_every_filter_beside_it(
    through: str,
):
    """PRD-F50, PRD-F1: a request with a global search for `red`, under the base filter and a scope, sends one knn
    draw and one text half: `size` `top_k`, the app's query alone in `bool.must` (so that only it scores), in its
    `bool.filter` exactly the clauses the knn filter holds, and those of the request without a vector (the base filter,
    the scope and the search: the search text keeps its meaning), sorted by the score, then the key ascending, asking for
    no `_source` and no total. The page finds the fused ids again by `_id` under the same filters, and the rows are the
    fused red documents. Under no filter at all the text half holds no `filter`. Catches the filters dropped from the
    text half or put beside the app's query in `must` (where they score), a text half sized by the page, ties left to
    the engine, a text half that reads each document's source, and an empty filter sent."""
    params = request(*NAMES, search={'value': 'red'})
    client = cluster(through, FUSION_DOCUMENTS)
    response = await fetched(fusing(), params, client, scope=SCOPE, **nearest(QUERY), **fused_text('kiwi'))
    assert row_keys(response) == ['k2', 'k5', 'k3']
    [draw] = draws(client)
    [half] = text_halves(client)
    inner = half['query']['bool']
    assert sorted(inner) == ['filter', 'must']
    assert listed(inner['must']) == [by_label('kiwi')]
    assert knn_filters(inner) == conjuncts(knn_of(draw)['filter'])
    assert knn_filters(inner) == conjuncts(plain_page(params, scope=SCOPE)['query'])
    assert half['size'] == 3
    assert sort_fields(half['sort']) == [('_score', 'desc'), ('id', 'asc')]
    assert (half['_source'], half['track_total_hits']) == (False, False)
    [page] = pages(client)
    found, filters = split_ids(page['query'])
    assert found == ['f-2', 'f-3', 'f-5']
    assert filters == conjuncts(knn_of(draw)['filter'])
    bare = cluster(through, FUSION_DOCUMENTS)
    unfiltered = await fetched(fusing(base_filter=None), request(*NAMES), bare, **nearest(QUERY), **fused_text('fig'))
    assert unfiltered.error is None, unfiltered.error
    [bare_half] = text_halves(bare)
    assert bare_half['query'] == {'bool': {'must': [by_label('fig')]}}


@THROUGH
async def test_the_fused_documents_are_ordered_by_an_applied_order_and_paged_by_start_and_length(through: str):
    """PRD-O11, PRD-F50: the fused documents of `kiwi` (k2, k4, k1, `FUSED`'s first case) come in an applied order,
    the key descending (k4, k2, k1), and a page of one from the second is the second fused document (k4),
    `recordsFiltered` the 3 kept in both. Catches an applied order ignored, one applied before the cut (k6, k5, k4),
    and a page cut before the fusion or out of fused order."""
    cases = [
        (request(*NAMES, order=[{'column': 0, 'dir': 'desc'}]), ['k4', 'k2', 'k1']),
        (request(*NAMES, start=1, length=1), ['k4']),
    ]
    for params, expected in cases:
        client = cluster(through, FUSION_DOCUMENTS)
        response = await fetched(fusing(), params, client, scope=SCOPE, **nearest(QUERY), **fused_text('kiwi'))
        assert (row_keys(response), response.recordsFiltered) == (expected, 3)


@THROUGH
async def test_searchpanes_counts_are_read_within_the_fused_documents_and_the_last_pane_within_its_own(through: str):
    """PRD-R8, PRD-F50: in the cascade mode, with team `red` selected last and the text `kiwi`, the rows are the fused
    red documents (k2, k5, k3, `FUSED`'s fourth case); `active`'s counts are read within them (true 3, false 0), and
    team's, the pane `searchPanesLast` names, within its own fusion: its own draw and its own text half, both without
    its selection (k2, k4, k1: red 1, blue 2); each `total` stays every document's. Catches counts read within the
    nearest documents alone (false 1), the last pane counted within the request's fused documents (red 3, blue 0),
    within its own nearest documents alone (red 2, blue 1), or with a text half that keeps the selection (red 2, blue
    1: k2, k4, k5)."""
    params = request(*NAMES, searchPanes={'team': ['red']}, searchPanesLast='team', **CASCADE)
    client = cluster(through, FUSION_DOCUMENTS)
    response = await fetched(fusing(), params, client, scope=SCOPE, **nearest(QUERY), **fused_text('kiwi'))
    assert row_keys(response) == ['k2', 'k5', 'k3']
    assert pane_counts(response) == {
        'team': {'blue': (2, 2), 'red': (4, 1)},
        'active': {'false': (2, 0), 'true': (4, 3)},
    }
    assert (len(draws(client)), len(text_halves(client))) == (2, 2)
    without, own = sorted((knn_filters(half['query']['bool']) for half in text_halves(client)), key=len)
    assert [clause for clause in without if clause not in own] == []
    assert len([clause for clause in own if clause not in without]) == 1  # the selection of team `red`


def test_two_query_texts_share_one_cached_total_and_each_is_counted():
    """PRD-F50, PRD-C8, PRD-C15: a query text is a filter as a query vector is, so no cache key holds it: a request
    without either puts the total under one key, and one with the vector alone and two with different texts read it
    there (no count runs), each answering its own fused documents as `recordsFiltered`. Catches a total cached per
    text, and the fused count answered by the cached total."""
    store = Store()
    client = Cluster(FUSION_DOCUMENTS)
    searched = fusing(total_cache=store)
    answers = [
        searched.fetch_sync(request(*NAMES), client, scope=SCOPE, **extra)
        for extra in (
            {},
            nearest(QUERY),
            {**nearest(QUERY), **fused_text('kiwi')},
            {**nearest(QUERY), **fused_text('fig')},
        )
    ]
    assert [(each.recordsTotal, each.recordsFiltered) for each in answers] == [(6, 6), (6, 3), (6, 3), (6, 3)]
    assert [row_keys(each) for each in answers[1:]] == [['k4', 'k2', 'k3'], ['k2', 'k4', 'k1'], ['k4', 'k3', 'k2']]
    assert store.puts == 1
    assert len(set(store.keys)) == 1
    assert client.counts == []


# -- a query text alone (PRD-F50, #603) -------------------------------------------------------------------------------

#: Each case's text, column search and documents for a text alone, reckoned by hand over `FUSION_DOCUMENTS` under
#: PUBLISHED and SCOPE (`top_k` 3): the text's place in the label (`text_score`), then the key. k7 and k8, `kiwi` at 0,
#: are outside the base filter and the scope
TEXT_ALONE = [
    # `kiwi` at 0 in k1, at 2 in k5, at 3 in k2
    pytest.param('kiwi', {}, ['k1', 'k5', 'k2'], id='best score first'),
    # `i` at 1 in k1 and k3, at 2 in k6, at 3 in k4 and k5, at 4 in k2: six hits, cut at top_k, a tie by the key
    pytest.param('i', {}, ['k1', 'k3', 'k6'], id='a tie by the key, cut at top_k'),
    # red k2, k3, k5, k6: `kiwi` at 2 in k5, at 3 in k2
    pytest.param('kiwi', {'team': {'value': 'red'}}, ['k5', 'k2'], id='a column search, fewer than top_k'),
]
#: The two declarations a text alone is answered on: `top_k` 3 on the full-text ranking, or None beside
#: `VectorSearch`'s 3, which it takes
TEXT_ALONE_TABLES = [
    pytest.param(
        lambda: SearchTable(
            'docs', COLUMNS, unique_key='id', base_filter=PUBLISHED, full_text_search=words_search(by_label, 3)
        ),
        id='no vector_search',
    ),
    pytest.param(fusing, id="beside vector_search, VectorSearch's top_k"),
]


@THROUGH
@pytest.mark.parametrize('declared', TEXT_ALONE_TABLES)
@pytest.mark.parametrize(('words', 'column_search', 'expected'), TEXT_ALONE)
async def test_a_query_text_alone_answers_the_text_halfs_top_k_hits_by_score_then_the_key(
    through: str,
    declared: Callable[[], SearchTable],
    words: str,
    column_search: dict[str, dict[str, Any]],
    expected: list[str],
):
    """PRD-F50 (#603): a query text without a query vector, on a table without `vector_search` and on one beside it,
    is answered through `fetch_sync` and `fetch` with the text half alone: the app's query's hits under every filter,
    by `_score`, then the key, at most `top_k`, in that order (`TEXT_ALONE` holds each case's reckoning);
    `recordsTotal` the 6 documents the base filter and the scope leave, `recordsFiltered` those kept. No knn search is
    sent, and the text half is the fusion's: `size` `top_k`, the app's query alone in `bool.must`, in its `bool.filter`
    the request's own clauses without a vector, sorted by `_score` and then the key. Catches the text refused without a
    vector (the release before #603) or ignored, a draw sent without a vector, the filters dropped (k7 and k8 first)
    or put in `must`, where they score, hits ordered by the key or ties left to the engine, `top_k` read otherwise than
    declared, and `recordsFiltered` read as the hits' total or the documents the filters leave."""
    client = cluster(through, FUSION_DOCUMENTS)
    params = request(*NAMES, column_search=column_search)
    response = await fetched(declared(), params, client, scope=SCOPE, **fused_text(words))
    assert (row_keys(response), response.recordsTotal, response.recordsFiltered) == (expected, 6, len(expected))
    assert draws(client) == []
    [half] = text_halves(client)
    inner = half['query']['bool']
    assert listed(inner['must']) == [by_label(words)]
    assert knn_filters(inner) == conjuncts(plain_page(params, scope=SCOPE)['query'])
    assert (half['size'], sort_fields(half['sort'])) == (3, [('_score', 'desc'), ('id', 'asc')])


@pytest.mark.parametrize(
    ('top_k', 'error'),
    [
        pytest.param(5, ValueError, id="top_k 5 beside VectorSearch's 3"),
        pytest.param(3, None, id="top_k 3 beside VectorSearch's 3"),
    ],
)
def test_a_full_text_top_k_other_than_the_vector_searchs_raises_value_error_when_the_table_is_built(
    top_k: int, error: type[Exception] | None
):
    """PRD-F50 (#603): as on SQL (tests/test_sql_vector.py), `SearchTable` refuses a full-text `top_k` that contradicts
    `VectorSearch`'s with `ValueError` naming `top_k` when it is built, and builds the same number. Catches the
    contradiction left to a request, and an equal number refused."""
    outcome: Exception | None = None
    try:
        SearchTable(
            'docs',
            COLUMNS,
            unique_key='id',
            vector_search=VectorSearch(FIELD, 3, top_k=3),
            full_text_search=words_search(by_label, top_k),
        )
    except Exception as caught:  # the outcome, asserted below
        outcome = caught
    assert type(outcome) is (type(None) if error is None else error), repr(outcome)
    assert outcome is None or 'top_k' in str(outcome), str(outcome)


def test_a_full_text_top_k_above_max_result_window_raises_value_error_when_the_table_is_built():
    """PRD-F50 (#603): a query text alone asks the engine for `top_k` hits in one search, so `SearchTable` refuses a
    full-text `top_k` above `max_result_window` with `ValueError` naming both when it is built, as it refuses
    `VectorSearch`'s, and builds one at the window. Catches a text half the engine refuses at the first request."""
    with pytest.raises(ValueError, match='max_result_window') as raised:
        SearchTable(
            'docs', COLUMNS, unique_key='id', max_result_window=500, full_text_search=words_search(by_label, 501)
        )
    assert 'top_k' in str(raised.value), str(raised.value)
    SearchTable('docs', COLUMNS, unique_key='id', max_result_window=500, full_text_search=words_search(by_label, 500))


@THROUGH
async def test_on_elasticsearch_the_vector_half_is_a_top_level_knn_search_and_the_text_half_as_on_opensearch(
    through: str,
):
    """PRD-F50, PRD-D25: with elasticsearch-py's client the nearest documents are drawn by Elasticsearch's top-level
    knn search, and the text half is the body OpenSearch is sent for the same request; the rows are the same fused
    documents. Catches the text half put in the knn search's `query` (whose matches Elasticsearch adds to the hits, or
    refused beside a top-level knn), and a text half of another form on Elasticsearch."""
    params = request(*NAMES, column_search={'team': {'value': 'red'}})
    keywords = {'scope': SCOPE, **nearest(QUERY), **fused_text('kiwi')}
    response, client = await elastic_fetched(fusing(), params, through, FUSION_DOCUMENTS, **keywords)
    assert row_keys(response) == ['k2', 'k5', 'k3']
    assert len(elastic_draws(client)) == 1
    opensearch = Cluster(FUSION_DOCUMENTS)
    fusing().fetch_sync(params, opensearch, **keywords)
    assert text_halves(client) == text_halves(opensearch)
    assert len(text_halves(client)) == 1


# -- nested vectors: a document's vectors in a nested field (PRD-D26, PRD-D25, #601) ---------------------------------

#: The nested field the nested tables name, and their vector field's full path in it
NESTED = 'chunks'
NESTED_FIELD = 'chunks.embedding'


class NestedCluster(Cluster):
    """`Cluster` over the same documents with their vectors in the nested field `chunks` (PRD-D26), each document's
    score that of its nearest chunk (None: it has no chunk), answering as spike #601 measured OpenSearch 3.10.0 and
    2.19.7: a `nested` query on `chunks` around a knn query on `chunks.embedding` ranks each document by its nearest
    chunk, the knn's `filter` on the document's own fields applied before its `k` nearest documents are picked, each
    document once; a knn query on `chunks.embedding` without the `nested` query answers no hit and no error. The knn
    query matches each document's nearest chunk alone, so its `score_mode` ranks nothing otherwise (MEASURED on 3.10.0,
    Lucene and Faiss: `avg`, the default, scored a document of a near and a far chunk as `max` did)."""

    def search(self, *, index: str, body: Mapping[str, Any]) -> Mapping[str, Any]:
        query = body['query']
        if 'nested' not in query and 'knn' not in query:
            return Cluster.search(self, index=index, body=body)
        assert index == 'docs'
        json.dumps(body)
        self.searches.append(body)
        if 'knn' in query:  # on a nested field, without the `nested` query: 200 and no hit (spike #601)
            return answer([], 0)
        nested = query['nested']
        assert (nested['path'], list(nested['query'])) == (NESTED, ['knn']), nested
        [(name, spec)] = nested['query']['knn'].items()
        assert name == NESTED_FIELD, name
        assert not aggregations_of(body), f'an aggregation beside a nested knn query was not measured: {body}'
        pool = [
            document
            for document in self.documents
            if document.score is not None and matches(spec.get('filter', {'match_all': {}}), document)
        ]
        kept = sorted_by(pool, body.get('sort', ['_score']))[: spec['k']]
        hits = [hit(document, source=body.get('_source') is not False) for document in kept[: body.get('size', 10)]]
        return answer(hits, None if body.get('track_total_hits') is False else len(kept))


class AsyncNestedCluster(NestedCluster):
    async def search(self, *, index: str, body: Mapping[str, Any]) -> Mapping[str, Any]:  # type: ignore[override]
        return NestedCluster.search(self, index=index, body=body)

    async def count(self, *, index: str, body: Mapping[str, Any]) -> Mapping[str, Any]:  # type: ignore[override]
        return Cluster.count(self, index=index, body=body)


def nested_cluster(through: str, documents: Sequence[Stored]) -> Cluster:
    return (AsyncNestedCluster if through == 'async' else NestedCluster)(documents)


def is_draw(body: Mapping[str, Any]) -> bool:
    """Whether a search is a draw of the nearest documents, in any engine's form."""
    query = body.get('query', {})
    return 'knn' in body or 'knn' in query or 'nested' in query


def wrapped(draw: Mapping[str, Any]) -> dict[str, Any]:
    """A flat table's OpenSearch draw as PRD-D26 has a nested table send it: its knn clause, on the nested field's
    path, inside a `nested` query on `chunks` scored by the best chunk, and nothing else changed."""
    [(name, spec)] = draw['query']['knn'].items()
    assert name == FIELD, name
    knn = {'knn': {NESTED_FIELD: spec}}
    return {**draw, 'query': {'nested': {'path': NESTED, 'score_mode': 'max', 'query': knn}}}


#: Requests a nested table answers as a flat one: the table of a vector field (`vector_table` or `fusing`), the
#: documents, the request and the keywords of `fetch`
AS_FLAT = [
    pytest.param(
        vector_table,
        DOCUMENTS,
        request(*NAMES, search={'value': 'red'}),
        {'scope': SCOPE, **nearest(QUERY)},
        id='a draw under the base filter, the scope and a search',
    ),
    pytest.param(
        fusing,
        FUSION_DOCUMENTS,
        request(*NAMES, column_search={'team': {'value': 'red'}}),
        {'scope': SCOPE, **nearest(QUERY), **fused_text('kiwi')},
        id='a draw fused with a text half',
    ),
    pytest.param(
        lambda **options: vector_table(vector={'top_k': 3}, **options),
        PANE_DOCUMENTS,
        request(*NAMES, searchPanes={'team': ['red']}, searchPanesLast='team', **CASCADE),
        nearest(QUERY),
        id="the last pane's own draw",
    ),
]


@THROUGH
@pytest.mark.parametrize(('table', 'documents', 'params', 'keywords'), AS_FLAT)
async def test_on_opensearch_nested_vectors_wrap_each_draw_in_a_nested_query_of_the_best_chunk_and_change_nothing_else(
    through: str,
    table: Callable[..., SearchTable],
    documents: Sequence[Stored],
    params: DTParams,
    keywords: dict[str, Any],
):
    """PRD-D26, PRD-F49, PRD-F50, PRD-R8: a table that names the nested field `chunks` and declares `chunks.embedding`
    answers what a flat table of `embedding` answers over the same documents (each document's nearest chunk scores as
    its flat vector), through `fetch_sync` and `fetch`: each draw, the request's and the last pane's own, is the flat
    draw's knn clause on `chunks.embedding` inside `{"nested": {"path": "chunks", "score_mode": "max", "query": ...}}`,
    its `filter` inside the knn clause, and every other search (the text half, the page of `ids`, the counts) is the
    flat table's. Catches today's knn query sent on a nested field (OpenSearch answers it with no hit and no error),
    the filter moved beside the `nested` query (a post-filter: a short page), a text half or a page that nesting
    changes, and a body other than PRD-D26's (spike #601's: `score_mode` `max`, which 3.10.0 ranks as its default,
    `NestedCluster`, so that only the body holds it)."""
    flat, nested = cluster(through, documents), nested_cluster(through, documents)
    expected = await fetched(table(), params, flat, **keywords)
    assert row_keys(expected) != []
    answered = await fetched(table(field=NESTED_FIELD, nested_vectors=NESTED), params, nested, **keywords)
    assert answered == expected
    assert [body for body in nested.searches if is_draw(body)] == [
        wrapped(body) for body in flat.searches if is_draw(body)
    ]
    assert [body for body in nested.searches if not is_draw(body)] == [
        body for body in flat.searches if not is_draw(body)
    ]
    assert nested.counts == flat.counts


@THROUGH
@pytest.mark.parametrize(('table', 'documents', 'params', 'keywords'), AS_FLAT)
async def test_on_elasticsearch_nested_vectors_change_only_the_knn_field_to_its_path(
    through: str,
    table: Callable[..., SearchTable],
    documents: Sequence[Stored],
    params: DTParams,
    keywords: dict[str, Any],
):
    """PRD-D26, PRD-D25: on Elasticsearch, whose top-level `knn` on a nested field's path ranks each document by its
    nearest vector on its own (spike #601), a nested table answers and sends what a flat table does, with the knn's
    `field` `chunks.embedding` alone changed: no `nested` query, no `query` beside the knn, the same `k`,
    `num_candidates`, filter, sort and page. Catches OpenSearch's `nested` query sent to Elasticsearch, and a body
    that nesting changes otherwise."""
    expected, flat = await elastic_fetched(table(), params, through, documents, **keywords)
    assert row_keys(expected) != []
    answered, nested = await elastic_fetched(
        table(field=NESTED_FIELD, nested_vectors=NESTED),
        params,
        through,
        documents,
        vector_field=NESTED_FIELD,
        **keywords,
    )
    assert answered == expected
    assert nested.searches == [
        {**body, 'knn': {**body['knn'], 'field': NESTED_FIELD}} if 'knn' in body else body for body in flat.searches
    ]
    assert nested.counts == flat.counts


def nested_declared(field: str = NESTED_FIELD, *, vector: bool = True, **options: Any) -> SearchTable:
    """`COLUMNS` on `docs` declaring ``field`` of 3 dimensions (no `vector_search` when ``vector`` is False)."""
    vector_search = VectorSearch(field, 3) if vector else None
    return SearchTable('docs', COLUMNS, unique_key='id', vector_search=vector_search, **options)


@pytest.mark.parametrize(
    ('field', 'options', 'error', 'named'),
    [
        pytest.param(
            NESTED_FIELD, {'vector': False, 'nested_vectors': NESTED}, TypeError, 'vector_search', id='no-vector_search'
        ),
        pytest.param(NESTED_FIELD, {'nested_vectors': ''}, ValueError, 'nested_vectors', id='empty'),
        pytest.param(NESTED_FIELD, {'nested_vectors': cast('Any', 1)}, TypeError, 'nested_vectors', id='no-str'),
        pytest.param('embedding', {'nested_vectors': NESTED}, ValueError, 'nested_vectors', id='a-field-outside-it'),
        pytest.param(
            'chunksx.embedding', {'nested_vectors': NESTED}, ValueError, 'nested_vectors', id='a-field-of-a-longer-name'
        ),
        pytest.param(NESTED, {'nested_vectors': NESTED}, ValueError, 'nested_vectors', id='the-nested-field-itself'),
    ],
)
def test_a_nested_vectors_declaration_that_breaks_a_rule_raises_when_the_table_is_built(
    field: str, options: dict[str, Any], error: type[Exception], named: str
):
    """PRD-D26: `nested_vectors` without `vector_search` (`TypeError`), an empty one (`ValueError`), one that is no
    `str` (`TypeError`), and a `field` that is not a path inside it (`ValueError`): a field outside it, one whose
    first name only starts with it (`chunksx.embedding` is not inside `chunks`), and the nested field itself, each
    raises when the table is built, naming what to change. A table of `chunks.embedding` inside `chunks` is built
    first, so that each error is the mistake's own. Catches a mistake left to the first request (OpenSearch answers a
    knn query on a field outside the `nested` path with no hit and no error), a prefix test without the dot, and a
    number taken for a name."""
    nested_declared(nested_vectors=NESTED)
    with pytest.raises(error) as raised:
        nested_declared(field, **options)
    assert named in str(raised.value), str(raised.value)


def field_mappings(vector_field: str, by_index: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """A `get_field_mapping` answer for a dotted ``vector_field``: each index with its full name and its mapping under
    its leaf name (spike #601: the same for a nested and an object field)."""
    leaf = vector_field.rpartition('.')[2]
    return {
        index: {'mappings': {vector_field: {'full_name': vector_field, 'mapping': {leaf: dict(mapping)}}}}
        for index, mapping in by_index.items()
    }


def mapping_tree(vector_field: str, nested: Sequence[str], vector: Mapping[str, Any]) -> dict[str, Any]:
    """An index's entry of mappings (as `get_mapping` gives them) whose ``vector_field`` maps ``vector``: each object field on its path
    is `nested` where ``nested`` names its path, else a plain object, which the answer gives no `type` (MEASURED on
    OpenSearch 3.10.0 for one mapped `"type": "object"` too)."""
    *parents, leaf = vector_field.split('.')
    properties: dict[str, Any] = {leaf: dict(vector)}
    for depth in range(len(parents), 0, -1):
        entry: dict[str, Any] = {'properties': properties}
        if '.'.join(parents[:depth]) in nested:
            entry = {'type': 'nested', **entry}
        properties = {parents[depth - 1]: entry}
    return {'mappings': {'properties': {'id': {'type': 'keyword'}, **properties}}}


def nested_check_table(field: str = NESTED_FIELD, nested_vectors: str | None = None) -> SearchTable:
    """`vector_table` of ``field``, with ``nested_vectors`` when it names one."""
    options: dict[str, Any] = {} if nested_vectors is None else {'nested_vectors': nested_vectors}
    return vector_table(field=field, **options)


@pytest.mark.parametrize(
    ('nested_vectors', 'nested'),
    [
        pytest.param(NESTED, (NESTED,), id='a-nested-field-nested_vectors-names'),
        pytest.param(None, (), id='an-object-field-and-no-nested_vectors'),
    ],
)
async def test_a_dotted_field_whose_path_fits_nested_vectors_reads_the_path_once_and_returns_true(
    nested_vectors: str | None, nested: tuple[str, ...], caplog: pytest.LogCaptureFixture
):
    """PRD-D25, PRD-D26: for `chunks.embedding` the check reads the vector field as for any field (one
    `get_field_mapping` call) and the type of `chunks` with one `field_caps` call on the table's index; a nested
    `chunks` that `nested_vectors` names, and a plain object `chunks` with no `nested_vectors` (a dotted field as
    today), return True through both checks and log nothing. Catches the path not read (get_field_mapping answers a
    nested and an object field alike), and a fitting path, or a plain object, reported."""
    answer = field_mappings(NESTED_FIELD, {'docs-1': knn_mapping()})
    tree = {'docs-1': mapping_tree(NESTED_FIELD, nested, knn_mapping())}
    searched = nested_check_table(nested_vectors=nested_vectors)
    client, async_client = Mapped(answer, tree=tree), AsyncMapped(answer, tree=tree)
    caplog.set_level(logging.DEBUG, logger='datatables_backend')
    assert searched.check_vector_search_sync(cast('Any', client)) is True
    assert await searched.check_vector_search(cast('Any', async_client)) is True
    assert client.indices.asked == async_client.indices.inner.asked == [('docs', [NESTED_FIELD])]
    assert client.indices.mapped == async_client.indices.inner.mapped == ['docs']
    assert caplog.records == []


@pytest.mark.parametrize(
    ('nested_vectors', 'nested', 'named'),
    [
        pytest.param(
            None, {'docs-1': (NESTED,)}, ("nested_vectors='chunks'",), id='a-nested-field-nested_vectors-does-not-name'
        ),
        pytest.param(NESTED, {'docs-1': ()}, ('docs-1', 'chunks'), id='nested_vectors-naming-an-object-field'),
        pytest.param(
            NESTED, {'docs-1': (NESTED,), 'docs-2': ()}, ('docs-2',), id='nested-in-one-index-an-object-in-the-other'
        ),
        pytest.param(
            None,
            {'docs-1': (NESTED,), 'docs-2': ()},
            ('docs-1', "nested_vectors='chunks'"),
            id='the-same-indices-without-nested_vectors',
        ),
    ],
)
def test_on_opensearch_a_path_that_contradicts_nested_vectors_is_a_schema_error(
    nested_vectors: str | None, nested: dict[str, tuple[str, ...]], named: tuple[str, ...]
):
    """PRD-D25, PRD-D26: on OpenSearch, through both checks, a nested `chunks` that `nested_vectors` does not name
    (its requests find no row, without an error) raises `SchemaError` naming the fix `nested_vectors='chunks'`, and
    `nested_vectors` naming a plain object (which OpenSearch refuses with a 400) raises naming the index and the
    field; each index is read, so a `chunks` nested in `docs-1` and an object in `docs-2` is a finding of the index
    that contradicts the declaration, whichever that is. Catches the silent no-row request let through to production,
    the first index alone read, and a message without the index or the fix."""
    vectors = {index: knn_mapping() for index in nested}
    answer = field_mappings(NESTED_FIELD, vectors)
    tree = {index: mapping_tree(NESTED_FIELD, paths, knn_mapping()) for index, paths in nested.items()}
    searched = nested_check_table(nested_vectors=nested_vectors)
    for raising in (
        lambda: searched.check_vector_search_sync(cast('Any', Mapped(answer, tree=tree))),
        lambda: asyncio.run(searched.check_vector_search(cast('Any', AsyncMapped(answer, tree=tree)))),
    ):
        with pytest.raises(SchemaError) as raised:
            raising()
        message = str(raised.value)
        assert [name for name in named if name not in message] == [], message


@pytest.mark.parametrize(
    ('nested_vectors', 'nested', 'expected', 'named'),
    [
        pytest.param(NESTED, (NESTED,), True, None, id='a-nested-field-nested_vectors-names'),
        pytest.param(None, (), True, None, id='an-object-field-and-no-nested_vectors'),
        pytest.param(
            None, (NESTED,), False, "nested_vectors='chunks'", id='a-nested-field-nested_vectors-does-not-name'
        ),
        pytest.param(NESTED, (), False, 'chunks', id='nested_vectors-naming-an-object-field'),
    ],
)
async def test_on_elasticsearch_a_path_that_contradicts_nested_vectors_returns_false_with_one_warning(
    nested_vectors: str | None,
    nested: tuple[str, ...],
    expected: bool,
    named: str | None,
    caplog: pytest.LogCaptureFixture,
):
    """PRD-D25, PRD-D26: Elasticsearch answers a nested field's path either way (its top-level knn), so with
    elasticsearch-py's client the two contradictions OpenSearch raises for each return False through both checks with
    one WARNING `datatables_vector_search_check`, naming the fix or the field, and the two fitting paths return True and
    log nothing; each reads `chunks` with one `field_caps` call. Catches OpenSearch's `SchemaError` raised for a
    table whose requests answer, a contradiction passed without a word, and the path not read on Elasticsearch."""
    answer = field_mappings(NESTED_FIELD, {'docs-1': dense_mapping()})
    tree = {'docs-1': mapping_tree(NESTED_FIELD, nested, dense_mapping())}
    searched = nested_check_table(nested_vectors=nested_vectors)
    caplog.set_level(logging.DEBUG, logger='datatables_backend')
    synced, indices = elastic_check_sync(searched, answer, tree=tree)
    asynced, async_indices = await elastic_check(searched, answer, tree=tree)
    assert (synced, asynced) == (expected, expected)
    assert indices.mapped == async_indices.mapped == ['docs']
    told = [(record.levelname, record.getMessage().split(':')[0]) for record in caplog.records]
    assert told == ([] if named is None else [('WARNING', 'datatables_vector_search_check')] * 2)
    if named is not None:
        assert [record.getMessage() for record in caplog.records if named not in record.getMessage()] == []


@pytest.mark.parametrize('nested_vectors', ['chunks', 'chunks.parts'])
@pytest.mark.parametrize('engine', ['opensearch', 'elasticsearch'])
def test_a_nested_field_inside_another_on_the_path_is_a_schema_error_on_both_engines(engine: str, nested_vectors: str):
    """PRD-D25, PRD-D26: `chunks.parts.embedding` under a nested `chunks.parts` inside a nested `chunks` is not
    supported: through both checks, on OpenSearch and on Elasticsearch, `SchemaError` says so, whichever of the two
    `nested_vectors` names. Catches a nested field inside another taken for one level (its draw would rank by the
    inner level alone), and an Elasticsearch WARNING where the declaration cannot be served."""
    vector_field = 'chunks.parts.embedding'
    mapping = knn_mapping() if engine == 'opensearch' else dense_mapping()
    answer = field_mappings(vector_field, {'docs-1': mapping})
    tree = {'docs-1': mapping_tree(vector_field, ('chunks', 'chunks.parts'), mapping)}
    searched = nested_check_table(vector_field, nested_vectors)
    if engine == 'opensearch':
        checks = [
            lambda: searched.check_vector_search_sync(cast('Any', Mapped(answer, tree=tree))),
            lambda: asyncio.run(searched.check_vector_search(cast('Any', AsyncMapped(answer, tree=tree)))),
        ]
    else:
        checks = [
            lambda: elastic_check_sync(searched, answer, tree=tree),
            lambda: asyncio.run(elastic_check(searched, answer, tree=tree)),
        ]
    for raising in checks:
        with pytest.raises(SchemaError, match='supported'):
            raising()


class FieldMappingOnly:
    """A client whose `indices.get_field_mapping` answers ``answer``, and that has no `field_caps`: an app's own
    wrapper typed by `VectorMappingClient` alone."""

    def __init__(self, answer: Mapping[str, Any]):
        self.indices = Indices(answer)


def test_a_dotted_field_on_a_client_without_field_caps_is_checked_but_its_path_and_says_so(
    caplog: pytest.LogCaptureFixture,
):
    """PRD-D25, PRD-D26, #615's review: `VectorMappingClient` asks for `indices.get_field_mapping` alone, so a client
    without `field_caps` still checks a dotted field's mapping (a `dimension` of 5 against 3 raises as before) and,
    where the mapping fits, returns False with one WARNING that the path is not checked, naming `nested_vectors`.
    Catches the check raising `AttributeError` for a wrapper that passed in 2.2.0, a path left unread without a word,
    and the mapping's findings skipped with it."""
    searched = nested_check_table(nested_vectors=NESTED)
    caplog.set_level(logging.DEBUG, logger='datatables_backend')
    fitting = FieldMappingOnly(field_mappings(NESTED_FIELD, {'docs-1': knn_mapping()}))
    assert searched.check_vector_search_sync(cast('Any', fitting)) is False
    told = [record.getMessage() for record in caplog.records if 'field_caps' in record.getMessage()]
    assert len(told) == 1, told
    assert 'nested_vectors' in told[0], told
    wrong = FieldMappingOnly(field_mappings(NESTED_FIELD, {'docs-1': knn_mapping(5)}))
    with pytest.raises(SchemaError, match='dimension'):
        searched.check_vector_search_sync(cast('Any', wrong))


@pytest.mark.parametrize('dimension', [3, 5])
def test_a_refused_field_caps_leaves_the_path_unchecked_and_the_mapping_checked(
    dimension: int, caplog: pytest.LogCaptureFixture
):
    """PRD-D25, PRD-D26, #615's review: a 403 on the path's `field_caps` call does not drop the check: through both
    checks a fitting mapping returns False with one WARNING naming `indices:data/read/field_caps` (the privilege
    `check_mapping` names), and a `dimension` of 5 against 3 still raises. Catches a refusal of the path's call taken
    for a refusal of the whole check, the privilege of another call named, and the refusal raised."""
    answer = field_mappings(NESTED_FIELD, {'docs-1': knn_mapping(dimension)})
    searched = nested_check_table(nested_vectors=NESTED)
    caplog.set_level(logging.DEBUG, logger='datatables_backend')
    checks = [
        lambda: searched.check_vector_search_sync(cast('Any', Mapped(answer, caps_error=REFUSAL))),
        lambda: asyncio.run(searched.check_vector_search(cast('Any', AsyncMapped(answer, caps_error=REFUSAL)))),
    ]
    for checked in checks:
        if dimension == 5:
            with pytest.raises(SchemaError, match='dimension'):
                checked()
        else:
            assert checked() is False
    told = [record.getMessage() for record in caplog.records]
    assert len(told) == 2, told
    assert all('indices:data/read/field_caps' in message for message in told), told


#: A fitting nested mapping, as `get_field_mapping` and `field_caps` read it
FITTING = field_mappings(NESTED_FIELD, {'docs-1': knn_mapping()})
FITTING_TREE = {'docs-1': mapping_tree(NESTED_FIELD, (NESTED,), knn_mapping())}


@pytest.mark.parametrize(
    ('info', 'expected', 'named'),
    [
        pytest.param(
            opensearch_info('3.4.0'), False, ('3.4.0', '3.5.0', 'exact'), id='3.4.0-finds-no-row-under-most-filters'
        ),
        pytest.param(opensearch_info('2.19.9'), False, ('2.19.9', '3.5.0'), id='2.19.9-too'),
        pytest.param(opensearch_info('3.5.0'), True, None, id='3.5.0-the-first-measured-right'),
        pytest.param(None, False, ('no info()', '3.5.0'), id='a-client-without-info'),
        pytest.param(REFUSAL, False, ('403', 'cluster:monitor/main', '3.5.0'), id='a-refused-info'),
        pytest.param(
            TransportError(404, 'not found', {}),
            False,
            ('does not serve', '3.5.0'),
            id='an-info-the-server-does-not-serve',
        ),
        pytest.param(
            {'version': {'distribution': 'opensearch', 'number': 'x'}},
            False,
            ('not read', '3.5.0'),
            id='an-unreadable-number',
        ),
        pytest.param(opensearch_info('3.5-SNAPSHOT'), True, None, id='a-version-without-a-patch'),
    ],
)
async def test_nested_vectors_on_opensearch_before_3_5_logs_that_a_filter_finds_no_row(
    info: Any, expected: bool, named: tuple[str, ...] | None, caplog: pytest.LogCaptureFixture
):
    """PRD-D26, PRD-C21 (#615): before OpenSearch 3.5.0 a nested knn query finds no document under a filter on the
    document's fields other than exact values (MEASURED: 2.19.7 to 3.4.0 wrong, 3.5.0 to 3.10.0 right; k-NN #2990), so
    with `nested_vectors` the check reads the server's version through `info()` and, through both checks, below 3.5.0
    returns False with one WARNING naming the version found, 3.5.0 and that only exact values work; a version it cannot
    read (no `info`, a refusal, an answer without one) is one WARNING too. Catches the limit left to an empty page, a
    threshold other than the measured one, and an unread version passed as a fit."""
    searched = nested_check_table(nested_vectors=NESTED)
    caplog.set_level(logging.DEBUG, logger='datatables_backend')
    synced = searched.check_vector_search_sync(cast('Any', Mapped(FITTING, tree=FITTING_TREE, info=info)))
    asynced = await searched.check_vector_search(cast('Any', AsyncMapped(FITTING, tree=FITTING_TREE, info=info)))
    assert (synced, asynced) == (expected, expected)
    told = [record.getMessage() for record in caplog.records]
    if named is None:
        assert told == []
    else:
        assert len(told) == 2, told
        assert [message for message in told for name in named if name not in message] == [], told


def test_the_version_is_read_only_for_nested_vectors_on_opensearch():
    """PRD-D26 (#615): a table without `nested_vectors` (a plain field, and a dotted field in an object) reads no
    version, so its check is the same calls as before. Catches `info()` asked of every table, which a minimal client
    would not answer."""
    plain = Mapped(field_mappings('embedding', {'docs-1': knn_mapping()}))
    assert vector_table().check_vector_search_sync(cast('Any', plain)) is True
    dotted = Mapped(FITTING, tree={'docs-1': mapping_tree(NESTED_FIELD, (), knn_mapping())})
    assert nested_check_table().check_vector_search_sync(cast('Any', dotted)) is True
    assert (plain.infos, dotted.infos) == (0, 0)


def test_another_error_of_info_is_raised():
    """PRD-D26 (#615's re-review): only a refusal (403) or an `info()` the server does not serve (404) is "not read";
    any other failure raises, as every other call of the check does. Catches every error of `info()` swallowed."""
    searched = nested_check_table(nested_vectors=NESTED)
    failing = Mapped(FITTING, tree=FITTING_TREE, info=TransportError(500, 'boom', {}))
    with pytest.raises(TransportError):
        searched.check_vector_search_sync(cast('Any', failing))


def test_nested_vectors_whose_path_field_caps_does_not_answer_is_unchecked_and_says_so(
    caplog: pytest.LogCaptureFixture,
):
    """PRD-D26 (#615's re-review): an index that maps the vector field maps its path, so a `field_caps` answer
    without an entry for the outermost object field (as OpenSearch 3.10.0 answers `fields=chunks` asked without a
    pattern) leaves the path unchecked under `nested_vectors`: False with one WARNING naming the index, not True.
    Catches a path the answer leaves out passed as a fit."""
    searched = nested_check_table(nested_vectors=NESTED)
    caplog.set_level(logging.DEBUG, logger='datatables_backend')
    unanswered = Mapped(FITTING, tree={'docs-1': {'mappings': {'properties': {}}}})
    assert searched.check_vector_search_sync(cast('Any', unanswered)) is False
    told = [record.getMessage() for record in caplog.records]
    assert len(told) == 1, told
    assert 'docs-1' in told[0], told


USAGE = (Path(__file__).parents[1] / 'docs' / 'usage.md').read_text()
#: docs/usage.md's SearchTable declaration with a full-text ranking (PRD-F50)
(SEARCH_FUSION_BLOCK,) = [
    block
    for block in re.findall(r'```python\n(.*?)```', USAGE, re.DOTALL)
    if 'SearchTable(' in block and 'full_text_search=' in block
]


class GuideCluster(Cluster):
    """`Cluster` answering for the guide's index, `documents`."""

    def search(self, *, index: str, body: Mapping[str, Any]) -> Mapping[str, Any]:
        assert index == 'documents', index
        return super().search(index='docs', body=body)

    def count(self, *, index: str, body: Mapping[str, Any]) -> Mapping[str, Any]:
        assert index == 'documents', index
        return super().count(index='docs', body=body)


#: The guide's documents, by their knn score k1, k4, k2 (k3 has no vector); `kiwi` matches k2's title at its start and
#: k3's later, so the text half is k2, k3
GUIDE_DOCUMENTS = [
    stored('doc-1', 'k1', 'red', 'x', 0.9, title='fig jam'),
    stored('doc-2', 'k2', 'red', 'x', 0.5, title='kiwi'),
    stored('doc-3', 'k3', 'red', 'x', None, title='a kiwi tart'),
    stored('doc-4', 'k4', 'red', 'x', 0.7, title='plum'),
]


def test_the_usage_guides_searchtable_fusion_block_as_printed_ranks_the_text_by_its_match_query():
    """PRD-F50: docs/usage.md's `SearchTable` with `full_text_search`, run as printed, answers a query vector of its 768
    dimensions and the text `kiwi` with the documents fused by reciprocal rank: the nearest k1, k4, k2 and the text's
    matches k2, k3 give k2 (1/63 + 1/61), k1 (1/61), then k4 and k3 (1/62 each, k4 first by its nearest place). Catches
    a block that no longer builds, and a query that matches another field (no text match: k1, k4, k2)."""
    scope: dict[str, Any] = {
        '__name__': 'guide',
        'FullTextSearch': FullTextSearch,
        'IndexColumn': IndexColumn,
        'SearchTable': SearchTable,
        'VectorSearch': VectorSearch,
    }
    exec(compile(SEARCH_FUSION_BLOCK, 'docs/usage.md', 'exec'), scope)  # noqa: S102
    client = GuideCluster(GUIDE_DOCUMENTS)
    response = scope['documents'].fetch_sync(
        request('id', 'title'), client, query_vector=[0.5] * 768, query_text='kiwi'
    )
    assert row_keys(response) == ['k2', 'k1', 'k4', 'k3']
