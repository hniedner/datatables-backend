# Options and patterns

What a table takes beyond its columns, and how to use one in an app. The rules the server applies to a request are in
[rules.md](rules.md); what each database does on its own is in [databases.md](databases.md). Each section names where
its facts come from: a requirement of [PRD.md](PRD.md) or the docstring of the class.

## A route that strangers can reach

Set a time limit on the database first. The library bounds how large a request is, not how long the database works on it: one request of a few kilobytes can keep a table of 100,000 rows busy for a minute
([measured](databases.md#the-largest-request-takes-seconds-to-minutes-on-a-large-table)), and the library cancels nothing. Then put your app's sign-in on the route if you can, and in your proxy limit how many requests one user may send and the size of a body: DataTables sends a few KB for ten columns, so 64 KB leaves room.

The limits below are 5 seconds for each statement. `fetch` then raises SQLAlchemy's `DBAPIError`: [a failure that is not the user's](#a-failure-that-is-not-the-users). A request sends a few statements (the page, its counts,
two for each option list), so it can take several times as long. The limit does not count the time Python takes to write the statements: with 50 option lists, `cascade` and 16 words, a request of about 1 KB took Python 4 seconds; an `Enum` of hundreds of members that stores its names adds to it, as each member that a word matches is written out (20 such columns with 300 members each: 2.5 seconds for 12 words). Declare `options=True` on the columns that need a list.

PostgreSQL, through psycopg or psycopg2:

```python
engine = create_engine(url, connect_args={'options': '-c statement_timeout=5000'})  # ms
```

PostgreSQL, through asyncpg:

```python
engine = create_async_engine(url, connect_args={'server_settings': {'statement_timeout': '5000'}})  # ms
```

MySQL:

```python
engine = create_engine(url, connect_args={'init_command': 'SET SESSION max_execution_time = 5000'})  # ms
```

MariaDB:

```python
engine = create_engine(url, connect_args={'init_command': 'SET SESSION max_statement_time = 5'})  # seconds
```

SQL Server, through pyodbc:

```python
engine = create_engine(url)


@event.listens_for(engine, 'connect')
def limit(connection, _record):
    connection.timeout = 5  # seconds
```

Oracle:

```python
engine = create_engine(url)


@event.listens_for(engine, 'connect')
def limit(connection, _record):
    connection.call_timeout = 5000  # ms
```

This ends the query in the database too, for every usual search, order and join we tried; one that pairs a small table with itself a dozen times worked on after the app had its error, 10 seconds later. Let a source you give the table join on keys.

SQLite:

```python
engine = create_engine(url)


@event.listens_for(engine, 'before_cursor_execute')
def limit(connection, cursor, *_statement):
    end = time.monotonic() + 5  # seconds
    cursor.connection.set_progress_handler(lambda: time.monotonic() > end, 10_000)
```

On an async engine write `create_async_engine` in the same place for PostgreSQL (psycopg), MySQL and MariaDB. For Oracle listen on `engine.sync_engine` and set `connection.driver_connection.call_timeout`. On aiosqlite
listen on `engine.sync_engine` too, and set the same handler through SQLAlchemy's `await_only`:

```python
from sqlalchemy.util import await_only


@event.listens_for(engine.sync_engine, 'before_cursor_execute')
def limit_async(connection, cursor, *_statement):
    end = time.monotonic() + 5  # seconds
    sqlite = connection.connection.driver_connection
    await_only(sqlite.set_progress_handler(lambda: time.monotonic() > end, 10_000))
```

aioodbc (SQL Server) offers no such setting: use a sync engine and `fetch_sync` for such a route. DuckDB has none either.

- **Django** takes the same settings in `DATABASES`: `'OPTIONS': {'options': '-c statement_timeout=5000'}` on PostgreSQL, and `'OPTIONS': {'init_command': 'SET SESSION max_execution_time = 5000'}` on MySQL.
- **MongoDB:** `MongoClient('mongodb://db.example.org/?timeoutMS=5000')`.
- **OpenSearch:** `OpenSearch(hosts, timeout=5)` ends the wait and not the search. Set `search.cancel_after_time_interval` to `5s` in the cluster's settings too, which ends the search.
- **Elasticsearch:** `Elasticsearch(hosts, request_timeout=5)`. The cluster ends a search when its client closes the connection.
- On both, `search.default_search_timeout` is not enough: it did not end a search that spent its time on the search texts themselves.

**On PostgreSQL, MySQL and MariaDB these limits do not end the wait on a dead network,** as when a firewall drops the packets, or a server is gone without closing its connections. They work in the server, which your app then no longer hears: a request waited until the
network was back, with SQLAlchemy and the driver alone too. Set a limit of the client's beside them, longer than the server's. SQL Server's async driver has none that holds:

| Driver | What to add | The request ended after |
| --- | --- | --- |
| psycopg, psycopg2, sync and async | `connect_args={'options': '-c statement_timeout=5000', 'keepalives_idle': 5, 'keepalives_interval': 2, 'keepalives_count': 3, 'tcp_user_timeout': 10000, 'connect_timeout': 10}` | 10 to 12 s |
| asyncpg | `connect_args={'server_settings': {'statement_timeout': '5000'}, 'command_timeout': 10, 'timeout': 10}`; it raises Python's `TimeoutError`, no `DBAPIError` | 12 s |
| PyMySQL, mysqlclient | `'read_timeout': 10` in the `connect_args`, or in Django's `OPTIONS` | 10 s |
| aiomysql, which has no such setting | `async with asyncio.timeout(10):` around `await table.fetch(...)` | 10 s |
| aioodbc | nothing helped in the app: between two requests it waited longer than 150 s. Use pyodbc and `fetch_sync` | |
| pyodbc, python-oracledb, PyMongo, the search clients | nothing: the limits above are the client's own | 5 to 15 s |

**A new connection** to a server that takes it and then stays silent waits on its own: `connect_timeout` and asyncpg's `timeout` above end that after 10 s, and `read_timeout` does for PyMySQL and mysqlclient. python-oracledb waited longer than 45 s, also with its `tcp_connect_timeout`: put `asyncio.timeout(10)` around `fetch`; for `fetch_sync` we know no setting that ends it (tried on 2026-12-27).

The app then gets an error for that request, and its next request on a network that is back is answered. `tcp_user_timeout` works on Linux alone. The line of psycopg does not end the wait for a database that hangs while its machine still answers; a limit on the request in your proxy does for the user. The lines were tried on 2026-12-26 on Linux through SQLAlchemy, with the packets dropped between two requests and in the middle of one; those of python-oracledb, PyMongo and the search clients with a network that held everything back.

**Do not cancel a request on SQL Server's async driver, aioodbc,** by `asyncio.timeout`, `asyncio.wait_for` or `task.cancel()`: 2 of 36 cancelled requests ended the whole process with a crash inside the driver, and so did 2 of 30 of SQLAlchemy's own statements, without this library. Where requests are cancelled, use a sync engine
and `fetch_sync`. A user who leaves the page cancels nothing with FastAPI on uvicorn.

The tests run the blocks above on each server they run on; the other lines were tried on 2026-12-24. More about each is in [databases.md](databases.md#the-library-sets-no-timeout-each-engine-has-its-own).

## A shared total cache

**A cache works only where the call names whose data it is, by a `cache_namespace`.** All who are given one name share the
totals and the option lists kept under it, in every process. The library cannot see whether the database shows two users the
same rows, but you can. So without a name nothing is kept: the answers are right, and each request counts and lists again.

**Put into the name all that decides what a user may see,** but for what stands in the table's `base_filter` or the call's
`scope`, which the library knows: the tenant, the role or the user that a row policy or a view asks for, the `search_path` or
the current database where it differs between requests, and which cluster it is, where your app has several.

```python
# right: the database shows each tenant its own rows, by a row policy or a view that reads the tenant
orders.fetch_sync(params, session, cache_namespace=f'app:{user.tenant}')

# right: every user may see the same rows, or the scope limits them
orders.fetch_sync(params, session, cache_namespace='app', scope=orders_table.c.tenant == user.tenant)

# WRONG where the database decides who sees what: the second tenant gets the total and the list values of the first
orders.fetch_sync(params, session, cache_namespace='app')
```

- Take the name from what your server knows of the user, never from the request.
- An empty or blank name raises `ValueError`, so that a tenant that is not known is no name for all: write
  `cache_namespace=user.tenant`, not `f'app:{user.tenant}'`, where the tenant may be missing, as `None` keeps nothing.
- Without a name the library logs the WARNING `datatables_cache_unused` once for each table.

`recordsTotal` is a count of every row, the slowest part of a draw on a large table. A `TotalCache` keeps it for `ttl`
seconds (300 by default) and is passed to a table as `total_cache=`:

```python
from datatables_backend import TotalCache

cache = TotalCache(ttl=60)  # one instance for every table and request of the process
users = SQLTable(users_table, columns, total_cache=cache)
```

- A total can be up to `ttl` seconds old: nothing outside the process tells the cache about a write. Call
  `cache.clear()` after a write that must show at once. A request that is counting at that moment
  keeps nothing of what it read before, and an option list is dropped in the same way. A store of your own must see to
  that itself: the library hands it each total as it was counted.
- A request inside a transaction counts what that transaction sees. If it rolls back, its total and its option lists stay in the cache until the `ttl` ends: read tables outside a
  transaction that writes, or give such a view no cache.
- When a request filters nothing beyond the base filter and the scope, its filtered count is its total (PRD-C8). On
  SQL the cached total then answers both and no count runs, so both are as old as the total. A request for all rows
  (`length` -1) counts each time, since its count decides whether every row is answered, and caches that count.
- A total is kept under your name for whose data it is and what the table sends, exactly: on SQL the
  dialect, the `schema_translate_map` the statements run under (read from the connection that runs them, a session's
  own included) and the count with every bound value, the request's scope included; on OpenSearch the index's name
  and the query; on MongoDB the database's and the collection's names and the query. A source the table recognises
  as neither a session nor a connection reads and keeps nothing in a cache.
- **What is counted on each request, whatever the `cache_namespace`.** The library keeps nothing where two users' statements may be the same and their answers not, and logs the WARNING `datatables_cache_unused` once, with the table and what decided it:
  - a session, a connection, an engine, its pool, a PyMongo database or a search client (or its transport) of any class of your own, around the driver's object or made from it, whatever it does (of an `AsyncEngine`, the engine in it is asked). Pass the driver's own object to keep the cache. SQLAlchemy's sessions, also of a `sessionmaker()` or a `scoped_session()`, those of SQLModel and Flask-SQLAlchemy, a session class of your own that only adds attributes and methods and overrides none but `__init__`, and an engine that OpenTelemetry or Sentry traces keep it;
  - a session with a `do_orm_execute` listener, an engine with a `before_execute` one, a Django connection with an `execute_wrapper` or a method replaced on it;
  - in a limit: SQL text, a construct of your own, a `bindparam(callable_=...)`, a function or an operator that the library does not know to answer everybody alike. Write the limit with the user's value to keep the cache, `docs.c.tenant == user.tenant`. With the ORM write `Doc.owner_id == user.id` and not `Doc.owner == user`: both show the same rows, and SQLAlchemy asks a function for the value of the second, so its count is read on every request;
  - SQL that calls such a function or operator anywhere, names a variable of the session (`current_user`, `current_setting('app.tenant')`) or a table that the library knows as the database's own, or holds anything but words, numbers, quoted texts and names (with a space before the quote), brackets, commas, points and the known operators, as a comment, a backslash, a dollar quote or `E'...'`. In a QuerySet, SQL text without these keeps its cache;
  - a MongoDB limit that names `$$USER_ROLES`;
  - an option list alone: of a column whose type is a class of yours that changes a value as it is read (`process_result_value`), or of a MongoDB database with a `TypeDecoder` or a `document_class` of your own.
- **What the library cannot see,** and what the name must therefore hold where it differs between users. Where you cannot name
  it, give no name:
  - what the database session decides: a role, a schema search path, a temporary table, a function written as a column (Oracle's `app_ctx.tenant`, PostgreSQL's `docs.visible` for `visible(docs)`) or one of yours with the name of a standard one (`position`, SQLite's `match` and `regexp`), an operator of yours with the sign of a standard one (`&&` on two texts) or a cast of yours whose function asks (`owner::seen`);
  - what the database shows in place of a value, by who asks, as Oracle's Data Redaction and SQL Server's dynamic data masking do;
  - settings of the session that change an answer: its time zone, text search configuration, `pg_trgm.similarity_threshold` (the `%` operator) or Oracle's `NLS_DATE_FORMAT`, which `created::date`, `to_tsvector(body)` and `to_char(day)` follow;
  - what is added below the statement: a `before_cursor_execute` or `do_execute` listener, an option that a listener sets for a copy of an engine, a dialect, a Django database backend or a search client's `connection_class`, `node_class` or serializer of your own, or a method replaced on a driver's class itself;
  - one pool that reaches several databases: a `creator`, a `do_connect` listener or a replaced `connect` of the dialect that picks one for each request, or `sqlite://`, one in-memory database for each thread;
  - document-level security of a search engine, the user a search client signs in as, or the one of a MongoDB client.
- **Two databases under one name.** On SQL the user, host, port and database of the engine's URL are in the key beside it, and on Django the alias, so two of them share nothing. No password or token is in a key. Only the URL is read: give two engines a namespace each that differ in their `connect_args`, their `creator`, an environment variable of the driver's or the directory of a relative SQLite path. So too where an engine attaches another file for each tenant (`ATTACH ... AS crm` in a `connect` listener). **Processes share nothing**, and each engine keeps its own, where the URL names no database or one in memory, or adds more behind its `?` than plain settings as `sslmode`, `charset` or `driver`: with `options`, `odbc_connect`, `init_command` or a token. Write the database into the URL, `mssql+pyodbc://user:password@host/database?driver=...`, and settings into `connect_args`. On MongoDB and the search engines two clients under one namespace share: give each cluster a name of its own.
- A bound value enters the key by an exact text: JSON, with a `Decimal`, a date or time, a `UUID`, bytes and an
  `Enum` member written with their type (MongoDB: the query's BSON). A value with no exact text (a set, a numpy array,
  any other object) keeps that request out of the cache: it is counted each time. A store is handed only a SHA-256
  digest of the key, never a bound value.
- The cache holds at most `max_entries` totals (10,000 by default, about 2.6 MB; PRD-C14). When it is full, the total
  stored longest ago is dropped, and a read changes nothing. With more distinct totals inside one `ttl` than that, most
  requests count again, so set `max_entries` to at least the number of tables, tenants or users that each have their own
  total.

Source: the docstring of `TotalCache`; decision [008](decisions/008-total-cache-eviction.md).

### A store of your own

`total_cache=` takes any object with `get(key) -> int | None` and `put(key, total)` (a `TotalStore`; PRD-C18), so the
totals can live in Redis or another cache that several processes share. The library passes both by position, so the
parameters may have any names. With coroutine methods it is an
`AsyncTotalStore`, for `fetch`; `fetch_sync` raises a `TypeError` for one: before it queries anything when `get` or
`put` is a coroutine function, at the first store call when a plain method returns an awaitable.

```python
from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff

redis = Redis(host='localhost', socket_timeout=1, socket_connect_timeout=1, retry=Retry(NoBackoff(), 1))


class RedisTotals:  # an AsyncTotalStore
    async def get(self, key: str) -> int | None:
        value = await redis.get(f'dtb:{key}')  # bytes, or None; int(b'12') works
        return None if value is None else int(value)

    async def put(self, key: str, total: int) -> None:
        await redis.set(f'dtb:{key}', total, ex=60)  # the store decides when a total ends


users = SQLTable(users_table, columns, total_cache=RedisTotals())
```

With the sync client (`redis.Redis`, and `Retry` from `redis.retry`), the same methods without `async` and `await` make a `TotalStore` for `fetch_sync`.

**Keep the time limits of the client.** Without a `socket_timeout`, a request waits without end for a Redis that no longer answers. With `socket_timeout=1` alone it waits about 15 s for each call, as redis-py tries again ten times; with the `retry` above
2 s (MEASURED 2026-12-26, redis-py 8.2.1, sync and async). A draw makes up to two calls.

- The key is an opaque string, a SHA-256 digest; keep it as it is. It may change between releases of this library,
  which gives a miss and never a wrong total.
- The store is asked only where `fetch` or `fetch_sync` is given a [`cache_namespace`](#a-shared-total-cache). Processes under
  one name share their totals, so give each cluster and MongoDB deployment a name of its own, as
  `cache_namespace='crm-primary'`.

- Under `fetch` a sync store runs inline and blocks the event loop on every draw, so give `fetch` an `AsyncTotalStore`.
- An exception from the store propagates and the request fails (Redis is down, say). To count again instead, catch it
  inside the store and return `None` from `get`.
- The protocol has no `clear`. An application that must show a write at once gives the table a store of its own and
  empties that store after the write. A request that was counting at that moment still hands over the older total, and
  nothing tells the store that it is old: let it ignore `put` for a moment after it was emptied.
- What the name must hold, as said above, matters more here: a name that is too short shares a total across every process.

## A bounded filtered count

On SQL a search that many rows match is as slow as its filtered count: the count reads every match, about 0.4 s per
million rows, while the page stops at its last row. `max_filtered_count` bounds that count on an `SQLTable` or a
`MongoTable`:

```python
people = SQLTable(people_table, columns, max_filtered_count=10_000)
```

- Past 10,000 matches, `recordsFiltered` is 10,000 and the answer carries `"recordsFilteredBounded": true`; the pages
  are the first 10,000 matches in the request's order, and a page from `start` 10,000 on is empty. With 10,000 matches
  or fewer the count is exact and the key is `false`. A request that filters nothing beyond the base filter and the
  scope is not bounded: its count is the total (PRD-C8).
- A request for all rows (`length` -1) of a bounded search, from a `start` before 10,000, is refused with
  `page_out_of_range`, as its rows would be cut short.
- Only the filtered count is bounded. `recordsTotal`, the total cache and the counts of SearchPanes and ColumnControl
  stay exact, and cost what they did (decision [021](decisions/021-the-cost-of-the-option-lists.md)), so a pane can
  show a count above the bound.
- A search that few rows match is not made faster: its page reads the table to find them.
- The key is not sent by a table without the option, nor on a refusal that carries no counts.

DataTables has no count that means "at least", so its info line would say "of 10,000 entries". The info callback can
say more:

```js
new DataTable('#people', {
  serverSide: true,
  ajax: { url: '/people', type: 'POST' },
  infoCallback: function (settings, start, end, max, total, pre) {
    const json = new DataTable.Api(settings).ajax.json();
    return json && json.recordsFilteredBounded
      ? `Showing ${start} to ${end} of more than ${total.toLocaleString()} entries`
      : pre;
  },
});
```

The snippet follows DataTables' reference for `infoCallback` and `ajax.json()`; it was not run in a browser.

Source: PRD-C20; decision [026](decisions/026-the-bounded-filtered-count.md); the docstrings of `SQLTable` and
`MongoTable`.

- How long an answer takes can tell a little about the rows a user may not see, as a database without a fitting index reads them before the limit leaves them out. An index that begins with the column of the limit keeps them unread, and is faster too.

## Row hooks

`RowHooks` changes the rows a table returns. **It hides nothing from a search:** a column that `shape` drops can still be searched, ordered by and listed, and its values guessed that way. Do not declare a column the user may not see, or declare it
`searchable=False, orderable=False` where a hook needs it. Each hook takes the row as a dict keyed by the columns' client-facing
names. A whole number above 2^53 loses its last digits in the browser, whose numbers are floating point: where it is a key or an account number, `shape` it to text, or declare the column cast to text.

```python
from datatables_backend import RowHooks

users = SQLTable(
    users_table,
    columns,
    row_hooks=RowHooks(
        shape=lambda row: UserOut(**row).model_dump(mode='json'),  # the row the client receives
        row_id=lambda row: f'user-{row["id"]}',  # DT_RowId: the id of the row's <tr>
        row_data=lambda row: {'email': row['email']},  # DT_RowData: jQuery data() on the <tr>
    ),
)
```

- `shape` runs first; `row_id` and `row_data` read the shaped row. A `row_id` of `None` or `''` adds nothing (`0` is
  an id), and so does a `row_data` of `None` or `{}`.
- All three are optional.
- An error that your own hook raises is yours: a Pydantic model quotes the row's value in it, and a log then holds it. Set
  `model_config = ConfigDict(hide_input_in_errors=True)` on the model.
- A binary value in a row (`bytes`, `bytearray`, `memoryview`, as a `BLOB`, `BYTEA` or `VARBINARY` column gives it)
  is written as its text where it is UTF-8 and as hex where it is not, which JSON cannot hold: hex is how a hash, a
  `BINARY(16)` UUID or a rowversion is read. A column that holds both kinds shows both: SQL Server's rowversion
  `0x0000000000000741` is UTF-8 (six NULs, a control character and `A`) and is written as that text, while
  `0x00000000000007D1` is written as `00000000000007d1`. For one shape, cast the column in SQL (a `func.encode` or
  `func.hex`, say) or shape the value in a row hook. Every dump does this, `to_dict()` too; `response.data` keeps the
  values the rows hold. MongoDB's binary data is its Extended JSON instead ([MongoDB](#mongodb)).
- A value no JSON can hold (an object of the app's own type, say) fails the JSON dump with a message that names the
  column, the value's type and the fix: `The column "stamp" holds a Stamp, which no JSON can hold. Cast the column in
  SQL (or the field in the index or collection) to a type the database writes as text or a number, or shape the value
  with RowHooks(shape=...).` Pydantic raises it inside its own `PydanticSerializationError`, from `to_dict()` too.

Source: the docstrings of `RowHooks` and of `DTResponse`'s `data` serializer.

## Page length

A request for more rows than `max_length` is refused as a malformed request (`MalformedRequestError`, 422 in the FastAPI
dependency). The default is 1000. Set it where the request is parsed:

```python
params = parse_request(request_json, max_length=200)
```

All rows (`length` -1) are what DataTables asks for whenever paging is off (`paging: false`) and for an "All" entry of
`lengthMenu`. `fetch` answers them with every row from `start` when at most `max_length` remain from there, and otherwise with
`page_out_of_range` and the real counts, whose `error` tells the user to narrow the search. The rows are never cut
short: with paging off, the user could not reach the rows past a cut. The counts run before the page for such a
request, on SQL as on OpenSearch, so a refusal runs no page query. If your table is refused this way, turn paging on,
or raise `max_length` to the most rows a page of yours may show. On OpenSearch the most rows answered this way is the
smaller of `max_length` and the table's `max_result_window`, since that many rows are always reached, the ordinary
way or by the reversed page of [the result window](#the-result-window-of-opensearch); raising `max_length` above the
window gains nothing there.

The FastAPI dependency `DataTablesParams` reads the request with the default. For another maximum, lower or higher,
take the dependency `datatables_request_parser` returns, which reads the request the same way with yours:

```python
from typing import Annotated

from fastapi import Depends

from datatables_backend import DTParams
from datatables_backend.fastapi import datatables_request_parser

LongPages = Annotated[DTParams, Depends(datatables_request_parser(max_length=5000))]


@app.post('/users/table')
async def users_table_route(params: LongPages, session: SessionDep) -> dict[str, Any]:
    return (await users.fetch(params, session)).to_dict()
```

A `max_length` that is no whole number of at least 1 raises when `datatables_request_parser` is called, at start-up.

A request validated another way, by `DTParams.model_validate` on its data or as a route's plain body
(`params: DTParams`), is held to the default 1000 and to `order` indexes within its columns. It raises Pydantic's
`ValidationError`, which a plain body answers with FastAPI's own 422. That error's `loc` is `["body"]`, since the check
reads the whole request (its `loc` inside the model is empty), and its message is the one `parse_request` gives.
FastAPI's 422 also echoes the request, search text included, as `input`, and a plain body reads only a request sent as
`application/json`, which DataTables' `submitAs: 'json'` request is not, so `DataTablesParams` stays the way to take a
request (a difference stated in section 5 of [the PRD](PRD.md)).

A `DTParams` that `parse_request` read under a higher `max_length` keeps its length, and the limit it answers all rows
within, as a field of a model of yours and through `DTParams.model_validate`; its `model_dump()`, validated anew, is
held to 1000 again, since the dump no longer carries the limit; read it with `parse_request(dump, max_length=...)` to
keep the higher one. `params.max_length` says which limit a request holds.
Reading a dump again also undoes SearchBuilder's HTML escapes a second time, so a value of `&lt;` becomes `<`: where
you can, keep the parsed request and copy it with `model_copy(update=...)`.
`DTParams.model_construct`, `model_copy(update=...)` and assigning a field (`params.length = ...`) skip validation, as
in any Pydantic model, and such an instance stays unchecked when it is validated again or is a field of a model of
yours: they are for server code, not for a client's request.

Source: `parse_request`'s signature and docstring; `datatables_backend/fastapi.py`; `DTParams`; PRD-P13 for the cap,
PRD-E6 for the refusal, PRD-C12 for the refusal of all rows and PRD section 5 for the plain body.

## Names for code around the table

These names serve code that sits beside a table, not inside `fetch`:

- `datatables_backend.DataTablesError` is the base of `MalformedRequestError`, `PartialResultError` and `SchemaError`
  (which keep `ValueError` and `RuntimeError` as bases too), so one `except DataTablesError` catches the three. A
  wrong argument of a call (a plain `TypeError` or `ValueError`) and a database's or a client's own error are not caught by it.
- `SyncSource` and `AsyncSource` (`datatables_backend.sqlalchemy`), and `SearchClient`, `AsyncSearchClient`,
  `MappingClient` and `AsyncMappingClient` (`datatables_backend.opensearch`, and the same in
  `datatables_backend.elasticsearch`) are the handles `fetch_sync`, `fetch` and `check_mapping[_sync]` take, for an
  app that types a wrapper or a test fake around them. A wrapper around an Elasticsearch client must be a subclass of
  the client's class: any other is taken for an OpenSearch client, whose query for a search by meaning is another one,
  which Elasticsearch refuses. `MongoTable` takes PyMongo's own `Database` and
  `AsyncDatabase`.

- `datatables_backend.MAX_PAGE_LENGTH` is the default `max_length` of `parse_request` (1000), for a route of your own
  that bounds a page by the same number.
- `datatables_backend.ErrorCode` is the type of `DTResponse.errorCode` (the library's codes; `DTResponse.query_failed`
  adds `'query_failed'`). From 1.0.0 the set of codes changes only in a major release, whose notes say so.
- `datatables_backend.USER_ERROR_CODES` holds the same codes as a `frozenset`, for code that tells a user's mistake
  from a `query_failed` (or a code of its own) at run time.
- `datatables_backend.opensearch.partial_answer(answer, *, index=...)` says whether a `search` or `count` answer you
  ran yourself is not known to cover every shard: it returns True for an unverifiable answer as well as a partial
  one, and logs at ERROR when it does. `fetch` already applies it to its own answers.

Source: the docstrings of `partial_answer`, `parse_request` and `DTResponse`.

## One endpoint for either backend

An application is one backend and one style, so most never need this. Code that serves tables of several backends
through one function types the table with `datatables_backend.AsyncTable` (for `fetch`) or `SyncTable` (for
`fetch_sync`). Each is generic over the handle and the scope the table takes, and a type checker infers both from the
table you pass:

```python
from datatables_backend import AsyncTable, DTParams, DTResponse


async def answer[H, S](table: AsyncTable[H, S], params: DTParams, handle: H, scope: S | None = None) -> DTResponse:
    return await table.fetch(params, handle, scope=scope)
```

`answer(users, params, session)` then accepts only a SQL handle for a `SQLTable`, `answer(reports, params, client)`
only an OpenSearch client for a `SearchTable`, and `answer(people, params, database)` only a PyMongo database for a
`MongoTable`; a mismatched pair is a type error. Every table takes `params` and the handle by position, so
`table.fetch(params, handle)` works for any and `table.fetch(params, client=...)` for none (the handle is `source`,
`client` or `database`). `scope` is by keyword on every table.

A table offers no attributes: use `fetch`, `fetch_sync` and the constructor options. The tables name their options
alike (`MongoTable`, whose handle is a database, too), and the test `tests/test_tables.py` fails when one gains an
option another lacks, unless that option is `max_result_window`, which only OpenSearch has. `unique_key` has the same
name and default on every table but another meaning of `None`, which the test lists: on SQL it is the source's primary
key (refused when the source has no primary key unique for every row it shows, PRD-D11). The key must be unique among all rows of the source, not only
among those of one tenant: with `ChildVectors` a document number that two tenants use shows one the other's chunk. On OpenSearch, whose index
has none, it is refused, and on MongoDB it is the document id `_id`. The two protocols are not `runtime_checkable`, so `isinstance(table, AsyncTable)` raises `TypeError`.

Source: PRD-A12; `datatables_backend/tables.py`; `tests/test_tables.py`.

## A column compared as another type

On SQL a declared type that does not fit the column's SQL type raises `SchemaError` when the table is built (a boolean
column declared `number`, a number column declared `date`, and the others PRD-D22 lists). To compare such a column as
another type, give the table an expression of that type in a subquery and declare the expression:

```python
from sqlalchemy import DateTime, Integer, cast, func, select

source = select(
    events.c.id,
    cast(events.c.archived, Integer).label('archived'),  # a Boolean, compared as 1 and 0
    func.to_timestamp(events.c.created, type_=DateTime(timezone=True)).label('created'),  # seconds since 1970
).subquery()
events_table = SQLTable(source, [Column('id'), Column('archived', type='number'), Column('created', type='date')])
```

A boolean column declared `boolean` takes `1` and `0` too, so the cast is needed only for a number's conditions
(`>`, `between`). The function that reads a date stored as a number is the engine's own (`to_timestamp` is
PostgreSQL's); see [a date stored as a number](databases.md#a-date-stored-as-a-number-is-read-by-the-engines-own-function).

Source: PRD-D22; `datatables_backend/_sqlalchemy/declaration.py` (`check_declared_types`).

## Elasticsearch

The OpenSearch backend answers Elasticsearch too. Install the `elasticsearch` extra (`elasticsearch-async` for
`AsyncElasticsearch`), import from `datatables_backend.elasticsearch`, and pass an Elasticsearch client where the
sections below pass an OpenSearch one:

```python
from elasticsearch import AsyncElasticsearch
from datatables_backend.elasticsearch import IndexColumn, SearchTable

columns = [IndexColumn('id', text='keyword'), IndexColumn('title', text='text')]
reports = SearchTable('reports', columns, unique_key='id')
response = await reports.fetch(params, AsyncElasticsearch('http://localhost:9200'))
```

The names are the `opensearch` module's own objects, so everything this guide says of OpenSearch holds for
Elasticsearch, except where [databases.md](databases.md#elasticsearch) says otherwise. elasticsearch-py 9 refuses an
Elasticsearch 8 server, so for 8.x pin the client to `elasticsearch<9`. CI runs Elasticsearch 9.5.7 and 8.19.26.

Source: `datatables_backend/elasticsearch.py`; PRD-L1 and its tests.

## MongoDB

`MongoTable` answers from a MongoDB collection. Install the `mongodb` extra (PyMongo, whose sync and async clients
both come with it), and pass a PyMongo database: `fetch` takes an `AsyncDatabase`, `fetch_sync` a `Database`.

```python
from pymongo import AsyncMongoClient
from datatables_backend import Column
from datatables_backend.mongodb import MongoTable

people = MongoTable(
    'people',
    [
        Column('name'),  # a string unless declared: a collection has no schema to read the type from
        Column('city', field='address.city'),  # a dotted path into a sub-document
        Column('age', type='number', options=True),
        Column('joined', type='date'),  # a BSON date
    ],
)  # unique_key=None breaks ties on `_id`
response = await people.fetch(params, AsyncMongoClient('mongodb://localhost:27017')['app'])
```

`scope` and `base_filter` are filter documents, as `find` and a `$match` stage both take them (`$where`, which only `find` takes, fails). A row shows each declared field, a dotted path
read through sub-documents, an `ObjectId` as its text and a Decimal128 as a `Decimal`, which is what a row hook
receives. After the hooks, a value no response can be written from (a regular expression, a timestamp, MinKey,
MaxKey, a date outside Python's, binary data of a subtype other than 0, such as a UUID PyMongo does not decode, or
of subtype 0 that is not UTF-8) is shown as MongoDB's relaxed Extended JSON, such as
`{"$binary": {"base64": "AP8=", "subType": "00"}}`, and a DBRef as its document; binary data of subtype 0 that is
UTF-8 is shown as its text. Searching or listing a field
of ObjectIds is not supported ([its entry](databases.md#a-field-of-objectids-is-shown-but-not-searched-or-listed)). A
date is matched only when it is stored as a BSON date. MongoDB's own answers, its case folding among them, are in
[databases.md](databases.md#mongodb). CI runs MongoDB 9.0.9 and 8.0.40.

A field that holds several values, an array of scalars, is declared `many=True`:

```python
people = MongoTable('people', [Column('name'), Column('tags', many=True)])
```

- A filter matches a document when any element matches: `red` finds `['red', 'blue']`, and a scalar `'red'` counts
  as an array of one. A negation keeps a document none of whose elements match. A range holds when one element meets
  every bound, so `[1, 10]` is not between 4 and 6. "Empty" is a missing or null field, `[]`, or only empty elements.
- Only a string column of several values is in the global search; a number or a date one takes one value in a column
  search, matched by an element.
- The row value is always a list, so DataTables can join it in the column's `render`, for example
  `render: (tags) => DataTable.util.escapeHtml(tags.join(', '))`, as DataTables writes a cell as HTML. Write the join in `render`, not in `data` (`data: 'tags[, ]'`): `data` is sent
  as `columns[i][data]`, which the server reads as the column's name when `name` is empty (PRD-P15), and no column is
  declared `tags[, ]`; a `data` holding `[` or `]` is also refused as malformed in a SearchPanes request.
- It is not sorted by (`orderable=True` raises `SchemaError`). Its option lists (`options=True`) have one entry per
  distinct element, and an entry counts the documents its selection finds, so the counts can add up to more than the
  number of documents; the empty entry is the documents with no element that is not empty. An array in a column not declared so is
  not supported.

**Dates that Python cannot hold.** A document with a date after the year 9999 fails the page with PyMongo's `InvalidBSON`
unless the client is made with `datetime_conversion='DATETIME_AUTO'`; the cell then holds the date as Extended JSON.

Source: `datatables_backend/mongodb.py`; PRD-M1, PRD-D24 and their tests.

## How an OpenSearch string column is mapped

`IndexColumn.text` says how the field of a string column is mapped: `'keyword'`, `'text'` or `'text+keyword'`. `None`,
the default, means the column does not say, and a string column is then read as `text+keyword`, which is what dynamic
mapping makes of a string. A `text` other than `None` on a column that is not a string column (a number, date or boolean
column) raises `SchemaError` when the table is built: nothing would read it.

A column may read a field in a list of objects, such as `authors.name`. A filter finds a document by any of the names, and
the cell is the list of them.

Source: the docstring of `IndexColumn`; PRD-D23 and its tests.

## Check the declaration against the mapping

A request is answered from the declaration alone (PRD-D8): an OpenSearch table never reads the mapping while it answers.
A column declared unlike its field can fail every request with the client's `RequestError`, or find nothing: a plain
`Column` on a `keyword` field looks for a `.keyword` sub-field the field has not. Check the declaration once, at
start-up:

```python
if not docs.check_mapping_sync(client):  # or: await docs.check_mapping(async_client)
    ...  # the user may not read field types; the table works, unchecked
```

One `_field_caps` call reads the fields that a filter, an order or the key reaches. One `SchemaError` lists every
column whose field does not fit, each with the declaration that does. A column whose field is mapped two ways across
the indices of an alias or a pattern is listed, and so is one whose field is not mapped, one that an order sorts by
and that has no doc values or is a `wildcard` field, and a searchable one whose field is not indexed (for a number,
date or boolean column, only one without doc values either). A `wildcard` field fits a `text='keyword'` column
([databases.md][databases-wildcard]). An index pattern that matches no index raises `SchemaError` too. The check
returns `True` when everything fits.

A table on a pattern that matches no index yet, such as `logs-*` before its first index, answers every request as an
empty table: OpenSearch answers its searches and counts with no shard and no aggregations (RUN on 3.10.0), and an
answer with no shard covers every shard there is (PRD-E9). Each such answer logs one WARNING on the
`datatables_backend` logger, `opensearch_answer_no_shard`, naming the index, since a mistyped pattern answers the same
way; the check above is what tells the two apart at start-up. Where the security plugin's `do_not_fail_on_forbidden`
is on, a user who may read none of the matching indices is answered the same way, so the table is empty for that user
(INFERRED from the plugin's documentation, not run).

[databases-wildcard]: databases.md#a-wildcard-field-sorts-wrongly-and-a-string-field-that-is-not-indexed-finds-no-substring
[databases-elasticsearch-privilege]: databases.md#the-start-up-check-needs-a-privilege-to-read-field-types

The check needs the privilege `indices:data/read/field_caps`. The `read` action group has it and the `search` group has
not (MEASURED, decision 013). On Elasticsearch it needs the index privilege `view_index_metadata` or `read`
([databases.md][databases-elasticsearch-privilege]). Without it the server answers 403, and the check returns `False`
and logs one warning on the `datatables_backend` logger, `datatables_mapping_not_checked`, that names the index and the
privilege of the server that refused. The client logs the 403 on its own logger too. Any other failure, such as a
missing index or a cluster out of reach, raises. Nothing else depends on the check, so a table whose user may only
search works as before.

Source: the docstring of `SearchTable.check_mapping`; PRD-D8 and its tests.

## The result window of OpenSearch

OpenSearch reads at most `index.max_result_window` rows from the start of a search (10,000 by default). Give the table
the index's own value, so the library knows where a page stops being readable:

```python
reports = SearchTable('reports', columns, unique_key='id', max_result_window=50_000)
```

The library does not change the cluster's setting. What a page beyond the window does is in
[rules.md](rules.md#opensearch): the first and the last pages are served, a page in the middle of a larger result is
refused with `page_out_of_range`.

Source: the docstring of `SearchTable`; PRD-C10 and PRD-C12.

## A filter per user: pass it to `fetch`

A table is built once and reused (PRD-A2), and its `base_filter` is fixed when it is built. A filter that differs by
user or tenant goes to `fetch` as `scope`, for that request only. It applies with the `base_filter` to `recordsTotal`,
`recordsFiltered` and the page alike (PRD-F31).

```python
cache = TotalCache()
users = SQLTable(users_table, columns, total_cache=cache)  # built once, at module level


response = await users.fetch(params, session, scope=users_table.c.owner_id == current_user.id, cache_namespace='app')
```

On OpenSearch the scope is a query: `await reports.fetch(params, client, scope={'term': {'owner': user.id}})`, and
`fetch_sync` takes the same keyword. Name a field that keeps the whole value: `keyword`, a number or a boolean. On an analysed `text`
field `term` compares with single words, so a scope of `acme` also shows the rows of `Acme Labs`; a text field the cluster
mapped by itself has the whole value in `owner.keyword`. `None` is the way to pass no limit. An empty mapping on OpenSearch and MongoDB, and
`True` or an `and_()` of nothing on SQL, raise `SchemaError`: each is more often a mistake that shows every row. What says so outright passes: `true()`, `{'match_all': {}}`.

**What is guaranteed.** The library puts each whole limit in parentheses beside the other limit, the user's search and the filters, and changes nothing inside it. No row, count, list, cached entry or value that it puts together gets past one of the two limits.

**What is not: what you join yourself.** Inside your own `and_()`, `not_()` or `where()`, SQLAlchemy and your database decide what the pieces mean, and `text('tenant = tenant')` limits nothing, and nobody is told. So write one `text()` for each limit and pass it alone, or use SQLAlchemy's columns, and try each limit as two users with different rows.

**Also refused, where the library can see it,** with `SchemaError`. It does not find every such mistake:

- SQL text, an operator or a construct of your own with an `OR` beside another condition, as in `and_(text('a OR b'), c)`, which the database reads as `a OR (b AND c)`: write `text('(a OR b)')`. An `OR` in a `CASE` counts too, and any behind a quote or a comment that databases read in different ways (a backslash, `$$`, `#`). It does not find one in a construct that can only be written inside a statement, or one that a listener of your session adds.
- In a `MongoTable`, an `$expr` that is always true: an object (`{'$expr': {'owner': 7}}`) or a list (`$setIntersection`, `$filter`), which MongoDB takes for true also when it is empty. It refuses an object (`$mergeObjects`, `$arrayToObject`), `$allElementsTrue` of a list written out whose every value is true, also an empty one, a `$not` of `False` and a `$jsonSchema` without a rule too. It cannot tell of a field: `{'$expr': '$teams'}` is true for every document that has the list, and `{'$allElementsTrue': ['$approvals']}` for one whose list is empty. Compare: `{'$gt': [{'$size': ...}, 0]}`.
- One name for two values, in the limits, the source, a child table or a full-text pair: SQLAlchemy sends the last value for both. Give each a name of its own, or write the value itself, `docs.c.owner == user.id`. So is one name for two values that are equal to Python alone, as `1` and `True` or one moment in two time zones: both must be of one type and written alike, so a UUID that asyncpg read from the database is another than Python's `uuid.UUID` too. So is one name compared with columns of two types where the two send its value in two forms. Through asyncpg one name beside a `Date` and a `DateTime`, an `Integer` and a `Numeric`, a time with a zone and one without, or a typed value and a `.params()` of a `text()`, which has no type, is refused whatever the value, since PostgreSQL would read it as one of the two at both places and show rows that a limit hides. psycopg does the same with a value given as text, and there nobody is told: give a `Date` and a `DateTime` Python's `date` and `datetime`, not `'2027-01-02 15:00'`, or a name each. A name without a value is refused too. Give no name that ends in `_1` or another number: SQLAlchemy makes such names. Before 2.0.56 and before 2.1.6 it also gives the values of a list of `team` the names of those of a column `team_1`: use a later one.
- A value where a condition should be, as `scope=docs.c.tenant`.
- SQL text that closes a parenthesis it does not open.
- A subquery of one limit over a table that the other limit joins to the source: read an alias of the table there.
- Beside `ChildVectors` or `ChildText`, a limit that joins a table to the source and a subquery or SQL text in any of the limits: read that table in a subquery too, `docs.c.id.in_(select(shares.c.doc_id).where(...))`, or make the join a part of the source.

And to get it right:

- **PostgreSQL through asyncpg: compare with 9999-01-01, not with 9999-12-31, the day many tables use for "no end".** asyncpg sends 9999-12-31, Python's `date.max`, as PostgreSQL's `infinity`, with SQLAlchemy alone too. Where the rows hold the plain day, as SQL, a migration, psycopg or
  another program stores it, `docs.c.until < date.max`, `!=` and `not_in()` **show the open rows that the limit is to hide**, and `==`, `>=` and `in_()` show none, without an error. Write `docs.c.until < date(9999, 1, 1)` for what has ended,
  `docs.c.until >= date(9999, 1, 1)` for what is open; a row without a day is in neither. That is right however the rows were stored, with every driver, and the tests run it. The library answers a limit by the last day as SQLAlchemy sends it, and the log says so once for each table and argument (`datatables_limit_by_the_last_day`). At the other end, `date.min`, compare with `date(2, 1, 1)`: `<` for no beginning, `>=` for a real one. On a `DateTime` column
  the same holds for `datetime.max` and `datetime.min`: compare with `datetime(9999, 1, 1)` and `datetime(2, 1, 1)`, with `tzinfo=UTC` where the column has a time zone. [Which of your rows are hit, and what to write in place of a `coalesce()`](databases.md#asyncpg-sends-the-day-9999-12-31-as-infinity).
- On SQL, give each named value a name that nothing else in your limits and your source uses, best a plain value, as in `docs.c.owner == user.id`, which SQLAlchemy names itself, `owner_1`: use no such name yourself. With SQLAlchemy 2.1 a value that `.params()` gives to a `select()` or a `text()` is sent for every value of that name in the statement; the library refuses the request with `SchemaError` where that would change another one, and where the name is one that SQLAlchemy made. A later SQLAlchemy may no longer tell the library of `.params()`: then it refuses each one that gives a value. It does not see a value that a listener of your session adds, as by `with_loader_criteria()`: name none there, and write the value itself.
- **SQL, a limit by today's date: say whose day it is.** `func.current_date()` is the database's day, by the time zone of its session (on SQLite UTC). For some hours of each day that is not the day of your app or your user, and `docs.c.until >= func.current_date()` then shows the rows of one day too many or too few. Where that matters, give the day as a value in the `scope` of each request: `docs.c.until >= datetime.now(ZoneInfo('Europe/Berlin')).date()`. In a `base_filter` such a value would stay the day on which the table was built.
- Give each request a mapping of its own on OpenSearch and MongoDB. A scope is copied when the request starts to run, and `asyncio.gather` starts later than the loop that filled one mapping for each user.
- **SQLAlchemy drops a condition without a word** in `Doc.shares.and_(Share.user_id == me).any()`: the `and_()` is left out, and every shared document is shown. Write `Doc.shares.any(Share.user_id == me)`.
- Build the scope on the server, from the authenticated user, never from the request's parameters: a scope taken from
  the request lets a client choose another user's rows. A DataTables fixed search (`search.fixed()`) is no scope
  either: the page sets it in the browser and the request carries it, so a user can change or drop it. The library
  answers it as one more search (PRD-F46).
- A scope is written in the terms of the stored fields, as `base_filter` is, so column hooks (`search_value`, `field=`,
  `IndexColumn.text`) do not apply to it. On SQL it is a condition on the source's columns.
- On SQL, use the columns of the very object the table was built on: of an alias the alias's, of
  `rows = select(...).subquery()` those of `rows.c`, not those of the table inside it. To limit by another table, read
  its keys in a subquery: `docs.c.id.in_(select(shares.c.doc_id).where(shares.c.user_id == user.id))`. The `select()` must
  name the source nowhere, at any depth: run alone, it lists the keys that user may see. For a key of several columns
  use one `tuple_(...).in_(select(...))`, not an `in_()` for each column. SQL Server has no such form: use an `exists()` that compares every column of the key, as below.
- An `exists()` does the same where its own `where()` compares with a column of the source:
  `exists().where(shares.c.doc_id == docs.c.id, shares.c.user_id == user.id)`. **Without that it holds for every row or
  for none, and nothing refuses it.** A user with whom one row is shared then sees every row. It is so where the
  `exists()`
    - compares with the table inside the source (`docs.c.id` where the source is `rows`);
    - is a relationship's `.any()` or `.has()` over such a source, as `Doc.shares.any(...)`, or an association proxy over one, as `aliased(Doc, rows).owner_name == 'ann'`, or over a plain `aliased(Doc)`: use `in_()` instead;
    - names the source in its `join()` or `select_from()`;
    - compares with the source only in another subquery inside it;
    - reads a `lateral()` and compares none of the lateral's columns with the source.
- A scope or `base_filter` on another table that nothing joins to the source raises `SchemaError`, since the database
  would pair each row with every row of that table. Another table is joined only by a condition that must hold and is
  one comparison (`==`, an order, `between()`, `is_()`, a pattern), each side of which reads exactly one table:
  `and_(profiles.c.user_id == users.c.id, profiles.c.team == 7)`, where the other table holds one row for each of
  yours. An `or_()` joins what each of its parts does, and a table function such as `func.json_each(docs.c.tags)` is
  joined to what its arguments read. Nothing else is a join: not `!=`, `not_()` of an equality, `in_()`, a function over both
  tables, `.op(...)`, PostgreSQL's array, JSONB and range operators, or `text()`. Write such a condition in an
  `exists()`, with the source's own columns. Where the `base_filter` joins the table already, a
  scope names its columns directly, as SQLAlchemy refuses an `exists()` over it.
- A subquery that hides rows, `not_in(select(...))` or `~exists()`, and reads two tables or more must use an alias of each one that the source or the
  `base_filter` reads too. SQLAlchemy ties the table itself to the statement's own, so the subquery sees one
  joined row in place of all and can hide too little: for a table over `docs.join(users)`, `u = users.alias()`, then
  `docs.c.id.not_in(select(shares.c.doc_id).where(shares.c.user_id == u.c.id, u.c.name == 'ann'))`. The chunks of `ChildVectors` and `ChildText` need none, but in a subquery that you
  tie to them yourself, by `correlate(...)` or `correlate_except(...)`: read an alias of the chunks there.
- `Doc.__table__` holds every row: a tenant or soft-delete filter that your session adds to each `select(Doc)`, by `with_loader_criteria()` in a `do_orm_execute` listener, does not reach it. Build the table on `select(Doc).subquery()`, or write the filter as a `scope`. The option on the subquery itself, `select(Doc).options(with_loader_criteria(...)).subquery()`, does nothing: SQLAlchemy reads options of the outermost statement alone. A `before_execute` listener that changes only a statement's outer `WHERE` misses the counts and the lists, which read a subquery. With such a listener a table keeps nothing in its cache; with a `scope` it does.
- A scope chooses rows of the table, not chunks. With `ChildVectors` or `ChildText`, a user who may see a document is
  shown its nearest chunk and finds it by the words of every chunk. Where chunks of one document have different readers, make the source and the chunk
  table subqueries over what every user of the table may read, or build a table for each group of readers.
- The check finds a table that nobody joined. It does not judge the join: `archive.c.tenant == docs.c.id * 0 + 7` passes
  and limits nothing. So test a scope with two users. Python's own `and` between
  two conditions keeps only one of them, unseen: write `and_()`. `text()` and the tables a subquery reads are not checked.
- `DjangoTable` takes a QuerySet, which joins through the model's relations. SQL text in it (`extra()`, `RawSQL`) is not checked: name the table of each column (`app_order.tenant`), as a joined one may have a column of the same name, and only tables that the QuerySet itself joins, by a filter or `select_related()`, and tie a
  table of `extra(tables=...)` to the model's own. A query on `SearchTable` or `MongoTable` reads the one index or collection.
- For a list that may be empty, such as a user's teams, use what matches nothing then: `docs.c.team_id.in_(teams)`,
  `team__in=teams` on Django, `{'terms': {'team': teams}}`, `{'team': {'$in': teams}}`. One of no conditions, `or_(*[])`
  or a `bool` query of an empty `should`, shows every row, so it raises `SchemaError` where the library sees it.
- With a query builder the library cannot see an empty list. The builder removes it, and what is left (`{'bool': {}}`, or
  the other clauses alone) limits nothing or, inside an "or", admits everything, which raises `SchemaError` where the empty part is still there. On Django an empty list of `Q()` objects
  joined by `|` is no filter. Test the list before you build "one of" from it, or write it as `terms`, which matches nothing
  for an empty one.
- Decide what a user without a tenant sees before you build the scope. A `None` in it is a value: `users.c.tenant == None`, `filter(tenant=None)` and
  `{'tenant': None}` show the rows that have no tenant, and MongoDB those without the field too. `{'term': {'tenant': None}}` is refused by the cluster, and a `range` with `None` for a bound by the table.
- Write the case without a limit as `None`: `scope=None if user.is_admin else {'tenant': user.tenant}`. **Never write a scope with `and`:** `scope=user.tenant and {...}` is `None` for a user whose tenant is `None`, which is no
  limit and shows every row, on every table. Where the tenant is `''`, it raises `TypeError` on OpenSearch and MongoDB. On SQL a scope
  of `False` shows no row, and one of `True`, as `user.is_admin or docs.c.tenant == user.tenant` gives, raises `SchemaError`.
- The total cache keeps a total per scope (the docstring of `TotalCache`), so one shared cache stays right; set its
  `max_entries` to at least the number of users, as above. Pass only values that are the same on each request: a
  `datetime.now()` never finds its total again, and one entry is stored for each request until `max_entries` (the
  cache stays bounded); a value with no exact text (above) is counted each time.
- A table per request still works, and is needed only when the columns differ per user: building a table opens no
  connection and makes no request.

## Rows found by meaning: the table runs the search

On PostgreSQL with pgvector, a table whose rows hold their own vectors runs the search itself. Declare the vector
column once, and pass the vector of the user's words to `fetch` or `fetch_sync` as `query_vector`: the rows are the
`top_k` nearest to it among those the `base_filter`, the `scope` and every filter of the request leave, and with no
column order in the request they come nearest first (PRD-F49, PRD-O10). The filters apply inside the search, so a
narrow filter still shows up to `top_k` rows, where a list of keys found beforehand (the next section) keeps only the
listed rows that pass it. The library runs no model and needs no pgvector Python package:

```python
from datatables_backend import Column
from datatables_backend import VectorSearch
from datatables_backend.sqlalchemy import SQLTable

documents = SQLTable(
    documents_table,  # a Table whose column `embedding` is a vector(1536) in the database
    [Column('id'), Column('title')],
    vector_search=VectorSearch('embedding', 1536),  # cosine, top_k=100, max_exact_rows=None (10,000)
)
```

`VectorSearch(field, dimensions, *, distance='cosine', top_k=100, max_exact_rows=None, extension_schema=None,
vector_type='vector', distance_column=None, candidates=None)` names the vector column as a column's `field` names its own (it is never
shown), its length, and the distance its index is built for: `'cosine'`, `'l2'` or `'inner_product'`, pgvector's
`<=>`, `<->` and `<#>`; `distance_column` names a row field for each row's distance
([below](#the-distance-and-the-nearest-chunk-in-the-rows)). A declaration that breaks a
rule raises when it is built (PRD-D25). The column's SQLAlchemy type does not matter (pgvector's `Vector`, a
reflected column, a type of your own): the library binds the query vector as text cast to pgvector's type.
`DjangoTable` takes the same `vector_search=` ([on Django](django.md)). The route, which expects the page to send
`order: []` (the steps below):

```python
from typing import Annotated, Any

from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession

from datatables_backend.fastapi import DataTablesParams

MAX_SEARCH = 255  # the most characters the library takes in a search text (PRD-F14)


@app.post('/documents/table')
async def documents_route(
    params: DataTablesParams,
    session: Annotated[AsyncSession, Depends(get_session)],
    tenant: Annotated[int, Depends(current_tenant)],  # from the authenticated user, never from the request
) -> dict[str, Any]:
    scope = documents_table.c.tenant_id == tenant
    text = params.search.value.strip()
    if not text or len(text) > MAX_SEARCH:
        # No word: the table as it is. Too long: nothing is embedded, and fetch answers value_too_long
        return (await documents.fetch(params, session, scope=scope)).to_dict()
    vector = await embed(text)  # the app's model: 1,536 floats, a list or a NumPy array
    params.search.value = ''  # the vector answers the text: do not also match it against the columns
    return (await documents.fetch(params, session, scope=scope, query_vector=vector)).to_dict()
```

`fetch_sync` takes `query_vector` alike. As with a list of keys (the next section), each step is easy to miss:

- **Bound the text before it is embedded**, and pass no vector when it has no word: `fetch` cannot protect the call
  of the model, which runs before it. A text past the bound goes to `fetch` unchanged, which answers
  `value_too_long`.
- **Clear `params.search.value`**: the library matches the search text as always (PRD-F1), so a text left in place
  would also have to match the columns, and rows found by meaning alone would drop out.
- **Where the page lets the user choose** between matching words and meaning, embed only when it asks for meaning, and
  leave the text as the search value otherwise. SvelteDT's Match select sends one more request parameter,
  `mode=meaning`, only for meaning; the route reads it as it reads its own parameters.
- **Nearest first needs a request without an order.** DataTables sends `[[0, 'asc']]` on every request, which orders
  the nearest rows by the first column: set `order: []` on the page, or `params.order = []` in the route to keep the
  nearest first whatever the page sends. A click on a header then orders the nearest rows by that column (the
  next section's steps say how DataTables and SvelteDT clear an order again).
- **The vector has the declared length**, and its elements are finite real numbers. The app's mistakes raise
  `TypeError` or `ValueError` before anything is queried, and the message never quotes the vector: another length
  than `dimensions` (a model changed, the declaration not), text, a nested list, or a zero vector under cosine. Every
  rule is in PRD-F49.

How many rows, and how exact:

- **`top_k`** (1 to 1,000) is the most rows one request keeps: `recordsFiltered` is their number, never more, and the
  pages run through them. A user sees other rows by narrowing the filters, which the nearest rows are then drawn
  under; an app whose users page further declares a larger `top_k`.
- **`max_exact_rows`** (unset by default, which means 10,000) decides how the nearest rows are found. When at most that
  many rows with a vector match the request's filters, every one of them is measured and sorted: the answer is exact,
  and needs no vector index (PRD-C21; with an index serving the filters, under about 40 ms at 10,000 matching rows,
  [decision 029](decisions/029-search-by-meaning.md)). Above it, a request without a filter is answered by the
  vector index, which is fast and may miss some of the true nearest rows.
- **Filters.** An index applies a filter after its search, so when a user filters by a category about another subject
  than the words they search for, it can return a full page of wrong rows. Leave `max_exact_rows` unset, and above 10,000
  matching rows a request with a filter (a scope and the base filter are filters too) takes the 1,000 rows nearest
  without it and keeps those that pass; when they are fewer than `top_k`, or `top_k` is above 100, every matching row
  is measured, up to 500,000. The first takes about 15 ms at 768 dimensions; the second 0.2 s at 100,000 matching
  rows and about 1 s at 500,000, with PostgreSQL's two default parallel workers, a time that grows with the dimensions too. Above 500,000 the index
  answers alone, and a WARNING says so (below). A number you set yourself is the only bound: above it the index answers every request, filtered
  or not, with nothing logged; `max_exact_rows=10_000` is how 2.5.0 answered. Set one when you would rather have a fast page than the right one, or one above 500,000 when you accept the time.
  A source that is no `Table` (a select, a join) counts as filtered, whatever it holds. A filter inside a database view is not seen: declare it as `base_filter` instead
  ([the entry](databases.md#a-filter-far-from-the-query-can-fill-the-page-with-wrong-rows)).
- **The index.** Above `max_exact_rows`, create the index for the declared distance, or each request reads and sorts
  every matching row: `CREATE INDEX ON documents USING hnsw (embedding vector_cosine_ops);` (`vector_l2_ops` for `'l2'`,
  `vector_ip_ops` for `'inner_product'`). A filtered request reads its 1,000 rows only through an index without a WHERE
  clause; a partial one (`WHERE tenant_id = 7`) serves only above 500,000 matching rows, or above a `max_exact_rows` you
  set, and until then every matching row is measured. An index holds at most 2,000 dimensions
  ([the entry](databases.md#pgvector-the-versions-the-library-takes-and-the-bounds-it-checks)).
- **More dimensions: half precision.** An index in `halfvec` holds up to 4,000 dimensions. Declare
  `vector_type='halfvec'`, and either store the column as `halfvec(3072)` with an index under `halfvec_cosine_ops`, or
  keep a `vector(3072)` column and index it as half precision:
  `CREATE INDEX ON documents USING hnsw ((CAST(embedding AS halfvec(3072))) halfvec_cosine_ops);`. The library then
  casts the column and the query vector to `halfvec(3072)`, the form that index serves, and refuses a query-vector
  element above halfvec's 65,504 before anything is sent. A `halfvec` column under the default `'vector'` answers too,
  as pgvector casts the query vector to `halfvec`, but such an element then fails in the database; the check below
  names the fix.
- **pgvector before 1.0.0 needs one setting**, a setup step, not a fix for a rare case: at 0.8.x's defaults, which
  managed services ship, the index answers at most 40 rows (`hnsw.ef_search`), so with the default
  `top_k` of 100 every request above `max_exact_rows` that the index answers raises `SchemaError`, and every filtered one
  is measured row by row, where most of a search's own category could be served in about 15 ms. Turn the setting on
  for the database (as its owner; `app` stands for its name) or for the role the app logs in as
  (`ALTER ROLE app_user SET ...`), in two statements of one session, then reconnect:

  ```sql
  SELECT CAST('[0]' AS vector);  -- extensions.vector with extension_schema='extensions'
  ALTER DATABASE app SET hnsw.iterative_scan = relaxed_order;
  ```

  Until a session has used the vector type, PostgreSQL refuses the setting to a role without superuser. The check
  below, and the error itself, give both statements with your role's and database's names.

  Choose `relaxed_order`, on pgvector 1.0.0 too, whose default `strict_order` cannot give back a nearer row it finds
  late and loses nearest rows (the check below warns of it). The setting also applies to the app's own vector
  queries, whose rows then come slightly out of distance order: sort them again by the distance, as the library sorts
  its own ([the entry][databases-iterative-scan] gives the figures, and when a request still comes back short). The
  library sets no pgvector setting itself.

Check the declaration once, at start-up, as the next lines do; nothing else depends on it:

```python
async with engine.connect() as connection:  # check_vector_search_sync on a sync Connection or Session
    if not await documents.check_vector_search(connection):
        ...  # it logged a WARNING: a missing or unchecked index costs speed; requests still work
```

On PostgreSQL it reads only the catalogue and the settings; on SQLite and DuckDB it reads every row of the table
([below](#on-sqlite-with-sqlite-vec)), so at start-up it costs a full scan there, and on Oracle the catalogue and,
for a flexible column, every row ([below](#on-oracle)), and on MariaDB and SQL Server the catalogue
([below](#on-mariadb), [below](#on-sql-server)). One `SchemaError` lists everything by which a request can raise: a
database other than PostgreSQL, SQLite, DuckDB, Oracle, MariaDB or SQL Server 2025, no pgvector or one before 0.8.0,
the extension in another schema than `extension_schema` (or, with none declared, in one the search_path does not
reach), a vector column that is missing, of other dimensions or of a type neither `vector_type` takes, and both iterative scans off, with the statements above. The last is reported
whatever the table's size and index, so on 0.8.x it fails while a small table's requests still work: they raise only
once more than `max_exact_rows` rows match a request that the index answers. One WARNING on the `datatables_backend` logger,
`datatables_vector_search_check`, names each finding that costs speed or that it could not check: no index on the
column, an index for another distance, an index whose own iterative scan is off while the other's is on, an HNSW index
under `strict_order`, with `max_exact_rows` unset and a `top_k` up to 100 a key the database does not hold unique or a table others
inherit from ([the entry](databases.md#a-filter-far-from-the-query-can-fill-the-page-with-wrong-rows)), a `halfvec` column under `'vector'`, a column declared without dimensions, a source that is no
table (a join, a select, an alias) or a view. It returns `False` exactly when it logged a WARNING, and `True` when it found nothing (PRD-D25). `DjangoTable`
has the same check, which takes a QuerySet ([on Django](django.md)).

While the app runs, three WARNINGs on the `datatables_backend` logger tell of a page that is not what it seems:

- `datatables_nearest_rows_short`, an index answer above the bound with fewer than `top_k` rows (PRD-C21).
- `datatables_nearest_rows_approximate`, on PostgreSQL a full answer to a filtered request that more than 500,000
  rows with a vector match, on a table that leaves `max_exact_rows` unset: where an index on the column gave it, under a filter
  far from the query most of its rows can be wrong; where none can, PostgreSQL sorted every row and it is exact. Its `extra` holds `vector_field`, `max_exact_rows`, `top_k`, `rows`, `cause` (`filtered`), under
  child vectors `drawn`, and `fix`, what to do: narrow the rows, or set `max_exact_rows` above the rows the filter
  leaves. On Elasticsearch the same record tells of a filtered request that more than 10,000 documents match, and with the `cause` `refused`, and no `rows`, of one whose documents
  Elasticsearch would not score, as on a cluster that refuses scripts; `error` then holds the engine's type of any other error ([below](#on-opensearch-and-elasticsearch)).
- `datatables_nearest_rows_lost`, nearest rows the page could not find again by the key
  ([the entry](databases.md#a-nearest-row-the-page-cannot-find-again-is-logged-as-lost)).

### On SQLite with sqlite-vec

The same declaration runs on SQLite once the [sqlite-vec](https://github.com/asg017/sqlite-vec) extension is loaded on
each connection, so one table serves PostgreSQL in production and SQLite in the app's tests. The vector column is a
BLOB of `dimensions` float32 values in the machine's byte order, one vector per row
(`struct.pack(f'{len(vector)}f', *vector)`, or a NumPy array's `.astype('float32').tobytes()`). The app installs
`sqlite-vec` and loads it; the library imports nothing of it:

```python
import sqlite_vec
from sqlalchemy import create_engine, event
from sqlalchemy.ext.asyncio import create_async_engine

engine = create_engine('sqlite:///app.db')


@event.listens_for(engine, 'connect')
def load_sqlite_vec(connection, _record):
    connection.enable_load_extension(True)
    sqlite_vec.load(connection)
    connection.enable_load_extension(False)


async_engine = create_async_engine('sqlite+aiosqlite:///app.db')


@event.listens_for(async_engine.sync_engine, 'connect')
def load_sqlite_vec_async(connection, _record):
    async def load(aiosqlite_connection):  # aiosqlite's own connection, whose calls are awaited
        await aiosqlite_connection.enable_load_extension(True)
        await aiosqlite_connection.load_extension(sqlite_vec.loadable_path())
        await aiosqlite_connection.enable_load_extension(False)

    connection.run_async(load)
```

The async engine needs a listener of its own: SQLAlchemy hands it an adapted connection, on which the sync listener
fails, and `sqlite_vec.load()` on aiosqlite's connection never awaits its call, so the first request fails with
`no such function`. A Python whose `sqlite3` cannot load extensions has no `enable_load_extension`; macOS's own
`/usr/bin/python3` is one, while the builds uv, pyenv and Homebrew install can.

What differs from PostgreSQL ([the limits](differences.md#search-by-meaning)):

- **Every answer is exact.** sqlite-vec has no index for it, so each request measures every row the filters leave,
  and `max_exact_rows` has no effect. Warm, that is about 0.1 s at 100,000 rows of 768 dimensions and 1.2 s at
  1,000,000; from a cold disk it is several times that, and more under a filter SQLite serves by an index
  ([decision 030](decisions/030-search-by-meaning-on-sqlite.md#time)).
- **Two distances**, `'cosine'` and `'l2'`. `'inner_product'`, `extension_schema` and `vector_type='halfvec'` raise
  `SchemaError` at the first request with a query vector, and `check_vector_search` raises for them too. Child vectors
  ([below](#over-a-child-table-of-chunks)) and a query text ranked by FTS5 ([below](#fused-with-a-full-text-ranking))
  run as on PostgreSQL.
- **A stored value that is no vector of the declared length** (another length, a number, a text that is no JSON array
  of `dimensions` numbers) fails every request whose filters keep its row, with the extension's own error ([the
  entry][databases-sqlite-vec] lists them); a JSON array text of the right length is read as a vector. Run
  `check_vector_search` after loading data: it counts every value that is no BLOB of the right length, texts included,
  over the whole table, and gives the condition that finds them. A row whose vector is NULL, the zero vector under
  cosine, or one with a NaN element under either distance takes no part.
- **The database's error carries the statement's bound values**, the filter values and the query vector included, as
  every SQLAlchemy error does: create the engine with `hide_parameters=True` where such errors reach a log.

`DjangoTable` raises for a query vector on every database but PostgreSQL: answer such a table with `SQLTable`.

### On DuckDB

The same declaration runs on DuckDB with no extension: DuckDB 1.1 or later computes the three distances in its core.
The vector column is a list or an array of FLOAT or DOUBLE (`embedding FLOAT[768]`, or `FLOAT[]`, `DOUBLE[768]`,
`DOUBLE[]`), whose SQLAlchemy type does not matter (`ARRAY(Float)` serves). The library casts it and the bound query
vector to `FLOAT[dimensions]`. What differs from PostgreSQL ([the limits](differences.md#search-by-meaning)):

- **Every answer is exact**, and `max_exact_rows` has no effect: about 0.09 s warm at 1,000,000 rows of 768 dimensions
  ([decision 034](decisions/034-search-by-meaning-on-duckdb.md)).
- **All three distances** run, and child vectors, a query text and the row fields run as on PostgreSQL;
  `extension_schema` and `vector_type='halfvec'` raise `SchemaError`.
- **A stored value that is no vector of the declared length** (a NULL element, a list of another length, a DOUBLE
  beyond FLOAT's range) fails every request whose filters keep its row with DuckDB's own error: run
  `check_vector_search_sync` after loading data, which counts them over the whole table and gives the condition that
  finds them.
- **Only `fetch_sync`** runs, as DuckDB has no async driver ([the entry](databases.md#only-fetch_sync-runs)).

### On Oracle

The same declaration runs on Oracle Database 23.4 or later through python-oracledb (`oracle+oracledb://` for
`fetch_sync`, `oracle+oracledb_async://` for `fetch`), with no extension: Oracle computes the three distances with
`VECTOR_DISTANCE`. The vector column is a dense `VECTOR` of FLOAT32 values (`embedding VECTOR(768, FLOAT32)`), or a
flexible one (`VECTOR(*, *)`) holding such vectors; its SQLAlchemy type does not matter (`LargeBinary`, or the
`NullType` SQLAlchemy 2.0 reflects it as, serves). The library binds the query vector as one `array('f')`, which
python-oracledb sends as a VECTOR, so a vector of any length is one bound value. What differs from PostgreSQL
([the limits](differences.md#search-by-meaning)):

- **Every answer is exact** while `max_exact_rows` is unset, with any vector index on the column: about 0.94 s warm
  at 1,000,000 rows of 768 dimensions, 0.026 s under a filter that keeps 1 row in 50 through an index on its column
  ([decision 035](decisions/035-search-by-meaning-on-oracle.md)).
- **`max_exact_rows` asks for the vector index.** Set it (`max_exact_rows=10_000`) on a table with an HNSW index, and
  above that many matching rows a request without a filter takes the index's answer: 9 ms instead of about 0.5 s at
  140,000 rows, with 99.8% of the true nearest 100 on the mean and 94% at worst. A request with a filter takes the 1,000
  rows nearest without it and keeps those that pass, in about 40 ms; when they are fewer than `top_k`, `top_k` is above
  100, or the column has no HNSW index, every matching row is measured, at every size. An IVF index is not recommended:
  it answers only the requests without a filter, and misses more ([decision
  036](decisions/036-indexes-on-oracle-mariadb-and-sql-server.md)).
- **What nothing tells you.** An HNSW index of another distance, or one that a restart left unloaded, raises no error:
  the rows are right, but each request above `max_exact_rows` then measures the whole table, a filtered one of `top_k` up
  to 100 before its filter applies, which can cost far more than its matching rows do. Run `check_vector_search`, which
  warns where the column has no HNSW index, and read a draw's plan to see the rest
  ([the entry](databases.md#every-statement-ordered-by-a-distance-asks-for-fetch-exact-as-a-plain-fetch-first-takes-a-vector-index)).
  A `Table` that names a database view counts as unfiltered: above `max_exact_rows` its rows are the index's answer
  under the view's condition, so declare that condition as `base_filter` instead. Of rows at one distance at the cut,
  the index chooses, not the key.
- **One declaration on both databases.** A `max_exact_rows` you set is not the same promise on PostgreSQL and on Oracle:

  | Above a `max_exact_rows` you set | PostgreSQL | Oracle |
  |---|---|---|
  | no filter | the index's answer | the index's answer |
  | a filter, `top_k` up to 100 | the index's answer, which can miss most of the nearest rows | the 1,000 nearest that pass, else exact |
  | a filter, `top_k` above 100 | the index's answer, as above | exact |

  Oracle's is the safer one, and slower where the 1,000 rows do not suffice: its exact answer has no upper limit of rows.
  PostgreSQL's is what the option has meant there since 2.1. Left unset, PostgreSQL protects a filtered request up to
  500,000 matching rows, and Oracle answers all exactly.
- **All three distances** run (`'inner_product'` as Oracle's `DOT`, the inner product negated), and child vectors, a
  query text and the row fields run as on PostgreSQL; `extension_schema`, `vector_type='halfvec'` and a table on
  SQLAlchemy's cx_Oracle dialect raise `SchemaError`.
- **A column of another format** (FLOAT64, INT8, BINARY), a sparse one, and, in a flexible column, a stored value of
  another length or format fail every request whose filters keep the row with Oracle's own error: run
  `check_vector_search` after loading data. It reads the column's type in `ALL_TAB_COLUMNS` and, for a flexible column,
  counts such values over the whole table and gives the condition that finds them.
- **A query text** is ranked by the app's `FullTextSearch` callable. Over an Oracle Text index, `CONTAINS` and `SCORE`
  rank it, given each word in braces ([the recipe](databases.md#oracle-text-ranks-a-query-text-by-contains-and-score-given-each-word-in-braces)).

### On MariaDB

The same declaration runs on MariaDB 11.7 or later, with no extension: MariaDB computes cosine and l2 with
`VEC_DISTANCE_COSINE` and `VEC_DISTANCE_EUCLIDEAN`. A `mariadb+` URL (`mariadb+pymysql://`, `mariadb+mysqldb://`,
`mariadb+aiomysql://` for `fetch`) and a `mysql+` one on a MariaDB server serve alike: a request with a query vector
learns the server from its first connection. The vector column is a `VECTOR(n)` (`embedding VECTOR(768)`), and SQLAlchemy
cannot reflect a table that has one: declare the table, the vector column in any type (`LargeBinary` serves), or
reflect it as [the entry](databases.md#a-search-by-meaning-reads-a-vectorn-column-which-sqlalchemy-cannot-reflect)
shows. The library binds the query vector as one JSON array text, which `VEC_FromText` reads. What differs from
PostgreSQL ([the limits](differences.md#search-by-meaning)):

- **Every answer is exact**, and `max_exact_rows` has no effect: about 0.39 s warm at 100,000 rows of 768 dimensions,
  0.008 s under a filter that keeps 1 row in 50 through an index on its column, and several seconds at a million
  ([decision 037](decisions/037-search-by-meaning-on-mariadb.md)). MariaDB's vector index serves no request of the
  library's; it can fill a filtered page with wrong rows
  ([#692](https://github.com/hniedner/datatables-backend/issues/692)).
- **Cosine and l2** run, and child vectors, a query text and the row fields run as on PostgreSQL;
  `distance='inner_product'` (MariaDB has no function for it), `extension_schema` and `vector_type='halfvec'` raise
  `SchemaError`.
- **A column of other dimensions** gives every distance as NULL, so each request answers no row, with no error: run
  `check_vector_search` after creating the table. It reads the column's type in `information_schema.COLUMNS`. A stored
  value cannot be malformed, as MariaDB refuses NaN, infinity and another length when it stores one.
- **A query text** is ranked by the app's `FullTextSearch` callable over MariaDB's SQL (`INSTR`, `REGEXP_INSTR`);
  MariaDB's own `MATCH ... AGAINST` was not tested.

### On SQL Server

The same declaration runs on SQL Server 2025 or later, with no extension: SQL Server computes every distance with
`VECTOR_DISTANCE` (`'inner_product'` as its `dot`, the inner product negated). The vector column is a `VECTOR(n)` of
float32 values (`embedding VECTOR(768)`), which SQLAlchemy reflects as `VARBINARY`; its declared or reflected type is
never read, so declare it in any type (`LargeBinary` serves) or reflect the table. The library binds the query vector
as the text of one JSON array, cast to `NVARCHAR(MAX)` and then to `VECTOR(n)`, so a vector of any length is one bound
value ([the entry](databases.md#the-query-vector-is-bound-as-json-text-cast-through-nvarcharmax)). CI runs pyodbc and
aioodbc (`fetch`) with ODBC Driver 18. What differs from PostgreSQL ([the limits](differences.md#search-by-meaning)):

- **Every answer is exact**, and `max_exact_rows` has no effect: about 71 ms warm at 100,000 rows of 768
  dimensions, and 10 ms under a filter that keeps 1 row in 50 through an index on its column
  ([decision 038](decisions/038-search-by-meaning-on-sql-server.md)). SQL Server's vector index filters after its
  search, so the library writes no statement for it ([decision 036](decisions/036-indexes-on-oracle-mariadb-and-sql-server.md)).
- **Every distance** runs, and child vectors, a query text and the row fields run as on PostgreSQL. More than 1,998
  `dimensions` (the most a `VECTOR` holds), `extension_schema` and `vector_type='halfvec'` raise `SchemaError`
  before any statement; a float16 column (a preview) is reported by `check_vector_search`.
- **A server without vectors** (SQL Server 2022 or earlier) raises `SchemaError` naming SQL Server 2025, before any
  statement reads the table; Azure SQL and SQL database in Fabric are not refused, and not tested
  ([the entry](databases.md#a-search-by-meaning-needs-sql-server-2025-and-sql-server-2022-is-refused)).
- **The page's keys** are bound as one JSON array that `OPENJSON` reads in the key column's type, so a draw of 1,000
  keys is one statement, whose text is the same for any number of keys, and which seeks the key's index, in any
  collation. A query
  text alone reads its keys back through an `IN` list, as before.
- **A query text** is ranked by the app's `FullTextSearch` callable over SQL Server's SQL (`CHARINDEX`); SQL Server's
  own full text (`CONTAINS`, `FREETEXTTABLE`) was not tested, and there is no recipe for it.

### Over a child table of chunks

A document split into chunks keeps one vector per chunk in a table of its own. Declare that table and the column
that holds the document's key with `ChildVectors`; `VectorSearch`'s `field` then names the chunk table's vector
column, and a document's distance is that of its nearest chunk:

```python
from datatables_backend.sqlalchemy import ChildVectors

documents = SQLTable(
    document,
    [Column('id'), Column('title')],
    vector_search=VectorSearch('embedding', 1536),
    child_vectors=ChildVectors(chunk, 'document_id'),
)
```

Requests and their filters are the documents', as without chunks, and `recordsFiltered` counts documents. Up to
`max_exact_rows` chunks with a vector under a request's filters the nearest documents are exact. Above it, a filtered
request is answered from the 1,000 nearest chunks or exactly, as over a table's own vectors; where the index answers, one draw takes
`max_exact_rows` chunks it serves and ranks the documents among them; when those chunks hold fewer than `top_k`
documents (a few long documents near the query), the documents found are kept and the WARNING
`datatables_nearest_rows_short` gives `cause` `capped`. A larger `max_exact_rows` then finds more, at the cost of a
larger draw (PRD-D26). `check_vector_search` checks the chunk table's column and index. `DjangoTable` names the chunks
by a path across the reverse foreign key, `VectorSearch('chunks__embedding', 1536)` ([on Django](django.md)).

On SQLite with sqlite-vec the same declaration measures every chunk with a vector that the request's documents have,
at every size, so `max_exact_rows` has no effect and no draw is capped. It needs no index: unfiltered at 1,000,000
chunks of 768 dimensions a request took 1.3 s warm. An index on the chunk table's document key speeds up a filter that
leaves few documents (52 ms against 574 where 3% of them were left), and costs more unfiltered (1.8 s;
[decision 031](decisions/031-child-vectors-and-full-text-on-sqlite.md#the-child-shape)). `check_vector_search` counts
the malformed vectors of the chunk table.

On OpenSearch and Elasticsearch the chunks are a `nested` field of each document. Name it with `nested_vectors`, and
the vector field by its full path in it:

```python
documents = SearchTable(
    'documents',
    [IndexColumn('id', text='keyword'), IndexColumn('title', text='text')],
    unique_key='id',
    vector_search=VectorSearch('chunks.embedding', 1536),
    nested_vectors='chunks',
)
```

A document is ranked by its nearest chunk, with the request's filters on the document's own fields. The engines count
documents, so a draw holds `top_k` of them whenever that many match, and there is no capped draw; a document without
chunks is never among the nearest rows, though a query text beside the vector can still find it by its words. On
OpenSearch before 3.5.0 such a table finds no row under any filter other than exact values: a search text, a range or
a test for a value finds nothing, its `base_filter` and scope included, and `check_vector_search` says so; use 3.5.0 or
later. On
Elasticsearch `nested_vectors` tells `check_vector_search` what the mapping must hold, and a request with a filter that at most `max_exact_rows` chunks match
(10,000 by default) is then answered exactly; the check raises on OpenSearch, where a nested field without it finds no row ([the
entry](databases.md#a-nested-vector-field-needs-nested_vectors-or-every-search-by-meaning-finds-nothing)).

### The distance and the nearest chunk in the rows

On SQL each row can show its distance to the query vector, and the columns of its nearest chunk:

```python
documents = SQLTable(
    document,
    [Column('id'), Column('title')],
    vector_search=VectorSearch('embedding', 1536, distance_column='distance'),
    child_vectors=ChildVectors(
        chunk, 'document_id', columns=[Column('chunk_text', field='text'), Column('page')], unique_key='position'
    ),
)
```

Every row of every answer then carries `distance`, `chunk_text` and `page`, so a client's columns always find their
data: under a query vector the distance as the declared distance defines it (the cosine distance, the L2 distance,
the inner product negated) and the columns of the nearest chunk with a usable vector, the lower `unique_key` on a tie;
each `None` for a request without a query vector and for a row without a usable vector. A distance that is no finite
number is `None` while the nearest chunk's columns stay. A row only a query text found carries its own distance and
nearest chunk too. `unique_key` needs to be unique only among one document's chunks; without it the chunk table's
primary key decides, when it is one column. A table's own vector column takes `distance_column` alone. `row_hooks`
see the fields.

The fields are no columns of the request: list them in the client as columns that only render, with
`orderable: false`, and leave them out of SearchBuilder, SearchPanes and ColumnControl; a request that sorts or
searches by one is refused, as for any name the table does not declare. `DjangoTable` takes `distance_column`, and the
chunk columns as `nearest_child_columns` by their path (`chunks__text`), with a `Q` over the chunks that bounds the
chunks ranked and shown alike, `nearest_child_filter` ([on Django](django.md)).

They are read in one more statement once the page is read, for its rows alone, each row ranked once; a row deleted
or left without a vector between the two statements shows `None`, and one embedded again its new distance. Without an index on the chunk table's document key that statement reads the
whole chunk table, once a page: at 1,000,000 chunks of 768 dimensions and a page of 100, 600 ms more a request on
SQLite and 27 to 39 ms on PostgreSQL, against 16 ms and 3 ms with the index ([decision
033](decisions/033-the-nearest-childs-columns.md)).

On OpenSearch and Elasticsearch `NestedVectors` names the nested field with the nearest chunk's columns, each by its
full path, as the vector field is:

```python
from datatables_backend.opensearch import NestedVectors

documents = SearchTable(
    'documents',
    [IndexColumn('id', text='keyword'), IndexColumn('title', text='text')],
    unique_key='id',
    vector_search=VectorSearch('chunks.embedding', 1536, distance_column='distance'),
    nested_vectors=NestedVectors(
        'chunks', columns=[Column('chunk_text', field='chunks.text'), Column('page', field='chunks.page')]
    ),
)
```

The scope chooses documents here too: a scope on a field of the chunks, `nested` in form, shows a document one of whose chunks passes, with its nearest chunk whoever may read it. Where the chunks of one document have
different readers, keep each reader's in an index or a document of its own. The rows carry the fields as on SQL; a tie in distance goes to the chunk stored first, and no `unique_key` is
declared. They are read by one `script_score` search of the page's documents after the page's, which needs inline
scripts on the cluster ([the entry](databases.md#the-row-fields-of-a-search-by-meaning-need-inline-scripts)). The
distance comes back in single precision, from the stored vectors, so on an index that quantizes them it can differ
from the one the draw ranked by. The chunk columns cost most of that search: 11 to 167 ms for a page of 100 documents
of 20 chunks each, 1.1 to 1.7 s for 1,000 ([the differences](differences.md)); a table that shows the distance alone
pays a few ms.

### On OpenSearch and Elasticsearch

A `SearchTable` over an index with a `knn_vector` field (OpenSearch) or a `dense_vector` field (Elasticsearch) takes the same declaration, and `fetch` and `fetch_sync` the
same `query_vector`; the route above works with the client in place of the session and the scope written as a query,
`{'term': {'tenant_id': tenant}}`. Declare `distance` as the mapping
ranks: on OpenSearch `'cosine'` for the space `cosinesimil`, `'l2'` for `l2`, `'inner_product'` for `innerproduct`; on
Elasticsearch `'cosine'` for the similarity `cosine`, `'l2'` for `l2_norm`, `'inner_product'` for `max_inner_product`
or `dot_product`. The library's default is cosine, and OpenSearch's is `l2`, so pass it:

```python
from datatables_backend import VectorSearch
from datatables_backend.opensearch import IndexColumn
from datatables_backend.opensearch import SearchTable

documents = SearchTable(
    'documents',
    [IndexColumn('id', text='keyword'), IndexColumn('title')],
    unique_key='id',
    vector_search=VectorSearch('embedding', 768, distance='l2'),  # the mapping's dimension and space_type
)
```

A `distance` the mapping contradicts goes unnoticed without the check below: the mapping's space ranks the documents, but for the exact answers of
Elasticsearch (below), which the declared distance ranks. One search, but for those, draws the `top_k`
nearest documents with every filter of the request, the `base_filter` and the `scope` inside its `knn` clause, sorted
by the score and then the key; the page and the SearchPanes counts find them again by index and `_id` under the
same filters, so the `_id`s may repeat across the indices `index` names. Any `unique_key` serves, one of several columns too.

On OpenSearch the answer is the engine's at every size, so a set `max_exact_rows` raises `SchemaError` for a request with a query vector; on Elasticsearch it bounds
the exact answers. `extension_schema`, `vector_type='halfvec'` and a `top_k` above `max_result_window` raise when the table is built. An engine asked for `top_k` neighbours
can miss many of the nearest, most of all under a filter whose documents lie far from the query, so the library asks
OpenSearch for more and keeps `top_k`: 10,000 with a filter, else twice `top_k` and at least 500, unless `candidates` sets another number. On 140,416 abstracts
that found 100% of the true nearest 10 and of the nearest 100 on the mean, with and without a filter, at worst 90%, in 9 to
41 ms ([the entry](databases.md#opensearch-is-asked-for-more-neighbours-than-the-page-holds) has the figures, and what
`faiss` still misses). That serves a field held in memory, OpenSearch's default. For a field mapped `mode: on_disk`, or from 3.9 on with a
`compression_level` of `4x` or more, OpenSearch can read full vectors from disk again for each neighbour, and take many times longer: set
how many are asked for with `candidates` ([below](#how-many-neighbours-to-ask-for)).

Elasticsearch's default mappings search rounded vectors, so there the library asks for six times `top_k` and at least 2,000, with
and without a filter, and has as many scored again from the stored floats. On the same abstracts that found 98 to 100% of the true
nearest 10 and 100 on the mean and 89% or more at worst, in 6 to 34 ms. Under a filter whose documents lie far from the query it can still
miss most of the nearest, so a request with a filter (the user's, the `base_filter` or a `scope`) is counted first, and where at most `max_exact_rows` documents match, 10,000 by default,
each is scored and the nearest are exact. **Above that number a full page can still miss most of the nearest**, and the WARNING `datatables_nearest_rows_approximate`
says so on each such request. Then:

- Where the server's memory holds the full vectors, set `max_exact_rows` above what your filters leave: 133,395 documents took 36 to 58 ms.
- Where it does not, leave it. Over 1,000,000 documents in 8 GB, a filter that left 500,000 took 1.1 s, and with 20 users at once 4.8 s at the median and 44 s for the
  slowest 5% ([the figures, and how to tell](databases.md#elasticsearch-scores-many-neighbours-again-and-can-miss-the-nearest-under-a-far-filter)).
- `max_exact_rows=10_000` keeps the default bound and ends the WARNING, where ordinary filters are all your users have.

The exact answer needs a cluster that allows scripts; one that refuses them answers as above that number, with one WARNING for each client (allow them, then restart the application, as it does not ask again), and so does a
request whose documents Elasticsearch cannot score for another reason, with one each time.
Each vector scored again is a read: where memory does not hold them, `candidates` asks for fewer. A `dot_product` field takes
unit-length vectors only, and Elasticsearch refuses a query vector of another length with its own error, but not for an exact answer, so an app that does not normalise
sees some requests answered and others raise: normalise the vector, or map the field `max_inner_product`.

An answer of fewer than `top_k` documents is kept as found, with no error and no WARNING: it cannot be told from fewer matching
documents. On OpenSearch the `nmslib` engine refuses a filter inside the `knn` clause; index the field with `lucene` or `faiss`.

Check the declaration once, at start-up, with the client:

```python
if not await documents.check_vector_search(client):  # check_vector_search_sync with a sync client
    ...  # it logged a WARNING: something was not checked; requests still work
```

One `indices.get_field_mapping` call reads the field (on Elasticsearch with its defaults) in every index `index`
names, and for a dotted field (`chunks.embedding`) one `field_caps` call reads the types on its path, when the client
has `field_caps`, against `nested_vectors` (below). One `SchemaError` lists every finding, each with the declaration that fits: no index matches, or the field is not mapped,
no `knn_vector` (`dense_vector`), of other dimensions, of a `data_type` (`element_type`) that holds no floats, under
`nmslib`, mapped `index: false` on Elasticsearch, of another space or similarity than `distance` names, or mapped two
ways across the indices. A WARNING `datatables_vector_search_check` names each index whose mapping reports no space
or no dimension (a trained model's), where `distance` or `dimensions` is not checked, and a refusal (403) of the
call, which needs the privilege `indices:admin/mappings/fields/get` on OpenSearch and `view_index_metadata` on
Elasticsearch; for a dotted field also a client without `field_caps`, and a refusal of that call, which needs
`indices:data/read/field_caps` on OpenSearch and `view_index_metadata` or `read` on Elasticsearch, as `check_mapping`
does; and with `nested_vectors` on OpenSearch a server before 3.5.0 (below) or a version it could not read through
`info()`, which needs `cluster:monitor/main`. On Elasticsearch one more search, of no hits, asks whether the cluster scores by a script, which the exact answers need, unless `candidates`
is set without `max_exact_rows`; a cluster that refuses it is a WARNING too, and so is an answer that lacks some shards, as while the cluster starts. It returns `False` exactly when it logged a WARNING (PRD-D25).

### How many neighbours to ask for

`VectorSearch('embedding', 768, candidates=300)` asks each shard for 300 neighbours in every nearest-documents search, with and
without a filter, and the page still takes `top_k`. It is a whole number from `top_k` to 10,000. More neighbours find
more of the true nearest documents and mostly take longer. Leave it unset where memory holds the field: more costs
little there, and fewer can miss documents. A SQL table refuses it when it is built. On Elasticsearch `candidates` alone also ends the exact answers to requests with a
filter; set `max_exact_rows` beside it to keep them, and `candidates` then holds above that number.

**On OpenSearch** it matters for a disk-based field. What each number gave under `mode: on_disk`, OpenSearch 3.10.0, 1,000,000 documents of 768
dimensions, one shard, in 8 GB of memory that did not hold the full vectors: the share of the true nearest documents on
the page, on the mean and at worst, and the median time.

| `top_k` | `candidates` | no filter | a category | a filter that keeps 70% |
|---|---|---|---|---|
| 10 | 10, as in 2.5.0 | 99%, 70%, 10 ms | 89%, **10%**, 42 ms | 99%, 70%, 13 ms |
| | 100 | 99%, 80%, 12 ms | 97%, 50%, 31 ms | 100%, 100%, 18 ms |
| | **300** | 100%, 100%, 15 ms | 100%, 100%, 56 ms | 100%, 100%, 32 ms |
| | 1,000 | not run | 100%, 100%, 39 ms | 100%, 100%, 72 ms |
| | unset: 500, or 10,000 with a filter | 100%, 100%, 22 ms | 100%, 100%, 113 ms | 100%, 100%, 307 ms |
| 100 | 100, as in 2.5.0 | 93%, 78%, 27 ms | 80%, **37%**, 150 ms | 92%, 76%, 37 ms |
| | 300 | 99%, 90%, 31 ms | 94%, 65%, 93 ms | 98%, 91%, 51 ms |
| | **1,000** | not run | 98%, 79%, 220 ms | 99.9%, 96%, 105 ms |
| | unset: 500, or 10,000 with a filter | 99.6%, 93%, 37 ms | 100%, 100%, 209 ms | 100%, 100%, 356 ms |

Each time is the median of 40 requests, and those under the category scatter. So 300 is a good start at a `top_k` of 10. At
100, 1,000 pays where the filters are broad; under the category it was no faster than unset and lost more. Under a filter whose documents
lie far from the query fewer neighbours find far fewer of them, and even 10,000 missed most there. OpenSearch 2.19 scores more
vectors again for the same number ([its figures](databases.md#opensearch-is-asked-for-more-neighbours-than-the-page-holds)).
`candidates=top_k` is the request of 2.5.0.

**On Elasticsearch** as many vectors are searched and scored again from the stored floats, on any mapping that rounds them (the default). On
8.19.26, `int8_hnsw`, 1,000,000 documents of 768 dimensions, one shard, in 8 GB of memory that did not hold all the vectors,
40 requests a time, in a run whose vectors were partly in memory (just after
the machine's file cache was dropped a request took up to 1.7 times as long, [the figures](databases.md#elasticsearch-scores-many-neighbours-again-and-can-miss-the-nearest-under-a-far-filter)):

| `top_k` | `candidates` | no filter | a category | a filter that keeps 70% |
|---|---|---|---|---|
| 10 | 2.6.0 | 78%, 20%, 7 ms | 68%, 20%, 18 ms | 81%, 30%, 6 ms |
| | 100 | 98%, 70%, 9 ms | 97%, **20%**, 23 ms | 99%, 80%, 8 ms |
| | 500 | 99%, 70%, 21 ms | 99%, 60%, 38 ms | 100%, 100%, 19 ms |
| | **1,000** | 100%, 100%, 24 ms | 100%, 100%, 55 ms | 100%, 100%, 25 ms |
| | unset: 2,000 | 100%, 100%, 39 ms | 100%, 100%, 73 ms | 100%, 100%, 39 ms |
| 100 | 2.6.0 | 88%, 46%, 10 ms | 86%, 67%, 30 ms | 91%, 55%, 11 ms |
| | 300 | 96%, 68%, 19 ms | 97%, 86%, 32 ms | 98%, 82%, 19 ms |
| | **1,000** | 99.6%, 89%, 38 ms | 99.6%, 94%, 51 ms | 99.9%, 98%, 37 ms |
| | unset: 2,000 | 99.9%, 98%, 50 ms | 99.7%, 94%, 57 ms | 99.9%, 98%, 54 ms |

So 1,000 is a good number where the times matter, with `max_exact_rows` beside it (`VectorSearch('embedding', 768,
candidates=1_000, max_exact_rows=10_000)`): alone it also ends the exact answers to requests with a filter, and no
WARNING says so. With `bbq_hnsw`, the default of 9.x, below 1,000 more is lost. No value gives the request
of 2.6.0 back, which scored nothing again under `int8_hnsw`; under `bbq_hnsw`, the default of 9.x, a number below 6 × `top_k`, or 300 if that is more, scores fewer again than
8.19 to 9.2 did by themselves, and below 3 × `top_k` than later versions did. On every mapping a number below 2 × `top_k`, or 100 if that is more,
searches less widely than 2.6.0 did. The number also takes the place of an `oversample` the mapping sets. On a mapping that rounds nothing (`hnsw`) nothing is scored again.

Measure it on your own index and filters.

On OpenSearch `check_vector_search` names each disk-based or compressed index at `INFO`, as `datatables_vector_search_candidates`, while `candidates`
is unset; that is no WARNING, and the check's result is unchanged.

### Fused with a full-text ranking

On `SQLTable`, `DjangoTable` and `SearchTable`, the words the user typed can also rank the rows by a full-text query of the app's
own, and the two rankings are fused by rank (Reciprocal Rank Fusion, k 60; PRD-F50). Declare the full-text query once,
beside `vector_search`, as a callable from the text to a pair: the match condition and the score, a higher score
ranking better. On PostgreSQL:

```python
from sqlalchemy import Text, cast, func, literal, select
from sqlalchemy.dialects.postgresql import TSQUERY

from datatables_backend import FullTextSearch


def by_words(text):
    # any of the words, each once, from the first 255 characters, in a subquery of its own
    first = func.left(func.btrim(func.regexp_replace(text, r'\s+', ' ', 'g')), 255)
    lexemes = cast(func.strip(func.to_tsvector('english', first)), Text)
    words = select(cast(func.replace(lexemes, literal("' '"), literal("' | '")), TSQUERY)).scalar_subquery()
    return documents_table.c.search_vector.op('@@')(words), func.ts_rank(documents_table.c.search_vector, words)


documents = SQLTable(
    documents_table,
    [Column('id'), Column('title')],
    vector_search=VectorSearch('embedding', 1536),
    full_text_search=FullTextSearch(by_words),
)
```

`SQLTable` calls the callable once, when the table is built, with a bind parameter in place of the text, so the text is
always bound; a callable that raises or returns no such pair raises `TypeError` there. (`DjangoTable` calls it with the text of each
request: an exception of yours that quotes the text is the cause of that `TypeError`, and a logged traceback prints it.) The route is the one above with
two changes: a query text holds up to 1,000 characters, so it bounds the text by that before it embeds it, not by the
search box's 255, and it passes the same text as `query_text` beside the vector, still clearing the search value:

```python
from typing import Annotated, Any

from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession

from datatables_backend.fastapi import DataTablesParams

MAX_QUERY_TEXT = 1_000  # the most characters the library takes in a query text (PRD-F50)


@app.post('/documents/table')
async def documents_route(
    params: DataTablesParams,
    session: Annotated[AsyncSession, Depends(get_session)],
    tenant: Annotated[int, Depends(current_tenant)],  # from the authenticated user, never from the request
) -> dict[str, Any]:
    scope = documents_table.c.tenant_id == tenant
    text = params.search.value.strip()
    if not text or len(text) > MAX_QUERY_TEXT:
        # No word: the table as it is. Too long: nothing is embedded, and fetch answers value_too_long
        return (await documents.fetch(params, session, scope=scope)).to_dict()
    vector = await embed(text)  # the app's model: 1,536 floats, a list or a NumPy array
    params.search.value = ''  # the text reaches the table as query_text, not as a filter
    return (await documents.fetch(params, session, scope=scope, query_vector=vector, query_text=text)).to_dict()
```

The text half is the rows the condition matches under every filter, best score first, at most `top_k`; the vector half
is the nearest rows. A row scores `1/(60 + place)` in each half it is in; the rows kept are the `top_k` best, a tie
going by the place among the nearest rows, then among the text matches. A row found by one half alone is kept, so a
row not yet embedded can still be found by its words. `recordsFiltered` is the number of rows kept, at most `top_k`.

**Does the text help beside the vector?** Not always: each half counts the same, so a weak text half pulls good rows
down. On four judged English corpora, with one embedding model, the fusion ranked better than the vector alone where the
words alone did as well as the vector (nDCG@10 0.38 against 0.33), about the same on one (0.71 against 0.72), and worse on
the two where the words were weakest beside it (0.37 against 0.39, 0.35 against 0.42)
([decision 040](decisions/040-no-weight-on-the-fusion.md)). Texts of codes, names and identifiers, and rows without a
vector, were not among them, and are where the words can find what the vector misses.
Compare both on queries of your own; to rank by the vector alone, pass no `query_text`.

- **Any word, each once.** `websearch_to_tsquery` and `plainto_tsquery` ask for every word, so a sentence matches
  almost no row (none of 1,000,000 for a sentence of 254 characters, [decision 032](decisions/032-a-longer-query-text.md)),
  and the fusion silently ranks by the vector alone. The recipe reads the words through `to_tsvector`, which never
  raises on any text and drops stop words, keeps each once (`strip`), and joins them with `|`: a text of one word
  repeated costs as one word. `to_tsquery` on the text itself raises on a stray `&` or `:`.
- **The first 255 characters.** The cost grows with the words times the rows they match: a sentence of 1,000
  characters took 25 s at 1,000,000 rows unfiltered, its first 255 characters 0.26 s. The vector still reads the whole
  text. The cut can split the last word, which then matches nothing or only its stem.
- **The words in a subquery of their own.** A driver that prepares a statement it runs again (psycopg 3 from its fifth
  execution, asyncpg always) lets PostgreSQL switch to a generic plan, which builds the words afresh for every row: 50
  times slower in the measurement. In a scalar subquery they are built once.
- **`ts_rank` rather than `ts_rank_cd`**, which costs about 4 times as much for a long text.
- **The text is the user's.** A control character is answered `invalid_character`, and more than 1,000 characters
  `value_too_long`, before anything is queried (the search box's own bound stays 255); any other text that is empty
  once trimmed is none, and the request ranks by the vector alone. A query is often a sentence the app embeds whole,
  so the bound is longer than the search box's; an app that wants less bounds the text itself before it embeds it.
- **A text alone ranks too.** Without `query_vector`, `query_text` keeps the `top_k` rows the full-text query ranks
  best, in its order, on a table with or without `vector_search`; `FullTextSearch(query, top_k=50)` sets their number
  where the table has no `VectorSearch` (it takes `VectorSearch`'s otherwise, and two numbers raise `ValueError`). As
  with a query vector, `recordsFiltered` is then at most `top_k`, where the search box would filter every match.
- **The app's mistakes raise `TypeError`:** `query_text` beside `ranked`, on a table without `full_text_search`, or as
  no `str`.
- **The cost** of the text half grows with the rows a word matches, as the database ranks every match before it keeps
  `top_k`: 136 ms where a word matched 257,000 of 1,000,000 rows in decision 029. A GIN index on the `tsvector` serves
  the match.

On SQLite with sqlite-vec, SQLite's own full-text index, FTS5, ranks the words. The app creates an FTS5 table over the
documents and keeps it in step, as [FTS5's documentation](https://www.sqlite.org/fts5.html#external_content_tables)
shows with triggers; the declaration names it as a table of two columns, its `rowid` and the column FTS5 names after
the table:

```python
from sqlalchemy import Column as SQLColumn, Integer, MetaData, String, Table, and_, func, literal

# CREATE VIRTUAL TABLE documents_fts USING fts5(title, body, content='documents', content_rowid='id')
documents_fts = Table('documents_fts', MetaData(), SQLColumn('rowid', Integer), SQLColumn('documents_fts', String))


def by_words(text):
    spaced = func.substr(func.trim(func.replace(func.replace(text, '\n', ' '), '\r', ' ')), 1, 255)
    quoted = func.replace(spaced, '"', '""')
    words = literal('"', String()) + func.replace(quoted, ' ', '" OR "', type_=String()) + literal('"', String())
    matched = and_(documents_fts.c.rowid == documents_table.c.id, documents_fts.c.documents_fts.match(words))
    return matched, -func.bm25(documents_fts.c.documents_fts)
```

The table is then declared as on PostgreSQL, with `full_text_search=FullTextSearch(by_words)`.

- **The condition joins the FTS5 table to the rows.** `bm25()` scores only in a statement whose FROM names the FTS5
  table with its MATCH, so the condition carries the join, and only the text half's statement reads the FTS5 table.
  `content_rowid` names the table's INTEGER PRIMARY KEY, which the condition joins on; for a table keyed otherwise,
  leave `content_rowid` out and join on the table's `rowid`, declared on its `Table` as
  `SQLColumn('rowid', Integer, system=True)`, which `CREATE TABLE` leaves out. `bm25()` is lower for a better match,
  so its negation is the score. SQLAlchemy's `Column` is imported as `SQLColumn`, so the library's `Column` keeps its
  name in the declaration.
- **Each word is quoted, and the words are joined by `OR`.** FTS5 reads its own syntax in a MATCH text and raises on
  much of what a user types (a stray `"`, `AND` at the end, `it's`, `a.b`, `-word`, `name:word`); a text quoted word by
  word never raises, whatever it holds ([decision 031](decisions/031-child-vectors-and-full-text-on-sqlite.md)). A text
  passed to MATCH as it is fails the request in the database.
- **The cost** grows with the rows a word matches, as FTS5 reads every match before the filters and the ranking: 104
  ms where a word matched 257,565 of 1,000,000 rows, 41 ms when a filter left 7,743 of them.
- **A SQLite built without FTS5** cannot create the table, and a statement that reads one fails with `no such
  module: fts5`; `SELECT sqlite_compileoption_used('ENABLE_FTS5')` tells. `check_vector_search` checks the vectors
  only, not the text half, on every database.

Where the text is in a child table of chunks, as the vectors often are ([above](#over-a-child-table-of-chunks)),
declare that table and the column that holds the document's key with `ChildText`; the callable's pair is then over
the chunk table's columns, and a document scores as its best-matching chunk. On SQLite with an FTS5 table over the
chunks:

```python
from sqlalchemy import Column as SQLColumn, Integer, MetaData, String, Table, and_, func, literal

# CREATE VIRTUAL TABLE chunk_fts USING fts5(body, content='chunk', content_rowid='id')
chunk_fts = Table('chunk_fts', MetaData(), SQLColumn('rowid', Integer), SQLColumn('chunk_fts', String))


def by_chunk_words(text):
    spaced = func.substr(func.trim(func.replace(func.replace(text, '\n', ' '), '\r', ' ')), 1, 255)
    quoted = func.replace(spaced, '"', '""')
    words = literal('"', String()) + func.replace(quoted, ' ', '" OR "', type_=String()) + literal('"', String())
    matched = and_(chunk_fts.c.rowid == chunk.c.id, chunk_fts.c.chunk_fts.match(words))
    return matched, -func.bm25(chunk_fts.c.chunk_fts)
```

The table takes it beside its vectors, `full_text_search=FullTextSearch(by_chunk_words)` and
`child_text=ChildText(chunk, 'document_id')`, with `ChildText` from `datatables_backend.sqlalchemy`.

The text half is then the documents with a matching chunk under every filter of the request, each by its best
chunk's score, at most `top_k`; the fusion is by document, as without chunks (PRD-F50). `child_text` does not need
`child_vectors`: the vectors may be the document's own. On PostgreSQL the pair is over the chunk table's `tsvector`,
as `by_words` above is over the document's. The library scores each chunk first and groups after: FTS5 refuses
`bm25()` inside an aggregate, so the form a query would write by hand, `max(bm25(...))` with `GROUP BY`, raises
there. 77 ms where a word was in 100,000 of 1,000,000 chunks
([decision 031](decisions/031-child-vectors-and-full-text-on-sqlite.md#a-text-ranking-over-a-child-table-643)).
`DjangoTable` names the relation instead ([below](#over-a-child-tables-texts-on-django)), and on `SearchTable` the
callable returns a `nested` query over the chunks, with `score_mode: max`.

On `DjangoTable` the callable returns Django expressions over the QuerySet's fields and the table's `annotations` and is
called with the text on each request, which Django binds, and once when the table is built, to check it (one across a
many-valued relation, which would repeat rows, raises `SchemaError`):

```python
from functools import reduce
import operator

from django.contrib.postgres.search import SearchQuery, SearchRank
from django.db.models import F, Q


def by_words(text):
    # any of the words, each once, from the first 255 characters
    first = dict.fromkeys(text.strip()[:255].split())  # never empty: the table passes no blank text
    words = reduce(operator.or_, (SearchQuery(word, config='english') for word in first))
    return Q(search_vector=words), SearchRank(F('search_vector'), words)


documents = DjangoTable(
    Document, columns, vector_search=VectorSearch('embedding', 1536), full_text_search=FullTextSearch(by_words)
)
```

Give each `SearchQuery` the configuration the `search_vector` field or annotation is built with
(`SearchVector('title', config='english')`), so that both read the words alike. Pass the vector to `SearchRank` as
`F('search_vector')`: given the name as a string, Django builds a new vector from the stored one's text, in which each
word appears once, so every matching row scores alike and the rows come in key order.

On `SearchTable` the callable returns a query, which the text half puts in `bool.must` beside the request's filters
in `bool.filter`, so only it scores; it is called with the text on each request and once when the table is built, to
check that it returns a mapping. Use a query that never refuses its text: `match`, `multi_match` or
`simple_query_string` over text and keyword fields, or with `lenient: true` where a field is a number, a date or a
boolean, which rejects text of another form; not `query_string`, whose syntax errors fail the request.

```python
documents = SearchTable(
    'documents',
    [IndexColumn('id', text='keyword'), IndexColumn('title')],
    unique_key='id',
    vector_search=VectorSearch('embedding', 768, distance='l2'),
    full_text_search=FullTextSearch(lambda text: {'match': {'title': text}}),
)
```

The text half is the best `top_k` hits by `_score`, then the key, under every filter; they are fused with the
nearest documents as on SQL.

The limits, plainly ([differences.md](differences.md#search-by-meaning) gives each reason):

- Only `SQLTable` on PostgreSQL with pgvector 0.8.0 or later, on SQLite with sqlite-vec, on DuckDB 1.1 or later and
  on Oracle 23.4 or later through python-oracledb, on MariaDB 11.7 or later and on SQL Server 2025 or later,
  `DjangoTable` over PostgreSQL, and `SearchTable` on OpenSearch and Elasticsearch. On another database a request with a query vector
  raises `SchemaError` before any query, after the app's own mistakes above, so the app's tests on any database find
  those. `query_vector` is not in the `SyncTable` and
  `AsyncTable` Protocols.
- A row without a vector (not yet embedded, NULL), or with a zero vector under cosine, is never found by meaning,
  however well it matches the filters (before DuckDB 2.0 a zero vector ranks last instead).
- The rows carry no score: the rank is their order while the request applies none. On SQL they can carry their
  distance and their nearest chunk's columns ([below](#the-distance-and-the-nearest-chunk-in-the-rows)), shown, never
  searched or ordered by.
- `ranked` and `query_vector` are not passed together (`TypeError`).
- The check reports an index with a WHERE clause as serving no request, since it serves only one whose filters imply
  that clause, and with `max_exact_rows` unset only above 500,000 matching rows.
- On SQL the unique key is one column of the kinds `ranked` takes (whole numbers, text, UUIDs): the rows are found
  again by it, and another key raises at `fetch` (PRD-F49). On the search engines the documents are found again by
  index and `_id`.
- With SearchPanes' `cascade` or `viewTotal`, a count is taken within the nearest rows, and a click on the entry
  takes the nearest rows again under the new filter: a count of 3 can be followed by up to `top_k` rows.
- If pgvector is installed in a schema the search_path does not reach, declare it:
  `VectorSearch('embedding', 1536, extension_schema='extensions')`.

### Over a child table's texts on Django

When a `Chunk` model holds the text, with `document = ForeignKey(Document, related_name='chunks')`, name the relation
with `child_text`, as a QuerySet filter names it, and write the callable over the chunk model's own fields; a document
then scores as its best-matching chunk, with the chunk's `search_vector` built in the english configuration:

```python
from functools import reduce
import operator

from django.contrib.postgres.search import SearchQuery, SearchRank
from django.db.models import F, Q


def by_chunk_words(text):
    # any of the words, each once, from the first 255 characters; over the chunk's own fields
    first = set(text.strip()[:255].split())  # never empty: the table passes no blank text
    words = reduce(operator.or_, (SearchQuery(word, config='english') for word in first))
    return Q(search_vector=words), SearchRank(F('search_vector'), words)


documents = DjangoTable(Document, columns, full_text_search=FullTextSearch(by_chunk_words), child_text='chunks')
```

The text half is then the documents with a matching chunk under every filter of the request's QuerySet, each once by
its best chunk's score, at most `top_k`; with a query vector the fusion is by document, as without chunks (PRD-F50).
The relation is a reverse foreign key or a many-to-many, and the chunks are those the chunk model's default manager
gives, on the QuerySet's database: a manager that hides deleted chunks hides them from the ranking too. The callable
returns the chunk's own match and score; an aggregate in it (`Max(...)`) raises `SchemaError`, as the table keeps
each document's best chunk itself, and so does a `child_text` that names a field, a forward foreign key, a reverse
one-to-one, a `GenericRelation` or a path of several hops. `child_text` needs no `vector_search`, and its chunks need
not be those of `VectorSearch('chunks__embedding', ...)`.

[databases-iterative-scan]: databases.md#with-pgvector-08x-a-search-by-meaning-above-max_exact_rows-can-raise-until-an-iterative-scan-is-on
[databases-sqlite-vec]: databases.md#a-stored-value-that-is-no-vector-fails-a-search-by-meaning-with-sqlite-vecs-own-error

## Rows found by meaning: pass their keys to `fetch`

A semantic search that runs elsewhere (a vector database, an OpenSearch k-NN query, pgvector over passages in a table of
their own) answers with the keys of the rows it found, best first. Pass them to `fetch` or `fetch_sync` as `ranked`: the
rows are those whose unique key the list holds (on SQL the primary key, or the column `unique_key=` names; on OpenSearch
the `unique_key` column; on MongoDB `_id`, or the column `unique_key=` names), under the `base_filter`, the `scope` and
every filter of the request, and with no column order in the request they come in the list's order (PRD-F48, PRD-O9). It
is a filter, not a scope: `recordsTotal` stays the table's, and the filtered count and SearchPanes' counts are taken
under the list. An empty list, a search that found nothing, shows no row; `None` is no list. Every table takes it,
`SQLTable`, `DjangoTable`, `SearchTable` and `MongoTable`. The library runs no model, so the route runs the search and
hands over the keys:

```python
from typing import Annotated, Any

from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession

from datatables_backend.fastapi import DataTablesParams

MAX_SEARCH = 255  # the most characters the library takes in a search text (PRD-F14)
MAX_KEYS = 256  # the most different keys a ranked list holds (PRD-F48)


@app.post('/documents/table')
async def documents_route(
    params: DataTablesParams,
    session: Annotated[AsyncSession, Depends(get_session)],
    tenant: Annotated[int, Depends(current_tenant)],  # from the authenticated user, never from the request
) -> dict[str, Any]:
    scope = documents_table.c.tenant_id == tenant
    text = params.search.value.strip()
    if not text or len(text) > MAX_SEARCH:
        # No word: the table as it is. Too long: nothing is embedded, and fetch answers value_too_long
        return (await documents.fetch(params, session, scope=scope)).to_dict()
    keys = await nearest_keys(session, text, tenant, MAX_KEYS)  # the app's semantic search, best first
    params.search.value = ''  # the text is answered: do not also match it against the columns
    ranked = [int(key) for key in keys]  # as the key column holds it: a store may answer ids as text
    return (await documents.fetch(params, session, scope=scope, ranked=ranked)).to_dict()
```

`fetch_sync` takes `ranked` alike. Each step is easy to miss:

- **Bound the text before it is embedded**, and pass no list when it has no word: the request is read before `fetch`,
  so nothing `fetch` checks can protect the embedding call. A text past the bound goes to `fetch` unchanged, which
  answers `value_too_long` as for any search.
- **Clear `params.search.value`**: the library matches the search text as always (PRD-F1), so a text left in place
  would also have to match the columns, and the rows found by meaning alone would drop out.
- **The list's order needs a request without one.** DataTables sends its default order `[[0, 'asc']]` on every
  request, so set `order: []` on the page; a click on a column header then orders by that column, as always, and the
  list only filters. From DataTables 2 on, a third click on the header removes the order (the default
  `columns.orderSequence` is `['asc', 'desc', '']`), which brings the list's order back; a shift-click on the only
  ordered column cycles between ascending and descending and never removes it. SvelteDT sends no order until the user
  sorts, so its page needs nothing. To keep the list's order whatever the page sends, set `params.order = []` in the
  route, which turns ordering off while a search is answered.
- **Pass each key as the key column holds it.** On SQL that is the column's type: an `int` for an integer key, a `str`
  for text, a `uuid.UUID` or its text for a UUID; another type raises `TypeError` before anything is queried. On
  OpenSearch the declared type decides: a `str` for a keyword key, an `int` for a number key, which declares its
  field's kind, `IndexColumn('id', type='number', number='long')` for a `long` field, also when it is
  `searchable=False`. On MongoDB, whose fields declare no type, a key (an `ObjectId`, a `str`, an `int` or a
  `uuid.UUID`) is sent as it is passed, and one of another type than the stored values matches no row, but an `int`
  also matches a double or a `Decimal128` equal to it, and text of 24 hex digits the `ObjectId` of that text, and a key of none of these four types raises `TypeError`
  ([the entry](databases.md#a-ranked-key-is-matched-in-the-type-it-is-passed-in)).
- **Filter by tenant inside the vector search too.** The `scope` keeps other tenants' rows out of the answer, but a
  list filled with their keys leaves fewer of the tenant's rows to show.
- **Each draw runs the search again**: a page, a sort and a pane click each send a request with the same text. Keep
  the keys of a text for a while when the search is costly; an approximate index may otherwise answer a slightly
  different list on the next page.

With pgvector the search runs on the same session, in the same transaction as the table's queries. A sketch, with
`embed` the app's model and `chunks` a table of passages, their document and tenant, and their vectors (not run
here):

```python
async def nearest_keys(session: AsyncSession, text: str, tenant: int, limit: int) -> list[int]:
    query = (
        select(chunks.c.document_id)
        .where(chunks.c.tenant_id == tenant)
        .order_by(chunks.c.embedding.cosine_distance(await embed(text)))
        .limit(limit)
    )
    return list(await session.scalars(query))
```

A document of several passages is listed once for each, and ranks at its first place, so a long document can fill
several of the 256 places. Before pgvector 1.0, an HNSW index scan answers at most `hnsw.ef_search` rows, 40 by
default, and fewer under a filter (pgvector's README): raise it for the transaction, `SET LOCAL hnsw.ef_search = 256`,
or turn on its iterative scans, which pgvector 1.0 turns on by default.

With a vector database of its own, each record carries the row's key, and its own filter keeps the tenant's records
(a sketch in a generic client's terms; the session is not used). On OpenSearch the k-NN query runs on the table's own
index, and each hit's `_source` holds the key field:

```python
async def nearest_keys(session: AsyncSession, text: str, tenant: int, limit: int) -> list[str]:
    hits = await vectors.query(vector=await embed(text), top_k=limit, filter={'tenant_id': tenant})
    return [hit.metadata['document_id'] for hit in hits]  # ids as text: the route converts them
```

The limits, plainly:

- The request's own filters (a column search, SearchPanes, SearchBuilder) narrow only the listed rows: a row the
  vector search did not return is not shown, however well it matches a filter.
- At most 256 different keys; more raise `ValueError`. Each key is one condition of the request's budget of 960
  (PRD-C17), so with 256 keys a request of more than 704 other conditions (words times searched columns, and each
  filter's values) is answered `request_too_large`. On OpenSearch the list also holds at most the table's
  `max_result_window` keys.
- A row the vector store has not indexed yet is not found, and a key whose row is gone or out of scope shows nothing.
- A table whose unique key has several columns takes no list (`ValueError`, naming `unique_key=`).
- Where a database matches a key in another spelling (a case-insensitive collation, a padded `CHAR(n)`), that row
  comes after the ranked rows ([the entry](databases.md#a-ranked-key-that-matches-under-another-spelling-comes-after-the-ranked-rows)).

The list serves other uses too, where the search text stays as it is: a user's favourites, or "rows like this one"
from a recommendation, passed as `ranked` beside the user's own search, which then narrows them.

## A table linked to a graph view

A page that shows the same records as a table and as a graph links the two in both directions: the nodes picked in the
graph restrict the table, and the table's search and filters decide which nodes the graph shows. Both work with every
backend and need nothing new from the library. The table's rows must be in a supported backend. Where the graph's
nodes come from does not matter: a graph database can compute the selection, as long as it arrives as keys of the
table's rows. Neighbours, paths and the layout are the graph component's work, not the library's.

### Nodes picked in the graph restrict the table

How many keys the selection holds decides how it is passed:

| Keys | Pass them as | `recordsTotal` | `recordsFiltered` | Rows without a column order |
|---|---|---|---|---|
| up to 256 | `ranked=keys` | stays the whole table's | the picked rows the request's filters keep | in the list's order |
| more | a `scope` over the stored keys | the picked rows | the picked rows the request's filters keep | in the key's order |

`ranked` is a filter, so the page can say "12 of 41,312 rows"; a `scope` makes the picked rows the whole table, and it
says "12 of 4,000". `ranked` takes no more than 256 keys (`ValueError`). The list's order needs a request without an
order, so set `order: []` on the page
([more on this](#rows-found-by-meaning-pass-their-keys-to-fetch)).

On SQL, store a larger selection in a table and let the scope read it with a subquery. The statement then binds one
value however many keys there are. A list of literals binds one for each key, and SQL Server refuses a statement of more
than 2,097 ([the entry](databases.md#a-statement-of-more-than-2097-parameters-is-refused)). The library only reads, so
the app writes the selection, in a route of its own:

```python
from typing import Annotated, Any
from uuid import uuid4

from fastapi import Depends, HTTPException, Request
from pydantic import BaseModel, Field, ValidationError
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from datatables_backend import DTParams
from datatables_backend.fastapi import DataTablesParams, datatables_request_parser

MAX_SELECTION = 10_000  # the most keys the app stores for one selection
MAX_BODY = 256 * 1024  # the longest request with a selection: 10,000 keys of 11 characters are 120 KB
GRAPH_CAP = 1_000  # the most matches the graph is restricted to

graph_selection = sa.Table(
    'graph_selection',
    metadata,
    sa.Column('selection', sa.String(32), primary_key=True),
    sa.Column('document_id', sa.Integer, primary_key=True, autoincrement=False),  # the type of the table's key
    sa.Column('created', sa.DateTime, server_default=sa.func.now()),  # to delete old selections by
)

Session = Annotated[AsyncSession, Depends(get_session)]
Tenant = Annotated[int, Depends(current_tenant)]  # from the authenticated user, never from the request
NodeKey = Annotated[int, Field(strict=True, ge=-(2**31), lt=2**31)]  # what the key column holds


def checked[Model: BaseModel](model: type[Model], body: bytes) -> Model:
    try:
        return model.model_validate_json(body)
    except ValidationError:  # its text quotes the request
        raise HTTPException(422, 'nodes or selection is not valid') from None


class Picked(BaseModel):
    """The page's own keys in the table's request: a short list, or the id of a stored selection."""

    nodes: Annotated[list[NodeKey], Field(max_length=256)] | None = None
    selection: Annotated[str, Field(pattern='^[0-9a-f]{32}$')] | None = None


async def picked_nodes(request: Request, params: DataTablesParams) -> Picked:
    # DataTablesParams runs first, so a body over its limit is refused before it is read here
    return checked(Picked, await request.body())


class Selection(BaseModel):
    nodes: Annotated[list[NodeKey], Field(max_length=MAX_SELECTION)]


# writes a row: behind a sign-in by cookie, check your app's CSRF token here, as for any route that writes
@app.post('/documents/selection', dependencies=[Depends(current_tenant)])
async def selection_route(request: Request, session: Session) -> dict[str, str]:
    body = bytearray()  # read here, after current_tenant: FastAPI reads a body parameter before it
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY:
            raise HTTPException(413, 'the selection is too large')
    picked = checked(Selection, bytes(body))
    selection = uuid4().hex  # a new id each time: a stored selection never changes
    rows = [{'selection': selection, 'document_id': key} for key in set(picked.nodes)]
    if rows:
        await session.execute(sa.insert(graph_selection), rows)
    await session.commit()
    return {'selection': selection}


@app.post('/documents/table')
async def documents_route(
    params: DataTablesParams, picked: Annotated[Picked, Depends(picked_nodes)], session: Session, tenant: Tenant
) -> dict[str, Any]:
    scope = documents_table.c.tenant_id == tenant
    if picked.selection is not None:
        stored = sa.select(graph_selection.c.document_id).where(graph_selection.c.selection == picked.selection)
        scope = sa.and_(scope, documents_table.c.id.in_(stored))
    return (await documents.fetch(params, session, scope=scope, ranked=picked.nodes)).to_dict()
```

The keys come from the browser, so check them before you use them:

- **Keep the user's own filter in the scope.** The selection only narrows it. A key of another tenant then shows no
  row, and neither does a guessed selection id.
- **Check the kind and the range of each key.** `ranked` raises `TypeError` or `ValueError` for a wrong one, which is
  a 500 if the route has not refused it.
- **Bound the number of keys and the size of the request**, in the table's route and in the one that stores them. The
  dependency `DataTablesParams` reads at most 2 MiB; the route that stores a selection reads its own body, after the
  user is known.
- **Tell "nothing picked" from "an empty selection".** No `nodes` and no `selection` is the whole table; an empty list
  shows no row. The route cannot tell a misspelt or missing key from "nothing picked", so it answers both with the whole
  table. The page must therefore check that its selection was stored before it sends the id.

With a [total cache](#a-shared-total-cache), a scope stores one total for each selection, and a ranked list stores
none. The cache knows a selection by its id, so store a changed selection under a new id, as above; otherwise the old
total is shown until its time runs out.

A pick that means "this node and everything below it" can be thousands of keys, but the database knows them already.
Where the hierarchy is stored as a closure table, a row for each node with itself and with each node below it, send the
picked node alone and let the scope read the rest:

```python
from fastapi import Path

document_closure = sa.Table(
    'document_closure',
    metadata,
    sa.Column('ancestor', sa.Integer, primary_key=True, autoincrement=False),
    sa.Column('descendant', sa.Integer, primary_key=True, autoincrement=False),  # the ancestor itself at depth 0
    sa.Column('depth', sa.Integer),
)


@app.post('/documents/below/{picked}/table')
async def below_route(
    picked: Annotated[int, Path(ge=-(2**31), lt=2**31)], params: DataTablesParams, session: Session, tenant: Tenant
) -> dict[str, Any]:
    below = sa.select(document_closure.c.descendant).where(document_closure.c.ancestor == picked)
    scope = sa.and_(documents_table.c.tenant_id == tenant, documents_table.c.id.in_(below))
    return (await documents.fetch(params, session, scope=scope)).to_dict()
```

As with a stored selection, `recordsTotal` is then the number of the user's rows in the subtree, and the statement binds
one value for the subtree however large it is. Nothing is stored and no key travels. A total cache knows the subtree by
the picked node, so a changed hierarchy shows the old total until its time runs out.

The other backends take the same `ranked`. Their scope above 256 keys is:

- **`DjangoTable`:** the QuerySet, with the selection in a model of your own:
  `Document.objects.filter(tenant=tenant, pk__in=GraphSelection.objects.filter(selection=selection).values('document_id'))`.
- **`SearchTable`:** one `terms` query with the keys themselves, as nothing is bound:
  `scope={'bool': {'filter': [{'term': {'tenant_id': tenant}}, {'terms': {'id': keys}}]}}`. Name the field that holds
  the exact value, `id.keyword` for a `text+keyword` one. An index takes 65,536 terms by default
  ([the entry](databases.md#a-scope-of-many-keys-is-one-terms-query)).
- **`MongoTable`:** `scope={'tenant_id': tenant, '_id': {'$in': keys}}`. A scope is sent as it is, so pass an
  `ObjectId` as an `ObjectId`; its text is matched only in `ranked`.

For these two the app stores the selection under an id as well, where it likes, and the table's route reads the keys
back to build the scope.

### The table's filters decide what the graph shows

The graph needs the keys of all the rows that match now. More than it can usefully show are not cut to a first part,
which would hide matches without a sign: the graph then stays unrestricted, and the page says that too many match. Ask
with a second request: the table's current parameters, for all rows (`length` -1), read under a maximum of the graph's
own. Above that maximum the library answers `page_out_of_range` with both counts and no row ([page
length](#page-length)).

```python
GraphParams = Annotated[DTParams, Depends(datatables_request_parser(max_length=GRAPH_CAP))]


@app.post('/documents/graph')
async def graph_route(params: GraphParams, session: Session, tenant: Tenant) -> dict[str, Any]:
    whole = params.model_copy(update={'start': 0, 'length': -1, 'order': [], 'searchPanes_options': None})
    response = await documents.fetch(whole, session, scope=documents_table.c.tenant_id == tenant)
    too_many = response.errorCode == 'page_out_of_range'
    return {
        'nodes': None if response.error else [row['id'] for row in response.data],
        'matched': response.recordsFiltered,
        'bounded': bool(response.recordsFilteredBounded),  # more match than `matched`
        'total': response.recordsTotal,
        'too_many': too_many,
        'error': None if too_many else response.error,
    }
```

| What happened | `nodes` | `matched` | `too_many` | `error` |
|---|---|---|---|---|
| at most `GRAPH_CAP` rows match | the keys of all of them, in the key's order | their number | false | null |
| more match | null | their number | true | null |
| a user's mistake in a filter | null | 0 | false | the message |

`total` is the number of the user's rows before any filter; beside a mistake it is 0, as nothing was counted.

`GRAPH_CAP` and `MAX_SELECTION` are the app's own settings, not limits of the library. For a "show all" action add a
second route whose parser has a larger maximum, such as `datatables_request_parser(max_length=20_000)`: the page then
picks a route, and the browser never names the number. The library's own bounds there are `max_result_window` and
`max_filtered_count` (below).

- The maximum comes from the parser, as a copy of a request keeps the maximum it was read with. The parser also refuses
  a page longer than its maximum with a 422, so keep `GRAPH_CAP` at least as large as the longest page of the table.
- Copy the parsed request; do not parse its `model_dump()` again. That would undo SearchBuilder's HTML escapes a second
  time, so that the graph finds other rows than the table for a value such as `&lt;`.
- The route ignores the picked nodes. If it did not, a click on one node would empty the graph around it.
- A table that holds more rows than the cap answers `too_many` before the user has filtered anything, too. `matched` is
  then the `total`, so the page shows its notice only when the two differ. Do not test for a smaller `matched`: with a
  [total cache](#a-shared-total-cache) the `total` of a filtered request can be older, and so the smaller of the two.
- The request reads every declared column of each row, though the graph uses the key alone. What that costs is
  [measured](databases.md#a-request-for-the-keys-of-a-graph-reads-every-declared-column).
- On OpenSearch and Elasticsearch the smaller of the cap and the table's `max_result_window` (10,000 by default) holds.
- On a table with [`max_filtered_count`](#a-bounded-filtered-count), a filter that matches more rows than that bound is
  `too_many` as well, also below the cap. `matched` is then the bound and `bounded` is true, so the page says "more
  than". Such a count cannot tell a filter that keeps every row, so the notice then shows although no row is left out.

### The page

DataTables sends the picked nodes with each draw, and gives the parameters of its last request as
`table.ajax.params()`:

```js
let picked = {}; // nothing picked
let lastPick = 0;
let lastGraph = 0;
let graphFilters; // the filters the graph was last asked for

const table = new DataTable('#documents', {
  serverSide: true,
  order: [],
  ajax: { url: '/documents/table', type: 'POST', submitAs: 'json', data: (request) => Object.assign(request, picked) },
  columns: [{ data: 'id' }, { data: 'title' }],
  columnDefs: [{ targets: '_all', render: DataTable.render.text() }], // DataTables writes a cell as HTML otherwise
});

async function post(url, body) {
  const response = await fetch(url, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  if (!response.ok) throw new Error(`${url} answered ${response.status}`);
  return response.json();
}

// The graph calls this with the keys of the picked nodes; it rejects when they could not be stored
async function pick(keys) {
  const mine = ++lastPick;
  let next = keys.length ? { nodes: keys } : {};
  if (keys.length > 256) next = await post('/documents/selection', { nodes: keys });
  if (mine !== lastPick) return; // a newer pick has replaced this one
  picked = next;
  table.ajax.reload(); // from the first page
}

// The parts of a request that decide which rows match, not their order or the page
const filtersOf = ({ search, columns, searchBuilder, searchPanes }) =>
  JSON.stringify([
    search,
    columns.map(({ data, search, columnControl }) => [data, search, columnControl]),
    searchBuilder,
    Object.entries(searchPanes ?? {}).filter(([, values]) => Object.keys(values).length), // the panes with a choice
  ]);

table.on('draw', async () => {
  const params = table.ajax.params();
  const filters = filtersOf(params);
  if (filters === graphFilters) return; // a page turn, a sort or a pick
  graphFilters = filters;
  const mine = ++lastGraph;
  let answer;
  try {
    answer = await post('/documents/graph', params);
  } catch (error) {
    if (mine === lastGraph) graphFilters = undefined; // the next draw asks again
    throw error;
  }
  if (mine !== lastGraph || answer.error) return; // the graph stays as it is
  drawGraph(answer.nodes); // null when too many match: all its nodes, unrestricted
  const filtered = answer.matched !== answer.total; // equal when nothing is filtered: no notice
  const number = answer.bounded ? `more than ${answer.matched}` : answer.matched;
  showNotice(answer.too_many && filtered ? `Too many matches to show in the graph: ${number}` : '');
});
```

- **Check `response.ok`.** A refused selection answers with an object that holds neither `nodes` nor `selection`. Sent
  with the next draw, it would show every row as if nothing were picked. Here `post` throws, and the table and the graph
  stay as they were; catch the error of `pick` where the graph calls it, and tell the user.
- **Drop a late answer.** Two answers can arrive in the other order than they were asked for, so only the newest pick
  and the newest graph request count.
- **Ask for the graph only when a filter changed.** A page turn, a sort and a pick are draws too, but none of them
  changes which rows match the filters. After a failed request the next draw asks again.
- `drawGraph` and `showNotice` are your own: `drawGraph(null)` shows all the graph's nodes, `drawGraph(keys)` only
  those, and an empty list none.

(MEASURED 2026-12-23 in Node 26: the script was run with DataTables 3.1.8 in jsdom, against a stand-in for the routes:
the first draw, a page turn, a sort, two searches, and picks sent as a list, stored and refused. A refused graph
request, answers out of order, a bounded count, an older total and the filters other than the search were run against
stand-ins for DataTables too. It was not run in a browser.)

Source: PRD-F48 and PRD-O9 for `ranked`, PRD-F31 for the scope, PRD-C15 for the total cache, PRD-P13 and PRD-C12 for
the page length; `tests/test_usage.py` runs the Python of this section as written.

## Graph data inside a SQL database

Some SQL databases hold a graph and match patterns in it. The app's own select does the graph work, and `SQLTable` pages
its rows like those of any subquery: search, order, paging, counts and option lists need nothing new. The library
follows no edge itself. SQLAlchemy has no construct for a graph pattern, so the select is SQL text, whose columns are
given names and types with `.columns(...)`, or a view.

The examples hold five people and six edges that say who knows whom. Three of the others know one of the people, and one
of the three has two edges to that person.

**Never format text from a request into a pattern,** nor into the `$$...$$` of AGE's `cypher()`: it is SQL or Cypher, and
the text can end it and add its own. Keep the pattern constant and filter its rows with a
[scope](#one-users-part-of-the-graph). In a pattern of SQL Server or Oracle a value may also be bound, with
`.bindparams(...)`. **Never put a bound value inside `$$...$$`:** PostgreSQL reads all of it as one text, so there is no
place to bind. psycopg2 writes the value into that text, where it can end it as formatted text does, and asyncpg leaves
the placeholder standing. With AGE, filter the view with a scope.

### On SQL Server

A node table is an ordinary table to a query, so it is declared like one. A pattern over its edges is a select with
`MATCH`:

```sql
CREATE TABLE person (id INT PRIMARY KEY, name VARCHAR(40), age INT, team VARCHAR(20)) AS NODE;
CREATE TABLE knows (id INT PRIMARY KEY, since INT) AS EDGE;
```

```python
import sqlalchemy as sa

from datatables_backend import Column
from datatables_backend.sqlalchemy import SQLTable

person = sa.Table(
    'person',
    sa.MetaData(),
    sa.Column('id', sa.Integer, primary_key=True),
    sa.Column('name', sa.String(40)),
    sa.Column('age', sa.Integer),
    sa.Column('team', sa.String(20)),
)
people_table = SQLTable(person, [Column('id'), Column('name'), Column('age'), Column('team', options=True)])

friends = (
    sa.text("""
        SELECT k.id AS edge_id, p.id AS person_id, f.id AS friend_id,
          f.name AS name, f.age AS age, f.team AS team, k.since AS since
        FROM person AS p, knows AS k, person AS f
        WHERE MATCH(p-(k)->f)
    """)
    .columns(
        sa.column('edge_id', sa.Integer),
        sa.column('person_id', sa.Integer),
        sa.column('friend_id', sa.Integer),
        sa.column('name', sa.String),
        sa.column('age', sa.Integer),
        sa.column('team', sa.String),
        sa.column('since', sa.Integer),
    )
    .subquery('friends')
)
friends_table = SQLTable(
    friends,
    [
        Column('edge_id'),
        Column('person_id'),
        Column('friend_id'),
        Column('name'),
        Column('age'),
        Column('team', options=True),
        Column('since'),
    ],
    unique_key='edge_id',
)
```

A reflected node table (`autoload_with=engine`) serves as well, as only the declared columns are read. A path of any
length (`SHORTEST_PATH`) works too, except for SearchPanes' counts, and must not be put in a view
([the entry](databases.md#a-shortest_path-source-has-no-searchpanes-counts)).

### On Oracle

A property graph is a view of ordinary tables, which `GRAPH_TABLE` matches a pattern in (Oracle Database 23ai or later).
The tables themselves are declared as always; the pattern is a select:

```sql
CREATE TABLE person (id NUMBER(10) PRIMARY KEY, name VARCHAR2(40), age NUMBER(10), team VARCHAR2(20));
CREATE TABLE knows (
  id NUMBER(10) PRIMARY KEY,
  person_id NUMBER(10) REFERENCES person,
  friend_id NUMBER(10) REFERENCES person,
  since NUMBER(10)
);
CREATE PROPERTY GRAPH people
  VERTEX TABLES (person KEY (id) PROPERTIES (id, name, age, team))
  EDGE TABLES (
    knows KEY (id)
      SOURCE KEY (person_id) REFERENCES person (id)
      DESTINATION KEY (friend_id) REFERENCES person (id)
      PROPERTIES (id, since)
  );
```

```python
import sqlalchemy as sa

from datatables_backend import Column
from datatables_backend.sqlalchemy import SQLTable

friends = (
    sa.text("""
        SELECT edge_id, person_id, friend_id, name, age, team, since
        FROM GRAPH_TABLE (
          people MATCH (p IS person) -[k IS knows]-> (f IS person)
          COLUMNS (
            k.id AS edge_id, p.id AS person_id, f.id AS friend_id,
            f.name AS name, f.age AS age, f.team AS team, k.since AS since
          )
        )
    """)
    .columns(
        sa.column('edge_id', sa.Integer),
        sa.column('person_id', sa.Integer),
        sa.column('friend_id', sa.Integer),
        sa.column('name', sa.String),
        sa.column('age', sa.Integer),
        sa.column('team', sa.String),
        sa.column('since', sa.Integer),
    )
    .subquery('friends')
)
friends_table = SQLTable(
    friends,
    [
        Column('edge_id'),
        Column('person_id'),
        Column('friend_id'),
        Column('name'),
        Column('age'),
        Column('team', options=True),
        Column('since'),
    ],
    unique_key='edge_id',
)
```

### On PostgreSQL with Apache AGE

`cypher()` returns AGE's own type, `agtype`, which PostgreSQL neither searches nor compares with text or a date. Cast each
column in a view, once, and give the library the view:

```sql
LOAD 'age';
SET search_path = ag_catalog, "$user", public;
CREATE VIEW public.friends AS
  SELECT edge_id::bigint, person_id::bigint, friend_id::bigint, name::text, age::int, team::text, since::int
  FROM cypher('people', $$
    MATCH (p:Person)-[k:KNOWS]->(f:Person)
    RETURN id(k), p.id, f.id, f.name, f.age, f.team, k.since
  $$) AS (
    edge_id agtype, person_id agtype, friend_id agtype, name agtype, age agtype, team agtype, since agtype
  );
```

```python
import sqlalchemy as sa

from datatables_backend import Column
from datatables_backend.sqlalchemy import SQLTable

friends = sa.Table(
    'friends',
    sa.MetaData(),
    sa.Column('edge_id', sa.BigInteger),
    sa.Column('person_id', sa.BigInteger),
    sa.Column('friend_id', sa.BigInteger),
    sa.Column('name', sa.Text),
    sa.Column('age', sa.Integer),
    sa.Column('team', sa.Text),
    sa.Column('since', sa.Integer),
)
friends_table = SQLTable(
    friends,
    [
        Column('edge_id'),
        Column('person_id'),
        Column('friend_id'),
        Column('name'),
        Column('age'),
        Column('team', options=True),
        Column('since'),
    ],
    unique_key='edge_id',
)
```

Cast text with `::text` and not with `::varchar`, which keeps the quotes of the JSON value. The app's connections need
neither `LOAD` nor the `search_path` to read the view; a `cypher()` in the app's own select needs both on each
connection ([the entry](databases.md#apache-age-is-read-through-a-view-that-casts-its-agtype)). CI does not run AGE: this
part was measured by hand.

**The view reads the graph with its owner's rights.** Row-level security policies on the graph's tables then filter
nothing for the role that asks. Where you rely on them, create the view `WITH (security_invoker = true)` and grant that
role `SELECT` on the graph's tables
([the entry](databases.md#a-view-over-an-age-graph-applies-its-owners-row-level-security)).

### The key names a match, not a node

A pattern gives one row for each match, so a node that matches four times is four rows. The library cannot see that:
it takes `unique_key` at its word and counts the rows it is given. In `friends` a row is an edge, so its key is the
edge's. The two people are no key: nothing stops a second edge between them. A pattern of several edges needs the key of
each of them.

A table of nodes needs a select that gives each node once:

```python
known = sa.select(friends.c.friend_id, friends.c.name, friends.c.age, friends.c.team).distinct().subquery('known')
known_table = SQLTable(
    known, [Column('friend_id'), Column('name'), Column('age'), Column('team', options=True)], unique_key='friend_id'
)
```

What the two declarations answer for "the people somebody knows", with six edges that end at three people:

| Declaration | `recordsTotal` | The person with four edges | The count of `red` in SearchPanes |
|---|---|---|---|
| `SQLTable(friends, ..., unique_key='friend_id')` | 6, which is wrong | four rows | 4 |
| `known_table` | 3 | one row | 1 |

The first one raises nothing. Its rows have no fixed order among equal keys either, so a page can repeat or miss one.
Without any `unique_key` the table is refused when it is built (`SchemaError`), so the mistake is only ever a key that is
not unique. This finds the keys that several rows share, whatever the number of columns:

```python
def repeated(source, *key):
    columns = [source.c[name] for name in key]
    return sa.select(*columns).group_by(*columns).having(sa.func.count() > 1)
```

`session.execute(repeated(friends, 'edge_id'))` must give no row. It says so for the rows of that moment only: have the
database enforce the key, as the primary keys above do (AGE numbers its edges itself), or run the query again as the data
changes.

### One user's part of the graph

Keep the start of the pattern as a column and restrict it with a scope. A scope must use the columns of the table's own
source. For `friends_table` that is `friends`, and `recordsTotal` is then the number of that person's edges:

```python
async def friends_of(params, session, person_id):
    return (await friends_table.fetch(params, session, scope=friends.c.person_id == person_id)).to_dict()
```

The source of `known_table` is `known`, so its scope is on `known`, and asks for the nodes by their key:

```python
async def known_by(params, session, person_id):
    theirs = sa.select(friends.c.friend_id).where(friends.c.person_id == person_id)
    return (await known_table.fetch(params, session, scope=known.c.friend_id.in_(theirs))).to_dict()
```

Take `person_id` from the server's own data or check that the user may see that person: a scope is trusted as it is.

(MEASURED 2026-12-23 on SQL Server 2025 and 2022, Oracle Database Free 23.26.4, and PostgreSQL 18.6 with AGE 1.8.0.
PostgreSQL itself has no graph queries: [the entry](databases.md#postgresql-has-no-graph-queries-of-its-own).)

Source: PRD-D11 for the key, PRD-F31 for the scope, PRD-R8 for the counts. `tests/test_sql_vector_sqlserver.py` and
`tests/test_sql_vector_oracle.py` run the SQL and the Python of the two engines' parts as written, with what follows
them (`tests/graph_recipe.py`).

## The page's request: a form or JSON

The FastAPI dependency reads the request from the body when there is one, and from the query string when there is
none; it never merges the two (DataTables adds a cache-buster `_` to the query of every request, POST included). A
body that is a JSON object is read as JSON whatever its Content-Type; any other body is read as a form. DataTables'
default POST is a form, so `ajax: { url, type: 'POST' }` needs nothing more, as the README shows, given
`python-multipart`, which the `fastapi` extra installs: Starlette reads every body sent with a form media type
through it, a urlencoded one too, and without it such a POST is a 500. A GET and a JSON body do not need it. To send
JSON instead:

```js
ajax: { url: '/users/table', type: 'POST', submitAs: 'json' },
```

DataTables 3.1.5 keeps the form's Content-Type for `submitAs: 'json'` unless the page sets another (READ,
`dataTables.mjs`: the default `contentType` at line 621, `submitAs` setting JSON only if none is set at lines 641-646;
not run), so the JSON travels under the form type. **0.1.0rc1 reads a JSON body only under
`Content-Type: application/json`**, and answers this request with a 422: with rc1, add `contentType: 'application/json'`
beside `submitAs`. The release after it reads the body whatever its Content-Type, and `submitAs: 'json'` alone is
enough, with one exception.

**The exception: another part of a FastAPI app reads the form first,** as a dependency with `await request.form()` or a
`Form()` parameter of the route does. Starlette then takes the JSON for a form, as its Content-Type says, and the body
is gone: the table request is answered 422, with what to set on the page:

```js
ajax: { url: '/users/table', type: 'POST', submitAs: 'json', contentType: 'application/json' },
```

The app's own form fields, such as a CSRF token, are not found in a JSON body, whatever its Content-Type. If your app
reads one, keep DataTables' default POST, which is a form, or send the value in a header (`ajax.headers`).

A middleware (`BaseHTTPMiddleware`) that calls `await request.form()` uses up the body of every request sent as a
form, the default POST too: call `await request.body()` before it there. And a form that another part of the app reads has Starlette's
limit of 1,000 fields, about 160 columns, or 70 with ColumnControl; `await request.form(max_fields=...)` raises it.

Use `submitAs` rather than building the JSON yourself in `ajax.data`: hooks such as ColumnControl's `preXhr` run after
`ajax.data` and add their parts to the request object, which would by then be a string. (READ from DataTables 3.1.5,
`dataTables.mjs`: the order of `ajax.data` and `preXhr` at lines 5531-5572; not run.)

A form is read up to 32,768 fields under any Content-Type and answered 422 beyond them: each field holds at least one
value, and PRD-P22 allows no more values. A multipart form, which DataTables never posts, goes through Starlette's
parser and its limit of 1,000 fields. Every request, JSON or form, holds at most 1,024 columns and 32,768 values in
all (each object, list and value under a request parameter counts one; PRD-P22) and is answered 422 beyond them, before
any part of it is read: 1,024 columns as DataTables sends them with a ColumnControl search and list, ordered by each,
are about 16,400. The FastAPI dependency reads a body up to 2 MiB and answers a longer one 413 (event
`datatables_request_too_large`) before reading more, and a longer query string too: those 1,024 columns are 272 KB as
JSON and 582 KB as a form. The body it read stays readable for the route (`request.body()`, `request.form()`). FastAPI
reads the query string before the dependency runs, so only the server's or the proxy's limit on the URL bounds what
reading it costs.
Reading a request costs at most a constant times its size, so another route bounds its body in the framework
([Flask's `MAX_CONTENT_LENGTH`](flask.md), [Django's `DATA_UPLOAD_MAX_MEMORY_SIZE`](django.md)) or the proxy.

Source: `parse_datatables_request` in `datatables_backend/fastapi.py`; PRD-A9 and its tests; `tests/test_readme.py`.

## Show a user's error on the page

A user's mistake comes back as HTTP 200 with `error` and `errorCode` in the answer. DataTables shows an `error` in a
browser `alert()` unless `DataTable.ext.errMode` says otherwise, and `errMode: 'none'` would also hide its own
configuration warnings. This page logs them instead and shows the error in an element of its own, `#users-error`:

```js
DataTable.ext.errMode = (settings, techNote, message) => console.warn(message); // no alert(); the page shows the error

const table = new DataTable('#users', {
  serverSide: true,
  processing: true,
  ajax: { url: '/users/table', type: 'POST' },
  columns: [{ data: 'id' }, { data: 'email' }, { data: 'team' }],
  columnDefs: [{ targets: '_all', render: DataTable.render.text() }], // DataTables writes a cell as HTML otherwise
});

table.on('xhr', (e, settings, json) => {
  // json is null after an HTTP error (a 422 or 500): DataTables fires `xhr` with no JSON
  document.querySelector('#users-error').textContent = json?.error ?? ''; // json.errorCode is the stable code
  // DataTables 2 and 3 before 3.1.7 leave "Processing..." showing after a failed request until a later one succeeds
  if (!json) table.table().container().querySelector('.dt-processing').style.display = 'none';
});
```

What was checked, in DataTables 3.1.5 and 3.1.6: the source of both (the default `errMode` is `'alert'`, and a failed
request fires `xhr` with a null `json`: `js/dataTables.js` line 5582 in 3.1.5, 5587 in 3.1.6), and the requests each
sends, in jsdom ([decision 007](decisions/007-columncontrol-wire-form.md): both, with ColumnControl 2.1.3;
[the example](../examples/)'s pages: 3.1.6, and 2.3.8 with ColumnControl 1.2.1, which send the same requests).

The indicator line works around DataTables itself. A server-side draw sets `doingDraw` and returns to wait for the
answer, and only a drawn answer clears it; while it is set, `processingDisplay(settings, false)` returns early. So after
a failed request both DataTables' own call to hide the indicator and `processing(false)` do nothing (`js/dataTables.js`
in 3.1.6, lines 6386, 6401, 5596 and 3696; in 2.3.8 the flag is `bDrawing`, lines 3462, 3482, 4260 and 5061). Run in
jsdom on both: without the line, the indicator stays until a later request succeeds; with it, it hides at once and shows
again on the next request. Reported upstream as
[DataTables/DataTablesSrc#417](https://github.com/DataTables/DataTablesSrc/issues/417) and fixed in DataTables 3.1.7:
run the same way in jsdom on 3.1.7 and 3.1.8, the indicator hides after a failed request without the line and shows
again on the next request, so a page on 3.1.7 or later can leave the line out. DataTables 2.3.8, the newest 2.x,
still needs it.

## What a FastAPI route returns

Return `fetch(...).to_dict()`, as the README does, or the `DTResponse` itself from a route annotated `-> DTResponse`:
both answer the same JSON, and for a value of a row that no JSON can hold, both raise the error that names the column
and the fix ([Row hooks](#row-hooks)). Every dump of the answer (`to_dict()`, `model_dump()`, `model_dump_json()`) leaves out
`error`, `errorCode`, `searchPanes`, `columnControl` and `searchBuilder` when they are unset, so a successful answer
carries only `draw`, `recordsTotal`, `recordsFiltered` and `data`; the route's OpenAPI document still lists the five
as optional. Code that read `model_dump()['error']` reads `answer.error` instead. A `null` inside them stays: the
empty entry of a SearchPanes list has the `value` `null`. `response_model_exclude_none=True` on the route would drop that
`value` too, so leave it off.

Outside FastAPI, send `model_dump_json()`, or `to_dict()` where the framework wants a dict: `to_dict()` holds the
values `model_dump_json()` writes (ISO 8601 dates and durations, a `Decimal` as text, a set as a list, `null` for a
float NaN or infinity), so Flask's `jsonify`, Django's `JsonResponse` and Python's `json` send what a FastAPI route
sends. `response.data` keeps the rows' own Python values; `model_dump()` does too, but for binary values, which every
dump writes as text.

## The route's OpenAPI document

`DataTablesParams` reads the raw request, so FastAPI sees no body and no 422 on its route, and the document shows
neither. Pass the adapter's descriptions to the route:

```python
from datatables_backend.fastapi import DATATABLES_OPENAPI_REQUEST, DATATABLES_OPENAPI_RESPONSES


@app.post('/users/table', responses=DATATABLES_OPENAPI_RESPONSES, openapi_extra=DATATABLES_OPENAPI_REQUEST)
async def users_table_route(params: DataTablesParams, session: SessionDep) -> dict[str, Any]:
    return (await users.fetch(params, session)).to_dict()
```

- `DATATABLES_OPENAPI_RESPONSES` documents the 200 as `DTResponse` (a user's mistake included, with `error` and
  `errorCode`), the 422 for a malformed request as the object it is
  (`{"detail": {"message": ..., "event": ..., "parameter": ..., "draw": ...}}`, not FastAPI's list of validation
  errors), and the 400 for a client that disconnected.
- `DATATABLES_OPENAPI_REQUEST` documents the body: the JSON object field by field, and a form
  (`application/x-www-form-urlencoded`, `multipart/form-data`) as text fields only. OpenAPI cannot type DataTables'
  bracketed keys (`columns[0][search][value]`): its `deepObject` style leaves a nested object or a list undefined
  (READ, OpenAPI 3.2.0, the style table), so a typed form schema would describe what no client sends. The JSON schema
  holds no `$ref`, since a route's extra OpenAPI cannot add components: a SearchBuilder group inside a group is an
  untyped object. Leave it out of a GET route, which reads the query string; OpenAPI 3.1, which FastAPI writes, has
  no parameter for a whole query string.

Source: `datatables_backend/fastapi.py`; PRD-A13 and its tests.

## A route without FastAPI

The library needs no framework: a route in Flask, Django, Litestar or any other reads the request's body and query
string, and answers with the status and JSON body this function returns. It does what the FastAPI adapter does, and
`datatables_backend/fastapi.py` is the model to compare with. [flask.md](flask.md) and [django.md](django.md) give the
whole route in Flask and in Django (where `DjangoTable` answers from a model's QuerySet), with what each framework's
request object gives:

```python
from contextlib import suppress
import json
from typing import Any
from urllib.parse import parse_qsl

from sqlalchemy.orm import Session

from datatables_backend import MalformedRequestError, parse_request

MALFORMED = 'The table request is malformed: send it as a JSON object or as a form.'


def users_table_answer(body: bytes, query_string: str, session: Session) -> tuple[int, dict[str, Any]]:
    """The HTTP status and JSON body that answer a DataTables request, from its raw body and query string."""
    try:
        params = parse_request(request_data(body, query_string))
    except MalformedRequestError as exc:  # not a request the library can read: its message names no value
        detail: dict[str, Any] = {'message': str(exc), 'event': exc.event}
        if exc.parameter is not None:  # the request parameter the message names
            detail['parameter'] = exc.parameter
        if exc.draw is not None:  # the request's own draw, when that part could be read
            detail['draw'] = exc.draw
        return 422, {'detail': detail}
    except (ValueError, RecursionError):  # a form not UTF-8 or over 32,768 fields; a request nested too deep to read
        return 422, {'detail': {'message': MALFORMED, 'event': MalformedRequestError.event}}
    return 200, users.fetch_sync(params, session).model_dump(mode='json')


def request_data(body: bytes, query_string: str) -> dict[str, Any] | list[tuple[str, str]]:
    """The body when there is one, else the query string; never the two merged. A body that is a JSON object is read
    as JSON whatever its Content-Type, since DataTables' `submitAs: 'json'` keeps the form's; any other is a form."""
    if not body.strip():
        return parse_qsl(query_string, keep_blank_values=True)
    data = None
    if body.lstrip().startswith(b'{'):
        with suppress(ValueError, RecursionError):  # not JSON after all, or nested too deep to decode: a form
            data = json.loads(body)
    if isinstance(data, dict):
        return data
    return parse_qsl(body.decode(), keep_blank_values=True, max_num_fields=32_768)
```

- Answer with the returned status and the body as JSON. A user's mistake (`invalid_filter` and the other codes) is a
  200 with `error` and `errorCode`, as with the adapter; only a request the library cannot read is a 422, with the
  message, its event, the parameter it names and the request's `draw` in `{"detail": {...}}`.
- Put nothing else of the request into the 422: its message names at most a parameter, never a value. The 32,768-field
  limit is the adapter's: PRD-P22's values, of which each field holds at least one.
- `json.loads` keeps the last value of a key that a JSON body holds twice, where the adapter answers 422. DataTables
  never sends one.
- Neither this function nor `parse_request` limits the size of the body, which your framework has read by then: set its
  own limit (the adapter's is 2 MiB). `parse_request` refuses more than 1,024 columns or 32,768 values. A `DTParams`
  that FastAPI or your own code validates without it has no such limit.
- `request_data` reads a URL-encoded form, which is what DataTables posts. A `multipart/form-data` body is not:
  pass the framework's parsed form to `parse_request` instead, which reads anything with a `getlist` method or a list
  of key-value pairs.
- An async route (an `AsyncSession`) calls `await users.fetch(params, session)` in place of `fetch_sync`. A failure
  that is not the user's raises out of `fetch_sync`, as described next.

The function names no framework, so the project adds none to test it: `tests/test_usage.py` runs it as written on
SQLite, with a form, a JSON body and a query string, and with the requests it refuses.

## A failure that is not the user's

`fetch` answers a user's mistake and raises everything else (a lost connection, a missing table, a bug). To answer
those to the page too, rather than with a 500 that DataTables reports only as "Ajax error", catch them in the route,
log them, and answer `DTResponse.query_failed`:

```python
log = logging.getLogger(__name__)


@app.post('/users/table')
async def users_table_route(params: DataTablesParams, session: SessionDep) -> dict[str, Any]:
    try:
        return (await users.fetch(params, session)).to_dict()
    except Exception:  # not the user's mistake: the user sees a fixed text, the log keeps the cause
        log.exception('users_table_failed')
        return DTResponse.query_failed(params.draw).to_dict()
```

`log.exception` writes the driver's own error to your log, and SQLAlchemy's holds the statement's values, the user's search among them: create the engine with `hide_parameters=True` where the log must not hold them. PostgreSQL's own message can still quote a value of a row.
The answer is HTTP 200 with `errorCode` `query_failed` and the text "The table query failed.", which names nothing of
the request; pass a text of yours as `message` (RUN 2026-11-29 with FastAPI's test client, on a table whose `fetch`
raised). `USER_ERROR_CODES` tells the two apart where you read answers.

One stored value that its column's type cannot read fails every page that holds its row, as it does with SQLAlchemy
alone: a name that an `Enum` no longer has, or on SQLite an empty text or `3/5/2024` in a `Date` column, as an import
leaves it. Python's error names neither the row nor always the column. [How to show such a table all the
same](databases.md#one-stored-value-that-its-type-cannot-read-fails-the-page).

## A table called from your own code

Nothing in a table needs a DataTables client. A tool, a job or an API that pages by `offset` and `limit` builds the
request from a mapping with `parse_request`, and passes `fetch` or `fetch_sync` the same keywords a route does. Here
`documents` is a `SQLTable` over `documents_table` with the columns `id` and `title` and a `vector_search`:

```python
from collections.abc import Sequence
from typing import Any

from sqlalchemy.orm import Session

from datatables_backend import parse_request


def list_documents(
    session: Session,
    tenant: int,  # from the caller's identity, never from its arguments
    offset: int = 0,
    limit: int = 50,
    title: str = '',
    vector: Sequence[float] | None = None,
) -> dict[str, Any]:
    """A page of the tenant's documents and how many match, or the error that says what to change."""
    params = parse_request(
        {
            'start': offset,
            'length': limit,
            # the columns a search or an order may name; each row holds every declared column
            'columns': [{'data': 'id'}, {'data': 'title', 'search': {'value': title}}],
        }
    )
    scope = documents_table.c.tenant_id == tenant
    answer = documents.fetch_sync(params, session, scope=scope, query_vector=vector)
    if answer.errorCode is not None:  # refused: no rows, and `error` says what to change
        return {'error': answer.error, 'error_code': answer.errorCode}
    return {'total': answer.recordsFiltered, 'rows': answer.to_dict()['data']}
```

- **The request.** `start` and `length` are the offset and the limit. A column's `search.value` filters that column,
  every word found in it, and `'search': {'value': ...}` searches the listed columns alone. With no `order` the rows
  come by the unique key, ascending, so pages never overlap or skip a row; `'order': [{'column': 1, 'dir': 'desc'}]`
  orders by the second listed column, the key still breaking ties.
- **The keywords.** With `query_vector` the rows are the nearest, nearest first while the request has no order
  ([Rows found by meaning](#rows-found-by-meaning-the-table-runs-the-search)); `query_text` beside it fuses a full-text
  ranking. `ranked` takes the keys a search of the app's own found, best first
  ([pass their keys](#rows-found-by-meaning-pass-their-keys-to-fetch)), and `cache_namespace` names the data source
  in a shared total cache ([A shared total cache](#a-shared-total-cache)). `await documents.fetch(...)` takes the same
  on an `AsyncSession`.
- **The answer.** `recordsFiltered` counts the rows that match, `recordsTotal` those the scope and the `base_filter`
  leave, and `data` holds the page. A mistake the caller can fix comes back with `errorCode` (one of the codes of
  PRD-E2 in [the PRD](PRD.md)) and `error`, which says what to change, and no rows; reading only `data` would take a
  refusal for an empty page. Any other failure raises, as [above](#a-failure-that-is-not-the-users).

The bounds are those of every request:

- **`limit`** is 1 to `max_length` (1,000 unless `parse_request(..., max_length=...)` sets another), or -1 for every
  row from `offset`, which is answered only while at most `max_length` rows remain and is otherwise refused with
  `page_out_of_range` ([Page length](#page-length)). `offset` is at least 0; past the last row the page is empty.
  Outside these bounds `parse_request` raises `MalformedRequestError`, naming `length` or `start`: an API that takes
  them from its client checks them first, so that its error names its own parameters.
- **A search or filter text** holds at most 255 code points (`value_too_long`) and 16 words (`too_many_words`), and no
  control character (`invalid_character`); `query_text` holds at most 1,000 code points and no control character.
  Bound a text before the app embeds it into `query_vector`, which `fetch` cannot do.
- **With `query_vector`** at most `top_k` rows match (100 by default, at most 1,000): `recordsFiltered` is never more,
  and the pages end there. `ranked` holds at most 256 different keys; more raise `ValueError`.

Source: `parse_request`'s docstring; PRD-P13, PRD-O3, PRD-O4, PRD-F14, PRD-F49 and PRD-E2. `tests/test_usage.py` runs
the function as written on SQLite, by meaning through sqlite-vec too.

## Slow queries and timeouts

The library sets no timeout and cancels no query: a request runs until the database or OpenSearch answers. On a large
table, set a limit where the query runs, as [above](#a-route-that-strangers-can-reach). Each engine's setting is listed in
[databases.md](databases.md#the-library-sets-no-timeout-each-engine-has-its-own):

- **SQL:** a statement timeout on the database (PostgreSQL's `statement_timeout`, MySQL's `max_execution_time`,
  MariaDB's `max_statement_time`), or on the driver (pyodbc's `timeout` for SQL Server). On SQLite, a progress handler
  can stop a query. When a timeout fires, `fetch` raises the driver's error, mostly wrapped in SQLAlchemy's `DBAPIError`; asyncpg's `command_timeout` and a connection lost under asyncpg or SQL Server's async driver raise Python's or another error, so catch `Exception`, as the route [above](#a-failure-that-is-not-the-users) does.
  That is a failure that is not the user's, answered as [above](#a-failure-that-is-not-the-users).
- **OpenSearch:** the client's `timeout` (opensearch-py waits 10 seconds by default) raises `ConnectionTimeout`. A
  search timeout on the cluster (`search.default_search_timeout`) gives an answer with `timed_out` set, which holds
  only part of the hits. `fetch` raises `PartialResultError` for it and logs `opensearch_answer_partial` (PRD-E9,
  PRD-E14), so a partial page is never shown as complete. A filtered search by meaning on Elasticsearch whose exact search or count is cut is answered by the engine's own search
  instead ([above](#on-opensearch-and-elasticsearch)), and raises when that is partial too.
- **MongoDB:** `timeoutMS` in the client's address ends a request that takes longer with PyMongo's `ExecutionTimeout` or `NetworkTimeout`. A search
  over a number, date or `many=True` column makes text of every document's value, and one request of the largest size took up to 14 s over 30,000 documents (MEASURED on 8.0.40). [What the largest request costs](databases.md#the-largest-request-takes-seconds-to-minutes-on-a-large-table) on each engine is in databases.md.

On SQL, the search box is the slow part on a large table. It searches its searchable columns for each word of the
term with `LIKE '%word%'` (`ILIKE` on PostgreSQL), and INFERRED, no ordinary index serves a pattern that starts with
`%`, so the database reads every row: for the count of a search, and for its page too when the search matches few
rows. MEASURED (PostgreSQL and MySQL on a 4 vCPU, 8 GiB server, SQLite on an arm64 workstation, warm): the count takes
about 0.4 s per million rows, so about 4 s at 10 million rows. The page of a search that matches many rows, or a page
in key order without a search, takes about 1 ms at every size. Up to 10 million rows, the page of a search that matches
almost no row takes as long as the count on MySQL and SQLite, and about three times as long on PostgreSQL: 13 s at
10 million rows, after a 4.6 s count. On OpenSearch the same search, its exact count included, takes about 20 ms warm
at 10 million documents. The numbers are in [decision 019](decisions/019-the-filtered-count-on-large-tables.md).

The cure is the OpenSearch backend (above) or, INFERRED, an index that serves a substring search. On PostgreSQL, the
`pg_trgm` extension's GIN index serves `ILIKE '%word%'` (from its documentation, not run): `CREATE EXTENSION pg_trgm`,
then `CREATE INDEX ON items USING gin (name gin_trgm_ops)`. NOT MEASURED here: whether, and how much, it saves on
these tables, and whether the planner picks it over walking the key's index for a page. INFERRED: the box joins its
columns by `OR`, so an index helps only when every searchable column has one. A column that does not hold text is
searched through an expression that writes it as text (such as `CAST(amount AS VARCHAR)`), which needs an index on
that same expression. `searchable=False` leaves a column out of every search; declare it on a column nobody searches
by its text. MySQL, MariaDB, SQL Server and SQLite have no index that `LIKE '%word%'` on the table itself uses (from
their documentation, not run): their full-text indexes answer their own query syntax, which the library does not
write.

The library does not stop a query when its client leaves; whether anything does is up to the application's stack.
With FastAPI on uvicorn, a route keeps running after its client disconnects, whether it is `async def` or `def`. Its
answer is then sent to nobody (MEASURED 2026-11-29: an `async def` and a `def` route, each taking `DataTablesParams`
and waiting 2 seconds, with the client gone after 0.3 seconds, each ran to its end on Starlette 1.10.0 with FastAPI
0.165.0 and on Starlette 0.40.0 with FastAPI 0.133.0, both on uvicorn 0.55.0). A timeout on the database is what
bounds the work.

The library has no background jobs, polling or webhooks. A DataTables request is interactive, and the page drops an
answer whose `draw` is stale. Jobs need storage, workers and authorisation. Those belong to the application, as
exports do (a non-goal of the PRD).

## An untested database or driver

The first time a process answers from a SQL dialect and driver that CI does not run, the library logs one WARNING on
the `datatables_backend` logger (one line, wrapped here):

```text
datatables_untested_backend: the SQL dialect 'ibm_db_sa' with the driver 'ibm_db' is not one the library's tests
run. Where the library writes SQL for one engine, this one gets the generic form, which it may answer differently.
The backends the library supports: https://github.com/hniedner/datatables-backend#backends
```

The record's `extra` holds `dialect` and `driver`. The key is SQLAlchemy's `dialect.name` and `dialect.driver`, so
`postgresql+psycopg_async` is `postgresql` with `psycopg`. The server's version is not compared, so another version of a
supported database logs nothing. Two fetches that start at the same moment in a fresh process may both log it.

[A database the library does not list](other-databases.md) says what the general form can get wrong, and has a script
that checks it. Once you have checked your database yourself, drop the record with a filter on the library's logger:

```python
import logging


class KnownBackend(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return not record.getMessage().startswith('datatables_untested_backend')


logging.getLogger('datatables_backend').addFilter(KnownBackend())
```

Source: PRD-A14 and its tests.

## DuckDB in an async app

DuckDB has no async driver, so `fetch` cannot run on it ([the entry](databases.md#only-fetch_sync-runs)). It runs
inside the app's process, so an async driver would only move each query to a thread, which the app does itself: a route
hands `fetch_sync` to a thread with `asyncio.to_thread`, and each call opens its own `Session`, so no connection is
used by two threads at once:

```python
import asyncio
from typing import Any

from fastapi import FastAPI
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from datatables_backend import Column, DTParams
from datatables_backend.fastapi import DataTablesParams
from datatables_backend.sqlalchemy import SQLTable

engine = create_engine('duckdb:///analytics.duckdb')
engine.dialect.supports_native_decimal = True  # before first use: rows keep every digit (docs/databases.md)
events = SQLTable(events_table, [Column('id'), Column('kind'), Column('amount')])

app = FastAPI()


def events_answer(params: DTParams) -> dict[str, Any]:
    with Session(engine) as session:  # its own session, and so its own connection, for each call
        return events.fetch_sync(params, session).to_dict()


@app.post('/events/table')
async def events_table_route(params: DataTablesParams) -> dict[str, Any]:
    return await asyncio.to_thread(events_answer, params)
```

`events_table` is your SQLAlchemy `Table`. A route declared with `def` instead of `async def` gets the same from
FastAPI, which runs it in its thread pool. `tests/test_usage.py` runs this block on a DuckDB file, eight requests at
once.

Source: PRD section 5 (DuckDB runs `fetch_sync` only); `docs/databases.md`.

## The library's log in structlog

The library logs through the standard library's `logging`, under the logger `datatables_backend`: a user's mistake, a
malformed request, a mapping check that could not run, a limit by the last day there is (`datatables_limit_by_the_last_day`) and an untested backend at WARNING, and an OpenSearch or
Elasticsearch answer that is partial or cannot be verified at ERROR (the `opensearch_answer_*` events, under those names
for both). Each record's message starts with a fixed event name (such as
`datatables_number_unreadable`) and its fields are record attributes (such as `error_code`, `column`, `parameter`,
`index`), never a value the client sent. The attribute keeps Python's `error_code`, where the answer's key is
`errorCode`. The event names are stable from 1.0, like the error codes, so renaming one is a breaking change. The
attributes are not promised, nor the level beyond a refusal's WARNING (PRD-E13), and a release may add an event. An app
on structlog renders them with its own processors through `ProcessorFormatter`, with `ExtraAdder` to keep the fields:

```python
import logging

import structlog

handler = logging.StreamHandler()
handler.setFormatter(
    structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=[structlog.stdlib.add_log_level, structlog.stdlib.ExtraAdder()],
        processors=[structlog.stdlib.ProcessorFormatter.remove_processors_meta, structlog.processors.JSONRenderer()],
    )
)
logging.getLogger('datatables_backend').addHandler(handler)
```

A refused number then logs `{"event": "datatables_number_unreadable", "level": "warning", "error_code":
"invalid_number", "column": "age"}` (RUN 2026-11-29 with structlog 26.1.0, on SQLite).

## SearchPanes

**On the page, SearchPanes 3, the version for DataTables 3, needs a paid licence:** it belongs to
[DataTables Plus](https://datatables.net/plus), and without a key it shows the badge "Evaluation Mode", which can cover
the table's Next button. SearchPanes 2, for DataTables 2, is under the MIT licence. SearchBuilder and ColumnControl are
free in both.

Declare `options=True` on each column whose pane lists its values, and give the panes `show: true` on the page:

```python
tickets = SQLTable(
    ticket_table,
    [Column('id'), Column('title'), Column('status', options=True), Column('priority', options=True)],
    max_options=1000,  # the default: a column with more distinct values gets no list
)
```

```js
new DataTable('#tickets', {
  serverSide: true,
  ajax: { url: '/tickets/table', type: 'POST' },
  layout: { top1: 'searchPanes' },
  searchPanes: { columns: [2, 3] }, // the columns that have a list, and no pane for any other
  columns: [{ data: 'id' }, { data: 'title' }, { data: 'status' }, { data: 'priority' }],
  columnDefs: [
    { searchPanes: { show: true }, targets: [2, 3] },
    { targets: '_all', render: DataTable.render.text() }, // DataTables writes a cell as HTML otherwise
  ],
});
```

- **The lists.** Every SearchPanes request carries `searchPanes_options`, and the answer to it carries
  `searchPanes.options`: for each request column whose declared column has `options=True`, keyed by its `data`, every
  distinct value with the rows that hold it under the table's `base_filter` and the request's `scope`. The rows that
  hold no value (NULL, or `''` where the column stores text) are one entry with `value: null`, last, which the pane
  shows as its empty message. A list is whole or absent: a column with more entries than `max_options` gets none, its
  pane shows "No data available in table", and the library logs the WARNING `datatables_too_many_options` naming the
  column. Without `show: true` (or a `threshold`) SearchPanes hides a pane whose column has many distinct values for
  the table's size. The same `options=True` also puts the column's list in `columnControl` on every answer, for
  ColumnControl's `searchList` ([ColumnControl list options from the data](#columncontrol-list-options-from-the-data)).
- **A saved state.** With `stateSave: true` the choices in the panes are back after a reload, and the first request sends
  them. Name the columns with a list in `searchPanes.columns`, as above: without it SearchPanes makes a pane for every
  column and hides those without a list, but after a reload it shows them, each empty ("No data available in table").
  RUN on 2026-12-30 in Chromium, with DataTables 3.1.8 and SearchPanes 3.0.1, and with DataTables 2.3.8 and SearchPanes
  2.3.5.
- **A request and its answer.** With `open` selected in the status pane, the form body SearchPanes adds to the
  request is:

  ```text
  searchPanes[status][0]=open
  searchPanes_null[status][0]=false
  searchPanes_options[cascade]=false
  searchPanes_options[viewCount]=true
  searchPanes_options[viewTotal]=false
  searchPanesLast=status
  ```

  A pane without a selection sends nothing; with `submitAs: 'json'` the selection is
  `"searchPanes": {"status": {"0": "open"}, "priority": {}}`. The answer finds the rows whose status is `open` and
  lists every pane's values ([decision 020](decisions/020-searchpanes-on-the-wire.md) holds what was sent and read):

  ```json
  "searchPanes": {"options": {
    "status": [{"label": "closed", "value": "closed", "total": 7, "count": 7},
               {"label": "open", "value": "open", "total": 5, "count": 5}],
    "priority": [{"label": "high", "value": "high", "total": 4, "count": 4},
                 {"label": "low", "value": "low", "total": 8, "count": 8}]
  }}
  ```

- **What it costs.** The lists are read on every request whose columns include an `options=True` column, as
  ColumnControl's lists go on every answer, after the page: on SQL two queries per listed column (a grouped count and a count of the empty rows), on OpenSearch
  one search of aggregations. A list that fits under `max_options` reads every row of its column, or every entry of the
  column's index. MEASURED on 10 million rows ([decision 021](decisions/021-the-cost-of-the-option-lists.md)), the
  grouped count of one column of 1,000 values took about 0.35 s on PostgreSQL, 1 s on MySQL and 0.43 s on SQLite
  with an index on the column, and 0.35 s, 1.9 s and 2.6 s without one, against about 0.08 s for the rest of an
  unfiltered draw on PostgreSQL. On OpenSearch the search of two lists took 0.18 s, or a few milliseconds when the
  shard request cache answered it. SearchPanes in its default mode shows
  the lists of the first answer only, so later reads change nothing on the page.
- **The options cache.** `options_cache=OptionsCache(ttl=300)` on the table keeps each list for `ttl` seconds, so it
  is read once per `ttl` (PRD-C19); share one instance between tables:

  ```python
  from datatables_backend import OptionsCache

  lists = OptionsCache(ttl=60)  # one instance for every table and request of the process
  tickets = SQLTable(ticket_table, columns, options_cache=lists)
  tickets.fetch_sync(params, session, cache_namespace='app')  # without a name nothing is kept
  ```

  A list is kept per column under its scope and base filter and the call's `cache_namespace`, which must hold
  [all else that decides what a user may see](#a-shared-total-cache). A cached list can be up to `ttl` old, listing a value no row holds any more or a count other than
  the rows a selection finds; call `clear()` after a write that must show at once. A column over `max_options` is kept
  as such, so its WARNING is logged once per `ttl`. The cache holds the listed values in the process's memory, at
  most `max_values` of them (100,000 by default, about 15 MB for values of 40 characters), the oldest lists dropped
  first. Its constructor, `clear()`, `ttl` and `max_values` are the API; `KeptList` serves the tables and may change
  in any release. A table accepts only an `OptionsCache`: there is no store protocol for the lists, and one is
  designed when an application asks for it
  ([decision 021](decisions/021-the-cost-of-the-option-lists.md)).
- **Which columns.** On SQL a column whose type is a string type or an `Enum`, an integer, a `Numeric` that is no float,
  or a `Boolean`, declared as that kind; on OpenSearch a string column with a keyword field, a `long`, `integer`,
  `short` or `byte` field, and a boolean. On OpenSearch a value longer than the keyword field's `ignore_above` (256
  under dynamic mapping) is in no list, as the field holds no term for it; it could not be selected anyway, being over
  255 characters. On SQL such a value is listed, and so is one holding a control character other than LF and CR (a
  tab), but selecting it is refused with `value_too_long` or `invalid_character`, as for any search value. A float, a date, a column with a `search_value` hook or one declared
  `searchable=False` raises `SchemaError` when the table is built. `check_mapping` reports a listed column on a
  `wildcard` field, whose counts OpenSearch gets wrong, or on a field without doc values.
- **The selection.** A selected value finds the rows that hold it as the database compares it, with no case folding,
  so each count shown is the rows it finds; under a case-insensitive collation (MySQL's default) `Red` and `red` are
  one entry. The empty entry finds the rows without a value. A selection is answered on any searchable column, also
  one you list yourself, and goes through the column's `search_value` hook, so a list of your own sends the plain value.
- **The label is HTML.** SearchPanes writes an entry's `label` into the page as HTML, so the library HTML-escapes it
  and keeps `value` as stored: a value `a<b` shows as `a<b`, and selecting it sends `a<b`. A client that renders the
  label as text would show `a&lt;b`; have it show `value`, and its own empty message for `null`. A list you add
  yourself is yours to escape.
- **Cascade and view total.** With `cascadePanes` or `viewTotal` SearchPanes rebuilds every pane from each answer
  and reads each entry's `count` beside its `total`. `count` is the entry's rows under the whole request: the base
  filter, the scope, the global, column, SearchBuilder and ColumnControl searches and the panes, except that the pane
  changed last (`searchPanesLast`) leaves out its own selection in its own list, so another of its values can still be
  added. That is what SearchPanes shows when it counts the rows itself ([decision
  022](decisions/022-searchpanes-cascade-and-view-total.md)); SpryMedia's Editor library counts under the panes'
  selections only. A ranked list (`ranked=`) is one more filter here: `count` is taken under it. Counts are read on
  each filtered draw and never cached; a draw that filters nothing (no search, no pane, no list) reads none, as `count`
  then equals `total`. On SQL a filtered draw reads each list with its counts in one statement, the grouping
  over every row joined to the grouping under the request, so the database matches them under its own collation;
  MEASURED on SQLite with 1 million rows and an index on the column, that statement took 43 ms against 44 ms for the
  list alone. So with `options_cache` on, a filtered draw in these modes still reads the list (every row, or every
  index entry, of the column), and puts it in the cache, unless the cache holds the column as over `max_options`, which
  is then neither read nor counted; a draw that filters nothing answers the cached list, so the
  totals shown can change between the two within `ttl`. On OpenSearch the counts are one more search after the lists',
  attached to the cached list: a value it lacks is not counted, and a `count` can exceed its `total`.
- **The JSON pitfall.** DataTables 2 sends no JSON body of its own, and an `ajax.data` that returns a string breaks
  SearchPanes, as it breaks ColumnControl; send the
  default form, or use DataTables 3's `submitAs: 'json'`.

A list of your own, for a column you do not declare `options=True`, goes into the dumped answer, beside the library's
lists when it sends some. Its column must be in the page's `searchPanes.columns` too, or it gets no pane:

```python
answer = (await tickets.fetch(params, session)).to_dict()
lists = answer.setdefault('searchPanes', {'options': {}})['options']
lists['owner'] = [
    {'label': html.escape(name or 'none'), 'value': name or '', 'total': rows, 'count': rows} for name, rows in owners
]
```

Read it under the table's `base_filter` and the request's `scope`, as the library does. What SearchPanes sends and
reads was run in [decision 020](decisions/020-searchpanes-on-the-wire.md).

## ColumnControl list options from the data

A ColumnControl list (`searchList`) shows the options you give it as static `options` on the control:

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

A value is text or a whole number, and a list with static `options` ignores the options in the answer
([decision 007](decisions/007-columncontrol-wire-form.md#the-lists-options-under-server-side-processing-167)). With no
`options`, it shows the list the answer carries. Every answer carries `columnControl` for each request
column whose declared column has `options=True`, keyed by the request column's `name`, else its `data`: each distinct
value as `{label, value}` under the table's `base_filter` and the request's `scope`, the label HTML-escaped as in a
SearchPanes entry, and the rows with no value as `{label: '', value: ''}`, which ColumnControl shows as "Empty" and
sends back as `''`: it finds the rows without a value, on OpenSearch a stored `''` on a column with a keyword field
included, as the entry counts them (PRD-F45). A refused answer carries them too: ColumnControl reloads its list from
every answer, and an answer without the key empties the list and drops the user's ticks from the next request
([decision 023](decisions/023-columncontrol-and-searchbuilder-lists.md)). A column over `max_options` has no entry, so
its list is hidden. Each column is read once per answer for every key that lists it, and an `options_cache` keeps it
as for SearchPanes.

A list of your own, for a column you do not declare `options=True`, goes into the dumped answer (`to_dict()`), beside
the library's: `DTResponse` refuses an argument it does not declare, so a route that returns the model itself cannot
carry it.

```python
@app.post('/tickets/table')
async def tickets_table(params: DataTablesParams, session: SessionDep) -> dict[str, Any]:
    answer = (await tickets.fetch(params, session)).to_dict()
    options = [{'label': 'Open', 'value': 'open'}, {'label': 'Closed', 'value': 'closed'}]  # or read from the data
    answer.setdefault('columnControl', {})['status'] = options  # keyed by the request column's name, else its data
    return answer
```

Read it under the table's `base_filter` and the request's `scope`, as the rows are read: read without them, the list
offers values from rows the user may not see. Use text or whole-number values (PRD-F45 reads a list's values as
text), HTML-escape the label, and add the list to every answer, a refused one included.

## SearchBuilder options from the data

Under server-side processing, SearchBuilder's `=` and `!=` on a string or number column show a text box, and the
library answers the value typed there. For a select of values instead, build the table with
`searchbuilder_options=True` when the page's SearchBuilder offers only columns declared `options=True` and dates (its
`columns` setting). Every answer that is not refused then carries `searchBuilder.options`, keyed by each request
column's `data`: the column's values as `{label, value}`, as ColumnControl's list but with no empty entry, as
SearchBuilder's own Empty condition selects those rows. SearchBuilder keeps the lists of the last answer that carried
them, so a refused answer carries none. A column over `max_options` has no entry, which breaks the builder as below:
keep such a column out of it.

```python
tickets = SQLTable(ticket_table, columns, searchbuilder_options=True)
```

A list of your own goes into the dumped answer, keyed by `data` (an entry keyed by `name` is not read):

```python
answer = (await tickets.fetch(params, session)).to_dict()
lists = answer.setdefault('searchBuilder', {'options': {}})['options']
lists['owner'] = [{'label': html.escape(name), 'value': name} for name in owners if name]  # or [] for no list
```

- Give a list to every column the builder offers except a date column, an empty one included, or send no
  `searchBuilder.options` at all. SearchBuilder picks the select or the text box once, for the first column a
  criterion picks, and keeps that choice for every other column of the same kind (string, number, formatted number
  such as a currency, array): a criterion moved from a column with a list to one without shows a disabled, empty
  select and throws a `TypeError`, and one moved the other way keeps the text box. On a column whose list is empty,
  `=` and `!=` offer nothing to pick.
- The select shows the labels and sends the picked value as text, which the library reads by the column's declared
  type.
- Read a list of your own under the table's `base_filter` and the request's `scope`, as for ColumnControl above.
- DataTables 3's SearchBuilder HTML-escapes `&`, `<`, `>` and `"` in each value it sends, and the library reads them
  back, so a value that holds `&amp;` as text from another client is read as `&`. On both majors SearchBuilder strips
  diacritics from a value typed into its text box (`Müller` is sent as `Muller`), which the server cannot restore; a
  picked value keeps them. To send them, set `DataTable.util.diacritics((s) => s)` on the page; it also turns off
  DataTables' accent folding in client-side searches on that page.

The text box, the select, the empty list and the moved criterion were run in jsdom on string and number columns with
DataTables 3.1.6 (SearchBuilder 2.1.1) and 2.3.8 (SearchBuilder 1.8.4), and the library answered a typed and a
picked value on each of the two; the other kinds are read from SearchBuilder's source: [decision
017](decisions/017-searchbuilder-options.md).

## For client authors: several values in one column

DataTables' own multi-select sends a column's selection as a regular expression, and the library reads it as a list of
values (PRD-F16): `^(red|green)$`, or `red|green`, made only of literal alternatives, matches exactly any of them.

```json
{"search": {"value": "^(red|green)$", "regex": true}}
```

A client that builds its own request can send the list as `multi_values` instead, which needs no escaping and is read
the same way (it is not part of the DataTables protocol, and the global search refuses it):

```json
{"search": {"value": "", "regex": false, "multi_values": ["red", "green"]}}
```

- An empty alternative, or an empty entry in `multi_values`, means the rows without a value (PRD-F17, PRD-F26):
  `^(|red)$` is "red or empty".
- A regular expression that holds anything beyond literal alternatives is refused with `invalid_filter`: an unescaped
  character of `. * + ? | ( ) [ ] { } \ $ ^` is such a part.
- A column search that holds both a value and a non-empty `multi_values` list is refused with `invalid_filter`.
- A list is bounded: 256 values in one list, 512 in all lists of a request ([rules.md](rules.md#requests)).

Source: PRD-F16, PRD-F17, PRD-F20, PRD-F38, PRD-F39 and the `Search` model in `protocol.py`.

## Coming from sqlalchemy2-datatables

`sqlalchemy2-datatables` (import name `datatables`) is retired; 0.7.0 is its last release, and its notice points here.
This is the same job in this library. The left column is that package's own README (0.7.0, read on PyPI).

| sqlalchemy2-datatables | datatables-backend |
| --- | --- |
| `DataTable(request_params=params, table=table, column_names=[...], engine=engine, callbacks=callbacks)`, built for each request | `SQLTable(table, [Column('id'), ...], row_hooks=RowHooks(...))`, built once (or per request, see above); `params = parse_request(request_json)` |
| `datatable.output_result()` | `(await table.fetch(params, session)).to_dict()`; `fetch_sync` for a sync `Session` or `Connection` |
| an `Engine` | a `Session` or `Connection`; `AsyncSession` or `AsyncConnection` for the async `fetch` |
| `column_names`, the names of the table's columns | `Column(name, field=..., type=...)`: the server declares each column the client may see, search and sort |
| `callbacks` (a `DTDataCallbacks`, for the `DT_*` attributes) | `RowHooks(row_id=..., row_data=..., shape=...)` |

What differs in behaviour, each stated in [rules.md](rules.md):

- A column the server did not declare cannot be filtered or sorted by; the request is answered with an error.
- A request needs a `length` of 1 to 1000, or `-1` for all rows, which are answered only when at most 1000 match
  (`max_length`) and refused with `page_out_of_range` otherwise, where the old package's notice says its default
  `length` of `-1` reads the whole table.
- `LIKE` wildcards in a search value are escaped, and a client's regular expression is not run (the categorical
  forms in the section above are the exception: literal alternatives only).
- A user's mistake comes back in the response, with an `errorCode` and a text that says how to fix it. A failure of
  the database raises in your application; its message is not sent to the client.
- The response holds `draw`, `recordsTotal`, `recordsFiltered` and `data` (and `error` and `errorCode` for a
  mistake). The old output also held `start` and `length`.
