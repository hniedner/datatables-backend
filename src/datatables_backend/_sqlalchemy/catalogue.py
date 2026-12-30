"""What a database's catalogue says of the names in a statement (PRD-C15): whether each is a plain table, whose rows are
the same for everybody. A view or a row policy may choose the rows by who asks, which the statement does not show."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterator
from collections.abc import Mapping
from contextlib import nullcontext
from itertools import chain
import time
from typing import TYPE_CHECKING
from typing import NamedTuple
from typing import cast
from weakref import WeakKeyDictionary

from sqlalchemy import bindparam
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from .session import databases_in
from .session import names_in
from .session import tables_in

if TYPE_CHECKING:
    from collections.abc import Sequence
    from contextlib import AbstractContextManager

    from sqlalchemy.engine import Connection

    from .session import Name


class _Thing(NamedTuple):
    """What a name stands for that is no plain table."""

    schemas: tuple[str, ...]  #: by any of which a statement may name it, in lower case
    is_default: bool  #: whether a name without a schema finds it
    kind: str


#: The columns of each statement: the schema, the database, whether a bare name finds it, its name and its kind. What a
#: view reads is not asked: a database may hide it from this user, cut its text or keep it in another database
_VIEWS = (
    "SELECT table_schema, table_schema, table_schema = DATABASE(), table_name, 'view' "
    "FROM information_schema.tables WHERE table_type LIKE '%VIEW%' AND lower(table_name) IN :names"
)
_STATEMENTS = {
    'mysql': _VIEWS,
    'mariadb': _VIEWS,
    'duckdb': (
        'SELECT schema_name, database_name, schema_name = current_schema() AND database_name = current_database(), '
        "view_name, 'view' FROM duckdb_views() WHERE NOT internal AND lower(view_name) IN :names"
    ),
    'postgresql': (
        'SELECT n.nspname, current_database(), pg_catalog.pg_table_is_visible(c.oid), c.relname, '
        "CASE WHEN c.relrowsecurity THEN 'policy' WHEN c.relkind = 'f' THEN 'foreign' ELSE 'view' END "
        'FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace '
        "WHERE (c.relkind IN ('v', 'f') OR c.relrowsecurity) "
        "AND n.nspname NOT IN ('pg_catalog', 'information_schema') AND lower(c.relname) IN :names"
    ),
    'mssql': (
        "SELECT SCHEMA_NAME(v.schema_id), DB_NAME(), IIF(v.schema_id IN (SCHEMA_ID(), 1), 1, 0), v.name, 'view' "
        'FROM sys.views v WHERE lower(v.name) IN :names '
        'UNION ALL SELECT SCHEMA_NAME(o.schema_id), DB_NAME(), IIF(o.schema_id IN (SCHEMA_ID(), 1), 1, 0), o.name, '
        "'policy' FROM sys.security_predicates p "
        'JOIN sys.security_policies s ON s.object_id = p.object_id AND s.is_enabled = 1 '
        "JOIN sys.objects o ON o.object_id = p.target_object_id WHERE p.predicate_type_desc = 'FILTER' "
        'AND lower(o.name) IN :names '
        'UNION ALL SELECT SCHEMA_NAME(y.schema_id), DB_NAME(), IIF(y.schema_id IN (SCHEMA_ID(), 1), 1, 0), y.name, '
        "'synonym' FROM sys.synonyms y WHERE lower(y.name) IN :names "
        # a user without the right to see definitions sees no policy either, not even that there is one
        'UNION ALL SELECT SCHEMA_NAME(t.schema_id), DB_NAME(), IIF(t.schema_id IN (SCHEMA_ID(), 1), 1, 0), t.name, '
        "'unsure' FROM sys.tables t WHERE HAS_PERMS_BY_NAME(DB_NAME(), 'DATABASE', 'VIEW DEFINITION') = 0 "
        'AND lower(t.name) IN :names '
        "UNION ALL SELECT DB_NAME(), DB_NAME(), 0, h.name, 'here' "
        'FROM (SELECT name FROM sys.schemas UNION ALL SELECT DB_NAME()) h WHERE lower(h.name) IN :names'
    ),
    'oracle': (
        "SELECT owner, NULL, DECODE(owner, SYS_CONTEXT('USERENV', 'CURRENT_SCHEMA'), 1, 0), view_name, 'view' "
        'FROM all_views WHERE lower(view_name) IN :names '
        "UNION ALL SELECT object_owner, NULL, DECODE(object_owner, SYS_CONTEXT('USERENV', 'CURRENT_SCHEMA'), 1, 0), "
        "object_name, 'policy' FROM all_policies WHERE enable = 'YES' AND sel = 'YES' "
        'AND lower(object_name) IN :names '
        "UNION ALL SELECT owner, NULL, DECODE(owner, SYS_CONTEXT('USERENV', 'CURRENT_SCHEMA'), 1, 'PUBLIC', 1, 0), "
        "synonym_name, 'synonym' FROM all_synonyms s WHERE lower(synonym_name) IN :names "
        # the database's own, as PATH, whose names an app's columns have too
        "AND NOT EXISTS (SELECT 1 FROM all_users u WHERE u.username = s.table_owner AND u.oracle_maintained = 'Y')"
    ),
}
_WHY = {
    'view': 'it is a view, which may choose its rows by who asks',
    'synonym': 'it is a synonym, which may stand for a view or for a table with a row policy',
    'policy': 'a row policy decides who sees what',
    'foreign': 'it is a foreign table, of which the other database decides who sees what',
    'unsure': 'SQL Server does not show the user of the database whether a row policy decides who sees what',
}
_SQLITE = "SELECT lower(name), type FROM {}.sqlite_master WHERE type IN ('table', 'view') AND lower(name) IN :names"
#: As many names as one statement holds: Oracle takes no longer list
_AT_ONCE = 500
#: Seconds until a name is asked again: a policy may be made while the app runs
_FRESH = 300.0
#: Of an app that writes ever new names: all are asked anew then
_MOST_KNOWN = 10_000

type _Known = dict[str, tuple[float, tuple[_Thing, ...]]]
#: Of every name of a statement, in lower case
type _Found = Mapping[str, tuple[_Thing, ...]]
_NEVER: tuple[float, tuple[_Thing, ...]] = (0.0, ())
#: What was found of each name, by the pool of the engine
_KNOWN: WeakKeyDictionary[object, _Known] = WeakKeyDictionary()


def asks_behind(connection: Connection, statements: list[str], schemas: Mapping[str, str]) -> str | None:
    """Why the rows of ``statements`` may differ by who asks, by a name in them that stands for no plain table, which
    the reason holds as they do; None for plain tables alone. ``schemas`` is the ``schema_translate_map`` they run
    under. The database is asked for a name once in five minutes, and what it does not tell is a reason too."""
    try:
        why = _said(connection, statements, schemas)
    except SQLAlchemyError:
        read = frozenset(chain.from_iterable(map(tables_in, statements)))
        why = f'{", ".join(sorted(read))}: the database could not be asked what it is'
    return None if why is None else f'{why}. {_way_back(connection.dialect.name)}'


def _said(connection: Connection, statements: list[str], schemas: Mapping[str, str]) -> str | None:
    dialect = connection.dialect.name
    named = _names(statements, schemas, dialect)
    elsewhere = _databases(statements, schemas) if dialect == 'mssql' else []
    found = _found(connection, sorted({each.name for each in named.union(elsewhere)}))
    return _first_why(found, named) or _in_another(found, elsewhere)


def _way_back(dialect: str) -> str:
    """How the app has its cache again, for the line in the log."""
    given = (
        'To keep a cache here, give fetch() a cache_namespace: with what the database asks for in it, the tenant or '
        "the user, as cache_namespace=f'app:{tenant}', or, where every user sees the same rows, any name"
    )
    right = '. For a table without a row policy you can run GRANT VIEW DEFINITION TO the user of the database instead'
    return given + right if dialect == 'mssql' else given


def _known_of(connection: Connection) -> _Known:
    known = _KNOWN.setdefault(connection.engine.pool, {})
    if len(known) > _MOST_KNOWN:
        known.clear()
    return known


def _names(statements: list[str], schemas: Mapping[str, str], dialect: str) -> frozenset[Name]:
    """The names in ``statements``, also by the schema that each runs under: of ``other.dbo``, which names a database
    too, by the last."""
    named = frozenset(chain.from_iterable(names_in(each, dialect) for each in statements))
    whole = {name._replace(schema=schemas[name.schema]) for name in named if name.schema in schemas}
    return named | whole | {name._replace(schema=name.schema.rpartition('.')[2]) for name in whole}


def _databases(statements: list[str], schemas: Mapping[str, str]) -> list[Name]:
    """What may name another database of SQL Server in ``statements``, or in a schema they run under."""
    written = [*statements, *(f'{schema}.x' for schema in schemas.values())]
    return sorted({each for each in chain.from_iterable(map(databases_in, written)) if each.name not in schemas})


def _first_why(found: _Found, named: frozenset[Name]) -> str | None:
    whys = ((name.written, _why(found, name)) for name in sorted(named))
    return next((f'{written}: {why}' for written, why in whys if why), None)


def _why(found: _Found, name: Name) -> str | None:
    kinds = (each.kind for each in found[name.name] if _is(each, name))
    return next(filter(None, map(_WHY.get, kinds)), None)


def _is(thing: _Thing, name: Name) -> bool:
    return name.schema in thing.schemas if name.schema else thing.is_default


def _in_another(found: _Found, databases: list[Name]) -> str | None:
    """The first of ``databases`` that is neither the one of the connection nor a schema in it, which is not asked."""
    others = (name.written for name in databases if all(each.kind != 'here' for each in found[name.name]))
    return next((f'{written}: it is another database, which is not asked who sees what' for written in others), None)


def _found(connection: Connection, names: list[str]) -> _Found:
    """What each of ``names`` stands for. What is not known or no longer fresh is asked, and known from then on."""
    now, known = time.monotonic(), _known_of(connection)
    held = {name: known.get(name, _NEVER) for name in names}
    fresh = _fresh(connection, [name for name in names if held[name][0] <= now], now + _FRESH)
    known.update(fresh)  # another thread may empty it meanwhile
    return {name: things for name, (_, things) in (held | fresh).items()}


def _fresh(connection: Connection, names: list[str], until: float) -> _Known:
    if not names:
        return {}
    asked = _asked(connection, names)
    return {name: (until, tuple(asked[name])) for name in names}


def _apart(connection: Connection) -> AbstractContextManager[object]:
    """A savepoint on PostgreSQL, where a statement that fails would end the app's transaction."""
    alone = connection.dialect.name != 'postgresql' or getattr(connection.connection, 'autocommit', False) is True
    return nullcontext() if alone else connection.begin_nested()


def _asked(connection: Connection, names: list[str]) -> Mapping[str, list[_Thing]]:
    """What each of ``names``, in lower case, stands for but a plain table; nothing on a database that is not known."""
    asked = _of_sqlite if connection.dialect.name == 'sqlite' else _of_the_rest
    found: defaultdict[str, list[_Thing]] = defaultdict(list)
    with _apart(connection):
        for name, thing in chain.from_iterable(asked(connection, each) for each in _in_parts(names)):
            found[name].append(thing)
    return found


def _in_parts(names: list[str]) -> Iterator[list[str]]:
    return (names[at : at + _AT_ONCE] for at in range(0, len(names), _AT_ONCE))


def _of_the_rest(connection: Connection, names: list[str]) -> Iterator[tuple[str, _Thing]]:
    statement = _STATEMENTS.get(connection.dialect.name)
    for schema, database, is_default, name, kind in _rows(connection, statement, names) if statement else ():
        schemas = tuple(str(each).lower() for each in (schema, database) if each)
        yield str(name).lower(), _Thing(schemas, bool(is_default), str(kind))


def _of_sqlite(connection: Connection, names: list[str]) -> Iterator[tuple[str, _Thing]]:
    """A name without a schema is of the first database that has it: the temporary one, the main one, one attached."""
    taken: set[object] = set()
    for schema in _databases_of_sqlite(connection):
        written = connection.dialect.identifier_preparer.quote_identifier(schema)
        rows = _rows(connection, _SQLITE.format(written), names)
        for name, kind in rows:
            yield str(name), _Thing((schema.lower(),), name not in taken, str(kind))
        taken.update(row[0] for row in rows)


def _databases_of_sqlite(connection: Connection) -> list[str]:
    names = [str(row[0]) for row in _rows(connection, 'SELECT name FROM pragma_database_list ORDER BY seq')]
    return sorted(names, key=lambda name: name != 'temp')


def _rows(connection: Connection, statement: str, names: list[str] | None = None) -> Sequence[Sequence[object]]:
    asked = text(statement)
    if names is not None:
        asked = asked.bindparams(bindparam('names', names, expanding=True))
    return cast('Sequence[Sequence[object]]', connection.execute(asked).all())
