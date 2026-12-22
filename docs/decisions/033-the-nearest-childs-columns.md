# 033: The distance and the nearest child's columns as row fields

This is the record of how issue #602 reads each row's distance to the query vector and the columns of its nearest
child row (PRD-D25's `distance_column`, PRD-D26's `ChildVectors(columns=..., unique_key=...)`), and of the
measurements behind the statement. Nothing here is a requirement or a public name. A fact is MEASURED (2026-12-21, on
synthetic data), READ (from a source, with where) or INFERRED. The scripts were run by hand and are not kept in the
repository; the figures are copied from their output.

## Setup

- SQLite 3.53.1 with sqlite-vec 0.1.9 on CPython 3.14.7, macOS on an Apple M4 Max. 1,000,000 chunk rows over 95,156
  documents (1 to 20 each, a document's chunks stored side by side), 768 float32 values each, 19,934 NULL and 1,053
  zero vectors; 4.0 GB. The page's keys bound as one JSON array, as the library binds a draw's. Warm, the median of 5
  or 7 runs, each with a random query vector and a random page.
- PostgreSQL 18.7 (aarch64) with pgvector 1.0.0 in a podman VM on the same machine, psycopg 3.3.9, the data in memory
  (I/O not measured). 1,047,148 chunk rows over 100,004 documents (1 to 20 each), `vector(768)`, 5,005 NULL and 4,694
  zero vectors. The query vector bound as text and cast, as the library sends it.
- Both: a few documents built for the edge cases: no chunk, only NULL or zero vectors, a zero vector beside a normal
  one, two chunks at the same distance.

## The forms

The page is cut first; the question is how to find, for each of its rows (10 or 100), the child row with the least
usable distance, a tie by the child's key, and read the distance and the child's columns from that same child row.

- (i) A correlated subquery per page row: `ORDER BY distance, key LIMIT 1` over the row's children, then the child
  row joined by its key.
- (ii) One pass: `row_number() OVER (PARTITION BY parent ORDER BY distance, key)` over the children of the page's
  rows, the first of each.

### SQLite (MEASURED, median ms)

| Form | Page 100, no index | Page 100, index on the parent key | Page 10, no index | Page 10, index |
|---|---|---|---|---|
| (i) | 86,888 to 103,169 | 4.48 to 5.33 | 11,405 | 0.19 to 0.33 |
| (ii), the distance in the window | 1,064 to 1,226 | 8.28 to 9.19 | 1,106 to 1,146 | 0.41 to 0.45 |
| (ii), the distances first in a `MATERIALIZED` CTE | 1,171 | 4.85 | 1,157 | 0.25 |

- Without an index on the child's parent key SQLite builds no automatic index for (i): each page row reads the whole
  chunk table (EXPLAIN QUERY PLAN: a correlated scalar subquery over `SCAN c`). (ii) reads it once a page, whatever the
  page's size; reading it, not computing distances, is its cost.
- Distance calls, counted through a wrapper: the window over the distance computes it two or three times a child row
  (once as the sort key, once as the column, once more in a `WHERE`); a `LIMIT -1` subquery does not stop it here, as
  SQLite flattens it into the window's own subquery (unlike the grouping of decision 031); the `MATERIALIZED` CTE
  computes it once.
- SQLite sorts NULL first ascending, and a zero vector under cosine has a NULL distance: without `NULLS LAST` (SQLite
  3.30 and later) or a filter, a zero-vector child wins.

### PostgreSQL (MEASURED, median ms, a fresh statement text each time as `fresh_condition` gives)

| Index state | Page | (i) | (ii) |
|---|---|---|---|
| none | 100 | 9,077 | 37 |
| none | 10 | 798 | 46 |
| b-tree on the parent key | 100 | 9.6 | 8.9 |
| b-tree on the parent key | 10 | 2.2 | 1.4 |
| b-tree and HNSW | 100 | 9.7 | 7.5 |
| HNSW only | 100 | 14,915 | 88 |

- With a b-tree the two forms take the same time within the noise (about 3 ms). Without one, (i) scans the chunk table
  once per page row.
- An HNSW index never served (ii), under any `hnsw.iterative_scan` setting, with sequential and bitmap scans off. With
  sequential scans off and no b-tree, it served (i) without `+ 0` as an index scan by distance filtered by parent after
  it: 96 or 97 of 100 page rows came back with no winner or a farther child's. With `+ 0` it was never used.
- A generic plan (a prepared statement from its sixth run, `plan_cache_mode` auto) puts the distance test before the
  page's keys and parses the vector's text for every row of the table: 31 to 60 s. `fresh_condition` keeps every run
  on a custom plan, as for the draws (decision 029).

## The choice

- Form (ii): the child rows of the page's rows with their parent's key, their parent key and their key and their
  distance, in a subquery; the window over it ordered by the distance `NULLS LAST` and then the child's key; the first
  child row of each row kept when its distance is usable (not NULL, and below NaN on PostgreSQL); the child's columns
  read by joining it back on its parent key and its key. Every engine reads the children of the page's rows once, no
  index can serve the window's order, and no vector or child column is carried through a sort. A row whose children
  have no usable distance has no winner, so it shows `None` for the distance and the columns. With `distance_column`
  alone the least distance is `min()` over the row's children, which leaves NULL out (and NaN, which sorts above every
  number, is read as `None`).
- A plain subquery, not a `MATERIALIZED` CTE: the CTE computes the distance once a child row instead of twice (1.5 ms
  at a page of 100 with the index on SQLite), but needs SQLite 3.35, where the rest of SQLite's search by meaning runs
  on any SQLite with window functions and `NULLS LAST` (3.30), as the `LIMIT -1` barrier of decision 031 does.
- A second statement after the page, for the page's keys, bound as a draw's keys are: not the page statement cut in a
  subquery with its order applied again outside it. The order's terms are expressions over the source with each
  database's placement of NULL and the tie-breaker; applying them again outside would select and relabel each of them,
  where the second statement leaves the page statement as it was, with its key read last. It costs one round trip, and
  a row deleted or left without a vector between the two statements shows `None` (one embedded again shows its new
  distance), as a row changed between the draw and the page is already lost (PRD-F49).
- The library asks for no index, as decision 031 does not: an index on the child table's parent key turns one read of
  the child table a page into an index search (the usage guide gives the cost).

## The library's statement (MEASURED)

The library's own statements through `fetch_sync`, a page of 100 of an unfiltered request over all the chunks above
(`max_exact_rows` 1,000,000 on PostgreSQL, so the draw is exact), the median of 5 requests each:

| Engine | Index on the parent key | Request without the fields | With them | The fields' statement alone |
|---|---|---|---|---|
| SQLite | none | 1,368 ms | 1,969 ms | |
| SQLite | yes | 1,402 ms | 1,418 ms | |
| PostgreSQL | none | 2,597 ms | 2,609 ms | 27 to 39 ms |
| PostgreSQL | yes | 2,575 ms | 2,579 ms | 2.4 to 3.4 ms |

- SQLite without the index reads the chunk table once (`SCAN chunks` with a Bloom filter on the page's keys), about
  600 ms at 4 GB; with it, an index search for each page row.
- PostgreSQL without the index runs a parallel sequential scan of the chunk table's heap, whose vectors stay in TOAST
  and are read only for the page's chunks; with it, an index scan for each page row. Either way the child row is joined
  back by its primary key. No HNSW index was present: none can serve the window's order (above).

## Not measured

Linux, a cold disk, chunks stored apart from their document's, and a child table over 1,000,000 rows.
