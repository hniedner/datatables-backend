"""Whether the rows of a QuerySet may depend on who asks, by what none of its values shows (PRD-C15)."""

from __future__ import annotations

from collections.abc import Iterable
from collections.abc import Iterator
from collections.abc import Mapping
from collections.abc import Sequence
from itertools import chain
from typing import Protocol
from typing import cast

from django.db.models import Func
from django.db.models.expressions import Col
from django.db.models.expressions import RawSQL
from django.db.models.sql import Query
from django.db.models.sql.where import ExtraWhere

#: Where Django's own functions are defined: none of them reads the session
_OF_DJANGO = ('django.db.models.functions', 'django.db.models.aggregates', 'django.contrib.')


class SelectedKeys(RawSQL):
    """A statement of Django's own as an expression, whose SQL is no text of the app's; ``asks`` is what its QuerySet
    may do."""

    def __init__(self, sql: str, params: Sequence[object], *, asks: bool) -> None:
        super().__init__(sql, tuple(params))
        self.asks: bool = asks


class _Filter(Protocol):
    def leaves(self) -> Iterable[object]: ...


class _Query(Protocol):
    where: _Filter
    extra_tables: tuple[str, ...]
    annotations: Mapping[str, object]


class _Expression(Protocol):
    def flatten(self) -> Iterable[object]: ...


def may_ask_the_session(query: object) -> bool:
    """Whether ``query``, a QuerySet's, holds SQL text of the app's (``extra()``, ``RawSQL``), which may call any
    function, or a function of the app's that reads no column, such as ``current_setting`` in a ``Func``. Two users'
    statements are then the same, and so would be their entry in a cache."""
    read = cast('_Query', query)
    held = chain(read.where.leaves(), read.annotations.values())
    return bool(read.extra_tables) or any(map(_asks, chain.from_iterable(map(_flattened, held))))


def _flattened(expression: object) -> Iterator[object]:
    if not hasattr(expression, 'flatten'):
        return iter((expression,))
    return iter(cast('_Expression', expression).flatten())


def _asks(part: object) -> bool:
    if isinstance(part, Query):
        return may_ask_the_session(part)
    if isinstance(part, SelectedKeys):
        return part.asks
    return isinstance(part, RawSQL | ExtraWhere) or (isinstance(part, Func) and _is_of_the_app(part))


def _is_of_the_app(function: Func) -> bool:
    if type(function).__module__.startswith(_OF_DJANGO):
        return False
    return not any(isinstance(each, Col) for each in function.flatten())
