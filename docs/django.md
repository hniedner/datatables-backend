# A DataTables server-side view in Django

datatables-backend queries through SQLAlchemy or OpenSearch, not through the Django ORM: a Django view answers a
DataTable from a table that SQLAlchemy reaches, on the database Django uses or any other. The view reads the request,
hands it to `parse_request`, and answers with what `fetch_sync` returns. This page is the whole view.
[A route without FastAPI](usage.md#a-route-without-fastapi) describes the same steps for any framework.

```python
import json
from typing import Any

from django.http import HttpRequest, HttpResponse, JsonResponse, QueryDict
from django.views.decorators.http import require_http_methods
from sqlalchemy.orm import Session

from datatables_backend import Column, MalformedRequestError, parse_request
from datatables_backend.sqlalchemy import SQLTable

users = SQLTable(users_table, [Column('id'), Column('email'), Column('joined')])
MALFORMED = 'The table request is malformed: send it as a JSON object or as a form.'


@require_http_methods(['GET', 'POST'])
def users_table_view(request: HttpRequest) -> HttpResponse:
    try:
        params = parse_request(request_data(request))
    except MalformedRequestError as exc:  # not a request the library can read: its message names no value
        detail: dict[str, Any] = {'message': str(exc), 'event': exc.event}
        if exc.parameter is not None:  # the request parameter the message names
            detail['parameter'] = exc.parameter
        if exc.draw is not None:  # the request's own draw, when that part could be read
            detail['draw'] = exc.draw
        return JsonResponse({'detail': detail}, status=422)
    except RecursionError:  # a JSON body nested too deep to decode
        return JsonResponse({'detail': {'message': MALFORMED, 'event': MalformedRequestError.event}}, status=422)
    with Session(engine) as session:
        answer = users.fetch_sync(params, session)
    return HttpResponse(answer.model_dump_json(), content_type='application/json')


def request_data(request: HttpRequest) -> dict[str, Any] | QueryDict:
    """The body when there is one, else the query string. A body that is a JSON object is read as JSON whatever its
    Content-Type, since DataTables' `submitAs: 'json'` keeps the form's; any other body is the form Django parsed."""
    if not request.body.strip():
        return request.GET
    try:
        data = json.loads(request.body)
    except ValueError:  # not JSON: a form
        data = None
    return data if isinstance(data, dict) else request.POST
```

`users_table` is a SQLAlchemy `Table` and `engine` a SQLAlchemy `Engine`. For a table Django created, SQLAlchemy can
read the table's columns from the database (`Table('app_user', MetaData(), autoload_with=engine)`); give the engine
the database Django's `DATABASES` setting names. Route the view in `urls.py` as any other, for example
`path('users/table', users_table_view)`, and point a DataTable at it as the
[README's quickstart](../README.md#quickstart) does.

- **What Django's request gives, and what `parse_request` takes.** `request.POST` holds the pairs of a form body
  (Django parses it only when the Content-Type is a form's), `request.GET` the pairs of the query string, and
  `request.body` the raw body, which the view decodes as JSON itself. `parse_request` takes each of them as it is: a
  dict, or anything with a `getlist` method such as Django's `QueryDict`.
- **CSRF.** Django's CSRF middleware refuses a POST without the token. Send it with DataTables' `ajax.headers`
  (`headers: { 'X-CSRFToken': csrftoken }`), as
  [Django's guide to CSRF with AJAX](https://docs.djangoproject.com/en/stable/howto/csrf/#using-csrf-protection-with-ajax)
  shows.
- **The answer.** A user's mistake (`invalid_filter` and the other codes) is a 200 with `error` and `errorCode`, as with
  the FastAPI dependency; only a request the library cannot read is a 422, with the message, its event, the parameter it
  names and the request's `draw` in `{"detail": {...}}`. Put nothing else of the request into the 422: its message
  names at most a parameter, never a value. `model_dump_json()` writes a date as ISO 8601 text (`2026-12-08`).
- **Size.** Django refuses a form or query string of more than `DATA_UPLOAD_MAX_NUMBER_FIELDS` fields (1,000 by
  default) with a 400, where the FastAPI dependency answers 422, and a body over `DATA_UPLOAD_MAX_MEMORY_SIZE`
  (2.5 MB by default) with a 400 too.
- **Other failures.** A failure that is not the user's (a lost connection, a missing table) raises out of `fetch_sync`;
  [A failure that is not the user's](usage.md#a-failure-that-is-not-the-users) says how to answer it to the page too.

`tests/test_recipes.py` runs this block with Django's test client on SQLite.
