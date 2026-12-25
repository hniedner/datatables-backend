"""What an adapter answered, checked before anybody sees it (PRD-X8). An adapter is somebody else's code, and one that
loses or loosens a filter would show a user another's rows without an error: so each row is asked again, in Python,
whether it is inside the table's own limits, and an answer that cannot be right raises. A count or a list holds no row,
so nothing here can tell a wrong one."""

from __future__ import annotations

from collections.abc import Callable
from collections.abc import Iterator
from collections.abc import Mapping
from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING
from typing import cast

from .nodes import And
from .nodes import InList
from .nodes import Missing
from .nodes import Not
from .nodes import Or
from .nodes import Range

if TYPE_CHECKING:
    from .nodes import FilterNode
    from .nodes import RangeEnd
    from .nodes import SourceField
    from .nodes import ValueCounts

type _Row = Mapping[str, object]
type _Test = Callable[[_Row], bool]


def fields_of(node: FilterNode | None) -> Iterator[SourceField]:
    """The fields that ``node``, the base filter and a scope, names."""
    if isinstance(node, And | Or):
        for each in node.nodes:
            yield from fields_of(each)
    elif isinstance(node, Not):
        yield from fields_of(node.node)
    elif node is not None:
        yield node.field


def checked_rows(rows: Sequence[_Row], limit: FilterNode | None, length: int) -> Sequence[_Row]:
    """``rows`` of a page of at most ``length``, each inside ``limit``.

    Raises:
        RuntimeError: There are more, or one is outside. The message names the fields of the limit and no value.
    """
    if len(rows) > length:
        raise RuntimeError(
            f'The adapter was asked for at most {length} rows and gave {len(rows)}: its page() leaves out the length.'
        )
    for part in _parts(limit):
        if not all(map(_inside(part), rows)):
            named = ', '.join(sorted({f'"{field.name}"' for field in fields_of(part)}))
            raise RuntimeError(
                f'The adapter gave a row outside the limit on {named}, so the page is not shown: its compile() loses '
                'or loosens the filter, or its page() reads rows without it. Run the contract tests against it.'
            )
    return rows


def checked_count(count: object) -> int:
    """``count``, a number of rows.

    Raises:
        RuntimeError: It is no whole number, or below 0.
    """
    if not isinstance(count, int) or count < 0:
        raise RuntimeError("The adapter's count() gave no number of rows: return a whole number from 0 up.")
    return count


def checked_values(found: ValueCounts, limit: int) -> ValueCounts:
    """``found``, at most ``limit`` values.

    Raises:
        RuntimeError: There are more.
    """
    if len(found.counts) > limit:
        raise RuntimeError(
            f"The adapter's values() was asked for at most {limit} values and gave {len(found.counts)}: end the list "
            'there and set truncated.'
        )
    return found


def _parts(limit: FilterNode | None) -> Iterator[FilterNode]:
    """What must hold of ``limit``, each by itself, so that a message names the one that does not."""
    if isinstance(limit, And):
        for each in limit.nodes:
            yield from _parts(each)
    elif limit is not None:
        yield limit


def _inside(node: FilterNode) -> _Test:
    """The test of a row for ``node``, of the kinds a scope is written with (``lowered_scope``). It is made once for
    a page, as a scope may hold thousands of values."""
    if isinstance(node, Not):
        test = _inside(node.node)
        return lambda row: not test(row)
    return _joined(node) if isinstance(node, And | Or) else _of_a_field(node)


def _joined(node: And | Or) -> _Test:
    tests, every = [_inside(each) for each in node.nodes], all if isinstance(node, And) else any
    return lambda row: every(test(row) for test in tests)


def _of_a_field(node: FilterNode) -> _Test:
    match node:
        case InList(field=field):
            values = frozenset(map(_plain, node.values))
            return lambda row: _plain(row[field.source]) in values
        case Range(field=field):
            return lambda row: _is_between(_plain(row[field.source]), node)
        case Missing(field=field):
            return lambda row: row[field.source] in (None, '')
        case _:  # a text match, which no scope makes
            raise TypeError(f'A limit holds a {type(node).__name__}, which cannot be checked.')


def _plain(value: object) -> object:
    """``value`` as it is compared: a float as its shortest decimal, which is the number that a user and a scope write,
    and a time as its day."""
    if isinstance(value, float):
        return Decimal(repr(value))
    return value.date() if isinstance(value, datetime) else value


def _is_between(value: object, asked: Range) -> bool:
    return value is not None and _is_past(value, asked.lower, 1) and _is_past(value, asked.upper, -1)


def _is_past(value: object, end: RangeEnd | None, way: int) -> bool:
    """Whether ``value`` lies on the inner side of ``end``: above it for a ``way`` of 1, below it for -1."""
    if end is None:
        return True
    held, bound = cast('tuple[int, int]', (value, _plain(end.value)))
    return (held == bound and end.included) or (held > bound if way > 0 else held < bound)
