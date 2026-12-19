# 027: The Django backend

This is the record of issue #442 and its parts #496 to #499: why `DjangoTable` (PRD-J1) answers through `SQLTable` on
Django's own connection, and what was measured on the way. Nothing here is a requirement. Every fact is MEASURED on
2026-12-17 or 2026-12-18 (UTC) unless it says READ (from the source or the documentation) or INFERRED.

## How it was run

- SQLite and PostgreSQL 18 (psycopg 3), on Django 5.2.20 and 6.1.4 with SQLAlchemy 2.1.10 on Python 3.14, and on
  Django 5.2.0 with SQLAlchemy 2.0.31, Pydantic 2.10.0 and psycopg 3.2 on Python 3.12: first a one-day spike (a
  prototype of about 250 lines), then the build with its tests (`tests/test_django.py`) and the reference property.
- PostgreSQL ran in a container on an arm64 Linux VM, the client on the host.
- MySQL 8.4.13 and MariaDB 12.3.3 (CI's images by digest), on 2026-12-18 (UTC), each in a container on the same VM,
  through mysqlclient 2.3.2, on Django 6.1.4 with SQLAlchemy 2.1.10 and on Django 5.2 with SQLAlchemy 2.0.31 (#502).

## The design: a QuerySet compiled into a subquery, answered by SQLTable

- **Why not Django's lookups.** A backend of its own, written with Django's `filter()`, would search a value as each
  database's `LIKE` does under Django's `icontains` (READ: on SQLite `LIKE ... ESCAPE '\'`, on PostgreSQL
  `UPPER(...) LIKE UPPER(...)`), with no words, no text of a number or a date and none of section 4.3's other rules,
  and would answer otherwise than the library's SQL and search backends. Every rule would be written twice.
- **What it does.** `DjangoTable` builds `qs.order_by().annotate(**annotations).values(dtb_c0=F(path0), ...,
  dtb_key=F('pk'))` from the request's QuerySet (from `Model.objects.filter(pk__in=qs.values('pk'))` when the table
  aggregates and `qs` joins over a many-valued relation, or `qs` is `DISTINCT ON`: #523, #524), compiles it with
  Django's compiler (`get_compiler(using, elide_empty=False).as_sql()`), turns Django's `%s` into named binds sent as
  they are (`NullType`) and `%%` into `%`, keeps every other character as Django wrote it (a `TextClause` of its own,
  since `text()` reads colons as binds: #525), and hands it with `.columns(...).subquery()` to `SQLTable`,
  each column typed from the model field or the annotation's output field, and the key typed as the primary key.
  The library's rules (conditions, counts, paging, panes, caches, the bounded count) then hold unchanged, with no new
  rule per engine.
- **Proof.** The reference property ran unchanged through it: SQLite under `ci` (500 examples plus the pinned ones)
  and `explore` (5,000), PostgreSQL 18 under `ci` (300) and `explore` (5,000), on 6.1 and on the minimum versions; the
  whole `model_dump_json()` equal to `SQLTable`'s on every example. A DjangoTable that types a `DecimalField` as a
  Float fails at once on both engines. CI now runs the property through it on every SQLite and PostgreSQL leg, and on
  the two mysqlclient legs, MySQL 8.4 and MariaDB 12.3 (#502).
- **Cost.** Building `SQLTable` per request costs 0.15 to 0.18 ms and compiling the QuerySet 0.09 ms; a whole fetch is
  0.57 ms against 0.38 ms through `SQLTable` alone on SQLite (5 rows), and 1.8 ms against 2.1 ms on PostgreSQL, where
  reusing Django's open connection wins (spike).

## The connection: Django's own, behind a proxy

- **Without a proxy** (a control run): SQLAlchemy's first-connect `rollback` removed Django's uncommitted write, so the
  fetch saw 0 rows of it, and NullPool's check-in closed Django's connection ("Cannot operate on a closed database" on
  SQLite, "the connection is closed" on PostgreSQL).
- **With the proxy**, an engine per alias (`creator` returning the calling thread's Django connection, `NullPool`,
  `pool_reset_on_return=None`): SQLAlchemy's `rollback` on first connect and on close, NullPool's `close`, SQLite's
  `create_function` (`regexp`, `floor`) and psycopg's `add_notice_handler` were kept off the connection, and it made
  no `setattr`. Inside `atomic()` the fetch saw the uncommitted write and PostgreSQL's `txid_current_if_assigned()` was
  the same before and after; outside, the connection's state was equal before and after. A fetch in another thread ran
  on that thread's connection. The proxy passes `cursor()` and attribute reads and refuses every other call by name,
  so a SQLAlchemy that starts calling something new fails loudly; a recording test pins the calls per engine.
- **Statements through Django's cursor.** The spike's proxy passed the driver's cursor, which bypassed
  `connection.queries`, `execute_wrapper` and debug toolbars, and a database error was the driver's. The build passes
  Django's cursor instead: SQLite gets SQLAlchemy's SQLite dialect with `paramstyle='format'`, whose `%s` Django's
  SQLite cursor rewrites as its own. Django's converters (`detect_types`) return dates and datetimes as Python values
  where SQLAlchemy's SQLite types read text, so the cursor gives them back as ISO text. On PostgreSQL
  `use_native_hstore=False` keeps psycopg's `initialize` from registering hstore on Django's connection (without it,
  `TypeInfo.fetch` failed on the proxy with `TypeError`).
- **psycopg2.** SQLAlchemy's psycopg2 dialect calls `extras.register_uuid` on connect, which psycopg2's C code refuses
  on the proxy (`TypeError: argument 2 must be a connection, cursor or None`), and after each statement reads and
  empties the connection's notices through `cursor.connection`, which Django's cursor wrapper does not offer
  (`AttributeError`). DjangoTable uses a subclass of that dialect, registered under its own driver name, whose
  `on_connect` does nothing (Django's psycopg2 backend registers UUIDs for the process itself) and whose execution
  context leaves the notices to Django (#501). Through it a Django on psycopg2 answers as on psycopg 3, a UUID and a
  Decimal included, and an `atomic()` block's write is seen and rolled back as there (a test runs it in a process
  where psycopg 3 cannot be imported).
- **MySQL and MariaDB.** Django's MySQL backend serves both through mysqlclient, and tells which one it reached
  (`mysql_is_mariadb`), so the URL names SQLAlchemy's `mysql` or `mariadb` dialect. SQLAlchemy's mysqldb dialect
  calls `character_set_name()` on the connection and then sends `SET NAMES` on connect, and reads the character set
  through `character_set_name()` again in `initialize` (READ): on connect the proxy's refusal (`AttributeError`)
  fails the connect, and in `initialize` the dialect would warn and assume latin1. DjangoTable uses a subclass of that
  dialect, registered under its own driver name for both dialects, whose `on_connect` does nothing and which reads
  the character set as `SELECT @@character_set_client`, which gave what `character_set_name()` gives on both servers,
  for Django's default `utf8mb4` and for `OPTIONS={'charset': 'latin1'}` (MEASURED 2026-12-18 on MySQL 8.4.13 and
  MariaDB 12.3.3). Every other step of the first
  connect is a read through a cursor. The Django tests and the reference property pass on both servers; a title's
  length is one place where the ORM and SQLAlchemy differ, not the table: Django's `Length` is `CHAR_LENGTH` there,
  SQLAlchemy's `func.length` is `LENGTH`, which counts bytes (`Zoë again` is 9 and 10).
- **Other databases.** Oracle and third-party backends were not measured and are refused.

## What it refuses, and why

- **Rows that repeat.** A filter across a many-valued relation gives a row once per related row (`[3, 3]`, as the ORM
  gives it), so the primary key no longer breaks ties (PRD-O3). Refused unless `distinct()`, found before the query
  from the query's joins; a QuerySet grouped by an aggregate is grouped by the model's fields and the columns the table
  selects, never by its own annotations, so it gives each row once and is answered (checked by counting the final
  query's rows for each relation kind: a many-to-many, through a model of its own, a reverse foreign key, a
  GenericRelation, a FilteredRelation, `extra()` tables; and `exclude()`, `Exists()`, `pk__in`, one-to-one and
  multi-table inheritance, which never repeat). The table's own annotations are checked when it is built: one that
  reads across a many-valued relation outside an aggregate or a subquery repeats rows even with `distinct()`.
  A check of the page's keys after the query was dropped: it would see only repeats that fall in one page, and
  `SQLTable` trusts its declared key alike; a model whose primary key is not unique in its rows is a stated limit.
- **Converted values.** Rows skip Django's `from_db_value`, so a `JSONField` or a custom or encrypted field would
  differ from the ORM silently; such a field or annotation is refused, with a `Cast` or `RowHooks` as the fix.
- **QuerySets that are not the model's rows.** `values()` states its own rows, which the table would re-project; a
  slice or a union is refused by Django itself inside the subquery, so the table refuses them first with the fix.

## The caches

The total and options caches key on the engine's URL. Each alias's URL holds, as its database, a digest of the
settings that decide what it holds (engine, host, port, name, user and options, never the password), so two databases
never share a key, and an alias pointed at another database gets a new engine and new keys. What the same settings
cannot tell apart (a schema search path or row-level-security variables set per request) needs a cache per scope, as
it does with `SQLTable`.

## The SQLite midnight defect

On a table Django wrote, a datetime at exactly midnight is stored as `2024-03-05 00:00:00`, with no fraction, while
SQLAlchemy binds midnight as `2024-03-05 00:00:00.000000`, which sorts after it: `stamped = 2024-03-05` gave the wrong
rows on plain `SQLTable` too. It is a defect of the SQL backend on SQLite, open as #494 with its fix in #495;
`tests/test_django.py` pins it as a strict xfail, which fails the day the fix lands.

## Django's query log

Under `DEBUG` (and `CaptureQueriesContext`) Django's SQLite cursor formats each statement with its values by Python's
`%`, so a `%` the SQL holds as text fails the statement (`ValueError: unsupported format character 'Y'`, the
`strftime('%Y-%m-%d', ...)` of a date column's search text). The SQL backend writes that text as SQLite's `date(...)`,
which SQLite documents as the same, so its SQL holds no `%` (#499).
