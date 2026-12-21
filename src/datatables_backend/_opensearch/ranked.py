"""A ranked list of keys as named ``term`` clauses, and a hit's place in it (PRD-F48, PRD-O9)."""

from __future__ import annotations

from collections.abc import Callable
from collections.abc import Sequence
from typing import TYPE_CHECKING

from .columns import IndexColumn
from .columns import type_of
from .query import INTEGER_BOUNDS
from .query import Query

if TYPE_CHECKING:
    from ..columns import Column
    from .clients import Hit

#: The prefix of the name of each key's clause of a ranked list (PRD-F48), followed by the key's place: a hit's
#: ``matched_queries`` names the keys the cluster matched it with, which rank it (PRD-O9)
_RANKED_NAME = 'datatables_backend.ranked.'
#: The whole-number kinds a key column of a ranked list may declare, each with its own range, outside which no key can
#: match (PRD-F48). Not ``_NUMBER_BOUNDS``, which gives ``byte`` and ``short`` the range a filter's number is refused
#: beyond
WHOLE_KINDS: dict[str, tuple[int, int]] = {
    'byte': (-(2**7), 2**7 - 1),
    'short': (-(2**15), 2**15 - 1),
    'integer': INTEGER_BOUNDS,
    'long': (-(2**63), 2**63 - 1),
    'unsigned_long': (0, 2**64 - 1),
}


def ranked_key(column: Column) -> Callable[[int, object], object]:
    """The word on one key of a ranked list and its place (``ranked_keys``) for the key ``column``: the key as it is
    sent, a plain ``str`` for a string column and a plain ``int`` within its kind's range for a number column of a
    whole-number kind (``WHOLE_KINDS``).

    Raises:
        TypeError: the column is of another type, whose values the cluster compares otherwise than a key is checked
            here (a float kind or ``scaled_float`` rounds, a number column that declares no kind may be any).
    """
    kind = type_of(column)
    number = column.number if isinstance(column, IndexColumn) else None
    if kind == 'string':
        return _text_key
    if kind == 'number' and number in WHOLE_KINDS:
        return _whole_key(number, WHOLE_KINDS[number])
    raise TypeError(
        f'ranked needs a key column of text or of whole numbers, and this table\'s, "{column.name}", declares '
        f'{_declared(kind, number)}: key the table by a string column, or by a number column declared '
        f'IndexColumn(..., type="number", number=...) with a whole-number kind, one of {", ".join(WHOLE_KINDS)}.'
    )


def _declared(kind: str, number: str | None) -> str:
    """What a key column that ``ranked`` refuses declares, as its message names it: its number kind, that it has none,
    or its type."""
    if number:
        return f'number="{number}"'
    return 'no number kind' if kind == 'number' else f'type="{kind}"'


def _text_key(place: int, key: object) -> str:
    """A key of a string key column: a ``str`` that encodes as UTF-8, as the request body is sent, sent as a plain
    ``str`` whatever a subclass adds."""
    if not isinstance(key, str):
        raise TypeError(
            f'ranked[{place}] is of type {type(key).__name__}, and a key of a string key column is a str: pass each '
            'key as the text its field holds (str(key) for a number or a UUID).'
        )
    key = str.__str__(key)  # a subclass's own methods do not decide what is sent
    try:
        _ = key.encode()
    except UnicodeEncodeError:
        raise ValueError(
            f'ranked[{place}] is text that does not encode as UTF-8 (it holds a lone surrogate), which no field '
            'holds: pass each key as the text its field holds.'
        ) from None
    return key


def _whole_key(kind: str, bounds: tuple[int, int]) -> Callable[[int, object], object]:
    """The word on a key of a number key column of the whole-number ``kind``, whose range is ``bounds``: a plain
    ``int`` (not a ``bool``) within it."""
    low, high = bounds

    def whole(place: int, key: object) -> int:
        if isinstance(key, bool) or not isinstance(key, int):
            raise TypeError(
                f'ranked[{place}] is of type {type(key).__name__}, and a key of a number key column of kind {kind} '
                'is an int: pass int(key) for a whole number held in another type.'
            )
        key = int.__int__(key)  # a subclass's own comparisons do not decide what is sent
        if not low <= key <= high:
            raise ValueError(
                f'ranked[{place}] is a whole number outside the range of {kind}, {low} to {high}, which no document '
                'of the key field holds: leave it out.'
            )
        return key

    return whole


def ranked_clause(field: str, keys: Sequence[object]) -> Query:
    """The clause of a ranked list on the key ``field``: a ``term`` for each key, named after its place, so that each
    hit's ``matched_queries`` says which keys the cluster matched it with (``first_place``); an empty list matches
    no document."""
    if not keys:
        return {'match_none': {}}
    should = [{'term': {field: {'value': key, '_name': f'{_RANKED_NAME}{place}'}}} for place, key in enumerate(keys)]
    return {'bool': {'should': should, 'minimum_should_match': 1}}


def first_place(hit: Hit) -> int | None:
    """The lowest place among the keys of a ranked list that ``hit`` matched, by the names of its ``matched_queries``
    (``ranked_clause``); a name of the app's own named queries is no place. None when it names none."""
    places = [place for name in hit.get('matched_queries') or () if (place := _place(name)) is not None]
    return min(places, default=None)


def _place(name: str) -> int | None:
    """The place a ``matched_queries`` name gives (``ranked_clause``), None for a name of the app's own."""
    place = name.removeprefix(_RANKED_NAME)
    return int(place) if place != name and place.isascii() and place.isdigit() else None
