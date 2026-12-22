"""Search by meaning, what only SQL Server reads: its distance over a ``VECTOR`` column, the query vector bound as the
text of a JSON array, the first rows a draw takes, the keys a page reads as one JSON array, the grouping of child rows,
whether the server has vectors, and the declaration check (PRD-D25, PRD-D26, PRD-C21, decision 038). Every answer is
exact: SQL Server's vector index filters after its search, which cannot meet PRD-F49 (decision 036)."""

from __future__ import annotations

from decimal import Decimal
import json
import logging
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
from sqlalchemy import select
from sqlalchemy import table
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.sql import column as sql_column
from sqlalchemy.sql.functions import Function
from sqlalchemy.types import TypeDecorator
from sqlalchemy.types import UserDefinedType

from ..protocol import SchemaError
from .ranked import key_kind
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

log = logging.getLogger('datatables_backend')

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
#: ``SERVERPROPERTY('EngineEdition')`` of SQL Server itself, Personal, Standard, Enterprise and Express; Azure SQL's and
#: Fabric's are others
_SQL_SERVER_EDITIONS = (1, 2, 3, 4)
#: The first release with vectors
_FIRST_RELEASE = 17
_SERVER = select(
    sql_cast(func.serverproperty(literal_column("'EngineEdition'")), Integer()),
    sql_cast(func.serverproperty(literal_column("'ProductMajorVersion'")), Integer()),
)
#: Whether the server behind a dialect has vectors, once read (``has_vectors``): one entry for each engine
_HAS_VECTORS: WeakKeyDictionary[Dialect, bool] = WeakKeyDictionary()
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
    """A draw's keys bound as the text of one JSON array of texts (``in_draw``): each key as the key column's type,
    ``stored``, binds it (a UUID stored as 32 hexadecimal digits without its hyphens), then as its text."""

    impl = UnicodeText
    cache_ok: bool | None = True

    def __init__(self, stored: TypeEngine[object]) -> None:
        super().__init__()
        self.stored: TypeEngine[object] = stored

    @override
    def process_bind_param(self, value: object, dialect: Dialect) -> str:
        stored = self.stored
        bound = stored.dialect_impl(dialect).bind_processor(dialect) if key_kind(stored) == 'UUID' else None
        return json.dumps([_key_text(key if bound is None else bound(key)) for key in cast('Sequence[object]', value)])


def _key_text(key: object) -> str:
    """A key as SQL Server reads its text in the key column's type: a decimal type's whole number in digits alone."""
    return str(int(key)) if isinstance(key, Decimal | float) else str(key)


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
    """Whether a row's vector, ``vectors``, takes part: not NULL, and under cosine of a length SQL Server measures an
    angle by, from about 1.3e-19 to 7.9e18. It squares the length in float32, so a zero vector's distance is 1.0, a
    number, though it has no direction, a shorter one's is 1.0 too, and a longer one's is wrong (0.0 for the opposite
    direction). One ``VECTOR_NORM`` and one comparison test both ends, as each more costs a draw time (decision
    038)."""
    if declaration.distance != 'cosine':
        return vectors.is_not(None)
    norm = Function('VECTOR_NORM', vectors, literal_column("'norm2'", String()), type_=Float())
    magnitude = func.abs(func.log10(norm + literal_column('1E-30', Float())))
    return and_(vectors.is_not(None), magnitude < literal_column('18.9', Float()))


def usable(computed: ColumnElement[float]) -> ColumnElement[bool]:
    """Whether a distance on SQL Server is usable: each one is, a number, as ``has_vector`` left out the rows without
    one; none is NULL, NaN or infinite (decision 038)."""
    return computed.is_not(None)


def kept(selected: RowsSelect) -> RowsSelect:
    """The rows of ``selected`` whose distance is usable: all of them (``usable``). Without it the row fields'
    statement would order by ``NULLS LAST``, which SQL Server lacks."""
    return selected


def nearest_first(drawn: RowsSelect, top_k: int) -> Select[object]:
    """The ``top_k`` nearest of ``drawn``'s keys ``k`` and distances ``d``, a tie by the key, by ``TOP``."""
    selected = drawn.selected_columns
    return cast('Select[object]', drawn.order_by(selected.d, selected.k).limit(top_k))


def nearest_children(drawn: RowsSelect) -> RowsSelect:
    """Under child vectors (PRD-D26), ``drawn``'s keys ``k`` and distances ``d``, one for each child row, grouped in a
    derived table to one per key, its least distance: a row none of whose child rows takes part has none
    here, and is not drawn."""
    children = drawn.subquery('dtb_children')
    return select(children.c.k, func.min(children.c.d).label('d')).group_by(children.c.k)


def in_draw(key: Expr, stored: TypeEngine[object]) -> ColumnElement[bool]:
    """The rows whose key is among a draw's keys, bound as ``NEAREST_KEYS`` when the statement runs: one JSON array of
    their texts, so the statement's text is the same for any number of keys and SQL Server's limit of 2,100 parameters
    is never reached. ``OPENJSON`` reads each as ``NVARCHAR``, and ``ISNULL`` gives it the type, the length and the
    collation of its first argument, the key column itself, which a select of no row leaves NULL: a comparison in the
    column's own type seeks its index and follows its collation, and a text in another code page than the database's
    loses no character, whatever the SQLAlchemy type declares (decision 038)."""
    keys = bindparam(NEAREST_KEYS, type_=_JsonKeys(stored))
    read = text(f"SELECT value FROM OPENJSON(CAST(:{NEAREST_KEYS} AS NVARCHAR(MAX))) WITH (value NVARCHAR(4000) '$')")  # noqa: S608
    listed = read.bindparams(keys).columns(sql_column('value', UnicodeText())).subquery('dtb_keys')
    typed = select(key.label('k')).limit(0).correlate(None).subquery('dtb_key_type')
    every = listed.outerjoin(typed, literal_column('1', Integer()) == literal_column('1', Integer()))
    return key.in_(select(func.isnull(typed.c.k, listed.c.value)).select_from(every))


async def has_vectors(waits: Waits) -> str | None:
    """The message of a server without vectors, or None (PRD-D25). A release of 17 (SQL Server 2025) or later, which
    the dialect reads when it connects, so an engine that has not is connected first, needs no statement; any other
    server is asked its edition once, and the answer kept for the dialect, so once for each engine
    (``_HAS_VECTORS``): only a SQL Server below that release has none, as Azure SQL reports release 12 and has them."""
    dialect = dialect_of(waits.source, waits.table)
    if await _release(waits, dialect) >= _FIRST_RELEASE:
        return None
    known = _HAS_VECTORS.get(dialect)
    if known is None:
        known = _HAS_VECTORS[dialect] = await _asked(waits)
    return None if known else NO_VECTORS


async def _release(waits: Waits, dialect: Dialect) -> int:
    """The server's release, 0 for one unknown, as ``dialect`` reads it when it connects: before its first connection it
    knows none, so the connection is opened first."""
    if not dialect.server_version_info:
        _ = await waits.running(waits.table)
    release = cast('tuple[int, ...] | None', dialect.server_version_info)
    return release[0] if release else 0


async def _asked(waits: Waits) -> bool:
    """Whether the server may have vectors, by its edition and its release, as it answers them: any but a SQL Server
    of an older release, so that a service of Microsoft's answers for itself."""
    edition, major = cast('tuple[int | None, int | None]', tuple((await waits.execute(_SERVER, beside=True)).one()))
    return edition in _SQL_SERVER_EDITIONS and (major or 0) >= _FIRST_RELEASE


async def check_sqlserver(waits: Waits, declaration: VectorSearch, source: FromClause) -> bool:
    """``check_vector_search`` on SQL Server (PRD-D25, decision 038): the server has vectors (``has_vectors``), and the
    vector column, as ``sys.columns`` describes it for the table a request reads (``_resolved``), in that table's own
    database, is a ``VECTOR`` of ``dimensions`` float32 values. A ``VECTOR`` column refuses NaN, infinity and another
    length when they are stored, so no value is counted. A source that is no ``Table``, or a table of a linked server,
    is not checked: one WARNING, and False. The message names no key."""
    refusal = await has_vectors(waits)
    if refusal is not None:
        raise SchemaError(f'On SQL Server, vector_search cannot be answered: {refusal}')
    found = await _located(waits, declaration, source)
    if found is None:
        return False
    column = cast('Expr', source.columns[declaration.field])
    _check_type(declaration, source, await _described(waits, _vector_column(*found, cast('str', column.name))))
    return True


async def _located(waits: Waits, declaration: VectorSearch, source: FromClause) -> tuple[str, str] | None:
    """The name of the table a request reads for ``source`` and its database (``_resolved``); None, after one WARNING,
    for a source that is no ``Table`` or a table of a linked server."""
    names = table_names(declaration, source)
    if names is None:
        raise SchemaError('the source is no Table')
    dialect = dialect_of(waits.source, waits.table)
    schema = translated_schema(names[0], await waits.running(source))
    if schema != names[0]:
        return None
    named = _qualified(dialect, schema, names[1])
    relation, database, server = (await waits.execute(_resolved(named), beside=True)).one()
    if server is None:
        return relation, database
    log.warning(
        "datatables_vector_search_check: the vector column's table is on a linked server, whose catalogue is not "
        "read, so the vector column's type is not checked.",
        extra={'vector_field': declaration.field},
    )
    return None


async def _described(
    waits: Waits, column: Select[str, int | None, str | None]
) -> tuple[str, int | None, str | None] | None:
    """The row of ``column`` (``_vector_column``), None for none; ``SchemaError`` on a server without vectors, whose
    ``sys.columns`` has no ``vector_dimensions`` (error 207)."""
    try:
        found = (await waits.execute(column, beside=True)).one_or_none()
    except DBAPIError as refused:
        if 'vector_dimensions' not in str(refused.orig):
            raise
        raise SchemaError(f'On SQL Server, vector_search cannot be answered: {NO_VECTORS}') from refused
    return None if found is None else (found[0], found[1], found[2])


def _qualified(dialect: Dialect, schema: str | None, name: str) -> str:
    """The table's name as ``OBJECT_ID`` takes it: quoted as the dialect quotes it, after its schema if it has one."""
    preparer = dialect.identifier_preparer
    quoted = preparer.quote(name)
    return quoted if schema is None else f'{preparer.quote_schema(schema)}.{quoted}'


def _part(name: ColumnElement[str], place: str) -> ColumnElement[str | None]:
    """The part of ``name``, a table's name, at ``place`` from its end: 3 its database, 4 its linked server; NULL for
    a name without one."""
    return func.parsename(name, literal_column(place, Integer()), type_=Unicode())


def _resolved(named: str) -> Select[str, str, str | None]:
    """The name of the table a request reads as ``named``, the one a synonym of that name names, else ``named``; the
    database that table is in, and its linked server, NULL for none. A synonym is looked up in this database alone."""
    given = select(bindparam('relation', named, type_=Unicode()).label('name')).subquery('dtb_given')
    synonym = select(_SYS_SYNONYMS.c.base_object_name).where(
        _SYS_SYNONYMS.c.object_id == func.object_id(given.c.name),
        func.coalesce(_part(given.c.name, '3'), func.db_name()) == func.db_name(),
    )
    target = select(func.coalesce(synonym.scalar_subquery(), given.c.name).label('name')).subquery('dtb_target')
    name = cast('ColumnElement[str]', target.c.name)
    return select(name, func.coalesce(_part(name, '3'), func.db_name(), type_=Unicode()), _part(name, '4'))


def _vector_column(relation: str, database: str, name: str) -> Select[str, int | None, str | None]:
    """The type, the dimensions and the base type of the column ``name`` of the table ``relation``, a name as
    ``OBJECT_ID`` takes it, in the catalogue of its ``database``."""
    columns = table(
        'columns',
        sql_column('object_id', Integer()),
        sql_column('name', String()),
        sql_column('user_type_id', Integer()),
        sql_column('vector_dimensions', Integer()),
        sql_column('vector_base_type_desc', String()),
        schema=f'[{database}].sys',
    ).c
    return select(
        func.type_name(columns.user_type_id, type_=String()),
        cast('ColumnElement[int | None]', columns.vector_dimensions),
        cast('ColumnElement[str | None]', columns.vector_base_type_desc),
    ).where(
        columns.object_id == func.object_id(bindparam('relation', relation, type_=Unicode())),
        columns.name == bindparam('column', name, type_=Unicode()),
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
