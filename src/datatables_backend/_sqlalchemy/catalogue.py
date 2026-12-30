"""What a database's catalogue says of the tables a statement reads (PRD-C15). A cache is shared only where the database
itself confirms that each is a plain table, whose rows are the same for everybody. All else counts as a reason against
it: a view or a row policy, which may choose the rows by who asks, a name not found, one that several schemas hold, a
kind not known, a question that fails."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import nullcontext
from itertools import chain
import time
from typing import TYPE_CHECKING
from typing import NamedTuple
from typing import cast
from weakref import WeakKeyDictionary

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from .tables_read import bare
from .tables_read import tables_read

if TYPE_CHECKING:
    from collections.abc import Sequence
    from contextlib import AbstractContextManager

    from sqlalchemy.engine import Connection


#: The parts of a table's name, as a statement writes each
type _Name = tuple[str, ...]


class _Hit(NamedTuple):
    """An object that a name may stand for."""

    kind: str
    name: str
    is_default: bool  #: whether the name finds it on this connection, where it names no schema


_PLAIN, _UNKNOWN = 'table', 'unknown'
#: Beside ``_PLAIN``, each with why it keeps no cache
_WHY = {
    'view': 'it is a view, which may choose its rows by who asks',
    'synonym': 'it is a synonym, which may stand for a view or for a table with a row policy',
    'policy': 'a row policy decides who sees what',
    'mask': 'the database shows some users a mask in place of a value',
    'foreign': 'it is a foreign table or has one below it, of which the other database decides who sees what',
    'temporary': 'it is a temporary table, which may be another on each connection',
    'database': 'it is another database, which is not asked who sees what',
    'several': 'several schemas hold this name, and a connection may read any of them: name the schema in the table',
    'unsure': 'SQL Server does not show the user of the database whether a row policy decides who sees what',
    _UNKNOWN: 'the database does not confirm that it is a table',
}
_UNREAD = 'the library does not know which tables the SQL reads'

#: The server finds the name, as it does in the statement: by its own rules for case, for a name too long and for the
#: ``search_path``. A table is read with its partitions and heirs, any of which may be a foreign one
_POSTGRESQL = """
WITH RECURSIVE below (oid) AS (
  SELECT CAST(pg_catalog.to_regclass(CAST(:written AS text)) AS pg_catalog.oid)
  UNION SELECT i.inhrelid FROM pg_catalog.pg_inherits i JOIN below b ON b.oid = i.inhparent)
SELECT CASE
  WHEN n.nspname IN ('pg_catalog', 'information_schema') THEN 'unknown'
  WHEN c.relkind = 'v' THEN 'view'
  WHEN c.relrowsecurity THEN 'policy'
  WHEN EXISTS (SELECT 1 FROM below b JOIN pg_catalog.pg_class f ON f.oid = b.oid WHERE f.relkind = 'f') THEN 'foreign'
  WHEN c.relpersistence = 't' THEN 'temporary'
  WHEN c.relkind IN ('r', 'p', 'm') THEN 'table'
  ELSE 'unknown' END, c.relname, true
FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE c.oid = CAST(pg_catalog.to_regclass(CAST(:written AS text)) AS pg_catalog.oid)
UNION ALL SELECT 'several', o.relname, true
FROM pg_catalog.pg_class o JOIN pg_catalog.pg_class c ON c.relname = o.relname AND c.oid <> o.oid
WHERE c.oid = CAST(pg_catalog.to_regclass(CAST(:written AS text)) AS pg_catalog.oid)
AND o.relkind IN ('r', 'p', 'm', 'v', 'f') AND CAST(:parts AS integer) = 1
"""
#: As on PostgreSQL, ``OBJECT_ID`` finds the name. A user without the right to see definitions sees no policy, not even
#: that there is one
_SQL_SERVER = """
SELECT CASE
  WHEN o.type = 'V' THEN 'view'
  WHEN o.type = 'SN' THEN 'synonym'
  WHEN o.type <> 'U' THEN 'unknown'
  WHEN EXISTS (SELECT 1 FROM sys.security_predicates p JOIN sys.security_policies s ON s.object_id = p.object_id
    WHERE p.target_object_id = o.object_id AND s.is_enabled = 1 AND p.predicate_type_desc = 'FILTER') THEN 'policy'
  WHEN EXISTS (SELECT 1 FROM sys.masked_columns m WHERE m.object_id = o.object_id AND m.is_masked = 1) THEN 'mask'
  WHEN HAS_PERMS_BY_NAME(DB_NAME(), 'DATABASE', 'VIEW DEFINITION') = 1 THEN 'table'
  ELSE 'unsure' END, o.name, 1
FROM sys.objects o WHERE o.object_id = OBJECT_ID(:written)
UNION ALL SELECT 'several', o.name, 1 FROM sys.objects o JOIN sys.objects c ON c.name = o.name
WHERE c.object_id = OBJECT_ID(:written) AND o.object_id <> c.object_id AND o.type IN ('U', 'V', 'SN') AND :parts = 1
UNION ALL SELECT 'database', '', 1 WHERE DB_ID(:database) <> DB_ID()
"""
_MYSQL = """
SELECT CASE WHEN table_type IN ('BASE TABLE', 'SYSTEM VERSIONED') THEN 'table'
  WHEN table_type LIKE '%VIEW%' THEN 'view' WHEN table_type = 'TEMPORARY' THEN 'temporary' ELSE 'unknown' END,
  table_name, table_schema = DATABASE()
FROM information_schema.tables WHERE table_name = :name AND table_schema {schema}
"""
#: ``schema`` may be a database there, too
_DUCKDB = """
SELECT CASE WHEN o.temporary THEN 'temporary' WHEN d.type <> 'duckdb' THEN 'foreign' ELSE o.kind END, o.name,
  o.database_name = current_database() AND list_contains(current_schemas(true), o.schema_name)
FROM (SELECT 'view' AS kind, view_name AS name, schema_name, database_name, database_oid, temporary FROM duckdb_views()
  UNION ALL SELECT 'table', table_name, schema_name, database_name, database_oid, temporary FROM duckdb_tables()) o
JOIN duckdb_databases() d ON d.database_oid = o.database_oid
WHERE lower(o.name) = lower(:name) AND {schema}
"""
#: A policy is a hit of its own beside its table, and so are the names that a synonym may hide. Left out are the
#: synonyms of the database's own objects, as ``PATH``
_ORACLE = """
SELECT kind, name, DECODE(owner, SYS_CONTEXT('USERENV', 'CURRENT_SCHEMA'), 1, 'PUBLIC', 1, 0) FROM (
  SELECT 'view' AS kind, view_name AS name, owner FROM all_views
  UNION ALL SELECT DECODE(temporary, 'N', 'table', 'temporary'), table_name, owner FROM all_tables
  UNION ALL SELECT 'policy', object_name, object_owner FROM all_policies WHERE enable = 'YES'
  UNION ALL SELECT 'synonym', synonym_name, owner FROM all_synonyms s WHERE NOT EXISTS (
    SELECT 1 FROM all_users u WHERE u.username = s.table_owner AND u.oracle_maintained = 'Y'))
WHERE name = {name} AND {schema}
"""
#: Whose schemas hold no table of an app
_MYSQLS_OWN = "NOT IN ('mysql', 'sys', 'information_schema', 'performance_schema')"

#: Seconds until a name is asked again: a policy may be made while the app runs
_FRESH = 300.0
#: Of an app that writes ever new names: all are asked anew then
_MOST_KNOWN = 10_000

#: What each name stands for, and until when that is known
type _Known = dict[_Name, tuple[float, str]]
#: What was found of each name, by the pool of the engine
_KNOWN: WeakKeyDictionary[object, _Known] = WeakKeyDictionary()


def asks_behind(connection: Connection, statements: list[str]) -> str | None:
    """Why the rows of ``statements`` may differ by who asks, by a table in them that the database does not confirm to
    be a plain one, which the reason names; None for plain tables alone. The database is asked for a name once in five
    minutes."""
    dialect = connection.dialect.name
    read = frozenset(chain.from_iterable(tables_read(each, dialect) for each in statements))
    why = _UNREAD if None in read else _first_why(connection, sorted(filter(None, read)))
    return None if why is None else f'{why}. {_way_back(dialect)}'


def _way_back(dialect: str) -> str:
    """How the app has its cache again, for the line in the log."""
    given = (
        'To keep a cache here, give fetch() a cache_namespace: with what the database asks for in it, the tenant or '
        "the user, as cache_namespace=f'app:{tenant}', or, where every user sees the same rows, any name"
    )
    right = '. For a table without a row policy you can run GRANT VIEW DEFINITION TO the user of the database instead'
    return given + right if dialect == 'mssql' else given


def _first_why(connection: Connection, names: list[_Name]) -> str | None:
    kinds = ((name, _kind(connection, name)) for name in names)
    return next((f'{".".join(map(bare, name))}: {_WHY[kind]}' for name, kind in kinds if kind != _PLAIN), None)


def _known_of(connection: Connection) -> _Known:
    known = _KNOWN.setdefault(connection.engine.pool, {})
    if len(known) > _MOST_KNOWN:
        known.clear()
    return known


def _kind(connection: Connection, name: _Name) -> str:
    """What ``name`` stands for. What is not known or no longer fresh is asked, and known from then on."""
    now, known = time.monotonic(), _known_of(connection)
    until, kind = known.get(name, (0.0, _UNKNOWN))
    if until <= now:
        kind = _asked(connection, name)
        known[name] = now + _FRESH, kind
    return kind


def _asked(connection: Connection, name: _Name) -> str:
    """What the database says that ``name`` is; ``_UNKNOWN`` where it cannot be asked, or is none known."""
    find = _FIND.get(connection.dialect.name)
    if find is None:
        return _UNKNOWN
    try:
        with _apart(connection):
            return _judged(find(connection, name), name)
    except SQLAlchemyError:
        return _UNKNOWN


def _judged(hits: list[_Hit], name: _Name) -> str:
    """The kind of the only one of ``hits``: of several that differ by case alone, the one that is written so."""
    exact = list(filter(lambda hit: hit.name == bare(name[-1]), hits)) or hits
    others = filter(lambda kind: kind != _PLAIN, (hit.kind for hit in exact))
    return next(others, None) or _of_tables(exact, is_bare=len(name) == 1)


def _of_tables(hits: list[_Hit], *, is_bare: bool) -> str:
    if len(hits) > 1:
        return 'several'
    return _PLAIN if any(hit.is_default or not is_bare for hit in hits) else _UNKNOWN


def _apart(connection: Connection) -> AbstractContextManager[object]:
    """A savepoint on PostgreSQL, where a statement that fails would end the app's transaction."""
    alone = connection.dialect.name != 'postgresql' or getattr(connection.connection, 'autocommit', False) is True
    return nullcontext() if alone else connection.begin_nested()


def _of_postgresql(connection: Connection, name: _Name) -> list[_Hit]:
    return _hits(connection, _POSTGRESQL, written='.'.join(name), parts=len(name))


def _of_sql_server(connection: Connection, name: _Name) -> list[_Hit]:
    """A name of three parts starts with a database, one of four with a server."""
    written = '.'.join(part and f'[{bare(part).replace("]", "]]")}]' for part in name)
    given: dict[str, object] = {'database': None, **_given(name)}
    if 'server' in given:
        return [_Hit('database', '', False)]
    return _hits(connection, _SQL_SERVER, written=written, parts=len(name), database=given['database'])


def _of_mysql(connection: Connection, name: _Name) -> list[_Hit]:
    schema = _MYSQLS_OWN if len(name) == 1 else '= :schema'
    return _hits(connection, _MYSQL.format(schema=schema), **_given(name))


def _of_duckdb(connection: Connection, name: _Name) -> list[_Hit]:
    wheres = {
        1: 'true',
        2: '(lower(o.schema_name) = lower(:schema) OR lower(o.database_name) = lower(:schema))',
        3: 'lower(o.schema_name) = lower(:schema) AND lower(o.database_name) = lower(:database)',
    }
    return _hits(connection, _DUCKDB.format(schema=wheres[len(name)]), **_given(name)) if len(name) in wheres else []


def _of_oracle(connection: Connection, name: _Name) -> list[_Hit]:
    """A name without quotes is in capitals there, as the database makes them."""
    *schemas, last = name
    schema = f'owner = {_folded(schemas[-1], ":schema")}' if schemas else '1 = 1'
    return _hits(connection, _ORACLE.format(name=_folded(last, ':name'), schema=schema), **_given(name))


def _folded(part: str, value: str) -> str:
    return value if part[0] == '"' else f'UPPER({value})'


def _given(name: _Name) -> dict[str, object]:
    return dict(zip(('name', 'schema', 'database', 'server'), map(bare, reversed(name)), strict=False))


def _of_sqlite(connection: Connection, name: _Name) -> list[_Hit]:
    """A name without a schema is of the first database that has it: the temporary one, the main one, one attached."""
    schemas = _databases_of_sqlite(connection) if len(name) == 1 else [bare(name[0])]
    nothing: list[_Hit] = []
    return next(filter(None, (_in_sqlite(connection, schema, bare(name[-1])) for schema in schemas)), nothing)


def _in_sqlite(connection: Connection, schema: str, name: str) -> list[_Hit]:
    written = connection.dialect.identifier_preparer.quote_identifier(schema)
    kind = "'temporary'" if schema.lower() == 'temp' else 'type'
    return _hits(
        connection,
        f"SELECT CASE type WHEN 'table' THEN {kind} ELSE type END, name, 1 FROM {written}.sqlite_master "  # noqa: S608  # quoted
        "WHERE type IN ('table', 'view') AND name = :name COLLATE NOCASE",
        name=name,
    )


def _databases_of_sqlite(connection: Connection) -> list[str]:
    found = _hits(connection, "SELECT '', name, 1 FROM pragma_database_list ORDER BY seq")
    return sorted((hit.name for hit in found), key=lambda name: name != 'temp')


def _hits(connection: Connection, statement: str, **given: object) -> list[_Hit]:
    rows = cast('Sequence[Sequence[object]]', connection.execute(text(statement), given).all())
    return [_Hit(str(kind), str(name), bool(is_default)) for kind, name, is_default in rows]


_FIND: dict[str, Callable[[Connection, _Name], list[_Hit]]] = {
    'postgresql': _of_postgresql,
    'mssql': _of_sql_server,
    'mysql': _of_mysql,
    'mariadb': _of_mysql,
    'duckdb': _of_duckdb,
    'oracle': _of_oracle,
    'sqlite': _of_sqlite,
}
