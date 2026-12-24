"""From the plan's filters to the kinds an adapter compiles (PRD-X3). What a day, an empty entry and a fold mean is
spent here."""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING
from typing import assert_never
from typing import cast

from .. import _plan as plan
from .nodes import And
from .nodes import FilterNode
from .nodes import InList
from .nodes import Missing
from .nodes import Not
from .nodes import Or
from .nodes import Range
from .nodes import RangeEnd
from .nodes import SourceField
from .nodes import TextMatch

if TYPE_CHECKING:
    from datetime import date

    from ..columns import Column


def field_of(column: Column) -> SourceField:
    return SourceField(name=column.name, source=column.source, type=column.type or 'string')


def lowered(node: plan.Filter | plan.Group) -> FilterNode:
    """One filter of a request as an adapter is given it."""
    if isinstance(node, plan.Group):
        items = tuple(lowered(item) for item in node.items)
        return And(nodes=items) if node.logic == 'AND' else Or(nodes=items)
    return plan.by_kind(node, _wrapper, _text, _values, _ranged)


def joined(nodes: Iterable[FilterNode]) -> FilterNode | None:
    """``nodes`` as one filter, None for none of them."""
    every = tuple(nodes)
    if len(every) > 1:
        return And(nodes=every)
    return every[0] if every else None


def no_row(field: SourceField) -> FilterNode:
    """A filter no row matches, of kinds every adapter compiles."""
    return And(nodes=(Missing(field=field), Not(node=Missing(field=field))))


def exactly(field: SourceField, values: tuple[object, ...]) -> FilterNode:
    """Whether ``field`` holds one of ``values``, each of its type, at least one. A day is a range here too."""
    if field.type != 'date':
        return InList(field=field, values=values, fold=False)
    days = tuple(_days(field, *plan.day_bounds(cast('date', day))) for day in values)
    return days[0] if len(days) == 1 else Or(nodes=days)


def _wrapper(node: plan.Not | plan.Empty) -> FilterNode:
    if isinstance(node, plan.Not):
        return Not(node=lowered(node.node))
    return Missing(field=field_of(node.column))


def _text(node: plan.Contains | plan.Part) -> FilterNode:
    where = node.where if isinstance(node, plan.Part) else 'any'
    return TextMatch(field=field_of(node.column), value=node.value, where=where)


def _values(node: plan.AnyEquals | plan.AnyOneOf) -> FilterNode:
    match node:
        case plan.TextEquals():
            return _whole_text(node)
        case plan.NumberEquals() | plan.BooleanEquals():
            return InList(field=field_of(node.column), values=(node.value,), fold=False)
        case plan.TextOneOf() | plan.NumberOneOf() | plan.BooleanOneOf() | plan.DateOneOf():
            return _one_of(node)
        case _:  # pragma: no cover  # unreachable: the arms above name every kind (assert_never checks it)
            assert_never(node)


def _whole_text(node: plan.TextEquals) -> FilterNode:
    """A whole text in any case, or, as the column says or a ``search_value`` hook made it, exactly."""
    field = field_of(node.column)
    value: object = node.value
    if value is None:  # a search_value hook's word for "no value"
        return Missing(field=field)
    if plan.folds(node.column):
        return TextMatch(field=field, value=str(node.value), where='whole')
    return InList(field=field, values=(node.value,), fold=False)


def _one_of(node: plan.AnyOneOf) -> FilterNode:
    """A list as one filter: its days each a range, its empty entry a missing value."""
    field = field_of(node.column)
    parts = list(_listed(node, field))
    if node.empty:
        parts.append(Missing(field=field))
    if not parts:
        return no_row(field)
    return parts[0] if len(parts) == 1 else Or(nodes=tuple(parts))


def _listed(node: plan.AnyOneOf, field: SourceField) -> Iterable[FilterNode]:
    if isinstance(node, plan.DateOneOf):
        return [_days(field, *plan.day_bounds(day)) for day in node.values]
    values = _known(node.values)
    return [InList(field=field, values=values, fold=_folds(node))] if values else []


def _known(values: Iterable[object]) -> tuple[object, ...]:
    """``values`` without None, which a ``search_value`` hook may return and which equals nothing."""
    return tuple(value for value in values if value is not None)


def _folds(node: plan.AnyOneOf) -> bool:
    return node.type == 'string' and plan.folds(node.column)


def _ranged(node: plan.Range | plan.Days) -> FilterNode:
    field = field_of(node.column)
    if isinstance(node, plan.Days):
        return _days(field, node.start, node.end)
    return Range(field=field, lower=_end(node.lower), upper=_end(node.upper))


def _end(bound: plan.Bound | None) -> RangeEnd | None:
    return None if bound is None else RangeEnd(value=bound.value, included=bound.included)


def _days(field: SourceField, start: date | None, end: date | None) -> FilterNode:
    """Whole days from ``start`` up to ``end``. Open at both ends, as ``<=`` the last day there is, they are every row
    with a value, never "no condition"."""
    if start is None and end is None:
        return Not(node=Missing(field=field))
    lower = None if start is None else RangeEnd(value=start, included=True)
    upper = None if end is None else RangeEnd(value=end, included=False)
    return Range(field=field, lower=lower, upper=upper)
