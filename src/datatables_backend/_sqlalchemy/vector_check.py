"""``check_vector_search``'s findings in PostgreSQL's catalogue (PRD-D25)."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING
from typing import cast

from sqlalchemy import ARRAY
from sqlalchemy import Boolean
from sqlalchemy import Integer
from sqlalchemy import String
from sqlalchemy import and_
from sqlalchemy import bindparam
from sqlalchemy import cast as sql_cast
from sqlalchemy import exists
from sqlalchemy import func
from sqlalchemy import literal_column
from sqlalchemy import not_
from sqlalchemy import or_
from sqlalchemy import select
from sqlalchemy import table
from sqlalchemy.sql import column as sql_column

from .running import synced_bind

if TYPE_CHECKING:
    from collections.abc import Mapping

    from sqlalchemy.engine import Connection
    from sqlalchemy.engine import Dialect
    from sqlalchemy.engine import Engine
    from sqlalchemy.engine import Row
    from sqlalchemy.ext.asyncio import AsyncConnection

    from ..columns import Distance
    from ..columns import VectorSearch
    from ..columns import VectorType

#: The tail of the operator class an index needs for each distance (PRD-D25), after the type's name: the class alone
#: orders by the declared operator
_OPERATOR_CLASS_TAILS: dict[Distance, str] = {'cosine': 'cosine_ops', 'l2': 'l2_ops', 'inner_product': 'ip_ops'}
#: The types of a vector column each ``vector_type`` computes its distance over (PRD-D25)
_COLUMN_TYPES: dict[VectorType, tuple[str, ...]] = {'vector': ('vector',), 'halfvec': ('halfvec', 'vector')}
_PG_EXTENSION = table(
    'pg_extension',
    sql_column('extname', String()),
    sql_column('extversion', String()),
    sql_column('extnamespace', Integer()),
    schema='pg_catalog',
)
_PG_NAMESPACE = table(
    'pg_namespace', sql_column('oid', Integer()), sql_column('nspname', String()), schema='pg_catalog'
)
_PG_ATTRIBUTE = table(
    'pg_attribute',
    sql_column('attrelid', Integer()),
    sql_column('attname', String()),
    sql_column('atttypid', Integer()),
    sql_column('atttypmod', Integer()),
    sql_column('attnum', Integer()),
    sql_column('attisdropped', Boolean()),
    schema='pg_catalog',
)
_PG_TYPE = table('pg_type', sql_column('oid', Integer()), sql_column('typname', String()), schema='pg_catalog')
_PG_CLASS = table(
    'pg_class',
    sql_column('oid', Integer()),
    sql_column('relkind', String()),
    sql_column('relam', Integer()),
    schema='pg_catalog',
)
_PG_INDEX = table(
    'pg_index',
    sql_column('indexrelid', Integer()),
    sql_column('indrelid', Integer()),
    sql_column('indkey', ARRAY(Integer())),
    sql_column('indclass', ARRAY(Integer())),
    sql_column('indisvalid', Boolean()),
    sql_column('indpred', String()),
    schema='pg_catalog',
)
_PG_DEPEND = table(
    'pg_depend',
    sql_column('classid', Integer()),
    sql_column('objid', Integer()),
    sql_column('refclassid', Integer()),
    sql_column('refobjid', Integer()),
    sql_column('refobjsubid', Integer()),
    schema='pg_catalog',
)
_PG_CLASS_ID = literal_column("'pg_catalog.pg_class'::regclass", Integer())
_PG_AM = table('pg_am', sql_column('oid', Integer()), sql_column('amname', String()), schema='pg_catalog')
_PG_OPCLASS = table('pg_opclass', sql_column('oid', Integer()), sql_column('opcname', String()), schema='pg_catalog')
#: pgvector's version and schema in this database, no row without it (``check_vector_search``)
PGVECTOR_EXTENSION = (
    select(_PG_EXTENSION.c.extversion, _PG_NAMESPACE.c.nspname)
    .join_from(_PG_EXTENSION, _PG_NAMESPACE, _PG_NAMESPACE.c.oid == _PG_EXTENSION.c.extnamespace)
    .where(_PG_EXTENSION.c.extname == literal_column("'vector'"))
)
#: pgvector's type as the search_path finds it, NULL where it does not
VECTOR_ON_PATH = select(sql_cast(func.to_regtype(literal_column("'vector'")), String()))
#: The table, by its name as the dialect quotes it, and the vector column, by its name, of the two statements below
_RELATION = func.to_regclass(bindparam('relation', type_=String()))
_COLUMN = bindparam('column', type_=String())
_RELATION_CLASS = _PG_CLASS.alias('rel')
#: The vector column: its type as PostgreSQL spells it, its type's name, its dimensions (-1 for none) and the
#: relation's kind (`r` a table, `p` a partitioned one)
VECTOR_COLUMN = (
    select(
        func.format_type(_PG_ATTRIBUTE.c.atttypid, _PG_ATTRIBUTE.c.atttypmod, type_=String()),
        _PG_TYPE.c.typname,
        _PG_ATTRIBUTE.c.atttypmod,
        sql_cast(_RELATION_CLASS.c.relkind, String()),  # a "char", not read as a str on the psycopg2 + asyncpg leg
    )
    .join_from(_PG_ATTRIBUTE, _PG_TYPE, _PG_TYPE.c.oid == _PG_ATTRIBUTE.c.atttypid)
    .join(_RELATION_CLASS, _RELATION_CLASS.c.oid == _PG_ATTRIBUTE.c.attrelid)
    .where(
        _PG_ATTRIBUTE.c.attrelid == _RELATION, _PG_ATTRIBUTE.c.attname == _COLUMN, not_(_PG_ATTRIBUTE.c.attisdropped)
    )
)
_INDEXED = _PG_ATTRIBUTE.alias('indexed')
_FIRST = _PG_ATTRIBUTE.alias('first')
#: The access method, the operator class, the first column's type as PostgreSQL spells it and its dimensions (its
#: typmod), and whether it has no WHERE clause, of each valid index whose first column is the vector column or an
#: expression over it (column number 0, and `pg_depend` ties the index to the column, also through its WHERE clause
#: alone; its text is no fixed form: decision 029): pgvector's HNSW and IVFFlat indexes take one column, and the
#: planner uses no index a failed `CREATE INDEX CONCURRENTLY` left, nor a partial one for a filter that does not
#: imply its WHERE clause
VECTOR_INDEXES = (
    select(
        _PG_AM.c.amname,
        _PG_OPCLASS.c.opcname,
        func.format_type(_FIRST.c.atttypid, _FIRST.c.atttypmod, type_=String()),
        _FIRST.c.atttypmod,
        _PG_INDEX.c.indpred.is_(None),
    )
    .select_from(_PG_INDEX)
    .join(_PG_CLASS, _PG_CLASS.c.oid == _PG_INDEX.c.indexrelid)
    .join(_PG_AM, _PG_AM.c.oid == _PG_CLASS.c.relam)
    .join(_PG_OPCLASS, _PG_OPCLASS.c.oid == _PG_INDEX.c.indclass[0])
    .join(_FIRST, and_(_FIRST.c.attrelid == _PG_INDEX.c.indexrelid, _FIRST.c.attnum == 1))
    .join(_INDEXED, and_(_INDEXED.c.attrelid == _PG_INDEX.c.indrelid, _INDEXED.c.attname == _COLUMN))
    .where(
        _PG_INDEX.c.indrelid == _RELATION,
        _PG_INDEX.c.indisvalid,
        or_(
            _PG_INDEX.c.indkey[0] == _INDEXED.c.attnum,
            and_(
                _PG_INDEX.c.indkey[0] == 0,
                exists().where(
                    _PG_DEPEND.c.classid == _PG_CLASS_ID,
                    _PG_DEPEND.c.objid == _PG_INDEX.c.indexrelid,
                    _PG_DEPEND.c.refclassid == _PG_CLASS_ID,
                    _PG_DEPEND.c.refobjid == _PG_INDEX.c.indrelid,
                    _PG_DEPEND.c.refobjsubid == _INDEXED.c.attnum,
                ),
            ),
        ),
    )
)


def relation_name(
    table: tuple[str | None, str], running: Engine | Connection | AsyncConnection | None, dialect: Dialect
) -> str:
    """A table's name, its schema and name, as the dialect quotes it, in the schema the connection's
    ``schema_translate_map`` gives it, as the requests read it."""
    schema, name = table
    if running is not None:
        translate = synced_bind(running).get_execution_options().get('schema_translate_map')
        schema = cast('str | None', cast('Mapping[object, object]', translate or {}).get(schema, schema))
    preparer = dialect.identifier_preparer
    return preparer.quote(name) if schema is None else f'{preparer.quote_schema(schema)}.{preparer.quote(name)}'


def column_findings(
    name: str, column: str, found: Row[str, str, int, str] | None, declaration: VectorSearch
) -> tuple[str | None, str | None]:
    """The vector column's error or WARNING, or neither (PRD-D25): ``found`` is its type as PostgreSQL spells it, its
    type's name, its dimensions (-1 for none) and the relation's kind, None where the table has no such column."""
    if found is None:
        return (
            f'the table {name} has no column {column}, which vector_search names, or the connection finds no table '
            f'{name} (its schema, the schema_translate_map and the search_path decide).'
        ), None
    spelled, type_name, held, _ = found
    if type_name not in _COLUMN_TYPES['halfvec'] or held not in (-1, declaration.dimensions):
        return _column_type_error(column, spelled, type_name, declaration), None
    return None, _column_warning(column, (spelled, type_name, held), declaration)


def _column_type_error(column: str, spelled: str, type_name: str, declaration: VectorSearch) -> str:
    """The error of a vector column of a type no ``vector_type`` computes over, or of other dimensions (PRD-D25): a
    halfvec column under ``'vector'`` is named with its fix."""
    taken = ' or '.join(f'{name}({declaration.dimensions})' for name in _COLUMN_TYPES[declaration.vector_type])
    fix = 'declare the dimensions the column has'
    if type_name == 'halfvec' and declaration.vector_type == 'vector':
        fix = "declare vector_type='halfvec' for a halfvec column, with the dimensions it has"
    return f'the column {column} is {spelled}, and vector_search takes {taken}: {fix}.'


def _column_warning(column: str, found: tuple[str, str, int], declaration: VectorSearch) -> str | None:
    """The WARNING of a vector column whose requests work (PRD-D25): a halfvec column under ``'vector'`` (pgvector
    casts the query vector to halfvec, and an element halfvec cannot hold fails in the database), or one without
    dimensions; None for neither. Its index is then not checked."""
    spelled, type_name, held = found
    if type_name not in _COLUMN_TYPES[declaration.vector_type]:
        return (
            f"the column {column} is {spelled}, and vector_type is 'vector': requests work, as pgvector casts the "
            'query vector to halfvec, but an element above 65504 fails in the database, and the index is not checked; '
            "declare vector_type='halfvec'."
        )
    return _without_dimensions(column, spelled, declaration) if held == -1 else None


def _without_dimensions(column: str, spelled: str, declaration: VectorSearch) -> str:
    """The WARNING of a vector column without dimensions (PRD-D25): under ``'vector'`` no index can serve it; under
    ``'halfvec'`` a halfvec expression index can, which is not looked for."""
    serves = 'no index can serve it'
    if declaration.vector_type == 'halfvec':
        cast_to = f'halfvec({declaration.dimensions})'
        serves = f'its index is not checked, a row of other dimensions fails the cast to {cast_to},'
    return (
        f'the column {column} is a {spelled} without dimensions, so {serves} and its dimensions are not checked: '
        f'every row must hold {declaration.dimensions} elements.'
    )


def _operator_class(vector_type: VectorType, distance: Distance) -> str:
    """pgvector's operator class of ``distance`` over ``vector_type``, as ``halfvec_cosine_ops``."""
    return f'{vector_type}_{_OPERATOR_CLASS_TAILS[distance]}'


def index_findings(
    column: str,
    declaration: VectorSearch,
    indexes: Sequence[Row[str, str, str, int, bool]],
    settings: tuple[str | None, str | None],
) -> list[str]:
    """The WARNINGs of the indexes on the vector column (PRD-D25): none at all; none under the declared distance's
    operator class of ``vector_type`` over its dimensions without a WHERE clause; or each one that is with its own
    iterative scan off while the other's is on, whose short answers are kept."""
    if not indexes:
        return [
            f'the column {column} has no index, so above max_exact_rows the nearest rows sort every row the filters '
            'leave; that is right for a table that stays at or below max_exact_rows.'
        ]
    needed = (_operator_class(declaration.vector_type, declaration.distance), declaration.dimensions, True)
    serving = [method for method, operator_class, _, held, whole in indexes if (operator_class, held, whole) == needed]
    if not serving:
        return [_unserved(column, declaration, indexes)]
    return _scan_findings(column, serving, settings)


def _unserved(column: str, declaration: VectorSearch, indexes: Sequence[Row[str, str, str, int, bool]]) -> str:
    """The WARNING of a vector column whose indexes serve no draw (PRD-D25): each one's class and type, the class and
    type needed, and, where an index of the other ``vector_type``'s class and the dimensions serves every request, that
    declaration as the other fix."""
    vector_type, dimensions = declaration.vector_type, declaration.dimensions
    needed = f'{_operator_class(vector_type, declaration.distance)} over {vector_type}({dimensions})'
    other: VectorType = 'halfvec' if vector_type == 'vector' else 'vector'
    fix = f'build an index under {needed} without a WHERE clause'
    if (_operator_class(other, declaration.distance), dimensions, True) in {
        (opclass, held, whole) for _, opclass, _, held, whole in indexes
    }:
        fix += f", or declare vector_type='{other}', which the index there serves"
    return (
        f'the column {column} has an index under {_described(indexes)}, and the declared distance '
        f'{declaration.distance} needs {needed} (one with a WHERE clause serves only a request whose filters imply '
        f'it): above max_exact_rows no index serves the nearest rows, which sort every row the filters leave; {fix}.'
    )


def _described(indexes: Sequence[Row[str, str, str, int, bool]]) -> str:
    """The vector column's indexes by operator class and type, each with a WHERE clause said so."""
    return ', '.join(
        sorted(
            {
                f'{opclass} over {spelled}{"" if whole else " with a WHERE clause"}'
                for _, opclass, spelled, _, whole in indexes
            }
        )
    )


def _scan_findings(column: str, serving: list[str], settings: tuple[str | None, str | None]) -> list[str]:
    """The WARNINGs of serving indexes (their access methods): an HNSW index under ``strict_order`` (``_strict``), and
    indexes whose own iterative scan is off while the other's is on, whose short answers are kept (PRD-D25)."""
    return _strict(column, serving, settings[0]) + _scan_off(column, serving, settings)


def _strict(column: str, serving: list[str], hnsw: str | None) -> list[str]:
    """The WARNING of an HNSW index under ``hnsw.iterative_scan = strict_order``, pgvector 1.0.0's default, which
    cannot give back a nearer row it finds late: measured, it kept 0.906 of the best 100 rows of a draw of 10,000
    where ``relaxed_order`` kept 0.998, and none on one query (#607, docs/databases.md)."""
    if hnsw != 'strict_order' or 'hnsw' not in serving:
        return []
    return [
        f'the HNSW index on the column {column} runs under hnsw.iterative_scan = strict_order, which cannot give back '
        'a nearer row it finds late, so answers above max_exact_rows can miss nearest rows. Set it to relaxed_order '
        'for the role or the database: the library sorts the drawn rows itself, and the setting applies to every '
        "query there, so the app's own nearest-neighbour queries sort their rows again by the distance."
    ]


def _scan_off(column: str, serving: list[str], settings: tuple[str | None, str | None]) -> list[str]:
    """The WARNING of serving indexes whose own iterative scan is off while the other's is on, whose short answers
    are kept (PRD-D25)."""
    on = {method for method, setting in zip(('hnsw', 'ivfflat'), settings, strict=True) if setting not in (None, 'off')}
    if not on or on & set(serving):
        return []
    methods = sorted(set(serving))
    settings_to_enable = ' or '.join(map('{}.iterative_scan'.format, methods))
    return [
        f'the index on the column {column} is {", ".join(methods)}, whose own iterative scan is off while the '
        f'other is on: answers above max_exact_rows can come back short, and are kept. Enable {settings_to_enable}.'
    ]
