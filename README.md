# datatables-backend

Read-only server-side processing for [DataTables](https://datatables.net) in Python, answered from SQLAlchemy (sync or
async), OpenSearch, Elasticsearch or MongoDB, with a FastAPI dependency included. You declare the columns a table shows; the library turns each
request from the page into one checked query and returns the answer DataTables expects.

[![PyPI](https://img.shields.io/pypi/v/datatables-backend)](https://pypi.org/project/datatables-backend/)
[![CI](https://github.com/hniedner/datatables-backend/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/hniedner/datatables-backend/actions/workflows/ci.yml)
[![CodeQL](https://github.com/hniedner/datatables-backend/actions/workflows/github-code-scanning/codeql/badge.svg)](https://github.com/hniedner/datatables-backend/actions/workflows/github-code-scanning/codeql)
[![OpenSSF Scorecard](https://api.scorecard.dev/projects/github.com/hniedner/datatables-backend/badge)](https://scorecard.dev/viewer/?uri=github.com/hniedner/datatables-backend)
[![OpenSSF Best Practices](https://www.bestpractices.dev/projects/17118/badge)](https://www.bestpractices.dev/projects/17118)
[![codecov](https://codecov.io/gh/hniedner/datatables-backend/graph/badge.svg)](https://codecov.io/gh/hniedner/datatables-backend)
[![Python](https://img.shields.io/python/required-version-toml?tomlFilePath=https://raw.githubusercontent.com/hniedner/datatables-backend/main/pyproject.toml)](https://github.com/hniedner/datatables-backend/blob/main/pyproject.toml)
[![Licence: MIT](https://img.shields.io/github/license/hniedner/datatables-backend)](https://github.com/hniedner/datatables-backend/blob/main/LICENSE)

## Features

- **The whole request DataTables sends:** paging, multi-column sorting, the global and column searches, SearchBuilder,
  SearchPanes (with `cascadePanes` and `viewTotal`) and ColumnControl's filters and lists
  ([what is covered][coverage]).
- **SQL, OpenSearch, Elasticsearch and MongoDB with one declaration:** SQLAlchemy 2, sync or async, on PostgreSQL,
  MySQL, MariaDB, SQL Server, Oracle, DuckDB (sync only) and SQLite; OpenSearch 2.19 and 3; Elasticsearch 8.19 and 9
  (CI runs 9.5.7); and MongoDB 8.0 and 9.0 through PyMongo, sync or async ([usage][usage-mongodb]). The column names,
  the rules and the `fetch` call are the same on each.
- **Secure by default:** a client reaches only the columns you declare, a value never becomes query text, and a page
  has a ceiling ([Safety](#safety)).
- **A user's mistake is an answer, not a crash:** a bad date, number or filter comes back with one of eight stable
  error codes and a message that says how to fix it.
- **Any framework:** a FastAPI dependency is included; a route in any other framework calls `parse_request` and
  `fetch`.
- **Typed:** Pydantic models for the request and the answer, and type hints throughout (`py.typed`).

## Frontends

Any client that sends DataTables' server-side request, the protocol of DataTables 1.10 and later, is answered:

| Frontend | Status |
|---|---|
| [DataTables](https://datatables.net) 3 (without jQuery) and 2 (with jQuery), and its ColumnControl, SearchBuilder and SearchPanes extensions | Tested: the requests the example's pages send ([Tested with](#tested-with)) |
| [SvelteDT](https://github.com/hniedner/sveltedt), a data table for Svelte 5 (npm [`@coding_doc/sveltedt`](https://www.npmjs.com/package/@coding_doc/sveltedt), before its 1.0) | Tested: the requests its connection helper sends, in each of its forms |
| DataTables' components for [React](https://datatables.net/manual/components/react) and [Vue](https://github.com/DataTables/Vue), and [angular-datatables](https://github.com/l-lin/angular-datatables) | Each runs DataTables itself, so it sends the same request; not tested on its own |

## Install

```sh
pip install "datatables-backend[sqlalchemy-async,fastapi]"
```

Pick the extras for your stack:

| Extra | Adds | For |
|---|---|---|
| `sqlalchemy` | SQLAlchemy 2 | SQL, sync |
| `sqlalchemy-async` | SQLAlchemy 2 and greenlet (install your async driver too, e.g. aiosqlite or asyncpg) | SQL, async |
| `opensearch` | `opensearch-py` | OpenSearch, sync |
| `opensearch-async` | `opensearch-py` and aiohttp | OpenSearch, async |
| `elasticsearch` | `elasticsearch-py` (add `elasticsearch<9` for an 8.x server) | Elasticsearch, sync |
| `elasticsearch-async` | `elasticsearch-py` and aiohttp (add `elasticsearch[async]<9` for an 8.x server) | Elasticsearch, async |
| `mongodb` | PyMongo, whose sync and async clients both come with it | MongoDB, sync and async |
| `django` | Django and SQLAlchemy, which only writes the SQL: every statement runs on Django's connection | `DjangoTable`, a Django QuerySet through Django's own connection |
| `fastapi` | FastAPI and python-multipart | the FastAPI dependency |

Import from `datatables_backend` and from its `sqlalchemy`, `opensearch`, `elasticsearch`, `mongodb`, `django` and
`fastapi` modules; any other module is internal. `elasticsearch` offers the `opensearch` module's names: one backend answers both servers
([what differs][databases-elasticsearch]).

## Quickstart

A FastAPI route that answers a DataTable from a SQL table:

```python
from typing import Any

from fastapi import FastAPI

from datatables_backend import Column
from datatables_backend.fastapi import DataTablesParams
from datatables_backend.sqlalchemy import SQLTable

# The columns the page may see, search and sort. Their types come from the SQL columns.
users = SQLTable(users_table, [Column('id'), Column('email'), Column('team')])

app = FastAPI()


@app.post('/users/table')
async def users_table_route(params: DataTablesParams, session: SessionDep) -> dict[str, Any]:
    return (await users.fetch(params, session)).to_dict()
```

`users_table` is your SQLAlchemy `Table` (a join or a subquery works too), and `SessionDep` is your dependency that
yields an `AsyncSession`; `fetch_sync` takes a `Session` or a `Connection`. On the page, point a DataTable at the
route:

```js
new DataTable('#users', {
  serverSide: true,
  ajax: { url: '/users/table', type: 'POST' },
  columns: [{ data: 'id' }, { data: 'email' }, { data: 'team' }],
});
```

The client needs nothing more: DataTables' default POST (a form) and `submitAs: 'json'` are both read. A user's mistake
comes back as HTTP 200 with `error` and `errorCode`, which DataTables shows in a browser `alert()` unless the page sets
`DataTable.ext.errMode` ([show it on the page][usage-errors]).

To see it working, run the [example application](https://github.com/hniedner/datatables-backend/tree/main/examples):
FastAPI on SQLite, with a page each for DataTables 3 and 2 with ColumnControl, SearchPanes and SearchBuilder. From a
clone of this repository:

```sh
uv sync
uv run --with uvicorn uvicorn example_app:app --app-dir examples
```

Then open <http://127.0.0.1:8000/>; the pages load DataTables from a CDN.

![The example page: the Colour filter set to blue, a two-column sort with its order numbers by the arrows, and the paging footer](https://raw.githubusercontent.com/hniedner/datatables-backend/main/docs/images/example-page.jpg)

*The example's DataTables 3 page: the Colour control is set to blue, the table is sorted by Status, then by Size
descending, and the footer counts the 30 matching rows of 120.*

## The same table on OpenSearch

The table and column classes, the declared types and the handle change; the column names, the rules and the `fetch`
call stay the same.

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
mapping does not fit, with the declaration that does. A user without the privilege `indices:data/read/field_caps` (the
`search` action group lacks it, `read` has it; on Elasticsearch the index privilege `view_index_metadata` or `read`)
gets `False` and one warning, and the table works as before
([usage][usage-check-mapping]). The unique key's rules, the document `_id` and paging past the result window are in
[the OpenSearch rules][rules-opensearch].

## Without FastAPI, and more options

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

`parse_request` reads the request in any framework ([a route without FastAPI][usage-no-fastapi]). A filter that differs
per user goes to `fetch(params, session, scope=...)`, not to the table. [docs/usage.md][usage] covers the other options
and patterns: a cache for the total and for the option lists, row hooks, page limits, SearchPanes, the option lists of
ColumnControl and SearchBuilder, one function for both backends, the route's OpenAPI document, logging and timeouts.

## Safety

The declaration limits the columns a client reaches, not the rows: to limit rows, set `base_filter` on the table, or
pass `scope` to `fetch` for one user ([usage][usage-scope]).

- A client can search, sort or filter only the columns you declared; another name is refused as `invalid_filter`
  ([the rule][rules-columns]).
- Values reach SQL as bound parameters, and OpenSearch as the values of structured queries, never as query text. A
  pattern built from a value has its special characters escaped; its limits are in section 5 of [the PRD][prd].
- A user's mistake is found before the page is queried and answered with a stable error code, which the FastAPI
  dependency sends as HTTP 200 ([errors][rules-errors]).
- A page holds at most 1,000 rows by default, and a longer one is refused; `max_length` sets another limit
  ([page length][usage-length]). A request for all rows is answered when at most that many match, never cut short.
- The library's own messages and log lines never contain a search value or a name the client sent. A SQL error that
  passes through lists its bound values unless the engine is made with `hide_parameters=True`, and a message the
  database or OpenSearch writes itself can still quote a value.
- The library sets no timeout: bound a slow query on the database or the OpenSearch client
  ([slow queries and timeouts][usage-timeouts]).

## Documentation

The README and the six guides below are also a searchable site, built from the latest release:
<https://hniedner.github.io/datatables-backend/>.

- [docs/usage.md][usage]: options and patterns.
- [docs/rules.md][rules]: what the server decides, rule by rule: columns and ordering, types and matching, errors,
  requests, OpenSearch and SQL.
- [docs/databases.md][databases]: what each engine does on its own.
- [docs/datatables-coverage.md][coverage]: which parts of DataTables and its extensions the server answers, refuses or
  leaves to the app.
- [docs/flask.md][flask] and [docs/django.md][django]: a whole route in Flask, and in Django from a model's QuerySet.
- [CHANGELOG.md][changelog], and [docs/PRD.md][prd] for the scope and the requirements.

## What the server decides

The library does not change how a database compares values. The declared type builds the filter, a date is matched by
day, text matches in any case, NULL is lowest and a descending order is the exact reverse. A user's mistake comes back
with one of eight error codes ([the list][rules-errors]). The list is closed: from 1.0.0 a code is added only in a major
release, whose notes say so, and a client that reads a code it does not know treats it as a refusal of the request and
shows `error`. Any other failure raises.

**Exceptions to "no surprise"**, each with its reason in [the rules][rules]:

- On OpenSearch, an order on a field of several values: descending is not the exact reverse of ascending.
- An OpenSearch column declared `text='text'` has no whole string to sort by, so it is unorderable.
- On PostgreSQL a column that can hold NULL needs its index declared `NULLS FIRST` to serve a sort.
- A column that carries a time zone is matched by its UTC day; SQLite and MySQL `DATETIME` store no offset.
- SQLite, OpenSearch before 3.1 and Elasticsearch 8.19 fold ASCII letters only; MongoDB folds one letter at a time,
  the Kelvin sign to `k` included ([the entries][databases-mongodb]).
- DuckDB has no async driver, so only `fetch_sync` runs on it, and a number wider than DuckDB compares with a
  `Numeric` column is refused (`invalid_number`) where DuckDB would fail the query. duckdb-engine reads and writes a
  `Numeric` through a float unless the engine sets `supports_native_decimal` ([the entries][databases]).
- Oracle stores an empty string as NULL, so "empty" is NULL alone there, and a number an Oracle `NUMBER` cannot hold
  is refused (`invalid_number`) where its driver would fail the query. python-oracledb writes an aware datetime's wall
  time in the session's zone, so an app writes UTC under a UTC session ([the entries][databases]).
- A SQL column with a type of its own, or none, is compared as sent, not folded.
- On OpenSearch a page in the middle of more than `max_result_window` rows is refused (`page_out_of_range`), where the
  first and last pages work and SQL serves every page ([paging past the window][rules-opensearch]).
- An OpenSearch column of analysed text only answers the word search, `contains`, `null`, `!null` and empty lists,
  where SQL answers every condition ([the rule][rules-opensearch]).
- OpenSearch's global search skips number and date columns, and every backend's skips boolean columns
  ([the rule][rules-types]).
- On MongoDB a field that holds an array is not supported unless its column is declared `many=True`, which matches any
  element, shows a list and is not sorted by; undeclared, a filter matches its elements one by one, a list leaves the
  document out and an empty array sorts before a missing value ([the entries][databases-mongodb]).
- On OpenSearch a stored `""` is not empty, where on SQL it is ([the rule][rules-opensearch]).
- On OpenSearch a searchable number column declares its field's kind,
  `IndexColumn('pages', type='number', number='integer')`, or the table raises `SchemaError`: a number outside the
  range its mapping holds is then answered with `invalid_number` (a `scaled_float` clamps unless its `scaling_factor`
  is declared too), and fails the request when the declared kind is wider than the field's, such as `double` over an
  `integer` field, which `check_mapping` finds ([the entry][db-number-range]).
- On OpenSearch a `float` or `half_float` field compares the value it stores: a tiny positive number too small for its
  format, such as `1e-50` on `float`, is stored as 0, so `=` with it also finds rows holding zero, and a row whose
  source shows it is found by `= 0`. Map such a field as `double` to keep the numbers apart
  ([the entry][db-float-rounding]).

## Tested with

| | Versions CI runs |
|---|---|
| Python | 3.12 to 3.15 |
| Backends | See [the table below](#backends) |
| Oldest supported | SQLAlchemy 2.0.31, Pydantic 2.10, opensearch-py 2.6, elasticsearch-py 8.19, PyMongo 4.13, Django 5.2, FastAPI 0.133 |
| DataTables 3.1.6 | ColumnControl 2.1.3, Select 4.1.1, SearchPanes 3.0.1, DateTime 2.2.0, SearchBuilder 2.1.1 |
| DataTables 2.3.8 | jQuery 4.1.0, ColumnControl 1.2.1, Select 3.1.3, SearchPanes 2.3.5, DateTime 1.6.3, SearchBuilder 1.8.4 |
| SvelteDT | The 14 requests of its connection helper's contract, each as a bracketed form, a dotted form and JSON, on SQLite and OpenSearch |

The DataTables versions are tested through the requests each page of the example sends, captured in jsdom. DataTables
1.10 and later send the same protocol, but 1.x is not tested. The current major and the one before it are tested, and a
major leaves once SpryMedia stops releasing it.

## Backends

Each database or search server, with the drivers the library knows, has one of three statuses:

- **supported:** CI runs the whole suite on it at every change, on the versions shown. Another version of it is not
  warned about.
- **untested:** it may work. Where the library writes SQL for one engine, this one gets the generic form, which it may
  answer differently, and the first answer through it in a process logs one WARNING, `datatables_untested_backend`
  ([the event][usage-untested]). A SQLAlchemy dialect or driver the table does not list is untested.
- **unsupported:** it cannot work, for the reason given.

<!-- The backend table: written by scripts/backends_table.py from datatables_backend/_backends.py -->
| Backend | Drivers | Versions CI runs | Status | Note |
|---|---|---|---|---|
| SQLite | sqlite3, aiosqlite | the one Python ships | supported |  |
| PostgreSQL | psycopg 3 (sync and async), psycopg2, asyncpg | 18 | supported |  |
| MySQL | pymysql, aiomysql, mysqlclient 2.3 (sync only) | 8.4 | supported |  |
| MariaDB | pymysql, aiomysql | 12.3 | supported |  |
| SQL Server | pyodbc (ODBC Driver 18), aioodbc (ODBC Driver 18) | 2025 and 2022 | supported |  |
| Oracle Database | python-oracledb (sync and async) | 23.26.4 | supported |  |
| OpenSearch | opensearch-py (sync and async) | 3.10.0 and 2.19.7 | supported |  |
| Elasticsearch | elasticsearch-py (sync and async) | 9.5.7 and 8.19.26 | supported | An 8.x server needs elasticsearch-py 8.19 (`elasticsearch<9`); client 9 refuses it. |
| MongoDB | pymongo (sync and async) | 9.0.9 and 8.0.40 | supported |  |
| DuckDB | duckdb-engine (sync only) | 2.0.1 | supported |  |
| DuckDB | async (none exists) | - | unsupported | DuckDB has no async driver; SQLAlchemy's `create_async_engine` refuses it (`InvalidRequestError`). |
| Django on SQLite | Django's SQLite backend | Django 6.1 and Django 5.2 | supported |  |
| Django on PostgreSQL | Django's PostgreSQL backend on psycopg 3 (PostgreSQL 18) | Django 6.1 and Django 5.2 | supported |  |
| Django on PostgreSQL | Django's PostgreSQL backend on psycopg2 | - | unsupported | Refused (`SchemaError`) at the first fetch: install psycopg 3, which Django then uses. |
| Django on another database | Django's MySQL, MariaDB and Oracle backends, and third-party ones | - | unsupported | Refused (`SchemaError`) at the first fetch: answer them with `SQLTable` over SQLAlchemy. |
<!-- End of the backend table -->

## Status and versioning

> Status: 1.1.0, stable (PyPI classifier "Development Status :: 5 - Production/Stable"). Releases follow semantic
> versioning: a patch release (1.x.y) only fixes, a minor release (1.x.0) may add features and never breaks, and a major
> release may break the Python API and lists each such change in [CHANGELOG.md][changelog], so an application can pin
> `~=1.0` to take every feature and fix and no break. A minor release may raise the minimum version of Python or of a
> dependency, and its notes say so. The same holds on the wire: a minor release may answer a request that an earlier one
> refused; what an accepted request means, the shape of the answer (the 422 and 400 bodies included) and the set of
> error codes change only in a major release whose notes say so. So do the names of the OpenAPI document's components
> (such as `DataTablesMalformedRequest`) and the log event names ([usage][usage]). Adding a key to an answer or to the
> 422 or 400 body is not a change of shape: a minor release may add one, and its notes name it; a key is removed,
> renamed or given another type only in a major release. Two exceptions, each stated in the notes of the release that
> makes it: a patch or minor release may refuse a request to close a security hole; and it may correct an answer that
> was wrong, or refuse a number that the database or the library cannot represent, since such an answer was never
> promised. Where the documentation says a case is not supported, its answer is not promised, and a minor release may
> define it; its notes say so.

Other backends are not a supported extension point: a backend outside this repository would have to import the plan's
nodes (`datatables_backend._plan`), which are private and may change in any release.

## Alternatives

If you need a SQL backend with editing (DataTables Editor), use SpryMedia's own
[`datatables_server`](https://pypi.org/project/datatables-server/). This library adds async SQLAlchemy, a search-engine
backend, and the same server-declared columns and safety rules on every source.
[docs/comparison.md](https://github.com/hniedner/datatables-backend/blob/main/docs/comparison.md) sets it beside the
other Python servers for DataTables, row by row.

datatables-backend is not affiliated with or endorsed by DataTables or SpryMedia.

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

What stands between a change and a release can be checked in the repository. The tests send their requests through the
public API, on the databases and the OpenSearch versions [Tested with](#tested-with) lists, and replay the requests
DataTables itself sent from the example pages, captured in jsdom for each tested major ([examples/][examples]). The type
checker (basedpyright in its `standard` mode, with further rules turned on), Ruff and the pre-commit hooks fail the
build ([ci.yml][ci]). A release is published to PyPI from CI by trusted publishing, only after CI passes on the tagged
commit and the maintainer approves the deployment ([release.yml][release]).

Licence: MIT ([LICENSE](https://github.com/hniedner/datatables-backend/blob/main/LICENSE)).

[prd]: https://github.com/hniedner/datatables-backend/blob/main/docs/PRD.md
[changelog]: https://github.com/hniedner/datatables-backend/blob/main/CHANGELOG.md
[db-number-range]: https://github.com/hniedner/datatables-backend/blob/main/docs/databases.md#a-number-outside-the-range-of-a-wrongly-declared-field-fails-the-request
[db-float-rounding]: https://github.com/hniedner/datatables-backend/blob/main/docs/databases.md#a-double-float-or-half_float-field-keeps--00-apart-from-00-float-and-half_float-round-a-tiny-number
[usage]: https://github.com/hniedner/datatables-backend/blob/main/docs/usage.md
[usage-errors]: https://github.com/hniedner/datatables-backend/blob/main/docs/usage.md#show-a-users-error-on-the-page
[usage-check-mapping]: https://github.com/hniedner/datatables-backend/blob/main/docs/usage.md#check-the-declaration-against-the-mapping
[usage-scope]: https://github.com/hniedner/datatables-backend/blob/main/docs/usage.md#a-filter-per-user-pass-it-to-fetch
[usage-length]: https://github.com/hniedner/datatables-backend/blob/main/docs/usage.md#page-length
[usage-timeouts]: https://github.com/hniedner/datatables-backend/blob/main/docs/usage.md#slow-queries-and-timeouts
[usage-no-fastapi]: https://github.com/hniedner/datatables-backend/blob/main/docs/usage.md#a-route-without-fastapi
[usage-untested]: https://github.com/hniedner/datatables-backend/blob/main/docs/usage.md#an-untested-database-or-driver
[rules]: https://github.com/hniedner/datatables-backend/blob/main/docs/rules.md
[databases]: https://github.com/hniedner/datatables-backend/blob/main/docs/databases.md
[coverage]: https://github.com/hniedner/datatables-backend/blob/main/docs/datatables-coverage.md
[flask]: https://github.com/hniedner/datatables-backend/blob/main/docs/flask.md
[django]: https://github.com/hniedner/datatables-backend/blob/main/docs/django.md
[rules-columns]: https://github.com/hniedner/datatables-backend/blob/main/docs/rules.md#columns-and-ordering
[rules-types]: https://github.com/hniedner/datatables-backend/blob/main/docs/rules.md#types-and-matching
[rules-errors]: https://github.com/hniedner/datatables-backend/blob/main/docs/rules.md#errors
[rules-opensearch]: https://github.com/hniedner/datatables-backend/blob/main/docs/rules.md#opensearch
[databases-elasticsearch]: https://github.com/hniedner/datatables-backend/blob/main/docs/databases.md#elasticsearch
[databases-mongodb]: https://github.com/hniedner/datatables-backend/blob/main/docs/databases.md#mongodb
[usage-mongodb]: https://github.com/hniedner/datatables-backend/blob/main/docs/usage.md#mongodb
[examples]: https://github.com/hniedner/datatables-backend/tree/main/examples
[ci]: https://github.com/hniedner/datatables-backend/blob/main/.github/workflows/ci.yml
[release]: https://github.com/hniedner/datatables-backend/blob/main/.github/workflows/release.yml
