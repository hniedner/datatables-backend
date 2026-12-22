"""Search by meaning, what only SQL Server reads: its distance over a ``VECTOR`` column, the query vector bound as the
text of a JSON array, the first rows a draw takes, the keys a page reads as one JSON array, the grouping of child rows,
whether the server has vectors, and the declaration check (PRD-D25, PRD-D26, PRD-C21, decision 038). Every answer is
exact: SQL Server's vector index filters after its search, which cannot meet PRD-F49 (decision 036)."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING
from typing import cast
from typing import final
from typing import override
from weakref import WeakKeyDictionary

from sqlalchemy import Float
from sqlalchemy import Integer
from sqlalchemy import String
from sqlalchemy import Unicode
from sqlalchemy import UnicodeText
from sqlalchemy import and_
from sqlalchemy import bindparam
from sqlalchemy import cast as sql_cast
from sqlalchemy import func
from sqlalchemy import literal_column
from sqlalchemy import or_
from sqlalchemy import select
from sqlalchemy import table
from sqlalchemy import text
from sqlalchemy.dialects import mssql
from sqlalchemy.exc import DBAPIError
from sqlalchemy.sql import column as sql_column
from sqlalchemy.sql.functions import Function
from sqlalchemy.types import TypeDecorator
from sqlalchemy.types import UserDefinedType

from ..protocol import SchemaError
from .running import dialect_of
from .running import translated_schema
from .vector import NEAREST_KEYS
from .vector import table_names

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Sequence

    from sqlalchemy.engine import Dialect
    from sqlalchemy.sql import FromClause
    from sqlalchemy.sql import Select
    from sqlalchemy.sql.elements import ColumnElement
    from sqlalchemy.types import TypeEngine

    from ..columns import Distance
    from ..columns import VectorSearch
    from .running import Waits
    from .stored import Expr
    from .stored import RowsSelect
    from .vector import Query

#: SQL Server's metric of each distance: its ``dot`` is the inner product negated, as pgvector's ``<#>`` (decision 038)
_METRICS: dict[Distance, str] = {'cosine': 'cosine', 'l2': 'euclidean', 'inner_product': 'dot'}
#: The bound parameter of a query vector, the text of a JSON array of its values
QUERY_VECTOR = 'dtb_query_vector'
#: The most float32 values a ``VECTOR`` holds (error 2717 past it)
MOST_DIMENSIONS = 1998
#: What SQL Server cannot answer of a search by meaning (PRD-D25), each with its message: pgvector's options, and more
#: dimensions than a ``VECTOR`` holds
NOT_ON_SQLSERVER: tuple[tuple[Callable[[VectorSearch], bool], str], ...] = (
    (
        lambda declared: declared.extension_schema is not None,
        'extension_schema names the schema of pgvector, which SQL Server does not have: leave it unset there.',
    ),
    (
        lambda declared: declared.vector_type == 'halfvec',
        "vector_type='halfvec' is pgvector's half-precision type; SQL Server computes over float32 vectors (its "
        "float16 is a preview): declare vector_type='vector' (the default) there.",
    ),
    (
        lambda declared: declared.dimensions > MOST_DIMENSIONS,
        f'a VECTOR holds at most {MOST_DIMENSIONS:,} float32 values: store an embedding of at most {MOST_DIMENSIONS:,} '
        'dimensions (many models can shorten theirs), or use PostgreSQL with pgvector.',
    ),
)
#: The message of a server without vectors, which a request and the check raise (PRD-D25)
NO_VECTORS = (
    'this server has no VECTOR type: a search by meaning needs SQL Server 2025 (release 17) or later, or Azure SQL. '
    'Upgrade the server, or find the nearest rows where the vectors are stored and pass their keys as ranked.'
)
#: ``SERVERPROPERTY('EngineEdition')`` of Azure SQL Database (5) and Azure SQL Managed Instance (8), which report
#: release 12 and have vectors
_AZURE_EDITIONS = (5, 8)
#: The first release with vectors
_FIRST_RELEASE = 17
_SERVER = select(
    sql_cast(func.serverproperty(literal_column("'EngineEdition'")), Integer()),
    sql_cast(func.serverproperty(literal_column("'ProductMajorVersion'")), Integer()),
)
#: Whether the server behind a dialect has vectors, once read (``has_vectors``): one entry for each engine
_HAS_VECTORS: WeakKeyDictionary[Dialect, bool] = WeakKeyDictionary()
#: SQL Server's dialect, which writes a key's type as SQL Server names it (``_key_type``)
_MSSQL = mssql.dialect()
_SYS_COLUMNS = table(
    'columns',
    sql_column('object_id', Integer()),
    sql_column('name', String()),
    sql_column('user_type_id', Integer()),
    sql_column('vector_dimensions', Integer()),
    sql_column('vector_base_type_desc', String()),
    schema='sys',
)
_SYS_SYNONYMS = table(
    'synonyms', sql_column('object_id', Integer()), sql_column('base_object_name', String()), schema='sys'
)


class _Vector(UserDefinedType[object]):
    """SQL Server's ``VECTOR(n)``, of float32 values, which the query vector's text is cast to."""

    cache_ok: bool | None = True

    def __init__(self, dimensions: int) -> None:
        self.dimensions: int = dimensions

    @override
    def get_col_spec(self, **_: object) -> str:
        return f'VECTOR({self.dimensions})'


class _LongText(UserDefinedType[object]):
    """SQL Server's ``NVARCHAR(MAX)``, which a long text is cast to (``_as_text``), whatever the dialect learned of
    the server."""

    cache_ok: bool | None = True

    @override
    def get_col_spec(self, **_: object) -> str:
        return 'NVARCHAR(MAX)'


@final
class _JsonKeys(TypeDecorator[object]):
    """A draw's keys bound as the text of one JSON array (``in_draw``): a whole number as a number, any other key (a
    text, a UUID, a ``Decimal``) as its text, which ``OPENJSON`` reads in the key column's type."""

    impl = UnicodeText
    cache_ok: bool | None = True

    @override
    def process_bind_param(self, value: object, dialect: Dialect) -> str:
        return json.dumps(list(cast('Sequence[object]', value)), default=str)


def _as_text(bound: ColumnElement[object]) -> ColumnElement[object]:
    """``bound`` cast to ``NVARCHAR(MAX)``: pyodbc sends a text over 2,000 characters whose type it is not given as
    ``ntext``, which converts to no ``VECTOR`` (error 529) and which ``OPENJSON`` does not read (decision 038)."""
    return sql_cast(bound, _LongText())


def distance(query: Query, vectors: Expr) -> ColumnElement[float]:
    """The distance of a row's vector, ``vectors``, to the query vector by ``VECTOR_DISTANCE`` under the declared
    distance's metric, the query vector bound as the text of a JSON array of its values, cast to ``NVARCHAR(MAX)`` and
    then to ``VECTOR(dimensions)``: the column's declared type is never read. SQL Server casts the vector once a
    statement; inside a ``CASE`` it would cast it once a row (decision 038), so a zero vector is left out by the row's
    condition (``has_vector``), not by its distance."""
    declaration, floats = query
    bound = bindparam(QUERY_VECTOR, json.dumps(list(floats)), type_=UnicodeText())
    vector = sql_cast(_as_text(cast('ColumnElement[object]', bound)), _Vector(declaration.dimensions))
    metric = literal_column(f"'{_METRICS[declaration.distance]}'", String())
    return Function('VECTOR_DISTANCE', metric, vectors, vector, type_=Float())


def has_vector(declaration: VectorSearch, vectors: Expr) -> ColumnElement[bool]:
    """Whether a row's vector, ``vectors``, takes part: not NULL, and under cosine not a zero vector, whose distance SQL
    Server gives as 1.0, a number, where it has no direction to compare (``VECTOR_NORM``, decision 038)."""
    if declaration.distance != 'cosine':
        return vectors.is_not(None)
    norm = Function('VECTOR_NORM', vectors, literal_column("'norm2'", String()), type_=Float())
    return and_(vectors.is_not(None), norm > literal_column('0', Integer()))


def usable(computed: ColumnElement[float]) -> ColumnElement[bool]:
    """Whether a distance on SQL Server is usable: not NULL (a NULL vector, or a zero vector under cosine); a
    ``VECTOR`` holds no NaN."""
    return computed.is_not(None)


def kept(selected: RowsSelect) -> RowsSelect:
    """The rows of ``selected`` whose distance ``d`` is usable (``usable``), read through a derived table before
    anything orders, groups, ranks or reads them: SQL Server sorts NULL first and has no ``NULLS LAST``, and a ``CASE``
    in the ``ORDER BY`` of the same query would compute the distance again (decision 038)."""
    within = selected.subquery('dtb_kept')
    return cast('RowsSelect', within.select().where(usable(within.c.d)))


def nearest_first(drawn: RowsSelect, top_k: int) -> Select[object]:
    """The ``top_k`` nearest of ``drawn``'s keys ``k`` and distances ``d`` whose distance is usable (``kept``), a tie
    by the key, by ``TOP``."""
    usable_rows = kept(drawn)
    selected = usable_rows.selected_columns
    return cast('Select[object]', usable_rows.order_by(selected.d, selected.k).limit(top_k))


def nearest_children(drawn: RowsSelect) -> RowsSelect:
    """Under child vectors (PRD-D26), ``drawn``'s keys ``k`` and distances ``d``, one for each child row, grouped in a
    derived table to one per key, its least distance: ``MIN`` leaves NULL out, so a row whose child rows have no
    distance comes back NULL and the draw leaves it out."""
    children = drawn.subquery('dtb_children')
    return select(children.c.k, func.min(children.c.d).label('d')).group_by(children.c.k)


def in_draw(key: Expr, stored: TypeEngine[object]) -> ColumnElement[bool]:
    """The rows whose key is among a draw's keys, bound as ``NEAREST_KEYS`` when the statement runs: one JSON array
    that ``OPENJSON`` reads in the key column's type (``_key_type``), so the statement's text is the same for any
    number of keys and SQL Server's limit of 2,100 parameters is never reached; a ``VARCHAR`` key read as ``NVARCHAR``
    would be converted row by row, a scan instead of a seek (decision 038)."""
    keys = bindparam(NEAREST_KEYS, type_=_JsonKeys())
    typed = _key_type(stored)  # one of the library's own type names, never a name the client sent
    listed = text(f"SELECT value FROM OPENJSON(CAST(:{NEAREST_KEYS} AS NVARCHAR(MAX))) WITH (value {typed} '$')")  # noqa: S608
    return key.in_(listed.bindparams(keys).columns(sql_column('value', stored)))


def _key_type(stored: TypeEngine[object]) -> str:
    """The type ``OPENJSON`` reads a draw's keys in, after the key column's stored type: ``NVARCHAR(4000)`` for a
    Unicode text, ``VARCHAR(8000)`` for any other text (no collation, which the column's decides), else the stored
    type as SQL Server writes it (an integer type, ``NUMERIC``, ``UNIQUEIDENTIFIER``)."""
    if isinstance(stored, Unicode | UnicodeText):
        return 'NVARCHAR(4000)'
    if isinstance(stored, String):
        return 'VARCHAR(8000)'
    return str(stored.compile(dialect=_MSSQL))


async def has_vectors(waits: Waits) -> str | None:
    """The message of a server without vectors, or None (PRD-D25): by what the server is, not its release alone, as
    Azure SQL reports release 12 and has vectors. A release of 17 (SQL Server 2025) or later, which the dialect read
    when it connected, needs no statement; any other server is asked its edition once, and the answer kept for the
    dialect, so once for each engine (``_HAS_VECTORS``)."""
    dialect = dialect_of(waits.source, waits.table)
    release = cast('tuple[int, ...] | None', dialect.server_version_info)
    if release and release[0] >= _FIRST_RELEASE:
        return None
    known = _HAS_VECTORS.get(dialect)
    if known is None:
        known = _HAS_VECTORS[dialect] = await _asked(waits)
    return None if known else NO_VECTORS


async def _asked(waits: Waits) -> bool:
    """Whether the server has vectors, by its edition (Azure SQL) and its release, as it answers them."""
    edition, major = cast('tuple[int | None, int | None]', tuple((await waits.execute(_SERVER, beside=True)).one()))
    return edition in _AZURE_EDITIONS or (major or 0) >= _FIRST_RELEASE


async def check_sqlserver(waits: Waits, declaration: VectorSearch, source: FromClause) -> bool:
    """``check_vector_search`` on SQL Server (PRD-D25, decision 038): the vector column, as ``sys.columns`` describes
    it for the table a request reads (its name as the connection's ``schema_translate_map`` gives it, resolved by
    ``OBJECT_ID`` in the session's default schema, a synonym followed to its table), is a ``VECTOR`` of ``dimensions``
    float32 values. A ``VECTOR`` column refuses NaN, infinity and another length when they are stored, so no value is
    counted. A server without vectors has no ``vector_dimensions`` column there (error 207). A source that is no
    ``Table`` is not checked: one WARNING, and False. The message names no key."""
    names = table_names(declaration, source)
    if names is None:
        return False
    dialect = dialect_of(waits.source, waits.table)
    named = _qualified(dialect, translated_schema(names[0], await waits.running(source)), names[1])
    column = cast('Expr', source.columns[declaration.field])
    try:
        found = (await waits.execute(_vector_column(named, cast('str', column.name)), beside=True)).one_or_none()
    except DBAPIError as refused:
        if 'vector_dimensions' not in str(refused.orig):
            raise
        raise SchemaError(f'On SQL Server, vector_search cannot be answered: {NO_VECTORS}') from refused
    _check_type(declaration, source, None if found is None else (found[0], found[1], found[2]))
    return True


def _qualified(dialect: Dialect, schema: str | None, name: str) -> str:
    """The table's name as ``OBJECT_ID`` takes it: quoted as the dialect quotes it, after its schema if it has one."""
    preparer = dialect.identifier_preparer
    quoted = preparer.quote(name)
    return quoted if schema is None else f'{preparer.quote_schema(schema)}.{quoted}'


def _vector_column(named: str, name: str) -> Select[str, int | None, str | None]:
    """The type, the dimensions and the base type of the column ``name`` of the table ``named``, or of the table a
    synonym of that name names in this database."""
    relation = func.object_id(bindparam('relation', named, type_=Unicode()))
    synonym = _SYS_SYNONYMS.c.base_object_name
    followed = (
        select(func.object_id(synonym))
        .where(
            _SYS_SYNONYMS.c.object_id == relation,
            func.parsename(synonym, 4).is_(None),
            or_(func.parsename(synonym, 3).is_(None), func.parsename(synonym, 3) == func.db_name()),
        )
        .scalar_subquery()
    )
    columns = _SYS_COLUMNS.c
    return select(
        func.type_name(columns.user_type_id, type_=String()),
        cast('ColumnElement[int | None]', columns.vector_dimensions),
        cast('ColumnElement[str | None]', columns.vector_base_type_desc),
    ).where(
        _SYS_COLUMNS.c.object_id == func.coalesce(followed, relation),
        _SYS_COLUMNS.c.name == bindparam('column', name, type_=Unicode()),
    )


def _check_type(
    declaration: VectorSearch, source: FromClause, found: tuple[str, int | None, str | None] | None
) -> None:
    """Raises ``SchemaError`` where ``source`` has no such column (``found`` None), or its type is no ``VECTOR`` of
    ``dimensions`` float32 values, so every request with a query vector would fail."""
    field, width = declaration.field, declaration.dimensions
    if found is None:
        raise SchemaError(
            f'the vector column {field} of {source} cannot be read: the table has no such column, or the connection '
            'finds no such table.'
        )
    type_name, dimensions, base_type = found
    fix = f'store the vectors in a VECTOR({width}) column, of float32 values (the default).'
    if type_name != 'vector':
        wrong = f'{type_name}, and a vector of {width} dimensions on SQL Server is a VECTOR({width})'
    elif dimensions != width:
        wrong = f'VECTOR({dimensions}), of {dimensions} dimensions, and the declaration has {width}'
    elif base_type != 'float32':
        wrong = (
            f'VECTOR({dimensions}, {base_type}), and SQL Server computes no distance between it and the float32 '
            'query vector (error 42243)'
        )
    else:
        return
    raise SchemaError(f'vector_search on the column {field} cannot be answered: the column is {wrong}: {fix}')
