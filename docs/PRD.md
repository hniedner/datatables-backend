# datatables-backend: product requirements

- **Product:** datatables-backend, a read-only Python library that answers DataTables server-side requests from SQL
  (SQLAlchemy 2, async and sync) and OpenSearch, with one request model, one column declaration and one set of
  safety rules for every source.
- **Status:** draft 2, approved by the owner on 2026-11-19; what each revision changed is in `git log docs/PRD.md` and
  the PR that made it. It replaced draft 1 (R1 to R9); the map from draft 1, the changes from it, the closed questions
  and the release criteria for 1.0 are in
  [the PRD of v1.2.0](https://github.com/hniedner/datatables-backend/blob/v1.2.0/docs/PRD.md).
  The first sentence and the priority of a requirement, a goal or non-goal, a public name and an error code change
  only by the owner. A requirement's further clauses, its reason and section 5 change in PR review by the reviewer,
  and the PR body lists each such change for the owner to read. New facts about a database engine go to
  `docs/databases.md`, not into this document.
- **Order of work:** PRD (approved) -> behavioural tests from the outside in -> code by TDD. A test names the
  requirement it checks, and every *must* and *should* of an enforced group is named by a test
  (`scripts/trace_check.py`); section Q is checked in CI and in review.
- **Fact labels:** READ (a document or source read on 2026-11-19), MEASURED (a command run on 2026-11-19), INFERRED
  (reasoning; to be checked before relying on it). A requirement without a label states a decision, not a fact.

## 1. The problem and who has it

[DataTables](https://datatables.net) tables that page, sort and filter on the server send a fixed request: paging,
ordering, a global search, per-column searches and, with the SearchBuilder extension, a tree of AND/OR criteria. Every
Python backend has to turn that request into a query safely. Getting it wrong leads to unbounded result sets, wildcard
injection, errors that echo user input, and sorts or filters on columns the page never exposed.

What exists (READ, researched 2026-11-19):

- `datatables_server` (SpryMedia, the DataTables authors) covers SQL through SQLAlchemy 2 Core with a sync
  `Connection`, including Editor (CRUD), SearchBuilder, SearchPanes and ColumnControl. It has no native async API and
  no search-engine backend.
- No Python library serves DataTables from OpenSearch or Elasticsearch.
- The older SQLAlchemy libraries (`sqlalchemy-datatables`, `datatables`, `sqlalchemy2-datatables`) are unmaintained.

## 2. Users

- **Any DataTables client.** The library answers DataTables' own server-side request, the protocol of 1.10 and later;
  it is tested against the current release of DataTables 3 and of DataTables 2. DataTables is the requirement source:
  its client side defines the search and order semantics a user sees when the same table runs in the browser, and this
  library gives the same answers on the server except where section 5 says. It tests the current major and the one
  before it, and a major leaves once SpryMedia stops releasing it.
- **SvelteDT** ([hniedner/sveltedt](https://github.com/hniedner/sveltedt), public), a frontend that mirrors DataTables.
  Its connection helper (its PRD-B20) speaks the same protocol in the bracketed form, the dotted form or a JSON body,
  and needs no parameter of its own. SvelteDT may add to DataTables' contract where that helps, never breaking it, and
  the library supports both frontends; where the two conflict, DataTables decides.
- **Developers of Python web apps** (FastAPI, Starlette, Flask, Django with SQLAlchemy) who show database or
  search-index data in a table.

## 3. Goals and non-goals

**Goals**

1. One request model and one column declaration for every source; each source is a small backend: SQL through
   SQLAlchemy 2 (async and sync), OpenSearch (async and sync clients), and Elasticsearch behind the same
   contract.
2. A search, filter and order mean the same on every backend, and the same as DataTables' client-side search, except
   where the database decides (section 5). Search by meaning (PRD-F49, PRD-F50) exists only on the tables PRD-D25 names;
   it is not in the `SyncTable` / `AsyncTable` Protocols.
3. Every user mistake is found before the page is queried and answered with a stable code and a fixed text that never
   quotes the input.

**Non-goals**

- Editing (DataTables Editor). `datatables_server` covers it for SQL.
- Rendering HTML or shipping JavaScript.
- Exports, audit logging, authentication and authorisation. These belong to the app. The library gives the app a
  request whose paging it can replace.
- Regular-expression search. A client regex is refused, except the categorical forms of PRD-F16.
- Natural or ICU text ordering in the library ("item2" before "item10", locale-aware ties). Text order is the
  database's collation (PRD-O6): an ordering the library imposed would need per-database collations or extensions,
  which it does not create, and would not be portable across SQLite, PostgreSQL, SQL Server, MySQL and OpenSearch.
- Creating database extensions or collations (e.g. `unaccent`, ICU collations). An app that wants them declares a
  column as an expression (PRD-D10).
- SearchBuilder's array conditions (on columns of array values). Only string, number, date and boolean conditions are
  answered (PRD-F27); a finished array criterion is refused (PRD-P5). An array column has no portable form: SQLite,
  MySQL and SQL Server have no array type, and their JSON functions differ. A refusal keeps real arrays free to add
  later, where answering them as scalars now would fix a meaning the client does not have.
- A backend for a graph database, or for any further engine. The package ships the backends listed in the README and
  keeps each working on every release of its engine that it supports; one more engine is that work again, and graph
  engines share no one query language to plan for. Records that a supported source holds are served as rows whatever
  graph they also form, and a table is linked to a graph view as the guide shows. How an application connects a database
  the package does not ship, with code it maintains itself, is section 4.13.
- Building, tuning or measuring a search index. The app creates its full-text and vector indexes and measures how well
  they find; the library reads them, refuses one it cannot use, and says when an answer may miss the nearest rows.
- Computing embeddings. The app turns text into vectors, for the rows and for the query, with the model it chose; the
  library takes the query's vector as numbers.

## 4. Requirements

Priority: **must** (in 1.0), **should** (in 1.0 unless the owner moves it), **later** (after 1.0).

Ids: `PRD-P` parsing, `PRD-D` column declaration (the server's schema, which every other group reads), `PRD-F`
filtering and search, `PRD-O` ordering, `PRD-C` counts and paging, `PRD-E` errors, `PRD-R` rows and the response,
`PRD-A` API, `PRD-Q` packaging and quality, `PRD-L` Elasticsearch, `PRD-M` MongoDB, `PRD-J` Django, `PRD-X` adapters.
Each id holds one behaviour.

A **request parameter** is one of `draw`, `start`, `length`, `columns`, `order`, `search`, `searchBuilder`,
`searchPanes`, `searchPanes_options` and `searchPanesLast`. A flat key's **first segment** is its text before the first `.`, `[` or `]`.

### 4.1 Parsing (P)

#### PRD-P1

A request is read from a decoded JSON object (nested), or from flat form or query parameters: a mapping, a multi-dict
(anything with `getlist`, every value of a repeated key read), or key-value pairs with repeated `key[]` entries.

- **Reason:** DataTables posts JSON when `ajax.submitAs` is `json` (READ, DataTables 3.1.5 reference) and form or query
  parameters by default; Starlette, Werkzeug and Django hand form data over as multi-dicts.
- **Priority:** must

#### PRD-P2

Flat keys are read in bracket notation (`columns[0][search][value]`), dotted notation (`columns[0].search.value` or
`columns.0.search.value`) or a mix, and every form reads to the same request.

- **Reason:** DataTables sends brackets by default; spring-data-jpa-datatables reads dotted names (READ, its README);
  SvelteDT's helper sends either (its PRD-B20).
- **Priority:** must

#### PRD-P3

A top-level key that is not a request parameter is ignored, in every form: in a JSON body, and as a flat key whose first
segment is not a request parameter (DataTables' cache-buster `_`, an app's own `ajax.data` keys).

- **Reason:** DataTables appends `_` to every request under its default `cache: false` (READ, its 3.1.5 `queryParams`);
  apps add their own keys.
- **Priority:** must

#### PRD-P4

An unknown field under a request parameter is ignored, except as PRD-P5 says.

- **Reason:** Clients add fields over time; an unknown field asks for nothing the library answers.
- **Priority:** must

#### PRD-P5

A filter the library does not answer raises `MalformedRequestError` (PRD-E6) unless it is empty or idle: a
`columns[i][columnControl]` shape PRD-F45 does not answer; a fixed or grouped search PRD-F46 does not answer; a SearchBuilder criterion of
SearchBuilder's `array` type (PRD-D7), which is idle only while unfinished (PRD-F30).

- **Reason:** DataTables omits empty arrays (READ, its 3.1.5 serializer), and ColumnControl sends an idle search on
  every request, counting it active only with a value or the `empty` and `notEmpty` logics (READ, ColumnControl
  2.1.3); dropping an active filter would answer fewer filters than asked, with no sign. The refusal of an array
  criterion names SearchBuilder's array type and the fix: give the column the `searchBuilderType` of the type the
  server declares for it, or remove the condition.
- **Priority:** must

#### PRD-P6

A request whose structure cannot be read (a top-level value that is not an object, a request parameter, or a field under
one, of the wrong type (a `null` `data` excepted, PRD-P21), a flat key that is not text, an object value among flat
keys, keys that collide or leave a gap in an index, an `order` index outside the request's columns (PRD-O1), an
`order[i][dir]` other than exactly `asc` or `desc`, a
SearchBuilder condition outside the 16 the protocol model knows, such as its array condition `without` on a criterion
whose `type` is not `array` (PRD-P5 refuses one that is; a missing or empty condition, or the text `undefined`, is
none: the criterion is unfinished, PRD-F30), a SearchBuilder node that holds both a group's keys and a criterion's)
raises `MalformedRequestError`.

- **Reason:** A structural error is an integration bug, not something the user can change.
- **Priority:** must

#### PRD-P7

A flat key whose first segment is a request parameter must be `[part]` and `.part` segments, a bracket segment holding
no `.`, an index being `0` or ASCII digits not starting with 0, at most 9 digits, and `[]` appending a value, never a
field, except the first segment under `searchPanes`, which is a column's `data` as sent (PRD-F47); any other shape
raises `MalformedRequestError`. The 9-digit rule bounds the indexes in keys; numeric values are bounded by PRD-P10. The
`data` segment may hold dots and be a number (`searchPanes[user.name][0]`, `searchPanes[1][0]`), stays a key as in a
JSON body, and may not hold `[` or `]`, which cannot be told from the key's own; the index rules apply below it.

- **Reason:** A key the parser cannot read must not be half-read; Unicode, leading-zero and over-long indexes once
  crashed the parser (MEASURED). SearchPanes keys a selection by the column's `data` as it is, so a nested-object
  column sends `searchPanes[user.name][0]` and an array-row column `searchPanes[1][0]` (RUN on DataTables 3.1.6 and
  2.3.8, decision 020).
- **Priority:** must

#### PRD-P8

A paging number or an order index that is not an integer raises `MalformedRequestError`; a JSON `true` or `false` is not
an integer. An integer is a JSON integer or ASCII digits with an optional minus; a number with a fraction (even a zero
one) and text with a space, a plus sign, an exponent or non-ASCII digits are not.

- **Reason:** Paging must be exact; a boolean read as 1 or 0 would page or sort as nobody asked. DataTables writes
  `String(n)` and `String(bool)` in a form, and JSON numbers and booleans under `submitAs: 'json'` (READ, 3.1.5,
  dataTables.mjs:884-890, :5618-5681); a lax reader would read a loose spelling as a value nobody sent.
- **Priority:** must

#### PRD-P9

A negative `start` or `draw` raises `MalformedRequestError`; a `draw` of 0 is accepted.

- **Reason:** No page lies before the first, and no client counts its draws below zero: DataTables starts its counter
  at 0 and sends 1 first (READ, 3.1.6 dataTables.mjs:12214, :5607; 2.3.8 :12216, :4279).
- **Priority:** must

#### PRD-P10

The numeric values are bounded: `start` is accepted up to 2^53-1, and `draw` and `order[i][column]` up to 2^31-1; a
larger value raises `MalformedRequestError`. The indexes in flat keys are bounded by PRD-P7.

- **Reason:** DataTables sends `start` as a JavaScript number (READ, 3.1.6 dataTables.mjs:5658), exact up to 2^53-1;
  the other numbers never need more.
- **Priority:** must

#### PRD-P11

Text in a request parameter that JSON cannot encode (a lone surrogate) raises `MalformedRequestError`.

- **Reason:** No database driver can encode it.
- **Priority:** must

#### PRD-P12

A `MalformedRequestError` message names the request parameter and never the client's key or value; an `order` index
outside the request's columns (PRD-O1) names `order`.

- **Reason:** Client text in messages invites injection into logs and pages.
- **Priority:** must

#### PRD-P13

`length` is between 1 and a configured maximum (default 1000), or `-1` for all rows; any other value raises
`MalformedRequestError`. All rows are answered with every row from `start` when `recordsFiltered` minus `start` is at
most the maximum the request was read with, and otherwise refused with `page_out_of_range` and the real counts
(PRD-C12); they are never cut short, so a bounded filtered count (PRD-C20) refuses them, with the bound as
`recordsFiltered`, from any `start` before the bound. A `DTParams` validated without `parse_request` is held by Pydantic's own validation
to the default maximum, for a page and for all rows alike, and so is the `model_dump()` of one read with another
maximum, validated anew; one that `parse_request` read keeps its length and its maximum when it is validated again. A
key of the request never sets the maximum. A configured maximum that is no whole number of at least 1 raises `TypeError`
or `ValueError` before the request is read. The FastAPI dependency `DataTablesParams` reads with the default
maximum, and `datatables_request_parser(max_length=...)` returns one that reads with another.

- **Reason:** An unbounded page is the first way a table query goes wrong; DataTables' default length menu tops at
  100 (READ, 3.1.6 dataTables.mjs:12421), so 1000 leaves room for a larger choice. DataTables sends `-1` whenever
  paging is off and for an "All" menu entry (READ, 3.1.6 dataTables.mjs:5659), so refusing it left such a table with
  no answer; with paging off, rows past a cut could not be reached, so too many rows are refused, not cut. A route
  that takes `DTParams` as its body is the most natural use of Pydantic, so it gets the same ceiling, not none. A bad
  maximum is the server's mistake: answered as the client's, 0 would refuse every page.
- **Priority:** must

#### PRD-P14

The strings `"true"` and `"false"` read as booleans. So does a JSON boolean; any other value (other text such as `True`,
`yes` or `1`, or a JSON number) raises `MalformedRequestError`.

- **Reason:** Form and query encodings carry only strings. DataTables writes exactly `String(bool)` and, under
  `submitAs: 'json'`, JSON booleans (READ, 3.1.5, dataTables.mjs:884-890); a lax reader would read a loose spelling as
  a value nobody sent.
- **Priority:** must

#### PRD-P15

A request column is the declared column that its `name` names, or else the one its `data` names.

- **Reason:** A page that sets `name` to a declared column sorts and filters by it while the cell shows `data`; any
  other `name` is ignored, so a page's own naming never refuses a request that `data` alone would answer. DataTables
  sends an empty `name` unless the page sets one.
- **Priority:** must

#### PRD-P16

`order[i][column]` indexes the request's own `columns`; an `order[i][name]` beside it is accepted and the index decides.

- **Reason:** DataTables 2 and 3 send both (READ, 3.1.6 dataTables.mjs:5651-5656, 2.3.8 :4326-4331); one rule avoids
  two answers to one request.
- **Priority:** must

#### PRD-P17

The request is validated into typed models (`DTParams`, `DTColumn`, `DTOrder`, `Search`, the recursive SearchBuilder
tree).

- **Reason:** Nothing downstream sees raw input.
- **Priority:** must

#### PRD-P18

A column's `data` may be an object (DataTables' orthogonal data); the column's identity is then its `name`
(PRD-P15). An object
`data` with an empty `name` is a nameless column, handled as PRD-P21 says.

- **Reason:** DataTables sends an object `data` for orthogonal columns; such a column has no other name the server can
  match, and a column nothing filters or sorts needs none.
- **Priority:** must

#### PRD-P19

A request holding no request parameter at all (an empty request, or DataTables 1.9's `sEcho`/`sSearch`/`iDisplayStart`
form) raises `MalformedRequestError`; it is never answered as an empty request.

- **Reason:** An unread request answered unfiltered with `draw` 0 is dropped silently by DataTables.
- **Priority:** must

#### PRD-P20

An integer `columns[i][data]` is read as its decimal text. So is an integer where another parameter names a column's
`data`: a SearchBuilder criterion's `origData` and `searchPanesLast`; a boolean or a fraction there is refused.

- **Reason:** DataTables defaults `data` to the column index, an integer. SearchBuilder and SearchPanes send those
  names as text (RUN, decisions 017 and 020); a client that builds its own request may send the number, and one rule
  for a column's `data` wherever it is named leaves no spelling that finds a column in one place and not another.
- **Priority:** must

#### PRD-P21

A column's `data` of JSON `null` reads as empty text. A nameless column has an empty `name` and a `data` that is empty,
`null`, an object, or the text `function` (how DataTables sends a function `data`) when no declared column has the name
`function`; if one does, the column is that one, as PRD-P15 and PRD-D6 say. The global search skips a nameless column,
and an `order` entry on one is skipped (this wins over PRD-O1); a column search on it with a value or a non-empty
`multi_values` list is refused with `invalid_filter` (PRD-E1), as on an undeclared name (PRD-D6, PRD-F41); a
SearchBuilder criterion with no column adds nothing (PRD-F30).

- **Reason:** DataTables sends `data: null` for a column that only renders (JSON `null`; a form request leaves the value
  empty), and sends its default order `[[0, 'asc']]` whatever `orderable` says (READ, DataTables 3.1.5 `dataTables.mjs`:
  a function `data` sent as the text `function` at :5619-5622 and :5628, which would otherwise be an undeclared name
  refusing every global search; the default at :12404, `sortFlatten` at :4794-4836), so a table whose first column only
  renders would be refused on its first request. DataTables' own client sorts such a column by its rendered output or
  its `sort` key (READ, `dataGet` at :7994), which the server does not have: the server holds no value to sort such a
  column by, so the entry is dropped and the remaining order and PRD-O3's tie-breaker decide. A search on a nameless
  column names nothing the server holds, which the user can change.
- **Priority:** must

#### PRD-P22

A request of more than 1,024 columns, or of more than 32,768 values under its request parameters (each object, list
and value at any depth counting one; a tuple from a caller in the process counts as a list), raises
`MalformedRequestError` before a model is built for any part of it. A flat request is counted first, before its keys
are put together, by the segments of its keys under a request parameter that each could build an object or a value
and by every value a key holds, each pair counting at least one; a flat key of more than 64 segments, or longer than
1,024 characters (checked before it is split), raises `MalformedRequestError` too. Reading a request then costs at
most a constant times its size in bytes (the amplification property, `tests/test_intake_property.py`); the size
itself is the server's or the proxy's to bound.

- **Reason:** Each column, order entry, criterion and selection is read into a model, and without a bound memory grew
  about 600 times the size of a JSON body (a 40 KB body of empty columns held 24 MB; MEASURED with `tracemalloc`). The
  bounds leave room for the widest request the other bounds answer: PRD-C17 lets one global-search word cover 960
  columns, and 1,024 columns as DataTables 3.1.8 sends them with a ColumnControl search and a one-entry list on each,
  ordered by each, are 16,388 values (counted from the example's capture), so a list of several entries still fits.
  The example's captured keys hold at most 5 segments (a SearchBuilder criterion's value at one level); each level
  of PRD-F38's 8 adds two, so DataTables' deepest key holds about 19. A key that is not a request parameter is not
  counted, as it is not read (PRD-P3).
- **Priority:** must

### 4.2 Column declaration (D)

#### PRD-D1

The server declares the table's columns, each with the name the client uses. A table declares at least one column, and
no two share a name; constructing one otherwise raises `SchemaError`. A request may name any subset of the declared
columns, in any order, or none; each row carries every declared column (PRD-R1).

- **Reason:** The server, not the client, decides what exists; the name keys the request and each response row.
- **Priority:** must

#### PRD-D2

A column may name the backend field it reads when that differs from the client's name. On a SQL source, a column whose
field the source lacks raises `SchemaError` when the table is built, never an answer to a request.

- **Reason:** Client names need not reveal the schema.
- **Priority:** must

#### PRD-D3

A column declares a value type: string, number, date or boolean.

- **Reason:** The type decides how a value is matched (PRD-D7).
- **Priority:** must

#### PRD-D4

A column declares whether it is searchable.

- **Reason:** Some columns must not be searched.
- **Priority:** must

#### PRD-D5

A column declares whether it is orderable.

- **Reason:** Some columns must not be sorted.
- **Priority:** must

#### PRD-D6

Any name the request uses to search, filter or order on (column searches, the global search, `order`, every
SearchBuilder `origData`) must be a declared name; otherwise the request is refused (PRD-E1). The exceptions: the global
search leaves out every undeclared column, and a column search on one counts only with a value or a non-empty
`multi_values` list (PRD-F41); an order entry the request marks unorderable on an undeclared name is skipped (PRD-O1);
the global search and `order` skip a nameless column (PRD-P21); a SearchBuilder criterion with no column adds nothing
(PRD-F30). A SearchBuilder `origData` names the first request column whose `data` it equals, resolved as PRD-P15 says;
with no such column it is a name itself.

- **Reason:** A backend field never becomes reachable just because the client names it.
- **Priority:** must

#### PRD-D7

The declared type decides how a criterion is built; the client's SearchBuilder `type` never changes it. A finished
criterion whose `type` is `array` is refused (PRD-P5), as SearchBuilder then means the column's values as a list.

- **Reason:** A wrong client type cannot change how a value is matched. An array criterion answered by the declared
  type would match the cell as one value, not as the list the client means; section 3 says why arrays are not
  answered.
- **Priority:** must

#### PRD-D8

SQL infers the type from the column when none is declared (a SQLAlchemy `Boolean`, SQL Server `BIT` included, is
boolean; a MySQL `TINYINT(1)` read by reflection is a number, so a boolean there is declared boolean; an interval is a
string, though SQLAlchemy's `Interval` stores a date-time where the database has no interval type); OpenSearch
defaults to string, and a field with a boolean mapping is declared boolean: a request is answered from the declaration
alone, and the mapping is read only by the start-up check.

The start-up check is `SearchTable.check_mapping(client)` (`check_mapping_sync` for a sync client). It is optional and
nothing else depends on it. One `_field_caps` call reads the type of every field that a filter, an order or the key
reaches, and one `SchemaError` lists every column whose field does not fit, with the declaration that does:

- a type the declaration does not read, such as a plain `Column` on a `keyword` field, a `date` or `boolean` field
  declared a string, or a number kind that is not the field's (a `wildcard` field is read as a `keyword` one);
- a `text+keyword` column whose field has no `keyword` sub-field;
- a field that is not mapped, or that is mapped as two types across the indices;
- a field that is not indexed and that a filter of a string column reaches, or a field that is neither indexed nor has
  doc values and that a filter of any other column reaches;
- a field without doc values, or a `wildcard` field, that an order or the key sorts by, or that a column's option list
  reads (PRD-R8).

A column that only shows its field is not checked, and an index pattern that matches no index raises. When the server
refuses the call because the user lacks `indices:data/read/field_caps`, the check returns False and logs one warning
that names the index and that privilege (on Elasticsearch, its index privilege `view_index_metadata` or `read`); it
returns True when the mapping fits. Any other failure of the call raises.

- **Reason:** Most SQL columns carry their type; an index mapping is not read at request time, and a user allowed to
  search may not be allowed to read it (the `search` action group lacks `indices:data/read/field_caps`, MEASURED
  2026-11-29, `docs/decisions/013-the-mapping-check.md`), so the check finds a mismatch at start-up when it can and
  never stops a table from answering. A `wildcard` field answers every search of a keyword column, but OpenSearch
  3.10.0 sorts it descending in ascending order; a field that is not indexed answers a number, date or boolean filter
  from its doc values, but a string column's substring search finds nothing on it (MEASURED 2026-11-30 on 3.10.0 and
  2.19.7, decision 013). A `terms` aggregation on a `wildcard` field returns wrong buckets (READ, OpenSearch issue
  22992, open on 2026-11-30), so an option list read from one would be wrong. SQLAlchemy's `mssql.BIT`
  is a subclass of `Boolean`, and `mysql.TINYINT` one of `Integer`, not of `Boolean` (MEASURED, SQLAlchemy 2.1.9); that
  reflection gives a `TINYINT(1)` column `TINYINT` is INFERRED.
- **Priority:** must

#### PRD-D9

A column may declare a hook that transforms a search value before it reaches the query (e.g. to encrypt or encode it as
stored).

- **Reason:** Some columns are stored transformed; the user still types the plain value.
- **Priority:** must

#### PRD-D10

A SQL column may be declared as an expression over the source (e.g. `unaccent(name)` or a `COLLATE` clause), searched
and ordered like any column.

- **Reason:** Accent folding and collation follow the database (PRD-F10, PRD-O6); an app that wants more uses its
  database's means.
- **Priority:** should

#### PRD-D11

A table whose source has no primary key (every OpenSearch index; a SQL join or subquery without one) declares a unique
key; constructing it without one raises `SchemaError`. The key is `unique_key`, the name of a declared column or a tuple
of names for a composite key, and it replaces the primary key as the tie-breaker when declared. An OpenSearch key must
be sortable (not analysed text only). On SQL, without `unique_key` a source must have a primary key, and a subquery
must select every primary-key column of each table it reads (in a join too, and in a `WHERE` or a scalar subquery),
an alias of a table on the path its rows come from counting as a table of its own (a self-join); otherwise constructing it raises `SchemaError`, as it
does for a source whose rows come from a `UNION` (or other compound select), whose reported key another branch can
repeat, or that reads a table-valued function or a `VALUES` list, which have no key. `_id` cannot be the key: OpenSearch deprecates
sorting on it; a declared `Column('_id')` shows the document id and is neither searchable nor orderable.

- **Reason:** The tie-breaker of PRD-O3 must be unique; the first column of a join is not. A declared column is read
  with the type and sort field the table already knows; a bare field name would need the mapping read.
- **Priority:** must

#### PRD-D12

In the global search, a column with a search-value hook (PRD-D9) takes no part in per-word matching: a row matches when
its other columns satisfy the smart search, or when the hooked column equals the whole search text, trimmed and
transformed once. `!word` ignores hooked columns, in that a negated word never excludes a row by one, and blank text
adds nothing. Text whose every token adds nothing under PRD-F6 adds nothing here either; text with a word, a negated one
included, is compared whole. When every searchable column is hooked, the equality alone decides, and PRD-F13 does not
apply. Trimmed means leading and trailing Unicode White_Space removed; PRD-F7's line-break rewriting does not apply to
the whole text, which is an exact value; PRD-F14's 255-code-point bound applies to the raw text, before trimming; its
16-word cap is lifted only when every searchable column is hooked, and otherwise refuses the whole request.

- **Reason:** A transformed (e.g. encrypted) value cannot be matched word by word or as a substring; the whole text is
  what a user types to find one value. Owner's decision of 2026-11-19.
- **Priority:** must

#### PRD-D13

An OpenSearch string column's kind is `keyword`, `text+keyword` (the default, the mapping OpenSearch's dynamic mapping
gives a string, with the keyword field `<field>.keyword`) or text-only; the keyword field is used for sorting and exact
matches.

A `text` kind raises `SchemaError` on a column that reads the document id, and on a column declared `searchable=False`
and `orderable=False` that is not in `unique_key`: no string field of such a column is read. On the key, and on an
unsearchable column with the default `orderable`, it stays, since it picks the field the column is sorted by.

- **Reason:** The backend never reads the index mapping at request time (PRD-D8, PRD-A3), so the sort (PRD-O5, PRD-O7)
  and exact-match (PRD-F16, PRD-F20, PRD-F27, PRD-D19) rules need the field kinds declared.
- **Priority:** must

#### PRD-D14

A column with a search-value hook must be of string type; declaring a hook on another type raises `SchemaError`.

A hook on a column declared `searchable=False`, or on the OpenSearch document id, raises `SchemaError` too: no search
reaches such a column, so the hook would never run.

- **Reason:** The hook transforms text the user types.
- **Priority:** must

#### PRD-D15

A categorical filter or `multi_values` list on a hooked column transforms each value and matches by equality.

The hook's result reaches the query as it is, in a list as in every other equality on the column: SQL binds it, and
OpenSearch sends it as its JSON value, so the hook returns a value as the field holds it.

- **Reason:** Each value is stored transformed.
- **Priority:** must

#### PRD-D16

An empty alternative on a hooked column is not transformed; it means empty, as PRD-F26 defines it.

- **Reason:** "Empty" is a property of the stored value, not text to transform.
- **Priority:** must

#### PRD-D17

A column search on a hooked column compares the whole search text, trimmed and transformed once, by equality, with no
smart-search grammar; trimming and PRD-F7 apply as PRD-D12 says, and so does PRD-F14's 255-code-point bound on the raw
text, with no word cap on the hooked column's own column search.

- **Reason:** As PRD-D12: a transformed value matches only as a whole. Owner's decision of 2026-11-19.
- **Priority:** must

#### PRD-D18

On a hooked column, SearchBuilder answers `=`, `!=`, `null` and `!null`; any other condition is refused with
`invalid_filter`.

- **Reason:** `null` and `!null` need no value, and equality compares the transformed whole; a range or substring of a
  transformed value means nothing. Owner's decision of 2026-11-19.
- **Priority:** must

#### PRD-D19

On a text-only OpenSearch string column (PRD-D13), a categorical filter, a `multi_values` list and the SearchBuilder
conditions `=`, `!=`, `starts`, `!starts`, `ends` and `!ends` are refused with `invalid_filter`, except a categorical
filter or `multi_values` list of only empty entries, which means empty (PRD-F20) and is answered; beyond that the
analysed smart search (global and column), `contains`, `!contains` and `null`/`!null` are answered. A hooked column
cannot be text-only (PRD-D20).

- **Reason:** Exact, prefix and suffix matches need the unanalysed form, which a text-only column does not have;
  answering them on analysed tokens would return different rows than asked. `contains` is the phrase of the words, as
  PRD-F11 says.
- **Priority:** must

#### PRD-D20

A hooked OpenSearch column (PRD-D9) must have a keyword field (`keyword` or `text+keyword`, PRD-D13); declaring a hook
on a text-only column raises `SchemaError` at construction.

- **Reason:** A hooked column compares by equality (PRD-D12, PRD-D15, PRD-D17, PRD-D18), which a text-only column cannot
  answer (PRD-D19); refusing the declaration leaves no request without a defined answer.
- **Priority:** must

#### PRD-D21

A string column can be declared with `fold_case=False`. Its exact matches (`=`, `!=`, categorical filters,
`multi_values`) are then compared as sent: a plain comparison in SQL and a plain `term`/`terms` query on OpenSearch, so
the result follows the column's collation or the field's mapping. The default is `fold_case=True` (PRD-F9). Searches are
not affected. A SearchPanes selection is compared as sent whatever `fold_case` says (PRD-F47).

- **Reason:** A folded comparison cannot use a plain index on the column; the library must not make a consumer change
  their database schema to keep an exact filter fast. Owner's decision of 2026-11-21.
- **Priority:** must

#### PRD-D22

On SQL, a declared type that does not fit the column's SQL type raises `SchemaError` naming the column when the table is
constructed: a string column declared `number`, `date` or `boolean`; a date or date-time column declared `number`; a
boolean column declared `number` or `date`; an interval column declared `number` or `date`; and a number column
declared `date`. A string column is one of a string type or an `Enum`; a date column one of a date or date-time type;
an interval column one of SQLAlchemy's `Interval` or PostgreSQL's `INTERVAL`, and no date column; a number column one
of an integer, a numeric or a float type; any other `TypeDecorator` is judged by the type it stores. The message names
the fix: a boolean column is declared `boolean` (which takes 1 and 0 too), or cast to an integer and declared
`number`; a number column is declared `number`, or an expression that yields a date from it is declared `date`; an
interval column is left undeclared or declared `string` (and `searchable=False` if a search on its text would
mislead), or read through an expression that yields a number from it (such as its seconds), declared `number`. Every other declaration constructs as
before, an integer or a boolean column declared `string` and an integer column declared `boolean` included, and so
does a column whose SQL type is none of these (an expression without a type, a `Uuid`, a `JSON`), except a `type`
outside the four, which raises `SchemaError` when the table is built (PRD-D23). On OpenSearch a mismatch is found by the
start-up check (PRD-D8).

- **Reason:** Such a column is answered differently on each database or fails on the server (MEASURED 2026-11-24: `=` 5
  on text finds '5' on SQLite, '5', '05' and '5.0' on MySQL, and is an operator error on PostgreSQL; a boolean column
  compared with a number is refused by PostgreSQL and SQL Server and answered by SQLite, MEASURED 2026-11-24 on CI's
  SQL jobs, commit 641a097); the
  mistake is found at start-up, not by a user.
- **Priority:** must

#### PRD-D23

An OpenSearch number column declares its field's number kind, and a number that OpenSearch refuses for that kind is
refused with `invalid_number` before the query.

The kind is `IndexColumn(..., type='number', number=...)`, the field's mapping type: `byte`, `short`, `integer`, `long`,
`unsigned_long`, `float`, `half_float`, `double` or `scaled_float`. A number is checked as the request sends it, and the
refusal names the field type and its range and the fix, never the value. Each kind is refused where OpenSearch refuses
it (MEASURED 2026-11-25, `docs/decisions/011-opensearch-number-kinds.md`; that a `half_float` field reads a float first
was MEASURED by CI on 2026-11-28 UTC,
`test_a_declared_kind_refuses_where_the_server_does_and_answers_where_it_answers`): `integer` outside -2147483648 and
2147483647, `long` outside 64 bits, `unsigned_long` outside 0 and 2^64-1, `float` and `half_float` where a number rounds
to infinity in their format (about 3.4e38 and 65520; a `half_float` field reads a number as a 32-bit float first).
`byte` and `short` carry the `integer` bounds: OpenSearch answers 128 on a `byte` and 40000 on a `short`, so the library
follows the engine and SQL's 16-bit bound for a `SmallInteger` does not apply there. A `double` or `scaled_float` field
refuses no finite number, so a column that declares `double`, or `scaled_float` without a factor, is checked by the
floor alone.
A `scaled_float` clamps a number whose scaled value passes ±2^63 to the field's extremes. A column that declares
the field's factor, `IndexColumn(..., number='scaled_float', scaling_factor=...)`, refuses such a number with
`invalid_number`. Without the factor the number is sent, since the factor lives in the mapping, which no request
reads and `_field_caps` does not report (PRD-D8). A `scaling_factor` on another kind, or one that is no positive
finite number, raises `SchemaError` when the table is built. The floor every number column has is at most 255 characters (PRD-F14) and
finite as a double (PRD-F25). A searchable number column that declares no kind, a plain `Column` included, raises
`SchemaError` when the table is built, naming the column, the kinds and the fix: write the field's mapping type. A
column declared `searchable=False` or one that reads the document id needs none. `number=` on a column that is no number
column raises `SchemaError` when the table is built, and so does a `number=`, `text=` or `type=` outside its accepted
values, naming the column, what was written and the accepted values; so does a `number=` on a column declared
`searchable=False` or on a column that reads the document id, which no filter reaches, but for a whole-number kind
on a unique key of one column, which a ranked list's keys are checked against (PRD-F48). A kind that is not the field's is found by the start-up check (PRD-D8).

- **Reason:** A number the field refuses fails the whole request with the client's error, where PRD-E7 wants a user's
  mistake answered before the query; it also wrongly answers `-1` in a list on an `unsigned_long`, which OpenSearch reads
  as 2^64-1. The names are the mapping's own, so the rule stays "write your field's type". The kind is required, since
  a column without it fails in the same way (#285).
- **Priority:** must

#### PRD-D24

A column declared `many=True` reads a field that holds several values, and a filter on it matches a row when any of
them matches.

Only `MongoTable` takes it; `SQLTable` and `SearchTable` raise `SchemaError` for it when the table is built. The field
holds an array of scalars, and a scalar counts as an array of one. A word, `contains`, `starts`, `ends`, `=` and a list
match a row when one element matches; a negation keeps a row none of whose elements match, a missing field included
(PRD-F37); a range (`<`, `between`, a day's span) holds when one element meets every bound. "Empty" (PRD-F26) is a
missing or null field, `[]`, or an array whose every element is empty. Only a string column of several values takes part
in the global search and is searched as text; a number or a date one takes one value in a column search, matched by an
element. Such a column is not orderable, and `orderable=True` on it raises `SchemaError`. Its option lists (PRD-R8) have
one entry per distinct element that is not empty, and an entry's count is the number of rows its selection finds: an
element is counted once per row, numbers merged as on a column of one value; the empty entry is the rows that are empty
as above, and the counts of the entries can add up to more than the number of rows. Its row value is always a list: a scalar
becomes a list of one, a missing or null value `[]`. A path through an array of sub-documents and an array of arrays are
not supported.

- **Reason:** A field of several values is common in MongoDB, and matching any element is how MongoDB itself reads a
  filter on an array; declared, it is answered alike on every path instead of element by element by accident. MongoDB
  orders an array by its least or greatest element and `[]` before a missing value, which breaks PRD-O2, so the column
  is not sorted by. A list entry counts rows, as a SearchPanes count is the rows a selection finds. One row shape per
  column lets a client join it in its `render`.
- **Priority:** should

#### PRD-D25

A table may declare one vector column, with its dimensions and its distance, that a query vector is compared with.

The declaration is `VectorSearch(field, dimensions, *, distance='cosine', top_k=100, max_exact_rows=None,
extension_schema=None, vector_type='vector', distance_column=None, candidates=None)`, passed as `vector_search=`. `SQLTable` takes it on PostgreSQL with
pgvector 0.8.0 or later (`docs/databases.md` gives the versions tested and pgvector's bounds), and `DjangoTable` over
it, on SQLite with the sqlite-vec extension, which the app loads on each connection, over a BLOB column of
`dimensions` float32 values, and on DuckDB 1.1 or later over a list or an array of FLOAT or DOUBLE (`FLOAT[]`,
`FLOAT[n]`, `DOUBLE[]`, `DOUBLE[n]`), computed in FLOAT by its core functions, and on Oracle Database 23.4 or later
through python-oracledb over a dense `VECTOR` column of FLOAT32 values of `dimensions`, fixed or flexible
(`VECTOR(n, FLOAT32)`, `VECTOR(*, *)`), computed by `VECTOR_DISTANCE`, and on MariaDB 11.7 or later, named by
SQLAlchemy's `mariadb` dialect or by its `mysql` one on a MariaDB server, over a `VECTOR(dimensions)` column, computed
by `VEC_DISTANCE_COSINE` and `VEC_DISTANCE_EUCLIDEAN`, and on SQL Server 2025 or later (or Azure SQL, or SQL database in Fabric) over a
`VECTOR(dimensions)` column of float32 values, computed by `VECTOR_DISTANCE`; `SearchTable` takes it on OpenSearch and
Elasticsearch, and `MongoTable` has none. `field` is the
source's name for the vector column, as `Column.field` names a column's (it is never shown), and a source without it
raises `SchemaError` when the table is built; `dimensions` is the vector's length, a whole number from 1 to 16,000,
declared, so nothing is read from the database per request. `distance` is `'cosine'`, `'l2'` or `'inner_product'`, the
library's names for pgvector's `<=>`, `<->` and `<#>`. `top_k` is the most rows one request ranks, a whole number from 1
to 1,000. `max_exact_rows` is the most rows a request may match for its nearest rows to be exact at once (PRD-C21); `None`, the
default, means 10,000 and lets a filtered request above it be answered as PRD-C21 says; any other value is a whole number of at least `top_k` and on PostgreSQL the only bound. On Elasticsearch it is the most vectors a request with a filter is answered exactly for (PRD-C21). `extension_schema` is the schema pgvector
is installed in; `None`, the default, lets the search_path find it, and a schema set qualifies the distance operator and
the vector type in every statement. `vector_type` is pgvector's type the distance is computed in: `'vector'`, the
default, or `'halfvec'` for a `halfvec` column or for a `vector` column under a `halfvec(dimensions)` expression index;
under `'halfvec'` both the column and the query vector are cast to `halfvec(dimensions)`, the one form that serves both.
`distance_column` names a row field, not a source column, under which every row of every answer carries its distance
to the query vector as `distance` defines it (the cosine distance, the L2 distance, the inner product negated), a
`float`; it is `None` for a request without a query vector, for a row without a usable vector, and for a distance that
is no finite number. A row only a query text's half found carries its distance too (PRD-F50). The field is read for the
page's rows by one more statement after the page's, run only for a request with a query vector on a table that
declares such fields (a row deleted or left without a vector between the two shows `None`, one embedded again its new
distance), is no declared column (it is never searched or ordered by, PRD-D6), and a name a
declared column has raises `SchemaError` when the table is built; `DjangoTable` takes it as `SQLTable` does, and
`SearchTable` as the paragraph on the engines below says.
A declaration can set how many neighbours a search engine is asked for in a nearest-documents search; unset, the library
chooses (PRD-C21). `candidates` is a whole number from `top_k` to 10,000, and `None` by default: each shard is asked for so many
in every such search, with a filter and without: on OpenSearch it is the `k`, on Elasticsearch the `k` and the `num_candidates`, and there it also ends the exact
answers to requests with a filter, unless `max_exact_rows` is set beside it (PRD-C21). `SQLTable` and
`DjangoTable` raise `ValueError` for it when they are built.
A declaration that breaks one of these rules, or names an empty `field` or `extension_schema`, raises `TypeError` or
`ValueError` when it is built. A `fetch` with a query vector on another dialect raises `SchemaError` before any query,
naming PostgreSQL with pgvector, SQLite with sqlite-vec, DuckDB, Oracle, MariaDB and SQL Server 2025, after the app's mistakes of PRD-F49, so that an app's own
tests find those on any database. On SQLite, where the dialect is known only at the request, `extension_schema`,
`vector_type='halfvec'` and `distance='inner_product'` (sqlite-vec has no inner product) raise `SchemaError` there,
before any query, naming what to change; child vectors (PRD-D26) and a query text (PRD-F50) run there as on
PostgreSQL, and `DjangoTable` on any database but PostgreSQL raises, before any query, after the mistakes of the vector
itself (a unique key of several columns is refused only where a search by meaning runs). On DuckDB `extension_schema`
and `vector_type='halfvec'` raise `SchemaError` in the same way; every distance runs there, and so do child vectors,
a query text and the row fields. On Oracle the same two raise `SchemaError` in the same way, and so does a table on
SQLAlchemy's cx_Oracle dialect, naming python-oracledb, whose native bind of the query vector the query needs; every
distance runs there (`'inner_product'` as Oracle's `DOT`, the inner product negated), and so do child vectors, a query
text and the row fields. On MariaDB `extension_schema`, `vector_type='halfvec'` and `distance='inner_product'` (MariaDB
has no inner product) raise `SchemaError` in the same way; on SQLAlchemy's `mysql` dialect, whose first connection
tells a MariaDB server from MySQL, a request with a query vector opens the connection before it decides, and on MySQL
it raises as on any other dialect. Cosine and l2 run there, and so do child vectors, a query text and the row fields.
On SQL Server `extension_schema`, `vector_type='halfvec'` and more than 1,998 `dimensions` (the most a `VECTOR` holds)
raise `SchemaError` in the same way, before any statement; a server without vectors (SQL Server 2022 and earlier)
raises `SchemaError` naming SQL Server 2025 before any statement reads the table, known by what the server is, not by
its release alone (Azure SQL reports release 12 and has vectors): a release of 17 or later, which the connection tells,
needs no statement, any other server is asked its edition once for each engine, and one that is no SQL Server of an
older release (Azure SQL, Fabric) answers for itself. Every distance runs there (`'inner_product'` as SQL
Server's `dot`, the inner product negated), and so do child vectors, a query text and the row fields.
A stored value that is no
vector of `dimensions` float32 values (another length, a number, a text that is no
JSON array of `dimensions` numbers) fails in the database for a request whose filters keep its row, with the
extension's own error, unwrapped; a JSON array text of `dimensions` numbers is read as a vector. A
column of other dimensions or of a type `vector_type` does not take (a `halfvec` column under `'vector'` answers, as
pgvector casts the query vector to `halfvec`), or an extension the search_path does not find while `extension_schema` is
unset, fails in the database at the first request, as any schema mistake the source does not show does; the read-only
declaration check reports each. The library needs no pgvector Python package, creates no extension and no index, and
sets no pgvector setting.

On `SearchTable`, `field` is the mapping's name of a `knn_vector` field (OpenSearch) or a `dense_vector` field
(Elasticsearch), and `dimensions` and `distance` are the mapping's: `'cosine'`, `'l2'` and `'inner_product'` are
OpenSearch's spaces `cosinesimil`, `l2` and `innerproduct`, and Elasticsearch's similarities `cosine`, `l2_norm`, and
`max_inner_product` or `dot_product`. A `distance` the mapping contradicts goes unnoticed without the check: the rows come ranked by the mapping's space, but
for those Elasticsearch is asked to score exactly (PRD-C21), which come ranked by the declared distance. A set `extension_schema`,
`vector_type='halfvec'`, a `top_k` above `max_result_window`, or `field` `_id` raises `ValueError` when the table is
built. `max_exact_rows` is Elasticsearch's: the table learns its engine from the client, so on OpenSearch, where the library has no exact side, a set one raises
`SchemaError` for a request with a query vector, before anything is sent, and in the check. The rows are found again by the hit's `_id`, so any
`unique_key` serves, one of several columns included. Which engine a client serves is told by its library
(elasticsearch-py serves Elasticsearch alone), and the nearest-rows query is written in that engine's form.
On `SearchTable` `distance_column` is read by one `script_score` search after the page's, of the page's documents
alone (each index's `_id`s under a `term` on `_index`, as an `_id` repeats across indices) that hold the vector field,
on both engines: its inline Painless script scores each document from its stored vector and the query vector, at least
0 and never NaN (the cosine clamped to [-1, 1] plus 2, 1/(1 + the L2 distance), the inner product as
`max_inner_product` scores it, whatever similarity the mapping names, and 0 for no distance: a stored vector of no
length under cosine, an inner product that is no finite number), and the library reads the distance back from that
score, a single-precision number (#681). A row the search does not answer shows `None`. A cluster that refuses inline scripts fails such a request
with the server's error.

The declaration check is `SQLTable.check_vector_search(source)` (`check_vector_search_sync` for a sync source). It is
optional, and nothing else depends on it; on PostgreSQL it reads only the catalogue and the settings, on SQLite and
DuckDB it reads every row of the table, on Oracle the catalogue and, for a flexible column, every row, and on MariaDB
and SQL Server the catalogue (below). It raises one `SchemaError` that
lists every finding by which a request would raise: another dialect than PostgreSQL, SQLite, DuckDB, Oracle, MariaDB or SQL Server, no pgvector extension or one before
0.8.0, the extension in another schema than `extension_schema` (or, with none declared, in one the search_path does not
find), a vector column that does not exist, is of other dimensions or of a type neither `vector_type` computes over (a
`halfvec` one of other dimensions under `'vector'` is named with the fix `vector_type='halfvec'`), and neither
`hnsw.iterative_scan` nor `ivfflat.iterative_scan` on, whatever `top_k`, the index and the table's size, with the fix
PRD-C21's `SchemaError` gives. It logs one WARNING for each finding that costs speed or leaves something unchecked: no
valid index on the column (right for a table that stays at or below `max_exact_rows`), an index on it under another
operator class (naming the class found and the class needed), an index whose own iterative scan is off while the other's
is on (its short answers are kept), an HNSW index under `hnsw.iterative_scan = strict_order`, pgvector 1.0.0's default,
which cannot give back a nearer row it finds late (the fix `relaxed_order`; #607), a `halfvec` column under `'vector'` (requests answer, as pgvector casts the query
vector to `halfvec`, but an element above 65,504 fails in the database; the fix `vector_type='halfvec'`, and its index
is not checked), a column declared without dimensions (under `'vector'` no index can serve it; its dimensions are not
checked), a table whose source is no `Table` (a join, a select or an alias: its vector column's type and index are not
checked), and one over a view (its index is not checked). The table is looked up as requests read it, in the schema the
connection's `schema_translate_map` gives it. An index serves when its first column is the vector column or, under `'halfvec'`, its
plain cast to `halfvec(dimensions)`, whose type is `vector_type` of `dimensions` under the declared distance's operator class of that
type, without a WHERE clause (a partial index serves only a request whose filters imply it, with `max_exact_rows` unset only above 500,000 rows, and is reported as serving
none); one on another expression of the column than the plain cast (an `l2_normalize(...)` inside it) serves no draw, and is reported like one under another distance. With `max_exact_rows` unset and a `top_k` of at most 100, an index that serves is reported where the 1,000 nearest rows
cannot be read through it (PRD-C21) because the database does not hold the key unique, or because other tables inherit from the table; the WARNING says that such requests are answered exactly, up to 500,000 rows, and for a partitioned table that PostgreSQL holds a key unique there only together with every partition column; the other sources PRD-C21 leaves without step 2 are not reported. The WARNINGs
are logged before the raise. It returns False exactly when it logged a WARNING and True when it found nothing. A table
without `vector_search` raises `TypeError`. `DjangoTable.check_vector_search(queryset)` (`check_vector_search_sync` from
sync code) checks the same on the QuerySet's database, with the same findings, WARNINGs and result: where
`vector_search` names a concrete field of the model itself, its column and indexes are looked up in the model's table; a
forward path, an annotation or a model whose `db_table` is quoted already (Django's way to name a schema) is a source
that is no `Table`, whose type and index are not checked (one WARNING).

On SQLite the check raises `SchemaError` for what the request refuses there (above), for sqlite-vec not loaded on the
connection (`vec_version()` fails), for a vector column the table cannot read, and for the rows whose value is no BLOB
of `dimensions` float32 values, NULL aside: it counts them over the whole table (under child vectors, the child
table), under no base filter, as one such row fails every request that keeps it, and names their number and the
condition that finds them, never a key. It logs no WARNING. `DjangoTable`'s check raises on any database but
PostgreSQL, as its requests do.
On DuckDB the check raises the same way for what the request refuses there, for a vector column the table lacks or
whose type is no list or array of FLOAT or DOUBLE (an array of another length included), and for the rows whose value
is no vector of `dimensions` numbers FLOAT holds (a list of another length, a NULL element, a DOUBLE beyond FLOAT's
range), counted over the whole table with the condition that finds them; such a value fails a request that keeps its
row with DuckDB's own error, unwrapped. On Oracle the check raises the same way for what the request refuses there, for
a vector column the table lacks in the schema a request reads it in (the declared one, else the session's current
schema, each name as Oracle stores it, a name that is a synonym followed to the table it names, as a request reads
it: the schema's private synonym first, then for a name without a schema a PUBLIC one), and for one that is no dense
`VECTOR` of FLOAT32 values of `dimensions` (another
type, other dimensions, another format, sparse), read from `ALL_TAB_COLUMNS`; where the column is flexible in its
dimensions or its format it counts the values of another length or format over the whole table, with the condition
that finds them, as such a value fails a request that keeps its row with Oracle's own error, unwrapped. A source that
is no `Table` is not checked there (one WARNING). Where the table sets `max_exact_rows`, but not under child vectors, one
WARNING tells of a column on which `ALL_INDEXES` shows no valid, visible HNSW index, or that the table is a view, whose
index is not checked; neither an index's distance nor whether it is loaded is read. On MariaDB the check raises the same way for what the request refuses
there, for a vector column the table lacks in the database a request reads it in (the declared schema, else
`DATABASE()`, a table's and a database's name compared as `lower_case_table_names` stores them, a column's in any case),
and for one that is no `VECTOR` of `dimensions` (another type, or other dimensions, whose every distance MariaDB gives
as NULL, so that a request answers no row), read from `information_schema.COLUMNS`; it counts no value, as MariaDB
refuses NaN, infinity and another length when it stores one. A source that is no `Table` is not checked there (one
WARNING). On SQL Server the check raises the same way for what the request refuses there, for a server without vectors
(naming SQL Server 2025), for a vector column the table lacks (the table resolved by `OBJECT_ID` as a request resolves
its name, in the schema the connection's `schema_translate_map` gives it, a synonym followed to its table, and read in
the catalogue of the database that holds it), and for one that is no `VECTOR` of `dimensions` float32 values (another type, other dimensions, the
preview's float16), read from `sys.columns`; it counts no value, as SQL Server refuses NaN, infinity and another
length when it stores one. A source that is no `Table`, and a table of a linked server, is not checked there (one
WARNING).

`SearchTable.check_vector_search(client)` (`check_vector_search_sync` with a sync client) reads the vector field's
mapping (on Elasticsearch with its defaults) in every index the table's `index` names, through `indices.get_field_mapping` (the clients
`AsyncVectorMappingClient` and `VectorMappingClient`). It raises one `SchemaError` that lists every finding by which a
request would raise, and every one the mapping contradicts the declaration by, each with the declaration that fits, as
`check_mapping` does (PRD-D8): an `index` that matches no index, a field that is not mapped or not a `knn_vector`, other
dimensions, a `data_type` other than `float`, the `nmslib` engine (which refuses a filter inside the nearest-rows query),
another space than `distance` names (with the `distance=` that fits, or for a space the library has no name for, the
three it takes), and a field mapped two ways across the indices (naming how each index maps it). On Elasticsearch the
findings are a field that is not mapped or not a `dense_vector`, other `dims`, an `element_type` that holds no floats (`byte`, `bit`), a
field mapped `index: false` (no nearest-rows query reaches it), another similarity than `distance` names (with the
`distance=` that fits; `'inner_product'` fits both `max_inner_product` and `dot_product`), and a field mapped two ways.
A refusal of the call (403) logs one WARNING that names the index, as `check_mapping` does, and a mapping that reports
no space or similarity (an OpenSearch field mapped without a space, whose default its mapping does not report, or an
older index that sets it as `index.knn.space_type`) or no dimension (a trained
model's, `model_id`, or an Elasticsearch field whose `dims` the first document sets) logs
a WARNING for each index and each, that `distance` or `dimensions` is not checked. It
returns False exactly when it logged a WARNING and True when it found nothing; a table without `vector_search` raises
`TypeError`. For a `field` whose path holds a dot, the check also reads the type of each object field on the path in
every index, through the client's `field_caps` when it has one (logging that the path is not checked when it has none, or when the server refuses the call), against `nested_vectors` (PRD-D26). On
OpenSearch a nested field on the path without `nested_vectors` naming it, whose requests find no row without an
error, raises, and so does `nested_vectors` naming a field that is not nested, which OpenSearch refuses; on
Elasticsearch, which answers either way, each logs a WARNING. A nested field inside another nested field is not
supported and raises. With `nested_vectors` on OpenSearch the check reads the server's version through the client's
`info()` and logs a WARNING before 3.5.0 (section 5), and one naming why when it cannot read it: a client without
`info()`, a server that does not serve it, a refusal (naming `cluster:monitor/main`) or an answer without a version.
On OpenSearch, while `candidates` is unset, an index whose mapping of the field can have full vectors read again (`mode: on_disk` but at `1x` or `2x`, or a
`compression_level` of `4x` or more but `4x` under `mode: in_memory`, the `sq` encoder at 1, 2 or 4 bits, on `faiss` or `lucene`, or the `flat` method, which OpenSearch compresses unasked) is named at `INFO`, as `datatables_vector_search_candidates`, which does not change the result; a check that raises names none.
On Elasticsearch the check sends one search of no hits with a script's score, which a request with a filter needs (PRD-C21): a cluster that refuses or fails it, or answers it in part, logs one WARNING that names the
setting or the engine's type of the error, and so does a 403. A declaration that sets `candidates` without `max_exact_rows` sends no such search, and an `INFO` record of the same name says that it gives up the exact answers. On OpenSearch
a set `max_exact_rows` is a finding that raises.

- **Reason:** A search by meaning whose vectors live in the table's own database can apply the request's filters inside
  the neighbour search, where a list of keys from outside (PRD-F48) can leave a short page while more rows match further
  down. pgvector is the most used of these engines. A declared length and schema cost no query per request; the defaults
  and the bounds are measured in [decision 029](decisions/029-search-by-meaning.md). Managed services ship pgvector
  0.8.x with both iterative scans off, where a development table at or below `max_exact_rows` works and production above
  it raises; the check, as `check_mapping` does for an index (PRD-D8), fires that at start-up, and it raises only for
  what a request would raise for (agreed with the advisor 2026-12-20, #574). An HNSW index on `vector` stops at 2,000
  dimensions and one on `halfvec` at 4,000, and models of 3,072 are common; the index on a `vector` column is used only
  when the cast names the dimensions (decision 029), and one cast in both draws ranks the exact and the index's rows in
  the same precision (agreed with the advisor 2026-12-20, #576). On the search engines the hits are the nearest rows
  and `_id` their identity, so no key column is checked; the filters inside the nearest-rows query apply before the
  rows are picked, as on SQL (agreed with the advisor 2026-12-20, #577).
- **Priority:** should

#### PRD-D26

A table's vector column may be in a child table that holds any number of vectors per row, and a row's distance is that
of its nearest vector.

The declaration is `ChildVectors(source, parent_key, *, columns=(), unique_key=None)` from
`datatables_backend.sqlalchemy`, passed as `child_vectors=`
to `SQLTable` beside `vector_search` (PRD-D25). `source` is the child table (any `FromClause`), `vector_search`'s
`field` then names its vector column, and `parent_key` names its column that holds the parent row's unique key
(PRD-F49); neither is shown. A child source without `field` or `parent_key`, or a `parent_key` declared as another
kind of key than the unique key (text against a whole number, PRD-F48's kinds), raises `SchemaError` when the table is
built, and `child_vectors` without `vector_search`, a `source` that is no `FromClause`, or an empty `parent_key` raises
`TypeError` or `ValueError`. The child's rows are joined to the rows the base filter, the scope and the request's
filters leave, on `parent_key` equal to the unique key, which is read from the parent's side; no filter applies to the
child's own columns. A row with no child row whose vector is usable takes no part, and `recordsFiltered` counts rows,
never child rows. `max_exact_rows` counts the child rows with a vector the join leaves (PRD-C21): at or below it, the distance of
every one is computed and each row ranked by its nearest; above it, a filtered request is answered from the 1,000
nearest child rows or exactly, as PRD-C21 says, and where the index answers, one nearest-rows query draws `max_exact_rows`
child rows it serves, and the rows among them are ranked by their nearest drawn vector (PRD-O10). When the
drawn child rows hold fewer than `top_k` rows, no second draw runs: a draw of `max_exact_rows` child rows keeps the
rows found and logs `datatables_nearest_rows_short` with `cause` `capped`, and a shorter one is PRD-C21's short answer;
under child vectors that WARNING also gives `drawn`, the number of child rows drawn. On SQLite, DuckDB, Oracle, MariaDB and SQL Server every
child row with a vector the join leaves is measured, at every size (PRD-C21): `max_exact_rows` has no effect, and no
draw is capped.
`check_vector_search` looks the vector column and its index up in the child's table; `docs/differences.md` states the
capped draw.

`columns` are `Column`s of the child, each a row field holding that column of the row's nearest child row with a usable
vector (`distance_column`, PRD-D25, is that child row's distance); every row of every answer carries them, `None` for
a request without a query vector and for a row without a usable vector. A row whose distance is no finite number keeps
them: that child row is the nearest, and only its number is unusable. A tie in distance goes to the lower
`unique_key`, a child column that needs to be unique only among one row's child rows; `None`, the default, takes the child's primary key when it is one column. They are
read for the page's rows once the page is read, the distance of each of their child rows computed once, and each row
ranked once (decision 033). Above `max_exact_rows` on PostgreSQL a row's nearest child row can be one the draw did not
take, so the distance shown can be nearer than the one the row was ranked by, and rows nearest first can show their
distances out of order. A child column is shown, never searched or
ordered by: `searchable` is not read, and `options`, `search_value`, `many` or `orderable=True` raise `ValueError` when
it is declared, as `columns` that hold no `Column` or a `unique_key` that is no `str` raise `TypeError`. A child column
whose name a declared column, another child column or `distance_column` has, a field or a `unique_key` the child
lacks, and child columns beside no `unique_key` and a primary key that is not one column raise `SchemaError` when the
table is built.

On `DjangoTable` the child is named by `vector_search`'s field path, with no declaration of its own:
`VectorSearch('chunks__embedding', 768)`. The path is exactly two parts: a reverse foreign key of the model (the
related model's `ForeignKey` to the model's primary key, or to a parent's whose values it shares under multi-table inheritance, named as a
QuerySet filter names it: its `related_query_name`, else its `related_name`, else the related model's name) and a
vector field in the related model's own table. It is read as `ChildVectors` over the related model's table, its `parent_key` the
foreign key's column, so every rule above holds. A path of any other shape raises `SchemaError` when the table is
built, naming the part of the path and the fix: a many-to-many relation, a `GenericRelation` (whose join would leave
out its content type), a foreign key whose `to_field` names another column than the primary key, a foreign key from
the model to itself, a vector field the related model inherits from another table, or a hop before the reverse
foreign key or after it; so does a `unique_key` other than the primary key beside it, as the rows are joined to their
child rows on the table's key. A reverse one-to-one relation is no child:
its path reads a single value, as any single-valued path does (PRD-D25).
`nearest_child_columns=[Column('chunk_text', field='chunks__text')]` beside such a path declares the child columns
(#682): each `field` is the path's relation and a field of the related model, a tie in distance goes to the related
model's lower primary key, and no `unique_key` is declared. `nearest_child_filter`, a fixed `Q` over the related model,
keeps the child rows the draw ranks and the child row shown alike, so both read one set of child rows. Either beside no
child vectors, columns that are no sequence of `Column`, or a filter that is no `Q` raise `TypeError`; a child column of
another path, a field Django converts in Python, a type the table does not read (`GenericIPAddressField`, `FileField`,
`DurationField`), a related model whose primary key is several columns, and a filter that is no filter of the related
model or crosses a many-valued relation of it raise `SchemaError`, when the table is built. The child vectors are the
related model's table, narrowed by `nearest_child_filter` alone, not by its default manager, which decides the child
texts of PRD-F50's `child_text` (`docs/differences.md`).

On `SearchTable` the child vectors are a `nested` field of the mapping: `nested_vectors='chunks'` names it, and
`vector_search`'s `field` is the vector field's full path in it (`'chunks.embedding'`), a `knn_vector` or a
`dense_vector` as PRD-D25 says. A `field` outside `nested_vectors`, an empty `nested_vectors`, or `nested_vectors`
without `vector_search` raises `TypeError` or `ValueError` when the table is built. The nearest-rows query ranks each
document by its nearest nested vector, with the request's filters inside it, on the document's own fields: on
OpenSearch a `nested` query, scored by the best of the document's vectors, around the `knn` query; on Elasticsearch the
top-level `knn` on the field's path, which ranks so on its own. The engines count documents, not vectors, so a draw
holds `top_k` documents whenever that many match, and none is capped; a document without a nested vector is never
among them. On Elasticsearch `nested_vectors` tells the check what the mapping must hold (PRD-D25), and a request with a filter counts and scores the nested
vectors under it (PRD-C21); where the mapping has no such nested field, the count finds none and the request is answered as without the declaration. `nested_vectors=NestedVectors('chunks', columns=[Column('chunk_text', field='chunks.text')])` from
`datatables_backend.opensearch` (and `datatables_backend.elasticsearch`) names the same field with child columns
(#681): each `field` is the full path under it, as `vector_search`'s is (a `ChildVectors` column names the child's own
column), and the fields search (PRD-D25) reads them from the `_source` of one inner hit of a `nested` query of the
script, scored by the best nested vector, so the nearest; a tie in distance goes to the nested object stored first
(its lower `_nested.offset`), and no `unique_key` is declared. A path that is no `str` or columns that are no
sequence of `Column` raise `TypeError`, and an empty path, a column whose field is not a full path under it, or one
with `options`, `search_value`, `many` or `orderable=True` raise `ValueError`, when it is built; a name a declared
column, another child column or `distance_column` has raises `SchemaError` when the table is built.

- **Reason:** A document split into chunks keeps one vector per chunk, and its best chunk is what makes it relevant.
  Under a filter, the exact grouping of the child rows (each row's nearest) costs less than repeated larger draws up
  to 100,000 child rows, as the planner serves a joined draw above a few hundred rows by a full scan anyway; one draw
  bounded by `max_exact_rows` keeps the cost a client can drive to one nearest-rows query (decision 029, #579, agreed
  with the advisor 2026-12-20). Under a filter PRD-C21's ceiling bounds it.
- **Priority:** should

### 4.3 Filtering and search (F)

#### PRD-F1

The global search is a smart search in which the row is the unit: every word must be found in at least one of the row's
searchable columns, and different words may match different columns. Example: "red 7" finds a row whose colour is red
and whose price is 7.

- **Reason:** DataTables' smart search behaves so (READ, 3.1.6 dataTables.mjs:5884, :1038-1049); a whole-text match in one
  column misses rows a user expects.
- **Priority:** must

#### PRD-F2

A column search is a smart search within that one column: every word must match in it.

- **Reason:** DataTables' column search is the same smart search on that column's text (READ, 3.1.6
  dataTables.mjs:11061-11077, `smart: true` at :5102; 2.3.8 :9652-9680).
- **Priority:** must

#### PRD-F3

Words are separated by spaces. A phrase (PRD-F4) is read only where a word begins (at the start, after a space, or right
after a phrase), and it ends at its closing quote: `"a" "b"x` gives `a`, `b` and `x`; `x"b"y` gives `xby`; `x"a b"`
gives `xa` and `b`; `"a""b"` gives `a` and `b`. Words match in any order, and every word must match.

- **Reason:** DataTables' smart search (READ, its 3.1.5 source: the split pattern at :5924; the examples MEASURED in
  node).
- **Priority:** must

#### PRD-F4

A phrase in straight double quotes, or in curly quotes (U+201C ... U+201D), is one word, which must sit inside one
column. A phrase opened by one kind of quote and closed by the other is one word too, its space kept; in a positive word
its straight quote is removed and its curly quote stays as text (`"a b”` searches `a b”`, `“a b"` searches `“a b`), and
a negated mixed pair keeps its straight quote. Any other straight double quote in a positive word is removed (`5"`
searches `5`; an unclosed `"abc` searches `abc`); a negated word keeps it (`!5"` excludes `5"`). An unclosed curly quote
stays as text.

- **Reason:** DataTables' smart search exactly (READ, DataTables 3.1.5 `dataTables.mjs`: the split pattern
  `!?["\u201C][^"\u201D]+["\u201D]|[^ ]+` at :5924, which also takes a mixed pair; the quote stripping at :5936-5943,
  which needs a matching pair; a negated word recorded at :5948 before `word.replace(/"/g, '')` at :5953 runs on
  positive words; the negated mixed pair MEASURED in node).
- **Priority:** must

#### PRD-F5

`!word` excludes: in the global search, no searchable column of the row contains the word; in a column search, the
column does not contain it. A NULL column contains no word, so it passes `!word` on every backend.

- **Reason:** DataTables' `!`; a SQL `NOT (... LIKE ...)` drops NULL rows unless written for them (MEASURED on SQLite).
- **Priority:** must

#### PRD-F6

`!"phrase"` excludes the phrase; a token that reduces to the empty word (a lone `"`, `"""`, `!""`, `""`, a bare `!`, or
a `!` word that PRD-F35 drops) adds nothing, and so does search text of spaces only: U+0020 and what PRD-F7 counts as
spaces (LF, CR, U+2028, U+2029), in the global search and in a column search on a column of any type, on every backend.
A tab stays a control character (PRD-F15). With `regex: true` a column search of spaces is a categorical value
(PRD-F16): the exact value on a string column, empty on any other.

- **Reason:** DataTables reduces them to an empty word (READ, its 3.1.5 source); a user who types a space must not get
  no rows.
- **Priority:** must

#### PRD-F7

In search text (the global and column searches), LF, CR, U+2028 and U+2029 count as spaces; exact values (categorical,
`multi_values`, SearchBuilder) are never rewritten.

- **Reason:** DataTables turns LF, CR and U+2028 into spaces in the text it searches (READ, 3.1.6 dataTables.mjs:6983;
  any left are removed at :6023), so a search holding one cannot match there; reading it as a space is the nearest answer. U+2029, the
  paragraph separator, is their sibling: pasted text that holds it means a word break. Only search text is read so, so
  this can make a search match and never rewrites an exact value (decision 015).
- **Priority:** must

#### PRD-F8

No other syntax is read: `OR`, `NOT`, `-` and wildcard characters are ordinary text on every backend, OpenSearch
analysed text and SearchBuilder "contains" included.

- **Reason:** One syntax everywhere; a second syntax on one backend conflicts with `!` and surprises users.
- **Priority:** must

#### PRD-F9

Matching is case-insensitive on every backend, a SearchPanes selection excepted (PRD-F47), for searches (global, column, `contains`, `starts`, `ends` and their
negations) and exact matches on string columns (`=`, `!=`, categorical, `multi_values`) alike (boolean values follow
PRD-F43; numbers and dates have no case), also under a case-sensitive collation; SQLite folds ASCII letters only; for a
substring and an exact match OpenSearch folds ASCII letters only on 3.0 and 2.19 and letters outside ASCII too from 3.1
on (PRD-Q14), where a value without a character outside ASCII that has a case (a letter, a circled letter, a Roman
numeral), and a value longer than 255 code points, still fold ASCII letters only; on no version does a substring or an
exact match with `i` find a dotted capital İ; a whole word on an analysed column (`text` or `text+keyword`, PRD-D13)
folds as the field's analyser does; on a column with a search-value hook (PRD-D9, PRD-D17, PRD-D18), and in the exact
matches of a column declared with `fold_case=False` (PRD-D21), whose searches fold as on any column, the library adds no
case folding: the comparison follows the column's collation or the field's mapping. In SQL the library folds a column
whose own SQL type is a string type or an `Enum`; a column with a type of its own (a `TypeDecorator`, SQLAlchemy's
`Uuid`) and an expression declared without a type are compared and searched as sent, but an exact match on a `Uuid`
column sends the UUID its value reads as in any case and spelling Python's `uuid.UUID` reads, and refuses a value that
is no UUID with `invalid_filter` (sent as text, it fails the query where the type stores 32 hex digits, and its case and
dashes would decide the match). So is a value of any filter, a number or a day too, for which a `TypeDecorator`'s
`process_bind_param` raises a `ValueError`, or of which one over a `Uuid` makes no UUID where the database or SQLAlchemy takes only one; any other error of the app's type is raised. A number, boolean, date, time or PostgreSQL `INTERVAL` column declared `string` is
compared as its text, folded as a string column is (SPEC-D22.4), and on PostgreSQL a native `Enum` compared as sent
finds no row for a value that is none of its labels (SPEC-D21.4).

- **Reason:** Case-insensitivity is portable, and `docs/databases.md` records each database's means; SQLite's LIKE
  folds ASCII only (MEASURED: `'ÄPFEL' LIKE '%äpfel%'` is false). On a `term` and a `wildcard` query OpenSearch's
  `case_insensitive` folds ASCII letters only, on every version measured; on a `regexp` query it folds letters
  outside ASCII from 3.1.0 on,
  and not on 3.0.0 or 2.19.7 (MEASURED 2026-11-21 against a stored `ÄPFEL` on 2.19.7 and 3.0.0 to 3.10.0, CI run
  44942700768). So a value of at most 255 code points with a cased character outside ASCII is sent as a case-insensitive
  `regexp`, and every other value as before. The limits of that query form are in section 5. No normalizer is asked of
  the consumer's mapping (owner's decisions of 2026-11-21). The measurements are in
  `docs/decisions/001-opensearch-case-folding-beyond-ascii.md`. Exact matches on string columns are implemented as
  `lower()` on both sides in SQL and as `case_insensitive` `term` or `regexp` queries on OpenSearch, a `terms` list
  becoming a `bool` of them (INFERRED). Owner's decision of 2026-11-19 for exact matches. In SQL an `Enum` column is
  cast to text for the fold and for a search, on every dialect; a type of its own converts and compares values in its
  own way, which a fold would bypass, and an expression is folded once it is given a string type. Owner's decision of
  2026-11-21.
- **Priority:** must

#### PRD-F10

The library applies no accent folding and no dotted/dotless-i folding of its own; whether such letters match is the
column's database collation.

- **Reason:** Not portable without extensions the library does not create (non-goals, PRD-D10).
- **Priority:** must

#### PRD-F11

A word matches as a substring, except on a text-only OpenSearch column, where it is an analysed match (`red` does not
find `reddish`; PRD-D19); LIKE wildcards (`%`, `_`, `[`, `\`) and OpenSearch wildcard characters in it are escaped. The
same holds for the value of a SearchBuilder `contains`, `starts` or `ends`, and of their negations. On analysed text a
word, and a SearchBuilder `contains` value, matches as a phrase of its tokens, so `foo-bar` finds `foo bar` but not
`foo` alone.

- **Reason:** A user's `%` or `*` is text, never a pattern; wildcard injection is a known failure.
- **Priority:** must

#### PRD-F12

Column searches combine with AND, with each other and with the global search. The SearchBuilder tree combines with
them, and with the global search, with AND too.

- **Reason:** DataTables' meaning.
- **Priority:** must

#### PRD-F13

A search over no usable column is refused (PRD-E1), never answered with every row.

- **Reason:** An empty OR silently matching everything hides a mistake.
- **Priority:** must

#### PRD-F14

Search text holds at most 255 code points and 16 words; longer text is refused with `value_too_long`, and text of more
words with `too_many_words`. Words are counted after PRD-F4's split: a quoted phrase is one word, and a token that
reduces to the empty word (a lone `"`, `"""`, `!""`, `""`, a bare `!`, or a `!` word that PRD-F35 drops) is not counted
and adds nothing. The 16-word cap is lifted only where PRD-D12 and PRD-D17 say. The 255-code-point bound is the bound of
every value the client sends, measured on the text as sent (a SearchBuilder value as PRD-F27 reads it), before
trimming and before a hook: a column search, each entry of a `multi_values` list, each alternative of a categorical
filter (PRD-F16), after unescaping and not the raw pattern, and each value a SearchBuilder condition reads (PRD-F36), a
number or a date as well. A value no condition reads, a surplus value or that of `null`, is not measured. The 16-word
cap applies to text that is split into words, not to a list, a SearchBuilder value, or a value read as one number, date
or boolean. A query text is no value the client sends: its bound is PRD-F50's own, and neither bound here applies to it.

- **Reason:** Each word adds a condition per searchable column. DataTables sets no bound on its search box (READ, 3.1.6
  dataTables.mjs:12071-12073), so the server sets one; 255 code points keeps the case-folding `regexp` of PRD-F9
  under OpenSearch's default `index.max_regex_length` (section 5, decision 001).
- **Priority:** must

#### PRD-F15

A value holding a Unicode control character (category Cc) other than LF and CR is refused with `invalid_character`
before any query runs: the global search, a column search, a SearchBuilder value its condition reads (PRD-F36), a
categorical value and a `multi_values` entry alike.

- **Reason:** A NUL truncated a LIKE pattern on SQLite and matched wrong rows (MEASURED); DataTables' client searches
  it (section 5).
- **Priority:** must

#### PRD-F16

A categorical filter is a column search with `regex: true` whose regex is a single value or literal alternatives: `abc`,
`a|b`, `^a$` or `^(a|b)$`, where no value holds an unescaped character of the set `. * + ? | ( ) [ ] { } \ $ ^` (`|` and
the anchors serve only as structure; `-` and `/` are accepted escaped or not; only escapes of PRD-F19's set are read, so
any other backslash escape such as `\d`, `\w` or `\n` is refused under PRD-F18); it matches the values exactly (an IN
list).

- **Reason:** DataTables' multi-select convention, as draft 1 accepted it; a single value sent as plain text would
  silently become a substring match ("red" finding "reddish").
- **Priority:** must

#### PRD-F17

An empty alternative in a categorical filter means empty, as PRD-F26 defines it, at any position: `^(|a)$`, `^(a|)$`,
`^(a||b)$` and `a|`. A filter that holds no value at all means empty alone: `^()$`, `^$` and a bare `|`.

- **Reason:** A frontend's "(empty)" option needs a value to send.
- **Priority:** must

#### PRD-F18

Any other regex, an unescaped metacharacter included, is refused. A global search with `regex: true` whose value is
empty, or reduced to nothing by PRD-F6, is idle, and so is a column search with `regex: true` and an empty value: the
flag has nothing to apply to, and a client configured for regex sends it on every request.

- **Reason:** Regular-expression search is a non-goal. DataTables' manual leaves it to the server: "normally
  server-side processing scripts will not perform regular expression searching for performance reasons on large data
  sets" (READ, datatables.net/manual/server-side). A client's pattern can rarely use an index, and each backend reads its
  own dialect, so one pattern would match different rows on different databases (INFERRED from their documentation).
- **Priority:** must

#### PRD-F19

The recommended form for a sender is `^(v1|v2)$` with each value escaped by DataTables' `util.escapeRegex` set:
`/ . * + ? | ( ) [ ] { } \ $ ^ -`.

- **Reason:** Escaped values carry any text unambiguously (READ, the set in DataTables 3.1.5's source).
- **Priority:** must

#### PRD-F20

A `multi_values` list in a column's search object is accepted as the same exact match; an empty entry means empty, as
PRD-F26 defines it. An entry of only white space is that exact value on a string column, and an empty entry on a
column of any other type; so is such an alternative of a categorical filter.

- **Reason:** An extension that needs no regex escaping, for clients that build the request themselves.
- **Priority:** must

#### PRD-F21

Dates are matched by day: `=`, `<`, `<=`, `>`, `>=` and `between` refer to whole days, for date and datetime columns
alike. For a timezone-aware column the day is its UTC day, on every backend (OpenSearch included). Under a
`TypeDecorator` over a column without a time zone the type says which moment a day's midnight, given without a zone, is; for one that raises for such a moment, the day is that of the moment as stored. A timezone-aware
column is a SQL column whose type carries a time zone (e.g. `DateTime(timezone=True)`), or any OpenSearch date column,
which OpenSearch stores as a UTC instant. On SQLite, in a MySQL `DATETIME` and in the Oracle `DATE` SQLAlchemy creates
for a `DateTime(timezone=True)`, which store no offset, the stored time is read as UTC, so the app must write UTC there:
SQLAlchemy, PyMySQL and python-oracledb drop an aware value's offset without converting it (SQLite and Oracle MEASURED;
PyMySQL INFERRED). python-oracledb drops it for an Oracle `TIMESTAMP WITH TIME ZONE` too, which then stores the
session's zone, so the app writes UTC under a UTC session there. A MySQL `TIMESTAMP` is read through the session
`time_zone`, so it gives the UTC day only when the app sets that zone to `+00:00` (MEASURED by SPEC-F21.12's test on
MySQL and MariaDB). A non-empty categorical value or `multi_values` entry on a date column is a day (`YYYY-MM-DD`) and
matches as `=` does, on every backend; an unreadable one is `invalid_date`; an empty one, or one of only white space,
means empty, as PRD-F26 defines it (PRD-F17, PRD-F20). A day is written `YYYY-MM-DD` in ASCII digits. A time of day may
follow it after a space or a `T` (`HH:MM` or `HH:MM:SS`, the seconds with an optional fraction): it must exist and is
then ignored, since SearchBuilder sends `YYYY-MM-DD HH:mm:ss` for a column of its `moment`, `luxon` or `datetime` type
(READ in its source, not run in a browser). White space around the value is ignored. Any other spelling is
`invalid_date`, among them a digit outside ASCII, `20240305`, a week date, a zone or offset after the time and any other
text after the day.

- **Reason:** A user filters by calendar day, not by instant. The MySQL `TIMESTAMP` behaviour is documented by MySQL and
  MEASURED through the library by the test of SPEC-F21.12. One stated spelling is answered alike on every backend; an
  offset is refused rather than ignored, because the instant it names can fall on another UTC day. The reading and the
  comparison with the earlier behaviour are in docs/decisions/002-how-a-day-and-a-number-are-written.md.
- **Priority:** must

#### PRD-F22

SearchBuilder's "contains" on a date column, a criterion SearchBuilder itself does not send, and a column search on an
OpenSearch date column (other than a categorical filter or `multi_values` list, PRD-F21), take a year, a year-month or a
day (`YYYY`, `YYYY-MM`, `YYYY-MM-DD`) and mean that span, on every backend. For a timezone-aware column the span is in
UTC (PRD-F21). The year and the year-month are written in ASCII digits, and the day as PRD-F21 writes it, a time after
it included.

- **Reason:** A partial date names a span; substring matching on date text depends on the database's date format.
- **Priority:** must

#### PRD-F23

On SQL and MongoDB, a number or a date column takes part in the global and column searches as text (categorical filters and
`multi_values` lists on a number or date column excepted, PRD-F21, PRD-F33): a whole number as its digits, any other
number as the database spells it, a date as `YYYY-MM-DD`; "7" finds 17. A search for a number as the table shows it
finds its row on a float or decimal column; how a database spells an exponent, a trailing `.0` or a decimal's
trailing zeros is its own (section 5). On SQL a UUID column (SQLAlchemy's `Uuid`, Django's `UUIDField`) is searched as the
UUID's text, hyphens included and in any case, however the database stores it; its exact matches are PRD-F9's.

- **Reason:** As in DataTables' client, which searches every searchable cell as its text (READ, 3.1.6
  dataTables.mjs:5999-6007).
- **Priority:** must

#### PRD-F24

9999-12-31 is the last day a date filter takes: a condition that reaches it has no upper bound, and a condition that
asks for a later day is a user error. A condition reaches it with `=`, `!=`, `<=`, `>=`, `between` or `!between` up to
it, a list entry and `contains` or `!contains` of `9999`, `9999-12` or the day; `<=` it has no bound at all and matches
every row with a value. Only `>` it asks for a later day (`invalid_date`). A stored value after 9999-12-31 counts as
that day (section 5).

- **Reason:** Python holds no later day, and the date is a common open-end marker, so a filter on it must answer.
- **Priority:** must

#### PRD-F25

A number is parsed and bounded: a non-finite or non-numeric value is refused, and so is a value outside the column's SQL
integer range. A number with a fraction is compared as that number against an integer column (`> 7.5` finds 8, `= 7.5`
finds nothing), never cut to a whole one, and exactly on every database: a bound is the whole number next to it inside
the range (`< 7.5` is `<= 7`, `> 7.5` is `>= 8`, and so checked against the column's range), and `=` or a list entry
matches nothing, so the database never gets the fraction. Under a `TypeDecorator` that converts its numbers to
integers (an amount kept as cents) a number is compared with what the type stores next to it, as its `process_bind_param` and
`process_result_value` tell, and one whose stored number the column cannot hold is out of range; under one that
converts nothing, or writes SQL of its own, a fraction goes as the nearest float. An unsigned MySQL integer column is bounded by its unsigned range. On SQL
Server a number with more than 38 digits in all, before and after the decimal point (a fraction's trailing zeros not
counted, nor a leading zero, the zero before the point of a number below one, for one; a zero between the point and the
first digit counts), is out of range on a `Numeric` column, whatever precision the column declares (MEASURED 2026-11-22
for a whole number and 2026-11-24 for a fraction: its driver refuses a longer number; the boundary of 38 is pinned by
the tests, not measured). On DuckDB, which compares two decimals in one type of at most 38 digits, a number is out of
range on a `Numeric` column when the more digits before the point of the number and the column, and the more after it,
are over 38 together (MEASURED 2026-12-15 on DuckDB 2.0.1: the query fails); a `Numeric` without a precision counts as
DuckDB's `DECIMAL(18, 3)`. On Oracle a number an Oracle `NUMBER` cannot hold is out of range on a number column other
than a `BINARY_DOUBLE` or `BINARY_FLOAT`: a size of 1e126 or more, a nonzero size below 1e-130, or, on a `Numeric`
column, more than 40 significant digits (MEASURED 2026-12-16 on Oracle Database Free 23.26.4: python-oracledb refuses to
bind it). No other database bounds a `Numeric` column, and there a declared precision bounds nothing. On a SQL column
that is not an integer, a number written with a decimal point or an exponent, and a whole number outside the signed
64-bit range, is compared as the column compares: exactly on a `Numeric` column (see section 5 for SQLite), and as the
nearest floating-point number on a `Float` column and on an expression without a type. A number is finite when a
floating-point number holds it, so `1e400` is refused, and so is a number whose exponent is beyond what a decimal holds,
or one of more than 16,383 digits after the point (PostgreSQL's limit), a fraction's trailing zeros being left out and
zero having no digits after the point. A number is a value like any other (PRD-F14), so one of more than 255 characters
is `value_too_long`. A number is written in ASCII: an optional sign, digits with an optional decimal point (`7`, `7.5`,
`.5`, `5.`) and an optional exponent (`1e3`); white space around it is ignored. Any other spelling is `invalid_number`,
among them a digit outside ASCII, a digit separator (`1_000`, `1,000`) and a second sign. A zero written with a sign
(`-0.00`) is the number zero. On OpenSearch a whole number is sent as written, and one written with a point or an
exponent as the nearest double, or as `0` when that double is zero, as a SQL `Float` column compares it; a `float` or
`half_float` field then rounds it to its own format (`docs/databases.md`).

- **Reason:** A database error on an out-of-range number is a user mistake surfacing late. One stated spelling is
  answered alike on every backend. The reading and the comparison with the earlier behaviour are in
  docs/decisions/002-how-a-day-and-a-number-are-written.md. The measurements on PostgreSQL, MySQL and SQL Server are
  in docs/decisions/004-numbers-and-the-empty-string-on-the-sql-servers.md.
- **Priority:** must

#### PRD-F26

"Empty" means NULL on SQL, and also `''` on a SQL column that stores text, whatever type the column is declared as: one
whose SQL type is a string type (also behind a `TypeDecorator`; an `Enum` only when `''` is one of its values), or an
expression without a SQL type that is declared a string. Oracle stores `''` as NULL, so there it is NULL alone. On
OpenSearch it is a missing field.

- **Reason:** Users do not tell NULL from an empty string. What each database answers when a column that stores no
  text is compared with `''` is in docs/decisions/004-numbers-and-the-empty-string-on-the-sql-servers.md.
- **Priority:** must

#### PRD-F27

SearchBuilder's conditions are answered by the column's declared type. A string column takes `=`, `!=`, `contains`,
`!contains`, `starts`, `!starts`, `ends`, `!ends`, `null`, `!null`. A number column takes `=`, `!=`, `<`, `<=`, `>`,
`>=`, `between`, `!between`, `null`, `!null`. A date column takes the number set plus `contains` and `!contains`, which
mean the year, month or day span of PRD-F22. A boolean column takes `=`, `!=`, `null`, `!null` (PRD-F43). These sets are
narrowed by PRD-D18 and PRD-D19. A condition that does not fit the column's type is a user mistake, refused with
`invalid_filter` and a reason; a condition outside the 16 is structural (PRD-P6).
The two values of `between` and `!between` are a range in either order, as SearchBuilder's own filter takes them.
Each value is read after one pass that turns `&amp;`, `&lt;`, `&gt;` and `&quot;` back into `&`, `<`, `>` and `"`,
so `&amp;lt;` is the text `&lt;`; a value that holds one of the four as text is read as its character (section 5).

- **Reason:** Typed comparisons and range filters for any DataTables 2.x client; a wrong condition is a user mistake
  (draft 2's PRD-F29, merged here). SearchBuilder 2 (DataTables 3) HTML-escapes those four characters in every value
  it sends, typed or picked from a list, where SearchBuilder 1 (DataTables 2) turns them into characters itself (RUN
  on both, decision 017): read as sent, `= AT&T` from DataTables 3 found no row.
- **Priority:** must

#### PRD-F28

SearchBuilder groups nest and join their criteria with AND or OR; an empty group adds nothing.

- **Reason:** SearchBuilder's tree.
- **Priority:** must

#### PRD-F30

An unfinished SearchBuilder criterion adds nothing, as an empty group does (PRD-F28): one with no condition (missing,
empty text, or the text `undefined`, as a form sends it), no column, or without the value or values its condition
takes. A value that is empty text counts as missing, as in SearchBuilder's client; white space is a value. A criterion
with a value it cannot read, or with more values than its condition takes (PRD-F36), is still refused.

- **Reason:** A criterion the user has not finished must neither refuse the request nor match every row. A new
  SearchBuilder criterion starts without a condition or a column, SearchBuilder's client sends it with every draw and
  does not apply it, and DataTables 3 writes its `undefined` as that text in a form.
- **Priority:** must

#### PRD-F31

An optional base filter (a SQL expression or an OpenSearch query), and an optional scope passed to `fetch` for one
request, limit the rows the table shows at all, for `recordsTotal`, `recordsFiltered` and the page alike; the two apply
together.

A scope is written in the terms of the stored fields, as the base filter is, so column hooks do not apply to it. A scope
of `None` adds nothing, and nothing else means so: on OpenSearch and MongoDB a mapping that asks for nothing (empty, a
`bool` query without a clause, a `$comment` alone), and on SQL `True`, blank SQL text and an `and_()` of no conditions, raise
`SchemaError`; a value that is no mapping, `''` and `False` too, raises `TypeError` there. On SQL either may be SQL text in `text()`; a base filter
that is not a SQL expression, such as plain text, a table or a `select()`, raises `TypeError` when the table is built,
since SQLAlchemy would refuse it only when a request runs it.

On SQL a scope, a base filter or a full-text pair (PRD-F50) that reads a table which is not the table's source, and
which nothing joins to it, raises `SchemaError`: a base filter and a pair when the table is built, a scope before any
statement or cache read. The table inside a subquery source is such a table too. Another table is joined only by a
condition that must hold and is one comparison (`=`, an order, `BETWEEN`, `IS`, a pattern), each side of which reads
exactly one table, a different one on each side: the source or one already joined, and the other. An `or_()` joins what
each of its parts does, and the rows of a table function are joined to what its arguments read. Every other way of
naming a table outside the source is refused, an operator of the app's own among them; a subquery is the way out. What a
subquery reads is its own, and `text()` cannot be read, so both pass. The rule finds a table that nobody joined, the
mistake an app makes by accident. It does not judge the join, which may still hold for every pair of rows. So an
`exists()` tied to nothing of the source passes, and holds for every row or for none; the message of a refusal names the
source's columns where the condition reads a table the source is made from.

On SQL each limit stands in parentheses of its own, as the app wrote it: the library changes nothing inside it and keeps
no copy, so that it means beside another limit, the request's conditions and a joined child table what it means to
SQLAlchemy alone. That is the promise: what the library puts together (two limits, the request's conditions, counts, lists,
the values it sends, what it keeps in a cache) shows no row and no count that one of the limits hides. What the app
joins itself, in its own `and_()`, `not_()` or `where()`, SQLAlchemy and the database decide: the library refuses there
what it can see to go wrong and promises to find no more. What would mean something else raises `SchemaError` before the statement that holds it runs, of the
limits before any: SQL text, an operator or a construct of the app's with an `OR` outside parentheses beside another
condition of a limit or under a `not_()`, a `lambda`, SQL text that ends in a comment; a name that stands for two values in one statement, whatever place of a table
the app wrote it in, for which SQLAlchemy sends one (two values are one only where they are of one type and written alike: `1` and `True`,
or one moment in two time zones, are two), also where a `.params()` gives one of them, and where the name is
one that SQLAlchemy made for a plain value, as `id_1`; a named value that is given none; a value of a type known to be no
boolean in place of a condition; SQL text that closes a parenthesis it does not open; a subquery of one limit over a
table that the other joins to the source, or any subquery in a construct of the app's beside such a join; beside a
joined child table or a full-text pair that joins a table no limit joins, a table that a limit joins to the source
where any limit holds a subquery, SQL text or a construct of the app's.
A type or a construct of the app's is asked for
its SQL for the request's own database alone, once it is connected. What the app's own SQL means besides, the library
does not judge.

Through asyncpg, which sends the last and the first day of Python (`date.max`, `datetime.max`, `date.min`,
`datetime.min`) as `infinity` and `-infinity`, a row may hold either of the two. What a limit by such a day means there is
the app's to say, so it is answered as SQLAlchemy sends it, and one WARNING for each table and argument,
`datatables_limit_by_the_last_day`, says what to write
([the page on databases](databases.md#asyncpg-sends-the-day-9999-12-31-as-infinity)).

One of no conditions raises `SchemaError` too, wherever it stands in a scope or a base filter: on SQL an `or_()`, on
OpenSearch a `bool` query that asks for one of an empty `should`. No row meets it, but the database reads it as no
condition. On OpenSearch so do a `should` that only scores (beside a `must` or a `filter` without
`minimum_should_match`) or one part of which asks for nothing, a `range` without a bound or with `None` for one, `None`
in place of clauses, and a `wrapper` query, which cannot be read; on MongoDB an `$or` one part of which asks for nothing.

- **Reason:** A rewritten limit was found to mean something else than what the app wrote, in six ways, one of which showed
  a user another's rows. The database pairs every row with every row of a table that nothing joins, so where that table has one
  matching row, every user is shown every row, and SQLAlchemy only warns. Row-level scoping belongs to the server, not the client; a scope that differs per user is passed per
  request so the table can stay shared (PRD-A2). A scope is built by the server from the authenticated user, never from
  the request.
- **Priority:** must

#### PRD-F32

The OpenSearch global search skips number and date columns.

- **Reason:** OpenSearch cannot match a number or date as text without a script.
- **Priority:** must

#### PRD-F33

An OpenSearch column search on a number column, other than a categorical filter or `multi_values` list, takes one number
and matches it exactly; several words, `!` or quotes are refused with `invalid_number`. A non-empty categorical value or
`multi_values` entry on a number column is a number and matches as `=` does, on every backend; an unreadable one is
`invalid_number`; an empty one, or one of only white space, means empty, as PRD-F26 defines it (PRD-F17, PRD-F20).

- **Reason:** No text form to match a substring in; smart-search syntax has no meaning there.
- **Priority:** must

#### PRD-F34

An OpenSearch column search on a date column, other than a categorical filter or `multi_values` list (PRD-F21), takes
one date term, written as PRD-F22 says (`YYYY`, `YYYY-MM`, or a day with an optional time after it); any other text,
among it several terms, `!` or quotes, is refused with `invalid_date`.

- **Reason:** A date span is one term; smart-search syntax has no meaning there.
- **Priority:** must

#### PRD-F35

`!` excludes a word only when the word, escaped by DataTables' `util.escapeRegex`, is longer than one character: `!-`
and `!.` exclude, `!x` adds nothing.

- **Reason:** DataTables' smart search exactly: it escapes the text first and negates a word only `if (word.length > 1)`
  (READ, DataTables 3.1.5 `dataTables.mjs` :5913 and :5948); the server and SvelteDT's local source share DataTables'
  grammar.
- **Priority:** must

#### PRD-F36

A SearchBuilder criterion carrying more values than its condition takes is refused with `invalid_filter`. `null` and
`!null` take no value and ignore every value entry they carry (`[]`, `['']` or leftovers): no entry is checked or
transformed, PRD-F15 included, so they are never refused for one; a structural error (PRD-P6, PRD-P11) still raises.

- **Reason:** Silently using the first value answers a different question than asked; `null` and `!null` read no
  value, so an entry cannot change their answer.
- **Priority:** must

#### PRD-F37

NULL satisfies every negative SearchBuilder condition (`!=`, `!contains`, `!starts`, `!ends`, `!between`) on every
backend.

- **Reason:** A NULL value is not equal to, does not contain, start or end with, and is not between anything, as `!word`
  passes NULL (PRD-F5); DataTables' client-side SearchBuilder agrees for strings and dates (section 5).
- **Priority:** must

#### PRD-F38

A SearchBuilder tree nests at most 8 groups deep and holds at most 64 criteria in all; a categorical filter or
`multi_values` list or ColumnControl list holds at most 256 values, and all lists of one request together at most 512; a
request holds at most 64 column searches with a value; beyond any bound the request is refused with `invalid_filter`,
except a tree deeper than the parser reads, which is malformed (PRD-P6), and a list of more than 64 fixed or grouped
searches, which is malformed (PRD-F46). An active ColumnControl search, a non-empty ColumnControl list and a column's
fixed search with a word each count as one of the 64 column searches, and a SearchPanes pane holding a value counts
as a list and as one of them (PRD-F47). The global search covers each declared column once, however
often the request names it. All the conditions of a request together are bounded by PRD-C17.
The global search covers a column named twice in the request if any of its entries is searchable. The root group of a
SearchBuilder tree counts as depth 1.

- **Reason:** Every criterion and value is query work, and walking the tree must never recurse without bound.
- **Priority:** must

#### PRD-F39

A column search holding both a value and a non-empty `multi_values` list is refused with `invalid_filter`.

- **Reason:** One of the two would be dropped silently.
- **Priority:** must

#### PRD-F40

A global search carrying a `multi_values` list is refused with `invalid_filter`; an empty list is idle.
The entries of a global list are not read, so PRD-F14 and PRD-F15 do not apply to them and PRD-F38's bounds on lists do
not count them.

- **Reason:** `multi_values` belongs to a column search; on the global search the list would be dropped silently.
  Only a client that builds its own request sends such a list, and refusing the list first names the one fix it needs;
  reading its entries would ask the user to fix a value the request must drop anyway.
- **Priority:** must

#### PRD-F41

Searchable is decided by both sides. The global search skips a column that either the request or the server marks
unsearchable, and a request-searchable column the server did not declare, so a rendered extra column cannot break every
global search. A column search with a value or a non-empty `multi_values` list on a column the server declares
unsearchable is refused with `invalid_filter`, whatever the request's `searchable` says; so is a SearchBuilder criterion
on such a column. On a column the request marks unsearchable and the server declares searchable, a column search is
answered: the server decides. A column search with a value or a non-empty `multi_values` list, a SearchBuilder
criterion, or an order entry the request marks orderable, naming an undeclared column, stays refused (PRD-D6, PRD-O1).

- **Reason:** DataTables' client gives a column marked `searchable: false` empty search text, so its global search skips
  it (READ, DataTables 3.1.5 `dataTables.mjs` :5987-5998); the server decides what may be searched (PRD-D4), and a
  request cannot widen it.
- **Priority:** must

#### PRD-F42

The day text of a timezone-aware column, in the global or a column search, is its UTC day, the day PRD-F21 defines for
the criteria (and PRD-F22's spans).

- **Reason:** A row must fall on one day whichever way it is searched; PostgreSQL's `to_char` renders a `timestamptz` in
  the session zone, and SQL Server's `CONVERT(VARCHAR(10), col, 23)` a `DATETIMEOFFSET` in its stored offset, so either
  could give the text another day than the criteria.
- **Priority:** must

#### PRD-F43

On a boolean column, SearchBuilder's `=` and `!=` take only `true` or `false` (case-insensitive) or `1` or `0`, ignoring
whitespace around the value as around a number or a date; `null` and `!null` work as on any type (PRD-F26, PRD-F36). Any
other condition or value is refused with `invalid_filter` before anything runs. Every backend gives the same answer
(with PRD-F37 for `!=`).

- **Reason:** Draft 1 read a boolean column as text, so each backend answered differently (MEASURED, container probe run
  44638017591): the query raised a database error on PostgreSQL for `1`, `true` and `abc`, and on SQL Server for `abc`;
  MySQL matched the false rows for `true` and `abc`; OpenSearch matched nothing. Owner's decision of 2026-11-19.
- **Priority:** must

#### PRD-F44

The global search skips a boolean column. A column search on one, with a value, a categorical filter or a `multi_values`
list, takes the values of PRD-F43 and matches them exactly; any other value is refused with `invalid_filter`. An empty
alternative or `multi_values` entry, or one of only white space, means empty, as PRD-F26 defines it (PRD-F17, PRD-F20).

- **Reason:** "true" as search text means nothing a user reads in the cell; a column search names the value. Owner's
  decision of 2026-11-19.
- **Priority:** must

#### PRD-F45

The library reads ColumnControl's per-column search (text, number, date, list, empty and not empty) and answers it like
the equivalent column search or SearchBuilder condition, on every backend.

A search is a value and a logic from a closed set: `contains`, `notContains`, `equal`, `notEqual`, `starts`, `ends`,
`empty` and `notEmpty`, and for a number control `greater`, `greaterOrEqual`, `less` and `lessOrEqual` (read as `>`,
`>=`, `<` and `<=`; the date control sends `greater` and `less`). `contains` is the column search of PRD-F2, as
ColumnControl's own `contains` is; `notContains` is SearchBuilder's `!contains`. The column's declared type decides how
a value is read, not the `type` the client sends: on a date column `equal`, `notEqual`, `greater` and `less` compare
whole days as PRD-F21 does, and a value PRD-F21 cannot read as a day, one with a zone or offset among them, is
`invalid_date`. `type` is read only to find the date control (`date`), whose `mask` is read: a date comparison (a value
with any logic but `empty` and `notEmpty`) is answered when its mask is empty or holds `YYYY`, `MM` and `DD`. Any other
field the client sends is ignored. A list is an object keyed by index, or a list, of text or whole numbers, each read as
its text, and answers as `multi_values` does (PRD-F38 bounds it), but for its empty entry `''`, which on OpenSearch
also finds, on a string column with a keyword field, the value `''`, as the empty entry of the list the library sends
does (PRD-R8). A search whose value is empty and whose logic is
neither `empty` nor `notEmpty` is idle, and so is an empty list: they add nothing. Five shapes raise
`MalformedRequestError` (PRD-P5, PRD-E6) with a message that names ColumnControl and what to change, and holds none of
what the client sent (PRD-E4, PRD-E10): a logic outside the set; a value with no logic; a date comparison with any other
mask; a list entry that is neither text nor a whole number; and a list that is neither an array nor an object keyed by
whole-number indexes.

- **Reason:** The owner's decisions of 2026-11-23 and 2026-11-24 (#106): a table that offers ColumnControl's filters
  gets them answered, where PRD-P5 alone refused every active one with a 422 that named neither ColumnControl nor the
  fix. The client's `contains` is the smart search a column search is, so the two agree. The owner's decisions of
  2026-11-29 (#323): the default date control is a text input that sends what the user typed, so a value it cannot read
  is the user's mistake, a zone included; a mask without the year, month or day makes the client compare months, years
  or days of any year, which a comparison of days would answer differently, and the integrator sets it. The wire form is
  recorded in `docs/decisions/007-columncontrol-wire-form.md`. The list's empty entry: the list the library sends
  reads the missing field and the stored `''` into one entry, `''`, so ticking it finds both, agreed with the advisor
  2026-11-30 (#343); ColumnControl's `empty` logic, SearchBuilder's `null` and a client's own `multi_values` stay
  PRD-F26's.
- **Priority:** should

#### PRD-F46

A fixed search and a grouped search are each one more smart search over their columns, joined to the others with AND.

A term of `search[fixed]` is searched as the global search is, over the same columns (PRD-F1, PRD-F41). A term of
`columns[i][search][fixed]` is searched as that column's search is (PRD-F2), with its refusals, and counts as one of
the 64 column searches (PRD-F38). A term of `search[groups]` or `search[groupsFixed]` is searched as the global search
is, over only the request columns its `columns` lists, each once. Every rule of search text holds for a term
(PRD-F3 to PRD-F8, PRD-F14, PRD-F15), and its words count in the budget (PRD-C17). A group listing a column the server
did not declare, or declares unsearchable, is refused with `invalid_filter`, as a column search on it is (PRD-F41); a
column the request marks unsearchable is searched, since the server decides. A group none of whose columns can be
searched for text is refused with `invalid_filter`, as such a global search is. A search's `name` is not read. Four
shapes raise `MalformedRequestError` (PRD-E6): a term that is not text or is the text `function`, a group's column that
is not the index of a request column, more than 64 entries in one of these lists, and a grouped search under a column,
where DataTables never sends one.

- **Reason:** DataTables' client narrows the rows by each fixed and each multi-column search in turn, each over its
  own columns (READ, 3.1.6 dataTables.mjs:5809-5817, :5867-5880). Both majors send a term as text and none of its
  search options (MEASURED in jsdom, DataTables 3.1.6 and 2.3.8, decision 018), so it is answered as the search box
  is. A function cannot run on the server and arrives as the text `function`, so it is refused rather than searched
  for that word. A fixed search is set in the browser, so it is no scope (`docs/usage.md`). The owner's decision of
  2026-11-29 (#318, #319).
- **Priority:** should

#### PRD-F47

A SearchPanes selection finds the rows whose column holds one of the selected values, compared as the database compares
the column's own values; panes are joined with AND.

A pane of `searchPanes` is keyed by a request column's `data` and names a declared column as a SearchBuilder `origData`
does (PRD-D6); a pane on a column the server did not declare, or declares unsearchable, is refused with
`invalid_filter`, as a column search on it is (PRD-F41). Its values, an array or an object keyed by index, are text in a
form body and JSON values in a JSON body; an empty pane is idle. The values of one pane are joined with OR, and the
selection with AND to the other filters. A value is read by the column's declared type: on a string column as sent
(a JSON number or boolean as its JSON text) and through the column's search-value hook if it has one (PRD-D9); on a
number column as a list value is (PRD-F25); on a boolean column as PRD-F43 says (a JSON `true` or `false` too); on a
date column as a day (PRD-F21), so a column that holds a time matches by its day. No case folding is added
(PRD-D21). `''` and `null` select the empty option: on SQL the rows PRD-F26 calls empty; on OpenSearch a missing field
or, on a string column, the value `''`. Each value is bounded as any value the client sends (PRD-F14, PRD-F15), and a
pane's values count as a list (PRD-F38) and as conditions (PRD-C17). `searchPanes_null` is not read.
`searchPanes_options` is: `cascade` or `viewTotal` set asks for the counts of PRD-R8; `viewCount` is not read; a value
of the three that is neither `true` nor `false`, as text or a JSON boolean, is malformed (PRD-P6). `searchPanesLast`
names the pane changed last, matched as text to the request's pane keys; it decides only those counts and never the
rows found, a name that matches no pane holding a value leaves nothing out, and one that is not text is malformed.

- **Reason:** SearchPanes sends a pane's selected values keyed by the column's `data`, and the empty option and the text
  `''` alike in a form body; its `searchPanes_null` flag is also true for a JSON `0` or `false`, so the value decides,
  never the flag (RUN on DataTables 3.1.6 and 2.3.8, decision 020). Plain equality keeps every count of an option list
  (PRD-R8) equal to the rows its value finds: with folding, `Red (3)` and `red (2)` would each find 5. The hook applies
  because every value a client sends for a hooked column goes through it (PRD-D9), and the library lists no hooked
  column itself. On OpenSearch a missing field and `''` are one option, since a form body cannot tell them apart. The
  owner's decisions of 2026-11-30 (#320, #339).
- **Priority:** should

#### PRD-F48

An optional list of row keys passed to `fetch` for one request, best first, limits the rows of that request to those
whose unique key (PRD-D11) is in the list, together with the base filter, the scope and every filter of the request.

The list is the keyword argument `ranked` of `fetch` and `fetch_sync`. It is a filter of the request, not a limit:
`recordsTotal` is unchanged, the shortcut of PRD-C8 is not taken, `recordsFiltered`, a bounded filtered count
(PRD-C20) and the counts of PRD-R8 are computed under it, and no cache key changes (PRD-C15, PRD-C19). `None`, the
default, adds nothing; an empty list matches no row, so `recordsFiltered` is 0. The key is one column: a table whose
unique key has several columns refuses a list, with a message that names `unique_key=`. At most 256 keys remain after
duplicates are removed; each counts one condition in the budget (PRD-C17), and none counts among the request's lists
(PRD-F38), which bound what the client sends. A key is compared as the database compares the key column's own values;
no case folding is added (PRD-D21). A key is the value the app would compare the key column with in a query; for a
plain column that is the value its rows carry. On SQL, the key column stores whole numbers, text or UUIDs, in a type
of SQLAlchemy or of the database's dialect, or in a custom type over one: its type on the database the request runs on,
its variant there included, or for a column of a custom type the type the custom type stores there. A list is refused
for a key column that stores anything else (a decimal type with a fraction, a float, an integer type wider than 64
bits), a type of the app's own, or a custom type over another custom type or that defines more than its stored type
and its conversion in Python (a bind processor of its own, SQL around the value or the column, its own comparison),
which a list bound in the stored form would bypass. Each key passes a custom type's own conversion, as when it binds,
and is compared and ranked in the stored form: a whole number as an `int` (not a `bool`) or a `Decimal` without a
fraction, within signed 64 bits, text exactly, a UUID as a `uuid.UUID` or as text in any spelling `uuid.UUID` reads;
the key the page reads to rank is read as the driver reads it, in that form too. Duplicates are removed in that form.
A key either ranks the row the database matched for it at the key's place, or is refused before anything is queried;
a row the database matched under another spelling of a key comes after every ranked row (PRD-O9). The app's mistakes
raise `TypeError` or `ValueError` before anything is queried, with a message that names the key's place and says how
to fix them: a key column of another kind or type; a list that is not a sequence, or is a `str`, `bytes`, `bytearray`
or `memoryview`; an element that is `None`, is not of the key column's kind, or that the custom type's conversion
refuses; text that is no UUID for a UUID key column, text that does not encode as UTF-8 or holds a NUL character,
which not every database binds, and a whole number outside the range the key column's declared type holds (an
integer type's range, a `Numeric(p, 0)`'s `p` digits) or outside signed 64 bits (`ValueError`); more than 256
different keys; a key of several columns. On MongoDB the list's own mistakes, a `None` key, more than 256
keys and a key of several columns are refused as on SQL, and so is a key column declared `many=True`; the rules above
on the key column's type and on a key's form are SQL's, as MongoDB's fields declare no type. There each key is of one kind on its own: an
`ObjectId`, a `str` (a NUL character included), an `int` (not a `bool`) within signed 64 bits, or a `uuid.UUID`, and
is sent as it is. It matches only stored values of its kind, an `int` also the doubles and `Decimal128`s of its value,
as the app's own query would: a key of another kind matches no row. A `str` of 24 hex digits also matches the
`ObjectId` of that text, since a row shows an `ObjectId` as its hex text; each row ranks at the first place of a key
that matches it. The key a row holds is read, to rank the rows only and never into the row, as PyMongo decodes it, a
whole double or a whole `Decimal128` as the `int` MongoDB found equal. Any other key (a `float`, a `Decimal`, a
`Decimal128`, a `bson.Code`, bytes, a date, a document, a list) raises `TypeError`, as does a database without
PyMongo's codec options; codec options that hold a type decoder or a document class other than PyMongo's own (`dict`,
`SON`, `OrderedDict`, `RawBSONDocument`), either of which may change the key a row holds, a key they do not encode (text that does not encode as UTF-8, a `uuid.UUID` without a UUID representation) and an `int`
outside signed 64 bits raise `ValueError`, before anything is queried; what is checked is each key's kind, range and
encoding, so a list whose keys together near the server's document size (16 MiB) fails in PyMongo with its own
`DocumentTooLarge`. On OpenSearch and Elasticsearch the list's own mistakes, a `None` key, more than 256 keys and a
key of several columns are refused as on SQL, and the key column's declared type decides a key's kind: a string
column, matched on its keyword field, takes a `str`, and a number column declared with a whole-number kind (`byte`,
`short`, `integer`, `long`, `unsigned_long`) an `int` (not a `bool`) within that kind's range. A list for any other
key column (a float kind, a `scaled_float`, a number column that declares no kind, a date, a boolean) and a key of
another kind, a `uuid.UUID` included, raise `TypeError`; a whole number outside the kind's range, text that does not
encode as UTF-8 and more different keys than the table's `max_result_window` raise `ValueError`, before anything is
queried.
Each key is a clause of its own that names the key's place, and a row ranks at the first place the cluster reports
it matched, whatever its source holds: a number in a keyword field, text in a number field, a value the field's
normalizer changes. In the list's order the search reads the matching rows from the first, at most `max_result_window`
of them, and the page is cut from those; when more match, which takes a key that several rows share, the request is
refused as PRD-C12 says. Under an applied order the page is paged as any other (PRD-C10). The global search text is matched as always (PRD-F1): a list does not replace it.

- **Reason:** A semantic search (a vector store, a pgvector query, a reranker) answers with the keys of the rows it
  found, best first, the one form every store, model and text-chunk layout can produce; the library runs such a
  search only where the vectors live in the table's own database (PRD-F49). As `scope`, the same keys would shrink `recordsTotal`,
  write a cache entry for every list and lose the order. The backend stays the authority: a stale, deleted or other
  tenant's key shows no row, because the base filter and the scope still apply. The cap is the bound of one list
  (PRD-F38), and the budget counts the keys, so the largest request the bounds allow is still answered on every engine
  (decision 005). The search text stays because nothing is switched off silently; an app that answered the text itself
  clears it before `fetch`. The owner's decisions of 2026-12-19 (#547); each backend's design and its measurements
  are [decision 028](decisions/028-ranked-keys.md).
- **Priority:** should

#### PRD-F49

A query vector passed to `fetch` for one request limits the rows of that request to at most `top_k` rows, those the
database finds nearest to it by the table's declared distance (PRD-C21), among those the base filter, the scope and
every filter of the request leave.

The vector is the keyword argument `query_vector` of `fetch` and `fetch_sync` on a table that declares a vector column
(PRD-D25). It is a filter of the request, not a limit: `recordsTotal` is unchanged, the shortcut of PRD-C8 is not taken,
and no cache key changes (PRD-C15, PRD-C19); `recordsFiltered` is the number of rows kept, at most `top_k`, never the
number of rows the filters leave; a bounded filtered count (PRD-C20) cuts it at `max_filtered_count`. `None`, the
default, adds nothing. A row without a usable vector (NULL, or a zero vector under cosine, whose distance is not a
number, and on SQLite one with an element that is NaN) takes no part. The search text keeps its meaning (PRD-F1): a query vector does not replace it, as a key list
does not. On SQL the table's unique key is one column of the kinds PRD-F48 takes, checked as it checks them, and the
rows are found again by it; on `SearchTable` they are found again by the hit's `_id` under the request's filters, so
a document outside the scope never comes back for one that shares its `_id` in another index (one inside it can,
section 5). The app's mistakes raise `TypeError` or `ValueError` before anything is queried, with a message that
never quotes the vector: a query vector for a table without a vector column, or together with `ranked`; a vector that is
not a sized, ordered iterable of real numbers (a `str`, `bytes`, a mapping, a set, an element that is no `numbers.Real`
or is a `bool`, such as text or a nested sequence, is refused, with a message that names `.tolist()`; each element is
read through `float()`, so a NumPy array passes without the library importing NumPy); a length other than `dimensions`;
an element that is NaN, infinite, or larger in magnitude than 3.4028235e38, the largest single-precision number, in
which pgvector and the search engines store a vector (`docs/databases.md`), or under `vector_type='halfvec'` one that pgvector's `halfvec` cannot hold (beyond 65,504 once
pgvector has rounded it to float4 and then to half precision, as it does); a vector that is the zero vector under cosine
once rounded so; on SQL a unique key of several columns or of a kind PRD-F48 refuses. One mistake is the engine's to
refuse, as a request reads no mapping: Elasticsearch's `dot_product` similarity takes unit-length vectors only, and
its nearest-rows query refuses a query vector of another length with its own error (`docs/databases.md`); an exact answer (PRD-C21) does not.

- **Reason:** With a key list from outside (PRD-F48) the request's filters narrow only the keys the app found, so a
  narrow filter can leave a short or empty page while more relevant rows exist; inside the database the filters apply
  before the nearest rows are picked. The app passes the vector, so the library calls no model, and every page, sort
  and pane click reuses it. The number is the rows kept, because the matching rows are not what the user sees, and a
  pager would offer pages the search cannot fill. pgvector's own error on an oversized element would carry the bound
  filter values into the exception. Decision 029 (#553) holds the measurements.
- **Priority:** should

#### PRD-F50

A query text passed to `fetch` limits the rows of that request to at most `top_k` rows, those that rank best by the
table's declared full-text ranking, or, with a query vector beside it, when that ranking and the nearest rows (PRD-F49)
are fused by reciprocal rank, each taken among the rows the base filter, the scope and every filter of the request
leave.

The text is the keyword argument `query_text` of `fetch` and `fetch_sync` on a `SQLTable`, `DjangoTable` or
`SearchTable` built with `full_text_search=FullTextSearch(query, top_k=None)`, with or without `vector_search`.
`top_k` is the most rows the text ranks, as `VectorSearch`'s (1 to 1,000); `None` takes `vector_search`'s where the
table declares one, else 100, and a table that declares both with two numbers raises `ValueError` when it is built, as
the fusion ranks both halves by one number. `query` is the app's callable
from the text to its full-text query: on SQL a pair of a match condition and a score, a higher score ranking better; on
`SearchTable` a query, which the text half puts in `bool.must` beside the request's filters in `bool.filter`, so that
only it scores, and which is built with the text on each request and once when the table is built, so that a callable
that raises or returns no mapping raises `TypeError` there. On `SQLTable` both are SQL expressions over the source's
columns, or over a table the condition joins to them (SQLite's FTS5 table, whose `bm25()` scores only in a statement
that names it: the usage guide gives the form), and `query` is called once, when the table is built, with a bind
parameter in place of the text, so the text is
always bound and the statement is cached as a query vector's is; a callable that raises, or returns no such pair, raises
`TypeError` there, with a message that never shows what it returned. On `DjangoTable` both are Django expressions over
the QuerySet's fields and the table's `annotations`, built with the text on each request, which Django binds, and once
when the table is built, so that a query that raises or returns no pair raises `TypeError` (there and on a request, the
message naming only the exception's type) and one that reads across a many-valued relation, which would repeat rows,
`SchemaError` there; they are selected in a subquery of their own, so no cache key
holds the text. The text half is the rows that match the condition under every filter, best score first, a tie broken by
the unique key, at most `top_k`; without a query vector these are the rows kept, in that order where the request
applies none, and with one the vector half is the nearest rows of PRD-F49 and PRD-C21. The page reads the kept rows'
keys back as it reads a query vector's: on PostgreSQL and DuckDB one array, on SQLite one JSON array, on Oracle one
bound key each in a list padded to the next power of two (at most 1,000) by the last key, so that Oracle parses one
statement for each of 11 lengths, on every other SQL database one bound key each, and on `SearchTable` by `_id`. On `SQLTable` the text
may be in a child table that holds any number of texts per row: `child_text=ChildText(source, parent_key)` from
`datatables_backend.sqlalchemy`, beside `full_text_search`, names it as `ChildVectors` names a child of vectors
(PRD-D26), with the same rules, raised when the table is built, and `full_text_search`'s pair is then over the child's
columns. The child rows are joined to the rows every filter leaves, a row's score is that of its best-matching child
row, each row is once in the text half, and the fusion is by row; `child_text` needs no `child_vectors`. On
`DjangoTable`, `child_text='chunks'` names one many-valued relation of the model, a reverse foreign key or a
many-to-many as a QuerySet filter names it, and the pair is then over the related model's own fields: the related rows
are those its default manager gives on the request QuerySet's database, without its `Meta.ordering`, and the rules of
`ChildText` hold. A `child_text` that is no `str` or beside no `full_text_search` raises `TypeError`; one that names
no reverse foreign key or many-to-many (a field, a forward foreign key, a reverse one-to-one, an unknown name), a relation inherited from a parent whose primary key the model does not share, a
`GenericRelation` or a path of several hops, one beside a `unique_key` other than the primary key, and a pair that
aggregates or reads no field of the related model raise `SchemaError`, when the table is built and, for the pair, on
each request, with a message that never shows the text; a pair across a many-valued relation without `child_text`
stays refused as above, its message naming `child_text`. On `SearchTable` the app's query can be a `nested` one. On
`SearchTable` the text
half is the hits of the app's query under every filter, by `_score` and then the key, at most `top_k`, whose `_id`s join
the nearest documents' (a document of another index that shares an `_id` is one row of the fusion, section 5). Each row
of either half scores `1/(60 + place)` for each half it is in, its place counted from 1, the sum taken exactly; the rows
kept are the `top_k` best. A row found by one half alone is kept, so a row without a usable vector can enter through the
text half; on every table that declares them, `SearchTable` with `NestedVectors` included, it carries its row fields
(PRD-D25, PRD-D26) as any other row does. It is a filter as a query vector is: `recordsTotal` and every cache key are unchanged, the shortcut of PRD-C8
is not taken, `recordsFiltered` is the number of rows kept, and a bounded filtered count (PRD-C20) cuts it. The text is
the user's: a control character (PRD-F15) is answered `invalid_character` and more than 1,000 code points
`value_too_long`, with a message of its own that names the bound, before anything is sent; any other text that is
empty once trimmed is no text. The bound is the same on every backend, the most a one-field `match` takes within the
search engines' default limit of 1,024 clauses, and longer than the search box's (PRD-F14), as a query is often a
sentence the app embeds whole (decision 032). The app's text mistakes are found before the query vector's dialect is (PRD-D25). The search text keeps its
meaning (PRD-F1). The app's mistakes raise `TypeError` before anything is queried: a query text on a table without
`full_text_search`, one beside `ranked`, or one that is no `str`. `MongoTable` has no `full_text_search` in this
release: MongoDB ranks words by `$text`, which needs a text index the app creates on the collection, at most one per
collection, and the library builds no ranking on it.

- **Reason:** A ranking by words finds the rows that name what the user typed, and the nearest rows find those that mean
  it; fusing the two by rank needs no common scale for their scores, and the key-free tie-break keeps the order the
  database gave each half (decision 029, point 3). Fusing in the library keeps one definition on every backend. The text
  half costs what sorting its matches costs, which grows with the rows a word matches: 136 ms where a word matched
  257,000 of 1,000,000 rows (decision 029); `top_k` bounds the rows read, not the rows ranked. A text alone (#603)
  serves a table that has no vectors at all, with the same capped ranking a query vector gives. Agreed with the advisor
  and approved by the owner 2026-12-20 (#580); the text alone agreed with the advisor 2026-12-21.
- **Priority:** should

### 4.4 Ordering (O)

#### PRD-O1

An order on an index outside the request's columns raises `MalformedRequestError` (PRD-P6): only an integration bug
sends one. A `DTParams` validated without `parse_request` refuses such an index with Pydantic's `ValidationError`. For a
column in the request, the request's `orderable` and the server's declaration decide together: request orderable and
server unorderable, the order is refused (PRD-E1); request unorderable and server orderable, the order is answered;
both unorderable, the entry is skipped. An entry the request marks unorderable on an undeclared name is skipped, not
refused, so an undeclared column that only renders cannot fail a first request; an entry the request marks orderable
on an undeclared name is refused (PRD-D6), which surfaces a misconfigured table. An entry on a nameless column is
skipped (PRD-P21). When every entry is skipped, PRD-O4 applies (ascending). The order list is refused whole when any
entry is refused, wherever that entry stands among the others.

- **Reason:** The server decides what can be sorted. DataTables sends its default order `[[0, 'asc']]` even when that
  column is `orderable: false` (READ, DataTables 3.1.5 `dataTables.mjs`: `sortFlatten` ignores `orderable` at
  :4794-4836, and the request sends `orderable` at :5631), and its own client sorts by such a column; refusing would
  fail a table whose first column is not orderable on its first request.
- **Priority:** must

#### PRD-O2

NULL is the lowest value: first ascending, last descending, on every backend. On a boolean column false sorts before
true, so ascending is NULL, false, true. On OpenSearch a document of an index that does not map the sorted field, as
in a pattern or an alias whose indices differ, has no value either (SPEC-O2.5), unless the field is the key's or a
number's without a declared kind: then the search fails on that index (section 5, SPEC-O2.7).

- **Reason:** One answer on every database (their defaults differ: PostgreSQL puts NULL last ascending, and OpenSearch
  a missing value last in either direction, INFERRED from its documentation), as DataTables' client sorts an empty value
  first (READ, 3.1.6 dataTables.mjs: an empty string as `''` at :7121-7131, an empty number and an unparsable date as
  `-Infinity` at :6993-6995 and :7229-7232). Each backend's native order puts false before true (MEASURED: the tests assert it on SQLite,
  PostgreSQL 18, MySQL 8.4, SQL Server 2022 and OpenSearch 3.10 and 2.19). On PostgreSQL a column that can hold NULL is
  ordered with `NULLS FIRST` or `NULLS LAST`, which an index in the default order does not serve (INFERRED from
  PostgreSQL's documentation), so an app that sorts a large table by such a column declares its index `NULLS FIRST`; a
  column that cannot hold NULL is ordered plainly and keeps its index.
- **Priority:** must

#### PRD-O3

After the user's order, last, a tie-breaker on a unique key (the primary key, or the key PRD-D11 declares) follows the
direction of the first applied order entry (PRD-O8; a skipped entry does not decide), so descending is the exact reverse
of ascending. This holds for fields of one value: OpenSearch sorts a field of several values by its least value
ascending and its greatest descending, so there the two are not reverses (`docs/databases.md`).

- **Reason:** Pages are deterministic, a tie never splits across a page boundary, and reversing the order reverses the
  rows.
- **Priority:** must

#### PRD-O4

With no order in the request, the rows come in the tie-breaker's ascending order.

- **Reason:** A stable first page.
- **Priority:** must

#### PRD-O5

A text-only OpenSearch string column (PRD-D13) is unorderable by default, so an order on it is refused or skipped as
PRD-O1 says; declaring it orderable raises `SchemaError` at construction.

- **Reason:** OpenSearch rejects the whole search on an analysed-text sort, so an entry the request marks orderable is
  refused rather than sent; a request-unorderable entry is skipped as PRD-O1 says.
- **Priority:** must

#### PRD-O6

Text order is the database's collation; the library adds no collation of its own.

- **Reason:** Portable and predictable per database; see the non-goals.
- **Priority:** must

#### PRD-O7

OpenSearch sorts a string column on its keyword field (PRD-D13).

- **Reason:** Sorting needs the unanalysed form.
- **Priority:** must

#### PRD-O8

Order entries apply in request order, the first applied entry primary; a skipped entry (PRD-O1, PRD-P21) drops out, and
the next applied entry takes its place. An entry on a column that an earlier applied entry already orders by is skipped
too, whatever its direction: it can change nothing.

- **Reason:** DataTables sends a multi-column order with its primary column first (INFERRED from its multi-column
  ordering, where shift-click adds a column after the others). A column named twice sorts by its first entry alone, and
  leaving the second out bounds the entries applied by the declared columns: SQLite refuses an ORDER BY of 2,000 terms
  (MEASURED 2026-11-22: a request with 1,999 order entries was answered, one with 2,000 failed in the database). SQL
  Server refuses an ORDER BY that names a column twice (MEASURED 2026-11-22 on SQL Server 2022: error 169, "A column has
  been specified more than once in the order by list").
- **Priority:** must

#### PRD-O9

With a key list and no applied order in the request, the rows come in the list's order.

The list's order is the order in which the keys were passed (PRD-F48); the library does not score or reorder them. No applied
order is PRD-O4's case: a request without `order`, one whose `order` is empty, and one whose every entry is skipped
(PRD-O1, PRD-P21), in a form body and in a JSON body alike. A key listed twice ranks at its first place, and a key that
matches no row is ignored. A row the database matched under another spelling of a listed key (a case-insensitive
collation) comes after every ranked row, in the tie-breaker's ascending order (PRD-O4); on OpenSearch the cluster
reports the key each row matched, so a row its key field's normalizer matched ranks at that key's place. With
an applied order the list only filters, and the rows are ordered as PRD-O3 and PRD-O8 say. With a bounded filtered
count (PRD-C20) the pages are the first N matches in the list's order.

- **Reason:** The list's order is the search's answer, and a column order the user chose wins as it always does.
  DataTables sends its default order `[[0, 'asc']]` on every request, so a DataTables page that wants the list's order
  sets `order: []`, or the route clears `params.order`; SvelteDT sends no order until the user sorts
  (hniedner/sveltedt#1730). Every backend ranks the same way: it reads every matching row (OpenSearch refuses
  more than `max_result_window` of them, PRD-C12), sorts them by each key's first place in the list and slices the page, since ranking in
  the engine would double SQL's bound parameters, need a script on OpenSearch and a second read on MongoDB (#547).
  OpenSearch ranks by the clause the cluster matched, not by the row's source, which holds the value as it was sent,
  not as it was indexed (#551).
- **Priority:** should

#### PRD-O10

With a query vector and no applied order in the request, the rows come nearest first, a tie in distance broken by the
unique key.

No applied order is PRD-O9's case. The database orders the rows kept by their distance, then by the key, so a tie
follows the key column's own order (PRD-O6). With an applied order the query vector only filters, and the rows kept
are ordered as PRD-O3 and PRD-O8 say. With a bounded filtered count (PRD-C20) the pages are the first
`max_filtered_count` rows of those kept in the request's order: nearest first, or the applied order.

- **Reason:** The distance is the search's answer, and a column order the user chose wins, as with a key list
  (PRD-O9); a page that wants the nearest first sets `order: []`, or the route clears `params.order`. The database
  breaks ties because the exact rows and the index's rows must come in one order whichever a request takes (PRD-C21),
  and an index returns rows slightly out of distance order (decision 029).
- **Priority:** should

#### PRD-O11

With a query text, a query vector and no applied order in the request, the rows come in fused order, a tie broken by
the row's place among the nearest rows, then among the text matches.

The fused order is PRD-F50's sum, best first. A row missing from the nearest rows comes after every row in them on a
tie, and the place among the text matches decides between two such rows. The rows' keys are never compared in Python:
each half is ordered in the database (PRD-O10). With an applied order the fused rows are ordered as PRD-O3 and PRD-O8
say.

- **Reason:** Python orders text keys by code point where the database orders them by collation, so a tie broken by
  the key in Python would differ from the database's own order (decision 029, point 3); each half's place is the
  database's answer.
- **Priority:** should

### 4.5 Counts and paging (C)

#### PRD-C1

`recordsTotal` counts the rows under the base filter and the scope.

- **Reason:** DataTables' meaning; SvelteDT shows it as the pager's unfiltered total (its PRD-B26).
- **Priority:** must

#### PRD-C2

`recordsFiltered` counts the rows after every filter.

A table that bounds the filtered count answers the bound in its place when more rows than the bound match
(PRD-C20).

- **Reason:** DataTables' meaning; SvelteDT's table and pager total.
- **Priority:** must

#### PRD-C3

A `start` at or past the end answers an empty page with both counts; this wins over PRD-C12.

On SQL, where the counts run before the page, a `start` at or past a filtered count taken for the request runs no
page statement; past a total read from the total cache, which may predate rows added since, the page still runs.

- **Reason:** The client recovers by paging back; an error would hide the counts. The page statement past the end
  sorts every matching row only to skip them all.
- **Priority:** must

#### PRD-C4

SQL counts with `COUNT(*)`.

A bounded filtered count (PRD-C20) counts a subquery cut at one row past the bound.

- **Reason:** Exact counts.
- **Priority:** must

#### PRD-C5

SQL pages with OFFSET/LIMIT.

- **Reason:** Every supported dialect has it.
- **Priority:** must

#### PRD-C6

SQL selects only the declared columns.

With the list's order (PRD-O9), a query vector or a query text (PRD-F50), alone or beside the vector, the key is also
selected, under a private label, and never reaches the row. The child columns `ChildVectors` declares (PRD-D26) are
declared columns of the child.

- **Reason:** Undeclared columns never leave the database; the key is read to rank the rows (PRD-O9) and goes no
  further.
- **Priority:** must

#### PRD-C7

OpenSearch returns the page and the exact filtered count in one search.

- **Reason:** One round trip where possible.
- **Priority:** must

#### PRD-C8

`recordsTotal` reuses the filtered count when nothing beyond the base filter and the scope applies.

On SQL, a cached total (PRD-C14) then answers both counts and no count runs, except for a request for all rows
(PRD-P13): its filtered count always runs, answers both, and is cached.

- **Reason:** The second count would give the same number. A cached total makes the two counts stale together, never
  a filtered count above the total. All rows are sized by a fresh count, so a table that grew within the TTL is
  refused, never cut short (`docs/decisions/019-the-filtered-count-on-large-tables.md`).
- **Priority:** must

#### PRD-C9

On OpenSearch, a count that is only a lower bound is replaced by an exact count.

- **Reason:** Never an approximate total.
- **Priority:** must

#### PRD-C10

An OpenSearch page is served when `start + length <= max_result_window` (the ordinary way) or
`recordsFiltered - start <= max_result_window` (by reversing the sort and the page). `max_result_window` defaults to
10,000 and can be set per table; one that is not a whole number of at least 1 raises when the table is built. A
reversed page flips every sort entry, the unique key included, a missing value staying the lowest, and asks for
`from = max(0, F - start - length)` and `size = min(length, F - start)`, F being `recordsFiltered`, so that
`from + size = F - start`; each flipped entry names the sort `mode` of its original direction, and the hits are shown
in the reverse of the order they come in.

- **Reason:** "Last page" on a large index is an ordinary press in DataTables' default pager (READ, 3.1.6
  dataTables.mjs:11757-11763, :11785-11797); the reverse sort reaches it within the window.
- **Priority:** must

#### PRD-C11

To decide PRD-C10, the filtered count, plus the total count when PRD-C8 does not reuse it, may run before the page
query; with a query vector, so may the queries by which PRD-C21 finds the nearest rows (its counts, the rows nearest
without the filter and the lookup of the indexes that takes, the nearest rows) and, for a short answer, the reading of the database's setting, and with a query text the text matches' query (PRD-F50);
in a ranked list's order on OpenSearch the search that reads the list's rows gives the count itself (PRD-F48), so it
runs before a refusal and no list needs a second request; these are the only queries that may run before a refusal. With a query vector the filtered count is the number of
rows kept (PRD-F49, PRD-F50), so `page_out_of_range` is decided by it. On every backend they also run first for a request
for all rows (`length` `-1`, PRD-P13), which the filtered count decides and, on OpenSearch, sizes. The filtered count
is a `_count` of the search's own query, so it is exact whatever a search's total says (PRD-C9).

- **Reason:** Telling a near-end page from a middle one needs the total, and all rows are answered only when the
  count says they fit; an OpenSearch search takes no size of "all".
- **Priority:** must

#### PRD-C12

Any other OpenSearch page beyond `max_result_window` is refused with `page_out_of_range`, and the answer carries the
real `recordsTotal` and `recordsFiltered`. The library never changes cluster settings such as `max_result_window`.
On every backend, a request for all rows of which more match from `start` than its maximum (PRD-P13) is refused the
same way, with a text of its own. On OpenSearch that maximum is the smaller of the request's and `max_result_window`:
all rows that fit it are a page of `recordsFiltered - start` rows, which PRD-C10 always reaches, the ordinary way or
reversed, so all rows are never refused with the window's text, which sends the user to an earlier page that a table
with paging off does not have.
A request in a ranked list's order (PRD-O9) that more than `max_result_window` rows match is refused the same way,
whatever its page, with a text of its own that names the ways out: the search reads no more rows than the window, so the
best-ranked row can be one it did not read. A `start` at or past the end is still PRD-C3's empty page.

- **Reason:** OpenSearch would reject it; the counts let a client offer a way back (DataTables logs the `error`, READ
  3.1.6 dataTables.mjs:5517-5519, and still shows the counts, INFERRED from :5609-5611 and :5712-5713). Owner's decision of 2026-11-19 for 1.0: the first and last pages always work (PRD-C10, PRD-C11), and a
  sequential `search_after` route waits until users hit the limit.
- **Priority:** must

#### PRD-C13

A reverse-sorted page may drift if the index changes between the count and the page, as offset paging always can; no
point-in-time is held.

- **Reason:** A point-in-time per request costs a server resource for a drift offset paging already has.
- **Priority:** must

#### PRD-C14

`recordsTotal` can be cached by a caller-supplied TTL cache that holds at most a set number of totals, the oldest
dropped first.

This is `TotalCache`; a store the application supplies sets its own bound (PRD-C18). The bound defaults to 10,000
totals, about 2.6 MB. A deployment with more distinct scopes active within one TTL raises it, or most of its requests
count. A bound that is not a whole number of at least 1, and a TTL that is not a number of seconds above 0, are
refused when the cache is built; an infinite TTL keeps a total until it is dropped for room.

- **Reason:** An unfiltered count of a large table is costly; the bound keeps a scope per user or tenant from growing
  the cache without limit. The oldest total is also the one nearest its expiry, and a read changes nothing, so the rule
  is one sentence (`docs/decisions/008-total-cache-eviction.md`).
- **Priority:** must

#### PRD-C15

Two tables that differ only in a bound value (e.g. per tenant), in the source or in the base filter, two requests to
one table that differ in their scope, and two data sources never share a cached total: the cache key covers the
count's statement or query exactly, with its bound values, and whose data it is.

Whose data it is: the `cache_namespace` that `fetch` or `fetch_sync` is given, else the engine's pool (SQL) or the
client (OpenSearch, MongoDB) for as long as it lives, so without a namespace no two engines, clients or processes
share a total. Beside a namespace the key holds, on SQL, the user, host, port and database of the engine's URL, and no
password or token; where the URL names no database, or adds more than plain settings, the engine's pool stands for it,
and processes share nothing. The key also holds, on SQL, the dialect and the `schema_translate_map` of the connection that runs the
count, on OpenSearch the index, and on MongoDB the database and the collection. A bound value is written exactly (JSON
with a `Decimal`, a date, a time, a `UUID`, bytes and an `Enum` member tagged with their type; on MongoDB the BSON); a
request with a value that has no exact text reads and keeps nothing in a cache. A `cache_namespace` that is not a `str`
raises `TypeError`, an empty or blank one `ValueError`.

On SQL a statement may ask the database who the user is, and is then the same for two users. A request reads and keeps
nothing in a cache where a limit holds SQL text, a construct of the app's, or a function or an operator not known to
answer everybody alike; and where the SQL, as it is sent, calls a function or an operator not known to answer everybody
alike, names a value of the session or a relation of the database's own, or cannot be read (a comment, a backslash). A
`cache_namespace` changes nothing in that, as it names a data source and no user. The library logs the WARNING
`datatables_cache_unused` once for each table and such part, and names both. A view, a temporary table and an Oracle function written
without parentheses do not show in the SQL (`docs/usage.md`).

Two requests with equal scopes may share a total within the TTL. That is a saving the cache happens to make, not a
promise: nothing may rely on it.

- **Reason:** A shared total would show one tenant another's count. Neither a URL nor a client's settings say which
  data a source reaches (two servers behind one address, two in-memory databases), so only the app can name a source
  that several processes share: the namespace is its word, never the client's.
- **Priority:** must

#### PRD-C16

A cached total ends by its TTL, by an explicit call, or by being the oldest when the cache is full; the library
registers no global hooks on engines or pools.

A store the application supplies (PRD-C18) decides itself when a total ends; the library still registers no global
hooks, so an application that must show a write at once gives the table a store of its own and empties it after the
write.

- **Reason:** Global hooks would surprise an app.
- **Priority:** must

#### PRD-C17

One budget of conditions per request, the same on every backend, keeps every request the library builds within
every supported database's limits.

One word on one column, one list value and one range each count one condition, and a request of more than 960 is
refused with `request_too_large` before anything is queried (PRD-E3); no backend builds its query, and the plan builds
the global, fixed and grouped searches over all their columns only until the budget is passed. The global search counts a word once for each
column it covers, so alone it allows 16 words over 60 columns, 8 over 120, 4 over 240, 2 over 480 and 1 over 960;
every column search word, fixed or grouped search word (PRD-F46), list value, range and criterion takes one from
that, and so does each key of a ranked list (PRD-F48): a list of n keys leaves 960 - n for the request, and a request
over the rest is refused with `request_too_large` as any other. A word that a request repeats over the same columns
counts each time and is asked of the data source once. A `base_filter`, a scope and an
expression column add conditions of their own, which the budget does not count.

On SQL the library's statements run with a cache of compiled statements of its own, one for the process, which holds
at most a weight of 200,000 (a character of SQL weighs one and a bound parameter nine; at most about 23 MB measured, for a select of 300 to
1,000 columns ordered by one) and drops
the statement used longest ago first, not with the engine's, which keeps a number of shapes whatever their size: a
request decides its statements' shape, so a client could fill the engine's. It serves the library's statements alone,
in place of the engine's cache and of any `compiled_cache` the app sets, so `query_cache_size=0` does not turn it off.

- **Reason:** A request a client can send must never fail on a database's limit: SQL Server's parameters or SQLite's
  expression depth. The number is measured, not computed (`docs/decisions/005-the-largest-request-the-bounds-allow.md`),
  and the table above is what it allows of a wide table's global search, which costs words times columns. A ranked
  list counts, unlike a base filter, because its size changes with every request and each key is a bound parameter;
  going over is the client's part of the request, so it is answered, never raised.
- **Priority:** must

#### PRD-C18

The total cache is any object with `get` and `put`; `TotalCache` is the in-process one.

The table is given the object as `total_cache`: a `TotalStore` (sync methods) or an `AsyncTotalStore` (coroutine
methods, for `fetch`); an `OptionsCache`, and an object without a callable `get` and `put`, raise `TypeError` when
the table is built. `fetch_sync` refuses an async store with a `TypeError` that names the fix: before anything is
queried when `get` or `put` is a coroutine function, at the first store call when a plain method returns an awaitable.
An exception from the store propagates, so the request fails.

The library hands the store a key that is an opaque SHA-256 digest of what PRD-C15 names, never a bound value. The key
is the same in two processes only under one `cache_namespace` (PRD-C15), and may change between releases, which gives
a miss and never a wrong total. A store is in use because it was given, not because it
is truthy. The protocol has no `clear`: an application that needs fresher totals than a TTL gives, owns its store and
empties it itself.

- **Reason:** An application that runs several processes, or has a cache of its own, can share totals without the
  library choosing the store; the digest keeps personal data in a bound value out of it.
- **Priority:** should

#### PRD-C19

The option lists of PRD-R8 can be cached by a caller-supplied `OptionsCache`, a TTL cache that holds at most a set
number of listed values, the oldest list dropped first.

The table is given it as `options_cache`; any other object raises `TypeError` when the table is built. Its bound and TTL
are refused as `TotalCache`'s are (PRD-C14). A list is kept per column under an SHA-256 digest of what the list is read
from: whose data it is (PRD-C15), the column's declaration, and on SQL the list's statements with their bound values, on
OpenSearch the index, the base filter, the scope and the column's aggregation. So two scopes, two base filters or two columns never share a list, by
PRD-C15's rule. A column with more entries than `max_options` is kept as such: it is not read again, and its WARNING is
logged when it is read, once per TTL. A cached list can be up to the TTL old: a value can be listed that no row holds
any more, and an entry's `total` can differ from the rows its selection finds. The counts of PRD-R8's cascade and
view-total modes are read fresh. On SQL a request in those modes that filters reads its lists with them and puts the
lists in the cache, unless the cache holds a column as over `max_options`, while one that filters nothing answers the
cached lists, so within a TTL the totals shown can change between the two. On OpenSearch the counts are attached to the
cached list, so an entry's `count` can exceed its `total`, and a value the cached list lacks is not counted; on a
request that filters nothing they are the cached totals, as old as those. A list ends by its TTL, by `clear()`, or by
being the oldest when the cache is full, and the library registers no global hooks (PRD-C16). The bound defaults to
100,000 listed values (an entry counts one, a column over `max_options` or with no entry one), about 15 MB for values of
40 characters and 37 MB at 255; a list of more than the bound is not kept, and a bound below 1 is refused when the cache
is built.

- **Reason:** A list that fits under `max_options` reads every row of the column, or every entry of its index, on each
  request that asks for lists, which is every draw (SearchPanes asks on every one, ColumnControl's are on every
  answer), while SearchPanes' default mode shows the first answer's lists only. Measured on SQL, that is 3 to 70
  times the rest of an unfiltered draw, and an index does not make it cheap
  (`docs/decisions/021-the-cost-of-the-option-lists.md`). It is off unless given, as `total_cache` is, since a
  cached list can be stale. Only the in-process class is accepted: a cached list holds stored values, and no store protocol
  is added until an application asks for one (adding it later widens the accepted type, which breaks no caller).
- **Priority:** should

#### PRD-C20

A table may bound the filtered count: with `max_filtered_count` set to N, a search that more than N rows match answers
`recordsFiltered` N and `recordsFilteredBounded` true, and its pages are the first N matches in the request's order.

`SQLTable` and `MongoTable` take the option; `SearchTable` does not (section 5). It is off by default (`None`); any
other value that is not a whole number of at least 1 raises `TypeError` or `ValueError` when the table is built. The
bound applies to a request that filters beyond the base filter and the scope: the count reads at most N + 1 matches, and
N or fewer are answered exactly, with the key false. A request that filters nothing answers the total as its filtered
count (PRD-C8), exact and uncut, with the key false. A page of a bounded search ends at the Nth match, and one from
`start` N on is the empty page with both counts (PRD-C3); all rows (PRD-P13) from a `start` before N are refused with
`page_out_of_range`, the counts and the key, as they would be cut short. The key is on every answer of such a table
that carries its counts, a cached total's included, and on no other answer: not on a refusal that carries 0 and 0, and
never from a table without the option, whose answers are unchanged. `recordsTotal`, the total cache and the option lists'
counts (PRD-R8) stay exact, so a pane can show a count above N.

- **Reason:** On SQL a search that matches many rows is as slow as its filtered count, which reads every match: about
  0.4 s per million rows, while its page takes about 1 ms (`docs/decisions/019-the-filtered-count-on-large-tables.md`);
  cut at N + 1 the count costs what the page does (`docs/decisions/026-the-bounded-filtered-count.md`). DataTables has
  no count that means "at least", so the key lets a page say "more than N" (`docs/usage.md`). It is opt-in, as it
  changes what a count means. An OpenSearch exact count costs milliseconds (decision 019), and its reversed last page
  (PRD-C10) counts from the true end, so `SearchTable` takes no bound.
- **Priority:** should

#### PRD-C21

On SQL, up to a stated number of matching rows, a request's filters never make its nearest rows worse than what the
index finds without them; an unfiltered request above `max_exact_rows`, and a filtered one above that number, get the
database's answer under the adopter's index and settings.

A count of the rows the filters leave whose vector is not NULL (under child vectors, the child rows), cut at
`max_exact_rows` + 1, decides first. At or below the bound the nearest rows are computed for every matching row and
sorted, so no index orders them; they are the `top_k` smallest distances, ties broken by the key (PRD-O10). Above it:

1. Without a filter, the nearest-rows query is the one an index serves, and the database's answer is ranked as PRD-O10
   says.
2. With a filter, where the table leaves `max_exact_rows` `None`, `top_k` is at most 100 and an index serves it, the 1,000 rows nearest to
   the query vector are read as the index gives them without the filter, and the filters are applied to them after the
   limit. When at least `top_k` rows are left (under child vectors 1,000 child rows are read, and distinct rows
   counted), the nearest `top_k` of them are the answer: such an answer has the index's recall, and is not exact.
3. Otherwise a second count, cut at 500,001, runs, and at most 500,000 matching rows are answered exactly, by a query
   that no vector index can serve and that PostgreSQL can run on several cores.
4. Above 500,000 the index answers as it does without a filter, and a full answer logs the WARNING
   `datatables_nearest_rows_approximate` with the fields of `datatables_nearest_rows_short`, `cause` `filtered` and
   `fix`, what the app can do. Where no index can serve the draw the answer is exact, which the WARNING allows for; else it can miss some of the true nearest rows, or nearly all of them (section 5).

A `max_exact_rows` the table sets is the only bound: above it the index answers every request, filtered or not, and a
full answer logs nothing. The numbers 1,000, 100 and 500,000 are no settings. A filter is a condition of the request, the
scope, the base filter or the table's source itself, which may leave rows out: every source but a `Table` and an alias of
one counts as filtered, a select of columns alone included, as its condition can be added when it is compiled
(single-table inheritance); on `DjangoTable`, a QuerySet with a condition, `distinct()`, `extra()` tables or an inner
join, one of a model that inherits another's table, and one whose vector is read across a relation. So an unfiltered
request over such a source is answered by step 2, which its rows pass, or, with a `top_k` above 100, by step 3; an
explicit `max_exact_rows` gives the index's answer back.

Step 2 reads the stored table that holds both the key and the vector (the model's own or its parent's on `DjangoTable`),
and is left out where a found row could not be told from another or no index bounds the reading: where the key and the
vector are not columns of one table (a computed vector, SQL text of the app's, a forward path or an annotation), or the
database does not hold the key unique there on its own (by a valid unique index of that column alone, without a WHERE
clause and not deferrable, whatever the `Table` declares; the `parent_key` of child vectors needs none), for a distinct QuerySet, a table that aggregates, a child source
that counts as filtered, and a table without a valid HNSW or IVFFlat index of the declared distance over `vector_type`
without a WHERE clause, on the column itself or, under `'halfvec'`, on its cast to `halfvec(dimensions)`. Both indexes are looked up in the catalogue by one statement of each query that would run step 2, and
never on a table that sets `max_exact_rows`; on a partitioned table they are the ones on the table itself, valid once every partition has its own, and a table that others inherit
from (`INHERITS`) has none that serves. What a database view or a row-level security policy leaves out is not seen
(section 5).

An answer of the index with fewer than `top_k` rows (steps 1 and 4) reads the
index's iterative-scan settings (`hnsw.iterative_scan`, `ivfflat.iterative_scan`) in a second statement on the same
connection: when neither is on, or neither is known (pgvector before 0.8.0), the request raises `SchemaError`, whose
message names both settings with the values the server gave (`off`, or not set), how to set them for the role or the
database, and the floor 0.8.0; otherwise the rows
found are kept, `recordsFiltered` is their number, and the WARNING `datatables_nearest_rows_short` names the table's
vector field and the `max_exact_rows` in effect, with `cause` `short` (PRD-D26 gives the other cause). With one setting on and the other off, a short answer is kept, as
the library cannot tell which index answered. A short answer is never run again exactly, and gets no error code. The
rule holds for every nearest-rows query of a request, each deciding for itself, the `searchPanesLast` pane's of PRD-R8
included: one whose only filter is that pane's own selection is drawn without a filter.

On SQLite, on DuckDB, on Oracle, on MariaDB and on SQL Server the nearest rows are exact at every size, as none has an
index the library uses for them unasked (DuckDB's `vss` extension is experimental; on Oracle every such statement asks
for an exact answer, `FETCH EXACT`, so an HNSW or IVF index on the column changes nothing; MariaDB's
vector index serves no statement the library writes, as it can fill a filtered page with wrong rows (#692); SQL Server's vector index filters after its
search, which cannot keep `top_k` rows under a filter, decision 036): no count runs before the nearest-rows query, and
`max_exact_rows` is validated and has no effect, so one declaration serves PostgreSQL, SQLite, DuckDB, Oracle, MariaDB
and SQL Server.

The query computes each distance once (under child vectors, each child row's, grouped to the row's nearest), sorts a
row without one (a zero vector under cosine, an element that is NaN) last, and such rows are left out of the rows kept;
on MariaDB, which sends a zero vector's cosine distance as 0.0, such rows are left out before the sort, by a test
(`d = d`) that also makes MariaDB read the query vector once instead of once a row; on SQL Server, which gives a zero
vector's cosine distance as 1.0, a zero vector is left out by its norm (`VECTOR_NORM`) with the rows without a vector,
and so is one shorter or longer than SQL Server measures an angle by.
Its time grows with the rows the filters leave, and from a cold disk
it can grow beyond the cost of reading the whole table (decisions 030, 034, 035, 037 and 038).

Oracle is the exception where the table sets `max_exact_rows`, but not under child vectors. The count of PostgreSQL's
then decides first, but where every size is answered exactly anyway. Above the bound a request without a filter asks
for the index's answer (`FETCH APPROX`), ranked as PRD-O10 says, and one with a filter, of a `top_k` of at most 100,
is answered by step 2 above, where the catalogue shows a valid, visible HNSW index on the vector column and a usable
unique index of the key column alone (which Oracle makes for a primary key or a unique constraint that is not
deferrable), both looked up by one statement. An answer of fewer than `top_k` rows is not kept: it and every other
filtered request are answered exactly, at every size, and nothing is logged. An index the catalogue shows and Oracle
does not take, one of another distance or one not loaded, raises nothing: the rows are right, and each such request
measures the whole table, a filtered one too (decision 041).

On the search engines the nearest rows are the engine's answer, but for the exact ones of Elasticsearch below: one nearest-rows query, the request's
filters inside it, sorted by the score and then the unique key, whose first `top_k` hits are the rows kept. OpenSearch is
asked for more neighbours than that, as an engine asked for `top_k` can fill the page with others than the nearest: a `k`
of the declaration's `candidates`, or where it sets none of 10,000 with a filter, else twice `top_k` and at least 500 (decision 042). Elasticsearch is asked for a `k` and
`num_candidates` of the declaration's `candidates`, or of six times `top_k` and at least 2,000, with `rescore_vector` at an `oversample` of 1.0, which
scores as many again from the stored floats (decision 042). That `oversample` takes the place of the mapping's own, a larger one included:
where the mapping would have more scored again, `candidates` set to that number brings it back, up to 10,000. A page can still miss some of
the nearest, and on Elasticsearch, under a filter whose documents lie far from the query, most of them (#727). So there a request with a filter (its own, the
`base_filter` or a `scope`) first counts the documents with a vector its filters leave, under `nested_vectors` the nested vectors, and at or below `max_exact_rows`
(10,000 when it is `None`) one `script_score` search scores each by the declared distance, with the script of `distance_column` (PRD-D25), and the nearest rows are exact.
Above it the nearest-rows query above answers, and, while `max_exact_rows` is `None`, the WARNING
`datatables_nearest_rows_approximate` says so, with the vector field, the `max_exact_rows` in effect, `top_k`, the rows found, the `cause` `filtered` and what to do; a number the
table sets is its own bound, and nothing is logged above it, as on PostgreSQL. A table that sets `candidates` and not `max_exact_rows` has the nearest-rows query alone, and
one that sets both has it above `max_exact_rows`. Where Elasticsearch answers the scoring search with a 400, or in part, the
nearest-rows query answers instead, as it would alone, with one such WARNING of the `cause` `refused`, which holds no number of rows and, but for a cluster that refuses scripts, names
the engine's type of the error, never its reason. A cluster that refuses scripts (`search.allow_expensive_queries` false, no inline scripts, or none in a score) is told of once for each
client and from then on sent neither the count nor the script through it, until the application starts again; any other failure is met, and told of, again on each request. A count
answered in part, or cut by a timeout, leaves the request to the nearest-rows query with nothing logged. Any other error of either raises. A count of none leaves the answer to the nearest-rows query. The rule holds for the vector half of a fused request (PRD-F50) and for the draw of the
`searchPanesLast` pane (PRD-R8), each under its own filters. An answer of
fewer than `top_k` hits is not told from fewer matching documents, so it raises nothing and logs nothing. Two copies of
a shard can answer an approximate query differently (the engine's tool is `preference`), and Faiss's recall is lower
than Lucene's (decision 029).

- **Reason:** The exact rows are always right and, with an index serving the filter, cost under ~40 ms up to ~10,000
  matching rows; an approximate index under a filter can silently lose rows or come back short. pgvector 0.8.x, which
  managed services ship, leaves its iterative scan off (`docs/databases.md`), so an answer holds at most
  `hnsw.ef_search` rows, fewer under a filter: an error naming the setting is the fix, where a short page would hide it.
  An index applies a filter after its search, so under one whose rows lie far from the query it returns a full page of
  wrong rows with nothing to tell; the rows it finds without the filter hold enough of the filter's when these lie near
  the query, and where they do not, an exact answer costs under a second or so up to the ceiling. Above it an exact
  answer has no bounded cost, and a client could trigger it; the user cannot fix a short answer,
  so it is no user error (PRD-E2). An app that sets `max_exact_rows` has chosen its bound, and keeps it. The library sets no pgvector setting: a setting changes the app's own vector queries
  too. The measurements are [decision 029](decisions/029-search-by-meaning.md) and, under a filter,
  [decision 039](decisions/039-a-filter-far-from-the-query.md); SQLite's are
  [decision 030](decisions/030-search-by-meaning-on-sqlite.md) and, for child vectors and FTS5,
  [decision 031](decisions/031-child-vectors-and-full-text-on-sqlite.md).
- **Priority:** should

### 4.6 Errors (E)

#### PRD-E1

A request the user can fix is answered, not raised: the response carries an `error` text and an `errorCode`. Its
`recordsTotal` and `recordsFiltered` are 0 and its `data` is empty, even when the queries of PRD-C11 ran before the
refusal; only `page_out_of_range` carries the real counts (PRD-C12).

- **Reason:** The user changes the filter; the app needs no error handling for it.
- **Priority:** must

#### PRD-E2

The user-error codes are `invalid_filter`, `invalid_character`, `value_too_long`, `too_many_words`,
`request_too_large`, `invalid_date`, `invalid_number` and `page_out_of_range`, documented and stable. The list is
closed: a release answers only the codes its documentation lists, and from 1.0.0 a code is added only in a major
release, whose notes say so. A client treats a code it does not know as a refusal of the request and shows `error`. The
codes are the type `ErrorCode` and, at run time, the set `USER_ERROR_CODES`.

- **Reason:** A frontend maps codes to its own messages; SvelteDT can show the reason at the field. A control character
  has a code of its own because the user cannot see it, so a frontend needs to say more than "invalid filter" (owner's
  decision of 2026-11-21). A client written for an earlier list must still handle a later one.
- **Priority:** must

#### PRD-E3

The code follows the first mistake in this order: (1) a control character (PRD-F15) is `invalid_character`, a value over
255 code points (PRD-F14) is `value_too_long`, search text of more than 16 words (PRD-F14) is `too_many_words`, and a
structure over the bounds (PRD-F38) is `invalid_filter`; within step 1 the first mistake is the one found first in the
order the request is read, the global search, then its fixed searches, then the groups, then the fixed groups (PRD-F46),
then the column searches in the request's order (within one column the plain search, then its fixed searches, then the
ColumnControl search, then the ColumnControl list), then the SearchBuilder tree (its structure,
then its criteria in document order), and within one filter a control character in any of its values, then any value's
length, then the words; last in step 1, after all of those, a request of more than 960 conditions (PRD-C17) is
`request_too_large`, counted over the parts the plan holds, so a part left out for a mistake is not counted, and a
request over the budget only through such a part is answered with that mistake, and with `request_too_large` once it is
fixed; (2) a value whose format a date or number column cannot read is `invalid_date` or `invalid_number`, including
several words, `!` or quotes on an OpenSearch date column (PRD-F34) or number column (PRD-F33); (3) a readable value
outside the range is `invalid_date` for a day after the last day (PRD-F24) and `invalid_number` for a number its SQL
column does not take (PRD-F25: outside an integer's range, signed or unsigned, or of more than 38 digits in all on SQL
Server on a `Numeric` column, or wider than DuckDB compares with the column, or outside an Oracle `NUMBER`, or of more than 16,383 digits after the decimal point on any backend); (4) every other
filter error, a boolean value outside PRD-F43's set and a value that a SQL column's `Uuid` or `TypeDecorator` does not
take (PRD-F9) included, is `invalid_filter`; (5) only then, a page of PRD-C12 is
`page_out_of_range`, since it needs a valid count.

Within each of steps 2 to 4, the first mistake is the one found first in step 1's read order: the global search, then
the column searches in the request's order (within one column the plain search, then the ColumnControl search, then
the ColumnControl list), then the SearchBuilder tree's criteria in document order. Within step 3, a mistake against a
limit of every column comes before a number the column's own type does not take: a day after the last day of PRD-F24
or a number with more digits after the point than PRD-F25 allows, in read order, then a whole number outside an
SQL integer column's range, more than 38 digits on SQL Server, wider than DuckDB compares or outside an Oracle `NUMBER` (PRD-F25), or a number an OpenSearch field type refuses
(PRD-D23), in read order.
A refused order entry (PRD-O1, PRD-D6) is a mistake of step 4, so a mistake of step 1, 2 or 3 anywhere in the request
is answered before it.
A number that is not finite, such as `1e400`, is a value its column cannot read: a mistake of step 2.
Step 5 covers the refusals of PRD-C12: an OpenSearch page beyond the window, a ranked list's order over more matches
than the window, and all rows (`length` `-1`) when more match than their maximum (PRD-P13).

- **Reason:** One code per kind of mistake, decidable when a request holds several.
- **Priority:** must

#### PRD-E4

An `error` text names the exact condition and how to fix it, as far as that is known when the mistake is found. It is
fixed per case apart from declared names and limits the server holds (an integer column's bounds, the digits a number
may have, the result window, the last date there is), and never quotes the user's input.

- **Reason:** A user can act only on a text that says what is wrong and what to do (owner's rule of 2026-11-21). Echoing
  input invites injection into logs and pages; a declared name and a limit are the server's own text.
- **Priority:** must

#### PRD-E5

`query_failed` is set only by an app, through `DTResponse.query_failed(draw)`, the conventional shape for a failure it
catches.

- **Reason:** The library never answers its own failures.
- **Priority:** must

#### PRD-E6

A structural error raises `MalformedRequestError`, never `invalid_filter`. `MalformedRequestError` carries the request's
`draw` when it parsed as a valid integer, and none otherwise (PRD-A10).

- **Reason:** One the integrator fixes, the other the user.
- **Priority:** must

#### PRD-E7

Every user mistake is found while parsing, planning or building the query, before the page is queried (the queries
of PRD-C11 may run first). The filtered count runs first on every backend for a request for all rows (`length` `-1`), whose
refusal it decides (PRD-C12).

- **Reason:** A filter error is never a half-run query.
- **Priority:** must

#### PRD-E8

Everything else raises: a database error, a schema the table lacks, a partial OpenSearch answer. An exception raised by
a hook the caller supplies (a search-value transform or a row hook) propagates unchanged; it is never answered as a
user error.

- **Reason:** A server failure is not the user's to fix and must not look like an empty result.
- **Priority:** must

#### PRD-E9

An OpenSearch answer that does not cover every shard, or whose shard information cannot be read, raises
`PartialResultError`. An answer whose shards are all present but that timed out is partial too, and so is one of a
cross-cluster search in which a remote cluster gave no whole answer (`_clusters.skipped`, or Elasticsearch's
`failed`, `partial` or `running`, above 0, or fewer clusters `successful` than its `total`), whose shards no count of
`_shards` need hold. A total taken from a partial answer is never kept in the total cache. An answer with no shard at all, none failed
and no cluster skipped (a pattern that matches no index) covers every shard there is: it is the empty table, with
empty option lists, and each such answer logs the WARNING `opensearch_answer_no_shard` naming the index. The count and the scoring search of PRD-C21 on Elasticsearch raise nothing
and log no ERROR when they are partial, as the nearest-rows query then answers in their place, and raises when it is partial too.

- **Reason:** A partial answer is never shown as complete. A table on a pattern answers before the pattern's first
  index exists, which OpenSearch answers with no shard and no aggregations (RUN on 3.10.0, #393); the warning keeps a
  mistyped pattern from passing unseen, and `check_mapping` names it at start-up.
- **Priority:** must

#### PRD-E10

Logs never contain search values or client-supplied names.

- **Reason:** Search text can be personal data; client names are untrusted.
- **Priority:** must

#### PRD-E11

A refused name is logged only if the server declared it.

- **Reason:** A declared name is the server's own text.
- **Priority:** must

#### PRD-E12

Logging uses the standard `logging` module under the logger `datatables_backend`.

- **Reason:** Apps route it like any library's logs.
- **Priority:** must

#### PRD-E13

Each refusal, a `MalformedRequestError` raised or a user error answered (PRD-E1), logs exactly one WARNING with a fixed
event name per case, holding no client text and only server-declared names (PRD-E10, PRD-E11). A skip the requirements
allow logs nothing: an idle column or filter (PRD-P5), a column the global search leaves out (PRD-F32, PRD-F41,
PRD-F44), an order entry skipped (PRD-O1, PRD-O8), a nameless column (PRD-P21). No answer is partial: a request is
answered in full or refused.

- **Reason:** An operator sees every refusal once and can count them by event; an allowed skip is normal traffic
  (DataTables sends its default order and idle searches on every request), and logging it would bury the refusals.
- **Priority:** must

#### PRD-E14

An OpenSearch answer that is partial or unreadable (PRD-E9) is logged once at ERROR, naming the index and the shard
counts, never a value. A partial answer (a shard failed or missing, or a timeout) is logged as
`opensearch_answer_partial` with the index, whether it timed out and the counts of shards total, successful and failed;
one that cannot be read is logged as `opensearch_answer_unverifiable` with the index and the names of the fields it
could not read (`_shards`, `_shards.total`, `_shards.successful`, `_shards.failed`, `timed_out`, or `answer` when it is
no mapping), never their values.

- **Reason:** An operator must see a partial answer without the data it holds (PRD-E10).
- **Priority:** must

### 4.7 Rows and the response (R)

#### PRD-R1

Each row is a dict keyed by the client-facing names.

Every dump of an answer writes a binary value of a row (`bytes`, `bytearray`, `memoryview`, inside lists, tuples, sets
and mappings too, a mapping's keys among them) as its text where it is UTF-8 and as hex where it is not; the answer's
`data` keeps the values as the rows hold them. A value of a row that no JSON can hold fails the JSON dump with a
message that names the column, the value's type and the fix (a cast, or a row hook), never Pydantic's bare "unknown
type".

- **Reason:** The client never sees backend field names. A binary value that is no UTF-8 has no JSON form, so the
  answer could not be written at all; hex is how a person reads the true-binary columns of real schemas (hashes,
  `BINARY(16)` UUIDs, rowversions), and UTF-8 bytes stay the text they were written as before.
- **Priority:** must

#### PRD-R2

An optional row hook can reshape a row (e.g. through a Pydantic model).

The hooks are given as a `RowHooks` in `row_hooks`; any other object but `None` raises `TypeError` when the table is built.

- **Reason:** Apps shape rows without post-processing the response.
- **Priority:** must

#### PRD-R3

An optional hook adds `DT_RowId` to a row. A result of `None` or `''` adds none; any other, `0` included, is the
row's id.

- **Reason:** DataTables' row id. An integer key often starts at 0, and that row needs its id as much as any.
- **Priority:** must

#### PRD-R4

An optional hook adds `DT_RowData` to a row.

- **Reason:** DataTables' row data attributes.
- **Priority:** must

#### PRD-R5

`DTResponse` has exactly `draw`, `recordsTotal`, `recordsFiltered` and `data`, plus `error` and `errorCode` when set,
and the option lists of PRD-R8.

The option lists are under `searchPanes`, `columnControl` and `searchBuilder` (PRD-R8); every dump of the answer
(`to_dict()`, `model_dump()`, `model_dump_json()`, and so a FastAPI route annotated `-> DTResponse`) leaves out each
that has none, as it leaves out an unset `error` and `errorCode`.

`to_dict()` returns, as Python values, the JSON object `model_dump_json()` writes, so any JSON encoder sends the client
the values a FastAPI route annotated `-> DTResponse` sends, and a value of a row that no JSON can hold fails `to_dict()`
with PRD-R1's message; the answer's `data` keeps the values as the rows hold them (PRD-R7).

- **Reason:** DataTables' response, extended by the error code and by the lists its extensions read; an unused field
  invites drift. A dump of Python values is written by each framework's encoder in its own way (dates, durations,
  sets, NaN), so the same answer would reach the client in different forms.
- **Priority:** must

#### PRD-R6

`draw` echoes the request's `draw`.

- **Reason:** DataTables drops an answer whose `draw` is not the latest.
- **Priority:** must

#### PRD-R7

Row values are returned as the backend reads them, keyed as PRD-R1 says and changed only by the row hooks (PRD-R2 to
PRD-R4); the library never HTML-escapes a value. Escaping is the frontend's or the app's job. An option list's label
is no row value: PRD-R8 escapes it.

- **Reason:** DataTables renders `data` as HTML unless told otherwise, so a value is safe only where it is rendered;
  escaping on the server would double-escape for a client that escapes, and the library renders no HTML (a non-goal).
- **Priority:** must

#### PRD-R8

For a column declared with `options`, the answer to a request that asks for them lists each distinct value with the
number of rows that hold it, under the table's base filter and the request's scope; a list is sent whole or not at all.

A request asks for them when it holds `searchPanes_options`, which SearchPanes sends on every request. The lists are
`searchPanes.options`, keyed by the `data` of each request column whose declared column (PRD-P15) has `options=True`,
a `data` naming its column as PRD-F47 says: the first request column of that `data` decides, and a later one with
`options=True` does not list it. A declared column has its list under at most four keys, the first ones of the request,
in each of the three kinds of list below.
An entry is `{label, value, total, count}`: `value` is the value's text (a number in plain notation without trailing
zeros, a NaN or an infinity `NaN`, `Infinity` or `-Infinity`, a boolean `true` or `false`, an `Enum`'s stored text,
not a member's name); `label` is that text HTML-escaped (`&`, `<`, `>`, `"`, `'`); `total` is the rows
that hold the value under the base filter and the scope. `count` equals `total` unless `searchPanes_options` sets
`cascade` or `viewTotal` (PRD-F47); then it is the rows that hold the value under the whole request, every filter
included, except that in the list of the pane `searchPanesLast` names that pane's own selection is left out. When the
request filters nothing, `count` equals `total` and no count is read. With `cascade` or `viewTotal` and a query
vector (PRD-F49), the request's filters include it: a `count` is taken within the request's nearest rows, and in the list of the pane
`searchPanesLast` names within the nearest rows of the request without that pane's selection, one more nearest-rows
query; so a `count` of 3 can be followed by more rows when the entry is selected (section 5). Counts are read on each request that filters
and never cached, and an entry no row under the request holds has `count` 0. On SQL the list is read with its counts,
the two groupings joined on the value so that the database compares them, whatever spelling a collation names a group
by; where nothing but the pane's own selection filters (the list of the pane `searchPanesLast` names), its counts are
its totals and the rows are grouped once, on SQL and, without an options cache, on MongoDB. On OpenSearch the counts
are attached to the list's entries: a value the list does not hold (a list from an options cache, PRD-C19) is not
counted, and a column whose counts hold more values than `max_options` gets no list, as
when its list does. The rows PRD-F47's empty option
finds are one entry `{label: '', value: null}`, listed when there are any. Entries are in ascending order of the value
(numbers as numbers, `-Infinity` first and `NaN` last, as PostgreSQL orders them; text by code point), the empty entry
last. In a request that filters nothing else, selecting an entry finds exactly its `total` rows, unless PRD-F14 or PRD-F15 refuses its value, PRD-F25 refuses
it as a NaN or an infinity (`invalid_number`), or the list comes from an options cache (PRD-C19). A column with more
entries than the table's `max_options` (default 1000) gets no list, and the library logs the WARNING
`datatables_too_many_options` naming the column and `max_options` when it reads the column; a list is never cut. A
refused answer, `page_out_of_range` included, carries no SearchPanes or SearchBuilder lists, and the lists are read
after the page, or after the refusal.
ColumnControl sends no sign that a column has a list, so every request is taken to ask for its lists: every answer
`fetch` returns, a refused one included, carries `columnControl` when a request column's declared column has
`options=True`, keyed by that request column's non-empty `name`, else its `data`, the first request column of a key
winning; on a refused answer only these lists are read, without counts. With the table's `searchbuilder_options=True`,
which says that the page's SearchBuilder offers only listed and date columns, every answer that is not refused carries
`searchBuilder.options`, keyed by `data` as SearchPanes' lists are. Their entries are `{label, value}` (`ListOption`),
with `label` and `value` as in a SearchPanes entry and no counts, which neither client reads. ColumnControl's empty
entry is `{label: '', value: ''}`, which it sends back as the empty entry PRD-F45 reads; SearchBuilder's lists
have no empty entry, as its own `null` condition selects those rows. A column over `max_options` has no entry under
either key: ColumnControl then hides its list, and SearchBuilder fails on the client when a criterion moves to it from
a listed column (decision 017).
`options=True` is accepted on SQL for a column whose SQL type is a string type, an `Enum`, an integer type, a
`Numeric` that is no float, or a `Boolean`, declared as that kind, and on OpenSearch for a string column with a keyword
field, a whole-number field (`long`, `integer`, `short`, `byte`) and a boolean; on any other column, an unsearchable
one, one with a search-value hook, and OpenSearch's `_id`, it raises `SchemaError` at construction. On OpenSearch a value
the keyword field holds no term for (one longer than its `ignore_above`) is in no list. On SQL a stored value over 255
code points, or one holding a control character other than LF and CR, is listed, and selecting it is refused (PRD-F14,
PRD-F15). A list the app builds and adds itself is the app's, and the library does not escape it.

- **Reason:** SearchPanes shows the lists the answer carries and nothing else under server-side processing, keyed by
  the column's `data`, and writes a label into the page as HTML (RUN on DataTables 3.1.6 and 2.3.8, decision 020); a
  list read from the data must not carry stored text into the page as markup, while `value` stays the stored text so a
  selection finds it. A cut list would offer some values and hide others with no sign. Floats, dates and other types
  are refused until equality and grouping are shown to agree on them (a PostgreSQL `real` need not equal the number
  its shortest text names: INFERRED from docs/databases.md, "A `real` of a million or more"). In the cascade and
  view-total modes SearchPanes rebuilds every pane from each answer's lists and reads `count` (READ, SearchPanes
  3.0.1); counting under the whole request, the pane changed last leaving out its own selection, shows what SearchPanes
  shows when it counts the rows itself, at every step run (RUN on DataTables 3.1.6 and 2.3.8, decision 022), where
  SpryMedia's own server counts under the panes' selections only (section 5). ColumnControl reloads its list from
  every answer, matched by `name`, then `data`: an answer without the key, an error answer included, empties the list
  and drops the user's ticks from the next request, and a key with no entry for the column hides the list (RUN on
  DataTables 3.1.6 and 2.3.8, decision 023). SearchBuilder decides between a select and a text box once per
  criterion and kind, so a list for one column and none for the next breaks it, and only the app knows which columns
  its builder offers (RUN, decision 017). The owner's decisions of 2026-11-30 (#320, #340, #343); the counts agreed
  with the advisor 2026-11-30 (#342).
- **Priority:** should

### 4.8 API (A)

#### PRD-A1

A table object holds only the server-side declaration: the source, the columns, the base filter and the hooks.

- **Reason:** No request state leaks between requests.
- **Priority:** must

#### PRD-A2

A table object is built once and reused across requests; what differs per request, such as a user's rows, is passed to
`fetch`.

- **Reason:** Declarations are configuration; a table per request would rebuild them for one value.
- **Priority:** must

#### PRD-A3

Constructors do no I/O.

- **Reason:** Safe at import time.
- **Priority:** must

#### PRD-A4

`await table.fetch(params, conn)` answers one request.

- **Reason:** Async apps.
- **Priority:** must

#### PRD-A5

`table.fetch_sync(params, conn)` answers one request.

- **Reason:** Sync apps.
- **Priority:** must

#### PRD-A6

The page query is built entirely before anything runs; the queries of PRD-C11 run before it is sent, and their results
only fill its values or choose among statements already built.

- **Reason:** With PRD-E7, a filter error is never a half-run query. The counts size OpenSearch's page and choose its
  reversed sort (PRD-C10), and the drawn keys (the nearest rows', or the fused rows') enter SQL's page as one bound
  value (PRD-F49, PRD-F50), so every mistake
  that needs no query is still found before the first one runs.
- **Priority:** must

#### PRD-A7

SQL: the table takes a SQLAlchemy `FromClause` (a table, join or subquery) and accepts an `AsyncSession` or
`AsyncConnection` (async) and a `Session` or `Connection` (sync). Any other source, a mapped class or a `select()`
among them, raises `TypeError` naming the fix when the table is built.

- **Reason:** What SQLAlchemy apps hold.
- **Priority:** must

#### PRD-A8

OpenSearch: the table takes an index name and accepts an `AsyncOpenSearch` or `OpenSearch` client; queries are plain
request bodies, with no DSL dependency.

- **Reason:** No extra dependency beyond the client.
- **Priority:** must

#### PRD-A9

An optional FastAPI dependency parses the request from a non-empty body when there is one, otherwise from the query
string; the two are never merged. A body that decodes to a JSON object is read as JSON whatever its Content-Type; any
other body is read as a form. A JSON body in which any object repeats a key, an app's own keys included, is answered
422, as colliding form keys are (PRD-P6). A body or a query string longer than 2 MiB is answered 413 before more of it is read, and a body
it read stays readable for the route. A form is read up to 32,768 fields, PRD-P22's values, and answered 422 beyond; a multipart form, which DataTables never
posts, up to Starlette's 1,000.

A client that disconnects while the body is read is answered HTTP 400 with a text that names no value, and no exception
leaves the dependency; it is no 422, since a disconnect is neither the integrator's nor the user's mistake (PRD-E6).

- **Reason:** DataTables appends its cache-buster `_` to the query string of every request, POST included (READ,
  DataTables 3.1.5 `dataTables.mjs`: `queryParams` adds `_` for any method when `cache === false` at :826, and its
  server-side request sets `cache: false` at :5550), so a non-empty query string does not mean the request is there;
  merging would mix two sources. DataTables 3.1.5's `submitAs: 'json'` keeps the form Content-Type unless one is set
  (READ: its `ajax()` sets JSON only when `!options.contentType`, and its defaults carry form-urlencoded), so choosing
  the parser by Content-Type would read the JSON as a form. A user who leaves the page, or a proxy that times out,
  disconnects mid-request (MEASURED on #151, Starlette 0.40.0 and 1.10.0, with a raw ASGI receive and a real uvicorn
  0.54.0): left alone, Starlette's `ClientDisconnect` leaves the dependency, the error middleware tries a 500 into the
  dead connection and re-raises, and the server logs an unhandled-exception traceback for each one. FastAPI's own body
  parsing wraps any exception in `HTTPException(400, "There was an error parsing the body")` for a route with a body
  parameter, so such a route answers 400 with no traceback (READ, `fastapi/routing.py` of FastAPI 0.133.0 and 0.165.0,
  not run); the dependency answers 400 too.
- **Priority:** must

#### PRD-A10

The FastAPI dependency answers 422 on `MalformedRequestError`. The body carries `draw` whenever `draw` parsed as a valid
integer (PRD-P10), and leaves it out when `draw` itself is the malformed part. It carries the error's `event` always,
and its `parameter` when it names one, so a client tells the mistakes apart without reading `message`.

- **Reason:** The structural/user split of PRD-E6; a client that matches answers by `draw` can still match a 422.
  Owner's decision of 2026-11-19. 422 and the `detail` body follow FastAPI, which answers its own request validation
  that way, so one app answers a malformed request alike on every route. RFC 9110 (section 15.5.21) keeps 422 for
  content whose syntax is correct, so a body that is not UTF-8 or a form Starlette refuses would be a 400 there; and the
  body is not RFC 9457's problem details. An app that needs either parses in its own route with `parse_request`
  (`docs/usage.md`, "A route without FastAPI").
- **Priority:** must

#### PRD-A11

The FastAPI dependency answers an answered user error (`invalid_filter`, `invalid_character`, `value_too_long`,
`too_many_words`, `request_too_large`, `invalid_date`, `invalid_number`, `page_out_of_range`) with HTTP 200, carrying
`error` and `errorCode` beside `draw`, `recordsTotal`, `recordsFiltered` and an empty `data`. There is no option to
change the status; an app that wants a 4xx maps the response in its own route. A malformed request stays 422 (PRD-A10).

- **Reason:** DataTables reads the error only from a successful response (READ, DataTables 3.1.5 `dataTables.mjs`:
  `buildAjax`'s success callback reads `json.error` at :5512; its `error` handler at :5552 fires `xhr` with a null
  `json`, logs the generic "Ajax error" (tech note 7) at :5559 and does not redraw, so the old rows stay).
  DataTables-native server libraries answer 200 with `error` the same way. Owner's decision of 2026-11-19.
- **Priority:** must

#### PRD-A12

Every table answers a request through the same call, and an option that is not specific to one backend has the same
name, the same default and the same meaning on every table. On an `AdapterTable` two mean another thing: `None` as the
scope raises where the table is limited per user (PRD-X9), and `ranked` is refused (PRD-X2).

- **Reason:** An application that serves a SQL table and an OpenSearch table through one function (or moves from one to
  the other) calls `fetch(params, handle, scope=...)` or `fetch_sync(...)` the same way on both, typed once with
  `SyncTable` and `AsyncTable` (`datatables_backend/tables.py`). The handle is positional-only because the tables name
  it for what it is (`source`, `client`). A Protocol sees a table lose or retype a parameter, not one gain an option,
  so `tests/test_tables.py` compares the constructor options and lists the deliberate differences, of name and of
  meaning (today `max_result_window`, which only OpenSearch has, and `unique_key`, which has the same name and default
  on both: SQL falls back to the primary key when it is None, and OpenSearch, which has none, refuses None, PRD-D11),
  and the methods only one table has (today OpenSearch's start-up check of its mapping, PRD-D8).
  Owner's decision of 2026-11-28 (issue #245).
- **Priority:** must

#### PRD-A13

The FastAPI adapter offers `DATATABLES_OPENAPI_RESPONSES` and `DATATABLES_OPENAPI_REQUEST`, which a route passes to
FastAPI so that its OpenAPI document states the answer, the 422 and 400 bodies, and the request as a JSON object and as
a form. The JSON object is typed field by field; a form is described as text fields, and the document holds no
reference that does not resolve.

- **Reason:** The dependency reads the raw request, so FastAPI's document otherwise shows no request and no 422, and its
  default 422 is a list where the adapter sends an object; a client generated from the document, or a snapshot of it,
  gets a wrong contract (issue #295). OpenAPI leaves DataTables' nested form keys undefined, so a typed form schema
  would be false ([decision 014](decisions/014-the-openapi-description-of-the-route.md)). Owner's decision of
  2026-11-29.
- **Priority:** should

#### PRD-A14

The first time a process answers from a SQL dialect and driver that the library's tests do not run, it logs one
WARNING, `datatables_untested_backend`, that names them. The README's table of supported, untested and unsupported
backends is generated from the same list, and a check fails when they differ.

- **Reason:** An adopter on a combination nobody ran gets no other signal that the engine-specific SQL falls back to
  generic forms. It is a log event, as the library's other events are, and it is logged once per process, since
  neither SQLAlchemy nor Django warns on an untested combination. The server's version is not matched: it is unknown
  before the first connect, and matching it would warn most adopters on every start
  ([decision 024](decisions/024-the-backend-registry.md)). Owner's decision of 2026-12-15 (issue #443).
- **Priority:** should

### 4.9 Packaging and quality (Q)

#### PRD-Q1

The distribution is `datatables-backend` and the import `datatables_backend`.

- **Reason:** One name.
- **Priority:** must

#### PRD-Q2

Extras are `[sqlalchemy]`, `[sqlalchemy-async]`, `[opensearch]`, `[opensearch-async]`, `[elasticsearch]`,
`[elasticsearch-async]`, `[mongodb]`, `[django]` and `[fastapi]`. An async extra adds to its backend what async use
needs (`greenlet` for SQLAlchemy's asyncio module, `aiohttp` for opensearch-py's and elasticsearch-py's async clients);
async SQL still needs the database's own async driver. `[mongodb]` is one extra for both modes, since PyMongo ships its
sync and its async client. `[django]` installs Django and SQLAlchemy, which writes the SQL that runs on Django's
connection (PRD-J1).

- **Reason:** One install per need.
- **Priority:** must

#### PRD-Q3

The core (`protocol`, `_cells`, `columns`, `_plan`, `_meaning`, `_lists`, `rows`, `cache`, `tables`) imports only
Pydantic and the standard library; each backend imports only its own extra; `sqlalchemy.ext.asyncio` is imported only for type checking.

- **Reason:** A sync-only or single-extra install must work; `sqlalchemy.ext.asyncio` needs `greenlet`.
- **Priority:** must

#### PRD-Q4

Python 3.12 or later, tested on 3.12 to 3.15.

- **Reason:** The code uses PEP 695 syntax; 3.10 reached end of life in 2026-10.
- **Priority:** must

#### PRD-Q5

Pydantic 2.10 or later; 2.12 or later on Python 3.14; 2.14 or later on Python 3.15.

- **Reason:** 2.7 to 2.9 fail on the PEP 695 aliases; 2.12 and 2.14 are the first with a wheel for 3.14 and 3.15
  (MEASURED).
- **Priority:** must

#### PRD-Q6

SQLAlchemy 2.0.31 or later.

- **Reason:** 2.0.30 fails to import on Python 3.13 (MEASURED).
- **Priority:** must

#### PRD-Q7

opensearch-py 2.6 or later.

- **Reason:** The oldest tested.
- **Priority:** must

#### PRD-Q8

FastAPI 0.133 or later and python-multipart 0.0.9 or later.

- **Reason:** FastAPI 0.133 is the first without a `starlette<1.0` cap (READ, PyPI metadata).
- **Priority:** must

#### PRD-Q9

Each floor is tested on every supported Python.

- **Reason:** A floor never tested is a guess.
- **Priority:** must

#### PRD-Q10

Fully typed (`py.typed`), checked with basedpyright and ruff.

- **Reason:** Users' type checkers see the real API.
- **Priority:** must

#### PRD-Q11

Tests go through the public API (`parse_request`, then `fetch` or `fetch_sync`): SQL on SQLite (sync and aiosqlite) by
default, PostgreSQL, SQL Server, MySQL, MariaDB and Oracle in CI containers and DuckDB (sync) in a CI job of its own, OpenSearch
on the request bodies built and against a container. On a CI leg that runs a database or a search server, a test
skips only with its reason: a behaviour of another engine, or an async test on a database with no async driver.

- **Reason:** Behaviour, not implementation, is what users rely on; dialect differences only show on real databases, and
  the code already has a MySQL path.
- **Priority:** must

#### PRD-Q12

CI runs lint, types, tests on every supported Python, the minimum versions, and an install-isolation check of the built
wheel; one required `gate` check blocks merges to main.

- **Reason:** Every claim above is checked on every change.
- **Priority:** must

#### PRD-Q13

MIT licence.

- **Reason:** Permissive; the repository's `LICENSE`.
- **Priority:** must

#### PRD-Q14

OpenSearch from 3.1 on is supported. OpenSearch 3.0 and 2.19 are supported with two limits: on both, a substring and an
exact match fold ASCII letters only (PRD-F9), while the limits of the query form that folds from 3.1 on apply to them as
well (a cluster that refuses expensive queries, a normalizer; section 5); on 2.19, a case-insensitive exact match takes
time that grows with the length of the value and the size of the list. A 3.x release and a 2.19 release are each tested
by a live leg of CI that runs the whole live suite. OpenSearch before 2.19 is not tested.

- **Reason:** Owner's decision of 2026-11-21: the library focuses on 3.x, with limited compatibility for 2.x. The legs
  run 3.10.0 and 2.19.7, and every live test passes on both. For 2.19's cost, OpenSearch's documentation warns for a
  case-insensitive `term` that "In OpenSearch 2.x and earlier, complexity can increase exponentially with the number of
  characters, leading to high heap memory usage and reduced performance." (READ 2026-11-21, its Term query page).
  MEASURED 2026-11-21 (CI runs 44941728065 and 44942700768; 512 MB of heap, about 2,000 documents on one shard, the
  least of 5 runs: the cost of a query by its length, not of a large index): a list of 256 values of 255 ASCII letters,
  which is 256 case-insensitive terms, took 2,540 and 3,760 ms on 2.19.7 in the two runs, and 155 and 195 ms on 3.10.0.
  The other measurements are in `docs/decisions/001-opensearch-case-folding-beyond-ascii.md`.
- **Priority:** must

### 4.10 Elasticsearch (L)

#### PRD-L1

An Elasticsearch backend behind the same contract.

- **Reason:** Same users as OpenSearch. The OpenSearch backend answers it through elasticsearch-py, whose clients kept
  `body=` on `search` and `count`; what differed was the answer object (no `Mapping`, read from its `body`) and
  `field_caps` (a list of `fields`, no `params`), SPEC-L1.1 and SPEC-L1.2. CI runs the live suite on 9.5.7 and 8.19.26;
  an 8.x server needs elasticsearch-py 8 (client 9 is refused, MEASURED 2026-12-16), and elasticsearch-py 8.19 is the
  oldest client tested. Where Elasticsearch answers otherwise than OpenSearch, section 5 says so and
  `docs/databases.md` gives the measurements. Not tested: security, Serverless, Elastic Cloud, several nodes.
- **Priority:** should

### 4.11 MongoDB (M)

#### PRD-M1

A MongoDB backend behind the same contract.

- **Reason:** MongoDB is a common store behind Python web applications, and no Python server for DataTables answers
  from it (`docs/comparison.md` lists none that does). `MongoTable` (module `datatables_backend.mongodb`, extra
  `mongodb`) runs on PyMongo's own sync and async clients, 4.13 or later, the first with a stable async API (Motor is
  end of life). A
  collection has no schema, so the declared type decides each comparison, as on OpenSearch. Text is searched by an
  escaped regular expression with the `i` option, which gives the answers of the other backends but uses no index for
  a substring; MongoDB Search (`$search`, a separate process with other semantics) is not used. A number is sent as
  every BSON number type that can hold it, since a double does not equal a Decimal128 of the same text (MEASURED
  2026-12-17 on 9.0.9 and 8.0.40). Where MongoDB answers otherwise than the other backends, section 5 says so and
  `docs/databases.md` gives the measurements. CI runs the live suite on 9.0.9 and 8.0.40. Not tested: sharded
  clusters, sessions, Atlas, DocumentDB, Cosmos DB, FerretDB.
- **Priority:** should

### 4.12 Django (J)

#### PRD-J1

A Django ORM backend behind the same contract.

- **Reason:** Django is the most used Python web framework with an ORM of its own, and its users list a model's rows
  through a QuerySet. `DjangoTable` (module `datatables_backend.django`, extra `django`, Django 5.2 or later) takes a
  model and its columns, and answers each request from the QuerySet the view passes, so the app's managers, filters
  and permission QuerySets decide the rows. It compiles that QuerySet with Django's compiler into a subquery of the
  declared columns and the primary key, and `SQLTable` answers over it, so every rule of the SQL backend holds
  unchanged: the reference property runs through it on SQLite, PostgreSQL, MySQL and MariaDB, on Django 6.1 and 5.2. The extra
  installs SQLAlchemy, which only writes the SQL: it opens no connection or pool of its own, and every statement runs
  through Django's cursor inside Django's transaction, behind a proxy that passes cursors and attribute reads, drops
  the calls that would end or change Django's connection (`commit`, `rollback`, `close`) and refuses any other call
  by name. Django's own lookups are not used, since they search a value as each database's `LIKE` does and know
  neither words nor the text of a number or a date; the library's rules give the answers of the other backends
  ([decision 027](decisions/027-the-django-backend.md)). It answers from SQLite, from PostgreSQL, through psycopg 3
  or psycopg2, whichever Django uses, and from MySQL and MariaDB, through mysqlclient, the driver of Django's MySQL
  backend (#502); every other database is refused when a request is answered, as a QuerySet it cannot answer row by
  row is, and section 5 states what differs from the ORM. Not tested: Oracle, SQL Server, ASGI's thread-sensitive
  mode.
- **Priority:** should

### 4.13 Adapters (X)

An **adapter** connects a database this package does not ship. Its author maintains it, in a project of their own. The
public names are in `datatables_backend.adapters`; those for a filter per user in `datatables_backend.adapters.scopes`,
and those for the contract tests in `datatables_backend.adapters.testing`.

**Not built yet** ([#737](https://github.com/hniedner/datatables-backend/issues/737)). With the code come: `adapters` in the core of PRD-Q3, the
extra `[adapter-testing]` in PRD-Q2, the paragraph on adapters in `docs/versioning.md`, and the two exceptions to PRD-A12 on
`docs/differences.md`.

#### PRD-X1

An adapter gives the database's own part: it turns a filter into the database's form, reads one page, counts rows and,
optionally, lists a field's values.

`SyncAdapter` and `AsyncAdapter` are the two protocols, each with `source`, `supports`, `compile`, `page`, `count` and `check`.
`SyncOptionsAdapter` and `AsyncOptionsAdapter` add `values`, which returns `ValueCounts`. An adapter is given no request, no
scope and no cache, defines no error code and counts by no rule of its own. Its constructor sends nothing; `check` asks the
database whether it can read the declared fields, and the app calls it, at start-up or in a test (PRD-A3).

- **Reason:** what a request means is the same on every backend. An author who had to read requests would write it again,
  and differently.
- **Priority:** should

#### PRD-X2

`AdapterTable` plans every request over an adapter by the rules of the other tables: the same columns, search grammar,
order, counts, caches, option lists, row hooks and error codes.

The contract tests (PRD-X11) check that the adapter keeps them. A table over a `SyncAdapter` answers `fetch_sync`, one over an
`AsyncAdapter` answers `fetch`; the other call raises `TypeError` before anything is sent. `unique_key` is required. A column that is
an expression, holds several values or is searched by full text is refused when the table is built; `query_vector` and `ranked`
when they are passed.

- **Reason:** decision 044 measured that filters, order, counts, lists and caches pass through a small interface, and
  that ranked keys gave a silent empty answer. A refusal can be widened later; a wrong answer cannot be taken back.
- **Priority:** should

#### PRD-X3

A filter reaches an adapter as a tree of a few kinds: a text match, one of a list, a range, a missing value, and, or, not.

They are the frozen classes `TextMatch`, `InList`, `Range`, `Missing`, `And`, `Or` and `Not`, together `FilterNode`, made with keywords
alone. Each of the first four names a `SourceField`: the column's name, the name the database reads, and its declared
type. A `Range` has a `RangeEnd` on one side or on both, and days are half open. A `TextMatch` ignores case; an `InList` says by `fold`
whether it does; `Missing` takes `''` on a text field for no value. A None that a
`search_value` hook returns is `Missing` too, and in a list it equals nothing. Every adapter compiles all of them. Values are bound, never
written into a query's text.

- **Reason:** what a day or an empty entry means is spent before an adapter is asked; what the database must do itself, such
  as ignoring case, is said in the node. A kind an adapter could leave out would be a condition the page offers and the
  server then refuses.
- **Priority:** should

#### PRD-X4

An adapter orders a page by every field it is given, the unique key last, with rows without a value lowest, and returns each
row as the declared types say.

The order is a sequence of `OrderEntry`, a `SourceField` and whether it is descending. A row is a mapping by the names the database
reads. A driver's error is raised as it came (PRD-E8), and it may hold a value. More rows than were asked for, a count that is no
whole number from 0 up and more values than the limit of a list raise.

- **Reason:** without the key last, rows with equal values change place between pages, and one is shown twice or never.
- **Priority:** should

#### PRD-X5

Anything a later version adds to what an adapter is handed reaches only an adapter that names it in `supports`.

That is a new kind of filter, a field of one that is not at its default, a new value of an existing field, or a new argument. For any
other adapter that filter is not compiled and the request is answered with `invalid_filter`; the others are compiled all the
same, so the first mistake is the one answered (PRD-E3). A request that was answered before is never refused for it. `supports` is
empty in the first version, and a name in it that the package does not know is refused when the table is built. `compile` raises for a
kind it does not know.

- **Reason:** an adapter written today does not know tomorrow's detail. Handed one without a word, it would leave it out, and
  the page would show rows the user excluded.
- **Priority:** should

#### PRD-X6

An adapter refuses a value its database cannot hold before anything is sent, and the request is answered with
`invalid_number`, `invalid_date` or, for any other value, `invalid_filter`.

It raises `RefusedValueError` from `compile`, which is given no connection and is called for every filter of a request, also when a
mistake is already known. A list longer than the database takes is refused so too. The message names the column and never the
value (PRD-E4). For a value of a scope or a base filter the mistake is the app's: the error is raised and not answered.

- **Reason:** a number past 64 bits is a user's mistake on one database and none on another. Only the adapter knows, and an
  error of the query would reach the user as a failure of the server.
- **Priority:** should

#### PRD-X7

What an `AdapterTable` caches belongs to what its adapter reads.

`source` says which rows those are, exactly, such as the file and the table, and is part of every cache key beside the base filter, the
scope, the adapter's class and `cache_namespace` (PRD-C15). A blank one is refused when the table is built. It is asked without a
connection, so what depends on that, as a role, a schema or a database for each tenant, belongs in the `cache_namespace`, or
the table has no cache. A table with a cache and a connection that has no identity raises unless a `cache_namespace` is given.

- **Reason:** two adapters with equal columns on one cache would show one team's total and lists to another.
- **Priority:** should

#### PRD-X8

A filter per user on an `AdapterTable` is built from declared fields and exact values, by the functions of
`datatables_backend.adapters.scopes`, and by nothing else.

`equals(name, value)`, `one_of(name, values)`, `all_of(...)`, `any_of(...)` and `everything()` return a `Scope`. `limited_by` declares the
fields they may name; it is a required argument, `()` for none, and its fields are in no row unless they are columns too. A
value is of the field's declared type and not empty. An empty list, and `any_of()` of nothing, match no row; `all_of()` of
nothing raises. A text given as the list, a field that is not declared, `None` and any other value raise before anything is
sent, with a message that names the field and never the value. `base_filter` is a `Scope` too, checked when the table is
built. The table joins scope, base filter and request into one filter, so an adapter cannot forget one, and a `compile` that
returns `None` raises before anything is sent. It reads the fields of the scope and the base filter with every page and checks each row
against both itself: a row outside raises, and its message names the field and no value. Nothing checks a count or a
list so, which hold no row: the contract tests do (PRD-X11).

- **Reason:** the filter's own classes are the wrong tool here: a text match ignores case, so `acme` shows `ACME` its rows, and
  a text taken for a list matches its letters (MEASURED 2026-12-24 on `sqlite3`). An adapter is somebody else's code: of 26 with
  one plausible mistake each, 15 put another user's row on a scoped page (MEASURED 2026-12-25), and the check of each row stops
  them all, for 0.1 ms on a page of 1,000. On SQL a scope is free, and one that names a
  table nobody joined showed every row (PRD-F31). A path prefix, a right that follows a relationship and a filter in the
  database's language are left out: the app reads the keys first and passes them.
- **Priority:** should

#### PRD-X9

A table that names fields in `limited_by` takes a scope with every request, and `None` raises there.

No limit is written out, as `everything()`. A table with `limited_by=()` refuses a scope. A `base_filter` over the columns alone asks for
no scope.

- **Reason:** a forgotten scope shows every row, and nothing on the page tells. The shipped tables cannot ask for one without
  breaking the applications that use them; a new table can.
- **Priority:** should

#### PRD-X10

The names of `datatables_backend.adapters` are provisional: a minor release may change them and lists each change under a
heading of its own, until one declares them stable.

A patch release changes none of them. What PRD-X8 and PRD-X9 guarantee is not provisional. `docs/versioning.md` says so. The rest of the
package keeps its promise.

- **Reason:** no adapter from outside has used them yet, and names fixed too early would have to be kept.
- **Priority:** should

#### PRD-X11

The package ships contract tests that an author runs against their own database, and the first of them is who sees what.

`AdapterContractTests` (module `datatables_backend.adapters.testing`, extra `adapter-testing`) is a class of pytest tests to derive from. Its
author gives the adapter, a function that loads given rows, and `DatabaseTraits`, what the database orders or spells its own
way. In order: the rows, counts and lists of two users and of nobody under every form of scope, with and without a base
filter and on a shared cache; tenants and owners that a loose comparison takes for one; a user's filter on the scope's own
field; a scope of a thousand keys; directed requests; values that try to become query text; generated requests. Its author gives
the adapter over another table too, whose `source` must differ. That nothing is sent after a refusal, the table decides and this repository tests. What is right is the answer of `AdapterTable` over the same rows in a list, whose adapter this
repository holds to the reference evaluator. A case of the first part first shows that its right answer
differs from the one without the scope, and no trait loosens that part. The tests do not prove the collation of a production
database, speed, or two requests at once, and their guide says so.

- **Reason:** decision 044: 5,000 generated requests missed a case-sensitive `=`, and one directed case finds it. A test of a
  scope whose answer is the same without it proves nothing.
- **Priority:** should

#### PRD-X12

The repository holds a template project for an adapter that passes the contract tests as it stands, against the built package.

`examples/adapter/`, over Python's `sqlite3`. CI copies it to an empty directory and runs it with the wheel. Each piece of code
its README and the guide advise is run, and its rows are counted. The guide names the two mistakes nothing can refuse: a scope
built when the module is imported, and `equals(...) if tenant else everything()`.

- **Reason:** an example that is not run is wrong before long, and an author copies it as it is.
- **Priority:** should

## 5. Stated differences

The server cannot give every answer DataTables' client side gives (nor SvelteDT's local source, where it departs from
DataTables), the backends differ
where a database decides, and a route that takes the request without the FastAPI dependency differs where FastAPI
decides. Each difference is stated here; every other answer is the same.

- Text order is the database's collation. DataTables' client sorts a string lowercased, and a column holding any text
  outside ASCII with the browser's `localeCompare` (`numeric: true`, `ignorePunctuation: true`; READ, 3.1.6 dataTables.mjs:7095-7107,
  :7121-7158); SvelteDT's local source uses an ICU collator's digit-group order with case, width and kana ties.
  - **Between:** Server, and DataTables' client and SvelteDT's local source
  - **Requirement:** PRD-O6
- An order entry on a nameless column, on one both sides mark unorderable, or on an undeclared name the request marks
  unorderable, is skipped; DataTables' client sorts by it (its rendered output, READ `dataTables.mjs` :7994; it ignores
  `orderable`, :4794-4836).
  - **Between:** Server and DataTables' client
  - **Requirement:** PRD-O1, PRD-P21
- The global search skips a column the request marks searchable but the server did not declare or declares unsearchable;
  DataTables' client searches it.
  - **Between:** Server and DataTables' client
  - **Requirement:** PRD-F41
- A timezone-aware column on SQLite, in a MySQL `DATETIME` or in the Oracle `DATE` SQLAlchemy creates for a
  `DateTime(timezone=True)` stores no offset, so its stored time is read as UTC and the app must write UTC; a MySQL
  `TIMESTAMP` gives the UTC day only under a `+00:00` session `time_zone` (documented by MySQL, MEASURED by
  SPEC-F21.12's test); PostgreSQL, SQL Server and an Oracle `TIMESTAMP WITH TIME ZONE` store the instant
  (python-oracledb writes an aware value's wall time in the session's zone, so the app writes UTC under a UTC session
  there).
  - **Between:** SQLite, MySQL and Oracle, and the other backends
  - **Requirement:** PRD-F21
- The global search skips a boolean column; DataTables' client and SvelteDT's local source search its rendered text.
  - **Between:** Server, and DataTables' client and SvelteDT's local source
  - **Requirement:** PRD-F44
- A nameless column takes no part in the global search; DataTables' client searches its rendered text (READ
  `dataTables.mjs` :7994).
  - **Between:** Server and DataTables' client
  - **Requirement:** PRD-P21
- A column search on a column the request marks unsearchable but the server declares searchable is answered; DataTables'
  client gives such a column empty search text (READ `dataTables.mjs` :5987-5998, which its column searches read at
  :5803-5805 and :5879), so there it matches nothing.
  - **Between:** Server and DataTables' client
  - **Requirement:** PRD-F41
- A ColumnControl number search with `less` or `lessOrEqual` leaves a row with no value out; ColumnControl's client
  counts an empty cell as `-Infinity` and so keeps it (READ ColumnControl 2.1.3, its number comparison).
  - **Between:** Server and ColumnControl's client
  - **Requirement:** PRD-F45
- ColumnControl's date control is answered by whole day (PRD-F21), where its client compares instants: a time typed
  after the day counts on the client and is ignored here. With moment or luxon and a display format other than
  `YYYY-MM-DD`, the client sends an instant with a zone, which is `invalid_date` here (READ ColumnControl 2.1.3, its
  `toISO`); the default control sends the text the user typed, `/` turned into `-` (RUN, decision 007). A `mask` without
  `YYYY`, `MM` or `DD`, with which the client compares months, years or days of any year, is refused on a comparison
  (any logic but `empty` and `notEmpty`).
  - **Between:** Server and ColumnControl's client
  - **Requirement:** PRD-F45
- A SearchPanes selection, and the option lists, compare values as the database does: under a case-insensitive
  collation (MySQL's default) `Red` and `red` are one entry and one selection. SearchPanes' client matches a
  cell's filter value exactly, case included (READ, SearchPanes 3.0.1 `_search`, :1569-1577).
  - **Between:** Server and SearchPanes' client
  - **Requirement:** PRD-F47, PRD-R8
- In SearchPanes' cascade and view-total modes, an option's `count` is the rows under the whole request, the global,
  column, SearchBuilder and ColumnControl searches included, the pane changed last leaving out its own selection.
  SpryMedia's own server library counts under the panes' selections only, so its counts ignore a global search
  (READ, Editor-PHP `SearchPaneOptions::exec`); the count here is what SearchPanes shows when it counts the rows
  itself (RUN, decision 022).
  - **Between:** Server and SpryMedia's server library (Editor)
  - **Requirement:** PRD-R8
- Accent folding is the database's; DataTables' client folds accents by default, as does SvelteDT's local source.
  - **Between:** Server, and DataTables' client and SvelteDT's local source
  - **Requirement:** PRD-F10
- Dotted and dotless i match only where the database's collation makes them match. DataTables' client treats `ı` and
  `i` as different letters but folds a dotted capital `İ` to `i` (MEASURED in a node model of its search, decision
  015); SvelteDT treats them alike in every locale.
  - **Between:** Server, and DataTables' client and SvelteDT's local source
  - **Requirement:** PRD-F10
- On SQLite, case folds for ASCII letters only.
  - **Between:** SQLite and PostgreSQL, MySQL, SQL Server
  - **Requirement:** PRD-F9
- On DuckDB only `fetch_sync` runs: DuckDB has no async driver, and SQLAlchemy refuses an async engine over
  duckdb-engine. The README lists DuckDB async as unsupported.
  - **Between:** DuckDB and the other SQL databases
  - **Requirement:** PRD-A12
- On DuckDB a number is `invalid_number` on a `Numeric` column when the more digits before the point of the number and
  the column, and the more after it, are over 38 together: on a `Numeric(20, 2)`, `0.` followed by 21 digits, or 37
  digits before the point. DuckDB compares two decimals in one type of at most 38 digits and fails the query past it;
  PostgreSQL, MySQL and MariaDB answer.
  - **Between:** DuckDB and PostgreSQL, MySQL, MariaDB
  - **Requirement:** PRD-F25
- On Oracle an empty string is NULL: Oracle stores a `''` as NULL, so a row written with one reads `None`, and
  "empty" is NULL alone.
  - **Between:** Oracle and the other SQL databases
  - **Requirement:** PRD-F26
- On Oracle a decimal keeps no trailing zeros in its search text (`12.5` for 12.50, as on SQLite), and a
  `BINARY_DOUBLE` or `BINARY_FLOAT` is searched as its value rounded to 15 or 7 significant digits, so 0.1 + 0.2 is
  `0.3`: Oracle has no shortest text of a binary float. A binary float that a `NUMBER` cannot hold, and NaN or
  infinity, keep Oracle's own text (`9.9999999999999997E+199`, `Nan`, `Inf`).
  - **Between:** Oracle and PostgreSQL, MySQL, MariaDB, SQL Server
  - **Requirement:** PRD-F23
- On Oracle a number is `invalid_number` on a number column other than a `BINARY_DOUBLE` or `BINARY_FLOAT` (an untyped
  expression and a type of the app's own over an integer included) when an Oracle `NUMBER` cannot hold it: a size of
  1e126 or more, a nonzero size below 1e-130, or more than 40 significant digits. python-oracledb refuses to bind it;
  PostgreSQL, MySQL and MariaDB answer.
  - **Between:** Oracle and PostgreSQL, MySQL, MariaDB
  - **Requirement:** PRD-F25
- On Oracle an `INTEGER` column, which Oracle's reflection gives SQLAlchemy's generic `INTEGER` though it is a
  `NUMBER(38)`, is bounded as 32 bits, as the declared type is on every database: `= 3000000000` is `invalid_number`
  although a row may hold it. Declaring the column `BigInteger` or `Numeric(38, 0)` lifts the bound.
  - **Between:** Oracle and the other SQL databases
  - **Requirement:** PRD-F25
- On Oracle a `BLOB` column takes no exact match and no search: Oracle compares no `BLOB` with `=` and casts none to
  text, so the query fails. Declare such a column `searchable=False`; elsewhere a binary column is compared with the
  value's UTF-8 bytes.
  - **Between:** Oracle and the other SQL databases
  - **Requirement:** PRD-F9
- On OpenSearch 3.0 and 2.19, case folds for ASCII letters only in a substring search and in an exact match; from 3.1 on
  it folds letters outside ASCII too. So `äpf` and `=` `äpfel` find `ÄPFEL` from 3.1 on and not before. A whole word on
  an analysed column folds as its analyser does on every version: the word `äpfel` finds `ÄPFEL` everywhere.
  - **Between:** OpenSearch before 3.1 and OpenSearch from 3.1 on; OpenSearch before 3.1 and PostgreSQL, MySQL, SQL
    Server
  - **Requirement:** PRD-F9, PRD-Q14
- On every OpenSearch version a value longer than 255 code points folds ASCII letters only in a substring search and in
  an exact match, and so does a value without a cased character outside ASCII: `k` does not find the Kelvin sign, `s`
  not the long s. A substring or an exact match with `i` does not find a dotted capital `İ`; the analysed word does.
  - **Between:** OpenSearch from 3.1 on, by the value; for the long value also OpenSearch and PostgreSQL, MySQL, SQL
    Server
  - **Requirement:** PRD-F9
- On OpenSearch a substring search is a wildcard or regular-expression query, and so is an exact match whose value has a
  cased character outside ASCII and at most 255 code points, on a column that folds (not one declared `fold_case=False`,
  nor one with a search-value hook). A cluster with `search.allow_expensive_queries` off refuses both kinds of query,
  and one with `index.max_regex_length` set under a regular expression's length (up to 768 UTF-16 units; the default is
  1,000) refuses that one; the request then fails as any server failure does.
  - **Between:** OpenSearch clusters by their settings
  - **Requirement:** PRD-F9
- On an OpenSearch keyword field whose normalizer rewrites a character into ASCII punctuation (`asciifolding` does it to
  `⒜`, `⑴`, `⁇`), a value that holds a cased character outside ASCII and such a character can fail, miss its own row or
  match other rows. This holds on every version, 3.0 and 2.19 included. A `lowercase` normalizer is not affected.
  - **Between:** OpenSearch fields by their normalizer
  - **Requirement:** PRD-F9
- On an OpenSearch keyword field whose normalizer trims, a search text with a cased character outside ASCII and a space
  at its start or end finds fewer rows than the same text without the space: the space is kept where the search is open
  (`contains`, a global or column search, `starts` with a space at the end, `ends` with one at the start). An exact
  match, and the anchored end of `starts` and `ends`, are trimmed as the field is. This holds on every version.
  - **Between:** OpenSearch fields by their normalizer
  - **Requirement:** PRD-F9
- On OpenSearch over a pattern or an alias, every index must map the key's field, an empty index a rollover creates
  before its first document included (an index template does it): the key's sort names no type for an index without
  it, so every search fails there (`PartialResultError`), and `check_mapping` names the index. The key keeps each page
  stable, so a key some documents lack fails loudly instead of leaving their order to chance. The same holds for an
  ordered number column without a declared kind, whose sort type the library cannot name. Any other sorted field an
  index lacks sorts its documents as having no value (PRD-O2). Revisit trigger in decision 013.
  - **Between:** OpenSearch indices by their mapping
  - **Requirement:** PRD-O2, PRD-O3
- An exact match on a column declared with `fold_case=False`, or with a search-value hook, matches case as its database
  collation or its OpenSearch mapping decides, so the same request can match different rows on different databases.
  - **Between:** Between backends
  - **Requirement:** PRD-D21, PRD-F9
- In SQL an exact match on a column with a type of its own (a `TypeDecorator`, `Uuid`) or on an expression without a
  type is not folded: it compares as that type compares.
  - **Between:** Plain string columns and other SQL columns
  - **Requirement:** PRD-F9
- A categorical filter matches whole values, case-insensitively on a string column (PRD-F9). DataTables' client, with
  `smart: false` as a select filter's `column().search(v, true, false)` sends it, reads the anchored forms `^a$` and
  `^(a|b)$` as whole values too, but the unanchored forms `abc` and `a|b` as a substring, also case-insensitive by
  default (READ, DataTables 3.1.6 `dataTables.mjs`: `filterCreateSearch` defaults `caseInsensitive: true` at :5907 and
  sets the `i` flag at :5971); under the default `smart: true` it splits a value holding a space into words
  (:5929, :5962-5968), so it matches neither way. The server reads no regex (PRD-F18), so the
  alternation is a list of offered values, matched whole: a substring would let `red` find `reddish` (PRD-F16), and an
  IN list uses an index where a substring cannot. A substring search on one column is a plain column search, and several
  are a SearchBuilder OR group of `contains` (decision 015).
  - **Between:** Server and DataTables' client
  - **Requirement:** PRD-F16, PRD-F17
- On OpenSearch a stored `""` is not missing, so not empty; on SQL it is empty.
  - **Between:** SQL and OpenSearch
  - **Requirement:** PRD-F26
- A search set in the page with `exact: true`, `boundary: true`, `smart: false` or `caseInsensitive: false` is
  answered as a smart, case-insensitive search: DataTables applies these options in the browser only and sends the
  value and the `regex` flag and none of these options (READ, 3.1.6 dataTables.mjs:5637-5648 and :5660-5662, the
  anchors added only at :5915-5916 and :5961; 2.3.8 :4311-4313). An exact match is sent as a categorical value, `^value$` with `regex: true` (PRD-F16).
  A fixed or grouped search sends no `regex` flag either, so with `regex: true` its term is searched as text (decision
  018).
  - **Between:** Server and DataTables' client
  - **Requirement:** PRD-F1, PRD-F2, PRD-F9, PRD-F46
- A search the page sets to a function or a regular expression object is sent as text: a function as `function`, a
  regular expression as its source with slashes and flags (`/ab+c/i`; READ, 3.1.6 dataTables.mjs:5613-5615; MEASURED for
  a fixed search on both majors, decision 018). A fixed or grouped search holding the term `function` is refused, so a
  fixed search cannot look for that word; the search box and a column search take it as the word, as a user may type
  it. A regular expression is searched as the words of that text. DataTables' client runs the function or the
  expression.
  - **Between:** Server and DataTables' client
  - **Requirement:** PRD-F1, PRD-F2, PRD-F46
- A hooked column matches whole values by equality; DataTables' client and SvelteDT's local source match substrings.
  - **Between:** Server, and DataTables' client and SvelteDT's local source
  - **Requirement:** PRD-D12, PRD-D17
- LF, CR, U+2028 and U+2029 count as spaces in search text. DataTables' client splits search text on U+0020 only and
  turns LF, CR and U+2028 in the text it searches into spaces, so there a search holding LF, CR or U+2028 finds nothing.
  It keeps U+2029, which the smart search's `.` does not match, so a search holding it finds nothing and a row holding
  it is never found by a smart search (READ, 3.1.6 dataTables.mjs:5929, :6983, :6023, :5962-5971; the LF case MEASURED
  in a node model, decision 015).
  - **Between:** Server and DataTables' client
  - **Requirement:** PRD-F7
- On SQL and MongoDB, number and date columns take part in the global and column searches as text (categorical
  filters and `multi_values` lists excepted, which match as `=` on every backend); OpenSearch's global search skips
  them.
  - **Between:** SQL and OpenSearch
  - **Requirement:** PRD-F23, PRD-F32
- `SearchTable` takes no `max_filtered_count`: its exact filtered count costs milliseconds, and its reversed last page
  (PRD-C10) counts from the true end, which a bound would not be.
  - **Between:** SQL and MongoDB, and OpenSearch
  - **Requirement:** PRD-C20
- An OpenSearch number column search, other than a categorical filter or `multi_values` list, is an exact match; on SQL
  it matches the number's text.
  - **Between:** SQL and OpenSearch
  - **Requirement:** PRD-F23, PRD-F33
- An OpenSearch date column search, other than a categorical filter or `multi_values` list, takes one date term; on SQL
  it is a smart search of the date's text.
  - **Between:** SQL and OpenSearch
  - **Requirement:** PRD-F22, PRD-F23, PRD-F34
- A number's search text is spelled by the database: SQLite writes a whole float as `17.0`, exponents read `1.0e+20`,
  `1e+20`, `1e20` or `1E+20`, MySQL writes 1e-7 as `0.0000001` and a single-precision `FLOAT` with six digits
  (1234567 as `1234570`, which the table shows too; so does MariaDB), and a decimal keeps its trailing zeros
  except on SQLite and Oracle (Oracle's entry above).
  - **Between:** SQLite, PostgreSQL, MySQL, MariaDB, SQL Server and Oracle
  - **Requirement:** PRD-F23
- SearchBuilder's values are read with their HTML escapes turned back (PRD-F27), as DataTables 3's SearchBuilder 2
  sends them. DataTables 2's SearchBuilder 1 turns them into characters itself, so a value that still holds `&amp;`,
  `&lt;`, `&gt;` or `&quot;` (a typed `&amp;amp;` there, or a value from another client) is read as `&`, `<`, `>` or
  `"`. On both, SearchBuilder strips diacritics from a value typed into its text box (`Müller` arrives as `Muller`)
  and not from one picked from a list; the server cannot restore them, so a typed value matches only where the
  database ignores accents. A page that sets `DataTable.util.diacritics((s) => s)` sends them, and turns off
  DataTables' accent folding in its client-side searches on that page (RUN on both, decision 017).
  - **Between:** Server and DataTables' client-side SearchBuilder
  - **Requirement:** PRD-F27
- DataTables' client-side SearchBuilder reads an empty number as 0 (`+''`), so there NULL fails `!= 0` and `!between`
  over a range holding 0; the server lets NULL satisfy every negative condition.
  - **Between:** Server and DataTables' client-side SearchBuilder (READ, SearchBuilder 2.1.1 `numConditions`, its `!=`
    and `!between`)
  - **Requirement:** PRD-F37
- A page beyond `max_result_window` that is not near either end is refused on OpenSearch; SQL serves every page.
  - **Between:** SQL and OpenSearch
  - **Requirement:** PRD-C12
- A text-only OpenSearch string column cannot be ordered; every SQL string column can.
  - **Between:** SQL and OpenSearch
  - **Requirement:** PRD-O5
- A text-only OpenSearch string column answers the analysed search, `contains`, `!contains`, `null`/`!null` and a list
  of only empty entries, and refuses the other conditions and lists; SQL answers every condition.
  - **Between:** SQL and OpenSearch
  - **Requirement:** PRD-D19
- Search text of more than 16 words is refused with `too_many_words`; DataTables' client and SvelteDT's local source
  answer it.
  - **Between:** Server, and DataTables' client and SvelteDT's local source
  - **Requirement:** PRD-F14
- A value over 255 code points is refused with `value_too_long` on every backend; DataTables' client answers it.
  - **Between:** Server and DataTables' client
  - **Requirement:** PRD-F14
- A value holding a control character other than LF and CR is refused with `invalid_character`; DataTables' client
  searches it (READ, 3.1.6 dataTables.mjs:12113-12127, :5904-5971).
  - **Between:** Server and DataTables' client
  - **Requirement:** PRD-F15
- A request of more than 960 conditions (a word counts once per column searched, a list value and a range once each) is
  refused with `request_too_large` on every backend; DataTables' client and SvelteDT's local source answer it.
  - **Between:** Server, and DataTables' client and SvelteDT's local source
  - **Requirement:** PRD-C17
- On a text-only OpenSearch string column a word is an analysed match (`red` does not find `reddish`). On any analysed
  column (text-only or text+keyword) a word the analyser splits also matches as a phrase of its tokens: `foo-bar` finds
  `foo bar` and `!foo-bar` excludes it, and `foo` alone is not found. What the analyser drops, such as punctuation and
  padding, does not tell rows apart there either: `-red` also finds `red`, `50%` finds `50 plum`, and `" a "` finds `a`.
  SQL matches substrings only, so it does neither.
  - **Between:** SQL and OpenSearch
  - **Requirement:** PRD-F11
- On OpenSearch a number column whose declared kind does not match its field's mapping (PRD-D23), such as `double`
  over an `integer` field, sends a number outside the field's range to the server, which refuses it, so the request
  fails as any server failure does, a limit of the library, not of OpenSearch: no request reads the mapping, and the
  start-up check (PRD-D8), where the user may run it, finds the wrong kind first. With
  the right kind the request is answered with `invalid_number` (every kind but `double` and a `scaled_float` without
  `scaling_factor`, which refuse no finite number); every number the library sends is finite as a double (PRD-F25), so a `double` field takes
  every one. Two answers are wrong without an error: `-1` in a list on an `unsigned_long` declared another kind finds
  the document holding 2^64-1, and a number beyond a `scaled_float`'s range finds the document holding its largest
  value, unless the column declares the field's `scaling_factor`. A kind narrower than the field's (`integer` over a
  `long` field) refuses with `invalid_number` a number the field holds. The measurements are in
  docs/decisions/003-opensearch-number-ranges-and-fullwidth-marks.md and
  docs/decisions/011-opensearch-number-kinds.md.
  - **Between:** SQL and OpenSearch
  - **Requirement:** PRD-F25, PRD-E7, PRD-D23
- On Elasticsearch a number column whose declared kind does not match its field's mapping sends a number outside the
  field's range as on OpenSearch, and Elasticsearch answers it with no row and no error where OpenSearch refuses the
  request; `-1` in a list on an `unsigned_long` declared another kind finds nothing where OpenSearch finds the document
  holding 2^64-1. With the right kind both answer `invalid_number` (SPEC-L1.6).
  - **Between:** OpenSearch and Elasticsearch
  - **Requirement:** PRD-F25, PRD-D23
- On Elasticsearch a `keyword` field mapped `index: false` answers a substring search from its doc values, a scan of
  every document, where OpenSearch finds nothing and the start-up check refuses the column; a `wildcard` field sorts
  right, so the check lets a column sort by it on Elasticsearch only (SPEC-L1.3, SPEC-L1.7).
  - **Between:** OpenSearch and Elasticsearch
  - **Requirement:** PRD-D8
- On Elasticsearch 8.19 case folds for ASCII letters only in a substring search and in an exact match, as on OpenSearch
  before 3.1; Elasticsearch 9.5.7 folds letters outside ASCII too (SPEC-L1.7; 9.0 to 9.4 are not run, INFERRED to fold
  as 9.5.7 does).
  - **Between:** Elasticsearch 8.19 and Elasticsearch 9; Elasticsearch 8.19 and OpenSearch from 3.1 on
  - **Requirement:** PRD-F9
- On OpenSearch a `float` or `half_float` field rounds a tiny positive number (`1e-50` on `float`) to zero, so `=` and a
  list with it find a document holding 0.0; a `float` range rounds the bound to the nearest float, a `half_float` range
  in the direction of the range. A document indexed with such a number holds 0.0 in the field while its row shows the
  number, so no query tells it from a zero; this is kept, since the field holds nothing else to compare (MEASURED,
  #226, docs/databases.md).
  - **Between:** OpenSearch fields by their format
  - **Requirement:** PRD-F25, PRD-D23
- A stored date after 9999-12-31, which PostgreSQL's `date` and `timestamp` and an OpenSearch date field can hold
  and Python cannot read, counts as 9999-12-31 in a filter that reaches it (PRD-F24): `=` 9999-12-31 finds it. SQL
  Server's, MySQL's and MariaDB's date types stop at 9999-12-31. INFERRED from the engines' documented ranges, not
  measured (docs/databases.md).
  - **Between:** PostgreSQL and OpenSearch, and the other SQL databases
  - **Requirement:** PRD-F24
- On SQLite a number is not compared exactly with a `Numeric` column beyond about 15 significant digits, or at all when
  the number is too small for a floating-point number (`1e-16383` matches 0: MEASURED 2026-11-28 UTC on SQLite's
  `Numeric` column; INFERRED on MySQL's and MariaDB's `Numeric` ones): SQLite stores the column as an integer or a
  floating-point number (MEASURED 2026-11-24: 12345678901234567.89 is stored as 12345678901234568), and SQLAlchemy binds
  a decimal as a floating-point number there, so the number can match a neighbouring value. PostgreSQL, MySQL, MariaDB
  and SQL Server compare it exactly (MEASURED 2026-11-24 for a `Numeric` column,
  `docs/decisions/010-decimal-numbers.md`), MySQL and MariaDB except a fraction of more than 30 digits
  (docs/databases.md).
  - **Between:** SQLite and PostgreSQL, MySQL, MariaDB, SQL Server
  - **Requirement:** PRD-F25
- On SQL Server, on MariaDB with its default collation (`utf8mb4_uca1400_ai_ci`) and on MySQL with a PAD SPACE
  collation (such as `utf8mb4_general_ci` or `utf8mb4_unicode_ci`), an exact match ignores trailing spaces, as the
  database compares strings: `'a '` equals `'a'`, and a value of spaces only equals the empty string. PostgreSQL,
  SQLite and MySQL's default collation (`utf8mb4_0900_ai_ci`, NO PAD) tell them apart. MEASURED 2026-11-22 for SQL
  Server 2022, PostgreSQL 18.7, MySQL 8.4.13 with its default collation and SQLite
  (docs/decisions/004-numbers-and-the-empty-string-on-the-sql-servers.md), and 2026-11-24 for MariaDB 12.3.3 with its
  default collation; not measured for a MySQL PAD SPACE collation.
  - **Between:** SQL Server, MariaDB, MySQL with a PAD SPACE collation; PostgreSQL, SQLite
  - **Requirement:** PRD-F20, PRD-F26
- On SQL Server, `ends` (and `!ends`) lets a stored value end in blanks after the text: `ends` `a` finds `a ` too,
  where PRD-F11's substring match does not. `contains` and `ends` a blank count the blank, as every other database
  does. SQL Server's LIKE lets the matched value end in blanks beyond the end of the pattern, which shows only in a
  pattern that does not end in `%`, the one of `ends` (MEASURED 2026-11-29 on a VARCHAR column, CI run 46284003996,
  SQL Server 2022; NVARCHAR not measured). The library does not work around it: a `CHAR(n)` column, which SQL Server
  pads with blanks, would then no longer end in its own text (INFERRED from the padding, docs/databases.md).
  - **Between:** SQL Server; PostgreSQL, MySQL, MariaDB, SQLite
  - **Requirement:** PRD-F11
- A route that takes `DTParams` as its plain body answers any refusal with FastAPI's own 422, which echoes what it
  refuses as `input`, the whole request or one field of it, search text included, and reads only a body sent as
  `application/json`: neither a form nor DataTables' `submitAs: 'json'` request, which keeps the form Content-Type.
  `DataTablesParams` answers 422 with a message that names at most a parameter, never a value, its `event`, the
  `parameter` when it names one, and the `draw` when it could be read (PRD-A10), and reads both (PRD-A9).
  - **Between:** A plain `DTParams` body and the dependency `DataTablesParams`
  - **Requirement:** PRD-E6, PRD-A9, PRD-A10
- On MongoDB a substring search and an exact match fold case one letter at a time, letters outside ASCII included:
  `k` finds the Kelvin sign and `s` the long s, which OpenSearch does not fold in a value without a cased character
  outside ASCII (on SQL it is not measured), while `ss` does not find `ß` and `i` does not find a dotted capital `İ`
  (SPEC-M1.16, docs/databases.md).
  - **Between:** MongoDB and OpenSearch
  - **Requirement:** PRD-F9
- On MongoDB a number's search text is `$toString`'s: a double of magnitude 1e16 or more, or below 1e-4, has an
  exponent (`1e+16`, `1e-07`), and a Decimal128 keeps its trailing zeros and its exponent as stored (`12.50`;
  `1E+3`, which `1000` does not find); a date after 9999-12-31 is searched as that day, and one before 0001-01-01 has
  no text (docs/databases.md).
  - **Between:** MongoDB and SQL
  - **Requirement:** PRD-F23, PRD-F24
- On MongoDB a key of a ranked list is not checked against the key field, which declares no type: a key of another
  kind than the stored values matches no row, where SQL raises `TypeError`, and a UUID passed as text matches no UUID,
  where SQL reads it as one; a whole `Decimal` raises `TypeError`, where SQL ranks it; and a text key of 24 hex digits
  also matches the `ObjectId` of that text (docs/databases.md).
  - **Between:** MongoDB and SQL
  - **Requirement:** PRD-F48
- On OpenSearch and Elasticsearch a row of a ranked list ranks at the place of the key the cluster matched, also
  where its key field's normalizer matched another spelling, which SQL and MongoDB rank after every listed key; a
  UUID key is passed as text, as a keyword field holds it, where SQL and MongoDB take a `uuid.UUID`
  (docs/databases.md).
  - **Between:** OpenSearch and the other backends
  - **Requirement:** PRD-F48, PRD-O9
- On MongoDB a field that holds an array is not supported unless its column is declared `many=True` (PRD-D24): a
  filter matches its elements one by one, a list leaves the document out, and an empty array sorts before a missing
  value (SPEC-M1.18, docs/databases.md).
  - **Between:** MongoDB and the other backends
  - **Requirement:** PRD-O2, PRD-R8

- With `DjangoTable` a search follows the library's rules (section 4.3: words, the text of a number or a date,
  case per PRD-F9), not Django's lookups, so a value can find other rows than a filter with `icontains` finds on the
  same database.
  - **Between:** `DjangoTable` and the Django ORM
  - **Requirement:** PRD-J1, PRD-F9
- `DjangoTable` does not use the QuerySet's own order (`order_by`, `Meta.ordering`): the request orders, and with no
  order the rows come in the primary key's order.
  - **Between:** `DjangoTable` and the Django ORM
  - **Requirement:** PRD-J1, PRD-O4
- `DjangoTable` refuses a QuerySet it cannot answer row by row: one of another model, a sliced or a combined one, one
  of `values()`, and one that joins over a many-valued relation without `distinct()` or an aggregate, which the ORM
  gives once for each related row.
  - **Between:** `DjangoTable` and the Django ORM
  - **Requirement:** PRD-J1, PRD-O3
- `DjangoTable` reads a value as the database holds it: a field or an annotation whose values Django converts in
  Python (`from_db_value`, a `JSONField`) is refused, and on SQLite, MySQL and MariaDB a datetime comes back naive, in
  UTC, as `SQLTable` gives it, where the ORM gives it aware.
  - **Between:** `DjangoTable` and the Django ORM
  - **Requirement:** PRD-J1, PRD-R7
- With `DjangoTable` a model whose primary key is not unique in its rows (an unmanaged model over a view) is not
  supported.
  - **Between:** `DjangoTable` and the Django ORM
  - **Requirement:** PRD-J1, PRD-O3
- A shared total or options cache tells `DjangoTable`'s databases apart by the alias's settings (engine, host, port,
  name, user, options); where the same settings see other rows per request (a schema search path, row-level-security
  variables), each such scope needs a cache of its own, as with `SQLTable`.
  - **Between:** `DjangoTable` and the Django ORM
  - **Requirement:** PRD-J1, PRD-C15
- `DjangoTable` answers from SQLite, PostgreSQL, MySQL and MariaDB; every other database is refused, not answered
  wrongly; `SQLTable` answers it. Its `fetch`
  runs `fetch_sync` in a worker thread, as Django runs its ORM from async code, so an `AsyncTotalStore` is refused when
  the table is built.
  - **Between:** `DjangoTable` and `SQLTable`
  - **Requirement:** PRD-J1, PRD-C18
- A search by meaning (PRD-F49) exists only on a table that declares a vector column, and only `SQLTable` on
  PostgreSQL with pgvector, on SQLite with sqlite-vec, on DuckDB, on Oracle, on MariaDB and on SQL Server 2025,
  `DjangoTable` over PostgreSQL, and `SearchTable`
  on OpenSearch and Elasticsearch take one; it is
  not in the `SyncTable` and `AsyncTable` Protocols. MongoDB has none: its neighbour query has no portable form.
  - **Between:** MongoDB, and the other backends
  - **Requirement:** PRD-D25, PRD-F49
- A row without a vector (not yet embedded, NULL) or with a zero vector under cosine, and on SQLite one with an element
  that is NaN, is left out of a search by meaning even when it matches every filter, as it has no distance to rank it
  by, and `recordsFiltered` is never more than `top_k`: the search keeps the nearest rows, not the matching ones.
  - **Between:** A search by meaning and the other filters
  - **Requirement:** PRD-F49
- On SQLite every search by meaning is exact and reads every row the filters leave: its time grows with them (about
  0.1 s at 100,000 rows of 768 dimensions and 1.2 s at 1,000,000, warm), and from a cold disk a filter that SQLite
  serves by an index can cost more than reading the whole table (decision 030). Under child vectors it reads every
  child row with a vector that those rows have (1.3 s unfiltered at 1,000,000 child rows, warm: decision 031). A table
  larger than the app can scan per request belongs on PostgreSQL with pgvector.
  - **Between:** A search by meaning and SQLite
  - **Requirement:** PRD-C21
- Above `max_exact_rows`, a request without a filter gets the index's answer, as an exact answer's cost grows with the
  matching rows, and a filtered one the rows that pass among the 1,000 nearest without the filter, or an exact answer: so
  a filter can change which rows are found, not only narrow them. On PostgreSQL the index alone answers a filtered request where more than
  500,000 rows with a vector (under child vectors, child rows) match, where the table sets `max_exact_rows`, and where the
  only filter is inside a database view or a row-level security policy, which no statement shows. Under a filter whose rows
  lie far from the query such a full page can hold hardly any of the true nearest rows: on the abstracts of decision 039
  asked under other categories than their own, 73% of the true nearest 100 on the mean and less than half of them for 23% of the requests;
  in the worst case built, a filter keeping the 30% of the rows farthest from the query, 0.4%. Above the ceiling the WARNING
  `datatables_nearest_rows_approximate` tells of it; under a `max_exact_rows` of the table's or a view nothing does.
  The rows can change when a filter takes the count across a bound
  or when `top_k` changes, and an answer the index cut short keeps fewer rows. A source that is no table (a select, a join)
  counts as filtered although it may leave no row out, as no statement shows it: with a `top_k` above 100 its unfiltered
  requests are measured row by row up to 500,000, unless the table sets `max_exact_rows`. On pgvector 0.8.x with its iterative
  scan off, which managed services ship, an index's answer comes back short at the defaults (40 candidates
  for a `top_k` of 100, fewer under a filter), so such a request raises, while a filtered one up to the ceiling is
  answered exactly: the library sets no pgvector setting, which would change the app's own vector queries too, and an
  error names the setting where a short page would hide it.
  On Oracle, where a table sets `max_exact_rows`, the index alone answers no filtered request but one whose only filter
  is inside a database view or a policy; and of rows at one distance at the cut, the index and not the key chooses.
  - **Between:** A request at or below `max_exact_rows`, and one above it
  - **Requirement:** PRD-C21
- On Elasticsearch a full page of a search by meaning can miss most of the true nearest documents under a filter that leaves more than `max_exact_rows`
  documents (10,000 by default) lying far from the query (#727), with the WARNING `datatables_nearest_rows_approximate` while the number is not set: of 140,416 abstracts, in one segment, a filter that keeps the 95% farthest from the query left 52% of the
  nearest 10 on the page on the mean and 30% at worst on 9.5.7, 90% and 70% on 8.19.26, and one that keeps the farthest 70% left 23%
  and none, and 67% and 50%. `candidates=10_000`, the most, raised them to 94% and 60%, 99% and 90%, 66% and 30%, and 92% and 80%. A mapping that
  rounds nothing (`hnsw`) is no cure (`docs/databases.md`). A larger `max_exact_rows` is, where memory holds the full vectors; where it does not, scoring
  many reads them from the disk and many requests at once wait for it, so no larger number is the default.
  - **Between:** Elasticsearch and OpenSearch
  - **Requirement:** PRD-C21, PRD-D25
- On OpenSearch before 3.5.0 a search by meaning over `nested_vectors` finds no row under any filter other than exact
  values: a search text, a range or a test for a value finds nothing, the table's `base_filter` and scope included, as
  the engine's nested `knn` query finds no document under such a filter on the document's fields (MEASURED: 2.19.7,
  2.19.9, 3.0.0 to 3.4.0 wrong, 3.5.0 to 3.10.0 right; fixed by k-NN #2990). Filtering after the draw kept 3 to 8% of
  the nearest documents, so the library sends the one query; `check_vector_search` logs a WARNING below 3.5.0, and when
  it cannot read the server's version.
  - **Between:** OpenSearch before 3.5.0, and 3.5.0 or later and Elasticsearch
  - **Requirement:** PRD-D26
- With `cascade` or `viewTotal`, a SearchPanes `count` under a query vector is counted within the nearest rows; selecting the entry takes the nearest
  rows again under the new filter, so a `count` of 3 can be followed by up to `top_k` rows. A search value never does
  that. Every count is taken under the request's filters, and the query vector is one of them.
  - **Between:** A search by meaning and the other filters
  - **Requirement:** PRD-R8
- The rows of a search by meaning carry no score: the rank is their order while the request applies none. On SQL a
  table may show each row's distance (`distance_column`, PRD-D25), as the declared distance defines it, which is no
  field of the request: no order by it is offered. The search engines read it from a score of their own script
  (#681).
  - **Between:** A search by meaning and a vector store's own answer
  - **Requirement:** PRD-O10
- On `SearchTable` the nearest documents are found again by `_id`, which is unique per index only: over several
  indices whose `_id`s repeat, a document that shares a nearest one's `_id` and passes the request's filters can take
  its place on the page and in the counts, unnoticed (one outside the scope never does). Telling them apart needs the
  index in every query of the page, which this release does not send. With a query text (PRD-F50), two such
  documents found one by each half are one row of the fusion, and an `_id` a half lists twice counts at its first
  place.
  - **Between:** A table over one index, and one over several whose `_id`s repeat
  - **Requirement:** PRD-F49, PRD-F50

## 6. Risks

| Risk | Mitigation |
|---|---|
| Smart search per word multiplies the LIKE terms (words x columns) on large tables. | PRD-F14 bounds the words and PRD-C17 the conditions of a request, 960 in all; the container tests measure PostgreSQL, SQL Server and MySQL plans. |
| Accent folding and text order differ per database, so server and local results differ. | Section 5 states it; `docs/databases.md` records each database's behaviour and the tests pin it; PRD-D10 gives apps their database's means. |
| Reverse-sort paging (PRD-C10) is wrong under ties or a changing index. | It depends on PRD-O3's unique tie-breaker and PRD-C13; the live tests on OpenSearch and Elasticsearch prove it returns the same rows as the ordinary way. |
