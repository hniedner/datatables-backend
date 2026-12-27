"""The start-up check of a declaration against the index mapping, `check_mapping` and `check_mapping_sync` (PRD-D8,
#286), through a client that answers `field_caps` as OpenSearch does (decision 013)."""

import asyncio
from collections.abc import Mapping
from collections.abc import Sequence
import json
import logging
import re
from typing import Any
from typing import cast

from elastic_transport import ApiResponseMeta
from elastic_transport import ObjectApiResponse
from elasticsearch import AsyncElasticsearch
from elasticsearch import AuthorizationException as ElasticAuthorizationException
from elasticsearch import Elasticsearch
from opensearchpy import AsyncOpenSearch
from opensearchpy import OpenSearch
from opensearchpy.exceptions import AuthenticationException
from opensearchpy.exceptions import AuthorizationException
from opensearchpy.exceptions import ConnectionError as NoConnection
from opensearchpy.exceptions import NotFoundError
import pytest

from datatables_backend import Column
from datatables_backend import SchemaError
from datatables_backend.opensearch import IndexColumn
from datatables_backend.opensearch import SearchTable

from .conftest import elastic_answer
from .conftest import request


def caps(
    kind: str, *, aggregatable: bool = True, searchable: bool = True, indices: list[str] | None = None
) -> dict[str, Any]:
    """One type entry of a field in a `_field_caps` answer."""
    entry: dict[str, Any] = {'type': kind, 'searchable': searchable, 'aggregatable': aggregatable}
    if indices is not None:
        entry['indices'] = indices
    return {kind: entry}


#: The fields of `TABLE` as OpenSearch answers them (MEASURED, decision 013): a `text` field with a `keyword`
#: sub-field answers the sub-field as its own entry; a `text` field is not aggregatable
FITTING: dict[str, dict[str, Any]] = {
    'id': caps('keyword'),
    'title': caps('text', aggregatable=False),
    'title.keyword': caps('keyword'),
    'body': caps('text', aggregatable=False),
    'pages': caps('integer'),
    'created': caps('date'),
    'active': caps('boolean'),
    'meta.author': caps('keyword'),
}
COLUMNS: list[Column] = [
    IndexColumn('id', text='keyword'),
    Column('title'),
    IndexColumn('body', text='text'),
    IndexColumn('pages', type='number', number='integer'),
    Column('created', type='date'),
    Column('active', type='boolean'),
    IndexColumn('author', field='meta.author', text='keyword', orderable=False),
    Column('_id'),
]
TABLE = SearchTable('docs', COLUMNS, unique_key='id')
REFUSAL = AuthorizationException(
    403,
    'security_exception',
    {'error': {'type': 'security_exception', 'reason': 'no permissions for [indices:data/read/field_caps] and User '
               '[name=secret-user, backend_roles=[], requestedTenant=null]'}, 'status': 403},
)  # fmt: skip


class Mapped:
    """Answers `field_caps` with `fields` (or raises `error`) and keeps what it was asked."""

    def __init__(self, fields: Mapping[str, Any], *, error: Exception | None = None, indices: list[str] | None = None):
        self.fields = fields
        self.error = error
        self.indices = ['docs'] if indices is None else indices
        self.asked: list[tuple[str, list[str]]] = []

    def field_caps(self, *, index: str, params: Mapping[str, str]) -> Mapping[str, Any]:
        wanted = params['fields'].split(',')
        self.asked.append((index, wanted))
        if self.error is not None:
            raise self.error
        return {'indices': self.indices, 'fields': {name: self.fields[name] for name in wanted if name in self.fields}}


class AsyncMapped:
    """`Mapped` behind an async `field_caps`."""

    def __init__(self, fields: Mapping[str, Any], **options: Any):
        self.mapped = Mapped(fields, **options)

    async def field_caps(self, *, index: str, params: Mapping[str, str]) -> Mapping[str, Any]:
        return self.mapped.field_caps(index=index, params=params)


def conforming(sync: OpenSearch, asynchronous: AsyncOpenSearch):
    """Never called: basedpyright checks that opensearch-py's clients fit the check's client protocols, so that a
    protocol asking for a keyword the real `field_caps` does not declare fails here, not in an adopter's type check."""
    return TABLE.check_mapping_sync(sync), TABLE.check_mapping(asynchronous)


class ElasticMapped:
    """Answers `field_caps` as elasticsearch-py does: its signature declares `fields` and `include_unmapped` and no
    `params`, and its answer is an `ObjectApiResponse` whose headers name `product` (None: no such header)."""

    def __init__(
        self, fields: Mapping[str, Any], *, product: str | None = 'Elasticsearch', error: Exception | None = None
    ):
        self.fields = fields
        self.product = product
        self.error = error
        self.asked: list[tuple[str, object, object]] = []

    def field_caps(self, *, index: str, fields: Sequence[str], include_unmapped: bool) -> ObjectApiResponse[Any]:
        self.asked.append((index, fields, include_unmapped))
        if self.error is not None:
            raise self.error
        found = {name: self.fields[name] for name in fields if name in self.fields}
        return elastic_answer({'indices': ['docs'], 'fields': found}, product=self.product)


class AsyncElasticMapped:
    """`ElasticMapped` behind an async `field_caps`."""

    def __init__(self, fields: Mapping[str, Any], **options: Any):
        self.mapped = ElasticMapped(fields, **options)

    async def field_caps(self, *, index: str, fields: Sequence[str], include_unmapped: bool) -> ObjectApiResponse[Any]:
        return self.mapped.field_caps(index=index, fields=fields, include_unmapped=include_unmapped)


def conforming_elastic(sync: Elasticsearch, asynchronous: AsyncElasticsearch):
    """Never called: SPEC-L1.2, basedpyright checks that elasticsearch-py's clients fit the client types of the
    check and of both fetches, so that an adopter's type check accepts them."""
    params = request('id')
    return (
        TABLE.check_mapping_sync(sync),
        TABLE.check_mapping(asynchronous),
        TABLE.fetch_sync(params, sync),
        TABLE.fetch(params, asynchronous),
    )


def checked(fields: Mapping[str, Any], table: SearchTable = TABLE, **options: Any) -> bool:
    return table.check_mapping_sync(Mapped(fields, **options))


def mismatch(fields: Mapping[str, Any], table: SearchTable = TABLE, **options: Any) -> str:
    with pytest.raises(SchemaError) as raised:
        checked(fields, table, **options)
    return str(raised.value)


def test_a_fitting_declaration_is_checked_with_one_call_and_returns_true(caplog: pytest.LogCaptureFixture):
    """SPEC-D8.4: one `field_caps` call on the table's index asks for every declared field and the keyword sub-field
    of a `text+keyword` column, never for the document id; a fitting mapping returns True and logs nothing."""
    client = Mapped(FITTING)
    with caplog.at_level(logging.DEBUG, logger='datatables_backend'):
        assert TABLE.check_mapping_sync(client) is True
    assert [(index, sorted(fields)) for index, fields in client.asked] == [('docs', sorted(FITTING))]
    assert caplog.records == []


def test_the_async_check_answers_as_the_sync_one():
    """SPEC-D8.4: `check_mapping` awaits the async client's `field_caps` and judges its answer the same way."""
    assert asyncio.run(TABLE.check_mapping(AsyncMapped(FITTING))) is True
    with pytest.raises(SchemaError, match='"pages"'):
        asyncio.run(TABLE.check_mapping(AsyncMapped({**FITTING, 'pages': caps('long')})))
    assert asyncio.run(TABLE.check_mapping(AsyncMapped(FITTING, error=REFUSAL))) is False


@pytest.mark.parametrize(
    ('mapped', 'expected'),
    [
        # a plain Column on a keyword field: its `.keyword` lookup would find nothing (#264)
        pytest.param(
            {'title': caps('keyword'), 'title.keyword': None},
            r'"title".*keyword.*text="keyword"',
            id='plain-column-on-keyword',
        ),
        pytest.param(
            {'title.keyword': None}, r'"title".*no keyword sub-field.*text="text"', id='text-without-keyword-sub-field'
        ),
        pytest.param({'id': caps('text', aggregatable=False)}, r'"id".*text.*text="text"', id='keyword-on-text'),
        pytest.param({'body': caps('keyword')}, r'"body".*keyword.*text="keyword"', id='text-on-keyword'),
        pytest.param({'pages': caps('long')}, r'"pages".*long.*number="long"', id='wrong-number-kind'),
        pytest.param({'pages': caps('keyword')}, r'"pages".*keyword.*text="keyword"', id='number-on-keyword'),
        pytest.param({'created': caps('text', aggregatable=False)}, r'"created".*text.*text="text"', id='date-on-text'),
        pytest.param({'active': caps('keyword')}, r'"active".*keyword.*text="keyword"', id='boolean-on-keyword'),
        # #264's cases 3 and 4: a date and a boolean field declared as string columns
        pytest.param({'body': caps('date')}, r'"body".*date.*type="date"', id='string-on-date'),
        pytest.param({'body': caps('boolean')}, r'"body".*boolean.*type="boolean"', id='string-on-boolean'),
        pytest.param({'pages': None}, r'"pages".*not mapped.*Map the field', id='unmapped'),
        pytest.param(
            {'pages': caps('ip')}, r'"pages".*ip.*searchable=False, orderable=False', id='a-type-no-column-reads'
        ),
        pytest.param(
            {'id': caps('ip')},
            r'"id".*ip.*searchable=False, orderable=False and name another key',
            id='a-type-no-column-reads-on-the-key',
        ),
        pytest.param(  # `author` is declared orderable=False, so only searchable is left to declare
            {'meta.author': caps('ip')},
            r'"author".*ip.*Declare it searchable=False\.',
            id='a-type-no-column-reads-one-flag',
        ),
        pytest.param({'title.keyword': caps('long')}, r'"title".*no keyword sub-field', id='sub-field-of-another-type'),
        # SPEC-D8.7: a wildcard field is a keyword field to the declaration, so a text column on it is the mistake
        pytest.param({'body': caps('wildcard')}, r'"body".*wildcard.*text="keyword"', id='text-on-wildcard'),
        # SPEC-D8.8: a field that is not indexed finds nothing for a substring search (a `keyword` column, a `text`
        # column, and a `text+keyword` one through its field or its sub-field)
        pytest.param(
            {'meta.author': caps('keyword', searchable=False)},
            r'"author".*meta\.author.*not indexed.*searchable=False',
            id='keyword-not-indexed',
        ),
        pytest.param(
            {'body': caps('text', searchable=False, aggregatable=False)},
            r'"body".*not indexed.*searchable=False',
            id='text-not-indexed',
        ),
        pytest.param(
            {'title': caps('text', searchable=False, aggregatable=False)},
            r'"title".*title.*not indexed.*searchable=False',
            id='text-and-keyword-field-not-indexed',
        ),
        pytest.param(
            {'title.keyword': caps('keyword', searchable=False)},
            r'"title".*title\.keyword.*not indexed.*searchable=False',
            id='text-and-keyword-sub-field-not-indexed',
        ),
    ],
)
def test_a_field_whose_mapping_does_not_fit_its_column_is_a_schema_error_that_names_the_fix(
    mapped: dict[str, Any], expected: str
):
    """SPEC-D8.5, SPEC-D8.7, SPEC-D8.8: the message names the column, what its field is mapped as (or that it is not
    indexed) and the declaration that fits it."""
    fields = {name: entry for name, entry in {**FITTING, **mapped}.items() if entry is not None}
    assert re.search(expected, mismatch(fields), re.DOTALL)


@pytest.mark.parametrize(
    ('column', 'mapped'),
    [
        (IndexColumn('n', text='text'), {'n': caps('match_only_text', aggregatable=False)}),
        (IndexColumn('n', text='keyword'), {'n': caps('constant_keyword')}),
        (Column('n', type='date'), {'n': caps('date_nanos')}),
        (Column('n', type='number', searchable=False), {'n': caps('long')}),  # sorted by, with no kind
        # SPEC-D8.7: a wildcard field is read as keyword; it cannot be sorted by, so these columns are not orderable
        (IndexColumn('n', text='keyword', orderable=False), {'n': caps('wildcard')}),
        (Column('n', orderable=False), {'n': caps('text', aggregatable=False), 'n.keyword': caps('wildcard')}),
        (  # each index of a pattern maps the sub-field its own way, and each way is read as keyword
            Column('n', orderable=False),
            {
                'n': caps('text', aggregatable=False),
                'n.keyword': {
                    **caps('keyword', indices=['docs-1']),
                    **caps('constant_keyword', indices=['docs-2']),
                    **caps('wildcard', indices=['docs-3']),
                },
            },
        ),
        # SPEC-D8.8: a number, date or boolean field that is not indexed is still searched from its doc values
        (IndexColumn('n', type='number', number='integer'), {'n': caps('integer', searchable=False)}),
        (Column('n', type='date'), {'n': caps('date', searchable=False)}),
        (Column('n', type='boolean'), {'n': caps('boolean', searchable=False)}),
        # SPEC-D8.8: a column that is not searchable is not searched, so its field may be anything
        (IndexColumn('n', text='keyword', searchable=False), {'n': caps('keyword', searchable=False)}),
        (
            Column('n', type='number', searchable=False, orderable=False),
            {'n': caps('integer', searchable=False, aggregatable=False)},
        ),
    ],
    ids=[
        'match-only-text',
        'constant-keyword',
        'date-nanos',
        'number-without-a-kind',
        'wildcard-as-keyword',
        'wildcard-sub-field-as-keyword',
        'sub-field-of-every-keyword-type',
        'number-not-indexed',
        'date-not-indexed',
        'boolean-not-indexed',
        'string-not-indexed-and-not-searchable',
        'number-neither-and-not-searchable',
    ],
)
def test_each_mapping_type_a_declaration_reads_fits_it(column: Column, mapped: dict[str, Any]):
    """SPEC-D8.5, SPEC-D8.7, SPEC-D8.8: `match_only_text` is `text` without positions (the default of a logs mapping),
    `constant_keyword` a `keyword` with one value, `date_nanos` a date; a number column that no filter reaches takes
    no kind (PRD-D23), so any number type fits it. A `wildcard` field fits a keyword column that is not sorted by, an
    unindexed number, date or boolean field one that its doc values answer, and a column nobody searches any field."""
    table = SearchTable('docs', [IndexColumn('id', text='keyword'), column], unique_key='id')
    assert checked({'id': caps('keyword'), **mapped}, table) is True


def test_the_key_must_be_sortable_also_when_it_is_declared_neither_orderable_nor_searchable():
    """SPEC-D8.5: every order ends with the key's sort, so its field is checked whatever its flags; a column
    declared `orderable=False` outside the key is not. The advice names only the flags still to declare: none
    here, so only to name another key."""
    key = IndexColumn('id', text='keyword', orderable=False, searchable=False)
    table = SearchTable('docs', [key, IndexColumn('code', text='keyword', orderable=False)], unique_key='id')
    unsortable = caps('keyword', aggregatable=False)
    text = mismatch({'id': unsortable, 'code': caps('keyword')}, table)
    assert re.search(r'"id".*cannot be sorted.*\. Name another key, or map the field with doc values', text)
    assert 'orderable=False' not in text
    assert checked({'id': caps('keyword'), 'code': unsortable}, table) is True
    assert 'Name another key.' in mismatch({'id': caps('ip'), 'code': caps('keyword')}, table)


def test_a_type_conflict_across_indices_is_a_schema_error_that_names_each_type_and_index():
    """SPEC-D8.5: over an alias or a pattern a field mapped two ways gets one entry per type, each with its indices
    (MEASURED, decision 013); no declaration fits both."""
    conflict = {**caps('integer', indices=['docs-1']), **caps('long', indices=['docs-2'])}
    text = mismatch({**FITTING, 'pages': conflict}, indices=['docs-1', 'docs-2'])
    assert re.search(r'"pages".*integer.*docs-1.*long.*docs-2', text)


def test_a_field_unmapped_in_some_indices_only_fits():
    """SPEC-D8.5: a document of an index without the field just does not match, so a field mapped in some of the
    indices and `unmapped` in the others (MEASURED, decision 013) is no mistake."""
    partial = {**caps('integer', indices=['docs-1']), 'unmapped': {'type': 'unmapped', 'indices': ['docs-2']}}
    assert checked({**FITTING, 'pages': partial}, indices=['docs-1', 'docs-2']) is True


def test_a_key_some_indices_do_not_map_is_a_schema_error_naming_them():
    """SPEC-D8.11: the key's sort names no type for an index without its field, so the search fails on such an index
    (SPEC-O2.7); the check names the indices and the fix. A text+keyword key is sorted by its sub-field."""
    unmapped = {'type': 'unmapped', 'indices': ['docs-2', 'docs-3']}
    text = mismatch(
        {**FITTING, 'id': {**caps('keyword', indices=['docs-1']), 'unmapped': unmapped}},
        indices=['docs-1', 'docs-2', 'docs-3'],
    )
    assert re.search(r'"id" is the key, sorted by "id", which is not mapped in docs-2, docs-3.*index template', text)
    by_title = SearchTable('docs', COLUMNS, unique_key='title')
    sub = {**caps('keyword', indices=['docs-1']), 'unmapped': unmapped}
    text = mismatch({**FITTING, 'title.keyword': sub}, by_title, indices=['docs-1', 'docs-2', 'docs-3'])
    assert '"title" is the key, sorted by "title.keyword", which is not mapped in docs-2, docs-3' in text


def test_an_orderable_column_or_the_key_on_a_field_that_cannot_be_sorted_is_a_schema_error():
    """SPEC-D8.5: a field without doc values answers `aggregatable: false` (MEASURED, decision 013), and a sort on it
    fails the whole search; a column declared `orderable=False` and outside the key may be such a field. One that is not
    searched but may be ordered is checked too."""
    text = mismatch(
        {**FITTING, 'pages': caps('integer', aggregatable=False), 'id': caps('keyword', aggregatable=False)}
    )
    assert re.search(r'"id".*cannot be sorted.*Declare it orderable=False and name another key', text)
    assert re.search(r'"pages".*cannot be sorted.*Declare it orderable=False, or map', text)
    assert checked({**FITTING, 'meta.author': caps('keyword', aggregatable=False)}) is True
    ranked = SearchTable('docs', [*COLUMNS, Column('rank', type='number', searchable=False)], unique_key='id')
    text = mismatch({**FITTING, 'rank': caps('long', aggregatable=False)}, ranked)
    assert re.search(r'"rank".*cannot be sorted.*Declare it orderable=False', text)


@pytest.mark.parametrize(
    ('column', 'mapped', 'expected'),
    [
        pytest.param(
            IndexColumn('code', text='keyword'),
            {'code': caps('wildcard')},
            r'"code".*wildcard.*orderable=False',
            id='column',
        ),
        pytest.param(
            Column('code'),
            {'code': caps('text', aggregatable=False), 'code.keyword': caps('wildcard')},
            r'"code".*wildcard.*orderable=False',
            id='sub-field',
        ),
    ],
)
def test_an_orderable_column_on_a_wildcard_field_is_a_schema_error_even_when_it_is_aggregatable(
    column: Column, mapped: dict[str, Any], expected: str
):
    """SPEC-D8.7: OpenSearch 3.10.0 sorts a `wildcard` field descending in ascending order (SPEC-D8.9), so a column
    sorted by it would answer wrongly with no error; its `_field_caps` entry says `aggregatable: true`."""
    table = SearchTable('docs', [IndexColumn('id', text='keyword'), column], unique_key='id')
    text = mismatch({'id': caps('keyword'), **mapped}, table)
    assert re.search(expected, text, re.DOTALL)
    assert 'no column type reads' not in text  # the finding is the sort, not the type


def test_the_key_on_a_wildcard_field_is_a_schema_error_that_names_another_key():
    """SPEC-D8.7: every order ends with the key's sort, so a `wildcard` key is wrong even when it is aggregatable."""
    text = mismatch({**FITTING, 'id': caps('wildcard')})
    assert re.search(r'"id".*wildcard.*orderable=False and name another key', text, re.DOTALL)
    assert 'no column type reads' not in text  # the finding is the sort, not the type


@pytest.mark.parametrize(
    ('column', 'kind'),
    [
        (IndexColumn('n', type='number', number='integer', orderable=False), 'integer'),
        (Column('n', type='date', orderable=False), 'date'),
        (Column('n', type='boolean', orderable=False), 'boolean'),
    ],
    ids=['number', 'date', 'boolean'],
)
def test_a_searchable_column_on_a_field_with_neither_an_index_nor_doc_values_is_a_schema_error(
    column: Column, kind: str
):
    """SPEC-D8.8: a filter of a number, date or boolean column on a field that is neither indexed nor aggregatable
    fails the search (MEASURED, decision 013); the column is not sorted by, so only the filter is to find."""
    table = SearchTable('docs', [IndexColumn('id', text='keyword'), column], unique_key='id')
    text = mismatch({'id': caps('keyword'), 'n': caps(kind, searchable=False, aggregatable=False)}, table)
    assert '"n"' in text and 'not indexed' in text


def test_every_mismatch_is_listed_in_one_error():
    """SPEC-D8.5: the adopter fixes the declaration once, not one column per start-up."""
    text = mismatch({**FITTING, 'pages': caps('long'), 'active': caps('keyword'), 'created': caps('keyword')})
    assert all(f'"{name}"' in text for name in ('pages', 'active', 'created'))


def test_a_column_that_only_shows_its_field_is_not_checked():
    """SPEC-D8.5: a column that no filter, order or key reaches is read from `_source` alone, which any mapping (or
    none, as for an object stored with `enabled: false`) serves."""
    shown = SearchTable('docs', [*COLUMNS, Column('blob', searchable=False, orderable=False)], unique_key='id')
    client = Mapped(FITTING)
    assert shown.check_mapping_sync(client) is True
    assert 'blob' not in client.asked[0][1]


def test_an_index_pattern_that_matches_no_index_is_a_schema_error():
    """SPEC-D8.5: OpenSearch answers a pattern that matches nothing with no fields and no indices (MEASURED, decision
    013); that is no fitting mapping."""
    assert 'No index matches "docs"' in mismatch({}, indices=[])


def test_a_refused_privilege_returns_false_and_logs_once_what_to_grant(caplog: pytest.LogCaptureFixture):
    """SPEC-D8.6: a user without `indices:data/read/field_caps` (the `search` action group) gets a 403 (MEASURED,
    decision 013). Start-up does not fail: the check returns False and logs one warning on the library's logger that
    names the index and the privilege, never the server's reason, which holds the user name. The table still
    answers from the declaration."""
    with caplog.at_level(logging.DEBUG, logger='datatables_backend'):
        assert checked(FITTING, error=REFUSAL) is False
    [record] = caplog.records
    assert (record.name, record.levelno) == ('datatables_backend', logging.WARNING)
    assert 'datatables_mapping_not_checked' in record.getMessage()
    assert '"docs"' in record.getMessage()
    assert re.search(r'indices:data/read/field_caps\b', record.getMessage())  # the name a role is granted
    assert 'secret-user' not in record.getMessage()
    assert 'refused (403)' in record.getMessage()
    assert 'may not reach that index' in record.getMessage()
    assert record.exc_info is None
    assert record.__dict__['index'] == 'docs'
    assert 'secret-user' not in repr(vars(record))


def test_a_refusal_an_apps_own_client_raises_names_opensearchs_privilege(caplog: pytest.LogCaptureFixture):
    """SPEC-D8.6, SPEC-L1.8: any error whose `status_code` is 403 is a refusal, an app's own wrapper's too; only
    elasticsearch-py's names Elasticsearch's privilege. Catches the error of another module taken for
    elasticsearch-py's, which would send the adopter after a privilege OpenSearch does not have."""

    class DeniedError(Exception):
        status_code = 403

    DeniedError.__module__ = 'app.search'
    assert checked(FITTING, error=DeniedError()) is False
    [record] = caplog.records
    assert 'indices:data/read/field_caps' in record.getMessage()
    assert 'view_index_metadata' not in record.getMessage()


def test_columns_read_from_an_apps_settings_are_checked_as_the_same_columns_written_in_code():
    """SPEC-D8.5, SPEC-D8.8: the types and kinds of columns kept in a settings file are texts equal to the library's and
    not the same objects. A fitting mapping passes, and a string column without its keyword sub-field, or not indexed,
    is told. Catches a type or a kind compared by identity: a keyword column refused on a keyword field, and a string
    column let through as if it were a number."""
    settings = [{'name': 'id', 'type': 'string', 'text': 'keyword'}, {'name': 'title', 'type': 'string'}]
    columns = [IndexColumn(**column) for column in json.loads(json.dumps(settings))]
    table = SearchTable('docs', columns, unique_key='id')
    fields = {name: FITTING[name] for name in ('id', 'title', 'title.keyword')}
    assert checked(fields, table) is True
    assert 'no keyword sub-field' in mismatch({name: fields[name] for name in ('id', 'title')}, table)
    assert 'not indexed' in mismatch({**fields, 'id': caps('keyword', searchable=False)}, table)


@pytest.mark.parametrize(
    'error',
    [
        NotFoundError(404, 'index_not_found_exception', {'status': 404}),
        NoConnection('N/A', 'refused', Exception('refused')),
        AuthenticationException(401, 'security_exception', {'status': 401}),
    ],
    ids=['missing-index', 'no-connection', 'not-authenticated'],
)
def test_any_other_failure_of_the_check_raises_as_it_comes(error: Exception):
    """SPEC-D8.6: only a refused privilege means "could not check"; a missing index, a cluster out of reach or a user
    the cluster does not know would otherwise be reported as a declaration that fits."""
    with pytest.raises(type(error)):
        checked(FITTING, error=error)


@pytest.mark.parametrize(
    'mapped',
    [caps('wildcard'), caps('keyword', aggregatable=False)],
    ids=['wildcard', 'no-doc-values'],
)
def test_an_option_list_on_a_wildcard_field_or_one_without_doc_values_is_a_schema_error(mapped: dict[str, Any]):
    """SPEC-D8.10: a `terms` aggregation on a `wildcard` field returns wrong buckets (OpenSearch issue 22992) and one on
    a field without doc values fails the search, so the list would be wrong or the table would fail on SearchPanes'
    first request. The same column without `options` is no finding (the field is not sorted by): the report is for
    the list, not the field."""
    listed = IndexColumn('code', text='keyword', orderable=False, options=True)
    table = SearchTable('docs', [IndexColumn('id', text='keyword'), listed], unique_key='id')
    text = mismatch({'id': caps('keyword'), 'code': mapped}, table)
    assert re.search(r'"code".*option', text, re.DOTALL)
    plain = SearchTable(
        'docs',
        [IndexColumn('id', text='keyword'), IndexColumn('code', text='keyword', orderable=False)],
        unique_key='id',
    )
    assert checked({'id': caps('keyword'), 'code': mapped}, plain) is True


def test_an_option_list_on_a_text_column_reads_its_keyword_sub_field():
    """SPEC-D8.10: a `text+keyword` column, the default, lists its `.keyword` sub-field. Checking the analysed text field
    instead, which is never aggregatable, would refuse every such column at start-up; checking neither would miss a
    `wildcard` sub-field."""
    table = SearchTable(
        'docs',
        [IndexColumn('id', text='keyword'), IndexColumn('title', orderable=False, options=True)],
        unique_key='id',
    )
    fitting = {'id': caps('keyword'), 'title': caps('text', aggregatable=False), 'title.keyword': caps('keyword')}
    assert checked(fitting, table) is True
    text = mismatch({**fitting, 'title.keyword': caps('wildcard')}, table)
    assert re.search(r'"title".*option', text, re.DOTALL)


def test_a_client_whose_field_caps_declares_fields_is_asked_with_a_list_and_read_from_its_body():
    """SPEC-L1.2: elasticsearch-py's `field_caps` takes `fields` and `include_unmapped` and has no `params`, so asked
    as opensearch-py is, the check fails with a TypeError before it starts. It is asked for the fields of `SPEC-D8.4`
    as a list, with `include_unmapped=True`, and its answer object is judged by its `body`: a fitting mapping returns
    True and one that does not fit raises, so an answer taken for fitting without being read is caught. `Mapped`, which
    declares `params`, is asked through `params` as before by every other test here."""
    client = ElasticMapped(FITTING)
    assert TABLE.check_mapping_sync(client) is True
    [(index, fields, include_unmapped)] = client.asked
    assert (index, include_unmapped) == ('docs', True)
    assert isinstance(fields, list)
    assert sorted(cast('list[str]', fields)) == sorted(FITTING)
    with pytest.raises(SchemaError, match='"pages"'):
        TABLE.check_mapping_sync(ElasticMapped({**FITTING, 'pages': caps('long')}))


def test_the_async_check_asks_a_client_whose_field_caps_declares_fields_the_same_way():
    """SPEC-L1.2 through `check_mapping`, which makes its own call."""
    client = AsyncElasticMapped(FITTING)
    assert asyncio.run(TABLE.check_mapping(client)) is True
    [(_, fields, include_unmapped)] = client.mapped.asked
    assert (sorted(cast('list[str]', fields)), include_unmapped) == (sorted(FITTING), True)
    with pytest.raises(SchemaError, match='"pages"'):
        asyncio.run(TABLE.check_mapping(AsyncElasticMapped({**FITTING, 'pages': caps('long')})))


@pytest.mark.parametrize(
    ('columns', 'mapped'),
    [
        pytest.param([IndexColumn('code', text='keyword')], {'code': caps('wildcard')}, id='column'),
        pytest.param(
            [Column('code')],
            {'code': caps('text', aggregatable=False), 'code.keyword': caps('wildcard')},
            id='sub-field',
        ),
        pytest.param([], {'id': caps('wildcard')}, id='key'),
    ],
)
def test_elasticsearch_sorts_a_wildcard_field_right_so_it_fits_an_orderable_column_and_the_key(
    columns: list[Column], mapped: dict[str, Any]
):
    """SPEC-L1.3: an answer whose headers say `x-elastic-product: Elasticsearch` comes from a server that sorts a
    `wildcard` field right both ways (MEASURED on 9.5.7 and 8.19.26), so the column sorted by it, and the key, fit;
    the same answer without that header raises as `SPEC-D8.7` says, as OpenSearch sorts it wrongly. Catches the
    header ignored either way: Elasticsearch's tables refused at start-up, or OpenSearch's wrong order let through."""
    table = SearchTable('docs', [IndexColumn('id', text='keyword'), *columns], unique_key='id')
    fields = {'id': caps('keyword'), **mapped}
    received = bytes(
        'Elasticsearch', 'ascii'
    ).decode()  # a header's text as read from the network, no constant of the code
    assert table.check_mapping_sync(ElasticMapped(fields, product=received)) is True
    assert asyncio.run(table.check_mapping(AsyncElasticMapped(fields))) is True  # its own call, its own answer
    with pytest.raises(SchemaError, match='wildcard'):
        table.check_mapping_sync(ElasticMapped(fields, product=None))


@pytest.mark.parametrize('by_setting', [False, True], ids=['imported', 'imported-by-a-name-from-settings'])
def test_elasticsearchs_refusal_of_the_privilege_returns_false_through_both_checks(
    by_setting: bool, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    """SPEC-L1.2 with `SPEC-D8.6`, SPEC-L1.8: elasticsearch-py's 403 is its own `AuthorizationException`, whose status
    lives in its `meta`; read as no 403, a user without the privilege would fail at start-up instead of being warned.
    The warning names what Elasticsearch grants, the index privilege `view_index_metadata` or `read`, not OpenSearch's
    action name, which no Elasticsearch role holds. The refusal carries no `x-elastic-product` header, as a real one
    does not (MEASURED 2026-12-17 on 9.5.7 with security on), so the client's error, not the header, decides; also where
    the app imported the package by a text of its settings, which Python keeps as the module of the error's class."""
    if by_setting:
        monkeypatch.setattr(ElasticAuthorizationException, '__module__', json.loads('"elasticsearch"'))
    meta = elastic_answer({}, product=None).meta
    refusal = ElasticAuthorizationException(
        'security_exception', ApiResponseMeta(403, '1.1', meta.headers, 0.0, meta.node), {'status': 403}
    )
    assert TABLE.check_mapping_sync(ElasticMapped(FITTING, error=refusal)) is False
    assert asyncio.run(TABLE.check_mapping(AsyncElasticMapped(FITTING, error=refusal))) is False
    assert [record.getMessage().split(':')[0] for record in caplog.records] == ['datatables_mapping_not_checked'] * 2
    for record in caplog.records:
        assert re.search(r'view_index_metadata\b', record.getMessage())
        assert 'indices:data/read/field_caps' not in record.getMessage()
        assert record.__dict__['privilege'] == 'view_index_metadata or read'


def test_an_option_list_on_a_wildcard_field_is_a_schema_error_on_elasticsearch_too():
    """SPEC-L1.3: the header lifts only the sort finding; a `terms` aggregation on a `wildcard` field is still
    reported for a column declared `options=True` (`SPEC-D8.10`). The column is not sorted by, so the list is the
    only finding there is: catches a header that lifts every `wildcard` finding."""
    listed = IndexColumn('code', text='keyword', orderable=False, options=True)
    table = SearchTable('docs', [IndexColumn('id', text='keyword'), listed], unique_key='id')
    with pytest.raises(SchemaError, match=r'(?s)"code".*option'):
        table.check_mapping_sync(ElasticMapped({'id': caps('keyword'), 'code': caps('wildcard')}))
