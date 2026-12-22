# 034: Search by meaning on DuckDB

This is the record of what issue #648 settled before its build: which DuckDB column a vector may be stored in, how
the query vector is bound, the form of the exact draw and of the grouping of child rows, what a row without a distance
does, the oldest DuckDB that runs it, and how DuckDB's own full-text index fits a query text. Nothing here is a
requirement, a public name or a first sentence. A fact is MEASURED (2026-12-21, on synthetic data), READ (from a
source, with where) or INFERRED. The scripts were run by hand and are not kept in the repository; the figures are
copied from their output.

## Setup

- DuckDB 2.0.1 with duckdb-engine 0.17.0 and SQLAlchemy 2.1.10 on CPython 3.14, macOS on an Apple M4 Max with 128 GB;
  for the version facts, DuckDB 1.0.0, 1.1.0, 1.1.3, 1.2.2, 1.3.2, 1.4.5, 1.5.6 and 2.0.0 in a scratch environment.
  Linux: NOT RUN; CI's `tests` job on 3.14 runs the tests.
- The timed tables hold 100,000 and 1,000,000 rows of 768 random FLOAT values in a `FLOAT[768]` column, and an
  integer `tenant` of 50 values; child vectors use the 1,000,000 rows as chunks of 100,000 parents. Each figure is the
  first run (cold) and the median of three more (warm), top 100.

## The column and the bound vector

- MEASURED: `array_cosine_distance`, `array_distance` and `array_negative_inner_product` take two fixed-size arrays of
  one length. A query vector bound as a Python list arrives as `DOUBLE[]`, which they refuse (`No function matches the
  given name and argument types 'array_cosine_distance(FLOAT[3], DOUBLE[])'`), so it is cast to `FLOAT[dimensions]`.
- MEASURED: a list column (`FLOAT[]`, `DOUBLE[]`) is refused by the same functions and accepted once cast to
  `FLOAT[dimensions]`; a `DOUBLE[n]` column takes a `FLOAT[n]` query vector. Casting the column to `FLOAT[dimensions]`
  whatever its type serves all four: 82 ms warm with the cast against 85 ms without it at 1,000,000 rows, within the
  noise. The `list_*` functions over a list column raise on a NULL row. So every column type runs without a change of
  schema, and the declared SQLAlchemy type is never read (`ARRAY(Float)` compiles to `FLOAT[]`, not a fixed size).
- MEASURED: the distance is computed in FLOAT, as PRD-F49 bounds a query vector to float32. In DOUBLE it costs 111 ms
  against 85 ms warm on a `FLOAT[768]` column at 1,000,000 rows, 30% more, for the common column, to serve a `DOUBLE`
  column holding a number beyond FLOAT's range, which no embedding model writes. Such a number fails the cast, so it is
  a data mistake that fails the request, and the check counts it (below).
- MEASURED: `array_negative_inner_product` is the inner product negated, as pgvector's `<#>`; all three distances run.

## The draw

- MEASURED: a zero vector under cosine and a vector with a NaN element have a NaN distance on DuckDB 2.0 (and NaN under
  `l2` and the inner product), a NULL vector a NULL one. DuckDB sorts NaN after every number and before NULL
  (`ORDER BY d NULLS LAST`), so the draw `ORDER BY d NULLS LAST, k LIMIT top_k` takes the usable rows first, and the
  reader drops NaN and NULL, as on SQLite (decision 030, point 2): dropping them never shortens a draw that had usable
  rows left.
- MEASURED at 1,000,000 rows, warm: that draw 85 ms (96 ms cold); PostgreSQL's form, a `MATERIALIZED` CTE filtered by
  `d < 'NaN'`, 530 ms; the filter `d < 'NaN'` in a plain subquery 220 ms, the distance computed twice. At 100,000 rows
  the draw is 63 ms; under a filter that keeps one tenant of 50, 5 ms.
- MEASURED: `max_exact_rows` would change nothing, as no index is used: DuckDB's `vss` extension is experimental, and
  its own page advises against production use (READ, https://duckdb.org/docs/stable/core_extensions/vss). Every answer
  is exact, as on SQLite.

## Child vectors

- MEASURED: the child rows' distances grouped by `min()` per parent find a number before NaN (NaN is above every
  number) and leave NULL out, so a parent whose child rows have no number is NaN or NULL and dropped when read. DuckDB
  refuses SQLite's `LIMIT -1` barrier (`LIMIT/OFFSET cannot be negative`) and needs none: a plain subquery grouped
  takes 89 ms warm at 1,000,000 child rows of 100,000 parents, the distance computed first 87 ms, and under a tenant
  23 ms.

## The keys of the page

- MEASURED: `key = ANY(CAST(:keys AS INTEGER[]))` with the keys bound as one list runs, as on PostgreSQL, so a page of
  up to 1,000 keys is one statement whose text does not depend on their number; the same form serves a query text
  alone on DuckDB.

## A stored value that is no vector

- MEASURED: a NULL element fails the distance (`array_cosine_distance: left argument can not contain NULL values`), a
  list of another length fails the cast, and a DOUBLE beyond FLOAT's range fails the cast (`Type DOUBLE with value
  1e+308 can't be cast because the value is out of range for the destination type FLOAT`), each only where the
  request's filters keep the row. The library leaves the error to DuckDB, unwrapped, as SQLite's (decision 030,
  point 3).
- MEASURED: `list_count(TRY_CAST(col AS FLOAT[]))` counts the elements that are neither NULL nor beyond FLOAT's range
  (`TRY_CAST` makes such an element NULL, on 2.0.0 and 2.0.1), and `len(col)` counts every element, so `col IS NOT NULL
  AND (len(col) <> dimensions OR list_count(TRY_CAST(col AS FLOAT[])) <> dimensions)` finds each such value once, an
  array or a list alike, a list too long by as many NULL elements as it has extra included (the review of #687 found
  that `list_count` alone passes `[1, NULL, 0, 2]` for 3 dimensions); an infinite element casts and is a distance of
  infinity, no data mistake. The check reads the column's type first, as `typeof(any_value(col))` over the table, which
  answers on an empty table and lets DuckDB resolve the names as a request does (another case, a temp table, an
  attached database; a lookup in `information_schema` by the exact names found none of these), so a column of another
  type (`VARCHAR`, `INTEGER[3]`, `FLOAT[4]`) is named before any value is counted.

## The oldest DuckDB

- MEASURED: DuckDB 1.0.0 has `array_distance` but neither `array_cosine_distance` nor `array_negative_inner_product`
  (`Catalog Error: Scalar Function with name array_cosine_distance does not exist!`); 1.1.0 has all three. That is the
  `duckdb` dependency group's own floor.
- MEASURED: before 2.0.0, `array_cosine_distance` gives 2.0 for a zero vector and for a vector with a NaN element
  (1.1.0 to 1.5.6), so under cosine such a row ranks as the farthest instead of being left out; `l2` and the inner
  product give NaN on every release. Telling that 2.0 from two opposite vectors' needs a norm per row, and reading the
  release needs a statement per request, which no other database pays; so it is a stated limit
  (`docs/databases.md`), and 2.0, the current release and CI's, is right.

## The full-text index

- MEASURED: the `fts` extension's `fts_main_<table>.match_bm25(key, text)` runs in every statement a query text
  builds: the text half beside a filter with the text bound twice, inside the drawn keys (`= ANY`), a text alone, and
  a child table's texts grouped by `max(score)` over a subquery and directly; through `fetch_sync` for a text alone
  and over child texts. None of ten awkward texts raised (a quote, a double quote, `&`, an empty text, spaces, a stop
  word, a line feed, `a OR b`, `*`, an open parenthesis), and a text of 1,000 characters ran.
- MEASURED: the index is a copy taken when `PRAGMA create_fts_index` runs: a row inserted afterwards is not found
  until it is built again with `overwrite=1`. The match condition is `score IS NOT NULL`. No recipe goes in the usage
  guide: the app's callable decides, and `docs/databases.md` gives the expression.
