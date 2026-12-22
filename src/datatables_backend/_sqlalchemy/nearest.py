"""Search by meaning, the row fields: each row's distance to the query vector and the columns of its nearest child row
with a usable vector (PRD-D25, PRD-D26, #602), read for the page's keys once the page is read."""

from __future__ import annotations

from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
import math
from typing import TYPE_CHECKING
from typing import cast

from sqlalchemy import and_
from sqlalchemy import func
from sqlalchemy import nulls_last
from sqlalchemy import select

from ..columns import Column
from ..protocol import SchemaError

if TYPE_CHECKING:
    from collections.abc import Callable

    from sqlalchemy.sql import FromClause
    from sqlalchemy.sql.elements import ColumnElement
    from sqlalchemy.sql.expression import Subquery

    from .stored import Expr
    from .stored import RowsSelect

#: The flags a child column may not set, each with the value that leaves it unset: it is shown, never searched or
#: ordered by (PRD-D26)
_UNSHOWN = (('options', False), ('search_value', None), ('many', False))


def checked_child_columns(columns: object) -> tuple[Column, ...]:
    """``ChildVectors.columns`` as a tuple, each a ``Column`` that is shown only (PRD-D26, ``_shown_only``).

    Raises:
        TypeError: ``columns`` is a ``str`` or no sequence.
    """
    if isinstance(columns, str) or not isinstance(columns, Sequence):
        raise TypeError(
            f'ChildVectors columns must be a sequence of Column, not {type(columns).__name__}: pass '
            "columns=[Column('chunk_text', field='text')]."
        )
    return tuple(_shown_only(column) for column in columns)


def _shown_only(column: object) -> Column:
    """``column``, a child column that is shown, never searched or ordered by.

    Raises:
        TypeError: ``column`` is no ``Column``.
        ValueError: it sets ``options``, ``search_value``, ``many`` or ``orderable=True``.
    """
    if not isinstance(column, Column):
        raise TypeError(
            f"ChildVectors columns must hold Column, not {type(column).__name__}: pass Column('chunk_text', "
            "field='text')."
        )
    flags = [name for name, unset in _UNSHOWN if getattr(column, name) != unset]
    flags += ['orderable=True'] * bool(column.orderable)
    if flags:
        raise ValueError(
            f'The child column "{column.name}" sets {", ".join(flags)}: a child column is shown, never searched or '
            'ordered by, so leave those flags unset.'
        )
    return column


def check_child_key(unique_key: object) -> None:
    """``ChildVectors.unique_key``: None or a non-empty ``str``, else ``TypeError`` or ``ValueError``."""
    if unique_key is None:
        return
    if not isinstance(unique_key, str):
        raise TypeError(
            f'ChildVectors unique_key must be a str or None, not {type(unique_key).__name__}: name the child '
            "table's column that tells a row's child rows apart."
        )
    if not unique_key:
        raise ValueError(
            "ChildVectors unique_key is empty: name the child table's column that tells a row's child rows apart, or "
            'pass None for its primary key.'
        )


@dataclass(frozen=True)
class Shown:
    """The row fields of a search by meaning (#602): the distance's name, none or one, and under child vectors the
    child table, its column of the row's key, its column that decides a tie and the child columns shown."""

    distance: tuple[str, ...]
    child: FromClause | None = None
    parent_key: str = ''
    tie: str = ''
    columns: tuple[Column, ...] = ()

    @property
    def names(self) -> tuple[str, ...]:
        """The fields, in the order a row carries them: the distance, then the child columns."""
        return (*self.distance, *(column.name for column in self.columns))

    def empty(self, row: Mapping[str, object]) -> dict[str, object]:
        """``row`` with every field None: a request without a query vector, or a row without a usable vector."""
        return {**row, **dict.fromkeys(self.names)}

    def filled_all(
        self, rows: Sequence[Mapping[str, object]], keys: Sequence[object], found: Sequence[Sequence[object]]
    ) -> list[dict[str, object]]:
        """``rows``, whose keys are ``keys``, each with the fields ``found`` holds for it, a row's key first; a row it
        does not hold has no usable vector."""
        by_key = {row[0]: row[1:] for row in found}
        return [self.filled(row, by_key.get(key)) for row, key in zip(rows, keys, strict=True)]

    def filled(self, row: Mapping[str, object], found: Sequence[object] | None) -> dict[str, object]:
        """``row`` with the fields read for it, ``found``: its distance first, then the child columns; a distance
        that is no finite number is None (a zero vector under cosine is NaN on PostgreSQL)."""
        if found is None:
            return self.empty(row)
        gap, *values = found
        distance = dict(zip(self.distance, (_finite(gap),), strict=False))
        return {**row, **distance, **dict(zip((column.name for column in self.columns), values, strict=True))}


def _finite(gap: object) -> float | None:
    """``gap``, a distance as the database returns it, when it is a finite number, else None."""
    return gap if isinstance(gap, float) and math.isfinite(gap) else None


def shown_fields(
    declared: Sequence[Column],
    distance: tuple[str, ...],
    child: tuple[FromClause, str, Sequence[Column], str | None] | None,
) -> Shown | None:
    """The row fields a table declares (#602), None for none: ``distance``, ``VectorSearch``'s ``distance_column`` if
    set, and under child vectors ``child``, its source, ``parent_key``, ``columns`` and ``unique_key``.

    Raises:
        SchemaError: a field named like a declared column or another field, a child column or a ``unique_key`` the
            child lacks, or child columns beside no ``unique_key`` and a primary key that is not one column.
    """
    source, parent_key, columns, unique_key = child or (None, '', (), None)
    _check_child_key_column(source, unique_key)
    names = (*distance, *(column.name for column in columns))
    if not names:
        return None
    _check_names(declared, names)
    if source is None:
        return Shown(distance)
    return Shown(distance, source, parent_key, *_child_columns(source, tuple(columns), unique_key))


def _check_names(declared: Sequence[Column], fields: Sequence[str]) -> None:
    """``SchemaError`` for a row field named like a declared column or another field (#602)."""
    taken = {column.name for column in declared}
    for name in fields:
        if name in taken:
            raise SchemaError(
                f'The row field "{name}" is named twice: a declared column, a child column and the distance column '
                'each need a name of their own.'
            )
        taken.add(name)


def _child_columns(
    source: FromClause, columns: tuple[Column, ...], unique_key: str | None
) -> tuple[str, tuple[Column, ...]]:
    """The child's column that decides a tie and the child columns shown, none without child columns.

    Raises:
        SchemaError: the child has no column of a child column's or of ``unique_key``.
    """
    if not columns:
        return '', ()
    missing = [column.source for column in columns if column.source not in source.columns]
    if missing:
        raise SchemaError(f'The child table of child_vectors has no column {", ".join(missing)}')
    return _tie_of(source, unique_key), columns


def _check_child_key_column(source: FromClause | None, unique_key: str | None) -> None:
    """``SchemaError`` when the child table has no column ``unique_key``, whether or not it shows child columns."""
    if source is not None and unique_key is not None and unique_key not in source.columns:
        raise SchemaError(f'The child table of child_vectors has no column {unique_key} (its unique_key)')


def _tie_of(source: FromClause, unique_key: str | None) -> str:
    """The child's column that decides a tie (``ChildVectors.unique_key``): ``unique_key``, checked, else the child's
    primary key of one column, by the name the child gives it (a join names it ``<table>_<column>``).

    Raises:
        SchemaError: none is named and the child's primary key is not one column of its own.
    """
    if unique_key is not None:
        return unique_key
    named = _primary_names(source)
    if len(named) != 1:
        raise SchemaError(
            'The child table of child_vectors has no primary key of one column to decide between two child rows at '
            "the same distance: pass ChildVectors(..., unique_key=...), naming the child's column that tells a row's "
            'child rows apart.'
        )
    return named[0]


def _primary_names(source: FromClause) -> list[str]:
    """The names the child gives the columns of its primary key, each once (a join names them ``<table>_<column>``)."""
    primary = list(source.primary_key)
    return [name for name, column in source.columns.items() if any(column is each for each in primary)]


def fields_statement(
    shown: Shown,
    rows: tuple[FromClause, Expr, Expr],
    computed: ColumnElement[float],
    where: tuple[Sequence[ColumnElement[bool]], Callable[[ColumnElement[float]], ColumnElement[bool]]],
) -> RowsSelect:
    """The statement of the page's fields (#602) over ``rows``: the table's source, its key column and the key as the
    page reads it; ``where`` holds the conditions that keep the page's keys and the rows with a vector, and what makes
    a distance usable. Each row's key and distance, ``computed``; under child vectors the distances of its child rows
    are computed once each (``_child_distances``), and the row takes the least, with child columns those of its
    nearest child row (``_nearest_child``)."""
    source, key, read = rows
    conditions, usable = where
    child = shown.child
    if child is None:
        return select(read.label('k'), computed.label('d')).select_from(source).where(*conditions)
    joined = source.join(child, child.columns[shown.parent_key] == key)
    keyed = select(read.label('k')).select_from(joined).where(*conditions)
    if not shown.columns:
        # min() leaves out a NULL distance, and NaN sorts above every number: None once read, as PRD-D26 has it
        return keyed.add_columns(func.min(computed)).group_by(read)
    return _nearest_child(shown, _child_distances(shown, keyed, computed), usable)


def _child_distances(shown: Shown, keyed: RowsSelect, computed: ColumnElement[float]) -> Subquery:
    """``keyed``, each child row of the page's rows with its row's key ``k``, with its ``parent_key`` ``p``, its
    ``unique_key`` ``t`` and its distance ``d``: the window over it carries no vector or child column through its sort.
    A plain subquery, which any SQLite since window functions (3.25) runs: a ``MATERIALIZED`` CTE (SQLite 3.35) would
    compute the distance once a child row instead of twice, which the page's few child rows do not need (MEASURED,
    decision 033)."""
    child = cast('FromClause', shown.child)
    return keyed.add_columns(
        child.columns[shown.parent_key].label('p'), child.columns[shown.tie].label('t'), computed.label('d')
    ).subquery('dtb_child_distances')


def _nearest_child(
    shown: Shown, distances: Subquery, usable: Callable[[ColumnElement[float]], ColumnElement[bool]]
) -> RowsSelect:
    """Each row's key, its least usable distance among its child rows in ``distances`` and the child columns of that
    child row, a tie by the child's ``unique_key``: ranked once per row, an unusable distance last and its row then
    left out, so a row with no usable distance is not found. The window's order is no index's: an index would serve
    ``ORDER BY distance`` and filter by row after it, which can miss a row's nearest child row."""
    child = cast('FromClause', shown.child)
    rank = func.row_number().over(partition_by=distances.c.k, order_by=(nulls_last(distances.c.d), distances.c.t))
    ranked = select(distances, cast('Expr', rank.label('dtb_rank'))).subquery('dtb_ranked')
    winner = and_(child.columns[shown.parent_key] == ranked.c.p, child.columns[shown.tie] == ranked.c.t)
    # each under a label of its own, whatever the child calls it (a child column `k` or `d`)
    values: list[Expr] = [child.columns[column.source].label(f'dtb_c{at}') for at, column in enumerate(shown.columns)]
    found: list[Expr] = [ranked.c.k, ranked.c.d, *values]
    return select(*found).select_from(ranked.join(child, winner)).where(ranked.c.dtb_rank == 1, usable(ranked.c.d))
