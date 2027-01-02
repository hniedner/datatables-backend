"""DataTables from SQL through SQLAlchemy 2, async and sync.

users = SQLTable(users_table, [Column('id'), Column('email', field='email_address'), Column('joined')])
async with AsyncSession(engine) as session:
    response = await users.fetch(params, session)
"""

from __future__ import annotations

from collections.abc import Collection
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from dataclasses import field
from dataclasses import replace
from functools import cache
from functools import cached_property
from functools import partial
from typing import TYPE_CHECKING
from typing import SupportsFloat
from typing import cast
from typing import final

from sqlalchemy import Boolean
from sqlalchemy import Date
from sqlalchemy import DateTime
from sqlalchemy import Float
from sqlalchemy import Integer
from sqlalchemy import Numeric
from sqlalchemy import SQLColumnExpression
from sqlalchemy import String
from sqlalchemy import and_
from sqlalchemy import asc
from sqlalchemy import desc
from sqlalchemy import exists
from sqlalchemy import func
from sqlalchemy import literal
from sqlalchemy import not_
from sqlalchemy import nulls_first
from sqlalchemy import nulls_last
from sqlalchemy import or_
from sqlalchemy import select
from sqlalchemy.engine import Connection
from sqlalchemy.engine import Dialect
from sqlalchemy.orm import Session
from sqlalchemy.sql import FromClause
from sqlalchemy.sql import Select
from sqlalchemy.sql.elements import ClauseElement
from sqlalchemy.sql.elements import TextClause  # run time, as Column

from ._lists import MAX_OPTIONS
from ._lists import Listing
from ._lists import check_max_options
from ._lists import check_options
from ._lists import check_searchbuilder_options
from ._lists import counts_asked
from ._lists import extension_lists
from ._lists import last_pane_apart
from ._lists import listing
from ._lists import option_lists
from ._meaning import check_query_text
from ._meaning import checked_child_columns
from ._meaning import draw_window
from ._meaning import fused
from ._meaning import lost_rows
from ._meaning import query_vector
from ._meaning import ranked_key_column
from ._meaning import ranked_keys
from ._meaning import ranked_rows
from ._meaning import read_query_text
from ._meaning import text_top_k
from ._plan import Capabilities
from ._plan import Filter
from ._plan import Group
from ._plan import Mistakes
from ._plan import Plan
from ._plan import bounded_count
from ._plan import bounded_length
from ._plan import check_declaration
from ._plan import check_max_filtered_count
from ._plan import check_single_values
from ._plan import plan
from ._plan import refused
from ._plan import too_many_rows
from ._sqlalchemy.conditions import empty_condition
from ._sqlalchemy.conditions import filter_condition
from ._sqlalchemy.declaration import Limit
from ._sqlalchemy.declaration import check_base_filter
from ._sqlalchemy.declaration import check_columns
from ._sqlalchemy.declaration import check_declared_types
from ._sqlalchemy.declaration import check_source
from ._sqlalchemy.declaration import checked_vector_search
from ._sqlalchemy.declaration import full_text_query
from ._sqlalchemy.declaration import tie_breakers_of
from ._sqlalchemy.exact import bound_keys
from ._sqlalchemy.exact import drawn_keys
from ._sqlalchemy.exact import exact_draw
from ._sqlalchemy.exact import exact_engine
from ._sqlalchemy.exact import in_keys
from ._sqlalchemy.exact import incapable
from ._sqlalchemy.exact import refuse_unanswered
from ._sqlalchemy.inside import Probed
from ._sqlalchemy.inside import called
from ._sqlalchemy.inside import holds_no_null
from ._sqlalchemy.inside import seen_inside
from ._sqlalchemy.joined_limits import grouped
from ._sqlalchemy.joined_limits import set_apart
from ._sqlalchemy.known import unknown_part
from ._sqlalchemy.last_day import warn_of_the_last_day
from ._sqlalchemy.limits import check_limit
from ._sqlalchemy.limits import joined_by
from ._sqlalchemy.limits import own_tables
from ._sqlalchemy.limits import plain_element
from ._sqlalchemy.limits import refuse_a_table_tied
from ._sqlalchemy.lists import Counts
from ._sqlalchemy.lists import Held
from ._sqlalchemy.lists import Listed
from ._sqlalchemy.lists import over_cap
from ._sqlalchemy.lists import read_counted
from ._sqlalchemy.lists import read_list
from ._sqlalchemy.nearest import Shown
from ._sqlalchemy.nearest import check_child_key
from ._sqlalchemy.nearest import fields_statement
from ._sqlalchemy.nearest import shown_fields
from ._sqlalchemy.open_text import refuse_open_text
from ._sqlalchemy.pgvector import check_scans
from ._sqlalchemy.pgvector import distance
from ._sqlalchemy.pgvector import fresh_condition
from ._sqlalchemy.ranked import RankedKey
from ._sqlalchemy.ranked import key_kind
from ._sqlalchemy.ranked import ranked_key
from ._sqlalchemy.running import AsyncSQL
from ._sqlalchemy.running import SyncSQL
from ._sqlalchemy.running import Waits
from ._sqlalchemy.running import connected
from ._sqlalchemy.running import dialect_of
from ._sqlalchemy.running import is_shown_alike
from ._sqlalchemy.running import note_untested
from ._sqlalchemy.running import statements_key
from ._sqlalchemy.shared_names import NEAREST_KEYS
from ._sqlalchemy.shared_names import QUERY_TEXT
from ._sqlalchemy.shared_names import named_apart
from ._sqlalchemy.shared_names import refuse_shared_names
from ._sqlalchemy.shown import as_shown
from ._sqlalchemy.stored import Expr
from ._sqlalchemy.stored import RowsSelect
from ._sqlalchemy.stored import as_stored
from ._sqlalchemy.stored import as_variant
from ._sqlalchemy.stored import impl_of
from ._sqlalchemy.stored import sql_type_name
from ._sqlalchemy.stored import stored_type
from ._sqlalchemy.vector import LOST_ROWS
from ._sqlalchemy.vector import PROBE_ROWS
from ._sqlalchemy.vector import Filtered
from ._sqlalchemy.vector import Indexed
from ._sqlalchemy.vector import Nearest
from ._sqlalchemy.vector import Query
from ._sqlalchemy.vector import TextQuery
from ._sqlalchemy.vector import a_number
from ._sqlalchemy.vector import best_children
from ._sqlalchemy.vector import child_draws
from ._sqlalchemy.vector import filtered_draws
from ._sqlalchemy.vector import in_array
from ._sqlalchemy.vector import in_list
from ._sqlalchemy.vector import log_approximate
from ._sqlalchemy.vector import log_short
from ._sqlalchemy.vector import nearest_unfiltered
from ._sqlalchemy.vector import own_draws
from ._sqlalchemy.vector import probes
from ._sqlalchemy.vector import with_vector_up_to
from ._sqlalchemy.vector_check import check_vector
from ._sqlalchemy.vector_check import probe_serves
from .cache import AsyncTotalStore
from .cache import KeptList
from .cache import OptionsCache
from .cache import TotalStore
from .cache import check_cache_namespace
from .cache import check_options_cache
from .cache import check_total_cache
from .cache import drive
from .cache import lists_of
from .cache import note_uncached
from .cache import require_sync_store
from .cache import stored_total
from .columns import Column  # noqa: TC001  # run time: `typing.get_type_hints(SQLTable.__init__)` resolves it
from .columns import FullTextSearch  # noqa: TC001  # run time, as Column
from .columns import VectorSearch  # noqa: TC001  # run time, as Column
from .protocol import ALL_ROWS
from .protocol import DTParams
from .protocol import DTResponse
from .protocol import InvalidFilterError
from .protocol import PaneLists
from .protocol import SchemaError
from .rows import RowHooks
from .rows import check_row_hooks

# Annotations only; the asyncio ones need greenlet, which a sync-only install may not have
if TYPE_CHECKING:
    from collections.abc import Awaitable
    from collections.abc import Callable

    from sqlalchemy.ext.asyncio import AsyncConnection
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.sql.elements import ColumnElement
    from sqlalchemy.sql.expression import CTE
    from sqlalchemy.sql.expression import Subquery

    from ._sqlalchemy.exact import ExactEngine
    from ._sqlalchemy.exact import IndexDraw
    from .columns import ColumnType

__all__ = ['AsyncSource', 'ChildText', 'ChildVectors', 'SQLTable', 'SyncSource']


#: What ``fetch`` takes, for an app that types a wrapper or a test fake around it (``_sqlalchemy.running`` writes
#: both aliases again, as a private module never imports its public one: change them together)
type AsyncSource = AsyncSession | AsyncConnection
#: What ``fetch_sync`` takes
type SyncSource = Session | Connection

#: The databases that order NULL as the lowest value themselves. MySQL and SQL Server take no NULLS FIRST or NULLS
#: LAST; every other database is told where NULL goes
_NULL_IS_LOWEST = frozenset({'mysql', 'mariadb', 'mssql', 'sqlite'})
#: A term of the order by its direction, descending or not: how it is written, and where NULL goes so that it is the
#: lowest value (``_by``)
_TERMS = {False: (asc, nulls_first), True: (desc, nulls_last)}
#: How a SearchBuilder group joins its items' conditions, by its logic
_JOINED = {'AND': and_, 'OR': or_}


#: How the list meets the key column, the list, and the start and the length of the page cut from its rows
type _Ranking = tuple[RankedKey, tuple[object, ...], int, int]
#: The label of the key a page in the ranked list's order reads last (PRD-C6). The row is built by position, so a
#: declared column of the same name changes nothing
_RANKED_KEY = 'dtb_ranked_key'


#: What a request carries beside its parameters: the app's ranked list, its query vector and its query text
type _Beside = tuple[tuple[object, ...] | None, Query | None, str | None]


@dataclass(frozen=True)
class _Child:
    """A child table that holds any number of rows per row of the table, and its column that holds the row's unique
    key: ``ChildVectors`` and ``ChildText``, each checked by these rules when it is built.

    Raises:
        TypeError: ``source`` is no ``FromClause``, or ``parent_key`` no ``str``.
        ValueError: ``parent_key`` is empty.
    """

    source: FromClause
    parent_key: str

    def __post_init__(self) -> None:
        name = type(self).__name__
        if not isinstance(self.source, FromClause):  # pyright: ignore[reportUnnecessaryIsInstance]  # an app's mistake
            raise TypeError(
                f'{name} source must be a table, a join or a subquery, not {type(self.source).__name__}: pass '
                'the child table, or a mapped class as select(Model).subquery(). Its Model.__table__ also holds the '
                'rows of other classes that share the table (single-table inheritance) and those that a '
                'with_loader_criteria() of the session leaves out.'
            )
        if not isinstance(self.parent_key, str):  # pyright: ignore[reportUnnecessaryIsInstance]  # an app's mistake
            raise TypeError(
                f'{name} parent_key must be a str, not {type(self.parent_key).__name__}: name the child '
                "table's column that holds the row's key."
            )
        if not self.parent_key:
            raise ValueError(f"{name} parent_key is empty: name the child table's column that holds the row's key.")


@final
@dataclass(frozen=True)
class ChildVectors(_Child):
    """A table's vectors in a child table that holds any number of them per row (PRD-D26), passed as
    ``child_vectors=`` beside ``vector_search``, whose ``field`` then names the child's vector column: a row's distance
    is that of its nearest vector.

    Attributes:
        source: The child table, a ``FromClause``.
        parent_key: The child's name for its column that holds the row's unique key.
        columns: Columns of the child, each shown as a row field holding the value of the row's nearest child row
            with a usable vector (#602): ``Column('chunk_text', field='text')``. Every row of every answer carries
            them, ``None`` for a request without a query vector or a row without a usable vector. They are shown,
            never searched or ordered by: ``searchable`` is not read, and ``options``, ``search_value``, ``many`` or
            ``orderable=True`` raise ``ValueError``. Kept as a tuple.
        unique_key: The child's column that tells a row's child rows apart, which decides between two child rows at
            the same distance, the lower first; it needs to be unique only among one row's child rows. ``None``, the
            default, takes the child table's primary key when it is one column; with ``columns`` and a primary key of
            several columns or none, the table raises ``SchemaError``.

    Raises:
        TypeError: ``source`` is no ``FromClause``, ``parent_key`` or ``unique_key`` no ``str``, or ``columns`` holds
            something that is no ``Column``.
        ValueError: ``parent_key`` or ``unique_key`` is empty, or a child column is declared with ``options``,
            ``search_value``, ``many`` or ``orderable=True``.
    """

    columns: Sequence[Column] = field(default=(), kw_only=True)
    unique_key: str | None = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        super().__post_init__()
        object.__setattr__(self, 'columns', checked_child_columns(self.columns))
        check_child_key(self.unique_key)


@final
@dataclass(frozen=True)
class ChildText(_Child):
    """A table's text in a child table that holds any number of texts per row (PRD-F50, #643), passed as
    ``child_text=`` beside ``full_text_search``, whose pair is then over the child's columns: a row scores as its
    best-matching child row.

    Attributes:
        source: The child table, a ``FromClause``.
        parent_key: The child's name for its column that holds the row's unique key.

    Raises:
        TypeError: ``source`` is no ``FromClause``, or ``parent_key`` no ``str``.
        ValueError: ``parent_key`` is empty.
    """


@dataclass(frozen=True)
class _Statements:
    total: Select[int]
    filtered: Select[int]
    #: None when the page holds no row, a bounded search's from the bound on (PRD-C20): SQL Server refuses a FETCH of
    #: 0 rows (error 10744, MEASURED in CI on 2022 and 2025)
    page: RowsSelect | None
    #: Nothing narrows the rows beyond the base filter and the scope: the total is the filtered count too (PRD-C8)
    unfiltered: bool
    #: A request for all rows: its filtered count decides whether every row is answered (PRD-P13), so it is never read
    #: from the cache
    all_rows: bool
    #: For each key of a SearchPanes list the request asks for (PRD-R8): its column and ``_list``'s two statements of
    #: its list, each with a second count, the rows under the whole request (the pane ``searchPanesLast`` names
    #: leaving out its own selection in its own list): the totals and the counts of PRD-R8 in one statement, so an
    #: entry's count is its own group's whatever spelling a collation groups by. With a query vector the second count
    #: is within a draw's keys, bound as ``NEAREST_KEYS``. Built only when the request asks for counts, else empty
    counts: dict[str, Counts]
    #: The statements of the own list of each column whose list the answer carries (PRD-R8), by the column's name
    plain: dict[str, Listed]
    #: In the ranked list's order (PRD-O9): the list, and the page's start and length, which the page statement, reading
    #: every match, does not cut. None in any other order
    ranking: _Ranking | None = None
    #: With a query vector, its draw, whose keys the page statement and ``counts`` take as the bound value
    #: ``NEAREST_KEYS``
    nearest: Nearest | None = None
    #: With a query vector and a selection in the pane ``searchPanesLast`` names: that pane's key and its own draw,
    #: taken without its selection, whose keys its counts take (PRD-R8). Drawn only when its counts are read
    last_nearest: tuple[str, Nearest] | None = None
    #: With a query vector on a table that shows row fields (#602), the statement of the page's fields, which takes the
    #: page's keys as ``NEAREST_KEYS``; None otherwise
    fields: RowsSelect | None = None


@dataclass(frozen=True)
class _Filters:
    """A request's filters as conditions, built before any statement runs (``_filters``)."""

    request: Plan
    #: The base filter and the scope, those that are set
    limits: list[Limit]
    #: The declared columns of the rows under ``limits`` alone
    limited: RowsSelect
    #: The plan's conditions, each beside the node of the plan it was built from (``_conditions``)
    built: list[tuple[Filter | Group, ColumnElement[bool]]]
    #: The ranked list's condition, none without one (PRD-F48), and how the list meets the key column
    listed: list[ColumnElement[bool]]
    key: RankedKey | None

    @cached_property
    def conditions(self) -> list[ColumnElement[bool]]:
        """Every condition of the request: the plan's, then the ranked list's."""
        return [*(condition for _, condition in self.built), *self.listed]

    @cached_property
    def rows(self) -> RowsSelect:
        """The rows under every limit and every condition."""
        return self.limited.where(*self.conditions)


class SQLTable:
    """A DataTables view of a SQL table, join or subquery. Build it once; ``fetch`` answers each request.

    Args:
        source: The rows: a ``Table``, a join or a subquery; of a mapped class ``select(Model).subquery()``, or its
            ``__table__``, which holds the rows of every class that shares it and those that a
            ``with_loader_criteria()`` of the session leaves out.
        columns: The columns the client may see, search and sort on; nothing else is selected.
        unique_key: The name of a declared column, or of several, whose values are unique for every row: the
            tie-breaker of every order, in place of the primary key. Without it, a source must have a primary key,
            and a subquery must select every primary-key column of each table it reads (in a join too, and in a
            ``WHERE`` or a scalar subquery), and its rows must not come from a ``UNION``; otherwise the table raises
            ``SchemaError``.
        base_filter: The rows the table shows at all; it applies to ``recordsTotal`` too. For a filter that differs
            per request, such as a user's rows, pass ``scope`` to ``fetch`` instead. A SQL expression, else
            ``TypeError``: wrap SQL text in ``sqlalchemy.text()``. One on a table that no condition joins to the
            source raises ``SchemaError``.
        row_hooks: Hooks that shape each row and add ``DT_RowId`` / ``DT_RowData``; a ``RowHooks``, else ``TypeError``.
        total_cache: Keeps ``recordsTotal`` (one ``COUNT(*)`` per TTL instead of per draw), which also answers
            ``recordsFiltered`` when nothing filters beyond the base filter and the scope (PRD-C8): a ``TotalCache``,
            or any ``TotalStore`` (``AsyncTotalStore`` for ``fetch`` only), PRD-C18; without a callable ``get`` and
            ``put``, ``TypeError``.
        max_options: The most entries of one option list (PRD-R8); a column with more gets no list, and a WARNING
            ``datatables_too_many_options`` names it. Raises ``TypeError`` or ``ValueError`` unless a whole number of
            at least 1.
        options_cache: Keeps each option list for its TTL, so it is read once per TTL instead of on every request
            that asks for lists (PRD-C19); an ``OptionsCache``, else ``TypeError``.
        searchbuilder_options: Whether every answer that is not refused carries SearchBuilder's option lists
            (PRD-R8): set it when the page's SearchBuilder offers only columns declared ``options=True`` and dates.
            Raises ``TypeError`` unless a bool.
        max_filtered_count: Bounds the filtered count of a request that filters (PRD-C20): past this many matches,
            ``recordsFiltered`` is this number, ``recordsFilteredBounded`` is True, and the pages are the first this
            many matches, so a search that many rows match counts this many and one more instead of all of them.
            ``None``, the default, counts every match and leaves the key out. Raises ``TypeError`` or ``ValueError``
            unless None or a whole number of at least 1.
        vector_search: The table's vector column, a ``VectorSearch``, which a ``query_vector`` passed to ``fetch`` is
            compared with, on a database that runs a search by meaning (PRD-D25 names them, and docs/databases.md gives
            each one's rules). Raises ``TypeError`` unless a ``VectorSearch`` or None, ``ValueError`` when it sets
            ``candidates``, which only a search engine takes, and ``SchemaError`` when the source has no column of its
            ``field``.
        full_text_search: The table's full-text ranking, a ``FullTextSearch``, which ranks a ``query_text`` passed to
            ``fetch`` alone, or fused with the nearest rows beside a query vector (PRD-F50). Its ``query`` is called
            here, once, with a bind parameter in place of the text, and returns a pair of SQL expressions over the
            source's columns: the match condition and the score, a higher score ranking better. Raises ``TypeError``
            unless a ``FullTextSearch`` or None, or when its ``query`` raises or returns no such pair, and
            ``ValueError`` when its ``top_k`` is other than ``vector_search``'s.
        child_vectors: Where the vectors are when they are in a child table, any number per row, a ``ChildVectors``
            (PRD-D26): ``vector_search``'s ``field`` then names the child's vector column, and a row's distance is
            that of its nearest one. Raises ``TypeError`` unless a ``ChildVectors`` or None, or beside no
            ``vector_search``, and ``SchemaError`` when the child has no column of ``field`` or of its ``parent_key``.
        child_text: Where the text is when it is in a child table, any number per row, a ``ChildText`` (PRD-F50):
            ``full_text_search``'s pair is then over the child's columns, and a row scores as its best-matching child
            row. Raises ``TypeError`` unless a ``ChildText`` or None, or beside no ``full_text_search``, and
            ``SchemaError`` when the child has no column of its ``parent_key`` or one of another kind than the key.
    """

    _source: FromClause
    _columns: tuple[Column, ...]
    _base_filter: SQLColumnExpression[bool] | TextClause | None
    _row_hooks: RowHooks
    _total_cache: TotalStore | AsyncTotalStore | None
    _tie_breakers: list[Expr]

    def __init__(  # noqa: PLR0913  # public constructor: two positional arguments, every option keyword-only with a default
        self,
        source: FromClause,
        columns: Sequence[Column],
        *,
        unique_key: str | Sequence[str] | None = None,
        base_filter: SQLColumnExpression[bool] | TextClause | None = None,
        row_hooks: RowHooks | None = None,
        total_cache: TotalStore | AsyncTotalStore | None = None,
        max_options: int = MAX_OPTIONS,
        options_cache: OptionsCache | None = None,
        searchbuilder_options: bool = False,
        max_filtered_count: int | None = None,
        vector_search: VectorSearch | None = None,
        full_text_search: FullTextSearch[TextQuery] | None = None,
        child_vectors: ChildVectors | None = None,
        child_text: ChildText | None = None,
    ) -> None:
        self._options_cache: OptionsCache | None = check_options_cache(options_cache)
        self._searchbuilder_options: bool = check_searchbuilder_options(searchbuilder_options)
        self._bound: int | None = check_max_filtered_count(max_filtered_count)
        self._source = check_source(source)
        self._columns = tuple(columns)
        check_columns(self._columns)
        self._base_filter = check_base_filter(base_filter)
        #: The tables a request's limit may read: the source's own and those the base filter joins to them
        self._joined: frozenset[FromClause] = check_limit(own_tables(self._source), self._base_filter, 'base_filter')
        self._row_hooks = check_row_hooks(row_hooks)
        self._total_cache = check_total_cache(total_cache)
        self._max_options: int = check_max_options(max_options)
        missing = [column.source for column in self._columns if column.source not in source.columns]
        if missing:
            raise SchemaError(f'{source} has no column {", ".join(missing)}')
        check_declaration(self._columns, self._describe)  # after the missing columns: a type is read from the source
        check_single_values(self._columns)
        check_declared_types(self._columns, source)
        check_options(self._columns, self._describe, self._unlistable)
        self._tie_breakers = tie_breakers_of(self._columns, source, unique_key)
        self._child: ChildVectors | None = _check_child_vectors(child_vectors, vector_search, self._tie_breakers[0])
        #: Where the vector column is: the source, or the child table of child vectors (PRD-D26)
        self._vectors: FromClause = source if self._child is None else self._child.source
        self._vector_search: VectorSearch | None = checked_vector_search(vector_search, self._vectors)
        self._full_text: TextQuery | None = full_text_query(full_text_search, self._vector_search)
        #: The most rows a query text ranks (PRD-F50), checked by ``full_text_query`` above
        self._text_top_k: int = text_top_k(cast('FullTextSearch[object] | None', full_text_search), self._vector_search)
        self._child_text: ChildText | None = _check_child_text(child_text, full_text_search, self._tie_breakers[0])
        _check_text_limits(self._joined, self._child_text, self._full_text)
        #: The row fields of a search by meaning, the distance and the nearest child's columns (#602), None for none
        self._shown: Shown | None = _shown_of(self._columns, self._vector_search, self._child)
        #: The arguments whose limit had its WARNING (``warn_of_the_last_day``)
        self._told: set[str] = set()

    async def fetch(  # noqa: PLR0913  # public method: two positional arguments, every option keyword-only with a default
        self,
        params: DTParams,
        source: AsyncSource,
        /,
        *,
        scope: SQLColumnExpression[bool] | TextClause | None = None,
        cache_namespace: str | None = None,
        ranked: Sequence[object] | None = None,
        query_vector: Collection[SupportsFloat] | None = None,
        query_text: str | None = None,
    ) -> DTResponse:
        """Answer one request on an ``AsyncSession`` or ``AsyncConnection``.

        ``cache_namespace`` says whose data the table's caches keep: all who are given one name share their entries, in
        every process. It holds what decides who sees what in the database itself, as the tenant or the role, and any
        one name does where every user sees the same rows. Without it a cache keeps nothing (PRD-C15).

        ``scope`` limits the rows for this request only, together with the table's ``base_filter``, to ``recordsTotal``,
        ``recordsFiltered`` and the page alike (PRD-F31). It is a condition on the source's columns, such as
        ``users.c.owner_id == user.id``, built by the server from the authenticated user and never from the request:
        a scope taken from the request would let a client choose another user's rows. Column hooks do not apply to it.
        One on a table that no condition joins to the source, which would limit nothing, raises ``SchemaError``.
        Requests with equal scopes may share a cached total; those with different ones never do (PRD-C15).

        ``ranked`` is a list of row keys, best first, such as a semantic search answers: the rows are those whose unique
        key it holds, together with every other filter, and with no applied order they come in the list's order
        (PRD-F48, PRD-O9). It is a filter, so ``recordsTotal`` and both caches' keys do not change. The table's unique
        key is one column that stores whole numbers, text or UUIDs, in a type of SQLAlchemy or of the dialect, or in
        a ``TypeDecorator`` over one. Each key passes the column's custom type's conversion, where it has one, and is
        then an ``int`` within signed 64 bits (or a whole ``Decimal``), a ``str``, or a ``uuid.UUID`` or its text, as
        the column stores; at most 256 different keys, each taking one condition of the request's budget.

        ``query_vector`` is a vector, such as a model makes of the user's words, on a table built with
        ``vector_search`` on PostgreSQL with pgvector, SQLite with sqlite-vec, DuckDB, Oracle, MariaDB (through a
        ``mariadb+`` URL, or a ``mysql+`` one on a MariaDB server) or SQL Server 2025: the rows are at most ``top_k``
        of those every other filter leaves, the nearest to it by the declared distance, and with no applied order they
        come nearest first, a tie broken by the key (PRD-F49, PRD-O10). It is a filter, so ``recordsTotal`` and the
        caches' keys do not change, and ``recordsFiltered`` is the number of rows kept. When at most
        ``max_exact_rows`` rows with a vector match, the rows are exact. Above it, a request without a filter gets the
        database's answer under the index, and one with a filter, unless the table sets ``max_exact_rows``, the rows
        that pass it among the 1,000 nearest without it, or exact ones up to 500,000 matching rows (PRD-C21); on
        SQLite, DuckDB, Oracle, MariaDB and SQL Server they are exact at every size, but on Oracle above a
        ``max_exact_rows`` the table sets. A row whose vector is NULL, or a zero vector under cosine, is never among the
        nearest (before DuckDB 2.0 a zero vector ranks last instead); beside a ``query_text`` its text can still find
        it. The vector is a sized, ordered iterable of ``dimensions`` real numbers (a NumPy array passes), and the
        table's unique key is one column of the kinds ``ranked`` takes.

        ``query_text`` is the user's text, beside its ``query_vector``, on a table built with ``full_text_search``: the
        rows are at most ``top_k``, the best when the text's full-text ranking and the nearest rows are fused by
        reciprocal rank, each half under every filter (PRD-F50); with no applied order they come in fused order, a tie
        by the place among the nearest rows, then among the text matches (PRD-O11); without ``query_vector`` the rows
        are the text's best ``top_k``. It too needs a unique key of one column of those kinds. A control character is
        answered ``invalid_character`` and more than 1,000 characters ``value_too_long``, with a message of its own (the
        search text's bound is 255); a text empty once trimmed is none.

        A mistake the user can fix is answered with its ``errorCode`` (see ``DTResponse``) and logged once, before
        any statement of the page runs; a refused answer then reads only ColumnControl's lists (PRD-R8). Any other
        failure raises. A request for all rows (``length`` -1) is answered with every row from ``start`` when they are
        at most the ``max_length`` it was read with, and otherwise refused with ``page_out_of_range`` and the counts,
        which alone run before it (PRD-C11).

        Raises:
            TypeError: ``cache_namespace`` is not a ``str``; or ``ranked`` is given for a key column of another kind,
                of a type of the app's own, or of a custom type over another or that defines more than its stored
                type and its conversion, or is no
                sequence, is text or bytes, or holds a key that is no row key of the table (None, not of the key
                column's kind, or refused by its custom type's conversion); or ``query_vector`` is given for a table
                without ``vector_search``, or beside ``ranked``, or is no sized, ordered iterable of real numbers
                (text, bytes, a mapping, a set, an iterator, or an element that is a bool or no ``numbers.Real``), or
                the table's key column is of a kind ``ranked`` refuses; or ``query_text`` is given for a table
                without ``full_text_search`` or with such a key column, beside ``ranked``, or is no ``str``.
            ValueError: ``cache_namespace`` is empty, ``ranked`` holds a whole number outside the range the key
                column declares, a ``Decimal`` that is no whole number, text that is no UUID for a UUID key column,
                text that does not encode as UTF-8 or holds a NUL character, or more than 256 different keys; or
                ``query_vector`` holds another number of elements than ``dimensions``, an element that is NaN,
                infinite or larger in magnitude than 3.4028235e38, or is the zero vector under cosine; or one of
                the three is given and the table's unique key has several columns.
            SchemaError: ``query_vector`` is given on a database other than PostgreSQL with pgvector, SQLite with
                sqlite-vec, DuckDB, Oracle, MariaDB or SQL Server 2025, or on SQLite, DuckDB, Oracle, MariaDB or SQL
                Server beside what only pgvector has (``extension_schema``, ``vector_type='halfvec'``, and on SQLite
                and MariaDB ``inner_product``), on SQL Server beside more than 1,998 dimensions or on a server without
                vectors (before 2025: the one error a statement may precede, which asks the server's edition once per
                engine), or on Oracle through SQLAlchemy's cx_Oracle dialect; after every mistake above.
        """
        waits = AsyncSQL(source, self._source, check_cache_namespace(cache_namespace))
        _ = check_limit(self._joined, scope, 'scope')
        return await self._fetch(params, waits, scope, (ranked, query_vector, query_text))

    def fetch_sync(  # noqa: PLR0913  # public method: two positional arguments, every option keyword-only with a default
        self,
        params: DTParams,
        source: SyncSource,
        /,
        *,
        scope: SQLColumnExpression[bool] | TextClause | None = None,
        cache_namespace: str | None = None,
        ranked: Sequence[object] | None = None,
        query_vector: Collection[SupportsFloat] | None = None,
        query_text: str | None = None,
    ) -> DTResponse:
        """``fetch`` for a ``Session`` or ``Connection``, with the same ``scope``, ``cache_namespace``, ``ranked``,
        ``query_vector`` and ``query_text``.

        Raises:
            TypeError: the table's ``total_cache`` is an ``AsyncTotalStore``, which only ``fetch`` can await, or as
                ``fetch`` raises it.
            ValueError: as ``fetch`` raises it.
            SchemaError: as ``fetch`` raises it.
        """
        if self._total_cache is not None:
            require_sync_store(self._total_cache)
        waits = SyncSQL(source, self._source, check_cache_namespace(cache_namespace))
        _ = check_limit(self._joined, scope, 'scope')
        return drive(self._fetch(params, waits, scope, (ranked, query_vector, query_text)))

    async def check_vector_search(self, source: AsyncSource) -> bool:
        """Check, on an ``AsyncSession`` or ``AsyncConnection``, that the database can answer the table's
        ``vector_search`` (PRD-D25): optional, at start-up, and nothing else depends on it. On PostgreSQL it reads only
        the catalogue and the settings; on SQLite and DuckDB it counts the stored values that are no vector of
        ``dimensions`` over the whole table (under child vectors, the child table), a read of every row; on Oracle it
        reads the column's type in the catalogue, and counts them where the column is flexible, and with
        ``max_exact_rows`` set looks for the column's HNSW index; on MariaDB and SQL Server it reads the column's type
        in the catalogue alone. A WARNING is logged for each finding that costs speed or leaves something unchecked,
        before any raise.

        Returns:
            False when it logged a WARNING, True when it found nothing.

        Raises:
            TypeError: the table has no ``vector_search``.
            SchemaError: one, listing every finding by which a request would raise: another database than PostgreSQL,
                SQLite, DuckDB, Oracle, MariaDB or SQL Server 2025; on PostgreSQL no pgvector or one before 0.8.0, the
                extension in another schema than ``extension_schema`` (or where the search_path does not find it), a
                vector column that does not exist, is of other dimensions or of no type of pgvector's that a request
                reads (a ``halfvec`` under ``vector_type='vector'`` is a WARNING), or neither iterative scan on;
                on SQLite, DuckDB, Oracle, MariaDB and SQL Server what a request refuses there, a vector column the
                table cannot read or of another type, and, but on MariaDB and SQL Server, the rows whose value is no
                vector of ``dimensions`` (their number and the condition that finds them; on SQLite also sqlite-vec
                not loaded; on SQL Server a server without vectors).
        """
        vectors = self._vectors, () if self._child else self._tie_breakers
        return await check_vector(AsyncSQL(source, self._source), self._vector_search, vectors)

    def check_vector_search_sync(self, source: SyncSource) -> bool:
        """``check_vector_search`` for a ``Session`` or ``Connection``.

        Returns:
            As ``check_vector_search`` returns.

        Raises:
            TypeError: as ``check_vector_search`` raises it.
            SchemaError: as ``check_vector_search`` raises it.
        """
        vectors = self._vectors, () if self._child else self._tie_breakers
        return drive(check_vector(SyncSQL(source, self._source), self._vector_search, vectors))

    def _beside_the_request(
        self, ranked: object, vector: object, text: object, dialect: Dialect
    ) -> tuple[Query | None, str | None]:
        """The app's query vector as floats, with the table's declaration (PRD-F49), and its query text, alone or beside
        the vector (PRD-F50): the app's mistakes first, so that its own tests on SQLite find them, and then what the
        database cannot answer, as far as its ``dialect`` alone tells (PRD-D25, ``refuse_unanswered``). The user's
        mistakes are answered (``_statements``)."""
        read = read_query_text(text, declared=self._full_text is not None, ranked=ranked is not None)
        if vector is None:
            return None, read
        checked = query_vector(vector, self._vector_search, ranked=ranked is not None)
        refuse_unanswered(dialect, checked[0], subject='query_vector')
        return checked, read

    def _with_keys(self, ranked: object, query: tuple[Query | None, str | None], dialect: Dialect) -> _Beside:
        """What comes beside the request, once the database is connected, which the key column's type is read for: the
        app's ranked list, each key once in the form the rows are ranked by there (PRD-F48, ``RankedKey``), and
        ``query``, whose rows are read back by the same key."""
        for name, given in (('query_text', query[1]), ('query_vector', query[0])):
            if given is not None:
                _ = ranked_key(ranked_key_column(self._tie_breakers, name), dialect, name)
        if query[0] is not None:  # again: whether a server is MariaDB or MySQL is told by its connection alone
            refuse_unanswered(dialect, query[0][0], subject='query_vector')
        if ranked is None:
            return None, *query
        return ranked_keys(ranked, ranked_key(ranked_key_column(self._tie_breakers), dialect).key), *query

    @cached_property
    def _child_sources(self) -> tuple[FromClause, ...]:
        """What the library joins to the source (``ChildVectors``, ``ChildText``), each a table or a subquery of the
        app's."""
        return tuple(child.source for child in (self._child, self._child_text) if child is not None)

    async def _fetch(
        self, params: DTParams, waits: Waits, scope: Limit | None, given: tuple[object, object, object]
    ) -> DTResponse:
        """``fetch`` and ``fetch_sync``, written once: each statement runs through ``waits``. Beside the request come
        the app's ranked list, its query vector and its query text, as ``given``."""
        query = self._beside_the_request(*given, dialect_of(waits))
        dialect = await connected(waits)
        beside = self._with_keys(given[0], query, dialect)
        note_untested(dialect)
        if beside[1] is not None and (refusal := await incapable(waits, dialect, subject='query_vector')) is not None:
            raise SchemaError(refusal)
        lists = listing(params, self._columns, builder=self._searchbuilder_options)
        waits.unknown = cache(partial(unknown_part, (self._base_filter, scope), own_tables(self._source)))
        try:
            statements = self._statements(params, dialect, scope, lists, beside)
        except InvalidFilterError as found:
            plain = self._of_refused(lists.columns(refused=True), scope, dialect)
            return await self._with_lists(refused(params, found), waits, lists, plain, {})
        total, counted, drawn = await self._counts(waits, statements)
        filtered, bounded = bounded_count(counted, self._bound, filters=not statements.unfiltered)
        if (refusal := too_many_rows(params, total, filtered, params.max_length, bounded)) is not None:
            return await self._with_lists(refusal, waits, lists, statements.plain, {})
        rows = await self._rows(waits, statements, (params.start, filtered, bounded), drawn)
        response = self._response(params, total, filtered, rows)
        response.recordsFilteredBounded = bounded
        response.searchPanes, kept = await self._option_lists(waits, statements, lists.panes, drawn)
        return await self._with_lists(response, waits, lists, statements.plain, kept)

    async def _rows(
        self, waits: Waits, statements: _Statements, counted: tuple[int, int, bool | None], drawn: Sequence[object]
    ) -> Sequence[Mapping[str, object]]:
        """The rows of the page from ``start``, with the filtered count and whether it is bounded (``counted``). A
        ``start`` at or past a count taken here is the empty page (PRD-C3): its statement would sort every matching row
        to skip them all. A stored total may be from before rows were added, so its page still runs."""
        start, filtered, bounded = counted
        past_the_end = not bounded and start >= filtered and self._counted_here(statements)
        page = statements.page
        if page is None or past_the_end:
            return ()
        return self._with_empty(await self._page(waits, page, statements, drawn), statements)

    def _with_empty(
        self, rows: Sequence[Mapping[str, object]], statements: _Statements
    ) -> Sequence[Mapping[str, object]]:
        """``rows`` with every row field None (#602) on a table that shows them, for a request that reads none: one
        without a query vector."""
        if self._shown is None or statements.fields is not None:
            return rows
        return [self._shown.empty(row) for row in rows]

    def _counted_here(self, statements: _Statements) -> bool:
        """Whether the request's filtered count is taken here, not read as the stored total (PRD-C8)."""
        return not statements.unfiltered or self._total_cache is None or statements.all_rows

    async def _page(
        self, waits: Waits, page: RowsSelect, statements: _Statements, drawn: Sequence[object]
    ) -> Sequence[Mapping[str, object]]:
        """The rows of the page, read by ``page``. In the ranked list's order (PRD-O9) the statement reads every match,
        at most one for each key the database finds equal, with the key last; they are ranked here and the window cut
        from them, and the key goes no further (PRD-C6). With a query vector it takes the draw's keys
        (``_nearest_page``)."""
        ranking, nearest = statements.ranking, statements.nearest
        if nearest is not None:
            return await self._nearest_page(waits, page, statements, drawn)
        result = await waits.execute(page)
        if ranking is None:
            # A row's keys are the labels of the declared columns, each a `str`; SQLAlchemy types them wider
            return cast('Sequence[Mapping[str, object]]', result.mappings().all())
        key, ranked, start, length = ranking
        names = [column.name for column in self._columns]
        rows = ranked_rows(result.all(), ranked, lambda row: key.read(row[-1]))
        return [dict(zip(names, row[:-1], strict=True)) for row in rows[start : start + length]]

    async def _nearest_page(
        self, waits: Waits, page: RowsSelect, statements: _Statements, drawn: Sequence[object]
    ) -> Sequence[Mapping[str, object]]:
        """The page of a query vector's rows (PRD-F49), with the key read last: in the draw's order the statement takes
        the window's keys, and the rows come in the draw's order; under an applied order it takes every key of the
        draw and cuts its own window. The keys are read and bound in the type the key column stores, so each comes
        back as it was drawn (on Oracle padded, ``bound_keys``); a page that finds fewer rows than the window's keys
        logs ``lost_rows``. On a table that shows row fields (#602) they are read for the page's keys
        (``_with_fields``)."""
        nearest = cast('Nearest', statements.nearest)
        window = draw_window(drawn, nearest.window, by_rank=True)
        taken = draw_window(drawn, nearest.window, by_rank=nearest.by_rank)
        result = await waits.execute(page, {NEAREST_KEYS: self._bound_keys(waits, taken)})
        read = result.all()
        if nearest.by_rank:
            read = ranked_rows(read, window, lambda row: row[-1])
        if len(read) < len(window):
            lost_rows(len(window) - len(read), self._tie_breakers[0].key, LOST_ROWS)
        return await self._with_fields(waits, statements.fields, read)

    async def _with_fields(
        self, waits: Waits, fields: RowsSelect | None, read: Sequence[Sequence[object]]
    ) -> Sequence[Mapping[str, object]]:
        """The rows of the page ``read``, each its declared columns and then its key, each with its distance and its
        nearest child's columns, read by ``fields`` for those keys (#602); a row the statement does not find has no
        usable vector. Without ``fields`` or rows, the rows as they are."""
        rows = self._named(read)
        if fields is None or not rows:
            return rows
        keys = [row[-1] for row in read]
        found = (await waits.execute(fields, {NEAREST_KEYS: self._bound_keys(waits, keys)})).all()
        return cast('Shown', self._shown).filled_all(rows, keys, found)

    def _bound_keys(self, waits: Waits, keys: Sequence[object]) -> list[object]:
        """``keys``, a draw's, as a statement binds them (``bound_keys``: on Oracle padded)."""
        return bound_keys(waits.dialect, keys)

    def _named(self, read: Sequence[Sequence[object]]) -> list[dict[str, object]]:
        """The rows ``read``, each its declared columns' values and then its key, as rows by the columns' names."""
        names = [column.name for column in self._columns]
        return [dict(zip(names, row[:-1], strict=True)) for row in read]

    # -- building ---------------------------------------------------------------------------------------------------

    def _statements(
        self,
        params: DTParams,
        dialect: Dialect,
        scope: Limit | None,
        lists: Listing,
        beside: _Beside,
    ) -> _Statements:
        """Every statement of the request, built before any runs: a bad filter never leaves a half-run query. Beside
        the request come the app's ranked list and its query vector, either or neither: the filters (``_filters``),
        the counts (``_counted``), the page (``_page_of``) and, when the request asks for them, the panes' counts
        (``_pane_counts``).

        Raises:
            InvalidFilterError: the one of the user's mistakes that decides the answer, from the plan or from the
                conditions built here. It is raised in one place, once every condition is built.
        """
        ranked, vector, text = beside
        mistakes = Mistakes()
        request = plan(params, self._columns, self._describe, mistakes, ranked)
        limits = self._limits(scope, dialect)
        limited = select(*(self._sql(column).label(column.name) for column in self._columns)).select_from(self._source)
        filters = self._filters(request, limits, limited.where(*limits), dialect, mistakes)
        with mistakes.part():
            check_query_text(text)
        mistakes.raise_first()
        total, filtered = self._counted(filters)
        # All rows are asked for at most the maximum: the filtered count, run first, refuses any more (PRD-P13)
        all_rows = params.length == ALL_ROWS
        narrows = bool(filters.conditions) or (vector, text) != (None, None)
        length = params.max_length if all_rows else params.length
        length = bounded_length(length, params.start, self._bound, filters=narrows)
        page, ranking, nearest = self._page_of(filters, dialect, (params.start, length), (vector, text))
        fields = self._fields_of(vector, limits, dialect)
        # The panes' counts are built only for a request that asks for them (PRD-R8)
        asked = counts_asked(params, filtered=narrows)
        counts, last_nearest = self._pane_counts(filters, dialect, lists.panes, (vector, text)) if asked else ({}, None)
        plain = self._plain(lists.columns(refused=False), limits, dialect)
        return _Statements(
            total,
            filtered,
            page,
            unfiltered=not narrows,
            all_rows=all_rows,
            counts=counts,
            plain=plain,
            ranking=ranking,
            nearest=nearest,
            last_nearest=last_nearest,
            fields=fields,
        )

    def _filters(
        self, request: Plan, limits: list[Limit], limited: RowsSelect, dialect: Dialect, mistakes: Mistakes
    ) -> _Filters:
        """The request's filters over ``limited``, the rows under ``limits``: the ranked list's, a filter as any other
        under every count (PRD-F48), bound in the stored type, and the plan's (``_conditions``)."""
        key = None if request.ranked is None else ranked_key(self._tie_breakers[0], dialect)
        listed: list[ColumnElement[bool]] = (
            [] if key is None else [named_apart(key.column.in_([key.bound(each) for each in request.ranked or ()]))]
        )
        return _Filters(request, limits, limited, self._conditions(request, dialect, mistakes), listed, key)

    def _counted(self, filters: _Filters) -> tuple[Select[int], Select[int]]:
        """The statements of ``recordsTotal``, under the limits, and of ``recordsFiltered``: a bounded count reads at
        most one match past the bound (PRD-C20)."""
        total = select(func.count()).select_from(self._source)
        rows = filters.rows
        counted = rows if self._bound is None or not filters.conditions else rows.limit(self._bound + 1)
        return total.where(*filters.limits), select(func.count()).select_from(counted.subquery())

    def _page_of(
        self, filters: _Filters, dialect: Dialect, window: tuple[int, int], query: tuple[Query | None, str | None]
    ) -> tuple[RowsSelect | None, _Ranking | None, Nearest | None]:
        """The page's statement, None for a page of no row (``_paged``); with a query vector its draw (``_nearest``),
        with the text half of a query text (``_with_text``), and a page that finds the draw's keys through
        ``_in_draw``: in the draw's order with the key last, under an applied order in it with its own window
        (PRD-F49, PRD-O10)."""
        vector, text = query
        if vector is None and text is None:
            return *self._paged(filters, dialect, window), None
        rows, request = filters.rows, filters.request
        nearest = self._drawn(vector, rows, request, dialect, window)
        start, length = window
        page = None
        if length:
            keyed = rows.where(self._in_draw(dialect, by_vector=vector is not None))
            key = self._drawn_key(dialect).label(_RANKED_KEY)
            keyed = keyed.add_columns(key)
            page = self._ordered(keyed, request, dialect).offset(start).limit(length) if request.order else keyed
        return page, None, self._with_text(nearest, rows, dialect, text)

    def _fields_of(self, vector: Query | None, limits: list[Limit], dialect: Dialect) -> RowsSelect | None:
        """The statement of the page's row fields under ``vector`` (#602, ``fields_statement``): over the rows under
        ``limits`` whose key is among the page's, bound as ``NEAREST_KEYS``, and their vectors with a usable distance,
        a number on PostgreSQL (where the statement holds the vector, so it takes ``fresh_condition``), as the
        ``ExactEngine`` writes it elsewhere (``ExactEngine.usable``), on MariaDB and SQL Server filtered first
        (``ExactEngine.kept``). None without a query vector or row fields."""
        if vector is None or self._shown is None:
            return None
        declaration = vector[0]
        vectors = self._vectors.columns[declaration.field]
        exact = exact_engine(dialect)
        if exact is not None:
            computed, fresh, usable, kept = exact.distance(vector, vectors), [], exact.usable, exact.kept
        else:
            computed, fresh, usable, kept = distance(vector, vectors, dialect)[0], [fresh_condition()], a_number, None
        rows = (self._source, self._tie_breakers[0], self._drawn_key(dialect))
        with_vector = vectors.is_not(None) if exact is None else exact.has_vector(declaration, vectors)
        conditions = [*self._beside_children(limits), self._in_draw(dialect, by_vector=True), with_vector, *fresh]
        return fields_statement(self._shown, rows, computed, (conditions, usable), kept=kept)

    def _beside_children(self, limits: list[Limit]) -> list[ColumnElement[bool]]:
        """``limits`` as they stand where the child vectors are joined to the rows (``set_apart``), else as they are."""
        limiting = cast('list[ColumnElement[bool]]', limits)
        return limiting if self._child is None else set_apart(limiting, self._tie_breakers[0], self._source)

    def _pane_counts(
        self,
        filters: _Filters,
        dialect: Dialect,
        panes: Mapping[str, Column],
        query: tuple[Query | None, str | None],
    ) -> tuple[dict[str, Counts], tuple[str, Nearest] | None]:
        """The statements of each pane's list with its counts (``_counted_list``, ``_Statements.counts``), and with a
        query vector and a selection in the pane ``searchPanesLast`` names, that pane's own draw (``_last_draw``). The
        pane's counts are taken without its selection (``last_pane_apart``), and with a query vector the counts are
        taken within a draw's keys (PRD-R8)."""
        apart = last_pane_apart(filters.request, filters.built)
        last_key, without_last = (
            (None, filters.conditions) if apart is None else (apart[0], [*apart[2], *filters.listed])
        )
        within = [] if query == (None, None) else [self._in_draw(dialect, by_vector=query[0] is not None)]
        counts = {
            key: (
                column,
                *self._counted_list(
                    column,
                    filters.limits,
                    [*(without_last if key == last_key else filters.conditions), *within],
                    dialect,
                ),
            )
            for key, column in panes.items()
        }
        return counts, self._last_draw(filters, dialect, panes, query, (last_key, without_last))

    def _last_draw(
        self,
        filters: _Filters,
        dialect: Dialect,
        panes: Mapping[str, Column],
        query: tuple[Query | None, str | None],
        last: tuple[str | None, list[ColumnElement[bool]]],
    ) -> tuple[str, Nearest] | None:
        """With a query vector and a selection in the pane ``searchPanesLast`` names, ``last`` (its key and every other
        condition), that pane's key and its own draw, taken without its selection, whose keys its counts take (PRD-R8).
        Drawn only when its counts are read."""
        (vector, text), (key, without_last) = query, last
        if query == (None, None) or key is None or key not in panes:
            return None
        rows = filters.limited.where(*without_last)
        drawn = self._drawn(vector, rows, filters.request, dialect, (0, 0))
        return key, self._with_text(drawn, rows, dialect, text)

    def _drawn(
        self, vector: Query | None, rows: RowsSelect, request: Plan, dialect: Dialect, window: tuple[int, int]
    ) -> Nearest:
        """The draw of a query vector (``_nearest``), or of a query text alone (PRD-F50): no vector half, so the text
        half's keys are the draw's, at most the text's ``top_k``, read back as a query vector's are."""
        if vector is not None:
            return self._nearest(vector, rows, request, dialect, window)
        return Nearest(None, 0, None, None, window, not request.order, self._text_top_k, '', '')

    def _nearest(
        self, vector: Query, rows: RowsSelect, request: Plan, dialect: Dialect, window: tuple[int, int]
    ) -> Nearest:
        """A query vector's draw (``Nearest``) over ``rows``, the rows under the base filter, the scope and the
        conditions it is drawn under (the request's, or the pane ``searchPanesLast`` names without its selection:
        PRD-R8; PRD-F49, PRD-C21, PRD-O10, decision 029). The page over it is ``_page_of``'s.

        Both draws compute the distance to the vector (``pgvector.distance``) and keep the rows whose distance is a
        number: neither NULL nor NaN (a zero vector under cosine), which sorts above every number. The exact draw
        computes it for every row the filters leave in a ``MATERIALIZED`` CTE, which no index can order, and sorts
        them; the other orders by the distance alone, the index's own operator ascending, takes ``top_k`` and ranks
        them, since an index returns rows slightly out of distance order (``own_draws``). Under child vectors both draw
        the rows' child rows, joined on the key (the child's ``parent_key``), and group them to rows, the other taking
        ``max_exact_rows`` child rows (``child_draws``, PRD-D26). Rows without a vector are left out of both, so the
        exact draw computes no distance for them. What a draw with a filter runs above the bound before the index's is
        ``_filtered``'s. On a database that answers every request exact (SQLite, DuckDB, Oracle, MariaDB, SQL Server)
        the draw is ``_exact_nearest``'s."""
        if exact_engine(dialect) is not None:
            return self._exact_nearest(vector, rows, request, dialect, window)
        declaration = vector[0]
        key = ranked_key(self._tie_breakers[0], dialect, 'query_vector')
        vectors = self._vectors.columns[declaration.field]
        computed, vector_type = distance(vector, vectors, dialect)
        child = self._child
        pairs = self._with_children(rows)
        drawn = pairs.with_only_columns(key.column.label('k'), computed.label('d')).where(
            vectors.is_not(None), fresh_condition()
        )
        with_vector = pairs.with_only_columns(literal(1)).where(vectors.is_not(None))
        exact, index = (own_draws if child is None else child_draws)(drawn, computed, declaration)
        return Nearest(
            with_vector_up_to(with_vector, declaration.exact_up_to),
            declaration.exact_up_to,
            exact,
            index,
            window,
            not request.order,
            declaration.top_k,
            declaration.field,
            vector_type,
            capped_at=None if child is None else declaration.exact_up_to,
            filtered=self._filtered(vector, rows, drawn, with_vector, dialect),
        )

    def _filtered(
        self, vector: Query, rows: RowsSelect, drawn: RowsSelect, with_vector: Select[int], dialect: Dialect
    ) -> Filtered | None:
        """What a draw over ``rows`` runs above the bound when a filter narrows them, one of the request's or one inside
        the source (``seen_inside``): an index's own answer under a filter can hold hardly any of the nearest rows
        (PRD-C21, #704). None without a filter, and under a declared ``max_exact_rows``, whose meaning is the app's."""
        inside, probed = self._inside
        if vector[0].max_exact_rows is not None or (rows.whereclause is None and not inside):
            return None
        survivors = self._survivors(vector, rows, dialect, probed)
        return filtered_draws(survivors, drawn, with_vector, vector[0], by_child=self._child is not None)

    def _survivors(
        self, vector: Query, rows: RowsSelect, dialect: Dialect, probed: Probed | None
    ) -> tuple[RowsSelect, Expr, Expr | None] | None:
        """The probe's rows (``nearest_unfiltered``) that every filter leaves, their keys ``k`` and distances ``d``,
        the stored vector column they are ordered by and the stored key, None for child rows, which are grouped by it:
        found by their key among ``rows``, so that a filter means what it means in every other statement; a limit that
        joins the child table itself has one child row in each of ``rows``, and that one must be the probe's, not
        another of the same key. None where no stored table can be probed (``seen_inside``), or for a ``top_k`` too
        large (``probes``)."""
        if probed is None or not probes(vector[0].top_k):
            return None
        found_by, key, vectors = probed
        nearest = nearest_unfiltered((key, distance(vector, vectors, dialect)[0]), vectors, fresh_condition())
        passing = self._passing(rows, nearest, found_by, dialect)
        if self._joins_the_child(rows):
            joined = distance(vector, self._vectors.columns[vector[0].field], dialect)[0]
            passing = passing.where(joined == nearest.c.dtb_d)
        return passing, vectors, None if self._child else key

    def _joins_the_child(self, rows: RowsSelect) -> bool:
        joined = joined_by(rows._where_criteria, self._source)  # pyright: ignore[reportPrivateUsage]
        return self._child is not None and not joined.isdisjoint(own_tables(self._child.source))

    def _passing(self, rows: RowsSelect, nearest: CTE | Subquery, found_by: Expr, dialect: Dialect) -> RowsSelect:
        """The rows of a probe, ``nearest``, their keys ``dtb_k`` and distances ``dtb_d``, that ``rows``'s filters
        leave: the key as the page reads it, ``k``, and the distance ``d``."""
        read = ranked_key(self._tie_breakers[0], dialect, 'query_vector').column
        joined = rows.join(nearest, found_by == nearest.c.dtb_k)
        return joined.with_only_columns(read.label('k'), nearest.c.dtb_d.label('d'))

    @cached_property
    def _inside(self) -> tuple[bool, Probed | None]:
        """Whether the source leaves out rows itself, and what a probe reads without that filter (``seen_inside``)."""
        field = cast('VectorSearch', self._vector_search).field
        child = None if self._child is None else (self._child.source, self._child.parent_key)
        return seen_inside(self._source, self._tie_breakers[0], field, child)

    def _exact_nearest(
        self, vector: Query, rows: RowsSelect, request: Plan, dialect: Dialect, window: tuple[int, int]
    ) -> Nearest:
        """A query vector's draw on a database that answers every request exact (``exact_engine``: SQLite with
        sqlite-vec, DuckDB, Oracle, MariaDB, SQL Server; PRD-F49, PRD-C21, decisions 030, 034, 035, 037 and 038): no
        count decides it and ``max_exact_rows`` changes nothing, but on Oracle (``_indexed``); the rows with a vector
        the filters leave, their keys as the draw reads them (``_drawn_key``) and their distance
        (``ExactEngine.distance``), the ``top_k`` nearest (``ExactEngine.nearest_first``), a distance that is no number
        last and dropped when read (``exact_draw``).
        Under child vectors (PRD-D26) the distance of each child row with a vector is computed first and then grouped
        to its row, the least, which leaves a NULL distance out (``ExactEngine.nearest_children``); no draw is
        capped."""
        declaration, engine = vector[0], cast('ExactEngine', exact_engine(dialect))
        vectors = self._vectors.columns[declaration.field]
        computed = engine.distance(vector, vectors)
        drawn = (
            self._with_children(rows)
            .with_only_columns(self._drawn_key(dialect).label('k'), computed.label('d'))
            .where(engine.has_vector(declaration, vectors))
        )
        grouped = drawn if self._child is None else engine.nearest_children(drawn)
        draw = exact_draw(grouped, engine, declaration.top_k)
        exact_up_to, named = declaration.exact_up_to, declaration.field
        indexed = self._indexed(vector, rows, dialect, engine)
        by_rank, top_k = not request.order, declaration.top_k
        return Nearest(None, exact_up_to, draw, draw, window, by_rank, top_k, named, '', indexed=indexed)

    def _indexed(self, vector: Query, rows: RowsSelect, dialect: Dialect, engine: ExactEngine) -> Indexed | None:
        """What a draw over ``rows`` takes from the vector index of a database that answers exact, under a
        ``max_exact_rows`` the table sets (``Indexed``, PRD-C21, #691); None without one, on a database without such a
        draw, and under child vectors."""
        declaration = vector[0]
        if engine.index is None or declaration.max_exact_rows is None or self._child is not None:
            return None
        found = self._by_index(vector, rows, dialect, (engine, engine.index))
        if found is None:
            return None
        with_vector = rows.with_only_columns(literal(1)).where(
            engine.has_vector(declaration, self._vectors.columns[declaration.field])
        )
        drawn, serves = found
        counted = with_vector_up_to(with_vector, declaration.max_exact_rows)
        return Indexed(counted, engine.nearest_first(drawn, declaration.top_k), serves)

    def _by_index(
        self, vector: Query, rows: RowsSelect, dialect: Dialect, engine: tuple[ExactEngine, IndexDraw]
    ) -> tuple[RowsSelect, Callable[[Waits], Awaitable[bool]] | None] | None:
        """The keys ``k`` and distances ``d`` an index finds for ``rows``: without a filter the ``top_k`` nearest; with
        one, of the request's or inside the source (``seen_inside``), a probe's rows that pass it, beside
        ``Indexed.serves``. None where no stored table can be probed or ``top_k`` is too large (``probes``)."""
        exact, index = engine
        declaration = vector[0]
        inside, probed = self._inside
        if rows.whereclause is None and not inside:
            computed = exact.distance(vector, self._vectors.columns[declaration.field])
            read = rows.with_only_columns(self._drawn_key(dialect).label('k'), computed.label('d'))
            return index.nearest(read, declaration.top_k), None
        if probed is None or not probes(declaration.top_k):
            return None
        found_by, key, vectors = probed
        computed = exact.distance(vector, vectors)
        read = select(key.label('dtb_k'), computed.label('dtb_d'))
        nearest = index.nearest(read, PROBE_ROWS).subquery('dtb_probe')
        return self._passing(rows, nearest, found_by, dialect), partial(index.probe_serves, key=key, vectors=vectors)

    def _with_children(self, rows: RowsSelect, child: _Child | None = None) -> RowsSelect:
        """``rows`` and, under child vectors (PRD-D26) or ``child``, joined to their child rows on the child's
        ``parent_key``, so that each row comes once for each of its child rows, its key read from the row's side."""
        child = self._child if child is None else child
        if child is None:
            return rows
        # the row's key first: SQLite compares by the collation of the first
        return self._apart(rows).join(child.source, self._tie_breakers[0] == child.source.columns[child.parent_key])

    def _drawn_key(self, dialect: Dialect) -> Expr:
        """The key column as a draw reads it and the page reads it back: as the driver reads it on SQLite, where the
        keys go back as one JSON array (``sqlite_vec.in_draw``), else in the type it stores (PRD-F49)."""
        key = ranked_key(self._tie_breakers[0], dialect, 'query_vector')
        exact = exact_engine(dialect)
        return key.raw if exact is not None and exact.raw_keys else key.column

    def _with_text(self, nearest: Nearest, rows: RowsSelect, dialect: Dialect, text: str | None) -> Nearest:
        """``nearest`` with the text half of a query text over ``rows`` (PRD-F50): the keys of the rows its full-text
        query matches, best score first, a tie by the key, at most ``top_k``, the text bound as ``QUERY_TEXT``; as it
        is without one. A NULL score sorts last. Under ``child_text`` a row's score is its best-matching child row's
        (``best_children``)."""
        if text is None or self._full_text is None:
            return nearest
        match, score = self._full_text
        own = own_tables(self._source).union(*map(own_tables, self._child_sources))
        match = _beside_others(match, "full_text_search's query", own, dialect)
        key = self._drawn_key(dialect)
        pair = cast('tuple[ClauseElement, ...]', (match, score))
        if self._child_text is None:
            rows, joined = self._beside_a_search(rows, pair), joined_by(pair, self._source)
            if not joined:
                # a NULL score last, written as each database takes it (MySQL and SQL Server have no NULLS LAST)
                best_first = self._by(score, True, dialect), key
                matched = rows.with_only_columns(key.label('k')).where(match).order_by(*best_first)
                return replace(nearest, text=matched.limit(nearest.top_k), words=text)
        else:
            rows = self._with_children(rows, self._child_text)
        # a row may match several times, by its child rows or by those of a table the query joins: its best counts
        scored = rows.with_only_columns(key.label('k'), score.label('s')).where(match)
        by_score = partial(self._by, descending=True, dialect=dialect)
        matched = best_children(scored, nearest.top_k, by_score, unflattened=_unflattened(dialect))
        return replace(nearest, text=matched, words=text)

    def _beside_a_search(self, rows: RowsSelect, pair: tuple[ClauseElement, ...]) -> RowsSelect:
        """``rows`` as they stand beside a full-text ``pair``: where it joins a table that no limit joins, a subquery of
        a limit over that table would look at the one joined row (``set_apart``)."""
        conditions = rows._where_criteria  # pyright: ignore[reportPrivateUsage]
        reads_more = joined_by(pair, self._source) - joined_by(conditions, self._source)
        return self._apart(rows) if reads_more else rows

    def _apart(self, rows: RowsSelect) -> RowsSelect:
        """The keys of ``rows``, whose conditions stand as they do beside a table that is joined (``set_apart``)."""
        key, conditions = self._tie_breakers[0], rows._where_criteria  # pyright: ignore[reportPrivateUsage]
        alone = cast('RowsSelect', cast('object', select(key).select_from(self._source)))
        return alone.where(*set_apart(conditions, key, self._source))

    def _in_draw(self, dialect: Dialect, *, by_vector: bool) -> ColumnElement[bool]:
        """The rows whose key is among a draw's keys, a query vector's (``by_vector``) or a query text alone's, bound as
        ``NEAREST_KEYS`` when the statement runs: one array in the type the key column stores (a ``text[]`` against a
        ``CHAR(n)`` column compares as text and loses a padded key), as an ``ExactEngine`` takes them (``in_keys``: on
        SQLite one JSON array, ``sqlite_vec.in_draw``; on Oracle an ``IN`` list, ``in_list``; on SQL Server a query
        vector's as one JSON array, ``mssql_vec.in_draw``, and a text alone's as an ``IN`` list)."""
        key = ranked_key(self._tie_breakers[0], dialect, 'query_vector')
        exact = in_keys(dialect, key.column, key.stored, by_vector=by_vector)
        if exact is not None:
            return exact
        if dialect.name != 'postgresql':  # a query text alone (PRD-F50)
            return in_list(key.column, key.stored)
        return in_array(key.column, key.stored)

    def _paged(
        self, filters: _Filters, dialect: Dialect, window: tuple[int, int]
    ) -> tuple[RowsSelect | None, _Ranking | None]:
        """The page's statement, None for a page of no row. In the ranked list's order (PRD-O9) it reads every match
        in the tie-breaker's order, with the key last, and the page is cut once they are ranked: the list's at most
        256 keys bound the rows read, as each key matches at most one row of a unique key. The key is read as the
        driver reads it (``RankedKey``)."""
        start, length = window
        if not length:
            return None, None
        key, request = filters.key, filters.request
        if key is None or request.ranked is None or not request.by_rank:
            return self._ordered(filters.rows, request, dialect).offset(start).limit(length), None
        keyed = filters.rows.add_columns(key.raw.label(_RANKED_KEY))
        return self._ordered(keyed, request, dialect), (key, request.ranked, start, length)

    def _limits(self, scope: Limit | None, dialect: Dialect) -> list[Limit]:
        """The base filter and the scope, those that are set, each as it stands beside the other (``grouped``).

        Raises:
            SchemaError: SQLAlchemy would send the value of one for the other's, the source's or a child table's
                (``refuse_shared_names``).
        """
        given = {'base_filter': self._base_filter, 'scope': scope}
        own = own_tables(self._source)
        limits = [_beside_others(limit, name, own, dialect) for name, limit in given.items() if limit is not None]
        children = [exists(select(literal(1)).select_from(each).correlate(None)) for each in self._child_sources]
        _ = refuse_shared_names(select(literal(1)).select_from(self._source).where(*limits, *children), dialect)
        refuse_a_table_tied(
            given, self._source, dialect
        )  # for which SQLAlchemy writes the subqueries, so the names first
        warn_of_the_last_day(given, called(self._source), dialect, self._told)
        return limits

    def _of_refused(self, columns: Sequence[Column], scope: Limit | None, dialect: Dialect) -> dict[str, Listed]:
        """The lists that a refused request is answered with (``_plain``)."""
        return self._plain(columns, self._limits(scope, dialect), dialect) if columns else {}

    def _plain(self, columns: Sequence[Column], limits: list[Limit], dialect: Dialect) -> dict[str, Listed]:
        """The statements of each column's own list under the base filter and the scope, by the column's name."""
        return {column.name: (column, *self._list(column, limits, dialect)) for column in columns}

    def _list(
        self, column: Column, limits: Sequence[Limit], dialect: Dialect
    ) -> tuple[Select[int], Select[object, int]]:
        """The two statements of a column's option list under ``limits``, the base filter and the scope: the count of
        the rows PRD-F26 calls empty, which is what the empty option selects (PRD-F47), and the other rows grouped by
        value, one more group than ``max_options`` at most. Counting the empty rows by the same condition the
        selection uses keeps the two equal also where a PAD SPACE collation finds ``' '`` equal to ``''``."""
        expr = as_variant(self._sql(column), dialect)
        empty = named_apart(empty_condition(expr, self._type_of(column), dialect))
        value = _listed_as(expr, dialect)
        counted = select(func.count()).select_from(self._source).where(*limits, empty)
        grouped = (
            select(value, func.count())
            .select_from(self._source)
            .where(*limits, not_(empty))
            .group_by(value)
            .limit(self._max_options + 1)
        )
        return counted, grouped

    def _counted_list(
        self,
        column: Column,
        limits: Sequence[Limit],
        conditions: Sequence[ColumnElement[bool]],
        dialect: Dialect,
    ) -> tuple[Select[int, int], Select[object, int, int]]:
        """``_list``'s two statements, each with a second count, the rows under ``conditions`` (PRD-R8). The values are
        grouped twice, over the base filter and the scope and under ``conditions`` too, and the two joined on the
        value: the database compares them, so a count meets its own group whatever spelling a collation that ignores
        case, accents or trailing spaces names each group by, and each grouping can be served by an index. With no
        condition the counts are the totals (the pane ``searchPanesLast`` names, filtered by its own selection alone):
        the rows are grouped once, by ``_list``, and each count is read beside its total."""
        if not conditions:
            counted, grouped = self._list(column, limits, dialect)
            return counted.add_columns(func.count()), grouped.add_columns(func.count())
        expr = as_variant(self._sql(column), dialect)
        empty = named_apart(empty_condition(expr, self._type_of(column), dialect))
        value = _listed_as(expr, dialect)
        source = self._source
        totals = select(value.label('value'), func.count().label('row_count')).select_from(source)
        totals = totals.where(*limits, not_(empty)).group_by(value).subquery()
        under = select(value.label('value'), func.count().label('row_count')).select_from(source)
        under = under.where(*limits, *conditions, not_(empty)).group_by(value).subquery()
        grouped = (
            select(totals.c.value, totals.c.row_count, func.coalesce(under.c.row_count, 0))
            .select_from(totals.outerjoin(under, totals.c.value == under.c.value))
            .limit(self._max_options + 1)
        )
        counted = select(
            select(func.count()).select_from(source).where(*limits, empty).scalar_subquery(),
            select(func.count()).select_from(source).where(*limits, *conditions, empty).scalar_subquery(),
        )
        return counted, grouped

    def _unlistable(self, column: Column) -> str | None:
        """Why the column's values cannot be listed and selected, or None when they can: its stored SQL type must be
        one whose grouping and equality agree, and be of its declared kind (PRD-R8)."""
        stored = stored_type(self._sql(column))
        name = sql_type_name(stored)
        kind = self._type_of(column)
        fits = {
            'string': isinstance(stored, String),  # an `Enum` is a `String`
            'number': isinstance(stored, Integer) or (isinstance(stored, Numeric) and not isinstance(stored, Float)),
            'boolean': isinstance(stored, Boolean),
        }
        if fits.get(kind, False):
            return None
        return (
            f'stores {name}, declared {kind}: a list takes a string type or an Enum declared string, an '
            'integer or a Numeric that is no float declared number, or a Boolean declared boolean'
        )

    def _sql(self, column: Column) -> Expr:
        return self._source.columns[column.source]

    def _describe(self, column: Column) -> Capabilities:
        """Every SQL column can be sorted by unless it is declared not to, and searched as text (PRD-F23) unless it
        is a boolean, whose text is nothing a user reads in the cell. Every SQL column holds a whole value to match."""
        kind = self._type_of(column)
        return Capabilities(kind, column.orderable is not False, searched=kind != 'boolean', whole_string=True)

    def _type_of(self, column: Column) -> ColumnType:
        if column.type is not None:
            return column.type
        sql_type = stored_type(self._sql(column))
        if isinstance(sql_type, Boolean):  # SQL Server's BIT too; a reflected MySQL TINYINT(1) is an Integer
            return 'boolean'
        if isinstance(sql_type, Integer | Numeric | Float):
            return 'number'
        if isinstance(sql_type, Date | DateTime):
            return 'date'
        return 'string'

    def _conditions(
        self, request: Plan, dialect: Dialect, mistakes: Mistakes
    ) -> list[tuple[Filter | Group, ColumnElement[bool]]]:
        """The request's conditions, each with the node of the plan it was built from. One that holds a mistake (a
        number the column cannot hold) is left out, and the mistake kept in ``mistakes``."""
        conditions: list[tuple[Filter | Group, ColumnElement[bool]]] = []
        for node in request.filters:
            built = self._compile(node, dialect, mistakes)
            if built is not None:
                conditions.append((node, named_apart(built)))
        return conditions

    def _compile(self, node: Filter | Group, dialect: Dialect, mistakes: Mistakes) -> ColumnElement[bool] | None:
        """The condition of one node of the plan; None for a condition that holds a mistake (a number outside the
        column's range, kept in ``mistakes``) and for a group left with none (``_group``)."""
        if isinstance(node, Group):
            return self._group(node, dialect, mistakes)
        with mistakes.part():
            return filter_condition(node, as_variant(self._sql(node.column), dialect), dialect)
        return None

    def _group(self, group: Group, dialect: Dialect, mistakes: Mistakes) -> ColumnElement[bool] | None:
        """The condition of a group: its items' that hold no mistake, joined by its logic; None when none is left."""
        built = [self._compile(item, dialect, mistakes) for item in group.items]
        parts = [part for part in built if part is not None]
        if not parts:
            return None
        return _JOINED[group.logic](*parts)

    def _ordered(self, stmt: RowsSelect, request: Plan, dialect: Dialect) -> RowsSelect:
        """The user's order with NULL as the lowest value, then the unique key (the declared one, else the primary
        key) in the direction of the first entry (``_tie_breaking``): the same rows come in the same order, a tie never
        splits across pages, and a descending order is the exact reverse of the ascending one."""
        ordered = [self._sql(item.column) for item in request.order]
        terms = [
            self._by(column, item.descending, dialect) for column, item in zip(ordered, request.order, strict=True)
        ]
        return stmt.order_by(*terms, *self._tie_breaking(ordered, request.key_descending, dialect))

    def _tie_breaking(self, ordered: Sequence[Expr], descending: bool, dialect: Dialect) -> list[Expr]:
        """The terms of the unique key's columns in the order. A key column the user already orders by is not named
        again: SQL Server refuses a column named twice. It is told by the column itself, since a join names its columns
        `<table>_<column>`, not by their keys."""
        return [
            self._by(key, descending, dialect)
            for key in self._tie_breakers
            if all(key is not column for column in ordered)
        ]

    def _by(self, column: Expr, descending: bool, dialect: Dialect) -> Expr:
        """One term of the order (``_TERMS``). Where NULL goes is written only where it must be: not on a database that
        orders NULL lowest itself, and not for a column that holds none, since on PostgreSQL an index in the default
        order does not serve an order that says where NULL goes (``holds_no_null``)."""
        order, nulls = _TERMS[descending]
        if dialect.name in _NULL_IS_LOWEST or holds_no_null(self._source, column):
            return order(column)
        return nulls(order(column))

    # -- running ----------------------------------------------------------------------------------------------------

    async def _kept(self, waits: Waits, listed: Listed, held: Held) -> KeptList:
        """A column's option list: the one the options cache ``held`` (``_held``), else read and then kept."""
        key, kept = held
        return kept if kept is not None else self._keep(key, await read_list(waits, listed, self._max_options))

    async def _option_lists(
        self,
        waits: Waits,
        statements: _Statements,
        panes: Mapping[str, Column],
        drawn: Sequence[object],
    ) -> tuple[PaneLists | None, dict[str, KeptList]]:
        """The answer's SearchPanes lists (PRD-R8), and each column's list they read, by its name: each from the
        options cache or read, or, when the request asks for counts (its ``counts``), read with them in one statement,
        unless the cache holds it as over the cap. With a query vector the counts take a draw's keys
        (``_pane_keys``)."""
        kept: dict[str, KeptList] = {}
        counted: dict[str, KeptList] = {}
        for key, column in panes.items():
            listed = statements.plain[column.name]
            held = await self._held(waits, listed)
            counts = statements.counts.get(key)
            if counts is not None and not over_cap(held):
                keys = await self._pane_keys(waits, statements, key, drawn)
                keys = None if keys is None else self._bound_keys(waits, keys)
                found, counted[key] = await read_counted(waits, counts, keys, self._max_options)
                kept[column.name] = self._keep(held[0], found)
            else:
                kept[column.name] = await self._kept(waits, listed, held)
        return option_lists(panes, kept, counted), kept

    async def _pane_keys(
        self, waits: Waits, statements: _Statements, key: str, drawn: Sequence[object]
    ) -> Sequence[object] | None:
        """The draw's keys a pane's counts take with a query vector (PRD-R8): ``drawn``, the request's, and for the
        pane ``searchPanesLast`` names its own draw (``_Statements.last_nearest``), taken here by the request's rule;
        None without a query vector."""
        last = statements.last_nearest
        if last is not None and last[0] == key:
            return await _drawn_keys(waits, last[1])
        return None if statements.nearest is None else drawn

    async def _with_lists(
        self,
        response: DTResponse,
        waits: Waits,
        lists: Listing,
        plain: Mapping[str, Listed],
        kept: dict[str, KeptList],
    ) -> DTResponse:
        """``response`` with ColumnControl's and SearchBuilder's lists (PRD-R8): each column's list from ``kept``, the
        lists SearchPanes' read, else from the options cache or read by its ``plain`` statements."""
        for column in lists.columns(refused=response.errorCode is not None):
            if column.name not in kept:
                listed = plain[column.name]
                kept[column.name] = await self._kept(waits, listed, await self._held(waits, listed))
        return extension_lists(response, lists, kept)

    async def _held(self, waits: Waits, listed: Listed) -> Held:
        """The options cache's key of a column's list, its two plain statements as this database runs them
        (``statements_key``), and the list the cache holds under it; ``('', None)`` without a cache."""
        cache = self._options_cache
        if cache is None:
            return '', None
        column = listed[0]  # how the list's values are read shapes them (PRD-R8)
        shown = self._sql(column)
        texts = getattr(next(iter(listed[2].selected_columns)).type, 'shown', None)  # an enum's, which no repr() tells
        facts = repr((column.type, column.fold_case, column.many, self._max_options, shown.type, texts))
        if not is_shown_alike(shown):
            note_uncached(called(self._source), f'the type {type(shown.type).__name__} of the column {column.name}')
            return '', None
        key = await statements_key(waits, listed[1], listed[2], facts=facts)
        if key is None:
            return '', None
        key = lists_of(cache).since_now(key)
        return key, lists_of(cache).get(key)

    def _keep(self, key: str, kept: KeptList) -> KeptList:
        """``kept``, put in the options cache under ``key`` (``_held``) where there is one."""
        if self._options_cache is not None and key:  # no key: a source the table does not recognise
            lists_of(self._options_cache).put(key, kept)
        return kept

    async def _counts(self, waits: Waits, statements: _Statements) -> tuple[int, int, Sequence[object]]:
        """``recordsTotal`` and ``recordsFiltered``, and a query vector's draw (no key without one): the total from
        the store, else counted (and then stored); the filtered count is the total when nothing filters (PRD-C8), and
        with a query vector the number of rows the draw keeps (PRD-F49). All rows of an unfiltered request are counted
        afresh, as their count decides the answer."""
        key = await statements_key(waits, statements.total) if self._total_cache is not None else None

        async def count() -> int:
            return (await waits.execute(statements.total)).scalar_one()

        fresh = statements.unfiltered and statements.all_rows
        total = await stored_total(waits, self._total_cache, key, count, fresh=fresh)
        if statements.nearest is not None:
            drawn = await _drawn_keys(waits, statements.nearest)
            return total, len(drawn), drawn
        if statements.unfiltered:
            return total, total, ()
        return total, (await waits.execute(statements.filtered)).scalar_one(), ()

    def _response(
        self, params: DTParams, total: int, filtered: int, rows: Sequence[Mapping[str, object]]
    ) -> DTResponse:
        return DTResponse(
            draw=params.draw,
            recordsTotal=total,
            recordsFiltered=filtered,
            data=[self._row_hooks.apply(dict(row)) for row in rows],
        )


# -- a query vector's draw, read (PRD-F49, PRD-C21) ---


async def _drawn_keys(waits: Waits, nearest: Nearest) -> Sequence[object]:
    """The keys a query vector draws: its nearest rows (``_nearest_keys``), fused with the text half's matches when
    there is a query text (PRD-F50)."""
    exact, index = nearest.exact, nearest.index
    # a query text alone has no vector half (PRD-F50)
    drawn = () if exact is None or index is None else await _nearest_keys(waits, nearest, (exact, index))
    if nearest.text is None:
        return drawn
    return fused(drawn, (await waits.execute(nearest.text, {QUERY_TEXT: nearest.words})).scalars().all(), nearest.top_k)


async def _nearest_keys(
    waits: Waits, nearest: Nearest, draws: tuple[Select[object], Select[object]]
) -> Sequence[object]:
    """The keys of a query vector's nearest rows, nearest first (PRD-F49): the exact draw when at most
    ``exact_up_to`` rows with a vector match, else what a filtered draw finds (``_filtered_keys``), else the one an
    index serves (PRD-C21); without a count (SQLite), an exact engine's (``_exact_engine_keys``)."""
    exact, index = draws
    if nearest.counted is None:
        return await _exact_engine_keys(waits, nearest, exact)
    matching = (await waits.execute(nearest.counted)).scalar_one()
    if matching <= nearest.exact_up_to:
        return (await waits.execute(exact)).scalars().all()
    found = None if nearest.filtered is None else await _filtered_keys(waits, nearest.filtered, nearest.top_k)
    return await _index_keys(waits, nearest, index) if found is None else found


async def _exact_engine_keys(waits: Waits, nearest: Nearest, exact: Select[object]) -> Sequence[object]:
    """The keys of the nearest rows on an engine that answers exact: what its index finds, where the table asks for it
    and that is ``top_k`` rows (``_indexed_keys``), else the exact draw's at every size."""
    found = await _indexed_keys(waits, nearest)
    return found if len(found) >= nearest.top_k else await _measured_keys(waits, exact)


async def _measured_keys(waits: Waits, draw: Select[object]) -> Sequence[object]:
    """The keys of an engine's draw of keys and distances, without the rows whose distance is no number
    (``drawn_keys``)."""
    return drawn_keys(cast('Sequence[tuple[object, object]]', (await waits.execute(draw)).all()))


async def _indexed_keys(waits: Waits, nearest: Nearest) -> Sequence[object]:
    """The keys an exact engine's index draw finds above the table's ``max_exact_rows`` (``Indexed``, #691), of which
    ``top_k`` answer; none at or below it, without such a draw, or for a probe without an index or a unique key
    (``Indexed.serves``)."""
    indexed = nearest.indexed
    if indexed is None:
        return ()
    if (await waits.execute(indexed.counted)).scalar_one() <= nearest.exact_up_to:
        return ()
    if indexed.serves is not None and not await indexed.serves(waits):
        return ()
    return await _measured_keys(waits, indexed.draw)


async def _filtered_keys(waits: Waits, filtered: Filtered, top_k: int) -> Sequence[object] | None:
    """The keys a filtered draw finds above the bound (PRD-C21, #704): the probe's where ``top_k`` of its rows pass the
    filters (``_probed_keys``), else the exact draw's for at most ``ceiling`` rows; None for more, which the index
    answers."""
    found = await _probed_keys(waits, filtered)
    if len(found) >= top_k:
        return found
    matching = (await waits.execute(filtered.counted)).scalar_one()
    return (await waits.execute(filtered.exact)).scalars().all() if matching <= filtered.ceiling else None


async def _probed_keys(waits: Waits, filtered: Filtered) -> Sequence[object]:
    """The keys of the probe's rows that pass the filters, none without a probe or without the indexes it needs
    (``probe_serves``): it would then read and sort the whole table, which nothing bounds, or take one row for
    another."""
    if filtered.probe is None or filtered.indexed is None or not await probe_serves(waits, *filtered.indexed):
        return ()
    return (await waits.execute(filtered.probe)).scalars().all()


async def _index_keys(waits: Waits, nearest: Nearest, index: Select[object]) -> Sequence[object]:
    """The keys the draw an index serves finds, under child vectors each beside the number of child rows drawn
    (PRD-D26), which one row without a key gives where none of them has a usable vector (#731). A full answer under a
    filter logs the WARNING ``datatables_nearest_rows_approximate``; fewer than ``top_k`` rows are the short answer's
    (``_short``)."""
    found = cast('Sequence[Sequence[object]]', (await waits.execute(index)).all())
    keys, drawn = [row[0] for row in found], None
    if nearest.capped_at is not None:
        keys, drawn = _children_drawn(found)
    if len(keys) < nearest.top_k:
        await _short(waits, nearest, len(keys), drawn)
    elif nearest.filtered is not None:
        log_approximate(nearest, len(keys), drawn=drawn)
    return keys


def _children_drawn(found: Sequence[Sequence[object]]) -> tuple[list[object], int]:
    """The keys a draw of child rows ranks, and the number of child rows it took, which each of its rows gives last."""
    return [row[0] for row in found if row[0] is not None], cast('int', found[0][1])


async def _short(waits: Waits, nearest: Nearest, found: int, drawn: int | None) -> None:
    """An index's draw of fewer than ``top_k`` rows, kept (PRD-C21): a draw of ``capped_at`` child rows with the
    WARNING ``datatables_nearest_rows_short`` of ``cause`` ``capped`` (PRD-D26); else ``SchemaError`` where pgvector's
    settings leave its scan stopped at its candidate list (``check_scans``), and that WARNING of ``cause`` ``short``
    with the vector column, the bound in effect, ``top_k`` and the rows found."""
    if drawn is not None and drawn >= cast('int', nearest.capped_at):
        log_short(nearest, found, cause='capped', drawn=drawn)
        return
    await check_scans(waits, nearest, found)
    log_short(nearest, found, cause='short', drawn=drawn)


# -- SQL helpers ---


def _listed_as(expr: Expr, dialect: Dialect) -> Expr:
    """The column as its option list reads it: what a cell shows. One with a ``search_value`` hook has no list."""
    shown = as_shown(expr, dialect)
    return as_stored(expr) if shown is None else shown


def _beside_others(limit: Limit, argument: str, own: frozenset[FromClause], dialect: Dialect) -> Limit:
    """``limit`` in its parentheses (``grouped``), refused for an ``OR`` that ends a condition in it: what a
    construct of the app's writes, and which operators are one, is known with the database (``refuse_open_text``)."""
    element = plain_element(limit)
    if isinstance(element, ClauseElement):  # not False
        refuse_open_text(element, argument, own, dialect)
    return grouped(limit)


def _unflattened(dialect: Dialect) -> bool:
    """Whether a grouped statement on ``dialect`` needs a barrier against folding its subquery in (SQLite's
    ``LIMIT -1``, ``ExactEngine.unflattened``)."""
    exact = exact_engine(dialect)
    return exact is not None and exact.unflattened


def _shown_of(
    columns: Sequence[Column], vector_search: VectorSearch | None, child: ChildVectors | None
) -> Shown | None:
    """The row fields of a table's ``columns`` with ``vector_search`` and ``child`` (#602, ``shown_fields``)."""
    named = None if vector_search is None else vector_search.distance_column
    children = None if child is None else (child.source, child.parent_key, child.columns, child.unique_key)
    return shown_fields(columns, () if named is None else (named,), children)


def _check_child_vectors(child_vectors: object, vector_search: object, key: Expr) -> ChildVectors | None:
    """``child_vectors``, a ``ChildVectors`` beside a ``vector_search`` whose child has its ``parent_key``, of the kind
    of the table's ``key``, or None (PRD-D26); its ``field`` is checked in the child by ``checked_vector_search``.

    Raises:
        TypeError: it is neither, or it is declared without ``vector_search``.
        SchemaError: the child has no column of its ``parent_key``, or one of another kind than the key (a text
            against a whole number), which the database would refuse at the first request with an error that carries
            the request's values.
    """
    if child_vectors is None:
        return None
    if not isinstance(child_vectors, ChildVectors):
        raise TypeError(
            f'child_vectors must be a ChildVectors, not {type(child_vectors).__name__}: pass '
            'child_vectors=ChildVectors(child_table, parent_key).'
        )
    if vector_search is None:
        raise TypeError(
            'child_vectors names where the vectors of vector_search are, and vector_search is not set: pass '
            "vector_search=VectorSearch(field, dimensions) with field the child's vector column."
        )
    _check_parent_key(child_vectors, key)
    return child_vectors


def _check_text_limits(
    joined: frozenset[FromClause], child_text: ChildText | None, full_text: TextQuery | None
) -> None:
    """Refuse a full-text condition or score on a table that nothing joins to the source or the child's rows
    (``check_limit``)."""
    if full_text is not None:
        condition, score = full_text
        own = joined if child_text is None else joined | own_tables(child_text.source)
        _ = check_limit(own, condition, "full_text_search's query", score)


def _check_child_text(child_text: object, full_text_search: object, key: Expr) -> ChildText | None:
    """``child_text``, a ``ChildText`` beside a ``full_text_search`` whose child has its ``parent_key``, of the kind of
    the table's ``key``, or None (PRD-F50, #643).

    Raises:
        TypeError: it is neither, or it is declared without ``full_text_search``.
        SchemaError: the child has no column of its ``parent_key``, or one of another kind than the key.
    """
    if child_text is None:
        return None
    if not isinstance(child_text, ChildText):
        raise TypeError(
            f'child_text must be a ChildText, not {type(child_text).__name__}: pass '
            'child_text=ChildText(child_table, parent_key).'
        )
    if full_text_search is None:
        raise TypeError(
            'child_text names where the text of full_text_search is, and full_text_search is not set: pass '
            "full_text_search=FullTextSearch(query) with its pair over the child's columns."
        )
    _check_parent_key(child_text, key)
    return child_text


def _check_parent_key(child: _Child, key: Expr) -> None:
    """Raises ``SchemaError`` when the child has no column of its ``parent_key``, or one of another kind than the
    table's ``key`` (``_check_parent_key_kind``)."""
    if child.parent_key not in child.source.columns:
        raise SchemaError(
            f'{child.source} has no column {child.parent_key}, which {type(child).__name__} names as its '
            'parent_key: name the column as the child table names it.'
        )
    _check_parent_key_kind(child, key)


def _check_parent_key_kind(child: _Child, key: Expr) -> None:
    """Raises ``SchemaError`` when the child's ``parent_key`` holds another kind of key than the table's ``key`` (a text
    against a whole number), which the database would refuse at the first request with an error that carries the
    request's values (PRD-D26); a type of no kind of key is left to the database."""
    held = child.source.columns[child.parent_key].type
    kinds = {key_kind(impl_of(stored)) for stored in (held, key.type)}
    if None not in kinds and len(kinds) > 1:
        raise SchemaError(
            f"{child.source}.{child.parent_key} is declared {held}, and the table's key {key} is "
            f"declared {key.type}: the child's parent_key holds the key, so declare both of one kind."
        )
