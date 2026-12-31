"""A plan's filters and order as query clauses, with each number as the field accepts it (PRD-D23, decision 011)."""

from __future__ import annotations

from collections.abc import Callable
from collections.abc import Sequence
from decimal import Decimal
import struct
from typing import TYPE_CHECKING
from typing import assert_never
from typing import cast
import unicodedata

from .._plan import AnyEquals
from .._plan import AnyOneOf
from .._plan import Contains
from .._plan import DateOneOf
from .._plan import Days
from .._plan import Empty
from .._plan import Equals
from .._plan import Filter
from .._plan import Group
from .._plan import Not
from .._plan import OneOf
from .._plan import Part
from .._plan import Plan
from .._plan import Range
from .._plan import TextOneOf
from .._plan import by_kind
from .._plan import day_bounds
from .._plan import folds
from .._plan import mistake
from .columns import IndexColumn
from .columns import keyword_field
from .columns import text_kind
from .columns import type_of
from .columns import whole_field

if TYPE_CHECKING:
    from ..columns import Column

#: What OpenSearch accepts for each ``NumberKind`` (decision 011): the lowest and the highest number, as the message
#: names them. ``double`` and ``scaled_float`` carry a double's range, which the floor already enforces, so they are
#: never refused here. ``byte`` and ``short`` carry an ``integer``'s, which is where OpenSearch refuses theirs. The
#: floats' range is where a number rounds to infinity in their format, as the field reads it (``_FLOAT_FORMATS``),
#: which ``_accepted`` asks of ``struct``: ``half_float`` takes 65519.99, which is 65504 in half.
INTEGER_BOUNDS = (-(2**31), 2**31 - 1)
_NUMBER_BOUNDS: dict[str, tuple[int | float, int | float]] = {
    'byte': INTEGER_BOUNDS,
    'short': INTEGER_BOUNDS,
    'integer': INTEGER_BOUNDS,
    'long': (-(2**63), 2**63 - 1),
    'unsigned_long': (0, 2**64 - 1),
    'float': (-3.4028234663852886e38, 3.4028234663852886e38),
    'half_float': (-65504, 65504),
    'double': (-1.7976931348623157e308, 1.7976931348623157e308),
    'scaled_float': (-1.7976931348623157e308, 1.7976931348623157e308),
}


#: The IEEE 754 formats (``struct``'s single and half precision) a float field rounds a number through, in order: a
#: ``half_float`` field reads the number as a 32-bit float first and rounds that to half (CI run 46091503895,
#: OpenSearch 3.10.0 and 2.19.7: its 400 for 65519.999 names the float 65520.0; the exact edge, 65519.998046875, is
#: computed from that).
_FLOAT_FORMATS = {'float': ('<f',), 'half_float': ('<f', '<e')}
#: The largest float, and the tie between it and 2^128, which rounds to infinity. A float field rounds a whole number
#: straight from its digits, so it holds every one below the tie (MEASURED 2026-12-01 on 3.10.0 and 2.19.7, #353)
_FLOAT_MAX = 2**128 - 2**104
_FLOAT_TIE = 2**128 - 2**103
#: The largest scaled value a ``scaled_float`` field reads as it is: the number times its factor, as a double, is
#: rounded to a long, and one beyond ±2^63 is clamped to the largest value the field holds (MEASURED 2026-11-29 on
#: 3.10.0 and 2.19.7 with the factors 100 and 0.5, decision 011)
_SCALED_EDGE = 2.0**63
_AN = frozenset({'integer', 'unsigned_long'})  # the kinds whose name takes "an"


#: A query, a clause of one or a sort entry, as the request body carries it; its values are not looked into, so
#: ``object`` is enough
type Query = dict[str, object]


def all_of(clauses: Sequence[Query]) -> Query:
    """Every clause; with none, a query that matches every document."""
    return {'bool': {'must': list(clauses)}} if clauses else {'match_all': {}}


def any_of(clauses: list[Query]) -> Query:
    return {'bool': {'should': clauses, 'minimum_should_match': 1}}


def _not(clause: Query) -> Query:
    return {'bool': {'must_not': [clause]}}


def _cased(char: str) -> bool:
    """Whether ``char`` has another case, as this interpreter's Unicode tables have it."""
    return char.lower() != char or char.upper() != char


def _cased_beyond_ascii(value: str) -> bool:
    """Whether ``value`` holds a character outside ASCII that has another case. On a ``term`` and a ``wildcard``
    query OpenSearch's ``case_insensitive`` folds ASCII letters only; on a ``regexp`` query it folds such a
    character too, from OpenSearch 3.1 on (PRD-F9). Every other value keeps the query it had, by decision: a
    ``regexp`` would fold a few characters more for it (the Kelvin sign to ``k``)."""
    return any(not char.isascii() and _cased(char) for char in value)


#: The characters ``asciifolding`` makes a ``*`` that no compatibility form of Unicode does: the low asterisk and the
#: asterisk operator (Lucene's ``ASCIIFoldingFilter``); every other one it folds to a mark NFKC folds too.
_FOLDED_TO_A_MARK = frozenset({chr(0x204E), chr(0x2217)})


def _may_fold_to_a_wildcard(char: str) -> bool:
    r"""Whether a normalizer may make ``char`` a ``*``, ``?`` or ``\``, in the pattern of a ``wildcard`` query too,
    where it is then that query's own syntax; a backslash before it does not help there (measured for the fullwidth
    forms, docs/decisions/003). It is computed, not listed: a character outside ASCII whose NFKC or NFKD form is one
    of the three (the fullwidth, small and vertical forms), or one ``asciifolding`` makes ``*``. A character folded to
    several (``⁇`` to ``??``) keeps its ``wildcard``: no form of query measured is right for it (PRD section 5)."""
    if char.isascii():
        return False
    forms = {unicodedata.normalize('NFKC', char), unicodedata.normalize('NFKD', char)}
    return char in _FOLDED_TO_A_MARK or not forms.isdisjoint({'*', '?', '\\'})


#: The categories of a combining mark and of a format character, which go into a ``regexp`` bare (``_literal``)
_DROPPED_CATEGORIES = frozenset({'Mn', 'Mc', 'Me', 'Cf'})


def _dropped(char: str) -> bool:
    """Whether ``char`` is a combining mark or a format character, which a normalizer may drop or compose."""
    return unicodedata.category(char) in _DROPPED_CATEGORIES


def _folds_to_alnum(char: str) -> bool:
    """Whether the NFKC form of ``char`` starts with an ASCII letter or digit (``™``, ``㎗``)."""
    folded = unicodedata.normalize('NFKC', char)[:1]
    return folded.isascii() and folded.isalnum()


#: The five kinds of character that go into a ``regexp`` without a backslash, in the order ``_literal`` names them
_BARE: tuple[Callable[[str], bool], ...] = (str.isalnum, _cased, _folds_to_alnum, str.isspace, _dropped)


def _bare(char: str) -> bool:
    """Whether ``char`` goes into a ``regexp`` without a backslash (``_literal`` says why each kind does)."""
    return any(kind(char) for kind in _BARE)


def _regexp(field: str, before: str, value: str, after: str, *, marks: bool = False) -> Query | None:
    """The whole string is ``value`` in any case, between the patterns ``before`` and ``after``; None for a value
    that keeps its ``term`` or ``wildcard`` query: one without a cased character outside ASCII (and, where ``marks``
    is asked, without a character a ``wildcard`` could misread, ``_may_fold_to_a_wildcard``). A value is at most
    255 code points (PRD-F14), the longest measured as a ``regexp`` on every server: a pattern is then at most 768
    UTF-16 units, under the 1,000 of the default ``index.max_regex_length``."""
    if not (_cased_beyond_ascii(value) or (marks and any(map(_may_fold_to_a_wildcard, value)))):
        return None
    return {'regexp': {field: {'value': f'{before}{_literal(value)}{after}', 'case_insensitive': True}}}


def _literal(value: str) -> str:
    """``value`` as a ``regexp`` pattern that matches it alone. A character of ``value`` gets a backslash, also when
    it is outside ASCII: the server runs the pattern through the field's normalizer, which can make an ASCII bracket
    of a fullwidth one. The backslash makes it that character and nothing else, except where a normalizer turns one
    character into several (PRD section 5 states that limit). Five kinds of character get none (``_bare``):

    - an alphanumeric one, which is no operator of the syntax;
    - a cased one that is not alphanumeric (a circled letter): a normalizer can make it an ASCII letter, and a
      backslash before a letter is a class of the syntax or an error;
    - one whose NFKC form starts with an ASCII letter or digit (``™``, ``㎗``), for the same reason;
    - whitespace, which is no operator either: a normalizer that trims takes a space at the end of the pattern and
      would leave its backslash there, which is an error;
    - a combining mark or a format character (an accent, a variation selector, a joiner), which a normalizer may
      drop, leaving its backslash before what follows, or compose with the character before it. No such character
      has a compatibility form that is an operator of the syntax."""
    return ''.join(char if _bare(char) else f'\\{char}' for char in value)


def _term(column: Column, field: str, value: str) -> Query:
    """The whole string equals ``value``, in any case where the column folds."""
    if not folds(column):
        return {'term': {field: value}}
    return _regexp(field, '', value, '') or {'term': {field: {'value': value, 'case_insensitive': True}}}


def _part(column: Column, field: str, value: str, *, start: bool = False, end: bool = False) -> Query:
    """The whole string holds ``value`` in any case: anywhere, or at its ``start`` or its ``end``. A value with a
    mark that a ``wildcard`` could misread (``_may_fold_to_a_wildcard``) is a ``regexp`` too. A hooked column's
    value is what its hook made of the text, and is sent as before."""
    before, after = _ends(start, end, '*')
    wildcard: Query = {
        'wildcard': {field: {'value': f'{before}{_escape_wildcard(value)}{after}', 'case_insensitive': True}}
    }
    if column.search_value is not None:
        return wildcard
    before, after = _ends(start, end, '.*')
    return _regexp(field, before, value, after, marks=True) or wildcard


def _ends(start: bool, end: bool, anything: str) -> tuple[str, str]:
    """The patterns before and after a value held at the string's ``start``, its ``end``, both or neither:
    ``anything`` where the value is not held at that end."""
    return '' if start else anything, '' if end else anything


def _escape_wildcard(value: str) -> str:
    """``value`` with the wildcard query's special characters escaped: ``\\``, ``*``, ``?``."""
    return value.replace('\\', '\\\\').replace('*', '\\*').replace('?', '\\?')


def _string_contains(column: Column, value: str) -> Query:
    """A string column contains ``value``: a wildcard on the whole string, a phrase of its tokens on analysed text, or
    either. A phrase also where the analyser splits one word (``a-b``): a ``match`` would find text with ``a`` alone."""
    keyword = keyword_field(column)
    text_match: Query = {'match_phrase': {column.source: value}}
    if keyword is None:
        return text_match
    wildcard = _part(column, keyword, value)
    if text_kind(column) == 'keyword':
        return wildcard
    return any_of([text_match, wildcard])


def compile_node(node: Filter | Group) -> Query:
    """The clause of one node of the plan."""
    if isinstance(node, Group):
        clauses = [compile_node(item) for item in node.items]
        return {'bool': {'must': clauses}} if node.logic == 'AND' else any_of(clauses)
    return _filter_clause(node)


def _filter_clause(node: Filter) -> Query:
    """The clause of one filter, built by the family of its kind (``by_kind``)."""
    return by_kind(node, _wrapper_clause, _text_clause, _values_clause, _range_clause)


def _wrapper_clause(node: Not | Empty) -> Query:
    """The clause of a negation or an empty test; the one family that recurses, since ``Not`` compiles its node."""
    field = node.column.source
    match node:
        case Not(node=Empty()):  # "not empty" is asked for directly, not as the negation of a negation
            return {'exists': {'field': field}}
        case Not():  # a must_not keeps a document without the field, so a missing value passes (PRD-F37)
            return _not(compile_node(node.node))
        case Empty():
            return _not({'exists': {'field': field}})
        case _:  # pragma: no cover  # unreachable, as in _filter_clause
            assert_never(node)


def _text_clause(node: Contains | Part) -> Query:
    column = node.column
    match node:
        case Contains() | Part(where='any'):  # one word: the query syntax is no part of a search (PRD-F8)
            return _string_contains(column, str(node.value))
        case Part():
            return _part(
                column,
                cast('str', keyword_field(column)),
                str(node.value),
                start=node.where == 'start',
                end=node.where == 'end',
            )
        case _:  # pragma: no cover  # unreachable, as in _filter_clause
            assert_never(node)


def _values_clause(node: AnyEquals | AnyOneOf) -> Query:
    column = node.column
    match node:
        case Equals() if node.type != 'string':
            return {'term': {column.source: _number(column, node.value)}}
        case Equals() if column.search_value is not None:  # the hook's result as it is, as a list sends it (PRD-D15)
            return {'term': {cast('str', keyword_field(column)): _json(node.value)}}
        case Equals():  # the plan lets no analysed-only text through to a match that needs the whole string (PRD-D19)
            return _term(column, cast('str', keyword_field(column)), str(node.value))
        case OneOf():
            return _one_of(node)
        case _:  # pragma: no cover  # unreachable, as in _filter_clause
            assert_never(node)


def _range_clause(node: Range | Days) -> Query:
    """A range of numbers, or of days in the one format every date field reads: ISO days."""
    column = node.column
    bounds: Query = {}
    match node:
        case Range():
            bounds = {comparison: _number(column, value) for comparison, value in node.comparisons()}
        case Days():
            return _days_clause(node)
        case _:  # pragma: no cover  # unreachable, as in _filter_clause
            assert_never(node)
    return {'range': {column.source: bounds}}


def _days_clause(node: Days) -> Query:
    """The days from ``start``, included, up to ``end``, not included; with both open (``<=`` the last day there is,
    PRD-F24) every document with a value."""
    if node.start is None and node.end is None:
        return {'exists': {'field': node.column.source}}
    bounds: Query = {}
    if node.start is not None:
        bounds['gte'] = str(node.start)
    if node.end is not None:
        bounds['lt'] = str(node.end)
    bounds['format'] = 'strict_date'
    return {'range': {node.column.source: bounds}}


def _accepted(kind: str, sent: int | float, factor: float | None = None) -> bool:
    """Whether OpenSearch answers ``sent`` on a field of ``kind``. A float field refuses a number that rounds to
    infinity in its format, as it reads the number: through each of ``_FLOAT_FORMATS``, so a ``half_float`` field's
    ``65519.999`` is the float 65520.0 and overflows half, where straight to half it would be 65504. ``struct.pack``
    raises ``OverflowError`` there. It is given a float: ``struct`` would raise ``struct.error`` for an int too large to
    convert. ``_float_of(sent)``, which clamps a whole number just below the tie, is outside the ``try``: it would
    raise ``OverflowError`` for one too large for a double, which a number never is: a whole number has at most 255
    digits (PRD-F14) and any other is the finite double ``_json`` made of what ``parse_number`` allowed. With
    ``factor``, a ``scaled_float``'s: whether the number times it stays within ±2^63."""
    if kind in _FLOAT_FORMATS:
        number = _float_of(sent)
        try:
            for form in _FLOAT_FORMATS[kind]:
                # `struct.unpack` is typed `tuple[Any, ...]`; the format is one float
                number = cast('float', struct.unpack(form, struct.pack(form, number))[0])
        except OverflowError:
            return False
        return True
    if factor is not None:  # a scaled_float: the field reads the number times its factor as a long (decision 011)
        return abs(float(sent) * factor) <= _SCALED_EDGE
    low, high = _NUMBER_BOUNDS[kind]
    return low <= sent <= high  # exact: Python compares an int and a float without rounding either


def _float_of(sent: int | float) -> float:
    """``sent`` as a double that a float field rounds as it rounds ``sent``. A whole number below the tie is clamped to
    the largest float, which is exact: through a double, one of 39 digits in [tie - 2^74, tie) would round up to the
    tie itself and overflow, where the field reads it as the largest float (#353)."""
    if isinstance(sent, int) and abs(sent) < _FLOAT_TIE:
        return float(max(-_FLOAT_MAX, min(sent, _FLOAT_MAX)))
    return float(sent)


def _number(column: Column, value: object) -> object:
    """``value`` as the request body carries it (``_json``), checked against the field type the column declares: a
    number OpenSearch refuses for it is the user's mistake, answered before the query (PRD-D23). The check is on what is
    sent: a number with a point or an exponent goes as a float (or as ``0``), which may round to the edge."""
    sent = _json(value)
    kind, factor = (column.number, column.scaling_factor) if isinstance(column, IndexColumn) else (None, None)
    if kind is None or not isinstance(sent, int | float) or _accepted(kind, sent, factor):
        return sent
    field, (low, high) = _field_bounds(kind, factor)
    raise mistake(
        'datatables_number_out_of_range',
        f'A number in the filter on "{column.name}" must be one the server accepts for {field}, between {low} and '
        f'{high}; use a number within that range.',
        column,
    )


def _field_bounds(kind: str, factor: float | None) -> tuple[str, tuple[float, float]]:
    """A number field of ``kind`` as a message names it, and the numbers it accepts: a ``scaled_float``'s those
    whose product with its ``factor`` stays within ±2^63."""
    field = f'{"an" if kind in _AN else "a"} {kind} field'
    if factor is None:
        return field, _NUMBER_BOUNDS[kind]
    return f'{field} with scaling_factor {factor}', (-_SCALED_EDGE / factor, _SCALED_EDGE / factor)


def _json(value: object) -> object:
    """``value`` as the request body carries it: a number with a point or an exponent is a float, which is what
    OpenSearch reads a query's number as, so the body stays plain JSON (SPEC-A8.1). A number whose double is zero is
    ``0``, as ``0`` is sent: ``-0.00`` or ``-1e-400`` would be the float -0.0, which a ``double``, ``float`` or
    ``half_float`` field keeps apart from 0.0 (PRD-F25, docs/databases.md)."""
    if not isinstance(value, Decimal):
        return value
    return float(value) or 0  # a falsy float is 0.0 or -0.0


def empty_option(column: Column, *, blank: bool) -> list[Query]:
    """The clauses of a list's empty entry: a document without the field, and with ``blank`` one whose whole string
    is ``''`` too, where the column has a keyword field to hold it."""
    clauses = [compile_node(Empty(column, type_of(column)))]
    if blank and (whole := keyword_field(column)) is not None:
        clauses.append({'term': {whole: ''}})
    return clauses


def _one_of(node: AnyOneOf) -> Query:
    """A list of exact values, and the documents without the field where the list holds an empty entry (PRD-F17,
    PRD-F20), which is never one of the values sent. A date is each day as the range ``=`` gives it; a string that
    folds is one ``term`` query for each value, as a ``terms`` query takes no ``case_insensitive``."""
    missing = _missing(node)
    if node.type == 'date':
        return any_of([*_days(node), *missing])
    # The plan lets no list of values through on analysed text (PRD-D19), only an all-empty one, which names no field
    field = keyword_field(node.column)
    if field is not None and node.type == 'string' and folds(node.column):
        return any_of([*_folded(node, field), *missing])
    return _terms(node, field, missing)


def _days(node: DateOneOf) -> list[Query]:
    """Each day of a list of dates as the range ``=`` gives it."""
    return [compile_node(Days(node.column, *day_bounds(day))) for day in node.values]


def _folded(node: AnyOneOf, field: str) -> list[Query]:
    """A ``term`` query in any case for each string of a list."""
    return [_term(node.column, field, str(value)) for value in node.values]


def _missing(node: AnyOneOf) -> list[Query]:
    """The clauses of a list's empty entry; ``blank``, a pane's empty option or a ColumnControl list's (PRD-F47,
    PRD-F45), is never set without ``empty``."""
    if not node.empty:
        return []
    return empty_option(node.column, blank=isinstance(node, TextOneOf) and node.blank)


def _terms(node: AnyOneOf, field: str | None, missing: list[Query]) -> Query:
    """The values as one ``terms`` query, beside the empty entry's clauses; the one clause alone."""
    values: Query = {'terms': {field: [_number(node.column, v) for v in node.values]}}
    # a list without a value, of a hook that answered None, finds nothing
    clauses = [values, *missing] if node.values else missing or [values]
    return clauses[0] if len(clauses) == 1 else any_of(clauses)


def sort_entries(request: Plan, key: tuple[Column, ...], *, flip: bool = False) -> list[Query]:
    """The user's order, then the unique key (PRD-O3) in the direction of the first applied entry, ascending when
    there is none (PRD-O4); a key column the order names is not named again. A document without the field is the
    lowest value: left to itself OpenSearch puts it last in either direction. A string is sorted by its keyword
    field; the plan lets no analysed-only text through, and the key is checked at construction.

    ``flip`` gives the sort of a reversed page (PRD-C10): every entry, the key too, runs the other way, a missing value
    staying the lowest, so that the rows come back in exactly the reverse order. A field of several values is sorted by
    its least value ascending and its greatest descending, so a flipped entry names the ``mode`` of the direction it
    flips, or it would not reverse the order it flips."""
    return [{whole_field(column): _placed(column, key, down, flip)} for column, down in _entries(request, key)]


def _entries(request: Plan, key: tuple[Column, ...]) -> list[tuple[Column, bool]]:
    """Each column the rows are sorted by, with its direction: the order's entries, then each key column it does not
    name, in the key's direction (``Plan.key_descending``)."""
    named = {id(item.column) for item in request.order}  # by identity, as the plan holds the declared columns
    entries = [(item.column, item.descending) for item in request.order]
    return entries + [(column, request.key_descending) for column in key if id(column) not in named]


def needs_scores(request: Plan, key: tuple[Column, ...]) -> bool:
    """Whether the search must ask for the scores too (``track_scores``): sorted first by a ``scaled_float``, OpenSearch
    skips documents that belong on the page and answers others, silently (OpenSearch issue 17833, MEASURED on 2.19.7 and
    3.10.0), and with the scores it skips none. A number column without a declared kind may be one."""
    first = _entries(request, key)[0][0]
    return type_of(first) == 'number' and getattr(first, 'number', None) in {None, 'scaled_float'}


#: How one entry sorts, by its direction and whether the page is flipped: a missing value always the lowest, and a
#: flipped entry the ``mode`` of the direction it flips
_PLACED: dict[tuple[bool, bool], Query] = {
    (False, False): {'order': 'asc', 'missing': '_first'},
    (True, False): {'order': 'desc', 'missing': '_last'},
    (False, True): {'order': 'desc', 'missing': '_last', 'mode': 'min'},
    (True, True): {'order': 'asc', 'missing': '_first', 'mode': 'max'},
}


def _placed(column: Column, key: tuple[Column, ...], descending: bool, flip: bool) -> Query:
    """One entry's sort: its direction and its missing values (``_PLACED``), the type it is compared as
    (``_compared_as``), and the type an unmapped field takes."""
    placed = dict(_PLACED[descending, flip])
    if (compared := _compared_as(column, key)) is not None:
        placed['numeric_type'] = compared
    if (unmapped := _unmapped_type(column, key)) is not None:
        placed['unmapped_type'] = unmapped
    return placed


def _compared_as(column: Column, key: tuple[Column, ...]) -> str | None:
    """The type a sort compares a field's values as, None for the field's own. A date is compared in milliseconds, as a
    ``date`` field is: in nanoseconds OpenSearch never answers a page sorted by a ``date_nanos`` field that ends on a
    document without one. An ``integer`` is compared as a ``long``: as itself both engines take a missing value for
    -2147483648 and mix the two (MEASURED, OpenSearch 2.19 and 3.10, Elasticsearch 8.19 and 9.5). The key is never
    missing."""
    if type_of(column) == 'date':
        return 'date'
    kind = column.number if isinstance(column, IndexColumn) else None
    return 'long' if kind == 'integer' and column not in key else None


#: The field type a sort assumes for an unmapped field of each column type but a number (``_unmapped_type``)
_UNMAPPED_TYPES = {'string': 'keyword', 'date': 'date', 'boolean': 'boolean'}
#: The type a number kind sorts as where it is not its own: a ``scaled_float`` needs its scaling factor
_SORTED_AS: dict[str | None, str] = {'scaled_float': 'double'}


def _unmapped_type(column: Column, key: tuple[Column, ...]) -> str | None:
    """The field type a sort assumes on an index that does not map the column's field, whose documents then have no
    value: without it OpenSearch fails that index's shards (PRD-O2), as one of a pattern or an alias that predates the
    field does. A number column names its declared kind, a ``scaled_float`` a ``double``, which is how it sorts, since
    a ``scaled_float`` needs its scaling factor; one without a kind names none, as the sort type it would assume might
    not be the field's. The key names none either: its order is what keeps a page stable, so an index that does not
    map it fails loudly (PRD section 5; ``check_mapping`` reports it) and never sorts its documents as tied."""
    if any(column is part for part in key):
        return None
    if (kind_of := type_of(column)) != 'number':
        return _UNMAPPED_TYPES.get(kind_of)
    kind = column.number if isinstance(column, IndexColumn) else None
    return _SORTED_AS.get(kind, kind)
