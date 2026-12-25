"""A filter per user for an ``AdapterTable`` (PRD-X8): the rows whose declared fields hold exact values.

    table.fetch_sync(params, connection, scope=scopes.equals('tenant', user.tenant))

Build it for each request from the authenticated user, never from the request's parameters.
"""

from __future__ import annotations

from collections.abc import Collection
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING

from ..protocol import SchemaError
from .lowering import exactly
from .lowering import joined
from .lowering import no_row
from .nodes import FilterNode
from .nodes import Or
from .nodes import SourceField

if TYPE_CHECKING:
    from ..columns import ColumnType

__all__ = ['Scope', 'all_of', 'any_of', 'equals', 'everything', 'one_of']


class Scope:
    """What ``equals``, ``one_of``, ``all_of``, ``any_of`` and ``everything`` return, to annotate with. An app makes
    none itself."""


@dataclass(frozen=True)
class _Everything(Scope):
    pass


@dataclass(frozen=True)
class _OneOf(Scope):
    name: str
    values: tuple[object, ...]


@dataclass(frozen=True)
class _Several(Scope):
    scopes: tuple[Scope, ...]


class _AllOf(_Several):
    pass


class _AnyOf(_Several):
    pass


def equals(name: str, value: object) -> Scope:
    """The rows whose field ``name`` holds exactly ``value``, in case and in blanks. ``name`` is one of the table's
    ``limited_by``, and in a ``base_filter`` a column too. ``value`` is of its declared type and not empty: a user
    without a tenant has no scope to build, so decide what they see before."""
    return _OneOf(name, (value,))


def one_of(name: str, values: Collection[object]) -> Scope:
    """The rows whose field ``name`` holds exactly one of ``values``; no row where there are none.

    Raises:
        TypeError: ``values`` is one text, a mapping or no collection.
    """
    given = type(values)
    if issubclass(given, str | bytes | bytearray | Mapping) or not hasattr(given, '__iter__'):
        raise TypeError(f'one_of() takes a list of values, not a {given.__name__}: for one value use equals().')
    return _OneOf(name, tuple(values))


def all_of(*scopes: Scope) -> Scope:
    """The rows every one of ``scopes`` lets through.

    Raises:
        ValueError: There are none, which would be no limit: ``everything()`` says so.
        TypeError: One is no ``Scope``.
    """
    if not scopes:
        raise ValueError('all_of() of no scopes would let every row through: write everything() if you mean that.')
    return _AllOf(tuple(checked(scope, 'all_of()') for scope in scopes))


def any_of(*scopes: Scope) -> Scope:
    """The rows any one of ``scopes`` lets through; no row where there are none.

    Raises:
        TypeError: One is no ``Scope``.
    """
    return _AnyOf(tuple(checked(scope, 'any_of()') for scope in scopes))


def everything() -> Scope:
    """Every row. No limit is written out, so that a forgotten one raises."""
    return _Everything()


def checked(scope: object, argument: str) -> Scope:
    """``scope``, which ``argument`` takes, if it is one."""
    if isinstance(scope, _Everything | _OneOf | _Several):
        return scope
    raise TypeError(
        f'{argument} takes a scope, not a {type(scope).__name__}: build it with equals(), one_of(), all_of(), any_of() '
        'or, for no limit, everything().'
    )


def lowered_scope(scope: Scope, fields: Mapping[str, SourceField], key: SourceField) -> FilterNode | None:
    """``scope`` over the declared ``fields`` as a filter, None where it lets every row through. ``key`` is a field of
    every row, which "no row" is written with.

    Raises:
        SchemaError: It names a field that is not declared.
        TypeError: A value is not of its field's type.
        ValueError: A value is empty, or no finite number.
    """
    if isinstance(scope, _OneOf):
        return _values(scope, fields, key)
    if not isinstance(scope, _Several):
        return None
    parts = [lowered_scope(each, fields, key) for each in scope.scopes]
    return _any(parts, key) if isinstance(scope, _AnyOf) else joined(_limiting(parts))


def _any(parts: list[FilterNode | None], key: SourceField) -> FilterNode | None:
    """Any one of ``parts``: every row where one of them is None, no row where there are none."""
    if None in parts:
        return None
    nodes = _limiting(parts)
    if len(nodes) > 1:
        return Or(nodes=nodes)
    return nodes[0] if nodes else no_row(key)


def _limiting(parts: list[FilterNode | None]) -> tuple[FilterNode, ...]:
    return tuple(part for part in parts if part is not None)


def _values(scope: _OneOf, fields: Mapping[str, SourceField], key: SourceField) -> FilterNode:
    field = fields.get(scope.name)
    if field is None:
        raise SchemaError(
            f'The scope names the field "{scope.name}", which the table does not declare. It declares '
            f'{", ".join(sorted(fields)) or "none"}: add a Column to limited_by=.'
        )
    values = tuple(_plain(field, value) for value in scope.values)
    return exactly(field, values) if values else no_row(key)


#: The Python types of a value of each declared type
_TYPES: dict[ColumnType, tuple[type, ...]] = {
    'string': (str,),
    'number': (int, Decimal),
    'date': (date,),
    'boolean': (bool,),
}


def _plain(field: SourceField, value: object) -> object:
    """``value``, checked, as its plain type: a subclass, such as a ``StrEnum``, may print itself as it likes, and
    a cache key and an adapter's query read it as text."""
    if not _is_typed(field, value):
        raise TypeError(
            f'The scope on "{field.name}" takes a {field.type}, not a {type(value).__name__}. It compares exactly, so '
            'pass the value as the database holds it.'
        )
    if isinstance(value, Decimal) and not value.is_finite():
        raise ValueError(f'The scope on "{field.name}" takes a finite number.')
    plain = _as_plain(value)
    if plain == '':
        raise ValueError(
            f'The scope on "{field.name}" was given an empty value. A user without one has no rows of their own: '
            'answer them without a query, or pass any_of(), which matches no row.'
        )
    return plain


def _as_plain(value: object) -> object:
    match value:
        case str():
            return str.__str__(value)
        case Decimal():
            return Decimal(value)
        case int() if not isinstance(value, bool):
            return int.__int__(value)
        case date():
            return date.fromordinal(date.toordinal(value))
        case _:
            return value


def _is_typed(field: SourceField, value: object) -> bool:
    """Whether ``value`` is of the field's type. Python takes True for a number and a datetime for a date."""
    if isinstance(value, bool | datetime):
        return isinstance(value, bool) and field.type == 'boolean'
    return isinstance(value, _TYPES[field.type])
