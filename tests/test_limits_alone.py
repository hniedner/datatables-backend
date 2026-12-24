"""One limit alone means what SQLAlchemy says it means (PRD-F31): with a base filter or a scope and nothing beside it,
`SQLTable` shows and counts the rows that ``select(key).select_from(source).where(limit)`` reads. The library writes a
limit in parentheses and gives its values names of their own (tests/test_limits_sql.py holds why); this module holds
that it changes no right limit in doing so.

Each of `FORMS` is a way an app writes a condition of one user, so two users share one table, its total cache and its
options cache, and each must be answered as without a cache (PRD-C15, PRD-C19). The kinds of tests/test_limits_sql.py
are held to SQLAlchemy too. It runs on SQLite in memory on every leg.
"""

from collections.abc import Callable
from collections.abc import Iterator
from dataclasses import dataclass
import json
from typing import Any
from typing import override

import pytest
from sqlalchemy import Boolean
from sqlalchemy import Column as SQLColumn
from sqlalchemy import Connection
from sqlalchemy import Integer
from sqlalchemy import MetaData
from sqlalchemy import String
from sqlalchemy import Table
from sqlalchemy import and_
from sqlalchemy import bindparam
from sqlalchemy import case
from sqlalchemy import cast
from sqlalchemy import collate
from sqlalchemy import exists
from sqlalchemy import extract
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
from sqlalchemy.ext.hybrid import hybrid_method
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import aliased
from sqlalchemy.orm import foreign
from sqlalchemy.orm import registry
from sqlalchemy.orm import relationship
from sqlalchemy.types import TypeDecorator

from datatables_backend import Column
from datatables_backend import OptionsCache
from datatables_backend import TotalCache
from datatables_backend.sqlalchemy import SQLTable

from .conftest import request
from .limit_kinds import SIX_ROWS
from .limit_kinds import written
from .test_limits_sql import JOINS
from .test_limits_sql import OF_SQLITE
from .test_limits_sql import PORTABLE
from .test_limits_sql import SEEDS
from .test_limits_sql import Leg
from .test_limits_sql import docs
from .test_limits_sql import filled
from .test_limits_sql import memory_leg
from .test_limits_sql import shares
from .test_limits_sql import store_of
from .test_sql_vector import precondition

# -- the app's own: a table of a reserved name, mapped classes and a type whose values are lists ---

app_metadata = MetaData()
user = Table(
    'user',
    app_metadata,
    SQLColumn('id', Integer, primary_key=True, autoincrement=False),
    SQLColumn('order', Integer),
    SQLColumn('chief', Integer),
)
#: Each user's order and chief: 1 leads 2, and 2 leads 3
USERS = [{'id': 1, 'order': 1, 'chief': None}, {'id': 2, 'order': 2, 'chief': 1}, {'id': 3, 'order': 2, 'chief': 2}]


class Doc:
    tenant: Any = None
    owner: Any = None
    writer: Any = None
    shares: Any = None

    @hybrid_property
    def rank(self) -> Any:
        return self.tenant * 10 + self.owner

    @hybrid_method
    def seen_by(self, reader: int) -> Any:
        return (self.tenant == reader) | (self.owner == reader)


class User:
    order: Any = None


class Share:
    reader: Any = None


mapped = registry()
mapped.map_imperatively(User, user)
mapped.map_imperatively(Share, shares)
mapped.map_imperatively(
    Doc,
    docs,
    properties={
        'writer': relationship(User, primaryjoin=foreign(docs.c.owner) == user.c.id, viewonly=True),
        'shares': relationship(Share, primaryjoin=docs.c.id == foreign(shares.c.shared_id), viewonly=True),
    },
)


class Listed(TypeDecorator[Any]):
    """A column of the app's own type, whose values are lists or tuples, stored as JSON text."""

    impl = String
    cache_ok = True

    @override
    def process_bind_param(self, value: Any, dialect: Any) -> str | None:
        return None if value is None else json.dumps(list(value))


# -- the forms ---


@dataclass(frozen=True)
class On:
    """What a limit names a column by: the source's column, and the mapped class read from the source."""

    source: Any

    def __call__(self, name: str) -> Any:
        return self.source.c[name]

    @property
    def doc(self) -> Any:
        return Doc if self.source is docs else aliased(Doc, self.source)


def _shared(*conditions: Any) -> Any:
    return select(shares.c.shared_id).where(*conditions)


def _led_by(on: On, chief: int) -> Any:
    """The rows whose owner is ``chief`` or led by them, however far: a recursive CTE."""
    led = select(user.c.id).where(user.c.id == chief).cte('led', recursive=True)
    led = led.union_all(select(user.c.id).where(user.c.chief == led.c.id))
    return on('owner').in_(select(led.c.id))


def _counted_to(on: On, last: int) -> Any:
    numbers = select(literal(1).label('number')).cte('numbers', recursive=True)
    numbers = numbers.union_all(select(numbers.c.number + 1).where(numbers.c.number < last))
    return on('owner').in_(select(numbers.c.number))


def _first_reader(on: On, reader: int) -> Any:
    ranked = select(
        shares.c.shared_id,
        func.row_number().over(partition_by=shares.c.shared_id, order_by=shares.c.reader).label('place'),
        shares.c.reader,
    ).subquery('ranked')
    return on('id').in_(select(ranked.c.shared_id).where(ranked.c.place == 1, ranked.c.reader == reader))


#: How an app writes the limit of the user ``u``, who is 1 or 2
FORMS: dict[str, Callable[[On, int], Any]] = {
    # SQL text that is a piece of an operator
    'is not null': lambda on, u: on('tenant').is_(text(('NOT NULL', 'NULL')[u - 1])),
    'a difference': lambda on, u: on('owner') - literal_column(f'{u} - 1') > 0,
    'a product': lambda on, u: on('owner') * literal_column(f'{u} + 1') == 4,
    'between': lambda on, u: on('owner').op('BETWEEN')(text(f'{u} AND 2')),
    'not between': lambda on, u: on('owner').op('NOT BETWEEN')(text(f'{u} AND 2')),
    'in a list': lambda on, u: on('tenant').op('IN')(text(f'({u}, 9)')),
    'in a list, by bool_op': lambda on, u: on('tenant').bool_op('IN')(literal_column(f'({u}, 9)')),
    'like with an escape': lambda on, u: on('s').op('LIKE')(text(("'%/r%' ESCAPE '/'", "'a%' ESCAPE '/'")[u - 1])),
    'collate by op': lambda on, u: on('s').op('COLLATE')(text('NOCASE')) == ('red', 'a')[u - 1],
    'collate': lambda on, u: collate(on('s'), 'NOCASE') == ('RED', 'A')[u - 1],
    'a text of a colon and a percent sign': lambda on, u: text(f"tenant = {u} AND '\\:x' <> '%' AND 5 % 3 = 2"),
    'a text argument': lambda on, u: func.date(on('d'), text(f"'+{u} day'")) >= '2024-03-06',
    'text beside a value': lambda on, u: literal_column(f'tenant + {u}') == 3,
    'an or in a comparison': lambda on, u: literal_column(f'(tenant = {u} OR owner = 3)').is_(true()),
    'text in a case': lambda on, u: case((text(f'tenant = {u} OR owner = 3'), 1), else_=0) == 1,
    'text in a function': lambda on, u: func.coalesce(literal_column(f'tenant = {u} OR owner = 3'), 0) == 1,
    'text as a join': lambda on, u: on('id').in_(
        select(shares.c.shared_id).join(user, text(f'"user".id = reader AND "user"."order" = {u}'))),
    # values
    'a list as a value': lambda on, u: type_coerce(on('tags'), Listed) == [u + 1, u + 2],
    'a tuple as a value': lambda on, u: type_coerce(on('tags'), Listed) == (u + 1, u + 2),
    'a list by name': lambda on, u: type_coerce(on('tags'), Listed) == bindparam('id', [u + 1, u + 2], Listed),
    'lists in a list': lambda on, u: type_coerce(on('tags'), Listed).in_([[u + 1, u + 2], [0, 1]]),
    'tuples': lambda on, u: tuple_(on('tenant'), on('owner')).in_([(u, 1), (u, 2)]),
    'tuples by name': lambda on, u: tuple_(on('tenant'), on('owner')).in_(bindparam('id', [(u, 1), (u, 2)], expanding=True)),
    'tuples of a select': lambda on, u: tuple_(on('id'), literal(u)).in_(select(shares.c.shared_id, shares.c.reader)),
    'a tuple': lambda on, u: tuple_(on('tenant'), on('owner')) == tuple_(literal(u), literal(3)),
    'a callable': lambda on, u: on('tenant') == bindparam('id', callable_=lambda: u, type_=Integer),
    'a callable in a select': lambda on, u: on('id').in_(_shared(shares.c.reader == bindparam('id', callable_=lambda: u))),
    'params of a text': lambda on, u: text('tenant = :id').bindparams(id=0).params(id=u),
    'params of a select': lambda on, u: on('id').in_(_shared(shares.c.reader == bindparam('id')).params(id=u)),
    'params of a condition': lambda on, u: and_(on('tenant') == bindparam('id', 0), on('owner') > 1).params(id=u),
    'a name given twice': lambda on, u: or_(on('tenant') == bindparam('id', u), on('owner') == bindparam('id', u)),
    'a value written out': lambda on, u: on('tenant') == bindparam('id', u, literal_execute=True),
    'an expanding name': lambda on, u: on('owner').in_(bindparam('id', [u, 3], expanding=True)),
    # expressions
    'a case': lambda on, u: case((on('owner') == 1, on('tenant')), (on('owner') == 2, literal(2)), else_=1) == u,
    'a case by value': lambda on, u: case({1: 2, 2: 1}, value=on('tenant'), else_=0) == u,
    'a cast': lambda on, u: cast(on('tenant'), String) == str(u),
    'a cast condition': lambda on, u: cast(on('tenant') == u, Boolean),
    'a remainder': lambda on, u: on('owner') % 3 == u,
    'bits': lambda on, u: on('owner').op('&')(u) == u,
    'a date part': lambda on, u: extract('day', on('d')) == u,
    'a negation': lambda on, u: not_(or_(on('tenant') == u, on('owner') == 3)),
    'a negated between': lambda on, u: ~on('owner').between(u, 2),
    'a comparison with true': lambda on, u: (on('tenant') == u).is_(True),
    'distinct from': lambda on, u: on('tenant').is_distinct_from(u),
    'a text pattern': lambda on, u: on('s').icontains(('RED', 'b')[u - 1], autoescape=True),
    'a regular expression': lambda on, u: on('s').regexp_match(('^r', 'b$')[u - 1]),
    # subqueries
    'a table named user': lambda on, u: on('owner').in_(select(user.c.id).where(user.c.order == u)),
    'a joined table named user': lambda on, u: and_(user.c.id == on('owner'), user.c.order == u),
    'an alias named order': lambda on, u: exists().where(
        (order := user.alias('order')).c.id == on('owner'), order.c.order == u),
    'a recursive cte': _led_by,
    'a recursive cte of numbers': _counted_to,
    'a window': _first_reader,
    'a union': lambda on, u: on('id').in_(_shared(shares.c.reader == u).union(select(docs.c.id).where(docs.c.tenant == u))),
    'a not in': lambda on, u: on('id').not_in(_shared(shares.c.reader == u)),
    'an exists': lambda on, u: exists().where(shares.c.shared_id == on('id'), shares.c.reader == u),
    'a scalar': lambda on, u: on('owner') == select(func.max(user.c.id)).where(user.c.order == u).scalar_subquery(),
    'an aggregate with a filter': lambda on, u: select(func.count().filter(shares.c.reader == u)).where(
        shares.c.shared_id == on('id')).scalar_subquery() > 0,
    'a having': lambda on, u: on('id').in_(_shared().group_by(shares.c.shared_id).having(func.count() == u)),
    'a select of the table itself': lambda on, u: on('owner').in_(
        select((twin := docs.alias()).c.owner).where(twin.c.tenant == u, twin.c.pinned)),
    # the ORM
    'an attribute': lambda on, u: on.doc.tenant == u,
    'a hybrid property': lambda on, u: on.doc.rank < u * 10 + 3,
    'a hybrid method': lambda on, u: on.doc.seen_by(u),
    'has': lambda on, u: on.doc.writer.has(User.order == u),
    'has not': lambda on, u: ~on.doc.writer.has(User.order == u),
    'any': lambda on, u: on.doc.shares.any(Share.reader == u),
    'any by keyword': lambda on, u: on.doc.shares.any(reader=u),
}  # fmt: skip
SOURCES: dict[str, Callable[[], Any]] = {
    'table': lambda: docs,
    'alias': lambda: docs.alias('shown'),
    'subquery': lambda: select(docs).subquery('group'),  # a reserved word
    'cte': lambda: select(docs).cte('kept'),
}


@pytest.fixture(scope='module')
def leg() -> Iterator[Leg]:
    with memory_leg() as opened:
        with opened.engine.begin() as connection:
            app_metadata.create_all(connection)
            connection.execute(user.insert(), USERS)
            filled(connection, store_of(SIX_ROWS, SEEDS))
        yield opened


def by_sqlalchemy(connection: Connection, source: Any, limit: Any) -> list[int]:
    """The ids SQLAlchemy itself reads under the limit, without the library. One of a name of its own, `.params()` among
    them, is read in a statement of its own cache."""
    read = select(source.c.id).select_from(source).where(limit).order_by(source.c.id)
    return list(connection.scalars(read, execution_options={'compiled_cache': None}))


COLUMNS = [Column('id'), Column('s', options=True), Column('n', options=True)]
#: Every row, and a search with the lists of the panes, whose totals are the limit's
WHOLE = request('id', 's', 'n', length=50)
LISTED = request('id', 's', 'n', length=50, search={'value': 'e'}, searchPanes_options={'viewCount': True})


#: `.params()` on a condition copies the subquery its columns are of, so SQLAlchemy pairs the two and the library refuses
#: the limit; SQLAlchemy 2.1 deprecates it
REFUSED = {('params of a condition', 'subquery')}


@pytest.mark.parametrize(
    ('form', 'place'), [(form, place) for form in FORMS for place in SOURCES if (form, place) not in REFUSED]
)
@pytest.mark.filterwarnings('ignore::sqlalchemy.exc.SADeprecationWarning')  # `.params()` on a condition
def test_a_limit_alone_shows_what_sqlalchemy_reads_and_a_shared_cache_changes_nothing(leg: Leg, form: str, place: str):
    """PRD-F31, PRD-C15, PRD-C19: as a scope and as a base filter, for two users in turn. Catches parentheses that change
    a piece of an operator's syntax (`BETWEEN (1 AND 2)`), a value lost or taken for another when it is given a name of
    its own, and a total or a list of the first user shown to the second."""
    source = SOURCES[place]()
    on = On(source)
    caches: dict[str, Any] = {'total_cache': TotalCache(600), 'options_cache': OptionsCache(600)}
    shared, alone = (SQLTable(source, COLUMNS, unique_key='id', **options) for options in (caches, {}))
    shown: list[list[int]] = []
    with leg.engine.connect() as connection:
        for u in (1, 2, 1):
            ids = by_sqlalchemy(connection, source, FORMS[form](on, u))
            limited = SQLTable(source, COLUMNS, unique_key='id', base_filter=FORMS[form](on, u), **caches)
            answers = [
                *(table.fetch_sync(WHOLE, connection, scope=FORMS[form](on, u)) for table in (shared, alone)),
                limited.fetch_sync(WHOLE, connection),
            ]
            for answer in answers:
                counted = (answer.recordsTotal, answer.recordsFiltered)
                assert ([row['id'] for row in answer.data], counted) == (ids, (len(ids), len(ids)))
            uncached = alone.fetch_sync(LISTED, connection, scope=FORMS[form](on, u))
            assert shared.fetch_sync(LISTED, connection, scope=FORMS[form](on, u)) == uncached
            assert limited.fetch_sync(LISTED, connection) == uncached
            shown.append(ids)
    precondition(shown[0] != shown[1], f'the form shows both users the same rows: {shown[0]}')


#: The kinds whose own limit the library writes otherwise than SQLAlchemy, as the CHANGELOG says of 2.8.2: SQL text with
#: an OR that is one of two conditions of a `where()`
CORRECTED = {'text in a subquery'}
KINDS = {**PORTABLE, **OF_SQLITE}


@pytest.mark.parametrize('place', SOURCES)
@pytest.mark.parametrize('kind', [name for name in KINDS if name not in CORRECTED])
@pytest.mark.filterwarnings('ignore::sqlalchemy.exc.SAWarning')  # the rows of a function, joined by its argument
def test_a_kind_of_limit_alone_shows_what_sqlalchemy_reads(leg: Leg, kind: str, place: str):
    """PRD-F31: the kinds the property of tests/test_limits_sql.py joins, each alone. Catches a predicate there and a
    rewriting by the library that agree on another meaning than SQLAlchemy's."""
    source = SOURCES[place]()
    limits = [written(limit, KINDS, JOINS, On(source)) for limit in (kind, kind, kind)]
    with leg.engine.connect() as connection:
        ids = by_sqlalchemy(connection, source, limits[0])
        answers = [
            SQLTable(source, COLUMNS, unique_key='id').fetch_sync(WHOLE, connection, scope=limits[1]),
            SQLTable(source, COLUMNS, unique_key='id', base_filter=limits[2]).fetch_sync(WHOLE, connection),
        ]
    for answer in answers:
        assert ([row['id'] for row in answer.data], answer.recordsTotal, answer.recordsFiltered) == (
            ids,
            len(ids),
            len(ids),
        )
