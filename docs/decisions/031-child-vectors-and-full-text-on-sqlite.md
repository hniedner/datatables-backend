# 031: Child vectors and the full-text fusion on SQLite

This is the record of what issue #642 settled before its build: where FTS5's `bm25()` may stand in the text half of a
query text (PRD-F50), what text FTS5 refuses and a query form that refuses none, what a SQLite without FTS5 does, and
what the child shape of decision 030 (point 7) costs. Nothing here is a requirement, a public name or a first sentence.
A fact is MEASURED (2026-12-21, on synthetic data), READ (from a source, with where) or INFERRED, and the terms are
decision 030's. The scripts were run by hand and are not kept in the repository; the figures are copied from their
output.

## Setup

- CPython 3.14.7 with SQLite 3.53.1 (`sqlite_compileoption_used('ENABLE_FTS5')` is 1), SQLAlchemy 2.1.10,
  sqlite-vec 0.1.9, macOS on an Apple M4 Max with 128 GB. Linux: NOT RUN; CI's legs run the tests.
- The FTS5 table is an external-content table over an ordinary one:
  `CREATE VIRTUAL TABLE docs_fts USING fts5(title, content='docs', content_rowid='id')`, filled by
  `INSERT INTO docs_fts(docs_fts) VALUES('rebuild')`.

## Where `bm25()` may stand

- MEASURED: the text half's statement is `SELECT key FROM <the table's rows> WHERE <filters> AND <match> ORDER BY score
  DESC NULLS LAST, key LIMIT top_k`, built from the app's pair. When the match condition carries the join,
  `and_(docs_fts.c.rowid == docs.c.id, docs_fts.c.docs_fts.match(text))`, SQLAlchemy adds the FTS5 table to that
  statement's FROM through the condition (`FROM docs, docs_fts WHERE ... docs_fts.rowid = docs.id AND
  docs_fts.docs_fts MATCH ?`), and the score `-bm25(docs_fts.docs_fts)` ranks the matches. `docs_fts.docs_fts` is the
  hidden column FTS5 names after the table; both the MATCH and `bm25()` take it qualified. The table's source stays the
  ordinary table, so the draw, the page and the counts never read the FTS5 table, and the library changes nothing for
  it.
- MEASURED: `bm25()` in a statement that has no MATCH on its FTS5 table returns 0, with no error, so a recipe that
  forgot the MATCH would rank every row equally and silently.
- MEASURED on 5 rows: the other form, a match `docs.id IN (SELECT rowid FROM docs_fts WHERE docs_fts MATCH ?)` and a
  score as a correlated subquery, ranks the matches too. INFERRED from its form: it runs the MATCH again for each
  match, through the subquery. Not timed; the join is the recipe.
- MEASURED: the plan reads the FTS5 index first (`SCAN docs_fts VIRTUAL TABLE INDEX 0:M1`), each match's row by its
  key (`SEARCH docs USING INTEGER PRIMARY KEY`), and sorts the matches (`USE TEMP B-TREE FOR ORDER BY`). The join on
  `rowid` holds where `content_rowid` is the table's INTEGER PRIMARY KEY; a table keyed otherwise has FTS5 follow its
  `rowid` (INFERRED from FTS5's documentation of `content_rowid`, https://www.sqlite.org/fts5.html).

## The text half's time

MEASURED at 1,000,000 rows of eight words drawn from 5,000, one word in 25.7% of them and one in 0.3%, an index on
`n`, warm, `LIMIT 100`, 10 requests, p50 in ms:

| Filter | `rare` | `common` | `common rare` |
|---|---|---|---|
| none | 3.6 (3,092 matches) | 104 (257,565) | 108 (259,850) |
| `n < 30` | 2.7 (924) | 67 (77,386) | 69 (78,077) |
| `n < 3` | 2.0 (93) | 41 (7,743) | 43 (7,815) |

The time grows with the words' matches, as FTS5 yields every match before the filters and the sort; a filter
shortens the sort, not the read. Decision 029 measured 136 ms on PostgreSQL where a word matched 257,000 of 1,000,000
rows.

## Text that FTS5 refuses

MEASURED: a MATCH given the user's text as it is raises an `OperationalError` for `"` (`unterminated string`),
`apple AND`, `AND`, `(apple`, `NEAR(a b`, `+`, `!!!`, `it's`, `a.b` (`fts5: syntax error near ...`), `nosuch:apple`
(`no such column: nosuch`) and `-apple` (`no such column: apple`), and reads `title:apple` as a column filter and
`apple*` as a prefix. FTS5 has no function that reads any text as words, as PostgreSQL's `websearch_to_tsquery` does.

The recipe quotes each word and joins the words with `OR`, in SQL, since `SQLTable` calls the callable once with a
bind parameter in place of the text (PRD-F50): line breaks become spaces, the text is trimmed, each `"` is doubled,
and each space becomes `" OR "`:

```
'"' || replace(replace(trim(replace(replace(:text, char(10), ' '), char(13), ' ')), '"', '""'), ' ', '" OR "') || '"'
```

MEASURED: it raised on none of 30 texts: the eleven above, `title:apple`, `apple*`, `x^y`, `OR`, `NOT apple`,
`pie AND more`, `cherry "pie"`, a no-break space and an ideographic space between words, `Ünïcödé`, a line feed and a
carriage return with a line feed between words, a text that starts or ends with a line feed or spaces, two spaces
between words (which give the empty phrase `""`, which FTS5 takes and which matches nothing), 128 one-letter words in
255 characters, the same with two spaces each, and 2,000 words: FTS5 flattens an `OR` list, so its depth limit does
not grow with the words. A space other than ASCII's (a no-break space) stays inside a quoted phrase, which then asks
for its words side by side.

## A SQLite without FTS5

INFERRED: SQLite answers a virtual table of a module it does not have with `no such module: <name>` (MEASURED for a
made-up module, `fts9`), so a SQLite built without FTS5 cannot create the FTS5 table, and one that opens a database
holding it fails the first statement that reads it so. No SQLite without FTS5 was at hand. `check_vector_search` checks
the vector declaration only, on every database, and the full-text pair is the app's SQL, so the check reports nothing
of it; `docs/databases.md` names the error and `sqlite_compileoption_used('ENABLE_FTS5')`.

## The child shape

Setup, MEASURED: `parent(id INTEGER PRIMARY KEY, category TEXT, n INTEGER)` with an index on `n` (uniform 0 to 99,
so `n < 3` leaves 3% of the parents and `n < 30` 30%), `child(id INTEGER PRIMARY KEY, parent_id INTEGER NOT NULL,
embedding BLOB)`, 1 to 5 child rows per parent (mean 3) inserted together, so a parent's child rows sit side by side.
768 float32 values per vector, standard normal; 10% of the child rows NULL at random, every child row of 1% of the
parents NULL, and the zero vector in every child row of 30 parents and in 50 more child rows. At 1,000,000 child rows:
891,530 with a vector, 333,333 parents, 3.67 GB. Cosine, `LIMIT 10`, warm (one connection, one request per cell
first), p50 in ms over 20 to 30 requests with a random query vector each (10 for the library's statement).

Two forms of the draw, with and without an index on `child(parent_id)` (SQLAlchemy creates none for a `ForeignKey`):

- *Grouped*, decision 030's: `SELECT parent.id AS k, min(vec_distance_cosine(child.embedding, ?)) AS d FROM parent
  JOIN child ON child.parent_id = parent.id WHERE <filters> AND child.embedding IS NOT NULL GROUP BY parent.id ORDER
  BY d NULLS LAST, k LIMIT 10`.
- *Distance first*, the build's: the same join and filters in a subquery that selects `k` and `d` and ends in
  `LIMIT -1`, which keeps SQLite from flattening it into the grouping, and `SELECT k, min(d) AS d ... GROUP BY k` over
  it.

| Child rows | Filter | Grouped, no index | Grouped, index | Distance first, no index | Distance first, index |
|---|---|---|---|---|---|
| 100,000 | 3% | 61 | 5.0 | | |
| 100,000 | 30% | 184 | 42 | | |
| 100,000 | all | 521 | 126 | 130 | |
| 1,000,000 | 3% | 694 | 54 | 574 | 52 |
| 1,000,000 | 30% | 2,226 | 427 | 796 | 537 |
| 1,000,000 | all | 5,206 | 1,247 | 1,300 | 1,849 |

- The distance-first figures at 1,000,000 are whole requests of `SQLTable.fetch_sync` with the library's statement
  (the draw, the page and the total), after `ANALYZE`; the others time the draw alone, without `ANALYZE`. The same
  form as a `MATERIALIZED` CTE, timed by the draw alone, took 548 / 807 / 1,325 ms without the index and 57 / 615 /
  1,677 ms with it.
- Plans: grouped without the index scans `child`, finds each parent by its key and sorts for the GROUP BY; with the
  index it scans `parent` and finds the child rows by the index, with no sort for the GROUP BY. Distance first scans
  `child` without the index (a Bloom filter on `parent` under a filter) and walks `parent_n` with it; both sort for the
  GROUP BY and the ORDER BY.
- The own column of decision 030 over the same 891,530 vectors took 1,130 to 1,171 ms: 1.27 to 1.31 µs a vector. The
  grouped form with the index adds about 0.1 µs a child row; without it, 4.5 µs, at every filter, since it scans every
  child row. INFERRED from the plan and the times: the GROUP BY's sort carries each 3 KB vector, and the distance is
  computed after it. Computed first, the sort carries a key and a number.
- Cold at 1,000,000 child rows (decision 030's method, 5 requests per cell, p50, the draw alone), 30% / all, in ms:
  grouped 3,969 / 7,614 without the index and 8,961 / 3,684 with it; distance first (`MATERIALIZED`) 2,406 / 2,887
  without and 15,237 / 3,230 with it. INFERRED: with the index, a filter that leaves 30% reads the child rows in the
  parents' order from a cold disk, as the own column does through the index on `n` (22.8 s in decision 030).
- Correctness, MEASURED at 100,000 (both index states) and 1,000,000 (with the index), against NumPy in float64: the
  same keys, the first ten in the same order, distances within 2.4e-7. `min()` leaves a NULL distance out, so a
  parent with a zero vector and another child row takes the other's distance; a parent whose child rows have only
  NULL distances comes back with NULL, sorted last, and exactly those do; a parent whose child rows are all NULL does
  not come back. Without `child.embedding IS NOT NULL` every filter raises (`Input must have type BLOB ... found
  NULL`).
- Not measured: Linux, child rows scattered rather than side by side, the distance-first form cold through the
  library's subquery (the `MATERIALIZED` CTE has the same plan, so its figures are INFERRED to hold).

## A text ranking over a child table (#643)

Issue #643 ranks a row by its best-matching row of a child table of texts (`child_text=ChildText(...)`), the text half
grouped by the row. MEASURED 2026-12-21 on the setup above, 1,000,000 child rows (`chunks(id INTEGER PRIMARY KEY,
doc_id, body)`, eight words from 5,000 each, one word in 10% of them and one in 0.1%) of 333,333 rows (`docs`, an
index on `n`), an FTS5 table over the chunks, `LIMIT 100`, warm, p50 over 5 requests:

- `max(-bm25(chunks_fts))` with `GROUP BY` raises `unable to use function bm25 in the requested context`, and so does
  the same `max()` in a correlated subquery for each row: the two forms #643 named to compare.
- What works computes the score first, `SELECT k, -bm25(chunks_fts) AS s FROM docs JOIN chunks ... JOIN chunks_fts
  ... WHERE <filters> AND chunks_fts MATCH ?` in a subquery that ends in `LIMIT -1`, and groups after it: `SELECT k
  FROM (...) GROUP BY k ORDER BY max(s) DESC NULLS LAST, k LIMIT 100`. Without the `LIMIT -1`, SQLite flattens the
  subquery into the grouping and raises the same error, so on SQLite the barrier is a matter of correctness.
- Time: 77 ms where the word is in 10% of the chunks, 46 ms when a filter leaves 30% of the rows and 32 ms at 3%; 2.1
  ms for the word in 0.1%. The plan reads the FTS5 index first, then each chunk and its row by their keys.
- PostgreSQL takes the same shape without the barrier: it needs none, and a negative `LIMIT` is refused there
  (INFERRED, not run here); CI's pgvector leg runs the form.

## What the build takes from this

1. **The library changes nothing for FTS5.** The callable's condition joins the FTS5 table to the rows, and the usage
   guide gives the recipe; a text passed to MATCH as it is raises the database's error, as `to_tsquery` does on
   PostgreSQL.
2. **Both halves read the key alike.** On SQLite the draw reads the key as the driver reads it, so that the page can
   bind the keys as one JSON array (decision 030, point 10); the text half reads it by the same rule, on every
   database, so a key the two halves find is one row of the fusion, whatever its type (a `Uuid` key reads as a
   `uuid.UUID` through its type and as a text from the driver).
3. **Child vectors are exact at every size on SQLite**, as the table's own column is (decision 030, point 1): one
   statement, no count, `max_exact_rows` without effect, and so no capped draw and no WARNING. The statement computes
   the distances first and groups them after, which needs no index: without one it costs a quarter of the grouped
   form's time unfiltered and a third at 30% (at 3%, 574 ms against 694), and with one up to 1.5 times as much
   warm. Nothing asks the app for an index; the usage guide
   names one on the child's key as a speed-up for a filter that leaves few rows (52 ms against 574 at 3% of 1,000,000
   child rows).
4. **The cost is a stated limit**, as decision 030's point 8: a request reads every child row with a vector that the
   filters' rows have: unfiltered at 1,000,000 child rows, 1.3 s warm without the index and 1.8 s with it, and from a
   cold disk about 3 s, but up to about 15 s when a filter leaves 30% and SQLite follows the index on the child's key.
5. **The check** counts the malformed vectors of the child table under child vectors, and checks nothing of the text
   half.
6. **A text over a child table is scored first and grouped after** (#643), behind `LIMIT -1` on SQLite, where FTS5
   refuses `bm25()` inside an aggregate.
