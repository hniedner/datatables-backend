"""An app's own limit by the last or the first day there is (PRD-F31), which asyncpg sends as PostgreSQL's `infinity` or
`-infinity`, while a row may hold that or the plain day. Through asyncpg a limit that could show more rows than the plain
reading of the day is refused, one that can only miss rows is answered with a WARNING, and one that is right for both
kinds of rows is answered silently; every other driver answers all of them as before.

Each form of a limit stands beside the ids it keeps by the plain reading, read off `DOCS` by hand. The tests of asyncpg
run on the leg whose DTB_SQL_ASYNC_URL names it, the others on every leg of PostgreSQL and on SQLite. The tables are this
module's own (``dtb_test_last_...``), created in a transaction that no test commits.
"""

from collections.abc import Callable
from datetime import UTC
from datetime import date
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from datetime import tzinfo
import logging
import operator
from pathlib import Path
from random import Random
import re
import textwrap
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
from sqlalchemy import MetaData
from sqlalchemy import String
from sqlalchemy import Table
from sqlalchemy import TypeDecorator
from sqlalchemy import and_
from sqlalchemy import bindparam
from sqlalchemy import case
from sqlalchemy import cast
from sqlalchemy import event
from sqlalchemy import exists
from sqlalchemy import func
from sqlalchemy import literal
from sqlalchemy import literal_column
from sqlalchemy import not_
from sqlalchemy import null
from sqlalchemy import or_
from sqlalchemy import select
from sqlalchemy import text
from sqlalchemy import tuple_
from sqlalchemy import union_all
from sqlalchemy.engine import Dialect
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError
from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import StatementError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import Session
from sqlalchemy.orm import column_property
from sqlalchemy.orm import registry
from sqlalchemy.orm import relationship
from sqlalchemy.sql.visitors import InternalTraversal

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
MIDNIGHT = datetime(9999, 12, 31)
LAST_UTC, FIRST_UTC = LAST_MOMENT.replace(tzinfo=UTC), FIRST_MOMENT.replace(tzinfo=UTC)
JAN, FIFTH, SIXTH = date(2024, 1, 1), date(2024, 3, 5), date(2024, 3, 6)
APRIL = datetime(2024, 4, 1)

metadata = MetaData()
docs = Table(
    'dtb_test_last_docs',
    metadata,
    SQLColumn('id', Integer, primary_key=True, autoincrement=False),
    SQLColumn('since', Date),
    SQLColumn('until', Date),
    SQLColumn('at', DateTime),
    SQLColumn('at_tz', DateTime(timezone=True)),
    SQLColumn('note', String(40)),
)
kids = Table(
    'dtb_test_last_kids',
    metadata,
    SQLColumn('id', Integer, primary_key=True, autoincrement=False),
    SQLColumn('doc_id', Integer, ForeignKey(docs.c.id)),
    SQLColumn('until', Date),
    SQLColumn('note', String(40)),
)
#: A row for each two ends beside each other, of both kinds in one table
pairs = Table(
    'dtb_test_last_pairs',
    metadata,
    SQLColumn('id', Integer, primary_key=True, autoincrement=False),
    SQLColumn('since', Date),
    SQLColumn('until', Date),
    SQLColumn('other_until', Date),
    SQLColumn('at', DateTime),
    SQLColumn('at_tz', DateTime(timezone=True)),
)


class Doc:
    id: Any = None
    until: Any = None
    kids: Any = None
    shown_open: Any = None

    @hybrid_property
    def is_open(self) -> Any:
        return self.until == date.max


class Kid:
    until: Any = None


_mapped = registry()
_mapped.map_imperatively(Kid, kids)
_mapped.map_imperatively(
    Doc, docs, properties={'kids': relationship(Kid), 'shown_open': column_property(docs.c.until == date.max)}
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
STORED = ['plain', 'infinity']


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
        session.execute(docs.insert().values(id=key, note=LAST if key == 4 else 'kiwi', at_tz=zoned, **days))
    for key, doc, until in KIDS:
        session.execute(kids.insert().values(id=key, doc_id=doc, until=written(until), note='kiwi'))


# -- the forms of a limit, each with the ids its plain reading keeps ---


class EndMark(TypeDecorator[date]):
    """A day of the app's, whose mark for "no end" is 2000-01-01, stored as the last day."""

    impl = Date
    cache_ok = True

    def process_bind_param(self, value: date | None, dialect: Dialect) -> date | None:
        return date.max if value == date(2000, 1, 1) else value


class Wrapped(TypeDecorator[date]):
    """A day of the app's, around which its type writes SQL."""

    impl = Date
    cache_ok = True

    def bind_expression(self, bindparam: Any) -> Any:
        return func.coalesce(bindparam, null())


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


_D: Any = docs.c
_Doc: Any = Doc
_until, _since, _at, _at_tz = _D.until, _D.since, _D.at, _D.at_tz
_held = exists().where(kids.c.doc_id == _D.id)
_counted = select(
    _D.id, _until, select(func.count()).select_from(kids).where(kids.c.doc_id == _D.id).scalar_subquery().label('held')
).subquery()


def _open_end(c: Any, last: date = END) -> Any:
    return func.coalesce(c.until, last)


def _open_start(c: Any) -> Any:
    return func.coalesce(c.since, BEGIN)


type Forms = dict[str, tuple[Any, list[int]]]

#: Right for both kinds of rows: of the columns of whatever source holds them
ANSWERED: dict[str, tuple[Callable[[Any], Any], list[int]]] = {
    'until <= last': (lambda c: c.until <= END, [1, 2, 3, 4]),
    'until > last': (lambda c: c.until > END, []),
    'last >= until': (lambda c: literal(END) >= c.until, [1, 2, 3, 4]),
    'last < until': (lambda c: literal(END) < c.until, []),
    'not_(<= last)': (lambda c: not_(c.until <= END), []),
    'since >= first': (lambda c: c.since >= BEGIN, [1, 2, 3, 4]),
    'since < first': (lambda c: c.since < BEGIN, []),
    'first <= since': (lambda c: literal(BEGIN) <= c.since, [1, 2, 3, 4]),
    'between(day, last)': (lambda c: c.until.between(SIXTH, END), [2, 3, 4]),
    'not_(between(day, last))': (lambda c: not_(c.until.between(SIXTH, END)), [1]),
    'not_(between(first, day))': (lambda c: ~c.since.between(BEGIN, JAN), [4]),
    'between(today, last)': (lambda c: c.until.between(func.current_date(), END), [3, 4]),
    'between(first, last)': (lambda c: c.until.between(BEGIN, END), [1, 2, 3, 4]),
    'between(first, day)': (lambda c: c.since.between(BEGIN, JAN), [1, 2, 3]),
    'between(first, now)': (lambda c: c.since.between(BEGIN, func.now()), [1, 2, 3, 4]),
    'coalesce <': (lambda c: _open_end(c) < SIXTH, [1]),
    'coalesce <=': (lambda c: _open_end(c) <= SIXTH, [1, 2]),
    'coalesce >': (lambda c: _open_end(c) > SIXTH, [3, 4, 5]),
    'coalesce >=': (lambda c: _open_end(c) >= SIXTH, [2, 3, 4, 5]),
    'coalesce ==': (lambda c: _open_end(c) == SIXTH, [2]),
    'coalesce !=': (lambda c: _open_end(c) != SIXTH, [1, 3, 4, 5]),
    'day <= coalesce': (lambda c: literal(SIXTH) <= _open_end(c), [2, 3, 4, 5]),
    'coalesce >= today': (lambda c: _open_end(c) >= func.current_date(), [3, 4, 5]),
    'coalesce of the first': (lambda c: _open_start(c) <= JAN, [1, 2, 3, 5]),
    'coalesce of a moment over a day': (lambda c: func.coalesce(c.until, LAST_MOMENT) >= SIXTH, [2, 3, 4, 5]),
    'coalesce of the first moment over a day': (lambda c: func.coalesce(c.since, FIRST_MOMENT) <= JAN, [1, 2, 3, 5]),
    'day between two coalesces': (lambda c: literal(JAN).between(_open_start(c), _open_end(c)), [1, 2, 3, 5]),
    'today between a column and a coalesce': (lambda c: func.current_date().between(c.since, _open_end(c)), [3, 4]),
    'today between a coalesce and a column': (lambda c: func.current_date().between(_open_start(c), c.until), [3, 4]),
    'day between a day and a coalesce': (lambda c: literal(SIXTH).between(FIFTH, _open_end(c)), [2, 3, 4, 5]),
    'at <= last': (lambda c: c.at <= LAST_MOMENT, [1, 2, 3, 4]),
    'at > last': (lambda c: c.at > LAST_MOMENT, []),
    'last >= at': (lambda c: literal(LAST_MOMENT) >= c.at, [1, 2, 3, 4]),
    'at >= first': (lambda c: c.at >= FIRST_MOMENT, [1, 2, 3, 4]),
    'at < first': (lambda c: c.at < FIRST_MOMENT, []),
    'at between(moment, last)': (lambda c: c.at.between(datetime(2024, 3, 6), LAST_MOMENT), [2, 3, 4]),
    'at between(now, last)': (lambda c: c.at.between(func.now(), LAST_MOMENT), [3, 4]),
    'at between(first, moment)': (lambda c: c.at.between(FIRST_MOMENT, APRIL), [1, 2]),
    'at between(first, last)': (lambda c: c.at.between(FIRST_MOMENT, LAST_MOMENT), [1, 2, 3, 4]),
    'at coalesce > now': (lambda c: func.coalesce(c.at, LAST_MOMENT) > func.now(), [3, 4, 5]),
    'at coalesce of the last second > now': (
        lambda c: func.coalesce(c.at, datetime(9999, 12, 31, 23, 59, 59)) > func.now(),
        [3, 4, 5],
    ),
    'at coalesce of midnight of the day > now': (lambda c: func.coalesce(c.at, MIDNIGHT) > func.now(), [3, 4, 5]),
    'at coalesce of the first': (lambda c: func.coalesce(c.at, FIRST_MOMENT) < APRIL, [1, 2, 5]),
    'at between(now, the last second)': (
        lambda c: c.at.between(func.now(), datetime(9999, 12, 31, 23, 59, 59)),
        [4],
    ),
    'at_tz <= last': (lambda c: c.at_tz <= LAST_UTC, [1, 2, 3, 4]),
    'at_tz <= the last moment in a zone': (
        lambda c: c.at_tz <= datetime(9999, 12, 31, 18, 59, 59, 999999, timezone(timedelta(hours=-5))),
        [1, 2, 3, 4],
    ),
    'at_tz between(now, the last second)': (
        lambda c: c.at_tz.between(func.now(), datetime(9999, 12, 31, 23, 59, 59, tzinfo=UTC)),
        [4],
    ),
    'coalesce >= three days before the end': (lambda c: _open_end(c) >= date(9999, 12, 28), [3, 4, 5]),
    'coalesce <= three days after the beginning': (lambda c: _open_start(c) <= date(1, 1, 4), [1, 3, 5]),
    'at_tz >= first': (lambda c: c.at_tz >= FIRST_UTC, [1, 2, 3, 4]),
    'at_tz between(moment, last)': (lambda c: c.at_tz.between(datetime(2024, 3, 6, tzinfo=UTC), LAST_UTC), [2, 3, 4]),
    'at_tz between(first, now)': (lambda c: c.at_tz.between(FIRST_UTC, func.now()), [1, 2]),
    'at_tz coalesce > now': (lambda c: func.coalesce(c.at_tz, LAST_UTC) > func.now(), [3, 4, 5]),
}
#: Can only miss rows: right where asyncpg stored them, and no row too many where they hold the day itself
MISSES: Forms = {
    '==': (_until == END, [3, 4]),
    'last == until': (literal(END) == _until, [3, 4]),
    '>=': (_until >= END, [3, 4]),
    'last <= until': (literal(END) <= _until, [3, 4]),
    'in_': (_until.in_([END, SIXTH]), [2, 3, 4]),
    'in_ with a None': (_until.in_([None, END]), [3, 4]),
    'a hybrid property': (_Doc.is_open, [3, 4]),
    'a column_property': (_Doc.shown_open, [3, 4]),
    'under or_': (or_(_until.is_(None), _until == END), [3, 4, 5]),
    'under and_ and or_': (and_(_D.id > 3, or_(_until.is_(None), _until == END)), [4, 5]),
    'beside exists()': (and_(_held, _until == END), [3, 4]),
    'count(*) in the source': (and_(_counted.c.held > 0, _counted.c.until == END), [3, 4]),
    'first ==': (_since == BEGIN, [1, 3]),
    'first <=': (_since <= BEGIN, [1, 3]),
    'first in_': (_since.in_([BEGIN, JAN]), [1, 2, 3]),
    'the last moment': (_at == LAST_MOMENT, [3]),
    'the last moment with a zone': (_at_tz.in_([LAST_UTC]), [3]),
}
SOURCE_OF: dict[str, Any] = {'count(*) in the source': _counted}

_NEW_END, _NEW_START = date(9999, 1, 1), date(2, 1, 1)
#: Refused, with the line to write in the limit's place: the limit, its plain reading, that line and its text
DIRECT: dict[str, tuple[Any, list[int], Any, str]] = {
    name: (limit, kept, advised, line)
    for advised, line, forms in (
        (_until < _NEW_END, 'until < date(9999, 1, 1)', {
            '<': (_until < END, [1, 2]),
            '!=': (_until != END, [1, 2]),
            'last > until': (literal(END) > _until, [1, 2]),
            'last != until': (literal(END) != _until, [1, 2]),
            'not_in': (_until.not_in([END]), [1, 2]),
            'not_(==)': (not_(_until == END), [1, 2]),
            'a mark that its type makes the last day': (_until < literal(date(2000, 1, 1), EndMark), [1, 2]),
        }),
        (and_(_D.id > 1, _until < _NEW_END), 'until < date(9999, 1, 1)', {'under and_': (and_(_D.id > 1, _until < END), [2])}),
        (or_(_until < _NEW_END, _D.id == 5), 'until < date(9999, 1, 1)', {'under or_': (or_(_until < END, _D.id == 5), [1, 2, 5])}),
        (_since >= _NEW_START, 'since >= date(2, 1, 1)', {
            'first >': (_since > BEGIN, [2, 4]),
            'first !=': (_since != BEGIN, [2, 4]),
            'first not_in': (_since.not_in([BEGIN]), [2, 4]),
        }),
        (or_(_until.is_(None), _until < _NEW_END), 'or_(until.is_(None), until < date(9999, 1, 1))', {
            'is_distinct_from': (_until.is_distinct_from(END), [1, 2, 5]),
        }),
        (or_(_since.is_(None), _since >= _NEW_START), 'or_(since.is_(None), since >= date(2, 1, 1))', {
            'first is_distinct_from': (_since.is_distinct_from(BEGIN), [2, 4, 5]),
        }),
        (_at < datetime(9999, 1, 1), 'at < datetime(9999, 1, 1)', {
            'moment <': (_at < LAST_MOMENT, [1, 2, 4]),
            'moment !=': (_at != LAST_MOMENT, [1, 2, 4]),
        }),
        (_at >= datetime(2, 1, 1), 'at >= datetime(2, 1, 1)', {'first moment >': (_at > FIRST_MOMENT, [2, 3, 4])}),
        (_at_tz < datetime(9999, 1, 1, tzinfo=UTC), 'at_tz < datetime(9999, 1, 1, tzinfo=UTC)', {
            'zoned !=': (_at_tz != LAST_UTC, [1, 2, 4]),
            'zoned <, in another zone': (_at_tz < LAST_UTC.replace(hour=18, tzinfo=timezone(timedelta(hours=-5))), [1, 2, 4]),
        }),
        (_at_tz >= datetime(2, 1, 1, tzinfo=UTC), 'at_tz >= datetime(2, 1, 1, tzinfo=UTC)', {
            'zoned first !=': (_at_tz != FIRST_UTC, [2, 3, 4]),
        }),
    )
    for name, (limit, kept) in forms.items()
}  # fmt: skip
_ended_docs = select(_D.id).where(_until != END).subquery()
#: Refused because the day stands where the library does not judge it
NESTED: Forms = {
    'not_ around or_': (not_(or_(_until == END, _D.id == 1)), [2]),
    'not_ around and_': (not_(and_(_until == END, _D.id == 3)), [1, 2, 4, 5]),
    'case': (case((_until == END, 1), else_=0) == 0, [1, 2, 5]),
    'case of the first day': (case((_since == BEGIN, 1), else_=0) == 0, [2, 4, 5]),
    'exists': (exists().where(kids.c.doc_id == _D.id, kids.c.until < END), [1, 2, 4]),
    'exists, right in itself': (exists().where(kids.c.doc_id == _D.id, kids.c.until <= END), [1, 2, 3, 4]),
    'in_(select)': (_D.id.in_(select(_D.id).where(_until == END)), [3, 4]),
    'any()': (_Doc.kids.any(Kid.until == END), [3, 4]),
    'a joined subquery': (_D.id == _ended_docs.c.id, [1, 2]),
    'a joined CTE': (_D.id == select(_D.id).where(_until == END).cte('open_docs').c.id, [3, 4]),
    'nullif': (func.nullif(_until, END).is_not(None), [1, 2]),
    'coalesce >= two days before the end': (_open_end(_D) >= date(9999, 12, 29), [3, 4, 5]),
    'coalesce <= two days after the beginning': (_open_start(_D) <= date(1, 1, 3), [1, 3, 5]),
    'coalesce of three': (func.coalesce(_until, _since, END) >= SIXTH, [2, 3, 4, 5]),
    'coalesce of a CASE': (func.coalesce(case((_D.id > 1, _until)), END) >= SIXTH, [1, 2, 3, 4, 5]),
    'coalesce by op': (_open_end(_D).op('<', is_comparison=True)(SIXTH), [1]),
    'the last day between two columns': (literal(END).between(_since, _until), [3, 4]),
    'a day between a CASE and a coalesce': (literal(SIXTH).between(case((_D.id > 1, _since)), _open_end(_D)), [2, 3]),
    'both ends in a list': (_until.in_([END, BEGIN]), [3, 4]),
    'SQL text for the column': (literal_column('until', Date) <= END, [1, 2, 3, 4]),
    'at most, by a type that writes SQL around its value': (_until <= literal(END, Wrapped), [1, 2, 3, 4]),
    'at most, written into the SQL': (_until <= bindparam('written', END, Date, literal_execute=True), [1, 2, 3, 4]),
    'tuple_': (tuple_(_D.id, _until).in_([(3, END), (2, END)]), [3]),
    'op': (_until.op('<', is_comparison=True)(END), [1, 2]),
    'a construct of the app': (Turned(_until <= END), [1, 2]),
    'a type that writes SQL around its value': (_until < literal(END, Wrapped), [1, 2]),
}
#: The same, as PostgreSQL alone reads them
POSTGRESQL_NESTED: Forms = {
    'greatest': (func.greatest(_until, _since) == END, [3, 4]),
    'cast of the value': (_until < cast(END, Date), [1, 2]),
    'cast of the column': (cast(_until, DateTime) < LAST_MOMENT, [1, 2, 3, 4]),
    'date.max beside a DateTime': (_at != END, [1, 2, 3]),
    'the last second beside columns of two kinds': (_at.between(_until, datetime(9999, 12, 31, 23, 59, 59)), [2, 4]),
    'midnight of the day beside a Date': (_until != MIDNIGHT, [1, 2]),
    'midnight of the day beside a Date, under a not_': (not_(and_(_until == MIDNIGHT, _D.id > 0)), [1, 2]),
    'midnight of the day beside a coalesce of a Date': (func.coalesce(_until, SIXTH) != MIDNIGHT, [1, 2, 5]),
    'the last second beside a Date, under a not_': (
        not_(and_(_until < datetime(9999, 12, 31, 23, 59, 59), _D.id > 1)),
        [1],
    ),
    'the last second in a subquery beside a moment': (
        _at
        >= select(func.min(kids.c.until)).where(kids.c.until > datetime(9999, 12, 31, 23, 59, 59)).scalar_subquery(),
        [],
    ),
    'midnight of the day in a subquery': (~exists().where(kids.c.doc_id == _D.id, kids.c.until == MIDNIGHT), [1, 2, 5]),
}
_by_name = _until < bindparam('end', type_=Date)
#: Refused where the day comes by `.params()`, which SQLAlchemy 2.1 keeps beside the statement and 2.0 puts in its place
BY_PARAMS: Forms = {
    'text': (text('until < :end').params(end=END), [1, 2]),
    'text under and_': (and_(_D.id > 1, text('until < :end').params(end=END)), [2]),
    'text of the last moment': (text('at < :end').params(end=LAST_MOMENT), [1, 2, 4]),
    'text of the first day': (text('since > :first').params(first=BEGIN), [2, 4]),
    'a subquery': (_D.id.not_in(select(docs.alias('named').c.id).where(text('named.until >= :end')).params(end=END)), [1, 2, 5]),
    'a joined subquery': (_D.id == select(_D.id).where(_by_name).params(end=END).subquery().c.id, [1, 2]),
    'a value in place of a default': (
        _D.id.in_(select(_D.id).where(_until < bindparam('end', SIXTH, Date)).params(end=END)), [1, 2],
    ),
    'the outer of two': (
        _D.id.in_(select(select(_D.id).where(_by_name).params(end=SIXTH).subquery().c.id).params(end=END)), [1, 2],
    ),
}  # fmt: skip
#: Refused before anything is sent: no other driver's reading of them is stated here
NEVER_SENT: dict[str, Any] = {
    'a naive last moment beside a zoned column': _at_tz != LAST_MOMENT,
    "a function of the app's by the name of coalesce": func.app.coalesce(_until, END, type_=Date()) >= SIXTH,
}

#: By the day written in SQL text: answered with a WARNING
TEXT_OF_THE_DAY: Forms = {
    'text !=': (text("until != '9999-12-31'"), [1, 2]),
    'text <': (text("until < '9999-12-31'"), [1, 2]),
    'text of the first day': (text("since != '0001-01-01'"), [2, 4]),
    'literal_column': (_until != literal_column("'9999-12-31'"), [1, 2]),
    'literal_column of the first day': (_since > literal_column("'0001-01-01'"), [2, 4]),
    'text in a subquery': (
        exists().where(kids.c.doc_id == _D.id, text("dtb_test_last_kids.until != '9999-12-31'")),
        [1, 2, 4],
    ),
}
TEXT_OF_NO_SUCH_DAY: Forms = {
    'text of the advised day': (text("until < '9999-01-01'"), [1, 2]),
    'text of the day before': (text("until < '9999-12-30' AND id < 3"), [1, 2]),
    'text of the second year': (text("since >= '0002-01-01'"), [2, 4]),
    'text without a day': (text('id > 0'), [1, 2, 3, 4, 5]),
    'literal_column of another day': (_until < literal_column("'2024-03-06'"), [1]),
}

# -- the tests ---


def _table(source: Any = docs, **options: Any) -> SQLTable:
    return SQLTable(source, [Column('id')], unique_key='id', **options)


def _ids(response: DTResponse) -> list[int]:
    assert response.error is None, response.error
    return sorted(row['id'] for row in response.data)


def _logged(caplog: pytest.LogCaptureFixture) -> list[Any]:
    return [record for record in caplog.records if record.name == 'datatables_backend']


def _one_warning(caplog: pytest.LogCaptureFixture, argument: str) -> Any:
    """The one record, which is a WARNING about ``argument``."""
    (record,) = _logged(caplog)
    message = record.getMessage()
    assert message.startswith('datatables_limit_by_the_last_day'), message
    assert (record.levelno, record.argument) == (logging.WARNING, argument)
    assert argument in message
    return record


async def _refusal(session: AsyncSession, table: SQLTable, **given: Any) -> str:
    """The message of the refusal, which came before a statement read a row of the module's tables."""
    sent: list[str] = []
    event.listen(session.get_bind(), 'before_cursor_execute', lambda *args: sent.append(args[2]))
    with pytest.raises(SchemaError) as refused:
        await table.fetch(request('id', search={'value': 'secret-word', 'regex': False}), session, **given)
    assert [statement for statement in sent if 'dtb_test_last_' in statement] == []
    assert 'secret-word' not in str(refused.value)
    return str(refused.value)


_nested_rows = select(select(docs).subquery()).subquery()
#: Where a limit that is right for both kinds stands: the source, what is beside it, and the rows that drops
AROUND: dict[str, tuple[Any, Any, set[int]]] = {
    'the table': (docs, None, set()),
    'select(docs)': (select(docs).subquery(), None, set()),
    'a select of a select': (_nested_rows, None, set()),
    'a CTE': (select(docs).cte('whole'), None, set()),
    'an alias': (docs.alias('other'), None, set()),
    'a union': (union_all(select(docs).where(_D.id < 3), select(docs).where(_D.id >= 3)).subquery(), None, set()),
    'beside exists()': (docs, _held, {5}),
    'beside any()': (docs, _Doc.kids.any(), {5}),
    'beside text()': (docs, text('id > 0'), set()),
    "beside op('%')": (docs, _D.id.op('%')(100) > 0, set()),
}


@ON_ASYNCPG
@pytest.mark.parametrize('stored', STORED)
@pytest.mark.parametrize('around', AROUND)
async def test_a_limit_that_is_right_for_both_kinds_of_rows_is_answered_silently(
    async_session: AsyncSession, caplog: pytest.LogCaptureFixture, around: str, stored: str
):
    """PRD-F31: catches a usual limit ("valid today" among them) refused or warned about, over a source that hands the
    day on or beside a part without the day, and one that answers other rows than the plain reading."""
    await async_session.run_sync(_store, stored)
    source, beside, dropped = AROUND[around]
    found, expected = dict[str, Any](), dict[str, Any]()
    for form, (limit, kept) in ANSWERED.items():
        scope = limit(source.c) if beside is None else and_(beside, limit(source.c))
        try:
            response = await _table(source).fetch(request('id'), async_session, scope=scope)
        except SchemaError as refused:
            found[form] = str(refused)
        else:
            found[form] = _ids(response)
        expected[form] = [row for row in kept if row not in dropped]
    assert found == expected
    assert caplog.records == []


@ON_ASYNCPG
@pytest.mark.parametrize('argument', ['scope', 'base_filter'])
@pytest.mark.parametrize('form', MISSES)
async def test_a_limit_that_can_only_miss_rows_is_answered_with_one_warning(
    async_session: AsyncSession, caplog: pytest.LogCaptureFixture, form: str, argument: str
):
    """PRD-F31: it works for an app whose rows asyncpg stored, and shows no row too many. Catches such an app stopped, a
    row that the limit is to hide, a warning for each request, and one that does not say what to write."""
    limit, kept = MISSES[form]
    source = SOURCE_OF.get(form, docs)
    table = _table(source, **({argument: limit} if argument == 'base_filter' else {}))
    given = {argument: limit} if argument == 'scope' else {}
    await async_session.run_sync(_store, 'infinity')
    assert _ids(await table.fetch(request('id'), async_session, **given)) == kept
    await async_session.rollback()
    await async_session.run_sync(_store)
    assert set(_ids(await table.fetch(request('id'), async_session, **given))) < set(kept)
    record = _one_warning(caplog, argument)
    assert record.table in record.getMessage()
    assert source is not docs or record.table == 'dtb_test_last_docs'
    assert ('date(' if form.startswith('first') else 'date(9999, 1, 1)') in record.getMessage()


@ON_ASYNCPG
@pytest.mark.parametrize('form', DIRECT)
async def test_a_comparison_that_could_show_more_is_refused_with_the_line_to_write(
    async_session: AsyncSession, caplog: pytest.LogCaptureFixture, form: str
):
    """PRD-F31: catches such a comparison answered, a message with the line of another column, end or kind of value, and
    advice that is refused or warned about itself or keeps other rows. Row 4's moment, midnight of the last day, is in
    the last year, which the advised moment gives up."""
    _, kept, advised, line = DIRECT[form]
    for stored in STORED:
        async with async_session.begin_nested() as begun:
            await async_session.run_sync(_store, stored)
            message = await _refusal(async_session, _table(), scope=DIRECT[form][0])
            assert re.search(rf'^scope .*Write {re.escape(line)}(, which| \(and)', message), message
            ignored = {4} if 'datetime' in line else set[int]()
            given = _ids(await _table().fetch(request('id'), async_session, scope=advised))
            assert set(given) - ignored == set(kept) - ignored
            await begun.rollback()
    assert caplog.records == []


@ON_ASYNCPG
@pytest.mark.parametrize('form', NESTED | POSTGRESQL_NESTED | NEVER_SENT | {f'params, {key}': key for key in BY_PARAMS})
async def test_the_day_where_it_is_not_judged_is_refused(async_session: AsyncSession, form: str):
    """PRD-F31: catches the day let through under a NOT, in a CASE, a subquery, a function, a cast or a construct, where
    "can only miss rows" no longer holds."""
    await async_session.run_sync(_store)
    limit = NEVER_SENT[form] if form in NEVER_SENT else (NESTED | POSTGRESQL_NESTED | _named_by_params())[form][0]
    message = await _refusal(async_session, _table(), scope=limit)
    assert [part for part in ('scope', 'date(9999, 1, 1)', '<') if part not in message] == [], message


#: Each line of advice there is, in the guide, the notes and the messages, beside the limit it takes the place of. A
#: line is run as it is printed: `day` is a usual day, `other` what is compared with a missing day of its own
ADVICE: dict[str, Callable[[Any], Any]] = {
    'until < date(9999, 1, 1)': lambda c: c.until < END,
    'until >= date(9999, 1, 1)': lambda c: c.until >= END,
    'since >= date(2, 1, 1)': lambda c: c.since > BEGIN,
    'since < date(2, 1, 1)': lambda c: c.since <= BEGIN,
    'or_(until.is_(None), until < date(9999, 1, 1))': lambda c: c.until.is_distinct_from(END),
    'or_(since.is_(None), since >= date(2, 1, 1))': lambda c: c.since.is_distinct_from(BEGIN),
    'or_(until.is_(None), until >= date(9999, 1, 1))': lambda c: _open_end(c) == END,
    'or_(since.is_(None), since < date(2, 1, 1))': lambda c: _open_start(c) == BEGIN,
    'or_(until.is_(None), until >= day)': lambda c: _open_end(c) >= SIXTH,
    'or_(since.is_(None), since <= day)': lambda c: _open_start(c) <= SIXTH,
    'until >= day': lambda c: c.until.between(SIXTH, END),
    'since <= day': lambda c: c.since.between(BEGIN, SIXTH),
    'or_(until < date(9999, 1, 1), until >= date(9999, 1, 1))': lambda c: c.until <= END,
    'at < datetime(9999, 1, 1)': lambda c: c.at < LAST_MOMENT,
    'at >= datetime(2, 1, 1)': lambda c: c.at > FIRST_MOMENT,
    'at_tz < datetime(9999, 1, 1, tzinfo=UTC)': lambda c: c.at_tz < LAST_UTC,
    'at_tz >= datetime(2, 1, 1, tzinfo=UTC)': lambda c: c.at_tz > FIRST_UTC,
    'or_(until.is_(None), until >= date(9999, 1, 1), and_(other.is_not(None), until >= other))': (
        lambda c: _open_end(c) >= func.coalesce(c.other_until, END)
    ),
}
_inner = pairs.alias('inner_pairs')
_same_row = _inner.c.id == pairs.c.id
#: Where an app may write a line: in each, a row that the line drops for a missing day counts another way
PLACES: dict[str, Callable[[Callable[[Any], Any]], Any]] = {
    'alone': lambda line: line(pairs.c),
    'not_': lambda line: not_(and_(line(pairs.c), pairs.c.id > 0)),
    'case': lambda line: case((line(pairs.c), 1), else_=0) == 0,
    'exists': lambda line: exists().where(_same_row, line(_inner.c)),
    'not exists': lambda line: ~exists().where(_same_row, line(_inner.c)),
    'exists of not_': lambda line: exists().where(_same_row, not_(and_(line(_inner.c), _inner.c.id > 0))),
    'not_in': lambda line: pairs.c.id.not_in(select(_inner.c.id).where(line(_inner.c))),
}


def _store_pairs(session: Session, both_kinds: bool) -> None:
    metadata.create_all(session.connection())
    ends = [None, '2024-03-05', '2024-03-07', LAST, 'infinity']
    starts = [None, '2024-03-05', '2024-03-07', FIRST, '-infinity']
    moments = [None, '2024-03-06 12:00', LATEST, 'infinity', EARLIEST, '-infinity']
    plain = {'infinity': LAST, '-infinity': FIRST}
    plain_moment = {'infinity': LATEST, '-infinity': EARLIEST}

    def written(value: str | None, plainly: dict[str, str], zone: str = '') -> Any:
        kept = value if both_kinds or value is None else plainly.get(value, value)
        return None if kept is None else literal_column(f"'{kept}{'' if 'inf' in kept else zone}'")

    for key in range(25):
        first, second, moment = key // 5, key % 5, moments[key % 6]
        session.execute(
            pairs.insert().values(
                id=key + 1,
                since=written(starts[first], plain),
                until=written(ends[first], plain),
                other_until=written(ends[second], plain),
                at=written(moment, plain_moment),
                at_tz=written(moment, plain_moment, '+00'),
            )
        )


def _as_printed(line: str) -> Callable[[Any], Any]:
    names = {'and_': and_, 'or_': or_, 'date': date, 'datetime': datetime, 'UTC': UTC, 'day': SIXTH}
    return lambda c: eval(line, names | dict(c.items()) | {'other': c.other_until})  # noqa: S307  # the guide's line


@ON_ASYNCPG
@pytest.mark.parametrize('place', PLACES)
async def test_each_line_of_advice_is_right_wherever_it_is_written(
    session: Session, async_session: AsyncSession, caplog: pytest.LogCaptureFixture, place: str
):
    """PRD-F31: rows of both kinds in one table, against what psycopg answers to the limit itself over the day alone.
    Catches advice that shows a row too many, loses one, or is refused or warned about where an app follows it."""
    source, put = pairs, PLACES[place]
    with session.begin_nested() as begun:
        _store_pairs(session, both_kinds=False)
        right = {line: _by_psycopg(session, source, put(limit)) for line, limit in ADVICE.items()}
        begun.rollback()
    await async_session.run_sync(_store_pairs, True)
    found = {
        line: set(_ids(await _table(source).fetch(request('id'), async_session, scope=put(_as_printed(line)))))
        for line in ADVICE
    }
    assert found == right
    assert caplog.records == []
    assert sum(0 < len(kept) < 25 for kept in right.values()) >= len(ADVICE) - 1  # each line tells rows apart


_ROOT = Path(__file__).parent.parent


def _guide() -> str:
    guide = (_ROOT / 'docs' / 'databases.md').read_text()
    return guide.split('### asyncpg sends the day 9999-12-31 as `infinity`')[1].split('\n### ')[0]


def test_no_advice_is_printed_that_is_not_run():
    """PRD-F31: catches a line in the guide, the notes or the message that the test above does not hold, and a line held
    there that the guide does not give."""
    notes = (_ROOT / 'CHANGELOG.md').read_text().split('\n## [2.8.3]')[1].split('\n## [')[0]
    usage = (_ROOT / 'docs' / 'usage.md').read_text().split('compare with 9999-01-01, not with 9999-12-31')[1]
    texts = ' '.join((_guide(), notes, usage.split('\n- ')[0]))
    told = {code.replace('docs.c.', '').replace('until_at', 'at') for code in re.findall(r'`([^`\n]+)`', texts)}
    dated = {code for code in told if re.search(r'(<|>=|>|==|coalesce).*\((9999|2), 1, 1', code)}
    assert dated
    assert dated - set(ADVICE) == set()
    assert {line for line in ADVICE if not line.startswith('at')} - told == set()
    assert {line for _, _, _, line in DIRECT.values()} - set(ADVICE) == set()


@ON_ASYNCPG
async def test_the_message_for_a_day_deeper_in_a_limit_gives_lines_that_hold(async_session: AsyncSession):
    """PRD-F31: catches a message that says more than the four lines that hold in every place, and one without the way
    to the guide."""
    await async_session.run_sync(_store)
    message = await _refusal(async_session, _table(), scope=not_(or_(_until == END, _D.id == 1)))
    assert re.findall(r'\w+ \S+ date\([^)]*\)', message) == list(ADVICE)[:4]
    assert 'coalesce' not in message
    assert message.endswith('/databases/#asyncpg-sends-the-day-9999-12-31-as-infinity')


def _named_by_params() -> Forms:
    return {f'params, {form}': given for form, given in BY_PARAMS.items()}


def _searched(condition: Any) -> SQLTable:
    return _table(full_text_search=FullTextSearch(lambda words: (and_(_D.note.contains(words), condition), _D.id)))


@ON_ASYNCPG
@pytest.mark.parametrize('place', ['base_filter', 'full_text_search', 'fetch on a connection', 'fetch_sync'])
async def test_every_limit_and_every_entry_point_refuses(async_session: AsyncSession, place: str):
    """PRD-F31: catches a `base_filter` or a `full_text_search` condition that the check does not read, a refusal under
    another argument's name, and a check that only `fetch` on an `AsyncSession` runs."""
    await async_session.run_sync(_store)
    limit = _until != END
    if place == 'base_filter':
        message = await _refusal(async_session, _table(base_filter=limit))
    elif place == 'full_text_search':
        message = await _refusal(async_session, _searched(limit), query_text='kiwi')
    else:
        with pytest.raises(SchemaError) as refused:
            if place == 'fetch_sync':
                await async_session.run_sync(lambda db: _table().fetch_sync(request('id'), db, scope=limit))
            else:
                await _table().fetch(request('id'), await async_session.connection(), scope=limit)
        message = str(refused.value)
    assert ('scope' if place.startswith('fetch') else place) in message
    assert 'until < date(9999, 1, 1)' in message


@ON_ASYNCPG
@pytest.mark.parametrize('form', TEXT_OF_THE_DAY | TEXT_OF_NO_SUCH_DAY)
async def test_the_day_in_sql_text_is_answered_with_one_warning(
    async_session: AsyncSession, caplog: pytest.LogCaptureFixture, form: str
):
    """PRD-F31: catches SQL text of the day refused, answered without a word or warned about at each request, and
    other SQL text taken for it."""
    await async_session.run_sync(_store)
    table, (limit, kept) = _table(), (TEXT_OF_THE_DAY | TEXT_OF_NO_SUCH_DAY)[form]
    for _ in range(2):
        assert _ids(await table.fetch(request('id'), async_session, scope=limit)) == kept
    if form in TEXT_OF_THE_DAY:
        _one_warning(caplog, 'scope')
    else:
        assert caplog.records == []


def _where(condition: Any) -> Any:
    return select(_D.id, _until).where(condition).subquery()


def _text_table(condition: Any) -> SQLTable:
    child = select(kids).where(condition).subquery()
    search = FullTextSearch(lambda words: (child.c.note.contains(words), child.c.id))
    return _table(full_text_search=search, child_text=ChildText(child, 'doc_id'))


def _vector_table(condition: Any) -> SQLTable:
    embedding = cast(literal('[1,0,0]', String), Vector(3)).label('embedding')
    child = select(kids.c.doc_id, embedding).where(condition).subquery()
    return _table(vector_search=VectorSearch('embedding', 3), child_vectors=ChildVectors(child, 'doc_id'))


#: A comparison that could show more, in each place of a source: the table, what `fetch` is given, the argument
REFUSED_SOURCES: dict[str, tuple[Callable[[], SQLTable], dict[str, Any], str]] = {
    **{
        f'where, {form}': (lambda condition=condition: _table(_where(condition)), {}, 'source')
        for form, condition in (
            ('<', _until < END),
            ('!=', _until != END),
            ('not_in', _until.not_in([END])),
            ('is_distinct_from', _until.is_distinct_from(END)),
            ('first >', _since > BEGIN),
        )
    },
    'a nested select': (lambda: _table(select(_where(_until != END)).subquery()), {}, 'source'),
    '.params()': (lambda: _table(select(_D.id).where(_by_name).params(end=END).subquery()), {}, 'source'),
    '.params() of a CTE': (lambda: _table(select(_D.id).where(_by_name).params(end=END).cte('ended')), {}, 'source'),
    '.params() of an ORM select': (
        lambda: _table(select(_Doc.id).where(_Doc.until < bindparam('end', type_=Date)).params(end=END).subquery()),
        {},
        'source',
    ),
    'one half of a union': (
        lambda: _table(union_all(select(_D.id).where(_D.id < 0), select(_D.id).where(_until < END)).subquery()),
        {},
        'source',
    ),
    'the ON of a join': (
        lambda: _table(select(_D.id).join(kids, and_(kids.c.doc_id == _D.id, kids.c.until != END)).subquery()),
        {},
        'source',
    ),
    'a ChildText': (lambda: _text_table(kids.c.until < END), {'query_text': 'kiwi'}, 'child_text'),
    'a ChildVectors': (lambda: _vector_table(kids.c.until != END), {'query_vector': [1.0, 0.0, 0.0]}, 'child_vectors'),
}


@ON_ASYNCPG
@pytest.mark.parametrize('place', REFUSED_SOURCES)
async def test_a_source_that_could_show_more_is_refused(async_session: AsyncSession, place: str):
    """PRD-F31: catches a select of the app's, at any depth of its FROM, that the check does not read."""
    await async_session.run_sync(_store)
    table, given, argument = REFUSED_SOURCES[place]
    message = await _refusal(async_session, table(), **given)
    assert argument in message
    assert 'date(9999, 1, 1)' in message or 'date(2, 1, 1)' in message


_right, _same = _where(_until <= END), literal(END)
_named = select(_D.id).where(_until <= bindparam('end', type_=Date)).params(end=END).subquery()
#: Answered: the table, what `fetch` is given, the argument warned about or None, the rows stored, the ids
ANSWERED_PLACES: dict[str, tuple[Callable[[], SQLTable], dict[str, Any], str | None, str, list[int]]] = {
    '==': (lambda: _table(_where(_until == END)), {}, 'source', 'infinity', [3, 4]),
    '== by .params()': (
        lambda: _table(select(_D.id).where(_until == bindparam('end', type_=Date)).params(end=END).subquery()),
        {}, 'source', 'infinity', [3, 4],
    ),
    'SQL text by .params()': (
        lambda: _table(select(_D.id).where(text('until = :end')).params(end=END).subquery()),
        {}, 'source', 'infinity', [3, 4],
    ),
    'right for both by .params(), under a limit by .params()': (
        lambda: _table(_named), {'scope': _named.c.id.in_(select(_D.id).where(_D.id < bindparam('most')).params(most=4))},
        None, 'infinity', [1, 2, 3],
    ),
    'a usual day by .params()': (
        lambda: _table(docs), {'scope': _D.id.in_(select(_D.id).where(_by_name).params(end=SIXTH))},
        None, 'infinity', [1],
    ),
    'a CASE': (lambda: _table(_where(case((_until == END, 1), else_=0) == 0)), {}, 'source', 'infinity', [1, 2, 5]),
    'a NOT': (lambda: _table(_where(not_(or_(_until == END, _D.id == 1)))), {}, 'source', 'infinity', [2]),
    'one value, right and in a NOT': (
        lambda: _table(_where(and_(_since <= _same, not_(and_(_until == _same, _D.id > 0))))),
        {}, 'source', 'infinity', [1, 2],
    ),
    'one value, right and in a HAVING': (
        lambda: _table(
            select(_D.id).where(_until <= _same).group_by(_D.id).having(func.max(_until) < _same).subquery()
        ),
        {}, 'source', 'infinity', [1, 2],
    ),
    'midnight of the day beside a Date': (
        lambda: _table(_where(_until != MIDNIGHT)), {}, 'source', 'plain', [1, 2],
    ),
    'a coalesce only shown': (
        lambda: _table(select(_D.id, func.coalesce(_until, END).label('ends')).subquery()),
        {}, 'source', 'infinity', [1, 2, 3, 4, 5],
    ),
    'SQL text': (lambda: _table(_where(text("until != '9999-12-31'"))), {}, 'source', 'plain', [1, 2]),
    'a ChildText': (lambda: _text_table(kids.c.until == END), {'query_text': 'kiwi'}, 'child_text', 'infinity', [3, 4]),
    'a condition of a search': (
        lambda: _searched(_until == END), {'query_text': 'kiwi'}, 'full_text_search', 'infinity', [3],
    ),
    'right for both': (lambda: _table(_right), {}, None, 'infinity', [1, 2, 3, 4]),
    'a coalesce beside a column': (
        lambda: _table(_where(_open_end(_D) > _since)), {}, 'source', 'infinity', [1, 2, 3, 4],
    ),
    'right for both at the first day': (
        lambda: _table(_where(_since >= BEGIN)), {}, None, 'infinity', [1, 2, 3, 4],
    ),
    'a between right for both': (
        lambda: _table(_where(_until.between(SIXTH, END))), {}, None, 'infinity', [2, 3, 4],
    ),
    'a coalesce right for both': (
        lambda: _table(_where(_open_end(_D) >= SIXTH)), {}, None, 'infinity', [2, 3, 4, 5],
    ),
    'the last second beside a moment': (
        lambda: _table(_where(_at <= datetime(9999, 12, 31, 23, 59, 59))), {}, None, 'plain', [1, 2, 4],
    ),
    'right for both, under a correlated exists()': (
        lambda: _table(_right), {'scope': exists().where(kids.c.doc_id == _right.c.id)},
        None, 'infinity', [1, 2, 3, 4],
    ),
    'a condition of a search right for both': (
        lambda: _searched(_until <= END), {'query_text': 'kiwi'}, None, 'infinity', [1, 2, 3],
    ),
}  # fmt: skip


@ON_ASYNCPG
@pytest.mark.parametrize('place', ANSWERED_PLACES)
async def test_a_source_or_search_that_is_not_refused_warns_once_or_not_at_all(
    async_session: AsyncSession, caplog: pytest.LogCaptureFixture, place: str
):
    """PRD-F31: catches a day that a source only shows or computes refused or passed without a word, a warning for
    what is right for both kinds, and a limit refused for the day of the source that its subquery names again."""
    factory, given, argument, stored, kept = ANSWERED_PLACES[place]
    await async_session.run_sync(_store, stored)
    table = factory()
    for _ in range(2):
        assert _ids(await table.fetch(request('id'), async_session, **given)) == kept
    if argument:
        _one_warning(caplog, argument)
    else:
        assert caplog.records == []


@ON_ASYNCPG
@pytest.mark.parametrize('compare', [operator.lt, operator.ne], ids=['<', '!='])
async def test_one_table_judges_each_request_by_its_own_values(async_session: AsyncSession, compare: Any):
    """PRD-F31: SQLAlchemy keeps one statement for one shape of a limit. Catches the verdict of an earlier request given
    to a later one: the day answered after an ordinary one, or an ordinary day refused after it."""
    await async_session.run_sync(_store)
    kept = [1] if compare is operator.lt else [1, 3, 4]
    table = _table()
    assert _ids(await table.fetch(request('id'), async_session, scope=compare(_until, SIXTH))) == kept
    await _refusal(async_session, table, scope=compare(_until, END))
    reversed_order = _table()
    await _refusal(async_session, reversed_order, scope=compare(_until, END))
    assert _ids(await reversed_order.fetch(request('id'), async_session, scope=compare(_until, SIXTH))) == kept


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
async def test_no_request_trips_the_refusal(async_session: AsyncSession, caplog: pytest.LogCaptureFixture, sent: str):
    """PRD-F31: catches a check that reads the statement with the user's values in it, so that anyone who searches for
    9999-12-31 gets the app an error or a WARNING. Which rows such a filter finds is tests/test_sql_search.py's."""
    await async_session.run_sync(_store)
    columns = [Column('id'), Column('until', type='date'), Column('note')]
    table = SQLTable(docs, columns, unique_key='id', base_filter=text("until < '9999-01-01'"))
    params = request('id', 'until', 'note', **USERS[sent])
    response = await table.fetch(params, async_session, scope=_until.between(FIFTH, END))
    assert (response.error, response.recordsTotal) == (None, 2)
    assert caplog.records == []


@ON_ASYNCPG
async def test_a_query_text_of_the_day_does_not_trip_the_refusal(async_session: AsyncSession):
    """PRD-F31, PRD-F50: the query text is a value inside the app's own pair. Catches a check of the pair that reads it."""
    await async_session.run_sync(_store)
    table = _table(full_text_search=FullTextSearch(lambda words: (_D.note.contains(words), _D.id)))
    assert _ids(await table.fetch(request('id'), async_session, query_text=LAST)) == [4]


def _every_form(dialect: str) -> list[tuple[str, Any, Any, list[int]]]:
    """Each form above with its name, source, limit and plain reading."""
    plain = {name: (limit, kept) for name, (limit, kept, _, _) in DIRECT.items()}
    plain |= NESTED | TEXT_OF_THE_DAY | TEXT_OF_NO_SUCH_DAY
    plain |= _named_by_params() if dialect == 'postgresql' else {}  # text of a day has no type for SQLite
    if dialect == 'postgresql':
        plain |= POSTGRESQL_NESTED
    forms = [(name, docs, limit, kept) for name, (limit, kept) in plain.items()]
    forms += [(name, SOURCE_OF.get(name, docs), limit, kept) for name, (limit, kept) in MISSES.items()]
    forms += [(name, docs, limit(_D), kept) for name, (limit, kept) in ANSWERED.items()]
    zoned = 'in a zone'  # which SQLite does not keep
    return [form for form in forms if dialect == 'postgresql' or zoned not in form[0]]


async def _fetched(mode: str, session: Session, other: AsyncSession, table: SQLTable, limit: Any) -> DTResponse:
    if mode == 'sync':
        return table.fetch_sync(request('id'), session, scope=limit)
    return await table.fetch(request('id'), other, scope=limit)


@pytest.mark.parametrize('mode', ['sync', 'async'])
async def test_every_other_driver_answers_the_same_limits_silently(
    session: Session, async_session: AsyncSession, caplog: pytest.LogCaptureFixture, mode: str
):
    """PRD-F31: catches a refusal or a WARNING that asks for PostgreSQL, or for nothing, in place of asyncpg: every other
    driver sends the day itself."""
    if mode == 'async' and ASYNCPG:
        pytest.skip('asyncpg refuses some of these limits; the sync driver of this leg answers them')
    if mode == 'sync':
        _store(session)
    else:
        await async_session.run_sync(_store)
    wrong: dict[str, list[int]] = {}
    for name, source, limit, kept in _every_form(session.get_bind().dialect.name):
        response = await _fetched(mode, session, async_session, _table(source), limit)
        if (_ids(response), response.recordsTotal) != (kept, len(kept)):
            wrong[name] = _ids(response)
    assert wrong == {}
    assert caplog.records == []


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


async def _passed(
    session: AsyncSession, caplog: pytest.LogCaptureFixture, source: Any, limit: Any
) -> tuple[set[int], bool] | None:
    """The rows a table of its own keeps and whether it warned, or None where the limit is not answered."""
    caplog.clear()
    try:
        async with session.begin_nested():
            kept = set(_ids(await _table(source).fetch(request('id'), session, scope=limit)))
    except (SchemaError, DBAPIError, TypeError, ArgumentError):
        return None
    return kept, bool(_logged(caplog))


type Passed = tuple[set[int], bool] | None


async def _both(
    session: AsyncSession, caplog: pytest.LogCaptureFixture, source: Any, limits: list[Any]
) -> list[tuple[Passed, Passed]]:
    """What each limit does over plain rows and over rows stored as infinity."""
    found: list[list[Passed]] = []
    for stored in STORED:
        async with session.begin_nested() as rows:
            await session.run_sync(_store, stored)
            found.append([await _passed(session, caplog, source, limit) for limit in limits])
            await rows.rollback()
    return list(zip(*found, strict=True))


def _holds(plain: Passed, infinity: Passed, right: set[int]) -> bool:
    """The invariant: exactly right over infinity, and over the day itself right or, with a WARNING, a part of it."""
    if plain is None or infinity is None:
        return plain == infinity
    return infinity[0] == right and plain[0] <= right and (plain[0] == right or plain[1])


@ON_ASYNCPG
@pytest.mark.parametrize('source', [docs, select(docs).subquery()], ids=['table', 'subquery'])
async def test_no_joined_limit_that_passes_shows_a_row_too_many(
    session: Session, async_session: AsyncSession, caplog: pytest.LogCaptureFixture, source: Any
):
    """PRD-F31, the invariant under any NOT, AND and OR. Catches a part let through where something negates it, and
    rows missed without a word."""
    choose = Random(20261227)  # noqa: S311  # the same limits in each run
    limits = [_joined(choose, _conditions(source.c), 3) for _ in range(250)]
    found = await _both(async_session, caplog, source, limits)
    _store(session)
    right = [set(_ids(_table(source).fetch_sync(request('id'), session, scope=limit))) for limit in limits]
    assert [
        str(limit) for limit, hidden, both in zip(limits, right, found, strict=True) if not _holds(*both, hidden)
    ] == []
    passed = [(plain[0] != hidden) for hidden, (plain, _) in zip(right, found, strict=True) if plain is not None]
    assert (sum(passed) > 10, len(passed) > 50, len(limits) - len(passed) > 50) == (True, True, True)  # each kind


_again = docs.alias('again')
_handed = select(docs).subquery()
#: What a comparison may have on either side: the source and the side
SIDES: dict[str, tuple[Any, Any]] = {
    'until': (docs, _until),
    'since': (docs, _since),
    'at': (docs, _at),
    'at_tz': (docs, _at_tz),
    'coalesce(until, last)': (docs, func.coalesce(_until, END)),
    'coalesce(since, first)': (docs, func.coalesce(_since, BEGIN)),
    'coalesce(until, last moment)': (docs, func.coalesce(_until, LAST_MOMENT)),
    'coalesce(at, last moment)': (docs, func.coalesce(_at, LAST_MOMENT)),
    'coalesce(at_tz, last moment)': (docs, func.coalesce(_at_tz, LAST_UTC)),
    'until as a moment': (docs, cast(_until, DateTime)),
    'at as a day': (docs, cast(_at, Date)),
    'greatest': (docs, func.greatest(_until, _since)),
    'nullif': (docs, func.nullif(_until, SIXTH)),
    'handed on by a subquery': (_handed, _handed.c.until),
    'alias': (_again, _again.c.until),
}
#: The days themselves, and an ordinary one: any other value near an end is told apart from infinity on purpose by no one
VALUES: dict[str, Any] = {
    str(value): value for value in (END, BEGIN, SIXTH, LAST_MOMENT, FIRST_MOMENT, LAST_UTC, FIRST_UTC)
}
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
    'between itself': lambda side, value: side.between(value, value),
    'distinct': lambda side, value: side.is_distinct_from(value),
    'or none': lambda side, value: or_(side.is_(None), side <= value),
}


def _by_the_zone(side: str, value: object) -> bool:
    """Whether the session's zone decides what ``value`` is beside ``side``, for which each driver has its own."""
    aware = isinstance(value, datetime) and value.tzinfo is not None
    return aware != ('at_tz' in side)


def _by_psycopg(session: Session, source: Any, limit: Any) -> set[int]:
    with session.begin_nested():
        return set(_ids(_table(source).fetch_sync(request('id'), session, scope=limit)))


@ON_ASYNCPG
@pytest.mark.parametrize('side', SIDES)
async def test_every_comparison_that_passes_is_right_or_warns_and_misses(
    session: Session, async_session: AsyncSession, caplog: pytest.LogCaptureFixture, side: str
):
    """PRD-F31, the invariant behind the forms above, against what psycopg answers over the day itself. Catches a side,
    a value and a comparison that no form names."""
    source, column = SIDES[side]
    forms = [(how, name) for name in VALUES for how in COMPARED]
    limits = [COMPARED[how](column, VALUES[name]) for how, name in forms]
    found = await _both(async_session, caplog, source, limits)
    _store(session)
    wrong: dict[tuple[str, str], object] = {}
    for (how, name), limit, (plain, infinity) in zip(forms, limits, found, strict=True):
        if plain is None or infinity is None:
            right = set[int]()
        elif _by_the_zone(side, VALUES[name]):
            right = infinity[0]
        else:
            right = _by_psycopg(session, source, limit)
        if not _holds(plain, infinity, right):
            wrong[how, name] = (plain, infinity, right)
    assert wrong == {}
    assert any(plain for plain, _ in found)


@ON_ASYNCPG
async def test_the_guides_way_to_one_kind_of_rows_works_as_printed(async_session: AsyncSession):
    """PRD-F31, `docs/databases.md`: the statements and the listener for an app that keeps the plain day alone. Catches a
    step that fails as printed, and a day that is still sent as infinity after them."""
    section = _guide()
    count, change = (textwrap.dedent(block) for block in re.findall(r'```sql\n(.*?)```', section, re.DOTALL))
    (listener,) = re.findall(r'```python\n(.*?)```', section, re.DOTALL)
    engine = create_async_engine(SQL_URLS[1])
    try:
        exec(textwrap.dedent(listener), {'engine': engine})  # noqa: S102  # the guide's own code
        async with engine.connect() as connection:
            await connection.execute(text('CREATE TEMP TABLE docs (id int, until date)'))
            rows = "INSERT INTO docs VALUES (1, '2024-03-05'), (2, '9999-12-31'), (3, 'infinity')"
            await connection.execute(text(rows))
            assert (await connection.execute(text(count))).one() == (1, 1)
            for statement in filter(str.strip, change.split(';')):
                await connection.execute(text(statement))
            days = Table('docs', MetaData(), SQLColumn('id', Integer), SQLColumn('until', Date))
            await connection.execute(days.insert().values(id=4, until=END))
            assert (await connection.execute(text(count))).one() == (3, 0)
            ended = select(days.c.id, days.c.until).where(days.c.until < END)
            assert (await connection.execute(ended)).all() == [(1, FIFTH)]
    finally:
        await engine.dispose()


class NoOffset(tzinfo):
    """A zone of the app's that names no offset, which Python allows."""

    def utcoffset(self, _: datetime | None) -> None:
        return None

    def tzname(self, _: datetime | None) -> None:
        return None

    def dst(self, _: datetime | None) -> None:
        return None


@ON_ASYNCPG
async def test_a_moment_of_a_zone_without_an_offset_is_answered(async_session: AsyncSession):
    """PRD-F31: catches the check failing on a moment of the first year that Python cannot bring to UTC."""
    await async_session.run_sync(_store)
    limit = _at > datetime(1, 1, 1, 12, tzinfo=NoOffset())
    assert _ids(await _table().fetch(request('id'), async_session, scope=limit)) == [2, 3, 4]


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
async def test_a_function_that_gives_a_value_is_not_asked_by_the_check(
    async_session: AsyncSession, caplog: pytest.LogCaptureFixture
):
    """PRD-F31: catches the check asking `bindparam(callable_=...)`, which may give the query another value then. The
    guide names it as not detected."""
    await async_session.run_sync(_store, 'infinity')
    by_function: Any = bindparam('day', callable_=lambda: END, type_=Date())
    assert _ids(await _table().fetch(request('id'), async_session, scope=_until != by_function)) == [1, 2]
    assert caplog.records == []
