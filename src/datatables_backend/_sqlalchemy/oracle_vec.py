"""Search by meaning, what only Oracle Database reads: its distance over a ``VECTOR`` column, the query vector bound
natively, the first rows a draw takes, the keys a page binds, the grouping of child rows, and the declaration check
(PRD-D25, PRD-D26, PRD-C21, decision 035). Every answer is exact: no statement can be served by a vector index."""

from __future__ import annotations

from array import array
import logging
import re
from typing import TYPE_CHECKING
from typing import cast

from sqlalchemy import Float
from sqlalchemy import String
from sqlalchemy import Table
from sqlalchemy import and_
from sqlalchemy import bindparam
from sqlalchemy import case
from sqlalchemy import func
from sqlalchemy import literal
from sqlalchemy import literal_column
from sqlalchemy import or_
from sqlalchemy import select
from sqlalchemy import table
from sqlalchemy.sql import column as sql_column
from sqlalchemy.sql.functions import Function
from sqlalchemy.types import NullType

from ..protocol import SchemaError
from .running import dialect_of
from .running import translated_schema

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Sequence

    from sqlalchemy.engine import Dialect
    from sqlalchemy.sql import FromClause
    from sqlalchemy.sql import Select
    from sqlalchemy.sql.elements import ColumnElement

    from ..columns import Distance
    from ..columns import VectorSearch
    from .running import Waits
    from .stored import Expr
    from .stored import RowsSelect
    from .vector import Query

log = logging.getLogger('datatables_backend')

#: Oracle's metric of each distance: its DOT is the inner product negated, as pgvector's ``<#>`` (decision 035)
_METRICS: dict[Distance, str] = {'cosine': 'COSINE', 'l2': 'EUCLIDEAN', 'inner_product': 'DOT'}
#: The bound parameter of a query vector, its float32 values as one ``array('f')``
QUERY_VECTOR = 'dtb_query_vector'
#: The most values Oracle takes in one ``IN`` list (ORA-01795)
_MOST_LISTED = 1000
#: What Oracle cannot answer of a search by meaning (PRD-D25): pgvector's options, each with its message
NOT_ON_ORACLE: tuple[tuple[Callable[[VectorSearch], bool], str], ...] = (
    (
        lambda declared: declared.extension_schema is not None,
        'extension_schema names the schema of pgvector, which Oracle does not have: leave it unset there.',
    ),
    (
        lambda declared: declared.vector_type == 'halfvec',
        "vector_type='halfvec' is pgvector's half-precision type; Oracle computes over FLOAT32 vectors: declare "
        "vector_type='vector' (the default) there.",
    ),
)
#: The drivers Oracle's search by meaning does not run on, each with its message (decision 035)
REFUSED_DRIVERS: dict[str, str] = {
    'cx_oracle': (
        "SQLAlchemy's cx_Oracle dialect binds no query vector as an Oracle VECTOR: connect through python-oracledb "
        '(oracle+oracledb://, and oracle+oracledb_async:// for fetch).'
    ),
}
#: Oracle's description of a vector column (``ALL_TAB_COLUMNS.VECTOR_INFO``): its dimensions, its format, each ``*``
#: where the column is flexible in it, and its storage
_VECTOR_INFO = re.compile(r'VECTOR\((\*|\d+),(\*|\w+),(\w+)\)')
_ALL_TAB_COLUMNS = table(
    'all_tab_columns',
    sql_column('owner', String()),
    sql_column('table_name', String()),
    sql_column('column_name', String()),
    sql_column('data_type', String()),
    sql_column('vector_info', String()),
)
_ALL_SYNONYMS = table(
    'all_synonyms',
    sql_column('owner', String()),
    sql_column('synonym_name', String()),
    sql_column('table_owner', String()),
    sql_column('table_name', String()),
    sql_column('db_link', String()),
)
#: The most synonyms the check follows from a table's name to its table: a chain is rare, and a loop ends there
_MOST_SYNONYMS = 8
#: The schema a name without one resolves in
_CURRENT_SCHEMA = func.sys_context('USERENV', 'CURRENT_SCHEMA', type_=String())


def distance(query: Query, vectors: Expr) -> ColumnElement[float]:
    """The distance of a row's vector, ``vectors``, to the query vector by ``VECTOR_DISTANCE`` under the declared
    distance's metric, the query vector bound as its float32 values, one ``array('f')``, which python-oracledb sends as
    a VECTOR: a type that passes it through untouched (``NullType``) whatever the column is declared, as a text over
    32,767 bytes fails (ORA-01460, decision 035). A zero vector under cosine comes back NaN, which Oracle sorts after
    every number and before NULL, and the reader drops it (``exact.drawn_keys``)."""
    declaration, floats = query
    bound = bindparam(QUERY_VECTOR, array('f', floats), type_=NullType())
    metric = literal_column(_METRICS[declaration.distance], String())
    return Function('VECTOR_DISTANCE', vectors, bound, metric, type_=Float())


def usable(computed: ColumnElement[float]) -> ColumnElement[bool]:
    """Whether a distance on Oracle is usable: neither NaN (a zero vector under cosine) nor NULL."""
    return and_(computed.is_not(literal_column('NAN')), computed.is_not(None))


def nearest_first(drawn: RowsSelect, top_k: int) -> Select[object]:
    """The ``top_k`` nearest of ``drawn``'s keys ``k`` and distances ``d``, ``ORDER BY d NULLS LAST, k``, by ``FETCH
    EXACT``: Oracle serves a plain ``FETCH FIRST`` ordered by a distance alone from a vector index, approximate, and an
    exact one never. The order reads ``drawn`` as a subquery, since Oracle's SQLAlchemy dialect writes the distance
    again in an ``ORDER BY`` of the same query, which computes it twice a row: 500 ms against 340 ms at 200,000 rows
    of 768 dimensions (decision 035)."""
    within = drawn.subquery('dtb_drawn')
    ordered = select(within.c.k, within.c.d).order_by(within.c.d.nulls_last(), within.c.k)
    return cast('Select[object]', ordered.suffix_with(f'FETCH EXACT FIRST {int(top_k)} ROWS ONLY'))


def padded(keys: Sequence[object]) -> list[object]:
    """The keys a page binds in its ``IN`` list: ``keys`` and as many more of the last as fill it to the next power of
    two, at most 1,000, so Oracle parses one statement for each of 11 lengths instead of one for each number of keys
    (decision 035); a repeated key matches its row once."""
    listed = list(keys)
    if not listed:
        return listed
    slots = min(1 << (len(listed) - 1).bit_length(), _MOST_LISTED)
    return listed + [listed[-1]] * (slots - len(listed))


def nearest_children(drawn: RowsSelect) -> RowsSelect:
    """Under child vectors (PRD-D26), ``drawn``'s keys ``k`` and distances ``d``, one for each child row, grouped to
    one per key, its least distance: ``MIN`` leaves NULL out and finds a number before NaN, which Oracle sorts above
    every number, so a row whose child rows have no number comes back NaN or NULL and is dropped when read."""
    children = drawn.subquery('dtb_children')
    return select(children.c.k, func.min(children.c.d).label('d')).group_by(children.c.k)


async def check_oracle(waits: Waits, declaration: VectorSearch, source: FromClause) -> bool:
    """``check_vector_search`` on Oracle (PRD-D25, decision 035): the vector column, as the catalogue
    (``ALL_TAB_COLUMNS``) describes it in the schema a request reads, is a dense ``VECTOR`` of FLOAT32 values of
    ``dimensions``, either flexible; where it is flexible, no value is of another length or format, counted over the
    whole table, as such a value fails a request that keeps its row. A source that is no ``Table`` is not checked: one
    WARNING, and False. The message names no key."""
    names = _table_names(source)
    if names is None:
        log.warning(
            "datatables_vector_search_check: the vector column's source is no Table but a join, a select or an "
            "alias, so the vector column's type is not checked.",
            extra={'vector_field': declaration.field},
        )
        return False
    column = cast('Expr', source.columns[declaration.field])
    dialect = dialect_of(waits.source, waits.table)
    schema = translated_schema(names[0], await waits.running(source))
    info = await _vector_info(waits, (schema, names[1], cast('str', column.name)), dialect)
    if not _check_type(declaration, source, info):
        return True
    width = declaration.dimensions
    malformed = or_(func.vector_dimension_count(column) != width, func.vector_dimension_format(column) != 'FLOAT32')
    found = (await waits.execute(select(func.count()).select_from(source).where(malformed))).scalar_one()
    if found:
        named = dialect.identifier_preparer.quote(cast('str', column.name))
        raise SchemaError(
            f'vector_search on the column {declaration.field} cannot be answered: {found} rows hold a value that is '
            f'no FLOAT32 vector of {width} dimensions (one of another length or another format). Such a value fails a '
            f'request whose filters keep its row. Find them with WHERE VECTOR_DIMENSION_COUNT({named}) <> {width} OR '
            f"VECTOR_DIMENSION_FORMAT({named}) <> 'FLOAT32'."
        )
    return True


def _table_names(source: FromClause) -> tuple[str | None, str] | None:
    """The schema and the name of ``source``, a ``Table``, as declared; None for any other source."""
    return (source.schema, source.name) if isinstance(source, Table) else None


async def _vector_info(
    waits: Waits, names: tuple[str | None, str, str], dialect: Dialect
) -> tuple[str, str | None] | None:
    """The type and the ``VECTOR_INFO`` of a column as the catalogue holds them, ``names`` its table's schema as a
    request reads it (None for the session's current schema), its table's and its own name, each as Oracle stores it
    (unquoted in capitals, quoted as written); None where there is no such column."""
    schema, table_name, name = names
    owner: ColumnElement[str] = (
        _CURRENT_SCHEMA if schema is None else bindparam('owner', _stored(schema, dialect), type_=String())
    )
    table_name = _stored(table_name, dialect)
    public = schema is None  # an unqualified name may be a PUBLIC synonym; a qualified one names its schema's own
    for _ in range(_MOST_SYNONYMS + 1):
        statement = select(_ALL_TAB_COLUMNS.c.data_type, _ALL_TAB_COLUMNS.c.vector_info).where(
            _ALL_TAB_COLUMNS.c.owner == owner,
            _ALL_TAB_COLUMNS.c.table_name == table_name,
            _ALL_TAB_COLUMNS.c.column_name == _stored(name, dialect),
        )
        found = (await waits.execute(statement, beside=True)).one_or_none()
        if found is not None:
            return cast('tuple[str, str | None]', tuple(found))
        named = await _synonym_target(waits, owner, table_name, public=public)
        if named is None:
            return None
        owner, table_name, public = literal(named[0], String()), named[1], False
    return None


async def _synonym_target(
    waits: Waits, owner: ColumnElement[str], name: str, *, public: bool
) -> tuple[str, str] | None:
    """The owner and the name of the object the synonym ``name`` names, as Oracle resolves a table's name: the
    private synonym of ``owner`` first, then, where ``public``, a PUBLIC one; None where there is neither, or where it
    names an object over a database link, whose catalogue is not this one's."""
    owners = [owner, literal('PUBLIC', String())] if public else [owner]
    statement = (
        select(_ALL_SYNONYMS.c.table_owner, _ALL_SYNONYMS.c.table_name)
        .where(
            _ALL_SYNONYMS.c.owner.in_(owners),
            _ALL_SYNONYMS.c.synonym_name == name,
            _ALL_SYNONYMS.c.db_link.is_(None),
        )
        .order_by(case((_ALL_SYNONYMS.c.owner == 'PUBLIC', 1), else_=0))
        .limit(1)
    )
    found = (await waits.execute(statement, beside=True)).one_or_none()
    return None if found is None else cast('tuple[str, str]', tuple(found))


def _stored(name: str, dialect: Dialect) -> str:
    """``name`` as Oracle's catalogue holds it: as written where SQLAlchemy quotes it, else as the dialect spells it
    unquoted (a lowercase name in capitals)."""
    if getattr(name, 'quote', None):
        return name
    return dialect.denormalize_name(name)


def _check_type(declaration: VectorSearch, source: FromClause, found: tuple[str, str | None] | None) -> bool:
    """Whether the vector column is flexible in its dimensions or its format, so its values are counted. Raises
    ``SchemaError`` where ``source`` has no such column (``found`` None) or its type is no dense ``VECTOR`` of FLOAT32
    values of ``dimensions`` (each but the storage may be ``*``), so every request with a query vector would fail."""
    field, width = declaration.field, declaration.dimensions
    if found is None:
        raise SchemaError(
            f'the vector column {field} of {source} cannot be read: the table has no such column, or the connection '
            'finds no such table.'
        )
    data_type, info = found
    described = None if info is None else _VECTOR_INFO.fullmatch(info)
    fix = f'store the vectors in a VECTOR({width}, FLOAT32) column, or a flexible one holding such vectors.'
    if described is None:
        raise SchemaError(
            f'vector_search on the column {field} cannot be answered: the column is {data_type}, and a vector of '
            f'{width} dimensions on Oracle is a VECTOR of FLOAT32 values: {fix}'
        )
    dimensions, element, storage = described.groups()
    wrong = _type_fault((dimensions, element, storage), width)
    if wrong is not None:
        raise SchemaError(
            f'vector_search on the column {field} cannot be answered: the column is {info}, {wrong}: {fix}'
        )
    return '*' in (dimensions, element)


def _type_fault(described: tuple[str, str, str], width: int) -> str | None:
    """What is wrong with a ``VECTOR`` column of ``described`` dimensions, format and storage for a FLOAT32 query
    vector of ``width`` dimensions, or None."""
    dimensions, element, storage = described
    if dimensions not in ('*', str(width)):
        return f'of {dimensions} dimensions, and the declaration has {width}'
    if element not in ('*', 'FLOAT32'):
        return f'of {element} values, and the query vector is FLOAT32, which Oracle compares with no other format'
    if storage != 'DENSE':
        return f'{storage}, and Oracle computes no distance between it and the dense query vector'
    return None
