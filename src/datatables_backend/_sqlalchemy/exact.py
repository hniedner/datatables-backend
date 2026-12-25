"""Search by meaning on the databases that answer every request exact, with no index unless the table asks for
Oracle's (``IndexDraw``) (PRD-D25, PRD-C21, decisions
030, 034, 035, 037 and 038): SQLite with sqlite-vec, DuckDB, Oracle, MariaDB and SQL Server 2025. Each is an
``ExactEngine``, what the draw, the page and the check read of it; which databases run a search by meaning, and what
each refuses, is ``unanswered``'s, and what a server cannot run, ``incapable``'s.
PostgreSQL's draws, the exact one and the one an index serves, are ``vector``'s and ``pgvector``'s."""

from __future__ import annotations

from dataclasses import dataclass
from dataclasses import field
import math
from typing import TYPE_CHECKING
from typing import cast

from ..protocol import SchemaError
from . import duckdb_vec
from . import mariadb_vec
from . import mssql_vec
from . import oracle_index
from . import oracle_vec
from . import sqlite_vec
from .vector import a_number
from .vector import in_array
from .vector import in_list

if TYPE_CHECKING:
    from collections.abc import Awaitable
    from collections.abc import Callable
    from collections.abc import Iterable
    from collections.abc import Mapping
    from collections.abc import Sequence

    from sqlalchemy.engine import Dialect
    from sqlalchemy.sql import FromClause
    from sqlalchemy.sql import Select
    from sqlalchemy.sql.elements import ColumnElement
    from sqlalchemy.types import TypeEngine

    from ..columns import VectorSearch
    from .running import Waits
    from .stored import Expr
    from .stored import RowsSelect
    from .vector import Query


def _limited(drawn: RowsSelect, top_k: int) -> Select[object]:
    """The ``top_k`` nearest of ``drawn``'s keys ``k`` and distances ``d``, ``ORDER BY d NULLS LAST, k LIMIT top_k``
    (SQLite, DuckDB): each orders by the label, so the distance is computed once a row."""
    selected = drawn.selected_columns
    return cast('Select[object]', drawn.order_by(selected.d.nulls_last(), selected.k).limit(top_k))


@dataclass(frozen=True)
class IndexDraw:
    """What a database that answers exact runs from its vector index above a ``max_exact_rows`` the table sets
    (PRD-C21, #691): Oracle, whose own exact answer stands behind each."""

    #: The rows nearest by the distance alone of a statement of keys and distances, their number given
    nearest: Callable[[RowsSelect, int], RowsSelect]
    #: Whether a probe can take an index and finds each of its rows again, the stored key and vector columns given
    probe_serves: Callable[..., Awaitable[bool]]
    #: ``check_vector_search``'s finding of a column without such an index
    check: Callable[[Waits, VectorSearch, FromClause], Awaitable[bool]]


@dataclass(frozen=True)
class ExactEngine:
    """A database whose every search by meaning is exact (PRD-C21): no count decides a side and ``max_exact_rows``
    changes nothing, but where it has an ``index`` draw and the table sets one; a draw's rows whose distance is no
    number are dropped when read (``drawn_keys``)."""

    #: The database as a message names it
    name: str
    #: What it cannot answer of a declaration, each with its message (PRD-D25)
    refusals: tuple[tuple[Callable[[VectorSearch], bool], str], ...]
    #: A row's distance to the query vector, its vector column given
    distance: Callable[[Query, Expr], ColumnElement[float]]
    #: Whether a distance is usable: a number (neither NULL nor NaN)
    usable: Callable[[ColumnElement[float]], ColumnElement[bool]]
    #: Under child vectors, the draw's keys and distances grouped to one per key, its least
    nearest_children: Callable[[RowsSelect], RowsSelect]
    #: The rows whose key is among a draw's keys, the key column and its stored type given (``NEAREST_KEYS``)
    in_draw: Callable[[Expr, TypeEngine[object]], ColumnElement[bool]]
    #: Whether a draw reads its keys as the driver reads them (one JSON array on SQLite), else in the stored type
    raw_keys: bool
    #: Whether a grouped statement needs a barrier against folding its subquery in (SQLite's ``LIMIT -1``)
    unflattened: bool
    #: ``check_vector_search``'s findings
    check: Callable[[Waits, VectorSearch, FromClause], Awaitable[bool]]
    #: The draw's statement over a ``RowsSelect`` of keys ``k`` and distances ``d``, its ``top_k`` given
    #: (``exact_draw``; on Oracle ``oracle_vec.nearest_first``)
    nearest_first: Callable[[RowsSelect, int], Select[object]] = _limited
    #: The keys a statement binds as ``NEAREST_KEYS``, a draw's given: on Oracle padded (``oracle_vec.padded``)
    bound_keys: Callable[[Sequence[object]], list[object]] = list
    #: The drivers of its dialect it runs no search by meaning on, each with its message
    refused_drivers: Mapping[str, str] = field(default_factory=dict[str, str])
    #: The rows whose key is among a query text alone's keys (PRD-F50), where they differ from ``in_draw``'s: on SQL
    #: Server an ``IN`` list, as before the vectors
    in_text_draw: Callable[[Expr, TypeEngine[object]], ColumnElement[bool]] | None = None
    #: Whether the server runs a search by meaning, the message where it does not, read before a query vector's first
    #: statement (SQL Server before 2025: ``mssql_vec.has_vectors``)
    capable: Callable[[Waits], Awaitable[str | None]] | None = None
    #: Whether a row's vector takes part, the declaration and the vector column given: not NULL, and on SQL Server
    #: under cosine no zero vector (``mssql_vec.has_vector``)
    has_vector: Callable[[VectorSearch, Expr], ColumnElement[bool]] = lambda _, vectors: vectors.is_not(None)
    #: The rows of a statement whose distance ``d`` is usable, filtered before anything groups, ranks or reads them
    #: (``mariadb_vec.kept``: MariaDB's hidden NaN; ``mssql_vec.kept``: all, SQL Server has no ``NULLS LAST``); None
    #: where an unusable distance sorts last and is dropped when read
    kept: Callable[[RowsSelect], RowsSelect] | None = None
    #: The draw its vector index serves under a ``max_exact_rows`` the table sets (Oracle); None where none does
    index: IndexDraw | None = None


def _not_null(computed: ColumnElement[float]) -> ColumnElement[bool]:
    """Whether a distance on SQLite is usable: sqlite-vec gives NULL for a zero vector under cosine and for a vector
    with a NaN element under either distance (SQLite holds a NaN as NULL)."""
    return computed.is_not(None)


#: The databases that answer every search by meaning exact, by dialect
EXACT: dict[str, ExactEngine] = {
    'sqlite': ExactEngine(
        name='SQLite',
        refusals=sqlite_vec.NOT_ON_SQLITE,
        distance=sqlite_vec.distance,
        usable=_not_null,
        nearest_children=sqlite_vec.nearest_children,
        in_draw=lambda key, _stored: sqlite_vec.in_draw(key),
        raw_keys=True,
        unflattened=True,
        check=sqlite_vec.check_sqlite,
    ),
    'duckdb': ExactEngine(
        name='DuckDB',
        refusals=duckdb_vec.NOT_ON_DUCKDB,
        distance=duckdb_vec.distance,
        usable=a_number,
        nearest_children=duckdb_vec.nearest_children,
        in_draw=in_array,
        raw_keys=False,
        unflattened=False,
        check=duckdb_vec.check_duckdb,
    ),
    'oracle': ExactEngine(
        name='Oracle',
        refusals=oracle_vec.NOT_ON_ORACLE,
        distance=oracle_vec.distance,
        usable=oracle_vec.usable,
        nearest_children=oracle_vec.nearest_children,
        in_draw=in_list,
        raw_keys=False,
        unflattened=False,
        check=oracle_vec.check_oracle,
        nearest_first=oracle_vec.nearest_first,
        bound_keys=oracle_vec.padded,
        refused_drivers=oracle_vec.REFUSED_DRIVERS,
        index=IndexDraw(oracle_index.nearest_by_index, oracle_index.probe_serves, oracle_index.check_index),
    ),
    'mariadb': ExactEngine(
        name='MariaDB',
        refusals=mariadb_vec.NOT_ON_MARIADB,
        distance=mariadb_vec.distance,
        usable=mariadb_vec.usable,
        nearest_children=mariadb_vec.nearest_children,
        in_draw=in_list,
        raw_keys=False,
        unflattened=False,
        check=mariadb_vec.check_mariadb,
        nearest_first=mariadb_vec.nearest_first,
        kept=mariadb_vec.kept,
    ),
    'mssql': ExactEngine(
        name='SQL Server',
        refusals=mssql_vec.NOT_ON_SQLSERVER,
        distance=mssql_vec.distance,
        usable=mssql_vec.usable,
        nearest_children=mssql_vec.nearest_children,
        in_draw=mssql_vec.in_draw,
        raw_keys=False,
        unflattened=False,
        check=mssql_vec.check_sqlserver,
        nearest_first=mssql_vec.nearest_first,
        kept=mssql_vec.kept,
        has_vector=mssql_vec.has_vector,
        in_text_draw=in_list,
        capable=mssql_vec.has_vectors,
    ),
}


def exact_engine(dialect: Dialect) -> ExactEngine | None:
    """The ``ExactEngine`` of ``dialect``'s database, None for any other: MariaDB's under either name SQLAlchemy gives
    it, ``mariadb``, and ``mysql`` once a connection has found a MariaDB server (``is_mariadb``, ``server_unknown``)."""
    return EXACT.get('mariadb' if getattr(dialect, 'is_mariadb', False) else dialect.name)


def server_unknown(dialect: Dialect) -> bool:
    """Whether ``dialect`` is MySQL's before its first connection, which alone tells a MariaDB server, whose search by
    meaning runs, from MySQL, which has none: SQLAlchemy sets ``is_mariadb`` when it first connects."""
    return dialect.name == 'mysql' and dialect.server_version_info is None


def refuse_unanswered(dialect: Dialect, declaration: VectorSearch, *, subject: str) -> None:
    """``SchemaError`` where ``dialect`` alone tells that the database cannot answer (``unanswered``), which needs no
    connection but the one that tells a MariaDB server."""
    refusal = None if server_unknown(dialect) else unanswered(dialect, declaration, subject=subject)
    if refusal is not None:
        raise SchemaError(refusal)


def unanswered(dialect: Dialect, declaration: VectorSearch, *, subject: str) -> str | None:
    """The message of what a database cannot answer of a search by meaning, or None (PRD-D25): ``subject`` is what
    asks (``query_vector``, ``vector_search``). PostgreSQL with pgvector answers all of it, child vectors (PRD-D26)
    and a query text (PRD-F50) included; an ``ExactEngine`` all but its ``refusals``, on a driver it does not refuse;
    no other database any (MySQL stores vectors from 9.0, and its Community edition computes no distance)."""
    if dialect.name == 'postgresql':
        return None
    engine = exact_engine(dialect)
    if engine is None:
        return (
            f'{subject} needs PostgreSQL with pgvector, SQLite with sqlite-vec, DuckDB, Oracle 23.4 or later, '
            f'MariaDB 11.7 or later or SQL Server 2025, and this table reads a {dialect.name} database: a search by '
            'meaning runs where the vectors are stored. Elsewhere, find the nearest rows in the store that holds the '
            'vectors and pass their keys as ranked.'
        )
    return _refused(engine, dialect.driver, declaration, subject)


def _refused(engine: ExactEngine, driver: str, declaration: VectorSearch, subject: str) -> str | None:
    """The message of what ``engine`` refuses of ``declaration`` (``ExactEngine.refusals``) and of ``driver``
    (``ExactEngine.refused_drivers``), or None."""
    found = [message for refused, message in engine.refusals if refused(declaration)]
    if driver in engine.refused_drivers:
        found.append(engine.refused_drivers[driver])
    return f'On {engine.name}, {subject} cannot be answered: ' + ' '.join(found) if found else None


async def incapable(waits: Waits, dialect: Dialect, *, subject: str) -> str | None:
    """The message of a server that cannot run a search by meaning its dialect could (``ExactEngine.capable``: SQL
    Server before 2025), or None."""
    engine = exact_engine(dialect)
    if engine is None or engine.capable is None:
        return None
    refusal = await engine.capable(waits)
    return None if refusal is None else f'On {engine.name}, {subject} cannot be answered: {refusal}'


def exact_draw(drawn: RowsSelect, engine: ExactEngine, top_k: int) -> Select[object]:
    """The draw over ``drawn``'s keys ``k`` and distances ``d``, the rows with a vector the filters leave: the
    ``top_k`` nearest as the database writes them (``ExactEngine.nearest_first``), a tie by the key, a distance that
    is no number last (NULL, and NaN, which DuckDB and Oracle sort after every number and before NULL), which the
    reader drops (``drawn_keys``); on MariaDB only the usable rows (``mariadb_vec.nearest_first``). Testing the
    distance in ``WHERE`` would compute it twice a row (decisions 030, 034 and 035); on SQL Server every
    row drawn has a number (``mssql_vec.has_vector``, decision 038)."""
    return engine.nearest_first(drawn, top_k)


def in_keys(dialect: Dialect, key: Expr, stored: TypeEngine[object], *, by_vector: bool) -> ColumnElement[bool] | None:
    """The rows whose key is among a draw's keys on an ``ExactEngine``, a query vector's (``by_vector``) or a query
    text alone's (``ExactEngine.in_text_draw``, where it differs); None on any other database."""
    engine = exact_engine(dialect)
    if engine is None:
        return None
    taken = engine.in_draw if by_vector or engine.in_text_draw is None else engine.in_text_draw
    return taken(key, stored)


def bound_keys(dialect: Dialect, keys: Sequence[object]) -> list[object]:
    """The keys a statement on ``dialect`` binds as ``NEAREST_KEYS``, a draw's (``ExactEngine.bound_keys``): as they
    are but on Oracle."""
    engine = exact_engine(dialect)
    return list(keys) if engine is None else engine.bound_keys(keys)


def drawn_keys(rows: Iterable[tuple[object, object]]) -> list[object]:
    """The keys of a draw's rows (``exact_draw``), nearest first, without those whose distance is NULL or NaN: such a
    row has no usable vector and takes no part (PRD-F49)."""
    return [key for key, gap in rows if gap is not None and not math.isnan(cast('float', gap))]
