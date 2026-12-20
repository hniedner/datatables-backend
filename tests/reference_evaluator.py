"""A reference evaluator: the answer a request should get, computed over rows held in memory from the requirements of
`docs/PRD.md` and the statements of `spec/` (the v1.2.0 tree), never from the library's code (issue #205).

`evaluate(decl, rows, params)` gives the page's row keys in order with both counts (`Answer`), or the code of the user's
mistake (`Refusal`). Where the requirements leave an answer open it must not guess: it would raise a marked gap,
reported in #205. No rule needs one today, since every gap met so far is decided; a gap found later is added back as a
marked `SpecGap` exception. A request it was not written for (a number with a fraction on an integer column, for one)
raises `OutOfScopeError`. It is test code: nothing in `src` imports it. What it covers, and what it leaves out, is
listed in `tests/test_reference_properties.py`.

By default every answer is the SQL one on SQLite: number and date columns are searched as their text (PRD-F23), case
folds for ASCII letters only (PRD-F9), a stored `''` is empty on a string column (PRD-F26), an exact match keeps
trailing spaces, and text orders by code point, which is SQLite's default `BINARY` collation (PRD-O6). `Engine` holds
what another backend reads differently, as properties with their PRD clauses; a test maps a backend to one. Folding
beyond ASCII is not among them: the evaluator's text is ASCII.

A declaration is a tuple of `(name, type, searchable, orderable)`; the first column is the table's unique key, the
tie-breaker of PRD-O3, and every row holds every declared name. The type `number` is an integer column, read with a
`BigInteger`'s range (whole numbers only); `decimal` is a number column the evaluator alone names, a `Numeric` column on
SQL (a `double` field on OpenSearch) whose cells are `Decimal`s (#217), which a test declares to the library as
`type='number'` (on OpenSearch with `number='double'`).

A cell that is a list is a field of several values (PRD-D24, `Column(many=True)`, MongoDB only): every filter and
search reads its elements as that requirement says, and `Beside.many` names those columns, as a number or a date one
is then searched as one value. `matched` gives the rows a request keeps, and `option_list` a listed column's entries
with each value's rows counted once (PRD-R8, #493), so a test can check the lists and their counts.

`Beside` also holds the app's ranked list of row keys, best first (PRD-F48, PRD-O9), and the table's bound of the
filtered count (PRD-C20); `matched` reads the list too, so the counts of PRD-R8 under it are `option_list` over its
rows.

`Beside.nearest` holds a query vector with the table's declaration of its vector column (PRD-D25, PRD-F49, `Nearest`):
the rows the filters leave whose vector is usable, the `top_k` nearest by the declared distance computed as pgvector
computes it (`pgvector_distance`), ties broken by the key (PRD-C21, PRD-O10). That is the exact answer, the database's
at or below `max_exact_rows`; above it the database answers under the adopter's index, which the evaluator does not
model, so a test compares it there only where no index serves the draw (a table without one, where the database's
answer is the exact one) and never where rows tie at the `top_k` cut: which of them the database keeps is its own
(PRD-C21), and the evaluator raises `TieAtTheCutError` instead of guessing. Its vectors hold small whole numbers, so
pgvector's sums in single precision are exact and its order is the evaluator's (decision 029, "Fit";
`tests/test_sql_vector.py` measures it on each PostgreSQL leg).
"""

from collections.abc import Callable
from collections.abc import Collection
from collections.abc import Iterator
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from datetime import timedelta
from decimal import Decimal
from decimal import InvalidOperation
import math
import re
import string
from typing import Any
from typing import Literal
import unicodedata

from datatables_backend import BuilderCriterion
from datatables_backend import BuilderGroup
from datatables_backend import DTColumn
from datatables_backend import DTParams
from datatables_backend import Search

type Kind = Literal['string', 'number', 'decimal', 'date', 'boolean']
type Declared = tuple[str, Kind, bool, bool]
type Row = Mapping[str, Any]
type Predicate = Callable[[Row], bool]


@dataclass(frozen=True)
class Answer:
    """An answered request: the key of each row of the page, in order, the two counts, and `recordsFilteredBounded`,
    which only a table with a bound of the filtered count sets (PRD-C20), None on any other."""

    ids: tuple[Any, ...]
    records_total: int
    records_filtered: int
    bounded: bool | None = None


@dataclass(frozen=True)
class Refusal:
    """A request refused for a user's mistake: the stable code only (PRD-E2); the message is not modelled."""

    code: str


def code_points(text: str) -> str:
    """PRD-O6 on SQLite: text in code-point order, its default `BINARY` collation."""
    return text


def _stored_on_sqlite(value: Decimal) -> int | float:
    """PRD section 5 (`docs/databases.md`, "A decimal is not compared exactly"; the integer storage is in
    `docs/decisions/010-decimal-numbers.md`): SQLite stores a `Numeric` as a floating-point number, and as an integer
    when that number is whole and fits 64 bits (its NUMERIC affinity), so 12345678901234567.89 is stored as
    12345678901234568."""
    number = float(value)
    return int(number) if number.is_integer() and -(2**63) <= number < 2**63 else number


def sqlite_text(value: Decimal) -> str:
    """PRD-F23 on SQLite: a decimal's search text is the text of what SQLite stores (`_stored_on_sqlite`), an integer
    as its digits and a floating-point number with every significant digit, so 0.30 reads `0.3` and 0.00 reads `0`
    (`docs/decisions/006-number-search-text.md`). `repr` is that text for the values of `m`, none of which needs an
    exponent (SQLite writes `1.0e+20` where `repr` writes `1e+20`); the SQLite leg measures the text and asserts it."""
    stored = _stored_on_sqlite(value)
    return str(stored) if isinstance(stored, int) else repr(stored)


def fixed_scale(value: Decimal) -> str:
    """PRD-F23 and PRD section 5 on PostgreSQL, MySQL, MariaDB and SQL Server: a `Numeric(20, 2)` keeps its scale, so
    0.3 reads `0.30` and 0 reads `0.00` (`docs/decisions/006-number-search-text.md`)."""
    return f'{value:.2f}'


def oracle_text(value: Decimal) -> str:
    """PRD-F23 and PRD section 5 on Oracle: a NUMBER keeps no scale, and the library writes it whole with the zero
    before its point (`docs/databases.md`), so 0.30 reads `0.3` and 0.00 reads `0`."""
    return f'{value.normalize():f}'


@dataclass(frozen=True)
class Engine:
    """What the requirements leave to a backend, as properties: every rule reads a flag, never an engine's name. The
    default is SQLite's reading, which the property against SQLite uses."""

    #: False, PRD-F23: on SQL and MongoDB a number or a date column takes part in the global and column searches as
    #: its text.
    #: True: PRD-F32, the global search skips number and date columns; PRD-F33, a column search on a number column
    #: takes one number and matches it exactly; PRD-F34, one on a date column takes one date term, PRD-F22's span. Each
    #: is read as one value: several words, `!` or quotes are refused at step 2 (PRD-E3), and no word cap applies
    #: (PRD-F14). PRD-F45 reads ColumnControl's `contains` as that column search.
    typed_search: bool = False
    #: PRD-F26: True on SQL, where a stored `''` is empty beside NULL; False where only a missing field is empty
    #: (OpenSearch), so a stored `''` is a value.
    empty_string_is_empty: bool = True
    #: PRD section 5 (`docs/databases.md`): Oracle stores a `''` as NULL, so a row holds no value where `''` was
    #: written.
    empty_string_is_null: bool = False
    #: PRD section 5 (`docs/databases.md`, `docs/decisions/004-numbers-and-the-empty-string-on-the-sql-servers.md`):
    #: an exact match, a list entry and the empty test ignore trailing spaces, so a stored `' '` equals `''`.
    pad_space: bool = False
    #: PRD section 5 (`docs/databases.md`): SQL Server's LIKE lets the stored value end in blanks beyond the end of the
    #: pattern, so `ends` `a` also finds `a ` (MEASURED on a VARCHAR column, CI run 46284003996); the other conditions
    #: end in `%`.
    like_ignores_trailing_blanks: bool = False
    #: PRD-O6: text order is the database's collation, given as a sort key of a text value; equal keys tie, and the
    #: unique key then breaks the tie (PRD-O3). None: the order is not known, and ordering by text raises
    #: `OutOfScopeError`.
    order_key: Callable[[str], Any] | None = code_points
    #: PRD-F25 and PRD section 5, how a number is compared with a `decimal` column: `exact`, a decimal comparison
    #: (PostgreSQL, MySQL, MariaDB, SQL Server, `docs/decisions/010-decimal-numbers.md`); `sqlite`, the cell as SQLite
    #: stores it (`_stored_on_sqlite`) and the number as an integer when it is written as a whole number (no
    #: point, no exponent) and fits 64 bits, else as a floating-point number, compared as SQLite compares an integer
    #: with a floating-point number, exactly; `double`, both as floating-point numbers (OpenSearch, a `double` field).
    numeric: Literal['exact', 'sqlite', 'double'] = 'sqlite'
    #: PRD-F25, PRD-E3: on SQL Server a number of more than this many digits in all, a fraction's trailing zeros and
    #: the zero before the point of a number below one not counted, is the column's own step-3 mistake; None elsewhere.
    decimal_digits: int | None = None
    #: PRD-F25, PRD-E3: on DuckDB the column's digits before and after the point; a number is the column's own step-3.5
    #: mistake when the more digits before the point of the two and the more after it are over 38 together, the
    #: widest type DuckDB compares two decimals in. None elsewhere.
    decimal_column: tuple[int, int] | None = None
    #: PRD-F25, PRD-E3: on Oracle what its NUMBER holds, a size below the first, none nearer to zero than the second
    #: but zero, and at most the third's significant digits; a number outside it is the column's own step-3.5 mistake.
    #: None elsewhere.
    decimal_range: tuple[Decimal, Decimal, int] | None = None
    #: PRD-F23: a decimal cell's search text, the database's own spelling; each SQL leg measures it and passes it here.
    decimal_text: Callable[[Decimal], str] = sqlite_text
    #: PRD-F25, PRD-E3: True where an integer column is a SQL `BigInteger` (or an OpenSearch `long`), so a whole number
    #: outside 64 bits is the column's own step-3.5 mistake; False on MongoDB, whose documents have no column type: the
    #: number is compared exactly and finds no 64-bit integer.
    integer_range: bool = True


SQLITE = Engine()


class OutOfScopeError(AssertionError):
    """A request the evaluator was not written for: the generator must not send it."""


class _RefusedError(Exception):
    """A mistake found while a value is read: its step in PRD-E3's order and its code. Step 3 is split as PRD-E3 says:
    `>` the maximum date of PRD-F24, or a number with more digits after the point than PRD-F25 allows, is 3; a
    number the column's own type does not take (an SQL integer column's range, PRD-F25) is 3.5, after every mistake of
    3 in the request. A number of more than 16,383 digits after the point reaches 3 on a `decimal` column; more than 38
    digits in all on SQL Server reaches 3.5 there."""

    def __init__(self, step: float, code: str) -> None:
        super().__init__(code)
        self.step = step
        self.code = code


_INVALID_FILTER = 'invalid_filter'
_NO_VALUE = object()

# -- reading values: numbers, days, spans and booleans (PRD-F21, PRD-F22, PRD-F24, PRD-F25, PRD-F43) ---

_WHOLE = re.compile(r'[+-]?[0-9]+')
_NUMBER = re.compile(r'[+-]?(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?')
_DAY = re.compile(r'([0-9]{4})-([0-9]{2})-([0-9]{2})(?:[ T]([0-9]{2}):([0-9]{2})(?::([0-9]{2})(?:\.[0-9]+)?)?)?')
_YEAR = re.compile(r'[0-9]{4}')
_MONTH = re.compile(r'([0-9]{4})-([0-9]{2})')


def _number(text: str) -> int:
    """PRD-F25: ASCII digits with an optional sign, white space around ignored; a whole number outside the signed
    64-bit range of a `BigInteger` is a mistake of the column's own type, in step 3 after a day after the last day
    of PRD-F24 (`>` 9999-12-31) and a number with more digits after the point than PRD-F25 allows (PRD-E3). Every integer column (kind
    `number`) is read as a BigInteger: the generator sends a number that large only to one, so the narrower range of an
    Integer column is not modelled. A number that is not finite is one the column cannot read, a mistake of step 2
    (PRD-E3); any other number with a fraction or an exponent is out of scope on this type."""
    written = text.strip()
    if _WHOLE.fullmatch(written):
        number = int(written)
        if not -(2**63) <= number < 2**63:
            raise _RefusedError(3.5, 'invalid_number')
        return number
    if _NUMBER.fullmatch(written):
        _finite(written)
        raise OutOfScopeError('a number with a fraction or an exponent on an integer column')
    raise _RefusedError(2, 'invalid_number')


def _whole_number(text: str) -> int:
    """`_number` without the column's 64-bit range (`Engine.integer_range`): any whole number is read as it is."""
    written = text.strip()
    if _WHOLE.fullmatch(written):
        return int(written)
    return _number(text)


def _finite(written: str) -> None:
    """PRD-F25: a number is finite when a floating-point number holds it, so `1e400` is refused, at step 2
    (PRD-E3: a value its column cannot read)."""
    if float(written) in (float('inf'), float('-inf')):
        raise _RefusedError(2, 'invalid_number')


#: PRD-F25: the most digits after the point a number may have (PostgreSQL's limit)
_FRACTION_DIGITS = 16383


#: The most digits a DuckDB DECIMAL holds
_DUCKDB_DIGITS = 38


def _decimal_reader(engine: 'Engine') -> Callable[[str], int | Decimal]:
    """PRD-F25 on a `decimal` column: the spelling of `_number`; a whole number written without a point or an exponent
    is an `int` of any size, any other number a `Decimal` that keeps every digit written, its fraction's trailing zeros
    dropped. Not finite: step 2. More than 16,383 digits after the point: a limit of every column, step 3 (PRD-E3).
    More than ``engine.decimal_digits`` digits in all (SQL Server's 38; a fraction's trailing zeros and the zero before
    the point of a number below one not counted): the column's own mistake, step 3.5 (PRD-E3). The limit is of the
    value: a fraction's trailing zeros are not counted and zero has no fraction (PRD-F25). An exponent beyond what a
    `Decimal` holds is out of scope (the generator does not send one), unless the number is not zero and the exponent
    positive: that is not finite, step 2."""

    def read(text: str) -> int | Decimal:
        written = text.strip()
        if not _NUMBER.fullmatch(written):
            raise _RefusedError(2, 'invalid_number')
        _finite(written)
        number, fraction = _decimal_value(written)
        _digit_limits(number, fraction, engine)
        return int(written) if _WHOLE.fullmatch(written) else number

    return read


def _decimal_value(written: str) -> tuple[Decimal, int]:
    """A finite number as a `Decimal` with its fraction's trailing zeros dropped (no rounding), zero as `Decimal(0)`,
    and how many digits it has after the point (zero has none). An exponent a `Decimal` cannot hold is out of
    scope: the generator does not send one, and PRD-F25 refuses it."""
    try:
        sign, digits, exponent = Decimal(written).as_tuple()
    except InvalidOperation:
        raise OutOfScopeError('a number a Decimal cannot read') from None
    assert isinstance(exponent, int)
    while exponent < 0 and len(digits) > 1 and digits[-1] == 0:  # a fraction's trailing zeros dropped, no rounding
        digits, exponent = digits[:-1], exponent + 1
    number = Decimal(0) if not any(digits) else Decimal((sign, digits, exponent))
    fraction = max(0, -exponent) if any(digits) else 0
    return number, fraction


def _digit_limits(number: Decimal, fraction: int, engine: 'Engine') -> None:
    """PRD-F25, PRD-E3: more than 16,383 digits after the point is step 3; more than ``engine.decimal_digits`` digits
    in all (a fraction's trailing zeros not counted, as `_decimal_value` counts ``fraction``, nor the zero before the
    point of a number below one) is the column's own mistake, step 3.5."""
    if fraction > _FRACTION_DIGITS:
        raise _RefusedError(3, 'invalid_number')
    whole = abs(int(number))
    digits = len(str(whole)) * (whole != 0)
    if engine.decimal_digits is not None and digits + fraction > engine.decimal_digits:
        raise _RefusedError(3.5, 'invalid_number')
    if engine.decimal_column is not None and not _fits_duckdb(digits, fraction, engine.decimal_column):
        raise _RefusedError(3.5, 'invalid_number')
    if engine.decimal_range is not None and not _in_range(number, engine.decimal_range):
        raise _RefusedError(3.5, 'invalid_number')


def _fits_duckdb(digits: int, fraction: int, decimal_column: tuple[int, int]) -> bool:
    """Whether a number of ``digits`` before the point and ``fraction`` after it fits ``Engine.decimal_column``: the
    more digits before the point of the two and the more after it are 38 at most together."""
    column_whole, column_fraction = decimal_column
    return max(digits, column_whole) + max(fraction, column_fraction) <= _DUCKDB_DIGITS


def _in_range(number: Decimal, decimal_range: tuple[Decimal, Decimal, int]) -> bool:
    """Whether ``number`` lies in ``Engine.decimal_range``: a size below its first, zero or none nearer to zero than
    its second, and no more significant digits than its third (its zeros at either end not counted)."""
    below, smallest, significant = decimal_range
    size = abs(number)
    digits = ''.join(map(str, number.as_tuple().digits)).strip('0')
    return size < below and (not size or size >= smallest) and len(digits) <= significant


def _day(text: str) -> date:
    """PRD-F21: `YYYY-MM-DD` in ASCII digits, a day that exists, optionally a time of day after a space or a `T` that
    must exist and is ignored; white space around is ignored."""
    found = _DAY.fullmatch(text.strip())
    if not found:
        raise _RefusedError(2, 'invalid_date')
    year, month, day, hour, minute, second = found.groups()
    if hour is not None and (int(hour) > 23 or int(minute) > 59 or (second is not None and int(second) > 59)):
        raise _RefusedError(2, 'invalid_date')
    try:
        return date(int(year), int(month), int(day))
    except ValueError:
        raise _RefusedError(2, 'invalid_date') from None


def _after(text: str) -> date:
    """The day of `>`: no day comes after the last day there is, so asking for one is a mistake (PRD-F24, step 3 of
    PRD-E3). Every other condition takes the last day."""
    day = _day(text)
    if day == date.max:
        raise _RefusedError(3, 'invalid_date')
    return day


def _span(text: str) -> tuple[date, date]:
    """PRD-F22: a year, a year-month or a day, and the span of days it names, the last day there is included
    (PRD-F24)."""
    written = text.strip()
    try:
        if _YEAR.fullmatch(written):
            first, last = date(int(written), 1, 1), date(int(written), 12, 31)
        elif found := _MONTH.fullmatch(written):
            year, month = int(found.group(1)), int(found.group(2))
            first = date(year, month, 1)
            # December ends on the 31st; date(year + 1, ...) would not exist after the last year there is (PRD-F24)
            last = date(year, 12, 31) if month == 12 else date(year, month + 1, 1) - timedelta(1)
        else:
            first = last = _day(written)
    except (ValueError, OverflowError):
        raise _RefusedError(2, 'invalid_date') from None
    return first, last


def _boolean(text: str) -> bool:
    """PRD-F43: `true`, `false` in any case, `1` or `0`, white space around ignored; any other value is a mistake of
    step 4."""
    written = text.strip().lower()
    if written in ('true', '1'):
        return True
    if written in ('false', '0'):
        return False
    raise _RefusedError(4, _INVALID_FILTER)


# -- text: folding, the cell's text, emptiness (PRD-F9, PRD-F23, PRD-F26) ---

_ASCII_LOWER = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)


def _fold(text: str) -> str:
    """PRD-F9 on SQLite: ASCII letters fold, nothing else does."""
    return text.translate(_ASCII_LOWER)


def _text(kind: Kind, value: Any, engine: Engine) -> str | None:
    """PRD-F23: the text a SQL search reads, a whole number as its digits, a decimal as the database spells it and a
    day as `YYYY-MM-DD`."""
    if value is None:
        return None
    if kind == 'date':
        return value.isoformat()
    if kind == 'decimal':
        return engine.decimal_text(value)
    return str(value)


def _as_cell(kind: Kind, value: Any, engine: Engine) -> Any:
    """A cell as the engine compares and orders it: a `decimal` one as `Engine.numeric` says, any other as it is."""
    if kind != 'decimal' or value is None or engine.numeric == 'exact':
        return value
    return _stored_on_sqlite(value) if engine.numeric == 'sqlite' else float(value)


def _as_operand(kind: Kind, value: Any, engine: Engine) -> Any:
    """A read number as the engine binds it against a `decimal` column (`Engine.numeric`); any other value as read."""
    if kind != 'decimal' or engine.numeric == 'exact':
        return value
    if engine.numeric == 'sqlite' and isinstance(value, int) and -(2**63) <= value < 2**63:
        return value
    return float(value)


def _empty(kind: Kind, value: Any, engine: Engine) -> bool:
    """PRD-F26: empty is NULL, and on a column that stores text also `''` where the engine says so; under PAD SPACE a
    value of spaces only equals `''`. PRD-D24: a list, a field of several values, is empty when every element is (`[]`
    included)."""
    if isinstance(value, list):
        return all(_empty(kind, element, engine) for element in value)
    if value is None:
        return True
    return kind == 'string' and engine.empty_string_is_empty and _exactly(value, engine) == ''


def _elements(value: Any) -> list[Any]:
    """A cell's values that are not NULL, each tested on its own: PRD-D24, a list is a field of several values,
    matched when any element matches; any other cell is one value."""
    values = value if isinstance(value, list) else [value]
    return [element for element in values if element is not None]


def _exactly(text: str, engine: Engine) -> str:
    """Text as an exact match compares it: folded (PRD-F9), and without its trailing spaces under PAD SPACE (PRD
    section 5)."""
    folded = _fold(text)
    return folded.rstrip(' ') if engine.pad_space else folded


# -- the smart search: words, phrases and negations (PRD-F3, PRD-F4, PRD-F5, PRD-F6, PRD-F7, PRD-F35) ---

#: PRD-F7: what counts as a space in search text
_LINE_BREAKS = str.maketrans(dict.fromkeys('\n\r\u2028\u2029', ' '))
#: DataTables' split pattern (PRD-F4)
_TOKEN = re.compile('!?["\u201c][^"\u201d]+["\u201d]|[^ ]+')
_STRAIGHT_PAIR = re.compile('"(.*)"', re.DOTALL)
_CURLY_PAIR = re.compile('\u201c(.*)\u201d', re.DOTALL)
#: DataTables' `util.escapeRegex` set (PRD-F19)
_ESCAPED = frozenset('/.*+?|()[]{}\\$^-')


def words(text: str) -> tuple[list[str], list[str]]:
    """The positive and the negated words of search text. PRD-F7: LF, CR, U+2028 and U+2029 are spaces. PRD-F3: a
    phrase starts where a word does and ends at its closing quote. PRD-F4: a matching pair of quotes is stripped, and
    any other straight quote of a positive word is removed; a negated word keeps it. PRD-F35: a negated word excludes
    only when, escaped, it is longer than one character. PRD-F6: a token that reduces to nothing adds nothing."""
    positive: list[str] = []
    negated: list[str] = []
    for token in _TOKEN.findall(text.translate(_LINE_BREAKS)):
        negate, word = _word(token)
        if negate:
            if sum(2 if character in _ESCAPED else 1 for character in word) > 1:
                negated.append(word)
            continue
        if word := word.replace('"', ''):
            positive.append(word)
    return positive, negated


def _word(token: str) -> tuple[bool, str]:
    """Whether a token is negated (PRD-F5's `!`), and its word with a matching pair of quotes stripped (PRD-F4)."""
    negate = token.startswith('!')
    word = token[1:] if negate else token
    pair = _STRAIGHT_PAIR if word.startswith('"') else _CURLY_PAIR if word.startswith('“') else None
    if pair and (found := pair.fullmatch(word)):
        word = found.group(1)
    return negate, word


def _texts(kind: Kind, cell: Any, engine: Engine) -> list[str]:
    """The folded texts a search reads in a cell: one, none for NULL, and one per element of a list (PRD-D24)."""
    return [_fold(text) for element in _elements(cell) if (text := _text(kind, element, engine)) is not None]


def _searched(kind: Kind, column: str, text: str, engine: Engine) -> Predicate | None:
    """PRD-F2: every word must be found in this one column, and no negated word (PRD-F5: NULL holds no word). PRD-F11:
    a word matches as a substring, wildcards as text. PRD-D24: in a list each word in some element, no negated word in
    any. None when the text holds no word (PRD-F6)."""
    positive, negated = words(text)
    if not positive and not negated:
        return None
    wanted, unwanted = [_fold(word) for word in positive], [_fold(word) for word in negated]

    def matches(row: Row) -> bool:
        texts = _texts(kind, row[column], engine)
        found = all(any(word in text for text in texts) for word in wanted)
        return found and not any(word in text for word in unwanted for text in texts)

    return matches


def _typed(kind: Kind, column: str, text: str, reading: '_Reading') -> Predicate | None:
    """A column search on a number or a date column of a typed-search engine. PRD-F6 decides the whole text first:
    text that reduces to no word adds nothing. Text that holds a word is read as one value: PRD-F33, one number,
    matched exactly, else `invalid_number`; PRD-F34, one date term, the span of PRD-F22, else `invalid_date`. Several
    words, `!` or quotes are no number or date term, so they are refused (step 2 of PRD-E3)."""
    positive, negated = words(text)
    if not positive and not negated:
        return None
    if kind in ('number', 'decimal'):
        number = reading.read(_reader(kind, '=', reading.engine), text)
        if number is _NO_VALUE:
            return None
        operand = _as_operand(kind, number, reading.engine)
        return lambda row: any(_as_cell(kind, cell, reading.engine) == operand for cell in _elements(row[column]))
    span = reading.read(_span, text)
    if span is _NO_VALUE:
        return None
    first, last = span
    return lambda row: any(first <= cell <= last for cell in _elements(row[column]))


# -- categorical filters (PRD-F16, PRD-F17, PRD-F18, PRD-F19) ---

_META = frozenset('.*+?|()[]{}\\$^')


def categorical(pattern: str) -> list[str] | None:
    """The values of a categorical filter, unescaped, or None for any other regex (PRD-F18). PRD-F16: `abc`, `a|b`,
    `^a$` or `^(a|b)$`, a value holding no unescaped character of the metacharacter set; only escapes of PRD-F19's
    set are read. PRD-F17: an empty alternative stands for empty, and `^()$`, `^$` and `|` hold only that."""
    tokens = _tokens(pattern)
    if tokens is None:
        return None
    unanchored = _unanchored(tokens)
    if unanchored is None:
        return None
    return _alternatives(*unanchored)


type _Token = tuple[str, bool]


def _tokens(pattern: str) -> list[_Token] | None:
    """The pattern's characters, each with whether it was escaped; None for an escape of a character outside PRD-F19's
    set (`_ESCAPED`), the only escapes PRD-F16 reads, or a lone backslash at the end."""
    tokens: list[_Token] = []
    index = 0
    while index < len(pattern):
        if pattern[index] == '\\':
            if index + 1 == len(pattern) or pattern[index + 1] not in _ESCAPED:
                return None
            tokens.append((pattern[index + 1], True))
            index += 2
        else:
            tokens.append((pattern[index], False))
            index += 1
    return tokens


def _bare(token: _Token, character: str) -> bool:
    return token == (character, False)


def _unanchored(tokens: list[_Token]) -> tuple[list[_Token], bool] | None:
    """PRD-F16's anchors: the tokens inside `^...$` or `^(...)$`, or all of them when unanchored, and whether `|` may
    separate alternatives (not inside `^...$` without the group); None for a `^` without its `$`, or a `$` without its
    `^`."""
    if tokens and _bare(tokens[0], '^'):
        if len(tokens) < 2 or not _bare(tokens[-1], '$'):
            return None
        inside = tokens[1:-1]
        if len(inside) >= 2 and _bare(inside[0], '(') and _bare(inside[-1], ')'):
            return inside[1:-1], True
        return inside, False
    if tokens and _bare(tokens[-1], '$'):
        return None
    return tokens, True


def _alternatives(tokens: list[_Token], alternatives_allowed: bool) -> list[str] | None:
    """PRD-F16, PRD-F17: the values between unescaped `|`s; None for a `|` where no alternative may be, or another
    unescaped metacharacter."""
    alternatives: list[list[str]] = [[]]
    for character, escaped in tokens:
        if not escaped and character == '|':
            if not alternatives_allowed:
                return None
            alternatives.append([])
        elif not escaped and character in _META:
            return None
        else:
            alternatives[-1].append(character)
    return [''.join(alternative) for alternative in alternatives]


# -- SearchBuilder conditions (PRD-F27, PRD-F30, PRD-F36, PRD-F37) ---

_STRING_CONDITIONS = frozenset(
    ['=', '!=', 'contains', '!contains', 'starts', '!starts', 'ends', '!ends', 'null', '!null']
)
_NUMBER_CONDITIONS = frozenset(['=', '!=', '<', '<=', '>', '>=', 'between', '!between', 'null', '!null'])
#: PRD-F27: the conditions each declared type takes
_CONDITIONS: dict[Kind, frozenset[str]] = {
    'string': _STRING_CONDITIONS,
    'number': _NUMBER_CONDITIONS,
    'decimal': _NUMBER_CONDITIONS,
    'date': _NUMBER_CONDITIONS | {'contains', '!contains'},
    'boolean': frozenset(['=', '!=', 'null', '!null']),
}


def _arity(condition: str) -> int:
    """PRD-F36: how many values a condition reads."""
    return 0 if condition in ('null', '!null') else 2 if condition in ('between', '!between') else 1


def _reader(kind: Kind, condition: str, engine: Engine) -> Callable[[str], Any]:
    if kind == 'number':
        return _number if engine.integer_range else _whole_number
    if kind == 'decimal':
        return _decimal_reader(engine)
    if kind == 'date':
        return _span if condition in ('contains', '!contains') else _after if condition == '>' else _day
    if kind == 'boolean':
        return _boolean
    return str


def _compared(kind: Kind, column: str, condition: str, values: Sequence[Any], engine: Engine) -> Predicate:
    """A condition that fits the column, over read values. `null` and `!null` test emptiness (PRD-F26), which NULL is;
    PRD-F37: NULL satisfies every other negative condition and no other positive one. PRD-D24: a list meets a positive
    condition when one element does (a range on that one element), a negative one when none meets its positive."""
    if condition in ('null', '!null'):
        return lambda row: _empty(kind, row[column], engine) == (condition == 'null')
    negated = condition.startswith('!')
    base = condition[1:] if negated else condition  # `!=` is the negation of `=`
    test = _test(kind, base, values, engine)

    def matches(row: Row) -> bool:
        return any(test(_as_cell(kind, cell, engine)) for cell in _elements(row[column])) != negated

    return matches


def _test(kind: Kind, base: str, values: Sequence[Any], engine: Engine) -> Callable[[Any], bool]:
    """A positive condition's test of a cell that is not NULL (`_compared` negates it for the negative one, so `!=`
    negates the same exact match). PRD-F9: text folds; `=` is an exact match, which PAD SPACE compares without
    trailing spaces (PRD section 5). PRD-F21: days compare as days, and PRD-F22's span is a range of days."""
    if kind == 'string':
        value = _fold(values[0])
        exact = _exactly(values[0], engine)
        tests: dict[str, Callable[[str], bool]] = {
            '=': lambda cell: _exactly(cell, engine) == exact,
            'contains': lambda cell: value in cell,
            'starts': lambda cell: cell.startswith(value),
            'ends': lambda cell: (
                cell.endswith(value) or (engine.like_ignores_trailing_blanks and cell.rstrip(' ').endswith(value))
            ),
        }
        return lambda cell: tests[base](cell if base == '=' else _fold(cell))
    if base in ('between', 'contains'):
        low, high = values[0] if base == 'contains' else values  # a span, or the two bounds
        return lambda cell: low <= cell <= high
    operand = values[0]
    tests_by_operand: dict[str, Callable[[Any], bool]] = {
        '=': lambda cell: cell == operand,
        '<': lambda cell: cell < operand,
        '<=': lambda cell: cell <= operand,
        '>': lambda cell: cell > operand,
        '>=': lambda cell: cell >= operand,
    }
    return tests_by_operand[base]


# -- the walk over a request, in PRD-E3's read order ---


#: The kinds searched as one value where `typed_search` (or PRD-D24) says so
_TYPED = ('number', 'decimal', 'date')


class _Reading:
    """The mistakes found while a request is read. Each part of the request (the global search, each
    column's plain search, ColumnControl search and list, each criterion, each order entry) has a place in PRD-E3's
    read order; a mistake is kept with its step and that place."""

    def __init__(self, engine: Engine, many: Collection[str]) -> None:
        self.mistakes: list[tuple[float, int, str]] = []
        self.place = 0
        self.engine = engine
        self.many = many

    def typed(self, column: str, kind: Kind) -> bool:
        """Whether a number or a date column is searched as one value (`_typed`): on a typed-search engine, and PRD-D24
        on a column of several values."""
        return kind in _TYPED and (self.engine.typed_search or column in self.many)

    def next_part(self) -> None:
        self.place += 1

    def refuse(self, step: float = 4, code: str = _INVALID_FILTER) -> None:
        self.mistakes.append((step, self.place, code))

    def read(self, reader: Callable[[str], Any], text: str) -> Any:
        try:
            return reader(text)
        except _RefusedError as mistake:
            self.refuse(mistake.step, mistake.code)
            return _NO_VALUE


def _key(column: DTColumn, declared: Mapping[str, Declared]) -> str | None:
    """PRD-P15: a column's name falls back to its `data`. PRD-P21: None for a nameless column, whose `data` is empty
    (null and an object read as empty) or the text `function` when no column is declared by that name."""
    if column.name:
        return column.name
    if not column.data or (column.data == 'function' and 'function' not in declared):
        return None
    return column.data


def _exact(
    kind: Kind, column: str, values: Sequence[str], reading: _Reading, *, control: bool = False
) -> Predicate | None:
    """A categorical filter's values or a list (`multi_values`, ColumnControl's list) matched exactly (`_wanted`), by
    any element of a list (PRD-D24). PRD-F45: the empty entry of a ColumnControl list (``control``) also matches a
    stored `''` on a string column where PRD-F26 does not call it empty (every searchable string column of the
    OpenSearch property has a keyword field)."""
    engine = reading.engine
    wanted, empty, failed = _wanted(kind, values, reading)
    if failed:
        return None

    def matches(row: Row) -> bool:
        cell = row[column]
        if empty and (_empty(kind, cell, engine) or (control and kind == 'string' and cell == '')):
            return True
        return any(
            (_exactly(each, engine) if kind == 'string' else _as_cell(kind, each, engine)) in wanted
            for each in _elements(cell)
        )

    return matches


def _wanted(kind: Kind, values: Sequence[str], reading: _Reading) -> tuple[list[Any], bool, bool]:
    """The values an exact match looks for, whether it also takes empty, and whether a value could not be read.
    PRD-F9: text folds. PRD-F20: an empty entry means empty, an entry of only white space is that value on a string
    column and empty on any other. PRD-F21, PRD-F33, PRD-F44: a value on a date, number or boolean column is read as
    `=` reads it; every entry is read, so each mistake is found. PAD SPACE compares text without trailing spaces (PRD
    section 5)."""
    engine = reading.engine
    wanted: list[Any] = []
    empty = False
    failed = False
    for value in values:
        if value == '' or (kind != 'string' and not value.strip()):
            empty = True
        elif kind == 'string':
            wanted.append(_exactly(value, engine))
        else:
            read = reading.read(_reader(kind, '=', engine), value)
            failed = failed or read is _NO_VALUE
            wanted.append(read if read is _NO_VALUE else _as_operand(kind, read, engine))
    return wanted, empty, failed


def _boolean_searched(column: str, text: str, reading: _Reading) -> Predicate | None:
    """PRD-F44: a column search on a boolean column takes only a value of PRD-F43's (white space around ignored) and
    matches it exactly; any other text is refused, several words, `!` and quotes included. Text that reduces to no
    word adds nothing (PRD-F6)."""
    positive, negated = words(text)
    if not positive and not negated:
        return None
    value = reading.read(_boolean, text)
    if value is _NO_VALUE:
        return None
    return lambda row: row[column] == value


def _global(params: DTParams, declared: Mapping[str, Declared], reading: _Reading) -> Predicate | None:
    """PRD-F1: every word is found in some searchable column of the row, and no negated word in any (PRD-F5). PRD-F41:
    the columns are those the request names that both sides mark searchable and the server declares; PRD-F38: a column
    the request names twice is covered if any of its entries is searchable. PRD-F44 leaves out boolean columns, PRD-P21
    nameless ones, and PRD-F32 number and date columns on a typed-search engine, as PRD-D24 those of several values.
    PRD-F6: text that reduces to no word is idle, also with no usable column; otherwise PRD-F13: a search over no
    usable column is refused. PRD-F18: any regex in the global search is refused, unless the text holds no word (the
    reviewer's decision of 2026-11-20). PRD-F40: a list is refused, an empty one idle."""
    reading.next_part()
    search = params.search
    if search.multi_values:
        reading.refuse()
        return None
    positive, negated = words(search.value)
    columns = _global_columns(params, declared, reading)
    if not positive and not negated:
        return None
    if search.regex or not columns:
        reading.refuse()
        return None
    return _global_match(columns, declared, reading.engine, positive, negated)


def _global_columns(params: DTParams, declared: Mapping[str, Declared], reading: _Reading) -> list[str]:
    """The columns the global search reads (PRD-F41, PRD-F38, PRD-F44, PRD-P21, PRD-F32, PRD-D24), in the request's
    order."""
    flags: dict[str, list[bool]] = {}
    for column in params.columns:
        key = _key(column, declared)
        if key is None or key not in declared:
            continue
        kind = declared[key][1]
        if declared[key][2] and kind != 'boolean' and not reading.typed(key, kind):
            flags.setdefault(key, []).append(column.searchable)
    return [key for key, marks in flags.items() if any(marks)]


def _global_match(
    columns: list[str], declared: Mapping[str, Declared], engine: Engine, positive: list[str], negated: list[str]
) -> Predicate:
    """PRD-F1: every word is found in some of the columns' texts, and no negated word in any (PRD-F5)."""
    wanted, unwanted = [_fold(word) for word in positive], [_fold(word) for word in negated]

    def matches(row: Row) -> bool:
        texts = [text for key in columns for text in _texts(declared[key][1], row[key], engine)]
        found = all(any(word in text for text in texts) for word in wanted)
        return found and not any(word in text for word in unwanted for text in texts)

    return matches


def _plain(search: Search, key: str | None, found: Declared | None, reading: _Reading) -> Predicate | None:
    """One column's search. PRD-F6: with `regex` false, text that reduces to no word (spaces only, a lone quote, a `!`
    word PRD-F35 drops) is idle, as an empty value is, wherever it is sent (a control character in it was refused
    first, PRD-F15). PRD-D6, PRD-F41, PRD-P21: one with a value or a non-empty list on a column the server does not
    declare searchable, or on a nameless one, is refused without its value being read (PRD-E3). PRD-F39: a value
    beside a list is refused. PRD-F20: a list; PRD-F16: a categorical filter, any other regex refused (PRD-F18);
    PRD-F44: a boolean column; on a typed-search engine PRD-F33 and PRD-F34 a number or a date column; PRD-F2 and
    PRD-F23: the smart search of the column's text."""
    reading.next_part()
    values = search.multi_values or []
    holds_value = bool(search.value) if search.regex else any(words(search.value))
    if not holds_value and not values:
        return None
    if key is None or found is None or not found[2]:
        reading.refuse()
        return None
    if holds_value and values:
        reading.refuse()
        return None
    return _plain_filter(found[1], key, search, values, reading)


def _plain_filter(kind: Kind, key: str, search: Search, values: list[str], reading: _Reading) -> Predicate | None:
    """A column's search that holds a value or a list, on a column that can be searched: PRD-F20, the list; PRD-F16,
    a categorical filter, any other regex refused (PRD-F18); else the column search (`_column_searched`)."""
    if values:
        return _exact(kind, key, values, reading)
    if search.regex:
        alternatives = categorical(search.value)
        if alternatives is None:
            reading.refuse()
            return None
        return _exact(kind, key, alternatives, reading)
    return _column_searched(kind, key, search.value, reading)


def _column_searched(kind: Kind, column: str, text: str, reading: _Reading) -> Predicate | None:
    """The column search of PRD-F2 on a column of any type (and ColumnControl's `contains`, PRD-F45): PRD-F44 on a
    boolean column, PRD-F33 and PRD-F34 on a number or a date column of a typed-search engine or of several values
    (PRD-D24), else the smart search of the column's text (PRD-F23)."""
    if kind == 'boolean':
        return _boolean_searched(column, text, reading)
    if reading.typed(column, kind):
        return _typed(kind, column, text, reading)
    return _searched(kind, column, text, reading.engine)


#: PRD-F45: the SearchBuilder condition each ColumnControl logic is read as; `contains` is a column search
_LOGICS = {
    'notContains': '!contains',
    'equal': '=',
    'notEqual': '!=',
    'starts': 'starts',
    'ends': 'ends',
    'empty': 'null',
    'notEmpty': '!null',
    'greater': '>',
    'greaterOrEqual': '>=',
    'less': '<',
    'lessOrEqual': '<=',
}


def _condition(kind: Kind, column: str, condition: str, values: Sequence[str], reading: _Reading) -> Predicate | None:
    """A condition that fits its column, with the values it reads, none of them empty: each value is read (PRD-F21,
    PRD-F22, PRD-F25, PRD-F43). PRD-F27: the two values of `between` and `!between` are a range in either order,
    compared as read (numbers as numbers, dates as days)."""
    read = [reading.read(_reader(kind, condition, reading.engine), value) for value in values]
    if any(value is _NO_VALUE for value in read):
        return None
    read = [_as_operand(kind, value, reading.engine) for value in read]
    if condition in ('between', '!between'):
        read = sorted(read)
    return _compared(kind, column, condition, read, reading.engine)


def _columncontrol(
    column: DTColumn, key: str | None, found: Declared | None, reading: _Reading
) -> list[Predicate | None]:
    """PRD-F45: ColumnControl's search, then its list, each a clause of its own beside the plain search (AND). A
    search is idle when its value is empty and its logic is neither `empty` nor `notEmpty`, and `contains`, the column
    search of PRD-F2, also when its text reduces to no word (PRD-F6: spaces only, a lone quote, a bare `!`), as
    `_plain` reads it; a list is idle when it is empty. On a column that cannot be searched an active one is refused
    (PRD-F41)."""
    key = key if found is not None and found[2] else None  # None: a column that cannot be searched (PRD-F41)
    found_kind: Kind = found[1] if found else 'string'
    clauses: list[Predicate | None] = []
    reading.next_part()
    search = column.columnControl.search
    active = any(words(search.value)) if search.logic == 'contains' else bool(search.value)
    if active or search.logic in ('empty', 'notEmpty'):
        clauses.append(_control_search(search.logic, search.value, key, found_kind, reading))
    reading.next_part()
    entries = column.columnControl.list
    if entries:
        if key is None:
            reading.refuse()
        else:
            clauses.append(_exact(found_kind, key, entries, reading, control=True))
    return clauses


def _control_search(logic: str, value: str, key: str | None, kind: Kind, reading: _Reading) -> Predicate | None:
    """An active ColumnControl search (PRD-F45): refused on a column that cannot be searched (``key`` None, PRD-F41);
    `contains` is the column search; any other logic is the SearchBuilder condition `_LOGICS` names, refused when it
    does not fit the type (PRD-F27). None when it is refused or adds nothing."""
    if key is None:
        reading.refuse()
        return None
    if logic == 'contains':
        return _column_searched(kind, key, value, reading)
    condition = _LOGICS[logic]
    if condition not in _CONDITIONS[kind]:
        reading.refuse()
        return None
    values = [] if condition in ('null', '!null') else [value]
    return _condition(kind, key, condition, values, reading)


def _criterion(criterion: BuilderCriterion, declared: Mapping[str, Declared], reading: _Reading) -> Predicate | None:
    """One SearchBuilder criterion. PRD-F30: one with no condition, no column, or without the values its condition
    takes (an empty value counts as missing) adds nothing. PRD-D6, PRD-F41: one on a column the server does not
    declare searchable is refused, and PRD-F27: one whose condition does not fit the declared type, each without its
    value being read (PRD-E3). PRD-F36: more values than the condition takes is refused, after the values it takes are
    read; `null` and `!null` read none. PRD-E3: a criterion on a refused column or with a condition that does not fit
    is refused even without its value; one without a condition adds nothing, since nothing can be checked (PRD-F30)."""
    reading.next_part()
    condition, name, values = criterion.condition, criterion.origData, criterion.value
    if not name or condition is None:
        return None
    found = declared.get(name)
    fits = found is not None and found[2] and condition in _CONDITIONS[found[1]]
    arity = _arity(condition)
    surplus = arity > 0 and len(values) > arity
    taken = values[:arity]
    missing = len(taken) < arity or '' in taken
    if not fits:
        reading.refuse()
        return None
    assert found is not None
    if surplus:
        _read_surplus(found[1], condition, taken, reading)
        return None
    if missing:
        return None
    return _condition(found[1], name, condition, taken, reading)


def _read_surplus(kind: Kind, condition: str, taken: list[str], reading: _Reading) -> None:
    """PRD-F36: a criterion with more values than its condition takes is refused, after the values it takes are read,
    so a mistake in one of them is found first (PRD-E3)."""
    for value in taken:
        if value:
            reading.read(_reader(kind, condition, reading.engine), value)
    reading.refuse()


def _group(group: BuilderGroup, declared: Mapping[str, Declared], reading: _Reading) -> Predicate | None:
    """PRD-F28: a group joins its children with AND or OR; an empty group, and one whose every child adds nothing,
    adds nothing (PRD-F30)."""
    children: list[Predicate] = []
    for node in group.criteria:
        child = (
            _group(node, declared, reading) if isinstance(node, BuilderGroup) else _criterion(node, declared, reading)
        )
        if child is not None:
            children.append(child)
    if not children:
        return None
    if group.logic == 'AND':
        return lambda row: all(child(row) for child in children)
    return lambda row: any(child(row) for child in children)


def _ordering(params: DTParams, declared: Mapping[str, Declared], reading: _Reading) -> list[tuple[str, bool]]:
    """PRD-O1: an entry is applied when the server declares its column orderable; refused when the request marks it
    orderable and the server does not, or the name is undeclared; skipped when both mark it unorderable, when the
    request marks an undeclared name unorderable, or on a nameless column (PRD-P21). PRD-O8: an entry on a column an
    earlier applied entry orders by is skipped. A refused entry is a mistake of step 4 (PRD-E3). The pairs are the
    column and whether it is descending."""
    applied: list[tuple[str, bool]] = []
    for entry in params.order:
        reading.next_part()
        column = params.columns[entry.column]
        key = _key(column, declared)
        if key is None:
            continue
        found = declared.get(key)
        server = found is not None and found[3]
        if column.orderable and not server:
            reading.refuse()
        elif server and all(key != name for name, _ in applied):
            applied.append((key, entry.dir == 'desc'))
    return applied


def _sorted(
    rows: Sequence[Row], applied: list[tuple[str, bool]], declared: Mapping[str, Declared], unique: str, engine: Engine
) -> list[Row]:
    """PRD-O8: the first applied entry is primary. PRD-O2: NULL is the lowest value, false before true. PRD-O6: text in
    the database's collation (`_order_key`). A decimal orders as the engine compares it (`Engine.numeric`): on SQLite
    and as doubles 12345678901234567.89, .90 and 12345678901234568.00 tie. PRD-O3, PRD-O4: the unique key breaks ties,
    equal sort keys included, in the first applied entry's direction, ascending when none is applied."""
    first_descending = applied[0][1] if applied else False
    ordered = sorted(rows, key=lambda row: row[unique], reverse=first_descending)
    for name, descending in reversed(applied):
        kind: Kind = declared[name][1]

        def sort_key(row: Row, name: str = name, kind: Kind = kind) -> Any:
            return (0, 0) if row[name] is None else (1, _order_key(_as_cell(kind, row[name], engine), engine))

        ordered.sort(key=sort_key, reverse=descending)
    return ordered


def _order_key(value: Any, engine: Engine) -> Any:
    """PRD-O6: a cell's sort key; text sorts by the engine's sort key (code-point order on SQLite), and an order by
    text where the collation is not known is out of scope."""
    if not isinstance(value, str):
        return value
    if engine.order_key is None:
        raise OutOfScopeError('an order by text where the collation is not known')
    return engine.order_key(value)


# -- step 1 of PRD-E3: control characters, lengths, words ---


def _control(text: str) -> bool:
    """PRD-F15: a Unicode control character (Cc) other than LF and CR."""
    return any(unicodedata.category(character) == 'Cc' and character not in '\n\r' for character in text)


def _step_one_filters(
    params: DTParams, declared: Mapping[str, Declared], reading: _Reading
) -> Iterator[tuple[list[str], list[str], list[str]]]:
    """The filters of the request in PRD-E3's read order, each as the values a control character is looked for in,
    the values whose length is measured and the texts whose words are counted. PRD-F14 measures each value a condition
    reads as sent: "A value no condition reads, a surplus value or that of `null`, is not measured", and PRD-F15 looks
    for a control character only in "a SearchBuilder value its condition reads (PRD-F36)", so neither looks at the
    values of an unfinished criterion: one with no condition or no column (PRD-F30), which reads none. A criterion
    with a condition and a column but too few values (a `between` with one) is still measured, value by value
    (PRD-F14, PRD-F30). PRD-F14 measures a categorical filter's alternatives "after unescaping and not
    the raw pattern", and PRD-F18 refuses any other regex, so that one is not measured. Words are counted in search
    text, ColumnControl's `contains` included, which is the column search of PRD-F2 (PRD-F45), so PRD-F14's word cap
    applies to it; not in a list, nor in a value read as one (a boolean, and on a typed-search engine or a column of
    several values a number or a date, PRD-F33, PRD-F34, PRD-D24). PRD-F40: the entries of a list on the global search
    are not read, so PRD-F14 and PRD-F15 do not apply to them and PRD-F38's bounds on lists do not count them (those
    bounds are out of scope here, so nothing counts them)."""
    search = params.search
    yield [search.value], [search.value], [search.value]
    for column in params.columns:
        key = _key(column, declared)
        kind = declared[key][1] if key is not None and key in declared else 'string'
        one_value = kind == 'boolean' or (key is not None and reading.typed(key, kind))
        yield from _column_filters(column, one_value=one_value)
    if params.searchBuilder is not None:
        for criterion in _criteria(params.searchBuilder):
            if criterion.condition is not None and criterion.origData:
                taken = criterion.value[: _arity(criterion.condition)]
                yield taken, taken, []


def _column_filters(column: DTColumn, *, one_value: bool) -> Iterator[tuple[list[str], list[str], list[str]]]:
    """A column's three filters for step 1, as `_step_one_filters` says: its plain search, ColumnControl's search and
    ColumnControl's list; ``one_value`` when the column's search is read as one value, whose words are not counted."""
    plain = column.search
    values = plain.multi_values or []
    measured = [plain.value, *values]
    if plain.regex and plain.value:
        measured = [*(categorical(plain.value) or []), *values]
    texts = [] if plain.regex or one_value else [plain.value]
    yield [plain.value, *values], measured, texts
    control = column.columnControl.search
    active = control.logic not in ('empty', 'notEmpty') and control.value
    searched = [control.value] if active else []
    yield searched, searched, searched if control.logic == 'contains' and not one_value else []
    yield column.columnControl.list, column.columnControl.list, []


def _criteria(group: BuilderGroup) -> Iterator[BuilderCriterion]:
    for node in group.criteria:
        if isinstance(node, BuilderGroup):
            yield from _criteria(node)
        else:
            yield node


def _step_one(params: DTParams, declared: Mapping[str, Declared], reading: _Reading) -> str | None:
    """PRD-E3 step 1: the first filter in read order with a mistake answers; within one filter a control character in
    any value comes first (PRD-F15), then any value over 255 code points, then more than 16 words (PRD-F14). The
    bounds of PRD-F38 and PRD-C17 are left out: the generator stays far within them."""
    for checked, measured, texts in _step_one_filters(params, declared, reading):
        if any(_control(value) for value in checked):
            return 'invalid_character'
        if any(len(value) > 255 for value in measured):
            return 'value_too_long'
        if any(sum(map(len, words(text))) > 16 for text in texts):
            return 'too_many_words'
    return None


def _stored(rows: Sequence[Row], engine: Engine) -> Sequence[Row]:
    """The rows as the database holds them: with no value where `''` was written, where it stores `''` as NULL."""
    if not engine.empty_string_is_null:
        return rows
    return [{name: None if value == '' else value for name, value in row.items()} for row in rows]


type Distance = Literal['cosine', 'l2', 'inner_product']

#: The largest coordinate the evaluator reads: pgvector sums in single precision, which holds every whole number up to
#: 2**24 exactly, so a sum of products of such coordinates over a few dimensions is exact (decision 029, "Fit")
_LARGEST_COORDINATE = 2**8
_EXACT_SUM = 2**24


@dataclass(frozen=True)
class Nearest:
    """A query vector beside the request (PRD-F49, the keyword `query_vector` of `fetch`) and the table's declaration
    of its vector column (PRD-D25, `VectorSearch`): the row field that holds each row's vector (a tuple of whole
    numbers, or None for NULL; it is no declared column and never shown), the query, the declared distance and
    `top_k`, and `max_exact_rows`, which decides only whether the evaluator answers: it gives the exact answer on
    either side (the module docstring says where a test may compare it above)."""

    field: str
    query: tuple[int, ...]
    distance: Distance = 'cosine'
    top_k: int = 100
    #: PRD-D25: None means 10,000
    max_exact_rows: int | None = None
    #: PRD-C21: True where pgvector's iterative scans are off (`hnsw.iterative_scan`, `ivfflat.iterative_scan`), so an
    #: answer of fewer than `top_k` rows above `max_exact_rows` raises `SchemaError` (`ShortAnswerError`)
    iterative_scan_off: bool = False


#: PRD-D25: what `max_exact_rows` None means
DEFAULT_MAX_EXACT_ROWS = 10_000


class ShortAnswerError(Exception):
    """PRD-C21: above `max_exact_rows`, with the iterative scans off, an answer of fewer than `top_k` rows raises
    `SchemaError`: the evaluator's reading of that request is this exception, which a test compares with the library's
    `SchemaError`. It reads the index's answer as every usable matching row, which holds where the index's candidate
    list holds every row (`tests/test_reference_properties.py` measures it on its tables)."""


class TieAtTheCutError(OutOfScopeError):
    """Above `max_exact_rows`, rows tie in distance across the `top_k` cut: the database keeps the ones its draw
    returns (PRD-C21), which no requirement names, so the evaluator gives no answer."""


def pgvector_distance(distance: Distance, stored: Sequence[int], query: Sequence[int]) -> float | None:
    """The distance pgvector computes between a stored vector and the query, or None where it is not a number (NaN),
    so the row takes no part (PRD-F49). pgvector sums in single precision, which is exact for the small whole numbers
    the evaluator reads (else `OutOfScopeError`), and then: `<->` (l2) the square root of the sum of squared
    differences, in double; `<#>` (inner_product) the negative sum of products; `<=>` (cosine) one minus the sum of
    products divided by the square root of the product of the two sums of squares, in double, the quotient kept
    within -1 and 1. A zero vector under cosine divides zero by zero: NaN (decision 029, "NULL and zero vectors")."""
    _exactly_summed(stored, query)
    if distance == 'l2':
        return math.sqrt(float(sum((a - b) ** 2 for a, b in zip(stored, query, strict=True))))
    if distance == 'inner_product':
        return float(-sum(a * b for a, b in zip(stored, query, strict=True)))
    product = sum(a * b for a, b in zip(stored, query, strict=True))
    norms = float(sum(a * a for a in stored)) * float(sum(b * b for b in query))
    if norms == 0:
        return None
    similarity = min(1.0, max(-1.0, float(product) / math.sqrt(norms)))
    return 1.0 - similarity


def _exactly_summed(stored: Sequence[int], query: Sequence[int]) -> None:
    """`OutOfScopeError` unless pgvector sums the two vectors exactly: as long as each other, of small whole numbers,
    and of so few dimensions that no sum of squares passes 2**24, which single precision holds exactly."""
    if len(stored) != len(query):
        raise OutOfScopeError('a stored vector of another length than the query')
    if any(type(each) is not int or abs(each) > _LARGEST_COORDINATE for each in (*stored, *query)):
        raise OutOfScopeError('a coordinate that is no small whole number: pgvector would round its sums')
    if len(stored) * _LARGEST_COORDINATE**2 >= _EXACT_SUM:
        raise OutOfScopeError('so many dimensions that a sum of squares could pass 2**24')


@dataclass(frozen=True)
class Beside:
    """What a request is answered with beside the declaration and the backend: the declared columns of several values
    (``many``: PRD-D24, `Column(many=True)`, MongoDB only, whose cells may be lists; none is orderable), the table's
    bound of the filtered count (``max_filtered_count``: PRD-C20, None for none), the app's ranked list of keys,
    best first (``ranked``: PRD-F48, the keyword `ranked` of `fetch`; None for no list) and a query vector with the
    table's vector column (``nearest``: PRD-F49; None for none)."""

    many: Collection[str] = ()
    max_filtered_count: int | None = None
    ranked: Sequence[Any] | None = None
    nearest: Nearest | None = None


#: Nothing beside the request: no column of several values, no bound, no list
PLAIN = Beside()


def evaluate(
    decl: Sequence[Declared],
    rows: Sequence[Row],
    params: DTParams,
    engine: Engine = SQLITE,
    beside: Beside = PLAIN,
) -> Answer | Refusal:
    """The answer the requirements give `params` over `rows`. PRD-E3: a mistake of step 1 in read order, else the
    mistake of the lowest step, the first in read order within it. PRD-F12: every filter joins with AND. PRD-C1,
    PRD-C2: the counts before and after the filters. PRD-C3: a start at or past the end gives an empty page and both
    counts. ``engine`` says what the requirements leave to the backend; the default is SQLite's reading. ``beside``
    holds the columns of several values, the table's bound and the app's ranked list.

    A ranked list (PRD-F48) is a filter of the request beside every other, so `recordsTotal` is unchanged and an empty
    list matches no row; the app's mistakes in it are not modelled (they raise before the request is read). With no
    applied order (PRD-O4's case: no entry, or every entry skipped) the rows come in its order (PRD-O9, `_ranked`);
    with one, the list only filters.

    A query vector (PRD-F49) is a filter of the request beside every other, so `recordsTotal` is unchanged: the rows
    kept are those `_nearest` keeps, and `recordsFiltered` is their number, at most `top_k`. With no applied order
    they come nearest first, a tie broken by the key (PRD-O10); with one, the vector only filters (PRD-O3, PRD-O8).
    The app's mistakes in it, and `ranked` beside it, are not modelled (they raise before the request is read).

    A bound N (PRD-C20): a request that filters (a filter of the request, a list or a query vector) and that more than
    N rows match answers `recordsFiltered` N, the key true, and its pages are the first N matches in its order; any
    other answer of such a table carries the key false, and one of a table without the bound carries none (None)."""
    read = _read(decl, rows, params, engine, beside)
    if isinstance(read, Refusal):
        return read
    stored, kept, applied, filters = read
    ordered = _ordered(decl, kept, applied, engine, beside)
    filtered, bounded, bound = len(kept), None, beside.max_filtered_count
    if bound is not None:
        bounded = filters and filtered > bound
        if bounded:
            ordered, filtered = ordered[:bound], bound
    page = ordered[params.start : params.start + params.length]
    return Answer(tuple(row[decl[0][0]] for row in page), len(stored), filtered, bounded)


def _ordered(
    decl: Sequence[Declared], kept: list[Row], applied: list[tuple[str, bool]], engine: Engine, beside: Beside
) -> list[Row]:
    """The rows kept in the answer's order: the applied order (PRD-O3, PRD-O8); with none, the ranked list's (PRD-O9)
    or, with a query vector, `_nearest`'s, nearest first and a tie by the key (PRD-O10)."""
    if beside.nearest is not None and not applied:
        return list(kept)
    unique = decl[0][0]
    ordered = _sorted(kept, applied, {column[0]: column for column in decl}, unique, engine)
    if beside.ranked is not None and not applied:
        ordered = _ranked(ordered, beside.ranked, unique)
    return ordered


def _ranked(ordered: list[Row], ranked: Sequence[Any], unique: str) -> list[Row]:
    """PRD-O9: rows in the order of their key's first place in the list (a key listed twice ranks at its first place,
    and a key no row holds is ignored). Every row ``ordered`` holds was kept by its key as stored (`_listed_keys`), so
    none matched under another spelling, which the hand-written tests of PRD-O9 pin."""
    first: dict[Any, int] = {}
    for place, key in enumerate(ranked):
        first.setdefault(key, place)
    return sorted(ordered, key=lambda row: first[row[unique]])


def matched(
    decl: Sequence[Declared],
    rows: Sequence[Row],
    params: DTParams,
    engine: Engine = SQLITE,
    beside: Beside = PLAIN,
) -> Sequence[Row] | Refusal:
    """The rows every filter of `params`, the ranked list and the query vector of ``beside`` keep (`evaluate`'s
    `recordsFiltered`, before a bound), in no order, or the refusal."""
    read = _read(decl, rows, params, engine, beside)
    return read if isinstance(read, Refusal) else read[1]


def _read(
    decl: Sequence[Declared], rows: Sequence[Row], params: DTParams, engine: Engine, beside: Beside
) -> tuple[Sequence[Row], list[Row], list[tuple[str, bool]], bool] | Refusal:
    """`evaluate`'s reading of a request: the rows as stored, those the filters, the list and the query vector keep
    (with a query vector nearest first, `_nearest`), the applied order, and whether anything filters beyond the base
    filter and the scope (PRD-C20); or the refusal."""
    declared = {column[0]: column for column in decl}
    rows = _stored(rows, engine)
    reading = _Reading(engine, beside.many)
    if (code := _step_one(params, declared, reading)) is not None:
        return Refusal(code)
    clauses = _clauses(params, declared, reading)
    applied = _ordering(params, declared, reading)
    if reading.mistakes:
        return Refusal(min(reading.mistakes, key=lambda mistake: mistake[:2])[2])
    if beside.ranked is not None:
        clauses.append(_listed_keys(beside.ranked, decl[0][0]))
    kept = [clause for clause in clauses if clause is not None]
    matching = [row for row in rows if all(clause(row) for clause in kept)]
    kept_rows, filters = _beside_vector(matching, bool(kept), decl[0][0], engine, beside)
    return rows, kept_rows, applied, filters


def _beside_vector(
    matching: list[Row], filters: bool, unique: str, engine: Engine, beside: Beside
) -> tuple[list[Row], bool]:
    """The rows kept and whether anything filters: the matching rows as they are, or with a query vector those
    `_nearest` keeps, which a vector filters (PRD-F49)."""
    if beside.nearest is None:
        return matching, filters
    if beside.ranked is not None:
        raise OutOfScopeError('a ranked list beside a query vector, which the library refuses (PRD-F49)')
    return _nearest(matching, beside.nearest, unique, engine), True


def _nearest(rows: Sequence[Row], nearest: Nearest, unique: str, engine: Engine) -> list[Row]:
    """PRD-F49, PRD-C21, PRD-O10: of the rows the filters leave, those with a usable vector (not NULL, and a distance
    that is a number: not a zero vector under cosine), the `top_k` with the smallest distances, nearest first, a tie
    broken by the unique key in its column's own order (PRD-O6, `Engine.order_key` for text). PRD-C21: when more rows
    with a vector (NULL left out, a zero vector counted) than `max_exact_rows` match, a tie in distance across the
    cut is the database's to settle (`TieAtTheCutError`), and with the iterative scans off an answer of fewer than
    `top_k` rows raises (`ShortAnswerError`)."""
    if nearest.distance == 'cosine' and not any(nearest.query):
        raise OutOfScopeError('a zero query vector under cosine, which the library refuses (PRD-F49)')
    measured = [
        (distance, row)
        for row in rows
        if row[nearest.field] is not None
        and (distance := pgvector_distance(nearest.distance, row[nearest.field], nearest.query)) is not None
    ]
    measured.sort(key=lambda pair: (pair[0], _order_key(pair[1][unique], engine)))
    bound = DEFAULT_MAX_EXACT_ROWS if nearest.max_exact_rows is None else nearest.max_exact_rows
    above = sum(row[nearest.field] is not None for row in rows) > bound
    cut = nearest.top_k
    if above and nearest.iterative_scan_off and len(measured) < cut:
        raise ShortAnswerError('above max_exact_rows, an answer of fewer than top_k rows with the iterative scans off')
    if above and 0 < cut < len(measured) and measured[cut - 1][0] == measured[cut][0]:
        raise TieAtTheCutError('above max_exact_rows, rows tie in distance across the top_k cut')
    return [row for _, row in measured[:cut]]


def _clauses(params: DTParams, declared: Mapping[str, Declared], reading: _Reading) -> list[Predicate | None]:
    """The request's filters in PRD-E3's read order: the global search, each column's search and ColumnControl's, then
    the SearchBuilder tree; None for one that adds nothing."""
    clauses = [_global(params, declared, reading)]
    for column in params.columns:
        key = _key(column, declared)
        found = declared.get(key) if key is not None else None
        clauses.append(_plain(column.search, key, found, reading))
        clauses.extend(_columncontrol(column, key, found, reading))
    if params.searchBuilder is not None:
        clauses.append(_group(params.searchBuilder, declared, reading))
    return clauses


def _listed_keys(ranked: Sequence[Any], unique: str) -> Predicate:
    """PRD-F48: a row is kept when its unique key equals a listed key as stored: the keys here are integers, which no
    key column compares otherwise, and no case folding is added (PRD-D21)."""
    wanted = set(ranked)
    return lambda row: row[unique] in wanted


# -- option lists (PRD-R8, PRD-D24) ---


def option_list(kind: Kind, column: str, rows: Sequence[Row], engine: Engine) -> tuple[tuple[str | None, int], ...]:
    """PRD-R8: a listed string or number column's entries, each value's text with the rows that selecting it finds,
    values in their order (text by code point, numbers by value) and the empty entry (None) last, when a row is empty
    (PRD-F26). Values are told apart as MongoDB's simple collation groups them: text exactly as stored, numbers by
    value, a double as the decimal its shortest text names (so 7, 7.0 and a decimal 7 are one value). PRD-D24, #493:
    on a column of several values each row counts once for each distinct value among its elements, empty ones left
    out, so the totals can add up to more than the rows; the empty entry counts the rows PRD-D24 calls empty."""
    if kind not in ('string', 'number', 'decimal'):
        raise OutOfScopeError('a list of a column that is neither text nor a number')
    totals: dict[Any, int] = {}
    empty = 0
    for row in rows:
        if _empty(kind, row[column], engine):
            empty += 1
            continue
        for value in {_listed(element) for element in _elements(row[column]) if not _empty(kind, element, engine)}:
            totals[value] = totals.get(value, 0) + 1
    ordered = sorted(totals.items(), key=lambda item: item[0])
    texts = [(value if isinstance(value, str) else format(value.normalize(), 'f'), total) for value, total in ordered]
    return (*texts, *([(None, empty)] if empty else []))


def _listed(value: Any) -> Any:
    """A listed value as a list tells it apart: text as it is, a number as a `Decimal` (a double by its shortest text,
    `repr`)."""
    if isinstance(value, str):
        return value
    return Decimal(repr(value)) if isinstance(value, float) else Decimal(value)
