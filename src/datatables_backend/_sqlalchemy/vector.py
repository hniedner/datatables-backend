"""Search by meaning, the draw: a query vector's draws, the keys a page takes and a query text's half (PRD-F49, PRD-F50,
PRD-C21, PRD-D26). What only pgvector reads is in ``pgvector``."""

from __future__ import annotations

from dataclasses import dataclass
import logging
from typing import TYPE_CHECKING
from typing import Literal

from sqlalchemy import ARRAY
from sqlalchemy import DOUBLE_PRECISION
from sqlalchemy import String
from sqlalchemy import Table
from sqlalchemy import any_
from sqlalchemy import bindparam
from sqlalchemy import cast as sql_cast
from sqlalchemy import func
from sqlalchemy import literal_column
from sqlalchemy import select
from sqlalchemy import true
from sqlalchemy.sql.elements import ColumnElement

from ..columns import VectorSearch

if TYPE_CHECKING:
    from collections.abc import Awaitable
    from collections.abc import Callable

    from sqlalchemy.sql import FromClause
    from sqlalchemy.sql import Select
    from sqlalchemy.sql.expression import CTE
    from sqlalchemy.sql.expression import Subquery
    from sqlalchemy.types import TypeEngine

    from .running import Waits
    from .stored import Expr
    from .stored import RowsSelect

log = logging.getLogger('datatables_backend')

#: A query vector as floats, with the table's declaration of its vector column (PRD-F49)
type Query = tuple[VectorSearch, tuple[float, ...]]
#: The bound parameter of the keys of a query vector's draw that the page reads (PRD-F49); the vector's own is
#: ``pgvector.QUERY_VECTOR``
NEAREST_KEYS = 'dtb_nearest_keys'
#: The bind parameter the full-text query is built over, in place of the text (PRD-F50)
QUERY_TEXT = 'dtb_query_text'
#: The names of the library's own values, which no limit may use: these, the vector's and that of a draw's number
LIBRARY_NAMES = frozenset((NEAREST_KEYS, QUERY_TEXT, 'dtb_query_vector', 'dtb_request'))
#: A full-text query as SQL: its match condition and its score, a higher score ranking better (PRD-F50)
type TextQuery = tuple[ColumnElement[bool], ColumnElement[object]]
#: The most rows with a vector a filtered draw above the bound is answered exactly for (PRD-C21); child rows under child
#: vectors
EXACT_CEILING = 500_000
#: The rows a filtered draw's probe takes from the index before the filters apply (PRD-C21); child rows under child
#: vectors
PROBE_ROWS = 1_000
#: The largest ``top_k`` a filtered draw is probed for (PRD-C21)
PROBE_TOP_K = 100
#: What loses a nearest row between the draw and the page on SQL (``lost_rows``): a row deleted or changed between the
#: two statements, or a key column declared with another type than the database stores (a shorter text, a text over a
#: ``CHAR(n)`` column), whose array of keys cannot find them all
LOST_ROWS = (
    'a row changed between the draw and the page, or the key column is declared with another type than the database '
    'stores (declare its type as stored).'
)


@dataclass(frozen=True)
class Filtered:
    """What a filtered draw above the bound runs before the one an index serves (PRD-C21, #704): the ``probe``, None
    where none can or may run, which answers with ``top_k`` rows and else misses; then ``counted``, as
    ``Nearest.counted`` but at most ``ceiling`` + 1, and the ``exact`` draw for at most ``ceiling`` rows."""

    probe: Select[object] | None
    counted: Select[int]
    ceiling: int
    exact: Select[object]
    #: The table's declaration, the stored vector column the probe orders by and the stored key it finds a row again
    #: by, None for child rows, whose indexes are looked up before the probe runs (``vector_check.probe_serves``); None
    #: without a probe
    indexed: tuple[VectorSearch, Expr, Expr | None] | None


@dataclass(frozen=True)
class Indexed:
    """What an engine that answers exact draws from its vector index above a ``max_exact_rows`` the table sets, before
    its ``exact`` draw (PRD-C21, #691): ``counted`` as ``Nearest.counted``, and ``draw``, which answers with ``top_k``
    usable rows and else misses: the nearest rows, or under a filter the probe's rows that pass it."""

    counted: Select[int]
    draw: Select[object]
    #: Whether the probe can take an index and finds each row again by its stored key, asked before it; None without a
    #: filter
    serves: Callable[[Waits], Awaitable[bool]] | None


@dataclass(frozen=True)
class Nearest:
    """A query vector's draw (PRD-F49, PRD-C21), built before any statement runs. ``counted`` counts the rows with a
    vector the filters leave, at most ``exact_up_to`` + 1: at most ``exact_up_to`` take the ``exact`` draw, more what
    ``filtered`` finds, if it is set, else the one an ``index`` serves. Each reads the keys of at most ``top_k`` rows
    with a usable vector, nearest first, a tie by the key (PRD-O10). ``window`` is the page's start and length.
    ``by_rank``: the page comes in the draw's order and reads only its own keys; under an applied order it reads every
    key of the draw and cuts its own window. ``field`` is the vector column's name, which the WARNING of a short draw
    gives (PRD-C21), and ``vector_type`` pgvector's type as the statements name it (``pgvector_names``), which reading
    the settings after a short draw casts to. On a database that answers every request exact (``exact.EXACT``)
    ``counted`` is None: the ``exact`` draw answers, each row its key and its distance (``exact.exact_draw``), at every
    size but where ``indexed`` is set and finds a full page first. For a query text alone (PRD-F50) ``exact`` and
    ``index`` are None: the draw is the text half's."""

    counted: Select[int] | None
    exact_up_to: int
    exact: Select[object] | None
    index: Select[object] | None
    window: tuple[int, int]
    by_rank: bool
    top_k: int
    field: str
    vector_type: str
    #: With a query text, the keys of the rows its full-text query matches, best first, which are fused with the
    #: draw's (PRD-F50); None without one
    text: Select[object] | None = None
    #: The query text, which ``text`` binds as ``QUERY_TEXT`` when it runs
    words: str | None = None
    #: Under child vectors (PRD-D26), the child rows the ``index`` draw takes, ``exact_up_to``, whose keys come each
    #: with the number of child rows drawn; None for the table's own column
    capped_at: int | None = None
    #: What a draw with a filter runs above the bound before the ``index`` draw (PRD-C21); None for a draw without one,
    #: under a declared ``max_exact_rows``, and on every database but PostgreSQL
    filtered: Filtered | None = None
    #: What an engine that answers exact draws from its index first, under a ``max_exact_rows`` the table sets (Oracle)
    indexed: Indexed | None = None


def without_collation(stored: TypeEngine[object]) -> TypeEngine[object]:
    """The key column's stored type as an array of keys holds it: without a collation, which no array type takes. The
    column's collation still decides the comparison, as a value's default collation gives way to a column's."""
    if not isinstance(stored, String) or stored.collation is None:
        return stored
    element = stored.copy()
    element.collation = None
    return element


def in_array(key: Expr, stored: TypeEngine[object]) -> ColumnElement[bool]:
    """The rows whose key ``key`` is among a draw's keys, bound as ``NEAREST_KEYS`` when the statement runs: one array
    in the type the key column stores, ``stored`` (a ``text[]`` against a ``CHAR(n)`` column compares as text and loses
    a padded key), so a page of any number of keys is one statement (PostgreSQL, DuckDB)."""
    array = ARRAY(without_collation(stored))
    return key == any_(sql_cast(bindparam(NEAREST_KEYS, type_=array), array))


def in_list(key: Expr, stored: TypeEngine[object]) -> ColumnElement[bool]:
    """The rows whose key ``key`` is among a draw's keys, bound as ``NEAREST_KEYS`` when the statement runs: one bound
    key each in an ``IN`` list, in the type the key column stores, at most 1,000 (Oracle, and a query text alone on
    MySQL, MariaDB and SQL Server, which take no array)."""
    return key.in_(bindparam(NEAREST_KEYS, expanding=True, type_=without_collation(stored)))


def table_names(declaration: VectorSearch, source: FromClause) -> tuple[str | None, str] | None:
    """The schema and the name of ``source`` as declared, where it is a ``Table``, whose vector column's type a check
    reads in the catalogue (Oracle, MariaDB, SQL Server); for any other source (a join, a select, an alias) None, after
    one WARNING that the type is not checked."""
    if isinstance(source, Table):
        return source.schema, source.name
    log.warning(
        "datatables_vector_search_check: the vector column's source is no Table but a join, a select or an alias, so "
        "the vector column's type is not checked.",
        extra={'vector_field': declaration.field},
    )
    return None


def log_short(nearest: Nearest, found: int, *, cause: Literal['short', 'capped'], drawn: int | None) -> None:
    """The WARNING ``datatables_nearest_rows_short`` of a draw kept with fewer than ``top_k`` rows: ``cause`` ``short``
    for an index's short answer (PRD-C21), ``capped`` for a draw of ``max_exact_rows`` child rows (PRD-D26), and under
    child vectors ``drawn``, the child rows drawn."""
    log.warning('datatables_nearest_rows_short', extra=_told(nearest, found, cause, drawn))


def log_approximate(nearest: Nearest, found: int, *, drawn: int | None) -> None:
    """The WARNING ``datatables_nearest_rows_approximate`` of a full answer to a filtered draw above the ceiling
    (PRD-C21): from an index, if the column has one that serves, nothing in it tells how many of its rows are the
    nearest; else it is exact, which the draw does not tell either. ``fix`` says what the app can do."""
    fix = (
        f'More than {EXACT_CEILING:,} rows with a vector match, too many to rank each. Where an index on the vector '
        'column can serve this request it answered under the filter, and the rows can be far from the nearest; where '
        'none can (no such index, or a distinct or grouped source) the answer is exact. Narrow the rows with another '
        'filter or a scope, or set max_exact_rows above the rows the filter leaves and accept the time.'
    )
    log.warning('datatables_nearest_rows_approximate', extra={**_told(nearest, found, 'filtered', drawn), 'fix': fix})


def _told(nearest: Nearest, found: int, cause: str, drawn: int | None) -> dict[str, object]:
    """The fields of a WARNING of a draw of ``found`` rows: names and numbers the server declared or counted."""
    extra: dict[str, object] = {
        'vector_field': nearest.field,
        'max_exact_rows': nearest.exact_up_to,
        'top_k': nearest.top_k,
        'rows': found,
        'cause': cause,
    }
    return extra if drawn is None else {**extra, 'drawn': drawn}


_NAN = sql_cast(literal_column("'NaN'"), DOUBLE_PRECISION)


def a_number(computed: ColumnElement[float]) -> ColumnElement[bool]:
    """Whether a distance on PostgreSQL is a number: neither NULL nor NaN (a zero vector under cosine), which sorts
    above every number."""
    return computed < _NAN


def own_draws(
    drawn: RowsSelect, distance: ColumnElement[float], declaration: VectorSearch
) -> tuple[Select[object], Select[object]]:
    """The exact draw and the one an index serves over the table's own vector column (PRD-C21, PRD-O10): the keys
    of the ``top_k`` rows nearest, from ``drawn``'s keys ``k`` and distances ``d``."""
    within = drawn.cte('dtb_nearest').prefix_with('MATERIALIZED')
    exact = select(within.c.k).where(within.c.d < _NAN).order_by(within.c.d, within.c.k).limit(declaration.top_k)
    served = drawn.order_by(distance).limit(declaration.top_k).subquery('dtb_nearest')
    # `+ 0`: the subquery is sorted by `d` as the index returned it, so `ORDER BY d, k` would only sort ties (an
    # incremental sort, measured on pgvector 1.0.0) and keep the index's rows out of distance order
    return exact, select(served.c.k).where(served.c.d < _NAN).order_by(served.c.d + 0, served.c.k)


def child_draws(
    drawn: RowsSelect, distance: ColumnElement[float], declaration: VectorSearch
) -> tuple[Select[object], Select[object]]:
    """The exact draw and the one an index serves under child vectors (PRD-D26): ``drawn`` holds a row's key ``k``
    and distance ``d`` for each of its child rows. The exact draw groups every child row; the other groups the
    ``max_exact_rows`` child rows an index serves, each key beside the number of child rows it drew: one row without a
    key where none of those has a usable vector, so the number is always told (#731)."""
    within = drawn.cte('dtb_nearest').prefix_with('MATERIALIZED')
    served = drawn.order_by(distance).limit(declaration.exact_up_to).cte('dtb_drawn').prefix_with('MATERIALIZED')
    taken = select(func.count().label('n')).select_from(served).subquery('dtb_taken')
    kept = _nearest_rows(served, declaration.top_k, with_distance=True).subquery('dtb_kept')
    beside = select(kept.c.k).select_from(taken.outerjoin(kept, true())).order_by(kept.c.d, kept.c.k)
    return _nearest_rows(within, declaration.top_k), beside.add_columns(taken.c.n)


def with_vector_up_to(with_vector: Select[int], most: int) -> Select[int]:
    """The count of ``with_vector``, the rows with a vector the filters leave, cut at ``most`` + 1 (PRD-C21)."""
    return select(func.count()).select_from(with_vector.limit(most + 1).subquery())


def probes(top_k: int) -> bool:
    """Whether a filtered draw of ``top_k`` rows is probed (PRD-C21): of more, 1,000 rows under a filter seldom hold
    enough."""
    return top_k <= PROBE_TOP_K


def nearest_unfiltered(
    columns: tuple[Expr, ColumnElement[float]], vectors: Expr, condition: ColumnElement[bool]
) -> CTE:
    """The probe's rows (PRD-C21, #704): the key ``dtb_k`` and the distance ``dtb_d``, named so that no name in an app's
    text filter can mean them, of the ``PROBE_ROWS`` rows of the stored
    table nearest to the query vector, as the index gives them, read before any filter applies. ``condition`` is
    ``pgvector.fresh_condition``'s."""
    key, distance = columns
    nearest = select(key.label('dtb_k'), distance.label('dtb_d')).where(vectors.is_not(None), condition)
    return nearest.order_by(distance).limit(PROBE_ROWS).cte('dtb_probe').prefix_with('MATERIALIZED')


def filtered_draws(
    probe: tuple[RowsSelect, Expr, Expr | None] | None,
    drawn: RowsSelect,
    with_vector: Select[int],
    declaration: VectorSearch,
    *,
    by_child: bool,
) -> Filtered:
    """What a filtered draw runs above the bound (``Filtered``): ``probe`` holds the keys ``k`` and the distances
    ``d`` of the probe's rows the filters leave, and ``Filtered.indexed``'s two columns, None without a probe, and
    ``drawn`` those of every row they leave, each once for each of its child rows where ``by_child``. The two draws have
    one form, which no vector index serves and PostgreSQL can run on several cores, as it cannot a ``MATERIALIZED``
    CTE's sort (decision 039)."""
    top_k = declaration.top_k
    ranked = _nearest_rows if by_child else _in_order
    return Filtered(
        None if probe is None else ranked(probe[0].subquery('dtb_nearest'), top_k),
        with_vector_up_to(with_vector, EXACT_CEILING),
        EXACT_CEILING,
        ranked(drawn.subquery('dtb_nearest'), top_k),
        None if probe is None else (declaration, *probe[1:]),
    )


def _in_order(drawn: Subquery, top_k: int) -> Select[object]:
    """The keys of the ``top_k`` rows nearest in ``drawn``, a tie by the key (PRD-O10). ``+ 0``: PostgreSQL would else
    read ``ORDER BY d, k`` from a vector index and sort only the ties."""
    return select(drawn.c.k).where(drawn.c.d < _NAN).order_by(drawn.c.d + 0, drawn.c.k).limit(top_k)


def best_children(
    scored: RowsSelect,
    top_k: int,
    best_first: Callable[[ColumnElement[object]], ColumnElement[object]],
    *,
    unflattened: bool,
) -> Select[object]:
    """Under child text (PRD-F50, #643), the keys of the ``top_k`` rows whose best-matching child row in ``scored``
    scores highest, a tie by the key, a NULL score last as ``best_first`` writes it for the database: ``scored`` holds
    a row's key ``k`` and score ``s`` for each of its matching child rows, and is grouped after it is computed.
    ``unflattened`` keeps SQLite from folding the scores into the grouping (``LIMIT -1``): FTS5 refuses ``bm25()``
    inside an aggregate, so a folded statement raises (decision 031); the other databases need no such barrier."""
    children = (scored.limit(-1) if unflattened else scored).subquery('dtb_matched')
    best = func.max(children.c.s)
    return select(children.c.k).group_by(children.c.k).order_by(best_first(best), children.c.k).limit(top_k)


def _nearest_rows(drawn: CTE | Subquery, top_k: int, *, with_distance: bool = False) -> Select[object]:
    """The keys ``k`` of the ``top_k`` rows whose nearest child row in ``drawn`` is nearest, a tie by the key (PRD-D26,
    PRD-O10), ``with_distance`` each beside its distance ``d``. Each row's distance is the least of its child rows': at
    or below 10,000 child rows the grouping costs as ``DISTINCT ON`` does (decision 029), which SQLAlchemy 2.1 spells
    otherwise than 2.0."""
    best = (
        select(drawn.c.k, func.min(drawn.c.d).label('d'))
        .where(drawn.c.d < _NAN)
        .group_by(drawn.c.k)
        .subquery('dtb_best')
    )
    kept: Select[object] = select(best.c.k).order_by(best.c.d, best.c.k).limit(top_k)
    return kept.add_columns(best.c.d) if with_distance else kept
