"""Which tables a statement reads, from the SQL that is sent (PRD-C15): each name where a table may stand. What is not
understood is said too, so that nobody takes silence for a table."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from dataclasses import field
from itertools import chain
import re

from .session import scanned

#: A word, a quoted name or a quoted text of the statement, a sign, or what stands in a pair of parentheses
type _Item = str | _Group
#: The parts of a table's name, as the statement writes each, empty for one left out; None where a table must
#: stand and no name does
type Read = tuple[str, ...] | None


class _Group(list['_Item']):
    """What stands in a pair of parentheses, or the whole statement."""


_TOKEN = re.compile(r"""'(?:[^']|'')*'|"(?:[^"]|"")*"|`(?:[^`]|``)*`|\[(?:[^\]]|\]\])*\]|[^\W\d][\w$#]*|\d[\w.]*|\S""")
_NAME = re.compile(r'["`\[]|[^\W\d]')
_QUOTES = frozenset('"`[')
#: The words after which another table stands, in a ``FROM``
_MORE = frozenset((',', 'join', 'straight_join', 'apply'))
#: The words after which no comma names a table any more
_AFTER = frozenset(
    ('where', 'group', 'order', 'having', 'union', 'intersect', 'except', 'minus', 'limit', 'offset', 'select')
)
#: What may stand between ``FROM`` and a table
_BESIDE = frozenset(('only', 'lateral'))
_QUERIES = frozenset(('select', 'from', 'table', 'values', 'with'))
_NOTHING: frozenset[str] = frozenset()


def tables_read(sql: str, dialect: str) -> frozenset[Read]:
    """The name of each table that the query ``sql`` reads, but for what its own ``WITH`` names and for functions."""
    whole = _grouped(_TOKEN.findall(scanned(sql, dialect, lambda quoted: quoted[0])))
    return frozenset(_of_query(whole, _NOTHING) if _is_query(whole) else (None,))


def bare(part: str) -> str:
    """The name that ``part`` stands for, without its quotes."""
    return part[1:-1].replace(part[-1] * 2, part[-1]) if part[:1] in _QUOTES else part


def _grouped(signs: list[str]) -> _Group:
    opened = [_Group()]
    for sign in signs:
        _read_sign(opened, sign)
    return opened[0] if len(opened) == 1 else _Group()  # which is no query


def _read_sign(opened: list[_Group], sign: str) -> None:
    """Add ``sign`` to the innermost of the groups ``opened``."""
    if sign == '(':
        opened.append(_Group())
    elif sign == ')' and len(opened) > 1:
        closed = opened.pop()
        opened[-1].append(closed)
    else:
        opened[-1].append(sign)


def _word(items: _Group, at: int) -> str:
    """The word at ``at`` in lower case, empty for anything else."""
    return _text(items, at).lower()


def _text(items: _Group, at: int) -> str:
    """What stands at ``at`` as it is written, empty for a group and for nothing."""
    item = _at(items, at)
    return item if isinstance(item, str) else ''


def _at(items: _Group, at: int) -> _Item:
    return items[at] if 0 <= at < len(items) else ''


def _is_query(items: _Group) -> bool:
    first = _at(items, 0)
    return _is_query(first) if isinstance(first, _Group) else first.lower() in _QUERIES


def _is_name(items: _Group, at: int) -> bool:
    return _NAME.match(_text(items, at)) is not None


def _of_query(items: _Group, named: frozenset[str]) -> Iterator[Read]:
    """The tables in ``items``, which may start with a ``WITH``. ``named`` is what the queries around name."""
    if _word(items, 0) != 'with':
        return _Walk(items, named).read()
    return _of_with(items, named)


def _of_with(items: _Group, named: frozenset[str]) -> Iterator[Read]:
    """Without ``RECURSIVE`` a name stands for what the ``WITH`` names only after it: before and in its own query it is
    a table's."""
    recursive = _word(items, 1) == 'recursive'
    parts = list(_parts_of_with(items, 1 + recursive))
    every = named | {name for name, _, _ in parts}
    for name, query, _ in parts:
        yield from _of_query(query, every if recursive else named)
        named |= {name}
    yield from _Walk(_Group(items[parts[-1][2] if parts else 1 :]), named).read()


def _parts_of_with(items: _Group, at: int) -> Iterator[tuple[str, _Group, int]]:
    """Each name of a ``WITH`` from ``at`` on, its query and the place behind that."""
    opened = _query_after(items, at + 1) if _is_name(items, at) else None
    if opened is None:
        return
    query, behind = opened
    yield _same(_text(items, at)), query, behind
    if _word(items, behind) == ',':
        yield from _parts_of_with(items, behind + 1)


def _query_after(items: _Group, at: int) -> tuple[_Group, int] | None:
    """The query behind ``AS`` from ``at`` on, past the names of columns, and the place behind it."""
    at += isinstance(_at(items, at), _Group)
    query = at + 1
    while _word(items, query) in ('not', 'materialized'):
        query += 1
    found = _at(items, query)
    return (found, query + 1) if _word(items, at) == 'as' and isinstance(found, _Group) else None


def _same(name: str) -> str:
    """A name that a ``WITH`` gives: in quotes as it is, else in any case."""
    return name if name[:1] in _QUOTES else name.lower()


@dataclass
class _Walk:
    """One walk over the items of a query, or over what stands in a function's parentheses."""

    items: _Group
    named: frozenset[str]
    wants: bool = False  #: whether a table must stand here
    after_from: bool = False
    found: list[Iterator[Read]] = field(default_factory=list[Iterator[Read]])

    def read(self) -> Iterator[Read]:
        at = 0
        while at < len(self.items):
            at = self._step(at)
        if self.wants:
            self._keep(None)
        return chain.from_iterable(self.found)

    def _keep(self, read: Read) -> None:
        self.found.append(iter((read,)))

    def _step(self, at: int) -> int:
        """Read what stands at ``at``; the next place."""
        item = self.items[at]
        if isinstance(item, _Group):
            self._enter(item)
        elif _word(self.items, at - 1) != '.':
            return self._take(at, item.lower())
        return at + 1

    def _enter(self, group: _Group) -> None:
        if self.wants and not _is_query(group):  # joins in parentheses
            self.found.append(_Walk(group, self.named, wants=True, after_from=True).read())
        else:
            self.found.append(_of_query(group, self.named))
        self.wants = False

    def _take(self, at: int, word: str) -> int:
        if self._starts(at, word):
            self.wants = self.after_from = True
        elif word in _AFTER:
            self._end()
        elif self.wants and word not in _BESIDE:
            return self._table(at)
        return at + 1

    def _end(self) -> None:
        if self.wants:
            self._keep(None)
        self.wants = self.after_from = False

    def _starts(self, at: int, word: str) -> bool:
        """Whether a table must stand after ``word``."""
        if word == 'from':
            return self._is_clause(at)
        if word == 'table':  # TABLE docs is a query of its own; TABLE(f()) and JSON's are functions
            return _is_name(self.items, at + 1)
        return self.after_from and word in _MORE

    def _is_clause(self, at: int) -> bool:
        """Whether tables stand behind the ``FROM`` at ``at``, as not in ``a IS DISTINCT FROM b`` or in ``EXTRACT``."""
        if _word(self.items, at - 1) == 'distinct' and _word(self.items, at - 2) in ('is', 'not'):
            return False
        return at == 0 or any(_word(self.items, before) in ('select', 'from') for before in range(at))

    def _table(self, at: int) -> int:
        """The name from ``at`` on, unless a function's or one of the ``WITH``; the place behind it."""
        self.wants = False
        parts, behind = self._parts(at)
        if not parts:
            self._keep(None)
        elif not isinstance(_at(self.items, behind), _Group) and not self._is_named(parts):
            self._keep(parts)
        return behind

    def _is_named(self, parts: tuple[str, ...]) -> bool:
        return len(parts) == 1 and _same(parts[0]) in self.named

    def _parts(self, at: int) -> tuple[tuple[str, ...], int]:
        """The parts of the name from ``at`` on, none for anything else, and the place behind it."""
        parts: list[str] = []
        while _is_name(self.items, at):
            parts.append(_text(self.items, at))
            if _word(self.items, at + 1) != '.':
                return tuple(parts), at + 1
            at += 2
            if _word(self.items, at) == '.':  # SQL Server's ``other..docs``, of the default schema
                parts.append('')
                at += 1
        return (), at + 1
