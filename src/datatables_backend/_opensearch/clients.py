"""How a client is asked and what it answers: the calls the start-up checks make of a client, and the search and count
answers as the table reads them."""

from __future__ import annotations

from collections.abc import Awaitable
from collections.abc import Mapping
from collections.abc import Sequence
import inspect
import logging
import re
from typing import Protocol
from typing import TypedDict
from typing import cast

from .columns import DOCUMENT_ID

log = logging.getLogger('datatables_backend')


class _Total(TypedDict):
    value: int
    relation: str


class Hit(TypedDict, total=False):
    _index: str
    _id: str
    _score: object
    _source: Mapping[str, object]
    #: A nested query's inner hits by its name, the nested path unless named (the row fields' search, #681)
    inner_hits: Mapping[str, object]
    #: The names of the named queries the hit matched: a list, or a mapping by name where the scores are asked for
    matched_queries: Sequence[str] | Mapping[str, object]


class _Hits(TypedDict):
    total: _Total | int
    hits: list[Hit]


class SearchAnswer(TypedDict):
    """The keys of a search answer read here; ``partial_answer`` checks ``_shards`` and ``timed_out``."""

    hits: _Hits


class CountAnswer(TypedDict):
    count: int


#: The header Elasticsearch sends on every answer, and elasticsearch-py checks (``from_elasticsearch``)
_PRODUCT = 'x-elastic-product'


#: What the start-up check asks of a client: `_field_caps` only, so a client for requests need not offer it.
#: opensearch-py's signature has ``params``, and its ``fields`` keyword is read by a decorator, which a type checker
#: does not see; elasticsearch-py's declares ``fields``, a field of the request body, and deprecates ``params``. So a
#: client is asked the way its ``field_caps`` declares (``ask_field_caps``)
class SyncParamsCaps(Protocol):
    def field_caps(self, *, index: str, params: Mapping[str, str]) -> object: ...


class SyncFieldsCaps(Protocol):
    def field_caps(self, *, index: str, fields: list[str], include_unmapped: bool) -> object: ...


class AsyncParamsCaps(Protocol):
    def field_caps(self, *, index: str, params: Mapping[str, str]) -> Awaitable[object]: ...


class AsyncFieldsCaps(Protocol):
    def field_caps(self, *, index: str, fields: list[str], include_unmapped: bool) -> Awaitable[object]: ...


#: What the vector check asks of a client's ``indices``: ``get_field_mapping``, on Elasticsearch with the keyword
#: ``include_defaults`` (``_ask_field_mapping``)
class PlainMappings(Protocol):
    def get_field_mapping(self, *, fields: str, index: str) -> object: ...


class DefaultsMappings(Protocol):
    def get_field_mapping(self, *, fields: str, index: str, include_defaults: bool) -> object: ...


class AsyncPlainMappings(Protocol):
    def get_field_mapping(self, *, fields: str, index: str) -> Awaitable[object]: ...


class AsyncDefaultsMappings(Protocol):
    def get_field_mapping(self, *, fields: str, index: str, include_defaults: bool) -> Awaitable[object]: ...


#: A client with either form of ``field_caps``, sync or async
type AnyFieldCaps = SyncParamsCaps | SyncFieldsCaps | AsyncParamsCaps | AsyncFieldsCaps


def ask_field_caps(client: AnyFieldCaps, index: str, fields: list[str]) -> object:
    """Call ``client.field_caps`` for ``fields`` with ``include_unmapped``, without which OpenSearch leaves out the
    ``unmapped`` entry of a field some indices do not map (MEASURED by CI on 3.10.0 and 2.19.7, #418), which the key is
    checked for. It is asked with keywords when its signature declares ``fields`` (elasticsearch-py, where one
    comma-joined string would be one field name), else through ``params`` (opensearch-py, and a client written for
    1.0)."""
    if 'fields' in inspect.signature(client.field_caps).parameters:
        return cast('SyncFieldsCaps', client).field_caps(index=index, fields=fields, include_unmapped=True)
    params = {'fields': ','.join(fields), 'include_unmapped': 'true'}
    return cast('SyncParamsCaps', client).field_caps(index=index, params=params)


def answer_body(answer: object) -> object:
    """An answer as the mapping it holds: itself when it is one, else its ``body`` when that is one (elasticsearch-py's
    ``ObjectApiResponse``), else itself, which ``partial_answer`` then calls unverifiable."""
    if isinstance(answer, Mapping):
        return cast('Mapping[str, object]', answer)
    body: object = getattr(answer, 'body', None)
    return cast('Mapping[str, object]', body) if isinstance(body, Mapping) else answer


def from_elasticsearch(answer: object) -> bool:
    """Whether an answer says it comes from Elasticsearch: elasticsearch-py checks the header on every answer, and
    keeps the headers in ``meta``. A plain mapping carries none, so it reads as OpenSearch."""
    headers: object = getattr(getattr(answer, 'meta', None), 'headers', None)
    return isinstance(headers, Mapping) and cast('Mapping[str, object]', headers).get(_PRODUCT) == 'Elasticsearch'


def is_elastic(client: object) -> bool:
    """Whether ``client`` is elasticsearch-py's, which serves Elasticsearch alone (``mapping.not_checked``), or of an
    app's class derived from it."""
    return any(each.__module__.partition('.')[0] == 'elasticsearch' for each in type(client).__mro__)


#: ``info()`` could not be asked: the client has none, or the server does not serve it (404, as a serverless
#: collection may not, INFERRED); or the server refused it (403) (``version_warning``)
_NO_INFO = object()
_INFO_REFUSED = object()
#: The privilege OpenSearch asks for ``info()`` (``GET /``)
_INFO_PRIVILEGE = 'cluster:monitor/main'
_NOT_SERVED = 404
#: Why an ``info()`` could not be read, by what ``ask_info`` left
INFO_UNREAD = (
    (
        _INFO_REFUSED,
        f'the server refused (403) info(), so its version is not checked; the user may lack {_INFO_PRIVILEGE}',
    ),
    (_NO_INFO, 'the client has no info(), or the server does not serve it, so its version is not checked'),
)


def ask_info(client: object) -> object:
    """The server's ``info()`` answer, ``_NO_INFO`` when the client has none or the server does not serve it, or
    ``_INFO_REFUSED`` for a 403; any other failure raises."""
    info = getattr(client, 'info', None)
    if not callable(info):
        return _NO_INFO
    try:
        return info()
    except Exception as error:
        return _info_failed(error)


async def ask_info_async(client: object) -> object:
    """``ask_info`` with an async client."""
    info = getattr(client, 'info', None)
    if not callable(info):
        return _NO_INFO
    try:
        return await cast('Awaitable[object]', info())
    except Exception as error:
        return _info_failed(error)


def _info_failed(error: Exception) -> object:
    """What a failed ``info()`` call leaves (``ask_info``): a refusal or an unserved call, else ``error`` raised."""
    if forbidden(error):
        return _INFO_REFUSED
    if getattr(error, 'status_code', None) == _NOT_SERVED:
        return _NO_INFO
    raise error


def hit_id(hit: Hit) -> str:
    return cast('str', hit.get(DOCUMENT_ID))


def lower_bound(answer: Mapping[str, object]) -> bool:
    """Whether the search's total says only "at least this many" (PRD-C9): ``track_total_hits`` is sent, but a server
    or a proxy in between may not honour it."""
    total = cast('SearchAnswer', answer)['hits']['total']
    return isinstance(total, Mapping) and total.get('relation') == 'gte'


_FORBIDDEN = 403
_BAD_REQUEST = 400


def forbidden(error: Exception) -> bool:
    """Whether the server refused the call with a 403, as for a privilege the user lacks: opensearch-py's
    ``AuthorizationException`` carries 403; any other error whose ``status_code`` is 403 counts too."""
    status: object = getattr(error, 'status_code', None)
    return status == _FORBIDDEN


def bad_request(error: Exception) -> bool:
    """Whether the server answered the call with a 400."""
    status: object = getattr(error, 'status_code', None)
    return status == _BAD_REQUEST


def too_many_clauses(error: Exception) -> bool:
    """Whether the engine refused the search for the number of its clauses (``maxClauseCount``), of which it counts more
    than the budget does (PRD-C17): two for a word on a ``text+keyword`` column, one for each word of a phrase.
    OpenSearch 2 says so with a 500."""
    told = repr(error)
    return 'too many nested clauses' in told or (bad_request(error) and 'maxClauseCount' in told)


#: The day of the reason both engines give for one a ``date_nanos`` field cannot hold (MEASURED on OpenSearch 3.10 and
#: 2.19, Elasticsearch 9.5 and 8.19)
_NOT_IN_NANOSECONDS = re.compile(r'date\[(\d{4}-\d\d-\d\d)T[^]]*\][^\[\]]*cannot be stored in nanosecond resolution')


def day_not_held(error: Exception) -> str | None:
    """The day, as ``YYYY-MM-DD``, for which the engine refused the search, since a ``date_nanos`` field holds none
    outside 1970 to 2262; None for any other error."""
    found = _NOT_IN_NANOSECONDS.search(repr(error)) if bad_request(error) else None
    return None if found is None else found[1]


def sorts_dates_as_text(error: Exception) -> bool:
    """Whether the engine refused a search for the ``numeric_type`` a date column is sorted with: the index maps the
    field as ``keyword``, whose ISO dates sort as text."""
    return bad_request(error) and '[numeric_type] option cannot be set' in repr(error)


def sorted_as_text(body: Mapping[str, object]) -> dict[str, object]:
    """``body`` with no ``numeric_type`` in its sort."""
    entries = cast('Sequence[Mapping[str, Mapping[str, object]]]', body['sort'])
    return {**body, 'sort': [{field: _untyped(placed) for field, placed in each.items()} for each in entries]}


def _untyped(placed: Mapping[str, object]) -> dict[str, object]:
    return {name: value for name, value in placed.items() if name != 'numeric_type'}


def whole_number(value: object, minimum: int) -> int | None:
    return value if type(value) is int and value >= minimum else None


def aggregations_of(answer: Mapping[str, object]) -> Mapping[str, Mapping[str, object]] | None:
    """The aggregations of a complete answer; None for one with no shard (a pattern that matches no index), which holds
    none (RUN on OpenSearch 3.10.0), so every list it reads is empty. Any other answer without them raises
    ``KeyError``, never reads as no lists."""
    if cast('Mapping[str, object]', answer['_shards'])['total'] == 0:
        return None
    return cast('Mapping[str, Mapping[str, object]]', answer['aggregations'])


def shard_counts(answer: Mapping[str, object]) -> dict[str, int | None]:
    """The ``_shards`` counts of a search or count answer (``partial_answer``), None for one missing or of the wrong
    type."""
    shards = answer.get('_shards')
    fields: Mapping[str, object] = cast('Mapping[str, object]', shards) if isinstance(shards, Mapping) else {}
    return {name: whole_number(fields.get(name), 0) for name in ('total', 'successful', 'failed')}


def whole(answer: object) -> bool:
    """Whether a search's answer is known to cover every shard (``partial_answer``), logged nowhere: for a search
    another one can stand in for."""
    body = answer_body(answer)
    if not isinstance(body, Mapping):
        return False
    fields = cast('Mapping[str, object]', body)
    counts = shard_counts(fields)
    return not (_lacks_shards(fields, counts) or unread_parts(fields, counts))


def _lacks_shards(fields: Mapping[str, object], counts: Mapping[str, int | None]) -> bool:
    """Whether a shard or a cluster failed, or is missing without being counted as failed, or the search timed out."""
    missing = _fewer_answered(counts['total'], counts['successful'])
    return bool(counts['failed']) or missing or fields.get('timed_out') is True or lost_clusters(fields)


def is_partial(fields: Mapping[str, object], counts: Mapping[str, int | None], index: str) -> bool:
    """Whether the answer says it is partial (``partial_answer``), logged at ERROR when it is."""
    if not _lacks_shards(fields, counts):
        return False
    log.error(
        'opensearch_answer_partial',
        extra={
            'index': index,
            'timed_out': fields.get('timed_out') is True,
            'shards_total': counts['total'],
            'shards_successful': counts['successful'],
            'shards_failed': counts['failed'],
        },
    )
    return True


def lost_clusters(fields: Mapping[str, object]) -> bool:
    """Whether a cross-cluster search did not get a whole answer from every cluster: one was skipped, or (as
    Elasticsearch reports) failed, answered in part or is still running, whose shards may be in no count of
    ``_shards``; or fewer clusters answered than it searched, whatever the others are called."""
    clusters = fields.get('_clusters')
    if not isinstance(clusters, Mapping):
        return False
    counts = cast('Mapping[str, object]', clusters)
    lost = ('skipped', 'failed', 'partial', 'running')
    fewer = _fewer_answered(counts.get('total'), counts.get('successful'))
    return fewer or any(type(count := counts.get(name)) is int and count > 0 for name in lost)


def _fewer_answered(total: object, successful: object) -> bool:
    """Whether fewer shards or clusters answered than were searched: both counts read as whole numbers, and
    ``successful`` below ``total``."""
    return type(total) is int and type(successful) is int and successful < total


def unread_parts(fields: Mapping[str, object], counts: Mapping[str, int | None]) -> list[str]:
    """What of the answer could not be read, by its path: ``_shards`` or its counts, and ``timed_out``."""
    unreadable = _unread_shards(fields, counts)
    if 'timed_out' in fields and not isinstance(fields['timed_out'], bool):
        unreadable.append('timed_out')
    return unreadable


def _unread_shards(fields: Mapping[str, object], counts: Mapping[str, int | None]) -> list[str]:
    """What of ``_shards`` could not be read: the whole of it when it is no object, else each count that is no whole
    number."""
    if not isinstance(fields.get('_shards'), Mapping):
        return ['_shards']
    return [f'_shards.{name}' for name, value in counts.items() if value is None]
