"""The response cells as JSON can hold them: binary values as text, and the cell no JSON can hold, named."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date
from datetime import datetime
from datetime import time
from datetime import timedelta
from decimal import Decimal
from itertools import chain
from typing import cast
from uuid import UUID

from pydantic_core import PydanticSerializationError
from pydantic_core import to_json

#: A binary value, as classes and as the set of their types, and what ``_readable`` changes or looks into
_BINARY = (bytes, bytearray, memoryview)
_BINARY_TYPES = frozenset(_BINARY)
_WALKED = (*_BINARY, dict, list, tuple, set, frozenset)


#: The exact types of a cell that is never walked, the ones the backends read most: a row of them alone, the most
#: common one, is not looked into
_PLAIN = frozenset({str, int, float, bool, type(None), Decimal, date, datetime, time, timedelta, UUID})


def readable_rows(rows: list[dict[str, object]]) -> list[dict[str, object]]:
    """``_readable`` for the rows of an answer. A row's keys are the names the table declares, so a row is looked at
    by its values alone: one whose values all have a type of ``_PLAIN`` by the set of their types, any other by
    whether a value is one ``_readable`` changes or looks into, a subclass too (a named tuple)."""
    return [row if _PLAIN.issuperset(map(type, row.values())) else _readable_row(row) for row in rows]


def _readable_row(row: dict[str, object]) -> dict[str, object]:
    """A row with a value of a type outside ``_PLAIN``: itself when none is walked, else read."""
    if not any(isinstance(each, _WALKED) for each in row.values()):
        return row
    return cast('dict[str, object]', _readable_mapping(cast('dict[object, object]', row)))


def _readable(value: object) -> object:
    """``value`` with each binary value as its text where it is UTF-8, as Pydantic writes bytes, and as hex where it is
    not, which no JSON can hold as it is (PRD-R1): hex is how a person reads a hash, a ``BINARY(16)`` UUID or a
    rowversion. A column that holds both kinds shows both. A list, tuple, set or dict that holds no binary value, a
    dict's keys included, is returned itself. One that does is a list, or a tuple where it was a tuple (a named tuple
    too): a set becomes a list, as JSON writes it, so two members that read alike once they are text are both kept."""
    match value:
        case bytes() | bytearray() | memoryview():
            return _binary_text(bytes(cast('bytes', value)))
        case dict():
            return _readable_mapping(cast('dict[object, object]', value))
        case list() | tuple() | set() | frozenset():
            return _readable_items(cast('list[object] | tuple[object, ...] | set[object] | frozenset[object]', value))
        case _:
            return value


def _readable_items(items: list[object] | tuple[object, ...] | set[object] | frozenset[object]) -> object:
    """``_readable`` for a list, tuple or set: itself when it holds no binary value, else a list, or a tuple where it
    was a tuple."""
    read = [_readable(each) for each in items]
    if _unchanged(read, items):
        return items
    return tuple(read) if isinstance(items, tuple) else read


def _readable_mapping(mapping: dict[object, object]) -> dict[object, object]:
    """``_readable`` for a mapping: itself when it holds no binary value, and also when two of its keys would read
    alike once binary keys are text. A key that is not UTF-8 (``{b'\\xff': 1, 'ff': 2}``) then fails the JSON dump,
    naming the column, where hex would drop an entry; a UTF-8 key (``{b'a': 1, 'a': 2}``) is merged as Pydantic writes
    it. Its keys are looked at by their type alone."""
    if _BINARY_TYPES.isdisjoint(map(type, mapping)) and not any(isinstance(each, _WALKED) for each in mapping.values()):
        return mapping
    return _read_entries(mapping)


def _read_entries(mapping: dict[object, object]) -> dict[object, object]:
    """``mapping`` with its keys and values read: itself when none changes or two keys merge. Each key and value is
    read straight, so a level of a nested cell costs as few frames as Pydantic's own walk of it."""
    read = [(_readable(key), _readable(each)) for key, each in mapping.items()]
    changed = dict(read)
    if len(changed) < len(mapping) or _unchanged(chain.from_iterable(read), chain.from_iterable(mapping.items())):
        return mapping
    return changed


def _unchanged(read: Iterable[object], values: Iterable[object]) -> bool:
    """Whether each of ``read`` is the very value of ``values`` it was read from: nothing in them was binary."""
    return all(new is old for new, old in zip(read, values, strict=True))


def unwritable_cell(rows: list[dict[str, object]]) -> tuple[str, object] | None:
    """The first cell of ``rows`` that no JSON can hold, as its column and the value inside it that cannot be written,
    or None; looked for only once writing the rows failed."""
    for row in rows:
        for column, cell in row.items():
            value = _unwritable_value(cell)
            if value is not _WRITABLE:
                return str(column), value
    return None


#: What ``_unwritable_value`` answers for a value that JSON can hold
_WRITABLE = object()


def _unwritable_value(cell: object) -> object:
    """The innermost value in ``cell`` that ``to_json`` cannot write, looking into mappings, lists, tuples and sets
    (``_inside``) but not into a model or a dataclass, or ``_WRITABLE``; a value whose own serializer fails is not
    looked for (``no_json_form``)."""
    try:
        _ = to_json(cell)
    except PydanticSerializationError as error:  # to_json wraps every failure in its own class
        if not no_json_form(error):
            return _WRITABLE
        found = map(_unwritable_value, _inside(cell))
        return next((each for each in found if each is not _WRITABLE), cell)
    return _WRITABLE


#: What Pydantic's message says of a value that has no JSON form: an unknown type, or bytes that are not UTF-8
#: ("invalid utf-8 sequence ...", a key's "...: invalid utf-8", a cut sequence's "incomplete utf-8 byte sequence ...").
#: Python's own codec never says "invalid utf-8", so an app's own decode error is not taken for one, even where a
#: python-mode dump lets it through as a bare UnicodeDecodeError: the message decides, not the class
_NO_JSON_FORM = ('Unable to serialize unknown type', 'invalid utf-8', 'incomplete utf-8')


def no_json_form(error: Exception) -> bool:
    """Whether ``error``, raised writing a value, says the value has no JSON form, rather than that a serializer of the
    app's own failed."""
    return any(text in str(error) for text in _NO_JSON_FORM)


def _inside(cell: object) -> list[object]:
    """What a mapping (its keys and values), a list, a tuple or a set holds; nothing for any other value."""
    if isinstance(cell, dict):
        mapping = cast('dict[object, object]', cell)
        return [*mapping.keys(), *mapping.values()]
    if isinstance(cell, list | tuple | set | frozenset):
        return list(cast('Iterable[object]', cell))
    return []


def _binary_text(data: bytes) -> str:
    """``data`` as its text where it is UTF-8, else as hex."""
    try:
        return data.decode()
    except UnicodeDecodeError:
        return data.hex()
