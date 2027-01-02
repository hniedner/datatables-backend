"""The OpenSearch backend: the request bodies it sends, and what it makes of the answers.

A recording client stands in for the cluster. These pin down what is sent; whether OpenSearch evaluates the bodies as
intended is tested against a real cluster in tests/test_opensearch_live.py.
"""

import asyncio
from collections import UserDict
from collections.abc import Callable
from collections.abc import Generator
from collections.abc import Mapping
from collections.abc import Sequence
import copy
from dataclasses import dataclass
from dataclasses import replace
import datetime
from decimal import Decimal
from enum import IntEnum
import inspect
import json
import logging
import math
import pickle
import re
import sys
import time
from types import SimpleNamespace
from typing import Any
from typing import cast
from typing import get_args
import uuid

from elastic_transport import ObjectApiResponse
from opensearchpy.exceptions import ConnectionError as NoConnection
from opensearchpy.exceptions import RequestError
from opensearchpy.exceptions import TransportError
import pytest

from datatables_backend import Column
from datatables_backend import DTParams
from datatables_backend import DTResponse
from datatables_backend import OptionsCache
from datatables_backend import PartialResultError
from datatables_backend import RowHooks
from datatables_backend import SchemaError
from datatables_backend import TotalCache
from datatables_backend import parse_request
from datatables_backend.opensearch import IndexColumn
from datatables_backend.opensearch import NumberKind
from datatables_backend.opensearch import SearchTable
from datatables_backend.opensearch import partial_answer

from .conftest import ERROR_CODES
from .conftest import KIND_BOUNDS
from .conftest import NUMBER_EDGES
from .conftest import AsyncStore
from .conftest import AwaitingStore
from .conftest import EmptyStore
from .conftest import Store
from .conftest import columncontrol
from .conftest import columncontrol_list
from .conftest import criterion
from .conftest import elastic_answer
from .conftest import exact_values
from .conftest import flat
from .conftest import form_request
from .conftest import labelled
from .conftest import logged_text
from .conftest import nested
from .conftest import number_edge
from .conftest import ranking
from .conftest import request

SHARDS = {'total': 2, 'successful': 2, 'failed': 0}
COLUMNS = [
    IndexColumn('id', text='keyword'),
    IndexColumn('title'),  # text+keyword
    IndexColumn('body', text='text'),
    IndexColumn('pages', type='number', number='integer'),
    Column('created', type='date'),
    Column('author', field='meta.author'),
]
NAMES = ('id', 'title', 'body', 'pages', 'created', 'author')
table = SearchTable('docs', COLUMNS, unique_key='id', base_filter={'term': {'published': True}})


class Client:
    """Answers every search with ``hits`` and every count with ``count``; keeps what it was sent."""

    def __init__(self, hits: list[dict[str, Any]] | None = None, total: int = 7, count: int = 40, **answer: Any):
        self.searches: list[Mapping[str, Any]] = []
        self.counts: list[Mapping[str, Any]] = []
        self.answer = {
            'timed_out': False,
            '_shards': SHARDS,
            'hits': {'total': {'value': total, 'relation': 'eq'}, 'max_score': None, 'hits': hits or []},
            **answer,
        }
        self.count_answer: dict[str, Any] = {'count': count, '_shards': SHARDS}

    def search(self, *, index: str, body: Mapping[str, Any]) -> Mapping[str, Any]:
        assert index == 'docs'
        self.searches.append(body)
        return self.answer

    def count(self, *, index: str, body: Mapping[str, Any]) -> Mapping[str, Any]:
        assert index == 'docs'
        self.counts.append(body)
        return self.count_answer


class AsyncClient(Client):
    async def search(self, *, index: str, body: Mapping[str, Any]) -> Mapping[str, Any]:  # type: ignore[override]
        return Client.search(self, index=index, body=body)

    async def count(self, *, index: str, body: Mapping[str, Any]) -> Mapping[str, Any]:  # type: ignore[override]
        return Client.count(self, index=index, body=body)


def query(client: Client) -> list[dict[str, Any]]:
    """The clauses the request added to the base filter, in its last search that is no list search (a search with
    aggregations, which ColumnControl's lists send after the page, SPEC-R8.18)."""
    [*_, last] = [body for body in client.searches if not body.get('aggs', body.get('aggregations'))]
    must = last['query']['bool']['must']
    assert must[0] == {'term': {'published': True}}
    return must[1:]


def decoded(value: Any) -> Any:
    """``value`` as JSON is read, from a server's answer or an app's settings file: equal to the source's own texts and
    numbers, and none of them the same object, as a comparison by identity would need."""
    return json.loads(json.dumps(value))


def refused(response: DTResponse, code: str = 'invalid_filter') -> str:
    """The text of an answered user error; SPEC-E2.1: a case that expects a code outside the eight fails here."""
    assert code in ERROR_CODES
    assert response.errorCode == code
    assert response.error is not None
    return response.error


# -- one draw ---


def test_an_unfiltered_draw_is_one_search_that_answers_both_counts():
    """SPEC-C7.1: the search asks for `track_total_hits` and no other call is made; SPEC-C8.1: one search answers
    both counts."""
    client = Client(total=7)
    response = table.fetch_sync(request(*NAMES, start=5, length=5), client)
    assert (response.recordsTotal, response.recordsFiltered) == (7, 7)
    assert client.counts == []
    body = client.searches[0]
    assert (body['from'], body['size'], body['track_total_hits']) == (5, 5, True)
    assert body['_source'] == ['id', 'title', 'body', 'pages', 'created', 'meta.author']
    assert query(client) == []


def test_an_unfiltered_draw_fills_the_total_cache_for_the_filtered_draws_after_it():
    """SPEC-C14.3, PRD-C14, PRD-C8: an unfiltered search's count is the total, and the cache keeps it. Were it not
    kept, every filtered draw after it would pay a count of its own, with nothing to show for it."""
    client, cached = (
        Client(total=7, count=40),
        SearchTable('docs', COLUMNS, unique_key='id', total_cache=TotalCache(60)),
    )
    cached.fetch_sync(
        request(*NAMES), client, cache_namespace='app'
    )  # nothing beyond the base filter: the search's own count is the total
    response = cached.fetch_sync(request(*NAMES, search={'value': 'x'}), client, cache_namespace='app')
    assert response.recordsTotal == 7
    assert client.counts == []


async def test_the_async_fetch_fills_the_total_cache_with_an_unfiltered_request_too():
    """SPEC-C14.3 through `fetch`, which has its own copy of the unfiltered branch: a global search right after an
    unfiltered request runs no total count and answers that total."""
    client = AsyncClient(total=7, count=40)
    cached = SearchTable('docs', COLUMNS, unique_key='id', total_cache=TotalCache(60))
    await cached.fetch(request(*NAMES), client, cache_namespace='app')
    response = await cached.fetch(request(*NAMES, search={'value': 'x'}), client, cache_namespace='app')
    assert response.recordsTotal == 7
    assert client.counts == []


def test_an_unfiltered_draw_answers_its_own_count_and_not_a_cached_total():
    """PRD-C8: when nothing filters, `recordsTotal` is the search's own count. A filtered draw cached 40, and the
    index has 41 documents since: the unfiltered draw answers 41 of 41, never 41 of 40. The namespace makes the two
    clients one cluster's, so that the cached 40 is the second one's to read."""
    cached = SearchTable('docs', COLUMNS, unique_key='id', total_cache=TotalCache(60))
    filtered = request(*NAMES, search={'value': 'x'})
    cached.fetch_sync(filtered, Client(total=3, count=40), cache_namespace='cluster')
    response = cached.fetch_sync(request(*NAMES), Client(total=41), cache_namespace='cluster')
    assert (response.recordsTotal, response.recordsFiltered) == (41, 41)


async def test_the_async_fetch_answers_an_unfiltered_draw_by_its_own_count_and_not_a_cached_total():
    """PRD-C8 through `fetch`, which reads the cache in a copy of its own."""
    cached = SearchTable('docs', COLUMNS, unique_key='id', total_cache=TotalCache(60))
    filtered = request(*NAMES, search={'value': 'x'})
    await cached.fetch(filtered, AsyncClient(total=3, count=40), cache_namespace='cluster')
    response = await cached.fetch(request(*NAMES), AsyncClient(total=41), cache_namespace='cluster')
    assert (response.recordsTotal, response.recordsFiltered) == (41, 41)


async def test_the_async_fetch_answers_a_user_error_too():
    """SPEC-E1.1 says `fetch` and `fetch_sync`: each has its own place where the mistake becomes an answer, and
    nothing is sent from either."""
    client = AsyncClient()
    response = await table.fetch(request(*NAMES, **criterion('pages', '=', 'abc')), client)
    assert refused(response, 'invalid_number')
    assert (client.searches, client.counts) == ([], [])


def test_rows_are_read_from_the_source_by_field_including_dotted_paths():
    """SPEC-R1.1: `author` reads `meta.author` and the row has no `meta`; also SPEC-R7.2: a value comes back as
    `_source` holds it, an HTML text unescaped."""
    html = '<b>x</b> & "y"'
    hit = {'_source': {'id': 'a', 'title': html, 'pages': 3, 'meta': {'author': 'Ann'}}, '_score': 1.0}
    hooked = SearchTable('docs', COLUMNS, unique_key='id', row_hooks=RowHooks(row_id=lambda row: row['id']))
    (row,) = hooked.fetch_sync(request(*NAMES), Client(hits=[hit])).data
    assert row == {
        'id': 'a', 'title': html, 'body': None, 'pages': 3, 'created': None, 'author': 'Ann', 'DT_RowId': 'a',
    }  # fmt: skip


@pytest.mark.parametrize('meta', [['Ann'], 'Ann', None])
def test_a_dotted_path_through_a_value_that_is_no_object_reads_nothing(meta: object):
    """SPEC-R1.1: `author` reads `meta.author`; where `meta` is an array without an object, a text or null, the row's
    `author` is None and the page is still answered."""
    hit = {'_source': {'id': 'a', 'meta': meta}, '_score': 1.0}
    (row,) = SearchTable('docs', COLUMNS, unique_key='id').fetch_sync(request(*NAMES), Client(hits=[hit])).data
    assert row['author'] is None


#: Answers that are not known to cover every shard (PRD-E9), as the keys they replace in a complete one
NOT_COVERED = [
    {'_shards': {'total': 2, 'successful': 1, 'failed': 1}},
    {'_shards': {'total': 2, 'successful': 1, 'failed': 0}},  # SPEC-E9.1: a shard missing, none counted as failed
    {'_shards': {'total': 2, 'successful': 2, 'failed': 1}},  # SPEC-E9.1: one counted as failed, none as missing
    {'timed_out': True},  # SPEC-E9.4: every shard answered, and the search timed out
    {'_shards': {'total': 2, 'successful': 2}},  # no failed count: cannot be checked
    {'_shards': {'total': 2, 'failed': 0}},  # nor without the count of those that answered
    {'_shards': None},
    {'_clusters': {'total': 2, 'successful': 1, 'skipped': 1}},  # SPEC-E9.6: a remote cluster skipped
    # SPEC-E9.6: no shard, because the one cluster that holds the indices was skipped, not because none match
    {'_shards': {'total': 0, 'successful': 0, 'skipped': 0, 'failed': 0}, '_clusters': {'total': 1, 'skipped': 1}},
    # SPEC-L1.4: Elasticsearch counts a remote cluster that failed as `failed`, not `skipped`, and its shards in no
    # count of `_shards`, every one of which answered
    {'_clusters': {'total': 2, 'successful': 1, 'skipped': 0, 'running': 0, 'partial': 0, 'failed': 1}},
    # SPEC-L1.4: a remote cluster that answered in part, or is still running, with every shard counted as answered
    {'_clusters': {'total': 2, 'successful': 1, 'skipped': 0, 'running': 0, 'partial': 1, 'failed': 0}},
    {'_clusters': {'total': 2, 'successful': 1, 'skipped': 0, 'running': 1, 'partial': 0, 'failed': 0}},
    # SPEC-E9.6: a cluster not counted as successful, under a name of a later server's
    {'_clusters': {'total': 2, 'successful': 1, 'skipped': 0}},
    # SPEC-L1.4: each count that names a lost cluster tells so by itself, where `successful` is not reported
    {'_clusters': {'total': 2, 'failed': 1}},
    {'_clusters': {'total': 2, 'partial': 1}},
    {'_clusters': {'total': 2, 'running': 1}},
]


@pytest.mark.parametrize('answer', NOT_COVERED)
def test_an_answer_not_known_to_cover_every_shard_raises(answer: dict[str, Any]):
    """SPEC-E9.1, SPEC-E9.4, SPEC-E9.6, SPEC-L1.4."""
    with pytest.raises(PartialResultError):
        table.fetch_sync(request(*NAMES), Client(**answer))


@pytest.mark.parametrize('answer', NOT_COVERED)
async def test_the_async_fetch_raises_on_an_answer_not_known_to_cover_every_shard(answer: dict[str, Any]):
    """SPEC-E9.1, SPEC-E9.4, SPEC-L1.4 through `fetch`, whose normal page search reads its answer apart from
    `fetch_sync`'s: the request filters nothing, so the search's own count is the total, and a partial one must not
    become the answer."""
    with pytest.raises(PartialResultError):
        await table.fetch(request(*NAMES), AsyncClient(**answer))


#: A pattern that matches no index, as OpenSearch 3.10.0 answers it (RUN 2026-12-03): no shard, none failed, and no
#: `aggregations` key at all, the list and counts searches' included
NO_SHARD = {'total': 0, 'successful': 0, 'skipped': 0, 'failed': 0}


@pytest.mark.parametrize(
    ('column', 'declares'),
    [
        pytest.param(
            IndexColumn('id', type='number', searchable=False), 'declares no number kind:', id='a number of no kind'
        ),
        pytest.param(  # the type as an app reads it from its settings, a text of its own
            IndexColumn('id', type=json.loads('"number"'), searchable=False),
            'declares no number kind:',
            id='a number of no kind, from settings',
        ),
        pytest.param(IndexColumn('id', type='number', number='double'), 'declares number="double":', id='a double'),
        pytest.param(IndexColumn('id', type='date'), 'declares type="date":', id='a date'),
    ],
)
def test_a_ranked_list_over_a_key_of_another_kind_says_what_the_key_column_declares(column: IndexColumn, declares: str):
    """PRD-F48: the key column takes no list, and the message says what it declares, which is what the app changes: the
    number kind, that it has none, or the type. Catches one told as another."""
    with pytest.raises(TypeError) as refused:
        SearchTable('docs', [column], unique_key='id').fetch_sync(request('id'), cast('Any', Client()), **ranking([1]))
    assert declares in str(refused.value), str(refused.value)


class NoIndexClient(Client):
    """Answers every search and count as OpenSearch answers a pattern that matches no index."""

    def search(self, *, index: str, body: Mapping[str, Any]) -> Mapping[str, Any]:
        self.searches.append(body)
        return {'took': 0, 'timed_out': False, '_shards': NO_SHARD, 'hits': {'total': {'value': 0, 'relation': 'eq'},
                'max_score': 0.0, 'hits': []}}  # fmt: skip

    def count(self, *, index: str, body: Mapping[str, Any]) -> Mapping[str, Any]:
        self.counts.append(body)
        return {'count': 0, '_shards': NO_SHARD}


class AsyncNoIndexClient(NoIndexClient):
    async def search(self, *, index: str, body: Mapping[str, Any]) -> Mapping[str, Any]:  # type: ignore[override]
        return NoIndexClient.search(self, index=index, body=body)

    async def count(self, *, index: str, body: Mapping[str, Any]) -> Mapping[str, Any]:  # type: ignore[override]
        return NoIndexClient.count(self, index=index, body=body)


@pytest.mark.parametrize('through', ['sync', 'async'])
async def test_a_pattern_that_matches_no_index_is_answered_as_the_empty_table_with_a_warning_per_answer(
    caplog: pytest.LogCaptureFixture, through: str
):
    """SPEC-E9.6, PRD-E9: an answer with no shard at all covers every shard there is (a table on `logs-*` before its
    first index): it was taken for unverifiable and every request raised. It answers no row, `recordsTotal` 0, and
    every option list empty, the counts of `cascade` included, as the answers hold no `aggregations`; each such
    answer logs one WARNING naming the index, so a mistyped pattern does not pass unseen."""
    body = {'searchPanes': {'colour': ['red']}, 'searchPanesLast': 'colour', **PANE_CASCADE}
    params = request(*PANE_NAMES, search={'value': 'MARKER_SEARCH'}, **body)
    with caplog.at_level(logging.DEBUG):
        if through == 'async':
            async_client = AsyncNoIndexClient()
            client: NoIndexClient = async_client
            response = await panes_table.fetch(params, async_client)
        else:
            client = NoIndexClient()
            response = panes_table.fetch_sync(params, client)
    assert response.error is None, response.error
    assert (response.recordsTotal, response.recordsFiltered, response.data) == (0, 0, [])
    assert response.searchPanes is not None
    assert response.searchPanes.options == {'colour': [], 'price': [], 'active': [], 'note': []}
    records = logged(caplog)
    assert {(record.levelname, record.msg, record.__dict__['index']) for record in records} == {
        ('WARNING', 'opensearch_answer_no_shard', 'docs')
    }
    assert len(records) == len(client.searches) + len(client.counts)
    assert 'MARKER' not in repr([vars(record) for record in records])


@pytest.mark.parametrize(
    'clusters',
    [
        {'total': 2, 'successful': 2, 'skipped': 0},
        {'total': 2, 'successful': 2, 'skipped': 0, 'running': 0, 'partial': 0, 'failed': 0},
    ],
    ids=['opensearch', 'elasticsearch'],
)
def test_a_cross_cluster_answer_that_skipped_no_cluster_is_answered(
    caplog: pytest.LogCaptureFixture, clusters: dict[str, int]
):
    """SPEC-E9.6, SPEC-L1.4: a cross-cluster search that skipped no cluster carries `_clusters` with `skipped` 0 (and,
    on Elasticsearch, `failed` 0, and no `failed` on OpenSearch), and it is complete; read as partial, every request
    on a cross-cluster index would raise."""
    client = Client(hits=[{'_source': {'id': 'a'}}], _clusters=clusters)
    with caplog.at_level(logging.DEBUG):
        response = table.fetch_sync(request(*NAMES), client)
    assert [row['id'] for row in response.data] == ['a']
    assert logged(caplog) == []


def test_an_answer_of_more_than_256_shards_is_complete_when_each_answered():
    """PRD-E9: a pattern over many indices searches hundreds of shards; the two counts, read from JSON, are equal numbers
    and not one object. Catches them compared by identity, which holds up to 256 shards and fails every request of a
    larger index."""
    client = Client(total=7, _shards=decoded({'total': 300, 'successful': 300, 'failed': 0}))
    assert table.fetch_sync(request(*NAMES), client).recordsFiltered == 7


def test_a_total_answered_as_a_bare_number_is_the_exact_count():
    """PRD-C9: an engine or a proxy that answers `hits.total` as a number, the form before OpenSearch, says no
    `relation`: the number is the count and nothing is counted again. Catches the number read as an object."""
    client = Client()
    client.answer['hits']['total'] = 7
    response = table.fetch_sync(request(*NAMES), client)
    assert (response.recordsTotal, response.recordsFiltered, client.counts) == (7, 7, [])


def test_a_partial_count_raises_too():
    """SPEC-E9.3."""
    client = Client()
    client.count_answer = {'count': 1, '_shards': {'total': 2, 'failed': 1}}
    with pytest.raises(PartialResultError):
        table.fetch_sync(request(*NAMES, search={'value': 'x'}), client)


async def test_the_async_fetch_raises_on_a_partial_count_too():
    """SPEC-E9.3 through `fetch`: the total is counted where the filtered search is answered, in its own copy."""
    client = AsyncClient()
    client.count_answer = {'count': 1, '_shards': {'total': 2, 'successful': 1, 'failed': 1}}
    with pytest.raises(PartialResultError):
        await table.fetch(request(*NAMES, search={'value': 'x'}), client)


def test_a_page_beyond_the_result_window_asks_for_the_count_and_never_for_a_page():
    """SPEC-C12.1, SPEC-C11.1, SPEC-C10.4's refusal: the refusal carries the real counts; the one count of the table's
    query (the total is its reuse, PRD-C8) runs before it, and no page search."""
    client = Client(count=20000)
    response = table.fetch_sync(request(*NAMES, start=9995, length=10), client)
    assert 'its first and its last 10,000 rows only' in refused(response, 'page_out_of_range')
    assert (response.recordsTotal, response.recordsFiltered) == (20000, 20000)
    assert client.searches == []
    assert client.counts == [{'query': {'bool': {'must': [{'term': {'published': True}}]}}}]


@pytest.mark.parametrize(
    ('searched', 'names', 'body', 'code', 'text'),
    [
        (
            table,
            NAMES,
            {'column_search': {'body': {'multi_values': ['a']}}},  # `body` is analysed text with no keyword field
            'invalid_filter',
            'The column "body" can be searched only for text it contains, not for a list of exact values. Type the '
            'text to search for instead.',
        ),
        (
            table,
            NAMES,
            {'searchPanes': {'body': ['a']}},  # a pane selects exact values too
            'invalid_filter',
            'The column "body" can be searched only for text it contains, not for a list of exact values. Type the '
            'text to search for instead.',
        ),
        (
            table,
            NAMES,
            {'column_search': {'pages': {'multi_values': ['7', 'x']}}},  # the list is read where the body is built
            'invalid_number',
            'Each value in the filter on "pages" must be a number, written like 42 or -3.5.',
        ),
        (
            table,
            NAMES,
            {'column_search': {'pages': {'value': '7 8'}}},  # one value, read where the body is built: not a list
            'invalid_number',
            'The filter on "pages" needs one number, written like 42 or -3.5.',
        ),
        (
            SearchTable(
                'docs',
                [IndexColumn('pages', type='number', number='integer'), Column('created', type='date')],
                unique_key='pages',
            ),
            ('pages', 'created'),
            {'search': {'value': 'x'}},
            'invalid_filter',
            'No column of this table can be searched from the search box. Clear it and use a column filter instead.',
        ),
        (
            SearchTable(
                'docs', COLUMNS, unique_key='id', max_result_window=3
            ),  # the number in the text is the table's own
            NAMES,
            {'start': 4, 'length': 3},
            'page_out_of_range',
            'This table can be paged through its first and its last 3 rows only. Go to one of those pages, or narrow the '
            'search so fewer rows match.',
        ),
    ],
    ids=[
        'exact-values-on-analysed-text',
        'pane-on-analysed-text',
        'list-on-a-number-column',
        'one-value',
        'no-text-column',
        'page',
    ],
)
def test_a_user_error_found_while_the_body_is_built_says_what_is_wrong_and_what_to_do(
    searched: SearchTable, names: tuple[str, ...], body: dict[str, Any], code: str, text: str
):
    """SPEC-E4.23, SPEC-E4.25, SPEC-E4.6, SPEC-E4.15, SPEC-E4.24: the texts of the mistakes only the OpenSearch build
    finds, and one the plan finds with this backend's description of the columns (`no-text-column`: a number and a
    date take no part in the search here). The plan's mistakes on every backend are asserted once, in
    tests/test_sql.py."""
    assert refused(searched.fetch_sync(request(*names, **body), Client()), code) == text


def test_a_filter_mistake_comes_before_a_page_beyond_the_result_window():
    """SPEC-E3.5: step 4 before step 5, so the user first hears of the filter they can change."""
    params = request(*FLAG_NAMES, start=9995, length=10, **criterion('active', '=', 'yes'))
    client = Client()
    assert 'true or false' in refused(flags.fetch_sync(params, client))
    assert (client.searches, client.counts) == ([], [])  # the mistake of a lower step runs no count either


@pytest.mark.parametrize('found_in_the_build', ['a column search that is no number', 'no column to search'])
def test_a_mistake_found_while_the_body_is_built_waits_for_an_earlier_step_of_the_plan(found_in_the_build: str):
    """PRD-E3 across the two places a mistake is found: one from the build must not be raised on the spot, since the
    plan may hold one of a lower step."""
    if found_in_the_build == 'a column search that is no number':  # step 2, beside a control character (step 1)
        searched = table
        params = request(*NAMES, column_search={'pages': {'value': 'abc'}}, **criterion('title', '=', 'a\x00b'))
        expected = 'invalid_character'
    else:  # step 4: only a number and a date column, which take no free text; beside a date of the wrong format
        searched = SearchTable(
            'docs',
            [IndexColumn('pages', type='number', number='integer'), Column('created', type='date')],
            unique_key='pages',
        )
        params = request('pages', 'created', search={'value': 'x'}, **criterion('created', '=', 'xx'))
        expected = 'invalid_date'
    refused(searched.fetch_sync(params, Client()), expected)


def test_a_mistake_found_while_the_body_is_built_comes_first_when_it_is_read_first():
    """SPEC-E3.10: the column search `abc` on `pages` is found only while the body is built, and the list on `created`
    by the plan; both are of step 2, and `pages` is read first. Catches the plan's mistake answered before an earlier
    one of the same step that the build finds."""
    searches = {'pages': {'value': 'abc'}, 'created': {'multi_values': ['2024-13-01']}}
    client = Client()
    refused(table.fetch_sync(request(*NAMES, column_search=searches), client), 'invalid_number')
    assert (client.searches, client.counts) == ([], [])


# -- the counts before a refusal, and the empty page past the end (PRD-C3, PRD-C9, PRD-C11, PRD-C12) ---

EVERYTHING = {'query': {'match_all': {}}}


class Counting(Client):
    """Answers a count by what it is asked: the query that matches everything (the total of a table without a base
    filter) is `total`, any other `filtered`. The order of the calls is not part of the contract."""

    def __init__(self, *, total: int, filtered: int, **answer: Any):
        super().__init__(**answer)
        self.numbers = {'total': total, 'filtered': filtered}

    def count(self, *, index: str, body: Mapping[str, Any]) -> Mapping[str, Any]:
        self.counts.append(body)
        return {'count': self.numbers['total' if body == EVERYTHING else 'filtered'], '_shards': SHARDS}


class AsyncCounting(Counting):
    async def search(self, *, index: str, body: Mapping[str, Any]) -> Mapping[str, Any]:  # type: ignore[override]
        return Client.search(self, index=index, body=body)

    async def count(self, *, index: str, body: Mapping[str, Any]) -> Mapping[str, Any]:  # type: ignore[override]
        return Counting.count(self, index=index, body=body)


def bounded(window: int) -> SearchTable:
    return SearchTable('docs', COLUMNS, unique_key='id', max_result_window=window)


def test_a_refusal_with_counts_logs_one_line_and_an_empty_page_none(caplog: pytest.LogCaptureFixture):
    """SPEC-E4.24 with the counts of C12.1: the refusal is logged once, and the line holds neither a count nor the
    search text; the empty page of PRD-C3 is no refusal and logs nothing."""
    client = Counting(total=4242, filtered=1717)
    with caplog.at_level(logging.DEBUG):
        bounded(3).fetch_sync(request(*NAMES, start=4, length=3, search={'value': 'MARKER'}), client)
    assert [(record.levelname, record.msg) for record in caplog.records] == [
        ('WARNING', 'datatables_page_out_of_range')
    ]
    logged = logged_text(caplog)
    assert not any(text in logged for text in ('4242', '1717', 'MARKER'))
    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        bounded(3).fetch_sync(request(*NAMES, start=5000), client)  # past the 4242 rows the unfiltered count gives
    assert caplog.records == []


async def test_the_async_fetch_counts_before_the_refusal_too():
    """SPEC-C12.1, SPEC-C12.3, SPEC-C11.1 through `fetch`, which builds its answer apart from `fetch_sync`: a filtered
    refusal, so that both of its counts are run."""
    client = AsyncCounting(total=40, filtered=7)
    response = await bounded(3).fetch(request(*NAMES, start=2, length=3, search={'value': 'x'}), client)
    assert (response.errorCode, response.recordsTotal, response.recordsFiltered) == ('page_out_of_range', 40, 7)
    assert client.searches == []
    assert len(client.counts) == 2
    assert EVERYTHING in client.counts


@pytest.mark.parametrize(
    ('filtering', 'total', 'filtered', 'start'),
    [
        ({}, 4, 4, 10),  # well past the end
        # A start equal to the filtered count is past the last row, and the total is not what it is compared with
        ({'search': {'value': 'x'}}, 40, 7, 7),
    ],
    ids=['past-the-end', 'at-the-end-of-a-filtered-set'],
)
def test_a_start_past_the_end_is_an_empty_page_also_beyond_the_result_window(
    filtering: dict[str, Any], total: int, filtered: int, start: int
):
    """SPEC-C3.3: PRD-C3 wins over PRD-C12, and no page is searched for."""
    client = Counting(total=total, filtered=filtered)
    response = bounded(2).fetch_sync(request(*NAMES, start=start, **filtering), client)
    assert (response.errorCode, response.recordsTotal, response.recordsFiltered) == (None, total, filtered)
    assert response.data == []
    assert client.searches == []


@pytest.mark.parametrize(
    ('filtering', 'total', 'filtered', 'start'),
    [({}, 4, 4, 10), ({'search': {'value': 'x'}}, 40, 7, 7)],
    ids=['past-the-end', 'at-the-end-of-a-filtered-set'],
)
async def test_the_async_fetch_answers_a_start_past_the_end_as_an_empty_page_beyond_the_window_too(
    filtering: dict[str, Any], total: int, filtered: int, start: int
):
    """SPEC-C3.3 through `fetch`: PRD-C3 wins over PRD-C12, and no page is searched for."""
    client = AsyncCounting(total=total, filtered=filtered)
    response = await bounded(2).fetch(request(*NAMES, start=start, **filtering), client)
    assert (response.errorCode, response.recordsTotal, response.recordsFiltered) == (None, total, filtered)
    assert response.data == []
    assert client.searches == []


def test_the_largest_start_is_an_empty_page_and_no_search_carries_it():
    """SPEC-C3.2 on this backend: a `from` of 2^53-1 is one a cluster refuses, so none is sent."""
    client = Counting(total=4, filtered=4)
    response = SearchTable('docs', COLUMNS, unique_key='id').fetch_sync(request(*NAMES, start=2**53 - 1), client)
    assert (response.errorCode, response.recordsTotal, response.recordsFiltered, response.data) == (None, 4, 4, [])
    assert client.searches == []


def test_a_filtered_refusal_counts_the_filtered_set_and_the_total_each_by_its_own_query():
    """SPEC-C12.3: with a search the total is a count of its own (PRD-C8). Which answer is which is told by the call's
    body: the order of the two calls is not part of the contract."""
    sent = Client()
    bounded(3).fetch_sync(request(*NAMES, length=3, search={'value': 'x'}), sent)  # what the same filter asks for
    client = Counting(total=40, filtered=7)
    response = bounded(3).fetch_sync(request(*NAMES, start=2, length=3, search={'value': 'x'}), client)
    assert (response.errorCode, response.recordsTotal, response.recordsFiltered) == ('page_out_of_range', 40, 7)
    assert client.searches == []
    assert len(client.counts) == 2
    assert EVERYTHING in client.counts
    assert {'query': sent.searches[0]['query']} in client.counts


def test_the_total_cache_serves_the_refusal_too():
    """SPEC-C12.4: the second refusal within the TTL runs only the count of the filtered set."""
    cached = SearchTable('docs', COLUMNS, unique_key='id', max_result_window=3, total_cache=TotalCache(60))
    client = Counting(total=40, filtered=7)
    params = request(*NAMES, start=2, length=3, search={'value': 'x'})
    cached.fetch_sync(params, client, cache_namespace='app')
    response = cached.fetch_sync(params, client, cache_namespace='app')
    assert (response.errorCode, response.recordsTotal, response.recordsFiltered) == ('page_out_of_range', 40, 7)
    assert len(client.counts) == 3
    assert client.counts.count(EVERYTHING) == 1


async def test_the_total_cache_serves_the_async_refusal_too():
    """SPEC-C12.4 through `fetch`, which fills and reads the cache by its own lines."""
    cached = SearchTable('docs', COLUMNS, unique_key='id', max_result_window=3, total_cache=TotalCache(60))
    client = AsyncCounting(total=40, filtered=7)
    params = request(*NAMES, start=2, length=3, search={'value': 'x'})
    await cached.fetch(params, client, cache_namespace='app')
    response = await cached.fetch(params, client, cache_namespace='app')
    assert (response.errorCode, response.recordsTotal, response.recordsFiltered) == ('page_out_of_range', 40, 7)
    assert len(client.counts) == 3
    assert client.counts.count(EVERYTHING) == 1


@pytest.mark.parametrize(
    ('filtering', 'total', 'counts'),
    [
        ({}, 23456, 1),  # the filtered set is the whole table: its count is the total (PRD-C8)
        ({'search': {'value': 'x'}}, 40000, 2),  # the total stays a count of its own
    ],
    ids=['unfiltered', 'filtered'],
)
def test_a_lower_bound_is_replaced_by_an_exact_count(filtering: dict[str, Any], total: int, counts: int):
    """SPEC-C9.1, SPEC-C9.2: a search that answers `gte` 10,000 says only that there are at least that many. The
    recount sends the search's query alone, not the whole search body."""
    client = Counting(total=total, filtered=23456)
    client.answer['hits']['total'] = decoded({'value': 10000, 'relation': 'gte'})
    response = SearchTable('docs', COLUMNS, unique_key='id').fetch_sync(request(*NAMES, **filtering), client)
    assert (response.recordsTotal, response.recordsFiltered) == (total, 23456)
    assert len(client.counts) == counts
    assert {'query': client.searches[0]['query']} in client.counts


@pytest.mark.parametrize(
    ('filtering', 'total', 'counts'),
    [({}, 23456, 1), ({'search': {'value': 'x'}}, 40000, 2)],
    ids=['unfiltered', 'filtered'],
)
async def test_the_async_fetch_replaces_a_lower_bound_too(filtering: dict[str, Any], total: int, counts: int):
    """SPEC-C9.1, SPEC-C9.2 through `fetch`: unfiltered, the total is the exact count, not the lower bound; the
    recount sends the search's query alone."""
    client = AsyncCounting(total=total, filtered=23456)
    client.answer['hits']['total'] = {'value': 10000, 'relation': 'gte'}
    plain = SearchTable('docs', COLUMNS, unique_key='id')
    response = await plain.fetch(request(*NAMES, **filtering), client)
    assert (response.recordsTotal, response.recordsFiltered) == (total, 23456)
    assert len(client.counts) == counts
    assert {'query': client.searches[0]['query']} in client.counts


@pytest.mark.parametrize(
    ('column', 'value', 'code'),
    [
        ('pages', '7 8', 'invalid_number'),  # several words
        ('pages', '!78', 'invalid_number'),  # a negated word of two characters is a word
        ('created', '!2024', 'invalid_date'),
        ('created', '2024-13', 'invalid_date'),
    ],
)
def test_a_column_search_a_number_or_date_column_cannot_read_has_its_code(column: str, value: str, code: str):
    """SPEC-E3.6, SPEC-F33.2, SPEC-F34.2: these are found only while the request body is built, and nothing is
    sent."""
    client = Client()
    refused(table.fetch_sync(request(*NAMES, column_search={column: {'value': value}}), client), code)
    assert (client.searches, client.counts) == ([], [])


@pytest.mark.parametrize('condition', ['=', '!=', 'starts', '!starts', 'ends', '!ends'])
def test_a_condition_that_needs_a_whole_string_is_refused_on_analysed_text(condition: str):
    """SPEC-D19.1: analysed text holds no whole string to equal or to anchor on, so the plan refuses these, for the
    user to read, before anything is sent."""
    client = Client()
    text = refused(table.fetch_sync(request(*NAMES, **criterion('body', condition, 'red fox')), client))
    assert text == (
        f'The condition "{condition}" cannot be used on "body", which holds analysed text only. Search the column '
        'for words, or choose contains, !contains, null or !null.'
    )
    assert (client.searches, client.counts) == ([], [])


@pytest.mark.parametrize(
    ('body', 'expected'),
    [
        (criterion('body', 'contains', 'red fox'), {'match_phrase': {'body': 'red fox'}}),
        (
            criterion('body', '!contains', 'red fox'),
            {'bool': {'must_not': [{'match_phrase': {'body': 'red fox'}}]}},
        ),
        (criterion('body', 'null'), {'bool': {'must_not': [{'exists': {'field': 'body'}}]}}),
        (criterion('body', '!null'), {'exists': {'field': 'body'}}),
        (
            {'column_search': {'body': {'value': 'red fox'}}},
            {'bool': {'must': [{'match_phrase': {'body': 'red'}}, {'match_phrase': {'body': 'fox'}}]}},
        ),
        ({'column_search': {'body': {'multi_values': ['']}}}, {'bool': {'must_not': [{'exists': {'field': 'body'}}]}}),
        (
            {'column_search': {'body': {'value': '^()$', 'regex': True}}},
            {'bool': {'must_not': [{'exists': {'field': 'body'}}]}},
        ),
    ],
    ids=['contains', 'not-contains', 'null', 'not-null', 'column-search', 'empty-list', 'empty-categorical'],
)
def test_analysed_text_still_answers_words_contains_null_and_an_empty_list(
    body: dict[str, Any], expected: dict[str, Any]
):
    """SPEC-D19.2, SPEC-D19.3, SPEC-F11.7: the refusals of the test above reach no further than their list."""
    client = Client()
    table.fetch_sync(request(*NAMES, **body), client)
    assert query(client) == [expected]


def test_a_hook_on_analysed_text_is_a_schema_error_that_names_the_column_and_the_fix():
    """SPEC-D20.1: a hook compares by equality, which analysed text cannot answer (PRD-D19)."""
    with pytest.raises(SchemaError) as raised:
        SearchTable(
            'docs',
            [IndexColumn('id', text='keyword'), IndexColumn('body', text='text', search_value=str.upper)],
            unique_key='id',
        )
    assert str(raised.value) == (
        'The column "body" has a search_value hook but holds analysed text only, which a hook compares by equality. '
        'Declare it text="keyword" or "text+keyword", or remove the hook.'
    )


@pytest.mark.parametrize('kind', ['keyword', 'text+keyword'])
def test_a_hook_on_a_column_with_a_keyword_field_is_declared(kind: str):
    SearchTable(
        'docs',
        [IndexColumn('id', text='keyword'), IndexColumn('secret', text=cast('Any', kind), search_value=str.upper)],
        unique_key='id',
    )


@pytest.mark.parametrize(
    ('column', 'code', 'event'),
    [
        ('pages', 'invalid_number', 'datatables_number_unreadable'),
        ('body', 'invalid_filter', 'datatables_search_refused'),
    ],
    ids=['number', 'exact-match-on-analysed-text'],
)
def test_a_mistake_found_while_the_body_is_built_is_logged_once(
    caplog: pytest.LogCaptureFixture, column: str, code: str, event: str
):
    """SPEC-E13.1 for the refusals of this backend's own: a value its number column cannot read, and a list of
    exact values on analysed text, which has no whole string to match. The value is in no record."""
    params = request(*NAMES, column_search={column: {'multi_values': ['MARKER']}})
    with caplog.at_level(logging.DEBUG):
        refused(table.fetch_sync(params, Client()), code)
    assert [(record.name, record.levelname, record.msg) for record in caplog.records] == [
        ('datatables_backend', 'WARNING', event)
    ]
    assert 'MARKER' not in repr([vars(record) for record in caplog.records])


# -- searches ---


def _in_column(word: str) -> list[dict[str, Any]]:
    """What one word asks of each searched column of NAMES, in column order: id (keyword), title (text+keyword), body
    (text), author (text+keyword)."""

    def wildcard(field: str) -> dict[str, Any]:
        return {'wildcard': {field: {'value': f'*{word}*', 'case_insensitive': True}}}

    def both(field: str) -> dict[str, Any]:
        return {'bool': {'should': [{'match_phrase': {field: word}}, wildcard(f'{field}.keyword')],
                         'minimum_should_match': 1}}  # fmt: skip

    return [wildcard('id'), both('title'), {'match_phrase': {'body': word}}, both('meta.author')]


def test_a_negated_word_of_the_global_search_is_excluded_from_every_searched_column():
    """SPEC-F5.1, SPEC-F5.2: a `must_not` keeps a document without the field, so a missing value passes."""
    client = Client()
    table.fetch_sync(request(*NAMES, search={'value': '!pipe'}), client)
    assert query(client) == [{'bool': {'must': [{'bool': {'must_not': [clause]}} for clause in _in_column('pipe')]}}]


def test_a_column_search_holds_its_words_and_negations_as_plain_text_clauses():
    """SPEC-F2.1, SPEC-F8.1: no query syntax is read; `-x` and `OR` are words."""
    client, params = Client(), request(*NAMES)
    params.columns[2].search.value = 'granny !green -x'
    table.fetch_sync(params, client)
    assert query(client) == [
        {
            'bool': {
                'must': [
                    {'match_phrase': {'body': 'granny'}},
                    {'bool': {'must_not': [{'match_phrase': {'body': 'green'}}]}},
                    {'match_phrase': {'body': '-x'}},
                ]
            }
        }
    ]


def test_a_phrase_in_a_column_search_is_a_phrase_match_on_analysed_text():
    """SPEC-F4.1: a phrase is one word inside one column. `match` would find text holding only one of its words."""
    client, params = Client(), request(*NAMES)
    params.columns[1].search.value = '"red apple"'
    params.columns[2].search.value = '"granny smith" !"green tea"'
    table.fetch_sync(params, client)
    title, body = query(client)
    assert title == {
        'bool': {
            'should': [
                {'match_phrase': {'title': 'red apple'}},
                {'wildcard': {'title.keyword': {'value': '*red apple*', 'case_insensitive': True}}},
            ],
            'minimum_should_match': 1,
        }
    }
    assert body == {
        'bool': {
            'must': [
                {'match_phrase': {'body': 'granny smith'}},
                {'bool': {'must_not': [{'match_phrase': {'body': 'green tea'}}]}},
            ]
        }
    }


@pytest.mark.parametrize('column', ['pages', 'created'])
def test_a_column_search_with_no_word_sends_no_clause_on_a_number_or_a_date(column: str):
    """SPEC-F6.2: a number or a date is read as one value, so `"` would be refused as unreadable; it is no word."""
    client, params = Client(), request(*NAMES)
    params.columns[NAMES.index(column)].search.value = '"'
    assert table.fetch_sync(params, client).error is None
    assert query(client) == []


@pytest.mark.parametrize(
    ('column', 'term', 'code'), [('pages', '7', 'invalid_number'), ('created', '2024', 'invalid_date')]
)
def test_a_number_or_date_search_without_a_word_is_idle_and_one_with_a_word_is_read_whole(
    column: str, term: str, code: str
):
    """SPEC-F34.3: PRD-F6 decides the whole text before it is read as one term. Breaks if a text with no word is
    read as a number or a date (`!7` refused), or if a text holding `!` or quotes beside a word is read as that word
    alone (`!x 7` answered as `7`)."""

    def sent(value: str) -> tuple[DTResponse, Client]:
        client = Client()
        return table.fetch_sync(request(*NAMES, column_search={column: {'value': value}}), client), client

    (response, client), (_, without) = sent('!7'), sent('')
    assert response.error is None, response.error
    assert (client.searches, client.counts) == (without.searches, without.counts)
    for text in (f'!x {term}', f'"" {term}'):
        response, client = sent(text)
        refused(response, code)
        assert (client.searches, client.counts) == ([], [])


def test_a_date_column_search_reads_a_day_with_a_time_after_it_as_that_day():
    """SPEC-F34.1: the time comes after a space, and it is one date term all the same, not several (PRD-F34)."""
    client, params = Client(), request(*NAMES)
    params.columns[4].search.value = '2026-07-15 10:00:00'
    table.fetch_sync(params, client)
    assert query(client) == [{'range': {'created': {'gte': '2026-07-15', 'lt': '2026-07-16', 'format': 'strict_date'}}}]


def test_a_list_on_a_date_column_is_a_day_range_for_each_entry():
    """SPEC-F21.5, SPEC-F21.7: an entry is the day `=` matches, not a term (an instant on a date-time field), and an
    empty entry a missing field."""
    client = Client()
    table.fetch_sync(request(*NAMES, column_search={'created': {'multi_values': ['2026-07-16', '']}}), client)
    assert query(client) == [
        {
            'bool': {
                'should': [
                    {'range': {'created': {'gte': '2026-07-16', 'lt': '2026-07-17', 'format': 'strict_date'}}},
                    {'bool': {'must_not': [{'exists': {'field': 'created'}}]}},
                ],
                'minimum_should_match': 1,
            }
        }
    ]


@pytest.mark.parametrize(
    ('body', 'sent'),
    [
        (
            criterion('created', '=', '9999-12-31'),
            {'range': {'created': {'gte': '9999-12-31', 'format': 'strict_date'}}},
        ),
        (
            criterion('created', 'contains', '9999'),
            {'range': {'created': {'gte': '9999-01-01', 'format': 'strict_date'}}},
        ),
        (criterion('created', '<=', '9999-12-31'), {'exists': {'field': 'created'}}),
        (
            {'column_search': {'created': {'multi_values': ['9999-12-31']}}},
            {
                'bool': {
                    'should': [{'range': {'created': {'gte': '9999-12-31', 'format': 'strict_date'}}}],
                    'minimum_should_match': 1,
                }
            },
        ),
        (
            {'column_search': {'created': {'value': '9999-12'}}},
            {'range': {'created': {'gte': '9999-12-01', 'format': 'strict_date'}}},
        ),
    ],
    ids=['equals', 'contains-year', 'at-most', 'list', 'column-search'],
)
def test_a_condition_that_reaches_the_last_day_sends_no_upper_bound(body: dict[str, Any], sent: dict[str, Any]):
    """SPEC-F24.1: no day follows 9999-12-31, so a condition that reaches it sends a range with no upper bound, and
    `<=` it, which has no bound at all, the documents that have the field. It catches a next day computed past the last
    day (OverflowError) and an empty range, whose answer would be OpenSearch's to choose."""
    client = Client()
    response = table.fetch_sync(request(*NAMES, **body), client)
    assert response.error is None, response.error
    assert query(client) == [sent]


MISSING = {'bool': {'must_not': [{'exists': {'field': 'pages'}}]}}


@pytest.mark.parametrize(
    ('column', 'values', 'expected'),
    [
        # Beside a value: a string folds, so each value is a term query; a number is one terms query
        (
            'title',
            ['', 'a'],
            {
                'bool': {
                    'should': [
                        {'term': {'title.keyword': {'value': 'a', 'case_insensitive': True}}},
                        {'bool': {'must_not': [{'exists': {'field': 'title'}}]}},
                    ],
                    'minimum_should_match': 1,
                }
            },
        ),
        ('pages', [' ', '7'], {'bool': {'should': [{'terms': {'pages': [7]}}, MISSING], 'minimum_should_match': 1}}),
        # Analysed text has no whole string for a list of values, but it can be missing
        ('body', [''], {'bool': {'must_not': [{'exists': {'field': 'body'}}]}}),
    ],
)
def test_an_empty_entry_of_a_list_is_a_missing_field(column: str, values: list[str], expected: dict[str, Any]):
    """SPEC-F20.2, SPEC-F33.4, SPEC-F33.5: the entry is never sent as a value. On a number column white
    space is such an entry too."""
    client = Client()
    table.fetch_sync(request(*NAMES, column_search={column: {'multi_values': values}}), client)
    assert query(client) == [expected]


@pytest.mark.parametrize(
    'unfolded',
    [
        Column('secret', search_value=str.upper),  # PRD-F9, PRD-D15, PRD-D18: the transformed value, as stored
        Column('secret', fold_case=False),  # SPEC-D21.2: the value as sent
    ],
)
def test_an_exact_match_on_a_column_the_library_does_not_fold_is_sent_plain(unfolded: Column):
    """A `term` without `case_insensitive`, and a list as one `terms` query: the field's mapping decides."""
    plain = SearchTable('docs', [IndexColumn('id', text='keyword'), unfolded], unique_key='id')
    client = Client()
    plain.fetch_sync(request('id', 'secret', **criterion('secret', '=', 'A')), client)
    plain.fetch_sync(request('id', 'secret', column_search={'secret': {'multi_values': ['A', 'B']}}), client)
    assert [search['query']['bool']['must'] for search in client.searches] == [
        [{'term': {'secret.keyword': 'A'}}],
        [{'terms': {'secret.keyword': ['A', 'B']}}],
    ]


@pytest.mark.parametrize(
    ('result', 'sent'),
    [(True, True), (5, 5), (1.5, 1.5), (Decimal('1.50'), 1.5)],
    ids=['bool', 'int', 'float', 'decimal'],
)
def test_a_hook_result_that_is_no_string_is_sent_as_it_is_by_every_exact_match(result: object, sent: object):
    """SPEC-D15.2: SearchBuilder's `=`, a column search, the global search and a list each send the hook's result as
    the JSON value it is, as the SQL backend binds it, a `Decimal` as a plain JSON number (SPEC-A8.1). `=` sent its
    Python text: `True` for a bool, which a keyword field holding JSON `true` indexes as `true`, so `=` found nothing
    where the list found the row."""
    hooked = SearchTable(
        'docs',
        [IndexColumn('id', text='keyword', searchable=False), Column('secret', search_value=lambda _: result)],
        unique_key='id',
    )
    client = Client()
    hooked.fetch_sync(request('id', 'secret', **criterion('secret', '=', 'x')), client)
    hooked.fetch_sync(request('id', 'secret', column_search={'secret': {'value': 'x'}}), client)
    hooked.fetch_sync(request('id', 'secret', search={'value': 'x'}), client)
    hooked.fetch_sync(request('id', 'secret', column_search={'secret': {'multi_values': ['x']}}), client)
    term = [{'term': {'secret.keyword': sent}}]
    musts = [search['query']['bool']['must'] for search in client.searches]
    assert json.loads(json.dumps(musts)) == [term, term, term, [{'terms': {'secret.keyword': [sent]}}]]


@pytest.mark.parametrize(
    ('condition', 'value', 'pattern'),
    [
        ('contains', 'ä.b', '.*ä\\.b.*'),
        ('starts', 'b.ä', 'b\\.ä.*'),  # the letter is not the first character
        ('ends', 'B.Ä', '.*B\\.Ä'),  # nor a small one
        ('=', f'ä{chr(0xFF08)}', f'ä\\{chr(0xFF08)}'),  # a fullwidth bracket, which a normalizer can make a `(`
        ('=', chr(0x24D3), chr(0x24D3)),  # a circled d, cased and no letter: a normalizer can make it `d`, and `\d`
        # Whitespace, here a space and an ideographic space: a normalizer that trims would leave a backslash at the
        # end of the pattern
        ('=', f'ä {chr(0x3000)}', f'ä {chr(0x3000)}'),
        # A small letter whose capital has a higher code point, and that capital
        ('=', 'ÿ', 'ÿ'),
        ('=', 'Ÿ', 'Ÿ'),
    ],
)
def test_a_value_with_a_cased_letter_outside_ascii_is_a_regexp_in_any_case(condition: str, value: str, pattern: str):
    """PRD-F9 (SPEC-F9.13): `case_insensitive` folds such a letter on a `regexp` query only. Every character of the
    value that is neither alphanumeric, nor cased, nor whitespace gets a backslash, and the pattern is open where
    the condition is."""
    client = Client()
    table.fetch_sync(request(*NAMES, **criterion('id', condition, value)), client)
    assert query(client) == [{'regexp': {'id': {'value': pattern, 'case_insensitive': True}}}]


def test_a_negated_starts_is_anchored_at_the_start():
    """SPEC-F9.13: `!starts` is the query of `starts` in a `must_not`, open at its end and not at its start."""
    client = Client()
    table.fetch_sync(request(*NAMES, **criterion('id', '!starts', 'ä')), client)
    assert query(client) == [{'bool': {'must_not': [{'regexp': {'id': {'value': 'ä.*', 'case_insensitive': True}}}]}}]


def test_each_value_of_a_list_gets_the_query_its_letters_ask_for():
    """SPEC-F9.13: a list is one query for each value, a `regexp` for the value with a cased letter outside ASCII."""
    client = Client()
    table.fetch_sync(request(*NAMES, column_search={'id': {'multi_values': ['ä', 'b']}}), client)
    (clause,) = query(client)
    assert clause['bool']['should'] == [
        {'regexp': {'id': {'value': 'ä', 'case_insensitive': True}}},
        {'term': {'id': {'value': 'b', 'case_insensitive': True}}},
    ]


def test_the_longest_value_a_request_may_hold_is_a_regexp():
    """SPEC-F9.18: a value of 255 code points, the longest any value may be (PRD-F14) and the longest measured as a
    `regexp` on every server, is one. The letter here is outside the BMP and the rest are dots, each of which gets
    a backslash: the length is the value's, in code points, not the pattern's. A longer value never gets here: it is
    refused as `value_too_long`."""
    deseret, client = chr(0x10400), Client()
    table.fetch_sync(request(*NAMES, **criterion('id', '=', deseret + '.' * 254)), client)
    assert query(client) == [{'regexp': {'id': {'value': deseret + '\\.' * 254, 'case_insensitive': True}}}]


FULLWIDTH_MARKS = [chr(0xFF0A), chr(0xFF1F), chr(0xFF3C)]  # the fullwidth asterisk, question mark and backslash
#: Every other character outside ASCII that NFKC makes `*`, `?` or `\\` (the small and vertical forms, computed over
#: all of Unicode), and the two that only `asciifolding` makes `*` (the low asterisk and the asterisk operator)
FOLDED_MARKS = [*FULLWIDTH_MARKS, *map(chr, (0xFE16, 0xFE56, 0xFE61, 0xFE68, 0x204E, 0x2217))]


@pytest.mark.parametrize('mark', FOLDED_MARKS)
def test_a_search_for_a_mark_outside_ascii_is_a_regexp_with_the_mark_behind_a_backslash(mark: str):
    """SPEC-F9.19: a normalizer can make such a mark an ASCII `*`, `?` or `\\`, which a `wildcard` query then reads
    as its own syntax: the search finds too much, or misses its own row. A row turns red when its mark is sent in a
    `wildcard` again."""
    client = Client()
    table.fetch_sync(request(*NAMES, **criterion('id', 'contains', f'a{mark}b')), client)
    assert query(client) == [{'regexp': {'id': {'value': f'.*a\\{mark}b.*', 'case_insensitive': True}}}]


@pytest.mark.parametrize('value', ['a™b', 'a❤️b', 'a…b', 'a€b', 'O\u2019Brien', 'a\u2013b', 'a⁇b'])
def test_a_symbol_no_normalizer_makes_a_wildcard_mark_keeps_its_wildcard(value: str):
    """SPEC-F9.19: only a character that folds to `*`, `?` or `\\` alone is a regexp. A regexp of `™` would read
    `\\tm` after an NFKC normalizer, a class that does not exist (the server refuses the search), and `…` would read
    as `\\...`, two characters of any kind; `⁇` folds to two marks, for which no query measured is right."""
    client = Client()
    table.fetch_sync(request(*NAMES, **criterion('id', 'contains', value)), client)
    assert query(client) == [{'wildcard': {'id': {'value': f'*{value}*', 'case_insensitive': True}}}]


def test_a_regexp_gives_no_backslash_to_what_a_normalizer_makes_a_letter_or_drops():
    """SPEC-F9.19: a cased letter outside ASCII makes the search a regexp. `™` (NFKC `TM`), `℀` (`a/c`) and a combining
    accent or variation selector (which a normalizer composes or drops) go in bare: a backslash before them would become
    a class (`\\t`) or land on the next character; so do a spacing mark, an enclosing one and a joiner. Another symbol
    (`❤`, `…`) keeps its backslash."""
    client = Client()
    marks = '\u0903\u20dd\u200d'
    table.fetch_sync(request(*NAMES, **criterion('id', 'contains', f'Ä™℀❤\ufe0fe\u0301…{marks}')), client)
    pattern = f'.*Ä™℀\\❤\ufe0fe\u0301\\…{marks}.*'
    assert query(client) == [{'regexp': {'id': {'value': pattern, 'case_insensitive': True}}}]


def test_a_fullwidth_mark_changes_no_exact_match():
    """SPEC-F9.19: an exact match is a `term`, which the server compares as a whole, so it stays one."""
    client, mark = Client(), FULLWIDTH_MARKS[0]
    table.fetch_sync(request(*NAMES, **criterion('id', '=', f'a{mark}b')), client)
    assert query(client) == [{'term': {'id': {'value': f'a{mark}b', 'case_insensitive': True}}}]


def test_a_value_outside_ascii_without_case_keeps_its_query():
    """SPEC-F9.14: a script without case has nothing to fold, so the value is sent as before."""
    client = Client()
    table.fetch_sync(request(*NAMES, **criterion('id', '=', '日本.')), client)
    assert query(client) == [{'term': {'id': {'value': '日本.', 'case_insensitive': True}}}]


@pytest.mark.parametrize(
    ('unfolded', 'condition', 'clause'),
    [
        (Column('secret', fold_case=False), '=', {'term': {'secret.keyword': 'ä'}}),  # PRD-D21: exact matches only
        (
            Column('secret', fold_case=False),  # its searches fold as on any column
            'ends',
            {'regexp': {'secret.keyword': {'value': '.*ä', 'case_insensitive': True}}},
        ),
    ],
)
def test_a_cased_letter_outside_ascii_on_a_column_the_library_does_not_fold(
    unfolded: Column, condition: str, clause: dict[str, Any]
):
    """SPEC-F9.15: the regexp is for the library's own fold. An exact match on a `fold_case=False` column is sent
    as before, and a search on it folds."""
    plain = SearchTable('docs', [IndexColumn('id', text='keyword'), unfolded], unique_key='id')
    client = Client()
    plain.fetch_sync(request('id', 'secret', **criterion('secret', condition, 'ä')), client)
    assert client.searches[-1]['query']['bool']['must'] == [clause]


# -- SearchBuilder ---


@pytest.mark.parametrize(
    ('column', 'condition', 'values', 'clause'),
    [
        ('id', '=', ['A1'], {'term': {'id': {'value': 'A1', 'case_insensitive': True}}}),  # SPEC-F9.2
        ('title', '!=', ['T'], {'bool': {'must_not': [{'term': {'title.keyword': {'value': 'T', 'case_insensitive': True}}}]}}),
    ],
)  # fmt: skip
def test_searchbuilder_criteria(column: str, condition: str, values: list[str], clause: dict[str, Any]):
    """SPEC-D13.1: an exact match on a text+keyword column is on `<field>.keyword`, on a keyword column on its field."""
    client = Client()
    table.fetch_sync(request(*NAMES, **criterion(column, condition, *values)), client)
    assert query(client) == [clause]


def test_an_undeclared_field_is_refused_before_anything_is_sent():
    """SPEC-D6.2: a criterion on an undeclared name is refused, and nothing reaches the cluster."""
    client = Client()
    refused(table.fetch_sync(request(*NAMES, **criterion('secret', '=', 'x')), client))
    refused(table.fetch_sync(request(*NAMES, **criterion('title.keyword', '=', 'x')), client))
    assert client.searches == []


# -- the bounds of PRD-F38 ---


def answered_or_refused(params: DTParams, *, answered: bool) -> None:
    """A request within the bounds is sent; one beyond them is refused as `invalid_filter` before anything is."""
    client = Client()
    response = table.fetch_sync(params, client)
    if answered:
        assert response.error is None
        assert client.searches
    else:
        refused(response)
        assert client.searches == []


@pytest.mark.parametrize(
    ('tree', 'answered'),
    [
        (nested(8, 'title'), True),
        (nested(9, 'title'), False),
        (flat(64, 'title'), True),
        (flat(65, 'title'), False),
        # The 65 are counted over the whole tree, and 9 groups side by side are not 9 deep
        ({'logic': 'AND', 'criteria': [flat(32, 'title'), flat(33, 'title')]}, False),
        ({'logic': 'AND', 'criteria': [flat(1, 'title') for _ in range(9)]}, True),
    ],
    ids=['depth-8', 'depth-9', 'criteria-64', 'criteria-65', 'criteria-65-in-two-groups', 'nine-groups-side-by-side'],
)
def test_a_search_builder_tree_is_answered_up_to_8_groups_deep_and_64_criteria(tree: dict[str, Any], *, answered: bool):
    """SPEC-F38.1, SPEC-F38.2: a tree past a bound is refused, and nothing is sent."""
    answered_or_refused(request(*NAMES, searchBuilder=tree), answered=answered)


@pytest.mark.parametrize('form', ['multi_values', 'regex'])
@pytest.mark.parametrize(('count', 'answered'), [(256, True), (257, False)])
def test_a_list_of_exact_values_is_answered_up_to_256_values(form: str, count: int, *, answered: bool):
    """SPEC-F38.3: a `multi_values` list and a categorical regex are each bounded at 256 values."""
    values = exact_values(count, 'Ann')
    search = {'multi_values': values} if form == 'multi_values' else {'value': f'^({"|".join(values)})$', 'regex': True}
    answered_or_refused(request(*NAMES, column_search={'title': search}), answered=answered)


@pytest.mark.parametrize(('last', 'answered'), [(0, True), (1, False)], ids=['512', '513'])
def test_the_lists_of_one_request_together_hold_at_most_512_values(last: int, *, answered: bool):
    """SPEC-F38.5: two lists of 256 are answered; one more value in a third list is not."""
    lists = {'title': exact_values(256, 'Ann'), 'author': exact_values(256, 'Ann'), 'id': ['a1'] if last else []}
    searches = {name: {'multi_values': values} for name, values in lists.items() if values}
    answered_or_refused(request(*NAMES, column_search=searches), answered=answered)


@pytest.mark.parametrize(
    ('searched', 'unsearched', 'answered'),
    [(64, 0, True), (65, 0, False), (64, 50, True)],
    ids=['64', '65', '64-among-columns-with-no-search'],
)
def test_a_request_searches_at_most_64_columns(searched: int, unsearched: int, *, answered: bool):
    """SPEC-F38.6: the count is of column searches that hold a value, so the column `title` named 65 times is 65,
    and a column without a search, or with one of spaces only (PRD-F6), is none."""
    names = ('title',) * searched + ('id', 'author') * unsearched
    searches = {'title': {'value': 'Ann'}, 'author': {'value': '  '}}
    answered_or_refused(request(*names, column_search=searches), answered=answered)


def test_the_global_search_covers_a_column_once_however_often_the_request_names_it():
    """SPEC-F38.7: the column `title` named 1,000 times asks the cluster the same as when it is named once."""
    once, many = Client(), Client()
    table.fetch_sync(request('title', search={'value': 'ann'}), once)
    table.fetch_sync(request(*('title',) * 1000, search={'value': 'ann'}), many)
    same = many.searches == once.searches  # not asserted inline: a failure would print a thousand clauses
    assert same


def test_the_global_search_covers_a_column_named_twice_if_either_entry_is_searchable():
    """SPEC-F38.8: `id` is marked not searchable, so `title` named twice is searched as when it is named once if
    either of its entries is searchable, in either order; with both marked not searchable no column is left (PRD-F13)
    and nothing is sent. Catches the first or the last entry of the name deciding alone."""

    def named_twice(*searchable: bool) -> DTParams:
        columns = [
            {'data': name, 'name': '', 'searchable': flag, 'orderable': True, 'search': {'value': '', 'regex': False}}
            for name, flag in (('id', False), *(('title', flag) for flag in searchable))
        ]
        return parse_request({'draw': 1, 'start': 0, 'length': 10, 'columns': columns, 'search': {'value': 'ann'}})

    once = Client()
    table.fetch_sync(request('id', 'title', flags={'id': {'searchable': False}}, search={'value': 'ann'}), once)
    assert 'title' in json.dumps(query(once))
    for searchable in [(True, False), (False, True)]:
        twice = Client()
        assert table.fetch_sync(named_twice(*searchable), twice).error is None
        assert twice.searches == once.searches
    neither = Client()
    refused(table.fetch_sync(named_twice(False, False), neither))
    assert neither.searches == neither.counts == []


# -- sorting ---


def test_sorting_uses_the_whole_string_and_puts_a_missing_value_lowest():
    """SPEC-O7.1, SPEC-O2.1, SPEC-D13.1: a text+keyword column sorts on `<field>.keyword` and a keyword one on its
    field; left to itself OpenSearch puts a document without the field last in either direction."""
    client = Client()
    order = [{'column': 1, 'dir': 'desc'}, {'column': 3, 'dir': 'asc'}]
    table.fetch_sync(request(*NAMES, order=order), client)
    assert client.searches[0]['sort'] == [
        {'title.keyword': {'order': 'desc', 'missing': '_last', 'unmapped_type': 'keyword'}},
        {'pages': {'order': 'asc', 'missing': '_first', 'numeric_type': 'long', 'unmapped_type': 'integer'}},
        {'id': {'order': 'desc', 'missing': '_last'}},  # PRD-O3: the key follows the first entry; it names no type
    ]


@pytest.mark.parametrize(
    ('column', 'unmapped'),
    [
        (IndexColumn('v', text='keyword'), 'keyword'),
        (Column('v', type='date'), 'date'),
        (Column('v', type='boolean'), 'boolean'),
        (IndexColumn('v', type='number', number='half_float'), 'half_float'),
        (IndexColumn('v', type='number', number='unsigned_long'), 'unsigned_long'),
        (IndexColumn('v', type='number', number='scaled_float'), 'double'),
        (Column('v', type='number', searchable=False), None),
    ],
    ids=['keyword', 'date', 'boolean', 'half_float', 'unsigned_long', 'scaled_float', 'no-kind'],
)
def test_a_sort_names_the_type_an_index_without_the_field_assumes(column: Column, unmapped: str | None):
    """SPEC-O2.6: the field type of the column, so that an index that does not map the field sorts its documents as
    having no value (SPEC-O2.5). A `scaled_float` needs a scaling factor, so it names `double`, as it sorts; a number
    without a declared kind names none. The key names none: an index without it fails the search (SPEC-O2.7)."""
    client = Client()
    keyed = SearchTable('docs', [IndexColumn('id', text='keyword'), column], unique_key='id')
    keyed.fetch_sync(request('id', 'v', order=[{'column': 1, 'dir': 'asc'}]), client)
    # A date is compared in milliseconds: a `date_nanos` field hangs OpenSearch otherwise (tests/test_opensearch_live.py)
    compared = {'numeric_type': 'date'} if unmapped == 'date' else {}
    expected = {'order': 'asc', 'missing': '_first'} | ({'unmapped_type': unmapped} if unmapped else {}) | compared
    assert client.searches[0]['sort'] == [{'v': expected}, {'id': {'order': 'asc', 'missing': '_first'}}]


def test_an_order_on_analysed_text_is_refused_or_skipped_as_the_request_marks_it():
    """SPEC-O5.1: `body` has no whole string to sort by, and OpenSearch fails a search that sorts by analysed text."""
    client = Client()
    order = [{'column': 2, 'dir': 'asc'}, {'column': 3, 'dir': 'asc'}]
    refused(table.fetch_sync(request(*NAMES, order=order), client))
    assert client.searches == []
    table.fetch_sync(request(*NAMES, flags={'body': {'orderable': False}}, order=order), client)
    assert client.searches[0]['sort'] == [
        {'pages': {'order': 'asc', 'missing': '_first', 'numeric_type': 'long', 'unmapped_type': 'integer'}},
        {'id': {'order': 'asc', 'missing': '_first'}},
    ]


def test_analysed_text_declared_orderable_is_a_schema_error():
    """SPEC-O5.2. Declared unorderable, which it is anyway, it is no mistake."""
    with pytest.raises(SchemaError, match='body'):
        SearchTable(
            'docs',
            [IndexColumn('id', text='keyword'), IndexColumn('body', text='text', orderable=True)],
            unique_key='id',
        )
    SearchTable(
        'docs', [IndexColumn('id', text='keyword'), IndexColumn('body', text='text', orderable=False)], unique_key='id'
    )


def test_an_order_on_a_column_declared_unorderable_is_refused():
    """SPEC-O1.2, SPEC-D5.1: the declaration decides on this backend too, for a column the index could sort by."""
    fixed = SearchTable('docs', [IndexColumn('id', text='keyword', orderable=False)], unique_key='id')
    client = Client()
    refused(fixed.fetch_sync(request('id', order=[{'column': 0, 'dir': 'asc'}]), client))
    assert client.searches == []


# -- the declared unique key, the tie-breaker (PRD-D11, PRD-O3, PRD-O4) ---


def keyed(key: str | tuple[str, ...], columns: list[Column] | None = None) -> SearchTable:
    return SearchTable('docs', columns or COLUMNS, unique_key=key)


ID_ASC = {'id': {'order': 'asc', 'missing': '_first'}}
ID_DESC = {'id': {'order': 'desc', 'missing': '_last'}}
TITLE_DESC = {'title.keyword': {'order': 'desc', 'missing': '_last', 'unmapped_type': 'keyword'}}
PAGES_ASC = {'pages': {'order': 'asc', 'missing': '_first', 'numeric_type': 'long', 'unmapped_type': 'integer'}}
#: As keys, the two name no type for an index without the field (SPEC-O2.6)
TITLE_KEY_DESC = {'title.keyword': {'order': 'desc', 'missing': '_last'}}
PAGES_KEY_ASC = {'pages': {'order': 'asc', 'missing': '_first'}}


def test_a_request_without_an_order_is_sent_in_the_keys_ascending_order():
    """SPEC-O4.1, SPEC-O3.4: without a sort OpenSearch returns ties in no stable order."""
    client = Client()
    keyed('id').fetch_sync(request(*NAMES), client)
    assert client.searches[0]['sort'] == [ID_ASC]


@pytest.mark.parametrize(
    ('order', 'flags', 'expected'),
    [
        # the key follows the first entry, not the last
        ([{'column': 1, 'dir': 'desc'}, {'column': 3, 'dir': 'asc'}], {}, [TITLE_DESC, PAGES_ASC, ID_DESC]),
        # a skipped entry does not decide the direction: `body` is unorderable, so `title` is the first applied one
        (
            [{'column': 2, 'dir': 'asc'}, {'column': 1, 'dir': 'desc'}],
            {'body': {'orderable': False}},
            [TITLE_DESC, ID_DESC],
        ),
    ],
)
def test_the_key_comes_last_in_the_direction_of_the_first_applied_entry(
    order: list[dict[str, Any]], flags: dict[str, Any], expected: list[dict[str, Any]]
):
    """SPEC-O3.4, SPEC-O3.3: the exact reverse of the ascending order holds only if the key follows."""
    client = Client()
    keyed('id').fetch_sync(request(*NAMES, flags=flags, order=order), client)
    assert client.searches[0]['sort'] == expected


def test_a_key_of_several_columns_follows_the_order_one_after_the_other():
    """SPEC-D11.4: an index over an association has no single unique field. `title` is the user's own order here,
    so it is named once."""
    client = Client()
    keyed(('title', 'id')).fetch_sync(request(*NAMES, order=[{'column': 1, 'dir': 'desc'}]), client)
    assert client.searches[0]['sort'] == [TITLE_KEY_DESC, ID_DESC]
    keyed(('author', 'id')).fetch_sync(request(*NAMES, order=[{'column': 3, 'dir': 'desc'}]), client)
    assert client.searches[1]['sort'][1:] == [{'meta.author.keyword': {'order': 'desc', 'missing': '_last'}}, ID_DESC]


def test_an_integer_kind_read_at_run_time_sorts_as_a_long_like_one_written_in_the_code():
    """PRD-O2: an app that builds its columns from a file or a catalogue names the kind in a string of its own. Catches
    such a column sorted as an `integer`, where the engine takes a missing value for the lowest number."""
    kind = cast('NumberKind', ''.join(('inte', 'ger')))
    columns = [IndexColumn('id', text='keyword'), IndexColumn('pages', type='number', number=kind)]
    read = SearchTable('docs', columns, unique_key='id')
    client = Client()
    read.fetch_sync(request('id', 'pages', order=[{'column': 1, 'dir': 'asc'}]), client)
    assert client.searches[0]['sort'] == [PAGES_ASC, ID_ASC]


def test_a_key_declared_unorderable_still_breaks_ties_but_cannot_be_ordered_by():
    """SPEC-D11.1: `orderable=False` keeps the key out of the client's controls, not out of the tie-breaker."""
    hidden = keyed(
        'id',
        [IndexColumn('id', text='keyword', orderable=False), IndexColumn('pages', type='number', number='integer')],
    )
    client = Client()
    hidden.fetch_sync(request('id', 'pages', order=[{'column': 1, 'dir': 'asc'}]), client)
    assert client.searches[0]['sort'] == [PAGES_ASC, ID_ASC]
    assert client.searches[0]['_source'] == ['id', 'pages']  # a declared column, so its value is in every row
    refused(hidden.fetch_sync(request('id', 'pages', order=[{'column': 0, 'dir': 'asc'}]), client))
    assert len(client.searches) == 1


def test_an_index_table_without_a_unique_key_is_a_schema_error():
    """SPEC-D11.1: no index has a primary key, so without one the tie-breaker would be whatever OpenSearch does."""
    with pytest.raises(SchemaError) as raised:
        SearchTable('docs', COLUMNS)
    assert 'unique_key=' in str(raised.value)


@pytest.mark.parametrize(
    ('key', 'text'),
    [
        ('nope', 'nope'),  # not a declared column
        (('id', 'nope'), 'nope'),
        ('body', 'body'),  # analysed text only: there is no whole string to sort by
        ((), 'at least one'),
        ('_id', '_id'),  # SPEC-D11.5: `_id` is no reserved key name, and no other name is read as a field
    ],
)
def test_a_unique_key_that_cannot_break_ties_is_a_schema_error(key: str | tuple[str, ...], text: str):
    """SPEC-D11.1: the key must name a declared column the index can sort by."""
    with pytest.raises(SchemaError, match=text) as raised:
        keyed(key)
    assert 'unique_key' in str(raised.value)


# -- the last pages, by a reversed sort (PRD-C10, PRD-C13, issue #74) ---


def doc(number: int) -> dict[str, Any]:
    return {'_id': str(number), '_source': {'id': str(number)}}


class Docs(Counting):
    """An index of `count` documents numbered 1 to `count`, which answers a search by the direction of the `id` key,
    `from` and `size` as the cluster does: the arithmetic of a page can be tried against what it should show."""

    def __init__(self, count: int):
        super().__init__(total=count, filtered=count)
        self.docs = list(range(1, count + 1))

    def search(self, *, index: str, body: Mapping[str, Any]) -> Mapping[str, Any]:
        self.searches.append(body)
        key = next(entry['id'] for entry in body['sort'] if 'id' in entry)  # a table of the default order: the key
        ordered = self.docs if key['order'] == 'asc' else self.docs[::-1]
        page = ordered[body['from'] : body['from'] + body['size']]
        hits = {'total': {'value': len(self.docs), 'relation': 'eq'}, 'hits': [doc(number) for number in page]}
        return {'timed_out': False, '_shards': SHARDS, 'hits': hits}


class AsyncDocs(Docs):
    async def search(self, *, index: str, body: Mapping[str, Any]) -> Mapping[str, Any]:  # type: ignore[override]
        return Docs.search(self, index=index, body=body)

    async def count(self, *, index: str, body: Mapping[str, Any]) -> Mapping[str, Any]:  # type: ignore[override]
        return Counting.count(self, index=index, body=body)


def row_ids(response: DTResponse) -> list[str]:
    return [row['id'] for row in response.data]


@pytest.mark.parametrize(
    ('start', 'length', 'from_', 'size'),
    [
        (7, 3, 0, 3),  # the first reversed page: start = rows - window
        (7, 2, 1, 2),  # a shorter page: from is not clamped
        (8, 3, 0, 2),  # a page cut short by the end
        (9, 3, 0, 1),  # the last row
        (9, 1, 0, 1),
    ],
)
def test_a_reversed_page_asks_for_the_rows_from_the_end_and_is_shown_in_ascending_order(
    start: int, length: int, from_: int, size: int
):
    """SPEC-C10.5: `from` is `max(0, F - start - length)` and `size` is `min(length, F - start)`, so that from + size
    is F - start, within the window; the key is the only entry of the default order, flipped, and the counts that
    decided the page are the answer's."""
    client = Docs(10)
    response = bounded(3).fetch_sync(request(*NAMES, start=start, length=length), client)
    assert (response.errorCode, response.recordsTotal, response.recordsFiltered) == (None, 10, 10)
    assert len(client.searches) == 1
    assert (client.searches[0]['from'], client.searches[0]['size']) == (from_, size)
    assert client.searches[0]['sort'] == [{'id': {'order': 'desc', 'missing': '_last', 'mode': 'min'}}]
    assert row_ids(response) == [str(number) for number in range(start + 1, start + size + 1)]
    assert client.counts == [EVERYTHING]  # the one count, the total being the filtered count (PRD-C8)


def test_the_last_ordinary_page_is_searched_without_a_count():
    """SPEC-C10.1, SPEC-C11.1: start + length = W is ordinary, and the reverse is used only beyond it."""
    client = Docs(10)
    response = bounded(3).fetch_sync(request(*NAMES, start=1, length=2), client)
    assert row_ids(response) == ['2', '3']
    assert (client.searches[0]['from'], client.searches[0]['size']) == (1, 2)
    assert client.counts == []


def test_a_reversed_page_flips_every_entry_of_the_order_with_the_mode_each_one_has():
    """SPEC-C10.6: title desc, pages asc and the key (which follows the first entry, so desc) become title asc, pages
    desc and the key asc. A missing value stays the lowest, and each entry keeps the `mode` of its original direction
    (the minimum for `asc`, the maximum for `desc`): a field of several values sorts by another one in each
    direction, so a flip without it would not reverse the order it flips."""
    client = Docs(10)
    order = [{'column': 1, 'dir': 'desc'}, {'column': 3, 'dir': 'asc'}]
    bounded(3).fetch_sync(request(*NAMES, start=7, length=3, order=order), client)
    assert len(client.searches) == 1
    assert client.searches[0]['sort'] == [
        {'title.keyword': {'order': 'asc', 'missing': '_first', 'mode': 'max', 'unmapped_type': 'keyword'}},
        {
            'pages': {
                'order': 'desc',
                'missing': '_last',
                'mode': 'min',
                'numeric_type': 'long',
                'unmapped_type': 'integer',
            }
        },
        {'id': {'order': 'asc', 'missing': '_first', 'mode': 'max'}},
    ]


BY_V = [{'column': 1, 'dir': 'desc'}]


@pytest.mark.parametrize(
    ('column', 'key', 'order', 'tracked'),
    [
        (IndexColumn('v', type='number', number='scaled_float'), 'id', BY_V, True),
        (IndexColumn('v', type='number', number='scaled_float', scaling_factor=100), 'id', BY_V, True),
        (IndexColumn('v', type='number', searchable=False), 'id', BY_V, True),
        (Column('v', type='number', searchable=False), 'id', BY_V, True),
        (IndexColumn('v', type='number', number='scaled_float'), 'v', [], True),
        (IndexColumn('v', type='number', number='scaled_float'), 'id', [], False),
        # a type read from a file, which is another text object than the library's own
        (IndexColumn('v', type=json.loads('"number"'), number='scaled_float'), 'id', BY_V, True),
        *(
            (IndexColumn('v', type='number', number=kind), 'id', BY_V, False)
            for kind in get_args(NumberKind.__value__)
            if kind != 'scaled_float'
        ),
        (Column('v', type='date'), 'id', BY_V, False),
        (Column('v', type='boolean'), 'id', BY_V, False),
        (IndexColumn('v', text='keyword'), 'id', BY_V, False),
    ],
    ids=[
        'scaled_float',
        'with-its-factor',
        'no-kind',
        'plain-column',
        'the-key-without-an-order',
        'not-ordered-by',
        'a-type-from-a-file',
        *(kind for kind in get_args(NumberKind.__value__) if kind != 'scaled_float'),
        'date',
        'boolean',
        'string',
    ],
)
def test_a_page_sorted_by_what_may_be_a_scaled_float_tracks_scores_and_no_other_does(
    column: Column, key: str, order: list[dict[str, Any]], tracked: bool
):
    """PRD-O3, PRD-O4, PRD-C10: OpenSearch sorts a `scaled_float` wrongly unless the search tracks scores
    (tests/test_opensearch_live.py), so a page ordered by one, or by a number column of no declared kind, whose field
    may be one, asks for them: the ordinary page, and the one read from the end. Catches the setting missing from
    either, and sent where it buys nothing, as for a table that only holds such a column."""
    client = Counting(total=10, filtered=10)
    windowed = SearchTable('docs', [IndexColumn('id', text='keyword'), column], unique_key=key, max_result_window=3)
    for start in (0, 7):  # 7 is past the window: read by the reversed sort
        assert windowed.fetch_sync(request('id', 'v', start=start, length=3, order=order), client).error is None
    assert ['mode' in str(body['sort']) for body in client.searches] == [False, True]
    asked = {'track_scores': True} if tracked else {}
    sent = [{name: body[name] for name in body if name == 'track_scores'} for body in client.searches]
    assert sent == [asked, asked]


def test_a_reversed_page_answers_the_counts_that_decided_it_though_the_index_has_changed():
    """SPEC-C13.1: the count says 10, the reversed search finds 11 (an index that grew in between): the rows are what
    it found, in ascending order, with no error, no point in time (the client has no `create_pit`), and the answer
    carries the counts that decided the page."""
    client = Counting(total=10, filtered=10, hits=[doc(11), doc(10)])
    response = bounded(3).fetch_sync(request(*NAMES, start=8, length=3), client)
    assert (response.errorCode, row_ids(response)) == (None, ['10', '11'])
    assert (response.recordsTotal, response.recordsFiltered) == (10, 10)


async def test_the_async_fetch_serves_a_reversed_page_too():
    """SPEC-C10.2, SPEC-C13.1 through `fetch`, which builds its page apart from `fetch_sync`: the rows come in
    ascending order, and the answer carries the counts that decided the page (the search itself says 7)."""
    client = AsyncCounting(total=10, filtered=10, hits=[doc(10), doc(9)])
    response = await bounded(3).fetch(request(*NAMES, start=8, length=3), client)
    assert row_ids(response) == ['9', '10']
    assert (response.recordsTotal, response.recordsFiltered) == (10, 10)
    assert (client.searches[0]['from'], client.searches[0]['size']) == (0, 2)


def test_a_reversed_page_of_a_filtered_set_is_reached_and_sized_by_the_filtered_count():
    """SPEC-C10.5 with a search: the reverse sort starts from the end of the 7 rows that match, not of the 40 in the
    table. Sized by the total, `from + size` would be 40 - 5 = 35, past the window of 3, and the page refused."""
    client = Counting(total=40, filtered=7)
    response = bounded(3).fetch_sync(request(*NAMES, start=5, length=3, search={'value': 'x'}), client)
    assert (response.errorCode, response.recordsTotal, response.recordsFiltered) == (None, 40, 7)
    assert (client.searches[0]['from'], client.searches[0]['size']) == (0, 2)


async def test_the_async_fetch_sizes_a_reversed_page_of_a_filtered_set_by_the_filtered_count_too():
    """SPEC-C10.5 with a search through `fetch`, which picks the count that sizes the page in a copy of its own."""
    client = AsyncCounting(total=40, filtered=7)
    response = await bounded(3).fetch(request(*NAMES, start=5, length=3, search={'value': 'x'}), client)
    assert (response.errorCode, response.recordsTotal, response.recordsFiltered) == (None, 40, 7)
    assert (client.searches[0]['from'], client.searches[0]['size']) == (0, 2)


def every_row(max_length: int = 1000, **body: Any) -> DTParams:
    """A request for all rows (`length` -1), read under ``max_length``."""
    columns = [{'data': name, 'searchable': True, 'orderable': True} for name in NAMES]
    return parse_request({'draw': 1, 'start': 0, 'length': -1, 'columns': columns, **body}, max_length=max_length)


@pytest.mark.parametrize(
    ('window', 'max_length', 'start', 'from_', 'size'),
    [(10, 1000, 0, 0, 5), (10, 5, 0, 0, 5), (10, 3, 2, 2, 3), (5, 1000, 0, 0, 5)],
    ids=['fits', 'exactly-the-maximum', 'from-start', 'exactly-the-window'],
)
def test_all_rows_are_one_search_sized_by_the_count_that_ran_before_it(
    window: int, max_length: int, start: int, from_: int, size: int
):
    """SPEC-C11.2: the filtered count runs first and sizes the search (`size` -1 is no body a cluster
    takes); the rows are every one from `start`, and the counts are the count's. As many rows as the result window holds
    are still searched in the order asked, not reversed."""
    client = Docs(5)
    response = bounded(window).fetch_sync(every_row(max_length, start=start), client)
    assert (response.errorCode, response.recordsTotal, response.recordsFiltered) == (None, 5, 5)
    assert row_ids(response) == [str(number) for number in range(start + 1, 6)]
    assert [(body['from'], body['size']) for body in client.searches] == [(from_, size)]
    assert client.searches[0]['sort'] == [ID_ASC]
    assert client.counts == [EVERYTHING]


@pytest.mark.parametrize('start', [5, 9], ids=['at-the-end', 'past-the-end'])
def test_all_rows_from_past_the_end_are_an_empty_page_and_no_search(start: int):
    """SPEC-C12.8 with PRD-C3: a size of 0 needs no search. The page names its `data`, as every other page does, so a
    route that leaves out unset fields (`response_model_exclude_unset`) still sends DataTables the rows it reads."""
    client = Docs(5)
    response = bounded(10).fetch_sync(every_row(start=start), client)
    assert response.model_dump(exclude_unset=True)['data'] == []
    assert (response.errorCode, response.recordsTotal, response.recordsFiltered, response.data) == (None, 5, 5, [])
    assert client.searches == []


def test_all_rows_over_the_maximum_are_refused_after_the_count_and_no_search():
    """SPEC-C12.7, SPEC-C11.2, SPEC-E7.2: one row over the maximum the request was read with is refused, with the real
    counts and the maximum in the text; only the count ran."""
    client = Docs(5)
    response = bounded(10).fetch_sync(every_row(4), client)
    assert refused(response, 'page_out_of_range') == (
        'This table shows all its rows only when at most 4 match. Narrow the search so fewer rows match.'
    )
    assert (response.recordsTotal, response.recordsFiltered, response.data) == (5, 5, [])
    assert (client.searches, client.counts) == ([], [EVERYTHING])


def test_all_rows_of_a_filtered_set_are_held_to_the_maximum_by_the_filtered_count():
    """SPEC-C12.7 with a search: 7 of 40 rows match, so a maximum of 7 answers them and one of 6 refuses them; held
    to the total, both would be refused."""
    client = Counting(total=40, filtered=7)
    assert bounded(10).fetch_sync(every_row(7, search={'value': 'x'}), client).errorCode is None
    response = bounded(10).fetch_sync(every_row(6, search={'value': 'x'}), client)
    assert (response.errorCode, response.recordsTotal, response.recordsFiltered) == ('page_out_of_range', 40, 7)


@pytest.mark.parametrize(('filtered', 'size'), [(1000, 1000), (1001, None)])
def test_a_dtparams_validated_without_parse_request_answers_all_rows_up_to_the_default_maximum(
    filtered: int, size: int | None
):
    """SPEC-P13.8: the maximum `fetch` holds -1 to is the one the request was read with, 1000 for one that
    `parse_request` did not read."""
    params = DTParams.model_validate({'length': -1, 'columns': [{'data': name} for name in NAMES]})
    client = Counting(total=filtered, filtered=filtered)
    response = table.fetch_sync(params, client)
    assert [body['size'] for body in client.searches] == ([size] if size else [])
    if size is None:  # the maximum in the text as the user reads it, with its thousands separator
        assert 'at most 1,000 match' in refused(response, 'page_out_of_range')
    else:
        assert response.errorCode is None


@pytest.mark.parametrize(
    ('start', 'expected'),
    [(8, ['9', '10']), (7, ['8', '9', '10']), (0, 'page_out_of_range')],
    ids=['reversed-near-the-end', 'reversed-exactly-the-window', 'refused-over-the-window'],
)
def test_all_rows_beyond_the_result_window_follow_the_reversed_page_or_its_refusal(start: int, expected: Any):
    """SPEC-C12.8: all rows past the window are read by the reversed sort when they end within it of the last row
    (PRD-C10). Otherwise they are refused as all rows, held to the window where it is below the maximum (1000 here):
    the window's text, which sends the user to an earlier page, means nothing with paging off."""
    client = Docs(10)
    response = bounded(3).fetch_sync(every_row(start=start), client)
    if expected == 'page_out_of_range':
        assert refused(response, expected) == (
            'This table shows all its rows only when at most 3 match. Narrow the search so fewer rows match.'
        )
        assert (response.recordsTotal, response.recordsFiltered, client.searches) == (10, 10, [])
    else:
        assert row_ids(response) == expected
        assert [(body['from'], body['size']) for body in client.searches] == [(0, len(expected))]
        assert client.searches[0]['sort'] == [{'id': {'order': 'desc', 'missing': '_last', 'mode': 'min'}}]


async def test_the_async_fetch_answers_all_rows_and_refuses_them_like_the_sync_one():
    """SPEC-C11.2, SPEC-C12.7, SPEC-C12.8 through `fetch`, which runs its calls by its own lines."""
    for params, window in [(every_row(5), 10), (every_row(4), 10), (every_row(start=8), 3), (every_row(start=5), 10)]:
        sync, concurrent = Docs(10 if window == 3 else 5), AsyncDocs(10 if window == 3 else 5)
        assert await bounded(window).fetch(params, concurrent) == bounded(window).fetch_sync(params, sync)
        assert (concurrent.searches, concurrent.counts) == (sync.searches, sync.counts)


def test_a_filter_mistake_comes_before_a_refusal_of_all_rows():
    """SPEC-E3.16: a mistake of the plan (step 2) is answered before anything is counted for all rows (step 5)."""
    client = Docs(5)
    refused(table.fetch_sync(every_row(1, **criterion('pages', '=', 'abc')), client), 'invalid_number')
    assert (client.searches, client.counts) == ([], [])


PARTIAL = {'total': 2, 'successful': 1, 'failed': 1}


def test_a_partial_answer_to_a_reversed_page_raises():
    """SPEC-E9.1: a page read from some of the shards only is no answer, the reversed one included."""
    client = Counting(total=10, filtered=10, hits=[doc(10)], _shards=PARTIAL)
    with pytest.raises(PartialResultError):
        bounded(3).fetch_sync(request(*NAMES, start=9, length=1), client)


async def test_a_partial_answer_to_an_async_reversed_page_raises():
    """SPEC-E9.1 through `fetch`."""
    client = AsyncCounting(total=10, filtered=10, hits=[doc(10)], _shards=PARTIAL)
    with pytest.raises(PartialResultError):
        await bounded(3).fetch(request(*NAMES, start=9, length=1), client)


# -- elasticsearch-py's answers: an object whose `body` is the answer (PRD-L1) ---


class Elastic:
    """Answers as elasticsearch-py does: each of `client`'s answers inside an `ObjectApiResponse`, no `Mapping`."""

    def __init__(self, client: Client):
        self.client = client

    def search(self, *, index: str, body: Mapping[str, Any]) -> ObjectApiResponse[Any]:
        return elastic_answer(self.client.search(index=index, body=body))

    def count(self, *, index: str, body: Mapping[str, Any]) -> ObjectApiResponse[Any]:
        return elastic_answer(self.client.count(index=index, body=body))


class AsyncElastic(Elastic):
    async def search(self, *, index: str, body: Mapping[str, Any]) -> ObjectApiResponse[Any]:  # type: ignore[override]
        return Elastic.search(self, index=index, body=body)

    async def count(self, *, index: str, body: Mapping[str, Any]) -> ObjectApiResponse[Any]:  # type: ignore[override]
        return Elastic.count(self, index=index, body=body)


@pytest.mark.parametrize('start', [0, 8], ids=['one-search', 'counts-first'])
async def test_an_answer_object_is_read_from_its_body_by_both_fetches(start: int):
    """SPEC-L1.1: elasticsearch-py answers with an `ObjectApiResponse`, which is no `Mapping`; read as one, every
    request raises `PartialResultError`. The page within the window is one search; the one past it counts first and
    reads the reversed page (SPEC-C12.8). Both answer what the plain answers give."""
    params = request(*NAMES, start=start, length=2)
    expected = bounded(3).fetch_sync(params, Docs(10))
    assert row_ids(expected) == (['1', '2'] if start == 0 else ['9', '10'])  # rows, not two empty answers alike
    assert not isinstance(elastic_answer({}), Mapping)
    assert bounded(3).fetch_sync(params, Elastic(Docs(10))) == expected
    assert await bounded(3).fetch(params, AsyncElastic(Docs(10))) == expected


def test_partial_answer_reads_an_answer_object_from_its_body(caplog: pytest.LogCaptureFixture):
    """SPEC-L1.1, SPEC-E14.2: `partial_answer` judges an `ObjectApiResponse` by its `body`, the complete one and the
    partial one, and an object with no `body` to read stays unverifiable, and is logged as any unverifiable answer is:
    with the index and `answer` as what could not be read (PRD-E14). Catches the object taken for unverifiable, its body
    taken for complete without being read, and an ERROR that does not say which index answered it."""
    complete = {'timed_out': False, '_shards': SHARDS}
    assert partial_answer(elastic_answer(complete), index='docs') is False
    assert partial_answer(elastic_answer({**complete, '_shards': PARTIAL}), index='docs') is True
    caplog.clear()
    assert partial_answer(SimpleNamespace(body=None), index='docs') is True
    assert partial_answer(object(), index='docs') is True
    records = logged(caplog)
    assert [(record.levelname, record.msg) for record in records] == [('ERROR', 'opensearch_answer_unverifiable')] * 2
    assert [(vars(record)['index'], vars(record)['unreadable']) for record in records] == [('docs', ['answer'])] * 2


# -- the document id: shown, never searched, sorted or used as the key (PRD-D11, issue #96) ---
#
# OpenSearch deprecates sorting on `_id` (field data): its log says so on 3.10.0 and on 2.19.7, so it is no key. A
# column declared for it reads `hit['_id']`, which needs no field data.

DOC_COLUMNS = [Column('_id'), IndexColumn('pages', type='number', number='integer')]
ID_ADVICE = 'Copy the id into a `keyword` field of the documents and name that column as the key.'


def doc_hit(identifier: str, pages: int) -> dict[str, Any]:
    return {'_id': identifier, '_source': {'pages': pages}}  # a document's `_id` is not in its `_source`


@pytest.mark.parametrize(
    'columns',
    [
        [Column('_id'), IndexColumn('pages', type='number', number='integer')],
        [
            Column('docid', field='_id'),
            IndexColumn('pages', type='number', number='integer'),
        ],  # a column reads the id by its field
    ],
    ids=['by-name', 'by-field'],
)
def test_a_column_of_the_document_id_cannot_be_the_unique_key(columns: list[Column]):
    """SPEC-D11.5: a sort on it is the deprecated one, so the error says what to do instead."""
    with pytest.raises(SchemaError) as raised:
        keyed(columns[0].name, columns)
    assert str(raised.value) == f'The server deprecates sorting on `_id` (field data). {ID_ADVICE}'


def test_a_column_declared_for_the_document_id_reads_the_hits_id():
    """SPEC-D11.6: the value comes from `hit['_id']`, not from `_source`, where it would always be missing; `_source`
    asks for the other columns only."""
    client = Client(hits=[doc_hit('x7', 3)])
    response = keyed('pages', DOC_COLUMNS).fetch_sync(request('_id', 'pages'), client)
    assert response.data == [{'_id': 'x7', 'pages': 3}]
    assert client.searches[0]['_source'] == ['pages']
    assert client.searches[0]['sort'] == [PAGES_KEY_ASC]  # the key is the one declared; `_id` is not sorted on


def test_an_order_on_a_column_of_the_document_id_is_refused_or_skipped_as_the_request_marks_it():
    """SPEC-D11.6: held unorderable, so the plan refuses it as for any column that cannot be sorted by, and skips it
    where the request itself marks it unorderable (DataTables' default order on the first column)."""
    client = Client()
    order = [{'column': 0, 'dir': 'asc'}]
    refused(keyed('pages', DOC_COLUMNS).fetch_sync(request('_id', 'pages', order=order), client))
    assert client.searches == []
    keyed('pages', DOC_COLUMNS).fetch_sync(
        request('_id', 'pages', flags={'_id': {'orderable': False}}, order=order), client
    )
    assert client.searches[0]['sort'] == [PAGES_KEY_ASC]


def test_a_column_of_the_document_id_declared_orderable_is_a_schema_error():
    """SPEC-D11.6: as for analysed text, an explicit `orderable=True` is refused; `None` and `False` are not."""
    with pytest.raises(SchemaError) as raised:
        keyed('pages', [Column('_id', orderable=True), IndexColumn('pages', type='number', number='integer')])
    assert str(raised.value) == (
        'The column "_id" shows the document id and cannot be orderable: the server deprecates sorting on `_id` '
        '(field data). Order by a `keyword` field instead.'
    )
    keyed('pages', [Column('_id', orderable=False), IndexColumn('pages', type='number', number='integer')])


def test_the_document_id_is_not_searchable_and_the_global_search_skips_it():
    """SPEC-D11.6: a column search or a criterion on it is refused by the rule that refuses any column declared
    unsearchable (no new code), and the global search leaves it out; there is no text to match in an `_id`."""
    columns = [Column('_id'), IndexColumn('title')]
    client = Client()
    text = 'The column "_id" cannot be filtered. Remove the filter on it.'
    column_search = request('_id', 'title', column_search={'_id': {'value': 'x'}})
    assert refused(keyed('title', columns).fetch_sync(column_search, client)) == text
    assert (
        refused(keyed('title', columns).fetch_sync(request('_id', 'title', **criterion('_id', '=', 'x')), client))
        == text
    )
    assert client.searches == []
    keyed('title', columns).fetch_sync(request('_id', 'title', search={'value': 'abc'}), client)
    assert '_id' not in json.dumps(client.searches[0]['query'])


def test_a_column_that_reads_the_document_id_by_its_field_is_held_the_same_way():
    """SPEC-D11.6: it is the field that says the column is the id, not the name; so a column `docid` over `_id`
    shows the hit's id and is neither searched nor ordered by."""
    columns = [Column('docid', field='_id'), IndexColumn('title')]
    client = Client(hits=[{'_id': 'x7', '_source': {'title': 'T'}}])
    response = keyed('title', columns).fetch_sync(request('docid', 'title'), client)
    assert response.data == [{'docid': 'x7', 'title': 'T'}]
    filtered = request('docid', 'title', column_search={'docid': {'value': 'x'}})
    assert refused(keyed('title', columns).fetch_sync(filtered, client)).startswith('The column "docid" cannot be')
    ordered = request('docid', 'title', order=[{'column': 0, 'dir': 'asc'}])
    refused(keyed('title', columns).fetch_sync(ordered, client))
    assert len(client.searches) == 1


def test_a_field_whose_name_starts_with_a_capital_is_a_field_as_any_other():
    """PRD-D11, PRD-R1: only the field `_id` is the document id. A capital letter sorts before the underscore and a small
    one after it, so a table of capitals tells an order of names taken for that test: its columns are searched, listed,
    sorted, keyed and read from `_source`, and a kind that does not fit is told with the declaration that does."""
    columns: list[Column] = [
        IndexColumn('Key', text='keyword'),
        IndexColumn('Colour', text='keyword', options=True),
        IndexColumn('Shown', text='keyword', searchable=False),
    ]
    source = {'Key': 'a', 'Colour': 'red', 'Shown': 's'}
    buckets, empty = {'Colour': [bucket('red')]}, {'Colour': 0}
    client = PanesClient(buckets, empty, hits=[{'_id': 'x7', '_source': source}])
    response = keyed('Key', columns).fetch_sync(request('Key', 'Colour', 'Shown'), client)
    assert response.data == [source]
    assert client.searches[0]['_source'] == ['Key', 'Colour', 'Shown']
    assert column_control(response) == {'Colour': [list_entry('red')]}
    with pytest.raises(SchemaError, match=r'text=\'keyword\' but is not a string column'):
        keyed('Key', [*columns, IndexColumn('Made', type='date', text='keyword')])
    with pytest.raises(SchemaError, match=r'IndexColumn\("Pages", type="number", number="long"\)'):
        keyed('Key', [*columns, IndexColumn('Pages', number='long')])


def test_the_document_id_read_from_an_apps_settings_is_the_document_id():
    """PRD-D11, SPEC-D11.6: an app that builds its columns from a settings file names the id by a text of its own, equal
    to `_id` and not the same object. It is shown from the hit, kept out of `_source`, neither ordered by nor the key,
    and each declaration nothing reads is told as for `_id` written in code."""
    field = decoded('_id')
    columns = [Column('docid', field=field), IndexColumn('title')]
    client = Client(hits=[{'_id': 'x7', '_source': {'title': 'T'}}])
    response = keyed('title', columns).fetch_sync(request('docid', 'title'), client)
    assert response.data == [{'docid': 'x7', 'title': 'T'}]
    assert client.searches[0]['_source'] == ['title']
    ordered = request('docid', 'title', order=[{'column': 0, 'dir': 'asc'}])
    refused(keyed('title', columns).fetch_sync(ordered, client))
    with pytest.raises(SchemaError, match='deprecates sorting on `_id`'):
        keyed('docid', columns)
    told: dict[str, IndexColumn] = {
        'document id': IndexColumn('docid', field=field, options=True),
        'Drop text=': IndexColumn('docid', field=field, type='number', text='keyword'),
        'document id.*Drop number=': IndexColumn('docid', field=field, type='number', number='long'),
        'Drop number=': IndexColumn('docid', field=field, number='long'),
    }
    for message, column in told.items():
        with pytest.raises(SchemaError, match=message) as raised:
            keyed('title', [column, IndexColumn('title')])
        assert 'Declare it' not in str(raised.value)
        assert 'declare the column' not in str(raised.value)


def test_columns_read_from_an_apps_settings_send_and_answer_what_the_same_columns_written_in_code_do():
    """PRD-D1, PRD-D23: an app may keep its columns in a settings file, whose types and kinds are texts equal to the
    library's and not the same objects. The table built from them sends the same searches and gives the same answer: the
    global search, an order on each type, a filter on a scaled number, the option lists and a ranked list of either kind
    of key. Catches a declared type or kind compared by identity: a string column taken for no string, a boolean's list
    of 1 and 0, a number's order without its type."""
    settings: list[dict[str, Any]] = [
        {'name': 'id', 'type': 'string', 'text': 'keyword'},
        {'name': 'body', 'type': 'string', 'text': 'text'},
        {'name': 'colour', 'type': 'string', 'text': 'text+keyword', 'options': True},
        {'name': 'active', 'type': 'boolean', 'options': True},
        {'name': 'pages', 'type': 'number', 'number': 'long'},
        {'name': 'weight', 'type': 'number', 'number': 'scaled_float', 'scaling_factor': 100},
        {'name': 'made', 'type': 'date'},
    ]
    names = [column['name'] for column in settings]
    order = [{'column': index, 'dir': 'asc'} for index in range(2, len(names))]
    cases = [
        ('id', {'search': {'value': 'x'}, 'order': order, **PANE_OPTIONS}, {}),
        ('id', criterion('weight', '=', '2.5'), {}),
        ('id', {}, ranking(['a', 'b'])),
        ('pages', {}, ranking([1, 2])),
    ]
    for key, body, keywords in cases:
        written, read = PanesClient(), PanesClient()
        expected = keyed(key, [IndexColumn(**column) for column in settings]).fetch_sync(
            request(*names, **body), written, **keywords
        )
        answered = keyed(key, [IndexColumn(**column) for column in decoded(settings)]).fetch_sync(
            request(*names, **body), read, **keywords
        )
        assert expected.error is None, expected.error
        assert (answered, read.searches) == (expected, written.searches)
    with pytest.raises(SchemaError, match='declares no number kind'):
        keyed('id', [IndexColumn('id'), Column('n', type=decoded('number'))])


def test_an_index_column_takes_its_name_alone_by_position():
    """PRD-D1: every option is a keyword, as `Column`'s are, `text`, `number` and `scaling_factor` too. Catches one taken by
    position, which an app would then rely on and an option added later would move."""
    with pytest.raises(TypeError):
        cast('Any', IndexColumn)('id', 'keyword')


def test_a_request_restored_from_a_pickle_sends_what_the_request_itself_does():
    """PRD-F28: an app may parse a request in its web process and answer it in a worker, to which it goes by pickle: its
    texts are then equal to the library's and not the same objects. A SearchBuilder tree of both logics sends the same
    query. Catches a group's `AND` told by identity, whose rows then match any of its conditions."""
    tree = nested(4, 'title')
    params = request(*NAMES, searchBuilder=tree)
    sent, restored = Client(), Client()
    table.fetch_sync(params, sent)
    table.fetch_sync(pickle.loads(pickle.dumps(params)), restored)  # noqa: S301  # the test's own bytes
    assert query(sent) != []
    assert restored.searches == sent.searches


# -- a boolean column ---
#
# What OpenSearch makes of these bodies is measured in test_opensearch_live.py.

FLAG_NAMES = ('id', 'title', 'active')
flags = SearchTable(
    'docs',
    [IndexColumn('id', text='keyword'), IndexColumn('title'), Column('active', type='boolean')],
    unique_key='id',
)


def clauses(client: Client) -> list[dict[str, Any]]:
    """The clauses of the last search of a table without a base filter."""
    return client.searches[-1]['query']['bool']['must']


def test_a_column_search_on_a_boolean_column_is_a_terms_query_of_booleans():
    """SPEC-F44.3: the field itself, not a keyword subfield, and JSON booleans."""
    client, params = Client(), request(*FLAG_NAMES)
    params.columns[2].search.value = '^(true|0)$'
    params.columns[2].search.regex = True
    flags.fetch_sync(params, client)
    assert clauses(client) == [{'terms': {'active': [True, False]}}]


@pytest.mark.parametrize('kind', ['number', 'date', 'boolean'])
def test_a_search_value_hook_on_a_column_that_is_no_string_is_a_schema_error(kind: Any):
    """SPEC-D14.1: the hook transforms text the user types. The message names the declared column and the fix."""
    with pytest.raises(SchemaError) as raised:
        SearchTable(
            'docs', [IndexColumn('id', text='keyword'), Column('held', type=kind, search_value=str)], unique_key='id'
        )
    assert str(raised.value) == (
        f'The column "held" has a search_value hook but is a {kind} column. Only a string column takes one: remove '
        'the hook.'
    )


def test_two_columns_with_one_name_are_a_schema_error():
    """SPEC-D1.2: the name keys the request and each row, so the second column would silently replace the first."""
    with pytest.raises(SchemaError) as raised:
        SearchTable(
            'docs',
            [IndexColumn('id', text='keyword'), IndexColumn('title'), Column('title', field='name')],
            unique_key='id',
        )
    assert str(raised.value) == (
        'Two columns are declared with the name "title". Give each its own name: Column(name, field=...) reads one '
        'field under another name.'
    )


def test_a_table_without_columns_is_a_schema_error():
    """SPEC-D1.2: a table that has none answers every request with empty rows."""
    with pytest.raises(SchemaError) as raised:
        SearchTable('docs', [])
    assert str(raised.value) == 'No column is declared. Declare at least one Column.'


# -- a hooked column (PRD-D17, PRD-D18) ---


def stored(text: str) -> str:
    return f'enc:{text}'


def test_a_column_search_on_a_hooked_column_is_one_term_of_the_transformed_trimmed_text():
    """SPEC-D9.1, SPEC-D17.1, SPEC-D17.3: the keyword field of text+keyword (`.keyword`) is matched whole, with no
    grammar in the text: `!x` is no negation and the quotes are part of the value. One request gives the hook one
    text."""
    seen: list[str] = []

    def recorded(text: str) -> str:
        seen.append(text)
        return stored(text)

    hooked = SearchTable(
        'docs', [IndexColumn('id', text='keyword'), Column('secret', search_value=recorded)], unique_key='id'
    )
    client = Client()
    cases = ['Alpha', f' {chr(0xA0)}Alpha{chr(0x3000)}', '"Alpha"', '!x', 'a\nb']
    for text in cases:
        hooked.fetch_sync(request('id', 'secret', column_search={'secret': {'value': text}}), client)
    assert [search['query']['bool']['must'] for search in client.searches] == [
        [{'term': {'secret.keyword': stored(text.strip())}}] for text in cases
    ]
    assert seen == [text.strip() for text in cases]


def test_a_column_search_on_a_hooked_column_of_blank_text_sends_no_clause():
    """SPEC-F6.3 with PRD-D12's trimming: text of only White_Space beyond PRD-F7's five is blank too."""
    hooked = SearchTable(
        'docs', [IndexColumn('id', text='keyword'), Column('secret', search_value=stored)], unique_key='id'
    )
    client = Client()
    hooked.fetch_sync(request('id', 'secret', column_search={'secret': {'value': chr(0xA0)}}), client)
    assert client.searches[-1]['query'] == {'match_all': {}}


def recording_hook() -> tuple[list[str], Any]:
    seen: list[str] = []

    def recorded(text: str) -> str:
        seen.append(text)
        return stored(text)

    return seen, recorded


GLOBAL_CASES = ['Alpha', f' {chr(0xA0)}Alpha{chr(0x3000)}', '"Alpha"', '!Alpha', 'a\nb', 'red Alpha']


def test_the_global_search_on_a_hooked_column_is_one_term_of_the_transformed_trimmed_whole_text():
    """SPEC-D12.1, SPEC-D12.3, SPEC-D12.4, SPEC-D12.7: the whole text, trimmed, transformed once and matched whole on
    the keyword field, with no wildcard (a substring) and no phrase. It is the one clause when every searchable column
    is hooked, and `!Alpha` and `a` + LF + `b` are values like any other."""
    seen, recorded = recording_hook()
    hooked = SearchTable(
        'docs',
        [IndexColumn('id', text='keyword', searchable=False), Column('secret', search_value=recorded)],
        unique_key='id',
    )
    client = Client()
    for text in GLOBAL_CASES:
        hooked.fetch_sync(request('id', 'secret', search={'value': text}), client)
    assert [search['query']['bool']['must'] for search in client.searches] == [
        [{'term': {'secret.keyword': stored(text.strip())}}] for text in GLOBAL_CASES
    ]
    assert seen == [text.strip() for text in GLOBAL_CASES]


def test_the_global_search_adds_the_term_of_a_hooked_column_beside_the_words_of_the_others():
    """SPEC-D12.1, SPEC-D12.2: the words go to the other columns, each found in some column, and the hooked column
    adds the one term of the whole text, however many words it holds."""
    seen, recorded = recording_hook()
    hooked = SearchTable(
        'docs', [IndexColumn('id', text='keyword'), Column('secret', search_value=recorded)], unique_key='id'
    )
    client = Client()
    hooked.fetch_sync(request('id', 'secret', search={'value': 'red Alpha'}), client)
    (clause,) = client.searches[-1]['query']['bool']['must']
    words, term = clause['bool']['should']
    assert term == {'term': {'secret.keyword': stored('red Alpha')}}
    assert 'secret' not in json.dumps(words)  # the hooked column is no part of the words
    assert seen == ['red Alpha']


def test_searchbuilder_on_a_hooked_column_refuses_a_part_of_the_value_before_anything_is_sent():
    """SPEC-D18.2: a `wildcard` on a transformed value means nothing. `starts` stands for the six conditions, which
    one rule refuses in the plan (test_sql.py has each)."""
    hooked = SearchTable(
        'docs', [IndexColumn('id', text='keyword'), Column('secret', search_value=stored)], unique_key='id'
    )
    client = Client()
    response = hooked.fetch_sync(request('id', 'secret', **criterion('secret', 'starts', 'zzz')), client)
    assert refused(response) == (
        'The condition "starts" cannot be used on "secret", whose search value is transformed before it is '
        'compared. Choose =, !=, null or !null.'
    )
    assert client.searches == []


SEVENTEEN = ' '.join(f'q{number}' for number in range(17))  # distinct, so an echo of any word shows
HOOKED_NAMES = ('id', 'secret')
TWENTY_WORDS = ' '.join('abcdefghijklmnopqrst')


def hooked_table(*, other_columns: bool = False, hook: Any = stored) -> SearchTable:
    """`secret` hooked, beside a searchable `id` (a mixed table) or an `id` left out of every search."""
    return SearchTable(
        'docs',
        [IndexColumn('id', text='keyword', searchable=other_columns), Column('secret', search_value=hook)],
        unique_key='id',
    )


@pytest.mark.parametrize(
    ('mixed', 'body', 'code'),
    [
        (True, {'search': {'value': SEVENTEEN}}, 'too_many_words'),  # SPEC-D12.6: the cap holds beside another column
        (False, {'search': {'value': 'a' * 256}}, 'value_too_long'),  # SPEC-D12.5
        (False, {'search': {'value': ' ' * 125 + 'Alpha' + ' ' * 126}}, 'value_too_long'),  # SPEC-D12.8: the raw text
        (False, {'column_search': {'secret': {'value': 'a' * 256}}}, 'value_too_long'),  # SPEC-D17.2
    ],
)
def test_search_text_over_the_bounds_on_a_hooked_column_is_refused_before_anything_is_sent(
    mixed: bool, body: dict[str, Any], code: str
):
    """SPEC-D12.5, SPEC-D12.6, SPEC-D12.8, SPEC-D17.2: the word cap is lifted only where every searchable column is
    hooked, and the length is measured on the text as sent, spaces and all (5 characters once trimmed)."""
    client = Client()
    message = refused(hooked_table(other_columns=mixed).fetch_sync(request(*HOOKED_NAMES, **body), client), code)
    assert client.searches == []
    assert not any(sent in message for sent in ('aaa', 'Alpha', 'q0'))


@pytest.mark.parametrize('where', ['search', 'column_search'])
def test_twenty_words_on_a_hooked_column_are_one_value_and_are_answered(where: str):
    """SPEC-D12.5, SPEC-D17.2: no word cap, the whole text is the one term the hook makes of it."""
    body: dict[str, Any] = (
        {'search': {'value': TWENTY_WORDS}}
        if where == 'search'
        else {'column_search': {'secret': {'value': TWENTY_WORDS}}}
    )
    client = Client()
    assert hooked_table().fetch_sync(request(*HOOKED_NAMES, **body), client).error is None
    assert clauses(client) == [{'term': {'secret.keyword': stored(TWENTY_WORDS)}}]


@pytest.mark.parametrize('text', ['""', '!x', '!"', '"', '!', '   '])
def test_text_with_no_word_adds_nothing_to_a_hooked_column_and_the_hook_is_not_called(text: str):
    """SPEC-D12.9: nothing is asked of the hooked column, and the hook would turn `!x` into a value no row holds."""
    seen, recorded = recording_hook()
    client = Client()
    hooked_table(hook=recorded).fetch_sync(request(*HOOKED_NAMES, search={'value': text}), client)
    assert client.searches[-1]['query'] == {'match_all': {}}
    assert seen == []


@pytest.mark.parametrize('search', [{'multi_values': ['Alpha', 'Beta']}, {'value': '^(Alpha|Beta)$', 'regex': True}])
def test_a_list_of_values_on_a_hooked_column_is_one_terms_of_the_hooked_values(search: dict[str, Any]):
    """SPEC-D15.1: the hook is called once for each value, in order, and the list is sent as the hook made it."""
    seen, recorded = recording_hook()
    client = Client()
    hooked_table(hook=recorded).fetch_sync(request(*HOOKED_NAMES, column_search={'secret': search}), client)
    assert clauses(client) == [{'terms': {'secret.keyword': [stored('Alpha'), stored('Beta')]}}]
    assert seen == ['Alpha', 'Beta']


def test_an_empty_entry_on_a_hooked_column_is_a_missing_field_and_the_hook_is_not_called():
    """SPEC-D16.1: "empty" is about what is stored, so no value goes to the hook. On OpenSearch an empty string is no
    missing field, and the live test of PRD-F26 shows the rows."""
    seen, recorded = recording_hook()
    client = Client()
    hooked_table(hook=recorded).fetch_sync(
        request(*HOOKED_NAMES, column_search={'secret': {'multi_values': ['']}}), client
    )
    assert clauses(client) == [{'bool': {'must_not': [{'exists': {'field': 'secret'}}]}}]
    assert seen == []


@pytest.mark.parametrize(
    ('condition', 'values', 'clause'),
    [
        ('=', ['Alpha'], {'term': {'secret.keyword': stored('Alpha')}}),
        ('!=', ['Alpha'], {'bool': {'must_not': [{'term': {'secret.keyword': stored('Alpha')}}]}}),
        ('null', [], {'bool': {'must_not': [{'exists': {'field': 'secret'}}]}}),
        ('!null', [], {'exists': {'field': 'secret'}}),
    ],
)
def test_searchbuilder_on_a_hooked_column_sends_the_hooked_value_or_the_existence_test(
    condition: str, values: list[str], clause: dict[str, Any]
):
    """SPEC-D18.1: `=` and `!=` give the hook the value (a missing field passes `!=`, as `must_not` keeps it); `null`
    and `!null` test the field, an empty string being a stored value. Rows 5 and 6 of the statement differ only in what
    the cluster does with that field, which the live test of PRD-F26 shows."""
    seen, recorded = recording_hook()
    client = Client()
    hooked_table(hook=recorded).fetch_sync(request(*HOOKED_NAMES, **criterion('secret', condition, *values)), client)
    assert clauses(client) == [clause]
    assert seen == values


def test_a_column_search_and_the_global_search_are_both_in_the_one_must():
    """SPEC-F12.2: the global search is one more clause beside the column search, an AND."""
    column, search = {'title': {'value': 'apple'}}, {'value': 'green'}
    both = clauses_of(column_search=column, search=search)
    assert both == [*clauses_of(search=search), *clauses_of(column_search=column)]
    assert len(both) == 2


UNSEARCHABLE = SearchTable(
    'docs',
    [IndexColumn('id', text='keyword', searchable=False), IndexColumn('title', searchable=False)],
    unique_key='id',
)


def test_a_search_with_a_word_on_a_table_with_no_searchable_column_is_refused_and_nothing_is_sent():
    """SPEC-F13.1: every column is declared unsearchable, so `red` has nothing to match."""
    client = Client()
    refused(UNSEARCHABLE.fetch_sync(request('id', 'title', search={'value': 'red'}), client))
    assert (client.searches, client.counts) == ([], [])


def test_a_search_with_a_word_on_a_table_of_numbers_dates_and_booleans_is_refused_and_nothing_is_sent():
    """SPEC-F13.2: only a string takes part in the global search on OpenSearch, so these three kinds leave `red` with
    nothing to match."""
    typed = SearchTable(
        'docs',
        [
            IndexColumn('pages', type='number', number='integer'),
            Column('created', type='date'),
            Column('active', type='boolean'),
        ],
        unique_key='pages',
    )
    client = Client()
    refused(typed.fetch_sync(request('pages', 'created', 'active', search={'value': 'red'}), client))
    assert (client.searches, client.counts) == ([], [])


@pytest.mark.parametrize('text', ['', '"'])
def test_an_empty_search_on_a_table_with_no_searchable_column_is_the_plain_request(text: str):
    """SPEC-F13.3, SPEC-F13.4: nothing is asked, so nothing is refused and the body is the one of a request with no
    search. Catches a lone `"` counted as a word, which is refused for want of a column."""
    client = Client()
    assert UNSEARCHABLE.fetch_sync(request('id', 'title', search={'value': text}), client).error is None
    plain = Client()
    UNSEARCHABLE.fetch_sync(request('id', 'title'), plain)
    assert client.searches == plain.searches


def tally(query: Mapping[str, Any]) -> tuple[int, int, int]:
    """The leaf queries, the clauses of every `bool` (a leaf or another `bool` each) and the most clauses one `bool`
    holds, in a query: the three ways a server may count against `indices.query.bool.max_clause_count`."""
    leaves = clauses = widest = 0
    pending = [query]
    while pending:
        node = pending.pop()
        if 'bool' not in node:
            leaves += 1
            continue
        for occurrences in node['bool'].values():
            if isinstance(occurrences, list):
                children = cast('list[Mapping[str, Any]]', occurrences)
                clauses += len(children)
                widest = max(widest, len(children))
                pending.extend(children)
    return leaves, clauses, widest


# -- the budget of conditions (PRD-C17, issue #89) ---

BUDGET = 960  # PRD-C17: measured in docs/decisions/005


def test_the_widest_bool_of_a_request_of_the_budget_holds_at_most_the_default_clause_limit():
    """SPEC-C17.3, PRD-C17: one word of the global search over BUDGET text+keyword columns is one `should` for each column, each a
    `bool` of its own of two clauses (`match_phrase` and `wildcard`), so the widest `bool` holds BUDGET clauses, within
    the default `indices.query.bool.max_clause_count` of 1,024, which a server counts per `bool` (decision 005). It
    catches a budget set above the limit, or a change that puts the clauses of a word in one `bool`."""
    columns = [IndexColumn(f't{number}', field='title') for number in range(BUDGET)]
    client = Client()
    SearchTable('docs', columns, unique_key='t0').fetch_sync(
        request(*(c.name for c in columns), search={'value': 'ann'}), client
    )
    leaves, _, widest = tally(client.searches[0]['query'])
    assert (leaves, widest) == (2 * BUDGET, BUDGET)


def test_a_request_one_condition_over_the_budget_is_refused_before_any_search():
    """SPEC-C17.2, PRD-C17, PRD-E2: one word over BUDGET + 1 columns holds one condition too many. It is answered
    `request_too_large`, and nothing is sent to the cluster. It catches a budget that is not counted on this backend,
    or counted after the search has gone out."""
    columns = [IndexColumn(f't{number}', field='title') for number in range(BUDGET + 1)]
    client = Client()
    response = SearchTable('docs', columns, unique_key='t0').fetch_sync(
        request(*(c.name for c in columns), search={'value': 'ann'}), client
    )
    assert response.errorCode == 'request_too_large'
    assert (client.searches, client.counts) == ([], [])


# -- the bounds of every value (PRD-F14), answered with their own codes (PRD-E2, PRD-E3) ---

OVER_THE_BOUNDS: list[tuple[dict[str, Any], str]] = [
    ({'column_search': {'title': {'value': SEVENTEEN}}}, 'too_many_words'),
    ({'column_search': {'pages': {'value': '1' * 256}}}, 'value_too_long'),
    # PRD-E3 (2): on a number or date column that is one value to match, words are no words, so the value is unreadable
    ({'column_search': {'pages': {'value': SEVENTEEN}}}, 'invalid_number'),
    ({'column_search': {'created': {'value': SEVENTEEN}}}, 'invalid_date'),
    ({'column_search': {'id': {'multi_values': ['a', 'b' * 256]}}}, 'value_too_long'),
    ({'column_search': {'id': {'value': f'^(a|{"b" * 256})$', 'regex': True}}}, 'value_too_long'),
    (criterion('pages', '=', '1' * 256), 'value_too_long'),
    # SPEC-F14.4: the length comes before the number is read, so no `invalid_number` and no conversion: Python refuses
    # an int of more than 4,300 digits, and a long run of zeros costs a parse
    (criterion('pages', '=', '1' * 4301), 'value_too_long'),
    (criterion('pages', '=', '0' * 5000), 'value_too_long'),
    (criterion('pages', 'between', '1', '2' * 256), 'value_too_long'),
    (criterion('created', '=', '2024-01-01' + ' ' * 250), 'value_too_long'),
    # SPEC-E3.2: step 1 comes before every step it hides, in the same part of the request as in another
    ({'search': {'value': SEVENTEEN}, 'column_search': {'title': {'value': 'a' * 256}}}, 'too_many_words'),
    ({'search': {'value': 'a' * 256}, **criterion('pages', '=', 'abc')}, 'value_too_long'),
]


@pytest.mark.parametrize(('body', 'code'), OVER_THE_BOUNDS)
def test_a_value_over_the_bounds_is_refused_with_its_code_and_echoes_nothing(body: dict[str, Any], code: str):
    """SPEC-F14.2, SPEC-F14.4, SPEC-E3.2, SPEC-F33.2, SPEC-F34.2: the refusal of a value on the columns and in the
    conditions OpenSearch describes, answered before the server is asked, with a text that holds none of what was
    sent. OpenSearch reads a column search on a number or a date as one value, so 17 words there are answered as an
    unreadable value, not counted against the bound of PRD-F14. The rows the table lacks are asserted by the error
    table below and by tests/test_sql.py and tests/test_sql_search.py."""
    client = Client()
    message = refused(table.fetch_sync(request(*NAMES, **body), client), code)
    assert client.searches == []
    assert not any(sent in message for sent in ('aaa', 'bbb', 'abc', *SEVENTEEN.split()))


@pytest.mark.parametrize(
    'body',
    [
        {'search': {'value': ' '.join(SEVENTEEN.split()[:16])}},
        criterion('pages', 'null', '1' * 300),  # a value the condition does not read is not measured
    ],
)
def test_a_value_within_the_bounds_is_answered(body: dict[str, Any]):
    """SPEC-F14.2, SPEC-F14.4: a global search of 16 words, and `null` with a value of 300 code points, are answered.
    The values of 255 code points are answered by the cluster in tests/test_opensearch_live.py."""
    assert table.fetch_sync(request(*NAMES, **body), Client()).error is None


@pytest.mark.parametrize(('padding', 'code'), [(251, None), (252, 'value_too_long')])
def test_a_boolean_value_is_measured_at_255_code_points(padding: int, code: str | None):
    """SPEC-F14.4: `true` and its padding are 255 characters and are read as `true`; one more is too long. The bounds
    table above has no boolean column."""
    client = Client()
    response = flags.fetch_sync(request(*FLAG_NAMES, **criterion('active', '=', 'true' + ' ' * padding)), client)
    if code is None:
        assert response.error is None
        assert clauses(client) == [{'term': {'active': True}}]
    else:
        refused(response, code)
        assert client.searches == []


def sent(search_table: SearchTable, params: DTParams) -> Mapping[str, Any]:
    """The one search body the request makes."""
    client = Client()
    response = search_table.fetch_sync(params, client)
    assert response.error is None, response.error
    return client.searches[-1]


def test_a_column_with_data_and_no_name_is_the_declared_column_of_that_name():
    """SPEC-P15.1: a column search on `title` (data `title`, empty name) sends what the same column with `name` `title`
    sends, and that is a search, not the plain request."""
    search = {'title': {'value': 'pear'}}
    by_data = sent(table, request(*NAMES, column_search=search))
    assert by_data == sent(table, request(*NAMES, column_search=search, flags={'title': {'name': 'title'}}))
    assert by_data != sent(table, request(*NAMES))


#: Each way of asking for the rows of one column, given the column's `data`: the column's own fields and the request's.
#: An order, a column search, the global search, a ColumnControl search and a SearchBuilder criterion, which names its
#: column by its `data`, as SearchBuilder does
ON_ONE_COLUMN: dict[str, Callable[[str], tuple[dict[str, Any], dict[str, Any]]]] = {
    'order': lambda _: ({}, {'order': [{'column': 0, 'dir': 'asc'}]}),
    'column-search': lambda _: ({'search': {'value': 'pear', 'regex': False}}, {}),
    'global-search': lambda _: ({}, {'search': {'value': 'pear'}}),
    'columncontrol': lambda data: (columncontrol(data, 'equal', 'pear')[data], {}),
    'searchbuilder': lambda data: ({}, criterion(data, '=', 'pear')),
}


def one_column(data: str, name: str, asked: str) -> DTParams:
    """A page of the column (`data`, `name`) and `id`, asking as ``asked`` says."""
    fields, body = ON_ONE_COLUMN[asked](data)
    return request(data, 'id', flags={data: {'name': name, **fields}}, **body)


@pytest.mark.parametrize('asked', ON_ONE_COLUMN)
@pytest.mark.parametrize(
    ('data', 'name'),
    [('title', 'heading'), ('author', 'title'), ('heading', 'title')],
    ids=['only-data-declared', 'both-declared', 'only-name-declared'],
)
def test_a_request_column_is_its_name_when_declared_and_else_its_data(data: str, name: str, asked: str):
    """SPEC-P15.2, SPEC-P15.3, SPEC-D6.4: the server reads `name` when it names a declared column, and `data` when it
    does not. Whichever names `title`, all five ways of asking send what they send on `title` itself, and a
    SearchBuilder criterion, which names its column by `data`, follows the column to `title`; that is a search, not
    the plain request."""
    on_title = sent(table, one_column('title', '', asked))
    assert on_title != sent(table, request('title', 'id'))
    assert sent(table, one_column(data, name, asked)) == on_title


@pytest.mark.parametrize('asked', ON_ONE_COLUMN)
def test_a_request_column_whose_name_and_data_are_both_undeclared_is_refused(asked: str):
    """SPEC-P15.4: neither `heading` nor `head` is declared, so each way of asking is refused with nothing sent, but
    the global search, which leaves the column out."""
    client = Client()
    response = table.fetch_sync(one_column('heading', 'head', asked), client)
    if asked == 'global-search':
        assert response.error is None
        assert client.searches[-1] == sent(table, request('id', search={'value': 'pear'}))
    else:
        refused(response)
        assert client.searches == []


def test_a_criterion_names_the_first_request_column_whose_data_it_is():
    """SPEC-D6.4: two columns read `author`; the first is named `title`, so a criterion on `author` is on `title`, not
    on the second column, `author`."""
    columns = [
        {'data': 'author', 'name': name, 'searchable': True, 'orderable': True, 'search': {'value': '', 'regex': False}}
        for name in ('title', '')
    ]
    params = parse_request({'draw': 1, 'start': 0, 'length': 10, 'columns': columns, **criterion('author', '=', 'x')})
    assert sent(table, params) == sent(table, request('title', **criterion('title', '=', 'x')))


def test_a_columncontrol_search_stays_on_its_own_column():
    """SPEC-D6.5: column A reads `author` and is named `title`; column B reads `title` and is named `id`. ColumnControl's
    `equal` on A is on `title`; resolved again through the `data` its column name matches, it would be on B's `id`."""
    flags = {'author': {'name': 'title', **columncontrol('author', 'equal', 'x')['author']}, 'title': {'name': 'id'}}
    on_title = sent(table, request('title', flags=columncontrol('title', 'equal', 'x')))
    assert on_title != sent(table, request('id', flags=columncontrol('id', 'equal', 'x')))
    assert sent(table, request('author', 'title', flags=flags)) == on_title


def test_an_order_entry_is_decided_by_its_column_index_not_its_name():
    """SPEC-P16.1: column 3 is `pages`, and the entry's `name` `id` is not read; ordering by `id` sorts differently."""
    by_index = sent(table, request(*NAMES, order=[{'column': 3, 'dir': 'asc', 'name': 'id'}]))
    assert by_index == sent(table, request(*NAMES, order=[{'column': 3, 'dir': 'asc'}]))
    assert by_index != sent(table, request(*NAMES, order=[{'column': 0, 'dir': 'asc'}]))


def test_a_column_whose_data_is_an_object_is_known_by_its_name():
    """SPEC-P18.1: `data` `{"_": "title", "sort": "title"}` with `name` `title` is the declared column; with no `name`
    it is nameless (PRD-P21), and a column search on it is refused with nothing sent."""
    search = {'title': {'value': 'pear'}}
    plain = sent(table, request(*NAMES, column_search=search))
    named = request(
        *NAMES, column_search=search, flags={'title': {'data': {'_': 'title', 'sort': 'title'}, 'name': 'title'}}
    )
    assert sent(table, named) == plain
    nameless = request(*NAMES, column_search=search, flags={'title': {'data': {'_': 'title', 'sort': 'title'}}})
    client = Client()
    assert refused(table.fetch_sync(nameless, client))
    assert client.searches == []


def test_a_data_of_the_integer_zero_is_a_column_named_zero():
    """SPEC-P20.2: the default `data` is the index, which a JSON body carries as the number 0; a column declared `'0'` is
    that column, so the body is the one the text `'0'` makes."""
    zero = SearchTable(
        'docs',
        [IndexColumn('id', text='keyword'), IndexColumn('0', field='pages', type='number', number='integer')],
        unique_key='id',
    )
    as_text = request('id', '0', column_search={'0': {'value': '3'}})
    as_number = request('id', '0', column_search={'0': {'value': '3'}}, flags={'0': {'data': 0}})
    assert sent(zero, as_number) == sent(zero, as_text)
    assert sent(zero, as_number) != sent(zero, request('id', '0'))


def test_a_column_search_on_a_nameless_column_is_refused():
    """SPEC-P21.3: a column that only renders has no field to search; nothing is sent."""
    client = Client()
    params = request('', *NAMES, flags={'': {'data': None}}, column_search={'': {'value': 'x'}})
    assert refused(table.fetch_sync(params, client))
    assert client.searches == []


def test_a_nameless_first_column_with_the_default_order_and_a_global_search_is_answered():
    """SPEC-P21.1: DataTables' default order on a column that only renders is skipped and the global search leaves it
    out, so the body is the one the request without that column sends, and there is no error."""
    nameless = request(
        '', *NAMES, flags={'': {'data': None}}, order=[{'column': 0, 'dir': 'asc'}], search={'value': 'red'}
    )
    assert sent(table, nameless) == sent(table, request(*NAMES, search={'value': 'red'}))


HITS = [{'_source': {'id': name, 'title': f'title {name}', 'pages': 1}, '_score': 1.0} for name in ('a', 'b')]


def test_a_row_shaped_through_a_model_carries_the_field_the_model_adds():
    """SPEC-R2.1: `shape` maps each row through a Pydantic model that adds `label`; every row carries it."""
    shaped = SearchTable('docs', COLUMNS, unique_key='id', row_hooks=labelled('id'))
    rows = shaped.fetch_sync(request(*NAMES), Client(hits=HITS)).data
    assert [(row['id'], row['label']) for row in rows] == [('a', 'label a'), ('b', 'label b')]
    assert all(set(row) == {*NAMES, 'label'} for row in rows)


def test_the_row_id_hook_adds_dt_rowid_and_without_it_no_row_has_one():
    """SPEC-R3.1: a hook returning `row_<id>` gives each row its `DT_RowId`; the plain table adds none."""
    hooked = SearchTable('docs', COLUMNS, unique_key='id', row_hooks=RowHooks(row_id=lambda row: f'row_{row["id"]}'))
    rows = hooked.fetch_sync(request(*NAMES), Client(hits=HITS)).data
    assert [row['DT_RowId'] for row in rows] == ['row_a', 'row_b']
    assert all('DT_RowId' not in row for row in table.fetch_sync(request(*NAMES), Client(hits=HITS)).data)


def test_a_row_id_of_0_is_kept_and_none_or_empty_adds_none():
    """SPEC-R3.2: an integer key starts at 0 in many indices; a test of truth drops that row's id, and only that one."""
    ids_by_doc = {'a': 0, 'b': None}
    hooked = SearchTable('docs', COLUMNS, unique_key='id', row_hooks=RowHooks(row_id=lambda row: ids_by_doc[row['id']]))
    rows = hooked.fetch_sync(request(*NAMES), Client(hits=HITS)).data
    assert [row.get('DT_RowId', 'none') for row in rows] == [0, 'none']


def test_the_row_data_hook_adds_dt_rowdata_and_without_it_no_row_has_any():
    """SPEC-R4.1: a hook returning `{"pk": id}` gives each row its `DT_RowData`; the plain table adds none."""
    hooked = SearchTable('docs', COLUMNS, unique_key='id', row_hooks=RowHooks(row_data=lambda row: {'pk': row['id']}))
    rows = hooked.fetch_sync(request(*NAMES), Client(hits=HITS)).data
    assert [row['DT_RowData'] for row in rows] == [{'pk': 'a'}, {'pk': 'b'}]
    assert all('DT_RowData' not in row for row in table.fetch_sync(request(*NAMES), Client(hits=HITS)).data)


# -- column declaration (PRD-D1 to PRD-D11, PRD-D13, PRD-D21) ---


@pytest.mark.parametrize(
    'names', [('author', 'id'), ('id',), tuple(reversed(NAMES))], ids=['subset', 'one', 'reversed']
)
def test_a_request_naming_some_columns_gets_rows_with_every_declared_column(names: tuple[str, ...]):
    """SPEC-D1.1: the answer is built from the hits: each row holds every declared column, whichever the request names."""
    rows = table.fetch_sync(request(*names), Client(hits=HITS)).data
    assert [row['id'] for row in rows] == ['a', 'b']
    assert all(set(row) == set(NAMES) for row in rows)


def test_a_request_with_no_columns_search_or_order_asks_for_nothing_and_counts_alike():
    """SPEC-D1.3: no clause beyond the base filter, every declared field read, and filtered equals total."""
    client = Client(hits=HITS, total=7)
    response = table.fetch_sync(parse_request({'draw': 1, 'start': 0, 'length': 10}), client)
    assert (response.recordsTotal, response.recordsFiltered) == (7, 7)
    assert query(client) == []
    assert client.searches[0]['_source'] == ['id', 'title', 'body', 'pages', 'created', 'meta.author']
    assert [row['id'] for row in response.data] == ['a', 'b']


def test_the_declared_type_decides_the_comparison():
    """SPEC-D3.1: `<` on `pages` (a number) is a range, and on `title` (a string) is refused with nothing sent."""
    client = Client()
    table.fetch_sync(request(*NAMES, **criterion('pages', '<', '8')), client)
    assert query(client) == [{'range': {'pages': {'lt': 8}}}]
    refused_client = Client()
    refused(table.fetch_sync(request(*NAMES, **criterion('title', '<', 'm')), refused_client))
    assert refused_client.searches == []


def test_a_column_declared_unsearchable_is_left_out_of_every_search():
    """SPEC-D4.1: it takes no part in the global search, whose query is the one of the table without it, and a column
    search on it is refused with nothing sent."""
    columns = [IndexColumn('id', text='keyword'), IndexColumn('title', searchable=False)]
    unsearchable = SearchTable('docs', columns, unique_key='id')
    only_id = SearchTable('docs', columns[:1], unique_key='id')
    params = request('id', 'title', search={'value': 'ann'})
    assert sent(unsearchable, params)['query'] == sent(only_id, params)['query']
    assert sent(unsearchable, params)['query'] != sent(table, params)['query']
    client = Client()
    refused(unsearchable.fetch_sync(request('id', 'title', column_search={'title': {'value': 'ann'}}), client))
    assert client.searches == []


def test_a_column_search_on_an_undeclared_name_is_refused_with_a_value_and_answered_without_one():
    """SPEC-D6.1: refused with nothing sent; with an empty value the request is the one without the column."""
    client = Client()
    refused(table.fetch_sync(request(*NAMES, 'extra', column_search={'extra': {'value': 'x'}}), client))
    assert client.searches == []
    assert sent(table, request(*NAMES, 'extra')) == sent(table, request(*NAMES))


def test_a_criterion_on_an_undeclared_name_is_refused_at_any_depth_beside_a_matching_one():
    """SPEC-D6.2: in a nested group, in an OR group, next to a criterion that would match, with nothing sent."""
    tree = {
        'logic': 'OR',
        'criteria': [
            {'condition': '=', 'origData': 'id', 'value': ['a']},
            {'logic': 'AND', 'criteria': [{'condition': '=', 'origData': 'secret', 'value': ['x']}]},
        ],
    }
    client = Client()
    refused(table.fetch_sync(request(*NAMES, searchBuilder=tree), client))
    assert client.searches == []


def test_the_clients_type_is_ignored_both_ways():
    """SPEC-D7.1, SPEC-F27.4: `<` on `pages` sent as a string is still a range; `contains` on it is refused, with nothing sent."""
    client = Client()
    typed: dict[str, Any] = {
        'searchBuilder': {'criteria': [{'condition': '<', 'origData': 'pages', 'type': 'string', 'value': ['8']}]}
    }
    table.fetch_sync(request(*NAMES, **typed), client)
    assert query(client) == [{'range': {'pages': {'lt': 8}}}]
    contains: dict[str, Any] = {
        'searchBuilder': {
            'criteria': [{'condition': 'contains', 'origData': 'pages', 'type': 'string', 'value': ['7']}]
        }
    }
    refused_client = Client()
    refused(table.fetch_sync(request(*NAMES, **contains), refused_client))
    assert refused_client.searches == []


@pytest.mark.parametrize('condition', ['between', '!between'])
def test_the_two_values_of_between_are_a_range_in_either_order(condition: str):
    """SPEC-F27.9: `30` and `12` on `pages` send the body of `12` and `30`, whose rows the live test pins; catches
    reversed bounds sent as an empty range, which no document is in."""
    reversed_bounds = sent(table, request(*NAMES, **criterion('pages', condition, '30', '12')))
    assert reversed_bounds == sent(table, request(*NAMES, **criterion('pages', condition, '12', '30')))


def test_a_number_field_declared_without_a_type_is_a_string_column():
    """SPEC-D8.3: the library does not read the mapping, so `pages` without `type='number'` refuses `<`."""
    untyped = SearchTable('docs', [IndexColumn('id', text='keyword'), Column('pages')], unique_key='id')
    client = Client()
    refused(untyped.fetch_sync(request('id', 'pages', **criterion('pages', '<', '8')), client))
    assert client.searches == []


def test_a_column_declared_without_the_fold_still_searches_ignoring_case():
    """SPEC-D21.3: `contains` `RED` on a `fold_case=False` column sends what the folding column sends."""
    folding = SearchTable('docs', [IndexColumn('id', text='keyword'), Column('secret')], unique_key='id')
    plain = SearchTable('docs', [IndexColumn('id', text='keyword'), Column('secret', fold_case=False)], unique_key='id')
    params = request('id', 'secret', **criterion('secret', 'contains', 'RED'))
    assert sent(plain, params) == sent(folding, params)
    assert 'case_insensitive' in json.dumps(sent(plain, params))


# -- ordering and the API (PRD-O, PRD-A) ---


@pytest.mark.parametrize(
    'order',
    [
        [{'column': 2, 'dir': 'asc'}, {'column': 3, 'dir': 'asc'}],
        [{'column': 3, 'dir': 'asc'}, {'column': 2, 'dir': 'asc'}],
    ],
    ids=['first', 'second'],
)
def test_an_order_list_is_refused_whole_wherever_the_refused_entry_stands(order: list[dict[str, Any]]):
    """SPEC-O1.8: `body` is analysed text, which the server cannot sort by, and the request calls it orderable;
    `pages` is fine. Nothing is sent."""
    client = Client()
    refused(table.fetch_sync(request(*NAMES, order=order), client))
    assert client.searches == []


def _varied_requests(count: int) -> list[DTParams]:
    words = ['red', 'ann', 'example', 'zzz', '']
    return [
        request(
            *NAMES, search={'value': words[number % 5]}, order=[{'column': 3, 'dir': 'desc' if number % 2 else 'asc'}]
        )
        for number in range(count)
    ]


def _fresh() -> SearchTable:
    return SearchTable('docs', COLUMNS, unique_key='id', base_filter={'term': {'published': True}})


def test_one_table_answers_100_requests_as_a_fresh_table_does():
    """SPEC-A2.1: each answer and each body equals the one of a table built for that request."""
    for params in _varied_requests(100):
        used, fresh = Client(hits=HITS), Client(hits=HITS)
        assert table.fetch_sync(params, used) == _fresh().fetch_sync(params, fresh)
        assert (used.searches, used.counts) == (fresh.searches, fresh.counts)


async def test_one_table_answers_20_concurrent_requests_on_one_async_client_as_a_fresh_table_does():
    """SPEC-A2.1: the 20 share one async client, whose recorded bodies are those of 20 fresh tables."""
    concurrent = _varied_requests(20)
    shared = AsyncClient(hits=HITS)
    answers = await asyncio.gather(*(table.fetch(params, shared) for params in concurrent))
    expected_client = Client(hits=HITS)
    expected = [_fresh().fetch_sync(params, expected_client) for params in concurrent]
    assert answers == expected

    def canonical(bodies: list[Mapping[str, Any]]) -> list[str]:
        return sorted(json.dumps(body, sort_keys=True) for body in bodies)

    assert canonical(shared.searches) == canonical(expected_client.searches)
    assert canonical(shared.counts) == canonical(expected_client.counts)


def _plain(value: Any) -> bool:
    """Whether a body is made of dicts, lists, text, numbers, booleans and None, and of nothing else."""
    if isinstance(value, dict):
        return type(value) is dict and all(isinstance(key, str) and _plain(item) for key, item in value.items())  # type: ignore[reportUnknownVariableType]
    if isinstance(value, list):
        return type(value) is list and all(_plain(item) for item in value)  # type: ignore[reportUnknownVariableType]
    return value is None or type(value) in (str, int, float, bool)


def test_every_body_the_client_receives_is_a_plain_dict_that_survives_a_json_round_trip():
    """SPEC-A8.1: a global search, column searches, SearchBuilder, an order and a page, each with its counts."""
    cases = [
        request(*NAMES, search={'value': 'red apple -pie'}, start=5, length=5),
        request(*NAMES, column_search={'title': {'value': 'pear'}, 'pages': {'value': '3'}}),
        request(*NAMES, **criterion('pages', 'between', '1', '9')),
        request(*NAMES, **criterion('created', '=', '2026-07-15')),
        request(*NAMES, **criterion('pages', 'between', '1.5', '9.5')),  # a number with a point is a float in the body
        request(*NAMES, **criterion('pages', '=', '2.5')),
        request(*NAMES, column_search={'pages': {'multi_values': ['1.5', '2']}}),
        request(*NAMES, order=[{'column': 1, 'dir': 'desc'}, {'column': 3, 'dir': 'asc'}]),
        request(*NAMES, search={'value': 'x'}, column_search={'author': {'multi_values': ['Ann', 'Bob']}}),
    ]
    bodies: list[Mapping[str, Any]] = []
    for params in cases:
        client = Client(hits=HITS)
        table.fetch_sync(params, client)
        bodies += [*client.searches, *client.counts]
    assert len(bodies) > len(cases)  # the filtered requests count too
    for body in bodies:
        assert _plain(body)
        assert json.loads(json.dumps(body)) == body


# -- counts and paging (PRD-C) ---


def test_a_filtered_draw_asks_for_the_total_apart_and_answers_it():
    """SPEC-C8.2: with a global search the total is the answer of a count of the base filter, the filtered count the
    search's own."""
    client = Client(total=3, count=40)
    response = table.fetch_sync(request(*NAMES, search={'value': 'x'}), client)
    assert (response.recordsTotal, response.recordsFiltered) == (40, 3)
    assert client.counts == [{'query': {'bool': {'must': [{'term': {'published': True}}]}}}]


class Spy(Client):
    """A client with `search` and `count` whose every other attribute, an index-settings call or any other admin one,
    is recorded and refused."""

    def __init__(self, **answer: Any):
        self.admin: list[str] = []
        super().__init__(**answer)

    def __getattr__(self, name: str) -> Any:
        self.admin.append(name)
        raise AttributeError(name)


def test_no_call_changes_the_index_settings():
    """SPEC-C12.2: an ordinary page, a reversed one and a page out of range ask the cluster nothing but searches and
    counts."""
    windowed = SearchTable('docs', COLUMNS, unique_key='id', max_result_window=3)
    spy = Spy(hits=HITS, total=10, count=10)
    for start in (0, 8, 4):
        windowed.fetch_sync(request(*NAMES, start=start, length=3), spy)
    assert spy.admin == []
    assert spy.searches and spy.counts


def test_a_cached_total_is_counted_once_between_two_requests_within_the_ttl():
    """SPEC-C14.1: two filtered requests run one total count between them, and both answer it."""
    client, cached = (
        Client(total=3, count=40),
        SearchTable('docs', COLUMNS, unique_key='id', total_cache=TotalCache(60)),
    )
    answers = [
        cached.fetch_sync(request(*NAMES, search={'value': 'x'}), client, cache_namespace='app') for _ in range(2)
    ]
    assert [answer.recordsTotal for answer in answers] == [40, 40]
    assert len(client.counts) == 1


async def test_the_async_fetch_counts_a_cached_total_once_between_two_requests_within_the_ttl():
    """SPEC-C14.1 through `fetch`: the async path has its own copy of the cache read and fill."""
    client = AsyncClient(total=3, count=40)
    cached = SearchTable('docs', COLUMNS, unique_key='id', total_cache=TotalCache(60))
    answers = [
        await cached.fetch(request(*NAMES, search={'value': 'x'}), client, cache_namespace='app') for _ in range(2)
    ]
    assert [answer.recordsTotal for answer in answers] == [40, 40]
    assert len(client.counts) == 1


def test_a_cached_total_is_read_and_not_written_again():
    """SPEC-C14.7: two draws with a global search put the total once; the second reads it and does not put it again."""
    store = Store()
    cached = SearchTable('docs', COLUMNS, unique_key='id', total_cache=store)
    client = Client(total=3, count=40)  # one client, as an app keeps it: a key is of its client (PRD-C15)
    for _ in range(2):
        cached.fetch_sync(request(*NAMES, search={'value': 'x'}), client, cache_namespace='app')
    assert store.puts == 1


@pytest.mark.parametrize(('namespace', 'totals'), [(None, [40, 50]), ('docs-cluster', [40, 40])])
def test_two_clients_share_a_total_only_under_the_apps_namespace(namespace: str | None, totals: list[int]):
    """SPEC-C15.20: two clients reach an index of one name, which may be on two clusters: each counts its own total,
    unless the app names them one source with `cache_namespace`. Catches a key that is only the index name, which
    answered one cluster's total for another."""
    cached = SearchTable('docs', COLUMNS, unique_key='id', total_cache=TotalCache(ttl=60))
    params = request(*NAMES, search={'value': 'x'})
    answered = [
        cached.fetch_sync(params, Client(count=count), cache_namespace=namespace).recordsTotal for count in (40, 50)
    ]
    assert answered == totals


async def test_the_async_fetch_reads_a_cached_total_and_does_not_write_it_again():
    """SPEC-C14.7 through `fetch`, which reads and writes the store in a copy of its own."""
    store = AsyncStore()
    cached = SearchTable('docs', COLUMNS, unique_key='id', total_cache=store)
    client = AsyncClient(total=3, count=40)
    for _ in range(2):
        await cached.fetch(request(*NAMES, search={'value': 'x'}), client, cache_namespace='app')
    assert store.inner.puts == 1


SCOPE_VALUE = 'tenant-zq-4711'
SCOPE = {'term': {'tenant': SCOPE_VALUE}}


def test_a_store_that_is_no_total_cache_serves_the_second_draw_and_sees_only_digests():
    """SPEC-C18.1: a plain class with `get` and `put`; the second filtered draw is served from it, so one count runs.
    Every key it was given is a SHA-256 digest: the request's scope is in the key's source, and never reaches the store."""
    store, client = Store(), Client(total=3, count=40)
    cached = SearchTable('docs', COLUMNS, unique_key='id', total_cache=store)
    answers = [
        cached.fetch_sync(request(*NAMES, search={'value': 'x'}), client, scope=SCOPE, cache_namespace='app')
        for _ in range(2)
    ]
    assert [answer.recordsTotal for answer in answers] == [40, 40]
    assert len(client.counts) == 1
    assert store.keys
    assert all(re.fullmatch('[0-9a-f]{64}', key) for key in store.keys)
    assert not any(SCOPE_VALUE in key for key in store.keys)


async def test_an_async_store_serves_the_second_async_draw_and_sees_only_digests():
    """SPEC-C18.2: the same through `fetch` with a store whose methods are coroutines."""
    store, client = AsyncStore(), AsyncClient(total=3, count=40)
    cached = SearchTable('docs', COLUMNS, unique_key='id', total_cache=store)
    answers = [
        await cached.fetch(request(*NAMES, search={'value': 'x'}), client, scope=SCOPE, cache_namespace='app')
        for _ in range(2)
    ]
    assert [answer.recordsTotal for answer in answers] == [40, 40]
    assert len(client.counts) == 1
    assert store.keys
    assert all(re.fullmatch('[0-9a-f]{64}', key) for key in store.keys)
    assert not any(SCOPE_VALUE in key for key in store.keys)


async def test_a_store_whose_methods_return_awaitables_is_awaited_too():
    """SPEC-C18.2: `fetch` awaits what `get` and `put` return, whichever way the store is written."""
    store, client = AwaitingStore(), AsyncClient(total=3, count=40)
    cached = SearchTable('docs', COLUMNS, unique_key='id', total_cache=store)
    answers = [
        await cached.fetch(request(*NAMES, search={'value': 'x'}), client, scope=SCOPE, cache_namespace='app')
        for _ in range(2)
    ]
    assert [answer.recordsTotal for answer in answers] == [40, 40]
    assert len(client.counts) == 1
    assert store.keys
    assert all(re.fullmatch('[0-9a-f]{64}', key) for key in store.keys)
    assert not any(SCOPE_VALUE in key for key in store.keys)


def test_a_store_that_says_it_is_empty_is_used_all_the_same():
    """SPEC-C18.3: a store is in use because it was given, not because it is truthy."""
    client = Client(total=3, count=40)
    cached = SearchTable('docs', COLUMNS, unique_key='id', total_cache=EmptyStore())
    for _ in range(2):
        cached.fetch_sync(request(*NAMES, search={'value': 'x'}), client, cache_namespace='app')
    assert len(client.counts) == 1


async def test_the_async_fetch_uses_a_store_that_says_it_is_empty_too():
    """SPEC-C18.3 through `fetch`, which reads and fills the store in code of its own."""
    client = AsyncClient(total=3, count=40)
    cached = SearchTable('docs', COLUMNS, unique_key='id', total_cache=EmptyStore())
    for _ in range(2):
        await cached.fetch(request(*NAMES, search={'value': 'x'}), client, cache_namespace='app')
    assert len(client.counts) == 1


class AsyncGetStore(Store):
    """A store of which only ``get`` is a coroutine function."""

    async def get(self, key: str) -> int | None:  # type: ignore[override]
        return Store.get(self, key)


class AsyncPutStore(Store):
    """A store of which only ``put`` is a coroutine function."""

    async def put(self, key: str, total: int) -> None:  # type: ignore[override]
        Store.put(self, key, total)


@pytest.mark.parametrize('store', [AsyncStore, AsyncGetStore, AsyncPutStore])
def test_fetch_sync_with_an_async_store_raises_before_anything_is_sent(store: Callable[[], Any]):
    """SPEC-C18.4: the message names the condition and the fix, and no search or count has run, whether both methods
    are coroutine functions or one: a store whose `put` alone is one would fail only after its count."""
    client = Client()
    cached = SearchTable('docs', COLUMNS, unique_key='id', total_cache=store())
    with pytest.raises(TypeError, match='call fetch'):
        cached.fetch_sync(request(*NAMES, search={'value': 'x'}), client)
    assert (client.searches, client.counts) == ([], [])


class Pending:
    """An awaitable that is no coroutine, as a client's future is: it has no ``close``."""

    def __await__(self) -> Generator[None, None, None]:
        yield


class PendingStore:
    """A store whose plain methods return an awaitable that is no coroutine."""

    def get(self, key: str) -> Pending:
        return Pending()

    def put(self, key: str, total: int) -> Pending:
        return Pending()


@pytest.mark.parametrize('store', [AwaitingStore, PendingStore])
@pytest.mark.parametrize('params', [request(*NAMES), request(*NAMES, search={'value': 'x'})])
def test_fetch_sync_with_a_store_returning_awaitables_raises_and_never_drops_one_silently(
    params: DTParams, store: Callable[[], Any]
):
    """SPEC-C18.4: an unfiltered draw only calls `put`, a filtered one `get` first; either way the awaitable the store
    returned, a coroutine or any other, is no answer, and a dropped one would leave the total uncached without a word."""
    cached = SearchTable('docs', COLUMNS, unique_key='id', total_cache=store())
    with pytest.raises(TypeError, match='call fetch'):
        cached.fetch_sync(params, Client(), cache_namespace='app')


@pytest.mark.parametrize('given', [object(), {}, OptionsCache()], ids=['plain-object', 'dict', 'options-cache'])
def test_a_total_cache_without_get_and_put_fails_when_the_search_table_is_built(given: Any):
    """SPEC-C18.5: found at start-up, naming the argument, as on SQL."""
    with pytest.raises(TypeError, match='total_cache'):
        SearchTable('docs', COLUMNS, unique_key='id', total_cache=given)


def test_row_hooks_that_are_no_row_hooks_fail_when_the_search_table_is_built():
    """SPEC-R2.2: found at start-up, naming the class to give, as on SQL."""
    hooks: Any = {'shape': dict}
    with pytest.raises(TypeError, match=r'^row_hooks must be a RowHooks'):
        SearchTable('docs', COLUMNS, unique_key='id', row_hooks=hooks)


@pytest.mark.parametrize(
    ('window', 'error'),
    [(0, ValueError), (-1, ValueError), ('x', TypeError), (2.5, TypeError), (True, TypeError)],
)
def test_a_max_result_window_that_is_no_whole_number_of_at_least_one_fails_when_built(window: Any, error: type):
    """SPEC-C10.7: `0` would refuse every page that is not empty, `True` reads as 1, and `'x'` fails only at the
    first comparison; each found at start-up, naming the argument."""
    with pytest.raises(error, match=r'^max_result_window must'):
        SearchTable('docs', COLUMNS, unique_key='id', max_result_window=window)


class Indexes:
    """A recording client over several indexes, each with its own number of documents."""

    def __init__(self, sizes: dict[str, int]):
        self.sizes = sizes
        self.counted: list[str] = []

    def search(self, *, index: str, body: Mapping[str, Any]) -> Mapping[str, Any]:
        hits = {'total': {'value': 1, 'relation': 'eq'}, 'max_score': None, 'hits': []}
        return {'timed_out': False, '_shards': SHARDS, 'hits': hits}

    def count(self, *, index: str, body: Mapping[str, Any]) -> Mapping[str, Any]:
        self.counted.append(index)
        return {'count': self.sizes[index], '_shards': SHARDS}


def test_two_tables_over_two_indexes_never_share_a_total():
    """SPEC-C15.4: `items_a` holds 4 documents and `items_b` 2; one cache and one client serve both."""
    cache, client = TotalCache(ttl=60), Indexes({'items_a': 4, 'items_b': 2})
    tables = [SearchTable(index, COLUMNS, unique_key='id', total_cache=cache) for index in ('items_a', 'items_b')]
    totals = [
        each.fetch_sync(request(*NAMES, search={'value': 'red'}), client, cache_namespace='app').recordsTotal
        for each in tables
    ]  # type: ignore[arg-type]
    assert totals == [4, 2]
    assert sorted(client.counted) == ['items_a', 'items_b']


class Teams:
    """A client that counts the documents of the `team` a total count's base filter names."""

    def __init__(self, sizes: dict[str, int]):
        self.sizes = sizes
        self.counted: list[str] = []

    def search(self, *, index: str, body: Mapping[str, Any]) -> Mapping[str, Any]:
        hits = {'total': {'value': 1, 'relation': 'eq'}, 'max_score': None, 'hits': []}
        return {'timed_out': False, '_shards': SHARDS, 'hits': hits}

    def count(self, *, index: str, body: Mapping[str, Any]) -> Mapping[str, Any]:
        team = body['query']['bool']['must'][0]['term']['team']
        self.counted.append(team)
        return {'count': self.sizes[team], '_shards': SHARDS}


def test_two_tables_over_one_index_with_two_base_filters_never_share_a_total():
    """SPEC-C15.3: `red` holds 4 documents and `green` 2; one cache and one client serve both tables, which differ only
    in the bound value of their base filter. It catches a cache key that leaves the base filter out, which answers the
    second table with the first one's total."""
    cache, client = TotalCache(ttl=60), Teams({'red': 4, 'green': 2})
    tables = [
        SearchTable('docs', COLUMNS, unique_key='id', base_filter={'term': {'team': team}}, total_cache=cache)
        for team in ('red', 'green')
    ]
    totals = [
        each.fetch_sync(request(*NAMES, search={'value': 'red'}), client, cache_namespace='app').recordsTotal
        for each in tables
    ]  # type: ignore[arg-type]
    assert totals == [4, 2]
    assert client.counted == ['red', 'green']


RED, GREEN = {'term': {'team': 'red'}}, {'term': {'team': 'green'}}


def _team(body: Mapping[str, Any]) -> str:
    """The team the scope of a body names: its first clause, which is the scope when the table has no base filter."""
    return body['query']['bool']['must'][0]['term']['team']


class Scopes:
    """A recording client over documents of two teams. A search or a count answers the size of the team its scope
    names, so a total taken from the wrong key shows."""

    def __init__(self, sizes: dict[str, int]):
        self.sizes = sizes
        self.counts: list[Mapping[str, Any]] = []

    def search(self, *, index: str, body: Mapping[str, Any]) -> Mapping[str, Any]:
        hits = {'total': {'value': self.sizes[_team(body)], 'relation': 'eq'}, 'max_score': None, 'hits': []}
        return {'timed_out': False, '_shards': SHARDS, 'hits': hits}

    def count(self, *, index: str, body: Mapping[str, Any]) -> Mapping[str, Any]:
        self.counts.append(body)
        return {'count': self.sizes[_team(body)], '_shards': SHARDS}


class AsyncScopes(Scopes):
    """The same, and each call yields to the event loop ``delays[team]`` times before it answers: a request whose scope
    is slow is half way when a faster one starts and finishes."""

    def __init__(self, sizes: dict[str, int], delays: dict[str, int] | None = None):
        super().__init__(sizes)
        self.delays = delays or {}

    async def _yield(self, body: Mapping[str, Any]) -> None:
        for _ in range(max(1, self.delays.get(_team(body), 1))):
            await asyncio.sleep(0)

    async def search(self, *, index: str, body: Mapping[str, Any]) -> Mapping[str, Any]:  # type: ignore[override]
        await self._yield(body)
        return Scopes.search(self, index=index, body=body)

    async def count(self, *, index: str, body: Mapping[str, Any]) -> Mapping[str, Any]:  # type: ignore[override]
        await self._yield(body)
        return Scopes.count(self, index=index, body=body)


def test_a_scope_is_anded_with_the_base_filter_in_the_search_and_in_the_total_count():
    """SPEC-F31.2, recorded: the search's `must` holds the base filter, then the scope, then the request's clauses; the
    total count holds both and nothing else. A scope that replaced the base filter, or one left out of the count body
    (the count would then answer the base filter's documents as the total), shows here."""
    base = {'term': {'published': True}}
    scope = {'range': {'pages': {'gt': 1}}}
    client = Client(total=3, count=40)
    table.fetch_sync(request(*NAMES, search={'value': 'x'}), client, scope=scope)  # type: ignore[arg-type]
    must = client.searches[-1]['query']['bool']['must']
    assert must[:2] == [base, scope]
    assert len(must) > 2
    assert client.counts == [{'query': {'bool': {'must': [base, scope]}}}]
    client = Client(total=3, count=40)
    table.fetch_sync(request(*NAMES), client, scope=scope)  # type: ignore[arg-type]
    assert client.searches[-1]['query'] == {'bool': {'must': [base, scope]}}
    assert client.counts == []


@pytest.mark.parametrize('search', ['', 'x'])
def test_a_scope_of_none_sends_what_no_scope_sends(search: str):
    """SPEC-F31.3, recorded: the bodies equal those of a request with no scope."""
    plain, scoped = Client(total=3, count=40), Client(total=3, count=40)
    params = request(*NAMES, search={'value': search})
    expected = table.fetch_sync(params, plain)
    assert table.fetch_sync(params, scoped, scope=None) == expected
    assert (scoped.searches, scoped.counts) == (plain.searches, plain.counts)


def test_a_scope_that_differs_never_shares_the_total_an_unfiltered_request_filled():
    """SPEC-C15.9: an unfiltered request with the scope `red` fills the cache with its own count, 4 (PRD-C8). A global
    search with the scope `green` then counts for itself, and answers 2. A key without the scope answers 4."""
    cached = SearchTable('docs', COLUMNS, unique_key='id', total_cache=TotalCache(ttl=60))
    client = Scopes({'red': 4, 'green': 2})
    assert cached.fetch_sync(request(*NAMES), client, scope=RED, cache_namespace='app').recordsTotal == 4  # type: ignore[arg-type]
    assert client.counts == []
    response = cached.fetch_sync(request(*NAMES, search={'value': 'red'}), client, scope=GREEN, cache_namespace='app')  # type: ignore[arg-type]
    assert response.recordsTotal == 2
    assert client.counts == [{'query': {'bool': {'must': [GREEN]}}}]


def test_a_total_counted_for_a_scope_is_served_to_that_scope_only():
    """SPEC-C15.10: the scopes `red`, `green`, `red` on one table with one cache answer 4, 2, 4 and send two total
    counts, each holding its own scope; the third is served from the cache. A key without the scope sends one count
    and answers 4, 4, 4."""
    cached = SearchTable('docs', COLUMNS, unique_key='id', total_cache=TotalCache(ttl=60))
    client = Scopes({'red': 4, 'green': 2})
    totals = [
        cached.fetch_sync(
            request(*NAMES, search={'value': 'red'}), client, scope=scope, cache_namespace='app'
        ).recordsTotal  # type: ignore[arg-type]
        for scope in (RED, GREEN, RED)
    ]
    assert totals == [4, 2, 4]
    assert client.counts == [{'query': {'bool': {'must': [RED]}}}, {'query': {'bool': {'must': [GREEN]}}}]


def test_a_scope_value_and_its_text_never_share_a_cached_total():
    """SPEC-C15.13: as SPEC-C19.10 for the total cache. A scope of `Decimal('1.10')` and one of the text `'1.10'`
    shared a key, so the second was answered the first one's total."""
    cached = SearchTable('docs', COLUMNS, unique_key='id', total_cache=TotalCache(ttl=60))
    client = Scopes({Decimal('1.10'): 4, '1.10': 2})  # type: ignore[dict-item]
    totals = [
        cached.fetch_sync(
            request(*NAMES, search={'value': 'red'}),
            client,
            scope={'term': {'team': value}},
            cache_namespace='app',
        ).recordsTotal  # type: ignore[arg-type]
        for value in (Decimal('1.10'), '1.10')
    ]
    assert totals == [4, 2]


#: Values of a scope that JSON has no form for, each with an exact text (PRD-C15)
TYPED_VALUES = [
    Decimal('1.10'),
    datetime.date(2026, 1, 2),
    datetime.datetime(2026, 1, 2, 3, 4),
    datetime.time(3, 4),
    uuid.UUID(int=7),
    b'\xff\x00',
]


@pytest.mark.parametrize('value', TYPED_VALUES, ids=lambda value: type(value).__name__)
def test_a_total_of_a_scope_with_a_typed_value_is_kept_apart_from_its_texts(value: Any):
    """PRD-C15: a table scoped by a date or a UUID is served by its cache as any other is, and never shares a total with
    the text of its value. A value taken for one with no exact text would leave every such table uncached, with no
    sign but the counts the cluster runs."""
    cached = SearchTable('docs', COLUMNS, unique_key='id', total_cache=TotalCache(ttl=60))
    client = Client()
    for scoped in (value, value, str(value), str(value)):
        cached.fetch_sync(
            request(*NAMES, search={'value': 'x'}), client, scope={'term': {'code': scoped}}, cache_namespace='app'
        )
    assert [body['query']['bool']['must'][0]['term']['code'] for body in client.counts] == [value, str(value)]


@pytest.mark.parametrize(
    'scopes',
    [({1: 'a'}, {'1': 'a'}), ({True: 'a'}, {'true': 'a'}), (Decimal('1.10'), {'\x00dtb': ['Decimal', '1.10']})],
    ids=['number', 'boolean', 'the-form-of-a-typed-value'],
)
@pytest.mark.parametrize('listed', [False, True], ids=['object', 'in-a-list'])
def test_two_scopes_that_json_would_write_alike_never_share_a_total(scopes: tuple[Any, Any], listed: bool):
    """PRD-C15: JSON writes the key `1` as `"1"`, and a key of a typed value has a form of its own, which a scope could
    hold as it stands. At any depth, two scopes that differ are counted each; written alike, the second would be
    answered the first one's total, another tenant's perhaps."""
    cached = SearchTable('docs', COLUMNS, unique_key='id', total_cache=TotalCache(ttl=60))
    client = Client()
    for value in scopes:
        scope = {'term': {'code': [value] if listed else value}}
        cached.fetch_sync(request(*NAMES, search={'value': 'x'}), client, scope=scope, cache_namespace='app')
    assert len(client.counts) == 2


class Shortened:
    """A scope value whose `repr` leaves out its middle, as numpy's and pandas' do for a long array."""

    def __repr__(self) -> str:
        return 'array([1, 2, ..., 9999])'


def test_a_scope_value_without_an_exact_text_is_never_cached():
    """SPEC-C15.19: a value JSON has no form for entered the key by its `repr`, which a numpy array or a pandas Series
    shortens, so two users' scopes that differ only in the middle shared a total, and the second user got the first
    one's. Such a value has no exact text: the request is counted and nothing is kept."""
    store = Store()
    cached = SearchTable('docs', COLUMNS, unique_key='id', total_cache=store)
    first, second = Shortened(), Shortened()
    client = Scopes({first: 4, second: 2})  # type: ignore[dict-item]
    totals = [
        cached.fetch_sync(
            request(*NAMES, search={'value': 'red'}),
            client,
            scope={'term': {'team': value}},
            cache_namespace='app',
        ).recordsTotal  # type: ignore[arg-type]
        for value in (first, second)
    ]
    assert (totals, store.puts) == ([4, 2], 0)


async def test_the_async_fetch_serves_a_total_to_the_scope_it_was_counted_for_too():
    """SPEC-C15.10 through `fetch`, which reads and fills the cache in code of its own."""
    cached = SearchTable('docs', COLUMNS, unique_key='id', total_cache=TotalCache(ttl=60))
    client = AsyncScopes({'red': 4, 'green': 2})
    totals = [
        (
            await cached.fetch(request(*NAMES, search={'value': 'red'}), client, scope=scope, cache_namespace='app')
        ).recordsTotal  # type: ignore[arg-type]
        for scope in (RED, GREEN, RED)
    ]
    assert totals == [4, 2, 4]
    assert client.counts == [{'query': {'bool': {'must': [RED]}}}, {'query': {'bool': {'must': [GREEN]}}}]


async def test_two_requests_half_way_together_each_keep_the_cache_key_of_their_own_scope():
    """SPEC-C15.11: `red` answers slowly (5 yields a call) and `green` fast (1), run together. `green` is counted and
    cached before `red` reads the cache. A key held on the table, set by the later request, makes `red` read the key
    of `green` and answer 2 with no count of its own."""
    cached = SearchTable('docs', COLUMNS, unique_key='id', total_cache=TotalCache(ttl=60))
    client = AsyncScopes({'red': 4, 'green': 2}, delays={'red': 5, 'green': 1})
    params = request(*NAMES, search={'value': 'red'})
    red, green = await asyncio.gather(
        cached.fetch(params, client, scope=RED, cache_namespace='app'),  # type: ignore[arg-type]
        cached.fetch(params, client, scope=GREEN, cache_namespace='app'),  # type: ignore[arg-type]
    )
    assert (red.recordsTotal, green.recordsTotal) == (4, 2)
    assert sorted(_team(body) for body in client.counts) == ['green', 'red']


def test_clear_makes_the_next_request_count_again():
    """SPEC-C16.1: without `clear()` the cached total stays; after it the next request counts the cluster again."""
    client, cache = Client(total=3, count=40), TotalCache(ttl=3600)
    cached = SearchTable('docs', COLUMNS, unique_key='id', total_cache=cache)
    params = request(*NAMES, search={'value': 'x'})
    assert cached.fetch_sync(params, client, cache_namespace='app').recordsTotal == 40
    client.count_answer['count'] = 41
    assert cached.fetch_sync(params, client, cache_namespace='app').recordsTotal == 40
    cache.clear()
    assert cached.fetch_sync(params, client, cache_namespace='app').recordsTotal == 41


# -- errors (PRD-E, issue #122) ---

ERROR_NAMES = ('id', 'name', 'age', 'born', 'active', 'secret', 'team')
errors = SearchTable(
    'docs',
    [
        IndexColumn('id', text='keyword'),
        IndexColumn('name'),
        IndexColumn('age', type='number', number='integer'),
        Column('born', type='date'),
        Column('active', type='boolean'),
        Column('secret', searchable=False),
        Column('team', orderable=False),
    ],
    unique_key='id',
)

#: The statements of PRD-E4 that hold on every backend and whose answer depends on how OpenSearch describes a column
#: (its type, and a number, date or boolean column searched), each with the request it states and its code. The
#: texts, and the statements no description changes, are asserted once, in tests/test_sql.py (the convention of
#: SPEC-E4); on OpenSearch the bounds of PRD-F38 are refused in the tests of those bounds above.
USER_ERRORS = [
    ('SPEC-E4.6', ERROR_NAMES, criterion('age', '=', 'abc'), 'invalid_number'),
    ('SPEC-E4.7', ERROR_NAMES, criterion('born', '=', '15/07/1980'), 'invalid_date'),
    ('SPEC-E4.8', ERROR_NAMES, criterion('born', 'contains', '1980-13'), 'invalid_date'),
    ('SPEC-E4.8', ERROR_NAMES, criterion('born', 'contains', '1980-02-30'), 'invalid_date'),
    ('SPEC-E4.10', ERROR_NAMES, criterion('born', '>', '9999-12-31'), 'invalid_date'),
    ('SPEC-E4.15', ('active',), {'search': {'value': 'x'}}, 'invalid_filter'),
    (
        'SPEC-E4.19',
        ERROR_NAMES,
        {'column_search': {'age': {'value': 'abc', 'multi_values': ['x']}}},
        'invalid_filter',
    ),
    ('SPEC-E4.20', ERROR_NAMES, criterion('name', '<', 'm'), 'invalid_filter'),
    ('SPEC-E4.20', ERROR_NAMES, criterion('age', 'contains', '3'), 'invalid_filter'),
    ('SPEC-E4.20', ERROR_NAMES, criterion('born', 'starts', '19'), 'invalid_filter'),
    ('SPEC-E4.20', ERROR_NAMES, criterion('active', '<', '1'), 'invalid_filter'),
    ('SPEC-E4.22', ERROR_NAMES, criterion('active', '=', 'yes'), 'invalid_filter'),
    ('SPEC-E4.25', ERROR_NAMES, {'column_search': {'age': {'multi_values': ['31', 'abc']}}}, 'invalid_number'),
    ('SPEC-E4.25', ERROR_NAMES, criterion('age', 'between', '1', 'abc'), 'invalid_number'),
    (
        'SPEC-E4.27',
        ERROR_NAMES,
        {'column_search': {'born': {'multi_values': ['1980-07-15', '2024-13-01']}}},
        'invalid_date',
    ),
    ('SPEC-E4.27', ERROR_NAMES, criterion('born', 'between', '2024-01-01', 'abc'), 'invalid_date'),
    # The bounds of PRD-F14 refused on OpenSearch: the rest of the bounds table is in tests/test_sql.py
    ('SPEC-E4.30', ERROR_NAMES, {'search': {'value': 'x' * 256}}, 'value_too_long'),
    ('SPEC-E4.30', ERROR_NAMES, {'column_search': {'name': {'value': 'x' * 256}}}, 'value_too_long'),
    ('SPEC-E4.30', ERROR_NAMES, criterion('name', '=', 'x' * 256), 'value_too_long'),
    ('SPEC-E4.30', ERROR_NAMES, {'search': {'value': ' '.join('w' * 17)}}, 'too_many_words'),
    (
        'SPEC-E4.34',  # with a list on the number column `age`, which OpenSearch reads where the body is built
        ERROR_NAMES,
        {
            'column_search': {
                'name': {'multi_values': exact_values(256, 'Ann')},
                'team': {'multi_values': exact_values(256, 'red')},
                'age': {'multi_values': ['31']},
            }
        },
        'invalid_filter',
    ),
]


@pytest.mark.parametrize(
    ('spec', 'names', 'body', 'code'), USER_ERRORS, ids=[f'{case[0]}-{index}' for index, case in enumerate(USER_ERRORS)]
)
def test_every_user_error_of_the_specs_has_its_code_on_opensearch_and_sends_nothing(
    spec: str, names: tuple[str, ...], body: dict[str, Any], code: str
):
    """SPEC-E4.6, SPEC-E4.7, SPEC-E4.8, SPEC-E4.10, SPEC-E4.15, SPEC-E4.19, SPEC-E4.20, SPEC-E4.22, SPEC-E4.25,
    SPEC-E4.27, SPEC-E4.30 and SPEC-E4.34 (the `spec` of each case), SPEC-E2.1: the statements tagged [all] answer on
    OpenSearch the code they answer on SQL, and no mistake reaches the cluster, as a search or as a count
    (SPEC-E7.2). The text of each is asserted in tests/test_sql.py, once."""
    client = Client()
    assert refused(errors.fetch_sync(request(*names, **body), client), code)
    assert (client.searches, client.counts) == ([], [])


@pytest.mark.parametrize('entry', ['a\x01', 'x' * 256], ids=['control-character', 'too-long'])
def test_a_global_search_list_is_refused_without_its_entries_being_read_on_opensearch(entry: str):
    """SPEC-F40.2: the list on the global search is a form PRD-F40 refuses, so it answers `invalid_filter`, and sends
    nothing, though its entry holds a control character or is too long. Catches the entries of a refused global list
    being read first, so that `invalid_character` or `value_too_long` of step 1 answers instead."""
    client = Client()
    refused(errors.fetch_sync(request(*ERROR_NAMES, search={'value': '', 'multi_values': [entry]}), client))
    assert (client.searches, client.counts) == ([], [])


def test_a_global_search_list_is_not_counted_against_the_bounds_on_lists_on_opensearch():
    """SPEC-F40.3: a global list of 600 entries is over PRD-F38's 256 per list and 512 per request, but its entries are
    neither read nor counted (PRD-F40), so the number mistake of step 2 beside it answers, and alone it answers its own
    refusal; nothing is sent. Catches the global list counted against PRD-F38's bounds, which answers `invalid_filter`
    of step 1 instead."""
    search = {'value': '', 'multi_values': ['red'] * 600}
    client = Client()
    body = request(*ERROR_NAMES, search=search, **criterion('age', '=', 'abc'))
    refused(errors.fetch_sync(body, client), 'invalid_number')
    refused(errors.fetch_sync(request(*ERROR_NAMES, search=search), client))
    assert (client.searches, client.counts) == ([], [])


@pytest.mark.parametrize(
    ('searched', 'body', 'code'),
    [
        (errors, criterion('age', '=', 'abc'), 'invalid_number'),  # found by the plan
        (errors, {'column_search': {'age': {'multi_values': ['7', 'x']}}}, 'invalid_number'),  # found by the build
        (bounded(3), {'start': 4, 'length': 3}, 'page_out_of_range'),
    ],
    ids=['plan', 'build', 'page'],
)
def test_a_user_error_never_sends_a_page_search_and_only_a_refused_page_sends_counts(
    searched: SearchTable, body: dict[str, Any], code: str
):
    """SPEC-E7.2: the mistake is found before the page is searched; the one that needs a valid count sends the counts of
    PRD-C11 and nothing else."""
    names = ERROR_NAMES if searched is errors else NAMES
    client = Counting(total=40, filtered=7)
    refused(searched.fetch_sync(request(*names, **body), client), code)
    assert client.searches == []
    assert bool(client.counts) == (code == 'page_out_of_range')


class DatesAsText(Client):
    """A cluster whose date field is mapped as `keyword`, which refuses a sort with a `numeric_type`."""

    def search(self, *, index: str, body: Mapping[str, Any]) -> Mapping[str, Any]:
        answer = super().search(index=index, body=body)
        if any('numeric_type' in placed for entry in body['sort'] for placed in entry.values()):
            told = '[numeric_type] option cannot be set on a non-numeric field, got keyword'
            raise RequestError(400, 'search_phase_execution_exception', {'error': {'root_cause': [{'reason': told}]}})
        return answer


class AsyncDatesAsText(DatesAsText):
    async def search(self, *, index: str, body: Mapping[str, Any]) -> Mapping[str, Any]:  # type: ignore[override]
        return DatesAsText.search(self, index=index, body=body)

    async def count(self, *, index: str, body: Mapping[str, Any]) -> Mapping[str, Any]:  # type: ignore[override]
        return DatesAsText.count(self, index=index, body=body)


@pytest.mark.parametrize('through', ['sync', 'async'])
async def test_dates_held_as_text_are_sorted_without_a_numeric_type(through: str):
    """PRD-O2: the same search is sent again without the `numeric_type` alone. Catches the refusal raised, and a part of
    the search lost on the way."""
    client: Any = AsyncDatesAsText(total=3) if through == 'async' else DatesAsText(total=3)
    params = request('id', 'created', order=[{'column': 1, 'dir': 'desc'}])
    answer = await table.fetch(params, client) if through == 'async' else table.fetch_sync(params, client)
    assert answer.recordsFiltered == 3
    first, second = client.searches[:2]
    assert first['sort'][0]['created'].pop('numeric_type') == 'date'
    assert second == first


@pytest.mark.parametrize(
    ('status', 'reason'), [(400, 'failed to parse'), (500, '[numeric_type] option cannot be set on this shard')]
)
def test_another_failure_of_a_search_sorted_by_a_date_is_raised_at_once(status: int, reason: str):
    """PRD-O2: catches each failure of the cluster answered with a second search."""
    asked: list[Any] = []

    def fails(**given: Any) -> Any:
        asked.append(given)
        raise TransportError(status, 'search_phase_execution_exception', {'error': {'reason': reason}})

    client: Any = Client(total=3)
    client.search = fails
    with pytest.raises(TransportError):
        table.fetch_sync(request('id', 'created', order=[{'column': 1, 'dir': 'desc'}]), client)
    assert len(asked) == 1


@pytest.mark.parametrize('through', ['sync', 'async'])
async def test_a_search_the_cluster_finds_too_large_is_the_users_mistake(through: str):
    """PRD-C17, PRD-E2: OpenSearch counts more clauses than the budget does (two for a word on a text+keyword column)
    and answers a request within it with a 400, by the reason it was MEASURED to give. Catches it raised, which the
    user sees as a failure of the server. Any other 400 raises."""

    def fails(reason: str, status: int = 400) -> Any:
        error = TransportError(
            status, 'search_phase_execution_exception', {'error': {'root_cause': [{'reason': reason}]}}
        )

        async def later(**_kw: Any) -> Any:
            raise error

        def now(**_kw: Any) -> Any:
            raise error

        client: Any = AsyncClient() if through == 'async' else Client()
        client.search = later if through == 'async' else now
        return client

    async def fetched(client: Any) -> DTResponse:
        params = request('title', search={'value': 'ann'})
        return await table.fetch(params, client) if through == 'async' else table.fetch_sync(params, client)

    reason = 'Query contains too many nested clauses; maxClauseCount is set to 1024'
    told = refused(await fetched(fails(reason)), 'request_too_large')
    assert refused(await fetched(fails(reason, status=500)), 'request_too_large') == told  # OpenSearch 2.19
    assert refused(await fetched(fails('maxClauseCount is set to 1024')), 'request_too_large') == told  # Lucene's own
    assert 'more conditions than the search cluster takes' in told  # not the library's own number, which it is within
    with pytest.raises(TransportError):
        await fetched(fails('failed to parse'))
    with pytest.raises(TransportError):
        await fetched(fails('the query cache holds a maxClauseCount that it cannot read', status=500))


def test_a_day_a_nanosecond_field_cannot_hold_is_the_users_mistake_only_where_the_user_asked_for_it():
    """PRD-F24, PRD-E2: a `date_nanos` field holds 1970 to 2262, and the engine refuses a filter of another day with a
    400, by the reason it was MEASURED to give. Catches it raised, which the user sees as a failure of the server, and
    the 400 of a day in the app's own limit told to the user."""
    before = 'date[1969-12-31T00:00:00Z] is before the epoch in 1970 and cannot be stored in nanosecond resolution'

    def fails(**_kw: Any) -> Any:
        raise TransportError(400, 'search_phase_execution_exception', {'error': {'root_cause': [{'reason': before}]}})

    client: Any = Client()
    client.search = fails
    asked = request('created', **criterion('created', '=', '1969-12-31'))
    told = refused(table.fetch_sync(asked, client), 'invalid_date')
    assert '1970-01-01 to 2262-04-10' in told
    assert '1969' not in told
    limit = {'range': {'created': {'gte': '1969-12-31'}}}
    for params in (request('created'), request('created', **criterion('created', '=', '2024-03-05'))):
        with pytest.raises(TransportError):
            table.fetch_sync(params, client, scope=limit)
    before = 'the cluster failed for a reason that names no day'
    with pytest.raises(TransportError):  # the text a user searched for is not taken for a day the engine named
        table.fetch_sync(request('title', **criterion('title', '=', 'None')), client)


class Unreachable(Client):
    """A cluster the transport cannot reach, for the one call it is asked to fail."""

    def __init__(self, fails: str):
        super().__init__()
        self.fails = fails

    def check(self, call: str) -> None:
        if call == self.fails:
            raise NoConnection('N/A', 'Connection refused', OSError('refused'))

    def search(self, *, index: str, body: Mapping[str, Any]) -> Mapping[str, Any]:
        self.check('search')
        return super().search(index=index, body=body)

    def count(self, *, index: str, body: Mapping[str, Any]) -> Mapping[str, Any]:
        self.check('count')
        return super().count(index=index, body=body)


class AsyncUnreachable(Unreachable):
    async def search(self, *, index: str, body: Mapping[str, Any]) -> Mapping[str, Any]:  # type: ignore[override]
        return Unreachable.search(self, index=index, body=body)

    async def count(self, *, index: str, body: Mapping[str, Any]) -> Mapping[str, Any]:  # type: ignore[override]
        return Unreachable.count(self, index=index, body=body)


@pytest.mark.parametrize('fails', ['search', 'count'])
def test_a_transport_error_raises_through_the_sync_fetch(fails: str):
    """SPEC-E8.3: the request filters, so both calls run; whichever fails reaches the caller, never an empty page."""
    with pytest.raises(NoConnection):
        table.fetch_sync(request(*NAMES, search={'value': 'x'}), Unreachable(fails))


@pytest.mark.parametrize('fails', ['search', 'count'])
async def test_a_transport_error_raises_through_the_async_fetch(fails: str):
    """SPEC-E8.3 through `fetch`."""
    with pytest.raises(NoConnection):
        await table.fetch(request(*NAMES, search={'value': 'x'}), AsyncUnreachable(fails))


def test_an_exception_of_a_search_value_hook_propagates_unchanged():
    """SPEC-E8.4: a hook is the caller's code, so its failure is the caller's to see; answered as `invalid_filter`
    it would send the user to fix a filter that was right."""
    failure = ValueError('the hook failed')

    def fail(_: str) -> str:
        raise failure

    hooked = SearchTable(
        'docs', [IndexColumn('id', text='keyword'), Column('secret', search_value=fail)], unique_key='id'
    )
    client = Client()
    with pytest.raises(ValueError, match='the hook failed') as raised:
        hooked.fetch_sync(request('id', 'secret', column_search={'secret': {'value': 'x'}}), client)
    assert raised.value is failure
    assert client.searches == []


@pytest.mark.parametrize('hook', ['shape', 'row_id', 'row_data'])
def test_an_exception_of_a_row_hook_propagates_unchanged(hook: str):
    """SPEC-E8.4: each of the three row hooks, over a row that was found."""
    failure = ValueError('the hook failed')

    def fail(_: Any) -> Any:
        raise failure

    hooked = SearchTable('docs', COLUMNS, unique_key='id', row_hooks=RowHooks(**{hook: fail}))
    with pytest.raises(ValueError, match='the hook failed') as raised:
        hooked.fetch_sync(request(*NAMES), Client(hits=[{'_source': {'id': 'a'}}]))
    assert raised.value is failure


def logged(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    """What the library logged, after checking that it is all of the logger `datatables_backend` (SPEC-E12.1)."""
    assert all(record.name == 'datatables_backend' for record in caplog.records)
    return caplog.records


def test_a_total_taken_from_a_partial_count_is_never_kept():
    """SPEC-E9.5: the count answered by some of the shards raises; the next complete one counts again, so the cache
    held nothing of the partial one."""
    client = Client(total=3, count=40)
    cached = SearchTable('docs', COLUMNS, unique_key='id', total_cache=TotalCache(3600))
    params = request(*NAMES, search={'value': 'x'})
    client.count_answer = {'count': 12, '_shards': PARTIAL}
    with pytest.raises(PartialResultError):
        cached.fetch_sync(params, client, cache_namespace='app')
    client.count_answer = {'count': 40, '_shards': SHARDS}
    assert cached.fetch_sync(params, client, cache_namespace='app').recordsTotal == 40
    assert len(client.counts) == 2


def test_a_total_taken_from_a_partial_search_is_never_kept():
    """SPEC-E9.5: an unfiltered search's own count is the total, which the cache would keep; from a partial answer it
    must not, so the filtered request after it counts."""
    client = Client(total=3, count=40, _shards=PARTIAL)
    cached = SearchTable('docs', COLUMNS, unique_key='id', total_cache=TotalCache(3600))
    with pytest.raises(PartialResultError):
        cached.fetch_sync(request(*NAMES), client, cache_namespace='app')
    client.answer['_shards'] = SHARDS
    assert cached.fetch_sync(request(*NAMES, search={'value': 'x'}), client, cache_namespace='app').recordsTotal == 40
    assert len(client.counts) == 1


@pytest.mark.parametrize(
    ('answer', 'timed_out', 'shards'),
    [
        ({'_shards': PARTIAL}, False, (2, 1, 1)),
        ({'timed_out': True}, True, (2, 2, 0)),
        ({'_shards': PARTIAL, 'timed_out': 1}, False, (2, 1, 1)),
    ],
    ids=['a-shard-failed', 'timed-out', 'a-shard-failed-timed-out-no-boolean'],
)
@pytest.mark.parametrize('through', ['search', 'count', 'async-search'])
async def test_a_partial_answer_is_logged_once_at_error_naming_the_index_and_the_shard_counts(
    caplog: pytest.LogCaptureFixture,
    answer: dict[str, Any],
    timed_out: bool,
    shards: tuple[int, int, int],
    through: str,
):
    """SPEC-E14.1: one record, with the counts and no value: the search text and the document's text are marked, and
    neither is anywhere in a record. The count answer is checked as the search answer is."""
    hit = {'_id': 'a', '_source': {'id': 'a', 'title': 'MARKER_HIT'}}
    client = AsyncClient(hits=[hit]) if through == 'async-search' else Client(hits=[hit])
    if through == 'count':
        client.count_answer = (
            {'count': 1, **answer} if '_shards' in answer else {'count': 1, '_shards': SHARDS, **answer}
        )
    else:
        client.answer.update(answer)
    params = request(*NAMES, search={'value': 'MARKER_SEARCH'})
    with caplog.at_level(logging.DEBUG), pytest.raises(PartialResultError):
        if through == 'async-search':
            await table.fetch(params, cast('AsyncClient', client))
        else:
            table.fetch_sync(params, client)
    (record,) = logged(caplog)
    assert (record.levelname, record.msg) == ('ERROR', 'opensearch_answer_partial')
    assert (record.__dict__['index'], record.__dict__['timed_out']) == ('docs', timed_out)
    assert (
        record.__dict__['shards_total'],
        record.__dict__['shards_successful'],
        record.__dict__['shards_failed'],
    ) == shards
    assert 'MARKER' not in repr(vars(record))
    assert 'MARKER' not in record.getMessage()


def broken(**answer: Any) -> Client:
    client = Client()
    client.answer.update(answer)
    return client


@pytest.mark.parametrize(
    ('client', 'unreadable'),
    [
        (lambda: broken(_shards=None), ['_shards']),
        (lambda: broken(_shards={'total': 'MARKER_TOTAL', 'successful': 2, 'failed': 0}), ['_shards.total']),
        (lambda: broken(_shards={'total': -1, 'successful': 0, 'failed': 0}), ['_shards.total']),
        (lambda: broken(timed_out='MARKER_TIMED'), ['timed_out']),
        (lambda: broken(timed_out=1), ['timed_out']),
    ],
    ids=['no-shards', 'total-not-an-integer', 'total-below-0', 'timed-out-not-a-boolean', 'timed-out-1'],
)
def test_an_unreadable_answer_raises_and_is_logged_once_naming_the_fields_never_their_values(
    caplog: pytest.LogCaptureFixture, client: Callable[[], Client], unreadable: list[str]
):
    """SPEC-E9.2 (the first two cases), SPEC-E14.2: the record names the fields it could not read and holds neither
    their values nor the search text."""
    with caplog.at_level(logging.DEBUG), pytest.raises(PartialResultError):
        table.fetch_sync(request(*NAMES, search={'value': 'MARKER_SEARCH'}), client())
    (record,) = logged(caplog)
    assert (record.levelname, record.msg) == ('ERROR', 'opensearch_answer_unverifiable')
    assert (record.__dict__['index'], record.__dict__['unreadable']) == ('docs', unreadable)
    assert 'MARKER' not in repr(vars(record))


def test_an_answer_with_no_shards_key_at_all_raises_too():
    """SPEC-E9.2: the key absent, not only null."""
    client = Client()
    del client.answer['_shards']
    with pytest.raises(PartialResultError):
        table.fetch_sync(request(*NAMES), client)


# -- filters that are not search: categorical values, regex refusals, the tree beside the searches (issue #62) ---

REGEX_FORMS = ['^a|b$', 'a.b', 'a*', '(a)', '[ab]', 'a{2}', r'\d', r'\w', r'\n', 'a+', 'a?', '^(a|b)']  # SPEC-F18.1


def clauses_of(**body: Any) -> list[dict[str, Any]]:
    client = Client()
    assert table.fetch_sync(request(*NAMES, **body), client).error is None
    return query(client)


@pytest.mark.parametrize(
    'search',
    [{'value': '', 'regex': True}, {'value': '', 'multi_values': []}],
    ids=['categorical', 'empty-list'],
)
def test_an_empty_categorical_filter_or_list_adds_no_clause(search: dict[str, Any]):
    """SPEC-F16.4, SPEC-F20.3: the request without the filter sends the same search, and an idle search is not
    counted: 65 columns that hold one are answered (PRD-F38 counts the searches that hold a value)."""
    assert clauses_of(column_search={'title': search}) == clauses_of() == []
    many = table.fetch_sync(request(*(('title',) * 65), column_search={'title': search}), Client())
    assert many.error is None


@pytest.mark.parametrize('pattern', REGEX_FORMS)
def test_a_regex_that_is_no_categorical_filter_is_refused_and_nothing_is_sent(pattern: str):
    """SPEC-F18.1: each form the statement names."""
    client = Client()
    refused(table.fetch_sync(request(*NAMES, column_search={'title': {'value': pattern, 'regex': True}}), client))
    assert (client.searches, client.counts) == ([], [])


def test_a_long_regex_that_is_no_categorical_filter_is_refused_as_a_regex_and_nothing_is_sent():
    """SPEC-F14.6: PRD-F14 measures a categorical alternative after unescaping, not the raw pattern; a long
    non-categorical regex measured as raw text answers `value_too_long` instead. PRD-F15 has no such clause: a
    control character in a regex column search stops being found if the regex is refused first as a form."""
    client = Client()
    search = {'value': 'a.' + 'x' * 256, 'regex': True}
    refused(table.fetch_sync(request(*NAMES, column_search={'title': search}), client))
    search = {'value': 'a.\x01', 'regex': True}
    refused(table.fetch_sync(request(*NAMES, column_search={'title': search}), client), 'invalid_character')
    assert (client.searches, client.counts) == ([], [])


@pytest.mark.parametrize('value', ['red', '^(red)$'])
def test_a_regex_global_search_with_a_word_is_refused_and_nothing_is_sent(value: str):
    """SPEC-F18.2."""
    client = Client()
    refused(table.fetch_sync(request(*NAMES, search={'value': value, 'regex': True}), client))
    assert (client.searches, client.counts) == ([], [])


@pytest.mark.parametrize('value', ['', '   ', '"'])
def test_a_regex_global_search_with_no_word_adds_no_clause(value: str):
    """SPEC-F18.3: PRD-F6 reduces these to nothing, so the flag has nothing to refuse."""
    assert clauses_of(search={'value': value, 'regex': True}) == clauses_of() == []


@pytest.mark.parametrize('text', ['nan', 'NaN', 'inf', '-inf', 'Infinity'])
def test_a_non_finite_number_is_refused_and_nothing_is_sent(text: str):
    """SPEC-F25.9: Python's `float` reads each as a number, and no field holds one."""
    client = Client()
    refused(table.fetch_sync(request(*NAMES, **criterion('pages', '=', text)), client), 'invalid_number')
    assert (client.searches, client.counts) == ([], [])


def test_the_searchbuilder_tree_is_one_more_clause_beside_the_searches():
    """SPEC-F12.3: the column search and the tree each send their clause alone, and together both, in the one `must`
    that ANDs them, the OR group included."""
    column = {'column_search': {'title': {'value': 'apple'}}}
    group = {
        'searchBuilder': {
            'logic': 'OR',
            'criteria': [
                {'condition': '=', 'origData': 'pages', 'value': ['12']},
                {'condition': 'null', 'origData': 'pages', 'value': []},
            ],
        }
    }
    for tree in (criterion('pages', '=', '12'), group):
        assert clauses_of(**column, **tree) == [*clauses_of(**column), *clauses_of(**tree)]


def test_a_column_the_request_marks_unsearchable_is_left_out_of_the_global_search_only():
    """SPEC-F41.3: the table declares `title` searchable, so the request's flag keeps it out of the global search
    and out of nothing else."""
    flags = {'title': {'searchable': False}}
    assert 'title' not in json.dumps(clauses_of(search={'value': 'apple'}, flags=flags))
    assert 'title' in json.dumps(clauses_of(search={'value': 'apple'}))
    column = {'column_search': {'title': {'value': 'apple'}}}
    assert clauses_of(**column, flags=flags) == clauses_of(**column) != []


@pytest.mark.parametrize('search', [{'value': 'x'}, {'multi_values': ['x']}])
def test_a_filter_with_a_value_on_an_undeclared_column_is_refused_and_an_empty_one_is_not(search: dict[str, Any]):
    """SPEC-F41.4: nothing is sent for the refusal, and an empty list is no filter (PRD-D6)."""
    names = (*NAMES, 'extra')
    client = Client()
    refused(table.fetch_sync(request(*names, column_search={'extra': search}), client))
    assert (client.searches, client.counts) == ([], [])
    assert table.fetch_sync(request(*names, column_search={'extra': {'multi_values': []}}), client).error is None
    assert query(client) == []


def _sorted_clauses(clauses: list[dict[str, Any]]) -> list[str]:
    """The clauses of a request, in an order that does not matter (they are ANDed)."""
    return sorted(json.dumps(clause, sort_keys=True) for clause in clauses)


def test_a_fixed_search_is_the_global_search_of_its_text_and_a_group_one_over_its_columns():
    """SPEC-F46.12, SPEC-F46.2, SPEC-F46.4: the body of a `search[fixed]` term is that of the global search with the
    same text, beside the global search's own clauses; a group over `title` and `body` sends that of a global search
    over only those two (the request's flag leaves `id` and `author` out of it, SPEC-F41.3). The live module pins the
    rows of the equivalent bodies."""
    apple = clauses_of(search={'value': 'apple'})
    assert apple != []
    assert clauses_of(search={'value': '', 'fixed': [{'name': 'f', 'term': 'apple'}]}) == apple
    both = clauses_of(search={'value': 'green', 'fixed': [{'name': 'f', 'term': 'apple'}]})
    assert _sorted_clauses(both) == _sorted_clauses([*clauses_of(search={'value': 'green'}), *apple])
    only_two = {'id': {'searchable': False}, 'author': {'searchable': False}}
    two_columns = clauses_of(search={'value': 'apple'}, flags=only_two)
    assert two_columns != apple
    for kind in ('groups', 'groupsFixed'):
        entry = {'columns': [1, 2], 'term': 'apple', **({'name': 'g'} if kind == 'groupsFixed' else {})}
        assert clauses_of(search={'value': '', kind: [entry]}) == two_columns
    # A column listed twice is searched once: else its clauses, and its count in the budget (SPEC-F46.7), double
    twice = clauses_of(search={'value': '', 'groups': [{'columns': [1, 2, 1], 'term': 'apple'}]})
    assert twice == two_columns


def test_a_fixed_search_of_a_column_is_that_columns_search():
    """SPEC-F46.3, SPEC-F2.1: the body of a `columns[1][search][fixed]` term is that of a column search with the same
    text (the live module pins its rows), and with a column search beside it both are sent."""
    plain = clauses_of(column_search={'title': {'value': 'apple'}})
    assert plain != []
    fixed = {'fixed': [{'name': 'f', 'term': 'apple'}]}
    assert clauses_of(column_search={'title': fixed}) == plain
    beside = clauses_of(column_search={'title': fixed, 'author': {'value': 'ann'}})
    assert _sorted_clauses(beside) == _sorted_clauses([*plain, *clauses_of(column_search={'author': {'value': 'ann'}})])


#: A column search with `regex` false whose text PRD-F6 reduces to no word
NO_WORD = ['   ', '"', '""', '"""', '!""', '!', '!x']
unsearchable_title = SearchTable(
    'docs',
    [IndexColumn('id', text='keyword'), IndexColumn('title', searchable=False)],
    unique_key='id',
    base_filter={'term': {'published': True}},
)
#: Where a column search with a word is refused: the table, the request's columns, the searched one, its other fields
#: and what the search holds beside the text
REFUSING = {
    'undeclared': (table, ('id', 'extra'), 'extra', {}, {}),
    'nameless': (table, ('id', ''), '', {'': {'data': None}}, {}),
    'unsearchable': (unsearchable_title, ('id', 'title'), 'title', {}, {}),
    'beside multi_values': (table, NAMES, 'title', {}, {'multi_values': ['x']}),
}


@pytest.mark.parametrize('place', REFUSING)
@pytest.mark.parametrize(
    ('search', 'idle'), [*(({'value': text}, True) for text in NO_WORD), ({'value': '   ', 'regex': True}, False)]
)
def test_a_column_search_with_no_word_is_idle_where_a_word_would_be_refused(
    place: str, search: dict[str, Any], idle: bool
):
    """SPEC-F6.6: the text adds nothing, so the request sends what it sends without it (beside a list, the list
    alone); with `regex: true` spaces are a categorical value (SPEC-F6.4), refused before anything is sent."""
    source, names, name, flags, beside = REFUSING[place]

    def sent(text: dict[str, Any]) -> tuple[DTResponse, Client]:
        client = Client()
        params = request(*names, column_search={name: {**beside, **text}}, flags=flags)
        return source.fetch_sync(params, client), client

    (response, client), (_, without) = sent(search), sent({})
    if idle:
        assert response.error is None, response.error
        assert client.searches == without.searches
    else:
        refused(response)
        assert client.searches == []


@pytest.mark.parametrize('name', ['title', 'extra'])
@pytest.mark.parametrize('text', ['!\x01', '!\t'])
def test_a_column_search_with_no_word_but_a_control_character_is_refused(name: str, text: str):
    """SPEC-F6.6 with PRD-F15: the word is dropped, but the control character is refused first, on a declared column
    and on an undeclared one alike, and nothing is sent."""
    client = Client()
    params = request('id', 'title', 'extra', column_search={name: {'value': text}})
    refused(table.fetch_sync(params, client), 'invalid_character')
    assert client.searches == []


# -- typed filters: what a condition the type does not take, an unfinished criterion and a list of numbers send ---


@pytest.mark.parametrize(
    ('column', 'conditions', 'values'),
    [
        ('title', ('<', '<=', '>', '>=', 'between', '!between'), ['b', 'm']),  # SPEC-F27.1
        ('pages', ('contains', '!contains', 'starts', '!starts', 'ends', '!ends'), ['3']),  # SPEC-F27.2
        ('created', ('starts', 'ends', '!starts', '!ends'), ['19']),  # SPEC-F27.3, SPEC-F27.8
    ],
)
def test_a_condition_the_type_does_not_take_is_refused_and_nothing_is_sent(
    column: str, conditions: tuple[str, ...], values: list[str]
):
    """SPEC-F27.1, SPEC-F27.2, SPEC-F27.3, SPEC-F27.8: `between` reads two values, the others one."""
    for condition in conditions:
        client = Client()
        body = criterion(column, condition, *(values if 'between' in condition else values[:1]))
        refused(table.fetch_sync(request(*NAMES, **body), client))
        assert (client.searches, client.counts) == ([], [])


@pytest.mark.parametrize(
    'unfinished',
    [
        pytest.param({'condition': '=', 'value': ['Ann']}, id='no column'),
        pytest.param({'condition': '=', 'origData': '', 'data': '', 'value': ['Ann']}, id='empty column'),
    ],
)
def test_a_criterion_with_no_column_adds_nothing(unfinished: dict[str, Any]):
    """SPEC-F30.2: alone it sends no clause, and beside a finished criterion, in an AND group and in an OR group, the
    search is that criterion's alone."""
    finished = {'condition': '=', 'origData': 'title', 'value': ['Apple pie']}
    assert clauses_of(searchBuilder={'logic': 'AND', 'criteria': [unfinished]}) == []
    expected = clauses_of(searchBuilder={'logic': 'AND', 'criteria': [finished]})
    assert expected != []
    for logic in ('AND', 'OR'):
        assert clauses_of(searchBuilder={'logic': logic, 'criteria': [finished, unfinished]}) == expected, logic


# -- ColumnControl's per-column search and list (PRD-F45) --------------------------------------------------------------


def _clauses(**body: Any) -> list[dict[str, Any]]:
    """What a request adds to the base filter, as the cluster is sent it."""
    client = Client()
    response = table.fetch_sync(request(*NAMES, **body), client)
    assert response.error is None, response.error
    return query(client)


@pytest.mark.parametrize(
    ('column', 'logic', 'value', 'equivalent'),
    [
        ('title', 'equal', 'Apple pie', criterion('title', '=', 'Apple pie')),
        ('title', 'notEqual', 'Apple pie', criterion('title', '!=', 'Apple pie')),
        ('title', 'starts', 'App', criterion('title', 'starts', 'App')),
        ('title', 'ends', 'pie', criterion('title', 'ends', 'pie')),
        ('title', 'notContains', 'pie', criterion('title', '!contains', 'pie')),
        ('title', 'empty', '', criterion('title', 'null')),
        ('title', 'notEmpty', '', criterion('title', '!null')),
        ('pages', 'equal', '12', criterion('pages', '=', '12')),
        ('pages', 'greater', '12', criterion('pages', '>', '12')),
        ('pages', 'greaterOrEqual', '12', criterion('pages', '>=', '12')),
        ('pages', 'less', '12', criterion('pages', '<', '12')),
        ('pages', 'lessOrEqual', '12', criterion('pages', '<=', '12')),
        ('created', 'equal', '2026-07-15', criterion('created', '=', '2026-07-15')),
        ('created', 'greater', '2026-07-15', criterion('created', '>', '2026-07-15')),
        ('created', 'greaterOrEqual', '2026-07-15', criterion('created', '>=', '2026-07-15')),
        ('created', 'less', '2026-07-15', criterion('created', '<', '2026-07-15')),
        ('created', 'lessOrEqual', '2026-07-15', criterion('created', '<=', '2026-07-15')),
        ('title', 'contains', 'red fox', {'column_search': {'title': {'value': 'red fox'}}}),
        ('pages', 'contains', '12', {'column_search': {'pages': {'value': '12'}}}),
        ('created', 'contains', '2026-07', {'column_search': {'created': {'value': '2026-07'}}}),
    ],
)
def test_columncontrol_sends_what_the_equivalent_condition_or_column_search_sends(
    column: str, logic: str, value: str, equivalent: dict[str, Any]
):
    """SPEC-F45.2, SPEC-F45.3, SPEC-F45.4, SPEC-F45.13, SPEC-F45.16: each logic is answered with the query of the
    SearchBuilder condition it names, and `contains` with that of a column search, on a column of text, of numbers and
    of days."""
    expected = _clauses(**equivalent)
    assert expected != []
    assert _clauses(flags=columncontrol(column, logic, value)) == expected


@pytest.mark.parametrize(
    ('logic', 'value', 'mask', 'equivalent'),
    [
        ('equal', '2026-07-15', '', criterion('created', '=', '2026-07-15')),
        ('notEqual', '2026-07-15', '', criterion('created', '!=', '2026-07-15')),
        ('greater', '2026-07-15', '', criterion('created', '>', '2026-07-15')),
        ('less', '2026-07-15', '', criterion('created', '<', '2026-07-15')),
        ('empty', '', '', criterion('created', 'null')),
        ('notEmpty', '', '', criterion('created', '!null')),
        ('greater', '2026-07-15 10:30', 'YYYY-MM-DD hh:mm', criterion('created', '>', '2026-07-15')),
        ('equal', '2026-07-15', 'YYYY-MM-DD', criterion('created', '=', '2026-07-15')),
    ],
)
def test_columncontrol_date_control_sends_what_the_equivalent_condition_sends(
    logic: str, value: str, mask: str, equivalent: dict[str, Any]
):
    """SPEC-F45.17: with `type` `date` and a mask of a whole day, each logic sends the body of the SearchBuilder
    condition it names on whole days, a time after the day ignored (PRD-F21), as with `type` `text` (SPEC-F45.16)."""
    expected = _clauses(**equivalent)
    assert expected != []
    assert _clauses(flags=columncontrol('created', logic, value, type='date', mask=mask)) == expected


def test_columncontrol_date_control_value_that_is_no_day_is_invalid_date_with_nothing_sent():
    """SPEC-F45.17: a value with a zone, which the default control's free-text input lets a user type, is
    `invalid_date` here too, and the cluster is sent nothing. Catches the zone dropped (the day searched) or the value
    raised as a malformed request on OpenSearch."""
    client = Client()
    flags = columncontrol('created', 'equal', '2026-07-15T10:30:00Z', type='date', mask='')
    refused(table.fetch_sync(request(*NAMES, flags=flags), client), 'invalid_date')
    assert (client.searches, client.counts) == ([], [])


def test_a_columncontrol_list_sends_what_the_same_multi_values_send():
    """SPEC-F45.5: the list is the exact values of `multi_values` (PRD-F20), on text, on numbers and on days, and the
    empty entry means empty."""
    for column, values in (('title', ['Apple pie']), ('pages', ['12', '30']), ('created', ['2026-07-15'])):
        expected = _clauses(column_search={column: {'multi_values': values}})
        assert expected != []
        assert _clauses(flags=columncontrol_list(column, values)) == expected


def test_a_columncontrol_lists_empty_entry_also_finds_a_stored_empty_text_on_opensearch():
    """SPEC-F45.18: the empty entry of a ColumnControl list on a string column with a keyword field stands for the
    missing field and a stored `''` alike, as the list the library sends counts them (PRD-R8), so it also sends a term
    on `''`; a client's own `multi_values` `['']` stays the missing field only (SPEC-F20.2). Catches the list's Empty
    entry finding none of the documents with `''` it lists, and the rule leaking into `multi_values`."""
    listed = json.dumps(_clauses(flags=columncontrol_list('title', ['Apple pie', ''])))
    own = json.dumps(_clauses(column_search={'title': {'multi_values': ['Apple pie', '']}}))
    blank = json.dumps({'term': {'title.keyword': ''}})
    assert (blank in listed, blank in own) == (True, False)


def test_the_filters_of_one_column_are_three_clauses_and_none_replaces_another():
    """SPEC-F45.6: a plain search, a ColumnControl search and a ColumnControl list of one column are three clauses,
    none replacing another (PRD-F39 refuses a value beside a list inside one search, not across them)."""
    plain = _clauses(column_search={'title': {'value': 'apple'}})
    control = _clauses(flags=columncontrol('title', 'ends', 'pie'))
    listed = _clauses(column_search={'title': {'multi_values': ['Apple pie']}})
    flags = {'title': {'columnControl': {**columncontrol('title', 'ends', 'pie')['title']['columnControl']}}}
    flags['title']['columnControl']['list'] = {'0': 'Apple pie'}
    together = _clauses(column_search={'title': {'value': 'apple'}}, flags=flags)
    assert sorted(together, key=repr) == sorted([*plain, *control, *listed], key=repr)


def test_a_columncontrol_search_and_list_both_refused_are_answered_with_the_search_first():
    """SPEC-F45.6, PRD-E3: on analysed text `equal` is refused as a condition and a list as a list of exact values, both
    at step 4; the column's ColumnControl search is read before its ColumnControl list, so its message is the answer."""
    column = columncontrol('body', 'equal', 'red fox')['body']['columnControl']
    flags = {'body': {'columnControl': {**column, 'list': {'0': 'red fox'}}}}
    text = refused(table.fetch_sync(request(*NAMES, flags=flags), Client()))
    assert text.startswith('The condition "=" cannot be used on "body"')


@pytest.mark.parametrize('text', ['x', 'x' * 300])
def test_the_text_left_in_the_input_of_an_empty_search_is_not_sent(text: str):
    """SPEC-F45.7: `empty` and `notEmpty` carry no value: the clause is that of `null` and `!null`, whatever the
    input still holds, and a long text is no `value_too_long`."""
    assert _clauses(flags=columncontrol('title', 'empty', text)) == _clauses(**criterion('title', 'null'))
    assert _clauses(flags=columncontrol('title', 'notEmpty', text)) == _clauses(**criterion('title', '!null'))


@pytest.mark.parametrize('logic', ['equal', 'notEqual', 'starts', 'ends'])
def test_columncontrol_logics_that_need_a_whole_string_are_refused_on_analysed_text(logic: str):
    """SPEC-F45.8, SPEC-D19.1: `body` holds analysed text only; `contains`, `notContains`, `empty` and `notEmpty`
    are answered there and the others refused, before anything is sent; so is a list of values, except an empty one."""
    client = Client()
    refused(table.fetch_sync(request(*NAMES, flags=columncontrol('body', logic, 'red fox')), client))
    refused(table.fetch_sync(request(*NAMES, flags=columncontrol_list('body', ['red fox'])), client))
    assert (client.searches, client.counts) == ([], [])


@pytest.mark.parametrize(
    ('logic', 'equivalent'),
    [
        ('contains', {'column_search': {'body': {'value': 'red fox'}}}),
        ('notContains', criterion('body', '!contains', 'red fox')),
        ('empty', criterion('body', 'null')),
        ('notEmpty', criterion('body', '!null')),
    ],
)
def test_columncontrol_logics_answered_on_analysed_text_send_the_equivalent_body(
    logic: str, equivalent: dict[str, Any]
):
    """SPEC-F45.8, SPEC-D19.2: on `body`, analysed text only, `contains`, `notContains`, `empty` and `notEmpty` send what
    the column search or SearchBuilder condition they name sends, whose rows the live module pins (`!contains` on
    `body` in test_searchbuilder_conditions); a list holding only `""` sends that of the same `multi_values`."""
    expected = _clauses(**equivalent)
    assert expected != []
    assert _clauses(flags=columncontrol('body', logic, 'red fox')) == expected
    assert _clauses(flags=columncontrol_list('body', [''])) == _clauses(column_search={'body': {'multi_values': ['']}})


# -- the number kinds of an index column (PRD-D23, decision 011) ---

#: Each way a number reaches the query, as the keyword arguments of `request`.
PATHS: dict[str, Callable[[str], dict[str, Any]]] = {
    'equals': lambda text: criterion('n', '=', text),
    'not-equals': lambda text: criterion('n', '!=', text),
    'less': lambda text: criterion('n', '<', text),
    'less-or-equal': lambda text: criterion('n', '<=', text),
    'greater': lambda text: criterion('n', '>', text),
    'greater-or-equal': lambda text: criterion('n', '>=', text),
    'between': lambda text: criterion('n', 'between', text, text),
    'not-between': lambda text: criterion('n', '!between', text, text),
    'column-search': lambda text: {'column_search': {'n': {'value': text}}},
    'multi-values': lambda text: {'column_search': {'n': {'multi_values': [text, '7']}}},
    'columncontrol': lambda text: {'flags': columncontrol('n', 'equal', text)},
    'columncontrol-list': lambda text: {'flags': columncontrol_list('n', [text])},
}


def numbered(kind: NumberKind) -> SearchTable:
    column = IndexColumn('n', type='number', number=kind)
    return SearchTable('docs', [IndexColumn('id', text='keyword'), column], unique_key='id')


def asked(kind: NumberKind, **body: Any) -> tuple[DTResponse, Client]:
    client = Client()
    return numbered(kind).fetch_sync(request('id', 'n', **body), client), client


@pytest.mark.parametrize(('kind', 'last', 'first'), NUMBER_EDGES)
def test_a_number_is_refused_exactly_where_opensearch_refuses_it_for_the_declared_kind(
    kind: NumberKind, last: str, first: str
):
    """SPEC-D23.1: a value the field answers is sent; one it refuses is answered with `invalid_number` and nothing is
    sent. The edges are the measured ones (decision 011; `float`'s exact edge is the live test's); the
    `half_float-through-float` pair, measured in CI (runs 46091503895 for the 400 on 65519.999 and 46094665855 for the
    answer to 65519.99), straddles the edge rather than marking it; `byte` and `short` carry an integer's, since
    OpenSearch answers 128 on a byte."""
    response, client = asked(kind, **criterion('n', '=', last))
    assert response.error is None
    assert len(client.searches) == 1
    response, client = asked(kind, **criterion('n', '=', first))
    text = refused(response, 'invalid_number')
    assert (client.searches, client.counts) == ([], [])
    article = 'an' if kind in {'integer', 'unsigned_long'} else 'a'  # the user reads the text
    assert f' {article} {kind} field' in text
    assert KIND_BOUNDS[kind] in text


@pytest.mark.parametrize('path', PATHS)
@pytest.mark.parametrize(
    ('kind', 'last', 'first'),
    [number_edge('integer-high'), number_edge('half_float-high'), number_edge('unsigned_long-low')],
)
def test_every_way_a_number_reaches_the_query_is_checked(path: str, kind: NumberKind, last: str, first: str):
    """SPEC-D23.2: SearchBuilder conditions (a bound of a range, an equality, a negation), a column search, a
    `multi_values` list (OpenSearch's `terms`, which reads -1 on an `unsigned_long` as 2^64-1 and answers without an
    error) and both ColumnControl forms. The value the field answers goes through every one; the first it refuses is
    refused by every one."""
    response, client = asked(kind, **PATHS[path](last))
    assert response.error is None
    assert len(client.searches) == 1
    response, client = asked(kind, **PATHS[path](first))
    refused(response, 'invalid_number')
    assert client.searches == []


@pytest.mark.parametrize('kind', ['byte', 'short'])
@pytest.mark.parametrize('text', ['128', '40000', '-129'])
def test_a_byte_or_a_short_refuses_only_beyond_an_integer(kind: NumberKind, text: str):
    """SPEC-D23.3: OpenSearch answers 128 on a `byte` and 40000 on a `short` (`=` finds nothing, `<=` every row), so a
    refusal there would take away an answer the server gives."""
    response, client = asked(kind, **criterion('n', '<=', text))
    assert response.error is None
    assert len(client.searches) == 1


@pytest.mark.parametrize('kind', list(KIND_BOUNDS))
def test_the_refusal_never_holds_the_value(kind: NumberKind):
    """SPEC-D23.4: it names the field type and its range and the fix, never what the user sent."""
    value = '9' * 45 + '73'  # beyond every kind in KIND_BOUNDS (those that refuse), and no part of any bound
    text = refused(asked(kind, **criterion('n', '=', value))[0], 'invalid_number')
    assert value not in text
    assert 'within that range' in text


def test_a_value_past_a_fraction_that_rounds_to_the_edge_is_refused_as_it_is_sent():
    """SPEC-D23.5: a number with a point goes as a float, so 2^63 - 0.5 is the float 2^63, which OpenSearch refuses on a
    `long`, though the exact number is inside the range. The check is on what is sent."""
    refused(asked('long', **criterion('n', '=', '9223372036854775807.5'))[0], 'invalid_number')
    refused(asked('long', **criterion('n', '=', '9223372036854775806.5'))[0], 'invalid_number')
    assert asked('long', **criterion('n', '=', '9223372036854774784.5'))[0].error is None  # a float below 2^63


@pytest.mark.parametrize(
    'column',
    [Column('n', type='number'), IndexColumn('n', type='number')],
    ids=['column', 'index-column'],
)
def test_a_searchable_number_column_without_a_kind_is_a_schema_error_that_names_the_kinds(column: Column):
    """SPEC-D23.6: without a kind a number its field refuses would fail the request on the server (#264), so the table
    is not built; the message names the column, every kind and the fix."""
    with pytest.raises(SchemaError, match=r'"n".*number=.*mapping type') as raised:
        SearchTable('docs', [KEY, column], unique_key='id')
    assert all(kind in str(raised.value) for kind in get_args(NumberKind.__value__))


@pytest.mark.parametrize(
    'column',
    [
        Column('n', type='number', searchable=False),
        Column('_id', type='number'),
        Column('d', field='_id', type='number'),
    ],
    ids=['unsearchable', 'document-id', 'document-id-by-field'],
)
def test_a_number_column_no_filter_reaches_builds_without_a_kind(column: Column):
    """SPEC-D23.6: no number of a request reaches such a column, so it needs no kind (one would be refused, SPEC-D23.18)."""
    SearchTable('docs', [KEY, column], unique_key='id')


@pytest.mark.parametrize(
    ('kind', 'path', 'text'),
    [
        # the exact zero, where no `-1e-400` row stands for it: an integer kind
        ('long', 'equals', '-0.00'),
        # `-1e-400` covers each bound and a list (a `terms` list is built apart from a bound or a `term`), and its
        # equality is the `-2e-324` row and the two float kinds below
        *(
            ('double', path, '-1e-400')
            for path in ('less', 'less-or-equal', 'greater', 'greater-or-equal', 'multi-values')
        ),
        ('double', 'equals', '1e-400'),  # its double is 0.0, which goes as the integer `0` too, not as `0.0`
        # zero with a sign and an exponent past the limit of 16383: accepted, since zero has no fraction, and the plan
        # drops its sign, so this row pins the acceptance and not a signed zero of `_json`
        ('double', 'equals', '-0.0e-16384'),
        ('double', 'equals', '-2e-324'),  # below half of the smallest subnormal double, so its double is -0.0
        # a column that declares a float kind: its numbers could be converted apart from `_json`
        ('float', 'equals', '-1e-400'),
        ('half_float', 'equals', '-1e-400'),
    ],
)
def test_a_number_whose_double_is_zero_sends_the_body_of_zero(kind: NumberKind, path: str, text: str):
    """SPEC-F25.15: `-0.00` is the number zero, and `-1e-400` is not zero but its double is -0.0, which a `double` field
    keeps apart from 0.0 in a `term` and a `range`; PRD-F25 sends a number whose double is zero as `0`, so every such
    number is sent as `0`, in an equality, a bound and a list, on a column declared `double`, and
    `-1e-400` on a column declared `float` or `half_float`, where its double is the same -0.0 as `-0.00`'s. A `-0.00`
    row stays where no `-1e-400` row stands for it: `=` on a `long`, which shows the exact zero on an integer kind (one
    row, since every path reaches the kind in one place). The bodies are compared as JSON, since Python's -0.0 equals 0.
    It catches a number sent as the float -0.0, also one converted for a float kind apart from `_json` (a conversion
    that treats the exact zero right and `-1e-400` wrong fails the two `-1e-400` rows of the float kinds); the `1e-400`
    row pins that a double of 0.0 goes as the integer `0`, not as `0.0` (OpenSearch reads both the same). The
    `less-or-equal` row is not the `less` row again: a rule skipped for an inclusive upper bound alone passes the `less`
    row and fails this one, and the `greater` and `greater-or-equal` rows are the two lower bounds likewise."""
    zero, tiny = (asked(kind, **PATHS[path](value))[1].searches for value in ('0', text))
    assert len(zero) == 1
    assert json.dumps(tiny) == json.dumps(zero)


@pytest.mark.parametrize('text', ['-5e-324', '3e-324'])
def test_a_number_whose_double_is_not_zero_is_sent_as_that_double(text: str):
    """SPEC-F25.15: a subnormal double is not zero. `5e-324` is the smallest one and `3e-324` rounds up to it (`2e-324`,
    below half of it, would round to zero), so each is sent as the double it is, not as `0`. The negative row catches
    a rule for negatives alone, the positive row one for positives alone, and both a rule that sends `0` for every
    tiny number, subnormals included, or up to the smallest subnormal itself: no other test sends a subnormal."""
    sent = asked('double', **criterion('n', '=', text))[1].searches[0]['query']['bool']['must'][0]
    assert sent == {'term': {'n': float(text)}}


@pytest.mark.parametrize(('kind', 'text'), [('float', '-1e-50'), ('half_float', '-1e-10')])
def test_a_number_that_is_zero_only_in_the_format_of_a_float_field_is_sent_as_it_is(kind: NumberKind, text: str):
    """SPEC-F25.15: `-1e-50` is a nonzero double that a `float` field rounds to -0.0 in a `term` (`-1e-10` on a
    `half_float`), and the library sends it as it is, as a `double` column does, not as `0`: the field's own
    rounding gives the answers of docs/databases.md (the matrix of CI runs 46093159275 and 46093367670), the exact one
    for a tiny negative, where `0` would give the false one. It catches a rule that sends such a number as `0`; the
    live test of the same numbers, the positive ones too, pins what the field answers."""
    sent = asked(kind, **criterion('n', '=', text))[1].searches[0]['query']['bool']['must'][0]
    assert sent == {'term': {'n': float(text)}}


def test_the_floor_is_a_finite_double_and_at_most_255_characters_whatever_the_kind():
    """SPEC-D23.7: a number the plan reads holds at most 255 characters, so a double holds it; `1e400` is no finite
    double. Every number column has the floor, whatever its kind."""
    assert asked('double', **criterion('n', '=', '9' * 255))[1].searches
    refused(asked('double', **criterion('n', '=', '9' * 256))[0], 'value_too_long')
    refused(asked('double', **criterion('n', '=', '1e400'))[0], 'invalid_number')


def test_a_number_mistake_waits_for_an_earlier_step_of_the_plan_in_a_search_builder_too():
    """SPEC-D23.8: the SearchBuilder is built in one place with the column searches; a range mistake (step 3) found
    there must not be raised on the spot while the plan holds a date mistake (step 2) beside it."""
    columns = [Column('created', type='date'), IndexColumn('n', type='number', number='integer')]
    searched = SearchTable('docs', columns, unique_key='n')
    tree = {
        'searchBuilder': {
            'logic': 'AND',
            'criteria': [
                {'condition': '=', 'origData': 'created', 'value': ['xx']},
                {'condition': '=', 'origData': 'n', 'value': ['2147483648']},
            ],
        }
    }
    refused(searched.fetch_sync(request('created', 'n', **tree), Client()), 'invalid_date')


def test_within_step_3_the_last_day_comes_before_a_number_the_field_type_refuses():
    """SPEC-E3.13: 2147483648 is past an `integer` field (PRD-D23), and `> 9999-12-31` asks for a day after the last
    day every date column has; both are of step 3, and the day after the last day is answered in either order, with nothing
    sent. Catches step 3 answered in read order alone, which answers `invalid_number` when the number is read first."""
    searched = SearchTable(
        'docs', [Column('created', type='date'), IndexColumn('n', type='number', number='integer')], unique_key='n'
    )
    number = {'condition': '=', 'origData': 'n', 'value': ['2147483648']}
    day = {'condition': '>', 'origData': 'created', 'value': ['9999-12-31']}
    refused(
        searched.fetch_sync(request('created', 'n', searchBuilder={'criteria': [number]}), Client()), 'invalid_number'
    )
    for criteria in ([number, day], [day, number]):
        client = Client()
        refused(
            searched.fetch_sync(request('created', 'n', searchBuilder={'criteria': criteria}), client), 'invalid_date'
        )
        assert (client.searches, client.counts) == ([], [])


def test_a_number_that_is_not_finite_comes_before_the_last_day():
    """SPEC-E3.15: `1e999` is no number its column can read, a mistake of step 2, and `> 9999-12-31` asks for a day
    after the last day, a mistake of step 3, so the number is answered in either order, with nothing sent. Catches a non-finite number
    treated as a step-3 mistake, which answers `invalid_date` when the last day is read first."""
    searched = SearchTable(
        'docs', [Column('created', type='date'), IndexColumn('n', type='number', number='double')], unique_key='n'
    )
    number = {'condition': '=', 'origData': 'n', 'value': ['1e999']}
    day = {'condition': '>', 'origData': 'created', 'value': ['9999-12-31']}
    for criteria in ([number, day], [day, number]):
        client = Client()
        refused(
            searched.fetch_sync(request('created', 'n', searchBuilder={'criteria': criteria}), client), 'invalid_number'
        )
        assert (client.searches, client.counts) == ([], [])


@pytest.mark.parametrize(('value', 'answered'), [('1.0e-16383', True), ('1e-16384', False)])
def test_a_single_value_column_search_reads_the_16383_digit_limit_by_the_value(value: str, answered: bool):
    """SPEC-F25.16: the value of a column search on a number column goes through its own branch of the plan, not through
    a filter's. On SQL a number column's text is searched by words, so that branch is OpenSearch's alone
    (a number column it does not search for text) and has no SQL twin. It catches that branch not reading the number, or reading it without the
    limit, so that `1e-16384` reaches the server, and one that reads the limit from the spelling and refuses
    `1.0e-16383`."""
    client = Client()
    response = table.fetch_sync(request(*NAMES, column_search={'pages': {'value': value}}), client)
    if answered:
        assert response.error is None, response.error
    else:
        refused(response, 'invalid_number')
        assert (client.searches, client.counts) == ([], [])


def test_a_kind_on_a_column_that_is_no_number_column_is_a_schema_error_that_names_the_fix():
    """SPEC-D23.9: raised when the table is built; the message names the column and what to declare."""
    with pytest.raises(SchemaError, match=r'"title".*type="number"'):
        SearchTable('docs', [IndexColumn('id', text='keyword'), IndexColumn('title', number='long')], unique_key='id')
    with pytest.raises(SchemaError, match='"created"'):
        SearchTable(
            'docs',
            [IndexColumn('id', text='keyword'), IndexColumn('created', type='date', number='long')],
            unique_key='id',
        )


@pytest.mark.parametrize(
    ('column', 'written', 'accepted'),
    [
        pytest.param(
            lambda: IndexColumn('n', type='number', number=cast('Any', 'decimal')),
            "number='decimal'",
            'scaled_float',
            id='number',
        ),
        pytest.param(
            lambda: IndexColumn('n', text=cast('Any', 'Keyword')), "text='Keyword'", 'text+keyword', id='text'
        ),
        pytest.param(
            lambda: IndexColumn('n', type=cast('Any', ['number']), number='long'),
            "['number']",
            'boolean',
            id='type-with-number',
        ),
    ],
)
def test_a_kind_or_type_outside_its_literal_is_a_schema_error_that_names_what_was_written_and_the_accepted_ones(
    column: Callable[[], Column], written: str, accepted: str
):
    """SPEC-D23.10: the declaration is the integrator's mistake, found when the table is built. Without the check the
    table builds, and a filter that carries a number (a number kind) or any SearchBuilder condition (a type) fails with
    a `KeyError`, or a whole-string condition or an order is wrongly refused (a text kind). A misspelled
    type beside a kind (the list row) was refused as no number column, so the type is checked first. The message names
    the column, what was written and what is accepted, all declared by the server."""
    with pytest.raises(SchemaError) as raised:
        SearchTable('docs', [IndexColumn('id', text='keyword'), column()], unique_key='id')
    message = str(raised.value)
    assert '"n"' in message
    assert written in message
    assert accepted in message


@pytest.mark.parametrize(
    ('kind', 'text'),
    [
        ('double', '1e308'),  # the largest measured (decision 011); past it a bound mutant would refuse
        ('double', '-1e308'),
        pytest.param('double', '9' * 255, id='double-255-digits'),  # pins that a whole number goes as an int
        ('scaled_float', '1e300'),
        ('scaled_float', '-1e300'),
    ],
)
def test_a_double_or_a_scaled_float_kind_checks_a_number_as_a_double_and_sends_it(kind: NumberKind, text: str):
    """SPEC-D23.11: the field refuses no finite number, so the kind is checked by the floor alone and each number it
    lets through is sent as it is. Before, the table built and a filter that carries a number failed with a
    `KeyError`."""
    response, client = asked(kind, **criterion('n', '=', text))
    assert response.error is None
    sent = int(text) if text.isdigit() else float(text)  # a whole number goes as an int, any other as a float
    assert [client.searches[0]['query']] == [{'bool': {'must': [{'term': {'n': sent}}]}}]


def scaled(factor: float, **body: Any) -> tuple[DTResponse, Client]:
    client = Client()
    column = IndexColumn('n', type='number', number='scaled_float', scaling_factor=factor)
    table = SearchTable('docs', [IndexColumn('id', text='keyword'), column], unique_key='id')
    return table.fetch_sync(request('id', 'n', **body), client), client


@pytest.mark.parametrize('factor', [100, 0.5, 2.0**64])
def test_a_declared_scaling_factor_refuses_a_number_the_field_would_clamp(factor: float):
    """SPEC-D23.21: the field stores a number times its factor as a long and reads a query's number so too, clamping
    one whose scaled value passes 2^63 to the largest value it holds (MEASURED, decision 011). So the scaled value
    2^63 itself, which the largest stored value scales to, is sent, and the next double beyond it either way is
    `invalid_number`, as are 1e300 and -1e300, with nothing sent. The first two factors catch a factor applied the
    wrong way round, the third, whose edge is 0.5, a bound the text gives rounded to a whole number. A bound and a list
    reach the same check."""
    edge = 2.0**63 / factor
    for text in (repr(edge), repr(-edge), '0'):
        assert scaled(factor, **criterion('n', '=', text))[0].error is None
    for text in (repr(math.nextafter(edge, math.inf)), repr(-math.nextafter(edge, math.inf)), '1e300', '-1e300'):
        response, client = scaled(factor, **criterion('n', '=', text))
        reason = refused(response, 'invalid_number')
        assert f'scaling_factor {factor}' in reason
        assert f'between {-edge} and {edge}' in reason
        assert client.searches == []
    for body in (criterion('n', '>=', '1e300'), {'column_search': {'n': {'multi_values': ['1e300']}}}):
        refused(scaled(factor, **body)[0], 'invalid_number')


@pytest.mark.parametrize(
    ('column', 'message'),
    [
        (IndexColumn('n', type='number', number='double', scaling_factor=100), r'"n".*scaling_factor.*scaled_float'),
        (IndexColumn('n', scaling_factor=100), r'"n".*scaling_factor.*scaled_float'),
        *(
            (
                IndexColumn('n', type='number', number='scaled_float', scaling_factor=cast('Any', factor)),
                r'"n".*positive',
            )
            for factor in (0, -1, math.nan, math.inf, 10**400, True, '100')
        ),
    ],
)
def test_a_scaling_factor_is_a_positive_number_on_a_scaled_float_column_or_a_schema_error(
    column: IndexColumn, message: str
):
    """SPEC-D23.22: a factor on another kind would refuse by a rule the field does not have, and one that is no
    positive finite number would refuse every number or none; each is the server's mistake, found when the table is
    built. The largest finite number there is is one."""
    largest = IndexColumn('n', type='number', number='scaled_float', scaling_factor=sys.float_info.max)
    SearchTable('docs', [IndexColumn('id', text='keyword'), largest], unique_key='id')
    with pytest.raises(SchemaError, match=message):
        SearchTable('docs', [IndexColumn('id', text='keyword'), column], unique_key='id')


def test_a_text_that_is_not_declared_is_the_default_text_and_keyword_field():
    """SPEC-D23.12: `text=None` means not declared, and answers as an explicit `text+keyword` and as a plain `Column`
    do, so a column that says nothing about its string field is read as dynamic mapping makes it."""
    bodies = []
    for column in (IndexColumn('t', text=None), IndexColumn('t', text='text+keyword'), Column('t')):
        table = SearchTable('docs', [IndexColumn('id', text='keyword'), column], unique_key='id')
        client = Client()
        table.fetch_sync(request('id', 't', **criterion('t', '=', 'Ann')), client)
        bodies.append(client.searches[0])
    assert bodies[0] == bodies[1] == bodies[2]
    assert 't.keyword' in json.dumps(bodies[0])


@pytest.mark.parametrize(
    ('kind', 'text'),
    [('number', 'keyword'), ('date', 'text'), ('boolean', 'text+keyword')],  # each kind and each text once
)
def test_a_text_on_a_column_that_is_no_string_column_is_a_schema_error_that_names_the_fix(kind: str, text: Any):
    """SPEC-D23.13: a string field applies to a string column only; the integrator wrote the declaration for the wrong
    column. The default text is not declared (`None`), so an explicit `text+keyword` is refused too."""
    with pytest.raises(SchemaError, match=r'"n".*text.*not a string column') as raised:
        SearchTable(
            'docs',
            [IndexColumn('id', text='keyword'), IndexColumn('n', type=cast('Any', kind), text=text)],
            unique_key='id',
        )
    assert 'Drop text=' in str(raised.value)
    assert 'type="string"' in str(raised.value)


@pytest.mark.parametrize('hook', ['x', pytest.param('', id='falsy')])
def test_a_search_value_that_cannot_be_called_is_a_schema_error_that_names_the_column(hook: Any):
    """SPEC-D23.14: the table would build; the first request that compared a search value with the column raised
    `TypeError`, or, for a falsy value, silently compared the column by whole value. The message says to pass a
    function."""
    with pytest.raises(SchemaError, match=r'"n".*search_value.*callable') as raised:
        SearchTable('docs', [IndexColumn('id', text='keyword'), Column('n', search_value=hook)], unique_key='id')
    assert 'Pass a function' in str(raised.value)


@pytest.mark.parametrize(
    ('column', 'written', 'fix'),
    [
        pytest.param(lambda: Column(''), "name=''", 'Give it a non-empty name', id='name'),
        pytest.param(lambda: Column(cast('Any', None)), 'name=None', 'Give it a non-empty name', id='name-none'),
        pytest.param(lambda: Column('', field='src'), "name=''", 'Give it a non-empty name', id='name-with-field'),
        pytest.param(lambda: Column('x', field=''), "field=''", 'Drop field=', id='field'),
        pytest.param(lambda: Column(' \t'), r"name=' \t'", 'Give it a non-empty name', id='blank-name'),
        pytest.param(lambda: Column('x', field=' '), "field=' '", 'Drop field=', id='blank-field'),
        pytest.param(lambda: IndexColumn(cast('Any', 5)), 'name=5', 'string', id='number-name'),
        pytest.param(lambda: IndexColumn('x', field=cast('Any', 5)), 'field=5', 'string', id='number-field'),
        pytest.param(lambda: IndexColumn(cast('Any', b'x')), "name=b'x'", 'string', id='bytes-name'),
    ],
)
def test_an_empty_name_or_field_is_a_schema_error_that_says_what_was_written_and_what_to_do(
    column: Callable[[], Column], written: str, fix: str
):
    """SPEC-D23.15: an empty name (with no `field`) built a table that sent an empty field name, or a `null` one for
    `None`; an empty `field` was read as the name. A name or `field` that is no string raised `AttributeError` from the
    check of white space, and bytes, which have that method, built a table; each is told to give a string."""
    with pytest.raises(SchemaError) as raised:
        SearchTable('docs', [IndexColumn('id', text='keyword'), column()], unique_key='id')
    assert written in str(raised.value)
    assert fix in str(raised.value)


@pytest.mark.parametrize(
    ('field', 'flag', 'value', 'accepted'),
    [
        ('s', 'searchable', 'no', 'True or False'),
        ('s', 'orderable', 'yes', 'True, False or None'),
        ('s', 'fold_case', 0, 'True or False'),
        ('_id', 'searchable', 'no', 'True or False'),  # held unsearchable, which hid what was written
        ('_id', 'orderable', 'no', 'True, False or None'),  # was told it cannot be orderable
    ],
)
def test_a_flag_that_is_not_a_bool_is_a_schema_error_that_names_what_was_written(
    field: str, flag: str, value: Any, accepted: str
):
    """SPEC-D23.20: a dataclass field checks nothing at run time. `searchable='no'` built a searchable column, and
    `fold_case=0` one that silently compared by exact case."""
    column = IndexColumn('s', field=field, **{flag: value})
    with pytest.raises(SchemaError) as raised:
        SearchTable('docs', [IndexColumn('id', text='keyword'), column], unique_key='id')
    assert f'"s" declares {flag}={value!r}, which is not a bool' in str(raised.value)
    assert accepted in str(raised.value)


KEY = IndexColumn('id', text='keyword')


def test_a_search_value_on_an_unsearchable_column_is_a_schema_error_that_says_the_hook_never_runs():
    """SPEC-D23.16: no search reaches a column declared `searchable=False` (a column search and a criterion on it are
    refused, and the global search leaves it out), so the hook never runs; the table used to build and the hook looked
    as if it protected something."""
    with pytest.raises(SchemaError, match=r'"s".*search_value.*searchable=False.*never runs') as raised:
        SearchTable(
            'docs', [KEY, IndexColumn('s', text='keyword', searchable=False, search_value=str.upper)], unique_key='id'
        )
    assert 'Remove the hook, or declare the column searchable' in str(raised.value)


def test_a_search_value_on_the_document_id_does_not_tell_the_integrator_to_declare_it_searchable():
    """SPEC-D23.16: `searchable` is ignored on `_id`, so the only fix is to remove the hook."""
    with pytest.raises(SchemaError, match=r'"_id".*search_value.*document id.*never runs') as raised:
        SearchTable('docs', [KEY, IndexColumn('_id', search_value=str.upper)], unique_key='id')
    assert 'Remove the hook' in str(raised.value)
    assert 'searchable' not in str(raised.value)


def test_a_text_on_the_document_id_is_a_schema_error_that_says_to_drop_it():
    """SPEC-D23.17: the id is read from the hit, never searched and never ordered, so no string field is read for it."""
    with pytest.raises(SchemaError, match=r'"_id".*text=\'keyword\'.*document id') as raised:
        SearchTable('docs', [KEY, IndexColumn('_id', text='keyword')], unique_key='id')
    assert 'Drop text=' in str(raised.value)
    assert 'searchable' not in str(raised.value)


@pytest.mark.parametrize(
    ('kwargs', 'unique_key', 'message'),
    [
        pytest.param(
            {'orderable': True, 'text': 'keyword'}, 'id', r'cannot be orderable.*deprecates sorting', id='order'
        ),
        pytest.param({'orderable': True, 'search_value': str.upper}, 'id', r'cannot be orderable', id='order-hook'),
        pytest.param({'text': 'keyword'}, '_id', r'deprecates sorting on `_id`.*name that column as the key', id='key'),
    ],
)
def test_the_document_id_is_told_that_it_cannot_be_ordered_or_the_key_before_what_nothing_reads(
    kwargs: dict[str, Any], unique_key: str, message: str
):
    """SPEC-D23.17, SPEC-D23.16: a `text=` on `_id` is how someone tries to sort or key on it, so the more basic
    refusal, which says to use a `keyword` field, comes first (so does an `orderable=True` before the hook, as
    SPEC-D23.16 says); dropping `text=` or the hook alone would only lead to it on the next build."""
    columns = [KEY, IndexColumn('_id', **kwargs)]
    with pytest.raises(SchemaError, match=message):
        SearchTable('docs', columns, unique_key=unique_key)


def test_a_number_kind_on_the_document_id_does_not_say_it_was_declared_unsearchable():
    """SPEC-D23.18: the id is held unsearchable and `searchable` is ignored on it, so the message says what the column
    shows and the only fix is to drop `number=`, where a generic message would claim a `searchable=False` the integrator
    never wrote and tell them to declare the column searchable."""
    with pytest.raises(SchemaError, match=r'"_id".*number=\'long\'.*document id') as raised:
        SearchTable('docs', [KEY, IndexColumn('_id', type='number', number='long')], unique_key='id')
    assert 'Drop number=' in str(raised.value)
    assert 'searchable' not in str(raised.value)


@pytest.mark.parametrize(
    ('column', 'message'),
    [
        pytest.param(IndexColumn('', field='_id', search_value=str.upper), r"name=''.*empty", id='empty-name'),
        pytest.param(
            IndexColumn('i', field='_id', search_value=cast('Any', 'x')), r'"i".*search_value.*not callable', id='hook'
        ),
    ],
)
def test_the_document_id_with_a_hook_reports_a_basic_mistake_before_the_hook(column: IndexColumn, message: str):
    """SPEC-D23.16: a column that also has an empty name or a hook that cannot be called is told that first, as any
    other column is, not that its hook never runs."""
    with pytest.raises(SchemaError, match=message):
        SearchTable('docs', [KEY, column], unique_key='id')


def test_a_text_on_a_column_that_is_not_searched_ordered_or_the_key_is_a_schema_error():
    """SPEC-D23.17: with `searchable=False` and `orderable=False` no string field of the column is read, unless it is
    the key (its tie-break sort reads it)."""
    with pytest.raises(
        SchemaError, match=r'"s".*text=\'keyword\'.*not searched, not ordered and not the key'
    ) as raised:
        SearchTable('docs', [KEY, IndexColumn('s', text='keyword', searchable=False, orderable=False)], unique_key='id')
    assert 'Drop text=, or declare the column searchable' in str(raised.value)


@pytest.mark.parametrize(
    ('column', 'message'),
    [
        pytest.param(
            IndexColumn('n', number='byte', searchable=False), r'"n".*number="byte".*not a number column', id='number'
        ),
        pytest.param(
            IndexColumn('x', type='date', number='double', searchable=False),
            r'"x".*number="double".*not a number column',
            id='number-date',
        ),
        pytest.param(IndexColumn('_id', number='long'), r'"_id".*number="long".*not a number column', id='id-number'),
        pytest.param(
            IndexColumn('_id', type='number', text='keyword'), r'"_id".*text=\'keyword\'.*document id', id='id-text'
        ),
    ],
)
def test_a_kind_nothing_reads_is_not_told_to_declare_a_type_that_leads_to_its_own_refusal(
    column: IndexColumn, message: str
):
    """SPEC-D23.17, SPEC-D23.18: on a column that is never searched (declared unsearchable, or the document id) a
    `number=` is unused whatever the column's type, and so is a `text=` on the document id, so a message that says only
    to drop it is raised, not one that says to declare `type='number'` or `type='string'` (or to declare the column
    searchable), which would build the column into the next refusal."""
    with pytest.raises(SchemaError, match=message) as raised:
        SearchTable('docs', [KEY, column], unique_key='id')
    assert 'Declare it' not in str(raised.value)
    assert 'type="string"' not in str(raised.value)
    assert 'declare the column searchable' not in str(raised.value)
    assert 'Drop ' in str(raised.value)


@pytest.mark.parametrize(
    ('column', 'message'),
    [
        pytest.param(
            IndexColumn('', type='number', number='double', searchable=False), r"name=''.*empty", id='empty-name'
        ),
        pytest.param(
            IndexColumn('x', field='', type='number', number='double', searchable=False),
            r'"x".*field=\'\'.*empty',
            id='empty-field',
        ),
    ],
)
def test_a_never_read_number_does_not_hide_an_empty_name_or_field(column: IndexColumn, message: str):
    """SPEC-D23.18: the refusal of a `number=` that nothing reads runs after the checks every column gets, so a column
    that also has an empty name or `field` is told that first, as before this refusal existed."""
    with pytest.raises(SchemaError, match=message):
        SearchTable('docs', [KEY, column], unique_key='id')


def test_a_never_read_number_does_not_hide_a_duplicate_name():
    """SPEC-D23.18: as above, for a name another column has."""
    columns = [
        KEY,
        IndexColumn('x', type='number', number='double', searchable=False),
        IndexColumn('x', type='number'),
    ]
    with pytest.raises(SchemaError, match=r'Two columns are declared with the name "x"'):
        SearchTable('docs', columns, unique_key='id')


def test_a_hook_on_an_unsearchable_column_of_analysed_text_is_told_only_to_remove_it():
    """SPEC-D23.16: declaring `text='keyword'`, as the analysed-text message says elsewhere, would only lead to the
    refusal that no search reaches the column, so here the one fix that works is named."""
    column = IndexColumn('s', text='text', searchable=False, search_value=str.upper)
    with pytest.raises(SchemaError, match=r'"s".*analysed text only') as raised:
        SearchTable('docs', [KEY, column], unique_key='id')
    assert 'Remove the hook.' in str(raised.value)
    assert 'Declare it' not in str(raised.value)


def test_the_document_id_declared_as_an_index_column_with_nothing_unread_builds():
    """SPEC-D23.19: the id declared `IndexColumn('_id')`, with no hook, `text=` or `number=`, builds as `Column('_id')`
    does."""
    SearchTable('docs', [KEY, IndexColumn('_id')], unique_key='id')


@pytest.mark.parametrize(
    'column',
    [
        pytest.param(IndexColumn('s', text='keyword', searchable=cast('Any', None), search_value=str.upper), id='hook'),
        pytest.param(IndexColumn('n', type='number', number='long', searchable=cast('Any', None)), id='number'),
    ],
)
def test_a_flag_that_is_not_false_is_named_as_it_was_written(column: IndexColumn):
    """SPEC-D23.16, SPEC-D23.18: `searchable=None` is falsy and the column is not searched, but the message says what
    was written, not `searchable=False`."""
    with pytest.raises(SchemaError, match=r'"[sn]".*searchable=None'):
        SearchTable('docs', [KEY, column], unique_key='id')


def test_a_number_kind_on_an_unsearchable_column_is_a_schema_error_that_says_no_filter_reaches_it():
    """SPEC-D23.18: the kind bounds the numbers a filter sends, and no filter reaches a column declared
    `searchable=False`."""
    column = IndexColumn('n', type='number', number='double', searchable=False)
    with pytest.raises(SchemaError, match=r'"n".*number=\'double\'.*searchable=False.*no filter reaches it') as raised:
        SearchTable('docs', [KEY, column], unique_key='id')
    assert 'Drop number=, or declare the column searchable' in str(raised.value)


@pytest.mark.parametrize(
    ('columns', 'unique_key'),
    [
        pytest.param(
            [IndexColumn('a', type='number', number='long', searchable=False), IndexColumn('b', text='keyword')],
            ('a', 'b'),
            id='a column of a key of two',
        ),
        pytest.param([IndexColumn('a', type='number', number='double', searchable=False)], 'a', id='a double key'),
        pytest.param(
            [IndexColumn('a', type='number', number='long', searchable=False), IndexColumn('b', text='keyword')],
            'b',
            id='a column that is not the key',
        ),
    ],
)
def test_a_number_kind_no_ranked_list_reads_on_an_unsearchable_key_is_still_a_schema_error(
    columns: list[IndexColumn], unique_key: str | tuple[str, ...]
):
    """SPEC-D23.18, PRD-F48: a ranked list reads only the whole-number kind of a key of one column, so a kind on an
    unsearchable column of a key of several, or a float kind on the key, is read by nothing and still refused. Catches
    the exemption of the key widened to every column of any key."""
    with pytest.raises(SchemaError, match=r'"a".*no filter reaches it'):
        SearchTable('docs', [*columns, IndexColumn('label')], unique_key=unique_key)


def test_a_number_kind_on_an_unsearchable_key_builds_and_bounds_its_ranked_keys():
    """SPEC-D23.18, PRD-F48: a ranked list reads the key column's kind, so the key, which no filter needs searchable,
    may declare it: the table builds, a key within the kind's range is sent and one beyond it is refused before any
    call. Catches the refusal of every number kind on an unsearchable column kept for the key, which would leave such a
    table no way to take a list, as the message of a kindless key column asks for the kind."""
    key = IndexColumn('id', type='number', number='byte', searchable=False)
    keyed = SearchTable('docs', [key, IndexColumn('label')], unique_key='id')
    client = Client()
    assert keyed.fetch_sync(request('id', 'label'), client, **ranking([127])).error is None
    assert len(client.searches) == 1
    with pytest.raises(ValueError, match=r'ranked\[0\].*byte'):
        keyed.fetch_sync(request('id', 'label'), Client(), **ranking([128]))


@pytest.mark.parametrize(
    'column',
    [
        pytest.param(IndexColumn('s', text='keyword', searchable=False), id='text-on-an-unsearchable-ordered-column'),
        pytest.param(IndexColumn('s', searchable=False, orderable=False), id='neither-searched-nor-ordered-no-text'),
        pytest.param(IndexColumn('s', text='text', searchable=False), id='text-only-with-the-default-orderable'),
    ],
)
def test_a_declaration_that_still_does_something_builds(column: IndexColumn):
    """SPEC-D23.19: `text=` picks the sort field and decides the default `orderable`, so it stays on a column that is
    not searched but may be ordered; `searchable=False` with `orderable=False` and no `text=` builds too."""
    SearchTable('docs', [KEY, column], unique_key='id')


@pytest.mark.parametrize(
    ('columns', 'unique_key'),
    [
        pytest.param([IndexColumn('id', text='keyword', searchable=False, orderable=False)], 'id', id='one-column'),
        pytest.param(
            [
                IndexColumn('a', text='keyword', searchable=False, orderable=False),
                IndexColumn('id', text='keyword', searchable=False, orderable=False),
            ],
            ('a', 'id'),
            id='two-columns',
        ),
    ],
)
def test_the_documented_key_declaration_builds_and_its_text_picks_the_tie_break_sort(
    columns: list[Column], unique_key: str | tuple[str, ...]
):
    """SPEC-D23.19: a key declared `text='keyword'`, `searchable=False` and `orderable=False`, alone or one of several,
    builds, and `text=` is what its tie-break sort reads (`id`, where the default would sort `id.keyword`)."""
    table = SearchTable('docs', columns, unique_key=unique_key)
    client = Client()
    table.fetch_sync(request(*(column.name for column in columns)), client)
    sort = json.dumps(client.searches[0]['sort'])
    assert '"id"' in sort
    assert 'id.keyword' not in sort


@pytest.mark.parametrize(
    ('column', 'message'),
    [
        pytest.param(
            IndexColumn('n', type='number', searchable=False, search_value=str.upper),
            r'"n".*search_value.*number column',
            id='number-column',
        ),
        pytest.param(
            IndexColumn('s', text='keyword', searchable=False, search_value=cast('Any', 'x')),
            r'"s".*search_value.*not callable',
            id='not-callable',
        ),
    ],
)
def test_a_hook_on_an_unsearchable_column_that_cannot_hold_one_is_told_that_first(column: IndexColumn, message: str):
    """SPEC-D23.16: the refusal that says to declare the column searchable would lead to a second error here, since a
    number column takes no hook either, and a hook that cannot be called is no hook at all; their own messages come
    first (a column of analysed text only has its own test)."""
    with pytest.raises(SchemaError, match=message):
        SearchTable('docs', [KEY, column], unique_key='id')


# -- SearchPanes: selections (PRD-F47) and option lists (PRD-R8) ---

#: The spec's `items` columns on the index `docs`; the rows are the live tests' (tests/test_opensearch_live.py)
PANE_NAMES = ('id', 'name', 'colour', 'price', 'made', 'at', 'active', 'note')
PANE_COLUMNS: list[Column] = [
    IndexColumn('id', text='keyword'),
    IndexColumn('name'),
    IndexColumn('colour', options=True),
    IndexColumn('price', type='number', number='long', options=True),
    Column('made', type='date'),
    Column('at', type='date'),
    Column('active', type='boolean', options=True),
    IndexColumn('note', options=True),
]
panes_table = SearchTable('docs', PANE_COLUMNS, unique_key='id', base_filter={'term': {'published': True}})
#: What SearchPanes sends on every request (decision 020): the request asks for the option lists
PANE_OPTIONS: dict[str, Any] = {'searchPanes_options': {'cascade': False, 'viewCount': True, 'viewTotal': False}}
PANE_SCOPE = {'term': {'tenant': 'a'}}


def bucket(key: Any, count: int = 1) -> dict[str, Any]:
    """A `terms` bucket as OpenSearch answers it: a boolean's key is 1 or 0 with `key_as_string`."""
    if isinstance(key, bool):
        return {'key': int(key), 'key_as_string': str(key).lower(), 'doc_count': count}
    return {'key': key, 'doc_count': count}


#: The buckets of the `items` rows, in an order that is not the lists' (OpenSearch orders by count): `note` holds `''`
#: in row 2, which the empty entry counts with row 1's missing field
ITEM_BUCKETS: dict[str, list[dict[str, Any]]] = {
    'colour.keyword': [bucket('red'), bucket('blue'), bucket('RED'), bucket('reddish')],
    'price': [bucket(7), bucket(17), bucket(8)],
    'active': [bucket(True, 2), bucket(False)],
    'note.keyword': [bucket(''), bucket('x_y'), bucket('5" pipe')],
}
#: The documents of each column's empty entry: a missing field, or `''` on a string column
ITEM_EMPTY = {'colour': 0, 'price': 1, 'active': 1, 'note': 2}


class PanesClient(Client):
    """`Client`, and a search that asks for aggregations is answered from ``buckets`` (by a `terms` aggregation's
    field) and ``empty`` (by the column whose field another aggregation names), under ``list_shards``; an aggregation
    that holds aggregations (a `filter` wrapping others, SPEC-R8.16) has each answered within it. The aggregations'
    names are the library's own and are not pinned."""

    def __init__(
        self,
        buckets: dict[str, list[dict[str, Any]]] | None = None,
        empty: dict[str, int] | None = None,
        *,
        other: dict[str, int] | None = None,
        error_bound: int = 0,
        list_shards: Any = SHARDS,
        **options: Any,
    ):
        super().__init__(**options)
        self.buckets = ITEM_BUCKETS if buckets is None else buckets
        self.empty = ITEM_EMPTY if empty is None else empty
        self.other = other or {}
        self.error_bound = error_bound
        self.list_shards = list_shards

    def search(self, *, index: str, body: Mapping[str, Any]) -> Mapping[str, Any]:
        aggregations = body.get('aggs', body.get('aggregations'))
        if not aggregations:
            return super().search(index=index, body=body)
        self.searches.append(body)
        total = {'value': 4, 'relation': 'eq'}
        return {
            'timed_out': False,
            '_shards': self.list_shards,
            'hits': {'total': total, 'max_score': None, 'hits': []},
            'aggregations': self.answered(aggregations),
        }

    def answered(self, aggregations: Mapping[str, Any]) -> dict[str, Any]:
        answered: dict[str, Any] = {}
        for name, aggregation in aggregations.items():
            inner = aggregation.get('aggs', aggregation.get('aggregations'))
            if inner:
                answered[name] = {'doc_count': 0, **self.answered(inner)}
            elif 'terms' in aggregation:
                field = aggregation['terms']['field']
                answered[name] = {
                    'doc_count_error_upper_bound': self.error_bound,
                    'sum_other_doc_count': self.other.get(field, 0),
                    'buckets': self.buckets[field],
                }
            else:
                text = json.dumps(aggregation)
                [column] = [column for column in self.empty if f'"{column}' in text]
                answered[name] = {'doc_count': self.empty[column]}
        return answered


class AsyncPanesClient(PanesClient):
    async def search(self, *, index: str, body: Mapping[str, Any]) -> Mapping[str, Any]:  # type: ignore[override]
        return PanesClient.search(self, index=index, body=body)

    async def count(self, *, index: str, body: Mapping[str, Any]) -> Mapping[str, Any]:  # type: ignore[override]
        return PanesClient.count(self, index=index, body=body)


def pane_lists(response: DTResponse) -> dict[str, list[dict[str, Any]]]:
    """The option lists of an answer, each entry as a dict."""
    assert response.error is None, response.error
    assert response.searchPanes is not None, 'the answer carries no option lists'
    return {name: [entry.model_dump() for entry in entries] for name, entries in response.searchPanes.options.items()}


def pane_option(value: str, total: int = 1, label: str | None = None) -> dict[str, Any]:
    return {'label': value if label is None else label, 'value': value, 'total': total, 'count': total}


def empty_pane_option(total: int) -> dict[str, Any]:
    return {'label': '', 'value': None, 'total': total, 'count': total}


def list_searches(client: Client) -> list[Mapping[str, Any]]:
    return [body for body in client.searches if body.get('aggs', body.get('aggregations'))]


def terms_of(body: Mapping[str, Any]) -> set[tuple[str, int]]:
    """The field and the size of each `terms` aggregation of a list search."""
    aggregations = body.get('aggs', body.get('aggregations', {}))
    return {(spec['terms']['field'], spec['terms']['size']) for spec in aggregations.values() if 'terms' in spec}


def pane_clauses(panes: dict[str, Any] | None = None, **body: Any) -> list[dict[str, Any]]:
    """The clauses a request with the selection ``panes`` adds to the base filter."""
    client = PanesClient()  # the table lists columns, so ColumnControl's lists are read too (SPEC-R8.18)
    response = panes_table.fetch_sync(request(*PANE_NAMES, searchPanes=panes or {}, **body), client)
    assert response.error is None, response.error
    return query(client)


def test_option_lists_are_one_aggregation_search_after_the_page_under_the_base_filter_and_the_scope():
    """SPEC-R8.10, SPEC-R8.8, SPEC-R8.4: one `size` 0 search after the page, whose query is the unfiltered page's
    (the base filter and the scope, not the request's search), with a `terms` aggregation of `max_options` + 1 per
    listed column on its keyword field and one more for its empty entry. A size of `max_options` could not tell a
    full list from a cut one; the request's search in the query would change the lists as the user types."""
    unfiltered = PanesClient()
    panes_table.fetch_sync(request(*PANE_NAMES), unfiltered, scope=PANE_SCOPE)
    client = PanesClient()
    response = panes_table.fetch_sync(
        request(*PANE_NAMES, search={'value': 'apple'}, **PANE_OPTIONS), client, scope=PANE_SCOPE
    )
    assert pane_lists(response)
    [lists] = list_searches(client)
    assert client.searches[-1] is lists
    assert len(client.searches) == 2
    assert lists['size'] == 0
    assert lists['query'] == unfiltered.searches[0]['query']
    assert terms_of(lists) == {('colour.keyword', 1001), ('price', 1001), ('active', 1001), ('note.keyword', 1001)}
    assert len(lists.get('aggs', lists.get('aggregations', {}))) == 8


def test_option_lists_are_built_from_the_buckets_in_order_of_the_value_with_the_empty_entry_last():
    """SPEC-R8.1, SPEC-R8.2: OpenSearch orders buckets by count; the lists are in code-point order of text, numeric
    order of numbers, `false` before `true`, and the empty entry (a missing field, or `''` on a string column: the
    `''` bucket is not an entry of its own) last with `value` None. A number's `value` is its plain text."""
    lists = pane_lists(panes_table.fetch_sync(request(*PANE_NAMES, **PANE_OPTIONS), PanesClient()))
    assert lists == {
        'colour': [pane_option('RED'), pane_option('blue'), pane_option('red'), pane_option('reddish')],
        'price': [pane_option('7'), pane_option('8'), pane_option('17'), empty_pane_option(1)],
        'active': [pane_option('false'), pane_option('true', 2), empty_pane_option(1)],
        'note': [pane_option('5" pipe', label='5&quot; pipe'), pane_option('x_y'), empty_pane_option(2)],
    }


async def test_the_async_fetch_reads_the_option_lists_too():
    """SPEC-R8.1 through `fetch`, which sends its searches by its own lines."""
    response = await panes_table.fetch(request(*PANE_NAMES, **PANE_OPTIONS), AsyncPanesClient())
    assert pane_lists(response)['colour'][0] == pane_option('RED')


@pytest.mark.parametrize(
    ('listed', 'body', 'calls'),
    [
        (False, {}, (1, 0)),  # one search answers the page and both counts (PRD-C7, PRD-C8)
        (False, {'search': {'value': 'x'}}, (1, 1)),  # and the total is a count of its own
        (True, {'search': {'value': 'apple'}, **PANE_OPTIONS}, (2, 1)),  # and one search reads every list
    ],
    ids=['plain', 'filtered', 'option-lists'],
)
@pytest.mark.parametrize('mode', ['sync', 'async'])
async def test_an_ordinary_request_sends_todays_calls_and_no_more(
    mode: str, listed: bool, body: dict[str, Any], calls: tuple[int, int]
):
    """The searches and the counts each ordinary request sends, through either fetch; a call of any other kind fails
    on the client, which has none. Catches a rework that adds a round trip. The other tests read the bodies they
    were sent, and fail on an added call only where it changes what they read, which a rework may change with it."""
    on, params = (panes_table, request(*PANE_NAMES, **body)) if listed else (table, request(*NAMES, **body))
    if mode == 'sync':
        client = PanesClient()  # a search without aggregations is answered as `Client` answers it
        response = on.fetch_sync(params, client)
    else:
        client = AsyncPanesClient()
        response = await on.fetch(params, client)
    assert response.error is None, response.error
    assert (len(client.searches), len(client.counts)) == calls


def test_a_label_is_html_escaped_on_opensearch_too():
    """SPEC-R8.3: SearchPanes writes the label into the page as HTML (decision 020)."""
    buckets = {**ITEM_BUCKETS, 'colour.keyword': [bucket('<b>&\'"')]}
    lists = pane_lists(panes_table.fetch_sync(request(*PANE_NAMES, **PANE_OPTIONS), PanesClient(buckets)))
    assert lists['colour'] == [pane_option('<b>&\'"', label='&lt;b&gt;&amp;&#x27;&quot;')]


@pytest.mark.parametrize(
    'answer', [{'other': {'colour.keyword': 1}}, {'buckets': {**ITEM_BUCKETS}}], ids=['other-documents', 'buckets']
)
def test_a_column_over_max_options_on_opensearch_gets_no_list_and_one_warning(
    answer: dict[str, Any], caplog: pytest.LogCaptureFixture
):
    """SPEC-R8.10, SPEC-R8.7: with `max_options` 3 a `terms` aggregation asks for 4 buckets; 4 buckets, or documents
    in no bucket (`sum_other_doc_count`), mean more values than the bound, and the list is never cut. `active` (2
    buckets and its empty entry) is listed. With `max_options` 4 the same 4 buckets are the whole list of `colour`."""
    # `colour` and `active` listed, as in the SQL test: `price` (3 values and an empty entry) would be over 3 too
    columns = [replace(column, options=column.name in {'colour', 'active'}) for column in PANE_COLUMNS]
    capped = SearchTable('docs', columns, unique_key='id', max_options=3)
    if 'buckets' not in answer:
        answer = {**answer, 'buckets': {**ITEM_BUCKETS, 'colour.keyword': ITEM_BUCKETS['colour.keyword'][:3]}}
    client = PanesClient(**answer)
    with caplog.at_level(logging.DEBUG, logger='datatables_backend'):
        lists = pane_lists(capped.fetch_sync(request(*PANE_NAMES, **PANE_OPTIONS), client))
    assert 'colour' not in lists
    assert 'active' in lists
    [record] = [record for record in caplog.records if record.msg == 'datatables_too_many_options']
    assert (record.levelname, getattr(record, 'column', None), getattr(record, 'max_options', None)) == (
        'WARNING',
        'colour',
        3,
    )
    roomy = SearchTable('docs', columns, unique_key='id', max_options=4)
    lists = pane_lists(roomy.fetch_sync(request(*PANE_NAMES, **PANE_OPTIONS), PanesClient()))
    assert [entry['value'] for entry in lists['colour']] == ['RED', 'blue', 'red', 'reddish']


@pytest.mark.parametrize(
    'answer',
    [
        {'error_bound': 1},
        {'error_bound': -1},  # what the engines answer where they cannot tell the error
        {'list_shards': {'total': 2, 'successful': 1, 'failed': 1}},
        {'list_shards': None},
    ],
    ids=['error-bound', 'unknown-error-bound', 'failed-shard', 'unreadable-shards'],
)
def test_option_lists_not_known_to_be_whole_raise(answer: dict[str, Any]):
    """SPEC-R8.10, PRD-E9: a count that may be wrong, or that misses a shard, would offer an option whose count is not
    the rows it finds, with no sign."""
    with pytest.raises(PartialResultError):
        panes_table.fetch_sync(request(*PANE_NAMES, **PANE_OPTIONS), PanesClient(**answer))


@pytest.mark.parametrize('other', [{'colour.keyword': 9}, {}], ids=['more-than-the-buckets', 'one-bucket-more'])
def test_a_list_over_the_bound_is_left_out_even_when_its_counts_are_inexact(
    other: dict[str, int], caplog: pytest.LogCaptureFixture
):
    """SPEC-R8.10, SPEC-R8.7: a column with more values than one shard returns has an inexact count on a multi-shard
    index; it gets no list, so its counts are never shown, and the table answers instead of failing the page, also where
    the one bucket asked for beyond the bound is all that tells."""
    only_colour = [replace(column, options=column.name == 'colour') for column in PANE_COLUMNS]
    capped = SearchTable('docs', only_colour, unique_key='id', max_options=3)
    client = PanesClient(other=other, error_bound=4)
    with caplog.at_level(logging.WARNING, logger='datatables_backend'):
        response = capped.fetch_sync(request(*PANE_NAMES, **PANE_OPTIONS), client)
    assert (response.error, response.searchPanes) == (None, None)
    assert [record.msg for record in caplog.records] == ['datatables_too_many_options']


@pytest.mark.parametrize(
    ('missing', 'where'),
    [
        ('sum_other_doc_count', 'terms'),
        ('doc_count_error_upper_bound', 'terms'),
        ('doc_count', 'buckets'),
        ('doc_count', 'empty'),
    ],
    ids=['sum-other', 'error-bound', 'bucket-count', 'empty-count'],
)
def test_a_list_answer_missing_a_count_raises(missing: str, where: str):
    """SPEC-R8.10: a count missing from the answer (a proxy, another engine) must not read as 0, which would show a cut
    or inexact list as whole, an option with no rows, or no empty entry. Each count is dropped alone, so each read is
    shown to raise."""

    class Dropping(PanesClient):
        def search(self, *, index: str, body: Mapping[str, Any]) -> Mapping[str, Any]:
            answer = copy.deepcopy(super().search(index=index, body=body))  # its buckets are the shared fixture's
            for holder in count_holders(answer.get('aggregations', {}), where):
                holder.pop(missing)
            return answer

    with pytest.raises(KeyError):
        panes_table.fetch_sync(request(*PANE_NAMES, **PANE_OPTIONS), Dropping())


def test_a_list_answer_with_shards_and_no_aggregations_raises():
    """SPEC-R8.10, SPEC-E9.6: only an answer with no shard holds no aggregations (a pattern that matches no index);
    from one that covered shards (a proxy, another engine) a missing `aggregations` must not read as empty lists."""

    class Stripped(PanesClient):
        def search(self, *, index: str, body: Mapping[str, Any]) -> Mapping[str, Any]:
            return {
                key: value for key, value in super().search(index=index, body=body).items() if key != 'aggregations'
            }

    with pytest.raises(KeyError):
        panes_table.fetch_sync(request(*PANE_NAMES, **PANE_OPTIONS), Stripped())


def count_holders(aggregations: dict[str, Any], where: str) -> list[dict[str, Any]]:
    """The parts of a list search's aggregations that hold counts: the `terms` aggregations, their buckets, or the
    empty entries' filter aggregations (the ones without buckets)."""
    terms = [aggregation for aggregation in aggregations.values() if 'buckets' in aggregation]
    empty = [aggregation for aggregation in aggregations.values() if 'buckets' not in aggregation]
    buckets = [entry for aggregation in terms for entry in aggregation['buckets']]
    return {'terms': terms, 'buckets': buckets, 'empty': empty}[where]


def test_the_empty_option_of_a_string_column_is_a_missing_field_or_the_empty_string():
    """SPEC-F47.5, SPEC-R8.10: a form body sends the empty option and `''` alike (decision 020), so both the selection
    and the list's empty entry find a missing field or `''` on the keyword field; one without the `''` term would
    count and find fewer rows than the other. A number column's empty entry is a missing field only: `''` is no
    number."""
    client = PanesClient()
    panes_table.fetch_sync(request(*PANE_NAMES, searchPanes={'note': ['']}, **PANE_OPTIONS), client)
    blank = {'term': {'note.keyword': ''}}
    page, lists = client.searches
    assert blank in json_items(page['query'])
    aggregations = lists.get('aggs', lists.get('aggregations', {}))
    assert any(blank in json_items(spec) and 'exists' in json.dumps(spec) for spec in aggregations.values())
    price = [spec for spec in aggregations.values() if {'exists': {'field': 'price'}} in json_items(spec)]
    assert price, "the number column's empty entry is not counted"
    assert {'term': {'price': ''}} not in json_items(price)


def json_items(node: Any) -> list[Any]:
    """Every dict and list nested in ``node``, ``node`` included."""
    found = [node]
    children = node.values() if isinstance(node, dict) else node if isinstance(node, list) else []
    for child in children:
        found.extend(json_items(child))
    return found


def test_a_refused_request_on_opensearch_sends_only_column_controls_list_search():
    """SPEC-R8.8, SPEC-R8.20: with `cascade` and `searchbuilder_options=True`, a mistake sends no page search and no
    count, only the one list search of ColumnControl's lists (no counts search); a page beyond the window runs its
    count and then that list search. Neither answer carries SearchPanes' or SearchBuilder's lists, both carry
    ColumnControl's."""
    table = cached_panes_table(None, options=PANE_LISTED, searchbuilder_options=True, max_result_window=3)
    client = PanesClient()
    mistake = table.fetch_sync(request(*PANE_NAMES, searchPanes={'nope': ['x']}, **PANE_CASCADE), client)
    refused(mistake)
    assert (mistake.searchPanes, mistake.searchBuilder) == (None, None)
    assert set(column_control(mistake)) == set(PANE_LISTED)
    [lists] = client.searches
    assert terms_of(lists) == {('colour.keyword', 1001), ('price', 1001), ('active', 1001), ('note.keyword', 1001)}
    assert client.counts == []
    client = PanesClient()
    beyond = table.fetch_sync(request(*PANE_NAMES, start=4, length=3, **PANE_CASCADE), client)
    refused(beyond, 'page_out_of_range')
    assert (beyond.searchPanes, beyond.searchBuilder) == (None, None)
    assert set(column_control(beyond)) == set(PANE_LISTED)
    assert client.counts
    assert client.searches == list_searches(client)
    assert len(client.searches) == 1


@pytest.mark.parametrize(
    'column',
    [
        IndexColumn('body', text='text', options=True),
        Column('_id', options=True),
        IndexColumn('weight', type='number', number='double', options=True),
        Column('secret', search_value=lambda text: f'enc:{text}', options=True),
        Column('made', type='date', options=True),
        IndexColumn('code', text='keyword', searchable=False, options=True),
    ],
    ids=['text', 'id', 'double', 'hooked', 'date', 'unsearchable'],
)
def test_options_on_a_column_opensearch_cannot_list_fails_when_the_table_is_built(column: Column):
    """SPEC-R8.9: analysed text has no whole value to aggregate, `_id` none to aggregate on, a double's buckets and its
    equality are not shown to agree, a hooked column lists stored text, a date is not accepted (PRD-R8) and an
    unsearchable column's option could not be selected."""
    with pytest.raises(SchemaError, match=f'"{column.name}"'):
        SearchTable('docs', [IndexColumn('id', text='keyword'), column], unique_key='id')


def test_options_on_a_keyword_whole_number_or_boolean_column_builds():
    """SPEC-R8.9: the kinds PRD-R8 accepts."""
    accepted = [
        IndexColumn('code', text='keyword', options=True),
        IndexColumn('title', options=True),
        *(
            IndexColumn(kind, type='number', number=kind, options=True)
            for kind in cast('tuple[NumberKind, ...]', ('long', 'integer', 'short', 'byte'))
        ),
        Column('flag', type='boolean', options=True),
    ]
    SearchTable('docs', [IndexColumn('id', text='keyword'), *accepted], unique_key='id')


@pytest.mark.parametrize(
    ('max_options', 'error'), [(0, ValueError), ('5', TypeError), (True, TypeError)], ids=['zero', 'text', 'bool']
)
def test_max_options_that_is_no_positive_whole_number_fails_when_the_search_table_is_built(
    max_options: Any, error: type
):
    """SPEC-R8.7: found at start-up, not on a user's request."""
    with pytest.raises(error):
        SearchTable('docs', PANE_COLUMNS, unique_key='id', max_options=max_options)


@pytest.mark.parametrize(
    ('panes', 'code'),
    [
        ({'nope': ['x']}, 'invalid_filter'),
        ({'price': ['abc']}, 'invalid_number'),
        ({'active': ['yes']}, 'invalid_filter'),
        ({'colour': [f'v{n}' for n in range(257)]}, 'invalid_filter'),
        ({'colour': [f'v{n}' for n in range(256)], 'note': [f'v{n}' for n in range(257)]}, 'invalid_filter'),
        ({'colour': ['a' * 256]}, 'value_too_long'),
        ({'colour': ['a\tb']}, 'invalid_character'),
    ],
    ids=['undeclared', 'number', 'boolean', '257-values', '256-and-257', '256-code-points', 'tab'],
)
def test_a_pane_mistake_on_opensearch_is_answered_before_anything_is_sent(panes: dict[str, Any], code: str):
    """SPEC-F47.3, SPEC-F47.4, SPEC-F47.8: the same mistakes as on SQL (tests/test_sql.py), found before the query:
    no page search and no count is sent, only ColumnControl's lists are read (SPEC-R8.20)."""
    client = PanesClient()
    refused(panes_table.fetch_sync(request(*PANE_NAMES, searchPanes=panes), client), code)
    assert (client.searches, client.counts) == (list_searches(client), [])


def test_a_pane_on_an_unsearchable_column_on_opensearch_is_refused():
    """SPEC-F47.3: as a column search on it is (PRD-F41)."""
    closed = SearchTable(
        'docs', [IndexColumn('id', text='keyword'), IndexColumn('colour', searchable=False)], unique_key='id'
    )
    refused(closed.fetch_sync(request('id', 'colour', searchPanes={'colour': ['blue']}), Client()))


def test_a_pane_selection_on_opensearch_is_a_plain_comparison_on_the_keyword_field():
    """SPEC-F47.1: the selection reaches the query (a dropped one answers every row) on the keyword field, which
    compares case as stored, with no `case_insensitive` flag (PRD-D21); the live tests check its rows."""
    clauses = json.dumps(pane_clauses({'colour': ['red']}))
    assert '"colour.keyword"' in clauses
    assert '"red"' in clauses
    assert 'case_insensitive' not in clauses


@pytest.mark.parametrize(
    ('panes', 'same_as'),
    [
        ({'price': ['7.0']}, {'price': ['7']}),
        ({'active': ['1']}, {'active': ['true']}),
        ({'active': [True]}, {'active': ['true']}),
        ({'note': [None]}, {'note': ['']}),
        ({'colour': {'0': 'blue'}, 'note': {}}, {'colour': ['blue']}),
    ],
    ids=['number', 'boolean-digit', 'boolean-json', 'empty-null', 'idle-pane'],
)
def test_pane_values_that_mean_the_same_send_the_same_body(panes: dict[str, Any], same_as: dict[str, Any]):
    """SPEC-F47.4, SPEC-F47.5, SPEC-F47.7: a value is read by the column's type (`7.0` is the number 7, `1` and a
    JSON `true` the boolean true), `null` and `''` are the one empty option, and an empty pane is idle; the rows of
    the bodies are checked live."""
    assert pane_clauses(panes) == pane_clauses(same_as)
    assert pane_clauses(same_as) != []


def test_a_pane_names_the_request_column_by_its_data_on_opensearch():
    """SPEC-F47.3: the pane `tint` is the request column whose `data` is `tint` and whose `name` is `colour`."""
    tint = {'colour': {'data': 'tint', 'name': 'colour'}}
    assert pane_clauses({'tint': ['blue']}, flags=tint) == pane_clauses({'colour': ['blue']})


#: The `docs` index of the tests below, published only (what `query` reads) and with no ``scope``
PUBLISHED_ONLY = {'term': {'published': True}}


def docs_table(
    id_data: str = 'id', colour_data: str = 'colour', active_data: str = 'active', *, options: bool = True
) -> SearchTable:
    """The columns `id`, `colour` and `active` of the index, each declared under the `data` a request names it by
    (``'user.name'`` for nested-object rows, ``'0'``, ``'1'`` and ``'2'`` for array rows)."""
    return SearchTable(
        'docs',
        [
            IndexColumn(id_data, field='id', text='keyword'),
            IndexColumn(colour_data, field='colour', options=options),
            Column(active_data, field='active', type='boolean', options=options),
        ],
        unique_key=id_data,
        base_filter=PUBLISHED_ONLY,
    )


def selection_clauses(table: SearchTable, params: DTParams) -> list[dict[str, Any]]:
    client = PanesClient()
    response = table.fetch_sync(params, client)
    assert response.error is None, response.error
    return query(client)


@pytest.mark.parametrize(('id_data', 'colour_data'), [('id', 'user.name'), ('0', '1')], ids=['dotted', 'integer'])
def test_a_selection_keyed_by_a_dotted_or_integer_data_sends_the_clause_of_the_plain_column_on_opensearch(
    id_data: str, colour_data: str
):
    """SPEC-F47.10: the form DataTables posts for a table of nested-object (`user.name`) or array (`1`) rows reaches the
    query as the selection on the column's field, the clause the plain `colour` makes; before, it was a 422 (#390).
    The JSON spelling sends the same, so a form read as another key does not pass; the live tests check its rows."""
    expected = selection_clauses(docs_table(), request('id', 'colour', searchPanes={'colour': ['blue']}))
    assert expected != []
    keyed = docs_table(id_data, colour_data)
    form = form_request(
        (id_data, colour_data),
        (f'searchPanes[{colour_data}][0]', 'blue'),
        (f'searchPanes_null[{colour_data}][0]', 'false'),
        ('searchPanesLast', colour_data),
    )
    as_json = request(id_data, colour_data, searchPanes={colour_data: {'0': 'blue'}}, searchPanesLast=colour_data)
    for params in (form, as_json):
        assert selection_clauses(keyed, params) == expected


def counts_search(table: SearchTable, params: DTParams) -> Mapping[str, Any]:
    """The counts search (SPEC-R8.16) a cascade request sends, answered as SPEC-R8.11's."""
    client = SequencedPanesClient(PanesClient(), PanesClient(COUNT_BUCKETS, COUNT_EMPTY))
    response = table.fetch_sync(params, client)
    assert response.error is None, response.error
    _, counts = list_searches(client)
    return counts


@pytest.mark.parametrize(
    ('id_data', 'colour_data', 'active_data'),
    [('id', 'user.name', 'active'), ('0', '1', '2')],
    ids=['dotted', 'integer'],
)
def test_a_last_pane_keyed_by_a_dotted_or_integer_data_is_left_out_of_the_counts_query_on_opensearch(
    id_data: str, colour_data: str, active_data: str
):
    """SPEC-R8.25, SPEC-R8.16: the counts search of a cascade request whose `searchPanesLast` names the pane by a dotted
    or integer `data` is the plain column's: the pane's selection is out of the query and held once in the `filter`
    aggregation. A key that names no pane leaves it in the query, so the pane counts only its own selection. The integer
    case keys both panes by a whole number, as an array-row table sends them: an integer key beside a text key
    already parses."""
    panes = {'colour': ['red'], 'active': ['true']}
    plain = request('id', 'colour', 'active', searchPanes=panes, searchPanesLast='colour', **PANE_CASCADE)
    expected = counts_search(docs_table(), plain)
    [wrapper] = [aggregation for aggregation in aggregations_of(expected).values() if aggregations_of(aggregation)]
    assert wrapper['filter'] != {}  # the comparison is with a search that left the last selection out
    form = form_request(
        (id_data, colour_data, active_data),
        (f'searchPanes[{colour_data}][0]', 'red'),
        (f'searchPanes[{active_data}][0]', 'true'),
        ('searchPanesLast', colour_data),
        ('searchPanes_options[cascade]', 'true'),
        ('searchPanes_options[viewCount]', 'true'),
        ('searchPanes_options[viewTotal]', 'false'),
    )
    assert counts_search(docs_table(id_data, colour_data, active_data), form) == expected


@pytest.mark.parametrize('first_lists', [False, True], ids=['first-without-options', 'first-with-options'])
def test_a_pane_names_the_first_request_column_of_its_data_for_its_selection_and_its_list_on_opensearch(
    first_lists: bool,
):
    """SPEC-F47.11, SPEC-R8.26: two request columns sent with the one `data` `tint`, named `colour` and `note`: the
    selection is on `colour`'s field (the first), and the pane `tint` lists `colour` when it has options and nothing
    when only `note` has: the list of the second column would offer values that the selection, on `colour`, never
    finds."""
    table = SearchTable(
        'docs',
        [
            IndexColumn('id', text='keyword'),
            IndexColumn('colour', options=first_lists),
            IndexColumn('note', options=True),
        ],
        unique_key='id',
        base_filter=PUBLISHED_ONLY,
    )
    columns = [
        {'data': 'id', 'name': '', 'searchable': True},
        {'data': 'tint', 'name': 'colour', 'searchable': True},
        {'data': 'tint', 'name': 'note', 'searchable': True},
    ]
    params = parse_request(
        {'draw': 1, 'start': 0, 'length': 10, 'columns': columns, 'searchPanes': {'tint': ['red']}, **PANE_OPTIONS}
    )
    client = PanesClient()
    response = table.fetch_sync(params, client)
    assert response.error is None, response.error
    assert query(client) == [{'terms': {'colour.keyword': ['red']}}]
    if first_lists:
        assert {entry['value'] for entry in pane_lists(response)['tint']} == {'red', 'blue', 'RED', 'reddish'}
    else:
        assert response.searchPanes is None


def test_two_panes_of_one_column_each_carry_its_list_with_their_own_counts_on_opensearch():
    """SPEC-R8.27, SPEC-R8.16: `tone` and `shade` are panes of the one declared `colour`, each with its list and
    counts; the counts search leaves out the selection of `shade`, changed last, and holds it once in the `filter`
    aggregation around the other panes' aggregations, under the query of the request without it. A list looked up by
    the pane's key would fail; leaving out the selection of the wrong pane, or every selection on its field, would put
    `tone`'s two values in the `filter` or drop them from the query."""
    columns = [
        {'data': data, 'name': name, 'searchable': True}
        for data, name in [('id', ''), ('tone', 'colour'), ('shade', 'colour'), ('active', '')]
    ]

    def shaded(panes: dict[str, list[str]], **body: Any) -> DTParams:
        return parse_request({'draw': 1, 'start': 0, 'length': 10, 'columns': columns, 'searchPanes': panes, **body})

    params = shaded({'tone': ['reddish', 'blue'], 'shade': ['blue']}, searchPanesLast='shade', **PANE_CASCADE)
    counts = PanesClient({'colour.keyword': [bucket('blue')], 'active': []}, {'colour': 0, 'active': 1})
    client = SequencedPanesClient(PanesClient(), counts)
    response = panes_table.fetch_sync(params, client)
    colour = {'RED': (1, 0), 'blue': (1, 1), 'red': (1, 0), 'reddish': (1, 0)}
    active = {'false': (1, 0), 'true': (2, 0), None: (1, 1)}
    assert counted_entries(response) == {'tone': colour, 'shade': colour, 'active': active}
    _, search = list_searches(client)
    [wrapper] = [aggregation for aggregation in aggregations_of(search).values() if aggregations_of(aggregation)]
    assert wrapper['filter'] == {'terms': {'colour.keyword': ['blue']}}
    assert (terms_of(search), terms_of(wrapper)) == (
        {('colour.keyword', 1001)},
        {('colour.keyword', 1001), ('active', 1001)},
    )
    tone_only = PanesClient()
    panes_table.fetch_sync(shaded({'tone': ['reddish', 'blue']}), tone_only)
    assert search['query'] == tone_only.searches[0]['query']


# -- the options cache (PRD-C19) ---

PUBLISHED = {'term': {'published': True}}


def cached_panes_table(
    cache: Any,
    *,
    options: tuple[str, ...] = ('colour', 'active'),
    base_filter: dict[str, Any] = PUBLISHED,
    **settings: Any,
) -> SearchTable:
    """`panes_table` with `options` declared on the columns ``options`` only and ``cache`` as its `options_cache`;
    ``settings`` are `SearchTable`'s own (`max_options`, `searchbuilder_options`, `max_result_window`)."""
    columns = [replace(column, options=column.name in options) for column in PANE_COLUMNS]
    return SearchTable('docs', columns, unique_key='id', base_filter=base_filter, options_cache=cache, **settings)


def lists_searched(
    table: SearchTable, client: PanesClient, *names: str, scope: dict[str, Any] | None = None, **body: Any
) -> tuple[DTResponse, list[Mapping[str, Any]]]:
    """The answer to a request with `searchPanes_options`, and the list searches it sent."""
    before = len(list_searches(client))
    response = table.fetch_sync(
        request(*(names or PANE_NAMES), **body, **PANE_OPTIONS), client, scope=scope, cache_namespace='app'
    )
    return response, list_searches(client)[before:]


#: SPEC-C19.1's requests: two plain ones, then one with a global search
THREE_DRAWS: tuple[dict[str, Any], ...] = ({}, {}, {'search': {'value': 'apple'}})


def test_a_cached_option_list_on_opensearch_answers_the_next_request_without_a_list_search():
    """SPEC-C19.1: the lists SearchPanes asks for on every draw are read once per TTL (PRD-C19); the second and third
    requests answer the first's lists and send no search with aggregations, also with a global search, which never
    changes a list (SPEC-R8.4). Catches an `options_cache` that is ignored, and one keyed by the request's search."""
    table = cached_panes_table(OptionsCache(ttl=60))
    client = PanesClient()
    answers = [lists_searched(table, client, **body) for body in THREE_DRAWS]
    first = pane_lists(answers[0][0])
    assert set(first) == {'colour', 'active'}
    assert [pane_lists(response) for response, _ in answers] == [first, first, first]
    assert [len(searches) for _, searches in answers] == [1, 0, 0]


async def test_the_async_fetch_answers_a_cached_option_list_on_opensearch_without_a_list_search():
    """SPEC-C19.1 through `fetch`, which sends its list search by its own lines."""
    table = cached_panes_table(OptionsCache(ttl=60))
    client = AsyncPanesClient()
    answers: list[tuple[DTResponse, int]] = []
    for body in THREE_DRAWS:
        response = await table.fetch(request(*PANE_NAMES, **body, **PANE_OPTIONS), client, cache_namespace='app')
        answers.append((response, len(list_searches(client))))
    first = pane_lists(answers[0][0])
    assert set(first) == {'colour', 'active'}
    assert [pane_lists(response) for response, _ in answers] == [first, first, first]
    assert [sent for _, sent in answers] == [1, 1, 1]


@pytest.mark.usefixtures('no_full_collection')
def test_a_cached_option_list_on_opensearch_is_read_again_after_the_ttl():
    """SPEC-C19.2: a document of the new colour `teal` is not listed at once; a request after the TTL (0.3 s, waited
    out) searches again and lists it. Catches a list that never expires, and one not cached at all."""
    table = cached_panes_table(OptionsCache(ttl=0.3), options=('colour',))
    client = PanesClient()
    params = request(*PANE_NAMES, **PANE_OPTIONS)
    first = pane_lists(table.fetch_sync(params, client, cache_namespace='app'))['colour']
    client.buckets = {**ITEM_BUCKETS, 'colour.keyword': [*ITEM_BUCKETS['colour.keyword'], bucket('teal')]}
    assert pane_lists(table.fetch_sync(params, client, cache_namespace='app'))['colour'] == first
    time.sleep(0.35)
    assert pane_lists(table.fetch_sync(params, client, cache_namespace='app'))['colour'] == [
        *first,
        pane_option('teal'),
    ]


class RangedPanesClient(PanesClient):
    """`PanesClient` whose `colour` buckets are those of the rows its query keeps: `price` above 8 (`gt` 8 or `gte` 9)
    is `reddish`, else above 7 `blue` and `reddish` (SPEC-R8.4)."""

    def search(self, *, index: str, body: Mapping[str, Any]) -> Mapping[str, Any]:
        query = json.dumps(body.get('query'))
        kept = ['reddish'] if '"gt": 8' in query or '"gte": 9' in query else ['blue', 'reddish']
        self.buckets = {**ITEM_BUCKETS, 'colour.keyword': [bucket(value) for value in kept]}
        return super().search(index=index, body=body)


def test_one_options_cache_on_opensearch_keeps_the_lists_of_each_scope_base_filter_and_column_apart():
    """SPEC-C19.3, PRD-C15: a list shared across scopes or base filters that differ only in a bound value would show a
    user values from documents they may not see; one keyed without the column would answer one column's list for
    another. The base filters are `price >= 8` and `>= 9` (the documents of the scopes), so that their queries are not
    the scopes' queries. With `active` cached, the request listing both searches `colour`'s aggregations alone."""
    cache = OptionsCache(ttl=60)
    client = RangedPanesClient()
    scoped = cached_panes_table(cache, options=('colour',))
    asked = [
        lists_searched(scoped, client, scope={'range': {'price': {'gt': 7}}}),
        lists_searched(scoped, client, scope={'range': {'price': {'gt': 8}}}),
        lists_searched(
            cached_panes_table(cache, options=('colour',), base_filter={'range': {'price': {'gte': 8}}}), client
        ),
        lists_searched(
            cached_panes_table(cache, options=('colour',), base_filter={'range': {'price': {'gte': 9}}}), client
        ),
    ]
    above_7 = [pane_option('blue'), pane_option('reddish')]
    above_8 = [pane_option('reddish')]
    assert [pane_lists(response)['colour'] for response, _ in asked] == [above_7, above_8, above_7, above_8]
    assert [len(searches) for _, searches in asked] == [1, 1, 1, 1]
    both = cached_panes_table(cache)
    _, active_searched = lists_searched(both, client, 'id', 'active')
    response, colour_searched = lists_searched(both, client, 'id', 'colour', 'active')
    assert set(pane_lists(response)) == {'colour', 'active'}
    assert len(active_searched) == 1
    [colour_search] = colour_searched
    assert terms_of(colour_search) == {('colour.keyword', 1001)}
    assert len(colour_search.get('aggs', colour_search.get('aggregations', {}))) == 2


def test_a_scope_value_and_its_text_never_share_a_cached_list():
    """SPEC-C19.10, PRD-C15: the key wrote a value JSON has no form for by its `str`, so a server's scope of
    `Decimal('1.10')` and one of the text `'1.10'` shared one key, and the second scope was answered the first one's
    list, though opensearch-py sends the first as the number 1.1, which a keyword field does not hold as `1.10`. Keyed
    by its `repr`, it shared one with the text `"Decimal('1.10')"`."""
    cache = OptionsCache(ttl=60)
    client = PanesClient()
    scoped = cached_panes_table(cache, options=('colour',))
    values = (Decimal('1.10'), '1.10', repr(Decimal('1.10')))  # its text, and the text of its repr
    asked = [lists_searched(scoped, client, scope={'term': {'code': value}}) for value in values]
    assert [len(searches) for _, searches in asked] == [1, 1, 1]


def test_a_cached_column_over_max_options_on_opensearch_is_not_searched_again_and_warns_once_per_ttl(
    caplog: pytest.LogCaptureFixture,
):
    """SPEC-C19.4, PRD-R8: the column over `max_options` is kept as such, so the second request neither searches it
    nor logs the WARNING again, and still answers no list for it. Catches an over-the-bound column left out of the
    cache and a cached one answered as an empty list."""
    table = cached_panes_table(OptionsCache(ttl=60), max_options=3)
    client = PanesClient(other={'colour.keyword': 1})
    client.buckets = {**ITEM_BUCKETS, 'colour.keyword': ITEM_BUCKETS['colour.keyword'][:3]}
    with caplog.at_level(logging.DEBUG, logger='datatables_backend'):
        first, first_searched = lists_searched(table, client)
        warned = [record.msg for record in caplog.records]
        caplog.clear()
        second, second_searched = lists_searched(table, client)
    assert (warned, [record.msg for record in caplog.records]) == (['datatables_too_many_options'], [])
    assert (set(pane_lists(first)), set(pane_lists(second))) == ({'active'}, {'active'})
    assert (len(first_searched), second_searched) == (1, [])


def test_a_column_over_max_options_counts_one_against_max_values_before_and_after_a_clear():
    """SPEC-C19.5, PRD-C19: with room for one value, the column that has too many for a list is still kept as such, so it
    is searched and warned of once; a second table's drops it, and does after `clear()` too. Counted as more, it would
    never be kept; a `clear()` that left the count wrong would move the bound for good."""
    cache = OptionsCache(ttl=60, max_values=1)
    client = PanesClient(other={'colour.keyword': 1})
    client.buckets = {**ITEM_BUCKETS, 'colour.keyword': ITEM_BUCKETS['colour.keyword'][:3]}
    first, second = (
        cached_panes_table(cache, options=('colour',), max_options=3, base_filter={'term': {'site': site}})
        for site in (1, 2)
    )
    for _ in range(2):
        searched = [len(lists_searched(table, client)[1]) for table in (first, first, second, first)]
        assert searched == [1, 0, 1, 1]
        cache.clear()


@pytest.mark.parametrize('given', [TotalCache(), object()], ids=['total-cache', 'plain-object'])
def test_an_options_cache_that_is_no_options_cache_fails_when_the_search_table_is_built(given: Any):
    """SPEC-C19.6: found at start-up, naming the class to give, as on SQL."""
    with pytest.raises(TypeError, match='OptionsCache'):
        cached_panes_table(given)


def test_a_cleared_options_cache_on_opensearch_searches_the_lists_again():
    """SPEC-C19.6: `clear()` shows a change at once (PRD-C19). Searched, cached, cleared, searched again."""
    cache = OptionsCache(ttl=60)
    table = cached_panes_table(cache)
    client = PanesClient()
    sent = [len(lists_searched(table, client)[1]), len(lists_searched(table, client)[1])]
    cache.clear()
    sent.append(len(lists_searched(table, client)[1]))
    assert sent == [1, 0, 1]


async def test_the_async_fetch_searches_only_the_lists_the_cache_lacks():
    """SPEC-C19.3 through `fetch`, which builds its list search by its own lines: with `active` cached, the request
    listing both sends `colour`'s aggregations alone."""
    cache = OptionsCache(ttl=60)
    table = cached_panes_table(cache)
    client = AsyncPanesClient()
    await table.fetch(request('id', 'active', **PANE_OPTIONS), client, cache_namespace='app')
    response = await table.fetch(request('id', 'colour', 'active', **PANE_OPTIONS), client, cache_namespace='app')
    assert set(pane_lists(response)) == {'colour', 'active'}
    [_, colour_search] = list_searches(client)
    assert terms_of(colour_search) == {('colour.keyword', 1001)}


def test_tables_with_different_max_options_on_opensearch_keep_their_own_lists():
    """SPEC-C19.7: with one cache, the table whose `max_options` is 3 keeps `colour` as over the bound; a table with
    the default must still list it."""
    cache = OptionsCache(ttl=60)
    client = PanesClient()
    capped, _ = lists_searched(cached_panes_table(cache, options=('colour',), max_options=3), client)
    whole, searched = lists_searched(cached_panes_table(cache, options=('colour',)), client)
    assert capped.searchPanes is None
    assert len(pane_lists(whole)['colour']) == len(ITEM_BUCKETS['colour.keyword'])
    assert len(searched) == 1


def test_a_list_search_that_missed_a_shard_keeps_nothing():
    """SPEC-C19.8, PRD-E9: a list read from an answer that missed a shard raises, and is not kept: the next request
    searches again, rather than answering a partial list for a whole TTL."""
    cache = OptionsCache(ttl=60)
    table = cached_panes_table(cache)
    with pytest.raises(PartialResultError):
        lists_searched(table, PanesClient(list_shards={'total': 2, 'successful': 1, 'failed': 1}))
    _, searched = lists_searched(table, PanesClient())
    assert len(searched) == 1


class OneInexactClient(PanesClient):
    """`PanesClient`, and only ``field``'s `terms` answer says a shard may have counted it wrong; none for None."""

    def __init__(self, field: str | None, **options: Any):
        super().__init__(**options)
        self.field = field

    def answered(self, aggregations: Mapping[str, Any]) -> dict[str, Any]:
        answered = super().answered(aggregations)
        for name, aggregation in aggregations.items():
            if aggregation.get('terms', {}).get('field') == self.field:
                answered[name]['doc_count_error_upper_bound'] = 1
        return answered


def test_a_list_search_with_an_inexact_list_keeps_none_of_its_lists():
    """PRD-C19, PRD-E9: a list search whose last list may be counted wrong raises, and keeps none of its lists, not
    even the exact one read before it: the next request searches both again. Catches a list kept as it is read. One
    client answers both requests, as the cache keys a list by the client's documents."""
    table = cached_panes_table(OptionsCache(ttl=60))
    client = OneInexactClient('active')
    with pytest.raises(PartialResultError):
        lists_searched(table, client)
    client.field = None
    _, searched = lists_searched(table, client)
    assert [terms_of(body) for body in searched] == [terms_of(list_searches(client)[0])]


# -- SearchPanes' cascade and view-total counts (PRD-R8) ---

#: SearchPanes' `searchPanes_options` in its cascade mode (decision 022)
PANE_CASCADE: dict[str, Any] = {'searchPanes_options': {'cascade': True, 'viewCount': True, 'viewTotal': False}}


class SequencedPanesClient(Client):
    """`Client`, and each search that asks for aggregations is answered by the next of ``answers`` in turn: the
    lists' search, then the counts'. A search with aggregations beyond the answers fails the test."""

    def __init__(self, *answers: PanesClient, **options: Any):
        super().__init__(**options)
        self.answers = list(answers)

    def search(self, *, index: str, body: Mapping[str, Any]) -> Mapping[str, Any]:
        if not body.get('aggs', body.get('aggregations')):
            return super().search(index=index, body=body)
        self.searches.append(body)
        assert self.answers, 'a search with aggregations beyond those the test answers'
        return self.answers.pop(0).search(index=index, body=body)


class AsyncSequencedPanesClient(SequencedPanesClient):
    async def search(self, *, index: str, body: Mapping[str, Any]) -> Mapping[str, Any]:  # type: ignore[override]
        return SequencedPanesClient.search(self, index=index, body=body)

    async def count(self, *, index: str, body: Mapping[str, Any]) -> Mapping[str, Any]:  # type: ignore[override]
        return SequencedPanesClient.count(self, index=index, body=body)


def aggregations_of(body: Mapping[str, Any]) -> Mapping[str, Any]:
    """The aggregations of a search, or those an aggregation holds."""
    return body.get('aggs', body.get('aggregations', {}))


def counted_entries(response: DTResponse) -> dict[str, dict[str | None, tuple[int, int]]]:
    """Each list's (`total`, `count`) by value, None the empty entry."""
    return {
        name: {entry['value']: (entry['total'], entry['count']) for entry in entries}
        for name, entries in pane_lists(response).items()
    }


#: SPEC-R8.11's request (`active` `true`, changed last) with a global search and a second pane, `colour` `red`
ACTIVE_CHANGED_LAST: dict[str, Any] = {
    'search': {'value': 'apple'},
    'searchPanes': {'active': ['true'], 'colour': ['red']},
    'searchPanesLast': 'active',
}
#: A counts search's answer: row 1 under the request (`active` counted without its own selection: rows 1 and 4)
COUNT_BUCKETS: dict[str, list[dict[str, Any]]] = {
    'colour.keyword': [bucket('red')],
    'price': [bucket(7)],
    'active': [bucket(True, 2)],
    'note.keyword': [],
}
COUNT_EMPTY = {'colour': 0, 'price': 0, 'active': 0, 'note': 1}
#: The lists of the answer to ACTIVE_CHANGED_LAST: the totals of ITEM_BUCKETS, the counts of COUNT_BUCKETS; a value
#: with no bucket counts 0
ACTIVE_CHANGED_LAST_COUNTS: dict[str, dict[str | None, tuple[int, int]]] = {
    'colour': {'RED': (1, 0), 'blue': (1, 0), 'red': (1, 1), 'reddish': (1, 0)},
    'price': {'7': (1, 1), '8': (1, 0), '17': (1, 0), None: (1, 0)},
    'active': {'false': (1, 0), 'true': (2, 2), None: (1, 0)},
    'note': {'5" pipe': (1, 0), 'x_y': (1, 0), None: (2, 1)},
}


def assert_counts_search_holds_the_last_selection_once(client: SequencedPanesClient) -> None:
    """SPEC-R8.16's shape for ACTIVE_CHANGED_LAST under PANE_SCOPE: the counts are the last search, of `size` 0, after
    the lists'; its query is the request's without `active`'s selection; `active`'s `terms` and empty-entry
    aggregations are at the top beside one `filter` aggregation, which holds `active`'s selection and every other
    listed column's aggregations, each `terms` aggregation as the lists' (SPEC-R8.10)."""
    without_last = PanesClient()
    others = {**ACTIVE_CHANGED_LAST, 'searchPanes': {'colour': ['red']}}
    del others['searchPanesLast']
    panes_table.fetch_sync(request(*PANE_NAMES, **others), without_last, scope=PANE_SCOPE)
    [selection] = pane_clauses({'active': ['true']})
    _, counts = list_searches(client)
    assert client.searches[-1] is counts
    assert counts['size'] == 0
    assert counts['query'] == without_last.searches[0]['query']
    top = aggregations_of(counts)
    [wrapper] = [aggregation for aggregation in top.values() if aggregations_of(aggregation)]
    assert wrapper['filter'] == selection
    assert (terms_of(counts), len(top)) == ({('active', 1001)}, 3)
    assert terms_of(wrapper) == {('colour.keyword', 1001), ('price', 1001), ('note.keyword', 1001)}
    assert len(aggregations_of(wrapper)) == 6


def test_the_counts_search_holds_the_last_panes_selection_once_in_a_filter_aggregation():
    """SPEC-R8.16, SPEC-R8.11: the selection of the pane changed last is left out of its own counts only, so it
    wraps the others' aggregations once instead of being copied into each (a selection of 256 values per column would
    count against PRD-C17's clauses). Catches the selection kept in the query (`active` would count only `true`), left
    out of every column, wrapped around `active` itself, or counts read from the lists' search; the answer's buckets
    are attached to the cached or searched lists' entries, a value with no bucket counting 0. The pane is named by a
    text of its own, as a request's body does, so a pane known only by the same object is caught too."""
    client = SequencedPanesClient(PanesClient(), PanesClient(COUNT_BUCKETS, COUNT_EMPTY))
    params = request(*PANE_NAMES, **decoded(ACTIVE_CHANGED_LAST), **PANE_CASCADE)
    response = panes_table.fetch_sync(params, client, scope=PANE_SCOPE)
    assert_counts_search_holds_the_last_selection_once(client)
    assert counted_entries(response) == ACTIVE_CHANGED_LAST_COUNTS


async def test_the_async_fetch_sends_the_counts_search_too():
    """SPEC-R8.16 through `fetch`, which sends its searches by its own lines."""
    client = AsyncSequencedPanesClient(PanesClient(), PanesClient(COUNT_BUCKETS, COUNT_EMPTY))
    params = request(*PANE_NAMES, **ACTIVE_CHANGED_LAST, **PANE_CASCADE)
    response = await panes_table.fetch(params, client, scope=PANE_SCOPE)
    assert_counts_search_holds_the_last_selection_once(client)
    assert counted_entries(response) == ACTIVE_CHANGED_LAST_COUNTS


def test_the_last_panes_selection_is_left_out_behind_a_column_search_and_another_pane():
    """SPEC-R8.16: the selection left out is the last pane's wherever it sits among the clauses: here behind a column
    search, a ColumnControl search and the pane `colour`. Dropping the clause at the wrong place would drop a column
    search, or `colour`'s selection, from the counts instead."""
    searches: dict[str, Any] = {
        'column_search': {'name': {'value': 'apple'}},
        'flags': {'note': {'columnControl': {'search': {'value': 'pipe', 'logic': 'contains', 'type': 'text'}}}},
    }
    panes = {'colour': ['red'], 'active': ['true']}
    client = SequencedPanesClient(PanesClient(), PanesClient(COUNT_BUCKETS, COUNT_EMPTY))
    params = request(*PANE_NAMES, **searches, searchPanes=panes, searchPanesLast='active', **PANE_CASCADE)
    response = panes_table.fetch_sync(params, client, scope=PANE_SCOPE)
    assert response.error is None, response.error
    without_last = PanesClient()
    panes_table.fetch_sync(
        request(*PANE_NAMES, **searches, searchPanes={'colour': ['red']}), without_last, scope=PANE_SCOPE
    )
    [selection] = pane_clauses({'active': ['true']})
    _, counts = list_searches(client)
    assert counts['query'] == without_last.searches[0]['query']
    [wrapper] = [aggregation for aggregation in aggregations_of(counts).values() if aggregations_of(aggregation)]
    assert wrapper['filter'] == selection


def test_a_last_pane_that_is_the_only_filter_counts_its_own_list_under_every_document():
    """SPEC-R8.16: with the last pane's selection the only clause, on a table with no base filter and no scope, the
    counts query left is `match_all`; keeping the selection there would count `active` `true` alone in its own
    list."""
    table = SearchTable('docs', PANE_COLUMNS, unique_key='id')
    client = SequencedPanesClient(PanesClient(), PanesClient(COUNT_BUCKETS, COUNT_EMPTY))
    params = request(*PANE_NAMES, searchPanes={'active': ['true']}, searchPanesLast='active', **PANE_CASCADE)
    assert table.fetch_sync(params, client).error is None
    _, counts = list_searches(client)
    assert counts['query'] == {'match_all': {}}


@pytest.mark.parametrize(
    'last',
    [
        {},
        {'searchPanesLast': 'nope'},
        {'searchPanesLast': 'made', 'searchPanes': {'colour': ['red'], 'made': ['2024-03-05']}},
    ],
    ids=['absent', 'no-such-pane', 'pane-with-no-list'],
)
def test_with_no_last_pane_to_leave_out_every_columns_counts_are_at_the_top_under_the_whole_request(
    last: dict[str, Any],
):
    """SPEC-R8.16: with nothing to leave out, the counts search is the whole request's query with every listed
    column's aggregations at the top, as the lists' search has them: a `filter` aggregation here would be a selection
    left out that the request did not name (a pane with no list, `made`, is no listed column)."""
    body = {'search': {'value': 'apple'}, 'searchPanes': {'colour': ['red']}, **last}
    client = SequencedPanesClient(PanesClient(), PanesClient(COUNT_BUCKETS, COUNT_EMPTY))
    response = panes_table.fetch_sync(request(*PANE_NAMES, **body, **PANE_CASCADE), client)
    assert response.error is None, response.error
    page = client.searches[0]
    lists, counts = list_searches(client)
    assert counts['size'] == 0
    assert counts['query'] == page['query']
    assert terms_of(counts) == terms_of(lists)
    assert not [aggregation for aggregation in aggregations_of(counts).values() if aggregations_of(aggregation)]
    assert len(aggregations_of(counts)) == 8


def test_opensearch_counts_are_one_more_search_only_when_they_can_differ_from_the_totals():
    """SPEC-R8.14: a request in cascade mode that filters nothing, and a filtered one in the default mode, send the
    lists' search alone and answer `count` equal to `total`; a filtered one in cascade mode sends the counts as one
    more search after it. Catches counts searched on every request, never, or before the lists."""
    for body, modes in (({}, PANE_CASCADE), ({'search': {'value': 'apple'}}, PANE_OPTIONS)):
        client = SequencedPanesClient(PanesClient())
        response = panes_table.fetch_sync(request(*PANE_NAMES, **body, **modes), client)
        assert len(list_searches(client)) == 1
        assert all(
            total == count for entries in counted_entries(response).values() for total, count in entries.values()
        )
    client = SequencedPanesClient(PanesClient(), PanesClient(COUNT_BUCKETS, COUNT_EMPTY))
    response = panes_table.fetch_sync(request(*PANE_NAMES, search={'value': 'apple'}, **PANE_CASCADE), client)
    lists, counts = list_searches(client)
    assert client.searches[-1] is counts
    assert (terms_of(lists), counts['size']) == (terms_of(counts), 0)
    assert counted_entries(response)['colour']['red'] == (1, 1)


@pytest.mark.parametrize(
    'answer',
    [
        {'error_bound': 1},
        {'list_shards': {'total': 2, 'successful': 1, 'failed': 1}},
        {'list_shards': None},
    ],
    ids=['error-bound', 'failed-shard', 'unreadable-shards'],
)
def test_counts_not_known_to_be_whole_raise(answer: dict[str, Any]):
    """SPEC-R8.16, PRD-E9: a count that may be wrong, or that misses a shard, would hide an option SearchPanes should
    show (cascade hides a count of 0), with no sign."""
    client = SequencedPanesClient(PanesClient(), PanesClient(COUNT_BUCKETS, COUNT_EMPTY, **answer))
    with pytest.raises(PartialResultError):
        panes_table.fetch_sync(request(*PANE_NAMES, search={'value': 'apple'}, **PANE_CASCADE), client)


def test_a_column_over_the_cap_gets_no_list_and_is_not_counted(caplog: pytest.LogCaptureFixture):
    """SPEC-R8.16: a column over `max_options` in the lists' search gets no list, so the counts search does not
    aggregate it (work for nothing shown); one whose counts come back over the cap (a cached list older than its
    column) gets no list either, with the WARNING, rather than a list cut to the cap."""
    capped = cached_panes_table(None, max_options=3)
    over = PanesClient(other={'colour.keyword': 1})
    client = SequencedPanesClient(over, PanesClient(COUNT_BUCKETS, COUNT_EMPTY))
    with caplog.at_level(logging.WARNING, logger='datatables_backend'):
        response = capped.fetch_sync(request(*PANE_NAMES, search={'value': 'apple'}, **PANE_CASCADE), client)
    assert set(pane_lists(response)) == {'active'}
    _, counts = list_searches(client)
    assert terms_of(counts) == {('active', 4)}
    within = {**ITEM_BUCKETS, 'colour.keyword': ITEM_BUCKETS['colour.keyword'][:3]}
    beyond = {**COUNT_BUCKETS, 'colour.keyword': ITEM_BUCKETS['colour.keyword']}
    client = SequencedPanesClient(PanesClient(within), PanesClient(beyond, COUNT_EMPTY))
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger='datatables_backend'):
        response = capped.fetch_sync(request(*PANE_NAMES, search={'value': 'apple'}, **PANE_CASCADE), client)
    assert set(pane_lists(response)) == {'active'}
    assert [record.msg for record in caplog.records] == ['datatables_too_many_options']


def test_counts_on_opensearch_are_searched_on_every_request_and_attached_to_a_cached_list():
    """SPEC-C19.9: counts depend on the request, so they are never cached: the second request sends the counts search
    again and no lists' search. Its buckets hold `teal`, which the cached list lacks, so `teal` is not listed, and
    `red` counts 2 while its cached `total` says 1. A request with `cascade` that filters nothing sends no search with
    aggregations and answers the cached totals as counts."""
    table = cached_panes_table(OptionsCache(ttl=60))
    newer = {
        'colour.keyword': [bucket('red', 2), bucket('RED'), bucket('teal')],
        'active': [bucket(True, 4), bucket(False)],
    }
    client = SequencedPanesClient(
        PanesClient(), PanesClient(COUNT_BUCKETS, COUNT_EMPTY), PanesClient(newer, {'colour': 0, 'active': 1})
    )
    params = request(*PANE_NAMES, searchPanes={'active': ['true']}, searchPanesLast='active', **PANE_CASCADE)
    table.fetch_sync(params, client, cache_namespace='app')
    assert len(list_searches(client)) == 2
    second = table.fetch_sync(params, client, cache_namespace='app')
    assert len(list_searches(client)) == 3
    assert counted_entries(second) == {
        'colour': {'RED': (1, 1), 'blue': (1, 0), 'red': (1, 2), 'reddish': (1, 0)},
        'active': {'false': (1, 1), 'true': (2, 4), None: (1, 1)},
    }
    unfiltered = table.fetch_sync(request(*PANE_NAMES, **PANE_CASCADE), client, cache_namespace='app')
    assert len(list_searches(client)) == 3
    assert counted_entries(unfiltered) == {
        'colour': {'RED': (1, 1), 'blue': (1, 1), 'red': (1, 1), 'reddish': (1, 1)},
        'active': {'false': (1, 1), 'true': (2, 2), None: (1, 1)},
    }


# -- ColumnControl's and SearchBuilder's option lists (PRD-R8) ---

#: Every column `panes_table` lists, and the columns SPEC-R8.18 to SPEC-R8.21 declare `options=True`
PANE_LISTED = ('colour', 'price', 'active', 'note')
EXTENSION_LISTED = ('colour', 'active', 'note')
#: The empty entry of a ColumnControl list: ColumnControl sends `''` back, which PRD-F45 reads as empty
EMPTY_ENTRY: dict[str, Any] = {'label': '', 'value': ''}


def list_entry(value: str, label: str | None = None) -> dict[str, Any]:
    return {'label': value if label is None else label, 'value': value}


#: SPEC-R8.18's ColumnControl lists from ITEM_BUCKETS, and SPEC-R8.21's SearchBuilder lists (no empty entry)
CC_COLOUR = [list_entry('RED'), list_entry('blue'), list_entry('red'), list_entry('reddish')]
CC_ACTIVE = [list_entry('false'), list_entry('true'), EMPTY_ENTRY]
CC_NOTE = [list_entry('5" pipe', label='5&quot; pipe'), list_entry('x_y'), EMPTY_ENTRY]
CC_LISTS = {'colour': CC_COLOUR, 'active': CC_ACTIVE, 'note': CC_NOTE}
SB_LISTS = {'colour': CC_COLOUR, 'active': CC_ACTIVE[:-1], 'note': CC_NOTE[:-1]}


def column_control(response: DTResponse) -> dict[str, list[dict[str, Any]]]:
    """ColumnControl's lists of an answer, refused or not, each entry as a dict."""
    assert response.columnControl is not None, 'the answer carries no ColumnControl lists'
    return {key: [option.model_dump() for option in entries] for key, entries in response.columnControl.items()}


def search_builder(response: DTResponse) -> dict[str, list[dict[str, Any]]]:
    """SearchBuilder's lists of an answer, each entry as a dict."""
    assert response.error is None, response.error
    assert response.searchBuilder is not None, 'the answer carries no SearchBuilder lists'
    return {key: [option.model_dump() for option in entries] for key, entries in response.searchBuilder.options.items()}


def test_column_control_lists_on_opensearch_come_on_every_request_from_one_list_search_after_the_page():
    """SPEC-R8.18, SPEC-R8.10: a request without `searchPanes_options` gets ColumnControl's lists, from the one list
    search after the page under the base filter and the scope (not the request's search), `''` the empty entry and
    the label escaped. With `searchPanes_options` too, the lists are the same, SearchPanes' keep their own form, and
    the one list search feeds both."""
    table = cached_panes_table(None, options=EXTENSION_LISTED)
    unfiltered = PanesClient()
    table.fetch_sync(request(*PANE_NAMES), unfiltered, scope=PANE_SCOPE)
    client = PanesClient()
    params = request(*PANE_NAMES, search={'value': 'apple'})
    response = table.fetch_sync(params, client, scope=PANE_SCOPE)
    assert response.error is None, response.error
    assert column_control(response) == CC_LISTS
    assert (response.searchPanes, response.searchBuilder) == (None, None)
    _, lists = client.searches
    assert list_searches(client) == [lists]
    assert lists['query'] == unfiltered.searches[0]['query']
    assert terms_of(lists) == {('colour.keyword', 1001), ('active', 1001), ('note.keyword', 1001)}
    client = PanesClient()
    both = table.fetch_sync(request(*PANE_NAMES, **PANE_OPTIONS), client)
    assert column_control(both) == CC_LISTS
    assert pane_lists(both)['note'] == [
        pane_option('5" pipe', label='5&quot; pipe'),
        pane_option('x_y'),
        empty_pane_option(2),
    ]
    assert len(list_searches(client)) == 1


def test_column_control_lists_on_opensearch_are_keyed_by_name_else_data_and_the_first_column_of_a_key_wins(
    caplog: pytest.LogCaptureFixture,
):
    """SPEC-R8.19: ColumnControl looks a list up by `name`, then `data` (decision 023); two request columns of one
    `name` share the first one's key; a request listing no `options` column gets no key, and a column over
    `max_options` no entry, with one WARNING."""
    colour = cached_panes_table(None, options=('colour',))

    def keys(flags: dict[str, dict[str, Any]]) -> set[str]:
        return set(column_control(colour.fetch_sync(request(*PANE_NAMES, flags=flags), PanesClient())))

    assert keys({'colour': {'name': 'shade'}}) == {'shade'}
    assert keys({'colour': {'data': 'tint', 'name': 'colour'}}) == {'colour'}
    assert keys({'colour': {'name': ''}}) == {'colour'}
    both = cached_panes_table(None, options=('colour', 'note'))
    named_x = {'note': {'name': 'x'}, 'colour': {'name': 'x'}}
    shared = both.fetch_sync(request('id', 'note', 'colour', flags=named_x), PanesClient())
    assert column_control(shared) == {'x': CC_NOTE}
    client = PanesClient()
    none = panes_table.fetch_sync(request('id', 'name'), client)
    assert (none.error, none.columnControl, 'columnControl' in none.to_dict()) == (None, None, False)
    assert list_searches(client) == []
    capped = cached_panes_table(None, options=('colour',), max_options=3)
    with caplog.at_level(logging.DEBUG, logger='datatables_backend'):
        over = capped.fetch_sync(request(*PANE_NAMES), PanesClient(other={'colour.keyword': 1}))
    assert (over.columnControl, over.to_dict()['columnControl']) == ({}, {})
    assert [record.msg for record in caplog.records] == ['datatables_too_many_options']


def test_panes_of_two_request_columns_of_one_name_are_both_listed_and_a_refusal_reads_columncontrols_alone():
    """SPEC-R8.1, SPEC-R8.19, SPEC-R8.20: two request columns of one `name` share one ColumnControl list, the first
    one's, but each is a pane of its own by its `data`: an answer lists both, and a refusal, before the page or by the
    counts, reads ColumnControl's one list alone. Catches the lists of a refusal read for an answer (a pane without its
    list fails the request), and an answer's read for a refusal, which carries no pane."""
    both = cached_panes_table(None, options=('colour', 'note'), max_result_window=3)
    named_x = {'note': {'name': 'x'}, 'colour': {'name': 'x'}}

    def answered(**body: Any) -> tuple[DTResponse, Mapping[str, Any]]:
        client = PanesClient()
        params = request('id', 'note', 'colour', flags=named_x, **{'length': 3, **PANE_OPTIONS, **body})
        response = both.fetch_sync(params, client)
        [lists] = list_searches(client)
        return response, lists

    assert set(pane_lists(answered()[0])) == {'note', 'colour'}
    for body, code in (
        ({'searchPanes': {'nope': ['x']}}, 'invalid_filter'),
        ({'start': 4}, 'page_out_of_range'),
    ):
        response, lists = answered(**body)
        refused(response, code)
        assert column_control(response) == {'x': CC_NOTE}
        assert terms_of(lists) == {('note.keyword', 1001)}, code


@pytest.mark.parametrize(
    ('body', 'code'),
    [({'searchPanes': {'nope': ['x']}}, 'invalid_filter'), (criterion('price', '=', 'abc'), 'invalid_number')],
    ids=['undeclared-pane', 'searchbuilder-number'],
)
def test_a_refused_answer_on_opensearch_carries_column_controls_lists_read_under_the_base_filter_and_the_scope(
    body: dict[str, Any], code: str
):
    """SPEC-R8.20: an answer without ColumnControl's key empties its list and drops the user's ticks (decision 023),
    so a refusal before the page carries the lists, from one list search under the base filter and the scope, as an
    answer's (SPEC-R8.4); one without them would offer values the user may not see. With the options cache holding the
    list, nothing is sent."""
    table = cached_panes_table(None, options=('colour',))
    unfiltered = PanesClient()
    table.fetch_sync(request(*PANE_NAMES), unfiltered, scope=PANE_SCOPE)
    client = PanesClient()
    response = table.fetch_sync(request(*PANE_NAMES, **body), client, scope=PANE_SCOPE)
    refused(response, code)
    assert column_control(response) == {'colour': CC_COLOUR}
    [lists] = client.searches
    assert lists['query'] == unfiltered.searches[0]['query']
    assert terms_of(lists) == {('colour.keyword', 1001)}
    cached = cached_panes_table(OptionsCache(ttl=60), options=('colour',))
    cached.fetch_sync(request(*PANE_NAMES), PanesClient(), cache_namespace='cluster')  # two clients of one cluster
    client = PanesClient()
    response = cached.fetch_sync(request(*PANE_NAMES, **body), client, cache_namespace='cluster')
    refused(response, code)
    assert column_control(response) == {'colour': CC_COLOUR}
    assert (client.searches, client.counts) == ([], [])


def test_searchbuilder_lists_on_opensearch_come_with_searchbuilder_options_keyed_by_data_without_an_empty_entry():
    """SPEC-R8.21: SearchBuilder reads a list by `data` (decision 017), so `tint`, not the `name` `colour` that keys
    ColumnControl's; it has its own `null` condition, so no empty entry. With `max_options=3` `colour` has no entry
    and the others keep theirs; without the table option there is no key."""
    table = cached_panes_table(None, options=EXTENSION_LISTED, searchbuilder_options=True)
    tint = {'colour': {'data': 'tint', 'name': 'colour'}}
    lists = search_builder(table.fetch_sync(request(*PANE_NAMES, flags=tint), PanesClient()))
    assert lists == {'tint': SB_LISTS['colour'], 'active': SB_LISTS['active'], 'note': SB_LISTS['note']}
    capped = cached_panes_table(None, options=EXTENSION_LISTED, searchbuilder_options=True, max_options=3)
    over = capped.fetch_sync(request(*PANE_NAMES), PanesClient(other={'colour.keyword': 1}))
    assert search_builder(over) == {'active': SB_LISTS['active'], 'note': SB_LISTS['note']}
    off = cached_panes_table(None, options=EXTENSION_LISTED).fetch_sync(request(*PANE_NAMES), PanesClient())
    assert off.error is None, off.error
    assert (off.searchBuilder, 'searchBuilder' in off.to_dict()) == (None, False)


@pytest.mark.parametrize('given', ['yes', 1], ids=['text', 'one'])
def test_searchbuilder_options_that_is_no_bool_fails_when_the_search_table_is_built(given: Any):
    """SPEC-R8.21: found at start-up, naming the option, as on SQL."""
    with pytest.raises(TypeError, match='searchbuilder_options'):
        SearchTable('docs', PANE_COLUMNS, unique_key='id', searchbuilder_options=given)


def test_an_answer_on_opensearch_holds_exactly_the_keys_of_the_lists_it_carries():
    """SPEC-R5.2: SearchPanes' lists come with ColumnControl's, SearchBuilder's with the table option, and each holds
    only its own `options`."""
    base = {'draw', 'recordsTotal', 'recordsFiltered', 'data'}
    panes = panes_table.fetch_sync(request(*PANE_NAMES, **PANE_OPTIONS), PanesClient()).to_dict()
    assert set(panes) == base | {'searchPanes', 'columnControl'}
    assert set(panes['searchPanes']) == {'options'}
    builder = cached_panes_table(None, searchbuilder_options=True).fetch_sync(request(*PANE_NAMES), PanesClient())
    assert set(builder.to_dict()) == base | {'columnControl', 'searchBuilder'}
    assert set(builder.to_dict()['searchBuilder']) == {'options'}


def test_one_list_search_on_opensearch_feeds_searchpanes_columncontrol_and_searchbuilder():
    """SPEC-R8.22: the three keys come from one list search (SPEC-R8.10); a search per key would double or triple the
    cost of every draw (decision 021). With an options cache holding the lists, none is sent."""
    for cache in (None, OptionsCache(ttl=60)):
        table = cached_panes_table(cache, searchbuilder_options=True)
        client = PanesClient()
        for _ in range(2):
            response = table.fetch_sync(request(*PANE_NAMES, **PANE_OPTIONS), client, cache_namespace='app')
            assert set(pane_lists(response)) == set(column_control(response)) == set(search_builder(response))
            assert set(search_builder(response)) == {'colour', 'active'}
        assert len(list_searches(client)) == (2 if cache is None else 1)


async def test_the_async_fetch_on_opensearch_answers_column_control_and_searchbuilder_lists_and_a_refusals_lists():
    """SPEC-R8.18, SPEC-R8.20, SPEC-R8.21 through `fetch`, which sends its searches and answers its refusals by its own
    lines."""
    table = cached_panes_table(None, options=EXTENSION_LISTED, searchbuilder_options=True, max_result_window=3)
    answered = await table.fetch(request(*PANE_NAMES, length=3), AsyncPanesClient())
    assert (column_control(answered), search_builder(answered)) == (CC_LISTS, SB_LISTS)
    client = AsyncPanesClient()
    mistake = await table.fetch(request(*PANE_NAMES, searchPanes={'nope': ['x']}), client, scope=PANE_SCOPE)
    refused(mistake)
    assert (column_control(mistake), mistake.searchBuilder) == (CC_LISTS, None)
    [lists] = client.searches
    assert lists['query'] == {'bool': {'must': [PUBLISHED, PANE_SCOPE]}}
    beyond = await table.fetch(request(*PANE_NAMES, start=4, length=3), AsyncPanesClient())
    refused(beyond, 'page_out_of_range')
    assert (column_control(beyond), beyond.searchBuilder) == (CC_LISTS, None)


# -- a ranked list of keys (PRD-F48, PRD-O9, PRD-C17, #551) ---
# The reference property (tests/test_reference_opensearch.py) holds a list against the other filters, the list's order,
# a key listed twice or held by no row, an empty list, an applied order and each spelling of no order on a live
# cluster; tests/test_opensearch_live.py holds what the cluster matches for each mapping of the key. These tests pin
# what is sent, how the hits the stand-in answers are ranked, and the app's mistakes. The names the library gives its
# clauses are its own: the stand-in reads them from the body it is sent, and no test pins their form.


def is_named_term(clause: Mapping[str, Any]) -> bool:
    """Whether ``clause`` is a `term` on one field that carries only a `value` and a `_name`."""
    if set(clause) != {'term'} or len(clause['term']) != 1:
        return False
    [spec] = clause['term'].values()
    return isinstance(spec, Mapping) and set(cast('Mapping[str, Any]', spec)) == {'value', '_name'}


def is_ranked(clause: Mapping[str, Any]) -> bool:
    """Whether ``clause`` is a ranked list: a `bool` of named `term` clauses only, of which one must match."""
    inner = clause.get('bool')
    if not isinstance(inner, Mapping) or set(cast('Mapping[str, Any]', inner)) != {'should', 'minimum_should_match'}:
        return False
    should = inner['should']
    return inner['minimum_should_match'] == 1 and bool(should) and all(is_named_term(each) for each in should)


def ranked_terms(query: Mapping[str, Any]) -> list[tuple[str, Any, str]] | None:
    """The `term` clauses of the one ranked list among ``query``'s `must` clauses, each as (field, value, name), in
    the order sent; None when it holds none. Two lists fail the test."""
    must = query.get('bool', {}).get('must', [])
    found = [clause for clause in must if is_ranked(clause)]
    assert len(found) <= 1, must
    if not found:
        return None
    terms: list[tuple[str, Any, str]] = []
    for clause in found[0]['bool']['should']:
        [(field, spec)] = clause['term'].items()
        terms.append((field, spec['value'], spec['_name']))
    return terms


def unranked(query: Mapping[str, Any]) -> list[Any]:
    """``query``'s `must` clauses but its ranked list."""
    return [clause for clause in query['bool']['must'] if not is_ranked(clause)]


class Ranked(Client):
    """A cluster of ``documents`` (each a `_source`, in the order its sort gives them) that answers a search as
    OpenSearch does: the documents a `term` of the ranked list matches (all of them when the query holds no list),
    from `from` for `size`, each hit with the `matched_queries` the cluster reports: the names of the terms whose value
    equals the document's ``key`` once ``fold`` has made both sides (a normalizer's stand-in), the highest place first
    (the cluster's order of the names is not the list's), then ``named``, the names of the app's own queries. Every
    other clause is not evaluated. A search's total, and a count, is the number of those documents. With a ``window``,
    the index's `max_result_window`, it also sorts them by the search's own `sort` and fails a search past the window,
    as the cluster does."""

    def __init__(
        self,
        documents: Sequence[Mapping[str, Any]],
        *,
        key: str = 'id',
        fold: Callable[[Any], Any] = lambda value: value,
        named: Sequence[str] = (),
        window: int | None = None,
    ):
        super().__init__()
        self.window = window
        self.documents = list(documents)
        self.key = key
        self.fold = fold
        self.named = list(named)

    def matching(self, query: Mapping[str, Any]) -> list[tuple[Mapping[str, Any], list[str]]]:
        terms = ranked_terms(query)
        if terms is None:
            return [(document, []) for document in self.documents]
        kept: list[tuple[Mapping[str, Any], list[str]]] = []
        for document in self.documents:
            held = self.fold(document.get(self.key))
            names = [name for _, value, name in terms if self.fold(value) == held]
            if names:
                kept.append((document, names[::-1]))
        return kept

    def search(self, *, index: str, body: Mapping[str, Any]) -> Mapping[str, Any]:
        assert index == 'docs'
        self.searches.append(body)
        kept = self.matching(body['query'])
        start, size = body['from'], body['size']
        if self.window is not None:
            assert start + size <= self.window, f'Result window is too large: {start} + {size}'
            for entry in reversed(body['sort']):  # stable, so the first entry decides
                [(field, how)] = entry.items()
                source = field.removesuffix('.keyword')
                kept.sort(key=lambda each, source=source: each[0][source], reverse=how['order'] == 'desc')
        hits = [
            {'_index': 'docs', '_id': str(number), '_source': document, 'matched_queries': [*names, *self.named]}
            for number, (document, names) in enumerate(kept[start : start + size])
        ]
        total = {'value': len(kept), 'relation': 'eq'}
        return {'timed_out': False, '_shards': SHARDS, 'hits': {'total': total, 'max_score': None, 'hits': hits}}

    def count(self, *, index: str, body: Mapping[str, Any]) -> Mapping[str, Any]:
        assert index == 'docs'
        self.counts.append(body)
        return {'count': len(self.matching(body['query'])), '_shards': SHARDS}


class AsyncRanked(Ranked):
    async def search(self, *, index: str, body: Mapping[str, Any]) -> Mapping[str, Any]:  # type: ignore[override]
        return Ranked.search(self, index=index, body=body)

    async def count(self, *, index: str, body: Mapping[str, Any]) -> Mapping[str, Any]:  # type: ignore[override]
        return Ranked.count(self, index=index, body=body)


#: Each ranked test runs through `fetch_sync` and through `fetch`, which share the flow but not its entry
THROUGH = pytest.mark.parametrize('through', ['sync', 'async'])


def ranked_client(through: str, documents: Sequence[Mapping[str, Any]] = (), **options: Any) -> Ranked:
    return (AsyncRanked if through == 'async' else Ranked)(documents, **options)


def plain_client(through: str) -> Client:
    return AsyncClient() if through == 'async' else Client()


async def fetch_ranked(
    searched: SearchTable, params: DTParams, client: Client, keys: object, **keywords: Any
) -> DTResponse:
    """The answer of `fetch` to ``params`` with the ranked list ``keys`` for a client whose `search` is a coroutine,
    else of `fetch_sync`."""
    if inspect.iscoroutinefunction(client.search):
        return await searched.fetch(params, cast('Any', client), **keywords, **ranking(keys))
    return searched.fetch_sync(params, client, **keywords, **ranking(keys))


def page_searches(client: Client) -> list[Mapping[str, Any]]:
    """The searches that ask for rows: every one but the list searches."""
    return [body for body in client.searches if not body.get('aggs', body.get('aggregations'))]


RANKED_NAMES = ('id', 'title')
#: The documents of `ranked_table`, in the order of its key; `recordsTotal` 5
LETTERS: list[dict[str, Any]] = [{'id': key, 'title': f'T{key}'} for key in 'abcde']


def ranked_table(**options: Any) -> SearchTable:
    """A table keyed by the keyword column `id`, beside a `title` of text+keyword, under PUBLISHED by default."""
    options.setdefault('base_filter', PUBLISHED)
    return SearchTable('docs', [IndexColumn('id', text='keyword'), IndexColumn('title')], unique_key='id', **options)


def row_keys(response: DTResponse) -> list[Any]:
    assert response.error is None, response.error
    return [row['id'] for row in response.data]


@THROUGH
async def test_a_ranked_list_is_one_bool_of_named_terms_beside_the_limits_and_its_page_is_cut_from_one_search(
    through: str,
):
    """PRD-F48, PRD-O9: the list is one `bool` among the `must` clauses beside the base filter and the scope, of one
    named `term` per key on the key's field, one of which must match. Though it is the request's only filter, the total
    is counted apart under the limits alone (PRD-C8's shortcut is not taken). The search reads from `from` 0 as many
    rows as the table's `max_result_window` (50 here), sorted as without a list, and the page (`start` 1, `length` 2)
    is cut from the ranked rows; all rows (`length` -1) are that one search too, with no filtered count before it.
    Catches a list sent as a `terms` (no name, no place), outside the `must` (a `post_filter`, which the counts do not
    see) or replacing a limit, the window sent as `from` and `size` (the page of the key's order, then ranked), the
    total taken from the search, and all rows taking the counted path of PRD-C11."""
    scope = {'term': {'tenant': 'a'}}
    windowed = ranked_table(max_result_window=50)
    keys = ['c', 'a', 'd', 'b']
    params = request(*RANKED_NAMES, start=1, length=2)
    plain = Client()
    windowed.fetch_sync(params, plain, scope=scope)
    client = ranked_client(through, LETTERS)
    response = await fetch_ranked(windowed, params, client, keys, scope=scope)
    assert row_keys(response) == ['a', 'd']
    assert (response.recordsTotal, response.recordsFiltered) == (5, 4)
    [page] = client.searches
    assert page == {**plain.searches[0], 'from': 0, 'size': 50, 'query': page['query']}
    assert unranked(page['query']) == [PUBLISHED, scope]
    terms = ranked_terms(page['query'])
    assert terms is not None
    assert sorted((field, value) for field, value, _ in terms) == [('id', key) for key in 'abcd']
    assert len({name for _, _, name in terms}) == 4
    assert client.counts == [{'query': {'bool': {'must': [PUBLISHED, scope]}}}]
    every = ranked_client(through, LETTERS)
    response = await fetch_ranked(windowed, request(*RANKED_NAMES, start=1, length=-1), every, keys, scope=scope)
    assert row_keys(response) == ['a', 'd', 'b']
    assert [(body['from'], body['size']) for body in every.searches] == [(0, 50)]
    assert every.counts == [{'query': {'bool': {'must': [PUBLISHED, scope]}}}]


@THROUGH
@pytest.mark.parametrize(
    'selected',
    [{}, {'searchPanes': {'active': ['true']}, 'searchPanesLast': 'active'}],
    ids=['the-list-alone', 'beside-the-last-pane'],
)
async def test_a_ranked_list_is_in_the_filtered_count_and_the_searchpanes_counts_and_not_in_the_totals(
    through: str, selected: dict[str, Any]
):
    """PRD-F48, PRD-R8, PRD-C11: in the cascade mode the counts search holds the page's list, also where the pane
    `searchPanesLast` names is left out of it, and so does the filtered count a search answered with a lower bound
    asks for; the list search (each `total`) and the total's count do not. Catches counts read without the list,
    counts not asked for because the list alone is taken for no filter, the last pane's counts rebuilt without the
    list, and totals cut by it."""
    client = AsyncPanesClient() if through == 'async' else PanesClient()
    client.answer['hits']['total']['relation'] = 'gte'
    params = request(*PANE_NAMES, **selected, **PANE_CASCADE)
    response = await fetch_ranked(panes_table, params, client, ['1', '2'])
    assert response.error is None, response.error
    [page] = page_searches(client)
    listed = ranked_terms(page['query'])
    assert listed is not None
    lists, counts = list_searches(client)
    assert ranked_terms(lists['query']) is None
    assert ranked_terms(counts['query']) == listed
    assert sorted(map(json.dumps, client.counts)) == sorted(
        map(json.dumps, [{'query': page['query']}, {'query': lists['query']}])
    )


#: `ranked_table`'s documents as the cluster sorts them by the key: `MiXeD` sorts before the small letters
SPELLED: list[dict[str, Any]] = [{'id': key, 'title': key} for key in ('MiXeD', 'a', 'b', 'mixed', 'z')]
#: The base filter and the scope of the ranking tests, each a query of the app's own that the cluster names too
NAMED_PUBLISHED = {'term': {'published': {'value': True, '_name': 'published'}}}
NAMED_SCOPE = {'term': {'tenant': {'value': 'a', '_name': '0'}}}


@THROUGH
@pytest.mark.parametrize(
    'spelling',
    [{}, {'order': []}, {'order': [{'column': 2, 'dir': 'desc'}]}],
    ids=['no-order', 'an-empty-order', 'every-entry-skipped'],
)
async def test_with_no_applied_order_a_row_ranks_at_the_lowest_place_the_cluster_matched_it(
    through: str, spelling: dict[str, Any]
):
    """PRD-O9, PRD-F48: with no applied order (none, an empty one, or one whose entry is on a nameless column, PRD-P21)
    each row ranks at the lowest place among the list's terms the cluster reports it matched, wherever that place is
    in `matched_queries`: under a normalizer that folds case, `MiXeD` and `mixed` match `MIXED` (place 0) and `mixed`
    (place 4) and rank at 0, in the server's order; `b`, listed twice, ranks at its first place; a key matching
    nothing is ignored; the names of the app's own queries (`published`, `0`, and two that begin as the list's own do
    and end in no number) rank nothing. Catches the first name the
    cluster lists taken for the place, a row ranked by its key's own value (SQL's rule: `MiXeD` last), an app's name
    read as a place, and the list's order applied to an order that was skipped (or not to one)."""
    named = ('published', '0', 'datatables_backend.ranked.x', 'datatables_backend.ranked.²')
    client = ranked_client(through, SPELLED, fold=str.lower, named=named)
    keys = ['MIXED', 'b', 'nothing', 'b', 'mixed', 'a']
    params = request(*RANKED_NAMES, '', flags={'': {'data': None}}, **spelling)
    response = await fetch_ranked(ranked_table(base_filter=NAMED_PUBLISHED), params, client, keys, scope=NAMED_SCOPE)
    assert row_keys(response) == ['MiXeD', 'mixed', 'b', 'a']
    assert (response.recordsTotal, response.recordsFiltered) == (5, 4)


@THROUGH
async def test_with_an_applied_order_a_ranked_list_only_filters_beside_the_global_search(through: str):
    """PRD-O9, PRD-F48, PRD-F1: with an order the rows come as the cluster sorted them, `c` before `a` by `title`
    descending, though the list puts `a` first; the global search is sent as without a list, and the list beside it;
    the page is asked for as without a list, by the same `from`, `size` and `sort`. Catches the rows ranked against the
    user's order, a list that replaces the global search, and the whole window read for a page the cluster can cut."""
    client = ranked_client(through, LETTERS[3::-1])  # d, c, b, a: the order of `title` descending
    params = request(*RANKED_NAMES, search={'value': 'x'}, order=[{'column': 1, 'dir': 'desc'}])
    plain = Client()
    ranked_table().fetch_sync(params, plain)
    response = await fetch_ranked(ranked_table(), params, client, ['a', 'c'])
    assert row_keys(response) == ['c', 'a']
    [page] = client.searches
    [listless] = plain.searches
    assert unranked(page['query']) == listless['query']['bool']['must']
    assert [page[part] for part in ('from', 'size', 'sort')] == [listless[part] for part in ('from', 'size', 'sort')]


class Tag(str):
    """A `str` of the app's own type."""


class Seven(IntEnum):
    SEVEN = 7


#: The range of each whole-number kind a key column may declare (PRD-F48)
WHOLE_KINDS: dict[NumberKind, tuple[int, int]] = {
    'byte': (-128, 127),
    'short': (-32768, 32767),
    'integer': (-(2**31), 2**31 - 1),
    'long': (-(2**63), 2**63 - 1),
    'unsigned_long': (0, 2**64 - 1),
}


def keyed_by(column: Column, **options: Any) -> SearchTable:
    """A table keyed by ``column``, beside a keyword `label`."""
    return SearchTable('docs', [column, IndexColumn('label', text='keyword')], unique_key=column.name, **options)


def keyed_by_number(kind: NumberKind) -> SearchTable:
    return keyed_by(IndexColumn('n', type='number', number=kind))


@THROUGH
@pytest.mark.parametrize(
    ('column', 'keys', 'field', 'sent'),
    [
        pytest.param(
            IndexColumn('code', text='keyword'), ['a\x00b', Tag('t'), 'x'], 'code', ['a\x00b', 't', 'x'], id='keyword'
        ),
        pytest.param(Column('code'), ['a', Tag('b')], 'code.keyword', ['a', 'b'], id='text+keyword'),
        *(
            pytest.param(
                IndexColumn('n', type='number', number=kind), [low, high, Seven.SEVEN], 'n', [low, high, 7], id=kind
            )
            for kind, (low, high) in WHOLE_KINDS.items()
        ),
    ],
)
async def test_each_key_is_sent_as_plain_json_on_the_key_columns_whole_field(
    through: str, column: Column, keys: list[Any], field: str, sent: list[Any]
):
    """PRD-F48: a string key column is matched on its keyword field (a text+keyword column's sub-field), a number key
    column on its own field; each key goes as the plain `str` or `int` it is, a subclass's (an `IntEnum`, a `str` of
    the app's) included, the edges of each whole-number kind and a NUL character in text are answered, and each term
    has a name of its own. Catches a term on the analysed field (no whole value to equal), a kind's edge refused, a NUL
    refused as SQL refuses it (a keyword field holds it), and a subclass sent as itself, which a client's serializer
    may write otherwise."""
    client = plain_client(through)
    response = await fetch_ranked(keyed_by(column), request(column.name, 'label'), client, keys)
    assert response.error is None, response.error
    [page] = client.searches
    terms = ranked_terms(page['query'])
    assert terms is not None
    assert sorted(repr(value) for _, value, _ in terms) == sorted(map(repr, sent))
    assert {(sent_to, type(value)) for sent_to, value, _ in terms} == {(field, type(sent[0]))}
    assert len({name for _, _, name in terms}) == len(sent)


@dataclass(frozen=True)
class RankedMistake:
    """One of PRD-F48's mistakes of the app on OpenSearch: the list, the table it is passed to, the request's
    columns, the exception, and what its message names beside `ranked` (the key's place, the kind, the fix) and must
    not say (the key's value)."""

    keys: object
    error: type[Exception]
    named: tuple[str, ...]
    on: SearchTable = table
    names: tuple[str, ...] = NAMES
    unsaid: tuple[str, ...] = ()


def kind_of_key(kind: NumberKind | None, *named: str) -> RankedMistake:
    """A list for a key column of no key kind (a number column of ``kind``): a `TypeError` naming ``named``."""
    column = IndexColumn('n', type='number', number=kind) if kind else Column('n', type='number', searchable=False)
    return RankedMistake([1], TypeError, named, keyed_by(column), ('n', 'label'))


class Unencoded(str):
    """Text whose own ``encode`` claims any text encodes, as a subclass of the app's might."""

    __slots__ = ()

    def encode(self, encoding: str = 'utf-8', errors: str = 'strict') -> bytes:
        return b''


class Agreeable(int):
    """A whole number whose own comparisons say it is within any range."""

    def __le__(self, other: object) -> bool:
        return True

    def __ge__(self, other: object) -> bool:
        return True


def out_of_range(kind: NumberKind, key: int) -> RankedMistake:
    """A list whose second key ``key`` is outside ``kind``'s range: a `ValueError` naming its place, the kind and the
    range."""
    low, high = WHOLE_KINDS[kind]
    return RankedMistake(
        [low, key], ValueError, ('ranked[1]', kind, str(low), str(high)), keyed_by_number(kind), ('n', 'label')
    )


def key_of_kind(on: SearchTable, names: tuple[str, ...], first: object, key: object, *named: str) -> RankedMistake:
    """A list whose second key ``key`` is not of the key column's kind: a `TypeError` naming its place, ``key``'s type
    and ``named``."""
    return RankedMistake([first, key], TypeError, ('ranked[1]', *named), on, names)


#: What a message about a key column of no key kind names: the kinds a key column is (PRD-F48)
KEY_COLUMN_KINDS = ('string', 'byte', 'unsigned_long')
LONG_KEYED = keyed_by_number('long')
#: A table whose key has two columns
PAIRED = SearchTable(
    'docs', [IndexColumn('a', text='keyword'), IndexColumn('b', text='keyword')], unique_key=('a', 'b')
)

#: PRD-F48's mistakes of the app on OpenSearch: the list's own (shared with SQL), a key column of no key kind, a key of
#: another kind than its column's, a whole number outside its kind's range, text that does not encode as UTF-8, more
#: keys than 256 or than the table's `max_result_window`, and a key of several columns
RANKED_SEARCH_MISTAKES = [
    pytest.param(RankedMistake({'b', 'a'}, TypeError, ('set',)), id='a set, which is no sequence'),
    pytest.param(RankedMistake('ab', TypeError, ('str',)), id='a str'),
    pytest.param(RankedMistake(b'ab', TypeError, ('bytes',)), id='bytes'),
    pytest.param(RankedMistake(bytearray(b'ab'), TypeError, ('bytearray',)), id='a bytearray'),
    pytest.param(RankedMistake(memoryview(b'ab'), TypeError, ('memoryview',)), id='a memoryview'),
    pytest.param(RankedMistake(['a', None], TypeError, ('ranked[1]', 'None')), id='a None key'),
    pytest.param(key_of_kind(table, NAMES, 'a', 7, 'int', 'str'), id='an int key of a string key column'),
    pytest.param(key_of_kind(table, NAMES, 'a', True, 'bool', 'str'), id='a bool key of a string key column'),
    pytest.param(
        key_of_kind(table, NAMES, 'a', uuid.UUID(int=7), 'UUID', 'str'), id='a UUID key of a string key column'
    ),
    pytest.param(
        key_of_kind(LONG_KEYED, ('n', 'label'), 1, 7.0, 'float', 'int'), id='a float key of a whole-number key column'
    ),
    pytest.param(
        key_of_kind(LONG_KEYED, ('n', 'label'), 1, Decimal(7), 'Decimal', 'int'),
        id='a Decimal key of a whole-number key column',
    ),
    pytest.param(
        key_of_kind(LONG_KEYED, ('n', 'label'), 1, '7', 'str', 'int'), id='a str key of a whole-number key column'
    ),
    pytest.param(
        key_of_kind(LONG_KEYED, ('n', 'label'), 1, True, 'bool', 'int'), id='a bool key of a whole-number key column'
    ),
    pytest.param(
        key_of_kind(LONG_KEYED, ('n', 'label'), 1, None, 'None'), id='a None key of a whole-number key column'
    ),
    *(
        pytest.param(kind_of_key(kind, kind, *KEY_COLUMN_KINDS), id=f'a {kind} key column')
        for kind in ('double', 'float', 'half_float', 'scaled_float')
    ),
    pytest.param(kind_of_key(None, 'number='), id='a number key column that declares no kind'),
    pytest.param(
        RankedMistake([1], TypeError, ('date', *KEY_COLUMN_KINDS), keyed_by(Column('d', type='date')), ('d', 'label')),
        id='a date key column',
    ),
    pytest.param(
        RankedMistake(
            [True], TypeError, ('boolean', *KEY_COLUMN_KINDS), keyed_by(Column('b', type='boolean')), ('b', 'label')
        ),
        id='a boolean key column',
    ),
    pytest.param(out_of_range('byte', 128), id='a byte key above 127'),
    pytest.param(out_of_range('byte', -129), id='a byte key below -128'),
    pytest.param(out_of_range('short', 32768), id='a short key above its range'),
    pytest.param(out_of_range('integer', 2**31), id='an integer key above its range'),
    pytest.param(out_of_range('long', 2**63), id='a long key past signed 64 bits'),
    pytest.param(out_of_range('unsigned_long', -1), id='an unsigned_long key below 0'),
    pytest.param(out_of_range('unsigned_long', 2**64), id='an unsigned_long key past 64 bits'),
    pytest.param(
        RankedMistake(['a', 'kept-secret\ud800'], ValueError, ('ranked[1]', 'UTF-8'), unsaid=('kept-secret',)),
        id='text with a lone surrogate',
    ),
    pytest.param(
        RankedMistake(['a', Unencoded('x\ud800')], ValueError, ('ranked[1]', 'UTF-8')),
        id='text whose own encode hides a lone surrogate',
    ),
    pytest.param(
        RankedMistake(
            [1, Agreeable(2**70)], ValueError, ('ranked[1]', 'integer'), keyed_by_number('integer'), ('n', 'label')
        ),
        id='a whole number whose own comparisons hide that it is out of range',
    ),
    pytest.param(RankedMistake([f'k{number}' for number in range(257)], ValueError, ('256',)), id='257 keys'),
    pytest.param(
        RankedMistake(
            list('abcdefgh'),
            ValueError,
            ('8', '7', 'max_result_window'),
            ranked_table(max_result_window=7),
            RANKED_NAMES,
        ),
        id='more keys than the result window',
    ),
    pytest.param(RankedMistake(['a'], ValueError, ('unique_key=',), PAIRED, ('a', 'b')), id='a key of two columns'),
]


@pytest.mark.parametrize('mistake', RANKED_SEARCH_MISTAKES)
async def test_an_apps_mistake_in_a_ranked_list_raises_before_any_call_and_says_what_to_change(
    mistake: RankedMistake,
):
    """PRD-F48: each mistake of the app in a list raises `TypeError` or `ValueError` from `fetch_sync` and from `fetch`
    before any call to the cluster, with a message that names `ranked`, the key's place where a key is at fault, and
    the fix, never the key's value. Catches a key of another kind sent (an int a keyword field reads as its text, a
    float a long field rounds, a UUID that no `term` takes), a key column the cluster would compare otherwise (a float
    kind, a date, a boolean, a number of unknown kind), a key past its kind's range answered as no row or refused by
    the cluster with a 400, a list the window cannot hold read in part, a refusal on one path only or after a call
    went out, and a message the app cannot act on."""
    synced, fetched = Client(), AsyncClient()
    params = request(*mistake.names)
    with pytest.raises(mistake.error) as from_sync:
        mistake.on.fetch_sync(params, synced, **ranking(mistake.keys))
    with pytest.raises(mistake.error) as from_async:
        await mistake.on.fetch(params, fetched, **ranking(mistake.keys))
    assert (synced.searches, synced.counts, fetched.searches, fetched.counts) == ([], [], [], [])
    for raised in (from_sync, from_async):
        message = str(raised.value)
        assert 'ranked' in message, message
        assert [name for name in mistake.named if name not in message] == [], message
        assert [word for word in mistake.unsaid if word in message] == [], message


def wide_table(columns: int) -> tuple[SearchTable, DTParams]:
    """A table of ``columns`` text+keyword columns on one field, keyed by the first, and a request of one word of the
    global search over all of them: ``columns`` conditions (PRD-C17)."""
    declared = [IndexColumn(f't{number}', field='title') for number in range(columns)]
    return SearchTable('docs', declared, unique_key='t0'), request(*(c.name for c in declared), search={'value': 'ann'})


@THROUGH
async def test_each_ranked_key_takes_one_condition_of_the_budget_and_a_duplicate_none(through: str):
    """PRD-C17, PRD-F48: beside 256 keys and two of them repeated, a request of 704 conditions is answered, and one of
    705 is answered `request_too_large` with no call to the cluster; without a list the 705 are answered. So is one of
    895, whose 1,151 clauses with the keys are past the 1,024 a cluster allows by default. Catches keys left out of the
    budget or taken for a part of it (the user gets a server error for the cluster's 400), keys counted with their
    duplicates (the 704 refused), and the budget counted after a call went out."""
    keys = [f'k{number}' for number in range(256)] + ['k0', 'k1']
    within_table, within = wide_table(BUDGET - 256)
    assert (await fetch_ranked(within_table, within, plain_client(through), keys)).errorCode is None
    over_table, over = wide_table(BUDGET - 255)
    assert (await fetch_ranked(over_table, over, plain_client(through), None)).errorCode is None
    for refused_table, params in ((over_table, over), wide_table(895)):
        client = plain_client(through)
        response = await fetch_ranked(refused_table, params, client, keys)
        assert (response.errorCode, response.data, client.searches, client.counts) == ('request_too_large', [], [], [])


def ranked_rows(max_length: int, start: int) -> DTParams:
    """A request of `ranked_table`'s columns for all rows from ``start``, read under ``max_length``."""
    columns = [{'data': name} for name in RANKED_NAMES]
    return parse_request({'draw': 1, 'start': start, 'length': -1, 'columns': columns}, max_length=max_length)


@THROUGH
@pytest.mark.parametrize(
    ('params', 'expected'),
    [
        pytest.param(request(*RANKED_NAMES, start=4, length=3), [], id='past-the-window-and-the-end'),
        pytest.param(request(*RANKED_NAMES, start=1, length=5), ['a', 'b'], id='ending-past-the-window'),
        pytest.param(ranked_rows(2, 1), ['a', 'b'], id='all-rows-within-the-maximum'),
        pytest.param(ranked_rows(1, 1), 'page_out_of_range', id='all-rows-over-the-maximum'),
    ],
)
async def test_a_ranked_page_is_cut_from_one_search_of_the_window_and_only_all_rows_over_the_maximum_are_refused(
    through: str, params: DTParams, expected: list[str] | str
):
    """PRD-F48, PRD-C12, PRD-P13: on a table whose `max_result_window` is 3, the list `c`, `a`, `b` is read by one
    search from 0 of 3 rows, and every page is cut from it: one past the window and the last row is empty, one that
    ends past the window holds the rows it reaches, and all rows from `start` 1 are answered within a maximum of 2 and
    refused with `page_out_of_range` and the real counts over a maximum of 1. Catches a ranked page sent down the
    counted or the reversed path of PRD-C10 (refused, or read from the end in the key's order), and the maximum of all
    rows forgotten for a list."""
    client = ranked_client(through, LETTERS)
    response = await fetch_ranked(ranked_table(max_result_window=3), params, client, ['c', 'a', 'b'])
    if isinstance(expected, str):
        refused(response, expected)
        assert response.data == []
    else:
        assert row_keys(response) == expected
    assert (response.recordsTotal, response.recordsFiltered) == (5, 3)
    assert [(body['from'], body['size']) for body in client.searches] == [(0, 3)]


#: Keys that are not unique in the index (#730), best first, and what they match: `T0` to `T4` by `title`, of which the
#: best key's row sorts last
SHARED_KEYS = ['best', 'worst']
SHARED: list[dict[str, Any]] = [{'id': 'worst', 'title': f'T{number}'} for number in range(4)]
SHARED.append({'id': 'best', 'title': 'T4'})
#: Rows no key of the list matches, one at each end of the order by `title`
UNLISTED: list[dict[str, Any]] = [{'id': 'other', 'title': title} for title in ('A', 'Z')]
BY_TITLE: dict[str, Any] = {'order': [{'column': 1, 'dir': 'asc'}]}


def titles(response: DTResponse) -> list[Any]:
    assert response.error is None, response.error
    return [row['title'] for row in response.data]


@THROUGH
@pytest.mark.parametrize(
    ('start', 'length', 'expected'),
    [
        pytest.param(0, 3, ['T0', 'T1', 'T2'], id='exactly-the-window'),
        pytest.param(2, 2, ['T2', 'T3'], id='ending-past-the-window'),
        pytest.param(3, 2, ['T3', 'T4'], id='starting-at-the-window'),
        pytest.param(4, 1, ['T4'], id='the-last-row'),
        pytest.param(5, 2, [], id='at-the-end'),
        pytest.param(1, 3, 'page_out_of_range', id='in-the-middle'),
        pytest.param(2, -1, ['T2', 'T3', 'T4'], id='all-rows-that-fit-the-window'),
        pytest.param(0, -1, 'page_out_of_range', id='all-rows-over-the-window'),
    ],
)
async def test_with_an_applied_order_a_ranked_list_is_paged_past_the_window_as_a_request_without_one(
    through: str, start: int, length: int, expected: list[str] | str
):
    """PRD-O9, PRD-C3, PRD-C10, PRD-C12 (#730): under the user's order a list only filters, so where its keys match
    five rows and the window is 3, a page is answered as the same request without a list is on an index of those five
    rows alone: in full near the end, empty at the end, and refused with the real counts in the middle and for all
    rows over the window. Catches a page cut from the first window's rows, which leaves out the matches past it
    without a word, and a list whose every page over the window is refused."""
    windowed = ranked_table(max_result_window=3)
    params = request(*RANKED_NAMES, start=start, length=length, **BY_TITLE)
    client = ranked_client(through, [*UNLISTED, *SHARED], window=3)
    response = await fetch_ranked(windowed, params, client, SHARED_KEYS)
    if isinstance(expected, str):
        refused(response, expected)
        assert response.data == []
    else:
        assert titles(response) == expected
    assert (response.recordsTotal, response.recordsFiltered) == (7, 5)
    alone = await fetch_ranked(windowed, params, ranked_client(through, SHARED, window=3), None)
    assert (response.data, response.recordsFiltered, response.error) == (alone.data, 5, alone.error)


@THROUGH
@pytest.mark.parametrize(
    ('order', 'expected'),
    [pytest.param({}, ['T4', 'T2', 'T3'], id='the-lists'), pytest.param(BY_TITLE, ['T2', 'T3', 'T4'], id='applied')],
)
@pytest.mark.parametrize('length', [3, -1], ids=['a-page', 'all-rows'])
async def test_a_ranked_list_that_matches_exactly_the_window_is_answered_in_full(
    through: str, length: int, order: dict[str, Any], expected: list[str]
):
    """PRD-F48, PRD-O9 (#730): keys that are not unique match three rows, as many as the window holds, and every one is
    answered, in the list's order and in an applied one, from one search of the window. Catches a refusal of matches
    past the window that starts one row early, and a search that asks for more to find out whether more match."""
    client = ranked_client(through, [*UNLISTED, *SHARED[2:]], window=3)
    params = request(*RANKED_NAMES, length=length, **order)
    response = await fetch_ranked(ranked_table(max_result_window=3), params, client, SHARED_KEYS)
    assert titles(response) == expected
    assert (response.recordsTotal, response.recordsFiltered) == (5, 3)
    assert [(body['from'], body['size']) for body in client.searches] == [(0, 3)]


@THROUGH
@pytest.mark.parametrize(
    ('start', 'length'),
    [
        pytest.param(0, 1, id='the-first-row'),
        pytest.param(2, 2, id='ending-past-the-window'),
        pytest.param(4, 1, id='the-last-row'),
        pytest.param(2, -1, id='all-rows-that-fit-the-window'),
    ],
)
async def test_a_ranked_lists_order_over_more_matches_than_the_window_is_refused_with_the_ways_out(
    through: str, start: int, length: int
):
    """PRD-F48, PRD-O9, PRD-E4 (#730): keys that are not unique match five rows over a window of 3, so the best key's
    row, the last the cluster sorts, is never read and no page can be ranked: each is refused with
    `page_out_of_range`, both real counts and no rows, the first page included. The text names the window and the
    ways out (an order, a narrower search, a key unique in the index) and sends nobody to an earlier page, which is
    refused too. Catches a page ranked from a part of its matches without a word, and the paging text reused."""
    client = ranked_client(through, [*UNLISTED, *SHARED], window=3)
    params = request(*RANKED_NAMES, start=start, length=length)
    response = await fetch_ranked(ranked_table(max_result_window=3), params, client, SHARED_KEYS)
    text = refused(response, 'page_out_of_range').lower()
    assert (response.recordsTotal, response.recordsFiltered, response.data) == (7, 5, [])
    for named in (r'\b3\b', r'match', r'\b(sort|order)', r'narrow', r'unique'):
        assert re.search(named, text), (named, text)
    assert 'earlier' not in text


@THROUGH
@pytest.mark.parametrize('start', [5, 9], ids=['at-the-end', 'past-the-end'])
@pytest.mark.parametrize('length', [2, -1], ids=['a-page', 'all-rows'])
async def test_a_page_past_the_end_of_a_ranked_list_over_the_window_is_empty(through: str, start: int, length: int):
    """PRD-C3 (#730): in the list's order, with five matches over a window of 3, a `start` at or past the end answers
    an empty page with both counts, since C3 wins over a refusal. Catches a refusal decided by the matches alone."""
    client = ranked_client(through, [*UNLISTED, *SHARED], window=3)
    params = request(*RANKED_NAMES, start=start, length=length)
    response = await fetch_ranked(ranked_table(max_result_window=3), params, client, SHARED_KEYS)
    assert titles(response) == []
    assert (response.recordsTotal, response.recordsFiltered) == (7, 5)


@THROUGH
@pytest.mark.parametrize(
    'body', [{}, {'search': {'value': 'x'}, 'start': 2, 'length': 3}], ids=['unfiltered', 'filtered']
)
async def test_a_ranked_list_of_none_sends_what_no_list_sends(through: str, body: dict[str, Any]):
    """PRD-F48: `None`, the default, adds nothing: the same calls and the same answer as a request without the keyword,
    unfiltered (one search, which answers both counts) and filtered. Catches `None` read as an empty list (no row) or
    as a list (one search of the window, a total counted apart)."""
    params = request(*RANKED_NAMES, **body)
    without, with_none = ranked_client(through, LETTERS), ranked_client(through, LETTERS)
    if through == 'async':
        expected = await ranked_table().fetch(params, cast('Any', without))
    else:
        expected = ranked_table().fetch_sync(params, without)
    assert await fetch_ranked(ranked_table(), params, with_none, None) == expected
    assert (with_none.searches, with_none.counts) == (without.searches, without.counts)


def test_two_ranked_lists_share_one_cached_total_and_each_is_counted():
    """PRD-F48, PRD-C8, PRD-C15: a list is a filter, so under a cached total its `recordsFiltered` is its own, and no
    cache key holds it: a request without a list and two with different lists put one total, under one key. Catches
    the total of a list's request taken from its search (2 where 5 are), and a total cached per list."""
    store = Store()
    cached = ranked_table(total_cache=store)
    client = Ranked(LETTERS)
    answers = [
        cached.fetch_sync(request(*RANKED_NAMES), client, cache_namespace='app', **extra)
        for extra in ({}, ranking(['b', 'a']), ranking(['e', 'd', 'c']))
    ]
    assert [(answer.recordsTotal, answer.recordsFiltered, row_keys(answer)) for answer in answers] == [
        (5, 5, ['a', 'b', 'c', 'd', 'e']),
        (5, 2, ['b', 'a']),
        (5, 3, ['e', 'd', 'c']),
    ]
    assert store.puts == 1
    assert len(set(store.keys)) == 1


def test_two_ranked_lists_share_the_cached_option_lists():
    """PRD-F48, PRD-C19: in SearchPanes' default mode a second, different list is answered from the option lists the
    first cached, with no list search of its own, and the same lists. Catches a list in the options cache's key, which
    reads and caches the lists again for every list a vector store answers."""
    listing = cached_panes_table(OptionsCache(ttl=60))
    client = PanesClient()
    first = listing.fetch_sync(
        request(*PANE_NAMES, **PANE_OPTIONS), client, cache_namespace='app', **ranking(['1', '2'])
    )
    read = len(list_searches(client))
    other = listing.fetch_sync(
        request(*PANE_NAMES, **PANE_OPTIONS), client, cache_namespace='app', **ranking(['5', '4', '3'])
    )
    assert (read, len(list_searches(client))) == (1, 1)
    assert other.searchPanes == first.searchPanes
    assert pane_lists(first)


@pytest.mark.parametrize('package', ['opensearchpy', 'elasticsearch', 'elastic_transport'])
def test_the_clients_of_each_package_keep_their_cache(package: str):
    """PRD-C15: catches the cache of a table unused for one of the two clients, as if its class were the app's."""
    store = Store()
    cached = SearchTable('docs', COLUMNS, unique_key='id', total_cache=store)
    client: Any = type('Of', (Client,), {'__module__': f'{package}.stand_in'})(total=3)
    for _ in range(2):
        cached.fetch_sync(request('title', search={'value': 'ann'}), client, cache_namespace='app')
    assert store.puts == 1


# The stand-ins count as the clients' own classes, since a cache serves no other (`sends_as_written`)
for stands_in in [each for each in globals().values() if isinstance(each, type) and each.__module__ == __name__]:
    stands_in.__module__ = 'opensearchpy.stand_in'


class OfOneTenant:
    """A client of the app's that adds the user's documents to each query, by who asks."""

    def __init__(self, client: Client) -> None:
        self._client = client

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client, name)


def test_a_client_inside_a_class_of_the_apps_shares_no_cache_entry(caplog: pytest.LogCaptureFixture):
    """PRD-C15: catches one user's total shown to the next where a class of the app's stands before the client, and the
    cache unused in silence."""
    client = Client(count=1)
    cached = SearchTable('docs', COLUMNS, unique_key='id', total_cache=TotalCache(60))
    around: Any = OfOneTenant(client)
    totals = []
    for rows in (1, 3):
        client.count_answer = {'count': rows, '_shards': SHARDS}
        searched = request(*NAMES, search={'value': 'ann'})
        totals.append(cached.fetch_sync(searched, around, cache_namespace='docs').recordsTotal)
    assert totals == [1, 3]
    assert 'the class OfOneTenant of your own' in caplog.text


def test_a_standard_library_object_around_the_client_shares_no_cache_entry():
    """PRD-C15: an object that holds a client's methods, the count among them narrowed to one user, is no client of
    either package although no class of the app's is in it. Catches one user's total shown to the next."""
    client = Client(count=1)
    cached = SearchTable('docs', COLUMNS, unique_key='id', total_cache=TotalCache(60))
    around: Any = UserDict[str, Any]()
    around.search, around.count = client.search, client.count
    totals = []
    for rows in (1, 3):
        client.count_answer = {'count': rows, '_shards': SHARDS}
        searched = request(*NAMES, search={'value': 'ann'})
        totals.append(cached.fetch_sync(searched, around, cache_namespace='app').recordsTotal)
    assert totals == [1, 3]


def test_a_transport_of_the_apps_shares_no_cache_entry():
    """PRD-C15: `OpenSearch(transport_class=...)`, whose transport adds the user's tenant to each query. Catches one user's
    total shown to the next."""
    client: Any = Client()
    client.transport = OfOneTenant(client)
    cached = SearchTable('docs', COLUMNS, unique_key='id', total_cache=TotalCache(60))
    totals = []
    for rows in (1, 3):
        client.count_answer = {'count': rows, '_shards': SHARDS}
        totals.append(
            cached.fetch_sync(request(*NAMES, search={'value': 'ann'}), client, cache_namespace='app').recordsTotal
        )
    assert totals == [1, 3]


def test_a_text_that_a_hook_knows_no_value_for_finds_no_document():
    """PRD-D15: a `search_value` that answers None says that no document holds the text. Breaks when None is sent, which
    the engine refuses."""
    hooked = hooked_table(hook=lambda _: None)
    either: list[dict[str, Any]] = [{'search': {'value': 'x'}}, {'column_search': {'secret': {'multi_values': ['x']}}}]
    for asked in either:
        client = Client()
        hooked.fetch_sync(request('id', 'secret', **asked), client)
        assert client.searches[-1]['query'] == {'bool': {'must': [{'terms': {'secret.keyword': []}}]}}


def test_a_list_search_that_ran_during_a_clear_is_not_kept():
    """PRD-C19: breaks when a request that was reading a list as the app called `clear()` keeps the old one."""
    cache = OptionsCache(ttl=60)

    class Cleared(PanesClient):
        __module__: str = PanesClient.__module__  # a class of the app's shares no cache

        def search(self, **sent: Any) -> Any:
            if len(cleared) < 2:  # the page's search, then the lists'
                cleared.append(cache.clear())
            return super().search(**sent)

    cleared: list[None] = []
    table, client = cached_panes_table(cache), Cleared()
    assert [len(lists_searched(table, client)[1]) for _ in range(3)] == [1, 1, 0]


def test_a_field_in_a_list_of_objects_is_shown_as_the_list_of_its_values():
    """PRD-R1: the engine finds a document by a field of any object in a list, `authors.name`. Breaks when the cell of
    the found row is empty."""
    papers = SearchTable('docs', [IndexColumn('id', text='keyword'), IndexColumn('authors.name')], unique_key='id')
    sources: list[dict[str, Any]] = [
        {'id': '1', 'authors': [{'name': 'Ann'}, {'name': ['Bo', 'B.']}, {}, 'odd']},
        {'id': '2', 'authors': {'name': 'Cy'}},
        {'id': '3', 'authors': [{}]},
        {'id': '4', 'authors.name': 'Di'},
        {'id': '5'},
    ]
    client = Client(hits=[{'_id': each['id'], '_source': each} for each in sources])
    answer = papers.fetch_sync(request('id', 'authors.name'), client)
    assert [row['authors.name'] for row in answer.data] == [['Ann', 'Bo', 'B.'], 'Cy', None, 'Di', None]


@pytest.mark.parametrize('start', [0, 9990], ids=['a page', 'a page that the counts decide'])
def test_a_total_read_before_a_clear_is_not_kept_after_it(start: int):
    """PRD-C18: the search of a request that filters nothing gives the total. Breaks when `clear()` is called while it
    runs and its old total is kept until the `ttl` ends."""
    cache = TotalCache(ttl=3600)

    class Cleared(Client):
        def search(self, *, index: str, body: Mapping[str, Any]) -> Mapping[str, Any]:
            cache.clear()
            return super().search(index=index, body=body)

        def count(self, *, index: str, body: Mapping[str, Any]) -> Mapping[str, Any]:
            cache.clear()
            return super().count(index=index, body=body)

    Cleared.__module__ = 'opensearchpy'
    cached = SearchTable('docs', COLUMNS, unique_key='id', total_cache=cache)
    _ = cached.fetch_sync(request(*NAMES, start=start), Cleared(total=10, count=10), cache_namespace='app')
    after = cached.fetch_sync(request(*NAMES, search={'value': 'x'}), Client(count=11), cache_namespace='app')
    assert after.recordsTotal == 11
