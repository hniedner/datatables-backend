# 038: Search by meaning on SQL Server

This is the record of what issue #647's build measured: how the query vector is bound, how a zero vector under cosine
is left out, the form of the draw and of the grouping of child rows, how the page binds its keys, how a server without
vectors is told, and which column the check reads. Nothing here is a requirement, a public name or a first sentence. A
fact is MEASURED (2026-12-22, on synthetic data, in GitHub Actions, as SQL Server's image does not run on the arm64
machine), READ (from a source, with where) or INFERRED. The spike's script and the temporary measuring job were run on
a branch and are not kept in the repository; the figures are copied from their output. The vector index is decision
036's.

## Setup

- SQL Server 2025 RTM-CU11-GDR (17.0.5075.4, Enterprise Developer Edition) and SQL Server 2022 CU27-GDR2, the images
  CI's `sqlserver` job pins, on a 4-CPU runner, through pyodbc 5.5.0 and ODBC Driver 18.7, with SQLAlchemy 2.1.10 on
  CPython 3.14; the databases at their default compatibility levels (170 and 160).
- The timed table holds 100,000 rows of 768 float32 values in a `VECTOR(768)` column (about 400 MB) and an integer
  `grp` of 50 values with an index; cold is the first run after `CHECKPOINT` and `DBCC DROPCLEANBUFFERS`, warm the
  median of the runs after a first, top 100, cosine.

## The bound vector

- MEASURED: a vector converts from the text of a JSON array (`CAST(? AS VECTOR(n))`). A text bound without its type
  answers up to 2,000 characters and fails from 2,001 with error 529 (`Explicit conversion from data type ntext to
  vector is not allowed`): pyodbc sends a longer text as `ntext`. Cast first to `NVARCHAR(MAX)`, as
  `CAST(CAST(? AS NVARCHAR(MAX)) AS VECTOR(n))`, it answers at 768 and at 1,998 dimensions (about 40,000 characters).
  So the library binds the JSON text, typed as a Unicode text (which SQLAlchemy's pyodbc dialect sizes as
  `NVARCHAR(MAX)`), inside both casts, and the column's declared type is never read: SQLAlchemy reflects a `VECTOR(3)`
  as `VARBINARY(20)`, and the declared `LargeBinary`, `NullType`, `String` and `NVARCHAR` drew alike.
- MEASURED: `VECTOR_DISTANCE('dot', ...)` is the inner product negated (`[1, 2, 3]` against `[1, 0, 0]` gives -1), as
  pgvector's `<#>`, so the three distances map to `cosine`, `euclidean` and `dot` unchanged.
- MEASURED: a `VECTOR(n)` holds at most 1,998 float32 values (error 2717 for `VECTOR(1999)`, with or without the
  preview features), so more `dimensions` are refused before any statement. A float16 column needs
  `PREVIEW_FEATURES = ON`, holds up to 3,996, and its distance to a float32 vector fails (error 42243).
- MEASURED: a `VECTOR` column refuses NaN, infinity, a number float32 cannot hold and another length when it stores a
  value (errors 13609, 42241, 42204), so the check counts no value.

## The zero vector

- MEASURED: under cosine a zero vector's distance is 1.0, a number, where the other databases give NaN or NULL; under
  l2 and dot it is a number, as on them. Kept, it would rank among the rows at 1.0 and before every row farther.
- MEASURED (CI runs 51086666718 and 51090612927, a temporary job of the branch; 100,000 rows of 768 dimensions, no zero
  vector, top 100, cosine, warm median of 9, the library's draw as it sends it against the same text without the
  guard): with the distance inside `CASE WHEN VECTOR_NORM(v, 'norm2') > 0 THEN ... END`, 55.9 s against 62 ms
  unfiltered and 3.07 s against 8.9 ms under `grp = 7`, as SQL Server then casts the query vector's text once a row;
  with `VECTOR_NORM(v, 'norm2') > 0` beside `v IS NOT NULL` in the draw's `WHERE`, 69.0 ms against 60.0 ms (+15%)
  unfiltered and 8.6 ms against 8.0 ms (+6%) under `grp = 7`, the same keys. The guard costs less than a fifth more,
  so the library takes it, as the row's condition: in the draw, the child rows' draw and the row fields' statement,
  under cosine alone, so a zero vector takes no part, as on the other databases, and a row only a query text found
  shows no distance for it.
- MEASURED (CI run 51100048561): SQL Server squares a vector's length in float32. Under cosine a vector with elements of
  3e38 is at 0.0 from its opposite and at 1.0 from any vector of ordinary length, one with elements of 1e-20 or less at
  1.0 from its own direction, and one with elements of 1e18 or 1e19 is measured right; `VECTOR_NORM` is right for all of
  them. So the guard keeps the vectors of a length from
  10^-18.9 to 10^18.9, by one `VECTOR_NORM` and one comparison: `ABS(LOG10(VECTOR_NORM(v, 'norm2') + 1E-30)) < 18.9`,
  where the added 1E-30 gives a zero vector a logarithm. A query vector of such a length is not told apart.
- MEASURED (the same run): no distance was NULL, NaN or infinite, whatever the elements. Under l2 and dot a distance past
  float32 fails with error 8115 (`Arithmetic overflow error converting expression to data type float`).

## The draw

- MEASURED: SQL Server sorts NULL first ascending and has no `NULLS LAST`. At 100,000 rows with every tenth vector
  NULL: a plain `ORDER BY d, id` took 100 NULLs first (49 ms); `WHERE v IS NOT NULL` 51 ms; a `CASE` on the distance's
  NULL in the `ORDER BY`, the distance read from a `CROSS APPLY` or a derived table, 59 ms; the same `CASE` over the
  distance written again in the `ORDER BY` 17.5 s, as SQL Server computed it again. As no distance is NULL once
  the rows without a vector are left out, the draw orders by `d, k` under `TOP (n)`, with no `CASE`, no derived table and
  the distance written once.
- MEASURED (CI run 51101712079, a temporary test, warm median of 9 through pyodbc, top 100 of 100,000 rows of 768
  dimensions, cosine, unfiltered and under `grp = 7`): the draw as the library sends it 71.3 and 10.1 ms; without a
  guard 54.5 and 9.4 ms; with `VECTOR_NORM(v, 'norm2') > 0` 67.5 and 9.8 ms; with a `BETWEEN` for both ends 78.1 and
  10.1 ms. The earlier form, through a derived table that tested `d IS NOT NULL`, took 77.0 and 10.3 ms with the guard
  `> 0`. All answered the same keys.
- MEASURED (the spike, decision 036's runs, without a guard): unfiltered, top 100 of 100,000 rows of 768 dimensions: 43 ms warm and
  734 ms cold; under `grp = 7`, which keeps 1 row in 50 through the index on `grp`, 5 ms warm (8 ms with the distance in
  a `CROSS APPLY`). The plan is a clustered index scan with a top-N sort at a degree of parallelism of 4; no vector
  index is read.
- MEASURED: `max_exact_rows` would change nothing, as no index serves a draw: decision 036 measured `VECTOR_SEARCH`
  over a DiskANN index filtering after its search.

## Child vectors

- MEASURED: the child rows' distances grouped by `MIN` per parent in a derived table, then ordered by `d, k`, took
  117 ms for 10,000 parents of 100,000 child rows; a parent none of whose child rows takes part has no group. SQL Server refuses `MIN` over an expression that mixes a column with an outer
  reference (error 8124), which a correlated form would write.

## The keys of the page

- MEASURED (CI run 51100048561, over 100,000 rows, 3 and 1,000 keys): a page of a draw's keys bound as one JSON array and
  read by `OPENJSON` keeps one statement text for any number of keys and binds one parameter (SQL Server refuses a
  statement of more than 2,100). Read as `VARCHAR(8000)`, the keys of a `VARCHAR` column of a Cyrillic or a UTF-8
  collation in a database of `SQL_Latin1_General_CP1_CI_AS` became `?` and found no row; read as `NVARCHAR(4000)`, the
  keys of a `VARCHAR` or `CHAR` column of the database's own collation found their rows by a scan. A UUID column
  declared `sqlalchemy.UUID` has no type of that name on SQL Server, one stored as 32 hexadecimal digits
  (`native_uuid=False`) holds no hyphens, and a bare `NUMERIC` holds 18 digits.
- So the keys are given the key column's own type by the server: `ISNULL(c.k, j.value)`, `j.value` the key's text read as
  `NVARCHAR(4000)` and `c` a `SELECT TOP 0` of the key column joined to it, which is always NULL. `ISNULL` returns its
  second argument in the type, length and collation of its first. MEASURED: that form found every key of `BIGINT`,
  `NUMERIC(20, 0)`, `CHAR(32)`, and `VARCHAR` and `NVARCHAR` columns of the database's, a Cyrillic and a UTF-8 collation,
  each by an index seek, with the collation declared to SQLAlchemy or not.
- MEASURED (runs 51100048561 and 51101712079): `OPENJSON`'s value compared with a column of another collation (Cyrillic,
  binary, case-sensitive) raised no collation conflict (error 468) in either form.
- READ: `OPENJSON` needs compatibility level 130 or later
  (https://learn.microsoft.com/en-us/sql/t-sql/functions/openjson-transact-sql). A query text alone, which 2.4.0 reads
  back through an `IN` list of one bound key each, keeps that list, so the library needs level 130 only for a search by
  meaning.

## The server

- MEASURED: SQL Server 2022 has no `VECTOR` type (error 2715 for a column, 243 for a cast), no `VECTOR_DISTANCE` (error
  195) and no `vector_dimensions` in `sys.columns` (error 207).
- READ: Azure SQL Database and Azure SQL Managed Instance report release 12 (`SERVERPROPERTY('ProductVersion')`, which
  SQLAlchemy's dialect reads as its `server_version_info` when it connects). `EngineEdition` is 1 to 4 for SQL Server
  itself, 5 for Azure SQL Database, 8 for Managed Instance and 12 for SQL database in Fabric
  (https://learn.microsoft.com/en-us/sql/t-sql/functions/serverproperty-transact-sql). The `VECTOR` type is in all
  three services, in Managed Instance under the always-up-to-date update policy
  (https://learn.microsoft.com/en-us/sql/t-sql/data-types/vector-data-type). So only editions 1 to 4 below release 17
  are refused, and any other server answers for itself. A release of 17 or later needs no statement, and an engine that
  has not connected is connected first, as its dialect knows no release before; any other server is asked its edition
  and `ProductMajorVersion` once, the answer kept for the dialect, so once for each engine. No service is run in CI.

## The check

- MEASURED: `sys.columns` describes a vector column with `TYPE_NAME(user_type_id) = 'vector'`, `vector_dimensions` and
  `vector_base_type_desc` (`float32`, `float16`). The check reads them for the table `OBJECT_ID` resolves from the
  table's name, as a request resolves it, a synonym followed to its table, in the catalogue of that table's own
  database (`[db].sys.columns`), as an object's id is one of its database alone. A linked server's catalogue is not read:
  one WARNING.

## A query text

- MEASURED: a query text's half runs the app's `FullTextSearch` callable, proven with `CHARINDEX` and with
  `STRING_SPLIT`; SQL Server's full text (`CONTAINS`, `FREETEXTTABLE` over a full-text index) was not run, and has
  no recipe.
