# 042: The neighbours a search engine is asked for

This is the record of issue #704 on OpenSearch and Elasticsearch: how many neighbours a draw's `knn` clause asks for, and
why more than the page needs. Nothing here is a requirement, a public name or a first sentence. A fact is MEASURED
(2026-12-22, in local containers), READ or INFERRED. The machine ran other work, so the times are upper bounds.

## Setup

- OpenSearch 3.10.0 and 2.19.7 with `lucene` and with `faiss`, Elasticsearch 9.5.7 and 8.19.26 with their default
  mappings of 768 float dimensions (`bbq_hnsw`, the default without an Enterprise licence, and `int8_hnsw`), cosine, one
  shard and no replica where nothing else is said.
- "Real": the 140,416 arXiv abstracts, held-out queries and categories of
  [decision 039](039-a-filter-far-from-the-query.md), a category asked by its own abstracts and by others, and random
  filters: 662 requests. "Far": the harder synthetic set, 100,000 documents, filters that keep the 30%, 70% and 95% of the
  documents farthest from each of 30 queries.
- Each index twice: as indexed, in several segments, and merged into one.
- The share of the true nearest rows on the page, on the mean and at worst, and the median time in ms.

## What a draw of `top_k` neighbours found

Until 2.5.0 a draw asked for `k` = `top_k`. MEASURED, `top_k` 10, today's request before the arrow and the one built after
it:

| | State | Real, filtered | Far, filtered | Real, no filter |
|---|---|---|---|---|
| OpenSearch 3.10, `lucene` | as indexed | 1.000, 0.90, 9 → 1.000, 1.00, 13 | 0.833, 0.30, 15 → 1.000, 1.00, 20 | 0.999, 0.90, 9 → 1.000, 1.00, 10 |
| | merged | 0.992, 0.50, 8 → 1.000, 1.00, 15 | 0.577, 0.00, 24 → 1.000, 1.00, 29 | 0.992, 0.80, 7 → 0.999, 0.90, 9 |
| OpenSearch 2.19, `lucene` | as indexed | 0.950, 0.30, 13 → 1.000, 1.00, 26 | 0.596, 0.00, 29 → 0.999, 0.90, 66 | 0.864, 0.30, 10 → 1.000, 0.90, 26 |
| | merged | 0.903, 0.10, 6 → 1.000, 1.00, 39 | 0.401, 0.00, 23 → 0.983, 0.80, 44 | 0.858, 0.00, 5 → 1.000, 1.00, 10 |
| Elasticsearch 9.5, `bbq_hnsw` | as indexed | @@E95IR@@ | @@E95IF@@ | @@E95IN@@ |
| | merged | @@E95MR@@ | @@E95MF@@ | @@E95MN@@ |
| Elasticsearch 8.19, `int8_hnsw` | as indexed | 0.953, 0.70, 8 → 1.000, 1.00, 25 | 0.786, 0.20, 11 → 1.000, 1.00, 35 | 0.967, 0.80, 8 → 1.000, 1.00, 20 |
| | merged | 0.871, 0.40, 9 → 1.000, 1.00, 43 | 0.577, 0.00, 15 → 0.976, 0.70, 36 | 0.891, 0.40, 5 → 1.000, 1.00, 18 |

At `top_k` 100, without a filter and merged: OpenSearch 3.10 0.950, 0.70, 10 → 0.997, 0.94, 11; OpenSearch 2.19 0.960,
0.66, 8 → 0.998, 0.95, 12; Elasticsearch 9.5 @@E95M100@@; Elasticsearch 8.19 0.909, 0.60, 8 → 1.000, 0.99, 20.

Two things lose the rows. OpenSearch's `k` and Elasticsearch's `num_candidates` are how widely the graph is searched (INFERRED from the
figures): a filter's documents far from the query lie behind others the search gives up on. And Elasticsearch's default mappings search
rounded vectors: on 8.19 neither more `k` nor more `num_candidates` changes an unfiltered answer (0.900 and 0.60 at every
size to 3,000), and scoring the candidates again from the stored floats makes it whole.

## The request built

- The width of the search is 10,000 with a filter, the most either engine takes, else twice `top_k` and at least 500 on
  OpenSearch and 1,000 on Elasticsearch. `size` stays `top_k`, so the page, `recordsFiltered` and what a query text is fused
  with are what they were.
- On OpenSearch the width is `k`. On Elasticsearch it is `num_candidates`; `k` is `top_k`, at least 100, and
  `rescore_vector: {"oversample": 3.0}` has three times `k` candidates scored again from the stored floats.
- **500**, because on OpenSearch 2.19, merged, 300 left one answer of 0.80 at `top_k` 10 and 200 one of 0.84 at 100; from 500
  on every answer held 0.90 or more, in both states, at 1, 3 and 10 shards, on 2.19 and on 3.10. Twice `top_k` above it: at
  `top_k` 1,000 on 2.19, merged, 0.984, 0.94, 49 with `k` 1,000 and 0.997, 0.98, 57 with 2,000. Between `top_k` 100 and 1,000
  nothing was measured.
- **Few vectors scored again on Elasticsearch.** Each is a read that can miss the memory, which is what a rounded mapping is for. A
  first build asked for `k` 10,000 with a filter and 500 without: at 1,000,000 documents on 8.19.26, in a container whose
  page cache (3.6 GB) did not hold the vectors, a request without a filter took 254 ms at `top_k` 10 and 541 at 100, for 13.
  With 300 vectors it takes 37 and 46 (below), and finds as much.
- **Oversample 3.0** is the default of the `bbq` mappings, which a query's own number replaces (READ in
  `DenseVectorFieldMapper`), so no request scores fewer again than in 2.5.0. MEASURED on 9.5.7 with 1.0 and a `k` of twice
  `top_k`: worse than 2.5.0 on 194 of 200 queries at `top_k` 300 and 199 at 1,000. A mapping's own larger number is replaced too.
  On an `hnsw` mapping, which rounds nothing, it does nothing: on 8.19.26 the same rows, and 20.3 ms for 20.7.
- **A width of 10,000 with a filter**, because narrower ones lose the far documents: on 8.19.26, merged, before any scoring again,
  1,000 kept 0.859 of the nearest 10, 0.10 at worst, 3,000 0.909 and 0.50, 10,000 0.944 and 0.70. On the real filters 1,000
  was as good.
- **Every float mapping tried takes `rescore_vector`** on 8.19.26 and 9.5.7: `hnsw`, `flat`, and the `int8`, `int4` and `bbq`
  ones of each, four similarities, in a `nested` field, and `bfloat16` on 9.5.7; so do `byte` and `bit` fields. It fails
  where a request without it does (`index: false`). `bbq_disk`, from 9.4 the default under an Enterprise licence, was not
  run: READ in the same source, it goes the same way as the others. READ: the parameter came with 8.18, and the library
  takes 8.19 on. Elasticsearch 9.0 to 9.4 were not run; that they take it is INFERRED.
- **One rule for `lucene` and `faiss`**, as a request does not know which one maps the field. MEASURED on the far set, `faiss`
  with `k` 10,000 found every row on both versions, in both states (as indexed, today: 0.610 and 0.696 at `top_k` 10, at
  worst none), in 44 to 75 ms for 27 to 43. `ef_search` is not sent: raised to 10,000 it took 150 to 970 ms, and with a
  `k` of `top_k` it had made the answers worse.

## At a million documents

@@1M@@

## Child vectors and fusion

@@NESTED@@

## What stays

- **`faiss` without a filter**, merged, the synthetic set: 3.10.0 kept 0.950, 0.880 and 0.685 of the true nearest 10, 100 and
  1,000 on the mean and 0.70, 0.81 and 0.64 at worst, 2.19.7 0.940, 0.878 and 0.683, and 0.60, 0.80 and 0.65, whatever `k` is;
  as indexed 0.978 or more on both. A larger `ef_search` in the mapping is the adopter's.
- The far set, merged, at `top_k` 10: at worst 0.80 on OpenSearch 2.19 and 0.70 on Elasticsearch 8.19.

## The designs weighed

- **The rows nearest without the filter, the filter applied after** (PostgreSQL's, decision 039): it answers a filter
  near the query as well, and needs a second search where it misses.
- **An exact score of every matching document** (`script_score`): right at every size, about 1 s at 750,000 to 1,000,000
  documents, and it fails on a cluster that refuses scripts.
- **The same width with and without a filter:** on OpenSearch 10,000 without one costs 24 to 96 ms where 500 costs 7 to 33.
