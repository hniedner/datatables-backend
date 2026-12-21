"""Search by meaning, what only PostgreSQL with pgvector reads: its vector type and distance operators, its
iterative-scan settings, and the number that keeps each request's statement apart (PRD-D25, PRD-C21)."""

from __future__ import annotations

import itertools
import secrets
from typing import TYPE_CHECKING
from typing import override

from sqlalchemy import BigInteger
from sqlalchemy import Float
from sqlalchemy import String
from sqlalchemy import bindparam
from sqlalchemy import cast as sql_cast
from sqlalchemy import func
from sqlalchemy import literal_column
from sqlalchemy import select
from sqlalchemy import true
from sqlalchemy.types import UserDefinedType

from ..protocol import SchemaError

if TYPE_CHECKING:
    from sqlalchemy.engine import Dialect
    from sqlalchemy.sql import Select
    from sqlalchemy.sql.elements import ColumnElement

    from ..columns import Distance
    from ..columns import VectorSearch
    from .running import Waits
    from .stored import Expr
    from .vector import Nearest
    from .vector import Query

#: Each request's own number in the statements that carry its query vector (``fresh_condition``), counted from a random
#: start so that processes behind one pooler, which may share a prepared statement by its text, do not repeat each other
_REQUESTS = itertools.count(secrets.randbits(62))
#: pgvector's operator of each distance (PRD-D25)
_DISTANCE_OPERATORS: dict[Distance, str] = {'cosine': '<=>', 'l2': '<->', 'inner_product': '<#>'}
#: The bound parameter of a query vector, as pgvector reads it in text (PRD-F49)
QUERY_VECTOR = 'dtb_query_vector'


class PGVector(UserDefinedType[object]):
    """pgvector's ``vector``, which the query vector, bound as text, is cast to: every PostgreSQL driver binds text,
    so the library needs no pgvector package (decision 029). ``name`` is the type as a statement names it, qualified
    by a declared ``extension_schema`` (``pgvector_names``)."""

    cache_ok: bool | None = True

    def __init__(self, name: str = 'vector') -> None:
        self.name: str = name

    @override
    def get_col_spec(self, **_: object) -> str:
        return self.name


def pgvector_names(declaration: VectorSearch, dialect: Dialect) -> tuple[str, str]:
    """pgvector's type the distance is computed in (``vector_type``, without dimensions) and the declared distance's
    operator as a statement names them (PRD-D25): with an ``extension_schema``, qualified by it, quoted by the
    dialect's identifier rules, as ``"Ext".vector`` and ``OPERATOR("Ext".<=>)``, the only forms that find them outside
    the search_path. SQLAlchemy's ``schema_translate_map`` rewrites neither, as the operator is text inside
    ``OPERATOR(...)``."""
    operator = _DISTANCE_OPERATORS[declaration.distance]
    if declaration.extension_schema is None:
        return declaration.vector_type, operator
    schema = dialect.identifier_preparer.quote_schema(declaration.extension_schema)
    return f'{schema}.{declaration.vector_type}', f'OPERATOR({schema}.{operator})'


def distance(query: Query, vectors: Expr, dialect: Dialect) -> tuple[ColumnElement[float], str]:
    """The distance of a row's vector, ``vectors``, to the query vector by the declared distance's operator, and
    pgvector's type it is computed in (``pgvector_names``): the vector bound as text, ``QUERY_VECTOR``, and cast to that
    type (under ``vector_type='halfvec'`` the column too, both to ``halfvec(dimensions)``: decision 029)."""
    declaration, floats = query
    text = '[' + ','.join(map(repr, floats)) + ']'
    vector_type, operator = pgvector_names(declaration, dialect)
    column: Expr = vectors
    compared = PGVector(vector_type)
    if declaration.vector_type == 'halfvec':
        compared = PGVector(f'{vector_type}({declaration.dimensions})')
        column = sql_cast(vectors, compared)
    computed = column.op(operator, return_type=Float())(
        sql_cast(bindparam(QUERY_VECTOR, text, type_=String()), compared)
    )
    return computed, vector_type


def scan_settings(vector_type: str) -> Select[str | None, str | None, str, str, bool]:
    """pgvector's iterative-scan settings (PRD-C21), the role the app logged in as (whose settings apply at login, also
    after a `SET ROLE`) and the database, read where an index's draw comes back short. `current_setting(name, true)` is
    NULL for a setting no loaded library defines, and a server backend loads pgvector's library only once a statement
    there uses its type: a statement-mode pooler, or autocommit behind a transaction-mode one, may give this statement
    a backend that never ran the draw, so a constant cast to ``vector_type`` (``pgvector_names``) beside the settings
    loads it first, and NULL then means pgvector before 0.8.0. Typed `str`, a setting no loaded library defines reads
    None."""
    return select(
        func.current_setting(literal_column("'hnsw.iterative_scan'"), true(), type_=String()),
        func.current_setting(literal_column("'ivfflat.iterative_scan'"), true(), type_=String()),
        func.session_user(type_=String()),
        func.current_database(type_=String()),
        sql_cast(literal_column("'[0]'"), PGVector(vector_type)).is_not(None),
    )


def scans_off(nearest: Nearest, found: int, settings: tuple[str | None, str | None], connected: tuple[str, str]) -> str:
    """``SchemaError``'s message for an index's short draw with neither iterative scan on (PRD-C21): both settings as
    the server gave them, how to set one (``scans_fix``), the other cause (rows the index does not hold), and the
    floor 0.8.0. It holds no value of the request."""
    return (
        f'The nearest rows of the vector column {nearest.field} came back short: above max_exact_rows '
        f'({nearest.exact_up_to}) the index answered {found} of top_k ({nearest.top_k}) rows, and '
        f'{scans_fix(settings, connected, nearest.vector_type)} Rows the index does not hold (a zero vector under '
        'cosine) also shorten the answer; with the setting on, such a short answer is kept and logged. Neither setting '
        'exists before pgvector 0.8.0: an older pgvector needs an upgrade to 0.8.0 or later.'
    )


async def check_scans(waits: Waits, nearest: Nearest, found: int) -> None:
    """Raises ``SchemaError`` for an index's draw of fewer than ``top_k`` rows (PRD-C21) with neither of pgvector's
    iterative scans on, or neither known (pgvector before 0.8.0), as a scan under a filter then stops at its candidate
    list. With one scan on and the other off the rows are kept, as which index answered is not known. The settings are
    read on the draw's own connection, beside a vector cast (``scan_settings``)."""
    hnsw, ivfflat, role, database, _ = (await waits.execute(scan_settings(nearest.vector_type), beside=True)).one()
    if all(setting in (None, 'off') for setting in (hnsw, ivfflat)):
        raise SchemaError(scans_off(nearest, found, (hnsw, ivfflat), (role, database)))


def scans_fix(settings: tuple[str | None, str | None], connected: tuple[str, str], vector_type: str) -> str:
    """Both iterative-scan settings as the server gave them, what that does to an index scan, and how to turn one on
    for the role the app logs in as (``connected``: it and the database) in a session that has used ``vector_type``:
    the fix that a short draw's ``SchemaError`` and ``check_vector_search`` give, from this one place (PRD-C21,
    PRD-D25)."""
    hnsw, ivfflat = (setting or 'not set' for setting in settings)
    role, database = (_pg_quoted(name) for name in connected)
    return (
        f"pgvector's iterative scans are both disabled (hnsw.iterative_scan: {hnsw}; ivfflat.iterative_scan: "
        f'{ivfflat}), so an index scan stops at its candidate list (hnsw.ef_search, 40 by default) or its probed lists '
        '(ivfflat.probes), and returns fewer rows still under a filter. Enable the setting of your index type for the '
        'role the app logs in as or for the database, in a session that has first run SELECT '
        f"CAST('[0]' AS {vector_type}); (until a session has used the vector type, a role without superuser is "
        f'refused the setting), then reconnect: ALTER ROLE {role} SET hnsw.iterative_scan = relaxed_order; or ALTER '
        f'DATABASE {database} SET hnsw.iterative_scan = relaxed_order; (ivfflat.iterative_scan = relaxed_order '
        'for an IVFFlat index). The setting applies to every query of that role or database: under relaxed_order an '
        "index returns rows slightly out of distance order, so the app's own nearest-neighbour queries sort them "
        'again by the distance, as the library sorts its own.'
    )


def _pg_quoted(name: str) -> str:
    """``name`` as a PostgreSQL identifier in double quotes."""
    return '"' + name.replace('"', '""') + '"'


def fresh_condition() -> ColumnElement[bool]:
    """A condition that always holds, holding a number no other request's statement holds, rendered into the
    statement's text when it runs (``literal_execute``): the planner folds it away, and no statement that carries a
    query vector is ever executed twice with the same text. A driver that prepares a statement it sees again
    (asyncpg always, psycopg 3 from its sixth execution) would otherwise let PostgreSQL switch it to a generic plan
    after five custom ones, which never uses the HNSW index under a scope and parses the vector's text once per row:
    1,460 ms against 44 (MEASURED, #609, docs/databases.md). SQLAlchemy's compiled cache keeps one entry, as the
    number is a bind until the statement runs."""
    return bindparam('dtb_request', next(_REQUESTS), type_=BigInteger(), literal_execute=True) >= literal_column('0')
