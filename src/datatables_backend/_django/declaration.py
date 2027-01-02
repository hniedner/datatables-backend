"""What ``DjangoTable`` allows of a model, its columns, its annotations and the QuerySet of a request."""

from __future__ import annotations

from collections.abc import Iterable
from collections.abc import Mapping
from collections.abc import Sequence
from copy import copy
import inspect
import logging
from typing import TYPE_CHECKING
from typing import Protocol
from typing import cast

from django.core.exceptions import EmptyResultSet
from django.core.exceptions import FieldDoesNotExist
from django.core.exceptions import FieldError
from django.db import connections
from django.db.models import Aggregate
from django.db.models import BooleanField
from django.db.models import CompositePrimaryKey
from django.db.models import Expression
from django.db.models import F
from django.db.models import Field
from django.db.models import FilteredRelation
from django.db.models import ForeignObject
from django.db.models import ForeignObjectRel
from django.db.models import Func
from django.db.models import ManyToOneRel
from django.db.models import Model
from django.db.models import QuerySet
from django.db.models import Subquery
from django.db.models import Window
from django.db.models.expressions import Col
from django.db.models.expressions import RawSQL
from django.db.models.sql import Query
from sqlalchemy import Column as SQLColumn
from sqlalchemy import MetaData
from sqlalchemy import Table
from sqlalchemy import and_
from sqlalchemy import false
from sqlalchemy import literal
from sqlalchemy.types import NullType

from .._meaning import full_text_declaration
from ..columns import Column
from ..columns import FullTextSearch
from ..columns import VectorSearch
from ..protocol import SchemaError
from ..sqlalchemy import ChildVectors
from .connection import is_building
from .connection import is_mariadb
from .source import KEY
from .source import TEXT_MATCH
from .source import TEXT_SCORE
from .source import Apart
from .source import DjangoQuery
from .source import Selected
from .source import StoredVector
from .sql_text import holds_sql_text

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Collection
    from collections.abc import Iterator

    from django.db.models import OneToOneField
    from sqlalchemy import ColumnElement
    from sqlalchemy import FromClause

log = logging.getLogger('datatables_backend')

_REPEATS = (
    'The QuerySet joins over a many-valued relation, so it can repeat rows: add .distinct() to it, or filter by '
    "pk__in=Related.objects.filter(...).values('<its field that names this model>'), or by an Exists() that compares "
    "with OuterRef('pk'). Without OuterRef, Exists() holds for every row or for none."
)
#: Of a database that gives rows the QuerySet hides
_LOST = (
    'The QuerySet filters on an aggregate and has a window function, for which MariaDB can leave out that filter (seen '
    'on 12.3), so that rows it hides would be shown. Filter by the keys instead: '
    'Model.objects.filter(pk__in=[row.pk for row in counted]), where counted has the aggregate alone.'
)


def check_full_text(full_text_search: object, vector_search: object) -> FullTextSearch[tuple[object, object]] | None:
    """``full_text_search``, a ``FullTextSearch``, or None (PRD-F50), with or without a vector declaration.

    Raises:
        TypeError: it is no ``FullTextSearch``.
        ValueError: it sets a ``top_k`` other than ``vector_search``'s.
    """
    declared = full_text_declaration(full_text_search, vector_search, '(match condition, score) from the text.')
    return cast('FullTextSearch[tuple[object, object]] | None', declared)


def django_pair(full_text_search: FullTextSearch[tuple[object, object]], text: str) -> tuple[object, object]:
    """The app's query of ``text`` as a pair of Django expressions (PRD-F50); no message shows the text, what the
    query raised or what it returned.

    Raises:
        TypeError: the query raises, or returns no pair.
    """
    try:
        built = cast('object', full_text_search.query(text))  # the app's callable may return anything
    except Exception as error:
        raise TypeError(
            f"full_text_search's query raised {type(error).__name__} when it was called with a text: build Django "
            "expressions from it, such as SearchQuery(text) and SearchRank(F('search_vector'), SearchQuery(text))."
        ) from error
    kind = type(built).__name__
    pair: tuple[object, ...] = cast('tuple[object, ...]', built) if isinstance(built, tuple) else ()
    if len(pair) != 2:  # noqa: PLR2004  # a pair
        raise TypeError(
            f"full_text_search's query returned a {kind}, and it returns a pair of Django expressions: "
            "(match condition, score), such as (Q(search_vector=query), SearchRank(F('search_vector'), query))."
        )
    return pair[0], pair[1]


def _never_read(_: object) -> tuple[ColumnElement[bool], ColumnElement[object]]:
    return false(), literal(0)


#: The full-text search of a request whose text the search text's reading refuses (``refused_query_text``): SQLTable
#: answers the mistake before any statement runs, so this pair is never read
REFUSED_TEXT = FullTextSearch(_never_read)


def selected_text(
    source: FromClause, texts: FromClause, top_k: int, keys: Collection[str] = ()
) -> FullTextSearch[tuple[ColumnElement[bool], ColumnElement[object]]]:
    """The query text's match condition and score as ``texts`` selects them by the key of ``source``'s rows, and by
    ``keys`` where that one may repeat (``key_beside_the_primary_key``), for ``SQLTable``'s full-text search of
    ``top_k`` rows: the text is bound in Django's SQL already, so the bind parameter ``SQLTable`` passes is not read."""
    # The column bare, not `IS true`: PostgreSQL pulls the subquery up, and `(tsv @@ q) IS TRUE` is no clause a GIN
    # index serves, where `tsv @@ q` is (MEASURED on PostgreSQL 18, docs/databases.md)
    same = [texts.c[key] == source.c[key] for key in (KEY, *keys)]
    match = and_(*same, cast('ColumnElement[bool]', texts.c[TEXT_MATCH]))
    score = cast('ColumnElement[object]', texts.c[TEXT_SCORE])

    def selected(_: object) -> tuple[ColumnElement[bool], ColumnElement[object]]:
        return match, score

    return FullTextSearch(selected, top_k=top_k)


def check_store(total_cache: object) -> None:
    """Raise ``TypeError`` for an ``AsyncTotalStore``: ``fetch`` runs ``fetch_sync`` in a thread, which cannot await
    it."""
    if any(inspect.iscoroutinefunction(getattr(total_cache, method, None)) for method in ('get', 'put')):
        raise TypeError(
            'total_cache is an AsyncTotalStore, which DjangoTable cannot await: its fetch runs fetch_sync in a worker '
            "thread, as Django's ORM runs. Pass a TotalStore, such as TotalCache(ttl=...)."
        )


def annotated_fields(model: type[Model], annotations: Mapping[str, Expression]) -> dict[str, Field[object, object]]:
    """The output field of each of ``annotations``.

    Raises:
        SchemaError: an annotation cannot be selected, or one reads across a many-valued relation without
            aggregating it, which repeats the rows (``.distinct()`` cannot help: the related values differ).
    """
    if not annotations:
        return {}
    _refuse_a_relation(annotations)
    try:
        query = cast('DjangoQuery', cast('object', model._default_manager.annotate(**annotations).query))
        fields = {name: _field_read(query, cast('Selected', query.annotations[name])) for name in annotations}
    except (FieldError, ValueError) as found:  # ValueError: a name that is a field's
        raise SchemaError(f'The annotations cannot be selected: {found}') from None
    _check_annotations_repeat(query, annotations)
    return fields


def _field_read(query: DjangoQuery, selected: Selected) -> Field[object, object]:
    """The output field of an annotation. Of what reads another row's key, as ``F('parent__pk')`` or a ``Max``, that is
    a primary key too, though no key of the row."""
    field = selected.output_field
    if not field.primary_key or (
        isinstance(selected, Col) and _is_of_the_row(query, cast('_Read', cast('object', selected)))
    ):
        return field
    held = copy(field)
    held.primary_key = False
    return held


class _Read(Protocol):
    """A ``Col``: a table's alias in the query, and the field it reads there."""

    alias: str
    target: Field[object, object]


class _Joined(Protocol):
    """A ``Join`` of a query."""

    parent_alias: str
    join_field: object


def _is_of_the_row(query: DjangoQuery, read: _Read) -> bool:
    """Whether ``read`` is the key of the row itself, in its own table or, as a multi-table child, in a parent's."""
    alias = read.alias
    while alias != query.base_table:
        join = cast('_Joined', query.alias_map[alias])
        if not _shares_the_key(join.join_field):
            return False
        alias = join.parent_alias
    return read.target.primary_key


def _shares_the_key(link: object) -> bool:
    """Whether ``link`` is a child's pointer to its parent and the child's key too."""
    to_parent = getattr(getattr(link, 'remote_field', None), 'parent_link', False)
    return bool(to_parent and getattr(link, 'primary_key', False))


def _refuse_a_relation(annotations: Mapping[str, Expression]) -> None:
    for name, expression in annotations.items():
        if isinstance(expression, FilteredRelation):
            raise SchemaError(
                f'The annotation {name!r} is a FilteredRelation, which has no value to select: write its '
                'condition into the value that you want to show, such as Subquery(rows.filter(...).values(...)[:1]) or '
                "Max('tags__name', filter=Q(...))."
            )


def _told(expression: object) -> object:
    """``expression`` for a message; a QuerySet, of which Django makes a subquery, would run to be written."""
    return 'a QuerySet' if isinstance(expression, QuerySet) else expression


def _check_annotations_repeat(query: DjangoQuery, annotations: Mapping[str, Expression]) -> None:
    """Raise ``SchemaError`` when ``annotations``, selected in ``query``, read across a many-valued relation without
    aggregating it, which repeats the rows."""
    if _repeat_rows(query, annotations):
        named = ', '.join(f'{name}={_told(expression)}' for name, expression in annotations.items())
        raise SchemaError(
            f'An annotation reads across a many-valued relation, so it repeats rows ({named}): aggregate the '
            'related values (Count, Max, StringAgg), or select one of them with a Subquery.'
        )


def _repeat_rows(query: DjangoQuery, names: Iterable[str]) -> bool:
    if query.group_by is not None:  # an aggregate among them groups by the others
        return any(reads_across(query, annotation) for annotation in query.annotations.values())
    if query.distinct:  # a default manager's, which keeps a row once for each value the annotations give it
        return _repeat_distinct(query, [query.annotations[name] for name in names])
    return repeats_rows(query)


def _repeat_distinct(query: DjangoQuery, given: Sequence[object]) -> bool:
    across = any(reads_across(query, each) for each in given)
    return across or (_repeating_join(query) and any(map(_differs_by_row, given)))


def check_path(model: type[Model], column: Column, annotated: Mapping[str, Field[object, object]]) -> None:
    """Raise ``SchemaError`` for a column whose ``field`` is no path of single-valued fields from ``model`` nor an
    annotation, or that reads a field converting its values in Python, which the SQL the library runs does not. A
    relation to a key of such a field is warned of alone: a patch does not stop an app whose key hides nothing."""
    path = column.source
    field = _path_field(model, f'The column "{column.name}"', path, annotated)
    if hasattr(field, 'from_db_value'):  # Django's Field has none: a field class that defines or inherits one converts
        raise SchemaError(
            f'The column "{column.name}" reads {path!r}, whose values Django converts in Python (from_db_value), '
            'which the table does not run: annotate it with a Cast to a plain type, or shape the value in RowHooks.'
        )
    warn_of_a_stored_key(column, field)


#: What to write in place of a column over a relation to a key that Django converts
_BY_A_CAST = (
    'leave the column out, or read it by a Cast annotation that you declare searchable=False and orderable=False and '
    "shape in RowHooks. If it may be seen, a Cast to the key's plain type alone says so."
)


def warn_of_a_stored_key(column: Column, field: Field[object, object], *, advice: str = _BY_A_CAST) -> None:
    """Log the WARNING for a ``column`` over a relation to a field that Django converts: it shows the stored value."""
    if hasattr(_beyond_relations(field), 'from_db_value'):
        log.warning(
            'datatables_stored_key: the column "%s" shows the stored value of the row it refers to, not the one that '
            'your field makes of it (from_db_value). If your app hides the stored value, %s',
            column.name,
            advice,
            extra={'column': column.name, 'field': column.source},
        )


def _beyond_relations(field: Field[object, object]) -> Field[object, object]:
    """The field whose values a relation holds: the key of a multi-table child is a relation itself. One of a model to
    itself that is its own key ends at itself, and Django refuses it."""
    seen: set[int] = set()
    while field.is_relation and id(field) not in seen:
        seen.add(id(field))
        field = cast('ForeignObject', field).target_field
    return field


#: The shape of a path to child vectors, which each refusal of another shape names (PRD-D26)
_CHILD_SHAPE = (
    "name a reverse foreign key of the model to its primary key and the related model's vector field, as "
    "'chunks__embedding'"
)


def _child_vectors(
    model: type[Model], path: str, annotated: Mapping[str, Field[object, object]]
) -> ChildVectors | None:
    """The child vectors ``vector_search``'s ``path`` names (PRD-D26): a reverse foreign key of ``model`` to its
    primary key and the related model's vector field, read as ``ChildVectors`` over the related model's table, its
    ``parent_key`` the foreign key's column and its vector column under the path, which the WARNINGs name. None for a
    path that crosses no many-valued relation, or an annotation, which ``_path_field`` reads.

    Raises:
        SchemaError: it crosses a many-valued relation in another shape, naming the part that breaks it, or it is no
            field path of ``model``, as ``_path_field`` says.
    """
    if path in annotated:
        return None
    for place, field in enumerate(_fields_along(model, 'vector_search', path)):
        if field.many_to_many or field.one_to_many:
            return _child_at(model, path, place, field)
    return None


def vector_location(
    model: type[Model],
    vector_search: object,
    columns: Sequence[Column],
    unique_key: str | Sequence[str] | None,
    annotated: Mapping[str, Field[object, object]],
) -> tuple[str | None, ChildVectors | None]:
    """Where ``vector_search``'s vectors are: the path the rows' select reads them under, or the child vectors it names
    (PRD-D26), beside a ``unique_key`` that allows them; neither for None or another object (which SQLTable refuses).

    Raises:
        SchemaError: the path is none the rows or child vectors can be read under, or the key is refused beside child
            vectors.
    """
    if not isinstance(vector_search, VectorSearch):
        return None, None
    child = _child_vectors(model, vector_search.field, annotated)
    if child is not None:
        check_child_key(model, columns, unique_key, annotated)
        return None, child
    _ = _path_field(model, 'vector_search', vector_search.field, annotated)
    return vector_search.field, None


def _child_at(
    model: type[Model], path: str, place: int, relation: Field[object, object] | ForeignObjectRel
) -> ChildVectors:
    """``_child_vectors`` for the many-valued ``relation`` at ``place`` in ``path``."""
    parts = path.split('__')
    if place > 0:
        raise SchemaError(
            f'vector_search reads {path!r}, which reaches its vectors through {parts[place - 1]} first, so they are '
            f"not the rows' own: {_CHILD_SHAPE}."
        )
    foreign_key = _reverse_foreign_key(model, path, parts[0], relation)
    vector = _child_vector(foreign_key.model, path, parts)
    source = Table(
        _child_table(foreign_key.model, path),
        MetaData(),
        SQLColumn(foreign_key.column, NullType()),
        SQLColumn(vector.column, NullType(), key=path),
    )
    return ChildVectors(source, foreign_key.column)


def _child_vector(child: type[Model], path: str, parts: list[str]) -> Field[object, object]:
    """The vector field ``path`` ends at, a field of ``child``'s own table (PRD-D26).

    Raises:
        SchemaError: the path ends at the relation, goes on past the vector field's model, or ends at a field
            ``child`` inherits from a model of another table.
    """
    if len(parts) == 1:
        raise _goes_on(path, parts[0])
    vector = _field(child, 'vector_search', path, parts[1])
    if vector.is_relation or len(parts) > 2:  # noqa: PLR2004  # the relation and the vector field
        raise _goes_on(path, parts[1])
    owner = cast('type[Model]', vector.model)
    if owner._meta.db_table != child._meta.db_table:
        raise SchemaError(
            f'vector_search reads {path!r}, whose vector field {parts[1]} is in the table of {owner.__name__}, which '
            f'{child.__name__} inherits, and child vectors are read from one table: {_CHILD_SHAPE}, the field in '
            "the related model's own table."
        )
    return cast('Field[object, object]', vector)


def _goes_on(path: str, part: str) -> SchemaError:
    return SchemaError(
        f'vector_search reads {path!r}, which goes on through {part} instead of ending at a vector field of the '
        f'related model: {_CHILD_SHAPE}.'
    )


def _child_table(child: type[Model], path: str) -> str:
    """``child``'s table, as the library names it in its own SQL (PRD-D26).

    Raises:
        SchemaError: its ``db_table`` is quoted already (Django's way to name a schema).
    """
    table = child._meta.db_table
    if '"' in table:
        raise SchemaError(
            f'vector_search reads {path!r}, and the table of {child.__name__} is declared quoted ({table}), which the '
            'library cannot name in its own SQL: declare db_table unquoted, with its schema on the search_path, and '
            f'{_CHILD_SHAPE}.'
        )
    return table


def check_child_key(
    model: type[Model],
    columns: Sequence[Column],
    unique_key: str | Sequence[str] | None,
    annotated: Mapping[str, Field[object, object]],
    child: str = 'vector_search names child vectors',
) -> None:
    """Raises ``SchemaError`` when ``unique_key`` names another column than the model's primary key beside a child
    (child vectors, PRD-D26, or child texts, PRD-F50): the rows are joined to their child rows on the table's key, and
    the relation holds the primary key. ``child`` says which child the table declares."""
    if unique_key is None:
        return
    names = _names_of(unique_key)
    if not _names_the_primary_key(model, columns, names, annotated):
        raise SchemaError(
            f"unique_key names {', '.join(names)}, and {child}, whose relation holds the model's primary key, which "
            "the rows are joined to their child rows on: leave unique_key unset, or name the primary key's column."
        )


def _names_the_primary_key(
    model: type[Model], columns: Sequence[Column], names: list[str], annotated: Mapping[str, Field[object, object]]
) -> bool:
    """Whether ``names`` is one declared column, which reads a key of the model itself, not one reached across a
    relation (under multi-table inheritance its parent's key holds the same values)."""
    source = next((column.source for column in columns if [column.name] == names), '__')
    if '__' in source:
        return False
    field = _path_field(model, 'unique_key', source, annotated)
    # an annotation has a plain name also where it reads a related model's key
    return field.primary_key and _has_the_key_of(model, field.model)


def _has_the_key_of(model: type[Model], owner: type[Model]) -> bool:
    return issubclass(model, owner) and shares_key(model, owner)


def _reverse_foreign_key(
    model: type[Model], path: str, part: str, relation: Field[object, object] | ForeignObjectRel
) -> Field[object, object]:
    """The foreign key ``relation`` reverses, when it is one to ``model``'s primary key from another model (PRD-D26).

    Raises:
        SchemaError: it is a many-to-many, a GenericRelation, another relation, one to another column than the
            primary key, or one from ``model`` to itself.
    """
    found = _not_a_child(model, relation)
    if found is not None:
        raise SchemaError(f'vector_search reads {path!r}, whose relation {part} is {found}: {_CHILD_SHAPE}.')
    return cast('Field[object, object]', cast('ManyToOneRel', relation).field)


def _not_a_child(model: type[Model], relation: Field[object, object] | ForeignObjectRel) -> str | None:
    """What ``relation`` is when it is no reverse foreign key to ``model``'s primary key from another model, else
    None."""
    if relation.many_to_many:
        return 'a many-to-many relation, whose join repeats a row for each related row'
    if isinstance(relation, ForeignObject):
        return 'a GenericRelation, whose join would leave out its content type'
    if not isinstance(relation, ManyToOneRel):
        return 'no reverse foreign key'
    return _not_to_the_key(model, relation)


def _not_to_the_key(model: type[Model], relation: ManyToOneRel) -> str | None:
    """What the reverse foreign key ``relation`` is when it is not one to ``model``'s primary key from another model,
    else None."""
    target = relation.field.target_field
    # under multi-table inheritance the model's key is mostly its pointer to the parent, whose key holds the same values
    if not (target.primary_key and issubclass(model, target.model)):
        return f'a reverse foreign key to {target.name}, not to the primary key'
    if not shares_key(model, target.model):
        return other_key(model, target.model)
    if relation.related_model is model:
        return 'a reverse foreign key from the model to itself'
    return None


def _path_field(
    model: type[Model], reader: str, path: str, annotated: Mapping[str, Field[object, object]]
) -> Field[object, object]:
    """The field ``path`` names: an annotation's output field, else the field at the end of single-valued relations
    from ``model``. ``reader`` names what reads it, for the ``SchemaError`` of a path that is neither."""
    return annotated[path] if path in annotated else _last_field(model, reader, path)


def _last_field(model: type[Model], reader: str, path: str) -> Field[object, object]:
    """The field ``path`` names, walking single-valued relations from ``model``."""
    field: Field[object, object] | ForeignObjectRel | None = None
    for field in _fields_along(model, reader, path):
        if field.many_to_many or field.one_to_many:
            raise SchemaError(
                f'{reader} reads {path!r} across a many-valued relation, which holds several values per row: name a '
                'single-valued path, or show the values through RowHooks.'
            )
    return cast('Field[object, object]', field)


def _fields_along(model: type[Model], reader: str, path: str) -> Iterator[Field[object, object] | ForeignObjectRel]:
    """The field each part of ``path`` names, in order, walking from ``model`` across the relation before each part.
    A reader that refuses a many-valued relation stops at it.

    Raises:
        SchemaError: a part is no field of its model, or one before the last is no relation (``_unknown``).
    """
    parts = path.split('__')
    current = model
    for part in parts[:-1]:
        field = _field(current, reader, path, part)
        yield field
        related = field.related_model if field.is_relation else None
        if not isinstance(related, type):
            raise _unknown(reader, path, model)
        current = cast('type[Model]', related)
    yield _field(current, reader, path, parts[-1])


def _field(model: type[Model], reader: str, path: str, part: str) -> Field[object, object] | ForeignObjectRel:
    meta = model._meta
    try:
        found = meta.pk if part == 'pk' else meta.get_field(part)
    except FieldDoesNotExist:
        raise _unknown(reader, path, model) from None
    # `pk` is None only on an abstract model, which has no rows to show
    return cast('Field[object, object] | ForeignObjectRel', found)


def _unknown(reader: str, path: str, model: type[Model]) -> SchemaError:
    return SchemaError(
        f'{reader} reads {path!r}, which is no field path of {model.__name__}: name a field, a path across forward '
        'relations (author__name), or an annotation'
        + (
            "; or, for child vectors, a reverse foreign key as a QuerySet filter names it and the related model's "
            'vector field (chunks__embedding).'
            if reader == 'vector_search'
            else '.'
        )
    )


def own_vector(model: type[Model], name: str | None, annotations: Mapping[str, Expression]) -> StoredVector | None:
    """The table of ``model`` that holds its vector field ``name``, as its columns of the key and the vector, under
    ``KEY``: a parent's table under multi-table inheritance. None for no field, a forward path or an annotation, which
    no table of the model holds, for a key of several columns, and for a field whose model's ``db_table`` is quoted
    already (``'reports"."document'``, Django's way to name a schema), which no plain table name holds."""
    if name is None or name in annotations or '__' in name:
        return None
    return _columns_of(cast('Field[object, object]', model._meta.get_field(name)))


def _columns_of(field: Field[object, object]) -> StoredVector | None:
    """The key and ``field`` as columns of the table of ``field``'s own model; None for a key of several columns and a
    quoted ``db_table`` (``own_vector``)."""
    owner = field.model._meta
    if isinstance(owner.pk, CompositePrimaryKey) or '"' in owner.db_table:
        return None
    key = cast('Field[object, object]', owner.pk).column
    held = Table(
        owner.db_table, MetaData(), SQLColumn(key, NullType(), primary_key=True), SQLColumn(field.column, NullType())
    )
    return KEY, held.c[key], held.c[field.column]


def stored_under(queryset: QuerySet[Model], stored: StoredVector | None, name: str | None) -> StoredVector | None:
    """``stored``, of the vector field ``name``, where a probed row is a row of ``queryset`` by its primary key, and
    PostgreSQL can read that row without computing the others; None for a distinct or a grouped one, which every draw
    computes in full, and for a model whose key is not its parent's (``shares_key``)."""
    query = cast('DjangoQuery', cast('object', queryset.query))
    if stored is None or query.distinct or query.group_by is not None:
        return None
    owner = queryset.model._meta.get_field(cast('str', name)).model
    return stored if shares_key(queryset.model, owner) else None


def other_key(model: type[Model], owner: type[Model]) -> str:
    """What a relation of ``owner``, a parent whose key ``model`` does not share, is to ``model``, and the way out."""
    return (
        f'a relation of {owner.__name__}, whose primary key {model.__name__} does not share, so its rows would be '
        f'joined to the wrong ones (declare the table over {owner.__name__} to read it)'
    )


def shares_key(model: type[Model], owner: type[Model]) -> bool:
    """Whether a row of ``model`` has the primary key of its row in ``owner``, itself or a parent under multi-table
    inheritance: not where the pointer to the parent is not the key (one declared beside it, a second parent)."""
    # a proxy is no ancestor of its own: its table's model is
    link: OneToOneField[Model] | None = model._meta.get_ancestor_link(cast('type[Model]', owner._meta.concrete_model))
    if link is None:
        return True
    return link.primary_key and shares_key(cast('type[Model]', link.remote_field.model), owner)


def check_queryset(model: type[Model], queryset: object) -> None:
    """Raise ``TypeError`` for an argument that is no QuerySet, and ``SchemaError`` for one the table cannot serve."""
    if not isinstance(queryset, QuerySet):
        raise TypeError(f'DjangoTable takes a QuerySet of {model.__name__}, not {type(queryset).__name__}.')
    query = cast('DjangoQuery', cast('object', queryset.query))
    if queryset.model is not model:
        raise SchemaError(f'The QuerySet is of {queryset.model.__name__}; this table shows {model.__name__}.')
    if refused := _reshaped(queryset, query) or _told_of_rows(query, queryset.db):
        raise SchemaError(refused)


def on_one_database[Rows](queryset: Rows) -> Rows:
    """``queryset`` on the database that Django names for it now: a router may name another each time it is asked, and
    the SQL written for the one would run on the other. Anything else as it is, for ``check_queryset``."""
    return cast('Rows', queryset.using(queryset.db)) if isinstance(queryset, QuerySet) else queryset


def key_beside_the_primary_key(
    model: type[Model],
    columns: Sequence[Column],
    aliases: Mapping[str, str],
    unique_key: str | Sequence[str] | None,
    annotations: Mapping[str, Expression],
) -> dict[str, Apart] | None:
    """The stored field that each column of ``unique_key`` reads, under its alias, where the primary key of ``model``
    may name several rows: an unmanaged model, as over a view. A row is read again by these too then
    (``queryset_rows``, ``selected_text``). An empty mapping for a managed model, whose primary key is enough, and
    without a ``unique_key``; None where one of them is computed: read a second time, over other rows, it may have
    another value."""
    names = [] if unique_key is None or _is_managed(model) else _names_of(unique_key)
    return _stored_ones({alias: _stored_path(source, annotations) for alias, source in _read(columns, aliases, names)})


def _stored_ones(paths: Mapping[str, str | None]) -> dict[str, Apart] | None:
    """Each of ``paths`` under its alias; None where one of them is."""
    stored = {alias: Apart(path, alias) for alias, path in paths.items() if path is not None}
    return stored if len(stored) == len(paths) else None


def _is_managed(model: type[Model]) -> bool:
    """Whether Django makes the table of ``model``, whose primary key is unique then. A proxy reads its model's."""
    return cast('type[Model]', model._meta.concrete_model)._meta.managed


def _stored_path(source: str, annotations: Mapping[str, Expression]) -> str | None:
    """The path of the field that a column's ``source`` reads, itself or as an annotation by a plain ``F()``."""
    if source not in annotations:
        return source
    read = cast('object', annotations[source])
    return read.name if type(read) is F and read.name not in annotations else None


def _read(columns: Sequence[Column], aliases: Mapping[str, str], names: Sequence[str]) -> list[tuple[str, str]]:
    """The alias and the source of each of ``columns`` in ``names``; SQLTable refuses a name that is no column's."""
    return [(aliases[column.name], column.source) for column in columns if column.name in names]


def _names_of(unique_key: str | Sequence[str]) -> list[str]:
    return [unique_key] if isinstance(unique_key, str) else list(unique_key)


def _told_of_rows(query: DjangoQuery, alias: str) -> str | None:
    """Why ``query`` gives a row twice, or one it hides, if it does."""
    if repeats_rows(query):
        return _REPEATS
    lost = query.where.contains_aggregate and _shows_a_window(query) and is_mariadb(alias)
    return _LOST if lost else None


def _shows_a_window(query: DjangoQuery) -> bool:
    shown = any(cast('Selected', each).contains_over_clause for each in query.annotation_select.values())
    return shown or query.where.contains_over_clause


def queryset_rows(
    queryset: QuerySet[Model], keys: Mapping[str, Apart] | None, *, grouped: bool, windowed: bool
) -> QuerySet[Model]:
    """The rows the table selects from: ``queryset`` without its order, or the model's rows whose keys it selects when
    its own SQL would change the table's answer: a join over a many-valued relation (or its own aggregate) would
    multiply or narrow what a ``grouped`` table's aggregates count (#523), ``DISTINCT ON`` keeps the row its
    order picks, that of a ``Meta.ordering`` too, which the table's own order would replace (#524), and ``distinct()``
    leaves a row that a join repeats at each value of a window function, the filter's or the table's. A ``queryset``
    that groups is read by its keys too (``_groups_rows``). SQL text of the app's names the joins of ``queryset`` as it
    stands, those of ``select_related()`` and its order among them, which the table would leave
    out: a join of a declared column's then takes the name, and a limit on the owner reads the creator. No manager's
    filter is added to the keys it selects, and neither path keeps the model's ``Meta.ordering``, a sort PostgreSQL
    would not flatten. The rows are chosen by ``keys`` too where the primary key may repeat
    (``key_beside_the_primary_key``).

    Raises:
        SchemaError: they are chosen by their keys beside a primary key that may repeat, and the declared key is
            computed (``keys`` is None) or the model a proxy. Not while a table is built, from the default manager.
    """
    query = cast('DjangoQuery', cast('object', queryset.query))
    if _is_empty(query, queryset.db):
        return _of_keys(queryset, [])  # as Django, which runs no SQL for it, whatever its text names
    chosen = _choosing(queryset, query, grouped=grouped, windowed=windowed)
    if chosen is None:
        return queryset.order_by()
    return _chosen_rows(queryset, chosen, keys)


def _chosen_rows(
    queryset: QuerySet[Model], chosen: QuerySet[Model], keys: Mapping[str, Apart] | None
) -> QuerySet[Model]:
    # while a table is built no row is read, and Django may ask the server before it writes the SQL of the keys
    if is_building():
        return _of_keys(queryset, [])
    if keys is None:
        raise SchemaError(_COMPUTED)
    return _of_both_keys(queryset, chosen, keys) if keys else _of_keys(queryset, _keys_of(chosen))


def _of_both_keys(queryset: QuerySet[Model], chosen: QuerySet[Model], keys: Mapping[str, Apart]) -> QuerySet[Model]:
    if queryset.model._meta.proxy:  # its SQL names the tables otherwise once SQL text keeps their names
        raise SchemaError(_A_PROXY)
    both = {KEY: Apart('pk', KEY), **keys}  # so that either of the two being unique is enough
    return _of_these(queryset, both, _keys_of(chosen.annotate(**both), list(both)))


def _is_empty(query: DjangoQuery, alias: str) -> bool:
    """Whether Django knows that ``query`` selects no row. Of a filter on an aggregate or a window function, as one
    against an empty list, it knows only once it writes the SQL, which it then does not, whatever ``elide_empty`` says
    (seen in 5.2 to 6.1)."""
    if query.is_empty() or not _is_told_by_its_sql(query):
        return query.is_empty()
    try:
        _ = cast('DjangoQuery', cast('object', query.chain())).get_compiler(using=alias).as_sql()
    except EmptyResultSet:
        return True
    return False


def _is_told_by_its_sql(query: DjangoQuery) -> bool:
    """Whether Django may know only from its SQL that ``query`` is empty. Not while a table is built: the server may be
    asked before that SQL is written, and no row is read."""
    return not is_building() and (query.where.contains_aggregate or query.where.contains_over_clause)


def _choosing(
    queryset: QuerySet[Model], query: DjangoQuery, *, grouped: bool, windowed: bool
) -> QuerySet[Model] | None:
    """What of ``queryset`` chooses the keys of the table's rows; None where the table selects from it as it is."""
    if query.distinct_fields or holds_sql_text(query):
        return queryset
    rows = queryset.order_by()
    if _groups_rows(query, windowed=windowed):
        return rows
    changes = _changes(query, grouped=grouped, windowed=windowed)
    return cast('QuerySet[Model]', rows.values('pk')) if changes else None


def _groups_rows(query: DjangoQuery, *, windowed: bool) -> bool:
    """Whether ``query`` groups by an aggregate of its own, so that its whole SQL alone says which rows it has: an
    annotation, or what its filter reads, makes its groups smaller, and MariaDB 12.3 loses a filter on an aggregate
    beside a window function of the table's. Not where it filters on a window function alone, among whose rows the
    table's (``windowed``) are counted."""
    by_window_alone = windowed and query.where.contains_over_clause and not _counts_within(query)
    return query.group_by is not None and not by_window_alone


def _counts_within(query: DjangoQuery) -> bool:
    """Whether ``query`` filters on an aggregate, or an annotation of its own makes its groups smaller."""
    return query.where.contains_aggregate or any(reads_across(query, each) for each in query.annotations.values())


def _changes(query: DjangoQuery, *, grouped: bool, windowed: bool) -> bool:
    return (grouped and _joins(query)) or _repeats_distinct(query, windowed=windowed)


def _of_keys(queryset: QuerySet[Model], keys: object) -> QuerySet[Model]:
    """The rows of ``queryset``'s model, on its database, whose key is among ``keys``."""
    unfiltered: QuerySet[Model] = QuerySet(model=queryset.model, using=queryset.db)
    return unfiltered.filter(pk__in=keys).order_by()


def _of_these(queryset: QuerySet[Model], keys: Mapping[str, Apart], chosen: RawSQL) -> QuerySet[Model]:
    """The rows of ``queryset``'s model, on its database, whose ``keys`` together are a row of ``chosen``."""
    unfiltered: QuerySet[Model] = QuerySet(model=queryset.model, using=queryset.db)
    together = Func(*keys.values(), template='(%(expressions)s)', output_field=BooleanField())
    among = Func(together, chosen, template='%(expressions)s', arg_joiner=' IN ', output_field=BooleanField())
    return unfiltered.filter(among).order_by()


#: What a QuerySet read by its keys is refused with where the declared key cannot be read a second time
_READ_AGAIN = (
    'The QuerySet groups its rows, holds SQL text, is distinct on named fields, or is distinct over a join beside a '
    'window function (its own or of the table) or an aggregate of the table, so the table reads its rows again by '
    'their keys. {why} Pass a QuerySet that only filters, or '
    '{instead}. Where the primary key is unique, you can leave unique_key out.'
)
_COMPUTED = _READ_AGAIN.format(
    why='The primary key of an unmanaged model may name several rows, and an annotation computes the unique_key, which '
    'may then have another value, so rows that the QuerySet leaves out could come back.',
    instead='declare as unique_key a stored column of the view or the table (an F() of a field counts as one, an F() '
    'of another annotation does not)',
)
_A_PROXY = _READ_AGAIN.format(
    why='The primary key of an unmanaged model may name several rows, and a proxy of one is not read by the '
    'unique_key.',
    instead='build the table on the model of the view itself and pass a QuerySet of that one',
)
#: What a QuerySet read by its keys is refused with whose own name for a column is one of those Django makes
_TWICE = (
    'The QuerySet holds SQL text or an aggregate, so the table reads its rows by the names Django gives their columns '
    '(col1, col2), and an annotate() or an extra(select=...) of it uses one of these. Give that column another name.'
)


def _keys_of(queryset: QuerySet[Model], keys: Sequence[str] = ()) -> RawSQL:
    """The keys of ``queryset``, or its annotations ``keys``, out of the whole statement Django writes for it: in a
    subquery of Django's its tables would be renamed, and those the app's SQL text names would not. MySQL 8.4 also
    loses the ``NOT EXISTS`` of an ``exclude()`` in a subquery that groups, but not in one that stands in a ``FROM``."""
    query = cast('DjangoQuery', cast('object', queryset.query.chain()))
    compiler = query.get_compiler(using=queryset.db, elide_empty=False)
    sql, params = compiler.as_sql(with_col_aliases=True)
    _refuse_a_name_twice(compiler.select)
    own = (alias for column, _, alias in compiler.select if _is_the_key(column, query))
    shown = ', '.join(_named_of(queryset.db, keys or [next(own)]))
    return RawSQL(f'SELECT {shown} FROM ({sql}) dtb_rows', params)  # noqa: S608, S611  # Django's own SQL


def _refuse_a_name_twice(select: Iterable[tuple[object, object, str]]) -> None:
    names = [alias.casefold() for _, _, alias in select]  # as SQLite and MySQL compare them
    if len(set(names)) != len(names):
        raise SchemaError(_TWICE)


def _named_of(alias: str, columns: Sequence[str]) -> list[str]:
    """``columns`` of ``dtb_rows``, as the database ``alias`` writes them."""
    quote = cast('Callable[[str], str]', connections[alias].ops.quote_name)  # pyright: ignore[reportAny]  # no stubs
    return [f'dtb_rows.{quote(column)}' for column in columns]


def under_other_names(rows: QuerySet[Model]) -> QuerySet[Model]:
    """``rows``, a QuerySet nobody else holds, whose tables have names of Django's making (``U0``). SQL text in the keys
    they are chosen by that names a table its own QuerySet does not join is then an error of the database, as in Django
    alone, and reads no table of the rows'."""
    query = cast('DjangoQuery', cast('object', rows.query))
    query.bump_prefix(query)
    return rows


def probe_names(queryset: QuerySet[Model]) -> None:
    """Let the database read ``queryset`` by itself, for no row: SQL text that names a table it does not join is its
    error then. For a table whose annotations are SQL text too, which name the rows' tables as they are, so that these
    cannot get other names (``under_other_names``). Not while a table is built, as each request lets it again."""
    if is_building():
        return
    query = cast('DjangoQuery', cast('object', queryset.query.chain()))
    sql, params = query.get_compiler(using=queryset.db, elide_empty=False).as_sql(with_col_aliases=True)
    given = cast('Sequence[str]', params)  # each as Django gives it to its own cursor
    with connections[queryset.db].cursor() as cursor:
        cursor.execute(f'SELECT 1 FROM ({sql}) dtb_rows WHERE 1 = 0', given)  # noqa: S608  # Django's own SQL


def _is_the_key(column: object, query: DjangoQuery) -> bool:
    if not isinstance(column, Col):
        return False
    field, table = (cast('object', getattr(column, name)) for name in ('target', 'alias'))
    return field == query.model._meta.pk and table == query.base_table


def _repeats_distinct(query: DjangoQuery, *, windowed: bool) -> bool:
    """Whether ``query`` can repeat a row although it is distinct (``check_queryset`` refuses one that is not): it
    joins over a many-valued relation beside a window function, its own filter's or, ``windowed``, the table's, which
    gives each repeated row another value."""
    windows = windowed or query.where.contains_over_clause
    return windows and query.group_by is None and _repeating_join(query)


def _joins(query: DjangoQuery) -> bool:
    """Whether ``query`` joins over a many-valued relation, or tables of its own (``extra()``), or groups by an
    aggregate of its own, any of which a ``GROUP BY`` of the table's would read."""
    return query.group_by is not None or _repeating_join(query)


def _repeating_join(query: DjangoQuery) -> bool:
    """Whether ``query`` joins over a many-valued relation, or tables of its own (``extra()``). A join that nothing
    refers to is not written: Django leaves one behind for the order once it has run the QuerySet, and the table drops
    the QuerySet's order."""
    joins = (join for alias, join in query.alias_map.items() if query.alias_refcount[alias])
    return bool(query.extra_tables) or any(map(_repeats, joins))


def annotations_group(model: type[Model], annotations: Mapping[str, Expression]) -> bool:
    """Whether ``annotations`` group the model's rows: one of them aggregates."""
    if not annotations:
        return False
    query = cast('DjangoQuery', cast('object', model._default_manager.annotate(**annotations).query))
    return query.group_by is not None


def annotations_window(model: type[Model], annotations: Mapping[str, Expression]) -> bool:
    """Whether one of ``annotations`` over the model's rows reads a window function."""
    query = cast('DjangoQuery', cast('object', model._default_manager.annotate(**annotations).query))
    return any(cast('Selected', query.annotations[name]).contains_over_clause for name in annotations)


def _reshaped(queryset: object, query: DjangoQuery) -> str | None:
    """Why ``queryset`` gives other rows than its model's, which the table pages and selects itself, if it does."""
    if query.is_sliced or query.combinator:
        return 'The QuerySet is sliced or combined: pass the QuerySet itself; the table pages it.'
    if cast('object', getattr(queryset, '_fields', None)) is not None:
        return (
            "The QuerySet selects rows of its own (values() or values_list()): pass the model's QuerySet; the table "
            'selects the declared columns.'
        )
    return None


def repeats_rows(query: DjangoQuery) -> bool:
    """Whether ``query`` can give a row of its model more than once in the table's rows: it joins over a many-valued
    relation, or tables of its own (``extra()``), and is neither distinct nor grouped. A grouped one (by an aggregate
    annotation) is grouped by the model's fields and the columns the table selects, which ``annotated_fields`` checks,
    not by a request QuerySet's own annotations: the table does not select those."""
    return not query.distinct and query.group_by is None and _repeating_join(query)


def reads_across(query: DjangoQuery, expression: object) -> bool:
    """Whether ``expression`` reads, outside an aggregate, a column of a table that ``query`` reaches over a many-valued
    relation: the column's table, or one on the way to it, is joined over one. A subquery reads one by ``OuterRef``."""
    if isinstance(expression, Aggregate):
        return False
    return _column_across(query, expression) or any(reads_across(query, source) for source in _read_by(expression))


def _differs_by_row(expression: object) -> bool:
    """Whether a window in ``expression`` gives rows of one partition a value each: by an order, a frame, or a function
    that is no aggregate, as ``RowNumber``."""
    read = _read_by(expression)
    if isinstance(expression, Window):
        computed = next(iter(read))
        runs = any(getattr(expression, named, None) is not None for named in ('order_by', 'frame'))
        return runs or not isinstance(computed, Aggregate)
    return any(map(_differs_by_row, read))


def _read_by(expression: object) -> Iterable[object]:
    """What ``expression`` is made of; of a subquery, the columns it reads of the query around it."""
    read = cast('Selected', expression)
    if isinstance(expression, Subquery | Query):  # Django 6.1 holds a Subquery() as its query
        return read.get_external_cols()
    return [source for source in read.get_source_expressions() if source is not None]


def _column_across(query: DjangoQuery, expression: object) -> bool:
    """Whether ``expression`` is a column of a table that ``query`` reaches over a many-valued relation: the column's
    table, or one on the way to it, is joined over one."""
    alias = cast('str | None', getattr(expression, 'alias', None)) if isinstance(expression, Col) else None
    while alias is not None:
        join = query.alias_map.get(alias)
        if _repeats(join):
            return True
        alias = cast('str | None', getattr(join, 'parent_alias', None))
    return False


def _repeats(join: object) -> bool:
    """Whether a join of a query can give a row of the model more than once: one over the many side of a relation, whose
    field, the relation's reverse, is ``multiple``. The way back over a ``GenericRelation`` is a join by the relation
    itself, which gives each row once."""
    field = cast('object', getattr(join, 'join_field', None))
    return bool(getattr(field, 'multiple', False)) and not bool(getattr(field, 'concrete', True))
