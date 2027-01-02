"""What a table's limits may read on SQL (PRD-F31): a scope, a base filter or a full-text pair over a table that is
neither the source nor joined to it pairs every row with every row of that table, so it is refused; everything that
limits the rows is answered as before.

It runs on SQLite in memory on every leg: what an expression reads is decided before a database is asked.
"""

from collections.abc import AsyncIterator
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass
from dataclasses import field
from datetime import UTC
from datetime import date
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from decimal import Decimal
import enum
from functools import reduce
from inspect import isfunction
from itertools import cycle
from itertools import product
import json
import operator
from pathlib import Path
import re
import sqlite3
import struct
from types import SimpleNamespace
from typing import Any
from typing import ClassVar
from typing import cast as typing_cast
from typing import override
from uuid import UUID
import warnings
from zoneinfo import ZoneInfo

import pytest
import sqlalchemy
from sqlalchemy import CHAR
from sqlalchemy import JSON
from sqlalchemy import BigInteger
from sqlalchemy import Boolean
from sqlalchemy import Column as SQLColumn
from sqlalchemy import ColumnElement
from sqlalchemy import Connection
from sqlalchemy import Date
from sqlalchemy import DateTime
from sqlalchemy import Engine
from sqlalchemy import Enum
from sqlalchemy import Enum as SQLEnum
from sqlalchemy import Float
from sqlalchemy import ForeignKey
from sqlalchemy import Integer
from sqlalchemy import LargeBinary
from sqlalchemy import MetaData
from sqlalchemy import Numeric
from sqlalchemy import Select
from sqlalchemy import String
from sqlalchemy import Table
from sqlalchemy import Text
from sqlalchemy import Uuid
from sqlalchemy import and_
from sqlalchemy import any_
from sqlalchemy import bindparam
from sqlalchemy import case
from sqlalchemy import cast
from sqlalchemy import column
from sqlalchemy import create_engine
from sqlalchemy import event
from sqlalchemy import exists
from sqlalchemy import extract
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
from sqlalchemy import values
from sqlalchemy.dialects import mysql
from sqlalchemy.dialects import oracle
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects import sqlite
from sqlalchemy.dialects.postgresql import asyncpg
from sqlalchemy.engine import Dialect
from sqlalchemy.engine import make_url
from sqlalchemy.exc import CompileError
from sqlalchemy.exc import OperationalError
from sqlalchemy.exc import SAWarning
from sqlalchemy.exc import UnsupportedCompilationError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.orm import Mapped
from sqlalchemy.orm import Session
from sqlalchemy.orm import aliased
from sqlalchemy.orm import column_property
from sqlalchemy.orm import mapped_column
from sqlalchemy.orm import registry
from sqlalchemy.orm import relationship
from sqlalchemy.orm import scoped_session
from sqlalchemy.orm import sessionmaker
from sqlalchemy.orm import with_loader_criteria
from sqlalchemy.pool import StaticPool
from sqlalchemy.sql.compiler import SQLCompiler
from sqlalchemy.sql.functions import FunctionElement
from sqlalchemy.sql.visitors import InternalTraversal
from sqlalchemy.types import ARRAY
from sqlalchemy.types import NullType
from sqlalchemy.types import TypeDecorator
from sqlalchemy.types import TypeEngine
from sqlalchemy.types import UserDefinedType
from sqlalchemy.util import immutabledict

from datatables_backend import Column
from datatables_backend import DTParams
from datatables_backend import DTResponse
from datatables_backend import OptionsCache
from datatables_backend import RowHooks
from datatables_backend import SchemaError
from datatables_backend import TotalCache
from datatables_backend import VectorSearch
from datatables_backend import cache
from datatables_backend._sqlalchemy import running
from datatables_backend._sqlalchemy.compiled import _BIND_WEIGHT  # pyright: ignore[reportPrivateUsage]  # its weight
from datatables_backend._sqlalchemy.compiled import COMPILED
from datatables_backend._sqlalchemy.joined_limits import grouped
from datatables_backend._sqlalchemy.known import unknown_part
from datatables_backend._sqlalchemy.session import asks_the_session
from datatables_backend._sqlalchemy.shared_names import refuse_shared_names
from datatables_backend.sqlalchemy import ChildText
from datatables_backend.sqlalchemy import ChildVectors
from datatables_backend.sqlalchemy import SQLTable

from .conftest import OLD_NAMES
from .conftest import AsyncStore
from .conftest import Store
from .conftest import VecEngines
from .conftest import criterion
from .conftest import nearest
from .conftest import ranking
from .conftest import request
from .conftest import words_search
from .test_limits_sql import Hidden
from .test_sql import Compiling
from .test_sql import ids

# -- the tables: people of two tenants, and what an app keeps beside them ---

#: The caller's tenant and user, and the others': numbers no message, name or position holds by chance
MINE, THEIRS = 47110, 47220
USER, ANOTHER = 81230, 81340


class Base(DeclarativeBase):
    pass


class Person(Base):
    __tablename__ = 'people'
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(20))
    tenant: Mapped[int] = mapped_column()
    active: Mapped[bool] = mapped_column()
    team_id: Mapped[int] = mapped_column()
    tags: Mapped[str] = mapped_column(String(20))
    profile: Mapped['Profile'] = relationship()


class Profile(Base):
    """One row for each person: the user who may see them, and a group."""

    __tablename__ = 'profiles'
    person_id: Mapped[int] = mapped_column(ForeignKey('people.id'), primary_key=True)
    user: Mapped[int] = mapped_column()
    group_id: Mapped[int] = mapped_column()
    word: Mapped[str] = mapped_column(String(20))


class Archive(Base):
    """One row, the caller's tenant's own, so a condition on it alone holds once for every person."""

    __tablename__ = 'archive'
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant: Mapped[int] = mapped_column()
    active: Mapped[bool] = mapped_column()


people = Base.metadata.tables['people']
profiles = Base.metadata.tables['profiles']
archive = Base.metadata.tables['archive']
teams = Table('teams', Base.metadata, SQLColumn('id', Integer, primary_key=True), SQLColumn('label', String(20)))
crews = Table('crews', Base.metadata, SQLColumn('id', Integer, primary_key=True), SQLColumn('label', String(20)))
notes = Table(
    'notes',
    Base.metadata,
    SQLColumn('id', Integer, primary_key=True),
    SQLColumn('person_id', Integer),
    SQLColumn('body', String(20)),
    SQLColumn('public', Boolean),
)

#: A table of the source's own name in another schema, which the fixture attaches for `fetch_sync`: one row of the
#: caller's tenant
old_people = Table(
    'people',
    MetaData(),
    SQLColumn('id', Integer, primary_key=True),
    SQLColumn('tenant', Integer),
    schema='old',
)

#: The table of every kind of request: a vector column beside the names
vectored = Table(
    'vectored',
    Base.metadata,
    SQLColumn('id', Integer, primary_key=True),
    SQLColumn('name', String(20)),
    SQLColumn('embedding', LargeBinary),
)

ROWS: dict[Table, list[dict[str, Any]]] = {
    people: [
        {'id': 1, 'name': 'Ann', 'tenant': MINE, 'active': True, 'team_id': 1, 'tags': '["a", "b"]'},
        {'id': 2, 'name': 'Bob', 'tenant': THEIRS, 'active': True, 'team_id': 2, 'tags': '["b"]'},
        {'id': 3, 'name': 'Cy', 'tenant': MINE, 'active': False, 'team_id': 2, 'tags': '["b"]'},
        {'id': 4, 'name': 'Dee', 'tenant': THEIRS, 'active': False, 'team_id': 1, 'tags': '[]'},
    ],
    profiles: [
        {'person_id': 1, 'user': USER, 'group_id': 1, 'word': 'kiwi'},
        {'person_id': 2, 'user': ANOTHER, 'group_id': 2, 'word': 'fig'},
        {'person_id': 3, 'user': ANOTHER, 'group_id': 1, 'word': 'a kiwi'},
        {'person_id': 4, 'user': ANOTHER, 'group_id': 2, 'word': 'fig'},
    ],
    vectored: [
        {'id': key, 'name': name, 'embedding': struct.pack('<3f', key, 1, 0)}
        for key, name in enumerate(('Ann', 'Bob', 'Cy', 'Dee'), start=1)
    ],
    archive: [{'id': 1, 'tenant': MINE, 'active': True}],
    teams: [{'id': 1, 'label': 'maroon'}, {'id': 2, 'label': 'blue'}],
    crews: [{'id': 1, 'label': 'sailing'}, {'id': 2, 'label': 'guests'}],
    notes: [
        {'id': 1, 'person_id': 3, 'body': 'kiwi', 'public': True},
        {'id': 2, 'person_id': 1, 'body': 'a kiwi', 'public': True},
        {'id': 3, 'person_id': 2, 'body': 'kiwi', 'public': False},
    ],
}
#: The people of the caller's tenant, and every person there is
OWN, EVERY = [1, 3], [1, 2, 3, 4]

# -- the sources a table is built on ---

person = people.alias('person')
picked = select(people).where(people.c.id > 1).subquery('picked')
recent = select(people).where(people.c.id > 1).cte('recent')
teamed = people.join(teams, teams.c.id == people.c.team_id)
crew_of_teamed = teamed.join(profiles, profiles.c.person_id == people.c.id)
other_team = teams.alias('other_team')
teamed_twice = people.join(other_team, other_team.c.id == people.c.team_id)
joined_picked = teams.join(picked, picked.c.team_id == teams.c.id)
#: The mapped class read from `picked`, as an ORM app writes its columns
PickedPerson = aliased(Person, picked)


def key_name(source: Any) -> str:
    """The source's own name for the person's id: a join names a column by its table too."""
    return next(
        name for name in ('id', 'people_id', 'picked_id') if name in source.c and f'people_{name}' not in source.c
    )


def table_of(source: Any, **options: Any) -> SQLTable:
    """A table over ``source`` that shows each person's id."""
    return SQLTable(source, [Column('id', field=key_name(source))], unique_key='id', **options)


@dataclass
class Databases:
    """Two databases in memory that hold ROWS, one for each entry point, and every statement sent since."""

    session: Session
    async_session: AsyncSession
    sent: list[str] = field(default_factory=list)

    async def answer(self, entry: str, table: SQLTable, params: DTParams, **options: Any) -> DTResponse:
        """``params`` answered through ``entry``, `fetch_sync` or `fetch`."""
        options = {'cache_namespace': 'app', **options}
        if entry == 'fetch_sync':
            return table.fetch_sync(params, self.session, **options)
        return await table.fetch(params, self.async_session, **options)

    def paired(self, source: Any, *conditions: Any) -> list[int]:
        """The ids SQLAlchemy itself selects from ``source`` under ``conditions``, without the library: what a table
        that passes them on shows."""
        key = source.c[key_name(source)]
        with warnings.catch_warnings():
            warnings.simplefilter('ignore', SAWarning)  # its cartesian product: the pairing these tests are about
            return list(self.session.scalars(select(key).select_from(source).where(*conditions).order_by(key)))


@pytest.fixture
async def db() -> AsyncIterator[Databases]:
    engine = create_engine('sqlite://', poolclass=StaticPool)
    async_engine = create_async_engine('sqlite+aiosqlite://', poolclass=StaticPool)
    event.listen(engine, 'connect', lambda connection, _: connection.execute("ATTACH ':memory:' AS old"))
    with engine.begin() as connection:
        old_people.create(connection)
        connection.execute(old_people.insert(), {'id': 1, 'tenant': MINE})
        Base.metadata.create_all(connection)
        for each, rows in ROWS.items():
            connection.execute(each.insert(), rows)
    async with async_engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
        for each, rows in ROWS.items():
            await connection.execute(each.insert(), rows)
    with Session(engine) as session:
        async with AsyncSession(async_engine) as async_session:
            databases = Databases(session, async_session)
            for each in (engine, async_engine.sync_engine):
                _recorded(each, databases.sent)
            yield databases
    engine.dispose()
    await async_engine.dispose()


def _recorded(engine: Engine, sent: list[str]) -> None:
    """Every statement ``engine`` sends from now on, in ``sent``."""

    def record(*arguments: Any) -> None:  # connection, cursor, statement, ...
        sent.append(arguments[2])

    event.listen(engine, 'before_cursor_execute', record)


def checked_message(refused: pytest.ExceptionInfo[SchemaError], argument: str, name: str) -> None:
    """The refusal names the argument, the other table, what would be shown and both ways out, and holds no value of
    the condition nor SQLAlchemy's placeholder for an unnamed alias."""
    message = str(refused.value)
    assert re.match(rf"{argument}('s query)? reads ", message), message
    for part in (argument, name, 'every row', 'source', 'exists()'):
        assert part in message, f'{part!r} is not in {message!r}'
    for unsaid in (MINE, THEIRS, USER, ANOTHER, 'maroon', 'sailing', 'kiwi', '%('):
        assert str(unsaid) not in message, f'{unsaid!r} is in {message!r}'


# -- what is refused, as a scope and as a base filter ---


@dataclass
class Unlimited:
    """A condition that reads a table the source is not joined to: the other table's name, and the ids shown when the
    condition is passed on, each as often as it is paired."""

    source: Any
    condition: Any
    name: str
    shown: list[int]


def twice(shown: list[int]) -> list[int]:
    return sorted(shown * 2)


#: The rows of a function: a person's tags, and a person's id and the archive's tenant
tag = func.json_each(people.c.tags).table_valued('value', joins_implicitly=True)
mixed = func.json_each(func.json_array(people.c.id, archive.c.tenant)).table_valued('value', joins_implicitly=True)

#: "My tenant's, or whatever the archive's row allows", which every person passes, inside what leaves it as it is or
#: compares its answer
_OWN_OR_ARCHIVED = or_(people.c.tenant == MINE, archive.c.tenant == MINE)
WRAPPED: dict[str, Any] = {
    'with-a-label': _OWN_OR_ARCHIVED.label('allowed'),
    'with-a-type': type_coerce(_OWN_OR_ARCHIVED, Boolean),
    'cast': cast(_OWN_OR_ARCHIVED, Boolean),
    'cast-to-a-number': cast(_OWN_OR_ARCHIVED, Integer) == 1,
    'that-is-true': _OWN_OR_ARCHIVED.is_(True),
    'equal-to-true': true() == _OWN_OR_ARCHIVED,
    'in-a-function': func.coalesce(_OWN_OR_ARCHIVED, False),
}
_LINKED = profiles.c.person_id == people.c.id
UNEQUAL: dict[str, Any] = {
    'not-in': not_(profiles.c.person_id.in_([people.c.id])),
    'not-between': not_(people.c.id.between(profiles.c.person_id, profiles.c.person_id)),
    'not-like': not_(cast(people.c.id, String).like(cast(profiles.c.person_id, String))),
    'is-not': people.c.id.is_not(profiles.c.person_id),
    'an-operator-of-the-apps-own': people.c.id.op('<>')(profiles.c.person_id),
    'another-operator-of-the-apps-own': people.c.id.op('IS DISTINCT FROM')(profiles.c.person_id),
    'is-distinct-from': people.c.id.is_distinct_from(profiles.c.person_id),
    'is-false': _LINKED.is_(False),
    'equal-to-false': false() == _LINKED,
}

REFUSED = {
    'another-table': Unlimited(people, archive.c.tenant == MINE, 'archive', EVERY),
    'another-table-beside-an-own-condition': Unlimited(
        people, and_(people.c.id > 1, archive.c.tenant == MINE), 'archive', [2, 3, 4]
    ),
    'another-tables-column-as-the-condition': Unlimited(people, archive.c.active, 'archive', EVERY),
    'another-tables-column-in-a-function': Unlimited(
        people, func.coalesce(archive.c.tenant, 0) == MINE, 'archive', EVERY
    ),
    'another-mapped-class': Unlimited(Person.__table__, Archive.tenant == MINE, 'archive', EVERY),
    'another-mapped-classs-attribute': Unlimited(Person.__table__, Archive.active, 'archive', EVERY),
    'an-alias-of-the-source': Unlimited(people, person.c.tenant == MINE, 'person', twice(EVERY)),
    'a-table-of-the-same-name-in-another-schema': Unlimited(people, old_people.c.tenant == MINE, 'old.people', EVERY),
    'the-table-the-source-is-an-alias-of': Unlimited(person, people.c.tenant == MINE, 'people', twice(EVERY)),
    'the-table-inside-a-subquery-source': Unlimited(picked, people.c.tenant == MINE, 'people', twice([2, 3, 4])),
    'the-mapped-class-inside-a-subquery-source': Unlimited(picked, Person.tenant == MINE, 'people', twice([2, 3, 4])),
    'the-table-inside-a-cte-source': Unlimited(recent, people.c.tenant == MINE, 'people', twice([2, 3, 4])),
    'another-subquerys-column': Unlimited(people, picked.c.tenant == MINE, 'picked', EVERY),
    'a-table-outside-a-join': Unlimited(teamed, archive.c.tenant == MINE, 'archive', EVERY),
    'the-table-a-join-reads-by-an-alias': Unlimited(teamed_twice, teams.c.label == 'maroon', 'teams', EVERY),
    'the-table-inside-a-joins-subquery': Unlimited(joined_picked, people.c.tenant == MINE, 'people', twice([2, 3, 4])),
    'joined-to-another-table-only': Unlimited(
        people, and_(profiles.c.group_id == crews.c.id, crews.c.label == 'sailing'), 'crews', twice(EVERY)
    ),
    'joined-to-the-table-the-source-is-an-alias-of': Unlimited(
        person, and_(profiles.c.person_id == people.c.id, profiles.c.user == USER), 'people', EVERY
    ),
    'joined-in-one-arm-of-an-or': Unlimited(
        people, or_(profiles.c.person_id == people.c.id, profiles.c.user == USER), 'profiles', [1, 2, 2, 3, 3, 4, 4]
    ),
    'read-in-one-arm-of-an-or': Unlimited(
        people, or_(people.c.tenant == MINE, archive.c.tenant == MINE), 'archive', EVERY
    ),
    'joined-inside-a-not': Unlimited(
        people,
        not_(and_(profiles.c.person_id == people.c.id, profiles.c.user == USER)),
        'profiles',
        [1] * 3 + [2] * 4 + [3] * 4 + [4] * 4,
    ),
    'a-negated-join': Unlimited(people, not_(profiles.c.person_id == people.c.id), 'profiles', sorted(EVERY * 3)),
    **{f'an-or-{name}': Unlimited(people, each, 'archive', EVERY) for name, each in WRAPPED.items()},
    'two-other-tables': Unlimited(
        people,
        and_(archive.c.tenant == MINE, crews.c.label == 'sailing'),
        'archive, crews',
        EVERY,
    ),
    'a-case-that-another-table-decides': Unlimited(
        people, case((people.c.tenant == MINE, True), else_=archive.c.tenant == MINE), 'archive', EVERY
    ),
    'a-value-chosen-from-two-tables': Unlimited(
        people, func.coalesce(func.nullif(people.c.tenant, THEIRS), archive.c.tenant) == MINE, 'archive', EVERY
    ),
    'a-function-of-two-tables-that-is-null-for-most': Unlimited(
        people, func.nullif(archive.c.tenant, people.c.id) == MINE, 'archive', EVERY
    ),
    'a-value-chosen-from-two-tables-compared-with-an-own-column': Unlimited(
        people, func.coalesce(func.nullif(archive.c.tenant, MINE), people.c.tenant) == people.c.tenant, 'archive', EVERY
    ),
    'an-own-column-compared-with-a-value-chosen-from-two-tables': Unlimited(
        people, people.c.tenant == func.coalesce(func.nullif(archive.c.tenant, MINE), people.c.tenant), 'archive', EVERY
    ),
    'a-list-of-a-value-and-an-own-column': Unlimited(
        people, archive.c.tenant.in_([MINE, people.c.tenant]), 'archive', EVERY
    ),
    'a-function-of-an-own-column-beside-another-table': Unlimited(
        people, and_(tag.c.value != 'z', archive.c.tenant == MINE), 'archive', [1, 1, 2, 3]
    ),
    'a-table-a-function-reads-beside-the-source': Unlimited(
        people, and_(archive.c.tenant == MINE, mixed.c.value == MINE), 'archive', EVERY
    ),
    'a-sum-of-two-tables': Unlimited(people, people.c.id + archive.c.tenant > 0, 'archive', EVERY),
    'a-condition-chosen-from-two-tables': Unlimited(
        people, func.coalesce(func.nullif(people.c.active, False), archive.c.active), 'archive', EVERY
    ),
    'a-list-of-the-columns-of-two-tables': Unlimited(
        people, literal(MINE).in_([people.c.tenant, archive.c.tenant]), 'archive', EVERY
    ),
    **{f'negated-by-{name}': Unlimited(people, each, 'profiles', sorted(EVERY * 3)) for name, each in UNEQUAL.items()},
    'an-or-in-parentheses-beside-an-own-condition': Unlimited(
        people, and_(people.c.id > 0, or_(people.c.tenant == MINE, archive.c.tenant == MINE)), 'archive', EVERY
    ),
    'a-function-of-a-subquery-over-another-table': Unlimited(
        people,
        func.json_each(select(func.json_array(archive.c.tenant)).scalar_subquery()).table_valued('value').c.value
        == MINE,
        'an unnamed',
        EVERY,
    ),
    'beside-text-in-an-and': Unlimited(
        people, and_(text('people.id > 1'), archive.c.tenant == MINE), 'archive', [2, 3, 4]
    ),
    'beside-a-subquery-in-an-and': Unlimited(
        people,
        and_(exists().where(profiles.c.person_id == people.c.id), archive.c.tenant == MINE),
        'archive',
        EVERY,
    ),
}


@pytest.mark.parametrize('case', [pytest.param(each, id=name) for name, each in REFUSED.items()])
def test_a_scope_over_a_table_the_source_is_not_joined_to_is_refused_before_any_statement(
    db: Databases, case: Unlimited
):
    """PRD-F31: passed on, each condition shows people it was written to leave out (2 or 4), asserted first; `fetch_sync` raises
    `SchemaError` naming `scope`, the other table and the way out, and sends nothing. Catches the check left out, one
    that takes a table for the source's own by its name, its class or what the source is made of, one that takes any
    condition over both tables for a join (`or_`, `not_`, `!=`), and one that stops at the first condition."""
    assert db.paired(case.source, case.condition) == case.shown
    db.sent.clear()
    with pytest.raises(SchemaError) as refused:
        table_of(case.source).fetch_sync(request('id'), db.session, scope=case.condition)
    checked_message(refused, 'scope', case.name)
    assert db.sent == []


@pytest.mark.parametrize('case', [pytest.param(each, id=name) for name, each in REFUSED.items()])
def test_a_base_filter_over_a_table_the_source_is_not_joined_to_is_refused_when_the_table_is_built(
    db: Databases, case: Unlimited
):
    """PRD-F31: the same conditions as a base filter, found at start-up rather than by the first request, and named
    `base_filter`. Catches the check left to `fetch`, or made for the scope alone."""
    assert db.paired(case.source, case.condition) == case.shown
    with pytest.raises(SchemaError) as refused:
        table_of(case.source, base_filter=case.condition)
    checked_message(refused, 'base_filter', case.name)


#: Sources made in each way SQLAlchemy has, with the name of what has columns of `people` in each, or None
_NAMES_ONLY = select(people.c.id, people.c.name)
MADE: dict[str, tuple[Any, str | None]] = {
    'an-alias': (person, 'person'),
    'a-subquery': (picked, 'picked'),
    'a-cte': (recent, 'recent'),
    'a-subquery-of-some-columns': (_NAMES_ONLY.where(people.c.id > 1).subquery('some'), 'some'),
    'a-subquery-in-a-join': (joined_picked, 'picked'),
    'two-aliases-in-a-join': (
        person.join(other_person := people.alias('boss'), other_person.c.team_id == person.c.id),
        'boss or person',
    ),
    'an-unnamed-subquery': (select(people).subquery(), 'an unnamed subquery or alias'),
    'a-subquery-of-a-join': (select(people.c.id).join(teams, teams.c.id == people.c.team_id).subquery('both'), 'both'),
    'a-subquery-of-a-union': (_NAMES_ONLY.union(select(teams.c.id, teams.c.label)).subquery('all'), 'all'),
    'a-subquery-of-a-function': (select(func.max(people.c.id).label('id')).subquery('last'), None),
    'a-subquery-of-text': (text('SELECT id FROM people').columns(people.c.id).subquery('written'), 'written'),
    'values': (values(SQLColumn('id', Integer), name='given').data([(1,)]), None),
    'a-table-function': (func.json_each('[1]').table_valued('id', name='each_one'), None),
    'another-table': (crews, None),
    'a-table-whose-subquery-reads-it': (
        select(teams.c.id).where(teams.c.id.in_(select(people.c.team_id))).subquery('used'),
        None,
    ),
}


@pytest.mark.parametrize(('source', 'through'), MADE.values(), ids=list(MADE))
def test_a_refusal_names_the_columns_to_use_where_the_source_is_made_from_the_table(source: Any, through: str | None):
    """PRD-F31: compared in an `exists()`, `people.c.id` limits nothing where the source is made from `people`, so the message
    says whose columns are the source's. Catches an app that repairs a refused scope with the same wrong column, which
    nothing refuses; the advice given where the source has no such columns; and a source over which the message cannot
    be written, whatever it is made of."""
    key = source.c.keys()[0]
    table = SQLTable(source, [Column('id', field=key)], unique_key='id')
    with pytest.raises(SchemaError) as refused:
        table.fetch_sync(request('id'), Session(), scope=people.c.tenant == MINE)
    message = str(refused.value)
    checked_message(refused, 'scope', 'people')
    told = f"people (which the source is made from: for the source's own rows use the columns of {through})"
    assert (told in message) == (through is not None), message
    assert ('made from' in message) == (through is not None), message
    with pytest.raises(SchemaError) as refused:
        table.fetch_sync(request('id'), Session(), scope=archive.c.tenant == MINE)
    checked_message(refused, 'scope', 'archive')
    assert 'made from' not in str(refused.value)


def test_a_table_joined_in_one_arm_of_an_or_is_refused_where_only_the_own_rows_repeat(db: Databases):
    """PRD-F31: "my tenant's people, or those shared with me" written with a join in one arm shows Ann and Cy once for
    each of the 4 profiles that satisfies the other arm, so the counts and the pages are wrong though nobody
    else is among them. The same words with `exists()` answer each person once."""
    shared = and_(profiles.c.person_id == people.c.id, profiles.c.user == USER)
    assert db.paired(people, or_(people.c.tenant == MINE, shared)) == [1, 1, 1, 1, 3, 3, 3, 3]
    table = table_of(people)
    with pytest.raises(SchemaError) as refused:
        table.fetch_sync(request('id'), db.session, scope=or_(people.c.tenant == MINE, shared))
    checked_message(refused, 'scope', 'profiles')
    assert (
        ids(table.fetch_sync(request('id'), db.session, scope=or_(people.c.tenant == MINE, exists().where(shared))))
        == OWN
    )


def test_an_unnamed_alias_is_refused_without_sqlalchemys_placeholder_for_its_name(db: Databases):
    """PRD-F31: `people.alias()` has no name until a statement is written; the message must be readable all the same."""
    unnamed = people.alias()
    assert db.paired(people, unnamed.c.tenant == MINE) == twice(EVERY)
    with pytest.raises(SchemaError) as refused:
        table_of(people).fetch_sync(request('id'), db.session, scope=unnamed.c.tenant == MINE)
    checked_message(refused, 'scope', '')
    assert 'another table object' not in str(refused.value)
    with pytest.raises(SchemaError) as refused:
        table_of(select(people).subquery(), base_filter=archive.alias().c.tenant == MINE)
    assert 'another table object' not in str(refused.value)


@pytest.mark.parametrize(
    'name', ['coalesce', 'ifnull', 'isnull', 'nvl', 'nvl2', 'iif', 'if', 'decode', 'greatest', 'least', 'COALESCE']
)
def test_a_function_that_answers_one_of_its_arguments_joins_nothing(name: str):
    """PRD-F31: each database names such functions its own way, and `f(own, other) == value` holds by either column
    alone. The table is only built, as no database has them all. Catches one left out of the list."""
    chosen = getattr(func, name)(people.c.tenant, archive.c.tenant) == MINE
    with pytest.raises(SchemaError) as refused:
        table_of(people, base_filter=chosen)
    checked_message(refused, 'base_filter', 'archive')


# -- a refused scope on every request, through both entry points ---


class Held(Store):
    """A total cache that already holds a total for whatever it is asked, as after an earlier request."""

    @override
    def get(self, key: str) -> int | None:
        super().get(key)
        return len(EVERY)


class AsyncHeld(AsyncStore):
    """`Held` for `fetch`."""

    def __init__(self) -> None:
        super().__init__()
        self.inner = Held()


def by_name(words: Any) -> tuple[Any, Any]:
    """A full-text pair over the source: the name holds the words, nearer its start scoring higher."""
    position = func.instr(people.c.name, words, type_=Integer)
    return position > 0, -position


#: A search no column takes: the table answers it as the user's mistake
MISTAKEN: dict[str, Any] = {'search': {'value': 'a\x07'}}
#: Each request: its body, and what `fetch` is given beside the scope
REQUESTS: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {
    'every-row': ({}, {}),
    'a-search': ({'search': {'value': 'ann'}}, {}),
    'a-page-past-the-end': ({'start': 100}, {}),
    'a-search-nothing-matches': ({'search': {'value': 'zzz'}}, {}),
    'a-request-the-table-refuses': (MISTAKEN, {}),
    'a-query-text': ({}, {'query_text': 'n'}),
    'a-ranked-list': ({}, ranking([2, 4])),
    'an-empty-ranked-list': ({}, ranking([])),
}


def table_of_every_kind(**options: Any) -> SQLTable:
    """A table over `vectored` with a base filter of its own, which ranks by a query text and by a query vector."""
    return SQLTable(
        vectored,
        [Column('id'), Column('name')],
        base_filter=vectored.c.id > 0,
        full_text_search=words_search(lambda words: (vectored.c.name.contains(words), vectored.c.id)),
        vector_search=VectorSearch('embedding', 3),
        **options,
    )


@pytest.mark.parametrize('entry', ['fetch_sync', 'fetch'])
@pytest.mark.parametrize(('body', 'beside'), REQUESTS.values(), ids=REQUESTS)
async def test_a_scope_over_another_table_is_refused_on_every_request_before_a_statement_or_a_cache_read(
    db: Databases, entry: str, body: dict[str, Any], beside: dict[str, Any]
):
    """PRD-F31: whatever the request asks, on a table with a base filter of its own and a total cache that holds a
    total, the mistake in the app's scope raises: also where the page is empty and where the answer would be a user's
    mistake (`a-request-the-table-refuses`). Catches a check made only where rows are read, one made after the cache,
    and one of the two entry points left out."""
    assert db.paired(vectored, archive.c.tenant == MINE) == EVERY
    store = Held() if entry == 'fetch_sync' else AsyncHeld()
    table = table_of_every_kind(total_cache=store)
    db.sent.clear()
    with pytest.raises(SchemaError) as refused:
        await db.answer(entry, table, request('id', 'name', **body), scope=archive.c.tenant == MINE, **beside)
    checked_message(refused, 'scope', 'archive')
    assert (db.sent, store.keys) == ([], [])


async def test_a_scope_over_another_table_is_refused_beside_a_query_vector_before_any_statement(sqlite_vec: VecEngines):
    """PRD-F31, PRD-F49 on SQLite with sqlite-vec, through both entry points: the draw of the nearest rows is limited
    by the scope too, so it is refused before the draw. An own scope beside the same vector is answered first."""
    with sqlite_vec.engine.begin() as connection:
        Base.metadata.create_all(connection, tables=[vectored, archive])
        connection.execute(vectored.insert(), ROWS[vectored])
        connection.execute(archive.insert(), ROWS[archive])
    table, vector = table_of_every_kind(), nearest([1, 1, 0])
    with Session(sqlite_vec.engine) as session:
        async with AsyncSession(sqlite_vec.async_engine) as async_session:
            db = Databases(session, async_session)
            for entry in ('fetch_sync', 'fetch'):
                own = await db.answer(entry, table, request('id', 'name'), scope=vectored.c.id < 3, **vector)
                assert ids(own) == [1, 2]
                sqlite_vec.sent.clear()
                with pytest.raises(SchemaError) as refused:
                    await db.answer(entry, table, request('id', 'name'), scope=archive.c.tenant == MINE, **vector)
                checked_message(refused, 'scope', 'archive')
                assert sqlite_vec.statements() == []


# -- what passes, as a scope and as a base filter, with the answer it had before ---


@dataclass
class Limiting:
    """A condition that limits the source's rows, and the ids it leaves."""

    source: Any
    condition: Any
    kept: list[int]


seen_by_user = and_(profiles.c.person_id == people.c.id, profiles.c.user == USER)
of_mine = select(people.c.id).where(people.c.tenant == MINE)

seen = func.json_each(func.json_array(profiles.c.user)).table_valued('value', joins_implicitly=True)

_AS_TEXT = cast(people.c.id, String), cast(profiles.c.person_id, String)
#: Each kind of comparison that joins a person to their profile
LINKS: dict[str, Any] = {
    'equality': _LINKED,
    'is': people.c.id.is_(profiles.c.person_id),
    'is-not-distinct-from': people.c.id.is_not_distinct_from(profiles.c.person_id),
    'between': people.c.id.between(profiles.c.person_id, profiles.c.person_id),
    'like': _AS_TEXT[0].like(_AS_TEXT[1]),
    'ilike': _AS_TEXT[0].ilike(_AS_TEXT[1]),
    'contains': _AS_TEXT[0].contains(_AS_TEXT[1]),
    'icontains': _AS_TEXT[0].icontains(_AS_TEXT[1]),
    'startswith': _AS_TEXT[0].startswith(_AS_TEXT[1]),
    'istartswith': _AS_TEXT[0].istartswith(_AS_TEXT[1]),
    'a-regular-expression': _AS_TEXT[0].regexp_match(_AS_TEXT[1]),
    'a-label': _LINKED.label('own'),
    'a-tuple': tuple_(people.c.id, people.c.id) == tuple_(profiles.c.person_id, profiles.c.person_id),
    'a-case-over-one-table': profiles.c.person_id == case((people.c.id > 0, people.c.id), else_=0),
    'a-default-for-one-table': func.coalesce(profiles.c.person_id, 0) == people.c.id,
}

PASSING = {
    # the source's own columns
    'a-tables-column': Limiting(people, people.c.tenant == MINE, OWN),
    'own-conditions-joined-by-or-and-not': Limiting(
        people, or_(people.c.id == 4, not_(people.c.tenant == THEIRS)), [1, 3, 4]
    ),
    'own-columns-in-functions': Limiting(
        people, case((func.lower(people.c.name) == 'cy', 1), else_=0) + people.c.id.between(1, 1) == 1, OWN
    ),
    'no-column': Limiting(people, true(), EVERY),
    'a-mapped-classs-attributes': Limiting(Person.__table__, Person.tenant == MINE, OWN),
    'a-mapped-boolean-attribute': Limiting(Person.__table__, Person.active, [1, 2]),
    'a-tables-column-over-the-mapped-class': Limiting(people, and_(Person.tenant == MINE, people.c.id > 1), [3]),
    'an-aliass-column': Limiting(person, person.c.tenant == MINE, OWN),
    'a-subquerys-column': Limiting(picked, picked.c.tenant == MINE, [3]),
    'a-mapped-class-read-from-the-subquery': Limiting(picked, PickedPerson.tenant == MINE, [3]),
    'a-ctes-column': Limiting(recent, recent.c.tenant == MINE, [3]),
    'the-first-table-of-a-join': Limiting(teamed, people.c.tenant == MINE, OWN),
    'the-second-table-of-a-join': Limiting(teamed, teams.c.label == 'maroon', [1, 4]),
    'a-joins-own-name-for-a-column': Limiting(teamed, teamed.c.teams_label == 'maroon', [1, 4]),
    'a-table-of-a-join-of-a-join': Limiting(
        crew_of_teamed, and_(teams.c.label == 'maroon', profiles.c.user == USER), [1]
    ),
    'an-outer-joins-second-table': Limiting(
        people.outerjoin(notes, notes.c.person_id == people.c.id), notes.c.id.is_(None), [4]
    ),
    'an-alias-inside-a-join': Limiting(teamed_twice, other_team.c.label == 'maroon', [1, 4]),
    'a-subquery-inside-a-join': Limiting(joined_picked, picked.c.tenant == MINE, [3]),
    # subqueries, whatever they read
    'a-correlated-exists': Limiting(people, exists().where(seen_by_user), [1]),
    'a-negated-exists': Limiting(people, ~exists().where(seen_by_user), [2, 3, 4]),
    'an-exists-in-an-or': Limiting(people, or_(people.c.id == 4, exists().where(seen_by_user)), [1, 4]),
    'an-uncorrelated-exists': Limiting(people, exists().where(archive.c.tenant == MINE), EVERY),
    'a-relationships-has': Limiting(Person.__table__, Person.profile.has(Profile.user == USER), [1]),
    'an-in-over-another-table': Limiting(
        people, people.c.id.in_(select(profiles.c.person_id).where(profiles.c.user == USER)), [1]
    ),
    'an-in-over-the-sources-own-table': Limiting(people, people.c.id.in_(of_mine), OWN),
    'an-in-over-the-table-of-an-alias': Limiting(person, person.c.id.in_(of_mine), OWN),
    'an-in-over-the-table-inside-a-subquery': Limiting(picked, picked.c.id.in_(of_mine), [3]),
    'an-in-over-a-cte': Limiting(people, people.c.id.in_(select(recent.c.id)), [2, 3, 4]),
    'a-scalar-subquery': Limiting(
        people, people.c.tenant == select(archive.c.tenant).where(archive.c.id == 1).scalar_subquery(), OWN
    ),
    'a-scalar-subquery-that-is-a-condition': Limiting(
        people, select(archive.c.active).where(archive.c.id == 1).scalar_subquery(), EVERY
    ),
    'a-correlated-scalar-subquery': Limiting(
        people,
        select(profiles.c.user).where(profiles.c.person_id == people.c.id).scalar_subquery() == USER,
        [1],
    ),
    # another table, joined by a condition that must hold
    'a-joined-table': Limiting(people, seen_by_user, [1]),
    'a-joined-mapped-class': Limiting(
        Person.__table__, and_(Profile.person_id == Person.id, Profile.user == USER), [1]
    ),
    'joined-with-the-condition-on-it-first': Limiting(
        people, and_(profiles.c.user == USER, people.c.id == profiles.c.person_id), [1]
    ),
    'joined-through-a-third-table': Limiting(
        people,
        and_(crews.c.label == 'sailing', crews.c.id == profiles.c.group_id, profiles.c.person_id == people.c.id),
        OWN,
    ),
    'a-joined-table-with-an-or-on-it': Limiting(
        people, and_(profiles.c.person_id == people.c.id, or_(profiles.c.user == USER, people.c.id == 4)), [1, 4]
    ),
    'joined-in-every-arm-of-an-or': Limiting(
        people,
        and_(
            or_(profiles.c.person_id == people.c.id, and_(people.c.id == profiles.c.person_id, people.c.id > 1)),
            profiles.c.user == USER,
        ),
        [1],
    ),
    'a-joined-alias-of-the-source': Limiting(people, and_(person.c.id == people.c.id, person.c.tenant == MINE), OWN),
    'joined-to-a-table-inside-a-join': Limiting(teamed, seen_by_user, [1]),
    'joined-by-a-function-of-each-side': Limiting(
        people, and_(func.abs(profiles.c.person_id) == func.abs(people.c.id), profiles.c.user == USER), [1]
    ),
    'joined-by-a-range': Limiting(people, people.c.id.between(archive.c.id, archive.c.id + 1), [1, 2]),
    'joined-by-a-labelled-condition': Limiting(people, and_(_LINKED.label('own'), profiles.c.user == USER), [1]),
    'joined-by-a-case-over-one-table': Limiting(
        people,
        and_(profiles.c.person_id == case((people.c.id > 0, people.c.id), else_=0), profiles.c.user == USER),
        [1],
    ),
    'joined-by-a-default-for-one-table': Limiting(
        people, and_(func.coalesce(profiles.c.person_id, 0) == people.c.id, profiles.c.user == USER), [1]
    ),
    'a-table-of-a-join-inside-a-join': Limiting(
        people.join(teams.join(crews, crews.c.id == teams.c.id), teams.c.id == people.c.team_id),
        teams.c.label == 'maroon',
        [1, 4],
    ),
    'an-admin-sees-all': Limiting(
        people, or_(people.c.tenant == MINE, exists().where(profiles.c.user == USER, profiles.c.group_id == 1)), EVERY
    ),
    **{f'joined-by-{name}': Limiting(people, and_(link, profiles.c.user == USER), [1]) for name, link in LINKS.items()},
    'a-renamed-table-valued-function-of-an-own-column': Limiting(people, tag.alias('z').c.value == 'a', [1]),
    'a-table-valued-function-of-a-joined-column': Limiting(
        people, and_(profiles.c.person_id == people.c.id, seen.c.value == USER), [1]
    ),
    'an-or-of-two-joins-of-one-table': Limiting(
        people,
        and_(or_(_LINKED, and_(people.c.id == profiles.c.person_id, people.c.id > 1)), profiles.c.user == USER),
        [1],
    ),
    'a-table-valued-function-of-an-own-column': Limiting(people, tag.c.value == 'a', [1]),
    # what cannot be read
    'text': Limiting(people, text('people.tenant = :tenant').bindparams(tenant=MINE), OWN),
    'text-that-names-another-table': Limiting(
        people, text('id IN (SELECT person_id FROM profiles WHERE group_id = 1)'), OWN
    ),
    'text-beside-an-own-condition': Limiting(people, and_(text('people.id > 1'), people.c.tenant == MINE), [3]),
    'text-beside-a-joined-table': Limiting(people, and_(text('people.id < 4'), seen_by_user), [1]),
    'a-literal-column': Limiting(people, literal_column('people.tenant') == MINE, OWN),
}


#: Every way out that the message, docs/usage.md and the notes of 2.8.0 and 2.8.1 name for a refused limit
_IS_USERS = profiles.c.user == USER
REMEDIES = {
    'an-exists': Limiting(people, exists().where(_LINKED, _IS_USERS), [1]),
    'an-exists-tied-to-an-alias': Limiting(person, exists().where(profiles.c.person_id == person.c.id, _IS_USERS), [1]),
    'an-exists-tied-to-a-subquery': Limiting(
        picked, exists().where(profiles.c.person_id == picked.c.id, profiles.c.user == ANOTHER, picked.c.id < 4), [2, 3]
    ),
    'an-exists-tied-to-a-cte': Limiting(
        recent, exists().where(profiles.c.person_id == recent.c.id, profiles.c.group_id == 1), [3]
    ),
    'a-key-in-a-select-over-a-subquery': Limiting(
        picked, picked.c.id.in_(select(profiles.c.person_id).where(profiles.c.group_id == 1)), [3]
    ),
    'an-exists-in-an-or': Limiting(people, or_(people.c.id == 4, exists().where(_LINKED, _IS_USERS)), [1, 4]),
    'a-key-of-two-columns': Limiting(
        people,
        tuple_(people.c.id, people.c.team_id).in_(select(profiles.c.person_id, profiles.c.group_id).where(_IS_USERS)),
        [1],
    ),
    'a-key-in-a-select-that-nests-another': Limiting(
        picked,
        picked.c.id.in_(
            select(profiles.c.person_id).where(
                profiles.c.group_id.in_(select(crews.c.id).where(crews.c.label == 'guests')),
            )
        ),
        [2, 4],
    ),
    'one-value-of-a-table-of-one-row': Limiting(
        people, people.c.tenant == select(archive.c.tenant).scalar_subquery(), OWN
    ),
    **{
        f'an-exists-with-{name}': Limiting(people, exists().where(tie, _IS_USERS), [1])
        for name, tie in {
            'a-function-of-both': func.abs(profiles.c.person_id - people.c.id) == 0,
            'an-operator-of-the-apps-own': profiles.c.person_id.op('=')(people.c.id),
            'a-difference': profiles.c.person_id - people.c.id == 0,
            'a-list-of-the-others-columns': people.c.id.in_([profiles.c.person_id]),
            'a-case': case((_LINKED, 1), else_=0) == 1,
            'a-cast': cast(_LINKED, Integer) == 1,
            'a-comparison-with-true': _LINKED.is_(True),
            'text': text('profiles.person_id = people.id'),
            'a-literal-column': literal_column('profiles.person_id = people.id', Boolean),
            'a-not': not_(profiles.c.person_id != people.c.id),
            'one-value-for-both': and_(people.c.id == 1, profiles.c.person_id == 1),
        }.items()
    },
}


@pytest.mark.parametrize('case', [pytest.param(each, id=name) for name, each in REMEDIES.items()])
@pytest.mark.parametrize('entry', ['fetch_sync', 'fetch'])
async def test_every_way_out_that_is_advised_limits_the_rows(db: Databases, entry: str, case: Limiting):
    """PRD-F31: what the message and the documents tell an app to write in place of a refused limit shows the rows it
    was written for and counts no other. Catches advice that is accepted and shows every row, as 2.8.0's was over a
    subquery."""
    response = await db.answer(entry, table_of(case.source), request('id'), scope=case.condition)
    count = len(case.kept)
    assert (ids(response), response.recordsTotal, response.recordsFiltered) == (case.kept, count, count)


#: A subquery that names the source, or the table it is made from, and is tied to none of the source's rows
UNTIED = {
    'the-table-inside-an-alias': (person, exists().where(_LINKED, _IS_USERS)),
    'the-table-inside-a-subquery': (picked, exists().where(_LINKED, _IS_USERS)),
    'the-table-inside-a-cte': (recent, exists().where(_LINKED, _IS_USERS)),
    'a-relationship-of-the-class-inside-a-subquery': (picked, Person.profile.has(_IS_USERS)),
    'the-source-in-its-join': (people, exists().select_from(profiles.join(people, _LINKED)).where(_IS_USERS)),
    'the-source-in-a-subquery-inside-it': (
        people,
        exists().where(crews.c.id == 1, exists().where(_LINKED, profiles.c.group_id == crews.c.id, _IS_USERS)),
    ),
    'the-source-in-a-subquery-inside-an-in': (
        people,
        people.c.tenant.in_(
            select(person.c.tenant).where(exists().where(_LINKED, profiles.c.group_id == person.c.team_id, _IS_USERS))
        ),
    ),
    'a-key-of-the-source-itself-in-an-in': (people, people.c.id.in_(select(people.c.id).where(_IS_USERS))),
}


@pytest.mark.parametrize(('source', 'scope'), UNTIED.values(), ids=list(UNTIED))
def test_a_subquery_that_is_not_tied_to_the_source_is_not_seen(db: Databases, source: Any, scope: Any):
    """PRD-F31, today's result: what a subquery reads is not checked, so each of these holds for every row, as docs/usage.md
    warns. "An admin sees every row" can have each of these shapes and is right."""
    assert ids(table_of(source).fetch_sync(request('id'), db.session, scope=scope)) == db.paired(source)


def test_a_subquery_that_hides_rows_reads_an_alias_of_a_table_the_source_joins(db: Databases):
    """PRD-F31: "nobody of a team whose number is my crew's" over a source that joins the profiles, as docs/usage.md
    advises: an alias of the profiles hides the people of team 1. The table itself is tied to the row's own profile,
    today's result, and hides one of the two. Catches the alias dropped from the advice, and a check that refuses it."""

    def hidden(profile: Any) -> Any:
        crew = select(crews.c.id).where(crews.c.id == profile.c.group_id, profile.c.user == USER)
        return people.c.team_id.not_in(crew)

    table = table_of(crew_of_teamed)
    shown = [
        ids(table.fetch_sync(request('id'), db.session, scope=hidden(each))) for each in (profiles.alias(), profiles)
    ]
    assert shown == [[2, 3], [2, 3, 4]]


def test_none_in_a_scope_shows_the_rows_that_have_no_tenant(db: Databases):
    """PRD-F31, today's result: SQLAlchemy writes `== None` as IS NULL, so a user without a tenant sees what nobody
    owns, as docs/usage.md warns. Catches the warning going wrong."""
    owned = select(people.c.id, case((people.c.id == 2, None), else_=people.c.tenant).label('tenant')).subquery()  # Bob
    assert ids(table_of(owned).fetch_sync(request('id'), db.session, scope=owned.c.tenant == None)) == [2]  # noqa: E711


@pytest.mark.parametrize(
    'limit',
    [people.c.tenant, Person.tenant, literal(1), people.c.name, not_(and_(*[]))],
    ids=['a-number', 'an-attribute', 'one', 'a-text', 'not-of-nothing'],
)
@pytest.mark.filterwarnings('ignore:Invoking and_')
def test_a_limit_that_is_no_condition_is_refused(db: Databases, limit: Any):
    """PRD-F31: `scope=people.c.tenant` is a comparison somebody left out, and shows every row whose tenant is not 0.
    Catches it accepted, as scope and as base filter."""
    with pytest.raises(SchemaError, match='scope'):
        table_of(people).fetch_sync(request('id'), db.session, scope=limit)
    with pytest.raises(SchemaError, match='base_filter'):
        table_of(people, base_filter=limit)
    assert db.sent == []


@pytest.mark.parametrize('limit', [people.c.name.op('GLOB')('A*'), column('active'), literal_column('active')])
def test_a_condition_of_a_type_sqlalchemy_does_not_know_is_a_limit(db: Databases, limit: Any):
    """PRD-F31: an operator of the app's own has the type of its left side, and a column without a table none. Catches
    either refused as no condition."""
    kept = db.paired(people, limit)
    assert 0 < len(kept) < len(EVERY)
    assert ids(table_of(people).fetch_sync(request('id'), db.session, scope=limit)) == kept


class Worker(Base):
    __tablename__ = 'workers'
    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(20))
    __mapper_args__ = {'polymorphic_on': 'kind', 'polymorphic_identity': 'worker'}  # noqa: RUF012  # as SQLAlchemy's docs


class Manager(Worker):
    __mapper_args__ = {'polymorphic_identity': 'manager'}  # noqa: RUF012


def test_the_message_for_a_mapped_class_names_the_way_to_its_own_rows(db: Databases):
    """PRD-A7: a class of single-table inheritance shares its table, so `Manager.__table__` shows every worker; the message
    says so, and `select(Manager).subquery()` shows the managers. Catches advice that shows more than the class."""
    db.session.add_all([Worker(id=1), Manager(id=2)])
    db.session.flush()
    with pytest.raises(TypeError, match=r'pass a mapped class as select\(Manager\)\.subquery\(\) ') as refused:
        SQLTable(typing_cast('Any', Manager), [Column('id')])
    assert 'Manager.__table__ also holds the rows of other classes' in str(refused.value)
    shown = [
        ids(table_of(each).fetch_sync(request('id'), db.session))
        for each in (select(Manager).subquery(), Manager.__table__)
    ]
    assert shown == [[2], [1, 2]]


@pytest.mark.parametrize('how', ['a class that shares its table', 'a subquery joined by its column'])
def test_an_or_of_a_select_that_a_limit_reads_is_refused(db: Databases, how: str):
    """PRD-F31: SQLAlchemy adds a subclass's own condition beside the one of its `select()`, and shows of a joined
    subquery its column alone. Catches the `OR` in either not found, and rows shown that the limit leaves out."""
    either = text('id = 1 OR id = 2')
    if how == 'a class that shares its table':
        limit = people.c.id.in_(select(Manager.id).where(either))
    else:
        joined = select(people.c.id.label('found')).where(either, people.c.tenant > 0).subquery()
        limit = people.c.id == joined.c.found
    with pytest.raises(SchemaError, match='holds SQL text with an OR beside another condition'):
        table_of(people).fetch_sync(request('id'), db.session, scope=limit)


#: Documents of two tenants, numbered by each from 1, and their chunks, each of one reader
papers = Table(
    'papers',
    Base.metadata,
    SQLColumn('id', Integer, primary_key=True),
    SQLColumn('tenant', Integer),
    SQLColumn('number', Integer),
)
chunks = Table(
    'chunks',
    Base.metadata,
    SQLColumn('id', Integer, primary_key=True),
    SQLColumn('paper_id', Integer),
    SQLColumn('number', Integer),
    SQLColumn('reader', Integer),
    SQLColumn('embedding', LargeBinary),
)
ROWS[papers] = [
    {'id': 1, 'tenant': MINE, 'number': 1},
    {'id': 2, 'tenant': MINE, 'number': 2},
    {'id': 3, 'tenant': THEIRS, 'number': 1},
]
#: Paper 1 has a far chunk of the user's and a near one of another reader's; paper 3's is the nearest of all
ROWS[chunks] = [
    {'id': key, 'paper_id': paper, 'number': number, 'reader': reader, 'embedding': struct.pack('<3f', near, 1, 0)}
    for key, paper, number, reader, near in (
        (11, 1, 1, USER, 1),
        (12, 1, 1, ANOTHER, 8),
        (21, 2, 2, USER, 2),
        (31, 3, 1, ANOTHER, 9),
    )
]


async def test_what_a_scope_does_and_does_not_do_to_the_chunks_of_a_table(sqlite_vec: VecEngines):
    """PRD-F31, PRD-D26, each as docs/usage.md says. A scope chooses papers and not chunks, so a paper shows its nearest
    chunk whoever may read it; a chunk table narrowed for one reader shows theirs. A scope that reads the chunks in a
    subquery means the same though the draw joins them. A key that two tenants
    share shows the one the other's chunk. Catches each of the four going another way than the guide says."""
    with sqlite_vec.engine.begin() as connection:
        Base.metadata.create_all(connection, tables=[papers, chunks])
        connection.execute(papers.insert(), ROWS[papers])
        connection.execute(chunks.insert(), ROWS[chunks])

    def chunked(children: Any, key: str, foreign: str) -> SQLTable:
        return SQLTable(
            papers,
            [Column('id'), Column('number')],
            unique_key=key,
            vector_search=VectorSearch('embedding', 3),
            child_vectors=ChildVectors(children, foreign, columns=[Column('chunk', field='id')], unique_key='id'),
        )

    def of_another(*tables: Any) -> Any:
        """The papers with a chunk of another reader's, read in one table or beside a second."""
        beside = [each.c.id == chunks.c.paper_id for each in tables]
        return select(chunks.c.paper_id).where(chunks.c.reader == ANOTHER, *beside)

    readers = exists().where(chunks.c.paper_id == papers.c.id, chunks.c.reader == ANOTHER)
    mine, whole = papers.c.tenant == MINE, chunked(chunks, 'id', 'paper_id')
    second = chunks.alias('second')
    joined = SQLTable(
        papers,
        [Column('id'), Column('number')],
        unique_key='id',
        vector_search=VectorSearch('chunks_embedding', 3),
        child_vectors=ChildVectors(
            chunks.join(second, second.c.id == chunks.c.id),
            'chunks_paper_id',
            columns=[Column('chunk', field='chunks_id')],
            unique_key='chunks_id',
        ),
    )
    readable = select(chunks).where(chunks.c.reader == USER).subquery()
    cases = [
        (whole, mine, [(1, 12), (2, 21)]),
        (chunked(readable, 'id', 'paper_id'), mine, [(2, 21), (1, 11)]),
        (whole, papers.c.id.not_in(of_another()), [(2, 21)]),
        (whole, papers.c.id.not_in(of_another(papers.alias())), [(2, 21)]),
        (whole, ~readers, [(2, 21)]),
        (whole, and_(readers, mine), [(1, 12)]),
        (joined, papers.c.id.not_in(of_another(papers.alias())), [(2, 21)]),
        (joined, ~readers, [(2, 21)]),
        (chunked(chunks, 'number', 'number'), mine, [(1, 31), (2, 21)]),
    ]
    with Session(sqlite_vec.engine) as session:
        async with AsyncSession(sqlite_vec.async_engine) as async_session:
            db = Databases(session, async_session)
            for entry in ('fetch_sync', 'fetch'):
                for table, scope, shown in cases:
                    answer = await db.answer(entry, table, request('id', 'number'), scope=scope, **nearest([1, 0, 0]))
                    assert [(row['id'], row['chunk']) for row in answer.data] == shown
                    assert (answer.recordsTotal, answer.recordsFiltered) == (len(shown), len(shown))


async def test_the_distance_of_a_row_is_read_under_the_limits(sqlite_vec: VecEngines):
    """PRD-F31, #602: the row fields are read in a statement of their own, by the page's keys. Catches a key two tenants
    share that shows the distance of the other's row."""
    numbered = Table(
        'numbered',
        MetaData(),
        SQLColumn('number', Integer),
        SQLColumn('tenant', Integer),
        SQLColumn('embedding', LargeBinary),
    )
    rows = [(1, MINE, 0), (1, THEIRS, 1)]
    with sqlite_vec.engine.begin() as connection:
        numbered.create(connection)
        connection.execute(
            numbered.insert(),
            [
                {'number': key, 'tenant': tenant, 'embedding': struct.pack('<3f', near, 1, 0)}
                for key, tenant, near in rows
            ],
        )
    vectors = VectorSearch('embedding', 3, distance='l2', distance_column='distance')
    table = SQLTable(numbered, [Column('number')], unique_key='number', vector_search=vectors)
    with Session(sqlite_vec.engine) as session:
        for tenant, distance in ((MINE, 0), (THEIRS, 1)):
            answer = table.fetch_sync(
                request('number'), session, scope=numbered.c.tenant == tenant, **nearest([0, 1, 0])
            )
            assert [(row['number'], row['distance']) for row in answer.data] == [(1, distance)]


@pytest.mark.filterwarnings('ignore:SELECT statement has a cartesian product')  # of the last scope
def test_a_lateral_is_read_by_its_tables_in_an_exists():
    """PRD-F31: the notes' two ways out for a `lateral()` show its one person, on DuckDB, as SQLite has no LATERAL. The
    lateral itself read in an `exists()` shows every person, which the message and docs/usage.md warn of. Catches that
    advised."""
    _ = pytest.importorskip('duckdb_engine', reason='duckdb-engine is not installed: uv sync --group duckdb')
    inside = select(profiles.c.person_id, profiles.c.user).where(_LINKED).lateral('its_profile')
    engine = create_engine('duckdb:///:memory:', poolclass=StaticPool)
    table = table_of(people)
    with Session(engine) as session:
        for each in (people, profiles):
            columns = ', '.join(f'"{column.name}" {column.type.compile(engine.dialect)}' for column in each.columns)
            _ = session.execute(text(f'CREATE TABLE {each.name} ({columns})'))
            _ = session.execute(each.insert(), ROWS[each])
        shown = [
            ids(table.fetch_sync(request('id'), session, scope=scope))
            for scope in (
                exists().where(_LINKED, _IS_USERS),
                and_(inside.c.person_id == people.c.id, inside.c.user == USER),
                exists().where(inside.c.user == USER),
            )
        ]
    engine.dispose()
    assert shown == [[1], [1], EVERY]


@pytest.mark.parametrize('case', [pytest.param(each, id=name) for name, each in PASSING.items()])
def test_a_condition_that_limits_the_rows_is_answered_as_a_scope_and_as_a_base_filter(db: Databases, case: Limiting):
    """PRD-F31: the source's own columns, a subquery, a table joined by a condition that must hold and SQL text limit
    the total, the filtered count and the page alike, given to `fetch_sync` or to the table. Catches a refusal of an
    app that works: a column known only by its table object (an attribute, an alias, a join's side), a subquery read as
    if its tables were the statement's, a join seen only as `=` between two columns or only in the order it is
    written, and SQL text refused because it cannot be read."""
    answers = [
        table_of(case.source).fetch_sync(request('id'), db.session, scope=case.condition),
        table_of(case.source, base_filter=case.condition).fetch_sync(request('id'), db.session),
    ]
    count = len(case.kept)
    assert [(ids(each), each.recordsTotal, each.recordsFiltered) for each in answers] == [(case.kept, count, count)] * 2


@pytest.mark.parametrize('entry', ['fetch_sync', 'fetch'])
async def test_a_table_that_refused_a_scope_answers_the_next_one_that_limits_the_rows(db: Databases, entry: str):
    """PRD-F31 through both entry points: after the refusal the same table on the same session answers a scope that
    reads another table by a subquery, then by a join, counts it and keeps its total, and a user's mistake is still
    answered as one. Catches a refusal that leaves its mark on the table or is wider in one entry point."""
    store = Store() if entry == 'fetch_sync' else AsyncStore()
    table = table_of(people, total_cache=store)
    with pytest.raises(SchemaError):
        await db.answer(entry, table, request('id'), scope=profiles.c.user == USER)
    for scope in (exists().where(seen_by_user), seen_by_user):
        db.sent.clear()
        store.keys.clear()
        response = await db.answer(entry, table, request('id'), scope=scope)
        assert (ids(response), response.recordsTotal, response.recordsFiltered) == ([1], 1, 1)
        assert db.sent
        assert store.keys
    mistaken = await db.answer(entry, table, request('id', **MISTAKEN), scope=seen_by_user)
    assert mistaken.errorCode == 'invalid_character'


def test_a_scope_reads_a_table_the_base_filter_joins(db: Databases):
    """PRD-F31: the two apply together, so the base filter's join holds for the scope's condition on the same table.
    Catches a scope checked as if it stood alone."""
    table = table_of(people, base_filter=profiles.c.person_id == people.c.id)
    response = table.fetch_sync(request('id'), db.session, scope=profiles.c.user == USER)
    assert (ids(response), response.recordsTotal, response.recordsFiltered) == ([1], 1, 1)


@pytest.mark.parametrize(
    'inside',
    [
        pytest.param(select(profiles.c.user).where(profiles.c.person_id == people.c.id), id='correlated'),
        pytest.param(select(profiles.c.user), id='over-another-table'),
        pytest.param(select(profiles.c.user).join(people, people.c.id == profiles.c.person_id), id='over-the-source'),
    ],
)
def test_a_lateral_subquery_is_another_table(inside: Any):
    """PRD-F31: whether a `lateral()` is computed for each row or for all at once cannot be read, so it needs a comparison
    with the source like any table, and the message says that an `exists()` must read its tables and not itself. SQLite
    has no LATERAL, so the table is only built. Catches one taken for joined by what it names inside."""
    lateral = inside.add_columns(profiles.c.person_id).lateral('its_profile')
    with pytest.raises(SchemaError) as refused:
        table_of(people, base_filter=lateral.c.user == USER)
    checked_message(refused, 'base_filter', 'its_profile')
    assert (
        "its_profile (a lateral(): compare one of its columns with the source's, or read the tables inside it"
        in str(refused.value)
    )
    joined = and_(lateral.c.person_id == people.c.id, lateral.c.user == USER)
    assert table_of(people, base_filter=joined) is not None


def test_a_table_function_over_a_subquery_is_another_table():
    """PRD-F31: `column_valued()` reads its rows as one column, which has no table of its own to name; what its function
    reads in a subquery is not joined. The table is only built, as SQLite names no such column. Catches it passed on."""
    read = func.json_each(select(archive.c.tenant).scalar_subquery()).column_valued('each_tenant')
    with pytest.raises(SchemaError) as refused:
        table_of(people, base_filter=read == MINE)
    checked_message(refused, 'base_filter', 'each_tenant')


@pytest.mark.parametrize(
    'compares',
    [
        operator.lt,
        operator.le,
        operator.gt,
        operator.ge,
        people.c.id.is_.__func__,
        people.c.id.is_not_distinct_from.__func__,
        _AS_TEXT[0].like.__func__,
        _AS_TEXT[0].ilike.__func__,
        _AS_TEXT[0].contains.__func__,
        _AS_TEXT[0].icontains.__func__,
        _AS_TEXT[0].startswith.__func__,
        _AS_TEXT[0].istartswith.__func__,
        _AS_TEXT[0].endswith.__func__,
        _AS_TEXT[0].iendswith.__func__,
        _AS_TEXT[0].regexp_match.__func__,
        _AS_TEXT[0].match.__func__,
        lambda one, other: one.between(other, other),
    ],
    ids=[
        '<',
        '<=',
        '>',
        '>=',
        'is',
        'is-not-distinct-from',
        'like',
        'ilike',
        'contains',
        'icontains',
        'startswith',
        'istartswith',
        'endswith',
        'iendswith',
        'regexp',
        'match',
        'between',
    ],
)
def test_an_order_and_a_pattern_join_too(compares: Callable[..., Any]):
    """PRD-F31: a period that starts before the row's day, a name by its ending. What they keep is the app's affair, so the
    table is only built. Catches a comparison left out of the list, which refuses an app that works."""
    numbers = ('lt', 'le', 'gt', 'ge', 'is_', 'is_not_distinct_from', '<lambda>')
    of_two = (people.c.id, profiles.c.person_id) if compares.__name__ in numbers else _AS_TEXT
    assert table_of(people, base_filter=and_(compares(*of_two), profiles.c.user == USER)) is not None


@pytest.mark.parametrize(
    'limit',
    [
        profiles.c.person_id + notes.c.person_id == people.c.id,
        people.c.id == profiles.c.person_id + notes.c.person_id,
    ],
    ids=['two-tables-on-the-left', 'two-tables-on-the-right'],
)
def test_a_comparison_with_two_tables_on_one_side_joins_neither(limit: Any):
    """PRD-F31: a sum of two tables' columns is equal to a row's key for pairs of their rows that have nothing to do
    with it. Catches it taken for a join of both."""
    with pytest.raises(SchemaError, match='base_filter reads'):
        table_of(people, base_filter=and_(limit, profiles.c.user == USER))


#: Conditions that do limit the rows, by a join the check does not read
UNREAD: dict[str, Any] = {
    'a-function-of-both': and_(func.abs(profiles.c.person_id - people.c.id) == 0, profiles.c.user == USER),
    'a-list-of-one-column': and_(people.c.id.in_([profiles.c.person_id]), profiles.c.user == USER),
    'a-cast-condition': and_(cast(_LINKED, Boolean), profiles.c.user == USER),
    'a-condition-that-is-true': and_(_LINKED.is_(True), profiles.c.user == USER),
    'an-operator-of-the-apps-own': and_(people.c.id.bool_op('=')(profiles.c.person_id), profiles.c.user == USER),
    'a-double-negation': not_(or_(profiles.c.person_id != people.c.id, profiles.c.user != USER)),
    'text': and_(text('profiles.person_id = people.id'), profiles.c.user == USER),
    'the-same-value': and_(people.c.id == 1, profiles.c.person_id == 1),
}


@pytest.mark.parametrize('limit', [pytest.param(each, id=name) for name, each in UNREAD.items()])
def test_a_join_that_is_no_comparison_of_two_tables_is_refused_and_exists_is_the_way_out(db: Databases, limit: Any):
    """PRD-F31: each keeps Ann alone, but by a join written another way than one comparison, which the check refuses
    rather than guess at; the same words inside `exists()` pass and keep the same row. Catches a shape let through on a
    guess, and a way out that does not work."""
    assert db.paired(people, limit) == [1]
    table = table_of(people)
    with pytest.raises(SchemaError) as refused:
        table.fetch_sync(request('id'), db.session, scope=limit)
    checked_message(refused, 'scope', 'profiles')
    inside = select(profiles.c.user).where(limit).correlate(people).exists()
    assert ids(table.fetch_sync(request('id'), db.session, scope=inside)) == [1]


@pytest.mark.parametrize(
    ('scope', 'kept'),
    [
        pytest.param(False, [], id='False'),
        pytest.param(true(), EVERY, id='sqlalchemys-true'),
        pytest.param(false(), [], id='sqlalchemys-false'),
    ],
)
def test_a_scope_that_reads_no_table_is_answered(db: Databases, scope: Any, kept: list[int]):
    """PRD-F31: an app may write that a user sees no row, or, in SQLAlchemy's words, every row. Catches the check
    failing on what holds no column."""
    assert ids(table_of(people).fetch_sync(request('id'), db.session, scope=scope)) == kept


def test_true_as_a_scope_is_not_written_as_a_value(db: Databases):
    """PRD-F31: SQLAlchemy writes `true()` alone as `1 = 1`, and beside a condition not at all. Catches `(1 = 1)`,
    which is `(1)` on Oracle, a syntax error where it has no value for true."""
    assert ids(table_of(people).fetch_sync(request('id'), db.session, scope=true())) == EVERY
    assert not any('(1 = 1)' in sent for sent in db.sent)


#: The conditions an app collected, none of them
NOTHING: list[Any] = []


def _noted() -> Any:
    """The people with a note of one of no kinds."""
    return select(notes.c.person_id).where(or_(*NOTHING)).distinct()


@pytest.mark.filterwarnings('ignore:Invoking and_')
@pytest.mark.parametrize('limit', [lambda: True, lambda: and_(*NOTHING)], ids=['True', 'an-and-of-nothing'])
def test_what_shows_every_row_by_accident_is_refused(db: Databases, limit: Callable[[], Any]):
    """PRD-F31: `docs.c.tenant is not None`, `text('tenant') != 1` and `user.is_admin or condition` are Python's `True`,
    and `and_(*conditions)` of an empty list is dropped by SQLAlchemy. Catches either taken for no limit; None is."""
    with pytest.raises(SchemaError, match=r'^scope is .*every row would be shown\. Pass None'):
        table_of(people).fetch_sync(request('id'), db.session, scope=limit())
    with pytest.raises((SchemaError, TypeError), match=r'^base_filter '):  # a bool is no base filter at all
        table_of(people, base_filter=limit())
    assert ids(table_of(people, base_filter=None).fetch_sync(request('id'), db.session, scope=None)) == EVERY


#: "Ann, or anybody who is active" (1 and 2), in each way SQL text gets into a limit. Written as it is beside
#: another one, `people.id = 1 OR people.active AND ...` lets Ann past it
_OPEN = 'people.id = 1 OR people.active'


class Open(FunctionElement[bool]):
    """The same words as a construct of the app's own."""

    type = Boolean()
    inherit_cache = True


@compiles(Open)
def _open(*_: Any, **__: Any) -> str:
    return _OPEN


WITH_AN_OR: dict[str, Any] = {
    'text': text(_OPEN),
    'a-literal-column': literal_column(_OPEN, Boolean),
    'a-typed-text': type_coerce(literal_column(_OPEN), Boolean),
    'a-label': literal_column(_OPEN, Boolean).label('open'),
    'an-operator-of-the-apps-own': (people.c.id == 1).op('OR', precedence=10, return_type=Boolean())(people.c.active),
    'a-construct-of-the-apps-own': Open(),
    'columns': or_(people.c.id == 1, people.c.active),
}


@pytest.mark.parametrize('limit', [pytest.param(each, id=name) for name, each in WITH_AN_OR.items()])
@pytest.mark.parametrize(
    ('other', 'kept'), [(people.c.id > 1, [2]), (people.c.tenant == THEIRS, [2])], ids=['id', 'tenant']
)
@pytest.mark.parametrize('entry', ['fetch_sync', 'fetch'])
async def test_a_limit_in_sql_text_with_an_or_lets_no_row_past_the_other_limit(
    db: Databases, entry: str, other: Any, kept: list[int], limit: Any
):
    """PRD-F31: the base filter and the scope apply together, whichever of the two is written as SQL text. Catches the text
    beside the other limit without parentheses, where AND binds first and another tenant's rows are shown; in the
    rows, in both counts, in an option list and in its counts under a filter."""
    columns = [Column('id'), Column('name', options=True)]
    asked = request('id', 'name', search={'value': 'n'}, searchPanes_options={'viewTotal': True})
    for base, scope in ((limit, other), (other, limit)):
        table = SQLTable(people, columns, unique_key='id', base_filter=base)
        response = await db.answer(entry, table, request('id', 'name'), scope=scope)
        assert (ids(response), response.recordsTotal, response.recordsFiltered) == (kept, 1, 1)
        searched = await db.answer(entry, table, asked, scope=scope)
        assert (ids(searched), searched.recordsTotal, searched.recordsFiltered) == ([], 1, 0)
        assert searched.searchPanes is not None
        assert [(each.value, each.total, each.count) for each in searched.searchPanes.options['name']] == [
            ('Bob', 1, 0)
        ]


async def test_a_full_text_condition_in_sql_text_lets_no_row_past_the_limits(db: Databases):
    """PRD-F31, PRD-F50: the condition of a pair stands beside the base filter, the scope and the user's filters. Catches an
    OR in it that ranks another tenant's rows, or counts them."""

    def query(words: Any) -> tuple[Any, Any]:
        return literal_column('people.id = 1 OR people.active', Boolean), func.length(people.c.name) + func.length(
            words
        )

    table = table_of(people, base_filter=people.c.tenant == THEIRS, full_text_search=words_search(query))
    for entry in ('fetch_sync', 'fetch'):
        response = await db.answer(entry, table, request('id'), query_text='n')
        assert (ids(response), response.recordsTotal, response.recordsFiltered) == ([2], 2, 1)


@pytest.mark.parametrize('as_scope', [True, False], ids=['scope', 'base-filter'])
def test_a_search_and_ranked_keys_narrow_every_row_under_a_limit_in_sql_text(db: Databases, as_scope: bool):
    """PRD-F31, PRD-C8: one limit with an OR, and what the request asks for beside it. Catches Ann, on the left of the OR, in
    the answer to a search for Bob and in a ranked list of him alone."""
    limit = text(_OPEN)
    table = SQLTable(people, [Column('id'), Column('name')], unique_key='id', base_filter=None if as_scope else limit)
    scope = limit if as_scope else None
    searched = table.fetch_sync(request('id', 'name', search={'value': 'bob'}), db.session, scope=scope)
    ranked = table.fetch_sync(request('id', 'name'), db.session, scope=scope, ranked=[2])
    for answer in (searched, ranked):
        assert (ids(answer), answer.recordsTotal, answer.recordsFiltered) == ([2], 2, 1)


@pytest.mark.parametrize(
    'limit',
    [people.c.active, literal_column('people.team_id', Boolean), case((people.c.team_id == 1, True), else_=False)],
    ids=['a-column', 'a-number-in-sql-text', 'a-case'],
)
def test_a_value_as_a_limit_is_still_compared_with_true(db: Databases, limit: Any):
    """PRD-F31: where a database has no boolean SQLAlchemy writes `= 1` after a value used as a condition; a team of
    number 2 is no true one. Catches the parentheses put around the bare value, which shows more rows on SQLite and
    MySQL and is a syntax error on SQL Server."""
    kept = db.paired(people, limit)
    assert len(kept) == 2
    assert ids(table_of(people).fetch_sync(request('id'), db.session, scope=limit)) == kept
    assert all(re.search(r'WHERE \(.* = 1\)', sent) for sent in db.sent[-2:]), db.sent


@pytest.mark.parametrize(
    'limit',
    [
        people.c.tenant,
        bindparam('tenant', 7),
        literal(1),  # a number, which SQLAlchemy does not take for True
        people.c.tenant + 0,
        -people.c.tenant,
        func.coalesce(people.c.tenant, 0),
        cast(people.c.tenant, String),
        case((people.c.id == 1, 2), else_=1),
        type_coerce(people.c.tenant, Integer),
        people.c.tenant.label('mine'),
        type_coerce(people.c.tags, JSON)[0],
        type_coerce(people.c.tags, JSON)[0].as_integer(),
        extract('year', func.now()),
        and_(people.c.tenant, people.c.id > 0),
        or_(people.c.id == 1, and_(people.c.active, people.c.tenant)),
        not_(people.c.tenant),
        or_(people.c.id == 1, people.c.tenant).label('x'),
        people.c.id.in_(select(notes.c.person_id).where(notes.c.person_id, notes.c.id > 0)),
    ],
    ids=lambda limit: str(limit).replace('\n', ' ')[:40],
)
def test_a_value_in_place_of_a_condition_is_refused(db: Databases, limit: Any):
    """PRD-F31: `scope=docs.c.tenant`, a comparison somebody left out, shows on SQLite, DuckDB and MySQL every row whose
    tenant is not 0. Catches it passed on, by itself and as a part of the app's own condition."""
    with pytest.raises(SchemaError, match=r'^scope is or holds a value of type \w+ in place of a condition'):
        table_of(people).fetch_sync(request('id'), db.session, scope=limit)


class Flag(TypeDecorator[bool]):
    impl = Boolean
    cache_ok = True


class Twice(TypeDecorator[bool]):
    impl = Flag
    cache_ok = True


def test_a_bound_true_is_no_limit_and_refused(db: Databases):
    """PRD-F31: `literal(user.is_admin)` and `or_(literal(True), ...)` show every row as `True` itself does. A bound
    `False` shows none, and beside a condition of an `and_()` each means what it says."""
    either = or_(people.c.id == 1, literal(True))
    flag = literal(1, Boolean)  # SQLAlchemy takes 1 for True where the type is a Boolean
    for limit in (
        literal(True), either, and_(literal(True), literal(True)), literal(True).label('open'), flag, literal(1, Twice),
    ):  # fmt: skip
        with pytest.raises(SchemaError, match='bound True'):
            table_of(people).fetch_sync(request('id'), db.session, scope=limit)
    with pytest.raises(SchemaError, match='base_filter is True, so every row would be shown'):
        table_of(people, base_filter=True)
    with pytest.raises(SchemaError, match=r'SQL text without a condition.*None for a user who may see'):
        table_of(people).fetch_sync(request('id'), db.session, scope=text(' AND '.join([])))
    assert ids(table_of(people).fetch_sync(request('id'), db.session, scope=literal(False))) == []
    assert ids(table_of(people).fetch_sync(request('id'), db.session, scope=literal(0, Boolean))) == []
    assert ids(table_of(people).fetch_sync(request('id'), db.session, scope=not_(literal(True)))) == []
    for held in (and_(literal(True), people.c.id == 2), or_(literal(False), people.c.id == 2)):
        assert ids(table_of(people).fetch_sync(request('id'), db.session, scope=held)) == [2]


class Upto(ColumnElement[bool]):
    """A condition of the app's that makes its value as it is written, so that nothing shows it before."""

    type = Boolean()
    inherit_cache = False

    def __init__(self, last: int) -> None:
        self.last = last


@compiles(Upto)
def _upto(element: Upto, compiler: Any, **kw: Any) -> str:
    return f'people.id <= {compiler.process(bindparam("id", element.last), **kw)}'


class OnSQLite(ColumnElement[bool]):
    """A construct of the app's that it writes for its own database alone."""

    type = Boolean()
    inherit_cache = False


@compiles(OnSQLite, 'sqlite')
def _on_sqlite(_element: OnSQLite, _compiler: Any, **_kw: Any) -> str:
    return 'people.id = 2'


def test_a_construct_for_one_database_is_written_for_it(db: Databases):
    """PRD-F31: catches the check of a statement without a cache key asking for another database's SQL."""
    assert ids(table_of(people).fetch_sync(request('id'), db.session, scope=OnSQLite(), cache_namespace='app')) == [2]
    store = Store()  # and in a source, whose total a cache keeps
    table = table_of(select(people).where(OnSQLite()).subquery(), total_cache=store)
    for _ in range(2):
        searched = request('id', column_search={'id': {'value': '2'}})
        assert table.fetch_sync(searched, db.session, cache_namespace='app').recordsTotal == 1
    assert store.puts == 1


class SafeOnSQLite(ColumnElement[bool]):
    """A construct whose writing for other databases holds an `OR`, and the one for SQLite none."""

    type = Boolean()
    inherit_cache = False


@compiles(SafeOnSQLite)
def _unsafe_elsewhere(_element: SafeOnSQLite, _compiler: Any, **_kw: Any) -> str:
    return 'people.id = 2 OR people.id = 3'


@compiles(SafeOnSQLite, 'sqlite')
def _safe_on_sqlite(_element: SafeOnSQLite, _compiler: Any, **_kw: Any) -> str:
    return 'people.id = 2'


def test_a_construct_is_judged_by_what_it_writes_for_the_connected_database(db: Databases):
    """PRD-F31: a table is built before its database is known. Catches a base filter refused then for what the construct
    would write for another database."""
    table = table_of(people, base_filter=and_(SafeOnSQLite(), people.c.id > 0))
    assert ids(table.fetch_sync(request('id'), db.session)) == [2]


@pytest.mark.parametrize(
    'sql', ['people.id > 0 -- ' + 'mine ' * 60, r"people.name <> 'a\b' -- mine"], ids=['a-long-text', 'a-backslash']
)
def test_a_base_filter_that_ends_in_a_comment_is_refused_when_the_table_is_built(sql: str):
    """PRD-F31: every database reads `--` before a space as a comment, so the table need not wait for one. Catches the
    mistake left to the first request, and a comment at the end of a long text not seen at all."""
    with pytest.raises(SchemaError, match='base_filter holds SQL text that ends in a comment'):
        table_of(people, base_filter=text(sql))


def _tstring(*pieces: Any) -> Any:
    """SQLAlchemy 2.1's `tstring()` of ``pieces``, without the `t'...'` that Python 3.14 brought."""
    if not hasattr(sqlalchemy, 'tstring'):
        pytest.skip('this SQLAlchemy has no tstring()')
    templates = pytest.importorskip('string.templatelib')
    given = (templates.Interpolation(each, 'value') if isinstance(each, int) else each for each in pieces)
    return sqlalchemy.tstring(templates.Template(*given))


def test_a_tstring_is_read_as_a_whole(db: Databases):
    """PRD-F31: its pieces around a value open and close one parenthesis together. Catches a right limit refused for a
    piece read alone."""
    limit = and_(_tstring('(people.id = ', 2, ')'), people.c.id > 0)
    assert ids(table_of(people).fetch_sync(request('id'), db.session, scope=limit)) == [2]


def test_a_tstring_with_an_or_is_refused_when_the_table_is_built():
    """PRD-F31: its text is the app's as that of a `text()` is. Catches it left to the first request."""
    limit = and_(_tstring('people.id = ', 1, ' OR people.active'), people.c.id > 0)
    with pytest.raises(SchemaError, match='base_filter holds SQL text with an OR beside'):
        table_of(people, base_filter=limit)


@pytest.mark.parametrize('turned', [False, True], ids=['the-prefixed-first', 'the-plain-first'])
def test_one_value_under_a_name_that_two_types_send_in_two_ways_is_refused(db: Databases, turned: bool):
    """PRD-F31: SQLAlchemy sends one of the two. Catches it passed where what the first type sends sorts after what the
    second does, or before it."""

    class Prefixed(TypeDecorator[str]):
        impl = String
        cache_ok = True

        def process_bind_param(self, value: str | None, dialect: Any) -> str | None:
            return f'user:{value}'

    one = people.c.name == bindparam('me', 'Ann', type_=Prefixed())
    other = people.c.tags == bindparam('me', 'Ann', type_=String())
    scope = or_(other, one) if turned else or_(one, other)
    with pytest.raises(SchemaError, match='compared with columns of two types'):
        table_of(people).fetch_sync(request('id'), db.session, scope=scope)


def test_one_value_that_two_equal_types_send_in_two_ways_is_refused(db: Databases):
    """PRD-F31: a type of the app's may say that it equals another of its class, whatever each sends. Catches the value
    of one limit sent as the other's type writes it."""

    class Prefixed(TypeDecorator[str]):
        impl = String
        cache_ok = True

        def __init__(self, prefix: str) -> None:
            super().__init__()
            self.prefix = prefix

        def __eq__(self, other: object) -> bool:
            return isinstance(other, Prefixed)

        __hash__ = object.__hash__

        def process_bind_param(self, value: str | None, dialect: Any) -> str | None:
            return f'{self.prefix}{value}'

    one = people.c.name == bindparam('me', 'Ann', type_=Prefixed(''))
    other = people.c.tags == bindparam('me', 'Ann', type_=Prefixed('user:'))
    with pytest.raises(SchemaError, match='compared with columns of two types'):
        table_of(people).fetch_sync(request('id'), db.session, scope=or_(one, other))


switches = Table(
    'dtb_test_tags',
    MetaData(),
    SQLColumn('id', Integer, primary_key=True),
    SQLColumn('n', Integer),
    SQLColumn('flag', Boolean),
    SQLColumn('name', String(20)),
)


@pytest.mark.parametrize(
    ('dialect', 'limit', 'told'),
    [
        (mysql.dialect(), text('id = 1 || id = 2'), 'with an OR beside'),
        (make_url('mariadb+pymysql://').get_dialect()(), text('id = 1 || id = 2'), 'with an OR beside'),
        (mysql.dialect(), not_(literal_column('flag && id = 1', Boolean)), 'with an OR beside'),
        (oracle.dialect(), text('n = NOT n'), 'a NOT behind a comparison'),
        (oracle.dialect(), switches.c.n == not_(switches.c.flag), 'a NOT behind a comparison'),
        (mysql.dialect(), text(r"name <> 'a\b' # mine"), 'ends in a comment'),
    ],
    ids=['mysql-or', 'mariadb-or', 'mysql-and', 'oracle-text', 'oracle-condition', 'mysql-comment'],
)
def test_a_limit_that_one_database_reads_past_the_others_is_refused_for_it(dialect: Dialect, limit: Any, told: str):
    """PRD-F31: MySQL and MariaDB read `||` as an OR, `&&` as an AND and `#` as a comment, and Oracle reads `a = NOT b
    AND c` as `a = NOT (b AND c)`. Catches such a limit sent beside another condition, which shows rows past it."""
    table = SQLTable(switches, [Column('id')])
    source: Any = Compiling(dialect)
    with pytest.raises(SchemaError, match=told):
        table.fetch_sync(request('id'), source, scope=and_(limit, switches.c.id > 0))


@pytest.mark.parametrize(
    ('dialect', 'limit'),
    [
        (mysql.dialect(), text('n = NOT n')),
        (asyncpg.dialect(), text("id = :first AND name <> 'a or b'").bindparams(first=1)),
        (
            asyncpg.dialect(),
            func.coalesce(
                switches.c.id == 1,
                switches.c.id.in_([2]),
                or_(switches.c.flag, switches.c.id == 3),
            ),
        ),
    ],
    ids=['a-not-on-mysql', 'a-value-by-name-and-a-quoted-or', 'a-function-of-conditions'],
)
def test_a_right_limit_is_not_refused_for_what_another_database_would_read(dialect: Dialect, limit: Any):
    """PRD-F31: only Oracle reads a NOT so, and asyncpg's numbered places (`$1`) are not the app's SQL. Catches a right
    limit refused: SQL text and a function read from the SQL written for the driver, where a `$` hides what follows."""
    table = SQLTable(switches, [Column('id')])
    source: Any = Compiling(dialect)
    assert table.fetch_sync(request('id'), source, scope=and_(limit, switches.c.id > 0)).error is None


class EitherOnSQLite(OnSQLite):
    pass


@compiles(EitherOnSQLite, 'sqlite')
def _either_on_sqlite(_element: EitherOnSQLite, _compiler: Any, **_kw: Any) -> str:
    return 'people.id = 2 OR people.id = 3'


def _named_as_words(sql: str) -> Any:
    values = {'case': MINE, 'end': 3, 'between': 1}
    return and_(text(sql).bindparams(**{n: v for n, v in values.items() if f':{n}' in sql}), people.c.id < 5)


@pytest.mark.parametrize(
    'limit',
    [
        _named_as_words('people.tenant = :case OR people.id = :end'),
        _named_as_words('people.id = :end OR people.id = :case OR people.id = :end'),
        _named_as_words('people.tenant = @case OR people.id = @end'),
        _named_as_words('CASE WHEN people.id = 1 THEN 1 END = 1 OR people.id = :end'),
        _named_as_words('people.id = :between OR people.id BETWEEN 2 AND 3'),
        not_(literal_column('people.tenant = @between AND people.id > 0', Boolean)),
        not_(literal_column('people.id BETWEEN 2 AND 3', Boolean)),
        _named_as_words('CASE WHEN people.id = 1 OR people.active THEN 1 ELSE 0 END = 1'),
        _named_as_words(r"people.name <> 'it\'s' OR people.name <> 'a\'b'"),
        _named_as_words("(people.name <> $$it's ($$ OR people.id > 0)) OR people.name <> ')'"),
        _named_as_words('people.id > 1 --one OR two\n'),
        _named_as_words('people.id = 9 /* /* */ ( */ OR people.id > 0 /* ) */'),
        and_(text('\uff08people.id = 1\uff09 OR people.active'), people.c.id < 5),
    ],
    ids=[
        'names-of-a-case',
        'the-end-first',
        'of-another-database',
        'after-a-case',
        'before-a-between',
        'not-a-between',
        'a-between',
        'in-a-case',
        'behind-a-backslash',
        'behind-a-dollar-quote',
        'behind-two-dashes-that-mysql-reads-as-signs',
        'after-a-comment-in-a-comment',
        'after-parentheses-of-full-width',
    ],
)
def test_an_or_that_a_database_may_read_outside_parentheses_is_refused(db: Databases, limit: Any):
    """PRD-F31: a reader of quotes, comments and `CASE` was wrong four times, as with `text('owner = :case OR pinned =
    :end')`, whose names it took for a `CASE`: rows of another tenant were shown. Catches an `OR` excused by anything that
    a database may read otherwise."""
    with pytest.raises(SchemaError, match='with an OR beside another condition'):
        table_of(people).fetch_sync(request('id'), db.session, scope=limit)


def test_a_value_named_as_the_end_of_a_case_is_answered_inside_one(db: Databases):
    """PRD-F31: catches a right limit in parentheses refused, whose `CASE` holds a value named `:end`."""
    chosen = text('(CASE WHEN people.id = :end OR people.id = 1 THEN 1 ELSE 0 END = 1)').bindparams(end=3)
    limit = and_(chosen, people.c.id < 5)
    assert db.paired(people, limit) == [1, 3]
    assert ids(table_of(people).fetch_sync(request('id'), db.session, scope=limit)) == [1, 3]


def test_an_or_that_a_construct_writes_for_one_database_is_found_there(db: Databases):
    """PRD-F31: a construct can be written once the database is known. Catches its `OR` sent beside another condition,
    and the row of another tenant shown."""
    with pytest.raises(SchemaError, match='with an OR beside another condition'):
        limit = and_(EitherOnSQLite(), people.c.tenant == MINE)
        table_of(people).fetch_sync(request('id'), db.session, scope=limit)


def test_sql_text_of_the_source_is_not_taken_for_the_limits(db: Databases):
    """PRD-F31: a limit reads the columns of a subquery that holds SQL text of its own. Catches the limit refused."""
    rows = select(people).where(text('people.id = 1 OR people.id = 2'), people.c.id > 0).subquery()
    assert ids(table_of(rows).fetch_sync(request('id'), db.session, scope=rows.c.id < 2)) == [1]


@pytest.mark.parametrize('kept', [lambda c: c.label('x'), lambda c: type_coerce(c, Boolean)], ids=['label', 'type'])
def test_an_or_of_sqlalchemys_under_a_label_or_a_type_is_answered(db: Databases, kept: Any):
    """PRD-F31: SQLAlchemy writes these in parentheses beside another condition. Catches a right limit refused; under a
    `not_()` it writes none around one with a type, `NOT a AND b`, which is refused."""
    either = kept(or_(people.c.id == 1, people.c.id == 2))
    read = people.c.id.in_(select(people.c.id).where(either, people.c.tenant == MINE).correlate(None))
    for limit in (and_(either, people.c.tenant == MINE), and_(people.c.id > 1, either), read):
        assert ids(table_of(people).fetch_sync(request('id'), db.session, scope=limit)) == db.paired(people, limit)


def test_a_value_only_a_construct_of_the_apps_knows_is_not_sent_for_another(db: Databases):
    """PRD-F31: SQLAlchemy sends one value for a name, so the base filter's 1 would be the scope's 4. Catches rows the
    base filter leaves out. One such construct, or two of one value, answer."""
    with pytest.raises(SchemaError, match='Two values of the limits and the source are named "id"'):
        table_of(people, base_filter=Upto(1)).fetch_sync(request('id'), db.session, scope=Upto(4))
    assert ids(table_of(people, base_filter=Upto(2)).fetch_sync(request('id'), db.session, scope=Upto(2))) == [1, 2]
    assert ids(table_of(people).fetch_sync(request('id'), db.session, scope=Upto(3))) == [1, 2, 3]


@pytest.mark.parametrize(
    'limit',
    [
        func.coalesce(people.c.active, false()),
        people.c.team_id.bitwise_and(1),
        people.c.name.op('LIKE')('%n%'),
        cast(people.c.active, Boolean),
        type_coerce(people.c.active, Twice()),
        func.instr(people.c.name, 'n'),
    ],
    ids=[
        'a-boolean-function',
        'a-flag-in-a-number',
        'an-own-operator',
        'a-boolean-cast',
        'a-type-over-a-type',
        'a-function-of-no-type',
    ],
)
def test_a_value_that_may_stand_for_a_condition_is_not_refused(db: Databases, limit: Any):
    """PRD-F31: catches a right limit refused for a type SQLAlchemy does not know or an operator it does not read."""
    kept = db.paired(people, limit)
    assert len(kept) > 0
    assert ids(table_of(people).fetch_sync(request('id'), db.session, scope=limit)) == kept


class Either(ColumnElement[bool]):
    """A condition of the app's own, which writes an `OR`."""

    type = Boolean()
    inherit_cache = True


@compiles(Either)
def _either(element: Either, compiler: Any, **_kw: Any) -> str:
    return _OPEN


class OrFirst(ColumnElement[bool]):
    """A condition of the app's own over the profiles, with an `OR`."""

    type = Boolean()
    inherit_cache = True
    _traverse_internals: ClassVar[Any] = []  # which a relationship's `has()` asks for


@compiles(OrFirst)
def _or_first(element: OrFirst, compiler: Any, **_kw: Any) -> str:
    return f'user = 1 OR user = {USER}'


@pytest.mark.parametrize(
    'limit',
    [
        and_(text(_OPEN), people.c.tenant == THEIRS),
        or_(and_(text(_OPEN), people.c.tenant == THEIRS), people.c.id == 3),
        not_(literal_column(_OPEN, Boolean)),
        not_(literal_column('people.active AND people.id = 1', Boolean)),
        and_(
            (people.c.id == 1).op('OR', precedence=10, return_type=Boolean())(people.c.active),
            people.c.tenant == THEIRS,
        ),
        not_(type_coerce(or_(people.c.active, people.c.id == 1), Boolean)),
        and_(type_coerce(literal_column(_OPEN), Boolean), people.c.tenant == THEIRS),
        and_(text("people.id = 1 /* the user's own */ OR people.active"), people.c.tenant == THEIRS),
        literal_column(_OPEN, Boolean).is_not_distinct_from(true()),
        and_(Either(), people.c.tenant == THEIRS),
        and_(Either().is_(true()), people.c.tenant == THEIRS),
        people.c.id.in_(select(profiles.c.person_id).where(text('user = 1 OR group_id = 1'), _IS_USERS)),
        exists().where(_LINKED, text('group_id = 1 XOR group_id = 2')),
        Person.profile.has(text(f'user = 1 OR user = {USER}')),
        Person.profile.has(OrFirst()),
        people.c.id.in_(select(Person.id).join(Person.profile.and_(text(f'user = 1 OR user = {USER}')))),
        people.c.id.in_(select(Manager.id).where(text('id = 1 OR id = 2'))),  # beside `kind IN ('manager')`
    ],
    ids=[
        'and',
        'and-in-an-or',
        'not',
        'not-of-an-and',
        'an-own-operator',
        'columns-under-a-type',
        'under-a-type',
        'after-a-comment-with-a-quote',
        'compared',
        'a-construct',
        'a-construct-compared',
        'in-a-subquery',
        'in-an-exists',
        'in-a-relationships-has',
        'a-construct-in-a-relationships-has',
        'in-a-relationships-join',
        'of-a-class-that-shares-its-table',
    ],
)
def test_sql_text_with_an_or_beside_another_condition_is_refused(db: Databases, limit: Any):
    """PRD-F31: SQLAlchemy writes `and_(text('a OR b'), c)` as `a OR b AND c`, which shows another tenant's rows. The
    message says to put the text in parentheses; `test_what_is_closed_in_itself_is_no_open_text` has these taken.
    Catches it sent, as a scope and as a base filter."""
    for given in ({'scope': limit}, {'base_filter': limit}):
        with pytest.raises(SchemaError, match=f'^{next(iter(given))} holds SQL text with an OR beside'):
            base = given.get('base_filter')
            table_of(people, base_filter=base).fetch_sync(request('id'), db.session, scope=given.get('scope'))


@pytest.mark.parametrize(
    ('limit', 'kept'),
    [
        (and_(text(f'({_OPEN})'), people.c.tenant == THEIRS), [2]),
        (and_(text("people.name <> 'a OR b'"), people.c.tenant == THEIRS), [2, 4]),
        (and_(text('people.id > 1 /* one\nOR two */'), people.c.tenant == THEIRS), [2, 4]),
        (and_(text('people.id > 1 -- one OR two\n'), people.c.tenant == THEIRS), [2, 4]),
        (
            and_(text('(CASE WHEN people.id = 1 OR people.active THEN 1 ELSE 0 END) = 1'), people.c.tenant == THEIRS),
            [2],
        ),
        (and_(text(f'people.id > 0 AND ({_OPEN})'), people.c.tenant == THEIRS), [2]),
        (and_(text(f'coalesce({_OPEN}, 0)'), people.c.tenant == THEIRS), [2]),
        (and_(text("people.name <> 'order' AND people.id <> 9 -- for all\n"), people.c.tenant == THEIRS), [2, 4]),
        (or_(text('people.active AND people.id > 1'), people.c.id == 1), [1, 2]),
        (or_(text(_OPEN), people.c.id == 4), [1, 2, 4]),
        (and_(or_(people.c.active, people.c.id == 1).label('open'), people.c.tenant == THEIRS), [2]),
        (people.c.id.in_(select(profiles.c.person_id).where(text(f'user = {USER} OR person_id = 2'))), [1, 2]),
        (and_(text('people.id BETWEEN 2 AND 3'), people.c.tenant == THEIRS), [2]),
        (people.c.id.in_(select(Profile.person_id).where(text(f'user = {USER} OR person_id = 2'))), [1, 2]),
        (not_(literal_column('(people.id between 2\nAND 3)', Boolean)), [1, 4]),
        (not_((people.c.id == 1).label('one')), [2, 3, 4]),
        (and_(text(r"(people.name <> 'a\b' OR people.id = 1)"), people.c.tenant == THEIRS), [2, 4]),
        (and_(text("people.name || 'x' <> 'q' AND people.id > 1"), people.c.tenant == THEIRS), [2, 4]),
        (and_(text('people.id > :señor').bindparams(señor=1), people.c.tenant == THEIRS), [2, 4]),
        (
            and_(text(r"people.name <> 'a\b' AND people.id > :señor").bindparams(señor=1), people.c.tenant == THEIRS),
            [2, 4],
        ),
    ],
    ids=[
        'parentheses',
        'a-quoted-or',
        'a-comment-of-two-lines',
        'a-comment-to-the-end-of-its-line',
        'a-case',
        'after-another',
        'in-a-function',
        'words-that-hold-one',
        'an-and-in-an-or',
        'in-an-or',
        'a-label',
        'alone-in-a-where',
        'between',
        'alone-over-a-mapped-class',
        'a-between-of-two-lines',
        'not-a-label',
        'in-parentheses-before-a-backslash',
        'joined-texts',
        'a-name-that-ends-like-or',
        'such-a-name-behind-a-backslash',
    ],
)
def test_what_is_closed_in_itself_is_no_open_text(db: Databases, limit: Any, kept: list[int]):
    """PRD-F31: what the message says to write, and what is right as it is. Catches a right limit refused, and one whose
    rows are others than SQLAlchemy reads."""
    assert db.paired(people, limit) == kept
    assert ids(table_of(people).fetch_sync(request('id'), db.session, scope=limit)) == kept


@pytest.mark.parametrize('sql', ['name <> $$a)$$', "name <> 'a\\')'", 'name <> E[1)]'])
def test_text_that_cannot_be_read_is_not_said_to_close_a_parenthesis(db: Databases, sql: str):
    """PRD-F31: a parenthesis in a dollar quote, after a backslash or in brackets, which another database reads. Catches a
    right limit of its refused with a reason that is not so; SQLite itself knows none of these."""
    with pytest.raises(OperationalError):
        table_of(people).fetch_sync(request('id'), db.session, scope=text(sql))


def _up_to(key: int) -> Any:
    return text('people.id <= :id').bindparams(id=key)


@pytest.mark.parametrize(
    'beyond',
    [
        text('people.id > :id').bindparams(id=1),
        people.c.id > bindparam('id', 1),
        text('people.id > :id').bindparams(id=0).params(id=1),
        people.c.id.in_(select(notes.c.person_id).where(notes.c.person_id > bindparam('id', 0)).params(id=1)),
    ],
    ids=['text', 'a-bind', 'given-by-params', 'given-to-a-select'],
)
async def test_a_name_with_two_values_is_refused_and_two_names_are_answered(db: Databases, beyond: Any):
    """PRD-F31: `:id` in two limits, in one limit twice, or in a limit and the source. SQLAlchemy sends the last value for
    all, by which a scope widens the base filter. Catches that, and one name for one value refused."""
    few = select(people).where(people.c.id < bindparam('id', 4)).subquery('people')
    both = and_(people.c.id > bindparam('id', 1), people.c.id < bindparam('id', 3))
    for entry in ('fetch_sync', 'fetch'):
        for source, base, scope in (
            (people, _up_to(3), beyond),
            (people, beyond, _up_to(3)),
            (people, None, both),
            (few, None, few.c.id > bindparam('id', 1)),
        ):
            with pytest.raises(SchemaError, match='Two values of the limits and the source are named "id"'):
                await db.answer(entry, table_of(source, base_filter=base), request('id'), scope=scope)
        cache = TotalCache(60) if entry == 'fetch_sync' else None
        for last, kept in ((3, [2, 3]), (2, [2]), (3, [2, 3])):
            until = people.c.id <= bindparam('last', last)
            table = table_of(people, base_filter=until, total_cache=cache)
            answer = await db.answer(entry, table, request('id'), scope=beyond)
            assert (ids(answer), answer.recordsTotal, answer.recordsFiltered) == (kept, len(kept), len(kept))
        same = await db.answer(entry, table_of(people, base_filter=_up_to(1)), request('id'), scope=_up_to(1))
        assert ids(same) == [1]


class Untold(UserDefinedType[Any]):
    """A type of the app's by its name alone, which SQLAlchemy writes beside no value."""

    cache_ok = True

    def __init__(self, name: str) -> None:
        self.name = name

    def get_col_spec(self, **_how: Any) -> str:
        return self.name


class Nameless(UserDefinedType[Any]):
    """A type of an app that only reads tables, and creates none."""

    cache_ok = True


class OfTheApp(TypeDecorator[Any]):
    """A type of the app's over ``kind``, which sends each value as that does."""

    impl = String
    cache_ok = True

    def __init__(self, kind: TypeEngine[Any]) -> None:
        super().__init__()
        self.impl = kind


@pytest.mark.parametrize(
    ('one', 'other', 'value', 'refused'),
    [
        (Date(), DateTime(), datetime(2027, 1, 2, 15), True),
        (Integer(), Numeric(10, 2), Decimal('1.5'), True),
        (DateTime(), DateTime(timezone=True), datetime(2027, 1, 2, 15), True),
        (Integer(), BigInteger(), 2, False),
        (String(), Text(), 'Ann', False),
        (Numeric(10, 2), Numeric(12, 4), Decimal('1.5'), False),
        (ARRAY(Date()), ARRAY(DateTime()), [datetime(2027, 1, 2, 15)], True),
        (ARRAY(String()), ARRAY(Text()), ['Ann'], False),
        # a type of the app's that the database is told of as of the plain one
        (OfTheApp(DateTime(timezone=True)), DateTime(timezone=True), datetime(2027, 1, 2, 15, tzinfo=UTC), False),
        (OfTheApp(Uuid()), Uuid(), UUID(int=1), False),
        (OfTheApp(Boolean()), Boolean(), True, False),
        # by one that has no name for a `CREATE TABLE`, which SQLAlchemy asks in no SELECT
        (Nameless(), Nameless(), 'Ann', False),
        (OfTheApp(Nameless()), Nameless(), 'Ann', False),
        (OfTheApp(Date()), DateTime(), datetime(2027, 1, 2, 15), True),
        # two that the database is told nothing of
        (Untold('DATE'), type('Other', (Untold,), {})('TIMESTAMP'), datetime(2027, 1, 2, 15), True),
    ],
    ids=str,
)
def test_one_name_for_columns_of_two_types_is_refused_for_asyncpg_alone(
    one: Any, other: Any, value: Any, refused: bool
):
    """PRD-F31: asyncpg gives the values of one name one number, which PostgreSQL reads as the type of its first place,
    so a limit by the other type shows rows that it hides. Catches it sent, and it refused through a driver that
    answers rightly."""
    limits = [
        column('a', one) >= bindparam('now', value, type_=one),
        column('b', other) >= bindparam('now', value, type_=other),
    ]
    for order in (limits, limits[::-1]):
        statement = select(literal(1)).where(*order)
        _ = refuse_shared_names(statement, make_url('postgresql+psycopg2://').get_dialect()())
        with pytest.raises(SchemaError, match='columns of two types') if refused else nullcontext():
            _ = refuse_shared_names(statement, asyncpg.dialect())


def test_a_callable_under_one_name_beside_columns_of_two_types_is_refused(db: Databases):
    """PRD-F31: SQLAlchemy asks it once and sends the answer as one of the two types writes it. It is not asked before, so
    the types alone decide. Catches it passed, and one beside two columns of a type refused."""

    def limit(other: Any) -> Any:
        given: dict[str, Any] = {'callable_': lambda: 2}
        return and_(people.c.id <= bindparam('me', **given), other >= bindparam('me', **given))

    for whole in (people.c.tenant, cast(people.c.tenant, BigInteger)):
        kept = table_of(people).fetch_sync(request('id'), db.session, scope=limit(whole))
        assert ids(kept) == [1, 2]
    with pytest.raises(SchemaError, match='compared with columns of two types'):
        table_of(people).fetch_sync(request('id'), db.session, scope=limit(cast(people.c.id, Numeric)))
    whole = type('Whole', (Integer,), {'cache_ok': True})  # a type of the app's that is no decorator
    for own_type in (Mine(), whole()):
        with pytest.raises(SchemaError, match='compared with columns of two types'):
            table_of(people).fetch_sync(request('id'), db.session, scope=limit(type_coerce(people.c.tenant, own_type)))
    given: dict[str, Any] = {'callable_': lambda: 0}
    own = [type_coerce(each, Mine()) == bindparam('me', **given) for each in (people.c.tenant, people.c.team_id)]
    _ = table_of(people).fetch_sync(request('id'), db.session, scope=or_(*own))


def test_a_value_that_is_not_equal_to_itself_is_one_value_under_its_name(db: Databases):
    """PRD-F31: a NaN that two limits are given is one value. Catches it taken for two by comparing it with itself."""
    missing = float('nan')
    limit = or_(people.c.id == 2, people.c.tenant == bindparam('unknown', missing, type_=Float))
    table = table_of(people, base_filter=limit)
    assert ids(table.fetch_sync(request('id'), db.session, scope=limit)) == [2]


class Spelled(TypeDecorator[Any]):
    """A type of the app's that keeps a value as it is written, as an exact number or a time with its zone."""

    impl = String
    cache_ok = True

    @override
    def process_bind_param(self, value: Any, dialect: Any) -> str:
        return str(value)


class Told(str):
    """A text of the app's that looks like a plain one, is equal to it and is written as another."""

    __slots__ = ()

    @override
    def __str__(self) -> str:
        return 'told'


class Short(str):
    """A text of the app's that Python shows without what it holds."""

    __slots__ = ()

    @override
    def __repr__(self) -> str:
        return 'Short(...)'


class Badge(enum.Enum):
    RED = 'red'
    BLUE = 'blue'


_EAST = timezone(timedelta(hours=2))
_TEN = datetime(2026, 1, 1, 10, tzinfo=UTC)
_TURNED_BACK = datetime(2026, 11, 1, 1, 30, tzinfo=ZoneInfo('America/New_York'))
#: Two values that Python calls equal, or shows alike, and the type sends in two forms; those of `LISTS` are lists for an `in_()`
UNLIKE: dict[str, tuple[Any, Any, Any]] = {
    'one-moment-in-two-zones': (DateTime(), _TEN, _TEN.astimezone(_EAST)),
    'the-two-times-of-an-hour-that-is-repeated': (Spelled(), _TURNED_BACK, _TURNED_BACK.replace(fold=1)),
    'one-and-true': (Spelled(), 1, True),
    'an-int-and-a-float': (Spelled(), 1, 1.0),
    'two-exponents-of-a-decimal': (Spelled(), Decimal('1.0'), Decimal('1.00')),
    'two-zeros': (Spelled(), 0.0, -0.0),
    'in-a-dict': (JSON(), {'a': 1}, {'a': True}),
    'in-a-list-in-a-dict': (JSON(), {'a': [0.0]}, {'a': [-0.0]}),
    'in-a-dict-in-a-list': (JSON(), [{'a': 1}], [{'a': 1.0}]),
    'the-keys-of-a-dict': (JSON(), {1: 'a'}, {True: 'a'}),
    'the-order-of-a-dict': (JSON(), {'a': 1, 'b': 2}, {'b': 2, 'a': 1}),
    'moments-for-in': (DateTime(), [_TEN, datetime(2026, 1, 2)], [_TEN.astimezone(_EAST), datetime(2026, 1, 2)]),
    'numbers-for-in': (Spelled(), [7, 1], [7, True]),
    'one-spelling-of-two-types': (Spelled(), Told('1'), '1'),
    'two-that-look-alike': (Spelled(), Short('a'), Short('b')),
}
#: One set, whose members Python gives in two orders in turn
_SETS = cycle(({0, 8}, {8, 0}))
#: A type, a function that builds one value anew at each call, and another value
ALIKE: dict[str, tuple[Any, Callable[[], Any], Any]] = {
    'str': (String(), lambda: ''.join(['An', 'n']), 'Bob'),
    'int': (Integer(), lambda: int('81230'), ANOTHER),
    'date': (Date(), lambda: date(2026, 1, 1), date(2026, 1, 2)),
    'datetime': (DateTime(), lambda: datetime(2026, 1, 1, 10), datetime(2026, 1, 2)),
    'datetime-in-a-zone': (
        DateTime(),
        lambda: datetime(2026, 1, 1, 10, tzinfo=timezone(timedelta(hours=2))),
        datetime(2026, 1, 2),
    ),
    'uuid': (Uuid(), lambda: UUID(int=81230), UUID(int=81340)),
    'decimal': (Spelled(), lambda: Decimal('1.50'), Decimal('2.50')),
    'enum': (SQLEnum(Badge), lambda: Badge('red'), Badge.BLUE),
    'dict': (JSON(), lambda: {'a': [1, {'b': None}], 'c': 0.5}, {'a': []}),
    'numbers-for-in': (Integer(), lambda: [int('81230'), int('81231')], [ANOTHER]),
    'a-set-for-in': (Integer(), lambda: next(_SETS), [ANOTHER]),
}
LISTS = {'moments-for-in', 'numbers-for-in', 'a-set-for-in'}


def _by_bindparam(form: Any, value: Any, **how: Any) -> Any:
    bind = bindparam('it', value, type_=form.type, **how)
    return form.in_(bind) if how else form == bind


def _by_text(form: Any, value: Any, **how: Any) -> Any:
    return text('form IN :it' if how else 'form = :it').bindparams(bindparam('it', value, type_=form.type, **how))


def _by_params(form: Any, value: Any, **how: Any) -> Any:
    twin = form.table.alias()
    bind = bindparam('it', type_=form.type, **how)
    kept = select(twin.c.id).where(twin.c.form.in_(bind) if how else twin.c.form == bind)
    return form.table.c.id.in_(kept.params(it=value))


#: How an app gives a limit the value of the name `it`
GIVEN = {'bindparam': _by_bindparam, 'text': _by_text, 'params': _by_params}


def _forms(db: Databases, kind: Any, stored: list[Any]) -> Table:
    """A table of the column `form` of the type ``kind``, with a row for each of ``stored``."""
    forms = Table('forms', MetaData(), SQLColumn('id', Integer, primary_key=True), SQLColumn('form', kind))
    forms.create(db.session.connection())
    db.session.execute(forms.insert(), [{'id': key, 'form': each} for key, each in enumerate(stored, start=1)])
    return forms


@pytest.mark.parametrize('given', GIVEN)
@pytest.mark.parametrize('case', UNLIKE)
def test_two_values_that_python_calls_equal_are_two_under_one_name(db: Databases, case: str, given: str):
    """PRD-F31: a name stands for one value only where the database is surely sent one form of it. Catches two values
    compared by Python's `==` alone: one is sent for both, and rows that a limit hides are shown."""
    kind, one, other = UNLIKE[case]
    how = {'expanding': True} if case in LISTS else {}
    forms = _forms(db, kind, [*one, *other] if how else [one, other])
    first, second = _by_bindparam(forms.c.form, one, **how), GIVEN[given](forms.c.form, other, **how)
    both = sorted(set(db.paired(forms, first)) & set(db.paired(forms, second)))
    assert db.paired(forms, first) != both != db.paired(forms, second)
    for base, scope in ((first, second), (second, first)):
        outcome = _shown_or_refused(db, (forms, {'base_filter': base}, scope))
        told = isinstance(outcome, str) and 'Two values of the limits and the source are named "it"' in outcome
        assert told, f'both limits keep {both}, and the answer is {outcome}'


@pytest.mark.parametrize('given', GIVEN)
@pytest.mark.parametrize('case', ALIKE)
def test_one_value_that_is_built_twice_is_one_under_its_name(db: Databases, case: str, given: str):
    """PRD-F31: a request builds the user's value for each limit. Catches a right limit refused because its value is not
    the same object."""
    kind, build, other = ALIKE[case]
    how = {'expanding': True} if case in LISTS else {}
    forms = _forms(db, kind, [min(build()), other[0]] if how else [build(), other])
    base, scope = _by_bindparam(forms.c.form, build(), **how), GIVEN[given](forms.c.form, build(), **how)
    assert _shown_or_refused(db, (forms, {'base_filter': base}, scope)) == [1]


@pytest.mark.parametrize('value', [2, [1, 2]], ids=['number', 'numbers'])
def test_one_number_beside_a_whole_and_a_decimal_column_is_one_value(db: Databases, value: Any):
    """PRD-F31: catches a right limit refused because one type sends the number as 2 and the other as 2.0."""
    sums = Table('sums', MetaData(), SQLColumn('id', Integer, primary_key=True), SQLColumn('paid', Numeric(8, 2)))
    sums.create(db.session.connection())
    db.session.execute(sums.insert(), [{'id': key, 'paid': key} for key in (1, 2, 3)])

    def beside(column: Any) -> Any:
        listed = isinstance(value, list)
        bind = bindparam('it', value, type_=column.type, expanding=listed)
        return column.in_(bind) if listed else column == bind

    outcome = _shown_or_refused(db, (sums, {'base_filter': beside(sums.c.id)}, beside(sums.c.paid)))
    assert outcome == (value if isinstance(value, list) else [value])


def _ask_the_tenant() -> int:
    return MINE


class Asker:
    """What an app keeps of a request, whose method SQLAlchemy asks for the tenant."""

    def tenant(self) -> int:
        return MINE


_SHARED, _ASKER = bindparam('who', MINE), Asker()


@pytest.mark.parametrize(
    'bind',
    [
        lambda: _SHARED,
        lambda: bindparam('who', callable_=_ask_the_tenant, type_=Integer),
        lambda: bindparam('who', callable_=_ASKER.tenant, type_=Integer),
    ],
    ids=['one-bindparam', 'one-function', 'one-method-taken-twice'],
)
def test_one_bindparam_or_function_in_two_limits_is_one_value(db: Databases, bind: Callable[[], Any]):
    """PRD-F31: catches a right limit refused where the two share a `bindparam()`, a function or an object's method,
    which Python makes anew each time it is read."""
    base, scope = people.c.tenant == bind(), people.c.tenant <= bind()
    assert _shown_or_refused(db, (people, {'base_filter': base}, scope)) == OWN


class Nowhere(ColumnElement[bool]):
    """A condition of the app's that only its own database writes, and no row meets."""

    type = Boolean()
    inherit_cache = True


@compiles(Nowhere, 'sqlite')
def _nowhere(_element: Nowhere, _compiler: Any, **_kw: Any) -> str:
    return '0 = 1'


def test_a_list_under_a_dotted_name_beside_a_value_named_after_it_is_answered(db: Databases):
    """PRD-F31: the list of `org.id` and a value of `org.id_1`, with a construct that only the connected database
    writes. SQLAlchemy from 2.1.6 tells the two apart. Catches a right request refused, or failed, by the check of it."""
    listed = people.c.id.in_(bindparam('org.id', [1, 2], expanding=True))
    scope = and_(people.c.tenant == bindparam('org.id_1', MINE), or_(people.c.id > 0, Nowhere()))
    try:
        answer = table_of(people, base_filter=listed).fetch_sync(request('id'), db.session, scope=scope)
    except SchemaError as refused:
        assert tuple(map(int, sqlalchemy.__version__.split('.')[:3])) < (2, 1, 6), refused
    else:
        assert ids(answer) == [1]


class Selected(ColumnElement[bool]):
    """A construct of the app's that it writes for PostgreSQL alone."""

    type = Boolean()
    inherit_cache = True


@compiles(Selected, 'postgresql')
def _selected(_element: Selected, _compiler: Any, **_kw: Any) -> str:
    return 'TRUE'


class Unsearchable(Selected):
    """One whose function raises for a database that lacks what it needs."""

    inherit_cache = True


@compiles(Unsearchable)
def _unsearchable(_element: Unsearchable, _compiler: Any, **_kw: Any) -> str:
    raise CompileError('this database has no such search')


@pytest.mark.parametrize(
    ('limit', 'error', 'told'),
    [
        (Selected(), UnsupportedCompilationError, "can't render element of type"),
        (Unsearchable(), CompileError, '^this database has no such search$'),
    ],
    ids=['not-written-for-this-database', 'refused-by-its-function'],
)
def test_what_a_construct_of_the_apps_cannot_write_is_told_as_it_is(
    db: Databases, limit: Any, error: type[Exception], told: str
):
    """PRD-F31: catches the app's own error told as two values of one name, with advice that leads nowhere."""
    with pytest.raises(error, match=told):
        table_of(people).fetch_sync(request('id'), db.session, scope=limit)


class Widening(String):
    """A type of the app's that writes an `OR` around its value."""

    @override
    def bind_expression(self, bindvalue: Any) -> Any:
        return bindvalue.op('OR', precedence=10)(literal_column('1'))


def test_an_or_that_a_type_writes_around_a_value_is_refused(db: Databases):
    """PRD-F31: a `bind_expression()` writes SQL that no element of the limit shows. Catches its `OR` sent beside
    another condition."""
    limit = and_(people.c.name == literal('Ann', Widening()), people.c.tenant == THEIRS)
    with pytest.raises(SchemaError, match='with an OR beside another condition'):
        table_of(people).fetch_sync(request('id'), db.session, scope=limit)


@pytest.mark.parametrize(
    ('pieces', 'beside'),
    [
        (('people.id > 1 or', 0), lambda held: and_(held, people.c.id > 0)),
        ((0, 'and people.id > 1'), lambda held: literal(1) == held),
    ],
    ids=['an-or-before-a-value', 'an-and-behind-a-value-that-is-compared'],
)
def test_a_word_beside_a_value_of_a_tstring_is_read(pieces: tuple[Any, ...], beside: Callable[[Any], Any]):
    """PRD-F31: a piece of a `tstring()` may end or start with the word, with the value right beside it. Catches the
    word run together with what stands for the value, and so not seen."""
    held = _tstring(*pieces)
    with pytest.raises(SchemaError, match='base_filter holds SQL text with an OR beside'):
        table_of(people, base_filter=beside(held))


@pytest.mark.parametrize(
    'limit',
    [Person.tenant == MINE, Person.profile.has(Profile.user == USER)],
    ids=['a-mapped-attribute', 'a-relationships-has'],
)
def test_a_limit_through_a_mapped_class_keeps_its_total(db: Databases, limit: Any):
    """PRD-C15: SQLAlchemy makes classes of its own for a mapped attribute, and writes the `1` of an `exists()` as text.
    Catches either taken for SQL of the app's, and the total counted again on each request."""
    store = Store()
    table = table_of(people, total_cache=store)
    for _ in range(2):
        table.fetch_sync(
            request('id', column_search={'id': {'value': '1'}}), db.session, scope=limit, cache_namespace='app'
        )
    assert store.puts == 1


@pytest.mark.parametrize('name', ['dtb_nearest_keys', 'dtb_request', 'dtb_query_text', 'dtb_query_vector'])
def test_a_name_of_the_librarys_own_is_refused(db: Databases, name: str):
    """PRD-F31: a draw binds its keys as `dtb_nearest_keys`, and a limit that uses the name would get them."""
    with pytest.raises(SchemaError, match='a name of the library'):
        scope = people.c.id == bindparam(name, 1)
        table_of(people).fetch_sync(request('id'), db.session, scope=scope)


def test_a_limit_of_a_relationship_is_left_as_the_app_wrote_it(db: Databases):
    """PRD-F31: an app may keep a limit and use it again, here and in statements of its own. Catches the value of a text
    inside a `has()` taken out of the app's own object."""
    limit = Person.profile.has(text('user = :who').params(who=USER))
    for _ in range(2):
        assert ids(table_of(people).fetch_sync(request('id'), db.session, scope=limit)) == [1]
        assert db.paired(people, limit) == [1]


@pytest.mark.parametrize(
    'limit',
    [
        lambda: text(':mine IS NULL OR people.tenant = :mine'),
        lambda: or_(bindparam('mine', type_=Integer).is_(None), people.c.tenant == bindparam('mine')),
        lambda: people.c.id.in_(select(profiles.c.person_id).where(text(':mine IS NULL OR user = :mine'))),
    ],
    ids=['text', 'binds', 'in-a-subquery'],
)
def test_a_value_the_app_forgot_to_give_is_refused_and_spoils_no_later_request(db: Databases, limit: Any):
    """PRD-F31: SQLAlchemy raises for a named value without one, but not where it kept the statement of a request that
    had it: NULL was sent, and `:mine IS NULL OR ...` showed every row. Catches that, and the right requests after a
    forgetful one refused."""
    table = table_of(people)
    for _ in range(2):
        with pytest.raises(SchemaError, match='names the value "mine" and gives none'):
            table.fetch_sync(request('id'), db.session, scope=limit())
        given = text(':mine IS NULL OR people.tenant = :mine').params(mine=MINE)
        assert ids(table.fetch_sync(request('id'), db.session, scope=given)) == OWN


def test_one_expression_given_two_values_shows_what_each_keeps_or_is_refused(db: Databases):
    """PRD-F31: `.params()` of SQLAlchemy 2.1 keeps the value beside the `select()`, so one read twice with two values
    has one bind for both. Catches one user's value sent for the other. SQLAlchemy 2.0 copies the bind, so there both
    are read."""
    seen = select(profiles.c.person_id).where(profiles.c.user == bindparam('who'))
    both = and_(people.c.id.in_(seen.params(who=USER)), people.c.id.in_(seen.params(who=ANOTHER)))
    try:
        shown = ids(table_of(people).fetch_sync(request('id'), db.session, scope=both))
    except SchemaError as refused:
        assert 'are named "who"' in str(refused)
    else:
        assert shown == []
    same = or_(people.c.id.in_(seen.params(who=USER)), people.c.id.in_(seen.params(who=int(str(USER)))))
    assert ids(table_of(people).fetch_sync(request('id'), db.session, scope=same)) == [1]


#: SQLAlchemy 2.0, whose `.params()` gives a value to what it is written on alone
OLD = sqlalchemy.__version__.startswith('2.0.')
#: A limit to the people of one tenant, and the name by which the statement sends the tenant: the app's own name, the one
#: that SQLAlchemy gives a plain value, and the one it gives the second value of a column
NAMED: dict[str, tuple[Callable[[int], Callable[[Any], Any]], str]] = {
    'the-apps-name': (lambda tenant: lambda source: source.c.tenant == bindparam('who', tenant), 'who'),
    'sqlalchemys-name': (lambda tenant: lambda source: source.c.tenant == tenant, 'tenant_1'),
    'sqlalchemys-second': (
        lambda tenant: lambda source: and_(source.c.tenant != 0, source.c.tenant == tenant),
        'tenant_2',
    ),
}


def _gives(given: dict[str, int]) -> Any:
    """A condition that every person meets, by a `select()` that reads none of the names it gives a value."""
    return exists(select(profiles.c.word).where(profiles.c.person_id == people.c.id).params(**given))


def _gives_in_text(given: dict[str, int]) -> Any:
    return text('people.id > :least').bindparams(least=0).params(**given)


def _gives_in_a_joined_class(given: dict[str, int]) -> Any:
    """The same where the elements of the limit do not show the `select()`."""
    return _by_a_joined_class(select(Profile).params(**given))


def _by_a_joined_class(profiles_of: Any) -> Any:
    return people.c.id.in_(select(Person.id).join(Person.profile.of_type(aliased(Profile, profiles_of.subquery()))))


class Unshown(ColumnElement[bool]):
    """A construct of the app's that does not show SQLAlchemy what it writes."""

    inherit_cache = False
    type = Boolean()

    def __init__(self, held: Any) -> None:
        self.held = held


@compiles(Unshown)
def _write_the_unshown(element: Unshown, compiler: Any, **how: Any) -> str:
    return f'({compiler.process(element.held, **how)})'


_who = bindparam('who', type_=Integer)
_mine, _with_mine = Profile.user == bindparam('who', USER), select(Profile.person_id)
_whose_profiles = select(Profile).where(_mine).cte()
#: Two limits that each read one name by a `.params()` of their own, or one of them its default, where no element shows it
UNSHOWN: dict[str, tuple[Any, Any]] = {
    'two-joined-classes': (
        _by_a_joined_class(select(Profile).where(Profile.user == _who).params(who=USER)),
        _by_a_joined_class(select(Profile).where(Profile.person_id != _who).params(who=ANOTHER)),
    ),
    'two-constructs': (
        Unshown(people.c.id.in_(select(Profile.person_id).where(Profile.user == _who).params(who=USER))),
        Unshown(people.c.id.in_(select(Profile.person_id).where(Profile.person_id != _who).params(who=ANOTHER))),
    ),
    'one-condition-in-two-places': (
        _by_a_joined_class(select(Profile).where(_mine)),
        people.c.id.in_(_with_mine.where(_mine).params(who=ANOTHER)),
    ),
    'a-cte-named-again-by-an-alias': (
        people.c.id.in_(select(_whose_profiles.c.person_id).params(who=ANOTHER)),
        people.c.id.in_(select(Person.id).join(Person.profile.of_type(aliased(Profile, _whose_profiles.alias())))),
    ),
    'a-value-that-a-function-gives-beside-them': (
        and_(Person.profile.has(_mine), people.c.id > bindparam(None, callable_=lambda: 0)),
        and_(_gives_in_a_joined_class({'who': ANOTHER}), _gives_in_a_joined_class({'who': USER})),
    ),
}


def _by_match(condition: Any) -> dict[str, Any]:
    return {'full_text_search': words_search(lambda words: (condition, func.length(words)))}


#: Where a `.params()` stands and where the value of its name: the source, the table's options and the scope
type _Crossed = Callable[[Callable[[Any], Any], dict[str, int]], tuple[Any, dict[str, Any], Any]]
CROSSED: dict[str, _Crossed] = {
    'the-source-gives': lambda reads, given: (
        source := select(people).params(**given).subquery('mine'),
        {},
        reads(source),
    ),
    'the-base-filter-gives': lambda reads, given: (people, {'base_filter': _gives(given)}, reads(people)),
    'the-scope-gives': lambda reads, given: (people, {'base_filter': reads(people)}, _gives(given)),
    'sql-text-gives': lambda reads, given: (people, {'base_filter': reads(people)}, _gives_in_text(given)),
    'a-joined-class-gives': lambda reads, given: (
        people,
        {'base_filter': reads(people)},
        _gives_in_a_joined_class(given),
    ),
    'the-first-half-of-one-limit-gives': lambda reads, given: (people, {}, and_(_gives(given), reads(people))),
    'the-second-half-of-one-limit-gives': lambda reads, given: (people, {}, and_(reads(people), _gives(given))),
    'the-scope-gives-to-a-relationships-join': lambda reads, given: (
        people,
        {'base_filter': people.c.id.in_(select(Person.id).join(Person.profile.and_(reads(people))))},
        _gives(given),
    ),
    'the-scope-gives-to-the-source': lambda reads, given: (
        source := select(people).where(reads(people)).subquery('mine'),
        {},
        source.c.id.in_(select(profiles.c.person_id).params(**given)),
    ),
    'the-match-gives': lambda reads, given: (people, _by_match(_gives(given)), reads(people)),
    'the-scope-gives-to-the-match': lambda reads, given: (people, _by_match(reads(people)), _gives(given)),
}


def _shown_or_refused(db: Databases, crossed: tuple[Any, dict[str, Any], Any], asked: Any = None) -> list[int] | str:
    """The ids shown, or the refusal's message, before which the page is not read: at most the rows were counted."""
    source, options, scope = crossed
    query: dict[str, Any] = {'query_text': 'kiwi'} if options.keys() & {'full_text_search'} else {}
    db.sent.clear()
    try:
        answer = table_of(source, **options).fetch_sync(asked or request('id'), db.session, scope=scope, **query)
    except SchemaError as refused:
        assert all(sent.startswith('SELECT count(') for sent in db.sent), db.sent
        return str(refused)
    return sorted(ids(answer))


@pytest.mark.parametrize('turned', [False, True])
@pytest.mark.parametrize('limits', UNSHOWN)
def test_a_value_by_params_that_no_element_shows_is_read_where_it_is_written(db: Databases, limits: str, turned: bool):
    """PRD-F31: catches one user's value sent for the other's where only SQLAlchemy's own writing comes to both, and a
    refusal of either limit alone."""
    one, other = UNSHOWN[limits][::-1] if turned else UNSHOWN[limits]
    both = set(db.paired(people, one)) & set(db.paired(people, other))
    assert _shown_or_refused(db, (people, {}, one)) == sorted(db.paired(people, one))
    outcome = _shown_or_refused(db, (people, {'base_filter': one}, other))
    if OLD:  # which gives each its own value, or cannot write the two CTEs
        assert isinstance(outcome, str) or outcome == sorted(both)
    else:
        assert '"who"' in str(outcome)


def test_a_cte_that_names_another_may_be_named_twice(db: Databases):
    """PRD-F31: SQLAlchemy writes each once. Catches the `.params()` inside the first forgotten at the second place of the
    other, by which a right limit is refused."""
    for user, kept in ((USER, [1]), (ANOTHER, [2, 3, 4]), (USER, [1])):
        one = select(Profile.person_id).where(Profile.user == _who).params(who=user).cte()
        other = select(one.c.person_id).cte()
        named = people.c.id.in_(select(other.c.person_id))
        limit = and_(named, or_(named, people.c.id == 0))
        base = people.c.id.in_(select(one.c.person_id))
        assert _shown_or_refused(db, (people, {'base_filter': base}, limit)) == kept


def test_a_value_by_params_takes_the_place_of_its_own_default_where_no_element_shows_it(db: Databases):
    """PRD-F31: catches the default taken for a second value, by which a right limit is refused."""
    for user, kept in ((USER, [1]), (ANOTHER, [2, 3, 4]), (USER, [1])):
        mine = select(Profile).where(Profile.user == bindparam('who', 0)).params(who=user)
        limit = _by_a_joined_class(mine)
        assert _shown_or_refused(db, (people, {'base_filter': limit}, limit)) == kept


@pytest.mark.parametrize('named', NAMED)
@pytest.mark.parametrize('place', CROSSED)
def test_a_value_by_params_takes_no_place_of_another_elements(db: Databases, place: str, named: str):
    """PRD-F31: SQLAlchemy 2.1 gives the value of `.params()` to the whole statement. Catches the rows of the other
    tenant shown where a `select()` or a `text()` gives a value to a name that it does not read and another element
    does, also one SQLAlchemy made; the same with the statement kept from an earlier request; and a refusal of the same
    value for the app's own name, or of a name that nothing reads."""
    limit, name = NAMED[named]
    for tenant, other, kept in ((MINE, THEIRS, OWN), (THEIRS, MINE, [2, 4]), (MINE, THEIRS, OWN)):
        reads = limit(tenant)
        same = _shown_or_refused(db, CROSSED[place](reads, {name: tenant}))
        assert same == kept or (named != 'the-apps-name' and f'"{name}"' in str(same))
        assert _shown_or_refused(db, CROSSED[place](reads, {'nobodys_1': other})) == kept
        outcome = _shown_or_refused(db, CROSSED[place](reads, {name: other}))
        if OLD:  # which gives the value to the element alone
            assert outcome == kept
            continue
        assert isinstance(outcome, str), f'the limit keeps {kept}, and {outcome} are shown'
        assert f'"{name}"' in outcome
        assert not re.search(f'{MINE}|{THEIRS}', outcome)


@pytest.mark.skipif(OLD, reason='SQLAlchemy 2.0 has no such method and gives the value to the element alone')
@pytest.mark.parametrize('given', ['select', 'text', 'unshown'])
def test_a_value_by_params_is_refused_where_sqlalchemy_does_not_tell_of_it(
    db: Databases, monkeypatch: pytest.MonkeyPatch, given: str
):
    """PRD-F31: a later SQLAlchemy may give the private method by which the library sees each `.params()` another name.
    Catches `THEIRS` shown for `MINE` then, without an error, and a limit without a `.params()` refused."""
    name = '_add_to_params'
    monkeypatch.setattr(SQLCompiler, '_renamed', getattr(SQLCompiler, name), raising=False)
    monkeypatch.delattr(SQLCompiler, name)
    for method in filter(isfunction, vars(SQLCompiler).copy().values()):
        called = tuple('_renamed' if each == name else each for each in method.__code__.co_names)
        monkeypatch.setattr(method, '__code__', method.__code__.replace(co_names=called))
    theirs = {'who': THEIRS}
    limits = {'select': _gives(theirs), 'text': _gives_in_text(theirs), 'unshown': Unshown(_gives(theirs))}
    mine = people.c.tenant == bindparam('who', MINE)
    assert _shown_or_refused(db, (people, {'base_filter': mine}, people.c.id > 0)) == OWN
    outcome = _shown_or_refused(db, (people, {'base_filter': mine}, limits[given]))
    assert 'this version of SQLAlchemy does not tell' in str(outcome)


class TwoTexts(ColumnElement[bool]):
    """A construct of the app's own that writes two conditions by the compiler's own method."""

    type = Boolean()
    inherit_cache = True
    _traverse_internals: ClassVar[Any] = [
        ('first', InternalTraversal.dp_clauseelement),
        ('second', InternalTraversal.dp_clauseelement),
    ]

    def __init__(self, first: Any, second: Any) -> None:
        self.first = first
        self.second = second

    def get_children(self, **_kw: Any) -> Any:
        return ()


@compiles(TwoTexts)
def _two_texts(element: TwoTexts, compiler: Any, **kw: Any) -> str:
    return f'({compiler.visit_textclause(element.first, **kw)} AND {compiler.visit_textclause(element.second, **kw)})'


@pytest.mark.skipif(OLD, reason='SQLAlchemy 2.0 gives the value to the element alone')
def test_a_value_by_params_counts_for_its_own_part_of_a_construct_alone(db: Databases):
    """PRD-F31: one name in two parts of a construct, of which one has a `.params()`. Catches that value taken for the
    other part's too, and the limit answered with it."""
    limit = TwoTexts(text('people.id >= :low').params(low=2), text('people.id >= :low').bindparams(low=3))
    with pytest.raises(SchemaError, match='"low"'):
        table_of(people).fetch_sync(request('id'), db.session, scope=limit)


def test_a_value_by_params_for_a_name_sqlalchemy_made_is_refused_at_its_own_place(db: Databases):
    """PRD-F31: `tenant_1` is the first value of the statement, `tenant_2` the next. Catches a limit that means `THEIRS`
    alone, by its own `.params()`, and beside another limit the value written in it."""
    own = people.c.id.in_(select(Person.id).where(Person.tenant == MINE).params(tenant_1=THEIRS))
    for base in (None, people.c.tenant == THEIRS):
        outcome = _shown_or_refused(db, (people, {'base_filter': base}, own))
        assert outcome == (OWN if base is None else []) if OLD else '"tenant_1"' in outcome


def test_a_value_by_params_of_a_mapped_column_takes_no_place_in_a_statement_written_anew(db: Databases):
    """PRD-F31: SQLAlchemy keeps no value of a mapped class's own `select()` with a statement, and sends it where the
    statement is written anew, as for a value that a function gives. Catches `THEIRS` shown for `MINE`."""

    class Counted:
        tenant: Any = None

    given = select(func.count(profiles.c.word)).where(profiles.c.person_id == people.c.id).params(tenant_1=THEIRS)
    mapped = registry()
    mapped.map_imperatively(Counted, people, properties={'words': column_property(given.scalar_subquery())})
    source = select(Counted).subquery('mine')
    for base in (None, source.c.id > bindparam('least', callable_=lambda: 0, unique=True)):
        outcome = _shown_or_refused(db, (source, {'base_filter': base}, source.c.tenant == MINE))
        assert outcome == OWN or (not OLD and '"tenant_1"' in str(outcome))
    mapped.dispose()


def test_a_name_sqlalchemy_made_is_refused_beside_a_construct_it_keeps_no_statement_of(db: Databases):
    """PRD-F31: SQLAlchemy has no cache key for such a statement, whose values stand in what is written alone. Catches
    `THEIRS` shown for `MINE` where the app gave no value a name."""
    limit = and_(people.c.tenant == MINE, Unshown(_gives({'tenant_1': THEIRS})))
    outcome = _shown_or_refused(db, (people, {}, limit))
    assert outcome == OWN if OLD else '"tenant_1"' in str(outcome)


@pytest.mark.parametrize(('name', 'other'), [('param_1', 1), ('param_2', 1), ('dtb_value_1', 1)])
def test_a_value_by_params_takes_no_place_of_the_librarys_own(db: Databases, name: str, other: int):
    """PRD-F31: SQLAlchemy names the size and the start of a page `param_1` and `param_2`, and the library a searched
    value `dtb_value`. Catches a page cut short or moved, and the rows of another search."""
    asked = request('id', length=3, column_search={'id': {'value': '2'}})
    given = _shown_or_refused(db, (people, {}, _gives({name: other})), asked)
    assert given == [2] if OLD else f'"{name}"' in given


def _by_join(name: str, user: int) -> Any:
    """The people of ``user``, by the condition of a relationship's join, which SQLAlchemy keeps as the app wrote it."""
    return people.c.id.in_(select(Person.id).join(Person.profile.and_(Profile.user == bindparam(name, user))))


def _by_joined_class(name: str, user: int) -> Any:
    theirs = aliased(Profile, select(Profile).where(Profile.user == bindparam(name, user)).subquery())
    return people.c.id.in_(select(Person.id).join(theirs, theirs.person_id == Person.id))


def _by_read_class(name: str, user: int) -> Any:
    theirs = aliased(Profile, select(Profile).where(Profile.user == bindparam(name, user)).subquery())
    return people.c.id.in_(select(theirs.person_id))


_KEPT = [_by_join, _by_joined_class, _by_read_class]


@pytest.mark.parametrize('scope', _KEPT)
@pytest.mark.parametrize('base', _KEPT)
def test_a_name_sqlalchemy_keeps_in_two_limits_shows_no_row_past_either(db: Databases, base: Any, scope: Any):
    """PRD-F31: the value of a relationship's join, or of an `aliased()` class over a subquery, keeps its name in the
    statement, and SQLAlchemy sends one value for a name: the scope's user saw their rows past the base filter. Catches
    that; two names, or one user in both, are answered."""
    limited = table_of(people, base_filter=base('who', USER))
    try:
        assert ids(limited.fetch_sync(request('id'), db.session, scope=scope('who', ANOTHER))) == []
    except SchemaError as refused:
        assert 'are named "who"' in str(refused)
    assert ids(limited.fetch_sync(request('id'), db.session, scope=scope('other', ANOTHER))) == []
    assert ids(limited.fetch_sync(request('id'), db.session, scope=scope('who', int(str(USER))))) == [1]


@pytest.mark.parametrize('limit', _KEPT)
def test_a_name_sqlalchemy_keeps_in_a_limit_and_the_source_shows_no_row_past_either(db: Databases, limit: Any):
    """PRD-F31: the same between the source's own `:tenant` and the scope's."""
    source = select(people).where(people.c.tenant == bindparam('who', MINE)).subquery('mine')
    scope = source.c.id.in_(select(limit('who', ANOTHER).right.subquery()))
    try:
        assert ids(table_of(source).fetch_sync(request('id'), db.session, scope=scope)) == [3]
    except SchemaError as refused:
        assert 'are named "who"' in str(refused)


def test_the_lists_of_a_refused_request_stand_under_both_limits_too(db: Databases):
    """PRD-F31, PRD-R8: a request with a mistake still gets its option lists, read by themselves. Catches these read
    with the scope's value in the base filter."""
    table = table_of(people, base_filter=_by_join('who', USER))
    wrong = request('id', 'name', search={'value': '('} | {'regex': True}, searchPanes_options={'viewCount': True})
    with pytest.raises(SchemaError, match='are named "who"'):
        table.fetch_sync(wrong, db.session, scope=_by_join('who', ANOTHER))


@pytest.mark.parametrize('limit', _KEPT)
def test_a_value_by_params_reaches_a_name_sqlalchemy_keeps(db: Databases, limit: Any):
    """PRD-F31: `.params(who=user.id)` around a query whose own value is a default. Catches the default sent, by which
    each user sees the rows of the default's. SQLAlchemy 2.0 itself sends the default for some; these are refused or
    answered as it does."""
    old, table = sqlalchemy.__version__.startswith('2.0.'), table_of(people)
    for user, kept in ((USER, [1]), (ANOTHER, [2, 3, 4])):
        given = people.c.id.in_(limit('who', 0).right.element.params(who=user))
        try:
            shown = ids(table.fetch_sync(request('id'), db.session, scope=given))
        except SchemaError as refused:
            assert old, refused
            assert 'are named "who"' in str(refused)
        else:
            assert shown == kept or (old and shown == [] and limit is _by_join)


def test_a_later_user_is_not_shown_the_first_ones_rows(db: Databases):
    """PRD-F31: `aliased()` over a subquery with the user's id in it, joined in a limit. SQLAlchemy keeps the subquery
    where a copy of the limit does not reach it. Catches a limit that the library copies: the second user was shown the
    rows of the first, without a cache and without a second limit."""
    for table in (table_of(people), table_of(people, total_cache=TotalCache(60))):
        for user, kept in ((USER, [1]), (ANOTHER, [2, 3, 4]), (USER, [1]), (ANOTHER, [2, 3, 4])):
            theirs = aliased(Profile, select(Profile).where(Profile.user == user).subquery())
            scope = people.c.id.in_(select(Person.id).join(theirs, theirs.person_id == Person.id))
            answer = table.fetch_sync(request('id'), db.session, scope=scope, cache_namespace='app')
            assert (ids(answer), answer.recordsTotal) == (kept, len(kept))


def test_a_forgotten_value_of_a_relationships_join_is_refused(db: Databases):
    """PRD-F31: also after a request that had it, whose statement SQLAlchemy kept."""
    either = ':who IS NULL OR user = :who'
    table = table_of(people)
    for _ in range(2):
        given = select(Person.id).join(Person.profile.and_(text(f'({either})').bindparams(who=USER)))
        assert ids(table.fetch_sync(request('id'), db.session, scope=people.c.id.in_(given))) == [1]
        forgotten = select(Person.id).join(Person.profile.and_(text(f'({either})')))
        with pytest.raises(SchemaError, match='names the value "who" and gives none'):
            table.fetch_sync(request('id'), db.session, scope=people.c.id.in_(forgotten))


def test_a_limit_may_read_the_source_again_where_it_holds_a_named_value(db: Databases):
    """PRD-F31: a source that is a `cte()` with a value of the app's own name, read once more in a limit. Catches the
    limit's copy of it, which SQLAlchemy takes for another table of the same name and refuses."""
    source = select(people).where(people.c.id <= bindparam('last', 3)).cte('some')
    again = source.alias('again')
    for limit in (source.c.team_id.in_(select(again.c.team_id).where(again.c.id == 3)), source.c.id > 1):
        kept = db.paired(source, limit)
        assert kept == [2, 3]
        assert ids(table_of(source).fetch_sync(request('id'), db.session, scope=limit)) == kept


def test_two_ctes_of_one_name_are_refused(db: Databases):
    """PRD-F31: a helper that builds a named `cte()` gives the base filter and the scope one each. Catches SQLAlchemy's
    error passed on without what to write, and one user's `WITH` taken for the other's."""

    def seen_by(user: int, name: str | None) -> Any:
        read = select(profiles.c.person_id).where(profiles.c.user == user).cte(name)
        return people.c.id.in_(select(read.c.person_id))

    for _ in range(2):
        for user in (USER, ANOTHER):
            with pytest.raises(SchemaError, match=r"same name: 'seen'.*Give each cte\(\) a name"):
                table_of(people, base_filter=seen_by(USER, 'seen')).fetch_sync(
                    request('id'), db.session, scope=seen_by(user, 'seen')
                )
            table = table_of(people, base_filter=seen_by(USER, None))
            shown = ids(table.fetch_sync(request('id'), db.session, scope=seen_by(user, None)))
            assert shown == ([1] if user == USER else [])


def test_an_orm_option_in_a_limits_subquery_is_ignored_as_sqlalchemy_does(db: Databases):
    """PRD-F31: catches an error that names nothing."""
    read = select(Person.id).where(Person.id < 3).options(with_loader_criteria(Person, Person.id == 1))
    limit = people.c.id.in_(read)
    assert ids(table_of(people).fetch_sync(request('id'), db.session, scope=limit)) == db.paired(people, limit)


def test_a_name_that_an_unused_orm_option_gives_another_value_is_refused(db: Databases):
    """PRD-F31: SQLAlchemy sends one value for a name, also where the other stands in an option for a class that the
    statement does not read, and so in none of its SQL. Catches the row of the other value shown."""
    unused = with_loader_criteria(Profile, Profile.user == bindparam('who', 2))
    source = select(Person).where(Person.id == bindparam('who', 1)).options(unused).subquery('mine')
    with pytest.raises(SchemaError, match='Two values of the limits and the source are named "who"'):
        table_of(source).fetch_sync(request('id'), db.session)


def test_one_value_without_a_type_beside_two_enums_is_answered(db: Databases):
    """PRD-F31: SQLAlchemy sends one `literal()` to each column by that column's type. Catches it refused, as a name with
    two values is."""

    class State(enum.Enum):
        OPEN = 'o'
        SHUT = 's'

    by_value = Enum(State, values_callable=lambda kind: [each.value for each in kind])
    held = Table('dtb_test_tags', MetaData(), SQLColumn('id', Integer, primary_key=True),
                 SQLColumn('n', Enum(State)), SQLColumn('o', by_value))  # fmt: skip
    held.create(db.session.connection())
    rows = (State.OPEN, State.SHUT), (State.SHUT, State.OPEN), (State.SHUT, State.SHUT)
    db.session.execute(held.insert(), [{'id': key, 'n': n, 'o': o} for key, (n, o) in enumerate(rows, 1)])
    opened = literal(State.OPEN, NullType())
    limit = and_(or_(held.c.n == opened, held.c.o == opened), held.c.id >= bindparam('low', 2))
    answer = SQLTable(held, [Column('id')]).fetch_sync(request('id'), db.session, scope=limit)
    assert ids(answer) == list(db.session.scalars(select(held.c.id).where(limit))) == [2]


@pytest.mark.parametrize('place', ['source', 'scope', 'base_filter'])
def test_an_orm_option_beside_a_value_by_params_is_answered(db: Databases, place: str):
    """PRD-F31: a `select()` with `with_loader_criteria()` and a `.params()`, which works with SQLAlchemy alone. Catches
    a reading of the values that fails on the option, and the first user's value sent for the second."""
    for key in (1, 2, 1):
        # the option last: SQLAlchemy 2.0 itself fails on a `.params()` behind it
        given = select(Person).where(Person.id == bindparam('who')).params(who=key)
        given = given.options(with_loader_criteria(Profile, Profile.user > 0))
        if place == 'source':
            table, scope = table_of(given.subquery('mine')), None
        else:
            limit = people.c.id.in_(given.with_only_columns(Person.id))
            table = table_of(people, base_filter=limit if place == 'base_filter' else None)
            scope = limit if place == 'scope' else None
        assert ids(table.fetch_sync(request('id'), db.session, scope=scope)) == [key]


class Folded(String):
    """What a type of the app's is on a database: it writes its values as `lower(...)`."""

    def bind_expression(self, bindvalue: Any) -> Any:
        return func.lower(bindvalue, type_=self)


class Name(TypeDecorator[str]):
    impl = String
    cache_ok = True

    def load_dialect_impl(self, dialect: Any) -> Any:
        return Folded()


def test_a_fetch_changes_no_type_of_the_apps(db: Databases):
    """PRD-F31: SQLAlchemy keeps what a type answers. Catches the library asking the type of a column before SQLAlchemy
    does: the values then go without their SQL, a limit by `!=` shows the row it hides, and so do the app's own
    statements ever after."""
    names = Table('people', MetaData(), SQLColumn('id', Integer, primary_key=True), SQLColumn('name', Name()))

    def limit() -> Any:
        return func.lower(names.c.name, type_=names.c.name.type) != 'ANN'

    table = SQLTable(names, [Column('id'), Column('name', options=True)], total_cache=TotalCache(60))
    shown = table.fetch_sync(request('id', 'name'), db.session, scope=limit(), cache_namespace='app')
    assert ids(shown) == list(db.session.scalars(select(names.c.id).where(limit()))) == [2, 3, 4]


def _read_beside_notes(user: int, *more: Any, turned: bool = False) -> tuple[SQLTable, Any]:
    """The people the ``user`` has a profile of, by one limit that joins the profiles and one that reads them; a query
    text is looked for in a person's notes, which the library joins, and in the profile's note."""
    joins, reads = profiles.c.person_id == people.c.id, and_(profiles.c.user == user, *more)
    base, scope = (and_(joins, *more), and_(joins, reads)) if turned else (joins, reads)
    found = words_search(
        lambda words: (or_(notes.c.body.contains(words), profiles.c.word.contains(words)), func.length(notes.c.body))
    )
    return table_of(people, base_filter=base, full_text_search=found, child_text=ChildText(notes, 'person_id')), scope


@pytest.mark.parametrize('turned', [False, True], ids=['joined-by-the-base-filter', 'by-the-scope'])
def test_a_table_one_limit_joins_is_read_under_the_other_beside_child_texts(db: Databases, turned: bool):
    """PRD-F31, PRD-F50: one limit joins the profiles and the other reads them, while the library joins the notes and the
    query text's match reads both. Limits that only compare columns are answered as SQLAlchemy alone does; with a
    subquery or SQL text in one, they are refused. Catches a joined row read outside the limit that hides it, so that
    `recordsFiltered` tells whether a hidden one has the word, and advice that does not work."""
    for user in (USER, ANOTHER):
        table, scope = _read_beside_notes(user, people.c.tenant == MINE, turned=turned)
        answer = table.fetch_sync(request('id'), db.session, scope=scope, query_text='kiwi')
        matched = and_(
            notes.c.person_id == people.c.id, or_(notes.c.body.contains('kiwi'), profiles.c.word.contains('kiwi'))
        )
        joined = select(people.c.id).distinct().where(profiles.c.person_id == people.c.id, scope)
        assert ids(answer) == sorted(db.session.scalars(joined.where(matched)))
        assert answer.recordsTotal == len(list(db.session.scalars(joined)))
        for more in (text(f'people.tenant = {MINE}'), people.c.id.in_(select(notes.c.person_id))):
            table, scope = _read_beside_notes(user, more, turned=turned)
            with pytest.raises(SchemaError, match='A limit joins profiles to the source'):
                table.fetch_sync(request('id'), db.session, scope=scope, query_text='kiwi')
            assert table.fetch_sync(request('id'), db.session, scope=scope).recordsTotal > 0
        both = and_(teams.c.id == people.c.team_id, text(f'people.tenant = {MINE}'))
        table, scope = _read_beside_notes(user, both, turned=turned)
        with pytest.raises(SchemaError, match='A limit joins profiles, teams to the source'):
            table.fetch_sync(request('id'), db.session, scope=scope, query_text='kiwi')


def test_a_lateral_that_a_limit_joins_is_refused_beside_child_texts(db: Databases):
    """PRD-F31, PRD-F50: a `lateral()` may read the note that the library joins, as a subquery may. Catches it answered as a
    table that a limit only compares."""
    first = select(profiles.c.word).where(profiles.c.person_id == people.c.id).limit(1).lateral('first')
    found = words_search(lambda words: (notes.c.body.contains(words), func.length(notes.c.body)))
    table = table_of(people, full_text_search=found, child_text=ChildText(notes, 'person_id'))
    with pytest.raises(SchemaError, match='A limit joins first to the source'):
        table.fetch_sync(request('id'), db.session, scope=first.c.word == people.c.name, query_text='kiwi')


@pytest.mark.parametrize('sql', ['tenant = 1) OR (active', "name = ')' AND id = 1) OR (id = 2", '1 = 1) -- ('])
def test_sql_text_that_closes_the_librarys_parenthesis_is_refused(db: Databases, sql: str):
    """PRD-F31: the limits stand in parentheses, so such a text, an error of the database when it stood alone, would
    show rows past the other limit. Catches it answered, and a right text with a parenthesis in a quote or a comment
    refused."""
    with pytest.raises(SchemaError, match='closes a parenthesis it does not open'):
        table_of(people, base_filter=text(sql))
    table = table_of(people, base_filter=people.c.id < 3)
    with pytest.raises(SchemaError, match='closes a parenthesis it does not open'):
        table.fetch_sync(request('id'), db.session, scope=text(sql))
    for right in ("(name <> ')' AND (id = 1))", 'id = 1 /* :) */', "name <> 'it''s )' AND id = 1"):
        assert ids(table.fetch_sync(request('id'), db.session, scope=text(right))) == [1]


type Heard = list[tuple[Any, bool]]


def _asking(asked: Heard, written: type[String]) -> type[TypeDecorator[str]]:
    """A type of the app's that is another on another database or version, and tells ``asked`` for which it was."""

    class Told(TypeDecorator[str]):
        impl = String
        cache_ok = True

        def load_dialect_impl(self, dialect: Any) -> Any:
            asked.append((dialect, dialect.server_version_info is not None))
            if dialect.name != 'sqlite':
                raise NotImplementedError(dialect.name)
            return written() if (dialect.server_version_info or (0,)) >= (3, 0) else String()

    return Told


@pytest.mark.parametrize('entry', ['fetch_sync', 'fetch'])
@pytest.mark.parametrize('on', ['session', 'connection'])
@pytest.mark.parametrize('kind', ['a column', 'text', 'text in the base filter', 'the key'])
async def test_a_type_of_the_apps_is_asked_for_the_connected_database_alone(
    tmp_path: Path, entry: str, on: str, kind: str
):
    """PRD-F31: SQLAlchemy keeps for good what a type answers for a dialect, and one that is not connected knows no
    version. On an engine nobody has used, a type of the app's is asked for the request's own database alone, once it is
    connected. Catches the limit written before that or for no database: a request then shows the row its limit
    hides, as do the app's own statements ever after, or raises the type's error."""
    asked: Heard = []
    kept = _asking(asked, String if kind == 'the key' else Folded)  # a key of the app's own SQL is refused
    names = Table('people', MetaData(), SQLColumn('id', Integer, primary_key=True), SQLColumn('name', kept()))
    if kind == 'the key':
        names = Table('people', MetaData(), SQLColumn('id', Integer), SQLColumn('name', kept(), primary_key=True))
    path = tmp_path / 'fresh.db'
    with create_engine(f'sqlite:///{path}').begin() as connection:
        connection.exec_driver_sql('CREATE TABLE people (id INTEGER, name TEXT)')
        connection.exec_driver_sql("INSERT INTO people VALUES (1, 'ann'), (2, 'bob')")
    asked.clear()
    given = text('people.name <> :n').bindparams(bindparam('n', 'ANN', type_=kept()))
    limit = given if kind.startswith('text') else names.c.name != ('ann' if kind == 'the key' else 'ANN')
    options: dict[str, Any] = {'base_filter': limit} if kind == 'text in the base filter' else {}
    table = SQLTable(names, [Column('id'), Column('name', options=True)], total_cache=TotalCache(60), **options)
    beside: dict[str, Any] = {'ranked': ['bob', 'ann']} if kind == 'the key' else {}
    beside['cache_namespace'] = 'app'
    if not options:
        beside['scope'] = limit
    if entry == 'fetch_sync':
        engine = create_engine(f'sqlite:///{path}')
        with Session(engine) if on == 'session' else engine.connect() as source:
            shown = table.fetch_sync(request('id', 'name'), source, **beside)
            own = source.execute(select(names.c.id).where(limit)).scalars().all()
        dialect = engine.dialect
    else:
        async_engine = create_async_engine(f'sqlite+aiosqlite:///{path}')
        async with AsyncSession(async_engine) if on == 'session' else async_engine.connect() as source:
            shown = await table.fetch(request('id', 'name'), source, **beside)
            own = (await source.execute(select(names.c.id).where(limit))).scalars().all()
        dialect = async_engine.dialect
        await async_engine.dispose()
    assert asked
    assert all(one is dialect and connected for one, connected in asked)
    assert ids(shown) == list(own) == [2]


#: A row and its two pages, each with a text and a vector
readers = Table(
    'readers',
    MetaData(),
    SQLColumn('id', Integer, primary_key=True),
    SQLColumn('name', String(20)),
    SQLColumn('mail', String(20)),
)
pages = Table(
    'pages',
    readers.metadata,
    SQLColumn('id', Integer, primary_key=True),
    SQLColumn('reader_id', Integer),
    SQLColumn('body', String(20)),
    SQLColumn('embedding', LargeBinary),
)


@pytest.fixture
def paged(sqlite_vec: VecEngines) -> VecEngines:
    with sqlite_vec.engine.begin() as connection:
        readers.metadata.create_all(connection)
        connection.execute(readers.insert(), [{'id': n, 'name': 'ann', 'mail': 'a'} for n in (1, 2)])
        rows = [
            {'id': n, 'reader_id': 1 + n % 2, 'body': f'kiwi {n}', 'embedding': struct.pack('<3f', n, 1, 0)}
            for n in range(1, 5)
        ]
        connection.execute(pages.insert(), rows)
    return sqlite_vec


def _named(value: int) -> Any:
    return bindparam('lvl', value, type_=Integer)


#: Each place of a table where an app writes SQL, by what it is given: a condition that holds for every row
WRITTEN: dict[str, Callable[[Any], dict[str, Any]]] = {
    'the source': lambda held: {'source': held},
    'the base filter': lambda held: {'base_filter': held},
    'the scope': lambda held: {'scope': held},
    'the child table of the vectors': lambda held: {'vectors': select(pages).where(held).subquery('pages')},
    'the child table of the texts': lambda held: {'texts': select(pages).where(held).subquery('pages')},
    'the match': lambda held: {'match': held},
    'the score': lambda held: {'score': case((held, 1), else_=0)},
    'the type of a shown column': lambda held: {'shown': held},
    'the type of a searched value': lambda held: {'searched': held},
}
#: Of the places below, each stands in one statement of the library, with the source and the limits alone
_TOGETHER = [
    {'the match', 'the score', 'the child table of the texts'},
    {'the type of a shown column', 'the type of a searched value'},
]
_LIMITS = {'the source', 'the base filter', 'the scope'}
#: The two child tables, which the check of the limits reads together
_CHILDREN = {'the child table of the vectors', 'the child table of the texts'}


def _meet(one: str, other: str) -> bool:
    pair = {one, other}
    return len(pair) == 2 and (bool(pair & _LIMITS) or any(pair <= each for each in (*_TOGETHER, _CHILDREN)))


class Sealed(String):
    """What a database compares by SQL with a value of its own, as a key that opens it."""

    def __init__(self, held: Any) -> None:
        super().__init__(20)
        self.held = held

    def bind_expression(self, bindvalue: Any) -> Any:
        return case((self.held, bindvalue), else_=None)


class Opened(String):
    """What a database reads so."""

    def __init__(self, held: Any) -> None:
        super().__init__(20)
        self.held = held

    def column_expression(self, colexpr: Any) -> Any:
        return case((self.held, colexpr), else_=None)


#: A table that a limit joins to the readers
typed_people = Table('typed_people', MetaData(), SQLColumn('id', Integer, primary_key=True))


def _written(places: dict[str, Any]) -> tuple[SQLTable, dict[str, Any]]:
    given = {name: value for place, held in places.items() for name, value in WRITTEN[place](held).items()}
    typed = Table('readers', MetaData(), SQLColumn('id', Integer, primary_key=True),
                  SQLColumn('name', Opened(given['shown']) if 'shown' in given else String(20)), SQLColumn('mail', Sealed(given['searched']) if 'searched' in given else String(20)))  # fmt: skip
    source = select(typed).where(given['source']).subquery('readers') if 'source' in given else typed
    texts, vectors = given.get('texts', pages), given.get('vectors', pages)
    table = SQLTable(
        source,
        [Column('id'), Column('name'), Column('mail', fold_case=False)],
        unique_key='id',
        base_filter=given.get('base_filter'),
        full_text_search=words_search(
            lambda words: (
                and_(texts.c.body.contains(words), given.get('match', true())),
                given.get('score', texts.c.id),
            )
        ),
        child_text=ChildText(texts, 'reader_id'),
        vector_search=VectorSearch('embedding', 3),
        child_vectors=ChildVectors(vectors, 'reader_id'),
    )
    return table, {'scope': given.get('scope'), 'query_text': 'kiwi', **nearest([1.0, 0.0, 0.0])}


#: A search that compares a value of the column's own type
_BY_MAIL = request('id', 'name', 'mail', searchBuilder={'logic': 'AND', 'criteria': [
    {'condition': '=', 'origData': 'mail', 'type': 'string', 'value1': 'a', 'value': ['a']}]})  # fmt: skip


@pytest.mark.parametrize('one', WRITTEN)
@pytest.mark.parametrize('other', WRITTEN)
def test_a_name_in_any_two_places_of_a_table_stands_for_one_value(paged: VecEngines, one: str, other: str):
    """PRD-F31: SQLAlchemy sends one value for a name of a statement, wherever the app wrote it. Catches a place that the
    check leaves out, as the child table of a query vector was: the scope's value then chose the chunks, and hidden
    ones were shown; and one value under one name refused."""
    with Session(paged.engine) as session:
        table, given = _written({place: _named(0) < 1 for place in (one, other)})
        assert ids(table.fetch_sync(_BY_MAIL, session, **given)) == [1, 2]
        assert any(0 in values for _, values, _ in paged.sent)
        for unlike in (-1, False):  # False is equal to 0, and another value
            table, given = _written({one: _named(0) < 1, other: _named(unlike) < 1})
            if _meet(one, other):
                with pytest.raises(SchemaError, match='are named "lvl"'):
                    table.fetch_sync(_BY_MAIL, session, **given)


def test_a_value_of_a_callable_in_a_joined_subquery_is_asked_for(paged: VecEngines):
    """PRD-F31, PRD-C15: SQLAlchemy shows a limit's column and not the subquery it is of. Catches the function in it
    unseen: NULL is sent where the same limit came with a plain value before, and one user's total kept for the next."""
    table = SQLTable(readers, [Column('id')], total_cache=TotalCache(60))
    asks = [1]
    with Session(paged.engine) as session:
        for value in (_named(1), bindparam('lvl', callable_=lambda: asks[0], type_=Integer)):
            read = select(pages.c.reader_id).where(or_(value.is_(None), pages.c.id == value)).subquery()
            for asks[0], kept in ((1, [2]), (2, [1])) if value.callable else ((1, [2]),):
                answer = table.fetch_sync(
                    request('id'), session, scope=read.c.reader_id == readers.c.id, cache_namespace='app'
                )
                assert (ids(answer), answer.recordsTotal) == (kept, 1)


def test_a_search_beside_a_table_that_a_limit_joins_is_answered(paged: VecEngines):
    """PRD-F31, PRD-D26: catches what the library writes for a search of the user's taken for a construct of the app's,
    so that a right limit is refused once somebody types."""
    table, given = _written({})
    given['scope'] = and_(typed_people.c.id == table._source.c.id, typed_people.c.id > 0)  # pyright: ignore[reportPrivateUsage]
    with Session(paged.engine) as session:
        typed_people.create(session.connection(), checkfirst=True)
        session.execute(typed_people.insert(), [{'id': 1}])
        searches: list[dict[str, Any]] = [{'search': {'value': 'an'}}, {'column_search': {'id': {'value': '1'}}}]
        for search in searches:
            answer = table.fetch_sync(request('id', 'name', 'mail', **search), session, **given)
            assert (ids(answer), answer.recordsTotal) == ([1], 1)


def test_one_value_that_two_types_send_in_two_ways_is_refused(db: Databases):
    """PRD-F31: a day and a time by one name. SQLAlchemy sends the value as the last one's type writes it, and SQLite
    compares texts. Catches rows of the day after, and one name for one value refused where both types send it alike."""
    now = bindparam('now', datetime(2026, 12, 24, 12), type_=DateTime())
    day = bindparam('now', datetime(2026, 12, 24, 12), type_=Date())
    made = func.coalesce('2026-12-24', people.c.name)
    with pytest.raises(SchemaError, match='columns of two types'):
        table_of(people, base_filter=made <= day).fetch_sync(request('id'), db.session, scope=made <= now)
    chosen = bindparam('now', 'Ann', type_=SQLEnum('ann', 'bob', validate_strings=True))
    with pytest.raises(SchemaError, match='columns of two types'):
        limit = people.c.name == bindparam('now', 'Ann', type_=String())
        table_of(people, base_filter=people.c.name == chosen).fetch_sync(request('id'), db.session, scope=limit)
    alike = (
        people.c.id < bindparam('most', 3, type_=Integer),
        people.c.tenant < bindparam('most', 3, type_=BigInteger),
    )
    table = table_of(people, base_filter=alike[0])
    assert ids(table.fetch_sync(request('id'), db.session, scope=alike[1])) == db.paired(people, *alike)


def test_two_columns_whose_names_the_driver_takes_for_one(db: Databases):
    """PRD-F31: SQLAlchemy 2.0 writes the values of `org.id` and `org_id` by one name, and so sends the user's search for
    the limit. Catches another organisation's row shown; a refusal is right, as is SQLAlchemy 2.1's answer."""
    owned = Table('owned', MetaData(), SQLColumn('id', Integer, primary_key=True), SQLColumn('org.id', Integer),
                  SQLColumn('org_id', Integer))  # fmt: skip
    owned.create(db.session.connection())
    db.session.execute(text('INSERT INTO owned VALUES (1, 1, 1), (2, 2, 2), (3, 1, 2)'))
    table = SQLTable(owned, [Column('id'), Column('org_id')], total_cache=TotalCache(60))
    for org, kept in ((1, [3]), (2, [2])):
        search = request('id', 'org_id', column_search={'org_id': {'value': '2'}})
        try:
            answer = table.fetch_sync(search, db.session, scope=owned.c['org.id'] == org, cache_namespace='app')
        except SchemaError as refused:
            assert 'both sent as' in str(refused)
        else:
            assert ids(answer) == kept


@pytest.mark.parametrize('named', [False, True])
def test_two_limits_whose_names_the_driver_takes_for_one(db: Databases, named: bool):
    """PRD-F31: the same with two limits, whose names SQLAlchemy or the app gives, and no value of the library's.
    Catches one limit's value sent for the other's: the row of another organisation, 2, or of another team, 3."""
    owned = Table('owned', MetaData(), SQLColumn('id', Integer, primary_key=True), SQLColumn('org.id', Integer),
                  SQLColumn('org_id', Integer))  # fmt: skip
    owned.create(db.session.connection())
    db.session.execute(text('INSERT INTO owned VALUES (1, 1, 2), (2, 2, 2), (3, 1, 1), (4, 2, 1)'))
    values = (bindparam('org.id', 1), bindparam('org_id', 2)) if named else (1, 2)
    table = SQLTable(owned, [Column('id')], total_cache=TotalCache(60), base_filter=owned.c['org.id'] == values[0])
    try:
        answer = table.fetch_sync(request('id'), db.session, scope=owned.c.org_id == values[1], cache_namespace='app')
    except SchemaError as refused:
        assert 'both sent as' in str(refused)
    else:
        assert ids(answer) == [1]


def test_a_list_and_a_value_whose_names_the_driver_takes_for_one(db: Databases):
    """PRD-F31: SQLAlchemy 2.0 names the values of a list of `org.id` `org_id_1_1`, and that of a column `org_id_1` the
    same, also inside one limit. Catches the row of another tenant shown, 3 for 1, and Python's own error."""
    owned = Table('owned', MetaData(), SQLColumn('id', Integer, primary_key=True), SQLColumn('org.id', Integer),
                  SQLColumn('org_id_1', Integer), SQLColumn('org.id_1', Integer))  # fmt: skip
    owned.create(db.session.connection())
    db.session.execute(text('INSERT INTO owned VALUES (1, 3, 1, 1), (2, 2, 1, 1), (3, 3, 3, 3), (4, 1, 2, 2)'))
    of = owned.c
    listed = of['org.id'].in_([3])
    for one, other, kept in (
        (listed, of.org_id_1 == 1, [1]),
        (listed, of['org.id_1'] == 1, [1]),
        (of['org.id'].in_([3, 2]), of['org.id_1'].in_([1]), [1, 2]),
        (listed, of.org_id_1.in_([1]), [1]),
    ):
        table = SQLTable(owned, [Column('id')], base_filter=one, total_cache=TotalCache(60))
        for asked, scope in ((table, other), (SQLTable(owned, [Column('id')]), and_(one, other))):
            try:
                answer = asked.fetch_sync(request('id'), db.session, scope=scope, cache_namespace='app')
            except SchemaError as refused:
                assert 'both sent as' in str(refused)
            else:
                assert ids(answer) == kept


def test_a_name_that_sqlalchemy_gives_too_is_refused_in_a_subquery(db: Databases):
    """PRD-F31: SQLAlchemy cannot write a subquery with a value named as it names one itself. Catches its CompileError,
    which says nothing of the limit, beside a second limit."""
    both = select(profiles.c.person_id).where(profiles.c.user == 1, profiles.c.group_id == bindparam('user_1', 1))
    for base in (None, people.c.id > 0):
        with pytest.raises(SchemaError, match=r'Give each bindparam\(\) a name of its own'):
            table_of(people, base_filter=base).fetch_sync(request('id'), db.session, scope=people.c.id.in_(both))


#: Two columns, the second named as SQLAlchemy names a value of the first
numbered = Table(
    'numbered', MetaData(), SQLColumn('id', Integer, primary_key=True), SQLColumn('team', String(20)),
    SQLColumn('team_1', String(20)),
)  # fmt: skip


@pytest.fixture
def teams_of_two(db: Databases) -> Session:
    numbered.create(db.session.connection())
    rows = [{'id': n, 'team': 'red' if n % 2 else 'blue', 'team_1': 'red' if n < 3 else 'blue'} for n in range(1, 5)]
    db.session.execute(numbered.insert(), rows)
    return db.session


@pytest.mark.parametrize(
    'chosen',
    [
        {'searchPanes': {'team': {'0': 'red', '1': 'green'}}},
        {'searchBuilder': {'logic': 'AND', 'criteria': [
            {'condition': condition, 'origData': 'team', 'type': 'string', 'value1': 'red', 'value': ['red']}
            for condition in ('=', '!null')]}},
        {'flags': {'team': {'columnControl': {'list': {'0': 'red', '1': 'green'}}}}},
    ],
    ids=['a pane', 'a tree', 'a list of ColumnControl'],
)  # fmt: skip
def test_what_a_user_chooses_takes_no_value_of_a_limit(teams_of_two: Session, chosen: dict[str, Any]):
    """PRD-F31: SQLAlchemy before 2.0.56 and before 2.1.6 names the values of a list of `team` as the value of `team_1`,
    and sends one of them for both. Catches the rows of the team that the user chose shown in place of their own, by a
    request alone; and the choice refused, as no limit is at fault."""
    table = SQLTable(numbered, [Column('id'), Column('team', fold_case=False), Column('team_1')])
    for limit in (numbered.c.team_1 == 'blue', numbered.c.team_1.in_(['blue', 'none'])):
        answer = table.fetch_sync(request('id', 'team', 'team_1', **chosen), teams_of_two, scope=limit)
        assert (ids(answer), answer.recordsTotal) == ([3], 2)


#: Names by which SQLAlchemy may call a value of another of them, and as many that have nothing in common
COLLIDING, APART = ('a', 'a_1', 'a_1_1', 'a_1_2', 'a_2'), ('one', 'two', 'three', 'four', 'five')


def _criteria(name: str, *conditions: tuple[str, list[str]]) -> dict[str, Any]:
    criteria = [
        {'condition': condition, 'origData': name, 'type': 'string', 'value': values,
         **{f'value{place}': value for place, value in enumerate(values, 1)}}
        for condition, values in conditions
    ]  # fmt: skip
    return {'searchBuilder': {'logic': 'OR', 'criteria': criteria}}


#: What a user can ask of a column, by its name
ASKED_OF: dict[str, Callable[[str], dict[str, Any]]] = {
    'a search of the column': lambda name: {'column_search': {name: {'value': 'x'}}},
    'a list of the column': lambda name: {'column_search': {name: {'multi_values': ['x', 'z']}}},
    'a pane': lambda name: {'searchPanes': {name: {'0': 'x', '1': 'z', '2': 'v'}}, 'searchPanes_options': {'cascade': True, 'viewTotal': True}},
    'a tree': lambda name: _criteria(name, ('=', ['x']), ('contains', ['x']), ('starts', ['z'])),
    'a list of ColumnControl': lambda name: {'flags': {name: {'columnControl': {'list': {'0': 'x', '1': 'z'}}}}},
    'a word everywhere': lambda _name: {'search': {'value': 'x'}},
    'an order': lambda name: {'order': [{'column': 1 + [*COLLIDING, *APART].index(name) % 5, 'dir': 'desc'}], 'length': 7},
}  # fmt: skip


def _five_columns(session: Session, names: tuple[str, ...]) -> Table:
    table = Table(
        f'of_{names[0]}',
        MetaData(),
        SQLColumn('id', Integer, primary_key=True),
        *(SQLColumn(name, String(3)) for name in names),
    )
    table.create(session.connection())
    rows = [dict(zip(names, values, strict=True)) for values in product('xy', 'xz', 'xy', 'zx', 'xy')]
    session.execute(table.insert(), rows)
    return table


@pytest.mark.parametrize('asked', ASKED_OF)
@pytest.mark.parametrize('listed', [False, True], ids=['limit by a value', 'limit by a list'])
def test_columns_whose_names_collide_are_answered_as_columns_whose_names_do_not(
    db: Databases, asked: str, listed: bool
):
    """PRD-F31: each pair of `a`, `a_1`, `a_1_1` and the like, the limit on the one and what the user asks on the other,
    answered as over columns with names of their own. Catches a value sent for another, whatever SQLAlchemy names
    them (before 2.0.56 and 2.1.6 those of a list as others), and a request of a user refused for it."""
    tables = [_five_columns(db.session, names) for names in (COLLIDING, APART)]
    for limited, chosen in product(range(5), repeat=2):
        answers = []
        for names, source in zip((COLLIDING, APART), tables, strict=True):
            column = source.c[names[limited]]
            limit = column.in_(['x', 'v', 'w']) if listed else column == 'x'
            shown = [Column('id'), *(Column(name, options=True, fold_case=False) for name in names)]
            table = SQLTable(source, shown, total_cache=TotalCache(60), options_cache=OptionsCache(60))
            params = request('id', *names, **ASKED_OF[asked](names[chosen]))
            answer = table.fetch_sync(params, db.session, scope=limit, cache_namespace='app')
            assert answer.error is None
            assert {row[names[limited]] for row in answer.data} <= {'x'}
            told = repr(
                (ids(answer), answer.recordsTotal, answer.recordsFiltered, answer.searchPanes, answer.columnControl)
            )
            answers.append(
                reduce(
                    lambda said, pair: said.replace(f"'{pair[0]}': ", f"'{pair[1]}': "),
                    zip(names, APART, strict=True),
                    told,
                )
            )
        assert answers[0] == answers[1], (COLLIDING[limited], COLLIDING[chosen])


@pytest.mark.parametrize('listed', [False, True], ids=['two values', 'a list'])
def test_two_limits_on_columns_whose_names_collide_are_answered_or_refused(db: Databases, listed: bool):
    """PRD-F31: the same of two limits, whose values the library names for nobody. Catches the wrong rows."""
    colliding, apart = (_five_columns(db.session, names) for names in (COLLIDING, APART))
    for first, second in product(range(5), repeat=2):
        shown = []
        for names, source in ((APART, apart), (COLLIDING, colliding)):
            one, other = source.c[names[first]], source.c[names[second]]
            table = SQLTable(source, [Column('id')], base_filter=one.in_(['x', 'v']) if listed else one == 'x')
            try:
                shown.append(ids(table.fetch_sync(request('id', length=50), db.session, scope=other == 'x')))
            except SchemaError as refused:
                assert 'both sent as' in str(refused)
                assert (names, listed) == (COLLIDING, True)
                shown.append(shown[0])
        assert shown[0] == shown[1], (COLLIDING[first], COLLIDING[second])


def test_a_list_of_one_limit_takes_no_value_of_the_other(teams_of_two: Session):
    """PRD-F31: the same of two limits, and of a name of the app's own. Catches the wrong rows; a refusal is right, as is
    the answer of a SQLAlchemy that names them apart."""
    one = numbered.c.team.in_(['red', 'green'])
    named = numbered.c.team_1.in_(bindparam('mine', ['red', 'blue'], expanding=True))
    for base, scope, kept in (
        (one, numbered.c.team_1 == 'blue', [3]),
        (named, numbered.c.team == bindparam('mine_1', 'blue'), [2, 4]),
        (type_coerce(numbered.c.team, Integer).in_([5, 6]), type_coerce(numbered.c.team_1, Integer).in_([7]), []),
    ):
        try:
            answer = SQLTable(numbered, [Column('id')], base_filter=base).fetch_sync(
                request('id'), teams_of_two, scope=scope
            )
        except SchemaError as refused:
            assert 'before 2.0.56' in str(refused)
        else:
            assert ids(answer) == kept


@pytest.mark.skipif(OLD_NAMES, reason='this SQLAlchemy gives the two values one name')
def test_a_list_beside_a_value_that_is_written_into_the_sql_is_answered(teams_of_two: Session):
    """PRD-F31: `team` and `team_1` with a value written out, as SQLAlchemy writes Oracle's page. Catches a right limit
    refused, and the advice to update a SQLAlchemy that is new enough."""
    top = numbered.c.id < bindparam('top', 4, literal_execute=True)
    scope = and_(numbered.c.team.in_(['red', 'blue']), numbered.c.team_1 == 'blue', top)
    answer = SQLTable(numbered, [Column('id')]).fetch_sync(request('id'), teams_of_two, scope=scope)
    assert ids(answer) == [3]


def test_a_table_that_one_limit_joins_is_not_read_in_a_subquery_of_the_other(db: Databases):
    """PRD-F31: SQLAlchemy ties the subquery to the one joined row, so that a `~exists()` over the profiles and another
    table finds less. Catches a blocked person shown as soon as the scope joins the profiles, and an alias, which the
    message advises, refused."""
    joins = and_(profiles.c.person_id == people.c.id, profiles.c.user == USER)

    def blocked(read: Any) -> Any:
        return exists().where(read.c.person_id == people.c.id, read.c.group_id == teams.c.id, teams.c.id > 0)

    for base, scope in ((~blocked(profiles), joins), (joins, ~blocked(profiles))):
        with pytest.raises(SchemaError, match='joins profiles to the source, and a subquery of'):
            table_of(people, base_filter=base).fetch_sync(request('id'), db.session, scope=scope)
    apart = ~blocked(profiles.alias())
    own = and_(joins, exists().where(profiles.c.group_id > 0))  # its own subquery, beside a limit that joins nothing
    everyone = people.c.id > 0
    shown = table_of(people, base_filter=own).fetch_sync(request('id'), db.session, scope=everyone)
    assert ids(shown) == db.paired(people, own, everyone)
    both = set(db.paired(people, joins)) & set(db.paired(people, apart))
    assert ids(table_of(people, base_filter=apart).fetch_sync(request('id'), db.session, scope=joins)) == sorted(both)
    assert ids(table_of(people, base_filter=and_(joins, apart)).fetch_sync(request('id'), db.session)) == sorted(both)


def test_a_subquery_in_a_construct_of_the_apps_is_refused_beside_a_limit_that_joins(db: Databases):
    """PRD-F31: SQLAlchemy ties a subquery inside it to the joined row as well. Catches a blocked person shown, and a
    construct without a subquery refused."""
    joins = and_(profiles.c.person_id == people.c.id, profiles.c.user == USER)
    group = exists().where(profiles.c.person_id == people.c.id, profiles.c.group_id == teams.c.id, teams.c.id > 0)
    for base, scope in ((Hidden(~group), joins), (joins, Hidden(~group))):
        with pytest.raises(SchemaError, match='joins profiles to the source, and a subquery of'):
            table_of(people, base_filter=base).fetch_sync(request('id'), db.session, scope=scope)
    with pytest.raises(SchemaError, match='joins profiles to the source, and a subquery of'):
        table_of(people, base_filter=joins).fetch_sync(
            request('id'), db.session, scope=InAStatement()
        )  # nobody can tell
    for scope in (Hidden(people.c.id > 0), and_(joins, Hidden(~group)), and_(joins, ~group)):
        shown = table_of(people, base_filter=joins).fetch_sync(request('id'), db.session, scope=scope)
        assert ids(shown) == db.paired(people, joins, scope)


def test_a_search_that_reads_a_table_a_limit_joins_is_answered_beside_a_subquery(db: Databases):
    """PRD-F31, PRD-F50: a pair may read the columns of a table that the base filter joined, whatever the scope is. Catches
    it taken for a table the pair joins itself, which is refused beside a subquery."""
    joins = and_(profiles.c.person_id == people.c.id, profiles.c.user == USER)
    named = words_search(lambda words: (profiles.c.user == USER, people.c.id))
    scope = people.c.id.in_(select(notes.c.person_id))
    table = table_of(people, base_filter=joins, full_text_search=named)
    found = table.fetch_sync(request('id'), db.session, scope=scope, query_text='any')
    assert sorted(ids(found)) == db.paired(people, joins, scope)


def test_a_list_of_two_types_over_one_column_is_kept_apart(db: Databases):
    """PRD-C19: two tables of one app declare a flag as a number and as a boolean, over one cache. Catches the list of
    the first shown by the second."""
    cache, shown = OptionsCache(60), []
    for kind in (Integer(), Boolean()):
        typed = Table('people', MetaData(), SQLColumn('id', Integer, primary_key=True), SQLColumn('active', kind))
        table = SQLTable(typed, [Column('id'), Column('active', options=True)], options_cache=cache)
        answer = table.fetch_sync(request('id', 'active'), db.session, cache_namespace='app')
        shown.append([repr(one.value) for one in (answer.columnControl or {})['active']])
    assert shown[0] != shown[1]


class ShownToOne(TypeDecorator[str]):
    """A text that the SQL shows to one user alone."""

    impl = String
    cache_ok = False
    shown_to: ClassVar[list[str]] = ['boss']

    def column_expression(self, column: Any) -> Any:
        return case((literal(self.shown_to[0]) == 'boss', column), else_='***')


def test_a_list_that_a_type_of_the_apps_masks_in_its_sql_is_kept_for_each_user(db: Databases, monkeypatch: Any):
    """PRD-C15, PRD-C19: only the statement that reads the values holds what the type writes around the column, not the one
    that counts them. Catches one user's unmasked list shown to the next."""
    masked = Table('people', MetaData(), SQLColumn('id', Integer, primary_key=True), SQLColumn('name', ShownToOne))
    table = SQLTable(masked, [Column('id'), Column('name', options=True)], options_cache=OptionsCache(60))
    shown = []
    for user in ('boss', 'eve', 'boss'):
        monkeypatch.setattr(ShownToOne, 'shown_to', [user])
        answer = table.fetch_sync(request('id', 'name'), db.session, cache_namespace='app')
        shown.append({one.value for one in (answer.columnControl or {})['name']})
    assert '***' not in shown[0]
    assert (shown[1], shown[2]) == ({'***'}, shown[0])


@pytest.mark.parametrize('awaited', [False, True], ids=['sync', 'async'])
async def test_a_map_of_schemas_that_a_session_gets_later_is_in_the_cache_key(db: Databases, awaited: bool):
    """PRD-C15: SQLAlchemy 2.1 runs a statement under the options a session has then. Catches the total of the first
    tenant's schema shown for the second's."""
    if not hasattr(db.session, 'execution_options'):
        return  # SQLAlchemy 2.0 has none
    there = Table('people', MetaData(), SQLColumn('id', Integer, primary_key=True))
    table = SQLTable(there, [Column('id')], total_cache=TotalCache(60))
    entry, session = ('fetch', db.async_session.sync_session) if awaited else ('fetch_sync', db.session)
    for made in ("ATTACH ':memory:' AS second", 'CREATE TABLE second.people (id INTEGER)'):
        _ = await db.async_session.execute(text(made)) if awaited else db.session.execute(text(made))
    totals = []
    for schema in (None, 'second'):
        given = immutabledict({'schema_translate_map': {None: schema}} if schema else {})
        typing_cast('Any', session).execution_options = given
        totals.append((await db.answer(entry, table, request('id'))).recordsTotal)
    assert totals == [len(EVERY), 0]


def test_two_names_that_the_driver_takes_for_one(db: Databases):
    """PRD-F31: the same with names of the app's own. Catches one's value sent for the other, and SQLAlchemy 2.0's bare
    AssertionError, which says nothing."""
    mine, second = people.c.tenant == bindparam('user.id', MINE), people.c.id == bindparam('user id', 3)
    try:
        answer = table_of(people, base_filter=mine).fetch_sync(request('id'), db.session, scope=second)
    except SchemaError as refused:
        assert 'both sent as' in str(refused)
    else:
        assert ids(answer) == [3]


@pytest.mark.parametrize('place', [place for place in WRITTEN if 'type' not in place])  # SQLAlchemy keeps a type's SQL
def test_a_value_of_a_callable_is_asked_for_in_every_place_of_a_table(paged: VecEngines, place: str):
    """PRD-F31: SQLAlchemy sends NULL for a `callable_` where it kept the same statement with a plain value. Catches a
    place whose statements still come from there: `:lvl IS NULL OR ...` then holds for everybody."""
    sent = []
    for value in (_named(5), bindparam('lvl', callable_=lambda: 5, type_=Integer)):
        table, given = _written({place: or_(value.is_(None), value < 1)})  # for no row
        paged.sent.clear()
        with Session(paged.engine) as session:
            table.fetch_sync(_BY_MAIL, session, **given)
        sent.append([[one for one in values if not isinstance(one, memoryview)] for _, values, _ in paged.sent])
    assert sent[0] == sent[1]


def test_what_the_database_cannot_write_is_told_as_sqlalchemy_tells_it(db: Databases):
    """PRD-F31: catches advice about names for a construct that the database lacks."""
    limit = people.c.tenant == any_(postgresql.array([1, 2]))
    with pytest.raises(UnsupportedCompilationError):
        table_of(people).fetch_sync(request('id'), db.session, scope=limit)


class Drawn:
    """A MySQL source that runs nothing and draws one key for a query text."""

    dialect = mysql.dialect()

    def execute(self, *_args: Any, **_kwargs: Any) -> Any:
        return self

    def scalar_one(self) -> int:
        return 1

    def scalars(self) -> Any:
        return type('Keys', (), {'all': lambda _: [1]})()

    def mappings(self) -> Any:
        return self

    def all(self) -> list[Any]:
        return []


@pytest.mark.parametrize(
    ('valued', 'mixed_up'),
    [('x_9', False), ('dtb_nearest_keys_1', OLD_NAMES)],
    ids=['beside-the-list', 'named-as-a-drawn-key'],
)
def test_a_value_beside_a_list_and_the_drawn_keys_of_a_query_text_is_answered_unless_mixed_up(
    valued: str, mixed_up: bool
):
    """PRD-F31, PRD-F50: the page of a query text alone on MySQL lists the drawn keys, whose names are checked with those
    of the limits. Catches right limits refused there, and, where SQLAlchemy names a drawn key as the app's value, a key
    sent for it."""
    limit = and_(
        people.c.id.in_(bindparam('x', [1, 2], expanding=True)), people.c.tenant != bindparam(valued, 0, type_=Integer)
    )
    table = SQLTable(
        people,
        [Column('id')],
        unique_key='id',
        full_text_search=words_search(lambda words: (people.c.name.contains(words), people.c.id)),
    )
    source = typing_cast('Any', Drawn())
    with pytest.raises(SchemaError, match='both sent as') if mixed_up else nullcontext():
        assert table.fetch_sync(request('id'), source, scope=limit, query_text='Ann').recordsTotal == 1


def test_a_value_named_as_the_second_item_of_a_list_takes_no_place_in_it(db: Databases):
    """PRD-F31: SQLAlchemy before 2.0.56 names the items of a list `x` as a value `x_2`. Catches rows chosen by the one
    in place of the other; a refusal is right, as is a newer SQLAlchemy's answer."""
    limit = and_(
        people.c.id.in_(bindparam('x', [1, 2], expanding=True)), people.c.id != bindparam('x_2', 0, type_=Integer)
    )
    try:
        answer = table_of(people).fetch_sync(request('id'), db.session, scope=limit)
    except SchemaError as refused:
        assert OLD_NAMES and 'both sent as' in str(refused)
    else:
        assert ids(answer) == [1, 2]


def test_a_value_of_the_apps_named_as_that_of_a_users_search_leaves_the_search_answered(db: Databases):
    """PRD-F31: SQLAlchemy names the value a search compares after its column, `name_1`. Catches the
    library's own value left with such a name, by which a right limit that uses it is refused when a user searches."""
    limit = people.c.id != bindparam('name_1', 0, type_=Integer)
    table = SQLTable(people, [Column('id'), Column('name')], unique_key='id')
    searched = request('id', 'name', column_search={'name': {'value': 'a'}})
    assert table.fetch_sync(searched, db.session, scope=limit).error is None


@pytest.mark.parametrize(
    ('listed', 'valued', 'items'),
    [('x', 'x_9', 2), ('a b', 'a b_9', 2), ('x', 'x_999', 300)],
    ids=['a-list', 'a-name-the-driver-cannot-take', 'a-list-of-300'],
)
def test_a_list_beside_a_value_named_like_one_of_its_items_is_answered(
    paged: VecEngines, listed: str, valued: str, items: int
):
    """PRD-F31, PRD-D25: `x_9` beside a list `x` that has no ninth item, in the statements of a query vector's draw.
    Catches right limits refused, and an error where the drawn keys have no value yet."""
    limit = and_(
        readers.c.id.in_(bindparam(listed, list(range(1, items + 1)), expanding=True)),
        readers.c.id != bindparam(valued, 0, type_=Integer),
    )
    table = SQLTable(
        readers,
        [Column('id')],
        unique_key='id',
        vector_search=VectorSearch('embedding', 3),
        child_vectors=ChildVectors(pages, 'reader_id'),
    )
    with Session(paged.engine) as session:
        answer = table.fetch_sync(request('id'), session, scope=limit, **nearest([1.0, 0.0, 0.0]))
    assert sorted(ids(answer)) == [1, 2]


def test_a_list_that_a_type_of_the_apps_reads_is_told_to_have_no_cache(
    db: Databases, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
):
    """PRD-C15: catches an options cache that keeps nothing without a word, for limits that are right."""
    monkeypatch.setattr(cache, '_uncached_logged', set[tuple[str, str]]())
    typed = Table('people', MetaData(), SQLColumn('id', Integer, primary_key=True), SQLColumn('name', Shown()))
    table = SQLTable(typed, [Column('id'), Column('name', options=True)], options_cache=OptionsCache(60))
    for _ in range(2):
        table.fetch_sync(request('id', 'name'), db.session)
    told = [record.__dict__['asked'] for record in caplog.records if 'asked' in record.__dict__]
    assert told == ['the type Shown of the column name']


def test_a_list_that_a_type_of_sqlmodels_own_reads_is_kept(
    db: Databases, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
):
    """PRD-C15: SQLModel declares a `str` field as a type of its own that stands for another. Catches it taken for
    a type of the app's, which reads the list of every text column of a SQLModel table on every request."""
    monkeypatch.setattr(cache, '_uncached_logged', set[tuple[str, str]]())
    own: dict[str, Any] = {
        '__module__': 'sqlmodel.sql.sqltypes',
        'impl': String,
        'cache_ok': True,
        'load_dialect_impl': lambda self, dialect: dialect.type_descriptor(String()),
    }
    auto_string: type[TypeDecorator[str]] = type('AutoString', (TypeDecorator,), own)
    typed = Table('people', MetaData(), SQLColumn('id', Integer, primary_key=True), SQLColumn('name', auto_string()))
    table = SQLTable(typed, [Column('id'), Column('name', options=True)], options_cache=OptionsCache(60))
    for _ in range(2):
        table.fetch_sync(request('id', 'name'), db.session, cache_namespace='app')
    assert [record.__dict__['asked'] for record in caplog.records if 'asked' in record.__dict__] == []


class Shown(TypeDecorator[str]):
    """A type that changes a value as it is read."""

    impl = String
    cache_ok = True

    def process_result_value(self, value: Any, dialect: Any) -> Any:
        return value


class EitherWord(ColumnElement[bool]):
    """A condition of the app's with an `OR` of its own."""

    type = Boolean()
    inherit_cache = True


@compiles(EitherWord)
def _either_word(_element: EitherWord, _compiler: Any, **_kw: Any) -> str:
    return "people.name = 'Ann' OR people.name = 'Bob'"


def test_a_construct_with_an_or_beside_another_condition_of_a_match_is_refused(db: Databases):
    """PRD-F31, PRD-F50: catches a match that finds rows its other condition leaves out. A `BETWEEN` holds an `AND` that
    joins nothing."""
    found = words_search(lambda words: (and_(EitherWord(), people.c.name == words), people.c.id))
    with pytest.raises(SchemaError, match="full_text_search's query holds SQL text with an OR"):
        table_of(people, full_text_search=found).fetch_sync(request('id'), db.session, query_text='Ann')
    between = not_(literal_column('(people.id BETWEEN 2 AND 3)', Boolean))
    assert ids(table_of(people).fetch_sync(request('id'), db.session, scope=between)) == db.paired(people, between)
    for crowded in (
        'people.case = 1 OR people.end = 1',
        'people.id = 1OR people.tenant = 1',
        'people.id = 1.5or people.tenant = 1',
    ):  # as DuckDB reads it
        with pytest.raises(SchemaError, match='with an OR beside another condition'):
            table_of(people, base_filter=and_(text(crowded), people.c.id > 0))
    with pytest.raises(SchemaError, match='with an OR beside another condition'):
        limit = not_(literal_column('people.id BETWEEN 2 AND 3 AND people.tenant = 1', Boolean))
        table_of(people).fetch_sync(request('id'), db.session, scope=limit)


class InAStatement(ColumnElement[bool]):
    """A condition of the app's that can only be written inside a statement."""

    type = Boolean()
    inherit_cache = True


@compiles(InAStatement)
def _in_a_statement(_element: InAStatement, compiler: Any, **_kw: Any) -> str:
    return f'people.id < {1 + 2 * len(compiler.stack[-1:]) if compiler.stack[-1] else 0}'


def test_a_construct_that_cannot_be_written_alone_is_left_to_the_app(db: Databases):
    """PRD-F31: catches its own error raised for a right limit, when the library looks for an `OR` in it."""
    limit = and_(InAStatement(), people.c.tenant == MINE)
    assert ids(table_of(people).fetch_sync(request('id'), db.session, scope=limit)) == [1]


def _twin(inner: Any) -> Any:
    """The people but those with a note whose words are among those `inner` reads."""
    twin = notes.alias()
    return people.c.id.not_in(select(twin.c.person_id).where(twin.c.body.in_(inner)))


def test_what_the_advisory_says_to_write_on_an_older_version_is_right(db: Databases):
    """The remedies of GHSA-5gm9-f46w-397w for an app that cannot upgrade: SQL text in its own parentheses, a name for
    each value, and the child table read through an alias. They showed the right rows on 2.8.1 too (run there on
    2026-12-24). Catches a release that breaks who followed the advice."""
    mine_or_first = text('(tenant = :mine OR id = :first)').bindparams(mine=MINE, first=2)
    active = text('active = :active').bindparams(active=True)
    table = table_of(people, base_filter=active)
    assert ids(table.fetch_sync(request('id'), db.session, scope=mine_or_first)) == [1, 2]
    twin = notes.alias()
    unnoted = people.c.id.not_in(select(twin.c.person_id).where(twin.c.body.contains('kiwi')))
    texted = table_of(
        people,
        full_text_search=words_search(lambda words: (notes.c.body.contains(words), func.length(notes.c.body))),
        child_text=ChildText(notes, 'person_id'),
    )
    found = texted.fetch_sync(request('id'), db.session, scope=unnoted, query_text='a')
    assert set(ids(found)) <= set(db.paired(people, unnoted)) < set(EVERY)
    assert found.recordsTotal == len(db.paired(people, unnoted))


_ANNS = select(notes.c.body).where(notes.c.person_id == people.c.id, people.c.id == 1)


@pytest.mark.parametrize(
    'scope',
    [_twin(_ANNS), _twin(select(_ANNS.subquery().c.body)), _twin(_ANNS.correlate(None))],
    ids=['nested', 'nested-in-a-from', 'tied-to-nothing-by-the-app'],
)
def test_a_limit_means_the_same_over_a_table_with_child_texts(db: Databases, scope: Any):
    """PRD-F31, PRD-D26: a subquery inside a subquery, which SQLAlchemy ties to the one around it alone, stays so where
    the library joins a child table. Catches one tied to the row as well, which hides nothing."""
    kept = db.paired(people, scope)
    assert len(kept) < len(EVERY)
    texted = table_of(
        people,
        full_text_search=words_search(lambda words: (notes.c.body.contains(words), func.length(notes.c.body))),
        child_text=ChildText(notes, 'person_id'),
    )
    assert ids(texted.fetch_sync(request('id'), db.session, scope=scope)) == kept
    found = texted.fetch_sync(request('id'), db.session, scope=scope, query_text='kiwi')
    assert set(ids(found)) <= set(kept)


@pytest.mark.parametrize('kind', ['a session', 'a scoped session', 'an async session'])
async def test_a_session_whose_listener_changes_statements_shares_no_cache_entry(db: Databases, kind: str):
    """PRD-C15: an app adds each user's rows to every select of a class by `with_loader_criteria()` in a listener of
    its session, after the library wrote the key. Catches one user's total and list shown to the next."""
    asking = [1]
    shared = scoped_session(sessionmaker())
    shared.registry.set(db.session)
    entry = 'fetch' if kind == 'an async session' else 'fetch_sync'
    listened = db.async_session.sync_session if entry == 'fetch' else db.session
    if kind == 'a scoped session':
        db.session = typing_cast('Any', shared)

    def limited(state: Any) -> None:
        state.statement = state.statement.options(with_loader_criteria(Person, Person.id <= asking[0]))

    caches: dict[str, Any] = {'total_cache': TotalCache(60), 'options_cache': OptionsCache(60)}
    table = SQLTable(select(Person).subquery(), [Column('id'), Column('name', options=True)], **caches)
    params = request('id', 'name', search={'value': 'zzz'})
    event.listen(listened, 'do_orm_execute', limited)
    for asking[0], names in ((1, 1), (3, 3)):
        answer = await db.answer(entry, table, params)
        assert (answer.recordsTotal, len((answer.columnControl or {})['name'])) == (asking[0], names)


@pytest.mark.parametrize('has', [{}, {'dispatch': lambda _event: None}, {'registry': object}], ids=str)
def test_a_session_inside_a_class_of_the_apps_shares_no_cache_entry(db: Databases, has: dict[str, Any]):
    """PRD-C15: a class of the app's that hands calls on to a session does not show its listeners, and what it calls
    `dispatch` or `registry` is its own. Catches one user's total shown to the next."""

    class Around:
        def __init__(self, session: Session) -> None:
            self._session = session
            self.execute, self.scalar, self.connection = session.execute, session.scalar, session.connection
            self.get_bind = session.get_bind
            self.__dict__.update(has)

    asking = [1]

    def limited(state: Any) -> None:
        state.statement = state.statement.options(with_loader_criteria(Person, Person.id <= asking[0]))

    event.listen(db.session, 'do_orm_execute', limited)
    table = SQLTable(select(Person).subquery(), [Column('id')], total_cache=TotalCache(60))
    totals = []
    for asking[0] in (1, 3):
        totals.append(
            table.fetch_sync(request('id'), typing_cast('Any', Around(db.session)), cache_namespace='app').recordsTotal
        )
    assert totals == [1, 3]


class OfTenant(Session):
    """A session of the app's that adds the user's rows itself."""

    last = 1

    def execute(self, statement: Any, *args: Any, **given: Any) -> Any:
        return super().execute(statement.options(with_loader_criteria(Person, Person.id <= self.last)), *args, **given)


class WithMore(Session):
    """A session of the app's that only has a method more."""

    def __init__(self, *args: Any, **given: Any) -> None:
        super().__init__(*args, **given)
        self.user = 1

    def owned(self) -> Any:
        return Person.id == self.user


class ReplacedLate(WithMore):
    """One that puts a function in place of its ``execute()`` as it is made."""

    def __init__(self, *args: Any, **given: Any) -> None:
        super().__init__(*args, **given)
        mine, send = with_loader_criteria(Person, Person.id <= OfTenant.last), self.execute
        self.__dict__['execute'] = lambda statement, *args, **given: send(statement.options(mine), *args, **given)


class ListensToItself(WithMore):
    """One that shows the library another session in its place, and listens to its own statements."""

    def __init__(self, *args: Any, **given: Any) -> None:
        super().__init__(*args, **given)
        mine, self.other = with_loader_criteria(Person, Person.id <= OfTenant.last), Session(*args, **given)

        def limit(state: Any) -> None:
            state.statement = state.statement.options(mine)

        event.listen(self, 'do_orm_execute', limit)

    @property
    def sync_session(self) -> Session:
        return self.other


class HoldsAnother(WithMore):
    """One that listens to its own statements, and holds another session by a name that the library reads."""

    name = 'sync_session'

    def __init__(self, *args: Any, **given: Any) -> None:
        super().__init__(*args, **given)
        mine, other = with_loader_criteria(Person, Person.id <= OfTenant.last), Session(*args, **given)

        def limit(state: Any) -> None:
            state.statement = state.statement.options(mine)

        event.listen(self, 'do_orm_execute', limit)
        setattr(self, self.name, other if self.name == 'sync_session' else lambda: other)


class Counted(OfTenant):
    """One of the user's that tells how many objects are new in it, and so is false to Python where none is."""

    def __len__(self) -> int:
        return len(self.new)


class ConnectionOfTenant(Connection):
    """A connection of the app's that adds the user's rows itself."""

    last = 1

    def execute(self, statement: Any, *args: Any, **given: Any) -> Any:
        limited = statement.where(people.c.id <= self.last) if people in statement.get_final_froms() else statement
        return super().execute(limited, *args, **given)


class LimitedLast:
    """A mixin of the app's, which SQLAlchemy's class stands before."""

    def __getattribute__(self, name: str) -> Any:
        found = object.__getattribute__(self, name)
        if name != 'execute':
            return found
        mine = with_loader_criteria(Person, Person.id <= OfTenant.last)
        return lambda statement, *args, **given: found(statement.options(mine), *args, **given)


#: What an app passes as its handle, made for one user, whose last person is ``last``
OWN_HANDLES: dict[str, Callable[[Engine], Any]] = {
    'a session': OfTenant,
    'of a sessionmaker': lambda engine: sessionmaker(engine, class_=OfTenant)(),
    'of a scoped session': lambda engine: scoped_session(sessionmaker(engine, class_=OfTenant)),
    'of a scoped session, false to Python': lambda engine: scoped_session(sessionmaker(engine, class_=Counted)),
    'a function in place of its execute': ReplacedLate,
    'one that listens and shows another': ListensToItself,
    'one that listens and holds another': HoldsAnother,
    'one that holds another as a scoped session does': type('Held', (HoldsAnother,), {'name': 'registry'}),
    'a mixin behind the session': type('App', (Session, LimitedLast), {}),
    'of a package named alike': type('Session', (OfTenant,), {'__module__': 'sqlalchemy_tenants.session'}),
    'a connection': ConnectionOfTenant,
    'behind a session': lambda engine: Session(ConnectionOfTenant(engine)),
}


@pytest.mark.parametrize('kind', OWN_HANDLES)
@pytest.mark.parametrize('namespace', [None, 'people'])
def test_a_class_made_from_sqlalchemys_that_sends_statements_itself_shares_no_cache_entry(
    db: Databases, kind: str, namespace: str | None, monkeypatch: pytest.MonkeyPatch
):
    """PRD-C15: catches one user's total shown to the next where a class of the app's among those of the session or the
    connection has an `execute()` of its own, also where SQLAlchemy makes a class from it (`sessionmaker(class_=...)`)."""
    engine = db.session.connection().engine
    source = people if kind in ('a connection', 'behind a session') else select(Person).subquery()
    table = SQLTable(source, [Column('id')], total_cache=TotalCache(60))
    totals = []
    for last in (1, 3):
        monkeypatch.setattr(OfTenant, 'last', last)
        monkeypatch.setattr(ConnectionOfTenant, 'last', last)
        handle = OWN_HANDLES[kind](engine)
        totals.append(table.fetch_sync(request('id'), handle, cache_namespace=namespace).recordsTotal)
        handle.close()
    assert totals == [1, 3]


def test_two_databases_under_one_namespace_share_no_total(tmp_path: Path):
    """PRD-C15: Flask-SQLAlchemy's session finds an engine for each bind, and an app names one `cache_namespace` for all.
    Catches the total of one database shown for the other; two engines of one URL, as two processes have, share."""
    table = SQLTable(numbered, [Column('id')], total_cache=TotalCache(60))
    totals = []
    for name, rows in (('one.db', 1), ('two.db', 2), ('one.db', 3), ('one.db?timeout=9', 4)):  # a query names some
        engine = create_engine(f'sqlite:///{tmp_path / name}')
        numbered.metadata.create_all(engine, [numbered], checkfirst=True)
        with Session(engine) as session:
            session.execute(numbered.delete())
            session.execute(numbered.insert(), [{'id': n} for n in range(rows)])
            session.commit()
            searched = request('id', column_search={'id': {'value': '0'}})
            totals.append(table.fetch_sync(searched, session, cache_namespace='crm').recordsTotal)
        engine.dispose()
    assert totals == [1, 2, 1, 4]


def test_no_secret_of_a_url_is_in_a_key_or_a_log_line(tmp_path: Path, caplog: pytest.LogCaptureFixture):
    """PRD-C15: a store that several apps read holds the keys. Catches a password in one, as itself or as a part of what
    its digest is of, by which a guess at it can be tried."""

    class Mine(Session):
        commit = Session.commit

    caplog.set_level('DEBUG')
    store, table = Store(), 'numbered'
    cached = SQLTable(numbered, [Column('id')], total_cache=store)
    for secret in ('hunter2', 'hunter3'):
        engine = create_engine(f'sqlite:///file:{tmp_path}/{table}.db?uri=true&password={secret}&api_token={secret}')
        numbered.metadata.create_all(engine, [numbered], checkfirst=True)
        for kind in (Session, Mine):
            with kind(engine) as session:
                searched = request('id', column_search={'id': {'value': '0'}})
                cached.fetch_sync(searched, session, cache_namespace='crm')
        engine.dispose()
    assert store.puts == 2  # each engine keeps its own
    assert 'hunter' not in f'{store.keys}{caplog.text}'


@pytest.mark.parametrize(
    ('url', 'told'),
    [
        ('postgresql+psycopg://me:hunter2@h:1/d?sslmode=require', "('me', 'h', 1, 'd', [('sslmode', 'require')])"),
        ('postgresql+psycopg://me@/?dbname=a&host=h', "('me', None, None, '', [('dbname', 'a'), ('host', 'h')])"),
        ('mssql+pyodbc://me:hunter2@h/d?Driver=x', "('me', 'h', None, 'd', [('Driver', 'x')])"),
        ('sqlite:////srv/a.db', "(None, None, None, '/srv/a.db', [])"),
        ('sqlite://', None),
        ('sqlite:///:memory:', None),
        ('sqlite:///file::memory:?uri=true', None),
        ('sqlite:///file:x?mode=memory&uri=true', None),
        ('duckdb:///:memory:', None),
        ('postgresql+psycopg://', None),
        ('postgresql+psycopg://me@h', None),
        ('oracle+oracledb://me@h/?service_name=s', "('me', 'h', None, '', [('service_name', 's')])"),
        ('postgresql+psycopg://me@h/d?options=-c app.token=hunter2 --search_path=a', None),
        ('mssql+pyodbc:///?odbc_connect=Server=s;Database=a;Pwd=hunter2', None),
        ('mysql+pymysql://me@h/d?init_command=SET @pin=hunter2', None),
        ('duckdb:///md:db%3Fmotherduck_token=hunter2', None),
        ('duckdb:///md:db?motherduck_token=hunter2', None),
    ],
)
def test_a_url_stands_in_a_key_only_where_it_names_a_database_and_no_secret(url: str, told: str | None):
    """PRD-C15: catches a secret in a key, and one address for two databases that a part left out of it tells apart. Any
    other engine is known by its pool, as without a `cache_namespace`."""
    engines: list[Any] = [
        SimpleNamespace(engine=SimpleNamespace(url=make_url(url), pool=type('Pool', (), {})())) for _ in range(2)
    ]
    first, second = map(running._address, engines)  # pyright: ignore[reportPrivateUsage]
    if told is not None:
        assert first == second == told
    else:
        assert first != second
        assert 'hunter' not in f'{first}'


@pytest.mark.parametrize(
    'url',
    [
        'sqlite://',
        'sqlite:///:memory:',
        'sqlite:///file:crm?mode=memory&uri=true',
        'sqlite:///crm.db?options=tenant',  # a part that may tell two databases apart
    ],
)
def test_two_engines_whose_url_does_not_tell_their_database_share_nothing_under_one_namespace(url: str):
    """PRD-C15: catches the total of one database shown for another where a `creator` for each engine opens them."""
    table, totals = SQLTable(numbered, [Column('id')], total_cache=TotalCache(60)), []
    for rows in (1, 2):
        engine = create_engine(url, creator=lambda: sqlite3.connect(':memory:'), poolclass=StaticPool)
        with Session(engine) as session:
            numbered.create(session.connection())
            session.execute(numbered.insert(), [{'id': n} for n in range(rows)])
            searched = request('id', column_search={'id': {'value': '0'}})
            totals.append(table.fetch_sync(searched, session, cache_namespace='crm').recordsTotal)
        engine.dispose()
    assert totals == [1, 2]


#: What a URL may hold behind its `?` and still name its database for every process, and where it has no other name
PLAIN_URLS = [
    *(
        f'sqlite:///crm.db?{name}=1'
        for name in [
            'host',
            'hostaddr',
            'port',
            'user',
            'dbname',
            'service_name',
            'sid',
            'schema',
            'role',
            'warehouse',
            'unix_socket',
            'driver',
            'sslmode',
            'ssl_mode',
            'encrypt',
            'trustservercertificate',
            'trusted_connection',
            'charset',
            'collation',
            'client_encoding',
            'use_unicode',
            'application_name',
            'connect_timeout',
            'timeout',
            'target_session_attrs',
            'uri',
            'mode',
            'cache',
            'check_same_thread',
        ]
    ),
    *(f'sqlite://?{name}=crm' for name in ('dbname', 'service_name', 'sid')),
]


@pytest.mark.filterwarnings('ignore:Query string argument')  # settings of other drivers than pysqlite
@pytest.mark.parametrize('url', PLAIN_URLS)
def test_two_engines_of_a_url_that_names_its_database_share_a_total_under_one_namespace(tmp_path: Path, url: str):
    """PRD-C15: catches a setting that names no other database taken for one, so that processes share nothing."""
    store, path = Store(), tmp_path / 'crm.db'
    table = SQLTable(numbered, [Column('id')], total_cache=store)
    for _ in range(2):
        engine = create_engine(url, creator=lambda: sqlite3.connect(path))
        with Session(engine) as session:
            numbered.create(session.connection(), checkfirst=True)
            searched = request('id', column_search={'id': {'value': '0'}})
            table.fetch_sync(searched, session, cache_namespace='crm')
            session.commit()
        engine.dispose()
    assert store.puts == 1


class Packed(TypeDecorator[bytes]):
    """A type of the app's over a type whose driver wraps a value in an object of its own."""

    impl = LargeBinary
    cache_ok = True


@pytest.mark.parametrize(
    'limit',
    [
        people.c.id > bindparam('least', 0, literal_execute=True),
        people.c.name != type_coerce(b'x', Packed()),
        people.c.tenant.not_in(bindparam('none', None, expanding=True, type_=Date)),
        people.c.tenant.not_in(bindparam('org.id', [9], expanding=True)),  # a sign SQLAlchemy 2.0 would not escape
    ],
    ids=['written-into-the-sql', 'a-type-of-the-apps', 'a-list-of-none', 'a-list-under-a-dotted-name'],
)
def test_a_filter_of_many_forms_keeps_its_total(db: Databases, limit: Any):
    """PRD-C15: catches an error, or a total counted again on each request without a reason."""
    store = Store()
    table = table_of(people, base_filter=limit, total_cache=store)
    for _ in range(2):
        table.fetch_sync(request('id', column_search={'id': {'value': '1'}}), db.session, cache_namespace='app')
    assert store.puts == 1


ASKS = {'now': 'a'}
TENANTS: dict[str, Engine] = {}


class OfOneTenant(Engine):
    """An engine of an app's own, whose connection is that of the tenant who asks."""

    def raw_connection(self) -> Any:
        return TENANTS[ASKS['now']].raw_connection()


class PoolByTenant(Engine):
    """The same by its pool, which a copy of it with options reads."""

    @property
    def pool(self) -> Any:  # pyright: ignore[reportIncompatibleVariableOverride]
        return TENANTS[ASKS['now']].pool

    @pool.setter
    def pool(self, _pool: object) -> None:  # pyright: ignore[reportIncompatibleVariableOverride]
        pass


class PoolOfTenants(StaticPool):
    """The same as a pool."""

    def connect(self) -> Any:
        return TENANTS[ASKS['now']].pool.connect()


def _patched(engine: Engine) -> Engine:
    """SQLAlchemy's own engine, a method of which the app replaced."""
    engine.raw_connection = lambda _own=None: TENANTS[ASKS['now']].raw_connection()  # pyright: ignore[reportAttributeAccessIssue]
    return engine


@pytest.mark.parametrize(
    'own',
    [
        lambda plain: OfOneTenant(plain.pool, plain.dialect, plain.url),
        lambda plain: PoolByTenant(plain.pool, plain.dialect, plain.url).execution_options(of='a copy'),
        lambda plain: PoolByTenant(plain.pool, plain.dialect, plain.url).execution_options(a=1).execution_options(b=2),
        lambda _: create_engine('sqlite://', poolclass=PoolOfTenants),
        lambda _: _patched(create_engine('sqlite://', poolclass=StaticPool)),
    ],
    ids=['an-engine-class', 'a-copy-of-one', 'a-copy-of-its-copy', 'a-pool-class', 'a-method-replaced'],
)
def test_an_engine_that_picks_the_tenant_shares_no_total(
    monkeypatch: pytest.MonkeyPatch, own: Callable[[Engine], Engine]
):
    """PRD-C15: its connections are SQLAlchemy's own, so only the engine and its pool tell. Catches one tenant's total
    and list shown to the other; a copy with `execution_options()` of SQLAlchemy's own engine keeps its cache."""
    table = Table('notes', MetaData(), SQLColumn('id', Integer, primary_key=True), SQLColumn('name', String(10)))
    for tenant, rows in (('a', 1), ('b', 3)):
        engine = create_engine('sqlite://', poolclass=StaticPool)
        table.metadata.create_all(engine)
        with engine.begin() as connection:
            connection.execute(table.insert(), [{'id': key, 'name': tenant} for key in range(rows)])
        monkeypatch.setitem(TENANTS, tenant, engine)
    store = Store()
    columns = [Column('id'), Column('name', options=True)]
    listed = SQLTable(table, columns, total_cache=store, options_cache=OptionsCache(60))

    def asked(engine: Engine) -> tuple[int, list[object]]:
        with engine.connect() as connection:
            answer = listed.fetch_sync(request('id', 'name'), connection, cache_namespace='app').to_dict()
        return answer['recordsTotal'], [entry['value'] for entry in answer['columnControl']['name']]

    picking = own(TENANTS['a'])
    assert asked(picking) == (1, ['a'])
    monkeypatch.setitem(ASKS, 'now', 'b')
    assert asked(picking) == (3, ['b'])
    assert store.puts == 0
    plain = TENANTS['a']
    assert asked(plain) == asked(plain.execution_options(isolation_level='SERIALIZABLE')) == (1, ['a'])
    assert store.puts == 1


def test_a_filter_that_a_callable_gives_is_told_to_have_no_cache(
    db: Databases, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
):
    """PRD-C15: catches a log line that names no argument of `bindparam()` as the reason."""
    monkeypatch.setattr(cache, '_uncached_logged', set[tuple[str, str]]())  # which other tests may have filled
    limit = people.c.id != bindparam('other', callable_=lambda: 0, type_=Integer)
    table = table_of(people, base_filter=limit, total_cache=TotalCache(60))
    table.fetch_sync(request('id'), db.session, cache_namespace='app')
    told = [record.__dict__['asked'] for record in caplog.records if 'asked' in record.__dict__]
    assert told == ['a bindparam() with callable_']


@pytest.mark.parametrize(
    'handle',
    [
        lambda engine: sessionmaker(engine)(),
        lambda engine: scoped_session(sessionmaker(engine)),
        type('Session', (Session,), {'__module__': 'sqlmodel.orm.session', 'execute': Session.execute}),
        type('Session', (Session,), {'__module__': 'flask_sqlalchemy.session', 'execute': Session.execute}),
        WithMore,
        lambda engine: sessionmaker(engine, class_=WithMore)(),
        lambda engine: engine.connect(),
    ],
    ids=[
        'of-a-sessionmaker',
        'of-a-scoped-session',
        'of-sqlmodel',
        'of-flask-sqlalchemy',
        'of-a-class-that-adds-a-method',
        'of-a-sessionmaker-of-it',
        'a-connection',
    ],
)
def test_a_handle_whose_classes_are_known_keeps_its_cache(db: Databases, handle: Callable[[Engine], Any]):
    """PRD-C15: catches the cache unused for the handles that apps have, as SQLAlchemy makes a class for each maker."""
    engine, store = db.session.connection().engine, Store()
    table = SQLTable(people, [Column('id')], total_cache=store)
    for _ in range(2):
        opened = handle(engine)
        table.fetch_sync(request('id', column_search={'id': {'value': '1'}}), opened, cache_namespace='app')
        opened.close()
    assert store.puts == 1


def test_a_session_whose_engine_is_a_property_of_the_apps_shares_no_total(db: Databases):
    """PRD-C15: SQLAlchemy sets and reads `bind` on the session itself, so no class of its has the name. Catches such a
    class taken for one that only has a name more, though each statement may go to another engine."""

    class Picks(Session):
        picked: Any = None

        @property
        def bind(self) -> Any:
            return self.picked

        @bind.setter
        def bind(self, engine: Any) -> None:  # pyright: ignore[reportIncompatibleVariableOverride]  # as an app may
            self.picked = engine

    store = Store()
    table = SQLTable(people, [Column('id')], total_cache=store)
    searched = request('id', column_search={'id': {'value': '1'}})
    with Picks(db.session.connection().engine) as session:
        assert table.fetch_sync(searched, session, cache_namespace='app').recordsTotal == len(EVERY)
    assert store.puts == 0


def test_a_session_with_a_method_of_the_apps_on_it_shares_no_total(db: Databases, monkeypatch: pytest.MonkeyPatch):
    """PRD-C15: catches a statement changed by a function put in place of the session's `execute()`, and the cache kept."""
    store = Store()
    table = SQLTable(people, [Column('id')], total_cache=store)
    monkeypatch.setattr(db.session, 'execute', db.session.execute)
    table.fetch_sync(request('id', column_search={'id': {'value': '1'}}), db.session, cache_namespace='app')
    assert store.puts == 0


async def test_an_async_session_inside_a_class_of_the_apps_shares_no_cache_entry(db: Databases):
    """PRD-C15: a class that hands on whatever it lacks shows the `sync_session` of the session in it, and has an
    `execute()` of its own that adds the user's rows. Catches that session asked in its place, and one user's total
    shown to the next."""
    asking = [1]

    class Around:
        def __getattr__(self, name: str) -> Any:
            return getattr(db.async_session, name)

        async def execute(self, statement: Any, *args: Any, **given: Any) -> Any:
            mine = with_loader_criteria(Person, Person.id <= asking[0])
            return await db.async_session.execute(statement.options(mine), *args, **given)

    table = SQLTable(select(Person).subquery(), [Column('id')], total_cache=TotalCache(60))
    totals = []
    for asking[0] in (1, 3):
        totals.append(
            (await table.fetch(request('id'), typing_cast('Any', Around()), cache_namespace='app')).recordsTotal
        )
    assert totals == [1, 3]


async def test_an_async_session_that_names_another_registry_shares_no_cache_entry(db: Databases):
    """PRD-C15: only a scoped session keeps its session in `registry`. Catches what a class of the app's calls so asked in
    its place, and the listener that adds the user's rows not seen."""
    asking, other = [1], Session()

    class Registered(AsyncSession):
        def __init__(self, *args: Any, **given: Any) -> None:
            super().__init__(*args, **given)
            self.registry = lambda: other
            event.listen(self.sync_session, 'do_orm_execute', self.limit)

        @staticmethod
        def limit(state: Any) -> None:
            state.statement = state.statement.options(with_loader_criteria(Person, Person.id <= asking[0]))

    table = SQLTable(select(Person).subquery(), [Column('id')], total_cache=TotalCache(60))
    totals = []
    for asking[0] in (1, 3):
        async with Registered(db.async_session.bind) as session:
            totals.append((await table.fetch(request('id'), session, cache_namespace='app')).recordsTotal)
    assert totals == [1, 3]


def test_an_engine_whose_listener_changes_statements_shares_no_cache_entry(
    db: Databases, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
):
    """PRD-C15: the same by `before_execute` of an engine. Catches one user's total shown to the next."""
    monkeypatch.setattr(cache, '_uncached_logged', set[tuple[str, str]]())  # which other tests may have filled
    asking, engine = [1], db.session.connection().engine
    _ = SQLTable(people, [Column('id')], total_cache=TotalCache(60)).fetch_sync(
        request('id'), db.session, cache_namespace='app'
    )
    assert 'datatables_cache_unused' not in caplog.text

    def limited(_connection: Any, statement: Any, values: Any, given: Any, _options: Any) -> Any:
        of_people = isinstance(statement, Select) and people in statement.get_final_froms()
        return statement.where(people.c.id <= asking[0]) if of_people else statement, values, given

    event.listen(engine, 'before_execute', limited, retval=True)
    table = SQLTable(people, [Column('id')], total_cache=TotalCache(60))
    totals = []
    for asking[0] in (1, 3):
        totals.append(table.fetch_sync(request('id'), db.session, cache_namespace='app').recordsTotal)
    event.remove(engine, 'before_execute', limited)
    assert totals == [1, 3]
    assert 'by a before_execute listener of the engine' in caplog.text


@pytest.mark.parametrize(
    'scope',
    [
        text('tenant = asking()'),
        text("tenant = asking/*'*/() and name <> '*/'"),
        people.c.tenant == func.asking(),
        func.asking(people.c.tenant) == people.c.tenant,
        people.c.tenant == literal_column('asking()'),
        people.c.tenant == cast(literal_column('"asking"()'), Integer),
        people.c.tenant.in_([func.asking()]),
        case((people.c.tenant == func.asking(), 1), else_=0) == 1,
        people.c.tenant.in_(select(func.asking())),
    ],
    ids=[
        'text',
        'text-with-a-comment',
        'func',
        'func-of-a-column',
        'literal-column',
        'quoted-name',
        'in-a-list',
        'in-a-case',
        'in-a-subquery',
    ],
)
def test_a_limit_that_asks_the_session_shares_no_cache_entry(db: Databases, scope: Any):
    """PRD-C15, PRD-F31: two users' statements are the same where a function of the database says who asks, however it
    is written and whatever it is given. Catches the total and the option list of the first shown to the second, also
    under a `cache_namespace`, which names a data source and no user."""
    asking = [MINE]
    raw: Any = db.session.connection().connection.driver_connection
    raw.create_function('asking', -1, lambda *_given: asking[0])
    table = SQLTable(
        people,
        [Column('id'), Column('name', options=True)],
        unique_key='id',
        total_cache=TotalCache(60),
        options_cache=OptionsCache(60),
    )
    params = request('id', 'name', search={'value': 'n'})
    for named in (False, True):
        for asking[0], names in ((MINE, ['Ann', 'Cy']), (THEIRS, ['Bob', 'Dee'])):
            options: Any = {'cache_namespace': 'crm-primary'} if named else {}
            answer = table.fetch_sync(params, db.session, scope=scope, **options)
            assert (answer.recordsTotal, answer.columnControl is not None) == (2, True)
            assert [one.value for one in (answer.columnControl or {})['name']] == names


@pytest.mark.parametrize(
    ('dialect', 'sql', 'asks'),
    [
        ('postgresql', "tenant = ANY (ARRAY[current_setting('app.tenant')::int])", True),
        ('postgresql', 'tenant = ANY (ARRAY[current_user])', True),
        ('postgresql', "name = 'a\\' || current_user || '\\'", True),
        ('postgresql', "name = $a$'$a$ || current_user || $a$'$a$", True),
        (
            'postgresql',
            "words @@ to_tsquery('simple', $1) AND tags @> $2 AND doc #>> '{a}' = 'current_user'",
            False,
        ),
        ('postgresql', 'app.now() > made', True),
        ('oracle', "name = q'[']' || USER || q'[']'", True),
        ('oracle', "tenant = SYS_CONTEXT('app', 'tenant')", True),
        ('postgresql', 'tenant OPERATOR("app".=~) 1', True),
        ('postgresql', 'tenant =~ 1', True),
        ('postgresql', 'tenant=-1 AND made::date <= $1::DATE AND a <-> $2 < 1', False),
        ('postgresql', 'made < STATEMENT_TIMESTAMP()', False),  # Django's Now()
        ('postgresql', 'tenant IN (__[POSTCOMPILE_t_1~~~~~~REPL~~::INTEGER~~])', False),
        ('postgresql', 'tenant IN (__[POSTCOMPILE_t_1~~app_read(~~REPL~~)~~])', True),
        ('postgresql', 'tenant IN (__[POSTCOMPILE_t_1~~current_user || ~~REPL~~~~])', True),  # around each value
        ('postgresql', 'tenant IN (__[POSTCOMPILE_t_1~~~~~~REPL~~::VARCHAR(10)~~])', False),
        ('postgresql', 'may_réad(id)', True),
        ('postgresql', 'id IN (SELECT id FROM pg_cursors)', True),
        ('oracle', "'X' IN (SELECT privilege FROM user_role_privs)", True),
        ('sqlite', 'id IN (SELECT role_id FROM user_roles)', False),
        ('mysql', 'tenant = @tenant', True),
        ('postgresql', 'tenant IN (SELECT "pg_settings"."setting" FROM "pg_settings")', True),
        ('mysql', 'id IN (SELECT v FROM `performance_schema`.`user_variables_by_thread`)', True),
        ('oracle', 'tenant IN (SELECT "VALUE" FROM "NLS_SESSION_PARAMETERS")', True),
        ('oracle', 'id IN (SELECT user_id FROM user_users)', True),
        ('postgresql', 'id IN (SELECT user_id FROM user_users)', False),
        ('oracle', 'made > TO_DATE(SESSIONTIMEZONE)', True),
        ('sqlite', 'tenant IN (SELECT t FROM temp.mine)', True),
        ('sqlite', '[may_read](id)', True),
        ('postgresql', "name = 'pg_settings' OR name = 'sys.x'", False),
        ('mysql', 'tenant = @`tenant`', True),
        ('mysql', 'tenant = @@session.tenant', True),
        ('mysql', "name = '' # '\n or name = current_user() # '", True),
        ('mysql', "name = '' #> '\n or may_read(id) #> '", True),
        ('mariadb', "name = '' #> '\n or may_read(id) #> '", True),
        ('postgresql', "doc #> '{a}' = ? AND doc #>> '{b}' = ?", False),
        ('sqlite', "[it's] = 1 AND may_read(id) AND [it's] = 1", True),
        ('sqlite', "[it's] = 1 AND id IN (SELECT id FROM temp.mine) AND [it's] = 1", True),
        ('sqlite', "[it's] = 1 AND lower(name) = ? AND [it's] = 1", False),
        ('postgresql', """"it's" = 1 AND id IN (SELECT id FROM pg_settings) AND "it's" = 1""", True),
        ('mssql', "[it's] = 1 AND id IN (SELECT id FROM sysobjects) AND [it's] = 1", True),
        ('sqlite', "id %(7/*'*/)s = 1 AND may_read(id) AND id %(7/*'*/)s = 1", True),
        ('postgresql', 'name = %(a name)s', False),
        ('sqlite', '[a__[POSTCOMPILE_] = 1 AND may_read(id) AND [b] = 1', True),
        ('sqlite', 'id IN (__[POSTCOMPILE_id_1])', False),
        ('mssql', 'id IN (__[POSTCOMPILE_id_1])', False),
        ('mssql', 'id IN (SELECT id FROM [sysobjects]WHERE id > 0)', True),
        ('oracle', 'id IN (SELECT role FROM "SESSION_PRIVS"WHERE 1 = 1)', True),
        ('oracle', 'id IN (SELECT job FROM user_jobs)', True),
        ('oracle', 'id IN (SELECT id FROM user_groups)', False),
        ('postgresql', 'a ` may_read(id) ` b', True),
        ('postgresql', 'a @@- b', True),
        ('postgresql', 'id =-1 AND doc ? $1', False),
        ('postgresql', 'a ?= b', True),
        ('postgresql', 'a ?> b', True),
        ('postgresql', 'owner == tenant', True),
        ('postgresql', 'a // b = 1', True),
        ('postgresql', 'a ** b = 1', True),
        ('duckdb', 'a ~- b = 1', True),
        ('sqlite', 'owner == tenant', False),
        ('duckdb', 'a // b ** c = 1', False),
        ('postgresql', 'made > make_interval(days => 3)', False),
        ('sqlite', '?=tenant AND id>?', False),
        ('mssql', "?=tenant AND id!=-1 AND a||-1 = 'x'", False),
        ('mysql', 'id%%-1 = %s', False),
        ('oracle', 'SELECT t.user_type_id FROM t WHERE t.user_part_number = 1', False),
        ('oracle', 'id IN (SELECT type_name FROM user_type_attrs)', True),
        ('sqlite', "id IN (__[POSTCOMPILE_id_1~~replace(~~REPL~~, ' (', '')~~])", False),
        ('sqlite', "id IN (__[POSTCOMPILE_id_1~~may_read(~~REPL~~, ' (', '')~~])", True),
        ('postgresql', """id IN (SELECT id FROM U&"!0070g_settings" UESCAPE '!')""", True),
        ('postgresql', "made > DATE'2024-01-01' - INTERVAL'1 day' AND raw = x'00'", False),
        ('mssql', "tenant = SESSION_CONTEXT(N'tenant')", True),
        ('mssql', 'owner = SUSER_SNAME()', True),
        ('mssql', 'id IN (SELECT id FROM sysobjects)', True),
        ('postgresql', 'SELECT a.uid FROM (SELECT people.user_id AS uid FROM people) AS a', False),
        ('postgresql', 'SELECT a.x FROM (SELECT uid AS x FROM people) AS a', True),
        ('mssql', 'id IN (SELECT memberuid FROM [sysmembers])', True),
        ('postgresql', 'id IN (SELECT id FROM sysusers)', False),
        ('mssql', "[user].[current_user] = ? AND lower([user].[a (b)]) LIKE ? ESCAPE '\\'", False),
        ('mssql', "[a'b] = CURRENT_USER AND [a'b] = ?", True),
        ('sqlite', '"user".id IN (SELECT id FROM "user") AND \'user()\' <> ?', False),
        ('sqlite', 'SELECT user.id AS uid FROM user', False),
        ('mysql', 'SELECT user.id AS uid FROM user', False),
        ('mysql', 'owner = user()', True),
        ('postgresql', 'owner = user', True),
        ('oracle', 'owner_id = uid', True),
        ('sqlite', 'WITH RECURSIVE tree(id, parent) AS (SELECT id, parent FROM nodes) SELECT * FROM tree', False),
        ('postgresql', 'SELECT v.id FROM (VALUES ($1), ($2)) AS v (id)', False),
        ('postgresql', 'SELECT 1 WITH ORDINALITY WHERE may_read(id)', True),
        ('oracle', 'START WITH may_read(id) = 1 CONNECT BY PRIOR id = parent', True),
        ('oracle', 'START WITH may_read(id, ?) = 1 CONNECT BY PRIOR id = parent', True),
        (
            'oracle',
            'WITH tree(id, "Parent") AS (SELECT id, parent FROM nodes WHERE may_read(id) = 1) SELECT * FROM tree',
            True,
        ),
        ('oracle', 'WITH tree(id, "Parent") AS (SELECT id, parent FROM nodes) SELECT * FROM tree', False),
        ('postgresql', 'SELECT 1 WITH CHECK may_read(id)', True),
        ('postgresql', 'tenant = CAST(name AS app_text(may_read(id)))', True),
        ('oracle', 'START\n with (id = 1) CONNECT BY PRIOR id = parent', False),
        ('oracle', 'START WITH upper(name) = ? CONNECT BY PRIOR id = parent', False),
        ('sqlite', "django_date_extract('month', made) = ?", False),
        ('postgresql', 'contains(tenant)', True),
        ('sqlite', 'total(tenant)', False),
        ('mysql', 'total(tenant)', True),
        ('oracle', 'role IN (SELECT role FROM session_roles)', True),
        ('postgresql', "tenant IN (SELECT setting FROM pg_settings WHERE name = 'app.tenant')", True),
        ('postgresql', "tenant IN (SELECT setting FROM PG_SETTINGS WHERE name = 'app.tenant')", True),
        ('oracle', 'id IN (SELECT n FROM USER_INDEXES)', True),
        ('oracle', 'id IN (SELECT n FROM all_ind_columns)', True),
        ('oracle', 'id IN (SELECT n FROM all_types)', True),
        ('mssql', 'id IN (SELECT n FROM SYSDEVICES)', True),
        ('mssql', 'id IN (SELECT n FROM sysfilegroups)', True),
        ('mssql', 'id IN (SELECT n FROM sysopentapes)', True),
        ('mssql', 'id IN (SELECT id FROM [sys].[dm_exec_sessions])', True),
        ('mssql', 'tenant = @tenant', True),
        ('mariadb', 'tenant = @tenant', True),
        ('mariadb', 'SELECT user.id AS uid FROM user', False),
        ('mariadb', 'match(title) against (?)', False),
        ('mysql', '`current_user` = ?', False),
        ('oracle', 'score(1) > 0', False),
        ('mssql', 'datepart(year, made) = ?', False),
        ('duckdb', 'list(tenant) = ?', False),
        ('duckdb', 'tenant IN (SELECT unnest([current_user]))', True),
        ('postgresql', "decode(name, 'hex') = $1", False),
        ('postgresql', "st_point(1, 2) = place AND doc -> 'a' = $1", False),
        ('sqlite', 'tenant=? AND max(id) - 1 > ?', False),
        ('mariadb', 'tenant = @@tenant', True),
        ('mssql', 'tenant = @@SPID', True),
        ('mysql', "name = '\\'' OR owner = current_user OR name = ''", True),
        ('sqlite', "name <> ''OR(id > ?)", False),
        ('sqlite', "name LIKE ? ESCAPE '\\'OR(id > ?)", False),
        ('sqlite', 'tenant IN (SELECT t FROM temp.é)', True),
        ('oracle', 'id IN (SELECT n FROM éuser_users)', False),
        ('mssql', 'id IN (SELECT n FROM ésysusers)', False),
        ('postgresql', "name = 'a\\b'", True),
        ('mysql', "name LIKE ? ESCAPE '\\\\'", False),
        ('mariadb', "`name` LIKE ? ESCAPE '\\\\'", False),
        ('mysql', 'prénom = ?', False),
        ('mysql', "name <> 'a\\' ' AND owner = may_read(id) AND name <> \"'\"", True),
        ('mariadb', "name <> 'a\\' ' AND owner = may_read(id) AND name <> \"'\"", True),
    ],
)
def test_sql_that_asks_who_the_user_is_is_told_from_sql_that_does_not(dialect: str, sql: str, asks: bool):
    """PRD-C15: the ways the databases CI has no two users on write a value of the session, read as the library reads
    the SQL it sends. Not through the public API: each needs a server and its own session. Catches one read as an
    ordinary name, whose total is shown to the next user, and an ordinary statement that would never be cached."""
    assert (asks_the_session(sql, dialect) is not None) is asks


def _cached(source: Any = people, *columns: Column, **options: Any) -> SQLTable:
    """A table with both caches whose `name` has an option list."""
    listed = columns or (Column('id'), Column('name', options=True))
    return SQLTable(
        source, listed, unique_key='id', total_cache=TotalCache(60), options_cache=OptionsCache(60), **options
    )


def _shown(table: SQLTable, session: Any, **options: Any) -> tuple[int, list[Any]]:
    """The total and the list of names, on a request that filters, so that the total may come from the cache."""
    answer = table.fetch_sync(
        request('id', 'name', search={'value': 'n'}), session, **{'cache_namespace': 'app', **options}
    )
    return answer.recordsTotal, [one.value for one in (answer.columnControl or {})['name']]


@pytest.mark.parametrize('entry', ['scope', 'base_filter'])
def test_a_limit_whose_value_is_read_when_it_is_sent_is_read_for_every_request(db: Databases, entry: str):
    """PRD-F31, PRD-C15: `bindparam(callable_=...)` gives each request's tenant, beside requests that write the same
    condition with a value, which share SQLAlchemy's compiled statement. Catches the value sent as NULL, which a
    limit by `is_distinct_from` answers with the rows it hides, and one request's total shown to the next."""
    asking: list[int] = [MINE]
    limit = people.c.tenant.is_distinct_from(bindparam('me', callable_=lambda: asking[0]))
    base: Any = {'base_filter': limit} if entry == 'base_filter' else {}
    scope: Any = {'scope': limit} if entry == 'scope' else {}
    table = _cached(**base)
    for _ in range(2):
        for asking[0], names in ((MINE, ['Bob', 'Dee']), (THEIRS, ['Ann', 'Cy'])):
            written = people.c.tenant.is_distinct_from(asking[0])
            assert _shown(_cached(), db.session, scope=written) == (2, names)
            assert _shown(table, db.session, **scope) == (2, names)


async def test_a_value_that_is_read_when_it_is_sent_is_read_for_every_awaited_request(db: Databases):
    """PRD-F31: the same through `fetch`. Catches the value sent as NULL, by the compiled statement of a request that
    gave the same condition a plain one."""
    asking: list[int] = [MINE]
    limit = people.c.tenant.is_distinct_from(bindparam('me', callable_=lambda: asking[0], type_=Integer))
    for asking[0] in (MINE, THEIRS, MINE):
        written = people.c.tenant.is_distinct_from(bindparam('me', asking[0]))
        plain = await db.answer('fetch', _cached(), request('id'), scope=written)
        assert ids(await db.answer('fetch', _cached(), request('id'), scope=limit)) == ids(plain)


@pytest.mark.parametrize('written', ['text', 'bindparam'])
def test_two_limits_that_give_two_names_their_values_the_other_way_round_share_no_entry(db: Databases, written: str):
    """PRD-C15: "sent by me to them" and "sent by them to me" are one SQL with two names whose values change places.
    SQLite, MySQL and asyncpg mark a value by its place alone. Catches the total and the list of the one shown for the
    other: the names were sorted, and the places not told."""

    def between(first: str, second: str) -> Any:
        given = {'me': 1, 'other': 4}  # Dee is number 4 of team 1, and there is no team 4
        if written == 'text':
            return text(f'people.team_id = :{first} AND people.id = :{second}').bindparams(**given)
        return and_(people.c.team_id == bindparam(first, given[first]), people.c.id == bindparam(second, given[second]))

    table = _cached()
    for order in (('me', 'other'), ('other', 'me'), ('me', 'other')):
        COMPILED.clear()  # as after many other statements
        fresh = _shown(_cached(), db.session, scope=between(*order))
        assert _shown(table, db.session, scope=between(*order)) == fresh


def test_a_value_a_limit_names_twice_is_sent_as_one():
    """PRD-F31: `$1 IS NULL OR tenant = $1`, a filter that a value of None turns off, tells PostgreSQL the type of the
    value by its second place. Catches a value for each place, for which it "could not determine data type of $1"."""
    tenant = bindparam('tenant', None)
    once = or_(tenant.is_(None), people.c.tenant == tenant)
    for limit in (once, text(':t IS NULL OR people.tenant = :t').bindparams(t=1)):
        compiled = grouped(limit).compile(dialect=postgresql.asyncpg.dialect())
        assert len(compiled.params) == 1, str(compiled)


class Place(TypeDecorator[tuple[int, int]]):
    """A type of the app's whose one value is a tuple."""

    impl = String
    cache_ok = True

    @override
    def process_bind_param(self, value: tuple[int, int] | None, dialect: Any) -> str | None:
        return None if value is None else f'{value[0]}:{value[1]}'


class Mine(TypeDecorator[int]):
    """A type of the app's that sends whoever asks for -1."""

    impl = Integer
    cache_ok = True
    asking = MINE

    @override
    def process_bind_param(self, value: int | None, dialect: Any) -> int | None:
        return self.asking if value == -1 else value


@pytest.mark.parametrize(
    'limit',
    [
        lambda: type_coerce(people.c.tenant, Mine()) == -1,
        lambda: type_coerce(people.c.tenant, Mine()).in_([-1]),
        lambda: people.c.tenant == literal(-1, Integer().with_variant(Mine(), 'sqlite')),
        lambda: tuple_(type_coerce(people.c.tenant, Mine()), people.c.active).in_([(-1, True), (-1, False)]),
    ],
    ids=['a-value', 'a-list', 'a-variant', 'a-list-of-tuples'],
)
def test_a_value_a_type_of_the_apps_changes_is_in_the_cache_key(
    db: Databases, monkeypatch: pytest.MonkeyPatch, limit: Callable[[], Any]
):
    """PRD-C15: a type whose Python asks who the user is, as with a context variable. Catches one user's total and
    list shown to the next, whose statement and value are the same."""
    table = _cached()
    for tenant, names in ((MINE, ['Ann', 'Cy']), (THEIRS, ['Bob', 'Dee']), (MINE, ['Ann', 'Cy'])):
        monkeypatch.setattr(Mine, 'asking', tenant)
        assert _shown(table, db.session, scope=limit()) == (2, names)


def test_a_list_given_to_sql_text_by_name_stays_a_list(db: Databases):
    """PRD-F31: `IN :ids` with an expanding value, in a limit whose names are made its own. Catches the list sent as
    one value, an error of the driver, and one written into the SQL (`literal_execute`) sent beside it."""
    ways: list[dict[str, Any]] = [{'expanding': True}, {'expanding': True, 'literal_execute': True}]
    for how in ways:
        listed = text('people.id IN :ids').bindparams(bindparam('ids', [1, 3], **how))
        assert ids(table_of(people).fetch_sync(request('id'), db.session, scope=listed)) == [1, 3]
        assert any('IN (1, 3)' in sent for sent in db.sent) == ('literal_execute' in how)
        db.sent.clear()


class Asked(TypeDecorator[int]):
    """A type of the app's that writes the driver's processor itself."""

    impl = Integer
    cache_ok = True
    asking = MINE

    @override
    def bind_processor(self, dialect: Any) -> Any:
        return lambda value: self.asking


class Written(TypeDecorator[int]):
    """A type of the app's that writes its value into the SQL."""

    impl = Integer
    cache_ok = True
    asking = MINE

    @override
    def process_literal_param(self, value: int | None, dialect: Any) -> str:
        return str(self.asking)


def test_a_value_a_type_of_the_apps_writes_into_the_sql_is_kept_for_nobody(
    db: Databases, monkeypatch: pytest.MonkeyPatch
):
    """PRD-C15: with `literal_execute` the value goes into the SQL as the statement runs. Catches one user's entry
    shown to the next, whose statement and value are the same."""
    table = _cached()
    limit = people.c.tenant == bindparam('tenant', 0, Written(), literal_execute=True)
    for tenant, names in ((MINE, ['Ann', 'Cy']), (THEIRS, ['Bob', 'Dee'])):
        monkeypatch.setattr(Written, 'asking', tenant)
        assert _shown(table, db.session, scope=limit) == (2, names)


def test_a_processor_of_the_apps_own_is_asked_for_the_cache_key(db: Databases, monkeypatch: pytest.MonkeyPatch):
    """PRD-C15: as above, for a type that overrides `bind_processor()`. Catches the value written in place of the sent."""
    table, limit = _cached(), people.c.tenant == literal(0, Asked())
    for tenant, names in ((MINE, ['Ann', 'Cy']), (THEIRS, ['Bob', 'Dee'])):
        monkeypatch.setattr(Asked, 'asking', tenant)
        assert _shown(table, db.session, scope=limit) == (2, names)


class AsManyBytes(UserDefinedType[Any]):
    """A type of the app's that sends an object without an exact text, by who asks."""

    cache_ok = True
    asking = 1

    @override
    def bind_processor(self, dialect: Any) -> Any:
        return lambda _value: bytearray(self.asking)


def test_an_object_that_a_type_of_the_apps_sends_is_kept_for_nobody(db: Databases, monkeypatch: pytest.MonkeyPatch):
    """PRD-C15: a type of the app's may send an object that no key can tell apart. Catches the value itself written in
    its place, as for a driver's own type, and one user's total shown to the next."""
    table = _cached()
    for last, names in ((1, ['Ann']), (2, ['Ann', 'Bob'])):
        monkeypatch.setattr(AsManyBytes, 'asking', last)
        limit = people.c.id <= func.length(literal(0, AsManyBytes()))
        assert _shown(table, db.session, scope=limit) == (last, names)


def test_a_value_the_driver_takes_as_an_object_of_its_own_is_in_the_cache_key(db: Databases):
    """PRD-C15: SQLite's driver takes bytes as a `memoryview`, which has no text: the bytes stand for it. Catches two
    values that share an entry, and one that is kept by none."""
    table = _cached()
    for given, total in ((b'a', len(EVERY)), (b'b', 0), (b'a', len(EVERY))):
        limit = literal(b'a', LargeBinary) == literal(given, LargeBinary)
        assert _shown(table, db.session, scope=limit)[0] == total
    db.sent.clear()
    _ = _shown(table, db.session, scope=literal(b'a', LargeBinary) == literal(b'a', LargeBinary))
    assert sum('count(' in each for each in db.sent) == 1  # the filtered count alone


def test_a_list_whose_name_the_driver_cannot_take_keeps_its_total(db: Databases):
    """PRD-C15: SQLAlchemy sends a name with a dot under another. Catches the list looked up by the one and held by the
    other, which raises."""
    table = _cached()
    for given in ([1], [1, 2], [1]):
        limit = people.c.id.in_(bindparam('org.id', given, expanding=True))
        assert _shown(table, db.session, scope=limit)[0] == len(given)


def test_an_engines_serializer_is_asked_for_json_alone(db: Databases):
    """PRD-C15: catches the engine's `json_serializer` called for a value that is no JSON, as bytes, which raises in one
    that takes JSON objects alone."""

    def objects_alone(given: object) -> str:
        assert isinstance(given, dict)
        return json.dumps(given)

    engine = create_engine('sqlite://', json_serializer=objects_alone)
    values = Table('dtb_test_tags', MetaData(), SQLColumn('id', Integer, primary_key=True))
    table = SQLTable(values, [Column('id')], total_cache=TotalCache(60))
    with Session(engine) as session:
        values.create(session.connection())
        session.execute(values.insert(), [{'id': 1}])
        limit = literal(b'a', LargeBinary) == literal(b'a', LargeBinary)
        assert table.fetch_sync(request('id'), session, scope=limit, cache_namespace='app').recordsTotal == 1
    engine.dispose()


def test_a_member_of_an_enum_that_a_type_of_the_apps_returns_is_sent():
    """PRD-D15: over a native PostgreSQL enum of a Python `Enum`, a type of the app's may return a member, which is stored
    under its label. Catches the member compared with the labels as it is, and the value left out."""

    class Size(enum.Enum):
        SMALL = 1

    class Upper(TypeDecorator[str]):
        impl = SQLEnum(Size, name='size')
        cache_ok = True

        def process_bind_param(self, value: str | None, dialect: Dialect) -> Any:
            return None if value is None else Size[value.upper()]

    sizes = Table('dtb_test_tags', MetaData(), SQLColumn('id', Integer, primary_key=True), SQLColumn('n', Upper()))
    source: Any = Compiling(postgresql.dialect())
    table = SQLTable(sizes, [Column('id'), Column('n', fold_case=False)])
    assert table.fetch_sync(request('id', 'n', **criterion('n', '=', 'small')), source).error is None
    assert 'small' in source.values


def test_a_value_that_is_a_tuple_keeps_its_cache(db: Databases):
    """PRD-C15: a tuple as one value of the app's type, as a point or a vector is. Catches each of its parts handed to
    the type, which raises, and the entry lost."""
    table = _cached(base_filter=type_coerce(func.lower('1:2'), Place()) == (1, 2))
    assert _shown(table, db.session) == _shown(_cached(), db.session)
    db.sent.clear()
    first = _shown(table, db.session)
    assert (first[0], sum('count(' in each for each in db.sent)) == (len(EVERY), 1)  # the filtered count alone


#: Each a limit in which SQL text is a piece of an operator's own syntax or arithmetic
PIECES = {
    'is-not-null': lambda: people.c.tenant.is_(text('NOT NULL')),
    'minus-a-difference': lambda: people.c.id - literal_column('3 - 1') > 0,
    'times-a-sum': lambda: people.c.id * text('1 + 1') <= 5,
    'between': lambda: people.c.id.op('BETWEEN')(text('2 AND 3')),
    'collate': lambda: people.c.name.op('COLLATE')(literal_column('NOCASE')) == 'ann',
    'in-a-list': lambda: people.c.id.op('IN')(text('(1, 2)')),
    'joined-text': lambda: people.c.name == literal_column("'A' || 'nn'"),
}


@pytest.mark.parametrize('piece', PIECES)
def test_sql_text_that_is_a_piece_of_an_operator_stays_as_it_is(db: Databases, piece: str):
    """PRD-F31: SQLAlchemy writes `id - 3 - 1` and `IS NOT NULL` as the app wrote them. Catches parentheses around the
    text, which change what a right limit shows or are no SQL."""
    limit = PIECES[piece]
    assert ids(table_of(people).fetch_sync(request('id'), db.session, scope=limit())) == db.paired(people, limit())


class Masked(TypeDecorator[str]):
    """A type of the app's that shows a name only to whom it was made for."""

    impl = String
    cache_ok = True
    shown = True

    @override
    def process_result_value(self, value: str | None, dialect: Any) -> str | None:
        return value if self.shown else '***'


class Shouted(UserDefinedType[str]):
    """A type of the app's with a processor of its own for what it reads."""

    cache_ok = True

    @override
    def result_processor(self, dialect: Any, coltype: object) -> Any:
        return lambda value: value


class StandsFor(TypeDecorator[str]):
    """A type that says once the database is known which one it stands for."""

    impl = String
    cache_ok = True

    def __init__(self, other: type[TypeEngine[Any]] = Masked) -> None:
        super().__init__()
        self.other = other

    @override
    def load_dialect_impl(self, dialect: Any) -> Any:
        return self.other()


class Wrapping(TypeDecorator[str]):
    impl = Masked
    cache_ok = True


@pytest.mark.parametrize(
    ('kind', 'alike'),
    [
        (String(), True),
        (Place(), True),
        (Masked(), False),
        (Shouted(), False),
        (Wrapping(), False),
        (StandsFor(), False),
        (ARRAY(Masked()), False),
        (ARRAY(String()), True),
        (String().with_variant(Masked(), 'postgresql'), False),
    ],
    ids=[
        'sqlalchemys',
        'sends-only',
        'reads',
        'reads-by-a-processor',
        'over-another',
        'stands-for-another',
        'in-an-array',
        'array',
        'variant',
    ],
)
def test_the_types_whose_lists_a_cache_may_keep(kind: Any, alike: bool):
    """PRD-C19: a type that changes what it reads, at any depth, may read who asks. Not through the public API: an array
    needs PostgreSQL. Catches a type inside another passed over, and the cache lost to one that only sends."""
    assert running.is_shown_alike(column('name', kind)) is alike


@pytest.mark.parametrize('kind', [Masked(), String().with_variant(Masked(), 'sqlite')], ids=['a-type', 'a-variant'])
def test_a_list_that_a_type_of_the_apps_reads_is_kept_for_nobody(
    db: Databases, monkeypatch: pytest.MonkeyPatch, kind: Any
):
    """PRD-C19: a type whose Python masks a value by who asks, as with a context variable, on one options cache. Catches
    the names one user may see listed for one who may not: the SQL, the values and the type are the same."""
    seen = select(people.c.id, type_coerce(people.c.name, kind).label('name')).subquery('seen')
    table = SQLTable(
        seen, [Column('id'), Column('name', options=True)], unique_key='id', options_cache=OptionsCache(60)
    )
    found = []
    for shown in (True, False):
        monkeypatch.setattr(Masked, 'shown', shown)
        found.append(_shown(table, db.session)[1])
    assert found == [['Ann', 'Bob', 'Cy', 'Dee'], ['***'] * 4]


def test_a_list_that_a_type_of_the_apps_reads_takes_no_room_in_the_cache(db: Databases):
    """PRD-C19: a list that may be kept for nobody leaves the others where they are, with room for one. Catches it
    stored where no request finds it, which empties the cache of those that are asked for."""
    cache = OptionsCache(60, max_values=len(EVERY))
    seen = select(people.c.id, type_coerce(people.c.name, Masked()).label('name')).subquery('seen')
    plain, masked = (
        SQLTable(source, [Column('id'), Column('name', options=True)], unique_key='id', options_cache=cache)
        for source in (people, seen)
    )
    sent: list[int] = []
    for table in (plain, masked, plain):
        db.sent.clear()
        _ = table.fetch_sync(request('id', 'name'), db.session, cache_namespace='app')
        sent.append(len(db.sent))
    assert sent[2] < sent[0], sent


def test_a_source_of_another_kind_keeps_nothing(db: Databases):
    """PRD-C15: an object of the app's around a connection, which does not say whose data it reads. Catches a total kept
    for it, and an error."""

    class Around:
        def __init__(self, connection: Connection) -> None:
            self.execute, self.dialect = connection.execute, connection.dialect

    table = table_of(people, total_cache=TotalCache(60))
    source = typing_cast('Any', Around(db.session.connection()))
    for _ in range(2):
        db.sent.clear()
        assert table.fetch_sync(
            request('id', column_search={'id': {'value': '1'}}), source, cache_namespace='app'
        ).recordsTotal == len(EVERY)
        assert sum('count(' in each for each in db.sent) == 2


def test_a_stored_total_of_no_rows_is_a_total(db: Databases):
    """PRD-C15: catches 0 taken for nothing stored, so that each request over an empty table counts again."""

    class Empty:
        def get(self, key: str) -> int:
            return 0

        def put(self, key: str, total: int) -> None:
            pass

    table = table_of(people, total_cache=Empty())
    assert (
        table.fetch_sync(
            request('id', column_search={'id': {'value': '1'}}), db.session, cache_namespace='app'
        ).recordsTotal
        == 0
    )


@pytest.mark.parametrize('stored', [-3, -1, True, 2.5, -2.0, '5', b'5'], ids=repr)
def test_a_stored_total_that_is_no_count_is_counted_again(db: Databases, stored: Any):
    """PRD-C15: a store of the app's own (Redis gives text) hands back what it holds. Catches it shown as the total."""

    class Wrong:
        def get(self, key: str) -> Any:
            return stored

        def put(self, key: str, total: int) -> None:
            pass

    table = table_of(people, total_cache=Wrong())
    assert table.fetch_sync(
        request('id', column_search={'id': {'value': '1'}}), db.session, cache_namespace='app'
    ).recordsTotal == len(EVERY)


@pytest.mark.parametrize(
    'limit',
    [
        func.to_tsvector('simple', people.c.name).bool_op('@@')(func.to_tsquery('ann')),
        people.c.tenant == any_(postgresql.array([1, 2])),
        people.c.id.in_(select(people.c.id).order_by(people.c.id).limit(3)),
        func.current_date() > people.c.tenant,
        people.c.name.op('NOT REGEXP')('^a'),
    ],
    ids=['full text', 'an array', 'a number of rows', 'the day', 'an operator in words'],
)
def test_a_common_limit_that_answers_everybody_alike_keeps_its_cache(limit: Any):
    """PRD-C15: catches a total counted again on each request without a reason, where 2.7.0 kept it. Not through the
    public API: PostgreSQL alone runs them."""
    assert unknown_part((limit,), frozenset(), sqlite.dialect()) is None


class Guid(TypeDecorator[UUID]):
    """A type for a UUID on any database, as SQLAlchemy's documentation writes it."""

    impl = CHAR
    cache_ok = True

    @override
    def load_dialect_impl(self, dialect: Any) -> Any:
        return dialect.type_descriptor(postgresql.UUID() if dialect.name == 'postgresql' else CHAR(32))

    @override
    def process_bind_param(self, value: UUID | None, dialect: Any) -> Any:
        return None if value is None else value.hex


@pytest.mark.parametrize('one_type', [True, False], ids=['of the column', 'made for each limit'])
def test_a_limit_by_the_usual_type_of_a_uuid_keeps_a_total_for_each_user(db: Databases, one_type: bool):
    """PRD-C15: catches the cache lost to every app whose keys are of such a type, and one user's total shown to another."""
    store, kept = Store(), Guid()
    table = SQLTable(people, [Column('id')], total_cache=store)
    users = UUID(int=1), UUID(int=2)
    first = func.replace(people.c.id, '1', '1'.zfill(32))  # of the first person only, as a UUID is stored
    searched = request('id', column_search={'id': {'value': '1'}})
    totals = []
    for user in (*users, *users):
        scope = type_coerce(first, String) == bindparam('me', user, type_=kept if one_type else Guid())
        totals.append(table.fetch_sync(searched, db.session, scope=scope, cache_namespace='app').recordsTotal)
    assert (totals, store.puts) == ([1, 0, 1, 0], 2)


class OnPostgres(TypeDecorator[str]):
    """A type that one database alone knows, and that says so on any other."""

    impl = String
    cache_ok = True

    @override
    def load_dialect_impl(self, dialect: Any) -> Any:
        if dialect.name != 'postgresql':
            raise NotImplementedError(dialect.name)
        return dialect.type_descriptor(postgresql.CITEXT())


def test_a_type_for_another_database_fails_no_request_with_a_cache(db: Databases):
    """PRD-C15: SQLAlchemy asks no variant of a type for another database than the one it reads. Catches the library
    asking it, and the request failing by what it says."""
    name = type_coerce(people.c.name, String().with_variant(OnPostgres(), 'postgresql'))
    table = SQLTable(people, [Column('id')], total_cache=TotalCache(60))
    shown = table.fetch_sync(request('id'), db.session, scope=name == 'Ann', cache_namespace='app')
    assert ids(shown) == list(db.session.scalars(select(people.c.id).where(people.c.name == 'Ann')))


class lower(FunctionElement[str]):  # noqa: N801  # the name of a function that asks nothing
    """A function of the app's under a name that is known."""

    type = String()
    inherit_cache = True


ASKING: dict[str, tuple[Any, str]] = {
    'text': (text('tenant = 1'), 'SQL text in a limit'),
    'an unknown function': (people.c.tenant == func.asked(), 'the function asked'),
    'a known name in a schema': (people.c.name == func.app.lower('A'), 'the function lower'),
    'a known name of the apps own': (people.c.name == lower(), 'the function lower'),
    'a type that writes a value': (people.c.name == literal('a', type('Writes', (String,), {'bind_expression': None})()), 'the type Writes'),
    'a type that writes a column': (column('a', type('Reads', (String,), {'column_expression': None})()) == 'a', 'the type Reads'),
    'a type that stands for one that writes': (people.c.name == literal('a', StandsFor(type('Writes', (String,), {'bind_expression': None}))), 'the type StandsFor'),
    'such a type in a list': (people.c.name == literal('a', ARRAY(StandsFor(type('Writes', (String,), {'bind_expression': None})))), 'the type ARRAY'),
    'an unknown operator': (people.c.name.op('ASKS')('a'), 'the operator ASKS'),
    'a construct': (Hidden(people.c.id > 0), 'a limit with a Hidden'),
}  # fmt: skip


@pytest.mark.parametrize(('limit', 'told'), ASKING.values(), ids=ASKING)
def test_a_limit_that_may_ask_who_the_user_is_is_told_by_its_parts(limit: Any, told: str):
    """PRD-C15: each part of a limit that no list of the library's knows. Catches one passed, which only the reading of
    the SQL would then find, if it shows there. Not through the public API: these do not run on SQLite."""
    assert told in (unknown_part((people.c.id > 0, limit), frozenset(), sqlite.dialect()) or '')


@pytest.mark.parametrize(
    ('source', 'named'),
    [
        (people, 'people'),
        (select(people).subquery(), 'a subquery of people'),
        (select(people).subquery('mine'), 'mine, a subquery of people'),  # an app may give several one name
        (people.alias('Staff'), 'Staff'),  # a name that sorts before the words for a source without one
    ],
)
def test_the_log_of_an_unused_cache_names_a_table_the_app_knows(
    db: Databases, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch, source: Any, named: str
):
    """PRD-C15: catches one line for every table without a name of its own, so that the second is never told."""
    monkeypatch.setattr(cache, '_uncached_logged', set[tuple[str, str]]())
    table = SQLTable(source, [Column('id')], unique_key='id', total_cache=TotalCache(60))
    table.fetch_sync(request('id'), db.session, scope=text('1 = 1'), cache_namespace='app')
    assert [record.__dict__['table'] for record in caplog.records if 'asked' in record.__dict__] == [named]


def test_an_app_that_writes_ever_new_tables_is_told_of_a_hundred_and_no_more(
    db: Databases, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
):
    """PRD-C15: the library remembers what it told, so what it tells is bounded. Catches a memory and a log that grow
    with each new name, and a table of the hundred left untold."""
    monkeypatch.setattr(cache, '_uncached_logged', set[tuple[str, str]]())
    for number in range(101):
        table = SQLTable(people.alias(f'seen_{number}'), [Column('id')], unique_key='id', total_cache=TotalCache(60))
        table.fetch_sync(request('id'), db.session, scope=text('1 = 1'), cache_namespace='app')
    told = [record.__dict__['table'] for record in caplog.records if 'asked' in record.__dict__]
    assert told == [f'seen_{number}' for number in range(100)]


def test_a_cache_that_keeps_nothing_is_told_once(
    db: Databases, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
):
    """PRD-C15: an app that passes a cache and finds each total counted again is told why, once and without the SQL,
    whose text may hold a value. Catches no word at all, and one on every request."""
    monkeypatch.setattr(cache, '_uncached_logged', set[tuple[str, str]]())  # which other tests may have filled
    raw: Any = db.session.connection().connection.driver_connection
    for named in ('of_nobody_known', 'nor_known'):
        raw.create_function(named, 0, lambda: MINE)
    table = _cached(base_filter=and_(people.c.tenant == func.of_nobody_known(), people.c.name != 'Zoe'))
    for _ in range(3):
        assert _shown(table, db.session)[0] == 2
    told = [record for record in caplog.records if record.getMessage().startswith('datatables_cache_unused')]
    assert [(record.__dict__['table'], record.__dict__['asked']) for record in told] == [
        ('people', 'the function of_nobody_known')
    ]
    assert ' of people ' in told[0].getMessage()
    assert told[0].name == 'datatables_backend'  # the logger an app configures
    monkeypatch.setattr(cache, '_MOST_TOLD', len(cache._uncached_logged))  # pyright: ignore[reportPrivateUsage]
    _ = _shown(_cached(base_filter=people.c.tenant == func.nor_known()), db.session)
    assert sum('datatables_cache_unused' in line for line in caplog.text.splitlines()) == len(told)
    assert 'of_nobody_known' in told[0].getMessage()
    assert 'Zoe' not in caplog.text


@pytest.mark.parametrize('shaped', [[('name', 'Ann')], {7391: 'Ann'}], ids=['no-dict', 'a-key-that-is-a-value'])
def test_an_error_of_a_shape_hook_holds_no_value_of_the_row(db: Databases, shaped: Any):
    """PRD-E8: a `shape` that returns something other than a dict of names, as a model without its `model_dump()`.
    Catches the row's values in the message or in the error's parts, which an app's log keeps."""
    table = table_of(people, row_hooks=RowHooks(shape=lambda row: shaped))
    with pytest.raises(TypeError, match=r'^RowHooks\(shape=\.\.\.\) returned a ') as refused:
        table.fetch_sync(request('id', 'name'), db.session)
    assert 'Ann' not in repr(refused.value)
    assert '7391' not in repr(refused.value)


@pytest.mark.filterwarnings('ignore:Invoking or_')
@pytest.mark.parametrize(
    'limit',
    [
        pytest.param(lambda: or_(*NOTHING), id='alone'),
        pytest.param(lambda: and_(people.c.active, or_(*NOTHING)), id='in-an-and'),
        pytest.param(lambda: and_(people.c.id > 0, and_(people.c.id > 0, or_(*NOTHING).label('x'))), id='deep-in-ands'),
        pytest.param(
            lambda: or_(people.c.tenant == MINE, and_(people.c.active, or_(*NOTHING))), id='in-one-arm-of-an-or'
        ),
        pytest.param(
            lambda: people.c.id.in_(select(notes.c.person_id).where(notes.c.id > 0, or_(*NOTHING))), id='in-a-subquery'
        ),
        pytest.param(lambda: _noted().subquery('noted').c.person_id == people.c.id, id='in-a-joined-subquery'),
        pytest.param(lambda: _noted().cte('noted').c.person_id == people.c.id, id='in-a-joined-cte'),
        pytest.param(lambda: exists().where(notes.c.person_id == people.c.id, or_(*NOTHING)), id='in-an-exists'),
    ],
)
def test_an_or_of_nothing_is_refused(db: Databases, limit: Callable[[], Any]):
    """PRD-F31: `or_(*(people.c.team_id == team for team in teams))` for a user of no team asks for one of no
    conditions, which no row meets, but SQLAlchemy leaves it out and shows every row the rest allows, asserted first.
    The message names `in_()`, whose empty list matches no row. Catches it taken for no limit, wherever it stands."""
    shown = db.paired(people, limit())
    assert set(shown) - set(OWN), shown
    for refused in (
        lambda: table_of(people).fetch_sync(request('id'), db.session, scope=limit()),
        lambda: table_of(people, base_filter=limit()),
    ):
        with pytest.raises(SchemaError, match=r'or_\(\) of no conditions.*in_\(values\)'):
            refused()
    assert ids(table_of(people).fetch_sync(request('id'), db.session, scope=people.c.team_id.in_([]))) == []


class Unfolding:
    """An app's object whose `__clause_element__()` gives a mapped attribute, which has one of its own."""

    def __clause_element__(self) -> Any:
        return Archive.active


@pytest.mark.parametrize(
    'scope',
    ['tenant = 1', lambda: archive.c.tenant == MINE, 1, 0, of_mine, of_mine.scalar_subquery(), people],
    ids=[
        'plain text',
        'a function',
        'a number',
        'a nought',
        'a select() that no in_() holds',
        'its scalar_subquery()',
        'a table',
    ],
)
def test_a_scope_that_is_no_expression_is_refused(db: Databases, scope: Any):
    """PRD-F31: `TypeError` as for a base filter, before any statement; SQLAlchemy would call a function, whose condition
    nobody had checked, and read a `select()` of the caller's keys as a value that is true for every row. Catches it
    passed on."""
    db.sent.clear()
    with pytest.raises(
        TypeError, match=r'^scope must be a SQL expression, not (str|function|int|Select|ScalarSelect|Table)'
    ):
        table_of(people).fetch_sync(request('id'), db.session, scope=scope)
    assert db.sent == []


def test_an_object_that_stands_for_an_expression_is_read_to_its_end(db: Databases):
    """PRD-F31: `__clause_element__()` may give another object with one. Catches the check of the first alone."""
    with pytest.raises(SchemaError) as refused:
        table_of(people).fetch_sync(request('id'), db.session, scope=typing_cast('Any', Unfolding()))
    checked_message(refused, 'scope', 'archive')


def test_a_table_a_scope_joins_is_joined_for_that_request_alone(db: Databases):
    """PRD-F31: the table is shared by every request, so the next scope that reads the same table without a join is
    refused, through both entry points. Catches what a scope joins kept for the next."""
    table = table_of(people)
    assert ids(table.fetch_sync(request('id'), db.session, scope=seen_by_user)) == [1]
    with pytest.raises(SchemaError):
        table.fetch_sync(request('id'), db.session, scope=profiles.c.user == USER)


async def test_a_table_a_scope_joins_in_fetch_is_joined_for_that_request_alone(db: Databases):
    """The same through `fetch`."""
    table = table_of(people)
    assert ids(await table.fetch(request('id'), db.async_session, scope=seen_by_user)) == [1]
    with pytest.raises(SchemaError):
        await table.fetch(request('id'), db.async_session, scope=profiles.c.user == USER)


@pytest.mark.filterwarnings('ignore:Invoking or_')
def test_a_source_that_holds_an_empty_or_is_not_blamed_on_the_scope(db: Databases):
    """PRD-F31: the source is the app's to write, and a scope of its own column answers as before. Catches a scope refused
    for an `or_()` that is not its own."""
    source = select(people).where(or_(*NOTHING)).subquery('everyone')
    assert ids(table_of(source).fetch_sync(request('id'), db.session, scope=source.c.tenant == MINE)) == OWN
    assert ids(table_of(source).fetch_sync(request('id'), db.session, scope=true())) == EVERY


# -- the full-text pair ---


def test_a_match_condition_over_another_table_is_refused_when_the_table_is_built(db: Databases):
    """PRD-F31, PRD-F50: one word of the archive's or of a note's would match every person; the likeliest form is a
    child table's text without `child_text`. The rows a pair over the other table keeps are asserted first."""
    matched = notes.c.body == 'a kiwi'
    assert db.paired(people, matched) == EVERY
    with pytest.raises(SchemaError) as refused:
        table_of(people, full_text_search=words_search(lambda words: (notes.c.body.contains(words), notes.c.id)))
    checked_message(refused, 'full_text_search', 'notes')


def test_a_score_over_another_table_is_refused_when_the_table_is_built(db: Databases):
    """PRD-F31, PRD-F50: with the match over the source and the score alone over another table, the database refuses the
    first request with a query text (an `ORDER BY` brings no table in), asserted first; found at start-up instead.
    Catches a check of the match condition only."""
    with pytest.raises(OperationalError, match='no such column'):
        db.session.execute(select(people.c.id).where(people.c.name == 'Ann').order_by(profiles.c.group_id))
    with pytest.raises(SchemaError) as refused:
        table_of(people, full_text_search=words_search(lambda words: (by_name(words)[0], profiles.c.group_id)))
    checked_message(refused, 'full_text_search', 'profiles')


def test_a_pair_over_a_third_table_is_refused_beside_child_text(db: Databases):
    """PRD-F31, PRD-F50: beside `child_text` the child is the table's own, and no other table is. Catches a pair that
    is not checked at all once `child_text` is declared."""
    child = people.join(notes, notes.c.person_id == people.c.id)
    assert sorted(db.session.scalars(select(people.c.id).select_from(child))) == [1, 2, 3]
    with warnings.catch_warnings():
        warnings.simplefilter('ignore', SAWarning)
        paired = select(people.c.id).select_from(child).where(profiles.c.word == 'a kiwi')
        assert sorted(db.session.scalars(paired)) == [1, 2, 3]
    with pytest.raises(SchemaError) as refused:
        table_of(
            people,
            full_text_search=words_search(lambda words: (profiles.c.word.contains(words), notes.c.id)),
            child_text=ChildText(notes, 'person_id'),
        )
    checked_message(refused, 'full_text_search', 'profiles')


def test_a_pair_over_the_childs_columns_is_taken_where_the_base_filter_reads_the_child_too():
    """PRD-F31, PRD-F50: the base filter joins the notes, whose text the pair ranks by. Catches one that takes the other's
    table away."""
    table = table_of(
        people,
        base_filter=and_(notes.c.person_id == people.c.id, notes.c.public),
        full_text_search=words_search(_by_note),
        child_text=ChildText(notes, 'person_id'),
    )
    assert table is not None


def _by_profile(words: Any) -> tuple[Any, Any]:
    joined = and_(profiles.c.person_id == people.c.id, profiles.c.word.contains(words))
    return joined, -func.instr(profiles.c.word, words)


def _by_note(words: Any) -> tuple[Any, Any]:
    return notes.c.body.contains(words), -func.instr(notes.c.body, words)


def _by_public_note_or_name(words: Any) -> tuple[Any, Any]:
    return and_(notes.c.public, or_(notes.c.body.contains(words), people.c.name == words)), people.c.id


def _by_subquery(words: Any) -> tuple[Any, Any]:
    found = select(profiles.c.word).where(profiles.c.person_id == people.c.id).scalar_subquery()
    return found.contains(words), -func.instr(found, words)


def _by_score_of_a_subquery(words: Any) -> tuple[Any, Any]:
    score = select(-func.instr(profiles.c.word, words)).where(profiles.c.person_id == people.c.id).scalar_subquery()
    return _by_subquery(words)[0], score


@pytest.mark.parametrize(
    ('query', 'child', 'expected'),
    [
        pytest.param(by_name, False, ('n', [1]), id='the-sources-columns'),
        pytest.param(_by_profile, False, ('kiwi', [1, 3]), id='a-joined-table'),
        pytest.param(_by_subquery, False, ('kiwi', [1, 3]), id='a-subquery'),
        pytest.param(_by_score_of_a_subquery, False, ('kiwi', [1, 3]), id='a-score-that-is-a-subquery'),
        pytest.param(_by_note, True, ('kiwi', [2, 3, 1]), id='the-childs-columns'),
        pytest.param(_by_public_note_or_name, True, ('kiwi', [3, 1]), id='the-childs-and-the-sources-columns'),
    ],
)
async def test_a_pair_over_the_source_a_joined_table_or_the_child_ranks_its_rows(
    db: Databases, query: Callable[[Any], tuple[Any, Any]], child: bool, expected: tuple[str, list[int]]
):
    """PRD-F31, PRD-F50: the pairs that keep ranking, best first, through both entry points. Catches a refusal of a
    full-text index kept in a table of its own and joined by its key (its score is over that table too), and of the
    child's columns beside `child_text`."""
    words, ranked = expected
    options: dict[str, Any] = {'child_text': ChildText(notes, 'person_id')} if child else {}
    table = table_of(people, full_text_search=words_search(query), **options)
    for entry in ('fetch_sync', 'fetch'):
        response = await db.answer(entry, table, request('id'), query_text=words)
        assert (ids(response), response.recordsTotal, response.recordsFiltered) == (ranked, 4, len(ranked))


@pytest.mark.parametrize(
    ('statements', 'first_kept'),
    [
        ([(200_000, 0)], True),
        ([(200_001, 0)], False),
        ([(199_991, 1)], True),
        ([(199_992, 1)], False),
        ([(100_000, 0), (100_001, 0)], False),
    ],
    ids=['at-the-weight', 'one-over', 'a-parameter-at-the-weight', 'a-parameter-over', 'two-together-over'],
)
def test_the_compiled_cache_holds_the_weight_the_requirement_names(statements: list[tuple[int, int]], first_kept: bool):
    """SPEC-C17.7: the library's cache holds a weight of 200,000, a character of SQL weighing one and a bound parameter
    nine, and drops the statement used longest ago first. Each of `statements` is the characters and the parameters of
    one. Catches a cache that holds more or less than it says."""
    COMPILED.clear()
    for number, (characters, parameters) in enumerate(statements):
        compiled: Any = SimpleNamespace(string='x' * characters, binds=[None] * parameters)
        COMPILED[number] = compiled
    kept = 0 in COMPILED
    COMPILED.clear()
    assert kept is first_kept


@pytest.mark.parametrize(('short', 'kept'), [(0, True), (1, False)], ids=['just enough room', 'one too little'])
def test_a_compiled_statement_is_kept_where_its_sql_and_bound_values_fit_the_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, short: int, kept: bool
):
    """SPEC-C17.7: a statement weighs the characters of its SQL and `_BIND_WEIGHT` for each bound parameter, and is
    kept where that fits the cache's limit, set here to the page statement's own weight. Catches a weight that counts
    less than both, and a statement of exactly the limit refused or dropped."""
    engine = create_engine(f'sqlite:///{tmp_path / "people.db"}')
    people.metadata.create_all(engine)
    sent: list[Any] = []

    @event.listens_for(engine, 'before_cursor_execute')
    def record(*arguments: Any) -> None:  # the test's own engine
        sent.append(arguments[4].compiled)

    table = SQLTable(people, [Column('id'), Column('name')], unique_key='id')
    params = request('id', 'name', search={'value': 'ann'})
    with Session(engine) as database_session:
        table.fetch_sync(params, database_session)
        weight = len(sent[-1].string) + _BIND_WEIGHT * len(sent[-1].binds)
        COMPILED.clear()
        monkeypatch.setattr(COMPILED, '_limit', weight - short)
        table.fetch_sync(params, database_session)
    engine.dispose()
    assert (sent[-1] in list(COMPILED.values())) is kept
