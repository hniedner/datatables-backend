# A DataTables server-side route in Flask

datatables-backend has no Flask integration and needs none: a Flask view reads the request, hands it to
`parse_request`, and answers with what `fetch_sync` returns. This page is the whole view, for a SQL table through
SQLAlchemy. [A route without FastAPI](usage.md#a-route-without-fastapi) describes the same steps for any framework. The view answers anybody who can reach it: put your app's sign-in on it, and pass a `scope` where users see different rows
([a filter per user](usage.md#a-filter-per-user-pass-it-to-fetch)).

```python
from typing import Any

from flask import Flask, Response, request
from sqlalchemy.orm import Session

from datatables_backend import Column, MalformedRequestError, parse_request
from datatables_backend.sqlalchemy import SQLTable

app = Flask(__name__)
users = SQLTable(users_table, [Column('id'), Column('email'), Column('joined')])
MALFORMED = 'The table request is malformed: send it as a JSON object or as a form.'


@app.route('/users/table', methods=['GET', 'POST'])
def users_table_route() -> Response | tuple[dict[str, Any], int]:
    try:
        params = parse_request(request_data())
    except MalformedRequestError as exc:  # not a request the library can read: its message names no value
        detail: dict[str, Any] = {'message': str(exc), 'event': exc.event}
        if exc.parameter is not None:  # the request parameter the message names
            detail['parameter'] = exc.parameter
        if exc.draw is not None:  # the request's own draw, when that part could be read
            detail['draw'] = exc.draw
        return {'detail': detail}, 422
    except RecursionError:  # a JSON body nested too deep to decode
        return {'detail': {'message': MALFORMED, 'event': MalformedRequestError.event}}, 422
    with Session(engine) as session:
        answer = users.fetch_sync(params, session)
    return Response(answer.model_dump_json(), mimetype='application/json')


def request_data() -> Any:
    """The body when there is one, else the query string. A body that is a JSON object is read as JSON whatever its
    Content-Type, since DataTables' `submitAs: 'json'` keeps the form's; any other body is the form Flask parsed."""
    if not request.get_data().strip():
        return request.args
    data = request.get_json(force=True, silent=True)
    return data if isinstance(data, dict) else request.form
```

`users_table` is your SQLAlchemy `Table` and `engine` your `Engine`. On the page, point a DataTable at the route as the
[README's quickstart](../README.md#quickstart) does.

- **What Flask's request gives, and what `parse_request` takes.** `request.form` holds the pairs of a form body (Flask
  parses it only when the Content-Type is a form's), `request.args` the pairs of the query string, and
  `request.get_json()` the decoded JSON body. `parse_request` takes each of them as it is: a dict, or anything with a
  `getlist` method such as Flask's `MultiDict`. `force=True` reads the body as JSON whatever its Content-Type.
- **The answer.** A user's mistake (`invalid_filter` and the other codes) is a 200 with `error` and `errorCode`, as with
  the FastAPI dependency; only a request the library cannot read is a 422, with the message, its event, the parameter it
  names and the request's `draw` in `{"detail": {...}}`. Put nothing else of the request into the 422: its message
  names at most a parameter, never a value.
- **Size.** By default Flask limits neither the size nor the number of fields of a URL-encoded body (its
  `MAX_FORM_MEMORY_SIZE` applies to a multipart form only), where the FastAPI dependency refuses more than 32,768
  fields. Set `MAX_CONTENT_LENGTH` to bound the body: Flask answers a larger one with a 413.
- **Other failures.** A failure that is not the user's (a lost connection, a missing table) raises out of `fetch_sync`;
  [A failure that is not the user's](usage.md#a-failure-that-is-not-the-users) says how to answer it to the page too.

- **Flask-SQLAlchemy.** Pass `db.session`; a `total_cache` keeps working with it, under a [`cache_namespace`](usage.md#a-shared-total-cache). With several binds build the table on
  `select(Model).subquery()`: from `Model.__table__` SQLAlchemy cannot tell the model, and the session reads the default
  bind. Two binds share nothing in a cache.

`tests/test_recipes.py` runs this block with Flask's test client on SQLite.
