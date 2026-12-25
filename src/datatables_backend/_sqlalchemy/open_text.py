"""SQL that SQLAlchemy writes as the app gave it, in a limit: where its ``OR`` ends the condition around it, the limit
is refused (PRD-F31). ``and_(text('a OR b'), c)`` is written ``a OR b AND c``, which is ``a OR (b AND c)``. What a
construct of the app's (``@compiles``) writes is known once the database is, at the request."""

from __future__ import annotations

from collections.abc import Iterable
from collections.abc import Iterator
from itertools import chain
import re
from typing import TYPE_CHECKING
from typing import cast

from sqlalchemy import BinaryExpression
from sqlalchemy import ColumnClause
from sqlalchemy import Label
from sqlalchemy import Select
from sqlalchemy import TextClause
from sqlalchemy import TypeCoerce
from sqlalchemy import UnaryExpression
from sqlalchemy.sql import operators
from sqlalchemy.sql.elements import BooleanClauseList
from sqlalchemy.sql.elements import ClauseElement
from sqlalchemy.sql.visitors import iterate

from ..protocol import SchemaError

if TYPE_CHECKING:
    from sqlalchemy.engine import Dialect
    from sqlalchemy.sql import FromClause

#: Where a word of SQL starts and ends: not in ``:case``, a value of that name, nor in ``docs.end`` or ``end$``
_WORD, _END = r'(?<![\w$#@:.])', r'(?![\w$#])'
_CASE, _CASE_END = f'{_WORD}case{_END}', f'{_WORD}end{_END}'
#: A quoted text or name, a ``CASE`` with no other in it, and the innermost parentheses: what holds its own ``OR``
_CLOSED = (
    r"""|'(?:[^']|'')*'|"(?:[^"]|"")*"|`(?:[^`]|``)*`|\([^()'"`]*\)|"""
    + rf"""{_CASE}(?:(?!{_CASE})[^'"`()])*?{_CASE_END}"""
)
#: The same and a comment
_UNREAD = re.compile(r'/\*.*?\*/|--[^\n]*' + _CLOSED, re.IGNORECASE | re.DOTALL)
#: On MySQL and MariaDB, where ``--`` starts one only before a space, and what ``/*! ... */`` holds is run
_UNREAD_MYSQL = re.compile(r'/\*(?!M?!).*?\*/|--(?=\s|$)[^\n]*' + _CLOSED, re.IGNORECASE | re.DOTALL)
#: A column that is called ``case`` or ``end``, whose point may stand apart
_COLUMN = re.compile(r'\.\s+(?:case|end)\b', re.IGNORECASE)
#: What may hold a parenthesis in a way that is not read: half a quote, a backslash, a dollar quote, brackets
_UNSURE = re.compile(r"""['"`\\$\[#]""")
#: What a database reads as a quote or a comment besides: ``'it\'s'`` and ``#`` in MySQL, ``$$it's$$`` and ``E'it\'s'``
#: in PostgreSQL, ``[it's]`` in SQL Server and SQLite, ``q'[it's]'`` in Oracle
_ESCAPED = r"""'(?:[^'\\]|\\.|'')*'"""
_MYSQL_QUOTES = _ESCAPED + r"""|"(?:[^"\\]|\\.|"")*"|#[^\n]*"""
_DOLLARS = r'(?<![\w$])\$(\w*)\$.*?\$\1\$'
_BRACKETS = r'\[(?:[^\]]|\]\])*\]'
_ALSO_QUOTED = {
    'mysql': _MYSQL_QUOTES,
    'mariadb': _MYSQL_QUOTES,
    'postgresql': rf'{_DOLLARS}|{_WORD}e{_ESCAPED}',
    'duckdb': rf'{_DOLLARS}|{_WORD}e{_ESCAPED}',
    'sqlite': _BRACKETS,
    'mssql': _BRACKETS,
    'oracle': _WORD + r"""n?q'(?:\[.*?\]|\(.*?\)|\{.*?\}|<.*?>|([^\s\[({<]).*?\1)'""",
}
#: The ``AND`` of a ``BETWEEN``, which joins no conditions
_BETWEEN = re.compile(
    rf'{_WORD}between{_END}(?:(?!\b(?:between|and|x?or)\b).)*{_WORD}and{_END}', re.IGNORECASE | re.DOTALL
)
#: Before a word: its start, or a number, which some databases read apart from it (``1OR``)
_START = r'(?:\b|(?<![\w$#])\d[\d.]*)'
_OR = _START + r'x?or\b'
_AND_OR = _START + r'(?:x?or|and)\b'
#: MySQL and MariaDB read ``||`` as an ``OR``, where others join texts by it
_MYSQL = ('mysql', 'mariadb')


def refuse_open_text(
    limit: ClauseElement, argument: str, own: frozenset[FromClause], dialect: Dialect | None = None
) -> None:
    """Raise ``SchemaError`` where SQL text or an operator of the app's in ``limit`` ends the condition around it, and
    with a ``dialect``, for which it can be written, a construct of the app's too. Also where the text closes a
    parenthesis it did not open, which would be the library's."""
    held = tuple(parts_of(limit, own))  # walked once, as a limit may be long
    if any(map(_closes_another, held)):
        raise SchemaError(
            f'{argument} holds SQL text that closes a parenthesis it does not open, and so would end the ones around '
            'the limit: rows past the other conditions would be shown. Give each parenthesis its pair.'
        )
    if any(_ends(part, beside, dialect) for beside, part in _parts(held)):
        raise SchemaError(
            f'{argument} holds SQL text with an OR beside another condition, or in a not_() or an operator: a text(), '
            'an operator or a construct of your own. SQLAlchemy writes it as it is, so the OR ends the condition '
            'around it, and rows that this one is to leave out are shown. Put it in parentheses: '
            "text('(tenant = 1 OR public)')."
        )


def _closes_another(part: object) -> bool:
    """Whether SQL text has a ``)`` too many. Not told of a text with a quote or an escape that is not read here."""
    said = _open(text_of(part), None) if is_text(part) else ''
    return ')' in said.partition('(')[0] and _UNSURE.search(said) is None


def parts_of(limit: ClauseElement, own: frozenset[FromClause]) -> Iterator[ClauseElement]:
    """The elements of ``limit``, and those of each subquery whose columns it reads, but of ``own``, the tables of the
    source: SQLAlchemy shows a column alone, and a limit may join a subquery of the app's to the source by one."""
    seen, waiting = set[object](own), [limit]
    while waiting:
        for element in cast('Iterable[ClauseElement]', iterate(waiting.pop())):
            yield element
            waiting.extend(_table_unseen(element, seen))


def _table_unseen(element: ClauseElement, seen: set[object]) -> Iterable[ClauseElement]:
    table = element.table if isinstance(element, ColumnClause) else None
    if table is None or table in seen:
        return ()
    seen.add(table)
    return (table,)


def conditions_read(read: Select[tuple[object]]) -> tuple[Iterable[ClauseElement], Iterable[ClauseElement]]:
    """The conditions of a ``select()``'s ``where()`` and those of its ``having()``."""
    return read._where_criteria, read._having_criteria  # pyright: ignore[reportPrivateUsage]


def _parts(held: Iterable[ClauseElement]) -> Iterator[tuple[object, object]]:
    """Each part of ``held``, a limit's elements, that SQLAlchemy writes beside something else, after what it is of."""
    for element in held:
        yield from ((element, part) for part in _beside_others(element))


def _beside_others(element: object) -> Iterable[object]:
    """The parts of an ``and_()``, several conditions of a ``where()`` or a ``having()``, and what an operator takes."""
    if isinstance(element, Select):
        return _conditions_beside(cast('Select[tuple[object]]', element))
    if isinstance(element, BooleanClauseList):
        return _several(element.clauses) if element.operator is operators.and_ else ()
    return () if _is(element, operators.is_true) else _taken(element)


def _taken(element: object) -> Iterable[object]:
    return element.get_children() if isinstance(element, BinaryExpression | UnaryExpression) else ()


def _conditions_beside(read: Select[tuple[object]]) -> Iterable[object]:
    """The conditions of ``read`` that stand beside another. To those of a mapped class that shares its table with its
    parent (single-table inheritance) SQLAlchemy adds its own."""
    held = conditions_read(read)
    return chain.from_iterable(held if any(map(_shares_its_table, iterate(read))) else map(_several, held))


def _shares_its_table(element: object) -> bool:
    mapper = cast('object', getattr(element, '_annotations', {}).get('parentmapper'))
    return getattr(mapper, 'single', False) is True


def _several(parts: Iterable[object]) -> list[object]:
    held = list(parts)
    return held if len(held) > 1 else []


def _ends(part: object, beside: object, dialect: Dialect | None) -> bool:
    """Whether ``part`` is written with an ``OR`` outside parentheses; under a ``not_()``, which binds closer, with an
    ``AND`` too. A value that SQLAlchemy compares with 1, where a database has no boolean, may have one there: ``a OR
    b = 1`` is ``a OR b``, and what is around that is asked for it."""
    held, negated = _unwrapped(part), _is(beside, operators.inv, operators.is_false)
    if negated and isinstance(held, BooleanClauseList):
        return True  # NOT a OR b, for a type_coerce()
    word = re.compile(_words(dialect, negated=negated), re.IGNORECASE)
    return any(map(word.search, _readings(_said(held, dialect), dialect)))


def _words(dialect: Dialect | None, *, negated: bool) -> str:
    words = _AND_OR if negated else _OR
    return words + r'|\|\|' if _is_mysql(dialect) else words


def _is_mysql(dialect: Dialect | None) -> bool:
    return dialect is not None and dialect.name in _MYSQL


def _is(element: object, *any_of: object) -> bool:
    return isinstance(element, UnaryExpression) and element.operator in any_of


def _said(element: object, dialect: Dialect | None) -> str:
    """What of ``element`` is the app's own SQL; nothing where SQLAlchemy writes it all, or it cannot be known yet."""
    if is_text(element):
        return text_of(element)
    if is_of_the_app(element):
        return '' if dialect is None else written_alone(cast('ClauseElement', element), dialect)
    return own_operator(element) or ''


def written_alone(element: ClauseElement, dialect: Dialect) -> str:
    """The SQL of a construct of the app's; nothing for one that can only be written inside a statement."""
    try:
        return str(element.compile(dialect=dialect))
    except Exception:  # whatever the app's own function raises
        return ''


def _readings(sql: str, dialect: Dialect | None) -> Iterator[str]:
    """What is open in ``sql`` as every database reads it, and as this one may, by its own quotes, which a setting of
    the server can turn off: an ``OR`` in either is one."""
    if not sql:  # as for most parts, and a limit may have many
        return
    yield _open(sql, dialect)
    if dialect is not None and dialect.name in _ALSO_QUOTED and _UNSURE.search(sql):
        yield _open(sql, dialect, _ALSO_QUOTED[dialect.name] + '|')


def _open(sql: str, dialect: Dialect | None, quoted: str = '') -> str:
    """``sql`` without what is closed in itself, and in the quotes of ``quoted``."""
    read = _UNREAD_MYSQL if _is_mysql(dialect) else _UNREAD
    unread = re.compile(quoted + read.pattern, read.flags) if quoted else read
    said, count = _COLUMN.sub('.?', sql), 1
    while count:
        said, count = unread.subn(' ? ', said)
    return _BETWEEN.sub(' ? ', said)


def _unwrapped(element: object) -> object:
    """``element`` without a label or a ``type_coerce()``, neither of which writes anything around it, and as the value
    that SQLAlchemy compares with 1 where a database has no boolean: ``a OR b = 1`` is ``a OR b``."""
    while isinstance(element, Label | TypeCoerce) or _is(element, operators.is_true):
        element = cast('object', getattr(element, 'typed_expression' if isinstance(element, TypeCoerce) else 'element'))
    return element


def is_text(element: object) -> bool:
    return isinstance(element, TextClause) or getattr(element, 'is_literal', False) is True


def text_of(element: object) -> str:
    """The SQL of a ``text()`` or a ``literal_column()`` as the app gave it. ``str()`` would write it for no database
    and ask the types of its values for that one, which the app may not know."""
    return cast('str', element.text if isinstance(element, TextClause) else getattr(element, 'name', ''))


def own_operator(element: object) -> str | None:
    """The text of an operator that SQLAlchemy does not know: the app's (``.op('OR')``), or a database's own."""
    operator = cast('object', getattr(element, 'operator', None))
    return operator.opstring if isinstance(operator, operators.custom_op) else None


def class_of(element: object) -> type:
    """The class of ``element``. SQLAlchemy makes one of its own for what a relationship or a mapped class holds."""
    return type(cast('object', getattr(element, '_Annotated__element', element)))


def is_of_the_app(element: object) -> bool:
    """Whether ``element`` is of a class of the app's."""
    return not class_of(element).__module__.startswith(('sqlalchemy.', 'datatables_backend.'))
