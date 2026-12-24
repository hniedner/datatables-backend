"""Whether a SQL expression of the app's limits the table's own rows (PRD-F31): one that reads another table, which no
condition joins to the source, pairs every row with every row of that table and limits nothing."""

from __future__ import annotations

from collections.abc import Iterable
from collections.abc import Iterator
from typing import cast

from sqlalchemy import FromClause
from sqlalchemy import SQLColumnExpression
from sqlalchemy import TextClause
from sqlalchemy import literal
from sqlalchemy import select
from sqlalchemy.sql import operators
from sqlalchemy.sql.elements import BooleanClauseList
from sqlalchemy.sql.elements import Grouping
from sqlalchemy.sql.elements import UnaryExpression

from ..protocol import SchemaError

type _Condition = SQLColumnExpression[bool] | SQLColumnExpression[object] | TextClause

#: The comparisons that hold for all rows but a few, so they pair rows and join none
_UNEQUAL = (operators.ne, operators.is_not, operators.is_distinct_from)


def check_limits(sources: tuple[FromClause, ...], limits: Iterable[_Condition | None], argument: str) -> None:
    """Raise ``SchemaError`` where one of ``limits``, the app's ``argument``, reads a table that is none of ``sources``
    and is not joined to them (``_unjoined``). What a subquery reads is its own, and ``text()`` cannot be read."""
    for limit in limits:
        if limit is not None and (table := _unjoined(sources, limit)) is not None:
            raise SchemaError(
                f'{argument} reads {_name(table)}, which is not the source of this table, and no condition joins the '
                f'two, so the table would show every row, once for each row of {_name(table)}. Use the columns of the '
                "source itself (of a subquery, the subquery's: rows.c.tenant), or read the other table in a subquery, "
                'such as exists() or in_(select(...)).'
            )


def _unjoined(sources: tuple[FromClause, ...], limit: _Condition) -> FromClause | None:
    """The first table ``limit`` reads beside ``sources`` that no condition joins to them, None for none."""
    others = [table for table in _read(limit, *sources) if table not in sources]
    return next(iter(_left_over(others, [_read(condition) for condition in _must_hold(limit)])), None)


def _left_over(others: list[FromClause], links: list[list[FromClause]]) -> list[FromClause]:
    """Those of ``others`` that no link joins to a source, directly or through another joined one."""
    apart = [table for table in others if not _joins(table, others, links)]
    return apart if len(apart) == len(others) else _left_over(apart, links)


def _joins(table: FromClause, others: list[FromClause], links: list[list[FromClause]]) -> bool:
    """Whether one of ``links``, the tables each condition reads, holds ``table`` and one that is not among ``others``,
    the tables not joined yet: a source's (a side of a source that is a join, too) or a joined one."""
    return any(table in link and any(each not in others for each in link) for link in links)


def _read(condition: _Condition, *sources: FromClause) -> list[FromClause]:
    """The tables a statement over ``sources`` with ``condition`` selects from."""
    statement = select(literal(1)).select_from(*sources)
    return list(statement.where(cast('SQLColumnExpression[bool]', condition)).get_final_froms())


def _must_hold(condition: _Condition) -> list[_Condition]:
    """The conditions that each must hold for ``condition`` to and that may join two tables. An ``or_()``, a ``not_()``
    and an inequality join nothing: rows pass that match in no way."""
    return [
        part
        for part in _parts(condition)
        if not isinstance(part, BooleanClauseList | UnaryExpression) and _operator(part) not in _UNEQUAL
    ]


def _parts(condition: _Condition) -> Iterator[_Condition]:
    """The parts of an ``and_()``, else ``condition`` itself."""
    if isinstance(condition, Grouping):
        yield from _parts(cast('_Condition', condition.element))
    elif isinstance(condition, BooleanClauseList) and condition.operator is operators.and_:
        for part in condition.clauses:
            yield from _parts(cast('_Condition', part))
    else:
        yield condition


def _operator(condition: _Condition) -> object:
    return cast('object', getattr(condition, 'operator', None))


def _name(table: FromClause) -> str:
    return str(getattr(table, 'name', None) or type(table).__name__)
