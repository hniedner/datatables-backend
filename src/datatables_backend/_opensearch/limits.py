"""A limit of a search table, a query that every document shown must match (PRD-F31)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import cast

from .._limits import document_limit
from ..protocol import SchemaError

#: The clause lists of a ``bool`` query, and the keys that ask for one of its ``should``
_CLAUSES = ('must', 'filter', 'should', 'must_not')
_ONE_OF = ('should', 'minimum_should_match')


def query_limit(limit: object, argument: str) -> dict[str, object] | None:
    """``limit`` as ``document_limit`` gives it.

    Raises:
        TypeError: as ``document_limit``.
        SchemaError: a ``bool`` anywhere in the query asks for one of no clauses.
    """
    query = document_limit(limit, argument)
    if _one_of_none(query):
        raise SchemaError(
            f'{argument} holds a bool query that asks for one of an empty should and has no other clause, which '
            'matches every document. For a list that may be empty use a terms query, {"terms": {"tenant": [...]}}: an '
            'empty list then matches no document. None is the way to pass no limit.'
        )
    return query


def _one_of_none(part: object) -> bool:
    """Whether ``part`` of a query is or holds a ``bool`` that asks for one of no clauses and has no other."""
    if isinstance(part, list | tuple):
        return any(map(_one_of_none, cast('list[object]', part)))
    if not isinstance(part, Mapping):
        return False
    query = cast('Mapping[str, object]', part)
    return _asks_for_none(query.get('bool')) or any(map(_one_of_none, query.values()))


def _asks_for_none(asked: object) -> bool:
    if not isinstance(asked, Mapping):
        return False
    clauses = cast('Mapping[str, object]', asked)
    return any(name in clauses for name in _ONE_OF) and not any(clauses.get(name) for name in _CLAUSES)
