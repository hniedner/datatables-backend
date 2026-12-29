"""What a database's catalogue says of the names in a statement (PRD-C15): whether a view or a row policy behind one of
them may choose the rows by who asks, which the statement itself does not show."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterator
from collections.abc import Mapping
from contextlib import nullcontext
from itertools import chain
import logging
import time
from typing import TYPE_CHECKING
from typing import NamedTuple
from typing import cast
from weakref import WeakKeyDictionary

from sqlalchemy import bindparam
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from .session import asks_the_session
from .session import defined
from .session import names_in
from .session import tables_in

if TYPE_CHECKING:
    from collections.abc import Sequence
    from contextlib import AbstractContextManager

    from sqlalchemy.engine import Connection

    from .session import Name

log = logging.getLogger('datatables_backend')


class _Thing(NamedTuple):
    """A view, a synonym or a table with a row policy."""

    schemas: tuple[str, ...]  #: by any of which a statement may name it, in lower case
    is_default: bool  #: whether a name without a schema finds it
    asks: str | None  #: why its rows may differ by who asks, if its own definition tells
    reads: frozenset[Name]  #: what its definition reads


#: The columns of each statement: the schema, the database, whether a bare name finds it, its name, its kind, and the
#: text held of it: a view's definition, a synonym's target; none for a policy, nor where the user may not read it
_INFORMATION_SCHEMA = (
    "SELECT table_schema, table_schema, table_schema = DATABASE(), table_name, 'view', view_definition "
    'FROM information_schema.views WHERE lower(table_name) IN :names'
)
_STATEMENTS = {
    'mysql': _INFORMATION_SCHEMA,
    'mariadb': _INFORMATION_SCHEMA,
    'duckdb': (
        'SELECT schema_name, database_name, schema_name = current_schema() AND database_name = current_database(), '
        "view_name, 'view', sql FROM duckdb_views() WHERE NOT internal AND lower(view_name) IN :names"
    ),
    'postgresql': (
        'SELECT n.nspname, current_database(), pg_catalog.pg_table_is_visible(c.oid), c.relname, '
        "CASE WHEN c.relrowsecurity THEN 'policy' ELSE 'view' END, "
        "CASE WHEN c.relkind = 'v' THEN pg_catalog.pg_get_viewdef(c.oid) END "
        'FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace '
        "WHERE (c.relkind = 'v' OR c.relrowsecurity) AND n.nspname NOT IN ('pg_catalog', 'information_schema') "
        'AND lower(c.relname) IN :names'
    ),
    'mssql': (
        'SELECT SCHEMA_NAME(v.schema_id), DB_NAME(), IIF(v.schema_id IN (SCHEMA_ID(), 1), 1, 0), v.name, '
        "'view', OBJECT_DEFINITION(v.object_id) FROM sys.views v WHERE lower(v.name) IN :names "
        'UNION ALL SELECT SCHEMA_NAME(o.schema_id), DB_NAME(), IIF(o.schema_id IN (SCHEMA_ID(), 1), 1, 0), o.name, '
        "'policy', NULL FROM sys.security_predicates p "
        'JOIN sys.security_policies s ON s.object_id = p.object_id AND s.is_enabled = 1 '
        "JOIN sys.objects o ON o.object_id = p.target_object_id WHERE p.predicate_type_desc = 'FILTER' "
        'AND lower(o.name) IN :names '
        'UNION ALL SELECT SCHEMA_NAME(y.schema_id), DB_NAME(), IIF(y.schema_id IN (SCHEMA_ID(), 1), 1, 0), y.name, '
        "'synonym', y.base_object_name FROM sys.synonyms y WHERE lower(y.name) IN :names "
        # a user without the right to see definitions sees no policy either, not even that there is one
        'UNION ALL SELECT SCHEMA_NAME(t.schema_id), DB_NAME(), IIF(t.schema_id IN (SCHEMA_ID(), 1), 1, 0), t.name, '
        "'table', NULL FROM sys.tables t WHERE HAS_PERMS_BY_NAME(DB_NAME(), 'DATABASE', 'VIEW DEFINITION') = 0 "
        'AND lower(t.name) IN :names'
    ),
    'oracle': (
        "SELECT owner, NULL, DECODE(owner, SYS_CONTEXT('USERENV', 'CURRENT_SCHEMA'), 1, 0), view_name, "
        "'view', text_vc FROM all_views WHERE lower(view_name) IN :names "
        "UNION ALL SELECT object_owner, NULL, DECODE(object_owner, SYS_CONTEXT('USERENV', 'CURRENT_SCHEMA'), 1, 0), "
        "object_name, 'policy', NULL FROM all_policies WHERE enable = 'YES' AND sel = 'YES' "
        'AND lower(object_name) IN :names '
        "UNION ALL SELECT owner, NULL, DECODE(owner, SYS_CONTEXT('USERENV', 'CURRENT_SCHEMA'), 1, 'PUBLIC', 1, 0), "
        "synonym_name, 'synonym', table_owner || '.' || table_name FROM all_synonyms "
        "WHERE lower(synonym_name) IN :names AND table_owner <> 'SYS'"
    ),
}
#: Why a name of a kind keeps nothing where the database holds no text of it, or shows none
_WITHOUT_A_TEXT = {
    'policy': 'a row policy decides who sees what',
    'table': 'SQL Server does not show the user of the database whether a row policy decides who sees what',
}
_SQLITE = (
    "SELECT lower(name), type, sql FROM {}.sqlite_master WHERE type IN ('table', 'view') AND lower(name) IN :names"
)
#: As many names as one statement holds: Oracle takes no longer list
_AT_ONCE = 500
#: Seconds until a name is asked again: a policy may be made while the app runs
_FRESH = 300.0
#: Of an app that writes ever new names: all are asked anew then
_MOST_KNOWN = 10_000

type _Known = dict[str, tuple[float, tuple[_Thing, ...]]]
_NEVER: tuple[float, tuple[_Thing, ...]] = (0.0, ())
#: What was found of each name, by the pool of the engine
_KNOWN: WeakKeyDictionary[object, _Known] = WeakKeyDictionary()


def asks_behind(connection: Connection, statements: list[str], schemas: Mapping[str, str]) -> str | None:
    """Why the rows of ``statements`` may differ by who asks, by what stands behind a name in them, which the reason
    holds as they do; None for nothing. ``schemas`` is the ``schema_translate_map`` they run under. The database is
    asked for a name once in five minutes, and what it does not tell is a reason too."""
    known = _known_of(connection)
    named = frozenset(chain.from_iterable(names_in(each, connection.dialect.name) for each in statements))
    named |= _translated(named, schemas)
    try:
        _learn(connection, known, named)
    except SQLAlchemyError:
        read = frozenset(chain.from_iterable(map(tables_in, statements)))
        why = f'{", ".join(sorted(read))}: the database could not be asked what it is'
    else:
        why = _first_why(known, named)
    return None if why is None else f'{why}. {_way_back(connection.dialect.name)}'


def _way_back(dialect: str) -> str:
    """How the app has its cache again, for the line in the log."""
    given = (
        'To keep a cache here, give fetch() a cache_namespace with what the database asks for in it, the tenant or the '
        "user: cache_namespace=f'app:{tenant}'"
    )
    right = '; or, where the table has no row policy, run GRANT VIEW DEFINITION TO the user of the database'
    return given + right if dialect == 'mssql' else given


def _known_of(connection: Connection) -> _Known:
    known = _KNOWN.setdefault(connection.engine.pool, {})
    if len(known) > _MOST_KNOWN:
        known.clear()
    return known


def _translated(named: frozenset[Name], schemas: Mapping[str, str]) -> frozenset[Name]:
    return frozenset(name._replace(schema=schemas[name.schema]) for name in named if name.schema in schemas)


def _first_why(known: _Known, named: frozenset[Name]) -> str | None:
    whys = ((name.written, _why(known, name, set())) for name in sorted(named))
    return next((f'{written}: {why}' for written, why in whys if why), None)


def _learn(connection: Connection, known: _Known, named: frozenset[Name]) -> None:
    """Ask for what is not ``known`` of ``named``, and for what the views and synonyms among them read."""
    while new := _not_known(known, named):
        with _apart(connection):
            found = _asked(connection, new)
        until = time.monotonic() + _FRESH
        known.update({name: (until, tuple(found[name])) for name in new})
        named = frozenset(chain.from_iterable(thing.reads for thing in chain.from_iterable(found.values())))


def _not_known(known: _Known, named: frozenset[Name]) -> list[str]:
    now = time.monotonic()
    return sorted({name.name for name in named if known.get(name.name, _NEVER)[0] <= now})


def _apart(connection: Connection) -> AbstractContextManager[object]:
    """A savepoint on PostgreSQL, where a statement that fails would end the app's transaction."""
    alone = connection.dialect.name != 'postgresql' or getattr(connection.connection, 'autocommit', False) is True
    return nullcontext() if alone else connection.begin_nested()


def _asked(connection: Connection, names: list[str]) -> Mapping[str, list[_Thing]]:
    """What stands behind each of ``names``, in lower case; nothing on a database that is not known."""
    asked = _of_sqlite if connection.dialect.name == 'sqlite' else _of_the_rest
    found: defaultdict[str, list[_Thing]] = defaultdict(list)
    for at in range(0, len(names), _AT_ONCE):
        for name, thing in asked(connection, names[at : at + _AT_ONCE]):
            found[name].append(thing)
    return found


def _of_the_rest(connection: Connection, names: list[str]) -> Iterator[tuple[str, _Thing]]:
    dialect = connection.dialect.name
    statement = _STATEMENTS.get(dialect)
    for schema, database, is_default, name, kind, held in _rows(connection, statement, names) if statement else ():
        schemas = tuple(str(each).lower() for each in (schema, database) if each)
        yield str(name).lower(), _thing(dialect, schemas, str(kind), held, is_default=bool(is_default))


def _of_sqlite(connection: Connection, names: list[str]) -> Iterator[tuple[str, _Thing]]:
    """A name without a schema is of the first database that has it: the temporary one, the main one, one attached."""
    taken: set[object] = set()
    for schema in _databases_of_sqlite(connection):
        written = connection.dialect.identifier_preparer.quote_identifier(schema)
        rows = _rows(connection, _SQLITE.format(written), names)
        for name, held in _views_of(rows):
            yield name, _thing('sqlite', (schema.lower(),), 'view', held, is_default=name not in taken)
        taken.update(row[0] for row in rows)


def _views_of(rows: Sequence[Sequence[object]]) -> list[tuple[str, object]]:
    return [(str(name), held) for name, kind, held in rows if kind == 'view']


def _databases_of_sqlite(connection: Connection) -> list[str]:
    names = [str(row[0]) for row in _rows(connection, 'SELECT name FROM pragma_database_list ORDER BY seq')]
    return sorted(names, key=lambda name: name != 'temp')


def _rows(connection: Connection, statement: str, names: list[str] | None = None) -> Sequence[Sequence[object]]:
    asked = text(statement)
    if names is not None:
        asked = asked.bindparams(bindparam('names', names, expanding=True))
    return cast('Sequence[Sequence[object]]', connection.execute(asked).all())


def _thing(dialect: str, schemas: tuple[str, ...], kind: str, held: object, *, is_default: bool) -> _Thing:
    if not held:
        why = _WITHOUT_A_TEXT.get(kind, 'a view whose definition the database does not show this user')
        return _Thing(schemas, is_default, why, frozenset())
    select = defined(str(held))
    read = names_in(select, dialect)
    # a name without a schema is of the view's own, or of the default one
    read |= _translated(read, {'': schemas[0]})
    return _Thing(schemas, is_default, _asked_by(select, dialect) if kind == 'view' else None, read)


def _asked_by(select: str, dialect: str) -> str | None:
    asked = asks_the_session(select, dialect)
    return None if asked is None else f'a view with {asked}'


def _why(known: _Known, name: Name, seen: set[Name]) -> str | None:
    """Why the rows of what ``name`` names may differ by who asks, itself or by what it reads."""
    if name in seen:
        return None
    seen.add(name)
    whys = (each.asks or _read_by(known, each, seen) for each in known.get(name.name, _NEVER)[1] if _is(each, name))
    return next(filter(None, whys), None)


def _is(thing: _Thing, name: Name) -> bool:
    return name.schema in thing.schemas if name.schema else thing.is_default


def _read_by(known: _Known, thing: _Thing, seen: set[Name]) -> str | None:
    return next(filter(None, (_why(known, each, seen) for each in sorted(thing.reads))), None)
