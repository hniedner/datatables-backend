"""Search by meaning on Oracle Database under a ``max_exact_rows`` the table sets (PRD-C21, #691): the draw an HNSW
index serves, whether a probe has an index and a unique key, and the check that there is an index. Everything else of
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
from sqlalchemy import literal
from sqlalchemy import literal_column
from sqlalchemy import select
from sqlalchemy import table
from sqlalchemy.sql import column as sql_column

from .oracle_vec import ALL_TAB_COLUMNS
from .oracle_vec import in_catalogue
from .oracle_vec import stored_name
from .running import dialect_of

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


_ALL_TABLES = _view('all_tables', 'owner', 'table_name')
_ALL_INDEXES = _view(
    'all_indexes',
    'owner',
    'index_name',
    'table_owner',
    'table_name',
    'uniqueness',
    'index_subtype',
    'status',
    'visibility',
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
#: Whether the catalogued column's object is a table, and no view, whose indexes the catalogue does not show
_IS_TABLE = exists().where(
    _ALL_TABLES.c.owner == ALL_TAB_COLUMNS.c.owner, _ALL_TABLES.c.table_name == ALL_TAB_COLUMNS.c.table_name
)


def _has_hnsw(column: ColumnElement[str]) -> ColumnElement[bool]:
    """Whether ``column`` of the catalogued column's table has an HNSW index a statement may take."""
    return exists().where(
        _ALL_INDEXES.c.table_owner == ALL_TAB_COLUMNS.c.owner,
        _ALL_INDEXES.c.table_name == ALL_TAB_COLUMNS.c.table_name,
        _ALL_INDEXES.c.index_subtype == 'INMEMORY_NEIGHBOR_GRAPH_HNSW',
        _ALL_INDEXES.c.status != 'UNUSABLE',  # a partitioned index shows N/A
        _ALL_INDEXES.c.visibility == 'VISIBLE',
        _ALL_IND_COLUMNS.c.index_owner == _ALL_INDEXES.c.owner,
        _ALL_IND_COLUMNS.c.index_name == _ALL_INDEXES.c.index_name,
        _ALL_IND_COLUMNS.c.column_name == column,
    )


def nearest_by_index(drawn: RowsSelect, rows: int) -> RowsSelect:
    """The ``rows`` rows of ``drawn``, a key and a distance each, nearest by the distance alone, by ``FETCH APPROX``:
    from the column's vector index where one of that distance is loaded, else exactly, with no error to tell. Ordered by
    the second value's place, as Oracle's SQLAlchemy dialect would write a named distance again and Oracle compute it
    twice. No condition stands beside it, not even that the vector is not NULL, as Oracle would then read every row; a
    NULL sorts last."""
    return drawn.order_by(literal_column('2')).suffix_with(f'FETCH APPROX FIRST {int(rows)} ROWS ONLY')


async def probe_serves(waits: Waits, key: Expr, vectors: Expr) -> bool:
    """Whether a probe of the stored column ``vectors`` can take an index and finds each row again by its stored
    ``key``, asked of the catalogue in one statement: the database's word, not the ``Table``'s. Without an index the
    probe would measure every row before the filter applies, one the filter leaves out for its length among them, which
    fails the request; Oracle builds no index over vectors of several lengths. False for a view."""
    dialect = dialect_of(waits.source, waits.table)
    indexed = _has_hnsw(literal(stored_name(cast('str', vectors.name), dialect), String()))
    return await _shown(waits, cast('Table', key.table), key, _IS_UNIQUE, indexed) == (True, True)


async def check_index(waits: Waits, declaration: VectorSearch, source: FromClause) -> bool:
    """``check_vector_search``'s finding of a ``max_exact_rows`` on a column without an HNSW index a statement may take,
    or over a view: one WARNING, and False. A source that is no ``Table`` is ``check_oracle``'s finding, and none
    here."""
    if not isinstance(source, Table):
        return True
    column = cast('Expr', source.columns[declaration.field])
    indexed, is_table = await _shown(
        waits, cast('Table', source), column, _has_hnsw(ALL_TAB_COLUMNS.c.column_name), _IS_TABLE
    )
    if indexed:
        return True
    log.warning(
        f'datatables_vector_search_check: max_exact_rows is set, and {_NO_INDEX if is_table else _A_VIEW}',
        declaration.field,
        extra={'vector_field': declaration.field},
    )
    return False


_NO_INDEX = (
    'Oracle shows no valid, visible HNSW index on the column %s: above max_exact_rows a request with a filter is '
    'answered exactly, and one without too, or by an IVF index, which misses more of the nearest rows. Create an HNSW '
    'index (CREATE VECTOR INDEX ... ORGANIZATION INMEMORY NEIGHBOR GRAPH DISTANCE ...) for the declared distance, or '
    "leave max_exact_rows unset. This check does not read an index's distance, nor whether it is loaded in the vector "
    "memory, which a restart of the instance can empty: read the draw's plan."
)
_A_VIEW = (
    'the column %s is read through a view, whose index is not checked: above max_exact_rows a request with a filter is '
    "answered exactly, and one without takes the index of the view's table where Oracle can."
)


async def _shown(waits: Waits, held: Table, column: Expr, *conditions: ColumnElement[bool]) -> tuple[bool, ...]:
    """Which of ``conditions`` hold of ``column`` of the table ``held`` as the catalogue shows it; none where it shows
    no such column."""
    found = await in_catalogue(waits, held, column, *(case((each, 1), else_=0) for each in conditions))
    return tuple(each == 1 for each in found or [0] * len(conditions))
