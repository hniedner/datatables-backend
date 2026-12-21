"""``check_mapping``'s findings: how a field's mapping serves each column (PRD-D8, decision 013)."""

from __future__ import annotations

from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
import logging
from typing import TYPE_CHECKING
from typing import cast

from ..protocol import SchemaError
from .clients import answer_body
from .clients import from_elasticsearch
from .columns import NUMBER_KINDS
from .columns import IndexColumn
from .columns import describe
from .columns import keyword_field
from .columns import text_kind
from .columns import type_of
from .columns import whole_field

if TYPE_CHECKING:
    from ..columns import Column

log = logging.getLogger('datatables_backend')

#: The privilege ``_field_caps`` needs (MEASURED, decision 013): the ``read`` action group has it, ``search`` not
FIELD_CAPS_PRIVILEGE = 'indices:data/read/field_caps'
#: What Elasticsearch grants for it: the index privilege ``view_index_metadata`` or ``read`` (READ 2026-12-16, the
#: "Required privileges" of its field capabilities API page)
ELASTIC_FIELD_CAPS_PRIVILEGE = 'view_index_metadata or read'


#: A ``_field_caps`` answer's ``fields``: each field's entries by mapped type
type FieldCaps = Mapping[str, Mapping[str, Mapping[str, object]]]
#: The mapping types each declaration reads; ``match_only_text`` is ``text`` without positions or scores
_TEXT_TYPES = frozenset({'text', 'match_only_text'})
#: ``wildcard`` answers every search of a keyword column, though not its descending sort (MEASURED, decision 013)
_KEYWORD_TYPES = frozenset({'keyword', 'constant_keyword', 'wildcard'})
_DATE_TYPES = frozenset({'date', 'date_nanos'})
#: The declaration that reads a field of each mapping type; a type that is not here no column type reads
_FITTING: dict[str, str] = {
    **dict.fromkeys(_KEYWORD_TYPES, 'IndexColumn(..., text="keyword")'),
    **dict.fromkeys(
        _TEXT_TYPES, 'IndexColumn(..., text="text"), or text="text+keyword" if the field has a keyword sub-field'
    ),
    **{kind: f'IndexColumn(..., type="number", number="{kind}")' for kind in NUMBER_KINDS},
    **dict.fromkeys(_DATE_TYPES, 'Column(..., type="date")'),
    'boolean': 'Column(..., type="boolean")',
}


def _types(fields: FieldCaps, field: str) -> dict[str, Mapping[str, object]]:
    """The types ``field`` is mapped as. ``unmapped`` marks the indices that lack it, whose documents just do not
    match, so it is no type."""
    return {kind: entry for kind, entry in fields.get(field, {}).items() if kind != 'unmapped'}


def _expected(column: Column) -> frozenset[str]:
    """The mapping types that fit ``column``'s declaration."""
    kind = column.number if isinstance(column, IndexColumn) else None
    return {
        'string': _KEYWORD_TYPES if text_kind(column) == 'keyword' else _TEXT_TYPES,
        'number': frozenset({kind} if kind else NUMBER_KINDS),
        'date': _DATE_TYPES,
        'boolean': frozenset({'boolean'}),
    }[type_of(column)]


def _steps(flags: list[str], *, key: bool) -> str:
    """The fix that takes a column out of what it cannot serve: declare each of ``flags`` False, and for the key, name
    another key, which is the whole fix when no flag is left to declare."""
    declare = f'Declare it {", ".join(f"{flag}=False" for flag in flags)}' if flags else ''
    if not key:
        return declare
    return f'{declare} and name another key' if declare else 'Name another key'


def _type_mismatch(column: Column, fields: FieldCaps, *, key: bool) -> str | None:
    """Whether ``column``'s field is mapped once, as a type its declaration reads."""
    where = f'The column "{column.name}" reads the field "{column.source}"'
    types = _types(fields, column.source)
    if not types:
        return f"{where}, which is not mapped. Map the field, or correct the column's field=."
    if len(types) > 1:
        return (
            f'{where}, which is mapped as {_each_way(types)}. No declaration fits each; map it one way in every index.'
        )
    [mapped] = types
    if mapped in _expected(column):
        return None
    return _unread_type(column, f'{where}, mapped as {mapped}', mapped, key=key)


def _unread_type(column: Column, where: str, mapped: str, *, key: bool) -> str:
    """The fix for a field mapped as a type ``column``'s declaration does not read: the declaration that reads it, or,
    for a type no column type reads, the flags (and for the key, another key) that take the column out of it."""
    if (fix := _FITTING.get(mapped)) is not None:
        return f'{where}, which its declaration does not read. Declare it {fix}.'
    reached = {'searchable': column.searchable, 'orderable': describe(column).orderable}
    flags = [flag for flag, set_ in reached.items() if set_]
    return f'{where}, which no column type reads. {_steps(flags, key=key)}.'


def _each_way(types: Mapping[str, Mapping[str, object]]) -> str:
    """Each type a field is mapped as, with the indices that map it so."""
    return '; '.join(
        f'{kind} in {", ".join(cast("list[str]", entry.get("indices", [])))}' for kind, entry in types.items()
    )


def _keyword_mismatch(column: Column, fields: FieldCaps) -> str | None:
    """Whether a ``text+keyword`` column's keyword sub-field exists: without it an exact match, a wildcard and an
    order would find nothing or fail."""
    if type_of(column) != 'string' or text_kind(column) != 'text+keyword':
        return None
    sub = f'{column.source}.keyword'
    if set(_types(fields, sub)) <= _KEYWORD_TYPES and _types(fields, sub):
        return None
    return (
        f'The column "{column.name}" is read as text with a keyword sub-field, but "{column.source}" has no keyword '
        f'sub-field "{sub}". Declare it IndexColumn(..., text="text"), or map the sub-field.'
    )


def _searched(entry: Mapping[str, object], *, string: bool) -> bool:
    """Whether a filter answers on a field of this ``_field_caps`` entry. One mapped ``index: false`` answers
    ``searchable: false``; a number, date or boolean filter is then answered from doc values (``aggregatable``), and
    a string column's substring search finds nothing (MEASURED, decision 013)."""
    return entry.get('searchable') is not False or (not string and entry.get('aggregatable') is not False)


def _index_mismatch(column: Column, fields: FieldCaps) -> str | None:
    """Whether every field a filter of ``column`` reads can be searched; a column no filter reaches reads none."""
    if not column.searchable:
        return None
    string = type_of(column) == 'string'
    for name in _filtered_fields(column):
        if not all(_searched(entry, string=string) for entry in _types(fields, name).values()):
            return (
                f'The column "{column.name}" searches the field "{name}", which is not indexed, so a filter on it '
                'fails or finds nothing. Declare it searchable=False, or map the field with index: true.'
            )
    return None


def _filtered_fields(column: Column) -> list[str]:
    """The fields a filter of ``column`` reads, each once: its own and its keyword field."""
    return list(dict.fromkeys([column.source, *([sub] if (sub := keyword_field(column)) else [])]))


def _doc_values_lack(types: Mapping[str, Mapping[str, object]], *, wildcard_fits: bool) -> str | None:
    """What keeps a field mapped as ``types`` from being sorted or counted by its doc values: ``'wildcard'`` for a
    ``wildcard`` field, unless ``wildcard_fits``; ``'doc values'`` for one that answers ``aggregatable: false``; None
    for neither."""
    if 'wildcard' in types and not wildcard_fits:
        return 'wildcard'
    if all(entry.get('aggregatable') is not False for entry in types.values()):
        return None
    return 'doc values'


#: What a sort by a field lacks, as its message names it (``_sort_mismatch``), and the same for a list
_SORT_UNFIT = {
    'wildcard': 'The column "{name}" is sorted by "{field}", a wildcard field, which sorts wrongly. {fix}.',
    'doc values': (
        'The column "{name}" is sorted by "{field}", which cannot be sorted (it has no doc values). {fix}, '
        'or map the field with doc values.'
    ),
}
_LIST_UNFIT = {
    'wildcard': (
        'The column "{name}" lists the values of "{field}", a wildcard field, whose counts OpenSearch gets '
        'wrong (Elasticsearch is not tested for them). Remove options=True, or map the field as keyword.'
    ),
    'doc values': (
        'The column "{name}" lists the values of "{field}", which has no doc values to count. Remove '
        'options=True, or map the field with doc values.'
    ),
}


def _sort_mismatch(column: Column, fields: FieldCaps, *, key: bool, elastic: bool) -> str | None:
    """Whether the field an order or the key sorts ``column`` by can be sorted: one without doc values answers
    ``aggregatable: false``, and a sort on it fails the whole search; a ``wildcard`` field sorts descending in
    ascending order on OpenSearch 3 (MEASURED on 3.10.0, decision 013), and a page read from the end sorts descending
    even for an ascending order. Elasticsearch (``elastic``) sorts it right both ways (MEASURED 2026-12-16 on 9.5.7 and
    8.19.26), so there it fits."""
    if not (key or describe(column).orderable):
        return None
    field = whole_field(column)
    if (lack := _doc_values_lack(_types(fields, field), wildcard_fits=elastic)) is None:
        return None
    fix = _steps(['orderable'] if describe(column).orderable else [], key=key)
    return _SORT_UNFIT[lack].format(name=column.name, field=field, fix=fix)


def _key_mismatch(column: Column, fields: FieldCaps, *, key: bool) -> str | None:
    """Whether every index maps the field the key sorts ``column`` by. An order on another column names the type an
    index without its field assumes (``_unmapped_type``); the key does not, so that a key some documents lack fails
    loudly instead of leaving their order to chance, and a search fails on an index that does not map it."""
    field = whole_field(column)
    unmapped = fields.get(field, {}).get('unmapped')
    if not key or unmapped is None:
        return None
    indices = ', '.join(cast('list[str]', unmapped.get('indices', [])))
    return (
        f'The column "{column.name}" is the key, sorted by "{field}", which is not mapped in {indices}, so every '
        'search fails on them. Map the field in every index (an index template does it, also for an index a rollover '
        'creates before its first document), or name another key.'
    )


def _list_mismatch(column: Column, fields: FieldCaps) -> str | None:
    """Whether the field ``column``'s option list reads can be listed: one without doc values answers ``aggregatable:
    false``, and a ``terms`` aggregation on a ``wildcard`` field returns wrong buckets (OpenSearch issue 22992, open on
    2026-11-30)."""
    if not column.options:
        return None
    field = whole_field(column)
    lack = _doc_values_lack(_types(fields, field), wildcard_fits=False)
    return None if lack is None else _LIST_UNFIT[lack].format(name=column.name, field=field)


def _checked_columns(columns: Sequence[Column], key: Sequence[Column]) -> list[Column]:
    """The columns whose field a query reaches: by a filter, an order or the ``key``. One for the document id is held
    unsearchable and unorderable, so it is never among them."""
    return [column for column in columns if column.searchable or describe(column).orderable or column in key]


def mapped_fields(columns: Sequence[Column], key: Sequence[Column]) -> list[str]:
    """The fields the check asks about, each once: each checked column's field and the keyword sub-field of a
    ``text+keyword`` one."""
    fields = [
        field
        for column in _checked_columns(columns, key)
        for field in (column.source, keyword_field(column))
        if field is not None
    ]
    return list(dict.fromkeys(fields))


def not_checked(index: str, refusal: Exception) -> bool:
    """Log that the check could not run, naming the privilege of the server that refused: Elasticsearch's when
    elasticsearch-py raised the refusal, else OpenSearch's. Elasticsearch's 403 carries no ``x-elastic-product``
    header (MEASURED 2026-12-17 on 9.5.7 with security on), so the client's error decides: elasticsearch-py serves
    only Elasticsearch (it refuses another server's first 2xx answer, READ). The server's reason is not logged: it
    holds the user's name."""
    elastic = type(refusal).__module__.partition('.')[0] == 'elasticsearch'
    privilege = ELASTIC_FIELD_CAPS_PRIVILEGE if elastic else FIELD_CAPS_PRIVILEGE
    log.warning(
        'datatables_mapping_not_checked: the server refused (403) to read the field types of "%s", so the '
        'declaration is not checked against its mapping. The user may lack %s, or may not reach that index.',
        index,
        privilege,
        extra={'index': index, 'privilege': privilege},
    )
    return False


def fits(index: str, columns: Sequence[Column], key: Sequence[Column], answer: object) -> bool:
    """Raise ``SchemaError`` listing every column whose field does not fit it; True when none. An answer from
    Elasticsearch lets a ``wildcard`` field sort (``_sort_mismatch``)."""
    elastic = from_elasticsearch(answer)
    body = cast('Mapping[str, object]', answer_body(answer))
    if not body.get('indices'):
        raise SchemaError(
            f'No index matches "{index}", so its mapping cannot be checked. Name an index, an alias or a pattern '
            'that matches one.'
        )
    fields = cast('FieldCaps', body.get('fields') or {})
    if found := _mismatches(columns, key, fields, elastic=elastic):
        raise unfit(index, 'the declaration', found)
    return True


def unfit(index: str, declared: str, problems: list[str]) -> SchemaError:
    """The ``SchemaError`` that lists each of ``problems`` between the mapping of ``index`` and what is
    ``declared``."""
    listed = '\n'.join(f'- {problem}' for problem in problems)
    return SchemaError(f'The mapping of "{index}" does not fit {declared}:\n{listed}')


def _mismatches(columns: Sequence[Column], key: Sequence[Column], fields: FieldCaps, *, elastic: bool) -> list[str]:
    """What does not fit, for each checked column that has a mismatch, in the order of ``columns``."""
    checked = _checked_columns(columns, key)
    return [found for column in checked if (found := _mismatch(column, fields, key=column in key, elastic=elastic))]


def _mismatch(column: Column, fields: FieldCaps, *, key: bool, elastic: bool) -> str | None:
    """What does not fit between ``column`` and the mapping of its field, or None: the type first, then the keyword
    sub-field of a ``text+keyword`` column, then whether a filter can search it, then whether an order or the key can
    sort by it (``elastic``: the answer is Elasticsearch's), then whether its list can be read."""
    checks: tuple[Callable[[], str | None], ...] = (
        lambda: _type_mismatch(column, fields, key=key),
        lambda: _keyword_mismatch(column, fields),
        lambda: _index_mismatch(column, fields),
        lambda: _sort_mismatch(column, fields, key=key, elastic=elastic),
        lambda: _key_mismatch(column, fields, key=key),
        lambda: _list_mismatch(column, fields),
    )
    return next((found for check in checks if (found := check())), None)
