"""A limit of a search table, a query that every document shown must match (PRD-F31)."""

from __future__ import annotations

from collections.abc import Mapping
from collections.abc import Sequence
from typing import cast

from .._limits import document_limit
from ..protocol import SchemaError

#: The clause lists of a ``bool`` query
_CLAUSES = ('must', 'filter', 'should', 'must_not')


def query_limit(limit: object, argument: str) -> dict[str, object] | None:
    """``limit`` as ``document_limit`` gives it.

    Raises:
        TypeError: as ``document_limit``.
        SchemaError: the query, or a part of it that must hold, is a ``bool`` of an empty ``should`` alone.
    """
    query = document_limit(limit, argument)
    if query is not None and _one_of_none(query):
        raise SchemaError(
            f'{argument} holds a bool query whose only clause is an empty should, which matches every document. For a '
            'list that may be empty use a terms query, {"terms": {"tenant": [...]}}: an empty list then matches no '
            'document. None is the way to pass no limit.'
        )
    return query


def _one_of_none(query: object) -> bool:
    """Whether ``query``, or a part of a ``bool`` in it that must hold (``must``, ``filter``), asks for one of no
    clauses."""
    clauses = _clauses(query)
    return clauses == {'should': []} or any(map(_one_of_none, clauses.get('must', []) + clauses.get('filter', [])))


def _clauses(query: object) -> dict[str, list[object]]:
    """The clause lists of a ``bool`` query by their names; none for another query."""
    asked = cast('Mapping[str, object]', query).get('bool') if isinstance(query, Mapping) else None
    if not isinstance(asked, Mapping):
        return {}
    named = cast('Mapping[str, object]', asked)
    return {name: _listed(named[name]) for name in _CLAUSES if name in named}


def _listed(clauses: object) -> list[object]:
    """A clause list, which may be written as its one clause."""
    return list(cast('Sequence[object]', clauses)) if isinstance(clauses, list | tuple) else [clauses]
