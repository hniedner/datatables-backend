# 036: Vector indexes on Oracle, MariaDB and SQL Server

This is the record of what issue #641's spike measured of the vector indexes of Oracle and MariaDB under a request's
filters, and of SQL Server's, which ran in GitHub Actions as its image does not run on the arm64 machine. It decides no build: each database's search by meaning stays exact
(decision 035 for Oracle), the work an index would take on Oracle is #691, and #692 measured that MariaDB's cannot serve a filtered search (below). Nothing here is a
requirement, a public name or a first sentence. A fact is MEASURED (2026-12-21, on synthetic data), READ (from a source,
with where) or INFERRED. The scripts were run by hand and are not kept in the repository; the figures are copied from
their output.

## Setup

- Oracle AI Database 26ai Free, release 23.26.4.0.0, in a container with 2 CPUs, its data files on tmpfs, through
  python-oracledb 26.2.0; MariaDB 12.3.3 through PyMySQL.
- 100,000 rows of 768 FLOAT32 values drawn from a model of 20 clusters in 32 latent dimensions, and a second, harder set
  from the same generator; 30 queries drawn from the model. Three filters, uncorrelated with the vectors: `grp`, which
  keeps 1 row in 50; `cat`, about 30%; and both, 0.6%. Recall is the share of the exact nearest rows found, the mean of
  the 30 queries and, in brackets, the worst; a draw is short when it returns fewer rows than asked. Times are warm
  medians.

## Oracle

- MEASURED, an HNSW index (`ORGANIZATION INMEMORY NEIGHBOR GRAPH DISTANCE COSINE WITH TARGET ACCURACY 95`) on the
  harder 100,000 rows: built in 310 s, 344 MB of vector memory (`vector_memory_size`, which Oracle Database Free leaves
  at 0 and which takes a restart to set). `FETCH APPROX FIRST 100` found 0.997 (0.98) unfiltered, 1.000 under `grp`,
  1.000 (0.99) under `cat`, with no short draw, in 4.0, 39.2 and 13.4 ms; the optimizer filtered first
  (`VECTOR INDEX HNSW SCAN PRE-FILTER`). The exact draw took 129, 3.4 and 76 ms. The HNSW index holds the filters.
- MEASURED, an IVF index (`ORGANIZATION NEIGHBOR PARTITIONS DISTANCE COSINE WITH TARGET ACCURACY 95`) on 50,000 rows
  (at 100,000 the tablespace filled during the build): `FETCH APPROX FIRST 100` found 0.968 (0.92) unfiltered, 0.377
  (0.25) under `grp` with all 30 draws short, 0.927 (0.80) under `cat`, and 1.000 under both. The IVF index does not
  hold the filters.
- MEASURED: a plain `FETCH FIRST n ROWS ONLY` ordered by the distance alone found exactly what `FETCH APPROX` found
  under both indexes, so it uses the index; only `FETCH EXACT` is exact (decision 035).
- MEASURED: under an index built for `COSINE`, a query under `EUCLIDEAN` or `DOT`, even with `FETCH APPROX`, ran a full
  scan (`TABLE ACCESS FULL`), exact.
- MEASURED: a row inserted and committed was found by the HNSW draw at once, from the same session and from another.

## MariaDB

- MEASURED: the vector index serves only the bare `ORDER BY VEC_DISTANCE_COSINE(v, ...) LIMIT n`, with or without a
  WHERE (`EXPLAIN` names it); the distance under an alias with `HAVING d = d`, and `ORDER BY d, id`, ran exact with a
  filesort.
- MEASURED: at its default `M` of 6, the bare form found 0.680 (0.01) of the nearest 100 unfiltered and 0.603 (0.00) of
  the nearest 10, whole queries lost; at `M` 16, 0.989 (0.88) and 0.980 (0.70). Under `cat` it found 0.733 (0.01) at
  `M` 6 and 0.994 (0.92) at `M` 16. Under `grp` at top 100 the optimizer read the `grp` index and sorted, exact; with
  the index forced under both filters at `M` 16 it found 0.684 (0.25), one draw short.
- MEASURED: a zero vector under cosine never comes back from the index's draw.
- MEASURED (2026-12-22, #692), filters correlated with the vectors, at `M` 16, the bare form with the plan the optimizer
  chose, on both sets (the easier, the harder): under a filter that keeps the 6 clusters farthest from the query, about
  30% of the rows, the index found 0.030 and 0.010 of the nearest 10, 0.016 and 0.001 of the nearest 100, 0.228 and
  0.038 of the nearest 1,000. Of 30 draws 10 and 4, 22 and 18, and 30 and 30 were full. Under `cat` at 100 it found
  0.999 and 0.907, as without a filter (0.999 and 0.915). `mhnsw_ef_search` 400 turned short draws into full wrong ones.
- So a count beside the draw cannot tell a wrong answer from a right one, and a search by meaning on MariaDB stays
  exact: no index draw is built (#692).

## SQL Server

- MEASURED (2026-12-22, SQL Server 2025 RTM-CU11-GDR 17.0.5075.4 in three GitHub Actions runs on a 4-CPU runner,
  pyodbc 5.5.0, ODBC Driver 18, 100,000 rows of 768 float32 values): `CREATE VECTOR INDEX ... DiskANN` needs
  `PREVIEW_FEATURES = ON`, took 180 to 241 s to build, and leaves the table read-only (error 42231;
  `ALLOW_STALE_VECTOR_INDEX` is not recognised). `build_parameters` has no `Version`, so this is the earlier index
  version; the later one is Azure-only (READ, https://learn.microsoft.com/en-us/sql/t-sql/statements/create-vector-index-transact-sql).
- MEASURED: `VECTOR_SEARCH` filters after the search. Unfiltered, recall was 1.0 on the clustered data (an optimistic
  figure); under a filter that keeps 1 row in 50, `TOP_N` 100 returned 2 rows, 1,000 returned 17 to 24 and 5,000
  returned 85 to 100, against the exact search's 5 ms under the same filter. An answer cut by the filter cannot meet
  PRD-F49, so a search by meaning on SQL Server stays exact, and #647 builds no index draw.
