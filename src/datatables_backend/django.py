"""DataTables from a Django QuerySet, answered by the SQL backend on Django's own connection (PRD-J1, #442).

    books = DjangoTable(Book, [Column('title'), Column('author', field='author__name')])
    response = books.fetch_sync(params, Book.objects.filter(owner=request.user))

The request's QuerySet is the source: its managers, filters and permissions apply, and the table compiles it as a
subquery of the declared columns and runs ``SQLTable`` over it, so every SQL rule of the library holds alike. The
statements run through Django's own cursor, so Django's transaction, exception types and query log see them, and
nothing of SQLAlchemy reaches Django's connection but cursors (``_Connection``).
"""

from __future__ import annotations

from collections.abc import Callable
from collections.abc import Collection
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import replace
from datetime import date
from datetime import datetime
from datetime import time
from functools import partial
import hashlib
import inspect
import re
import threading
from typing import TYPE_CHECKING
from typing import Protocol
from typing import SupportsFloat
from typing import cast
from typing import final
from typing import override

from asgiref.sync import sync_to_async
from django.conf import settings
from django.core.exceptions import FieldDoesNotExist
from django.core.exceptions import FieldError
from django.db import connections
from django.db.models import Aggregate
from django.db.models import BooleanField
from django.db.models import Expression
from django.db.models import ExpressionWrapper
from django.db.models import F
from django.db.models import Field
from django.db.models import ForeignObject
from django.db.models import ForeignObjectRel
from django.db.models import ManyToOneRel
from django.db.models import Model
from django.db.models import QuerySet
from django.db.models import Subquery
from django.db.models.expressions import Col
from sqlalchemy import BigInteger
from sqlalchemy import Boolean
from sqlalchemy import Column as SQLColumn
from sqlalchemy import Date
from sqlalchemy import DateTime
from sqlalchemy import Engine
from sqlalchemy import Float
from sqlalchemy import Integer
from sqlalchemy import MetaData
from sqlalchemy import Numeric
from sqlalchemy import SmallInteger
from sqlalchemy import String
from sqlalchemy import Table
from sqlalchemy import TextClause
from sqlalchemy import Time
from sqlalchemy import Uuid
from sqlalchemy import and_
from sqlalchemy import bindparam
from sqlalchemy import create_engine
from sqlalchemy import false
from sqlalchemy import literal
from sqlalchemy.dialects import registry
from sqlalchemy.dialects.mysql.mariadb import MariaDBDialect
from sqlalchemy.dialects.mysql.mysqldb import MySQLDialect_mysqldb
from sqlalchemy.dialects.postgresql.psycopg2 import PGDialect_psycopg2
from sqlalchemy.dialects.postgresql.psycopg2 import PGExecutionContext_psycopg2
from sqlalchemy.engine import URL
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.pool import NullPool
from sqlalchemy.sql import column as sql_column
from sqlalchemy.types import NullType

from ._plan import MAX_OPTIONS
from ._plan import read_query_text
from ._plan import refused_query_text
from .cache import check_cache_namespace
from .columns import Column
from .columns import FullTextSearch
from .columns import VectorSearch
from .protocol import DTParams
from .protocol import DTResponse
from .protocol import SchemaError
from .sqlalchemy import ChildVectors
from .sqlalchemy import SQLTable

if TYPE_CHECKING:
    from types import ModuleType

    from django.db.backends.base.base import BaseDatabaseWrapper
    from sqlalchemy import BindParameter
    from sqlalchemy import ColumnClause
    from sqlalchemy import ColumnElement
    from sqlalchemy import Connection as SAConnection
    from sqlalchemy import FromClause
    from sqlalchemy.engine.interfaces import DBAPIConnection
    from sqlalchemy.sql.compiler import SQLCompiler
    from sqlalchemy.types import TypeEngine

    from .cache import OptionsCache
    from .cache import TotalStore
    from .rows import RowHooks

__all__ = ['DjangoTable']

#: The column of the subquery that holds the row's primary key: the tie-breaker of every order (PRD-O3) unless the
#: table names a unique key
_KEY = 'dtb_key'
#: The alias of the declared vector column (PRD-D25), selected for the draw and never shown
_VECTOR = 'dtb_vector'
#: The aliases of a query text's match condition and score (PRD-F50), selected for the text half only
_TEXT_MATCH = 'dtb_text_match'
_TEXT_SCORE = 'dtb_text_score'

_REPEATS = (
    'The QuerySet joins over a many-valued relation, so it can repeat rows: add .distinct() to it, or filter with '
    'Exists() instead of across the relation.'
)

#: Django's SQL placeholders: ``%s`` for a parameter and ``%%`` for a percent sign
_DJANGO_PLACEHOLDER = re.compile(r'%(%|s)')


class DjangoTable:
    """A DataTables view of a Django model's rows, as each request's QuerySet selects them. Build it once;
    ``fetch_sync`` (or ``fetch``) answers each request with the QuerySet the view passes.

    Args:
        model: The model whose rows the table shows; every QuerySet passed to it must be of this model.
        columns: The columns the client may see, search and sort on. A ``field`` is a Django field path, across
            forward relations (``author__name``), or the name of one of ``annotations``. A path through a many-valued
            relation, an unknown one, or a field that converts its values in Python (``from_db_value``, such as a
            ``JSONField``) raises ``SchemaError``.
        annotations: Expressions to select under a name, as ``QuerySet.annotate`` takes them, for a column to read.
            One across a many-valued relation that does not aggregate it (``F('tags__name')``) raises ``SchemaError``,
            as does one whose output field converts in Python.
        unique_key: The name of a declared column, or of several, whose values are unique for every row; ``None``
            breaks ties on the model's primary key.
        total_cache: As for ``SQLTable``, a ``TotalStore``: ``fetch`` runs ``fetch_sync`` in a thread, so an
            ``AsyncTotalStore`` raises ``TypeError``.
        vector_search: As for ``SQLTable``, a ``VectorSearch`` whose ``field`` is a field path or an annotation, as a
            column's is, or a reverse foreign key's query name and a vector field of the related model, which names
            child vectors (``chunks__embedding``, PRD-D26); the vector is selected for the draw only, so a field that
            converts in Python (pgvector's ``VectorField``) is accepted. Under an annotation that aggregates, or for a
            ``distinct()`` QuerySet, the draw cannot use the index and sorts every row the filters leave (exact, and
            slower).
        full_text_search: As for ``SQLTable``, a ``FullTextSearch`` beside ``vector_search``, whose ``query`` takes the
            text and returns a pair of Django expressions over the QuerySet's fields and ``annotations``: the match
            condition (a ``Q`` or a boolean expression) and the score, a higher score ranking better, such as
            ``SearchRank`` (PRD-F50). It is called on each request with a query text, which Django binds, and once here
            with a text of its own, to check what it returns. Raises ``TypeError`` unless a ``FullTextSearch`` or None,
            beside no ``vector_search``, or when it returns no pair, and ``SchemaError`` when it reads across a
            many-valued relation, which would repeat rows.
        row_hooks, max_options, options_cache, searchbuilder_options, max_filtered_count: As for ``SQLTable``.
    """

    def __init__(  # noqa: PLR0913  # public constructor: two positional arguments, every option keyword-only with a default
        self,
        model: type[Model],
        columns: Sequence[Column],
        *,
        annotations: Mapping[str, Expression] | None = None,
        unique_key: str | Sequence[str] | None = None,
        row_hooks: RowHooks | None = None,
        total_cache: TotalStore | None = None,
        max_options: int = MAX_OPTIONS,
        options_cache: OptionsCache | None = None,
        searchbuilder_options: bool = False,
        max_filtered_count: int | None = None,
        vector_search: VectorSearch | None = None,
        full_text_search: FullTextSearch[tuple[object, object]] | None = None,
    ) -> None:
        self._model: type[Model] = model
        self._annotations: dict[str, Expression] = dict(annotations or {})
        self._columns: tuple[Column, ...] = tuple(columns)
        self._aliases: dict[str, str] = {column.name: f'dtb_c{index}' for index, column in enumerate(self._columns)}
        _check_store(total_cache)
        selected = _annotated(model, self._annotations)
        #: Whether an annotation aggregates, so that the table groups each row's related values
        self._grouped: bool = bool(self._annotations) and _groups(model, self._annotations)
        for column in self._columns:
            _check_path(model, column, selected)
        #: The declaration, passed to SQLTable as it is (one that is no VectorSearch, SQLTable refuses), and the vector
        #: column's path, read under `_VECTOR` for a request with a query vector only
        self._vector_search: VectorSearch | None = vector_search
        self._vector: str | None = None
        #: Where the vectors are when ``vector_search``'s path crosses a reverse foreign key (PRD-D26), else None
        self._child: ChildVectors | None = None
        if isinstance(vector_search, VectorSearch):
            self._child = _child_vectors(model, vector_search.field, selected)
            if self._child is not None:
                _check_child_key(model, self._columns, unique_key, selected)
            self._vector = None if self._child is not None else vector_search.field
            if self._child is None:
                _ = _path_field(model, 'vector_search', vector_search.field, selected)
        self._full_text: FullTextSearch[tuple[object, object]] | None = _check_full_text(
            full_text_search, vector_search
        )
        self._sql_table: partial[SQLTable] = partial(
            SQLTable,
            unique_key=unique_key,
            row_hooks=row_hooks,
            total_cache=total_cache,
            max_options=max_options,
            options_cache=options_cache,
            searchbuilder_options=searchbuilder_options,
            max_filtered_count=max_filtered_count,
        )
        # the declarations are checked once, as SQLTable checks them: the full-text query with a text of its own
        _ = self._table(model._default_manager.all(), vector=True, text='' if self._full_text is None else 'text')

    def fetch_sync(  # noqa: PLR0913  # public method: two positional arguments, every option keyword-only with a default
        self,
        params: DTParams,
        queryset: QuerySet[Model],
        /,
        *,
        cache_namespace: str | None = None,
        ranked: Sequence[object] | None = None,
        query_vector: Collection[SupportsFloat] | None = None,
        query_text: str | None = None,
    ) -> DTResponse:
        """Answer one request from ``queryset``, which selects the rows the request may see. ``cache_namespace`` names
        the database for the table's caches, which then share entries between processes (PRD-C15). ``ranked`` is a
        list of row keys, best first, as ``SQLTable.fetch`` takes it (PRD-F48, PRD-O9): the key is the table's unique
        key, else the model's primary key. ``query_vector`` is a vector to rank the rows by, on a table built with
        ``vector_search``, as ``SQLTable.fetch`` takes it (PRD-F49). ``query_text`` is the user's text beside it, on
        a table built with ``full_text_search``, as ``SQLTable.fetch`` takes it (PRD-F50).

        Raises:
            TypeError: ``queryset`` is no QuerySet, ``cache_namespace`` is no ``str``, ``ranked`` is refused for the
                key column, is no sequence, is text or bytes, or holds a key that is no row key, or ``query_vector``
                is given on a table without ``vector_search`` or is refused, or ``query_text`` is refused, as
                ``SQLTable.fetch`` says.
            ValueError: ``cache_namespace`` is empty, ``ranked`` holds a key ``SQLTable.fetch`` refuses with it (a
                whole number outside the key column's range, among others) or more than 256 different keys, the
                unique key has several columns, or ``query_vector`` holds a value ``SQLTable.fetch`` refuses.
            SchemaError: the table cannot serve ``queryset``: another model's, a sliced or combined one, one of
                ``values()``, or one that joins over a many-valued relation without ``distinct()`` or an aggregate; or
                Django's database is not one the table answers (SQLite, PostgreSQL, MySQL, MariaDB); or
                ``query_vector`` is given on another database than PostgreSQL, as ``SQLTable.fetch`` says.
        """
        namespace = check_cache_namespace(cache_namespace)
        declared = self._full_text is not None
        vector = query_vector is not None
        text = read_query_text(query_text, declared=declared, vector=vector, ranked=ranked is not None)
        # a text without a vector is one the search text's reading refuses, which SQLTable answers
        table = self._table(queryset, vector=vector or text is not None, text=text)
        with _engine(queryset.db).connect() as connection:
            return table.fetch_sync(
                params, connection, cache_namespace=namespace, ranked=ranked, query_vector=query_vector, query_text=text
            )

    async def fetch(  # noqa: PLR0913  # public method: two positional arguments, every option keyword-only with a default
        self,
        params: DTParams,
        queryset: QuerySet[Model],
        /,
        *,
        cache_namespace: str | None = None,
        ranked: Sequence[object] | None = None,
        query_vector: Collection[SupportsFloat] | None = None,
        query_text: str | None = None,
    ) -> DTResponse:
        """``fetch_sync`` in a worker thread, as Django runs its own ORM from async code."""
        return await sync_to_async(self.fetch_sync)(
            params,
            queryset,
            cache_namespace=cache_namespace,
            ranked=ranked,
            query_vector=query_vector,
            query_text=query_text,
        )

    def check_vector_search_sync(self, queryset: QuerySet[Model], /) -> bool:
        """Check, reading only the catalogue and the settings of ``queryset``'s database, that it can answer the
        table's ``vector_search``, as ``SQLTable.check_vector_search`` checks it (PRD-D25): optional, at start-up, and
        nothing else depends on it. A field of the model itself is looked up in its table under its column, and child
        vectors' field in the related model's table (PRD-D26); a forward path, an annotation or a model whose
        ``db_table`` is quoted already (a schema) is not, so its type and index are not checked (one WARNING).

        Returns:
            False when it logged a WARNING, True when it found nothing.

        Raises:
            TypeError: the table has no ``vector_search``, or ``queryset`` is no QuerySet.
            SchemaError: the table cannot serve ``queryset``, as ``fetch_sync`` says; or one, listing every finding by
                which a request would raise, as ``SQLTable.check_vector_search`` lists them.
        """
        if self._vector_search is None:
            raise TypeError(
                'check_vector_search checks a table built with vector_search: pass vector_search=VectorSearch(field, '
                'dimensions) to DjangoTable, or do not call it.'
            )
        table = self._checked(queryset, self._vector_search)
        with _engine(queryset.db).connect() as connection:
            return table.check_vector_search_sync(connection)

    async def check_vector_search(self, queryset: QuerySet[Model], /) -> bool:
        """``check_vector_search_sync`` in a worker thread, as ``fetch`` runs ``fetch_sync``."""
        return await sync_to_async(self.check_vector_search_sync)(queryset)

    def _checked(self, queryset: QuerySet[Model], declaration: VectorSearch) -> SQLTable:
        """The SQLTable the declaration check runs on: over the table of the model that holds the field, under the
        field's column, where ``declaration`` names a field of the model itself; else the one that answers a query
        vector, whose source is a select, so the check says the column is not checked."""
        field = _own_field(self._model, declaration.field, self._annotations)
        if field is None:
            return self._table(queryset, vector=True)
        _check_queryset(self._model, queryset)
        owner = field.model._meta
        key = cast('Field[object, object]', owner.pk).column
        source = Table(
            owner.db_table,
            MetaData(),
            SQLColumn(key, NullType(), primary_key=True),
            SQLColumn(field.column, NullType()),
        )
        return SQLTable(source, [Column(key)], vector_search=replace(declaration, field=field.column))

    def _table(self, queryset: QuerySet[Model], *, vector: bool, text: str | None = None) -> SQLTable:
        """The SQLTable that answers a request from ``queryset``; with ``vector``, a request with a query vector (and
        the declaration's check), it selects the vector column and takes ``vector_search``. Without, neither: a
        ``distinct()`` QuerySet or an aggregating annotation would carry the vector through every statement. With a
        query ``text``, it selects the text's match condition and score, and takes them as its ``full_text_search``."""
        columns = [replace(column, field=self._aliases[column.name]) for column in self._columns]
        vector_path = self._vector if vector else None
        source = _selectable(self._values(queryset, vector_path), vector_path)
        return self._sql_table(
            source,
            columns,
            vector_search=self._vector_search if vector else None,
            full_text_search=self._full_text_of(queryset, source, text),
            child_vectors=self._child if vector else None,
        )

    def _full_text_of(
        self, queryset: QuerySet[Model], source: FromClause, text: str | None
    ) -> FullTextSearch[tuple[ColumnElement[bool], ColumnElement[object]]] | None:
        """SQLTable's full-text search for a request's ``text`` over ``source``: the text's match and score
        (``_text_source``); for a text the request refuses (``refused_query_text``), one SQLTable answers before
        reading it, so the app's query never sees it; none without a text."""
        if not text or self._full_text is None:
            return None
        if refused_query_text(text):
            return _REFUSED_TEXT
        return _selected_text(source, self._text_source(queryset, text))

    def _text_source(self, queryset: QuerySet[Model], text: str) -> FromClause:
        """A query text's match condition and score by row key, as the app's ``query`` builds them, in a subquery of
        their own (PRD-F50): the rows' source holds no bound text, so the total's and the lists' cache keys do not
        change with it.

        Raises:
            SchemaError: they read across a many-valued relation, which would repeat a row.
        """
        full_text = cast('FullTextSearch[tuple[object, object]]', self._full_text)
        match, score = _django_pair(full_text.query(text))
        wrapped = ExpressionWrapper(cast('Expression', match), output_field=BooleanField())
        rows = _rows(queryset, grouped=self._grouped).annotate(**self._annotations)  # the rows as `_values` reads them
        values = rows.values(**{_KEY: F('pk'), _TEXT_MATCH: wrapped, _TEXT_SCORE: score})
        query = cast('_Query', cast('object', values.query))
        if any(_reads_across(query, query.annotations[alias]) for alias in (_TEXT_MATCH, _TEXT_SCORE)):
            raise SchemaError(
                "full_text_search's query reads across a many-valued relation, so it repeats rows: rank by the model's "
                'own fields, or aggregate the related values.'
            )
        return _selectable(cast('QuerySet[Model]', values), name='dtb_text', binds='dtb_t')

    def _values(self, queryset: QuerySet[Model], vector: str | None) -> QuerySet[Model]:
        """``queryset``'s rows as the declared columns' values and the key, and the ``vector`` path if any, under their
        aliases."""
        _check_queryset(self._model, queryset)
        expressions: dict[str, object] = {self._aliases[column.name]: F(column.source) for column in self._columns}
        expressions[_KEY] = F('pk')
        if vector is not None:
            expressions[_VECTOR] = F(vector)
        rows = _rows(queryset, grouped=self._grouped)
        return cast('QuerySet[Model]', rows.annotate(**self._annotations).values(**expressions))


# -- the declaration ---


def _check_full_text(full_text_search: object, vector_search: object) -> FullTextSearch[tuple[object, object]] | None:
    """``full_text_search``, a ``FullTextSearch`` beside a vector declaration, or None (PRD-F50).

    Raises:
        TypeError: it is no ``FullTextSearch``, or it is declared without ``vector_search``.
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
    return cast('FullTextSearch[tuple[object, object]]', full_text_search)


def _django_pair(built: object) -> tuple[object, object]:
    """The app's query's answer as a pair of Django expressions (PRD-F50); no message shows it.

    Raises:
        TypeError: it is no pair.
    """
    kind = type(built).__name__
    pair: tuple[object, ...] = cast('tuple[object, ...]', built) if isinstance(built, tuple) else ()
    if len(pair) != 2:  # noqa: PLR2004  # a pair
        raise TypeError(
            f"full_text_search's query returned a {kind}, and it returns a pair of Django expressions: "
            "(match condition, score), such as (Q(search_vector=query), SearchRank('search_vector', query))."
        )
    return pair[0], pair[1]


def _never_read(_: object) -> tuple[ColumnElement[bool], ColumnElement[object]]:
    return false(), literal(0)


#: The full-text search of a request whose text the search text's reading refuses (``refused_query_text``): SQLTable
#: answers the mistake before any statement runs, so this pair is never read
_REFUSED_TEXT = FullTextSearch(_never_read)


def _selected_text(
    source: FromClause, texts: FromClause
) -> FullTextSearch[tuple[ColumnElement[bool], ColumnElement[object]]]:
    """The query text's match condition and score as ``texts`` selects them by the key of ``source``'s rows, for
    ``SQLTable``'s full-text search: the text is bound in Django's SQL already, so the bind parameter ``SQLTable``
    passes is not read."""
    # The column bare, not `IS true`: PostgreSQL pulls the subquery up, and `(tsv @@ q) IS TRUE` is no clause a GIN
    # index serves, where `tsv @@ q` is (MEASURED on PostgreSQL 18, docs/databases.md)
    match = and_(texts.c[_KEY] == source.c[_KEY], cast('ColumnElement[bool]', texts.c[_TEXT_MATCH]))
    score = cast('ColumnElement[object]', texts.c[_TEXT_SCORE])

    def selected(_: object) -> tuple[ColumnElement[bool], ColumnElement[object]]:
        return match, score

    return FullTextSearch(selected)


def _check_store(total_cache: object) -> None:
    """Raise ``TypeError`` for an ``AsyncTotalStore``: ``fetch`` runs ``fetch_sync`` in a thread, which cannot await
    it."""
    if any(inspect.iscoroutinefunction(getattr(total_cache, method, None)) for method in ('get', 'put')):
        raise TypeError(
            'total_cache is an AsyncTotalStore, which DjangoTable cannot await: its fetch runs fetch_sync in a worker '
            "thread, as Django's ORM runs. Pass a TotalStore, such as TotalCache(ttl=...)."
        )


def _annotated(model: type[Model], annotations: Mapping[str, Expression]) -> dict[str, Field[object, object]]:
    """The output field of each of ``annotations``.

    Raises:
        SchemaError: an annotation cannot be selected, or one reads across a many-valued relation without
            aggregating it, which repeats the rows (``.distinct()`` cannot help: the related values differ).
    """
    if not annotations:
        return {}
    try:
        query = cast('_Query', cast('object', model._default_manager.annotate(**annotations).query))
        fields = {name: cast('_Selected', query.annotations[name]).output_field for name in annotations}
    except (FieldError, ValueError) as found:  # ValueError: a name that is a field's
        raise SchemaError(f'The annotations cannot be selected: {found}') from None
    if (
        any(_reads_across(query, annotation) for annotation in query.annotations.values())
        if query.group_by is not None  # an aggregate among them groups by the others
        else _repeats_rows(query)
    ):
        named = ', '.join(f'{name}={expression}' for name, expression in annotations.items())
        raise SchemaError(
            f'An annotation reads across a many-valued relation, so it repeats rows ({named}): aggregate the '
            'related values (Count, ArrayAgg, StringAgg), or select one of them with a Subquery.'
        )
    return fields


def _check_path(model: type[Model], column: Column, annotated: Mapping[str, Field[object, object]]) -> None:
    """Raise ``SchemaError`` for a column whose ``field`` is no path of single-valued fields from ``model`` nor an
    annotation, or that reads a field converting its values in Python, which the SQL the library runs does not."""
    path = column.source
    field = _path_field(model, f'The column "{column.name}"', path, annotated)
    if hasattr(field, 'from_db_value'):  # Django's Field has none: a field class that defines or inherits one converts
        raise SchemaError(
            f'The column "{column.name}" reads {path!r}, whose values Django converts in Python (from_db_value), '
            'which the table does not run: annotate it with a Cast to a plain type, or shape the value in RowHooks.'
        )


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
        SchemaError: it crosses a many-valued relation in another shape, naming the part that breaks it.
    """
    if path in annotated:
        return None
    parts = path.split('__')
    current = model
    for place, part in enumerate(parts):
        field = _field(current, 'vector_search', path, part)
        if field.many_to_many or field.one_to_many:
            return _child_at(model, path, place, field)
        if not field.is_relation or not isinstance(field.related_model, type):
            return None
        current = cast('type[Model]', field.related_model)
    return None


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
    vector = _field(child, 'vector_search', path, parts[1]) if len(parts) > 1 else None
    if vector is None or vector.is_relation or len(parts) > 2:  # noqa: PLR2004  # the relation and the vector field
        part = parts[1] if len(parts) > 1 else parts[0]
        raise SchemaError(
            f'vector_search reads {path!r}, which goes on through {part} instead of ending at a vector field of the '
            f'related model: {_CHILD_SHAPE}.'
        )
    owner = cast('type[Model]', vector.model)
    if owner._meta.db_table != child._meta.db_table:
        raise SchemaError(
            f'vector_search reads {path!r}, whose vector field {parts[1]} is in the table of {owner.__name__}, which '
            f'{child.__name__} inherits, and child vectors are read from one table: {_CHILD_SHAPE}, the field in '
            "the related model's own table."
        )
    return cast('Field[object, object]', vector)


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


def _check_child_key(
    model: type[Model],
    columns: Sequence[Column],
    unique_key: str | Sequence[str] | None,
    annotated: Mapping[str, Field[object, object]],
) -> None:
    """Raises ``SchemaError`` when ``unique_key`` names another column than the model's primary key beside child
    vectors (PRD-D26): the rows are joined to their chunks on the table's key, and the foreign key holds the primary
    key."""
    if unique_key is None:
        return
    names = [unique_key] if isinstance(unique_key, str) else list(unique_key)
    declared = {column.name: column for column in columns}
    if len(names) == 1 and names[0] in declared:
        source = declared[names[0]].source
        # a key of the model itself, not one reached across a relation (under multi-table inheritance its parent's
        # key holds the same values)
        if '__' not in source and _path_field(model, 'unique_key', source, annotated).primary_key:
            return
    raise SchemaError(
        f'unique_key names {", ".join(names)}, and vector_search names child vectors, whose foreign key holds the '
        "model's primary key, which the rows are joined to their chunks on: leave unique_key unset, or name the "
        "primary key's column."
    )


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
    # under multi-table inheritance the model's key is its pointer to the parent, whose key holds the same values
    if not (target.primary_key and issubclass(model, target.model)):
        return f'a reverse foreign key to {target.name}, not to the primary key'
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
    parts = path.split('__')
    current = model
    field: Field[object, object] | ForeignObjectRel | None = None
    for index, part in enumerate(parts):
        field = _field(current, reader, path, part)
        if field.many_to_many or field.one_to_many:
            raise SchemaError(
                f'{reader} reads {path!r} across a many-valued relation, which holds several values per row: name a '
                'single-valued path, or show the values through RowHooks.'
            )
        if index < len(parts) - 1:
            related = field.related_model if field.is_relation else None
            if not isinstance(related, type):
                raise _unknown(reader, path, model)
            current = cast('type[Model]', related)
    return cast('Field[object, object]', field)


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


def _own_field(model: type[Model], name: str, annotations: Mapping[str, Expression]) -> Field[object, object] | None:
    """The field ``name`` of ``model`` itself, or None for a forward path or an annotation, which no table holds, and
    for a field whose model's ``db_table`` is quoted already (``'reports"."document'``, Django's way to name a schema),
    which no plain table name holds."""
    if name in annotations or '__' in name:
        return None
    field = cast('Field[object, object]', model._meta.get_field(name))
    return None if '"' in field.model._meta.db_table else field


def _check_queryset(model: type[Model], queryset: object) -> None:
    """Raise ``TypeError`` for an argument that is no QuerySet, and ``SchemaError`` for one the table cannot serve."""
    if not isinstance(queryset, QuerySet):
        raise TypeError(f'DjangoTable takes a QuerySet of {model.__name__}, not {type(queryset).__name__}.')
    query = cast('_Query', cast('object', queryset.query))
    if queryset.model is not model:
        raise SchemaError(f'The QuerySet is of {queryset.model.__name__}; this table shows {model.__name__}.')
    reshaped = _reshaped(queryset, query)
    if reshaped is not None:
        raise SchemaError(reshaped)
    if _repeats_rows(query):
        raise SchemaError(_REPEATS)


def _rows(queryset: QuerySet[Model], *, grouped: bool) -> QuerySet[Model]:
    """The rows the table selects from: ``queryset`` without its order, or the model's rows whose keys it selects when
    its own SQL would change the table's answer: a join over a many-valued relation (or its own aggregate) would
    multiply or narrow what a ``grouped`` table's aggregates count (#523), and ``DISTINCT ON`` keeps the row its order
    picks, which the table's own order would replace (#524). No manager's filter is added to the keys it selects."""
    query = cast('_Query', cast('object', queryset.query))
    if query.distinct_fields or (grouped and _joins(query)):
        unfiltered: QuerySet[Model] = QuerySet(model=queryset.model, using=queryset.db)  # on the QuerySet's database
        return unfiltered.filter(pk__in=queryset.values('pk'))
    return queryset.order_by()


def _joins(query: _Query) -> bool:
    """Whether ``query`` joins over a many-valued relation, or tables of its own (``extra()``), or groups by an
    aggregate of its own, any of which a ``GROUP BY`` of the table's would read."""
    return query.group_by is not None or bool(query.extra_tables) or any(_repeats(j) for j in query.alias_map.values())


def _groups(model: type[Model], annotations: Mapping[str, Expression]) -> bool:
    """Whether ``annotations`` group the model's rows: one of them aggregates."""
    return cast('_Query', cast('object', model._default_manager.annotate(**annotations).query)).group_by is not None


def _reshaped(queryset: object, query: _Query) -> str | None:
    """Why ``queryset`` gives other rows than its model's, which the table pages and selects itself, if it does."""
    if query.is_sliced or query.combinator:
        return 'The QuerySet is sliced or combined: pass the QuerySet itself; the table pages it.'
    if cast('object', getattr(queryset, '_fields', None)) is not None:
        return (
            "The QuerySet selects rows of its own (values() or values_list()): pass the model's QuerySet; the table "
            'selects the declared columns.'
        )
    return None


def _repeats_rows(query: _Query) -> bool:
    """Whether ``query`` can give a row of its model more than once in the table's rows: it joins over a many-valued
    relation, or tables of its own (``extra()``), and is neither distinct nor grouped. A grouped one (by an aggregate
    annotation) is grouped by the model's fields and the columns the table selects, which ``_annotated`` checks, not
    by a request QuerySet's own annotations: the table does not select those."""
    if query.distinct or query.group_by is not None:
        return False
    return bool(query.extra_tables) or any(_repeats(join) for join in query.alias_map.values())


def _reads_across(query: _Query, expression: object) -> bool:
    """Whether ``expression`` reads, outside an aggregate or a subquery, a column of a table that ``query`` reaches
    over a many-valued relation: the column's table, or one on the way to it, is joined over one."""
    if isinstance(expression, Aggregate | Subquery):
        return False
    alias = cast('str | None', getattr(expression, 'alias', None)) if isinstance(expression, Col) else None
    while alias is not None:
        join = query.alias_map.get(alias)
        if _repeats(join):
            return True
        alias = cast('str | None', getattr(join, 'parent_alias', None))
    sources = cast('_Selected', expression).get_source_expressions()
    return any(_reads_across(query, source) for source in sources if source is not None)


def _repeats(join: object) -> bool:
    """Whether a join of a query can give a row of the model more than once: one over a many-valued relation."""
    field = cast('object', getattr(join, 'join_field', None))
    if field is None:
        return False
    many = bool(getattr(field, 'many_to_many', False) or getattr(field, 'one_to_many', False))
    return many or (bool(getattr(field, 'multiple', False)) and not bool(getattr(field, 'concrete', True)))


class _Query(Protocol):
    """What the table reads of a QuerySet's ``query`` (Django's ``Query``, which its stubs leave thin)."""

    is_sliced: bool
    combinator: str | None
    distinct: bool
    distinct_fields: tuple[str, ...]
    extra_tables: tuple[str, ...]
    alias_map: Mapping[str, object]
    annotations: Mapping[str, object]
    group_by: Sequence[object] | bool | None

    def get_compiler(self, using: str, *, elide_empty: bool = ...) -> _Compiler: ...


class _Compiler(Protocol):
    def as_sql(self) -> tuple[str, Sequence[object]]: ...


# -- the source ---


def _selectable(
    values: QuerySet[Model], vector: str | None = None, *, name: str = 'dtb_rows', binds: str = 'dtb_p'
) -> FromClause:
    """``values``'s SQL as a subquery of typed columns (``_DjangoSQL``): Django's ``%s`` placeholders become named binds
    sent as they are (``NullType``), so each parameter reaches the driver as Django would send it, ``%%`` becomes ``%``,
    and every other character stays as Django wrote it. A QuerySet Django knows selects nothing (``none()``) is
    compiled too, as a condition that never holds, where Django would raise ``EmptyResultSet``. The key column is the
    primary key, the tie-breaker of ``SQLTable``. The vector column, which only the draw reads, is untyped, as the
    distance operator types what it computes, and keyed by its declared path, ``vector``, so that ``vector_search``
    names it and so do the draw's messages. The subquery is ``name``d and its binds named from ``binds``, so that two
    of them, the rows and a query text's (``DjangoTable._text_source``), can meet in one statement."""
    query = cast('_Query', cast('object', values.query))
    sql, params = query.get_compiler(using=values.db, elide_empty=False).as_sql()
    bound = [bindparam(f'{binds}{index}', value, type_=NullType()) for index, value in enumerate(params)]
    typed = [_typed(alias, query.annotations[alias], vector) for alias in query.annotations if alias.startswith('dtb_')]
    return _DjangoSQL(sql, bound).columns(*typed).subquery(name)


def _typed(alias: str, expression: object, vector: str | None) -> ColumnClause[object]:
    """The column ``_selectable`` reads under ``alias``: the key, the vector keyed by its path ``vector``, or a
    declared column's, typed by ``expression``'s output field."""
    if alias == _KEY:
        return SQLColumn(alias, _sql_type(expression), primary_key=True)
    if alias == _VECTOR:
        return SQLColumn(alias, NullType(), key=vector)
    return sql_column(alias, _sql_type(expression))


@final
class _DjangoSQL(TextClause):
    """Django's SQL of a QuerySet, compiled with its ``%s`` placeholders as ``binds`` in order and ``%%`` as ``%``, and
    every other character as Django wrote it. ``text()`` would read a colon before a name as a bind of its own, and
    escaping it cannot give back every literal (#525)."""

    __visit_name__ = 'dtb_django_sql'
    inherit_cache = True  # TextClause's cache key: the SQL and the binds

    def __init__(self, sql: str, binds: Sequence[BindParameter[None]]) -> None:  # pyright: ignore[reportMissingSuperCall]  # TextClause's parses the binds
        self.text = sql
        self.binds: tuple[BindParameter[None], ...] = tuple(binds)
        self._bindparams = {bind.key: bind for bind in binds}


@compiles(_DjangoSQL)
def _compile_django_sql(element: _DjangoSQL, compiler: SQLCompiler, **kw: object) -> str:
    """The SQL as the database runs it: each literal piece as SQLAlchemy writes text (a ``%`` doubled where the
    driver's placeholders use it) and each placeholder as its bind."""
    binds = iter(element.binds)
    pieces = _DJANGO_PLACEHOLDER.split(element.text)  # text, then the captured `%` or `s`, then text, and so on
    as_text = cast('Callable[[str], str]', compiler.post_process_text)  # typed with an unknown parameter
    return ''.join(
        compiler.process(next(binds), **kw) if index % 2 and piece == 's' else as_text(piece)
        for index, piece in enumerate(pieces)
    )


class _Selected(Protocol):
    """A selected expression of a query: its type is its output field's."""

    output_field: Field[object, object]

    def get_source_expressions(self) -> Sequence[object | None]: ...


class _Related(Protocol):
    """A relation's field: its values are those of the field it targets."""

    target_field: Field[object, object]


def _sql_type(expression: object) -> TypeEngine[object]:
    """The SQLAlchemy type of a selected expression, from its Django output field."""
    field = cast('_Selected', expression).output_field
    if field.is_relation:
        field = cast('_Related', cast('object', field)).target_field
    kind = field.get_internal_type()
    maker = _TYPES.get(kind)
    if maker is None:
        raise SchemaError(f'A {kind} is not a type DjangoTable reads: annotate it with a Cast to a plain type.')
    return maker(field)


def _decimal(field: Field[object, object]) -> TypeEngine[object]:
    digits = cast('int | None', getattr(field, 'max_digits', None))
    places = cast('int | None', getattr(field, 'decimal_places', None))
    return cast('TypeEngine[object]', Numeric(digits, places))


def _string(field: Field[object, object]) -> TypeEngine[object]:
    return cast('TypeEngine[object]', String(field.max_length))


def _plain(kind: type[TypeEngine[object]]) -> Callable[[Field[object, object]], TypeEngine[object]]:
    return lambda _: kind()


def _datetime(_: Field[object, object]) -> TypeEngine[object]:
    return cast('TypeEngine[object]', DateTime(timezone=bool(getattr(settings, 'USE_TZ', False))))


#: Django's internal types the table reads, and the SQLAlchemy type of each
_TYPES: dict[str, Callable[[Field[object, object]], TypeEngine[object]]] = {
    'CharField': _string,
    'TextField': _string,
    'SlugField': _string,
    'EmailField': _string,
    'URLField': _string,
    'AutoField': _plain(cast('type[TypeEngine[object]]', Integer)),
    'IntegerField': _plain(cast('type[TypeEngine[object]]', Integer)),
    'PositiveIntegerField': _plain(cast('type[TypeEngine[object]]', Integer)),
    'SmallAutoField': _plain(cast('type[TypeEngine[object]]', SmallInteger)),
    'SmallIntegerField': _plain(cast('type[TypeEngine[object]]', SmallInteger)),
    'PositiveSmallIntegerField': _plain(cast('type[TypeEngine[object]]', SmallInteger)),
    'BigAutoField': _plain(cast('type[TypeEngine[object]]', BigInteger)),
    'BigIntegerField': _plain(cast('type[TypeEngine[object]]', BigInteger)),
    'PositiveBigIntegerField': _plain(cast('type[TypeEngine[object]]', BigInteger)),
    'DecimalField': _decimal,
    'FloatField': _plain(cast('type[TypeEngine[object]]', Float)),
    'BooleanField': _plain(cast('type[TypeEngine[object]]', Boolean)),
    'NullBooleanField': _plain(cast('type[TypeEngine[object]]', Boolean)),
    'DateField': _plain(cast('type[TypeEngine[object]]', Date)),
    'DateTimeField': _datetime,
    'TimeField': _plain(cast('type[TypeEngine[object]]', Time)),
    'UUIDField': _plain(cast('type[TypeEngine[object]]', Uuid)),
}


# -- Django's connection ---

#: Each alias's engine, with the URL it was made for: a new URL (the alias's settings changed) makes a new engine
_ENGINES: dict[str, tuple[URL, Engine]] = {}
_LOCK = threading.Lock()

#: The settings of a Django database that decide which rows its connections see; never its password
_IDENTITY = ('ENGINE', 'HOST', 'PORT', 'NAME', 'USER', 'OPTIONS')


def _engine(alias: str) -> Engine:
    """The engine whose every connection is ``_Connection`` over Django's connection of ``alias`` in the calling
    thread: no pool (each ``connect`` asks Django again), and no reset on return, which would roll Django's transaction
    back."""
    url, options = _dialect(connections[alias])
    with _LOCK:
        held = _ENGINES.get(alias)
        if held is not None and held[0] == url:
            return held[1]

        def creator() -> _Connection:
            connections[alias].ensure_connection()
            return _Connection(alias)

        engine = create_engine(url, creator=creator, poolclass=NullPool, pool_reset_on_return=None, **options)
        _ENGINES[alias] = (url, engine)
        return engine


def _dialect(wrapper: BaseDatabaseWrapper) -> tuple[URL, dict[str, object]]:
    """The SQLAlchemy URL and engine options for Django's database. The URL names the dialect and, as its database,
    a digest of the alias and the settings that decide what the database holds (``_IDENTITY``), so an alias whose
    settings change gets a new engine (``_engine``), and with it a new pool, of which the caches' keys are unless the
    app passes a ``cache_namespace``; the engine never connects by it. SQLite writes ``%s`` binds, which Django's
    SQLite cursor turns into its own; PostgreSQL uses the driver Django uses, without hstore, which would register a
    type on Django's connection; on psycopg2 through ``_DjangoPsycopg2``. MySQL and MariaDB, which Django's MySQL
    backend serves through mysqlclient alone, use ``_DjangoMySQLdb`` under the dialect of the server Django connected
    to.

    Raises:
        SchemaError: the database is not SQLite, PostgreSQL, MySQL or MariaDB.
    """
    settings_dict = cast('Mapping[str, object]', wrapper.settings_dict)
    # The alias too: two aliases of equal settings can be two databases (SQLite's `:memory:`, one per connection)
    identity = repr([wrapper.alias, *(settings_dict.get(name) for name in _IDENTITY)])
    database = hashlib.sha256(identity.encode()).hexdigest()
    match wrapper.vendor:
        case 'sqlite':
            return URL.create('sqlite+pysqlite', database=database), {'paramstyle': 'format'}
        case 'postgresql':
            driver = cast('_Backend', cast('object', wrapper)).Database.__name__  # psycopg or psycopg2
            dialect = 'postgresql+psycopg' if driver == 'psycopg' else f'postgresql+{_PSYCOPG2}'
            return URL.create(dialect, database=database), {'use_native_hstore': False}
        case 'mysql':
            wrapper.ensure_connection()  # `mysql_is_mariadb` reads the open connection, else opens one of its own
            name = 'mariadb' if cast('_MySQLBackend', cast('object', wrapper)).mysql_is_mariadb else 'mysql'
            return URL.create(f'{name}+{_MYSQLDB}', database=database), {}
        case vendor:
            raise SchemaError(
                f'DjangoTable answers from SQLite, PostgreSQL, MySQL and MariaDB; this database is {vendor}. Answer it '
                'with SQLTable over SQLAlchemy (docs/django.md).'
            )


#: The name ``_DjangoPsycopg2`` is registered under, as the driver of a ``postgresql+...`` URL
_PSYCOPG2 = 'dtb_django_psycopg2'


class _DjangoPsycopg2Context(PGExecutionContext_psycopg2):
    """The psycopg2 dialect's execution context, but leaving the connection's notices to Django: its ``post_exec``
    would read and empty them through the cursor's ``connection``."""

    @override
    def post_exec(self) -> None:
        return None


class _DjangoPsycopg2(PGDialect_psycopg2):
    """SQLAlchemy's psycopg2 dialect, but for a connection Django set up: its ``on_connect`` would register UUIDs on
    the connection (``extras.register_uuid``, which psycopg2 refuses on ``_Connection``, and which Django's psycopg2
    backend does for the whole process itself), a client encoding and JSON loaders, none of which the table may
    change on Django's connection."""

    execution_ctx_cls: type[PGExecutionContext_psycopg2] = _DjangoPsycopg2Context
    supports_statement_cache: bool = True

    @override
    def on_connect(self) -> None:
        return None


registry.register(f'postgresql.{_PSYCOPG2}', __name__, _DjangoPsycopg2.__name__)

#: The name ``_DjangoMySQLdb`` is registered under, as the driver of a ``mysql+...`` or ``mariadb+...`` URL
_MYSQLDB = 'dtb_django_mysqldb'


class _DjangoMySQLdb(MySQLDialect_mysqldb):
    """SQLAlchemy's mysqlclient dialect, but for a connection Django set up: its ``on_connect`` would send ``SET NAMES``
    on Django's connection, and the character set is read by SQL instead of by mysqlclient's
    ``character_set_name()``, a call ``_Connection`` does not pass on (SQLAlchemy would warn and assume latin1)."""

    supports_statement_cache: bool = True

    @override
    def on_connect(self) -> Callable[[DBAPIConnection], None]:
        return _dropped

    @override
    def _detect_charset(self, connection: SAConnection) -> str:
        """The connection's character set, which ``character_set_name()`` reads from the same session variable."""
        return str(connection.exec_driver_sql('SELECT @@character_set_client').scalar())


class _DjangoMariaDBMySQLdb(MariaDBDialect, _DjangoMySQLdb):  # pyright: ignore[reportUnsafeMultipleInheritance]  # as SQLAlchemy's own mariadb.loader builds MariaDBDialect_mysqldb
    """``_DjangoMySQLdb`` as SQLAlchemy's ``mariadb`` dialect, as ``mariadb+mysqldb`` makes it."""

    supports_statement_cache: bool = True


registry.register(f'mysql.{_MYSQLDB}', __name__, _DjangoMySQLdb.__name__)
registry.register(f'mariadb.{_MYSQLDB}', __name__, _DjangoMariaDBMySQLdb.__name__)


class _Backend(Protocol):
    """A Django database backend's wrapper: ``Database`` is its driver module."""

    Database: ModuleType


class _MySQLBackend(Protocol):
    """Django's MySQL backend's wrapper, which serves MySQL and MariaDB alike and tells which it is connected to."""

    mysql_is_mariadb: bool


class _Connection:
    """What SQLAlchemy is given as its DBAPI connection: cursors are Django's own (``connections[alias].cursor()``), so
    Django's transaction, error wrapping and query log see every statement; a call that would end, close or change
    Django's connection is dropped (SQLAlchemy's rollback on first connect and on close, a SQLite ``create_function``,
    a psycopg notice handler), and any other call is refused by name, so a SQLAlchemy that starts calling something
    new fails loudly instead of reaching Django's connection."""

    _DROPPED: frozenset[str] = frozenset({'commit', 'rollback', 'close', 'create_function', 'add_notice_handler'})

    def __init__(self, alias: str) -> None:
        object.__setattr__(self, '_alias', alias)

    def cursor(self, *_args: object, **_kwargs: object) -> _Cursor:
        wrapper = connections[cast('str', object.__getattribute__(self, '_alias'))]
        return _Cursor(wrapper.cursor(), sqlite=wrapper.vendor == 'sqlite')

    def __getattr__(self, name: str) -> object:
        if name in self._DROPPED:
            return _dropped
        wrapper = connections[cast('str', object.__getattribute__(self, '_alias'))]
        value = cast('object', getattr(cast('object', wrapper.connection), name))
        if callable(value):
            raise AttributeError(f"DjangoTable does not pass {name}() to Django's connection")
        return value

    @override
    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError(f"DjangoTable does not set {name} on Django's connection")


def _dropped(*_args: object, **_kwargs: object) -> None:
    """A call on Django's connection the table does not pass on."""


class _DjangoCursor(Protocol):
    description: object
    rowcount: int

    def execute(self, sql: str, params: object = ...) -> object: ...
    def fetchone(self) -> Sequence[object] | None: ...
    def fetchmany(self, size: int = ...) -> Sequence[Sequence[object]]: ...
    def fetchall(self) -> Sequence[Sequence[object]]: ...
    def close(self) -> None: ...


class _Cursor:
    """Django's cursor as SQLAlchemy reads it. On SQLite Django reads dates and datetimes into Python values itself
    (``detect_types``), where SQLAlchemy's SQLite types read text: they are given back as their ISO text."""

    def __init__(self, cursor: object, *, sqlite: bool) -> None:
        self._cursor: _DjangoCursor = cast('_DjangoCursor', cursor)
        self._sqlite: bool = sqlite

    @property
    def description(self) -> object:
        return self._cursor.description

    @property
    def rowcount(self) -> int:
        return self._cursor.rowcount

    def execute(self, sql: str, params: object = None) -> object:
        return self._cursor.execute(sql) if params is None else self._cursor.execute(sql, params)

    def fetchone(self) -> Sequence[object] | None:
        row = self._cursor.fetchone()
        return _as_text(row) if self._sqlite and row is not None else row

    def fetchmany(self, size: int | None = None) -> Sequence[Sequence[object]]:
        rows = self._cursor.fetchmany() if size is None else self._cursor.fetchmany(size)
        return [_as_text(row) for row in rows] if self._sqlite else rows

    def fetchall(self) -> Sequence[Sequence[object]]:
        rows = self._cursor.fetchall()
        return [_as_text(row) for row in rows] if self._sqlite else rows

    def close(self) -> None:
        self._cursor.close()


def _as_text(row: Sequence[object]) -> tuple[object, ...]:
    return tuple(_iso(value) for value in row)


def _iso(value: object) -> object:
    match value:
        case datetime():
            return value.isoformat(' ')
        case date() | time():
            return value.isoformat()
        case _:
            return value
