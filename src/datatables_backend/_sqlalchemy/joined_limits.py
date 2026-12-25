"""The app's limits as the library's statements hold them, so that each means beside the others what it means alone
(PRD-F31): each in parentheses, as the app wrote it. Nothing inside one is rewritten or copied: SQLAlchemy keeps parts
of a limit where a copy does not reach them (an ``aliased()`` class's subquery, a relationship's join), and a copy then
means something else than what the app wrote. What would mean something else beside another limit is refused."""

from __future__ import annotations

from collections.abc import Iterable
from typing import cast

from sqlalchemy import ColumnElement
from sqlalchemy import FromClause
from sqlalchemy import Lateral
from sqlalchemy import SelectBase
from sqlalchemy import TextClause
from sqlalchemy import false
from sqlalchemy import select
from sqlalchemy.sql import operators
from sqlalchemy.sql.elements import BooleanClauseList
from sqlalchemy.sql.elements import ClauseElement
from sqlalchemy.sql.elements import False_
from sqlalchemy.sql.elements import Grouping
from sqlalchemy.sql.elements import True_
from sqlalchemy.sql.functions import FunctionElement
from sqlalchemy.sql.visitors import iterate

from ..protocol import SchemaError
from .limits import joined_by
from .limits import name_of
from .limits import plain_element
from .open_text import is_of_the_app
from .open_text import is_text

type _Condition = ColumnElement[bool]


def grouped[Limit](limit: Limit) -> Limit:
    """``limit`` in parentheses. SQLAlchemy writes what it cannot read (SQL text, an operator or a construct of the
    app's) as it is, so an OR in it would let rows past every other limit. All limits get them, since a list of the
    kinds that need none was wrong before."""
    element = plain_element(limit)
    if element is False:
        return cast('Limit', false())
    if not isinstance(element, ColumnElement | TextClause) or isinstance(element, True_ | False_):
        return limit  # which SQLAlchemy writes for each database
    whole = cast('ClauseElement', element).self_group(against=operators.and_)
    return cast('Limit', whole if _stands_alone(whole) else Grouping(cast('_Condition', whole)))


def _stands_alone(element: object) -> bool:
    """Whether ``element`` has its parentheses, or is an ``and_()`` of nothing, which is not written at all."""
    return isinstance(element, Grouping) or (isinstance(element, BooleanClauseList) and not element.clauses)


# -- limits beside a table the library joins ---


def set_apart(conditions: Iterable[ClauseElement], key: ColumnElement[object], source: FromClause) -> list[_Condition]:
    """``conditions``, the app's limits and the request's on ``source``, as they stand where a child table is
    joined to it (``ChildVectors``, ``ChildText``), or a table of the app's by its full-text pair: beside the join if
    all of them only compare columns. Else all of them go together into a ``select()`` of its own that gives the ``key``
    of each row. SQLAlchemy ties a subquery to the
    ``select()`` around it alone, so that a ``not_in()`` over the chunks in a limit does not look at the one chunk of a
    joined row and hide nothing, and SQL text (``id > 1``) names no column of the child's.

    Raises:
        SchemaError: they would go into that ``select()``, and one of them joins a table to the source: outside, where a
            query text's match or score may read it, its rows would stand under no limit.
    """
    given = cast('list[_Condition]', list(conditions))
    joined = joined_by(given, source)
    # a lateral may read the child table's one joined row, as a subquery may
    if all(map(_is_plain, given)) and not any(isinstance(each, Lateral) for each in joined):
        return given
    if joined:
        raise SchemaError(_told_apart(joined))
    return [key.in_(select(key).select_from(source).where(*given).correlate(None))]


def _told_apart(joined: Iterable[FromClause]) -> str:
    names = ', '.join(sorted(map(name_of, joined)))
    return (
        f'A limit joins {names} to the source, and one of the limits holds a subquery, SQL text or a construct of your '
        'own. Beside child_vectors, child_text or a full_text_search that joins a table itself, the library cannot '
        'keep both together. Read that table in a subquery, '
        'key.in_(select(...)), make the join a part of the source, or write every limit as comparisons of columns.'
    )


def _is_plain(condition: ClauseElement) -> bool:
    """Whether ``condition`` only compares and computes with values and columns."""
    return all(map(_is_plain_part, cast('Iterable[ClauseElement]', iterate(condition))))


def _is_plain_part(element: ClauseElement) -> bool:
    if isinstance(element, FromClause | SelectBase) and not isinstance(element, FunctionElement):
        return False
    return not (is_text(cast('object', element)) or is_of_the_app(cast('object', element)))
