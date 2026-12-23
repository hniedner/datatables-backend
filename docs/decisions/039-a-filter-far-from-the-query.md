# 039: A filter far from the query

This is the record of issue #704: what a filter does to the nearest rows an index finds, the designs weighed against it
on PostgreSQL, and what was built. Nothing here is a requirement, a public name or a first sentence. A fact is MEASURED
(2026-12-22, in a local container), READ (from a source, with where) or INFERRED. The search engines'
change is [decision 042](042-the-neighbours-a-search-engine-is-asked-for.md).

## Setup

- PostgreSQL 18.7 with pgvector 1.0.0 (and 0.8.7 where named), 4 CPUs, 2 GB of shared buffers, warm,
  `max_parallel_workers_per_gather` 2 (the default), HNSW under cosine at its defaults, `hnsw.iterative_scan` at
  `relaxed_order`, `hnsw.ef_search` 40.
- 140,616 arXiv abstracts of 2018, 768 dimensions
  ([the data set](https://huggingface.co/datasets/bluuebunny/arxiv_embeddings_Alibaba-NLP_gte-base-en-v1.5)): 140,416 in
  the table and 200 held out as queries. The filters are 15 real categories and pairs of them, each asked by the abstracts of the category
  ("same") and by the others ("other"), and random filters of 10, 30 and 50% of the rows. Only the requests whose filter leaves more than 10,000
  rows are counted: 514 same, 2,086 other, 600 random. Two filters built for each query keep the 30% and the 70% of the rows farthest from it.
- The times of the exact answer above 140,000 rows are on 1,000,000 rows, the same vectors repeated with a little noise.
- The child shape: the same vectors as child rows, five to a parent.

## The defect

- MEASURED, the draw an index serves under the filter, as the library sent it, at `top_k` 100, the share of the true nearest rows on the
  mean, and the requests that got less than half of them: same 0.974 (none), random 0.979 (none), other 0.728 (22.8%); under the
  30% farthest 0.004 and the 70% farthest 0.091 (all of them). At `top_k` 10, other: 0.828 (8.7%).
- INFERRED from it: the index walks the rows nearest the query and applies the filter to what it meets; it stops at
  `hnsw.max_scan_tuples` or its memory bound before it reaches rows that lie far.
- MEASURED on synthetic clusters (100,000 rows, a filter keeping the 30% farthest): the best of the settings tried
  (`hnsw.ef_search` 1,000, `hnsw.max_scan_tuples` 200,000, `hnsw.scan_mem_multiplier` 8) held 17% and 32% of the true
  nearest 10 on two data sets; a partial index on the filter's rows 22% and a partition 40% at the defaults, 42% and 77%
  at larger settings, as the query is as far from the rows these hold.

## The probe

The rows nearest without the filter, the filter applied after the limit: the index is asked what it answers well.

- MEASURED, by the rows read, at `top_k` 100: the share of the requests of which at least `top_k` rows are left
  ("served"), and the share of the true nearest rows such an answer holds, on the mean and at worst (one index build; on a second, 0.88 at worst for other).

  | Rows read | ms | same | random | other |
  |---|---|---|---|---|
  | 1,000 | 17 | 0.996; 0.999, 0.94 | 0.850; 0.995, 0.95 | 0.144; 0.989, 0.90 |
  | 3,000 | 39 | 1.000; 1.000, 0.99 | 1.000; 0.999, 0.97 | 0.316; 0.979, 0.68 |
  | 10,000 | 74 | 1.000; 1.000, 0.99 | 1.000; 0.999, 0.97 | 0.679; 0.888, 0.25 |

  A longer list serves more requests and serves them worse, as an index's far candidates are the ones it finds worst: 3.4% of the
  other requests served from 10,000 rows hold less than half of the true nearest. At 1,000 rows a random filter of 10% is served in 55% of the
  requests, one of 30% or 50% always. At `top_k` 10 other requests are served in 42%, 0.980 on the mean and 0.40 at worst.
- MEASURED, under child vectors, the survivors counted as parents (every fourth request): 0.993, 0.793 and 0.116 served at `top_k` 100.
- MEASURED on 0.8.7: `relaxed_order` serves the same share (0.993, 0.833, 0.120 on every fourth request); with the
  scan off a probe reads 40 rows, serves nothing at `top_k` 100 and costs 2 ms. Under `strict_order` on 1.0.0 as many are served, with
  0.938, 0.937 and 0.901 of the true nearest, at worst 0.51.
- MEASURED, in SQL: the filter in the query around the limit, or the 1,000 keys in a `MATERIALIZED` CTE joined back to
  the table, give the same rows in 20 of 20 queries, in 14.8 and 16.9 ms. The library sends the join, because every
  filter then reads the table under the names the app wrote it for.
- MEASURED once on an IVFFlat index (1.0.0, 374 lists, `ivfflat.iterative_scan` at `relaxed_order`, probes at the default, every
  fourth request, through the library): 0.993, 0.813 and 0.110 served at `top_k` 100, holding 0.927, 0.890 and 0.803 of the true nearest, at
  worst 0.44; at `top_k` 10 other requests are served in 33%, holding 0.733 on the mean and none at worst. An IVFFlat index read
  1,000 rows deep misses more than HNSW does, and what it misses there a served answer misses too.

## The exact answer above the bound

- MEASURED, 100 nearest rows, one core with the `MATERIALIZED` CTE of the answer up to 10,000 rows, and
  `ORDER BY distance + 0, key` without it, which PostgreSQL planned with two workers from 50,000 rows on:

  | Matching rows | CTE, ms | `+ 0`, ms | The count, ms |
  |---|---|---|---|
  | 10,000 | 33 | 46 | 1 |
  | 100,000 | 282 | 206 | 6 |
  | 250,000 | 668 | 400 | 11 |
  | 500,000 | 1,417 | 960 | 22 |
  | 1,000,000 | 2,283 | 1,523 | 39 |

  Cast to `halfvec` the times are alike. At 10,000 rows the CTE is the faster, so the answer up to the bound keeps it.
- MEASURED: `ORDER BY distance, key` is served by the HNSW index with an incremental sort for the key, so it is not
  exact; with `+ 0` no plan took the index, with sequential scans, sorts and bitmap scans turned off, at a random page cost of
  0.01, and under a generic plan.

## The designs weighed

1. **Exact at every size under a filter.** Always right, and no probe to explain. But a filter near the query, the
   common search inside one's own subject, would cost what the matching rows cost (95 ms at 36,000) where the probe takes 15,
   and above some size an exact answer has no bound a client could not drive up.
2. **The probe, then exact up to a ceiling, then the index** (built). The common request stays as fast as an unfiltered one;
   the others cost what they need, and the ceiling bounds it.
3. **A longer list of candidates**, or doubling it until enough rows are left: slower and worse, as the table above shows,
   and it never ends for a filter that lies far.
4. **pgvector's settings, a partial index or partitions.** The first changes the app's own queries (decision 029, point 6), the others
   are the adopter's schema, which the library asks nobody to change; and none mends the defect, as measured.

## What the build takes

- 1,000 rows, as the recall of what is served falls beyond it. The probe runs for a `top_k` up to 100: at 1,000 rows a larger
  one is served only under filters that keep most of the neighbourhood.
- A ceiling of 500,000 rows with a vector, about a second at 768 dimensions with two workers. The time grows with the
  dimensions; no setting names the ceiling, as `max_exact_rows` is the app's own.
- A `max_exact_rows` the app sets keeps its meaning: an app that chose a bound chose what happens above it.
- Above the ceiling a full answer of the index is logged, as nothing else tells of it.
- The first count and the exact answer up to 10,000 rows are as they were. The count runs a second time above, cut at the
  ceiling, only for a request the probe does not serve.
- A filter can be inside the source, where no condition of the request shows it. A source is unfiltered only as a `Table` or
  an alias of one, or as a QuerySet without a condition, `distinct()`, tables of its own, an inner join, a parent's table or a vector across a
  relation; anything else counts as a filter. A finer rule, which read a select for its conditions, was built and dropped: MEASURED, a
  select of a single-table-inheritance subclass's columns shows none until SQLAlchemy compiles it, and the index's draw then
  ran under it. The price: an unfiltered request over a plain select or a join is probed, which its rows all pass, and with a
  `top_k` above 100, or without a probe, measured up to the ceiling. The way out is an explicit `max_exact_rows`.
- The probe reads the stored table when the source's key and vector are both its columns, and never the filtered source,
  whose rows the index would again find under the filter. It finds a row again by its key, so the key must be one stored
  row's alone: MEASURED, over a table of two revisions a document, a source of the current ones gave each document the distance of its old
  revision, a full page of wrong rows. So the database must hold the key unique: a valid unique index of that column alone, without a WHERE clause and not
  deferrable. The `Table`'s declaration is not asked: a light `Table` leaves its key out, and one declared to map a table without a key
  names a column the database does not hold unique;
  the parent's key of child rows, which are grouped, needs none. A child source that counts as filtered has no probe, since the
  parent's key does not tell which of its child rows the filter keeps.
- The probe runs only under a valid HNSW or IVFFlat index without a WHERE clause: without one it would sort the whole table,
  which the ceiling does not bound, where the exact answer reads the matching rows alone. The catalogue is asked each time a
  probe is about to run, for this index and the key's in one statement, which a table with an explicit `max_exact_rows` never sends; an answer kept would be wrong after a `DROP INDEX` or a `REINDEX`.
  PostgreSQL marks a partitioned table's own index valid once every partition has one, so that index is the one asked for.
- A database view and a row-level security policy show nothing in a statement, and stay a stated limit.

## The build, measured

- MEASURED through `SQLTable.fetch_sync` on the same data and a new HNSW index: served at `top_k` 100 0.996 (same), 0.850 (random;
  0.55, 1 and 1 at 10, 30 and 50%) and 0.144 (other), holding 0.999, 0.995 and 0.989 of the true nearest, at worst 0.88; at `top_k` 10
  1, 1 and 0.417, at worst 0.40. Every answer not served was exact and held all of them. Over all other requests the
  answer held 0.998 of the true nearest 100, where the draw before held 0.728.
- INFERRED, not run: a probe over a view or under a row-level security policy, whose condition PostgreSQL applies inside the
  1,000 rows; PostgreSQL 15 to 17.
