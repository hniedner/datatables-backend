"""Whether a QuerySet holds SQL text of the app's, which names tables as the QuerySet's own statement does (PRD-J1)."""

from __future__ import annotations

from collections.abc import Iterable
from collections.abc import Iterator
from itertools import chain
from itertools import filterfalse
from typing import TYPE_CHECKING
from typing import cast

from django.db.models import Func
from django.db.models.expressions import RawSQL
from django.db.models.sql.where import ExtraWhere

if TYPE_CHECKING:
    from .source import DjangoQuery

#: Whose expressions name a table by its alias alone: Django's, and pgvector's for Django
_KNOWN = ('django.', 'pgvector.')


def holds_sql_text(query: DjangoQuery) -> bool:
    """Whether a condition, an annotation or a table of ``query`` is written in SQL text, or by an expression of the
    app's, which may write some."""
    extra = cast('object', getattr(query, 'extra', None))
    return bool(extra or query.extra_tables) or any(map(_is_text, _within(query)))


def _is_text(node: object) -> bool:
    if isinstance(node, RawSQL | ExtraWhere) or not type(node).__module__.startswith(_KNOWN):
        return True
    return isinstance(node, Func) and 'template' in cast('dict[str, object]', node.extra)


def _within(node: object) -> Iterator[object]:
    """Every node of a query or an expression, a subquery's too."""
    yield node
    yield from chain.from_iterable(map(_within, _held(node)))


def _held(node: object) -> Iterable[object]:
    """What ``node`` holds: a query its conditions, annotations and joins, which may have a condition of their own; an
    expression its sources and its query."""
    joins = cast('dict[str, object]', getattr(node, 'alias_map', {})).values()
    held = chain(
        cast('Iterable[object]', getattr(node, 'children', ())),
        cast('dict[str, object]', getattr(node, 'annotations', {})).values(),
        (getattr(join, 'filtered_relation', None) for join in joins),
        (getattr(node, name, None) for name in ('where', 'query', 'resolved_condition')),
        cast('Iterable[object]', getattr(node, 'get_source_expressions', tuple)()),
    )
    return filterfalse(_is_a_value, held)


def _is_a_value(held: object) -> bool:
    return held is None or isinstance(held, _VALUES)


#: What is no node, though a node may hold it
_VALUES = (str, bytes, bool, int, float, tuple, list, set, dict)
