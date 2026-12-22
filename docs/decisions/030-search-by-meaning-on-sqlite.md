# 030: Search by meaning on SQLite, the spike

This is the record of the spike of issue #639: how an exact search by meaning runs on SQLite through the `sqlite-vec`
extension, and what the build (#640) takes from it. Nothing here is a requirement, a public name or a first sentence.
A fact is MEASURED (2026-12-21, on synthetic data), READ (from a source, with where) or INFERRED. The scripts were run
by hand and are not kept in the repository; the figures are copied from their output.

Terms, as decision 029 (the spike on PostgreSQL with pgvector, the reference here) uses them: a *draw* is the one
nearest-rows statement of a request, which returns the best `top_k` keys (the table's unique key) and their distances
under the request's filters; the page shown is then read by those keys. The *child shape* ranks a row of a parent
table by its nearest vector in a child table, several vectors per parent. `max_exact_rows` is the table's option that
decides on PostgreSQL up to how many rows the draw is exact; above it an index answers. `ranked` is the request's list
of keys from outside (decision 028), at most 256.

## Setup

- sqlite-vec 0.1.9 (`vec_version()` v0.1.9), SQLAlchemy 2.1.10 (the loading also on 2.0.59), aiosqlite 0.22.1.
  CPython 3.12.16, 3.13.18 and 3.15.3 as uv installs them (SQLite 3.55.0) and 3.14.7 (SQLite 3.53.1).
- macOS on an Apple M4 Max with 128 GB. Linux and CI's runners: NOT RUN.
- Tables: `id INTEGER PRIMARY KEY, category TEXT, n INTEGER, embedding BLOB`, with an index on `n`; the embedding a BLOB
  of float32 values. A child shape: 300 parents with 1 to 5 child rows each (about 900), of their own BLOBs.

## The statement

- MEASURED: one statement through SQLAlchemy Core on pysqlite ranks an ordinary table's BLOB column under the
  request's filters: `SELECT t.id, vec_distance_cosine(t.embedding, ?) AS distance FROM t WHERE t.category = ? AND
  t.n < ? ORDER BY distance, t.id LIMIT ? OFFSET ?` (the measuring script paged with `OFFSET`; the build draws
  `LIMIT top_k` once and reads the page by its keys, point 10). Its rows and their order matched a NumPy computation
  of the same distances, within 3.7e-7, for cosine and for L2. Two equal vectors came back in key order.
- MEASURED, for correctness only (about 900 child rows, none NULL, no timing): the child shape is one statement too,
  and it matched NumPy within 4.6e-7: `SELECT child.parent_id, min(vec_distance_cosine(child.embedding, ?)) AS
  distance FROM child JOIN parent ON parent.id = child.parent_id WHERE <filters on parent> GROUP BY child.parent_id
  ORDER BY distance, child.parent_id LIMIT ?`.
- READ (`sqlite-vec.c` of 0.1.9): the distance is computed in float32, as pgvector computes it, and returned as a
  double.
- MEASURED: a JSON text `'[0.1, ...]'` and a float32 BLOB give the same distance (4 dimensions, L2). A query vector can
  be bound as Python `bytes` (`struct.pack` of `f` values). A float64 `bytes` is read as twice the dimensions and
  refused as a dimension mismatch; a Python list cannot be bound.
- Not measured: the second statement, which reads the page by the draw's keys.

## Distances

- MEASURED: the extension registers `vec_distance_cosine`, `vec_distance_l2`, `vec_distance_l1` and
  `vec_distance_hamming`, and no inner product. The `vec0` table's metrics are L2, cosine and L1 (READ, the source).
- MEASURED: cosine is 1 − cos (orthogonal 1.0, opposite 2.0), as pgvector's `<=>`. L2 is the distance, not its square
  (`[0,0]` to `[3,4]` is 5.0), as pgvector's `<->`.

## Values that are no vector

MEASURED, each as an `sqlite3.OperationalError` that SQLAlchemy wraps:

| Stored or bound value | Answer |
|---|---|
| A BLOB of another number of dimensions | `Vector dimension mistmatch. First vector has 3 dimensions, while the second has 4 dimensions.` (the extension's spelling) |
| A BLOB whose length is no multiple of 4 | `Error reading 1st vector: invalid float32 vector BLOB length. Must be divisible by 4, found 5` |
| An empty BLOB, or `'[]'` | `zero-length vectors are not supported.` |
| NULL, an INTEGER or a FLOAT | `Error reading 1st vector: Input must have type BLOB (compact format) or TEXT (JSON), found NULL` (or `found INTEGER`) |
| The zero vector under cosine, stored or bound | no error: the distance is NULL (0/0 is NaN, which SQLite turns into NULL) |
| A NaN element under L2 | no error: NULL |
| A stored NaN element under cosine (MEASURED for #688, sqlite-vec 0.1.9) | no error: NULL |

- MEASURED: one such row aborts the whole statement, even under `LIMIT 1`, whenever the filters keep it. A row the
  `WHERE` clause leaves out does no harm.
- MEASURED: a NULL distance sorts first under an ascending `ORDER BY`, so a zero vector would rank as the nearest row.
- Not measured: a stored infinite element under either distance.

## Loading the extension

- MEASURED: `sqlite3.Connection.enable_load_extension` exists on uv's CPython 3.12 to 3.15 and on Homebrew's 3.12 to
  3.15. It is missing on macOS's `/usr/bin/python3` (3.9.6); Python's documentation says a build may lack it.
- MEASURED, pysqlite: a SQLAlchemy `connect` event gets the `sqlite3.Connection`, and `enable_load_extension(True)`
  then `sqlite_vec.load(connection)` loads it, on all four Pythons.
- MEASURED, aiosqlite (the event on `engine.sync_engine`): the event gets SQLAlchemy's adapted connection, and the
  sync listener fails on it (`AttributeError`). What works on a file and on `:memory:`, on SQLAlchemy 2.0.59 and
  2.1.10: `dbapi_connection.run_async(load)`, where `load` awaits `enable_load_extension(True)` and
  `load_extension(sqlite_vec.loadable_path())` on the aiosqlite connection. `sqlite_vec.load()` on that connection
  fails silently (the coroutine is never awaited, and the first query says `no such function`). So an async app needs
  a listener of its own.
- MEASURED: in a new process, creating the engine, connecting and loading the extension took 3.3 to 3.5 ms.

## Time

MEASURED on CPython 3.14 and pysqlite, a file database, cosine, `LIMIT 10`, 768 dimensions, a random query vector per
request. The filter `n < 3`, `n < 30` or none leaves 3%, 30% or all of the rows. Warm: one connection, after one
untimed request per filter. Cold: the file on a disk image detached and attached again before each request, which
empties the system's cache of it. p50 / p95 in ms, over 30 requests warm (20 at 1,000,000 rows) and 20 cold. At
1,000,000 rows cold ran 5 requests per cell, so its p95 is the slowest of the five.

| Rows | Rows left | Warm | Cold |
|---|---|---|---|
| 10,000 | 3% | 0.28 / 0.33 | 35 / 36 |
| 10,000 | 30% | 3.6 / 3.9 | 216 / 223 |
| 10,000 | all | 10.7 / 10.9 | 30 / 31 |
| 100,000 | 3% | 3.9 / 4.0 | 335 / 339 |
| 100,000 | 30% | 43 / 46 | 2,186 / 2,389 |
| 100,000 | all | 111 / 112 | 274 / 277 |
| 1,000,000 | 3% | 51 / 52 | 3,525 / 3,664 |
| 1,000,000 | 30% | 509 / 519 | 22,835 / 23,054 |
| 1,000,000 | all | 1,182 / 1,187 | 2,737 / 2,752 |

- Warm, the time grows with the rows the filters leave: about 1.2 µs a row for a full scan and 1.7 µs a row read
  through the index on `n`. At 192 dimensions and 1,000,000 rows a full scan took 361 ms (p50; a run of its own whose
  output was not kept); issue #639 quotes 192 ms from the extension's author for that size.
- Cold, it does not. SQLite's planner reads the rows the index on `n` selects in the index's order. At 30% of
  1,000,000 rows that took 22.8 s cold, against 2.4 s with a full scan forced (`WHERE +n < 30`, which keeps SQLite
  off the index) and 2.7 s unfiltered. Warm, the index plan is the fastest: 51 ms at 3%, against 509 ms with the
  scan forced (p50 of the forced-scan run; its output was not kept, as for the 192 dimensions). INFERRED from the
  plans and the times: from a cold disk the index's order is a random order of reads. The library does not choose
  the plan, and the client's filter decides which plan SQLite takes.
- A row of 768 float32 values fills a 4 KiB page: 1,000,000 rows took 4.12 GB, written in 3.75 s.

## Leaving out the rows without a distance

MEASURED at 1,000,000 rows, warm, unfiltered, `LIMIT 10`, 10 requests, p50 (every form returned the same rows):

| Form | p50 |
|---|---|
| No guard: `ORDER BY distance, id` | 1,186 ms |
| The distance's test written in `WHERE` (`... AND vec_distance_cosine(...) IS NOT NULL`) | 1,888 ms |
| The test on the result column's name in `WHERE` | 1,913 ms |
| The test outside a subquery that computes the distance | 1,899 ms |
| `WHERE embedding IS NOT NULL` alone | 1,275 ms |
| `ORDER BY distance NULLS LAST, id` alone | 1,213 ms |
| `WHERE embedding IS NOT NULL ORDER BY distance NULLS LAST, id` | 1,275 ms |

Every form that tests the distance in `WHERE` costs about 60% more; `NULLS LAST` costs 2%, and `embedding IS NOT NULL`
7%. INFERRED from these times and from each form's query plan (a scan with a sort, the same for all): SQLite computes
the distance once for each place that names it, because it flattens the subquery and reads a result column's name in
`WHERE` as its expression.

## The `vec0` table

READ (`sqlite-vec.c` of 0.1.9; https://alexgarcia.xyz/sqlite-vec/features/knn.html and
https://alexgarcia.xyz/sqlite-vec/features/vec0.html): the only index-like structure is the `vec0` virtual table,
and its search computes every distance, chunk by chunk. It is exact, only stored more compactly. It keeps the vectors
in tables of its own, filled by the app, and cannot read another table's column. Its filters take only `=`, `!=`,
`>`, `>=`, `<` and `<=` on at most 16 metadata columns. The README says to expect breaking changes before 1.0.

## What the build takes from this

1. **One exact statement per draw, at every size.** `WHERE <filters> ORDER BY distance, key LIMIT top_k`, then the page
   by its keys, as on PostgreSQL's exact shape. `max_exact_rows` is accepted and validated as on PostgreSQL, and
   changes nothing: it promises an exact answer up to that many rows, and SQLite keeps that promise at every size. The
   search engines raise because they keep it at no size. Raising here would break one declaration used on PostgreSQL
   in production (with `max_exact_rows=50_000`) and on SQLite in tests, and the dialect is unknown when the table is
   built. So no count runs before the draw, and `VectorSearch`'s docstring and `docs/differences.md` say that on
   SQLite every answer is exact. `extension_schema` and `vector_type='halfvec'` name pgvector's features, which SQLite
   cannot honour: they raise before any statement, at the request and in `check_vector_search`.
2. **Rows without a usable vector take no part, as on PostgreSQL** (decision 029, point 8). The draw keeps `embedding
   IS NOT NULL`, since one NULL row aborts every request that keeps it. It orders `distance NULLS LAST`, and the keys
   whose distance came back NULL (a zero vector under cosine, a NaN element under L2) are dropped from the draw in
   Python. A NULL then never displaces a row with a distance, and the distance is computed once a row: testing it in
   `WHERE` costs 60% more (measured above). The draw can then hold fewer than `top_k` keys, as on PostgreSQL when
   fewer rows have a distance, and `recordsFiltered` counts the keys kept (PRD-F49). The child shape follows in point
   7. `docs/differences.md` says that a row whose distance comes back NULL (a zero vector under cosine, a NaN element
   under L2) is unfindable.
3. **A stored value that is no BLOB of the declared length raises the database's error,** or, for a text that is no
   JSON array, the extension's parser's. A JSON text of the right length works (measured above), but the column is
   declared a BLOB, so the check counts every text too. Such values cannot exist on PostgreSQL, where the column
   declares its type and dimension. They are the app's data mistake; leaving the row out would hide it. The library does
   not wrap the extension's errors by their text: the extension is pre-1.0, and its wording is not the library's to
   pin. `docs/databases.md` lists the messages of the table above with their causes, and SQLite's own `no such
   function: vec_distance_cosine` for an extension that is not loaded. `check_vector_search` counts such rows over
   the whole table: `typeof(embedding) NOT IN ('blob', 'null') OR length(embedding) <> 4 * dimensions`, which needs no
   extension and leaves NULL aside (point 2). A sample is not enough, since one row aborts every request that keeps it. The check reads the table
   once, off the request's path, and reports the count and the condition that finds the rows, never a key. The
   exception SQLAlchemy raises carries the statement's bound parameters, the filter values and the query vector
   included, unless the engine sets `hide_parameters=True`; the library's own messages and logs never do. That holds
   for every database error, and the usage guide says so.
4. **The query vector is bound as float32 `bytes`,** never as JSON text: the values bound are exactly the ones
   PRD-F49 checked (no NaN, no infinity, no magnitude float32 cannot hold, not the zero vector under cosine), which are
   refused before anything is sent, and no text is parsed for it.
5. **Two distances:** `cosine` and `l2`. `inner_product` raises before any statement on SQLite.
6. **The app loads the extension;** the library does not import `sqlite_vec`. The usage guide gives the sync and the
   async listener, and says which Python builds cannot load an extension. `check_vector_search` reports an extension
   that is not loaded (`vec_version()` fails).
7. **The child shape is one grouped statement**, `min` of the distances per parent, in the form of point 2:
   `child.embedding IS NOT NULL` in the `WHERE` clause, since a child row without a vector aborts the statement as a
   row does, and `ORDER BY distance NULLS LAST`. `min()` leaves NULL distances out (READ, SQLite's documentation of
   aggregate functions), so a parent whose children all have a NULL distance comes back with a NULL distance and is
   dropped in Python. It was checked for correctness on about 900 child rows, none NULL, and not timed. #642 measures
   it at 100,000 and 1,000,000 child rows, with NULL children, before anything is stated for it.
8. **The cost is a stated limit** for `docs/differences.md`. Warm, a request takes about 0.1 s at 100,000 rows and 0.5
   to 1.2 s at 1,000,000 rows here. From a cold disk it takes 2.7 s unfiltered at 1,000,000 rows, but up to 23 s when
   a filter leaves 30% and SQLite reads those rows in the index's order; a client's filter can cause that. The cost is
   bounded by the table's rows, not by the filter's. That is the price of exact; an app with more rows than it can
   afford to scan uses PostgreSQL.
9. **Test dependency:** `sqlite-vec==0.1.9` in the dev group, pinned exactly because it is pre-1.0. Its licence is MIT
   or Apache-2.0 (READ, the package's metadata). Its wheels hold a compiled library, not a Python module, so one wheel
   serves every Python (INFERRED from the files; on macOS arm64 the install worked on 3.12 to 3.15; Linux and Windows
   are what CI shows). The SQLite vector tests may skip, with the reason, on a Python that cannot load an extension.
   One CI leg fails if they skip, as `scripts/test_backends_table.py` does for DuckDB, and that leg's first run is the
   evidence for Linux.
10. **The page reads up to `top_k` keys back,** at most 1,000. SQLite has no array parameter, which PostgreSQL's page
    uses (decision 029, point 4). The build chooses a path that is not bound to `ranked`'s 256 and does not compile one
    statement for each length of the list, such as one JSON array through `json_each`, and measures it; nothing here
    measured it.

The build changes these requirements, and issue #640's text follows this record:

- PRD-D25: `SQLTable` takes `vector_search` on SQLite with sqlite-vec too; there, `inner_product`, `extension_schema`
  and `vector_type='halfvec'` raise before any statement.
- PRD-C21: on SQLite the nearest rows are exact at every size and no count runs before the draw; `max_exact_rows` is
  validated and has no effect.
- The declaration check: on SQLite it counts the malformed vectors over the whole table, and reports an extension
  that is not loaded.
- PRD-F49 and section 5: on SQLite a row whose distance comes back NULL (a zero vector under cosine, a NaN element
  under L2) is unfindable, as a zero vector under cosine is on PostgreSQL.

Not measured: Linux, a server-grade disk, the page's statement by keys, the child shape's time and its NULL children,
a stored infinity, and the cold case beyond 5 requests per cell at 1,000,000 rows. A stored NaN under cosine was
measured later (#688): its distance is NULL, as under L2.
