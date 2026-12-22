"""Search by meaning, what only DuckDB reads: its distance functions over a fixed-size array, the grouping of child
rows, and the declaration check (PRD-D25, PRD-D26, decision 034). DuckDB computes the three distances in its core, so
no extension is loaded; every answer is exact, as no index serves it."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING
from typing import cast
from typing import override

from sqlalchemy import Float
from sqlalchemy import bindparam
from sqlalchemy import cast as sql_cast
from sqlalchemy import func
from sqlalchemy import select
from sqlalchemy import table
from sqlalchemy import try_cast
from sqlalchemy.sql import column as sql_column
from sqlalchemy.sql.functions import Function
from sqlalchemy.types import UserDefinedType

from ..protocol import SchemaError

if TYPE_CHECKING:
    from collections.abc import Callable

    from sqlalchemy.sql import FromClause
    from sqlalchemy.sql.elements import ColumnElement

    from ..columns import Distance
    from ..columns import VectorSearch
    from .running import Waits
    from .stored import Expr
    from .stored import RowsSelect
    from .vector import Query

#: DuckDB's function of each distance: the inner product negated, as pgvector's ``<#>`` (decision 034)
_FUNCTIONS: dict[Distance, str] = {
    'cosine': 'array_cosine_distance',
    'l2': 'array_distance',
    'inner_product': 'array_negative_inner_product',
}
#: The bound parameter of a query vector, its values as one list
QUERY_LIST = 'dtb_query_vector'
#: What DuckDB cannot answer of a search by meaning (PRD-D25): pgvector's options, each with its message
NOT_ON_DUCKDB: tuple[tuple[Callable[[VectorSearch], bool], str], ...] = (
    (
        lambda declared: declared.extension_schema is not None,
        'extension_schema names the schema of pgvector, which DuckDB does not have: leave it unset there.',
    ),
    (
        lambda declared: declared.vector_type == 'halfvec',
        "vector_type='halfvec' is pgvector's half-precision type; DuckDB computes in FLOAT: declare "
        "vector_type='vector' (the default) there.",
    ),
)
#: A column type that holds vectors: a list or an array of FLOAT or DOUBLE, an array with its length
_VECTOR_TYPE = re.compile(r'(?:FLOAT|DOUBLE)\[(\d*)\]')
_COLUMNS = table(
    'columns',
    sql_column('table_catalog'),
    sql_column('table_schema'),
    sql_column('table_name'),
    sql_column('column_name'),
    sql_column('data_type'),
    schema='information_schema',
)


class _Floats(UserDefinedType[object]):
    """DuckDB's ``FLOAT[n]``, the fixed-size array its distance functions take, which the vector column (a list or an
    array of FLOAT or DOUBLE) and the query vector (bound as a list) are both cast to; without ``dimensions`` the list
    ``FLOAT[]``, whose ``list_count`` counts the values that are not NULL."""

    cache_ok: bool | None = True

    def __init__(self, dimensions: int | None = None) -> None:
        self.dimensions: int | None = dimensions

    @override
    def get_col_spec(self, **_: object) -> str:
        return f'FLOAT[{"" if self.dimensions is None else self.dimensions}]'


def distance(query: Query, vectors: Expr) -> ColumnElement[float]:
    """The distance of a row's vector, ``vectors``, to the query vector by DuckDB's function of the declared distance,
    both cast to ``FLOAT[dimensions]``, the query vector bound as one list (``QUERY_LIST``): a zero vector under
    cosine or a NaN element comes back NaN, which sorts after every number and before NULL, and the reader drops it
    (``exact.drawn_keys``). A cast of an array to its own type costs nothing (decision 034)."""
    declaration, floats = query
    fixed = _Floats(declaration.dimensions)
    bound = bindparam(QUERY_LIST, list(floats), type_=fixed)
    return Function(_FUNCTIONS[declaration.distance], sql_cast(vectors, fixed), sql_cast(bound, fixed), type_=Float())


def nearest_children(drawn: RowsSelect) -> RowsSelect:
    """Under child vectors (PRD-D26), ``drawn``'s keys ``k`` and distances ``d``, one for each child row, grouped to
    one per key, its least distance: ``min`` leaves NULL out and finds a number before NaN, which sorts above every
    number, so a row whose child rows have no number comes back NaN or NULL and is dropped when read."""
    children = drawn.subquery('dtb_children')
    return select(children.c.k, func.min(children.c.d).label('d')).group_by(children.c.k)


async def check_duckdb(waits: Waits, declaration: VectorSearch, source: FromClause) -> bool:
    """``check_vector_search`` on DuckDB (PRD-D25, decision 034): the vector column exists and is a list or an array
    of FLOAT or DOUBLE, an array of ``dimensions`` values, read from ``information_schema``; and no value is a list of
    another length, holds a NULL element or a number FLOAT cannot hold (a DOUBLE beyond its range), counted over the
    whole table, as such a value fails a request that keeps its row: ``TRY_CAST`` makes such a number NULL, which
    ``list_count`` leaves out. The message names no key."""
    _check_type(declaration, source, await _column_type(waits, declaration.field, source))
    column = source.columns[declaration.field]
    width = declaration.dimensions
    malformed = column.is_not(None) & (func.list_count(try_cast(column, _Floats())) != width)
    found = (await waits.execute(select(func.count()).select_from(source).where(malformed))).scalar_one()
    if found:
        raise SchemaError(
            f'vector_search on the column {declaration.field} cannot be answered: {found} rows hold a value that is no '
            f'vector of {width} dimensions (a list of another length, one with a NULL element, or a number FLOAT '
            'cannot hold). Such a value fails a request whose filters keep its row. Find them with WHERE '
            f'{declaration.field} IS NOT NULL AND list_count(TRY_CAST({declaration.field} AS FLOAT[])) <> {width}.'
        )
    return True


def _check_type(declaration: VectorSearch, source: FromClause, stored: str | None) -> None:
    """Raises ``SchemaError`` where ``source`` has no vector column (``stored`` None) or its type, ``stored``, is no
    list or array of FLOAT or DOUBLE of ``dimensions`` values, so every request with a query vector would fail."""
    if stored is None:
        raise SchemaError(
            f'the vector column {declaration.field} of {source} cannot be read: the table has no such column.'
        )
    vector_type = _VECTOR_TYPE.fullmatch(stored)
    if vector_type is None or vector_type[1] not in ('', str(declaration.dimensions)):
        raise SchemaError(
            f'vector_search on the column {declaration.field} cannot be answered: the column is {stored}, and a '
            f'vector of {declaration.dimensions} dimensions is a list or an array of FLOAT or DOUBLE (FLOAT[] or '
            f'FLOAT[{declaration.dimensions}]): store the vectors in such a column.'
        )


async def _column_type(waits: Waits, field: str, source: FromClause) -> str | None:
    """The type of ``source``'s column ``field`` as DuckDB writes it (``FLOAT[3]``, ``DOUBLE[]``), in its schema or
    the connection's, in the connection's database; None where it has no such column."""
    schema = cast('str | None', getattr(source, 'schema', None))
    named = cast('str', getattr(source, 'name', None))
    columns = _COLUMNS.c
    found = select(columns.data_type).where(
        columns.table_catalog == func.current_database(),
        columns.table_schema == (func.current_schema() if schema is None else schema),
        columns.table_name == named,
        columns.column_name == field,
    )
    return cast('str | None', (await waits.execute(found, beside=True)).scalar_one_or_none())
