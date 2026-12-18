# Specs: column declaration (D)

Statements for PRD section 4.2. Form, backends, answers and the `items` fixture: see `README.md`.

- **SPEC-D1.1** [all] A request naming the declared columns in any order, or only a subset of them, is answered;
  each row holds every declared column's client name, whichever the request names (the owner's decision of
  2026-11-20).
- **SPEC-D1.2** [all] Constructing a table with two columns of one name, or with no column → `SchemaError`.
- **SPEC-D1.3** [all] A request with no columns, no search and no order is answered with every row, and
  `recordsFiltered` equals `recordsTotal`; each row holds every declared column.
- **SPEC-D2.1** [all] With the stored field renamed `colour_code` and the column declared
  `Column('colour', field='colour_code')`: a column search `blue` on `colour` → rows 3, and rows carry the key
  `colour`, never `colour_code`.
- **SPEC-D2.2** [SQL] `SQLTable(source, [Column('id'), Column('nope')])` over a source without a field `nope` →
  `SchemaError` naming `nope` when the table is built; it is never an answer to a request.
- **SPEC-D3.1** [all] The declared type decides: SearchBuilder `<` `8` on `price` (declared number) → rows 1; on
  `colour` (declared string) → `invalid_filter`.
- **SPEC-D4.1** [all] With `name` declared unsearchable: global search `apple` → none (row 1 is not found through
  `name`); a column search `apple` on `name` → `invalid_filter` (PRD-F41).
- **SPEC-D5.1** [all] A column declared unorderable: an order the request marks orderable on it is `invalid_filter`
  (PRD-O1).
- **SPEC-D6.1** [all] A column search with a value on undeclared `extra` → `invalid_filter`; with an empty value →
  answered (rows 1, 2, 3, 4).
- **SPEC-D6.2** [all] A SearchBuilder criterion whose `origData` is undeclared → `invalid_filter`, at any depth of
  nested groups, even beside a criterion that matches rows.
- **SPEC-D6.3** [all] A global search with a request-searchable undeclared column → answered (rows 1, 2, 4 for
  `red`); an order on it marked unorderable → skipped; marked orderable → `invalid_filter`.
- **SPEC-D6.4** [all] A SearchBuilder criterion's `origData` names the first request column whose `data` equals it,
  and that column is the declared column PRD-P15 gives; with no such request column, `origData` itself is the name.
  With the columns `{data: id, name: price}`, then `{data: id}`: `<` `8` on `origData` `id` → rows 1 (on `price`; on
  the second column, `id`, it would be every row).
- **SPEC-D6.5** [all] A ColumnControl search stays on its own column: with A `{data: colour, name: price}` and B
  `{data: price, name: id}`, ColumnControl's `equal` `8` on A → rows 3 (on `price`; resolved again through B, whose
  `data` is `price`, it would be on `id`: none).
- **SPEC-D7.1** [all] SearchBuilder `<` `8` on `price` sent with `type: "string"` → rows 1; `contains` `7` on
  `price` sent with `type: "string"` → `invalid_filter` (the client's type is ignored both ways).
- **SPEC-D8.1** [SQL] The fixture's `price` (a `BigInteger`), `made` (a `Date`), `active` (a `Boolean`; on SQL Server a
  `BIT`) and `name` (a `String`), declared without a type: on `price` SearchBuilder `<` `8` → rows 1 and `contains`
  `7` → `invalid_filter`; on `made` `contains` `2024` → rows 1, 2; on `active` `=` `true` → rows 1, 4 and `<` →
  `invalid_filter`; on `name` `contains` `app` → rows 1 and `<` → `invalid_filter`.
- **SPEC-D8.2** [MySQL] Given a table `flags` (`id`, `flag TINYINT(1)`) holding (1, 1) and (2, 0), reflected: with
  `flag` declared without a type it is a number, so SearchBuilder `<` `1` → rows 2; with `flag` declared boolean,
  `=` `true` → rows 1.
- **SPEC-D8.3** [OS] `price` (mapped `long`) declared without a type is a string: SearchBuilder `<` `8` on it →
  `invalid_filter` (inferring the type from the mapping would answer rows 1).
- **SPEC-D8.4** [OS] `check_mapping_sync` makes one `field_caps` call on the table's index. It asks for the field of
  every column that a filter, an order or the key reaches, and for the `.keyword` sub-field of a `text+keyword`
  column, never for the document id or a column that only shows its field. A fitting answer returns True and logs
  nothing. `check_mapping` answers the same through an async client: True, the `SchemaError` and False. opensearch-py's
  `OpenSearch` and `AsyncOpenSearch` fit the check's client types (checked by basedpyright).
- **SPEC-D8.5** [OS] Each of these raises `SchemaError`, whose message names the column, what its field is mapped as and
  the declaration that fits: a plain `Column` on a `keyword` field (`text="keyword"`); a `text+keyword` column whose
  field has no `.keyword` (`text="text"`); a `keyword` column on `text` and a `text` column on `keyword`; a number
  kind other than the field's (`number="long"`); a number column on `keyword`; a date column on `text`; a boolean
  column on `keyword`; a string column on a `date` (`type="date"`) or a `boolean` field (`type="boolean"`); an unmapped
  field (`not mapped`); a field of a type no column type reads (`ip`); and a field mapped `integer` in one index and
  `long` in another (naming each type and its indices). Several mismatches are listed in one error. A field
  `unmapped` in some of the indices only fits. A field that is not aggregatable raises on the key (`name another key`,
  also when the key is declared `orderable=False` and `searchable=False`) and on an orderable column (whose message
  says `orderable=False`), not on a column declared `orderable=False` outside the key. An answer with no indices raises
  `No index matches`.
- **SPEC-D8.6** [OS] A 403 `AuthorizationException` (the user lacks `indices:data/read/field_caps`) returns False. It
  logs one WARNING on `datatables_backend` that holds `datatables_mapping_not_checked`, the index and the privilege,
  never the server's reason (which names the user). A 404 `NotFoundError`, a `ConnectionError` and a 401
  `AuthenticationException` raise as they come.
- **SPEC-D8.7** [OS] A `wildcard` field fits a `text="keyword"` column, and a `wildcard` `.keyword` sub-field fits a
  `text+keyword` column. A `text="text"` column on a `wildcard` field raises, naming `text="keyword"`. An orderable
  column or the key whose sort field is `wildcard` raises even when the field is aggregatable; the message says the
  field is `wildcard` and names `orderable=False` or `name another key`, as for a field that is not aggregatable.
- **SPEC-D8.8** [OS] A searchable string column raises when a field its search reads answers `searchable: false`: the
  field of a `keyword` or `text` column, and the field or its `.keyword` sub-field of a `text+keyword` column. The
  message names the column and the field, says it is not indexed and names `searchable=False`. A searchable number,
  date or boolean column raises only when its field is neither searchable nor aggregatable; an aggregatable one fits.
  A column declared `searchable=False` raises for neither.
- **SPEC-D8.9** [OS container] A `text="keyword"` column on a `wildcard` field answers the global search, a
  column search, a multi-select, `multi_values`, `=`, `!=`, `contains`, `starts`, `ends`, `null` and `!null` with the
  rows the same column answers on a `keyword` field holding the same values, and the check returns True for it
  declared `orderable=False`. On a `keyword` field mapped `index: false`, `=` finds its row and `contains` finds none
  (today's result), and the check raises. An `integer`, `date` and `boolean` field mapped `index: false` answers
  `=`, a range or list and an order as the indexed field does, and the check returns True. A `wildcard` field with
  doc values sorted descending comes back in ascending order on OpenSearch 3 (MEASURED on 3.10.0 only) and in
  descending order on 2.19.7.
- **SPEC-D8.10** [OS] A column declared `options=True` on a `wildcard` field, and one on a field without doc values,
  are reported by the check, naming the column and its option list; the same column without `options` on a
  `wildcard` field declared `orderable=False` is not.
- **SPEC-D8.11** [OS] The field the key sorts by (a `text+keyword` key's `.keyword` sub-field) mapped in one index and
  `unmapped` in two others raises, naming the column, the field, both indices and the fix (map it in every index, an
  index template, or another key); a field `unmapped` in some indices still fits any other column (`SPEC-D8.5`).
- **SPEC-D9.1** [all] A column search on `secret` with `Alpha` calls the hook once with `Alpha` and matches the stored
  `enc:Alpha` → rows 1; so does a hook object that is false as a bool, which was skipped before.
- **SPEC-D10.1** [SQLite] A column declared as the expression `lower(colour)` is ordered by it: order asc → rows 3,
  1, 4, 2, where the plain `colour` gives 4, 3, 1, 2 (PRD-O6); a column search `red` on it → rows 1, 2, 4.
- **SPEC-D11.1** [OS] Constructing an OpenSearch table without a unique key → `SchemaError` naming `unique_key=`; so
  does a key that is not a declared column, an empty one, or one on analysed text only (no whole string to sort by).
  A key declared `orderable=False` is accepted: it breaks ties, and the client cannot order by it.
- **SPEC-D11.2** [SQL] Constructing a table over a table, view, join or subquery that SQLAlchemy reports no primary
  key for, without a declared key → `SchemaError` naming `unique_key=`; with a key it is accepted; over a source with
  a primary key, no key need be declared. A declared key that is not a declared column raises too, quoting the name as
  written (a blank one could not be read), and an empty key, `''` as well as `()`, raises saying it names no column.
- **SPEC-D11.3** [SQL] A subquery that selects some but not all of a table's primary-key columns reports a part of the
  key, which is not unique: without a declared key it is a `SchemaError` naming `unique_key=`, and with every key
  column selected it is accepted. The same holds for a subquery inside a join. A source whose rows come from a `UNION`
  (the union's subquery, an alias or CTE of it, a subquery over it or a join with it) reports the first branch's key,
  which another branch repeats: without a declared key it is a `SchemaError` naming `unique_key=`, and with one it is
  accepted. Before, one whose first branch reported a whole key built. A union in a `WHERE` only filters, and the
  source is accepted when its key is whole.
- **SPEC-D11.4** [all] A unique key of several columns breaks ties in the order of its names, each in the direction
  of the first applied entry (PRD-O3); a column the order already names is not named again. [SQL] With no declared key,
  a source's own composite primary key is that key, in the order of its `primary_key` as
  SQLAlchemy reports it.
- **SPEC-D11.5** [OS] `_id` cannot be the unique key: `unique_key='_id'` with no declared column is an unknown name
  (`SchemaError`), and a key column whose field is `_id` raises `SchemaError` that says OpenSearch deprecates
  sorting on `_id` (field data) and to copy the id into a `keyword` field of the documents and name that column.
- **SPEC-D11.6** [OS] A column declared for `_id` reads its value from `hit['_id']`, which `_source` does not
  hold, and `_source` is never asked for it. It is neither searchable nor orderable: a column search or a criterion
  on it is refused as for any unsearchable column, the global search leaves it out, an order on it is refused (or
  skipped where the request marks it unorderable), and `orderable=True` on it is a `SchemaError`.
- **SPEC-D12.1** [all] Global search `Alpha` → rows 1 (the whole text equals the hooked value); `Alph` → none.
- **SPEC-D12.2** [all] Global search `red Alpha` → none: neither do both words match the other columns, nor does the
  whole text `red Alpha` equal a hooked value.
- **SPEC-D12.3** [all] Global search `  Alpha  ` (spaces, U+00A0 or U+3000 around it) → rows 1 (trimmed once); the
  hook is called once per request with `Alpha`.
- **SPEC-D12.4** [all] Global search `!Alpha` → rows 1, 2, 3, 4 (no other column holds `alpha`, and `!word`
  ignores the hooked column); `!apple` → rows 2, 3, 4.
- **SPEC-D12.5** [all] On a table whose only searchable column is `secret`, given a row 5 whose `secret` is stored as
  `enc:` + 20 one-letter words (`a b c ... t`): a global search of those 20 words → rows 5 (no word cap; matched by
  equality); a global search of 256 code points → `value_too_long`.
- **SPEC-D12.6** [all] On a table with one hooked and one other searchable column: a global search of 17 words →
  `too_many_words`.
- **SPEC-D12.7** [all] Given a row 5 whose `secret` is stored as `enc:a` + LF + `b` and whose every other column but
  `id` is NULL or missing: global search `a` + LF + `b` → rows 5 (the hooked equality, since
  the LF is not rewritten for it; no fixture row holds both `a` and `b` in its other columns).
- **SPEC-D12.8** [all] A global search of `Alpha` with spaces around it to 256 code points in all (5 after
  trimming) → `value_too_long`: the 255-code-point bound applies to the raw text.
- **SPEC-D12.9** [all] On a table whose only searchable column is `secret`, given a row 5 whose `secret` is stored as
  `enc:!Alpha`: global search `!Alpha` → rows 5 (a word, even a negated one, is compared whole by the hooked
  equality); global search `""` or `!x` → every row, and the hook is not called (text with no word adds nothing).
- **SPEC-D13.1** [OS] A `text+keyword` column (the default) sorts and matches exactly on `<field>.keyword`; a
  `keyword` column on `<field>`; recording shows the field names.
- **SPEC-D14.1** [all] Declaring a hook on a number, date or boolean column → `SchemaError` at construction.
- **SPEC-D15.1** [all] `multi_values` `["Alpha", "Beta"]` and categorical `^(Alpha|Beta)$` on `secret` → rows 1, 2;
  the hook is called once per value.
- **SPEC-D15.2** [OS] A hook that returns no string (`5`, `True`, `1.5`): SearchBuilder `=`, a column search, the
  global search and `multi_values` each send that value as JSON (`5`, `true`, `1.5`), as SQL binds it; on a keyword
  field holding `5`, `true` and `1.5`, `=` and a list find the same row.
- **SPEC-D16.1** [all] Given rows 5 (`secret` NULL or missing) and 6 (`secret` `''`): `multi_values` `[""]` on
  `secret` → rows 5, 6 on SQL, rows 5 on OS (PRD-F26); the hook is not called for the empty value.
- **SPEC-D17.1** [all] Column search on `secret` with `Alpha`, ` Alpha `, and `"Alpha"`: `Alpha` and ` Alpha ` → rows
  1; `"Alpha"` → none (no smart-search grammar: the quotes are part of the value).
- **SPEC-D17.2** [all] Column search on `secret` with 20 words is answered (no word cap); with 256 code points →
  `value_too_long`.
- **SPEC-D17.3** [all] Given a row whose `secret` is stored as `enc:a` + LF + `b`: a column search on `secret` with
  `a` + LF + `b` → that row; with `a b` → none (LF is not rewritten for the equality).
- **SPEC-D18.1** [all] Given rows 5 (`secret` NULL or missing) and 6 (`secret` `''`), SearchBuilder on `secret`:
  `=` `Alpha` → rows 1; `!=` `Alpha` → rows 2, 3, 4, 5, 6 (PRD-F37); `null` → rows 5, 6 on SQL and rows 5 on OS;
  `!null` → rows 1, 2, 3, 4 on SQL and rows 1, 2, 3, 4, 6 on OS.
- **SPEC-D18.2** [all] SearchBuilder `contains`, `starts`, `ends` and their negations on `secret` → `invalid_filter`.
- **SPEC-D19.1** [OS] On a text-only `name`: a categorical filter, a `multi_values` list that holds a value, and
  SearchBuilder `=`, `!=`, `starts`, `!starts`, `ends`, `!ends` → `invalid_filter`.
- **SPEC-D19.2** [OS] On a text-only `name`: a global search `apple`, a column search `apple`, SearchBuilder `contains`
  and `!contains`, and `null`/`!null` are answered.
- **SPEC-D19.3** [OS] On a text-only `name`: `multi_values` `[""]`, a list of only an empty entry, is answered
  with the rows whose `name` is missing; it means empty and matches no value exactly (PRD-F20).
- **SPEC-D20.1** [OS] Declaring a hook on a text-only column → `SchemaError` at construction.
- **SPEC-D21.1** [SQLite, PostgreSQL] With `colour` declared `fold_case=False`: SearchBuilder `=` `Red` → none; `=`
  `red` → rows 1; `multi_values` `["RED"]` → rows 4.
- **SPEC-D21.2** [OS] With `colour` declared `fold_case=False`: SearchBuilder `=` `Red` sends a `term` query without
  `case_insensitive`, and `multi_values` `["red", "blue"]` one `terms` query.
- **SPEC-D21.3** [all] With `colour` declared `fold_case=False`: SearchBuilder `contains` `RED` → rows 1, 2, 4 (a
  search still ignores case, PRD-F9).
- **SPEC-D21.4** [SQL] Given an `Enum('Small', 'LARGE')` column `size` declared `fold_case=False` and `options=True`,
  rows 1 `Small`, 2 `LARGE`, 3 NULL: SearchBuilder `=` `Small` → row 1, `=` `huge` → none, `!=` `huge` → rows 1, 2,
  3; `multi_values` `["LARGE", "huge"]` → row 2; ColumnControl's list `["huge"]` → none; a SearchPanes selection of
  `huge` → none, of `huge` and `Small` → row 1. A value that is none of the labels holds no row, on every database
  (PostgreSQL refuses to compare a native enum with any other text, so only a label is sent there).
- **SPEC-D22.1** [SQL] Each of these raises `SchemaError` at construction, naming the column: a `String` column
  declared `number`, `date` or `boolean`; a `Date` and a `DateTime` column declared `number`; a `TypeDecorator`
  storing a `String` declared `number`; a `Boolean` column declared `number` or `date`; an `Integer`, a `Numeric` and
  a `Float` column declared `date`. The message names the fix: for a `Boolean`, declare it `boolean` or declare
  `cast(column, Integer)` a number; for a number column, declare it `number` or declare an expression that yields a
  date.
- **SPEC-D22.2** [SQL] Each of these constructs and answers as before (an exact match on a column declared `string`
  compares its text, `SPEC-D22.4`): an `Integer` and a `Boolean` column declared
  `string`, an `Integer` declared `boolean`, an expression without a type declared `number`, a `Uuid` declared
  `string`, a `Date` and a `DateTime` column declared `string` or `boolean`; and the two fixes, judged by the
  expression's type: a `Boolean` cast to `Integer` declared `number` answers, and an `Integer` column given a `Date`
  type declared `date` constructs.
- **SPEC-D22.3** [SQL] Given a table holding an `Interval` column `span` with rows 1 day 2 hours and 5 minutes: `span`
  declared `number` or `date` raises `SchemaError` at construction, naming the column and `INTERVAL` (never `DATETIME`)
  and the fixes (leave the type unset or declare `string`, with `searchable=False` if a search on its text would
  mislead, or an expression that yields a number declared `number`); a PostgreSQL `INTERVAL` column declared `date` raises the same. Declared `string` or `boolean`,
  or undeclared, it constructs; undeclared, it is a string (PRD-D8): SearchBuilder `null` → no row, `<` →
  `invalid_filter`, a global search and a SearchBuilder `contains` answer without failing, on every database.
- **SPEC-D22.4** [SQL] Given an `Integer` column `n`, a `Numeric(10, 2)` column `amount`, a `Boolean` column `flag`, a
  `Date` column `day`, a `DateTime` column `stamp`, a `Time` column `at` (but on Oracle, which has no time type) and,
  on PostgreSQL, an `INTERVAL` column `span`, each declared `string`, rows 1 (5, 1.50, true, 2024-03-05, 2024-03-05 10:00, 10:30, 1 day 2 hours), 2 (0,
  0.00, false, 2024-03-06, 2024-03-06 10:00, 11:30, 5 minutes) and 3 (NULL in each), and `t` the text the database
  casts row 1's value to (on Oracle, whose cast of a date follows the session, `2024-03-05` and
  `2024-03-05 10:00:00`): on each column SearchBuilder `=` `t` in capitals → row 1, `=` `abc` → none,
  `!=` `abc` → rows 1, 2, 3; `multi_values` and ColumnControl's list `[t, "abc"]` → row 1. An exact match compares the
  column's text, as a search reads it, on every database.
- **SPEC-D23.1** [OS] A number column declared with each kind that refuses a number (all but `double` and
  `scaled_float` without `scaling_factor`, which `SPEC-D23.21` covers), SearchBuilder `=`: a value OpenSearch answers is sent and answered, and one it refuses is answered
  with `invalid_number` and nothing sent. The pairs are the last value answered and the first refused (the last and
  first whole numbers for `half_float`), but for the `half_float` pair of `65519.99` and `65519.999`, which straddles
  its edge: `byte`, `short` and `integer` 2147483647 and 2147483648, -2147483648 and -2147483649; `long` 2^63-1 and
  2^63, -2^63 and -2^63-1; `unsigned_long` 2^64-1 and 2^64, 0 and -1; `float` 3.4028235677973362e38 and
  3.4028235677973366e38 and their negatives, and the whole numbers 2^128-2^103-1 and 2^128-2^103 and their negatives
  (a float field rounds a whole number straight from its digits, so the first is read as the largest float, though as
  a double it is the tie that rounds to infinity); `half_float` 65519 and 65520 and their negatives, and `65519.99` and
  `65519.999`. Live, on both servers: the same value through a column declared `double` is the server's own 400, and `byte`
  and `short` are refused at 2^31 as the integer is. A `half_float` field reads a number as a 32-bit float before it
  rounds to half, so between 65519 and 65520 its edge is, computed from that, 65519.998046875, the tie that rounds to
  65520.0: `65519.99` is sent and `65519.999`, which reads as the float 65520.0, is refused with `invalid_number` and
  nothing sent, where the server's own answer is a 400 (`[half_float] supports only finite values, but got [65520.0]`).
- **SPEC-D23.2** [OS] With the kinds `integer`, `half_float` and `unsigned_long`, each way a number reaches the query is
  checked, and the first value refused of the high whole-number pair of `SPEC-D23.1` (the low one for `unsigned_long`)
  is refused by every one: SearchBuilder `=`, `!=`, `<`, `<=`, `>`, `>=`, `between` and `!between`, a column search, a
  `multi_values` list, and ColumnControl's `equal` and its list. Live: a list of -1 on an `unsigned_long` declared
  `double` answers the document holding 2^64-1, and one declared `unsigned_long` refuses it.
- **SPEC-D23.3** [OS] A `byte` and a `short` answer `<=` with 128, 40000 and -129: they refuse only beyond an
  `integer`'s range.
- **SPEC-D23.4** [OS] The refusal of a number of 47 digits, for each kind that refuses one (all but `double` and
  `scaled_float`), names the field type, says `within that range`, and holds no part of the value.
- **SPEC-D23.5** [OS] On a `long`, `=` 9223372036854775807.5 and 9223372036854775806.5 are refused (each is sent as
  the float 2^63, which the server refuses), and 9223372036854774784.5 is sent.
- **SPEC-D23.6** [OS] A searchable number column that declares no kind, a plain `Column` or an `IndexColumn`, raises
  `SchemaError` at construction, naming the column, `number=`, every kind and the field's mapping type; one declared
  `searchable=False` and one that reads the document id (by its name or its `field`) build without one.
- **SPEC-D23.7** [OS] On a `double`, which has only the floor every kind has: `=` a number of 255 digits is sent, one
  of 256 is `value_too_long`, and 1e400 is `invalid_number`. Live: a `float` field refuses 255 digits, so the `float`
  kind answers `invalid_number` and a column declared `double` over it fails with `RequestError`.
- **SPEC-D23.8** [OS] A SearchBuilder with `created = xx` (a date mistake, step 2) and an `integer` column `=` 2147483648
  (a range mistake, step 3) is answered `invalid_date`.
- **SPEC-D23.9** [OS] `number=` on a text column and on a date column raises `SchemaError` at construction, naming the
  column and, for the text column, `type="number"`; on a column that is declared `searchable=False` or reads the
  document id, the message says only to drop `number=` (`SPEC-D23.18`).
- **SPEC-D23.10** [OS, SQL] (on SQL, the `type=`) A `number=` or a `text=` other than `None` that is none of its kinds,
  and a `type=` that is none of the four, raises `SchemaError` at construction, naming the column, what was written and
  the accepted ones. Before, the table usually built and a filter that carries a number failed with a `KeyError` (a
  `number=`), or any SearchBuilder condition did (a `type=`), or a whole-string condition or an order was wrongly
  refused, and contains, a column search and the global search matched analysed text only, with no substring inside a
  word (a `text=` on a string column).
- **SPEC-D23.11** [OS] A number column declared `double` or `scaled_float` builds, and `=` with 1e308, -1e308 and a
  number of 255 digits on `double` (the last as an integer), and with 1e300 and -1e300 on `scaled_float`, sends each as
  it is.

- **SPEC-D23.12** [OS] On a string column, `IndexColumn(text=None)`, the default, is read as `text+keyword`: the same
  request sends the same body for `text=None`, an explicit `text='text+keyword'` and a plain `Column`.
- **SPEC-D23.13** [OS] A `text` kind (`keyword`, `text` or `text+keyword`) on a number, date or boolean column raises
  `SchemaError` at construction, naming the column and saying to drop `text=` or declare the column a string; on a
  column that reads the document id, the message says only to drop `text=` (`SPEC-D23.17`).
- **SPEC-D23.14** [OS, SQL] A `search_value` that is not callable raises `SchemaError` at construction, naming the
  column and saying to pass a function. Before, a non-callable `search_value` on a string column that holds a whole
  string built; the first request that compared a search value with the column (`=`, `!=`, a column search or the global
  search) raised `TypeError`, or, for a falsy value such as `''` or `0`, the column was silently compared by whole value
  with the text unchanged.
- **SPEC-D23.15** [OS, SQL] A column declared with an empty name (or a name of `None`), or an empty `field`, raises
  `SchemaError` at construction, naming what was written and the fix; so does a name or `field` of only white space,
  which built before on OpenSearch, and on SQL when a `field` named the column (without one, or with a blank `field`,
  SQL refused it only as a missing column). Before, on OpenSearch an empty
  name with no `field` built a table that sent an empty field name (`null` for a name of `None`), and an empty `field`
  was silently read as the name on both backends; on SQL an empty name with no `field` was refused only as a missing
  column, with no fix, and a name of `None` with no `field` raised SQLAlchemy's `ArgumentError`. A name or a `field`
  that is not a string (`Column(5)`, `field=5`) raises `SchemaError` too, naming what was written and saying to give a
  string; before, it raised `AttributeError`.
- **SPEC-D23.16** [OS, SQL] A `search_value` on a column declared `searchable=False` raises `SchemaError` at
  construction, naming the column and saying to remove the hook or declare the column searchable; on OpenSearch the
  same for a column that reads the document id (`_id`), whose message only says to remove the hook, since `searchable`
  is ignored on the id. Before, a table with a hook on a string column of that kind built and the hook never ran: a
  global search, a column search, a SearchBuilder condition and ColumnControl's `contains` never called it on that
  column (a hook on a column of another type, or on analysed text only, was refused already). On a `searchable=False`
  column, a hook that cannot be called, one on a column that is no string, and one on analysed text only are refused
  first, each by its own message (`SPEC-D23.14`, `SPEC-D14.1`, `SPEC-D20.1`; on analysed text only, that message says
  just to remove the hook, since declaring a keyword field would lead to this refusal). On the document id, an empty
  name, a hook that cannot be called and a request to order by it (`orderable=True`, whose message says to use a
  `keyword` field) are refused first.
- **SPEC-D23.17** [OS] A `text` kind on a column that reads the document id (whatever its `type`), and on a column
  declared `searchable=False` and `orderable=False` that is not in `unique_key`, raises `SchemaError` at construction,
  naming the column and saying to drop `text=` (on the second, or to declare the column searchable). Before, a table
  with a `text=` on a string column of that kind built and no string field of the column was read (on a column of
  another type it was refused already, as `SPEC-D23.13` says). On the document id, a request to order by it
  (`orderable=True`) or to key on it is refused first, by its own message that says to use a `keyword` field. A `text`
  on the key stays (its sort ends every order), and so does one on a `searchable=False` column with the default
  `orderable`: `text=` picks the field the column is sorted by and decides whether it can be sorted at all. A stated
  limit: `searchable=False`,
  the default `orderable` and `text='text'` builds, though `text='text'` then only turns ordering off; to say so, drop
  `text=` and declare `orderable=False` (with `text='text'` kept, that column is refused). A second stated limit: a
  `text=` on a column of another type than string that is declared `searchable=False` and `orderable=False` and is not
  the key is first told to drop `text=` or declare the column a string, and then, as a string, to drop `text=` or
  declare the column searchable; the key is not known where the first message is built.
- **SPEC-D23.18** [OS] A `number` kind on a number column declared `searchable=False` raises `SchemaError` at
  construction, naming the column and saying to drop `number=` or declare the column searchable, and so does one on a
  number column that reads the document id, whose message only says to drop `number=`, since `searchable` is ignored
  on the id. Before, the table built and the kind, which only bounds the numbers a filter sends, was never read. On a
  column of another type that is declared `searchable=False` or reads the document id, `number=` was refused already,
  as on any column that is no number column (`SPEC-D23.9`), and still is; that message now says only to drop
  `number=`, since declaring a number column would lead to the refusal above. The refusal of a `number=` on a number
  column comes after the checks every column gets (an empty name or `field`, a duplicate name), which are reported
  first; the not-a-number-column message does not (it is raised while the columns are held, as before).
- **SPEC-D23.19** [OS] Each of these builds: `text='keyword'` on a `searchable=False` column with the default
  `orderable`; `searchable=False` with `orderable=False` and no `text`; `text='text'` on a `searchable=False` column
  with the default `orderable`; the document id declared `IndexColumn('_id')` with no hook, `text=` or `number=`; and a
  key declared `IndexColumn('id', text='keyword', searchable=False, orderable=False)`, alone or one of several in a
  tuple `unique_key`, whose tie-break sorts by `id`, not `id.keyword`.
- **SPEC-D23.20** [OS, SQL] A `searchable` or `fold_case` that is not a bool, or an `orderable` that is neither a bool
  nor `None`, raises `SchemaError` at construction, naming the column, what was written and the accepted values; on
  OpenSearch also on a column that reads the document id. Before, the table built
  and read the value as it happened to: `searchable='no'` made the column searchable, and on SQL `orderable=0` made it
  orderable.
- **SPEC-D23.21** [OS] A column declared `number='scaled_float', scaling_factor=f`, for f 100 and 0.5: `=` 2^63/f and
  -2^63/f (a scaled value of ±2^63) are sent; the next double beyond each, 1e300 and -1e300 are `invalid_number`,
  naming `scaling_factor f`, with nothing sent; so are `>=` 1e300 and a `multi_values` list of it. Live, factor 100:
  the next double past the edge and 1e300 find c3, which holds the field's largest value, through a column without the
  factor, and are `invalid_number` with it; the edge itself finds c3 with it.
- **SPEC-D23.22** [OS] `scaling_factor` on a column declared `number='double'`, and on a string column, raises
  `SchemaError` at construction, naming the column and `scaled_float`; so does a factor of 0, -1, NaN, infinity,
  `True` or `'100'` on a `scaled_float` column, saying `positive`.
- **SPEC-D24.1** [core] A column declared `many=True` raises `SchemaError` naming the column and `many=True` when an
  `SQLTable` or a `SearchTable` is built; a `MongoTable` builds.
- **SPEC-D24.2** [Mongo] Recording: `between` on a number or date column of several values is `$elemMatch` of both
  bounds beside the same bounds on a field that is no array, one pair per number branch for a fractional bound; a
  day's `=` and each day of a list are such spans.
- **SPEC-D24.3** [Mongo] Recording: "empty" on a column of several values is the `$nor` of one element that is not
  empty or a scalar that is not; "not empty" is that pair; a list's empty entry is the same test.
- **SPEC-D24.4** [Mongo] Recording: the global search `7` reaches the string columns only, not a number or date column
  of several values; a column search `7` on the number one is `$eq` 7, and one day on the date one is that day's span.
- **SPEC-D24.5** [Mongo] Recording, through `fetch_sync` and `fetch`: a row's value of a column of several values is
  a list: a scalar a list of one, a missing field, null and `[]` `[]`, each element converted as any value is.
- **SPEC-D24.6** [Mongo] `orderable=True` on a column of several values, and `many` that is not a bool, raise
  `SchemaError` when the table is built; by default an order on it is refused with `invalid_filter` and nothing is sent.
- **SPEC-D24.7** [Mongo container] A word, `=`, `starts`, `ends`, `multi_values` and a SearchPanes selection on a
  string column of several values find a document when any element matches, a scalar `'RED'` included.
- **SPEC-D24.8** [Mongo container] A negation keeps a document none of whose elements match, and a missing field.
- **SPEC-D24.9** [Mongo container] "Empty" finds a missing or null field, `[]` and `['', '']`, not `['', 'a']`.
- **SPEC-D24.10** [Mongo container] A number range holds on one element (`[1, 10]` is not between 4 and 6; `[0, 1.01]`
  is not `> 1.01`), `=` on any element, and `!between` keeps a missing field.
- **SPEC-D24.11** [Mongo container] A day's span holds on one element of a date column of several values, a scalar
  date included.
- **SPEC-D24.12** [Mongo] Recording, through `fetch_sync` and `fetch`: `options=True` on a column of several values
  builds; its list's `aggregate` starts with a `$match` of the base filter and has an `$unwind` before its `$group`,
  and the groups answered are its entries.
- **SPEC-D24.13** [Mongo container] The list of a column of several values has one entry per distinct element, and an
  entry counts the documents its selection finds: `['a', 'a']`, `['a', 'b']`, `'a'` and `['b', 'b', 'c']` give a 3,
  b 2, c 1, in SearchPanes, ColumnControl and SearchBuilder alike.
- **SPEC-D24.14** [Mongo container] On a number column of several values, `[1, 1.0, Decimal128('1')]` counts once
  under `1`, and `[1.01, Decimal128('1.01')]` once under `1.01`.
- **SPEC-D24.15** [Mongo container] Empty elements are dropped: `['', 'a']` and `['a', None]` count under `a`, and the
  empty entry counts exactly the documents PRD-D24 calls empty; there is no `''` entry.
- **SPEC-D24.16** [Mongo container] Cascade and view-total counts count each document once under the request's
  filters.
- **SPEC-D24.17** [Mongo container] The reference property, with one to four of its columns declared `many=True` and
  their cells arrays (duplicate and empty elements, numbers of three types), scalars, `[]` or missing: rows, order,
  both counts and every list answer as the reference evaluator reads them.
