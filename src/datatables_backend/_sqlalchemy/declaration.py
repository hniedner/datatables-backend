"""What the constructor refuses: the source, the base filter, the columns and their declared types, the key, and the
declarations of a search by meaning (PRD-A7, PRD-D11, PRD-D22, PRD-D25, PRD-F50)."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING
from typing import cast

from sqlalchemy import Alias
from sqlalchemy import Boolean
from sqlalchemy import Date
from sqlalchemy import DateTime
from sqlalchemy import Float
from sqlalchemy import Integer
from sqlalchemy import Interval
from sqlalchemy import Join
from sqlalchemy import Numeric
from sqlalchemy import SQLColumnExpression
from sqlalchemy import String
from sqlalchemy import TableClause
from sqlalchemy import Values
from sqlalchemy import bindparam
from sqlalchemy.dialects.postgresql import INTERVAL
from sqlalchemy.sql import FromClause
from sqlalchemy.sql import Select
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.sql.elements import TextClause
from sqlalchemy.sql.expression import CompoundSelect
from sqlalchemy.sql.expression import FunctionElement
from sqlalchemy.sql.util import find_tables

from .._meaning import full_text_declaration
from .._meaning import vector_declaration
from .._plan import check_name
from .._plan import declared_key
from .._plan import one_backend
from ..protocol import SchemaError
from .shared_names import QUERY_TEXT
from .stored import Expr
from .stored import sql_type_name
from .stored import stored_type

if TYPE_CHECKING:
    from collections.abc import Collection

    from sqlalchemy.types import TypeEngine

    from ..columns import Column
    from ..columns import ColumnType
    from ..columns import VectorSearch
    from .vector import TextQuery

#: A base filter or a scope: an expression (a mapped class's attribute too), or SQL text in ``text()``, which
#: SQLAlchemy reads as a condition
type Limit = SQLColumnExpression[bool] | TextClause


def checked_vector_search(vector_search: object, source: FromClause) -> VectorSearch | None:
    """``vector_search``, a ``VectorSearch`` whose field the source has, or None (PRD-D25).

    Raises:
        TypeError: it is neither.
        ValueError: it sets ``candidates``, which only a search engine takes.
        SchemaError: the source has no column of its field.
    """
    vector_search = vector_declaration(vector_search)
    if vector_search is None:
        return None
    if vector_search.candidates is not None:
        raise ValueError(
            f'vector_search sets candidates to {vector_search.candidates}, the neighbours a search engine is asked '
            'for, which no SQL database takes: remove candidates.'
        )
    if vector_search.field not in source.columns:
        raise SchemaError(
            f'{source} has no column {vector_search.field}, which vector_search names: name the vector column as the '
            'source names it.'
        )
    return vector_search


def full_text_query(full_text_search: object, vector_search: VectorSearch | None) -> TextQuery | None:
    """``full_text_search``'s query built over the bind parameter ``QUERY_TEXT``, or None for none (PRD-F50). No
    message shows what the app's callable returned.

    Raises:
        TypeError: it is no ``FullTextSearch``, or its ``query`` raises or returns no pair of SQL expressions.
        ValueError: its ``top_k`` is other than ``vector_search``'s.
    """
    full_text_search = full_text_declaration(full_text_search, vector_search, '(match condition, score) from the text.')
    if full_text_search is None:
        return None
    try:
        built: object = full_text_search.query(bindparam(QUERY_TEXT, type_=String()))
    except Exception as error:
        raise TypeError(
            f"full_text_search's query raised {type(error).__name__} when the table called it with a bind parameter "
            "in place of the text: build SQL expressions from it, such as func.to_tsvector('english', text)."
        ) from error
    return _text_pair(built)


def _text_pair(built: object) -> TextQuery:
    """``built`` as a full-text query: a pair of SQL expressions, the match condition and the score."""
    kind = type(built).__name__
    pair: tuple[object, ...] = cast('tuple[object, ...]', built) if isinstance(built, tuple) else ()
    if len(pair) != 2 or not all(isinstance(each, ColumnElement) for each in pair):  # noqa: PLR2004  # a pair
        raise TypeError(
            f"full_text_search's query returned a {kind}, and it returns a pair of SQL expressions: "
            "(match condition, score), such as (tsv.op('@@')(words), func.ts_rank(tsv, words))."
        )
    return cast('TextQuery', pair)


def check_source(source: object) -> FromClause:
    """``source``, a table, a join or a subquery (PRD-A7). A mapped class or a ``select()`` would raise SQLAlchemy's
    bare ``AttributeError`` at its first use, which names neither the argument nor the fix, so it is refused here."""
    if isinstance(source, FromClause):
        return source
    given = f'the class {source.__name__}' if isinstance(source, type) else type(source).__name__
    name = source.__name__ if isinstance(source, type) else 'Model'
    raise TypeError(
        f'source must be a table, a join or a subquery, not {given}: pass a mapped class as select({name}).subquery() '
        f'and a select() as select(...).subquery(). {name}.__table__ also holds the rows of other classes that share '
        'the table (single-table inheritance) and those that a with_loader_criteria() of the session leaves out.'
    )


def check_base_filter(base_filter: object) -> Limit | None:
    """``base_filter``, a SQL expression (SQL text in ``text()`` too) or None. SQLAlchemy refuses plain text, a table
    or a ``select()`` only when a statement runs it, which is a user's request, so they are refused here; ``True`` by
    ``check_limit``, as a scope."""
    if (
        base_filter is None or base_filter is True or isinstance(base_filter, SQLColumnExpression | TextClause)
    ):  # an ORM attribute too
        return cast('Limit | None', base_filter)
    raise TypeError(
        f'base_filter must be a SQL expression, not {type(base_filter).__name__}: build it from the columns '
        '(people.c.active == True), read a select() by column.in_(select(...)), or wrap SQL text in '
        "sqlalchemy.text('...')."
    )


def check_columns(columns: Sequence[Column]) -> None:
    """Raise ``SchemaError`` for the first column, in order, that declares what another backend reads (an
    ``IndexColumn``) or has an empty or blank ``name`` or ``field``. One loop, so a table with two bad columns names the
    first column's mistake first."""
    for column in columns:
        if (described := one_backend(column)) is not None:
            raise SchemaError(
                f'The column "{column.name}" is {described}, and a SQL table ignores what it adds. Declare it as '
                f'Column("{column.name}", ...) instead.'
            )
        check_name(column)  # before the missing-column check, which cannot say what an empty name is


def tie_breakers_of(
    columns: Sequence[Column], source: FromClause, unique_key: str | Sequence[str] | None
) -> list[Expr]:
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
    refused too: SQLAlchemy reports the first branch's key for it, which another branch can repeat. A join's own
    union check is its sides'."""
    if isinstance(source, Join):
        return _key_is_not_unique(source.left) or _key_is_not_unique(source.right)
    return _rows_from_a_union(source) or _key_misses_a_table(source)


def _key_misses_a_table(source: FromClause) -> bool:
    """Whether the primary key of a source that is no join is none, or misses a table it reads (``_row_sources``)."""
    # `getattr` is typed `Any | None`
    primary_key = cast('Collection[Expr] | None', getattr(source, 'primary_key', None))
    if not primary_key or not all(_holds_the_key_of(table, primary_key) for table in _row_sources(source)):
        return True
    path = _on_the_row_path(source)
    return not all(_holds_the_key_of(table, _apart_from_aliases(table, path, primary_key)) for table in path)


def _apart_from_aliases(table: FromClause, path: Sequence[FromClause], primary_key: Collection[Expr]) -> list[Expr]:
    """The columns of ``primary_key`` that come from none of ``table``'s aliases on the ``path`` of the rows. SQLAlchemy
    derives an alias's column from the table's, so in a self-join the key of the second side would pass for the
    first's."""
    aliases = [each for each in path if getattr(each, 'element', None) is table]
    return [kept for kept in primary_key if not _comes_from(kept, aliases)]


def _comes_from(column: Expr, tables: Sequence[FromClause]) -> bool:
    """Whether ``column`` is a primary-key column of one of ``tables``, or derived from one."""
    return any(not column.proxy_set.isdisjoint(table.primary_key) for table in tables)


def _holds_the_key_of(table: FromClause, primary_key: Collection[Expr]) -> bool:
    """Whether ``table`` has a primary key, and ``primary_key`` holds each of its columns."""
    return bool(table.primary_key) and all(
        any(column in kept.proxy_set for kept in primary_key) for column in table.primary_key
    )


def _row_sources(source: FromClause) -> list[FromClause]:
    """Every table the source reads (``find_tables``, which reads an alias as its table), and on the path its rows come
    from each table and each alias of one as one of its own (a self-join's second side repeats the first side's rows,
    and its key is not the table's) and each table-valued function and ``VALUES`` list, which have no key. An alias
    that only filters, in a ``WHERE`` or a scalar subquery, is read as its table."""
    return [*find_tables(source), *_on_the_row_path(source)]


def _on_the_row_path(source: FromClause) -> list[FromClause]:
    """The tables, their aliases, table-valued functions and ``VALUES`` lists the source's rows come from: the source
    itself, a side of a join, or a ``FROM`` of a subquery, CTE or alias under them (``_rows_from``)."""
    if isinstance(source, Values | TableClause) or (
        isinstance(source, Alias) and isinstance(source.element, TableClause | FunctionElement)
    ):
        return [source]
    found: list[FromClause] = []
    for inner in _rows_from(source):
        found += _on_the_row_path(inner)
    return found


def _rows_from_a_union(source: FromClause) -> bool:
    """Whether a compound select is on the path the source's rows come from: the source itself, a subquery or CTE of
    one, a side of a join, or a ``FROM`` of a select under them (``_rows_from``). One in a ``WHERE`` or a scalar
    subquery filters or adds a value, and the tables it reads are judged as any subquery's are."""
    if isinstance(getattr(source, 'element', None), CompoundSelect):
        return True
    for inner in _rows_from(source):  # noqa: SIM110  # any() of a generator spends a frame more on each level
        if _rows_from_a_union(inner):
            return True
    return False


def _rows_from(source: FromClause) -> Sequence[FromClause]:
    """What the source's rows come from, one step down: a join's two sides, what a subquery, CTE or alias selects
    from (an alias of a subquery), or the ``FROM`` of the select it holds; nothing for a table."""
    if isinstance(source, Join):
        return source.left, source.right
    element = getattr(source, 'element', None)  # a subquery, CTE or alias holds what it selects from
    if isinstance(element, FromClause):
        return (element,)
    return element.get_final_froms() if isinstance(element, Select) else ()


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


def check_declared_types(columns: Sequence[Column], source: FromClause) -> None:
    """A declared type that does not fit the column's SQL type is the integrator's mistake (PRD-D22): a string
    column declared a number, a date or a boolean, a date column declared a number, a boolean column declared a
    number or a date, an interval column declared a number or a date, and a number column declared a date. Every
    other declaration, and a column whose type is none of these, is left to the database."""
    for column in columns:
        declared = column.type
        if declared is None:
            continue
        stored = stored_type(source.columns[column.source])
        misfit = _misfit(stored, declared)
        if misfit is not None:
            fits, fix = misfit
            raise SchemaError(
                f'The column "{column.name}" is declared {declared} but its SQL type is '
                f'{sql_type_name(stored)}, which the databases compare differently or refuse: declare it '
                f'{fits}{fix.format(declared=declared)}.'
            )


def _misfit(stored: TypeEngine[object], declared: ColumnType) -> tuple[ColumnType, str] | None:
    """The type the first of ``_MISFITS`` that refuses ``declared`` on ``stored`` says it fits, and its other fix; None
    where none refuses it."""
    return next(
        ((fits, fix) for kind, fits, misfits, fix in _MISFITS if isinstance(stored, kind) and declared in misfits), None
    )
