"""A QuerySet as a SQLAlchemy source: Django's SQL of its values as a subquery of typed columns."""

from __future__ import annotations

from collections.abc import Callable
from collections.abc import Iterable
from collections.abc import Iterator
from collections.abc import Mapping
from collections.abc import Sequence
from collections.abc import Sized
import re
from typing import TYPE_CHECKING
from typing import Protocol
from typing import cast
from typing import final
from typing import override

from django.conf import settings
from django.core.exceptions import EmptyResultSet
from django.core.exceptions import FieldError
from django.core.exceptions import SynchronousOnlyOperation
from django.core.exceptions import ValidationError
from django.db import connections
from django.db.models import Aggregate
from django.db.models import Expression
from django.db.models import F
from django.db.models import Func
from django.db.models.expressions import Col
from django.db.models.sql import Query
from django.db.models.sql.constants import INNER
from sqlalchemy import BigInteger
from sqlalchemy import Boolean
from sqlalchemy import Column as SQLColumn
from sqlalchemy import Date
from sqlalchemy import DateTime
from sqlalchemy import Double
from sqlalchemy import Integer
from sqlalchemy import Numeric
from sqlalchemy import SmallInteger
from sqlalchemy import String
from sqlalchemy import TextClause
from sqlalchemy import Time
from sqlalchemy import Uuid
from sqlalchemy import bindparam
from sqlalchemy.dialects import mysql
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.sql import column as sql_column
from sqlalchemy.types import NullType

from .._sqlalchemy.inside import Origin
from ..protocol import SchemaError
from .connection import is_building

if TYPE_CHECKING:
    from django.db.backends.base.base import BaseDatabaseWrapper
    from django.db.models import Field
    from django.db.models import Model
    from django.db.models import QuerySet
    from django.db.models.expressions import BaseExpression
    from sqlalchemy import BindParameter
    from sqlalchemy import ColumnClause
    from sqlalchemy import FromClause
    from sqlalchemy.sql.compiler import SQLCompiler
    from sqlalchemy.sql.elements import KeyedColumnElement
    from sqlalchemy.types import TypeEngine

#: The column of the subquery that holds the row's primary key: the tie-breaker of every order (PRD-O3) unless the
#: table names a unique key
KEY = 'dtb_key'
#: The alias of the declared vector column (PRD-D25), selected for the draw and never shown
VECTOR = 'dtb_vector'
#: The aliases of a query text's match condition and score (PRD-F50), selected for the text half only
TEXT_MATCH = 'dtb_text_match'
TEXT_SCORE = 'dtb_text_score'

#: Django's SQL placeholders: ``%s`` for a parameter and ``%%`` for a percent sign
_DJANGO_PLACEHOLDER = re.compile(r'%(%|s)')

#: ``Origin.stored``: the select's name for the value a probed row is found again by, and a table's columns of that
#: value and of the vector
type StoredVector = tuple[str, KeyedColumnElement[object], KeyedColumnElement[object]]


class _Where(Sized, Protocol):
    """A query's conditions, and whether one reads a window function or an aggregate."""

    contains_over_clause: bool
    contains_aggregate: bool


class DjangoQuery(Protocol):
    """What the table reads of a QuerySet's ``query`` (Django's ``Query``, which its stubs leave thin)."""

    model: type[Model]
    base_table: str | None
    where: _Where
    is_sliced: bool
    combinator: str | None
    distinct: bool
    distinct_fields: tuple[str, ...]
    extra_tables: tuple[str, ...]
    alias_map: Mapping[str, object]
    alias_refcount: Mapping[str, int]
    annotations: Mapping[str, object]
    annotation_select: Mapping[str, object]
    group_by: Sequence[object] | bool | None

    def chain(self) -> DjangoQuery: ...
    def is_empty(self) -> bool: ...
    def bump_prefix(self, _other: DjangoQuery, /) -> None: ...
    def get_compiler(
        self, using: str | None = ..., connection: BaseDatabaseWrapper | None = ..., *, elide_empty: bool = ...
    ) -> _Compiler: ...


#: What Django raises for an expression of an unknown field, or with a value its field or lookup refuses
REFUSED = (FieldError, ValidationError, TypeError, ValueError, AttributeError, OverflowError)


class _Compiler(Protocol):
    #: What it selects, once it wrote its SQL: each expression, its SQL and its alias
    select: Sequence[tuple[object, object, str]]

    def as_sql(self, **_how: bool) -> tuple[str, Sequence[object]]: ...


class _AsksTheServerError(Exception):
    """Django cannot write this SQL without asking the server."""


def written(query: DjangoQuery, alias: str) -> tuple[str, Sequence[object]]:
    """Django's SQL of ``query`` for the database ``alias``, and its parameters. While a table is built, none for a
    query about which Django asks the server (its settings for an aggregate on MySQL, its version for some functions),
    or which it finds to be empty: the first request writes it."""
    if not is_building():
        return query.get_compiler(using=alias, elide_empty=False).as_sql()
    apart = connections.create_connection(alias)
    apart.connect = _refuse_to_connect
    try:
        return query.get_compiler(connection=apart, elide_empty=False).as_sql()
    except (_AsksTheServerError, SynchronousOnlyOperation, EmptyResultSet):
        return '', ()


def _refuse_to_connect() -> None:
    raise _AsksTheServerError


class Apart(Func):
    """A path under ``alias``: its SQL is the path's own, and it equals no other alias's expression of that path."""

    def __init__(self, path: str | F | Expression, alias: str) -> None:
        super().__init__(path, template='%(expressions)s', alias=alias)

    @override
    def get_group_by_cols(self) -> list[BaseExpression]:
        """The path's own: a window function is grouped by what it reads, not by itself."""
        return cast('BaseExpression', self.get_source_expressions()[0]).get_group_by_cols()


def selected(query: DjangoQuery, sources: Mapping[str, str]) -> Mapping[str, F | Func]:
    """The expression by which each alias of ``sources`` selects its path. Under a filter on a window function Django
    wraps the SQL in a select of its own that names each expression once, so of two aliases of one (the key, which a
    column shows too) one would be missing: there each is an expression apart."""
    if query.where.contains_over_clause:
        return {alias: Apart(path, alias) for alias, path in sources.items()}
    return {alias: F(path) for alias, path in sources.items()}


def selectable(
    values: QuerySet[Model],
    vector: str | None = None,
    *,
    name: str = 'dtb_rows',
    binds: str = 'dtb_p',
    stored: StoredVector | None = None,
) -> FromClause:
    """``values``'s SQL as a subquery of typed columns (``_DjangoSQL``): Django's ``%s`` placeholders become named binds
    sent as they are (``NullType``), so each parameter reaches the driver as Django would send it, ``%%`` becomes ``%``,
    and every other character stays as Django wrote it. A QuerySet Django knows selects nothing (``none()``) is
    compiled too, as a condition that never holds, where Django would raise ``EmptyResultSet``. The key column is the
    primary key, the tie-breaker of ``SQLTable``. The vector column, which only the draw reads, is untyped, as the
    distance operator types what it computes, and keyed by its declared path, ``vector``, so that ``vector_search``
    names it and so do the draw's messages. The subquery is ``name``d and its binds named from ``binds``, so that two
    of them, the rows and a query text's (``DjangoTable._text_source``), can meet in one statement.
    ``stored`` is what a probe of the nearest rows reads (``Origin.stored``), and ``_leaves_out`` says whether the SQL
    leaves rows out (PRD-C21)."""
    query = cast('DjangoQuery', cast('object', values.query))
    sql, params = written(query, values.db)
    bound = [bindparam(f'{binds}{index}', value, type_=NullType()) for index, value in enumerate(params)]
    typed = _columns(query, connections[values.db].vendor, vector)
    managed = cast('type[Model]', query.model._meta.concrete_model)._meta.managed
    never_null = _never_null(query) if managed else frozenset[str]()
    origin = Origin(_leaves_out(query), stored, query.model._meta.db_table, never_null)
    return _DjangoSQL(sql, bound, origin).columns(*typed).subquery(name)


def _columns(query: DjangoQuery, vendor: str, vector: str | None) -> list[ColumnClause[object]]:
    selected = ((alias, read) for alias, read in query.annotations.items() if alias.startswith('dtb_'))
    return [_typed(alias, read, vector, vendor) for alias, read in selected]


def _never_null(query: DjangoQuery) -> frozenset[str]:
    """The aliases that read a field of the model's own table declared without ``null=True``. A field across a relation
    can be NULL where the related row is missing. Not to be asked of an unmanaged model, whose view may give what the
    model does not say."""
    selected = ((alias, read) for alias, read in query.annotations.items() if alias.startswith('dtb_'))
    return frozenset(alias for alias, read in selected if _is_filled(read, query.base_table))


def _is_filled(read: object, table: str | None) -> bool:
    if type(read) is not Col:  # a field's own, whose SQL may give NULL, included
        return False
    field, alias = (cast('object', getattr(read, name)) for name in ('target', 'alias'))
    # Django writes no NOT NULL for a GeneratedField, whatever its `null` says
    filled = not cast('Field[object, object]', field).null and not getattr(field, 'generated', False)
    return alias == table and filled


def _leaves_out(query: DjangoQuery) -> bool:
    """Whether the compiled ``query`` can leave out rows of the table its vectors are in: by a condition, a
    ``DISTINCT``, a table of its own (``extra()``) or an inner join, by which Django reads a parent's table under
    multi-table inheritance and a relation that is not null; for a model that inherits a table at all, whose rows are
    some of its parent's; and for a vector read across a relation, whose table holds rows no row of the model names."""
    inherits = cast('type[Model]', query.model._meta.concrete_model)._meta.parents  # a proxy's names its own model
    return any(map(bool, (query.where, query.distinct, query.extra_tables, inherits))) or _joins_out(query)


def _joins_out(query: DjangoQuery) -> bool:
    """Whether the compiled ``query`` joins a table by an inner join (one no column reads, which a path to a foreign
    key's own column leaves behind, is not written), or reads the vector from a joined one."""
    written = [join for alias, join in query.alias_map.items() if query.alias_refcount[alias]]
    return any(getattr(join, 'join_type', None) == INNER for join in written) or not _on_the_model(query)


def _on_the_model(query: DjangoQuery) -> bool:
    """Whether the vector, where one is selected, is read from the model's own table alone."""
    if VECTOR not in query.annotations:
        return True
    read = cast('Selected', query.annotations[VECTOR]).flatten()
    return all(getattr(each, 'alias', None) == query.base_table for each in read if isinstance(each, Col))


def _typed(alias: str, expression: object, vector: str | None, vendor: str) -> ColumnClause[object]:
    """The column ``selectable`` reads under ``alias``: the key, the vector keyed by its path ``vector``, or a
    declared column's, typed by ``expression``'s output field."""
    if alias == KEY:
        return SQLColumn(alias, _sql_type(expression, vendor), primary_key=True)
    if alias == VECTOR:
        return SQLColumn(alias, NullType(), key=vector)
    return sql_column(alias, _sql_type(expression, vendor))


@final
class _DjangoSQL(TextClause):
    """Django's SQL of a QuerySet, compiled with its ``%s`` placeholders as ``binds`` in order and ``%%`` as ``%``, and
    every other character as Django wrote it. ``text()`` would read a colon before a name as a bind of its own, and
    escaping it cannot give back every literal (#525)."""

    __visit_name__ = 'dtb_django_sql'
    inherit_cache = True  # TextClause's cache key: the SQL and the binds

    def __init__(self, sql: str, binds: Sequence[BindParameter[None]], origin: Origin) -> None:  # pyright: ignore[reportMissingSuperCall]  # TextClause's parses the binds
        self.text = sql
        #: What ``SQLTable`` cannot read from the text (PRD-C21)
        self.origin: Origin = origin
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


class Selected(Protocol):
    """A selected expression of a query: its type is its output field's."""

    output_field: Field[object, object]
    contains_over_clause: bool

    def get_source_expressions(self) -> Sequence[object | None]: ...
    def get_external_cols(self) -> Sequence[object]: ...  # of a subquery alone
    def flatten(self) -> Iterator[object]: ...


class _Related(Protocol):
    """A relation's field: its values are those of the field it targets."""

    target_field: Field[object, object]


def unread_kind(field: Field[object, object]) -> str | None:
    """The internal type of ``field`` (of the field it targets, for a relation) when the table reads no value of it,
    else None."""
    kind = _held(field).get_internal_type()
    return None if kind in _TYPES else kind


def _held(field: Field[object, object]) -> Field[object, object]:
    """The field whose values ``field`` holds: the one it targets, for a relation."""
    return cast('_Related', cast('object', field)).target_field if field.is_relation else field


def _sql_type(expression: object, vendor: str) -> TypeEngine[object]:
    """The SQLAlchemy type of a selected expression on the database ``vendor``, from its Django output field."""
    field = _held(cast('Selected', expression).output_field)
    kind = field.get_internal_type()
    maker = _TYPES.get(kind)
    if maker is None:
        raise SchemaError(f'A {kind} is not a type DjangoTable reads: annotate it with a Cast to a plain type.')
    held = maker(field)
    if not isinstance(held, Integer):
        return held
    # a sum over a small integer field has that field's type and may hold more
    if _aggregates(expression):
        return cast('TypeEngine[object]', BigInteger())
    return _HELD.get(vendor, {}).get(kind, held) if _is_a_column(expression) else held


def _is_a_column(expression: object) -> bool:
    read = expression.get_source_expressions()[0] if isinstance(expression, Apart) else expression
    return isinstance(read, Col)


def _aggregates(expression: object) -> bool:
    """Whether an aggregate is anywhere in ``expression``, also in a window or a subquery, whose own flag denies it."""
    if isinstance(expression, Aggregate):
        return True
    query = cast('object', getattr(expression, 'query', expression))
    if isinstance(query, Query):
        inside = cast('DjangoQuery', cast('object', query)).annotations.values()
    else:
        inside = cast('Callable[[], Iterable[object]]', getattr(expression, 'get_source_expressions', list))()
    return any(map(_aggregates, inside))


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


#: Django's internal types the table reads, and the SQLAlchemy type of each. A field reports its type with
#: ``get_internal_type()``: an ``EmailField`` or a ``URLField`` reports ``CharField``
_TYPES: dict[str, Callable[[Field[object, object]], TypeEngine[object]]] = {
    'CharField': _string,
    'TextField': _string,
    'SlugField': _string,
    'AutoField': _plain(cast('type[TypeEngine[object]]', Integer)),
    'IntegerField': _plain(cast('type[TypeEngine[object]]', Integer)),
    # wide enough for what an expression over a positive field makes of it, as `Coalesce('n', Value(-1))`; the range of
    # a column itself is the database's (`_HELD`)
    'PositiveIntegerField': _plain(cast('type[TypeEngine[object]]', BigInteger)),
    'SmallAutoField': _plain(cast('type[TypeEngine[object]]', SmallInteger)),
    'SmallIntegerField': _plain(cast('type[TypeEngine[object]]', SmallInteger)),
    'PositiveSmallIntegerField': _plain(cast('type[TypeEngine[object]]', Integer)),
    'BigAutoField': _plain(cast('type[TypeEngine[object]]', BigInteger)),
    'BigIntegerField': _plain(cast('type[TypeEngine[object]]', BigInteger)),
    'PositiveBigIntegerField': _plain(cast('type[TypeEngine[object]]', BigInteger)),
    'DecimalField': _decimal,
    # Django makes a column of double precision of it on every database, where a Float is a single on MySQL
    'FloatField': _plain(cast('type[TypeEngine[object]]', Double)),
    'BooleanField': _plain(cast('type[TypeEngine[object]]', Boolean)),
    'DateField': _plain(cast('type[TypeEngine[object]]', Date)),
    'DateTimeField': _datetime,
    'TimeField': _plain(cast('type[TypeEngine[object]]', Time)),
    'UUIDField': _plain(cast('type[TypeEngine[object]]', Uuid)),
}

#: The types of the columns that Django makes of its positive fields. SQLite holds 64 bits in any integer
_HELD: dict[str, dict[str, TypeEngine[object]]] = {
    'sqlite': {
        'PositiveSmallIntegerField': cast('TypeEngine[object]', BigInteger()),
    },
    'postgresql': {
        'PositiveSmallIntegerField': cast('TypeEngine[object]', SmallInteger()),
        'PositiveIntegerField': cast('TypeEngine[object]', Integer()),
    },
    'mysql': {
        'PositiveSmallIntegerField': cast('TypeEngine[object]', mysql.SMALLINT(unsigned=True)),
        'PositiveIntegerField': cast('TypeEngine[object]', mysql.INTEGER(unsigned=True)),
        'PositiveBigIntegerField': cast('TypeEngine[object]', mysql.BIGINT(unsigned=True)),
    },
}
