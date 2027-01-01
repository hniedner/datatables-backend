"""Search by meaning, the row fields on the search engines: each row's distance to the query vector and the columns of
its nearest nested vector (PRD-D25, PRD-D26, #681), read by one ``script_score`` search of the page's documents once the
page is read."""

from __future__ import annotations

from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from dataclasses import field
import math
from typing import TYPE_CHECKING
from typing import cast
from typing import final

from .._meaning import check_names
from .._meaning import checked_child_columns
from .._meaning import finite
from .._plan import values_at
from ..columns import Column
from .clients import hit_id

if TYPE_CHECKING:
    from ..columns import VectorSearch
    from .clients import Hit
    from .query import Query
    from .query_vector import Vector

#: A document: its index and its ``_id``, as ``_id`` is unique within an index only
type Document = tuple[str | None, str]


@final
@dataclass(frozen=True)
class NestedVectors:
    """A table's vectors in a ``nested`` field of the mapping that holds any number of them per document (PRD-D26),
    passed as ``nested_vectors=`` beside ``vector_search``, whose ``field`` is the vector field's full path in it: a
    document's distance is that of its nearest vector. ``nested_vectors='chunks'`` declares the same without columns.

    Attributes:
        path: The nested field, as ``'chunks'`` for ``'chunks.embedding'``.
        columns: Fields of the nested objects, each shown as a row field holding the value of the document's nearest
            nested object with a vector (#681): ``Column('chunk_text', field='chunks.text')``, each ``field`` the full
            path under ``path``. Every row of every answer carries them, ``None`` for a request without a query
            vector or a document without a vector. They are shown, never searched or ordered by: ``searchable`` is not
            read, and ``options``, ``search_value``, ``many`` or ``orderable=True`` raise ``ValueError``. A tie in
            distance goes to the nested object stored first. Kept as a tuple.

    Raises:
        TypeError: ``path`` is no ``str``, or ``columns`` is no sequence of ``Column``.
        ValueError: ``path`` is empty, a column's field is not a full path under it, or a column is declared with
            ``options``, ``search_value``, ``many`` or ``orderable=True``.
    """

    path: str
    columns: Sequence[Column] = field(default=(), kw_only=True)

    def __post_init__(self) -> None:
        path = cast('object', self.path)  # the app may pass anything
        if not isinstance(path, str):
            raise TypeError(
                f"NestedVectors path must be a str, not {type(path).__name__}: name the nested field, as 'chunks'."
            )
        if not path:
            raise ValueError("NestedVectors path is empty: name the nested field that holds the vectors, as 'chunks'.")
        object.__setattr__(self, 'columns', _nested_columns(path, self.columns))


def _nested_columns(path: str, columns: object) -> tuple[Column, ...]:
    """``columns``, each a ``Column`` shown only (``checked_child_columns``) whose field is a full path under ``path``.

    Raises:
        TypeError: ``columns`` is no sequence of ``Column``.
        ValueError: a column sets a flag a shown column leaves unset, or its field is not under ``path``.
    """
    shown = checked_child_columns(_all_columns(path, columns))
    outside = [column.name for column in shown if not column.source.startswith(f'{path}.')]
    if outside:
        raise ValueError(
            f'The nested column "{outside[0]}" names no field under {path}: name each field by its full path in the '
            f"nested field, as field='{path}.text'."
        )
    return shown


def _all_columns(path: str, columns: object) -> Sequence[Column]:
    """``columns``, when it is a sequence of ``Column``, else ``TypeError`` naming the form ``path`` takes."""
    if (
        isinstance(columns, str)
        or not isinstance(columns, Sequence)
        or not all(isinstance(column, Column) for column in columns)
    ):
        raise TypeError(
            f"NestedVectors columns must be a sequence of Column: pass columns=[Column('chunk_text', "
            f"field='{path}.text')], each field the full path under '{path}'."
        )
    return cast('Sequence[Column]', columns)


@dataclass(frozen=True)
class RowFields:
    """The row fields a table declares (#681): the distance's name, none or one, and the nearest nested object's
    columns."""

    distance: tuple[str, ...]
    columns: tuple[Column, ...]

    @property
    def names(self) -> tuple[str, ...]:
        """The fields, in the order a row carries them: the distance, then the nested columns."""
        return (*self.distance, *(column.name for column in self.columns))

    @property
    def unread(self) -> Mapping[str, object]:
        """Each field None: a row the fields search has not filled."""
        return dict.fromkeys(self.names)


def nested_path(nested_vectors: object) -> object:
    """The nested field ``nested_vectors`` names: a ``NestedVectors``' path, else ``nested_vectors`` as given, which
    ``check_nested`` checks."""
    return nested_vectors.path if isinstance(nested_vectors, NestedVectors) else nested_vectors


def row_fields(declared: Sequence[Column], vector_search: VectorSearch | None, nested_vectors: object) -> RowFields:
    """The row fields of a table of ``declared`` columns (#681), none at all where it declares none:
    ``vector_search``'s ``distance_column`` if set, and ``nested_vectors``' columns when it is a ``NestedVectors``.

    Raises:
        SchemaError: a field named like a declared column or another field.
    """
    named = None if vector_search is None else vector_search.distance_column
    columns = nested_vectors.columns if isinstance(nested_vectors, NestedVectors) else ()
    found = RowFields(() if named is None else (named,), tuple(columns))
    check_names(declared, found.names)
    return found


def fields_body(fields: RowFields, vector: Vector, hits: Sequence[Hit], within: Query) -> Query:
    """The search of the row fields of the page's ``hits`` (#681): a ``script_score`` over those of the page's
    documents that hold the vector field and are still ``within`` the filters the page was read under (PRD-F31: one may
    have been withdrawn and stored anew since), scored by ``_script``, the query vector in ``params.q``; under nested
    vectors a ``nested`` query of it over the nested objects with a vector, scored by the best, whose inner hit of
    size 1 reads the nested columns from ``_source`` (none without columns: the inner hits cost most of the search,
    MEASURED). No ``_source`` of the documents, and no total."""
    declaration = vector.declaration
    script = exact_script(vector)
    has_vector: Query = {'exists': {'field': declaration.field}}
    page = these_documents([document_of(hit) for hit in hits])
    if vector.nested is None:
        query: Query = {'script_score': {'query': {'bool': {'filter': [page, within, has_vector]}}, 'script': script}}
    else:
        nested: Query = {
            'path': vector.nested,
            'score_mode': 'max',
            'query': {'script_score': {'query': has_vector, 'script': script}},
        }
        if fields.columns:
            nested['inner_hits'] = {'size': 1, '_source': {'includes': [column.source for column in fields.columns]}}
        query = {'bool': {'filter': [page, within], 'must': [{'nested': nested}]}}
    return {'size': len(hits), 'query': query, '_source': False, 'track_total_hits': False}


def exact_script(vector: Vector) -> Query:
    """The script that scores a document by its distance to ``vector``, the best highest, 0 for none (``_script``)."""
    declaration = vector.declaration
    source = _script(declaration.distance, declaration.field, elastic=vector.elastic)
    return {'source': source, 'params': _script_params(vector)}


def _script(distance: str, vector_field: str, *, elastic: bool) -> str:
    """The script that scores a document by its distance to ``params.q``, in the engine's form (MEASURED on OpenSearch
    2.19.7 and 3.10.0, Elasticsearch 8.19.26 and 9.5.7, #681); ``_distance`` reads each back. A score is at least 0,
    as Lucene requires, and never NaN, which fails the whole search: 0 stands for no distance. The cosine is clamped
    to [-1, 1] and shifted by 2, so opposite vectors score 1 and a vector of no length (whose cosine is NaN) 0;
    1/(1 + the L2 distance); the inner product as Elasticsearch's ``max_inner_product`` scores it, 0 where it is no
    finite number. Elasticsearch stores a vector whose squared length is within 0.001 of 1 as it is and takes it for
    a unit vector in its own ``cosineSimilarity`` (a stored [1, 0.01, 0] scores a cosine of exactly 1 against
    [1, 0, 0], MEASURED on 9.5.7), so there the cosine is the inner product with the unit query vector over the
    stored vector's own length, ``l2norm`` from the zero vector ``params.z``."""
    named = f"'{vector_field}'" if elastic else f"doc['{vector_field}']"
    return _SCRIPTS[distance, elastic].replace('{F}', named)


def _script_params(vector: Vector) -> dict[str, object]:
    """The script's parameters: the query vector, and for Elasticsearch's cosine (``_script``) the query vector of
    unit length, as the cosine does not depend on its length, with the zero vector ``z``."""
    floats = list(vector.floats)
    if not (vector.elastic and vector.declaration.distance == 'cosine'):
        return {'q': floats}
    length = math.sqrt(math.fsum(x * x for x in floats))
    return {'q': [x / length for x in floats], 'z': [0.0] * len(floats)}


#: The clamped cosine, shifted so that a score of 0 stays apart for no distance (``_script``)
_SHIFTED = 'Math.max(Math.min(c, 1.0), -1.0) + 2.0'
#: The inner product as ``max_inner_product`` scores it, 0 where it is no finite number (``_script``)
_PRODUCT = 'return Double.isNaN(d) || Double.isInfinite(d) ? 0.0 : d >= 0 ? d + 1 : 1 / (1 - d);'

#: ``_script``'s scripts by the distance and whether the engine is Elasticsearch, ``{F}`` the vector field
_SCRIPTS: dict[tuple[str, bool], str] = {
    ('cosine', False): (f'double c = cosineSimilarity(params.q, {{F}}); return Double.isNaN(c) ? 0.0 : {_SHIFTED};'),
    ('cosine', True): (
        'double m = l2norm(params.z, {F}); double c = dotProduct(params.q, {F}) / m; '
        f'return m > 0 && !Double.isInfinite(m) && !Double.isNaN(c) ? {_SHIFTED} : 0.0;'
    ),
    ('l2', False): '1/(1+Math.sqrt(l2Squared(params.q, {F})))',
    ('l2', True): '1/(1+l2norm(params.q, {F}))',
    ('inner_product', False): f'double d = innerProduct(params.q, {{F}}); {_PRODUCT}',
    ('inner_product', True): f'double d = dotProduct(params.q, {{F}}); {_PRODUCT}',
}


def these_documents(documents: Sequence[Document]) -> Query:
    """The query that finds ``documents``: each index's ids under a ``term`` on ``_index``, as an ``_id`` repeats across
    indices (PRD-F49); one index's clause, else a ``should`` of them. It finds none for no document."""
    by_index: dict[str | None, list[str]] = {}
    for index, document_id in documents:
        by_index.setdefault(index, []).append(document_id)
    if not by_index:
        return {'ids': {'values': []}}  # an empty ``should`` would find every document
    branches: list[Query] = [
        {'bool': {'filter': [{'term': {'_index': index}}, {'ids': {'values': ids}}]}} for index, ids in by_index.items()
    ]
    return branches[0] if len(branches) == 1 else {'bool': {'should': branches}}


def document_of(hit: Hit) -> Document:
    """The document a hit is: its index and its ``_id``."""
    return hit.get('_index'), hit_id(hit)


def found_fields(fields: RowFields, vector: Vector, answered: Sequence[Hit]) -> dict[Document, dict[str, object]]:
    """The row fields of each document the fields search ``answered``, by its index and ``_id``: its distance, read
    back from its score, and its nearest nested object's columns; a document it did not answer holds no vector."""
    found: dict[Document, dict[str, object]] = {}
    for hit in answered:
        gap = _distance(vector.declaration.distance, hit.get('_score'))
        values = _nearest_values(fields, vector.nested, hit)
        found[document_of(hit)] = {**dict.fromkeys(fields.distance, gap), **values}
    return found


def _distance(distance: str, score: object) -> float | None:
    """The distance PRD-D25 defines, from a score of ``_script``'s: cosine 3 - s (None for 0, the score of no
    distance), L2 1/s - 1, the inner product negated, 1 - s at or above 1 and 1/s - 1 below; None for a score that
    stands for no finite distance. The scripts keep the cosine's score at most 3 and the L2 distance's at most 1, so
    neither reads back below 0."""
    if isinstance(score, bool) or not isinstance(score, int | float):
        return None
    return finite(_READ_BACK[distance](float(score)))


def _reciprocal(score: float) -> float:
    """1/s - 1, infinite for a score of 0 (and NaN for NaN), which no finite distance has."""
    return 1 / score - 1 if score > 0 else math.inf


#: How ``_distance`` reads each distance back from its score; the cosine's 0 is no distance (``_script``)
_READ_BACK: dict[str, Callable[[float], float]] = {
    'cosine': lambda score: 3.0 - score if score > 0 else math.nan,
    'l2': _reciprocal,
    'inner_product': lambda score: 1 - score if score >= 1 else _reciprocal(score),
}


def _nearest_values(fields: RowFields, nested: str | None, hit: Hit) -> dict[str, object]:
    """The nested columns of ``hit``'s inner hit, its nearest nested object, read from its ``_source``, which holds
    the nested object's own fields; None for each where there is none."""
    if nested is None:
        return {}
    source = _inner_source(hit, nested)
    return {column.name: values_at(source, column.source.removeprefix(f'{nested}.')) for column in fields.columns}


def _inner_source(hit: Hit, nested: str) -> Mapping[str, object]:
    """The ``_source`` of ``hit``'s first inner hit of the nested query of ``nested``, empty where there is none."""
    inner = cast('Mapping[str, Mapping[str, Mapping[str, Sequence[Hit]]]]', hit.get('inner_hits') or {})
    nearest = inner.get(nested, {}).get('hits', {}).get('hits') or [{}]
    return nearest[0].get('_source') or {}
