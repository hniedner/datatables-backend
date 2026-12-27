"""The last and the first day of Python written in SQL text (PRD-F31): there the day is the plain one, and wrong for
rows that asyncpg stored as infinity (``last_day``)."""

from __future__ import annotations

from collections.abc import Iterable
from collections.abc import Iterator
import re
from typing import Literal
from typing import cast

#: The end of time a value stands for
type End = Literal['last', 'first']
#: What stands before a day and what after it, for each form that is right
type _Forms = tuple[tuple[re.Pattern[str], re.Pattern[str]], ...]


#: The pieces of a statement in which a day is none (a comment, a name), and a text in quotes, whose content is a group
_QUOTED = re.compile(
    r"""
    --[^\n]* | /\*.*?\*/ | "(?:[^"]|"")*"
    | \$(?P<tag>\w*)\$ (?P<dollars>.*?) \$(?P=tag)\$
    | '(?P<text>(?:[^']|'')*)'
    """,
    re.DOTALL | re.VERBOSE,
)
#: By which it is not sure where a text in quotes ends: a backslash, and a comment in a comment
_IN_DOUBT = re.compile(r'\\|/\*(?:(?!\*/).)*/\*', re.DOTALL)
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
    re.compile(rf'{_STARTS}coalesce\s*\(\s*{_NAME}\s*,\s*(?:{_KIND}\s*)?$', re.IGNORECASE),
    re.compile(
        rf'(?:\s*::\s*{_KIND})?\s*\)\s*(?:<=|>=|<>|!=|<|>|=)\s*'
        rf'(?:\$\d+(?:::\w+(?:\s\w+)*?)?|current_date|current_timestamp|now\(\)){_STOPS}',
        re.IGNORECASE,
    ),
)
_SELECT = re.compile(r'\bselect\b', re.IGNORECASE)
_COMMENT = re.compile(r'--|/\*')
_BETWEEN = re.compile(r'\bbetween\b', re.IGNORECASE)
#: The most characters before a day that the forms above are looked for in
_BEFORE = 300


def days_in_text(sql: str) -> list[End]:
    """The last and first days written in ``sql`` in a form not known to be right for both kinds of rows."""
    if _IN_DOUBT.search(sql):
        anywhere = _named_in(sql)
        return [] if anywhere is None else [anywhere]
    return _days_in_doubt(sql, list(_quoted_days(sql)))


def _days_in_doubt(sql: str, days: list[tuple[re.Match[str], End]]) -> list[End]:
    held = cast('Iterable[End]', frozenset(end for _, end in days))
    forms = {end: _forms(end, sql) for end in held}  # once each, as ``sql`` may be long and full of days
    return [end for quoted, end in days if not _is_right(forms[end], sql, quoted)]


def _quoted_days(sql: str) -> Iterator[tuple[re.Match[str], End]]:
    for quoted in _QUOTED.finditer(sql):
        if (end := day_named(quoted['text'] or quoted['dollars'])) is not None:
            yield quoted, end


def _is_right(forms: _Forms, sql: str, quoted: re.Match[str]) -> bool:
    start, stop = quoted.span()
    since = max(start - _BEFORE, 0)
    alone = re.fullmatch(r"'(?:9999-12-31|0001-01-01)'", quoted[0]) is not None  # no time or zone, which may be past it
    return alone and any(opening.search(sql, since, start) and closing.match(sql, stop) for opening, closing in forms)


def _forms(end: End, sql: str) -> _Forms:
    """The forms that are right in ``sql``: none beside a subquery, by which a name may be that of what is made of the
    day, as ``until - 1``, nor beside a comment, which may hide what a name is part of; and no ``coalesce()`` beside a
    ``BETWEEN``, whose upper end it may be. At the first day the right comparisons are others: refused, as
    date(2, 1, 1) is as short."""
    if len(_SELECT.findall(sql)) > 1 or _COMMENT.search(sql):
        return ()
    default = () if _BETWEEN.search(sql) else (_DEFAULT_TEXT,)
    return (*default, *_RIGHT_TEXT) if end == 'last' else default


def _a_day(year: str, month: str, name: str, day: str, others: str) -> re.Pattern[str]:
    """The day in every order and spelling PostgreSQL reads, wherever it stands in a text: in a list or a range, with a
    weekday, a time or a zone. ``others``: its spellings without signs, by the day of the year and as a Julian day."""
    time = r'(?:[^a-z0-9]{1,3}[\d:.]+(?: [a-z]+)?)?'
    spelled = [
        f'{year}{sign}{first}{sign}{second}|{first}{sign}{second}{time}{sign}{year}'
        for named, sign in ((month, '[^a-z0-9]{1,3}'), (name, '[^a-z0-9]{0,3}'))
        for first, second in ((named, day), (day, named))
    ]
    # Not a part of a longer path or code, as `2024/1/1/0001`
    return re.compile(rf'(?<![a-z0-9])(?<![a-z0-9]/)(?:{"|".join((others, *spelled))})(?![\d/])')


#: The first day by its full numbers, or with slashes, as .NET writes its first date: `001-001` is a code
_LAST = _a_day(
    '0*9999', '12', 'dec(?:ember)?', '31', r'99991231|0*9999[.-]365|0*9999-12-30[t ](?:24|23:59:60)|j0*5373484'
)
_FIRST = _a_day('0001', '01', 'jan(?:uary)?', '0?1', '00010101|0?1/0?1/0001|0001/0?1/0?1|j0*1721426')
_BLANKS = re.compile(r'\s+')


def day_named(value: object) -> End | None:
    """The last or first day where ``value`` is a text that names it, also among others."""
    return _named_in(value) if isinstance(value, str) else None


def _named_in(text: str) -> End | None:
    read = _BLANKS.sub(' ', text.lower())
    if _LAST.search(read):
        return 'last'
    return 'first' if _FIRST.search(read) else None
