"""What ``SearchTable`` refuses in its columns and its key when it is built."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
import sys
from typing import TYPE_CHECKING
from typing import cast

from .._plan import check_flags
from .._plan import check_hook
from .._plan import check_name
from .._plan import check_one_of
from .._plan import check_type
from .._plan import declared_key
from ..protocol import SchemaError
from .columns import DOCUMENT_ID
from .columns import NUMBER_KINDS
from .columns import TEXT_KINDS
from .columns import IndexColumn
from .columns import can_sort
from .columns import type_of
from .ranked import WHOLE_KINDS

if TYPE_CHECKING:
    from ..columns import Column


def _check_kinds(column: Column) -> None:
    """Raise ``SchemaError`` for a ``text`` or a ``number`` other than ``None`` that is none of the kinds: a ``Literal``
    checks nothing at run time, and the table would build and fail, wrongly refuse, or answer as analysed text only, a
    filter or an order. The message names the column, what was written and the accepted kinds; the name and the value
    are the server's, never the client's."""
    if not isinstance(column, IndexColumn):
        return
    check_one_of(column, 'text', column.text, TEXT_KINDS, 'kind')
    check_one_of(column, 'number', column.number, NUMBER_KINDS, 'kind')


def _check_scaling_factor(column: Column) -> None:
    """Raise ``SchemaError`` for a ``scaling_factor`` on a column that does not declare ``number="scaled_float"``,
    whose field has no factor, or one that is no positive finite number (a bool included), which would refuse every
    number or none."""
    if not isinstance(column, IndexColumn) or column.scaling_factor is None:
        return
    factor = cast('object', column.scaling_factor)  # `object`: the annotation does not stop a caller passing anything
    if column.number != 'scaled_float':
        raise SchemaError(
            f'The column "{column.name}" declares scaling_factor={factor!r} but not number="scaled_float", whose '
            'mapping alone has a scaling factor. Drop scaling_factor=, or declare the column number="scaled_float".'
        )
    if not _positive_finite(factor):
        raise SchemaError(
            f'The column "{column.name}" declares scaling_factor={factor!r}, which is not a positive finite number. '
            "Declare the scaling_factor of the field's mapping."
        )


def _positive_finite(factor: object) -> bool:
    """Whether ``factor`` is a positive finite number; a bool is none."""
    return not isinstance(factor, bool) and isinstance(factor, int | float) and 0 < factor <= sys.float_info.max


def _check_text_fits(column: Column) -> None:
    """Raise ``SchemaError`` for a ``text`` other than ``None`` on a column that is no string column: the declaration is
    for another column, and nothing would read it. Run after ``check_type``, which makes the type one of the four. Not
    for a column that reads the document id: whatever its type, its ``text`` is unused (``_unused_on_document_id``), and
    to declare it a string, as this message says, would only lead there."""
    if (
        isinstance(column, IndexColumn)
        and column.text is not None
        and column.source != DOCUMENT_ID
        and type_of(column) != 'string'
    ):
        raise SchemaError(
            f'The column "{column.name}" declares text={column.text!r} but is not a string column, so no string field '
            f'applies to it. Drop text=, or declare the column type="string".'
        )


def _check_number_fits(column: Column) -> None:
    """Raise ``SchemaError`` for a ``number`` other than ``None`` on a column that is no number column: the declaration
    is for another column, and nothing would read it. On a column that no filter reaches (declared unsearchable, or
    reading the document id) the message says only to drop it: declaring ``type="number"``, as it says elsewhere, would
    only lead to the refusal of a ``number`` that nothing reads (``_unused_kind``)."""
    if isinstance(column, IndexColumn) and column.number is not None and type_of(column) != 'number':
        fix = (
            'Drop number=.'
            if _unfiltered(column)
            else f'Declare it IndexColumn("{column.name}", type="number", number="{column.number}"), or drop number=.'
        )
        raise SchemaError(
            f'The column "{column.name}" declares number="{column.number}" but is not a number column, so no number '
            f'range applies to it. {fix}'
        )


def _unfiltered(column: Column) -> bool:
    """Whether no filter reaches ``column``: it reads the document id, or is declared unsearchable."""
    return column.source == DOCUMENT_ID or not column.searchable


def _check_document_id(column: Column) -> None:
    """Raise ``SchemaError`` for a ``search_value`` on a column that reads the document id: the id is read from the hit
    and is never searched, so the hook would never run. Not the message of ``check_hook_is_searched``, which tells the
    integrator to declare the column searchable: ``searchable`` is ignored on the id. An empty name and a hook that
    cannot be called are raised first, as for any column, because ``check_declaration`` has not run yet. A ``text`` or
    a ``number`` on the id (a ``number`` on one that is a number column; on another type it was refused earlier, by
    ``_check_number_fits``) is refused later, by ``check_unused_kinds``, after the refusals to order or key on it."""
    check_name(column)
    check_hook(column)
    if column.search_value is not None:
        raise SchemaError(
            f'The column "{column.name}" has a search_value hook but shows the document id, which is never searched, '
            'so the hook never runs. Remove the hook.'
        )


def held_column(column: Column) -> Column:
    """The column as the table holds it. One for the document id is held neither searchable nor orderable, so the plan
    refuses a filter or an order on it by its rules for any column the server declares unsearchable or unorderable, and
    the global search leaves it out. ``orderable=True`` on it is the server's mistake, and so is a hook; a ``text`` or a
    ``number`` on it is refused later, by ``check_unused_kinds``. A field type declared on a column that is no number
    column is the server's mistake too, and so is a ``type`` that is none of the four, or a ``text`` or ``number`` other
    than ``None`` that is none of its kinds, or a ``text`` other than ``None`` on a column that is no string column. A
    ``number`` on a column that no filter reaches is refused too, by ``check_unused_kinds``, or by the not-a-number-
    column message, which then says only to drop it."""
    check_type(column)  # first: what follows reads the type
    _check_kinds(column)
    _check_scaling_factor(column)
    _check_text_fits(column)
    _check_number_fits(column)
    if column.source != DOCUMENT_ID:
        return column
    check_flags(column)  # before the `replace` below, which would hide a flag that is not a bool from check_declaration
    if column.orderable:
        raise SchemaError(
            f'The column "{column.name}" shows the document id and cannot be orderable: the server deprecates sorting '
            'on `_id` (field data). Order by a `keyword` field instead.'
        )
    _check_document_id(column)
    return replace(column, searchable=False, orderable=False)


def _unused_on_document_id(column: IndexColumn) -> str | None:
    """The message for a ``text`` or a ``number`` on a column that reads the document id, which is read from the hit and
    never searched or ordered; None for neither. ``searchable`` is ignored on the id, so the only fix is to drop it. A
    ``number`` on an id column that is no number column was refused earlier, by ``_check_number_fits``."""
    if column.text is not None:
        return (
            f'The column "{column.name}" declares text={column.text!r} but shows the document id, which is read from '
            'the hit and never searched or ordered, so no string field is read for it. Drop text=.'
        )
    if column.number is not None:
        return (
            f'The column "{column.name}" declares number={column.number!r} but shows the document id, which is never '
            'searched, so no number range applies. Drop number=.'
        )
    return None


def _unused_on_unsearchable(column: IndexColumn, key: Sequence[Column]) -> str | None:
    """The message for a ``number`` on a column declared unsearchable (a number column: another type was refused
    earlier, by ``_check_number_fits``) but a whole-number kind on a ``key`` of one column, which a ranked list reads,
    or a ``text`` on one
    that is also declared ``orderable=False`` and is not in the ``key``; None otherwise. The fix for a ``text`` is to
    let the column be searched, not ordered: ``text='text'`` has no whole string to sort by."""
    return _unread_number(column, key) or _unread_text(column, key)


def _unread_number(column: IndexColumn, key: Sequence[Column]) -> str | None:
    """The message for a ``number`` on an unsearchable column, unless a ranked list reads its whole-number kind."""
    # A ranked list checks its keys against the whole-number kind of a key of one column (PRD-F48)
    read_by_ranked = len(key) == 1 and column in key and column.number in WHOLE_KINDS
    if column.number is None or read_by_ranked:
        return None
    return (
        f'The column "{column.name}" declares number={column.number!r} but is declared '
        f'searchable={column.searchable!r}, so no filter reaches it and no number range applies. Drop number=, or '
        'declare the column searchable.'
    )


def _unread_text(column: IndexColumn, key: Sequence[Column]) -> str | None:
    """The message for a ``text`` on an unsearchable column also declared ``orderable=False`` and not in the ``key``."""
    if column.text is None or column.orderable is not False or column in key:
        return None
    return (
        f'The column "{column.name}" declares text={column.text!r} but is not searched, not ordered and not the '
        'key, so no string field is read for it. Drop text=, or declare the column searchable.'
    )


def _unused_kind(column: Column, key: Sequence[Column]) -> str | None:
    """The message for a ``text`` or a ``number`` of ``column`` that nothing reads, or None. On the document id it is
    any ``text`` or ``number`` (``_unused_on_document_id``). On a column that is not searched, a ``number`` is, and a
    ``text`` only when the column is also declared ``orderable=False`` and is not in the ``key``, whose sort ends every
    order: a ``text`` also picks the field a column is sorted by and decides its default ``orderable``, so one on a
    column with the default ``orderable`` is left alone, though ``text='text'`` then only turns its ordering off."""
    if not isinstance(column, IndexColumn):
        return None
    if column.source == DOCUMENT_ID:
        return _unused_on_document_id(column)
    return None if column.searchable else _unused_on_unsearchable(column, key)


def check_unused_kinds(columns: Sequence[Column], key: Sequence[Column]) -> None:
    """Raise ``SchemaError`` for a ``number`` or a ``text`` that nothing reads (``_unused_kind``). It runs after the
    refusals to order or key on the document id, so a ``text`` on the id is told that first."""
    for column in columns:
        if (message := _unused_kind(column, key)) is not None:
            raise SchemaError(message)


def check_number_kinds(columns: Sequence[Column]) -> None:
    """Raise ``SchemaError`` for a number column that a filter reaches and that declares no ``number`` (PRD-D23):
    without it a number its field refuses fails the request on the server. The columns are held (``held_column``), so
    one that reads the document id is unsearchable here and needs no kind. It runs last, so every other mistake of the
    declaration is told first."""
    if (column := next((column for column in columns if _needs_kind(column)), None)) is not None:
        raise SchemaError(
            f'The column "{column.name}" is a number column that declares no number kind. Declare '
            f'IndexColumn("{column.name}", type="number", number=...) with the mapping type of its field, one of '
            f'{", ".join(NUMBER_KINDS)}; a number that field refuses is then answered with invalid_number.'
        )


def _needs_kind(column: Column) -> bool:
    """Whether ``column`` is a number column a filter reaches that declares no ``number``."""
    declared = isinstance(column, IndexColumn) and column.number is not None
    return type_of(column) == 'number' and column.searchable and not declared


def checked_key(columns: Sequence[Column], unique_key: str | Sequence[str] | None) -> tuple[Column, ...]:
    """The key's columns, or ``SchemaError``: an index has no primary key, so the table needs one declared, which the
    server can sort by: not the document id, not analysed text."""
    if unique_key is None:
        raise SchemaError(
            'An index has no primary key to break ties with. Declare one: SearchTable(..., unique_key="id") with '
            'the name of a declared column whose values are unique (a tuple of names for a key of several).'
        )
    key = declared_key(columns, unique_key)
    if any(column.source == DOCUMENT_ID for column in key):
        raise SchemaError(
            'The server deprecates sorting on `_id` (field data). Copy the id into a `keyword` field of the '
            'documents and name that column as the key.'
        )
    if unkeyable := _unsortable(key):
        raise SchemaError(
            f'unique_key {", ".join(unkeyable)}: analysed text has no whole string to sort by. Declare the '
            'column IndexColumn(..., text="keyword") (or "text+keyword"), or name a number or a date.'
        )
    return key


def check_orderable(columns: Sequence[Column]) -> None:
    """``SchemaError`` for an orderable column of analysed text only, which has no whole string to sort by."""
    if unsortable := _unsortable([column for column in columns if column.orderable]):
        raise SchemaError(
            f'{", ".join(unsortable)}: analysed text has no whole string to sort by, so it cannot be orderable'
        )


def _unsortable(columns: Sequence[Column]) -> list[str]:
    """The names of ``columns`` of analysed text only, which has no whole string to sort by (``can_sort``)."""
    return [column.name for column in columns if not can_sort(column)]
