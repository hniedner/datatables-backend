"""Whether two values, or one value by two types, are surely one to the database (PRD-F31): SQLAlchemy sends one for a
name. What is not surely one is taken for two, so that the limits are refused and show no row too many."""

from __future__ import annotations

from collections.abc import Iterable
from collections.abc import Mapping
from decimal import Decimal
from typing import TYPE_CHECKING
from typing import cast

from sqlalchemy import Enum
from sqlalchemy.types import TypeEngine

from .sent import is_of_the_app
from .sent import sent_as
from .stored import python_type_of
from .stored import stored_on
from .stored import types_within

if TYPE_CHECKING:
    from sqlalchemy import BindParameter
    from sqlalchemy.engine import Dialect

#: The types of texts and those of numbers, by the Python type of their values
_FAMILIES = (frozenset((str,)), frozenset((int, float, Decimal)))
#: What a type holds that does not tell what it sends: an ``Enum`` holds as ``enums`` what its ``values_callable`` gives
_BESIDE = frozenset(
    ('_static_cache_key', 'comparator_factory', 'dispatch', 'metadata', 'values_callable', '_sort_key_function')
)


def is_one_value(one: object, other: object) -> bool:
    """Whether two values are surely one to the database. Python calls more equal than it does: ``1`` and ``True``, also
    within a JSON, or one moment in two time zones, which a column without a zone gets as two times."""
    return one is other or (type(one) is type(other) and one == other and _as_written(one) == _as_written(other))


def _as_written(value: object) -> object:
    if isinstance(value, (set, frozenset)):  # in no order
        return sorted(map(repr, cast('Iterable[object]', value)))
    return repr(value)


def is_sent_alike(bind: BindParameter[object], again: BindParameter[object], value: object, dialect: Dialect) -> bool:
    """Whether the types of two binds surely send ``value`` alike and are one type to the server: PostgreSQL gives a
    value that stands twice one type, by which a moment beside a ``DATE`` and a ``TIMESTAMP`` lost its time at both."""
    if _are_made_alike(bind.type, again.type):
        return True
    kinds = [_kind_of(bind.type, dialect), _kind_of(again.type, dialect)]
    if callable(value):  # asked when it is sent, and not before
        return kinds in ([int, int], [str, str]) and not _is_an_own(bind, again)
    return _is_plain_beside(value, kinds) and _is_one_sent(bind, again, value, dialect)


def _is_plain_beside(value: object, kinds: Iterable[object]) -> bool:
    """Whether the lengths or places of the types ``kinds`` do not change ``value``: None, or a text, a whole number or
    a list of these beside types of texts alone or of numbers alone."""
    return value is None or (any(family.issuperset(kinds) for family in _FAMILIES) and _is_whole(value))


def _is_whole(value: object) -> bool:
    listed = cast('Iterable[object]', value if isinstance(value, (list, tuple, set, frozenset)) else (value,))
    return all(isinstance(each, (str, int, type(None))) for each in listed)


def _is_one_sent(bind: BindParameter[object], again: BindParameter[object], value: object, dialect: Dialect) -> bool:
    try:
        sent, sent_again = sent_as(bind, value, dialect), sent_as(again, value, dialect)
    except Exception:  # what one of the types does not take
        return False
    # 2 and 2.0 are one number in SQL, which only a type of the app's may mean otherwise
    return is_one_value(sent, sent_again) or (not _is_an_own(bind, again) and sent == sent_again)


def _is_an_own(*binds: BindParameter[object]) -> bool:
    return any(is_of_the_app(kind) for bind in binds for kind in types_within(bind.type))


def _kind_of(kind: TypeEngine[object], dialect: Dialect) -> type | None:
    stored = stored_on(kind, dialect)
    return None if isinstance(stored, Enum) else python_type_of(stored)


def _are_made_alike(one: object, other: object) -> bool:
    """Whether two types are of one class and hold the same: two ``String(50)``, no ``Enum`` by names and by values."""
    if type(one) is not type(other) or not isinstance(one, (TypeEngine, Mapping)):
        return is_one_value(one, other)
    held, again = _held_by(cast('object', one)), _held_by(other)
    return held.keys() == again.keys() and all(_are_made_alike(held[name], again[name]) for name in held)


def _held_by(kind: object) -> dict[object, object]:
    """What a type, or its variants by database, is made of."""
    held = cast('Mapping[object, object]', kind if isinstance(kind, Mapping) else vars(kind))
    return {name: each for name, each in held.items() if name not in _BESIDE}
