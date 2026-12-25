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
from django.db.models.sql import Query
from django.db.models.sql.where import ExtraWhere

if TYPE_CHECKING:
    from .source import DjangoQuery

#: Whose classes name a table by its alias alone: Django's, and pgvector's for Django
_KNOWN = ('django.', 'pgvector.')
#: What an expression of Django's writes as it is given, where the app gives it
_GIVEN = frozenset(('template', 'function', 'arg_joiner'))
#: What a field writes around a value of its own
_PLACEHOLDERS = frozenset(('get_placeholder', 'get_placeholder_sql'))
_CONNECTORS = frozenset(('+', '-', '*', '/', '^', '%%', '&', '|', '<<', '>>', '#'))


def holds_sql_text(query: DjangoQuery) -> bool:
    """Whether a condition, an annotation, a table or the order of ``query``, or of a query in it, is written in SQL
    text, or by an expression that Django did not write entirely, which may hold some. What is not known to hold none
    counts as text: the rows are then read by the keys the QuerySet gives, which is right for every one, and slower."""
    return expression_holds_text(query)


def _is_text(node: object) -> bool:
    if isinstance(node, RawSQL | ExtraWhere) or not type(node).__module__.startswith(_KNOWN):
        return True
    return type(node) is Func or any(held(node) for held in (_is_given_text, _is_joined_by_text, _has_extra, _by_field))


def _has_extra(node: object) -> bool:
    return isinstance(node, Query) and any(map(bool, (node.extra, node.extra_tables, node.extra_order_by)))


def _is_given_text(node: object) -> bool:
    """Whether the app gave ``node`` a part of its SQL: as an argument Django keeps in ``extra``, or in place of the
    class's own."""
    given = cast('object', getattr(node, 'extra', None))
    own = (name for name in _GIVEN & vars(node).keys() if getattr(node, name) != getattr(type(node), name, None))
    return any(own) or (isinstance(given, dict) and not _GIVEN.isdisjoint(cast('dict[str, object]', given)))


def _by_field(node: object) -> bool:
    """Whether ``node`` is written by an ``as_sql`` put on it alone, or a value of it by a field class of the app's,
    whose placeholder may be any SQL."""
    held = vars(node)
    return 'as_sql' in held or any(map(_writes_placeholders, (held.get('output_field'), held.get('target'))))


def _writes_placeholders(field: object) -> bool:
    written = (each for each in type(field).__mro__ if not each.__module__.startswith(_KNOWN))
    return any(not _PLACEHOLDERS.isdisjoint(vars(each)) for each in written)


def _is_joined_by_text(node: object) -> bool:
    return isinstance(node, CombinedExpression) and cast('object', node.connector) not in _CONNECTORS


def expression_holds_text(expression: object) -> bool:
    """``holds_sql_text`` of one expression, such as an annotation of the table's."""
    return any(map(_is_text, _within(expression)))


def _within(node: object) -> Iterator[object]:
    """Every node of a query or an expression, a subquery's too, and of the lists a condition holds."""
    if isinstance(node, tuple | list):
        held = filterfalse(_is_a_value, cast('Iterable[object]', node))
    else:
        yield node
        held = _held(node)
    yield from chain.from_iterable(map(_within, held))


def _held(node: object) -> Iterable[object]:
    """What ``node`` holds: a condition its parts, an expression its sources and its query."""
    held = chain(
        cast('Iterable[object]', getattr(node, 'children', ())),
        (getattr(node, name, None) for name in ('where', 'query', 'resolved_condition')),
        cast('Iterable[object]', getattr(node, 'get_source_expressions', tuple)()),
        _held_by_a_query(node) if isinstance(node, Query) else (),
    )
    return filterfalse(_is_a_value, held)


def _held_by_a_query(query: Query) -> Iterable[object]:
    """The annotations and the order of ``query``, the queries it combines, and the conditions its joins have."""
    joins = cast('dict[str, object]', query.alias_map).values()
    return chain(
        cast('dict[str, object]', query.annotations).values(),
        cast('Iterable[object]', query.order_by),
        cast('Iterable[object]', query.combined_queries),
        (getattr(join, 'filtered_relation', None) for join in joins),
    )


def _is_a_value(held: object) -> bool:
    return held is None or isinstance(held, _VALUES)


#: What is no node, though a node may hold it
_VALUES = (str, bytes, bool, int, float, set, dict)
