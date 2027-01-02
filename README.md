# datatables-backend

Read-only server-side processing for [DataTables](https://datatables.net) in Python: paging, sorting, SearchBuilder,
SearchPanes and vector search, answered from SQLAlchemy (sync or async), Django, OpenSearch, Elasticsearch or MongoDB,
with a FastAPI dependency included. You declare the columns a table shows; the library turns each request from the page
into one checked query and returns the answer DataTables expects.

[![PyPI](https://img.shields.io/pypi/v/datatables-backend)](https://pypi.org/project/datatables-backend/)
[![Python](https://img.shields.io/python/required-version-toml?tomlFilePath=https://raw.githubusercontent.com/hniedner/datatables-backend/main/pyproject.toml)](https://github.com/hniedner/datatables-backend/blob/main/pyproject.toml)
[![CI](https://github.com/hniedner/datatables-backend/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/hniedner/datatables-backend/actions/workflows/ci.yml)
[![codecov](https://codecov.io/gh/hniedner/datatables-backend/graph/badge.svg)](https://codecov.io/gh/hniedner/datatables-backend)
[![Licence: MIT](https://img.shields.io/github/license/hniedner/datatables-backend)](https://github.com/hniedner/datatables-backend/blob/main/LICENSE)

**Documentation:** <https://hniedner.github.io/datatables-backend/>

## Features

- **The whole request DataTables sends:** paging, multi-column sorting, the global and column searches, SearchBuilder,
  SearchPanes (with `cascadePanes` and `viewTotal`) and ColumnControl's filters and lists
  ([what is covered][coverage]). DataTables 3 and 2 and [SvelteDT](https://github.com/hniedner/sveltedt) are tested,
  and any client that sends DataTables' request is answered ([frontends][coverage-frontends]).
- **SQL, Django, OpenSearch, Elasticsearch and MongoDB with one declaration:** SQLAlchemy 2, sync or async, a Django
  QuerySet ([on Django](#the-same-table-on-django)), and the servers in [the backend table](#backends). The column
  names, the rules and the `fetch` call are the same on each.
- **Secure by default:** a client reaches only the columns you declare, a value never becomes query text, and a page
  has a ceiling ([Safety](#safety)).
- **A user's mistake is an answer, not a crash:** a bad date, number or filter comes back with one of eight stable
  error codes and a message that says how to fix it.
- **Rows found by meaning:** on PostgreSQL with pgvector, SQLite with sqlite-vec, DuckDB, Oracle, MariaDB, SQL Server
  2025, OpenSearch and Elasticsearch, the table finds the rows nearest to the vector of the user's words in its own vector column, under every filter and scope ([the recipe][usage-vector]);
  from a search that runs elsewhere (passages in another table, a vector database, a k-NN query), the keys it found go
  to `fetch` as `ranked`, and the table shows those rows in that order ([the recipe][usage-ranked]). Under a
  filter whose rows lie far from the query, an index alone can miss most of them: on PostgreSQL the table then measures
  the filter's rows itself, up to 500,000 ([the entry][databases-far-filter]), on Elasticsearch it
  scores every document the filter leaves, up to 10,000 unless you allow more, and it asks OpenSearch for many more
  neighbours than the page holds ([the limits][usage-vector]).
- **Any framework:** a FastAPI dependency is included; a Django view, a Flask route or a route in any other framework
  calls `parse_request` and `fetch` ([Django][django], [Flask][flask]).
- **Typed:** Pydantic models for the request and the answer, and type hints throughout (`py.typed`).

## Install

```sh
pip install "datatables-backend[sqlalchemy-async,fastapi]"
```

Pick the extras for your stack:

| Extra | Adds | For |
|---|---|---|
| `sqlalchemy` | SQLAlchemy 2 | SQL, sync |
| `sqlalchemy-async` | SQLAlchemy 2 and greenlet (install your async driver too, e.g. aiosqlite for `sqlite+aiosqlite:///app.db` or asyncpg) | SQL, async |
| `opensearch` | `opensearch-py` | OpenSearch, sync |
| `opensearch-async` | `opensearch-py` and aiohttp | OpenSearch, async |
| `elasticsearch` | `elasticsearch-py` (add `elasticsearch<9` for an 8.x server) | Elasticsearch, sync |
| `elasticsearch-async` | `elasticsearch-py` and aiohttp (add `elasticsearch[async]<9` for an 8.x server) | Elasticsearch, async |
| `mongodb` | PyMongo, whose sync and async clients both come with it | MongoDB, sync and async |
| `django` | Django and SQLAlchemy, which only writes the SQL: every statement runs on Django's connection | `DjangoTable`, a Django QuerySet through Django's own connection |
| `fastapi` | FastAPI and python-multipart | the FastAPI dependency |

Import from `datatables_backend` and from its `sqlalchemy`, `opensearch`, `elasticsearch`, `mongodb`, `django` and
`fastapi` modules; any other module is internal. `elasticsearch` offers the `opensearch` module's names: one backend
answers both servers ([what differs][databases-elasticsearch]).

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
async def list_users(params: DataTablesParams, session: SessionDep) -> dict[str, Any]:
    return (await users.fetch(params, session)).to_dict()
```

`users_table` is your SQLAlchemy `Table` with the columns `id`, `email` and `team` (a join or a subquery works too),
and `SessionDep` is your dependency that yields an `AsyncSession`:
`SessionDep = Annotated[AsyncSession, Depends(session)]`, where `session` is an async generator that opens
`AsyncSession(engine)` with `async with` and yields it ([the example application][example-app] has the same pieces, `items_table` and `SessionDep`, on SQLite
through `aiosqlite`); `fetch_sync` takes a `Session` or a `Connection`. On the page, point a DataTable at the
route:

```js
new DataTable('#users', {
  serverSide: true,
  ajax: { url: '/users/table', type: 'POST' },
  columns: [{ data: 'id' }, { data: 'email', render: DataTable.render.text() }, { data: 'team', render: DataTable.render.text() }],
});
```

The route answers anybody who can reach it: put your app's sign-in on it, and give each user their rows by a `scope` ([usage][usage-scope]). `DataTable.render.text()` shows a value as text: DataTables writes a cell as HTML otherwise, and the library
sends it as it is stored.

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
mapping does not fit, with the declaration that does ([usage][usage-check-mapping]). The unique key's rules, the
document `_id` and paging past the result window are in [the OpenSearch rules][rules-opensearch].

## The same table on Django

`users = DjangoTable(Member, [Column('id'), Column('email'), Column('joined')])`, with `DjangoTable` imported from
`datatables_backend.django` (the `django` extra), declares the table on a model, and the view answers with
`users.fetch_sync(params, Member.objects.filter(is_active=True))`: the QuerySet it passes decides which rows the table
shows, and every statement runs on Django's own connection. [docs/django.md][django] is the whole view.

## Without FastAPI, and more options

```python
from datatables_backend import Column, parse_request
from datatables_backend.sqlalchemy import SQLTable

users = SQLTable(
    users_table,  # a Table, join or subquery; here with the columns email_address, joined and active
    [Column('id'), Column('email', field='email_address'), Column('joined')],
    base_filter=users_table.c.active == True,  # rows the table shows at all
)

params = parse_request(request_json)  # or the flat form/query parameters
async with AsyncSession(engine) as session:
    response = await users.fetch(params, session)  # fetch_sync() for a Session or Connection
return response.model_dump_json()  # the JSON body to send
```

`parse_request` reads the request in any framework ([a route without FastAPI][usage-no-fastapi]). A filter that differs
per user goes to `fetch(params, session, scope=...)`, not to the table. [docs/usage.md][usage] covers the other options:
caches, row hooks, page limits, SearchPanes, the route's OpenAPI document, logging and timeouts.

## Safety

The declaration limits the columns a client reaches, not the rows: to limit rows, set `base_filter` on the table, or
pass `scope` to `fetch` for one user ([usage][usage-scope]).

- A client can search, sort or filter only the columns you declared; another name is refused as `invalid_filter`
  ([the rule][rules-columns]). Every row holds every declared column, also one the page does not show, and one that `RowHooks(shape=...)` takes out of the row can still be searched, sorted by and so guessed:
  declare only what the user may see, and filter by anything else in `base_filter` or `scope`.
- A cell goes to the page as it is stored, and DataTables writes it as HTML: render every column that can hold a user's text with `DataTable.render.text()` or your own escaping. Only the labels of option lists are
  escaped here.
- Values reach SQL as bound parameters, OpenSearch and Elasticsearch as the values of structured queries, and MongoDB
  as the values of query documents, never as query text. A
  pattern built from a value has its special characters escaped; its limits are in section 5 of [the PRD][prd].
- A page holds at most 1,000 rows by default, and a longer one is refused ([page length][usage-length]); a request
  for all rows is answered only when at most that many match.
- The library's own messages and log lines never quote a search value or a name the client sent. A SQL error passes
  its bound values on unless the engine sets `hide_parameters=True`, and a message the database or OpenSearch writes
  itself can still quote a value.
- **Where strangers can reach the table, set a time limit on the database first** ([the line for each engine][usage-strangers]): the library sets none, and one small request can take a minute on a large table.

## Backends

Each backend is **supported** (CI runs the whole suite on it at every change, on the versions shown), **untested** (it
may work, and the first answer through it logs one warning, [`datatables_untested_backend`][usage-untested]; a dialect
or driver the table does not list is untested; [what to do then][other-databases]) or **unsupported**. The servers are
supported on their release lines, OpenSearch 2.19 and 3, Elasticsearch 8.19 and 9 and MongoDB 8.0 and 9.0, and another
version of a supported backend is not warned about. CI runs Python 3.12 to 3.15; the oldest versions supported are
SQLAlchemy 2.0.31, Pydantic 2.10, opensearch-py 2.6, elasticsearch-py 8.19, PyMongo 4.13, Django 5.2 and FastAPI 0.133.

<!-- The backend table: written by scripts/backends_table.py from datatables_backend/_backends.py -->
| Backend | Drivers | Versions CI runs | Status | Note |
|---|---|---|---|---|
| SQLite | sqlite3, aiosqlite | the one Python ships | supported | 3.40.1 is the oldest tested |
| PostgreSQL | psycopg 3 (sync and async), psycopg2, asyncpg | 18 | supported |  |
| MySQL | pymysql, aiomysql, mysqlclient 2.3 (sync only) | 8.4 | supported |  |
| MariaDB | pymysql, aiomysql, mysqlclient 2.3 (sync only) | 12.3 | supported | A search by meaning needs MariaDB 11.7 or later. |
| SQL Server | pyodbc (ODBC Driver 18), aioodbc (ODBC Driver 18) | 2025 and 2022 | supported | A search by meaning needs SQL Server 2025 or later, Azure SQL or Fabric (the last two not tested). |
| Oracle Database | python-oracledb (sync and async) | 23.26.4 | supported | A search by meaning needs Oracle Database 23.4 or later. |
| OpenSearch | opensearch-py (sync and async) | 3.10.0 and 2.19.7 | supported |  |
| Elasticsearch | elasticsearch-py (sync and async) | 9.5.7 and 8.19.26 | supported | An 8.x server needs elasticsearch-py 8.19 (`elasticsearch<9`); client 9 refuses it. |
| MongoDB | pymongo (sync and async) | 9.0.9 and 8.0.40 | supported |  |
| DuckDB | duckdb-engine (sync only) | 2.0.1 | supported | A search by meaning needs DuckDB 1.1 or later; before 2.0 a zero vector ranks farthest under cosine. |
| DuckDB | async (none exists) | - | unsupported | DuckDB has no async driver; SQLAlchemy's `create_async_engine` refuses it (`InvalidRequestError`). |
| Django on SQLite | sqlite3 | Django 6.1 and Django 5.2 | supported |  |
| Django on PostgreSQL | psycopg 3 (PostgreSQL 18), psycopg2 (PostgreSQL 18) | Django 6.1 and Django 5.2 | supported |  |
| Django on MySQL | mysqlclient (MySQL 8.4) | Django 6.1 and Django 5.2 | supported |  |
| Django on MariaDB | mysqlclient (MariaDB 12.3) | Django 6.1 and Django 5.2 | supported |  |
| Django on another database | Django's Oracle backend, and third-party ones | - | unsupported | Refused (`SchemaError`) when a request is answered: answer them with `SQLTable` over SQLAlchemy. |
<!-- End of the backend table -->

## What the server decides

The library does not change how a database compares values. The declared type builds the filter, a date is matched by
day, text matches in any case, NULL is lowest and a descending order is the exact reverse. A user's mistake comes back
with one of eight error codes ([the list][rules-errors]). The list is closed: from 1.0.0 a code is added only in a
major release, whose notes say so, and a client that reads a code it does not know treats it as a refusal of the
request and shows `error`. Any other failure raises. Where a backend cannot keep to these rules,
[the differences page][differences] states it with its reason, grouped by backend.

## Documentation

The README and the guides below are also [a searchable site](https://hniedner.github.io/datatables-backend/), built
from the latest release.

- [docs/usage.md][usage]: options and patterns.
- [docs/rules.md][rules]: what the server decides, rule by rule.
- [docs/differences.md][differences]: where a backend answers otherwise, and why.
- [docs/databases.md][databases]: what each engine does on its own.
- [docs/other-databases.md][other-databases]: what works on a database the library does not list, and how to check it.
- [docs/datatables-coverage.md][coverage]: which parts of DataTables and its extensions the server answers, and the
  frontends and versions tested.
- [docs/flask.md][flask] and [docs/django.md][django]: a whole route in Flask, and in Django from a model's QuerySet.
- [docs/versioning.md][versioning]: what a release may change.
- [CHANGELOG.md][changelog], and [docs/PRD.md][prd] for the scope and the requirements.

## Versioning

Stable since 1.0.0, with semantic versioning: pin `>=2.8.5,<3` to take every feature and fix and no break. [The versioning
policy][versioning] says what a patch, a minor and a major release may change, on the wire too.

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
public API, on the databases and the OpenSearch versions [the backend table](#backends) lists, and replay the requests
DataTables itself sent from the example pages, captured in jsdom for each tested major ([examples/][examples]). The type
checker (basedpyright in its `standard` mode, with further rules turned on), Ruff and the pre-commit hooks fail the
build ([ci.yml][ci]). A release is published to PyPI from CI by trusted publishing, only after CI passes on the tagged
commit and the maintainer approves the deployment ([release.yml][release]). The project's
[OpenSSF Scorecard](https://scorecard.dev/viewer/?uri=github.com/hniedner/datatables-backend), its
[OpenSSF Best Practices](https://www.bestpractices.dev/projects/17118) entry and its
[CodeQL scans](https://github.com/hniedner/datatables-backend/actions/workflows/codeql.yml) are
public.

Licence: MIT ([LICENSE](https://github.com/hniedner/datatables-backend/blob/main/LICENSE)).

[prd]: https://github.com/hniedner/datatables-backend/blob/main/docs/PRD.md
[changelog]: https://github.com/hniedner/datatables-backend/blob/main/CHANGELOG.md
[usage]: https://github.com/hniedner/datatables-backend/blob/main/docs/usage.md
[example-app]: https://github.com/hniedner/datatables-backend/blob/main/examples/example_app.py
[usage-errors]: https://github.com/hniedner/datatables-backend/blob/main/docs/usage.md#show-a-users-error-on-the-page
[usage-check-mapping]: https://github.com/hniedner/datatables-backend/blob/main/docs/usage.md#check-the-declaration-against-the-mapping
[usage-scope]: https://github.com/hniedner/datatables-backend/blob/main/docs/usage.md#a-filter-per-user-pass-it-to-fetch
[usage-vector]: https://github.com/hniedner/datatables-backend/blob/main/docs/usage.md#rows-found-by-meaning-the-table-runs-the-search
[usage-ranked]: https://github.com/hniedner/datatables-backend/blob/main/docs/usage.md#rows-found-by-meaning-pass-their-keys-to-fetch
[usage-length]: https://github.com/hniedner/datatables-backend/blob/main/docs/usage.md#page-length
[usage-strangers]: https://github.com/hniedner/datatables-backend/blob/main/docs/usage.md#a-route-that-strangers-can-reach
[usage-no-fastapi]: https://github.com/hniedner/datatables-backend/blob/main/docs/usage.md#a-route-without-fastapi
[usage-untested]: https://github.com/hniedner/datatables-backend/blob/main/docs/usage.md#an-untested-database-or-driver
[rules]: https://github.com/hniedner/datatables-backend/blob/main/docs/rules.md
[databases]: https://github.com/hniedner/datatables-backend/blob/main/docs/databases.md
[coverage]: https://github.com/hniedner/datatables-backend/blob/main/docs/datatables-coverage.md
[coverage-frontends]: https://github.com/hniedner/datatables-backend/blob/main/docs/datatables-coverage.md#frontends
[differences]: https://github.com/hniedner/datatables-backend/blob/main/docs/differences.md
[other-databases]: https://github.com/hniedner/datatables-backend/blob/main/docs/other-databases.md
[versioning]: https://github.com/hniedner/datatables-backend/blob/main/docs/versioning.md
[flask]: https://github.com/hniedner/datatables-backend/blob/main/docs/flask.md
[django]: https://github.com/hniedner/datatables-backend/blob/main/docs/django.md
[rules-columns]: https://github.com/hniedner/datatables-backend/blob/main/docs/rules.md#columns-and-ordering
[rules-errors]: https://github.com/hniedner/datatables-backend/blob/main/docs/rules.md#errors
[rules-opensearch]: https://github.com/hniedner/datatables-backend/blob/main/docs/rules.md#opensearch
[databases-far-filter]: https://github.com/hniedner/datatables-backend/blob/main/docs/databases.md#a-filter-far-from-the-query-can-fill-the-page-with-wrong-rows
[databases-elasticsearch]: https://github.com/hniedner/datatables-backend/blob/main/docs/databases.md#elasticsearch
[examples]: https://github.com/hniedner/datatables-backend/tree/main/examples
[ci]: https://github.com/hniedner/datatables-backend/blob/main/.github/workflows/ci.yml
[release]: https://github.com/hniedner/datatables-backend/blob/main/.github/workflows/release.yml
