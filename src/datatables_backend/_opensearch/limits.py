"""A limit of a search table, a query that every document shown must match (PRD-F31)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import cast

from .._limits import document_limit
from ..protocol import SchemaError

#: The clause lists of a ``bool`` query, and the keys that ask for one of its ``should``
_CLAUSES = ('must', 'filter', 'should', 'must_not')
_ONE_OF = frozenset(('should', 'minimum_should_match'))
#: Every key of one, which tells it from a field named ``bool``
_KEYS = frozenset((*_CLAUSES, *_ONE_OF, 'boost', '_name', 'adjust_pure_negative'))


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
    if isinstance(part, Mapping):
        return _in_query(cast('Mapping[str, object]', part))
    return isinstance(part, list | tuple) and any(map(_one_of_none, cast('list[object]', part)))


def _in_query(query: Mapping[str, object]) -> bool:
    asked = query.get('bool')
    if isinstance(asked, Mapping) and _asks_for_none(cast('Mapping[str, object]', asked)):
        return True
    return any(_one_of_none(each) for name, each in query.items() if name != 'script')  # whose words are the app's own


def _asks_for_none(clauses: Mapping[str, object]) -> bool:
    asks = _KEYS.issuperset(clauses) and not _ONE_OF.isdisjoint(clauses)
    return asks and not any(map(clauses.get, _CLAUSES))
