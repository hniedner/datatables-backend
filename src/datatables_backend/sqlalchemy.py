"""DataTables from SQL through SQLAlchemy 2, async and sync.

users = SQLTable(users_table, [Column('id'), Column('email', field='email_address'), Column('joined')])
async with AsyncSession(engine) as session:
    response = await users.fetch(params, session)
"""

from __future__ import annotations

from collections.abc import Collection
from collections.abc import Mapping
from collections.abc import Sequence
from collections.abc import Sized
from dataclasses import dataclass
from dataclasses import replace
import logging
from typing import TYPE_CHECKING
from typing import SupportsFloat
from typing import cast
from typing import final

from sqlalchemy import ARRAY
from sqlalchemy import Boolean
from sqlalchemy import Date
from sqlalchemy import DateTime
from sqlalchemy import Float
from sqlalchemy import Integer
from sqlalchemy import Numeric
from sqlalchemy import SQLColumnExpression
from sqlalchemy import String
from sqlalchemy import Table
from sqlalchemy import and_
from sqlalchemy import any_
from sqlalchemy import bindparam
from sqlalchemy import cast as sql_cast
from sqlalchemy import func
from sqlalchemy import literal
from sqlalchemy import not_
from sqlalchemy import or_
from sqlalchemy import select
from sqlalchemy.engine import Connection
from sqlalchemy.engine import Dialect
from sqlalchemy.orm import Session
from sqlalchemy.sql import FromClause
from sqlalchemy.sql import Select
from sqlalchemy.sql.elements import TextClause  # noqa: TC002  # run time, as Column

from ._lists import MAX_OPTIONS
from ._lists import Counted
from ._lists import Listing
from ._lists import check_max_options
from ._lists import check_options
from ._lists import check_searchbuilder_options
from ._lists import counts_asked
from ._lists import extension_lists
from ._lists import kept_list
from ._lists import last_pane_apart
from ._lists import listing
from ._lists import option_lists
from ._meaning import check_query_text
from ._meaning import draw_window
from ._meaning import fused
from ._meaning import lost_rows
from ._meaning import query_vector
from ._meaning import ranked_key_column
from ._meaning import ranked_keys
from ._meaning import ranked_rows
from ._meaning import read_query_text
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
from ._sqlalchemy.lists import Counts
from ._sqlalchemy.lists import Held
from ._sqlalchemy.lists import Listed
from ._sqlalchemy.lists import over_cap
from ._sqlalchemy.lists import whole_count
from ._sqlalchemy.pgvector import PGVector
from ._sqlalchemy.pgvector import fresh_condition
from ._sqlalchemy.pgvector import pgvector_names
from ._sqlalchemy.pgvector import scan_settings
from ._sqlalchemy.pgvector import scans_fix
from ._sqlalchemy.pgvector import scans_off
from ._sqlalchemy.ranked import RankedKey
from ._sqlalchemy.ranked import key_kind
from ._sqlalchemy.ranked import ranked_key
from ._sqlalchemy.running import AsyncSQL
from ._sqlalchemy.running import SyncSQL
from ._sqlalchemy.running import Waits
from ._sqlalchemy.running import bind_of
from ._sqlalchemy.running import dialect_of
from ._sqlalchemy.running import note_untested
from ._sqlalchemy.running import pool_of
from ._sqlalchemy.running import schema_map
from ._sqlalchemy.stored import Expr
from ._sqlalchemy.stored import RowsSelect
from ._sqlalchemy.stored import as_stored
from ._sqlalchemy.stored import as_variant
from ._sqlalchemy.stored import impl_of
from ._sqlalchemy.stored import sql_type_name
from ._sqlalchemy.stored import stored_type
from ._sqlalchemy.vector import LOST_ROWS
from ._sqlalchemy.vector import NEAREST_KEYS
from ._sqlalchemy.vector import QUERY_TEXT
from ._sqlalchemy.vector import QUERY_VECTOR
from ._sqlalchemy.vector import Nearest
from ._sqlalchemy.vector import Query
from ._sqlalchemy.vector import TextQuery
from ._sqlalchemy.vector import child_draws
from ._sqlalchemy.vector import log_short
from ._sqlalchemy.vector import own_draws
from ._sqlalchemy.vector import without_collation
from ._sqlalchemy.vector_check import PGVECTOR_EXTENSION
from ._sqlalchemy.vector_check import VECTOR_COLUMN
from ._sqlalchemy.vector_check import VECTOR_INDEXES
from ._sqlalchemy.vector_check import VECTOR_ON_PATH
from ._sqlalchemy.vector_check import column_findings
from ._sqlalchemy.vector_check import index_findings
from ._sqlalchemy.vector_check import relation_name
from .cache import AsyncTotalStore
from .cache import KeptList
from .cache import OptionsCache
from .cache import TotalStore
from .cache import cache_identity
from .cache import cache_key
from .cache import check_cache_namespace
from .cache import check_options_cache
from .cache import check_total_cache
from .cache import drive
from .cache import exact_json
from .cache import lists_of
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
    from sqlalchemy.engine import Row
    from sqlalchemy.ext.asyncio import AsyncConnection
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.sql.elements import ColumnElement
    from sqlalchemy.sql.expression import ColumnClause

    from .columns import ColumnType

__all__ = ['AsyncSource', 'ChildVectors', 'SQLTable', 'SyncSource']

log = logging.getLogger('datatables_backend')

#: What ``fetch`` takes, for an app that types a wrapper or a test fake around it
type AsyncSource = AsyncSession | AsyncConnection
#: What ``fetch_sync`` takes
type SyncSource = Session | Connection

#: The databases that order NULL as the lowest value themselves. MySQL and SQL Server take no NULLS FIRST or NULLS
#: LAST; every other database is told where NULL goes
_NULL_IS_LOWEST = frozenset({'mysql', 'mariadb', 'mssql', 'sqlite'})


#: How the list meets the key column, the list, and the start and the length of the page cut from its rows
type _Ranking = tuple[RankedKey, tuple[object, ...], int, int]
#: The label of the key a page in the ranked list's order reads last (PRD-C6). The row is built by position, so a
#: declared column of the same name changes nothing
_RANKED_KEY = 'dtb_ranked_key'


#: What a request carries beside its parameters: the app's ranked list, its query vector and its query text
type _Beside = tuple[tuple[object, ...] | None, Query | None, str | None]


@final
@dataclass(frozen=True)
class ChildVectors:
    """A table's vectors in a child table that holds any number of them per row (PRD-D26), passed as
    ``child_vectors=`` beside ``vector_search``, whose ``field`` then names the child's vector column: a row's distance
    is that of its nearest vector.

    Attributes:
        source: The child table, a ``FromClause``.
        parent_key: The child's name for its column that holds the row's unique key.

    Raises:
        TypeError: ``source`` is no ``FromClause``, or ``parent_key`` no ``str``.
        ValueError: ``parent_key`` is empty.
    """

    source: FromClause
    parent_key: str

    def __post_init__(self) -> None:
        if not isinstance(self.source, FromClause):  # pyright: ignore[reportUnnecessaryIsInstance]  # an app's mistake
            raise TypeError(
                f'ChildVectors source must be a table, a join or a subquery, not {type(self.source).__name__}: pass '
                'the child table, a mapped class as Model.__table__.'
            )
        if not isinstance(self.parent_key, str):  # pyright: ignore[reportUnnecessaryIsInstance]  # an app's mistake
            raise TypeError(
                f'ChildVectors parent_key must be a str, not {type(self.parent_key).__name__}: name the child '
                "table's column that holds the row's key."
            )
        if not self.parent_key:
            raise ValueError(
                "ChildVectors parent_key is empty: name the child table's column that holds the row's key."
            )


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
    #: is within a draw's keys, bound as ``NEAREST_KEYS``. Read only when the request asks for counts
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


class SQLTable:
    """A DataTables view of a SQL table, join or subquery. Build it once; ``fetch`` answers each request.

    Args:
        source: The rows: a ``Table``, a mapped class's ``__table__``, a join or a subquery.
        columns: The columns the client may see, search and sort on; nothing else is selected.
        unique_key: The name of a declared column, or of several, whose values are unique for every row: the
            tie-breaker of every order, in place of the primary key. Without it, a source must have a primary key,
            and a subquery must select every primary-key column of each table it reads (in a join too, and in a
            ``WHERE`` or a scalar subquery), and its rows must not come from a ``UNION``; otherwise the table raises
            ``SchemaError``.
        base_filter: The rows the table shows at all; it applies to ``recordsTotal`` too. For a filter that differs
            per request, such as a user's rows, pass ``scope`` to ``fetch`` instead. A SQL expression, else
            ``TypeError``: wrap SQL text in ``sqlalchemy.text()``.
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
            compared with, on PostgreSQL with pgvector 0.8.0 or later (PRD-D25). Raises ``TypeError`` unless a
            ``VectorSearch`` or None, and ``SchemaError`` when the source has no column of its ``field``.
        full_text_search: The table's full-text ranking, a ``FullTextSearch``, whose ranking of a ``query_text`` passed
            to ``fetch`` is fused with the nearest rows (PRD-F50). Its ``query`` is called here, once, with a bind
            parameter in place of the text, and returns a pair of SQL expressions over the source's columns: the
            match condition and the score, a higher score ranking better. Raises ``TypeError`` unless a
            ``FullTextSearch`` or None, beside no ``vector_search``, or when its ``query`` raises or returns no such
            pair.
        child_vectors: Where the vectors are when they are in a child table, any number per row, a ``ChildVectors``
            (PRD-D26): ``vector_search``'s ``field`` then names the child's vector column, and a row's distance is
            that of its nearest one. Raises ``TypeError`` unless a ``ChildVectors`` or None, or beside no
            ``vector_search``, and ``SchemaError`` when the child has no column of ``field`` or of its ``parent_key``.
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
    ) -> None:
        self._options_cache: OptionsCache | None = check_options_cache(options_cache)
        self._searchbuilder_options: bool = check_searchbuilder_options(searchbuilder_options)
        self._bound: int | None = check_max_filtered_count(max_filtered_count)
        self._source = check_source(source)
        self._columns = tuple(columns)
        check_columns(self._columns)
        self._base_filter = check_base_filter(base_filter)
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
        vectors = source if self._child is None else self._child.source
        self._vector_search: VectorSearch | None = checked_vector_search(vector_search, vectors)
        self._full_text: TextQuery | None = full_text_query(full_text_search, self._vector_search)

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

        ``cache_namespace`` is the app's name for the database the source reaches (and the tenant, where one source
        serves several): entries of the table's caches are shared between processes only under the same name. Without
        it they are kept for this engine's pool alone (PRD-C15).

        ``scope`` limits the rows for this request only, together with the table's ``base_filter``, to ``recordsTotal``,
        ``recordsFiltered`` and the page alike (PRD-F31). It is a condition on the source's columns, such as
        ``users.c.owner_id == user.id``, built by the server from the authenticated user and never from the request:
        a scope taken from the request would let a client choose another user's rows. Column hooks do not apply to it.
        Requests with equal scopes may share a cached total; those with different ones never do (PRD-C15).

        ``ranked`` is a list of row keys, best first, such as a semantic search answers: the rows are those whose unique
        key it holds, together with every other filter, and with no applied order they come in the list's order
        (PRD-F48, PRD-O9). It is a filter, so ``recordsTotal`` and both caches' keys do not change. The table's unique
        key is one column that stores whole numbers, text or UUIDs, in a type of SQLAlchemy or of the dialect, or in
        a ``TypeDecorator`` over one. Each key passes the column's custom type's conversion, where it has one, and is
        then an ``int`` within signed 64 bits (or a whole ``Decimal``), a ``str``, or a ``uuid.UUID`` or its text, as
        the column stores; at most 256 different keys, each taking one condition of the request's budget.

        ``query_vector`` is a vector, such as a model makes of the user's words, on a table built with
        ``vector_search`` on PostgreSQL with pgvector: the rows are at most ``top_k`` of those every other filter
        leaves, the nearest to it by the declared distance, and with no applied order they come nearest first, a tie
        broken by the key (PRD-F49, PRD-O10). It is a filter, so ``recordsTotal`` and the caches' keys do not change,
        and ``recordsFiltered`` is the number of rows kept. When at most ``max_exact_rows`` rows with a vector match,
        the rows are exact; above it they are the database's answer under the index (PRD-C21). A row whose vector is
        NULL, or a zero vector under cosine, is never kept. The vector is a sized, ordered iterable of
        ``dimensions`` real numbers (a NumPy array passes), and the table's unique key is one column of the kinds
        ``ranked`` takes.

        ``query_text`` is the user's text, beside its ``query_vector``, on a table built with ``full_text_search``: the
        rows are at most ``top_k``, the best when the text's full-text ranking and the nearest rows are fused by
        reciprocal rank, each half under every filter (PRD-F50); with no applied order they come in fused order, a tie
        by the place among the nearest rows, then among the text matches (PRD-O11). It is read as the search text is:
        a control character is answered ``invalid_character`` and more than 255 characters ``value_too_long``; a text
        empty once trimmed is none.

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
                without ``full_text_search``, without ``query_vector``, beside ``ranked``, or is no ``str``.
            ValueError: ``cache_namespace`` is empty, ``ranked`` holds a whole number outside the range the key
                column declares, a ``Decimal`` that is no whole number, text that is no UUID for a UUID key column,
                text that does not encode as UTF-8 or holds a NUL character, or more than 256 different keys; or
                ``query_vector`` holds another number of elements than ``dimensions``, an element that is NaN,
                infinite or larger in magnitude than 3.4028235e38, or is the zero vector under cosine; or either is
                given and the table's unique key has several columns.
            SchemaError: ``query_vector`` is given on a database other than PostgreSQL, after every mistake above.
        """
        waits = AsyncSQL(source, self._source, check_cache_namespace(cache_namespace))
        text = self._query_text(query_text, query_vector, ranked)
        vector = self._query_vector(query_vector, ranked, source)
        keys = self._ranked(ranked, source)
        return await self._fetch(params, waits, scope, (keys, vector, text))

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
        text = self._query_text(query_text, query_vector, ranked)
        vector = self._query_vector(query_vector, ranked, source)
        keys = self._ranked(ranked, source)
        return drive(self._fetch(params, waits, scope, (keys, vector, text)))

    async def check_vector_search(self, source: AsyncSource) -> bool:
        """Check, reading only the catalogue and the settings on an ``AsyncSession`` or ``AsyncConnection``, that the
        database can answer the table's ``vector_search`` (PRD-D25): optional, at start-up, and nothing else depends on
        it. A WARNING is logged for each finding that costs speed or leaves something unchecked, before any raise.

        Returns:
            False when it logged a WARNING, True when it found nothing.

        Raises:
            TypeError: the table has no ``vector_search``.
            SchemaError: one, listing every finding by which a request would raise: another database than PostgreSQL,
                no pgvector or one before 0.8.0, the extension in another schema than ``extension_schema`` (or where
                the search_path does not find it), a vector column that does not exist or is no ``vector`` of
                ``dimensions``, or neither iterative scan on.
        """
        return await self._check_vector(AsyncSQL(source, self._source))

    def check_vector_search_sync(self, source: SyncSource) -> bool:
        """``check_vector_search`` for a ``Session`` or ``Connection``.

        Returns:
            As ``check_vector_search`` returns.

        Raises:
            TypeError: as ``check_vector_search`` raises it.
            SchemaError: as ``check_vector_search`` raises it.
        """
        return drive(self._check_vector(SyncSQL(source, self._source)))

    async def _check_vector(self, waits: Waits) -> bool:
        """``check_vector_search`` and its sync form, written once (PRD-D25): every finding is gathered, the WARNINGs
        logged, then the errors raised as one."""
        declaration = self._vector_search
        if declaration is None:
            raise TypeError(
                'check_vector_search checks a table built with vector_search: pass vector_search=VectorSearch(field, '
                'dimensions) to SQLTable, or do not call it.'
            )
        dialect = dialect_of(waits.source, self._source)
        if dialect.name != 'postgresql':
            raise SchemaError(
                f'vector_search needs PostgreSQL with pgvector, and this table reads a {dialect.name} database: '
                'search by meaning runs on PostgreSQL only.'
            )
        errors, warnings = await self._vector_findings(waits, dialect)
        for warning in warnings:
            log.warning('datatables_vector_search_check: %s', warning, extra={'vector_field': declaration.field})
        if errors:
            raise SchemaError(
                f'vector_search on the column {declaration.field} cannot be answered: ' + ' '.join(errors)
            )
        return not warnings

    async def _vector_findings(self, waits: Waits, dialect: Dialect) -> tuple[list[str], list[str]]:
        """The errors and the WARNINGs of ``check_vector_search``: the extension, then, with it installed, the settings,
        read beside a cast to its type in its own schema, and the column."""
        errors: list[str] = []
        warnings: list[str] = []
        installed = (await waits.execute(PGVECTOR_EXTENSION, beside=True)).one_or_none()
        if installed is None:
            return ['pgvector is not installed in this database: run CREATE EXTENSION vector; (0.8.0 or later).'], []
        version, schema = cast('tuple[str, str]', tuple(installed))
        older = await self._check_extension(waits, (version, schema), errors)
        installed_type = f'{dialect.identifier_preparer.quote_schema(schema)}.vector'
        hnsw, ivfflat, role, database, _ = (await waits.execute(scan_settings(installed_type), beside=True)).one()
        if not older and all(setting in (None, 'off') for setting in (hnsw, ivfflat)):
            vector_type = pgvector_names(cast('VectorSearch', self._vector_search), dialect)[0]
            errors.append(scans_fix((hnsw, ivfflat), (role, database), vector_type))
        await self._check_column(waits, (hnsw, ivfflat), dialect, (errors, warnings))
        return errors, warnings

    async def _check_extension(self, waits: Waits, installed: tuple[str, str], errors: list[str]) -> bool:
        """The extension's findings (PRD-D25): its version, and its schema against ``extension_schema``, or, with none
        declared, whether the search_path finds its type. True for a version before 0.8.0, which has neither iterative
        scan, so that only the upgrade is asked for."""
        version, schema = installed
        declared = cast('VectorSearch', self._vector_search).extension_schema
        older = tuple(int(part) for part in version.split('.')[:2]) < (0, 8)
        if older:
            errors.append(
                f'pgvector {version} is installed, and vector_search needs 0.8.0 or later, whose iterative scans keep '
                'an answer above max_exact_rows whole: install a newer pgvector, run ALTER EXTENSION vector UPDATE; '
                'and enable hnsw.iterative_scan.'
            )
        if declared is not None and declared != schema:
            errors.append(
                f'pgvector is installed in the schema {schema}, and extension_schema declares {declared}: declare '
                f'extension_schema={schema!r}.'
            )
        if (
            declared is None
            and cast('str | None', (await waits.execute(VECTOR_ON_PATH, beside=True)).scalar_one()) is None
        ):
            errors.append(
                f'pgvector is installed in the schema {schema}, which the search_path does not reach: declare '
                f'extension_schema={schema!r}, or add the schema to the search_path.'
            )
        return older

    async def _check_column(
        self,
        waits: Waits,
        settings: tuple[str | None, str | None],
        dialect: Dialect,
        findings: tuple[list[str], list[str]],
    ) -> None:
        """The vector column's findings (PRD-D25): that it exists and is of a type ``vector_type`` takes, of
        ``dimensions``, and the
        indexes on it, read from the catalogue where the table's source is a table; any other source is one WARNING."""
        errors, warnings = findings
        declaration = cast('VectorSearch', self._vector_search)
        source = self._source if self._child is None else self._child.source
        if not isinstance(source, Table):
            named = "the table's source" if self._child is None else 'the child table of child_vectors'
            warnings.append(
                f"{named} is no Table but a join, a select or an alias, so the vector column's type and its index "
                'are not checked.'
            )
            return
        name = relation_name((source.schema, source.name), await waits.running(cast('FromClause', source)), dialect)
        column = cast('ColumnClause[object]', source.c[declaration.field]).name
        found = (await waits.execute(VECTOR_COLUMN.params(relation=name, column=column), beside=True)).one_or_none()
        error, warning = column_findings(name, column, found, declaration)
        if error is not None:
            errors.append(error)
            return
        if warning is not None:
            warnings.append(warning)
            return
        if cast('Row[str, str, int, str]', found)[3] not in ('r', 'p'):
            warnings.append(f'{name} is no table but a view or another relation, so the index is not checked.')
            return
        indexes = (await waits.execute(VECTOR_INDEXES.params(relation=name, column=column), beside=True)).all()
        warnings.extend(index_findings(column, declaration, indexes, settings))

    def _query_vector(self, vector: object, ranked: object, source: AsyncSource | SyncSource) -> Query | None:
        """The app's query vector as floats, with the table's declaration (PRD-F49): the app's mistakes first, the
        vector's and then the key column's, so that its own tests on SQLite find them, and then the database
        (PRD-D25)."""
        if vector is None:
            return None
        checked = query_vector(vector, self._vector_search, ranked=ranked is not None)
        dialect = dialect_of(source, self._source)
        _ = ranked_key(ranked_key_column(self._tie_breakers, 'query_vector'), dialect, 'query_vector')
        if dialect.name != 'postgresql':
            raise SchemaError(
                f'query_vector needs PostgreSQL with pgvector, and this table reads a {dialect.name} database: a '
                'search by meaning runs where the vectors are stored. Elsewhere, find the nearest rows in the store '
                'that holds the vectors and pass their keys as ranked.'
            )
        return checked

    def _query_text(self, text: object, vector: object, ranked: object) -> str | None:
        """The app's query text, fused with its query vector (PRD-F50): the app's mistakes raise here, before the
        vector's dialect is checked, so that an app's tests on SQLite find them; the user's are answered
        (``_statements``)."""
        declared = self._full_text is not None
        return read_query_text(text, declared=declared, vector=vector is not None, ranked=ranked is not None)

    def _ranked(self, ranked: object, source: AsyncSource | SyncSource) -> tuple[object, ...] | None:
        """The app's ranked list, each key once in the form the rows are ranked by on the source's database
        (PRD-F48, ``RankedKey``)."""
        if ranked is None:
            return None
        column = ranked_key_column(self._tie_breakers)
        return ranked_keys(ranked, ranked_key(column, dialect_of(source, self._source)).key)

    async def _fetch(self, params: DTParams, waits: Waits, scope: Limit | None, beside: _Beside) -> DTResponse:
        """``fetch`` and ``fetch_sync``, written once: each statement runs through ``waits``. Beside the request come
        the app's ranked list, its query vector and its query text."""
        dialect = dialect_of(waits.source, self._source)
        note_untested(dialect)
        lists = listing(params, self._columns, builder=self._searchbuilder_options)
        try:
            statements = self._statements(params, dialect, scope, lists, beside)
        except InvalidFilterError as found:
            plain = self._plain(lists.columns(refused=True), scope, dialect)
            return await self._with_lists(refused(params, found), waits, lists, plain, {})
        total, counted, drawn = await self._counts(waits, statements)
        filtered, bounded = bounded_count(counted, self._bound, filters=not statements.unfiltered)
        if (refusal := too_many_rows(params, total, filtered, params.max_length, bounded)) is not None:
            return await self._with_lists(refusal, waits, lists, statements.plain, {})
        # A `start` at or past a count taken here is the empty page (PRD-C3): its statement would sort every matching
        # row to skip them all. A stored total may be from before rows were added, so its page still runs.
        counted_here = not statements.unfiltered or self._total_cache is None or statements.all_rows
        past_the_end = counted_here and not bounded and params.start >= filtered
        page = statements.page
        rows: Sequence[Mapping[str, object]] = (
            () if page is None or past_the_end else await self._page(waits, page, statements, drawn)
        )
        response = self._response(params, total, filtered, rows)
        response.recordsFilteredBounded = bounded
        response.searchPanes, kept = await self._option_lists(params, waits, statements, lists.panes, drawn)
        return await self._with_lists(response, waits, lists, statements.plain, kept)

    async def _page(
        self, waits: Waits, page: RowsSelect, statements: _Statements, drawn: Sequence[object]
    ) -> Sequence[Mapping[str, object]]:
        """The rows of the page, read by ``page``. In the ranked list's order (PRD-O9) the statement reads every match,
        at most one for each key the database finds equal, with the key last; they are ranked here and the window cut
        from them, and the key goes no further (PRD-C6). With a query vector it takes the draw's keys
        (``_nearest_page``)."""
        ranking, nearest = statements.ranking, statements.nearest
        if nearest is not None:
            return await self._nearest_page(waits, page, nearest, drawn)
        result = await waits.execute(page)
        if ranking is None:
            # A row's keys are the labels of the declared columns, each a `str`; SQLAlchemy types them wider
            return cast('Sequence[Mapping[str, object]]', result.mappings().all())
        key, ranked, start, length = ranking
        names = [column.name for column in self._columns]
        rows = ranked_rows(result.all(), ranked, lambda row: key.read(row[-1]))
        return [dict(zip(names, row[:-1], strict=True)) for row in rows[start : start + length]]

    async def _nearest_page(
        self, waits: Waits, page: RowsSelect, nearest: Nearest, drawn: Sequence[object]
    ) -> Sequence[Mapping[str, object]]:
        """The page of a query vector's rows (PRD-F49): in the draw's order the statement takes the window's keys, with
        the key read last, and the rows come in the draw's order; under an applied order it takes every key of the
        draw and cuts its own window. The keys are read and bound in the type the key column stores, so each comes
        back as it was drawn; a page that finds fewer rows than the window's keys logs ``lost_rows``."""
        window = draw_window(drawn, nearest.window, by_rank=True)
        result = await waits.execute(
            page.params({NEAREST_KEYS: list(draw_window(drawn, nearest.window, by_rank=nearest.by_rank))})
        )
        if not nearest.by_rank:
            rows = cast('Sequence[Mapping[str, object]]', result.mappings().all())
        else:
            names = [column.name for column in self._columns]
            read = ranked_rows(result.all(), window, lambda row: row[-1])
            rows = [dict(zip(names, row[:-1], strict=True)) for row in read]
        if len(rows) < len(window):
            lost_rows(len(window) - len(rows), self._tie_breakers[0].key, LOST_ROWS)
        return rows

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
        the request come the app's ranked list and its query vector, either or neither.

        Raises:
            InvalidFilterError: the one of the user's mistakes that decides the answer, from the plan or from the
                conditions built here. It is raised in one place, once every condition is built.
        """
        ranked, vector, text = beside
        mistakes = Mistakes()
        request = plan(params, self._columns, self._describe, mistakes, ranked)
        total = select(func.count()).select_from(self._source)
        limits = self._limits(scope)
        total = total.where(*limits)

        limited = select(*(self._sql(column).label(column.name) for column in self._columns)).select_from(self._source)
        limited = limited.where(*limits)
        # The ranked list is a filter as any other, under every count (PRD-F48), bound in the stored type
        key = None if request.ranked is None else ranked_key(self._tie_breakers[0], dialect)
        listed = [] if key is None else [key.column.in_([key.bound(each) for each in request.ranked or ()])]
        built = self._conditions(request, dialect, mistakes)
        conditions = [*(condition for _, condition in built), *listed]
        filtered_rows = limited.where(*conditions)
        with mistakes.part():
            check_query_text(text)
        mistakes.raise_first()
        # A bounded count reads at most one match past the bound (PRD-C20)
        counted = filtered_rows if self._bound is None or not conditions else filtered_rows.limit(self._bound + 1)
        filtered = select(func.count()).select_from(counted.subquery())
        # All rows are asked for at most the maximum: the filtered count, run first, refuses any more (PRD-P13)
        all_rows = params.length == ALL_ROWS
        length = params.max_length if all_rows else params.length
        filters = bool(conditions) or vector is not None
        length = bounded_length(length, params.start, self._bound, filters=filters)
        window = (params.start, length)
        if vector is None:
            nearest = None
            page, ranking = self._paged(filtered_rows, request, dialect, window, key)
        else:
            nearest, page = self._nearest(vector, filtered_rows, request, dialect, window)
            nearest = self._with_text(nearest, filtered_rows, dialect, text)
            ranking = None
        apart = last_pane_apart(request, built)
        last_key = None if apart is None else apart[0]
        without_last = conditions if apart is None else [*apart[2], *listed]
        # With a query vector the counts are taken within a draw's keys (PRD-R8): the request's, and in the list of
        # the pane `searchPanesLast` names, the pane's own draw without its selection
        within = [] if vector is None else [self._in_draw(dialect)]
        last_nearest = None
        if vector is not None and last_key is not None and last_key in lists.panes:
            last_rows = limited.where(*without_last)
            last_draw = self._nearest(vector, last_rows, request, dialect, (0, 0))[0]
            last_nearest = last_key, self._with_text(last_draw, last_rows, dialect, text)
        counts = {
            key: (
                column,
                *self._counted_list(
                    column, limits, [*(without_last if key == last_key else conditions), *within], dialect
                ),
            )
            for key, column in lists.panes.items()
        }
        plain = self._plain(lists.columns(refused=False), scope, dialect)
        return _Statements(
            total,
            filtered,
            page,
            unfiltered=not filters,
            all_rows=all_rows,
            counts=counts,
            plain=plain,
            ranking=ranking,
            nearest=nearest,
            last_nearest=last_nearest,
        )

    def _nearest(
        self, vector: Query, rows: RowsSelect, request: Plan, dialect: Dialect, window: tuple[int, int]
    ) -> tuple[Nearest, RowsSelect | None]:
        """A query vector's draw (``Nearest``) over ``rows``, the rows under the base filter, the scope and the
        conditions it is drawn under (the request's, or the pane ``searchPanesLast`` names without its selection:
        PRD-R8), and the page's statement over them, None for a page of no row (PRD-F49, PRD-C21, PRD-O10, decision
        029).

        Both draws compute the distance to the vector, bound as text and cast to pgvector's type (under
        ``vector_type='halfvec'`` the column too, both to ``halfvec(dimensions)``: decision 029), and keep the rows
        whose distance is a number: neither NULL nor NaN (a zero vector under cosine), which sorts above every number.
        The exact draw computes it for every row the filters leave in a ``MATERIALIZED`` CTE, which no index can
        order, and sorts them; the other orders by the distance alone, the index's own operator ascending, takes
        ``top_k`` and ranks them, since an index returns rows slightly out of distance order (``own_draws``). Under
        child vectors both draw the rows' child rows, joined on the key, and group them to rows, the other taking
        ``max_exact_rows`` child rows (``child_draws``, PRD-D26). The page finds the draw's keys through
        ``_in_draw``. Rows without a vector are left out of both, so the exact draw computes no distance for them."""
        declaration, floats = vector
        key = ranked_key(self._tie_breakers[0], dialect, 'query_vector')
        vectors = (self._source if self._child is None else self._child.source).columns[declaration.field]
        text = '[' + ','.join(map(repr, floats)) + ']'
        vector_type, operator = pgvector_names(declaration, dialect)
        column: Expr = vectors
        compared = PGVector(vector_type)
        if declaration.vector_type == 'halfvec':
            compared = PGVector(f'{vector_type}({declaration.dimensions})')
            column = sql_cast(vectors, compared)
        distance = column.op(operator, return_type=Float())(
            sql_cast(bindparam(QUERY_VECTOR, text, type_=String()), compared)
        )
        # under child vectors each row comes once for each of its child rows, its key read from the row's side
        pairs = rows if self._child is None else rows.join(self._child.source, self._joined(self._child))
        drawn = pairs.with_only_columns(key.column.label('k'), distance.label('d')).where(
            vectors.is_not(None), fresh_condition()
        )
        with_vector = pairs.with_only_columns(literal(1)).where(vectors.is_not(None))
        exact, index = (own_draws if self._child is None else child_draws)(drawn, distance, declaration)
        nearest = Nearest(
            select(func.count()).select_from(with_vector.limit(declaration.exact_up_to + 1).subquery()),
            declaration.exact_up_to,
            exact,
            index,
            window,
            not request.order,
            declaration.top_k,
            declaration.field,
            vector_type,
            capped_at=None if self._child is None else declaration.exact_up_to,
        )
        start, length = window
        if not length:
            return nearest, None
        keyed = rows.where(self._in_draw(dialect))
        if request.order:
            return nearest, self._ordered(keyed, request, dialect).offset(start).limit(length)
        return nearest, keyed.add_columns(key.column.label(_RANKED_KEY))

    def _joined(self, child: ChildVectors) -> ColumnElement[bool]:
        """The join of the rows to their child rows (PRD-D26): the child's ``parent_key`` is the table's key."""
        return child.source.columns[child.parent_key] == self._tie_breakers[0]

    def _with_text(self, nearest: Nearest, rows: RowsSelect, dialect: Dialect, text: str | None) -> Nearest:
        """``nearest`` with the text half of a query text over ``rows`` (PRD-F50): the keys of the rows its full-text
        query matches, best score first, a tie by the key, at most ``top_k``, the text bound as ``QUERY_TEXT``; as it
        is without one. A NULL score sorts last."""
        if text is None or self._full_text is None:
            return nearest
        match, score = self._full_text
        key = ranked_key(self._tie_breakers[0], dialect, 'query_text').column
        matched = rows.with_only_columns(key.label('k')).where(match).order_by(score.desc().nulls_last(), key)
        return replace(nearest, text=matched.limit(nearest.top_k).params({QUERY_TEXT: text}))

    def _in_draw(self, dialect: Dialect) -> ColumnElement[bool]:
        """The rows whose key is among a draw's keys, bound as ``NEAREST_KEYS`` when the statement runs: one array in
        the type the key column stores (a ``text[]`` against a ``CHAR(n)`` column compares as text and loses a padded
        key)."""
        key = ranked_key(self._tie_breakers[0], dialect, 'query_vector')
        array = ARRAY(without_collation(key.stored))
        return key.column == any_(sql_cast(bindparam(NEAREST_KEYS, type_=array), array))

    def _paged(
        self, rows: RowsSelect, request: Plan, dialect: Dialect, window: tuple[int, int], key: RankedKey | None
    ) -> tuple[RowsSelect | None, _Ranking | None]:
        """The page's statement, None for a page of no row. In the ranked list's order (PRD-O9) it reads every match
        in the tie-breaker's order, with the key last, and the page is cut once they are ranked: the list's at most
        256 keys bound the rows read, as each key matches at most one row of a unique key. The key is read as the
        driver reads it (``RankedKey``)."""
        start, length = window
        if not length:
            return None, None
        if key is None or request.ranked is None or not request.by_rank:
            return self._ordered(rows, request, dialect).offset(start).limit(length), None
        keyed = rows.add_columns(key.raw.label(_RANKED_KEY))
        return self._ordered(keyed, request, dialect), (key, request.ranked, start, length)

    def _limits(self, scope: Limit | None) -> list[Limit]:
        """The base filter and the scope, those that are set."""
        return [limit for limit in (self._base_filter, scope) if limit is not None]

    def _plain(self, columns: Sequence[Column], scope: Limit | None, dialect: Dialect) -> dict[str, Listed]:
        """The statements of each column's own list under the base filter and the scope, by the column's name."""
        limits = self._limits(scope)
        return {column.name: (column, *self._list(column, limits, dialect)) for column in columns}

    def _list(
        self, column: Column, limits: Sequence[Limit], dialect: Dialect
    ) -> tuple[Select[int], Select[object, int]]:
        """The two statements of a column's option list under ``limits``, the base filter and the scope: the count of
        the rows PRD-F26 calls empty, which is what the empty option selects (PRD-F47), and the other rows grouped by
        value, one more group than ``max_options`` at most. Counting the empty rows by the same condition the
        selection uses keeps the two equal also where a PAD SPACE collation finds ``' '`` equal to ``''``."""
        expr = as_variant(self._sql(column), dialect)
        empty = empty_condition(expr, self._type_of(column), dialect)
        value = as_stored(expr)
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
        empty = empty_condition(expr, self._type_of(column), dialect)
        value = as_stored(expr)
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

    def _over(self, column: Column, groups: Sized) -> KeptList | None:
        """No list, with its WARNING, for a column whose grouped values alone are over the cap, or None: counting its
        empty rows, a full scan where the column has no index (decision 021), could not give it one. With exactly
        ``max_options`` values the empty entry decides, so they are counted."""
        if len(groups) <= self._max_options:
            return None
        return kept_list(column, Counted((), 0, over=True), self._max_options)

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
                conditions.append((node, built))
        return conditions

    def _compile(self, node: Filter | Group, dialect: Dialect, mistakes: Mistakes) -> ColumnElement[bool] | None:
        """The condition of one node of the plan; None for a condition that holds a mistake (a number outside the
        column's range, kept in ``mistakes``) and for a group left with none."""
        if isinstance(node, Group):
            built = (self._compile(item, dialect, mistakes) for item in node.items)
            parts = [part for part in built if part is not None]
            if not parts:
                return None
            return and_(*parts) if node.logic == 'AND' else or_(*parts)
        with mistakes.part():
            return filter_condition(node, as_variant(self._sql(node.column), dialect), dialect)
        return None

    def _ordered(self, stmt: RowsSelect, request: Plan, dialect: Dialect) -> RowsSelect:
        """The user's order with NULL as the lowest value, then the unique key (the declared one, else the primary
        key) in the direction of the first entry: the same rows come in the same order, a tie never splits across
        pages, and a descending order is the exact reverse of the ascending one."""
        descending = request.key_descending
        ordered = [self._sql(item.column) for item in request.order]
        for column, item in zip(ordered, request.order, strict=True):
            stmt = stmt.order_by(self._by(column, item.descending, dialect))
        for key in self._tie_breakers:
            # A key column the user already orders by is not named again: SQL Server refuses a column named twice.
            # It is told by the column itself, since a join names its columns `<table>_<column>`, not by their keys
            if all(key is not column for column in ordered):
                stmt = stmt.order_by(self._by(key, descending, dialect))
        return stmt

    def _by(self, column: Expr, descending: bool, dialect: Dialect) -> Expr:
        """One term of the order. Where NULL goes is written only where it must be: not on a database that orders
        NULL lowest itself, and not for a column that holds none, since on PostgreSQL an index in the default order
        does not serve an order that says where NULL goes. Only a column of a table, declared not nullable (a
        primary key's are), is known to hold none: a join or a subquery can give NULL for any column, and so can an
        expression."""
        term = column.desc() if descending else column.asc()
        never_null = isinstance(self._source, Table) and getattr(column, 'nullable', True) is False
        if never_null or dialect.name in _NULL_IS_LOWEST:
            return term
        return term.nulls_last() if descending else term.nulls_first()

    # -- running ----------------------------------------------------------------------------------------------------

    async def _total_key(
        self, waits: Waits, *statements: Select[int] | Select[object, int], facts: str = ''
    ) -> str | None:
        """Whose data (the app's ``cache_namespace``, else the engine's pool) and the statements as this database runs
        them, under the schema map they run under, with every bound value of the source, the base filter and the
        request's scope written exactly, and ``facts`` that shape the answer: two scopes that differ only in a value
        never share a total, nor a list (PRD-C15, PRD-C19). None for a source whose connection the table does not
        recognise or a bound value that has no exact text: the request reads and keeps nothing in a cache."""
        running = await waits.running(self._source)
        if running is None:
            return None
        bind = bind_of(waits.source, self._source)
        parts = [bind.dialect.name, schema_map(running), facts]
        for statement in statements:
            compiled = statement.compile(dialect=bind.dialect)
            values = exact_json(sorted(compiled.params.items(), key=lambda item: item[0]))
            if values is None:
                return None
            parts.append(f'{compiled} {values}')
        identity = cache_identity(waits.namespace, pool_of(running))
        return None if identity is None else cache_key('sql', identity, *parts)

    async def _kept(self, waits: Waits, listed: Listed, held: Held) -> KeptList:
        """A column's option list: the one the options cache ``held`` (``_held``), else read and then kept."""
        key, kept = held
        return kept if kept is not None else self._keep(key, await self._read(waits, *listed))

    async def _read(self, waits: Waits, column: Column, empty: Select[int], grouped: Select[object, int]) -> KeptList:
        """A column's values with their rows, read by its two statements, the second only when the first is within the
        cap; no list when they are over it."""
        values = [(value, rows) for value, rows in await waits.execute(grouped)]
        if (over := self._over(column, values)) is not None:
            return over
        return kept_list(column, Counted(values, (await waits.execute(empty)).scalar_one()), self._max_options)

    async def _option_lists(
        self,
        params: DTParams,
        waits: Waits,
        statements: _Statements,
        panes: Mapping[str, Column],
        drawn: Sequence[object],
    ) -> tuple[PaneLists | None, dict[str, KeptList]]:
        """The answer's SearchPanes lists (PRD-R8), and each column's list they read, by its name: each from the
        options cache or read, or, when the request asks for counts, read with them in one statement, unless the cache
        holds it as over the cap. With a query vector the counts take ``drawn``, the request's draw, and the pane
        ``searchPanesLast`` names its own draw (``_Statements.last_nearest``), taken here by the request's rule."""
        asked = counts_asked(params, filtered=not statements.unfiltered)
        kept: dict[str, KeptList] = {}
        counted: dict[str, KeptList] = {}
        for key, column in panes.items():
            listed = statements.plain[column.name]
            held = await self._held(waits, listed)
            if asked and not over_cap(held):
                keys = None if statements.nearest is None else drawn
                if statements.last_nearest is not None and statements.last_nearest[0] == key:
                    keys = await self._draw(waits, statements.last_nearest[1])
                found, counted[key] = await self._read_counted(waits, statements.counts[key], keys)
                kept[column.name] = self._keep(held[0], found)
            else:
                kept[column.name] = await self._kept(waits, listed, held)
        return option_lists(panes, kept, counted), kept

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
        (``_total_key``), and the list the cache holds under it; ``('', None)`` without a cache."""
        cache = self._options_cache
        if cache is None:
            return '', None
        column = listed[0]  # how the list's values are read shapes them (PRD-R8)
        facts = repr((column.type, column.fold_case, column.many, self._max_options))
        key = await self._total_key(waits, listed[1], listed[2], facts=facts)
        return ('', None) if key is None else (key, lists_of(cache).get(key))

    async def _read_counted(
        self, waits: Waits, counts: Counts, keys: Sequence[object] | None
    ) -> tuple[KeptList, KeptList]:
        """A column's list and its counts under the request, read in one statement (PRD-R8); the caller keeps the list
        in the options cache in place of the one it holds. With a query vector the counts take ``keys``, a draw's."""
        column, empty, grouped = counts
        if keys is not None:
            empty, grouped = empty.params({NEAREST_KEYS: list(keys)}), grouped.params({NEAREST_KEYS: list(keys)})
        rows = [tuple(row) for row in await waits.execute(grouped)]
        over = self._over(column, rows)
        if over is not None:
            return over, over
        return self._both(column, rows, tuple((await waits.execute(empty)).one()))

    def _both(
        self, column: Column, rows: Sequence[tuple[object, ...]], empty: tuple[object, ...]
    ) -> tuple[KeptList, KeptList]:
        """The list and the counts of one read: each group's value with its total, and with its count. A column over the
        cap gets no list and so no counts, and its WARNING once."""
        totals = kept_list(
            column, Counted([(row[0], whole_count(row[1])) for row in rows], whole_count(empty[0])), self._max_options
        )
        if totals.entries is None:  # over the cap: no list, so nothing is counted
            return totals, totals
        counts = Counted([(row[0], whole_count(row[2])) for row in rows], whole_count(empty[1]))
        return totals, kept_list(column, counts, self._max_options)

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
        key = await self._total_key(waits, statements.total) if self._total_cache is not None else None

        async def count() -> int:
            return (await waits.execute(statements.total)).scalar_one()

        fresh = statements.unfiltered and statements.all_rows
        total = await stored_total(waits, self._total_cache, key, count, fresh=fresh)
        if statements.nearest is not None:
            drawn = await self._draw(waits, statements.nearest)
            return total, len(drawn), drawn
        if statements.unfiltered:
            return total, total, ()
        return total, (await waits.execute(statements.filtered)).scalar_one(), ()

    async def _draw(self, waits: Waits, nearest: Nearest) -> Sequence[object]:
        """The keys a query vector draws: its nearest rows (``_nearest_keys``), fused with the text half's matches when
        there is a query text (PRD-F50)."""
        drawn = await self._nearest_keys(waits, nearest)
        if nearest.text is None:
            return drawn
        return fused(drawn, (await waits.execute(nearest.text)).scalars().all(), nearest.top_k)

    async def _nearest_keys(self, waits: Waits, nearest: Nearest) -> Sequence[object]:
        """The keys of a query vector's nearest rows, nearest first (PRD-F49): the exact draw when at most
        ``exact_up_to`` rows with a vector match, else the one an index serves (PRD-C21)."""
        matching = (await waits.execute(nearest.counted)).scalar_one()
        if matching <= nearest.exact_up_to:
            return (await waits.execute(nearest.exact)).scalars().all()
        if nearest.capped_at is not None:
            return await self._child_keys(waits, nearest)
        drawn = (await waits.execute(nearest.index)).scalars().all()
        if len(drawn) < nearest.top_k:
            await self._short(waits, nearest, len(drawn))
        return drawn

    async def _child_keys(self, waits: Waits, nearest: Nearest) -> Sequence[object]:
        """The keys an index's draw of child rows finds, each beside the number of child rows drawn (PRD-D26): fewer
        than ``top_k`` rows in a draw of ``capped_at`` child rows are kept, with the WARNING
        ``datatables_nearest_rows_short`` of ``cause`` ``capped``; in a shorter draw they are PRD-C21's short
        answer."""
        found = (await waits.execute(nearest.index)).all()
        keys = [row[0] for row in found]
        if len(keys) >= nearest.top_k:
            return keys
        drawn = cast('int', tuple(found[0])[1]) if found else 0
        if drawn < cast('int', nearest.capped_at):
            await self._short(waits, nearest, len(keys), drawn=drawn)
        else:
            log_short(nearest, len(keys), cause='capped', drawn=drawn)
        return keys

    async def _short(self, waits: Waits, nearest: Nearest, found: int, *, drawn: int | None = None) -> None:
        """An index's draw of fewer than ``top_k`` rows (PRD-C21): with neither of pgvector's iterative scans on, or
        neither known (pgvector before 0.8.0), ``SchemaError``, as a scan under a filter then stops at its candidate
        list; else the rows are kept and the WARNING ``datatables_nearest_rows_short`` gives the vector column, the
        bound in effect, ``top_k`` and the rows found. With one scan on and the other off the rows are kept, as which
        index answered is not known. The settings are read on the draw's own connection, beside a vector cast
        (``scan_settings``)."""
        hnsw, ivfflat, role, database, _ = (await waits.execute(scan_settings(nearest.vector_type), beside=True)).one()
        if all(setting in (None, 'off') for setting in (hnsw, ivfflat)):
            raise SchemaError(scans_off(nearest, found, (hnsw, ivfflat), (role, database)))
        log_short(nearest, found, cause='short', drawn=drawn)

    def _response(
        self, params: DTParams, total: int, filtered: int, rows: Sequence[Mapping[str, object]]
    ) -> DTResponse:
        return DTResponse(
            draw=params.draw,
            recordsTotal=total,
            recordsFiltered=filtered,
            data=[self._row_hooks.apply(dict(row)) for row in rows],
        )


# -- SQL helpers ---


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
    if child_vectors.parent_key not in child_vectors.source.columns:
        raise SchemaError(
            f'{child_vectors.source} has no column {child_vectors.parent_key}, which ChildVectors names as its '
            'parent_key: name the column as the child table names it.'
        )
    _check_parent_key_kind(child_vectors, key)
    return child_vectors


def _check_parent_key_kind(child_vectors: ChildVectors, key: Expr) -> None:
    """Raises ``SchemaError`` when the child's ``parent_key`` holds another kind of key than the table's ``key`` (a text
    against a whole number), which the database would refuse at the first request with an error that carries the
    request's values (PRD-D26); a type of no kind of key is left to the database."""
    held = child_vectors.source.columns[child_vectors.parent_key].type
    kinds = {key_kind(impl_of(stored)) for stored in (held, key.type)}
    if None not in kinds and len(kinds) > 1:
        raise SchemaError(
            f"{child_vectors.source}.{child_vectors.parent_key} is declared {held}, and the table's key {key} is "
            f"declared {key.type}: the child's parent_key holds the key, so declare both of one kind."
        )
