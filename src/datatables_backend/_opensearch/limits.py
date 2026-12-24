"""A limit of a search table, a query that every document shown must match (PRD-F31)."""

from __future__ import annotations

from collections.abc import Callable
from collections.abc import Iterable
from collections.abc import Iterator
from itertools import chain
import re
from typing import cast

from .._limits import asks_for_nothing
from .._limits import document_limit
from ..protocol import SchemaError

type Query = dict[str, object]

#: The clause lists of a ``bool`` query, the older spellings the engines still take among them
_MUST = ('must', 'filter')
_CLAUSES = frozenset((*_MUST, 'should', 'must_not', 'mustNot'))
_AT_LEAST = frozenset(('minimum_should_match', 'minimumShouldMatch'))
#: Every key of one, which tells it from a field named ``bool``
_KEYS = _CLAUSES | _AT_LEAST | {'boost', '_name', 'adjust_pure_negative'}
#: A ``minimum_should_match`` that is a number or a share of the clauses, ``0`` as text among them
_COUNT = re.compile(r'([+-]?\d+)(%?)')
_BOUNDS = frozenset(('gt', 'gte', 'lt', 'lte', 'from', 'to'))

_DECIDE = (
    'Decide what a user without this value may see: for no document write {"terms": {"tenant": []}}, and for all of '
    'them pass None as the limit.'
)
_TERMS = (
    'For a list that may be empty use a terms query, {"terms": {"tenant": [...]}}: an empty list then matches no '
    'document. A should that is always empty can go.'
)
#: What is wrong with a limit that would let more documents through than it reads
_NONE_OF = f'a bool query that asks for one of an empty should, which the engine leaves out. {_TERMS}'
_SCORES_ONLY = (
    'a bool query whose should limits nothing: it stands beside a must or a filter without minimum_should_match, or '
    'its minimum_should_match asks for none. Write "minimum_should_match": 1, or take the should out.'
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
        SchemaError: the query, or a part of it, limits nothing though it reads as a limit.
    """
    query = document_limit(limit, argument)
    if (wrong := next(_wrong(query), None)) is not None:
        raise SchemaError(f'{argument} holds {wrong}')
    if query is not None and _is_empty_bool(query):
        raise asks_for_nothing(argument)
    return query


#: The queries that hold no other, whose keys are the app's own fields and words: a field may be named ``range``
_LEAVES = frozenset(
    ' '.join(
        (
            'script match match_phrase match_phrase_prefix match_bool_prefix multi_match combined_fields term terms',
            'terms_set prefix wildcard regexp fuzzy exists ids range query_string simple_query_string intervals',
            'geo_shape geo_distance geo_bounding_box geo_polygon geo_grid shape xy_shape percolate more_like_this',
            'distance_feature rank_feature',
        )
    ).split()
)


def _wrong(part: object) -> Iterator[str]:
    """What is wrong with ``part`` of a query and with every part of it."""
    if isinstance(part, dict):
        for name, each in cast('dict[str, object]', part).items():
            yield from _wrong_as(name, each)
            if name not in _LEAVES:
                yield from _wrong(each)
    elif isinstance(part, list):
        yield from chain.from_iterable(map(_wrong, cast('list[object]', part)))


def _wrong_as(name: str, asked: object) -> Iterable[str]:
    """What is wrong with ``asked`` as the query ``name``."""
    check = _CHECKS.get(name)
    return check(cast('Query', asked)) if check is not None and isinstance(asked, dict) else ()


def _is_empty_bool(query: Query) -> bool:
    """Whether ``query`` is a ``bool`` query without a clause: ``{'bool': {}}``, or one of empty lists."""
    clauses = query.get('bool')
    if set(query) != {'bool'} or not isinstance(clauses, dict):
        return False
    return _KEYS.issuperset(cast('Query', clauses)) and not any(map(cast('Query', clauses).get, _CLAUSES))


def _in_bool(clauses: Query) -> Iterator[str]:
    if _KEYS.issuperset(clauses):
        yield from _of_should(clauses, asked=next(filter(None, map(clauses.get, _AT_LEAST)), None))
        yield from _none_among(clauses, _CLAUSES, _NO_CLAUSE)


def _of_should(clauses: Query, *, asked: object) -> Iterator[str]:
    """What is wrong with the ``should``, of which ``asked`` is the ``minimum_should_match`` that is not 0."""
    must = any(map(clauses.get, _MUST))
    if not clauses.get('should'):
        yield from _of_none(empty='should' in clauses, asks=asked is not None)
    elif _needed(asked, _among(clauses['should']), default=int(not must and _AT_LEAST.isdisjoint(clauses))) <= 0:
        yield _SCORES_ONLY


def _of_none(*, empty: bool, asks: bool) -> Iterator[str]:
    if empty or asks:
        yield _NONE_OF


def _among(should: object) -> int:
    return len(cast('list[object]', should)) if isinstance(should, list) else 1


def _needed(asked: object, among: int, *, default: int) -> int:
    """How many of ``among`` clauses a document must match, as the engines read it; ``default`` where none is
    ``asked``, and 1 for a rule by the number of clauses (``2<75%``)."""
    if asked is None:
        return default
    found = _COUNT.fullmatch(str(asked))
    return 1 if found is None else _counted(int(found[1]), among, share=bool(found[2]))


def _counted(number: int, among: int, *, share: bool) -> int:
    count = int(among * number / 100) if share else number  # both ways toward 0, as the engines round
    return count if number >= 0 else among + count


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
