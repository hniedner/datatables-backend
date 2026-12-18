# Specs: API (A)

Statements for PRD section 4.8. Form, tags, answers, the base request and the `items` fixture: see `README.md`.

- **SPEC-A1.1** [all] One table answers request X (global search `red`), then request Y (column search `blue` on
  `colour`, order `price` desc), then X again: the two answers to X are equal, and on OS so are the request bodies
  sent for them (no state from Y leaks).
- **SPEC-A2.1** [all] One table object answers 100 requests in turn and 20 concurrent async requests, each answer
  equal to that of a freshly built table for the same request; on OS the request bodies sent are equal too. On SQL
  each request runs on its own `AsyncConnection`; on OS all share one `AsyncOpenSearch` client.
- **SPEC-A3.1** [all] `SQLTable(source, columns)` and the OpenSearch table (index name, columns, key) take no
  connection or client: they construct with no database or cluster reachable, and the first call a recording
  connection or client sees is made inside `fetch` or `fetch_sync`.
- **SPEC-A4.1** [all] `await table.fetch(params, conn)` with an `AsyncSession`, an `AsyncConnection` (SQL) or an
  `AsyncOpenSearch` client (OS) answers the base request with rows 1, 2, 3, 4.
- **SPEC-A5.1** [all] `table.fetch_sync(params, conn)` with a `Session`, a `Connection` (SQL) or an `OpenSearch`
  client (OS) answers the base request with rows 1, 2, 3, 4.
- **SPEC-A6.1** [SQL] Recording: a request whose user error is found only while the page query is built
  (SearchBuilder `=` `9223372036854775808` on the `BigInteger` `price`, out of its range) runs no statement, not
  even a count.
- **SPEC-A7.1** [SQL] Given a second table `stock` (`id`, `item_id`, `qty`) holding (1, 1, 5) and (2, 3, 0): a table
  over `items` joined to `stock` on `items.id = stock.item_id`, whose columns the join keys as `items_<col>` and
  `stock_<col>`, with every fixture column declared over its join column (`Column('id', field='items_id')`,
  `Column('name', field='items_name')`, ...) and `stock_id` declared as the key, answers two rows carrying `id` 1
  and 3; a table over the subquery of `items` where `price > 7` answers rows
  2, 3.
- **SPEC-A7.2** [SQL] A mapped class or a `select()` as the source raises `TypeError` when the table is built, naming
  `source` and the fix: `MappedPerson.__table__` for the class, `.subquery()` for the `select()`.
- **SPEC-A8.1** [OS] Every body a recording client receives is a plain `dict` of JSON values. [review] No query DSL
  is imported: no `opensearchpy.helpers` query or search classes, no `opensearch_dsl`.
- **SPEC-A9.1** [FastAPI] A POST whose form body is the base request with `draw` 5, and whose query string holds
  `_`, `draw=99` and `search[value]=zzz`, reads the body only: the answer's `draw` is 5 and its rows are 1, 2, 3, 4
  (a merge would apply `zzz` and empty the page).
- **SPEC-A9.2** [FastAPI] A POST whose body is the JSON object of the base request with `draw` 6, sent as
  `application/x-www-form-urlencoded`, is read as JSON: the answer's `draw` is 6.
- **SPEC-A9.3** [FastAPI] With the base request with `draw` 8 as the query string, a GET with no body and a POST
  with an empty body each answer HTTP 200 with `draw` 8 and rows 1, 2, 3, 4.
- **SPEC-A9.4** [FastAPI] A POST whose body is the JSON object of the base request with `draw` 2 is read as JSON
  under `application/json` (also with a charset), under `application/x-www-form-urlencoded; charset=UTF-8` (what
  DataTables' `submitAs: 'json'` sends unless the page sets a Content-Type), under `text/plain` and with none; a JSON
  body over 1 MB under the form type is read too (Starlette's form parser would refuse a field of that size).
- **SPEC-A9.5** [FastAPI] A POST whose body is the form of the base request with `draw` 2 is read as a form under
  `application/x-www-form-urlencoded`, under `multipart/form-data` (a file field beside it is ignored), under
  `text/plain` and with no Content-Type.
- **SPEC-A9.6** [FastAPI] A body that is no JSON object and no form (`{not json`, `[1]`, `"x"`, `null`, a JSON object
  with no DataTables parameter, a JSON list of pairs) → HTTP 422 whose message says to send the parameters as a JSON
  object or as a form, under each of the four Content-Types.
- **SPEC-A9.7** [FastAPI] A body nested too deep to decode (`[` or `{"a":` repeated 700,000 and 150,000 times, and a
  JSON object whose value nests 300,000 lists) → HTTP 422 under `application/json`, the form type and `text/plain`,
  never a server error; so is one of several megabytes under `application/json`.
- **SPEC-A9.8** [FastAPI] A form of 1,001 fields under `text/plain`, the form type and `multipart/form-data` → HTTP
  422 (the 1,000 fields Starlette allows), never Starlette's own 400.
- **SPEC-A9.9** [FastAPI] A POST whose client disconnects before the body, or in the middle of it (ASGI `receive`
  answering `http.disconnect`) → the app returns, no exception leaves it, and the first message is HTTP 400 whose
  `detail` is the text `The request body could not be read: the client disconnected; send the request again.`, which
  names no value and says what to do, with no `draw`; it is no 422 (PRD-E6).
- **SPEC-A10.1** [FastAPI] The base request with `draw` 5 and `length` `abc` → HTTP 422 in FastAPI's default shape,
  with `draw` inside `detail`: `{"detail": {"draw": 5, ...}}` (the owner's decision of 2026-11-20); the same request
  with `draw` `x` → HTTP 422 whose `detail` holds no `draw` key.
- **SPEC-A10.2** [FastAPI] The 422 body's `detail` has `event` beside `message` and `draw`:
  `datatables_request_malformed`, or `datatables_length_refused` for `length` 1001 on the default limit; and
  `parameter`, the request parameter the message names (`length` for `length` `abc`, `order` for an order column out
  of range), the very values of `MalformedRequestError.event` and `.parameter`.
- **SPEC-A10.3** [FastAPI] A 422 whose error names no request parameter (a body of `{}`, a body that is not UTF-8) has
  `detail.event` `datatables_request_malformed` and no `parameter` key.
- **SPEC-A10.4** [FastAPI] A `length` of `VALUE-MARK` and an extra key `KEY-MARK` sent → a 422 whose body holds
  neither marker, with `detail.parameter` `length`.
- **SPEC-A11.1** [FastAPI] SearchBuilder `=` `abc` on `price` → HTTP 200 with `error`, `errorCode`
  `invalid_number`, `draw`, `recordsTotal` 0, `recordsFiltered` 0 and `data` `[]`.
- **SPEC-A11.2** [FastAPI] Through an app over an OpenSearch table whose client is never asked (each case is refused
  before a server is asked; `page_out_of_range` exists only there, PRD-C12), each of these answers HTTP 200 with its
  code and the request's `draw`: SearchBuilder `<` `a` on `name` → `invalid_filter`; a global search holding U+0009 →
  `invalid_character`; a global search of 256 code points → `value_too_long`; a global search of 17 words →
  `too_many_words`; `=` `2024-13-01` on `made` → `invalid_date`; `=` `abc` on `price` → `invalid_number`; with
  `max_result_window` 3, `start` 4, `length` 3 → `page_out_of_range`. The dependency takes no option that changes the
  status.
- **SPEC-A11.3** [FastAPI] Through an app over an OpenSearch table of 61 text columns, a global search of 16 words
  (976 conditions) → HTTP 200 with errorCode `request_too_large` and the request's `draw`.
- **SPEC-A12.1** [all] Both tables have the public methods `fetch` and `fetch_sync`; the OpenSearch table also has
  its own start-up check, `check_mapping` and `check_mapping_sync` (PRD-D8), and neither has any other. Each of
  `fetch` and `fetch_sync` takes `params` and the handle by position only and `scope` by keyword only, with the
  default `None`, as `fetch(params, handle, /, *, scope=None)` says, whatever the handle's own name is (`source` on
  SQL, `client` on OpenSearch).
- **SPEC-A12.2** [all] The two tables are built from two positional arguments, and their keyword-only constructor
  options have the same names and defaults, except `max_result_window`, which only the OpenSearch table has. The
  option `unique_key` too has the same name and default, and another meaning of `None`: on SQL it is the source's
  primary key (refused when the source has no primary key unique for every row it shows, PRD-D11); on OpenSearch,
  where an index has none, it is refused.
- **SPEC-A12.3** [review] Each table is assignable to `SyncTable` and `AsyncTable` with its own handle and scope types
  (`Session | Connection` and `ColumnElement[bool]`; `OpenSearch` and `Mapping[str, Any]`, and the async forms):
  basedpyright checks `tests/test_tables.py`.
- **SPEC-A12.4** [all] `datatables_backend.DataTablesError` is a base of `MalformedRequestError`, `PartialResultError`
  and `SchemaError`, which keep `ValueError` (the first) and `RuntimeError` (the other two) as bases too:
  `parse_request` of a `length` `abc` and `SQLTable` of a column the source lacks are each caught by
  `except DataTablesError` and by their builtin base.
- **SPEC-A12.5** [review] An adopter annotates a wrapper with `SyncSource` and `AsyncSource` (from
  `datatables_backend.sqlalchemy`) or `SearchClient`, `AsyncSearchClient`, `MappingClient` and `AsyncMappingClient`
  (from `datatables_backend.opensearch`, the same objects in `datatables_backend.elasticsearch`) and passes it to
  `fetch_sync`, `fetch` and `check_mapping[_sync]`: basedpyright checks `tests/test_tables.py`.
- **SPEC-A13.1** [FastAPI] On a route given both descriptions, a malformed request, with `draw` 5 and with `draw` `x`,
  gets a 422 body that the documented 422 schema accepts (`detail` an object with `message` and `event`, and
  `parameter` and `draw` when present), and that schema refuses FastAPI's default list of validation errors.
- **SPEC-A13.2** [FastAPI] On that route, annotated `-> dict[str, Any]`, the document lists the statuses 200, 400 and
  422; the 200 schema has exactly `draw`, `recordsTotal`, `recordsFiltered`, `data`, `error`, `errorCode`,
  `searchPanes`, `columnControl` and `searchBuilder`, and the 400 schema accepts the disconnect's body.
- **SPEC-A13.3** [FastAPI] The documented request body has the media types `application/json`,
  `application/x-www-form-urlencoded` and `multipart/form-data`; the JSON schema has the top-level properties of
  `DTParams`, each form an object of text fields, and every `$ref` in the document resolves to a component.
- **SPEC-A13.4** [FastAPI] The JSON schema is typed below its top level: a column's items have `data`, `name`,
  `searchable`, `orderable` and `search`, and a SearchBuilder criterion `condition`, `origData` and `value`; a group
  inside a group is an object with no properties; `draw` has a `maximum`, as `length` does; and no key of the document
  is `ge`, `gt`, `le` or `lt`.
- **SPEC-A13.5** [FastAPI] The documented 422 `detail` has `message`, `draw`, `event` and `parameter`, of which only
  `message` and `event` are required.
- **SPEC-A14.1** [SQL] A fetch through the leg's sync driver and one through its async driver, where it has one, log
  no `datatables_untested_backend`: every dialect and driver a test leg runs is a supported entry of the list.
- **SPEC-A14.2** [SQLite] With SQLite's pysqlite dialect registered under a driver name the list does not hold, and
  under another the list holds as untested, two tables answering a fetch through each driver, one after the other,
  log exactly one WARNING `datatables_untested_backend` per driver on the `datatables_backend` logger, and its message
  names the dialect and that driver.
- **SPEC-A14.3** [CI tests] The README's backend table, between its two markers, is the one the list renders, and the
  check fails on a README with one row changed.
- **SPEC-A14.4** [CI tests] The supported SQL entries other than SQLite's are exactly the dialects and drivers of the
  `DTB_SQL_URL` and `DTB_SQL_ASYNC_URL` values in `ci.yml`, each entry's versions are its jobs' image tags (for a job
  without a service, the `uv.lock` version of the package named as the dialect), and the
  OpenSearch, the Elasticsearch and the MongoDB entry's versions are the matrix versions of the `opensearch`, the
  `elasticsearch` and the `mongodb` job. Each supported Django entry's versions are the `uv.lock` Django's major and
  minor version and the Django that the `minimum-versions` and `postgresql-psycopg2-asyncpg` jobs pin.
- **SPEC-L1.1** [OS] An answer object whose `body` is the answer, as elasticsearch-py's `ObjectApiResponse` is (no
  `Mapping` itself), is read from its `body`: `fetch_sync` and `fetch` answer the base request and a request whose
  counts run first with the rows and counts the plain answers give, and `partial_answer` reads it as it reads its
  `body`. An answer that is no `Mapping` and whose `body` is none stays unverifiable (`PartialResultError`).
- **SPEC-L1.2** [OS] `check_mapping_sync` and `check_mapping` with a client whose `field_caps` declares `fields`, as
  elasticsearch-py's does, ask with `fields` as a list of the fields of `SPEC-D8.4` and `include_unmapped=True`,
  never with `params`; a client whose `field_caps` does not declare it is asked through `params` as before. The
  answer object is read from its `body`. elasticsearch-py's `Elasticsearch` and `AsyncElasticsearch` fit the client
  types of `fetch_sync`, `fetch`, `check_mapping_sync` and `check_mapping` (checked by basedpyright).
- **SPEC-L1.3** [OS] A `field_caps` answer whose headers say `x-elastic-product: Elasticsearch` fits an orderable
  column and the key whose sort field is `wildcard` (Elasticsearch 9.5.7 and 8.19.26 sort it right both ways,
  MEASURED 2026-12-16); without that header such a column raises as `SPEC-D8.7` says. A wildcard field still raises
  for a column declared `options=True` on both.
- **SPEC-L1.4** [OS] A search answer with `_clusters.failed` 1 and `_clusters.skipped` 0, every shard of `_shards`
  successful, → `PartialResultError` raised (Elasticsearch reports a remote cluster that failed there).
- **SPEC-L1.5** [OS] `datatables_backend.elasticsearch` exports `SearchTable`, `IndexColumn`, `TextKind`,
  `NumberKind` and `partial_answer`, each the same object as `datatables_backend.opensearch`'s.
- **SPEC-L1.6** [OS container] On Elasticsearch, a number past the edge of its field's kind, sent through a column
  declared `double`, finds nothing without an error where OpenSearch answers 400, and so does a 255-digit number on a
  `float` field; `-1` in a `multi_values` list on an `unsigned_long` field finds nothing where OpenSearch finds the
  document holding 2^64-1. The declared kind refuses each with `invalid_number` on both (MEASURED 2026-12-16 on 9.5.7
  and 8.19.26).
- **SPEC-L1.7** [OS container] On Elasticsearch, a `keyword` field mapped `index: false` answers `contains` from its
  doc values (`apple` finds a1 and d4), and the check fits a `text="keyword"` column on it; on OpenSearch the
  substring finds nothing and the check raises (`SPEC-D8.9`). Elasticsearch 9 folds a letter outside ASCII in a
  case-insensitive search as OpenSearch 3.1 does, and 8.19 folds ASCII letters only (PRD-F9), and both sort a
  `wildcard` field right both ways (`SPEC-L1.3`).
- **SPEC-L1.8** [OS] A 403 that elasticsearch-py raises from `field_caps` returns False and logs
  `datatables_mapping_not_checked` naming Elasticsearch's index privilege `view_index_metadata` or `read` (its
  `privilege` attribute too), not OpenSearch's action `indices:data/read/field_caps`, which opensearch-py's 403 names,
  as `SPEC-D8.6` says. Elasticsearch's 403 carries no `x-elastic-product` header, so the header does not decide.
- **SPEC-M1.1** [Mongo] `datatables_backend.mongodb` exports `MongoTable`, built from a collection name and the
  columns. `fetch_sync` with a PyMongo `Database` and `fetch` with an `AsyncDatabase` answer the base request from the
  collection of that name: one `find` with the filter `{}`, a projection of each declared column's field (a field
  inside another projected one is not named again) with `_id` left out unless a column reads it, the sort of
  `SPEC-M1.8`, `skip` the request's `start` and `limit` its `length`; and one `count_documents({})`, which gives both
  `recordsTotal` and `recordsFiltered`. PyMongo's `Database` and `AsyncDatabase` fit the handle types of `fetch_sync`
  and `fetch` (checked by basedpyright).
- **SPEC-M1.2** [Mongo] The table's `base_filter` and the request's `scope` are filter documents joined to the
  request's filters by `$and`, and limit `recordsTotal` too; an empty one adds nothing. A request that filters counts
  `recordsFiltered` with its whole filter and `recordsTotal` with the limits alone. With a `TotalCache`, a second
  request that filters reads `recordsTotal` from it without a count, and a request with another scope, collection or
  database name never shares that total.
- **SPEC-M1.3** [Mongo] A word of the global search or a column search on a string column is a `$regex` of the word
  as `re.escape` writes it, with the option `i`: the words are joined by `$and` and the columns of one word by `$or`.
  On a number or a date column it is an `$expr` substring test (`$indexOfCP` at 0 or later) of the lowercased word in
  the field's text (PRD-F23), lowercased by `$toLower` only for a word that holds a letter: a number's text is
  `$toString` and a date's its day (`SPEC-M1.19`, `SPEC-M1.20`), a value of any other type none. A word the text
  cannot hold (on a number other than ASCII digits, `.`, `-`, `+` and `e` or a part of `nan` or `-infinity`; on a
  date other than digits and `-`) is `{'$expr': False}`. The global search reaches string, number and date columns;
  a boolean column is not searched by it.
- **SPEC-M1.4** [Mongo] SearchBuilder's `starts` and `ends` anchor the escaped value with `\A` and `\z` (`$` and `\Z`
  also match before a final newline, MEASURED 2026-12-17), and `=` anchors it at both ends, each with the option `i`;
  a list of such values is an `$in` of `bson.Regex` patterns. A column declared `fold_case=False`, one with a
  `search_value` hook, and a SearchPanes selection compare by `$eq` or `$in` with the value as it is.
- **SPEC-M1.5** [Mongo] A whole number within the int64 range is sent as an int, which MongoDB compares exactly with
  every number type. With any other number (a fraction, or a whole number beyond int64) the condition is an `$or` of
  two branches: the field's ints, longs and Decimal128s compared with the number as a Decimal128, where 34 digits hold
  it exactly, and its doubles compared with the nearest double (none when it overflows); `=` and a list are an `$in`
  in each branch, the list's whole numbers in both. A value that needs more than 34 digits has no Decimal128 to
  equal; as a lower bound it is the Decimal128 just above it, included, and as an upper bound the one just below it,
  included. A double 1.01 does not equal a Decimal128 `1.01` (MEASURED 2026-12-17), so `= 1.01` finds both, and
  `= 12345678901234567.89` does not find a Decimal128 or an int 12345678901234568, which its nearest double equals.
- **SPEC-M1.6** [Mongo] A date condition compares the field with UTC midnights as BSON dates: `$gte` the first day
  and `$lt` the day after the last; a condition with neither bound (`<=` the last day there is) is
  `{'$type': 'date'}`. A boolean condition compares with `True` or `False` (`$eq`, a list `$in`), never their text.
- **SPEC-M1.7** [Mongo] "Empty" is a field that is missing or null, and on a string column also `''`
  (`{'$in': [None, '']}`); "not empty" is the reverse. Every other negative condition is a `$nor` of the positive one,
  so a missing or null value passes it (PRD-F37).
- **SPEC-M1.8** [Mongo] The sort is the request's order, then the unique key in the direction of the first applied
  entry (PRD-O3), ascending with none; the key is `_id` unless `unique_key` names declared columns. A field is named
  once, by its first entry (PyMongo keeps a field's last pair). A missing or null
  value sorts lowest, as MongoDB orders it. All rows (`length` -1) counts first, then reads `filtered - start` rows
  from `start` (never `limit` -1 or 0), or answers the empty page without a `find` when `start` is at or past the end,
  or refuses with `page_out_of_range` and the counts when they are more than the request's maximum.
- **SPEC-M1.9** [Mongo] A row holds each declared column's value read at its field, a dotted path through
  sub-documents included, and None where the path is missing; an `ObjectId` is its hex text and a `Decimal128` a
  `Decimal`, also inside a sub-document or a list.
- **SPEC-M1.10** [Mongo] A column whose field has a part that starts with `$` or an empty part (`a..b`), which MongoDB
  would not read as a field, raises `SchemaError`.
- **SPEC-M1.11** [Mongo] A column declared `options=True` (a string, number or boolean column; a date raises as on
  every backend) has its list (PRD-R8) read by one `aggregate` on the collection: a `$match` of the limits (base
  filter and scope), of the declared type's values or the empty ones (`$type` `'string'`; `'int'`, `'long'`,
  `'double'` and `'decimal'`; `'bool'`) and of no array, also none reached through an array of sub-documents
  (`$isArray`); a `$group` by the value counting the documents, a missing, null or `''` value being one empty group;
  and a `$limit` of `max_options + 2` groups, on a number column `3 * max_options + 2`, a read cut at the limit giving
  no list. Numbers whose text is one (an int 1 and a double 1.0, a double 1.01 and a Decimal128 `1.01`) are one entry
  whose total is their sum, so selecting it finds that total; a NaN is one entry `NaN`, an infinity `Infinity` or
  `-Infinity`. SearchPanes, ColumnControl and SearchBuilder
  read these lists as PRD-R8 says; a refused answer reads ColumnControl's only.
- **SPEC-M1.12** [Mongo] With `cascade` or `viewTotal` and a request that filters, each listed pane's counts are read
  by the same `aggregate` under the request's whole filter, the pane `searchPanesLast` names under it without that
  pane's own selection; counts are never cached, and a pane whose counts are over the cap gets no list.
- **SPEC-M1.13** [Mongo] With an `OptionsCache`, a column's list is read once per TTL; its key holds the database
  name, the collection and the `aggregate`'s stages, so another scope, collection or database never shares it. The
  stages, and the limits of the total cache's key, are encoded with the database's codec options, so a scope or a
  base filter PyMongo sends (a UUID under the client's `uuidRepresentation`) keys a cache and lists its values.
- **SPEC-M1.14** [Mongo container] On a live MongoDB, `fetch_sync` and `fetch` answer the requests and rows of the
  reference property as the reference evaluator reads MongoDB (`engine_for('mongodb')`): a number or a date column is
  searched as its text (PRD-F23), a Decimal128 as `$toString` spells it, which is Python's `str` of its `Decimal`; a
  stored `''` is empty, a Decimal128 is compared exactly, and a whole number outside 64 bits is compared, not refused.
  Every listed option finds its total, every count its rows, and every ColumnControl and SearchBuilder option its
  documents.
- **SPEC-M1.15** [Mongo container] `=` and `ends` anchor at the end of the whole string: `abc` does not find `abc`
  followed by a newline.
- **SPEC-M1.16** [Mongo container] A search and an exact match fold case by simple case folding: `É` finds `é`, `k`
  the Kelvin sign and `s` the long s, but `ss` does not find `ß` and `i` does not find a dotted capital `İ`.
- **SPEC-M1.17** [Mongo container] `= 1.01` finds a double 1.01 and a Decimal128 `1.01`; `= 12345678901234567.89`
  finds the Decimal128 `12345678901234567.89` but neither the Decimal128 nor the int 12345678901234568, which its
  nearest double equals.
- **SPEC-M1.18** [Mongo container] An empty array sorts before a missing or null value, an array by its least element
  ascending (a field of arrays is not supported). On a collection whose default collation ignores case, a column
  declared `fold_case=False` matches `abc` and `ABC` alike, and its list holds one entry for both whose selection finds
  both.
- **SPEC-M1.19** [Mongo container] A word finds a number by its `$toString` text, in the global and the column
  search: `7` finds the ints 7 and 17, the double 7.0 (`7`), a long 2**40 and the double 17.5; `12.50` finds the
  Decimal128 `12.50` and not the double 12.5, `2.5` both; `1E+3` finds the Decimal128 `1E+3`, which `1000` does not;
  `nan` finds NaN, `INF` both infinities and `-inf` the negative one.
- **SPEC-M1.20** [Mongo container] A word finds a date by its day `YYYY-MM-DD` in UTC, in the global and the column
  search: `2024-03` finds 2024-03-05T23:59:59 UTC, `03-05` finds 2023-03-05 too, and no word finds the time of day.
- **SPEC-M1.21** [Mongo container] ColumnControl's `contains` and a column's fixed term on a number column find by
  the number's text, as its column search does (PRD-F45, PRD-F46).
- **SPEC-M1.22** [Mongo container] In a number or a date field a value of another type (a string, an array, a
  sub-document, null, a missing field) has no text: no word finds it, no query fails, and a negated word keeps it
  (PRD-F37), as the negation of a word no number's or date's text can hold keeps every document.
- **SPEC-M1.23** [Mongo container] A stored date after 9999-12-31 is found by `9999-12-31` (PRD-F24), and one before
  0001-01-01 has no text; neither fails a query, though `$dateToString` fails on a year outside 0 to 9999. 0001-01-01
  and 9999-12-31T23:59:59.999 keep their own day.
- **SPEC-J1.1** [Django] `datatables_backend.django` exports `DjangoTable`, built from a model and its columns.
  `fetch_sync(params, queryset)` answers with the rows and the total of the QuerySet as Django evaluates it (through a
  manager that filters, across a forward foreign key, with `%`, `'`, non-ASCII letters and a colon in SQL of the app's
  own, with a `::` cast on PostgreSQL); a QuerySet Django knows is empty (`none()`) is answered with no rows and both
  counts 0; `fetch` answers as `fetch_sync`.
- **SPEC-J1.2** [Django] Every statement of a fetch runs through Django's cursor: inside `atomic()` a fetch sees the
  block's uncommitted write, and Django commits or rolls back the block as it decides; Django's `execute_wrapper`
  sees every statement, and its query log (`CaptureQueriesContext`, as under `DEBUG`) logs each, a search of a date
  column's text included; a database error reaches the app as Django's `DatabaseError`, and the block's write is not
  committed; a recording connection shows that only `cursor()` reaches Django's connection, that the statements only
  read, and that the connection is left as found.
- **SPEC-J1.3** [Django] Over the same rows, the rows, values, filters and orders of every request of the SQL tests'
  set are `SQLTable`'s (a Decimal as a Decimal, a date and a datetime as Python values, a book without an author kept
  across the foreign key's path); rows that tie on the request's order come in the primary key's order; the
  QuerySet's own order (`order_by`) is not used.
- **SPEC-J1.4** [SQLite, PostgreSQL] The reference property: every example's whole answer through `DjangoTable`, over
  the model of the property's table on Django's connection to the same database, equals `SQLTable`'s.
- **SPEC-J1.5** [Django] When the table is built, `SchemaError` names the column and the fix for: a path that is
  unknown or crosses a many-valued relation; a field or an annotation whose values Django converts in Python
  (`from_db_value`, also inherited; a `JSONField`), whose `Cast` named as the fix is answered; a field type with no SQL
  type (`DurationField`, `BinaryField`); an annotation Django cannot select (an unknown field, a field's name); an
  annotation across a many-valued relation that does not aggregate it, alone, beside an aggregate or inside an
  expression, while an aggregate over the relation and an expression across a single-valued one beside it are
  answered as the ORM gives them. An `AsyncTotalStore` raises `TypeError` naming `fetch_sync` and its thread.
- **SPEC-J1.6** [Django] When a request is answered, an argument that is no QuerySet raises `TypeError`, and
  `SchemaError` names the fix for a QuerySet of another model, a sliced, a combined and a `values()` one, and one that
  joins over a many-valued relation (a many-to-many, through a model of its own too, a reverse foreign key, a
  GenericRelation, a FilteredRelation, `extra()` tables) without `distinct()`, which is answered with each row once.
  A QuerySet across a relation that gives each row once (`exclude()` and `Exists()` over a many-to-many, `pk__in` a
  subquery, a one-to-one either way, multi-table inheritance from either side, `select_related` and `defer`, one
  grouped by an aggregate, with a to-many filter, annotation or `alias()` beside it) is answered with the ORM's rows,
  each once, and both counts.
- **SPEC-J1.7** [Django] `max_filtered_count`, `unique_key` and `row_hooks` act as on `SQLTable`.
- **SPEC-J1.8** [Django] One table with a `TotalCache` and an `OptionsCache` keeps the totals and option lists of two
  database aliases apart, and of one alias before and after its database settings change.
- **SPEC-J1.9** [Django PostgreSQL] A Django that runs PostgreSQL on psycopg2 (psycopg 3 not installed) gets the
  answer it gets on psycopg 3, a UUID and a Decimal included, and inside `atomic()` a fetch sees the block's write,
  which is gone once the block rolls back.
