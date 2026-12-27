"""The last and the first day of Python as a text names them (PRD-F31)."""

from __future__ import annotations

import re
from typing import Literal

#: The end of time a value stands for
type End = Literal['last', 'first']


def _a_day(year: str, month: str, name: str, day: str, others: str) -> re.Pattern[str]:
    """The day in every order and spelling PostgreSQL reads, wherever it stands in a text: in a list or a range, with a
    weekday, a time or a zone. ``others``: its spellings without signs, by the day of the year and as a Julian day."""
    # Bounded, as a value may be the user's: with no bound a text of `12.31.12.31.` is read again from each of its days
    time = r'(?:[^a-z0-9]{1,3}[\d:.]{1,40}(?: [a-z]{1,9})?)?'
    spelled = [
        f'{year}{sign}{first}{sign}{second}|{first}{sign}{second}{time}{sign}{year}'
        for named, sign in ((month, '[^a-z0-9]{1,3}'), (name, '[^a-z0-9]{0,3}'))
        for first, second in ((named, day), (day, named))
    ]
    # Not a part of a longer path or code, as `2024/1/1/0001`
    return re.compile(rf'(?<![a-z0-9])(?<![a-z0-9]/)(?:{"|".join((others, *spelled))})(?![\d/])')


#: The first day by its full numbers, or with slashes or points, as .NET writes its first date: `001-001` is a code
_LAST = _a_day(
    '0*9999', '12', 'dec(?:ember)?', '31', r'99991231|0*9999[.-]365|0*9999-12-30[t ](?:24|23:59:60)|j0*5373484'
)
_FIRST = _a_day('0001', '01', 'jan(?:uary)?', '0?1', '00010101|0?1[/.]0?1[/.]0001|0001/0?1/0?1|j0*1721426')
_BLANKS = re.compile(r'\s+')


def day_named(value: object) -> End | None:
    """The last or the first day where ``value`` is a text that names it, also among others."""
    read = _BLANKS.sub(' ', value.lower()) if isinstance(value, str) else ''
    if _LAST.search(read):
        return 'last'
    return 'first' if _FIRST.search(read) else None


#: What begins a text in PostgreSQL's SQL: without one, `9999, 12, 31` are numbers and `sales_99991231` is a table
_BEGINS_A_TEXT = re.compile(r"'|\$\w*\$")


def day_written(sql: str) -> End | None:
    """The same of a statement: anywhere in one that holds a text."""
    return day_named(sql) if _BEGINS_A_TEXT.search(sql) else None
