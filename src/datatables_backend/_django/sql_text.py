"""Whether a QuerySet holds SQL text of the app's, which names tables as the QuerySet's own statement does (PRD-J1)."""

from __future__ import annotations

from collections.abc import Iterable
from collections.abc import Iterator
from itertools import chain
from itertools import filterfalse
from typing import TYPE_CHECKING
from typing import cast

from django.db.models import Func
from django.db.models.expressions import CombinedExpression
from django.db.models.expressions import RawSQL
from django.db.models.sql.where import ExtraWhere

if TYPE_CHECKING:
    from .source import DjangoQuery

#: Whose classes name a table by its alias alone: Django's, and pgvector's for Django
_KNOWN = ('django.', 'pgvector.')
#: What an expression of Django's writes as it is given, where the app gives it
_GIVEN = frozenset(('template', 'function', 'arg_joiner'))
_CONNECTORS = frozenset(('+', '-', '*', '/', '^', '%%', '&', '|', '<<', '>>', '#'))


def holds_sql_text(query: DjangoQuery) -> bool:
    """Whether a condition, an annotation or a table of ``query`` is written in SQL text, or by an expression that
    Django did not write entirely, which may hold some. What is not known to hold none counts as text: the rows are
    then read by the keys the QuerySet gives, which is right for every one, and slower."""
    extra = cast('object', getattr(query, 'extra', None))
    return bool(extra or query.extra_tables) or any(map(_is_text, _within(query)))


def _is_text(node: object) -> bool:
    if isinstance(node, RawSQL | ExtraWhere) or not type(node).__module__.startswith(_KNOWN):
        return True
    return type(node) is Func or _is_given_text(node) or _is_joined_by_text(node)


def _is_given_text(node: object) -> bool:
    """Whether the app gave ``node`` a part of its SQL: as an argument Django keeps in ``extra``, or in place of the
    class's own."""
    given = cast('object', getattr(node, 'extra', None))
    own = (name for name in _GIVEN & vars(node).keys() if getattr(node, name) != getattr(type(node), name, None))
    return any(own) or (isinstance(given, dict) and not _GIVEN.isdisjoint(cast('dict[str, object]', given)))


def _is_joined_by_text(node: object) -> bool:
    return isinstance(node, CombinedExpression) and cast('object', node.connector) not in _CONNECTORS


def expression_holds_text(expression: object) -> bool:
    """``holds_sql_text`` of one expression, such as an annotation of the table's."""
    return any(map(_is_text, _within(expression)))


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
