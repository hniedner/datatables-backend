"""Search by meaning on the databases that answer every request exact, with no index (PRD-D25, PRD-C21, decisions
030 and 034): SQLite with sqlite-vec and DuckDB. Each is an ``ExactEngine``, what the draw, the page and the check read
of it; which databases run a search by meaning, and what each refuses, is ``unanswered``'s. PostgreSQL's draws, the
exact one and the one an index serves, are ``vector``'s and ``pgvector``'s."""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import TYPE_CHECKING
from typing import cast

from . import duckdb_vec
from . import sqlite_vec
from .vector import a_number
from .vector import in_array

if TYPE_CHECKING:
    from collections.abc import Awaitable
    from collections.abc import Callable
    from collections.abc import Iterable

    from sqlalchemy.sql import FromClause
    from sqlalchemy.sql import Select
    from sqlalchemy.sql.elements import ColumnElement
    from sqlalchemy.types import TypeEngine

    from ..columns import VectorSearch
    from .running import Waits
    from .stored import Expr
    from .stored import RowsSelect
    from .vector import Query


@dataclass(frozen=True)
class ExactEngine:
    """A database whose every search by meaning is exact (PRD-C21): no count decides a side, ``max_exact_rows``
    changes nothing, and a draw's rows whose distance is no number are dropped when read (``drawn_keys``)."""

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
}


def unanswered(dialect: str, declaration: VectorSearch, *, subject: str) -> str | None:
    """The message of what a database cannot answer of a search by meaning, or None (PRD-D25): ``subject`` is what
    asks (``query_vector``, ``vector_search``). PostgreSQL with pgvector answers all of it, child vectors (PRD-D26)
    and a query text (PRD-F50) included; an ``ExactEngine`` all but its ``refusals``; no other database any."""
    if dialect == 'postgresql':
        return None
    engine = EXACT.get(dialect)
    if engine is None:
        return (
            f'{subject} needs PostgreSQL with pgvector, SQLite with sqlite-vec or DuckDB, and this table reads a '
            f'{dialect} database: a search by meaning runs where the vectors are stored. Elsewhere, find the nearest '
            'rows in the store that holds the vectors and pass their keys as ranked.'
        )
    return _refused(engine, declaration, subject)


def _refused(engine: ExactEngine, declaration: VectorSearch, subject: str) -> str | None:
    """The message of what ``engine`` refuses of ``declaration`` (``ExactEngine.refusals``), or None."""
    found = [message for refused, message in engine.refusals if refused(declaration)]
    return f'On {engine.name}, {subject} cannot be answered: ' + ' '.join(found) if found else None


def exact_draw(drawn: RowsSelect, top_k: int) -> Select[object]:
    """The draw over ``drawn``'s keys ``k`` and distances ``d``, the rows with a vector the filters leave: the
    ``top_k`` nearest, a tie by the key, a distance that is no number last (NULL, and NaN, which DuckDB sorts after
    every number and before NULL), which the reader drops (``drawn_keys``). Testing the distance in ``WHERE`` would
    compute it twice a row (decisions 030 and 034)."""
    selected = drawn.selected_columns
    return cast('Select[object]', drawn.order_by(selected.d.nulls_last(), selected.k).limit(top_k))


def drawn_keys(rows: Iterable[tuple[object, object]]) -> list[object]:
    """The keys of a draw's rows (``exact_draw``), nearest first, without those whose distance is NULL or NaN: such a
    row has no usable vector and takes no part (PRD-F49)."""
    return [key for key, gap in rows if gap is not None and not math.isnan(cast('float', gap))]
