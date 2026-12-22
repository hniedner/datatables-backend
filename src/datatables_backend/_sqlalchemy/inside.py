"""What a table's source does to its rows before the library filters any (PRD-C21, #704): whether it can leave rows out
itself, and the stored table a probe of the nearest rows can read without that filter."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING
from typing import cast

from sqlalchemy import Alias
from sqlalchemy import Label
from sqlalchemy import PrimaryKeyConstraint
from sqlalchemy import Select
from sqlalchemy import Subquery
from sqlalchemy import Table
from sqlalchemy import UniqueConstraint

if TYPE_CHECKING:
    from sqlalchemy import Constraint
    from sqlalchemy import Index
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
    #: The name of the source's column that a probed row is found again by, and the stored table's columns of that
    #: value, unique there, and of the vector; None where no table holds both
    stored: tuple[str, Expr, Expr] | None = None


def seen_inside(
    source: FromClause, key: Expr, field: str, child: tuple[FromClause, str] | None
) -> tuple[bool, Probed | None]:
    """Whether a table's ``source``, or under child vectors ``child``, the child's source and its ``parent_key``, can
    leave out rows itself (``_filters``), and what a probe of the vector column ``field`` reads (``_probed``): under
    child vectors the child rows by their ``parent_key``, which the table's ``key`` finds, any number a key, as they are
    grouped; None beside a child that leaves rows out, as a parent's key does not tell which of its child rows it
    keeps."""
    if child is None:
        return _filters(source), _found_by_one(_probed(source, key, source.columns[field]))
    children, parent_key = child
    if _filters(children):
        return True, None
    stored = _probed(children, children.columns[parent_key], children.columns[field])
    return _filters(source), None if stored is None else (key, *stored[1:])


def _found_by_one(probed: Probed | None) -> Probed | None:
    """``probed`` where its stored key is one row's alone (``_unique``), else None."""
    return probed if probed is not None and _unique(probed[1]) else None


def _filters(source: FromClause) -> bool:
    """Whether ``source`` can leave out rows: anything but a ``Table`` (whose name may be a database view's, which shows
    nothing), an alias of one, or a text whose maker says it leaves out none. A select that shows no condition can get
    one when it is compiled (single-table inheritance), and a join's can be in its data."""
    if _table_of(source) is not None:
        return False
    origin = _origin(source)
    return origin is None or origin.filtered


def _table_of(source: object) -> Table | None:
    """The ``Table`` that ``source`` is or is an alias of, else None."""
    named = cast('object', source.element) if isinstance(source, Alias) else source
    return named if isinstance(named, Table) else None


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
    row's key and its vector must be of one row. They are the ``Table``'s own columns, as a mapped class's would bring
    the class's conditions into the probe."""
    held_by = _held_by(key)
    if held_by is None or _held_by(vectors) is not held_by:
        return None
    key, vectors = cast('Expr', key), cast('Expr', vectors)  # each has a table, so neither is None
    table = _table_of(held_by)
    if table is not None:
        return table.columns[_name(key)], table.columns[_name(vectors)]
    element = cast('object', getattr(held_by, 'element', None))
    return _stored(_selected(element, key), _selected(element, vectors))


def _unique(key: Expr) -> bool:
    """Whether the stored column ``key`` alone tells one row of its table from every other, as SQLAlchemy knows it: its
    primary key, a unique constraint or a unique index of no part of the rows. A probe finds a row again by its key, so
    under any other key a row could take the distance of another one that shares it."""
    table = cast('Table', _held_by(key))  # `_stored` and `Origin` give a table's own column
    alone = [*map(_constrained, table.constraints), *map(_indexed, table.indexes)]
    return any(len(columns) == 1 and columns[0] is key for columns in alone)


def _constrained(constraint: Constraint) -> list[object]:
    """The columns a primary key or a unique constraint keeps unique together, none for another constraint."""
    return list(constraint.columns) if isinstance(constraint, PrimaryKeyConstraint | UniqueConstraint) else []


def _indexed(index: Index) -> list[object]:
    """What a unique index over every row keeps unique together, nothing for another index."""
    return list(index.expressions) if _whole_and_unique(index) else []


def _whole_and_unique(index: Index) -> bool:
    return bool(index.unique) and index.dialect_options['postgresql'].get('where') is None


def _held_by(column: Expr | None) -> object:
    """The table, alias or subquery that holds ``column``, None for an expression."""
    return cast('object', getattr(column, 'table', None))


def _name(column: Expr) -> str:
    """The name ``column``'s table knows it by."""
    return cast('str', column.key)


def _selected(element: object, column: Expr) -> Expr | None:
    """What a select selects as the subquery's ``column``, without its label; None for anything but a select."""
    if not isinstance(element, Select):
        return None
    inner = cast('Expr | None', cast('RowsSelect', element).selected_columns.get(_name(column)))
    return inner.element if isinstance(inner, Label) else inner


def _origin(source: FromClause) -> Origin | None:
    """What the maker of the SQL text ``source`` is a subquery of says of it, None for any other source, an app's own
    text included."""
    text = getattr(source.element, 'element', None) if isinstance(source, Subquery) else None
    origin = cast('object', getattr(text, 'origin', None))
    return origin if isinstance(origin, Origin) else None
