"""The server's declaration of a table's columns."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import KW_ONLY
from dataclasses import dataclass
from typing import Literal

from .cache import check_at_least_one

type ColumnType = Literal['string', 'number', 'date', 'boolean']


@dataclass(frozen=True)
class Column:
    """A column the client may see, search, filter and sort on.

    Args:
        name: The name the client uses: ``columns[i].name``, or ``columns[i].data`` when the name is no declared
            column's (PRD-P15). A SearchBuilder ``origData`` names it when the first request column of that
            ``data`` is this column, or, with no request column of that ``data``, when it is this name (PRD-D6).
        field: The source's name for it (a SQL column, an index field or a document field), when it differs from
            ``name``.
        type: How its filters are built: ``'string'``, ``'number'``, ``'date'`` or ``'boolean'``. The client's
            SearchBuilder type is never used. ``None`` lets the backend decide: SQL reads the column's SQL type (a
            MySQL ``TINYINT(1)`` read by reflection is a number, so declare it ``'boolean'``), OpenSearch and MongoDB
            assume a string, so a field of numbers, dates or booleans is declared with its type.
        searchable: Whether the global search and column searches may use it.
        orderable: Whether the client may sort on it. ``None`` lets the backend decide: yes, except for an OpenSearch
            string column that is analysed text only, which has no whole string to sort by (declaring that one
            orderable raises ``SchemaError``).
        search_value: Transforms a string the user searches this column for before it reaches the query, for example
            to encrypt or encode it the way the source stores it. The column must be a string (PRD-D14, else
            ``SchemaError``), and its searches compare the whole transformed value by equality (PRD-D15 to PRD-D18).
            The result is sent as it is: SQL binds it, OpenSearch sends it as its JSON value (a ``Decimal`` as a float,
            and opensearch-py writes a datetime in ISO form, with a ``T``), and MongoDB as PyMongo encodes it under the
            client's codec options, so return the value as the source holds it.
        fold_case: Whether an exact match on a string column (SearchBuilder's ``=`` and ``!=``, a multi-select, a
            ``multi_values`` list) ignores case. ``False`` sends a plain comparison, which a plain index on the
            column can serve and which matches case as the column's collation or the field's mapping decides (an
            ``Enum``'s shown value in its own letters, and in PostgreSQL's native type without the index).
            Searches ignore case either way, and a column of another type does not read it. In SQL only a column
            whose SQLAlchemy type is a string type or an ``Enum`` is folded, whatever this says: a column with a type
            of its own (a ``TypeDecorator``, ``Uuid``) compares as that type compares, and an expression without a
            type is compared as sent.
        options: Whether the answer lists the column's distinct values: with their row counts for SearchPanes when
            the request asks for them, for ColumnControl on every answer, and for SearchBuilder when the table is built
            with ``searchbuilder_options=True`` (PRD-R8). So every request whose columns include it reads every row of
            the column (or every entry of its index): give the table an ``options_cache`` (PRD-C19).
        many: Whether its field holds several values, an array of scalars (a scalar counting as an array of one): a
            filter then matches a row when any of them matches, a negation a row where none does ("empty" a row with no
            element that is not empty), and the row shows them as a list. Only a ``MongoTable`` takes it (the other
            tables raise ``SchemaError``); such a column is not orderable, and declaring it ``orderable=True`` raises
            ``SchemaError`` (#489).
    """

    name: str
    _: KW_ONLY
    field: str | None = None
    type: ColumnType | None = None
    searchable: bool = True
    orderable: bool | None = None
    search_value: Callable[[str], object] | None = None
    fold_case: bool = True
    options: bool = False
    many: bool = False

    @property
    def source(self) -> str:
        """The source's name for the column."""
        return self.field or self.name


type Distance = Literal['cosine', 'l2', 'inner_product']

#: The distances a vector column is compared by (PRD-D25), the library's names for pgvector's ``<=>``, ``<->``, ``<#>``
DISTANCES: tuple[Distance, ...] = ('cosine', 'l2', 'inner_product')
type VectorType = Literal['vector', 'halfvec']

#: pgvector's types a distance is computed in (PRD-D25)
VECTOR_TYPES: tuple[VectorType, ...] = ('vector', 'halfvec')
#: The longest vector pgvector stores
MAX_DIMENSIONS = 16_000
#: The most rows one request ranks (decision 029)
MAX_TOP_K = 1_000
#: The most neighbours a search engine takes, as OpenSearch's ``k`` and Elasticsearch's ``num_candidates`` (#722)
MOST_CANDIDATES = 10_000
#: The most rows a search by meaning or a query text ranks when no ``top_k`` is declared (PRD-D25, PRD-F50)
DEFAULT_TOP_K = 100
#: What ``max_exact_rows=None`` means (PRD-D25, PRD-C21)
DEFAULT_MAX_EXACT_ROWS = 10_000


@dataclass(frozen=True)
class VectorSearch:
    """The table's vector column, which a query vector passed to ``fetch`` is compared with (PRD-D25, PRD-F49).

    On every SQL database but PostgreSQL with pgvector every answer is exact, at every size, so ``max_exact_rows`` has
    no effect there, but on Oracle, where a number asks for the vector index; what a database cannot answer of the
    declaration (pgvector's ``extension_schema`` and ``vector_type='halfvec'`` everywhere else, and a distance or a
    size a database lacks) raises ``SchemaError`` at the first request with a query vector, before any statement.
    PRD-D25 names the databases, and docs/databases.md gives each one's rules.

    Args:
        field: The source's name for the vector column, as ``Column.field`` names a column's. It is never shown.
        dimensions: The vector's length, a whole number from 1 to 16,000 (pgvector's largest), declared so that
            nothing is read from the database per request.
        distance: ``'cosine'``, ``'l2'`` or ``'inner_product'``: pgvector's ``<=>``, ``<->`` and ``<#>``.
        top_k: The most rows one request ranks, a whole number from 1 to 1,000: the rows kept are at most these
            nearest ones, and ``recordsFiltered`` is their number.
        max_exact_rows: On PostgreSQL, the most rows with a vector (child rows under child vectors) a request may match
            for its nearest rows to be exact in any case (PRD-C21). ``None``, the default, means 10,000, and a request
            with a filter that matches more is still answered well: by the rows that pass it among the 1,000 nearest
            without it (``top_k`` up to 100), else exactly up to 500,000 matching rows, else by the index, with the
            WARNING ``datatables_nearest_rows_approximate``. A number, a whole one of at least ``top_k``, is the only
            bound: above it the index answers every request, which under a filter whose rows lie far from the query can
            be a full page of wrong rows, with nothing logged. On Oracle ``None`` is exact at every size, and above a
            number a request without a filter gets the index's answer, one with a filter the rows that pass it among
            the 1,000 nearest without it (``top_k`` up to 100), else an exact answer. On Elasticsearch, the most
            documents with a vector (nested vectors under ``nested_vectors``) a request with a filter may match for
            each to be scored, which reads their full vectors: 10,000 with ``None``, and more only where the server's
            memory holds them. Above it Elasticsearch's own filtered search answers, which can be a full page of wrong
            documents, with the same WARNING where the number is not set. OpenSearch refuses it with ``SchemaError``.
            No effect elsewhere, where every answer is exact.
        extension_schema: The schema pgvector is installed in, which then qualifies the distance operator and the
            vector type in every statement; ``None`` lets the search_path find it.
        vector_type: pgvector's type the distance is computed in: ``'vector'``, or ``'halfvec'`` for a ``halfvec``
            column or a ``vector`` column under a ``halfvec(dimensions)`` expression index; under ``'halfvec'`` both
            the column and the query vector are cast to ``halfvec(dimensions)``.
        distance_column: The name of a row field, not a source column, under which every row of every answer carries
            its distance to the query vector as ``distance`` defines it: the cosine distance, the L2 distance, or the
            inner product negated (pgvector's ``<#>``), a ``float``; ``None`` for a request without a query vector, a
            row without a usable vector, or a distance that is no finite number. The field is shown, never searched
            or ordered by, and named like no declared column. ``None``, the default, adds no field. Taken by
            ``SQLTable``, ``DjangoTable`` and ``SearchTable``.
        candidates: On ``SearchTable``, how many neighbours each search of the nearest documents asks each shard for, of
            which the page keeps ``top_k``: a whole number from ``top_k`` to 10,000. ``None``, the default, asks
            OpenSearch for 10,000 under a filter and else for twice ``top_k`` and at least 500, and Elasticsearch for
            six times ``top_k`` and at least 2,000. A field mapped ``mode: on_disk`` on OpenSearch, and any rounded
            one on Elasticsearch (its default), reads a full vector for each neighbour, and is faster with fewer where
            memory does not hold them; fewer can miss some of the nearest documents. On Elasticsearch
            it also ends the exact answers to requests with a filter, unless ``max_exact_rows`` is set too, and then
            holds above that number. A SQL table refuses it.

    Raises:
        TypeError: an argument of the wrong type (a bool is no whole number).
        ValueError: an argument outside its range, an empty ``field`` or ``extension_schema``, or a
            ``max_exact_rows`` or ``candidates`` below ``top_k``.
    """

    field: str
    dimensions: int
    _: KW_ONLY
    distance: Distance = 'cosine'
    top_k: int = 100  # DEFAULT_TOP_K, written out: the API check reads a name as another default
    max_exact_rows: int | None = None
    extension_schema: str | None = None
    vector_type: VectorType = 'vector'
    distance_column: str | None = None
    candidates: int | None = None

    def __post_init__(self) -> None:
        _check_name('field', self.field, 'the name of the vector column in the source')
        _check_whole('dimensions', self.dimensions, MAX_DIMENSIONS, 'the length of the vectors the column holds')
        if self.distance not in DISTANCES:
            raise ValueError(
                f"distance must be 'cosine', 'l2' or 'inner_product', not {self.distance!r}: pass the library's name "
                "for the distance the column's index is built for (pgvector's <=>, <-> or <#>)."
            )
        _check_whole('top_k', self.top_k, MAX_TOP_K, 'the most rows one request ranks')
        if self.max_exact_rows is not None:
            _ = check_at_least_one('max_exact_rows', self.max_exact_rows, 'None for 10,000, or a whole number')
            if self.max_exact_rows < self.top_k:
                raise ValueError(
                    f'max_exact_rows is {self.max_exact_rows}, below top_k, {self.top_k}: pass a max_exact_rows of at '
                    'least top_k, or None for 10,000.'
                )
        _check_optional_name('extension_schema', self.extension_schema, 'the schema pgvector is installed in, or None')
        _check_vector_type(self.vector_type)
        _check_optional_name(
            'distance_column', self.distance_column, 'the name of the row field the distance is shown as, or None'
        )
        _check_candidates(self.candidates, self.top_k)

    @property
    def exact_up_to(self) -> int:
        """``max_exact_rows`` in effect: None means 10,000."""
        return DEFAULT_MAX_EXACT_ROWS if self.max_exact_rows is None else self.max_exact_rows


def _check_name(name: str, value: object, meaning: str) -> None:
    """``TypeError`` unless ``value`` is a ``str``, ``ValueError`` if it is empty."""
    if not isinstance(value, str):
        raise TypeError(f'{name} must be a str, not {type(value).__name__}: pass {meaning}.')
    if not value:
        raise ValueError(f'{name} is empty: pass {meaning}.')


def _check_optional_name(name: str, value: object, meaning: str) -> None:
    """``_check_name`` unless ``value`` is None."""
    if value is not None:
        _check_name(name, value, meaning)


def _check_vector_type(value: object) -> None:
    """``TypeError`` unless ``value`` is a ``str``, ``ValueError`` unless it is one of ``VECTOR_TYPES``."""
    fix = (
        f"vector_type must be 'vector' or 'halfvec', not {value!r}: pass 'halfvec' for a halfvec column or a vector "
        "column under a halfvec expression index, else 'vector'."
    )
    if not isinstance(value, str):
        raise TypeError(fix)
    if value not in VECTOR_TYPES:
        raise ValueError(fix)


def _check_whole(name: str, value: object, highest: int, meaning: str) -> None:
    """``TypeError`` unless ``value`` is a whole number (a bool is none), ``ValueError`` unless it is from 1 to
    ``highest``."""
    fix = f'{name} must be a whole number from 1 to {highest:,}, not {value!r}: pass {meaning}.'
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(fix)
    if not 1 <= value <= highest:
        raise ValueError(fix)


def _check_candidates(value: object, top_k: int) -> None:
    """``TypeError`` or ``ValueError`` unless ``candidates`` is None or a whole number a search engine takes, at least
    ``top_k``."""
    fix = (
        f'candidates must be a whole number from top_k, {top_k}, to {MOST_CANDIDATES}, not {value!r}: pass the '
        'neighbours a search engine is asked for, or None to let the library choose.'
    )
    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(fix)
    if not top_k <= value <= MOST_CANDIDATES:
        raise ValueError(fix)


@dataclass(frozen=True)
class FullTextSearch[Q]:
    """The table's full-text ranking, which a ``query_text`` passed to ``fetch`` is ranked by: alone, or with a query
    vector, the two rankings fused by rank (PRD-F50).

    Args:
        query: The app's callable from the text to its full-text query: on ``SQLTable`` a pair of a match condition and
            a score expression, a higher score ranking better, called once when the table is built with a bind
            parameter in place of the text; on ``DjangoTable`` a pair of Django expressions, built with the text on each
            request; on ``SearchTable`` a query (a mapping), which the text half puts in ``bool.must``.
        top_k: The most rows the text ranks, a whole number from 1 to 1,000; None, the default, takes the table's
            ``VectorSearch``'s ``top_k`` where it has one, else 100. A table that declares both with two numbers raises
            ``ValueError`` when it is built.

    Raises:
        TypeError: ``top_k`` is neither None nor a whole number.
        ValueError: ``top_k`` is outside 1 to 1,000.
    """

    query: Callable[..., Q]
    top_k: int | None = None

    def __post_init__(self) -> None:
        if self.top_k is not None:
            _check_whole('top_k', self.top_k, MAX_TOP_K, 'the most rows the text ranks, or None')
