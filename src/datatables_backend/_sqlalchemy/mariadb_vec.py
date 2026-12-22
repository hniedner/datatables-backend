"""Search by meaning, what only MariaDB reads: its distance functions over a ``VECTOR`` column, the query vector
bound as its JSON text, the filter of the hidden NaN, the first rows a draw takes, the grouping of child rows, and the
declaration check (PRD-D25, PRD-D26, PRD-C21, decision 037). Every answer is exact: no statement is one MariaDB's
vector index serves, as it can lose nearly every row under a filter, unnoticed (decision 036)."""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING
from typing import cast

from sqlalchemy import Float
from sqlalchemy import Integer
from sqlalchemy import String
from sqlalchemy import bindparam
from sqlalchemy import func
from sqlalchemy import literal_column
from sqlalchemy import or_
from sqlalchemy import select
from sqlalchemy import table
from sqlalchemy.sql import column as sql_column
from sqlalchemy.sql.functions import Function

from ..protocol import SchemaError
from .running import translated_schema
from .vector import table_names

if TYPE_CHECKING:
    from collections.abc import Callable

    from sqlalchemy.sql import FromClause
    from sqlalchemy.sql import Select
    from sqlalchemy.sql.elements import ColumnElement

    from ..columns import Distance
    from ..columns import VectorSearch
    from .running import Waits
    from .stored import Expr
    from .stored import RowsSelect
    from .vector import Query

#: MariaDB's function of each distance it has: no inner product (decision 037)
_FUNCTIONS: dict[Distance, str] = {'cosine': 'VEC_DISTANCE_COSINE', 'l2': 'VEC_DISTANCE_EUCLIDEAN'}
#: The bound parameter of a query vector, its values as one JSON array text, which ``VEC_FromText`` reads
QUERY_TEXT = 'dtb_query_vector'
#: What MariaDB cannot answer of a search by meaning (PRD-D25), each with its message: a distance it lacks and
#: pgvector's options, read from the declaration
NOT_ON_MARIADB: tuple[tuple[Callable[[VectorSearch], bool], str], ...] = (
    (
        lambda declared: declared.distance not in _FUNCTIONS,
        f"distance='inner_product' has no function in MariaDB, which computes {' and '.join(_FUNCTIONS)}: declare "
        "distance='cosine' or 'l2', or use PostgreSQL with pgvector.",
    ),
    (
        lambda declared: declared.extension_schema is not None,
        'extension_schema names the schema of pgvector, which MariaDB does not have: leave it unset there.',
    ),
    (
        lambda declared: declared.vector_type == 'halfvec',
        "vector_type='halfvec' is pgvector's half-precision type; MariaDB's VECTOR holds float32 values: declare "
        "vector_type='vector' (the default) there.",
    ),
)
#: A vector column's type as MariaDB's catalogue writes it, with its dimensions
_VECTOR_TYPE = re.compile(r'vector\((\d+)\)', re.IGNORECASE)
_COLUMNS = table(
    'columns',
    sql_column('table_schema', String()),
    sql_column('table_name', String()),
    sql_column('column_name', String()),
    sql_column('column_type', String()),
    schema='information_schema',
)
#: How MariaDB stores and compares a table's and a database's name: as written and in its case at 0, else in any case
_FOLDING = literal_column('@@lower_case_table_names', Integer())


def distance(query: Query, vectors: Expr) -> ColumnElement[float]:
    """The distance of a row's vector, ``vectors``, to the query vector by MariaDB's function of the declared distance,
    the query vector bound as one JSON array text through ``VEC_FromText``, the one form every driver CI runs binds
    (decision 037). A zero vector under cosine comes back as a NaN MariaDB sends as 0.0, which sorts before every
    number: only ``kept`` tells it."""
    declaration, floats = query
    bound = func.VEC_FromText(bindparam(QUERY_TEXT, json.dumps(list(floats)), type_=String()))
    return Function(_FUNCTIONS[declaration.distance], vectors, bound, type_=Float())


def usable(computed: ColumnElement[float]) -> ColumnElement[bool]:
    """Whether a distance on MariaDB is usable: ``d = d``, false for NULL and for the hidden NaN (decision 037)."""
    return computed == computed  # noqa: PLR0124  # SQL's d = d, the one test that is false for the hidden NaN


def kept(selected: RowsSelect) -> RowsSelect:
    """The rows of ``selected`` whose distance ``d`` is usable, read through a derived table filtered by ``d = d``
    (``usable``) before anything orders, groups, ranks or reads them: the hidden NaN, which MariaDB sends as 0.0 and
    sorts first, is false there, as NULL is, so no ``NULLS LAST``, which MariaDB lacks, is needed. MariaDB merges the
    derived table, and computes ``VEC_FromText`` once (decision 037)."""
    within = selected.subquery('dtb_kept')
    return cast('RowsSelect', within.select().where(usable(within.c.d)))


def nearest_first(drawn: RowsSelect, top_k: int) -> Select[object]:
    """The ``top_k`` nearest of ``drawn``'s keys ``k`` and distances ``d`` whose distance is usable (``kept``), ``ORDER
    BY d, k LIMIT top_k``."""
    usable_rows = kept(drawn)
    selected = usable_rows.selected_columns
    return cast('Select[object]', usable_rows.order_by(selected.d, selected.k).limit(top_k))


def nearest_children(drawn: RowsSelect) -> RowsSelect:
    """Under child vectors (PRD-D26), ``drawn``'s keys ``k`` and distances ``d``, one for each child row, those whose
    distance is usable (``kept``) grouped to one per key, its least: the hidden NaN never wins a ``MIN``, and a row
    with no usable child row takes no part."""
    children = kept(drawn).subquery('dtb_children')
    return select(children.c.k, func.min(children.c.d).label('d')).group_by(children.c.k)


async def check_mariadb(waits: Waits, declaration: VectorSearch, source: FromClause) -> bool:
    """``check_vector_search`` on MariaDB (PRD-D25, decision 037): the vector column, as the catalogue
    (``information_schema.COLUMNS``) describes it in the database a request reads (the declared schema under the
    connection's ``schema_translate_map``, else ``DATABASE()``), each name compared as ``lower_case_table_names``
    stores it, is a ``VECTOR`` of ``dimensions``. No value is counted: MariaDB refuses NaN, infinity and another length
    when it stores one. A source that is no ``Table`` is not checked: one WARNING, and False. The message names no
    key."""
    names = table_names(declaration, source)
    if names is None:
        return False
    column = cast('Expr', source.columns[declaration.field])
    schema = translated_schema(names[0], await waits.running(source))
    found = await waits.execute(_column_type((schema, names[1], cast('str', column.name))), beside=True)
    _check_type(declaration, source, found.scalar_one_or_none())
    return True


def _column_type(names: tuple[str | None, str, str]) -> Select[str]:
    """The statement of a column's type in the catalogue, ``names`` its database (None for ``DATABASE()``), its
    table's and its own name: a column's name in any case, as MariaDB compares it; a database's and a table's in any
    case where ``lower_case_table_names`` is 1 or 2 (the catalogue's collation), else in their own case too."""
    schema, table_name, name = names
    database: ColumnElement[str] = (
        func.database(type_=String()) if schema is None else bindparam('schema', schema, type_=String())
    )
    named = bindparam('table', table_name, type_=String())
    in_case = (func.binary(_COLUMNS.c.table_schema) == func.binary(database)) & (
        func.binary(_COLUMNS.c.table_name) == func.binary(named)
    )
    return select(_COLUMNS.c.column_type).where(
        _COLUMNS.c.table_schema == database,
        _COLUMNS.c.table_name == named,
        _COLUMNS.c.column_name == bindparam('column', name, type_=String()),
        or_(_FOLDING != 0, in_case),
    )


def _check_type(declaration: VectorSearch, source: FromClause, found: str | None) -> None:
    """Raises ``SchemaError`` where ``source`` has no vector column (``found`` None) or its type, ``found``, is no
    ``VECTOR`` of ``dimensions``: MariaDB gives every distance between vectors of two lengths as NULL, so each request
    would answer no row."""
    field, width = declaration.field, declaration.dimensions
    if found is None:
        raise SchemaError(
            f'the vector column {field} of {source} cannot be read: the table has no such column, or the connection '
            'finds no such table.'
        )
    vector_type = _VECTOR_TYPE.fullmatch(found)
    fix = f'store the vectors in a VECTOR({width}) column'
    if vector_type is None:
        raise SchemaError(
            f'vector_search on the column {field} cannot be answered: the column is {found}, and a vector of {width} '
            f'dimensions on MariaDB is a VECTOR({width}): {fix}.'
        )
    if vector_type[1] != str(width):
        raise SchemaError(
            f'vector_search on the column {field} cannot be answered: the column is {found}, of {vector_type[1]} '
            f'dimensions, and the declaration has {width}, so MariaDB gives every distance as NULL and a request '
            f'answers no row: declare dimensions={vector_type[1]}, or {fix}.'
        )
