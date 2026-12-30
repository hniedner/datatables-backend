# What the server decides

The library does not change how a database compares values. Where a database's own rule changes what a user sees
(trailing spaces on SQL Server, on MariaDB's default collation and under a MySQL PAD SPACE collation, SQLite's inexact
decimals), and where the library itself has a limit on one engine, [databases.md](databases.md) says so, engine by
engine.

## Columns and ordering

- **Only declared columns can be used.** The request can search, filter and sort only on the columns the server
  declares. A filter or a sort on any other name is refused. A column the page only renders (one without a name, or
  with a name the server did not declare) is not a mistake: the global search leaves it out, and DataTables'
  default order on it is skipped. For a column with a name the server did not declare, the order is skipped only
  when the request marks the column unorderable; otherwise it is refused, which shows a misconfigured table.
- **The server decides what can be sorted and searched.** A sort on a column declared `orderable=False` is refused,
  unless the request itself marks the column unorderable: DataTables sends its default order on the first column
  whatever that column allows, so such an entry is skipped. A column the request marks unorderable and the server
  allows is sorted by. `orderable` is `None` by default, which means yes, **with one exception:** an OpenSearch
  string column declared `text='text'` has no whole string to sort by, so it is unorderable, and declaring it
  `orderable=True` raises `SchemaError`. A column named twice in an order is sorted by its first entry.
- **NULL is the lowest value, and a descending order is the exact reverse of the ascending one.** NULL, or a
  missing field on OpenSearch, comes first ascending and last descending on every backend. A tie is broken by the
  unique key (the declared `unique_key`, else a SQL source's primary key), in the direction of the first sort entry.
  **One exception:** on PostgreSQL the order of a column that can hold NULL says where NULL goes (`NULLS FIRST`,
  `NULLS LAST`), which an index in the default order does not serve: to sort a large table by such a column,
  declare its index `NULLS FIRST`. A column declared `nullable=False` on a table (a primary key's columns are) is
  ordered plainly and keeps its index.

## Types and matching

- **The declared type decides how a filter is built.** A column is a `string`, a `number`, a `date` or a `boolean`;
  SQL reads the type from the column unless it is declared (a MySQL `TINYINT(1)` read by reflection is a number, so
  declare it `boolean`; an interval, SQLAlchemy's `Interval` included, is a string). The client's SearchBuilder
  `type` is ignored. A boolean column takes `true` or `false` in any case, or `1` or `0`, is matched exactly, and
  takes no part in the global search. On SQL, a declared type that does not fit the column's SQL type raises
  `SchemaError` when the table is built: a string column (or a `TypeDecorator` that stores one) declared `number`,
  `date` or `boolean`; a date or date-time column declared `number`; a boolean column declared `number` or `date`; an
  interval column declared `number` or `date`; and a number column declared `date`. Any other declaration is
  accepted, an integer or a boolean column declared `string` and an integer column declared `boolean` (a MySQL
  `TINYINT(1)`) included. To compare such a column as another type, declare an expression of that type: a boolean
  cast to an integer as a `number`, or an expression that reads a date stored as a number as a `date`
  ([Options and patterns](usage.md#a-column-compared-as-another-type)).
- **A date is matched by day, and a timezone-aware column by its UTC day.** `=`, `<`, `between` and the other
  conditions refer to whole days, on a date and a date-time column alike. For a column that carries a time zone
  (`DateTime(timezone=True)`, SQL Server's `DATETIMEOFFSET`, any OpenSearch date field) the day is the UTC day, in
  the conditions and in the day text a search matches, whatever the database session's zone or the offset a value
  was stored with. **The exceptions:** SQLite and a MySQL `DATETIME` store no offset, so write UTC there, and a
  MySQL `TIMESTAMP` gives the UTC day only when the session `time_zone` is `+00:00`. A multi-select or
  `multi_values` list on a date column matches each entry as `=` does, and an empty `multi_values` entry means the
  rows without a date.
- **A day and a number have one spelling** where a value is read as one: in a SearchBuilder condition, in a
  multi-select or `multi_values` list, and in an OpenSearch column search on a date or number column. (A plain text
  search in SQL matches a date's or number's text and refuses nothing.) A number is an optional sign, digits with an
  optional decimal point and an optional exponent, in ASCII: `7`, `-7.5`, `.5`, `1e3`. A day is `YYYY-MM-DD` in ASCII
  digits; a time of day may follow it after a space or a `T` (`2024-03-05 10:00:00`, as SearchBuilder sends it for a
  formatted column): it must exist and is then ignored. White space around either is ignored. Any other spelling is
  `invalid_number` or `invalid_date`: digits of another script, `1_000`, `20240305`. **A zone or an offset after the
  time is refused, not ignored** (`...T10:00Z`, `...T10:00+02:00`): the instant it names can fall on another UTC day
  than the one written, so send the day.
- **Text matches in any case.** A search, and an exact match on a string column (SearchBuilder's `=` and `!=`, a
  multi-select, a `multi_values` list), ignores case on every backend, also under a case-sensitive collation. In
  SQL, which columns count as string columns for an exact match is narrower than it sounds: see "Only a plain
  string column is folded" below. **Two exceptions, for letters outside ASCII:** SQLite folds ASCII letters only, and
  so does OpenSearch before 3.1 for a substring and for an exact match (`äpf` and `=` `äpfel` find `ÄPFEL` from
  OpenSearch 3.1 on, not on 3.0 or 2.19; the whole word `äpfel` finds it on every version, on an analysed field).
  Some values fold ASCII letters only on every OpenSearch version: see
  [the OpenSearch notes](databases.md#some-values-fold-ascii-letters-only-on-every-version). The library asks for no
  change to a schema or mapping to do more.
- **An exact match can be sent plain.** It folds case by default, which a plain index on the column cannot serve:
  declare an indexed column with `fold_case=False`, and its exact matches are sent plain and follow the column's
  collation or the field's mapping. A column with a `search_value` hook is compared that way too. The shown value of an
  `Enum` that stores names is then compared in its own letters on every database, and on a native `Enum` of PostgreSQL
  as text, which a plain index cannot serve; a filter for the stored name can use it.
- **Only a column the library can read as text is folded.** In SQL an exact match ignores case on a column whose
  SQLAlchemy type is a string type (`String`, `Text`, `Unicode`, `CHAR` and the like) or an `Enum`, which is searched
  and compared as text, and on a number, boolean, date, time or PostgreSQL `INTERVAL` column declared
  `type='string'`, which is compared as its text, the text a search reads (compared as stored, PostgreSQL could not
  compare it with text at all). **The exceptions:** a column with a type of its own (a `TypeDecorator`, SQLAlchemy's
  `Uuid`) compares as that type compares, since it converts values in its own way (a number and a day too, which are compared by what it
  stores for them). SQLModel gives each `str` field such a type (`AutoString`): for `=`, `!=` and lists in any case,
  select the column as `type_coerce(Customer.region, String).label('region')`. An expression declared without a
  type is compared as sent. An exact match on a `Uuid` column takes a UUID in any case and spelling Python's
  `uuid.UUID` reads, and answers any other value with `invalid_filter`. On PostgreSQL a native
  `Enum` compared as sent (`fold_case=False`, a SearchPanes selection) finds no row for a text that is neither a
  shown value nor one of its labels, which PostgreSQL would refuse. To have an expression folded, give it a
  string type: `func.upper(users.c.name, type_=String)` or `literal_column('upper(name)', String)`. A SQL function
  called through `func` has no type unless it is given one.
- **Some columns take no part in the global search.** A boolean column never does, on any backend. A number or a date
  column does on SQL and MongoDB, as text (a whole number as its digits, any other number as the database spells it, a
  date as `YYYY-MM-DD`: "7" finds 17), and does not on OpenSearch. A search for a number as the table shows it finds
  its row on a float or decimal column; the spelling of an exponent, a trailing `.0` and a decimal's trailing zeros
  is each database's ([databases.md](databases.md#a-numbers-search-text-is-the-databases-own-spelling-of-it)).

## Errors

- **The user's mistakes come back as a response, not an exception.** A mistake is answered with an `errorCode` and an
  `error` text that says what is wrong and what to do about it. The text never quotes the input, and names a column only
  by its declared name. The codes are `invalid_character` for a control character such as a tab, which the user cannot
  see, `value_too_long` for a value of more than 255 characters (code points), or a query text of more than 1,000,
  `too_many_words` for search text of more than 16 words, `request_too_large` for a request of more than 960 conditions
  (a search word counts once for each column searched, a selected value and a range once each; 16 words over 60 columns
  reach it), `invalid_number` or `invalid_date` for a value the column cannot read or hold, `page_out_of_range` for an
  OpenSearch page beyond the result window or in a ranked list's order over more matches than that window, or for all
  rows (`length` -1) when more match than `max_length`, and
  `invalid_filter` for any other (an unknown column, a value that is not a boolean (or not a UUID on a SQL `Uuid`
  column), a condition the column's type does not take, a regex search). A `page_out_of_range` answer carries the real
  `recordsTotal` and `recordsFiltered`: the library runs the counts first (one or two counts, never a page query; in a ranked
  list's order the one search that reads the list's rows counts them), and a
  start at or past the last row answers an empty page with both counts instead. When a request holds several, a control
  character, a value that is too long, text of too many words and a structure over the bounds are answered first (the
  first the request holds in reading order: the global search, then the column searches, then the SearchBuilder tree),
  and a request of too many conditions after them, then a number or date mistake, then any other, and the page last. The
  list of codes is closed: from 1.0.0 a code is added only in a major release, whose notes say so, and a client that
  reads a code it does not know treats it as a refusal of the request and shows `error`. Every other failure raises, so
  the app decides how to report it; `DTResponse.query_failed(draw)` gives the usual shape.

The codes, in the order of precedence above:

| Code | When | What the user does |
| --- | --- | --- |
| `invalid_character` | The search text holds a control character, such as a tab. | "Delete its text and type it again." |
| `value_too_long` | A value the client sends holds more than 255 characters, or a query text more than 1,000. | "Shorten it to at most 255." (1,000 for a query text) |
| `too_many_words` | Search text holds more than 16 words. | "Search for at most 16 words." |
| `request_too_large` | The request holds more than 960 conditions. | "Search for fewer words, search fewer columns, or select fewer values." |
| `invalid_number` | A value a number column cannot read or hold. | "written like 42 or -3.5." |
| `invalid_date` | A value a date column cannot read or hold. | "written as YYYY-MM-DD, like 2024-03-05." |
| `invalid_filter` | Any other mistake: an unknown column, a value that is not a boolean (or not a UUID on a SQL `Uuid` column), a condition the column's type does not take, a regex search. | The `error` text says which and how to fix it. |
| `page_out_of_range` | An OpenSearch page beyond the result window that the last-page read does not reach. | "Go back to an earlier page, or narrow the search so fewer rows match." |
| `page_out_of_range` | An OpenSearch page in a ranked list's order (`ranked`) when more rows match than the result window, which takes a key that several rows share. | "Sort the table by a column, narrow the search so fewer rows match, or rank by a key that is unique in the index." |
| `page_out_of_range` | All rows (`length` -1, paging off or "All") when more match than `max_length`. | "Narrow the search so fewer rows match." |

The "what the user does" column quotes the sentence of the `error` text that tells the user what to do; the text
before it names the condition.

## Requests

- **A request the library cannot read is the integration's mistake, not the user's.** `parse_request` raises
  `MalformedRequestError`, whose message names the request parameter and never a key or value, and whose `draw` is the
  request's own when that could be read. The FastAPI dependency answers it with HTTP 422 in FastAPI's own shape: the
  `detail` is an object with a `message`, the `event` it is logged under, the `parameter` it names when it names one,
  and, when `draw` could be read, the request's `draw` (PRD-A10). A request with a `draw` of 5 and a `length` of `abc`:

  ```json
  {"detail": {"message": "Invalid length parameter: send a whole number, as DataTables does.",
              "event": "datatables_request_malformed", "parameter": "length", "draw": 5}}
  ```

  When `draw` itself is the malformed part there is no `draw` key at all, neither null nor a guess:

  ```json
  {"detail": {"message": "Invalid draw parameter: send a whole number, as DataTables does.",
              "event": "datatables_request_malformed", "parameter": "draw"}}
  ```

  A body that is neither a JSON object nor a form holding a DataTables parameter gets a message that does not depend
  on the request:

  ```json
  {"detail": {"message": "The table request holds no DataTables parameter: send them as a JSON object or as a form.",
              "event": "datatables_request_malformed"}}
  ```

  So does a body that is not UTF-8 or holds too many form fields:

  ```json
  {"detail": {"message": "The table request is malformed: send it as a JSON object or as a form.",
              "event": "datatables_request_malformed"}}
  ```

  A message names a parameter, never a value, so it is safe to show or log. This is the only 422 the dependency
  answers: a user's mistake in a filter, a date or a number is HTTP 200 with `error` and `errorCode` (see
  [Errors](#errors), PRD-A11), and an app that wants a 4xx for it maps the response in its own route. An app that maps
  the 422 can match the status, `detail.event`, `detail.parameter` and `detail.draw`; the PRD fixes those, and does
  not fix the wording of `message`.
  Like any other wire format, the body may gain a key in a minor release, whose notes name it; a key is removed,
  renamed or retyped only in a major release ([the versioning policy](versioning.md)).
- **A client that disconnects while the body is read is nobody's mistake.** A user who leaves the page, or a proxy that
  times out, is answered HTTP 400 by the FastAPI dependency, where FastAPI answers a body it cannot parse with 400 too,
  and it is no 422:

  ```json
  {"detail": "The request body could not be read: the client disconnected; send the request again."}
  ```

  Nobody is there to read it. Unlike the 422 it carries no `draw`, since the body was never read (PRD-A10). No exception
  leaves the dependency, so the server does not try a 500 and log a traceback for it, and the library logs nothing of
  its own (PRD-A9).
- **Requests are bounded.** Page lengths are capped (1000 by default, all rows too), `start` goes up to
  2^53-1 and `draw` from 0 to 2^31-1, and LIKE and wildcard characters in search values are escaped. A request
  holds at most 256 values in one list and 512 in all its lists, at most 64 column searches, and a SearchBuilder tree
  of at most 8 groups deep and 64 criteria; one beyond them is answered with `invalid_filter`. One budget of 960
  conditions per request, the same on every backend, keeps every request within every supported database's limits (a
  request over it is answered with `request_too_large` before anything is queried); a `base_filter`, a `scope` and
  expression columns add to what the database receives and are not counted, see `docs/databases.md` for what that
  leaves. If you
  need more, please report it.

## OpenSearch

These rules hold for Elasticsearch too, which the same backend answers; where its answers differ,
[databases.md](databases.md#elasticsearch) says so.

**The unique key.** `unique_key` names a declared column (a tuple of names for a key of several) whose values are
unique for every document. Every order ends with it, in the direction of the first sort entry, and a request without
an order comes in its ascending order, so pages are stable. Declare it `IndexColumn(..., text='keyword')` or as a
number. A key is a declared column, so its value is sent in every row; `searchable=False` and `orderable=False` keep it
out of the client's controls. A table without a key raises `SchemaError`.

**The document id.** An index whose documents hold no unique field needs one: copy the id into a `keyword` field at
ingest, which is OpenSearch's own advice, and name that column as the key. The document's own `_id` cannot be the key,
because OpenSearch deprecates sorting on it (`docs/databases.md`); naming it raises `SchemaError`. A declared
`Column('_id')` shows the id (it reads the hit's id, and fills `DT_RowId` through `RowHooks`) but cannot be searched or
sorted: `searchable` is ignored on it, and `orderable=True` raises `SchemaError` (OpenSearch deprecates sorting on
`_id`), and so do a `search_value` hook, a `text=` and a `number=`, because nothing would read them.

**Declarations that nothing reads.** No search reaches a column declared `searchable=False`, so a `search_value` hook on
it raises `SchemaError` (on SQL too), and so does a `number=` on it, unless it is a whole-number kind on a `unique_key` of
one column, which a ranked list's keys are checked against (PRD-F48). A `text=` also picks the field a column is sorted
by, so it raises only on a column that is not searched, is declared `orderable=False` and is not in `unique_key`; on the
key, and on an unsearchable column with the default `orderable`, it stays. A limit: `searchable=False` with the default
`orderable` and `text='text'` builds, though `text='text'` then only turns the column's ordering off; to say so, drop
`text=` and declare `orderable=False`. Another: a `text=` on a column that is no string column, is not searched, is
declared `orderable=False` and is not the key is first told to drop it or declare the column a string, and then, as a
string, to drop it or declare the column searchable (the key is not known where the first message is built).

**Paging past the window.** OpenSearch reads at most `max_result_window` rows (10,000 by default; give the table the
index's own) from the start of a search. The first pages are read as they come, and so are the last: a page that ends
within that many rows of the last row is read by reversing the sort (every entry, the unique key included) and is shown
in order, so "last page" works on a result of any size. A page in the middle of a larger result is refused with
`page_out_of_range` and the real counts, and the library never changes the cluster's setting. A last page is read after
a count, so it can drift if the index changes in between, as offset paging always can (no point in time is held). A
field of several values sorts by its least value ascending and its greatest descending (`docs/databases.md`); a reversed
page keeps the ordinary page's rows all the same.

**Analysed text.** On an analysed column a word is a phrase of its tokens, the nearest to SQL's substring: `foo-bar`
finds `foo bar` but not `foo` alone. Punctuation (quote marks, `%`, `*`, `?`, a leading `-`) and padding that the
analyser drops do not tell rows apart there: `-red` also finds `red`; a keyword column tells them apart. Analysed text
holds no spaces, so a search for a space finds nothing on an analysed-only column.

**A column of analysed text only.** An OpenSearch column declared `text='text'` answers the word search (a word is an
analysed match: `red` does not find `reddish`), `contains` and `!contains` (the phrase of the words), `null` and
`!null`, and a categorical filter or `multi_values` list of only empty entries, which means empty. A categorical
filter, a `multi_values` list and the conditions `=`, `!=`, `starts`, `ends` and their negations are refused with
`invalid_filter`; SQL answers every condition. A column with an exact match to make needs a keyword field: declare it
`text='text+keyword'` (or `'keyword'`). A `search_value` hook on a column of analysed text only raises `SchemaError`,
since a hook compares by equality.

**A stored empty string.** "Empty" is a missing field on OpenSearch, so a stored `""` is not empty there; on SQL a
column that stores text is empty when it holds NULL or `''`.

## SQL

SQL takes the same `unique_key`, which replaces the primary key when declared. Without it, a source must have a primary
key, and a subquery must select every primary-key column of each table it reads (in a join too, and in a `WHERE` or a
scalar subquery), and its rows must not come from a `UNION` (or other compound select); otherwise it raises
`SchemaError`. SQLAlchemy reports the key of a union's first branch, which another branch can repeat, so declare
`unique_key` on such a source. A union in a `WHERE` only filters, and is judged as any subquery there is.

**A text that stands for a missing value.** A load that writes `NULL` or `-` for what is missing leaves a stored text,
which is not empty (see "A stored empty string" above): `null` does not find it, `!null` does, and the cell shows it. The
library has no option for it, since a row that `null` finds while its cell shows a text, and that orders among the
values, would be both empty and not. Declare the column over an expression that turns the text into NULL, and the cell,
`null` and `!null`, an empty list entry and the order all agree:

```python
source = select(items.c.id, func.nullif(items.c.note, 'NULL').label('note')).subquery()
table = SQLTable(source, [Column('id'), Column('note')])
# several texts: case((items.c.note.in_(['NULL', '-']), None), else_=items.c.note)
```

The cost is that a filter on the expression cannot use an index of the column (INFERRED from how a database plans a
function of a column, not measured here). The recipe is run on SQLite by `SPEC-F26.5`'s test, which CI also runs on
every SQL database. OpenSearch has no expression source: leave the field out when indexing, which means a reindex of
existing data ([the OpenSearch notes](databases.md#a-text-that-stands-for-a-missing-value-stays-a-value-there-is-no-expression-source)).
