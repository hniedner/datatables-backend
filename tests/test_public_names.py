"""The names a module offers: ``from module import *`` gives an adopter exactly the approved list, and no helper."""

import importlib
from importlib.metadata import version
import logging
from pkgutil import walk_packages

import pytest

import datatables_backend
from datatables_backend import FullTextSearch
from datatables_backend import RowHooks
from datatables_backend import VectorSearch

APPROVED = {
    'datatables_backend': {
        'Column',
        'DTParams',
        'DTResponse',
        'parse_request',
        'RowHooks',
        'TotalCache',
        'TotalStore',
        'AsyncTotalStore',
        'SyncTable',  # owner-approved on #245
        'AsyncTable',
        'DataTablesError',  # #456: the base of the three below
        'SchemaError',
        'MalformedRequestError',  # renamed from MalformedRequest (N818)
        'PartialResultError',
        'ColumnType',
        'DTColumn',
        'DTOrder',
        'Search',
        'BuilderCriterion',  # #358, renamed from SearchCriterion
        'BuilderGroup',
        'FixedSearch',  # #358: each is reachable from a field of DTParams
        'GroupedSearch',
        'ColumnControl',
        'ColumnControlSearch',
        'PaneModes',
        'Condition',
        'ErrorCode',
        'MAX_PAGE_LENGTH',
        'USER_ERROR_CODES',  # owner-approved on #298
        'PaneLists',  # owner-approved on #340 (PRD-R8)
        'PaneOption',
        'OptionsCache',  # PRD-C19 (#341)
        'ListOption',  # owner-approved on #343
        'BuilderLists',
        'VectorSearch',  # #569 (PRD-D25)
        'FullTextSearch',  # #580 (PRD-F50)
    },
    'datatables_backend.sqlalchemy': {
        'SQLTable',
        'SyncSource',  # #456: the handle types
        'AsyncSource',
        'ChildVectors',  # #579 (PRD-D26)
        'ChildText',  # #643 (PRD-F50)
    },
    'datatables_backend.mongodb': {'MongoTable'},  # #459
    'datatables_backend.django': {'DjangoTable'},  # #442
    'datatables_backend.opensearch': {
        'SearchTable',
        'IndexColumn',
        'TextKind',
        'NumberKind',
        'partial_answer',
        'SearchClient',  # #456: the handle types
        'AsyncSearchClient',
        'MappingClient',
        'AsyncMappingClient',
        'VectorMappingClient',  # #577 (PRD-D25): the clients of check_vector_search
        'AsyncVectorMappingClient',
        'NestedVectors',  # #681 (PRD-D26)
    },
    'datatables_backend.elasticsearch': {
        'SearchTable',
        'IndexColumn',
        'TextKind',
        'NumberKind',
        'partial_answer',
        'SearchClient',
        'AsyncSearchClient',
        'MappingClient',
        'AsyncMappingClient',
        'VectorMappingClient',  # #577 (PRD-D25): the clients of check_vector_search
        'AsyncVectorMappingClient',
        'NestedVectors',  # #681 (PRD-D26)
    },
    'datatables_backend.fastapi': {
        'DataTablesParams',
        'parse_datatables_request',
        'datatables_request_parser',
        'DATATABLES_OPENAPI_RESPONSES',  # owner-approved on #295
        'DATATABLES_OPENAPI_REQUEST',
    },
}


@pytest.mark.parametrize('module', APPROVED)
def test_a_module_offers_exactly_its_approved_names(module: str):
    """A name added or dropped by accident is a change to the public API that nobody decided."""
    assert set(importlib.import_module(module).__all__) == APPROVED[module]


@pytest.mark.parametrize('module', APPROVED)
def test_every_offered_name_exists(module: str):
    """A name in ``__all__`` that the module lacks breaks ``from module import *`` for every adopter."""
    namespace: dict[str, object] = {}
    exec(f'from {module} import *', namespace)  # noqa: S102
    assert set(namespace) - {'__builtins__'} == APPROVED[module]


def test_the_elasticsearch_module_offers_the_opensearch_modules_own_objects():
    """SPEC-L1.5: an adopter of Elasticsearch imports from `datatables_backend.elasticsearch` and gets the very objects
    of the OpenSearch backend; a copy or a subclass would be a second backend to keep in step, and an `isinstance`
    check against one module's class would refuse the other's."""
    elastic = importlib.import_module('datatables_backend.elasticsearch')
    opensearch = importlib.import_module('datatables_backend.opensearch')
    for name in APPROVED['datatables_backend.opensearch']:
        assert getattr(elastic, name) is getattr(opensearch, name), name


def test_the_version_is_reachable_but_not_offered():
    package = importlib.import_module('datatables_backend')
    assert package.__version__ == version('datatables-backend')
    assert '__version__' not in package.__all__


def built_tables() -> list[object]:
    """One table of each backend, built from the smallest declaration each takes."""
    from sqlalchemy import Column as SQLColumn
    from sqlalchemy import Integer
    from sqlalchemy import MetaData
    from sqlalchemy import Table

    from datatables_backend import Column
    from datatables_backend.mongodb import MongoTable
    from datatables_backend.opensearch import SearchTable
    from datatables_backend.sqlalchemy import SQLTable

    rows = Table('rows', MetaData(), SQLColumn('id', Integer, primary_key=True))
    return [
        SQLTable(rows, [Column('id')]),
        SearchTable('docs', [Column('id')], unique_key='id'),
        MongoTable('docs', [Column('id')]),
    ]


@pytest.mark.parametrize('table', built_tables(), ids=['sql', 'opensearch', 'mongodb'])
def test_a_built_table_offers_no_attribute(table: object):
    """The tables' API is the constructor and the methods: an attribute with a public name would be one more name 1.x
    keeps, and assigning it would skip the constructor's checks."""
    assert [name for name in vars(table) if not name.startswith('_')] == []


def test_every_line_is_logged_under_the_packages_name(django_configured: None):
    """``docs/usage.md`` tells an app to listen to the logger ``datatables_backend``. Catches a module whose WARNINGs,
    as of a key shown as it is stored, go to another one that nobody listens to."""
    names = [each.name for each in walk_packages(datatables_backend.__path__, 'datatables_backend.')]
    loggers = {name: getattr(importlib.import_module(name), 'log', None) for name in names}
    told = {name: each.name for name, each in loggers.items() if isinstance(each, logging.Logger)}
    assert 'datatables_backend._django.declaration' in told
    assert set(told.values()) == {'datatables_backend'}, told


def test_the_options_cache_offers_only_its_api():
    """``OptionsCache``'s API is the constructor, ``clear``, ``ttl`` and ``max_values``; how the tables read and keep a
    list is theirs to change."""
    from datatables_backend import OptionsCache

    cache = OptionsCache()
    public = {name for name in [*vars(OptionsCache), *vars(cache)] if not name.startswith('_')}
    assert public == {'clear', 'ttl', 'max_values'}


def test_row_hooks_are_given_by_keyword():
    """A hook given by position would make the order of ``RowHooks``' fields part of the API, so that a new hook could
    only be added last."""
    with pytest.raises(TypeError):
        RowHooks(*[lambda row: row])  # unpacked, so the type checker lets the refused call through


@pytest.mark.parametrize(
    ('declaration', 'field', 'value'),
    [
        pytest.param(VectorSearch('embedding', 3), 'top_k', 0, id='VectorSearch'),
        pytest.param(FullTextSearch(lambda text: {'match': {'body': text}}), 'top_k', 0, id='FullTextSearch'),
        pytest.param(RowHooks(), 'shape', 'no function', id='RowHooks'),
    ],
)
def test_a_declaration_cannot_be_changed_once_it_is_built(declaration: object, field: str, value: object):
    """A declaration is checked when it is built and a table keeps the object it is given, so assigning to one would
    change every request of a running table and skip the checks (`top_k` 0 is refused by the constructor)."""
    before = getattr(declaration, field)
    with pytest.raises(AttributeError):
        setattr(declaration, field, value)
    assert getattr(declaration, field) == before
