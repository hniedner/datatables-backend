"""The limits' invariant on SQL (PRD-F31, PRD-C15, PRD-C19): with a base filter and a scope, each absent or any kind of
limit, `SQLTable` answers a request exactly as a table without limits answers it over a store that holds only the rows
both let through. The rows, their order, both counts, every option list with its totals and counts, and an error's code
are compared as they are sent.

The oracle is the library itself without a limit, whose answers tests/test_reference_properties.py holds against the
PRD: the store is filled, the limited tables answer, the rows a Python predicate of each limit leaves out are deleted,
and a table without limits answers the same request. What stays in the store beside the rows (their chunks, shares and
profiles) stays for the deleted ones too, as it would in the app's database.

The first property runs on the database of DTB_SQL_URL too, with the kinds every database can read; the second, search
by meaning, on SQLite with sqlite-vec alone. The tables are this module's own (``dtb_test_limits_...``).
"""

from collections.abc import Callable
from collections.abc import Iterable
from collections.abc import Iterator
from contextlib import AbstractContextManager
from contextlib import contextmanager
from dataclasses import dataclass
from dataclasses import replace
from datetime import UTC
from datetime import date
from datetime import datetime
from functools import partial
from importlib import import_module
from itertools import product
import json
import os
from platform import python_version_tuple
import sqlite3
from typing import Any
from typing import Literal
from typing import NamedTuple
from typing import override

from hypothesis import assume
from hypothesis import example
from hypothesis import given
from hypothesis import strategies as st
import pytest
import sqlalchemy
from sqlalchemy import BigInteger
from sqlalchemy import Boolean
from sqlalchemy import Column as SQLColumn
from sqlalchemy import ColumnElement
from sqlalchemy import Connection
from sqlalchemy import Date
from sqlalchemy import DateTime
from sqlalchemy import Engine
from sqlalchemy import Integer
from sqlalchemy import LargeBinary
from sqlalchemy import MetaData
from sqlalchemy import String
from sqlalchemy import Table
from sqlalchemy import TextClause
from sqlalchemy import and_
from sqlalchemy import bindparam
from sqlalchemy import case
from sqlalchemy import cast
from sqlalchemy import create_engine
from sqlalchemy import event as sql_event
from sqlalchemy import exists
from sqlalchemy import false
from sqlalchemy import func
from sqlalchemy import literal
from sqlalchemy import literal_column
from sqlalchemy import not_
from sqlalchemy import or_
from sqlalchemy import select
from sqlalchemy import text
from sqlalchemy import true
from sqlalchemy import tuple_
from sqlalchemy import type_coerce
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session
from sqlalchemy.orm import aliased
from sqlalchemy.orm import foreign
from sqlalchemy.orm import registry
from sqlalchemy.orm import relationship
from sqlalchemy.orm import with_loader_criteria
from sqlalchemy.sql.elements import Grouping
from sqlalchemy.sql.functions import FunctionElement

from datatables_backend import Column
from datatables_backend import DTResponse
from datatables_backend import FullTextSearch
from datatables_backend import OptionsCache
from datatables_backend import SchemaError
from datatables_backend import TotalCache
from datatables_backend import VectorSearch
from datatables_backend.sqlalchemy import ChildText
from datatables_backend.sqlalchemy import ChildVectors
from datatables_backend.sqlalchemy import SQLTable

from .conftest import NO_LOADABLE_EXTENSIONS
from .conftest import SQL_URLS
from .conftest import guide_listeners
from .conftest import request
from .conftest import server_examples
from .limit_kinds import EACH_PART
from .limit_kinds import LIKE
from .limit_kinds import Asked
from .limit_kinds import Kinds
from .limit_kinds import Limit
from .limit_kinds import LimitKind
from .limit_kinds import Reached
from .limit_kinds import Row
from .limit_kinds import allowed
from .limit_kinds import ask
from .limit_kinds import asked
from .limit_kinds import equal
from .limit_kinds import every
from .limit_kinds import limits
from .limit_kinds import names_of
from .limit_kinds import negated
from .limit_kinds import some
from .limit_kinds import spread
from .limit_kinds import with_likes
from .limit_kinds import written
from .test_reference_properties import M_TYPE
from .test_sql_vector_sqlite import blob

# -- the store ---

metadata = MetaData()
docs = Table(
    'dtb_test_limits_docs',
    metadata,
    SQLColumn('id', Integer, primary_key=True, autoincrement=False),
    SQLColumn('ref', Integer),
    SQLColumn('s', String(20)),
    SQLColumn('t', String(20)),
    SQLColumn('n', BigInteger),
    SQLColumn('d', Date),
    SQLColumn('b', Boolean),
    SQLColumn('m', M_TYPE),
    SQLColumn('tenant', Integer),
    SQLColumn('owner', Integer),
    SQLColumn('pinned', Boolean),
    SQLColumn('tags', String(20)),
    SQLColumn('embedding', LargeBinary),
)
users = Table(
    'dtb_test_limits_users',
    metadata,
    SQLColumn('user_id', Integer, primary_key=True, autoincrement=False),
    SQLColumn('realm', Integer),
)
shares = Table(
    'dtb_test_limits_shares',
    metadata,
    SQLColumn('share_id', Integer, primary_key=True, autoincrement=False),
    SQLColumn('shared_id', Integer),
    SQLColumn('reader', Integer),
    SQLColumn('level', Integer),
)
profiles = Table(
    'dtb_test_limits_profiles',
    metadata,
    SQLColumn('profile_id', Integer, primary_key=True, autoincrement=False),
    SQLColumn('team', Integer),
)
chunks = Table(
    'dtb_test_limits_chunks',
    metadata,
    SQLColumn('chunk_id', Integer, primary_key=True, autoincrement=False),
    SQLColumn('doc_id', Integer),
    SQLColumn('author', Integer),
    SQLColumn('body', String(20)),
    SQLColumn('model', Integer),
    SQLColumn('vector', LargeBinary, quote=True),
)
models = Table(
    'dtb_test_limits_models',
    metadata,
    SQLColumn('model_id', Integer, primary_key=True, autoincrement=False),
    SQLColumn('maker', Integer),
)
#: The realm of each user
REALMS = {1: 1, 2: 1, 3: 2}
VECTORS: list[list[int] | None] = [[1, 0, 0], [0, 1, 0], [1, 1, 0], None, [0, 1, 2], [-1, 0, 1], [0, 0, 0]]


def owned(row: Row, seed: int) -> Row:
    """``row`` with what it belongs to and what belongs to it, all read off one number (0 to 419), so that Hypothesis
    draws and shrinks one: a tenant, an owner, tags, a team, shares and chunks."""
    tenant, tag = (1, 2, 1, None)[seed % 4], seed % 7
    return {
        **row,
        'ref': row['id'] % LIKE,
        'tenant': tenant,
        'owner': 1 + seed % 3,
        'pinned': seed % 5 < 2,
        'tags': [tag, tag + 1],
        'team': 1 + seed // 3 % 3,
        'embedding': VECTORS[seed % len(VECTORS)],
        'shares': [(reader, 1 + (seed + reader) % 3) for reader in (1, 2, 3) if seed // reader % 3 == 0],
        'chunks': [
            (1 + (seed + place) % 3, ('red', 'a red', 'b')[(seed // 2 + place) % 3], 1 + place % 2,
             VECTORS[(seed + 2 * place) % len(VECTORS)])
            for place in range(seed % 4)
        ],
    }  # fmt: skip


def store_of(rows: list[Row], seeds: list[int]) -> list[Row]:
    """Each row and its like of another tenant, and whether its owner has any row with a chunk of the author 1's."""
    store = [owned(row, seeds[place % len(seeds)] + 5 * place) for place, row in enumerate(with_likes(rows))]
    writers = {row['owner'] for row in store if any(author == 1 for author, *_ in row['chunks'])}
    return [{**row, 'owner_wrote': row['owner'] in writers} for row in store]


def stored(vector: list[int] | None) -> bytes | None:
    return None if vector is None else blob(vector)


def filled(connection: Connection, rows: list[Row]) -> None:
    """The store holding ``rows`` and what belongs to them."""
    held: dict[Table, list[dict[str, Any]]] = {
        docs: [
            {
                **{column.name: row.get(column.name) for column in docs.c},
                'tags': f'[{row["tags"][0]}, {row["tags"][1]}]',
                'embedding': stored(row['embedding']),
            }
            for row in rows
        ],
        profiles: [{'profile_id': row['id'], 'team': row['team']} for row in rows],
        shares: [
            {'shared_id': row['id'], 'reader': reader, 'level': level}
            for row in rows
            for reader, level in row['shares']
        ],
        chunks: [
            {'doc_id': row['id'], 'author': author, 'body': body, 'model': model, 'vector': stored(vector)}
            for row in rows
            for author, body, model, vector in row['chunks']
        ],
    }
    for table, numbered in ((shares, 'share_id'), (chunks, 'chunk_id')):
        held[table] = [{numbered: number, **each} for number, each in enumerate(held[table], 1)]
    for table, values in held.items():
        connection.execute(table.delete())
        if values:
            connection.execute(table.insert(), values)


# -- the limits, each with the rows it keeps ---

type Reach = Callable[[str], Any]


class Sharing:
    reader: Any = None
    shared_id: Any = None
    user: Any = None


class Reader:
    user_id: Any = None


mapped = registry()
mapped.map_imperatively(Reader, users)
mapped.map_imperatively(
    Sharing,
    shares,
    properties={'user': relationship(Reader, primaryjoin=foreign(shares.c.reader) == users.c.user_id, viewonly=True)},
)


def _only(reader: Any) -> Any:
    """The class of one reader: SQLAlchemy keeps its subquery where a copy of a limit does not reach it."""
    return aliased(Reader, select(Reader).where(Reader.user_id == reader).subquery())


def _shared_with(reader: Any, how: str) -> Any:
    """The rows shared with ``reader``, in the ways of the ORM."""
    read = select(Sharing.shared_id)
    return {
        'class': lambda: read.join(only := _only(reader), only.user_id == Sharing.reader),
        'type': lambda: read.join(Sharing.user.of_type(_only(reader))),
        'condition': lambda: read.join(Sharing.user.and_(Reader.user_id == reader)),
        'cte': lambda: select(aliased(Sharing, select(Sharing).where(Sharing.reader == reader).cte()).shared_id),
    }[how]()


def _exists_for(c: Reach, reader: int) -> Any:
    only = _only(reader)
    return (
        select(Sharing.shared_id)
        .join(only, only.user_id == Sharing.reader)
        .where(Sharing.shared_id == c('id'))
        .exists()
    )


class Hidden(ColumnElement[bool]):
    """A construct of the app's that shows SQLAlchemy nothing of what it holds."""

    type = Boolean()
    inherit_cache = False

    def __init__(self, held: Any) -> None:
        self.held = held


@compiles(Hidden)
def _hidden(element: Hidden, compiler: Any, **kw: Any) -> str:
    return f'({compiler.process(element.held, **kw)})'


class EitherOwner(FunctionElement[bool]):
    """A construct of the app's own that writes an OR, without parentheses."""

    type = Boolean()
    inherit_cache = True


@compiles(EitherOwner)
def _either_owner(element: EitherOwner, compiler: Any, **kw: Any) -> str:
    owner = compiler.process(next(iter(element.clauses)), **kw)
    return f'{owner} = 1 OR {owner} = 3'


def _truth(expression: Any) -> Any:
    return type_coerce(expression, Boolean)


def _readers(*conditions: Any) -> Any:
    """The rows shared under ``conditions``."""
    return select(shares.c.shared_id).where(*conditions)


def _authors(*conditions: Any) -> Any:
    """The rows with a chunk under ``conditions``."""
    return select(chunks.c.doc_id).where(*conditions)


def _of_realm_2(c: Reach) -> Any:
    """The rows but those with a chunk whose author is of realm 2: a subquery over the chunks and another table."""
    user = users.alias()
    return c('id').not_in(_authors(chunks.c.author == user.c.user_id, user.c.realm == 2))


def _unlike_the_first(c: Reach, correlate: Callable[[Any], Any]) -> Any:
    """The rows but those with a chunk whose words are among those of the author 1's: a subquery in a subquery."""
    twin = chunks.alias()
    words = select(chunks.c.body).where(chunks.c.author == 1, chunks.c.doc_id == c('id'))
    return c('id').not_in(select(twin.c.doc_id).where(twin.c.doc_id == c('id'), twin.c.body.in_(correlate(words))))


def _in_a_cte(c: Reach) -> Any:
    read = _authors(chunks.c.author == 2).cte()
    return c('id').in_(select(read.c.doc_id))


def _own_profile(c: Reach) -> Any:
    team = select(profiles).where(profiles.c.team < 3).subquery()
    return and_(team.c.profile_id == c('id'), team.c.team == 1)


def _own_user(c: Reach) -> Any:
    user = users.alias()
    return and_(user.c.user_id == c('owner'), user.c.realm == 1)


def _tagged(c: Reach, *, joins: bool) -> Any:
    tags = func.json_each(c('tags')).table_valued('value')
    return tags.c.value == 3 if joins else exists().select_from(tags).where(tags.c.value == 3)


def _reads(row: Row, reader: int) -> bool:
    return any(each == reader for each, _ in row['shares'])


def _wrote(row: Row, *authors: int) -> bool:
    return any(chunk[0] in authors for chunk in row['chunks'])


def _likes_the_first(row: Row) -> bool:
    firsts = {body for author, body, *_ in row['chunks'] if author == 1}
    return any(body in firsts for _, body, *_ in row['chunks'])


_SHARED = shares.c.shared_id
_TENANT_1: Callable[[Row], Any] = lambda row: equal(row['tenant'], 1)  # noqa: E731
_TENANT_2_OR_OWNER_1: Callable[[Row], Any] = lambda row: some(equal(row['tenant'], 2), row['owner'] == 1)  # noqa: E731
_OPEN = 'tenant = 2 OR owner = 1'

#: The kinds every database reads
PORTABLE: Kinds = {
    # columns
    'tenant 1': LimitKind(lambda c: c('tenant') == 1, _TENANT_1),
    'tenant 2': LimitKind(lambda c: c('tenant') == 2, lambda row: equal(row['tenant'], 2)),
    'not tenant 1': LimitKind(lambda c: c('tenant') != 1, lambda row: negated(_TENANT_1(row))),
    'no tenant': LimitKind(lambda c: c('tenant').is_(None), lambda row: row['tenant'] is None),
    'not distinct': LimitKind(lambda c: c('tenant').is_not_distinct_from(1), lambda row: row['tenant'] == 1),
    'a boolean': LimitKind(lambda c: c('pinned'), lambda row: row['pinned']),
    'a boolean compared': LimitKind(lambda c: c('pinned') == false(), lambda row: not row['pinned']),
    'between': LimitKind(lambda c: c('owner').between(2, 3), lambda row: row['owner'] > 1),
    'two columns': LimitKind(lambda c: c('tenant') <= c('owner'), lambda row: _at_most(row['tenant'], row['owner'])),
    'in': LimitKind(lambda c: c('owner').in_([1, 3]), lambda row: row['owner'] != 2),
    'in, tenants': LimitKind(lambda c: c('tenant').not_in([2]), lambda row: negated(equal(row['tenant'], 2))),
    'in nothing': LimitKind(lambda c: c('owner').in_([]), lambda row: False),
    'not in nothing': LimitKind(lambda c: c('owner').not_in([]), lambda row: True),
    'true': LimitKind(lambda c: true(), lambda row: True),
    'false': LimitKind(lambda c: false(), lambda row: False),
    'a case': LimitKind(
        lambda c: case((c('owner') == 1, c('tenant')), else_=2) == 2,
        lambda row: equal(row['tenant'], 2) if row['owner'] == 1 else True,
    ),
    'a function': LimitKind(lambda c: func.coalesce(c('tenant'), 1) == 1, lambda row: row['tenant'] != 2),
    'a label': LimitKind(lambda c: or_(c('tenant') == 2, c('owner') == 1).label('mine'), _TENANT_2_OR_OWNER_1),
    'a type': LimitKind(lambda c: _truth(or_(c('tenant') == 2, c('owner') == 1)), _TENANT_2_OR_OWNER_1),
    # SQL text
    'text': LimitKind(lambda c: text('tenant = 1'), _TENANT_1),
    'text with an or': LimitKind(lambda c: text(_OPEN), _TENANT_2_OR_OWNER_1),
    'a literal column': LimitKind(lambda c: literal_column(_OPEN, Boolean), _TENANT_2_OR_OWNER_1),
    # no `(a OR b) IS NULL`: Oracle 23.26 leaves out rows of it (docs/databases.md)
    'a literal column of no type': LimitKind(
        lambda c: literal_column(f'(CASE WHEN ({_OPEN}) THEN 1 ELSE 0 END)') == 0,
        lambda row: _TENANT_2_OR_OWNER_1(row) is not True),
    'a literal column with a label': LimitKind(
        lambda c: literal_column(_OPEN, Boolean).label('open'), _TENANT_2_OR_OWNER_1),
    'a literal column with a type': LimitKind(lambda c: _truth(literal_column(_OPEN)), _TENANT_2_OR_OWNER_1),
    'text in a subquery': LimitKind(
        lambda c: c('id').in_(_readers(shares.c.level > 1, text('reader = 1 OR reader = 2'))),
        lambda row: any(level > 1 and reader < 3 for reader, level in row['shares']),
    ),
    # named values: each `:id` is a value of its own. `.params()` gives its value to every `:id` of the limit it is in
    'a named value': LimitKind(lambda c: c('owner') <= bindparam('id', 2), lambda row: row['owner'] <= 2),
    'the same name in text': LimitKind(
        lambda c: text('owner >= :id').bindparams(id=2), lambda row: row['owner'] >= 2),
    'a value by params': LimitKind(
        lambda c: text('tenant = :id').bindparams(id=0).params(id=1), _TENANT_1, alone=True),
    'a list by name': LimitKind(
        lambda c: c('owner').in_(bindparam('id', [2, 3], expanding=True)), lambda row: row['owner'] > 1),
    'a value in a subquery': LimitKind(
        lambda c: c('id').in_(_readers(shares.c.reader == bindparam('id', 0)).params(id=3)), lambda row: _reads(row, 3), alone=True),
    # an operator and a construct of the app's own: what they mean inside another condition is the app's to say
    'an own operator': LimitKind(
        lambda c: (c('tenant') == 2).op('OR', precedence=20, return_type=Boolean())(c('owner') == 1),
        _TENANT_2_OR_OWNER_1, alone=True),
    'an own operator of booleans': LimitKind(
        lambda c: (c('tenant') == 2).bool_op('OR')(c('owner') == 1), _TENANT_2_OR_OWNER_1, alone=True),
    'an own construct': LimitKind(lambda c: EitherOwner(c('owner')), lambda row: row['owner'] != 2),
    # subqueries
    'in a select': LimitKind(lambda c: c('id').in_(_readers(shares.c.reader == 2)), lambda row: _reads(row, 2)),
    'not in a select': LimitKind(
        lambda c: c('id').not_in(_readers(shares.c.reader == 2)), lambda row: not _reads(row, 2)),
    'in a joined select': LimitKind(
        lambda c: c('id').in_(_readers(users.c.realm == 2).join(users, users.c.user_id == shares.c.reader)),
        lambda row: _reads(row, 3),
    ),
    'in the table itself': LimitKind(
        lambda c: c('id').in_(select(docs.c.id).where(docs.c.owner == 2)), lambda row: row['owner'] == 2),
    'exists': LimitKind(
        lambda c: exists().where(c('id') == _SHARED, shares.c.reader == 1), lambda row: _reads(row, 1)),
    'not exists': LimitKind(
        lambda c: ~exists().where(c('id') == _SHARED, shares.c.reader == 1), lambda row: not _reads(row, 1)),
    'exists over a row': LimitKind(
        lambda c: select(literal(1)).select_from(shares).where(c('id') == _SHARED).exists(),
        lambda row: bool(row['shares']),
    ),
    'in an except': LimitKind(
        lambda c: c('id').in_(_readers(shares.c.level > 1).except_(_readers(shares.c.reader == 3))),
        lambda row: any(level > 1 for _, level in row['shares']) and not _reads(row, 3),
    ),
    'a count': LimitKind(
        lambda c: select(func.count()).select_from(shares).where(c('id') == _SHARED).scalar_subquery() >= 2,
        lambda row: len(row['shares']) >= 2,
    ),
    'a scalar': LimitKind(
        lambda c: c('tenant') == select(users.c.realm).where(users.c.user_id == 3).scalar_subquery(),
        lambda row: equal(row['tenant'], 2),
    ),
    # the ORM, for two readers each: the second must not be shown the first one's rows
    **{f'a joined class, {u}': LimitKind(
        lambda c, u=u: c('id').in_(_shared_with(u, 'class')), lambda row, u=u: _reads(row, u)) for u in (1, 2)},
    **{f'a joined type, {u}': LimitKind(
        lambda c, u=u: c('id').in_(_shared_with(u, 'type')), lambda row, u=u: _reads(row, u)) for u in (1, 2)},
    **{f'a condition of a join, {u}': LimitKind(
        lambda c, u=u: c('id').in_(_shared_with(u, 'condition')), lambda row, u=u: _reads(row, u)) for u in (1, 2)},
    **{f'a class of a cte, {u}': LimitKind(
        lambda c, u=u: c('id').in_(_shared_with(u, 'cte')), lambda row, u=u: _reads(row, u)) for u in (1, 2)},
    **{f'exists with a joined class, {u}': LimitKind(
        lambda c, u=u: _exists_for(c, u), lambda row, u=u: _reads(row, u)) for u in (1, 2)},
    'a joined class by name': LimitKind(
        lambda c: c('id').in_(_shared_with(bindparam('id', 3), 'class')), lambda row: _reads(row, 3)),
    'a condition of a join by name': LimitKind(
        lambda c: c('id').in_(_shared_with(bindparam('id', 1), 'condition')), lambda row: _reads(row, 1)),
    # subqueries over the chunks, which a search by meaning joins
    'exists over chunks': LimitKind(
        lambda c: exists().where(chunks.c.doc_id == c('id'), chunks.c.author == 2), lambda row: _wrote(row, 2)),
    'not exists over chunks': LimitKind(
        lambda c: ~exists().where(chunks.c.doc_id == c('id'), chunks.c.author == 2), lambda row: not _wrote(row, 2)),
    'not in chunks and users': LimitKind(_of_realm_2, lambda row: not _wrote(row, 3)),
    'not in chunks of chunks': LimitKind(
        lambda c: _unlike_the_first(c, lambda words: words.correlate_except(chunks)),
        lambda row: not _likes_the_first(row),
    ),
    'not in chunks the app ties': LimitKind(
        lambda c: c('id').not_in(_authors(chunks.c.author == 1).correlate(None)), lambda row: not _wrote(row, 1)),
    'in the owners of chunks, tied to nothing': LimitKind(
        lambda c: c('owner').in_(select(docs.c.owner).where(docs.c.id == chunks.c.doc_id, chunks.c.author == 1)
                                 .correlate(None)),
        lambda row: row['owner_wrote']),
    'a count of chunks': LimitKind(
        lambda c: select(func.count(chunks.c.chunk_id)).where(chunks.c.doc_id == c('id')).scalar_subquery() < 2,
        lambda row: len(row['chunks']) < 2,
    ),
    'in a cte over chunks': LimitKind(_in_a_cte, lambda row: _wrote(row, 2)),
    # joined tables, one row each
    'a joined table': LimitKind(
        lambda c: and_(profiles.c.profile_id == c('id'), profiles.c.team == 2), lambda row: row['team'] == 2, alone=True),
    'a table joined by each arm': LimitKind(
        lambda c: or_(and_(profiles.c.profile_id == c('id'), profiles.c.team == 2),
                      and_(c('id') == profiles.c.profile_id, c('owner') == 1)),
        lambda row: row['team'] == 2 or row['owner'] == 1, alone=True,
    ),
    'a joined subquery': LimitKind(_own_profile, lambda row: row['team'] == 1, alone=True),
    'a joined alias': LimitKind(_own_user, lambda row: REALMS[row['owner']] == 1, alone=True),
}  # fmt: skip


def _at_most(value: int | None, most: int) -> bool | None:
    return None if value is None else value <= most


#: What SQLite alone reads: a list of two columns, the rows of a function, and a function that says who asks (`asking`)
OF_SQLITE: Kinds = {
    'a pair in a list': LimitKind(
        lambda c: tuple_(c('tenant'), c('owner')).in_([(1, 1), (2, 2), (1, 3)]),
        lambda row: some(*(every(equal(row['tenant'], one), row['owner'] == other) for one, other in ((1, 1), (2, 2), (1, 3)))),
    ),
    'exists over a function': LimitKind(lambda c: _tagged(c, joins=False), lambda row: 3 in row['tags']),
    'a joined function': LimitKind(lambda c: _tagged(c, joins=True), lambda row: 3 in row['tags'], alone=True),
    'who asks': LimitKind(lambda c: c('tenant') == func.asking(), lambda row: equal(row['tenant'], row['asks'])),
    'who asks, in text': LimitKind(
        lambda c: text('tenant = asking() OR owner = 3'),
        lambda row: some(equal(row['tenant'], row['asks']), row['owner'] == 3),
    ),
    'who asks, in a subquery': LimitKind(
        lambda c: c('id').in_(_readers(shares.c.reader == func.asking())), lambda row: _reads(row, row['asks'])),
}  # fmt: skip
#: What SQLAlchemy writes with an OR and no parentheses, so that it is refused beside another condition of the app's
OPEN = {
    'text with an or', 'a literal column', 'a literal column with a label', 'a literal column with a type',
    'who asks, in text', 'an own construct',
}  # fmt: skip
#: What holds such a text beside another condition itself
OPEN_INSIDE = {'text in a subquery'}
#: The value each kind gives the name `id`; two values of it in one statement are refused
NAMED: dict[str, Any] = {
    'a named value': 2, 'the same name in text': 2, 'a value by params': 1, 'a list by name': [2, 3],
    'a value in a subquery': 3, 'a joined class by name': 3, 'a condition of a join by name': 1,
}  # fmt: skip


def left_alone(limit: Limit | None) -> Limit | None:
    """What SQLAlchemy makes of ``limit``: one condition without parentheses where only it stays beside `true()` in an
    `and_()`, or beside `false()` in an `or_()`."""
    if limit is None or isinstance(limit, str):
        return limit
    parts: Any = [left_alone(each) for each in limit[1:]]
    stay = [each for each in parts if each != {'and': 'true', 'or': 'false'}.get(limit[0])]
    return stay[0] if limit[0] != 'not' and len(stay) == 1 else (limit[0], *parts)


def opens(limit: Limit | None) -> bool:
    """Whether ``limit``, as SQLAlchemy writes it, holds an OR in text beside another condition, or in a `not_()`."""
    limit = left_alone(limit)
    if limit is None or isinstance(limit, str):
        return limit in OPEN_INSIDE
    wide = OPEN | ({'a type'} if limit[0] == 'not' else set[str]())  # which an `and_()` puts in parentheses itself
    inside = limit[0] in {'and', 'not'} and any(isinstance(each, str) and each in wide for each in limit[1:])
    return inside or any(map(opens, limit[1:]))


def falls_away(limit: Limit | None) -> bool:
    """Whether SQLAlchemy leaves out a part of ``limit``: what stands beside `false()` in an `and_()`, or beside `true()`
    in an `or_()`. What is left out is refused for nothing."""
    if limit is None or isinstance(limit, str):
        return False
    return {'and': 'false', 'or': 'true'}.get(limit[0]) in limit[1:] or any(map(falls_away, limit[1:]))


def share_a_name(given: 'Case', *limits: Limit | None) -> bool:
    """Whether the name `id` has two values in a statement under ``limits``."""
    values = [NAMED[name] for limit in limits for name in names_of(limit) if name in NAMED]
    if given.source == 'subquery':
        values.append(1000)
    return any(value != values[0] for value in values)


ON_SQLITE = not SQL_URLS[0]
ON_MYSQL = SQL_URLS[0].startswith(('mysql', 'mariadb'))
#: SQLAlchemy 2.0 raises an AssertionError for a list of pairs that a statement holds twice, as that of the counted
#: lists holds each limit; tests/test_limits_alone.py has the kind there too, where a list is not counted
_TWICE_ONLY_ON_2_1 = {'a pair in a list'} if sqlalchemy.__version__.startswith('2.0.') else set[str]()
#: SQL text and constructs of the app's typed as a Boolean: SQL Server has none, nor has Oracle for SQLAlchemy 2.0, which
#: then writes `= 1` behind them,
#: `(a OR b = 1)`, which is an error there with this library or without (docs/databases.md)
_OF_A_BOOLEAN = (
    {'a literal column', 'a literal column with a label', 'a literal column with a type', 'an own construct'}
    if SQL_URLS[0].startswith('mssql')
    or (SQL_URLS[0].startswith('oracle') and sqlalchemy.__version__.startswith('2.0.'))
    else set[str]()
)
KINDS: Kinds = {
    name: kind
    for name, kind in ({**PORTABLE, **OF_SQLITE} if ON_SQLITE else PORTABLE).items()
    if name not in _TWICE_ONLY_ON_2_1 | _OF_A_BOOLEAN
}


def _not(condition: Any) -> Any:
    """SQLAlchemy negates no bare `text()` (2.1 fails an assertion), so an app writes it beside something."""
    return not_(and_(literal(1) == 1, condition) if isinstance(condition, TextClause) else condition)


JOINS: dict[str, Callable[..., Any]] = {'and': and_, 'or': or_, 'not': _not}


#: Conditions whose OR SQLAlchemy writes without parentheses inside the app's own limit, as 2.8.1 did: a
#: `type_coerce()` in a `not_()`, a `literal_column()` that is one of two conditions of a subquery's `where()`, text
#: that is one of two of its `having()`. Each showed rows the limit leaves out
WRAPPED: Kinds = {
    'a type in a not': LimitKind(
        lambda c: not_(_truth(or_(c('tenant') == 2, c('owner') == 1))), lambda row: negated(_TENANT_2_OR_OWNER_1(row))),
    'a literal column with a type in a not': LimitKind(
        lambda c: not_(_truth(literal_column(_OPEN))), lambda row: negated(_TENANT_2_OR_OWNER_1(row))),
    'a literal column in a where': LimitKind(
        lambda c: exists().where(literal_column('reader = 1 OR reader = 2', Boolean), c('id') == _SHARED),
        lambda row: any(reader < 3 for reader, _ in row['shares'])),
    'a literal column with a label in a where': LimitKind(
        lambda c: exists().where(literal_column('reader = 1 OR reader = 2', Boolean).label('x'), c('id') == _SHARED),
        lambda row: any(reader < 3 for reader, _ in row['shares'])),
    'text in a having': LimitKind(
        lambda c: c('id').in_(_readers().group_by(_SHARED).having(text('min(reader) = 1 OR max(reader) = 3'))
                              .having(func.count() == 2)),
        lambda row: len(row['shares']) == 2 and (_reads(row, 1) or _reads(row, 3))),
}  # fmt: skip


# -- the sources ---


def _joined() -> Any:
    return docs.join(users, users.c.user_id == docs.c.owner)


#: What a table is built on, and what it calls the column ``id`` of the documents. The subquery holds a named value too
SOURCES: dict[str, Callable[[], tuple[Any, str]]] = {
    'table': lambda: (docs, ''),
    'alias': lambda: (docs.alias('shown'), ''),
    'subquery': lambda: (select(docs).where(docs.c.id < bindparam('id', 1000)).subquery('kept'), ''),
    'cte': lambda: (select(docs).cte('kept'), ''),
    'join': lambda: (_joined(), f'{docs.name}_'),
}

# -- search by meaning ---

type Children = Literal['none', 'chunks', 'joined chunks', 'some chunks']
CHILDREN: list[Children] = ['none', 'chunks', 'joined chunks', 'some chunks']


class Search(NamedTuple):
    """A search by meaning beside the request: over the row's own vector and text or its chunks', by a query
    ``vector``, a query ``text`` or both."""

    children: Children
    vector: list[int] | None
    text: str | None
    distance: Literal['cosine', 'l2'] = 'l2'
    top_k: int = 3


def _children(kind: Children) -> tuple[Any, str]:
    """The chunks as a source, and what it puts before a column's name."""
    if kind == 'joined chunks':
        return chunks.join(models, models.c.model_id == chunks.c.model), f'{chunks.name}_'
    return (chunks, '') if kind == 'chunks' else (select(chunks).where(chunks.c.model == 1).subquery('some'), '')


def _pair(body: Any, other: Any) -> FullTextSearch[Any]:
    """A match written with an OR and no parentheses, by an operator of the app's own, and a score with a named value."""

    def query(words: Any) -> tuple[Any, Any]:
        found = func.instr(func.lower(body), words)
        return (found > 0).op('OR', precedence=20, return_type=Boolean())(other == 2), bindparam('most', 30) - found

    return FullTextSearch(query)


def searching(search: Search | None, source: Any, prefix: str) -> dict[str, Any]:
    """The declarations of ``search`` over ``source``."""
    if search is None:
        return {}
    options = {'distance': search.distance, 'top_k': search.top_k, 'distance_column': 'distance'}
    if search.children == 'none':
        c = source.c
        return {
            'vector_search': VectorSearch(f'{prefix}embedding', 3, **options),
            'full_text_search': _pair(c[f'{prefix}s'], c[f'{prefix}owner']),
        }
    child, before = _children(search.children)
    shown = [Column('chunk', field=f'{before}body')]
    return {
        'vector_search': VectorSearch(f'{before}vector', 3, **options),
        'child_vectors': ChildVectors(child, f'{before}doc_id', columns=shown, unique_key=f'{before}chunk_id'),
        'full_text_search': _pair(child.c[f'{before}body'], child.c[f'{before}author']),
        'child_text': ChildText(child, f'{before}doc_id'),
    }


def searched_for(search: Search | None) -> dict[str, Any]:
    """The keywords of `fetch_sync` for ``search``."""
    if search is None:
        return {}
    given = {'query_vector': search.vector, 'query_text': search.text}
    return {name: value for name, value in given.items() if value is not None}


# -- a case ---


@dataclass(frozen=True)
class Case:
    """A request to one table under ``base`` by two users, each under a scope of their own, who share its caches.
    ``by_ref``: the rows' key is a number each tenant counts for itself, where no user is shown two rows of one."""

    asked: Asked
    seeds: list[int]
    source: str
    base: Limit | None
    scopes: tuple[Limit | None, Limit | None]
    search: Search | None = None
    by_ref: bool = False


SEARCHES = st.builds(
    Search,
    spread(CHILDREN),
    spread([None, [1, 0, 0], [1, 2, 0], [0, 1, 1]]),
    spread(['red', 'a', 'b', None]),
    spread(['cosine', 'l2']),
    spread([2, 5, 30]),
).filter(lambda search: search.vector is not None or search.text is not None)


@st.composite
def limited(draw: st.DrawFn, *, searches: bool) -> Case:
    base, first, second = (draw(limits(KINDS)) for _ in range(3))
    assume(not any(falls_away(each) for each in (base, first, second)))
    source = draw(spread(list(SOURCES)))
    search = draw(SEARCHES) if searches else None
    seeds = draw(st.lists(st.integers(0, 419), min_size=1, max_size=5))
    by_ref = draw(st.booleans())
    return Case(draw(asked(ranks=searches)), seeds, source, base, (first, second), search, by_ref)


class View(NamedTuple):
    """What one user is shown: the limits, who asks, and the rows both limits let through."""

    base: Limit | None
    scope: Limit | None
    asks: int
    rows: list[Row]


def views_of(given: Case, rows: list[Row]) -> list[View]:
    views: list[View] = []
    for asks, scope in enumerate(given.scopes, 1):
        asking = [{**row, 'asks': asks} for row in rows]
        views.append(View(given.base, scope, asks, allowed(asking, (given.base, scope), KINDS)))
    return views


def shared_key(given: Case, views: list[View]) -> bool:
    """Whether the rows' key is `ref`: no user is shown two rows of one, and no chunk belongs to a row by it."""
    refs = [[row['ref'] for row in view.rows] for view in views]
    own = given.search is None or given.search.children == 'none'
    return given.by_ref and own and all(len(set(each)) == len(each) for each in refs)


# -- the database ---


@dataclass
class Leg:
    engine: Engine
    #: Who asks, as the database's function `asking()` says
    asks: list[int]


@contextmanager
def _leg(url: str, asks: list[int], *listeners: Callable[..., None]) -> Iterator[Leg]:
    engine = create_engine(url)
    for each in listeners:
        sql_event.listen(engine, 'connect', each)
    try:
        with engine.begin() as connection:
            metadata.drop_all(connection)
            metadata.create_all(connection)
            connection.execute(users.insert(), [{'user_id': key, 'realm': realm} for key, realm in REALMS.items()])
            connection.execute(models.insert(), [{'model_id': 1, 'maker': 1}, {'model_id': 2, 'maker': 1}])
        yield Leg(engine, asks)
        with engine.begin() as connection:
            metadata.drop_all(connection)
    finally:
        engine.dispose()


def memory_leg(*listeners: Callable[..., None]) -> AbstractContextManager[Leg]:
    """SQLite in memory with a function `asking()`."""
    asks = [1]
    return _leg('sqlite://', asks, _with_asking(asks), *listeners)


@pytest.fixture(scope='module')
def leg() -> Iterator[Leg]:
    """The database of DTB_SQL_URL, else SQLite in memory with a function `asking()`."""
    with memory_leg() if ON_SQLITE else _leg(SQL_URLS[0], [1]) as opened:
        yield opened


@pytest.fixture(scope='module')
def sqlite_vec_leg() -> Iterator[Leg]:
    """SQLite in memory with sqlite-vec too, on every leg; skipped, saying so, where Python cannot load it."""
    if not hasattr(sqlite3.Connection, 'enable_load_extension'):
        assert os.environ.get('DTB_REQUIRE_SQLITE_VEC') != '1', NO_LOADABLE_EXTENSIONS
        pytest.skip(NO_LOADABLE_EXTENSIONS)
    with memory_leg(guide_listeners()[0]) as opened:
        yield opened


def _with_asking(asks: list[int]) -> Callable[..., None]:
    def listener(connection: Any, _record: object) -> None:
        connection.create_function('asking', 0, lambda: asks[0])

    return listener


# -- the property ---


def built(given: Case, base: Limit | None, *, by_ref: bool, caches: dict[str, Any]) -> tuple[SQLTable, Reach]:
    """The table under ``base``, and how a limit names a column of its source."""
    source, prefix = SOURCES[given.source]()

    def reach(name: str) -> Any:
        return source.c[f'{prefix}{name}']

    table = SQLTable(
        source,
        given.asked.columns(lambda name: prefix + ('ref' if by_ref and name == 'id' else name)),
        unique_key='id',
        base_filter=written(base, KINDS, JOINS, reach),
        max_filtered_count=given.asked.bound,
        searchbuilder_options=True,
        **searching(given.search, source, prefix),
        **caches,
    )
    return table, reach


def limited_answers(leg: Leg, given: Case, views: list[View], *, by_ref: bool) -> list[tuple[View, dict[str, Any]]]:
    """What each user is answered, the first of them twice, through one table and its caches; then the second by a table
    of the same caches whose base filter and scope have changed places."""
    caches: dict[str, Any] = {'total_cache': TotalCache(600), 'options_cache': OptionsCache(600)}
    table, reach = built(given, given.base, by_ref=by_ref, caches=caches)
    first, second = views
    asking = [(table, reach, first), (table, reach, second), (table, reach, first)]
    swapped = second._replace(base=second.scope, scope=second.base)
    if opens(swapped.base):
        refuses_base(leg, given, swapped.base, by_ref=by_ref)
    else:
        asking.insert(2, (*built(given, swapped.base, by_ref=by_ref, caches=caches), swapped))
    answers: list[tuple[View, dict[str, Any]]] = []
    for on, named, view in asking:
        leg.asks[0] = view.asks
        scope = written(view.scope, KINDS, JOINS, named)
        with leg.engine.connect() as connection:
            ask_it = partial(sent, on, connection, given, scope=scope)
            if opens(view.scope):
                refused_for_text(ask_it)
            elif share_a_name(given, view.base, view.scope):
                with pytest.raises(SchemaError, match='are named "id"'):
                    ask_it()
            else:
                answers.extend((view, answer) for answer in answered(given, view, ask_it))
    return answers


def answered(given: Case, view: View, ask_it: Callable[[], dict[str, Any]]) -> Iterator[dict[str, Any]]:
    """The answer, none where a table that a limit joins may not stand beside the chunks (PRD-F31)."""
    joins = any('joined' in name for name in {*names_of(view.base), *names_of(view.scope)})
    try:
        yield ask_it()
    except SchemaError as refused:
        assert joins, refused
        assert given.search is not None
        assert given.search.children != 'none'
        assert 'cannot keep both together' in str(refused)


def refuses_base(leg: Leg, given: Case, base: Limit | None, *, by_ref: bool) -> None:
    """A base filter is refused when the table is built, and for a construct of the app's at the request."""
    with leg.engine.connect() as connection:
        refused_for_text(lambda: sent(built(given, base, by_ref=by_ref, caches={})[0], connection, given))


def refused_for_text(ask_it: Callable[[], object]) -> None:
    with pytest.raises(SchemaError, match='holds SQL text with an OR beside another condition'):
        ask_it()


def sent(table: SQLTable, connection: Connection, given: Case, **options: Any) -> dict[str, Any]:
    listing = {} if given.asked.ranked is None else {'ranked': given.asked.ranked}
    response = table.fetch_sync(
        given.asked.params, connection, **{'cache_namespace': 'app', **options}, **listing, **searched_for(given.search)
    )
    return response.to_dict()


def oracle_answers(leg: Leg, given: Case, views: list[View], *, by_ref: bool) -> dict[int, dict[str, Any]]:
    """What a table without limits answers over a store of each user's rows, by who asks."""
    table, _ = built(given, None, by_ref=by_ref, caches={})
    answers: dict[int, dict[str, Any]] = {}
    for view in views:
        with leg.engine.connect() as connection:
            hidden = docs.c.id.not_in([row['id'] for row in view.rows])
            connection.execute(docs.delete().where(hidden))
            answers[view.asks] = sent(table, connection, given)
            connection.rollback()
    return answers


def check(leg: Leg, given: Case, reached: Reached) -> None:
    rows = store_of(given.asked.rows, given.seeds)
    with leg.engine.begin() as connection:
        filled(connection, rows)
    views = views_of(given, rows)
    by_ref = shared_key(given, views)
    if opens(given.base):
        refuses_base(leg, given, given.base, by_ref=by_ref)
        return
    expected = oracle_answers(leg, given, views, by_ref=by_ref)
    for view, answer in limited_answers(leg, given, views, by_ref=by_ref):
        assert spelt_alike(answer) == spelt_alike(expected[view.asks]), (
            f'base filter {view.base}, scope {view.scope}, asked by {view.asks}'
        )
    noted(given, views, expected, reached)


def spelt_alike(answer: Any) -> Any:
    """``answer``, on MySQL and MariaDB with its option lists in small letters: there `Red` and `red` are one entry, named
    by the row that the database happens to read first."""
    if not ON_MYSQL:
        return answer
    if isinstance(answer, dict):
        return {key: value if key == 'data' else spelt_alike(value) for key, value in answer.items()}
    if not isinstance(answer, list) or not all(isinstance(each, dict) for each in answer):
        return answer
    entries = [{key: value.lower() if isinstance(value, str) else value for key, value in e.items()} for e in answer]
    return sorted(entries, key=repr)


def noted(given: Case, views: list[View], expected: dict[int, dict[str, Any]], reached: Reached) -> None:
    """Tells ``reached`` what the answers were made of."""
    by_ref, rows = shared_key(given, views), store_of(given.asked.rows, given.seeds)
    for view in views:
        if opens(view.scope) or share_a_name(given, view.base, view.scope):
            reached.see('refused')
        elif expected[view.asks].get('error') is None and len(view.rows) < len(rows):
            reached.see('answered with rows left out')
            reached.see(*changed_by(given, view, expected[view.asks], by_ref=by_ref))


def changed_by(given: Case, view: View, answer: dict[str, Any], *, by_ref: bool) -> Iterator[str]:
    """What an answer that the limits changed was made of."""
    if view.rows:
        yield from sorted({f'limit: {name}' for limit in (view.base, view.scope) for name in names_of(limit)})
        yield f'source: {given.source}'
        yield from ('key: ref',) if by_ref else ()
    yield from _asked_for(given.asked, answer)
    if given.search is not None and answer['data']:
        vector, words = given.search.vector is not None, given.search.text is not None
        yield f'search: {given.search.children}, vector {vector}, text {words}'


def _asked_for(asked_for: Asked, answer: dict[str, Any]) -> Iterator[str]:
    body = asked_for.body
    parts = {
        'a filter': 0 < answer['recordsFiltered'] < answer['recordsTotal'],
        'pages': 0 < len(answer['data']) < answer['recordsFiltered'],
        'all rows': body['length'] == -1,
        'a tree': 'searchBuilder' in body,
        'panes': bool(answer.get('searchPanes')),
        'cascade': bool(body.get('searchPanes_options', {}).get('cascade')) and bool(body.get('searchPanes')),
        'the last pane': 'searchPanesLast' in body,
        'lists': any((answer.get('columnControl') or {}).values()),
        'ranked': bool(asked_for.ranked),
        'a bound': asked_for.bound is not None,
    }
    return (f'asked: {name}' for name, given in parts.items() if given)


#: What each property must have reached, in an answer that the limits changed
ASKED = ['a filter', 'pages', 'all rows', 'a tree', 'panes', 'cascade', 'the last pane', 'lists', 'a bound']
KEEP_NONE = {'false', 'in nothing'}
CHANGED_BY = [*(f'limit: {name}' for name in KINDS if name not in KEEP_NONE | OPEN_INSIDE), *(f'source: {name}' for name in SOURCES),
              *(f'asked: {name}' for name in ASKED), 'refused']  # fmt: skip


def pinned(cases: Iterable[Case]) -> Callable[[Callable[..., None]], Callable[..., None]]:
    def decorate(test: Callable[..., None]) -> Callable[..., None]:
        for each in reversed(list(cases)):
            test = example(each)(test)
        return test

    return decorate


SEEDS = [0, 7, 14, 33, 58]
_LISTS = {'searchPanes_options': {'viewCount': True, 'viewTotal': True}, 'searchPanes': {'b': ['true']}}
SEARCHED = ask('id', 's', 'n', 'b', search={'value': 'red'}, **_LISTS)
UNFILTERED = ask('id', 's', 'n', 'b')
#: The faults of 2.8.2, each a case of the property
FAULTS = {
    'text beside a limit': Case(SEARCHED, SEEDS, 'table', 'tenant 1', ('text with an or', 'an own operator')),
    'a search beside text': Case(SEARCHED, SEEDS, 'join', None, ('a literal column', 'an own construct')),
    'ranked beside text': Case(replace(UNFILTERED, ranked=[2, 1, 13]), SEEDS, 'alias', None, ('text with an or', None)),
    'text inside a limit': Case(
        UNFILTERED, SEEDS, 'table', None, (('and', 'text with an or', 'a boolean'), ('not', 'a literal column'))
    ),
    'a condition left alone in an or': Case(
        UNFILTERED, SEEDS, 'table', None, ('tenant 1', ('not', ('or', 'false', 'a type')))
    ),
    'one name in two limits': Case(
        UNFILTERED, SEEDS, 'subquery', 'a named value', ('the same name in text', 'a value by params')
    ),
}
for _name in [name for name, one in FAULTS.items() if any(repr(kind) in repr(one.scopes) for kind in _OF_A_BOOLEAN)]:
    del FAULTS[_name]
if ON_SQLITE:
    FAULTS['who asks'] = Case(SEARCHED, SEEDS, 'table', None, ('who asks', 'who asks'))
    FAULTS['who asks, in text'] = Case(SEARCHED, SEEDS, 'table', None, ('who asks, in text', 'who asks, in text'))


def each_kind(*, searches: bool) -> Iterator[Case]:
    """Each kind of limit as the base filter once, alone and beside a scope, over each source in turn, so that none waits
    for a draw."""
    places, wanted = list(SOURCES), [([1, 2, 0], None), (None, 'red'), ([1, 2, 0], 'red')]
    for turn, name in enumerate(KINDS):
        search = Search(CHILDREN[turn % 4], *wanted[turn % 3]) if searches else None
        scopes = (None, ('or', 'not tenant 1', 'in a joined select'))
        place = 'table' if name in NAMED else places[turn % len(places)]  # the subquery's own `id` is another value
        yield Case(UNFILTERED if searches else SEARCHED, SEEDS, place, name, scopes, search)
    for part in EACH_PART:
        if part.ranked is None or not searches:
            search = Search('none', [1, 2, 0], None, top_k=30) if searches else None
            yield Case(part, SEEDS, 'table', None, ('not tenant 1', 'text with an or'), search)
    # each source and each kind of search with rows to show, and rows whose key two tenants share
    for turn, (place, children) in enumerate(product(places, CHILDREN)):
        search = Search(children, *wanted[turn % 3]) if searches else None
        yield Case(UNFILTERED, SEEDS, place, None, ('a boolean compared', 'a function'), search)
    yield Case(UNFILTERED, SEEDS, 'table', 'tenant 1', ('a boolean', 'between'), None, by_ref=True)


@pytest.mark.filterwarnings('ignore::sqlalchemy.exc.SAWarning')
def test_a_limited_table_answers_as_one_over_the_allowed_rows_alone(leg: Leg):
    """PRD-F31, PRD-C15, PRD-C19: the invariant of the module's docstring for searches, SearchBuilder trees, panes,
    ColumnControl, ranked lists, a bound of the count, orders and pages, over every kind of source, through a total
    and an options cache two users and two tables share. Catches a limit written beside another without parentheses, one
    whose named value another takes, one left out of a count or a list, and an entry of a cache shown to another user."""
    reached = Reached()

    @server_examples(350 if ON_SQLITE else 150)
    @given(limited(searches=False))
    @pinned([*FAULTS.values(), *each_kind(searches=False)])
    def holds(case: Case) -> None:
        check(leg, case, reached)

    holds()
    assert reached.lacks([*CHANGED_BY, 'asked: ranked', 'key: ref']) == []
    assert reached.lacks(['answered with rows left out'], least=100) == []


BY_VECTOR = Search('chunks', [1, 0, 0], None)
SEARCH_FAULTS = {
    'chunks and another table': Case(
        UNFILTERED, SEEDS, 'table', None, ('not in chunks and users', 'exists over chunks'), BY_VECTOR
    ),
    'nested chunks': Case(UNFILTERED, SEEDS, 'alias', None, ('not in chunks of chunks', None), BY_VECTOR),
    'chunks the app ties to nothing': Case(
        UNFILTERED, SEEDS, 'table', None, ('in the owners of chunks, tied to nothing', None), BY_VECTOR
    ),
    'child texts': Case(
        UNFILTERED, SEEDS, 'table', None, ('not in chunks and users', 'not exists over chunks'),
        Search('chunks', None, 'red'),
    ),
    'a match with an or': Case(
        UNFILTERED, SEEDS, 'table', 'tenant 1', ('a boolean', 'between'), Search('none', None, 'red', top_k=30)
    ),
    'a distance by a key of two tenants': Case(
        UNFILTERED, SEEDS, 'table', 'tenant 1', ('a boolean', 'between'),
        Search('none', [1, 2, 0], None, top_k=30), by_ref=True,
    ),
}  # fmt: skip


@pytest.mark.filterwarnings('ignore::sqlalchemy.exc.SAWarning')
def test_a_limited_search_by_meaning_answers_as_one_over_the_allowed_rows_alone(sqlite_vec_leg: Leg):
    """PRD-F31, PRD-D26, PRD-F49, PRD-F50: the same with a query vector, a query text or both, over the rows' own vectors
    and texts and over their chunks', a table, a join or a subquery. Catches a limit that a joined chunk changes, a match
    condition that ends the limits beside it, a hidden row that takes a place among the nearest, and a distance or a
    chunk read from a hidden row."""
    reached = Reached()

    @server_examples(200)
    @given(limited(searches=True))
    @pinned([*SEARCH_FAULTS.values(), *each_kind(searches=True)])
    def holds(case: Case) -> None:
        check(sqlite_vec_leg, case, reached)

    holds()
    kinds = [f'search: {children}, vector {vector}, text {words}'
             for children in CHILDREN
             for vector, words in ((True, False), (False, True), (True, True))]  # fmt: skip
    assert reached.lacks([*CHANGED_BY, *kinds]) == []
    assert reached.lacks(['answered with rows left out'], least=100) == []


# -- pinned cases ---


def shown(leg: Leg, *scopes: Any) -> list[list[int]]:
    """The ids a table over the documents shows under each scope, one after the other."""
    table, params = SQLTable(docs, [Column('id')]), request('id', length=50)
    with leg.engine.connect() as connection:
        return [[int(row['id']) for row in table.fetch_sync(params, connection, scope=scope).data] for scope in scopes]


@pytest.mark.parametrize('name', WRAPPED)
def test_a_wrapped_condition_with_an_or_ends_no_condition_around_it(leg: Leg, name: str):
    """PRD-F31: SQLAlchemy writes it as `NOT a OR b` or `a OR b AND c`, and shows rows that the limit leaves out. Catches
    it answered."""
    refused_for_text(lambda: shown(leg, WRAPPED[name].write(lambda column: docs.c[column])))


#: What an app may write around an `OR` or beside one, each a condition of the documents or a piece between two of them
CONDITIONS = [
    'tenant = 1', 'id > 5', 'owner = :case', 'owner = :end', 'id BETWEEN 4 AND 9', "s <> ')'", "s <> '('",
    "s <> 'x OR y'", "s <> 'it''s'", "(s <> ')' AND id > 4)", "s NOT IN ('(', ')', '--', '/*', '*/')",
]  # fmt: skip
JOINING = [
    ' OR ',
    ' AND ',
    '\nor\n',
    ' /* ( */ OR ',
    ' OR /* ) */ ',
    ' -- (\n OR ',
    " OR -- it's )\n ",
    '\tOr ',
    ' /*OR*/ AND ',
]
AROUND = ['{}', '{}', '({})', 'NOT ({})', 'CASE WHEN {} THEN 1 ELSE 0 END = 1', '(CASE WHEN {} THEN 1 ELSE 0 END) = 1']
#: The same as one database alone reads it
_BACKSLASHES = [r"s <> 'it\'s'", r"s <> 'a\'('", r"s <> 'a\')'", "id > 6 # it's (\n", 'id > 6 # )\n']
OF_ONE = {
    'mysql': _BACKSLASHES,
    'mariadb': _BACKSLASHES,
    'postgresql': [
        "s <> $$it's ($$",
        's <> $a$)$a$',
        r"s <> E'it\'s ('",
        'id > 6 /* /* */ ( */',
        'id > 6 /* /* */ ) */',
    ],
    'duckdb': ["s <> $$it's ($$", 's <> $$)$$'],
    'oracle': ["s <> q'[it's (]'", "s <> q'!)!'"],
    'sqlite': ['"s" <> \'(\'', "`s` <> ')'", "[s] <> ')'"],
    'mssql': ["[s] <> 'it''s'", '"s" <> \')\''],
}


@st.composite
def _written_by_an_app(draw: st.DrawFn, conditions: list[str], depth: int = 2) -> str:
    pieces = [
        draw(_written_by_an_app(conditions, depth - 1))
        if depth and draw(st.booleans())
        else draw(st.sampled_from(conditions))
        for _ in range(draw(st.integers(1, 3)))
    ]
    joined = pieces[0] + ''.join(draw(st.sampled_from(JOINING)) + piece for piece in pieces[1:])
    return draw(st.sampled_from(AROUND)).format(joined)


def test_an_or_in_sql_text_ends_no_condition_around_it(leg: Leg):
    """PRD-F31: SQL text at random beside a condition, with quotes, comments, parentheses, `CASE` and names that some
    database reads in another way. Catches rows that the condition leaves out, which a reader of the text let through four
    times; the judge is the database, which reads the same text in parentheses. And catches text in one pair of
    parentheses, as the message advises, answered wrongly."""
    rows = store_of(UNFILTERED.rows, SEEDS)
    with leg.engine.begin() as connection:
        filled(connection, rows)
    seen = {'answered': 0, 'answered with an or': 0, 'refused': 0}

    @server_examples(300)
    @given(_written_by_an_app(CONDITIONS + OF_ONE[leg.engine.dialect.name]))
    def holds(sql: str) -> None:
        values = {name: value for name, value in (('case', 1), ('end', 2)) if f':{name}' in sql}
        beside = docs.c.id > 3
        with leg.engine.connect() as connection:
            alone = select(docs.c.id).where(text(f'({sql}\n)').bindparams(**values))
            kept = sorted(key for key in connection.scalars(alone) if key > 3)
        try:
            answer = sorted(shown(leg, and_(text(sql).bindparams(**values), beside))[0])
        except SchemaError as refused:
            assert 'scope holds SQL text' in str(refused)
            seen['refused'] += 1
            return
        assert answer == kept
        seen['answered with an or' if ' or ' in ' '.join(sql.lower().split()) else 'answered'] += 1

    holds()
    assert min(seen.values()) >= 20, seen


def _in_its_own_way(name: str) -> list[Any]:
    """Conditions beside `tenant = 1` that a database reads as wider than the two, or SQLAlchemy writes so for it."""
    crowded: Any = text('owner = 1 OR owner = 2')
    reader: Any = Reader
    added = with_loader_criteria(Reader, users.c.user_id == docs.c.owner)
    kinds: list[Any] = [
        docs.c.id.in_(select(docs.c.id).where(lambda: crowded, docs.c.owner > 0)),
        select(docs.c.id).where(text('1 = 1 -- mine'), docs.c.owner > 0).limit(1).exists(),
        docs.c.id.between(1, literal_column('5 OR tenant = 2')),
        docs.c.id.op('= 1) OR (1 =')(1),
        select(reader.realm).where(text('realm = 1 OR realm = 2')).options(added).exists(),
        literal_column('owner = 1 AND tenant = 2', Boolean) == docs.c.b,
    ]
    if hasattr(sqlalchemy, 'tstring') and int(python_version_tuple()[1]) >= 14:  # which has `t'...'`
        template = import_module('string.templatelib').Template('owner = 1 OR owner = 2')
        kinds.append(sqlalchemy.tstring(template))
    if name in ('mysql', 'mariadb'):
        kinds.append(cast(crowded, Boolean))
    if name == 'oracle':
        kinds += [
            text('tenant = 1dor owner = 1'),
            text('tenant = (1\uff09 OR owner = 1'),
            text('tenant = \uff081) OR owner = 1'),
            text('b = NOT b'),
            or_(docs.c.b == not_(docs.c.b), docs.c.owner == 1),
            docs.c.b == type_coerce(not_(docs.c.b), Boolean),
            docs.c.b == not_(docs.c.b),
        ]
    return kinds


def test_what_ends_a_condition_in_another_way_is_refused(leg: Leg):
    """PRD-F31: a lambda, a `tstring()`, a `cast()` that MySQL has not, a comment that takes in the next condition, and
    what Oracle alone reads so. Catches each answered beside another condition, which showed another tenant's rows."""
    for limit in _in_its_own_way(leg.engine.dialect.name):
        with pytest.raises(SchemaError, match=r'^scope holds (SQL text|a lambda|a NOT)'):
            shown(leg, and_(limit, docs.c.tenant == 1))


def test_a_comment_at_the_end_is_told_from_one_in_a_quote(leg: Leg):
    """PRD-F31: catches a limit refused for a `--` in a quoted value, and one answered whose comment, behind a sign that
    databases read in different ways or without a blank, takes in what stands behind the limit."""
    with leg.engine.begin() as connection:
        filled(connection, store_of(UNFILTERED.rows, SEEDS))
    assert shown(leg, text("s <> ' -- '")) == shown(leg, text("s <> 'nobody'"))
    unsure = SQLTable(docs, [Column('id')], base_filter=text('id > 1 --2'))  # MySQL reads a sum, so it is built
    if leg.engine.dialect.name in ('mysql', 'mariadb'):
        assert shown(leg, text('id > 1 --2')) == shown(leg, text('id > 3'))
        with pytest.raises(SchemaError, match='ends in a comment'):
            shown(leg, text('id > 1 # mine'))
    else:
        with leg.engine.connect() as connection, pytest.raises(SchemaError, match='ends in a comment'):
            unsure.fetch_sync(request('id'), connection)
    for limit in (r"s <> 'a\' -- mine", "s <> 'a$' AND id > $1 -- mine"):
        with pytest.raises(SchemaError, match='ends in a comment'):
            shown(leg, text(limit))


def test_a_not_behind_a_comparison_is_refused_on_oracle_alone(leg: Leg):
    """PRD-F31: SQLite reads `b = NOT (...)` as it stands. Catches a right limit refused there."""
    if leg.engine.dialect.name != 'sqlite':
        pytest.skip('MySQL has no such form, and Oracle reads another')
    with leg.engine.begin() as connection:
        filled(connection, store_of(UNFILTERED.rows, SEEDS))
    plain, inner = shown(leg, text('b = NOT (tenant = 2)'), text('b = (NOT (tenant = 2))'))
    assert plain == inner != []


def test_a_construct_that_a_later_sqlalchemy_brings_is_read_by_the_sql_it_gives(leg: Leg):
    """PRD-F31: a class of SQLAlchemy's that the library does not know may hold SQL text of the app's, as `tstring()`
    did when it came. Catches it taken for one that writes none, and shown beside another condition."""

    class Later(ColumnElement[bool]):
        __module__ = 'sqlalchemy.sql.later'
        inherit_cache = True

    @compiles(Later)
    def _later(_element: Later, _compiler: Any, **_kw: Any) -> str:  # pyright: ignore[reportUnusedFunction]
        return 'owner = 1 OR owner = 2'

    with pytest.raises(SchemaError, match=r'^scope holds SQL text'):
        shown(leg, and_(Later(), docs.c.tenant == 1))


#: SQL texts whose `OR` stands outside every parenthesis, as some database reads them
OUTSIDE = {
    'behind a quote that a backslash may end': r"s <> '\') OR (1 = 1",
    'an xor, which MySQL has': 'tenant = 1 XOR owner = 1',
    'behind a pair': '(tenant = 1) OR owner = 1',
    'behind a pair of full width, which Oracle reads': '\uff08tenant = 1\uff09 OR owner = 1',
    'behind a parenthesis closed in full width': 'tenant = (1\uff09 OR owner = 1',
}
#: SQL texts that end no condition around them
INSIDE = {
    'an or in a pair of full width': '\uff08tenant = 1 OR owner = 1\uff09',
    'a pair closed in full width': "(tenant = 1\uff09 AND s = 'a'",
    'a pair around a quote with a backslash': r"(s <> 'a\b')",
    'a comment ended by a line break': 'id > 1 -- mine\n',
    'a comment over two lines': 'id > 1 /* this or\n that */',
    'a name that ends in or behind a letter beyond ASCII': 'se\u00f1or = 1',
    'such a name behind a quote with a backslash': "s <> 'a\\b' AND se\u00f1or = 1",
}


@pytest.mark.parametrize('sql', OUTSIDE.values(), ids=OUTSIDE)
def test_an_or_outside_every_parenthesis_is_refused_when_the_table_is_built(sql: str):
    """PRD-F31: catches the `OR` taken for one inside parentheses, a quote or a comment, and the rows that the other
    conditions leave out shown."""
    with pytest.raises(SchemaError, match='holds SQL text with an OR beside another condition'):
        SQLTable(docs, [Column('id')], base_filter=and_(text(sql), docs.c.id > 0))


@pytest.mark.parametrize('sql', INSIDE.values(), ids=INSIDE)
def test_sql_text_that_ends_no_condition_is_taken(sql: str):
    """PRD-F31: catches a right limit refused, so that the app cannot be built."""
    SQLTable(docs, [Column('id')], base_filter=and_(text(sql), docs.c.id > 0))


def test_a_value_given_by_a_callable_is_read_after_a_plain_one(leg: Leg):
    """PRD-F31: `bindparam('id', callable_=...)` limits as the value it gives, also where the same condition with a plain
    value was sent before. Catches SQLAlchemy's kept statement used for it: NULL is sent, and `is_distinct_from` shows
    every tenant's rows. The same without a name."""
    rows = store_of(UNFILTERED.rows, SEEDS)
    with leg.engine.begin() as connection:
        filled(connection, rows)
    kept = [row['id'] for row in rows if row['tenant'] != 1]
    for name in ('id', None):
        plain = docs.c.tenant.is_distinct_from(bindparam(name, 1))
        called = docs.c.tenant.is_distinct_from(bindparam(name, callable_=lambda: 1, type_=Integer))
        assert shown(leg, plain, called, plain) == [kept, kept, kept]
    least = bindparam(None, callable_=lambda: 0, type_=Integer)  # one statement, the callable first here, then there
    one = bindparam(None, callable_=lambda: 1, type_=Integer)
    first = and_(docs.c.tenant.is_distinct_from(one), docs.c.id > 0)
    second = and_(docs.c.tenant.is_distinct_from(1), docs.c.id > least)
    assert shown(leg, first, second) == [kept, kept]


#: The rows of `_open_ended`: the ended ones, and the open ones, which hold the last day
PAST, LASTING = [1, 2], [3, 4]


def _open_ended(session: Session, last: str) -> Table:
    """A table whose open rows hold ``last`` as their last day: the plain day, as SQL, a migration or psycopg stores it, or
    PostgreSQL's `infinity`, which asyncpg stores for Python's `date.max`."""
    stamps = Table(
        'dtb_test_stamps',
        MetaData(),
        SQLColumn('id', Integer, primary_key=True, autoincrement=False),
        SQLColumn('until', Date),
    )
    stamps.create(session.connection())
    session.execute(stamps.insert(), [{'id': key, 'until': date(2024, 3, key)} for key in (*PAST, *LASTING)])
    if session.get_bind().dialect.name == 'postgresql':
        written = text('UPDATE dtb_test_stamps SET until = CAST(CAST(:last AS VARCHAR) AS DATE) WHERE id > 2')
        session.execute(written, {'last': last})  # as text: asyncpg would send the day itself as infinity
    elif last == 'infinity':
        pytest.skip('only PostgreSQL has the date infinity')
    else:
        session.execute(stamps.update().where(stamps.c.id > 2).values(until=date.max))
    return stamps


def _ids(response: DTResponse) -> list[Any]:
    return [row['id'] for row in response.data]


@pytest.mark.parametrize('last', ['9999-12-31', 'infinity'])
@pytest.mark.parametrize('mode', ['sync', 'async'])
async def test_a_limit_by_the_first_day_of_the_last_year_tells_open_rows_from_ended_ones(
    session: Session, async_session: AsyncSession, last: str, mode: str
):
    """PRD-F31, as docs/usage.md advises: a limit that compares with 9999-01-01 hides the open rows, or the ended ones,
    whichever way the last day is stored and through every driver, asyncpg among them, which sends 9999-12-31 itself as
    `infinity`. Catches the guide's way around showing a row that the limit is to hide."""
    if mode == 'sync':
        stamps = _open_ended(session, last)
    else:
        stamps = await async_session.run_sync(partial(_open_ended, last=last))
    shown, year = SQLTable(stamps, [Column('id')], unique_key='id'), date(9999, 1, 1)
    for scope, expected in ((stamps.c.until < year, PAST), (stamps.c.until >= year, LASTING)):
        if mode == 'sync':
            response = shown.fetch_sync(request('id'), session, scope=scope)
        else:
            response = await shown.fetch(request('id'), async_session, scope=scope)
        assert (_ids(response), response.recordsTotal) == (expected, 2)


async def test_asyncpg_reads_a_limit_by_the_last_day_itself_as_infinity(async_session: AsyncSession):
    """PRD-F31, today's result of the driver, which docs/usage.md warns of: asyncpg sends Python's `date.max` as
    `infinity`, so a limit `until < 9999-12-31` shows the open rows that hold the plain day, with SQLAlchemy alone as
    through the table. A failure here says that the driver or the library sends the day itself: correct the warning."""
    if async_session.get_bind().dialect.driver != 'asyncpg':
        pytest.skip('only asyncpg sends the last day as infinity')
    stamps = await async_session.run_sync(partial(_open_ended, last='9999-12-31'))
    ended = stamps.c.until < date.max
    response = await SQLTable(stamps, [Column('id')]).fetch(request('id'), async_session, scope=ended)
    alone = (await async_session.scalars(select(stamps.c.id).where(ended).order_by(stamps.c.id))).all()
    assert _ids(response) == list(alone) == [*PAST, *LASTING]


#: Two limits that give one value to columns of two types, each by a name; PostgreSQL reads a value that asyncpg numbers
#: as the type of its first place, and so the other limit by the day alone, by the whole number or by another time
TWO_TYPES: dict[str, Callable[[Any, Any], tuple[Any, Any]]] = {
    'a day and a time': lambda one, other: (
        one <= bindparam('now', datetime(2024, 3, 3, 15), type_=Date()),
        other >= bindparam('now', datetime(2024, 3, 3, 15), type_=DateTime()),
    ),
    'a time and one with a zone': lambda one, other: (
        one <= bindparam('now', datetime(2024, 3, 3, 15), type_=DateTime()),
        other >= bindparam('now', datetime(2024, 3, 3, 15), type_=DateTime(timezone=True)),
    ),
}


@pytest.mark.parametrize('kind', TWO_TYPES)
async def test_one_name_for_columns_of_two_types_is_refused_where_asyncpg_sends_one_number(
    async_session: AsyncSession, kind: str
):
    """PRD-F31: catches rows that one of two limits hides, shown through asyncpg since the value of their one name is
    read as the other column's type."""
    stamps = await async_session.run_sync(partial(_open_ended, last='9999-12-31'))
    if async_session.get_bind().dialect.driver != 'asyncpg':
        pytest.skip('only asyncpg gives the values of one name one number')
    base, scope = TWO_TYPES[kind](stamps.c.until, cast(stamps.c.until, DateTime))
    table = SQLTable(stamps, [Column('id')], base_filter=base)
    with pytest.raises(SchemaError, match='compared with columns of two types'):
        await table.fetch(request('id'), async_session, scope=scope)


class OwnDay(date):
    """A day of the app's, which Python cannot hash."""

    @override
    def __eq__(self, other: object) -> bool:
        return super().__eq__(other)

    __hash__ = None  # pyright: ignore[reportAssignmentType]


#: Limits that hold the last or the first day, of any type and at any place, by the table that they limit
WARNED: dict[str, Callable[[Any], Any]] = {
    'the last day': lambda c: c.until < date.max,
    'the first day': lambda c: c.until > date.min,
    'the last moment': lambda c: c.until < datetime.max,
    'the last moment of UTC': lambda c: cast(c.until, DateTime(timezone=True)) < datetime.max.replace(tzinfo=UTC),
    'midnight of the last day': lambda c: c.until != datetime(9999, 12, 31),
    'a day of the apps own class': lambda c: c.until < OwnDay(9999, 12, 31),
    'in a list': lambda c: c.until.not_in([date(2024, 3, 1), date.max]),
    'in a subquery': lambda c: c.id.in_(select(c.id).where(func.coalesce(c.until, date.max) >= date(2024, 3, 2))),
}
SILENT: dict[str, Callable[[Any], Any]] = {
    'the first day of the last year': lambda c: c.until < date(9999, 1, 1),
    'a day before the last': lambda c: c.until < date(9999, 12, 30),
    'a usual day of the apps own class': lambda c: c.until < OwnDay(2024, 3, 3),
    'a list of numbers': lambda c: c.id.in_([1, 2]),
}


@pytest.mark.parametrize('argument', ['scope', 'base_filter'])
@pytest.mark.parametrize('form', WARNED | SILENT)
async def test_a_limit_that_holds_the_last_day_is_answered_with_one_warning_through_asyncpg(
    async_session: AsyncSession, caplog: pytest.LogCaptureFixture, argument: str, form: str
):
    """PRD-F31: the log names the table, the argument and what to write, once for each table and argument. Catches the
    app not told, told at each request, told of another day or through another driver, or its limit refused."""
    stamps = await async_session.run_sync(partial(_open_ended, last='9999-12-31'))
    limit = (WARNED | SILENT)[form](stamps.c)
    table = SQLTable(stamps, [Column('id')], base_filter=limit if argument == 'base_filter' else None)
    given = limit if argument == 'scope' else None
    alone = await async_session.run_sync(lambda session: session.scalars(select(stamps.c.id).where(limit)).all())
    for _ in range(2):
        assert _ids(await table.fetch(request('id'), async_session, scope=given)) == sorted(alone)
    told: list[Any] = [each for each in caplog.records if 'limit_by_the_last_day' in each.getMessage()]
    warned = form in WARNED and async_session.get_bind().dialect.driver == 'asyncpg'
    assert [(each.levelname, each.table, each.argument) for each in told] == [
        ('WARNING', stamps.name, argument)
    ] * warned
    assert all('Write until < date(9999, 1, 1)' in each.getMessage() for each in told)


#: A row for each way to store a day: missing, the first and the last one, plain and as asyncpg sends them, and two usual
STORED = [
    None,
    '0001-01-01 00:00',
    '-infinity',
    '2024-03-01',
    '2024-03-05',
    '9999-12-31 00:00',
    '9999-12-31 23:59:59.999999',
    'infinity',
]
#: What the guide says to write, with `on` for a day of the column's type, and the rows of `STORED` that it means
ADVISED: dict[str, tuple[Callable[[Any, Any], Any], list[int]]] = {
    'what has ended': (lambda c, on: c < on(9999, 1, 1), [2, 3, 4, 5]),
    'what has no end': (lambda c, on: c >= on(9999, 1, 1), [6, 7, 8]),
    'what has not ended by a day': (lambda c, on: or_(c.is_(None), c >= on(2024, 3, 2)), [1, 5, 6, 7, 8]),
    'what has a beginning': (lambda c, on: c >= on(2, 1, 1), [4, 5, 6, 7, 8]),
    'what has no beginning': (lambda c, on: c < on(2, 1, 1), [2, 3]),
}


@pytest.mark.parametrize(
    ('kind', 'on'),
    [(Date(), date), (DateTime(), datetime), (DateTime(timezone=True), partial(datetime, tzinfo=UTC))],
    ids=['days', 'moments', 'moments-with-a-zone'],
)
async def test_what_the_guide_says_to_write_is_right_for_every_stored_form(
    async_session: AsyncSession, kind: Any, on: Any
):
    """PRD-F31: rows of both forms side by side. Catches a line of the guide or the advisory that shows a row that the
    limit is to hide, or loses one."""
    if async_session.get_bind().dialect.name != 'postgresql':
        pytest.skip('only PostgreSQL has the date infinity')
    ends = Table('dtb_test_stamps', MetaData(), SQLColumn('id', Integer, primary_key=True), SQLColumn('day', kind))
    await async_session.run_sync(lambda session: ends.create(session.connection()))
    zone = '+00' if kind.python_type is datetime and kind.timezone else ''
    for key, each in enumerate(STORED, start=1):
        written = None if each is None else literal_column(f"'{each}{'' if 'infinity' in each else zone}'")
        await async_session.execute(ends.insert().values(id=key, day=written))
    table = SQLTable(ends, [Column('id')])
    for line, kept in ADVISED.values():
        assert _ids(await table.fetch(request('id'), async_session, scope=line(ends.c.day, on))) == kept


@pytest.mark.parametrize('listed', [False, True], ids=['a-value', 'a-list'])
def test_what_the_engines_json_serializer_makes_of_a_value_is_in_the_cache_key(session: Session, listed: bool):
    """PRD-C15 on psycopg 3, whose driver writes the JSON itself with the engine's `json_serializer`, after the value
    has left SQLAlchemy: one that reads who asks sends two users two limits by the same value. Catches one user's total
    shown to the next. A value that nobody changes keeps its entry."""
    if session.get_bind().dialect.driver != 'psycopg':
        pytest.skip('only psycopg writes the JSON after SQLAlchemy has sent the value')
    asking = {'most': 1}
    engine = create_engine(session.get_bind().engine.url, json_serializer=lambda value: json.dumps(value | asking))
    rows = Table('dtb_test_limits_json', MetaData(), SQLColumn('id', Integer, primary_key=True, autoincrement=False))
    store = TotalCache(600)
    table = SQLTable(rows, [Column('id')], total_cache=store)
    kind = postgresql.JSONB()
    given: Any = Grouping(literal([{'most': 0}], postgresql.ARRAY(kind)))[1] if listed else literal({'most': 0}, kind)
    limit = rows.c.id <= cast(given['most'].astext, Integer)
    with Session(engine) as asked:
        rows.create(asked.connection())
        asked.execute(rows.insert(), [{'id': 1}, {'id': 2}, {'id': 3}])
        totals = []
        for asking['most'] in (1, 2, 1):
            totals.append(table.fetch_sync(request('id'), asked, scope=limit, cache_namespace='app').recordsTotal)
        asked.execute(rows.delete())
        totals.append(table.fetch_sync(request('id'), asked, scope=limit, cache_namespace='app').recordsTotal)
    engine.dispose()
    assert totals == [1, 2, 1, 1]


def test_a_json_value_keeps_its_total_on_an_engine_without_a_serializer_of_its_own(session: Session):
    """PRD-C15 on psycopg 3, whose driver writes the JSON itself: with no `json_serializer` of the engine's there is
    nothing to ask for what it writes. Catches the missing one called, which raises."""
    if session.get_bind().dialect.driver != 'psycopg':
        pytest.skip('only psycopg is handed the JSON as an object of its own')
    rows = Table('dtb_test_limits_json', MetaData(), SQLColumn('id', Integer, primary_key=True, autoincrement=False))
    rows.create(session.connection())
    session.execute(rows.insert(), [{'id': 1}, {'id': 2}])
    table = SQLTable(rows, [Column('id')], total_cache=TotalCache(600))
    limit = rows.c.id <= cast(literal({'most': 1}, postgresql.JSONB())['most'].astext, Integer)
    assert [
        table.fetch_sync(request('id'), session, scope=limit, cache_namespace='app').recordsTotal for _ in range(2)
    ] == [1, 1]
