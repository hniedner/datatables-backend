"""An app's own limit by the last or the first day there is (PRD-F31), which asyncpg sends as PostgreSQL's `infinity` or
`-infinity`: with rows that hold the plain day it shows what it is to hide, and rows that asyncpg stored hold `infinity`,
where the day written as SQL text is the one that is wrong. No one can tell the two kinds of rows apart, so through
asyncpg a limit is refused unless it is right for both, and through every other driver it is answered.

Each form of a limit stands beside the ids it keeps, read off `DOCS` by hand. The tests of asyncpg run on the leg whose
DTB_SQL_ASYNC_URL names it, the others on every leg of PostgreSQL and on SQLite. The tables are this module's own
(``dtb_test_last_...``), created in a transaction that no test commits.
"""

from collections import deque
from collections.abc import Callable
from datetime import UTC
from datetime import date
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from enum import IntFlag
import operator
from random import Random
import time
from typing import Any
from typing import ClassVar

import pytest
from sqlalchemy import Boolean
from sqlalchemy import Column as SQLColumn
from sqlalchemy import ColumnElement
from sqlalchemy import Date
from sqlalchemy import DateTime
from sqlalchemy import ForeignKey
from sqlalchemy import Integer
from sqlalchemy import Label
from sqlalchemy import MetaData
from sqlalchemy import Select
from sqlalchemy import String
from sqlalchemy import Table
from sqlalchemy import TypeDecorator
from sqlalchemy import and_
from sqlalchemy import bindparam
from sqlalchemy import case
from sqlalchemy import cast
from sqlalchemy import column
from sqlalchemy import event
from sqlalchemy import exists
from sqlalchemy import false
from sqlalchemy import func
from sqlalchemy import literal
from sqlalchemy import literal_column
from sqlalchemy import not_
from sqlalchemy import or_
from sqlalchemy import select
from sqlalchemy import text
from sqlalchemy import tuple_
from sqlalchemy import type_coerce
from sqlalchemy import union_all
from sqlalchemy import values
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import DATERANGE
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import Range
from sqlalchemy.dialects.postgresql import array
from sqlalchemy.engine import Dialect
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError
from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import StatementError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import Session
from sqlalchemy.orm import aliased
from sqlalchemy.orm import column_property
from sqlalchemy.orm import registry
from sqlalchemy.orm import relationship
from sqlalchemy.orm import with_loader_criteria
from sqlalchemy.sql import operators
from sqlalchemy.sql.elements import BooleanClauseList
from sqlalchemy.sql.visitors import InternalTraversal
from sqlalchemy.types import NullType

from datatables_backend import Column
from datatables_backend import DTResponse
from datatables_backend import FullTextSearch
from datatables_backend import SchemaError
from datatables_backend import VectorSearch
from datatables_backend.sqlalchemy import ChildText
from datatables_backend.sqlalchemy import ChildVectors
from datatables_backend.sqlalchemy import SQLTable

from .conftest import SQL_URLS
from .conftest import Vector
from .conftest import columncontrol_list
from .conftest import criterion
from .conftest import request

ASYNCPG = bool(SQL_URLS[1]) and make_url(SQL_URLS[1]).get_driver_name() == 'asyncpg'
ON_ASYNCPG = pytest.mark.skipif(not ASYNCPG, reason='only asyncpg sends the last and the first day as infinity')

# -- the rows ---

END, BEGIN = date.max, date.min
LAST_MOMENT, FIRST_MOMENT = datetime.max, datetime.min
JAN, FIFTH, SIXTH = date(2024, 1, 1), date(2024, 3, 5), date(2024, 3, 6)

metadata = MetaData()


class Code(TypeDecorator[str]):
    """Text of the app's, as SQLModel declares every text."""

    impl = String
    cache_ok = True

    def load_dialect_impl(self, dialect: Dialect) -> Any:
        return dialect.type_descriptor(String(40))


docs = Table(
    'dtb_test_last_docs',
    metadata,
    SQLColumn('id', Integer, primary_key=True, autoincrement=False),
    SQLColumn('since', Date),
    SQLColumn('until', Date),
    SQLColumn('at', DateTime),
    SQLColumn('at_tz', DateTime(timezone=True)),
    SQLColumn('note', String(40)),
    SQLColumn('code', Code),
    SQLColumn('9999-12-31', Integer),
)
kids = Table(
    'dtb_test_last_kids',
    metadata,
    SQLColumn('id', Integer, primary_key=True, autoincrement=False),
    SQLColumn('doc_id', Integer, ForeignKey(docs.c.id)),
    SQLColumn('until', Date),
    SQLColumn('note', String(40)),
)


class AsDay(TypeDecorator[str]):
    """Text of the app's that the database is told to read as a day."""

    impl = String
    cache_ok = True

    def bind_expression(self, bindparam: Any) -> Any:
        return cast(bindparam, Date)


class ToDay(TypeDecorator[datetime]):
    """A moment of the app's that the database is told to cut to its day."""

    impl = DateTime
    cache_ok = True

    def bind_expression(self, bindparam: Any) -> Any:
        return func.date_trunc('day', bindparam)


class CutToDay(TypeDecorator[datetime]):
    """A moment of the app's over a column that holds days."""

    impl = DateTime
    cache_ok = True

    def bind_expression(self, bindparam: Any) -> Any:
        return cast(bindparam, Date)


_by_moment = Table(docs.name, MetaData(), SQLColumn('id', Integer), SQLColumn('until', CutToDay)).alias('by_moment')
_by_text = Table(docs.name, MetaData(), SQLColumn('id', Integer), SQLColumn('until', AsDay)).alias('by_text')


#: One value and one expression of the app's, which a hybrid property hands on as copies
SAME_END = literal(date.max)
SAME_OPEN_END = func.coalesce(docs.c.until, SAME_END)


class Doc:
    id: Any = None
    until: Any = None
    kids: Any = None
    lasting: Any = None
    marked: Any = None
    called: Any = None
    shown_open: Any = None

    @hybrid_property
    def is_open(self) -> Any:
        return self.until == date.max

    @hybrid_property
    def no_end(self) -> Any:
        return SAME_END

    @hybrid_property
    def open_end(self) -> Any:
        return SAME_OPEN_END


class EndMark(TypeDecorator[date]):
    """A day of the app's, whose mark for "no end" is 2000-01-01, stored as the last day."""

    impl = Date
    cache_ok = True

    def process_bind_param(self, value: date | None, dialect: Dialect) -> date | None:
        return date.max if value == date(2000, 1, 1) else value


class Kid:
    until: Any = None


_mapped = registry()
_mapped.map_imperatively(Kid, kids)
_mapped.map_imperatively(
    Doc,
    docs,
    properties={
        'kids': relationship(Kid),
        'shown_open': column_property(docs.c.until == date.max),
        'lasting': relationship(
            Kid, primaryjoin=and_(kids.c.doc_id == docs.c.id, kids.c.until != date.max), viewonly=True
        ),
        # values that SQLAlchemy names anew each time it writes the statement
        'marked': relationship(
            Kid,
            primaryjoin=and_(kids.c.doc_id == docs.c.id, kids.c.until != literal(date(2000, 1, 1), EndMark)),
            viewonly=True,
        ),
        'called': relationship(
            Kid,
            primaryjoin=and_(
                kids.c.doc_id == docs.c.id,
                kids.c.until != bindparam('called', callable_=lambda: date.max, type_=Date(), unique=True),
            ),
            viewonly=True,
        ),
    },
)

LAST, FIRST = '9999-12-31', '0001-01-01'
LATEST, EARLIEST = '9999-12-31 23:59:59.999999', '0001-01-01 00:00:00.000000'
#: (id, since, until, at), and `at_tz` holds `at`; row 4's moment is midnight of the last day, not the last moment
DOCS = [
    (1, FIRST, '2024-03-05', EARLIEST),
    (2, '2024-01-01', '2024-03-06', '2024-03-06 12:00:00.000000'),
    (3, FIRST, LAST, LATEST),
    (4, '2025-01-01', LAST, '9999-12-31 00:00:00.000000'),
    (5, None, None, None),
]
#: (id, doc_id, until)
KIDS = [(1, 1, '2024-03-05'), (2, 2, '2024-03-06'), (3, 3, LAST), (4, 4, '2024-03-05'), (5, 4, LAST)]
#: What asyncpg stores for each of the four
AS_INFINITY = {LAST: 'infinity', LATEST: 'infinity', FIRST: '-infinity', EARLIEST: '-infinity'}


def _store(session: Session, stored: str = 'plain') -> None:
    """The rows, written as SQL text so that no driver turns a day into another."""
    metadata.create_all(session.connection())
    on_postgresql = session.get_bind().dialect.name == 'postgresql'

    def written(value: str | None, zone: str = '') -> Any:
        kept = AS_INFINITY.get(value, value) if value and stored == 'infinity' else value
        return None if kept is None else literal_column(f"'{kept}{zone if kept == value else ''}'")

    for key, since, until, at in DOCS:
        days = {'since': written(since), 'until': written(until), 'at': written(at)}
        zoned = written(at, '+00' if on_postgresql else '')
        note = LAST if key == 4 else 'kiwi'
        session.execute(docs.insert().values(id=key, note=note, code=note, at_tz=zoned, **{LAST: key}, **days))
    for key, doc, until in KIDS:
        session.execute(kids.insert().values(id=key, doc_id=doc, until=written(until), note='kiwi'))


# -- the forms of a limit, each with the ids it keeps ---


class DayBefore(TypeDecorator[date]):
    """A day of the app's, for which its type writes the day before."""

    impl = Date
    cache_ok = True

    def bind_expression(self, bindparam: Any) -> Any:
        return cast(bindparam, Date) - 1


class Right(IntFlag):
    """What a user of the app may do."""

    READ = 1
    WRITE = 2


class Trimmed(TypeDecorator[str]):
    """A text of the app's, around which its type writes SQL."""

    impl = String
    cache_ok = True

    def bind_expression(self, bindparam: Any) -> Any:
        return func.trim(bindparam)


class Unlike(ColumnElement[bool]):
    """A construct of the app's that does not show SQLAlchemy what it holds."""

    inherit_cache = False
    type = Boolean()

    def __init__(self, one: Any, other: Any) -> None:
        self.held = one, other


class Turned(ColumnElement[bool]):
    """A construct of the app's that shows SQLAlchemy a comparison and writes the opposite of it."""

    inherit_cache = False
    type = Boolean()
    _traverse_internals: ClassVar[Any] = [('held', InternalTraversal.dp_clauseelement)]

    def __init__(self, held: Any) -> None:
        self.held = held


@compiles(Turned)
def _turned(element: Turned, compiler: Any, **kw: Any) -> str:
    return f'({compiler.process(element.held.left, **kw)} <> {compiler.process(element.held.right, **kw)})'


@compiles(Unlike)
def _unlike(element: Unlike, compiler: Any, **kw: Any) -> str:
    one, other = (compiler.process(each, **kw) for each in element.held)
    return f'({one} <> {other})'


class OwnSelect(Select[Any]):
    """A select of another class, which SQLAlchemy writes as its own."""

    inherit_cache = True


class TurnedSelect(Select[Any]):
    """A select that the app writes itself, and turns a comparison of."""

    inherit_cache = True


@compiles(TurnedSelect)
def _turned_select(element: TurnedSelect, compiler: Any, **kw: Any) -> str:
    return compiler.visit_select(element, **kw).replace('<=', '<>')


def _bound(name: str, value: Any, **options: Any) -> Any:
    return bindparam(name, value, Date, **options)


_D: Any = docs.c
_until, _since, _at, _at_tz = _D.until, _D.since, _D.at, _D.at_tz
_other, _Again = docs.alias('other'), aliased(Doc)
_marked, NO_END = type_coerce(_until, EndMark), date(2000, 1, 1)
_open_end, _open_start = func.coalesce(_until, END), func.coalesce(_since, BEGIN)
_last_held = select(func.max(kids.c.until)).scalar_subquery()
_kid_ended = select(kids.c.doc_id).where(kids.c.until < END)
_rows = select(_D.id, _until, _D.note).subquery()
_made = select(_D.id, cast(_until, String).label('u'), cast(_until, DateTime).label('m')).subquery()
_either = union_all(
    select(_D.id, _D.note).where(_D.id < 0), select(_D.id, cast(_until, String)).where(_until.is_not(None))
).subquery()
_read = text('SELECT id, until::text AS note FROM dtb_test_last_docs').columns(_D.id, _D.note).subquery()
_one, _shared, _twice = literal(END), literal(END), literal(END)
_shared_number = literal(3)
_called: Any = bindparam('called', callable_=lambda: END, type_=Date())
type Forms = dict[str, tuple[Any, list[int]]]

#: As no function of SQLAlchemy makes one
_by_hand: Any = getattr(BooleanClauseList, '_construct_raw')  # noqa: B009  # private

#: By a bound value, of the last day
REFUSED_LAST: Forms = {
    '<': (_until < END, [1, 2]),
    '!=': (_until != END, [1, 2]),
    'day > column': (literal(END) > _until, [1, 2]),
    'not_in': (_until.not_in([END]), [1, 2]),
    'not_(==)': (not_(_until == END), [1, 2]),
    'between(END, END)': (_until.between(END, END), [3, 4]),
    'between one value and itself': (_until.between(_one, _one), [3, 4]),
    'between, the day written out': (_until.between(SIXTH, _bound('le', END, literal_execute=True)), [2, 3, 4]),
    'between a day and a coalesce': (_until.between(SIXTH, _open_end), [2, 3, 4]),
    'is_distinct_from': (_until.is_distinct_from(END), [1, 2, 5]),
    'tuple': (tuple_(_D.id, _until).in_([(3, END), (2, END)]), [3]),
    'case': (case((_until == END, 1), else_=0) == 0, [1, 2, 5]),
    'nullif': (func.nullif(_until, END).is_not(None), [1, 2]),
    'nullif > day': (func.nullif(_until, END) > FIFTH, [2]),
    'coalesce < END': (_open_end < END, [1, 2]),
    'one coalesce, right and wrong': (and_(_open_end >= SIXTH, _open_end != _last_held), [2]),
    'one coalesce, wrong and right': (and_(_open_end != _last_held, _open_end >= SIXTH), [2]),
    'coalesce beside a value of a hybrid property': (func.coalesce(Doc.until, SAME_END) != Doc.no_end, [1, 2]),
    'a value and the same of a hybrid property': (and_(Doc.until <= SAME_END, Doc.until < Doc.no_end), [1, 2]),
    'coalesce of a hybrid property, right and wrong': (and_(Doc.open_end >= SIXTH, Doc.open_end != _last_held), [2]),
    'coalesce, the day written out': (
        func.coalesce(_until, _bound('le', END, literal_execute=True)) >= SIXTH,
        [2, 3, 4, 5],
    ),
    'type_coerce': (_until < type_coerce(END, Date), [1, 2]),
    'op': (_until.op('<', is_comparison=True)(END), [1, 2]),
    'callable': (_until < _called, [1, 2]),
    'callable <=': (_until <= _called, [1, 2, 3, 4]),
    'params()': (_D.id.in_(select(_D.id).where(_until != _bound('day', SIXTH)).params(day=END)), [1, 2]),
    'text() with a value': (text('until < :e').bindparams(_bound('e', END)), [1, 2]),
    'literal_execute !=': (_until != _bound('le', END, literal_execute=True), [1, 2]),
    'literal_execute <=': (_until <= _bound('le', END, literal_execute=True), [1, 2, 3, 4]),
    'a construct of the app': (and_(_until <= _shared, Unlike(_until, _shared)), [1, 2]),
    'a construct of the app that turns a comparison': (Turned(_until <= END), [1, 2]),
    'a select of the app that turns a comparison': (_D.id.in_(TurnedSelect(_D.id).where(_until <= END)), [1, 2]),
    'TypeDecorator': (_marked < NO_END, [1, 2]),
    '== of a column taken for another type': (_marked == NO_END, [3, 4]),
    'and_': (and_(_D.id > 1, _until < END), [2]),
    'or_': (or_(_until < END, _D.id == 5), [1, 2, 5]),
    'one value, right and wrong': (and_(_since <= _one, _until < _one), [1, 2]),
    'right beside wrong': (and_(_until <= END, _until != END), [1, 2]),
    'subquery': (_D.id.in_(_kid_ended), [1, 2, 4]),
    'cte': (_D.id.in_(select(_kid_ended.cte('ended').c.doc_id)), [1, 2, 4]),
    'exists': (exists().where(kids.c.doc_id == _D.id, kids.c.until < END), [1, 2, 4]),
    'any()': (Doc.kids.any(Kid.until < END), [1, 2, 4]),
    'not any()': (~Doc.kids.any(Kid.until == END), [1, 2, 5]),
    'any(==)': (Doc.kids.any(Kid.until == END), [3, 4]),
    '== in a select': (_D.id.in_(select(_D.id).where(_until == END)), [3, 4]),
    '== in a NOT around an or_': (not_(or_(_until == END, _D.id == 1)), [2]),
    '== in a NOT around an and_': (not_(and_(_until == END, _D.id == 3)), [1, 2, 4, 5]),
    '== in a NOT in an and_': (and_(_D.id < 4, not_(or_(_until == END, _D.id == 1))), [2]),
    '== beside !=': (or_(_until == END, _until != END), [1, 2, 3, 4]),
    '== and the same value beside <': (or_(_until == _one, _until < _one), [1, 2, 3, 4]),
    '== compared with a truth': ((_until == END).is_(false()), [1, 2]),
    '== in a construct of the app': (and_(Unlike(_D.id, _shared_number), _until == END), [4]),
    '== in a CASE that texts beside it open': (
        and_(text('id > 0 AND CASE WHEN true'), _until == END, text('true THEN false ELSE true END')),
        [1, 2, 5],
    ),
    '== in a CASE that operators beside it open': (
        and_(
            _D.id.op('> 0 AND CASE WHEN 1 =', precedence=100)(1),
            _until == END,
            literal(True).op('THEN false ELSE true END AND true =', precedence=100)(True),
        ),
        [1, 2, 5],
    ),
    'a coalesce of a CASE that turns the day round': (
        func.coalesce(case((_until == END, JAN), else_=_until), LAST_MOMENT) <= SIXTH,
        [1, 2, 3, 4],
    ),
    'in_ of a CASE that turns the day round': (
        case((_until == END, SIXTH), else_=END).in_([END]),
        [1, 2, 5],
    ),
    '== in a list built by hand': (
        _by_hand(operators.ne, [(_until == END).self_group(), (_D.id > 0).self_group()]),
        [1, 2],
    ),
    'a coalesce beside a moment that a zone moves past the end': (
        func.coalesce(_until, LAST_MOMENT) <= datetime(9999, 12, 29, 12, tzinfo=UTC),
        [1, 2],
    ),
    '== of a callable': (_until == _called, [3, 4]),
    '== of the day written out': (_until == _bound('le', END, literal_execute=True), [3, 4]),
    'DateTime <': (_at < LAST_MOMENT, [1, 2, 4]),
    'DateTime !=': (_at != LAST_MOMENT, [1, 2, 4]),
    'coalesce of a moment and a day': (func.coalesce(_at, END) <= SIXTH, [1]),
}
REFUSED_FIRST: Forms = {
    'valid on a day, by between': (literal(JAN).between(_open_start, _open_end), [1, 2, 3, 5]),
    '> BEGIN': (_since > BEGIN, [2, 4]),
    'a coalesce beside a moment of the second day with a zone': (
        func.coalesce(_since, FIRST_MOMENT) >= datetime(1, 1, 2, 12, tzinfo=UTC),
        [2, 4],
    ),
    'a coalesce beside a moment that a zone moves past the beginning': (
        func.coalesce(_since, FIRST_MOMENT) >= datetime(1, 1, 3, 12, tzinfo=UTC),
        [2, 4],
    ),
    '!= BEGIN': (_since != BEGIN, [2, 4]),
    'between(BEGIN, BEGIN)': (_since.between(BEGIN, literal(date.min)), [1, 3]),
    'DateTime > min': (_at > FIRST_MOMENT, [2, 3, 4]),
    'DateTime not_in min': (_at.not_in([FIRST_MOMENT]), [2, 3, 4]),
    "text != '0001-01-01'": (text("since != '0001-01-01'"), [2, 4]),
}
#: As PostgreSQL alone reads it
POSTGRESQL_FIRST: Forms = {
    "text != '1/1/0001'": (text("since != '1/1/0001'"), [2, 4]),
    "text != '1.1.0001'": (text("since != '1.1.0001'"), [2, 4]),
    "text != 'Jan 1, 0001'": (text("since != 'Jan 1, 0001'"), [2, 4]),
    'text != the Julian day': (text("since != 'J1721426'"), [2, 4]),
}
#: By the day as SQL text
REFUSED_TEXT: Forms = {
    'text !=': (text("until != '9999-12-31'"), [1, 2]),
    'text =': (text("until = '9999-12-31'"), [3, 4]),
    'text >': (text("until > '9999-12-31'"), []),
    'text <=': (text("until <= '9999-12-31'"), [1, 2, 3, 4]),
    'text NOT =': (text("NOT (until = '9999-12-31')"), [1, 2]),
    'text IN': (text("until IN ('9999-12-31', '2024-03-06')"), [2, 3, 4]),
    'text NOT IN': (text("until NOT IN ('9999-12-31')"), [1, 2]),
    'text BETWEEN': (text("until BETWEEN '2024-03-06' AND '9999-12-31'"), [2, 3, 4]),
    'text CASE': (text("CASE WHEN until = '9999-12-31' THEN 1 ELSE 0 END = 0"), [1, 2, 5]),
    'text coalesce = the day': (text("coalesce(until, '9999-12-31') = '9999-12-31'"), [3, 4, 5]),
    'text, right beside wrong': (text("until < '9999-12-31' OR until = '9999-12-31'"), [1, 2, 3, 4]),
    'text in a subquery': (
        text("id IN (SELECT doc_id FROM dtb_test_last_kids k WHERE k.until != '9999-12-31')"),
        [1, 2, 4],
    ),
    'text in and_': (and_(_D.id > 1, text("until != '9999-12-31'")), [2]),
    'literal_column': (_until != literal_column("'9999-12-31'"), [1, 2]),
    'text < a day less': (text("until - 1 < '9999-12-31'"), [1, 2, 3, 4]),
    'text of the last moment': (text("at != '9999-12-31 23:59:59.999999'"), [1, 2, 4]),
}
#: Right for both kinds of rows, and refused as of no shape that the library knows: the message says what to write
REFUSED_THOUGH_RIGHT: Forms = {
    'beside a criterion for loading, of which SQLAlchemy makes no copy': (
        and_(
            _until <= END,
            _D.id.in_(select(Doc.id).join(Doc.kids).options(with_loader_criteria(Kid, kids.c.id > 0))),
        ),
        [1, 2, 3, 4],
    ),
    'today between': (func.current_date().between(_since, _open_end), [3, 4]),
    'TypeDecorator <=': (_marked <= NO_END, [1, 2, 3, 4]),
    'text <': (text("until < '9999-12-31'"), [1, 2]),
    'text >=': (text("until >= '9999-12-31'"), [3, 4]),
    'text coalesce >= today': (text("coalesce(until, '9999-12-31') >= CURRENT_DATE"), [3, 4, 5]),
    'text: a comment': (text("id < 3 /* no end is '9999-12-31' */"), [1, 2]),
}
#: What PostgreSQL alone reads
POSTGRESQL_REFUSED: Forms = {
    'text < DATE': (text("until < DATE '9999-12-31'"), [1, 2]),
    'text < ::date': (text("until < '9999-12-31'::date"), [1, 2]),
    'text >= CAST': (text("until >= CAST('9999-12-31' AS DATE)"), [3, 4]),
    'cast': (_until < cast(END, Date), [1, 2]),
    'a datetime beside a Date': (_until != datetime(9999, 12, 31), [1, 2]),
    'a time of the day beside a Date': (_until >= datetime(9999, 12, 31, 23, 59, 59), []),
    'a datetime at most beside a Date': (_until <= datetime(9999, 12, 31), [1, 2, 3, 4]),
    'coalesce beside a datetime': (_open_end != datetime(9999, 12, 31), [1, 2]),
    'text in JSON': (_until != cast(literal({'d': LAST}, JSONB)['d'].astext, Date), [1, 2]),
    'a column made of another, as text': (_D.id.in_(select(_made.c.id).where(_made.c.u != LAST)), [1, 2]),
    'a column made of another, as a moment': (
        _D.id.in_(select(_made.c.id).where(_made.c.m != datetime(9999, 12, 31))),
        [1, 2],
    ),
    'a column of a union': (_D.id.in_(select(_either.c.id).where(_either.c.note != LAST)), [1, 2]),
    'a column of SQL text': (_D.id.in_(select(_read.c.id).where(_read.c.note != LAST)), [1, 2]),
    'a day beside a DateTime': (_at != END, [1, 2, 3]),
    'a day at most beside a moment': (_at <= END, [1, 2, 4]),
    'a moment between two days': (_at.between(SIXTH, END), [2, 4]),
    'a moment sent as a day': (_at < _bound('sent', datetime(9999, 12, 31)), [1, 2]),
    'a moment without a zone beside one with': (_at_tz > literal(datetime(9999, 12, 31, 23, 59, 59), DateTime()), [3]),
    'a moment with a zone beside one without': (
        and_(_at >= literal(datetime(9999, 12, 31, 23, 59, 59, tzinfo=UTC), DateTime(timezone=True)), _D.id < 3),
        [],
    ),
    'the last moment with a zone beside a column without one': (
        and_(_at <= literal(LAST_MOMENT.replace(tzinfo=UTC), DateTime(timezone=True)), _D.id < 3),
        [1, 2],
    ),
    'a day that a type of the app writes SQL around': (_until <= bindparam('b', END, DayBefore), [1, 2]),
    'text, a day after the last': (text("until >= '9999-12-31'::date + 1"), []),
    'an operator of the app, beside a moment': (
        _at.op('::date <>', is_comparison=True)(datetime(9999, 12, 31)),
        [1, 2],
    ),
    'an operator of the app, beside a text': (_D.note.bool_op('IS NOT NULL AND until::text <>')(LAST), [1, 2]),
    'coalesce of what is made of the day': (func.coalesce(_until - 400, END) >= date(9999, 1, 1), [5]),
    'coalesce of a part of the moment': (func.coalesce(func.date_trunc('year', _at), LAST_MOMENT) == datetime(9999, 1, 1), [3, 4]),
    'text coalesce as the end of BETWEEN': (
        text("since BETWEEN '0001-01-02' AND coalesce(until, '9999-12-31') = CAST(:f AS boolean)").bindparams(f=True),
        [2, 4],
    ),
    'text, a comment that ends like the start of a condition': (text("until - -- and\n 1 < '9999-12-31'"), [1, 2, 3, 4]),
    'text, far before the day': (text('until - ' + ' ' * 300 + "1 < '9999-12-31'"), [1, 2, 3, 4]),
    'text, the day of the year': (text("until <> '9999.365'"), [1, 2]),
    'text, the second after the last of the day before': (text("until <> '9999-12-30 23:59:60'::timestamp"), [1, 2]),
    'a type that differs by database': (
        _until.op('<>', is_comparison=True)(literal(datetime(9999, 12, 31), DateTime().with_variant(Date(), 'postgresql'))),
        [1, 2],
    ),
    'SQL text as a column': (literal_column('until::text', String) != LAST, [1, 2]),
    'a difference': ((_at - datetime(9999, 12, 31)) < timedelta(days=1), [1, 2, 3, 4]),
    'text, a column of a subquery': (
        text("id IN (SELECT id FROM (SELECT id, until - 1 AS until FROM dtb_test_last_docs) o WHERE until < '9999-12-31')"),
        [1, 2, 3, 4],
    ),
    'a value in values() too': (
        and_(_until <= _twice, _until.not_in(select(values(column('v', Date), name='v').data([(_twice,)]).c.v))),
        [1, 2],
    ),
    'text with a zone before the year': (text("until != '31 Dec 23:59 UTC 9999'"), [1, 2]),
    'a Julian day': (text("until <> 'J5373484'"), [1, 2]),
    'text with many blanks': (text("until != 'Dec      31,     9999'"), [1, 2]),
    'text, a backslash before': (text(r"note <> E'it\'s' AND until != '9999-12-31'"), [1, 2]),
    'text, a comment in a comment': (text("id > 0 /* a /* b */ it's */ AND until != '9999-12-31'"), [1, 2]),
    'text of an array': (text("until <> ALL ('{9999-12-31}'::date[])"), [1, 2]),
    'text of a range': (text("NOT (until <@ '[2024-01-01,9999-12-31]'::daterange)"), []),
    'text with a weekday': (text("until != 'Fri, 31 Dec 9999'"), [1, 2]),
    'text >= the end of the day': (text("at >= '9999-12-31 24:00:00'"), []),
    'column as text': (cast(_until, String) != LAST, [1, 2]),
    'text in a function': (_until != func.to_date(LAST, 'YYYY-MM-DD'), [1, 2]),
    'text in two casts': (_until != cast(cast(LAST, String), Date), [1, 2]),
    'order of arrays': (array([_until]) > literal([END], ARRAY(Date)), [5]),
    'a condition of a relationship': (_D.id.in_(select(Doc.id).join(Doc.lasting)), [1, 2, 4]),
    'a marked day in a relationship': (_D.id.in_(select(_Again.id).join(_Again.marked)), [1, 2, 4]),
    'a called day in a relationship': (_D.id.in_(select(_Again.id).join(_Again.called)), [1, 2, 4]),
    'a marked day in values()': (
        _until.not_in(select(values(column('v', EndMark), name='v').data([(NO_END,)]).c.v)),
        [1, 2],
    ),
    'a column of a type that reads its text as a day': (
        _D.id.in_(select(_by_text.c.id).where(_by_text.c.until != LAST)),
        [1, 2],
    ),
    'a moment that a type of the app makes a day of': (_at != bindparam('m', datetime(9999, 12, 31, 8), ToDay), [1, 2, 3]),
    'a plain moment beside a column whose type cuts it to its day': (
        _D.id.in_(select(_by_moment.c.id).where(_by_moment.c.until != literal(datetime(9999, 12, 31)))),
        [1, 2],
    ),
    'cast of a text': (_until != cast(literal('9999-12-31', String), Date), [1, 2]),
    'text() with a text': (text('until != CAST(:e AS DATE)').bindparams(e='9999-12-31'), [1, 2]),
    'array': (_until == func.any(literal([END, SIXTH], ARRAY(Date))), [2, 3, 4]),
    'in_ with another kind': (_until.in_(bindparam('mixed', [END, LAST_MOMENT], DateTime, expanding=True)), [3, 4]),
    '== of a function': (func.greatest(_until, _since) == END, [3, 4]),
    'Range': (literal(Range(SIXTH, END), DATERANGE).contains(_until), [2]),
    'Range from the day': (literal(Range(END, None), DATERANGE).contains(_until), [3, 4]),
    'the last moment in UTC': (_at_tz != LAST_MOMENT.replace(tzinfo=UTC), [1, 2, 4]),
    'the last moment by a clock behind UTC, which is past it': (
        _at_tz != LAST_MOMENT.replace(tzinfo=timezone(timedelta(hours=-5))),
        [1, 2, 3, 4],
    ),
    'the last moment by a clock ahead of UTC': (
        _at_tz != LAST_MOMENT.replace(tzinfo=timezone(timedelta(hours=14))),
        [1, 2, 3, 4],
    ),
    'a text that a type of the app writes SQL around': (_D.note != bindparam('t', LAST, Trimmed), [1, 2, 3, 5]),
    'the last moment in a zone': (
        _at_tz != datetime(9999, 12, 31, 18, 59, 59, 999999, timezone(timedelta(hours=-5))),
        [1, 2, 4],
    ),
    'text IS DISTINCT FROM': (text("until IS DISTINCT FROM '9999-12-31'"), [1, 2, 5]),
    'literal_column DATE': (_until != literal_column("DATE '9999-12-31'"), [1, 2]),
    'text != ::date': (text("until != '9999-12-31'::date"), [1, 2]),
    **{
        f'spelled {day}': (text(f'until != {day}'), [1, 2])
        for day in (
            "'99991231'", "'Dec 31, 9999'", "'12/31/9999'", "'31-Dec-9999'", "E'9999-12-31'", '$$9999-12-31$$',
            "'9999-12-31 23:59:59'", "'09999-12-31'",
        )
    },
}  # fmt: skip
#: What other drivers send as another moment (by the session's zone, or with its time also as a `Date`, as psycopg2),
#: or do not send
BY_DRIVER: Forms = {
    'the last moment without a zone': (_at_tz != LAST_MOMENT, []),
    'the keys of a mapping': (_until != func.all(bindparam('x', {END: 1}.keys(), NullType())), []),
    'a queue': (_until != func.all(bindparam('x', deque([END]), NullType())), []),
    'a coalesce of a moment with a zone and the last one without': (
        func.coalesce(_at_tz, LAST_MOMENT) >= datetime(2024, 1, 1, tzinfo=UTC),
        [],
    ),
    'the last moment sent with a zone to a column without one': (
        _at <= literal(LAST_MOMENT, DateTime(timezone=True)),
        [],
    ),
    'an array as deep as they go': (
        _until != func.all(literal([[[[[[END]]]]]], ARRAY(Date, dimensions=6))),
        [],
    ),
    'a coalesce beside a moment of the last day but one with a zone': (
        func.coalesce(_until, LAST_MOMENT) <= datetime(9999, 12, 30, 12, tzinfo=UTC),
        [],
    ),
    'at most the last moment without a zone': (_at_tz <= LAST_MOMENT, []),
    'a datetime of the day': (_until != _bound('day', datetime(9999, 12, 31, 8)), [1, 2]),
}
#: Right for the plain day and for infinity
ANSWERED: Forms = {
    '<= END': (_until <= END, [1, 2, 3, 4]),
    'in a select of a class of its own, as of SQLModel': (
        _D.id.in_(OwnSelect(_D.id).where(_until <= END)),
        [1, 2, 3, 4],
    ),
    'the only column of a table that a join starts from': (
        _D.id.in_(select(literal(1)).where(kids.c.until <= END).join(_other, _other.c.id == kids.c.id)),
        [1],
    ),
    'a name with a space': (_until <= _bound('the end', END), [1, 2, 3, 4]),
    '> END': (_until > END, []),
    'not_(<= END)': (not_(_until <= END), []),
    'END >= column': (literal(END) >= _until, [1, 2, 3, 4]),
    'between(a, END)': (_until.between(SIXTH, END), [2, 3, 4]),
    '>= BEGIN': (_since >= BEGIN, [1, 2, 3, 4]),
    '< BEGIN': (_since < BEGIN, []),
    'between(BEGIN, a)': (_since.between(BEGIN, JAN), [1, 2, 3]),
    'coalesce beside a moment of the last day but one without a zone': (
        func.coalesce(_at, LAST_MOMENT) >= datetime(9999, 12, 30, 12),
        [3, 4, 5],
    ),
    'coalesce beside a moment with a zone three days before the end': (
        func.coalesce(_until, LAST_MOMENT) <= datetime(9999, 12, 28, 12, tzinfo=UTC),
        [1, 2],
    ),
    'coalesce beside a moment with a zone three days after the beginning': (
        func.coalesce(_since, FIRST_MOMENT) >= datetime(1, 1, 4, 12, tzinfo=UTC),
        [2, 4],
    ),
    'coalesce with the last moment': (func.coalesce(_until, LAST_MOMENT) >= SIXTH, [2, 3, 4, 5]),
    'coalesce with the first moment': (func.coalesce(_since, FIRST_MOMENT) <= JAN, [1, 2, 3, 5]),
    'coalesce =': (_open_end == SIXTH, [2]),
    'coalesce !=': (_open_end != SIXTH, [1, 3, 4, 5]),
    'coalesce <': (_open_end < SIXTH, [1]),
    'coalesce <=': (_open_end <= SIXTH, [1, 2]),
    'coalesce >': (_open_end > SIXTH, [3, 4, 5]),
    'coalesce >=': (_open_end >= SIXTH, [2, 3, 4, 5]),
    'day <= coalesce': (literal(SIXTH) <= _open_end, [2, 3, 4, 5]),
    'one coalesce, twice right': (and_(_open_end >= SIXTH, _open_end > JAN), [2, 3, 4, 5]),
    'valid on a day': (and_(_open_start <= JAN, _open_end >= SIXTH), [2, 3, 5]),
    'coalesce >= today': (_open_end >= func.current_date(), [3, 4, 5]),
    'coalesce > now': (func.coalesce(_at, LAST_MOMENT) > func.now(), [3, 4, 5]),
    'in or_': (or_(_until > END, _D.id == 5), [5]),
    'beside a comparison of two columns': (and_(_until <= END, _until > _since), [1, 2, 3, 4]),
    'beside a comparison without a column': (and_(_until <= END, func.current_date() > date(2020, 1, 1)), [1, 2, 3, 4]),
    'beside a list for a column as text': (and_(_until <= END, cast(_D.id, String).in_(['1', '3', '5'])), [1, 3]),
    'beside a moment for a day': (and_(_until <= END, _since > datetime(2024, 6, 1)), [4]),
    'beside today between two days': (
        and_(_until <= END, func.current_date().between(date(2020, 1, 1), date(9000, 1, 1))),
        [1, 2, 3, 4],
    ),
    'in a subquery': (_D.id.in_(select(kids.c.doc_id).where(kids.c.until.between(SIXTH, END))), [2, 3, 4]),
    'in any()': (Doc.kids.any(func.coalesce(Kid.until, END) >= SIXTH), [2, 3, 4]),
    'DateTime <= max': (_at <= LAST_MOMENT, [1, 2, 3, 4]),
    'DateTime >= min': (_at >= FIRST_MOMENT, [1, 2, 3, 4]),
    '9999-01-01': (_until < date(9999, 1, 1), [1, 2]),
    '0002-01-01': (_since < date(2, 1, 1), [1, 3]),
    '9999-01-01 beside a DateTime': (_at < datetime(9999, 1, 1), [1, 2]),
    '9999-01-01 beside a DateTime, with a time zone': (_at_tz < datetime(9999, 1, 1, tzinfo=UTC), [1, 2]),
    '0002-01-01 beside a DateTime': (_at < datetime(2, 1, 1), [1]),
    'midnight of the last day': (_at != datetime(9999, 12, 31), [1, 2, 3]),
    'midnight of the last day or another moment': (
        _at.not_in([datetime(9999, 12, 31), datetime(2024, 3, 6, 12), datetime(2, 1, 1)]),
        [1, 3],
    ),
    'coalesce of the last second': (
        func.coalesce(_at, datetime(9999, 12, 31, 23, 59, 59)) >= datetime(2024, 3, 7),
        [3, 4, 5],
    ),
    'text: three numbers': (text('id IN (9999, 12, 31, 1)'), [1]),
    'text: a number of the day': (text('id < 3 AND id <> 99991231'), [1, 2]),
    'a second before the last moment': (_at >= datetime(9999, 12, 31, 23, 59, 58), [3]),
    'a text column': (_D.note != LAST, [1, 2, 3, 5]),
    'text: a name': (text('"9999-12-31" < 3'), [1, 2]),
    'text: a postcode': (text("note <> '110001' AND id < 3"), [1, 2]),
    'a code in SQL text': (text("note <> '001-001' AND note <> '0001-001' AND id < 3"), [1, 2]),
    'a code beside a column of a subquery': (
        _D.id.in_(select(_rows.c.id).where(_rows.c.note != '01-01-001')),
        [1, 2, 3, 4, 5],
    ),
    'a text beside a type of the app over text': (_D.code != LAST, [1, 2, 3, 5]),
    'a code with slashes': (and_(func.trim(_D.note) != '2024/1/1/0001', _D.id < 3), [1, 2]),
    'a postcode in a function': (and_(func.trim(_D.note) != '110001', _D.id < 3), [1, 2]),
    'text: a later day of that year': (text("until < '9999-12-30' AND id < 3"), [1, 2]),
    'text: a number': (text('id < 3 AND id <> 9999'), [1, 2]),
}
POSTGRESQL_ANSWERED: Forms = {
    'beside a pattern': (and_(_until <= END, _D.note.regexp_match('^k')), [1, 2, 3]),
    'a member of a flag, which holds itself': (and_(_until <= END, _D.id == Right.READ), [1]),
    'beside an array': (and_(_until <= END, _D.id == func.any(array([1, 3]))), [1, 3]),
    '<= the last moment in a zone': (
        _at_tz <= datetime(9999, 12, 31, 18, 59, 59, 999999, timezone(timedelta(hours=-5))),
        [1, 2, 3, 4],
    ),
}
#: What can only miss rows: right where asyncpg stored them, and no row too many where they hold the day itself
MISSES: Forms = {
    '==': (_until == END, [3, 4]),
    'day == column': (literal(END) == _until, [3, 4]),
    '>=': (_until >= END, [3, 4]),
    'day <= column': (literal(END) <= _until, [3, 4]),
    'in_': (_until.in_([END, SIXTH]), [2, 3, 4]),
    'in_ with a None': (_until.in_([None, END]), [3, 4]),
    'a hybrid property': (Doc.is_open, [3, 4]),
    'a hybrid property beside another limit': (and_(Doc.is_open, Doc.id > 3), [4]),
    'a property of the mapped class': (Doc.shown_open, [3, 4]),
    'still open': (or_(_until.is_(None), _until == END), [3, 4, 5]),
    'still open, for some': (and_(_D.id > 3, or_(_until.is_(None), _until == END)), [4, 5]),
    'beside what is right for both': (and_(_until == END, _open_end >= SIXTH), [3, 4]),
    '== BEGIN': (_since == BEGIN, [1, 3]),
    'beside an operator of the database': (and_(_until == END, _D.id.op('%')(2) == 1), [3]),
    '<= BEGIN': (_since <= BEGIN, [1, 3]),
    'the last moment': (_at == LAST_MOMENT, [3]),
    'the last moment with a time zone': (_at_tz.in_([LAST_MOMENT.replace(tzinfo=UTC)]), [3]),
}
REFUSED = (
    REFUSED_LAST
    | REFUSED_FIRST
    | REFUSED_TEXT
    | REFUSED_THOUGH_RIGHT
    | POSTGRESQL_REFUSED
    | POSTGRESQL_FIRST
    | BY_DRIVER
)

# -- the tests ---


def _table(source: Any = docs, **options: Any) -> SQLTable:
    return SQLTable(source, [Column('id')], unique_key='id', **options)


def _ids(response: DTResponse) -> list[int]:
    assert response.error is None, response.error
    return sorted(row['id'] for row in response.data)


async def _refusal(session: AsyncSession, table: SQLTable, **given: Any) -> str:
    """The message of the refusal, which came before a statement read a row of the module's tables."""
    sent: list[str] = []
    event.listen(session.get_bind(), 'before_cursor_execute', lambda *args: sent.append(args[2]))
    with pytest.raises(SchemaError) as refused:
        await table.fetch(request('id', search={'value': 'secret-word', 'regex': False}), session, **given)
    assert [statement for statement in sent if 'dtb_test_last_' in statement] == []
    return str(refused.value)


@ON_ASYNCPG
@pytest.mark.parametrize('form', REFUSED)
async def test_a_limit_that_is_wrong_for_one_kind_of_rows_is_refused_through_asyncpg(
    async_session: AsyncSession, form: str
):
    """PRD-F31: catches a form of the comparison that the check does not know or reads as another, and so answers with
    rows the limit is to hide. The message gives the day that is right for both kinds, at the limit's own end."""
    await async_session.run_sync(_store)
    message = await _refusal(async_session, _table(), scope=REFUSED[form][0])
    first = form in REFUSED_FIRST | POSTGRESQL_FIRST
    assert ('date(2, 1, 1)' if first else 'date(9999, 1, 1)') in message
    assert ("In SQL text write '0002-01-01'" if first else "In SQL text write '9999-01-01'") in message


_ended = kids.c.until != END
_embedding = cast(literal('[1,0,0]', String), Vector(3)).label('embedding')
#: Each place an app limits rows at: the table, what `fetch` is given, and the argument the message names
PLACES: dict[str, tuple[Callable[[], SQLTable], dict[str, Any], str]] = {
    'base_filter': (lambda: _table(base_filter=_until != END), {}, 'base_filter'),
    'scope': (_table, {'scope': _until != END}, 'scope'),
    'source': (lambda: _table(select(docs.c.id).where(_until != END).subquery()), {}, 'source'),
    'child_text': (
        lambda: _table(
            full_text_search=FullTextSearch(lambda words: (text_kids.c.note.contains(words), text_kids.c.id)),
            child_text=ChildText(text_kids, 'doc_id'),
        ),
        {'query_text': 'kiwi'},
        'child_text',
    ),
    'child_vectors': (
        lambda: _table(
            vector_search=VectorSearch('embedding', 3),
            child_vectors=ChildVectors(select(kids.c.doc_id, _embedding).where(_ended).subquery(), 'doc_id'),
        ),
        {'query_vector': [1.0, 0.0, 0.0]},
        'child_vectors',
    ),
    'full_text_search': (
        lambda: _table(
            full_text_search=FullTextSearch(lambda words: (and_(_D.note.contains(words), _until != END), _D.id))
        ),
        {'query_text': 'kiwi'},
        'full_text_search',
    ),
}
text_kids = select(kids).where(_ended).subquery()


@ON_ASYNCPG
@pytest.mark.parametrize('place', PLACES)
async def test_the_refusal_names_the_argument_and_what_to_write_wherever_the_limit_stands(
    async_session: AsyncSession, place: str
):
    """PRD-F31: catches a place that the check does not read, and a message that does not help or that quotes the
    request (`secret-word` is its search)."""
    await async_session.run_sync(_store)
    table, given, argument = PLACES[place]
    message = await _refusal(async_session, table(), **given)
    named = (f'{argument} compares', 'may show', 'hide', 'date(9999, 1, 1)')
    assert [part for part in named if part not in message] == [], message
    assert 'secret-word' not in message


@ON_ASYNCPG
@pytest.mark.parametrize('entry', ['fetch on a connection', 'fetch_sync'])
async def test_the_refusal_is_the_drivers_not_the_sessions(async_session: AsyncSession, entry: str):
    """PRD-F31: catches a check that only `fetch` on an `AsyncSession` runs. `fetch_sync` meets asyncpg inside
    `run_sync`."""
    await async_session.run_sync(_store)
    table, limit = _table(), _until != END
    with pytest.raises(SchemaError, match=r'date\(9999, 1, 1\)'):
        if entry == 'fetch_sync':
            await async_session.run_sync(lambda session: table.fetch_sync(request('id'), session, scope=limit))
        else:
            await table.fetch(request('id'), await async_session.connection(), scope=limit)


@ON_ASYNCPG
@pytest.mark.parametrize('stored', ['plain', 'infinity'])
@pytest.mark.parametrize('form', ANSWERED | POSTGRESQL_ANSWERED)
async def test_a_limit_that_is_right_for_both_kinds_of_rows_is_answered_through_asyncpg(
    async_session: AsyncSession, form: str, stored: str
):
    """PRD-F31: catches a check that refuses every limit near the last day, the usual "valid today" among them, or that
    finds the day in a comment, a name or a longer text."""
    await async_session.run_sync(_store, stored)
    limit, kept = (ANSWERED | POSTGRESQL_ANSWERED)[form]
    response = await _table().fetch(request('id'), async_session, scope=limit)
    assert (_ids(response), response.recordsTotal) == (kept, len(kept))


@ON_ASYNCPG
@pytest.mark.parametrize('argument', ['scope', 'base_filter'])
@pytest.mark.parametrize('form', MISSES)
async def test_a_limit_that_can_only_miss_rows_is_answered_with_one_warning(
    async_session: AsyncSession, caplog: pytest.LogCaptureFixture, form: str, argument: str
):
    """PRD-F31: it worked for an app whose rows asyncpg stored, and shows no row too many. Catches such an app
    stopped, a row that the limit is to hide, a warning for each request, and one that does not say what to write."""
    limit, kept = MISSES[form]
    table = _table(**({argument: limit} if argument == 'base_filter' else {}))
    given = {argument: limit} if argument == 'scope' else {}
    await async_session.run_sync(_store, 'infinity')
    assert _ids(await table.fetch(request('id'), async_session, **given)) == kept
    await async_session.rollback()
    await async_session.run_sync(_store)
    missing = _ids(await table.fetch(request('id'), async_session, **given))
    assert set(missing) < set(kept)
    (warning,) = caplog.records
    told: Any = warning
    assert warning.name == 'datatables_backend'
    assert warning.getMessage().startswith(
        f'datatables_limit_misses_the_last_day: the {argument} of the table over dtb_test_last_docs '
    )
    assert (told.table, told.argument) == ('dtb_test_last_docs', argument)
    assert 'date(9999, 1, 1)' in told.fix


def _conditions(of: Any) -> list[Any]:
    """Conditions to be joined, those that can only miss rows and those that may show one too many among them."""
    until, since = of.until, of.since
    return [
        until == END, until.in_([END, SIXTH]), until >= END, since == BEGIN, since <= BEGIN, of.at == LAST_MOMENT,
        until != END, until < END, until.not_in([END]), since > BEGIN, until <= END, until > END,
        func.coalesce(until, END) >= SIXTH, until.is_(None), of.id > 2, of.id < 4,
    ]  # fmt: skip


def _joined(choose: Random, conditions: list[Any], depth: int) -> Any:
    if not depth or choose.random() < 0.25:
        return choose.choice(conditions)
    how = choose.choice([and_, or_, not_])
    parts = [_joined(choose, conditions, depth - 1) for _ in range(1 if how is not_ else choose.choice([2, 3]))]
    return how(*parts)


@ON_ASYNCPG
@pytest.mark.parametrize('source', [docs, select(docs).subquery()], ids=['table', 'subquery'])
async def test_no_joined_limit_that_passes_shows_a_row_too_many(
    session: Session, async_session: AsyncSession, source: Any
):
    """PRD-F31, the invariant of what may only miss rows: under any NOT, AND and OR, whatever is let through is right
    for rows that asyncpg stored and shows, of rows that hold the day itself, none that psycopg hides. Catches a part
    let through where something negates it."""
    choose, table = Random(20261227), _table(source)  # noqa: S311  # the same limits in each run
    limits = [_joined(choose, _conditions(source.c), 3) for _ in range(250)]
    kept: dict[str, list[Any]] = {}
    for stored in ('plain', 'infinity'):
        async with async_session.begin_nested() as rows:
            await async_session.run_sync(_store, stored)
            kept[stored] = [await _kept_as_scope(async_session, table, limit) for limit in limits]
            await rows.rollback()
    _store(session)
    right = [set(_ids(table.fetch_sync(request('id'), session, scope=limit))) for limit in limits]
    passed = [each for each in zip(right, kept['plain'], kept['infinity'], limits, strict=True) if each[1] is not None]
    assert [str(limit) for hidden, plain, stored, limit in passed if not plain <= hidden or stored != hidden] == []
    missed = [limit for hidden, plain, _, limit in passed if plain != hidden]
    assert (len(missed) > 20, len(limits) - len(passed) > 50) == (True, True)  # both kinds are among them


async def _kept_as_scope(session: AsyncSession, table: SQLTable, limit: Any) -> set[int] | None:
    try:
        return set(_ids(await table.fetch(request('id'), session, scope=limit)))
    except SchemaError:
        return None


_Doc: Any = Doc
_mapped_rows = select(_Doc.id, _Doc.since, _Doc.until, _Doc.at)
_whole = _mapped_rows.subquery()
#: Sources that hand the day on as the table holds it: the source, and what the day is called there
HANDED_ON: dict[str, tuple[Any, str]] = {
    'a select of a mapped class': (_whole, 'until'),
    'a select of a select': (select(select(_whole).subquery()).subquery(), 'until'),
    'a CTE': (_mapped_rows.cte('whole'), 'until'),
    'a select of a CTE, by another name': (select(_D.id, _until.label('ends')).cte('few').select().subquery(), 'ends'),
    'an alias of a select': (_whole.alias('named'), 'until'),
    'one day of two in a join': (
        select(_D.id, _until, _other.c.until).outerjoin(_other, _other.c.id == _D.id).subquery(),
        'until_1',
    ),
    'distinct rows, in an order': (
        select(_D.id, _until).distinct().order_by(_D.id).limit(9).subquery(),
        'until',
    ),
}
#: What the changelog promises to go on: right for both kinds, or with fewer rows where they hold the day itself
GOES_ON: dict[str, tuple[Callable[[Any], Any], list[int], bool]] = {
    '==': (lambda day: day == END, [3, 4], True),
    'in_': (lambda day: day.in_([END]), [3, 4], True),
    '>=': (lambda day: day >= END, [3, 4], True),
    'still open': (lambda day: or_(day.is_(None), day == END), [3, 4, 5], True),
    '<=': (lambda day: day <= END, [1, 2, 3, 4], False),
    'between': (lambda day: day.between(SIXTH, END), [2, 3, 4], False),
    'coalesce': (lambda day: func.coalesce(day, END) >= SIXTH, [2, 3, 4, 5], False),
}


@ON_ASYNCPG
@pytest.mark.parametrize('source', HANDED_ON)
async def test_a_limit_goes_on_over_a_subquery_that_hands_the_day_on(async_session: AsyncSession, source: str):
    """PRD-F31: the guide gives an ORM app `select(Doc).subquery()` for its source. Catches the limits that work over
    the table refused over it, and a row too many. `!=` stays refused there."""
    (rows, name), found = HANDED_ON[source], dict[str, list[list[int]]]()
    for stored in ('infinity', 'plain'):
        async with async_session.begin_nested() as begun:
            await async_session.run_sync(_store, stored)
            for form, (limit, _, _) in GOES_ON.items():
                response = await _table(rows).fetch(request('id'), async_session, scope=limit(rows.c[name]))
                found.setdefault(form, []).append(_ids(response))
            await begun.rollback()
    expected = {
        form: [kept, [row for row in kept if row not in (3, 4)] if misses else kept]
        for form, (_, kept, misses) in GOES_ON.items()
    }
    assert found == expected
    await async_session.run_sync(_store)
    await _refusal(async_session, _table(rows), scope=rows.c[name] != END)


_held = exists().where(kids.c.doc_id == _D.id)
_kids_held = select(func.count()).select_from(kids).where(kids.c.doc_id == _D.id).scalar_subquery()
_counted = select(_D.id, _until, _kids_held.label('held')).subquery()
_with_kids = select(_D.id, _until).where(_held).subquery()
#: What stands beside a limit that can only miss rows and is taken for SQL text: the source, its day, the other condition
BESIDE_ITS_OWN: dict[str, tuple[Any, Any, Any]] = {
    'exists()': (docs, _until, _held),
    'any()': (docs, _until, _Doc.kids.any()),
    'a source with count(*)': (_counted, _counted.c.until, _counted.c.held > 0),
    'a source with exists()': (_with_kids, _with_kids.c.until, _with_kids.c.id > 0),
}


@ON_ASYNCPG
@pytest.mark.parametrize('beside', BESIDE_ITS_OWN)
async def test_beside_exists_or_count_the_last_day_is_refused_and_the_advised_day_right(
    async_session: AsyncSession, beside: str
):
    """PRD-F31: today's result, which the changelog names with this remedy: the library takes the `*` and the `1` that
    SQLAlchemy writes for the app's SQL text. Catches advice that is refused too, or wrong for one kind of rows."""
    source, day, other = BESIDE_ITS_OWN[beside]
    table = _table(source)
    for stored in ('plain', 'infinity'):
        async with async_session.begin_nested() as begun:
            await async_session.run_sync(_store, stored)
            for limit in (day == END, day.in_([END]), day >= END):
                await _refusal(async_session, table, scope=and_(other, limit))
            advised = await table.fetch(request('id'), async_session, scope=and_(other, day >= date(9999, 1, 1)))
            assert _ids(advised) == [3, 4]
            await begun.rollback()


_as_a_day: Any = type_coerce(_D.note, Date).label('until')
_two = union_all(select(_D.id, _until), select(_D.id, cast(_D.note, Date).label('until')).where(_D.id < 0)).subquery()
_written = text('SELECT id, until FROM dtb_test_last_docs').columns(_D.id, _until).subquery()
#: Sources whose day the library cannot tell to be one of a table's
MADE: dict[str, Any] = {
    'another type': select(_D.id, _as_a_day).subquery(),
    'another type by a label': select(_D.id, Label('until', _D.note, Date())).subquery(),
    'a CASE': select(_D.id, case((_D.id < 9, _until)).label('until')).subquery(),
    'a union': _two,
    'a select of a union': select(_two).subquery(),
    'SQL text': _written,
    'a select of SQL text': select(_written).subquery(),
    'a select that the app writes': TurnedSelect(_D.id, _until).subquery(),
}


@ON_ASYNCPG
@pytest.mark.parametrize('source', MADE)
@pytest.mark.parametrize('form', GOES_ON)
async def test_a_limit_by_a_day_that_a_subquery_makes_is_refused(async_session: AsyncSession, source: str, form: str):
    """PRD-F31: catches such a column trusted by the type it says, which a union, SQL text or a cast may give to what
    is no day of the table."""
    await async_session.run_sync(_store)
    rows = MADE[source]
    message = await _refusal(async_session, _table(rows), scope=GOES_ON[form][0](rows.c.until))
    assert 'date(9999, 1, 1)' in message


#: What a comparison may have on either side: the columns, what may be made of them, and values near both ends
SIDES: dict[str, Any] = {
    'until': _until,
    'since': _since,
    'at': _at,
    'at_tz': _at_tz,
    'coalesce(until, END)': _open_end,
    'coalesce(since, BEGIN)': _open_start,
    'coalesce(until, last moment)': func.coalesce(_until, LAST_MOMENT),
    'coalesce(at, last moment)': func.coalesce(_at, LAST_MOMENT),
    'until as text': cast(_until, String),
    'until as a moment': cast(_until, DateTime),
    'at as a day': cast(_at, Date),
    'until less a day': _until - 1,
    'greatest': func.greatest(_until, _since),
    'subquery column': _made.c.m,
    'handed on by a subquery': _rows.c.until,
    'alias': docs.alias('again').c.until,
}
VALUES: dict[str, Any] = {
    str(value): value
    for value in (
        END, BEGIN, SIXTH, date(9999, 12, 30), date(9999, 1, 1), LAST_MOMENT, FIRST_MOMENT, datetime(9999, 12, 31),
        datetime(9999, 12, 31, 12), datetime(1, 1, 1, 12), LAST_MOMENT.replace(tzinfo=UTC),
        FIRST_MOMENT.replace(tzinfo=UTC), datetime(9999, 12, 31, tzinfo=UTC), LAST, FIRST, 'Dec 31, 9999', '2024-03-06',
    )
}  # fmt: skip
COMPARED: dict[str, Callable[[Any, Any], Any]] = {
    '<': operator.lt,
    '<=': operator.le,
    '>': operator.gt,
    '>=': operator.ge,
    '==': operator.eq,
    '!=': operator.ne,
    'turned': lambda side, value: value <= side,
    'not <=': lambda side, value: not_(side <= value),
    'in': lambda side, value: side.in_([value, value]),
    'between to': lambda side, value: side.between(SIXTH, value),
    'between from': lambda side, value: side.between(value, SIXTH),
    'distinct': lambda side, value: side.is_distinct_from(value),
    'or none': lambda side, value: or_(side.is_(None), side <= value),
}


@ON_ASYNCPG
@pytest.mark.parametrize('side', SIDES)
async def test_every_comparison_that_passes_keeps_the_same_rows_of_both_kinds(
    session: Session, async_session: AsyncSession, side: str
):
    """PRD-F31, the invariant behind the forms above: whatever is let through answers alike for the day itself and for
    infinity, and as psycopg, which sends the day itself, answers over the day itself. Catches a side, a value and a
    comparison that no form names. What a driver or the database refuses is no answer."""
    kept: dict[str, list[dict[str, list[int]]]] = {}
    for stored in ('plain', 'infinity'):
        async with async_session.begin_nested() as rows:
            await async_session.run_sync(_store, stored)
            for name, value in VALUES.items():
                if (side, name) == ('until less a day', '9999-12-30'):
                    continue  # reads the last day by another one, which no check of the values can see
                for how, compare in COMPARED.items():
                    answered = await _kept(async_session, lambda c=compare, v=value: c(SIDES[side], v))
                    kept.setdefault(f'{how} {name}', []).append(answered)
            await rows.rollback()
    assert {form: both for form, both in kept.items() if both[0] != both[1]} == {}
    assert any(isinstance(both[0], list) for both in kept.values())
    _store(session)
    others = {
        f'{how} {name}': _kept_by_psycopg(session, compare(SIDES[side], value))
        for name, value in VALUES.items()
        for how, compare in COMPARED.items()
        if isinstance(kept.get(f'{how} {name}', [None])[0], list) and not _by_the_zone(side, value)
    }
    assert others == {form: kept[form][0] for form in others}


def _by_the_zone(side: str, value: object) -> bool:
    """Whether the session's zone decides what ``value`` is beside ``side``, for which each driver has its own."""
    aware = isinstance(value, datetime) and value.tzinfo is not None
    return aware != (side == 'at_tz')


def _kept_by_psycopg(session: Session, limit: Any) -> list[int]:
    with session.begin_nested():
        return _ids(_table().fetch_sync(request('id'), session, scope=_D.id.in_(select(_D.id).where(limit))))


async def _kept(session: AsyncSession, limit: Callable[[], Any]) -> Any:
    try:
        async with session.begin_nested():
            return _ids(await _table().fetch(request('id'), session, scope=_D.id.in_(select(_D.id).where(limit()))))
    except (SchemaError, DBAPIError, TypeError, ArgumentError) as error:
        return type(error).__name__


#: Every way a user sends the day
USERS: dict[str, dict[str, Any]] = {
    'search': {'search': {'value': LAST, 'regex': False}},
    'column search': {'column_search': {'until': {'value': LAST}}},
    'list': {'column_search': {'until': {'multi_values': [LAST, '2024-03-06']}}},
    'columncontrol list': {'flags': columncontrol_list('until', [LAST])},
    'pane': {'searchPanes': {'until': [LAST]}},
    'text column': criterion('note', '=', LAST),
    **{condition: criterion('until', condition, LAST) for condition in ('=', '!=', '<', '<=', '>=', 'contains')},
    'between': criterion('until', 'between', FIRST, LAST),
}


@ON_ASYNCPG
@pytest.mark.parametrize('sent', USERS)
async def test_no_request_trips_the_refusal(async_session: AsyncSession, sent: str):
    """PRD-F31: catches a check that reads the statement with the user's values in it, so that anyone who searches for
    9999-12-31 gets the app an error. Which rows such a filter finds is tests/test_sql_search.py's."""
    await async_session.run_sync(_store)
    columns = [Column('id'), Column('until', type='date'), Column('note')]
    table = SQLTable(docs, columns, unique_key='id', base_filter=text("until < '9999-01-01'"))
    params = request('id', 'until', 'note', **USERS[sent])
    response = await table.fetch(params, async_session, scope=_until.between(FIFTH, END))
    assert (response.error, response.recordsTotal) == (None, 2)


@ON_ASYNCPG
async def test_a_query_text_of_the_day_does_not_trip_the_refusal(async_session: AsyncSession):
    """PRD-F31, PRD-F50: the query text is a value inside the app's own pair. Catches a check of the pair that reads it."""
    await async_session.run_sync(_store)
    table = _table(full_text_search=FullTextSearch(lambda words: (_D.note.contains(words), _D.id)))
    assert _ids(await table.fetch(request('id'), async_session, query_text=LAST)) == [4]


@ON_ASYNCPG
async def test_a_function_that_gave_a_limits_value_is_not_called_in_a_later_request(async_session: AsyncSession):
    """PRD-F31: SQLAlchemy keeps the statement of one shape with the first request's function in it. Catches a request
    that fails, or is refused, by what an earlier one's function answers now."""
    table, asked = _table(), list[date]()

    def day() -> date:
        asked.append(SIXTH)
        return SIXTH

    await async_session.run_sync(_store)
    by_function: Any = bindparam('day_of_request', callable_=day, type_=Date())
    assert _ids(await table.fetch(request('id'), async_session, scope=_until <= by_function)) == [1, 2]
    asked.clear()
    given = bindparam('day_of_request', FIFTH, Date())
    assert _ids(await table.fetch(request('id'), async_session, scope=_until <= given)) == [1]
    assert asked == []


class OnlyWeekdays(TypeDecorator[date]):
    """A type of the app's that takes no Sunday."""

    impl = Date
    cache_ok = True

    def process_bind_param(self, value: date | None, dialect: Dialect) -> date | None:
        if value is not None and value.weekday() > 5:
            raise ValueError('a Sunday')
        return value


@ON_ASYNCPG
async def test_a_value_that_its_type_does_not_take_fails_as_it_is_sent(async_session: AsyncSession):
    """PRD-F31: catches the check raising the type's own error, where SQLAlchemy tells the statement with it."""
    await async_session.run_sync(_store)
    with pytest.raises(StatementError, match='a Sunday'):
        await _table().fetch(request('id'), async_session, scope=_until <= literal(date(2024, 3, 10), OnlyWeekdays))


@ON_ASYNCPG
async def test_a_function_of_the_apps_by_the_name_of_coalesce_is_not_taken_for_it(async_session: AsyncSession):
    """PRD-F31: `app.coalesce()` is whatever the app made of it. Catches the last day let through as that of SQL's own."""
    limit = func.app.coalesce(_until, END, type_=Date()) >= SIXTH
    assert 'compares with the last day' in await _refusal(async_session, _table(), scope=limit)


async def _wrong(db: Session | AsyncSession, forms: Forms) -> dict[str, str]:
    """Each of ``forms`` that keeps other rows than it says, with those it kept."""
    wrong: dict[str, str] = {}
    for form, (limit, kept) in forms.items():
        if isinstance(db, Session):
            response = _table().fetch_sync(request('id'), db, scope=limit)
        else:
            response = await _table().fetch(request('id'), db, scope=limit)
        if (_ids(response), response.recordsTotal) != (kept, len(kept)):
            wrong[form] = f'kept {_ids(response)}, not {kept}'
    return wrong


@pytest.mark.parametrize('mode', ['sync', 'async'])
async def test_every_other_driver_answers_the_same_limits(session: Session, async_session: AsyncSession, mode: str):
    """PRD-F31: catches a refusal that asks for PostgreSQL, or for nothing, in place of asyncpg: every other driver sends
    the day itself."""
    if mode == 'async' and ASYNCPG:
        pytest.skip('asyncpg refuses these limits; the sync driver of this leg answers them')
    forms = MISSES | REFUSED_LAST | REFUSED_FIRST | REFUSED_TEXT | REFUSED_THOUGH_RIGHT | ANSWERED
    if session.get_bind().dialect.name == 'postgresql':
        forms |= POSTGRESQL_REFUSED | POSTGRESQL_FIRST | POSTGRESQL_ANSWERED
    if mode == 'sync':
        _store(session)
        assert await _wrong(session, forms) == {}
    else:
        await async_session.run_sync(_store)
        assert await _wrong(async_session, forms) == {}


@ON_ASYNCPG
async def test_a_long_text_in_a_limit_costs_no_more_than_its_length(async_session: AsyncSession):
    """PRD-F31: an app may put a user's own text into its scope, as the name of a folder. Catches a text of 48 KB that
    keeps the server busy for seconds, by a pattern that is tried anew from each day in it."""
    await async_session.run_sync(_store)
    for piece in ('12.31.', '31 dec ', '9999-12.', '0', '1.1.', "'9999"):
        named = ('-' + piece * 48_000)[:48_000]
        began = time.process_time()
        response = await _table().fetch(request('id'), async_session, scope=_D.note == named)
        assert _ids(response) == []
        assert time.process_time() - began < 1, piece
