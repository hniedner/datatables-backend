"""What a column shows where Python gives its values another form than the database stores (PRD-R8): the member of an
``Enum``, whose value a cell holds while the database holds its name, and true and false that a type of the app's reads.
A cell, an option list and a filter speak of one text.

A text of the client's is never given to code that reads what is stored (``process_result_value``), which may trust
it, but for the words true and false in any letters, as the type itself stores them."""

from __future__ import annotations

from collections.abc import Callable
from collections.abc import Sequence
from dataclasses import replace
from decimal import Decimal
from itertools import chain
from itertools import filterfalse
from typing import TYPE_CHECKING
from typing import cast
from typing import override

from sqlalchemy import Enum
from sqlalchemy import String
from sqlalchemy import Unicode
from sqlalchemy import bindparam
from sqlalchemy import or_
from sqlalchemy import type_coerce
from sqlalchemy.types import TypeDecorator

from .._lists import value_text
from .._plan import Contains
from .._plan import Equals
from .._plan import OneOf
from .._plan import Part
from .._plan import folds
from .functions import cast_text
from .sent import bound_by_the_app
from .sent import read_by_the_app
from .stored import variant_on

if TYPE_CHECKING:
    from collections.abc import Iterable

    from sqlalchemy import ColumnElement
    from sqlalchemy.engine import Dialect
    from sqlalchemy.types import TypeEngine

    from .._plan import Filter
    from .._plan import TextOneOf
    from .stored import Expr

#: The labels that an ``Enum`` stores, each with the text that a cell shows for it
type Shown = tuple[tuple[str, str], ...]
type _Finds = Callable[[str], bool]

#: The values of members whose text in a cell is that of a list (``value_text``)
_PLAIN = (str, int, float, Decimal, type(None))


def shown_labels(kind: TypeEngine[object], dialect: Dialect) -> Shown | None:
    """The labels of an ``Enum`` over a class of the app's with the values of its members. None where a cell shows the
    label itself, as with ``values_callable``; where two labels show one text, as those of an alias do, so that a list
    could not tell them apart; where a value is no plain one; and for any other type."""
    here = variant_on(kind, dialect)
    values = _values_of(here, dialect) if isinstance(here, Enum) else {}
    return _told_apart(values) if all(isinstance(value, _PLAIN) for value in values.values()) else None


def _values_of(kind: Enum, dialect: Dialect) -> dict[str, object]:
    read = cast('Callable[[str], object]', kind.result_processor(dialect, None))
    return {label: cast('object', getattr(read(label), 'value', label)) for label in kind.enums}


def _told_apart(values: dict[str, object]) -> Shown | None:
    # A cell keeps the places of a decimal, `1.50`
    shown = {label: str(value) if isinstance(value, Decimal) else value_text(value) for label, value in values.items()}
    texts = list(shown.values())
    return tuple(shown.items()) if texts != list(shown) and len(set(texts)) == len(texts) else None


class _AsShown(TypeDecorator[str | Decimal]):
    """Reads each stored label as the text that a cell shows, or with ``numbers`` a label other than its text as
    that number, by which a list is in order (``kept_list``, which writes the same text)."""

    impl: type[String] = String  # pyright: ignore[reportIncompatibleVariableOverride]
    cache_ok: bool | None = True

    def __init__(self, shown: Shown, numbers: bool) -> None:
        super().__init__()
        self.shown: Shown = shown  # by this name SQLAlchemy finds it for its cache key
        self.numbers: bool = numbers

    @override
    def process_result_value(self, value: str | None, dialect: Dialect) -> str | Decimal | None:
        if value is None:
            return None
        text = dict(self.shown).get(value, value)
        return Decimal(text) if self.numbers and value != text else text


def as_shown(column: Expr, dialect: Dialect) -> Expr | None:
    """The column as its option list reads it, or None where the list reads what is stored. The SQL is the same."""
    shown = shown_labels(column.type, dialect)
    if shown is None:
        return None
    values = _values_of(cast('Enum', variant_on(column.type, dialect)), dialect).values()
    return cast('Expr', type_coerce(column, _AsShown(shown, numbers=_are_numbers(values, shown))))


def _are_numbers(values: Iterable[object], shown: Shown) -> bool:
    """Whether the members are numbers that a list writes as their cells do, which `1.50` is not. By type: a bool is an
    int to Python, and is shown as `true`."""
    return all(type(value) in {int, float, Decimal} for value in values) and all(
        value_text(Decimal(text)) == text for _, text in shown
    )


def shown_condition(
    node: Filter, column: Expr, dialect: Dialect, stored: Callable[[Filter], ColumnElement[bool]]
) -> ColumnElement[bool]:
    """The condition ``node``. A text on an ``Enum`` whose cells show another text than it stores finds the labels of
    the members whose shown text matches; one that matches none is compared with what is ``stored``, as an app may have
    asked for a name before. So is every other condition, and where a hook transforms what is searched for."""
    shown = shown_labels(column.type, dialect) if node.column.search_value is None else None
    if shown is None:
        return stored(node)
    labels, rest = _split(node, shown)
    parts = [_labelled(column, labels, dialect)] if labels else []
    return or_(*parts, *([] if rest is None else [stored(rest)]))


def _split(node: Filter, shown: Shown) -> tuple[list[str], Filter | None]:
    """The labels that ``node`` finds by their shown texts, and what of it is left to compare with what is stored."""
    if isinstance(node, OneOf) and node.type == 'string':
        return _split_list(node, shown)
    finds = _finds_of(node)
    labels = [] if finds is None else _labels(shown, finds)
    return labels, None if labels else node


def _split_list(node: TextOneOf, shown: Shown) -> tuple[list[str], Filter | None]:
    fold = folds(node.column)
    found = {value: _labels(shown, _whole(str(value), fold=fold)) for value in node.values}
    others = tuple(filterfalse(found.get, node.values))
    left = bool(others or node.empty)
    return list(dict.fromkeys(chain.from_iterable(found.values()))), replace(node, values=others) if left else None


def _labels(shown: Shown, finds: _Finds) -> list[str]:
    return [label for label, text in shown if finds(text)]


def shown_as_empty(column: Expr, dialect: Dialect) -> ColumnElement[bool] | None:
    """Whether the column holds no value, or the member that a cell shows as an empty text; None where a cell shows what
    is stored."""
    shown = shown_labels(column.type, dialect)
    if shown is None:
        return None
    blank = _labels(shown, lambda text: not text)
    return or_(column.is_(None), _labelled(column, blank, dialect)) if blank else column.is_(None)


def _labelled(column: Expr, labels: list[str], dialect: Dialect) -> ColumnElement[bool]:
    """The column holds one of ``labels``, compared as text: an ``Enum`` takes a text for the member that is equal to
    it, which may be another one's label, and PostgreSQL refuses a label that its own type lacks yet. They are the app's
    own words and written into the SQL, as a long enum has more of them than a database takes parameters."""
    kind = cast('Enum', variant_on(column.type, dialect))
    cast_there = dialect.name == 'postgresql' and bool(cast('object', kind.native_enum))
    text = cast_text(column) if cast_there else type_coerce(column, String())
    # SQL Server reads a literal without its N in the database's code page
    kept = Unicode() if dialect.name == 'mssql' else String()
    return text.in_(bindparam(None, labels, type_=kept, expanding=True, literal_execute=True))


def _finds_of(node: Filter) -> _Finds | None:
    """What the one text of ``node`` finds; None for a condition of no text."""
    if isinstance(node, Contains | Part):
        return _part(node.value, node.where if isinstance(node, Part) else 'any')
    if isinstance(node, Equals) and node.type == 'string':
        return _whole(str(node.value), fold=folds(node.column))
    return None


def _part(value: str, where: str) -> _Finds:
    sought = value.lower()
    finds = {'any': str.__contains__, 'start': str.startswith, 'end': str.endswith}[where]
    return lambda text: finds(text.lower(), sought)


def _whole(value: str, *, fold: bool) -> _Finds:
    return (lambda text: text.lower() == value.lower()) if fold else (lambda text: text == value)


# -- types of the app's ---


def values_for(kind: TypeEngine[object], values: Sequence[object], dialect: Dialect) -> Sequence[object]:
    """What a type of the app's is given for each text of ``values``: for ``true`` and ``false`` the boolean, where it
    shows its stored value as that and takes the text for the other one or not at all."""
    if not isinstance(kind, TypeDecorator):
        return values
    return [_flag_for(kind, value, dialect) for value in values]


#: Only these texts are read back by a type of the app's, and only as it stores them itself
_FLAGS: dict[object, bool] = {'true': True, 'false': False}


def _flag_for(kind: TypeDecorator[object], text: object, dialect: Dialect) -> object:
    word = text.lower() if isinstance(text, str) else None
    if word not in _FLAGS or _shown_for(kind, text, dialect) == word:
        return text
    return _FLAGS[word] if _shown_for(kind, _FLAGS[word], dialect) == word else text


def _shown_for(kind: TypeDecorator[object], value: object, dialect: Dialect) -> str | None:
    """What a cell shows for what the type stores for ``value``; None where it takes or reads no such value."""
    try:
        return value_text(read_by_the_app(kind, bound_by_the_app(kind, value, dialect), dialect)).lower()
    except Exception:  # the type says so itself, as it is given the text
        return None
