"""An adapter for one table of a SQLite database, read with Python's `sqlite3` and nothing else: `SqliteAdapter` for
`fetch_sync` and `AsyncSqliteAdapter` for `fetch` (PRD-X1).

What it asks of the table: a day is stored as the text `YYYY-MM-DD`, a boolean as 0 or 1, and a number as SQLite's own
integer or floating-point number. The rules of the library it has to keep are few, and each is where the code is:

- a value is bound (`?`), a name is quoted, and every condition keeps its own parentheses;
- `NOT` finds the rows without a value too, where SQL's own leaves them out;
- `''` is no value on a string field;
- a value SQLite cannot take is refused in `compile`, before anything is sent.
"""

from collections.abc import Callable
from collections.abc import Collection
from collections.abc import Mapping
from collections.abc import Sequence
from datetime import date
from decimal import Decimal
import sqlite3

from datatables_backend import SchemaError
from datatables_backend._adapters import And
from datatables_backend._adapters import FilterNode
from datatables_backend._adapters import InList
from datatables_backend._adapters import Missing
from datatables_backend._adapters import Not
from datatables_backend._adapters import Or
from datatables_backend._adapters import OrderEntry
from datatables_backend._adapters import Range
from datatables_backend._adapters import RefusedValueError
from datatables_backend._adapters import SourceField
from datatables_backend._adapters import TextMatch
from datatables_backend._adapters import ValueCounts

#: A condition as SQL text, and the values of its `?` in their order
type Clause = tuple[str, tuple[object, ...]]

#: SQLite takes at most 32,766 values in one statement; the rest is left to the other filters of the request
MOST_VALUES = 30_000


def quoted(name: str) -> str:
    """A table's or a column's name, whatever characters it holds."""
    return '"' + name.replace('"', '""') + '"'


class SqliteAdapter:
    """One table of one database.

    ``database`` names the database, such as the path of its file: with the table it says which rows are read.
    ``integers`` are the columns that store whole numbers of 64 bits, since a field says `number` and no more.
    ``most_values`` is the longest list one condition takes.
    """

    supports: frozenset[str] = frozenset()

    def __init__(
        self, database: str, table: str, *, integers: Collection[str] = (), most_values: int = MOST_VALUES
    ) -> None:
        self.source = f'{quoted(database)}.{quoted(table)}'
        self._table = table
        self._integers = frozenset(integers)
        self._most_values = most_values

    # -- filters: nothing is sent here

    def compile(self, node: FilterNode) -> Clause:
        match node:
            case And():
                return _joined('AND', [self.compile(each) for each in node.nodes])
            case Or():
                return _joined('OR', [self.compile(each) for each in node.nodes])
            case Not():
                sql, values = self.compile(node.node)
                return f'NOT coalesce({sql}, 0)', values  # NULL, "unknown", counts as "no match"
            case _:
                return self._condition(node)

    def _condition(self, node: object) -> Clause:
        match node:
            case TextMatch():
                return _text_match(node)
            case InList():
                return self._in_list(node)
            case Range():
                return self._range(node)
            case Missing():
                return _missing(node.field), ()
            case _:  # a kind of a later version: leaving it out would show rows the user excluded
                raise TypeError(f'This adapter compiles no {type(node).__name__}.')

    def _in_list(self, node: InList) -> Clause:
        if len(node.values) > self._most_values:
            raise RefusedValueError(node.field, f'a list of at most {self._most_values} values')
        column, mark = quoted(node.field.source), '?'
        if node.fold:
            column, mark = f'lower({column})', 'lower(?)'
        values = tuple(self._bound(node.field, value) for value in node.values)
        return f'({column} IN ({", ".join([mark] * len(values))}))', values

    def _range(self, node: Range) -> Clause:
        ends = [(end, sign) for end, sign in ((node.lower, '>'), (node.upper, '<')) if end is not None]
        column = quoted(node.field.source)
        sql = ' AND '.join(f'{column} {sign}{"=" if end.included else ""} ?' for end, sign in ends)
        return f'({sql})', tuple(self._bound(node.field, end.value) for end, _ in ends)

    def _bound(self, field: SourceField, value: object) -> object:
        """``value`` as `sqlite3` takes it. It takes no `Decimal`, no `date` and no whole number past 64 bits."""
        match value:
            case bool() | str():
                return value
            case date():
                return value.isoformat()
            case int() | Decimal():
                return self._number(field, value)
            case _:
                raise TypeError(f'The column "{field.name}" was given a {type(value).__name__}.')

    def _number(self, field: SourceField, value: int | Decimal) -> int | float:
        within = -(2**63) <= value < 2**63
        if field.source in self._integers and not within:
            raise RefusedValueError(field, 'a number between -9223372036854775808 and 9223372036854775807')
        if within and value == int(value):
            return int(value)  # a whole Decimal too: as a float, 2 ** 53 + 1 is the number before it
        if Decimal(repr(float(value))) != value:
            raise RefusedValueError(field, 'a number of at most 15 digits')
        return float(value)

    # -- queries

    def _from_where(self, clause: Clause | None) -> Clause:
        sql, values = ('1', ()) if clause is None else clause  # by None alone: an empty clause is not every row
        return f'FROM {quoted(self._table)} WHERE {sql}', values

    def page(  # noqa: PLR0913  # the interface's own signature
        self,
        handle: sqlite3.Connection,
        clause: Clause | None,
        *,
        order: Sequence[OrderEntry],
        fields: Sequence[SourceField],
        start: int,
        length: int | None,
    ) -> list[Mapping[str, object]]:
        rows, values = self._from_where(clause)
        names = ', '.join(quoted(field.source) for field in fields)
        # SQLite sorts NULL below every value, as the library asks; another database may need NULLS FIRST and LAST
        by = ', '.join(f'{quoted(entry.field.source)} {"DESC" if entry.descending else "ASC"}' for entry in order)
        sql = f'SELECT {names} {rows} ORDER BY {by} LIMIT ? OFFSET ?'
        found = handle.execute(sql, (*values, -1 if length is None else length, start))
        return [{f.source: _read(f, cell) for f, cell in zip(fields, row, strict=True)} for row in found]

    def count(self, handle: sqlite3.Connection, clause: Clause | None, *, limit: int | None) -> int:
        rows, values = self._from_where(clause)
        sql = f'SELECT count(*) FROM (SELECT 1 {rows} LIMIT ?)'  # noqa: S608  # names are quoted, values bound
        return handle.execute(sql, (*values, -1 if limit is None else limit)).fetchone()[0]

    def values(
        self, handle: sqlite3.Connection, clause: Clause | None, *, field: SourceField, limit: int
    ) -> ValueCounts:
        """Each value with its rows. No value is NULL here, one group, and sorts first, so no limit cuts it off."""
        rows, values = self._from_where(clause)
        value = f'CASE WHEN {_missing(field)} THEN NULL ELSE {quoted(field.source)} END'
        sql = f'SELECT {value}, count(*) {rows} GROUP BY 1 ORDER BY 1 LIMIT ?'
        found = handle.execute(sql, (*values, limit + 2)).fetchall()
        counts = [(_read(field, cell), count) for cell, count in found if cell is not None]
        missing = sum(count for cell, count in found if cell is None)
        return ValueCounts(counts=counts[:limit], missing=missing, truncated=len(counts) > limit)

    def check(self, handle: sqlite3.Connection, fields: Sequence[SourceField]) -> None:
        """The table's own list of columns is read: SQLite takes a quoted name it does not know as a text."""
        found = {name for (name,) in handle.execute('SELECT name FROM pragma_table_info(?)', (self._table,))}
        if lacking := sorted({field.source for field in fields} - found):
            raise SchemaError(f'The table {self._table} has no column {", ".join(lacking)}.')


def _joined(word: str, clauses: Sequence[Clause]) -> Clause:
    """The clauses joined in halves: SQLite takes an expression 1,000 deep, and `a AND b AND c` is one deeper each."""
    if len(clauses) == 1:
        return clauses[0]
    half = len(clauses) // 2
    (left, first), (right, second) = _joined(word, clauses[:half]), _joined(word, clauses[half:])
    return f'({left} {word} {right})', first + second


def _text_match(node: TextMatch) -> Clause:
    """In any case: SQLite's `LIKE` and `lower` fold the letters A to Z. `%` and `_` are the user's own characters."""
    column = quoted(node.field.source)
    if node.where == 'whole':
        return f'(lower({column}) = lower(?))', (node.value,)
    text = node.value.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
    pattern = {'any': f'%{text}%', 'start': f'{text}%', 'end': f'%{text}'}[node.where]
    return f"(CAST({column} AS TEXT) LIKE ? ESCAPE '\\')", (pattern,)


def _missing(field: SourceField) -> str:
    column = quoted(field.source)
    return f"({column} IS NULL OR {column} = '')" if field.type == 'string' else f'({column} IS NULL)'


#: How a stored cell becomes the value its declared type says; any other is one already
_READ: dict[str, Callable[..., object]] = {'boolean': bool, 'date': date.fromisoformat}


def _read(field: SourceField, cell: object) -> object:
    return cell if cell is None or field.type not in _READ else _READ[field.type](cell)


class AsyncSqliteAdapter:
    """`SqliteAdapter` for `fetch`: the same filters and queries behind awaitable methods. `sqlite3` answers at once, so
    nothing is awaited here; an adapter over an async driver awaits its calls."""

    supports: frozenset[str] = frozenset()

    def __init__(self, sync: SqliteAdapter) -> None:
        self.source = sync.source
        self._sync = sync

    def compile(self, node: FilterNode) -> Clause:
        return self._sync.compile(node)

    async def page(  # noqa: PLR0913  # the interface's own signature
        self,
        handle: sqlite3.Connection,
        clause: Clause | None,
        *,
        order: Sequence[OrderEntry],
        fields: Sequence[SourceField],
        start: int,
        length: int | None,
    ) -> Sequence[Mapping[str, object]]:
        return self._sync.page(handle, clause, order=order, fields=fields, start=start, length=length)

    async def count(self, handle: sqlite3.Connection, clause: Clause | None, *, limit: int | None) -> int:
        return self._sync.count(handle, clause, limit=limit)

    async def values(
        self, handle: sqlite3.Connection, clause: Clause | None, *, field: SourceField, limit: int
    ) -> ValueCounts:
        return self._sync.values(handle, clause, field=field, limit=limit)

    async def check(self, handle: sqlite3.Connection, fields: Sequence[SourceField]) -> None:
        self._sync.check(handle, fields)
