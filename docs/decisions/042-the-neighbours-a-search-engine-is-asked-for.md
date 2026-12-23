# 042: The neighbours a search engine is asked for

This is the record of issues #704, #721 and #722 on OpenSearch and Elasticsearch: how many neighbours a draw's `knn` clause asks
for, and why that is more than the page needs. Nothing here is a requirement, a
public name or a first sentence. A fact is MEASURED (2026-12-22, in local containers), READ or INFERRED. The machine ran other work, so the times are upper bounds.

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

Until 2.5.0 a draw asked for `k` = `top_k`. MEASURED, `top_k` 10, that request before the arrow and after it the one
built on OpenSearch, and on Elasticsearch the one tried and not built:

| | State | Real, filtered | Far, filtered | Real, no filter |
|---|---|---|---|---|
| OpenSearch 3.10, `lucene` | as indexed | 1.000, 0.90, 9 → 1.000, 1.00, 13 | 0.833, 0.30, 15 → 1.000, 1.00, 20 | 0.999, 0.90, 9 → 1.000, 1.00, 10 |
| | merged | 0.992, 0.50, 8 → 1.000, 1.00, 15 | 0.577, 0.00, 24 → 1.000, 1.00, 29 | 0.992, 0.80, 7 → 0.999, 0.90, 9 |
| OpenSearch 2.19, `lucene` | as indexed | 0.950, 0.30, 13 → 1.000, 1.00, 26 | 0.596, 0.00, 29 → 0.999, 0.90, 66 | 0.864, 0.30, 10 → 1.000, 0.90, 26 |
| | merged | 0.903, 0.10, 6 → 1.000, 1.00, 39 | 0.401, 0.00, 23 → 0.983, 0.80, 44 | 0.858, 0.00, 5 → 1.000, 1.00, 10 |
| Elasticsearch 9.5, `bbq_hnsw` | as indexed | 0.932, 0.40, 13 → 1.000, 1.00, 15 | 0.451, 0.10, 6 → 0.896, 0.60, 7 | 0.968, 0.70, 8 → 1.000, 0.90, 10 |
| | merged | 0.921, 0.30, 4 → 1.000, 1.00, 6 | 0.456, 0.00, 13 → 0.894, 0.60, 19 | 0.966, 0.70, 5 → 0.999, 0.90, 5 |
| Elasticsearch 8.19, `int8_hnsw` | as indexed | 0.953, 0.70, 8 → 1.000, 1.00, 25 | 0.786, 0.20, 11 → 1.000, 1.00, 35 | 0.967, 0.80, 8 → 1.000, 1.00, 20 |
| | merged | 0.871, 0.40, 9 → 1.000, 1.00, 43 | 0.577, 0.00, 15 → 0.976, 0.70, 36 | 0.891, 0.40, 5 → 1.000, 1.00, 18 |

At `top_k` 100, without a filter and merged: OpenSearch 3.10 0.950, 0.70, 10 → 0.997, 0.94, 11; OpenSearch 2.19 0.960,
0.66, 8 → 0.998, 0.95, 12; Elasticsearch 9.5 0.967, 0.78, 9 → 0.996, 0.94, 10; Elasticsearch 8.19 0.909, 0.60, 8 → 1.000, 0.99, 20 with a
`k` of 100, where the request tried asked for 300.

Two things lose the rows. OpenSearch's `k` and Elasticsearch's `num_candidates` are how widely the graph is searched (INFERRED from the
figures): a filter's documents far from the query lie behind others the search gives up on. And Elasticsearch's default mappings search
rounded vectors: on 8.19 neither more `k` nor more `num_candidates` changes an unfiltered answer (0.900 and 0.60 at every
size to 3,000), and scoring the candidates again from the stored floats makes it whole.

## The request built, on OpenSearch

- `k`, the width of the search, is 10,000 with a filter, the most OpenSearch takes, else twice `top_k` and at least 500.
  `size` stays `top_k`, so the page, `recordsFiltered` and what a query text is fused with are what they were.
- **500**, because on OpenSearch 2.19, merged, 300 left one answer of 0.80 at `top_k` 10 and 200 one of 0.84 at 100; from 500
  on every answer held 0.90 or more, in both states, at 1, 3 and 10 shards, on 2.19 and on 3.10. Twice `top_k` above it: at
  `top_k` 1,000 on 2.19, merged, 0.984, 0.94, 49 with `k` 1,000 and 0.997, 0.98, 57 with 2,000. Between `top_k` 100 and 1,000
  nothing was measured.
- **One rule for `lucene` and `faiss`**, as a request does not know which one maps the field. MEASURED on the far set, `faiss`
  with `k` 10,000 found every row on both versions, in both states (as indexed, in 2.5.0: 0.610 and 0.696 at `top_k` 10, at
  worst none), in 44 to 75 ms for 27 to 43. `ef_search` is not sent: raised to 10,000 it took 150 to 970 ms, and with a
  `k` of `top_k` it had made the answers worse.

## The request tried first on Elasticsearch, and not built

`num_candidates` 10,000 with a filter, else twice `top_k` and at least 1,000; `k` three times `top_k`, at least 100 and at
most 500, or `top_k` where that is more; and `rescore_vector: {"oversample": 3.0}`, which has three times `k` candidates
scored again from the stored floats: 300 at `top_k` 10, 900 at 100. It is what the table above shows, and it found the nearest
documents. It is not sent, because each vector scored again is a read that can miss the memory, which is what a rounded
mapping is for. MEASURED on 8.19.26, 1,000,000 documents, 36 segments, an 8 GB container whose page cache did not hold the
vectors, `top_k` 10, the request of 2.5.0 → this one, medians in ms of the first of two passes, the second like it:

| no filter | a category | a filter that keeps 70% |
|---|---|---|
| 21 → 456 | 78 → 960 | 9 → 508 |

On 9.5.7 at that size, warmed, it took 8 → 10, 10 → 19 and 9 → 13. A request does not know the version it talks to, nor
whether the vectors are in memory. So 2.6.0 kept the request of 2.5.0, `k` = `top_k` and `num_candidates` twice
that, from 100 to 10,000. Why it took so long was found later (the next section). What was learned:

- **What is in memory decides the time.** On 8.19.26 at the same size this request took 37 to 46 ms in a run whose
  query vectors had been searched just before, and 456 ms for new ones. An earlier design that scored 1,500 again (`k` 500
  without a filter) took 254 ms at `top_k` 10 and 541 at 100, for 13, as measured in the first way.
- **Three times `top_k` as `k`**, because `bbq` needs it. MEASURED on 9.5.7, `top_k` 100, a category asked by others, as
  indexed and merged: 2.5.0 kept 0.927 and 0.904, at worst 0.64; a `k` of `top_k` 0.945 and 0.945, at worst 0.75; of twice 0.988
  and 0.988, 0.87; of three times 0.996 and 0.996, 0.93. On 8.19.26, `int8`, a `k` of 100 was enough.
- **At most 500**, so that a large `top_k` does not read thousands of vectors more: from `top_k` 500 on as many are scored again as
  the `bbq` default scored in 2.5.0. MEASURED on 9.5.7, merged, without a filter: at `top_k` 300 0.967 → 0.985, at worst 0.79 →
  0.89, though 13 of 200 queries lost a little; at 1,000 0.971, 0.90 as before; with a filter 0.931 → 0.989 and 0.974 → 0.981.
- **Oversample 3.0** is the default of the `bbq` mappings, which a query's own number replaces (READ in
  `DenseVectorFieldMapper`), so no request would score fewer again than that default does. A mapping's own larger number is
  replaced too. On an `hnsw` mapping, which rounds nothing, the parameter does nothing: on 8.19.26 the same rows, and 20.3 ms
  for 20.7.
- **A width of 10,000 with a filter**, because narrower ones lose the far documents: on 8.19.26, merged, before any scoring again,
  1,000 kept 0.859 of the nearest 10, 0.10 at worst, 3,000 0.909 and 0.50, 10,000 0.944 and 0.70. On the real filters 1,000
  was as good.
- **Every float mapping tried takes `rescore_vector`** on 8.19.26 and 9.5.7: `hnsw`, `flat`, and the `int8`, `int4` and `bbq`
  ones of each, four similarities, in a `nested` field, and `bfloat16` on 9.5.7; so do `byte` and `bit` fields. It fails
  where a request without it does (`index: false`). `bbq_disk`, from 9.4 the default under an Enterprise licence, was not
  run: READ in the same source, it goes the same way as the others. READ: the parameter came with 8.18, and the library
  takes 8.19 on. Elasticsearch 9.0 to 9.4 were not run; that they take it is INFERRED.

## The request built, on Elasticsearch

One number, six times `top_k` and at least 2,000, as `k` and as `num_candidates`, with `rescore_vector: {"oversample": 1.0}`, with a
filter and without. MEASURED 2026-12-23 (#721), 30 held-out queries for the share kept, 40 fresh query vectors for a time.

- **Why one number.** 8.19 to 9.2 turn a top-level `knn` into a query whose `k` is `num_candidates`, 9.3 and later into one with the
  request's `k` (READ in `KnnSearchBuilder.toQueryBuilder` at 8.19.0, 8.19.26, 9.0.0 to 9.4.0 and 9.5.7), and that `k` times `oversample`, at most
  10,000, is scored again. So the request tried first scored not 300 vectors on 8.19 but 3,000, and 10,000 with a filter. With
  both numbers equal and an `oversample` of 1.0 every version scores the same number.
- **2,000**, where the smallest numbers tried still left more misses at `top_k` 100 on 9.5.7.
  On 9.5.7, merged, `top_k` 100, a category and no filter: 500 0.955, 0.83 and 0.982, 0.85; 1,000 0.974, 0.87 and 0.991, 0.89; 1,500 0.985, 0.89 and
  0.996, 0.97; 2,000 0.985, 0.92 and 0.998, 0.99, and 0.89 at
  worst for the category in a second run. Every other real cell of both versions kept 0.90 or more. On 8.19.26 at 1,000,000 documents 1,000
  kept 0.90 to 0.95 at worst at `top_k` 100, and 2,000 0.94 to 0.98, in one run; another had 0.89 at 1,000.
- **Six times `top_k`** above it, which counts from a `top_k` of 334 on, because 8.19 to 9.2 scored that many again by themselves under a `bbq` mapping
  (twice `top_k` as `num_candidates`, times its default `oversample` of 3.0, READ), and no request on a default mapping may find less than before. A mapping's own `oversample`, larger or 0, is replaced. MEASURED at a `top_k` of 1,000 under a
  category, merged, 2.6.0's request, three times and six times `top_k`: 8.19.26 with `bbq_hnsw` 0.997, 0.98, 32 → 0.975, 0.90, 27 → 0.997, 0.98, 34; 9.5.7
  0.947, 0.82, 18 → 0.947, 0.82, 18 → 0.997, 0.98, 22; 8.19.26 with `int8_hnsw` 0.880, 0.81, 31 → 0.999, 0.99, 29 → 1.000, 1.00, 39. At 300, where the number is 2,000, no
  request lost anything on the mean.
- **What it costs** on 8.19.26, 1,000,000 documents, 32 segments, 8 GB with the page cache full at 3.5 GB, the request of 2.6.0 → this one, median ms:

  | `top_k` | no filter | a category | a filter that keeps 70% |
  |---|---|---|---|
  | 10 | 7 → 42 | 32 → 85 | 7 → 47 |
  | 100 | 24 → 86 | 43 → 90 | 22 → 72 |

  On 9.5.7 at 140,416 documents it added 2 to 4 ms, merged. 9.5.7 at 1,000,000 was not run in this form.
- **The query-level `knn`**, whose `k` is its own on every version, was tried beside it: 500 vectors scored again at a width of 1,000 took
  53 to 113 ms at `top_k` 100, where 1,000 in the form built took 37 to 51 and kept as many. It finds nothing in a `nested` field without the
  `nested` query around it, which an object field refuses, where the top-level form answers an index of either mapping. One request over an index of each fails on the plain object's shards
  in the top-level form too (MEASURED 2026-12-23 on 8.19.26 and 9.5.7), and `fetch` raises `PartialResultError`.
- **Every `oversample` tried**, 1.0, 3.0, 5.0, 10.0, 11.1 and 100.0, is taken by both versions in a query, and by `hnsw`, `int8_hnsw`, `int4_hnsw`, `flat`, `int8_flat`, `byte`
  and, on 9.5.7, `bfloat16` fields.
- **`candidates`** (#722) sets that one number, so it means the same on both engines: what each shard searches.
- **In a `nested` field**, three chunks a document, 46,757 documents, as indexed, a category asked by other abstracts, the request of
  2.6.0 → this one: 9.5.7 at `top_k` 10 0.861, 0.40, 5 → 1.000, 1.00, 8 and at 100 0.911, 0.66, 6 → 0.989, 0.95, 9; 8.19.26 0.927, 0.70, 6 → 1.000, 1.00, 12
  and 0.942, 0.70, 15 → 1.000, 0.99, 20. Every draw held `top_k` documents. A query text is fused with at most `top_k` hits, as before.

## At a million documents

1,000,000 documents of 768 dimensions, noisy copies of the abstracts, one shard, no filter, medians in ms.

- MEASURED on OpenSearch 3.10.0, `lucene`, 38 segments, the second of two passes: `top_k` 10 7.8 → 8.3, 100 7.4 → 8.7, where the
  mean kept rose from 0.974 to 0.995 and the worst from 0.76 to 0.92. With 20 requests at once 29 → 87 and 74 → 96, none
  failed; the machine ran other work at a load average of about 30, so these are upper bounds. OpenSearch 2.19 was not run at
  this size, nor a filtered request in memory.

## Fields mapped `on_disk`

`mode: on_disk` searches compressed vectors and scores the best again from the full ones on disk: `min(10,000, max(100, k ×
oversample))` of them per shard (READ in k-NN at 2.19.0, 2.19.7 and 3.10.0), so a wider `k` reads more. The factor is 5 on 2.19 up to
1,000 dimensions and 2 on 3.10 at 768 (READ). OpenSearch's documentation deprecates `mode` since 3.9 and says a `compression_level` of
`4x` or more is scored again too (READ 2026-12-22); that mapping was not run. The source does so from 3.9.0 on, and before it
at most at `32x` (READ at 2.19.7, 3.0.0, 3.6.0, 3.8.0, 3.9.0 and 3.10.0). MEASURED on the
abstracts, 4 GB containers, the second of two passes, 2.5.0 → the request built, recall on the mean and at worst, median ms:

| | `top_k` | no filter | a category asked by others | a random filter |
|---|---|---|---|---|
| 3.10.0 | 10 | 0.994, 0.80, 5 → 1.000, 1.00, 6 | 0.971, 0.50, 5 → 1.000, 1.00, 11 | 1.000, 1.00, 6 → 1.000, 1.00, 13 |
| | 100 | 0.907, 0.70, 11 → 0.998, 0.94, 12 | 0.836, 0.50, 13 → 1.000, 1.00, 18 | 0.927, 0.75, 14 → 1.000, 1.00, 20 |
| 2.19.7 | 10 | 0.975, 0.70, 21 → 1.000, 1.00, 140 | 0.868, 0.20, 90 → 1.000, 1.00, 151 | 0.972, 0.70, 88 → 1.000, 1.00, 286 |
| | 100 | 0.953, 0.67, 83 → 0.998, 0.95, 177 | 0.807, 0.30, 135 → 0.999, 0.98, 199 | 0.964, 0.71, 140 → 1.000, 1.00, 328 |

On 2.19.7 the 95th percentile at `top_k` 10 rose from 31 to 280 ms without a filter and from 124 ms to 2.1 s
under the random one. The rule stays one for both versions: a request knows neither the mode nor the version, and unlike
Elasticsearch's rounding, which is its default, `on_disk` is chosen in the mapping.

At 1,000,000 documents on 3.10.0, 26 segments, 8 GB of memory (heap 4 GB, the page cache full at 3.5 GB), 60 query vectors a cell, the
two requests in turn, the first of two passes:

| `top_k` | no filter | a category | a filter that keeps 70% |
|---|---|---|---|
| 10 | 0.987, 0.70, 21 → 1.000, 1.00, 70 | 0.883, 0.10, 117 → 1.000, 1.00, 795 | 0.990, 0.70, 29 → 1.000, 1.00, 577 |
| 100 | 0.924, 0.75, 46 → 0.997, 0.93, 91 | 0.797, 0.45, 269 → 1.000, 1.00, 680 | 0.920, 0.78, 54 → 1.000, 1.00, 586 |

The second pass took 3 to 9 times as long, in both requests; why was not established. The rule is kept all the same,
as it serves the default, a field in memory. The query's own `rescore` cannot help, as its smallest factor is 1.0 (READ in `RescoreContext`).

**Fewer neighbours, measured for #722** (2026-12-23, the same data; 30 queries for the share kept, exact answers from the
cluster; the filters are the largest category, a random 70%, and the 70% and 95% of the documents farthest from each query):

- No smaller number serves every mapping. In memory, 140,416 abstracts, merged, `top_k` 100, a `k` of 10,000 → 1,000: `faiss`
  under the random filter 1.000, 1.00 → 0.943, 0.65; `lucene` on 3.10.0 under the farthest 95% 0.999, 0.99 → 0.969, 0.89. Under
  `on_disk` at 1,000,000 documents 1,000 is about three times as fast as 10,000 under the random filter and keeps 0.999, 0.96.
- So the number is the app's to set where the field is not in memory, `VectorSearch(candidates=...)`, one number for every draw; the
  usage guide has its table. `None` keeps the rule above. Those runs had the server to itself, unlike the ones above,
  and all of them were faster: 307 ms for 577.
- `method_parameters.ef_search` is not sent. With a `k` of twice `top_k`, at least 50, and an `ef_search` of 1,000, it did not reach
  what a `k` of 1,000 keeps under the category in `faiss` or `on_disk`, the mappings it was run on (`top_k` 100: `faiss`, merged, 0.924 for 0.988; `on_disk` on 3.10.0
  0.945 for 0.998). Under the farthest 95% it helped `faiss` as indexed (`top_k` 10: 0.910, where a `k` of 300 keeps 0.357)
  and not merged (0.423 for 0.717). At 10,000 it took 80 to 350 ms on 2.19.7.
- Under the farthest 95% `on_disk` keeps less than a field in memory: 0.937 of the nearest 10 for 0.997, at a `k` of 10,000 over
  140,416 documents, as indexed; over 1,000,000 it was 0.410, where no field in memory was measured.

## Child vectors and fusion

- Child vectors in a `nested` field and the vector half of a fused search take the same request; the fusion still reads at most
  `top_k` of its hits. OpenSearch's was not measured on `nested` fields.

## What stays

- **`faiss` without a filter**, merged, the synthetic set: 3.10.0 kept 0.950, 0.880 and 0.685 of the true nearest 10, 100 and
  1,000 on the mean and 0.70, 0.81 and 0.64 at worst, 2.19.7 0.940, 0.878 and 0.683, and 0.60, 0.80 and 0.65, whatever `k` is;
  as indexed 0.978 or more on both. An `ef_search` of 10,000 on the query found 0.999 or more of each, in 170 to 262 ms for 9 to
  30, which is more than the library asks of every `faiss` request.
- The far set, merged, at `top_k` 10: at worst 0.80 on OpenSearch 2.19.
- **Elasticsearch**, a filter that leaves more than `max_exact_rows` documents, lying far from the query (below).

## A filter far from the query on Elasticsearch (#727)

MEASURED 2026-12-23. The abstracts, 30 queries, filters that keep the documents farthest from each query, merged, `top_k` 10, the
share on the mean and at worst:

| Documents that match | 9.5.7, the `knn` search | counted, each scored | 8.19.26, the `knn` search | counted, each scored |
|---|---|---|---|---|
| 1,404 (1%) | 1.000, 1.00 | the same | 1.000, 1.00 | the same |
| 7,021 (5%) | 0.560, 0.30 | 1.000, 1.00 | 0.907, 0.70 | 1.000, 1.00 |
| 14,042 (10%) | 0.357, 0.00 | 1.000, 1.00 | 0.810, 0.40 | 1.000, 1.00 |
| 98,291 (70%) | 0.230, 0.00 | 0.987, 0.90 | 0.683, 0.40 | 0.987, 0.90 |
| 133,395 (95%) | 0.513, 0.10 | 1.000, 1.00 | 0.917, 0.70 | 1.000, 1.00 |

This is another run, on indices built anew, than the one whose `knn` figures `docs/databases.md` and the PRD give for the farthest 70% and 95%, so those differ a little. The 0.987 is 4 queries in
which one document of 10 differed from the reference's, where the 10th and the 11th distances were within 5e-7 of each other.

- **Built: count, then score each document up to a bound.** At 1,404 documents the `knn` search, which asks for 2,000, already compares every one.
- **The bound is the table's `max_exact_rows`, 10,000 by default**, as on PostgreSQL. What a larger one costs depends on whether memory holds the
  full vectors, which the library cannot tell: 133,395 vectors took 58 ms on 8.19.26 and 36 ms on 9.5.7 in memory, counted and scored, and over an index of 1,000,000 in 8 GB, 500,000 took
  1.1 s alone and, 20 requests at once, 4.8 s at the median and 44 s at the 95th percentile, where the `knn` search took 0.5 and 4.9 s
  ([the table](../databases.md#elasticsearch-scores-many-neighbours-again-and-can-miss-the-nearest-under-a-far-filter)).
- **Not built: the nearest 2,000 or 10,000 without the filter, the filter applied after** (decision 039's probe). Where enough of them passed it was
  taken for the answer, and under an ordinary category it held 0.30 of the nearest 10 at worst on 8.19.26 (as indexed; 0.70 merged), and under the farthest 95% none on 9.5.7.
- **Not built: Elasticsearch 9.x's index settings** (`index.dense_vector.hnsw_filter_heuristic`, `index.dense_vector.hnsw_enable_early_termination`): the farthest 70% stayed at 0.23.
- **A cluster that refuses scripts** keeps the `knn` search, with one WARNING: a default that raised there would break tables that answer today.

## The designs weighed

- **The rows nearest without the filter, the filter applied after** (PostgreSQL's, decision 039): it answers a filter
  near the query as well, and needs a second search where it misses.
- **An exact score of every matching document** (`script_score`): right at every size, about 1 s at 750,000 to 1,000,000
  documents, and it fails on a cluster that refuses scripts. Built for Elasticsearch under a filter, up to a bound (above).
- **The same width with and without a filter:** on OpenSearch 10,000 without one costs 24 to 96 ms where 500 costs 7 to 33.
