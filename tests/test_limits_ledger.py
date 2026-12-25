"""The ways in which a limit of a `SQLTable` was found to show a row or a count it leaves out (PRD-F31), up to 2.8.2,
each asked again: two users in turn, through one total and one options
cache, as the base filter and as the scope, and beside a table's child texts. The answer is the database's own to each
limit alone, read by SQLAlchemy without its cache of statements; a limit may also be refused. It runs on SQLite and on
the database of DTB_SQL_URL. Those that need a session's setting, a type of the app's, a vector or another source are
tests/test_sql_scope.py's (PRD-C15, PRD-F49).
"""

from collections.abc import Callable
from collections.abc import Iterator
from typing import Any
from typing import NamedTuple

import pytest
from sqlalchemy import Boolean
from sqlalchemy import Connection
from sqlalchemy import Integer
from sqlalchemy import and_
from sqlalchemy import bindparam
from sqlalchemy import exists
from sqlalchemy import func
from sqlalchemy import literal
from sqlalchemy import literal_column
from sqlalchemy import not_
from sqlalchemy import or_
from sqlalchemy import select
from sqlalchemy import text
from sqlalchemy import true
from sqlalchemy import type_coerce
from sqlalchemy.orm import aliased

from datatables_backend import Column
from datatables_backend import DTResponse
from datatables_backend import FullTextSearch
from datatables_backend import OptionsCache
from datatables_backend import SchemaError
from datatables_backend import TotalCache
from datatables_backend.sqlalchemy import ChildText
from datatables_backend.sqlalchemy import SQLTable

from .conftest import request
from .limit_kinds import SIX_ROWS
from .test_limits_sql import EitherOwner
from .test_limits_sql import Leg
from .test_limits_sql import Reader
from .test_limits_sql import Sharing
from .test_limits_sql import chunks
from .test_limits_sql import docs
from .test_limits_sql import filled
from .test_limits_sql import leg as leg  # noqa: PLC0414  # the fixture, for this module
from .test_limits_sql import shares
from .test_limits_sql import store_of
from .test_limits_sql import users

SEEDS = [0, 7, 14, 33, 58]
_OF: Any = docs.c
_OPEN = 'tenant = {u} OR owner = 3'

type Written = Callable[[int], Any]


class Found(NamedTuple):
    """A find: what the base filter and the scope of the user ``u`` (1 or 2) are, and whether they are refused now."""

    base: Written
    scope: Written
    refused: bool = False


def _tenant(u: int) -> Any:
    return _OF.tenant == u


def _pinned(_u: int) -> Any:
    return _OF.owner <= 2


def _only(u: Any) -> Any:
    return aliased(Reader, select(Reader).where(Reader.user_id == u).subquery())


def _joined(u: Any) -> Any:
    only = _only(u)
    return _OF.id.in_(select(Sharing.shared_id).join(only, only.user_id == Sharing.reader))


def _conditioned(u: Any) -> Any:
    return _OF.id.in_(select(Sharing.shared_id).join(Sharing.user.and_(Reader.user_id == u)))


def _unread(u: int) -> Any:
    """The rows without a chunk of an author of the realm, by a subquery over the chunks and another table."""
    author = users.alias()
    return _OF.id.not_in(select(chunks.c.doc_id).where(chunks.c.author == author.c.user_id, author.c.realm == u))


def _tied_to_nothing(u: int) -> Any:
    twin = chunks.alias()
    words = select(chunks.c.body).where(chunks.c.author == u, chunks.c.doc_id == _OF.id)
    return _OF.id.not_in(select(twin.c.doc_id).where(twin.c.doc_id == _OF.id, twin.c.body.in_(words)))


def _default(u: int) -> Any:
    twin = docs.alias()
    mine = select(shares.c.shared_id).where(shares.c.reader == bindparam('me')).params(me=3)
    return _OF.id.in_(select(twin.c.id).where(twin.c.id.in_(mine)).params(me=u))


def _cte(name: str | None) -> Written:
    def written(u: int) -> Any:
        read = select(shares.c.shared_id).where(shares.c.reader == u).cte(name)
        return _OF.id.in_(select(read.c.shared_id))

    return written


#: The finds, by the name the notes of the check have for them
FOUND: dict[str, Found] = {
    # two limits side by side
    'S1: text with an OR beside a limit': Found(_pinned, lambda u: text(_OPEN.format(u=u))),
    'S1: a literal column': Found(_pinned, lambda u: literal_column(_OPEN.format(u=u), Boolean)),
    'S1: an own construct': Found(_tenant, lambda u: EitherOwner(_OF.owner)),
    'S1: an own operator': Found(_pinned, lambda u: _tenant(u).op('OR', precedence=20, return_type=Boolean())(_OF.owner == 3)),
    'V1: one name in two limits': Found(
        lambda u: text('owner <= :id').bindparams(id=2), lambda u: text('tenant = :id').bindparams(id=u + 2), refused=True),
    'reads: two names the other way round': Found(
        lambda u: text('tenant = :a OR owner = :b').bindparams(a=u, b=3 - u), _pinned),
    'V1: one name for one value': Found(lambda u: _OF.owner <= bindparam('id', u), lambda u: _OF.tenant == bindparam('id', u)),
    'round 2: a name inside any()': Found(
        lambda u: _OF.owner <= bindparam('id', 3),
        lambda u: _OF.id.in_(select(Sharing.shared_id).where(Sharing.user.has(Reader.user_id == bindparam('id', u)))), refused=True),
    'round 3: a name in a join': Found(
        lambda u: _conditioned(bindparam('id', 3)), lambda u: _conditioned(bindparam('id', u)), refused=True),
    'round 3: a name in a joined class': Found(
        lambda u: _joined(bindparam('id', 3)), lambda u: _joined(bindparam('id', u)), refused=True),
    'round 3: a name in both kinds of join': Found(
        lambda u: _conditioned(bindparam('id', 3)), lambda u: _joined(bindparam('id', u)), refused=True),
    # inside one limit
    'V2: text with an OR in an and_()': Found(_pinned, lambda u: and_(text(_OPEN.format(u=u)), _OF.pinned), refused=True),
    'V2: in a not_()': Found(_pinned, lambda u: not_(literal_column(_OPEN.format(u=u), Boolean)), refused=True),
    'V2: in an exists()': Found(
        _pinned, lambda u: exists().where(text(f'reader = {u} OR level = 1'), shares.c.shared_id == _OF.id), refused=True),
    'round 1: under a label': Found(
        _pinned, lambda u: and_(literal_column(_OPEN.format(u=u), Boolean).label('x'), _OF.pinned), refused=True),
    'round 1: under a type': Found(
        _pinned, lambda u: and_(type_coerce(literal_column(_OPEN.format(u=u)), Boolean), _OF.pinned), refused=True),
    'round 1: a construct in an and_()': Found(
        _tenant, lambda u: and_(EitherOwner(_OF.owner), _OF.pinned), refused=True),
    'round 2: text in any()': Found(
        _pinned, lambda u: _OF.id.in_(select(Sharing.shared_id).where(Sharing.user.has(text(f'user_id = {u} OR realm = 2')))), refused=True),
    'round 3: text in a join': Found(
        _pinned, lambda u: _OF.id.in_(select(Sharing.shared_id).join(Sharing.user.and_(text(f'user_id = {u} OR realm = 2')))), refused=True),
    # values
    'wave 2: a value of a callable': Found(
        _pinned, lambda u: _OF.tenant.is_distinct_from(bindparam('me', callable_=lambda: u, type_=Integer))),
    'wave 2: the plain value beside it': Found(_pinned, lambda u: _OF.tenant.is_distinct_from(bindparam('me', u))),
    'diff: text that is a piece of an operator': Found(_pinned, lambda u: _OF.owner - literal_column(f'{u} - 1') > 0),
    'reads: one value in two places': Found(
        _pinned, lambda u: text(':me IS NULL OR tenant = :me').bindparams(bindparam('me', u, type_=Integer))),
    'round 2: a default by params': Found(_pinned, _default),
    'round 2: a value nobody gave': Found(_pinned, lambda u: text(':me IS NULL OR tenant = :me'), refused=True),
    'round 3: a value by params over a join': Found(
        _pinned, lambda u: _OF.id.in_(select(Sharing.shared_id).join(Sharing.user.and_(Reader.user_id == bindparam('me', u))))),
    'design: a joined class of the first user': Found(_pinned, _joined),
    'design: the same as both limits': Found(_joined, _joined),
    'round 4: a condition of a join': Found(_pinned, _conditioned),
    'round 4: a type of a relationship': Found(
        _pinned, lambda u: _OF.id.in_(select(Sharing.shared_id).join(Sharing.user.of_type(_only(u))))),
    'round 4: two CTEs of one name': Found(_cte('seen'), _cte('seen'), refused=True),
    'round 4: two CTEs without a name': Found(_cte(None), _cte(None)),
    # the tables the library joins
    'S5: not in the chunks and users': Found(_pinned, _unread),
    'wave 1 A: a subquery in a subquery': Found(_pinned, _tied_to_nothing),
    'S5: not exists over the chunks': Found(
        _pinned, lambda u: ~exists().where(chunks.c.doc_id == _OF.id, chunks.c.author == u)),
    # what is no condition
    'wave 1 C: a value for a condition': Found(_pinned, lambda u: _OF.tenant, refused=True),
    'wave 1 D: a not_() of nothing': Found(_pinned, lambda u: not_(and_(true(), _OF.id < 0)) if u == 1 else true()),
    'wave 1: another table': Found(_pinned, lambda u: shares.c.reader == u, refused=True),
    'wave 1: an or_() of nothing': Found(_pinned, lambda u: or_(*[]), refused=True),
    'a bound True': Found(_pinned, lambda u: literal(True), refused=True),
    'True': Found(_pinned, lambda u: True, refused=True),
}  # fmt: skip


COLUMNS = [Column('id'), Column('s', options=True), Column('n', options=True)]
WHOLE = request('id', 's', 'n', length=50, searchPanes_options={'viewCount': True})
SEARCHED = request('id', 's', 'n', length=50, search={'value': 'e'}, searchPanes_options={'viewCount': True, 'viewTotal': True})  # fmt: skip


@pytest.fixture(scope='module')
def ledger(leg: Leg) -> Iterator[Leg]:
    with leg.engine.begin() as connection:
        filled(connection, store_of(SIX_ROWS, SEEDS))
    yield leg


def alone(connection: Connection, limit: Any) -> set[int]:
    return set(connection.scalars(select(docs.c.id).where(limit), execution_options={'compiled_cache': None}))


def table_of(base: Any, *, texts: bool, **caches: Any) -> SQLTable:
    """A table over the documents, which ranks them by their chunks' texts where ``texts``, so that it joins these."""
    ranked: dict[str, Any] = {
        'full_text_search': FullTextSearch(lambda words: (chunks.c.body.contains(words), func.length(chunks.c.body))),
        'child_text': ChildText(chunks, 'doc_id'),
    }
    return SQLTable(docs, COLUMNS, unique_key='id', base_filter=base, **(ranked if texts else {}), **caches)


def shown(answer: DTResponse) -> tuple[set[int], int, int]:
    return {int(row['id']) for row in answer.data}, answer.recordsTotal, answer.recordsFiltered


@pytest.mark.filterwarnings('ignore::sqlalchemy.exc.SADeprecationWarning')  # an or_() of nothing
@pytest.mark.parametrize('turned', [False, True], ids=['as-found', 'turned'])
@pytest.mark.parametrize('name', FOUND)
def test_no_find_shows_a_row_again(ledger: Leg, name: str, turned: bool):
    """Catches each find come back: rows, counts, lists or matches that one of the two limits leaves out, the first
    user's shown to the second, and a right pair of limits refused."""
    found = FOUND[name]
    base, scope = (found.scope, found.base) if turned else (found.base, found.scope)
    caches: dict[str, Any] = {'total_cache': TotalCache(600), 'options_cache': OptionsCache(600)}
    with ledger.engine.connect() as connection:
        red = set(connection.scalars(select(chunks.c.doc_id).where(chunks.c.body.contains('red'))))
        for u in (1, 2, 1, 2):
            if found.refused:
                with pytest.raises((SchemaError, TypeError)):
                    table_of(base(u), texts=False, **caches).fetch_sync(WHOLE, connection, scope=scope(u))
                continue
            both = alone(connection, base(u)) & alone(connection, scope(u))
            table, texted = (table_of(base(u), texts=texts, **caches) for texts in (False, True))
            plain = table_of(None, texts=False)
            for params in (WHOLE, SEARCHED):
                answer = table.fetch_sync(params, connection, scope=scope(u))
                assert answer == plain.fetch_sync(params, connection, scope=docs.c.id.in_(sorted(both)))
            whole = texted.fetch_sync(WHOLE, connection, scope=scope(u))
            assert shown(whole) == (both, len(both), len(both))
            ranked = texted.fetch_sync(WHOLE, connection, scope=scope(u), query_text='red')
            assert shown(ranked) == (both & red, len(both), len(both & red))
