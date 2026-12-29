"""The search by meaning's checks and helpers that every backend shares: a ranked list of row keys (PRD-F48), a query
vector and the nearest rows it draws (PRD-F49), and a query text fused with them by reciprocal rank (PRD-F50).
"""

from __future__ import annotations

from collections.abc import Callable
from collections.abc import Iterable
from collections.abc import Mapping
from collections.abc import Sequence
from collections.abc import Set as AbstractSet
from collections.abc import Sized
from fractions import Fraction
import logging
import math
from numbers import Real
import struct
import sys
from typing import cast

from ._plan import MAX_LIST_VALUES
from ._plan import SEARCH_CONTROL_CHARACTER
from ._plan import has_control_character
from ._plan import mistake
from .columns import DEFAULT_TOP_K
from .columns import Column
from .columns import FullTextSearch
from .columns import VectorSearch
from .columns import VectorType
from .protocol import SchemaError

log = logging.getLogger('datatables_backend')


def ranked_key_column[K](key: Sequence[K], name: str = 'ranked') -> K:
    """The one column of a table's unique key that a ranked list, or the nearest rows of a query vector (``name``), is
    matched on (PRD-F48, PRD-F49).

    Raises:
        ValueError: the key has several columns.
    """
    if len(key) != 1:
        raise ValueError(
            f"{name} needs a unique key of one column, and this table's has {len(key)}: declare unique_key= with one "
            'column whose values are unique for every row.'
        )
    return key[0]


def ranked_keys(ranked: object, key_of: Callable[[int, object], object]) -> tuple[object, ...]:
    """The app's ranked list (PRD-F48) as each key once, at its first place, in the form the backend ranks the rows
    by. ``key_of`` is the backend's word on one key and its place in the list: that form, which is hashable, or
    ``TypeError`` or ``ValueError`` for a key the key column cannot hold. Duplicates are removed in that form, so two
    spellings of one key are one key, and no key is hashed as the app passed it (PRD-O9).

    Raises:
        TypeError: the list is no sequence or is text or bytes, or a key is None or is refused.
        ValueError: a key is refused, or more than ``MAX_LIST_VALUES`` keys are left once duplicates are removed: no
            key after the first too many is read, as keys that share one hash cost more the more of them are held.
    """
    unique = dict[object, None]()
    for place, key in enumerate(_ranked_sequence(ranked)):
        unique[_ranked_key(place, key, key_of)] = None
        if len(unique) > MAX_LIST_VALUES:
            raise ValueError(
                f'ranked holds more than {MAX_LIST_VALUES} different keys, the most a list holds: pass the best '
                f'{MAX_LIST_VALUES}.'
            )
    return tuple(unique)


def _ranked_sequence(ranked: object) -> Sequence[object]:
    """``ranked`` as a sequence of keys; ``TypeError`` for text, bytes and anything that is no sequence: a set, whose
    order is no rank, a generator, or an array, which is none of the sequences ``collections.abc`` names."""
    name = type(ranked).__name__
    if isinstance(ranked, str | bytes | bytearray | memoryview):
        raise TypeError(f'ranked takes a list of row keys, best first, not one {name}: pass [key] for one key.')
    if not isinstance(ranked, Sequence):
        raise TypeError(
            f'ranked takes a list or a tuple of row keys, best first, and got a {name}, which is neither: pass '
            'list(...) of the keys in the order of their rank.'
        )
    return ranked


def _ranked_key(place: int, key: object, key_of: Callable[[int, object], object]) -> object:
    """A key of a ranked list in the backend's form; ``TypeError`` for None, which is no row key."""
    if key is None:
        raise TypeError(
            f'ranked[{place}] is None, which is no row key: leave a key out of the list when it has no row.'
        )
    return key_of(place, key)


def ranked_rows[R](rows: Sequence[R], ranked: Sequence[object], key_of: Callable[[R], object]) -> list[R]:
    """``rows``, read in the tie-breaker's ascending order, in the order of the ranked list (PRD-O9): each row at the
    first place of its key, and a row whose key the database matched under another spelling after every ranked row,
    in the order it was read."""
    place = {key: index for index, key in enumerate(ranked)}
    last = len(place)
    return sorted(rows, key=lambda row: place.get(key_of(row), last))


#: The largest magnitude a vector element is stored with, single precision's largest as PRD-F49 writes it: pgvector's
#: ``vector`` and the search engines' vector fields store single-precision numbers
LARGEST_VECTOR_ELEMENT = 3.4028235e38


def query_vector(
    vector: object, declaration: VectorSearch | None, *, ranked: bool
) -> tuple[VectorSearch, tuple[float, ...]]:
    """The app's query vector (PRD-F49), not None, as floats, checked against the table's declaration of its vector
    column, with that declaration. No message quotes the vector or an element of it.

    Raises:
        TypeError: the table declares no vector column; ``ranked`` is passed beside it; or the vector is no sized,
            ordered iterable of real numbers: text, bytes, a mapping, a set, an iterator, or an element that is a bool
            or no ``numbers.Real``.
        ValueError: its length is not the declared dimensions; an element is NaN, infinite or larger in magnitude
            than ``LARGEST_VECTOR_ELEMENT``, or under ``vector_type='halfvec'`` one halfvec cannot hold; or it is the
            zero vector under cosine once rounded to the type the distance is computed in.
    """
    if declaration is None:
        raise TypeError(
            'query_vector needs a table that declares a vector column: build the table with '
            'vector_search=VectorSearch(field, dimensions).'
        )
    if ranked:
        raise TypeError(
            'query_vector and ranked were both passed, and a request takes one of them: pass query_vector for the '
            'nearest rows the database finds, or ranked for the keys the app found.'
        )
    return declaration, _stored_vector(vector, declaration)


def vector_declaration(vector_search: object) -> VectorSearch | None:
    """A table's ``vector_search``, a ``VectorSearch`` or None (PRD-D25); ``TypeError`` for anything else."""
    if vector_search is None or isinstance(vector_search, VectorSearch):
        return vector_search
    raise TypeError(
        f'vector_search must be a VectorSearch, not {type(vector_search).__name__}: pass '
        'VectorSearch(field, dimensions) for the vector column.'
    )


def full_text_declaration(
    full_text_search: object, vector_search: object, builds: str
) -> FullTextSearch[object] | None:
    """A table's ``full_text_search``, a ``FullTextSearch``, or None (PRD-F50); ``builds`` ends the message with what
    the backend's callable builds from the text. Its ``top_k`` is the vector declaration's where it sets none
    (``text_top_k``).

    Raises:
        TypeError: it is no ``FullTextSearch``.
        ValueError: it sets a ``top_k`` other than ``vector_search``'s.
    """
    if full_text_search is None:
        return None
    if not isinstance(full_text_search, FullTextSearch):
        raise TypeError(
            f'full_text_search must be a FullTextSearch, not {type(full_text_search).__name__}: pass '
            f'FullTextSearch(query), query building {builds}'
        )
    declared = full_text_search
    if isinstance(vector_search, VectorSearch) and declared.top_k not in (None, vector_search.top_k):
        raise ValueError(
            f"full_text_search's top_k is {declared.top_k} and vector_search's {vector_search.top_k}: a query text is "
            'fused with the nearest rows by one number, so set top_k on one of them, or the same on both.'
        )
    return declared


def text_top_k(full_text_search: FullTextSearch[object] | None, vector_search: VectorSearch | None) -> int:
    """The most rows a query text ranks (PRD-F50): ``full_text_search``'s ``top_k``, else ``vector_search``'s, else
    100 (also without a ``full_text_search``, where no text is ranked)."""
    if full_text_search is not None and full_text_search.top_k is not None:
        return full_text_search.top_k
    return DEFAULT_TOP_K if vector_search is None else vector_search.top_k


def read_query_text(text: object, *, declared: bool, ranked: bool) -> str | None:
    """The app's query text (PRD-F50), ranked alone or fused with a query vector; None for none, and for a text that
    is empty once trimmed and that the search text's reading does not refuse. The user's mistakes in it are
    ``check_query_text``'s.

    Raises:
        TypeError: the table declares no full-text ranking, the text is no ``str``, or it is passed beside ``ranked``.
    """
    if text is None:
        return None
    _query_text_taken(text, declared=declared)
    if not cast('str', text).strip():  # an empty box: none, unless the search text's reading refuses it (answered)
        return cast('str', text) if refused_query_text(cast('str', text)) else None
    _not_beside_ranked(ranked=ranked)
    return cast('str', text)


def _query_text_taken(text: object, *, declared: bool) -> None:
    """``TypeError`` unless the table declares a full-text ranking and ``text`` is a ``str`` (PRD-F50)."""
    if not declared:
        raise TypeError(
            'query_text needs a table that declares its full-text ranking: build the table with '
            'full_text_search=FullTextSearch(query).'
        )
    if not isinstance(text, str):
        raise TypeError(f'query_text must be a str, not {type(text).__name__}: pass the text the user typed.')


def _not_beside_ranked(*, ranked: bool) -> None:
    """``TypeError`` for a query text that is not empty beside a ranked list (PRD-F50)."""
    if ranked:
        raise TypeError(
            'query_text and ranked were both passed, and a query text ranks the rows itself, alone or fused with a '
            'query_vector: pass query_text without ranked.'
        )


#: The most code points of a query text (PRD-F50, #645): a sentence or a paragraph the app embeds whole, longer than
#: the search box's ``MAX_VALUE_LENGTH``; the most a one-field ``match`` takes within the engines' default clause limit
#: of 1,024 (decision 032)
MAX_QUERY_TEXT_LENGTH = 1_000
QUERY_TEXT_TOO_LONG = (
    f'The query text holds more than {MAX_QUERY_TEXT_LENGTH:,} characters. Shorten it to at most '
    f'{MAX_QUERY_TEXT_LENGTH:,}.'
)


def refused_query_text(text: str) -> bool:
    """Whether the user's query text is refused: a control character, or more than ``MAX_QUERY_TEXT_LENGTH`` code
    points (``check_query_text``), which wins over its being empty once trimmed."""
    return has_control_character([text]) or len(text) > MAX_QUERY_TEXT_LENGTH


def check_query_text(text: str | None) -> None:
    """The user's mistakes in a query text (PRD-F50, PRD-F15): a control character, as in the search text, or more
    than ``MAX_QUERY_TEXT_LENGTH`` code points, with the code of a search text too long; none without a text. Raise
    inside ``Mistakes.part``."""
    if text is None:
        return
    if has_control_character([text]):
        raise mistake('datatables_control_character', SEARCH_CONTROL_CHARACTER)
    if len(text) > MAX_QUERY_TEXT_LENGTH:
        raise mistake('datatables_value_too_long', QUERY_TEXT_TOO_LONG)


#: The constant of reciprocal rank fusion, as decision 029 measured it (PRD-F50)
FUSION_K = 60


def fused[K](nearest: Sequence[K], matched: Sequence[K], top_k: int) -> list[K]:
    """The keys of the ``top_k`` best rows when the ``nearest`` rows and the text ``matched`` rows, each best first,
    are fused by reciprocal rank (PRD-F50, PRD-O11): each row scores ``1/(FUSION_K + place)`` for each list it is in,
    its place counted from 1, the sum exact; a tie goes by the place among the nearest rows (a row missing from them
    after every row in them), then among the matched rows. Keys are never compared with each other: each list's order
    is the database's."""
    near = _first_places(nearest)
    text = _first_places(matched)
    missing = len(nearest) + len(matched) + 1  # past every place, a repeated key's included

    def rank(key: K) -> tuple[Fraction, int, int]:
        score = sum((Fraction(1, FUSION_K + places[key]) for places in (near, text) if key in places), Fraction(0))
        return -score, near.get(key, missing), text.get(key, missing)

    return sorted({**near, **text}, key=rank)[:top_k]


def _first_places[K](keys: Sequence[K]) -> dict[K, int]:
    """Each key's first place in ``keys``, counted from 1: a search over several indices whose ids repeat can list one
    id twice (PRD-F50, section 5)."""
    places: dict[K, int] = {}
    for place, key in enumerate(keys, start=1):
        _ = places.setdefault(key, place)
    return places


def draw_window[K](drawn: Sequence[K], window: tuple[int, int], *, by_rank: bool) -> Sequence[K]:
    """The keys of a draw a page reads (PRD-F49): in the draw's order the window's alone, which the page puts in the
    draw's order (``ranked_rows``); under an applied order every key, the page cutting its own window."""
    start, length = window
    return drawn[start : start + length] if by_rank else drawn


def lost_rows(lost: int, key: str | None, cause: str) -> None:
    """The WARNING ``datatables_nearest_rows_lost``: a page found ``lost`` rows fewer than the draw kept for it
    (PRD-F49), whose ``recordsFiltered`` still counts them. ``key`` is what the rows are found again by, a name the
    server declared, and ``cause`` says what loses a row on this backend."""
    log.warning(
        'datatables_nearest_rows_lost: %d of the nearest rows were not found again by %s: %s',
        lost,
        key,
        cause,
        extra={'lost': lost, 'key_column': key},
    )


#: The flags a child column may not set, each with the value that leaves it unset: it is shown, never searched or
#: ordered by (PRD-D26)
_UNSHOWN = (('options', False), ('search_value', None), ('many', False))


def checked_child_columns(columns: object) -> tuple[Column, ...]:
    """``ChildVectors.columns`` as a tuple, each a ``Column`` that is shown only (PRD-D26, ``_shown_only``).

    Raises:
        TypeError: ``columns`` is a ``str`` or no sequence.
    """
    if isinstance(columns, str) or not isinstance(columns, Sequence):
        raise TypeError(
            f'ChildVectors columns must be a sequence of Column, not {type(columns).__name__}: pass '
            "columns=[Column('chunk_text', field='text')]."
        )
    return tuple(_shown_only(column) for column in columns)


def _shown_only(column: object) -> Column:
    """``column``, a child column that is shown, never searched or ordered by.

    Raises:
        TypeError: ``column`` is no ``Column``.
        ValueError: it sets ``options``, ``search_value``, ``many`` or ``orderable=True``.
    """
    if not isinstance(column, Column):
        raise TypeError(
            f"ChildVectors columns must hold Column, not {type(column).__name__}: pass Column('chunk_text', "
            "field='text')."
        )
    flags = [name for name, unset in _UNSHOWN if getattr(column, name) != unset]
    flags += ['orderable=True'] * bool(column.orderable)
    if flags:
        raise ValueError(
            f'The child column "{column.name}" sets {", ".join(flags)}: a child column is shown, never searched or '
            'ordered by, so leave those flags unset.'
        )
    return column


def check_names(declared: Sequence[Column], fields: Sequence[str]) -> None:
    """``SchemaError`` for a row field named like a declared column or another field (#602)."""
    taken = {column.name for column in declared}
    for name in fields:
        if name in taken:
            raise SchemaError(
                f'The row field "{name}" is named twice: a declared column, a child column and the distance column '
                'each need a name of their own.'
            )
        taken.add(name)


def finite(gap: object) -> float | None:
    """``gap``, a distance as the database returns it, when it is a finite number, else None."""
    return gap if isinstance(gap, float) and math.isfinite(gap) else None


def _stored_vector(vector: object, declaration: VectorSearch) -> tuple[float, ...]:
    """The query vector's elements as floats, each one that pgvector stores in the declared ``vector_type``, and not
    the zero vector under cosine once pgvector has rounded them so (PRD-F49). The floats are the app's own: pgvector
    rounds them as ``_stored`` does."""
    values = _vector_values(vector, declaration.dimensions)
    floats = tuple(_vector_element(place, value, declaration.vector_type) for place, value in enumerate(values))
    if declaration.distance == 'cosine' and not any(_stored(number, declaration.vector_type) for number in floats):
        raise ValueError(
            'query_vector is the zero vector once rounded to the precision the column holds, and its cosine distance '
            'to any vector is no number: pass a vector with a number other than 0.'
        )
    return floats


def _vector_values(vector: object, dimensions: int) -> list[object]:
    """The elements of a query vector, read once, ``dimensions`` of them (PRD-F49)."""
    name = type(vector).__name__
    unordered = isinstance(vector, str | bytes | bytearray | memoryview | Mapping | AbstractSet)
    if unordered or not isinstance(vector, Sized) or not isinstance(vector, Iterable):
        raise TypeError(
            f'query_vector takes {dimensions} real numbers in order, and got a {name}: pass a list '
            'or a tuple of floats, or array.tolist() for an array.'
        )
    values = list(cast('Iterable[object]', vector))
    if len(values) != dimensions:
        raise ValueError(
            f'query_vector holds {len(values)} numbers, and the vector column has {dimensions} dimensions: pass a '
            "vector made by the model that made the column's vectors."
        )
    return values


def _vector_element(place: int, value: object, vector_type: VectorType) -> float:
    """An element of a query vector as a float that pgvector stores in ``vector_type`` (PRD-F49)."""
    number = _real_number(place, value)
    if math.isnan(number):
        raise ValueError(
            f'query_vector[{place}] is NaN, to which no distance is a number: pass the vector the model made.'
        )
    if math.isinf(number):
        raise ValueError(f'query_vector[{place}] is infinite: pass the vector the model made.')
    if abs(number) > LARGEST_VECTOR_ELEMENT:
        raise ValueError(
            f'query_vector[{place}] is larger in magnitude than {LARGEST_VECTOR_ELEMENT}, the largest single-precision '
            'number, in which vectors are stored: pass the vector the model made.'
        )
    if _stored(number, vector_type) is None:
        raise ValueError(
            f'query_vector[{place}] is larger in magnitude than halfvec holds (65504, once pgvector has rounded '
            "it), and vector_type is 'halfvec': pass the vector the model made."
        )
    return number


def _stored(number: float, vector_type: VectorType) -> float | None:
    """``number``, at most ``LARGEST_VECTOR_ELEMENT`` in magnitude, rounded to float4 and, under ``'halfvec'``, then to
    half precision, as pgvector reads the text (decision 029); None where halfvec cannot hold it. Whether pgvector
    refuses the element or stores 0 is decided alike; the value itself can differ at a float4 midpoint, as pgvector
    rounds the decimal text and this the float, which only that decision reads."""
    single: float = struct.unpack('f', struct.pack('f', number))[0]
    if vector_type == 'vector':
        return single
    try:
        return struct.unpack('e', struct.pack('e', single))[0]
    except OverflowError:
        return None


def _real_number(place: int, value: object) -> float:
    """An element of a query vector read through ``float()``: a ``numbers.Real`` that is no bool, so a NumPy number
    passes without the library importing NumPy. A whole number or a fraction too large for a float reads as the
    largest float, which is larger than pgvector stores."""
    if isinstance(value, bool) or not isinstance(value, Real):
        kind = (
            'a bool, which is no number of a vector'
            if isinstance(value, bool)
            else f'of type {type(value).__name__}, which is no real number'
        )
        raise TypeError(
            f'query_vector[{place}] is {kind}: pass a list of floats, such as array.tolist() for an array of numbers '
            '(an array of bools converted to floats first).'
        )
    try:
        return float(value)
    except OverflowError:
        return sys.float_info.max
