"""``check_vector_search``'s findings in PostgreSQL's catalogue (PRD-D25), and the index a probe needs (PRD-C21); the
findings of a database that answers every request exact (SQLite, DuckDB, Oracle, MariaDB, SQL Server) are its
``ExactEngine.check``'s."""

from __future__ import annotations

from collections.abc import Sequence
import logging
from typing import TYPE_CHECKING
from typing import cast

from sqlalchemy import ARRAY
from sqlalchemy import Boolean
from sqlalchemy import Integer
from sqlalchemy import String
from sqlalchemy import Table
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

from ..protocol import SchemaError
from .exact import exact_engine
from .exact import server_unknown
from .exact import unanswered
from .pgvector import pgvector_names
from .pgvector import scan_settings
from .pgvector import scans_fix
from .running import dialect_of
from .running import translated_schema
from .vector import EXACT_CEILING
from .vector import probes

if TYPE_CHECKING:
    from sqlalchemy.engine import Connection
    from sqlalchemy.engine import Dialect
    from sqlalchemy.engine import Engine
    from sqlalchemy.engine import Row
    from sqlalchemy.ext.asyncio import AsyncConnection
    from sqlalchemy.sql import FromClause
    from sqlalchemy.sql.expression import ColumnClause

    from ..columns import Distance
    from ..columns import VectorSearch
    from ..columns import VectorType
    from .exact import ExactEngine
    from .running import Waits
    from .stored import Expr

log = logging.getLogger('datatables_backend')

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
    sql_column('attcollation', Integer()),
    sql_column('attisdropped', Boolean()),
    schema='pg_catalog',
)
_PG_TYPE = table('pg_type', sql_column('oid', Integer()), sql_column('typname', String()), schema='pg_catalog')
_PG_CLASS = table(
    'pg_class',
    sql_column('oid', Integer()),
    sql_column('relkind', String()),
    sql_column('relam', Integer()),
    sql_column('relhassubclass', Boolean()),
    schema='pg_catalog',
)
_PG_INDEX = table(
    'pg_index',
    sql_column('indexrelid', Integer()),
    sql_column('indrelid', Integer()),
    sql_column('indkey', ARRAY(Integer())),
    sql_column('indclass', ARRAY(Integer())),
    sql_column('indisvalid', Boolean()),
    sql_column('indisunique', Boolean()),
    sql_column('indimmediate', Boolean()),
    sql_column('indnkeyatts', Integer()),
    sql_column('indcollation', ARRAY(Integer())),
    sql_column('indpred', String()),
    sql_column('indexprs', String()),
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
#: Whether an index is over the expression a draw orders by (``pgvector.distance``), which alone lets PostgreSQL use it:
#: the plain column, or under ``vector_type='halfvec'`` its cast to ``halfvec(dimensions)``, as PostgreSQL writes both
#: the index's expression and its type back in one statement
_IS_THE_DRAWS = or_(
    _PG_INDEX.c.indkey[0] != 0,
    and_(
        _PG_OPCLASS.c.opcname.startswith('halfvec', autoescape=True),
        func.pg_get_expr(_PG_INDEX.c.indexprs, _PG_INDEX.c.indrelid, type_=String())
        == func.concat(
            '(',
            func.quote_ident(_INDEXED.c.attname),
            ')::',
            func.format_type(_FIRST.c.atttypid, _FIRST.c.atttypmod),
            type_=String(),
        ),
    ),
)
#: The access method, the operator class, the first column's type as PostgreSQL spells it and its dimensions (its
#: typmod), whether it has no WHERE clause and whether it is over what a draw orders by, of each valid index whose first
#: column is the vector column or an expression over it (column number 0, and `pg_depend` ties the index to the column,
#: also through its WHERE clause alone; its text is no fixed form: decision 029): pgvector's HNSW and IVFFlat indexes
#: take one column, and the planner uses no index a failed `CREATE INDEX CONCURRENTLY` left, nor a partial one for a
#: filter that does not imply its WHERE clause
VECTOR_INDEXES = (
    select(
        _PG_AM.c.amname,
        _PG_OPCLASS.c.opcname,
        func.format_type(_FIRST.c.atttypid, _FIRST.c.atttypmod, type_=String()),
        _FIRST.c.atttypmod,
        _PG_INDEX.c.indpred.is_(None),
        _IS_THE_DRAWS,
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

_KEY = bindparam('key', type_=String())
_KEYED = _PG_ATTRIBUTE.alias('keyed')
_UNIQUE = _PG_INDEX.alias('uniquely')
#: Whether the database holds the key column unique in the table, on its own and at every moment: by a valid unique
#: index of that plain column alone (it may store others beside it), without a WHERE clause, checked at once (no
#: deferrable constraint's) and under the column's own collation, by which the probe compares it; true of no key asked
#: for
_KEY_IS_UNIQUE = or_(
    _KEY.is_(None),
    exists()
    .where(
        _UNIQUE.c.indrelid == _RELATION,
        _UNIQUE.c.indisunique,
        _UNIQUE.c.indisvalid,
        _UNIQUE.c.indimmediate,
        _UNIQUE.c.indpred.is_(None),
        _UNIQUE.c.indnkeyatts == 1,
        _UNIQUE.c.indkey[0] == _KEYED.c.attnum,
        _UNIQUE.c.indcollation[0] == _KEYED.c.attcollation,
        _KEYED.c.attrelid == _RELATION,
        _KEYED.c.attname == _KEY,
    )
    .correlate(None),
)
#: ``VECTOR_INDEXES`` of a table a probe can read (``probe_serves``), none for a key the database does not hold unique,
#: nor for a table others inherit from (``INHERITS``), which has neither their rows in its index nor their keys under
#: its primary key; a partitioned one has both
_PROBE_INDEXES = VECTOR_INDEXES.join(_RELATION_CLASS, _RELATION_CLASS.c.oid == _PG_INDEX.c.indrelid).where(
    or_(sql_cast(_RELATION_CLASS.c.relkind, String()) == literal_column("'p'"), not_(_RELATION_CLASS.c.relhassubclass)),
    _KEY_IS_UNIQUE,
)
#: pgvector's access methods, which stop a draw at its candidates
_METHODS = frozenset({'hnsw', 'ivfflat'})


async def probe_serves(waits: Waits, declaration: VectorSearch, vectors: Expr, key: Expr | None) -> bool:
    """Whether a probe of the stored column ``vectors`` reads a bounded part of its table and finds each row again by
    its stored ``key``, None for child rows, which are grouped by it (PRD-C21), asked of the catalogue in one statement
    (``_PROBE_INDEXES``): a valid HNSW or IVFFlat index without a WHERE clause, for the declared distance over
    ``vector_type`` of ``dimensions`` and over what the draw orders by (``_IS_THE_DRAWS``), and a unique one of ``key``.
    The database's word, not the ``Table``'s, which may leave a key out or declare one the database does not hold. The
    table is found as requests find it (its schema, the ``schema_translate_map``, the search_path). A partitioned
    table's indexes are the ones on the table itself, valid once every partition has its own."""
    column = cast('ColumnClause[object]', vectors)
    held = cast('Table', column.table)
    running = await waits.running(waits.table)
    name = relation_name((held.schema, held.name), running, dialect_of(waits.source, waits.table))
    keyed = None if key is None else cast('ColumnClause[object]', key).name
    asked = _PROBE_INDEXES.params(relation=name, column=column.name, key=keyed)
    indexes = (await waits.execute(asked, beside=True)).all()
    return not _METHODS.isdisjoint(_serving(declaration, indexes))


def _serving(declaration: VectorSearch, indexes: Sequence[Row[str, str, str, int, bool, bool]]) -> list[str]:
    """The access methods of the ``indexes`` that serve every draw of ``declaration`` (PRD-D25): those under its
    distance's operator class of ``vector_type`` over its dimensions, without a WHERE clause and over what a draw orders
    by (``_IS_THE_DRAWS``)."""
    needed = (_operator_class(declaration.vector_type, declaration.distance), declaration.dimensions, True, True)
    return [method for method, operator_class, _, *rest in indexes if (operator_class, *rest) == needed]


async def check_vector(
    waits: Waits, declaration: VectorSearch | None, vectors: tuple[FromClause, Sequence[Expr]]
) -> bool:
    """``check_vector_search`` and its sync form, written once (PRD-D25): every finding is gathered, the WARNINGs
    logged, then the errors raised as one. ``vectors`` is where the vector column is, and the unique key's columns
    there, none for the child table of child vectors, whose rows are grouped by it (``_of_children``)."""
    if declaration is None:
        raise TypeError(
            'check_vector_search checks a table built with vector_search: pass vector_search=VectorSearch(field, '
            'dimensions) to SQLTable, or do not call it.'
        )
    if server_unknown(dialect_of(waits.source, waits.table)):
        _ = await waits.running(waits.table)  # the first connection tells a MariaDB server from MySQL
    dialect = dialect_of(waits.source, waits.table)
    refusal = unanswered(dialect, declaration, subject='vector_search')
    if refusal is not None:
        raise SchemaError(refusal)
    exact = exact_engine(dialect)
    if exact is not None:
        return await _checked_exact(waits, exact, declaration, vectors)
    return await _checked_postgresql(waits, dialect, declaration, vectors)


def _of_children(keys: Sequence[Expr]) -> bool:
    """Whether the vectors are a child table's (PRD-D26), which is checked with no key."""
    return not keys


async def _checked_exact(
    waits: Waits, engine: ExactEngine, declaration: VectorSearch, vectors: tuple[FromClause, Sequence[Expr]]
) -> bool:
    """``check_vector`` on a database that answers exact: its own check, then the index a ``max_exact_rows`` the table
    sets draws from (Oracle, ``IndexDraw``), which under child vectors serves no draw (PRD-D26)."""
    source, keys = vectors
    found = await engine.check(waits, declaration, source)
    if engine.index is None or declaration.max_exact_rows is None or _of_children(keys):
        return found
    return await engine.index.check(waits, declaration, source) and found


async def _checked_postgresql(
    waits: Waits, dialect: Dialect, declaration: VectorSearch, vectors: tuple[FromClause, Sequence[Expr]]
) -> bool:
    """``check_vector`` on PostgreSQL: every finding gathered (``_findings``), the WARNINGs logged, then the errors
    raised as one."""
    errors, warnings = await _findings(waits, dialect, declaration, vectors)
    for warning in warnings:
        log.warning('datatables_vector_search_check: %s', warning, extra={'vector_field': declaration.field})
    if errors:
        raise SchemaError(f'vector_search on the column {declaration.field} cannot be answered: ' + ' '.join(errors))
    return not warnings


async def _findings(
    waits: Waits, dialect: Dialect, declaration: VectorSearch, vectors: tuple[FromClause, Sequence[Expr]]
) -> tuple[list[str], list[str]]:
    """The errors and the WARNINGs of ``check_vector_search``: the extension, then, with it installed, the settings,
    read beside a cast to its type in its own schema, and the column."""
    errors: list[str] = []
    installed = (await waits.execute(PGVECTOR_EXTENSION, beside=True)).one_or_none()
    if installed is None:
        return ['pgvector is not installed in this database: run CREATE EXTENSION vector; (0.8.0 or later).'], []
    version, schema = cast('tuple[str, str]', tuple(installed))
    older = await _check_extension(waits, (version, schema), declaration.extension_schema, errors)
    installed_type = f'{dialect.identifier_preparer.quote_schema(schema)}.vector'
    hnsw, ivfflat, role, database, _ = (await waits.execute(scan_settings(installed_type), beside=True)).one()
    if not older and all(setting in (None, 'off') for setting in (hnsw, ivfflat)):
        errors.append(scans_fix((hnsw, ivfflat), (role, database), pgvector_names(declaration, dialect)[0]))
    column_errors, warnings = await _check_column(waits, vectors, declaration, dialect, (hnsw, ivfflat))
    return [*errors, *column_errors], warnings


async def _check_extension(waits: Waits, installed: tuple[str, str], declared: str | None, errors: list[str]) -> bool:
    """The extension's findings (PRD-D25): its version, and its schema against ``extension_schema``, ``declared``
    (``_schema_error``). True for a version before 0.8.0, which has neither iterative scan, so that only the upgrade is
    asked for."""
    version, schema = installed
    older = tuple(int(part) for part in version.split('.')[:2]) < (0, 8)
    if older:
        errors.append(
            f'pgvector {version} is installed, and vector_search needs 0.8.0 or later, whose iterative scans keep '
            'an answer above max_exact_rows whole: install a newer pgvector, run ALTER EXTENSION vector UPDATE; '
            'and enable hnsw.iterative_scan.'
        )
    error = await _schema_error(waits, schema, declared)
    if error is not None:
        errors.append(error)
    return older


async def _schema_error(waits: Waits, schema: str, declared: str | None) -> str | None:
    """The error of the extension's schema (PRD-D25): another than the ``extension_schema`` declared, or, with none
    declared, one the search_path does not reach; None for neither."""
    if declared is None:
        on_path = cast('str | None', (await waits.execute(VECTOR_ON_PATH, beside=True)).scalar_one())
        if on_path is not None:
            return None
        return (
            f'pgvector is installed in the schema {schema}, which the search_path does not reach: declare '
            f'extension_schema={schema!r}, or add the schema to the search_path.'
        )
    if declared == schema:
        return None
    return (
        f'pgvector is installed in the schema {schema}, and extension_schema declares {declared}: declare '
        f'extension_schema={schema!r}.'
    )


async def _check_column(
    waits: Waits,
    vectors: tuple[FromClause, Sequence[Expr]],
    declaration: VectorSearch,
    dialect: Dialect,
    settings: tuple[str | None, str | None],
) -> tuple[list[str], list[str]]:
    """The vector column's errors and WARNINGs (PRD-D25): that it exists and is of a type ``vector_type`` takes, of
    ``dimensions``, and the indexes on it, read from the catalogue where the vectors' source is a table; any other
    source is one WARNING."""
    source, keys = vectors
    if not isinstance(source, Table):
        named = 'the child table of child_vectors' if _of_children(keys) else "the table's source"
        return [], [
            f"{named} is no Table but a join, a select or an alias, so the vector column's type and its index "
            'are not checked.'
        ]
    name = relation_name((source.schema, source.name), await waits.running(cast('FromClause', source)), dialect)
    column = cast('ColumnClause[object]', source.c[declaration.field]).name
    found = (await waits.execute(VECTOR_COLUMN.params(relation=name, column=column), beside=True)).one_or_none()
    error, warning = column_findings(name, column, found, declaration)
    if error is not None:
        return [error], []
    if warning is not None:
        return [], [warning]
    read = cast('Expr', source.c[declaration.field]), keys
    partitioned = cast('Row[str, str, int, str]', found)[3] == 'p'
    return [], await _index_warnings(waits, (name, partitioned), declaration, read, settings)


async def _index_warnings(
    waits: Waits,
    relation: tuple[str, bool],
    declaration: VectorSearch,
    read: tuple[Expr, Sequence[Expr]],
    settings: tuple[str | None, str | None],
) -> list[str]:
    """The WARNINGs of the indexes on the vector column of a table (``index_findings``), and where one serves, of a key
    or a table a filtered draw cannot read it by (``_unprobed``). ``relation`` is the table's name and whether it is
    partitioned, ``read`` the vector column and the key's columns."""
    column = cast('ColumnClause[object]', read[0]).name
    indexes = (await waits.execute(VECTOR_INDEXES.params(relation=relation[0], column=column), beside=True)).all()
    asked = not _METHODS.isdisjoint(_serving(declaration, indexes)) and _is_probed(declaration, read[1])
    unprobed = await _unprobed(waits, relation, declaration, read) if asked else []
    return [*index_findings(column, declaration, indexes, settings), *unprobed]


def _is_probed(declaration: VectorSearch, keys: Sequence[Expr]) -> bool:
    """Whether a filtered draw is one a probe answers (PRD-C21): with ``max_exact_rows`` unset, for a ``top_k`` that
    ``probes``, and by a key of one column, as every request refuses another."""
    return declaration.max_exact_rows is None and probes(declaration.top_k) and len(keys) <= 1


async def _unprobed(
    waits: Waits, relation: tuple[str, bool], declaration: VectorSearch, read: tuple[Expr, Sequence[Expr]]
) -> list[str]:
    """The WARNING of a table (``relation``, ``_index_warnings``) whose index serves a draw but not a filtered one with
    ``max_exact_rows`` unset (PRD-C21, ``probe_serves``): other tables inherit from it, else the database does not hold
    the key unique."""
    vectors, keys = read
    name = relation[0]
    if not await probe_serves(waits, declaration, vectors, None):
        why = (
            f'PostgreSQL marks {name} as a table others inherit from (INHERITS; after the last of them is dropped, '
            'until an ANALYZE of it)'
        )
        return [_measured(why, '', declaration)]
    if _of_children(keys) or await probe_serves(waits, declaration, vectors, keys[0]):
        return []
    named = cast('ColumnClause[object]', keys[0]).name
    return [_measured(f'the database does not hold the key {named} unique', _key_fix(named, relation), declaration)]


def _key_fix(key: str, relation: tuple[str, bool]) -> str:
    """What to do about a ``key`` the database does not hold unique (``_measured``). PostgreSQL refuses a unique
    index on a partitioned table that leaves out a partition column, as each partition's index knows its own rows alone
    (docs/databases.md, #739)."""
    name, partitioned = relation
    if not partitioned:
        return f'If its values are unique, add a unique constraint or index on {key} alone. '
    return (
        f'{name} is partitioned, and PostgreSQL takes a unique index there only over every partition column: add one '
        f'on {key} alone if it is the only partition column and its values are unique. '
    )


def _measured(why: str, fix: str, declaration: VectorSearch) -> str:
    """The WARNING of an index no probe can read (``_unprobed``), with its cause and, where there is one, the ``fix``
    that lets a probe read it. ``max_exact_rows`` gives exact answers up, so it is named for their time alone (#739)."""
    return (
        f'{why}, so the index on the vector column is not read for a filter that leaves more than '
        f'{declaration.exact_up_to:,} rows with a vector. {fix}As it is, the distance of each is computed, up to '
        f'{EXACT_CEILING:,}, and those answers are exact. Only where they take too long, set max_exact_rows, above '
        'which the index answers and can miss most of the nearest rows.'
    )


def relation_name(
    table: tuple[str | None, str], running: Engine | Connection | AsyncConnection | None, dialect: Dialect
) -> str:
    """A table's name, its schema and name, as the dialect quotes it, in the schema the connection's
    ``schema_translate_map`` gives it, as the requests read it."""
    schema, name = table
    schema = translated_schema(schema, running)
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
    spelled, type_name, held, kind = found
    if type_name not in _COLUMN_TYPES['halfvec'] or held not in (-1, declaration.dimensions):
        return _column_type_error(column, spelled, type_name, declaration), None
    return None, _column_warning((name, column), (spelled, type_name, held, kind), declaration)


def _column_type_error(column: str, spelled: str, type_name: str, declaration: VectorSearch) -> str:
    """The error of a vector column of a type no ``vector_type`` computes over, or of other dimensions (PRD-D25): a
    halfvec column under ``'vector'`` is named with its fix."""
    taken = ' or '.join(f'{name}({declaration.dimensions})' for name in _COLUMN_TYPES[declaration.vector_type])
    fix = 'declare the dimensions the column has'
    if type_name == 'halfvec' and declaration.vector_type == 'vector':
        fix = "declare vector_type='halfvec' for a halfvec column, with the dimensions it has"
    return f'the column {column} is {spelled}, and vector_search takes {taken}: {fix}.'


def _column_warning(named: tuple[str, str], found: tuple[str, str, int, str], declaration: VectorSearch) -> str | None:
    """The WARNING of a vector column whose requests work (PRD-D25): a halfvec column under ``'vector'`` (pgvector
    casts the query vector to halfvec, and an element halfvec cannot hold fails in the database), one without
    dimensions, or one of a view or another relation that is no table (``r`` a table, ``p`` a partitioned one); None
    for none. Its index is then not checked. ``named`` is the relation's name and the column's."""
    name, column = named
    spelled, type_name, held, kind = found
    if type_name not in _COLUMN_TYPES[declaration.vector_type]:
        return (
            f"the column {column} is {spelled}, and vector_type is 'vector': requests work, as pgvector casts the "
            'query vector to halfvec, but an element above 65504 fails in the database, and the index is not checked; '
            "declare vector_type='halfvec'."
        )
    if held == -1:
        return _without_dimensions(column, spelled, declaration)
    if kind not in ('r', 'p'):
        return f'{name} is no table but a view or another relation, so the index is not checked.'
    return None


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
    indexes: Sequence[Row[str, str, str, int, bool, bool]],
    settings: tuple[str | None, str | None],
) -> list[str]:
    """The WARNINGs of the indexes on the vector column (PRD-D25): none at all; none under the declared distance's
    operator class of ``vector_type`` over its dimensions, over what a draw orders by and without a WHERE clause; or
    each one that is with its own iterative scan off while the other's is on, whose short answers are kept."""
    if not indexes:
        return [
            f'the column {column} has no index, so above max_exact_rows the nearest rows sort every row the filters '
            'leave; that is right for a table that stays at or below max_exact_rows.'
        ]
    serving = _serving(declaration, indexes)
    if not serving:
        return [_unserved(column, declaration, indexes)]
    return _scan_findings(column, serving, settings)


def _unserved(column: str, declaration: VectorSearch, indexes: Sequence[Row[str, str, str, int, bool, bool]]) -> str:
    """The WARNING of a vector column whose indexes serve no draw (PRD-D25): each one's class and type, the class and
    type needed, and, where an index of the other ``vector_type``'s class and the dimensions serves every request, that
    declaration as the other fix."""
    vector_type, dimensions = declaration.vector_type, declaration.dimensions
    needed = f'{_operator_class(vector_type, declaration.distance)} over {vector_type}({dimensions})'
    other: VectorType = 'halfvec' if vector_type == 'vector' else 'vector'
    fix = f'build an index under {needed} without a WHERE clause'
    if (_operator_class(other, declaration.distance), dimensions, True, True) in {
        (opclass, *rest) for _, opclass, _, *rest in indexes
    }:
        fix += f", or declare vector_type='{other}', which the index there serves"
    return (
        f'the column {column} has an index under {_described(indexes)}, and the declared distance '
        f'{declaration.distance} needs {needed} (one with a WHERE clause serves only a request whose filters imply '
        f'it, and with max_exact_rows unset only above {EXACT_CEILING:,} matching rows): above max_exact_rows no index '
        f'serves the nearest rows, which sort every row the filters leave; {fix}.'
    )


def _described(indexes: Sequence[Row[str, str, str, int, bool, bool]]) -> str:
    """The vector column's indexes by operator class and type, one over another expression than the draw's or with a
    WHERE clause said so."""
    return ', '.join(
        sorted(
            {
                f'{opclass} over {spelled}{"" if drawn else " of another expression"}'
                f'{"" if whole else " with a WHERE clause"}'
                for _, opclass, spelled, _, whole, drawn in indexes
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
