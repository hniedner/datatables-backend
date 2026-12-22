# 032: A longer query text, and the full-text recipes it needs

This is the record of what issue #645 settled before its build: what a query text longer than the search box's 255
code points costs on each backend, and how the usage guide's full-text recipes must read the text so that its cost and
its matches hold. Nothing here is a requirement, a public name or a first sentence. A fact is MEASURED (2026-12-21, on
synthetic data), READ (from a source, with where) or INFERRED. The scripts were run by hand and are not kept in the
repository; the figures are copied from their output. Absolute times are rough: the machine was busy during the SQLite
run (one cell gave 0.56 s and then 1.4 s); the ratios hold.

## Setup

- SQLite 3.53.1 on CPython 3.14.7, SQLAlchemy 2.1; macOS on an Apple M4 Max. 1,000,000 rows of 8 words drawn by a
  Zipf law (s 0.77) from 5,000 pseudo-words (the most common in 26.1% of the rows), an external-content FTS5 table, the
  usage guide's recipe of decision 031, `LIMIT 100`, warm, p50 over 10 requests.
- PostgreSQL 18.7 (aarch64) with its default settings (`shared_buffers` 128 MB, `work_mem` 4 MB, `max_stack_depth` 2
  MB, two parallel workers) in a podman VM on the same machine, SQLAlchemy 2.1.10, psycopg 3.3.9, the text always
  bound. 1,000,000 rows of 20 words on average from 30,000 (the most common in 27% of the rows, the tenth in 3.4%), a
  stored `tsvector` with a GIN index, a b-tree on `n` (uniform 0 to 99), 622 MB. `SELECT id ... ORDER BY score DESC
  NULLS LAST, id LIMIT 100`, warm, p50 over 10 requests.

## SQLite FTS5

MEASURED, the recipe as decision 031 left it (each word quoted, joined by `OR`), a text of real-looking words (10%
common, 50% rare, 40% in no row):

| Characters | Words | Matches | p50 |
|---|---|---|---|
| 255 | 27 | 167,381 | 114 ms |
| 1,000 | 110 | 359,925 | 522 ms |
| 2,000 | 221 | 656,483 | 1.75 s |
| 4,000 | 447 | 819,254 | 5.2 s |
| 8,000 | 881 | 887,707 | 23.3 s |

- The time grows with the matches times the words, and a repeated word counts each time: the same 690,057 matches took
  373 ms with 16 words and 5.6 s with 256; the most common word repeated 36 times (255 characters) took 0.56 to 1.4 s,
  143 times (1,000 characters) 4.1 to 10.9 s.
- Nothing raised at any length, also at 4,096 words: FTS5's `OR` is flat (INFERRED from the depth limit never met).
- So the recipe reads the first 255 characters only (`substr`): a longer text then costs what 255 characters cost.

## PostgreSQL

MEASURED:

- The guide's recipe before this release (`websearch_to_tsquery`, every word asked for) matched no row for a sentence of
  254, 996 or 2,000 characters (0.8, 4.4 and 9.2 ms): with a sentence beside a query vector the fusion ranked by the
  vector alone. READ: `websearch_to_tsquery` and `plainto_tsquery` join the words with `&`
  (https://www.postgresql.org/docs/current/textsearch-controls.html).
- Any word, `replace(plainto_tsquery(t)::text, ' & ', ' | ')::tsquery` with `ts_rank_cd`: 255 characters 444 ms
  (97,000 matches), 1,000 characters 25.4 s, 2,000 characters 72 s unfiltered; 54 ms, 2.7 s and 7.8 s under `n < 3`.
- Three costs, each measured apart:
  - A statement psycopg prepares (from its fifth execution) took up to 50 times its EXPLAIN ANALYZE time through the
    driver (4.2 s against 80 ms). INFERRED from the functions' volatility (IMMUTABLE, READ in `pg_proc`) and the plans:
    a custom plan computes the query once, a generic plan keeps the parameter and builds the query for every row. In a
    scalar subquery the query is built once: the driver's time is then the EXPLAIN time. It costs the parallel plan
    (255 characters unfiltered with `ts_rank_cd`: 447 against 978 ms).
  - A repeated word: building the query from `strip(to_tsvector(t))` keeps each word once; one word repeated in 1,000
    characters took 147 ms against 11.2 s.
  - The ranking: matching alone costs 70 to 1,000 ms (a count); `ts_rank` costs a quarter of `ts_rank_cd` (4.7 against
    18.8 s for 1,000 characters).
- Nothing raised on the texts of decision 031's list, on three of quotes and backslashes, and on 1,000 characters of
  words; a text of stop words only, an empty one and one of punctuation give an empty query, with a NOTICE, that
  matches no row. 2,000 words (3,997 query nodes) raised no `stack depth limit exceeded`, but took 29 s under `n < 3`
  and 177 s unfiltered; 5,000 words were not run.
- The recipe the guide gives (any word, each once, from the first 255 characters, `ts_rank`, the query in a scalar
  subquery), with psycopg preparing as it does:

| Text | Unfiltered | Under `n < 3` |
|---|---|---|
| 255 characters | 259 ms (97,000 matches) | 31 ms |
| 1,000 characters | 348 ms (139,000 matches) | 45 ms |
| 2,000 characters | 619 ms | 86 ms |
| one word repeated, 1,000 characters | 102 ms | 18 ms |

- INFERRED, not measured: asyncpg prepares every statement, so it meets the generic plan too.

## OpenSearch and Elasticsearch

READ, not measured:

- `match` analyses the text and joins its tokens in a `bool` query, `OR` by default
  (https://docs.opensearch.org/latest/query-dsl/full-text/match/).
- `indices.query.bool.max_clause_count` is 1,024 by default on OpenSearch 2.x and 3.x (dynamic since 2.16), counted
  as fields times terms, and answered `too_many_clauses`; Elasticsearch 8 computes its limit from the heap and the
  search threads, at least 1,024 (its 8.19 search settings). Decision 005 measured one `bool` of 1,025 `should`
  clauses refused on OpenSearch.
- INFERRED: the standard analyzer gives at most one token per code point (each CJK ideograph is one), so a `match` on
  one field of 1,000 code points cannot pass 1,024 clauses; a `multi_match` over several fields multiplies them, which
  the app's query decides.

## The library

READ: a query text never enters the plan and takes no part of PRD-C17's budget; on SQL it is one bound parameter; no
log line holds it. Its message was the search box's, which names 255.

## What the build takes from this

1. **One bound of 1,000 code points** for a query text, the same on every backend and no table option: it meets the
   app that asked for 1,000, the engines' default clause limit holds for a one-field `match`, and an option would let
   an app choose a cost of seconds or `too_many_clauses`. The code stays `value_too_long`; the message is its own.
2. **The recipes read the first 255 characters of the trimmed text by words** (trimmed first, so a text that starts
   with spaces still has its words); the vector reads the whole text. On PostgreSQL the recipe
   asks for any word, each once, ranks by `ts_rank`, and builds the query in a scalar subquery; on SQLite it cuts the
   text before it quotes the words. The guide says why for each, since a simpler form costs 50 times as much or
   matches nothing.
3. **The guide's AND recipe is corrected as a documentation fix**, and the release notes say so: a sentence beside a
   query vector matched no row by its words. `DjangoTable`'s recipe, `SearchQuery(search_type='websearch')`, asked for
   every word too (INFERRED from the same function); it now joins one `SearchQuery` per word, each once, from the
   first 255 characters of the trimmed text, each with its configuration: `plainto_tsquery` without one reads the
   session's and is STABLE, which PostgreSQL computes for every row, where the form with one is IMMUTABLE and is
   computed once (INFERRED from the functions' volatility, not measured on Django).
