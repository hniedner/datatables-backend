"""How a column is declared and read on an index: ``IndexColumn`` and its kinds (re-exported by ``opensearch``)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal
from typing import cast
from typing import get_args

from .._plan import Capabilities
from .._plan import for_one_backend
from ..columns import Column
from ..columns import ColumnType

#: How a string field is mapped: ``keyword``; ``text`` (analysed only); or ``text`` with a ``.keyword`` subfield,
#: which is what dynamic mapping creates for a string
type TextKind = Literal['keyword', 'text', 'text+keyword']


#: The mapping type of a number field (decision 011). ``byte`` and ``short`` are refused by OpenSearch only beyond an
#: ``integer``'s range, and carry its bounds. ``double`` and ``scaled_float`` refuse no finite number, so they are
#: checked by the floor alone, which every number column has: at most 255 characters (PRD-F14) and finite as a double
#: (PRD-F25). A ``scaled_float`` clamps a number whose scaled value passes a ``long`` unless the column declares its
#: ``scaling_factor``, which lives in the mapping, which no request reads and ``_field_caps`` does not report.
type NumberKind = Literal[
    'byte', 'short', 'integer', 'long', 'unsigned_long', 'float', 'half_float', 'double', 'scaled_float'
]


# typeshed types `TypeAliasType.__value__` as `Any`
TEXT_KINDS: tuple[TextKind, ...] = get_args(cast('object', TextKind.__value__))
NUMBER_KINDS: tuple[NumberKind, ...] = get_args(cast('object', NumberKind.__value__))


#: The document's own id: a metadata field, read from the hit (never from ``_source``). OpenSearch deprecates sorting
#: on it (field data), so a column for it is neither orderable nor a key, and it has no text to search
DOCUMENT_ID = '_id'


@dataclass(frozen=True, kw_only=True)
class IndexColumn(Column):
    """A ``Column`` that says how its string field is mapped. A plain ``Column`` is taken as ``text+keyword``.

    ``text`` says how a string column's field is mapped; ``None`` means it does not say, and a string column is then
    read as ``text+keyword``. A ``text`` other than ``None`` on a column that is not a string column raises
    ``SchemaError``.

    A column whose field is the document id, ``_id``, reads the hit's id. It is never searchable, whatever its
    ``searchable`` says (an id has no text to match), and never orderable: the server deprecates sorting on ``_id``, so
    ``orderable=True`` on it raises ``SchemaError``, and so do a ``search_value``, a ``text`` and a ``number``: nothing
    would read them. The same holds for a ``search_value`` on any column declared ``searchable=False``, for a
    ``number`` on one but a whole-number kind on a key of one column (a ranked list reads it), and for a ``text`` on
    one that is also ``orderable=False`` and is not the key (see ``docs/rules.md``).

    A number column (``type='number'``) says the mapping type of its field with ``number``. A number that the server
    refuses for that type is then answered with ``invalid_number`` before the query (PRD-D23), where OpenSearch would
    otherwise fail the request with the client's ``RequestError`` and Elasticsearch find nothing (MEASURED
    2026-12-16). A searchable number column without it, a plain ``Column``
    included, raises ``SchemaError``; one that no filter reaches (``searchable=False``, or the document id) needs none.
    A ``number`` other than ``None`` on a column that is not a number column raises
    ``SchemaError``, and so does a ``text`` or a ``number`` other than ``None`` that is none of the kinds. A ``double``
    or ``scaled_float`` kind is checked by the floor alone (see ``NumberKind``), unless a ``scaled_float`` column also
    declares its field's ``scaling_factor``: a number whose scaled value passes a ``long``, which the field would clamp
    to the largest value it holds, is then answered with ``invalid_number`` too. A ``scaling_factor`` on another kind,
    or one that is no positive finite number, raises ``SchemaError``.
    """

    text: TextKind | None = None
    number: NumberKind | None = None
    scaling_factor: float | None = None


for_one_backend(IndexColumn, 'an IndexColumn, which declares an OpenSearch field')


#: The whole-number kinds a list is read from: a float's bucket key and its equality are not shown to agree (PRD-R8)
_LISTED_NUMBERS = frozenset({'long', 'integer', 'short', 'byte'})


def unlistable(column: Column) -> str | None:
    """Why OpenSearch cannot list the column's values, or None: a string needs its keyword field, a number one of the
    whole-number kinds (PRD-R8)."""
    if column.source == DOCUMENT_ID:  # held unsearchable, so the reason is asked before the generic ones
        return 'shows the document id, which has no value to list'
    reason = _UNLISTABLE.get(type_of(column))
    return None if reason is None else reason(column)


def _unlistable_string(column: Column) -> str | None:
    """Why a string column cannot be listed: it is analysed text only, with no keyword field; None when it has one."""
    return 'is analysed text only, which has no whole values to list' if keyword_field(column) is None else None


def _unlistable_number(column: Column) -> str | None:
    """Why a number column cannot be listed: its kind is no whole-number kind; None for one."""
    kind = column.number if isinstance(column, IndexColumn) else None
    return None if kind in _LISTED_NUMBERS else f'is a {kind} field: a list takes long, integer, short or byte'


#: Why a column of each type that may be unlistable cannot be listed (``unlistable``); a date or a boolean always can
_UNLISTABLE: dict[str, Callable[[Column], str | None]] = {'string': _unlistable_string, 'number': _unlistable_number}


def whole_field(column: Column) -> str:
    """The field that holds a column's whole value, which a sort, a list and the key read: its keyword field, else
    its own."""
    return keyword_field(column) or column.source


def type_of(column: Column) -> ColumnType:
    return column.type or 'string'


def text_kind(column: Column) -> TextKind:
    return column.text or 'text+keyword' if isinstance(column, IndexColumn) else 'text+keyword'


def keyword_field(column: Column) -> str | None:
    """The field that holds the whole value (for exact matches, wildcards and sorting): a column's own field, or a
    string's keyword field; None for a string that is analysed text only."""
    if type_of(column) != 'string':
        return column.source
    match text_kind(column):
        case 'keyword':
            return column.source
        case 'text+keyword':
            return f'{column.source}.keyword'
        case 'text':
            return None


def can_sort(column: Column) -> bool:
    """Whether the index holds something to sort the column by: not for a string that is analysed text only, on
    which OpenSearch refuses the whole search."""
    return keyword_field(column) is not None


def describe(column: Column) -> Capabilities:
    """A column can be sorted by unless it is declared not to, or left undeclared and not sortable. Only a string
    takes part in the global search, and a column search on a number or a date is one value: OpenSearch cannot match
    a number or a date as text without a script (PRD-F32, PRD-F33, PRD-F34). What can be sorted by is also what holds
    a whole string, to equal, to anchor on and to hook; a string that is analysed text only holds none (PRD-D19,
    PRD-D20)."""
    kind = type_of(column)
    orderable = can_sort(column) if column.orderable is None else column.orderable
    return Capabilities(kind, orderable, searched=kind == 'string', whole_string=can_sort(column))
