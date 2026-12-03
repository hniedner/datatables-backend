# datatables-backend

Answer DataTables server-side requests (paging, sorting, search, SearchBuilder and SearchPanes) from SQL or OpenSearch
with one table declaration. It is secure by default: every request is checked against that declaration before any query
runs (see [Safety](https://github.com/hniedner/datatables-backend#safety)).

[![PyPI](https://img.shields.io/pypi/v/datatables-backend)](https://pypi.org/project/datatables-backend/)
[![CI](https://github.com/hniedner/datatables-backend/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/hniedner/datatables-backend/actions/workflows/ci.yml)
[![CodeQL](https://github.com/hniedner/datatables-backend/actions/workflows/github-code-scanning/codeql/badge.svg)](https://github.com/hniedner/datatables-backend/actions/workflows/github-code-scanning/codeql)
[![OpenSSF Scorecard](https://api.scorecard.dev/projects/github.com/hniedner/datatables-backend/badge)](https://scorecard.dev/viewer/?uri=github.com/hniedner/datatables-backend)
[![OpenSSF Best Practices](https://www.bestpractices.dev/projects/17118/badge)](https://www.bestpractices.dev/projects/17118)
[![codecov](https://codecov.io/gh/hniedner/datatables-backend/graph/badge.svg)](https://codecov.io/gh/hniedner/datatables-backend)
[![Python](https://img.shields.io/python/required-version-toml?tomlFilePath=https://raw.githubusercontent.com/hniedner/datatables-backend/main/pyproject.toml)](https://github.com/hniedner/datatables-backend/blob/main/pyproject.toml)
[![Licence: MIT](https://img.shields.io/github/license/hniedner/datatables-backend)](https://github.com/hniedner/datatables-backend/blob/main/LICENSE)

```sh
pip install "datatables-backend[sqlalchemy-async,fastapi]" aiosqlite uvicorn
```

```python
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated, Any

from fastapi import Depends, FastAPI
from sqlalchemy import Column as SQLColumn, Integer, MetaData, String, Table, insert
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import StaticPool

from datatables_backend import Column
from datatables_backend.fastapi import DataTablesParams
from datatables_backend.sqlalchemy import SQLTable

metadata = MetaData()
users_table = Table(
    'users',
    metadata,
    SQLColumn('id', Integer, primary_key=True),
    SQLColumn('email', String),
    SQLColumn('team', String),
)
engine = create_async_engine('sqlite+aiosqlite://', poolclass=StaticPool)  # in memory: one shared connection

# The table: which columns the page may see, search and sort. Types come from the SQL columns.
users = SQLTable(users_table, [Column('id'), Column('email'), Column('team')])


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncGenerator[None]:
    async with engine.begin() as connection:
        await connection.run_sync(metadata.create_all)
        await connection.execute(
            insert(users_table),
            [
                {'id': 1, 'email': 'ann@example.org', 'team': 'red'},
                {'id': 2, 'email': 'bob@example.org', 'team': 'blue'},
            ],
        )
    yield


async def session() -> AsyncIterator[AsyncSession]:
    async with AsyncSession(engine) as opened:
        yield opened


app = FastAPI(lifespan=lifespan)


@app.post('/users/table')
async def users_table_route(
    params: DataTablesParams, opened: Annotated[AsyncSession, Depends(session)]
) -> dict[str, Any]:
    return (await users.fetch(params, opened)).to_dict()
```

Save it as `app.py` and run `uvicorn app:app`. It serves no page: point a DataTable with `serverSide: true` and
`ajax: { url: '/users/table', type: 'POST' }` at it from a page of the same app (the FastAPI section below shows the
client; set its columns to `id`, `email` and `team`), or try the
[example application](https://github.com/hniedner/datatables-backend/tree/main/examples), whose DataTables 3 page is
pictured here:

![The example page: the Colour filter set to blue, a two-column sort with its order numbers by the arrows, and the paging footer](https://raw.githubusercontent.com/hniedner/datatables-backend/main/docs/images/example-page.jpg)

*The DataTables 3 page of [`examples/`](https://github.com/hniedner/datatables-backend/tree/main/examples), served by
this library on SQLite. The Colour control is set to blue, the table is sorted by Status, then by Size descending, and
the footer counts the 30 matching rows of 120.*

## The same table on OpenSearch

The table and column classes, the declared types and the handle change: an `AsyncSession` on SQL, a client on
OpenSearch. The column names, the safety rules and the route's `fetch` call stay the same.

```python
from datatables_backend.opensearch import IndexColumn, SearchTable

users = SearchTable(
    'users',
    [
        # A string unless declared: declare every date, number and boolean, and a number's kind
        IndexColumn('id', type='number', number='integer'),
        IndexColumn('email', text='text+keyword'),  # the dynamic-mapping default
        IndexColumn('team', text='keyword'),
    ],
    unique_key='id',  # required: an index has no primary key to break ties with
)
client = AsyncOpenSearch(hosts=['http://localhost:9200'])
await users.check_mapping(client)  # optional, once at start-up: raises SchemaError for a column its field does not fit
response = await users.fetch(params, client)
```

`check_mapping` (`check_mapping_sync` for a sync client) reads the field types once and lists every column whose
mapping does not fit, with the declaration that does ([usage][usage-check-mapping]). A user without the privilege
`indices:data/read/field_caps` (the `search` action group lacks it, `read` has it) gets `False` and one warning, and
the table works as before.

An application that serves either backend writes one function over the tables' two Protocols, `SyncTable` and
`AsyncTable`. The handle is positional-only, because each table names it for what it is:

```python
from typing import Any

from datatables_backend import AsyncTable, DTParams


async def answer[H, S](table: AsyncTable[H, S], params: DTParams, handle: H, /) -> dict[str, Any]:
    return (await table.fetch(params, handle)).to_dict()
```

**The unique key.** `unique_key` names a declared column (a tuple of names for a key of several) whose values are
unique for every document; OpenSearch needs it, since an index has no primary key to break ties with, and on SQL it
replaces the primary key. Its rules, the document `_id` and paging past the window are in [the OpenSearch
rules][rules-opensearch].

## Safety

The declaration limits the columns a client reaches, not the rows: to limit rows, set `base_filter` on the table, or
pass `scope` to `fetch` for one user ([usage][usage-scope]). The rules below are stated in [docs/rules.md][rules] and
[the PRD][prd].

- A client can search, sort or filter only the columns you declared. A filter on another name is refused as
  `invalid_filter`, and so is an order on one, unless the request marks that column unorderable or gives it no
  name: then the order is skipped. The global search leaves such a column out.
- A bad filter, date, number or page is answered with a stable error code (`invalid_filter`, `invalid_date`,
  `invalid_number`, `page_out_of_range`; [all eight][rules-errors]), not with a failed query. The FastAPI adapter sends
  it as HTTP 200. It is found before the page is queried: on OpenSearch a page beyond the result window, and on
  every backend a request for all rows, runs the counts first, one or two.
- The page length has a ceiling of 1000 rows by default (`MAX_PAGE_LENGTH`). A request for more is refused:
  `parse_request` raises `MalformedRequestError`, and the FastAPI dependency `DataTablesParams` answers 422.
  `parse_request` takes another limit as `max_length`, and `datatables_request_parser(max_length=...)` returns a FastAPI
  dependency with another ([page length][usage-length]). All rows
  (`length` -1, which DataTables sends with paging off and for an "All" menu entry) are answered when at most that
  many match, and otherwise refused with `page_out_of_range`, never cut short: turn paging on, or raise `max_length`.
- The library sets no timeout, and with FastAPI on uvicorn a client that leaves does not stop its query. Bound a slow
  query with a timeout on the database or the OpenSearch client ([slow queries and timeouts][usage-timeouts]).
- The library's own error messages and log lines never contain a search value or a name the client sent; a name is
  logged only when you declared it. A SQL error that passes through lists the bound values, unless the engine is made
  with `hide_parameters=True` (`create_engine` or `create_async_engine`); a message the database or OpenSearch writes
  itself can still quote a value.
- Values reach SQL as bound parameters, and OpenSearch as the values of structured queries, never as query text. A
  pattern built from a value has its special characters escaped, and its limits are in section 5 of [the PRD][prd].

## Install options

| Extra | Adds | For |
|---|---|---|
| `sqlalchemy` | SQLAlchemy 2 | SQL, sync |
| `sqlalchemy-async` | SQLAlchemy 2 and greenlet (install your async driver too, e.g. aiosqlite or asyncpg) | SQL, async |
| `opensearch` | `opensearch-py` | OpenSearch, sync |
| `opensearch-async` | `opensearch-py` and aiohttp | OpenSearch, async |
| `fastapi` | FastAPI and python-multipart | the FastAPI dependency |

Import from `datatables_backend` and from its `sqlalchemy`, `opensearch` and `fastapi` modules; any other module is
internal.

## SQL options

```python
from datatables_backend import Column, parse_request
from datatables_backend.sqlalchemy import SQLTable

users = SQLTable(
    users_table,  # a Table, join or subquery
    [Column('id'), Column('email', field='email_address'), Column('joined')],
    base_filter=users_table.c.active.is_(True),  # rows the table shows at all
)

params = parse_request(request_json)  # or the flat form/query parameters
async with AsyncSession(engine) as session:
    response = await users.fetch(params, session)  # fetch_sync() for a Session or Connection
return response.to_dict()
```

A filter that differs per user goes to `fetch(params, session, scope=...)`, not to the table (`SearchTable.fetch` takes
the same keyword).

## FastAPI

```python
from datatables_backend.fastapi import DATATABLES_OPENAPI_REQUEST, DATATABLES_OPENAPI_RESPONSES, DataTablesParams


@app.post('/users/table', responses=DATATABLES_OPENAPI_RESPONSES, openapi_extra=DATATABLES_OPENAPI_REQUEST)
async def users_table_route(params: DataTablesParams, session: SessionDep) -> dict[str, Any]:
    return (await users.fetch(params, session)).to_dict()
```

The two OpenAPI arguments are optional: they put the request, the answer and the 422 into the app's OpenAPI document,
which shows neither otherwise ([what they describe][usage-openapi]).

On the page, DataTables' default POST (a form) is read as it comes. Reading a form needs `python-multipart`, which the
`fastapi` extra installs; with FastAPI installed on its own, a form POST fails with a 500 while a GET or a JSON body
works. The client sets neither `data` nor `contentType`:

```js
DataTable.ext.errMode = (settings, techNote, message) => console.warn(message); // no alert(); the page shows the error

const table = new DataTable('#users', {
  serverSide: true,
  processing: true,
  ajax: { url: '/users/table', type: 'POST' },
  columns: [{ data: 'id' }, { data: 'email' }, { data: 'joined' }],
});

table.on('xhr', (e, settings, json) => {
  // json is null after an HTTP error (a 422 or 500): DataTables fires `xhr` with no JSON
  document.querySelector('#users-error').textContent = json?.error ?? ''; // json.errorCode is the stable code
  // After a failed request DataTables leaves "Processing..." showing until a later request succeeds
  if (!json) table.table().container().querySelector('.dt-processing').style.display = 'none';
});
```

A user's mistake comes back as HTTP 200 with `error` and `errorCode` in the answer. DataTables shows an `error` in a
browser `alert()` unless `DataTable.ext.errMode` says otherwise, and `errMode: 'none'` would also hide its own
configuration warnings. The example logs them instead. `#users-error` is an element of yours.

What was checked, in DataTables 3.1.5 and 3.1.6: the source of both (the default `errMode` is `'alert'`, and a failed
request fires `xhr` with a null `json`: `js/dataTables.js` line 5582 in 3.1.5, 5587 in 3.1.6), and the requests each
sends, in jsdom ([decision 007][decision-007]: both, with ColumnControl 2.1.3;
[the example](https://github.com/hniedner/datatables-backend/tree/main/examples)'s pages: 3.1.6, and 2.3.8 with
ColumnControl 1.2.1, which send the same requests).

The indicator line works around DataTables itself. A server-side draw sets `doingDraw` and returns to wait for the
answer, and only a drawn answer clears it; while it is set, `processingDisplay(settings, false)` returns early. So after
a failed request both DataTables' own call to hide the indicator and `processing(false)` do nothing (`js/dataTables.js`
in 3.1.6, lines 6386, 6401, 5596 and 3696; in 2.3.8 the flag is `bDrawing`, lines 3462, 3482, 4260 and 5061). Run in
jsdom on both: without the line, the indicator stays until a later request succeeds; with it, it hides at once and shows
again on the next request. Reported upstream as
[DataTables/DataTablesSrc#417](https://github.com/DataTables/DataTablesSrc/issues/417).

ColumnControl's text, number, date and list filters are answered; a date is compared by whole day, and a date comparison
whose `mask` leaves out the year, month or day is refused with a message that says so. They work with DataTables'
default POST and with `submitAs: 'json'`, and not with an `ajax.data` that returns a string: ColumnControl adds its
filters after `ajax.data` has run, so they would never leave the browser. Under server-side processing a list shows the
options you give it as static `options` on the control:

```js
columns: [
  {
    data: 'status',
    columnControl: [[{
      extend: 'searchList',
      options: [{ label: 'Open', value: 'open' }, { label: 'Closed', value: 'closed' }],
    }]],
  },
],
```

A value is text or a whole number. A list with static `options` shows them and ignores options in the answer
([decision 007][decision-007]). A list without them shows the one every answer carries for a column declared
`Column('status', options=True)`: `columnControl: {<column>: [{label, value}]}`, its values under the base filter and
the scope, keyed by the column's `name`, else its `data` ([the details][usage-columncontrol]). SearchBuilder gets the
same lists as selects when the table is built with `searchbuilder_options=True`.

SearchPanes is answered in its default mode: a selection finds the rows that hold the selected values, and a column
declared `Column('status', options=True)` sends its pane the list of its values with their counts, read under the
table's base filter and the request's scope, whole or not at all (`max_options`, default 1000). The label of each entry
is HTML-escaped, since SearchPanes writes it into the page as HTML. `cascadePanes` and `viewTotal` are answered too: each
entry's `count` is then its rows under the whole request, as SearchPanes counts them itself.
SearchPanes asks for the lists on every draw, and each list reads every row of its column, so a large table is given an
`options_cache=OptionsCache(...)`, which keeps each list for a TTL.
Set `searchPanes: { show: true }` on those columns so that SearchPanes never hides their panes
([the recipe][usage-searchpanes]).

Options (`TotalCache` or a total store of your own, `OptionsCache`, `RowHooks`, page limits, `scope=` on `fetch` for a
per-user filter) and patterns (an answer for a failure that is not the user's, the library's log in structlog):
[docs/usage.md][usage].

A runnable example, FastAPI on SQLite with a page each for DataTables 3 and DataTables 2 with ColumnControl, with
SearchPanes and with SearchBuilder, a route per extension, is in
[`examples/`](https://github.com/hniedner/datatables-backend/tree/main/examples); it is not part of the package.
To run it, clone the repository and, from its root:

```sh
uv sync
uv run --with uvicorn uvicorn example_app:app --app-dir examples
```

Then open <http://127.0.0.1:8000/> and follow a link to a page; the pages load DataTables from a CDN.
[`examples/README.md`](https://github.com/hniedner/datatables-backend/blob/main/examples/README.md) lists its files
and a hand check for each page.

## Scope, status and alternatives

The library is read-only and framework-agnostic: FastAPI has an adapter, and a route in any other framework calls
`parse_request` and `fetch` itself ([a route without FastAPI][usage-no-fastapi]).

Other backends are not a supported extension point: a backend outside this repository would have to import the plan's
nodes (`datatables_backend._plan`), which are private and may change in any release.

> Status: 1.0.0, stable (PyPI classifier "Development Status :: 5 - Production/Stable"). Releases follow semantic
> versioning: a patch release (1.x.y) only fixes, a minor release (1.x.0) may add features and never breaks, and a
> major release may break the Python API and lists each such change in [CHANGELOG.md][changelog], so an application
> can pin `~=1.0` to take every feature and fix and no break. A minor release may raise the minimum version of Python or
> of a dependency, and its notes say so. The same holds on the wire: a minor release may answer a request that an
> earlier one refused; what an accepted request means, the shape of the answer and the set of error codes change only
> in a major release whose notes say so. Two exceptions, each stated in the notes of the release that makes it: a patch
> or minor release may refuse a request to close a security hole; and it may correct an answer that was wrong, or
> refuse a number that the database or the library cannot represent, since such an answer was never promised.
> See [docs/PRD.md][prd] for the scope and design.

If you need a SQL backend with editing (DataTables Editor), use SpryMedia's own
[`datatables_server`](https://pypi.org/project/datatables-server/). This library adds:

- async SQLAlchemy;
- a search-engine backend;
- the same server-declared columns and safety rules on every source.

datatables-backend is not affiliated with or endorsed by DataTables or SpryMedia.

## Tested with

CI runs the tests on Python 3.12 to 3.15 and on SQLite (sync, and async with aiosqlite); PostgreSQL 18 (psycopg 3, sync
and async; psycopg2 with asyncpg); MySQL 8.4 (pymysql, aiomysql; also mysqlclient 2.3, sync only); MariaDB 12.3
(pymysql, aiomysql); SQL Server 2022 (pyodbc, aioodbc, ODBC Driver 18); and OpenSearch 3.10.0 and 2.19.7. It also runs
the oldest supported releases: SQLAlchemy 2.0.31, Pydantic 2.10, opensearch-py 2.6 and FastAPI 0.133.

On the client side it is tested against DataTables 3.1.6 (with ColumnControl 2.1.3, Select 4.1.1 and SearchPanes 3.0.1,
DateTime 2.2.0 and SearchBuilder 2.1.1) and DataTables 2.3.8 (with jQuery 4.1.0 and ColumnControl 1.2.1, Select 3.1.3
and SearchPanes 2.3.5, DateTime 1.6.3 and SearchBuilder 1.8.4), through the requests each page of the example sends,
captured in jsdom; DataTables 1.10 and later send the same protocol, but 1.x is not tested. The current major and the
one before it are tested, and a major leaves once SpryMedia stops releasing it. Which parts of DataTables and its
extensions the server answers, refuses or leaves to the app is in [docs/datatables-coverage.md][coverage].

## What the server decides

The library does not change how a database compares values. Each rule below is stated in full in
[docs/rules.md][rules], and what each engine does on its own in [docs/databases.md][databases].

- [Columns and ordering][rules-columns]: only declared columns are used, the server decides what sorts, NULL is
  lowest, and a descending order is the exact reverse (one exception below).
- [Types and matching][rules-types]: the declared type builds the filter, a date is matched by day, a day and a number
  have one spelling, and text matches in any case.
- [Errors][rules-errors]: a user's mistake comes back as a response with one of eight stable codes (the list is
  closed) and a text that says how to fix it; any other failure raises.
- [Requests][rules-requests]: bounded in length, lists, tree depth and conditions; a request the library cannot read
  raises `MalformedRequestError`, answered 422 by the FastAPI dependency.
- [OpenSearch][rules-opensearch] and [SQL][rules-sql]: the unique key, the document id, last pages, analysed text.

**Exceptions to "no surprise", each with its reason in the rules:**

- On OpenSearch, an order on a field of several values: descending is not the exact reverse of ascending.
- An OpenSearch column declared `text='text'` has no whole string to sort by, so it is unorderable.
- On PostgreSQL a column that can hold NULL needs its index declared `NULLS FIRST` to serve a sort.
- A column that carries a time zone is matched by its UTC day; SQLite and MySQL `DATETIME` store no offset.
- SQLite, and OpenSearch before 3.1, fold ASCII letters only.
- A SQL column with a type of its own, or none, is compared as sent, not folded.
- On OpenSearch a page in the middle of more than `max_result_window` rows is refused (`page_out_of_range`), where the
  first and last pages work and SQL serves every page ([paging past the window][rules-opensearch]).
- An OpenSearch column of analysed text only answers the word search, `contains`, `null`, `!null` and empty lists,
  where SQL answers every condition ([the rule][rules-opensearch]).
- OpenSearch's global search skips number and date columns, and every backend's skips boolean columns
  ([the rule][rules-types]).
- On OpenSearch a stored `""` is not empty, where on SQL it is ([the rule][rules-opensearch]).
- On OpenSearch a searchable number column declares its field's kind,
  `IndexColumn('pages', type='number', number='integer')`, or the table raises `SchemaError`: a number outside the
  range its mapping holds is then answered with `invalid_number` (a `scaled_float` clamps unless its
  `scaling_factor` is declared too), and fails the request when
  the declared kind is wider than the field's, such as `double` over an `integer` field, which `check_mapping` finds
  ([the entry][db-number-range]).
- On OpenSearch a `float` or `half_float` field compares the value it stores: a tiny positive number too small for its
  format, such as `1e-50` on `float`, is stored as 0, so `=` with it also finds rows holding zero, and a row whose
  source shows it is found by `= 0`. Map such a field as `double` to keep the numbers apart
  ([the entry][db-float-rounding]).

[prd]: https://github.com/hniedner/datatables-backend/blob/main/docs/PRD.md
[changelog]: https://github.com/hniedner/datatables-backend/blob/main/CHANGELOG.md
[db-number-range]: https://github.com/hniedner/datatables-backend/blob/main/docs/databases.md#a-number-outside-the-range-of-a-wrongly-declared-field-fails-the-request
[db-float-rounding]: https://github.com/hniedner/datatables-backend/blob/main/docs/databases.md#a-double-float-or-half_float-field-keeps--00-apart-from-00-float-and-half_float-round-a-tiny-number
[decision-007]: https://github.com/hniedner/datatables-backend/blob/main/docs/decisions/007-columncontrol-wire-form.md#the-lists-options-under-server-side-processing-167
[usage-searchpanes]: https://github.com/hniedner/datatables-backend/blob/main/docs/usage.md#searchpanes
[usage-columncontrol]: https://github.com/hniedner/datatables-backend/blob/main/docs/usage.md#columncontrol-list-options-from-the-data
[usage-check-mapping]: https://github.com/hniedner/datatables-backend/blob/main/docs/usage.md#check-the-declaration-against-the-mapping
[usage]: https://github.com/hniedner/datatables-backend/blob/main/docs/usage.md
[usage-openapi]: https://github.com/hniedner/datatables-backend/blob/main/docs/usage.md#the-routes-openapi-document
[usage-scope]: https://github.com/hniedner/datatables-backend/blob/main/docs/usage.md#a-filter-per-user-pass-it-to-fetch
[usage-length]: https://github.com/hniedner/datatables-backend/blob/main/docs/usage.md#page-length
[usage-timeouts]: https://github.com/hniedner/datatables-backend/blob/main/docs/usage.md#slow-queries-and-timeouts
[usage-no-fastapi]: https://github.com/hniedner/datatables-backend/blob/main/docs/usage.md#a-route-without-fastapi
[rules]: https://github.com/hniedner/datatables-backend/blob/main/docs/rules.md
[databases]: https://github.com/hniedner/datatables-backend/blob/main/docs/databases.md
[coverage]: https://github.com/hniedner/datatables-backend/blob/main/docs/datatables-coverage.md
[rules-columns]: https://github.com/hniedner/datatables-backend/blob/main/docs/rules.md#columns-and-ordering
[rules-types]: https://github.com/hniedner/datatables-backend/blob/main/docs/rules.md#types-and-matching
[rules-errors]: https://github.com/hniedner/datatables-backend/blob/main/docs/rules.md#errors
[rules-requests]: https://github.com/hniedner/datatables-backend/blob/main/docs/rules.md#requests
[rules-opensearch]: https://github.com/hniedner/datatables-backend/blob/main/docs/rules.md#opensearch
[rules-sql]: https://github.com/hniedner/datatables-backend/blob/main/docs/rules.md#sql

## Development

```sh
uv sync
uv run pytest
uv run ruff check . && uv run basedpyright
```

[CONTRIBUTING.md](https://github.com/hniedner/datatables-backend/blob/main/CONTRIBUTING.md) says how to report a
problem, what a pull request needs and how commit headers are written.

## How it is built

Every change to this project, from the first commit on, was made with Claude Code (Anthropic's Claude models) and
reviewed by the maintainer, who answers for all of it. Each commit made with Claude after this section was added names
it in a `Co-Authored-By` line; before, only some did, so the commit log understates its part.

Licence: MIT ([LICENSE](https://github.com/hniedner/datatables-backend/blob/main/LICENSE)).
