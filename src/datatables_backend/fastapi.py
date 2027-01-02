"""A FastAPI dependency that reads a DataTables request, and the OpenAPI description of its route.

@app.post('/users/table', responses=DATATABLES_OPENAPI_RESPONSES, openapi_extra=DATATABLES_OPENAPI_REQUEST)
async def users_table(params: DataTablesParams, session: SessionDep) -> dict[str, Any]:
    return (await users.fetch(params, session)).to_dict()
"""

from __future__ import annotations

from collections.abc import Awaitable
from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
import json
import logging
from typing import TYPE_CHECKING
from typing import Annotated
from typing import NotRequired
from typing import TypedDict
from typing import cast
from urllib.parse import parse_qsl

from fastapi import Depends
from fastapi import HTTPException
from fastapi import Request
from starlette.datastructures import FormData
from starlette.exceptions import HTTPException as StarletteHTTPException  # what its form parser raises
from starlette.requests import ClientDisconnect  # Starlette is FastAPI's own dependency; FastAPI does not re-export it

if TYPE_CHECKING:
    from starlette.types import Message

from .cache import check_at_least_one
from .protocol import MAX_PAGE_LENGTH
from .protocol import MAX_VALUES
from .protocol import DTParams
from .protocol import DTResponse
from .protocol import MalformedRequestError
from .protocol import parse_request

__all__ = [
    'DATATABLES_OPENAPI_REQUEST',
    'DATATABLES_OPENAPI_RESPONSES',
    'DataTablesParams',
    'datatables_request_parser',
    'parse_datatables_request',
]

log = logging.getLogger('datatables_backend')

_MALFORMED = 'The table request is malformed: send it as a JSON object or as a form.'
_READ_AS_FORM = (
    'Another part of the app read the body of the table request as a form, and no table request is left of it. If the '
    "page sends JSON (submitAs: 'json'), set contentType: 'application/json' beside it; a middleware must call "
    '`await request.body()` before `await request.form()`.'
)
_DISCONNECTED = 'The request body could not be read: the client disconnected; send the request again.'
#: The most fields a form is read with: PRD-P22's values, of which each field holds at least one, so a form of more
#: is refused while it is read. 1,024 columns as DataTables posts them with ColumnControl are 14,341 fields
_FORM_FIELD_LIMIT = MAX_VALUES
#: The longest body or query string read (PRD-A9): 1,024 columns as DataTables sends them with ColumnControl, ordered
#: by each, are 272 KB as JSON and 582 KB as a form
_BODY_LIMIT = 2 * 1024 * 1024
_TOO_LARGE = 'The table request is larger than 2 MiB: send fewer columns or shorter values.'


async def parse_datatables_request(request: Request) -> DTParams:
    """The request's DataTables parameters: from the body when there is one, otherwise from the query string; the two
    are never merged (PRD-A9). A body that decodes to a JSON object is read as JSON whatever its Content-Type, since
    DataTables' ``submitAs: 'json'`` keeps the form's; any other body is read as a form.

    A request the library cannot read answers 422 with
    ``{"detail": {"message": ..., "event": ..., "parameter": ..., "draw": ...}}``: the message names at most a
    parameter, never a value; ``event`` is the fixed name ``parse_request`` logs it under; ``parameter`` is the request
    parameter it names, left out when it names none; and ``draw`` is the request's own, left out when it could not be
    read. A body that is not UTF-8, repeats a JSON key or holds too many fields is refused before ``parse_request``,
    with the event ``datatables_request_malformed`` and no log record.

    A client that disconnects while the body is read answers 400 with a text that names no value, as FastAPI's own body
    parsing does, and nothing is logged: it is neither the integrator's mistake nor the user's, so it is no 422, and no
    exception leaves for the server to report as an unhandled error.
    """
    return await _parsed(request, MAX_PAGE_LENGTH)


def datatables_request_parser(*, max_length: int) -> Callable[[Request], Awaitable[DTParams]]:
    """A dependency that reads the request as ``parse_datatables_request`` does, its pages held to ``max_length`` rows
    instead of 1000 (PRD-P13): ``params: Annotated[DTParams, Depends(datatables_request_parser(max_length=5000))]``.

    Raises:
        TypeError: ``max_length`` is not an ``int``, or is a ``bool``, raised here, at start-up, not on a request.
        ValueError: ``max_length`` is below 1.
    """
    max_length = check_at_least_one('max_length', max_length, 'the most rows a page may ask for')

    async def parse(request: Request) -> DTParams:
        return await _parsed(request, max_length)

    return parse


async def _parsed(request: Request, max_length: int) -> DTParams:
    """The request's parameters, its pages held to ``max_length``, or the HTTP error that answers it."""
    try:
        return parse_request(await _data(request), max_length=max_length)
    except ClientDisconnect:  # an ordinary event (a page left, a proxy timed out), nobody is there to read an error
        raise HTTPException(status_code=400, detail=_DISCONNECTED) from None
    except MalformedRequestError as exc:
        raise _unprocessable(exc) from None
    except (ValueError, RecursionError):  # not UTF-8, or too many fields; the parser's message would quote the body
        raise HTTPException(
            status_code=422,
            detail=DataTablesMalformedRequestDetail(message=_MALFORMED, event=MalformedRequestError.event),
        ) from None


async def _data(request: Request) -> Mapping[str, object] | Sequence[tuple[str, object]]:
    """What the request holds of the DataTables parameters, for ``parse_request``: the query string when the body is
    empty, else the body as a JSON object when it is one, else as a form."""
    form = _form_read(request)
    if form is not None:
        return _taken(request, form) or _query(request)
    body = await _body(request)
    if not body.strip():
        return _query(request)
    data = _json_object(body)
    return data if data is not None else await _form(request, body)


def _query(request: Request) -> Sequence[tuple[str, object]]:
    if len(cast('bytes', request.scope.get('query_string', b''))) > _BODY_LIMIT:
        raise _too_large()
    return list(request.query_params.multi_items())


def _form_read(request: Request) -> Sequence[tuple[str, object]] | None:
    """The fields of the form that another part of the app has read from ``request`` already, as an ``await
    request.form()`` or a ``Form()`` parameter does; None where none was: the body is still to be read."""
    # Starlette keeps the form here, and the stream is used up then; but a body that was read before it is kept too, and
    # is read as any other
    held = vars(request)
    form = None if '_body' in held else cast('object', held.get('_form'))
    # of a body that is no form Starlette makes an empty one, and leaves the body to be read
    return form.multi_items() if isinstance(form, FormData) and _media_type(request) in _FORMS else None


def _taken(request: Request, form: Sequence[tuple[str, object]]) -> Sequence[tuple[str, object]]:
    """``form`` as it was read, unless it is a JSON object taken for one, whose body is gone.

    Raises:
        MalformedRequestError: the first name of ``form`` opens a JSON object, or a body that was there gave no field.
    """
    if form[0][0].lstrip().startswith('{') if form else _is_lost(request):
        log.warning(MalformedRequestError.event, extra={'parameter': None})  # as `parse_request` logs its own
        raise MalformedRequestError(_READ_AS_FORM)
    return form


def _is_lost(request: Request) -> bool:
    """Whether a urlencoded body gave no field though it was not empty: python-multipart before 0.0.25 drops a last name
    without a ``=``, which JSON is to it, and a middleware that read the form leaves none. A chunked body is not
    told."""
    return _media_type(request) != 'multipart/form-data' and request.headers.get('content-length', '0') != '0'


_FORMS = ('multipart/form-data', 'application/x-www-form-urlencoded')


def _media_type(request: Request) -> str:
    return request.headers.get('content-type', '').split(';')[0].strip().lower()


async def _body(request: Request) -> bytes:
    """The request's body, read up to ``_BODY_LIMIT``; a longer one is answered 413 before more of it is read.

    Raises:
        HTTPException: the body is longer than ``_BODY_LIMIT``.
    """
    read = bytearray()
    async for chunk in request.stream():
        read += chunk
        if len(read) > _BODY_LIMIT:
            raise _too_large()
    body = bytes(read)
    # Starlette keeps a body it has read here, and reads it back for the handler's own `body()`, `json()` and
    # `form()` once the stream is consumed; it has no public way to set it
    vars(request)['_body'] = body
    return body


def _too_large() -> HTTPException:
    """The 413 for a body or a query string longer than ``_BODY_LIMIT``, which quotes nothing of it."""
    return HTTPException(status_code=413, detail={'message': _TOO_LARGE, 'event': 'datatables_request_too_large'})


def _replayed(request: Request, body: bytes) -> Request:
    """``request`` again, its body ``body``, which ``_body`` already read from the stream, for Starlette's parsers."""

    async def receive() -> Message:
        return {'type': 'http.request', 'body': body, 'more_body': False}

    return Request(request.scope, receive)


def _unprocessable(exc: MalformedRequestError) -> HTTPException:
    """The 422 for a request the library could not read: its message, which may name a parameter and never a value,
    the event it is logged under, the parameter it names when it names one, and the request's own ``draw`` when it
    could be read."""
    detail: DataTablesMalformedRequestDetail = {'message': str(exc), 'event': exc.event}
    if exc.parameter is not None:
        detail['parameter'] = exc.parameter
    if exc.draw is not None:
        detail['draw'] = exc.draw
    return HTTPException(status_code=422, detail=detail)


class _RepeatedKeyError(ValueError):
    """A JSON object that repeats a key, which ``json.loads`` would read as its last value."""


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """One JSON object, refused when it repeats a key, as colliding form keys are (PRD-P6)."""
    decoded = dict(pairs)
    if len(decoded) != len(pairs):
        raise _RepeatedKeyError
    return decoded


def _json_object(body: bytes) -> dict[str, object] | None:
    """``body`` as a JSON object, or None for anything else: text, a list, and a body nested too deep to decode.

    Raises:
        ValueError: an object in the body repeats a key (PRD-A9).
    """
    if not body.lstrip().startswith(b'{'):
        return None
    try:
        decoded = cast('object', json.loads(body, object_pairs_hook=_unique))  # typed Any
    except _RepeatedKeyError:
        raise
    except (ValueError, RecursionError):  # JSONDecodeError and UnicodeDecodeError are ValueErrors
        return None
    # A JSON object's keys are text; `isinstance` alone leaves its keys and values unknown to the type checker
    return cast('dict[str, object]', decoded) if isinstance(decoded, dict) else None


async def _form(request: Request, body: bytes) -> Sequence[tuple[str, object]]:
    """``body`` as the form it is: through Starlette's parser when it is multipart, as urlencoded text under any other
    media type, the form's own included, whose parser in starlette 0.40 has no field limit.

    Raises:
        ValueError: the body is not UTF-8, or holds more fields than Starlette reads, or is a multipart form
            Starlette's parser refuses with an HTTP 400 of its own, here the client's malformed request (PRD-A9).
    """
    if _media_type(request) == 'multipart/form-data':
        try:
            return list((await _replayed(request, body).form()).multi_items())  # DataTables never posts one
        except StarletteHTTPException:  # too many fields or a part too large; its message is Starlette's
            raise ValueError('a multipart form Starlette refuses') from None
    return parse_qsl(body.decode(), keep_blank_values=True, max_num_fields=_FORM_FIELD_LIMIT)


#: The parsed DataTables request as a handler parameter (``params: DataTablesParams``)
DataTablesParams = Annotated[DTParams, Depends(parse_datatables_request)]


# The three bodies below are named for the OpenAPI document, whose components take the class name and which a client
# generator turns into type names; they are not exported


class DataTablesMalformedRequestDetail(TypedDict):
    """What is wrong with the request: a message that may name a parameter and never a value; the fixed event name
    of the mistake (``datatables_request_malformed``, or ``datatables_length_refused`` for a page longer than
    allowed); the request parameter it names, when it names one; and the request's own ``draw`` when it could be
    read."""

    message: str
    event: str
    parameter: NotRequired[str]
    draw: NotRequired[int]


class DataTablesMalformedRequest(TypedDict):
    """The 422 body: FastAPI's ``detail``, holding an object rather than its default list of validation errors."""

    detail: DataTablesMalformedRequestDetail


class DataTablesDisconnected(TypedDict):
    """The 400 body for a client that disconnected while its request was read."""

    detail: str


#: The answers of a route that reads ``DataTablesParams``, for ``@app.post(..., responses=...)``: the table's answer
#: (``DTResponse``, a user's mistake included, PRD-A11), the 422 for a malformed request (PRD-A10) and the 400 for a
#: client that disconnected (PRD-A9). Without it, the document shows only the route's own return type
DATATABLES_OPENAPI_RESPONSES: dict[int | str, dict[str, object]] = {
    200: {
        'model': DTResponse,
        'description': "The table's answer; a mistake the user can fix sets error and errorCode",
    },
    400: {'model': DataTablesDisconnected, 'description': 'The client disconnected while the request was read'},
    422: {
        'model': DataTablesMalformedRequest,
        'description': 'The request is not a DataTables request the library can read',
    },
}


def _inlined(schema: object, definitions: Mapping[str, object], seen: tuple[str, ...] = ()) -> object:
    """``schema`` with every ``$ref`` replaced by the definition it names, since a route's extra OpenAPI cannot add
    components; a definition met again inside itself (a SearchBuilder group in a group) becomes an untyped object."""
    if isinstance(schema, list):
        return [_inlined(item, definitions, seen) for item in cast('list[object]', schema)]
    if isinstance(schema, dict):
        return _inlined_object(cast('dict[str, object]', schema), definitions, seen)
    return schema


def _inlined_object(schema: dict[str, object], definitions: Mapping[str, object], seen: tuple[str, ...]) -> object:
    """``_inlined`` for a JSON object: the definition its ``$ref`` names, with its other keys, or each of its values
    inlined; its ``$defs`` are left out."""
    node = dict(schema)
    ref = node.pop('$ref', None)
    _ = node.pop('$defs', None)
    if not isinstance(ref, str):
        return {key: _inlined(value, definitions, seen) for key, value in node.items()}
    name = ref.rsplit('/', 1)[-1]
    if name in seen:
        return {'type': 'object', 'description': f'A {name}, as above: it nests without limit', **node}
    return {**cast('dict[str, object]', _inlined(definitions[name], definitions, (*seen, name))), **node}


def _request_body() -> dict[str, object]:
    schema = DTParams.model_json_schema()
    # Pydantic types the JSON schema `dict[str, Any]`; its `$defs` maps each model's name to its schema
    definitions = cast('Mapping[str, object]', schema.get('$defs', {}))
    form = {'schema': {'type': 'object', 'additionalProperties': {'type': 'string'}}}
    return {
        'description': (
            "A DataTables server-side request: a JSON object, or a form whose keys are DataTables' bracketed names "
            '(columns[0][data], search[value]) with the meaning of the JSON fields. With no body, the same form is '
            'read from the query string.'
        ),
        'content': {
            'application/json': {'schema': _inlined(schema, definitions)},
            'application/x-www-form-urlencoded': form,
            'multipart/form-data': form,
        },
    }


#: The request of a route that reads ``DataTablesParams`` with a body, for ``@app.post(..., openapi_extra=...)``: the
#: JSON object typed field by field, and a form as text fields, since OpenAPI cannot type its bracketed keys. Leave it
#: out of a GET route, which reads the query string
DATATABLES_OPENAPI_REQUEST: dict[str, object] = {'requestBody': _request_body()}
