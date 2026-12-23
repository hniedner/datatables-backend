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
with a flat one request by request, and the check against recorded answers of the client's `field_caps`. Last, the row
fields (#681): each row's distance (`distance_column`) and its nearest nested vector's columns (`NestedVectors`), read by
one `script_score` search after the page, which `Cluster.fields` answers by scoring each document as the engine's
script does (`FIELD_SCRIPTS`), so that the rows' distances are compared with distances reckoned by hand. What the
cluster makes of the bodies is tested in tests/test_opensearch_live.py.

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
import math
from pathlib import Path
import re
import struct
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
from datatables_backend import PartialResultError
from datatables_backend import RowHooks
from datatables_backend import SchemaError
from datatables_backend import VectorSearch
from datatables_backend import elasticsearch as elasticsearch_module
from datatables_backend import opensearch as opensearch_module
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
#: The `k` of a draw under a filter on OpenSearch (#704): the most it takes
FILTERED_K = 10_000
#: The least `k` of a draw without a filter on OpenSearch (#704)
UNFILTERED_K = 500
#: The sort of a draw on a table of the key `id`: the score, then the key (PRD-O10)
BY_SCORE_THEN_KEY = [{'_score': {'order': 'desc'}}, {'id': {'order': 'asc', 'missing': '_first'}}]
#: Numbers no log line may quote (PRD-F49: a message never quotes the vector)
SECRET = [0.123456789, 0.987654321, 1.0]


def candidates_keyword(candidates: int | None) -> dict[str, Any]:
    """`VectorSearch`'s keyword of ``candidates`` (#722), none for None."""
    return {} if candidates is None else {'candidates': candidates}


def vector_table(
    *,
    unique_key: str | tuple[str, ...] = 'id',
    vector: Mapping[str, Any] | None = None,
    index: str = 'docs',
    field: str = FIELD,
    candidates: int | None = None,
    **options: Any,
) -> SearchTable:
    """`COLUMNS` on ``index`` declaring the vector field ``field`` (`embedding`) of 3 dimensions, `top_k` 4 unless
    ``vector`` says otherwise, with ``candidates`` when it is set, under PUBLISHED unless ``options`` give another base
    filter."""
    options.setdefault('base_filter', PUBLISHED)
    declared: dict[str, Any] = {'top_k': 4, **(vector or {}), **candidates_keyword(candidates)}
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
    """The value a field holds: a `.keyword` sub-field holds its field's, and `_index` is the document's index."""
    if name == '_index':
        return document.index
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


# -- the stand-in's search of the row fields (#681) ---

#: The nested field the nested tables name, and their vector field's full path in it (PRD-D26)
NESTED = 'chunks'
NESTED_FIELD = 'chunks.embedding'

#: The script of the row fields' search, by whether the client is Elasticsearch's and by the declared distance, as
#: #681's design measured each engine (OpenSearch 2.19.7 and 3.10.0, Elasticsearch 8.19.26 and 9.5.7): a score of
#: at least 0, which Lucene requires, and never NaN, which fails the whole search, from which the distance PRD-D25
#: defines is computed back; 0 stands for no distance (a vector of no length under cosine, an inner product that is no
#: finite number). `{F}` is the vector field: `doc['F']` on OpenSearch, `'F'` on Elasticsearch. Compared whitespace
#: aside
FIELD_SCRIPTS: dict[tuple[bool, str], str] = {
    # the cosine clamped to [-1, 1] and shifted by 2: opposite vectors score 1, no distance 0
    (False, 'cosine'): "double c = cosineSimilarity(params.q, doc['{F}']); "
    'return Double.isNaN(c) ? 0.0 : Math.max(Math.min(c, 1.0), -1.0) + 2.0;',
    (False, 'l2'): "1/(1+Math.sqrt(l2Squared(params.q, doc['{F}'])))",
    (False, 'inner_product'): "double d = innerProduct(params.q, doc['{F}']); "
    'return Double.isNaN(d) || Double.isInfinite(d) ? 0.0 : d >= 0 ? d + 1 : 1 / (1 - d);',
    # Elasticsearch takes a stored vector whose squared length is within 0.001 of 1 for a unit vector in
    # `cosineSimilarity`, so the cosine is the inner product with the unit query vector over the stored vector's length,
    # read as its L2 distance from the zero vector `params.z` (MEASURED on 9.5.7, #681)
    (True, 'cosine'): "double m = l2norm(params.z, '{F}'); double c = dotProduct(params.q, '{F}') / m; "
    'return m > 0 && !Double.isInfinite(m) && !Double.isNaN(c) ? Math.max(Math.min(c, 1.0), -1.0) + 2.0 : 0.0;',
    (True, 'l2'): "1/(1+l2norm(params.q, '{F}'))",
    (True, 'inner_product'): "double d = dotProduct(params.q, '{F}'); "
    'return Double.isNaN(d) || Double.isInfinite(d) ? 0.0 : d >= 0 ? d + 1 : 1 / (1 - d);',
}


def without_space(text: str) -> str:
    return re.sub(r'\s', '', text)


def scripted(script: Mapping[str, Any], *, elastic: bool) -> tuple[str, str]:
    """The distance and the vector field of a fields search's ``script``, one of `FIELD_SCRIPTS` in the client's
    engine's form; any other fails the test that sends it."""
    for (engine, distance), source in FIELD_SCRIPTS.items():
        for name in (FIELD, NESTED_FIELD):
            if without_space(source.replace('{F}', name)) == without_space(script['source']):
                assert engine == elastic, f'a script of the other engine: {script["source"]}'
                return distance, name
    raise AssertionError(f'a script the stand-in does not evaluate: {script}')


def as_float32(number: float) -> float:
    """``number`` as the engines answer a `_score`: a single-precision float, beyond its range infinite."""
    if math.isfinite(number) and abs(number) > 3.4028235e38:
        return math.copysign(math.inf, number)
    return struct.unpack('f', struct.pack('f', number))[0]


def dot(left: Sequence[float], right: Sequence[float]) -> float:
    return sum(a * b for a, b in zip(left, right, strict=True))


def squared_gap(left: Sequence[float], right: Sequence[float]) -> float:
    """The squared L2 distance, infinite where it overflows (as `**` would raise)."""
    return sum((a - b) * (a - b) for a, b in zip(left, right, strict=True))


def engine_score(distance: str, query: Sequence[float], vector: Sequence[float]) -> float:
    """The score `FIELD_SCRIPTS`' script of ``distance`` gives ``vector``, as the engine computes it, in single
    precision."""
    if distance == 'cosine':
        lengths = math.sqrt(dot(query, query) * dot(vector, vector))
        if lengths == 0:
            return 0.0  # a vector of no length: no distance
        return as_float32(max(min(dot(query, vector) / lengths, 1.0), -1.0) + 2.0)
    if distance == 'l2':
        return as_float32(1 / (1 + math.sqrt(squared_gap(query, vector))))
    product = dot(query, vector)
    return as_float32(product + 1 if product >= 0 else 1 / (1 - product))


def reference_distance(distance: str, vector: Sequence[float], query: Sequence[float] = QUERY_FLOATS) -> float:
    """The distance PRD-D25 defines, reckoned by hand: the cosine distance, the L2 distance, the inner product
    negated."""
    if distance == 'cosine':
        return 1 - dot(query, vector) / math.sqrt(dot(query, query) * dot(vector, vector))
    if distance == 'l2':
        return math.sqrt(squared_gap(query, vector))
    return -dot(query, vector)


def close_to(gap: float | None) -> object:
    """``gap`` as a distance read back from a single-precision score equals it; None as None."""
    return None if gap is None else pytest.approx(gap, rel=1e-6, abs=1e-6)


def is_fields_search(body: Mapping[str, Any]) -> bool:
    """Whether a search is the row fields' (#681): the only one that sends a `script_score`."""
    return 'script_score' in json.dumps(body)


def value_in(source: Mapping[str, Any], path: str) -> Any:
    """The value at a dotted ``path`` of ``source``, None where it holds none."""
    found: Any = source
    for part in path.split('.'):
        if not isinstance(found, Mapping):
            return None
        found = cast('Mapping[str, Any]', found).get(part)
    return found


def included(chunk: Mapping[str, Any], includes: Sequence[str]) -> dict[str, Any]:
    """A nested inner hit's `_source` under `_source.includes` of full paths: the nested object's own fields that
    the paths name, relative to the nested object, as the engines answer them."""
    shown: dict[str, Any] = {}
    for path in includes:
        assert path.startswith(f'{NESTED}.'), f'an include outside the nested field: {path}'
        relative = path.removeprefix(f'{NESTED}.')
        value = value_in(chunk, relative)
        if value is None:
            continue
        *parents, leaf_name = relative.split('.')
        place = shown
        for part in parents:
            place = place.setdefault(part, {})
        place[leaf_name] = value
    return shown


class Cluster:
    """Answers the searches and counts of the index `docs` over ``documents`` as the module docstring says, and keeps
    every body it was sent. The row fields' search (#681) is answered by `fields`; ``canned`` gives a document's
    `_score` there by its `_id` instead of the script's, and ``partial`` answers it from one shard of two."""

    #: The client is Elasticsearch's: the fields search's script takes its form
    elastic = False

    def __init__(self, documents: Sequence[Stored] = DOCUMENTS):
        self.documents = list(documents)
        self.searches: list[Mapping[str, Any]] = []
        self.counts: list[Mapping[str, Any]] = []
        self.canned: dict[str, float] | None = None
        self.partial = False

    def found(self, query: Mapping[str, Any]) -> list[Stored]:
        return [document for document in self.documents if not document.gone and matches(query, document)]

    def fields(self, body: Mapping[str, Any]) -> Mapping[str, Any]:
        """The row fields' search (#681): a `script_score` over the documents its query finds (each must hold the
        vector field, or the engine fails the script), or a `bool` of document filters and one `nested` query of a
        `script_score` over the chunks with a vector, scored by the best chunk, with its `inner_hits` of size 1;
        every hit by its score, then as stored, at most `size`, with no `_source`."""
        assert body['_source'] is False, body
        query = body['query']
        if 'script_score' in query:
            scored = self.flat_scores(query['script_score'])
        else:
            scored = self.nested_scores(query['bool'])
        ordered = sorted(scored, key=lambda each: -each[1])[: body['size']]
        hits = [
            {'_index': document.index, '_id': document.doc_id, '_score': score, **inner}
            for document, score, inner in ordered
        ]
        found = answer(hits, len(scored))
        if self.partial:
            found['_shards'] = {'total': 2, 'successful': 1, 'failed': 1}
        return found

    def flat_scores(self, spec: Mapping[str, Any]) -> list[tuple[Stored, float, dict[str, Any]]]:
        distance, name = scripted(spec['script'], elastic=self.elastic)
        query_floats = spec['script']['params']['q']
        scored: list[tuple[Stored, float, dict[str, Any]]] = []
        for document in self.found(spec['query']):
            vector = held(document, name)
            assert vector is not None, f'the engine fails a script on a document without {name}: {spec["query"]}'
            canned = None if self.canned is None else self.canned.get(document.doc_id)
            scored.append((document, engine_score(distance, query_floats, vector) if canned is None else canned, {}))
        return scored

    def nested_scores(self, spec: Mapping[str, Any]) -> list[tuple[Stored, float, dict[str, Any]]]:
        assert set(spec) == {'filter', 'must'}, spec
        [clause] = listed(spec['must'])
        nested = clause['nested']
        assert (nested['path'], nested['score_mode']) == (NESTED, 'max'), nested
        inner = nested['query']['script_score']
        distance, name = scripted(inner['script'], elastic=self.elastic)
        assert conjuncts(inner['query']) == [json.dumps({'exists': {'field': name}})], inner['query']
        shown = nested.get('inner_hits')  # none where the table shows no nested column
        if shown is not None:
            assert shown['size'] == 1, shown
            assert 'docvalue_fields' not in shown, f'the columns are read from _source alone: {shown}'
        source = False if shown is None else shown.get('_source', True)
        assert source is False or set(source) == {'includes'}, shown
        relative = name.removeprefix(f'{NESTED}.')
        query_floats = inner['script']['params']['q']
        scored: list[tuple[Stored, float, dict[str, Any]]] = []
        for document in self.found({'bool': {'filter': spec['filter']}}):
            chunks = [
                (-engine_score(distance, query_floats, chunk[relative]), offset, chunk)
                for offset, chunk in enumerate(document.source.get(NESTED, []))
                if chunk.get(relative) is not None
            ]
            if not chunks:
                continue  # no chunk holds a vector: the nested query does not match
            negated, offset, chunk = min(chunks, key=lambda each: each[:2])  # a tie: the earlier chunk (MEASURED)
            inner_hit: dict[str, Any] = {
                '_index': document.index,
                '_id': document.doc_id,
                '_nested': {'field': NESTED, 'offset': offset},
                '_score': -negated,
            }
            if source is not False:
                inner_hit['_source'] = included(chunk, source['includes'])
            hits = {'total': {'value': len(chunks), 'relation': 'eq'}, 'max_score': -negated, 'hits': [inner_hit]}
            inner_hits = {} if shown is None else {'inner_hits': {shown.get('name', NESTED): {'hits': hits}}}
            scored.append((document, -negated, inner_hits))
        return scored

    def search(self, *, index: str, body: Mapping[str, Any]) -> Mapping[str, Any]:
        assert index == 'docs'
        json.dumps(body)  # a client sends JSON: a value no encoder writes fails here
        self.searches.append(body)
        if is_fields_search(body):
            return self.fields(body)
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
    """The searches that read rows: neither a draw, nor a text half, nor a search of aggregations, nor the search of
    the row fields (#681)."""
    return [
        body
        for body in client.searches
        if 'knn' not in body['query']
        and not aggregations_of(body)
        and not is_text_half(body)
        and not is_fields_search(body)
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
    ],
)
def test_a_vector_declaration_the_search_engine_cannot_answer_raises_value_error_when_the_table_is_built(
    declared: dict[str, Any], options: dict[str, Any], named: tuple[str, ...]
):
    """PRD-D25: on `SearchTable` a set `max_exact_rows` or `extension_schema`, `vector_type='halfvec'`, a `top_k`
    above the table's `max_result_window` and the `field` `_id` raise `ValueError` when the table is built, naming
    what to change: the engines have no exact side, no extension and no half precision in this release, a draw past
    the window fails on the cluster, and `_id` is no vector field. Catches a declaration taken and ignored (a
    `max_exact_rows` that promises exact rows the engine does not give) and one left to fail at the first request.
    A `distance_column` is taken (#681, the row fields' section)."""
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
    """PRD-D25, PRD-F49: the other side of the window's bound: a `top_k` equal to `max_result_window` is built, and the
    draw asks for that many hits, while its `k` under a filter is 10,000, past the window, which bounds the hits
    returned and not `k` (MEASURED on OpenSearch 3.10.0 under an index's `max_result_window` of 50). Catches the bound
    off by one, and `k` cut at the window."""
    client = Cluster()
    vector_table(vector={'top_k': 5}, max_result_window=5).fetch_sync(
        request(*NAMES), client, scope=SCOPE, **nearest(QUERY)
    )
    [draw] = draws(client)
    assert (draw['size'], knn_of(draw)['k']) == (5, FILTERED_K)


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
        pytest.param(True, nearest([1.0, 2.0]), ValueError, 'dimensions', id='a-number-too-few'),
        pytest.param(True, nearest([1.0, 2.0, 3.0, 4.0]), ValueError, 'dimensions', id='a-number-too-many'),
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
    scope, sends one knn search on the declared field: `size` is `top_k` and `k` 10,000 (#704), the vector is the app's
    numbers as floats (Fractions here, which no JSON encoder writes), the knn `filter` holds exactly the clauses the
    request's query holds without a vector (the base filter, the scope and the search: the search text keeps its
    meaning), the sort is the score descending, then the key ascending, and it asks for no `_source` and no total. The
    rows are the nearest red documents. Catches a filter applied after the draw (a `post_filter`, or the page's alone: a
    short page while nearer matching rows exist), a filter that drops the scope or the search, the vector sent as the
    app passed it, a draw sized by the page, ties left to the engine, and a draw that reads every document's source."""
    params = request(*NAMES, search={'value': 'red'})
    client = cluster(through)
    response = await fetched(vector_table(), params, client, scope=SCOPE, **nearest(QUERY))
    assert row_keys(response) == ['k3', 'k4', 'k1']
    [draw] = draws(client)
    spec = knn_of(draw)
    assert (draw['size'], spec['k']) == (4, FILTERED_K)
    assert list(spec['vector']) == QUERY_FLOATS
    assert conjuncts(spec['filter']) == conjuncts(plain_page(params, scope=SCOPE)['query'])
    assert sort_fields(draw['sort']) == [('_score', 'desc'), ('id', 'asc')]
    assert (draw['_source'], draw['track_total_hits']) == (False, False)


def test_a_draw_under_no_filter_at_all_carries_none():
    """PRD-F49: with no base filter, no scope and nothing the request filters, the knn clause holds no `filter`, and
    the nearest documents of the whole index come back, 4 of the 7 with a vector; the whole body is pinned.
    Catches an empty `bool` or a `match_all` sent as the filter, which turns OpenSearch's approximate search into a
    filtered one, and a draw whose `size` follows a `k` above `top_k` (7 rows)."""
    client = Cluster()
    response = vector_table(base_filter=None).fetch_sync(request(*NAMES), client, **nearest(QUERY))
    assert row_keys(response) == ['k7', 'k8', 'k2', 'k5']
    [draw] = draws(client)
    assert draw == {
        'size': 4,
        'query': {'knn': {FIELD: {'vector': QUERY_FLOATS, 'k': UNFILTERED_K}}},
        'sort': BY_SCORE_THEN_KEY,
        '_source': False,
        'track_total_hits': False,
    }


@pytest.mark.parametrize(
    ('top_k', 'candidates', 'neighbours'),
    [
        pytest.param(1, None, 500, id='at-least-500'),
        pytest.param(250, None, 500, id='the-largest-top_k-on-the-floor'),
        pytest.param(251, None, 502, id='twice-top_k-just-past-the-floor'),
        pytest.param(1000, None, 2000, id='the-largest-top_k'),
        pytest.param(250, 250, 250, id='candidates-at-top_k'),
        pytest.param(1, 10_000, 10_000, id='candidates-at-10,000'),
    ],
)
def test_on_opensearch_a_draw_without_a_filter_asks_for_twice_top_k_neighbours_and_at_least_500_or_for_candidates(
    top_k: int, candidates: int | None, neighbours: int
):
    """PRD-F49, #704: under no filter at all OpenSearch is asked for `max(500, 2 * top_k)` neighbours, `size` stays
    `top_k` and the whole body is pinned, so that the rows and `recordsFiltered` are at most `top_k` though the engine
    finds more (one of the 7 documents with a vector at `top_k` 1). Catches `k` left at `top_k`, whose answer can miss
    every one of the nearest documents, the floor or the factor off, the filtered draw's 10,000 asked for without a
    filter, and `size` raised with `k`. At the largest `top_k` the declaration takes `k` is 2,000, so the engine's
    bound of 10,000 is never reached. `candidates` (#722) is taken at both of its bounds, `top_k` and 10,000, and is
    the `k` as declared: catches a bound off by one, and a `k` raised to the floor of 500."""
    client = Cluster()
    searched = vector_table(vector={'top_k': top_k}, candidates=candidates, base_filter=None)
    response = searched.fetch_sync(request(*NAMES), client, **nearest(QUERY))
    [draw] = draws(client)
    assert draw == {
        'size': top_k,
        'query': {'knn': {FIELD: {'vector': QUERY_FLOATS, 'k': neighbours}}},
        'sort': BY_SCORE_THEN_KEY,
        '_source': False,
        'track_total_hits': False,
    }
    assert (len(response.data), response.recordsFiltered) == (min(top_k, 7), min(top_k, 7))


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
    `datatables_nearest_rows_lost` on the library's logger gives the number lost, never the vector. Catches a lost row
    dropped without a word, one told on a logger the app does not listen to, and a log line that quotes the vector."""
    documents = [replace(each, gone=True) if each.doc_id == 'doc-5' else each for each in DOCUMENTS]
    caplog.set_level(logging.DEBUG, logger='datatables_backend')
    response = vector_table().fetch_sync(request(*NAMES), Cluster(documents), scope=SCOPE, **nearest(SECRET))
    assert (row_keys(response), response.recordsFiltered) == (['k2', 'k3', 'k4'], 4)
    told = [record for record in caplog.records if record.getMessage().startswith('datatables_nearest_rows_lost')]
    assert [(record.name, record.levelname, getattr(record, 'lost', None)) for record in told] == [
        ('datatables_backend', 'WARNING', 1)
    ]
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


def by_mode(**keys: str) -> dict[str, Any]:
    """A `knn_vector` field's mapping without a method, its space and ``keys`` (`mode`, `compression_level`) at the top
    level, as OpenSearch takes them."""
    return {'type': 'knn_vector', 'dimension': 3, 'space_type': 'cosinesimil', **keys}


def by_encoder(encoder: dict[str, Any], engine: str = 'faiss') -> dict[str, Any]:
    """A `knn_vector` field's mapping whose own method on ``engine`` names ``encoder``."""
    method = {'name': 'hnsw', 'engine': engine, 'space_type': 'cosinesimil', 'parameters': {'encoder': encoder}}
    return {'type': 'knn_vector', 'dimension': 3, 'method': method}


@pytest.mark.parametrize(
    ('candidates', 'by_index', 'named'),
    [
        pytest.param(None, {'docs-1': by_mode(mode='on_disk')}, ['docs-1'], id='on_disk'),
        *(
            pytest.param(None, {'docs-1': by_mode(compression_level=level)}, ['docs-1'], id=level)
            for level in ('4x', '8x', '16x', '32x', '64x')
        ),
        pytest.param(
            None,
            {'docs-1': by_mode(mode='on_disk', compression_level='32x'), 'docs-2': by_mode(mode='on_disk')},
            ['docs-1', 'docs-2'],
            id='one-for-each-index-under-both-keys-too',
        ),
        pytest.param(
            None, {'docs-1': by_mode(), 'docs-2': by_mode(compression_level='16x')}, ['docs-2'], id='the-second-alone'
        ),
        pytest.param(None, {'docs-1': by_mode(compression_level='1x')}, [], id='1x'),
        pytest.param(None, {'docs-1': by_mode(compression_level='2x')}, [], id='2x'),
        pytest.param(500, {'docs-1': by_mode(mode='on_disk', compression_level='32x')}, [], id='candidates-set'),
        pytest.param(None, {'docs-1': by_mode(mode='on_disk', compression_level='2x')}, [], id='on-disk-at-2x'),
        pytest.param(None, {'docs-1': by_mode(mode='in_memory', compression_level='4x')}, [], id='in-memory-at-4x'),
        pytest.param(None, {'docs-1': by_mode(mode='on_disk', compression_level='1x')}, [], id='on-disk-at-1x'),
        pytest.param(
            None, {'docs-1': by_mode(mode='in_memory', compression_level='8x')}, ['docs-1'], id='in-memory-at-8x'
        ),
        *(
            pytest.param(
                None,
                {'docs-1': by_encoder({'name': 'sq', 'parameters': {'bits': bits}}, engine)},
                ['docs-1'],
                id=f'{engine}-sq-{bits}-bit',
            )
            for engine in ('faiss', 'lucene')
            for bits in (1, 2, 4)
        ),
        *(
            pytest.param(
                None,
                {'docs-1': by_encoder({'name': 'binary', 'parameters': {'bits': bits}})},
                [],
                id=f'binary-{bits}-bit',
            )
            for bits in (1, 2, 4)
        ),
        pytest.param(None, {'docs-1': by_encoder({'name': 'sq', 'parameters': {'bits': 16}})}, [], id='sq-16-bits'),
        pytest.param(None, {'docs-1': by_encoder({'name': 'flat'})}, [], id='an-encoder-without-bits'),
        pytest.param(
            None,
            {'docs-1': {**by_encoder({'name': 'binary', 'parameters': {'bits': 1}}), 'compression_level': '32x'}},
            ['docs-1'],
            id='binary-with-its-level',
        ),
        pytest.param(
            None,
            {'docs-1': by_mode() | {'method': {'name': 'flat', 'engine': 'lucene', 'space_type': 'cosinesimil'}}},
            ['docs-1'],
            id='the-flat-method',
        ),
    ],
)
async def test_the_check_names_candidates_once_for_each_index_that_keeps_the_vectors_compressed(
    candidates: int | None, by_index: dict[str, Any], named: list[str], caplog: pytest.LogCaptureFixture
):
    """PRD-D25, #722: for a field an index maps `mode: on_disk` or with a `compression_level` of 4x to 64x, each check
    logs one INFO `datatables_vector_search_candidates` for that index, naming the field, the index and `candidates`, and
    still returns True; so it does for the `sq` encoder at 1, 2 or 4 bits, on `faiss` and on `lucene`, which OpenSearch scores
    again without either key, and for the `flat` method, which is compressed unasked, but for the `binary` encoder only
    with a level, without which OpenSearch does not score it again (#739). It logs nothing at 1x or 2x, nor at 4x under `mode: in_memory`, nor where `candidates` is set. A mapping without either key, and
    Elasticsearch's quantized `dense_vector`, stay silent in the tests of a fitting mapping. Catches a level or the
    mode left out, a record per key instead of per index, only the first index read, the finding raised, logged as a
    WARNING or turned into False (which would read as a declaration that is not checked), an index compressed unlike
    another taken for a field mapped two ways, and an adopter who has set `candidates` told to set it."""
    searched = vector_table(candidates=candidates)
    answer = json.loads(json.dumps(mappings(by_index)))  # as a client reads it: no string is the source's own
    caplog.set_level(logging.DEBUG, logger='datatables_backend')
    assert searched.check_vector_search_sync(cast('Any', Mapped(answer))) is True
    synced = list(caplog.records)
    caplog.clear()
    assert await searched.check_vector_search(cast('Any', AsyncMapped(answer))) is True
    for records in (synced, caplog.records):
        assert [(record.name, record.levelname) for record in records] == [('datatables_backend', 'INFO')] * len(named)
        for index, record in zip(named, records, strict=True):
            message = record.getMessage()
            assert message.startswith('datatables_vector_search_candidates:'), message
            assert [name for name in (FIELD, index, 'candidates') if name not in message] == [], message
            told = vars(record)
            assert (told['vector_field'], told['index']) == (FIELD, index)


async def test_the_check_that_raises_does_not_name_candidates(caplog: pytest.LogCaptureFixture):
    """PRD-D25, #739: a compressed field of other dimensions than declared raises `SchemaError` from each check and logs
    nothing. Catches an INFO about the speed of a field whose requests fail, beside the error that says so."""
    answer = mappings({'docs-1': {**by_mode(mode='on_disk'), 'dimension': 4}})
    caplog.set_level(logging.DEBUG, logger='datatables_backend')
    with pytest.raises(SchemaError):
        vector_table().check_vector_search_sync(cast('Any', Mapped(answer)))
    with pytest.raises(SchemaError):
        await vector_table().check_vector_search(cast('Any', AsyncMapped(answer)))
    assert caplog.records == []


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
    elastic = True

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


async def elastic_answered(
    searched: SearchTable, params: DTParams, recorded: ElasticCluster, **keywords: Any
) -> DTResponse:
    """The answer of `fetch`, for an `AsyncElasticCluster`, or `fetch_sync` with elasticsearch-py's client of that kind,
    whose `search` and `count` ``recorded`` answers."""
    if not isinstance(recorded, AsyncElasticCluster):
        client = Elasticsearch(UNREACHABLE)
        vars(client).update(search=recorded.search, count=recorded.count)
        try:
            return searched.fetch_sync(params, client, **keywords)
        finally:
            client.close()
    async_client = AsyncElasticsearch(UNREACHABLE)
    vars(async_client).update(search=recorded.search, count=recorded.count)
    try:
        return await searched.fetch(params, async_client, **keywords)
    finally:
        await async_client.close()


def elastic_cluster(through: str, documents: Sequence[Stored] = DOCUMENTS) -> ElasticCluster:
    return (AsyncElasticCluster if through == 'async' else ElasticCluster)(documents)


async def elastic_fetched(
    searched: SearchTable,
    params: DTParams,
    through: str,
    documents: Sequence[Stored] = DOCUMENTS,
    *,
    vector_field: str = FIELD,
    **keywords: Any,
) -> tuple[DTResponse, ElasticCluster]:
    """`elastic_answered` through `fetch_sync` (``through`` 'sync') or `fetch` by an `ElasticCluster` of ``documents``
    and ``vector_field``, and that stand-in."""
    recorded = elastic_cluster(through, documents)
    recorded.vector_field = vector_field
    return await elastic_answered(searched, params, recorded, **keywords), recorded


def test_a_client_of_an_apps_class_derived_from_elasticsearch_is_sent_elasticsearchs_draw():
    """PRD-D25, #721: an app that derives its client from elasticsearch-py's (to add a header, say) gets
    Elasticsearch's form of the draw. Catches the engine told by the class's own module alone, which sends it
    OpenSearch's query-level `knn`: Elasticsearch refuses that body."""

    class OwnClient(Elasticsearch):
        pass

    recorded = ElasticCluster(DOCUMENTS)
    client = OwnClient(UNREACHABLE)
    vars(client).update(search=recorded.search, count=recorded.count)
    try:
        response = vector_table().fetch_sync(request(*NAMES), client, **nearest(QUERY))
    finally:
        client.close()
    assert response.error is None, response.error
    assert len(elastic_draws(recorded)) == 1


def elastic_draws(client: Cluster) -> list[Mapping[str, Any]]:
    """The top-level knn searches, in the order sent."""
    return [body for body in client.searches if 'knn' in body]


def knn_filters(spec: Mapping[str, Any]) -> list[str]:
    """The clauses of a top-level knn clause's `filter`, one query or a list, as `conjuncts` reads them."""
    return conjuncts({'bool': {'filter': listed(spec.get('filter', []))}})


@THROUGH
async def test_on_elasticsearch_the_draw_is_one_top_level_knn_search_and_records_filtered_its_hits(through: str):
    """PRD-D25, PRD-F49, PRD-C21, decision 029: with elasticsearch-py's client the draw takes Elasticsearch's form:
    one search whose top-level `knn` names the field, the app's numbers as floats in `query_vector`, a `k` and
    `num_candidates` of 2,000 and as `filter` exactly the clauses the request's query holds without a vector (the base
    filter, the scope, the search for `red`), beside `size` `top_k`, the score then the key as the sort, no `_source`
    and no total; the page finds the 3 hits again by `_id` under the same filters, and `recordsFiltered` is those 3
    hits, not the `k` Elasticsearch reports as `hits.total`. Catches OpenSearch's query-level knn sent to
    Elasticsearch (refused there), the filters sent as a `query` beside the knn (whose matches Elasticsearch adds to the
    hits) or dropped, no `num_candidates` (Elasticsearch's own default, 1.5 times k, below the measured recall), and
    `hits.total` read as the filtered count."""
    params = request(*NAMES, search={'value': 'red'})
    response, client = await elastic_fetched(vector_table(), params, through, scope=SCOPE, **nearest(QUERY))
    assert row_keys(response) == ['k3', 'k4', 'k1']
    assert (response.recordsTotal, response.recordsFiltered) == (6, 3)
    [draw] = elastic_draws(client)
    spec = elastic_knn(draw)
    assert sorted(spec) == ['field', 'filter', 'k', 'num_candidates', 'query_vector', 'rescore_vector']
    assert (list(spec['query_vector']), spec['k'], spec['num_candidates']) == (QUERY_FLOATS, 2_000, 2_000)
    assert spec['rescore_vector'] == {'oversample': 1.0}
    assert knn_filters(spec) == conjuncts(plain_page(params, scope=SCOPE)['query'])
    assert (draw['size'], draw['_source'], draw['track_total_hits']) == (4, False, False)
    assert sort_fields(draw['sort']) == [('_score', 'desc'), ('id', 'asc')]
    [page] = [body for body in client.searches if 'knn' not in body and not aggregations_of(body)]
    found, filters = split_ids(page['query'])
    assert found == ['doc-1', 'doc-3', 'doc-4']
    assert filters == knn_filters(spec)


@pytest.mark.parametrize(
    ('top_k', 'candidates', 'searched'),
    [
        pytest.param(1, None, 2_000, id='at-least-2,000'),
        pytest.param(333, None, 2_000, id='six-times-top_k-just-below-the-floor'),
        pytest.param(334, None, 2_004, id='six-times-top_k-just-past-it'),
        pytest.param(1_000, None, 6_000, id='the-largest-top_k'),
        pytest.param(20, 20, 20, id='candidates-at-top_k'),
        pytest.param(20, 10_000, 10_000, id='candidates-at-10,000'),
    ],
)
def test_on_elasticsearch_a_draw_searches_and_scores_again_six_times_top_k_and_at_least_2000_or_candidates(
    top_k: int, candidates: int | None, searched: int
):
    """PRD-C21, #721: `k` and `num_candidates` are one number, six times `top_k` and at least 2,000, or the
    declaration's `candidates` (#722), and `rescore_vector` with an `oversample` of 1.0 has that many vectors scored
    again from the stored floats, on the versions that count them by `num_candidates` (8.19 to 9.2) and by `k` (9.3
    on) alike; `size` stays `top_k`. Under no filter the knn clause holds nothing else. Catches the floor or the factor
    off, two numbers that differ (8.19 then scores another number again than 9.5), rescoring left to the mapping
    (`int8_hnsw`, the default of 8.19, does none), and an empty filter sent."""
    response, client = asyncio.run(
        elastic_fetched(
            vector_table(vector={'top_k': top_k}, candidates=candidates, base_filter=None),
            request(*NAMES),
            'sync',
            **nearest(QUERY),
        )
    )
    assert response.error is None, response.error
    [draw] = elastic_draws(client)
    assert dict(draw['knn']) == {
        'field': FIELD,
        'query_vector': QUERY_FLOATS,
        'k': searched,
        'num_candidates': searched,
        'rescore_vector': {'oversample': 1.0},
    }
    assert draw['size'] == top_k


#: Where a draw's one filter comes from: the options of the table, the request, the keywords of `fetch`, and how many
#: documents with a vector pass it
ONE_FILTER = [
    pytest.param(({'base_filter': PUBLISHED}, {}, {}, 6), id='the-base-filter-alone'),
    pytest.param(({'base_filter': None}, {}, {'scope': PUBLISHED}, 6), id='a-scope-alone'),
    pytest.param(
        ({'base_filter': None}, {'column_search': {'team': {'value': 'red'}}}, {}, 5), id='a-request-filter-alone'
    ),
]


@pytest.mark.parametrize('top_k', [1, 1000])
@pytest.mark.parametrize('one_filter', ONE_FILTER)
def test_on_opensearch_a_draw_under_any_filter_asks_for_ten_thousand_neighbours_and_returns_top_k(
    top_k: int, one_filter: tuple[dict[str, Any], dict[str, Any], dict[str, Any], int]
):
    """PRD-F49, #704: a draw under one filter, wherever it comes from, asks OpenSearch for `k` 10,000; `size` stays
    `top_k`, and the rest of the body is the unfiltered draw's with the `filter` inside the knn clause. So the rows and
    `recordsFiltered` are at most `top_k`, though more documents pass the filter. Catches a search only as deep as
    `top_k` or a multiple of it (the page fills with wrong documents where the filter's lie far from the query), one
    deepened for the request's own filters only, and `size` raised with `k` (every matching document a row)."""
    options, asked_for, keywords, passing = one_filter
    searched = vector_table(vector={'top_k': top_k}, **options)
    client = Cluster()
    response = searched.fetch_sync(request(*NAMES, **asked_for), client, **keywords, **nearest(QUERY))
    [draw] = draws(client)
    assert draw == {
        'size': top_k,
        'query': {'knn': {FIELD: {'vector': QUERY_FLOATS, 'k': FILTERED_K, 'filter': knn_of(draw).get('filter')}}},
        'sort': BY_SCORE_THEN_KEY,
        '_source': False,
        'track_total_hits': False,
    }
    assert (len(response.data), response.recordsFiltered) == (min(top_k, passing), min(top_k, passing))


def test_the_last_panes_own_draw_asks_for_what_its_own_filters_need():
    """PRD-R8, PRD-F49, #704: with team `red`, the last pane's selection, the request's only filter, the request's draw
    is filtered and asks OpenSearch for a `k` of 10,000, and the pane's own draw, which leaves that selection out, is
    under no filter: it is the very draw of a request that filters nothing (`k` 500). Under a scope both are filtered and
    both ask for 10,000. Catches the pane's draw sized by the request's filters (10,000 for an unfiltered one), and one
    sized as unfiltered though a scope is left."""

    def drawn(params: DTParams, **keywords: Any) -> list[Mapping[str, Any]]:
        client = Cluster(PANE_DOCUMENTS)
        vector_table(vector={'top_k': 3}, base_filter=None).fetch_sync(params, client, **keywords, **nearest(QUERY))
        return draws(client)

    params = request(*NAMES, searchPanes={'team': ['red']}, searchPanesLast='team', **CASCADE)
    [unfiltered] = drawn(request(*NAMES, **CASCADE))
    own, filtered = sorted(drawn(params), key=lambda draw: 'filter' in knn_of(draw))
    assert own == unfiltered
    assert 'filter' not in knn_of(own)
    assert (knn_of(own)['k'], knn_of(filtered)['k']) == (UNFILTERED_K, FILTERED_K)
    scoped = drawn(params, scope=PUBLISHED)
    assert [('filter' in knn_of(draw), knn_of(draw)['k']) for draw in scoped] == [(True, FILTERED_K)] * 2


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
@pytest.mark.parametrize('candidates', [None, 500])
async def test_on_elasticsearch_a_fitting_dense_vector_returns_true_asked_with_its_defaults(
    distance: str, answer: dict[str, Any], candidates: int | None, caplog: pytest.LogCaptureFixture
):
    """PRD-D25, PRD-F49: with elasticsearch-py's client the check reads the field with one `get_field_mapping` call,
    passing `include_defaults=True` (the keyword its signature declares); an indexed `dense_vector` of the declared
    `dims`, of floats (`float`, or `bfloat16`, floats of less precision), under the similarity the distance names
    (`cosine`, `l2_norm`, and `max_inner_product` or `dot_product` for `'inner_product'`), whatever its
    quantization, in every index, returns True through both checks and logs nothing: `dot_product`'s unit length is
    Elasticsearch's to refuse, so it is no warning. Catches a `dense_vector` judged as a `knn_vector` (no knn_vector,
    or `dims` read as no dimension), one of the two inner-product similarities refused, `bfloat16` taken for bytes,
    a warning for `dot_product`, `candidates` refused or told of, and the defaults not asked for (a similarity
    Elasticsearch sets by default is then not reported)."""
    searched = vector_table(vector={'distance': distance}, candidates=candidates)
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


def fusing(
    query: Callable[[str], Any] = by_label, *, field: str = FIELD, candidates: int | None = None, **options: Any
) -> SearchTable:
    """`COLUMNS` on `docs` declaring ``field`` (`embedding`) with `top_k` 3, ``candidates`` when it is set, and the
    full-text query ``query``, under PUBLISHED unless ``options`` give another base filter."""
    options.setdefault('base_filter', PUBLISHED)
    return SearchTable(
        'docs',
        COLUMNS,
        unique_key='id',
        vector_search=VectorSearch(field, 3, top_k=3, **candidates_keyword(candidates)),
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
@pytest.mark.parametrize('words', ['', '   ', ' \r\n ', ' ' * 1000], ids=['empty', 'spaces', 'lines', '1,000-spaces'])
async def test_a_query_text_empty_once_trimmed_is_no_text(through: str, words: str):
    """PRD-F50: a query text that is empty once trimmed is no text: beside a query vector, `fetch_sync` and `fetch`
    answer and send what the vector alone answers and sends, and without one, what a request without either does (an
    app passes the user's box as it is, and no vector for an empty box), up to the longest text there is. Catches an empty text sent as a text half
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


def test_the_fusion_scores_a_place_by_60_and_a_tie_goes_to_the_nearest_at_any_place():
    """PRD-F50, PRD-O11: over lists of 126 nearest documents and 33 text matches, the constant and the tie rule decide
    two pairs of documents, reckoned by hand. `p` (nearest 1, text 13) scores 1/61 + 1/73 and `q` (nearest 5, text 8)
    1/65 + 1/68, a little less, where a constant of 61 or more puts `q` first. `x`, the last of both lists (nearest
    126, text 33), scores 1/186 + 1/93 = 1/62, exactly what `y` scores as the second text match, among the nearest
    nowhere: a tie, so `x` comes first, where a constant of 59, or places counted from 0, puts `y` first. Catches
    another constant, places counted from 0, and a document missing from the nearest ones taken for the last of them."""
    nearest_places, text_places = {'p': 1, 'q': 5, 'x': 126}, {'y': 2, 'q': 8, 'p': 13, 'x': 33}
    by_nearest = {place: name for name, place in nearest_places.items()}
    by_text = {place: name for name, place in text_places.items()}
    keys = [by_nearest.get(place, f'n{place}') for place in range(1, 127)]
    keys += [name for place in range(1, 34) if (name := by_text.get(place, f't{place}')) not in nearest_places]
    text_place = {by_text.get(place, f't{place}'): place for place in range(1, 34)}
    documents = [
        stored(
            f'doc-{key}',
            key,
            'red',
            '.' * text_place[key] + 'kiwi' if key in text_place else 'fig',
            1 - place / 1000 if place <= 126 else None,
        )
        for place, key in enumerate(keys, start=1)
    ]
    searched = SearchTable(
        'docs',
        COLUMNS,
        unique_key='id',
        vector_search=VectorSearch(FIELD, 3, top_k=200),
        full_text_search=FullTextSearch(by_label),
    )
    params = request(*NAMES, length=200)
    response = searched.fetch_sync(params, Cluster(documents), **nearest(QUERY), **fused_text('kiwi'))
    assert response.recordsFiltered == len(documents)
    assert [key for key in row_keys(response) if key in 'pqxy'] == ['p', 'q', 'x', 'y']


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


def test_the_vector_half_gives_the_fusion_no_more_than_top_k_documents_though_its_k_is_larger():
    """PRD-F50, #704: the unfiltered draw beside a query text asks OpenSearch for more neighbours than `top_k` (3), and
    the fusion is still given the 3 nearest: a document further down the engine's list scores by its text place alone.
    A filtered draw is `FUSED`'s first case. Text: k3 (at 0), k6 (at 1), k4 (at 2); nearest: k7, k8, k4. Sums: k4 = 2/63;
    k7 = 1/61 = k3, k7 first by its nearest place. Catches every neighbour fused, where k3, the fifth nearest, would be
    first (1/61 + 1/65)."""
    client = Cluster(FUSION_DOCUMENTS)
    keywords: dict[str, Any] = {**nearest(QUERY), **fused_text('fig')}
    response = fusing(base_filter=None).fetch_sync(request(*NAMES), client, **keywords)
    [k] = [knn_of(draw)['k'] for draw in draws(client)]
    assert k > 3  # else nothing past the 3 nearest could reach the fusion
    assert (row_keys(response), response.recordsFiltered) == (['k4', 'k7', 'k3'], 3)


# -- nested vectors: a document's vectors in a nested field (PRD-D26, PRD-D25, #601) ---------------------------------
# (`NESTED` and `NESTED_FIELD` are defined beside the stand-in's fields search, above)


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
        lambda **options: vector_table(base_filter=None, **options),
        DOCUMENTS,
        request(*NAMES),
        nearest(QUERY),
        id='a draw under no filter',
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


def with_searched(body: Mapping[str, Any], searched: int) -> Mapping[str, Any]:
    """A search with the `k` and `num_candidates` of its top-level knn clause replaced by ``searched``; another search
    as it is."""
    if 'knn' not in body:
        return body
    return {**body, 'knn': {**body['knn'], 'k': searched, 'num_candidates': searched}}


@pytest.mark.parametrize('nested', [False, True], ids=['flat', 'nested'])
@pytest.mark.parametrize(('table', 'documents', 'params', 'keywords'), AS_FLAT)
async def test_on_elasticsearch_candidates_is_the_k_and_the_num_candidates_of_every_draw_and_changes_nothing_else(
    table: Callable[..., SearchTable],
    documents: Sequence[Stored],
    params: DTParams,
    keywords: dict[str, Any],
    nested: bool,
):
    """PRD-D25, #721: with elasticsearch-py's client a table that declares `candidates` 77 sends what the same table
    without it sends, with `k` and `num_candidates` 77 in each knn clause: under filters and under none, in the last
    pane's own draw, in the nearest half beside a query text, and on a nested field; `size`, the filters, the page and
    the counts stay. Catches the setting ignored on Elasticsearch, or put into one of the two numbers alone, where 8.19
    counts the vectors it scores again by the other."""
    options: dict[str, Any] = {'field': NESTED_FIELD, 'nested_vectors': NESTED} if nested else {}
    field = NESTED_FIELD if nested else FIELD
    expected, unset = await elastic_fetched(table(**options), params, 'sync', documents, vector_field=field, **keywords)
    assert row_keys(expected) != []
    response, client = await elastic_fetched(
        table(candidates=77, **options), params, 'sync', documents, vector_field=field, **keywords
    )
    assert response == expected
    assert client.searches == [with_searched(body, 77) for body in unset.searches]
    assert client.counts == unset.counts


def with_k(body: Mapping[str, Any], k: int) -> Mapping[str, Any]:
    """A search with the `k` of its knn clause, flat or nested, replaced by ``k``; another search as it is."""
    if not is_draw(body):
        return body
    query = body['query']
    if 'nested' in query:
        inner = with_k({'query': query['nested']['query']}, k)['query']
        return {**body, 'query': {'nested': {**query['nested'], 'query': inner}}}
    [(name, spec)] = query['knn'].items()
    return {**body, 'query': {'knn': {name: {**spec, 'k': k}}}}


@pytest.mark.parametrize('nested', [False, True], ids=['flat', 'nested'])
@pytest.mark.parametrize(('table', 'documents', 'params', 'keywords'), AS_FLAT)
def test_on_opensearch_candidates_is_the_k_of_every_draw_and_changes_nothing_else(
    table: Callable[..., SearchTable],
    documents: Sequence[Stored],
    params: DTParams,
    keywords: dict[str, Any],
    nested: bool,
):
    """PRD-D25, PRD-F49, PRD-F50, PRD-R8, PRD-D26, #722: a table that declares `candidates` 77 sends what the same
    table without it sends, with `k` 77 in each knn clause: under filters and under none, in the last pane's own draw
    beside the request's, in the nearest half beside a query text, and inside the `nested` query of nested vectors;
    `size`, the filters, the text half, the page and the counts stay. The table's `max_result_window` is 50, which
    bounds the hits a search returns and not `k`. Catches a draw left at the library's own `k` (each kind is a case),
    `size` raised to `candidates`, the text half sized by it, and `candidates` cut at the window or refused above
    it."""
    options: dict[str, Any] = {'max_result_window': 50}
    if nested:
        options |= {'field': NESTED_FIELD, 'nested_vectors': NESTED}
    make = nested_cluster if nested else cluster
    unset, client = make('sync', documents), make('sync', documents)
    expected = table(**options).fetch_sync(params, unset, **keywords)
    assert row_keys(expected) != []
    assert table(candidates=77, **options).fetch_sync(params, client, **keywords) == expected
    assert client.searches == [with_k(body, 77) for body in unset.searches]
    assert client.counts == unset.counts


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


# -- the row fields: each row's distance and its nearest nested vector's columns (#681, PRD-D25, PRD-D26) ------------

#: The row field each row's distance is carried under (`distance_column`)
DISTANCE = 'distance'
#: The nested tables' columns of the nearest chunk, by their full paths in `chunks`, one of them two levels down
CHUNK_TEXT = Column('chunk_text', field='chunks.text')
CHUNK_COLUMNS = [CHUNK_TEXT, Column('chunk_page', field='chunks.meta.page')]
CHUNK_FIELDS = (DISTANCE, 'chunk_text', 'chunk_page')
DISTANCES = ['cosine', 'l2', 'inner_product']
#: Each test of the row fields' search runs on OpenSearch's stand-in and on Elasticsearch's own client
ENGINES = pytest.mark.parametrize('engine', ['opensearch', 'elasticsearch'])
#: A table of the vector field itself, and one of a nested field's vectors with the nearest chunk's columns
SHAPES = ['flat', 'nested']
#: The labels' order descending, column 2 of `NAMES`
BY_LABEL = [{'column': 2, 'dir': 'desc'}]


def nested_vectors(path: object, columns: object = ()) -> Any:
    """`NestedVectors(path, columns=columns)` of `datatables_backend.opensearch` (#681), looked up when a test runs, so
    that each test, and not the module's import, fails while the name is missing."""
    return cast('Any', opensearch_module).NestedVectors(path, columns=columns)


def raised(call: Callable[[], object]) -> Exception | None:
    """What ``call`` raises, or None: a test of a refusal asserts on it, so that a library which builds or answers
    instead fails by an `AssertionError`, and not by `pytest.raises`' `Failed`."""
    try:
        call()
    except Exception as error:  # the outcome, asserted by the caller
        return error
    return None


async def raised_async(call: Callable[[], Any]) -> Exception | None:
    """`raised` for a call that returns a coroutine."""
    try:
        await call()
    except Exception as error:  # the outcome, asserted by the caller
        return error
    return None


def vectored(
    doc_id: str, key: str, label: str, vector: list[float] | None, score: float | None, **fields: Any
) -> Stored:
    """A red document of `docs-1`, as `stored` makes it, holding ``vector`` in `embedding` (None: no vector); ``score``
    is what the draw's knn query gives it."""
    held_vector: dict[str, Any] = {} if vector is None else {FIELD: vector}
    return stored(doc_id, key, 'red', label, score, **held_vector, **fields)


def chunk(vector: list[float] | None, text: str, page: int | None) -> dict[str, Any]:
    """A chunk of the nested field `chunks`: its vector in `embedding` (None: none), its `text` and its `meta.page`
    (None: no `meta` at all)."""
    held_vector: dict[str, Any] = {} if vector is None else {'embedding': vector}
    meta: dict[str, Any] = {} if page is None else {'meta': {'page': page}}
    return {**held_vector, 'text': text, **meta}


#: The row fields' documents: the draw (`top_k` 4, by the knn score) is k1, k2, k4, k3, and by label descending k2, k4,
#: k1, k3. k1's vector is the query's (`QUERY_FLOATS`), k3's its opposite (a cosine distance of 2, the inner product
#: negative); k5 holds no vector
FIELD_DOCUMENTS = [
    vectored('r-1', 'k1', 'b', [0.5, 2.0, -1.5], 0.9),
    vectored('r-2', 'k2', 'd', [1.0, 0.0, 0.0], 0.8),
    vectored('r-3', 'k3', 'a', [-0.5, -2.0, 1.5], 0.6),
    vectored('r-4', 'k4', 'c', [0.0, 1.0, 1.0], 0.7),
    vectored('r-5', 'k5', 'e', None, None),
]
#: Each row field document's vector by its key
VECTORS: dict[str, list[float]] = {each.source['id']: each.source[FIELD] for each in FIELD_DOCUMENTS[:4]}


async def answered_on(
    on: tuple[str, str],
    searched: SearchTable,
    params: DTParams,
    documents: Sequence[Stored],
    *,
    nested: bool = False,
    **keywords: Any,
) -> tuple[DTResponse, Cluster]:
    """The answer for ``params`` on ``on``'s engine and entry, (``engine``, ``through``): `fetch_sync` (``through``
    'sync') or `fetch`, on that engine's stand-in of ``documents`` (OpenSearch's nested one for a ``nested`` table,
    Elasticsearch's of `chunks.embedding`), and that stand-in."""
    engine, through = on
    if engine == 'elasticsearch':
        vector_field = NESTED_FIELD if nested else FIELD
        return await elastic_fetched(searched, params, through, documents, vector_field=vector_field, **keywords)
    client = (nested_cluster if nested else cluster)(through, documents)
    return await fetched(searched, params, client, **keywords), client


def fields_searches(client: Cluster) -> list[Mapping[str, Any]]:
    """The searches of the row fields (#681), in the order sent."""
    return [body for body in client.searches if is_fields_search(body)]


def row_values(response: DTResponse, *names: str) -> list[tuple[Any, ...]]:
    """Each row's key and its values of ``names``, `missing` where the row carries no such field."""
    assert response.error is None, response.error
    return [(row['id'], *(row.get(name, 'missing') for name in names)) for row in response.data]


def on_index(clause: Mapping[str, Any]) -> bool:
    """Whether ``clause`` is a `term` on `_index`."""
    return set(clause) == {'term'} and '_index' in clause['term']


def asked_ids(query: Mapping[str, Any]) -> tuple[dict[str | None, list[str]], list[str]]:
    """The `_id`s a fields search's query asks for, sorted, by the index a `term` on `_index` beside them names (None:
    every index the table's `index` names), in one `ids` clause or in a `bool.should` of such clauses, one per index;
    and its other clauses, as `conjuncts` reads them."""
    clauses = [json.loads(each) for each in conjuncts(query)]
    named = [leaf(clause['term'])[1] for clause in clauses if on_index(clause)]
    asked: dict[str | None, list[str]] = {}
    others: list[str] = []
    for clause in clauses:
        if set(clause) == {'ids'}:
            [index] = named or [None]
            asked[index] = sorted(clause['ids']['values'])
        elif set(clause) == {'bool'} and 'should' in clause['bool']:
            asked.update(branch_ids(clause['bool']['should']))
        elif not on_index(clause):
            others.append(json.dumps(clause, sort_keys=True))
    return asked, others


def branch_ids(should: object) -> dict[str | None, list[str]]:
    """The ids of a `bool.should` of an index's ids each, as `asked_ids` reads them."""
    asked: dict[str | None, list[str]] = {}
    for branch in listed(should):
        found, rest = asked_ids(branch)
        assert rest == [], f'a branch of the ids holds more than an index and its ids: {branch}'
        asked.update(found)
    return asked


@pytest.mark.parametrize(
    ('table', 'error', 'named'),
    [
        # a row field is named once: by a declared column, a nested column or the distance column
        pytest.param(
            lambda: declared_fields(distance_column='label'),
            SchemaError,
            'label',
            id='a distance column named as a declared column',
        ),
        pytest.param(
            lambda: SearchTable(
                'docs', COLUMNS, unique_key='id', vector_search=VectorSearch(FIELD, 3, distance_column='team')
            ),
            SchemaError,
            'team',
            id='a distance column named as a declared column, no nested vectors',
        ),
        pytest.param(
            lambda: declared_fields([Column('team', field='chunks.text')]),
            SchemaError,
            'team',
            id='a nested column named as a declared column',
        ),
        pytest.param(
            lambda: declared_fields([Column(DISTANCE, field='chunks.text')]),
            SchemaError,
            DISTANCE,
            id='a nested column named as the distance column',
        ),
        pytest.param(
            lambda: declared_fields([CHUNK_TEXT, Column('chunk_text', field='chunks.meta.page')]),
            SchemaError,
            'chunk_text',
            id='two nested columns of one name',
        ),
        pytest.param(lambda: declared_fields('chunks.text'), TypeError, 'Column', id='columns as a str'),
        pytest.param(lambda: declared_fields(['chunks.text']), TypeError, 'Column', id='a column that is no Column'),
        pytest.param(
            lambda: declared_fields([Column('chunk_text', field='chunks.text', options=True)]),
            ValueError,
            'chunk_text',
            id='a nested column with options',
        ),
        pytest.param(
            lambda: declared_fields([Column('chunk_text', field='chunks.text', search_value=str.upper)]),
            ValueError,
            'chunk_text',
            id='a nested column with search_value',
        ),
        pytest.param(
            lambda: declared_fields([Column('chunk_text', field='chunks.text', many=True)]),
            ValueError,
            'chunk_text',
            id='a nested column of many values',
        ),
        pytest.param(
            lambda: declared_fields([Column('chunk_text', field='chunks.text', orderable=True)]),
            ValueError,
            'chunk_text',
            id='a nested column declared orderable',
        ),
        pytest.param(lambda: declared_fields(path=''), ValueError, 'empty', id='an empty path'),
        # the engines answer a field the inner hit does not hold with an empty _source and no error (#681's design)
        pytest.param(
            lambda: declared_fields([Column('chunk_text', field='text')]),
            ValueError,
            'chunk_text',
            id='a field named inside the nested object, not by its full path',
        ),
        pytest.param(
            lambda: declared_fields([Column('chunk_text', field='chunksx.text')]),
            ValueError,
            'chunk_text',
            id='a field of a longer first name',
        ),
        pytest.param(
            lambda: declared_fields([Column('chunk_text', field='chunks')]),
            ValueError,
            'chunk_text',
            id='the nested field itself',
        ),
        pytest.param(
            lambda: declared_fields([Column('chunk_id', field='_id')]), ValueError, 'chunk_id', id='the document id'
        ),
        pytest.param(lambda: declared_fields(path=cast('Any', 1)), TypeError, 'str', id='a path of no str'),
        pytest.param(lambda: declared_fields(vector=False), TypeError, 'vector_search', id='no vector_search'),
    ],
)
def test_a_row_field_declaration_that_breaks_a_rule_raises_when_the_table_is_built(
    table: Callable[[], SearchTable], error: type[Exception], named: str
):
    """#681, PRD-D25, PRD-D26: `SearchTable` takes `distance_column` and `NestedVectors(path, columns=...)`, the same
    object from `datatables_backend.elasticsearch`; a plain `str` is still taken. The declarations that are taken are
    built first, so that each error is the mistake's own. A row field named as a declared column, a nested column or the
    distance column raises `SchemaError` naming it; `columns` as a `str` or holding no `Column` `TypeError`; a nested
    column with `options`, `search_value`, `many` or `orderable=True` `ValueError` naming it (it is shown, never
    searched or ordered by); an empty path, and a field that is not a full path under it (its name inside the nested
    object, a longer first name, the nested field itself, `_id`) `ValueError` naming the column; a path that is no
    `str`, and nested vectors beside no `vector_search`, `TypeError`. Catches today's refusal of `distance_column`, one
    row field silently overwriting another, a flag taken and ignored, and a field the engines would answer with an
    empty `_source` and no error (the inner hit's own name, `text`), left to show None on every row."""
    declared_fields(CHUNK_COLUMNS)
    declared_fields(CHUNK_COLUMNS, distance_column=None)
    SearchTable(
        'docs',
        COLUMNS,
        unique_key='id',
        vector_search=VectorSearch(NESTED_FIELD, 3, distance_column=DISTANCE),
        nested_vectors=NESTED,
    )
    assert cast('Any', elasticsearch_module).NestedVectors is cast('Any', opensearch_module).NestedVectors
    found = raised(table)
    assert isinstance(found, error), repr(found)
    assert named in str(found), found


def declared_fields(columns: object = (CHUNK_TEXT,), *, path: object = NESTED, **declared: Any) -> SearchTable:
    """`COLUMNS` on `docs` declaring `chunks.embedding` with the distance column `distance` unless ``declared`` gives
    another (None: none), and `NestedVectors(path, columns=columns)`; no `vector_search` when ``declared`` holds
    `vector=False`."""
    vector = {'distance_column': DISTANCE, **declared}
    with_vector = vector.pop('vector', True)
    vector_search = VectorSearch(NESTED_FIELD, 3, **vector) if with_vector else None
    return SearchTable(
        'docs', COLUMNS, unique_key='id', vector_search=vector_search, nested_vectors=nested_vectors(path, columns)
    )


@THROUGH
@ENGINES
@pytest.mark.parametrize('distance', DISTANCES)
async def test_each_row_carries_its_distance_to_the_query_vector_as_the_declared_distance_defines_it(
    engine: str, through: str, distance: str
):
    """#681, PRD-D25, PRD-O10: a `SearchTable` that declares `distance_column` answers a query vector, on OpenSearch
    and on Elasticsearch, through `fetch_sync` and `fetch`, with each row's distance under that name as `distance`
    defines it, reckoned by hand from the documents' vectors: the cosine distance (2 for k3, the query's opposite), the
    L2 distance, the inner product negated (-6.5 for k1, 6.5 for k3, whose inner product is negative); nearest first,
    and under an applied order on a page from the second row. The stand-in scores as the engine's script does
    (`FIELD_SCRIPTS`), in single precision, so each score is read back into the distance it stands for. Catches today's
    `ValueError`, a score shown as the distance, the conversion of another distance or engine, the shift that keeps a
    score at least 0 left in the distance, and a distance read from another row of the page."""
    cases = [
        ('nearest first', request(*NAMES, order=[]), ['k1', 'k2', 'k4', 'k3']),
        ('by label, 2 rows from the second', request(*NAMES, order=BY_LABEL, start=1, length=2), ['k4', 'k1']),
    ]
    for case, params, keys in cases:
        searched = vector_table(vector={'distance': distance, 'distance_column': DISTANCE})
        response, _ = await answered_on(
            (engine, through), searched, params, FIELD_DOCUMENTS, scope=SCOPE, **nearest(QUERY)
        )
        expected = [(key, close_to(reference_distance(distance, VECTORS[key]))) for key in keys]
        assert row_values(response, DISTANCE) == expected, case


@ENGINES
def test_the_fields_are_read_by_one_script_score_search_of_the_pages_documents_after_the_page(engine: str):
    """#681, PRD-D25: the row fields are read by one more search after the page's, of the page's documents alone: a
    `script_score` over the page's ids that hold the vector field (`exists`), of `size` the page's length and no
    `_source`, the app's numbers as floats in `params.q` (Fractions here, which no JSON encoder writes); for
    Elasticsearch's cosine scaled to unit length, with the zero vector in `params.z` (`FIELD_SCRIPTS`). Catches a search
    per row, one of the whole draw (4 ids for a page of 2) or sized by `top_k` or the engine's default of 10 (a page
    longer than 10 left short), the vector sent as the app passed it, a search that reads every document's source, a
    script the engine fails on a document without the vector (no `exists`), and the fields read before the page, whose
    ids under an applied order are known only once it is read."""
    params = request(*NAMES, order=BY_LABEL, start=1, length=2)
    searched = vector_table(vector={'distance_column': DISTANCE})
    response, client = asyncio.run(
        answered_on((engine, 'sync'), searched, params, FIELD_DOCUMENTS, scope=SCOPE, **nearest(QUERY))
    )
    assert row_keys(response) == ['k4', 'k1']
    [fields] = fields_searches(client)
    [page] = [
        body for body in client.searches if not (is_draw(body) or aggregations_of(body) or is_fields_search(body))
    ]
    assert client.searches.index(fields) > client.searches.index(page)
    assert (fields['size'], fields['_source']) == (2, False)
    spec = fields['query']['script_score']
    length = math.sqrt(dot(QUERY_FLOATS, QUERY_FLOATS))
    unit = {'q': pytest.approx([x / length for x in QUERY_FLOATS], rel=1e-12), 'z': [0.0, 0.0, 0.0]}
    assert spec['script']['params'] == (unit if engine == 'elasticsearch' else {'q': QUERY_FLOATS})
    asked, others = asked_ids(spec['query'])
    assert sorted(each for ids in asked.values() for each in ids) == ['r-1', 'r-4']
    assert set(asked) <= {None, 'docs-1'}, asked
    assert json.dumps({'exists': {'field': FIELD}}) in others, others


@pytest.mark.parametrize(
    ('distance', 'score', 'expected'),
    [
        pytest.param('cosine', 1.0, 2.0, id='cosine-opposite-vectors-score-1-and-are-2-not-none'),
        pytest.param('cosine', 2.0, 1.0, id='cosine-orthogonal'),
        pytest.param('cosine', 3.0, 0.0, id='cosine-at-the-query'),
        pytest.param('cosine', 0.0, None, id='cosine-a-vector-of-no-length-none'),
        pytest.param('l2', 1.0, 0.0, id='l2-at-the-query'),
        pytest.param('l2', 0.5, 1.0, id='l2-one-apart'),
        pytest.param('l2', 0.0, None, id='l2-infinitely-far-none'),
        pytest.param('inner_product', 7.5, -6.5, id='a-positive-inner-product-negated'),
        pytest.param('inner_product', 1.0, 0.0, id='an-inner-product-of-0'),
        pytest.param('inner_product', 0.25, 3.0, id='a-negative-inner-product-negated'),
        pytest.param('inner_product', 0.0, None, id='an-infinitely-negative-inner-product-none'),
    ],
)
def test_each_score_of_the_fields_search_is_read_back_into_the_distance_it_stands_for(
    distance: str, score: float, expected: float | None
):
    """#681, PRD-D25, edge cases: the score `FIELD_SCRIPTS`' script of each distance answers is read back into the
    distance PRD-D25 defines, a `float`: cosine 3 - s (1 for opposite vectors is 2.0, and the script's 0 for a vector
    of no length None), L2 1/s - 1, the inner product negated from either branch of its script (s - 1 at or above 1,
    1 - 1/s below); a score that stands for no finite distance (0 under L2 or the inner product) is None, with no
    `ZeroDivisionError`. The score is canned, so that each boundary is exact. Catches opposite vectors taken for no
    vector, a vector of no length shown at a distance, a branch of the inner product's script read with the other's
    formula, its sign (the inner product itself shown), 1 - s for 1/s - 1, and a division by zero that fails the
    request."""
    client = Cluster(FIELD_DOCUMENTS)
    client.canned = {'r-1': score}
    searched = vector_table(vector={'distance': distance, 'top_k': 1, 'distance_column': DISTANCE})
    response = searched.fetch_sync(request(*NAMES), client, scope=SCOPE, **nearest(QUERY))
    assert row_values(response, DISTANCE) == [('k1', close_to(expected))]
    assert expected is None or type(response.data[0][DISTANCE]) is float
    assert expected != 0.0 or response.data[0][DISTANCE] == 0.0


def row_fields_table(shape: str, *, declared: bool = True) -> SearchTable:
    """`COLUMNS` on `docs` under PUBLISHED, `top_k` 3 with `by_label` as the full-text query, declaring the distance
    column and, for the `nested` shape, `chunks.embedding` in `chunks` with `CHUNK_COLUMNS`; without either when not
    ``declared``."""
    nested = shape == 'nested'
    vector: dict[str, Any] = {'top_k': 3, **({'distance_column': DISTANCE} if declared else {})}
    options: dict[str, Any] = {}
    if nested:
        options['nested_vectors'] = nested_vectors(NESTED, CHUNK_COLUMNS) if declared else NESTED
    return SearchTable(
        'docs',
        COLUMNS,
        unique_key='id',
        base_filter=PUBLISHED,
        vector_search=VectorSearch(NESTED_FIELD if nested else FIELD, 3, **vector),
        full_text_search=FullTextSearch(by_label),
        **options,
    )


def row_fields(shape: str) -> tuple[str, ...]:
    """The fields #681 adds to each row of a table of ``shape``."""
    return (DISTANCE,) if shape == 'flat' else CHUNK_FIELDS


@THROUGH
@pytest.mark.parametrize('shape', SHAPES)
async def test_a_request_without_a_query_vector_carries_the_fields_as_none_and_sends_no_fields_search(
    through: str, shape: str
):
    """#681, PRD-D25, PRD-D26: a table that declares the row fields answers every request with rows of one shape: a
    plain request, a ranked list and a query text alone carry each field as None on every row, through `fetch_sync` and
    `fetch`, and send exactly what the table without the fields sends, with no fields search. Catches a field left out
    where no vector was given (a row shape that changes from one request to the next), and a fields search sent with
    no vector to score by (which the engine fails, or answers with another request's numbers)."""
    cases = [
        ('a plain request', {}),
        ('a ranked list', ranking(['k5', 'k2'])),
        ('a query text alone', fused_text('kiwi')),
    ]
    for case, keywords in cases:
        declared, undeclared = cluster(through, FUSION_DOCUMENTS), cluster(through, FUSION_DOCUMENTS)
        response = await fetched(row_fields_table(shape), request(*NAMES), declared, scope=SCOPE, **keywords)
        expected = await fetched(
            row_fields_table(shape, declared=False), request(*NAMES), undeclared, scope=SCOPE, **keywords
        )
        assert row_keys(expected) != [], case
        assert response.data == [{**row, **dict.fromkeys(row_fields(shape))} for row in expected.data], case
        assert (declared.searches, declared.counts) == (undeclared.searches, undeclared.counts), case


#: Each fusion document's vector (k1 holds none), for the flat shape in `embedding`, and for the nested shape as the
#: second of two chunks, after the query's opposite (the farthest under cosine); k1's one chunk holds no vector
FUSION_VECTORS: dict[str, list[float]] = {
    'k2': [1.0, 0.0, 0.0],
    'k3': [0.0, 1.0, 0.0],
    'k4': [1.0, 1.0, 0.0],
    'k5': [0.0, 0.0, 1.0],
    'k6': [1.0, 0.0, 1.0],
    'k7': [0.5, 2.0, -1.5],
    'k8': [1.0, 2.0, 0.0],
}
OPPOSITE = [-0.5, -2.0, 1.5]


def with_row_fields(document: Stored, shape: str) -> Stored:
    """A fusion document holding its `FUSION_VECTORS` vector as ``shape`` holds it."""
    key = document.source['id']
    vector = FUSION_VECTORS.get(key)
    if shape == 'flat':
        extra: dict[str, Any] = {} if vector is None else {FIELD: vector}
    elif vector is None:
        extra = {NESTED: [chunk(None, f'{key} without a vector', 1)]}
    else:
        extra = {NESTED: [chunk(OPPOSITE, f'far {key}', 1), chunk(vector, f'near {key}', 2)]}
    return replace(document, source={**document.source, **extra})


@THROUGH
@pytest.mark.parametrize('shape', SHAPES)
async def test_a_row_the_text_half_alone_finds_carries_its_own_distance_and_nearest_chunk(through: str, shape: str):
    """#681, PRD-F50, PRD-D26: with a query text beside the query vector (`FUSED`'s `kiwi`, alone and among `red`),
    each row of `fetch_sync` and `fetch` carries its distance, and on a nested table its nearest chunk's columns,
    whichever half found it: k5, which only the text half finds among `red`, its own; k1, which only the text half
    finds and which holds no usable vector (none of its own; one chunk without a vector), None for each field.
    Catches the fields read from the draw's scores (k5 None though it has a vector), and a row without a usable vector
    given a chunk's columns or a distance."""
    documents = [with_row_fields(each, shape) for each in FUSION_DOCUMENTS]
    for column_search, keys in (({}, ['k2', 'k4', 'k1']), ({'team': {'value': 'red'}}, ['k2', 'k5', 'k3'])):
        client = (nested_cluster if shape == 'nested' else cluster)(through, documents)
        params = request(*NAMES, column_search=column_search)
        response = await fetched(
            row_fields_table(shape), params, client, scope=SCOPE, **nearest(QUERY), **fused_text('kiwi')
        )
        expected = []
        for key in keys:
            vector = FUSION_VECTORS.get(key)
            gap = None if vector is None else close_to(reference_distance('cosine', vector))
            nearest_chunk = (None, None) if vector is None else (f'near {key}', 2)
            expected.append((key, gap, *nearest_chunk) if shape == 'nested' else (key, gap))
        assert row_values(response, *row_fields(shape)) == expected, column_search


def test_a_page_without_rows_sends_no_fields_search():
    """#681, PRD-C11, PRD-C3: the fields search runs only for a page that holds rows: a `start` past the draw's hits,
    a request for all rows refused `page_out_of_range` over the maximum, and a draw that finds nothing (no document is
    green) each answer no row and send no fields search. Catches a search of no ids (which the engine answers, at a
    cost, or refuses), and the fields read before the refusal."""
    cases = [
        ('a start past the draw', asked(10, start=4, length=2)),
        ('all rows refused over the maximum', asked(3)),
        ('a draw that finds nothing', request(*NAMES, column_search={'team': {'value': 'green'}})),
    ]
    for case, params in cases:
        client = Cluster(FIELD_DOCUMENTS)
        response = vector_table(vector={'distance_column': DISTANCE}).fetch_sync(
            params, client, scope=SCOPE, **nearest(QUERY)
        )
        assert (response.data, fields_searches(client)) == ([], []), case


#: An alias over two indices whose `_id`s repeat (#681): r-1 in both, each a row of the draw, and r-4's twin in
#: `docs-2`, outside the scope, at the query and scoring highest of all
TWIN_DOCUMENTS = [
    vectored('r-1', 'k1', 'b', [1.0, 0.0, 0.0], 0.9),
    replace(vectored('r-1', 'a1', 'x', [0.0, 1.0, 1.0], 0.85), index='docs-2'),
    vectored('r-4', 'k4', 'c', [0.0, 0.0, 1.0], 0.8),
    replace(vectored('r-4', 'a4', 'y', [0.5, 2.0, -1.5], 0.99, tenant='b'), index='docs-2'),
]


@ENGINES
def test_rows_whose_ids_repeat_across_indices_each_carry_their_own_distance(engine: str):
    """#681, PRD-F49: `_id` is unique within an index only, so the fields search asks for each index's ids of the page
    under a `term` on `_index`, one clause per index (docs-1: r-1, r-4; docs-2: r-1), and each row carries its own
    document's distance: k1 and a1, which share `r-1`, theirs, and k4 its own though its twin in `docs-2` (outside the
    scope, at the query) shares its id and would score highest. Catches the fields matched to the rows by `_id` alone
    (k1 and a1 one distance), and a search of the ids alone, which finds the twin, whose score takes a place of the
    page's `size` (k4 None, or the twin's 0)."""
    searched = vector_table(vector={'distance_column': DISTANCE})
    response, client = asyncio.run(
        answered_on(
            (engine, 'sync'), searched, request(*NAMES, order=[]), TWIN_DOCUMENTS, scope=SCOPE, **nearest(QUERY)
        )
    )
    shown = dict(row_values(response, DISTANCE))
    assert len(response.data) == 3
    assert shown == {
        key: close_to(reference_distance('cosine', vector))
        for key, vector in (('k1', [1.0, 0.0, 0.0]), ('a1', [0.0, 1.0, 1.0]), ('k4', [0.0, 0.0, 1.0]))
    }
    [fields] = fields_searches(client)
    asked, _ = asked_ids(fields['query']['script_score']['query'])
    assert asked == {'docs-1': ['r-1', 'r-4'], 'docs-2': ['r-1']}


@THROUGH
async def test_a_fields_answer_that_does_not_cover_every_shard_raises_partial_result_error(through: str):
    """#681, PRD-C11: a fields search answered by one shard of two raises `PartialResultError`, through `fetch_sync` and
    `fetch`, as a partial page does, and its message holds no number of the query vector (PRD-F49). Catches a partial
    answer shown as complete (rows of the missing shard None, unnoticed), and a message that quotes the vector."""
    client = cluster(through, FIELD_DOCUMENTS)
    client.partial = True
    searched = vector_table(vector={'distance_column': DISTANCE})
    error = await raised_async(lambda: fetched(searched, request(*NAMES), client, scope=SCOPE, **nearest(SECRET)))
    assert isinstance(error, PartialResultError), repr(error)
    assert len(fields_searches(client)) == 1
    assert [number for number in ('0.123456789', '0.987654321') if number in str(error)] == []


#: The nested row fields' documents: the draw (by the knn score) k1, k2, k3, by label descending k2, k1, k3. k1's
#: nearest chunk is stored after a far one; k2's first chunk holds no vector; k3's one chunk has no `meta`; k4 has no
#: chunk, so no draw finds it
NESTED_FIELD_DOCUMENTS = [
    stored('n-1', 'k1', 'red', 'b', 0.9, chunks=[chunk(OPPOSITE, 'k1 far', 1), chunk([1.0, 2.0, -1.0], 'k1 near', 7)]),
    stored('n-2', 'k2', 'red', 'c', 0.8, chunks=[chunk(None, 'k2 without', 2), chunk([0.0, 1.0, 0.0], 'k2 usable', 4)]),
    stored('n-3', 'k3', 'red', 'a', 0.7, chunks=[chunk([1.0, 0.0, 1.0], 'k3 only', None)]),
    stored('n-4', 'k4', 'red', 'd', None, chunks=[]),
]
#: Each nested document's nearest chunk with a vector: that vector, its text and its page
NEAREST_CHUNKS: dict[str, tuple[list[float], str, int | None]] = {
    'k1': ([1.0, 2.0, -1.0], 'k1 near', 7),
    'k2': ([0.0, 1.0, 0.0], 'k2 usable', 4),
    'k3': ([1.0, 0.0, 1.0], 'k3 only', None),
}


def chunk_table(*, row_hooks: RowHooks | None = None, **declared: Any) -> SearchTable:
    """`COLUMNS` on `docs` under PUBLISHED declaring `chunks.embedding` with `top_k` 4 and the distance column unless
    ``declared`` says otherwise, in `NestedVectors('chunks', columns=CHUNK_COLUMNS)`."""
    options: dict[str, Any] = {} if row_hooks is None else {'row_hooks': row_hooks}
    return SearchTable(
        'docs',
        COLUMNS,
        unique_key='id',
        base_filter=PUBLISHED,
        vector_search=VectorSearch(NESTED_FIELD, 3, **{'top_k': 4, 'distance_column': DISTANCE, **declared}),
        nested_vectors=nested_vectors(NESTED, CHUNK_COLUMNS),
        **options,
    )


@THROUGH
@ENGINES
async def test_each_row_carries_its_nearest_nested_vectors_columns_and_distance(engine: str, through: str):
    """#681, PRD-D26: a table of `NestedVectors('chunks', columns=...)` answers a query vector, on OpenSearch and on
    Elasticsearch, through `fetch_sync` and `fetch`, with each row's distance to its nearest chunk with a vector and
    that chunk's columns: k1's second chunk (its first is farther), k2's usable chunk (its first holds no vector), k3's
    one chunk, whose missing `meta.page` is None; nearest first, and under an applied order on a page from the second
    row. The inner hit reads the columns by their full paths in `_source.includes`, never `docvalue_fields`, which can
    format or normalise a value otherwise than `_source`, from which the page reads its own columns. Catches the first
    chunk's columns, a chunk without a vector taken, the columns read by their names inside the chunk or two levels
    down by the last name alone (`page`), doc values, and the fields of another row of the page."""
    cases = [
        ('nearest first', request(*NAMES, order=[]), ['k1', 'k2', 'k3']),
        ('by label, 2 rows from the second', request(*NAMES, order=BY_LABEL, start=1, length=2), ['k1', 'k3']),
    ]
    for case, params, keys in cases:
        response, client = await answered_on(
            (engine, through), chunk_table(), params, NESTED_FIELD_DOCUMENTS, nested=True, scope=SCOPE, **nearest(QUERY)
        )
        expected = [
            (key, close_to(reference_distance('cosine', vector)), text, page)
            for key in keys
            for vector, text, page in [NEAREST_CHUNKS[key]]
        ]
        assert row_values(response, *CHUNK_FIELDS) == expected, case
        [fields] = fields_searches(client)
        [clause] = listed(fields['query']['bool']['must'])
        inner_hits = clause['nested']['inner_hits']
        assert sorted(inner_hits['_source']['includes']) == ['chunks.meta.page', 'chunks.text'], inner_hits
        assert 'docvalue_fields' not in inner_hits, inner_hits


def test_a_nested_distance_that_is_no_finite_number_is_none_and_the_row_keeps_its_nearest_chunks_columns():
    """#681, PRD-D26, PRD-R1: under L2 a chunk so far off that its distance is infinite (the engine's score 0) leaves
    the row's distance None in `response.data` itself, and the row keeps that chunk's columns: it is the nearest, and
    only its number is unusable; beside it the row at the query, 0.0. Catches the columns cleared with the distance, as
    for a row without a vector, and a division by zero that fails the request."""
    documents = [
        stored('n-1', 'k1', 'red', 'b', 0.9, chunks=[chunk([0.5, 2.0, -1.5], 'k1 at the query', 3)]),
        stored('n-2', 'k2', 'red', 'c', 0.8, chunks=[chunk([1e200, 0.0, 0.0], 'k2 far off', 5)]),
    ]
    response = chunk_table(distance='l2', top_k=2).fetch_sync(
        request(*NAMES, order=[]), NestedCluster(documents), scope=SCOPE, **nearest(QUERY)
    )
    assert row_values(response, *CHUNK_FIELDS) == [('k1', 0.0, 'k1 at the query', 3), ('k2', None, 'k2 far off', 5)]


def test_the_row_hooks_see_the_distance_and_the_nearest_chunks_columns():
    """#681, PRD-R3: a `RowHooks(shape=...)` hook is given each row with the distance and the nearest chunk's columns
    in it, and what it returns is the row, nothing added after it. Catches the fields added after the hooks ran, which
    an app's shaping never sees, or added again to what the hook returned."""
    hooks = RowHooks(shape=lambda row: {'id': row['id'], 'fields': sorted(row), 'text': row['chunk_text']})
    response = chunk_table(row_hooks=hooks).fetch_sync(
        request(*NAMES, order=[]), NestedCluster(NESTED_FIELD_DOCUMENTS), scope=SCOPE, **nearest(QUERY)
    )
    fields = sorted([*NAMES, *CHUNK_FIELDS])
    assert response.data == [{'id': key, 'fields': fields, 'text': NEAREST_CHUNKS[key][1]} for key in NEAREST_CHUNKS]


@ENGINES
@pytest.mark.parametrize('declared', ['a str', 'NestedVectors without columns'])
def test_a_nested_table_without_nested_columns_carries_each_rows_distance_and_asks_for_no_inner_hit(
    engine: str, declared: str
):
    """#681, PRD-D26: a nested table that declares `distance_column` and no nested column (`nested_vectors='chunks'`,
    or `NestedVectors('chunks')`), on OpenSearch and on Elasticsearch, carries each row's distance to its nearest chunk
    with a vector and no chunk column, and its fields search asks for no inner hit, which costs most of that search
    (MEASURED, docs/differences.md). Catches inner hits asked for and never read, a distance read from the inner hit
    that is then missing, and a nested column field added to the rows."""
    nested = NESTED if declared == 'a str' else nested_vectors(NESTED)
    searched = SearchTable(
        'docs',
        COLUMNS,
        unique_key='id',
        base_filter=PUBLISHED,
        vector_search=VectorSearch(NESTED_FIELD, 3, top_k=4, distance_column=DISTANCE),
        nested_vectors=nested,
    )
    response, client = asyncio.run(
        answered_on(
            (engine, 'sync'),
            searched,
            request(*NAMES, order=[]),
            NESTED_FIELD_DOCUMENTS,
            nested=True,
            scope=SCOPE,
            **nearest(QUERY),
        )
    )
    expected = [
        (key, close_to(reference_distance('cosine', vector)), 'missing')
        for key, (vector, _, _) in NEAREST_CHUNKS.items()
    ]
    assert row_values(response, DISTANCE, 'chunk_text') == expected
    [fields] = fields_searches(client)
    [clause] = listed(fields['query']['bool']['must'])
    assert 'inner_hits' not in clause['nested'], clause


#: A document at the query vector and one whose vector has no length, which the cosine script scores 0
ZERO_DOCUMENTS = [
    vectored('r-1', 'k1', 'b', [0.5, 2.0, -1.5], 0.9),
    vectored('r-2', 'k2', 'd', [0.0, 0.0, 0.0], 0.8),
]


@THROUGH
@ENGINES
async def test_a_stored_vector_of_no_length_shows_no_distance_under_cosine_and_the_page_answers(
    engine: str, through: str
):
    """#681, PRD-D25: under cosine a stored vector of no length (an l2 or inner-product mapping takes one) has no
    distance: the script scores it 0, which reads back as None, beside the row at the query vector, exactly 0.0; the
    page answers, on OpenSearch and on Elasticsearch, through `fetch_sync` and `fetch`. Catches the score of no
    distance read as a distance (3.0 or 2.0), and the query's own row shown below 0."""
    searched = vector_table(vector={'distance_column': DISTANCE})
    response, _ = await answered_on(
        (engine, through), searched, request(*NAMES, order=[]), ZERO_DOCUMENTS, scope=SCOPE, **nearest(QUERY)
    )
    assert row_values(response, DISTANCE) == [('k1', 0.0), ('k2', None)]
