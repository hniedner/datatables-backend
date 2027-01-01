"""``check_vector_search``'s findings on each engine's mapping (PRD-D25, PRD-D26)."""

from __future__ import annotations

from collections.abc import Awaitable
from collections.abc import Callable
from collections.abc import Iterable
from collections.abc import Mapping
from dataclasses import dataclass
import logging
import re
from typing import TYPE_CHECKING
from typing import Literal
from typing import Protocol
from typing import cast

from ..protocol import SchemaError
from .clients import INFO_UNREAD
from .clients import answer_body
from .clients import ask_field_caps
from .clients import bad_request
from .clients import forbidden
from .clients import is_elastic
from .clients import lost_clusters
from .clients import shard_counts
from .clients import whole
from .exact import answers_exactly
from .exact import error_type
from .exact import exact_refusal
from .exact import refusal
from .exact import refused
from .exact import unscored
from .mapping import ELASTIC_FIELD_CAPS_PRIVILEGE
from .mapping import FIELD_CAPS_PRIVILEGE
from .mapping import unfit

if TYPE_CHECKING:
    from ..columns import Distance
    from ..columns import VectorSearch
    from .clients import SyncFieldsCaps
    from .mapping import FieldCaps

log = logging.getLogger('datatables_backend')


@dataclass(frozen=True)
class Engine:
    """How one search engine maps a vector field, as ``check_vector_search`` reads it (PRD-D25)."""

    #: The field type a vector field is mapped as
    kind: str
    #: The mapping's key of the vector's length
    dimension: str
    #: What the engine calls the measure a field ranks by
    space_word: str
    #: The library's distances by the engine's names of its spaces
    spaces: Mapping[str, Distance]
    #: The space a mapping ranks by, None where it reports none
    space: Callable[[Mapping[str, object]], object]
    #: What the mapping stores or indexes that a query vector cannot be compared with, as a finding (``_stored``)
    stored: Callable[[str, str, Mapping[str, object]], str | None]
    #: What the check compares across indices, each with its name (``vector_shape``)
    shape: Callable[[Mapping[str, object]], tuple[tuple[str, object], ...]]
    #: The privilege ``indices.get_field_mapping`` needs
    privilege: str


def _knn_param(mapping: Mapping[str, object], key: str) -> object:
    """A ``knn_vector`` parameter, ``space_type`` or ``engine``: the field's own, else its method's; None where neither
    is set."""
    method = cast('Mapping[str, object]', mapping.get('method', {}))
    return mapping.get(key, method.get(key))


def _knn_space(mapping: Mapping[str, object]) -> object:
    """The space a ``knn_vector`` mapping ranks by (``_knn_param``)."""
    return _knn_param(mapping, 'space_type')


def _knn_stored(index: str, field: str, mapping: Mapping[str, object]) -> str | None:
    """A ``data_type`` other than ``float``, which a query vector of floats is not compared with, or the ``nmslib``
    engine, which refuses a filter inside the ``knn`` clause."""
    data_type = str(mapping.get('data_type', 'float'))
    if data_type.lower() != 'float':  # OpenSearch spells a type it reports in capitals (BYTE)
        return f'In "{index}", "{field}" stores {data_type} vectors, and a query vector is floats: map it as float.'
    if _knn_param(mapping, 'engine') == 'nmslib':
        return (
            f'In "{index}", "{field}" is indexed by nmslib, which refuses a filter inside the knn query: map it with '
            'the lucene or the faiss engine.'
        )
    return None


def _knn_shape(mapping: Mapping[str, object]) -> tuple[tuple[str, object], ...]:
    return (
        ('type', mapping.get('type')),
        ('dimension', mapping.get('dimension')),
        ('data_type', str(mapping.get('data_type', 'float')).lower()),
        ('engine', _knn_param(mapping, 'engine') or 'default'),
        ('space', _knn_space(mapping)),
    )


def _dense_shape(mapping: Mapping[str, object]) -> tuple[tuple[str, object], ...]:
    return (
        ('type', mapping.get('type')),
        ('dims', mapping.get('dims')),
        ('element_type', mapping.get('element_type', 'float')),
        ('index', mapping.get('index', True)),
        ('similarity', mapping.get('similarity')),
    )


def _dense_space(mapping: Mapping[str, object]) -> object:
    return mapping.get('similarity')


def _dense_stored(index: str, field: str, mapping: Mapping[str, object]) -> str | None:
    """An ``element_type`` that holds no floats (``byte``, ``bit``), which a query vector of floats is not compared
    with, or a field mapped ``index: false``, which no ``knn`` search reaches. ``bfloat16`` (Elasticsearch 9.3) holds
    floats of less precision, as ``float`` does in full."""
    element_type = mapping.get('element_type', 'float')
    if element_type not in ('float', 'bfloat16'):
        return f'In "{index}", "{field}" stores {element_type} vectors, and a query vector is floats: map it as float.'
    if mapping.get('index') is False:
        return f'In "{index}", "{field}" is mapped index: false, which no knn search reaches: map it index: true.'
    return None


#: OpenSearch's ``knn_vector`` (PRD-D25)
OPENSEARCH = Engine(
    'knn_vector',
    'dimension',
    'space',
    {'cosinesimil': 'cosine', 'l2': 'l2', 'innerproduct': 'inner_product'},
    _knn_space,
    _knn_stored,
    _knn_shape,
    'indices:admin/mappings/fields/get',
)
#: Elasticsearch's ``dense_vector`` (PRD-D25): ``dot_product`` ranks as the inner product of unit-length vectors, the
#: only ones it takes, a rule Elasticsearch enforces itself (PRD-F49)
ELASTICSEARCH = Engine(
    'dense_vector',
    'dims',
    'similarity',
    {'cosine': 'cosine', 'l2_norm': 'l2', 'max_inner_product': 'inner_product', 'dot_product': 'inner_product'},
    _dense_space,
    _dense_stored,
    _dense_shape,
    # READ 2026-12-20: the get field mapping API reference, "Required authorization"
    'view_index_metadata',
)


def engine_of(client: object) -> Engine:
    """The engine ``client`` serves: Elasticsearch for elasticsearch-py's (``is_elastic``), else OpenSearch."""
    return ELASTICSEARCH if is_elastic(client) else OPENSEARCH


#: A dotted vector field's path whose types could not be read (``_path_asked``, ``_path_refused``)
UNCHECKED = object()
#: The server's version, not asked: no ``nested_vectors``, or Elasticsearch (``version_warning``)
NOT_ASKED = object()


@dataclass(frozen=True)
class VectorCheck:
    """One ``check_vector_search``: the table's index, its ``vector_search`` and ``nested_vectors``, and the engine of
    the client that reads the mapping."""

    index: str
    declaration: VectorSearch
    nested: str | None
    engine: Engine

    @property
    def asks_script(self) -> bool:
        """Whether the check asks for a script's score: on Elasticsearch, where a filtered draw needs one (#727)
        (``answers_exactly``)."""
        return self.engine is ELASTICSEARCH and answers_exactly(self.declaration)

    @property
    def asks_version(self) -> bool:
        """Whether the check reads the server's version: under ``nested_vectors`` on OpenSearch, as before 3.5.0 a
        nested search finds no row under a filter other than exact values (``version_warning``)."""
        return self.nested is not None and self.engine is OPENSEARCH


@dataclass(frozen=True)
class VectorRead:
    """What the check read: ``get_field_mapping``'s ``answer``, the ``field_caps`` answer on a dotted field's path
    (``caps``: None for a field without a path, ``UNCHECKED`` when it could not be read) and the server's ``info()``
    answer (``version``: ``NOT_ASKED`` when it was not asked)."""

    answer: object
    caps: object
    version: object


def vector_not_checked(check: VectorCheck) -> bool:
    """Log that the server refused (403) to read the vector field's mapping, naming the index and the privilege the
    engine asks for it."""
    log.warning(
        'datatables_vector_search_check: the server refused (403) to read the mapping of "%s", so vector_search '
        'is not checked against it. The user may lack %s, or may not reach that index.',
        check.index,
        check.engine.privilege,
        extra={'index': check.index, 'privilege': check.engine.privilege},
    )
    return False


def path_caps(client: object, check: VectorCheck) -> object:
    """The ``field_caps`` answer on the object fields of a dotted vector field's path (PRD-D26): None for a field
    without a dot, ``UNCHECKED`` when they cannot be read (``_path_asked``, ``_path_refused``)."""
    if not (parents := parent_paths(check.declaration.field)):
        return None
    if (asked := _path_asked(client, check.index, parents)) is None:
        return UNCHECKED
    try:
        return asked()
    except Exception as error:
        return _path_refused(error, check)


async def path_caps_async(client: object, check: VectorCheck) -> object:
    """``path_caps`` with an async client."""
    if not (parents := parent_paths(check.declaration.field)):
        return None
    if (asked := _path_asked(client, check.index, parents)) is None:
        return UNCHECKED
    try:
        return await cast('Awaitable[object]', asked())
    except Exception as error:
        return _path_refused(error, check)


def _path_asked(client: object, index: str, parents: list[str]) -> Callable[[], object] | None:
    """The call that reads the types of a dotted vector field's ``parents`` with the client's ``field_caps``
    (PRD-D26); None, after a WARNING that the path is not checked, for a client without it."""
    if not callable(getattr(client, 'field_caps', None)):
        log.warning(
            'datatables_vector_search_check: the client has no field_caps, so the path of the vector field in '
            '"%s" is not checked: on OpenSearch a nested field on it needs nested_vectors.',
            index,
            extra={'index': index},
        )
        return None
    # an object field is answered only under a pattern: `chunks` alone gets no entry (MEASURED on 3.10.0, #615)
    return lambda: ask_field_caps(cast('SyncFieldsCaps', client), index, [f'{parents[0]}*'])


def _path_refused(error: Exception, check: VectorCheck) -> object:
    """``UNCHECKED`` after a WARNING when the server refused (403) to read the path's types, which leaves the rest of
    the check to run; any other error is raised."""
    if not forbidden(error):
        raise error
    privilege = ELASTIC_FIELD_CAPS_PRIVILEGE if check.engine is ELASTICSEARCH else FIELD_CAPS_PRIVILEGE
    log.warning(
        'datatables_vector_search_check: the server refused (403) to read the field types of "%s", so the path of '
        'the vector field is not checked. The user may lack %s.',
        check.index,
        privilege,
        extra={'index': check.index, 'privilege': privilege},
    )
    return UNCHECKED


#: A search of no hits scored by a script, over one id no document need have, which a cluster that refuses scripts
#: refuses
_SCRIPT_ASKED: dict[str, object] = {
    'size': 0,
    'query': {'script_score': {'query': {'ids': {'values': ['datatables_backend']}}, 'script': {'source': '1.0'}}},
}


class _Searches(Protocol):
    def search(self, *, index: str, body: dict[str, object]) -> object: ...


def scripts_answered(client: _Searches, check: VectorCheck) -> bool:
    """Whether the cluster scores by a script (``asks_script``), by one search of no hits; False after a WARNING."""
    if check.asks_script:
        try:
            answer = client.search(index=check.index, body=_SCRIPT_ASKED)
        except Exception as error:
            return _script_failed(error, check)
        return _every_shard(answer, check)
    return True


async def scripts_answered_async(client: _Searches, check: VectorCheck) -> bool:
    """``scripts_answered`` with an async client."""
    if check.asks_script:
        try:
            answer = await cast('Awaitable[object]', client.search(index=check.index, body=_SCRIPT_ASKED))
        except Exception as error:
            return _script_failed(error, check)
        return _every_shard(answer, check)
    return True


def _every_shard(answer: object, check: VectorCheck) -> bool:
    """Whether every shard and cluster scored by the script; False after a WARNING where one did not, as a node or a
    remote cluster that alone refuses scripts leaves the others' hits, and a shard no node holds is in no answer."""
    if whole(answer):
        return True
    fields = cast('Mapping[str, object]', answer_body(answer))
    if not shard_counts(fields)['failed'] and not lost_clusters(fields):
        return _warned(
            check,
            'not every shard is known to have answered a search scored by a script, as while an index starts or where '
            'a search times out, so a node that refuses inline scripts can have gone unseen. Check again once every '
            'shard of the index is available.',
        )
    return _warned(
        check,
        'some shards or clusters failed a search scored by a script. A filtered search by meaning they answer in part '
        'is then answered by the index, and can miss most of the nearest under a filter whose documents lie far from '
        'the query. Allow inline scripts on every node and cluster the index is on, or set candidates on VectorSearch, '
        'without max_exact_rows, to accept that.',
    )


def _warned(check: VectorCheck, finding: str) -> bool:
    """False, once ``finding`` is logged as a WARNING of the check."""
    extra = {'vector_field': check.declaration.field, 'index': check.index}
    log.warning('datatables_vector_search_check: %s', finding, extra=extra)
    return False


def _script_failed(error: Exception, check: VectorCheck) -> bool:
    """False, after a WARNING, for a cluster that refuses scripts or fails this one (400), whose filtered requests the
    index answers, and for a search the user may not run (403); any other ``error`` is raised."""
    if forbidden(error):
        why = 'the server refused (403) a search, so it is not checked whether the cluster scores by a script.'
        return _warned(check, why)
    if not bad_request(error):
        raise error
    allow = refusal(error)
    return _warned(check, unscored(error_type(error)) if allow is None else refused(allow))


def vector_fits(check: VectorCheck, read: VectorRead) -> bool:
    """Log each WARNING of the mapping's ``answer``, of a dotted field's path (``path_findings``) and under
    ``nested_vectors`` on OpenSearch of the server's ``version`` (``version_warning``), then raise ``SchemaError``
    listing every finding against the declaration, or tell of compressed vectors (``_tell_rescored``); True when there
    is no finding and no WARNING and the path was read."""
    field = check.declaration.field
    mappings = vector_mappings(read.answer, field)
    if not mappings:
        raise SchemaError(
            f'No index matches "{check.index}", so its vector field cannot be checked. Name an index, an alias or '
            'a pattern that matches one.'
        )
    unchecked = unreported_by_index(check.engine, field, mappings)
    path_errors, warnings = _path_warned(check, mappings, read)
    if errors := [*_vector_errors(check, mappings), *path_errors]:
        raise unfit(check.index, 'vector_search', errors)
    _tell_rescored(check, mappings)
    return not (unchecked or warnings or read.caps is UNCHECKED)


def _path_warned(
    check: VectorCheck, mappings: Mapping[str, Mapping[str, object] | None], read: VectorRead
) -> tuple[list[str], list[str]]:
    """The errors and the WARNINGs of the path, against the indices of ``mappings`` that map the field, and the
    version's WARNING; each WARNING is logged."""
    mapped = {index for index, mapping in mappings.items() if mapping is not None}
    errors, warnings = path_findings(check.engine, check.declaration, (check.nested, mapped), read.caps)
    if (older := version_warning(read.version)) is not None:
        warnings.append(older)
    for warning in warnings:
        log.warning('datatables_vector_search_check: %s', warning, extra={'vector_field': check.declaration.field})
    return errors, warnings


def _vector_errors(check: VectorCheck, mappings: Mapping[str, Mapping[str, object] | None]) -> list[str]:
    """Every finding against the declaration in the vector field's ``mappings``, by index, and one for a field
    mapped two ways across them."""
    found = (vector_mismatch(check.engine, check.declaration, index, mapping) for index, mapping in mappings.items())
    refused = exact_refusal(check.declaration, elastic=check.engine is ELASTICSEARCH)
    return [
        *([] if refused is None else [refused]),
        *(problem for problems in found for problem in problems),
        *_two_ways(check, mappings),
    ]


#: The compression levels at which OpenSearch can score the neighbours it finds again from the full vectors, and those
#: at which it does not under a ``mode`` (READ in k-NN: 3.9.0 and 3.10.0 take a level of 4x or more alone for
#: ``on_disk``, ``KNNMethodConfigContext.deriveMode``, whatever the encoder; 2.19 to 3.8 do not, but 3.6 and 3.8 score
#: 32x again, and 2.19 does not at 4x. The check does not know the version, and says "may")
_RESCORED_LEVELS = frozenset({'4x', '8x', '16x', '32x', '64x'})
_PLAIN_LEVELS = {'on_disk': frozenset({'1x', '2x'}), 'in_memory': frozenset({'4x'})}


def _rescored(mapping: Mapping[str, object] | None) -> bool:
    """Whether OpenSearch may read full vectors again for the neighbours it finds in a field of ``mapping`` (#722)."""
    return mapping is not None and (_compressed(mapping) or _encoded(mapping))


def _encoded(mapping: Mapping[str, object]) -> bool:
    """Whether OpenSearch scores the mapping's own method again without a ``mode`` or a ``compression_level``: the
    ``flat`` method, which it compresses to 32x unasked, and the ``sq`` encoder at 1, 2 or 4 bits, on ``faiss`` and on
    ``lucene`` (READ in k-NN, 3.10.0: ``LuceneFlatMethodResolver``, ``ResolvedIndexSpec.getRescoreContext``); the
    ``binary`` encoder it does not (#739)."""
    method = cast('Mapping[str, object]', mapping.get('method', {}))
    if method.get('name') == 'flat':
        return True
    encoder = cast('Mapping[str, Mapping[str, object]]', method.get('parameters', {})).get('encoder', {})
    parameters = cast('Mapping[str, object]', encoder.get('parameters', {}))
    return encoder.get('name') == 'sq' and parameters.get('bits') in (1, 2, 4)


def _compressed(mapping: Mapping[str, object]) -> bool:
    """Whether the mapping's ``mode`` and ``compression_level`` have the neighbours scored again."""
    level, mode = mapping.get('compression_level'), cast('str', mapping.get('mode'))
    return (level in _RESCORED_LEVELS or mode == 'on_disk') and level not in _PLAIN_LEVELS.get(mode, ())


def _tell_rescored(check: VectorCheck, mappings: Mapping[str, Mapping[str, object] | None]) -> None:
    """Log at INFO each index of OpenSearch that keeps the field's vectors compressed, where the declaration leaves
    ``candidates`` to the library: no finding, as every request answers, but slower than it may have to (#722)."""
    if check.declaration.candidates is not None:
        _tell_approximate(check)
        return
    for index in filter(lambda name: _rescored(mappings[name]), mappings):
        log.info(
            'datatables_vector_search_candidates: "%s" in "%s" is disk-based or compressed, so OpenSearch may read '
            'full vectors again for up to 10,000 neighbours of a search by meaning, which can take long on a large '
            'index. If it does, set candidates to ask for fewer, which can miss more of the nearest documents.',
            check.declaration.field,
            index,
            extra={'vector_field': check.declaration.field, 'index': index},
        )


def _tell_approximate(check: VectorCheck) -> None:
    """Log at INFO that ``candidates`` turns the exact answers under a filter off on Elasticsearch (#727)."""
    if check.engine is ELASTICSEARCH and not answers_exactly(check.declaration):
        log.info(
            'datatables_vector_search_candidates: candidates is set without max_exact_rows, so a filtered search by '
            'meaning on "%s" asks Elasticsearch for that many neighbours and can miss most of the nearest under a '
            'filter whose documents lie far from the query. Set max_exact_rows too, or remove candidates: a request '
            'that few enough documents match is then answered exactly.',
            check.index,
            extra={'vector_field': check.declaration.field, 'index': check.index},
        )


def _two_ways(check: VectorCheck, mappings: Mapping[str, Mapping[str, object] | None]) -> list[str]:
    """The finding of a vector field mapped two ways across the indices of ``mappings``; none when it is mapped
    alike."""
    engine = check.engine
    if len({vector_shape(engine, mapping) for mapping in mappings.values()}) <= 1:
        return []
    each = '; '.join(f'"{index}" {shape_text(engine, mapping)}' for index, mapping in mappings.items())
    return [
        f'"{check.declaration.field}" is mapped two ways across the indices of "{check.index}" ({each}): map it '
        'alike in each.'
    ]


#: The first OpenSearch whose nested ``knn`` query applies a filter other than exact values on the document's fields:
#: 2.19.7, 2.19.9, 3.0.0, 3.1.0, 3.2.0 and 3.4.0 find no document under one, 3.5.0, 3.6.0 and 3.10.0 answer right
#: (MEASURED 2026-12-20, #615; the fix is k-NN #2990, READ 2026-12-20)
_NESTED_FILTERS_FROM = (3, 5)
#: What an older OpenSearch does to a nested search by meaning, as the WARNING says it
_NESTED_FILTERS_LIMIT = (
    'before OpenSearch 3.5.0 a search by meaning over nested_vectors finds no row under any filter other than exact '
    "values: a search text, a range or a test for a value finds nothing, the table's base_filter and scope included."
)


def version_warning(version: object) -> str | None:
    """The WARNING of an OpenSearch server's ``info()`` answer under ``nested_vectors`` (PRD-D26): one before 3.5.0,
    and one when the version could not be read, saying why; None for 3.5.0 or later, or when it was not asked."""
    if version is NOT_ASKED:
        return None
    why = next((text for unread, text in INFO_UNREAD if unread is version), None)
    return _version_limit(version) if why is None else f'{why}: {_NESTED_FILTERS_LIMIT}'


def _version_limit(version: object) -> str | None:
    """The WARNING of an ``info()`` answer that was read: before 3.5.0, or no OpenSearch version in it; None for
    3.5.0 or later."""
    found = _opensearch_version(version)
    if found is None:
        return f'the server version was not read, so nested_vectors is not checked against it: {_NESTED_FILTERS_LIMIT}'
    number, major_minor = found
    if major_minor >= _NESTED_FILTERS_FROM:
        return None
    return f'the server runs OpenSearch {number}, and {_NESTED_FILTERS_LIMIT} Upgrade to 3.5.0 or later.'


def _opensearch_version(answer: object) -> tuple[str, tuple[int, int]] | None:
    """The version number of OpenSearch's ``info()`` ``answer`` and its major and minor, None for none or another
    distribution."""
    found = _version_fields(answer)
    number = found.get('number')
    if found.get('distribution') != 'opensearch' or not isinstance(number, str):
        return None
    parsed = re.match(r'(\d+)\.(\d+)', number)
    return None if parsed is None else (number, (int(parsed[1]), int(parsed[2])))


def _version_fields(answer: object) -> Mapping[str, object]:
    """The ``version`` object of an ``info()`` ``answer``; empty where it has none."""
    body = answer_body(answer)
    found = cast('Mapping[str, object]', body).get('version') if isinstance(body, Mapping) else None
    return cast('Mapping[str, object]', found) if isinstance(found, Mapping) else {}


def parent_paths(field: str) -> list[str]:
    """The object fields on the path of ``field``, outermost first: ``chunks`` for ``chunks.embedding``."""
    parts = field.split('.')
    return ['.'.join(parts[:depth]) for depth in range(1, len(parts))]


def path_findings(
    engine: Engine, declaration: VectorSearch, declared: tuple[str | None, set[str]], caps: object
) -> tuple[list[str], list[str]]:
    """The errors and the WARNINGs of a dotted vector field's path in each index of a ``field_caps`` answer ``caps``
    on its object fields against ``nested``, ``nested_vectors`` (PRD-D26); none when the path was not read. A nested
    field inside another is not supported on either engine; a nested field ``nested`` does not name, or ``nested``
    naming one that is not nested, is an error on OpenSearch, whose requests find no row or are refused, and a WARNING
    on Elasticsearch, which answers either way. ``field_caps`` tells a nested field from an object, which
    ``get_field_mapping`` answers alike (MEASURED on OpenSearch 3.10.0 and 2.19.7, Elasticsearch 9.5.7 and 8.19.26,
    #601). ``declared`` is ``nested_vectors`` and the indices that map the vector field: under ``nested_vectors`` an
    index of them whose path the answer leaves out is a WARNING that the path is not checked there, as it is mapped.
    """
    if caps is None or caps is UNCHECKED:
        return [], []
    parents = parent_paths(declaration.field)
    found = (
        _index_path_problem(index, (parents, kinds), declaration.field, declared)
        for index, kinds in _kinds_by_index(caps, parents).items()
    )
    return _by_severity(filter(None, found), engine)  # an index without a finding gives None


#: What a finding on the vector field's path is: what neither engine supports, an error; a contradiction of
#: ``nested_vectors``, an error on OpenSearch and a WARNING on Elasticsearch; or a path left unchecked, a WARNING
type _PathFinding = Literal['unsupported', 'contradiction', 'unchecked']


def _by_severity(found: Iterable[tuple[_PathFinding, str]], engine: Engine) -> tuple[list[str], list[str]]:
    """The errors and the WARNINGs among the path's findings, in order (``_PathFinding``)."""
    errors: list[str] = []
    warnings: list[str] = []
    for finding, text in found:
        error = finding == 'unsupported' or (finding == 'contradiction' and engine is OPENSEARCH)
        (errors if error else warnings).append(text)
    return errors, warnings


def _index_path_problem(
    index: str, path: tuple[list[str], list[str | None]], field: str, declared: tuple[str | None, set[str]]
) -> tuple[_PathFinding, str] | None:
    """What ``_path_problem`` finds of one index, the types of the ``path``'s object fields in it, or
    ``_path_left_out`` where the answer leaves the path out; None for no finding, or an index that does not map the
    path (``get_field_mapping``'s findings name it)."""
    parents, kinds = path
    if kinds[0] is None:
        return _path_left_out(index, parents[0], declared)
    found = [parent for parent, kind in zip(parents, kinds, strict=True) if kind == 'nested']
    return _path_problem(index, field, declared[0], found)


def _path_left_out(
    index: str, outermost: str, declared: tuple[str | None, set[str]]
) -> tuple[_PathFinding, str] | None:
    """The finding that the path is not checked in ``index``, whose ``outermost`` object field the answer gives no
    type of: under ``nested_vectors``, where the index maps the vector field; else no finding."""
    nested, mapped = declared
    if nested is not None and index in mapped:
        return 'unchecked', f'field_caps gives no type of {outermost} in "{index}", so its path is not checked.'
    return None


def _kinds_by_index(caps: object, fields: list[str]) -> dict[str, list[str | None]]:
    """Each index of a ``field_caps`` answer with the type of each of ``fields`` in it, None where it does not map
    one: an entry by type lists its ``indices`` only when the indices differ, else it holds for all."""
    body = cast('Mapping[str, object]', answer_body(caps))
    entries = cast('FieldCaps', body.get('fields') or {})
    return {
        str(index): [_kind_in(entries.get(name, {}), str(index)) for name in fields]
        for index in cast('list[object]', body.get('indices') or [])
    }


def _kind_in(by_type: Mapping[str, Mapping[str, object]], index: str) -> str | None:
    """The type a ``field_caps`` entry gives a field in ``index``, None for none or ``unmapped``."""
    for kind, entry in by_type.items():
        listed = cast('list[object] | None', entry.get('indices'))
        if listed is None or index in listed:
            return None if kind == 'unmapped' else kind
    return None


def _path_problem(index: str, field: str, nested: str | None, found: list[str]) -> tuple[_PathFinding, str] | None:
    """What is unsupported or contradicts ``nested`` among the nested fields ``found`` on ``field``'s path in ``index``;
    None for neither."""
    if len(found) > 1:
        return 'unsupported', (
            f'In "{index}", {found[1]} is a nested field inside the nested field {found[0]}, on the path of {field}: '
            'a nested field inside another is not supported. Map the vectors in one nested field.'
        )
    mapped = found[0] if found else None
    if mapped == nested:
        return None
    if mapped is not None:
        return 'contradiction', (
            f'In "{index}", {mapped} is a nested field and nested_vectors does not name it, so on OpenSearch every '
            f'request finds no document: declare nested_vectors={mapped!r}.'
        )
    return 'contradiction', (
        f'In "{index}", {nested} is mapped as an object, not as a nested field, and nested_vectors names it, so '
        f'OpenSearch refuses every request: map {nested} as "type": "nested", or leave nested_vectors unset.'
    )


def vector_mappings(answer: object, field: str) -> dict[str, Mapping[str, object] | None]:
    """The vector field's mapping in each index of ``get_field_mapping``'s ``answer``, None where the index does not
    map it."""
    found: dict[str, Mapping[str, object] | None] = {}
    for index, entry in cast('Mapping[str, Mapping[str, Mapping[str, object]]]', answer_body(answer)).items():
        mapped = cast('Mapping[str, Mapping[str, object]]', entry.get('mappings', {})).get(field, {})
        leaves = cast('Mapping[str, Mapping[str, object]]', mapped.get('mapping', {}))
        found[index] = next(iter(leaves.values()), None)
    return found


def unreported_by_index(
    engine: Engine, field: str, mappings: Mapping[str, Mapping[str, object] | None]
) -> list[tuple[str, str, str]]:
    """What a vector mapping of the field leaves unreported, by index, so the declaration is not checked for it: a
    space the index sets (OpenSearch's ``index.knn.space_type``), and a dimension a trained model holds (``model_id``),
    each logged as a WARNING."""
    found = [
        (index, what, declared)
        for index, mapping in mappings.items()
        for what, declared in _unreported_in(engine, mapping)
    ]
    for index, what, declared in found:
        log.warning(
            'datatables_vector_search_check: the mapping of "%s" in "%s" reports no %s, so %s is not checked.',
            field,
            index,
            what,
            declared,
            extra={'vector_field': field, 'index': index},
        )
    return found


def _unreported_in(engine: Engine, mapping: Mapping[str, object] | None) -> list[tuple[str, str]]:
    """What one index's vector mapping leaves unreported (``unreported_by_index``), each with what of the declaration
    is then not checked; none where the index does not map the field as the engine's vector type."""
    if mapping is None or mapping.get('type') != engine.kind:
        return []
    unreported = ((engine.space_word, 'distance', engine.space), ('dimension', 'dimensions', _dimension_of(engine)))
    return [(what, declared) for what, declared, reported in unreported if reported(mapping) is None]


def _dimension_of(engine: Engine) -> Callable[[Mapping[str, object]], object]:
    """How a mapping of ``engine`` gives the vector's length; None for one a trained model holds."""
    return lambda mapping: mapping.get(engine.dimension)


def vector_shape(engine: Engine, mapping: Mapping[str, object] | None) -> tuple[tuple[str, object], ...]:
    """What the check compares across the indices of a vector field's mappings; nothing where an index does not map
    it."""
    return () if mapping is None else engine.shape(mapping)


def shape_text(engine: Engine, mapping: Mapping[str, object] | None) -> str:
    """How an index maps the vector field, as the finding of a field mapped two ways names it."""
    if mapping is None:
        return 'does not map it'
    return 'maps ' + ', '.join(f'{key} {value}' for key, value in engine.shape(mapping))


def vector_mismatch(
    engine: Engine, declaration: VectorSearch, index: str, mapping: Mapping[str, object] | None
) -> list[str]:
    """What does not fit between ``declaration`` and its field's ``mapping`` in ``index``, each with the fix."""
    field, kind = declaration.field, engine.kind
    if mapping is None:
        return [f'"{index}" does not map "{field}": map it as a {kind} of {declaration.dimensions} dimensions.']
    if mapping.get('type') != kind:
        return [f'In "{index}", "{field}" is a {mapping.get("type")}, no {kind}: name the {kind} field.']
    found = (
        _dimension_mismatch(engine, declaration, index, mapping),
        engine.stored(index, field, mapping),
        _space_mismatch(engine, declaration, index, mapping),
    )
    return [problem for problem in found if problem is not None]


def _dimension_mismatch(
    engine: Engine, declaration: VectorSearch, index: str, mapping: Mapping[str, object]
) -> str | None:
    dimension = mapping.get(engine.dimension)
    if dimension is None or dimension == declaration.dimensions:
        return None
    return (
        f'In "{index}", "{declaration.field}" has {dimension} dimensions, and vector_search declares '
        f'{declaration.dimensions}: declare dimensions={dimension}.'
    )


def _space_mismatch(engine: Engine, declaration: VectorSearch, index: str, mapping: Mapping[str, object]) -> str | None:
    """A space other than ``distance`` names; one the mapping does not report is a WARNING (``unreported_by_index``)."""
    space = engine.space(mapping)
    fits = engine.spaces.get(cast('str', space))
    if space is None or fits == declaration.distance:
        return None
    *others, last = engine.spaces
    fix = f"declare distance='{fits}'" if fits else f'map the field with {", ".join(others)} or {last}'
    return (
        f'In "{index}", "{declaration.field}" is ranked by the {engine.space_word} {space}, and vector_search '
        f"declares distance='{declaration.distance}': {fix}."
    )
