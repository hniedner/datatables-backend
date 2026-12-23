# 041: The vector index on Oracle

This is the record of issue #691: when an HNSW index answers a search by meaning on Oracle. Nothing here is a
requirement, a public name or a first sentence. A fact is MEASURED (2026-12-22, in a local container) or INFERRED.

## Setup

- Oracle AI Database 26ai Free, release 23.26.4 (`gvenzl/oracle-free:23.26.4-faststart`), in a container on a machine
  that ran other work, so the times are upper bounds.
- The 140,416 arXiv abstracts of 768 dimensions, their 200 held-out queries and the filters of
  [decision 039](039-a-filter-far-from-the-query.md); only the requests whose filter leaves more than 10,000 rows: 514
  asked by abstracts of the filter's own category ("same"), 2,086 by others ("other"), 600 under a random filter.
- An HNSW index: `ORGANIZATION INMEMORY NEIGHBOR GRAPH DISTANCE COSINE WITH TARGET ACCURACY 95`, `vector_memory_size`
  750M.

## Measured

- The exact draw, `FETCH EXACT`, `top_k` 100, the medians of three runs: about 40 ms over 10,000 matching rows, 0.4 to
  0.8 s over 100,000 and 0.5 to 0.9 s over the whole table; on another table 0.8 s over 600,000 rows and 1.6 s over 1,000,000. Oracle Database Free ran it on one
  core.
- Without a filter, `FETCH APPROX`: `top_k` 100 in 9 ms, 0.998 of the true nearest on the mean and 0.94 at worst;
  `top_k` 10 in 6 ms, all of them.
- The probe, the 1,000 rows nearest without the filter, joined back by the key, then the filter, at `top_k` 100: the
  share of the requests of which at least `top_k` rows are left, and the share of the true nearest these hold, on the
  mean and at worst:

  | | same | random | other |
  |---|---|---|---|
  | served | 0.998 | 0.857 | 0.144 |
  | found | 1.000, 0.99 | 0.999, 0.97 | 0.998, 0.96 |

  At `top_k` 10 it serves 43% of the other requests, with 0.994 on the mean and 0.70 at worst. It takes 36 to 45 ms at
  the median, served or not.
- `FETCH APPROX` under the filter itself: under two filters that keep the 30% and the 70% of the rows farthest from each
  query it found 0.995 to 1.000 of the true nearest, in 0.6 to 1.4 s, longer than the exact draw.
- An index that cannot serve is silent. Without an index, with an invisible one and with one of another distance,
  `FETCH APPROX` runs a full scan, exact, with no error. After a restart the index was not loaded again within 5
  minutes, requests ran exact, and `ALL_INDEXES` still showed it `VALID`.
- What a user who does not own the table can read: `ALL_INDEXES` with the index's subtype, status and visibility. Its
  distance is in `V$VECTOR_INDEX`, which takes extra rights, and in an internal view that shows it to the owner alone
  (`SYS.KU$_VECTOR_INDEX_VIEW`); there is no `ALL_VECTOR_INDEXES`.
- Inside the `FETCH APPROX` query, `WHERE embedding IS NOT NULL`, or the key in the `ORDER BY`, turns the plan into a
  full scan, so the draw orders by the distance alone and is ranked outside.
- Where no index serves, at 40,000 rows: `FETCH APPROX` with the distance written twice, as SQLAlchemy's dialect writes
  a named one, took 204 ms, ordered by the column's place 94 ms, and the exact draw 77 ms (medians of 9). With an HNSW
  index each took 6 to 7 ms. The library orders by the place.
- On a flexible column that holds vectors of two lengths, a probe under a filter that keeps one of them raises Oracle's
  ORA-51808, as it measures every row first; Oracle builds no vector index on such a column.

## Decision

1. **`max_exact_rows=None` stays exact at every size on Oracle.** That is what 2.5.0 answers, no index can be counted on
   (above), and the exact draw needs none.
2. **A `max_exact_rows` the table sets asks for the index.** Above it an unfiltered request takes `FETCH APPROX`; a
   filtered one of `top_k` up to 100 the probe. An answer of fewer than `top_k` rows, and a filtered request of a larger
   `top_k`, takes the exact draw, at every size, with nothing logged, as the answer is right.
3. **It differs from PostgreSQL's**, where the index answers a filtered request above a `max_exact_rows` the table sets.
   That is the option's meaning there since 2.0, for apps that prefer a fast page. On Oracle the option had no effect
   before, so nothing is owed to an older meaning, and the exact draw that stands behind a miss is the one every
   request ran.
4. **The index and the key of a probe are looked up** in the catalogue, by one statement before each probe, as on
   PostgreSQL. Without a valid, visible HNSW index the probe would measure the whole table where the exact draw reads
   only the matching rows, and could fail on a row the filter leaves out. A key the database does not hold unique would find several rows for one. MEASURED: asked of the unique indexes alone it takes 3 ms, and with the
   constraints' views beside them 27 ms, so a primary key over an index that is not unique is not seen, and its
   requests are answered exactly.
5. **`FETCH APPROX` under the filter is not used:** where the filter lies far it costs more than the exact draw, and
   decision 036 found an IVF index short under one.
6. **Child vectors stay exact.** A probe of child rows was not measured on Oracle.

The price: a miss pays the probe beside the exact draw, 36 to 45 ms with an index that serves. Under an index that the
catalogue shows and Oracle does not take (of another distance, or not loaded after a restart), a probing request
measures the whole table, 0.5 to 0.9 s here, where 10,000 matching rows cost about 40 ms, and nothing tells of it;
`check_vector_search` names both as what it does not read.
