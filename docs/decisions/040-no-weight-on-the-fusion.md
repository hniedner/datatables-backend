# 040: No weight on the fusion of a text and a vector ranking

This is the record of issue #650: whether the two halves of a fused search (PRD-F50, Reciprocal Rank Fusion, k 60) need
a weight each. Nothing here is a requirement, a public name or a first sentence. A fact is MEASURED (2026-12-22), READ
or INFERRED. The scripts were run by hand and are not kept in the repository; the figures are copied from their output.

## Setup

- Four BEIR sets with judged relevance: SciFact (5,183 documents, 300 queries), NFCorpus (3,633 and 323), FiQA (57,638
  and 648) and, chosen because the words do well there, Touché-2020 (382,545 and 49).
- The vector half: exact cosine over precomputed embeddings of Cohere's embed-english-v3.0. The text half: SQLite FTS5
  with the usage guide's recipe (any word, `bm25`), with its default tokenizer and with `porter` stemming. Each half
  gives its best 100.
- The fusion was computed outside the library, and the library on SQLite with sqlite-vec gave the same 100 rows in the
  same order for every query of SciFact and NFCorpus, 30 of FiQA and 10 of Touché.
- A weight `w` for the vector half and `1 - w` for the text half, `w / (60 + place)`, from 0.1 to 0.9. The weight is
  chosen on four fifths of the queries and scored on the last fifth, five times over. Intervals are a paired bootstrap,
  95%.

## Measured

nDCG@10, the default tokenizer first and `porter` second:

| | SciFact | NFCorpus | FiQA | Touché |
|---|---|---|---|---|
| the text alone | 0.657, 0.686 | 0.304, 0.317 | 0.233, 0.245 | 0.359, 0.325 |
| the vector alone | 0.718 | 0.387 | 0.421 | 0.327 |
| fused, equal weights | 0.714, 0.731 | 0.369, 0.375 | 0.352, 0.362 | 0.375, 0.360 |
| fused, the chosen weight | 0.723, 0.724 | 0.387, 0.387 | 0.418, 0.417 | 0.390, 0.364 |
| chosen less equal | +0.009 [-0.009, +0.028], -0.007 [-0.020, +0.006] | +0.019 [+0.008, +0.030], +0.012 [+0.001, +0.023] | +0.066 [+0.052, +0.081], +0.055 [+0.042, +0.068] | +0.015 [-0.003, +0.033], +0.004 [-0.008, +0.017] |

- Where the vector is the better half (the first three sets), the chosen weight is 0.9 for the vector in five of the six
  cases (0.4 in most folds of SciFact with `porter`), at which every row of the vector half ranks above every row that
  only the text half found, and the result lies within noise of the vector alone in all six.
- Where the words do as well or better (Touché), the chosen weight is 0.3 and 0.4. It beats each half alone, and equal
  weights only within noise.
- Fused at equal weights less the vector alone: within noise on SciFact, -0.019 [-0.033, -0.005] on NFCorpus and -0.070
  [-0.088, -0.051] on FiQA with the default tokenizer, and +0.048 [+0.018, +0.080] on Touché.
- Recall@100 of the fusion and of the vector alone: 0.976 and 0.963, 0.350 and 0.351, 0.718 and 0.736, and on Touché
  0.593 and 0.516.
- No weight serves all four: Touché's 0.3 loses 0.037 on FiQA against equal weights, and FiQA's 0.9 loses 0.022 on
  Touché (within noise).
- Touché has 49 queries, and only 32% to 43% of a ranking's first 10 rows there are judged, so its figures are the
  weakest.
- A weight toward the text costs: 0.1 for the vector on FiQA loses 0.081 against equal weights.
- k 10 instead of 60 at equal weights gains 0.004 to 0.034 nDCG@10 and changes no recall@100.

## Decision

1. **No weight.** Where a weight helps beyond noise on these sets it does so by silencing the text half, which an app
   does today by passing no `query_text`. A setting would add a public name, and a wrong value costs more than the right
   one gains.
2. **The usage guide says when a text beside the vector helps and when it may not**, as what these sets showed.
3. **k stays 60.** Another value would reorder every fused answer for a small gain.
4. Weights on min-max normalised scores, the issue's other form, were not measured: on three of the four sets the
   best weight already ranks as the vector alone, and the scores of a half are bounds of that half, not of the other.

Not covered: other embedding models; other languages; texts of codes, names and identifiers; rows without a vector.
