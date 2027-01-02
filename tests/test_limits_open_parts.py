"""A limit one part of which was built from an empty list (PRD-F31), by random nesting: what the checks let pass shows no
document that the limit without that part hides. A small evaluator of the test's own stands for the engines; the live
tests hold what they answer. The forms the checks do not read (docs/databases.md) are not written here."""

from collections.abc import Callable
from typing import Any

from hypothesis import assume
from hypothesis import given
from hypothesis import strategies as st

from datatables_backend import SchemaError
from datatables_backend._mongodb.limits import filter_limit
from datatables_backend._opensearch.limits import query_limit

DOCS = [{'tenant': t, 'public': p, 'owner': o} for t in (1, 2) for p in (0, 1) for o in (1, 2)]
#: The part that an app built from an empty list
OPEN = 'open'
Shape = Any

fields = st.sampled_from([('tenant', 1), ('public', 1), ('owner', 2)])
shapes: st.SearchStrategy[Shape] = st.recursive(
    st.one_of(fields, st.just(OPEN)),
    lambda inner: st.tuples(st.sampled_from(['all', 'any', 'none']), st.lists(inner, min_size=1, max_size=3)),
    max_leaves=7,
)


def without(shape: Shape) -> Shape | None:
    """``shape`` without its open parts, None where nothing is left."""
    if shape == OPEN:
        return None
    if isinstance(shape[1], int):
        return shape
    left = [each for each in map(without, shape[1]) if each is not None]
    return (shape[0], left) if left else None


def shown(shape: Shape) -> set[int]:
    def holds(part: Shape, doc: dict[str, int]) -> bool:
        if part == OPEN:
            return True
        if isinstance(part[1], int):
            return doc[part[0]] == part[1]
        held = [holds(each, doc) for each in part[1]]
        return {'all': all(held), 'any': any(held), 'none': not any(held)}[part[0]]

    return {place for place, doc in enumerate(DOCS) if holds(shape, doc)}


def search(shape: Shape) -> dict[str, Any]:
    if shape == OPEN:
        return {'bool': {'filter': []}}
    if isinstance(shape[1], int):
        return {'term': {shape[0]: shape[1]}}
    return {
        'bool': {{'all': 'filter', 'any': 'should', 'none': 'must_not'}[shape[0]]: [search(each) for each in shape[1]]}
    }


def mongo(shape: Shape) -> dict[str, Any]:
    if shape == OPEN:
        return {}
    if isinstance(shape[1], int):
        return {shape[0]: shape[1]}
    return {{'all': '$and', 'any': '$or', 'none': '$nor'}[shape[0]]: [mongo(each) for each in shape[1]]}


def accepted(check: Callable[[object, str], object], limit: dict[str, Any]) -> bool:
    try:
        check(limit, 'scope')
    except SchemaError:
        return False
    return True


@given(shapes)
def test_an_open_part_of_an_accepted_limit_shows_nothing_more(shape: Shape):
    """Catches a place where an empty "mine" opens the limit, however the limit is nested, on either check."""
    limited = without(shape)
    assume(limited is not None)
    if not shown(shape) <= shown(limited):
        assert not accepted(query_limit, search(shape))
        assert not accepted(filter_limit, mongo(shape))


@given(shapes)
def test_a_limit_without_an_open_part_is_accepted(shape: Shape):
    """Catches a right limit refused for its form alone."""
    limited = without(shape)
    assume(limited is not None)
    assert accepted(query_limit, search(limited))
    assert accepted(filter_limit, mongo(limited))
