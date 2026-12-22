"""Search by meaning on Oracle Database under a ``max_exact_rows`` the table sets (PRD-C21, #691): the draw an HNSW
index serves, whether the database holds a probe's key unique, and the check that there is an index. Everything else of
Oracle's is ``oracle_vec``'s."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING
from typing import cast

from sqlalchemy import String
from sqlalchemy import Table
from sqlalchemy import case
from sqlalchemy import exists
from sqlalchemy import func
from sqlalchemy import select
from sqlalchemy import table
from sqlalchemy.sql import column as sql_column

from .oracle_vec import ALL_TAB_COLUMNS
from .oracle_vec import in_catalogue

if TYPE_CHECKING:
    from sqlalchemy.sql import FromClause
    from sqlalchemy.sql.elements import ColumnElement
    from sqlalchemy.sql.expression import TableClause

    from ..columns import VectorSearch
    from .running import Waits
    from .stored import Expr
    from .stored import RowsSelect

log = logging.getLogger('datatables_backend')


def _view(name: str, *columns: str) -> TableClause:
    """A view of Oracle's catalogue, its ``columns`` texts."""
    return table(name, *(sql_column(each, String()) for each in columns))


_ALL_INDEXES = _view(
    'all_indexes', 'owner', 'index_name', 'table_owner', 'table_name', 'uniqueness', 'index_subtype', 'status'
)
_ALL_IND_COLUMNS = _view('all_ind_columns', 'index_owner', 'index_name', 'column_name')


#: Whether the database holds the catalogued column unique on its own and at every moment: by a unique index of that
#: column alone, which it checks at once. Oracle makes one for a primary key or a unique constraint, but not for a
#: deferrable one; a constraint over an index that is not unique is not seen, as the views of the constraints take
#: several times as long to read (decision 041). A partitioned index shows no status of its own (``N/A``)
_IS_UNIQUE = exists().where(
    _ALL_INDEXES.c.table_owner == ALL_TAB_COLUMNS.c.owner,
    _ALL_INDEXES.c.table_name == ALL_TAB_COLUMNS.c.table_name,
    _ALL_INDEXES.c.uniqueness == 'UNIQUE',
    _ALL_INDEXES.c.status != 'UNUSABLE',
    exists(
        select(func.count())
        .select_from(_ALL_IND_COLUMNS)
        .where(
            _ALL_IND_COLUMNS.c.index_owner == _ALL_INDEXES.c.owner,
            _ALL_IND_COLUMNS.c.index_name == _ALL_INDEXES.c.index_name,
        )
        .having(func.count() == 1, func.min(_ALL_IND_COLUMNS.c.column_name) == ALL_TAB_COLUMNS.c.column_name)
        .correlate_except(_ALL_IND_COLUMNS)
    ),
)
#: Whether the catalogued column has a valid HNSW index
_HAS_HNSW = exists().where(
    _ALL_INDEXES.c.table_owner == ALL_TAB_COLUMNS.c.owner,
    _ALL_INDEXES.c.table_name == ALL_TAB_COLUMNS.c.table_name,
    _ALL_INDEXES.c.index_subtype == 'INMEMORY_NEIGHBOR_GRAPH_HNSW',
    _ALL_INDEXES.c.status == 'VALID',
    _ALL_IND_COLUMNS.c.index_owner == _ALL_INDEXES.c.owner,
    _ALL_IND_COLUMNS.c.index_name == _ALL_INDEXES.c.index_name,
    _ALL_IND_COLUMNS.c.column_name == ALL_TAB_COLUMNS.c.column_name,
)


def nearest_by_index(drawn: RowsSelect, distance: ColumnElement[float], rows: int) -> RowsSelect:
    """The ``rows`` rows of ``drawn`` nearest by ``distance`` alone, by ``FETCH APPROX``: from the column's vector index
    where one of that distance is loaded, else exactly, with no error to tell. No condition stands beside it, not even
    that the vector is not NULL, as Oracle would filter while it walks the index; a NULL sorts last."""
    return drawn.order_by(distance).suffix_with(f'FETCH APPROX FIRST {int(rows)} ROWS ONLY')


async def holds_unique(waits: Waits, key: Expr) -> bool:
    """Whether the database holds the stored column ``key`` unique (``_IS_UNIQUE``), so that a probe finds each row
    again by it: the catalogue's word, not the ``Table``'s. False for a view, whose key no catalogue shows."""
    return await _is_true(waits, cast('Table', key.table), key, _IS_UNIQUE)


async def check_index(waits: Waits, declaration: VectorSearch, source: FromClause) -> bool:
    """``check_vector_search``'s finding of a ``max_exact_rows`` on a column without a valid HNSW index: one WARNING,
    and False. A source that is no ``Table`` is ``check_oracle``'s finding, and none here."""
    if not isinstance(source, Table):
        return True
    column = cast('Expr', source.columns[declaration.field])
    if await _is_true(waits, cast('Table', source), column, _HAS_HNSW):
        return True
    log.warning(
        'datatables_vector_search_check: max_exact_rows is set, and Oracle shows no valid HNSW index on the column '
        f'{declaration.field}: above max_exact_rows a request then costs an exact answer, and a filtered one up to '
        'twice that. Create one (CREATE VECTOR INDEX ... ORGANIZATION INMEMORY NEIGHBOR GRAPH DISTANCE ...) for the '
        'declared distance, or leave max_exact_rows unset. With an index, this check cannot see its distance, nor '
        "whether it is loaded in the vector memory, which a restart of the instance can empty: read the draw's plan.",
        extra={'vector_field': declaration.field},
    )
    return False


async def _is_true(waits: Waits, held: Table, column: Expr, condition: ColumnElement[bool]) -> bool:
    """Whether ``condition`` holds of ``column`` of the table ``held`` as the catalogue shows it; False where it shows
    no such column."""
    found = await in_catalogue(waits, held, column, case((condition, 1), else_=0))
    return found is not None and found[0] == 1
