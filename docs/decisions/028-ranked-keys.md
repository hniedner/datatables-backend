# 028: Ranked keys

This is the record of issue #547 and its parts #548 to #552: why `fetch` takes the keys of the rows a semantic search
found (PRD-F48, PRD-O9), and how each backend matches and ranks them. Nothing here is a requirement. A fact is MEASURED
(in CI or by a test of the library, from 2026-12-19 to 2026-12-20 UTC), READ (from a source or a document, with where)
or INFERRED.

## The shape: a list of keys, ranked in Python

- **Keys, not vectors.** A list of row keys, best first, is the one form every vector store, model and passage layout
  can answer with. The library runs no model, so the step from text to vector and the store's layout are the app's; a
  search the table runs itself, over vectors in its own database, is #553. The backend stays the authority: a stale,
  deleted or other tenant's key shows no row, because the base filter and the scope still apply in the backend's own
  query.
- **A filter, not a scope.** As `scope`, the same keys would shrink `recordsTotal`, write a total-cache entry for every
  list and lose the order. As a filter, the total and both caches' keys stay as they are, and the filtered count and
  SearchPanes' counts are taken under the list.
- **The app clears the search text.** The library reads the text as always (PRD-F1), so nothing is switched off
  silently. The app reads the text before `fetch` to embed it, so nothing `fetch` checks could bound the embedding call;
  the recipe in `docs/usage.md` bounds it first and clears it after.
- **Ranked in Python, the same way everywhere.** With no applied order, each backend reads every matching row, sorts by
  each key's first place and cuts the page. Ranking in the engine would double SQL's bound parameters, need a script on
  OpenSearch and a second read on MongoDB.
- **The cap and the budget.** At most 256 different keys, the same number as one list's bound (PRD-F38), each one
  condition of the request's budget of 960 (PRD-C17), so the largest request the bounds allow is still answered on every
  engine (decision 005); the list counts, unlike a base filter, because its size changes with every request.
- **The order.** DataTables sends `[[0, 'asc']]` on every request, so a page that wants the list's order sets `order:
  []`. READ (datatables.net 2.3.8 and 3.1.8, `js/dataTables.js` on npm): the default `columns.orderSequence` is `['asc',
  'desc', '']`, so a third click on a header removes the order and the request carries none (`order: []` as JSON, no
  `order[...]` field in a form); a shift-click on the only ordered column cycles between `asc` and `desc`.

## The rule every backend keeps

A key either ranks the row the database matched for it at the key's place, or the call is refused before anything is
queried. Ranking in Python has two comparators: the database decides which rows match, Python decides where each goes.
Every silent loss found in the reviews came from Python predicting what the database held. So a backend compares one
canonical form on both sides, or lets the database name the match, and a walk over every type a key column can have
proves it, not a list of reported cases. A corner that broke again after a rework (on SQL the decorators and the wide
numbers, on MongoDB the codecs) was refused for the release rather than fixed a third time.

## SQL (#548, #549)

- **The first design predicted the value a row reads back**, type by type, and an independent read broke it: decorators
  with one conversion method, a decorator over `Uuid`, pass-through decorators, UUID text spellings, a 32-bit range on
  SQLite. It was replaced, not patched.
- **Ranked in the stored form.** The library reads its own copy of the key raw, with no result conversion (MEASURED:
  SQLAlchemy's non-native decimal processor goes through a float and loses whole numbers above 2^53 on SQLite and
  DuckDB), converts a key only through a custom type's bind conversion, binds it in the stored type, and brings both
  sides to one form per kind: a whole number, text (exact; UTF-8, no NUL), a UUID (`uuid.UUID` on both sides, any
  spelling it reads). Duplicates are removed in that form. Every other kind is refused, a float first.
- **Numbers by value.** Every whole key within signed 64 bits is taken, and a column is not refused for its declared
  precision: the breaks were of values (a key of 10^40, a 4,300-digit key), and refusing by type would have shut out
  `NUMBER(19, 0)` and `NUMBER(38)` keys whose values fit. An integer type whose range passes 64 bits either way is
  refused by type (DuckDB's 128-bit types). An integer outside the declared type's range raises before the query, where
  a driver might refuse the parameter after the count ran (INFERRED).
- **Types of the app's own.** The stored type's class must be SQLAlchemy's or the dialect's, and a `TypeDecorator` is
  taken only when it overrides nothing outside a short allow-list. Two lists of refused hooks each missed one
  (`bind_expression`, then `bind_processor`), and a `String` subclass of the app's with its own processors passed both
  (MEASURED), hence the allow-list. A decorator over a built-in type stays taken (the GUID pattern).
- **`CHAR(n)`.** MEASURED on every leg: the key as the row carries it ranks at its place; the unpadded key matches on
  PostgreSQL, SQL Server and Oracle and comes after the ranked rows, the text kind's one other spelling beside a
  case-insensitive collation (`docs/databases.md`). Stripping blanks is not built: on SQLite and DuckDB `'abc'` and
  `'abc '` are two rows.
- **Not taken: `ORDER BY CASE key WHEN :k THEN i`.** It would remove the second comparator, collations included, with no
  `VALUES` list or join. But each key binds twice on positional drivers (two conditions per key, or half the cap), every
  engine would have to prove a 256-branch `CASE`, MongoDB and OpenSearch would still need their own answer, and it
  reverses the plan of #547. Reopen when the type walk cannot be made green for a kind, or an adopter reports rows
  misranked under a collation. A join on a `VALUES` list was not taken either: `VALUES` is written differently per
  dialect (MySQL's `ROW()`, Oracle's), and a collation that matches two listed spellings to one row duplicates it in the
  join; `ORDER BY CASE` has neither problem.
- **Not built, until an adopter asks:** a whole-number key beyond signed 64 bits is refused per key though its column is
  taken (a MySQL `BIGINT UNSIGNED` id from 2^63, a `NUMBER(38)` value that large), the price of numbers by value; a UUID
  stored as `BINARY(16)` or `RAW(16)`; a 64-bit value in a SQLite column declared `Integer`.

## MongoDB (#550)

- **Kinds by value**, since a field declares no type: an `ObjectId`, a `str`, an `int` (not a `bool`) within signed 64
  bits, a `uuid.UUID` under a UUID representation; anything else raises `TypeError`. A key of another kind than the
  stored values matches no row and raises nothing, unlike SQL (`docs/differences.md`).
- **Text of 24 hex digits also matches the `ObjectId` of that text**, since a row shows an `ObjectId` as its text, so
  the ids an app took from the rows match.
- **MongoDB finds an `int` equal to a whole double and a whole `Decimal128`**, so those rows read back as the `int` and
  rank at its place; a row key of any other type comes after the ranked rows and never raises. The whole-number test
  uses no `Decimal`, because a thread's decimal context may trap (MEASURED).
- **A key's encoding is asked of the real encoder** under the database's codec options.
- **Codecs refused.** A `TypeDecoder`, and a document class other than `dict`, `SON`, `OrderedDict` and
  `RawBSONDocument`, change the type of the key a row holds; each broke the ranking once (MEASURED), so both are
  refused, and the check fails closed if the attribute it reads is renamed.
- **Stated, not built:** a list whose keys near the server's document size fails in PyMongo; an array in the key field
  ranks last; a key column declared `many=True` is refused.

## OpenSearch and Elasticsearch (#551)

A row is read from `_source`, which holds the value as it was sent; the cluster matches the value as it was indexed.

- **Design A, the issue's:** one `terms` clause, then the row's `_source` value looked up in Python. Not built. It would
  rank last, silently, a row whose source differs from its indexed value though nothing is wrong (INFERRED from Python's
  equality; the engine's side READ by an independent reader in the documentation and the sources): `"5"` or `5.7` in a
  `long` field, a number or a boolean in a `keyword` field, a value a normalizer changes, a `constant_keyword` document
  that omits the value, rounding by a `scaled_float` or `half_float`, a runtime field. An array in `_source` would raise
  `TypeError` after the request.
- **Design B, taken:** each key a `term` clause of its own in one `bool` (`should`, `minimum_should_match: 1`) among the
  request's `must` clauses, named `datatables_backend.ranked.` and the key's place. Each hit's `matched_queries` names
  the keys the cluster matched it with, and the row ranks at the lowest place; nothing is compared in Python. The same
  clause serves the search, the filtered count and SearchPanes' counts. PRD-O9 no longer names a normalizer as another
  spelling: such a row now ranks at its key's place.
- **No fallback.** Reading the key from doc values or the `fields` API does not rescue design A: for a keyword with a
  normalizer they give the normalized value (READ in Elasticsearch 8.19's `KeywordFieldMapper`; INFERRED for
  OpenSearch), which the app cannot reproduce. Had design B failed on a product, `ranked` would have been refused there.
- **Measured first** (CI run 50568851952, OpenSearch 3.10.0 and 2.19.7, Elasticsearch 9.5.7 and 8.19.26, both clients),
  before anything was built:
  - 256 named clauses under `must`: every hit named exactly its key, and so did `"5005"` and `5006.0` in a `long` field,
    `123` in a `keyword` field, a one-element array, `MiXeD` and `mixed` under a lowercase normalizer (both at the key
    `mixed`), a key holding a NUL, and an `unsigned_long` of 2^64 - 1.
  - The clauses count: one `terms` of 256 values is one clause, 256 named clauses are 256 (READ, Lucene's clause counter
    on its main branch). 256 beside the library's request of 704 conditions, the budget, were answered on all four, and
    beside 960 too.
  - The cost, the median `took` of 40 searches over 50,256 documents of which 264 match, named clauses against one
    `terms`, reading 256 rows and then 10,000: Elasticsearch 8.19.26 8 and 5 ms against 1 and 1; 9.5.7 8 and 4 against 1
    and 0; OpenSearch 2.19.7 6 and 4 against 1 and 0; 3.10.0 2 and 2 against 1 and 0. The 256-row searches ran first and
    carry the warm-up. Named queries are run again on each hit (READ). Elasticsearch 8.13 to 8.15 has a known slowdown
    of named queries, worked around in 8.16 and fixed in 9.0 (READ, elasticsearch#108556); those releases are outside
    the supported release lines, 8.19 and 9 (README), and were not measured.
- **The read size.** Every request in the list's order reads from the first row with the size of `max_result_window` and cuts
  the page in Python. With the size of the list, more matches than keys (two spellings under a normalizer, a key that is not
  unique) would be cut by the server while the count holds them; reading the window costs nothing measurable against 256
  rows (above). Not built: read the size of the list, and read again with the answer's exact total when it is larger;
  reopen when an adopter reports the cost. More matches than the window (a key that is not unique) were left unread
  with nothing said up to 2.7.0; since 2.8.0 the list's order is then refused with `page_out_of_range` and the counts
  (#730), as the best-ranked row can be an unread one. Under an applied order the list only filters, and the page is
  paged as any other. Not built: serving the page from the count of each key's matches, a second request for a key that
  should be unique.
- **Kinds by the declared type:** a `str` for a string column, matched on its keyword field; an `int` within its kind's
  own range for a whole-number kind (`byte` -128 to 127, not the `integer` range at which a filter's number is refused);
  a float kind, a `scaled_float`, a number column of no kind, a date and a boolean key column are refused. So a unique
  key of one column may declare a whole-number kind though no filter reaches it (PRD-D23 changed).
- **Stated, not built:** a key longer than the field's `ignore_above`, and a key field inside a `nested` object, match
  nothing, as for every other exact match; an app's named query whose name begins with the library's prefix is read as a
  place.

## How it was reviewed

Each build was read by a fresh reader given only the rule and the diff. On SQL the rule, the kinds and the stop rule
were settled during the build, which took the most rounds; MongoDB and OpenSearch had them written down before the first
test and took two attack reads and one, each with a narrow read of the last fixes. For OpenSearch the two designs went
to an independent reader, and the measurement on the live products came before the build.
