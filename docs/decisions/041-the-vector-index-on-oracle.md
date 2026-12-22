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

- The exact draw, `FETCH EXACT`, `top_k` 100: 37 ms over 10,000 matching rows, 460 to 630 ms over 100,000 and over the
  whole table; on another table 0.8 s over 600,000 rows and 1.6 s over 1,000,000. Oracle Database Free ran it on one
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
- What a user without extra rights can read: `ALL_INDEXES` with the index's subtype and status. Its distance is in views
  such a user cannot read (`V$VECTOR_INDEX`), and there is no `ALL_VECTOR_INDEXES`.
- Inside the `FETCH APPROX` query, `WHERE embedding IS NOT NULL`, or the key in the `ORDER BY`, turns the plan into a
  full scan, so the draw orders by the distance alone and is ranked outside.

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
4. **The key of a probe is looked up** in the catalogue before each probe, as on PostgreSQL: a key the database does not
   hold unique would find several rows for one. MEASURED: asked of the unique indexes alone it takes 3 ms, and with the
   constraints' views beside them 27 ms, so a primary key over an index that is not unique is not seen, and its
   requests are answered exactly.
5. **`FETCH APPROX` under the filter is not used:** where the filter lies far it costs more than the exact draw, and
   decision 036 found an IVF index short under one.
6. **Child vectors stay exact.** A probe of child rows was not measured on Oracle.

The price: a miss pays the probe beside the exact draw, 36 to 45 ms with an index that serves. Where none does, the
probe is itself a full scan, so a filtered miss costs up to twice the exact time. `check_vector_search` warns of a
column without a valid HNSW index and names what it cannot see.
