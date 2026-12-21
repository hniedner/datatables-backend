"""The DataTables server-side protocol: the request a table sends, the answer it expects, and how to read the request.

See https://datatables.net/manual/core/server-side and, for the SearchBuilder tree,
https://datatables.net/manual/extensions/searchbuilder/serverside.
"""

from __future__ import annotations

from collections.abc import Iterable
from collections.abc import Iterator
from collections.abc import Mapping
from itertools import groupby
import json
import logging
import re
from typing import TYPE_CHECKING
from typing import Annotated
from typing import Any
from typing import ClassVar
from typing import Literal
from typing import LiteralString
from typing import Protocol
from typing import TypeGuard
from typing import cast
from typing import get_args

from pydantic import AfterValidator
from pydantic import BaseModel
from pydantic import BeforeValidator
from pydantic import ConfigDict
from pydantic import Discriminator
from pydantic import Field
from pydantic import PrivateAttr
from pydantic import SerializerFunctionWrapHandler
from pydantic import Tag
from pydantic import TypeAdapter
from pydantic import ValidationError
from pydantic import ValidationInfo
from pydantic import field_serializer
from pydantic import model_serializer
from pydantic import model_validator
from pydantic_core import ErrorDetails
from pydantic_core import PydanticCustomError
from pydantic_core import PydanticSerializationError
from pydantic_core import to_json

from .cache import check_at_least_one

if TYPE_CHECKING:
    from pydantic.functional_validators import ModelWrapValidatorHandler  # `pydantic` 2.10 does not export it

log = logging.getLogger('datatables_backend')

#: The default largest page a request may ask for, and the most rows a request for all of them (``length`` -1) is
#: answered with.
MAX_PAGE_LENGTH = 1000
#: The ``length`` DataTables sends for every row: whenever paging is off, and for an "All" entry of ``lengthMenu``
ALL_ROWS = -1
#: The largest ``draw`` and ``length``: DataTables' own counters are 32-bit. (An order index is bounded by the
#: request's own columns.)
MAX_PAGING_NUMBER = 2**31 - 1
#: The largest ``start``: the largest whole number JavaScript holds exactly, which a client may page up to.
MAX_START = 2**53 - 1

#: The codes of a mistake the user can fix; stable, since a frontend maps them to its own messages
type ErrorCode = Literal[
    'invalid_filter',
    'invalid_character',
    'value_too_long',
    'too_many_words',
    'request_too_large',
    'invalid_date',
    'invalid_number',
    'page_out_of_range',
]
#: The same codes as a set, for an app that tells a user's mistake from its own ``query_failed`` at run time
USER_ERROR_CODES: frozenset[ErrorCode] = frozenset(get_args(cast('object', ErrorCode.__value__)))  # __value__ is Any

type Condition = Literal[
    '=',
    '!=',
    '<',
    '<=',
    '>',
    '>=',
    'between',
    '!between',
    'contains',
    '!contains',
    'starts',
    '!starts',
    'ends',
    '!ends',
    'null',
    '!null',
]


_DIGITS = re.compile(r'-?[0-9]+')


def _whole_number(value: object) -> int:
    """A JSON integer, or the digits of one (ASCII, with an optional minus) as a form carries it: what DataTables
    writes for a number (``String(n)``, dataTables.mjs:884-890). Pydantic would also read ``true`` as 1, ``1.0`` and
    ``" 1"`` as 1, which would page or sort as nobody asked (PRD-P8)."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, str) and _DIGITS.fullmatch(value):
        return int(value)
    raise ValueError('not a whole number')


#: A paging number or an order index: an integer, and never a JSON boolean, a fraction or a loosely written number
_Integer = Annotated[int, BeforeValidator(_whole_number)]


def _page_length(value: int) -> int:
    """A ``length`` from 1, or -1 for all rows: the field's bounds let 0 through, which is neither (PRD-P13)."""
    if value == 0:
        raise PydanticCustomError('page_length', 'not a page length')
    return value


def _true_or_false(value: object) -> bool:
    """A JSON boolean, or exactly the text a form carries for one: DataTables writes ``String(bool)``. Pydantic would
    also read ``yes``, ``on``, ``1`` and the like (PRD-P14)."""
    if isinstance(value, bool):
        return value
    if value in ('true', 'false'):
        return value == 'true'
    raise ValueError('not true or false')


_Boolean = Annotated[bool, BeforeValidator(_true_or_false)]


def _data(value: object) -> object:
    """A column's ``data``: text; an integer, which DataTables sends for a column that sets none, its index, as its
    decimal text (PRD-P20); an object (orthogonal data) or ``null``, which name no column, as empty text (PRD-P18,
    PRD-P21). A boolean, a fraction or a list is no ``data``."""
    if isinstance(value, bool):
        raise ValueError('not a data source')
    if isinstance(value, int):
        return str(value)
    return '' if value is None or isinstance(value, Mapping) else value


def _data_named(value: object) -> object:
    """A column's ``data`` where another parameter names it (``origData``, ``searchPanesLast``): a whole number as its
    decimal text, as ``columns[i][data]`` reads it (PRD-P20). Anything else stays as sent, so a boolean or a fraction
    is refused as no text."""
    return str(value) if isinstance(value, int) and not isinstance(value, bool) else value


#: Text naming a column's ``data``, a whole number read as its decimal text
_DataName = Annotated[str, BeforeValidator(_data_named)]


class _Model(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra='ignore')


#: The most entries one list of fixed or grouped searches holds (PRD-F46)
MAX_FIXED_SEARCHES = 64


def _term(value: str) -> str:
    """A fixed or grouped search's term: text, but not ``function``, which DataTables sends for a function the server
    cannot run (PRD-F46)."""
    if value == 'function':
        raise PydanticCustomError('search_function', 'refused')
    return value


def _column_index(value: object) -> int:
    """A grouped search's column: a request column's index, as a JSON integer or its digits in a form. That it is
    within the request's columns is checked by ``DTParams``."""
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    if isinstance(value, str) and _index(value):
        return int(value)
    raise PydanticCustomError('search_group_column', 'refused')


_Term = Annotated[str, AfterValidator(_term)]


class FixedSearch(_Model):
    """A fixed search (``search.fixed()``, ``column().search.fixed()``): its term, one more smart search (PRD-F46).
    Its ``name`` is not read."""

    term: _Term


class GroupedSearch(_Model):
    """A grouped search (``columns([a, b]).search()`` and its fixed form): a smart search over the request columns at
    these indexes (PRD-F46). The name of a fixed one is not read."""

    columns: list[Annotated[int, BeforeValidator(_column_index)]]
    term: _Term


class Search(_Model):
    """A search value: the table's global search or one column's."""

    value: str = ''
    regex: _Boolean = False
    #: Not part of the DataTables protocol: a column's multi-select may send its values as a list here; the global
    #: search refuses one
    multi_values: list[str] | None = None
    #: DataTables' fixed searches, each one more search ANDed with this one (PRD-F46)
    fixed: list[FixedSearch] = Field(default=[], max_length=MAX_FIXED_SEARCHES)
    #: DataTables 3's grouped searches, on the global search only, where DataTables sends them: a column's are refused
    groups: list[GroupedSearch] = Field(default=[], max_length=MAX_FIXED_SEARCHES)
    groupsFixed: list[GroupedSearch] = Field(default=[], max_length=MAX_FIXED_SEARCHES)

    @property
    def grouped(self) -> list[GroupedSearch]:
        """The grouped searches, then the fixed ones, in the order PRD-E3 reads them."""
        return [*self.groups, *self.groupsFixed]


#: The logics ColumnControl's controls send (decision 007), and ``''`` for none. ``greater`` to ``lessOrEqual`` are the
#: number control's.
_COLUMNCONTROL_LOGICS = frozenset([
    '', 'contains', 'notContains', 'equal', 'notEqual', 'starts', 'ends', 'empty', 'notEmpty',
    'greater', 'greaterOrEqual', 'less', 'lessOrEqual',
])  # fmt: skip

#: What a refusal of ColumnControl's part (PRD-F45), of a fixed or grouped search (PRD-F46) or of a SearchBuilder
#: array criterion (PRD-P5) says, by the error that raised it. Keyed by the kind of error, not by the field it is
#: under: ``logic`` is also SearchBuilder's group field, and ``search`` holds two of these (PRD-E4). ``too_long`` is
#: Pydantic's own: the lists of fixed and grouped searches are the protocol's only fields with a ``max_length``.
_REFUSALS = {
    'columncontrol_logic': (
        'a ColumnControl search sent a logic the server does not answer. Offer only contains, notContains, equal, '
        'notEqual, starts, ends, empty and notEmpty (a number control also greater, greaterOrEqual, less and '
        'lessOrEqual), or remove the control from the table.'
    ),
    'columncontrol_no_logic': (
        "a ColumnControl search sent a value without a logic. Send the control's logic with its value."
    ),
    'columncontrol_mask': (
        'a ColumnControl date search sent a mask that leaves out the year, month or day, but the server compares whole '
        "days. Remove the control's mask, or give it YYYY, MM and DD."
    ),
    'columncontrol_entry': (
        'a ColumnControl list holds a value that is neither text nor a whole number. Give each option a text or '
        'whole-number value.'
    ),
    'columncontrol_list': (
        'a ColumnControl list is neither an array nor an object keyed by whole-number indexes. Send an array, or an '
        'object keyed 0, 1, 2 and so on.'
    ),
    'searchbuilder_array': (
        "a SearchBuilder condition is on a column of SearchBuilder's array type, which the server does not answer. Set "
        "the column's searchBuilderType to the type the server declares for it, such as string, or remove the "
        'condition.'
    ),
    'searchbuilder_mixed_node': (
        "a SearchBuilder node holds both a group's keys (criteria, logic) and a criterion's (condition, data, "
        'origData, type, value). Send a group or a criterion, not both.'
    ),
    'search_function': 'a fixed or grouped search holds a function, which the server cannot run. Give it a text term.',
    'search_group_column': "a grouped search's columns must be indexes of the request's columns.",
    'column_groups': 'a column search holds a grouped search, which belongs under search. Send it there.',
    'too_long': (
        f'a list of fixed or grouped searches holds more than {MAX_FIXED_SEARCHES}. Set at most {MAX_FIXED_SEARCHES}.'
    ),
}


#: The parts of the date control's ``mask`` a comparison of whole days needs; the client tests each as a substring.
_DAY_MASK = ('YYYY', 'MM', 'DD')


def _refusal(kind: LiteralString) -> PydanticCustomError:
    return PydanticCustomError(kind, 'refused')


def _closed_logic(logic: str) -> str:
    if logic not in _COLUMNCONTROL_LOGICS:
        raise _refusal('columncontrol_logic')
    return logic


class ColumnControlSearch(_Model):
    """ColumnControl's column search: a value and a logic from a closed set. It sends an idle one on every request, an
    empty value with a logic other than ``empty`` and ``notEmpty``, which adds nothing, as ColumnControl itself counts
    it. An active one with no logic is refused, and so is a date comparison (a value, and a logic other than ``empty``
    and ``notEmpty``, which read no date) whose ``mask`` leaves out ``YYYY``, ``MM`` or ``DD``: the client then compares
    months, years or days of any year, the server whole days. ``type`` is read only to read the date control's
    ``mask``; any other field the client sends is ignored."""

    value: str = ''
    logic: Annotated[str, AfterValidator(_closed_logic)] = ''
    type: str = ''
    mask: str = ''

    @model_validator(mode='after')
    def _answerable(self) -> ColumnControlSearch:
        if self.value and not self.logic:
            raise _refusal('columncontrol_no_logic')
        compares = bool(self.value) and self.logic not in ('empty', 'notEmpty')
        if compares and self.type == 'date' and self.mask and not all(part in self.mask for part in _DAY_MASK):
            raise _refusal('columncontrol_mask')
        return self


def _indexed_entries(value: object) -> list[object] | None:
    """The entries of an array, or of an object keyed by index (``{"0": "a"}``, its JSON form) in index order; None for
    anything else. The object is sorted by its keys and never built by index, so a key of nine digits costs no more
    than one digit; a gap is closed up."""
    if _is_list(value):
        return value
    if not isinstance(value, Mapping):
        return None
    fields = cast('Mapping[object, object]', value)  # `isinstance` leaves its keys and values unknown
    if not all(isinstance(key, str) and _index(key) for key in fields):
        return None
    return [fields[key] for key in sorted(cast('Iterable[str]', fields), key=int)]  # every key is text, checked


def _entries(value: object) -> list[str]:
    """A ColumnControl list as the client sends it, an object keyed by index (``{"0": "a"}``), or as an array: the
    entries as text, in index order (``_indexed_entries``). An entry is text or a whole number, which reads as its
    text, since the client does not coerce an option's value."""
    entries = _indexed_entries(value)
    if entries is None:
        raise _refusal('columncontrol_list')
    if any(isinstance(entry, bool) or not isinstance(entry, (str, int)) for entry in entries):
        raise _refusal('columncontrol_entry')
    return [str(entry) for entry in entries]


_Entries = Annotated[list[str], BeforeValidator(_entries)]


class ColumnControl(_Model):
    """ColumnControl's per-column filters (PRD-F45): its search, and its list of ticked options, ``[]`` when none is."""

    search: ColumnControlSearch = ColumnControlSearch()
    list: _Entries = []


def _ungrouped(search: Search) -> Search:
    """A column's search, which holds no grouped search: DataTables sends those under ``search`` only, so one here
    would be a filter nobody reads (PRD-F46)."""
    if search.groups or search.groupsFixed:
        raise PydanticCustomError('column_groups', 'refused')
    return search


class DTColumn(_Model):
    """One column as the request describes it. The server matches its ``name`` when that names a declared column, else
    its ``data`` (PRD-P15)."""

    data: Annotated[str, BeforeValidator(_data)] = ''
    name: str = ''
    searchable: _Boolean = True
    orderable: _Boolean = True
    search: Annotated[Search, AfterValidator(_ungrouped)] = Search()
    columnControl: ColumnControl = ColumnControl()

    @property
    def key(self) -> str:
        """The request's own name for the column: ``name``, else ``data``. The plan resolves the column against the
        declared columns (PRD-P15), so this is not always the declared column's name."""
        return self.name or self.data


class DTOrder(_Model):
    """One sort instruction: an index into the request's own ``columns`` and a direction."""

    column: _Integer
    dir: Literal['asc', 'desc'] = 'asc'


def _no_condition(value: object) -> object:
    """The condition of a criterion the user has not finished, which the client sends as empty text, or as the word
    ``undefined`` in a form (DataTables 3 writes JavaScript's ``undefined`` so): no condition at all (PRD-F30)."""
    return None if value in ('', 'undefined') else value


def values_taken(condition: str) -> int:
    """How many values a SearchBuilder condition takes: none for ``null`` and ``!null``, two for ``between`` and
    ``!between``, else one."""
    return 0 if condition in ('null', '!null') else 2 if condition in ('between', '!between') else 1


def _finished(fields: Mapping[object, object]) -> bool:
    """Whether a criterion as the client sent it is finished (PRD-F30): a condition, a column, and a non-empty value
    for each value its condition takes. A ``condition`` that is not text, or a ``value`` that is not a list, counts as
    missing, and the field's own check reports it."""
    condition = _no_condition(fields.get('condition'))
    values = fields.get('value', [])
    if not isinstance(condition, str) or fields.get('origData') in (None, '') or not _is_list(values):
        return False
    needed = values_taken(condition)
    return sum(1 for value in values[:needed] if value) >= needed


def _array_criterion(value: object) -> Mapping[object, object] | None:
    """``value``, a criterion as the client sent it, if it is of SearchBuilder's ``array`` type, else None."""
    if not isinstance(value, Mapping):
        return None
    fields = cast('Mapping[object, object]', value)  # `isinstance` leaves its keys and values unknown
    return fields if fields.get('type') == 'array' else None


#: What SearchBuilder 2 (DataTables 3) writes for `&`, `<`, `>` and `"` in every value it sends (PRD-F27)
_SEARCHBUILDER_ESCAPES = {'&amp;': '&', '&lt;': '<', '&gt;': '>', '&quot;': '"'}
_SEARCHBUILDER_ESCAPE = re.compile('|'.join(_SEARCHBUILDER_ESCAPES))


def _unescaped(values: list[str]) -> list[str]:
    """SearchBuilder's values with its HTML escapes read back in one pass, so ``&amp;lt;`` is the text ``&lt;``."""
    return [_SEARCHBUILDER_ESCAPE.sub(lambda found: _SEARCHBUILDER_ESCAPES[found[0]], value) for value in values]


class BuilderCriterion(_Model):
    """A SearchBuilder condition. ``origData`` names the column; ``type`` is the client's guess and is not trusted,
    except that a finished criterion of SearchBuilder's ``array`` type is refused (PRD-P5, PRD-D7), whatever its
    condition, ``without`` included, and an unfinished ``without`` has no condition. A new criterion has no condition
    and no column yet, and the client sends it so; it is unfinished (PRD-F30), and so is one with no value for a
    condition that takes one."""

    condition: Annotated[Condition | None, BeforeValidator(_no_condition)] = None
    origData: _DataName = ''
    data: str = ''
    type: str = ''
    #: Each value with SearchBuilder 2's HTML escapes read back (PRD-F27), before PRD-F14 measures it
    value: Annotated[list[str], AfterValidator(_unescaped)] = []

    @model_validator(mode='before')
    @classmethod
    def _not_an_array(cls, value: object) -> object:
        """Refuses a finished criterion of the ``array`` type. An unfinished ``without``, SearchBuilder's one array
        condition outside the 16, is read as no condition, so that it adds nothing (PRD-F30) as the others do."""
        fields = _array_criterion(value)
        if fields is None:
            return value
        if _finished(fields):
            raise _refusal('searchbuilder_array')
        return {**fields, 'condition': None} if fields.get('condition') == 'without' else value


class BuilderGroup(_Model):
    """A SearchBuilder group: criteria and nested groups joined by AND or OR. A node that also holds a criterion's key
    is refused (PRD-P6): read as a group, its condition would add nothing, with no sign."""

    logic: Literal['AND', 'OR'] = 'AND'
    criteria: list[SearchNode] = []

    @model_validator(mode='before')
    @classmethod
    def _not_a_criterion_too(cls, value: object) -> object:
        if not BuilderCriterion.model_fields.keys().isdisjoint(_keys(value)):
            raise _refusal('searchbuilder_mixed_node')
        return value


def _keys(value: object) -> Iterable[object]:
    """The keys of ``value``, a node as the client sent it, if it is an object, else none."""
    return cast('Mapping[object, object]', value).keys() if isinstance(value, Mapping) else ()


def _node_kind(value: object) -> str | None:
    if isinstance(value, Mapping):
        fields = cast('Mapping[object, object]', value)  # `isinstance` leaves its keys and values unknown
    elif isinstance(value, (BuilderGroup, BuilderCriterion)):
        fields = vars(value)
    else:  # neither: pydantic reports it, and the request is malformed
        return None
    return 'group' if 'criteria' in fields or 'logic' in fields else 'criterion'


#: A group or a criterion, told apart by the group's own keys (both would validate a criterion's dict otherwise)
type SearchNode = Annotated[
    Annotated[BuilderGroup, Tag('group')] | Annotated[BuilderCriterion, Tag('criterion')], Discriminator(_node_kind)
]


def _pane_values(pane: object) -> list[str | None]:
    """A SearchPanes pane as the client sends it, an array or an object keyed by index (``{"0": "a"}``, its JSON form):
    the selected values in index order, each as text, ``None`` for JSON ``null`` (the empty option). A JSON number or
    boolean reads as its JSON text, as the column's declared type then reads it (PRD-F47)."""
    entries = _indexed_entries(pane)
    if entries is None:
        raise ValueError('a pane that is neither an array nor an object keyed by index')
    return [_pane_text(entry) for entry in entries]


def _pane_text(entry: object) -> str | None:
    if entry is None or isinstance(entry, str):
        return entry
    if isinstance(entry, (bool, int, float)):
        return json.dumps(entry)  # its JSON text: `true`, `0`, `1.5`
    raise ValueError('a pane value that is neither text, a number, a boolean nor null')


def _panes(value: object) -> dict[str, list[str | None]]:
    """SearchPanes' selections by pane key, checked here, not by a typed dict, so that a refusal never names a client's
    column."""
    if not isinstance(value, Mapping):
        raise ValueError('searchPanes is no object')
    fields = cast('Mapping[object, object]', value)  # `isinstance` leaves its keys and values unknown
    return {str(key): _pane_values(pane) for key, pane in fields.items()}


class PaneModes(_Model):
    """``searchPanes_options``, which SearchPanes sends on every request: a request that holds it asks for the option
    lists (PRD-R8). ``cascade`` and ``viewTotal`` also ask for each option's ``count`` under the whole request;
    ``viewCount`` changes nothing the server sends."""

    cascade: _Boolean = False
    viewCount: _Boolean = True
    viewTotal: _Boolean = False

    @property
    def counted(self) -> bool:
        """Whether the request asks for the counts under the whole request (PRD-R8)."""
        return self.cascade or self.viewTotal


#: The validation-context key of ``parse_request``'s ``max_length``, namespaced so that an app's own context does not
#: hold it by accident
_MAX_LENGTH = 'datatables_backend.max_length'


class DTParams(_Model):
    """A parsed DataTables request. Validated, by ``parse_request`` or any other way, its ``order`` indexes are within
    its ``columns`` and its ``length`` is -1 (all rows) or from 1 to ``MAX_PAGE_LENGTH``, or to the ``max_length``
    ``parse_request`` was given, which ``fetch`` holds all rows to as well. ``model_construct``,
    ``model_copy(update=...)`` and assigning a field do not validate, and such an instance stays unchecked when it is
    validated again or is a field of another model.

    Two requests are equal only when they were also read with the same maximum: one read with ``max_length=50`` is
    not equal to the same request read with the default, since all rows are answered differently."""

    #: Bounds on the field, not in an alias: after `_Integer`'s validator, an alias's bounds reach the JSON schema as
    #: `ge` and `le`, which JSON Schema does not know. The schema of `length` reads from -1 (all rows): it does not
    #: say that 0 is refused, which only an `anyOf` could
    draw: _Integer = Field(default=0, ge=0, le=MAX_PAGING_NUMBER)
    start: _Integer = Field(default=0, ge=0, le=MAX_START)
    length: Annotated[_Integer, AfterValidator(_page_length)] = Field(default=10, ge=ALL_ROWS, le=MAX_PAGING_NUMBER)
    columns: list[DTColumn] = []
    order: list[DTOrder] = []
    search: Search = Search()
    searchBuilder: BuilderGroup | None = None
    #: SearchPanes' selections by pane key, the ``data`` of a request column (PRD-F47); an empty pane selects nothing
    searchPanes: Annotated[dict[str, list[str | None]], BeforeValidator(_panes)] = {}
    #: Present on every SearchPanes request; it asks for the option lists (PRD-R8)
    searchPanes_options: PaneModes | None = None
    #: The pane SearchPanes changed last, by its key in ``searchPanes``: its own selection is left out of its counts
    #: (PRD-F47, PRD-R8)
    searchPanesLast: _DataName | None = None
    #: The largest ``length`` the request was read with, which ``fetch`` holds a request for all rows to (PRD-P13)
    _max_length: int = PrivateAttr(default=MAX_PAGE_LENGTH)

    @model_validator(mode='wrap')
    @classmethod
    def _bounded(cls, value: object, handler: ModelWrapValidatorHandler[DTParams], info: ValidationInfo) -> DTParams:
        """Refuses an order index, then a grouped search's column, outside the request's columns, then a ``length``
        over the limit: the one ``parse_request`` passes in the validation context, else ``MAX_PAGE_LENGTH``. All are
        checked once every field
        is valid, so a field's own refusal comes first, whoever validates the request. A ``DTParams`` instance is
        returned as it is, unchecked: one that was validated was checked then, against the limit it was read with; one
        made by ``model_construct``, ``model_copy(update=...)`` or assigning a field stays unchecked."""
        if isinstance(value, DTParams):
            return handler(value)
        params = handler(value)
        _within_the_columns(params)
        # An app's own context, of any type, reaches here when the app validates a request's data as DTParams, or as a
        # DTParams field of a model of its own, with a context
        context = cast('object', info.context)  # typed `Any | None`: whatever the validating code passed
        max_length = MAX_PAGE_LENGTH
        if isinstance(context, dict):
            # only `parse_request` sets this key, with a checked `int`; `isinstance` leaves a dict's items unknown
            max_length = cast('dict[str, int]', context).get(_MAX_LENGTH, MAX_PAGE_LENGTH)
        if params.length > max_length:
            raise PydanticCustomError(
                'page_too_long',
                'Invalid length parameter: at most {max_length} rows per request.',
                {'max_length': max_length},
            )
        params._max_length = max_length
        return params

    @property
    def max_length(self) -> int:
        """The most rows this request may be answered with: the ``max_length`` ``parse_request`` read it with, else
        ``MAX_PAGE_LENGTH``. ``fetch`` holds a request for all rows (``length`` -1) to it."""
        return self._max_length


def _within_the_columns(params: DTParams) -> None:
    """Refuses an order index, then a grouped search's column index, outside the request's columns: only an
    integration bug names a column the request does not hold."""
    if any(not 0 <= item.column < len(params.columns) for item in params.order):
        raise PydanticCustomError(
            'order_column', "Invalid order parameter: column must be the index of one of the request's columns."
        )
    if any(index >= len(params.columns) for group in params.search.grouped for index in group.columns):
        raise PydanticCustomError(
            'group_column',
            "Invalid search parameter: a grouped search's columns must be indexes of the request's columns.",
        )


class PaneOption(_Model):
    """One entry of an option list (PRD-R8): a distinct value of the column and the rows that hold it. ``value`` is
    the value's text, ``None`` for the empty entry; ``label`` is that text HTML-escaped, as SearchPanes inserts it into
    the page as HTML."""

    label: str
    value: str | None
    total: int
    count: int


class PaneLists(_Model):
    """The option lists of an answer, keyed by the ``data`` of each request column that has one (PRD-R8)."""

    options: dict[str, list[PaneOption]] = {}


class ListOption(_Model):
    """One entry of a ColumnControl or SearchBuilder option list (PRD-R8): a distinct value of the column, with no
    counts, which neither client reads. ``value`` is the value's text; ``label`` is that text HTML-escaped. The empty
    entry of a ColumnControl list is ``{label: '', value: ''}``."""

    label: str
    value: str


class BuilderLists(_Model):
    """SearchBuilder's option lists, keyed by the ``data`` of each request column that has one (PRD-R8)."""

    options: dict[str, list[ListOption]] = {}


class DTResponse(_Model):
    """The answer DataTables expects. ``errorCode`` says which kind of failure ``error`` reports.

    The library answers a mistake the user can fix with one of eight codes: ``invalid_character`` (a control
    character, which the user cannot see, in a search or filter value), ``value_too_long`` (a value of more than
    255 code points), ``too_many_words`` (search text of more than 16 words), ``request_too_large`` (a request of
    more than 960 conditions: words times columns searched, values and ranges), ``invalid_date`` (a date it cannot
    read, or a day after the last day there is), ``invalid_number`` (a number it cannot read, or one outside the
    column's range), ``page_out_of_range``, and ``invalid_filter`` for any other. ``error`` says what is wrong and what
    to do about it. ``query_failed`` is only ever set by an app, through ``DTResponse.query_failed``.

    The list is closed: a release answers only the codes its documentation lists, and from 1.0.0 a code is added only
    in a major release, whose notes say so. A client that reads a code it does not know treats it as a refusal of the
    request and shows ``error``.
    """

    #: The app builds the answer, so a name it does not have is the app's mistake (`error_code=`, the name before 0.5.0,
    #: or `records_total=`), refused, unlike a request's unknown key (PRD-R5)
    model_config: ClassVar[ConfigDict] = ConfigDict(extra='forbid')

    draw: int
    recordsTotal: int = 0
    recordsFiltered: int = 0
    #: True when ``recordsFiltered`` is a table's ``max_filtered_count`` and more rows match, False when it counts every
    #: match; set only by a table built with ``max_filtered_count``, on an answer that carries its counts (PRD-C20), and
    #: left out of every dump when unset
    recordsFilteredBounded: bool | None = None
    #: `Any`, not `object`, like `to_dict`: an app's own rows (`list[dict[str, str]]`, say) must be accepted, and its
    #: values read, without a cast
    data: list[dict[str, Any]] = []  # pyright: ignore[reportExplicitAny]  # an app's own rows, as above
    error: str | None = None
    errorCode: ErrorCode | Literal['query_failed'] | None = None
    #: SearchPanes' option lists, when the request asks for them (PRD-R8); each list field is left out of every dump
    #: when unset
    searchPanes: PaneLists | None = None
    #: ColumnControl's option lists, keyed by the request column's ``name``, else its ``data`` (PRD-R8)
    columnControl: dict[str, list[ListOption]] | None = None
    #: SearchBuilder's option lists, when the table is built with ``searchbuilder_options=True`` (PRD-R8)
    searchBuilder: BuilderLists | None = None

    #: No return type, as for ``_leave_out_unset``: Pydantic would document it in place of the field's own
    @field_serializer('data', mode='wrap')
    def _binary_as_text(self, data: list[dict[str, object]], handler: SerializerFunctionWrapHandler):
        """The rows with every binary value (``bytes``, ``bytearray``, ``memoryview``) as text, inside lists, tuples,
        sets and mappings (their keys too) (``_readable``), in every dump, ``to_dict()`` too, after every backend and
        row hook. ``data`` itself keeps what the rows hold. The rows are walked once, before Pydantic writes them: a
        second pass after a failed one would find a one-shot iterator of a row hook already spent. Pydantic's
        ``handler`` writes them, so a dump's ``include`` and ``exclude`` inside ``data`` still apply.

        Raises:
            TypeError: in a JSON dump, a value no JSON can hold, naming its column, its type and the fix (PRD-R1);
                Pydantic reports it inside its own ``PydanticSerializationError``. Any other failure, such as one inside
                a serializer of the app's own model, is Pydantic's own, unchanged.
        """
        rows = readable_rows(data)
        try:
            return cast('object', handler(rows))
        except (PydanticSerializationError, UnicodeDecodeError) as error:  # UnicodeDecodeError: bytes inside a model
            unwritable = unwritable_cell(rows) if no_json_form(error) else None
            if unwritable is None:  # raised for another reason, which is Pydantic's to report
                raise
            column, value = unwritable
            raise TypeError(
                f'The column "{column}" holds a {type(value).__qualname__}, which no JSON can hold. Cast the column in '
                'SQL (or the field in the index or collection) to a type the database writes as text or a number, or '
                'shape the value with RowHooks(shape=...).'
            ) from None

    @classmethod
    def query_failed(cls, draw: int, message: str = 'The table query failed.') -> DTResponse:
        """The conventional answer for a failure that is not the user's, for an app that catches one."""
        return cls(draw=draw, error=message, errorCode='query_failed')

    def to_dict(self) -> dict[str, Any]:  # pyright: ignore[reportExplicitAny]  # its rows are `data`'s, read as `Any`
        """The JSON object DataTables reads, as the Python values ``model_dump_json()`` writes (PRD-R5): a date as its
        ISO text, a ``Decimal`` as text, NaN as ``None``, so any JSON encoder sends what a FastAPI route annotated
        ``-> DTResponse`` sends. ``data`` keeps the rows' own values; ``model_dump()`` gives them too, but for binary
        values, which every dump writes as text (PRD-R1). Unset ``recordsFilteredBounded``, ``error``, ``errorCode``
        and option lists are left out. A value ``None`` inside them stays: the empty entry of an option list has the
        ``value`` ``null``.

        Raises:
            pydantic_core.PydanticSerializationError: a value of a row that no JSON can hold, naming its column, its
                type and the fix (PRD-R1).
        """
        return self.model_dump(mode='json')

    #: No return type: Pydantic would document it in place of the model's fields, in the OpenAPI answer too
    @model_serializer(mode='wrap')
    def _leave_out_unset(self, handler: SerializerFunctionWrapHandler):
        """Every dump, and so a route annotated ``-> DTResponse``, leaves out an unset field of ``_UNSET_LEFT_OUT``."""
        dumped = cast('dict[str, object]', handler(self))
        return {key: value for key, value in dumped.items() if value is not None or key not in _UNSET_LEFT_OUT}


#: A binary value, as classes and as the set of their types, and what ``_readable`` changes or looks into
_BINARY = (bytes, bytearray, memoryview)
_BINARY_TYPES = frozenset(_BINARY)
_WALKED = (*_BINARY, dict, list, tuple, set, frozenset)


def readable_rows(rows: list[dict[str, object]]) -> list[dict[str, object]]:
    """``_readable`` for the rows of an answer. A row's keys are the names the table declares, so a row of plain
    values, the most common one, is looked at once, by its values alone."""
    return [
        cast('dict[str, object]', _readable_mapping(cast('dict[object, object]', row)))
        if any(isinstance(each, _WALKED) for each in row.values())
        else row
        for row in rows
    ]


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
            items = cast('list[object] | tuple[object, ...] | set[object] | frozenset[object]', value)
            read = [_readable(each) for each in items]
            if all(new is old for new, old in zip(read, items, strict=True)):
                return items
            return tuple(read) if isinstance(items, tuple) else read
        case _:
            return value


def _readable_mapping(mapping: dict[object, object]) -> dict[object, object]:
    """``_readable`` for a mapping: itself when it holds no binary value, and also when two of its keys would read
    alike once binary keys are text. A key that is not UTF-8 (``{b'\\xff': 1, 'ff': 2}``) then fails the JSON dump,
    naming the column, where hex would drop an entry; a UTF-8 key (``{b'a': 1, 'a': 2}``) is merged as Pydantic writes
    it. Its keys are looked at by their type alone."""
    if _BINARY_TYPES.isdisjoint(map(type, mapping)) and not any(isinstance(each, _WALKED) for each in mapping.values()):
        return mapping
    changed = {_readable(key): _readable(each) for key, each in mapping.items()}
    if len(changed) < len(mapping):
        return mapping
    pairs = zip(changed.items(), mapping.items(), strict=True)
    unchanged = all(new_key is key and new is each for (new_key, new), (key, each) in pairs)
    return mapping if unchanged else changed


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
        found = (_unwritable_value(each) for each in _inside(cell))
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


#: The fields of an answer every dump leaves out when they are unset
_UNSET_LEFT_OUT = ('recordsFilteredBounded', 'error', 'errorCode', 'searchPanes', 'columnControl', 'searchBuilder')


class DataTablesError(Exception):
    """The base of every exception the library raises for its own reasons: ``MalformedRequestError``,
    ``PartialResultError`` and ``SchemaError``, which keep ``ValueError`` and ``RuntimeError`` as bases too. An app
    catches them all with one ``except DataTablesError``; a database's or a client's own error is not one."""


class MalformedRequestError(DataTablesError, ValueError):
    """The request is not a DataTables request the library can read. The message names a request parameter, never
    the client's key or value.

    ``draw`` is the request's own when that part of it could be read, so the answer can still be matched to the
    request; None otherwise. ``parse_request`` logs each one once, under ``event``: ``datatables_request_malformed``,
    or ``datatables_length_refused`` for a page longer than the caller allows. ``parameter`` is the request parameter
    the message names, if it names one.
    """

    draw: int | None = None
    event: str = 'datatables_request_malformed'
    parameter: str | None = None


class InvalidFilterError(ValueError):
    """The user's filter cannot be answered. The message is written for the user and never quotes what they typed.

    ``code`` is the answer's ``errorCode``, ``step`` its place in the order that decides which of a request's
    mistakes is answered (lowest first), ``event`` the fixed name it is logged under, and ``column`` the declared
    name of the column it is about, if the log may name one. The library raises it for the mistakes it knows, each
    with its event; it is not for an app to raise, so none of the three has a default.
    """

    def __init__(self, reason: str, *, code: ErrorCode, step: int, event: str, column: str | None = None) -> None:
        super().__init__(reason)
        self.code: ErrorCode = code
        self.step: int = step
        self.event: str = event
        self.column: str | None = column


class PartialResultError(DataTablesError, RuntimeError):
    """A search answer does not cover every shard, or its shard information cannot be read."""


class SchemaError(DataTablesError, RuntimeError):
    """The table's declaration cannot be served (a column the source lacks, analysed text declared orderable): the
    server's mistake, not the user's, raised when the table is built, or, for a table whose source comes with the
    request (a ``DjangoTable``'s QuerySet), when that source is passed."""


#: The most digits of a list index in a flat key (PRD-P7): it bounds the indexes a key may hold
_MAX_INDEX_DIGITS = 9
#: A key and a value: an item of a list of pairs
_PAIR = 2
_HEAD = re.compile(r'[^.\[\]]*')
#: The segments after a request key's head: `[part]` and `.part`, a bracket segment holding no `.` (PRD-P7)
_SEGMENTS = re.compile(r'(?:\[[^.\[\]]*\]|\.[^.\[\]]+)*')
_PART = re.compile(r'\[([^.\[\]]*)\]|\.([^.\[\]]+)')
#: The one request parameter whose first segment is a column's `data` as sent, dots and digits included (PRD-P7)
_KEYED_BY_DATA = 'searchPanes'

#: What a caller hands ``parse_request``: its keys and values are whatever the caller passes, not only text
#: (SPEC-P6.3). A multi-dict of form fields is a ``Mapping`` too.
type _Request = Mapping[str, object] | Iterable[tuple[str, object]]
#: The decoded request as it is built from flat keys: scalars, lists and dicts that hold the same
type _Tree = dict[str, object]


class _MultiDict(Protocol):
    """A multi-dict of form fields (Starlette, Werkzeug, Django): every value of a repeated key."""

    def getlist(self, key: str, /) -> list[object]: ...

    def __iter__(self) -> Iterator[str]: ...


def _is_multi(data: object) -> TypeGuard[_MultiDict]:
    """Whether ``data`` is a multi-dict, which is anything with ``getlist`` (the Protocol states what is then read)."""
    return hasattr(data, 'getlist')


def _is_list(value: object) -> TypeGuard[list[object]]:
    """Whether ``value`` is a list. ``isinstance`` alone leaves its items unknown to the type checker."""
    return isinstance(value, list)


def _is_tree(value: object) -> TypeGuard[_Tree]:
    """Whether ``value`` is a dict of the tree ``_unflatten`` builds, whose keys are text (a request key, or a part of
    one). ``isinstance`` alone leaves its keys and values unknown to the type checker."""
    return isinstance(value, dict)


def parse_request(data: _Request, *, max_length: int = MAX_PAGE_LENGTH) -> DTParams:
    """Read a DataTables request.

    ``data`` is either the decoded JSON object a table posts (``ajax.submitAs: 'json'``), or flat
    parameters, as a mapping, a multi-dict (anything with ``getlist``, whose every value is read) or key-value pairs
    (a query string or form with repeated ``key[]`` entries). Flat keys
    may be bracketed, as DataTables' default encoding sends them (``columns[0][search][value]``), dotted
    (``columns[0].search.value``, as spring-data-jpa-datatables reads them, or ``columns.0.search.value``), or mixed.
    A flat key is the request's own when its name before the first ``.``, ``[`` or ``]`` is a request parameter
    (``draw``, ``start``, ``length``, ``columns``, ``order``, ``search``, ``searchBuilder``, ``searchPanes``,
    ``searchPanes_options``, ``searchPanesLast``). Any other key, such as DataTables'
    cache-buster ``_`` or an app's own ``ajax.data`` keys, is ignored, so an app key must not begin
    with one of those names followed by ``.`` or ``[``. A request key must be ``[part]`` and ``.part`` segments, a
    bracket segment holding no ``.``; an index is ``0`` or at most 9 ASCII digits without a leading zero, and ``[]``
    appends a value, never a field. The first segment under ``searchPanes`` is a column's ``data`` as sent, dots and
    digits included (``searchPanes[user.name][0]``, ``searchPanes[1][0]``), but no ``[`` or ``]`` (PRD-P7).

    SearchPanes' selections are read (PRD-F47): ``searchPanes[<data>]`` as values, an array or an object keyed by index,
    of text, numbers, booleans or ``null``; ``searchPanes_null`` is ignored like any other key, as the value
    decides, and ``searchPanes_options`` asks for the option lists (PRD-R8), with ``cascade`` or ``viewTotal`` also
    for the counts under the whole request, which leave out the selection of the pane ``searchPanesLast`` names in its
    own list. An option that is neither ``true`` nor ``false``, and a ``searchPanesLast`` that is neither text nor a
    whole number (read as its decimal text, as ``origData`` and ``columns[i][data]`` are, PRD-P20), are refused.

    DataTables' fixed and grouped searches are read (PRD-F46): ``search[fixed]`` and ``columns[i][search][fixed]`` as
    terms, ``search[groups]`` and ``search[groupsFixed]`` as terms over request column indexes. A term ``function``
    (how DataTables sends a function), a group's column that is not the index of a request column, more than 64
    entries in one list, and a grouped search under a column raise ``MalformedRequestError``.

    ColumnControl's per-column part is read (PRD-F45): ``columns[i][columnControl][search]`` as a value and a logic, and
    ``columns[i][columnControl][list]`` as text entries, as JSON or as a form; its idle search and empty list add
    nothing. A logic outside the closed set, a value with no logic, a date comparison whose mask leaves out the
    year, month or day, and a list entry that is neither text nor a whole number are refused, each with a message that
    says what to change.

    Raises:
        MalformedRequestError: the request holds no DataTables parameter (an empty one, or DataTables 1.9's form), or
            the structure, a request key's shape, a paging number, or the page length is wrong, or a
            filter the library does not answer is sent, or an ``order`` entry points outside the request's columns.
            Also a request of more than 1,024 columns or 32,768 values (PRD-P22), refused before any part is read.
            The message names the request parameter where it can, and never quotes the request's keys or values.
            It carries the request's ``draw`` when that could be read, and is logged once, as a WARNING.
        TypeError: ``max_length`` is not an ``int``, or is a ``bool``: the server's mistake, raised before the request
            is read.
        ValueError: ``max_length`` is below 1, which would refuse every page; the server's mistake too.
    """
    max_length = check_at_least_one('max_length', max_length, 'the most rows a page may ask for')
    request: _Request = data
    # `data` is checked as an `object` to be iterable: the annotation does not stop a caller passing anything
    if not isinstance(data, Mapping) and not _is_multi(data) and isinstance(cast('object', data), Iterable):
        request = list(data)  # pairs may be an iterator, and a refusal reads them again for the draw
    try:
        try:
            return _parse(request, max_length)
        except RecursionError:  # flat keys or a JSON body nested deeper than Python walks: no request has that
            raise _malformed() from None
    except MalformedRequestError as exc:
        exc.draw = _draw(request)
        log.warning(exc.event, extra={'parameter': exc.parameter})
        raise


def _malformed(parameter: str | None = None, fix: str | None = None) -> MalformedRequestError:
    """The refusal that names ``parameter``, a request parameter and so never the client's text, or none, and says
    what to send (``fix``) where that is known."""
    if not parameter:
        text = 'The table request is malformed.'
    else:
        text = f'Invalid {parameter} parameter: {fix}' if fix else f'Invalid {parameter} parameter.'
    refusal = MalformedRequestError(text)
    refusal.parameter = parameter
    return refusal


#: The number a request parameter may hold, from and to (PRD-P9, PRD-P10, PRD-P13)
_RANGES = {'draw': (0, MAX_PAGING_NUMBER), 'start': (0, MAX_START), 'length': (1, MAX_PAGING_NUMBER)}
#: What a field of the protocol must be, named by the protocol's own field names and never by a client's key
_FIELDS = {
    'column': 'column must be a whole number.',
    'dir': 'dir must be asc or desc.',
    'searchable': 'searchable must be true or false.',
    'orderable': 'orderable must be true or false.',
    'regex': 'regex must be true or false.',
    'data': 'data must be text, a whole number, an object or null.',
    'term': 'term must be text.',
}
#: The same under ``searchBuilder``, whose criterion's ``data`` takes text only, not a column's other forms
_CRITERION_FIELDS = {**_FIELDS, 'data': 'data must be text.'}


def _what_to_send(error: ErrorDetails) -> str | None:
    """What a request parameter or one of its fields must be, for the first error of a validation, or None where
    nothing is said beyond the parameter. The field is named only if it is one of the protocol's (``_FIELDS``)."""
    if error['type'] in _REFUSALS:
        return _REFUSALS[error['type']]
    where = tuple(error['loc'])
    if len(where) == 1 and where[0] in _RANGES:
        if error['type'] in ('greater_than_equal', 'less_than_equal', 'page_length'):
            low, high = _RANGES[where[0]]
            every = '-1 for all rows, or ' if where[0] == 'length' else ''
            return f'send {every}a whole number from {low} to {high}.'
        return 'send a whole number, as DataTables does.'
    fields = _CRITERION_FIELDS if where and where[0] == 'searchBuilder' else _FIELDS
    return fields.get(where[-1]) if where and isinstance(where[-1], str) else None


def _parse(data: _Request, max_length: int) -> DTParams:
    # `_is_flat` is False only for a mapping (pairs and multi-dicts are always flat); its keys stay as sent, text or not
    body = _unflatten(_counted(data)) if _is_flat(data) else dict(cast('Mapping[str, object]', data))
    if not body.keys() & DTParams.model_fields.keys():  # empty, or another protocol (e.g. DataTables 1.9's sEcho)
        raise MalformedRequestError(
            'The table request holds no DataTables parameter: send them as a JSON object or as a form.'
        )
    _within_size(body)
    _encodable(body)
    return _validated(body, max_length)


#: The most columns a request holds (PRD-P22): above the 960 PRD-C17's budget lets one word cover
_MAX_COLUMNS = 1024
#: The most values a request holds under its request parameters, each object, list and value at any depth counting one
#: (PRD-P22): 1,024 columns as DataTables 3.1.8 sends them with a ColumnControl search and list, ordered by each, are
#: 16,388, so this leaves room for longer lists
MAX_VALUES = 32_768


def _within_size(body: _Tree) -> None:
    """Raise ``MalformedRequestError`` for a request of more than ``_MAX_COLUMNS`` columns or ``MAX_VALUES`` values,
    before a model is built for any part of it: each column, order entry, criterion or selection is one, and without
    this bound memory grew about 600 times the size of a JSON body (PRD-P22). Keys that are not request parameters
    are not counted (PRD-P3)."""
    columns = body.get('columns')
    if isinstance(columns, list | tuple) and len(cast('list[object] | tuple[object, ...]', columns)) > _MAX_COLUMNS:
        raise _malformed('columns', f'the request holds more than {_MAX_COLUMNS} columns. Send at most {_MAX_COLUMNS}.')
    counted = _count([value for key, value in body.items() if key in DTParams.model_fields])
    if counted > MAX_VALUES:
        raise _too_large()


#: The most segments a flat key holds (PRD-P22): DataTables' deepest, a SearchBuilder criterion's at the 8 levels
#: PRD-F38 allows, holds about 20
_MAX_SEGMENTS = 64
#: The longest flat key under a request parameter, in characters (PRD-P22): DataTables' longest, a SearchBuilder
#: criterion's at 8 levels, is about 130, and a SearchPanes key holds a column's `data`
_MAX_KEY_LENGTH = 1024


def _counted(data: _Request) -> list[tuple[object, object]]:
    """A flat request's pairs, refused before they are put together when the keys under a request parameter hold more
    than ``MAX_VALUES`` segments that each could build an object or a value (PRD-P22): a key's segments past those it
    shares with the key before it, since the shared ones are built once (DataTables sends a column's keys together).
    A key of another shape is left to ``_add``, which refuses it."""
    pairs = list(_items_of(data))
    counted = 0
    previous: list[str] = []
    previous_key: object = None
    for key, raw in pairs:
        path = previous if key == previous_key else _segments(key)  # a key repeated in a row is read once
        previous_key = key
        if len(path) > _MAX_SEGMENTS:
            raise _malformed(path[0], f'a key holds more than {_MAX_SEGMENTS} parts. Send at most {_MAX_SEGMENTS}.')
        shared = next((index for index, (a, b) in enumerate(zip(previous, path, strict=False)) if a != b), None)
        built = len(path) - (min(len(previous), len(path)) if shared is None else shared)
        values = max(len(raw), 1) if _is_list(raw) else 1  # an empty list is one pair all the same
        counted += (
            max(built, 1) + values - 1 if path else 0
        )  # each pair is one or more, its first value in its last part
        previous = path
        if counted > MAX_VALUES:
            raise _too_large()
    return pairs


def _segments(key: object) -> list[str]:
    """The segments of a flat key under a request parameter (``columns[0][data]`` has three), else none; a key of that
    parameter that is malformed counts as one segment of its own."""
    if not isinstance(key, str) or _head(key) not in DTParams.model_fields:
        return []
    if len(key) > _MAX_KEY_LENGTH:  # before it is split: the split's cost grows with the key
        raise _malformed(
            _head(key), f'a key is longer than {_MAX_KEY_LENGTH} characters. Send at most {_MAX_KEY_LENGTH}.'
        )
    try:
        path = _path(key)
    except MalformedRequestError:  # refused by `_add` in its turn, as every key is read
        return [key]
    return path or []


def _too_large() -> MalformedRequestError:
    return MalformedRequestError(
        f'The table request is too large: it holds more than {MAX_VALUES} values. Send fewer columns, order entries '
        'or filter values.'
    )


def _count(values: list[object]) -> int:
    """The objects, lists and values in ``values`` at any depth, counting stopped once past ``MAX_VALUES``."""
    counted = len(values)
    while values and counted <= MAX_VALUES:
        node = values.pop()
        if isinstance(node, dict | list | tuple):  # a caller in the process may pass a tuple, which Pydantic reads
            inner = cast('dict[object, object] | list[object] | tuple[object, ...]', node)
            counted += len(inner)
            if counted <= MAX_VALUES:  # a larger object or list is not copied
                values.extend(inner.values() if isinstance(inner, dict) else inner)
    return counted


def _encodable(body: _Tree) -> None:
    """Raise ``MalformedRequestError`` for a body no driver can take: a lone surrogate, or something that is no JSON."""
    try:
        _ = json.dumps(body, ensure_ascii=False).encode()  # raises for what it cannot encode
    except (UnicodeEncodeError, TypeError, ValueError):  # a lone surrogate (no driver can encode it), or no JSON
        raise _malformed() from None


#: The parameter and the log event of each refusal of `DTParams._bounded`, by its error type
_BOUNDS = {
    'order_column': ('order', 'datatables_request_malformed'),
    'group_column': ('search', 'datatables_request_malformed'),
    'page_too_long': ('length', 'datatables_length_refused'),
}


def _validated(body: _Tree, max_length: int) -> DTParams:
    """``body`` as ``DTParams``, its ``length`` at most ``max_length``. Raises ``MalformedRequestError`` naming the
    request parameter that failed and, where known, what to send for it."""
    try:
        return DTParams.model_validate(body, context={_MAX_LENGTH: max_length})
    except ValidationError as exc:
        first = exc.errors()[0]
        if first['type'] in _BOUNDS:  # DTParams' own check, whose message names its parameter (its `loc` is empty)
            refusal = MalformedRequestError(first['msg'])
            refusal.parameter, refusal.event = _BOUNDS[first['type']]
            raise refusal from None
        # The request parameter, and a field of the protocol's own under it: the path is otherwise the client's key
        where = first['loc']
        raise _malformed(str(where[0]) if where else None, _what_to_send(first)) from None


_DRAW: TypeAdapter[int] = TypeAdapter(Annotated[_Integer, Field(ge=0, le=MAX_PAGING_NUMBER)])


def _draw(data: object) -> int | None:
    """The request's ``draw`` when it alone reads as a valid one, whatever else is wrong with the request."""
    values = _draw_values(data)
    if values is None:
        return None
    return _valid_draw(values)


def _draw_values(data: object) -> list[object] | None:
    """The values the request holds for ``draw``, as its shape gives them: a multi-dict's ``getlist``, a mapping's one
    value (or the list of a flat key), the pairs of a list that are named ``draw``; None for any other request."""
    if _is_multi(data):
        return data.getlist('draw')
    if isinstance(data, Mapping):
        fields = cast('Mapping[str, object]', data)  # `Mapping` alone leaves its keys and values unknown
        raw = fields.get('draw')
        # Among flat keys a list is the values of one key (as urllib's parse_qs gives them)
        return raw if _is_list(raw) and _is_flat(fields) else [raw]
    if _is_list(data):
        return [pair[1] for pair in data if _is_pair(pair) and pair[0] == 'draw']
    return None


def _valid_draw(values: list[object]) -> int | None:
    """The one value of ``draw`` when there is exactly one and it reads as a valid draw, else None."""
    if len(values) != 1 or values[0] is None:
        return None
    try:
        return _DRAW.validate_python(values[0])
    except ValidationError:
        return None


def _is_pair(item: object) -> TypeGuard[tuple[object, object] | list[object]]:
    """Whether ``item`` is a key and a value: a tuple or a list of two. ``isinstance`` alone leaves its items unknown
    to the type checker."""
    return isinstance(item, (tuple, list)) and len(cast('tuple[object, ...] | list[object]', item)) == _PAIR


def _is_flat(data: _Request) -> bool:
    if _is_multi(data) or not isinstance(data, Mapping):  # a multi-dict of form fields, or pairs
        return True
    keys = cast('Mapping[object, object]', data)  # a caller's keys are whatever it sent, not only text (SPEC-P6.3)
    return any(isinstance(key, str) and _head(key) in DTParams.model_fields and _head(key) != key for key in keys)


def _head(key: str) -> str:
    return cast('re.Match[str]', _HEAD.match(key)).group()


def _path(key: str) -> list[str] | None:
    """``columns[0][search][value]``, ``columns[0].search.value`` or ``columns.0.search.value`` as its parts.

    None for a key that is not the request's own; a request key of any other shape is refused.
    """
    head = _head(key)
    if head not in DTParams.model_fields:
        return None
    data, rest = _data_segment(head, key[len(head) :])
    if not _SEGMENTS.fullmatch(rest):
        raise _malformed(head)
    parts = cast('list[tuple[str, str]]', _PART.findall(rest))  # `findall` is typed `list[Any]`: two groups
    return [head, *data, *(dotted or bracketed for bracketed, dotted in parts)]


def _data_segment(head: str, rest: str) -> tuple[list[str], str]:
    """The first segment of a ``searchPanes`` key, a column's ``data`` as sent (``user.name``, ``0``), and the rest of
    the key; for any other key no segment and all of it. A ``[`` or ``]`` cannot be told from the key's own brackets,
    so a ``data`` holding one is refused."""
    if head != _KEYED_BY_DATA or not rest.startswith('['):
        return [], rest
    end = rest.find(']')
    if end < 0 or '[' in rest[1:end]:
        raise _malformed(head)
    return [rest[1:end]], rest[end + 1 :]


def _unflatten(pairs: list[tuple[object, object]]) -> _Tree:
    """The pairs of ``{'columns[0][data]': 'a'}`` or ``{'columns.0.data': 'a'}`` as ``{'columns': [{'data': 'a'}]}``.

    A ``key[]`` repeated is a list. Keys that are not the request's own are left out.
    """
    root: _Tree = {}
    for key, run in groupby(pairs, key=_first):  # a key repeated in a row (`key[]`) is put together once
        _add(root, key, [raw for _, raw in run])
    # The keys of root are request parameters, never indexes; those of `searchPanes` are columns' `data`, which stay
    # keys even when every one is a number, as they are under a JSON body
    return {key: _keyed(value) if key == _KEYED_BY_DATA else _lists(value) for key, value in root.items()}


def _items_of(data: _Request) -> Iterable[tuple[object, object]]:
    """The key-value pairs of a flat request: every value of a repeated key of a multi-dict, the items of a mapping, or
    the pairs of a list. A decoded JSON list of anything else, or a value that is no list at all, is refused."""
    if _is_multi(data):  # a multi-dict (Starlette, Werkzeug, Django): every value of a repeated key
        return _multi_items(data)
    if isinstance(data, Mapping):
        return cast('Mapping[object, object]', data).items()  # keys are whatever the caller sent (SPEC-P6.3)
    if not _is_list(data) or not all(_is_pair(item) for item in data):
        raise _malformed()
    return cast('list[tuple[object, object]]', data)  # each item is a pair, tuple or list (`_is_pair`), only unpacked


def _multi_items(data: _MultiDict) -> list[tuple[object, object]]:
    """Every key-value pair of a multi-dict, read in one pass where it offers one: Starlette's ``multi_items()``, or
    ``lists()`` (Werkzeug, Django). ``getlist`` per key scans a Starlette multi-dict's every pair, so many keys cost
    keys times pairs."""
    multi_items = getattr(data, 'multi_items', None)
    if callable(multi_items):
        return list(cast('Iterable[tuple[object, object]]', multi_items()))
    lists = getattr(data, 'lists', None)
    if callable(lists):
        return [
            (key, value) for key, values in cast('Iterable[tuple[object, list[object]]]', lists()) for value in values
        ]
    return [(key, value) for key in data for value in data.getlist(key)]


def _first(pair: tuple[object, object]) -> object:
    return pair[0]


def _add(root: _Tree, key: object, raws: list[object]) -> None:
    """Put the values of one flat key, sent ``raws`` times in a row, into ``root``, under its path; a key that is not
    the request's own is left out. Raises ``MalformedRequestError`` for a key that is no text, and as ``_path``,
    ``_values_of`` and ``_assign`` do."""
    if not isinstance(key, str):
        raise _malformed()
    path = _path(key)
    if path is None:
        return
    _assign(root, path, [value for raw in raws for value in _values_of(key, raw, path)])


def _values_of(key: str, raw: object, path: list[str]) -> list[object]:
    """The values one flat key holds: a list is its values, anything else is one. Raises ``MalformedRequestError`` for
    an empty list under a single-value key, and for an object among the values (JSON and form mixed)."""
    if _is_list(raw) and not raw and not key.endswith('[]'):  # no value for a single-value key
        raise _malformed(path[0])
    values = raw if _is_list(raw) else [raw]
    if any(isinstance(value, dict) for value in values):  # an object among flat keys: JSON and form mixed
        raise _malformed(path[0])
    return values


def _descend(node: _Tree, path: list[str]) -> _Tree:
    """The dict at the end of ``path`` below ``node``, creating each part that is missing. Raises
    ``MalformedRequestError`` for a part that already holds something that is no dict."""
    for part in path:
        child = node.setdefault(part, dict[str, object]())
        if not _is_tree(child):
            raise _malformed()
        node = child
    return node


def _assign(node: _Tree, path: list[str], values: list[object]) -> None:
    """Put ``values`` at the end of ``path`` below ``node``, which is walked once for all of them."""
    node = _descend(node, path[:-1])
    last = path[-1]
    if last == '':  # key[]: append
        appended = node.setdefault('', list[object]())
        if not _is_list(appended):  # a field was put under this append first (key[][part])
            raise _malformed()
        appended.extend(values)
        return
    for value in values:
        if last in node:
            raise _malformed()
        node[last] = value


def _index(key: str) -> bool:
    """Whether ``key`` is a list index: ``0``, or at most 9 ASCII digits without a leading zero."""
    return key == '0' or (key.isascii() and key.isdigit() and len(key) <= _MAX_INDEX_DIGITS and not key.startswith('0'))


def _lists(node: object) -> object:
    """Dicts whose keys are 0..n-1 become lists; a ``key[]`` list replaces its holder."""
    if not _is_tree(node):
        return node
    appended = _appended(node)
    if appended is not None:
        return appended
    return _indexed({key: _lists(value) for key, value in node.items()})


def _keyed(node: object) -> object:
    """``_lists`` of a node whose own keys are names, never indexes: only the levels below it become lists."""
    if not _is_tree(node) or _appended(node) is not None:
        return _lists(node)
    return {key: _lists(value) for key, value in node.items()}


def _appended(mapping: _Tree) -> list[object] | None:
    """The list a ``key[]`` holder stands for, with its values read in turn, or None for a holder that has no ``''``
    key. Raises ``MalformedRequestError`` for ``key[]`` beside ``key[part]``, and for a ``key[][part]`` (a field under
    an append, which nothing sends)."""
    if '' in mapping and len(mapping) > 1:  # key[] beside key[part]: an append and a field under one parent
        raise _malformed()
    if set(mapping) == {''}:
        held = mapping['']
        if not _is_list(held):  # key[][part]: a field under an append, which nothing sends
            raise _malformed()
        return [_lists(value) for value in held]
    return None


def _indexed(converted: _Tree) -> object:
    """``converted`` as a list in index order when its keys are the indexes 0..n-1; otherwise as it is. Raises
    ``MalformedRequestError`` for indexes with a gap."""
    if converted and all(_index(key) for key in converted):
        indexes = sorted(int(key) for key in converted)
        if indexes != list(range(len(indexes))):
            raise _malformed()
        return [converted[str(index)] for index in indexes]
    return converted
