"""A limit of a MongoDB table, a filter that every document shown must match (PRD-F31)."""

from __future__ import annotations

from collections.abc import Callable
from collections.abc import Iterable
from itertools import chain
from typing import TYPE_CHECKING
from typing import cast

from bson import Decimal128

from .._limits import asks_for_nothing
from .._limits import document_limit
from ..protocol import SchemaError

if TYPE_CHECKING:
    from .query import Query

#: The operators that join filters, and how many of them must hold for every document for the whole to
_JOINING: dict[str, Callable[[Iterable[bool]], bool]] = {'$and': all, '$or': any}


#: The operators of an expression that give a list or an object, which is true whatever is in it
_GIVING_LISTS = frozenset({
    '$arrayToObject', '$concatArrays', '$filter', '$firstN', '$lastN', '$map', '$maxN', '$mergeObjects', '$minN',
    '$objectToArray', '$range', '$regexFindAll', '$reverseArray', '$setDifference', '$setIntersection', '$setUnion',
    '$slice', '$sortArray', '$split', '$zip',
})  # fmt: skip


#: The operators that ask whether the values of one list are true, and how many of them must be
_OF_A_LIST: dict[str, Callable[[Iterable[bool]], bool]] = {'$allElementsTrue': all, '$anyElementTrue': any}
#: What a ``$jsonSchema`` says that limits no document: a note, and that a document is an object
_NOTES = frozenset({'title', 'description'})
_OF_EVERY_DOCUMENT: tuple[tuple[str, object], ...] = (
    ('bsonType', 'object'),
    ('type', 'object'),
    ('properties', {}),
    ('patternProperties', {}),
    ('dependencies', {}),
)


def filter_limit(limit: object, argument: str) -> Query | None:
    """``limit`` as ``document_limit`` gives it.

    Raises:
        TypeError: as ``document_limit``.
        SchemaError: ``limit`` is empty, or holds nothing but a ``$comment``, an ``$expr`` or a ``$jsonSchema`` that
            asks for nothing, or an ``$or`` one part of which does, itself or beside other conditions, or such a
            ``$nor`` in what another one leaves out.
    """
    query = document_limit(limit, argument)
    if _joins_no_list(query):
        raise SchemaError(
            f'{argument} holds an $and or an $or of something else than a list of filters, or an $or of an empty one, '
            'as for a user of no team. MongoDB takes neither. For "one of" a list that may be empty write '
            "{'team': {'$in': teams}}."
        )
    if _admits_all(query):
        raise asks_for_nothing(argument)
    if _holds_an_open_or(query):
        raise SchemaError(
            f'{argument} holds an $or one part of which asks for nothing, or such a $nor inside another $nor, so that '
            'it limits nothing. Leave that part out, or write what it is to ask for.'
        )
    return query


def _joins_no_list(query: object) -> bool:
    joined = cast('Query', query).items() if isinstance(query, dict) else ()
    return any(
        _is_no_list(name, asked) if name in _JOINING else any(map(_joins_no_list, _parts_of(asked)))
        for name, asked in joined
    )


def _is_no_list(operator: str, asked: object) -> bool:
    if not isinstance(asked, list) or (operator == '$or' and not asked):
        return True
    return any(map(_joins_no_list, cast('list[object]', asked)))


def _holds_an_open_or(query: object, *, left_out: bool = False) -> bool:
    """Whether an ``$or`` in ``query``, beside other conditions too, has a part that every document meets, or a ``$nor``
    in what another one leaves out (``left_out``), as "not private, but for mine" is."""
    joined = cast('Query', query).items() if isinstance(query, dict) else ()
    return any(_is_an_open_or(name, asked, left_out=left_out) for name, asked in joined)


def _is_an_open_or(name: str, asked: object, *, left_out: bool) -> bool:
    if name in _INSIDE:
        return _INSIDE[name](asked, left_out=left_out)
    denied = _fields_of(asked).get('$not')
    return _has_open_parts(name, asked, left_out=left_out) or _denies_an_open_or(name, denied, left_out=left_out)


def _denies_an_open_or(name: str, denied: object, *, left_out: bool) -> bool:
    """The same of what a field's ``$not`` denies."""
    if left_out and _is_of_any_part(denied):
        return True
    return denied is not None and _is_an_open_or(name, denied, left_out=not left_out)


def _has_open_parts(name: str, asked: object, *, left_out: bool) -> bool:
    return _is_opened(name, asked, left_out=left_out) or any(
        _holds_an_open_or(each, left_out=left_out != (name == '$nor')) for each in _filters_in(name, asked)
    )


def _is_opened(name: str, asked: object, *, left_out: bool) -> bool:
    return _OPENED_IN.get(name) is left_out and any(map(_admits_all, _each(asked)))


def _filters_in(name: str, asked: object) -> list[object]:
    return _each(asked) if name in _JOINING or name == '$nor' else _parts_of(asked)


#: The operators that one open part opens, and whether only in what a ``$nor`` or a ``$not`` leaves out
_OPENED_IN = {'$or': False, '$nor': True}


def _computes_an_open_or(expression: object, *, left_out: bool) -> bool:
    """The same in the expression of an ``$expr``, where ``$not`` denies."""
    joined = _fields_of(expression).items()
    return any(
        _is_an_open_or_of(name, asked, left_out=left_out)
        for name, asked in joined
        if name in _JOINING or name == '$not'
    )


def _is_an_open_or_of(operator: str, asked: object, *, left_out: bool) -> bool:
    inside = left_out != (operator == '$not')
    opened = _COMPUTED_IN.get(operator) is left_out and any(map(_is_true, _each(asked)))
    return opened or any(_computes_an_open_or(each, left_out=inside) for each in _each(asked))


#: As ``_OPENED_IN``, in an expression
_COMPUTED_IN = {'$or': False, '$not': True}


def _holds_an_open_any_of(schema: object, *, left_out: bool) -> bool:
    """The same of a ``$jsonSchema`` that is to be met: one of its ``anyOf`` is met by every document."""
    rules = _fields_of(schema)
    any_of, all_of = (_each(rules.get(name, [])) for name in ('anyOf', 'allOf'))
    return not left_out and (
        any(map(_is_any_schema, any_of)) or any(_holds_an_open_any_of(each, left_out=False) for each in any_of + all_of)
    )


#: What a condition that holds no filters holds
_INSIDE: dict[str, Callable[..., bool]] = {'$expr': _computes_an_open_or, '$jsonSchema': _holds_an_open_any_of}


def _fields_of(asked: object) -> Query:
    return cast('Query', asked) if isinstance(asked, dict) else {}


def _parts_of(asked: object) -> list[object]:
    """The filters that a field's ``$elemMatch`` has for a part of it, those in an ``$all`` too."""
    held = _fields_of(asked)
    return [held.get('$elemMatch'), *chain.from_iterable(map(_parts_of, _each(held.get('$all', []))))]


def _admits_all(query: object) -> bool:
    """Whether every condition of ``query`` holds for every document. What is no filter is left to MongoDB to refuse."""
    return isinstance(query, dict) and all(_holds_for_all(name, asked) for name, asked in cast('Query', query).items())


def _holds_for_all(name: str, asked: object) -> bool:
    if name in _JOINING:
        return _JOINING[name](map(_admits_all, cast('list[object]', asked)))
    return name == '$comment' or _ASKED.get(name, _is_of_any_part)(asked)


def _is_of_any_part(asked: object) -> bool:
    """Whether ``asked`` of a field is an ``$elemMatch`` that asks nothing of the part it is to find."""
    held = cast('Query', asked) if isinstance(asked, dict) else {}
    return held.keys() == {'$elemMatch'} and _admits_all(held['$elemMatch'])


def _is_any_schema(schema: object) -> bool:
    """Whether ``schema`` of a ``$jsonSchema`` is met by every document: empty, or of nothing but notes, empty rules (as
    ``properties`` of none) and the type of an object, which each document has."""
    rules = cast('Query', schema).items() if isinstance(schema, dict) else ((None, None),)
    return all(name in _NOTES or (name, rule) in _OF_EVERY_DOCUMENT for name, rule in rules)


def _is_true(expression: object) -> bool:
    """Whether ``expression`` is true for every document: one of nothing (``{}``, an ``$and`` of no conditions, as an
    empty list gives), a value that is not false and no field (``$tenant``), what these make of others, and a list,
    also an empty one, as ``$setIntersection`` gives. What else an operator makes is not worked out here."""
    if isinstance(expression, dict):
        return _is_object(cast('Query', expression)) or _is_true_by(*next(iter(cast('Query', expression).items())))
    return _is_a_true_value(expression)  # a list too, whatever is in it


def _is_a_true_value(value: object) -> bool:
    return value in ('$$ROOT', '$$CURRENT') or not (_is_false(value) or str(value).startswith('$'))


def _is_object(expression: Query) -> bool:
    """Whether MongoDB reads ``expression`` as an object and not as an operator: ``{'owner': 7}``, a filter in the place
    of an expression, is true."""
    return len(expression) != 1 or not str(next(iter(expression))).startswith('$')


def _is_false(value: object) -> bool:
    return value is None or (value.to_decimal().is_zero() if isinstance(value, Decimal128) else value == 0)


def _is_true_by(operator: str, asked: object) -> bool:
    if operator in _JOINING:
        return _JOINING[operator](map(_is_true, _each(asked)))
    if operator in _OF_A_LIST:
        return _is_true_of_a_list(operator, asked)
    return operator in _GIVING_LISTS or _is_a_value(operator, asked)


def _is_true_of_a_list(operator: str, asked: object) -> bool:
    """The same of a list that is written out: that of a field is not known here."""
    given = next(iter(_each(asked)), None)
    return isinstance(given, list) and _OF_A_LIST[operator](map(_is_true, cast('list[object]', given)))


def _is_a_value(operator: str, asked: object) -> bool:
    """Whether it is true of a value written as it is, or not of one that is false."""
    if operator == '$not':
        return any(map(_is_false, _each(asked)))
    return operator == '$literal' and not _is_false(asked)


#: What a condition by its name asks for nothing by; any other is of a field
_ASKED: dict[str, Callable[[object], bool]] = {'$expr': _is_true, '$jsonSchema': _is_any_schema}


def _each(asked: object) -> list[object]:
    """What an operator of an expression takes: MongoDB reads one thing as a list of one."""
    return cast('list[object]', asked) if isinstance(asked, list) else [asked]
