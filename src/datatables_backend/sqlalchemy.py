"""DataTables from SQL through SQLAlchemy 2, async and sync.

users = SQLTable(users_table, [Column('id'), Column('email', field='email_address'), Column('joined')])
async with AsyncSession(engine) as session:
    response = await users.fetch(params, session)
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable
from collections.abc import Collection
from collections.abc import Container
from collections.abc import Iterator
from collections.abc import Mapping
from collections.abc import MutableMapping
from collections.abc import Sequence
from collections.abc import Sized
from dataclasses import dataclass
from dataclasses import replace
from datetime import UTC
from datetime import date
from datetime import datetime
from decimal import Decimal
from inspect import getattr_static
import ipaddress
import itertools
import logging
import math
from numbers import Integral
import re
import secrets
import threading
from typing import TYPE_CHECKING
from typing import Literal
from typing import SupportsFloat
from typing import assert_never
from typing import cast
from typing import final
from typing import override
import uuid

from sqlalchemy import ARRAY
from sqlalchemy import DOUBLE_PRECISION
from sqlalchemy import TIMESTAMP
from sqlalchemy import Alias
from sqlalchemy import BigInteger
from sqlalchemy import Boolean
from sqlalchemy import Date
from sqlalchemy import DateTime
from sqlalchemy import Enum
from sqlalchemy import Float
from sqlalchemy import Integer
from sqlalchemy import Interval
from sqlalchemy import Join
from sqlalchemy import Numeric
from sqlalchemy import SmallInteger
from sqlalchemy import SQLColumnExpression
from sqlalchemy import String
from sqlalchemy import Table
from sqlalchemy import TableClause
from sqlalchemy import Time
from sqlalchemy import Uuid
from sqlalchemy import Values
from sqlalchemy import and_
from sqlalchemy import any_
from sqlalchemy import bindparam
from sqlalchemy import case
from sqlalchemy import cast as sql_cast
from sqlalchemy import exists
from sqlalchemy import false
from sqlalchemy import func
from sqlalchemy import literal
from sqlalchemy import literal_column
from sqlalchemy import not_
from sqlalchemy import or_
from sqlalchemy import select
from sqlalchemy import table
from sqlalchemy import true
from sqlalchemy import type_coerce
from sqlalchemy.dialects.mssql import DATETIMEOFFSET
from sqlalchemy.dialects.oracle import BINARY_DOUBLE
from sqlalchemy.dialects.oracle import BINARY_FLOAT
from sqlalchemy.dialects.postgresql import INTERVAL
from sqlalchemy.engine import Connection
from sqlalchemy.engine import Dialect
from sqlalchemy.engine import Engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session
from sqlalchemy.sql import FromClause
from sqlalchemy.sql import Select
from sqlalchemy.sql import column as sql_column
from sqlalchemy.sql import operators
from sqlalchemy.sql.elements import ClauseElement
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.sql.elements import TextClause
from sqlalchemy.sql.expression import CTE
from sqlalchemy.sql.expression import CompoundSelect
from sqlalchemy.sql.expression import FunctionElement
from sqlalchemy.sql.util import find_tables
from sqlalchemy.types import NullType
from sqlalchemy.types import TypeDecorator
from sqlalchemy.types import TypeEngine
from sqlalchemy.types import UserDefinedType

from ._backends import supported
from ._plan import MAX_OPTIONS
from ._plan import AnyEquals
from ._plan import AnyOneOf
from ._plan import Bound
from ._plan import Capabilities
from ._plan import Contains
from ._plan import Counted
from ._plan import Days
from ._plan import Empty
from ._plan import Equals
from ._plan import Filter
from ._plan import Group
from ._plan import Listing
from ._plan import Mistakes
from ._plan import Not
from ._plan import NumberOneOf
from ._plan import OneOf
from ._plan import Part
from ._plan import Plan
from ._plan import Range
from ._plan import bounded_count
from ._plan import bounded_length
from ._plan import check_declaration
from ._plan import check_max_filtered_count
from ._plan import check_max_options
from ._plan import check_name
from ._plan import check_options
from ._plan import check_query_text
from ._plan import check_searchbuilder_options
from ._plan import check_single_values
from ._plan import counts_asked
from ._plan import day_bounds
from ._plan import declared_key
from ._plan import draw_window
from ._plan import extension_lists
from ._plan import filter_needs
from ._plan import fused
from ._plan import kept_list
from ._plan import listing
from ._plan import lost_rows
from ._plan import mistake
from ._plan import option_lists
from ._plan import plan
from ._plan import query_vector
from ._plan import ranked_key_column
from ._plan import ranked_keys
from ._plan import ranked_rows
from ._plan import read_query_text
from ._plan import refused
from ._plan import too_many_rows
from ._plan import vector_declaration
from ._plan import without_trailing_zeros
from .cache import AsyncTotalStore
from .cache import AsyncWaits
from .cache import KeptList
from .cache import OptionsCache
from .cache import SyncWaits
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
from .columns import Column  # run time: `typing.get_type_hints(SQLTable.__init__)` resolves it
from .columns import FullTextSearch  # run time, as Column
from .columns import VectorSearch  # run time, as Column
from .opensearch import IndexColumn  # loads no OpenSearch client library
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
    from sqlalchemy.engine import Compiled
    from sqlalchemy.engine import Result
    from sqlalchemy.engine import Row
    from sqlalchemy.ext.asyncio import AsyncConnection
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.sql.compiler import SQLCompiler
    from sqlalchemy.sql.expression import ColumnClause
    from sqlalchemy.sql.selectable import TypedReturnsRows

    from .columns import ColumnType
    from .columns import Distance
    from .columns import VectorType

__all__ = ['AsyncSource', 'ChildVectors', 'SQLTable', 'SyncSource']

log = logging.getLogger('datatables_backend')

#: What ``fetch`` takes, for an app that types a wrapper or a test fake around it
type AsyncSource = AsyncSession | AsyncConnection
#: What ``fetch_sync`` takes
type SyncSource = Session | Connection
#: A column or an expression. No code relies on its static value type (the T of ColumnElement[T]); where the SQL type
#: matters, the code reads ``column.type`` at run time. SQLTable reads its columns through a plain FromClause, whose
#: columns SQLAlchemy types ``KeyedColumnElement[Any]``, so they fit
type _Expr = ColumnElement[object]
#: A base filter or a scope: an expression (a mapped class's attribute too), or SQL text in ``text()``, which
#: SQLAlchemy reads as a condition
type _Limit = SQLColumnExpression[bool] | TextClause
#: The SELECT of a page: one value per declared column
type _Rows = Select[*tuple[object, ...]]
#: A list's statements: its column, the count of its empty rows and its values grouped with their rows
type _Grouped = Select[object, int]
type _Listed = tuple[Column, Select[int], _Grouped]
#: The same with a second count per row, the rows under the request (PRD-R8)
type _Counts = tuple[Column, Select[int, int], Select[object, int, int]]
#: A list's key in the options cache and the list the cache holds there, if any (``_held``)
type _Held = tuple[str, KeptList | None]
#: A number as a column compares it (``_number``): a Python value, or a bound parameter that carries its own type
type _Compared = int | float | Decimal | _Expr

#: The digits SQL Server's decimal type holds at most. Its ODBC driver refuses to bind a longer number (measured)
_MSSQL_DECIMAL_DIGITS = 38
#: The most digits a DuckDB DECIMAL holds
_DUCKDB_DECIMAL_DIGITS = 38
#: What an Oracle NUMBER holds, and so what python-oracledb binds as one (a float too): a size below 1e126, none
#: nearer to zero than 1e-130 but zero itself, and 40 significant digits (MEASURED, python-oracledb 26.2.0, thin mode)
_ORACLE_NUMBER_BELOW = Decimal('1e126')
_ORACLE_NUMBER_FROM = Decimal('1e-130')
_ORACLE_NUMBER_DIGITS = 40
#: The size from which PostgreSQL writes a `real` with an exponent: 1234567 as 1.234567e+06 is measured, the size
#: itself is INFERRED from its six digits of precision
_EXPONENT_FROM = 1_000_000
#: The databases that order NULL as the lowest value themselves. MySQL and SQL Server take no NULLS FIRST or NULLS
#: LAST; every other database is told where NULL goes
_NULL_IS_LOWEST = frozenset({'mysql', 'mariadb', 'mssql', 'sqlite'})
#: The untested dialects and drivers this process has logged (PRD-A14)
_untested_logged: set[tuple[str, str]] = set()


#: How the list meets the key column, the list, and the start and the length of the page cut from its rows
type _Ranking = tuple[_RankedKey, tuple[object, ...], int, int]
#: The label of the key a page in the ranked list's order reads last (PRD-C6). The row is built by position, so a
#: declared column of the same name changes nothing
_RANKED_KEY = 'dtb_ranked_key'


#: A query vector as floats, with the table's declaration of its vector column (PRD-F49)
type _Query = tuple[VectorSearch, tuple[float, ...]]
#: The bound parameters of a query vector's nearest rows (PRD-F49): the vector as pgvector reads it in text, and the
#: keys of the draw the page reads
_QUERY_VECTOR = 'dtb_query_vector'
_NEAREST_KEYS = 'dtb_nearest_keys'
#: Each request's own number in the statements that carry its query vector (``_fresh``), counted from a random start
#: so that processes behind one pooler, which may share a prepared statement by its text, do not repeat each other
_REQUESTS = itertools.count(secrets.randbits(62))
#: The bind parameter the full-text query is built over, in place of the text (PRD-F50)
_QUERY_TEXT = 'dtb_query_text'
#: A full-text query as SQL: its match condition and its score, a higher score ranking better (PRD-F50)
type _TextQuery = tuple[ColumnElement[bool], ColumnElement[object]]
#: What a request carries beside its parameters: the app's ranked list, its query vector and its query text
type _Beside = tuple[tuple[object, ...] | None, _Query | None, str | None]
#: What loses a nearest row between the draw and the page on SQL (``lost_rows``): a row deleted or changed between the
#: two statements, or a key column declared with another type than the database stores (a shorter text, a text over a
#: ``CHAR(n)`` column), whose array of keys cannot find them all
_LOST_ROWS = (
    'a row changed between the draw and the page, or the key column is declared with another type than the database '
    'stores (declare its type as stored).'
)
#: pgvector's operator of each distance (PRD-D25)
_DISTANCE_OPERATORS: dict[Distance, str] = {'cosine': '<=>', 'l2': '<->', 'inner_product': '<#>'}


class _PGVector(UserDefinedType[object]):
    """pgvector's ``vector``, which the query vector, bound as text, is cast to: every PostgreSQL driver binds text,
    so the library needs no pgvector package (decision 029). ``name`` is the type as a statement names it, qualified
    by a declared ``extension_schema`` (``_pgvector_names``)."""

    cache_ok: bool | None = True

    def __init__(self, name: str = 'vector') -> None:
        self.name: str = name

    @override
    def get_col_spec(self, **_: object) -> str:
        return self.name


def _pgvector_names(declaration: VectorSearch, dialect: Dialect) -> tuple[str, str]:
    """pgvector's type the distance is computed in (``vector_type``, without dimensions) and the declared distance's
    operator as a statement names them (PRD-D25): with an ``extension_schema``, qualified by it, quoted by the
    dialect's identifier rules, as ``"Ext".vector`` and ``OPERATOR("Ext".<=>)``, the only forms that find them outside
    the search_path. SQLAlchemy's ``schema_translate_map`` rewrites neither, as the operator is text inside
    ``OPERATOR(...)``."""
    operator = _DISTANCE_OPERATORS[declaration.distance]
    if declaration.extension_schema is None:
        return declaration.vector_type, operator
    schema = dialect.identifier_preparer.quote_schema(declaration.extension_schema)
    return f'{schema}.{declaration.vector_type}', f'OPERATOR({schema}.{operator})'


def _scan_settings(vector_type: str) -> Select[str | None, str | None, str, str, bool]:
    """pgvector's iterative-scan settings (PRD-C21), the role the app logged in as (whose settings apply at login, also
    after a `SET ROLE`) and the database, read where an index's draw comes back short. `current_setting(name, true)` is
    NULL for a setting no loaded library defines, and a server backend loads pgvector's library only once a statement
    there uses its type: a statement-mode pooler, or autocommit behind a transaction-mode one, may give this statement
    a backend that never ran the draw, so a constant cast to ``vector_type`` (``_pgvector_names``) beside the settings
    loads it first, and NULL then means pgvector before 0.8.0. Typed `str`, a setting no loaded library defines reads
    None."""
    return select(
        func.current_setting(literal_column("'hnsw.iterative_scan'"), true(), type_=String()),
        func.current_setting(literal_column("'ivfflat.iterative_scan'"), true(), type_=String()),
        func.session_user(type_=String()),
        func.current_database(type_=String()),
        sql_cast(literal_column("'[0]'"), _PGVector(vector_type)).is_not(None),
    )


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
class _Nearest:
    """A query vector's draw (PRD-F49, PRD-C21), built before any statement runs. ``counted`` counts the rows with a
    vector the filters leave, at most ``exact_up_to`` + 1: at most ``exact_up_to`` take the ``exact`` draw, more the
    one an ``index`` serves. Each reads the keys of at most ``top_k`` rows with a usable vector, nearest first, a tie by
    the key (PRD-O10). ``window`` is the page's start and length. ``by_rank``: the page comes in the draw's order and
    reads only its own keys; under an applied order it reads every key of the draw and cuts its own window. ``field`` is
    the vector column's name, which the WARNING of a short draw gives (PRD-C21), and ``vector_type`` pgvector's type as
    the statements name it (``_pgvector_names``), which reading the settings after a short draw casts to."""

    counted: Select[int]
    exact_up_to: int
    exact: Select[object]
    index: Select[object]
    window: tuple[int, int]
    by_rank: bool
    top_k: int
    field: str
    vector_type: str
    #: With a query text, the keys of the rows its full-text query matches, best first, which are fused with the
    #: draw's (PRD-F50); None without one
    text: Select[object] | None = None
    #: Under child vectors (PRD-D26), the child rows the ``index`` draw takes, ``exact_up_to``, whose keys come each
    #: with the number of child rows drawn; None for the table's own column
    capped_at: int | None = None


@dataclass(frozen=True)
class _Statements:
    total: Select[int]
    filtered: Select[int]
    #: None when the page holds no row, a bounded search's from the bound on (PRD-C20): SQL Server refuses a FETCH of
    #: 0 rows (error 10744, MEASURED in CI on 2022 and 2025)
    page: _Rows | None
    #: Nothing narrows the rows beyond the base filter and the scope: the total is the filtered count too (PRD-C8)
    unfiltered: bool
    #: A request for all rows: its filtered count decides whether every row is answered (PRD-P13), so it is never read
    #: from the cache
    all_rows: bool
    #: For each key of a SearchPanes list the request asks for (PRD-R8): its column and ``_list``'s two statements of
    #: its list, each with a second count, the rows under the whole request (the pane ``searchPanesLast`` names
    #: leaving out its own selection in its own list): the totals and the counts of PRD-R8 in one statement, so an
    #: entry's count is its own group's whatever spelling a collation groups by. With a query vector the second count
    #: is within a draw's keys, bound as ``_NEAREST_KEYS``. Read only when the request asks for counts
    counts: dict[str, _Counts]
    #: The statements of the own list of each column whose list the answer carries (PRD-R8), by the column's name
    plain: dict[str, _Listed]
    #: In the ranked list's order (PRD-O9): the list, and the page's start and length, which the page statement, reading
    #: every match, does not cut. None in any other order
    ranking: _Ranking | None = None
    #: With a query vector, its draw, whose keys the page statement and ``counts`` take as the bound value
    #: ``_NEAREST_KEYS``
    nearest: _Nearest | None = None
    #: With a query vector and a selection in the pane ``searchPanesLast`` names: that pane's key and its own draw,
    #: taken without its selection, whose keys its counts take (PRD-R8). Drawn only when its counts are read
    last_nearest: tuple[str, _Nearest] | None = None


#: The most weight the library's cache of compiled statements holds: 81 to 114 bytes a unit, at most about 23 MB (a
#: select of 300 to 1,000 columns ordered by one, the worst shape measured)
_COMPILED_TEXT = 200_000
#: The weight of a bound parameter in characters of SQL: a compiled statement holds about 81 bytes per character of its
#: SQL and about 690 per bound parameter (MEASURED on SQLite, SQLAlchemy 2.1.10: 150 columns ordered by every one, and
#: lists of 200 to 250 numbers on two of 12 columns)
_BIND_WEIGHT = 9


@final
class _CompiledStatements(MutableMapping[object, 'Compiled']):
    """The library's own cache of compiled statements, which every table's statements run with (PRD-C17). A request
    decides its statements' shape (its columns, order and conditions), and the engine's cache, which keeps 500 to 750
    shapes for the life of the process, held about half a megabyte for each shape of a wide table. This one is bounded
    by the SQL and the bound parameters it holds, ``_COMPILED_TEXT``, and drops the statement used longest ago first.
    It is one for the process: a table's wide statements may drop another table's."""

    def __init__(self, limit: int) -> None:
        self._limit = limit
        self._entries: OrderedDict[object, tuple[Compiled, int]] = OrderedDict()
        self._size = 0
        self._lock = threading.Lock()

    @override
    def __getitem__(self, key: object) -> Compiled:
        with self._lock:
            compiled, _ = self._entries[key]
            self._entries.move_to_end(key)
            return compiled

    @override
    def __setitem__(self, key: object, compiled: Compiled) -> None:
        weight = len(compiled.string) + _BIND_WEIGHT * len(cast('Sized', getattr(compiled, 'binds', ())))
        with self._lock:
            self._drop(key)
            if weight > self._limit:
                return
            self._entries[key] = compiled, weight
            self._size += weight
            while self._size > self._limit:
                self._drop(next(iter(self._entries)))

    @override
    def __delitem__(self, key: object) -> None:
        with self._lock:
            self._drop(key)

    def _drop(self, key: object) -> None:
        entry = self._entries.pop(key, None)
        if entry is not None:
            self._size -= entry[1]

    @override
    def __iter__(self) -> Iterator[object]:
        return iter(list(self._entries))

    @override
    def __len__(self) -> int:
        return len(self._entries)


#: How every statement of the library runs: with its own cache of compiled statements (``_CompiledStatements``), which
#: an execution's options may name without changing the caller's connection
_OWN_CACHE: Mapping[str, object] = {'compiled_cache': _CompiledStatements(_COMPILED_TEXT)}


class _SyncSQL(SyncWaits):
    """``fetch_sync``'s handle in the one flow: each statement runs at once. On a session, a statement that names no
    table of the app's (the catalogue, the settings: ``beside``) runs with a select of ``table``, the table's source,
    as its bind clause, so that the session's ``get_bind`` routes it as the table's own selects, where the table's
    rows are (a session may bind each table to its own engine, or route by the kind of statement); every other
    statement reaches ``get_bind`` as itself."""

    def __init__(self, source: SyncSource, table: FromClause, namespace: str | None = None) -> None:
        self.source: SyncSource = source
        self.table: FromClause = table
        #: The app's name for the data source, which a cache key holds in place of the engine's pool (PRD-C15)
        self.namespace: str | None = namespace

    async def running(self, table: FromClause) -> Engine | Connection | AsyncConnection | None:
        """What the statements run on, whose options the cache key reads, asked for only when a cache is read: a
        session's own connection (any object with ``get_bind``, scoped sessions included), else the connection
        itself; None for a source of another kind, which then reads no cache (``_running``)."""
        if callable(getattr(self.source, 'get_bind', None)):
            return cast('Session', self.source).connection(bind_arguments={'clause': table})
        return _running(self.source)

    async def execute[*Ts](self, statement: TypedReturnsRows[*Ts], *, beside: bool = False) -> Result[*Ts]:
        if beside and callable(getattr(self.source, 'get_bind', None)):
            session = cast('Session', self.source)
            return session.execute(statement, execution_options=_OWN_CACHE, bind_arguments=_beside(self.table))
        return self.source.execute(statement, execution_options=_OWN_CACHE)


class _AsyncSQL(AsyncWaits):
    """``fetch``'s handle in the one flow: each statement is awaited."""

    def __init__(self, source: AsyncSource, table: FromClause, namespace: str | None = None) -> None:
        self.source: AsyncSource = source
        #: As ``_SyncSQL.table``
        self.table: FromClause = table
        #: As ``_SyncSQL.namespace``
        self.namespace: str | None = namespace

    async def running(self, table: FromClause) -> Engine | Connection | AsyncConnection | None:
        """As ``_SyncSQL.running``, the session's connection awaited."""
        if callable(getattr(self.source, 'get_bind', None)):
            return await cast('AsyncSession', self.source).connection(bind_arguments={'clause': table})
        return _running(self.source)

    async def execute[*Ts](self, statement: TypedReturnsRows[*Ts], *, beside: bool = False) -> Result[*Ts]:
        if beside and callable(getattr(self.source, 'get_bind', None)):
            session = cast('AsyncSession', self.source)
            return await session.execute(statement, execution_options=_OWN_CACHE, bind_arguments=_beside(self.table))
        return await self.source.execute(statement, execution_options=_OWN_CACHE)


def _beside(table: FromClause) -> dict[str, object]:
    """The bind arguments of a statement that names no table of the app's: a select of ``table`` as the clause, which
    a session's ``get_bind`` routes as the table's own selects."""
    return {'clause': select(table)}


#: The handle a flow runs its statements and reads its stores through; ``source`` is the caller's own, which the
#: cache keys and the dialect are read from
type _Waits = _SyncSQL | _AsyncSQL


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
    _tie_breakers: list[_Expr]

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
        full_text_search: FullTextSearch[_TextQuery] | None = None,
        child_vectors: ChildVectors | None = None,
    ) -> None:
        self._options_cache: OptionsCache | None = check_options_cache(options_cache)
        self._searchbuilder_options: bool = check_searchbuilder_options(searchbuilder_options)
        self._bound: int | None = check_max_filtered_count(max_filtered_count)
        self._source = _check_source(source)
        self._columns = tuple(columns)
        _check_columns(self._columns)
        self._base_filter = _check_base_filter(base_filter)
        self._row_hooks = check_row_hooks(row_hooks)
        self._total_cache = check_total_cache(total_cache)
        self._max_options: int = check_max_options(max_options)
        missing = [column.source for column in self._columns if column.source not in source.columns]
        if missing:
            raise SchemaError(f'{source} has no column {", ".join(missing)}')
        check_declaration(self._columns, self._describe)  # after the missing columns: a type is read from the source
        check_single_values(self._columns)
        _check_declared_types(self._columns, source)
        check_options(self._columns, self._describe, self._unlistable)
        self._tie_breakers = _tie_breakers_of(self._columns, source, unique_key)
        self._child: ChildVectors | None = _check_child_vectors(child_vectors, vector_search, self._tie_breakers[0])
        vectors = source if self._child is None else self._child.source
        self._vector_search: VectorSearch | None = _check_vector_search(vector_search, vectors)
        self._full_text: _TextQuery | None = _full_text_query(full_text_search, self._vector_search)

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
        waits = _AsyncSQL(source, self._source, check_cache_namespace(cache_namespace))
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
        waits = _SyncSQL(source, self._source, check_cache_namespace(cache_namespace))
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
        return await self._check_vector(_AsyncSQL(source, self._source))

    def check_vector_search_sync(self, source: SyncSource) -> bool:
        """``check_vector_search`` for a ``Session`` or ``Connection``.

        Returns:
            As ``check_vector_search`` returns.

        Raises:
            TypeError: as ``check_vector_search`` raises it.
            SchemaError: as ``check_vector_search`` raises it.
        """
        return drive(self._check_vector(_SyncSQL(source, self._source)))

    async def _check_vector(self, waits: _Waits) -> bool:
        """``check_vector_search`` and its sync form, written once (PRD-D25): every finding is gathered, the WARNINGs
        logged, then the errors raised as one."""
        declaration = self._vector_search
        if declaration is None:
            raise TypeError(
                'check_vector_search checks a table built with vector_search: pass vector_search=VectorSearch(field, '
                'dimensions) to SQLTable, or do not call it.'
            )
        dialect = _dialect(waits.source, self._source)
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

    async def _vector_findings(self, waits: _Waits, dialect: Dialect) -> tuple[list[str], list[str]]:
        """The errors and the WARNINGs of ``check_vector_search``: the extension, then, with it installed, the settings,
        read beside a cast to its type in its own schema, and the column."""
        errors: list[str] = []
        warnings: list[str] = []
        installed = (await waits.execute(_PGVECTOR_EXTENSION, beside=True)).one_or_none()
        if installed is None:
            return ['pgvector is not installed in this database: run CREATE EXTENSION vector; (0.8.0 or later).'], []
        version, schema = cast('tuple[str, str]', tuple(installed))
        older = await self._check_extension(waits, (version, schema), errors)
        installed_type = f'{dialect.identifier_preparer.quote_schema(schema)}.vector'
        hnsw, ivfflat, role, database, _ = (await waits.execute(_scan_settings(installed_type), beside=True)).one()
        if not older and all(setting in (None, 'off') for setting in (hnsw, ivfflat)):
            vector_type = _pgvector_names(cast('VectorSearch', self._vector_search), dialect)[0]
            errors.append(_scans_fix((hnsw, ivfflat), (role, database), vector_type))
        await self._check_column(waits, (hnsw, ivfflat), dialect, (errors, warnings))
        return errors, warnings

    async def _check_extension(self, waits: _Waits, installed: tuple[str, str], errors: list[str]) -> bool:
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
            and cast('str | None', (await waits.execute(_VECTOR_ON_PATH, beside=True)).scalar_one()) is None
        ):
            errors.append(
                f'pgvector is installed in the schema {schema}, which the search_path does not reach: declare '
                f'extension_schema={schema!r}, or add the schema to the search_path.'
            )
        return older

    async def _check_column(
        self,
        waits: _Waits,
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
        name = _relation_name((source.schema, source.name), await waits.running(cast('FromClause', source)), dialect)
        column = cast('ColumnClause[object]', source.c[declaration.field]).name
        found = (await waits.execute(_VECTOR_COLUMN.params(relation=name, column=column), beside=True)).one_or_none()
        error, warning = _column_findings(name, column, found, declaration)
        if error is not None:
            errors.append(error)
            return
        if warning is not None:
            warnings.append(warning)
            return
        if cast('Row[str, str, int, str]', found)[3] not in ('r', 'p'):
            warnings.append(f'{name} is no table but a view or another relation, so the index is not checked.')
            return
        indexes = (await waits.execute(_VECTOR_INDEXES.params(relation=name, column=column), beside=True)).all()
        warnings.extend(_index_findings(column, declaration, indexes, settings))

    def _query_vector(self, vector: object, ranked: object, source: AsyncSource | SyncSource) -> _Query | None:
        """The app's query vector as floats, with the table's declaration (PRD-F49): the app's mistakes first, the
        vector's and then the key column's, so that its own tests on SQLite find them, and then the database
        (PRD-D25)."""
        if vector is None:
            return None
        checked = query_vector(vector, self._vector_search, ranked=ranked is not None)
        dialect = _dialect(source, self._source)
        _ = _ranked_key(ranked_key_column(self._tie_breakers, 'query_vector'), dialect, 'query_vector')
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
        (PRD-F48, ``_RankedKey``)."""
        if ranked is None:
            return None
        column = ranked_key_column(self._tie_breakers)
        return ranked_keys(ranked, _ranked_key(column, _dialect(source, self._source)).key)

    async def _fetch(self, params: DTParams, waits: _Waits, scope: _Limit | None, beside: _Beside) -> DTResponse:
        """``fetch`` and ``fetch_sync``, written once: each statement runs through ``waits``. Beside the request come
        the app's ranked list, its query vector and its query text."""
        dialect = _dialect(waits.source, self._source)
        _note_untested(dialect)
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
        self, waits: _Waits, page: _Rows, statements: _Statements, drawn: Sequence[object]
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
        self, waits: _Waits, page: _Rows, nearest: _Nearest, drawn: Sequence[object]
    ) -> Sequence[Mapping[str, object]]:
        """The page of a query vector's rows (PRD-F49): in the draw's order the statement takes the window's keys, with
        the key read last, and the rows come in the draw's order; under an applied order it takes every key of the
        draw and cuts its own window. The keys are read and bound in the type the key column stores, so each comes
        back as it was drawn; a page that finds fewer rows than the window's keys logs ``lost_rows``."""
        window = draw_window(drawn, nearest.window, by_rank=True)
        result = await waits.execute(
            page.params({_NEAREST_KEYS: list(draw_window(drawn, nearest.window, by_rank=nearest.by_rank))})
        )
        if not nearest.by_rank:
            rows = cast('Sequence[Mapping[str, object]]', result.mappings().all())
        else:
            names = [column.name for column in self._columns]
            read = ranked_rows(result.all(), window, lambda row: row[-1])
            rows = [dict(zip(names, row[:-1], strict=True)) for row in read]
        if len(rows) < len(window):
            lost_rows(len(window) - len(rows), self._tie_breakers[0].key, _LOST_ROWS)
        return rows

    # -- building ---------------------------------------------------------------------------------------------------

    def _statements(
        self,
        params: DTParams,
        dialect: Dialect,
        scope: _Limit | None,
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
        key = None if request.ranked is None else _ranked_key(self._tie_breakers[0], dialect)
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
        last_key, last = request.last_pane or (None, None)
        without_last = [*(condition for node, condition in built if node is not last), *listed]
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
        self, vector: _Query, rows: _Rows, request: Plan, dialect: Dialect, window: tuple[int, int]
    ) -> tuple[_Nearest, _Rows | None]:
        """A query vector's draw (``_Nearest``) over ``rows``, the rows under the base filter, the scope and the
        conditions it is drawn under (the request's, or the pane ``searchPanesLast`` names without its selection:
        PRD-R8), and the page's statement over them, None for a page of no row (PRD-F49, PRD-C21, PRD-O10, decision
        029).

        Both draws compute the distance to the vector, bound as text and cast to pgvector's type (under
        ``vector_type='halfvec'`` the column too, both to ``halfvec(dimensions)``: decision 029), and keep the rows
        whose distance is a number: neither NULL nor NaN (a zero vector under cosine), which sorts above every number.
        The exact draw computes it for every row the filters leave in a ``MATERIALIZED`` CTE, which no index can
        order, and sorts them; the other orders by the distance alone, the index's own operator ascending, takes
        ``top_k`` and ranks them, since an index returns rows slightly out of distance order (``_own_draws``). Under
        child vectors both draw the rows' child rows, joined on the key, and group them to rows, the other taking
        ``max_exact_rows`` child rows (``_child_draws``, PRD-D26). The page finds the draw's keys through
        ``_in_draw``. Rows without a vector are left out of both, so the exact draw computes no distance for them."""
        declaration, floats = vector
        key = _ranked_key(self._tie_breakers[0], dialect, 'query_vector')
        vectors = (self._source if self._child is None else self._child.source).columns[declaration.field]
        text = '[' + ','.join(map(repr, floats)) + ']'
        vector_type, operator = _pgvector_names(declaration, dialect)
        column: _Expr = vectors
        compared = _PGVector(vector_type)
        if declaration.vector_type == 'halfvec':
            compared = _PGVector(f'{vector_type}({declaration.dimensions})')
            column = sql_cast(vectors, compared)
        distance = column.op(operator, return_type=Float())(
            sql_cast(bindparam(_QUERY_VECTOR, text, type_=String()), compared)
        )
        # under child vectors each row comes once for each of its child rows, its key read from the row's side
        pairs = rows if self._child is None else rows.join(self._child.source, self._joined(self._child))
        drawn = pairs.with_only_columns(key.column.label('k'), distance.label('d')).where(
            vectors.is_not(None), _fresh()
        )
        with_vector = pairs.with_only_columns(literal(1)).where(vectors.is_not(None))
        exact, index = (_own_draws if self._child is None else _child_draws)(drawn, distance, declaration)
        nearest = _Nearest(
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

    def _with_text(self, nearest: _Nearest, rows: _Rows, dialect: Dialect, text: str | None) -> _Nearest:
        """``nearest`` with the text half of a query text over ``rows`` (PRD-F50): the keys of the rows its full-text
        query matches, best score first, a tie by the key, at most ``top_k``, the text bound as ``_QUERY_TEXT``; as it
        is without one. A NULL score sorts last."""
        if text is None or self._full_text is None:
            return nearest
        match, score = self._full_text
        key = _ranked_key(self._tie_breakers[0], dialect, 'query_text').column
        matched = rows.with_only_columns(key.label('k')).where(match).order_by(score.desc().nulls_last(), key)
        return replace(nearest, text=matched.limit(nearest.top_k).params({_QUERY_TEXT: text}))

    def _in_draw(self, dialect: Dialect) -> ColumnElement[bool]:
        """The rows whose key is among a draw's keys, bound as ``_NEAREST_KEYS`` when the statement runs: one array in
        the type the key column stores (a ``text[]`` against a ``CHAR(n)`` column compares as text and loses a padded
        key)."""
        key = _ranked_key(self._tie_breakers[0], dialect, 'query_vector')
        array = ARRAY(_without_collation(key.stored))
        return key.column == any_(sql_cast(bindparam(_NEAREST_KEYS, type_=array), array))

    def _paged(
        self, rows: _Rows, request: Plan, dialect: Dialect, window: tuple[int, int], key: _RankedKey | None
    ) -> tuple[_Rows | None, _Ranking | None]:
        """The page's statement, None for a page of no row. In the ranked list's order (PRD-O9) it reads every match
        in the tie-breaker's order, with the key last, and the page is cut once they are ranked: the list's at most
        256 keys bound the rows read, as each key matches at most one row of a unique key. The key is read as the
        driver reads it (``_RankedKey``)."""
        start, length = window
        if not length:
            return None, None
        if key is None or request.ranked is None or not request.by_rank:
            return self._ordered(rows, request, dialect).offset(start).limit(length), None
        keyed = rows.add_columns(key.raw.label(_RANKED_KEY))
        return self._ordered(keyed, request, dialect), (key, request.ranked, start, length)

    def _limits(self, scope: _Limit | None) -> list[_Limit]:
        """The base filter and the scope, those that are set."""
        return [limit for limit in (self._base_filter, scope) if limit is not None]

    def _plain(self, columns: Sequence[Column], scope: _Limit | None, dialect: Dialect) -> dict[str, _Listed]:
        """The statements of each column's own list under the base filter and the scope, by the column's name."""
        limits = self._limits(scope)
        return {column.name: (column, *self._list(column, limits, dialect)) for column in columns}

    def _list(
        self, column: Column, limits: Sequence[_Limit], dialect: Dialect
    ) -> tuple[Select[int], Select[object, int]]:
        """The two statements of a column's option list under ``limits``, the base filter and the scope: the count of
        the rows PRD-F26 calls empty, which is what the empty option selects (PRD-F47), and the other rows grouped by
        value, one more group than ``max_options`` at most. Counting the empty rows by the same condition the
        selection uses keeps the two equal also where a PAD SPACE collation finds ``' '`` equal to ``''``."""
        expr = _as_variant(self._sql(column), dialect)
        empty = _empty(expr, self._type_of(column), dialect)
        value = _as_stored(expr)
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
        limits: Sequence[_Limit],
        conditions: Sequence[ColumnElement[bool]],
        dialect: Dialect,
    ) -> tuple[Select[int, int], Select[object, int, int]]:
        """``_list``'s two statements, each with a second count, the rows under ``conditions`` (PRD-R8). The values are
        grouped twice, over the base filter and the scope and under ``conditions`` too, and the two joined on the
        value: the database compares them, so a count meets its own group whatever spelling a collation that ignores
        case, accents or trailing spaces names each group by, and each grouping can be served by an index."""
        expr = _as_variant(self._sql(column), dialect)
        empty = _empty(expr, self._type_of(column), dialect)
        value = _as_stored(expr)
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
        stored = _stored_type(self._sql(column))
        name = _name(stored)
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

    def _sql(self, column: Column) -> _Expr:
        return self._source.columns[column.source]

    def _describe(self, column: Column) -> Capabilities:
        """Every SQL column can be sorted by unless it is declared not to, and searched as text (PRD-F23) unless it
        is a boolean, whose text is nothing a user reads in the cell. Every SQL column holds a whole value to match."""
        kind = self._type_of(column)
        return Capabilities(kind, column.orderable is not False, searched=kind != 'boolean', whole_string=True)

    def _type_of(self, column: Column) -> ColumnType:
        if column.type is not None:
            return column.type
        sql_type = _stored_type(self._sql(column))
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
            return _condition(node, _as_variant(self._sql(node.column), dialect), dialect)
        return None

    def _ordered(self, stmt: _Rows, request: Plan, dialect: Dialect) -> _Rows:
        """The user's order with NULL as the lowest value, then the unique key (the declared one, else the primary
        key) in the direction of the first entry: the same rows come in the same order, a tie never splits across
        pages, and a descending order is the exact reverse of the ascending one."""
        descending = bool(request.order) and request.order[0].descending
        ordered = [self._sql(item.column) for item in request.order]
        for column, item in zip(ordered, request.order, strict=True):
            stmt = stmt.order_by(self._by(column, item.descending, dialect))
        for key in self._tie_breakers:
            # A key column the user already orders by is not named again: SQL Server refuses a column named twice.
            # It is told by the column itself, since a join names its columns `<table>_<column>`, not by their keys
            if all(key is not column for column in ordered):
                stmt = stmt.order_by(self._by(key, descending, dialect))
        return stmt

    def _by(self, column: _Expr, descending: bool, dialect: Dialect) -> _Expr:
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
        self, waits: _Waits, *statements: Select[int] | Select[object, int], facts: str = ''
    ) -> str | None:
        """Whose data (the app's ``cache_namespace``, else the engine's pool) and the statements as this database runs
        them, under the schema map they run under, with every bound value of the source, the base filter and the
        request's scope written exactly, and ``facts`` that shape the answer: two scopes that differ only in a value
        never share a total, nor a list (PRD-C15, PRD-C19). None for a source whose connection the table does not
        recognise or a bound value that has no exact text: the request reads and keeps nothing in a cache."""
        running = await waits.running(self._source)
        if running is None:
            return None
        bind = _bind(waits.source, self._source)
        parts = [bind.dialect.name, _schema_map(running), facts]
        for statement in statements:
            compiled = statement.compile(dialect=bind.dialect)
            values = exact_json(sorted(compiled.params.items(), key=lambda item: item[0]))
            if values is None:
                return None
            parts.append(f'{compiled} {values}')
        identity = cache_identity(waits.namespace, _pool(running))
        return None if identity is None else cache_key('sql', identity, *parts)

    async def _kept(self, waits: _Waits, listed: _Listed, held: _Held) -> KeptList:
        """A column's option list: the one the options cache ``held`` (``_held``), else read and then kept."""
        key, kept = held
        return kept if kept is not None else self._keep(key, await self._read(waits, *listed))

    async def _read(self, waits: _Waits, column: Column, empty: Select[int], grouped: Select[object, int]) -> KeptList:
        """A column's values with their rows, read by its two statements, the second only when the first is within the
        cap; no list when they are over it."""
        values = [(value, rows) for value, rows in await waits.execute(grouped)]
        if (over := self._over(column, values)) is not None:
            return over
        return kept_list(column, Counted(values, (await waits.execute(empty)).scalar_one()), self._max_options)

    async def _option_lists(
        self,
        params: DTParams,
        waits: _Waits,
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
            if asked and not _over(held):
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
        waits: _Waits,
        lists: Listing,
        plain: Mapping[str, _Listed],
        kept: dict[str, KeptList],
    ) -> DTResponse:
        """``response`` with ColumnControl's and SearchBuilder's lists (PRD-R8): each column's list from ``kept``, the
        lists SearchPanes' read, else from the options cache or read by its ``plain`` statements."""
        for column in lists.columns(refused=response.errorCode is not None):
            if column.name not in kept:
                listed = plain[column.name]
                kept[column.name] = await self._kept(waits, listed, await self._held(waits, listed))
        return extension_lists(response, lists, kept)

    async def _held(self, waits: _Waits, listed: _Listed) -> _Held:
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
        self, waits: _Waits, counts: _Counts, keys: Sequence[object] | None
    ) -> tuple[KeptList, KeptList]:
        """A column's list and its counts under the request, read in one statement (PRD-R8); the caller keeps the list
        in the options cache in place of the one it holds. With a query vector the counts take ``keys``, a draw's."""
        column, empty, grouped = counts
        if keys is not None:
            empty, grouped = empty.params({_NEAREST_KEYS: list(keys)}), grouped.params({_NEAREST_KEYS: list(keys)})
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
            column, Counted([(row[0], _whole(row[1])) for row in rows], _whole(empty[0])), self._max_options
        )
        if totals.entries is None:  # over the cap: no list, so nothing is counted
            return totals, totals
        counts = Counted([(row[0], _whole(row[2])) for row in rows], _whole(empty[1]))
        return totals, kept_list(column, counts, self._max_options)

    def _keep(self, key: str, kept: KeptList) -> KeptList:
        """``kept``, put in the options cache under ``key`` (``_held``) where there is one."""
        if self._options_cache is not None and key:  # no key: a source the table does not recognise
            lists_of(self._options_cache).put(key, kept)
        return kept

    async def _counts(self, waits: _Waits, statements: _Statements) -> tuple[int, int, Sequence[object]]:
        """``recordsTotal`` and ``recordsFiltered``, and a query vector's draw (no key without one): the total from
        the store, else counted (and then stored); the filtered count is the total when nothing filters (PRD-C8), and
        with a query vector the number of rows the draw keeps (PRD-F49). All rows of an unfiltered request are counted
        afresh, as their count decides the answer."""
        key = await self._total_key(waits, statements.total) if self._total_cache is not None else None
        store = self._total_cache if key is not None else None
        key = key or ''
        fresh = statements.unfiltered and statements.all_rows
        total = await waits.read_total(store, key) if store is not None and not fresh else None
        if total is None:
            total = (await waits.execute(statements.total)).scalar_one()
            if store is not None:
                await waits.write_total(store, key, total)
        if statements.nearest is not None:
            drawn = await self._draw(waits, statements.nearest)
            return total, len(drawn), drawn
        if statements.unfiltered:
            return total, total, ()
        return total, (await waits.execute(statements.filtered)).scalar_one(), ()

    async def _draw(self, waits: _Waits, nearest: _Nearest) -> Sequence[object]:
        """The keys a query vector draws: its nearest rows (``_nearest_keys``), fused with the text half's matches when
        there is a query text (PRD-F50)."""
        drawn = await self._nearest_keys(waits, nearest)
        if nearest.text is None:
            return drawn
        return fused(drawn, (await waits.execute(nearest.text)).scalars().all(), nearest.top_k)

    async def _nearest_keys(self, waits: _Waits, nearest: _Nearest) -> Sequence[object]:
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

    async def _child_keys(self, waits: _Waits, nearest: _Nearest) -> Sequence[object]:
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
            _log_short(nearest, len(keys), cause='capped', drawn=drawn)
        return keys

    async def _short(self, waits: _Waits, nearest: _Nearest, found: int, *, drawn: int | None = None) -> None:
        """An index's draw of fewer than ``top_k`` rows (PRD-C21): with neither of pgvector's iterative scans on, or
        neither known (pgvector before 0.8.0), ``SchemaError``, as a scan under a filter then stops at its candidate
        list; else the rows are kept and the WARNING ``datatables_nearest_rows_short`` gives the vector column, the
        bound in effect, ``top_k`` and the rows found. With one scan on and the other off the rows are kept, as which
        index answered is not known. The settings are read on the draw's own connection, beside a vector cast
        (``_scan_settings``)."""
        hnsw, ivfflat, role, database, _ = (await waits.execute(_scan_settings(nearest.vector_type), beside=True)).one()
        if all(setting in (None, 'off') for setting in (hnsw, ivfflat)):
            raise SchemaError(_scans_off(nearest, found, (hnsw, ivfflat), (role, database)))
        _log_short(nearest, found, cause='short', drawn=drawn)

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


type _KeyKind = Literal['whole number', 'text', 'UUID']

#: What a key column of each kind stores, and what a ranked list's key is to be for it (PRD-F48)
_KEY_FORM: dict[_KeyKind, tuple[str, str]] = {
    'whole number': ('whole numbers', 'an int'),
    'text': ('text', 'a str'),
    'UUID': ('UUIDs', 'a uuid.UUID or its text'),
}
#: What a ``TypeDecorator`` of a key column may define of ``TypeDecorator``'s own: its stored type and the conversion
#: of a value in Python. Anything else (a processor of its own, SQL around the bound value or the column, another
#: comparison) a list bound in the stored type would bypass, and one SQLAlchemy adds later is refused until named
_DECORATOR_TAKES = frozenset(
    {
        'impl',
        'cache_ok',
        'load_dialect_impl',
        'process_bind_param',
        'process_result_value',
        'process_literal_param',
        'copy',
        'coerce_to_is_types',
        'compare_values',
        'sort_key_function',
    }
)
#: The whole numbers a ranked list takes, whatever the key column declares: signed 64 bits, which every driver binds
#: alike as an integer
_KEY_RANGE = (-(2**63), 2**63 - 1)


@dataclass(frozen=True)
class _RankedKey:
    """How a ranked list meets the table's key column on one database (PRD-F48): the column as the type it stores
    there, which the list is bound in; the column as the driver reads it, with no conversion of SQLAlchemy's, which the
    page reads the key back as (a decimal type of a driver with no decimals of its own reads a whole number through a
    float); the kind of key the stored type holds; and the ``TypeDecorator`` whose bind conversion each key passes
    first, once, where the column's type has one."""

    column: _Expr
    raw: _Expr
    stored: TypeEngine[object]
    kind: _KeyKind
    converter: TypeDecorator[object] | None
    dialect: Dialect

    def key(self, place: int, key: object) -> object:
        """``key``, at ``place`` in the list, in the form the rows are ranked by: an ``int``, a ``str`` or a
        ``uuid.UUID``.

        Raises:
            TypeError: the key is not of the column's kind, or the decorator's conversion raises for it.
            ValueError: a whole number outside the integer column's range, a ``Decimal`` that is no whole number,
                or text that is no UUID.
        """
        value = self._converted(place, key)
        given = f'ranked[{place}] is of type {type(key).__name__}'
        if value is not key:
            given += f', which {type(self.converter).__name__} binds as type {type(value).__name__}'
        stores, form = _KEY_FORM[self.kind]
        wrong = f'{given}, and the key column stores {stores}: pass each key as {form}.'
        if self.kind == 'whole number':
            return self._whole_number(place, value, wrong)
        if self.kind == 'UUID':
            return _uuid_key(place, value, wrong)
        return _text_key(place, value, wrong)

    def _converted(self, place: int, key: object) -> object:
        """``key`` as the decorator's bind conversion makes it, where the column's type has one."""
        if self.converter is None:
            return key
        try:
            return cast('object', self.converter.process_bind_param(key, self.dialect))  # typed Any
        except Exception as refused:  # whatever the app's conversion raises; its message may hold the key
            raise TypeError(
                f'ranked[{place}] is of type {type(key).__name__}, which the key column type '
                f'{type(self.converter).__name__} does not convert, as its conversion raised {type(refused).__name__}: '
                'pass each key as a value that type binds.'
            ) from refused

    def _whole_number(self, place: int, value: object, wrong: str) -> int:
        """``value`` as the ``int`` it is, within what the column and its database hold."""
        if isinstance(value, bool) or not isinstance(value, Integral | Decimal):
            raise TypeError(wrong)
        if isinstance(value, Decimal) and (not value.is_finite() or value != value.to_integral_value()):
            raise ValueError(
                f'ranked[{place}] is a Decimal that is no whole number, and the key column stores whole numbers: '
                'pass each key as an int.'
            )
        number = value if isinstance(value, Decimal) else int(value)
        _check_whole_number(place, number, self.stored)  # before int(), which takes long for a Decimal of 1E+5000000
        return int(number)

    def bound(self, key: object) -> object:
        """A key in the form ``key`` returns, as the list binds it in the stored type. A whole number is bound as the
        search binds one in a list (``_typed_number``), each on its own, since SQLAlchemy types an IN list of ``int``
        by its first entry."""
        if isinstance(key, uuid.UUID):
            return key if getattr(self.stored, 'as_uuid', True) else str(key)
        return _typed_number(self.column, key) if isinstance(key, int) else key

    def read(self, value: object) -> object:
        """A key the page read back as the driver reads it, in the form ``key`` returns: a whole number as an ``int``
        (a decimal column's ``Decimal`` too), a UUID's text as the ``uuid.UUID`` it spells, and text as a ``str``, also
        where the database holds another type under a column declared text (SQLite's INTEGER, DuckDB's UUID)."""
        if self.kind == 'whole number' and not isinstance(value, int):
            return int(cast('int | Decimal', value))
        if self.kind == 'UUID' and not isinstance(value, uuid.UUID):
            return uuid.UUID(str(value))
        if self.kind == 'text' and not isinstance(value, str):
            return str(value)
        return value


def _scans_off(
    nearest: _Nearest, found: int, settings: tuple[str | None, str | None], connected: tuple[str, str]
) -> str:
    """``SchemaError``'s message for an index's short draw with neither iterative scan on (PRD-C21): both settings as
    the server gave them, how to set one (``_scans_fix``), the other cause (rows the index does not hold), and the
    floor 0.8.0. It holds no value of the request."""
    return (
        f'The nearest rows of the vector column {nearest.field} came back short: above max_exact_rows '
        f'({nearest.exact_up_to}) the index answered {found} of top_k ({nearest.top_k}) rows, and '
        f'{_scans_fix(settings, connected, nearest.vector_type)} Rows the index does not hold (a zero vector under '
        'cosine) also shorten the answer; with the setting on, such a short answer is kept and logged. Neither setting '
        'exists before pgvector 0.8.0: an older pgvector needs an upgrade to 0.8.0 or later.'
    )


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
_PGVECTOR_EXTENSION = (
    select(_PG_EXTENSION.c.extversion, _PG_NAMESPACE.c.nspname)
    .join_from(_PG_EXTENSION, _PG_NAMESPACE, _PG_NAMESPACE.c.oid == _PG_EXTENSION.c.extnamespace)
    .where(_PG_EXTENSION.c.extname == literal_column("'vector'"))
)
#: pgvector's type as the search_path finds it, NULL where it does not
_VECTOR_ON_PATH = select(sql_cast(func.to_regtype(literal_column("'vector'")), String()))
#: The table, by its name as the dialect quotes it, and the vector column, by its name, of the two statements below
_RELATION = func.to_regclass(bindparam('relation', type_=String()))
_COLUMN = bindparam('column', type_=String())
_RELATION_CLASS = _PG_CLASS.alias('rel')
#: The vector column: its type as PostgreSQL spells it, its type's name, its dimensions (-1 for none) and the
#: relation's kind (`r` a table, `p` a partitioned one)
_VECTOR_COLUMN = (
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
_VECTOR_INDEXES = (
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


def _relation_name(
    table: tuple[str | None, str], running: Engine | Connection | AsyncConnection | None, dialect: Dialect
) -> str:
    """A table's name, its schema and name, as the dialect quotes it, in the schema the connection's
    ``schema_translate_map`` gives it, as the requests read it."""
    schema, name = table
    if running is not None:
        translate = _synced(running).get_execution_options().get('schema_translate_map')
        schema = cast('str | None', cast('Mapping[object, object]', translate or {}).get(schema, schema))
    preparer = dialect.identifier_preparer
    return preparer.quote(name) if schema is None else f'{preparer.quote_schema(schema)}.{preparer.quote(name)}'


def _column_findings(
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


def _index_findings(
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


def _scans_fix(settings: tuple[str | None, str | None], connected: tuple[str, str], vector_type: str) -> str:
    """Both iterative-scan settings as the server gave them, what that does to an index scan, and how to turn one on
    for the role the app logs in as (``connected``: it and the database) in a session that has used ``vector_type``:
    the fix that a short draw's ``SchemaError`` and ``check_vector_search`` give, from this one place (PRD-C21,
    PRD-D25)."""
    hnsw, ivfflat = (setting or 'not set' for setting in settings)
    role, database = (_pg_quoted(name) for name in connected)
    return (
        f"pgvector's iterative scans are both disabled (hnsw.iterative_scan: {hnsw}; ivfflat.iterative_scan: "
        f'{ivfflat}), so an index scan stops at its candidate list (hnsw.ef_search, 40 by default) or its probed lists '
        '(ivfflat.probes), and returns fewer rows still under a filter. Enable the setting of your index type for the '
        'role the app logs in as or for the database, in a session that has first run SELECT '
        f"CAST('[0]' AS {vector_type}); (until a session has used the vector type, a role without superuser is "
        f'refused the setting), then reconnect: ALTER ROLE {role} SET hnsw.iterative_scan = relaxed_order; or ALTER '
        f'DATABASE {database} SET hnsw.iterative_scan = relaxed_order; (ivfflat.iterative_scan = relaxed_order '
        'for an IVFFlat index). The setting applies to every query of that role or database: under relaxed_order an '
        "index returns rows slightly out of distance order, so the app's own nearest-neighbour queries sort them "
        'again by the distance, as the library sorts its own.'
    )


def _pg_quoted(name: str) -> str:
    """``name`` as a PostgreSQL identifier in double quotes."""
    return '"' + name.replace('"', '""') + '"'


def _without_collation(stored: TypeEngine[object]) -> TypeEngine[object]:
    """The key column's stored type as an array of keys holds it: without a collation, which no array type takes. The
    column's collation still decides the comparison, as a value's default collation gives way to a column's."""
    if not isinstance(stored, String) or stored.collation is None:
        return stored
    element = stored.copy()
    element.collation = None
    return element


def _log_short(nearest: _Nearest, found: int, *, cause: Literal['short', 'capped'], drawn: int | None) -> None:
    """The WARNING ``datatables_nearest_rows_short`` of a draw kept with fewer than ``top_k`` rows: ``cause`` ``short``
    for an index's short answer (PRD-C21), ``capped`` for a draw of ``max_exact_rows`` child rows (PRD-D26), and under
    child vectors ``drawn``, the child rows drawn."""
    extra: dict[str, object] = {
        'vector_field': nearest.field,
        'max_exact_rows': nearest.exact_up_to,
        'top_k': nearest.top_k,
        'rows': found,
        'cause': cause,
    }
    if drawn is not None:
        extra['drawn'] = drawn
    log.warning('datatables_nearest_rows_short', extra=extra)


_NAN = sql_cast(literal_column("'NaN'"), DOUBLE_PRECISION)


def _own_draws(
    drawn: _Rows, distance: ColumnElement[float], declaration: VectorSearch
) -> tuple[Select[object], Select[object]]:
    """The exact draw and the one an index serves over the table's own vector column (PRD-C21, PRD-O10): the keys
    of the ``top_k`` rows nearest, from ``drawn``'s keys ``k`` and distances ``d``."""
    within = drawn.cte('dtb_nearest').prefix_with('MATERIALIZED')
    exact = select(within.c.k).where(within.c.d < _NAN).order_by(within.c.d, within.c.k).limit(declaration.top_k)
    served = drawn.order_by(distance).limit(declaration.top_k).subquery('dtb_nearest')
    # `+ 0`: the subquery is sorted by `d` as the index returned it, so `ORDER BY d, k` would only sort ties (an
    # incremental sort, measured on pgvector 1.0.0) and keep the index's rows out of distance order
    return exact, select(served.c.k).where(served.c.d < _NAN).order_by(served.c.d + 0, served.c.k)


def _child_draws(
    drawn: _Rows, distance: ColumnElement[float], declaration: VectorSearch
) -> tuple[Select[object], Select[object]]:
    """The exact draw and the one an index serves under child vectors (PRD-D26): ``drawn`` holds a row's key ``k``
    and distance ``d`` for each of its child rows. The exact draw groups every child row; the other groups the
    ``max_exact_rows`` child rows an index serves, each key beside the number of child rows it drew."""
    within = drawn.cte('dtb_nearest').prefix_with('MATERIALIZED')
    served = drawn.order_by(distance).limit(declaration.exact_up_to).cte('dtb_drawn').prefix_with('MATERIALIZED')
    taken = select(func.count()).select_from(served).scalar_subquery()
    return _nearest_rows(within, declaration.top_k), _nearest_rows(served, declaration.top_k).add_columns(taken)


def _nearest_rows(drawn: CTE, top_k: int) -> Select[object]:
    """The keys of the ``top_k`` rows whose nearest child row in ``drawn`` is nearest, a tie by the key (PRD-D26,
    PRD-O10). Each row's distance is the least of its child rows': at or below 10,000 child rows the grouping costs
    as ``DISTINCT ON`` does (decision 029), which SQLAlchemy 2.1 spells otherwise than 2.0."""
    best = (
        select(drawn.c.k, func.min(drawn.c.d).label('d'))
        .where(drawn.c.d < _NAN)
        .group_by(drawn.c.k)
        .subquery('dtb_best')
    )
    return select(best.c.k).order_by(best.c.d, best.c.k).limit(top_k)


def _check_child_vectors(child_vectors: object, vector_search: object, key: _Expr) -> ChildVectors | None:
    """``child_vectors``, a ``ChildVectors`` beside a ``vector_search`` whose child has its ``parent_key``, of the kind
    of the table's ``key``, or None (PRD-D26); its ``field`` is checked in the child by ``_check_vector_search``.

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


def _check_parent_key_kind(child_vectors: ChildVectors, key: _Expr) -> None:
    """Raises ``SchemaError`` when the child's ``parent_key`` holds another kind of key than the table's ``key`` (a text
    against a whole number), which the database would refuse at the first request with an error that carries the
    request's values (PRD-D26); a type of no kind of key is left to the database."""
    held = child_vectors.source.columns[child_vectors.parent_key].type
    kinds = {_key_kind(_impl(stored)) for stored in (held, key.type)}
    if None not in kinds and len(kinds) > 1:
        raise SchemaError(
            f"{child_vectors.source}.{child_vectors.parent_key} is declared {held}, and the table's key {key} is "
            f"declared {key.type}: the child's parent_key holds the key, so declare both of one kind."
        )


def _check_vector_search(vector_search: object, source: FromClause) -> VectorSearch | None:
    """``vector_search``, a ``VectorSearch`` whose field the source has, or None (PRD-D25).

    Raises:
        TypeError: it is neither.
        SchemaError: the source has no column of its field.
    """
    vector_search = vector_declaration(vector_search)
    if vector_search is None:
        return None
    if vector_search.field not in source.columns:
        raise SchemaError(
            f'{source} has no column {vector_search.field}, which vector_search names: name the vector column as the '
            'source names it.'
        )
    return vector_search


def _fresh() -> ColumnElement[bool]:
    """A condition that always holds, holding a number no other request's statement holds, rendered into the
    statement's text when it runs (``literal_execute``): the planner folds it away, and no statement that carries a
    query vector is ever executed twice with the same text. A driver that prepares a statement it sees again
    (asyncpg always, psycopg 3 from its sixth execution) would otherwise let PostgreSQL switch it to a generic plan
    after five custom ones, which never uses the HNSW index under a scope and parses the vector's text once per row:
    1,460 ms against 44 (MEASURED, #609, docs/databases.md). SQLAlchemy's compiled cache keeps one entry, as the
    number is a bind until the statement runs."""
    return bindparam('dtb_request', next(_REQUESTS), type_=BigInteger(), literal_execute=True) >= literal_column('0')


def _full_text_query(full_text_search: object, vector_search: VectorSearch | None) -> _TextQuery | None:
    """``full_text_search``'s query built over the bind parameter ``_QUERY_TEXT``, or None for none (PRD-F50). No
    message shows what the app's callable returned.

    Raises:
        TypeError: it is no ``FullTextSearch``, it is declared without ``vector_search``, or its ``query`` raises or
            returns no pair of SQL expressions.
    """
    if full_text_search is None:
        return None
    if not isinstance(full_text_search, FullTextSearch):
        raise TypeError(
            f'full_text_search must be a FullTextSearch, not {type(full_text_search).__name__}: pass '
            'FullTextSearch(query), query building (match condition, score) from the text.'
        )
    if vector_search is None:
        raise TypeError(
            'full_text_search is fused with the nearest rows of a query vector: build the table with vector_search too.'
        )
    try:
        built: object = full_text_search.query(bindparam(_QUERY_TEXT, type_=String()))
    except Exception as error:
        raise TypeError(
            f"full_text_search's query raised {type(error).__name__} when the table called it with a bind parameter "
            'in place of the text: build SQL expressions from it, such as func.websearch_to_tsquery(text).'
        ) from error
    return _text_pair(built)


def _text_pair(built: object) -> _TextQuery:
    """``built`` as a full-text query: a pair of SQL expressions, the match condition and the score."""
    kind = type(built).__name__
    pair: tuple[object, ...] = cast('tuple[object, ...]', built) if isinstance(built, tuple) else ()
    if len(pair) != 2 or not all(isinstance(each, ColumnElement) for each in pair):  # noqa: PLR2004  # a pair
        raise TypeError(
            f"full_text_search's query returned a {kind}, and it returns a pair of SQL expressions: "
            "(match condition, score), such as (tsv.op('@@')(query), func.ts_rank_cd(tsv, query))."
        )
    return cast('_TextQuery', pair)


def _uuid_key(place: int, value: object, wrong: str) -> uuid.UUID:
    """``value`` as the ``uuid.UUID`` it is or spells (any spelling ``uuid.UUID`` reads)."""
    if isinstance(value, uuid.UUID):
        return value
    if not isinstance(value, str):
        raise TypeError(wrong)
    try:
        return uuid.UUID(value)
    except ValueError:
        raise ValueError(
            f'ranked[{place}] is text that is no UUID, and the key column stores UUIDs: pass each key as '
            f'{_KEY_FORM["UUID"][1]}.'
        ) from None


def _check_whole_number(place: int, number: int | Decimal, stored: TypeEngine[object]) -> None:
    """``ValueError`` for a whole number outside the range the key column's declared type holds (an integer type's,
    ``_integer_range``, or a ``Numeric(p, 0)``'s ``p`` digits), or outside the signed 64 bits a ranked list takes
    (``_KEY_RANGE``), compared as numbers."""
    precision = cast('int | None', getattr(stored, 'precision', None))
    if _is_integer(stored):
        lowest, highest = _integer_range(stored)
        held, wider = f'{lowest} to {highest}', 'a BigInteger'
    elif precision is not None:
        highest = cast('int', 10**precision) - 1  # a precision is never negative
        lowest, held, wider = -highest, f'at most {precision} digits', 'with more digits'
    else:  # a Numeric(scale=0) declares no digits
        lowest = highest = None
        held = wider = ''
    if lowest is not None and highest is not None and not lowest <= number <= highest:
        raise ValueError(
            f'ranked[{place}] is a whole number outside the range the key column declares, {held}: leave it out, or '
            f'declare the column {wider} where it holds wider numbers.'
        )
    if not _KEY_RANGE[0] <= number <= _KEY_RANGE[1]:
        raise ValueError(
            f'ranked[{place}] is a whole number outside the signed 64 bits ranked takes, {_KEY_RANGE[0]} to '
            f'{_KEY_RANGE[1]}: leave it out.'
        )


def _text_key(place: int, value: object, wrong: str) -> str:
    """``value`` as the text it is: text every database binds, which encodes as UTF-8 (no lone surrogate) and holds no
    NUL, which PostgreSQL stores in no text."""
    if not isinstance(value, str):
        raise TypeError(wrong)
    try:
        _ = value.encode()
    except UnicodeEncodeError:
        bindable = False
    else:
        bindable = '\x00' not in value
    if not bindable:
        raise ValueError(
            f'ranked[{place}] is text every database cannot bind: pass each key as text that encodes as UTF-8 and '
            'holds no NUL character.'
        )
    return value


def _ranked_key(column: _Expr, dialect: Dialect, name: str = 'ranked') -> _RankedKey:
    """How a ranked list, or the nearest rows of a query vector (``name``, which the messages name), meets ``column``,
    the table's key, on ``dialect`` (``_RankedKey``).

    Raises:
        TypeError: the column stores no whole number, text or UUID (``_key_kind``), or a type of the app's own
            (``_check_library_type``), or its type is a decorator a list bound in the stored type would bypass
            (``_stored_key_type``).
    """
    stored, decorator = _stored_key_type(column, dialect, name)
    _check_library_type(stored, dialect, name)
    kind = _key_kind(stored)
    if kind is None:
        numeric = ' Declare a whole-number one as Integer, BigInteger or Numeric(p, 0).'
        raise TypeError(
            f"{name} needs a key column that stores whole numbers, text or UUIDs, and this table's "
            f'key stores {type(stored).__name__}: key the table by a column of one of those kinds.'
            f'{numeric if isinstance(stored, Numeric) and not isinstance(stored, Float) else ""}'
        )
    converter = decorator if decorator is not None and _overrides(decorator, 'process_bind_param') else None
    coerced = cast('_Expr', type_coerce(column, stored))
    return _RankedKey(coerced, cast('_Expr', type_coerce(column, NullType())), stored, kind, converter, dialect)


def _stored_key_type(
    column: _Expr, dialect: Dialect, name: str
) -> tuple[TypeEngine[object], TypeDecorator[object] | None]:
    """The type ``column`` stores on ``dialect``: its type there, a variant included, and for a ``TypeDecorator`` the
    type it loads there, its variant there included; and the decorator.

    Raises:
        TypeError: the decorator loads another decorator, or defines more of ``TypeDecorator``'s own than
            ``_DECORATOR_TAKES``.
    """
    declared = _as_variant(column, dialect).type
    if not isinstance(declared, TypeDecorator):
        return declared, None
    type_name = type(declared).__name__
    loaded = cast('TypeEngine[object]', declared.load_dialect_impl(dialect))
    stored = _as_variant(cast('_Expr', type_coerce(column, loaded)), dialect).type
    if isinstance(stored, TypeDecorator):
        raise TypeError(
            f'{name} needs a key column that stores whole numbers, text or UUIDs, and its type {type_name} is a '
            f'TypeDecorator over another, {type(stored).__name__}: key the table by a column of a plain type or of '
            'one TypeDecorator over it.'
        )
    own = sorted(
        attribute
        for attribute in vars(TypeDecorator)
        if not attribute.startswith('_') and attribute not in _DECORATOR_TAKES and _overrides(declared, attribute)
    )
    if own:
        raise TypeError(
            f'{name} needs a key column that stores whole numbers, text or UUIDs in a type whose keys bind and compare '
            f'as its rows do, and its type {type_name} defines {", ".join(own)}, which a list of keys bound in the '
            'type it stores would bypass: key the table by a column of a plain type, or of a TypeDecorator that '
            'converts in process_bind_param and process_result_value alone.'
        )
    return stored, declared


def _check_library_type(stored: TypeEngine[object], dialect: Dialect, name: str) -> None:
    """``TypeError`` for a stored type whose class SQLAlchemy or the dialect's own package does not define: a type of
    the app's own may convert a value as it binds or reads it, which a list bound and read in the stored type would
    bypass. A ``TypeDecorator`` over a type of SQLAlchemy's is no such type (``_stored_key_type``)."""
    module = type(stored).__module__
    if module.startswith('sqlalchemy.') or module.split('.')[0] == type(dialect).__module__.split('.')[0]:
        return
    raise TypeError(
        f'{name} needs a key column that stores whole numbers, text or UUIDs in a type of SQLAlchemy or of its '
        f"dialect, and this table's key stores "
        f'{type(stored).__name__} of {module}: declare the key column with the SQLAlchemy type it is stored as, or '
        'with a TypeDecorator over that type.'
    )


def _impl(declared: TypeEngine[object]) -> TypeEngine[object]:
    """The type ``declared`` stores: a ``TypeDecorator``'s own, else itself."""
    return cast('TypeEngine[object]', declared.impl_instance) if isinstance(declared, TypeDecorator) else declared


def _key_kind(stored: TypeEngine[object]) -> _KeyKind | None:
    """The kind of key a column of the type ``stored`` holds (PRD-F48), None for none: a ``Numeric`` holds whole
    numbers only with a scale of 0, or with none and a precision (SQL's ``NUMERIC(p)`` is ``NUMERIC(p, 0)``), and is
    decided first, as Oracle's ``NUMBER`` is an ``Integer`` too; a ``Float`` (a ``Numeric`` with a precision and no
    scale) holds fractions; an integer type holds keys where its range fits in 64 bits, signed or not
    (``_integer_range``: DuckDB's wider ones are bound by no driver alike); an ``Enum`` is a ``String`` of a few
    values, and no key."""
    if issubclass(type(stored), Integer | Numeric):  # a Float is a Numeric
        return 'whole number' if _holds_whole_keys(stored) else None
    if isinstance(stored, Uuid):
        return 'UUID'
    if isinstance(stored, String) and not isinstance(stored, Enum):
        return 'text'
    return None


def _holds_whole_keys(stored: TypeEngine[object]) -> bool:
    """Whether an integer or decimal type holds whole-number keys, as ``_key_kind`` says."""
    if isinstance(stored, Float):
        return False
    if issubclass(type(stored), Numeric):
        scale = cast('int | None', getattr(stored, 'scale', None))
        return scale == 0 or (scale is None and getattr(stored, 'precision', None) is not None)
    lowest, highest = _integer_range(stored)
    return lowest >= -(2**63) and highest <= 2**64 - 1


def _overrides(decorator: TypeDecorator[object], name: str) -> bool:
    """Whether the class of ``decorator`` gives ``name`` a definition of its own over ``TypeDecorator``'s."""
    return getattr_static(type(decorator), name) is not getattr_static(TypeDecorator, name)


def _whole(value: object) -> int:
    """A count read from a row of untyped values."""
    return int(cast('int', value))


def _escape_like(value: str, dialect: Dialect) -> str:
    """``value`` with LIKE's wildcards escaped by ``\\``: ``%``, ``_``, and ``[`` (a character class on SQL Server)
    except on Oracle, which refuses an escape before any character but ``%``, ``_`` and the escape (ORA-01424)."""
    escaped = value.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
    return escaped if dialect.name == 'oracle' else escaped.replace('[', '\\[')


def _schema_map(bind: Engine | Connection | AsyncConnection) -> str:
    """The ``schema_translate_map`` the statements run under, which SQLAlchemy applies when a statement runs, not when
    it is compiled, so the key holds it (PRD-C15)."""
    synced = _synced(bind)
    translated = cast('Mapping[object, object]', synced.get_execution_options().get('schema_translate_map') or {})
    # SQLAlchemy adds '_none' beside None to the map when it first runs under it: the map as the app wrote it
    written = {key: value for key, value in translated.items() if key != '_none' or None not in translated}
    return repr(sorted(map(repr, written.items()))) if written else ''


def _pool(bind: Engine | Connection | AsyncConnection) -> object:
    """The pool behind ``bind``, which an engine's copies made by ``execution_options()`` share: whose data a key is
    of when the app names no namespace (``cache_identity``)."""
    return _synced(bind).engine.pool


def _synced(bind: Engine | Connection | AsyncConnection) -> Engine | Connection:
    """The sync engine or connection of ``bind``; an async one wraps one."""
    return cast('Engine | Connection', getattr(bind, 'sync_connection', None) or getattr(bind, 'sync_engine', bind))


def _running(source: object) -> Engine | Connection | AsyncConnection | None:
    """A connection the caller passed, whose options the cache key reads: one with an ``engine`` and its execution
    options (``Connection``, or an ``AsyncConnection``, whose sync connection holds them); None for anything else,
    which then reads no cache."""
    synced = getattr(source, 'sync_connection', None) or source
    has_options = callable(getattr(synced, 'get_execution_options', None))
    return cast('Connection | AsyncConnection', source) if has_options and hasattr(source, 'engine') else None


def _bind(source: AsyncSource | SyncSource, table: FromClause) -> Engine | Connection | AsyncConnection:
    """The engine or connection behind a session for ``table`` (a session may bind each table to its own engine), or
    the connection itself."""
    get_bind = getattr(source, 'get_bind', None)  # a Session or an AsyncSession
    # A source without `get_bind` is one of the two connections; AsyncConnection is imported for the checker only, so
    # no isinstance can tell it
    return get_bind(clause=table) if get_bind else cast('Connection | AsyncConnection', source)


def _over(held: _Held) -> bool:
    """Whether the options cache holds the column's list as over the cap, so it is neither read nor counted."""
    return held[1] is not None and held[1].entries is None


def _dialect(source: AsyncSource | SyncSource, table: FromClause) -> Dialect:
    return _bind(source, table).dialect


def _note_untested(dialect: Dialect) -> None:
    """Log ``datatables_untested_backend`` the first time this process answers from a dialect and driver that is not
    a supported entry (PRD-A14). Two fetches that start together may both log it: no lock guards the set, as a repeated
    line costs less than a lock on every fetch."""
    key = (dialect.name, dialect.driver)
    if key in _untested_logged or supported('sqlalchemy', *key):
        return
    _untested_logged.add(key)
    log.warning(
        "datatables_untested_backend: the SQL dialect %r with the driver %r is not one the library's tests run. Where "
        'the library writes SQL for one engine, this one gets the generic form, which it may answer differently. The '
        'backends the library supports: https://github.com/hniedner/datatables-backend#backends',
        *key,
        extra={'dialect': dialect.name, 'driver': dialect.driver},
    )


def _check_source(source: object) -> FromClause:
    """``source``, a table, a join or a subquery (PRD-A7). A mapped class or a ``select()`` would raise SQLAlchemy's
    bare ``AttributeError`` at its first use, which names neither the argument nor the fix, so it is refused here."""
    if isinstance(source, FromClause):
        return source
    given = f'the class {source.__name__}' if isinstance(source, type) else type(source).__name__
    name = source.__name__ if isinstance(source, type) else 'Model'
    raise TypeError(
        f'source must be a table, a join or a subquery, not {given}: pass a mapped class as {name}.__table__ and a '
        'select() as select(...).subquery().'
    )


def _check_base_filter(base_filter: object) -> _Limit | None:
    """``base_filter``, a SQL expression (SQL text in ``text()`` too) or None. SQLAlchemy refuses plain text, a table
    or a ``select()`` only when a statement runs it, which is a user's request, so they are refused here."""
    if base_filter is None or isinstance(base_filter, SQLColumnExpression | TextClause):  # an ORM attribute too
        return cast('_Limit | None', base_filter)
    raise TypeError(
        f'base_filter must be a SQL expression, not {type(base_filter).__name__}: build it from the columns '
        "(people.c.active == True), or wrap SQL text in sqlalchemy.text('...')."
    )


def _check_columns(columns: Sequence[Column]) -> None:
    """Raise ``SchemaError`` for the first column, in order, that is an ``IndexColumn`` or has an empty or blank
    ``name`` or ``field``. One loop, so a table with two bad columns names the first column's mistake first."""
    for column in columns:
        if isinstance(column, IndexColumn):
            raise SchemaError(
                f'The column "{column.name}" is an IndexColumn, which declares an OpenSearch field, and a SQL '
                f'table ignores what it adds. Declare it as Column("{column.name}", ...) instead.'
            )
        check_name(column)  # before the missing-column check, which cannot say what an empty name is


def _tie_breakers_of(
    columns: Sequence[Column], source: FromClause, unique_key: str | Sequence[str] | None
) -> list[_Expr]:
    """The columns that end every order: the declared key's, which wins over the source's primary key, else the
    primary key itself, which must be unique for every row the source shows (PRD-D11)."""
    if unique_key is not None:
        return [source.columns[column.source] for column in declared_key(columns, unique_key)]
    if _key_is_not_unique(source):
        raise SchemaError(
            'The source has no primary key that is unique for every row it shows: it is a view, or a join or '
            'subquery with no primary key, or a subquery that does not select every primary-key column of each '
            'table it reads, or its rows come from a UNION. Declare one: '
            'SQLTable(..., unique_key="id") with the name of a declared column whose values are unique (a tuple '
            'of names for a key of several).'
        )
    return list(source.primary_key)


def _key_is_not_unique(source: FromClause) -> bool:
    """Whether the source's primary key cannot be trusted to tell its rows apart (PRD-D11): SQLAlchemy reports none,
    or a table under it has none, or it does not hold every primary-key column of each table it reads (``_row_sources``:
    an alias of a table its rows come from counts as a table of its own, a table-valued function or ``VALUES`` list as
    one without a key). A join is
    checked side by side, since its reduced key drops a column equal to one it joins on. Every table a subquery
    reads counts, also in a ``WHERE`` or a scalar subquery, so such a subquery is refused though its own key may be
    whole: declare ``unique_key`` there. A source whose rows come from a ``UNION`` (or another compound select) is
    refused too: SQLAlchemy reports the first branch's key for it, which another branch can repeat."""
    if _rows_from_a_union(source):
        return True
    if isinstance(source, Join):
        return _key_is_not_unique(source.left) or _key_is_not_unique(source.right)
    # `getattr` is typed `Any | None`
    primary_key = cast('Collection[_Expr] | None', getattr(source, 'primary_key', None))
    tables = _row_sources(source)
    if not primary_key or any(not table.primary_key for table in tables):
        return True
    return any(
        not any(column in kept.proxy_set for kept in primary_key) for table in tables for column in table.primary_key
    )


def _row_sources(source: FromClause) -> list[FromClause]:
    """Every table the source reads (``find_tables``, which reads an alias as its table), and on the path its rows come
    from each alias of a table as one of its own (a self-join's second side repeats the first side's rows, and its key
    is not the table's) and each table-valued function and ``VALUES`` list, which have no key. An alias that only
    filters, in a ``WHERE`` or a scalar subquery, is read as its table."""
    return [*find_tables(source), *_on_the_row_path(source)]


def _on_the_row_path(source: FromClause) -> list[FromClause]:
    """The aliases of tables, table-valued functions and ``VALUES`` lists the source's rows come from: the source
    itself, a side of a join, or a ``FROM`` of a subquery, CTE or alias under them (as ``_rows_from_a_union`` walks)."""
    if isinstance(source, Join):
        return [*_on_the_row_path(source.left), *_on_the_row_path(source.right)]
    if isinstance(source, Values) or (
        isinstance(source, Alias) and isinstance(source.element, TableClause | FunctionElement)
    ):
        return [source]
    element = getattr(source, 'element', None)
    if isinstance(element, FromClause):
        return _on_the_row_path(element)
    if isinstance(element, Select):
        return [found for inner in element.get_final_froms() for found in _on_the_row_path(inner)]
    return []


def _rows_from_a_union(source: FromClause) -> bool:
    """Whether a compound select is on the path the source's rows come from: the source itself, a subquery or CTE of
    one, a side of a join, or a ``FROM`` of a select under them. One in a ``WHERE`` or a scalar subquery filters or
    adds a value, and the tables it reads are judged as any subquery's are."""
    if isinstance(source, Join):
        return _rows_from_a_union(source.left) or _rows_from_a_union(source.right)
    element = getattr(source, 'element', None)  # a subquery, CTE or alias holds what it selects from
    if isinstance(element, CompoundSelect):
        return True
    if isinstance(element, FromClause):  # an alias of a subquery
        return _rows_from_a_union(element)
    return isinstance(element, Select) and any(_rows_from_a_union(inner) for inner in element.get_final_froms())


def _as_variant(column: _Expr, dialect: Dialect) -> _Expr:
    """The column as the type it has on ``dialect`` where ``with_variant`` gives it another there (a ``String`` that
    is PostgreSQL's ``INET``), which is what the database stores and compares; the SQL is the same. An integer whose
    variant is an integer takes the variant's range only where it holds the declared one: ``Integer().with_variant(
    BigInteger(), 'sqlite')`` is 64 bits there; ``BigInteger().with_variant(Integer(), 'sqlite')``, SQLAlchemy's
    recipe for a key SQLite autoincrements, stays 64 bits, and an unsigned type whose variant is signed (a database
    with no unsigned type) stays unsigned. SQLAlchemy keeps the variants in
    ``_variant_mapping`` (2.0 and 2.1), which no public name reads for one dialect."""
    variants = cast('Mapping[str, TypeEngine[object]]', getattr(column.type, '_variant_mapping', None) or {})
    variant = variants.get(dialect.name)
    if variant is None or (_is_integer(column.type) and _is_integer(variant) and not _within(column.type, variant)):
        return column
    return cast('_Expr', type_coerce(column, variant))


def _within(inner: TypeEngine[object], outer: TypeEngine[object]) -> bool:
    """Whether every number the integer type ``inner`` holds, ``outer`` holds too (``_integer_range``)."""
    (low, high), (lowest, highest) = _integer_range(inner), _integer_range(outer)
    return lowest <= low and high <= highest


def _stored_type(column: _Expr) -> TypeEngine[object]:
    """The type the column stores, seen through every ``TypeDecorator`` around it but an ``Interval``, which stores a
    date-time where the database has no interval type and is no date (PRD-D22)."""
    stored = column.type
    while isinstance(stored, TypeDecorator) and not isinstance(stored, Interval):
        stored = stored.impl_instance
    return stored


def _as_stored(column: _Expr) -> _Expr:
    """The column as its option list reads it: an ``Enum`` as the text it stores, which a selection is compared with
    (PRD-F47), not as the member SQLAlchemy makes of it, whose name need not be that text (``values_callable``). The
    SQL is the same."""
    return type_coerce(column, String()) if isinstance(_stored_type(column), Enum) else column


_CAST = ' to compare it as it is stored, or give the column (or its expression, by a cast) a {declared} type'
# What each kind of stored type is refused as: the type it fits, the declarations it refuses and the other fix.
_MISFITS: tuple[tuple[type | tuple[type, ...], ColumnType, frozenset[ColumnType], str], ...] = (
    (
        (Interval, INTERVAL),
        'string',
        frozenset({'number', 'date'}),
        ' (or leave the type unset), with searchable=False if a search on its text would mislead, or declare an '
        'expression that yields a number from it, such as its seconds, as number',
    ),
    (String, 'string', frozenset({'number', 'date', 'boolean'}), _CAST),
    ((Date, DateTime), 'date', frozenset({'number'}), _CAST),
    (
        Boolean,
        'boolean',
        frozenset({'number', 'date'}),
        ', which takes 1 and 0 too, or declare cast(column, Integer) a number',
    ),
    ((Integer, Numeric, Float), 'number', frozenset({'date'}), ', or declare an expression that yields a date'),
)


def _check_declared_types(columns: Sequence[Column], source: FromClause) -> None:
    """A declared type that does not fit the column's SQL type is the integrator's mistake (PRD-D22): a string
    column declared a number, a date or a boolean, a date column declared a number, a boolean column declared a
    number or a date, an interval column declared a number or a date, and a number column declared a date. Every
    other declaration, and a column whose type is none of these, is left to the database."""
    for column in columns:
        declared = column.type
        if declared is None:
            continue
        stored = _stored_type(source.columns[column.source])
        for kind, fits, misfits, fix in _MISFITS:
            if isinstance(stored, kind) and declared in misfits:
                raise SchemaError(
                    f'The column "{column.name}" is declared {declared} but its SQL type is {_name(stored)}, which the '
                    f'databases compare differently or refuse: declare it {fits}{fix.format(declared=declared)}.'
                )


def _name(sql_type: TypeEngine[object]) -> str:
    """The SQL type's name, as the integrator wrote it: an ``Interval`` compiles to ``DATETIME`` by default."""
    return 'INTERVAL' if isinstance(sql_type, Interval) else str(sql_type)


def _is_text(column: _Expr) -> bool:
    """Whether the column holds text: a string type, or one whose values read as ``str`` itself. A subclass of ``str``
    is no text type's (PostgreSQL's ``BIT`` reads as SQLAlchemy's ``BitString``, and compares with no text), and a
    ``TypeDecorator`` without ``python_type`` is not assumed to hold text."""
    return isinstance(column.type, String) or _python_type(column.type) is str


def _condition(node: Filter, column: _Expr, dialect: Dialect) -> ColumnElement[bool]:
    """One condition on its column: the kind of ``node`` picks the family of conditions that builds it. This match and
    each family of several kinds end in ``assert_never``, so a kind the plan gains and no arm handles is a type error,
    not a runtime miss.

    Raises:
        InvalidFilterError: a number of the condition is one the column cannot be compared with (``_number``).
    """
    match node:
        case Not() | Empty():
            return _wrapper_condition(node, column, dialect)
        case Contains() | Part():
            return _text_condition(node, column, dialect)
        case Equals() | OneOf():
            return _values_condition(node, column, dialect)
        case Range() | Days():
            return _range_condition(node, column, dialect)
        case _:  # pragma: no cover  # unreachable: the arms above name every kind (assert_never checks it)
            assert_never(node)


def _wrapper_condition(node: Not | Empty, column: _Expr, dialect: Dialect) -> ColumnElement[bool]:
    match node:
        case Not():
            negated = not_(_condition(node.node, column, dialect))
            # NULL is not equal to, does not contain and is not between anything, so it passes every negative
            # condition (PRD-F37), where SQL's own NOT would drop it. "Not empty" is the one it does not pass
            return negated if isinstance(node.node, Empty) else or_(negated, column.is_(None))
        case Empty():
            return _empty(column, node.type, dialect)
        case _:  # pragma: no cover  # unreachable, as in _condition
            assert_never(node)


def _text_condition(node: Contains | Part, column: _Expr, dialect: Dialect) -> ColumnElement[bool]:
    match node:
        case Contains():
            return _contains_condition(node, column, dialect)
        case Part():
            return _part_condition(node, column, dialect)
        case _:  # pragma: no cover  # unreachable, as in _condition
            assert_never(node)


def _values_condition(node: AnyEquals | AnyOneOf, column: _Expr, dialect: Dialect) -> ColumnElement[bool]:
    match node:
        case Equals():
            return _equals_condition(node, column, dialect)
        case OneOf():
            return _list_condition(node, column, dialect)
        case _:  # pragma: no cover  # unreachable, as in _condition
            assert_never(node)


def _contains_condition(node: Contains, column: _Expr, dialect: Dialect) -> ColumnElement[bool]:
    pattern = f'%{_escape_like(node.value, dialect)}%'
    sql_type = _stored_type(column)
    if isinstance(sql_type, Date | DateTime):
        return _day_text(_utc(column) if _aware(sql_type) else column).ilike(pattern, escape='\\')
    return _text(column).ilike(pattern, escape='\\')


def _part_condition(node: Part, column: _Expr, dialect: Dialect) -> ColumnElement[bool]:
    escaped = _escape_like(node.value, dialect)
    pattern = {'any': f'%{escaped}%', 'start': f'{escaped}%', 'end': f'%{escaped}'}[node.where]
    return _text(column).ilike(pattern, escape='\\')


def _equals_condition(node: AnyEquals, column: _Expr, dialect: Dialect) -> ColumnElement[bool]:
    if node.type == 'number':
        if _left_out(column, node.value):
            return false()
        return column == _number(column, node.value, node.column, dialect, listed=False)
    if node.type == 'boolean':
        return column == _boolean(column, node.value)
    # The value is folded by the database too: Python lowers letters that SQLite's lower() leaves alone
    if _folds(node.column, column):
        return _lower(column) == func.lower(node.value)
    compared, labels = _as_sent(node.column, column, dialect)
    sent = _typed(node.column, column, node.value, listed=False)
    return compared == sent if labels is None or node.value in labels else false()


def _list_condition(node: AnyOneOf, column: _Expr, dialect: Dialect) -> ColumnElement[bool]:
    values: Sequence[object]
    if node.type == 'number':
        values = [
            value if _left_out(column, value) else _number(column, value, node.column, dialect, listed=True)
            for value in node.values
        ]
    elif node.type == 'boolean':
        values = [_boolean(column, value) for value in node.values]
    else:
        values = node.values
    return _one_of(node, column, values, dialect)


def _range_condition(node: Range | Days, column: _Expr, dialect: Dialect) -> ColumnElement[bool]:
    match node:
        case Range():
            several = node.lower is not None and node.upper is not None  # the two values of a `between`
            lower, upper = _whole_bounds(node, column)
            return _between(
                column, lower, upper, lambda value: _number(column, value, node.column, dialect, listed=several)
            )
        case Days():
            return _days(column, node.start, node.end)
        case _:  # pragma: no cover  # unreachable, as in _condition
            assert_never(node)


def _whole_bounds(node: Range, column: _Expr) -> tuple[Bound | None, Bound | None]:
    """The bounds of a number range. On a plain integer column a bound with a fraction is the whole number next to it
    inside the range, which every database compares exactly: ``< 7.5`` is ``<= 7`` and ``> 7.5`` is ``>= 8``. A float
    of the fraction may equal a whole number (8.0000000000000000001 is 8.0), and SQL Server's driver refuses a decimal
    of more than 38 digits. A ``TypeDecorator`` over an integer may convert the number, so it keeps the fraction
    (``_integer``)."""
    if not _is_integer(column.type):
        return node.lower, node.upper
    return _inward(node.lower, math.ceil), _inward(node.upper, math.floor)


def _inward(bound: Bound | None, whole: Callable[[Decimal], int]) -> Bound | None:
    """``bound``, or the whole number ``whole`` rounds its fraction to, included."""
    if bound is None or not isinstance(bound.value, Decimal) or not _fraction(bound.value):
        return bound
    return Bound(whole(bound.value), True)


def _left_out(column: _Expr, value: object) -> bool:
    """Whether ``value`` is a number with a fraction on an integer column (also under a ``TypeDecorator``), which no
    row equals: ``=`` matches nothing and a list leaves it out. Sent, it would be rounded on the way: PostgreSQL's cast
    to INTEGER makes 31.4 31, and a float makes 8.0000000000000000001 8."""
    return _is_integer(_stored_type(column)) and isinstance(value, Decimal) and _fraction(value)


def _number(column: _Expr, value: int | Decimal, declared: Column, dialect: Dialect, *, listed: bool) -> _Compared:
    """``value`` as the column compares it, by the type the column stores (PRD-F25).

    An integer column has a range (as SQL Server's and PostgreSQL's integers have it): 16 bits for a ``SmallInteger``,
    64 for a ``BigInteger``, 32 for any other ``Integer``, from zero up where the type says it is unsigned (MySQL's). On
    SQL Server a ``Numeric`` column takes a number of at most 38 digits in all, before and after the decimal point (a
    fraction's trailing zeros not counted), whatever the column declares: its driver refuses a longer one (measured). A
    number outside the integer range or past the 38 digits is the user's mistake, as is one wider than DuckDB compares
    with the column (``_duckdb_decimal``) or one an Oracle ``NUMBER`` cannot hold (``_oracle_number``). No other
    database bounds a ``Numeric`` column here: ``< 1000`` on a ``Numeric(5, 2)`` is a fair question, and they answer
    it.

    A number goes as the column compares. To an exact ``Numeric`` column it goes as a ``Decimal`` with every digit
    written but a fraction's trailing zeros, when it has a point or an exponent or lies outside the signed 64-bit range
    that a driver sends a whole number in. A plain integer column never gets a fraction (``_whole_bounds``,
    ``_left_out``); a ``TypeDecorator`` over an integer gets a range bound with one as the nearest float. A whole number
    written with a point (``8.0``) goes to an integer column as that whole number.
    To any other column (a ``Float``, an expression without a type) it goes as the nearest float, which holds every
    number a request may carry (at most 255 characters, below 1.8e308).

    The reason names ``declared`` and the bounds, which are the column's, not the user's; ``listed`` says the value is
    one of several (a list, or the two of a ``between``), as for ``parse_number``."""
    sql_type = _stored_type(column)
    needed = filter_needs(declared, 'number', listed=listed)
    if _is_integer(sql_type):
        return _integer(column, value, needed, declared, dialect)
    if not (
        isinstance(sql_type, Numeric) and not isinstance(sql_type, Float)
    ):  # a Float is a Numeric in SQLAlchemy 2.0
        bound = float(value) if isinstance(value, Decimal) or not -(2**63) <= value < 2**63 else value
        return _oracle_number(bound, sql_type, needed, declared, dialect)
    value = _oracle_number(value, _stored_type(column), needed, declared, dialect)
    if dialect.name == 'duckdb' and not isinstance(column.type, TypeDecorator):  # a decorator converts what it gets
        return _duckdb_decimal(column, value, needed, declared)
    return _decimal(column, value, needed, declared, dialect)


def _oracle_number[N: int | float | Decimal](
    value: N, sql_type: TypeEngine[object], needed: str, declared: Column, dialect: Dialect
) -> N:
    """``value``, as it is bound. On Oracle a number a NUMBER cannot hold raises ``invalid_number``, as the user's
    mistake: python-oracledb would refuse to bind it (``DPY-4003``), a float too. A float has no more digits than a
    NUMBER holds, so only its size is read. On another database, and on a ``BINARY_DOUBLE`` or ``BINARY_FLOAT``
    column, which binds a float of its own type, any number a request may carry is bound."""
    if dialect.name != 'oracle' or isinstance(sql_type.dialect_impl(dialect), BINARY_DOUBLE | BINARY_FLOAT):
        return value
    exact = Decimal(repr(value)) if isinstance(value, float) else Decimal(value)  # a float as the driver writes it
    if abs(exact) >= _ORACLE_NUMBER_BELOW or (exact and abs(exact) < _ORACLE_NUMBER_FROM):
        raise mistake(
            'datatables_number_out_of_range',
            f'{needed} whose size is below 1e126 and, unless it is 0, at least 1e-130.',
            declared,
        )
    significant = ''.join(map(str, exact.as_tuple().digits)).strip('0')  # no Decimal.normalize: it rounds to 28
    if not isinstance(value, float) and len(significant) > _ORACLE_NUMBER_DIGITS:
        raise mistake(
            'datatables_number_out_of_range',
            f'{needed} of at most {_ORACLE_NUMBER_DIGITS} significant digits; shorten the number.',
            declared,
        )
    return value


def _integer(column: _Expr, value: int | Decimal, needed: str, declared: Column, dialect: Dialect) -> _Compared:
    """``value`` for an integer column: a whole number must lie in the column's range (``_number`` says how)."""
    # Only a bound of a range under a TypeDecorator has a fraction here (`_whole_bounds`, `_left_out`). It is bound
    # as a float of its own: as the decorator's type, psycopg 3 and asyncpg would cast it to the impl's INTEGER,
    # which rounds 7.5 to 8
    if _fraction(value):
        return literal(_oracle_number(float(value), _stored_type(column), needed, declared, dialect), Float())
    number = int(value)  # 8.0 is the whole number 8
    low, high = _integer_range(_stored_type(column))
    if not low <= number <= high:
        raise mistake('datatables_number_out_of_range', f'{needed} between {low} and {high}.', declared)
    return number


def _is_integer(sql_type: TypeEngine[object]) -> bool:
    """Whether a type holds whole numbers: an ``Integer`` that is no ``Numeric`` (Oracle's ``NUMBER`` is both, and
    holds fractions)."""
    return isinstance(sql_type, Integer) and not isinstance(sql_type, Numeric)


#: The bits, and whether they are unsigned, of the integer types a dialect names for itself, by class name: MySQL's
#: (whose ``unsigned`` flag decides the sign) and duckdb_engine's, which are plain ``Integer`` subclasses
_INTEGER_TYPES: dict[str, tuple[int, bool]] = {
    'TINYINT': (8, True),  # SQL Server's and Sybase's hold 0 to 255; MySQL's says itself whether it is unsigned
    'MEDIUMINT': (24, False),
    'TinyInteger': (8, False),
    'UTinyInteger': (8, True),
    'UInt8': (8, True),
    'USmallInteger': (16, True),
    'UInt16': (16, True),
    'UInteger': (32, True),
    'UInt32': (32, True),
    'UBigInteger': (64, True),
    'UInt64': (64, True),
    'HugeInteger': (128, False),
    'UHugeInteger': (128, True),
    'VarInt': (1024, False),  # DuckDB's has no range; this one holds every number a request may carry (255 digits)
}


def _integer_range(sql_type: TypeEngine[object]) -> tuple[int, int]:
    """The lowest and the highest number an integer type holds: by the dialect's own name where it has one
    (``_INTEGER_TYPES``), else 16 bits for a ``SmallInteger``, 64 for a ``BigInteger`` and 32 for any other
    ``Integer``; from zero up where the type is unsigned: by its own ``unsigned`` flag where it has one (MySQL's),
    else by the name."""
    default = 16 if isinstance(sql_type, SmallInteger) else 64 if isinstance(sql_type, BigInteger) else 32
    bits, unsigned = _INTEGER_TYPES.get(type(sql_type).__name__, (default, False))
    if getattr(sql_type, 'unsigned', unsigned):
        return 0, 2**bits - 1
    return -(2 ** (bits - 1)), 2 ** (bits - 1) - 1


def _fraction(value: int | Decimal) -> bool:
    """Whether ``value`` has a fraction, which no whole number equals."""
    return isinstance(value, Decimal) and value != value.to_integral_value()


def _decimal(
    column: _Expr, value: int | Decimal, needed: str, declared: Column, dialect: Dialect
) -> int | Decimal | _Expr:
    """``value`` for a column that compares exactly: an ``int`` within 64 bits as that ``int`` (the driver's own
    integer), any other number as a ``Decimal`` with every digit written but a fraction's trailing zeros. SQL Server
    refuses a number of more than 38 digits in all, which is the user's mistake here (``_number``)."""
    if isinstance(value, Decimal):
        value = without_trailing_zeros(value)
    if dialect.name == 'mssql' and _digits(value) > _MSSQL_DECIMAL_DIGITS:
        raise mistake(
            'datatables_number_out_of_range',
            f'{needed} with at most {_MSSQL_DECIMAL_DIGITS} digits in all, before and after the decimal point; '
            'shorten the number.',
            declared,
        )
    if isinstance(value, int) and -(2**63) <= value < 2**63:
        return value
    if isinstance(column.type, TypeDecorator):  # it converts what it is given, so the column's own type must see it
        return Decimal(value)
    # Bound as a scale-free NUMERIC: asyncpg would cast a Decimal compared with the column to the column's own
    # NUMERIC(p, s), and a number with more digits than that overflowed it
    return literal(Decimal(value), Numeric())


def _duckdb_decimal(column: _Expr, value: int | Decimal, needed: str, declared: Column) -> _Expr:
    """``value`` for a DuckDB ``DECIMAL`` column, as a cast of its text, so that no driver turns it into a float
    (duckdb-engine leaves SQLAlchemy's ``supports_native_decimal`` off, which binds a ``Decimal`` as one).

    DuckDB compares two decimals in one type that holds both, of at most 38 digits: the more digits before the point of
    the two and the more after it. A comparison that needs more fails the query (MEASURED, DuckDB 2.0.1), so such a
    number is the user's mistake here. A ``NUMERIC`` without a precision is DuckDB's ``DECIMAL(18, 3)``."""
    stored = _stored_type(column)
    precision: int | None = getattr(stored, 'precision', None)
    scale_of_column: int | None = getattr(stored, 'scale', None)
    column_scale = (scale_of_column or 0) if precision else 3
    column_whole = (precision or 18) - column_scale
    exact = without_trailing_zeros(Decimal(value))
    _, digits, exponent = exact.as_tuple()
    scale = max(-int(exponent), 0)
    whole = max(len(digits) + int(exponent), 0) if any(digits) else 0
    if max(whole, column_whole) + max(scale, column_scale) > _DUCKDB_DECIMAL_DIGITS:
        raise mistake(
            'datatables_number_out_of_range',
            f'{needed} of at most {_DUCKDB_DECIMAL_DIGITS} digits, where the column counts {column_whole} digits '
            f'before the decimal point and {column_scale} after it; shorten the number.',
            declared,
        )
    return sql_cast(literal(f'{exact:f}', String()), Numeric(max(whole + scale, 1), scale))


def _digits(value: int | Decimal) -> int:
    """The digits of ``value`` before and after the decimal point, as SQL Server's decimal counts them (at most 38),
    the zeros at the end of a whole number included."""
    if isinstance(value, int):
        return len(str(abs(value))) if value else 0
    _, digits, point = value.as_tuple()
    exponent = int(point)  # a finite number's
    return max(len(digits) + exponent, 0) + max(-exponent, 0)


def _boolean(column: _Expr, value: bool) -> bool | int:
    """``value`` as the column holds it: 1 or 0 for a number column declared boolean (a MySQL ``TINYINT(1)``), which
    PostgreSQL does not compare with a boolean."""
    return value if isinstance(_stored_type(column), Boolean) else int(value)


def _empty(column: _Expr, declared: ColumnType, dialect: Dialect) -> ColumnElement[bool]:
    """ "Empty" (PRD-F26): no value, and the empty string too where the column stores text, whatever type it is
    declared as. What it stores is its SQL type on this database, seen through every ``TypeDecorator`` around it:
    one may store another type on another database, as SQLAlchemy's GUID recipe does (a ``CHAR`` here, a ``UUID``
    on PostgreSQL). A string type holds text, and an ``Enum`` only when ``''`` is one of its values, since
    PostgreSQL refuses to compare a native enum with any other text. A column of another type (a ``Uuid``, a
    number, a date) is never compared with text. Only for an expression without a SQL type does the declaration
    decide. Oracle stores ``''`` as NULL, so there "empty" is NULL alone.

    The empty string is compared with what is stored, not sent through a ``TypeDecorator``, whose conversion is
    written for the values of its column and may refuse ``''``."""
    stored: TypeEngine[object] = column.type
    while isinstance(stored, TypeDecorator):
        stored = stored.load_dialect_impl(dialect)
    if isinstance(stored, Enum):
        holds_text = '' in stored.enums
    elif isinstance(stored, NullType):
        holds_text = declared == 'string'
    else:
        holds_text = isinstance(stored, String)
    if not holds_text or dialect.name == 'oracle':  # Oracle stores '' as no value, and `= ''` is never true there
        return column.is_(None)
    text = type_coerce(column, stored) if isinstance(column.type, TypeDecorator) else column
    return or_(column.is_(None), text == '')


def _between(
    column: _Expr, lower: Bound | None, upper: Bound | None, value: Callable[[int | Decimal], _Compared]
) -> ColumnElement[bool]:
    """The column lies between the bounds, each included or not as it says; one of them may be open. ``value``
    gives a bound's value as the column compares it."""
    parts: list[ColumnElement[bool]] = []
    if lower is not None:
        parts.append(column >= value(lower.value) if lower.included else column > value(lower.value))
    if upper is not None:
        parts.append(column <= value(upper.value) if upper.included else column < value(upper.value))
    return _all_of(column, parts)


def _all_of(column: _Expr, parts: list[ColumnElement[bool]]) -> ColumnElement[bool]:
    """Every one of a range's conditions on its ends; with both ends open (``<=`` the last day there is, PRD-F24)
    every row with a value."""
    if not parts:
        return column.is_not(None)
    return and_(*parts)  # one part compiles as that part alone


def _folds(declared: Column, column: _Expr) -> bool:
    """Whether an exact match on a string column ignores case: its own SQL type is a string type (``String`` and
    its family, an ``Enum`` among them) or one that holds no text and is compared as its text (``_NO_TEXT``), it is
    not declared ``fold_case=False``, and no hook transforms what is searched for. Otherwise the comparison is sent
    plain (``_as_sent``), and the column's collation decides (PRD-D21, PRD-F9).

    A column with a type of its own (a ``TypeDecorator``, SQLAlchemy's ``Uuid``) is never folded: such a type
    converts values and compares them in its own way, which a fold would bypass. Neither is an expression declared
    without a type, which the library cannot know to be text."""
    return declared.fold_case and declared.search_value is None and isinstance(column.type, (String, *_NO_TEXT))


#: The SQL types of a column that holds no text and has no conversion of its own: a number, a boolean, a date or a time,
#: a PostgreSQL ``INTERVAL`` (SQLAlchemy's ``Interval`` is a ``TypeDecorator``)
_NO_TEXT = (Integer, Numeric, Boolean, Date, DateTime, Time, INTERVAL)


#: The SQL types an exact match sends the value to as it is, as any text is one they can hold or a value they read:
#: text, an ``Enum``, a ``Uuid`` (whose value ``_typed`` reads), a ``TypeDecorator`` (which converts it itself) and an
#: expression without a type
_SENT_AS_IS = (String, Uuid, TypeDecorator, NullType)


#: An address as PostgreSQL's ``inet`` and ``cidr`` read it: digits, dots and colons, and a prefix length
_ADDRESS = re.compile(r'[0-9A-Fa-f:.]+(?:/[0-9]{1,3})?')


class _Addresses(Container[object]):
    """The values a PostgreSQL ``INET`` or ``CIDR`` column can match: an address as Python's ``ipaddress`` reads it
    (a network with no host bits set, for a ``CIDR``). PostgreSQL refuses any other text with an error, and the text of
    an address always carries its mask (``10.0.0.1/32``), so neither the text nor the column's own binder serves."""

    def __init__(self, network: bool) -> None:
        self._network: bool = network

    @override
    def __contains__(self, value: object) -> bool:
        if not _ADDRESS.fullmatch(str(value)):  # Python reads a netmask (`/255.0.0.0`) and a scope (`%eth0`) too
            return False
        try:
            _ = ipaddress.ip_network(str(value)) if self._network else ipaddress.ip_interface(str(value))
        except ValueError:
            return False
        return True


def _as_sent(declared: Column, column: _Expr, dialect: Dialect) -> tuple[_Expr, Container[object] | None]:
    """What a string column's exact match compares a value with, as sent, and the only values that can match, or
    None for any. A client's text never reaches a binder or a database that refuses it (#534).

    Only a type any text suits is sent the value as it is (``_SENT_AS_IS``), and a binary one its UTF-8 bytes
    (``_typed``). Any other column is compared as its text, as a search reads it: a number, a boolean or a date, which
    PostgreSQL refuses beside text, MySQL turns ``abc`` into 0 for, and SQL Server fails converting, and a type the
    library does not know, which may refuse text too (PostgreSQL's ``JSONB``, ``MONEY`` and ``BIT``, an ``ARRAY``):
    there a match is the column's text, and the database uses no index for it. A PostgreSQL ``INET`` or ``CIDR`` is
    compared as it is, with an address alone (``_Addresses``). PostgreSQL refuses to compare a native enum with any
    text that is none of its labels, and matches a label exactly, so only a label is sent there; elsewhere an
    ``Enum`` is text, and its collation decides (PRD-D21). A hook's result is sent as the hook returns it."""
    if declared.search_value is not None:
        return column, None
    sql_type: TypeEngine[object] = column.type
    name = type(sql_type).__name__
    if name in {'INET', 'CIDR'} and dialect.name == 'postgresql':
        return column, _Addresses(network=name == 'CIDR')
    if not isinstance(sql_type, _SENT_AS_IS) and not _binary(sql_type):
        return cast('_Expr', _text(column)), None
    if isinstance(sql_type, Enum) and bool(getattr(sql_type, 'native_enum', False)) and dialect.name == 'postgresql':
        return column, cast('Enum', sql_type).enums
    return column, None


def _binary(sql_type: TypeEngine[object]) -> bool:
    """Whether a type holds bytes, which an exact match sends the value's UTF-8 bytes (``_typed``)."""
    return _python_type(sql_type) is bytes and not isinstance(sql_type, TypeDecorator)


def _text(column: _Expr) -> ColumnElement[str]:
    """The column as text, for a search or a fold: itself when it holds text, else converted by a SQL ``CAST``. An
    ``Enum`` is cast too: PostgreSQL stores one as a type of its own, which has no text functions. A float column
    (``Float``, ``REAL``, ``DOUBLE``, also under a ``TypeDecorator``; a ``Numeric`` is none) is written by
    ``_number_text``, so that no database writes it with fewer digits than the table shows (PRD-F23)."""
    if _is_text(column) and not isinstance(column.type, Enum):
        return cast('ColumnElement[str]', column)  # its type's Python type is str or a subclass (`_is_text`)
    if isinstance(_stored_type(column), Float):
        return _number_text(column)
    return _cast_text(column)


def _lower(column: _Expr) -> _Expr:
    """The column in lower case, as the database folds it, so that a case-sensitive collation matches too."""
    return func.lower(_text(column))


def _days(column: _Expr, start: date | None, end: date | None) -> ColumnElement[bool]:
    """The column's day lies from ``start``, included, up to ``end``, not included, either of them open, whether it
    holds dates or datetimes: a datetime is compared with the midnight that begins the day, in UTC where the column
    carries a zone."""
    sql_type = _stored_type(column)

    def at(day: date) -> date | _DayStart:
        if not isinstance(sql_type, DateTime):
            return day
        midnight = datetime(day.year, day.month, day.day)
        aware = _aware(sql_type)
        bound = literal(midnight.replace(tzinfo=UTC) if aware else midnight, column.type)
        return _DayStart(_utc_midnight(bound) if aware else bound)

    parts: list[ColumnElement[bool]] = []
    if start is not None:
        parts.append(column >= at(start))
    if end is not None:
        parts.append(column < at(end))
    return _all_of(column, parts)


def _one_of(node: AnyOneOf, column: _Expr, values: Sequence[object], dialect: Dialect) -> ColumnElement[bool]:
    """A list of exact values (``values``: the node's, as the column compares them), and the rows without a value
    where the list holds an empty entry (PRD-F17, PRD-F20), which is never one of the values sent. On a date
    column the row's day is one of the list's days. A column whose SQL type is a ``Date`` holds a day and nothing
    else, so its days are one IN list. A column of any other type, a datetime or one only declared a date, may hold
    a time, so each entry gets the day's two bounds, as ``=`` gives it: two parameters each, which PRD-F38's
    bounds keep within every database's limit (PRD-C17)."""
    parts = _value_parts(node, column, values, dialect)
    if node.empty:
        parts.append(_empty(column, node.type, dialect))
    return or_(*parts)


def _value_parts(
    node: AnyOneOf, column: _Expr, values: Sequence[object], dialect: Dialect
) -> list[ColumnElement[bool]]:
    """The conditions of a list's values, none for a list of an empty entry alone."""
    if node.type == 'date' and not isinstance(_stored_type(column), Date):
        return [_days(column, *day_bounds(day)) for day in node.values]
    if node.type == 'number' and values:
        return [_numbers_in(node, column, values)]
    if values:
        return [_values_in(node, column, values, dialect)]
    return []


def _numbers_in(node: NumberOneOf, column: _Expr, values: Sequence[object]) -> ColumnElement[bool]:
    # Each number is typed as `=` types it, by the column's own rules for a value of its Python type.
    # SQLAlchemy would type a whole list by its first entry: `1, 18446744073709551616` made both an INTEGER on
    # PostgreSQL, and SQLite binds no Decimal. A fraction on an integer column is left out (`_left_out`)
    held = [value for raw, value in zip(node.values, values, strict=True) if not _left_out(column, raw)]
    return column.in_([_typed_number(column, value) for value in held]) if held else false()


def _typed_number(column: _Expr, value: object) -> object:
    """A number of an IN list typed as ``=`` types it, by the column's own rules for a value of its Python type: an
    IN list is typed by its first entry, and `1, 18446744073709551616` made both an INTEGER on PostgreSQL."""
    if isinstance(value, ClauseElement):
        return value
    return literal(value, column.type.coerce_compared_value(operators.eq, value))


def _values_in(node: AnyOneOf, column: _Expr, values: Sequence[object], dialect: Dialect) -> ColumnElement[bool]:
    if node.type != 'string':
        return column.in_(values)
    if _folds(node.column, column):
        return _lower(column).in_([func.lower(value) for value in values])
    compared, labels = _as_sent(node.column, column, dialect)
    held = [_typed(node.column, column, value, listed=True) for value in values if labels is None or value in labels]
    return compared.in_(held) if held else false()


def _python_type(sql_type: TypeEngine[object]) -> type | None:
    """The Python type a SQL type's values read as, or None where the type does not say."""
    try:
        return sql_type.python_type
    except NotImplementedError:
        return None


def _typed(declared: Column, column: _Expr, value: object, *, listed: bool) -> object:
    """``value`` of an exact match as a ``Uuid`` column's type takes it (#517): the ``uuid.UUID`` it reads as, or
    that UUID's text where the type takes text (``as_uuid=False``), so a UUID in any case and spelling Python's
    ``uuid`` reads is compared as the one UUID. Sent as text, it fails the query where the type stores 32 hex digits
    (SQLite, MySQL), and its case and dashes would decide the match. A value of any other column, and a hook's
    result, go as sent (PRD-D15).

    Raises:
        InvalidFilterError: the value is no UUID: no row holds it, and a database's own UUID type fails the query on
            it.
    """
    sql_type = column.type
    if declared.search_value is not None or not isinstance(value, str):
        return value
    if _binary(sql_type):
        return value.encode()
    if not isinstance(sql_type, Uuid):
        return value
    try:
        read = uuid.UUID(value)
    except ValueError:
        needed = filter_needs(declared, 'UUID', listed=listed)
        raise mistake('datatables_uuid_unreadable', f'{needed}, such as {_A_UUID}.', declared) from None
    return read if sql_type.as_uuid else str(read)


#: The UUID a refusal shows as an example: RFC 4122's own
_A_UUID = 'f81d4fae-7dec-11d0-a765-00a0c91e6bf6'


def _aware(sql_type: TypeEngine[object]) -> bool:
    """Whether a column of this type carries a time zone (PRD-F21): a ``DateTime(timezone=True)``, or SQL Server's
    own ``DATETIMEOFFSET``, which a reflected table has and which does not set that flag."""
    return isinstance(sql_type, DATETIMEOFFSET) or (
        isinstance(sql_type, DateTime) and bool(getattr(sql_type, 'timezone', False))
    )


class _utc(FunctionElement[datetime]):  # noqa: N801
    """A timezone-aware column as its UTC time, where the database would otherwise give its day in another zone
    (PRD-F42): PostgreSQL and DuckDB in the session's, SQL Server and Oracle in the offset the value was stored with.
    Elsewhere it is the column itself: SQLite and a MySQL ``DATETIME`` store no offset, and a MySQL ``TIMESTAMP`` is
    read through the session's ``time_zone``, which the app sets (PRD-F21)."""

    type: TypeEngine[datetime] = DateTime()
    inherit_cache: bool | None = True


@compiles(_utc)
def _utc_default(element: _utc, compiler: SQLCompiler, **kw: object) -> str:
    return compiler.process(element.clauses, **kw)


@compiles(_utc, 'postgresql')
@compiles(_utc, 'duckdb')
def _utc_postgresql(element: _utc, compiler: SQLCompiler, **kw: object) -> str:
    return f"({compiler.process(element.clauses, **kw)} AT TIME ZONE 'UTC')"


@compiles(_utc, 'oracle')
def _utc_oracle(element: _utc, compiler: SQLCompiler, **kw: object) -> str:
    """A ``TIMESTAMP WITH TIME ZONE`` in UTC. SQLAlchemy writes a ``DateTime(timezone=True)`` on Oracle as a ``DATE``,
    which stores no offset, so it is the column itself; an Oracle ``TIMESTAMP(timezone=True)`` stores one."""
    value = compiler.process(element.clauses, **kw)
    return f'SYS_EXTRACT_UTC({value})' if _zoned_on_oracle(element, compiler) else value


def _zoned_on_oracle(element: _utc | _utc_midnight, compiler: SQLCompiler) -> bool:
    """Whether the expression ``element`` wraps is an Oracle ``TIMESTAMP WITH TIME ZONE``, not the ``DATE`` that
    SQLAlchemy creates for a ``DateTime(timezone=True)``."""
    stored = _stored_type(element.clauses.clauses[0]).dialect_impl(compiler.dialect)
    return isinstance(stored, TIMESTAMP) and bool(stored.timezone)


@compiles(_utc, 'mssql')
def _utc_mssql(element: _utc, compiler: SQLCompiler, **kw: object) -> str:
    return f"SWITCHOFFSET({compiler.process(element.clauses, **kw)}, '+00:00')"


class _utc_midnight(FunctionElement[datetime]):  # noqa: N801
    """A UTC midnight that bounds a timezone-aware column's day (``_days``), bound as it is, as the column's type.
    python-oracledb writes an aware datetime's wall time without its offset, which Oracle then reads in the session's
    zone (MEASURED 2026-12-16, python-oracledb 26.2.0), so on Oracle a midnight for a ``TIMESTAMP WITH TIME ZONE`` is
    given UTC back. The ``DATE`` SQLAlchemy creates for a ``DateTime(timezone=True)`` there stores the UTC wall time
    (PRD-F21) and gets the midnight as it is."""

    type: TypeEngine[datetime] = DateTime(timezone=True)
    inherit_cache: bool | None = True


@compiles(_utc_midnight)
def _utc_midnight_default(element: _utc_midnight, compiler: SQLCompiler, **kw: object) -> str:
    return compiler.process(element.clauses, **kw)


@compiles(_utc_midnight, 'oracle')
def _utc_midnight_oracle(element: _utc_midnight, compiler: SQLCompiler, **kw: object) -> str:
    midnight = compiler.process(element.clauses, **kw)
    return f"FROM_TZ(CAST({midnight} AS TIMESTAMP), '+00:00')" if _zoned_on_oracle(element, compiler) else midnight


class _DayStart(FunctionElement[datetime]):
    """The midnight that bounds a datetime column's day (``_days``), bound as the column's type. SQLite holds a datetime
    as text, which SQLAlchemy writes as ``2024-03-05 00:00:00.000000``, Django, raw SQL and most other writers as
    ``2024-03-05 00:00:00``, and some as the bare day ``2024-03-05``; each sorts before the one before it. So on SQLite
    a bound in SQLAlchemy's default layout is cut to its day, which sorts at or before every spelling of that midnight
    and after every time of the day before. A bound in any other layout, a type's own ``storage_format`` among them, is
    left as it is (#494)."""

    type: TypeEngine[datetime] = DateTime()
    inherit_cache: bool | None = True


@compiles(_DayStart)
def _day_start_default(element: _DayStart, compiler: SQLCompiler, **kw: object) -> str:
    return compiler.process(element.clauses, **kw)


@compiles(_DayStart, 'sqlite')
def _day_start_sqlite(element: _DayStart, compiler: SQLCompiler, **kw: object) -> str:
    bound = compiler.process(element.clauses, **kw)
    return f"CASE WHEN substr({bound}, 11) = ' 00:00:00.000000' THEN substr({bound}, 1, 10) ELSE {bound} END"


class _day_text(FunctionElement[str]):  # noqa: N801
    """A date or datetime column as ``YYYY-MM-DD`` text, so a free-text search can match a day."""

    type: TypeEngine[str] = String()
    inherit_cache: bool | None = True


@compiles(_day_text)
def _day_text_default(element: _day_text, compiler: SQLCompiler, **kw: object) -> str:
    return f'CAST({compiler.process(element.clauses, **kw)} AS VARCHAR(10))'


@compiles(_day_text, 'sqlite')
def _day_text_sqlite(element: _day_text, compiler: SQLCompiler, **kw: object) -> str:
    """``date(x)``, which SQLite documents as ``strftime('%Y-%m-%d', x)``: no ``%`` in the SQL, which a driver or
    wrapper with ``%s`` placeholders would read as one (Django's query log formats it, #499)."""
    return f'date({compiler.process(element.clauses, **kw)})'


@compiles(_day_text, 'mssql')
def _day_text_mssql(element: _day_text, compiler: SQLCompiler, **kw: object) -> str:
    return f'CONVERT(VARCHAR(10), {compiler.process(element.clauses, **kw)}, 23)'


@compiles(_day_text, 'postgresql')
@compiles(_day_text, 'oracle')
def _day_text_postgresql(element: _day_text, compiler: SQLCompiler, **kw: object) -> str:
    return f"to_char({compiler.process(element.clauses, **kw)}, 'YYYY-MM-DD')"


@compiles(_day_text, 'duckdb')
def _day_text_duckdb(element: _day_text, compiler: SQLCompiler, **kw: object) -> str:
    """DuckDB's ``CAST(... AS VARCHAR(10))`` keeps a timestamp's time, as the length is not enforced (MEASURED,
    DuckDB 2.0.1); its day, as a date, is written ``YYYY-MM-DD``."""
    return f'CAST(CAST({compiler.process(element.clauses, **kw)} AS DATE) AS VARCHAR)'


@compiles(_day_text, 'mysql')
@compiles(_day_text, 'mariadb')
def _day_text_mysql(element: _day_text, compiler: SQLCompiler, **kw: object) -> str:
    """The first ten characters of the value's text, which MySQL and MariaDB write as ``YYYY-MM-DD ...`` for a date,
    a ``DATETIME`` and a ``TIMESTAMP`` (in the session's zone). No ``DATE_FORMAT``: its ``%`` is written ``%%`` for a
    driver with ``%s`` placeholders, and a driver with ``?`` ones sends it doubled, which reads as literal text."""
    return f'LEFT(CAST({compiler.process(element.clauses, **kw)} AS CHAR), 10)'


class _number_text(FunctionElement[str]):  # noqa: N801
    """A float column as text, so a free-text search can match the number as the table shows it (PRD-F23). The
    database's own cast, except on SQL Server, whose ``CAST`` keeps six digits (``1.23457e+006`` for 1234567), and on
    PostgreSQL, whose ``real`` text writes 1234567 as ``1.234567e+06``: either would lose the row to a search for the
    number shown. Not on a ``Numeric``, which every database writes whole."""

    type: TypeEngine[str] = String()
    inherit_cache: bool | None = True


@compiles(_number_text)
def _number_text_default(element: _number_text, compiler: SQLCompiler, **kw: object) -> str:
    return compiler.process(sql_cast(element.clauses.clauses[0], String), **kw)


class _cast_text(FunctionElement[str]):  # noqa: N801
    """A column that holds no text and no float, as text: the database's own ``CAST``, except on Oracle
    (``_oracle_text``)."""

    type: TypeEngine[str] = String()
    inherit_cache: bool | None = True


@compiles(_cast_text)
def _cast_text_default(element: _cast_text, compiler: SQLCompiler, **kw: object) -> str:
    return compiler.process(sql_cast(element.clauses.clauses[0], String), **kw)


#: The significant digits Oracle's text of a BINARY_DOUBLE and of a BINARY_FLOAT keeps (``_oracle_text``)
_ORACLE_FLOAT_DIGITS = {BINARY_DOUBLE: 15, BINARY_FLOAT: 7}


@compiles(_number_text, 'oracle')
@compiles(_cast_text, 'oracle')
def _oracle_text(element: _number_text | _cast_text, compiler: SQLCompiler, **kw: object) -> str:
    """Oracle's text of a value, by a fixed format: its ``CAST`` writes a date by the session's ``NLS_DATE_FORMAT``
    (``05-MAR-24``), a number without the zero before its point (``.7``) and a ``BINARY_DOUBLE`` with an exponent
    (``1.7E+001``), MEASURED on Oracle Database Free 23.26. A date is written ``YYYY-MM-DD``, a date-time
    ``YYYY-MM-DD HH24:MI:SS``. A number is written whole (``TM9``), with its leading zero; a ``BINARY_DOUBLE`` is
    rounded to 15 significant digits and a ``BINARY_FLOAT`` to 7 first, as Oracle has no shortest text of a binary
    float and its full one writes 0.7 as ``.69999999999999996``. Oracle's ``FLOAT``, ``REAL`` and ``DOUBLE PRECISION``
    are decimal numbers, written whole."""
    column = element.clauses.clauses[0]
    stored = _stored_type(column).dialect_impl(compiler.dialect)
    value = compiler.process(column, **kw)
    if isinstance(stored, DateTime):
        return f"TO_CHAR({value}, 'YYYY-MM-DD HH24:MI:SS')"
    if isinstance(stored, Date):
        return f"TO_CHAR({value}, 'YYYY-MM-DD')"
    if not isinstance(stored, Numeric | Float):  # a Float is no Numeric in SQLAlchemy 2.1
        return compiler.process(sql_cast(column, String), **kw)
    text = f"TO_CHAR({value}, 'TM9')"
    digits = next((kept for kind, kept in _ORACLE_FLOAT_DIGITS.items() if isinstance(stored, kind)), None)
    if digits is not None:
        # Rounded as a NUMBER, which a CASE would turn back into a binary float. NaN, infinity and a size a NUMBER
        # does not hold (the cast overflows, ORA-01426, or rounds to 0) have no NUMBER, and zero has no logarithm: they
        # keep Oracle's own text (`Nan`, `Inf`, `0`, `9.9999999999999997E+199`)
        rounded = f'ROUND(CAST({value} AS NUMBER), {digits - 1} - FLOOR(LOG(10, ABS({value}))))'
        special = f'{value} IS NAN OR {value} IS INFINITE OR {value} = 0 OR NOT ABS({value}) BETWEEN 1e-125 AND 1e125'
        text = f"CASE WHEN {special} THEN TO_CHAR({value}) ELSE TO_CHAR({rounded}, 'TM9') END"
    return f"REGEXP_REPLACE({text}, '^(-?)\\.', '\\10.')"


# A `real` of a million or more is written with an exponent (1.234567e+06), so it is widened to a double, whose text
# writes it whole. A smaller one keeps its own text: a double writes a `real` by its binary value (0.7 as
# 0.699999988079071). A double column's text is the same in both branches
@compiles(_number_text, 'postgresql')
def _number_text_postgresql(element: _number_text, compiler: SQLCompiler, **kw: object) -> str:
    number = element.clauses.clauses[0]
    widened = sql_cast(sql_cast(number, DOUBLE_PRECISION), String)
    return compiler.process(case((func.abs(number) < _EXPONENT_FROM, sql_cast(number, String)), else_=widened), **kw)


# FORMAT without a culture follows the session's language (Microsoft's documentation, not run here); with 'de-DE' it
# writes a comma, and it refuses 'invariant' (measured, docs/decisions/006)
@compiles(_number_text, 'mssql')
def _number_text_mssql(element: _number_text, compiler: SQLCompiler, **kw: object) -> str:
    return f"FORMAT({compiler.process(element.clauses, **kw)}, 'R', 'en-US')"
