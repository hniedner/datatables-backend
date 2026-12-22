# 037: Search by meaning on MariaDB

This is the record of what issue #649's build measured: how the query vector is bound, why every distance passes a
`d = d` filter in a derived table, the form of the draw and of the grouping of child rows, how the page binds its keys,
which column the check reads, what a request refuses, and how a `mysql+` URL on a MariaDB server is told from MySQL.
Nothing here is a requirement, a public name or a first sentence. A fact is MEASURED (2026-12-22, on synthetic data),
READ (from a source, with where) or INFERRED. The scripts were run by hand and are not kept in the repository; the
figures are copied from their output. The vector index is decision 036's, which builds no draw on it (#692).

## Setup

- MariaDB 12.3.3 (the image CI's `mariadb` job pins) in a container, its data on tmpfs, the default
  `innodb_buffer_pool_size` of 128 MB and `lower_case_table_names` 0, through PyMySQL 1.2.4 and aiomysql 0.3.2, with
  SQLAlchemy 2.1.10 on CPython 3.14.
- The timed table holds 100,000 rows of 768 random float32 values in a `VECTOR(768)` column (about 300 MB, more than the
  buffer pool) and an integer `grp` of 50 values with an index; warm is the median of three runs after a first, top 100,
  cosine.

## The bound vector

- MEASURED: the query vector bound as one JSON array text and read by `VEC_FromText(...)` runs through PyMySQL and
  aiomysql, at 768 and 16,000 dimensions; its float32 bytes bound as they are run through PyMySQL and fail through
  aiomysql (`TypeError: 'str' object is not callable`). So the bind is the text, through a `String` bind parameter, and
  the column's declared type is never read.

## The hidden NaN

- MEASURED: under cosine a zero vector's distance is NaN, which MariaDB sends as 0.0 (`VEC_DISTANCE_COSINE` of
  `[0, 0, 0]` and `[1, 0, 0]` reads 0.0) and sorts before every number; `d = d` is false for it and for NULL. A
  `VECTOR(n)` column refuses NaN, infinity, a number float32 cannot hold and another length when it is stored, so under
  l2 every stored vector has a distance.
- MEASURED: `ORDER BY d NULLS LAST` is a syntax error on MariaDB, and SQLAlchemy's MySQL compiler writes it.
- So every statement that computes a distance reads it through a derived table filtered by `d = d` before anything
  orders, groups, ranks or reads it: the draw (`... WHERE d = d ORDER BY d, k LIMIT n`), the child rows' draw (`MIN`
  grouped over the filtered rows), the row fields' statement (#602, its window over the filtered child rows), and a
  pane's draw. MariaDB merges the derived table into the query (`EXPLAIN FORMAT=JSON` shows the filter on the table).

## The draw

- MEASURED at 100,000 rows: without the filter MariaDB evaluates `VEC_FromText` once a row, 12.1 s; with it the plan
  holds `<cache>(VEC_FromText(...))`, 389 ms, the same as `HAVING d = d` (386 ms) and as the library's own request
  (393 ms, the draw 385 ms). Under `grp = 0`, which keeps 1 row in 50 through its index, 8 ms the request and 6 ms the
  draw. A derived table MariaDB does not merge (one with a `LIMIT`) evaluates it once a row too: 12.1 s.
- INFERRED: the draw reads every row the filters leave, so at a million rows it takes several seconds.
- MEASURED: `max_exact_rows` would change nothing: no statement of the library's is the bare `ORDER BY` of a distance
  that MariaDB's vector index serves (decision 036).

## The keys of the page

- MEASURED: the page reads a draw's keys through an expanding `IN` of one bound key each, at most 1,000, in one
  statement, integer and text keys alike, as MariaDB's query text alone already did. PyMySQL and mysqlclient write the
  values into the statement on the client (READ in their `Cursor.execute`), so no server plan is kept per number of keys.

## The column and the check

- MEASURED: `information_schema.COLUMNS.COLUMN_TYPE` describes the column as `vector(768)`. A column of other
  dimensions gives every distance to the query vector as NULL, with no error, so a request answers no row: the check
  reads the type, in the declared schema under the connection's `schema_translate_map` or else `DATABASE()`, a table's
  and a database's name compared in its own case where `lower_case_table_names` is 0 and in the catalogue's
  case-insensitive collation otherwise, a column's in any case. It counts no value. Only `lower_case_table_names` 0 was
  run.
- MEASURED: SQLAlchemy 2.1.10 cannot reflect a table with a `VECTOR` column (`SAWarning: Did not recognize type
  'vector'`, then `TypeError: NullType() takes no arguments`); `engine.dialect.ischema_names` with `'vector'` mapped to
  `LargeBinary` reflects it, and the library answers and checks the reflected table.

## The dialect

- MEASURED: a `mysql+pymysql://` or `mysql+aiomysql://` engine on a MariaDB server has the dialect name `mysql` and
  `is_mariadb` False until its first connection, and True after. So a request with a query vector, and the check, on
  MySQL's dialect before a first connection open one before they decide; a MySQL server stays refused.

## The oldest MariaDB

- READ: the `VECTOR` type and `VEC_DISTANCE_*` came with MariaDB Community Server 11.7 and Enterprise Server 11.4.5-3
  (https://mariadb.com/kb/en/vector). What an older server answers is INFERRED (the server's own error for the unknown
  type or function), not run.
- MEASURED 2026-12-22 on MariaDB 11.7.2 (`mariadb:11.7`), through PyMySQL and aiomysql: every test of
  `tests/test_sql_vector_mariadb.py` passes (57), the zero vector's 0.0 and its `d = d` among them. CI runs 12.3.3 alone.
