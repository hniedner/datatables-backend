"""The last and the first day of Python in a limit through asyncpg (PRD-F31), which sends ``date.max`` and
``datetime.max`` as PostgreSQL's ``infinity`` and the first ones as ``-infinity``. A row may hold that or the plain day,
so ``until < date.max`` shows the rows of the plain day, with SQLAlchemy alone too. What the app's own expression means
under its driver is the app's to say: the log tells it, and no limit is refused or changed."""

from __future__ import annotations

from collections.abc import Iterable
from collections.abc import Mapping
from datetime import date
from datetime import datetime
import logging
from typing import TYPE_CHECKING
from typing import cast

from sqlalchemy import BindParameter
from sqlalchemy.sql.elements import ClauseElement
from sqlalchemy.sql.visitors import iterate

from .limits import plain_element

if TYPE_CHECKING:
    from sqlalchemy.engine import Dialect

log = logging.getLogger('datatables_backend')

_ENDS = frozenset((date.max, date.min, datetime.max, datetime.min))


def warn_of_the_last_day(limits: Mapping[str, object], table: str, dialect: Dialect, told: set[str]) -> None:
    """Log one WARNING for each of ``limits``, by its argument's name, that holds such a day as a value and goes through
    asyncpg. ``told`` are the arguments of this table that had theirs."""
    if dialect.driver != 'asyncpg':
        return
    for argument in limits.keys() - told:
        if _holds_an_end(plain_element(limits[argument])):
            told.add(argument)
            log.warning(
                'datatables_limit_by_the_last_day: the %s of the table over %s holds 9999-12-31 or 0001-01-01, which '
                'asyncpg sends as infinity or -infinity: where rows hold the plain day, < and != show rows that the '
                'limit is to hide, and == misses them. Write until < date(9999, 1, 1) for what has ended and '
                'until >= date(9999, 1, 1) for what has no end; at the other end since >= date(2, 1, 1) and '
                'since < date(2, 1, 1)',
                argument,
                table,
                extra={'table': table, 'argument': argument},
            )


def _holds_an_end(limit: object) -> bool:
    if not isinstance(limit, ClauseElement):  # None or a bool
        return False
    binds = (cast('BindParameter[object]', each) for each in iterate(limit) if isinstance(each, BindParameter))
    return any(any(map(_is_an_end, _values(bind))) for bind in binds)


def _values(bind: BindParameter[object]) -> Iterable[object]:
    value = bind.value
    return cast('Iterable[object]', value) if isinstance(value, list | tuple | set | frozenset) else (value,)


def _is_an_end(value: object) -> bool:
    return isinstance(value, date) and _without_zone(value) in _ENDS


def _without_zone(value: date) -> date:
    return value.replace(tzinfo=None) if isinstance(value, datetime) else value
