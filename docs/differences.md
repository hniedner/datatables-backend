# Differences by backend

The library gives the same answer on every backend and does not change how a database compares values: the declared
type builds the filter, a date is matched by day, text matches in any case, NULL is lowest and a descending order is
the exact reverse. Where a backend cannot keep to that, the difference is stated here with its reason, and section 5 of
the [PRD](https://github.com/hniedner/datatables-backend/blob/main/docs/PRD.md) holds it as a requirement. Each line
links the rule or the engine entry that explains it.

## Every backend

- The global search skips boolean columns ([the rule](rules.md#types-and-matching)).

## SQL

- A column that carries a time zone is matched by its UTC day; SQLite and MySQL `DATETIME` store no offset, so their
  day is the stored one ([the rule](rules.md#types-and-matching)).
- A SQL column with a type of its own (a `TypeDecorator`, SQLAlchemy's `Uuid`) compares as that type compares, since it
  converts values in its own way, and an expression declared without a type is compared as sent; neither is folded
  ([the rule](rules.md#types-and-matching)).
- SQLite folds ASCII letters only, as its `LIKE` does ([the entries](databases.md)).
- On PostgreSQL a column that can hold NULL needs its index declared `NULLS FIRST` to serve a sort: its order says
  where NULL goes, which an index in the default order does not serve ([the rule](rules.md#columns-and-ordering)).
- Oracle stores an empty string as NULL, so "empty" is NULL alone there. A number an Oracle `NUMBER` cannot hold is
  refused (`invalid_number`) where its driver would fail the query. python-oracledb writes an aware datetime's wall
  time in the session's zone, so an app writes UTC under a UTC session ([the entries](databases.md)).
- DuckDB has no async driver, so only `fetch_sync` runs on it. A number wider than DuckDB compares with a `Numeric`
  column is refused (`invalid_number`) where DuckDB would fail the query. duckdb-engine reads and writes a `Numeric`
  through a float unless the engine sets `supports_native_decimal` ([the entries](databases.md)).

## OpenSearch and Elasticsearch

- OpenSearch before 3.1 and Elasticsearch 8.19 fold ASCII letters only in a substring or an exact match
  ([the entries](databases.md)).
- The global search skips number and date columns ([the rule](rules.md#types-and-matching)).
- An order on a field of several values: descending is not the exact reverse of ascending, since the engine sorts by
  the least value ascending and the greatest descending ([the rule](rules.md#opensearch)).
- A column declared `text='text'` has no whole string to sort by, so it is unorderable; a column of analysed text only
  answers the word search, `contains`, `null`, `!null` and empty lists, where SQL answers every condition
  ([the rule](rules.md#opensearch)).
- A page in the middle of more than `max_result_window` rows is refused (`page_out_of_range`); the first and last pages
  work, and SQL serves every page ([paging past the window](rules.md#opensearch)).
- A stored `""` is not empty, where on SQL it is ([the rule](rules.md#opensearch)).
- A searchable number column declares its field's kind, `IndexColumn('pages', type='number', number='integer')`, or the
  table raises `SchemaError`. A number outside the range its mapping holds is then answered with `invalid_number` (a
  `scaled_float` clamps unless its `scaling_factor` is declared too), and fails the request when the declared kind is
  wider than the field's, such as `double` over an `integer` field, which `check_mapping` finds
  ([the entry](databases.md#a-number-outside-the-range-of-a-wrongly-declared-field-fails-the-request)).
- A `float` or `half_float` field compares the value it stores: a tiny positive number too small for its format, such as
  `1e-50` on `float`, is stored as 0, so `=` with it also finds rows holding zero, and a row whose source shows it is
  found by `= 0`. Map such a field as `double` to keep the numbers apart
  ([the entry](databases.md#a-double-float-or-half_float-field-keeps--00-apart-from-00-float-and-half_float-round-a-tiny-number)).

## MongoDB

- Case is folded one letter at a time, the Kelvin sign to `k` included ([the entries](databases.md#mongodb)).
- A field that holds an array is not supported: a filter matches its elements one by one, a list leaves the document
  out and an empty array sorts before a missing value ([the entries](databases.md#mongodb)).
