"""The nearest child's columns and filter of ``DjangoTable`` (PRD-D26, #682): fields of the related model that
``vector_search``'s path to child vectors crosses, shown from each row's nearest child row, and a fixed ``Q`` over that
model, which bounds the child rows the draw ranks and the child row shown alike."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from dataclasses import replace
from typing import cast

from django.core.exceptions import FieldDoesNotExist
from django.core.exceptions import FieldError
from django.core.exceptions import ValidationError
from django.db.models import CompositePrimaryKey
from django.db.models import Field
from django.db.models import ManyToOneRel
from django.db.models import Model
from django.db.models import Q
from django.db.models import QuerySet

from ..columns import Column
from ..columns import VectorSearch
from ..protocol import SchemaError
from ..sqlalchemy import ChildVectors
from .declaration import repeats_rows
from .source import VECTOR
from .source import DjangoQuery
from .source import StoredVector
from .source import selectable
from .source import selected
from .source import unread_kind

#: The aliases of the child rows' select: the column that holds the row's key, and the child's primary key, the tie
_PARENT = 'dtb_parent'
_TIE = 'dtb_tie'

#: What Django raises for a filter of an unknown field, or with a value its field or lookup refuses
_REFUSED = (FieldError, ValidationError, TypeError, ValueError, AttributeError, OverflowError)


@dataclass(frozen=True)
class NearestChild:
    """The child rows of child vectors as a request reads them when the table declares the nearest child's columns or
    filter: the related model's rows the filter keeps, each with its foreign key, its vector under ``vector_search``'s
    path and, beside columns, its primary key and the columns' fields (``children``)."""

    related: type[Model]
    foreign_key: str
    vector: str
    path: str
    #: Each column and the field of the related model it reads
    columns: tuple[tuple[Column, str], ...]
    only: Q | None
    #: The child's table as ``Origin.stored`` names it, which a probe of the nearest rows reads (PRD-C21)
    stored: StoredVector

    def children(self, alias: str) -> ChildVectors:
        """The child vectors over the related model's rows on Django's database ``alias``, as Django's SQL selects
        them, the tie by the related model's primary key.

        Raises:
            SchemaError: the filter is no filter of the related model, or it crosses a many-valued relation.
        """
        # every row, as the child's table holds them, without the model's `Meta.ordering`: PostgreSQL flattens no
        # subquery that sorts, so the draw could not use the index
        every: QuerySet[Model] = QuerySet(model=self.related, using=alias)
        rows = self._kept(every.order_by())
        sources, shown = self._sources()
        expressions = selected(cast('DjangoQuery', cast('object', rows.query)), sources)
        source = selectable(
            cast('QuerySet[Model]', rows.values(**expressions)),
            self.path,
            name='dtb_children',
            binds='dtb_ch',
            stored=self.stored,
        )
        return ChildVectors(source, _PARENT, columns=shown, unique_key=_TIE if shown else None)

    def _kept(self, rows: QuerySet[Model]) -> QuerySet[Model]:
        """``rows`` under the filter, if any.

        Raises:
            SchemaError: the filter is no filter of the related model, or it crosses a many-valued relation.
        """
        if self.only is None:
            return rows
        try:
            kept = rows.filter(self.only)
            query = cast('DjangoQuery', cast('object', kept.query))
            _ = query.get_compiler(using=kept.db, elide_empty=False).as_sql()  # some fields read a value only here
        except _REFUSED as found:
            raise SchemaError(f'nearest_child_filter is no filter of {self.related.__name__}: {found}') from None
        if repeats_rows(query):
            raise SchemaError(
                f'nearest_child_filter crosses a many-valued relation of {self.related.__name__}, so it repeats '
                "child rows: filter by the related model's own fields or single-valued paths, or with an Exists() that "
                "compares with OuterRef('pk'). Without OuterRef, Exists() holds for every row or none."
            )
        return kept

    def _sources(self) -> tuple[dict[str, str], list[Column]]:
        """The paths the child rows' select reads, by alias: the foreign key, the vector and, beside columns, the
        primary key and each column's field; and the columns as they read their alias."""
        aliases = {f'dtb_n{at}': name for at, (_, name) in enumerate(self.columns)}
        tie = {_TIE: 'pk'} if self.columns else {}
        return {_PARENT: self.foreign_key, VECTOR: self.vector, **tie, **aliases}, [
            replace(column, field=alias) for alias, (column, _) in zip(aliases, self.columns, strict=True)
        ]


def nearest_child(
    model: type[Model], declared: tuple[object, ChildVectors | None], columns: object, only: object
) -> NearestChild | None:
    """The nearest child's columns and filter beside ``declared``, ``vector_search`` and the child vectors its path
    names (None for none), None when neither is declared.

    Raises:
        TypeError: ``columns`` is no sequence of ``Column``, ``only`` no ``Q``, or either is declared beside no child
            vectors.
        SchemaError: a column reads no field of the related model the table shows, or the related model's primary key
            is several columns.
    """
    shown, kept = _checked_columns(columns), _checked_filter(only)
    if not shown and kept is None:
        return None
    path = _child_path(declared, 'nearest_child_columns' if shown else 'nearest_child_filter')
    relation, vector = path.split('__')
    rel = cast('ManyToOneRel', cast('object', model._meta.get_field(relation)))  # `vector_location` checked it
    related = rel.related_model
    child = cast('ChildVectors', declared[1])  # `_child_path` checked it
    stored = _PARENT, child.source.columns[child.parent_key], child.source.columns[path]
    return NearestChild(related, rel.field.name, vector, path, _shown_fields(related, relation, shown), kept, stored)


def _checked_filter(only: object) -> Q | None:
    """``only``, a ``Q`` or None, else ``TypeError``."""
    if only is not None and not isinstance(only, Q):
        raise TypeError(
            f'nearest_child_filter must be a Q over the related model, not {type(only).__name__}: pass '
            'nearest_child_filter=Q(hidden=False).'
        )
    return only


def _child_path(declared: tuple[object, ChildVectors | None], named: str) -> str:
    """``vector_search``'s path to child vectors, which the keyword ``named`` needs, else ``TypeError``."""
    vector_search, child = declared
    if child is None:
        raise TypeError(
            f'{named} is of the child rows of child vectors, and vector_search names none: pass '
            "vector_search=VectorSearch('chunks__embedding', dimensions), a reverse foreign key and the related "
            f"model's vector field, or leave {named} unset."
        )
    return cast('VectorSearch', vector_search).field


def _shown_fields(related: type[Model], relation: str, shown: tuple[Column, ...]) -> tuple[tuple[Column, str], ...]:
    """Each column of ``shown`` and the field of ``related`` it reads (``_shown_field``), after the tie's check."""
    if shown:
        _check_tie(related)
    return tuple((column, _shown_field(related, relation, column)) for column in shown)


def _checked_columns(columns: object) -> tuple[Column, ...]:
    """``columns`` as a tuple of ``Column``.

    Raises:
        TypeError: it is a ``str``, no sequence, or holds something that is no ``Column``.
    """
    example = "pass nearest_child_columns=[Column('chunk_text', field='chunks__text')]."
    if isinstance(columns, str) or not isinstance(columns, Sequence):
        raise TypeError(f'nearest_child_columns must be a sequence of Column, not {type(columns).__name__}: {example}')
    for column in columns:
        if not isinstance(column, Column):
            raise TypeError(f'nearest_child_columns must hold Column, not {type(column).__name__}: {example}')
    return tuple(cast('Sequence[Column]', columns))


def _check_tie(related: type[Model]) -> None:
    """Raises ``SchemaError`` when ``related``'s primary key is several columns: no key decides between two nearest
    child rows."""
    if isinstance(related._meta.pk, CompositePrimaryKey):
        raise SchemaError(
            f'nearest_child_columns shows fields of {related.__name__}, whose primary key is several columns, and of '
            'two child rows at one distance the one of the lower primary key is shown: show the fields of a model '
            'whose primary key is one column, or leave nearest_child_columns unset.'
        )


def _shown_field(related: type[Model], relation: str, column: Column) -> str:
    """The field of ``related`` that ``column`` reads, its path ``relation`` and the field's name.

    Raises:
        SchemaError: the path is not ``relation`` and a field of ``related``'s, or the field's values are read in
            Python or of a type the table does not read.
    """
    path = column.source
    field = _field_of(related, relation, path)
    if field is None:
        raise SchemaError(
            f'The nearest child column "{column.name}" reads {path!r}, which is not vector_search\'s relation and a '
            f"field of {related.__name__}: name {relation}__ and the field, as '{relation}__text'."
        )
    fix = f"show the child's primary key ('{relation}__pk') and load the rest in the view."
    kind = unread_kind(field)
    if hasattr(field, 'from_db_value'):  # Django's Field has none: a field class that defines or inherits one converts
        raise SchemaError(
            f'The nearest child column "{column.name}" reads {path!r}, a {field.get_internal_type()} whose values '
            f'Django converts in Python (from_db_value), which the table does not run: {fix}'
        )
    if kind is not None:
        raise SchemaError(
            f'The nearest child column "{column.name}" reads {path!r}, a {kind}, whose values the table does not '
            f'read as Django does: {fix}'
        )
    return field.name


def _field_of(related: type[Model], relation: str, path: str) -> Field[object, object] | None:
    """The concrete field of ``related`` that ``path`` names after ``relation``, None for any other path."""
    parts = path.split('__')
    if len(parts) != 2 or parts[0] != relation:  # noqa: PLR2004  # the relation and the field
        return None
    field = _named(related, parts[1])
    return cast('Field[object, object]', field) if _concrete(field) else None


def _named(related: type[Model], name: str) -> object:
    """The field ``name`` of ``related`` (``pk`` its primary key), None for none."""
    try:
        return related._meta.pk if name == 'pk' else related._meta.get_field(name)
    except FieldDoesNotExist:
        return None


def _concrete(field: object) -> bool:
    """Whether ``field`` is a column of the related model's rows: a concrete field, not a many-to-many relation."""
    concrete = bool(getattr(field, 'concrete', False)) and not getattr(field, 'many_to_many', True)
    return concrete and isinstance(field, Field)
