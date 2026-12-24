"""A limit of a search table, a query that every document shown must match (PRD-F31)."""

from __future__ import annotations

from collections.abc import Callable
from collections.abc import Iterable
from collections.abc import Iterator
from itertools import chain
from typing import cast

from .._limits import document_limit
from ..protocol import SchemaError

type Query = dict[str, object]

#: The clause lists of a ``bool`` query, the older spellings the engines still take among them
_MUST = ('must', 'filter')
_CLAUSES = frozenset((*_MUST, 'should', 'must_not', 'mustNot'))
_AT_LEAST = frozenset(('minimum_should_match', 'minimumShouldMatch'))
#: Every key of one, which tells it from a field named ``bool``
_KEYS = _CLAUSES | _AT_LEAST | {'boost', '_name', 'adjust_pure_negative'}
_BOUNDS = frozenset(('gt', 'gte', 'lt', 'lte', 'from', 'to'))

_DECIDE = (
    'Decide what a user without this value may see: for no document write {"terms": {"tenant": []}}, and for all of '
    'them pass None as the limit.'
)
_TERMS = (
    'For a list that may be empty use a terms query, {"terms": {"tenant": [...]}}: an empty list then matches no '
    'document. None is the way to pass no limit.'
)
#: What is wrong with a limit that would let more documents through than it reads
_NONE_OF = f'a bool query that asks for one of an empty should, which the engine leaves out. {_TERMS}'
_SCORES_ONLY = (
    'a bool query whose should stands beside a must or a filter without minimum_should_match, so that it limits '
    'nothing. Add "minimum_should_match": 1, or take the should out.'
)
_NO_CLAUSE = 'a bool query with None in place of clauses, which the engine reads as none. ' + _DECIDE
_NO_BOUND = (
    'a range with None for a bound, or with no bound at all, which every document with the field passes. ' + _DECIDE
)
_UNREADABLE = 'a wrapper query, which this check cannot read. Pass the query it holds as a mapping.'


def query_limit(limit: object, argument: str) -> dict[str, object] | None:
    """``limit`` as ``document_limit`` gives it.

    Raises:
        TypeError: as ``document_limit``.
        SchemaError: a part of the query limits nothing though it reads as a limit.
    """
    query = document_limit(limit, argument)
    if (wrong := next(_wrong(query), None)) is not None:
        raise SchemaError(f'{argument} holds {wrong}')
    return query


def _wrong(part: object) -> Iterator[str]:
    """What is wrong with ``part`` of a query and with every part of it."""
    if isinstance(part, dict):
        for name, each in cast('dict[str, object]', part).items():
            yield from _wrong_as(name, each)
            if name != 'script':  # whose words are the app's own
                yield from _wrong(each)
    elif isinstance(part, list):
        yield from chain.from_iterable(map(_wrong, cast('list[object]', part)))


def _wrong_as(name: str, asked: object) -> Iterable[str]:
    """What is wrong with ``asked`` as the query ``name``."""
    check = _CHECKS.get(name)
    return check(cast('Query', asked)) if check is not None and isinstance(asked, dict) else ()


def _in_bool(clauses: Query) -> Iterator[str]:
    if _KEYS.issuperset(clauses):
        yield from _one_of(clauses, must=any(map(clauses.get, _MUST)), asks=not _AT_LEAST.isdisjoint(clauses))
        yield from _none_among(clauses, _CLAUSES, _NO_CLAUSE)


def _one_of(clauses: Query, *, must: bool, asks: bool) -> Iterator[str]:
    """What is wrong with the ``should``, which may ``asks`` for a number of its clauses, beside a ``must`` or not."""
    if not clauses.get('should'):
        yield from _one_of_none(asks=asks, alone='should' in clauses and not must)
    elif must and not asks:
        yield _SCORES_ONLY


def _one_of_none(*, asks: bool, alone: bool) -> Iterator[str]:
    if asks or alone:
        yield _NONE_OF


def _in_range(fields: Query) -> Iterator[str]:
    for bounds in fields.values():
        if isinstance(bounds, dict):
            given = cast('Query', bounds)
            yield from _none_among(given, _BOUNDS, _NO_BOUND) if _BOUNDS.intersection(given) else (_NO_BOUND,)


def _in_wrapper(query: Query) -> Iterator[str]:
    if set(query) == {'query'}:
        yield _UNREADABLE


def _none_among(part: Query, keys: frozenset[str], told: str) -> Iterator[str]:
    if None in map(part.get, keys.intersection(part)):
        yield told


_CHECKS: dict[str, Callable[[Query], Iterator[str]]] = {'bool': _in_bool, 'range': _in_range, 'wrapper': _in_wrapper}
