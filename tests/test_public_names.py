"""The names a module offers: ``from module import *`` gives an adopter exactly the approved list, and no helper."""

import importlib

import pytest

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
        'SchemaError',
        'MalformedRequestError',  # renamed from MalformedRequest (N818; advisor + session agreed 2026-12-01)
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
    },
    'datatables_backend.sqlalchemy': {'SQLTable'},
    'datatables_backend.opensearch': {'SearchTable', 'IndexColumn', 'TextKind', 'NumberKind', 'partial_answer'},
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


def test_the_version_is_reachable_but_not_offered():
    package = importlib.import_module('datatables_backend')
    assert isinstance(package.__version__, str)
    assert '__version__' not in package.__all__
