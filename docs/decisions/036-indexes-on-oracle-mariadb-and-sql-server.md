# 036: Vector indexes on Oracle, MariaDB and SQL Server

This is the record of what issue #641's spike measured of the vector indexes of Oracle and MariaDB under a request's
filters, and what it read of SQL Server's. It decides no build: each database's search by meaning stays exact
(decision 035 for Oracle), and the work an index would take is #691 (Oracle) and #692 (MariaDB). Nothing here is a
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

## SQL Server

- READ (Microsoft's documentation, as #641 records it): the DiskANN index and `VECTOR_SEARCH` are a preview in SQL
  Server 2025, and the earlier index version filters after the search and is read-only once built. Not measured. A
  search by meaning there would be exact only.
