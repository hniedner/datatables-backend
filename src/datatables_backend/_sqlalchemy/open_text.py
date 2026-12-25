"""SQL that SQLAlchemy writes as the app gave it, in a limit: where its ``OR`` ends the condition around it, the limit
is refused (PRD-F31). ``and_(text('a OR b'), c)`` is written ``a OR b AND c``, which is ``a OR (b AND c)``. What a
construct of the app's (``@compiles``) writes is known once the database is, at the request."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from collections.abc import Iterable
from collections.abc import Iterator
from collections.abc import Sequence
from itertools import accumulate
from itertools import chain
from itertools import repeat
from itertools import takewhile
import re
from typing import TYPE_CHECKING
from typing import cast

from sqlalchemy import BinaryExpression
from sqlalchemy import BindParameter
from sqlalchemy import Cast
from sqlalchemy import ColumnClause
from sqlalchemy import Label
from sqlalchemy import Select
from sqlalchemy import TextClause
from sqlalchemy import TypeCoerce
from sqlalchemy import UnaryExpression
from sqlalchemy.dialects import postgresql
from sqlalchemy.sql import elements
from sqlalchemy.sql import operators
from sqlalchemy.sql import schema
from sqlalchemy.sql import selectable
from sqlalchemy.sql.elements import BooleanClauseList
from sqlalchemy.sql.elements import ClauseElement
from sqlalchemy.sql.elements import OperatorExpression
from sqlalchemy.sql.functions import FunctionElement
from sqlalchemy.sql.lambdas import LambdaElement
from sqlalchemy.sql.visitors import iterate

from ..protocol import SchemaError
from .stored import defines

if TYPE_CHECKING:
    from sqlalchemy.engine import Dialect
    from sqlalchemy.sql import FromClause
    from sqlalchemy.types import TypeEngine

#: SQLAlchemy's own classes that write no SQL of the app's, by their names in the modules they are of, as the versions
#: of SQLAlchemy differ
CLASSES = frozenset(
    kind
    for module, names in (
        (schema, 'Column Table'),
        (postgresql, 'array'),
        (
            elements,
            'ColumnClause BindParameter BinaryExpression UnaryExpression BooleanClauseList ExpressionClauseList '
            'OperatorExpression ClauseList Grouping Tuple Case Cast TryCast TypeCoerce Extract Label Null True_ '
            'False_ CollationClause CollectionAggregate Over FrameClause FunctionFilter WithinGroup AsBoolean '
            'AggregateOrderBy OrderByList',
        ),
        (
            selectable,
            'TableClause Alias Subquery CTE Join Select CompoundSelect ScalarSelect Exists SelectStatementGrouping '
            'FromGrouping TableSample Values ScalarValues Lateral TableValuedAlias _OffsetLimitParam',
        ),
    )
    for name in names.split()
    if (kind := cast('object', getattr(module, name, None))) is not None
)


#: ``text()`` and, from SQLAlchemy 2.1, ``tstring()``
_TEXTS = cast('type[ClauseElement]', getattr(elements, 'AbstractTextClause', TextClause))
#: The pieces of a text that matter, read from the left. ``whole``: a quote, a comment or a ``[name]`` that ends at the
#: same place in every database, whatever is in it. ``unsure``: a sign by which one database starts or ends one of these
#: and another does not, as a backslash, ``$$``, ``#``, ``q'[`` or a comment in a comment.
#: A word may stand right behind a number, of which Oracle's end in ``d`` or ``f`` (``1dor``); it also reads
#: parentheses of full width
_WORDS = r"""
    (?P<pair> [()\uff08\uff09] )
    | (?P<word> (?:(?<![^\W\d])|(?<=\d[df])) (?:x?or|and) (?!\w) | \|\| | && | [=<>]\s*not (?!\w) )
"""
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
    for told in _told(held, dialect):
        raise SchemaError(f'{argument} holds {told}')


def _told(held: Sequence[ClauseElement], dialect: Dialect | None) -> Iterator[str]:
    """What is wrong in ``held``, the elements of a limit."""
    for found, told in _FAULTS:
        if any(map(found, held, repeat(dialect))):
            yield told
    if any(_ends(part, beside, dialect) for beside, part in _parts(held)):
        yield _OPEN


def _closes_another(part: object, dialect: Dialect | None) -> bool:
    """Whether SQL text or an operator or a construct of the app's surely has a ``)`` too many."""
    return _open(_said(part, dialect)) is None


def _ends_in_a_comment(part: object, dialect: Dialect | None) -> bool:
    """Whether a comment to the end of its line may take in what SQLAlchemy writes behind the text."""
    sql = _said(part, dialect)
    doubt = next((piece.start() for piece in _PIECES.finditer(sql) if piece['unsure']), None)
    if doubt is None:
        return _is_a_line(deque(_PIECES.finditer(sql), maxlen=1), sql)
    return re.search(rf'({_line_signs(dialect)})[^\n]*\Z', sql[doubt:]) is not None


def _line_signs(dialect: Dialect | None) -> str:
    """The signs of a comment to the end of its line: every database reads ``--`` before a blank as one."""
    if _is_mysql(dialect):
        return r'--(?!\S)|#'
    return r'--(?!\S)' if dialect is None else '--'


def _is_a_line(last: Iterable[re.Match[str]], sql: str) -> bool:
    return any(piece[0].startswith('--') and piece.end() == len(sql) for piece in last)


def _is_a_not_compared(part: object, dialect: Dialect | None) -> bool:
    """Whether ``part`` is ``a = NOT b``, which Oracle reads with all that an ``AND`` or an ``OR`` joins to it, as ``a =
    NOT (b AND c)``."""
    if dialect is None or dialect.name != 'oracle':
        return False
    return _is_against_a_not(part) or 'not' in _bare_words(_said(part, dialect))


def _is_against_a_not(part: object) -> bool:
    other = cast('object', part.right) if isinstance(part, BinaryExpression) else None
    return _is(_unwrapped(other), operators.inv, operators.is_false)


def _is_a_lambda(part: object, _dialect: Dialect | None) -> bool:
    return isinstance(part, LambdaElement)


#: What of a limit is refused wherever it stands, each with what is told of it
_FAULTS: tuple[tuple[Callable[[object, Dialect | None], bool], str], ...] = (
    (
        _is_a_lambda,
        'a lambda, in which the library cannot check a condition. Write the condition itself in its place.',
    ),
    (
        _closes_another,
        'SQL text that closes a parenthesis it does not open, and so would end the ones around the limit: rows past '
        'the other conditions would be shown. Give each parenthesis its pair.',
    ),
    (
        _ends_in_a_comment,
        'SQL text that ends in a comment, which takes in what SQLAlchemy writes behind it, as another condition. End '
        'the comment with a line break, or leave it out.',
    ),
    (
        _is_a_not_compared,
        'a NOT behind a comparison, a = NOT b, which Oracle reads with all that stands behind it, as a = NOT (b AND '
        'c): rows past the other conditions would be shown. Write a != b, or in SQL text a = (NOT b).',
    ),
)
_OPEN = (
    'SQL text with an OR beside another condition, or in a not_() or an operator: a text(), an operator or a construct '
    'of your own. SQLAlchemy writes it as it is, so an OR outside parentheses ends the condition around it, and rows '
    'that this one is to leave out are shown. An OR in a CASE counts too, in a not_() an AND, and '
    'any behind a quote or a comment that databases read in different ways. Put it in '
    "parentheses: text('(tenant = 1 OR public)'). Where a backslash or such a sign stands in the text, write each part "
    'of the OR as a text() of its own in an or_().'
)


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
    taking = isinstance(element, BinaryExpression | UnaryExpression | OperatorExpression)
    return cast('ClauseElement', element).get_children() if taking else ()


def _conditions_beside(read: Select[tuple[object]]) -> Iterable[object]:
    """The conditions of ``read`` that stand beside another. To those of a mapped class that shares its table with its
    parent (single-table inheritance) SQLAlchemy adds its own, and to any those of a ``with_loader_criteria()``."""
    held = conditions_read(read)
    adds = bool(getattr(read, '_with_options', ())) or any(map(_shares_its_table, iterate(read)))
    return chain.from_iterable(held if adds else map(_several, held))


def _shares_its_table(element: object) -> bool:
    mapper = cast('object', getattr(element, '_annotations', {}).get('parentmapper'))
    return getattr(mapper, 'single', False) is True


def _several(parts: Iterable[object]) -> list[object]:
    held = list(parts)
    return held if len(held) > 1 else []


def _ends(part: object, beside: object, dialect: Dialect | None) -> bool:
    """Whether ``part`` may be written with an ``OR`` outside parentheses; under a ``not_()`` or a comparison, which
    bind closer, with an ``AND`` too. A value that SQLAlchemy compares with 1, where a database has no boolean, may have
    one there: ``a OR b = 1`` is ``a OR b``, and what is around that is asked for it."""
    held = _unwrapped(part)
    said = _bare_words(_said(held, dialect))
    return not said.isdisjoint(_loose(beside, dialect)) or _is_bare(held, beside)


def _is_bare(held: object, beside: object) -> bool:
    """Whether SQLAlchemy writes ``NOT a OR b`` for a ``not_()`` of a ``type_coerce()`` of an ``or_()``."""
    return isinstance(held, BooleanClauseList) and _is(beside, operators.inv, operators.is_false)


def _loose(beside: object, dialect: Dialect | None) -> tuple[str, ...]:
    """The words that bind less than what stands around them. What the app's own operator takes may hold an ``AND``, as
    that of a ``BETWEEN`` does."""
    ors, ands = _ORS, _ANDS
    if _is_mysql(dialect):
        ors, ands = (*ors, '||'), (*ands, '&&')
    takes = not isinstance(beside, Select | BooleanClauseList) and own_operator(beside) is None
    return ors + ands if takes else ors


def _is_mysql(dialect: Dialect | None) -> bool:
    return dialect is not None and dialect.name in _MYSQL


def _is(element: object, *any_of: object) -> bool:
    return isinstance(element, UnaryExpression) and element.operator in any_of


def _said(element: object, dialect: Dialect | None) -> str:
    """What of ``element`` is SQL of the app's own; nothing where SQLAlchemy writes it all or it is not known yet."""
    if dialect is not None and _writes_its_own(element, dialect):
        return written_alone(cast('ClauseElement', element), dialect)
    return text_of(element) if is_text(element) else own_operator(element) or ''


def _writes_its_own(element: object, dialect: Dialect) -> bool:
    """Whether what ``element`` writes is read from the SQL it gives: each class but those known to write none of the
    app's, a ``cast()`` where SQLAlchemy leaves it out, as MySQL has none to a Boolean, and a value whose type writes
    SQL around it."""
    if isinstance(element, BindParameter):
        return defines(cast('TypeEngine[object]', element.type), frozenset(('bind_expression',)))
    if isinstance(element, Cast):
        return _is_mysql(dialect)
    return is_of_the_app(element) or not _is_known(element)


def _is_known(element: object) -> bool:
    """Whether ``element`` writes none of the app's SQL, or is read as the app gave it (``text_of``)."""
    kind = class_of(element)
    known = kind in CLASSES or kind.__name__ == '_TStringText'  # a piece of a tstring(), which is read as a whole
    return known or is_simple_text(element) or isinstance(element, FunctionElement)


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


def _bare_words(sql: str) -> set[str]:
    """The words that ``_open`` gives, without the comparison before a ``NOT``."""
    return {re.sub(r'[=<>]\s*', '', word) for word in _open(sql) or ()}


def _pieces(sql: str) -> tuple[list[str], list[str]]:
    """The pieces of ``sql`` before the first sign that databases read in different ways, and the parentheses and words
    behind it, where nothing is known to be a quote or a comment."""
    sure = list(takewhile(lambda piece: piece['unsure'] is None, _PIECES.finditer(sql)))
    read = next((piece.start() for piece in _PIECES.finditer(sql) if piece['unsure']), len(sql))
    return [piece[0].lower() for piece in sure], [piece[0].lower() for piece in _UNREAD.finditer(sql, read)]


def _step(said: str) -> int:
    return {'(': 1, '\uff08': 1, ')': -1, '\uff09': -1}.get(said, 0)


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
    return isinstance(element, _TEXTS) or is_simple_text(element)


def is_simple_text(element: object) -> bool:
    """Whether ``element`` is a ``text()`` or a ``literal_column()``, whose SQL is all the app's."""
    return isinstance(element, TextClause) or getattr(element, 'is_literal', False) is True


def text_of(element: object) -> str:
    """The SQL of a ``text()`` or a ``literal_column()`` as the app gave it. ``str()`` would write it for no database
    and ask the types of its values for that one, which the app may not know. Of a ``tstring()`` its own pieces."""
    if isinstance(element, _TEXTS):
        pieces = cast('Iterable[object]', getattr(element, 'parts', (element,)))
        return ''.join(cast('str', getattr(piece, 'text', ' ? ')) for piece in pieces)
    return cast('str', getattr(element, 'name', ''))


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
