"""What tests/test_limits_sql.py, tests/test_limits_django.py and tests/test_limits_documents_live.py share: a kind of
limit written once as a pair (`LimitKind`), the trees of them a base filter or a scope is made of, and the count of what
a property reached (`Reached`)."""

from collections import Counter
from collections.abc import Callable
from collections.abc import Iterator
from collections.abc import Mapping
from dataclasses import dataclass
from dataclasses import replace
from datetime import date
from typing import Any

from hypothesis import event
from hypothesis import strategies as st

from datatables_backend import Column
from datatables_backend import DTParams
from datatables_backend import parse_request

from .conftest import chance
from .conftest import rarely
from .reference_evaluator import Declared
from .test_reference_properties import DECLARED
from .test_reference_properties import cases
from .test_reference_properties import cleared
from .test_reference_properties import declared_type
from .test_reference_properties import request_of

type Row = dict[str, Any]
#: SQL's three truths: a comparison with NULL is None, and no row is shown for it
type Truth = bool | None
#: A limit: a kind's name, or `('and', ...)`, `('or', ...)` or `('not', limit)` of limits
type Limit = str | tuple[Any, ...]


def _unsaid(_row: Row) -> Truth:
    raise NotImplementedError('no predicate is given for this kind')


@dataclass(frozen=True)
class LimitKind:
    """One kind of limit: how an app writes it, given what the backend's tests hand it to name a field by, and which
    rows it keeps (left out where the store itself says it: Django's ORM). ``alone`` for one that means something else inside another condition by the language's own rules
    (a joined table inside an ``or_()``), so that it is only given as the whole of a limit."""

    write: Callable[[Any], Any]
    keeps: Callable[[Row], Truth] = _unsaid
    alone: bool = False


type Kinds = Mapping[str, LimitKind]


def equal(value: object, other: object) -> Truth:
    return None if value is None or other is None else value == other


def negated(truth: Truth) -> Truth:
    return None if truth is None else not truth


def every(*truths: Truth) -> Truth:
    return False if False in truths else None if None in truths else True


def some(*truths: Truth) -> Truth:
    return negated(every(*map(negated, truths)))


_JOINED: dict[str, Callable[..., Truth]] = {'and': every, 'or': some, 'not': negated}


def truth_of(limit: Limit, row: Row, kinds: Kinds) -> Truth:
    if isinstance(limit, str):
        return kinds[limit].keeps(row)
    return _JOINED[limit[0]](*(truth_of(each, row, kinds) for each in limit[1:]))


def allowed(rows: list[Row], limits: tuple[Limit | None, ...], kinds: Kinds) -> list[Row]:
    """The rows every one of ``limits`` lets through; None is no limit."""
    return [row for row in rows if all(each is None or truth_of(each, row, kinds) is True for each in limits)]


def written(limit: Limit | None, kinds: Kinds, joins: Mapping[str, Callable[..., Any]], reach: Any) -> Any:
    """``limit`` in the backend's language, whose `and`, `or` and `not` are ``joins``."""
    if limit is None:
        return None
    if isinstance(limit, str):
        return kinds[limit].write(reach)
    return joins[limit[0]](*(written(each, kinds, joins, reach) for each in limit[1:]))


def names_of(limit: Limit | None) -> Iterator[str]:
    if isinstance(limit, str):
        yield limit
    elif limit is not None:
        for each in limit[1:]:
            yield from names_of(each)


def spread[T](values: list[T]) -> st.SearchStrategy[T]:
    """One of ``values``, each about as often. Hypothesis draws the first of a ``sampled_from`` far more often than the
    others (tests/conftest.py, ``chance``), which here would be one kind of limit in most examples."""
    return st.integers(0, 2**32 - 1).map(lambda number: values[number % len(values)])


def limits(kinds: Kinds) -> st.SearchStrategy[Limit | None]:
    """No limit one time in seven, one kind mostly, and a nest of two or three one time in three."""
    nested: st.SearchStrategy[Limit] = spread([name for name, kind in kinds.items() if not kind.alone])
    inner = rarely(nested, st.tuples(st.just('not'), nested), 3)
    nests = st.tuples(spread(['and', 'or', 'not']), inner, inner).map(
        lambda drawn: ('not', ('or', *drawn[1:])) if drawn[0] == 'not' else drawn
    )
    given: st.SearchStrategy[Limit] = rarely(spread(list(kinds)), nests, 3)
    return rarely(given, st.none(), 7)


class Reached(Counter[str]):
    """How often a property's examples reached each thing named, in Hypothesis' statistics
    (``--hypothesis-show-statistics``) too, so that the test can assert that none was left out. The pinned examples
    reach each by themselves: which ones Hypothesis draws hangs on the modules a run imports, whose constants it uses."""

    def see(self, *names: str) -> None:
        for name in names:
            event(name)
            self[name] += 1

    def lacks(self, names: list[str], least: int = 1) -> list[str]:
        return [name for name in names if self[name] < least]


# -- what is asked of a table: the reference property's requests, and what they leave out ---

#: The columns whose lists are answered (PRD-R8), and what their panes send
PANES: dict[str, list[str | None]] = {
    's': [None, 'a', 'red', 'Red', ''],
    'n': [None, '7', '0', '17'],
    'b': [None, 'true', 'false'],
}


#: Added to a row's key: the row's like, which belongs to another and which every search that finds the row would find
LIKE = 10


def with_likes(rows: list[Row]) -> list[Row]:
    return [*rows, *({**row, 'id': row['id'] + LIKE} for row in rows)]


@dataclass(frozen=True)
class Asked:
    """A request over ``rows``, each of which has its like in the store (`with_likes`), with what the app passes beside it: its
    ``ranked`` keys and the table's ``bound`` of the filtered count."""

    rows: list[Row]
    declared: tuple[Declared, ...]
    body: dict[str, Any]
    ranked: list[int] | None = None
    bound: int | None = None

    @property
    def params(self) -> DTParams:
        return parse_request(self.body)

    def columns(self, field: Callable[[str], str]) -> list[Column]:
        """The declared columns, each over what ``field`` says of its name."""
        return [
            Column(
                name,
                field=field(name),
                type=declared_type(kind),
                searchable=searchable,
                orderable=orderable,
                options=searchable and name in PANES,
            )
            for name, kind, searchable, orderable in self.declared
        ]


@st.composite
def panes(draw: st.DrawFn) -> dict[str, Any]:
    """SearchPanes' part: a mode of counting, up to two panes selected, and the one changed last (PRD-R8)."""
    names = draw(st.lists(st.sampled_from(sorted(PANES)), max_size=2, unique=True))
    mode = draw(st.sampled_from(['cascade', 'viewTotal', 'none']))
    selected = {name: draw(st.lists(st.sampled_from(PANES[name]), min_size=1, max_size=2)) for name in names}
    part = {'searchPanes': selected, 'searchPanes_options': {'viewCount': True, mode: True}}
    last = draw(st.sampled_from([*names, 's', None]))
    return part if last is None else {**part, 'searchPanesLast': last}


@st.composite
def asked(draw: st.DrawFn, *, ranks: bool = False) -> Asked:
    """`cases()` of the reference property, half the time with panes, one time in six for all rows. Its filters, its
    order and its first pages are cleared half the time, so that the limits alone decide what is shown, and four times
    in five where a search ``ranks`` the rows itself."""
    rows, declared, body = draw(cases())
    if draw(st.booleans()) if not ranks else not draw(chance(5)):
        cleared(body)
        body.update(start=0, order=[])
    if draw(st.booleans()):
        body.update(draw(panes()))
    if draw(chance(6)):
        body.update(start=0, length=-1)
    keys = st.lists(st.sampled_from([*range(1, 10), *range(1 + LIKE, 9 + LIKE)]), max_size=12)
    ranked = None if ranks else draw(rarely(st.none(), keys, 5))
    return Asked(rows, declared, body, ranked, draw(rarely(st.none(), st.integers(1, 5), 5)))


#: The rows of the pinned requests: no two alike, a word and a number in several of them
SIX_ROWS: list[Row] = [
    {'id': key, 's': s, 't': None, 'n': n, 'd': date(2024, 3, key), 'b': b, 'm': None}
    for key, s, n, b in [
        (1, 'red', 7, True),
        (2, 'Red', 0, False),
        (3, 'a', 17, None),
        (4, None, 7, True),
        (5, 'ab', None, False),
        (6, 'reddish', 70, None),
    ]
]


def ask(*names: str, ranked: list[int] | None = None, **body: Any) -> Asked:
    """A pinned request for the columns ``names`` over `SIX_ROWS`."""
    return Asked(SIX_ROWS, DECLARED, request_of(*({'data': name} for name in names), **body), ranked)


_CASCADE = {'searchPanes_options': {'viewCount': True, 'cascade': True}, 'searchPanes': {'b': ['true'], 'n': ['7']}}
#: A request of each part a property must have reached: a filter with the panes' lists and the one changed last, a page,
#: every row, a tree, ranked keys and a bound of the count
EACH_PART = [
    ask('id', 's', 'n', 'b', search={'value': 'r'}, searchPanesLast='b', **_CASCADE),
    ask('id', 's', length=2, order=[{'column': 1, 'dir': 'desc'}]),
    ask('id', 's', length=-1),
    ask('id', 'n', searchBuilder={'logic': 'OR', 'criteria': [{'origData': 'n', 'condition': '=', 'value': ['7']},
                                                              {'origData': 'n', 'condition': 'null', 'value': []}]}),
    ask('id', 's', 'n', 'b', search={'value': 'a'}, searchPanes_options={'viewCount': True, 'viewTotal': True}),
    ask('id', 'n', ranked=[4, 1, 2, 14, 11]),
    replace(ask('id', 's', length=5), bound=2),
]  # fmt: skip
