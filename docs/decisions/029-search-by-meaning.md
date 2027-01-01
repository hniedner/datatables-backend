# 029: Search by meaning, the spike

This is the record of the spike of issue #553: how a search by meaning that the table runs itself behaves on
PostgreSQL with pgvector, on OpenSearch and on Elasticsearch, and what the design takes from it. Nothing here is a
requirement, a public name or a first sentence. A fact is MEASURED (on synthetic data in a local container, 2026-12-20
UTC), READ (from a source, with where) or INFERRED. Recall depends on the data's shape, so every recall figure is
indicative; the spike measures mechanics and cost, and ranking quality stays the adopter's to measure on its own data.

## Setup

- PostgreSQL 18.7 with pgvector 1.0.0 and 0.8.7 (`pgvector/pgvector:<version>-pg18`), each with 1,000,000 rows;
  12 CPUs, 48 GiB, shared_buffers 12 GB, warm cache. The child tables and Profile B were UNLOGGED and max_wal_size was
  lowered to 1 GB after the first child load filled the disk. OpenSearch 3.10.0 and Elasticsearch 9.5.7: one node,
  3 shards, no replica, 100,000 rows, force-merged to one segment.
- Profile A: 768 dimensions; a tenant column (tenants of 300 and 3,000 rows, some drawn from few clusters); a skewed
  category (50%, 10%, 1%); two columns that select a region of the vector space (3% and 10% of the rows); a title and
  its `tsvector`. Vectors from a continuous latent model; a first model of tight clusters left 15% of queries
  unreachable by HNSW, reproduced with hnswlib, and was replaced. Profile B: 250,000 rows of 1,536 dimensions, no
  filter. A child shape: 200,000 parents, 1,052,214 chunks, 20 parents with 500 to 5,000 chunks.
- HNSW with pgvector's defaults (m 16, ef_construction 64), cosine. A cell is one combination of filter, N and
  settings, run over 20 to 100 queries; recall@N is the MEAN over a cell's queries against an exact scan (ties by the
  key), latency the median (p50); a few cells used fewer queries, named there.
- Terms: a *draw* is the N best rows the engine returns for one query vector under the request's filters. The *exact
  shape* is the filter and the distance in a `MATERIALIZED` CTE, sorted outside it, so that no index can order it.
  pgvector's settings: `hnsw.ef_search` (the candidate list of a scan, default 40, at most 1,000);
  `hnsw.iterative_scan` (whether a scan goes on when the filter rejects candidates: `off`, `strict_order` keeping the
  distance order, `relaxed_order` allowing rows slightly out of order); `hnsw.max_scan_tuples` (where an iterative
  scan stops, default 20,000).
- READ (each service's documentation, 2026-12-20): no managed PostgreSQL service offers
  pgvector 1.0.0 (released 2026-12-08); documented versions are 0.8.2 to 0.8.7 (RDS, Aurora, Cloud SQL, AlloyDB,
  Azure, Neon, Aiven). Supabase installs the extension in the schema `extensions`. Adopters run 0.8.x today.

## The draw at a draw's size (PostgreSQL)

The draw is `SELECT key, embedding <=> :q FROM t WHERE <filter> ORDER BY embedding <=> :q LIMIT :n`, sent through
SQLAlchemy Core with psycopg 3 (bound filter value, vector and LIMIT), 30 queries per cell, recall after ranking the
returned rows by (distance, key).

- MEASURED, the iterative scan OFF (0.8.x's default; what a server nobody configured does): a draw returns only the
  rows that pass the filter among the first ef_search candidates. No filter, N 100 at ef_search 40: 40 rows; a 10%
  filter at N 100: 3.9 rows; a 1% filter: 0.3 rows. Every such draw is short.
- MEASURED, the iterative scan on, ef_search 40; mean recall with the worst query in brackets, the range spanning
  1.0.0 and 0.8.7, which stayed within a few points of each other:

  | Filter | N | `strict_order` | `relaxed_order` |
  |---|---|---|---|
  | none | 100 | 0.957 (0.01) on 1.0.0, 0.989 (0.92) on 0.8.7 | 0.978-0.990 (0.61-0.92) |
  | none | 1,000 | 0.774-0.788 (0.26-0.56); 0.911 at ef_search 1,000 | 0.911 (0.83) |
  | category 50% | 100 | 0.936-0.970 (0.02-0.82) | 0.971-0.978 (0.81-0.85) |
  | category 50% | 1,000 | 0.783-0.789 (0.46-0.61) | 0.927-0.928 (0.85-0.87) |
  | category 10% | 100 | 0.770-0.782 (0.21-0.48) | 0.906-0.908 (0.82-0.83) |
  | category 10% | 1,000 | 0.715-0.718 (0.56-0.57) | 0.748-0.749 (0.63) |
  | 10% region, queries near it | 100 | 0.922-0.960 (0.0) | 0.989-0.993 (0.93-0.94) |

  No draw came back short: the loss is silent, and a single query can lose all its rows.
- MEASURED, a filter that selects a region of the space (10% of the rows) and a query far from it: N 100 0.648 (strict)
  and 0.855-0.861 (relaxed), no short draw; at N 1,000 and ef_search 40, 3 of 30 draws short. This is the residual
  risk: full draws holding 65 to 86% of the true best rows, with nothing to tell. CORRECTED 2026-12-22 (#704): on
  other data, 100,000 rows in 20 clusters and a filter keeping the 30% farthest from the query, full draws of 10 held
  1 and 6%; [decision 039](039-a-filter-far-from-the-query.md) measures it on real data and changes what a filtered
  request above T gets.
- MEASURED: PostgreSQL picks the exact plan (bitmap scan and sort) by its cost estimate. At N 100 and 1,000 it ran
  the 1% filter (10,058 rows; on 1.0.0 at N 100, on both at N 1,000) and the 3% region (30,018 rows) exactly:
  recall 1.000, 35 and 76 ms. Raising ef_search to 1,000 moved the 10% region at N 1,000 to the exact plan too
  (147-153 ms). The versions' planners differ: 0.8.7 ran the 1% filter at N 100 through HNSW (0.727-0.756, 41 ms).
- MEASURED, HNSW forced (bitmap scan and sort off): `hnsw.max_scan_tuples` (20,000) ends the scan;
  `hnsw.scan_mem_multiplier` 8 changed nothing. A tenant of 3,000 rows far from the query: N 100 returned 52 rows on
  average (27 of 30 draws short), N 1,000 returned 72; with max_scan_tuples 1,000,000 the draws were full (recall
  0.94-0.999) at 0.3 to 2 s. A short draw is visible against a known count; a full draw can still miss rows.
- MEASURED at LIMIT 10 (the first measurements, through psycopg without SQLAlchemy): the 1% filter 0.800 with `strict_order`, 0.916 relaxed; the far
  3,000-row tenant 0.604 through HNSW with 2 of 50 pages short. Queries off every centre: 0.60 even unfiltered. At a
  draw's size the planner ran both filters exactly.
- MEASURED, one EXPLAIN of the first query each (psycopg without SQLAlchemy, filter as a literal, no rows compared): OFFSET 390 LIMIT
  10 planned the 1% filter and the 3,000-row tenant exactly where LIMIT 10 planned HNSW. A LIMIT that varies with
  the page changes the plan; a fixed inner LIMIT paged outside it gave identical pages in every cell (below).
- MEASURED (bound value, LIMIT and vector, 16 executions per scenario): the generic plan of the prepared statement
  was the exact plan for every filter, and PostgreSQL kept custom plans in 5 of 6 scenarios. A cached exact plan for a
  50% filter would sort 500,000 rows (the exact shape costs ~900 ms there); it was not chosen.
- MEASURED, the exact shape (filter and distance in a `MATERIALIZED` CTE, sorted outside it, LIMIT 10, p50): through
  a btree 0.9 ms at 300 matching rows, 8.8 at 3,000, 36 at 10,058 (p95 41.5), 243 at 99,736 and 920 at 500,164
  (where a parallel seq scan costs 125 and 366); the planner's own exact plan at a draw's size 35 ms at 10,058, 76 at
  30,018, 147-153 at 99,575. A filter no index serves costs a full scan whatever it matches: 34, 40 and 49 ms at 300,
  3,000 and 10,058 rows with the btree defeated, 145 ms for a `LIKE` on whole words matching 500 rows.

## One draw, its count and its pages

- MEASURED, after ranking by (distance, key): the first 100 of a draw of 1,000 hold the same ids, in the same order,
  as a draw of 100 in 21-22 of 30 queries without a filter, 12-14 under 50%, 0-1 under 10% and the far region, 30 of
  30 under the exact plan. The sets differ as often as the orders, so near-ties do not explain it; the two draws
  differ in LIMIT and ef_search. Two draws with the same settings were equal (20 of 20, psycopg without SQLAlchemy). After `REINDEX`
  on 100,000 rows, draws of 10 were equal (30 of 30), draws of 1,000 in 15 of 30 (the same set in 17).
- MEASURED, page and count over a draw of N = 100 / 1,000 / 5,000, four shapes: identical pages. Against one statement
  with a `MATERIALIZED` CTE, the page's keys only (`= ANY` of 10 keys) cost within +20%; every key of the draw back as
  `IN (...)` up to +119% and as one array parameter up to +104% (the far tenant at N 5,000: 20.4 and 19.0 against 9.3
  ms). The one-statement shape lost the count on a page past the end (the count was read from the joined rows).
- MEASURED: HNSW returns rows out of distance order: under strict_order 0 to 14 inversions per 30 draws (3e-8 to 1.2e-7
  apart where inspected), under relaxed_order up to 1,081. INFERRED: the index compares in single precision and `<=>`
  returns a double. Ranks must come from the returned distance and the key.
- MEASURED: `SET LOCAL` takes effect in a transaction and ends with it; under autocommit PostgreSQL ignores it with a
  notice (sync psycopg 3). ef_search is capped at 1,000. In the app's transaction, a savepoint, `set_config(..., true)`,
  the draw and `ROLLBACK TO SAVEPOINT` applied the settings inside and left none after, on psycopg 3 (sync, async),
  psycopg2 and asyncpg through SQLAlchemy; under autocommit the savepoint fails with an error on all four.
- MEASURED, Profile B without a filter: LIMIT 1,000 recall 0.893 at ef_search 40 and 0.971 at 1,000 (19 ms).
- MEASURED, Part 2: OpenSearch refuses k above 10,000; Elasticsearch refuses num_candidates below k (the harness never
  sent more than 10,000); both refuse from + size above `index.max_result_window` (10,000). `hits.total` is not the
  matching documents: OpenSearch reported about k times the shards (30 for k 10; 140 once, and 29 where a shard held fewer matches than k), Elasticsearch k.
  One 10-row window, positions 391 to 400 of one knn request of k 400, overlapped exact's window by 0.81 (Lucene),
  0.09 (Faiss) and 0.84 (Elasticsearch): a window's overlap, which falls with every row missed before it. Lucene
  held 99.8% of the best 1,000 at k 1,000 (Faiss 0.842, Elasticsearch 0.997) and still overlapped that window by only
  0.81, so the window figure is no recall.

## NULL and zero vectors

- MEASURED on 1.0.0 and 0.8.7 alike (10,000 rows, 100 NULL, 100 zero): HNSW never returns either (a draw forced
  through the index returned 9,795 rows: 200 not indexed, 5 not reached). The exact plan returns them last: a zero
  row's cosine distance is NaN, which sorts after every number, then the NULLs. A zero query vector makes every
  distance NaN, so no order exists.

## Fusion

- MEASURED: Reciprocal Rank Fusion (k 60, the key as the last tie-breaker) costs 0.04 to 0.3 ms in Python. The whole
  request (vector half, text half by `ts_rank_cd`, fusion, page), for words in 100 / 10,000 / 257,000 of 1,000,000
  rows: at N 100 4.2 / 11 / 136 ms against 1.3 / 9.1 / 77 as one SQL statement, at N 1,000 21 / 29 / 152 against
  15 / 27 / 92: the Python path costs 1.1 to 3.2 times the statement, and the text half of a frequent word dominates
  (80 ms as a literal under EXPLAIN ANALYZE, 132 ms through the driver; the cause was not verified). These figures
  are of a one-word text through `websearch_to_tsquery` and predate decision 032, which found that recipe matches no
  row for a sentence and that a prepared statement rebuilds its query for every row (INFERRED there to be this gap). The two paths'
  orders differed only where one kept the index's order; INFERRED that ranking both by distance and key makes them
  agree (not re-run).
- MEASURED: OpenSearch's `hybrid` query was accepted without a search pipeline (status 200); whether it combined the
  scores was not recorded. The pipeline is cluster state the consumer would create. Two requests and fusion in Python:
  6 to 8 ms.

## The child shape

- MEASURED, 10 parents wanted, queries near a parent with thousands of chunks: fetching 3, 10 or 30 times as many
  chunks found 1.3, 1.6 and 2.3 parents under a 2,000-parent tenant (about 10,500 chunks; the planner ran the exact
  plan, never HNSW), and 5.5, 9.6 and 10 without a filter. Doubling draws until 10 parents or a short draw found all
  10: 7.5 draws and 257 ms under the tenant against 39 ms for the exact grouping (`DISTINCT ON` the parent, best 10);
  3 draws and 4.6 ms without a filter against 1,630 ms for the exact grouping (5 queries). The cap (10,240 chunks) was
  never reached. The best chunk's columns came back with each parent.
- MEASURED for the build (#579, 2026-12-20; pgvector 1.0.0 and 0.8.7 on PostgreSQL 18.7, the setup above; 200,000
  parents, 1,051,676 chunks of 768 dimensions, 20 parents of 500 to 5,000 chunks; tenants of 10,007, 30,000, 100,000
  and 300,005 chunks; 20 queries per cell, p50, custom plans): the exact grouping (`DISTINCT ON` the parent) took 20,
  42, 96 and 561 ms (`GROUP BY` with `min`: 19, 56, 166 and 545), and 1,476 unfiltered; doubling draws in the hard
  case (queries near a tenant's large parents) took 56 to 77, 142 to 176 and 264 ms at the first three tenants. Under
  a tenant join the planner serves a draw of more than about 100 chunks (1,000 at the largest tenant) by a full scan
  of the tenant's chunks, never by HNSW, so each doubling step costs about one exact grouping. Unfiltered, HNSW serves
  a draw of 10,000 chunks in 63 to 65 ms. One draw of 5,000 chunks under a tenant found the exact top 100 parents
  (recall 0.997 to 1.0); unfiltered, `relaxed_order` gave 0.998 at 5,000 and 10,000, `strict_order` at most 0.91. The
  generic plan of a prepared draw never used HNSW, even unfiltered (#609).
- So the build takes the exact grouping up to `max_exact_rows` child rows and, above it, one draw of `max_exact_rows`
  child rows, grouped (PRD-D26); no doubling, so a client drives one nearest-rows query. It groups by `GROUP BY` with
  `min`, as fast as `DISTINCT ON` at the default 10,000 child rows and written alike on every SQLAlchemy release the
  library supports (2.1 spells `DISTINCT ON` otherwise).

## SearchPanes

- INFERRED from the rule (the harness ran three draws, the panes' own included): a request needs at most two draws
  whatever the client selects, the table's and the `searchPanesLast` pane's without its own selection; both panes'
  counts can come from the first. MEASURED: of the table's draw under a category selection, 11% of the rows are in the
  pane's unfiltered draw, which is the selection's share of the rows (10% + 1%); under category and tenant, 50%.

## pgvector versions, schemas and drivers

- MEASURED: 0.8.7 has 1.0.0's setting names and defaults except `hnsw.iterative_scan` (`off`; 1.0.0 `strict_order`)
  and `ivfflat.probes`. The same SQL runs on both. READ (pgvector's README and changelog): 1.0.0 drops PostgreSQL 13
  and 14, changes IVFFlat's default probes, fixes the ordering of NaN distances in index scans, and names two limits
  that end an iterative scan, max_scan_tuples and work_mem times scan_mem_multiplier.
- MEASURED, extension in a schema not on the search_path, both versions: `<=>` fails ("type vector does not exist"
  with `::vector`, "operator does not exist" otherwise); only `OPERATOR(schema.<=>)` runs, and it uses the index.
  `schema.cosine_distance()` runs and never uses it. Binding through the column's type alone is not enough.
- MEASURED: with a cosine index, `<->`, ORDER BY distance DESC, `<#>` and any score ordered descending plan a seq scan
  and sort; only the index's own operator ascending uses it. `<#>` is the negative inner product. A `halfvec(n)`
  expression index over a `vector` column is used only when the cast names n.
- MEASURED (#576; 0.8.7 and 1.0.0, 20,000 rows, HNSW; same plans on both): `CAST(col AS halfvec(n)) <=> CAST(:q AS
  halfvec(n))` takes the index of a `halfvec(n)` column (PostgreSQL drops the cast, and the plan reads `e <=> ...`)
  and the `halfvec(n)` expression index of a `vector(n)` column, also with pgvector in a schema off the search_path and
  a quoted column name; `CAST(col AS halfvec)` without n plans a seq scan and sort. In the catalogue, an index's own
  first column has the type and typmod of what it indexes (`halfvec(n)`, typmod n, for both shapes), its `indkey[0]`
  is 0 for an expression, and `pg_depend` ties it to the column; `pg_get_indexdef`'s text is no fixed form: the type
  is qualified or not as the search_path finds it. halfvec's range: pgvector reads the text as float4 and then rounds
  to half precision, so 65519.99 is stored as 65504 and 65519.9999 (float4 65520) is refused ("out of range for type
  halfvec"), as is a `vector` element of 70000 cast to halfvec; 1e-8 and the tie 2^-25 store as 0, 2.99e-8 as
  5.96e-8, and a vector of such elements has a NaN cosine distance. Python's `struct` with the `f` then the `e` format
  gave the same value or refusal for each.
- MEASURED (SQLAlchemy 2.1.10; psycopg 3.3.10 sync and async, psycopg2-binary 2.9.13, asyncpg 0.32.0; 10,000 rows): the
  query vector bound as text with a cast (`CAST(:q AS vector)`, or `CAST(:q AS extensions.vector)` with
  `OPERATOR(extensions.<=>)` and pgvector's Python package absent from the process), or as floats through
  `CAST(CAST(:q AS REAL[]) AS vector)`, runs on all four, returns the reference rows and uses the index; an uncast list
  fails on every driver.

## OpenSearch and Elasticsearch

- MEASURED, 100,000 rows, the filter inside the knn clause: OpenSearch with Lucene recall 0.98 to 1.0 at k 10, 100 and
  1,000 under every filter (3 to 13 ms); with Faiss 0.84 at k 1,000 unfiltered and 0.84 at k 100 under 10%. Fewer
  matches than k: the hits are all of them. Elasticsearch defaults `dense_vector` to `bbq_hnsw` (binary quantization,
  rescore oversample 3.0) at 768 dimensions; recall 0.96 to 1.0. The two products differ in the request
  (OpenSearch's query-level `knn` {field: {vector, k, filter}}, Elasticsearch's `knn` {field, query_vector, k,
  num_candidates, filter}) and in what `hits.total` reports.
- MEASURED, the library's side (100,200 documents with 200 duplicated vectors so that scores tie, 25 queries, N 100
  and 1,000, unfiltered and under 10%): all three accept a sort of `_score` descending, then the key field, on the
  knn request, and then every run of equal scores came back in key order (219 of 219 runs); without the sort only
  0-33% of runs were. A client order within the draw through an `ids` query over the draw's keys (sorted by the
  column, then the key, from 390) equalled Python's sort of the draw in every case (cells' p50 1.7-5.1 ms); a terms aggregation
  over the same `ids` query equalled the draw's counts (p50 1.8-3.3 ms). An aggregation attached to the knn request
  itself counts k times the shards on OpenSearch (Lucene and Faiss) and k on Elasticsearch's top-level knn; `_count`
  with a knn query returned k times the shards on both. So the draw's count is its length, and panes go through the
  `ids` query. Not measured: replicas (two copies of a shard can answer an approximate query differently; the
  engines' tool is `preference`) and a cluster of several nodes.

## Fit

- MEASURED: on vectors with small integer coordinates the exact SQL order equals Python's order computed as pgvector
  does (sums exact, one division in double) for every row of 50 queries, with ~81% of rows tied with another: the
  reference evaluator can run on an exact scan, the key deciding ties. The draw works under `schema_translate_map`
  and its compiled form is cached (the vector is bound). Django 6.1 orders an app's `VectorField` with an expression
  naming `<=>`, without a pgvector import. `pgvector/pgvector:1.0.0-pg18` is `postgres:18` plus the extension (523 MB
  against 508 MB, ready in under a second; a 10,000-row index in 3.3 s).

## What the design takes from this

1. **One draw per ranking, of a size the table declares, paged by the library.** A LIMIT that varies with the page
   changes the plan, and the draw's size changes its best rows, so N is fixed per table and every page, the count
   and the panes come from the draw. A plain request holds one draw, two with the `searchPanesLast` pane; fusion (two
   halves) and the child shape (doubling draws) are the stated exceptions, see point 16. The count is the draw's length, never `hits.total`, an aggregation on the
   knn request or `_count`, and never the rows matching the filter. N at most 1,000 in the first release, default
   100: no recall cell ran above N 1,000, ef_search stops at 1,000, and with max_scan_tuples at 20,000 a filtered
   draw comes back short whenever N divided by the filter's share passes 20,000. Raising the ceiling later is a
   minor release.
2. **Below T exact and guaranteed; above T the engine's answer.** The library counts the filter's rows (leaving out
   NULL vectors, which costs nothing, bounded at max(T, N) + 1; zero-vector rows drop in the exact shape, where the
   distance is computed anyway, and above T only "count > T" is used) and below T runs the exact shape: with a usable index under
   ~40 ms up to ~10,000 rows here, while a filter no index serves costs a full scan whatever it matches, as today's
   filtered count already does. T default 10,000. Above T the draw is what the adopter's index and settings give. When a
   draw comes back shorter than min(N, count), a second statement reads `current_setting('hnsw.iterative_scan',
   true)` on the same connection; `off` raises with a message naming the setting and how to set it, NULL names the
   floor (pgvector before 0.8.0), anything else keeps the draw as found, its count the rows kept, with one log line
   of server-declared names. No exact rerun (its cost is unbounded and a client can trigger it with a correlated
   filter) and no error code (the user cannot fix it; the codes are frozen). A full draw under a filter correlated
   with the vectors can hold 65-86% of the true best rows, unnoticed: a stated limit (1 to 6% measured since: #704; decision 039 answers it exactly or from the unfiltered draw). A later release can strengthen
   an unpromised case in a minor release; it could not weaken a promise.
3. **Ranked in the engine.** An outer `ORDER BY distance, key` on SQL, so the database's comparator orders ties in
   both shapes (a Python tie-break orders text by code point, the exact shape by collation: rows would swap places
   when a filter crosses T); on the search engines the sort of `_score`, then the key field (measured above).
4. **On SQL the draw keeps `ranked`'s rule but is not the ranked node inside `plan()`.** It behaves as `ranked` does
   (a filter; the order when the request applies none; the total and the cache keys unchanged). But `plan()` counts
   each ranked key in PRD-C17's budget and binds each as its own literal, and every statement is built before any
   runs; so the draw is resolved after planning and after every refusal that needs no query, its keys are outside
   the budget, and they go back as ONE array parameter whose element type is the key's stored type: for a page under
   the rank only the page's keys, for a client order and for the panes every key of the draw (one HNSW scan per
   draw; a re-run could come back with another length). The draw takes the key kinds `ranked` takes, through the same
   check (a unique key of one column: whole numbers, text, UUIDs, in a stored type of SQLAlchemy or the dialect); a
   composite key raises as for `ranked`. The invariant, before the build: every row of the draw is found again by its
   key through the array, or the key column is refused before any statement; tested by decision 028's walk and the
   `CHAR(n)` case through the array bind on psycopg and asyncpg (a `text[]` against a `bpchar` column compares as
   text). The array costs up to twice the one-statement shape for a draw of 5,000 (measured above). Considered and
   not taken: one statement per need with the draw inside, which re-runs the draw per statement or needs every pane in
   one statement. The change to the requirements is narrow: the keys are a bound value, so every statement is
   still built, and every mistake that needs no query still found, before the draw runs, and PRD-A6's reason (a
   filter error is never a half-run query) holds. What changes: in PRD-C11 the draw and its bounded count stand
   beside the counts as queries that may run before a refusal (`page_out_of_range` is decided by the draw's length),
   and PRD-A6's "apart from the count of PRD-C11" names them.
5. **On the search engines the hits are the draw.** Identity is `_id`, which decision 028 could not use for the app's
   keys but fits here: the keys come from the hits and go back unchanged, never from the app. The draw is one knn request with k = N sorted
   by `_score` and the key; a client order and the panes go through an `ids` query over its keys (measured above);
   decision 028's mechanism (one term clause per key against a clause limit of 1,024) is not used. No exact side of
   the library's on the engines in their first release: the engine's answer at every size (Lucene 0.98-1.0 under
   every filter measured, Faiss 0.84, the stated figures).
6. **The library sets no pgvector setting.** 1.0.0 works by default; on 0.8.x the adopter sets `hnsw.iterative_scan`
   for the role or database (unset, a draw returns at most ef_search rows, and point 2 raises), and the declaration
   check reads it. Its cost: a role or database setting also changes the app's own vector queries; a role of its own
   for the table, or the savepoint per draw (works inside a transaction on all four drivers, fails under autocommit,
   three more round trips), avoids it. `relaxed_order` with the library's ranking matched or beat `strict_order` at
   equal ef_search in each of the 64 cells that ran both modes (higher in 38, equal in 26). The version policy holds: the current release first, an older one with
   configuration. Measured on 0.8.7 and 1.0.0; 0.8.2 to 0.8.6, which RDS, Aurora and Cloud SQL ship, were not run, and
   the two measured versions' planners already differed.
7. **The extension's schema** is declared (default: none, the search_path finds it) and verified by the declaration
   check; no catalogue read per request. A declared schema makes the operator and the cast schema-qualified. No pgvector Python
   dependency.
8. **Rows without a usable vector take no part:** the exact shape excludes NULL and NaN distances, so both shapes agree
   on which rows exist. A zero query vector under cosine raises (the app passed it; no new error code).
9. **The child shape:** the exact grouping when the filter leaves few chunks (39 ms where doubling cost 257 ms);
   above, doubling draws until N parents or a cap; the cap gives what was found, with one log line, as point 2.
10. **Fusion in Python on every engine**, the backend sending each product its own request. The one-statement fusion
    is faster on PostgreSQL (the Python path 1.1 to 3.2 times) and stays the alternative if the cost matters.
11. **A read-only declaration check** has what it needs: the index's operator class against the distance operator,
    the dimension (and the `halfvec(n)` cast), the extension's version and schema, and `hnsw.iterative_scan`.
12. **The score** can be a column computed from the ascending distance; ordering the engine by it defeats the index;
    ordering within the draw is the library's.
13. **IVFFlat, or no vector index:** nothing was measured; without an index the draw is the exact shape at the cost of
    a full scan.
14. **Retrieve-then-rerank** (analysis only): a call that returns the draw's keys and distances is the natural form,
    but handing up to N keys back through `ranked` meets its cap of 256. Nothing is promised.
15. **An exact-only first release** was considered and not taken. It is right every time and needs no setting, but an
    unfiltered request on a large table, a stranger's plain case, costs 243 ms at 100,000 matching rows and 920 ms at
    500,000 through the exact shape, so it would need a refusal above T that shuts that case out. Point 2 takes its
    benefit: nothing above T is promised that only HNSW's behaviour could keep.
16. **The cost a client can drive** is bounded by N, T and at most two draws, except the text half of fusion (it grows
    with the rows a word matches and doubles with the `searchPanesLast` pane) and the child shape's cap (no setting
    declares it yet). Built (#579): the child shape draws once, `max_exact_rows` child rows at most, so its cost is
    bounded as the rest.

Settled in review (listed in the release text when built): SearchPanes keeps PRD-R8's rule under
a draw, the `searchPanesLast` pane taking a second draw without its own selection and counting within its best N, as
facets over a knn result do; `ranked` and a query vector together raise; the library sets no pgvector setting; a
short draw above T keeps what was found unless the iterative scan is off. One surprise is the draw's own and goes to
docs/differences.md: a pane's `count` is counted within the best N, but selecting the entry takes the draw again
under the new filter, so a count of 3 can be followed by 100 rows; a search value never does that. PRD-R8's sentence
"Selecting an entry finds exactly its `total` rows" is read as for a request that filters nothing else, and gets that
clause in the build's PRD edit; it is no finding against `ranked`.

## Settled in review, with reasons (listed in the release text when built)

- `search[value]` with a query vector is unchanged: it stays PRD-F1's filter, and the recipe clears it, as the
  `ranked` recipe does (docs/usage.md). The vector parameter must not change what another wire field means, and 1.6.0
  published this pattern. A text half for fusion is a later issue with its own declaration.
- No score column in the first release: rows carry no score, the rank is the order when the request applies none
  (PRD-O9). A score is a wire contract that differs by metric and by engine; adding it later is a minor release, when
  an adopter asks.
- N at most 1,000, default 100; T default 10,000 (point 1 and 2); the names with the build issues. Both, and the
  first sentences of the PRD-C11 and PRD-A6 amendments (point 4), go to a fresh adversarial read first.

## Settled after the spike

- Goal 2's exception: the owner approved it on 2026-12-20, as PRD goal 2 words it: search by meaning exists only on
  the tables PRD-D25 names, and is not in the SyncTable and AsyncTable Protocols. PRD-D25 holds the rest of the
  proposal: SQLTable on another dialect raises before any query, MongoTable has none, the search engines follow.
- What the build left open is settled in the requirements: the vector parameter's type and the refusal of a NaN, an
  infinity or a magnitude pgvector cannot store before anything is sent (PRD-F49); the dimension declared, never read
  per request (PRD-D25); the draw under PRD-C20 (PRD-F49, PRD-O10); the reading of the iterative-scan settings
  (PRD-C21, and docs/databases.md on why it carries a vector cast).

Not covered: a table over several indices whose `_id`s repeat (`_id` is unique per index only, so the `ids`
query could find a foreign document; the library has asked for index and `_id` since January 2027); tables above 1,000,000 rows (at 20,000,000 a 0.1% filter matches 20,000 rows, above T, and the draw leans
on the planner's exact choice or comes back short); reproducibility under inserts (only `REINDEX` was measured, so
the draw is reproducible on unchanged data and index); ties at the draw's edge (duplicate embeddings: the index's
choice); PostgreSQL 15 to 17, a cold cache, partitioned tables, MongoDB, IVFFlat, `halfvec` latency at 1,000,000 rows
(only its plan), pgvector 0.8.0 to 0.8.6, search-engine replicas and multi-node clusters.
