"""The last and the first day of Python written in SQL text (PRD-F31): there the day is the plain one, and wrong for
rows that asyncpg stored as infinity (``last_day``)."""

from __future__ import annotations

from collections.abc import Iterator
import re
from typing import Literal

#: The end of time a value stands for
type End = Literal['last', 'first']


#: The pieces of a statement in which a day is none (a comment, a name), and a text in quotes, whose content is a group
_QUOTED = re.compile(
    r"""
    --[^\n]* | /\*.*?\*/ | "(?:[^"]|"")*"
    | \$(?P<tag>\w*)\$ (?P<dollars>.*?) \$(?P=tag)\$
    | '(?P<text>(?:[^']|'')*)'
    """,
    re.DOTALL | re.VERBOSE,
)
_KIND = r'(?:date|timestamptz|timestamp(?:\s*\(\d\))?(?:\s+with(?:out)?\s+time\s+zone)?)'
_NAME = r'(?:\w+|"(?:[^"]|"")*")(?:\.(?:\w+|"(?:[^"]|"")*"))*'
_STARTS, _STOPS = r'(?:^|\(|\b(?:where|and|or|not)\b)\s*', r'\s*(?:$|\)|\b(?:and|or)\b)'
#: What stands before the last day and after it in the forms that are right: ``until < '9999-12-31'``, the same by
#: ``>=``, with a cast, and ``coalesce(until, '9999-12-31') >= $1``
_RIGHT_TEXT = tuple(
    (re.compile(before + '$', re.IGNORECASE), re.compile(after, re.IGNORECASE))
    for before, after in (
        (rf'{_STARTS}{_NAME}\s*(?:<|>=)\s*(?:{_KIND}\s*)?', rf'(?:\s*::\s*{_KIND})?{_STOPS}'),
        (rf'{_STARTS}{_NAME}\s*(?:<|>=)\s*cast\s*\(\s*', rf'\s*as\s+{_KIND}\s*\){_STOPS}'),
    )
)
_DEFAULT_TEXT = (
    re.compile(rf'\bcoalesce\s*\(\s*{_NAME}\s*,\s*(?:{_KIND}\s*)?$', re.IGNORECASE),
    re.compile(
        rf'(?:\s*::\s*{_KIND})?\s*\)\s*(?:<=|>=|<>|!=|<|>|=)\s*'
        rf'(?:\$\d+(?:::\w+(?:\s\w+)*?)?|current_date|current_timestamp|now\(\)){_STOPS}',
        re.IGNORECASE,
    ),
)
#: The most characters before a day that the forms above are looked for in
_BEFORE = 300


def days_in_text(sql: str) -> list[End]:
    """The last and first days written in ``sql`` in a form not known to be right for both kinds of rows."""
    return [end for quoted, end in _quoted_days(sql) if not _is_right(end, sql, quoted.span())]


def _quoted_days(sql: str) -> Iterator[tuple[re.Match[str], End]]:
    for quoted in _QUOTED.finditer(sql):
        if (end := day_named(quoted['text'] or quoted['dollars'])) is not None:
            yield quoted, end


def _is_right(end: End, sql: str, place: tuple[int, int]) -> bool:
    start, stop = place
    before = sql[max(start - _BEFORE, 0) : start]
    # At the first day the right comparisons are others: refused, as date(2, 1, 1) is as short
    forms = (_DEFAULT_TEXT, *_RIGHT_TEXT) if end == 'last' else (_DEFAULT_TEXT,)
    return any(opening.search(before) and closing.match(sql, stop) for opening, closing in forms)


#: A text that names a day and nothing else, by its parts: the year with a month and a day on either side of it, or
#: eight digits. A time may follow
def _parts(year: str, month: str, day: str, together: str) -> re.Pattern[str]:
    beside = f'(?:{month} {day}|{day} {month})'
    return re.compile(f'(?:{year}{together}|{year} {beside}|{beside} {year})(?: .*)?')


_LAST_PARTS = _parts('9999', '(?:12|dec|december)', '31', '1231')
_FIRST_PARTS = _parts('0001', '(?:0?1|jan|january)', '0?1', '0101')
_PART = re.compile(r'\d+|[a-z]+')
_NO_DAY = re.compile(r'[^\w\s:.,/+-]')


def day_named(value: object) -> End | None:
    """The last or first day where ``value`` is a text that names nothing else, in any spelling PostgreSQL reads
    (``9999-12-31``, ``99991231``, ``Dec 31, 9999``), also with a time."""
    if not isinstance(value, str) or _NO_DAY.search(value):
        return None
    parts = ' '.join(_PART.findall(value.lower()))
    if _LAST_PARTS.fullmatch(parts):
        return 'last'
    return 'first' if _FIRST_PARTS.fullmatch(parts) else None
