"""What a table's source does to its rows before the library filters any (PRD-C21, #704): whether it can leave rows out
itself, and the stored table a probe of the nearest rows can read without that filter."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING
from typing import cast

from sqlalchemy import CTE
from sqlalchemy import Alias
from sqlalchemy import Join
from sqlalchemy import Label
from sqlalchemy import Select
from sqlalchemy import Subquery
from sqlalchemy import TableClause
from sqlalchemy import select

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.sql import FromClause

    from .stored import Expr
    from .stored import RowsSelect

#: What a probe reads (PRD-C21): the source's column that a probed row is found again by, and the stored table's
#: columns of that value and of the vector
type Probed = tuple[Expr, Expr, Expr]


@dataclass(frozen=True)
class Origin:
    """What the maker of a source's SQL text says of it, as no one can read it from the text (Django's SQL of a
    QuerySet, ``_django.source``)."""

    #: Whether the SQL can leave out rows
    filtered: bool
    #: The name of the source's column that a probed row is found again by, and the stored table's columns of that value
    #: and of the vector; None where no table holds both
    stored: tuple[str, Expr, Expr] | None = None


def seen_inside(
    source: FromClause, key: Expr, field: str, child: tuple[FromClause, str] | None
) -> tuple[bool, Probed | None]:
    """Whether a table's ``source``, or under child vectors ``child``, the child's source and its ``parent_key``, can
    leave out rows itself (``_filters``), and what a probe of the vector column ``field`` reads (``_probed``): under
    child vectors the child rows by their ``parent_key``, which the table's ``key`` finds; None beside a child that
    leaves rows out, as a parent's key does not tell which of its child rows it keeps."""
    if child is None:
        vectors = source.columns[field]
        return _filters(source, vectors), _probed(source, key, vectors)
    children, parent_key = child
    vectors = children.columns[field]
    if _filters(children, vectors):
        return True, None
    stored = _probed(children, children.columns[parent_key], vectors)
    return _filters(source, key), None if stored is None else (key, *stored[1:])


def _filters(source: FromClause, held: Expr) -> bool:
    """Whether ``source`` can leave out rows of the table that holds its column ``held``: a condition, a join, a
    ``LIMIT`` or anything else in its select; not a ``Table`` (whose name may be a database view's, which shows
    nothing), an outer join from ``held``'s side, or a select of columns alone. A source of a shape not named here
    can."""
    if _is_table(source):
        return False
    if isinstance(source, Join):
        return _join_filters(source, held)
    return not isinstance(source, Subquery | CTE) or _select_filters(source, held)


def _is_table(source: object) -> bool:
    """Whether ``source`` is a table or an alias of one."""
    named = cast('object', source.element) if isinstance(source, Alias) else source
    return isinstance(named, TableClause)


def _join_filters(source: Join, held: Expr) -> bool:
    """``_filters`` for a join: an outer one keeps every row of its left side."""
    from_left = source.isouter and source.left.c.contains_column(held)
    return not from_left or _filters(source.left, held)


def _select_filters(source: Subquery | CTE, held: Expr) -> bool:
    """``_filters`` for a subquery: what its maker says of a text (``Origin``), else its select read."""
    origin = _origin(source)
    if origin is not None:
        return origin.filtered
    inner = _selected(source.element, held)
    if inner is None:
        return True
    select_of = cast('RowsSelect', source.element)
    froms = select_of.get_final_froms()
    return not _of_columns_alone(select_of, froms) or _filters(froms[0], inner)


def _of_columns_alone(element: RowsSelect, froms: Sequence[FromClause]) -> bool:
    """Whether ``element`` is a select of columns from one source and nothing more: SQLAlchemy compares it with one
    built so, so that whatever else a select can hold (a condition, a grouping, a limit) tells the two apart."""
    columns = list(element.selected_columns)
    bare = cast('RowsSelect', select(*columns))
    written = cast('RowsSelect', element.with_only_columns(*columns))
    return len(froms) == 1 and any(written.compare(each) for each in (bare, bare.select_from(froms[0])))


def _probed(source: FromClause, key: Expr, vectors: Expr) -> Probed | None:
    """What a probe reads to find the rows of ``source`` nearest to a query vector without the filters inside it
    (``Probed``): what the maker of its text says (``Origin``), else the columns ``source``'s ``key`` and ``vectors``
    are (``_stored``); None where there is none."""
    origin = _origin(source)
    if origin is None:
        pair = _stored(key, vectors)
        return None if pair is None else (key, *pair)
    if origin.stored is None:
        return None
    name, stored_key, stored_vectors = origin.stored
    return source.columns[name], stored_key, stored_vectors


def _stored(key: Expr | None, vectors: Expr | None) -> tuple[Expr, Expr] | None:
    """The columns of one stored table that ``key`` and ``vectors`` are, followed through joins and selects while both
    come from one place, None where they do not or are computed: two aliases of one table are two places here, as a
    row's key and its vector must be of one row."""
    table = _held_by(key)
    if table is None or _held_by(vectors) is not table:
        return None
    key, vectors = cast('Expr', key), cast('Expr', vectors)  # each has a table, so neither is None
    if _is_table(table):
        return key, vectors
    element = cast('object', getattr(table, 'element', None))
    return _stored(_selected(element, key), _selected(element, vectors))


def _held_by(column: Expr | None) -> object:
    """The table, alias or subquery that holds ``column``, None for an expression."""
    return cast('object', getattr(column, 'table', None))


def _selected(element: object, column: Expr) -> Expr | None:
    """What a select selects as the subquery's ``column``, without its label; None for anything but a select."""
    if not isinstance(element, Select):
        return None
    named = cast('str', column.key)
    inner = cast('Expr | None', cast('RowsSelect', element).selected_columns.get(named))
    return inner.element if isinstance(inner, Label) else inner


def _origin(source: FromClause) -> Origin | None:
    """What the maker of the SQL text ``source`` is a subquery of says of it, None for any other source, an app's own
    text included."""
    text = getattr(source.element, 'element', None) if isinstance(source, Subquery) else None
    origin = cast('object', getattr(text, 'origin', None))
    return origin if isinstance(origin, Origin) else None
