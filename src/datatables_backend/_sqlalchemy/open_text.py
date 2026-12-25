"""SQL that SQLAlchemy writes as the app gave it, in a limit: where its ``OR`` ends the condition around it, the limit
is refused (PRD-F31). ``and_(text('a OR b'), c)`` is written ``a OR b AND c``, which is ``a OR (b AND c)``. What a
construct of the app's (``@compiles``) writes is known once the database is, at the request."""

from __future__ import annotations

from collections.abc import Iterable
from collections.abc import Iterator
from itertools import accumulate
from itertools import chain
from itertools import takewhile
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

#: The pieces of a text that matter, read from the left. ``whole``: a quote, a comment or a ``[name]`` that ends at the
#: same place in every database, whatever is in it. ``unsure``: a sign by which one database starts or ends one of these
#: and another does not, as a backslash, ``$$``, ``#``, ``q'[`` or a comment in a comment.
_WORDS = r'(?P<pair>[()]) | (?P<word> (?<![^\W\d]) (?:x?or|and) (?!\w) | \|\| | && )'
_PIECES = re.compile(
    r"""
    (?P<whole>
        (?<![\w$]) n? ' (?:[^'\\]|'')*+ '
        | " (?:[^"\\]|"")*+ " | ` [^`\\]*+ `
        | \[ (?:[^\]\[()'"`\\$#/-]|'[^'\]\[\\]*')*+ \]
        | /\* (?!M?!) (?:(?!/\*|\*/).)*+ \*/
        | --(?=[ \t\n]|$) [^\n\r]*+ (?!\r)
    )
    | (?P<unsure> ['"`\\$\#\[\]] | /\* | \*/ | -- )
    | """
    + _WORDS,
    re.IGNORECASE | re.DOTALL | re.VERBOSE,
)
_UNREAD = re.compile(_WORDS, re.IGNORECASE | re.VERBOSE)
_ORS, _ANDS = ('or', 'xor'), ('and',)
#: MySQL and MariaDB read ``||`` as an ``OR`` and ``&&`` as an ``AND``, where others join texts by the first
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
            'an operator or a construct of your own. SQLAlchemy writes it as it is, so an OR outside parentheses ends '
            'the condition around it, and rows that this one is to leave out are shown. An OR in a CASE counts too, in '
            'a not_() an AND, and any behind a quote or a comment that databases read in different ways. Put it in '
            "parentheses: text('(tenant = 1 OR public)')."
        )


def _closes_another(part: object) -> bool:
    """Whether SQL text surely has a ``)`` too many."""
    return is_text(part) and _open(text_of(part)) is None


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
    """Whether ``part`` may be written with an ``OR`` outside parentheses; under a ``not_()``, which binds closer, with
    an ``AND`` too. A value that SQLAlchemy compares with 1, where a database has no boolean, may have one there: ``a OR
    b = 1`` is ``a OR b``, and what is around that is asked for it."""
    held, negated = _unwrapped(part), _is(beside, operators.inv, operators.is_false)
    if negated and isinstance(held, BooleanClauseList):
        return True  # NOT a OR b, for a type_coerce()
    said = _open(_said(held, dialect))
    return said is None or not said.isdisjoint(_words(dialect, negated=negated))


def _words(dialect: Dialect | None, *, negated: bool) -> tuple[str, ...]:
    on_mysql = dialect is not None and dialect.name in _MYSQL
    ors, ands = (*_ORS, '||') if on_mysql else _ORS, (*_ANDS, '&&') if on_mysql else _ANDS
    return ors + ands if negated else ors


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


def _open(sql: str) -> set[str] | None:
    """The words in ``sql`` that may stand outside parentheses; None where one of these surely closes another than its
    own."""
    sure, behind = _pieces(sql)
    depths = list(accumulate(chain(map(_step, sure), map(_step_in_doubt, behind))))
    if min(depths[: len(sure)], default=0) < 0:
        return None
    return {said for said, depth in zip([*sure, *behind], depths, strict=True) if depth <= 0}


def _pieces(sql: str) -> tuple[list[str], list[str]]:
    """The pieces of ``sql`` before the first sign that databases read in different ways, and the parentheses and words
    behind it, where nothing is known to be a quote or a comment."""
    sure = list(takewhile(lambda piece: piece['unsure'] is None, _PIECES.finditer(sql)))
    read = next((piece.start() for piece in _PIECES.finditer(sql) if piece['unsure']), len(sql))
    return [piece[0].lower() for piece in sure], [piece[0].lower() for piece in _UNREAD.finditer(sql, read)]


def _step(said: str) -> int:
    return {'(': 1, ')': -1}.get(said, 0)


def _step_in_doubt(said: str) -> int:
    """A ``(`` may be a part of a quote, so it holds nothing, and a ``)`` may be none, so it closes one."""
    return min(_step(said), 0)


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
