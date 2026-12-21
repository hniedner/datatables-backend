"""Search by meaning, what only SQLite with the sqlite-vec extension reads: its distance functions, the exact draw, the
keys a page takes as one JSON array, and the declaration check (PRD-D25, PRD-C21, decision 030). Which databases run a
search by meaning, and what each refuses, is ``unanswered``'s."""

from __future__ import annotations

from dataclasses import dataclass
import struct
from typing import TYPE_CHECKING
from typing import cast

from sqlalchemy import JSON
from sqlalchemy import Float
from sqlalchemy import LargeBinary
from sqlalchemy import bindparam
from sqlalchemy import func
from sqlalchemy import or_
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.sql.functions import Function

from ..protocol import SchemaError
from .vector import NEAREST_KEYS

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterable

    from sqlalchemy.sql import FromClause
    from sqlalchemy.sql import Select
    from sqlalchemy.sql.elements import ColumnElement

    from ..columns import Distance
    from ..columns import VectorSearch
    from .running import Waits
    from .stored import Expr
    from .stored import RowsSelect
    from .vector import Query

#: sqlite-vec's function of each distance it has: no inner product (decision 030)
_FUNCTIONS: dict[Distance, str] = {'cosine': 'vec_distance_cosine', 'l2': 'vec_distance_l2'}
#: The bound parameter of a query vector, its float32 values as a BLOB (decision 030, point 4)
QUERY_BLOB = 'dtb_query_vector'
#: What SQLite cannot answer of a search by meaning (PRD-D25, decision 030, points 1 and 5), each with its message:
#: pgvector's options, a distance sqlite-vec lacks, child vectors (PRD-D26) and a query text fused with the vector
#: (PRD-F50), read from the declaration, whether the table has child vectors and whether a text is given
_NOT_ON_SQLITE: tuple[tuple[Callable[[VectorSearch, bool, bool], bool], str], ...] = (
    (
        lambda declared, _child, _text: declared.extension_schema is not None,
        'extension_schema names the schema of pgvector, which SQLite does not have: leave it unset there.',
    ),
    (
        lambda declared, _child, _text: declared.vector_type == 'halfvec',
        "vector_type='halfvec' is pgvector's half-precision type; sqlite-vec reads a BLOB of float32 values: declare "
        "vector_type='vector' (the default) there.",
    ),
    (
        lambda declared, _child, _text: declared.distance not in _FUNCTIONS,
        f"distance='inner_product' has no function in sqlite-vec, which computes {' and '.join(_FUNCTIONS)}: declare "
        'one of those, or use PostgreSQL with pgvector.',
    ),
    (
        lambda _declared, child, _text: child,
        'child_vectors runs on PostgreSQL with pgvector; on SQLite declare the vectors in the table.',
    ),
    (
        lambda _declared, _child, text: text,
        'a query_text beside the query vector runs on PostgreSQL; on SQLite pass the vector alone.',
    ),
)


def unanswered(dialect: str, declaration: VectorSearch, *, child: bool, text: bool, subject: str) -> str | None:
    """The message of what a database cannot answer of a search by meaning, or None (PRD-D25): ``subject`` is what
    asks (``query_vector``, ``vector_search``), ``child`` whether the table declares child vectors (PRD-D26) and
    ``text`` whether a query text is fused with the vector (PRD-F50). PostgreSQL with pgvector answers all of it;
    SQLite with sqlite-vec a vector of the table's own column, without pgvector's options (``_on_sqlite``); no other
    database any (``_elsewhere``)."""
    refusal = _REFUSALS.get(dialect, _elsewhere)
    return refusal(_Asked(dialect, declaration, child, text), subject)


@dataclass(frozen=True)
class _Asked:
    """What a search by meaning asks of a database: its dialect's name, the declaration, whether the table has child
    vectors and whether a query text is fused with the vector."""

    dialect: str
    declaration: VectorSearch
    child: bool
    text: bool


def _on_postgresql(_asked: _Asked, _subject: str) -> None:
    """PostgreSQL with pgvector answers every search by meaning."""


def _on_sqlite(asked: _Asked, subject: str) -> str | None:
    """What SQLite with sqlite-vec cannot answer (``_NOT_ON_SQLITE``), or None."""
    found = [message for refused, message in _NOT_ON_SQLITE if refused(asked.declaration, asked.child, asked.text)]
    return f'On SQLite, {subject} cannot be answered: ' + ' '.join(found) if found else None


def _elsewhere(asked: _Asked, subject: str) -> str:
    """The refusal of a database the library runs no search by meaning on."""
    return (
        f'{subject} needs PostgreSQL with pgvector or SQLite with sqlite-vec, and this table reads a {asked.dialect} '
        'database: a search by meaning runs where the vectors are stored. Elsewhere, find the nearest rows in the '
        'store that holds the vectors and pass their keys as ranked.'
    )


#: The databases that run a search by meaning, each with what it refuses of one
_REFUSALS: dict[str, Callable[[_Asked, str], str | None]] = {'postgresql': _on_postgresql, 'sqlite': _on_sqlite}


def distance(query: Query, vectors: Expr) -> ColumnElement[float]:
    """The distance of a row's vector, ``vectors``, to the query vector by sqlite-vec's function of the declared
    distance, the vector bound as its float32 values, ``QUERY_BLOB``: PRD-F49 refused every value float32 cannot hold
    before anything is sent, and no text is parsed for it (decision 030, point 4)."""
    declaration, floats = query
    packed = struct.pack(f'{len(floats)}f', *floats)
    bound = bindparam(QUERY_BLOB, packed, type_=LargeBinary())
    return Function(_FUNCTIONS[declaration.distance], vectors, bound, type_=Float())


def exact_draw(drawn: RowsSelect, top_k: int) -> Select[object]:
    """The draw over ``drawn``'s keys ``k`` and distances ``d``, the rows with a vector the filters leave: the
    ``top_k`` nearest, a tie by the key, a NULL distance (a zero vector under cosine, a NaN element) last, which the
    reader drops (``drawn_keys``). Testing the distance in ``WHERE`` would compute it twice a row (decision 030)."""
    selected = drawn.selected_columns
    return cast('Select[object]', drawn.order_by(selected.d.nulls_last(), selected.k).limit(top_k))


def drawn_keys(rows: Iterable[tuple[object, object]]) -> list[object]:
    """The keys of a draw's rows (``exact_draw``), nearest first, without those whose distance is NULL: such a row
    has no usable vector and takes no part (PRD-F49)."""
    return [key for key, gap in rows if gap is not None]


def in_draw(key: Expr) -> ColumnElement[bool]:
    """The rows whose key is among a draw's keys, bound as ``NEAREST_KEYS`` when the statement runs: one JSON array,
    which ``json_each`` reads, so a page of any number of keys is one statement (decision 030, point 10). The keys are
    read as the driver reads them (``RankedKey.raw``), each a number or a text."""
    listed = func.json_each(bindparam(NEAREST_KEYS, type_=JSON())).table_valued('value')
    return key.in_(select(listed.c.value))


async def check_sqlite(waits: Waits, declaration: VectorSearch, source: FromClause) -> bool:
    """``check_vector_search`` on SQLite (PRD-D25, decision 030, points 3 and 6): sqlite-vec loaded on the connection
    (``_check_loaded``), and the vector column readable with every value a BLOB of ``dimensions`` float32 values or
    NULL, counted over the whole table, as such a value fails a request that keeps its row or, as a JSON array text, is
    read as a vector though the column holds BLOBs. The message names no key."""
    await _check_loaded(waits)
    column = source.columns[declaration.field]
    width = 4 * declaration.dimensions
    malformed = or_(func.typeof(column).not_in(['blob', 'null']), func.length(column) != width)
    try:
        found = (await waits.execute(select(func.count()).select_from(source).where(malformed))).scalar_one()
    except OperationalError as refused:
        _reraise_unless(refused, 'no such column', 'no such table')
        raise SchemaError(
            f'the vector column {declaration.field} of {source} cannot be read: the table has no such column, or the '
            'connection finds no such table.'
        ) from refused
    if found:
        raise SchemaError(
            f'vector_search on the column {declaration.field} cannot be answered: {found} rows hold a value that is no '
            f'BLOB of {declaration.dimensions} float32 values ({width} bytes). Such a value fails a request whose '
            'filters keep its row, or, as a text of a JSON array, is read as a vector though the column holds BLOBs. '
            f"Find them with WHERE typeof({declaration.field}) NOT IN ('blob', 'null') OR "
            f'length({declaration.field}) <> {width}.'
        )
    return True


async def _check_loaded(waits: Waits) -> None:
    """Raises ``SchemaError`` where sqlite-vec is not loaded on the connection (``vec_version()`` is no function);
    any other failure of the database (a locked file, one that cannot be opened) is its own error, unchanged."""
    try:
        _ = await waits.execute(select(func.vec_version()), beside=True)
    except OperationalError as refused:
        _reraise_unless(refused, 'no such function')
        raise SchemaError(
            'sqlite-vec is not loaded on this connection, so every search by meaning fails: load it on each '
            'connection with a connect listener (the usage guide shows it for pysqlite and aiosqlite).'
        ) from refused


def _reraise_unless(refused: OperationalError, *causes: str) -> None:
    """Raises ``refused`` again, unchanged, unless SQLite's message names one of ``causes``: only those are the
    declaration's findings."""
    if not any(cause in str(refused.orig) for cause in causes):
        raise refused
