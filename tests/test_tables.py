"""PRD-A12: every table answers a request through the same call, and its options are named alike on every table.

The signatures are read with ``inspect`` and the two Protocols are checked by the type checker: a table that loses or
retypes a parameter fails here before an application that serves either backend through one function does.
"""

from collections.abc import Mapping
import inspect
from inspect import Parameter
from typing import Any

from opensearchpy import AsyncOpenSearch
from opensearchpy import OpenSearch
import pytest
from sqlalchemy import ColumnElement
from sqlalchemy import Connection
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from datatables_backend import AsyncTable
from datatables_backend import DTParams
from datatables_backend import DTResponse
from datatables_backend import SyncTable
from datatables_backend.opensearch import SearchTable
from datatables_backend.sqlalchemy import SQLTable

TABLES = [SQLTable, SearchTable]

# The constructor options only one backend has, each with the reason. A new option that is not here must be on both.
DELIBERATE_DIFFERENCES = {'max_result_window': 'OpenSearch refuses a page past `index.max_result_window`'}


def conforming(sql: SQLTable, search: SearchTable):
    """Never called: basedpyright checks each assignment, a table with its own handle and scope types (SPEC-A12.3).
    Catches a table that loses its ``scope``, retypes its handle, or stops taking the handle by position."""
    sql_sync: SyncTable[Session | Connection, ColumnElement[bool]] = sql
    sql_async: AsyncTable[AsyncSession | AsyncConnection, ColumnElement[bool]] = sql
    search_sync: SyncTable[OpenSearch, Mapping[str, Any]] = search
    search_async: AsyncTable[AsyncOpenSearch, Mapping[str, Any]] = search
    return sql_sync, sql_async, search_sync, search_async


async def answer[H, S](table: AsyncTable[H, S], params: DTParams, handle: H, scope: S | None = None) -> DTResponse:
    """The function of docs/usage.md, "One endpoint for either backend"."""
    return await table.fetch(params, handle, scope=scope)


async def serves_either(
    sql: SQLTable, search: SearchTable, params: DTParams, session: AsyncSession, client: AsyncOpenSearch
) -> list[DTResponse]:
    """Never called: one function typed once answers both tables, each with its own handle and no cast (SPEC-A12.3)."""
    return [await answer(sql, params, session), await answer(search, params, client)]


def public_methods(table: type) -> set[str]:
    return {name for name, value in vars(table).items() if inspect.isfunction(value) and not name.startswith('_')}


def call_shape(table: type, method: str) -> list[tuple[object, Any]]:
    """The kind and default of each parameter of a method after ``self``, whatever the handle is named."""
    parameters = list(inspect.signature(getattr(table, method)).parameters.values())[1:]
    return [(parameter.kind, parameter.default) for parameter in parameters]


@pytest.mark.parametrize('table', TABLES)
def test_both_tables_have_the_same_public_methods(table: type):
    """SPEC-A12.1: a method one table offers and the other lacks cannot be called through the shared Protocols."""
    assert public_methods(table) == {'fetch', 'fetch_sync'}


@pytest.mark.parametrize('method', ['fetch', 'fetch_sync'])
@pytest.mark.parametrize('table', TABLES)
def test_a_table_takes_the_params_and_the_handle_by_position_and_the_scope_by_keyword(table: type, method: str):
    """SPEC-A12.1: ``fetch(params, handle, /, *, scope=None)`` on every table. The handle is named ``source`` on one and
    ``client`` on the other, so only its position is common: a caller who passes it by name does not serve both."""
    assert call_shape(table, method) == [
        (Parameter.POSITIONAL_ONLY, Parameter.empty),
        (Parameter.POSITIONAL_ONLY, Parameter.empty),
        (Parameter.KEYWORD_ONLY, None),
    ]
    assert list(inspect.signature(getattr(table, method)).parameters)[-1] == 'scope'


def constructor_options(table: type) -> dict[str, Any]:
    """The keyword-only constructor options with their defaults."""
    parameters = inspect.signature(table).parameters.values()
    return {parameter.name: parameter.default for parameter in parameters if parameter.kind is Parameter.KEYWORD_ONLY}


def test_a_constructor_option_has_the_same_name_and_default_on_both_tables_unless_it_is_listed():
    """SPEC-A12.2: an option that is not specific to one backend is named and defaulted alike on every table."""
    sql, search = (constructor_options(table) for table in TABLES)
    assert set(sql) ^ set(search) == set(DELIBERATE_DIFFERENCES)
    assert {name: sql[name] for name in sql.keys() & search.keys()} == {
        name: search[name] for name in sql.keys() & search.keys()
    }


def test_each_deliberate_difference_is_on_one_table_only():
    """SPEC-A12.2: the list is kept honest: an entry both tables came to have is no difference, and is removed."""
    sql, search = (constructor_options(table) for table in TABLES)
    assert set(DELIBERATE_DIFFERENCES) <= set(sql) ^ set(search)


@pytest.mark.parametrize('table', TABLES)
def test_a_table_is_built_from_two_positional_arguments(table: type):
    """SPEC-A12.2: the source (or index) and the columns come first, by position, on every table."""
    positional = [p for p in inspect.signature(table).parameters.values() if p.kind is not Parameter.KEYWORD_ONLY]
    assert len(positional) == 2
