"""#456: additions to the API that only add: one base for the library's own exceptions, and stores written with their own
parameter names.

``adopter_*`` functions are never called: basedpyright checks them, as it does ``conforming`` in ``test_tables.py``.
"""

from typing import TYPE_CHECKING

import pytest

import datatables_backend
from datatables_backend import Column
from datatables_backend import MalformedRequestError
from datatables_backend import PartialResultError
from datatables_backend import SchemaError
from datatables_backend import parse_request
from datatables_backend.sqlalchemy import SQLTable

from .conftest import people

if TYPE_CHECKING:
    from sqlalchemy import Table

    from datatables_backend import AsyncTotalStore
    from datatables_backend import TotalStore
    from datatables_backend.opensearch import SearchTable


@pytest.mark.parametrize(
    ('error', 'base'),
    [(MalformedRequestError, ValueError), (PartialResultError, RuntimeError), (SchemaError, RuntimeError)],
)
def test_each_library_exception_is_a_data_tables_error_and_keeps_its_builtin_base(
    error: type[Exception], base: type[Exception]
):
    """SPEC-A12.4: `except DataTablesError` lists one class however many the library adds, and an app's existing
    `except ValueError` or `except RuntimeError` still catches what it caught."""
    assert issubclass(error, datatables_backend.DataTablesError)
    assert issubclass(error, base)


def test_one_except_clause_catches_a_malformed_request():
    """SPEC-A12.4: a request the library refuses at parsing is caught by `except DataTablesError`, and still by
    `except ValueError`."""
    with pytest.raises(datatables_backend.DataTablesError) as raised:
        parse_request({'draw': 1, 'length': 'abc'})
    assert isinstance(raised.value, MalformedRequestError)
    assert isinstance(raised.value, ValueError)


def test_one_except_clause_catches_a_bad_table_declaration():
    """SPEC-A12.4: a declaration the source cannot honour is caught by `except DataTablesError`, and still by
    `except RuntimeError`."""
    with pytest.raises(datatables_backend.DataTablesError) as raised:
        SQLTable(people, [Column('id'), Column('nope')])
    assert isinstance(raised.value, SchemaError)
    assert isinstance(raised.value, RuntimeError)


class RenamedStore:
    """A store whose parameters are named as its author likes."""

    def get(self, k: str) -> int | None:
        return None

    def put(self, k: str, n: int) -> None:
        pass


class RenamedAsyncStore:
    async def get(self, k: str) -> int | None:
        return None

    async def put(self, k: str, n: int) -> None:
        pass


def adopter_stores(source: 'Table', search: 'type[SearchTable]'):
    """Never called (SPEC-C18.6): basedpyright checks that a store with `get(self, k)` and `put(self, k, n)` is a
    `TotalStore` (and `AsyncTotalStore`) and is accepted as `total_cache=`. The library calls both positionally, so
    the Protocol must not demand its own parameter names."""
    sync: TotalStore = RenamedStore()
    asynchronous: AsyncTotalStore = RenamedAsyncStore()
    return (
        sync,
        asynchronous,
        SQLTable(source, [Column('id')], total_cache=RenamedStore()),
        SQLTable(source, [Column('id')], total_cache=RenamedAsyncStore()),
        search('docs', [], total_cache=RenamedStore()),
        search('docs', [], total_cache=RenamedAsyncStore()),
    )
