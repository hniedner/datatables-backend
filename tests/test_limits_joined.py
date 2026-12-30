"""Two limits together, and many through one cache (PRD-F31, PRD-C15, PRD-C19), on limits that share names.

Each limit is drawn from `SHAPES` with one or two of two names for its values, given in either order, so the base
filter and the scope often name their values alike, repeat one, or give the two the other way round. The oracle is
SQLAlchemy itself, which reads each limit alone. It runs on SQLite in memory on every leg.
"""

from collections.abc import Callable
from collections.abc import Iterator
import re
from typing import Any
from typing import NamedTuple

from hypothesis import example
from hypothesis import given
from hypothesis import strategies as st
import pytest
import sqlalchemy
from sqlalchemy import Connection
from sqlalchemy import and_
from sqlalchemy import bindparam
from sqlalchemy import exists
from sqlalchemy import func
from sqlalchemy import not_
from sqlalchemy import or_
from sqlalchemy import select
from sqlalchemy import text
from sqlalchemy.dialects.postgresql import asyncpg

from datatables_backend import Column
from datatables_backend import DTResponse
from datatables_backend import FullTextSearch
from datatables_backend import OptionsCache
from datatables_backend import SchemaError
from datatables_backend import TotalCache
from datatables_backend._sqlalchemy.compiled import COMPILED
from datatables_backend._sqlalchemy.joined_limits import grouped
from datatables_backend.sqlalchemy import ChildText
from datatables_backend.sqlalchemy import SQLTable

from .conftest import request
from .conftest import server_examples
from .limit_kinds import SIX_ROWS
from .limit_kinds import Reached
from .limit_kinds import spread
from .test_limits_alone import Doc
from .test_limits_alone import Share
from .test_limits_sql import Leg
from .test_limits_sql import chunks
from .test_limits_sql import docs
from .test_limits_sql import filled
from .test_limits_sql import memory_leg
from .test_limits_sql import shares
from .test_limits_sql import store_of
from .test_limits_sql import users

SEEDS = [0, 7, 14, 33, 58]
#: The two names a limit gives its values, and the other way round
NAMES = ('me', 'other')
TURNED = ('other', 'me')


class Drawn(NamedTuple):
    """A limit of `SHAPES`: its shape, the name of its first value and of its second, and the two values."""

    shape: str
    names: tuple[str, str] = NAMES
    values: tuple[int | None, int] = (1, 2)

    def meant(self) -> dict[str, Any]:
        """The value of each name in the limit."""
        (first, second), (one, two), named = self.names, self.values, NAMED[self.shape]
        return {
            name: value for name, value in ((first, one), (second, two)) if name in {self.names[at] for at in named}
        }

    def written(self) -> Any:
        (first, second), (one, two) = self.names, self.values
        return SHAPES[self.shape](first, second, one, two)


def _twice(first: str, value: int | None) -> Any:
    """One value in two places: none turns the filter off."""
    given = bindparam(first, value)
    return or_(given.is_(None), docs.c.tenant == given)


def _by_realm(first: str, value: int) -> Any:
    """The rows but those with a chunk whose author is of the realm, by a subquery over the chunks and another table."""
    author = users.alias()
    written = select(chunks.c.doc_id).where(
        chunks.c.author == author.c.user_id, author.c.realm == bindparam(first, value)
    )
    return docs.c.id.not_in(written)


#: The mapped class of the documents
MAPPED: Any = Doc


def _shared_with(name: str) -> Any:
    return select(shares.c.shared_id).where(shares.c.reader == bindparam(name))


def _with_a_default(name: str, value: int) -> Any:
    twin = docs.alias()
    kept = select(twin.c.id).where(twin.c.id.in_(_shared_with(name).params(**{name: 0})))
    return docs.c.id.in_(kept.params(**{name: value}))


GIVES = 'a value for a name it does not read'

type Shape = Callable[[str, str, Any, Any], Any]
#: Each a condition with the names ``a`` and ``b`` for the values ``x`` and ``y``
SHAPES: dict[str, Shape] = {
    'columns': lambda a, b, x, y: and_(docs.c.owner >= bindparam(a, x), docs.c.owner <= bindparam(b, y)),
    'columns, or': lambda a, b, x, y: or_(docs.c.tenant == bindparam(a, x), docs.c.owner == bindparam(b, y)),
    'columns without a name': lambda a, b, x, y: or_(docs.c.tenant == x, docs.c.owner == y),
    'text': lambda a, b, x, y: text(f'tenant = :{a} OR owner = :{b}').bindparams(**{a: x, b: y}),
    'text in an and': lambda a, b, x, y: and_(
        docs.c.owner != bindparam(b, y), or_(text(f'tenant = :{a}').bindparams(**{a: x}), docs.c.pinned)),
    'one value twice': lambda a, b, x, y: _twice(a, x),
    'one value twice in text': lambda a, b, x, y: text(f':{a} IS NULL OR owner = :{a}').bindparams(**{a: x}),
    'a list': lambda a, b, x, y: docs.c.owner.in_(bindparam(a, [x, y], expanding=True)),
    'a negation': lambda a, b, x, y: not_(or_(docs.c.owner == bindparam(a, x), docs.c.tenant == bindparam(b, y))),
    'exists over the chunks': lambda a, b, x, y: exists().where(
        chunks.c.doc_id == docs.c.id, chunks.c.author == bindparam(b, y)),
    'not in the chunks': lambda a, b, x, y: docs.c.id.not_in(select(chunks.c.doc_id).where(chunks.c.author == bindparam(b, y))),
    'not in the chunks and users': lambda a, b, x, y: _by_realm(b, y),
    'chunks in text': lambda a, b, x, y: docs.c.id.in_(
        select(chunks.c.doc_id).where(text(f'author = :{a} OR model = :{b}').bindparams(**{a: x, b: y}))),
    # what a relationship's `any()` holds, over which SQLAlchemy's own rewriting passes
    'any of a relationship': lambda a, b, x, y: MAPPED.shares.any(Share.reader == bindparam(b, y)),
    'text in any of a relationship': lambda a, b, x, y: MAPPED.shares.any(text(f'reader = :{b}').params(**{b: y})),
    'none of a relationship': lambda a, b, x, y: ~MAPPED.shares.any(Share.reader == bindparam(b, y)),
    # a value given around the select() whose own is a default
    'a default': lambda a, b, x, y: _with_a_default(b, y),
    'a default in a cte': lambda a, b, x, y: docs.c.id.in_(
        select(_shared_with(b).params(**{b: 0}).cte().c.shared_id).params(**{b: y})),
    # a value given to a name that the select() does not read, which SQLAlchemy 2.1 gives the whole statement
    GIVES: lambda a, b, x, y: exists(select(shares.c.reader).where(
        shares.c.shared_id == docs.c.id, shares.c.reader == y).params(**{a: x})),
}  # fmt: skip


#: Which of its two names a shape gives a value: the first, the second, or both
NAMED: dict[str, tuple[int, ...]] = {
    'columns': (0, 1), 'columns, or': (0, 1), 'columns without a name': (), 'text': (0, 1), 'text in an and': (0, 1),
    'one value twice': (0,), 'one value twice in text': (0,), 'a list': (0,), 'a negation': (0, 1),
    'exists over the chunks': (1,), 'not in the chunks': (1,), 'not in the chunks and users': (1,),
    'chunks in text': (0, 1), 'any of a relationship': (1,), 'text in any of a relationship': (1,),
    'none of a relationship': (1,), 'a default': (1,), 'a default in a cte': (1,),
    GIVES: (),
}  # fmt: skip


def share_a_name(one: Drawn, other: Drawn) -> bool:
    """Whether a name has two values in the two limits, or is a list in one of them alone: these are refused."""
    ours, theirs = one.meant(), other.meant()
    lists = {limit.names[0] for limit in (one, other) if limit.shape == 'a list'}
    same = ours.keys() & theirs.keys()
    return any(ours[name] != theirs[name] for name in same) or bool(same & lists and one != other)


def gives_the_other_a_value(one: Drawn, other: Drawn) -> bool:
    """Whether one of the limits gives a name of the other's another value, which SQLAlchemy 2.0 does not send there."""
    if sqlalchemy.__version__.startswith('2.0.'):
        return False
    return any(
        limit.shape == GIVES
        and limit.names[0] in beside.meant()
        and (beside.shape == 'a list' or beside.meant()[limit.names[0]] != limit.values[0])
        for limit, beside in ((one, other), (other, one))
    )


#: The shapes whose value a `.params()` of their own gives: which of two counts in SQLAlchemy 2.1 depends on their order,
#: so these are refused or shown right
GIVEN_THERE = {'text in any of a relationship', 'a default', 'a default in a cte'}

DRAWN = st.builds(
    Drawn,
    spread(list(SHAPES)),
    spread([NAMES, TURNED]),
    spread([(1, 2), (2, 1), (2, 3), (1, 1), (None, 1)]),
)


@pytest.fixture(scope='module')
def leg() -> Iterator[Leg]:
    with memory_leg() as opened:
        with opened.engine.begin() as connection:
            filled(connection, store_of(SIX_ROWS, SEEDS))
        yield opened


def alone(connection: Connection, limit: Any) -> set[int]:
    """The keys SQLAlchemy reads under one limit, without its cache of statements, which mixes a callable's up."""
    return set(connection.scalars(select(docs.c.id).where(limit), execution_options={'compiled_cache': None}))


def table_of(base: Any = None, *, texts: bool = False, **caches: Any) -> SQLTable:
    """A table over the documents, which also ranks them by their chunks' texts where ``texts``."""
    ranked: dict[str, Any] = {
        'full_text_search': FullTextSearch(lambda words: (chunks.c.body.contains(words), func.length(chunks.c.body))),
        'child_text': ChildText(chunks, 'doc_id'),
    }
    columns = [Column('id'), Column('s', options=True), Column('n', options=True), Column('b', options=True)]
    return SQLTable(docs, columns, unique_key='id', base_filter=base, **(ranked if texts else {}), **caches)


#: Every row with the lists of the panes and their counts
WHOLE = request('id', 's', 'n', 'b', length=50, searchPanes_options={'viewCount': True})
SEARCHED = request(
    'id', 's', 'n', 'b', length=2, search={'value': 'e'}, searchPanes_options={'viewCount': True, 'viewTotal': True}
)


def shown(answer: DTResponse) -> tuple[set[int], int, int]:
    return {int(row['id']) for row in answer.data}, answer.recordsTotal, answer.recordsFiltered


# -- two limits together ---


@given(DRAWN, DRAWN)
@example(Drawn('text'), Drawn('columns', TURNED))
@example(Drawn('columns, or'), Drawn('columns, or', TURNED, (2, 1)))
@example(Drawn('not in the chunks and users'), Drawn('exists over the chunks'))
@example(Drawn('any of a relationship'), Drawn('any of a relationship', values=(1, 1)))
@example(Drawn('text in any of a relationship'), Drawn('a default', values=(1, 1)))
@example(Drawn('a default in a cte'), Drawn('none of a relationship', values=(1, 1)))
@example(Drawn(GIVES), Drawn('columns', values=(2, 3)))
@example(Drawn('a default'), Drawn(GIVES, TURNED))
@example(Drawn(GIVES), Drawn('columns', values=(1, 3)))
@server_examples(200)
def test_two_limits_that_share_names_keep_what_each_keeps_alone(leg: Leg, base: Drawn, scope: Drawn):
    """PRD-F31, PRD-D26: the rows, both counts and the option lists are those of the rows both keep, also over a table
    that joins the chunks and ranks by their texts. Catches an OR in one limit that lets rows past the other, a name
    whose value the other limit gives, also by a `.params()` on a `select()` that does not read it, a value given twice
    that becomes two or the other's, and a subquery over the chunks that is tied to the joined one."""
    if share_a_name(base, scope):
        with leg.engine.connect() as connection, pytest.raises(SchemaError, match='are named "'):
            table_of(base.written()).fetch_sync(WHOLE, connection, scope=scope.written())
        return
    with leg.engine.connect() as connection:
        both = alone(connection, base.written()) & alone(connection, scope.written())
        if gives_the_other_a_value(base, scope):
            try:
                rows, *_ = shown(table_of(base.written()).fetch_sync(WHOLE, connection, scope=scope.written()))
            except SchemaError as refused:
                assert re.search('"(me|other)"', str(refused))
                return
            assert {base.shape, scope.shape} & GIVEN_THERE and rows == both, f'both keep {both}, and {rows} are shown'
        red = set(connection.scalars(select(chunks.c.doc_id).where(chunks.c.body.contains('red'))))
        keys = docs.c.id.in_(sorted(both))
        for texts in (False, True):
            table = table_of(base.written(), texts=texts)
            answer = table.fetch_sync(WHOLE, connection, scope=scope.written())
            assert shown(answer) == (both, len(both), len(both))
            assert answer == table_of(texts=texts).fetch_sync(WHOLE, connection, scope=keys)
        found = table_of(base.written(), texts=True).fetch_sync(
            WHOLE, connection, scope=scope.written(), query_text='red'
        )
        assert shown(found) == (both & red, len(both), len(both & red))
        assert found == table_of(texts=True).fetch_sync(WHOLE, connection, scope=keys, query_text='red')


# -- many limits through one cache ---


class Step(NamedTuple):
    """One request: a limit, who asks, whether the limit is of who asks, and what comes before it."""

    limit: Drawn
    user: int
    asks: bool = False
    named: bool = False
    forgets: bool = False


def turned(step: Step) -> Step:
    """The same SQL with the values of its two names in each other's place, after the statements were forgotten."""
    (one, two), names = step.limit.values, step.limit.names[::-1]
    return step._replace(limit=Drawn(step.limit.shape, (names[0], names[1]), (two, one or two)), forgets=True)


STEPS = st.lists(
    st.builds(
        Step, DRAWN, spread([1, 2, 3]), spread([False, False, True]), st.booleans(), spread([False, False, True])
    ),
    min_size=1,
    max_size=4,
).flatmap(lambda steps: spread([[*steps, turned(steps[-1])], [*steps, steps[0]._replace(user=steps[0].user % 3 + 1)]]))
#: One SQL whose two names change their values' places, with the statements forgotten between, and a limit that says who
#: asks, under one name of the cache
_ROUND = [Step(Drawn('columns, or', names, values), 1, forgets=True)
          for names, values in ((NAMES, (1, 2)), (TURNED, (2, 1)))]  # fmt: skip
_ASKS = [Step(Drawn('one value twice', values=(None, 1)), user, asks=True, named=True) for user in (1, 2, 1)]


@given(STEPS)
@example([*_ROUND, *_ROUND])
@example(_ASKS)
@example([Step(Drawn('one value twice in text'), 1, asks=True)])
@server_examples(100)
def test_a_sequence_of_limits_and_users_is_answered_as_without_a_cache(leg: Leg, steps: list[Step]):
    """PRD-C15, PRD-C19: the requests of several users, replayed twice through one total cache and one options cache, under
    two names, and the library's compiled statements forgotten now and then. Catches the total or a list
    of one limit shown for another whose SQL, names or values are alike, and of one user shown to another where the
    limit asks the database who asks."""
    shared, plain = table_of(total_cache=TotalCache(600), options_cache=OptionsCache(600)), table_of()
    with leg.engine.connect() as connection:
        for step in [*steps, *steps]:
            leg.asks[0] = step.user
            if step.forgets:
                COMPILED.clear()  # as after many other statements
            namespace = 'crm-primary' if step.named else 'crm'
            for params in (SEARCHED, WHOLE):
                uncached = plain.fetch_sync(params, connection, scope=_of(step), cache_namespace='app')
                assert shared.fetch_sync(params, connection, scope=_of(step), cache_namespace=namespace) == uncached, (
                    step
                )


def _of(step: Step) -> Any:
    limit = step.limit.written()
    # its OR is refused beside another condition of the app's
    asks = step.asks and step.limit.shape not in {'text', 'one value twice in text'}
    return and_(limit, docs.c.tenant == func.asking()) if asks else limit


# -- the values as PostgreSQL is sent them ---


def places(limits: list[Any]) -> int:
    """The distinct `$n` of a statement under ``limits``, as asyncpg is sent it; an expanding list is one name before."""
    compiled = select(docs.c.id).where(*limits).compile(dialect=asyncpg.dialect())
    marked = set(re.findall(r'\$\d+|POSTCOMPILE_\w+', str(compiled)))
    assert len(marked) == len(compiled.params), str(compiled)
    return len(marked)


@given(DRAWN, DRAWN)
@example(Drawn('one value twice'), Drawn('one value twice in text'))
@server_examples(200)
def test_a_limit_sends_as_many_values_as_alone(base: Drawn, scope: Drawn):
    """PRD-F31: PostgreSQL tells `$1 IS NULL OR tenant = $1` from two values, of which the first has no type. Catches one
    value sent as two."""
    counts = [places([limit.written()]) for limit in (base, scope)]
    assert [places([grouped(limit.written())]) for limit in (base, scope)] == counts


def test_every_shape_of_limit_leaves_out_some_rows_and_keeps_some(leg: Leg):
    """PRD-F31: what the properties above draw does limit. Catches a store in which a shape keeps every row or none, so
    that a limit left out would not show."""
    reached = Reached()
    with leg.engine.connect() as connection:
        for name in SHAPES:
            for values in ((1, 2), (2, 1)):
                if 0 < len(alone(connection, Drawn(name, values=values).written())) < 2 * len(SIX_ROWS):
                    reached[name] += 1
    assert reached.lacks(list(SHAPES)) == []
