"""A FastAPI dependency that reads a DataTables request.

@app.post('/users/table')
async def users_table(params: DataTablesParams, session: SessionDep) -> dict[str, Any]:
    return (await users.fetch(params, session)).to_dict()
"""

from __future__ import annotations

from collections.abc import Mapping
from collections.abc import Sequence
import json
from typing import Annotated
from typing import cast
from urllib.parse import parse_qsl

from fastapi import Depends
from fastapi import HTTPException
from fastapi import Request
from starlette.requests import ClientDisconnect  # Starlette is FastAPI's own dependency; FastAPI does not re-export it

from .protocol import DTParams
from .protocol import MalformedRequest
from .protocol import parse_request

__all__ = ['DataTablesParams', 'parse_datatables_request']

_MALFORMED = 'The table request is malformed: send it as a JSON object or as a form.'
_DISCONNECTED = 'The request body could not be read: the client disconnected; send the request again.'
#: The most fields Starlette reads from a form, which a form read here without its parser is held to as well
_FORM_FIELD_LIMIT = 1000
#: The media types whose body Starlette's own form parser reads
_FORM_TYPES = ('application/x-www-form-urlencoded', 'multipart/form-data')


async def parse_datatables_request(request: Request) -> DTParams:
    """The request's DataTables parameters: from the body when there is one, otherwise from the query string; the two
    are never merged (PRD-A9). A body that decodes to a JSON object is read as JSON whatever its Content-Type, since
    DataTables' ``submitAs: 'json'`` keeps the form's; any other body is read as a form.

    A request the library cannot read answers 422 with ``{"detail": {"message": ..., "draw": ...}}``: the message
    names a parameter, never a value, and ``draw`` is the request's own, left out when it could not be read.

    A client that disconnects while the body is read answers 400 with a text that names no value, as FastAPI's own body
    parsing does, and nothing is logged: it is neither the integrator's mistake nor the user's, so it is no 422, and no
    exception leaves for the server to report as an unhandled error.
    """
    try:
        return parse_request(await _data(request))
    except ClientDisconnect:  # an ordinary event (a page left, a proxy timed out), nobody is there to read an error
        raise HTTPException(status_code=400, detail=_DISCONNECTED) from None
    except MalformedRequest as exc:
        raise _unprocessable(exc) from None
    except (ValueError, RecursionError):  # not UTF-8, or too many fields; the parser's message would quote the body
        raise HTTPException(status_code=422, detail={'message': _MALFORMED}) from None


async def _data(request: Request) -> Mapping[str, object] | Sequence[tuple[str, object]]:
    """What the request holds of the DataTables parameters, for ``parse_request``: the query string when the body is
    empty, else the body as a JSON object when it is one, else as a form."""
    body = await request.body()
    if not body.strip():
        return list(request.query_params.multi_items())
    data = _json_object(body)
    return data if data is not None else await _form(request, body)


def _unprocessable(exc: MalformedRequest) -> HTTPException:
    """The 422 for a request the library could not read: its message, which may name a parameter and never a value, and
    the request's own ``draw`` when it could be read."""
    detail: dict[str, object] = {'message': str(exc)}
    if exc.draw is not None:
        detail['draw'] = exc.draw
    return HTTPException(status_code=422, detail=detail)


def _json_object(body: bytes) -> dict[str, object] | None:
    """``body`` as a JSON object, or None for anything else: text, a list, and a body nested too deep to decode."""
    if not body.lstrip().startswith(b'{'):
        return None
    try:
        decoded: object = json.loads(body)  # typed Any
    except (ValueError, RecursionError):  # JSONDecodeError and UnicodeDecodeError are ValueErrors
        return None
    # A JSON object's keys are text; `isinstance` alone leaves its keys and values unknown to the type checker
    return cast(dict[str, object], decoded) if isinstance(decoded, dict) else None


async def _form(request: Request, body: bytes) -> Sequence[tuple[str, object]]:
    """``body`` as the form it is: through Starlette's parser under a form media type, as urlencoded text under any
    other."""
    media_type = request.headers.get('content-type', '').split(';')[0].strip().lower()
    if media_type in _FORM_TYPES:
        return list((await request.form()).multi_items())
    return parse_qsl(body.decode(), keep_blank_values=True, max_num_fields=_FORM_FIELD_LIMIT)


#: The parsed DataTables request as a handler parameter (``params: DataTablesParams``)
DataTablesParams = Annotated[DTParams, Depends(parse_datatables_request)]
