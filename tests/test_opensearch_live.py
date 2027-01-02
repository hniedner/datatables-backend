"""The OpenSearch backend against a real cluster: the bodies the recording tests pin down, evaluated for real.

Runs only when DTB_OPENSEARCH_URL names a cluster, OpenSearch or Elasticsearch, through the client of its kind (the CI
jobs start one); otherwise every test here is skipped, and the reason shows in the summary, unless
DTB_REQUIRE_OPENSEARCH=1 (the CI jobs), which makes a missing URL an error. Where Elasticsearch answers otherwise,
`ELASTIC` picks the expected answer. The index holds five synthetic documents with one field of each mapping kind.

The rows asserted are what the backend answers today. Left untested on purpose: the query syntax's OR (a `should` of
words) in a column search, which PRD v2 drops. A negated condition keeps a document whose field is missing (PRD-F37),
on a string, number, date and boolean column alike.
"""

from collections.abc import AsyncIterator
from collections.abc import Callable
from collections.abc import Iterator
from contextlib import contextmanager
import itertools
import logging
import math
import os
import random
import re
import time
from typing import Any
from typing import cast

from elasticsearch import Elasticsearch
import pytest

from datatables_backend import Column
from datatables_backend import DTParams
from datatables_backend import DTResponse
from datatables_backend import FullTextSearch
from datatables_backend import PartialResultError
from datatables_backend import SchemaError
from datatables_backend import TotalCache
from datatables_backend import VectorSearch
from datatables_backend import opensearch as opensearch_module
from datatables_backend.opensearch import IndexColumn
from datatables_backend.opensearch import NumberKind
from datatables_backend.opensearch import SearchTable

from .conftest import BAD_REQUEST
from .conftest import ELASTIC
from .conftest import NUMBER_EDGES
from .conftest import OPENSEARCH_URL as URL
from .conftest import SEARCH_VERSION
from .conftest import AsyncSearchClient
from .conftest import SearchClient
from .conftest import async_search_client
from .conftest import criterion
from .conftest import nearest
from .conftest import opensearch_live
from .conftest import ranking
from .conftest import request
from .conftest import search_client

pytestmark = opensearch_live()


# From OpenSearch 3.1 on, a case-insensitive `regexp` folds letters outside ASCII; 3.0 and 2.19 fold ASCII only. So
# does Elasticsearch 9 (MEASURED on 9.5.7), and 8.19 folds ASCII only (MEASURED on 8.19.26) (PRD-F9).
FOLDS_BEYOND_ASCII = bool(URL) and ((9, 0) if ELASTIC else (3, 1)) <= SEARCH_VERSION

INDEX = 'dtb-test-docs'  # owned by this module: deleted and recreated on every run
KEYWORD_TEXT = {'type': 'text', 'fields': {'keyword': {'type': 'keyword'}}}  # what dynamic mapping gives a string
MAPPING = {
    'properties': {
        'id': {'type': 'keyword'},
        'title': KEYWORD_TEXT,
        'body': {'type': 'text'},
        'pages': {'type': 'integer'},
        'created': {'type': 'date', 'format': 'strict_date'},
        'seen': {'type': 'date'},  # a date-time field, in the default format; searched only by the table `timed`
        'meta': {'properties': {'author': KEYWORD_TEXT}},
        'active': {'type': 'boolean'},
        # One field of each type that refuses a number, for the tests of `IndexColumn(number=...)` below (`pages` is
        # the `integer`); and a `scaled_float`, which refuses none
        'n_byte': {'type': 'byte'},
        'n_short': {'type': 'short'},
        'n_long': {'type': 'long'},
        'n_unsigned': {'type': 'unsigned_long'},
        # `n_float`, `n_half` and `n_double` keep -0.0 apart from 0.0; b2 holds 0.0 in each
        'n_float': {'type': 'float'},
        'n_half': {'type': 'half_float'},
        'n_scaled': {'type': 'scaled_float', 'scaling_factor': 100},
        'n_double': {'type': 'double'},
        'label': KEYWORD_TEXT,  # declared only by the table `labelled` below
        # A whole string the server folds to ASCII and to small letters; declared only by the table `folded` below
        'folded': {'type': 'keyword', 'normalizer': 'to_ascii'},
        # SPEC-D8.9, read by the tables `wild` and `unindexed` below. `k` is the keyword field the others are compared
        # with; `w` and `wd` are `wildcard` fields without and with doc values; the `*_off` fields are not indexed
        # `n_off`, `d_off` and `b_off` hold the values of `pages`, `created` and `active`
        'k': {'type': 'keyword'},
        'w': {'type': 'wildcard'},
        # Elasticsearch has no `doc_values` parameter on a `wildcard` field (a 400): its doc values are always on
        'wd': {'type': 'wildcard'} if ELASTIC else {'type': 'wildcard', 'doc_values': True},
        'k_off': {'type': 'keyword', 'index': False},
        'n_off': {'type': 'integer', 'index': False},
        'd_off': {'type': 'date', 'format': 'strict_date', 'index': False},
        'b_off': {'type': 'boolean', 'index': False},
    }
}
SETTINGS = {
    'number_of_replicas': 0,
    'analysis': {'normalizer': {'to_ascii': {'type': 'custom', 'filter': ['asciifolding', 'lowercase']}}},
}
ASTERISK, QUESTION, BACKSLASH = chr(0xFF0A), chr(0xFF1F), chr(0xFF3C)  # the fullwidth forms of `*`, `?` and `\`
LONGEST = ('ABCDEFGHIJKLMNOPQRSTUVWXYZ' * 10)[:255]  # as many code points as PRD-F14 lets a search text hold
# Three values of 255 code points with a cased letter outside ASCII, each a `regexp` query. One letter repeated is
# the text a server refuses earliest of those measured: as a substring it answers 300 of them and refuses 400, as
# a `wildcard` and as a `regexp`, where it answers 500 letters of the alphabet in turn (measured with `b`, `ä` and
# `θ` on 3.10.0 and 2.19.7).
REPEATED_LETTER = 'Ä' * 255
# A letter outside the BMP, which a server counts as two, and 254 dots, each behind a backslash: 514 UTF-16 units.
DOTTED = chr(0x10400) + '.' * 254
# The longest pattern a value can make, 768 UTF-16 units: that letter and 254 marks outside the BMP (an emoji),
# each two units behind a backslash, open at both ends.
LONGEST_PATTERN = chr(0x10400) + chr(0x1F600) * 254
# Every ASCII character a value may hold that is not a letter or a digit: line feed and carriage return, the two
# control characters PRD-F15 lets through, then the space and the punctuation.
PUNCTUATION = '\n\r' + ''.join(char for char in map(chr, range(32, 127)) if not char.isalnum())
# Without a backslash, sixteen of them are operators of a regular expression on 2.19.7 and fifteen on 3.0.0 to
# 3.10.0, where a bare `~` is that character (measured). The row with all of PUNCTUATION turns red when one of
# twelve loses its backslash, the DOTTED row for `.`, and for these three a row of their own: a1 holds each between
# Ä and Z, and b2 a value that `@` (any string) and, on OpenSearch 2.19 only, `~` (not what follows) match as
# operators; a bare `\` the server rejects.
OPERATORS = '@\\~'
ESCAPED = [*(f'Ä{char}Z' for char in OPERATORS), f'Ä{PUNCTUATION}Z']
DECOY = 'ÄXZ'
DOCUMENTS: list[dict[str, Any]] = [
    {'id': 'a1', 'title': 'Apple pie', 'body': 'granny smith apples', 'pages': 12, 'created': '2026-07-15',
     'meta': {'author': 'Ann'}, 'active': True, 'label': ESCAPED, 'folded': 'a*b'},
    {'id': 'b2', 'title': 'Banana bread', 'body': 'ripe bananas and green tea', 'pages': 30, 'created': '2026-07-16',
     'meta': {'author': 'Bob'}, 'active': False, 'label': DECOY, 'folded': f'a{ASTERISK}b', 'n_double': 0.0,
     'n_float': 0.0, 'n_half': 0.0},
    {'id': 'c3', 'title': 'Cherry tart 100%', 'body': 'sour cherries', 'label': LONGEST, 'folded': 'a?b',
     'n_unsigned': 2**64 - 1, 'n_scaled': (2**63 - 1) / 100},  # the largest of each, for the two silent answers below
    {'id': 'd4', 'title': 'apple crumble', 'body': 'green apples', 'pages': 12, 'created': '2025-01-01',
     'meta': {'author': 'Cy'}, 'active': True, 'label': [REPEATED_LETTER, DOTTED, LONGEST_PATTERN, 'bär'],
     'seen': '2026-08-02T22:00:00-05:00',  # written on the 2nd, and 03:00 UTC on the 3rd
     'folded': f'a{QUESTION}b'},
    {'id': 'e5', 'title': 'Date loaf', 'body': 'medjool dates', 'pages': 60, 'created': '2026-02-10',
     'meta': {'author': 'Dee'}, 'active': False, 'label': 'ÄPFEL',
     'seen': '2026-08-01T23:00:00-05:00',  # written on the 1st, and 04:00 UTC on the 2nd
     'folded': ['a\\b', f'a{BACKSLASH}b', 'axyb']},
]  # fmt: skip
# Three strings in each of the fields of SPEC-D8.9 (c3 and e5 hold none), and the values the `*_off` fields share
# with `pages`, `created` and `active`
WILD_FIELDS = ('k', 'w', 'wd', 'k_off')
WILD_TEXTS = {'a1': 'Apple pie', 'b2': 'Banana bread', 'd4': 'apple crumble'}
for _document in DOCUMENTS:
    if _document['id'] in WILD_TEXTS:
        _document.update(dict.fromkeys(WILD_FIELDS, WILD_TEXTS[_document['id']]))
    for _source, _copy in (('pages', 'n_off'), ('created', 'd_off'), ('active', 'b_off')):
        if _source in _document:
            _document[_copy] = _document[_source]
COLUMNS = [
    IndexColumn('id', text='keyword'),
    IndexColumn('title'),  # text+keyword
    IndexColumn('body', text='text'),
    IndexColumn('pages', type='number', number='integer'),
    Column('created', type='date'),
    Column('author', field='meta.author'),
]
NAMES = ('id', 'title', 'body', 'pages', 'created', 'author')
table = SearchTable(INDEX, COLUMNS, unique_key='id')
timed = SearchTable(INDEX, [IndexColumn('id', text='keyword'), Column('seen', type='date')], unique_key='id')

# A second index, so that no count or row of the tests above changes: five documents whose one text is `a`, `b`, `a-b`,
# `b a` and `a b`, in a field of analysed text and in a field of text+keyword (PRD-F11's phrase of tokens).
PHRASE_INDEX = 'dtb-test-docs-phrases'  # owned by this module too: deleted and recreated on every run
PHRASE_TEXTS = {'p1': 'a', 'p2': 'b', 'p3': 'a-b', 'p4': 'b a', 'p5': 'a b'}
# A field stored as a hook would store it (`enc:` and the text), for the table `hooked` below: the whole value, a
# superset of it, a padded one, one in other letters, and p5 without it
SECRETS = {'p1': 'enc:Alpha', 'p2': 'enc:Alphabet', 'p3': 'enc: Alpha ', 'p4': 'enc:alpha'}
# A keyword field that a hook returning no string searches: the text `5`, JSON `true` and the text `1.5`
CODED = {'p1': '5', 'p2': True, 'p3': '1.5'}
PHRASE_MAPPING = {
    'properties': {
        'id': {'type': 'keyword'},
        'only_text': {'type': 'text'},
        'both': KEYWORD_TEXT,
        'secret': KEYWORD_TEXT,
        'coded': {'type': 'keyword'},
    }
}
phrases = SearchTable(PHRASE_INDEX, [IndexColumn('id', text='keyword'), IndexColumn('only_text', text='text'),
                                     IndexColumn('both')], unique_key='id')  # fmt: skip
PHRASE_NAMES = ('id', 'only_text', 'both')
hooked = SearchTable(
    PHRASE_INDEX,
    [IndexColumn('id', text='keyword'), Column('secret', search_value=lambda text: f'enc:{text}')],
    unique_key='id',
)

# A third index of one document, so that no count of the two above changes: a hooked value of two lines (`enc:a`, a line
# feed, `b`), the table `hooked_lines` below
LINES_INDEX = 'dtb-test-docs-lines'  # owned by this module too: deleted and recreated on every run
LINES_DOCUMENT = {'id': 'l1', 'secret': 'enc:a\nb'}
hooked_lines = SearchTable(
    LINES_INDEX,
    [IndexColumn('id', text='keyword'), Column('secret', search_value=lambda text: f'enc:{text}')],
    unique_key='id',
)


@pytest.fixture(scope='module')
def client() -> Iterator[SearchClient]:
    client = search_client()
    for index in (INDEX, PHRASE_INDEX, LINES_INDEX):
        if client.indices.exists(index=index):  # left by an interrupted run
            client.indices.delete(index=index)
    client.indices.create(index=INDEX, body={'mappings': MAPPING, 'settings': SETTINGS})
    for number, document in enumerate(DOCUMENTS, 1):
        client.index(index=INDEX, id=str(number), body=document)
    client.indices.create(index=PHRASE_INDEX, body={'mappings': PHRASE_MAPPING, 'settings': SETTINGS})
    for key, text in PHRASE_TEXTS.items():
        client.index(
            index=PHRASE_INDEX,
            id=key,
            body={
                'id': key,
                'only_text': text,
                'both': text,
                **({'secret': SECRETS[key]} if key in SECRETS else {}),
                **({'coded': CODED[key]} if key in CODED else {}),
            },
        )
    lines_mapping = {'properties': {'id': {'type': 'keyword'}, 'secret': KEYWORD_TEXT}}
    client.indices.create(index=LINES_INDEX, body={'mappings': lines_mapping, 'settings': SETTINGS})
    client.index(index=LINES_INDEX, id=LINES_DOCUMENT['id'], body=LINES_DOCUMENT)
    client.indices.refresh(index=[INDEX, PHRASE_INDEX, LINES_INDEX])
    yield client
    client.indices.delete(index=[INDEX, PHRASE_INDEX, LINES_INDEX])
    client.close()


@pytest.fixture
async def async_client(client: SearchClient) -> AsyncIterator[AsyncSearchClient]:  # the index exists once `client` ran
    async_client = async_search_client()
    yield async_client
    await async_client.close()


def ids(response: DTResponse) -> list[str]:
    """The ids of the rows answered, in the order answered."""
    assert response.error is None, response.error
    return [row['id'] for row in response.data]


def found(response: DTResponse) -> list[str]:
    """The ids of the rows answered, in id order (for requests without an order)."""
    return sorted(ids(response))


def test_the_cluster_is_the_one_asked_for(client: SearchClient):
    """SPEC-Q14.1: DTB_OPENSEARCH_VERSION (the CI job sets it for each leg) names the server the run must be on: an
    image pinned by digest runs that digest, whatever version its tag says."""
    version = client.info()['version']
    assert version.get('distribution') == (None if ELASTIC else 'opensearch')
    assert version['number'] == os.environ.get('DTB_OPENSEARCH_VERSION', version['number'])


def test_an_unfiltered_draw_counts_every_document_and_reads_dotted_fields(client: SearchClient):
    """SPEC-C1.1: no filter, the total is every document."""
    response = table.fetch_sync(request(*NAMES, order=[{'column': 0, 'dir': 'asc'}]), client)
    assert (response.recordsTotal, response.recordsFiltered) == (5, 5)
    assert response.data[0] == {
        'id': 'a1', 'title': 'Apple pie', 'body': 'granny smith apples', 'pages': 12, 'created': '2026-07-15',
        'author': 'Ann',
    }  # fmt: skip
    assert response.data[2]['author'] is None


def test_a_filtered_draw_counts_the_total_apart(client: SearchClient):
    """SPEC-C1.2, SPEC-C8.2: a search narrows the filtered count; the total is a count of its own."""
    response = table.fetch_sync(request(*NAMES, search={'value': 'apple'}), client)
    assert (response.recordsTotal, response.recordsFiltered) == (5, 2)


@pytest.mark.parametrize(
    ('narrowed', 'asked', 'expected'),
    [
        # 5 rows, window 2: start 2 asks for rows 3 to 3, and 5 - 2 = 3 rows from the end is beyond the window
        ({'max_result_window': 2}, {'start': 2, 'length': 1, 'search': {'value': ''}}, ('page_out_of_range', (5, 5))),
        # 2 rows match, window 1: start 0 asks for 2 rows and 2 - 0 > 1; the filtered set and the total are counts of
        # their own
        (
            {'max_result_window': 1},
            {'start': 0, 'length': 2, 'search': {'value': 'apple'}},
            ('page_out_of_range', (5, 2)),
        ),
        (  # the empty page, past the end of 1 row
            {'max_result_window': 2, 'base_filter': {'range': {'pages': {'gte': 30}}}},
            {'start': 5, 'length': 1, 'search': {'value': 'bread'}},
            (None, (2, 1)),
        ),
    ],
    ids=['unfiltered', 'filtered', 'empty-page-with-a-base-filter'],
)
def test_the_counts_before_a_refusal_are_the_ones_the_search_reports(
    client: SearchClient,
    narrowed: dict[str, Any],
    asked: dict[str, Any],
    expected: tuple[str | None, tuple[int, int]],
):
    """SPEC-C12.1, SPEC-C12.3, SPEC-C3.3, measured: the count API takes the very query body the library builds for a
    search (the base filter, the clauses) and counts what the search reports. The recording client cannot show that
    the cluster accepts the body, or that its count equals the search's own total. `narrowed` holds the table's
    options, `asked` the request's, `expected` the error code and the (total, filtered) counts."""
    code, counts = expected
    narrow = SearchTable(INDEX, COLUMNS, unique_key='id', **narrowed)
    response = narrow.fetch_sync(request(*NAMES, **asked), client)
    assert (response.errorCode, response.data) == (code, [])
    assert (response.recordsTotal, response.recordsFiltered) == counts


def test_a_page_within_a_scope_is_read_from_the_end_or_refused_by_the_counts_of_the_scope(client: SearchClient):
    """SPEC-C12.5: the scope `exists pages` holds 4 of the 5 documents (a1, b2, d4, e5), the window is 2, ordered by
    id. `start` 3 and `length` 1 is the reversed last page: row e5, counts 4 and 4. `start` 1 and `length` 2 ends 3 rows
    from the last one, beyond the window: `page_out_of_range` with the total 4 and the filtered count 4, not the
    index's 5. A scope left out of the count body, or of the reversed search, answers 5 or another row."""
    scoped = SearchTable(INDEX, COLUMNS, unique_key='id', max_result_window=2)
    order, scope = [{'column': 0, 'dir': 'asc'}], {'exists': {'field': 'pages'}}
    last = scoped.fetch_sync(request(*NAMES, start=3, length=1, order=order), client, scope=scope)
    assert (ids(last), (last.recordsTotal, last.recordsFiltered)) == (['e5'], (4, 4))
    refused = scoped.fetch_sync(request(*NAMES, start=1, length=2, order=order), client, scope=scope)
    assert (refused.errorCode, refused.data) == ('page_out_of_range', [])
    assert (refused.recordsTotal, refused.recordsFiltered) == (4, 4)


def test_the_base_filter_limits_the_total_too(client: SearchClient):
    """SPEC-C1.1: a base filter limits the total. SPEC-F31.1: with no search the rows and both counts are its own."""
    long_reads = SearchTable(INDEX, COLUMNS, unique_key='id', base_filter={'range': {'pages': {'gte': 30}}})
    everything = long_reads.fetch_sync(request(*NAMES), client)
    assert (everything.recordsTotal, everything.recordsFiltered, found(everything)) == (2, 2, ['b2', 'e5'])
    response = long_reads.fetch_sync(request(*NAMES, search={'value': 'bread'}), client)
    assert (response.recordsTotal, response.recordsFiltered) == (2, 1)


@pytest.mark.parametrize(
    ('search', 'expected', 'counts'),
    [('', ['b2'], (1, 1)), ('bread', ['b2'], (1, 1)), ('apple', [], (1, 0))],
    ids=['no-search', 'bread', 'apple'],
)
def test_a_scope_and_the_base_filter_apply_together_in_the_search_and_in_the_count(
    client: SearchClient, search: str, expected: list[str], counts: tuple[int, int]
):
    """SPEC-F31.2 on the cluster: the base filter `pages >= 30` alone finds b2 and e5, the scope `body` matches
    `green` alone b2 and d4; together only b2. The cluster accepts `must: [base, scope, ...]` in the search and in the
    count, and the total is 1, not 2 (the base filter alone, or the scope alone)."""
    long_reads = SearchTable(INDEX, COLUMNS, unique_key='id', base_filter={'range': {'pages': {'gte': 30}}})
    response = long_reads.fetch_sync(
        request(*NAMES, search={'value': search}), client, scope={'match': {'body': 'green'}}
    )
    assert (found(response), (response.recordsTotal, response.recordsFiltered)) == (expected, counts)


def test_a_scope_of_none_is_no_scope_on_the_cluster_too(client: SearchClient):
    """SPEC-F31.3 on the cluster: None adds no clause, so it answers as no scope does."""
    params = request(*NAMES, search={'value': 'apple'}, order=[{'column': 0, 'dir': 'asc'}])
    assert table.fetch_sync(params, client, scope=None) == table.fetch_sync(params, client)


@pytest.mark.parametrize(
    'query',
    [
        {'bool': {'should': []}},
        {'bool': {'should': [], 'minimum_should_match': 1}},
        {'bool': {'filter': [{'bool': {'should': []}}]}},
    ],
    ids=['alone', 'at-least-one', 'in-a-filter'],
)
def test_the_cluster_reads_a_bool_of_an_empty_should_as_every_document(client: SearchClient, query: dict[str, Any]):
    """PRD-F31: why the table refuses one as a scope: the cluster itself counts all 5 documents for it, `minimum_should_match`
    or not, where a `terms` query of an empty list, which the refusal names, counts none. Catches an engine that changes
    either, on which the refusal or its advice would be wrong."""

    def counted(asked: dict[str, Any]) -> int:
        return cast('Any', client).count(index=INDEX, body={'query': asked})['count']

    assert counted(query) == counted({'match_all': {}}) > 0
    assert counted({'terms': {'id': []}}) == 0
    with pytest.raises(SchemaError, match='empty should'):
        table.fetch_sync(request(*NAMES), client, scope=query)
    nobody = table.fetch_sync(request(*NAMES), client, scope={'terms': {'id': []}})
    assert (found(nobody), nobody.recordsTotal) == ([], 0)


@pytest.mark.parametrize(
    'one_of',
    [
        lambda *parts: {'bool': {'should': [*parts]}},
        lambda *parts: {'bool': {'should': [*parts], 'minimum_should_match': 1}},
        lambda *parts: {'dis_max': {'queries': [*parts]}},
        lambda *parts: {'bool': {'must_not': [{'bool': {'must_not': [*parts]}}]}},
    ],
    ids=['should', 'at-least-one', 'dis_max', 'must_not'],
)
@pytest.mark.parametrize(
    'part', [{'bool': {'filter': []}}, {'constant_score': {'filter': {'bool': {}}}}], ids=['bool', 'constant_score']
)
def test_the_cluster_reads_one_of_with_an_open_part_as_every_document(client: SearchClient, one_of: Any, part: Any):
    """PRD-F31: why the table refuses "b2, or mine" in a filter where "mine" is a `bool` of an empty list: the cluster
    counts every document for it, where a `terms` query of an empty list leaves b2 alone. Catches an engine that changes
    either, and the scope sent."""

    def counted(asked: dict[str, Any]) -> int:
        return cast('Any', client).count(index=INDEX, body={'query': asked})['count']

    def limit(mine: dict[str, Any]) -> dict[str, Any]:
        return {'bool': {'filter': [{'exists': {'field': 'id'}}, one_of({'term': {'id': 'b2'}}, mine)]}}

    assert counted(limit(part)) == counted({'match_all': {}}) > 1
    with pytest.raises(SchemaError, match='one part of whose'):
        table.fetch_sync(request(*NAMES), client, scope=limit(part))
    mine = table.fetch_sync(request(*NAMES), client, scope=limit({'terms': {'id': []}}))
    assert (found(mine), mine.recordsTotal) == (['b2'], 1)


SHOULD = 'dtb-test-docs-should'
#: `minimum_should_match` as nobody writes it, as a number, a share and a rule by the number of clauses
LEAST = [
    None, 0, '0', 1, 3, -1, -3, '50%', '-50%', '-100%', '34%', '0<0', '1<0', '2<75%', '1<-1 2<50%', '0<-1',
    '3<1 1<0', '1<0 5<1 1<2', '-1<0', '-1<0 2<1', '+1<0', ' 3 <1 0< 0', '0<1 1<0',
]  # fmt: skip


@pytest.fixture
def meeting(client: SearchClient) -> Iterator[SearchTable]:
    """A table over documents that hold none to four of the numbers 0 to 3."""
    if client.indices.exists(index=SHOULD):
        client.indices.delete(index=SHOULD)
    properties = {'id': {'type': 'keyword'}, 'holds': {'type': 'integer'}}
    client.indices.create(index=SHOULD, body={'mappings': {'properties': properties}, 'settings': SETTINGS})
    for met in range(5):
        client.index(index=SHOULD, id=str(met), body={'id': str(met), 'holds': list(range(met))})
    client.indices.refresh(index=SHOULD)
    yield SearchTable(SHOULD, [IndexColumn('id', text='keyword')], unique_key='id')
    client.indices.delete(index=SHOULD)


def refuses(table: SearchTable, client: SearchClient, scope: dict[str, Any]) -> bool:
    try:
        _ = table.fetch_sync(request('id'), client, scope=scope)
    except SchemaError:
        return True
    return False


@pytest.mark.parametrize('beside', [{}, {'filter': [{'match_all': {}}]}], ids=['alone', 'beside-a-filter'])
@pytest.mark.parametrize('clauses', range(1, 5))
def test_a_should_is_refused_where_the_engine_reads_it_as_no_limit(
    client: SearchClient, meeting: SearchTable, beside: dict[str, Any], clauses: int
):
    """PRD-F31: a `should` is refused where the engine shows every document for it, and nowhere else. Catches the check
    reading the number, the share or the rule by the number of clauses otherwise than the engine does, either way."""
    wrong = []
    for least in LEAST:
        asked = {} if least is None else {'minimum_should_match': least}
        query = {'bool': {'should': [{'term': {'holds': each}} for each in range(clauses)], **beside, **asked}}
        everything = client.count(index=SHOULD, body={'query': query})['count'] == 5
        if refuses(meeting, client, query) != everything:
            wrong.append((least, everything))
    assert wrong == []


def test_a_page_sorted_by_a_date_nanos_field_ends_on_a_document_without_one(client: SearchClient):
    """PRD-O2: OpenSearch never answers such a page when it compares nanoseconds, so one click on a header would hold a
    request until the client's timeout. Catches a date sorted without `numeric_type`."""
    index = 'dtb-test-docs-nanos'
    if client.indices.exists(index=index):
        client.indices.delete(index=index)
    properties = {'id': {'type': 'keyword'}, 'at': {'type': 'date_nanos'}}
    client.indices.create(index=index, body={'mappings': {'properties': properties}, 'settings': SETTINGS})
    for key, body in {'a': {'at': '2020-01-01'}, 'b': {}, 'c': {'at': '2021-05-05T10:00:00.123Z'}}.items():
        client.index(index=index, id=key, body={'id': key, **body})
    client.indices.refresh(index=index)
    by_date = SearchTable(index, [IndexColumn('id', text='keyword'), Column('at', type='date')], unique_key='id')
    pages = {
        (direction, length): [
            row['id']
            for row in by_date.fetch_sync(
                request('id', 'at', length=length, order=[{'column': 1, 'dir': direction}]), client
            ).data
        ]
        for direction in ('asc', 'desc')
        for length in (1, 2, 3)
    }
    client.indices.delete(index=index)
    whole = {'asc': ['b', 'a', 'c'], 'desc': ['c', 'a', 'b']}
    assert pages == {(direction, length): whole[direction][:length] for direction, length in pages}


def test_a_document_without_a_number_sorts_below_the_lowest_an_integer_field_holds(client: SearchClient):
    """PRD-O2: both engines sort a missing `integer` as -2147483648, so documents without a value stood among those
    that hold it, by their key. Catches them mixed, in either direction, from the front of the list or its end."""
    index = 'dtb-test-docs-lowest'
    if client.indices.exists(index=index):
        client.indices.delete(index=index)
    properties = {'id': {'type': 'keyword'}, 'n': {'type': 'integer'}}
    client.indices.create(index=index, body={'mappings': {'properties': properties}, 'settings': SETTINGS})
    for key, body in {'a': {'n': -(2**31)}, 'b': {}, 'c': {'n': -(2**31)}, 'd': {}, 'e': {'n': 5}}.items():
        client.index(index=index, id=key, body={'id': key, **body})
    client.indices.refresh(index=index)
    columns = [IndexColumn('id', text='keyword'), IndexColumn('n', type='number', number='integer')]
    by_number = SearchTable(index, columns, unique_key='id')
    pages = {
        (direction, start): [
            row['id']
            for row in by_number.fetch_sync(
                request('id', 'n', start=start, length=3, order=[{'column': 1, 'dir': direction}]), client
            ).data
        ]
        for direction in ('asc', 'desc')
        for start in (0, 3)
    }
    client.indices.delete(index=index)
    assert pages == {
        ('asc', 0): ['b', 'd', 'a'],
        ('asc', 3): ['c', 'e'],
        ('desc', 0): ['e', 'c', 'a'],
        ('desc', 3): ['d', 'b'],
    }


PRICES = 'dtb-test-docs-prices'


def priced() -> list[dict[str, Any]]:
    """600 documents: a price of 0 to 1000 which about two of them share, 5 % without one, and a rank of 0 to 4."""
    draw = random.Random(1)  # noqa: S311
    amounts = [round(draw.uniform(0, 1000), 2) for _ in range(300)]
    documents: list[dict[str, Any]] = []
    for number in range(600):
        price = {} if draw.random() < 0.05 else {'price': draw.choice(amounts)}
        documents.append({'id': f'{number:03}', 'rank': draw.randrange(5), **price})
    return documents


@pytest.fixture(scope='module')
def prices(client: SearchClient) -> Iterator[list[dict[str, Any]]]:
    """The documents of the index PRICES, one shard, whose `price` is a `scaled_float`."""
    if client.indices.exists(index=PRICES):
        client.indices.delete(index=PRICES)
    properties = {
        'id': {'type': 'keyword'},
        'price': {'type': 'scaled_float', 'scaling_factor': 100},
        'rank': {'type': 'integer'},
    }
    settings = {'number_of_shards': 1, 'number_of_replicas': 0}
    client.indices.create(index=PRICES, body={'mappings': {'properties': properties}, 'settings': settings})
    documents = priced()
    actions = [action for each in documents for action in ({'index': {'_index': PRICES, '_id': each['id']}}, each)]
    if isinstance(client, Elasticsearch):  # it has no `params`, and takes the actions as `operations`
        answer = client.bulk(operations=actions, refresh=True)
    else:
        answer = client.bulk(body=actions, params={'refresh': 'true'})
    assert not answer['errors'], answer
    yield documents
    client.indices.delete(index=PRICES)


@pytest.mark.parametrize('direction', ['desc', 'asc'])
@pytest.mark.parametrize('kind', ['scaled_float', None], ids=['declared', 'undeclared'])
def test_a_page_sorted_by_a_scaled_float_field_holds_the_rows_of_that_order(
    client: SearchClient, prices: list[dict[str, Any]], kind: NumberKind | None, direction: str
):
    """PRD-O3, PRD-C10: OpenSearch 2.19 and 3.10 answer a sort by a `scaled_float` first with other documents, mostly
    descending, unless the search tracks scores (OpenSearch issue 17833); Elasticsearch answers it right. The price
    comes first, the rank the other way second, then the key as the price. The last page is past a window of 50, so it
    is read by the reversed sort. Catches the wrong rows on any of the three pages, for either declaration."""
    down = direction == 'desc'
    whole = sorted(prices, key=lambda each: each['id'], reverse=down)
    whole.sort(key=lambda each: each['rank'], reverse=not down)
    whole.sort(key=lambda each: each.get('price', -1), reverse=down)  # a missing price is the lowest (PRD-O2)
    price = IndexColumn('price', type='number', number=kind, searchable=kind is not None)  # a searched one declares it
    columns = [IndexColumn('id', text='keyword'), price, IndexColumn('rank', type='number', number='integer')]
    order = [{'column': 1, 'dir': direction}, {'column': 2, 'dir': 'asc' if down else 'desc'}]

    def page(start: int, window: int) -> list[tuple[str, float | None]]:
        by_price = SearchTable(PRICES, columns, unique_key='id', max_result_window=window)
        response = by_price.fetch_sync(request('id', 'price', 'rank', start=start, order=order), client)
        assert response.error is None, response.error
        return [(row['id'], row['price']) for row in response.data]

    pages = {'first': page(0, 10_000), 'later': page(200, 10_000), 'last': page(590, 50)}
    starts = {'first': 0, 'later': 200, 'last': 590}
    assert pages == {
        name: [(each['id'], each.get('price')) for each in whole[start : start + 10]] for name, start in starts.items()
    }


def test_a_filter_for_a_day_a_nanosecond_field_cannot_hold_is_refused_and_one_at_its_ends_answered(
    client: SearchClient,
):
    """PRD-F24, PRD-E2: both engines refuse a range of a `date_nanos` field outside 1970 to 2262 with a 400, in words of
    their own, which the library reads. Catches the 400 raised, and the ends refused that the field holds."""
    index = 'dtb-test-docs-nanos'
    if client.indices.exists(index=index):
        client.indices.delete(index=index)
    properties = {'id': {'type': 'keyword'}, 'at': {'type': 'date_nanos'}}
    client.indices.create(index=index, body={'mappings': {'properties': properties}, 'settings': SETTINGS})
    for key, body in {'a': {'at': '1970-01-01'}, 'b': {}, 'c': {'at': '2262-04-10T10:00:00Z'}}.items():
        client.index(index=index, id=key, body={'id': key, **body})
    client.indices.refresh(index=index)
    days = SearchTable(index, [IndexColumn('id', text='keyword'), Column('at', type='date')], unique_key='id')

    def answer(condition: str, *values: str) -> object:
        response = days.fetch_sync(request('id', 'at', **criterion('at', condition, *values)), client)
        return response.errorCode or [row['id'] for row in response.data]

    answers = {
        (condition, day): answer(condition, day)
        for condition in ('=', '!=', '<', '>=')
        for day in ('1969-12-31', '1970-01-01', '2262-04-10', '2262-04-12', '9999-12-31')
    }
    client.indices.delete(index=index)
    outside = {key: found for key, found in answers.items() if key[1] in ('1969-12-31', '2262-04-12', '9999-12-31')}
    assert set(map(str, outside.values())) == {'invalid_date'}, outside
    assert [answers['=', '1970-01-01'], answers['=', '2262-04-10'], answers['>=', '1970-01-01']] == [
        ['a'],
        ['c'],
        ['a', 'c'],
    ]


def test_dates_in_a_keyword_field_are_sorted_as_text(client: SearchClient):
    """PRD-O2: a date column over a `keyword` field of ISO dates sorts by their text. Both engines refuse the
    `numeric_type` that a `date_nanos` field needs there. Catches that 400 raised, for a table 2.8.1 answered."""
    index = 'dtb-test-docs-nanos'
    if client.indices.exists(index=index):
        client.indices.delete(index=index)
    properties = {'id': {'type': 'keyword'}, 'at': {'type': 'keyword'}}
    client.indices.create(index=index, body={'mappings': {'properties': properties}, 'settings': SETTINGS})
    for key, body in {'a': {'at': '2020-01-01'}, 'b': {}, 'c': {'at': '2021-05-05'}}.items():
        client.index(index=index, id=key, body={'id': key, **body})
    client.indices.refresh(index=index)
    by_date = SearchTable(index, [IndexColumn('id', text='keyword'), Column('at', type='date')], unique_key='id')
    rows = by_date.fetch_sync(request('id', 'at', order=[{'column': 1, 'dir': 'desc'}]), client).data
    client.indices.delete(index=index)
    assert [row['id'] for row in rows] == ['c', 'a', 'b']


def test_a_term_on_analysed_text_is_no_scope_of_one_value(client: SearchClient):
    """PRD-F31, as docs/usage.md warns: `term` compares one word of analysed text, so a tenant `apple` is shown the rows of
    `Apple pie` too; on the text's `keyword` field it shows the whole value's alone, and None is refused by the
    cluster. Catches the guide's advice going wrong on an engine."""

    def shown(scope: dict[str, Any]) -> tuple[list[str], int]:
        answer = table.fetch_sync(request(*NAMES), client, scope=scope)
        return sorted(found(answer)), answer.recordsTotal

    assert shown({'term': {'title': 'apple'}}) == (['a1', 'd4'], 2)
    assert shown({'term': {'title.keyword': 'Apple pie'}}) == (['a1'], 1)
    assert shown({'term': {'title.keyword': 'apple'}}) == ([], 0)
    with pytest.raises(Exception, match='400'):
        shown({'term': {'title.keyword': None}})


async def test_the_async_client_answers_like_the_sync_one(client: SearchClient, async_client: AsyncSearchClient):
    params = request(*NAMES, search={'value': 'apple'}, order=[{'column': 0, 'dir': 'desc'}])
    assert await table.fetch(params, async_client) == table.fetch_sync(params, client)


def test_a_page_is_a_slice_of_the_order(client: SearchClient):
    response = table.fetch_sync(request(*NAMES, start=1, length=2, order=[{'column': 0, 'dir': 'asc'}]), client)
    assert ids(response) == ['b2', 'c3']


# Two indices, the second of which maps none of the sorted fields but `id`: an index pattern or an alias whose newer
# indices lack a field the older ones map
across = SearchTable(
    f'{INDEX},{LINES_INDEX}',
    [
        IndexColumn('id', text='keyword'),
        IndexColumn('title'),
        IndexColumn('pages', type='number', number='integer'),
        Column('created', type='date'),
        Column('active', type='boolean'),
    ],
    unique_key='id',
)


@pytest.mark.parametrize(
    ('column', 'ascending'),
    [
        (1, ['l1', 'a1', 'b2', 'c3', 'e5', 'd4']),  # a keyword field sorts capitals first
        (2, ['c3', 'l1', 'a1', 'd4', 'b2', 'e5']),
        (3, ['c3', 'l1', 'd4', 'e5', 'a1', 'b2']),
        (4, ['c3', 'l1', 'b2', 'e5', 'a1', 'd4']),
    ],
    ids=['string', 'number', 'date', 'boolean'],
)
def test_an_order_on_a_field_an_index_does_not_map_puts_its_documents_with_those_without_a_value(
    client: SearchClient, column: int, ascending: list[str]
):
    """SPEC-O2.5: l1's index maps none of the sorted fields, so its document has no value for them, as c3 has none
    for `pages`, `created` and `active`: first ascending, last descending, ties broken by the key. The sort named no
    `unmapped_type`, so the shard of an index without the field failed ("No mapping found for [pages] in order to sort
    on") and the answer raised `PartialResultError`."""
    names = ('id', 'title', 'pages', 'created', 'active')
    for direction, expected in (('asc', ascending), ('desc', ascending[::-1])):
        response = across.fetch_sync(request(*names, order=[{'column': column, 'dir': direction}]), client)
        assert ids(response) == expected, direction


def test_a_key_an_index_does_not_map_fails_every_search(client: SearchClient):
    """SPEC-O2.7, PRD section 5: the key's sort names no type for an index without its field, so the shard of
    `dtb-test-docs-lines`, which does not map `title`, fails, and the answer raises instead of leaving the order of its
    documents to chance. `check_mapping` names the index (SPEC-D8.11)."""
    keyed_by_title = SearchTable(f'{INDEX},{LINES_INDEX}', [IndexColumn('id', text='keyword'), IndexColumn('title')],
                                 unique_key='title')  # fmt: skip
    with pytest.raises(PartialResultError):
        keyed_by_title.fetch_sync(request('id', 'title'), client)
    with pytest.raises(
        SchemaError, match=f'"title" is the key, sorted by "title.keyword", which is not mapped in {LINES_INDEX},'
    ):
        keyed_by_title.check_mapping_sync(client)


# -- searches ---


@pytest.mark.parametrize(
    ('text', 'expected'),
    [
        ('apple', ['a1', 'd4']),  # the title, analysed or whole; the body's analysed `apples` is another token
        ('APPL', ['a1', 'd4']),  # a substring of the whole title, in any case
        ('ple', ['a1', 'd4']),  # SPEC-F11.5: a substring in the middle of the whole title (`Apple`, `apple`)
        ('green', ['b2', 'd4']),  # an analysed body word
        ('p?e', []),  # `?` is text: unescaped, the wildcard `*p?e*` would find "Apple pie"
        ('a*b', []),  # `*` is text too
        ('ann', ['a1']),  # the dotted author field
        ('bread green', ['b2']),  # SPEC-F1.1: the title of b2 and its body; as one text it found d4's `green` too
        ('green !apple', ['b2']),  # SPEC-F5.3: d4's title holds `apple`
        ('!apple', ['b2', 'c3', 'e5']),  # SPEC-F5.1: c3 and e5 have no author, which passes
        ('!x', ['a1', 'b2', 'c3', 'd4', 'e5']),  # SPEC-F35.2 and SPEC-F6.2: a word of one character adds nothing
        ('"', ['a1', 'b2', 'c3', 'd4', 'e5']),  # SPEC-F6.2: no word at all
        ('12', []),  # SPEC-F32.1: a1 and d4 have 12 pages, but the number column takes no part in the search
        ('2026', []),  # SPEC-F32.1: nor does the date column, which a1, b2 and e5 hold
        ('apple 12', []),  # SPEC-F1.3: a1's title holds `apple` and its pages 12, but the number column takes no part
    ],
)
def test_the_global_search(client: SearchClient, text: str, expected: list[str]):
    assert found(table.fetch_sync(request(*NAMES, search={'value': text}), client)) == expected


def _group(kind: str, term: str, *columns: str) -> dict[str, Any]:
    """The `search` part of a group (``kind`` `groups` or `groupsFixed`) over the columns ``columns`` of NAMES."""
    entry: dict[str, Any] = {'columns': [NAMES.index(name) for name in columns], 'term': term}
    return {kind: [{**entry, **({'name': 'g'} if kind == 'groupsFixed' else {})}]}


def _fixed(*terms: str) -> list[dict[str, str]]:
    return [{'name': f'f{number}', 'term': term} for number, term in enumerate(terms)]


@pytest.mark.parametrize(
    ('search', 'fixed', 'expected'),
    [
        ('', ['apple'], ['a1', 'd4']),  # SPEC-F46.2: as the global search `apple` (test_the_global_search)
        ('green', ['apple'], ['d4']),  # the global search finds b2 and d4, the fixed term a1 and d4: AND
        ('', ['apple', 'pie'], ['a1']),  # two fixed terms: `pie` is in the title of a1 only
    ],
)
def test_a_fixed_search_narrows_the_rows_as_one_more_global_search(
    client: SearchClient, search: str, fixed: list[str], expected: list[str]
):
    """SPEC-F46.2, SPEC-F46.12 on the cluster: the rows of the body the recording tests pin as the global search's."""
    response = table.fetch_sync(request(*NAMES, search={'value': search, 'fixed': _fixed(*fixed)}), client)
    assert found(response) == expected


@pytest.mark.parametrize(
    ('column', 'term', 'expected'),
    [
        ('title', 'apple', ['a1', 'd4']),
        ('title', 'apple granny', []),  # SPEC-F2.2: `granny` is in a1's body, not its title; the global search finds a1
    ],
)
def test_a_fixed_search_of_a_column_needs_every_word_in_that_column(
    client: SearchClient, column: str, term: str, expected: list[str]
):
    """SPEC-F46.3, SPEC-F2.2 on the cluster."""
    response = table.fetch_sync(request(*NAMES, column_search={column: {'fixed': _fixed(term)}}), client)
    assert found(response) == expected


def test_a_fixed_search_of_a_column_is_anded_with_a_column_search(client: SearchClient):
    """SPEC-F46.3 on the cluster: `apple` in the title is a1 and d4; `ann` in the author is a1."""
    column_search = {'title': {'fixed': _fixed('apple')}, 'author': {'value': 'ann'}}
    assert found(table.fetch_sync(request(*NAMES, column_search=column_search), client)) == ['a1']


@pytest.mark.parametrize('kind', ['groups', 'groupsFixed'])
@pytest.mark.parametrize(
    ('term', 'columns', 'expected'),
    [
        ('apple granny', ('title', 'body'), ['a1']),  # the words are in different columns of the group
        ('granny', ('title', 'author'), []),  # SPEC-F46.4: `granny` is in a1's body, which the group does not search
        ('crumble', ('title', 'title'), ['d4']),  # a column listed twice
    ],
)
def test_a_group_is_a_global_search_over_only_its_columns(
    client: SearchClient, kind: str, term: str, columns: tuple[str, ...], expected: list[str]
):
    """SPEC-F46.4 on the cluster: a `groupsFixed` entry answers as a `groups` one."""
    response = table.fetch_sync(request(*NAMES, search=_group(kind, term, *columns)), client)
    assert found(response) == expected


def test_a_group_and_a_fixed_term_combine_with_the_global_search_with_and(client: SearchClient):
    """SPEC-F46.4 on the cluster: the group over `title` and `body` with `apple` finds a1 and d4; with the global
    search `green` (b2, d4) it is d4, and with the global search `ann` (a1) it is a1; a fixed term `green` beside the
    group is d4 too."""
    group = _group('groups', 'apple', 'title', 'body')
    assert found(table.fetch_sync(request(*NAMES, search=group), client)) == ['a1', 'd4']
    assert found(table.fetch_sync(request(*NAMES, search={'value': 'green', **group}), client)) == ['d4']
    assert found(table.fetch_sync(request(*NAMES, search={'value': 'ann', **group}), client)) == ['a1']
    assert found(table.fetch_sync(request(*NAMES, search={**group, 'fixed': _fixed('green')}), client)) == ['d4']


@pytest.mark.parametrize(
    ('column', 'value', 'expected'),
    [
        (2, 'granny apples', ['a1']),
        (2, 'apples', ['a1', 'd4']),  # SPEC-F11.6: the body is analysed text only, and `apples` is one of its tokens
        (2, 'apple', []),  # SPEC-F11.6: ... of which `apple` is not a part
        (2, '"green tea"', ['b2']),  # SPEC-F4.1: a phrase; d4's body holds `green` only
        (2, 'green tea', ['b2']),  # SPEC-F2.1: both words; as one text it found d4's `green` too
        (1, 'CRUMBLE', ['d4']),
        (3, '12', ['a1', 'd4']),  # a number column matches exactly
        (4, '2026-07', ['a1', 'b2']),  # a date column takes a month
        (4, '2026', ['a1', 'b2', 'e5']),
        (4, '2026-07-15 10:00:00', ['a1']),  # a day with a time after it is that day, one date term, not two words
    ],
)
def test_a_column_search(client: SearchClient, column: int, value: str, expected: list[str]):
    """SPEC-F11.6 (the text-only `body`), SPEC-F22.4 (a month, and a year, on a date column), SPEC-F33.1 (a number is
    matched exactly), SPEC-F34.1 (a day with a time after it)."""
    params = request(*NAMES)
    params.columns[column].search.value = value
    assert found(table.fetch_sync(params, client)) == expected


@pytest.mark.parametrize('column', ['only_text', 'both'])
@pytest.mark.parametrize(
    ('text', 'expected'),
    [
        # A word the analyser splits is a phrase of its tokens (PRD-F11): p1 holds `a` alone and p4 holds the tokens in
        # the other order, so neither is found. p5 (`a b`) has the same tokens in the same order, and is found.
        ('a-b', ['p3', 'p5']),
        ('!a-b', ['p1', 'p2', 'p4']),
    ],
)
def test_a_word_the_analyser_splits_is_a_phrase_of_its_tokens(
    client: SearchClient, column: str, text: str, expected: list[str]
):
    """SPEC-F11.7. As a `match` (any token) `a-b` also found p1, p2 and p4, and `!a-b` left only a row without them."""
    params = request(*PHRASE_NAMES)
    params.columns[PHRASE_NAMES.index(column)].search.value = text
    assert found(phrases.fetch_sync(params, client)) == expected


@pytest.mark.parametrize('column', ['only_text', 'both'])
@pytest.mark.parametrize(
    ('condition', 'expected'),
    [('contains', ['p3', 'p5']), ('!contains', ['p1', 'p2', 'p4'])],
)
def test_searchbuilder_contains_on_analysed_text_is_the_same_phrase(
    client: SearchClient, column: str, condition: str, expected: list[str]
):
    """SPEC-F11.7: SearchBuilder `contains` and a word of a column search find the same rows."""
    assert found(phrases.fetch_sync(request(*PHRASE_NAMES, **criterion(column, condition, 'a-b')), client)) == expected


@pytest.mark.parametrize('column', ['only_text', 'both'])
def test_searchbuilder_contains_with_padding_finds_the_text_inside_it(client: SearchClient, column: str):
    """SPEC-F11.7 on a value sent as typed (#68): the analyser drops the spaces of ` a-b `, and on text+keyword the
    wildcard `* a-b *` finds nothing, so the rows are those of `a-b`."""
    response = phrases.fetch_sync(request(*PHRASE_NAMES, **criterion(column, 'contains', ' a-b ')), client)
    assert found(response) == ['p3', 'p5']


@pytest.mark.parametrize(
    ('column', 'expected'),
    # analysed text holds no space; the wildcard `* *` finds the rows holding one, as SQL's substring does
    [('only_text', []), ('both', ['p4', 'p5'])],
)
def test_searchbuilder_contains_of_one_space(client: SearchClient, column: str, expected: list[str]):
    """SPEC-F11.7 on a blank value sent as typed (#68): the phrase has no token, the wildcard `* *` is a space."""
    response = phrases.fetch_sync(request(*PHRASE_NAMES, **criterion(column, 'contains', ' ')), client)
    assert found(response) == expected


def everywhere(text: str) -> dict[str, Any]:
    return {'search': {'value': text}}


def in_title(text: str) -> dict[str, Any]:
    return {'column_search': {'title': {'value': text}}}


def in_label(text: str) -> dict[str, Any]:
    return {'column_search': {'label': {'value': text}}}


@pytest.mark.parametrize(
    ('title', 'body', 'expected'),
    [
        ('x_y', in_title('x_y'), True),  # SPEC-F11.2: `_` is text
        ('xay', in_title('x_y'), False),
        ('red apple', everywhere('“red apple”'), True),  # SPEC-F4.2
        ('50 plum', in_title('50"'), True),  # SPEC-F4.4: it searches `50`
        ('plum', in_title('"plum'), True),  # SPEC-F4.4: unclosed, it searches `plum`
        ('5" pipe', everywhere('!5"'), False),  # SPEC-F4.5: it excludes `5"`
        ('50', everywhere('!5"'), True),  # SPEC-F4.5: and not `50`
        ('red apple', everywhere('"apple red'), True),  # SPEC-F4.9: no phrase, so `apple` and `red` in any order
        ('apple pie', everywhere('"apple red'), False),
        ('red apple', everywhere('"apple red"'), False),  # SPEC-F4.1, the phrase the unclosed quote must not become
        ('red*', everywhere('red*'), True),  # SPEC-F8.3
        ('redx', everywhere('red*'), False),
        ('re?', everywhere('re?'), True),
        ('rex', everywhere('re?'), False),
        ('xa*by', criterion('title', 'contains', 'a*b'), True),  # SPEC-F8.4
        ('xaby', criterion('title', 'contains', 'a*b'), False),
        ('red not apple', everywhere('red NOT apple'), True),  # SPEC-F8.6: `NOT` is a word
        ('red apple', everywhere('red NOT apple'), False),
        ('red', everywhere('red NOT apple'), False),  # as a negation it would find this one
        ('red not apple', everywhere('red not apple'), True),
        ('red apple', everywhere('red\napple'), True),  # SPEC-F7.1: a line break is a space
        ('red apple', everywhere('red\rapple'), True),
        ('red apple', everywhere(f'red{chr(0x2028)}apple'), True),
        ('red apple', everywhere(f'red{chr(0x2029)}apple'), True),
        ('red', everywhere('red\napple'), False),
        ('a\nb', {'column_search': {'title': {'multi_values': ['a\nb']}}}, True),  # SPEC-F7.2: an exact value
        ('a b', {'column_search': {'title': {'multi_values': ['a\nb']}}}, False),
        ('a\nb', criterion('title', '=', 'a\nb'), True),
        ('a b', criterion('title', '=', 'a\nb'), False),
    ],
)
def test_the_smart_search_finds_a_document_by_the_rule_its_statement_gives(
    client: SearchClient, title: str, body: dict[str, Any], expected: bool
):
    """SPEC-F4.1, SPEC-F4.2, SPEC-F4.4, SPEC-F4.5, SPEC-F4.9, SPEC-F7.1, SPEC-F7.2, SPEC-F8.3, SPEC-F8.4, SPEC-F8.6,
    SPEC-F11.2 (named in the comments), on a text+keyword column: the document f6 holds the text as its title, and is
    found or is not. Each case is asked on its own, so that a document that differs from the next in one character
    cannot answer for it."""
    with added_document(client, title=title, body='x'):
        assert ('f6' in found(table.fetch_sync(request(*NAMES, **body), client))) is expected


#: The label as one whole string only, a keyword column: the wildcard alone decides, so what an analyser drops tells
#: rows apart (the cases of SPEC-F11.9 are the same texts on text+keyword)
whole = SearchTable(
    INDEX, [IndexColumn('id', text='keyword'), IndexColumn('label', field='label.keyword', text='keyword')],
    unique_key='id',
)  # fmt: skip


@pytest.mark.parametrize(
    ('text', 'body', 'expected'),
    [
        ('a b”', everywhere('"a b”'), True),  # SPEC-F4.3: one document at a time, each against the same search
        ('a b', everywhere('"a b”'), False),
        ('“a b', everywhere('"a b”'), False),
        ('“a b', everywhere('“a b"'), True),
        ('a b”', everywhere('“a b"'), False),
        ('a b', everywhere('“a b"'), False),
        ('x “abc', everywhere('“abc'), True),  # SPEC-F4.6: the curly quote stays as text
        ('abc', everywhere('“abc'), False),
        ('"a b”', everywhere('!"a b”'), False),  # SPEC-F4.7: a negated mixed pair keeps its straight quote
        ('a b”', everywhere('!"a b”'), True),
        (' a ', everywhere('" a "'), True),  # SPEC-F4.8: a phrase keeps the spaces inside its quotes
        ('xax', everywhere('" a "'), False),
        ('a', everywhere('" a "'), False),
        ('-red', everywhere('-red'), True),  # SPEC-F8.2: `-red` is text
        ('red', everywhere('-red'), False),
        ('50%', everywhere('50%'), True),  # SPEC-F11.1: `%` is text
        ('50 plum', everywhere('50%'), False),
        ('a*b', in_label('a*b'), True),  # SPEC-F11.4: `*` and `?` are text in a column search, each its own character
        ('axb', in_label('a*b'), False),
        ('a?b', in_label('a*b'), False),
        ('a?b', in_label('a?b'), True),
        ('axb', in_label('a?b'), False),
        ('a*b', in_label('a?b'), False),
    ],
)
def test_what_an_analyser_drops_tells_rows_apart_on_a_keyword_column(
    client: SearchClient, text: str, body: dict[str, Any], expected: bool
):
    """SPEC-F4.3, SPEC-F4.6, SPEC-F4.7, SPEC-F4.8, SPEC-F8.2, SPEC-F11.1, SPEC-F11.4 on OpenSearch: the column is a
    keyword column."""
    with added_document(client, label=text):
        assert ('f6' in found(whole.fetch_sync(request('id', 'label', **body), client))) is expected


@pytest.mark.parametrize(
    ('searched', 'other', 'body'),
    [
        ('-red', 'red', everywhere('-red')),
        (' a ', 'a', everywhere('" a "')),
        ('a b”', 'a b', everywhere('"a b”')),
        ('50%', '50 plum', everywhere('50%')),
        ('a*b', 'a?b', in_title('a*b')),
    ],
)
def test_what_the_analyser_drops_does_not_tell_rows_apart_on_text_and_keyword(
    client: SearchClient, searched: str, other: str, body: dict[str, Any]
):
    """SPEC-F11.9: both rows are found, as the analysed half of the word matches the tokens (SPEC-F11.7). It pins
    today's result: the text of a row is its title, one row at a time."""
    for title in (searched, other):
        with added_document(client, title=title, body='x'):
            assert 'f6' in found(table.fetch_sync(request(*NAMES, **body), client))


def test_a_negation_leaves_every_other_document_and_a_missing_field_passes(client: SearchClient):
    """SPEC-F6.5: `!pipe` and `!pipe ""` find the same, all five, c3 (no author) among them (missing on OpenSearch is
    a NULL; an empty word kept as a condition would drop it)."""
    plain = found(table.fetch_sync(request(*NAMES, column_search={'author': {'value': '!pipe'}}), client))
    quoted = found(table.fetch_sync(request(*NAMES, column_search={'author': {'value': '!pipe ""'}}), client))
    assert plain == quoted == ['a1', 'b2', 'c3', 'd4', 'e5']


@pytest.mark.parametrize(
    ('text', 'expected'),
    [('Alpha', ['p1']), (f' {chr(0xA0)}Alpha{chr(0x3000)}', ['p1']), ('Alph', []), ('alpha', ['p4'])],
)
def test_a_column_search_on_a_hooked_column_matches_the_whole_stored_value(
    client: SearchClient, text: str, expected: list[str]
):
    """SPEC-D17.1: the `term` on the keyword field finds `enc:Alpha` only: not the superset `enc:Alphabet` (p2), not
    the padded `enc: Alpha ` (p3) and, case-sensitive as a hooked column is (PRD-D21), not `enc:alpha` (p4), which
    `alpha` finds (SPEC-F9.8: the library adds no folding, so `alpha` does not find `enc:Alpha`). A recording client
    cannot show that the server matches the whole value and not a substring."""
    params = request('id', 'secret', column_search={'secret': {'value': text}})
    assert found(hooked.fetch_sync(params, client)) == expected


@pytest.mark.parametrize(
    ('text', 'expected'),
    [('Alpha', ['p1']), (f' {chr(0xA0)}Alpha{chr(0x3000)}', ['p1']), ('Alph', []), ('alpha', ['p4'])],
)
def test_the_global_search_on_a_hooked_column_matches_the_whole_stored_value(
    client: SearchClient, text: str, expected: list[str]
):
    """SPEC-D12.1, SPEC-D12.3: the same `term` as the column search, so the same four documents: not the superset
    `enc:Alphabet` (p2) nor the padded `enc: Alpha ` (p3), where a wildcard finds them, and `alpha` finds `enc:alpha`
    (p4) only. The `id` column, searched as text beside it, holds none of these words."""
    assert found(hooked.fetch_sync(request('id', 'secret', search={'value': text}), client)) == expected


@pytest.mark.parametrize(
    ('hook', 'expected'),
    [(lambda _: 5, ['p1']), (lambda _: True, ['p2']), (lambda _: 1.5, ['p3'])],
    ids=['int', 'bool', 'float'],
)
def test_a_hook_result_that_is_no_string_finds_the_same_rows_by_equality_and_in_a_list(
    client: SearchClient, hook: Callable[[str], object], expected: list[str]
):
    """SPEC-D15.2 on a real server: the hook's result is sent as the JSON value it is, and a keyword field reads the
    number 5 as the text `5`, `true` as the JSON `true` it holds, and 1.5 as `1.5`. `=` sent the Python text, whose
    `True` found nothing where the list found the row."""
    coded = SearchTable(
        PHRASE_INDEX,
        [IndexColumn('id', text='keyword'), IndexColumn('coded', text='keyword', search_value=hook)],
        unique_key='id',
    )
    equal = coded.fetch_sync(request('id', 'coded', **criterion('coded', '=', 'x')), client)
    listed = coded.fetch_sync(request('id', 'coded', column_search={'coded': {'multi_values': ['x']}}), client)
    assert found(equal) == found(listed) == expected


@pytest.mark.parametrize(
    ('value', 'expected'),
    [
        ('apple pie', ['a1']),  # SPEC-F16.1: an exact match in any case; not d4, `apple crumble`
        ('^Apple pie$', ['a1']),  # SPEC-F16.2
        ('Apple pie|Date loaf', ['a1', 'e5']),
        ('^(Apple pie|Date loaf)$', ['a1', 'e5']),
    ],
)
def test_a_multi_select_matches_whole_values(client: SearchClient, value: str, expected: list[str]):
    """SPEC-F16.1, SPEC-F16.2."""
    params = request(*NAMES)
    params.columns[1].search.value = value
    params.columns[1].search.regex = True
    assert found(table.fetch_sync(params, client)) == expected


@pytest.mark.parametrize(
    ('column', 'values', 'expected'),
    [(0, ['a1', 'e5'], ['a1', 'e5']), (3, ['12', '60'], ['a1', 'd4', 'e5']), (4, ['2026-07-16'], ['b2'])],
)
def test_multi_values_match_exactly(client: SearchClient, column: int, values: list[str], expected: list[str]):
    """SPEC-F20.1: a list of values is an exact match for each."""
    params = request(*NAMES)
    params.columns[column].search.multi_values = values
    assert found(table.fetch_sync(params, client)) == expected


# -- SearchBuilder ---


@pytest.mark.parametrize(
    ('column', 'condition', 'values', 'expected'),
    [
        ('id', '=', ['a1'], ['a1']),
        ('title', '=', ['Apple pie'], ['a1']),
        ('title', '!=', ['Apple pie'], ['b2', 'c3', 'd4', 'e5']),
        # Analysed text: a phrase of the words. `=`, `starts` and `ends` are refused there (PRD-D19)
        ('body', 'contains', ['green apples'], ['d4']),
        ('body', '!contains', ['green apples'], ['a1', 'b2', 'c3', 'e5']),
        ('title', 'contains', ['TART'], ['c3']),
        ('title', '!contains', ['apple'], ['b2', 'c3', 'e5']),
        ('title', 'starts', ['apple'], ['a1', 'd4']),
        ('title', '!starts', ['APPLE'], ['b2', 'c3', 'e5']),
        ('title', 'ends', ['PIE'], ['a1']),
        ('title', 'starts', ['PIE'], []),  # `Apple pie` ends with it, and does not start with it
        ('title', '!starts', ['PIE'], ['a1', 'b2', 'c3', 'd4', 'e5']),
        ('title', 'ends', ['APPLE'], []),  # `Apple pie` holds it, and does not end with it
        ('title', '!ends', ['APPLE'], ['a1', 'b2', 'c3', 'd4', 'e5']),
        ('id', '!ends', ['1'], ['b2', 'c3', 'd4', 'e5']),
        ('pages', '=', ['12'], ['a1', 'd4']),
        ('pages', '>', ['12'], ['b2', 'e5']),
        ('pages', '<', ['30'], ['a1', 'd4']),
        ('pages', '<=', ['30'], ['a1', 'b2', 'd4']),
        ('pages', '!between', ['12', '30'], ['c3', 'e5']),  # c3 has no pages, which passes (PRD-F37)
        # SPEC-F25.10: a number with a fraction is that number, on an integer field
        ('pages', '>', ['12.5'], ['b2', 'e5']),
        ('pages', '<', ['12.5'], ['a1', 'd4']),
        ('pages', '=', ['12.5'], []),
        ('pages', '=', ['12.0'], ['a1', 'd4']),
        ('pages', 'between', ['11.5', '12.5'], ['a1', 'd4']),
        ('pages', 'between', ['12', '30'], ['a1', 'b2', 'd4']),
        ('pages', 'null', [], ['c3']),
        ('created', '=', ['2026-07-15'], ['a1']),
        ('created', '<', ['2026-07-15'], ['d4', 'e5']),
        ('created', '<=', ['2026-07-15'], ['a1', 'd4', 'e5']),
        ('created', '>', ['2026-07-15'], ['b2']),
        ('created', '>=', ['2026-07-15'], ['a1', 'b2']),
        ('created', 'between', ['2026-02-10', '2026-07-15'], ['a1', 'e5']),
        # SPEC-F37.3: c3 has no date, which passes
        ('created', '!=', ['2026-07-15'], ['b2', 'c3', 'd4', 'e5']),
        ('created', '!between', ['2026-02-10', '2026-07-15'], ['b2', 'c3', 'd4']),
        ('created', 'contains', ['2026-07'], ['a1', 'b2']),
        ('author', 'null', [], ['c3']),
        ('author', '!null', [], ['a1', 'b2', 'd4', 'e5']),
    ],
)
def test_searchbuilder_conditions(
    client: SearchClient, column: str, condition: str, values: list[str], expected: list[str]
):
    """SPEC-F9.4 for `ends` and `!starts` too: the value is in another case than stored. SPEC-F21.1: the six conditions
    on a date, SPEC-F27.6: `<`, `between` and `!between` on a number, SPEC-F25.10, SPEC-F37.3."""
    assert found(table.fetch_sync(request(*NAMES, **criterion(column, condition, *values)), client)) == expected


def test_a_day_on_a_date_time_field_is_its_utc_day(client: SearchClient):
    """SPEC-F21.2 on a date-time field, measured: SearchClient holds an instant, and a day bounds it in UTC
    (PRD-F21). e5 was written on the 1st at -05:00, which is the 2nd in UTC; d4 was written on the 2nd, which is
    the 3rd in UTC, so a day read as written answers d4 instead. An entry of a list sends the same range
    (tests/test_opensearch.py)."""
    params = request('id', 'seen', **criterion('seen', '=', '2026-08-02'))
    assert found(timed.fetch_sync(params, client)) == ['e5']


@pytest.mark.parametrize(
    ('condition', 'values', 'expected'),
    [
        ('=', ['9999-12-31'], ['f6']),
        ('contains', ['9999'], ['f6']),
        ('<=', ['9999-12-31'], ['d4', 'e5', 'f6']),
        ('between', ['2026-08-03', '9999-12-31'], ['d4', 'f6']),
        ('!=', ['9999-12-31'], ['a1', 'b2', 'c3', 'd4', 'e5']),
    ],
)
def test_a_condition_that_reaches_the_last_day_has_no_upper_bound_on_opensearch(
    client: SearchClient, condition: str, values: list[str], expected: list[str]
):
    """SPEC-F24.1 on the server: f6 holds the open-end marker 9999-12-31, so `=` and a year span find it with no upper
    bound, and `<=` it, sent as `exists`, finds every document with a `seen`. It catches a range OpenSearch reads
    otherwise than the library meant: an open end that misses the last day, or an `exists` that finds a1 to c3."""
    with added_document(client, seen='9999-12-31T00:00:00Z'):
        params = request('id', 'seen', **criterion('seen', condition, *values))
        assert found(timed.fetch_sync(params, client)) == expected


# -- exact matches in any case (PRD-F9) ---


@pytest.mark.parametrize(
    ('body', 'expected'),
    [
        (criterion('title', '=', 'apple PIE'), ['a1']),  # SPEC-F9.2
        ({'column_search': {'title': {'multi_values': ['APPLE PIE', 'date LOAF']}}}, ['a1', 'e5']),  # SPEC-F9.3
    ],
)
def test_an_exact_match_on_a_string_column_ignores_case(
    client: SearchClient, body: dict[str, Any], expected: list[str]
):
    assert found(table.fetch_sync(request(*NAMES, **body), client)) == expected


LABEL_NAMES = ('id', 'label')
labelled = SearchTable(
    INDEX, [IndexColumn('id', text='keyword'), IndexColumn('label')], unique_key='id'
)  # e5 holds `ÄPFEL`


@pytest.mark.parametrize(
    ('body', 'expected'),
    [
        # SPEC-F9.9: a whole word, which the analysed text folds. Only a server before 3.1 proves that fold (in CI
        # the 2.19 leg): from 3.1 on the `regexp` on the whole string finds the row as well.
        ({'search': {'value': 'äpfel'}}, ['e5']),
        ({'search': {'value': 'äpf'}}, ['e5'] if FOLDS_BEYOND_ASCII else []),  # SPEC-F9.10: a substring
        ({'search': {'value': 'ÄPF'}}, ['e5']),  # and is found in its own case on every server
        (criterion('label', '=', 'äpfel'), ['e5'] if FOLDS_BEYOND_ASCII else []),  # SPEC-F9.11: an exact match
        (criterion('label', '=', 'ÄPFEL'), ['e5']),
        (criterion('label', '=', 'BÄR'), ['d4'] if FOLDS_BEYOND_ASCII else []),  # stored small, searched capital
    ],
)
def test_a_letter_outside_ascii_is_folded_from_opensearch_3_1_on(
    client: SearchClient, body: dict[str, Any], expected: list[str]
):
    """PRD-F9, SPEC-L1.7 on Elasticsearch (9 folds, 8.19 does not): a substring and an exact match in another case find
    `ÄPFEL` from OpenSearch 3.1 on, whose
    case-insensitive `regexp` folds letters outside ASCII (measured on 3.1.0 to 3.10.0); on 3.0 and 2.19 it folds
    ASCII letters only (measured on 3.0.0 and 2.19.7), and they miss it. A row turning red means the server folds
    differently, and PRD-F9 says so no longer."""
    assert found(labelled.fetch_sync(request(*LABEL_NAMES, **body), client)) == expected


whole_label = SearchTable(
    INDEX,
    [IndexColumn('id', text='keyword'), IndexColumn('label', field='label.keyword', text='keyword')],
    unique_key='id',
)  # the label as one whole string only, so no analysed word can answer for it: c3 holds LONGEST


@pytest.mark.parametrize('condition', ['=', 'contains'])
def test_the_longest_search_text_is_answered_in_any_case(client: SearchClient, condition: str):
    """PRD-F14, PRD-F9 (SPEC-F9.17): a measurement of the server, not of the `regexp` form: what it does with the
    longest text of ASCII letters a search may hold, as a case-insensitive `term` (`=`) and a case-insensitive
    `wildcard` (`contains`; `starts` and `ends` are the same kind of query). OpenSearch's documentation warns that
    on 2.x and earlier the cost of a case-insensitive query can grow exponentially with the number of characters. A
    row turns red when a server refuses or fails such a query at 255 letters, or stops folding at that length."""
    params = request(*LABEL_NAMES, **criterion('label', condition, LONGEST.lower()))
    assert found(whole_label.fetch_sync(params, client)) == ['c3']


@pytest.mark.parametrize(
    'value',
    [
        pytest.param(REPEATED_LETTER, id='one-letter-repeated'),
        pytest.param(DOTTED, id='dots'),
        pytest.param(LONGEST_PATTERN, id='longest-pattern'),
    ],
)
def test_a_regular_expression_of_255_code_points_is_answered(client: SearchClient, value: str):
    """PRD-F14, PRD-F9 (SPEC-F9.17): a value with a cased letter outside ASCII is a `regexp` query, up to 255 code
    points; each row is that long, as a substring, open at both ends. One letter repeated is the text a server
    refuses earliest of those measured (at 400 letters, where it answers 500 of the alphabet in turn). The dots
    make a pattern of 514 UTF-16 units, and the row also turns red when a dot loses its backslash. The longest
    pattern is 768 units, against the 1,000 a server allows by default (`index.max_regex_length`, which counts
    UTF-16 units). Searched in the stored case, so every server finds it. A row turns red when a server refuses or
    fails such a query."""
    params = request(*LABEL_NAMES, **criterion('label', 'contains', value))
    assert found(whole_label.fetch_sync(params, client)) == ['d4']


@pytest.mark.parametrize('operator', OPERATORS)
def test_a_character_of_the_regular_expression_syntax_in_a_value_is_that_character(client: SearchClient, operator: str):
    """SPEC-F9.16: a1 holds Ä, the character, Z. Without its backslash the server rejects the pattern (`\\`) or
    finds b2 as well (`@`, and `~` on OpenSearch 2.19 only: the 2.19 leg is the one that turns red for it)."""
    params = request(*LABEL_NAMES, **criterion('label', '=', f'Ä{operator}Z'))
    assert found(whole_label.fetch_sync(params, client)) == ['a1']


def test_punctuation_in_a_value_is_matched_as_written(client: SearchClient):
    """SPEC-F9.16: every ASCII character that is not a letter or a digit, in one value. It turns red when a server
    rejects or misreads a backslash before a punctuation mark, or the line feed, carriage return or space that are
    sent without one, or when one of twelve operators has lost its backslash:
    `"`, `#`, `&`, `(`, `)`, `*`, `+`, `<`, `?`, `[`, `{` and the vertical bar. A bare `.` is caught by the row of
    dots above, and `@`, `\\` and `~` by the rows before this one."""
    params = request(*LABEL_NAMES, **criterion('label', '=', f'Ä{PUNCTUATION}Z'))
    assert found(whole_label.fetch_sync(params, client)) == ['a1']


folded = SearchTable(INDEX, [IndexColumn('id', text='keyword'), IndexColumn('folded', text='keyword')], unique_key='id')


@pytest.mark.parametrize(
    ('mark', 'expected'),
    [
        pytest.param(ASTERISK, ['a1', 'b2'], id='asterisk'),  # as any string, it would find every row
        pytest.param(QUESTION, ['c3', 'd4'], id='question-mark'),  # as any one character, every row as well
        pytest.param(BACKSLASH, ['e5'], id='backslash'),  # as the escape of a wildcard, no row
    ],
)
def test_a_fullwidth_mark_is_searched_as_the_character_its_field_folds_it_to(
    client: SearchClient, mark: str, expected: list[str]
):
    """SPEC-F9.20: `folded` is a keyword field whose normalizer makes the mark an ASCII `*`, `?` or `\\`, in what
    is stored and in what is searched. a1 and b2 hold `a*b`, with the ASCII and with the fullwidth asterisk; c3 and
    d4 hold `a?b` in the same two forms; e5 holds `a\\b` in both and `axyb`. A search for `a`, the mark, `b` finds
    the rows holding the ASCII or the fullwidth character there, and no other."""
    params = request('id', 'folded', **criterion('folded', 'contains', f'a{mark}b'))
    assert found(folded.fetch_sync(params, client)) == expected


NUMBER_FIELDS = {
    'byte': 'n_byte',
    'short': 'n_short',
    'integer': 'pages',
    'long': 'n_long',
    'unsigned_long': 'n_unsigned',
    'float': 'n_float',
    'half_float': 'n_half',
}


def numbers_in(field: str, kind: NumberKind) -> SearchTable:
    """A table whose one number column reads ``field`` and declares ``kind``. ``double`` on a field of another type is a
    kind that does not match the mapping: the library refuses no finite number for it, so the server's own answer
    shows (PRD section 5)."""
    column = IndexColumn('n', field=field, type='number', number=kind)
    return SearchTable(INDEX, [IndexColumn('id', text='keyword'), column], unique_key='id')


@pytest.mark.parametrize(('kind', 'last', 'first'), NUMBER_EDGES)
def test_a_declared_kind_refuses_where_the_server_does_and_answers_where_it_answers(
    client: SearchClient, kind: NumberKind, last: str, first: str
):
    """SPEC-D23.1 on a real server: a value the server answers is answered through the declared column, a value it
    refuses is `invalid_number` before the query, and the same value through a column declared `double` is the
    server's own 400 on OpenSearch and no row on Elasticsearch (SPEC-L1.6). So the edge the kind carries is the
    server's, including the exact edge of `byte` and `short` (an integer's) and the rounding edge of `float`, which the
    measurement of decision 011 only bracketed; the
    `half_float` pair through a float straddles its edge."""
    field = NUMBER_FIELDS[kind]
    assert numbers_in(field, kind).fetch_sync(request('id', 'n', **criterion('n', '=', last)), client).error is None
    params = request('id', 'n', **criterion('n', '=', first))
    assert numbers_in(field, kind).fetch_sync(params, client).errorCode == 'invalid_number'
    if ELASTIC:  # SPEC-L1.6: Elasticsearch finds nothing for it, without an error
        assert ids(numbers_in(field, 'double').fetch_sync(params, client)) == []
        return
    with pytest.raises(BAD_REQUEST):
        numbers_in(field, 'double').fetch_sync(params, client)


def test_a_declared_unsigned_long_refuses_minus_one_in_a_list_where_the_server_answers_the_largest_number(
    client: SearchClient,
):
    """SPEC-D23.2, PRD section 5: a `terms` query reads -1 on an `unsigned_long` as 2^64-1 and answers the document that
    holds it, without an error, so a column declared `double` returns c3 for a list of -1. The right kind refuses it."""
    params = request('id', 'n', column_search={'n': {'multi_values': ['-1']}})
    # SPEC-L1.6: Elasticsearch finds nothing for -1 there
    assert ids(numbers_in('n_unsigned', 'double').fetch_sync(params, client)) == ([] if ELASTIC else ['c3'])
    assert numbers_in('n_unsigned', 'unsigned_long').fetch_sync(params, client).errorCode == 'invalid_number'


def test_a_declared_scaling_factor_refuses_where_a_scaled_float_clamps(client: SearchClient):
    """SPEC-D23.21 on a real server: `n_scaled` (factor 100) clamps a number whose scaled value passes 2^63 to the
    largest value it holds, c3's, so without the factor the next double past the edge and 1e300 find c3, a wrong match
    without an error. With `scaling_factor=100` both are `invalid_number`, and the edge itself, c3's own value, still
    finds c3."""
    edge = 2.0**63 / 100
    past = repr(math.nextafter(edge, math.inf))
    unscaled = numbers_in('n_scaled', 'scaled_float')
    column = IndexColumn('n', field='n_scaled', type='number', number='scaled_float', scaling_factor=100)
    declared = SearchTable(INDEX, [IndexColumn('id', text='keyword'), column], unique_key='id')
    for text in (past, '1e300'):
        params = request('id', 'n', **criterion('n', '=', text))
        assert ids(unscaled.fetch_sync(params, client)) == ['c3']
        assert declared.fetch_sync(params, client).errorCode == 'invalid_number'
    assert ids(declared.fetch_sync(request('id', 'n', **criterion('n', '=', repr(edge))), client)) == ['c3']


def test_a_255_digit_number_is_answered_by_a_double_and_refused_by_a_float_field(client: SearchClient):
    """SPEC-D23.7 on a real server: the floor of every number column, a number of at most 255 characters, is finite as a
    double, which `double` takes; a `float` field refuses it, which is why `float` has a kind."""
    params = request('id', 'n', **criterion('n', '=', '9' * 255))
    assert numbers_in('n_float', 'float').fetch_sync(params, client).errorCode == 'invalid_number'
    if ELASTIC:  # SPEC-L1.6: Elasticsearch finds nothing for it, without an error
        assert ids(numbers_in('n_float', 'double').fetch_sync(params, client)) == []
        return
    with pytest.raises(BAD_REQUEST):
        numbers_in('n_float', 'double').fetch_sync(params, client)


#: What a number finds of b2, the only document with a value (0.0) in `n_double`, `n_float` and `n_half`, through the
#: library: the counts for `=`, a `multi_values` list, `<`, `<=`, `>` and `>=`. A number whose double is zero
#: (`-1e-400`, which the unit tests show sends the body of `0`) goes as `0`, so it has the answers of 0.0; a nonzero one
#: goes as it is, so the field's own rounding answers, as docs/databases.md records from the raw queries. `-1e-400` is
#: not run on `n_float`: the answers of `1e-50` there are the same, and the unit tests show it sent as `0`.
ZERO_COUNTS = (1, 1, 0, 1, 0, 1)
TINY_NUMBER_COUNTS = [
    ('n_double', 'double', '-1e-400', ZERO_COUNTS),
    ('n_half', 'half_float', '-1e-400', ZERO_COUNTS),
    ('n_float', 'float', '-1e-50', (0, 0, 0, 0, 1, 1)),
    ('n_float', 'float', '1e-50', (1, 1, 0, 1, 0, 1)),
    ('n_half', 'half_float', '-1e-10', (0, 0, 0, 0, 1, 1)),
    ('n_half', 'half_float', '1e-10', (1, 1, 1, 1, 0, 0)),
]


@pytest.mark.parametrize(('field', 'kind', 'text', 'counts'), TINY_NUMBER_COUNTS)
def test_what_a_tiny_number_finds_of_a_zero_through_each_kind_of_field(
    client: SearchClient, field: str, kind: NumberKind, text: str, counts: tuple[int, ...]
):
    """SPEC-F25.15 on a real server: b2 is the only document with a value, 0.0, in each of `n_double`, `n_float` and
    `n_half`, so the counts are its answers (another document with one would change them). A number whose double is
    zero is sent as `0` and has the answers of 0.0, `-1e-400` too, where it would be -0.0 and keep `=`, `<=` and a
    list from finding b2 and let `>` find it. A nonzero number is sent as it is and the field rounds it:
    a `float` field reads `-1e-50`, and a `half_float` field `-1e-10`, as -0.0, which is not 0.0, and `1e-50` and
    `1e-10` as 0.0, in `=` and a list; a `half_float` range rounds its bound in the direction of the range, so `<` and
    `>=` with `1e-10` answer as the exact number does, where a `float` range rounds to the nearest float first. The
    counts of a row are the whole result, so a mismatch shows which cell differs."""
    table = numbers_in(field, kind)
    params = [
        request('id', 'n', **criterion('n', '=', text)),
        request('id', 'n', column_search={'n': {'multi_values': [text, '7']}}),
        *(request('id', 'n', **criterion('n', condition, text)) for condition in ('<', '<=', '>', '>=')),
    ]
    found = tuple(len(ids(table.fetch_sync(one, client))) for one in params)
    assert found == counts


def test_a_date_field_declared_as_a_string_fails_a_global_search_with_the_clients_error(client: SearchClient):
    """PRD-D8 today's result: a column is a string column unless declared, and the global search puts a string column's
    text on its field. `created` is a `date` field, so the server refuses the text with a 400 that reaches the
    application as the client's `RequestError` (docs/databases.md, "A date or number field takes part in the global
    search unless it is declared"). The declared case is `test_the_global_search` (`table` declares `created` as
    `type='date'`): `apple` answers a1 and d4."""
    undeclared = SearchTable(
        INDEX, [IndexColumn('id', text='keyword'), IndexColumn('title'), Column('created')], unique_key='id'
    )
    with pytest.raises(BAD_REQUEST):
        undeclared.fetch_sync(request('id', 'title', 'created', search={'value': 'apple'}), client)


def test_the_declaration_of_the_live_tables_fits_their_mapping(client: SearchClient):
    """SPEC-D8.4 on a real server: the answer of `_field_caps` is read as the recording client's is, a nested field, a
    `.keyword` sub-field and the document id included, so a fitting declaration returns True."""
    assert table.check_mapping_sync(client) is True
    assert timed.check_mapping_sync(client) is True


def test_a_plain_column_on_a_keyword_field_finds_nothing_and_the_check_names_the_fix(client: SearchClient):
    """PRD-D8 today's result (#264): a plain `Column` is read as `text+keyword`, so `=` on it terms on `id.keyword`,
    which a `keyword` field has not: no row, no error (as the key, its sort fails every search instead). The start-up
    check finds it, with the other mismatches of #264, in one `SchemaError`: a date and a boolean field declared as
    strings and a number kind that is not the field's (SPEC-D8.5)."""
    columns = [
        IndexColumn('key', field='id', text='keyword'),
        Column('id'),
        Column('created'),
        Column('active'),
        IndexColumn('pages', type='number', number='long'),
    ]
    wrong = SearchTable(INDEX, columns, unique_key='key')
    assert found(wrong.fetch_sync(request('id', **criterion('id', '=', 'a1')), client)) == []
    with pytest.raises(SchemaError) as raised:
        wrong.check_mapping_sync(client)
    text = str(raised.value)
    assert '"id"' in text and 'text="keyword"' in text
    assert '"created"' in text and 'type="date"' in text
    assert '"active"' in text and 'type="boolean"' in text
    assert '"pages"' in text and 'number="integer"' in text


#: A pattern that matches no index of the cluster, as `logs-*` does before its first index exists
NO_INDEX = 'dtb-test-none-*'
nothing = SearchTable(
    NO_INDEX, [IndexColumn('id', text='keyword'), IndexColumn('title', options=True)], unique_key='id'
)


async def test_a_pattern_that_matches_no_index_is_the_empty_table_and_the_check_says_so(
    client: SearchClient, async_client: AsyncSearchClient
):
    """SPEC-E9.6 on a real server: a search, a count and a search with aggregations on a pattern that matches no index
    answer no shard and, the last, no `aggregations` (RUN on 3.10.0 and 2.19.7). The table is empty, its list empty,
    the counts of `cascade` too; through `fetch` as through `fetch_sync`. The start-up check is what tells a mistyped
    pattern: it says that no index matches it (PRD-D8)."""
    panes = {'searchPanes': {'title': ['x']}, 'searchPanes_options': {'cascade': True}}
    params = request('id', 'title', search={'value': 'apple'}, **panes)
    for response in (nothing.fetch_sync(params, client), await nothing.fetch(params, async_client)):
        assert response.error is None, response.error
        assert (response.recordsTotal, response.recordsFiltered, response.data) == (0, 0, [])
        assert response.searchPanes is not None
        assert response.searchPanes.options == {'title': []}
    with pytest.raises(SchemaError) as raised:
        nothing.check_mapping_sync(client)
    assert str(raised.value).startswith(f'No index matches "{NO_INDEX}"')


async def test_the_async_check_reads_the_live_mapping(async_client: AsyncSearchClient):
    """SPEC-D8.4 on a real server, through `AsyncOpenSearch`."""
    assert await table.check_mapping(async_client) is True


# -- wildcard fields and fields that are not indexed (SPEC-D8.9) ---

# The descending sort of the wildcard field `wd` (doc values on) came back in ascending order on 3.10.0 (MEASURED
# 2026-11-30, that version only; 3.0 to 3.9 were not tried) and in descending order on 2.19.7.
WILDCARD_DESCENDS_ASCENDING = bool(URL) and not ELASTIC and SEARCH_VERSION >= (3, 0)  # ES sorts it right
#: OpenSearch before 3.5.0 finds no document under a nested knn filter other than exact values (MEASURED: 2.19.7 to
#: 3.4.0 wrong, 3.5.0 to 3.10.0 right; k-NN #2990): PRD-D26's stated limit, docs/databases.md
NESTED_FILTERS_FAIL = bool(URL) and not ELASTIC and SEARCH_VERSION < (3, 5)


def string_table(field: str, **column: Any) -> SearchTable:
    return SearchTable(
        INDEX, [IndexColumn('id', text='keyword'), IndexColumn(field, text='keyword', **column)], unique_key='id'
    )


def searched(field: str, **search: Any) -> DTParams:
    return request('id', field, column_search={field: search})


#: Every search of a string column, with the rows the `keyword` field `k` answers (a1 `Apple pie`, b2 `Banana bread`,
#: d4 `apple crumble`; c3 and e5 hold none, which a negation keeps, PRD-F37)
STRING_SEARCHES = [
    pytest.param(lambda f: request('id', f, search={'value': 'apple'}), ['a1', 'd4'], id='global'),
    pytest.param(lambda f: searched(f, value='apple'), ['a1', 'd4'], id='column'),
    pytest.param(
        lambda f: searched(f, value='^(Apple pie|Banana bread)$', regex=True), ['a1', 'b2'], id='multi-select'
    ),
    pytest.param(lambda f: searched(f, multi_values=['Apple pie', 'Banana bread']), ['a1', 'b2'], id='multi-values'),
    pytest.param(lambda f: request('id', f, **criterion(f, '=', 'apple pie')), ['a1'], id='equals'),
    pytest.param(
        lambda f: request('id', f, **criterion(f, '!=', 'apple pie')), ['b2', 'c3', 'd4', 'e5'], id='not-equals'
    ),
    pytest.param(lambda f: request('id', f, **criterion(f, 'contains', 'APPLE')), ['a1', 'd4'], id='contains'),
    pytest.param(lambda f: request('id', f, **criterion(f, 'starts', 'apple')), ['a1', 'd4'], id='starts'),
    pytest.param(lambda f: request('id', f, **criterion(f, 'ends', 'bread')), ['b2'], id='ends'),
    pytest.param(lambda f: request('id', f, **criterion(f, 'null')), ['c3', 'e5'], id='null'),
    pytest.param(lambda f: request('id', f, **criterion(f, '!null')), ['a1', 'b2', 'd4'], id='not-null'),
]


@pytest.mark.parametrize('field', ['k', 'w', 'wd'])
@pytest.mark.parametrize(('build', 'expected'), STRING_SEARCHES)
def test_a_wildcard_field_answers_every_search_of_a_keyword_column_as_a_keyword_field_does(
    client: SearchClient, field: str, build: Callable[[str], DTParams], expected: list[str]
):
    """SPEC-D8.9, MEASURED 2026-11-30 on 3.10.0 and 2.19.7: the rows are those of the `keyword` field `k` holding the
    same values, which the rows listed also name, so a wildcard field is no worse than a keyword one for a search."""
    assert found(string_table(field).fetch_sync(build(field), client)) == expected


@pytest.mark.parametrize('field', ['w', 'wd'])
def test_the_check_returns_true_for_a_keyword_column_on_a_wildcard_field_that_is_not_sorted_by(
    client: SearchClient, field: str
):
    """SPEC-D8.9: the false finding was "mapped as wildcard, which no column type reads", on a field that answers
    every search. The column is declared `orderable=False`, as a wildcard field cannot be sorted by (SPEC-D8.7)."""
    assert string_table(field, orderable=False).check_mapping_sync(client) is True


@pytest.mark.parametrize(
    ('direction', 'normal'), [('asc', ['c3', 'e5', 'a1', 'b2', 'd4']), ('desc', ['d4', 'b2', 'a1', 'e5', 'c3'])]
)
@pytest.mark.parametrize('field', ['k', 'wd'])
def test_a_wildcard_field_with_doc_values_sorted_descending_comes_back_ascending_on_opensearch_3(
    client: SearchClient, field: str, direction: str, normal: list[str]
):
    """SPEC-D8.9, SPEC-L1.7 (Elasticsearch orders `wd` as asked both ways), MEASURED on 3.10.0 only (not on 3.0 to
    3.9) and on 2.19.7: the `keyword` field `k` is ordered as
    asked on both; `wd` ascending is too, but descending it comes back in ascending order on OpenSearch 3, with no
    error. That is why SPEC-D8.7 refuses a wildcard field to sort by."""
    params = request('id', field, order=[{'column': 1, 'dir': direction}])
    expected = normal
    if field == 'wd' and direction == 'desc' and WILDCARD_DESCENDS_ASCENDING:
        expected = ['e5', 'c3', 'a1', 'b2', 'd4']  # the values ascend; the key still runs descending
    assert ids(string_table(field).fetch_sync(params, client)) == expected


def test_a_keyword_field_that_is_not_indexed_answers_equals_and_finds_no_substring(client: SearchClient):
    """SPEC-D8.9, MEASURED 2026-11-30 on 3.10.0 and 2.19.7: `=` is read from the doc values, but a substring search
    (a wildcard query) needs the index and finds nothing, without an error: today's result, silent."""
    unindexed = string_table('k_off')
    assert found(unindexed.fetch_sync(request('id', 'k_off', **criterion('k_off', '=', 'apple pie')), client)) == ['a1']
    # SPEC-L1.7: Elasticsearch answers the substring from the doc values
    contains = criterion('k_off', 'contains', 'apple')
    assert found(unindexed.fetch_sync(request('id', 'k_off', **contains), client)) == (['a1', 'd4'] if ELASTIC else [])


def test_the_check_raises_for_a_keyword_column_on_a_field_that_is_not_indexed(client: SearchClient):
    """SPEC-D8.9: the silent mistake of the test above is the one the check names, with the column, the field and the
    declaration that fits. On Elasticsearch it is no mistake, and the check fits it (SPEC-L1.7)."""
    if ELASTIC:
        assert string_table('k_off').check_mapping_sync(client) is True
        return
    with pytest.raises(SchemaError) as raised:
        string_table('k_off').check_mapping_sync(client)
    assert re.search(r'"k_off".*not indexed.*searchable=False', str(raised.value), re.DOTALL)


def number_column(field: str) -> Column:
    return IndexColumn(field, type='number', number='integer')


def date_column(field: str) -> Column:
    return Column(field, type='date')


def boolean_column(field: str) -> Column:
    return Column(field, type='boolean')


BY_ID = [{'column': 0, 'dir': 'asc'}]


def all_asked(field: str, **order: Any) -> DTParams:
    return request('id', field, order=[{'column': 1, **order}])


def filtered(field: str, condition: str, *values: str) -> DTParams:
    return request('id', field, order=BY_ID, **criterion(field, condition, *values))


#: (indexed field, the field holding its values with `index: false`, its column, and the cases with the rows both answer)
UNINDEXED = [
    (
        'pages',
        'n_off',
        number_column,
        [
            (lambda f: filtered(f, '=', '12'), ['a1', 'd4']),
            (lambda f: filtered(f, '>', '12'), ['b2', 'e5']),
            (
                lambda f: request('id', f, order=BY_ID, column_search={f: {'multi_values': ['12', '60']}}),
                ['a1', 'd4', 'e5'],
            ),
            (lambda f: all_asked(f, dir='asc'), ['c3', 'a1', 'd4', 'b2', 'e5']),
            (lambda f: all_asked(f, dir='desc'), ['e5', 'b2', 'd4', 'a1', 'c3']),
        ],
    ),
    (
        'created',
        'd_off',
        date_column,
        [
            (lambda f: filtered(f, '=', '2026-07-15'), ['a1']),
            (lambda f: filtered(f, '>=', '2026-07-16'), ['b2']),
            (lambda f: request('id', f, order=BY_ID, column_search={f: {'multi_values': ['2026-07-16']}}), ['b2']),
            (lambda f: all_asked(f, dir='asc'), ['c3', 'd4', 'e5', 'a1', 'b2']),
            (lambda f: all_asked(f, dir='desc'), ['b2', 'a1', 'e5', 'd4', 'c3']),
        ],
    ),
    (
        'active',
        'b_off',
        boolean_column,
        [
            (lambda f: filtered(f, '=', 'true'), ['a1', 'd4']),
            (lambda f: filtered(f, '!=', 'true'), ['b2', 'c3', 'e5']),
            (lambda f: all_asked(f, dir='asc'), ['c3', 'b2', 'e5', 'a1', 'd4']),
            (lambda f: all_asked(f, dir='desc'), ['d4', 'a1', 'e5', 'b2', 'c3']),
        ],
    ),
]
UNINDEXED_CASES = [
    pytest.param(field, column, build, expected, id=f'{field}-{number}')
    for indexed, copy, column, cases in UNINDEXED
    for field in (indexed, copy)
    for number, (build, expected) in enumerate(cases)
]


@pytest.mark.parametrize(('field', 'column', 'build', 'expected'), UNINDEXED_CASES)
def test_a_number_date_or_boolean_field_that_is_not_indexed_answers_as_the_indexed_field_does(
    client: SearchClient,
    field: str,
    column: Callable[[str], Column],
    build: Callable[[str], DTParams],
    expected: list[str],
):
    """SPEC-D8.9, MEASURED 2026-11-30 on 3.10.0 and 2.19.7: `=`, a range, a list and an order are read from the doc
    values, so the rows are those of the indexed field `pages`, `created` or `active` (the same values), which the
    cases also run on."""
    flagged = SearchTable(INDEX, [IndexColumn('id', text='keyword'), column(field)], unique_key='id')
    assert ids(flagged.fetch_sync(build(field), client)) == expected


@pytest.mark.parametrize(
    ('copy', 'column'), [('n_off', number_column), ('d_off', date_column), ('b_off', boolean_column)]
)
def test_the_check_returns_true_for_a_number_date_or_boolean_field_that_is_not_indexed(
    client: SearchClient, copy: str, column: Callable[[str], Column]
):
    """SPEC-D8.9: such a field answers every filter and order (the test above), so the check must not raise for it."""
    flagged = SearchTable(INDEX, [IndexColumn('id', text='keyword'), column(copy)], unique_key='id')
    assert flagged.check_mapping_sync(client) is True


# The tests below declare string columns on a boolean mapping. An OpenSearch column is string unless declared boolean
# (PRD-D8), so PRD-F43 does not change their outcomes: the fix is to declare the column boolean, as docs/databases.md
# says. The cases with the column declared boolean follow them.


@pytest.mark.parametrize('value', ['1', 'true', 'abc'])
def test_searchbuilder_equality_on_a_boolean_field_matches_nothing_today(client: SearchClient, value: str):
    """A string column on a boolean mapping: the column is a default (text+keyword) string column, and `=` queries its
    keyword subfield `active.keyword`, which a boolean mapping does not have: no document matches, whatever the value.
    PRD-D8/PRD-F43 apply once the column is declared boolean."""
    flagged = SearchTable(INDEX, [IndexColumn('id', text='keyword'), Column('active')], unique_key='id')
    assert found(flagged.fetch_sync(request('id', 'active', **criterion('active', '=', value)), client)) == []


def test_searchbuilder_equality_on_a_boolean_field_itself(client: SearchClient):
    """A keyword-kind string column on a boolean mapping terms on `active` itself, which a boolean field answers for
    `true`. The adopter's fix for the refusals below is to declare the column boolean."""
    flagged = SearchTable(
        INDEX, [IndexColumn('id', text='keyword'), IndexColumn('active', text='keyword')], unique_key='id'
    )
    assert found(flagged.fetch_sync(request('id', 'active', **criterion('active', '=', 'true')), client)) == [
        'a1',
        'd4',
    ]


@pytest.mark.parametrize('value', ['1', 'abc'])
def test_a_keyword_column_on_a_boolean_field_fails_for_a_term_that_is_no_boolean(client: SearchClient, value: str):
    """Today's result: SearchClient rejects a term other than true/false on a boolean field, so the search raises. An
    adopter who declares a keyword column on a boolean mapping declares it wrong; declared boolean (PRD-D8, PRD-F43)
    `1` is answered (`test_searchbuilder_on_a_declared_boolean_column`) and `abc` is refused with `invalid_filter`."""
    flagged = SearchTable(
        INDEX, [IndexColumn('id', text='keyword'), IndexColumn('active', text='keyword')], unique_key='id'
    )
    with pytest.raises(BAD_REQUEST):
        flagged.fetch_sync(request('id', 'active', **criterion('active', '=', value)), client)


# The column declared boolean (PRD-D8): `active` is true for a1 and d4, false for b2 and e5, missing in c3. The spec
# statements cited speak of their own four-row fixture; the rows here are the same cases on this index.

FLAG_NAMES = ('id', 'active')
flags = SearchTable(INDEX, [IndexColumn('id', text='keyword'), Column('active', type='boolean')], unique_key='id')


@pytest.mark.parametrize(
    ('condition', 'values', 'expected'),
    [
        ('=', ['1'], ['a1', 'd4']),  # the term OpenSearch rejects on the string column above, sent as a JSON true
        ('=', ['false'], ['b2', 'e5']),
        ('!=', ['true'], ['b2', 'c3', 'e5']),  # a missing field is not true (PRD-F37)
    ],
)
def test_searchbuilder_on_a_declared_boolean_column(
    client: SearchClient, condition: str, values: list[str], expected: list[str]
):
    """SPEC-F43.1, SPEC-F43.2: what the cluster answers to the JSON booleans the backend sends."""
    params = request(*FLAG_NAMES, **criterion('active', condition, *values))
    assert found(flags.fetch_sync(params, client)) == expected


def test_a_categorical_filter_on_a_declared_boolean_column(client: SearchClient):
    """SPEC-F44.3: a `terms` query of both JSON booleans on the boolean field."""
    params = request(*FLAG_NAMES)
    params.columns[1].search.value = '^(true|0)$'
    params.columns[1].search.regex = True
    assert found(flags.fetch_sync(params, client)) == ['a1', 'b2', 'd4', 'e5']


@pytest.mark.parametrize(
    ('direction', 'expected'), [('asc', ['b2', 'e5', 'a1', 'd4']), ('desc', ['a1', 'd4', 'b2', 'e5'])]
)
def test_false_sorts_before_true(client: SearchClient, direction: str, expected: list[str]):
    """The boolean part of SPEC-O2.3, SPEC-O8.1 and SPEC-O8.2, measured: `active`, then `id` ascending, over the
    documents that have the field. Where a missing value goes and which way the key runs are PRD-O2's and PRD-O3's."""
    params = request(*FLAG_NAMES, order=[{'column': 1, 'dir': direction}, {'column': 0, 'dir': 'asc'}])
    assert [row for row in ids(flags.fetch_sync(params, client)) if row != 'c3'] == expected


@pytest.mark.parametrize(
    ('direction', 'expected'),
    [('asc', ['c3', 'a1', 'd4', 'b2', 'e5']), ('desc', ['e5', 'b2', 'd4', 'a1', 'c3'])],
)
def test_the_declared_key_breaks_ties_and_the_descending_order_is_the_exact_reverse(
    client: SearchClient, direction: str, expected: list[str]
):
    """SPEC-O3.4, measured: a1 and d4 tie on `pages` (12), and the key runs in the direction of the order; c3 has no
    `pages` and is the lowest value. The sort body, with `missing` on the key field too, is one the cluster accepts."""
    keyed = SearchTable(INDEX, COLUMNS, unique_key='id')
    response = keyed.fetch_sync(request(*NAMES, order=[{'column': 3, 'dir': direction}]), client)
    assert ids(response) == expected


def test_searchbuilder_groups_nest(client: SearchClient):
    tree = {'logic': 'OR', 'criteria': [
        {'logic': 'AND', 'criteria': [
            {'condition': '=', 'origData': 'pages', 'value': ['12']},
            {'condition': 'contains', 'origData': 'body', 'value': ['granny']},
        ]},
        {'condition': '=', 'origData': 'id', 'value': ['e5']},
        {'logic': 'AND', 'criteria': []},
    ]}  # fmt: skip
    assert found(table.fetch_sync(request(*NAMES, searchBuilder=tree), client)) == ['a1', 'e5']


# -- order ---


@pytest.mark.parametrize(
    ('column', 'direction', 'expected'),
    [
        (1, 'asc', ['a1', 'b2', 'c3', 'e5', 'd4']),  # the whole title, by code point: capitals first
        # SPEC-O2.2: a missing value is the lowest, so c3 is last descending and first ascending, where OpenSearch
        # left to itself would put it last too
        (4, 'desc', ['b2', 'a1', 'e5', 'd4', 'c3']),
        (4, 'asc', ['c3', 'd4', 'e5', 'a1', 'b2']),
    ],
)
def test_order(client: SearchClient, column: int, direction: str, expected: list[str]):
    response = table.fetch_sync(request(*NAMES, order=[{'column': column, 'dir': direction}]), client)
    assert ids(response) == expected


BUDGET = 960  # PRD-C17: measured in docs/decisions/005


def test_a_request_of_the_budget_is_answered(client: SearchClient):
    """SPEC-C17.1, PRD-C17, a guard: one word of the global search over BUDGET text+keyword columns, which reach one
    field so that the index's own limit of fields is not what is tried (docs/databases.md). The widest `bool` holds
    BUDGET clauses (tests/test_opensearch.py), within the default `indices.query.bool.max_clause_count` of 1,024. It
    catches a budget set past what the server answers, on 3.10 and on 2.19."""
    columns = [IndexColumn(f't{number}', field='title') for number in range(BUDGET)]
    names = [column.name for column in columns]
    response = SearchTable(INDEX, columns, unique_key='t0').fetch_sync(request(*names, search={'value': 'x'}), client)
    assert response.error is None


def test_a_search_of_more_clauses_than_the_cluster_takes_is_refused_and_not_raised(client: SearchClient):
    """PRD-C17: 960 different words on one text+keyword column, the budget, are 1,920 clauses. OpenSearch takes 1,024
    by default, and Elasticsearch as many as its memory and processors allow. Catches OpenSearch's 400 raised, and the
    500 of OpenSearch 2."""
    terms = [' '.join(f'w{first + n}' for n in range(16)) for first in range(0, BUDGET, 16)]
    params = request('title', search={'value': '', 'fixed': [{'term': term} for term in terms]})
    response = SearchTable(INDEX, [IndexColumn('title')], unique_key='title').fetch_sync(params, client)
    assert response.errorCode in ((None, 'request_too_large') if ELASTIC else ('request_too_large',))


def test_a_column_declared_for_the_document_id_shows_the_real_id(client: SearchClient):
    """SPEC-D11.6, measured (issue #96): the documents were indexed with the ids 1 to 5, which no `_source` holds.
    The table is ordered by its keyword key, never by the id."""
    shown = SearchTable(INDEX, [Column('_id'), IndexColumn('id', text='keyword')], unique_key='id')
    response = shown.fetch_sync(request('_id', 'id'), client)
    assert [(row['_id'], row['id']) for row in response.data] == [
        ('1', 'a1'),
        ('2', 'b2'),
        ('3', 'c3'),
        ('4', 'd4'),
        ('5', 'e5'),
    ]


LABELS = [IndexColumn('id', text='keyword'), IndexColumn('label')]  # `label` holds several values in a1 and d4
FLAGGED = [
    IndexColumn('id', text='keyword'),
    Column('active', type='boolean'),
]  # ties: a1 and d4, b2 and e5; c3 has none


@pytest.mark.parametrize(
    ('names', 'columns', 'column', 'direction'),
    [
        (NAMES, COLUMNS, 3, 'asc'),  # a1 and d4 tie on `pages`, and c3 has none
        (NAMES, COLUMNS, 3, 'desc'),
        (NAMES, COLUMNS, 1, 'asc'),
        (NAMES, COLUMNS, 1, 'desc'),
        (
            ('id', 'label'),
            LABELS,
            1,
            'asc',
        ),  # several values in a field: `asc` sorts by the least, `desc` by the greatest
        (('id', 'label'), LABELS, 1, 'desc'),
        (NAMES, COLUMNS, 4, 'asc'),  # a date (c3 has none): the server must accept `mode` on a date field too
        (NAMES, COLUMNS, 4, 'desc'),
        (('id', 'active'), FLAGGED, 1, 'asc'),  # a boolean, with ties broken by the key
        (('id', 'active'), FLAGGED, 1, 'desc'),
    ],
    ids=[
        'pages-asc',
        'pages-desc',
        'title-asc',
        'title-desc',
        'label-asc',
        'label-desc',
        'created-asc',
        'created-desc',
        'active-asc',
        'active-desc',
    ],
)
def test_a_page_read_by_the_reversed_sort_is_the_page_the_ordinary_way_gives(
    client: SearchClient, names: tuple[str, ...], columns: list[Column], column: int, direction: str
):
    """SPEC-C10.3, measured: with a table window of 3 over the 5 documents (the cluster's setting is untouched), every
    page the reversed sort serves equals the same request on a table of the default window, and every other page
    beyond the window is refused. A field of several values is the case a flip without its `mode` gets wrong, and
    `label` (several values in a1 and d4) is that case. Compared by their UTF-8 terms, `asc` sorts by the least value
    of each document: c3, d4 (`bär`), a1, e5, b2. `desc` sorts by the greatest: d4, a1, b2, e5, c3. That is not the
    reverse of the first (b2, e5, a1, d4, c3), so a reversed page that flips `asc` to a `desc` of the default `mode`
    shows other rows than the ordinary way does, and this test fails; with the `mode` of the original direction the
    reverse is exact."""
    small = SearchTable(INDEX, columns, unique_key='id', max_result_window=3)
    wide = SearchTable(INDEX, columns, unique_key='id')
    for start in range(6):
        for length in range(1, 4):
            asked = request(*names, start=start, length=length, order=[{'column': column, 'dir': direction}])
            got, expected = small.fetch_sync(asked, client), wide.fetch_sync(asked, client)
            where = f'start {start}, length {length}'
            if start + length <= 3 or 5 - start <= 3:
                assert got.errorCode is None, where
                assert ids(got) == ids(expected), where
            else:
                assert got.errorCode == 'page_out_of_range', where


@pytest.mark.parametrize(
    ('window', 'start', 'expected'),
    [
        (None, 0, (None, ['a1', 'b2', 'c3', 'd4', 'e5'])),
        (3, 2, (None, ['c3', 'd4', 'e5'])),  # 3 rows from `start`, past the window: the reversed sort reads them
        (3, 0, ('page_out_of_range', [])),  # 5 rows from `start`, more than the window reaches
    ],
    ids=['every-row', 'reversed', 'refused'],
)
def test_all_rows_are_answered_by_the_cluster_or_refused_with_its_counts(
    client: SearchClient, window: int | None, start: int, expected: tuple[str | None, list[str]]
):
    """SPEC-C12.9, measured: a request for all rows (`length` -1) runs the count first, then a search of `size`
    `filtered - start`, ordinary or reversed. The recording client cannot show that the cluster takes that size or
    the reversed body for it, nor that the count it refuses by is the one the search reports."""
    options: dict[str, Any] = {} if window is None else {'max_result_window': window}
    all_rows = SearchTable(INDEX, COLUMNS, unique_key='id', **options)
    asked = request(*NAMES, start=start, length=-1, order=[{'column': 0, 'dir': 'asc'}])
    response = all_rows.fetch_sync(asked, client)
    assert (response.errorCode, [row['id'] for row in response.data]) == expected
    assert (response.recordsTotal, response.recordsFiltered) == (5, 5)


def test_a_renamed_column_is_searched_by_its_stored_field_and_reaches_the_client_by_its_name(client: SearchClient):
    """SPEC-D2.1: `author` reads `meta.author`: a column search on it finds Bob's document, and the row has `author`,
    never `meta` nor the dotted field."""
    response = table.fetch_sync(request(*NAMES, column_search={'author': {'value': 'bob'}}), client)
    assert found(response) == ['b2']
    assert response.data[0]['author'] == 'Bob'
    assert 'meta' not in response.data[0]
    assert 'meta.author' not in response.data[0]


ALL_IDS = ['a1', 'b2', 'c3', 'd4', 'e5']


def test_a_sync_client_answers_the_base_request(client: SearchClient):
    """SPEC-A5.1: every document, in the key's order."""
    assert ids(table.fetch_sync(request(*NAMES), client)) == ALL_IDS


async def test_an_async_client_answers_the_base_request(async_client: AsyncSearchClient):
    """SPEC-A4.1: the same rows through `AsyncOpenSearch`."""
    assert ids(await table.fetch(request(*NAMES), async_client)) == ALL_IDS


@pytest.mark.parametrize('length', range(1, 7))
def test_the_page_walk_of_an_order_with_ties_holds_every_row_once_and_descending_is_its_reverse(
    client: SearchClient, length: int
):
    """SPEC-O3.2: a1 and d4 tie on `pages` (12) and c3 has none; the pages joined give each document once, in the order
    of one big page, and descending is exactly the reverse."""

    def walk(direction: str) -> list[str]:
        order = [{'column': 3, 'dir': direction}]
        pages = [
            ids(table.fetch_sync(request(*NAMES, start=s, length=length, order=order), client))
            for s in range(0, 5, length)
        ]
        return [row for page in pages for row in page]

    whole = {
        d: ids(table.fetch_sync(request(*NAMES, order=[{'column': 3, 'dir': d}]), client)) for d in ('asc', 'desc')
    }
    assert sorted(whole['asc']) == ALL_IDS
    assert whole['desc'] == whole['asc'][::-1]
    assert walk('asc') == whole['asc']
    assert walk('desc') == whole['desc']


def test_a_page_shorter_than_the_filtered_set_still_counts_the_whole_set(client: SearchClient):
    """SPEC-C2.1: `apple` finds two documents; with a length of 1 the page holds one and `recordsFiltered` stays 2."""
    page = table.fetch_sync(request(*NAMES, search={'value': 'apple'}, length=1), client)
    assert (page.recordsTotal, page.recordsFiltered, ids(page)) == (5, 2, ['a1'])


def test_a_search_that_finds_nothing_has_filtered_zero_and_the_total_intact(client: SearchClient):
    """SPEC-C2.2."""
    response = table.fetch_sync(request(*NAMES, search={'value': 'zzzzz'}), client)
    assert (response.recordsTotal, response.recordsFiltered, response.data, response.error) == (5, 0, [], None)


def test_a_start_equal_to_the_document_count_is_an_empty_page_with_both_counts(client: SearchClient):
    """SPEC-C3.1."""
    response = table.fetch_sync(request(*NAMES, start=5, length=10), client)
    assert (response.recordsTotal, response.recordsFiltered, response.data, response.error) == (5, 5, [], None)


@contextmanager
def added_document(client: SearchClient, **fields: Any) -> Iterator[None]:
    """A sixth document, in the index for the length of the block: `client` is shared by every test of the module, so
    a test that adds one leaves the index as it found it, whatever the test does. It holds a `title` and a `body`,
    unless `fields` replace them."""
    client.index(index=INDEX, id='f6', body={'id': 'f6', 'title': 'Fig tart', 'body': 'figs', **fields})
    client.indices.refresh(index=INDEX)
    try:
        yield
    finally:
        client.delete(index=INDEX, id='f6')
        client.indices.refresh(index=INDEX)


def test_the_cached_total_is_counted_again_after_the_ttl(client: SearchClient):
    """SPEC-C14.2: a document added at once is not seen; a request after the TTL (2 s, waited out) counts again. The
    TTL spans the cluster's index and refresh of the document, which took over 0.3 s on CI's 2.19.7 leg."""
    cached = SearchTable(INDEX, COLUMNS, unique_key='id', total_cache=TotalCache(ttl=2))
    params = request(*NAMES, search={'value': 'apple'})
    assert cached.fetch_sync(params, client, cache_namespace='app').recordsTotal == 5
    with added_document(client):
        assert cached.fetch_sync(params, client, cache_namespace='app').recordsTotal == 5
        time.sleep(2.05)
        assert cached.fetch_sync(params, client, cache_namespace='app').recordsTotal == 6


def test_clear_makes_the_next_request_count_the_cluster_again(client: SearchClient):
    """SPEC-C16.1: a document added after the first request is not in the total until `clear()`."""
    cache = TotalCache(ttl=3600)
    cached = SearchTable(INDEX, COLUMNS, unique_key='id', total_cache=cache)
    params = request(*NAMES, search={'value': 'apple'})
    assert cached.fetch_sync(params, client, cache_namespace='app').recordsTotal == 5
    with added_document(client):
        assert cached.fetch_sync(params, client, cache_namespace='app').recordsTotal == 5
        cache.clear()
        assert cached.fetch_sync(params, client, cache_namespace='app').recordsTotal == 6


@pytest.mark.parametrize(
    ('column', 'search', 'expected'),
    [
        # `meta.author` is missing from c3. A string column, whose missing field is "empty" (PRD-F26)
        ('author', {'value': '^(|Ann)$', 'regex': True}, ['a1', 'c3']),  # SPEC-F17.1: missing, and a value
        ('title', {'value': '^(|Apple pie)$', 'regex': True}, ['a1']),  # SPEC-F17.2: no document is empty
        ('author', {'value': '^()$', 'regex': True}, ['c3']),  # SPEC-F17.3: a group holding only the empty alternative
        ('author', {'value': '^$', 'regex': True}, ['c3']),  # SPEC-F17.4
        ('author', {'value': 'Ann||Bob', 'regex': True}, ['a1', 'b2', 'c3']),  # SPEC-F17.4: an empty one between
        ('author', {'multi_values': ['', 'Bob']}, ['b2', 'c3']),  # SPEC-F20.2
    ],
)
def test_an_empty_alternative_or_entry_matches_the_documents_without_the_field(
    client: SearchClient, column: str, search: dict[str, Any], expected: list[str]
):
    """SPEC-F17.1, SPEC-F17.2, SPEC-F17.3, SPEC-F17.4, SPEC-F20.2: "empty" on OpenSearch is a field that is missing, so
    the rows are c3's, which the recording tests' `must_not` `exists` clause only promises."""
    params = request(*NAMES, column_search={column: search})
    assert found(table.fetch_sync(params, client)) == expected


@pytest.mark.parametrize('pattern', ['^(a-b/c)$', r'^(a\-b\/c)$', r'^(\/\.\*\+\?\|\(\)\[\]\{\}\\\$\^\-)$'])
def test_a_categorical_value_with_every_mark_of_the_escape_set_finds_its_document(client: SearchClient, pattern: str):
    """SPEC-F16.3, SPEC-F19.1: the document's title is `a-b/c` or the whole set `/.*+?|()[]{}\\$^-`, which no pattern
    here may read as an operator (the `-` and `/` either way); f6 is the one document the pattern finds."""
    title = 'a-b/c' if pattern.startswith('^(a') else '/.*+?|()[]{}\\$^-'
    with added_document(client, title=title):
        params = request(*NAMES, column_search={'title': {'value': pattern, 'regex': True}})
        assert found(table.fetch_sync(params, client)) == ['f6']


@pytest.mark.parametrize(
    ('body', 'expected'),
    [
        ({'column_search': {'title': {'value': 'apple'}}, **criterion('author', '=', 'Ann')}, ['a1']),
        (  # the group is a part of the request: it keeps d4 (Cy) and drops a1, which `apple` finds as well
            {
                'column_search': {'title': {'value': 'apple'}},
                'searchBuilder': {
                    'logic': 'OR',
                    'criteria': [
                        {'condition': '=', 'origData': 'author', 'value': ['Cy']},
                        {'condition': 'null', 'origData': 'pages', 'value': []},
                    ],
                },
            },
            ['d4'],
        ),
    ],
)
def test_a_column_search_and_the_searchbuilder_tree_combine_with_and(
    client: SearchClient, body: dict[str, Any], expected: list[str]
):
    """SPEC-F12.3: `apple` finds a1 and d4, the criterion a1, the group d4 and c3; the answer is the intersection."""
    assert found(table.fetch_sync(request(*NAMES, **body), client)) == expected


def test_two_column_searches_keep_the_documents_both_find(client: SearchClient):
    """SPEC-F12.1: `apple` in the title is a1 and d4, `green` in the body is b2 and d4; both → d4."""
    title, body = {'title': {'value': 'apple'}}, {'body': {'value': 'green'}}
    answers = [found(table.fetch_sync(request(*NAMES, column_search=search), client)) for search in (title, body)]
    assert answers == [['a1', 'd4'], ['b2', 'd4']]
    assert found(table.fetch_sync(request(*NAMES, column_search={**title, **body}), client)) == ['d4']


@pytest.mark.parametrize(('search', 'expected'), [('green', ['d4']), ('bread', [])])
def test_a_column_search_and_the_global_search_keep_the_documents_both_find(
    client: SearchClient, search: str, expected: list[str]
):
    """SPEC-F12.2: `apple` in the title is a1 and d4. The global search finds b2 and d4 for `green` and b2 for
    `bread`, so the answer is the intersection, never the union."""
    body = {'column_search': {'title': {'value': 'apple'}}, 'search': {'value': search}}
    assert found(table.fetch_sync(request(*NAMES, **body), client)) == expected


@pytest.mark.parametrize(
    'search', [{'multi_values': ['Alpha', 'Alphabet']}, {'value': '^(Alpha|Alphabet)$', 'regex': True}]
)
def test_a_list_of_values_on_a_hooked_column_finds_the_documents_of_each_hooked_value(
    client: SearchClient, search: dict[str, Any]
):
    """SPEC-D15.1: p1 holds `enc:Alpha` and p2 `enc:Alphabet`, which `terms` finds whole; not p3 (`enc: Alpha `) nor p4
    (`enc:alpha`), which the hooked column's case-sensitive equality leaves out (PRD-D21)."""
    params = request('id', 'secret', column_search={'secret': search})
    assert found(hooked.fetch_sync(params, client)) == ['p1', 'p2']


@pytest.mark.parametrize('where', ['column_search', 'search'])
@pytest.mark.parametrize(('text', 'expected'), [('a\nb', ['l1']), ('a b', [])])
def test_a_line_feed_in_a_hooked_value_is_matched_as_it_is_stored(
    client: SearchClient, where: str, text: str, expected: list[str]
):
    """SPEC-D17.3 (column search), SPEC-D12.7 (global search): the keyword field holds `enc:a`, a line feed and `b`
    whole, and the `term` for `a`, a line feed and `b` finds it, while `a b` (a space for the line feed) finds nothing.
    A recording client shows the term's text but not that the server keeps a control character through the client's
    JSON and matches it exactly."""
    if where == 'column_search':
        params = request('id', 'secret', column_search={'secret': {'value': text}})
    else:
        params = request('id', 'secret', search={'value': text})
    assert found(hooked_lines.fetch_sync(params, client)) == expected


@pytest.mark.parametrize(('condition', 'expected'), [('=', ['p1']), ('!=', ['p2', 'p3', 'p4', 'p5'])])
def test_a_searchbuilder_equality_on_a_hooked_column_keeps_a_document_without_the_field_in_the_negation(
    client: SearchClient, condition: str, expected: list[str]
):
    """SPEC-D18.1: `=` `Alpha` finds p1 (`enc:Alpha`) only; `!=` finds the other four, p5 among them, which has no
    `secret` field at all: a `must_not` keeps a document without the field (PRD-F37), which only the server can show."""
    params = request('id', 'secret', **criterion('secret', condition, 'Alpha'))
    assert found(hooked.fetch_sync(params, client)) == expected


# What a recording client cannot show: that the cluster answers a value of 255 code points. The number `1` * 255 is
# one no `integer` field takes (it is refused with `invalid_number`, SPEC-D23.1), so here the numbers
# are zeros and a one.
LONG_ANSWERED = [
    ('search', everywhere('a' * 255)),
    ('title search', in_title('a' * 255)),
    ('title, 16 words', in_title(' '.join(f'q{number}' for number in range(16)))),
    ('multi_values', {'column_search': {'id': {'multi_values': ['a', 'b' * 255]}}}),
    ('categorical', {'column_search': {'id': {'value': f'^(a|{"b" * 255})$', 'regex': True}}}),
    ('=', criterion('title', '=', 'a' * 255)),
    ('contains', criterion('title', 'contains', 'a' * 255)),
    ('starts', criterion('title', 'starts', 'a' * 255)),
    ('number', criterion('pages', '=', '0' * 254 + '1')),
    ('between', criterion('pages', 'between', '1', '0' * 254 + '1')),
    ('date', criterion('created', '=', '2024-01-01' + ' ' * 245)),
]


@pytest.mark.parametrize('body', [body for _, body in LONG_ANSWERED], ids=[name for name, _ in LONG_ANSWERED])
def test_a_value_of_255_code_points_is_answered_by_the_cluster(client: SearchClient, body: dict[str, Any]):
    """SPEC-F14.4, SPEC-F14.2 (16 words in a column): the longest value is sent and no document matches it."""
    assert ids(table.fetch_sync(request(*NAMES, **body), client)) == []


def test_a_boolean_of_255_code_points_is_answered_by_the_cluster(client: SearchClient):
    """SPEC-F14.4: `true` and 251 spaces are read as `true`: a1 and d4."""
    params = request(*FLAG_NAMES, **criterion('active', '=', 'true' + ' ' * 251))
    assert found(flags.fetch_sync(params, client)) == ['a1', 'd4']


@pytest.mark.parametrize(
    'search',
    [{'value': '^(12|60)$', 'regex': True}, {'multi_values': ['12', '60']}],
    ids=['categorical', 'multi_values'],
)
def test_a_categorical_filter_on_a_number_column_matches_its_numbers(client: SearchClient, search: dict[str, Any]):
    """SPEC-F33.3: the documents whose pages are 12 or 60."""
    assert found(table.fetch_sync(request(*NAMES, column_search={'pages': search}), client)) == ['a1', 'd4', 'e5']


@pytest.mark.parametrize(
    ('tree', 'expected'),
    [
        (  # SPEC-F28.1: an OR group is a union
            {
                'logic': 'OR',
                'criteria': [
                    {'condition': '=', 'origData': 'title', 'value': ['Date loaf']},
                    {'condition': '=', 'origData': 'pages', 'value': ['12']},
                ],
            },
            ['a1', 'd4', 'e5'],
        ),
        (  # SPEC-F28.2: `apple` is a1 and d4; the nested group keeps a1 (Ann) and c3 (no pages), so only a1
            {
                'logic': 'AND',
                'criteria': [
                    {'condition': 'contains', 'origData': 'title', 'value': ['apple']},
                    {
                        'logic': 'OR',
                        'criteria': [
                            {'condition': '=', 'origData': 'author', 'value': ['Ann']},
                            {'condition': 'null', 'origData': 'pages', 'value': []},
                        ],
                    },
                ],
            },
            ['a1'],  # dropping the nested group gives a1 and d4; OR throughout gives a1, c3 and d4
        ),
    ],
)
def test_searchbuilder_groups_join_their_criteria_by_their_logic(
    client: SearchClient, tree: dict[str, Any], expected: list[str]
):
    """SPEC-F28.1, SPEC-F28.2."""
    assert found(table.fetch_sync(request(*NAMES, searchBuilder=tree), client)) == expected


@pytest.mark.parametrize(
    ('condition', 'values', 'expected'),
    [
        ('>', ['2026-08-02'], ['d4']),  # e5 is 04:00 UTC on the 2nd, d4 is 03:00 UTC on the 3rd
        ('>=', ['2026-08-03'], ['d4']),
        ('<', ['2026-08-03'], ['e5']),
        ('<=', ['2026-08-02'], ['e5']),
        ('between', ['2026-08-02', '2026-08-02'], ['e5']),  # both ends are whole days
        ('!between', ['2026-08-02', '2026-08-02'], ['a1', 'b2', 'c3', 'd4']),  # no `seen` passes (PRD-F37)
    ],
)
def test_a_range_on_a_date_time_field_compares_the_utc_day(
    client: SearchClient, condition: str, values: list[str], expected: list[str]
):
    """SPEC-F21.11: e5 was written on the 1st at -05:00 and d4 on the 2nd at -05:00, which are the 2nd and the 3rd in
    UTC; read as written, the days would be the other way round."""
    params = request('id', 'seen', **criterion('seen', condition, *values))
    assert found(timed.fetch_sync(params, client)) == expected


@pytest.mark.parametrize(
    ('column', 'fields'),
    [('author', {'meta': {'author': ''}}), ('folded', {'folded': ''})],
    ids=['text-and-keyword', 'keyword'],
)
def test_a_stored_empty_text_is_not_a_missing_field(client: SearchClient, column: str, fields: dict[str, Any]):
    """SPEC-F26.2: the document f6 stores `''`, which `null` does not find, and `!null` does. c3 has no author and is
    the only missing one; every document has a `folded` value, so none of them is missing."""
    searched = folded if column == 'folded' else table
    names = ('id', column) if column == 'folded' else NAMES
    with added_document(client, **fields):
        missing = found(searched.fetch_sync(request(*names, **criterion(column, 'null')), client))
        present = found(searched.fetch_sync(request(*names, **criterion(column, '!null')), client))
    if column == 'author':
        assert (missing, present) == (['c3'], ['a1', 'b2', 'd4', 'e5', 'f6'])
    else:
        assert (missing, present) == ([], ['a1', 'b2', 'c3', 'd4', 'e5', 'f6'])


# -- SearchPanes: selections (PRD-F47) and option lists (PRD-R8) on the cluster ---

#: An index of its own, so that no count above changes: the spec's `items` rows (v1.2.0's spec/README.md) as documents
#: `1` to `4`, and three more that only the tables naming them read: `5` and `6` hold the colours `0` and `false`
#: (SPEC-F47.7), `7` markup (SPEC-R8.3)
PANES_INDEX = 'dtb-test-docs-panes'  # owned by this module too: deleted and recreated on every run
PANES_MAPPING = {
    'properties': {
        'id': {'type': 'keyword'},
        'name': KEYWORD_TEXT,
        'colour': KEYWORD_TEXT,
        'price': {'type': 'long'},
        'made': {'type': 'date', 'format': 'strict_date'},
        'at': {'type': 'date'},
        'active': {'type': 'boolean'},
        'note': KEYWORD_TEXT,
    }
}
PANES_DOCUMENTS: list[dict[str, Any]] = [
    {'id': '1', 'name': 'Red Apple', 'colour': 'red', 'price': 7, 'made': '2024-03-05', 'at': '2024-03-05T23:30:00Z',
     'active': True},
    {'id': '2', 'name': 'reddish pear', 'colour': 'reddish', 'price': 17, 'made': '2024-12-31',
     'at': '2024-03-06T00:30:00Z', 'active': False, 'note': ''},
    {'id': '3', 'name': 'Blue 50% plum', 'colour': 'blue', 'price': 8, 'note': 'x_y'},
    {'id': '4', 'name': 'ÄPFEL', 'colour': 'RED', 'made': '2023-01-01', 'at': '2023-01-01T12:00:00Z', 'active': True,
     'note': '5" pipe'},
    {'id': '5', 'colour': '0'},
    {'id': '6', 'colour': 'false'},
    {'id': '7', 'colour': '<b>&\'"'},
]  # fmt: skip
PANES_NAMES = ('id', 'name', 'colour', 'price', 'made', 'at', 'active', 'note')
PANES_OPTIONS: dict[str, Any] = {'searchPanes_options': {'cascade': False, 'viewCount': True, 'viewTotal': False}}


def panes_table(
    *extra: str,
    base_filter: dict[str, Any] | None = None,
    options: tuple[str, ...] = ('colour', 'price', 'active', 'note'),
    searchbuilder_options: bool = False,
) -> SearchTable:
    """The `items` table over documents 1 to 4 and ``extra``, `options` declared on the columns ``options``."""
    kept: dict[str, Any] = {'terms': {'id': ['1', '2', '3', '4', *extra]}}
    return SearchTable(
        PANES_INDEX,
        [
            IndexColumn('id', text='keyword'),
            IndexColumn('name'),
            IndexColumn('colour', options='colour' in options),
            IndexColumn('price', type='number', number='long', options='price' in options),
            Column('made', type='date'),
            Column('at', type='date'),
            Column('active', type='boolean', options='active' in options),
            IndexColumn('note', options='note' in options),
        ],
        unique_key='id',
        base_filter={'bool': {'must': [kept, base_filter]}} if base_filter else kept,
        searchbuilder_options=searchbuilder_options,
    )


@pytest.fixture(scope='module')
def panes_client() -> Iterator[SearchClient]:
    client = search_client()
    if client.indices.exists(index=PANES_INDEX):  # left by an interrupted run
        client.indices.delete(index=PANES_INDEX)
    client.indices.create(index=PANES_INDEX, body={'mappings': PANES_MAPPING, 'settings': SETTINGS})
    for document in PANES_DOCUMENTS:
        client.index(index=PANES_INDEX, id=document['id'], body=document)
    client.indices.refresh(index=PANES_INDEX)
    yield client
    client.indices.delete(index=PANES_INDEX)
    client.close()


def panes_found(
    client: SearchClient, panes: dict[str, Any], table: SearchTable | None = None, **body: Any
) -> list[str]:
    return found((table or panes_table()).fetch_sync(request(*PANES_NAMES, searchPanes=panes, **body), client))


def option_lists(response: DTResponse) -> dict[str, list[dict[str, Any]]]:
    assert response.error is None, response.error
    assert response.searchPanes is not None, 'the answer carries no option lists'
    return {name: [entry.model_dump() for entry in entries] for name, entries in response.searchPanes.options.items()}


def listed_option(value: str, total: int = 1, label: str | None = None) -> dict[str, Any]:
    return {'label': value if label is None else label, 'value': value, 'total': total, 'count': total}


@pytest.mark.parametrize(
    ('panes', 'body', 'expected'),
    [
        ({'colour': ['red']}, {}, ['1']),  # SPEC-F47.1: the keyword field tells case apart
        ({'colour': ['RED']}, {}, ['4']),
        (
            {},
            {'column_search': {'colour': {'multi_values': ['red']}}},
            ['1', '4'],
        ),  # SPEC-F47.1: the multi-select folds
        ({'colour': ['red', 'blue']}, {}, ['1', '3']),  # SPEC-F47.2
        ({'colour': ['red'], 'active': ['true']}, {}, ['1']),
        ({'colour': ['red']}, {'search': {'value': 'pear'}}, []),
        ({'tint': ['blue']}, {'flags': {'colour': {'data': 'tint', 'name': 'colour'}}}, ['3']),  # SPEC-F47.3
        ({'price': ['7']}, {}, ['1']),  # SPEC-F47.4
        ({'price': ['7.0']}, {}, ['1']),
        ({'active': ['true']}, {}, ['1', '4']),
        ({'active': ['1']}, {}, ['1', '4']),
        ({'active': [True]}, {}, ['1', '4']),
        ({'made': ['2024-03-05']}, {}, ['1']),
        ({'at': ['2024-03-05']}, {}, ['1']),
        ({'note': ['']}, {}, ['1', '2']),  # SPEC-F47.5: missing, or `''`
        ({'note': [None]}, {}, ['1', '2']),
        ({'price': ['']}, {}, ['4']),
        ({'note': ['', 'x_y']}, {}, ['1', '2', '3']),
        ({'colour': {'0': 'blue'}, 'note': {}}, {'searchPanes_null': {'colour': {'0': False}}}, ['3']),  # SPEC-F47.7
    ],
)
def test_a_pane_selection_finds_its_rows_on_the_cluster(
    panes_client: SearchClient, panes: dict[str, Any], body: dict[str, Any], expected: list[str]
):
    """SPEC-F47.1 to SPEC-F47.5, SPEC-F47.7 on the cluster: the rows of the bodies the recording tests pin."""
    assert panes_found(panes_client, panes, **body) == expected


@pytest.mark.parametrize(('value', 'expected'), [(0, ['5']), (False, ['6'])])
def test_a_json_number_or_boolean_on_a_string_column_is_its_json_text_on_the_cluster(
    panes_client: SearchClient, value: Any, expected: list[str]
):
    """SPEC-F47.7: `0` and `false` are colours here, not the empty option."""
    assert panes_found(panes_client, {'colour': [value]}, panes_table('5', '6')) == expected


def test_option_lists_on_the_cluster(panes_client: SearchClient):
    """SPEC-R8.1, SPEC-R8.2 on the cluster: the aggregations' answer read as the recording tests assume."""
    lists = option_lists(panes_table().fetch_sync(request(*PANES_NAMES, **PANES_OPTIONS), panes_client))
    empty = {'label': '', 'value': None}
    assert lists == {
        'colour': [listed_option('RED'), listed_option('blue'), listed_option('red'), listed_option('reddish')],
        'price': [listed_option('7'), listed_option('8'), listed_option('17'), {**empty, 'total': 1, 'count': 1}],
        'active': [listed_option('false'), listed_option('true', 2), {**empty, 'total': 1, 'count': 1}],
        'note': [
            listed_option('5" pipe', label='5&quot; pipe'),
            listed_option('x_y'),
            {**empty, 'total': 2, 'count': 2},
        ],
    }


def test_a_listed_markup_value_is_escaped_and_selects_its_row_on_the_cluster(panes_client: SearchClient):
    """SPEC-R8.3 on the cluster: document 7 is the spec's fifth row."""
    marked = panes_table('7')
    lists = option_lists(marked.fetch_sync(request(*PANES_NAMES, **PANES_OPTIONS), panes_client))
    assert listed_option('<b>&\'"', label='&lt;b&gt;&amp;&#x27;&quot;') in lists['colour']
    assert panes_found(panes_client, {'colour': ['<b>&\'"']}, marked) == ['7']


@pytest.mark.parametrize('limited_by', ['base-filter', 'scope'])
@pytest.mark.parametrize('search', ['', 'apple'])
def test_option_lists_read_the_base_filter_and_the_scope_on_the_cluster(
    panes_client: SearchClient, limited_by: str, search: str
):
    """SPEC-R8.4 on the cluster."""
    above = {'range': {'price': {'gt': 7}}}
    table = panes_table(base_filter=above) if limited_by == 'base-filter' else panes_table()
    scope = above if limited_by == 'scope' else None
    params = request(*PANES_NAMES, search={'value': search}, **PANES_OPTIONS)
    lists = option_lists(table.fetch_sync(params, panes_client, scope=scope))
    assert lists['colour'] == [listed_option('blue'), listed_option('reddish')]


# -- ColumnControl's and SearchBuilder's option lists (PRD-R8) on the cluster ---

#: SPEC-R8.18's ColumnControl lists of `colour`, `active` and `note`; SearchBuilder's (SPEC-R8.21) have no empty entry
EXTENSION_LISTED = ('colour', 'active', 'note')
CC_LISTS: dict[str, list[dict[str, str]]] = {
    'colour': [{'label': value, 'value': value} for value in ('RED', 'blue', 'red', 'reddish')],
    'active': [{'label': 'false', 'value': 'false'}, {'label': 'true', 'value': 'true'}, {'label': '', 'value': ''}],
    'note': [
        {'label': '5&quot; pipe', 'value': '5" pipe'},
        {'label': 'x_y', 'value': 'x_y'},
        {'label': '', 'value': ''},
    ],
}


def extension_lists(lists: dict[str, Any] | None) -> dict[str, list[dict[str, Any]]]:
    assert lists is not None, 'the answer carries no such lists'
    return {key: [option.model_dump() for option in entries] for key, entries in lists.items()}


def test_column_control_and_searchbuilder_lists_on_the_cluster(panes_client: SearchClient):
    """SPEC-R8.18, SPEC-R8.21 on the cluster: the list search's answer read as the recording tests assume, without
    `searchPanes_options`; `''` and a missing `note` are the one empty entry."""
    table = panes_table(options=EXTENSION_LISTED, searchbuilder_options=True)
    response = table.fetch_sync(request(*PANES_NAMES), panes_client)
    assert response.error is None, response.error
    assert extension_lists(response.columnControl) == CC_LISTS
    builder = response.searchBuilder.options if response.searchBuilder is not None else None
    assert extension_lists(builder) == {
        key: entries[:-1] if key != 'colour' else entries for key, entries in CC_LISTS.items()
    }
    assert response.searchPanes is None


@pytest.mark.parametrize(
    ('body', 'code'),
    [({'searchPanes': {'nope': ['x']}}, 'invalid_filter'), (criterion('price', '=', 'abc'), 'invalid_number')],
    ids=['undeclared-pane', 'searchbuilder-number'],
)
def test_a_refused_answer_carries_column_controls_lists_under_the_scope_on_the_cluster(
    panes_client: SearchClient, body: dict[str, Any], code: str
):
    """SPEC-R8.20 on the cluster: the refusal's list search keeps the scope, `price` above 7: `blue` and `reddish`."""
    table = panes_table(options=('colour',))
    response = table.fetch_sync(request(*PANES_NAMES, **body), panes_client, scope={'range': {'price': {'gt': 7}}})
    assert response.errorCode == code
    assert extension_lists(response.columnControl) == {
        'colour': [{'label': 'blue', 'value': 'blue'}, {'label': 'reddish', 'value': 'reddish'}]
    }


# -- SearchPanes' cascade and view-total counts (PRD-R8) on the cluster ---

#: SearchPanes' `searchPanes_options` in its cascade mode, its view-total mode and both (decision 022)
PANES_MODES: dict[str, dict[str, Any]] = {
    'cascade': {'searchPanes_options': {'cascade': True, 'viewCount': True, 'viewTotal': False}},
    'view-total': {'searchPanes_options': {'cascade': False, 'viewCount': True, 'viewTotal': True}},
    'both': {'searchPanes_options': {'cascade': True, 'viewCount': True, 'viewTotal': True}},
}


def colour_and_active_counts(response: DTResponse) -> dict[str, dict[str | None, tuple[int, int]]]:
    """The (`total`, `count`) of each entry of `colour` and `active`, by value, None the empty entry."""
    lists = option_lists(response)
    return {
        name: {entry['value']: (entry['total'], entry['count']) for entry in lists[name]}
        for name in ('colour', 'active')
    }


@pytest.mark.parametrize('mode', sorted(PANES_MODES))
def test_an_option_counts_its_rows_under_the_request_on_the_cluster(panes_client: SearchClient, mode: str):
    """SPEC-R8.11 on the cluster: the counts search's answer read as the recording tests assume (SPEC-R8.16)."""
    params = request(*PANES_NAMES, searchPanes={'active': ['true']}, searchPanesLast='active', **PANES_MODES[mode])
    response = panes_table().fetch_sync(params, panes_client)
    assert colour_and_active_counts(response) == {
        'colour': {'RED': (1, 1), 'blue': (1, 0), 'red': (1, 1), 'reddish': (1, 0)},
        'active': {'false': (1, 1), 'true': (2, 2), None: (1, 1)},
    }
    assert found(response) == ['1', '4']


@pytest.mark.parametrize(
    ('body', 'expected'),
    [
        (
            {'search': {'value': 'apple'}},
            {
                'colour': {'RED': (1, 0), 'blue': (1, 0), 'red': (1, 1), 'reddish': (1, 0)},
                'active': {'false': (1, 0), 'true': (2, 1), None: (1, 0)},
            },
        ),
        (
            criterion('price', '>', '7'),
            {
                'colour': {'RED': (1, 0), 'blue': (1, 1), 'red': (1, 0), 'reddish': (1, 1)},
                'active': {'false': (1, 1), 'true': (2, 0), None: (1, 1)},
            },
        ),
    ],
    ids=['global-search', 'searchbuilder'],
)
def test_every_filter_of_the_request_counts_on_the_cluster(
    panes_client: SearchClient, body: dict[str, Any], expected: dict[str, Any]
):
    """SPEC-R8.12 on the cluster."""
    params = request(*PANES_NAMES, **body, **PANES_MODES['cascade'])
    assert colour_and_active_counts(panes_table().fetch_sync(params, panes_client)) == expected


#: SPEC-R8.13's lists by what `searchPanesLast` names
LAST_PANE_COUNTS: dict[str, dict[str, dict[str | None, tuple[int, int]]]] = {
    'colour': {
        'colour': {'RED': (1, 1), 'blue': (1, 0), 'red': (1, 1), 'reddish': (1, 0)},
        'active': {'false': (1, 0), 'true': (2, 1), None: (1, 0)},
    },
    'active': {
        'colour': {'RED': (1, 0), 'blue': (1, 0), 'red': (1, 1), 'reddish': (1, 0)},
        'active': {'false': (1, 1), 'true': (2, 1), None: (1, 0)},
    },
    'none': {
        'colour': {'RED': (1, 0), 'blue': (1, 0), 'red': (1, 1), 'reddish': (1, 0)},
        'active': {'false': (1, 0), 'true': (2, 1), None: (1, 0)},
    },
}


@pytest.mark.parametrize(
    ('last', 'expected'),
    [
        ({'searchPanesLast': 'colour'}, 'colour'),
        ({'searchPanesLast': 'active'}, 'active'),
        ({}, 'none'),
        ({'searchPanesLast': 'nope'}, 'none'),
        ({'searchPanesLast': 'Colour'}, 'none'),
    ],
    ids=['colour', 'active', 'absent', 'no-such-pane', 'other-case'],
)
def test_only_the_pane_searchpanes_last_names_leaves_out_its_own_selection_on_the_cluster(
    panes_client: SearchClient, last: dict[str, Any], expected: str
):
    """SPEC-R8.13, SPEC-F47.9 on the cluster: the counts search (SPEC-R8.16) and the page agree with SQL's."""
    panes = {'colour': ['red', 'reddish'], 'active': ['true']}
    params = request(*PANES_NAMES, searchPanes=panes, **last, **PANES_MODES['cascade'])
    response = panes_table().fetch_sync(params, panes_client)
    assert colour_and_active_counts(response) == LAST_PANE_COUNTS[expected]
    assert found(response) == ['1']


# -- a ranked list of keys (PRD-F48, PRD-O9, PRD-C17) on the cluster ---

RANKED_INDEX = 'dtb-test-docs-ranked'  # owned by this module too: deleted and recreated on every run
#: The index's own `max_result_window`, which each ranked table declares: a search past it fails on the cluster
RANKED_WINDOW = 8
RANKED_MAPPING = {
    'properties': {
        'id': {'type': 'keyword'},
        'k': {'type': 'keyword'},
        'kn': {'type': 'keyword', 'normalizer': 'low'},
        'kt': KEYWORD_TEXT,
        'shared': {'type': 'keyword'},
        **{f'n_{kind}': {'type': kind} for kind in ('byte', 'short', 'integer', 'long', 'unsigned_long')},
    }
}
RANKED_SETTINGS = {
    'number_of_replicas': 0,
    'max_result_window': RANKED_WINDOW,
    'analysis': {'normalizer': {'low': {'type': 'custom', 'filter': ['lowercase']}}},
}
#: The documents of the ranked index by `id`, each with the one key field it holds as its source holds it. Each source
#: that differs from what its field indexes ranks at its key's place: a number in a keyword field (`k3`), a one-element
#: array (`k4`), a NUL in text (`k5`), a spelling a lowercase normalizer folds (`n1`, `n3`), and text and a whole double
#: in a long field (`l3`, `l4`). `shared` holds one key in more documents than the window, `d0` to `d9`
RANKED_DOCUMENTS: dict[str, dict[str, Any]] = {
    document: {'id': document, field: value}
    for field, values in {
        'k': {'k1': 'b', 'k2': 'a', 'k3': 123, 'k4': ['c4'], 'k5': 'a\x00b', 'k6': 'z'},
        'kn': {'n1': 'MiXeD', 'n2': 'other', 'n3': 'Alpha'},
        'kt': {'t1': 'Apple pie', 't2': 'Banana'},
        'shared': {f'd{number}': 'same' for number in range(10)},
        'n_byte': {'b1': -128, 'b2': 127, 'b3': 7},
        'n_short': {'s1': -32768, 's2': 32767},
        'n_integer': {'i1': -(2**31), 'i2': 2**31 - 1},
        'n_long': {'l1': -(2**63), 'l2': 2**63 - 1, 'l3': '5', 'l4': 6.0},
        'n_unsigned_long': {'u1': 0, 'u2': 2**64 - 1, 'u3': 2**63},
    }.items()
    for document, value in values.items()
}
#: A walk over the key's mappings: (the key column, the keys, the `id`s answered); a text+keyword column is matched on
#: its keyword sub-field, so `apple` finds no `Apple pie`, and `Banana` finds what its analysed field holds as `banana`
RANKED_WALK = [
    pytest.param(
        IndexColumn('k', text='keyword'),
        ['c4', 'a\x00b', 'b', '123', 'nothing', 'a', 'b'],
        ['k4', 'k5', 'k1', 'k3', 'k2'],
        id='keyword',
    ),
    pytest.param(IndexColumn('k', text='keyword'), [], [], id='an-empty-list'),
    pytest.param(
        IndexColumn('kn', text='keyword'),
        ['other', 'MIXED', 'alpha', 'mixed'],
        ['n2', 'n1', 'n3'],
        id='keyword-with-a-lowercase-normalizer',
    ),
    pytest.param(IndexColumn('kt'), ['apple', 'Banana', 'Apple pie'], ['t2', 't1'], id='text+keyword'),
    pytest.param(IndexColumn('n_byte', type='number', number='byte'), [127, 7, -128], ['b2', 'b3', 'b1'], id='byte'),
    pytest.param(IndexColumn('n_short', type='number', number='short'), [32767, -32768], ['s2', 's1'], id='short'),
    pytest.param(
        IndexColumn('n_integer', type='number', number='integer'), [2**31 - 1, -(2**31)], ['i2', 'i1'], id='integer'
    ),
    pytest.param(
        IndexColumn('n_long', type='number', number='long'),
        [6, 2**63 - 1, 5, -(2**63)],
        ['l4', 'l2', 'l3', 'l1'],
        id='long',
    ),
    pytest.param(
        IndexColumn('n_unsigned_long', type='number', number='unsigned_long'),
        [2**64 - 1, 0, 2**63],
        ['u2', 'u1', 'u3'],
        id='unsigned_long',
    ),
]


def ranked_table(column: Column) -> SearchTable:
    """The table of the ranked index keyed by ``column``, beside its `id`, with the index's window."""
    return SearchTable(
        RANKED_INDEX,
        [IndexColumn('id', text='keyword'), column],
        unique_key=column.name,
        max_result_window=RANKED_WINDOW,
    )


@pytest.fixture(scope='module')
def ranked_client() -> Iterator[SearchClient]:
    client = search_client()
    if client.indices.exists(index=RANKED_INDEX):  # left by an interrupted run
        client.indices.delete(index=RANKED_INDEX)
    client.indices.create(index=RANKED_INDEX, body={'mappings': RANKED_MAPPING, 'settings': RANKED_SETTINGS})
    for document, source in RANKED_DOCUMENTS.items():
        client.index(index=RANKED_INDEX, id=document, body=source)
    client.indices.refresh(index=RANKED_INDEX)
    yield client
    client.indices.delete(index=RANKED_INDEX)
    client.close()


@pytest.mark.parametrize(('column', 'keys', 'expected'), RANKED_WALK)
async def test_each_key_mapping_ranks_every_document_at_its_keys_place_on_the_cluster(
    ranked_client: SearchClient, async_client: AsyncSearchClient, column: Column, keys: list[Any], expected: list[str]
):
    """PRD-F48, PRD-O9 on the cluster, through `fetch_sync` and `fetch`: with no order each document a key matches
    ranks at that key's place, whatever its source holds, `recordsFiltered` counts them and `recordsTotal` every
    document of the index; a key listed twice ranks at its first place, one matching nothing is ignored, and an empty
    list matches no document. Catches a term the cluster reads otherwise than the recording tests assume (on the
    analysed field of a text+keyword column; a number sent as text or a double; the edges of a kind refused), a
    `matched_queries` the cluster names otherwise, a ranking by the row's source (the array, the text `'5'`, the
    double, `MiXeD` ranked last), and an empty list that matches every document (a `bool` without clauses)."""
    searched = ranked_table(column)
    params = request('id', column.name)
    for response in (
        searched.fetch_sync(params, ranked_client, **ranking(keys)),
        await searched.fetch(params, async_client, **ranking(keys)),
    ):
        assert ids(response) == expected
        assert (response.recordsTotal, response.recordsFiltered) == (len(RANKED_DOCUMENTS), len(expected))


@pytest.mark.parametrize(
    ('start', 'length', 'expected'),
    [(9, 5, []), (2, 10, ['k3', 'k4']), (1, -1, ['k2', 'k3', 'k4'])],
    ids=['past-the-window', 'ending-past-the-window', 'all-rows'],
)
def test_a_ranked_page_on_an_index_of_a_small_result_window_is_cut_from_one_search_on_the_cluster(
    ranked_client: SearchClient, start: int, length: int, expected: list[str]
):
    """PRD-F48, PRD-C12 on an index whose `max_result_window` is 8, which the table declares: a page from `start` 9,
    one that ends past the window, and all rows are answered from the one search the window holds, of the four rows
    the keys `b`, `a`, `123` and `c4` rank. Catches a ranked search sent with the page's `from` and `size`, which the
    cluster refuses past its window, and a ranked page refused as one beyond the window."""
    params = request('id', 'k', start=start, length=length)
    response = ranked_table(IndexColumn('k', text='keyword')).fetch_sync(
        params, ranked_client, **ranking(['b', 'a', '123', 'c4'])
    )
    assert ids(response) == expected
    assert response.recordsFiltered == 4


@pytest.mark.parametrize(
    ('start', 'length', 'expected'),
    [(6, 3, ['d6', 'd7', 'd8']), (8, 5, ['d8', 'd9']), (3, -1, [f'd{number}' for number in range(3, 10)])],
    ids=['ending-past-the-window', 'the-last-page', 'all-rows-past-the-window'],
)
def test_with_an_applied_order_a_ranked_list_over_the_window_is_paged_to_its_end_on_the_cluster(
    ranked_client: SearchClient, start: int, length: int, expected: list[str]
):
    """PRD-O9, PRD-C10, PRD-C12 (#730): one key matches ten documents of an index whose `max_result_window` is 8, and
    sorted by `id` the pages that reach past the eighth are answered in full. Catches what the recording client only
    assumes: that the cluster counts the list's query exactly and serves its named clauses under the reversed sort,
    within the window it enforces."""
    params = request('id', 'shared', start=start, length=length, order=[{'column': 0, 'dir': 'asc'}])
    response = ranked_table(IndexColumn('shared', text='keyword')).fetch_sync(
        params, ranked_client, **ranking(['same'])
    )
    assert ids(response) == expected
    assert (response.recordsTotal, response.recordsFiltered) == (len(RANKED_DOCUMENTS), 10)


def test_a_ranked_list_of_256_keys_beside_a_request_of_704_conditions_is_answered_on_the_cluster(
    client: SearchClient,
):
    """PRD-C17, PRD-F48 on the cluster: one word of the global search over 704 text+keyword columns on one field, as
    `test_a_request_of_the_budget_is_answered` builds 960, beside 256 keys of the first column, is answered, in the
    list's order. Catches a budget whose keys take more than one condition each on the cluster (a `bool` past the
    clauses the server allows), on each server CI runs."""
    columns = [IndexColumn(f't{number}', field='title') for number in range(BUDGET - 256)]
    keys = ['apple crumble', *(f'none{number}' for number in range(254)), 'Apple pie']
    searched = SearchTable(INDEX, columns, unique_key='t0')
    params = request(*(column.name for column in columns), search={'value': 'apple'})
    response = searched.fetch_sync(params, client, **ranking(keys))
    assert response.error is None, response.error
    assert [row['t0'] for row in response.data] == ['apple crumble', 'Apple pie']


# -- a table linked to a graph view (docs/usage.md, PRD-F31, #734) on the cluster ---

GRAPH_INDEX = 'dtb-test-docs-graph'  # owned by this module too: deleted and recreated on every run
GRAPH_KEYS = [f'n{number:04}' for number in range(1, 5_001)]
graph_table = SearchTable(
    GRAPH_INDEX,
    [IndexColumn('id', text='keyword'), IndexColumn('label', text='keyword')],
    unique_key='id',
)


@pytest.fixture(scope='module')
def graph_client() -> Iterator[SearchClient]:
    """The graph's index of 5,000 documents, an odd one labelled `open` and an even one `closed`."""
    client = search_client()
    if client.indices.exists(index=GRAPH_INDEX):  # left by an interrupted run
        client.indices.delete(index=GRAPH_INDEX)
    mapping = {'properties': {'id': {'type': 'keyword'}, 'label': {'type': 'keyword'}}}
    client.indices.create(index=GRAPH_INDEX, body={'mappings': mapping, 'settings': {'number_of_replicas': 0}})
    actions: list[dict[str, Any]] = []
    for number, key in enumerate(GRAPH_KEYS, 1):
        actions += [{'index': {'_index': GRAPH_INDEX}}, {'id': key, 'label': 'open' if number % 2 else 'closed'}]
    if isinstance(client, Elasticsearch):  # it has no `params`, and takes the actions as `operations`
        answer = client.bulk(operations=actions, refresh=True)
    else:
        answer = client.bulk(body=actions, params={'refresh': 'true'})
    assert not answer['errors'], answer
    yield client
    client.indices.delete(index=GRAPH_INDEX)
    client.close()


@pytest.mark.parametrize('count', [257, 4_000])
async def test_a_scope_of_one_terms_query_keeps_the_documents_of_257_and_of_4000_keys(
    graph_client: SearchClient, async_client: AsyncSearchClient, count: int
):
    """PRD-F31 on the cluster: a scope of one `terms` query, the form docs/usage.md gives above 256 keys, makes the
    selected documents the table: `recordsTotal` is their number, a search shrinks only `recordsFiltered`, and the rows
    come in the key's order though the keys are listed in the reverse one. Catches a cluster that refuses that many
    keys in the search or in the count, and a scope left out of either."""
    keys = GRAPH_KEYS[-count:]
    scope = {'terms': {'id': keys[::-1]}}
    everything, searched = request('id', 'label'), request('id', 'label', search={'value': 'open'})
    opened = [key for key in keys if int(key[1:]) % 2]
    for params, rows in ((everything, keys), (searched, opened)):
        for response in (
            graph_table.fetch_sync(params, graph_client, scope=scope),
            await graph_table.fetch(params, async_client, scope=scope),
        ):
            assert ids(response) == rows[:10]
            assert (response.recordsTotal, response.recordsFiltered) == (count, len(rows))


# -- search by meaning (PRD-D25, PRD-F49, PRD-O10, #577, #578) ---

VECTOR_INDEX = 'dtb-test-docs-vector'  # owned by this module too: deleted and recreated on every run
#: The field `embedding`, of 3 dimensions under cosine: on OpenSearch a `knn_vector` under Lucene's HNSW (decision
#: 029's measured engine), on Elasticsearch an indexed `dense_vector`. And `embedding_default`, of 3 dimensions with
#: nothing else set, which no document holds, read only by the check. And `title`, analysed text, which the full-text
#: query of PRD-F50 matches (`match`), read by no column. Each document's vector is also held under l2
#: (`embedding_l2`) and the inner product (`embedding_ip`), for the row fields' distances (#681)
VECTOR_MAPPING = {
    'properties': {
        'id': {'type': 'keyword'},
        'team': {'type': 'keyword'},
        'title': {'type': 'text'},
        'embedding': (
            {'type': 'dense_vector', 'dims': 3, 'index': True, 'similarity': 'cosine'}
            if ELASTIC
            else {
                'type': 'knn_vector',
                'dimension': 3,
                'method': {'name': 'hnsw', 'engine': 'lucene', 'space_type': 'cosinesimil'},
            }
        ),
        'embedding_l2': (
            {'type': 'dense_vector', 'dims': 3, 'index': True, 'similarity': 'l2_norm'}
            if ELASTIC
            else {
                'type': 'knn_vector',
                'dimension': 3,
                'method': {'name': 'hnsw', 'engine': 'lucene', 'space_type': 'l2'},
            }
        ),
        'embedding_ip': (
            {'type': 'dense_vector', 'dims': 3, 'index': True, 'similarity': 'max_inner_product'}
            if ELASTIC
            else {
                'type': 'knn_vector',
                'dimension': 3,
                'method': {'name': 'hnsw', 'engine': 'lucene', 'space_type': 'innerproduct'},
            }
        ),
        'embedding_default': (
            {'type': 'dense_vector', 'dims': 3} if ELASTIC else {'type': 'knn_vector', 'dimension': 3}
        ),
    }
}
#: The distance each engine documents as the default of a vector field mapped with no space or similarity:
#: Elasticsearch's `cosine`, OpenSearch's `l2`
DEFAULT_DISTANCE = 'cosine' if ELASTIC else 'l2'
#: The documents by `_id`, indexed in this order: `c` before `b`, which hold one vector, so that their scores tie and
#: only the key puts `b` first; `g` holds none. By cosine to `VECTOR_QUERY`: a, then b and c, then d, e, f and h (the
#: query's opposite, the farthest under cosine; its inner product with the query is negative). The word
#: `kiwi` is in three titles of one, two and three words, so that a `match` of it scores g, then e, then b, the shorter
#: field scoring higher (BM25's length norm, which the index's one shard computes alike for all three)
VECTOR_DOCUMENTS: dict[str, dict[str, Any]] = {
    'v1': {'id': 'c', 'team': 'blue', 'title': 'plum', 'embedding': [1, 1, 0]},
    'v2': {'id': 'b', 'team': 'blue', 'title': 'kiwi fig plum', 'embedding': [1, 1, 0]},
    'v3': {'id': 'a', 'team': 'red', 'title': 'fig', 'embedding': [1, 0, 0]},
    'v4': {'id': 'd', 'team': 'red', 'title': 'pear fig', 'embedding': [1, 2, 0]},
    'v5': {'id': 'e', 'team': 'red', 'title': 'kiwi fig', 'embedding': [0, 1, 0]},
    'v6': {'id': 'f', 'team': 'blue', 'embedding': [-1, 1, 0]},
    'v7': {'id': 'g', 'team': 'red', 'title': 'kiwi'},
    'v8': {'id': 'h', 'team': 'red', 'embedding': [-1, 0, 0]},
}
VECTOR_QUERY = [1.0, 0.0, 0.0]


def indexed(source: dict[str, Any]) -> dict[str, Any]:
    """A vector document as it is indexed: its `embedding` also under `embedding_l2` and `embedding_ip`."""
    vector = source.get('embedding')
    return source if vector is None else {**source, 'embedding_l2': vector, 'embedding_ip': vector}


def vector_table(**declared: Any) -> SearchTable:
    """The vector index's table, declaring `embedding` with `top_k` 4 unless ``declared`` says otherwise."""
    return SearchTable(
        VECTOR_INDEX,
        [IndexColumn('id', text='keyword'), IndexColumn('team', text='keyword')],
        unique_key='id',
        vector_search=VectorSearch('embedding', 3, **{'top_k': 4, **declared}),
    )


@pytest.fixture(scope='module')
def vector_client() -> Iterator[SearchClient]:
    """The vector index: OpenSearch's needs `index.knn`, a setting Elasticsearch does not have."""
    client = search_client()
    if client.indices.exists(index=VECTOR_INDEX):  # left by an interrupted run
        client.indices.delete(index=VECTOR_INDEX)
    settings: dict[str, Any] = {'number_of_replicas': 0} | ({} if ELASTIC else {'knn': True})
    client.indices.create(index=VECTOR_INDEX, body={'mappings': VECTOR_MAPPING, 'settings': settings})
    for document, source in VECTOR_DOCUMENTS.items():
        client.index(index=VECTOR_INDEX, id=document, body=indexed(source))
    client.indices.refresh(index=VECTOR_INDEX)
    yield client
    client.indices.delete(index=VECTOR_INDEX)
    client.close()


async def vector_answers(
    searched: SearchTable, params: DTParams, client: SearchClient, async_client: AsyncSearchClient
) -> list[DTResponse]:
    """The answers of `fetch_sync` and `fetch` to ``params`` with `VECTOR_QUERY`."""
    return [
        searched.fetch_sync(params, client, **nearest(VECTOR_QUERY)),
        await searched.fetch(params, async_client, **nearest(VECTOR_QUERY)),
    ]


async def test_a_query_vector_answers_the_nearest_documents_first_and_a_tie_by_the_key_on_the_cluster(
    vector_client: SearchClient, async_client: AsyncSearchClient
):
    """PRD-F49, PRD-O10 on the cluster, through `fetch_sync` and `fetch`: with no applied order the 4 nearest
    documents come nearest first, `b` and `c`, whose scores tie, in the key's order though `c` was indexed first;
    `recordsFiltered` is the 4 kept and `recordsTotal` every document, the one without a vector included; on
    Elasticsearch through its own top-level knn search (#578). Catches a sort the cluster refuses beside a knn query,
    ties left in the index's order (`c` first), the rows found again otherwise than by `_id`, a knn search the
    cluster refuses (OpenSearch's form on Elasticsearch, a `num_candidates` below `k`), and counts the cluster reports
    otherwise than the recording tests assume (the knn total: k times the shards on OpenSearch, k on
    Elasticsearch)."""
    for response in await vector_answers(vector_table(), request('id', 'team', order=[]), vector_client, async_client):
        assert ids(response) == ['a', 'b', 'c', 'd']
        assert (response.recordsTotal, response.recordsFiltered) == (len(VECTOR_DOCUMENTS), 4)


async def test_a_filter_applies_inside_the_draw_on_the_cluster(
    vector_client: SearchClient, async_client: AsyncSearchClient
):
    """PRD-F49 on the cluster: a column search for team `blue` applies inside the knn query, so the draw of 4 finds
    the 3 blue documents with a vector, `f` the farthest of all included. Catches a filter the cluster applies after
    the nearest documents are picked (b and c only, of the 4 nearest of the whole index), a knn `filter` the cluster
    refuses (on Lucene, or in Elasticsearch's top-level knn), and on Elasticsearch a filter sent as a `query` beside
    the knn search, whose matches the cluster joins to the 4 nearest of the whole index (red `a` and `d` among
    them)."""
    params = request('id', 'team', order=[], column_search={'team': {'value': 'blue'}})
    for response in await vector_answers(vector_table(), params, vector_client, async_client):
        assert ids(response) == ['b', 'c', 'f']
        assert (response.recordsTotal, response.recordsFiltered) == (len(VECTOR_DOCUMENTS), 3)


async def test_an_applied_order_sorts_the_nearest_documents_and_pages_them_on_the_cluster(
    vector_client: SearchClient, async_client: AsyncSearchClient
):
    """PRD-O10 on the cluster: with the order `id` descending the 4 nearest documents only filter: they come d, c, b,
    a, and the page from `start` 1 of 2 is c and b. Catches the nearest-first order kept under the user's order, and
    an `ids` query the cluster sorts or pages otherwise than the recording tests assume."""
    params = request('id', 'team', order=[{'column': 0, 'dir': 'desc'}], start=1, length=2)
    for response in await vector_answers(vector_table(), params, vector_client, async_client):
        assert ids(response) == ['c', 'b']
        assert response.recordsFiltered == 4


async def test_the_vector_check_reads_the_live_mapping(vector_client: SearchClient, async_client: AsyncSearchClient):
    """PRD-D25 on the cluster, through `check_vector_search_sync` and `check_vector_search`: the index's vector field
    under cosine (`cosinesimil` on OpenSearch, `cosine` on Elasticsearch) fits the default declaration (True), and a
    declaration of `distance='l2'` raises `SchemaError` naming `distance='cosine'`, the one that fits. Catches a
    `get_field_mapping` answer the cluster shapes otherwise than the recording tests assume (the space inside the
    method, the field under its leaf name, Elasticsearch's `similarity` with its defaults), and a call the client
    refuses (on Elasticsearch, `include_defaults` in a form the client does not take; on OpenSearch, defaults asked
    for at all, which 3.10.0 answers with `undefined` spaces)."""
    assert vector_table().check_vector_search_sync(vector_client) is True
    assert await vector_table().check_vector_search(async_client) is True
    with pytest.raises(SchemaError, match="distance='cosine'"):
        vector_table(distance='l2').check_vector_search_sync(vector_client)


def test_a_vector_field_mapped_with_the_engines_defaults_is_checked_on_elasticsearch_and_warned_on_opensearch(
    vector_client: SearchClient, caplog: pytest.LogCaptureFixture
):
    """PRD-D25, a fact this test keeps on each server: a vector field mapped with its length alone (OpenSearch's
    `knn_vector` with no method and no `space_type`, Elasticsearch's `dense_vector` with no similarity). Elasticsearch
    reports its default similarity (`cosine`) with the mapping's defaults, so the check of `distance='cosine'` returns
    True and logs nothing. OpenSearch reports no space, with its defaults or without (`undefined`, MEASURED on 3.10.0
    by this PR's first run), so the check of `distance='l2'`, its documented default, returns False with one WARNING
    that `distance` is not checked. Catches a server that starts or stops reporting its default."""
    caplog.set_level(logging.INFO)
    searched = SearchTable(
        VECTOR_INDEX,
        [IndexColumn('id', text='keyword'), IndexColumn('team', text='keyword')],
        unique_key='id',
        vector_search=VectorSearch('embedding_default', 3, distance=DEFAULT_DISTANCE, top_k=4),
    )
    assert searched.check_vector_search_sync(vector_client) is ELASTIC, caplog.text
    told = [record for record in caplog.records if record.name.startswith('datatables_backend')]
    if ELASTIC:
        assert told == [], caplog.text
    else:
        assert [('distance' in record.getMessage(), record.levelname) for record in told] == [(True, 'WARNING')]


async def test_a_query_text_is_fused_with_the_nearest_documents_by_reciprocal_rank_on_the_cluster(
    vector_client: SearchClient, async_client: AsyncSearchClient
):
    """PRD-F50, PRD-O11 on the cluster, through `fetch_sync` and `fetch`: the text `kiwi`, matched in `title` by the
    app's `match` query, beside `VECTOR_QUERY`, with `top_k` 4. The text half is g, e, b (the shorter title first, see
    `VECTOR_DOCUMENTS`), the nearest documents a, b, c, d. Sums of 1/(60 + place): b = 1/62 + 1/63; a = 1/61 = g, a
    first by its nearest place; e = 1/62; c = 1/63; d = 1/64. So the rows are b, a, g, e, and `recordsFiltered` the 4
    kept; g holds no vector and enters by its text. Catches a text half the cluster refuses (the app's query in
    `bool.must` beside a `filter`, a sort of `_score` then the key with no `_source`), one whose matches are not ordered
    by the cluster's score (by the key alone: b, a, e, c), the text half dropped (a, b, c, d), and on Elasticsearch a
    text half of a form it refuses beside the top-level knn search."""
    searched = SearchTable(
        VECTOR_INDEX,
        [IndexColumn('id', text='keyword'), IndexColumn('team', text='keyword')],
        unique_key='id',
        vector_search=VectorSearch('embedding', 3, top_k=4),
        full_text_search=FullTextSearch(lambda text: {'match': {'title': text}}),
    )
    params = request('id', 'team', order=[])
    responses = [
        searched.fetch_sync(params, vector_client, **nearest(VECTOR_QUERY), query_text='kiwi'),
        await searched.fetch(params, async_client, **nearest(VECTOR_QUERY), query_text='kiwi'),
    ]
    for response in responses:
        assert ids(response) == ['b', 'a', 'g', 'e']
        assert (response.recordsTotal, response.recordsFiltered) == (len(VECTOR_DOCUMENTS), 4)


# -- documents the index's graph hides from a search of few neighbours (PRD-F49, #704) ---

FAR_INDEX = 'dtb-test-docs-vector-far'  # owned by this module too: deleted and recreated on every run
FAR_DIMENSIONS = 8
FAR_TOP_K = 10
#: The far index's query vector, the first axis, and one that points at the 20 documents indexed last
FAR_QUERY = [1.0, *[0.0] * (FAR_DIMENSIONS - 1)]
HIDDEN_QUERY = [0.3, 0.95, *[0.0] * (FAR_DIMENSIONS - 2)]


def far_documents() -> list[tuple[bool, list[float]]]:
    """Whether each document passes the filter (`far`), and its vector of length 1, in the order they are indexed.

    50 documents lie beside `FAR_QUERY` and don't pass. All others pass: 3,000 at a right angle to it (a cosine of about
    0), then 300 behind it (about -0.5), then the 20 nearest of those that pass (about 0.3), indexed last. Those 20 lie
    nearer the 300 than anything else, so the index's graph reaches them through the 300 alone; a search that starts
    beside the query meets the 3,000 first and, asked for few neighbours, stops before it takes a step through the 300,
    which are farther than what it holds."""
    rng = random.Random(704)  # noqa: S311 - seeded synthetic vectors, no secret

    def around(*centre: float) -> list[float]:
        spread = [number + 0.02 * rng.gauss(0, 1) for number in (*centre, *[0.0] * (FAR_DIMENSIONS - len(centre)))]
        length = math.hypot(*spread)
        return [number / length for number in spread]

    def aside() -> list[float]:
        direction = [rng.gauss(0, 1) for _ in range(FAR_DIMENSIONS - 2)]
        length = math.hypot(*direction)
        return around(0.0, 0.0, *(number / length for number in direction))

    first = [(False, around(1.0)) for _ in range(50)] + [(True, aside()) for _ in range(3_000)]
    rng.shuffle(first)
    behind = [(True, around(-0.5, 0.87)) for _ in range(300)]
    return [*first, *behind, *((True, around(0.3, 0.95)) for _ in range(20))]


@contextmanager
def one_segment(
    index: str, vector: dict[str, Any], documents: list[tuple[bool, list[float]]]
) -> Iterator[SearchClient]:
    """``index``, mapping `embedding` as ``vector`` and holding ``documents`` (`far` and the vector, the key their
    place) in one segment: one bulk request with the index's own refreshes off, as the graph of a segment depends on
    the documents beside each other in it. It is dropped at the end."""
    client = search_client()
    if client.indices.exists(index=index):  # left by an interrupted run
        client.indices.delete(index=index)
    settings: dict[str, Any] = {'number_of_replicas': 0, 'number_of_shards': 1, 'refresh_interval': '-1'}
    mapping = {'properties': {'id': {'type': 'keyword'}, 'far': {'type': 'boolean'}, 'embedding': vector}}
    client.indices.create(
        index=index, body={'mappings': mapping, 'settings': settings | ({} if ELASTIC else {'knn': True})}
    )
    actions: list[dict[str, Any]] = []
    for number, (far, embedding) in enumerate(documents):
        actions += [{'index': {'_index': index}}, {'id': f'{number:04}', 'far': far, 'embedding': embedding}]
    if isinstance(client, Elasticsearch):  # it has no `params`, and takes the actions as `operations`
        answer = client.bulk(operations=actions, refresh=True)
    else:
        answer = client.bulk(body=actions, params={'refresh': 'true'})
    if answer['errors']:
        pytest.fail(f'the documents were not indexed: {answer}')  # `Failed`, which no xfail names
    try:
        yield client
    finally:  # a failed assertion inside a `with` is raised at the `yield`
        client.indices.delete(index=index)
        client.close()


def dense_vector(kind: str, similarity: str = 'cosine', element_type: str = 'float') -> dict[str, Any]:
    """Elasticsearch's mapping of a vector of `FAR_DIMENSIONS` numbers of ``element_type`` under ``similarity`` with the
    index options ``kind``."""
    options = {'index': True, 'similarity': similarity, 'index_options': {'type': kind}}
    return {'type': 'dense_vector', 'dims': FAR_DIMENSIONS, 'element_type': element_type, **options}


@pytest.fixture
def far_client() -> Iterator[SearchClient]:
    """`FAR_INDEX`, holding `far_documents` under Lucene's HNSW on both engines, unquantized on Elasticsearch, whose
    default rounds the vectors."""
    lucene = {'name': 'hnsw', 'engine': 'lucene', 'space_type': 'cosinesimil'}
    vector = dense_vector('hnsw') if ELASTIC else {'type': 'knn_vector', 'dimension': FAR_DIMENSIONS, 'method': lucene}
    with one_segment(FAR_INDEX, vector, far_documents()) as client:
        yield client


def nearest_far(documents: list[tuple[str, list[float]]], query: list[float]) -> set[str]:
    """The keys of the `FAR_TOP_K` of ``documents`` nearest to ``query``, computed over all of them in Python."""
    ranked = sorted(documents, key=lambda each: (reckoned('cosine', each[1], query), each[0]))
    return {key for key, _ in ranked[:FAR_TOP_K]}


def far_table(
    index: str = FAR_INDEX,
    *,
    candidates: int | None = None,
    max_exact_rows: int | None = None,
    distance_column: str | None = None,
    **options: Any,
) -> SearchTable:
    """The table of ``index``, the far index or the quantized one, with `top_k` `FAR_TOP_K`, ``candidates``,
    ``max_exact_rows`` and ``distance_column``."""
    return SearchTable(
        index,
        [IndexColumn('id', text='keyword')],
        unique_key='id',
        vector_search=VectorSearch(
            'embedding',
            FAR_DIMENSIONS,
            top_k=FAR_TOP_K,
            candidates=candidates,
            max_exact_rows=max_exact_rows,
            distance_column=distance_column,
        ),
        **options,
    )


def full_page(response: DTResponse, total: int) -> list[str]:
    """The keys of a page of `FAR_TOP_K` rows out of ``total`` documents; a page of another size is a `Failed`, which no
    xfail names."""
    if response.error is not None:
        pytest.fail(response.error)  # before `ids`, whose assertion an xfail would take
    rows = ids(response)
    counted = (len(rows), response.recordsFiltered, response.recordsTotal)
    if counted != (FAR_TOP_K, FAR_TOP_K, total):
        pytest.fail(f'the rows, recordsFiltered and recordsTotal are {counted}')
    return rows


@pytest.mark.parametrize(
    'candidates',
    [pytest.param(None, id='as-the-library-asks'), pytest.param(10_000, id='candidates-at-10,000')],
)
async def test_a_filter_whose_documents_lie_far_from_the_query_still_answers_the_nearest_of_them_on_the_cluster(
    far_client: SearchClient, async_client: AsyncSearchClient, candidates: int | None
):
    """PRD-F49, #704 on the cluster, through `fetch_sync` and `fetch`: under a base filter that leaves out the documents
    beside the query, at least 9 of the 10 rows are the 10 nearest documents that pass it, computed over all of
    `far_documents` in Python, and `recordsFiltered` is 10 though 3,320 pass, as the library asks and with `candidates`
    10,000. On Elasticsearch the library's own answer is exact (#727): all 10. Catches a filtered draw that asks
    OpenSearch for `top_k` neighbours, one left to Elasticsearch's graph, or `candidates` that does not reach it: the
    page is full and none of its rows is among the nearest (0 of 10
    MEASURED on 3.10.0 and 2.19.7, and on Elasticsearch 8.19.26 at 100 and at 2,000), which no other answer tells; and a
    `k` the cluster refuses."""
    passing = [(f'{number:04}', vector) for number, (far, vector) in enumerate(far_documents()) if far]
    expected = nearest_far(passing, FAR_QUERY)
    least = FAR_TOP_K if ELASTIC and candidates is None else 9
    searched = far_table(candidates=candidates, base_filter={'term': {'far': True}})
    params = request('id', order=[])
    for response in (
        searched.fetch_sync(params, far_client, **nearest(FAR_QUERY)),
        await searched.fetch(params, async_client, **nearest(FAR_QUERY)),
    ):
        rows = full_page(response, len(passing))
        assert len(expected & set(rows)) >= least, f'{len(expected & set(rows))} of the 10 nearest: {rows}'


async def test_without_a_filter_the_nearest_documents_are_found_where_few_neighbours_miss_them_on_the_cluster(
    far_client: SearchClient, async_client: AsyncSearchClient
):
    """PRD-F49, #704 on the cluster, through `fetch_sync` and `fetch`: under no filter, for a query that points at the 20
    documents indexed last, at least 9 of the 10 rows are the 10 nearest, computed over all of `far_documents` in
    Python, and `recordsFiltered` is 10. Catches a draw that asks for `top_k` neighbours: on 2.19.7 the page is full and
    holds none of the nearest (MEASURED: 0 of 10 at a `k` of 10 to 50, all 10 from 100 on). OpenSearch
    3.10.0 at `top_k` neighbours and Elasticsearch 9.5.7 and 8.19.26 find all 10 at 100 candidates too, so there the
    test catches only a request the server refuses."""
    documents = [(f'{number:04}', vector) for number, (_, vector) in enumerate(far_documents())]
    expected = nearest_far(documents, HIDDEN_QUERY)
    params = request('id', order=[])
    for response in (
        far_table().fetch_sync(params, far_client, **nearest(HIDDEN_QUERY)),
        await far_table().fetch(params, async_client, **nearest(HIDDEN_QUERY)),
    ):
        rows = full_page(response, len(documents))
        assert len(expected & set(rows)) >= 9, f'{len(expected & set(rows))} of the 10 nearest: {rows}'


@pytest.mark.parametrize('candidates', [None, 10, 10_000])
@pytest.mark.parametrize('options', [{}, {'base_filter': {'term': {'far': True}}}], ids=['unfiltered', 'filtered'])
def test_the_pages_of_a_draw_end_at_top_k_though_more_documents_match_on_the_cluster(
    far_client: SearchClient, options: dict[str, Any], candidates: int | None
):
    """PRD-F49, #704 on the cluster: 3,370 documents match without a filter and 3,320 with one, the draw asks for more
    neighbours than `top_k` (500 or 10,000 on OpenSearch, 2,000 on Elasticsearch, or `candidates`, down to `top_k` itself), and the pages of 4 are those
    of the 10 rows kept: the page from 8 holds the ninth and the tenth, the page after it is empty, and `recordsFiltered` is 10 on each. Catches the hits the cluster reports read as the
    count (Elasticsearch's `hits.total` is `k`), which offers pages the search cannot fill, and a page cut from more
    than `top_k` hits."""
    searched = far_table(candidates=candidates, **options)
    whole = ids(searched.fetch_sync(request('id', order=[]), far_client, **nearest(FAR_QUERY)))
    for start, expected in ((0, whole[:4]), (8, whole[8:]), (12, [])):
        params = request('id', order=[], start=start, length=4)
        response = searched.fetch_sync(params, far_client, **nearest(FAR_QUERY))
        assert (ids(response), response.recordsFiltered) == (expected, FAR_TOP_K)
    assert len(whole) == FAR_TOP_K


QUANTIZED_INDEX = 'dtb-test-docs-vector-quantized'  # owned by this module too: deleted and recreated on every run


def quantized_documents() -> tuple[list[float], list[tuple[bool, list[float]]]]:
    """A query vector and the documents: 400 so close to it that Elasticsearch's one-byte numbers cannot order them,
    and 1,500 anywhere, over which the bytes are spread. None is `far`."""
    rng = random.Random(8)  # noqa: S311 - seeded synthetic vectors, no secret

    def of_length_1(vector: list[float]) -> list[float]:
        length = math.hypot(*vector)
        return [number / length for number in vector]

    query = of_length_1([rng.gauss(0, 1) for _ in range(FAR_DIMENSIONS)])
    beside = [of_length_1([number + 0.005 * rng.gauss(0, 1) for number in query]) for _ in range(400)]
    anywhere = [of_length_1([rng.gauss(0, 1) for _ in range(FAR_DIMENSIONS)]) for _ in range(1_500)]
    vectors = [*beside, *anywhere]
    rng.shuffle(vectors)
    return query, [(False, vector) for vector in vectors]


@pytest.mark.skipif(not ELASTIC, reason='#721: `int8_hnsw` is a mapping of Elasticsearch')
async def test_a_quantized_mapping_still_answers_the_nearest_documents_on_elasticsearch(
    async_client: AsyncSearchClient,
):
    """PRD-F49, #721 on Elasticsearch, through `fetch_sync` and `fetch`: on a field mapped `int8_hnsw`, the default of a
    short vector, at least 9 of the 10 rows are the 10 nearest, computed over all documents in Python from the stored
    floats. Catches a draw ranked by the rounded vectors, as it was until 2.6.0: none of the 10 (MEASURED on 9.5.7 and
    8.19.26)."""
    query, documents = quantized_documents()
    expected = nearest_far([(f'{number:04}', vector) for number, (_, vector) in enumerate(documents)], query)
    params = request('id', order=[])
    with one_segment(QUANTIZED_INDEX, dense_vector('int8_hnsw'), documents) as client:
        searched = far_table(QUANTIZED_INDEX)
        for response in (
            searched.fetch_sync(params, client, **nearest(query)),
            await searched.fetch(params, async_client, **nearest(query)),
        ):
            rows = full_page(response, len(documents))
            assert len(expected & set(rows)) >= 9, f'{len(expected & set(rows))} of the 10 nearest: {rows}'


# -- Elasticsearch's exact answer under a filter (PRD-C21, PRD-D25, #727) ---

ELASTIC_ONLY = pytest.mark.skipif(not ELASTIC, reason='#727: the exact side is sent to Elasticsearch alone')
#: The setting by which a cluster refuses a `script_score`
EXPENSIVE = 'search.allow_expensive_queries'


def gridded(vector: list[float]) -> list[float]:
    """``vector`` in steps of 1/64, at most 127 of them: numbers every float type stores as they are, whose squares and
    products add up exactly in single precision, so that the engine's distances tie where Python's do."""
    return [max(-127, min(127, round(100 * number))) / 64 for number in vector]


def by_distance(
    documents: list[tuple[bool, list[float]]], distance: str, query: list[float]
) -> list[tuple[float, str]]:
    """The distance and the key of each of ``documents`` that passes the filter, the nearest first and a tie by the
    key, computed over all of them in Python."""
    return sorted(
        (reckoned(distance, vector, query), f'{number:04}') for number, (far, vector) in enumerate(documents) if far
    )


@ELASTIC_ONLY
@pytest.mark.parametrize(
    ('similarity', 'distance', 'kind', 'element_type'),
    [
        pytest.param('cosine', 'cosine', 'hnsw', 'float', id='cosine-hnsw'),
        pytest.param('cosine', 'cosine', 'int8_hnsw', 'float', id='cosine-int8_hnsw'),
        pytest.param('dot_product', 'inner_product', 'int8_hnsw', 'float', id='dot_product-int8_hnsw'),
        pytest.param('l2_norm', 'l2', 'hnsw', 'float', id='l2_norm-hnsw'),
        pytest.param('l2_norm', 'l2', 'int4_hnsw', 'float', id='l2_norm-int4_hnsw'),
        pytest.param('max_inner_product', 'inner_product', 'int8_hnsw', 'float', id='max_inner_product-int8_hnsw'),
        pytest.param(
            'l2_norm',
            'l2',
            'hnsw',
            'bfloat16',
            id='l2_norm-hnsw-bfloat16',
            marks=pytest.mark.skipif(SEARCH_VERSION < (9, 3), reason='`bfloat16` came with Elasticsearch 9.3'),
        ),
    ],
)
async def test_a_filtered_page_on_elasticsearch_is_exactly_the_nearest_for_each_similarity_and_mapping(
    async_client: AsyncSearchClient, similarity: str, distance: str, kind: str, element_type: str
):
    """PRD-C21, PRD-D25, PRD-O10, #727 on Elasticsearch, through `fetch_sync` and `fetch`: under a filter whose 3,320
    documents lie far from the query, the 10 rows are the 10 nearest, in order, a tie by the key, each with its distance,
    all computed over every document in Python; `recordsFiltered` is 10, the page from 8 holds the last 2 and the one
    from 12 none. For each similarity a declaration fits, over vectors the mapping keeps as they are or rounds, and of
    each type of float the declaration takes (`byte` and `bit` it does not). Catches the graph's answer, one ranked by
    the rounded vectors, the script of another distance or one the server refuses for a similarity or a type, a score
    whose order is not the distance's, and a count, a page or a distance taken from another search."""
    unit = similarity in ('cosine', 'dot_product')  # `dot_product` takes vectors of length 1 alone
    documents = [(far, vector if unit else gridded(vector)) for far, vector in far_documents()]
    query = FAR_QUERY if unit else gridded(FAR_QUERY)
    nearest_first = by_distance(documents, distance, query)
    # as far apart as the engine's single-precision score tells, or equal, else the order is not the engine's to give
    gaps = [after - before for (before, _), (after, _) in itertools.pairwise(nearest_first[: FAR_TOP_K + 1])]
    assert [gap for gap in gaps if 0 < gap < 2e-6] == []
    declared = VectorSearch(
        'embedding',
        FAR_DIMENSIONS,
        distance=cast('Any', distance),
        top_k=FAR_TOP_K,
        distance_column=DISTANCE_FIELD,
    )
    searched = SearchTable(
        FAR_INDEX,
        [IndexColumn('id', text='keyword')],
        unique_key='id',
        base_filter={'term': {'far': True}},
        vector_search=declared,
    )
    expected = [(key, near(gap)) for gap, key in nearest_first[:FAR_TOP_K]]
    with one_segment(FAR_INDEX, dense_vector(kind, similarity, element_type), documents) as client:
        assert searched.check_vector_search_sync(client) is True
        for start, rows in ((0, expected), (8, expected[8:]), (12, [])):
            params = request('id', order=[], start=start, length=10 if start == 0 else 4)
            for response in (
                searched.fetch_sync(params, client, **nearest(query)),
                await searched.fetch(params, async_client, **nearest(query)),
            ):
                assert response.error is None, response.error
                assert [(row['id'], row[DISTANCE_FIELD]) for row in response.data] == rows
                assert (response.recordsTotal, response.recordsFiltered) == (len(nearest_first), FAR_TOP_K)


@ELASTIC_ONLY
async def test_max_exact_rows_beside_candidates_is_exact_up_to_the_number_and_the_knn_draw_above_it_on_elasticsearch(
    far_client: SearchClient, async_client: AsyncSearchClient, caplog: pytest.LogCaptureFixture
):
    """PRD-C21, PRD-D25, #727 on Elasticsearch, through `fetch_sync` and `fetch`: with `candidates` 100 and
    `max_exact_rows` at the 3,320 documents the far filter leaves, the rows are the 10 nearest, in order, computed over
    every document in Python; at 3,319 they are the rows of a table that sets `candidates` 100 alone, on 8.19 none of
    the 10 nearest (MEASURED on 8.19.26); at `candidates` 10,000 and 3,319 at least 9 of the 10 nearest. On each side
    `recordsFiltered` is 10, each row has its distance, and nothing is logged. Catches a bound off by one on the
    server's count, `candidates` that turns the exact side off beside `max_exact_rows`, or that is lost above it."""
    nearest_first = by_distance(far_documents(), 'cosine', FAR_QUERY)
    gaps = {key: near(gap) for gap, key in nearest_first}
    exact = [key for _, key in nearest_first[:FAR_TOP_K]]
    params = request('id', order=[])
    caplog.set_level(logging.INFO, logger='datatables_backend')

    async def answered(candidates: int, max_exact_rows: int | None) -> list[str]:
        searched = far_table(
            candidates=candidates,
            max_exact_rows=max_exact_rows,
            distance_column=DISTANCE_FIELD,
            base_filter={'term': {'far': True}},
        )
        synced = searched.fetch_sync(params, far_client, **nearest(FAR_QUERY))
        asynced = await searched.fetch(params, async_client, **nearest(FAR_QUERY))
        rows = full_page(synced, len(nearest_first))
        assert full_page(asynced, len(nearest_first)) == rows
        for response in (synced, asynced):
            assert distances(response) == {key: gaps[key] for key in rows}
        return rows

    matching = len(nearest_first)
    assert await answered(100, matching) == exact
    above = await answered(100, matching - 1)
    assert above == await answered(100, None)
    if SEARCH_VERSION < (9, 0):
        assert set(above) & set(exact) == set()
    assert len(set(await answered(10_000, matching - 1)) & set(exact)) >= 9
    assert [record.getMessage() for record in caplog.records if record.name.startswith('datatables_backend')] == []


@contextmanager
def without_expensive_queries(client: SearchClient) -> Iterator[None]:
    """The whole cluster with `search.allow_expensive_queries` false, a transient setting, which is taken back at the
    end whatever happens inside."""
    cluster = cast('Any', client).cluster
    try:
        cluster.put_settings(transient={EXPENSIVE: False})
        yield
    finally:
        cluster.put_settings(transient={EXPENSIVE: None})


@ELASTIC_ONLY
async def test_a_cluster_without_expensive_queries_answers_a_filtered_request_and_tells_of_it_once_on_elasticsearch(
    vector_client: SearchClient, async_client: AsyncSearchClient, caplog: pytest.LogCaptureFixture
):
    """PRD-C21, PRD-D25, #727 on Elasticsearch with `search.allow_expensive_queries` false, through `fetch_sync` and
    `fetch`: a filtered request is answered, by the knn draw (the 3 blue documents with a vector, whose few the graph
    finds all), and each table logs one WARNING that names the setting and `candidates` over two requests; both checks
    return False with such a WARNING; once the setting is back, a new table answers the same rows with nothing logged
    and its check returns True. Catches the server's refusal worded or shaped otherwise than the recording tests assume
    (it then raises, and fails every filtered request of such a cluster), and a check that passes there."""

    def blue() -> SearchTable:
        return SearchTable(
            VECTOR_INDEX,
            VECTOR_COLUMNS,
            unique_key='id',
            base_filter={'term': {'team': 'blue'}},
            vector_search=VectorSearch('embedding', 3, top_k=4),
        )

    def told() -> list[tuple[str, bool]]:
        """Each record's level, and whether it names the setting and `candidates`; the records are then dropped."""
        texts = [
            (record.levelname, repr({**vars(record), 'message': record.getMessage()}))
            for record in caplog.records
            if record.name.startswith('datatables_backend')
        ]
        caplog.clear()
        return [(level, EXPENSIVE in text and 'candidates' in text) for level, text in texts]

    caplog.set_level(logging.INFO)
    params = request('id', 'team', order=[])
    with without_expensive_queries(vector_client):
        synced, asynced = blue(), blue()
        for _ in range(2):
            assert ids(synced.fetch_sync(params, vector_client, **nearest(VECTOR_QUERY))) == ['b', 'c', 'f']
        assert told() == [('WARNING', True)]
        for _ in range(2):
            assert ids(await asynced.fetch(params, async_client, **nearest(VECTOR_QUERY))) == ['b', 'c', 'f']
        assert told() == [('WARNING', True)]
        assert blue().check_vector_search_sync(vector_client) is False
        assert await blue().check_vector_search(async_client) is False
        assert told() == [('WARNING', True)] * 2
    allowed = blue()
    assert ids(allowed.fetch_sync(params, vector_client, **nearest(VECTOR_QUERY))) == ['b', 'c', 'f']
    assert allowed.check_vector_search_sync(vector_client) is True
    assert told() == []


# -- nested vectors: a document's vectors in a nested field (PRD-D26, PRD-D25, #601) ---

NESTED_INDEX = 'dtb-test-docs-nested'  # owned by this module too: deleted and recreated on every run
PLAIN_INDEX = 'dtb-test-docs-nested-plain'  # and this one


def nested_vector(similarity: str, space: str) -> dict[str, Any]:
    """A vector field of 3 dimensions in the nested `chunks`: on Elasticsearch an indexed `dense_vector` under
    ``similarity``, unquantized (`hnsw`), so that its scores are as exact as the orders below are reckoned (its
    default, `int8_hnsw`, rounds them); on OpenSearch a `knn_vector` under Lucene's HNSW in ``space``."""
    if ELASTIC:
        options = {'type': 'hnsw'}
        return {'type': 'dense_vector', 'dims': 3, 'index': True, 'similarity': similarity, 'index_options': options}
    return {'type': 'knn_vector', 'dimension': 3, 'method': {'name': 'hnsw', 'engine': 'lucene', 'space_type': space}}


#: `chunks`, nested, holds each chunk's vector twice: `embedding` under cosine, `embedding_l2` under l2, and its
#: `text` and `page`, the nearest chunk's columns (#681). `title` is what the full-text query matches
NESTED_MAPPING = {
    'properties': {
        'id': {'type': 'keyword'},
        'tenant': {'type': 'keyword'},
        'title': {'type': 'text'},
        'chunks': {
            'type': 'nested',
            'properties': {
                'embedding': nested_vector('cosine', 'cosinesimil'),
                'embedding_l2': nested_vector('l2_norm', 'l2'),
                'text': {'type': 'keyword'},
                'page': {'type': 'integer'},
            },
        },
    }
}
#: The documents by key: their tenant and their chunks' vectors. To `VECTOR_QUERY`, by each document's nearest chunk,
#: reckoned in Python (no two alike: the smallest gap is 0.015 in cosine, 0.097 in l2):
#: cosine: m 0.99995, p 0.98058, u 0.94386, r 0.92848, s 0.83205, t 0.74329, v -0.98058;
#: l2: m 0.01, r 0.4, s 0.60828, u 0.80306, t 0.9, p 1.41421, v 2.00998.
#: `m` has six chunks, each nearer than any other document's nearest, so a draw that counted chunks would be `m` alone;
#: `w` has none. Tenant `a`: m, r, t, v, w. `r`'s first chunk holds no vector (None), and `u`'s two chunks hold one
#: vector, a tie the earlier chunk wins (#681). Each chunk's `text` is its document's key and its place, its `page` its
#: place (`r1` on page 1 is `r`'s second chunk)
NESTED_DOCUMENTS: dict[str, tuple[str, list[list[float] | None]]] = {
    'm': ('a', [[1, 0.01 * step, 0] for step in range(1, 7)]),
    'p': ('b', [[0, 1, 0], [3, 0.6, 0]]),
    'r': ('a', [None, [1, 0.4, 0]]),
    's': ('b', [[0.5, 0.5, 0], [0.9, 0.6, 0]]),
    't': ('a', [[1, 0, 0.9]]),
    'u': ('b', [[0.2, 0, 0.07], [0.2, 0, 0.07]]),
    'v': ('a', [[-1, 0.2, 0]]),
    'w': ('a', []),
}
#: The documents whose `title` the full-text query matches: `w` alone, which has no chunk
NESTED_TITLES = {'w': 'kiwi'}


def nested_table(field: str = 'chunks.embedding', *, nested: bool = True, **declared: Any) -> SearchTable:
    """The nested index's table, declaring ``field`` in `chunks` (named by `nested_vectors` unless ``nested`` is
    False) with `top_k` 3 unless ``declared`` says otherwise."""
    options: dict[str, Any] = {'nested_vectors': 'chunks'} if nested else {}
    return SearchTable(
        NESTED_INDEX,
        [IndexColumn('id', text='keyword'), IndexColumn('tenant', text='keyword')],
        unique_key='id',
        vector_search=VectorSearch(field, 3, **{'top_k': 3, **declared}),
        **options,
    )


@pytest.fixture(scope='module')
def nested_client() -> Iterator[SearchClient]:
    """The nested index: OpenSearch's needs `index.knn`, a setting Elasticsearch does not have."""
    client = search_client()
    if client.indices.exists(index=NESTED_INDEX):  # left by an interrupted run
        client.indices.delete(index=NESTED_INDEX)
    settings: dict[str, Any] = {'number_of_replicas': 0} | ({} if ELASTIC else {'knn': True})
    client.indices.create(index=NESTED_INDEX, body={'mappings': NESTED_MAPPING, 'settings': settings})
    for key, (tenant, vectors) in NESTED_DOCUMENTS.items():
        chunks = [
            {'text': f'{key}{place}', 'page': place}
            | ({} if vector is None else {'embedding': vector, 'embedding_l2': vector})
            for place, vector in enumerate(vectors)
        ]
        title = {'title': NESTED_TITLES[key]} if key in NESTED_TITLES else {}
        client.index(index=NESTED_INDEX, id=f'n-{key}', body={'id': key, 'tenant': tenant, 'chunks': chunks, **title})
    client.indices.refresh(index=NESTED_INDEX)
    yield client
    client.indices.delete(index=NESTED_INDEX)
    client.close()


@pytest.mark.parametrize(
    ('declared', 'column_search', 'expected'),
    [
        pytest.param({}, None, ['m', 'p', 'u'], id='cosine'),
        pytest.param(
            {},
            {'tenant': {'value': 'a'}},
            ['m', 'r', 't'],
            id='cosine-under-a-tenant-filter',
            marks=pytest.mark.xfail(
                NESTED_FILTERS_FAIL,
                reason='PRD-D26, #601: before OpenSearch 3.5.0 a nested knn finds no document under a search filter',
                raises=AssertionError,
                strict=True,
            ),
        ),
        pytest.param({'top_k': 8}, None, ['m', 'p', 'u', 'r', 's', 't', 'v'], id='a-top_k-past-the-documents'),
        pytest.param({'field': 'chunks.embedding_l2', 'distance': 'l2'}, None, ['m', 'r', 's'], id='l2'),
    ],
)
async def test_nested_vectors_answer_the_documents_of_the_nearest_chunks_each_once_on_the_cluster(
    nested_client: SearchClient,
    async_client: AsyncSearchClient,
    declared: dict[str, Any],
    column_search: dict[str, dict[str, Any]] | None,
    expected: list[str],
):
    """PRD-D26, PRD-F49 on the cluster, through `fetch_sync` and `fetch`: a table of `chunks.embedding` (or
    `chunks.embedding_l2` under `distance='l2'`) in the nested `chunks` answers the `top_k` documents of the nearest
    chunks, nearest first, each once, as `NESTED_DOCUMENTS` reckons them: `m`, whose six chunks are the six nearest,
    once, then the next documents; under a filter on tenant `a` still `top_k` documents (the filter applies before the
    nearest are picked); with a `top_k` past the 7 documents that hold a chunk, those 7, `w` (no chunk) never among
    them; `recordsTotal` every document (8). Catches the knn query sent on a nested field without the `nested` query
    (OpenSearch answers no row and no error), a draw that counts chunks (`m` alone), a post-filter (`m` alone under
    the tenant), and on Elasticsearch a body the cluster refuses or ranks otherwise for a nested field."""
    params = request('id', 'tenant', order=[], column_search=column_search)
    searched = nested_table(**declared)
    responses = [
        searched.fetch_sync(params, nested_client, **nearest(VECTOR_QUERY)),
        await searched.fetch(params, async_client, **nearest(VECTOR_QUERY)),
    ]
    for response in responses:
        assert ids(response) == expected
        assert (response.recordsTotal, response.recordsFiltered) == (len(NESTED_DOCUMENTS), len(expected))


@pytest.mark.skipif(not ELASTIC, reason='on OpenSearch a nested query on a plain object fails, with or without #727')
@pytest.mark.parametrize('declared', [{}, {'candidates': 100}], ids=['exact', 'candidates-set'])
def test_a_table_over_a_nested_and_a_plain_object_index_raises_on_elasticsearch(
    nested_client: SearchClient, declared: dict[str, Any]
):
    """PRD-D26, PRD-E9, #727 on Elasticsearch: of two indices behind one table with `nested_vectors`, one maps `chunks` as
    a plain object, which fails its shards in the script draw and in the knn draw, as in 2.7.0: a request raises
    `PartialResultError`, with a filter and without. Catches the plain index's documents missing from an answer with
    nothing logged, as `ignore_unmapped` on the script draw's `nested` query would leave them."""
    chunks = {'properties': {'embedding': nested_vector('cosine', 'cosinesimil')}}
    keys = {'id': {'type': 'keyword'}, 'tenant': {'type': 'keyword'}}
    if nested_client.indices.exists(index=PLAIN_INDEX):  # left by an interrupted run
        nested_client.indices.delete(index=PLAIN_INDEX)
    nested_client.indices.create(index=PLAIN_INDEX, body={'mappings': {'properties': {**keys, 'chunks': chunks}}})
    try:
        document = {'id': 'plain', 'tenant': 'a', 'chunks': {'embedding': VECTOR_QUERY}}
        nested_client.index(index=PLAIN_INDEX, id='plain', body=document)
        nested_client.indices.refresh(index=PLAIN_INDEX)
        searched = SearchTable(
            f'{NESTED_INDEX},{PLAIN_INDEX}',
            [IndexColumn('id', text='keyword'), IndexColumn('tenant', text='keyword')],
            unique_key='id',
            vector_search=VectorSearch('chunks.embedding', 3, **{'top_k': 8, **declared}),
            nested_vectors='chunks',
        )
        for scope in (None, {'term': {'tenant': 'a'}}):
            with pytest.raises(PartialResultError):
                searched.fetch_sync(request('id', order=[]), nested_client, scope=scope, **nearest(VECTOR_QUERY))
    finally:
        nested_client.indices.delete(index=PLAIN_INDEX)


async def test_the_vector_check_reads_the_nested_mapping_on_the_cluster(
    nested_client: SearchClient, async_client: AsyncSearchClient, caplog: pytest.LogCaptureFixture
):
    """PRD-D25, PRD-D26 on the cluster, through `check_vector_search_sync` and `check_vector_search`: both nested
    tables fit the mapping (True), and a table of `chunks.embedding` without `nested_vectors` is the finding the
    recording tests pin: on OpenSearch a `SchemaError` naming `nested_vectors='chunks'`, on Elasticsearch False with one
    WARNING. Before OpenSearch 3.5.0 the nested tables return False, the version's WARNING (PRD-D26's stated limit).
    Catches a `field_caps` or `info()` answer the cluster shapes otherwise than the recording tests assume (an object
    field answered under a pattern only), and a call of either the client refuses."""
    fits = not NESTED_FILTERS_FAIL
    assert nested_table().check_vector_search_sync(nested_client) is fits
    assert await nested_table().check_vector_search(async_client) is fits
    assert nested_table('chunks.embedding_l2', distance='l2').check_vector_search_sync(nested_client) is fits
    unnamed = nested_table(nested=False)
    if not ELASTIC:
        with pytest.raises(SchemaError, match="nested_vectors='chunks'"):
            unnamed.check_vector_search_sync(nested_client)
        return
    caplog.set_level(logging.INFO)
    assert unnamed.check_vector_search_sync(nested_client) is False
    told = [record for record in caplog.records if record.name.startswith('datatables_backend')]
    assert [record.levelname for record in told] == ['WARNING'], caplog.text


# -- the row fields: each row's distance and its nearest chunk's columns (#681, PRD-D25, PRD-D26) ---

TWIN_INDEX = 'dtb-test-docs-vector-twin'  # owned by this module too: deleted and recreated on every run
#: The twin index's one document, under the `_id` `v3`, which `a` has in the vector index: its own key and vector
TWIN_DOCUMENT = {'id': 'a2', 'team': 'red', 'embedding': [0, 1, 1]}
#: The row field of each row's distance (`distance_column`)
DISTANCE_FIELD = 'distance'
VECTOR_COLUMNS = [IndexColumn('id', text='keyword'), IndexColumn('team', text='keyword')]
#: The nested tables' columns of the nearest chunk, by their full paths in `chunks`
NEAREST_COLUMNS = [Column('chunk_text', field='chunks.text'), Column('chunk_page', field='chunks.page')]


def reckoned(distance: str, vector: list[float], query: list[float] = VECTOR_QUERY) -> float:
    """The distance PRD-D25 defines between ``vector`` and ``query``, reckoned in Python: the cosine distance, the L2
    distance, the inner product negated."""
    product = sum(a * b for a, b in zip(vector, query, strict=True))
    if distance == 'cosine':
        return 1 - product / math.sqrt(sum(a * a for a in vector) * sum(b * b for b in query))
    if distance == 'l2':
        return math.sqrt(sum((a - b) ** 2 for a, b in zip(vector, query, strict=True)))
    return -product


def near(gap: float | None) -> object:
    """``gap`` as the engines' single-precision score gives it back; None as None."""
    return None if gap is None else pytest.approx(gap, abs=1e-5)


def distances(response: DTResponse) -> dict[str, Any]:
    """Each row's distance by its key."""
    assert response.error is None, response.error
    return {row['id']: row[DISTANCE_FIELD] for row in response.data}


def flat_distances(distance: str) -> dict[str, object]:
    """Each vector document's distance to `VECTOR_QUERY` under ``distance``, by its key."""
    return {
        source['id']: near(reckoned(distance, source['embedding']))
        for source in VECTOR_DOCUMENTS.values()
        if 'embedding' in source
    }


@pytest.mark.parametrize(
    ('field', 'distance'), [('embedding', 'cosine'), ('embedding_l2', 'l2'), ('embedding_ip', 'inner_product')]
)
async def test_each_row_carries_its_distance_as_the_declared_distance_defines_it_on_the_cluster(
    vector_client: SearchClient, async_client: AsyncSearchClient, field: str, distance: str
):
    """#681, PRD-D25 on the cluster, through `fetch_sync` and `fetch`: with `distance_column` and a `top_k` past the
    7 documents that hold a vector, each row carries its distance to `VECTOR_QUERY` as reckoned in Python, under cosine
    (h, the query's opposite, 2.0), l2 and the inner product (negated: -1 for a, 1 for f and h, whose inner products
    are negative). Catches a fields search the cluster refuses (a script function or a field reference the engine does
    not take, a score below 0, which Lucene refuses), a score the engine computes otherwise than the recording tests'
    stand-in (`FIELD_SCRIPTS` in tests/test_opensearch_vector.py), and its conversion into the distance."""
    searched = SearchTable(
        VECTOR_INDEX,
        VECTOR_COLUMNS,
        unique_key='id',
        vector_search=VectorSearch(field, 3, distance=cast('Any', distance), top_k=8, distance_column=DISTANCE_FIELD),
    )
    for response in await vector_answers(searched, request('id', 'team', order=[]), vector_client, async_client):
        assert distances(response) == flat_distances(distance)


async def test_a_row_only_the_text_half_found_carries_its_distance_and_one_without_a_vector_none_on_the_cluster(
    vector_client: SearchClient, async_client: AsyncSearchClient
):
    """#681, PRD-F50 on the cluster, through `fetch_sync` and `fetch`: the fusion of `kiwi` and `VECTOR_QUERY` (b, a,
    g, e: the fusion test above) carries each row's cosine distance, e's too, which only the text half found, and None
    for g, which holds no vector. Catches a fields search the cluster fails for a document without the vector field
    (the script run where no `exists` keeps it out), and a row the text half found given None."""
    searched = SearchTable(
        VECTOR_INDEX,
        VECTOR_COLUMNS,
        unique_key='id',
        vector_search=VectorSearch('embedding', 3, top_k=4, distance_column=DISTANCE_FIELD),
        full_text_search=FullTextSearch(lambda text: {'match': {'title': text}}),
    )
    params = request('id', 'team', order=[])
    responses = [
        searched.fetch_sync(params, vector_client, **nearest(VECTOR_QUERY), query_text='kiwi'),
        await searched.fetch(params, async_client, **nearest(VECTOR_QUERY), query_text='kiwi'),
    ]
    expected = [('b', near(1 - math.sqrt(0.5))), ('a', near(0.0)), ('g', None), ('e', near(1.0))]
    for response in responses:
        assert [(row['id'], row[DISTANCE_FIELD]) for row in response.data] == expected


@pytest.fixture(scope='module')
def twin_client(vector_client: SearchClient) -> Iterator[SearchClient]:
    """`TWIN_INDEX`, mapped as the vector index, holding `TWIN_DOCUMENT` under the `_id` that `a` has there."""
    if vector_client.indices.exists(index=TWIN_INDEX):  # left by an interrupted run
        vector_client.indices.delete(index=TWIN_INDEX)
    settings: dict[str, Any] = {'number_of_replicas': 0} | ({} if ELASTIC else {'knn': True})
    vector_client.indices.create(index=TWIN_INDEX, body={'mappings': VECTOR_MAPPING, 'settings': settings})
    vector_client.index(index=TWIN_INDEX, id='v3', body=indexed(TWIN_DOCUMENT))
    vector_client.indices.refresh(index=TWIN_INDEX)
    yield vector_client
    vector_client.indices.delete(index=TWIN_INDEX)


async def test_rows_whose_ids_repeat_across_two_indices_each_carry_their_own_distance_on_the_cluster(
    twin_client: SearchClient, async_client: AsyncSearchClient
):
    """#681, PRD-F49 on the cluster, through `fetch_sync` and `fetch`: over the vector index and its twin, where `a`
    and `a2` share the `_id` `v3`, every row of a draw of them all carries its own document's cosine distance: `a` 0.0
    and `a2` 1.0. Catches the fields matched to the rows by `_id` alone, and a per-index clause (a `term` on `_index`
    beside the ids) the cluster refuses or answers otherwise than the recording tests assume."""
    searched = SearchTable(
        f'{VECTOR_INDEX},{TWIN_INDEX}',
        VECTOR_COLUMNS,
        unique_key='id',
        vector_search=VectorSearch('embedding', 3, top_k=9, distance_column=DISTANCE_FIELD),
    )
    expected = {**flat_distances('cosine'), 'a2': near(1.0)}
    for response in await vector_answers(searched, request('id', 'team', order=[]), twin_client, async_client):
        assert distances(response) == expected


async def test_a_document_that_shares_the_nearest_ones_id_in_another_index_is_not_shown_on_the_cluster(
    twin_client: SearchClient, async_client: AsyncSearchClient
):
    """PRD-F49 on the cluster, through `fetch_sync` and `fetch`: `a` alone is drawn, and `a2`, which shares its `_id` in
    the twin index, sorts first under the applied order. Catches `a2` shown in place of `a`."""
    searched = SearchTable(
        f'{VECTOR_INDEX},{TWIN_INDEX}',
        VECTOR_COLUMNS,
        unique_key='id',
        vector_search=VectorSearch('embedding', 3, top_k=1),
    )
    params = request('id', 'team', order=[{'column': 0, 'dir': 'desc'}])
    for response in await vector_answers(searched, params, twin_client, async_client):
        assert ([row['id'] for row in response.data], response.recordsFiltered) == (['a'], 1)


def nearest_chunk(key: str, distance: str) -> tuple[object, str | None, int | None]:
    """The fields of ``key``'s row: its nearest chunk's distance to `VECTOR_QUERY` under ``distance``, a tie by the
    earlier chunk, that chunk's text and its page; None for each where no chunk holds a vector."""
    _, vectors = NESTED_DOCUMENTS[key]
    found = [(reckoned(distance, vector), place) for place, vector in enumerate(vectors) if vector is not None]
    if not found:
        return None, None, None
    gap, place = min(found)
    return near(gap), f'{key}{place}', place


def chunk_fields_table(field: str = 'chunks.embedding', **options: Any) -> SearchTable:
    """The nested index's table of ``field`` with the distance column and `NEAREST_COLUMNS` in
    `NestedVectors('chunks', ...)`, `top_k` 3 unless ``options`` say otherwise; `full_text_search` among ``options``
    goes to the table, the rest to `VectorSearch`."""
    table_options = {name: options.pop(name) for name in ('full_text_search',) if name in options}
    declared = {'top_k': 3, 'distance_column': DISTANCE_FIELD, **options}
    return SearchTable(
        NESTED_INDEX,
        [IndexColumn('id', text='keyword'), IndexColumn('tenant', text='keyword')],
        unique_key='id',
        vector_search=VectorSearch(field, 3, **declared),
        nested_vectors=cast('Any', opensearch_module).NestedVectors('chunks', columns=NEAREST_COLUMNS),
        **table_options,
    )


def chunk_rows(response: DTResponse) -> dict[str, tuple[Any, Any, Any]]:
    """Each row's distance, nearest chunk's text and page, by its key."""
    assert response.error is None, response.error
    return {row['id']: (row[DISTANCE_FIELD], row['chunk_text'], row['chunk_page']) for row in response.data}


@pytest.mark.parametrize(('field', 'distance'), [('chunks.embedding', 'cosine'), ('chunks.embedding_l2', 'l2')])
async def test_each_row_carries_its_nearest_chunks_columns_and_distance_on_the_cluster(
    nested_client: SearchClient, async_client: AsyncSearchClient, field: str, distance: str
):
    """#681, PRD-D26 on the cluster, through `fetch_sync` and `fetch`: a draw of the 7 documents that hold a chunk
    carries each row's distance to its nearest chunk with a vector, reckoned in Python, and that chunk's `text` and
    `page` read from `_source`: `r`'s second chunk, as its first holds no vector, and `u`'s first of two that hold one
    vector, the tie going to the earlier chunk. Catches an inner hit the cluster refuses or shapes otherwise than the
    recording tests assume (its `_source` relative to the chunk, its `_nested.offset`), a tie that goes to the later
    chunk, a chunk without a vector the script fails on or scores, and a score the engine computes otherwise inside a
    `nested` query."""
    searched = chunk_fields_table(field, distance=distance, top_k=8)
    expected = {
        key: nearest_chunk(key, distance)
        for key, (_, vectors) in NESTED_DOCUMENTS.items()
        if any(vector is not None for vector in vectors)
    }
    params = request('id', 'tenant', order=[])
    responses = [
        searched.fetch_sync(params, nested_client, **nearest(VECTOR_QUERY)),
        await searched.fetch(params, async_client, **nearest(VECTOR_QUERY)),
    ]
    for response in responses:
        assert chunk_rows(response) == expected


async def test_a_document_without_chunks_that_the_text_half_found_carries_none_on_the_cluster(
    nested_client: SearchClient, async_client: AsyncSearchClient
):
    """#681, PRD-F50, PRD-D26 on the cluster, through `fetch_sync` and `fetch`: the text `kiwi`, which only `w`'s
    title holds, fused with `VECTOR_QUERY`'s 3 nearest (m, p, u) by reciprocal rank, `top_k` 3: m (1/61), w (1/61, after
    m by its nearest place), p (1/62). m and p carry their nearest chunk's distance and columns, and w, which has no
    chunk, None for each. Catches a nested fields search the cluster fails or answers with an empty inner hit for a
    document without the nested field, and that document given another's fields."""
    searched = chunk_fields_table(full_text_search=FullTextSearch(lambda text: {'match': {'title': text}}))
    params = request('id', 'tenant', order=[])
    responses = [
        searched.fetch_sync(params, nested_client, **nearest(VECTOR_QUERY), query_text='kiwi'),
        await searched.fetch(params, async_client, **nearest(VECTOR_QUERY), query_text='kiwi'),
    ]
    expected = [
        ('m', *nearest_chunk('m', 'cosine')),
        ('w', None, None, None),
        ('p', *nearest_chunk('p', 'cosine')),
    ]
    for response in responses:
        assert ids(response) == ['m', 'w', 'p']
        assert [(key, *chunk_rows(response)[key]) for key in ids(response)] == expected


@ELASTIC_ONLY
@pytest.mark.parametrize(
    ('field', 'distance', 'expected'),
    [('chunks.embedding', 'cosine', ['p', 'u']), ('chunks.embedding_l2', 'l2', ['s', 'u'])],
)
async def test_a_filtered_page_of_nested_vectors_holds_the_documents_of_the_nearest_chunks_on_elasticsearch(
    nested_client: SearchClient, async_client: AsyncSearchClient, field: str, distance: str, expected: list[str]
):
    """PRD-C21, PRD-D26, #727 on Elasticsearch, through `fetch_sync` and `fetch`: under tenant `b` (p, s and u, of two
    chunks each) with `top_k` 2, the rows are the 2 documents of the nearest chunks as `NESTED_DOCUMENTS` reckons them,
    which differ by the distance, each with its nearest chunk's distance and columns, and `recordsFiltered` is 2. Catches
    a count of nested vectors or a script inside a `nested` query the cluster refuses, a filter on the document's own
    field put inside the `nested` query (no row), and a document ranked by its first chunk or by the chunks' mean."""
    searched = chunk_fields_table(field, distance=distance, top_k=2)
    params = request('id', 'tenant', order=[], column_search={'tenant': {'value': 'b'}})
    for response in await vector_answers(searched, params, nested_client, async_client):
        assert ids(response) == expected
        assert chunk_rows(response) == {key: nearest_chunk(key, distance) for key in expected}
        assert response.recordsFiltered == 2


@ELASTIC_ONLY
async def test_a_filtered_request_whose_table_leaves_out_the_nested_field_still_answers_on_elasticsearch(
    nested_client: SearchClient, async_client: AsyncSearchClient
):
    """PRD-C21, PRD-D26, #727 on Elasticsearch, through `fetch_sync` and `fetch`: a table of `chunks.embedding` that does
    not name the nested `chunks` answers a filtered request as the table that does: m, r and t under tenant `a`. Catches
    the count, which sees no vector there, answered as an empty page."""
    params = request('id', 'tenant', order=[], column_search={'tenant': {'value': 'a'}})
    for response in await vector_answers(nested_table(nested=False), params, nested_client, async_client):
        assert (ids(response), response.recordsFiltered) == (['m', 'r', 't'], 3)


@ELASTIC_ONLY
async def test_a_filtered_request_whose_nested_vectors_names_a_plain_object_still_answers_on_elasticsearch(
    async_client: AsyncSearchClient,
):
    """PRD-C21, PRD-D26, #727 on Elasticsearch, through `fetch_sync` and `fetch`: where `nested_vectors` names `chunks`
    and the mapping holds a plain object, a filtered request answers its 2 matching documents, nearest first, and the
    check returns False without raising. Catches a `nested` query sent on that path, by a request or the check, which
    Elasticsearch refuses with a 400."""
    client = search_client()
    if client.indices.exists(index=QUANTIZED_INDEX):  # left by an interrupted run
        client.indices.delete(index=QUANTIZED_INDEX)
    chunks = {'properties': {'embedding': nested_vector('cosine', 'cosinesimil')}}
    keywords = {'id': {'type': 'keyword'}, 'tenant': {'type': 'keyword'}}
    mapping = {'properties': {**keywords, 'chunks': chunks}}
    client.indices.create(index=QUANTIZED_INDEX, body={'mappings': mapping, 'settings': {'number_of_replicas': 0}})
    try:
        for key, tenant, vector in (('x', 'a', [0, 1, 0]), ('y', 'a', [1, 1, 0]), ('z', 'b', [1, 0, 0])):
            source = {'id': key, 'tenant': tenant, 'chunks': {'embedding': vector}}
            client.index(index=QUANTIZED_INDEX, id=key, body=source)
        client.indices.refresh(index=QUANTIZED_INDEX)
        searched = SearchTable(
            QUANTIZED_INDEX,
            [IndexColumn('id', text='keyword'), IndexColumn('tenant', text='keyword')],
            unique_key='id',
            base_filter={'term': {'tenant': 'a'}},
            vector_search=VectorSearch('chunks.embedding', 3, top_k=3),
            nested_vectors='chunks',
        )
        for response in await vector_answers(searched, request('id', 'tenant', order=[]), client, async_client):
            assert (ids(response), response.recordsFiltered) == (['y', 'x'], 2)
        assert searched.check_vector_search_sync(client) is False
    finally:
        client.indices.delete(index=QUANTIZED_INDEX)
        client.close()


@pytest.mark.parametrize('nested_vectors', ['chunks', 'NestedVectors'])
async def test_a_nested_table_without_nested_columns_carries_each_rows_distance_on_the_cluster(
    nested_client: SearchClient, async_client: AsyncSearchClient, nested_vectors: str
):
    """#681, PRD-D26 on the cluster, through `fetch_sync` and `fetch`: with `distance_column` and no nested column
    (`nested_vectors='chunks'`, or `NestedVectors('chunks')`), the fields search asks for no inner hit, and each row
    still carries its distance to its nearest chunk with a vector, reckoned in Python. Catches a nested query without
    inner hits the cluster refuses or scores otherwise."""
    declared = 'chunks' if nested_vectors == 'chunks' else cast('Any', opensearch_module).NestedVectors('chunks')
    searched = SearchTable(
        NESTED_INDEX,
        [IndexColumn('id', text='keyword'), IndexColumn('tenant', text='keyword')],
        unique_key='id',
        vector_search=VectorSearch('chunks.embedding', 3, top_k=8, distance_column=DISTANCE_FIELD),
        nested_vectors=declared,
    )
    expected = {
        key: nearest_chunk(key, 'cosine')[0]
        for key, (_, vectors) in NESTED_DOCUMENTS.items()
        if any(vector is not None for vector in vectors)
    }
    for response in await vector_answers(searched, request('id', 'tenant', order=[]), nested_client, async_client):
        assert distances(response) == expected
        assert all('chunk_text' not in row for row in response.data)


EDGE_INDEX = 'dtb-test-docs-vector-edge'  # owned by this module too: deleted and recreated on every run
#: The edge tests' query vector
EDGE_QUERY = [0.6, 0.7, 0.2]
#: The edge index's documents, mapped as the vector index (#681): `q` holds `EDGE_QUERY` itself under each field, `z`
#: a vector of no length under the l2 and the inner-product fields (a cosine field refuses one), `o` [0, 1, 0]
EDGE_DOCUMENTS: dict[str, dict[str, Any]] = {
    'e1': {'id': 'q', 'team': 'red', 'embedding': EDGE_QUERY, 'embedding_l2': EDGE_QUERY, 'embedding_ip': EDGE_QUERY},
    'e2': {'id': 'z', 'team': 'red', 'embedding_l2': [0, 0, 0], 'embedding_ip': [0, 0, 0]},
    'e3': {'id': 'o', 'team': 'red', 'embedding': [0, 1, 0], 'embedding_l2': [0, 1, 0], 'embedding_ip': [0, 1, 0]},
}


@pytest.fixture(scope='module')
def edge_client(vector_client: SearchClient) -> Iterator[SearchClient]:
    """`EDGE_INDEX`, mapped as the vector index, holding `EDGE_DOCUMENTS`."""
    if vector_client.indices.exists(index=EDGE_INDEX):  # left by an interrupted run
        vector_client.indices.delete(index=EDGE_INDEX)
    settings: dict[str, Any] = {'number_of_replicas': 0} | ({} if ELASTIC else {'knn': True})
    vector_client.indices.create(index=EDGE_INDEX, body={'mappings': VECTOR_MAPPING, 'settings': settings})
    for document, source in EDGE_DOCUMENTS.items():
        vector_client.index(index=EDGE_INDEX, id=document, body=source)
    vector_client.indices.refresh(index=EDGE_INDEX)
    yield vector_client
    vector_client.indices.delete(index=EDGE_INDEX)


async def edge_answers(
    field: str, distance: str, client: SearchClient, async_client: AsyncSearchClient
) -> list[DTResponse]:
    """The answers of `fetch_sync` and `fetch` with `EDGE_QUERY` on the edge index's table of ``field`` under
    ``distance``, with the distance column."""
    searched = SearchTable(
        EDGE_INDEX,
        VECTOR_COLUMNS,
        unique_key='id',
        vector_search=VectorSearch(field, 3, distance=cast('Any', distance), top_k=3, distance_column=DISTANCE_FIELD),
    )
    params = request('id', 'team', order=[])
    return [
        searched.fetch_sync(params, client, **nearest(EDGE_QUERY)),
        await searched.fetch(params, async_client, **nearest(EDGE_QUERY)),
    ]


@pytest.mark.parametrize('field', ['embedding_l2', 'embedding_ip'])
async def test_a_stored_vector_of_no_length_under_cosine_shows_none_and_the_page_answers_on_the_cluster(
    edge_client: SearchClient, async_client: AsyncSearchClient, field: str
):
    """#681, PRD-D25 on the cluster, through `fetch_sync` and `fetch`: a cosine declaration over a field the mapping
    ranks by l2 or by the inner product, which takes a vector of no length: that row's distance is None, and the page
    answers with the other rows' distances. Catches a cosine of NaN in the script, which fails the whole search with
    a 400, and the score of no distance read as one."""
    for response in await edge_answers(field, 'cosine', edge_client, async_client):
        expected = {'q': near(0.0), 'z': None, 'o': near(reckoned('cosine', [0, 1, 0], EDGE_QUERY))}
        assert distances(response) == expected


@pytest.mark.skipif(ELASTIC, reason='#722: `mode: on_disk` is a mapping of OpenSearch')
def test_a_disk_based_field_takes_candidates_and_the_check_names_the_setting_on_opensearch(
    caplog: pytest.LogCaptureFixture,
):
    """PRD-D25, #722 on the cluster: over a field mapped `mode: on_disk`, `candidates` of `top_k` and of 10,000 are both
    answered with a full page, and with none set `check_vector_search_sync` returns True and names the setting once.
    Catches a bound the cluster does not share, and a mapping read under keys the cluster's answer does not have, which
    a recorded mapping cannot show."""
    disk = {'type': 'knn_vector', 'dimension': FAR_DIMENSIONS, 'space_type': 'cosinesimil', 'mode': 'on_disk'}
    query, documents = quantized_documents()
    caplog.set_level('INFO', logger='datatables_backend')
    with one_segment(QUANTIZED_INDEX, disk, documents) as client:
        for candidates in (FAR_TOP_K, 10_000):
            declared = VectorSearch('embedding', FAR_DIMENSIONS, top_k=FAR_TOP_K, candidates=candidates)
            table = SearchTable(
                QUANTIZED_INDEX, [IndexColumn('id', text='keyword')], unique_key='id', vector_search=declared
            )
            response = table.fetch_sync(request('id', order=[]), client, **nearest(query))
            assert len(full_page(response, len(documents))) == FAR_TOP_K
        assert far_table(QUANTIZED_INDEX).check_vector_search_sync(client) is True
    told = [record.getMessage() for record in caplog.records if 'candidates' in record.getMessage()]
    assert len(told) == 1, told
    assert QUANTIZED_INDEX in told[0]
