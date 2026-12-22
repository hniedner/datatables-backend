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

## The draw

- MEASURED: SQL Server sorts NULL first ascending and has no `NULLS LAST`. At 100,000 rows with every tenth vector
  NULL: a plain `ORDER BY d, id` took 100 NULLs first (49 ms); `WHERE v IS NOT NULL` 51 ms; a `CASE` on the distance's
  NULL in the `ORDER BY`, the distance read from a `CROSS APPLY` or a derived table, 59 ms; the same `CASE` over the
  distance written again in the `ORDER BY` 17.5 s, as SQL Server computed it again. So the draw reads its keys and
  distances through a derived table and keeps those whose distance is not NULL, then orders by `d, k` under `TOP (n)`:
  no `CASE`, and the distance written once.
- MEASURED (the spike, decision 036's runs): unfiltered, top 100 of 100,000 rows of 768 dimensions: 43 ms warm and
  734 ms cold; under `grp = 7`, which keeps 1 row in 50 through the index on `grp`, 5 ms warm (8 ms with the distance in
  a `CROSS APPLY`). The plan is a clustered index scan with a top-N sort at a degree of parallelism of 4; no vector
  index is read.
- MEASURED: `max_exact_rows` would change nothing, as no index serves a draw: decision 036 measured `VECTOR_SEARCH`
  over a DiskANN index filtering after its search.

## Child vectors

- MEASURED: the child rows' distances grouped by `MIN` per parent in a derived table, then `WHERE d IS NOT NULL ORDER BY
  d, k`, took 117 ms for 10,000 parents of 100,000 child rows; `MIN` leaves NULL out, so a parent whose child rows have
  no distance is NULL and left out. SQL Server refuses `MIN` over an expression that mixes a column with an outer
  reference (error 8124), which a correlated form would write.

## The keys of the page

- MEASURED: a page of a draw's keys bound as one JSON array, `id IN (SELECT value FROM OPENJSON(?) WITH (value <type>
  '$'))`, keeps one statement text for any number of keys and binds one parameter (SQL Server refuses a statement of
  more than 2,100). Over 100,000 rows keyed by a `VARCHAR(10)` under `SQL_Latin1_General_CP1_CI_AS`, the keys read as
  `VARCHAR(8000)` seek the key's index, and read as `NVARCHAR(4000)` scan the table, as a `VARCHAR` column compared with
  an `NVARCHAR` value is converted row by row (the plans' operators, which the seek test asserts first). So
  the type follows the key column's declared type: `VARCHAR(8000)` for a text that is not Unicode, `NVARCHAR(4000)` for a
  Unicode one, else the stored type as SQL Server writes it. `OPENJSON` runs on 2022 too, at level 160.
- READ: `OPENJSON` needs compatibility level 130 or later
  (https://learn.microsoft.com/en-us/sql/t-sql/functions/openjson-transact-sql). A query text alone, which 2.4.0 reads
  back through an `IN` list of one bound key each, keeps that list, so the library needs level 130 only for a search by
  meaning.

## The server

- MEASURED: SQL Server 2022 has no `VECTOR` type (error 2715 for a column, 243 for a cast), no `VECTOR_DISTANCE` (error
  195) and no `vector_dimensions` in `sys.columns` (error 207).
- READ: Azure SQL Database and Azure SQL Managed Instance report release 12 (`SERVERPROPERTY('ProductVersion')`, which
  SQLAlchemy's dialect reads as its `server_version_info`) and `EngineEdition` 5 and 8, and have the `VECTOR` type
  (https://learn.microsoft.com/en-us/sql/t-sql/functions/serverproperty-transact-sql). So a server has vectors where
  its release is 17 or later, or its edition 5 or 8: a release of 17 or later needs no statement, and any other server
  is asked `SERVERPROPERTY('EngineEdition')` and `SERVERPROPERTY('ProductMajorVersion')` once, the answer kept for the
  dialect, so once for each engine. Azure SQL is not run.

## The check

- MEASURED: `sys.columns` describes a vector column with `TYPE_NAME(user_type_id) = 'vector'`, `vector_dimensions` and
  `vector_base_type_desc` (`float32`, `float16`). The check reads them for the table `OBJECT_ID` resolves from the
  table's name, as a request resolves it, a synonym followed to its table in the same database.

## A query text

- MEASURED: a query text's half runs the app's `FullTextSearch` callable, proven with `CHARINDEX` and with
  `STRING_SPLIT`; SQL Server's full text (`CONTAINS`, `FREETEXTTABLE` over a full-text index) was not run, and has
  no recipe.
