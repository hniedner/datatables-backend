"""Reading a request costs at most a constant times its size (PRD-P22), whatever its shape: the amplification
property. Hypothesis builds adversarial requests from a grammar of flat keys (bracketed and dotted, deep, long,
repeated, interleaved, with empty and long lists) and of nested JSON, and every shape an attack on the bounds used is
an example. For each, read or refused, `tracemalloc`'s peak and the count of function calls (a profile hook, not the
clock) stay under a ceiling linear in the body's bytes. A parser path that builds more than its input bounds fails it.
"""

from collections.abc import Callable
import json
import sys
import tracemalloc
from typing import Any

from hypothesis import HealthCheck
from hypothesis import given
from hypothesis import settings
from hypothesis import strategies as st

from datatables_backend import MalformedRequestError
from datatables_backend import parse_request

#: Bytes of peak memory per byte of body, and a floor for a small request (the models of a few columns). The attacks
#: below measured at most 3.8 a byte and 1.4 calls a byte once fixed, and 14 to 600 bytes or 5 to 515 calls before
MEMORY_PER_BYTE, MEMORY_FLOOR = 10, 1_000_000
#: Function calls per byte of body, and a floor
CALLS_PER_BYTE, CALLS_FLOOR = 3, 100_000

HEADS = ['columns', 'order', 'search', 'searchBuilder', 'searchPanes', 'app']
SEGMENT = st.one_of(
    st.integers(0, 3).map(lambda index: f'[{index}]'),
    st.sampled_from(['[a]', '.a', '[data]', '.search', '[value]', '[criteria]', '[]', '[[', '.']),
)
KEY = st.builds(lambda head, parts: head + ''.join(parts), st.sampled_from(HEADS), st.lists(SEGMENT, max_size=80))
VALUE = st.one_of(st.text(max_size=20), st.lists(st.text(max_size=5), max_size=200))
PAIRS = st.lists(st.tuples(KEY, VALUE), max_size=400)
NESTED: st.SearchStrategy[Any] = st.recursive(
    st.one_of(st.none(), st.booleans(), st.integers(), st.text(max_size=10)),
    lambda inner: st.one_of(
        st.lists(inner, max_size=30),
        st.dictionaries(st.sampled_from(['data', 'a', 'column', 'value']), inner, max_size=6),
    ),
    max_leaves=400,
)


def bytes_of(request: Any) -> int:
    """The request's size as a body: its JSON."""
    return len(json.dumps(request if isinstance(request, dict) else [list(pair) for pair in request]))


def cost(read: Callable[[], object]) -> tuple[int, int]:
    """The peak memory and the function calls of ``read``, read or refused."""
    calls = 0

    def count(_frame: object, event: str, _arg: object) -> None:
        nonlocal calls
        if event in {'call', 'c_call'}:
            calls += 1

    tracemalloc.start()
    sys.setprofile(count)
    try:
        read()
    except MalformedRequestError:
        pass
    finally:
        sys.setprofile(None)
        peak = tracemalloc.get_traced_memory()[1]
        tracemalloc.stop()
    return peak, calls


def within_the_ceilings(request: Any) -> None:
    size = bytes_of(request)
    peak, calls = cost(lambda: parse_request(request))
    assert peak <= MEMORY_FLOOR + MEMORY_PER_BYTE * size, (peak, size)
    assert calls <= CALLS_FLOOR + CALLS_PER_BYTE * size, (calls, size)


DEEP = 'columns[0]' + '[a]' * 60 + '[]'
ATTACKS: list[Any] = [
    {'draw': 1, 'columns': [{} for _ in range(40_000)]},  # empty columns: 600 times the body
    {'draw': 1, 'columns': [{'data': 'a'}], 'order': [{'column': 9, 'dir': 'asc'}] * 50_000},
    [('draw', '1'), *((f'columns[{index}]' + '[a]' * 30, 'x') for index in range(16_000))],  # deep keys
    {'draw': 1, 'columns[0]' + '[a]' * 900 + '[]': ['x'] * 10_000},  # values times depth
    {'draw': 1, DEEP: ['x'] * 30_000},
    [('draw', '1'), *((DEEP, 'x') for _ in range(30_000))],  # a repeated key
    {
        'draw': 1,
        **{
            'columns[0]' + ''.join('[a]' if bit == '1' else '.a' for bit in f'{n:016b}') + '[]': []
            for n in range(40_000)
        },
    },
    {'draw': 1, 'columns' + '.a' * 250_000: 'x'},  # a key split before its cap
    {'draw': 1, 'search[fixed][]': ['x'] * 1_000_000},
]


@settings(max_examples=200, deadline=None, suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large])
@given(st.one_of(PAIRS, NESTED.map(lambda tree: {'draw': 1, 'columns': tree, 'order': tree, 'searchBuilder': tree})))
def test_reading_a_request_costs_at_most_a_constant_times_its_size(request: Any) -> None:
    """SPEC-P22.5: the amplification property over the grammar."""
    within_the_ceilings(request)


def test_every_shape_an_attack_used_stays_within_the_ceilings() -> None:
    """SPEC-P22.5: the shapes of the three attacks on the bounds, each of which once cost 10 to 600 times its size."""
    for request in ATTACKS:
        within_the_ceilings(request)
