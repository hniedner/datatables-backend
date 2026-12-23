# 035: Search by meaning on Oracle

This is the record of what issue #646 settled before its build: how the query vector is bound, why every draw writes
`FETCH EXACT`, the form of the draw and of the grouping of child rows, how the page binds its keys, which column the
check takes, and what a request refuses. Nothing here is a requirement, a public name or a first sentence. A fact is
MEASURED (2026-12-21, on synthetic data, unless it says 2026-12-22), READ (from a source, with where) or INFERRED. The
scripts were run by hand and are not kept in the repository; the figures are copied from their output.

## Setup

- Oracle AI Database 26ai Free, release 23.26.4.0.0 (`gvenzl/oracle-free:23.26.4-slim-faststart`), in a container
  with 2 CPUs and 1.6 GB of SGA, its data files on tmpfs, through python-oracledb 26.2.0 in thin mode, with SQLAlchemy
  2.0.31 and 2.1.10 on CPython 3.14.
- The timed table holds 1,000,000 rows of 768 random FLOAT32 values in a `VECTOR(768, FLOAT32)` column (3,929 MB) and
  an integer `grp` of 50 values with an index; cold is the first run after `ALTER SYSTEM FLUSH BUFFER_CACHE` and
  `FLUSH SHARED_POOL` (the tmpfs keeps the files in memory, so cold means Oracle's caches only), warm the median of
  three more, top 100.

## The bound vector

- MEASURED: the query vector's JSON text bound as a `VARCHAR2` runs up to 32,767 bytes and fails from 32,768 with
  `ORA-01460: unimplemented or unreasonable conversion requested`; bound as a `CLOB` it fails the same way from 3,072
  dimensions (63,329 bytes), through SQLAlchemy 2.0.31 and 2.1.10, sync and async. A vector of 768 dimensions is
  15,861 bytes of JSON, so a text bind fails from about 1,600 dimensions (INFERRED).
- MEASURED: bound as one `array('f')`, which python-oracledb sends as a VECTOR, the draw runs at 768, 3,072, 8,192 and
  65,535 dimensions, on both SQLAlchemy releases, sync and async, in the same order as the text where both run, and
  through a Core `bindparam` typed `NullType`, which passes the value on untouched whatever the column's SQLAlchemy type.
  At 1,000,000 rows the native bind costs what the text does (936 against 934 ms warm). So the bind is native, and the
  column's declared type is never read.
- INFERRED: SQLAlchemy's cx_Oracle dialect cannot bind a VECTOR: cx_Oracle's last release, 8.3, came before Oracle's
  VECTOR type. A table on it is refused before any statement, naming python-oracledb.
- MEASURED: Oracle's `DOT` is the inner product negated (`VECTOR_DISTANCE([1, 2, 0], [3, 1, 0], DOT)` is -5), as
  pgvector's `<#>`, so the three distances map to `COSINE`, `EUCLIDEAN` and `DOT` unchanged.

## The draw

- MEASURED at 20,000 rows of 768 dimensions under an HNSW index (`DISTANCE COSINE WITH TARGET ACCURACY 95`): a plain
  `ORDER BY d FETCH FIRST 100 ROWS ONLY`, `d` the distance, is served by the index (`VECTOR INDEX HNSW SCAN`) and found
  72 of the exact 100 nearest, as `FETCH APPROX` did; `ORDER BY d NULLS LAST, k` under a plain `FETCH FIRST` and every
  `FETCH EXACT FIRST` ran a full scan and found all 100. The library does not lean on the tie-breaker keeping the index
  out: every statement it orders by a distance and cuts ends in `FETCH EXACT FIRST n ROWS ONLY`, the own draw and the
  child draw. The row fields' statement (#602) cuts nothing, and ranks a row's child rows in a window, which no index
  serves.
- MEASURED: a zero vector under cosine has a NaN distance, a NULL vector a NULL one; Oracle sorts NaN after every number
  and before NULL (`ORDER BY d NULLS LAST` gives 1, 2, NaN, NULL; 2026-12-22), so the shared draw `ORDER BY d NULLS LAST, k` takes
  the usable rows first, and the reader drops NaN and NULL, as on SQLite and DuckDB (decisions 030 and 034). Oracle's
  own test of a usable distance is `d IS NOT NAN AND d IS NOT NULL`, which the row fields' statement takes
  (`d < BINARY_DOUBLE_NAN` also runs; 2026-12-22).
- MEASURED 2026-12-22 at 200,000 rows of 768 dimensions: Oracle's SQLAlchemy dialect writes a labelled distance again
  in the `ORDER BY` of the same query, and Oracle then computes it twice a row: 500 ms warm against 340 ms when the
  draw orders a subquery's `d`, which returns the same rows. So the draw reads its keys and distances as a subquery.
- MEASURED at 1,000,000 rows, top 100: 974 ms cold and 935 ms warm unfiltered, a full scan; under `grp = 0`, which
  keeps 1 row in 50 through the index on `grp`, 100 to 150 ms cold and 26 ms warm.
- MEASURED: `max_exact_rows` would change nothing, as no index serves a draw (2.5.0; since 2.6.0 one the table sets asks
  for the index, [decision 041](041-the-vector-index-on-oracle.md)). Every answer is exact, as on SQLite and
  DuckDB, with an HNSW or IVF index on the column or without one; the indexes are decision 036's.

## Child vectors

- MEASURED: the child rows' distances grouped by `MIN` per parent find a number before NaN (`MIN` of NaN and 2 is 2; 2026-12-22) and
  leave NULL out, so a parent whose child rows have no number comes back NaN or NULL and is dropped when read. A plain
  subquery grouped needs no barrier, as on DuckDB.

## The keys of the page

- MEASURED: Oracle binds no array of keys for an `IN`, so the page reads a draw's keys through an expanding `IN` of
  one bound key each, at most 1,000 (`ORA-01795` past it). 1,000 statements of 1 to 1,000 random keys each, on a table
  of 100,000 rows keyed by a `NUMBER(10)` and by a `VARCHAR2(40)`: unpadded, about 1,050 hard parses (1,037 to 1,066),
  1.1 to 1.3 s of parse time and 8.4 to 10.1 s in all, with 22 to 24 cursors and 5.3 to 6.5 MiB of shared memory left;
  padded to the next power of two, at most 1,000, by repeating the last key, 19 to 21 hard parses the first time and
  none the second, 4.8 to 6.0 s in all, 11 cursors and 1.7 MiB. A repeated key matches its row once. So the page, the
  row fields' statement and the panes' counts bind their keys padded on Oracle; a query text alone, whose keys 2.4.0
  bound unpadded, takes the same list.

## The column and the check

- MEASURED 2026-12-22: `ALL_TAB_COLUMNS.VECTOR_INFO` describes a vector column as `VECTOR(3,FLOAT32,DENSE)`, a flexible one with
  `*` for its dimensions, its format or both (`VECTOR(*,*,DENSE)`, `VECTOR(3,*,DENSE)`), and a sparse one as `SPARSE`.
  The check reads it for the column in the schema a request reads (the declared one under the connection's
  `schema_translate_map`, else `SYS_CONTEXT('USERENV', 'CURRENT_SCHEMA')`), each name as Oracle stores it: unquoted in
  capitals, a quoted lowercase name as written.
- MEASURED 2026-12-22: against a FLOAT32 query vector, a FLOAT64 or INT8 value fails with `ORA-51812` (the same
  dimension format required), one of another length with `ORA-51808`, and a sparse one with `ORA-51834`. A fixed
  column refuses NaN, infinity and another length when they are stored, so only a flexible column is counted:
  `VECTOR_DIMENSION_COUNT(col) <> n OR VECTOR_DIMENSION_FORMAT(col) <> 'FLOAT32'`, which finds each such value once.

## The oldest Oracle

- READ: the `VECTOR` type and `VECTOR_DISTANCE` came with release 23.4 (Oracle Database 23ai); an older release
  creates no `VECTOR` column (`ORA-00902: invalid datatype`). Not run on an older release.

## A query text

- MEASURED: the slim image has no Oracle Text (no `CTXSYS` user). A query text's half runs the app's `FullTextSearch`
  callable, proven here with `INSTR` and `REGEXP_INSTR`; the recipe for Oracle Text, its limits and its cost are in
  [Databases](../databases.md#oracle-text-ranks-a-query-text-by-contains-and-score-given-each-word-in-braces) (#694), and CI runs it on the regular image.
