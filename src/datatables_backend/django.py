"""DataTables from a Django QuerySet, answered by the SQL backend on Django's own connection (PRD-J1, #442).

    books = DjangoTable(Book, [Column('title'), Column('author', field='author__name')])
    response = books.fetch_sync(params, Book.objects.filter(owner=request.user))

The request's QuerySet is the source: its managers, filters and permissions apply, and the table compiles it as a
subquery of the declared columns and runs ``SQLTable`` over it, so every SQL rule of the library holds alike. The
statements run through Django's own cursor, so Django's transaction, exception types and query log see them, and
nothing of SQLAlchemy reaches Django's connection but cursors (``_Connection``).
"""

from __future__ import annotations

from collections.abc import Collection
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import replace
from functools import partial
from typing import TYPE_CHECKING
from typing import SupportsFloat
from typing import cast

from asgiref.sync import sync_to_async
from django.db import connections
from django.db.models import BooleanField
from django.db.models import Expression
from django.db.models import ExpressionWrapper
from django.db.models import F
from django.db.models import Model
from django.db.models import Q
from django.db.models import QuerySet

from ._django.child_text import ChildTexts
from ._django.child_text import child_texts
from ._django.child_text import matched_rows
from ._django.connection import django_engine
from ._django.connection import without_a_server
from ._django.declaration import REFUSED_TEXT
from ._django.declaration import annotated_fields
from ._django.declaration import annotations_group
from ._django.declaration import annotations_window
from ._django.declaration import check_full_text
from ._django.declaration import check_path
from ._django.declaration import check_queryset
from ._django.declaration import check_store
from ._django.declaration import django_pair
from ._django.declaration import key_beside_the_primary_key
from ._django.declaration import on_one_database
from ._django.declaration import own_vector
from ._django.declaration import probe_names
from ._django.declaration import queryset_rows
from ._django.declaration import reads_across
from ._django.declaration import selected_text
from ._django.declaration import stored_under
from ._django.declaration import under_other_names
from ._django.declaration import vector_location
from ._django.nearest import NearestChild
from ._django.nearest import nearest_child
from ._django.source import KEY
from ._django.source import TEXT_MATCH
from ._django.source import TEXT_SCORE
from ._django.source import VECTOR
from ._django.source import Apart
from ._django.source import DjangoQuery
from ._django.source import StoredVector
from ._django.source import selectable
from ._django.source import selected
from ._django.sql_text import expression_holds_text
from ._django.sql_text import holds_sql_text
from ._lists import MAX_OPTIONS
from ._meaning import query_vector as checked_query_vector
from ._meaning import read_query_text
from ._meaning import refused_query_text
from ._meaning import text_top_k
from ._sqlalchemy.running import UNKEPT
from .cache import check_cache_namespace
from .cache import has_a_method_replaced
from .columns import Column
from .columns import FullTextSearch
from .columns import VectorSearch
from .protocol import DTParams
from .protocol import DTResponse
from .protocol import SchemaError
from .rows import RowHooks
from .rows import check_row_hooks
from .sqlalchemy import ChildText
from .sqlalchemy import ChildVectors
from .sqlalchemy import SQLTable

if TYPE_CHECKING:
    from sqlalchemy import ColumnElement
    from sqlalchemy import FromClause

    from .cache import OptionsCache
    from .cache import TotalStore

__all__ = ['DjangoTable']


def _unkept(alias: str) -> dict[str, str]:
    """The execution option that keeps this request out of the caches, where something of the app's may add the user's
    tenant to each statement of Django's connection (PRD-C15)."""
    connection = connections[alias]
    if connection.execute_wrappers:
        return {UNKEPT: 'an execute_wrapper of the connection, as a tracing tool may set too'}
    return {UNKEPT: "a method replaced on Django's connection"} if has_a_method_replaced(connection) else {}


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
        full_text_search: As for ``SQLTable``, a ``FullTextSearch``, whose ``query`` takes the
            text and returns a pair of Django expressions over the QuerySet's fields and ``annotations``: the match
            condition (a ``Q`` or a boolean expression) and the score, a higher score ranking better, such as
            ``SearchRank`` (PRD-F50). It is called on each request with a query text, which Django binds, and once here
            with a text of its own, to check what it returns. Raises ``TypeError`` unless a ``FullTextSearch`` or None,
            or when the query raises or returns no pair (here and on a request; the message names only the exception's
            type), ``ValueError`` when its ``top_k`` is other than ``vector_search``'s, and
            ``SchemaError`` when it reads across a many-valued relation without ``child_text``, which would repeat rows.
        nearest_child_columns: Beside child vectors, ``Column``s of the related model, each a field across
            ``vector_search``'s relation (``Column('chunk_text', field='chunks__text')``) shown as a row field holding
            that field of the row's nearest child row, as ``ChildVectors(columns=...)`` (PRD-D26, #682); a tie goes to
            the lower primary key of the related model. ``TypeError`` unless a sequence of ``Column`` beside child
            vectors, ``ValueError`` for a flag a child column may not set, and ``SchemaError`` for a path that is not
            the relation and a field of the related model, a field Django converts in Python or of a type the table
            does not read, or a related model whose primary key is several columns.
        nearest_child_filter: Beside child vectors, a ``Q`` over the related model that keeps the child rows the draw
            ranks and the nearest child row shown alike (#682), such as ``Q(hidden=False)``. ``TypeError`` unless a
            ``Q`` beside child vectors, and ``SchemaError`` when it is no filter of the related model or crosses a
            many-valued relation of it.
        child_text: Beside ``full_text_search``, the name of one many-valued relation of the model whose rows hold the
            texts, a reverse foreign key or a many-to-many as a QuerySet filter names it (``'chunks'``), as
            ``SQLTable``'s ``ChildText`` (PRD-F50, #678): the query's pair is then over the related model's own fields,
            and a row scores as its best-matching related row, the related rows read through the related model's
            default manager on the request QuerySet's database. ``TypeError`` unless a ``str`` beside
            ``full_text_search``; ``SchemaError`` for a name that is no reverse foreign key or many-to-many of the
            model (a field, a forward foreign key, a reverse one-to-one, a path of several hops) or a
            GenericRelation, for a ``unique_key`` other than the primary key, and, when the table is built and on each
            request, for a pair that reads no field of the related model or aggregates.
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
        nearest_child_columns: Sequence[Column] = (),
        nearest_child_filter: Q | None = None,
        child_text: str | None = None,
    ) -> None:
        self._model: type[Model] = model
        self._annotations: dict[str, Expression] = dict(annotations or {})
        self._columns: tuple[Column, ...] = tuple(columns)
        self._aliases: dict[str, str] = {column.name: f'dtb_c{index}' for index, column in enumerate(self._columns)}
        check_store(total_cache)
        selected = annotated_fields(model, self._annotations)
        #: What tells the rows apart beside a primary key that may name several
        self._keys: dict[str, Apart] | None = key_beside_the_primary_key(
            model, self._columns, self._aliases, unique_key, self._annotations
        )
        #: Whether an annotation aggregates, so that the table groups each row's related values
        self._grouped: bool = annotations_group(model, self._annotations)
        #: Whether an annotation holds SQL text, which names the tables of the rows' own statement
        self._written: bool = any(map(expression_holds_text, self._annotations.values()))
        self._windowed: bool = annotations_window(model, self._annotations)
        for column in self._columns:
            check_path(model, column, selected)
        vector, child = vector_location(model, vector_search, self._columns, unique_key, selected)
        #: The declaration, passed to SQLTable as it is (one that is no VectorSearch, SQLTable refuses), and the vector
        #: column's path, read under `VECTOR` for a request with a query vector only
        self._vector_search: VectorSearch | None = vector_search
        self._vector: str | None = vector
        #: The model's table that holds the vector field itself (``own_vector``), None where none does
        self._stored: StoredVector | None = own_vector(model, vector, self._annotations)
        #: Where the vectors are when ``vector_search``'s path crosses a reverse foreign key (PRD-D26), else None
        self._child: ChildVectors | None = child
        #: The nearest child's columns and filter (#682), None for neither: each request reads its child rows by them
        self._nearest: NearestChild | None = nearest_child(
            model, (vector_search, child), nearest_child_columns, nearest_child_filter
        )
        self._full_text: FullTextSearch[tuple[object, object]] | None = check_full_text(full_text_search, vector_search)
        #: The related rows whose texts rank each row (#678), None when the texts are the rows' own
        self._child_texts: ChildTexts | None = child_texts(
            model, (child_text, full_text_search), self._columns, (unique_key, selected)
        )
        #: The row hooks by whether a request has a query vector: without one its SQLTable has no ``vector_search``,
        #: so the distance field and the nearest child's columns are None first, and every row carries them as under a
        #: query vector (#602, #682)
        self._hooks: dict[bool, RowHooks | None] = {
            True: row_hooks,
            False: _without_fields(row_hooks, _field_names(vector_search, self._nearest)),
        }
        self._sql_table: partial[SQLTable] = partial(
            SQLTable,
            unique_key=unique_key,
            total_cache=total_cache,
            max_options=max_options,
            options_cache=options_cache,
            searchbuilder_options=searchbuilder_options,
            max_filtered_count=max_filtered_count,
        )
        # the declarations are checked once, as SQLTable checks them: the full-text query with a text of its own
        with without_a_server():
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
        """Answer one request from ``queryset``, which selects the rows the request may see. ``cache_namespace`` says
        whose data the table's caches keep, which keep nothing without it (PRD-C15). ``ranked`` is a
        list of row keys, best first, as ``SQLTable.fetch`` takes it (PRD-F48, PRD-O9): the key is the table's unique
        key, else the model's primary key. ``query_vector`` is a vector to rank the rows by, on a table built with
        ``vector_search``, as ``SQLTable.fetch`` takes it (PRD-F49). ``query_text`` is the user's text, ranked alone
        or fused with a ``query_vector``, on a table built with ``full_text_search``, as ``SQLTable.fetch`` takes it
        (PRD-F50).

        Raises:
            TypeError: ``queryset`` is no QuerySet, ``cache_namespace`` is no ``str``, ``ranked`` is refused for the
                key column, is no sequence, is text or bytes, or holds a key that is no row key, or ``query_vector``
                is given on a table without ``vector_search`` or is refused, or ``query_text`` is refused, as
                ``SQLTable.fetch`` says; or ``full_text_search``'s query raises or returns no pair for the text.
            ValueError: ``cache_namespace`` is empty, ``ranked`` holds a key ``SQLTable.fetch`` refuses with it (a
                whole number outside the key column's range, among others) or more than 256 different keys, the
                unique key has several columns, or ``query_vector`` holds a value ``SQLTable.fetch`` refuses.
            SchemaError: the table cannot serve ``queryset``: another model's, a sliced or combined one, one of
                ``values()``, or one that joins over a many-valued relation without ``distinct()`` or an aggregate; or
                Django's database is not one the table answers (SQLite, PostgreSQL, MySQL, MariaDB); or
                ``query_vector`` is given on another database than PostgreSQL.
        """
        namespace = check_cache_namespace(cache_namespace)
        declared = self._full_text is not None
        vector = query_vector is not None
        text = read_query_text(query_text, declared=declared, ranked=ranked is not None)
        queryset = on_one_database(queryset)
        table = self._table(queryset, vector=vector, text=text)
        if vector:
            # the app's mistakes with the vector itself first, as SQLTable finds them before a database's refusal
            # (PRD-D25); a unique key of several columns is SQLTable's to refuse, after the database's refusal here
            _ = checked_query_vector(query_vector, self._vector_search, ranked=ranked is not None)
            _check_vector_database(queryset.db)
        with django_engine(queryset.db).connect() as opened:
            return table.fetch_sync(
                params,
                opened.execution_options(**_unkept(queryset.db)),
                cache_namespace=namespace and f'{namespace} of {queryset.db}',  # two aliases may be two databases
                ranked=ranked,
                query_vector=query_vector,
                query_text=text,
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
        queryset = on_one_database(queryset)
        table = self._checked(queryset, self._vector_search)
        _check_vector_database(queryset.db)
        with django_engine(queryset.db).connect() as connection:
            return table.check_vector_search_sync(connection)

    async def check_vector_search(self, queryset: QuerySet[Model], /) -> bool:
        """``check_vector_search_sync`` in a worker thread, as ``fetch`` runs ``fetch_sync``."""
        return await sync_to_async(self.check_vector_search_sync)(queryset)

    def _checked(self, queryset: QuerySet[Model], declaration: VectorSearch) -> SQLTable:
        """The SQLTable the declaration check runs on: over the table of the model that holds the field, under the
        field's column, where ``declaration`` names a field of the model itself; else the one that answers a query
        vector, whose source is a select, so the check says the column is not checked. Child vectors are checked in the
        related model's table, whatever filter a request reads."""
        if self._stored is None:
            return self._table(queryset, vector=True, nearest=False)
        check_queryset(self._model, queryset)
        _, key, vectors = self._stored
        table = cast('FromClause', key.table)
        return SQLTable(table, [Column(key.key)], vector_search=replace(declaration, field=vectors.key))

    def _table(
        self, queryset: QuerySet[Model], *, vector: bool, text: str | None = None, nearest: bool = True
    ) -> SQLTable:
        """The SQLTable that answers a request from ``queryset``; with ``vector``, a request with a query vector (and
        the declaration's check), it selects the vector column and takes ``vector_search``. Without, neither: a
        ``distinct()`` QuerySet or an aggregating annotation would carry the vector through every statement. With a
        query ``text``, it selects the text's match condition and score, and takes them as its ``full_text_search``.
        Child vectors are read with the nearest child's columns and filter (#682), unless not ``nearest``: in the
        related model's table, for ``check_vector_search``. A probe of the nearest rows reads the vector field's own
        table (PRD-C21), but not for a source that is distinct or grouped, which every draw computes in full."""
        columns = [replace(column, field=self._aliases[column.name]) for column in self._columns]
        vector_path = self._vector if vector else None
        values = self._values(queryset, vector_path)
        source = selectable(values, vector_path, stored=stored_under(values, self._stored, self._vector))
        text_search, texts = self._full_text_of(queryset, source, text)
        return self._sql_table(
            source,
            columns,
            row_hooks=self._hooks[vector],
            vector_search=self._vector_search if vector else None,
            full_text_search=text_search,
            child_vectors=self._children(queryset, nearest=nearest) if vector else None,
            child_text=texts,
        )

    def _children(self, queryset: QuerySet[Model], *, nearest: bool) -> ChildVectors | None:
        """The child vectors a request with a query vector reads: with the nearest child's columns or filter, the
        related model's rows as Django's SQL selects them on ``queryset``'s database, else (or not ``nearest``) the
        related model's table."""
        if self._nearest is None or not nearest:
            return self._child
        return self._nearest.children(queryset.db)

    def _full_text_of(
        self, queryset: QuerySet[Model], source: FromClause, text: str | None
    ) -> tuple[FullTextSearch[tuple[ColumnElement[bool], ColumnElement[object]]] | None, ChildText | None]:
        """SQLTable's full-text search for a request's ``text`` over ``source``: the text's match and score
        (``_text_source``), and under ``child_text`` the related rows they are of, each with its row's key (#678); for
        a text the request refuses (``refused_query_text``), one SQLTable answers before reading it, so the app's query
        never sees it; none without a text."""
        if not text or self._full_text is None:
            return None, None
        if refused_query_text(text):
            return REFUSED_TEXT, None
        return self._matched(source, self._text_source(queryset, text))

    def _matched(
        self, source: FromClause, texts: FromClause
    ) -> tuple[FullTextSearch[tuple[ColumnElement[bool], ColumnElement[object]]], ChildText | None]:
        top_k = text_top_k(cast('FullTextSearch[object]', self._full_text), self._vector_search)
        if self._child_texts is not None:  # the related rows hold the primary key alone
            return selected_text(source, texts, top_k), ChildText(texts, KEY)
        return selected_text(source, texts, top_k, self._keys or ()), None

    def _text_source(self, queryset: QuerySet[Model], text: str) -> FromClause:
        """A query text's match condition and score by row key, as the app's ``query`` builds them, in a subquery of
        their own (PRD-F50): the rows' source holds no bound text, so the total's and the lists' cache keys do not
        change with it. Under ``child_text``, those of each related row on ``queryset``'s database (``ChildTexts``).

        Raises:
            TypeError: the app's query raises or returns no pair (``django_pair``).
            SchemaError: they read across a many-valued relation, which would repeat a row; or, under ``child_text``,
                they read no field of the related model, or aggregate.
        """
        full_text = cast('FullTextSearch[tuple[object, object]]', self._full_text)
        match, score = django_pair(full_text, text)
        if self._child_texts is not None:
            return self._child_texts.texts(queryset.db, (match, score))
        wrapped = ExpressionWrapper(cast('Expression', match), output_field=BooleanField())
        # the rows as `_values` reads them
        rows = self._rows_of(queryset).annotate(**self._annotations)
        values = matched_rows(rows, {KEY: F('pk'), **(self._keys or {}), TEXT_MATCH: wrapped, TEXT_SCORE: score})
        query = cast('DjangoQuery', cast('object', values.query))
        if any(reads_across(query, query.annotations[alias]) for alias in (TEXT_MATCH, TEXT_SCORE)):
            raise SchemaError(
                "full_text_search's query reads across a many-valued relation, so it repeats rows: rank by the model's "
                "own fields, or name the relation as child_text='chunks' and rank by the related model's own fields, "
                'so that a row scores as its best related row.'
            )
        return selectable(values, name='dtb_text', binds='dtb_t')

    def _rows_of(self, queryset: QuerySet[Model]) -> QuerySet[Model]:
        return queryset_rows(queryset, self._keys, grouped=self._grouped, windowed=self._windowed)

    def _values(self, queryset: QuerySet[Model], vector: str | None) -> QuerySet[Model]:
        """``queryset``'s rows as the declared columns' values and the key, and the ``vector`` path if any, under their
        aliases."""
        check_queryset(self._model, queryset)
        sources = {self._aliases[column.name]: column.source for column in self._columns} | {KEY: 'pk'}
        if vector is not None:
            sources[VECTOR] = vector
        rows = self._rows_of(queryset)
        expressions = selected(cast('DjangoQuery', cast('object', rows.query)), sources)
        values = cast('QuerySet[Model]', rows.annotate(**self._annotations).values(**expressions))
        query = cast('DjangoQuery', cast('object', queryset.query))
        return self._apart(queryset, values) if query.distinct_fields or holds_sql_text(query) else values

    def _apart(self, queryset: QuerySet[Model], values: QuerySet[Model]) -> QuerySet[Model]:
        """``values``, in which the SQL text of ``queryset`` reads no table of the rows'."""
        if not self._written:
            return under_other_names(values)
        probe_names(queryset)
        return values


def _check_vector_database(alias: str) -> None:
    """Raises ``SchemaError`` for a search by meaning on another database of Django's than PostgreSQL (PRD-D25), whether
    or not ``SQLTable`` runs one there: pgvector's is the one vector field ``DjangoTable`` is tested with."""
    vendor = connections[alias].vendor
    if vendor != 'postgresql':
        raise SchemaError(
            f'DjangoTable runs a search by meaning on PostgreSQL with pgvector alone, and the vendor of this database '
            f'is {vendor!r}: answer the table through SQLTable over SQLAlchemy, which runs one on other databases too.'
        )


def _field_names(vector_search: VectorSearch | None, nearest: NearestChild | None) -> tuple[str, ...]:
    """The row fields of a search by meaning, in the order a row carries them: ``vector_search``'s ``distance_column``,
    then the nearest child's columns (#602, #682)."""
    name = vector_search.distance_column if isinstance(vector_search, VectorSearch) else None
    shown = () if nearest is None else tuple(column.name for column, _ in nearest.columns)
    return (*(() if name is None else (name,)), *shown)


def _without_fields(row_hooks: RowHooks | None, names: tuple[str, ...]) -> RowHooks | None:
    """``row_hooks`` for a request without a query vector (#602, #682): each row takes the fields ``names`` as None, in
    their order, before the app's ``shape`` sees it; without fields as they are. A ``row_hooks`` that is no
    ``RowHooks`` is left to SQLTable's ``TypeError``."""
    if not names or not isinstance(row_hooks, RowHooks | None):  # pyright: ignore[reportUnnecessaryIsInstance]  # an app's mistake
        return row_hooks
    hooks = check_row_hooks(row_hooks)
    shape = hooks.shape
    empty = dict.fromkeys(names)

    def filled(row: dict[str, object]) -> dict[str, object]:
        with_fields = {**row, **empty}
        return shape(with_fields) if shape else with_fields

    return replace(hooks, shape=filled)
