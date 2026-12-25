"""A limit of a MongoDB table, a filter that every document shown must match (PRD-F31)."""

from __future__ import annotations

from collections.abc import Callable
from collections.abc import Iterable
from collections.abc import Mapping
from typing import TYPE_CHECKING
from typing import cast

from .._limits import asks_for_nothing
from .._limits import document_limit

if TYPE_CHECKING:
    from .query import Query

#: The operators that join filters, and how many of them must hold for every document for the whole to
_JOINING: dict[str, Callable[[Iterable[bool]], bool]] = {'$and': all, '$or': any}


def filter_limit(limit: object, argument: str) -> Query | None:
    """``limit`` as ``document_limit`` gives it.

    Raises:
        TypeError: as ``document_limit``.
        SchemaError: ``limit`` is empty, or holds nothing but a ``$comment``, an ``$expr`` that asks for nothing, or an
            ``$or`` one part of which does.
    """
    query = document_limit(limit, argument)
    if query is not None and _admits_all(query):
        raise asks_for_nothing(argument)
    return query


def _admits_all(query: object) -> bool:
    """Whether every condition of ``query`` holds for every document. What is no filter is left to MongoDB to refuse."""
    return isinstance(query, dict) and all(_holds_for_all(name, asked) for name, asked in cast('Query', query).items())


def _holds_for_all(name: str, asked: object) -> bool:
    if name in _JOINING:
        return _JOINING[name](map(_admits_all, cast('list[object]', asked)))
    return name == '$comment' or (name == '$expr' and _is_true(asked))


def _is_true(expression: object) -> bool:
    """Whether ``expression`` is true for every document: one of nothing (``{}``, an ``$and`` of no conditions, as an
    empty list gives), a value that is no field and not false, and what these make of others."""
    if not isinstance(expression, dict):
        return bool(expression) and not _reads(expression)
    return all(_is_true_by(name, asked) for name, asked in cast('Query', expression).items())


def _is_true_by(operator: str, asked: object) -> bool:
    parts = cast('list[object]', asked) if isinstance(asked, list) else [asked]
    return operator in _JOINING and _JOINING[operator](map(_is_true, parts))


def _reads(expression: object) -> bool:
    """Whether ``expression`` reads a field or a variable, which is a text that begins with ``$``, or is a condition of
    its own."""
    if isinstance(expression, Mapping):
        return True
    if isinstance(expression, list):
        return any(map(_reads, cast('list[object]', expression)))
    return isinstance(expression, str) and expression.startswith('$')
