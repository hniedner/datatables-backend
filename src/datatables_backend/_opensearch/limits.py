"""A limit of a search table, a query that every document shown must match (PRD-F31)."""

from __future__ import annotations

from collections.abc import Callable
from collections.abc import Iterator
from itertools import chain
from itertools import takewhile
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
_AROUND = re.compile(r'\s*<\s*')
_WHOLE = re.compile(r'[+-]?\d+')
_COUNT = re.compile(r'([+-]?\d+)(%?)')
_BOUNDS = frozenset(('gt', 'gte', 'lt', 'lte', 'from', 'to'))

_DECIDE = (
    'Decide what a user without this value may see. For no document write {"terms": {"tenant": []}}. For what the rest '
    'of the limit lets through, take only this bound or clause out, and the range too where no bound is left.'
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
_OPEN_PART = (
    'a {} query one part of whose {} asks for nothing. The engine takes such a part for every document, so the limit '
    'does not hold as it reads. Leave that part out, or write what it is to ask for: for a list that may be empty a '
    'terms query, which then matches no document.'
)
_OPEN_LOOKUP = (
    'a terms query that looks its values up by a query that asks for nothing, so it takes those of every document. '
    'Write what that query is to ask for.'
)
_NO_CLAUSE = 'a bool query with None in place of clauses, which the engine reads as none. ' + _DECIDE
_NO_BOUND = (
    'a range with None for a bound, or with no bound at all. The engine leaves such a bound out, so documents that it '
    'reads as leaving out are shown. ' + _DECIDE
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
    if _admits_all(query):
        raise _asks_for_a_relative(argument, query) or asks_for_nothing(argument)
    if (wrong := next(_open_parts(query), None)) is not None:
        raise SchemaError(f'{argument} holds {wrong}')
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


def _asks_for_a_relative(argument: str, query: object) -> SchemaError | None:
    if not any(name in {'has_child', 'has_parent'} for name, _ in _named(query)):
        return None
    return SchemaError(
        f'{argument} holds a has_child or has_parent query that asks nothing of the child or the parent, as one built '
        'from an empty list does. For a document that has any write {"match_all": {}} as its query.'
    )


def _named(part: object) -> Iterator[tuple[str, Query]]:
    """Every query in ``part`` of a query, at any depth, by its name, each before those it holds."""
    if isinstance(part, list):
        yield from chain.from_iterable(map(_named, cast('list[object]', part)))
    elif isinstance(part, dict):
        for name, asked in cast('dict[str, object]', part).items():
            yield from _of_name(name, asked)


def _of_name(name: str, asked: object) -> Iterator[tuple[str, Query]]:
    if isinstance(asked, dict):
        yield name, cast('Query', asked)
    if name not in _LEAVES:
        yield from _named(_beneath(name, cast('object', asked)))


#: The queries that name a field of the app's where others name a query, and hold their filter beneath it
_BY_FIELD = frozenset(('knn', 'neural'))


def _beneath(name: str, asked: object) -> object:
    """What the query ``name`` holds, where a field that is called as a query is, ``shape``, is taken for none."""
    if name not in _BY_FIELD:
        return asked
    return {f'field {each}': part for each, part in _keys_of(asked).items()}


def _wrong(query: object) -> Iterator[str]:
    """What is wrong with each query in ``query`` by itself."""
    for name, asked in _named(query):
        if (check := _CHECKS.get(name)) is not None:
            yield from check(asked)


#: The queries that show what any one of their parts does, and where they hold them
_ONE_OF = {'bool': ('should',), 'dis_max': ('queries',), 'hybrid': ('queries',), 'pinned': ('organic',)}
_NOT = ('must_not', 'mustNot')
#: What a query holds for the score alone, unless that decides what is found (``min_score``)
_SCORING = {'function_score': 'functions', 'boosting': 'negative'}


def _open_parts(query: object, *, left_out: bool = False) -> Iterator[str]:
    """What is wrong with each query in ``query`` of which one part is met by every document, where that one opens it:
    a part of a "one of", wherever it stands, and a ``must_not`` in what another one leaves out, as "not private, but
    for mine" is."""
    for name, asked, is_left_out in _sided(query, left_out=left_out):
        for parts in _opening(name, left_out=is_left_out):
            if _is_open(_keys_of(asked), parts):
                yield _OPEN_PART.format(name, parts)


def _sided(part: object, *, left_out: bool = False) -> Iterator[tuple[str, object, bool]]:
    """Every query in ``part`` of a query by its name, and whether what it finds is left out (``left_out``)."""
    for each in (
        cast('list[object]', part) if isinstance(part, list) else [part]
    ):  # a value may have no truth of its own
        for name, asked in _keys_of(each).items():
            yield name, asked, left_out
            if name not in _LEAVES:
                yield from _sided(_beneath(name, _finding(name, asked)), left_out=left_out != (name in _NOT))


def _finding(name: str, asked: object) -> object:
    """What the query ``name`` holds but for what only scores."""
    held = _keys_of(asked)
    if name not in _SCORING or held.get('min_score') is not None:
        return asked
    return {each: part for each, part in held.items() if each != _SCORING[name]}


def _opening(name: str, *, left_out: bool) -> tuple[str, ...]:
    """Where the query ``name`` holds what one open part opens."""
    one_of = _ONE_OF.get(name, ())
    return (*one_of, *_NOT) if left_out and name == 'bool' else one_of


def _is_open(asked: Query, parts: str) -> bool:
    """Whether one of the ``parts`` of ``asked`` that every document meets lets the others limit less: each does, but
    where a ``minimum_should_match`` asks for all of them."""
    met = list(map(_admits_all, _listed(asked.get(parts))))
    wanted = _needed(str(_at_least(asked) or 1), len(met)) if parts == 'should' else 1
    return any(met) and (all(met) or wanted < len(met))


def _keys_of(part: object) -> Query:
    """``part`` of a query where it is a mapping, else an empty one."""
    return cast('Query', part) if isinstance(part, dict) else {}


def _admits_all(query: object) -> bool:
    """Whether ``query`` is made of ``bool`` queries that ask for nothing: ``{'bool': {}}``, one of empty lists, or one
    that has such a query for its only clause or in its ``should``, or a query that shows what such a
    one does. A ``match_all`` is somebody's word, and passes."""
    named = cast('Query', query) if isinstance(query, dict) else {}
    clauses = named.get('bool')
    if named.keys() & _HOLDING.keys():
        return any(map(_admits_all, _held_in(named)))
    return len(named) == 1 and isinstance(clauses, dict) and _asks_nothing(cast('Query', clauses))


#: The queries that show what a query they hold does, and where they hold it
_HOLDING = {
    'constant_score': 'filter',
    'dis_max': 'queries',
    'boosting': 'positive',
    'function_score': 'query',
    'script_score': 'query',
    'hybrid': 'queries',
    'nested': 'query',
    'has_child': 'query',
    'has_parent': 'query',
    'pinned': 'organic',
    'rule': 'organic',
}


#: A query that asks for nothing
_EVERY: Query = {'bool': {}}


def _held_in(named: Query) -> Iterator[object]:
    for name in _HOLDING.keys() & named.keys():
        asked = cast('Query', named[name]) if isinstance(named[name], dict) else {}
        held = asked.get(_HOLDING[name])
        yield from _listed(_EVERY if held is None and _scores_all(name, asked) else held)


def _scores_all(name: str, asked: Query) -> bool:
    """Whether ``asked``, the query ``name`` without one of its own, shows every document: a ``function_score`` leaves
    out those under a ``min_score`` alone."""
    return name == 'function_score' and asked.get('min_score') is None


def _asks_nothing(clauses: Query) -> bool:
    if not _KEYS.issuperset(clauses) or any(map(clauses.get, _NOT)):
        return False
    all_of = chain.from_iterable(map(_listed, map(clauses.get, _MUST)))
    one_of = _listed(clauses.get('should'))
    return all(map(_admits_all, all_of)) and (not one_of or any(map(_admits_all, one_of)))


def _listed(clauses: object) -> list[object]:
    """The queries of a clause: a list, one query, or none."""
    return cast('list[object]', clauses) if isinstance(clauses, list) else [clauses] if clauses else []


def _in_bool(clauses: Query) -> Iterator[str]:
    if _KEYS.issuperset(clauses):
        yield from _of_should(clauses, asked=_at_least(clauses))
        yield from _none_among(clauses, _CLAUSES, _NO_CLAUSE)
        if _is_open_beside_others(clauses):
            yield _OPEN_PART.format('bool', 'should')


def _is_open_beside_others(clauses: Query) -> bool:
    """Whether a part of the ``should`` holds for every document, in what only scores and where all parts are asked for
    too: refused since 2.8.2, so a part that hides another one this check cannot read stays refused."""
    others = any(map(clauses.get, _CLAUSES - {'should'}))
    return others and any(map(_admits_all, _listed(clauses.get('should'))))


def _at_least(clauses: Query) -> object:
    """The ``minimum_should_match`` that is not 0."""
    return next(filter(None, map(clauses.get, _AT_LEAST)), None)


def _of_should(clauses: Query, *, asked: object) -> Iterator[str]:
    """What is wrong with the ``should``, of which ``asked`` is the ``minimum_should_match`` that is not 0. Without a
    ``must`` or a ``filter`` the engines ask for one of its clauses, whatever it says (MEASURED on both)."""
    among = len(_listed(clauses.get('should')))
    if not among:
        yield from _of_none(empty='should' in clauses, asks=asked is not None)
    elif any(map(clauses.get, _MUST)) and _needed(str(asked or 0), among) <= 0:
        yield _SCORES_ONLY


def _of_none(*, empty: bool, asks: bool) -> Iterator[str]:
    if empty or asks:
        yield _NONE_OF


def _needed(asked: str, among: int) -> int:
    """How many of ``among`` clauses ``asked`` wants, as the engines read it; 1 for what they refuse."""
    asked = _AROUND.sub('<', asked.strip())
    found = _COUNT.fullmatch(_rule_for(among, asked) if '<' in asked else asked)
    return 1 if found is None else _counted(int(found[1]), among, share=bool(found[2]))


def _rule_for(among: int, asked: str) -> str:
    """What ``asked``, rules by the number of clauses (``2<75% 9<-3``), wants of ``among``: the rule before the first
    whose number they are not over, whatever comes after it, and all of them where that is the first."""
    rules = (each.partition('<') for each in asked.split())
    passed = takewhile(lambda rule: _is_over(among, rule[0]), rules)
    return [str(among), *(rule for _, _, rule in passed)][-1]


def _is_over(among: int, number: str) -> bool:
    return _WHOLE.fullmatch(number) is not None and among > int(number)


def _counted(number: int, among: int, *, share: bool) -> int:
    count = int(among * number / 100) if share else number  # both ways toward 0, as the engines round
    return count if number >= 0 else among + count


def _in_range(fields: Query) -> Iterator[str]:
    for bounds in fields.values():
        if isinstance(bounds, dict):
            given = cast('Query', bounds)
            yield from _none_among(given, _BOUNDS, _NO_BOUND) if _BOUNDS.intersection(given) else (_NO_BOUND,)


def _in_terms(fields: Query) -> Iterator[str]:
    """What is wrong with the query by which OpenSearch looks up the values of a field (from 3.10)."""
    for query in filter(None, (_keys_of(each).get('query') for each in fields.values())):
        yield from _wrong(query)
        # A lookup that finds too little opens a limit that leaves its values out, so either side counts
        yield from (_OPEN_LOOKUP,) if _admits_all(query) else _open_parts(query)
        yield from _open_parts(query, left_out=True)


def _in_wrapper(query: Query) -> Iterator[str]:
    if 'query' in query:
        yield _UNREADABLE


def _none_among(part: Query, keys: frozenset[str], told: str) -> Iterator[str]:
    if None in map(part.get, keys.intersection(part)):
        yield told


_CHECKS: dict[str, Callable[[Query], Iterator[str]]] = {
    'bool': _in_bool,
    'range': _in_range,
    'terms': _in_terms,
    'wrapper': _in_wrapper,
}
