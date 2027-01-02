# What each database does on its own

The library does not change how a database compares values. Where a rule of one engine changes what a user
sees, it is written down here, by engine, and so are the library's own limits on an engine, each marked as
such. An entry says what the adopter sees, gives an example, says how it is known, and names the requirement of
`docs/PRD.md` it touches. Where the library states the full rule, it stays in [rules.md](rules.md) or in the PRD,
and the entry gives one line and a link. How an entry is known is one of:

- **MEASURED:** a run of this project. It names the date, the version and the CI run or the decisions file that
  holds the numbers, or the test that pins it and the CI job that runs that test.
- **documented, not run:** the vendor's documentation says so (its URL is given) and no run of this project checked it.
- **READ:** read in this project's code (file and line), not run on a server.
- **INFERRED:** reasoning, to be checked before relying on it (as PRD.md defines it).
- **unknown:** nobody has measured it or found a source for it; it is listed so that nobody assumes.

PRD section 5 lists the same differences from the requirements' side. Each of its differences that names an engine
or an OpenSearch or Elasticsearch setting has an entry below.

## PostgreSQL

### An index in the default order does not serve a sort on a column that can hold NULL

- **What you see:** the library orders NULL first ascending on every backend. PostgreSQL puts it last ascending, so
  for a column that can hold NULL the library writes `NULLS FIRST` (`NULLS LAST` descending), and a B-tree index in
  the default order cannot serve that sort: declare the index `NULLS FIRST`. A column declared `nullable=False`
  keeps its plain index, and with `DjangoTable` a field of the model itself without `null=True`, other than
  a `GeneratedField`. A field across a relation can be NULL, a parent model's too, and so can any field of a model with
  `managed = False`. The model, as the `Table`, must say what the database holds: a column that is filled only by the
  declaration has its NULLs at the other end. The rule is in [Columns and ordering](rules.md#columns-and-ordering).
- **Example:** `ORDER BY age NULLS FIRST` on a large table is sorted, not read from `CREATE INDEX ON people (age)`;
  `CREATE INDEX ON people (age NULLS FIRST)` can serve it, and the descending order too.
- **How it is known:** the clause the library writes is pinned by `tests/test_sql.py`
  (`test_null_placement_is_written_only_where_the_database_needs_it`), which CI's `postgresql` and
  `postgresql-psycopg2-asyncpg` jobs run. The index is documented, not run: PostgreSQL's manual says a B-tree index is
  stored ascending with nulls last by default, and that one stored ascending with nulls first serves `ASC NULLS FIRST`
  and `DESC NULLS LAST` (https://www.postgresql.org/docs/current/indexes-ordering.html, opened 2026-11-23).
- **Requirement:** PRD-O2.

### A date after 9999-12-31 counts as that day

- **What you see:** PostgreSQL's `date` and `timestamp` hold days after 9999-12-31, which Python cannot read. A filter
  that reaches 9999-12-31 has no upper bound (PRD-F24), so `=` 9999-12-31 and `<=` it also find such a row, and `<` it
  does not. OpenSearch's date fields can hold such a day too (see its entry).
- **Example:** a `date` column holding 10000-01-05: `=` 9999-12-31 finds its row (and reading the row then fails in the
  driver, as any read of it does).
- **How it is known:** INFERRED from PostgreSQL's documented ranges (up to 5874897 AD for a `date`,
  https://www.postgresql.org/docs/current/datatype-datetime.html) and the library's open range, which
  `tests/test_sql.py` (`test_a_condition_that_reaches_the_last_day_has_no_upper_bound`) pins; not run with such a row.
- **Requirement:** PRD-F24.

### asyncpg sends the day 9999-12-31 as `infinity`

- **What you see:** a wrong answer without an error. asyncpg writes Python's `date.max`, 9999-12-31, as PostgreSQL's
  `infinity`, and `date.min`, 0001-01-01, as `-infinity`, whoever calls it; so it does with `datetime.max` and
  `datetime.min` (with a time zone, those of UTC). `infinity` is after every day, so in a `base_filter` or a `scope` of
  yours, or in the select that is your source, `until < date.max` shows rows of the plain day that it is to hide, and
  `until == date.max` misses them.
- **Who is hit:** an app on `postgresql+asyncpg` with rows that something else stored with the plain day: SQL, a
  migration, psycopg, another program. Rows that asyncpg stored hold `infinity`, and a comparison
  with `date.max` itself is right for them, or `datetime.max` in a `DateTime` column; the day in SQL text
  (`text("until <> '9999-12-31'")`) or another moment of it is not, and shows them. psycopg cannot read those rows
  (`DataError`). asyncpg reads both as the same day, so a cell does not tell them
  apart. Count both, with your table and column:

  ```sql
  SELECT count(*) FILTER (WHERE until = '9999-12-31') AS plain_day,
         count(*) FILTER (WHERE until = 'infinity') AS infinity
  FROM docs;
  ```

  For a `DateTime` column write `'9999-12-31 23:59:59.999999'` for the plain day, and `+00` after it where the column
  has a time zone. For the other end count `'0001-01-01'`, or `'0001-01-01 00:00:00'`, and `'-infinity'`. With 0 under
  `plain_day` a comparison with `date.max` as a value is right at this end.
- **What to do:** compare the column alone with 9999-01-01 by `<` and `>=`, which is right for both kinds of rows. A row
  whose own day lies in the last year counts as one without an end then, and one in the first year as one without a
  beginning.

  | In place of | Write |
  | --- | --- |
  | `until < date.max`, `until != date.max` | `until < date(9999, 1, 1)` |
  | `until == date.max`, `until >= date.max` | `until >= date(9999, 1, 1)` |
  | `func.coalesce(until, date.max) >= day` | `or_(until.is_(None), until >= day)` |
  | `since > date.min`, `since != date.min` | `since >= date(2, 1, 1)` |
  | `since == date.min` | `since < date(2, 1, 1)` |

  Never write 9999-01-01 in a `coalesce()`, nor after `==`, `!=`, `<=` or `in_()`: a row without an end holds a later
  day, so such a limit can show rows that it is to hide.
- **What the library does:** it changes and refuses no limit by such a day, as what your own expression means under its
  driver is yours to say. Where the values of a `base_filter` or a `scope` hold one, the log says so once for each table
  and argument, by the WARNING `datatables_limit_by_the_last_day`, also where the limit is right. **No WARNING proves
  nothing:** the day in SQL text, in your source, in the condition of a `full_text_search`, in a `tuple_()` or a range, given by `.params()` or a function (`callable_`), or made by a type of
  yours or the database is not looked for.
- **A user's filter** for 9999-12-31 finds the rows of both kinds. An order by the column puts the rows of `infinity`
  after those of the plain day, though their cells look the same.
- **Example:** 13 rows, 4 of which hold the day: the scope `until < date(9999, 12, 31)` shows 13 rows through asyncpg
  and 9 through psycopg; `until < date(9999, 1, 1)` shows 9 through both.
- **How it is known:** RUN 2026-12-27 (asyncpg 0.32.0, SQLAlchemy 2.1.10, PostgreSQL 18), the query above too.
  `tests/test_limits_sql.py` runs the lines to write on rows stored both ways
  (`test_what_the_guide_says_to_write_is_right_for_every_stored_form`), the driver's own result
  (`test_asyncpg_reads_a_limit_by_the_last_day_itself_as_infinity`) and the WARNING.
- **Requirement:** PRD-F24, PRD-F31.

### A `real` of a million or more is searched by its binary value

- **What you see:** PostgreSQL writes a `real` of a million or more with an exponent (`1.234567e+06`), so the library
  searches it by the text of the same number as a `double precision`, which is its exact binary value. Where that has
  more digits than the shortest form, a search for the shortest form can miss: psycopg reads the `real` from its text,
  so the table shows the shortest form, while asyncpg reads the binary value and shows what the search matches.
  Declare the column `double precision` to search it as it is shown.
- **Example:** a `real` holding 123456789, stored as 123456792: psycopg shows 123456790, and the search `123456790`
  does not find the row; `123456792` does.
- **How it is known:** 1234567 written as `1.234567e+06` is measured; the size from which an exponent is written, a
  million, is INFERRED from a `real`'s six digits of precision. The example is INFERRED, not run: the binary value is
  IEEE 754 single precision's nearest to 123456789; the shortest form is what PostgreSQL 12 and later write for a
  `real` (https://www.postgresql.org/docs/current/datatype-numeric.html); the widening to `double precision` is the
  library's (`_number_text_postgresql` in `src/datatables_backend/_sqlalchemy/functions.py`,
  `docs/decisions/006-number-search-text.md`).
- **Requirement:** PRD-F23.

<a id="a-fraction-on-a-real-column-is-missed-by-an-exact-filter"></a>

### A fraction in a column of single precision

- **What you see:** 0.7 in a single precision column is stored as 0.699999988, and the table shows 0.7. In plain SQL
  `= 0.7` compares it with the double precision 0.7 and finds no row. The library compares with both numbers, so `=`,
  `!=`, a list of values and the ends of a range take the row as its cell shows it, on MySQL and MariaDB for a number
  of up to six digits, as they show no more.
- **What to do:** declare the column as the database holds it: `REAL`, or `Float(24)`; on MySQL and MariaDB a `Float` is
  one. Of a column of single precision that the model calls `Double`, that an expression computes or that is under a
  `TypeDecorator`, the library does not know it, and compares with the double alone: there a user can ask for a range around the number, `between` 0.69
  and 0.71.
- **How it is known:** `tests/test_shown_values.py`, on PostgreSQL, MySQL, MariaDB, SQL Server and DuckDB.
- **Requirement:** PRD-F25.

### pgvector: the versions the library takes and the bounds it checks

- **What you see:** a search by meaning runs on pgvector 0.8.0 or later. An older one has no iterative scan, so an
  index answer it cuts short raises as at 0.8.x's defaults (the next entry) and no setting turns that off; the
  declaration check raises naming the version. The library's own bounds follow pgvector's: a declared
  vector holds 1 to 16,000 dimensions, pgvector's largest, and a query vector's element at most 3.4028235e38 in
  magnitude, the largest single-precision (`real`) value, which is how pgvector stores each element; the library
  refuses a larger one before anything is sent, with a message that does not quote the vector (PRD-F49). An HNSW or
  IVFFlat index on a `vector` column holds at most 2,000 dimensions, so a wider column (3,072, as some models give)
  has no index unless it is indexed in half precision (the next entry): without, its requests are exact below
  `max_exact_rows` and read every matching row above it, and the declaration check warns that the column has no
  index. The managed services document pgvector 0.8.2 to 0.8.7 (RDS,
  Aurora, Cloud SQL, AlloyDB, Azure, Neon, Aiven); none offers 1.0.0 yet, so their defaults are 0.8.x's (the next
  entry).
- **Example:** `VectorSearch('embedding', 16_001)` raises `ValueError` when it is built; a query vector holding
  `1e39` raises `ValueError` naming the largest magnitude.
- **How it is known:** CI runs pgvector 1.0.0 (the `postgresql` and `postgresql-psycopg2-asyncpg` jobs) and 0.8.7
  (`postgresql-pgvector-0-8`). The floor is MEASURED on 0.7.4 by hand (2026-12-20, PR #586): the declaration check
  raises naming the version, and a short draw finds neither iterative-scan setting, so the request raises; 0.8.0 to
  0.8.6 were not run. That the largest magnitude is stored is pinned by `tests/test_sql_vector.py`
  (`test_each_accepted_form_of_a_vector_finds_the_rows_its_floats_find`) on those jobs. The 16,000 and 2,000
  dimensions and the single-precision element are documented, not run
  (https://github.com/pgvector/pgvector/tree/v0.8.7, opened 2026-12-20). The services' versions are READ from each
  service's documentation on 2026-12-20 ([decision 029](decisions/029-search-by-meaning.md#setup)).
- **Requirement:** PRD-D25, PRD-F49.

### Under `vector_type='halfvec'` the distance is computed in half precision

- **What you see:** an index in pgvector's `halfvec` holds up to 4,000 dimensions. Under `vector_type='halfvec'` the
  library casts the vector column and the query vector to `halfvec(dimensions)`, which serves a `halfvec` column and
  a `vector` column under a `halfvec(dimensions)` expression index; a cast without the dimensions plans a sequential
  scan. halfvec holds a magnitude of at most 65,504: pgvector rounds each element to `real` and then to half
  precision, so the library refuses an element that rounds beyond it, and, under cosine, a vector all of whose
  elements round to 0, before anything is sent (PRD-F49). Both draws compute the distance in half precision, so below
  `max_exact_rows` the nearest rows are exact in half precision: two rows whose distances differ only beyond it may
  come in another order than a full-precision sort gives. A `vector` column whose stored element exceeds 65,504 fails
  in the database's cast; an expression index on it would have refused that row already. A `halfvec` column under the
  default `'vector'` answers as well, as pgvector casts the query vector to `halfvec`, but an element above 65,504
  then fails in the database, with its value in the message; the declaration check warns and names
  `vector_type='halfvec'`.
- **Example:** `VectorSearch('embedding', 3072, vector_type='halfvec')` over `embedding vector(3072)` and `CREATE INDEX
  ON documents USING hnsw ((CAST(embedding AS halfvec(3072))) halfvec_cosine_ops);`. A query vector holding `65520.0`
  raises `ValueError` naming halfvec; `65519.99` is sent, and pgvector stores it as 65,504.
- **How it is known:** the plans, the catalogue and the rounding are MEASURED on pgvector 0.8.7 and 1.0.0 (2026-12-20,
  [decision 029](decisions/029-search-by-meaning.md#pgvector-versions-schemas-and-drivers)) and pinned by
  `tests/test_sql_vector.py` on the jobs above. The 4,000 dimensions are documented, not run
  (https://github.com/pgvector/pgvector/tree/v0.8.7, opened 2026-12-20).
- **Requirement:** PRD-D25, PRD-F49.

### With pgvector 0.8.x, a search by meaning above `max_exact_rows` can raise until an iterative scan is on

- **What you see:** above `max_exact_rows` the nearest rows are the index's answer (PRD-C21). With the iterative
  scans off, an HNSW scan stops at its first `hnsw.ef_search` (40) candidates and applies the filter after it reads
  them: an unfiltered draw holds at most 40 rows, so `top_k` 100 (the default) comes back short, and a filtered draw
  holds only the matching rows among those 40.
  pgvector 0.8.x, which managed services ship, leaves both `hnsw.iterative_scan` and `ivfflat.iterative_scan` off;
  pgvector 1.0.0 sets `hnsw.iterative_scan` to `strict_order` and leaves `ivfflat.iterative_scan` off. A short draw
  with neither on raises `SchemaError`, naming both settings with their values and the `ALTER ROLE` or `ALTER
  DATABASE` statement that turns one on (for the role the app logs in as: a role's settings apply at login, not after
  `SET ROLE`); a short draw with one on is kept, with the WARNING `datatables_nearest_rows_short`. On pgvector before
  1.0.0 the setting is a setup step, not a fix for a rare case: at the defaults every request above the bound comes
  back short, but a filtered one of a table that leaves `max_exact_rows` unset, which is then answered exactly, and slower. The statement takes two steps for a role without superuser, as on managed services:
  until the session has used the vector type, PostgreSQL does not know the setting and refuses to store it
  (`permission denied to set parameter "hnsw.iterative_scan"`), so run `SELECT CAST('[0]' AS vector);` first in the
  same session, then `ALTER DATABASE app SET hnsw.iterative_scan = relaxed_order;`, then reconnect. The error message,
  these steps and the check name `relaxed_order`, on pgvector 1.0.0 too: `strict_order`, 1.0.0's default, cannot give
  back a nearer row it finds late, so a draw keeps fewer of the true nearest rows (measured below), and
  `check_vector_search` logs a WARNING for an HNSW index under it. The setting applies to the app's own vector queries
  too, whose `ORDER BY ... LIMIT` then gets rows slightly out of distance order: sort them again by the distance, as
  the library sorts its own draw. `ivfflat.iterative_scan` takes only `off` and `relaxed_order` (MEASURED on 0.8.7). Even with the scan on, a draw stops at `hnsw.max_scan_tuples` (20,000 by default)
  tuples, so an index's draw under a filter that keeps a small share of the rows is short once `top_k` divided by that share passes
  20,000 (`top_k` 100 under a filter keeping 0.5% of the rows); raise `hnsw.max_scan_tuples`. With `max_exact_rows`
  unset a filtered request up to 500,000 matching rows does not depend on it
  ([the next entry](#a-filter-far-from-the-query-can-fill-the-page-with-wrong-rows)). The library sets no pgvector setting itself.
- **Example:** on pgvector 0.8.7 with an HNSW index, `top_k` 100, `max_exact_rows=10_000` and a filter keeping 10% of a million rows: about 4
  rows come back and the request raises; after `ALTER DATABASE app SET hnsw.iterative_scan = relaxed_order` and a new
  connection, 100 rows come back. On pgvector 1.0.0, unfiltered, 1,000,000 child rows, a draw of 10,000: `strict_order`
  kept 0.906 of the true best 100, `relaxed_order` 0.998, and on one query `strict_order` kept none at every draw from
  1,000 to 10,000 (MEASURED 2026-12-20, #607; decision 029 point 6 found `relaxed_order` at least as good in 64 of 64
  cells).
- **How it is known:** the defaults are MEASURED on 2026-12-20 (`SHOW` on `pgvector/pgvector:1.0.0-pg18` and
  `0.8.7-pg18`), and so is the refused `ALTER` (a role without superuser that owns its database, on both images: the
  `ALTER DATABASE` fails on a new connection and passes after `SELECT CAST('[0]' AS vector)` in the same session); the
  short draws, the rows found by each order and the role of `hnsw.max_scan_tuples` are MEASURED in
  [decision 029](decisions/029-search-by-meaning.md); the share at which a draw comes back short is INFERRED from
  that limit. The raise and the warning are pinned by `tests/test_sql_vector.py`
  (`test_a_short_answer_with_the_iterative_scan_off_raises_naming_both_settings`,
  `test_a_short_answer_above_max_exact_rows_keeps_the_rows_found_and_says_so_once`), which CI's `postgresql`,
  `postgresql-psycopg2-asyncpg` and `postgresql-pgvector-0-8` jobs run. IVFFlat is not measured: its
  `ivfflat.probes` and `ivfflat.max_probes` limit a draw as `hnsw.ef_search` and `hnsw.max_scan_tuples` do
  (documented, not run: https://github.com/pgvector/pgvector/tree/v0.8.7#iterative-index-scans, opened 2026-12-20).
- **Requirement:** PRD-C21, PRD-D25.

### A filter far from the query can fill the page with wrong rows

- **What you see:** by default, nothing up to 500,000 matching rows but the time some requests take. An HNSW index walks the rows nearest the query and
  applies the filter to what it meets, so under a filter whose rows lie far from the query it stops at its bounds
  (`hnsw.max_scan_tuples`, `hnsw.scan_mem_multiplier`) with few of them, in hardly any order: a full page of wrong rows, with
  nothing to tell. So above 10,000 matching rows, on a table that leaves `max_exact_rows` unset, the library reads the
  1,000 rows nearest without the filter and applies it to them (`top_k` up to 100); when fewer than `top_k` are left it
  answers exactly, up to 500,000 rows with a vector (PRD-C21). `max_exact_rows=10_000`, written out, gives the behaviour of
  2.5.0 back: the index answers every request above it.
- **When the 1,000 rows are read:** where an HNSW or IVFFlat index of the declared distance without a WHERE clause bounds the
  reading, and the database holds the key unique in the vectors' table: by a primary key, a unique constraint that is not
  deferrable, or a unique index, of that column alone and without a WHERE clause. What the `Table` declares does not count, so one
  without `primary_key=True` is served alike. The library asks the catalogue for both (`pg_index`, one statement) before each such
  reading: a role that may not read `pg_catalog`, which PostgreSQL lets every role read, gets the
  database's error; a table that sets `max_exact_rows` asks no catalogue. Else the request goes on to the exact answer, which reads the matching rows alone:
  - a partial index, one on the base filter's own condition included, does not count: it serves only the index's draw above
    500,000 rows or above a `max_exact_rows` the table sets;
  - an index over another expression than the library orders by does not count (a `vector` column without dimensions, indexed as
    `(embedding::vector(768))`): give the column its dimensions, or index its cast to `halfvec(768)` and declare
    `vector_type='halfvec'`;
  - a partitioned table counts with an index on the table itself, which PostgreSQL marks valid once every partition has its
    own (`CREATE INDEX ON ONLY ...` and one `ATTACH PARTITION` each); indexes on the partitions alone do not count. PostgreSQL takes a
    unique index there only over every partition column
    ([its documentation](https://www.postgresql.org/docs/current/ddl-partitioning.html#DDL-PARTITIONING-DECLARATIVE-LIMITATIONS)), so the
    database can hold the key unique on its own only where the key is the only partition column: any other partitioned table is
    answered exactly, up to 500,000 matching rows, and `check_vector_search` says so;
  - a table that others inherit from (`INHERITS`) and a view do not count;
  - a key the database does not hold unique on its own does not count, one the `Table` declares primary included (a table without a
    key, or one row per document chosen from several revisions by a condition or `DISTINCT ON`): the key would find another
    row's distance. Where its values are unique, add a unique index. `check_vector_search` warns of such a key, and of a table
    others inherit from.
- **What is left to the index**, whose page can then be wrong:
  - more than 500,000 matching rows (child rows under child vectors): the WARNING `datatables_nearest_rows_approximate` is logged for each full answer, also where
    the column has no index that serves and the answer is exact;
  - a table that sets `max_exact_rows`, above that number, with nothing logged;
  - a filter the library cannot see, inside a database view or a row-level security policy, in a request that has no
    other: nothing is logged. Declare the view's condition as `base_filter` over its table, or set `max_exact_rows` above
    the view's rows. (With another filter a view is measured exactly, as it has no index; under a policy the 1,000 rows are read
    under the policy, so they can be wrong too.)
- **What it costs:** the 1,000 nearest rows took 15 to 17 ms at 768 dimensions. A request they cannot serve then
  measures every matching row: 206 ms at 100,000 rows of 768 dimensions and 960 ms at 500,000, warm, with two parallel workers
  (an earlier form of the query, on one core, took 282 and 1,417 ms), the count beside it 6 and 22 ms. The time grows with the matching rows and with the
  dimensions. PostgreSQL takes the workers from `max_parallel_workers_per_gather` (2 by default) and
  `max_parallel_workers`, so several such requests at once share them, and with none free one core does the work. A
  `top_k` above 100 is always answered this way, as 1,000 rows seldom hold enough.
  A source that is no `Table` (a select, a join) counts as filtered also in a request without a filter, as no
  statement shows whether it leaves rows out: the 1,000 rows, which all pass, usually answer it, and with a `top_k` above 100, or a key
  and a vector of two tables, every row is measured. Where that is too slow, set `max_exact_rows=10_000`, or
  declare the vector table's own key column as `unique_key`.
- **How often a request is served by the 1,000 rows:** 140,416 abstracts at `top_k` 100: of those asked under the
  abstract's own category 99.6%, under a filter that has nothing to do with the vectors 55% where it keeps 10% of the
  rows and all where it keeps 30% or 50%, and under other categories than its own 14%. An answer so served has the index's own recall, not an exact
  one's: 0.989 to 0.999 of the true nearest rows on the mean, at worst 0.88 at `top_k` 100 and 0.40 at `top_k` 10. The index's draw under the filter,
  which these requests got before, held 0.728 under other categories, and less than half of the rows for 23% of them.
- **What to do:** set the iterative scan to `relaxed_order` ([the entry above](#with-pgvector-08x-a-search-by-meaning-above-max_exact_rows-can-raise-until-an-iterative-scan-is-on)):
  with the scan off the index gives 40 rows in place of the 1,000, which never serve a `top_k` of 100, so every such request is
  answered exactly; under `strict_order` the rows served hold fewer of the true nearest (0.90 to 0.94 on the mean, at worst 0.51).
  Above 500,000 matching rows, narrow the rows with another filter or a scope, or set `max_exact_rows` above the rows
  the filter leaves and accept the time. A partial index on the filter's rows or a table partitioned by the filter's column,
  pgvector's own ways to filter, do not mend it: the query is as far from the rows they hold (22% and 40% of the true
  nearest 10 on synthetic clusters). An index on the filter's column makes the counts and the exact answer cheaper.
- **How it is known:** MEASURED 2026-12-22 on pgvector 1.0.0, PostgreSQL 18, 4 CPUs, HNSW at its defaults, `relaxed_order`
  ([decision 039](decisions/039-a-filter-far-from-the-query.md)); pgvector 0.8.7 with `relaxed_order` serves the same share. On an IVFFlat
  index (374 lists, the default probes, one run) about as many are served and they hold less: 0.80 to 0.93 of the true nearest 100 on the
  mean, at worst 0.44, and at `top_k` 10 at worst none, as such an index misses more of the 1,000 nearest: raise `ivfflat.probes`, or use HNSW.
  The branches are pinned by `tests/test_sql_vector.py` (from
  `test_a_far_filter_is_answered_exactly_where_the_index_draw_loses_its_rows` on), which CI's three PostgreSQL jobs run.
  That a row-level security policy acts as a view's condition does is INFERRED, not run. OpenSearch
  ([its entry](#opensearch-is-asked-for-more-neighbours-than-the-page-holds)) and Elasticsearch
  ([its entry](#elasticsearch-scores-many-neighbours-again-and-can-miss-the-nearest-under-a-far-filter)) differ.
- **Requirement:** PRD-C21.

### A server backend reads pgvector's settings only once it has used a vector

- **What you see:** nothing; this is why the library reads the settings as it does. `current_setting(name, true)` is
  NULL for a setting no loaded library defines, and a backend loads pgvector's library only once a statement uses
  its type. The draw and the reading run in one transaction, which a transaction-mode pooler keeps on one backend;
  behind a statement-mode pooler, or under autocommit behind a transaction-mode one, the reading may run on a backend
  that never ran the draw, and would find neither setting. So it carries a constant `CAST('[0]' AS vector)` beside
  them, and NULL then means pgvector before 0.8.0, which has neither setting.
- **Example:** on a new connection, `SELECT current_setting('hnsw.iterative_scan', true)` gives NULL;
  `SELECT current_setting('hnsw.iterative_scan', true), CAST('[0]' AS vector)` gives `strict_order` on 1.0.0.
- **How it is known:** the NULL without the cast is MEASURED on 1.0.0 and 0.8.7, pinned by `tests/test_sql_vector.py`
  (`test_a_new_connection_reads_the_iterative_scan_setting_only_beside_a_vector_cast`, and
  `test_the_reading_of_the_settings_holds_on_a_connection_that_never_ran_the_draw`, which replays the library's own
  statement on a new connection), in the three PostgreSQL jobs above. Which poolers move a statement to another backend
  is INFERRED from their modes, not run.
- **Requirement:** PRD-C21.

### An index's draw is ranked again with `ORDER BY distance + 0`

- **What you see:** nothing; the rows above `max_exact_rows` come nearest first. An index returns rows slightly out
  of distance order under `relaxed_order`, so the library ranks the draw
  again by distance and key. PostgreSQL 17 and later plan a plain `ORDER BY distance, key` over the draw as an
  incremental sort that trusts the index's order and sorts only ties; `distance + 0` makes it a full sort.
- **Example:** under `relaxed_order`, a draw whose index order puts a row at distance 0.31 before one at 0.30 is
  answered 0.30 first.
- **How it is known:** the incremental sort is MEASURED (EXPLAIN on pgvector 1.0.0, PostgreSQL 18, 2026-12-20) and
  pinned by `tests/test_sql_vector.py` (`test_above_max_exact_rows_the_index_answer_is_ranked_again_by_distance`). The
  exact answer above the bound carries `+ 0` for another reason: no vector index can order by it
  (`test_the_exact_draw_above_the_bound_takes_no_vector_index_and_can_run_in_parallel`). pgvector's
  README gives the same form, a materialized CTE re-sorted by `distance + 0`, "needed for Postgres 17+" (documented:
  https://github.com/pgvector/pgvector/tree/v0.8.7#iterative-index-scans, opened 2026-12-20).
- **Requirement:** PRD-O10.

### A statement that carries a query vector holds a number no other request's holds

- **What you see:** nothing; this is why the draw's `WHERE` ends with a condition such as `4611686018427387917 >= 0`,
  a new number for each request (each process counts from a random start, so processes behind one pooler do not
  repeat each other). PostgreSQL may run a prepared statement under a generic plan after five custom ones
  (`plan_cache_mode = auto`, the default), and a draw's generic plan never uses an HNSW index under a filter and
  parses the query vector's text once per row. Under SQLAlchemy, asyncpg prepares every statement and keeps up to
  `prepared_statement_cache_size` (100) per connection, so the sixth run of one text can be generic; psycopg 3
  prepares a statement once it has run `prepare_threshold` (5) times on a connection and keeps up to `prepared_max`
  (100), so the eleventh can. With a number of its own, no draw's text is sent twice, so each is planned for its own
  vector and filters; the planner folds the condition away, and SQLAlchemy's compiled cache keeps one entry, as the
  number is written into the text only when the statement runs. Each draw takes one place in those driver caches, so
  an app statement unused through the last 100 statements is prepared again (asyncpg) or counted from 0 again
  (psycopg 3); under asyncpg a connection holds up to about 150 prepared statements, as SQLAlchemy prunes its cache
  once it passes 150. Nothing is asked of the adopter: neither a cache size nor `plan_cache_mode` needs changing.
- **Example:** one connection, three tenants' filters over 1,000,000 rows under an HNSW index, 16 requests each,
  interleaved, so the tenants' draws shared one text: once that text ran generic, a tenant's draw took 1,446 ms on
  asyncpg and 1,460 ms on psycopg 3 committing each request, against 38 and 44 ms under custom plans; the two other
  tenants took 4,849 and 13,500 ms against 24 and 5. psycopg 3 never prepared a request that ended in a rollback.
  Below `max_exact_rows`, the exact draw's generic plan took 29 ms against 6. With the number, over 500,000 rows,
  every draw of 12 requests per tenant (3, 10 and 28 % of the rows, and none) ran a custom plan under both drivers,
  with the HNSW index where the first requests used it: 15 and 7 ms where the generic plan took 2,345 and 6,642. A
  `DjangoTable` sends the number in its text too, and Django prepares nothing unless its `OPTIONS` set
  `prepare_threshold`.
- **How it is known:** the generic plans and their timings are MEASURED (pgvector 1.0.0, PostgreSQL 18, counted by
  `pg_prepared_statements`' `generic_plans` and `custom_plans` and read from `auto_explain`, 2026-12-20, #609), and
  so are one compiled-cache entry and one `pg_stat_statements` entry for each form of the draw; that each draw's text is new is
  pinned by `tests/test_sql_vector.py`
  (`test_no_statement_that_carries_the_query_vector_runs_twice_with_the_same_text`) in CI's PostgreSQL jobs with
  pgvector. The drivers' defaults are documented in their source: SQLAlchemy's asyncpg dialect
  (https://docs.sqlalchemy.org/en/20/dialects/postgresql.html#prepared-statement-cache) and psycopg's
  `PrepareManager` (https://www.psycopg.org/psycopg3/docs/advanced/prepare.html), read 2026-12-20.
- **Requirement:** PRD-F49.

### A nearest row the page cannot find again is logged as lost

- **What you see:** a search by meaning runs two statements: the draw finds the nearest rows' keys, and the page reads
  those rows by their keys. A row the page does not find again is left out, and one WARNING on the `datatables_backend`
  logger, `datatables_nearest_rows_lost`, gives the number lost and names the key column. Now and then it is normal on a
  table that changes between the two statements (a row deleted, or its key changed). A steady one points at the key
  column's type as the SQLAlchemy `Table` (or the Django model) declares it: declared another type than the database
  stores (a shorter text, a text over a `CHAR(n)` column), the keys bound for the page are not the keys stored. Such a
  page is shorter than asked, while `recordsFiltered` still counts the lost rows. Declare the key column's type as
  stored.
- **Example:** a key column declared `String(3)` over a `varchar(10)`: the draw's key `abcdef` is bound as `abc`,
  which finds no row.
- **How it is known:** MEASURED, pinned by `tests/test_sql_vector.py`
  (`test_a_nearest_row_the_page_cannot_find_again_is_logged_naming_the_key_column`) in CI's three PostgreSQL jobs with
  pgvector. A row changed between the statements is INFERRED from the two statements, not run.
- **Requirement:** PRD-F49.

### pgvector outside the search_path needs `extension_schema`

- **What you see:** with pgvector installed in a schema the search_path does not reach (Supabase installs it in
  `extensions`, and its own examples qualify the type as `extensions.vector`), a query vector fails in the database
  ("type vector does not exist") until `VectorSearch` declares `extension_schema`. A declared schema qualifies the type
  and the operator in every statement, quoted by PostgreSQL's identifier rules: `CAST(... AS "Ext".vector)` and
  `OPERATOR("Ext".<=>)`, the reading of the settings after a short draw and the setup step its error message gives
  included. SQLAlchemy's `schema_translate_map` does not rewrite it: the map names the schemas of tables, and the
  operator is text inside `OPERATOR(...)`.
- **Example:** `VectorSearch('embedding', 1536, extension_schema='extensions')` for pgvector in `extensions`.
- **How it is known:** unqualified, the cast fails and the bare operator is not found, and `OPERATOR(schema.<=>)` runs
  and uses the index: MEASURED on 0.8.7 and 1.0.0
  ([decision 029](decisions/029-search-by-meaning.md#pgvector-versions-schemas-and-drivers)), pinned by
  `tests/test_sql_vector.py` with pgvector in a schema off the search_path whose name needs quoting (`Ext-Vec`), for
  the draw and for a short draw's error. That the map leaves the operator alone is INFERRED from SQLAlchemy's
  documentation of `schema_translate_map`, which rewrites a `Table`'s schema. Supabase's schema and its qualified
  type are documented (https://supabase.com/docs/guides/database/extensions/pgvector, opened 2026-12-20); whether
  its default search_path reaches `extensions` is not checked.
- **Requirement:** PRD-D25.

### A full-text match is served by a GIN index only as a bare condition

- **What you see:** with a query text (PRD-F50), `DjangoTable` selects the text's match and score in a subquery of
  their own and keeps the rows whose match holds. PostgreSQL pulls that subquery up, so the condition becomes the
  app's `tsv @@ query`, which a GIN index on the `tsvector` serves (a bitmap index scan). Written `match IS TRUE`, it
  would be no clause the index serves, and every row would be read.
- **What to do:** index the `tsvector` the full-text query matches with GIN; nothing else is needed.
- **How it is known:** MEASURED 2026-12-20 on PostgreSQL 18.7 (pgvector 1.0.0 image), 200,000 rows, a GIN index, a
  word in 200 of them: the subquery form with the bare condition planned a bitmap index scan on the GIN index (cost
  619), with `IS TRUE` a parallel sequential scan (cost 4,957). `DjangoTable` writes the bare condition; the fusion
  tests pass on that server.
- **Requirement:** PRD-F50.

### Under an aggregating annotation or `distinct()`, DjangoTable's draw sorts every row

- **What you see:** a `DjangoTable` whose annotations aggregate (a `Count` over a relation), or that is given a
  `distinct()` QuerySet, answers a query vector exactly at every size, and as slowly as an exact draw:
  PostgreSQL does not flatten a subquery that groups or is distinct into the draw, so no index orders it and every
  row the filters leave is sorted. Otherwise the draw uses the index through the QuerySet's subquery. A request
  without a query vector does not select the vector column, so it pays nothing for it.
- **Example:** `DjangoTable(Article, columns, annotations={'tags': Count('tags')}, vector_search=...)`, or a
  `filter(tags__name='x').distinct()` QuerySet, sorts every matching article for each query vector; filtering with
  `Exists()` in place of `distinct()` keeps the index.
- **How it is known:** MEASURED by EXPLAIN on pgvector 1.0.0, PostgreSQL 18, 20,000 rows, 2026-12-20: the plain
  subquery plans an index scan ordered by the distance; the grouped one a sequential scan, a hash aggregate and a
  sort; the distinct one a sequential scan, a sort and `Unique`, then a sort by the distance. That a subquery using
  `Exists()` keeps the index is INFERRED: it is a plain subquery with one more condition.
- **Requirement:** PRD-D25, PRD-C21.

### Apache AGE is read through a view that casts its `agtype`

- **What you see:** AGE's `cypher()` returns its own type `agtype`. A search over it fails (`operator does not exist:
  agtype ~~* text`), and so do an exact match on text and an option list. Cast to PostgreSQL's types, in a view, the
  same rows are searched, ordered, paged, counted and listed as any table's, with a missing property as NULL, the lowest
  in the order ([the recipe](usage.md#on-postgresql-with-apache-age)). The unique key trap of that recipe is AGE's too.
- **The casts:**

  | Property | Cast | Beware |
  |---|---|---|
  | text | `v::text` | `v::varchar`, or a column declared `varchar(n)` in `cypher()`'s `AS`, keeps the JSON quotes: `"Ann"` |
  | whole number | `v::bigint`, `v::int` | a fraction is rounded without an error: 2.7 is 3 |
  | decimal | `(v::text)::numeric` | `v::numeric` is refused (`cannot cast type agtype to numeric`); `v::float8` is a float |
  | boolean | `v::boolean` | |
  | date | `(v::text)::date` | `v::date` is refused |

- **What each connection needs:** nothing, to read the view, on a server with or without AGE in
  `shared_preload_libraries`; a role with `SELECT` on the view alone reads it, with the owner's rights (the next entry). A `cypher()` in the app's own select needs
  `LOAD 'age'` and `ag_catalog` in the `search_path` on every connection of the pool (that a server which preloads AGE
  needs only the path is INFERRED). Without the path a pattern with an edge fails with `operator does not exist: ag_catalog.graphid = ag_catalog.graphid`, even when
  every name is qualified; without the library with `unhandled cypher(cstring) function call`. A role that is no
  superuser may not `LOAD` it. In `sqlalchemy.text()` write `\:KNOWS` for `:KNOWS` after a bracket, which SQLAlchemy
  otherwise takes for a bound value.
- **An edge's `id(k)` as a row id:** it is the label's number times 2^48 plus a counter, so from label number 32 on it
  passes 2^53 and a browser may round it. Cast it to text, `edge_id::text`, where the page uses it as a row id (READ in
  `src/include/utils/graphid.h` of AGE 1.8.0; not run with so many labels).
- **Which PostgreSQL:** AGE 1.8.0 has a release for PostgreSQL 18 and none for 19 (READ 2026-12-23 in
  https://github.com/apache/age/releases; its image repository holds a development snapshot for 19).
- **How it is known:** MEASURED 2026-12-23 by hand on PostgreSQL 18.6 with AGE 1.8.0
  (`apache/age:release_PG18_1.8.0`), the recipe as printed through psycopg, psycopg2, psycopg's async form and asyncpg. CI runs
  no server with AGE, so no test pins it.
- **Requirement:** PRD-A7, PRD-D11.

### A view over an AGE graph applies its owner's row-level security

- **What you see:** a view reads its tables with the rights of the view's owner, and row-level security policies are the
  owner's too. A policy on a graph's tables (`"Person"`, `"KNOWS"`) that names the asking role then filters nothing in a
  view such as [the recipe's](usage.md#on-postgresql-with-apache-age): the role sees every row, with no error.
- **What to do:** create the view `WITH (security_invoker = true)`. The policies on the nodes and on the edges are then
  those of the asking role, which also needs `SELECT` on the graph's tables, or the view fails with `permission denied
  for table Person`. An app whose users share one database role gets nothing from policies by role: pass a `scope`.
- **Example:** with a policy that shows a role the people of team `red` alone, the plain view gave it all six edges, the
  one with `security_invoker` the two whose both ends are `red`.
- **How it is known:** MEASURED 2026-12-23 by hand on PostgreSQL 18.6 with AGE 1.8.0, both views created by a superuser
  and read by a role with `USAGE` on the graph's schema and `SELECT` on its tables, one policy for each table on the text of
  `properties`. Documented: https://www.postgresql.org/docs/18/sql-createview.html; AGE applies such policies since 1.7.0
  (https://github.com/apache/age/releases). Not tested: a policy that reads a session's setting, `FORCE ROW LEVEL
  SECURITY`, a path of several edges, and AGE before 1.8.0. No test pins it, as CI runs no server with AGE.
- **Requirement:** PRD-F31.

### PostgreSQL has no graph queries of its own

- **What you see:** neither the current release, PostgreSQL 19, nor an earlier one has `CREATE PROPERTY GRAPH` or
  `GRAPH_TABLE` (SQL/PGQ). It was committed for 19 and taken out before the release. Use AGE (above), or an ordinary
  join or recursive query over the tables, as a subquery.
- **How it is known:** READ 2026-12-23: the release notes of PostgreSQL 19, dated 2026-11-19
  (https://www.postgresql.org/docs/19/release-19.html), do not name it, and the commit that took it out, of 2026-09-07,
  is `b1f106c80cb` (https://github.com/postgres/postgres/commit/b1f106c80cbeb18d3a0219994d98a51a6eca8ede). Not run.
- **Requirement:** none.

### A `JSON` column cannot be ordered

- **What you see:** a click on the header of a column of SQLAlchemy's `JSON` raises PostgreSQL's "could not identify an
  ordering operator for type json". A `JSONB` column (`sqlalchemy.dialects.postgresql`) is ordered.
- **What to do:** declare it `orderable=False`, or store `JSONB`.
- **How it is known:** RUN 2026-12-27 on PostgreSQL 18 through psycopg.

## MySQL

### An exact match ignores trailing spaces under a PAD SPACE collation

- **What you see:** on a column with a PAD SPACE collation (such as `utf8mb4_general_ci` or `utf8mb4_unicode_ci`),
  `=`, a categorical filter and a `multi_values` list treat `'a '` and `'a'` as the same value, and a value of
  spaces only matches the empty string. Under the default collation of MySQL 8 (`utf8mb4_0900_ai_ci`, NO PAD)
  they are different values.
- **Example:** `multi_values: [" "]` on a column holding `''` finds that row under a PAD SPACE collation, and no
  row under the default one.
- **How it is known:** the default collation MEASURED 2026-11-22 on MySQL 8.4.13
  (`docs/decisions/004-numbers-and-the-empty-string-on-the-sql-servers.md`). A PAD SPACE collation: documented,
  not run.
- **Requirement:** PRD-F20, PRD-F26.

### A `DATETIME` keeps no offset, and a `TIMESTAMP` gives the UTC day only in a UTC session

- **What you see:** a time-zone-aware column on MySQL is read as UTC when it is a `DATETIME`, which stores no offset, so
  the application must write UTC. A `TIMESTAMP` is stored as UTC and read back in the session's `time_zone`, so it gives
  the UTC day only when that is `+00:00`. PostgreSQL and SQL Server store the instant. The rule is in
  [Types and matching](rules.md#types-and-matching).
- **Example:** a `TIMESTAMP` stored as 23:30 UTC on the 15th is 01:30 on the 16th in a session at `+02:00`, so a
  search for the 15th can miss it there.
- **How it is known:** MySQL's manual says it converts `TIMESTAMP` values to UTC for storage and back to the current
  time zone for retrieval, and does not for `DATETIME`
  (https://dev.mysql.com/doc/refman/8.4/en/datetime.html, opened 2026-11-23). That the library's day follows the
  session zone is MEASURED on MySQL and on MariaDB by `tests/test_sql.py`,
  `test_a_mysql_timestamp_is_read_through_the_session_time_zone` (SPEC-F21.12): a value stored at 23:30 UTC on the 15th
  is found by the 16th in a session at `+02:00` and by the 15th in a UTC one. CI's other MySQL tests run the session and
  Python in UTC, so `test_a_timezone_aware_column_compares_by_utc_day` shows only that the column works.
- **Requirement:** PRD-F21.

### A single precision `FLOAT` keeps six digits

- **What you see:** a single precision column (`FLOAT`, SQLAlchemy's `Float(24)`) holding 1234567 is read back as
  1234570, and its search text is `1234570`: the table shows 1234570, and a search for `1234567` finds nothing. A
  double precision column keeps every digit. Declare the column double precision (`Float(53)`, `DOUBLE`) to see
  them.
- **Example:** a `FLOAT` column holding 1234567: the column search `1234570` finds the row, and `1234567` does not.
- **A fraction** in such a column, which SQLAlchemy's plain `Float` makes on MySQL and MariaDB, is found by `=` where it
  has at most six digits; a cell that shows 1.23457 for 1.2345678 is not:
  [what to do](#a-fraction-in-a-column-of-single-precision).
- **How it is known:** MEASURED 2026-11-23 on MySQL 8.4.13 (`docs/decisions/006-number-search-text.md`), and the
  same on MariaDB by CI's run of the test (2026-11-29); pinned by
  `tests/test_sql.py` (`test_a_number_as_the_table_shows_it_finds_its_row`), which CI's MySQL and MariaDB jobs run.
- **Requirement:** PRD-F23.

## MariaDB

### Two lists of keys over a source that groups can lose rows

- **What you see:** a `SQLTable` whose source is a subquery with a `GROUP BY`, under two conditions
  `rows.c.id.in_(select(...))`, showed 1 row while both counts said 7, and option lists lacked values. No other row is
  shown. SQLAlchemy alone gives the same 1 row for the ordered statement. `SET optimizer_switch='split_materialized=off'`
  on the connection gave all 7.
- **How it is known:** MEASURED 2026-12-25 on MariaDB 12.3.3, in 2 of 6,864 random requests; MySQL 8.4 and Oracle 23
  gave none.
- **Requirement:** PRD-F31.

### The default collation ignores trailing spaces and accents

- **What you see:** MariaDB 12.3's default collation, `utf8mb4_uca1400_ai_ci`, is PAD SPACE and accent-insensitive,
  unlike MySQL 8.4's default (`utf8mb4_0900_ai_ci`, NO PAD). So `=`, a categorical filter and a `multi_values` list
  treat `'a '` and `'a'` as the same value, a value of spaces only matches the empty string, and `apfel` finds `Äpfel`
  ([What a database folds beyond ASCII letters and accents](#what-a-database-folds-beyond-ascii-letters-and-accents)).
  A column under a `_nopad_` collation (`utf8mb4_uca1400_nopad_ai_ci`) compares as MySQL's default does: documented,
  not run.
- **Example:** `multi_values: [" "]` on a column holding `''` finds that row.
- **How it is known:** MEASURED 2026-11-24 on MariaDB 12.3.3 (image digest pinned in CI's `mariadb` job): the server's
  `@@collation_server` is `utf8mb4_uca1400_ai_ci`, and `information_schema.COLLATIONS` lists `uca1400_ai_ci` as
  `PAD SPACE` and `uca1400_nopad_ai_ci` as `NO PAD`. Pinned by `tests/test_sql.py`
  (`test_white_space_is_a_value_on_a_string_column`, `test_the_library_folds_no_accent_the_collation_does_not`).
- **Requirement:** PRD-F20, PRD-F26.

### The dialect name is the URL's

- **What you see:** SQLAlchemy names the dialect `mariadb` only for a `mariadb+` URL (`mariadb+pymysql://`,
  `mariadb+aiomysql://`); a `mysql+` URL against a MariaDB server keeps the name `mysql`. The library's MariaDB
  branches (its NULL ordering and its day text) follow the name, so name the server in the URL. A search by meaning
  follows the server instead: SQLAlchemy learns it is MariaDB (`is_mariadb`) on the engine's first connection, which a
  request with a query vector, or `check_vector_search`, opens before it decides.
- **Example:** `mysql+pymysql://` against MariaDB takes the MySQL branches, and runs a search by meaning.
- **How it is known:** the `mariadb+` URLs MEASURED 2026-11-24 (the dialect name read in a local run against 12.3.3,
  CI's `mariadb` job); a `mysql+` URL against a MariaDB server: READ in SQLAlchemy's `_mariadb_shim`, and MEASURED
  2026-12-22 for a search by meaning (the name `mysql` and `is_mariadb` False before the first connection), pinned by
  `test_a_mysql_url_on_a_mariadb_server_runs_the_search_by_meaning`.
- **Requirement:** PRD-Q2, PRD-D25.

### A list of two or more text constants is compared with a `DECIMAL` column as doubles

- **What you see:** `IN ('12345678901234567.89', '0.30000000000000001')` over a `DECIMAL` column compares each entry as
  a double, so it finds a row holding 12345678901234567.90 too, while `= '12345678901234567.89'` with one text constant
  compares exactly. The library binds a number as a number (an `int` or a `Decimal`), never as text, so a list of
  numbers is compared as a single `=` is.
- **Example:** rows 12345678901234567.89 and 12345678901234567.90, a `multi_values` list of `12345678901234567.89`
  and `0.30000000000000001`: the first row only. A number bound as text would also find the second.
- **How it is known:** MEASURED 2026-11-25 on MariaDB 12.3.3: the example `decimal list of two` of
  `tests/test_reference_properties.py`, which CI's `mariadb` job runs, failed against a mutant that bound the number as
  text (a one-off run of the property). Not measured on MySQL.
- **Requirement:** PRD-F20, PRD-F25.

### A search by meaning reads a `VECTOR(n)` column, which SQLAlchemy cannot reflect

- **What you see:** `vector_search` runs on a `VECTOR(n)` column of float32 values, under cosine
  (`VEC_DISTANCE_COSINE`) and l2 (`VEC_DISTANCE_EUCLIDEAN`); MariaDB has no inner product, so `'inner_product'` raises
  `SchemaError`, as do `extension_schema` and `vector_type='halfvec'`. The column's SQLAlchemy type is never read, but
  SQLAlchemy has no type for it: reflecting a table that has one warns `Did not recognize type 'vector'` and raises
  `TypeError: NullType() takes no arguments`. Declare the table (the vector column as `LargeBinary`, or any type), or
  give the engine's dialect a type for the name before reflecting:
  `engine.dialect.ischema_names = {**engine.dialect.ischema_names, 'vector': LargeBinary}`, which reflects the column
  as `LargeBinary` on that engine alone. MariaDB refuses NaN, infinity, a number float32 cannot hold and another
  length when it stores a value, so no stored value is malformed; a column of other dimensions than the declaration's
  gives every distance as NULL, with no error, so each request answers no row: `check_vector_search` reads the
  column's type in `information_schema.COLUMNS` and reports it.
- **Example:** `VectorSearch('embedding', 768)` over `embedding VECTOR(768)` answers through `fetch` and `fetch_sync`,
  with the column declared `LargeBinary`, `NullType` or `String`.
- **How it is known:** MEASURED 2026-12-22 on MariaDB 12.3.3 with SQLAlchemy 2.1.10 (the reflection and its
  workaround, by hand; [decision 037](decisions/037-search-by-meaning-on-mariadb.md)); pinned by
  `tests/test_sql_vector_mariadb.py`
  (`test_the_vector_columns_declared_type_is_never_read_as_no_table_with_one_can_be_reflected`,
  `test_the_check_returns_true_for_a_vector_column_of_the_declared_dimensions`), which CI's `mariadb` and
  `mariadb-mysqlclient` jobs run.
- **Requirement:** PRD-D25.

### The query vector is bound as one JSON array text, which `VEC_FromText` reads

- **What you see:** the library binds the query vector as one text, its JSON array, and the statement reads it with
  `VEC_FromText(...)`; it is never written into the SQL, so a statement's text does not depend on the vector. That
  form runs on every driver CI runs: PyMySQL and mysqlclient (sync), aiomysql (`fetch`); the vector's float32 bytes
  bound as they are fail on aiomysql (`TypeError: 'str' object is not callable`). PyMySQL and mysqlclient
  write the bound values into the statement on the client, so the server parses each request as a new text and keeps
  no plan per vector. MariaDB Connector/Python (`mariadb+mariadbconnector://`) and asyncmy were not tested. An app
  that writes its own vectors as float32 bytes through mysqlclient connects with
  `connect_args={'binary_prefix': True}`: without it mysqlclient sends bytes as a plain string, which MariaDB refuses
  for a `VECTOR` column (`1292, Incorrect vector value`); PyMySQL marks bytes `_binary` itself.
- **Example:** a vector of 16,000 dimensions, the most `VectorSearch` takes (MariaDB's `VECTOR` holds up to 16,383),
  is one bound value.
- **How it is known:** MEASURED 2026-12-22 on MariaDB 12.3.3 through PyMySQL and aiomysql, at 768 and 16,000
  dimensions, and the bytes by hand ([decision 037](decisions/037-search-by-meaning-on-mariadb.md)); mysqlclient by
  CI's `mariadb-mysqlclient` job, which also showed its bytes refused without `binary_prefix` (the tests' own rows);
  that PyMySQL and mysqlclient write the values in on the client READ in their
  `Cursor.execute`; pinned by
  `test_the_query_vector_is_bound_as_one_json_text_at_every_size`, which CI runs through PyMySQL, mysqlclient and
  aiomysql.
- **Requirement:** PRD-F49.

### A zero vector's cosine distance is a NaN that MariaDB sends as 0.0

- **What you see:** under cosine, a zero vector's distance is NaN, which MariaDB sends as 0.0 and sorts before every
  number, so it would be the nearest row. The one test that tells it is `d = d`, false for it and for NULL. So every statement the library computes a
  distance in (the draw, the child rows' draw, the row fields' statement, a pane's draw) filters it by `d = d` in a
  derived table before it orders, groups, ranks or reads a distance: the row takes no part, as a NULL vector takes
  none, and a parent whose only child vectors are such takes none. The same filter stands in for `NULLS LAST`, which
  MariaDB lacks, and makes MariaDB read the query vector once instead of once a row: 0.39 s against 12.1 s at
  100,000 rows of 768 dimensions. MariaDB's documentation does not describe the NaN.
- **Example:** rows of `[0, 0, 0]` and `[1, 0, 0]`, a query of `[1, 0, 0]` under cosine: `SELECT VEC_DISTANCE_COSINE`
  gives 0.0 for both, and the library answers the second alone.
- **How it is known:** MEASURED 2026-12-22 on MariaDB 12.3.3 ([decision 037](decisions/037-search-by-meaning-on-mariadb.md));
  guarded by a live test in every MariaDB leg of CI (`tests/test_sql_vector_mariadb.py`, its `UNDISTANCED_CASES`,
  which first asserts that MariaDB still gives the 0.0), so a release that changes it fails there.
- **Requirement:** PRD-F49, PRD-D26.

### What a search by meaning runs on MariaDB

- **What you see:** every shape runs, exact: a table's own vector column, child vectors (a parent's distance is its
  nearest child's), the distance and the nearest child's columns as row fields (#602), a query text fused with the
  nearest rows, and a query text over child texts, each through the app's `FullTextSearch` callable over portable SQL
  (`INSTR`, `REGEXP_INSTR`). MariaDB's own full-text index (`MATCH ... AGAINST` over a `FULLTEXT` index) was not
  tested, and there is no recipe for it.
- **How it is known:** MEASURED 2026-12-22 on MariaDB 12.3.3, pinned by `tests/test_sql_vector_mariadb.py`.
- **Requirement:** PRD-D25, PRD-D26, PRD-F50.

### A search by meaning needs MariaDB 11.7 or later

- **What you see:** the `VECTOR` type and the `VEC_DISTANCE_*` functions came with MariaDB Community Server 11.7 and
  MariaDB Enterprise Server 11.4.5-3. On an older server no `VECTOR` column can be created, and a request with a query
  vector fails with the server's own error naming `VEC_FromText` or the distance function, unwrapped.
- **How it is known:** the releases READ in MariaDB's documentation of the vector type
  (https://mariadb.com/kb/en/vector); what an older server answers INFERRED, not run. MEASURED
  2026-12-22 on MariaDB 11.7.2: `tests/test_sql_vector_mariadb.py` passes whole there, as on the 12.3.3 CI runs.
- **Requirement:** PRD-D25.

## SQL Server

### An exact match ignores an emoji

- **What you see:** under SQL Server's default collation (`SQL_Latin1_General_CP1_CI_AS`) and others of its older ones, an
  emoji counts for no character, so `=`, a list of values and `!=` take `🧬 lab` and ` lab` for the same text, and an
  option list may show both as one entry. The search box, a column search and SearchBuilder's `contains`, `starts` and
  `ends` are right: the library compares a text with an emoji by code points there. Accents count in such a search.
- **What to do:** where your texts tell rows apart by an emoji alone, give the column a collation that compares
  by code points, such as `Latin1_General_100_BIN2_UTF8`; it tells capitals and accents apart too.
- **How it is known:** SQL Server 2022 found every row for `LIKE '%🧬%'` in CI (2026-12-30); that `=` follows the same rule
  is read from its documentation of collations, not run. The search is pinned by `tests/test_sql_search.py`.
- **Requirement:** PRD-F9.

### SQL text typed as a Boolean is an error

- **What you see:** `literal_column('tenant = 1 OR public = 1', Boolean)`, or a construct of your own of that type, as a limit
  raises "Incorrect syntax near '='". SQL Server has no boolean, so SQLAlchemy writes ` = 1` behind it, with this library or without.
  SQLAlchemy 2.0 does the same on Oracle (ORA-03048); SQLAlchemy 2.1 does not.
- **What to do:** use `text('tenant = 1 OR public = 1')`, which has no type.
- **How it is known:** MEASURED 2026-12-25 on SQL Server 2022 and 2025 with SQLAlchemy 2.1.10, and on Oracle 23.26 with 2.0.31; `tests/test_limits_ledger.py` holds it in
  CI's `sqlserver` job.
- **Requirement:** PRD-F31.

### An exact match ignores trailing spaces

- **What you see:** `=`, a categorical filter and a `multi_values` list treat `'a '` and `'a'` as the same value,
  as SQL Server compares strings, and a value of spaces only matches the empty string.
- **Example:** `multi_values: [" "]` on a column holding `''` finds that row. PostgreSQL and SQLite find none.
- **How it is known:** MEASURED 2026-11-22 on SQL Server 2022
  (`docs/decisions/004-numbers-and-the-empty-string-on-the-sql-servers.md`).
- **Requirement:** PRD-F20, PRD-F26.

### `ends` lets a value end in blanks after the text

- **What you see:** on a VARCHAR column (NVARCHAR not measured), `ends` `a` finds a stored `'a '` as well as `'a'`,
  and `!ends` `a` excludes both. `contains` and
  `ends` with a value that ends in a blank count the blank, as on every other database.
- **Why:** SQL Server's LIKE lets the matched value end in blanks beyond the end of the pattern, which shows only in
  a pattern that does not end in `%`: the one of `ends`. The library sends `LIKE '%a'` and does not work around it.
  Appending a mark to both sides (`column + '~' LIKE '%a~'`) would make `ends` exact on a VARCHAR, but a `CHAR(n)`
  column, which SQL Server pads with blanks, would then no longer end in its own text (INFERRED from the padding).
- **Example:** `ends` `a` over the values `'a '`, `' '` and `'a'` finds `'a '` and `'a'`; PostgreSQL, MySQL, MariaDB
  and SQLite find `'a'` only.
- **How it is known:** MEASURED 2026-11-29 on CI's `sqlserver` job (SQL Server 2022, run 46284003996), pinned by
  `test_a_trailing_blank_is_part_of_the_text_a_substring_condition_matches`.
- **Requirement:** PRD-F11.

### A statement of more than 2,097 parameters is refused

- **What you see:** SQL Server 2022 with ODBC Driver 18 answered a statement of 2,097 bound parameters and refused
  2,098 (error 8003 from the server). The budget of PRD-C17 keeps the largest statement of a request, the page's,
  at 1,538 parameters (two for each day of a list on a column that may hold a time and for each range, one for every
  other condition, and the page's offset and limit), which leaves 559 for a `base_filter`, a `scope` and for expression
  columns. Those bind in all three statements (the total, the filtered count and the page) and are stated here, not
  budgeted: a `base_filter` and a `scope` that together bind more than 559 parameters can make a request at the budget
  fail on SQL Server. A query text alone (PRD-F50) reads its kept rows back by one bound key each, up to `top_k`
  (1,000 at most), beside the budget: at `top_k` 1,000 a request at the budget leaves about 140 parameters for the
  `base_filter`, the `scope` and expression columns (INFERRED from the compiled page; a request at the budget with a
  text alone was not run on SQL Server). A query vector's keys are one bound JSON array (the entry on `OPENJSON`
  below), beside the budget too.
- **Example:** the global search `ann` over 2,098 columns binds 2,098 parameters in the filtered count and is refused;
  over 2,097 columns the count is answered and its page, which binds two more, is refused.
- **How it is known:** MEASURED 2026-11-22 on SQL Server 2022 with ODBC Driver 18 (CI runs 45083578654 and
  45083913250, `docs/decisions/005-the-largest-request-the-bounds-allow.md`).
- **Requirement:** PRD-C17.

### A decimal holds 38 digits at most

- **What you see:** a number of more than 38 digits in all, before and after the decimal point (a fraction's trailing
  zeros not counted, nor a leading zero, the zero before the point of a number below one, for one; a zero between the
  point and the first digit counts), on a `Numeric` column, is answered with `invalid_number`, whatever precision the
  column declares. An integer column never gets a fraction (PRD-F25), so a fraction of any length is answered there. No other database applies this bound.
- **Example:** `=` with a whole number of 39 digits, or `1e39`, or `0.` and 39 ones, on a `Numeric` column:
  `invalid_number` on SQL Server, no rows on PostgreSQL, MySQL and SQLite.
- **How it is known:** MEASURED 2026-11-22 (whole numbers) and 2026-11-24 (numbers with a point) on SQL Server 2022 with
  Microsoft's ODBC Driver 18, which refuses to send a longer decimal with `HY104`
  (`docs/decisions/004-numbers-and-the-empty-string-on-the-sql-servers.md`, `docs/decisions/010-decimal-numbers.md`);
  the boundary of 38 is pinned by `tests/test_sql.py`, and an integer column's answer to a fraction of 39 digits by
  `test_a_fraction_on_an_integer_column_is_compared_exactly_on_every_database` in CI's SQL Server job.
- **Requirement:** PRD-F25.

### A float's search text is written by `FORMAT`, which costs about four times a cast

- **What you see:** SQL Server's `CAST` writes a float with six digits (`1.23457e+006` for 1234567), which a search
  for the number the table shows would miss. The library searches a float column (`Float`, `REAL`, `DOUBLE`) by
  `FORMAT(x, 'R', 'en-US')` instead, which writes the shortest text that reads back as the same number. On a full
  scan that costs about four times a cast. A decimal and an integer column keep their `CAST`.
- **Example:** 200,000 rows of a `Float(53)` column, `LIKE '%7%'`: 0.21 s by `CAST`, 0.86 s by
  `FORMAT(..., 'R', 'en-US')`.
- **How it is known:** MEASURED 2026-11-24 on SQL Server 2022 (16.0.4325.4), CI runs 45305352267 (the texts) and
  45306324153 (the cost, the least of 3 runs; the culture) (`docs/decisions/006-number-search-text.md`).
- **Requirement:** PRD-F23.

### A database at a lower compatibility level is not tested

- **What you see:** CI runs SQL Server 2025 on a database at compatibility level 170 and SQL Server 2022 at 160, the
  level a new database gets from each server (the workflow sets none), and a database at a lower level is not run.
  The SQL the library writes only for SQL Server, beside a search by meaning, is three functions:
  `SWITCHOFFSET(..., '+00:00')` to give a time-zone-aware column's UTC time, `CONVERT(VARCHAR(10), ..., 23)` for its
  day text and `FORMAT(..., 'R', 'en-US')` for a float's search text. None is tied to a level that Microsoft's pages
  name (`FORMAT`'s page was not opened). A search by meaning reads a draw's keys by `OPENJSON`, which needs level 130
  (the entry on `OPENJSON` below). The
  SQL that SQLAlchemy's SQL Server dialect writes (the page's offset and limit, for one) is SQLAlchemy's, and its needs
  are not checked here: unknown.
- **Example:** a database set to `COMPATIBILITY_LEVEL = 120` is the case no run of this project covers.
- **How it is known:** the level is MEASURED 2026-11-24 on SQL Server 2022 (16.0.4325.4), CI run 45305352267
  (`docs/decisions/006-number-search-text.md`), and 2026-12-15 on both legs, CI run 49584924263 (2025-CU11-GDR1: 170;
  2022-CU27-GDR2: 160). The functions are READ in `src/datatables_backend/_sqlalchemy/functions.py`
  (`_utc_mssql`, `_day_text_mssql` and `_number_text_mssql`), and the job in `.github/workflows/ci.yml` (job
  `sqlserver`, both legs, no level set). Documented, not run: the pages for
  [SWITCHOFFSET](https://learn.microsoft.com/en-us/sql/t-sql/functions/switchoffset-transact-sql) and
  [CAST and CONVERT](https://learn.microsoft.com/en-us/sql/t-sql/functions/cast-and-convert-transact-sql) (both opened
  2026-11-23) name no compatibility level for `SWITCHOFFSET` or for style 23. The second names levels only for the
  default style of `time` and `datetime2` (110).
- **Requirement:** PRD-F21, PRD-F42, PRD-F23.

### A search by meaning reads a `VECTOR(n)` column of float32 values, which SQLAlchemy reflects as `VARBINARY`

- **What you see:** `vector_search` runs on a `VECTOR(n)` column of float32 values (the default base type), under
  cosine, l2 (`euclidean`) and the inner product (`dot`, the inner product negated, as pgvector's `<#>`), each by
  `VECTOR_DISTANCE`. The column's SQLAlchemy type is never read: SQLAlchemy has no type for it and reflects a
  `VECTOR(3)` as `VARBINARY(20)`, and a declared `LargeBinary`, `NullType` or `String` answers alike. A `VECTOR` holds at
  most 1,998 float32 values (error 2717 past it), so a declaration of more `dimensions` raises `SchemaError` before any
  statement. SQL Server refuses NaN, infinity, a number float32 cannot hold and another length when it stores a value,
  so no stored value is malformed; `check_vector_search` reads the column's type, its dimensions and its base type in
  `sys.columns` and reports a column of another type, of other dimensions, or of float16, a preview feature
  (`PREVIEW_FEATURES = ON`) whose distance to the float32 query vector SQL Server refuses (error 42243). A table of
  another database (`schema='otherdb.dbo'`, or a synonym) is read in that database's `sys.columns`; one of a linked
  server is not checked: one WARNING, and False. Under l2 and the inner product a distance past what float32 holds
  (elements near 3e38) fails each request that keeps the row with SQL Server's own error 8115, unwrapped.
- **Example:** `VectorSearch('embedding', 1998)` over `embedding VECTOR(1998)` answers through `fetch` and
  `fetch_sync`, with the column declared `LargeBinary`, `NullType`, `String` or reflected.
- **How it is known:** MEASURED 2026-12-22 on SQL Server 2025 RTM-CU11-GDR (17.0.5075.4) in CI
  ([decision 038](decisions/038-search-by-meaning-on-sql-server.md)); pinned by `tests/test_sql_vector_sqlserver.py`,
  which CI's `sqlserver` job runs.
- **Requirement:** PRD-D25.

### The query vector is bound as JSON text cast through `NVARCHAR(MAX)`

- **What you see:** the library binds the query vector as one text, its JSON array, and the statement reads it as
  `CAST(CAST(? AS NVARCHAR(MAX)) AS VECTOR(n))`; it is never written into the SQL. Without the first cast a text of more
  than 2,000 characters, which a vector of about 100 dimensions passes, fails: pyodbc sends a text whose type it is not
  given as `ntext`, which converts to no `VECTOR` (error 529, `Explicit conversion from data type ntext to vector is
  not allowed`). The draw's keys go the same way (below). CI runs pyodbc and aioodbc with Microsoft's ODBC Driver 18;
  mssql-python and pymssql were not run. An app that stores its own vectors binds them the same way.
- **Example:** a vector of 1,998 dimensions, about 40,000 characters of JSON, is one bound value.
- **How it is known:** MEASURED 2026-12-22 on SQL Server 2025 through pyodbc 5.5.0: 2,000 characters answer, 2,001
  fail ([decision 038](decisions/038-search-by-meaning-on-sql-server.md)); pinned by
  `test_the_query_vector_is_bound_as_the_json_text_of_its_numbers_at_every_size`, through pyodbc and aioodbc.
- **Requirement:** PRD-F49.

### NULL sorts first, so a draw leaves out the rows without a vector

- **What you see:** SQL Server sorts NULL before every number and has no `NULLS LAST`, so a plain
  `ORDER BY distance` would take a row without a vector first. Every statement the library computes a distance in
  (the draw, the child rows' draw, the row fields' statement, a pane's draw) leaves those rows out by its `WHERE`, and
  no other distance is NULL. A `CASE` in the `ORDER BY` would write the distance again, and SQL Server then computes it
  again (17 s against 0.05 s at 100,000 rows of 768 dimensions). Child vectors take each parent's least distance by
  `MIN` in a derived table: SQL Server refuses an aggregate over an expression that mixes an outer reference with a
  column (error 8124).
- **How it is known:** MEASURED 2026-12-22 on SQL Server 2025 in CI, NULL distances looked for with elements from 1e-45
  to 3e38 ([decision 038](decisions/038-search-by-meaning-on-sql-server.md)); that a row without a vector takes no part
  is pinned by
  `test_a_row_without_a_vector_or_a_usable_distance_takes_no_part_and_the_top_k_fills_from_the_usable_rows`.
- **Requirement:** PRD-F49, PRD-D26.

### A zero vector's cosine distance is 1.0, so the library leaves it out by its norm

- **What you see:** under cosine SQL Server gives a zero vector's distance as 1.0, a number, where it has no direction
  to compare, so it would rank among the rows at 1.0 and before every row farther. It squares lengths in float32, so a
  vector shorter than about 1e-19 is at 1.0 from its own direction too, and one longer than about 1.8e19 can be at 0.0
  from its opposite. Under cosine every statement the library computes a distance in (the draw, the child rows' draw,
  the row fields' statement, a pane's draw) keeps only the rows whose vector is not NULL and whose
  `VECTOR_NORM(v, 'norm2')` is between about 1.3e-19 and 7.9e18: any other row takes no part, as a NULL vector takes
  none, a parent whose only child vectors are such takes none, and a row only a query text found shows no distance. The
  test costs 17 ms of a draw of 71 ms at 100,000 rows of 768 dimensions, and under 1 ms under a filter that keeps 1 row
  in 50; written as a `CASE` around the distance it would cast the query vector once a row (56 s). Under l2 and the
  inner product a zero vector has a distance, as everywhere. The query vector's own length is not tested beyond zero:
  one outside those bounds ranks by a wrong angle.
- **Example:** rows of `[0, 0, 0]`, `[1, 0, 0]` and `[0, 1, 0]`, a query of `[1, 0, 0]` under cosine: `VECTOR_DISTANCE`
  gives 1.0, 0.0 and 1.0, and the library answers the second and the third.
- **How it is known:** MEASURED 2026-12-22 on SQL Server 2025 in CI runs 51086666718, 51100048561 and 51101712079
  ([decision 038](decisions/038-search-by-meaning-on-sql-server.md)); pinned by `UNDISTANCED_CASES`,
  `test_a_stored_zero_vector_under_cosine_is_never_nearest_and_its_row_shows_no_distance` and
  `test_a_vector_whose_length_sql_server_measures_no_angle_by_takes_no_part_under_cosine` in
  `tests/test_sql_vector_sqlserver.py`.
- **Requirement:** PRD-F49, PRD-D26.

### The page reads a draw's keys by `OPENJSON`, in the key column's type

- **What you see:** under a query vector, the page, the row fields' statement and the panes' counts bind a draw's keys
  as one JSON array of texts, read by `OPENJSON`, so the statement's text is the same for 3 keys as for 1,000 and SQL
  Server's limit of 2,100 parameters is never near. `ISNULL(<the key column of no row>, value)` gives each text the key
  column's own type, length and collation, as SQL Server has them, not as SQLAlchemy declares them: the comparison
  follows the column's collation (`a` is not `A` in a case-sensitive one) and seeks its index, and a `VARCHAR` key in
  another code page than the database's, Cyrillic or UTF-8, keeps its characters. Whole-number, text and UUID keys are
  read back, a UUID stored as `UNIQUEIDENTIFIER` or as 32 hexadecimal digits (`native_uuid=False`). A query text alone
  reads its kept keys back through an `IN` list of one bound key each, as it did before (the entry on 2,097 parameters
  above). `OPENJSON` needs a database at compatibility level 130 or later (READ,
  https://learn.microsoft.com/en-us/sql/t-sql/functions/openjson-transact-sql), so a search by meaning does too.
- **Example:** over 100,000 rows keyed by a `VARCHAR(10)`, the page of a draw of 1,000 keys reads the table by an
  index seek alone.
- **How it is known:** MEASURED 2026-12-22 on SQL Server 2025 in CI (the plans' operators); pinned by
  `test_the_page_seeks_the_keys_index`, `test_a_key_of_another_collation_than_the_databases_is_read_back` and
  `test_the_page_reads_up_to_1000_drawn_keys_in_one_statement_whose_text_is_the_same_for_any_number`.
- **Requirement:** PRD-F49.

### A search by meaning needs SQL Server 2025, and SQL Server 2022 is refused

- **What you see:** the `VECTOR` type and `VECTOR_DISTANCE` came with SQL Server 2025 (release 17). On SQL Server 2022
  a request with a query vector raises `SchemaError` naming SQL Server 2025, before any statement reads the table,
  and `check_vector_search` raises the same, where `sys.columns` has no `vector_dimensions` column (error 207). The
  library knows the server by what it is: a release of 17 or later, which the first connection tells, needs no
  statement, and any other server is asked `SERVERPROPERTY('EngineEdition')` once for each engine: SQL Server itself (1
  to 4) of an older release is refused, and any other answers for itself. Azure SQL Database (5), Azure SQL Managed
  Instance (8) and SQL database in Fabric (12) have the `VECTOR` type whatever release they report, Managed Instance
  under its always-up-to-date update policy; CI runs none of them.
- **How it is known:** MEASURED 2026-12-22 on SQL Server 2022 CU27-GDR2 in CI; the editions READ in
  https://learn.microsoft.com/en-us/sql/t-sql/functions/serverproperty-transact-sql and the services' vectors in
  https://learn.microsoft.com/en-us/sql/t-sql/data-types/vector-data-type; pinned by
  `test_a_server_without_the_vector_type_refuses_a_query_vector_and_the_check_naming_sql_server_2025` and
  `test_a_service_that_is_no_sql_server_of_an_older_release_is_asked_and_answers_for_itself` on the 2022 leg, and by
  `test_a_new_engine_asks_a_server_with_vectors_nothing_about_itself` on the 2025 one.
- **Requirement:** PRD-D25.

### What a search by meaning runs on SQL Server

- **What you see:** every shape runs, exact: a table's own vector column, child vectors (a parent's distance is its
  nearest child's), the distance and the nearest child's columns as row fields (#602), a query text fused with the
  nearest rows, and a query text over child texts, each through the app's `FullTextSearch` callable over SQL Server's
  SQL (`CHARINDEX`, `STRING_SPLIT`). SQL Server's own full text (`CONTAINS`, `FREETEXTTABLE` over a full-text index)
  was not tested, and there is no recipe for it. No vector index is used: `VECTOR_SEARCH` over a DiskANN index filters
  after its search ([decision 036](decisions/036-indexes-on-oracle-mariadb-and-sql-server.md)).
- **How it is known:** MEASURED 2026-12-22 on SQL Server 2025, pinned by `tests/test_sql_vector_sqlserver.py`.
- **Requirement:** PRD-D25, PRD-D26, PRD-F50.

### A node or an edge table is an ordinary table, but for its own identifiers

- **What you see:** a node table (`CREATE TABLE ... AS NODE`), and a select with `MATCH` over an edge table, are served
  as any table and subquery ([the recipe](usage.md#on-sql-server)). SQL Server adds columns of its own to such a table,
  and reflection lists them: `graph_id_<hex>`, which no query may read (error 13908), and `$node_id_<hex>`. The library
  reads the declared columns only, so a reflected node table works; a `select()` of the whole reflected table fails.
- **`$node_id` and `$edge_id`:** they are not columns, so a `Column('$edge_id')` of a SQLAlchemy table fails (error 207,
  as SQLAlchemy quotes the name). Select one under a name of your own in the SQL text, `$edge_id AS edge`; it is a JSON
  text and serves as the `unique_key` of a table of matches, but shows the page the schema's and the table's names, so
  the recipe gives the edge table a key of its own. Microsoft advises against taking a dependency on its form
  and against comparing these identifiers in a condition, for which `MATCH` is there (READ in
  https://learn.microsoft.com/en-us/sql/relational-databases/graphs/sql-graph-architecture, opened 2026-12-23).
- **`MATCH` in a SQLAlchemy `select()`:** `.where(text('MATCH(p-(k)->f)'))` over three aliases answers the same, but
  SQLAlchemy cannot see that the text joins them and warns of a cartesian product at every new statement. The recipe's
  `text(...).columns(...)`, or a view, does not.
- **How it is known:** MEASURED 2026-12-23 on SQL Server 2025 CU11-GDR1 and 2022 CU27-GDR2 with ODBC Driver 18. The recipe
  and the reflected table are pinned by the tests on `dtb_test_graph_person` in `tests/test_sql_vector_sqlserver.py`, which run on both
  legs of CI's `sqlserver` job.
- **Requirement:** PRD-A7, PRD-D11.

### A `SHORTEST_PATH` source has no SearchPanes counts

- **What you see:** a table over a select with `MATCH(SHORTEST_PATH(...))` is searched, ordered, paged and counted, and
  its option lists are read. A request for SearchPanes' counts (`cascadePanes` or `viewTotal`), once a filter is set, raises SQL Server's error
  13957, `Recursive MATCH queries cannot be used in subqueries`: the library reads the source twice in one statement
  there.
- **Do not put the path in a view to avoid it.** SQL Server then answers a statement that reads the view twice, but with
  wrong numbers and no error, also without this library: over 12 rows,
  `SELECT (SELECT COUNT(*) FROM reach), (SELECT COUNT(*) FROM reach WHERE id = 1)` gave 17 and 5 where 12 and 4 are
  right, and the panes' totals were wrong in the same way.
- **What to do:** leave `cascadePanes` and `viewTotal` off for such a table, or write the paths into a table and give the
  library that one, over which the same statements were right.
- **How it is known:** MEASURED 2026-12-23 on SQL Server 2025 CU11-GDR1 and 2022 CU27-GDR2, the wrong numbers by hand in
  raw SQL. The
  error is pinned as today's result by
  `test_a_path_of_any_length_is_served_and_its_searchpanes_counts_are_refused_by_sql_server`.
- **Requirement:** PRD-R8.

## SQLite

### A search folds ASCII letters only

- **What you see:** a search, and an exact match, ignore case for the letters A to Z only; `ä` does not find `Ä` on
  SQLite, where PostgreSQL (in a UTF-8 locale), MySQL and SQL Server find it. The rule is in
  [Types and matching](rules.md#types-and-matching), and the other engines are in the table of
  [What a database folds beyond ASCII](#what-a-database-folds-beyond-ascii-letters-and-accents).
- **Example:** a column holding `Äpfel`: the global search `äpfel` finds no row on SQLite, and `ÄPFEL` finds it.
- **How it is known:** the global search is pinned by `tests/test_sql.py`
  (`test_the_global_search_finds_a_capital_beyond_ascii_by_its_own_case_and_a_small_one_where_the_database_folds`),
  which CI's `tests` job runs on SQLite. An exact match is READ (`_sqlalchemy/conditions.py`, `_equals_condition`
  and `_lower`: `lower(column) = lower(value)`), and SQLite's manual says `lower()` converts ASCII characters only
  (https://www.sqlite.org/lang_corefunc.html, opened 2026-11-23): documented, not run for the exact match.
- **Requirement:** PRD-F9.

### A time-zone-aware column keeps no offset

- **What you see:** SQLite stores the text it is given, so a value written with an offset keeps it in the cell, and
  `=` takes its day as written, without the offset, while the search box takes the day in UTC. The application must write
  UTC; SQLAlchemy itself writes no offset. The rule is in [Types and matching](rules.md#types-and-matching).
- **Example:** `2026-07-16 01:00:00+02:00` (23:00 UTC on the 15th) is compared as 01:00 UTC on the 16th: `=` `2026-07-16`
  finds it and `=` `2026-07-15` does not. In the search box it is the other way round.
- **How it is known:** pinned by `tests/test_sql.py`
  (`test_an_aware_value_written_with_an_offset_is_read_without_it_on_sqlite`), which CI's `tests` job runs.
- **Requirement:** PRD-F21.

### A decimal is not compared exactly

- **What you see:** a whole number outside the signed 64-bit range can match a neighbouring value on a `Numeric` column,
  and a fraction can match a neighbouring value, or zero when it is too small for a float. SQLite stores no exact
  decimal, and SQLAlchemy sends it a decimal as a floating-point number. An integer column is compared exactly: it
  never gets the fraction (PRD-F25). PostgreSQL compares the number exactly, MySQL and MariaDB except a fraction of more than 30
  digits after the point (below), and SQL Server up to 38 digits (it refuses a longer one).
- **Example:** a `Numeric(30, 0)` column holding 18446744073709551616 (2^64): `=` 18446744073709551617 finds that row on
  SQLite and no row on PostgreSQL, MySQL or SQL Server. On SQLite, `=` 1e-16383 on a `Numeric` column finds the row
  holding 0.
- **How it is known:** MEASURED 2026-11-22 on SQLite 3.53.1, PostgreSQL 18.7, MySQL 8.4.13 and SQL Server 2022
  (`docs/decisions/004-numbers-and-the-empty-string-on-the-sql-servers.md`), and for a fraction on a `Numeric` column
  MEASURED 2026-11-24 on SQLite (`docs/decisions/010-decimal-numbers.md`). That `1e-16383` matches 0 on SQLite's `Numeric` column is
  MEASURED 2026-11-28 (UTC) by the example 'decimal one at the fraction limit' of `tests/test_reference_properties.py`
  (sent as `1.0e-16383`), which CI's `tests` jobs run; on MySQL's and MariaDB's it is INFERRED from their comparison of
  a fraction of more than 30 digits as a float (`= 1e-400` was MEASURED there, decision 010).
- **A ranked list:** on a `Numeric(p, 0)` key column a row SQLAlchemy wrote past 2^53 holds a neighbouring number,
  as SQLAlchemy sends it a float, so no key finds it (PRD-F48); a row SQLite wrote itself keeps its integer and ranks
  at its key's place. An integer key column, `BigInteger` for 64 bits, keeps every key exact. MEASURED 2026-12-20 by
  `test_whole_numbers_of_64_bits_rank_their_rows_on_a_wide_decimal_key` and
  `test_a_decimal_key_past_53_bits_ranks_its_row_as_the_database_holds_it`.
- **Requirement:** PRD-F25, PRD-F48.

### An expression deeper than 1,000 is refused

- **What you see:** SQLite refuses a statement whose expression is deeper than 1,000 ("Expression tree is too large
  (maximum depth 1000)"). SQLite reads a chain of conditions joined by AND or OR from the left, so each adds a level.
  Across the shapes of a request measured (a chain of words, the global search over many columns, negated words,
  criteria, nested groups, lists of days), the depth was at most 9 above the number of conditions, so the budget of
  960 conditions stays inside it. A `base_filter`, a `scope` or an expression column that is deep adds levels of its
  own, stated here, not budgeted. A SQLite build may set another depth (`SQLITE_MAX_EXPR_DEPTH`): documented, not run.
- **Example:** a negated word of the global search over 991 columns is answered and over 992 is refused.
- **How it is known:** MEASURED 2026-11-22 on SQLite 3.53.1 with Python 3.14.7, the build limit 1,000 read from the
  error text (`docs/decisions/005-the-largest-request-the-bounds-allow.md`).
- **Requirement:** PRD-C17.

### An order by a column of the rows around a subquery fails on SQLite 3.46.1

- **What you see:** `no such column: ...` where a subquery's own `ORDER BY` names a column of the statement around it.
  In a `DjangoTable` that is a `Subquery()` over a QuerySet ordered by what it holds of an `OuterRef()`, as
  `tags.alias(owner=OuterRef('owner__name')).order_by(Case(When(name=F('owner'), then=1), default=2), 'id')`, or by SQL text
  that names a table of the QuerySet around it. No row is shown. Django alone, and the statement below alone, fail in the same way. SQLite 3.46.1 is what Python has on Debian 13, on Ubuntu 26.04 and in the
  image `python:3.14`; 3.53.1 answers. The versions between them were not tried.
- **Example:** `SELECT (SELECT t.name FROM tags AS t ORDER BY t.name = docs.title LIMIT 1) FROM docs`.
- **What to do:** compare with the outer column in a `filter()` instead of the order. For the first name of the example,
  the tag named like the owner, else the first tag:
  `Coalesce(Subquery(tags.filter(name=OuterRef('owner__name')).values('name')[:1]),
  Subquery(tags.order_by('id').values('name')[:1]))`. Or use a Python with a newer SQLite, such as uv's own.
  `sqlite3.sqlite_version` tells the version.
- **How it is known:** RUN 2026-12-27 (UTC) on SQLite 3.46.1 and 3.53.1, with this library, 2.8.1 and Django alone, the
  way round on 3.46.1; pinned by
  `test_sql_text_of_a_subquery_reads_the_joins_of_the_queryset_around_it` on both.
- **Requirement:** PRD-J1.

### A stored value that is no vector fails a search by meaning with sqlite-vec's own error

- **What you see:** a search by meaning on SQLite fails as an `OperationalError` (which SQLAlchemy wraps) whenever the
  filters keep a row whose vector column holds a value sqlite-vec 0.1.9 cannot read as a vector of the query vector's
  dimensions. The library does not reword these errors: the extension is before its 1.0, and its wording is its own.

  | Stored value | sqlite-vec's error |
  |---|---|
  | A BLOB of another number of dimensions | `Vector dimension mistmatch. First vector has 3 dimensions, while the second has 4 dimensions.` (its spelling) |
  | A BLOB whose length is no multiple of 4 | `Error reading 1st vector: invalid float32 vector BLOB length. Must be divisible by 4, found 5` |
  | An empty BLOB | `zero-length vectors are not supported.` |
  | An INTEGER or a FLOAT | `Error reading 1st vector: Input must have type BLOB (compact format) or TEXT (JSON), found INTEGER` |
  | A text that is no JSON array | `JSON array parsing error: Input does not start with '['` |

  A connection that has not loaded the extension fails every search by meaning with SQLite's own `no such function:
  vec_distance_cosine` (`vec_distance_l2` under `'l2'`). A NULL is left out before the distance is computed, and the
  zero vector under cosine or a NaN element under either distance has a NULL distance, which the library leaves out
  (PRD-F49).
- **What to do:** store each vector as a BLOB of `dimensions` float32 values; `check_vector_search` counts the rows
  that are not over the whole table and gives the condition that finds them. Load the extension on every connection
  ([the recipe](usage.md#on-sqlite-with-sqlite-vec)).
- **How it is known:** MEASURED 2026-12-21 on sqlite-vec 0.1.9, SQLite 3.53.1 and 3.55.0
  ([decision 030](decisions/030-search-by-meaning-on-sqlite.md#values-that-are-no-vector)); pinned by
  `tests/test_sql_vector_sqlite.py`.
- **Requirement:** PRD-D25, PRD-F49.

### FTS5 raises on its own query syntax, and `bm25()` scores only beside its MATCH

- **What you see:** with a query text ranked by FTS5 (PRD-F50), a MATCH given the user's text as it is fails the
  request with an `OperationalError` on much of what a user types: `fts5: syntax error near "AND"` for a trailing
  `AND`, `unterminated string` for a stray `"`, `no such column: apple` for `-apple`, and so for `(`, `+`, `!`, `'`, `.`
  and `name:word`. `bm25()` in a statement whose FROM does not name the FTS5 table with its MATCH returns 0, with no
  error. A SQLite built without FTS5 fails with `no such module: fts5`.
  Inside an aggregate, `max(bm25(...))` under `GROUP BY` or in a correlated subquery, FTS5 raises `unable to use
  function bm25 in the requested context`; the library scores a child table's texts (`child_text`) in a subquery and
  groups after it, so its own statement never asks that.
- **What to do:** quote each word and join the words with `OR`, in SQL, as the callable's recipe does, and let its
  condition join the FTS5 table to the rows by the `rowid`
  ([the recipe](usage.md#fused-with-a-full-text-ranking)); `SELECT sqlite_compileoption_used('ENABLE_FTS5')` tells
  whether FTS5 is built in. `check_vector_search` does not check the text half.
- **How it is known:** MEASURED 2026-12-21 on SQLite 3.53.1
  ([decision 031](decisions/031-child-vectors-and-full-text-on-sqlite.md)); the missing module's error is INFERRED
  from SQLite's answer to a module it does not have (`no such module: fts9`), as no SQLite without FTS5 was at hand.
  The recipe is pinned by `tests/test_sql_vector_sqlite.py`.
- **Requirement:** PRD-F50.

## DuckDB

CI's `duckdb` job runs `tests/test_sql.py`, `tests/test_sql_paging.py`, `tests/test_sql_ranked.py`, `tests/test_sql_whole_numbers.py`, `tests/test_sql_search.py` and `tests/test_reference_properties.py` on a
DuckDB file through duckdb-engine (CI's `tests` job on 3.14 runs `tests/test_sql_vector_duckdb.py` on files of its own), at the versions `uv.lock` pins (DuckDB 2.0.1, duckdb-engine 0.17.0 on 2026-12-15).
A day of a `DateTime` is its date and a timezone-aware column's day is its UTC day, by DuckDB's own forms
(`src/datatables_backend/_sqlalchemy/functions.py`, `_day_text_duckdb` and `utc`); the generic ones kept a timestamp's
time and read a `TIMESTAMPTZ` in the session's zone (MEASURED 2026-12-15, the run on issue #440).

### Only `fetch_sync` runs

- **What you see:** DuckDB's Python package has no async driver, so `fetch` cannot run on it: SQLAlchemy's
  `create_async_engine('duckdb:///data.db')` raises `InvalidRequestError`. The README lists DuckDB async as
  unsupported. An async app runs `fetch_sync` in a worker thread.
- **Example:** `await table.fetch(params, session)` has no `AsyncSession` over DuckDB to run on.
- **How it is known:** READ in SQLAlchemy 2.0's `AsyncEngine.__init__` (`sqlalchemy/ext/asyncio/engine.py`), which
  requires `dialect.is_async`; MEASURED in the run on #440 (every async test errored). The `duckdb` job leaves
  `DTB_SQL_ASYNC_URL` unset, and the async tests skip there with the reason.
- **Requirement:** PRD-A12.

### A text search fails with SQLAlchemy 2.0

- **What you see:** a word in the search box, or a "contains" filter, raises DuckDB's "Invalid escape string". Use
  SQLAlchemy 2.1.
- **Example:** `select(docs).where(docs.c.title.like('a%', escape='\\'))` fails too, without this library: SQLAlchemy 2.0
  writes the escape as two backslashes, and DuckDB takes one character.
- **How it is known:** MEASURED 2026-12-25 with SQLAlchemy 2.0.45, DuckDB 2.0.1 and duckdb-engine 0.17.0; 2.1.10 answers it.
  CI's `duckdb` job runs 2.1.
- **Requirement:** PRD-F23.

### A number wider than DuckDB compares with the column is refused

- **What you see:** DuckDB compares two decimals in one type of at most 38 digits, with the more digits before the
  point of the two and the more after it, and fails the query when that needs more. The library answers such a number
  with `invalid_number`, naming the column's digits. A `Numeric` without a precision is DuckDB's `DECIMAL(18, 3)`.
- **Example:** on a `Numeric(20, 2)`, `=` `0.` followed by 21 ones is refused (18 + 21 digits); 20 ones are answered.
- **How it is known:** MEASURED 2026-12-15 on DuckDB 2.0.1 (`Casting value "12345678901234567.89" to type
  DECIMAL(38,38) failed`); pinned by SPEC-F25.17 in the `duckdb` job.
- **Requirement:** PRD-F25.

### duckdb-engine passes a `Decimal` through a float, both ways

- **What you see:** duckdb-engine leaves SQLAlchemy's `supports_native_decimal` off, so a `Numeric` value goes through
  a float when it is written and when it is read: 12345678901234567.89 written to a `DECIMAL(20, 2)` is stored as
  12345678901234567.68, and a row holding it comes back in `data` as 12345678901234568. The library sends its own
  search numbers as text cast to `DECIMAL`, so a search compares exactly either way. A key is another matter: two
  `Numeric` keys of more than 15 digits can come back as one number, and a full-text search or a search by meaning,
  which reads the rows by their keys, can then show the row of the other. Store such a key as `BigInteger`, or leave
  `asdecimal` on and use the setting below. For exact rows, set
  `engine.dialect.supports_native_decimal = True` right after `create_engine`, before the engine's first statement:
  set later, it changes nothing, as SQLAlchemy has cached the conversions (the tests set it on the dialect class).
  Reported upstream as [duckdb_engine#1411](https://github.com/Mause/duckdb_engine/issues/1411).
- **Example:** with the flag off, `=` `12345678901234567.89` finds the row holding it and not the one holding
  12345678901234567.90, and the row it finds shows `12345678901234568`.
- **How it is known:** MEASURED 2026-12-15 on DuckDB 2.0.1, duckdb-engine 0.17.0 and SQLAlchemy 2.1.9, both with the
  flag set before the first statement (exact) and after it (unchanged); READ in duckdb-engine's `Dialect`, which does
  not set the flag and maps `Numeric` to SQLAlchemy's plain `Numeric`. SPEC-F25.17's test pins the search and today's read in the `duckdb` job.
- **Requirement:** PRD-F25, PRD-R1.

### Reflection fails on SQLAlchemy 2.1

- **What you see:** a table loaded with `autoload_with=` fails under SQLAlchemy 2.1, as duckdb-engine's reflection
  queries `pg_catalog.pg_collation`, which DuckDB lacks. Declare the table's columns instead.
- **Example:** `Table('people', MetaData(), autoload_with=connection)` raises `ProgrammingError`.
- **How it is known:** MEASURED 2026-12-15 on duckdb-engine 0.17.0 with SQLAlchemy 2.1.9; the two reflecting tests are
  a strict xfail in the `duckdb` job.
- **Requirement:** PRD-A7.

### A search by meaning reads any list or array of FLOAT or DOUBLE, from DuckDB 1.1

- **What you see:** `vector_search` runs on a `FLOAT[n]`, `DOUBLE[n]`, `FLOAT[]` or `DOUBLE[]` column alike. The
  library casts the column and the bound query vector to `FLOAT[dimensions]` and computes the distance with DuckDB's
  `array_cosine_distance`, `array_distance` or `array_negative_inner_product` (the inner product negated, as pgvector's
  `<#>`). The cast of an array to its own type costs nothing measurable. The column's SQLAlchemy type does not matter,
  as the library never reads it. DuckDB 1.0 has no `array_cosine_distance` and no `array_negative_inner_product` and
  fails such a request with `Catalog Error: Scalar Function with name array_cosine_distance does not exist!`.
  A zero vector under cosine and a vector with a NaN element have a NaN distance, which DuckDB sorts after every
  number and before NULL; the library leaves those rows out, as it does a NULL vector.
- **Example:** `VectorSearch('embedding', 768)` over `embedding FLOAT[]` and over `embedding DOUBLE[768]` finds the
  same rows.
- **How it is known:** MEASURED 2026-12-21 on DuckDB 2.0.1 with duckdb-engine 0.17.0 and SQLAlchemy 2.1.10, and the
  functions on DuckDB 1.0.0 and 1.1.0 ([decision 034](decisions/034-search-by-meaning-on-duckdb.md)); pinned by
  `tests/test_sql_vector_duckdb.py`.
- **Requirement:** PRD-D25, PRD-F49.

### Before DuckDB 2.0 a zero vector ranks farthest under cosine

- **What you see:** on DuckDB 1.1 to 1.5, `array_cosine_distance` gives 2.0, not NaN, for a zero vector and for a
  vector with a NaN element. Under `distance='cosine'` such a row then ranks as the farthest row, with a distance of 2,
  where DuckDB 2.0 and the other databases leave it out. Under `'l2'` and `'inner_product'` it is NaN on every release.
  SQL cannot tell such a 2.0 from that of two opposite vectors without a norm per row, so the library leaves it to the
  release. Upgrade to DuckDB 2.0, or store no zero vector.
- **Example:** on DuckDB 1.5.6, `array_cosine_distance([0, 0, 0], [1, 0, 0])` is 2.0; on 2.0.0 it is NaN.
- **How it is known:** MEASURED 2026-12-21 on DuckDB 1.1.0, 1.1.3, 1.2.2, 1.3.2, 1.4.5, 1.5.6, 2.0.0 and 2.0.1
  ([decision 034](decisions/034-search-by-meaning-on-duckdb.md)). CI runs 2.0.1 only.
- **Requirement:** PRD-F49.

### A stored value that is no vector fails a search by meaning with DuckDB's own error

- **What you see:** a request whose filters keep a row whose vector is no vector of `dimensions` numbers FLOAT holds
  fails with DuckDB's own error, unwrapped, and a request whose filters leave the row out is answered.
  `check_vector_search` counts such values over the whole table and gives the condition that finds them
  (`len(embedding) <> dimensions OR list_count(TRY_CAST(embedding AS FLOAT[])) <> dimensions`).

  | Stored value | DuckDB's error |
  |---|---|
  | a NULL element | `Invalid Input Error: array_cosine_distance: left argument can not contain NULL values` |
  | a list of another length | `Conversion Error` of the cast to `FLOAT[dimensions]` |
  | a DOUBLE beyond FLOAT's range | `Conversion Error: Type DOUBLE with value 1e+308 can't be cast because the value is out of range for the destination type FLOAT` |

- **Example:** a `DOUBLE[]` row holding `[1, 0]` under `VectorSearch('embedding', 3)` fails every request that keeps it.
- **How it is known:** MEASURED 2026-12-21 on DuckDB 2.0.1; pinned by `tests/test_sql_vector_duckdb.py`.
- **Requirement:** PRD-F49, PRD-D25.

### DuckDB's full-text index ranks a query text, and follows no change to the table

- **What you see:** the `fts` extension's `match_bm25` runs in every statement a query text builds: the text half of a
  fusion, a text alone, and a child table's texts grouped to their parent. The app's `FullTextSearch` callable returns
  `(score.is_not(None), score)` with `score = func.fts_main_documents.match_bm25(documents.c.id, text)` after
  `PRAGMA create_fts_index('documents', 'id', 'title')`. No text raised (quotes, `&`, an empty or stop-word-only text, a
  line feed, `*`, an open parenthesis, 1,000 characters). The index is a copy taken when it is built: a row inserted
  later is not found until `PRAGMA create_fts_index(..., overwrite=1)` builds it again.
- **Example:** after an `INSERT` of a row holding `apple`, `match_bm25` for `apple` finds the older rows only.
- **How it is known:** MEASURED 2026-12-21 on DuckDB 2.0.1 with its `fts` extension, through `fetch_sync` for a text
  alone and over child texts, and in raw SQL for the other forms
  ([decision 034](decisions/034-search-by-meaning-on-duckdb.md)).
- **Requirement:** PRD-F50.

## Oracle

CI's `oracle` job runs `tests/test_sql.py`, `tests/test_sql_paging.py`, `tests/test_sql_ranked.py`, `tests/test_sql_whole_numbers.py`, `tests/test_sql_search.py`,
`tests/test_reference_properties.py` and `tests/test_sql_vector_oracle.py` on Oracle Database Free 23.26.4 through python-oracledb in its thin mode, sync and
async (`oracle+oracledb` and `oracle+oracledb_async`), on the locked SQLAlchemy and on the lowest supported, 2.0.31.
The measurements below are of that release with python-oracledb 26.2.0 and SQLAlchemy 2.1.9, MEASURED 2026-12-16
unless an entry says otherwise.

### An empty string is NULL

- **What you see:** Oracle stores `''` in a text column as NULL. A row written with `''` comes back with `None`, and
  "empty" (PRD-F26) is NULL alone: `null` finds those rows, and an option list has one empty entry for them. Where
  another database tells `''` from NULL, Oracle cannot.
- **Example:** a row written with `email = ''` shows `email: None` in `data`, and `= ''` is never true in Oracle's SQL,
  so the library writes "empty" as `IS NULL` there (`empty_condition` in
  `src/datatables_backend/_sqlalchemy/conditions.py`).
- **How it is known:** MEASURED in the `oracle` job: a row written with `''` reads back `None`, and
  `NOT (x IS NULL OR x = '')` dropped every row of an option list before the library wrote `IS NULL` alone. Pinned by SPEC-R7.1's and SPEC-F26.3's
  tests and the reference property there.
- **Requirement:** PRD-F26.

### A date and a number are searched by a fixed text, not by `CAST`

- **What you see:** Oracle's `CAST` to text follows the session's NLS settings and writes a date as `05-MAR-24`, a
  number below one without its zero (`.7`) and a `BINARY_DOUBLE` with an exponent (`1.7E+001`). The library writes
  each itself with `TO_CHAR`: a date as `YYYY-MM-DD`, a date-time as `YYYY-MM-DD HH24:MI:SS`, a number whole with its
  zero (`0.7`, `12.5`), so the search finds what the table shows. A `NUMBER(10, 2)` keeps no trailing zeros: 12.50 is
  `12.5`, as on SQLite. A `BINARY_DOUBLE` is rounded to 15 significant digits and a `BINARY_FLOAT` to 7 first, as
  Oracle has no shortest text of a binary float: a value that needs 16 or 17 digits, such as 0.1 + 0.2, which the
  table shows as 0.30000000000000004, is searched as `0.3`. A binary float a `NUMBER` cannot hold (a size above 1e125
  or below 1e-125), NaN and infinity keep Oracle's own text: 1e200 is `9.9999999999999997E+199`. Oracle's `FLOAT`,
  `REAL` and `DOUBLE PRECISION` are decimal numbers and are written whole.
- **Example:** a `BINARY_DOUBLE` holding 0.7 is found by `0.7`; its full text is `.69999999999999996`.
- **How it is known:** MEASURED (`CAST`, `TO_CHAR(x, 'TM9')` and the session's `NLS_DATE_FORMAT` of `DD-MON-RR`);
  pinned by `test_a_number_as_the_table_shows_it_finds_its_row` and the date searches of `tests/test_sql.py` in the
  `oracle` job.
- **Requirement:** PRD-F23.

### Under SQLAlchemy 2.0 a `Boolean` column is a number

- **What you see:** SQLAlchemy 2.0's Oracle dialect creates a `Boolean` column as a `SMALLINT`, which its reflection
  gives as an `INTEGER`: a reflected table's column is searched as a number (`1`, `0`) until it is declared
  `type='boolean'`, as a MySQL `TINYINT(1)` is. SQLAlchemy 2.1 creates Oracle 23's own `BOOLEAN`, reflected as a
  boolean. A column the app declares `Boolean` in its own table is boolean on both.
- **How it is known:** MEASURED 2026-12-22 on Oracle Database Free 23.26.4 with SQLAlchemy 2.0.31 and 2.1.10; pinned by
  `test_a_reflected_boolean_column_is_typed_by_what_the_database_reports` on both legs of the `oracle` job.
- **Requirement:** PRD-D8.

### `(a OR b) IS NULL` leaves out rows on Oracle

- **What you see:** where `a` is unknown and `b` false, the whole is unknown, but Oracle does not say so: of the row
  with `t` NULL and `o` 5, `WHERE (t = 2 OR o = 1) IS NULL` shows nothing. The library writes no such condition. In a
  limit or a condition of your own write `CASE WHEN (t = 2 OR o = 1) THEN 1 ELSE 0 END = 0`, which holds for false too.
- **How it is known:** MEASURED 2026-12-24 on Oracle AI Database 26ai Free 23.26.4, in plain SQL without the library.

### `a = NOT b AND c` is `a = NOT (b AND c)` on Oracle

- **What you see:** Oracle 23 takes all that an `AND` joins into a `NOT` that stands behind a comparison, so
  `visible = NOT hidden AND tenant = 1` shows rows of other tenants. SQLAlchemy 2.1 writes that for
  `and_(docs.c.visible == not_(docs.c.hidden), docs.c.tenant == 1)`; an `OR` behind it is taken in too. The library refuses
  it in a limit where it can see it.
- **What to do:** compare with `!=`, `docs.c.visible != docs.c.hidden`, or put the `NOT` in parentheses.
- **How it is known:** MEASURED 2026-12-25 on Oracle AI Database 26ai Free 23.26.4, with SQLAlchemy 2.1.10 alone too; `tests/test_limits_sql.py`
  holds it in CI's `oracle` job.
- **Requirement:** PRD-F31.

### A number an Oracle `NUMBER` cannot hold is refused

- **What you see:** a `NUMBER`, which Oracle's `FLOAT` is too, holds no size of 1e126 or more, none nearer to zero than
  1e-130 but zero, and 40 significant digits. python-oracledb refuses to bind such a number (`DPY-4003`), a float too,
  so the library answers it with `invalid_number` on any number column but a `BINARY_DOUBLE` or `BINARY_FLOAT`, which
  takes any number a request may carry. An untyped expression and a type of the app's own over an integer, whose
  bounds go as floats, are bounded alike.
- **Example:** on a `Numeric(32, 2)` column `=` 41 ones is refused, and 40 ones are answered; on a `FLOAT` column `=`
  `1e126` and `=` `1e-131` are refused.
- **How it is known:** MEASURED by binding each bound through python-oracledb; pinned by SPEC-F25.18 in the `oracle`
  job.
- **Requirement:** PRD-F25.

### An `INTEGER` column is bounded as 32 bits, though Oracle's holds 38 digits

- **What you see:** Oracle has no binary integer: its `INTEGER` and `SMALLINT` are a `NUMBER(38)`, which its
  reflection gives SQLAlchemy's generic `INTEGER`. The library bounds a number by the declared SQLAlchemy type, alike
  on every database but SQLite (PRD-F25), so `= 3000000000` on such a column is `invalid_number` although a row may hold it.
- **What to do:** declare the column `BigInteger` (64 bits) or `Numeric(38, 0)` in the table the app gives the
  library.
- **How it is known:** READ in SQLAlchemy's Oracle reflection (`NUMBER` with no precision and scale 0 is `INTEGER`)
  and in `integer_range`; not run on a server.
- **Requirement:** PRD-F25.

### A key column of a bare `NUMBER` takes no ranked list

- **What you see:** a `NUMBER` declared with no precision and no scale holds fractions, and its reflection gives
  SQLAlchemy's `NUMBER` with no scale, so a ranked list for a table keyed by it raises `TypeError` before any query:
  a key column stores whole numbers, text or UUIDs (PRD-F48). An `INTEGER` key takes 32-bit keys only, as the entry
  above says.
- **What to do:** declare the key column `Integer`, `BigInteger` or `Numeric(p, 0)` in the table the app gives the
  library; the database's column stays as it is.
- **How it is known:** READ in SQLAlchemy's Oracle reflection (`NUMBER` with no precision and no scale is `NUMBER`);
  the refusal is pinned by the walk of `tests/test_sql_ranked.py`, which refuses a bare `Numeric` on every database.
- **Requirement:** PRD-F48.

### A `BLOB` column takes no exact match and no order

- **What you see:** Oracle neither compares a `BLOB` with `=` nor sorts by one, so an exact match on a `LargeBinary`
  column and a click on its header fail the query and raise (`ORA-22848`, `ORA-22849`). Other databases compare a
  binary column with the UTF-8 bytes of the value (PRD-F9).
- **What to do:** declare such a column `searchable=False, orderable=False`.
- **How it is known:** RUN 2026-12-27 on Oracle 23, where a search over the column's text is answered; an older one may
  refuse that too (`ORA-00932`, not run).
- **Requirement:** PRD-F9.

### A long text (`CLOB`) takes no exact match, no order and no list

- **What you see:** SQLAlchemy creates a `Text` or `UnicodeText` column as a `CLOB`, which Oracle neither compares with
  `=` nor sorts nor groups by. So `=`, `!=`, a list, a pane, `options=True` and a click on the header fail the query and
  raise (`ORA-22848`, `ORA-22849`). The search box, `contains`, `starts`, `ends`, their opposites and "empty" work.
- **What to do:** store a text of up to 4,000 bytes in a `String(n)` column. For a longer one declare
  `orderable=False`, give it no `options=True`, and offer only the search box and `contains`; or declare an expression
  over it, which can do all of it on its first 1,000 characters (an emoji counts as two):

  ```python
  start = func.dbms_lob.substr(docs.c.body, 1000, type_=String)
  rows = select(docs.c.id, start.label('body')).subquery()
  table = SQLTable(rows, [Column('id'), Column('body', options=True)])
  ```

- **How it is known:** RUN 2026-12-27 on Oracle 23.
- **Requirement:** PRD-F9.

### An aware value is written without its offset

- **What you see:** python-oracledb writes an aware datetime's wall time and drops its offset, without converting it.
  SQLAlchemy creates a `DateTime(timezone=True)` column as a `DATE` on Oracle, which stores no offset, so 23:30 at
  +02:00 is stored as 23:30 and the app must write UTC, as on SQLite and a MySQL `DATETIME`. A column of Oracle's
  `TIMESTAMP WITH TIME ZONE` (SQLAlchemy's `oracle.TIMESTAMP(timezone=True)`) stores an offset, but the one Oracle
  gives the written wall time is the session's: 23:59 UTC written from a session at -10:00 is stored as 23:59 -10:00.
  Such a column is matched by its UTC day (`SYS_EXTRACT_UTC`), as on PostgreSQL, so the app writes UTC under a UTC
  session (`ALTER SESSION SET time_zone = '+00:00'`; python-oracledb refuses the name `'UTC'`, `DPY-3022`), or writes the offset in SQL (`FROM_TZ`). The library's own day bounds are given UTC with `FROM_TZ`, so a
  filter compares the instant the column stores. Rows come back as naive datetimes.
- **Example:** `Column('seen', DateTime(timezone=True).with_variant(oracle.TIMESTAMP(timezone=True), 'oracle'))`
  keeps an offset on Oracle and the generic type elsewhere; the tests write their UTC times and then set the offset
  with `FROM_TZ(CAST(seen AS TIMESTAMP), '+00:00')` (`tests/conftest.py`, `zones_back_on_oracle`).
- **How it is known:** MEASURED (`user_tab_columns` lists the generic column as `DATE`; the values above read back
  through `TO_CHAR(..., 'TZH:TZM')`); the UTC-day tests run on the zoned column in the `oracle` job, among them
  SPEC-F42.2's test, with a value stored at -05:00.
- **Requirement:** PRD-F21, PRD-F42.

### A search by meaning reads a dense `VECTOR` of FLOAT32 values, with the query vector bound natively

- **What you see:** `vector_search` runs on a `VECTOR(n, FLOAT32)` column, and on a flexible one (`VECTOR(*, *)`,
  `VECTOR(n, *)`, `VECTOR(*, FLOAT32)`) that holds FLOAT32 vectors of `n` dimensions. The distance is Oracle's
  `VECTOR_DISTANCE` under `COSINE`, `EUCLIDEAN` or `DOT`; Oracle's `DOT` is the inner product negated, as pgvector's
  `<#>`. The query vector is bound as one `array('f')`, which python-oracledb sends as a VECTOR, through a type that
  passes it on untouched, so the column's SQLAlchemy type is never read: a `LargeBinary`, the `NullType` SQLAlchemy
  2.0 reflects a VECTOR as, and 2.1's `oracle.VECTOR` answer alike. A vector's text bound as a `VARCHAR2` or a `CLOB`
  would fail above 32,767 bytes with `ORA-01460`, which a vector of 3,072 dimensions passes as JSON (63,329 bytes). A
  zero vector under cosine has a NaN distance, which Oracle sorts after every number and before NULL; the library
  leaves those rows out, as it does a NULL vector. A stored value of another format or length, or a sparse column, fails
  every request whose filters keep its row with Oracle's own error, unwrapped, which `check_vector_search` reports
  (reading the column's type in `ALL_TAB_COLUMNS`, and counting a flexible column's values with
  `VECTOR_DIMENSION_COUNT(embedding) <> n OR VECTOR_DIMENSION_FORMAT(embedding) <> 'FLOAT32'`):

  | Stored value | Oracle's error |
  |---|---|
  | a FLOAT64 or INT8 vector | `ORA-51812: The vector SQL function VECTOR_DISTANCE() requires all input vectors to have the same dimension format` |
  | a vector of another length | `ORA-51808: VECTOR_DISTANCE() or COSINE_DISTANCE() requires all vectors to have the same dimension count` |
  | a sparse vector | `ORA-51834: Distance computation between sparse and dense vector is not supported.` |

  SQLAlchemy's cx_Oracle dialect is refused with `SchemaError` naming python-oracledb, before any statement: the draw
  needs the native bind.
- **Example:** `VectorSearch('embedding', 3072)` over `embedding VECTOR(3072, FLOAT32)` answers through `fetch` and
  `fetch_sync`, with the column declared `LargeBinary`, `NullType` or reflected.
- **How it is known:** MEASURED 2026-12-21 (the 32,767-byte bound of a text bind, through SQLAlchemy 2.0.31 and
  2.1.10, sync and async; [decision 035](decisions/035-search-by-meaning-on-oracle.md)) and 2026-12-22 (the errors, by
  hand); pinned by `tests/test_sql_vector_oracle.py`, in thin mode, the only mode CI runs. That cx_Oracle binds no
  VECTOR is INFERRED from its last release, 8.3, which came before Oracle's VECTOR type.
- **Requirement:** PRD-D25, PRD-F49.

### Every statement ordered by a distance asks for `FETCH EXACT`, as a plain `FETCH FIRST` takes a vector index

- **What you see:** Oracle serves `ORDER BY VECTOR_DISTANCE(...) FETCH FIRST n ROWS ONLY` from an HNSW or IVF index on
  the column, approximate, though the query asks for no approximation: at 20,000 rows of 768 dimensions under an HNSW
  index, it found 72 of the exact 100 nearest. The library's draws, its own column's and the child vectors', end in
  `FETCH EXACT FIRST n ROWS ONLY`, which no index serves, so every answer is exact with any index on the column while
  `max_exact_rows` is unset. The draw orders the distances of a subquery: Oracle's SQLAlchemy dialect writes a
  labelled distance again in an `ORDER BY` of the same query, and Oracle computes it twice, 500 ms against 340 ms at
  200,000 rows of 768 dimensions. A query whose metric differs from the index's (an index under `COSINE`, a query under
  `EUCLIDEAN` or `DOT`) runs a full scan, exact, even under `FETCH APPROX`. The draw reads every row the filters
  leave: 935 ms warm at 1,000,000 rows of 768 dimensions, 26 ms under a filter that keeps 1 row in 50 through an index
  on its column.
- **With `max_exact_rows` set:** above it the library asks for `FETCH APPROX`: for the `top_k` rows of a request without
  a filter, and, where the catalogue shows a valid, visible HNSW index on the column, for the 1,000 rows a filter is then
  applied to. An answer of fewer than `top_k` rows is drawn again with `FETCH EXACT`. Oracle raises nothing when it
  cannot take an index: with one of another distance, and after a restart, when an HNSW index was not loaded again
  within 5 minutes though `ALL_INDEXES` showed it `VALID`, the statement measures every row of the table. The rows are
  then right. A request without a filter costs what an exact one does; a filtered one pays for the whole table before its
  filter applies: about 0.5 s at 140,000 rows, where the exact draw of 10,000 matching rows takes about 40 ms. With an
  index that serves, the 1,000 rows cost 36 to 45 ms.
- **What to do:** for the index, set `max_exact_rows` and create it for the declared distance (`CREATE VECTOR INDEX
  documents_hnsw ON documents (embedding) ORGANIZATION INMEMORY NEIGHBOR GRAPH DISTANCE COSINE`; `EUCLIDEAN` for `'l2'`,
  `DOT` for `'inner_product'`), with a `vector_memory_size` that holds it. `check_vector_search` warns where
  `ALL_INDEXES` shows no valid, visible HNSW index on the column; it does not read the distance, nor whether the index is
  loaded: the plan of a draw shows `VECTOR INDEX HNSW SCAN` when Oracle takes it. An IVF index is not recommended: it
  answers the requests without a filter alone, with 0.968 of the true nearest on the mean and 0.92 at worst
  ([decision 036](decisions/036-indexes-on-oracle-mariadb-and-sql-server.md)).
- **Example:** with `max_exact_rows` unset and `CREATE VECTOR INDEX ... ORGANIZATION INMEMORY NEIGHBOR GRAPH DISTANCE COSINE` on the column, the
  top 100 of a request are the exact top 100.
- **How it is known:** MEASURED 2026-12-21 on Oracle Database Free 23.26.4 in a container with 2 CPUs, its data files
  on tmpfs (the plans, the recall and the times; decisions [035](decisions/035-search-by-meaning-on-oracle.md) and
  [036](decisions/036-indexes-on-oracle-mariadb-and-sql-server.md)), and 2026-12-22 (the repeated distance, and all of
  `max_exact_rows`: [decision 041](decisions/041-the-vector-index-on-oracle.md)); pinned by
  `test_every_distance_ordered_statement_is_exact_with_an_approximate_index_on_the_column`, under an HNSW and an IVF
  index, and by the tests of an explicit `max_exact_rows` beside it (`tests/test_sql_vector_oracle.py`).
- **Requirement:** PRD-C21.

### The page binds its keys in a list padded to the next power of two

- **What you see:** Oracle takes no array of keys in one bind, so the page reads a draw's keys through an `IN` list of
  bound keys, one each. A list as long as the draw is a new statement for each number of keys, which Oracle parses
  again; the library pads the list to the next power of two, at most 1,000 (Oracle's most in one list), with the last
  key repeated, which matches its row once, so eleven lengths serve every draw. The row fields' statement (#602), the
  panes' counts under a query vector, and a query text alone, which 2.4.0 bound unpadded, bind their keys alike.
- **Example:** a draw of 100 keys binds 128: the 100 and the 100th 28 more times.
- **How it is known:** MEASURED 2026-12-21 on Oracle Database Free 23.26.4: 1,000 statements of 1 to 1,000 keys each
  were hard-parsed about 1,050 times unpadded, in 8.4 to 9.1 s, and padded 19 times the first time and never again,
  in 4.8 to 4.9 s, leaving 11 cursors ([decision 035](decisions/035-search-by-meaning-on-oracle.md)); pinned by
  `test_the_page_binds_the_drawn_keys_in_a_list_padded_to_the_next_power_of_two_by_the_last_key` and
  `test_a_query_text_alone_binds_its_kept_keys_in_a_list_padded_to_the_next_power_of_two`.
- **Requirement:** PRD-F49.

### A search by meaning needs Oracle Database 23.4 or later

- **What you see:** Oracle's `VECTOR` type and `VECTOR_DISTANCE` came with release 23.4 (Oracle Database 23ai). On an
  older release no `VECTOR` column can be created (`ORA-00902: invalid datatype`), so there is nothing to search.
- **How it is known:** READ in Oracle's documentation of the `VECTOR` type; not run on an older release. CI runs
  23.26.4.
- **Requirement:** PRD-D25.

### Oracle Text ranks a query text by `CONTAINS` and `SCORE`, given each word in braces

- **What you see:** with a query text ranked by Oracle Text (PRD-F50), `CONTAINS` and `SCORE` run in every statement
  the library builds: the text half of a fusion, a text alone, and a child table's texts grouped to their row. A
  `CONTAINS` given the user's text as it is reads it as Oracle Text's own query syntax, where punctuation and words such
  as `near` and `within` are operators, and fails the request with `DRG-50901` (a syntax error) on much of what a user
  types.
- **What to do:** put each word in braces, which makes everything in it plain text, and join the words with `,`
  (`ACCUM`), which ranks a row by how many of them it holds, then by how often. `SCORE`'s label has to be the same
  literal number in both calls (`literal_column('1')`; bound, it raises `ORA-29909`), which no other `CONTAINS` of the
  request may use (`ORA-29907`), one in a `base_filter` or a `scope` included.

```python
from string import punctuation

from sqlalchemy import String, distinct, func, literal, literal_column, select, text as sql

from datatables_backend import FullTextSearch
from datatables_backend.sqlalchemy import Column, SQLTable

# CREATE INDEX documents_title ON documents (title) INDEXTYPE IS CTXSYS.CONTEXT PARAMETERS ('SYNC (ON COMMIT)')


def by_words(text):
    # any of the words, each once, from the first 255 characters: `Kiwi, kiwi fig` is `{FIG},{KIWI}`
    # BINARY keeps out the session's own sort (NLS_SORT), under which a space can equal any punctuation character
    spaced = func.trim(func.regexp_replace(text, '[[:space:]\u00a0]+', ' ').collate('BINARY'))
    first = func.json_array(func.substr(spaced, 1, 255)).collate('BINARY')
    typed = select(func.replace(first, ' ', '","').label('words')).subquery('typed')
    split = sql("json_table(typed.words, '$[*]' COLUMNS (word PATH '$'))")
    word = func.rtrim(func.ltrim(func.upper(literal_column('word').collate('BINARY')), punctuation), punctuation)
    listed = func.listagg(distinct(func.replace(word, '}', '}}')), literal_column("'},{'"))
    braced = literal('{', String()) + func.coalesce(listed, '!', type_=String()) + literal('}', String())
    words = select(braced).select_from(typed, split).scalar_subquery()
    label = literal_column('1')
    return func.contains(documents_table.c.title, words, label) > 0, func.score(label)


documents = SQLTable(documents_table, [Column('id'), Column('title')], full_text_search=FullTextSearch(by_words))
```

- **Each word once:** `ACCUM` counts a repeated word as another word matched, so `kiwi kiwi kiwi fig` would rank a row
  that holds `kiwi` alone above one that holds `fig` alone. The recipe splits the text in SQL (`JSON_TABLE`) and keeps
  each word once (`LISTAGG(DISTINCT ...)`), whatever its case and the ASCII punctuation around it. An index whose lexer
  tells case apart (`MIXED_CASE`) needs the recipe without `func.upper`. A text with no word left becomes `{!}`, which
  finds nothing, as an empty pair of braces raises `DRG-50901`.
- **The first 255 characters** of the text, once its spaces are single, are searched, as in the other recipes; the
  vector still reads the whole text. The cut can split the last word, which then matches nothing.
- **A session that compares linguistically** (`NLS_COMP=LINGUISTIC` with an `NLS_SORT` such as `GENERIC_M_CI`) gets the
  same answers. Those sorts ignore punctuation, so without `.collate('BINARY')` a `REPLACE` of the space replaced the
  brackets and quotes of the JSON too, and every text found nothing, with no error.
- **What it does not find:** words joined by punctuation without a space are one phrase, so `kiwi,fig` finds
  `kiwi fig` and not `fig kiwi`, while `kiwi, fig` finds either word. A text of stopwords alone (`the and of`) finds
  nothing, as the default index leaves them out. The default lexer does not segment Chinese: a run of characters
  between spaces or punctuation is one word, so `中文` does not find `中文测试`. A word finds its own form only:
  `kiwis` does not find `kiwi`.
- **When a row is found:** an index created with `SYNC (ON COMMIT)` finds a row once its insert is committed. Any other
  answers from its last sync: an index created without `PARAMETERS`, which Oracle syncs by itself in the background,
  found a new row about 2 s after its commit.
- **What it costs:** Oracle Text scores every row a word matches before the best `top_k` are kept. Whole requests, warm
  medians, on short texts (9 or 10 words), the fusion beside a 3-dimensional vector (a longer one adds
  [its own cost](decisions/035-search-by-meaning-on-oracle.md)):

  | Text (rows it matches) | Alone, 100,000 rows | Fused, 100,000 rows | Alone, 1,000,000 rows | Fused, 1,000,000 rows |
  |---|---|---|---|---|
  | a word in 100 rows | 3 to 4 ms | 13 ms | 11 to 13 ms | 95 to 111 ms |
  | a word in 25% of the rows | 12 ms | 21 to 22 ms | 103 to 115 ms | 184 to 201 ms |
  | a sentence of 20 words (28%) | 13 ms | 22 ms | 110 to 123 ms | 196 to 211 ms |

  Keeping each word once added at most 0.3 ms to a text, 1,000 characters included.
- **How it is known:** MEASURED 2026-12-22 on Oracle Database Free 23.26.4 (`gvenzl/oracle-free:23.26.4-faststart`; its
  slim image has no Oracle Text) with python-oracledb 26.2.0 and SQLAlchemy 2.0.31 and 2.1.10. The recipe is pinned as
  printed by the `oracle_text` tests of `tests/test_sql_vector_oracle.py`, on both legs of the `oracle` job: the order,
  the repeated word, the phrase, the stopwords, the no-break space, four linguistic sorts, and that no text of their
  list raises (every ASCII punctuation character, every reserved word, texts of 1,000 characters). By hand: the two
  errors of the label, the Chinese text and `kiwis`, the `MIXED_CASE` lexer, the sync times (6 inserts) and the costs
  (a container with 4 CPUs on a machine it shared; the range of the medians of 2 runs at 100,000 rows and 3 at
  1,000,000, 21 requests each).
- **Requirement:** PRD-F50.

### `GRAPH_TABLE` is written as SQL text and needs Oracle Database 23ai

- **What you see:** a select from `GRAPH_TABLE (... MATCH ... COLUMNS ...)` is served as any subquery
  ([the recipe](usage.md#on-oracle)), a path of several edges (`-[k IS knows]->{1,3}`) with `DISTINCT` too. SQLAlchemy has
  no construct for the clause, so it stands in `text()`, whole or as the `FROM` of a `select()`. The user needs the
  privilege `CREATE PROPERTY GRAPH` to create the graph.
- **A bound value in the pattern** works (`WHERE p.id = :first_id`), but not under a name Oracle reserves: SQLAlchemy
  quotes `:start`, and Oracle refuses the statement (`ORA-01745`).
- **How it is known:** MEASURED 2026-12-23 on Oracle Database Free 23.26.4 with SQLAlchemy 2.0.31 and 2.1.10. The recipe
  is pinned by the tests on `dtb_test_graph_people` in `tests/test_sql_vector_oracle.py`, on both legs of CI's `oracle` job. Documented,
  not run: SQL property graphs came with 23ai
  (https://docs.oracle.com/en/database/oracle/property-graph/24.1/spgdg/graph-developers-guide-property-graph.pdf), so an
  older release has none; the privilege
  (https://docs.oracle.com/en/database/oracle/oracle-database/23/sqlrf/create-property-graph.html).
- **Requirement:** PRD-A7, PRD-D11.

## Every SQL database

### A list of pairs as a limit fails beside pane counts on an old SQLAlchemy 2.0

- **What you see:** with `base_filter` or `scope` a `tuple_(a, b).in_([(1, 1), (2, 0)])`, a request with SearchPanes'
  `cascade` or `viewTotal` raises SQLAlchemy's `StatementError`: a statement that holds such a list twice fails there,
  also without this library. No row is shown. Update SQLAlchemy, or write
  `or_(and_(a == 1, b == 1), and_(a == 2, b == 0))`.
- **How it is known:** MEASURED 2026-12-25 on SQLite: 2.0.45 fails, 2.0.59 and 2.1.10 answer.
- **Requirement:** PRD-F31.

### What a database folds beyond ASCII letters and accents

- **What you see:** the library asks the database to ignore case and adds no folding or collation of its own, so what
  `äpfel` and `apfel` find in a column holding `Äpfel` is the engine's. The same letter in its own other case
  (`ÄPFEL`) is found everywhere. The rule is in [Types and matching](rules.md#types-and-matching).

  | Engine | `äpfel` finds `Äpfel` | `apfel` finds `Äpfel` |
  |---|---|---|
  | SQLite | no: ASCII letters only | no |
  | PostgreSQL | yes in a UTF-8 locale; in a `C` or `POSIX` locale: READ, not run | no |
  | MySQL 8.4 | yes | yes under `utf8mb4_0900_ai_ci` |
  | SQL Server 2022 | yes | no under `Latin1_General_CI_AS` |
  | MariaDB 12.3 | yes | yes under `utf8mb4_uca1400_ai_ci` |
  | any other collation of MySQL, MariaDB or SQL Server | unknown | unknown |

  Whether the dotted and the dotless i match is unknown on every engine: no test reads it.
- **Example:** a MySQL column under `utf8mb4_0900_ai_ci` holding `Äpfel` is found by the global search `apfel`; the
  same column on PostgreSQL, SQLite or SQL Server is not.
- **How it is known:** the second column is pinned by `tests/test_sql.py`
  (`test_the_global_search_finds_a_capital_beyond_ascii_by_its_own_case_and_a_small_one_where_the_database_folds`)
  and the third by `test_the_library_folds_no_accent_the_collation_does_not`, which CI's `tests` (SQLite),
  `postgresql`, `mysql`, `mariadb` and `sqlserver` jobs run. The tests declare the collation of the MySQL, MariaDB
  and SQL Server column as the table says and keep the default of SQLite and PostgreSQL (the image's `en_US.utf8`);
  the `C` locale is read in the helper `folds_letters_beyond_ascii` and is not run.
- **Requirement:** PRD-F9, PRD-F10.

### An exact match on a column with a type of its own, or on an untyped expression, is not folded

- **What you see:** the library folds an exact match only on a column whose SQL type is a string type or an `Enum`, or
  one that holds no text (a number, a boolean, a date, a time, a PostgreSQL `INTERVAL`) declared `string`, which is
  compared as its text. A `TypeDecorator` and an expression declared without a type are compared as sent, as the
  database compares them, and a `Uuid` as the UUID its value reads as. The rule, and how to give an expression a
  string type, are in [Types and matching](rules.md#types-and-matching).
- **Example:** `upper(kind)` over a column with a case-sensitive collation, declared without a type: `=` `rEd` finds no
  row holding `RED`; given `String`, it finds them.
- **How it is known:** pinned by `tests/test_sql.py`
  (`test_an_exact_match_on_an_expression_ignores_case_once_it_has_a_string_type` and
  `test_a_column_with_a_type_of_its_own_is_compared_as_its_type_compares`), which every SQL job of CI runs. The
  tests declare a case-sensitive collation on each engine.
- **Requirement:** PRD-F9.

### One stored value that its type cannot read fails the page

- **What you see:** a page whose rows hold a value that the column's SQLAlchemy type cannot read raises Python's error, and
  so does every request that reads the row, also with SQLAlchemy alone. An `Enum` raises `LookupError` for a name its class
  does not have, one that was renamed or that a newer version of the app wrote; an option list shows that name, and picking
  it fails too. On SQLite, which takes any text for any type, `''` or `3/5/2024` in a `Date`, `DateTime`, `Numeric`, `Uuid` or
  `JSON` column raises, as a CSV import leaves it. `DjangoTable` shows an empty cell for a date of `''`.
- **What to do:** correct the value, or give the table a source that reads it:

  ```python
  rows = select(
      docs.c.id,
      type_coerce(docs.c.state, String).label('state'),  # an Enum, each name as it is stored
      func.nullif(docs.c.day, '', type_=Date).label('day'),  # an empty text as no day
  ).subquery()
  ```

- **How it is known:** RUN 2027-01-01 on SQLite, and for the `Enum` on DuckDB. On other databases it is INFERRED.
- **Requirement:** PRD-A11.

### A number's search text is the database's own spelling of it

- **What you see:** the table shows a float in its shortest form, and a search for that finds the row on a double
  precision, a single precision and a decimal column on every engine, but for a float of 16 or 17 digits on SQLite: of
  computed ones, as an average or a percentage, the search box misses one in six to one in three by all their digits.
  Search for the first digits, or use `=`, which finds each. The other spellings are each engine's own:
  `17.0` for a whole float on SQLite and DuckDB only, an exponent as `1.0e+20`, `1e+20`, `1e20` or `1E+20`, `0.0000001` for
  1e-7 on MySQL, and a decimal's trailing zeros (`12.50`), which SQLite drops. A search for `17.0` finds the float
  17.0 on SQLite and a decimal 17.00 elsewhere. MySQL and MariaDB show a single precision `FLOAT` with six digits
  (see its entry). Oracle's spelling is the library's own, as its `CAST` follows the session (see its entry). The
  rule is in [Types and matching](rules.md#types-and-matching).
- **Example:** a `Numeric(10, 2)` column holding 12.50: the search `12.50` finds it on PostgreSQL, MySQL and SQL
  Server and not on SQLite or Oracle, which write `12.5`; the search `12.5` finds it on all five.
- **How it is known:** MEASURED 2026-11-23 on SQLite 3.53.1, PostgreSQL 18.7 and MySQL 8.4.13, and 2026-11-24 on
  SQL Server 2022 (`docs/decisions/006-number-search-text.md`); the double, the single precision and the decimal case
  are pinned by `tests/test_sql.py` (`test_a_number_as_the_table_shows_it_finds_its_row`), which every SQL job of CI
  runs.
- **Requirement:** PRD-F23.

### A UUID is searched as the table shows it, however it is stored

- **What you see:** SQLite, MySQL and Oracle have no UUID type, so SQLAlchemy and Django store 32 hexadecimal digits there, as
  SQLAlchemy does on every database for `Uuid(native_uuid=False)`; MariaDB has a type from 10.7 on, which not every version of either uses. A search reads the column as the UUID's text, with its
  hyphens and in any case, on every database: `1234-5678` finds the row, and `12345678` finds it only where no hyphen
  parts those digits. A UUID without its hyphens finds none; SearchBuilder's `=` takes it in any spelling. Where the
  digits are stored the search puts the hyphens in, so it reads every row, as a search with a wildcard on both sides
  does anyway.
- **One exception, for a UUID stored in mixed letters:** `Uuid(as_uuid=False)` stores the digits in the letters the app
  wrote, where the database has no UUID type, and the table shows small letters. An exact match looks for the digits in
  small letters and in capitals. Where one UUID mixes both, as `F81d4fae-...` does, and the database tells them apart,
  `=` and a list of values do not find the row, and `!=` still shows it. The search box and `contains` find it. In a
  type of your own (a `TypeDecorator`) over such a `Uuid`, capitals are missed too, since its value is compared as sent.
- **What to do then:** store small letters, as `str(uuid.UUID(text))` writes them, and change the rows that are there
  once, with `UPDATE ... SET ref = lower(ref)`. The library does not compare `lower(ref)` itself: a plain index on the
  column would then no longer serve the match, in any app.
- **How it is known:** pinned by `tests/test_sql.py`
  (`test_a_text_search_of_a_uuid_column_reads_the_uuid_as_the_table_shows_it` and
  `test_a_text_search_reads_a_uuid_declared_as_digits_with_its_hyphens`), which every SQL job of CI runs, and for a
  `UUIDField` by `tests/test_django.py`; the exception by `tests/test_sql_search.py`
  (`test_a_uuid_stored_in_mixed_letters_is_found_by_contains`).
- **Requirement:** PRD-F23.

### `= 1e-400` finds a row holding zero on MySQL and MariaDB

This is a limit of the databases, not of the library: the library sends the number exactly.

- **What you see:** a number with more digits after the decimal point than a MySQL or MariaDB `DECIMAL` holds (30) is
  compared as a floating-point number there (INFERRED), so a number such as `1e-400` equals zero and `=` finds a row
  holding 0.00 on a `Numeric` column. PostgreSQL answers exactly (no row), and SQL Server
  refuses the number (more than 38 digits). On SQLite and on a `Float` column the number is a float, which is zero there
  too; on OpenSearch the library sends `0` for it (PRD-F25; the body is pinned by
  `test_a_number_whose_double_is_zero_sends_the_body_of_zero`, and the server's answer to it is INFERRED).
- **Example:** a `Numeric(20, 2)` column holding 0.00: `= 1e-400` finds it on MySQL 8.4 and MariaDB 12.3.
- **How it is known:** `= 1e-400` was MEASURED, on 2026-11-24 on MySQL 8.4.13 (PyMySQL and mysqlclient) and MariaDB
  12.3.3 (`docs/decisions/010-decimal-numbers.md`); the rule is INFERRED from MySQL's manual, which gives a `DECIMAL` at most 30 digits after the point
  (<https://dev.mysql.com/doc/refman/8.4/en/numeric-type-syntax.html>, fetched 2026-11-24).
- **Requirement:** PRD-F25.

### MariaDB reads a standard deviation or a variance as missing where it is not

This is a fault of the database, with plain SQL too.

- **What you see:** on a source that groups a join and shows `STDDEV`, `STDDEV_SAMP` or `VARIANCE` of the joined rows (a
  `DjangoTable` with an annotation of `StdDev` or `Variance`), a filter for empty or not empty finds wrong rows: MariaDB
  answers `IS NULL` for the bare function wrongly. The cells are right, and so are averages, sums, the least and the
  greatest.
- **What to do:** add 0 to the function in your source (`STDDEV(l.q) + 0`), for which MariaDB counts rightly.
- **Example:** 400 orders, of which 165 have no line: `SELECT count(*) FROM (... STDDEV_POP(l.q) s ... GROUP BY o.id) t
  WHERE s IS NULL` gives 0 on MariaDB 12.3.3 and `HAVING STDDEV_POP(l.q) IS NULL` all 400; with `+ 0` it is 165.
- **How it is known:** MEASURED 2026-12-27 with PyMySQL alone. MySQL 8.4 was right in a run through Django.
- **Requirement:** PRD-F26.

### An interval is searched by each engine's own text of it

- **What you see:** an interval column (SQLAlchemy's `Interval`, PostgreSQL's `INTERVAL`) is a string (PRD-D8), and a
  search matches the text the database casts it to. The cell shows another one, `P1DT2H`, which no search finds.
  PostgreSQL and DuckDB store an interval and write it as `1 day 02:00:00`;
  the other databases have no interval type, so SQLAlchemy stores the date-time that far after 1970-01-01, and its
  text is matched: `1970` finds every row there. An exact match (`=`, `!=`, a list entry, a pane selection) compares
  the same text, so on PostgreSQL `1 day` finds the rows of one day, and a text that is no interval none.
  Declare the column `searchable=False` if a
  search on it would mislead, or declare an expression that yields a number from it, such as its seconds, as `number`.
- **Example:** an `Interval` column holding 1 day 2 hours is matched as `1970-01-02 02:00:00.000000` on SQLite, so
  the global search `1970` finds it, and as `1 day 02:00:00` on PostgreSQL, where it does not.
- **How it is known:** RUN 2026-11-30 on SQLite 3.53.1 (`1970` finds every row); that every database answers a global
  search and `contains` without failing is pinned by `tests/test_sql.py`
  (`test_an_interval_column_declared_a_string_or_a_boolean_or_undeclared_answers_as_a_string`), which every SQL job of
  CI runs. The exact matches on PostgreSQL are RUN 2026-12-26, through psycopg and asyncpg. The texts on MySQL and SQL
  Server are INFERRED.
- **Requirement:** PRD-D8, PRD-D22.

### A number on a type of your own over a `Numeric` may be rounded on its way

- **What you see:** on a column whose SQLAlchemy type is a `TypeDecorator` over a `Numeric`, a filter's number goes
  through your type and, through asyncpg, to the places of the column, as SQLAlchemy sends it. So on two places
  `= 1.255` finds 1.26 and `> 1.255` misses it, with asyncpg or with a type that rounds. A number of no more places than
  the column holds is right, and so is every number on a plain `Numeric` column.
- **What to do:** nothing where users write amounts as the table shows them. Else build the table on a source that reads
  the column as a plain one; its cells are then the stored decimals, without your type:

  ```python
  price = type_coerce(items.c.price, Numeric(12, 2)).label('price')
  rows = select(items.c.id, price).subquery()
  table = SQLTable(rows, [Column('id'), Column('price')])
  ```

- **How it is known:** `tests/test_types_of_the_app.py` runs this source on every database
  (`test_a_decimal_read_as_a_plain_one_is_compared_with_every_place`). The rounding is RUN 2026-12-27 on PostgreSQL 18
  through asyncpg.
- **Requirement:** PRD-F25.

### An `Enum` is shown and found by its value, and sorted by its name

- **What you see:** SQLAlchemy's `Enum` over a class stores the names of the members unless you give it `values_callable`, and a
  cell shows their values. The lists and the filters of the library use the values too; a text that no value matches is
  compared with the names. **The order of the rows is the database's,** by the stored name, or for a native enum of PostgreSQL
  or MySQL by the order in which the type names its labels. The option lists are ordered by the value.
- **What to do:** for rows in the order of the values store the values:
  `Enum(Color, values_callable=lambda kind: [member.value for member in kind])`, or declare the column `orderable=False`.
- **Letters and accents:** the library compares the shown values itself, without regard to case, but not as a collation
  does: `= zuruck` does not find `zurück`, also on MySQL, whose own comparison does.
- **The names stay in the lists and the filters** where two members show one text (an alias under `omit_aliases=False`, `1`
  and `'1'`, `None` and `''`), where a value is no text and no number, as a date, for a column with a `search_value` hook, and
  under a `TypeDecorator` of yours around the `Enum`. **If your cells show the names,** as by a `shape` hook that gives
  `member.name`, the library cannot see it, and the lists and filters use the values all the same: read the column as text, and
  cells, lists and filters speak of the names (on a native enum of PostgreSQL write `cast` for `type_coerce`):

  ```python
  names = select(items.c.id, type_coerce(items.c.color, String).label('color')).subquery()
  table = SQLTable(names, [Column('id'), Column('color', options=True)])
  ```

  Take the `.name` out of the hook then, as it is given the name itself.
- **Since 2.8.4.** Before, the lists held the names, and a filter for a value found nothing where it differed from the
  name by more than its case.
- **How it is known:** `tests/test_shown_values.py`.
- **Requirement:** PRD-F9, PRD-R8.

### A type of your own that shows another value than it takes

- **What you see:** on a column whose SQLAlchemy type is a `TypeDecorator`, the library gives the type the text that a
  user picks or writes, which is the one that the table shows. Where the type shows true and false and does not take
  these texts for them, the library gives it the boolean. The lists hold the value of an enum's member. Some cases the library
  leaves to you:
  - **a type that gives members of an enum and takes only a member** (`return value.value`) **does not work out of the
    box:** every filter fails, as the type is given a text. One line changes that: `return Color(value).value`, which
    takes both (with `None` answered before it, as in every such type);
  - **a type that shows words of its own and writes by truth,** as `yes` and `no` by `'Y' if value else 'N'`: it takes the text
    `no` for true, so `= no` finds the wrong rows, without an error;
  - a type that stores an enum's **name:** a pick of the shown value is refused, fails, or finds no row without an error, as with
    `value.name if isinstance(value, Status) else value`. Write `return Status(value).name`, which takes the member and its
    value, or use SQLAlchemy's `Enum` itself;
  - a type that gives a member whose value is `None` for a stored text: the lists get a second empty entry, and a pick of
    it finds the rows without a value;
  - a type around an `Enum` that shows true and false: it is given the text, not the boolean. So is one around a `Boolean`
    that you declare `type='string'`, if it passes its value on; leave the `type` out;
  - an integer that the type shows as a word, or as true and false, is listed as that word, and a pick of it is answered
    `invalid_number`. For true and false declare the column `type='boolean'`, without `options=True`, and the filters work;
  - a type that shows several stored values as one text, as `Y` and `J` as true: the list holds the text once for each
    stored value, and a pick finds the rows of one of them;
  - a type that shows a missing value as a text, as false: the list holds an empty entry for it, and a pick of `false`
    does not find these rows.

  The search box, and a filter for a part of the text, as "contains", read what is stored: on a yes/no type over `Y` and `N`
  they find `Y`, not `true`.
- **What to do:** let `process_bind_param` take the text that the table shows, as `'Y' if value in (True, 'yes') else 'N'`. For
  an integer shown as a word leave `options=True` out.
- **How it is known:** `tests/test_types_of_the_app.py` and `tests/test_shown_values.py`.
- **Requirement:** PRD-R8.

### A day on a type of your own over a `DateTime`

- **What you see:** on a column whose SQLAlchemy type is a `TypeDecorator` over a `DateTime` without a time zone, as one
  that takes moments with a zone and stores UTC, the type is given the day's midnight without a zone and says which
  moment that is: one that takes it for Berlin's time gives Berlin's day. For a type that raises for a moment without a
  zone, as `TZDateTime` of SQLAlchemy's guide, a day begins at the midnight that is stored: with a type that stores UTC
  it is the UTC day, also where the table shows the moment in another zone.
- **What the library cannot tell:** a type that calls `astimezone()` on a moment without a zone reads it in the zone of
  the process, so on a server whose zone is not UTC the day is moved by it. Let such a type raise for a moment without
  a zone, or take it for UTC (`value.replace(tzinfo=UTC)`), or run the process in UTC.
  And a type that leaves the zone on the value it gives to a column without one: PostgreSQL compares that in the zone of
  the session. Take it off (`.replace(tzinfo=None)`).
  The search box and a column search read the stored text, so there a day is always the one stored.
- **How it is known:** `tests/test_types_of_the_app.py`, on every database.
- **Requirement:** PRD-F21.

### A fraction on a type of your own over an integer

- **What you see:** on a column whose SQLAlchemy type is a `TypeDecorator` over an integer that converts what it is
  given (`process_bind_param`), as an amount kept as whole cents, a filter for a number means what the table shows:
  `= 1.25` finds the row of 125 cents, `> 1.255` begins at 126, and `= 1.255` finds nothing, whether your type rounds or
  cuts it. The library asks the type what it stores for the number, or for the float next to it where the type takes no
  `Decimal`, and reads that back with `process_result_value`. The type must keep the order: the greater number stored
  for the greater one. A number that it does not take is answered `invalid_filter`, one whose stored number the column
  cannot hold `invalid_number`.
- **What the library cannot tell:** where the type has no `process_result_value`, or makes a text of the number, as
  `$1.25`, what it stores is taken as it is. So `= 1.255` finds the cent it is rounded to, and with a type that keeps
  every number within 0 and 100 `= 150` finds 100. Give such a type a `process_result_value`. Where the type shows several stored numbers as one, as seconds in whole minutes,
  `= 1` finds the one that it stores for 1, not all that show 1: filter by an expression in SQL instead.
  And where another program stored a number that your type would not write, as 110 cents beside a type that writes whole
  units only, a filter for a number near it (`< 1.15`) may leave that row out.
  Where the type writes SQL of its own (`bind_expression`), a fraction is compared with the stored number as a float,
  which is right only if that SQL keeps the number.
- **Example:** a decorator over `Integer` that converts nothing and holds 8: `> 7.5` finds it, `= 7.5` finds nothing. A
  number too small for a float is compared as 0 there (PRD-F25's nearest float): on a row holding 0, `< 1e-400` finds
  nothing, though 0 is smaller, and `< 1e-300` finds it (RUN 2026-11-30 on SQLite 3.53.1).
- **How it is known:** `tests/test_types_of_the_app.py` runs the cents on every database. MEASURED 2026-11-24 as a
  compile (SQLAlchemy 2.1.9, psycopg 3.3.9 and asyncpg 0.32.0, the versions locked at the time): psycopg 3 renders
  `col > %(p)s::INTEGER` and asyncpg `col > $1::INTEGER` for the decorator's own bind, which rounds 7.5 to 8, and no
  cast for a float bound as `Float` (`tests/test_sql.py`,
  `test_a_fraction_on_a_converting_integer_type_is_compared_as_a_float`).
- **Requirement:** PRD-F25.

### A ranked key that matches under another spelling comes after the ranked rows

- **What you see:** a database may match a key of a ranked list with a row whose key it spells otherwise (PRD-F48):
  a `CHAR(n)` key is stored padded with blanks to `n` on PostgreSQL, SQL Server and Oracle, and the key without them
  matches it; a case-insensitive collation (MySQL's and MariaDB's defaults, SQL Server's usual one, SQLite's `NOCASE`)
  and PostgreSQL's `citext` match a key in another case; a PAD SPACE collation (MySQL's older ones, MariaDB's
  default, SQL Server's) matches a key with trailing blanks. The row reads back in its own spelling, so it comes
  after every ranked row, in the key's order (PRD-O9), not at the key's place.
- **What to do:** pass each key as the row carries it: as the app read it from the table, a `CHAR(n)` key with its
  blanks where the database pads it. MySQL and MariaDB read a `CHAR(n)` back without its blanks, and SQLite and
  DuckDB pad nothing, so the key as written is the one the row carries there.
- **How it is known:** MEASURED 2026-12-20 in CI on PostgreSQL, SQL Server, Oracle, MySQL, MariaDB, SQLite and
  DuckDB by `test_a_fixed_length_text_key_ranks_in_the_form_its_row_carries` (`tests/test_sql_ranked.py`), and on
  SQLite's `NOCASE` by `test_a_row_matched_under_another_spelling_of_a_listed_key_comes_after_every_ranked_row`; for
  the other collations and `citext`, INFERRED from the same comparison.
- **Requirement:** PRD-F48, PRD-O9.

### A shared `TotalCache` cannot tell two scopes apart that the session sets

The cache keeps a total under the `cache_namespace` of the call, the `schema_translate_map` and the count statement with its
bound values, and nothing without a `cache_namespace` (PRD-C15).

- **What you see:** under one `cache_namespace` two requests whose rows differ only by another state of their database
  session share one cached `recordsTotal`, so one user can be shown the total of another. That state is a tenant per schema
  through `search_path`, `USE` of another database on MySQL or SQL Server, row-level security, `SET ROLE` with it, and a view
  that asks who the user is. An `OptionsCache` keeps its lists the same way (PRD-C19). Put what the database asks for into
  the name (`cache_namespace=f'app:{tenant}'`).
- **Why the library does not find out by itself:** no database tells an app's user all of it. Oracle, MySQL and MariaDB hide
  what stands behind a view that the user may read; SQL Server does not show a user who may only read a table that it has a
  row policy; Oracle keeps its Data Redaction in `SYS.REDACTION_POLICIES`, which an app's user may not read (`ORA-00942`).
- **How it is known:** MEASURED 2026-12-30 on PostgreSQL 18, MySQL 8.4, MariaDB 12.3, Oracle 23.26, SQLite and DuckDB;
  `tests/test_cache_namespace.py` runs on every database.
- **Requirement:** PRD-C15.

### A date stored as a number is read by the engine's own function

- **What you see:** a number column (seconds since 1970, or a day written `20240305`) declared `date` raises
  `SchemaError` when the table is built (PRD-D22). Declare instead an expression that yields a date, with a date type,
  as [Options and patterns](usage.md#a-column-compared-as-another-type) shows. Each engine has its own function for
  it: for seconds since 1970, `to_timestamp(col)` on PostgreSQL, `FROM_UNIXTIME(col)` on MySQL (in a session at `+00:00`, as it
  gives the time in the session's zone),
  `DATEADD(second, col, '1970-01-01')` on SQL Server and `datetime(col, 'unixepoch')` on SQLite.
- **Example:** `func.to_timestamp(events.c.created, type_=DateTime(timezone=True)).label('created')` declared `date`
  on PostgreSQL.
- **How it is known:** the refusal and an expression that yields a date are pinned by `tests/test_sql.py`
  (`test_a_declared_type_that_can_never_match_the_sql_type_fails_at_construction` and
  `test_a_declared_type_that_can_match_or_is_not_judged_constructs_and_answers`), which every SQL job of CI runs. The
  four functions are documented, not run: <https://www.postgresql.org/docs/current/functions-datetime.html>,
  <https://dev.mysql.com/doc/refman/8.4/en/date-and-time-functions.html>,
  <https://learn.microsoft.com/en-us/sql/t-sql/functions/dateadd-transact-sql> and
  <https://sqlite.org/lang_datefunc.html>.
- **Requirement:** PRD-D22.

## OpenSearch

### A date after 9999-12-31 counts as that day

- **What you see:** a date field can hold a day after 9999-12-31 (as epoch milliseconds, say). A filter that reaches
  9999-12-31 sends a range with no upper bound, and `<=` it sends `exists` (PRD-F24), so either finds such a document.
- **Example:** a document whose date is 10000-01-05: `=` 9999-12-31 finds it.
- **How it is known:** INFERRED from the range the library sends, which `tests/test_opensearch.py`
  (`test_a_condition_that_reaches_the_last_day_sends_no_upper_bound`) pins; `tests/test_opensearch_live.py` runs the
  open range against a document holding 9999-12-31, not against a later one.
- **Requirement:** PRD-F24.

### A `text+keyword` unique key skips long values

- **What you see:** the `.keyword` subfield that dynamic mapping adds to a string has `ignore_above: 256`, so a
  document whose value is longer than 256 characters has no value in it. As a `unique_key` that document sorts as if
  it had none, with every other document that lacks one, and the tie-breaker no longer tells them apart.
  A key of a ranked list (PRD-F48) longer than the limit matches nothing either, as any exact match of the value does.
  On any column of `text='text+keyword'`, the default for a mapping that the cluster made, a filter by "starts with" misses
  such a row, and "does not start with" finds it, without an error (MEASURED 2026-12-30 on OpenSearch 3.10). "contains" and
  the search box find it by whole words, and miss it by a part of a word. **A sort by the column puts such rows among the
  empty ones,** first ascending and last descending, though their cells show a text.
- **What to do:** map the field as `keyword` (which has no such limit by default), or raise `ignore_above` of its subfield,
  and index the documents again; then declare a `keyword` field `IndexColumn(..., text='keyword')`. Declaring alone is
  wrong: the field that dynamic mapping made is a `text`. For a key a number does too.
- **How it is known:** documented, not run. OpenSearch's page on `ignore_above` says a string longer than the limit is
  not indexed and so is not in the index or doc values, and stays in `_source`
  (https://docs.opensearch.org/latest/mappings/mapping-parameters/ignore-above/, opened 2026-11-23). That dynamic
  mapping sets the limit to 256 on the `.keyword` subfield is from the OpenSearch documentation of dynamic mapping,
  whose page was not opened for this entry.
- **Requirement:** PRD-D11.

### A ranked key ranks the rows the cluster matched for it, whatever their source holds

- **What you see:** each key of a ranked list (PRD-F48) is a `term` clause of its own on the key field, and a row
  ranks at the first place of a key the cluster reports it matched (`matched_queries`), never by comparing its
  `_source`, which holds the value as it was sent and not as it was indexed. So a row ranks at its key's place where
  its source holds `"5"` or `5.0` in a `long` field, the number `123` in a `keyword` field, or a one-element array,
  and where the key field's normalizer matched a key in another spelling (`MiXeD` for the key `mixed`): unlike a
  case-insensitive collation on SQL (PRD-O9), such a row is not put after the ranked rows. A key field inside a
  `nested` object matches no key, as it matches no other query outside a `nested` query. The search reads at most
  `max_result_window` matching rows, so a list longer than it is refused (`ValueError`), and so is a request in the
  list's order that more rows match (`page_out_of_range`), which takes a key column whose values are not unique in the
  index.
  The clauses are named `datatables_backend.ranked.` and the key's place, as the request body and a slow log show
  them; that prefix is the library's, so a named query of the app's own in a base filter or scope does not use it.
- **What to do:** pass each key as the key field holds it: a `str` for a string column, an `int` for a whole-number
  column, a UUID as its text. Keep the key field outside `nested` objects, and rank by one that is unique in the index.
- **How it is known:** MEASURED 2026-12-20 in CI on OpenSearch 3.10.0 and 2.19.7 and Elasticsearch 9.5.7 and
  8.19.26 (run 50568851952 of PR #563): 256 named `term` clauses under `must` each named their key in
  `matched_queries` through both clients, and so did each source above, a key holding a NUL and an `unsigned_long` of
  2^64 - 1; 256 of them beside a request of 704 conditions, the budget of 960 with the keys (PRD-C17), were
  answered, and so were 256 beside one of 960, past the budget, which the library itself refuses with
  `request_too_large`: the cluster's margin. The walk of `tests/test_opensearch_live.py`
  over each key mapping and these sources
  (`test_each_key_mapping_ranks_every_document_at_its_keys_place_on_the_cluster`) keeps it on every leg. That a
  `nested` field matches nothing is INFERRED from the documentation of the `nested` type, not run.
- **Requirement:** PRD-F48, PRD-O9.

### A scope of many keys is one `terms` query

- **What you see:** a selection of more keys than a ranked list holds goes in the `scope` as one `terms` query on the
  key's keyword or number field ([the recipe](usage.md#a-table-linked-to-a-graph-view)). It is one clause, so the
  limit on the clauses of a `bool` does not count the keys. The index's `index.max_terms_count` does: 65,536 by
  default, on OpenSearch and Elasticsearch alike.
- **Example:** `scope={'terms': {'id': keys}}` with 4,000 keys.
- **How it is known:** 257 and 4,000 keys are run by
  `test_a_scope_of_one_terms_query_keeps_the_documents_of_257_and_of_4000_keys` (`tests/test_opensearch_live.py`), in
  CI's `opensearch` and `elasticsearch` jobs. The limit is documented, not run
  (https://docs.opensearch.org/latest/query-dsl/term/terms/ and
  https://www.elastic.co/docs/reference/query-languages/query-dsl/query-dsl-terms-query, both opened 2026-12-23).
- **Requirement:** PRD-F31.

### A `bool` query of an empty `should` matches every document

- **What you see:** `SchemaError` for a `scope` or `base_filter` that is such a query, or holds one anywhere. The engine reads "one of no clauses" as no clause, inside a `filter`, with
  `minimum_should_match: 1` and beside a `must_not` too. An empty `should` beside a `must` or a `filter` is refused too: leave it out.
  So is a `should` (or the `queries` of a `dis_max` or a `hybrid`) one part of which is a `bool` query of no clauses (`{'bool': {'filter': []}}`), at any depth:
  the engine reads that part as every document, and "the tenant's documents that are public or mine" shows the whole tenant to a user whose list is empty.
  So is such a part of a `must_not` inside another `must_not`, as in "not private, unless it is mine", and a `terms` query that looks its values up by a query of no clauses.
  Some such parts that open nothing are refused too; leave them out.
  The same error meets what else reads as a limit and is none: a `should` beside a `must` or a `filter` without `minimum_should_match`, which only scores; `None` for a bound of a
  `range` or for a list of clauses; and a `wrapper` query, which the check cannot read.
- **What the check does not see:** an empty text, as `prefix` with `''` on a keyword field or a `range` from `''`, which every document with the field meets; a `min_score` that every document reaches; an empty part inside a `template` query,
  and inside a query object of the client's own library (`Q(...)`) in a dictionary: pass what its `to_dict()` gives, and write a list that may be empty as `terms`, as the object leaves an empty `should` out. Such a limit is sent as it is.
- **Example:** `{'bool': {'should': [{'term': {'team': team}} for team in teams]}}` for a user of no team. Write
  `{'terms': {'team': teams}}`, whose empty list matches no document.
- **How it is known:** MEASURED 2026-12-23 on OpenSearch 3.10.0 and 2.19.7 and Elasticsearch 9.5.7 and 8.19.26, and run
  by `test_the_cluster_reads_a_bool_of_an_empty_should_as_every_document` (`tests/test_opensearch_live.py`). The open part in a `should`, a
  `dis_max` and a `must_not`: MEASURED 2027-01-01 on the same four versions, `test_the_cluster_reads_one_of_with_an_open_part_as_every_document`.
- **Requirement:** PRD-F31.

### OpenSearch sorts a `scaled_float` field wrongly, and the library asks for the scores too

- **What you see:** nothing: the rows are right. A search of your own that sorts by a `scaled_float`, as a price, can
  answer the wrong documents without an error, mostly from the greatest down
  ([OpenSearch issue 17833](https://github.com/opensearch-project/OpenSearch/issues/17833)). With
  `"track_scores": true` the server leaves out the shortcut that goes wrong. The library sends it for a page sorted
  first by a column declared `number='scaled_float'`, and by a number column that declares no kind, as its field may be
  one. Up to 2.8.2 it did not. On a million documents it cost some 3 ms; declare `number=` as the field is mapped, and
  no other kind pays it.
- **Example:** 600 documents with prices from 0 to 1000, sorted by the price from the greatest down.
- **How it is known:** MEASURED 2026-12-28 on OpenSearch 3.10.0 and 2.19.7, without the library too: of 200 sets of
  documents 177 and 186 were wrong in first place, none in second place and none with the scores; Elasticsearch 9.5.7
  and 8.19.26 answer right. Run by `test_a_page_sorted_by_a_scaled_float_field_holds_the_rows_of_that_order`
  (`tests/test_opensearch_live.py`).
- **Requirement:** PRD-O3.

### A page sorted by a `date_nanos` field is ordered to the millisecond

- **What you see:** two documents within one millisecond come in the order of the `unique_key`. The library asks for every date column in milliseconds, since OpenSearch never answers a page sorted by a `date_nanos` field
  that ends on a document without a value: the client's timeout ends it.
- A filter on a day before 1970 or after 2262, which a `date_nanos` field cannot hold, is answered `invalid_date`. Over
  a pattern or an alias of which one index maps the field as `date` and another as `date_nanos`, it raises
  `PartialResultError`: map the field alike.
- **Example:** six documents, one with a date, `length` 3, sorted by the date.
- **How it is known:** MEASURED 2026-12-24 on OpenSearch 3.10.0; Elasticsearch 9.5.7 answers either way. Run by
  `test_a_page_sorted_by_a_date_nanos_field_ends_on_a_document_without_one` (`tests/test_opensearch_live.py`).
- **Requirement:** PRD-O2.

### A query text ranks by how rare its words are in the whole index

- **What you see:** a user's rows can change places when other users' documents hold the same words, as the engines score a word by the documents of the whole index (shard), inside a `scope` too. No row and no count of
  another user is shown, but a user who can store two documents can learn from their order **whether a word is in anybody's document**. SQLite's FTS5 (`bm25()`) does the same; PostgreSQL's `ts_rank` does not.
- **What to do** where that must not be learnt: an index, or an FTS5 table, for each tenant; or a score that counts no other documents, such as one `constant_score` query for each word.
- **How it is known:** MEASURED 2026-12-24 on OpenSearch 3.10.0, Elasticsearch 9.5.7 and SQLite.
- **Requirement:** PRD-F50.

### A search by meaning counts its hits, and its filters go inside the `knn` clause

- **What you see:** with a query vector (PRD-F49), `SearchTable` sends one search whose query is a query-level `knn`
  clause, every filter of the request inside it, sorted by `_score` and then the key, takes `top_k` of its hits and counts
  them: `recordsFiltered` is their number. The answer's `hits.total` is not read, as it counts about `k` per shard, nor
  is an aggregation on that search or a `_count` of it, which count the same. A draw of fewer than `top_k` hits is
  kept as found: without a count of the matching documents, a cut answer looks the same as fewer matches. The
  `nmslib` engine refuses a filter inside the `knn` clause, so `check_vector_search` reports it. A field mapped
  without a space ranks by the engine's default (`l2`, as documented), which its mapping does not report, even read
  with its defaults: on 3.10.0 those name it `undefined`, name an unset method `null` and spell the data type `FLOAT`,
  and 2.19.7 answers a 404 for such a field when the defaults are asked for. The check reads the mapping without
  them, and logs that `distance` is not checked. An older index may set the space as
  `index.knn.space_type`, which the field mapping does not show either. A field a trained model maps (`model_id`)
  shows no dimension, and the check logs that `dimensions` is not checked.
- **What to do:** index the vector field with `lucene` or `faiss` (decision 029 measured 0.98 to 1.0 of the true
  nearest with `lucene` and 0.84 at the lowest with `faiss`; [the entry
  below](#opensearch-is-asked-for-more-neighbours-than-the-page-holds) has the figures of the request sent now), map its space, and declare
  `distance` as that space; run `check_vector_search` at start-up.
- **How it is known:** MEASURED in decision 029's spike on 100,000 documents
  ([the section](decisions/029-search-by-meaning.md#opensearch-and-elasticsearch)): the recall by engine, the
  aggregation and `_count` of a `knn` search counting `k` times the shards, and the sort by `_score` and the key
  ordering every run of equal scores (219 of 219). CI's OpenSearch legs (3.10.0, 2.19.7) run the draw, a filter
  inside it, a client order and the check on `dtb-test-docs-vector` (`tests/test_opensearch_live.py`). MEASURED by
  CI on 3.10.0 (PR #597's first run): `get_field_mapping` with `include_defaults` answers a `knn_vector` mapped by its
  length alone with `space_type` and `engine` `undefined`, `method` `null` and `data_type` `FLOAT`, and a field that
  declares its method also with the top-level `undefined`s; on 2.19.7 the same call answered 404 `{}` for the field
  mapped by its length alone, whose cause was not looked into; the live test of a field mapped by its length alone keeps
  the "not checked" answer on both OpenSearch legs. That `nmslib` refuses the filter, the default `l2`, and a trained
  model's mapping are INFERRED from OpenSearch's documentation, not run.
- **Requirement:** PRD-D25, PRD-F49, PRD-C21.

### OpenSearch is asked for more neighbours than the page holds

- **What you see:** the time. A draw's `knn` clause asks for a `k` of 10,000 with a filter (the scope and the `base_filter`
  are filters too), else twice `top_k` and at least 500, unless `candidates` sets another number, and the page takes `top_k`. Asked for `k` = `top_k` neighbours, as
  the library did until 2.5.0, OpenSearch can return a full page that holds few of the true nearest documents, with nothing
  logged: under a filter whose documents lie far from the query it stops before it reaches them, and 2.19 also without a
  filter at a small `top_k`.
- **Example:** 140,416 abstracts of 768 dimensions, one shard, `lucene`, merged into one segment: the share of the true
  nearest `top_k` on the page, on the mean and at worst, and the median time, in 2.5.0 and since 2.6.0.

| OpenSearch | `top_k` | with a filter, 2.5.0 | since 2.6.0 | without, 2.5.0 | since 2.6.0 |
|---|---|---|---|---|---|
| 3.10.0 | 10 | 99%, 50%, 8 ms | 100%, 100%, 15 ms | 99%, 80%, 7 ms | 100%, 90%, 9 ms |
| | 100 | 96%, 44%, 10 ms | 100%, 99%, 17 ms | 95%, 70%, 10 ms | 100%, 94%, 11 ms |
| 2.19.7 | 10 | 90%, 10%, 6 ms | 100%, 100%, 39 ms | 86%, 0%, 5 ms | 100%, 100%, 10 ms |
| | 100 | 97%, 46%, 12 ms | 100%, 100%, 41 ms | 96%, 66%, 8 ms | 100%, 95%, 12 ms |

  Under synthetic filters that keep the documents farthest from the query, merged, 2.5.0 found 58% (3.10.0) and 40% (2.19.7)
  of the nearest 10 on the mean and at worst none; since 2.6.0 it is 100% and 98%, and at worst 100% and 80%. With `faiss`,
  as indexed, 2.5.0 found 61 and 70% and at worst none, and since 2.6.0 a filtered draw finds all.
- **What stays:** with `faiss`, a request without a filter on an index merged into one segment misses rows as in 2.5.0, whatever
  `k` is: on 100,000 synthetic documents it kept 94 to 95% of the true nearest 10 (at worst 60%), 88% of the nearest 100 (80%)
  and 68% of the nearest 1,000 (64%); in several segments 98 to 100%. Index the field with `lucene`. An `ef_search` of 10,000 on
  the query, which the library does not send, found 100% of each in 170 to 262 ms for 9 to 30.
- **What to do:** nothing on a field that is not disk-based, the default. Check the timeout of a filtered route on a large index: over
  1,000,000 documents only requests without a filter were measured there, 8 ms on 3.10.0 at `top_k` 10, as before, and 20 at
  once 87 ms for 29.
- **Disk-based fields**, mapped `mode: on_disk` or, from OpenSearch 3.9 on, with a `compression_level` of `4x` or more,
  take longer, and on a large index many times longer: OpenSearch scores up to 10,000 full vectors a shard again, read from disk
  where memory does not hold them. `VectorSearch(candidates=...)` asks for fewer
  ([how to choose, over 1,000,000 documents](usage.md#how-many-neighbours-to-ask-for)).
  Measured with `mode: on_disk`, the same abstracts, second of two passes, the nearest 10, on the mean and at worst, the median and the 95th percentile:

| `on_disk` | filter | 2.5.0 | since 2.6.0 |
|---|---|---|---|
| 3.10.0 | none | 99%, 80%, 5 ms, 6 ms | 100%, 100%, 6 ms, 7 ms |
| | a category asked by others | 97%, 50%, 5 ms, 8 ms | 100%, 100%, 11 ms, 17 ms |
| 2.19.7 | none | 98%, 70%, 21 ms, 31 ms | 100%, 100%, 140 ms, 280 ms |
| | a category asked by others | 87%, 20%, 90 ms, 162 ms | 100%, 100%, 151 ms, 1.6 s |
| | a random one | 97%, 70%, 88 ms, 124 ms | 100%, 100%, 286 ms, 2.1 s |

  So on 2.19.7 a request without a filter pays seven times the time for 2 points of the mean, and for its worst answers, 7 of
  10 before. Over 1,000,000 documents on 3.10.0, 8 GB of memory that did not hold the full vectors, the
  first of two passes, on the mean and at worst, and the median:

| `on_disk`, 1,000,000 | `top_k` | 2.5.0 | since 2.6.0 |
|---|---|---|---|
| no filter | 10 | 99%, 70%, 21 ms | 100%, 100%, 70 ms |
| | 100 | 92%, 75%, 46 ms | 100%, 93%, 91 ms |
| a category | 10 | 88%, 10%, 117 ms | 100%, 100%, 795 ms |
| | 100 | 80%, 45%, 269 ms | 100%, 100%, 680 ms |
| a filter that keeps 70% | 10 | 99%, 70%, 29 ms | 100%, 100%, 577 ms |
| | 100 | 92%, 78%, 54 ms | 100%, 100%, 586 ms |

  `on_disk` on 2.19 was not measured at that size. 2.19 scores five times `k` again up to 1,000 dimensions, 2,500
  without a filter, where 3.10 scores twice `k` at 768 (READ in k-NN). These runs shared
  the machine with others; a later one, alone, took 113 ms for the 795 and 307 for the 577, and it is the one the guide compares
  `candidates` by. Where these times are too long, set `candidates`, or map
  the field without either setting where memory allows it. A `compression_level` without `on_disk` was not run: k-NN 3.9.0 and 3.10.0
  take one of `4x` or more for `on_disk`, 2.19.7 and 3.0.0 score nothing again without the mode, and 3.6.0 and 3.8.0 only at `32x` (READ).
  Without either key OpenSearch scores again under the `sq` encoder at 1, 2 or 4 bits and under the `flat` method (READ at 3.10.0). On 2.19.7, the same
  abstracts, as indexed, `candidates` gave (ten timed requests a cell, beside another server, so upper bounds):

| 2.19.7, `on_disk` | `candidates` | no filter | a category | a filter that keeps 70% |
|---|---|---|---|---|
| `top_k` 10 | 10, as in 2.5.0 | 98%, 70%, 7 ms | 82%, 20%, 14 ms | 96%, 40%, 6 ms |
| | 100 | 100%, 100%, 9 ms | 93%, 30%, 15 ms | 99.7%, 90%, 8 ms |
| | 300 | 100%, 100%, 13 ms | 99%, 80%, 73 ms | 100%, 100%, 11 ms |
| | 1,000 | not run | 100%, 100%, 133 ms | 100%, 100%, 16 ms |
| | unset | 100%, 100%, 15 ms | 100%, 100%, 144 ms | 100%, 100%, 333 ms |
| `top_k` 100 | 100, as in 2.5.0 | 95%, 66%, 11 ms | 78%, 29%, 18 ms | 96%, 73%, 10 ms |
| | 300 | 99%, 88%, 14 ms | 94%, 72%, 118 ms | 99%, 93%, 12 ms |
| | 1,000 | not run | 99%, 96%, 24 ms | 99.8%, 96%, 17 ms |
| | unset | 99.6%, 95%, 17 ms | 99.9%, 99%, 145 ms | 100%, 100%, 335 ms |

- **How it is known:** MEASURED 2026-12-22 ([decision 042](decisions/042-the-neighbours-a-search-engine-is-asked-for.md)); pinned by
  `tests/test_opensearch_live.py` on `dtb-test-docs-vector-far`, where the request of 2.5.0 finds none of the 10 nearest under
  a filter, and on 2.19.7 none without one.
- **Requirement:** PRD-D25, PRD-C21.

### A nested vector field needs `nested_vectors`, or every search by meaning finds nothing

- **What you see:** a document's vectors in a `nested` field (`chunks.embedding` under a nested `chunks`) are searched
  through a `nested` query around the `knn` query, its filters inside the `knn` clause; `nested_vectors='chunks'`
  makes the draw so (PRD-D26). Without the wrapper OpenSearch answers the `knn` query on a nested field with no hit
  and no error, so every request finds no row; a `nested` wrapper on a field mapped as an object is refused (400). An
  object field cannot hold several vectors (indexing two is refused), so a dotted vector field in an object holds one.
  `get_field_mapping` answers a nested field and an object field alike, so `check_vector_search` reads the path's
  types with `field_caps` for a dotted field, and raises for either mismatch. `k` counts documents: a draw holds
  `top_k` documents whenever that many match, each once, even when a few documents' chunks crowd the nearest, and a
  document without a vector in the field is never among them. Under `faiss` a document whose many chunks crowd the
  query keeps fewer of the true nearest documents: recall 0.70 (0.34 over 3 shards) where `lucene` kept 0.98;
  `method_parameters.ef_search` 500 on the query gave 0.94 to 1.0, 100 or 200 did not help. On 2.19.7 `lucene` kept
  0.775 at `k` 10 unfiltered (0.96 at `k` 50). These are figures of the request of 2.5.0, a `k` of `top_k`; since 2.6.0 it is 500
  or more ([the entry](#opensearch-is-asked-for-more-neighbours-than-the-page-holds)). The new request was not measured on nested vectors. `nmslib` refuses a nested `knn` under a filter, and 3.10.0 refuses
  to create an `nmslib` index. Before 3.5.0 the nested `knn` query finds no document under a filter on the
  document's fields other than exact values: `term`, `terms` and `match` answer, while `wildcard`, `prefix`, `range`,
  `regexp`, `exists` and those inside `bool` or `constant_score` find nothing, on `lucene` and `faiss` alike, so a
  search text, a range or a test for a value empties the page, the table's `base_filter` and scope included. The
  flat `knn` query is not affected. With `nested_vectors` the check reads the version through `info()` and logs a
  WARNING below 3.5.0, and one when it cannot read the version.
- **What to do:** declare `nested_vectors` for a nested vector field, index it with `lucene`, run OpenSearch 3.5.0
  or later for nested vectors under filters, and run `check_vector_search` at start-up.
- **How it is known:** MEASURED on 3.10.0 and 2.19.7, `lucene` and `faiss`, 5,006 documents of 32 dimensions with 1
  to 20 chunks each and 3 documents of 500 chunks each near a query, exact truth in Python, 2026-12-20 (#601); one data
  set at a small dimension, so the recall figures are this set's. The filter fault MEASURED 2026-12-20 on 2.19.7,
  2.19.9, 3.0.0, 3.1.0, 3.2.0 and 3.4.0 (wrong) and 3.5.0, 3.6.0 and 3.10.0 (right), 3.3 not run; the fix is k-NN
  PR #2990, "Join filter clauses of nested k-NN queries to root-parent scope", merged 2026-01-14
  (https://github.com/opensearch-project/k-NN/pull/2990, READ 2026-12-20), not backported to 2.19. CI's OpenSearch
  legs run the nested draw under cosine and `l2`, a filter inside it (a strict xfail on 2.19.7) and the check on
  `dtb-test-docs-nested` (`tests/test_opensearch_live.py`).
- **Requirement:** PRD-D25, PRD-D26.

### The row fields of a search by meaning need inline scripts

- **What you see:** on a table that declares `distance_column` or `NestedVectors` columns (#681), a request with a
  query vector sends, after the page's search, one `script_score` search of the page's documents with an inline
  Painless script: `cosineSimilarity`, `l2Squared` (OpenSearch) or `l2norm` (Elasticsearch), `innerProduct`
  (OpenSearch) or `dotProduct` (Elasticsearch), on `doc['field']` on OpenSearch and on the field's name on
  Elasticsearch. A cluster that does not allow inline scripts fails that search with a 400
  `search_phase_execution_exception`, whose
  root cause is a `query_shard_exception` "failed to create query: cannot execute [inline] scripts", raised to the
  application as the client's error, on OpenSearch and Elasticsearch alike. Amazon OpenSearch Serverless' Classic
  vector collections support no inline scripts (READ:
  https://docs.aws.amazon.com/opensearch-service/latest/developerguide/serverless-vector-search.html, 2026-12-21), so
  a table there cannot declare row fields. A table without them sends no script on OpenSearch; on Elasticsearch a request with a query vector and a filter sends one
  (#727), and a cluster that refuses it (`search.allow_expensive_queries` false, or a `script.allowed_types` without `inline` or a `script.allowed_contexts` without `score`) is answered by the `knn` search, with one WARNING for each client; once scripts are allowed, restart the application. The script reads the stored vector
  itself, so the distance does not depend on the index's quantization or on the similarity the mapping names (an
  Elasticsearch `dot_product` or `max_inner_product` field answers one inner product). A score is at least 0, as Lucene
  requires, and never NaN, which fails the whole search with a 400 ("script_score script returned an invalid score
  [NaN]"): the cosine clamped to [-1, 1] plus 2, and 0 for a stored vector of no length, whose cosine is NaN (an l2 or
  inner-product field takes one; its row shows `None`); 1/(1 + the L2 distance); the inner product as
  `max_inner_product` scores it, 0 where it is no finite number. The clamp keeps the cosine's score at most 3 and
  1/(1 + x) is at most 1, so no cosine or L2 distance reads back below 0. Elasticsearch keeps a cosine field's vector whose squared length is within 0.001 of 1 as it is and
  takes it for a unit vector: its `cosineSimilarity` of a stored `[1, 0.01, 0]` and `[1, 0, 0]` is exactly 1, and the
  field's `magnitude` reads 1 (MEASURED on 8.19.26 and 9.5.7), so on Elasticsearch the script divides `dotProduct` with
  the query vector scaled to unit length by the stored vector's own length, `l2norm` from the zero vector: the true
  cosine distance (5e-05 there). Its own ranking of such a vector is not corrected (INFERRED), so the draw's order can
  differ from the distances shown by up to about 0.0005. The largest error of a distance shown, against one computed
  in Python in double precision from the same single-precision vectors, at 768 dimensions over 101 stored vectors of
  unit length, 40 of them within 1e-1 to 1e-5 of the query's direction and one equal to it (MEASURED 2026-12-22 on
  OpenSearch 2.19.7 and 3.10.0 and Elasticsearch 8.19.26 and 9.5.7, the same on each to one digit):

  | Query length / stored length | cosine | l2 | inner product |
  |---|---|---|---|
  | 1 | 2.6e-07 | 2.2e-07 | 1.4e-07 |
  | 10 | 2.3e-07 | 1.1e-06 | 1.3e-06 |
  | 100 | 2.4e-07 | 1.2e-05 | 1.2e-05 |

  The cosine's error does not grow with the query's length; the L2 distance's and the inner product's grow with the
  distance itself, about 1 part in 10 million of it (2e-05 relative for an inner product near 0). A distance below
  the error shows as 0.0. The nested columns come from one inner hit's `_source` of a `nested` query scored by the best nested vector; the
  inner hits cost most of the search (see the cost in [the differences](differences.md)), and a table without nested
  columns asks for none.
- **What to do:** allow inline scripts on the cluster, or declare no row fields there.
- **How it is known:** MEASURED 2026-12-21 on OpenSearch 2.19.7 and 3.10.0 and Elasticsearch 8.19.26 and 9.5.7, by
  hand on a local server (no run id): each script against the distance computed in Python from the stored vectors at 3
  and 768 dimensions, under `lucene`, `faiss`, `on_disk` and Elasticsearch's `hnsw`, `int8_hnsw` and `bbq_hnsw`, and
  the refusal on a server started with inline scripts disabled; Elasticsearch's unit-length shortcut, the NaN of a
  vector of no length and the error table MEASURED 2026-12-22 on all four, by hand. CI's OpenSearch and Elasticsearch
  legs run the row fields on `dtb-test-docs-vector`, `dtb-test-docs-vector-twin`, `dtb-test-docs-vector-edge` and
  `dtb-test-docs-nested` (`tests/test_opensearch_live.py`).
- **Requirement:** PRD-D25, PRD-D26.

### Sorting on the document `_id` is deprecated

- **What you see:** a sort on `_id` is accepted on a default cluster (`indices.id_field_data.enabled` is `true`),
  `desc` is the exact reverse of `asc`, and after it the nodes report field data held for `_id` (300 bytes on a
  5-document index, none before). The first such sort logs, on both versions: `[DEPRECATION][o.o.d.i.m.IdFieldMapper]
  Loading the fielddata on the _id field is deprecated and will be removed in future versions. If you require sorting
  or aggregating on this field you should also include the id in the body of your documents, and map this field as a
  keyword field that has [doc_values] enabled`. So the library does not let `_id` be the `unique_key`, nor a column
  be ordered by it: a public name must not rest on a feature the current release says it will remove.
- **What to do:** copy the id into a `keyword` field of the documents at ingest (OpenSearch's own advice) and name that
  column as the key. A declared `Column('_id')` still shows the id (it reads `hit['_id']`, which needs no field data)
  but is neither searchable nor orderable.
- **How it is known:** MEASURED on OpenSearch 3.10.0 and 2.19.7 on a CI index of 5 documents, recorded with #96
  (commit 557168a, 2026-11-23; no CI run id was kept): the default setting, the accepted sort and its exact reverse,
  the 300 bytes of field data, and the deprecation line in the server's log.
- **Requirement:** PRD-D11.

### Every index of a pattern must map the key

- **What you see:** over a pattern or an alias, an index that does not map the key's field (for a `text+keyword` key,
  its `.keyword` sub-field) fails every search on its shards, and the answer raises `PartialResultError`: OpenSearch
  answers `No mapping found for [...] in order to sort on`. An empty index a rollover creates before its first document
  is such an index when no index template maps the field. The same holds for an ordered number column declared without
  `number=` (INFERRED: its sort names no `unmapped_type` either; not run). Any other sorted field that an index does not map sorts that index's documents as having no value: the
  sort names `unmapped_type` for it, and not for the key, so that documents without a key fail loudly instead of
  being paged in an order left to chance.
- **What to do:** map the key in every index, best through the index template the pattern's indices are created from;
  declare `number=` on a number column. `check_mapping` names each index that does not map the key.
- **How it is known:** MEASURED by `tests/test_opensearch_live.py` on OpenSearch 3.10.0 and 2.19.7 in CI, over the
  indices `dtb-test-docs` and `dtb-test-docs-lines`, the second of which maps only `id` and `secret`
  (`test_a_key_an_index_does_not_map_fails_every_search`, and the order on the other fields in
  `test_an_order_on_a_field_an_index_does_not_map_puts_its_documents_with_those_without_a_value`).
- **Requirement:** PRD-O2, PRD-O3.

### The lowest number of a `long` or an `unsigned_long` field sorts among the missing values

- **What you see:** on a column declared `number='unsigned_long'` the rows with 0 stand among the rows without a value,
  and on a `long` field those with -9223372036854775808. Both engines sort a missing value as the lowest number of the
  field's type. An `integer` field is asked for as a `long`, whose lowest number it cannot hold, so it is not hit.
- **What to do:** where 0 is a value that matters, map the field as a `long` if its numbers fit.
- **How it is known:** RUN 2026-12-27 on OpenSearch 3.10.0 and Elasticsearch 9.5.7 with an `unsigned_long` field of 0, 1,
  2^63 and 2^64 - 1 beside documents without one.
- **Requirement:** PRD-O2.

### A field of several values sorts by another value in each direction

- **What you see:** OpenSearch sorts a document whose sort field holds several values by its least value when the sort
  is ascending and by its greatest when it is descending (the default sort `mode`). So for such a field a descending
  order is not the exact reverse of the ascending one (PRD-O3 holds for fields of one value). A reversed last page
  (PRD-C10) names the `mode` of the direction it flips, so it shows the rows the ordinary page shows at that position.
- **Example:** in the live index of the tests, `label` holds several values in two documents. By their least values the
  ascending order is c3, d4, a1, e5, b2; by their greatest values the descending order is d4, a1, b2, e5, c3, not
  b2, e5, a1, d4, c3.
- **How it is known:** READ, not observed: derived from the test data and the documented default `mode`. Without the
  `mode`, `label` ascending at `start` 2, `length` 2 would show b2, a1 instead of a1, e5. The live test of SPEC-C10.3
  compares reversed pages with ordinary ones for keyword, `text+keyword`, integer, date and boolean sort fields on
  both servers (CI's `opensearch` job).
- **Requirement:** PRD-C10, PRD-O3.

### A shared `TotalCache` cannot tell two users of one client apart

This is a limit of the library, not of OpenSearch: the cache keeps a total under the `cache_namespace` of the call, the
index's name and the query, and it sees nothing else. Without a `cache_namespace` it keeps nothing.

- **What you see:** two users whose documents differ by document-level security share one cached `recordsTotal`
  when their requests are given one `cache_namespace`. Put the user or the role into it. An `OptionsCache` keys its lists the
  same way (PRD-C19), so it would show one user the values of another.
- **Example:** one `SearchTable` over `docs` with a cache and one name for all, used with one client that switches its
  credentials per request: the second user is answered the first user's total until the TTL ends.
- **How it is known:** read in the code (the key is built from the namespace, the index name and the
  query); not run on a server.
- **Requirement:** PRD-C15.

### The shard request cache answers a repeated option-list search until the index changes

- **What you see:** the search of the option lists (PRD-R8) has `size` 0, so OpenSearch's shard request cache keeps
  its answer, and a repeated list search takes about as long as the page's search. Without that cache it reads every
  document: 47 ms at 1 million documents and 176 ms at 10 million, against about 5 ms for the page. A refresh that
  changed the index empties the cache, and an index that takes writes refreshes every second by default, so its draws
  mostly read again; an `OptionsCache` (PRD-C19) keeps the lists whatever the index does.
- **How it is known:** MEASURED on OpenSearch 3.10.0, with the cache on and with `index.requests.cache.enable: false`
  ([decision 021](decisions/021-the-cost-of-the-option-lists.md)); that a refresh empties it is INFERRED from
  OpenSearch's documentation of the shard request cache, not run.
- **Requirement:** PRD-C19.

### A number outside the range of a wrongly declared field fails the request

This is a limit of the library, not of OpenSearch, which says clearly what it refuses. Declare the field's own kind and
it goes away (PRD-D23).

- **What you see:** every searchable number column declares its field's kind (PRD-D23), and the library answers a
  number that kind cannot hold with `invalid_number` before the query, with the range in the message and never the
  value. A kind that does not match the mapping, such as `IndexColumn('pages', type='number', number='double')` over an
  `integer` field, lets through a number the field refuses (`integer`, `long`, `unsigned_long`, `float`, `half_float`):
  the server refuses it with a 400, which reaches the application as the client's `RequestError`, not as
  `invalid_number`; a kind narrower than the field's (`integer` over a `long` field) refuses with `invalid_number` a
  number the field holds. A request does not read the mapping, so it cannot know the kind is wrong; the start-up check
  `check_mapping` finds it (PRD-D8). A `double` field
  took 255 digits, 1e308 and 2^64, and a `scaled_float` 255 digits and 1e300 (MEASURED 2026-11-25, CI run
  45639230811, decision 011); every other number the library sends is INFERRED to pass. Both kinds are checked only as every number
  column is: at most 255 characters (PRD-F14) and finite as a double (PRD-F25), except a `scaled_float` column that
  declares its `scaling_factor` (below).
- **Two answers are wrong without an error:** `-1` in a list (`multi_values`, ColumnControl's list) on an
  `unsigned_long` field declared another kind finds the document holding 2^64-1, which OpenSearch reads it as; and a
  number whose scaled value passes ±2^63 finds the document holding a `scaled_float`'s largest (or smallest) value
  (MEASURED 2026-11-29, decision 011). Declared `unsigned_long`, the first is refused. Declared
  `IndexColumn(..., number='scaled_float', scaling_factor=100)` with the mapping's factor, the second is refused too;
  without the factor it is not, since the factor is in the mapping, which neither a request nor the start-up check
  reads. Nothing fails.
- **`byte` and `short`:** OpenSearch refuses them only beyond an `integer`'s range and answers 128 on a `byte`, so a
  declared `byte` or `short` carries the `integer` bounds. SQL bounds a `SmallInteger` by 16 bits (PRD-F25) and refuses
  40000; OpenSearch answers 40000 on a `short`, and the library follows each engine.
- **Example:** `=` 18446744073709551616 on a column over an `integer` or a `long` field.
- **How it is known:** MEASURED 2026-11-22 and 2026-11-25 on OpenSearch 3.10.0 and 2.19.7
  (`docs/decisions/003-opensearch-number-ranges-and-fullwidth-marks.md`,
  `docs/decisions/011-opensearch-number-kinds.md`).
- **Requirement:** PRD-F25, PRD-E7, PRD-D23.

### A `double`, `float` or `half_float` field keeps -0.0 apart from 0.0; `float` and `half_float` round a tiny number

This is a rule of OpenSearch. The library sends `0`, as it does for `0`, for every number whose double is zero: one the
user writes as zero with a sign or a point (`-0.00`), and one too close to zero for a double (`-1e-400`, `-2e-324` round
to -0.0, as `1e-400` rounds to zero: "`= 1e-400` finds a row holding zero on MySQL and MariaDB" above). That is the rule
PRD-F25 states for OpenSearch: a whole number goes as written, and one with a point or an exponent as the nearest
double, as a SQL `Float` column compares it (SQLite too); a `Numeric` column compares exactly on PostgreSQL, which finds
no row for `= 1e-400` there (MySQL and MariaDB compare it as a float, INFERRED above). A number that is tiny only in the
format of a `float` or `half_float` field (`-1e-50` on a `float` field, `-1e-10` on a `half_float` one: nonzero doubles)
is sent as it is, and the field rounds it, with the results below. A `half_float` field reads a number as a 32-bit float
first and then rounds that to half, so a declared column refuses `65519.999` (the float 65520.0, which overflows half)
as `invalid_number`, where the server answers it with a 400.

- **What you see:** on a `double`, a `float` or a `half_float` field, -0.0 and 0.0 are two values in a `term`, `terms`
  and `range` query: `{"term": {"m": -0.0}}` does not find a document holding 0.0, and neither does
  `{"range": {"m": {"gte": -0.0, "lte": -0.0}}}`; a body sent with 0.0 finds it. A document holding -0.0 (measured on a
  `double` and a `float` field, INFERRED for a `half_float` one) is found by a body of -0.0, which the library sends for
  no number a user writes, and not by `= 0`, `= -0.00` or `= -1e-400`; `< 0` and `<= 0` find it, `>= 0` does not. A
  `float` field reads `-1e-50`, and a `half_float` field `-1e-10`, which the library sends as they are, as -0.0, so `=`
  with them finds a stored -0.0 there (INFERRED: no test stores one). A `long` or an `integer` field reads -0.0 as 0.
  That -0.0 sorts below 0.0 is INFERRED from the range results, not measured as an order. Sending `0` for `-1e-400`
  gives it the answers of the number zero, the nearest double and not the exact number: on a document holding 0.0, `=`,
  `<=`, a column search and a list entry now find it, where they found none (the exact answer), and `>` and `!=` no
  longer find it, where they did (the exact answer too). On a document holding -0.0, `=`, a column search, a list entry
  and `>=` no longer find it, `<` and `!=` now find it, and `between` and `!between` follow their bounds as `0` gives
  them. For `-0.00` nothing exact is lost: it is zero.
- **What a field does with a tiny number, or a -0.0, in a body:** against a document holding 0.0, take a number the
  field rounds to zero. In `=` and in a list, a tiny negative is read as -0.0 and finds nothing (the exact answer), and
  a tiny positive is read as 0.0 and finds the document (a false one: the field cannot tell it from zero). In a range, a
  `float` field rounds the bound to the nearest float first, so a tiny positive finds the document with `<=` and `>=`
  and not with `<` and `>`, where the exact answer is `<` and `<=`, and a `double` field, which rounds nothing, gives
  for the bodies -0.0 and 0.0 the cells a `float` field gives for -1e-50 and 1e-50; a `half_float` field rounds the
  bound in the direction of the range, so its ranges give the exact answer. The cells (`Y` finds the document):

  | field | number | `=`, list | `<` | `<=` | `>` | `>=` |
  |---|---|---|---|---|---|---|
  | `double` | -0.0 (the body for what `-1e-400` is as a double; the library sends `0`) | N | N | N | Y | Y |
  | `double` | 0.0 | Y | N | Y | N | Y |
  | `float` | -1e-50 | N | N | N | Y | Y |
  | `float` | 1e-50 | Y | N | Y | N | Y |
  | `half_float` | -1e-10 | N | N | N | Y | Y |
  | `half_float` | 1e-10 | Y | Y | Y | N | N |

  The exact answers for a tiny negative are N N N Y Y, and for a tiny positive N Y Y N N. The library sends such a
  number as it is on purpose (the field's own rounding gives the exact answer for a tiny negative, where `0` would give
  the false one), so a column over a `float` or `half_float` field gives the cells above whether it declares a kind or
  not.
- **A field compares the value it stores, not the document's source:** a document indexed with `1e-50` in a `float`
  field (`1e-10` in a `half_float` one) holds 0.0 in the field, while its source, which the row shows, keeps `1e-50`.
  So `= 1e-50` finds it and every document holding zero, `= 0` finds it too, and no query tells the two apart. This is
  not fixed, since a fix would trade one wrong answer for another: sending the format's smallest nonzero value in place
  of `1e-50` stops `=` finding a stored zero, but it stops `=` finding the document indexed as `1e-50` too, the row
  that shows that number (#226). A range sees the stored 0.0 too (INFERRED: `> 0` does not find that document, though
  its row shows `1e-50`; the measurement below ran `term` and `terms` only). To have such numbers found apart from
  zero, map the field as `double`, which keeps them.
- **Example:** a `double` field holding 0.0: `= -0.00`, `<= -0.00`, `= -1e-400` and `<= -1e-400` find it (they found
  nothing while the library sent -0.0, and `>` and `!=` with either found it, which they no longer do; for `-1e-400`
  that is the number zero, not the exact answer); a `double` field holding -0.0: `= 0` finds nothing. A `float` field
  holding 0.0: `= -1e-50` finds nothing, `= 1e-50` finds it.
- **How it is known:** MEASURED 2026-11-25 (by hand, no run id was kept) on OpenSearch 3.10.0 (Lucene 10.6.0) on a
  scratch index holding 0.0 and -0.0 in a `double` and a `float` field: `term` -0.0 finds only -0.0 and `term` 0.0 and 0
  only 0.0, on both fields; `range` `gte`/`lte` -0.0 only -0.0, `gte`/`lte` 0.0 only 0.0, `gt` -0.0 and `gte` 0.0 not
  -0.0, `lt` 0.0 and `lte` -0.0 -0.0 and not 0.0; on a `long` and an `integer` field holding 0, `term` -0.0 and `range`
  `gte`/`lte` -0.0 find it. MEASURED 2026-11-25 on 2.19.7 (by hand, no run id was kept), before the library sent `0` for
  `-1e-400`: `= -1e-400` and `<= -1e-400` missed a 0.0 on a `double` field, and `= -1e-400` found a stored -0.0.
  `test_minus_zero_finds_a_zero_on_a_double_field` (`tests/test_opensearch_live.py`, since replaced by
  `test_what_a_tiny_number_finds_of_a_zero_through_each_kind_of_field`, which has no `-0.00` row) failed for `=` and
  `<=` without the library's zero and passed with it, for `-0.00` (the passing half: CI run 45723829359 on dd3fd4e,
  2026-11-25 UTC, on both servers; no run id was kept for the failing half); `-1e-400` now sends the body of `0`
  (`test_a_number_whose_double_is_zero_sends_the_body_of_zero`). MEASURED by CI (runs 46093159275 on fbda0e1 and
  46093367670 on 3eccbcd, 2026-11-28 UTC) on 3.10.0 and 2.19.7: the table above, one query to the index per operation
  (`term`, `terms`, `lt`, `lte`, `gt`, `gte`) without the library, against a document holding 0.0 in each field. Run
  46093367670 also held the bodies -0.0 and 0.0 for the `float` and `half_float` fields, with the cells of the `double`
  rows, so a `half_float` field keeps them apart too. That test is not kept: a measurement is a record here, and the
  library's answers for the same numbers are pinned through the public API by
  `test_what_a_tiny_number_finds_of_a_zero_through_each_kind_of_field`, which gives the cells above (a number whose
  double is zero as the row of 0.0, a nonzero one as its own row): MEASURED 2026-11-28 UTC, CI (run 46095780308), the
  `opensearch` jobs on 3.10.0 and 2.19.7, all 13 cases (the `-0.00` and `1e-400` ones, which send `0` too, and `-1e-400`
  on the `float` field, which has the answers of `1e-50` there, are dropped since). That run holds `=`, a list, `<`,
  `<=`, `>` and `>=` of `-1e-400` too; the results for `between` and `!between` of it are INFERRED from the `term` and
  `range` measurements above. CI's first live run of the float-field rows (run 45737687250, 2026-11-26 UTC) had found
  `=` and `<=` with `-1e-50` on a `float` field, and with `-1e-10` on a `half_float` field, missing a 0.0: that was the
  exact answer. `!=` is the complement of `=` by construction (INFERRED). MEASURED 2026-11-28 UTC, CI (run 46091503895),
  the `opensearch` jobs on 3.10.0 and 2.19.7, against a `half_float` field: `= 65519.999` is refused by the server with
  a 400 (`[half_float] supports only finite values, but got [65520.0]`) where the library sent it. With the library
  refusing it, the `half_float-through-float` pair of `NUMBER_EDGES` (`65519.99` answered, `65519.999` refused before
  the query and a `RequestError` through a column declared `double`,
  `test_a_declared_kind_refuses_where_the_server_does_and_answers_where_it_answers`) is MEASURED 2026-11-28 UTC, CI (run
  46094665855), the `opensearch` jobs on 3.10.0 and 2.19.7: it passes on both. The source against the stored value is
  MEASURED 2026-11-29 (by hand on a local server, no run id) on 3.10.0 and 2.19.7, with raw queries, on a scratch
  index with a `float` and a `half_float` field, holding one document of 0.0 in both fields and one indexed with `1e-50`
  in the `float` field and `1e-10` in the `half_float` one: the second keeps them in its source and holds 0.0 in both
  fields (`docvalue_fields`); `term` and `terms` with `1e-50` on the `float` field and `1e-10` on the `half_float` one
  find both documents, and with each field's smallest positive value (`1.401298464324817e-45` on `float`,
  `5.960464477539063e-08` on `half_float`) neither. On a `double` field holding 0.0, `1e-50` and `1e-10` in three
  documents, the same day and servers, each value is kept in the field, and `term` and `terms` with each of the three
  find its document only.
- **Requirement:** PRD-F25, PRD-D23.

### A boolean field is a boolean column only when it is declared boolean

A column is a string column unless it is declared, because a request does not read the mapping (PRD-D8); the start-up
check `check_mapping` finds such a column.

- **What you see:** a column over a `boolean` field, declared as a string or as `IndexColumn(..., text='keyword')`,
  matches nothing on `=` (a string column queries a `.keyword` subfield the field lacks) or, for a keyword column,
  fails the request with the client's `RequestError` for a term other than `true` or `false`.
- **What to do:** declare the column `Column('active', type='boolean')`. `1` and `0` are then read as `true` and
  `false`, and any other word is refused with `invalid_filter` (PRD-F43).
- **How it is known:** pinned by `tests/test_opensearch_live.py`, which CI's `opensearch` job runs on a live cluster.
- **Requirement:** PRD-D8, PRD-F43.

### A wildcard field sorts wrongly, and a string field that is not indexed finds no substring

- **What you see:**
  - A keyword column on a `wildcard` field answers every search as on a `keyword` field. Sorted descending on
    OpenSearch 3.10.0, its rows come back in ascending order, with no error. On 2.19.7 a sort on it fails unless the
    field has `doc_values: true`.
  - A string column on a `keyword` field mapped `index: false`, with doc values, finds nothing for the global
    search, a column search, `contains`, `starts` and `ends`, with no error; `=`, `!=` and lists answer. A `keyword`
    field with neither an index nor doc values fails every filter with the client's `RequestError`, except `null`,
    which finds every document; a `text` field mapped `index: false` fails every search the same way.
  - A number, date or boolean field mapped `index: false`, with doc values (their default), answers every filter
    and order from them.
- **What to do:** declare a column on a `wildcard` field `IndexColumn(..., text='keyword', orderable=False)`, and do
  not make it the key. Declare a string column on a field that is not indexed `searchable=False`, or index the field.
  The start-up check `check_mapping` reports both.
- **How it is known:** MEASURED 2026-11-30 on OpenSearch 3.10.0 and 2.19.7
  (`docs/decisions/013-the-mapping-check.md`), and pinned by `tests/test_opensearch_live.py`, which CI's `opensearch`
  job runs on both.
- **Requirement:** PRD-D8.

### A date or number field takes part in the global search unless it is declared

A column is a string column unless it is declared, because a request does not read the mapping (PRD-D8; the start-up
check `check_mapping` finds such a column), and the
global search puts a string column's text on its field.

- **What you see:** a column over a `date` field, declared as a plain `Column('created')`, sends the search text to
  that field as a `match_phrase`. The server refuses it with a 400 (it failed to parse the date field), which reaches
  the application as the client's `RequestError`, for any global search text. A column over a number field declared
  the same way is expected to fail alike.
- **Example:** the global search `apple` over a table that declares `Column('created')` on a `date` field.
- **What to do:** declare every date and number column `Column('created', type='date')` or
  `IndexColumn('pages', type='number', number='integer')`. A declared date or number column takes no part in the global search (see
  [The global search skips number and date columns](#the-global-search-skips-number-and-date-columns)).
- **How it is known:** date: pinned by `tests/test_opensearch_live.py` (an undeclared column over a `date` field raises
  `RequestError`; the declared case is `test_the_global_search`, whose table declares `created` a date), which CI's
  `opensearch` job runs on a live cluster; the same failure was seen on OpenSearch 3.10.0 in an adopter trial. The
  query the library sends was recorded: a `match_phrase` on the field. Number: read from the same query, not run.
- **Requirement:** PRD-D8, PRD-F32.

### A text field mapped without positions refuses a phrase

A word on analysed text is a `match_phrase`, which needs the token positions the default mapping stores.

- **What you see:** a `text` field mapped with `index_options` below `positions` (`docs` or `freqs`) makes the server
  refuse the search, which reaches the application as the client's `RequestError`.
- **Example:** a column over a `text` field with `"index_options": "freqs"`, searched for any word.
- **How it is known:** documented, not run, and not a default mapping: OpenSearch's page on `index_options` says
  `positions` is required for phrase queries, that `freqs` does not support them, and that a `text` field is indexed
  with `positions` by default (https://docs.opensearch.org/latest/mappings/mapping-parameters/index-options/, opened
  2026-11-23).
- **Requirement:** PRD-F11.

### A character that a normalizer folds to `*`, `?` or `\` can be searched as a wildcard

A keyword field with a normalizer that folds to ASCII (`asciifolding`) turns some characters into `*`, `?` or `\`,
in what it stores and in a search pattern, where they are then the pattern's own syntax. No request reads the
mapping, and the start-up check does not see a normalizer (`_field_caps` does not report it). The library sends a substring search (the global search, a column search, `contains`, `starts`, `ends`
and their negations) with a character whose compatibility form (NFKC or NFKD) is `*`, `?` or `\`, such as the
fullwidth `＊` (U+FF0A) or the small `﹖` (U+FE56), or that `asciifolding` makes `*` (the low asterisk `⁎`, U+204E,
and the asterisk operator `∗`, U+2217), in a form the server reads as that character, so it finds the rows holding
the ASCII or the other character there. The set is computed from Unicode, not listed. Another symbol, such as `™`,
`…` or `’`, keeps its `wildcard`. What is left is a limit of the library.

- **What you see:**
  - A character the normalizer turns into several, as `⁇` (U+2047) into `??`, matches too much in a substring
    search. No form of query measured is right for it.
  - A search with such a character folds letters as a regular expression does, which from OpenSearch 3.1 on
    is a little more than other searches fold: `k` beside such a mark also finds the Kelvin sign. Not measured for
    these values; `docs/decisions/001-opensearch-case-folding-beyond-ascii.md` holds the measurement for others.
- **Example:** on such a field holding `axyb`, `a⁇b` and `a??b`, a search for `a⁇b` finds all three.
- **How it is known:** MEASURED 2026-11-22 on OpenSearch 3.10.0 and 2.19.7
  (`docs/decisions/003-opensearch-number-ranges-and-fullwidth-marks.md`) for the fullwidth marks, which the live
  tests also check on both servers; the other characters take the same form of query. The second point is read in
  the code, not run on a server.
- **Requirement:** PRD-F9.

### OpenSearch's default limit of fields caps the searchable columns before the budget does

- **What you see:** an index takes 1,000 fields by default (`index.mapping.total_fields.limit`), and a text+keyword
  field is two of them (the field and its multi-field). A table of searchable columns on distinct fields therefore
  reaches that limit, about 500 text+keyword columns, before the budget of 960 conditions. OpenSearch also takes at most
  1,024 clauses in one search (`indices.query.bool.max_clause_count`) and counts a word on a text+keyword column as two and a phrase as one for each of its words, so more than 512 words on such columns are over it, within the budget.
  The library answers what the cluster refuses for it with `request_too_large`, as a request over the budget. Elasticsearch 9 sets its limit by its memory (3,449 on a small server).
- **Example:** the live test of the budget reads 960 columns that name one field, so it does not try the field limit.
- **How it is known:** the clause limit MEASURED 2026-11-22 on OpenSearch 3.10.0 and 2.19.7
  (`docs/decisions/005-the-largest-request-the-bounds-allow.md`), and that it counts through every `bool` MEASURED 2026-12-24 on 3.10.0: 512 words passed, 520 did not; the field limit: documented, not run.
- **Requirement:** PRD-C17.

### OpenSearch 3.0 and 2.19 fold ASCII letters only, and 2.19 is slow on long exact matches

The library is built for OpenSearch 3.1 and later. CI runs the live tests on 3.10.0 and on 2.19.7, and they pass on
both. OpenSearch before 2.19 is not tested. The suite also passed once on each of 3.0.0 to 3.9.0.

- **What you see:** on 3.0 and 2.19 a substring search and an exact match fold ASCII letters only, so `äpf` and `=`
  `äpfel` find `ÄPFEL` from 3.1 on and not before; the whole word `äpfel` on an analysed field finds it on every
  version. 2.19 is also slow on case-insensitive exact matches of long values, with the same answers. A column
  declared `fold_case=False` sends its exact matches plain and gives up the fold for them. The rule is in
  [Types and matching](rules.md#types-and-matching).
- **Example:** a list of 256 values of 255 ASCII letters took 2.5 and 3.8 s in two runs on 2.19.7, and 0.16 and
  0.20 s on 3.10.0; one such value, 14 ms and 1 ms. The same list declared `fold_case=False` took 2 ms.
- **How it is known:** MEASURED 2026-11-21 in CI on the twelve servers 2.19.7, 3.0.0 and 3.1.0 to 3.10.0 (the suite
  passed once on 3.0.0 to 3.9.0, run 44952673787), and by the live tests on 3.10.0 and 2.19.7 on every CI run
  (`docs/decisions/001-opensearch-case-folding-beyond-ascii.md`).
- **Requirement:** PRD-F9, PRD-Q14.

### The fold of letters outside ASCII costs a regular-expression query

- **What you see:** a value with a cased letter outside ASCII is sent as a regular-expression query, which costs more
  than the term query that does not fold such letters.
- **Example:** on 3.10.0 a list of 256 such values of 255 letters took 0.37 s, against 0.06 s as term queries; a
  global search of 16 such words took 166 ms, against 111 ms as wildcards. On 2.19.7 the list took 2.8 s as regular
  expressions and 2.7 s as terms. (All figures: 512 MB of heap, about 2,000 documents on one shard, the least of 5
  runs: the cost of the query, not of a large index.)
- **How it is known:** MEASURED 2026-11-21 in CI
  (`docs/decisions/001-opensearch-case-folding-beyond-ascii.md`).
- **Requirement:** PRD-F9.

### A substring search needs a cluster that allows expensive queries

- **What you see:** a substring search is a wildcard or regular-expression query, and so is an exact match whose
  value has a cased character outside ASCII (on a column that folds, up to 255 code points). The cluster must allow
  them (`search.allow_expensive_queries`, on by default), and `index.max_regex_length` (1,000 by default, counted in
  UTF-16 units) must not be set under a regular expression's length, which is up to 768. A cluster that refuses the
  query raises, as any server failure does. This holds on every version, 3.0 and 2.19 included.
- **Example:** with `search.allow_expensive_queries` off, the cluster refuses a `contains` search and an exact match
  whose value has a cased character outside ASCII.
- **How it is known:** MEASURED 2026-11-21 in CI: the setting off refuses both kinds on 2.19.7 and 3.10.0, and
  `index.max_regex_length` counts UTF-16 units (run 44944336174); a pattern of 768 units is answered on all twelve
  servers (run 44952673787). `docs/decisions/001-opensearch-case-folding-beyond-ascii.md`.
- **Requirement:** PRD-F9.

### Some values fold ASCII letters only on every version

- **What you see:** a value without a cased character outside ASCII folds ASCII letters only: `k` does not find the
  Kelvin sign, `s` not the long s, and a substring or an exact match with `i` does not find a dotted capital `İ`
  (the analysed word does). A value longer than 255 code points folds ASCII letters only too. This holds on every
  version, 3.0 and 2.19 included. The rule is in [Types and matching](rules.md#types-and-matching).
- **Example:** a column holding the Kelvin sign: the search `k` finds no row.
- **How it is known:** the Kelvin sign, the long s and `İ`: MEASURED 2026-11-21 in CI on 2.19.7, 3.0.0 and 3.10.0
  (run 44944069007). A value over 255 code points: READ, it is sent as the `term` or `wildcard` that does not fold
  beyond ASCII (decision 001, "A value longer than 255 code points").
  `docs/decisions/001-opensearch-case-folding-beyond-ascii.md`.
- **Requirement:** PRD-F9.

### A normalizer that rewrites a character into punctuation can fail a search

- **What you see:** on a keyword field with such a normalizer (`asciifolding` does it to `⒜`, `⑴`, `⁇`), a value that
  holds a cased character outside ASCII and such a character can fail, miss its own row or match other rows. A
  `lowercase` normalizer is not affected. The entry "A character that a normalizer folds to `*`, `?` or `\` can be
  searched as a wildcard", above, says which characters folded to `*`, `?` or `\` a search still reads as a wildcard.
- **Example:** on an `asciifolding` field, `=` with `Ä⒜b` fails, and `=` with `Ä⑴b` and with `Ä⁇b` miss their own
  row and find others.
- **How it is known:** MEASURED 2026-11-21 on OpenSearch 2.19.7 and 3.10.0 (runs 44952007115 and 44952673787,
  `docs/decisions/001-opensearch-case-folding-beyond-ascii.md`).
- **Requirement:** PRD-F9.

### A normalizer that trims keeps a space at the end of an open search

- **What you see:** on a keyword field with a `trim` normalizer, a search text with a cased character outside ASCII
  and a space at its start or end finds fewer rows than the same text without the space: the space is kept where the
  search is open (`contains`, a global or column search, `starts` with a space at the end, `ends` with one at the
  start). An exact match, and the anchored end of `starts` and `ends`, are trimmed as the field is.
- **Example:** `Müller ` with the space finds only values that hold `Müller ` followed by more text; in the
  measurement `contains` with `ä ` found one row where the plain query found five.
- **How it is known:** MEASURED 2026-11-21 on OpenSearch 2.19.7 and 3.10.0 (runs 44952007115 and 44952673787,
  `docs/decisions/001-opensearch-case-folding-beyond-ascii.md`).
- **Requirement:** PRD-F9.

### A stored empty string is not an empty value

- **What you see:** "empty" is a missing field on OpenSearch, so `null` does not find a stored `""` and `!null` does;
  on SQL a column that stores text is empty when it holds NULL or `''`. The rule is in
  [the OpenSearch notes](rules.md#opensearch) ("A stored empty string").
- **Example:** a document whose `author` is `""` beside one with no `author`: `null` finds only the second.
- **How it is known:** MEASURED, pinned by `tests/test_opensearch_live.py`
  (`test_a_stored_empty_text_is_not_a_missing_field`), which CI's `opensearch` job runs on 3.10.0 and 2.19.7.
- **Requirement:** PRD-F26.

### A text that stands for a missing value stays a value: there is no expression source

- **What you see:** a load that writes a text such as `NULL` or `-` for what is missing leaves a keyword value, and
  `null` does not find it, `!null` does, and the cell shows the text. On SQL the source of a column can be an
  expression that turns the text into NULL ([the recipe](rules.md#sql), "A text that stands for a missing
  value").
  OpenSearch has no expression source: a `SearchTable` reads the stored field as it is.
- **What to do:** leave the field out when indexing. An ingest pipeline with a `remove` processor whose `if` tests for
  the sentinel does it for new documents; documents already indexed hold the text until they are reindexed through the
  same pipeline, which is a reindex of the existing data. The library changes no mapping and no document.
- **Example:** a document whose `author` is `"NULL"` beside one with no `author`: `null` finds only the second, until
  the first is indexed without the field.
- **How it is known:** INFERRED from the rule of PRD-F26 and the pinned behaviour above (`null` is a missing field); the
  pipeline was not run for this note. No search-time alternative is promised.
- **Requirement:** PRD-F26.

### The global search skips number and date columns

- **What you see:** on OpenSearch the global search leaves out a number or a date column, because a number or a date
  cannot be matched as text without a script. On SQL they take part, as text. The rule is in
  [Types and matching](rules.md#types-and-matching).
- **Example:** a number column holding 17: the global search `7` finds the row on SQL and no row on OpenSearch.
- **How it is known:** SQL: pinned by `tests/test_sql.py` (`test_the_global_search_matches_a_number_by_its_text`),
  which every SQL job of CI runs. OpenSearch: pinned by `tests/test_opensearch.py`
  (`test_the_global_search_fits_each_string_mapping_and_skips_numbers_and_dates`), which checks the query the library
  sends through a recording client; no live test runs it.
- **Requirement:** PRD-F23, PRD-F32.

### A column search on a number or a date column takes one term

- **What you see:** an OpenSearch column search on a number column takes one number and matches it exactly, and one on
  a date column takes one date term (`YYYY`, `YYYY-MM` or a day); several words, `!` or quotes are refused with
  `invalid_number` or `invalid_date` (PRD-F33, PRD-F34 hold the rule). On SQL the same search is a smart search of
  the number's or the date's text.
- **Example:** `12` on a number column finds the rows holding 12 on OpenSearch, and also 120 and 312 on SQL; `12 13`
  is `invalid_number` on OpenSearch. `2026-07` finds July 2026 on both, and `!2026-07` is `invalid_date` on OpenSearch.
- **How it is known:** OpenSearch: MEASURED, pinned by `tests/test_opensearch_live.py` (`test_a_column_search`, a number
  matched exactly, a month and a year on a date column), which CI's `opensearch` job runs, and the refusals by
  `tests/test_opensearch.py` (`test_a_column_search_a_number_or_date_column_cannot_read_has_its_code`) through a
  recording client. SQL: the text of a number is pinned by `test_a_column_search_on_a_number_or_a_date_reads_its_text`
  in `tests/test_sql.py`.
- **Requirement:** PRD-F22, PRD-F23, PRD-F33, PRD-F34.

### A page in the middle of a large result is refused

- **What you see:** OpenSearch reads at most `max_result_window` rows from the start of a search, 10,000 by default,
  so a page in the middle of a larger result is refused with `page_out_of_range` and the real counts, where SQL
  serves every page. The rule is in [the OpenSearch notes](rules.md#opensearch) ("Paging past the window").
- **Example:** 50,000 matching documents, `start` 20,000: `page_out_of_range`, with `recordsTotal` and
  `recordsFiltered`; the last page of the same result is answered.
- **How it is known:** the library's refusal and the reversed last page are pinned by `tests/test_opensearch_live.py`
  (`test_the_counts_before_a_refusal_are_the_ones_the_search_reports`,
  `test_a_page_read_by_the_reversed_sort_is_the_page_the_ordinary_way_gives`), which CI's `opensearch` job runs with a
  small window given to the table, so the cluster's own limit is never reached. The default of 10,000 is documented,
  not run: "Default is 10000", and the setting limits `from` + `size`
  (https://docs.opensearch.org/latest/install-and-configure/configuring-opensearch/index-settings/, opened
  2026-11-23). A table window above the index's own setting is not run.
- **Requirement:** PRD-C12.

### A text-only column cannot be ordered, and answers some conditions only

- **What you see:** a column over an analysed `text` field with no `keyword` subfield (declared `text='text'`) has no
  whole string, so it cannot be ordered and it refuses `=`, `starts`, `ends` and the other conditions that need one,
  where SQL orders and answers every condition. The rule is in [the OpenSearch notes](rules.md#opensearch)
  ("A column of analysed text only").
- **Example:** `=` `red fox` on a column declared `text='text'` is `invalid_filter`; `contains` `red fox` is
  answered.
- **How it is known:** pinned by `tests/test_opensearch.py` through a recording client
  (`test_an_order_on_analysed_text_is_refused_or_skipped_as_the_request_marks_it`,
  `test_analysed_text_declared_orderable_is_a_schema_error`,
  `test_a_condition_that_needs_a_whole_string_is_refused_on_analysed_text`,
  `test_analysed_text_still_answers_words_contains_null_and_an_empty_list`); not run against a server here.
- **Requirement:** PRD-O5, PRD-D19.

### A word on analysed text is a phrase of its tokens

- **What you see:** on an analysed column, text or `text+keyword`, a word the analyser splits also matches as a phrase
  of its tokens, and `!` excludes it; on a text-only column a word is an analysed match, so `red` does not find
  `reddish`. SQL matches substrings only. What the analyser drops, such as quote marks, `%`, `*`, `?`, a leading `-`
  and padding, does not tell rows apart either: `-red` also finds `red`, and `50%` finds `50 plum`. A keyword column
  tells them apart. The rule is in [the OpenSearch notes](rules.md#opensearch) ("Analysed text").
- **Example:** `a-b` finds `a b` and `!a-b` leaves it out; `a` alone is not found by `a-b`.
- **How it is known:** MEASURED, pinned by `tests/test_opensearch_live.py`
  (`test_a_word_the_analyser_splits_is_a_phrase_of_its_tokens`,
  `test_what_the_analyser_drops_does_not_tell_rows_apart_on_text_and_keyword` and, for the keyword column that does tell
  them apart, `test_what_an_analyser_drops_tells_rows_apart_on_a_keyword_column`), which CI's `opensearch` job runs on
  3.10.0 and 2.19.7.
- **Requirement:** PRD-F11.

### The first scores of a fresh OpenSearch 3.10 node can differ in the seventh decimal

- **What you see:** nothing on a page. After a node starts, the score of a document in a search by meaning can differ from the one the same request gives later, by at
  most 1.3e-7 where it was seen: at 64 dimensions under Lucene's `hnsw`, for the first of 400 repeats of one of 30 queries. No page, no order and no
  `distance_column` value changed, over any query.
- **What to do:** nothing. An application that compares raw scores of its own searches rounds them.
- **How it is known:** MEASURED 2026-12-23 on 3.10.0, freshly started three times: 4,000 documents, 30 queries, with and without a filter, 400 repeats in the first run,
  each answer compared with the first as text. At 768 dimensions, under `faiss`, and on 2.19.7 every score repeated. Other sizes and 3.x releases were not run.
- **Requirement:** PRD-F49, PRD-O10.

### OpenSearch 3.10 counts too few rows for "not empty" on a text field

- **What you see:** a filter for "not empty" (`!null`), alone on a column of analysed text, can answer too small a `recordsFiltered` where
  some values hold no word, as `-` or `!!`. The rows on the page are right, but the pages past the count cannot be reached. Of six documents
  with `open`, `-`, `-`, none, `!!` and `x` the page shows five rows and the count says 2. It is the server's own count: its `exists` query
  alone gives the same total. "Empty" (`null`) counts right.
- **What to do:** in a new index map the field as `keyword`, or as `text` with `"norms": false`: both count right. Or leave the field out of a
  document rather than write a placeholder of signs alone.
- **How it is known:** RUN 2026-12-29 with the library and with plain requests: 3.10.0 counts 2, 2.19.7 and Elasticsearch 9.5.7 count 5. Other
  3.x releases were not run.
- **Requirement:** PRD-C2.

### Amazon OpenSearch Service: the version it reports and its replicas

- **What you see:** nothing is known to answer wrongly. A domain in compatibility mode reports version 7.10, so `check_vector_search` with `nested_vectors` logs its WARNING of a server
  before 3.5.0 whatever the domain runs. On instances of the OR1, OR2 and OM2 families a replica copies segments from the primary and can be behind it, so two
  requests can see different documents just after a write.
- **What to do:** turn compatibility mode off once no client needs it. On those instances allow for the delay between a write and a
  request that must show it.
- **How it is known:** READ 2026-12-23 in Amazon's documentation; no managed service was run.
- **Requirement:** PRD-D26.

## Elasticsearch

The OpenSearch backend answers Elasticsearch through elasticsearch-py, with the same `SearchTable` and `IndexColumn`
(`datatables_backend.elasticsearch` offers them under that name, the same objects). Every entry under
[OpenSearch](#opensearch) holds for Elasticsearch too, unless an entry below says otherwise. CI's `elasticsearch` job
runs `tests/test_opensearch_live.py`, `tests/test_reference_opensearch.py` and `tests/test_sveltedt_fixtures.py` on
Elasticsearch 9.5.7 with elasticsearch-py 9.6.2 and on 8.19.26 with the newest 8.x client (8.19.3 on 2026-12-16),
security off. The measurements below are of those releases, MEASURED 2026-12-16 unless an entry says otherwise. The
log events `opensearch_answer_partial`, `opensearch_answer_unverifiable` and `opensearch_answer_no_shard` fire for
Elasticsearch too, under those names.

### An 8.x server needs elasticsearch-py 8

- **What you see:** elasticsearch-py 9 fails on an Elasticsearch 8 server: the first request is answered 400. The client
  sends `compatible-with=9` (READ, elasticsearch-py 9.6.2's `_sync/client/_base.py`), which an 8.x server does not
  serve (INFERRED from the 400). elasticsearch-py 8.19 answers both 8.19 and 9.x. The `elasticsearch`
  extra installs the newest client, 9 today.
- **What to do:** on an 8.x server, pin the client: `pip install 'datatables-backend[elasticsearch]' 'elasticsearch<9'`
  (`elasticsearch[async]<9` for the async client). Elasticsearch before 8.19 is not tested.
- **How it is known:** MEASURED 2026-12-16 on dtb-vm: client 9.6.2 against 8.19.26 fails every test at the first index
  creation (`BadRequestError(400)`); client 8.19.0 passes the live suite on 8.19.26 and on 9.5.7 (466 tests each).
  CI's 8.19.26 leg runs client 8.x and checks it.
- **Requirement:** PRD-L1, PRD-Q2.

### A number outside the range of a wrongly declared field finds nothing

This is the [OpenSearch entry](#a-number-outside-the-range-of-a-wrongly-declared-field-fails-the-request) with
Elasticsearch's answers. The library refuses the same numbers with the right kind declared.

- **What you see:** a column whose declared kind does not match the field, such as `double` over an `integer` field,
  sends a number the field cannot hold; Elasticsearch answers it with no row and no error, where OpenSearch fails the
  request with a 400. A 255-digit number on a `float` field finds nothing the same way. `-1` in a list on an
  `unsigned_long` field declared another kind finds nothing, where OpenSearch finds the document holding 2^64-1.
- **What to do:** declare the field's own kind (PRD-D23); the start-up check `check_mapping` finds a wrong one.
- **How it is known:** pinned by `tests/test_opensearch_live.py` (SPEC-L1.6), which CI's `elasticsearch` job runs on
  9.5.7 and 8.19.26.
- **Requirement:** PRD-F25, PRD-D23.

### A wildcard field sorts right, and a keyword field that is not indexed is searched from its doc values

This is the [OpenSearch entry](#a-wildcard-field-sorts-wrongly-and-a-string-field-that-is-not-indexed-finds-no-substring)
with Elasticsearch's answers.

- **What you see:**
  - A `wildcard` field sorts right in both directions, so `check_mapping` lets an orderable column and the key sort
    by one when the answer comes from Elasticsearch (it reads the `x-elastic-product` header elasticsearch-py checks).
    A `wildcard` field still takes no `doc_values` parameter: its doc values are always on. An option list
    (`options=True`) on one is still refused, as its counts are not tested on Elasticsearch.
  - A `keyword` field mapped `index: false` answers `contains`, `starts` and `ends` from its doc values, so it finds
    what an indexed field finds, and `check_mapping` lets a searchable column read it (`_field_caps` calls it
    searchable). Such a search reads the doc values of every document: it costs a scan of the index.
- **What to do:** nothing for the sort. Index a `keyword` field that is searched often by substring. A proxy that
  drops the `x-elastic-product` header, or a client wrapper that returns plain dicts, makes the check read the answer
  as OpenSearch's: it then refuses a sort on a `wildcard` field. An unindexed `keyword` still fits: the check reads
  whether it is searchable from `_field_caps`, which says it is on Elasticsearch, header or not.
- **How it is known:** pinned by `tests/test_opensearch_live.py` (SPEC-L1.3, SPEC-L1.7), which CI's `elasticsearch`
  job runs on 9.5.7 and 8.19.26. The cost of the scan: INFERRED, not measured.
- **Requirement:** PRD-D8.

### Elasticsearch 8.19 folds ASCII letters only

- **What you see:** as on OpenSearch 3.0 and 2.19, Elasticsearch 8.19 folds ASCII letters only in a substring search
  and an exact match, so `äpf` and `=` `äpfel` do not find `ÄPFEL`; Elasticsearch 9 folds them, as OpenSearch 3.1 does.
  The [OpenSearch entry](#opensearch-30-and-219-fold-ascii-letters-only-and-219-is-slow-on-long-exact-matches) gives
  the rule; how fast 8.19 is on long exact matches is not measured.
- **How it is known:** pinned by `tests/test_opensearch_live.py`, which CI's `elasticsearch` job runs on 9.5.7 and
  8.19.26. 9.0 to 9.4: INFERRED to fold as 9.5.7 does, not run.
- **Requirement:** PRD-F9.

### The start-up check needs a privilege to read field types

- **What you see:** `check_mapping` calls `_field_caps`, which Elasticsearch allows a user with the index privilege
  `view_index_metadata` or `read` on the index. Without one the server answers 403, and the check returns
  `False` and logs `datatables_mapping_not_checked`, as on OpenSearch; its message names `view_index_metadata or
  read`, because the refusal came through elasticsearch-py. Elasticsearch's 403 carries no `x-elastic-product`
  header, so the header does not decide which privilege the message names.
- **How it is known:** MEASURED 2026-12-17 on 9.5.7 with security on, through elasticsearch-py 9.6.2, a one-off run
  outside CI (CI runs with security off): a user whose role holds only `monitor` on the index gets 403
  `security_exception` without `x-elastic-product` (which the 200 answers carry), and the check returns `False` and
  logs the message above; a user holding only `view_index_metadata`, or only `read`, gets `True`. The privileges are
  also those of the "Required privileges" of Elasticsearch's field capabilities API page (READ 2026-12-16,
  https://www.elastic.co/docs/api/doc/elasticsearch/operation/operation-field-caps). The 403 path and its message:
  pinned by `tests/test_opensearch_mapping.py` (SPEC-L1.8).
- **Requirement:** PRD-D8.

### A search by meaning is a top-level `knn`, and `dot_product` takes unit-length vectors only

- **What you see:** with a query vector (PRD-F49) the draw is a top-level `knn` whose `k` and `num_candidates` are
  one number, what each shard searches ([the entry below](#elasticsearch-scores-many-neighbours-again-and-can-miss-the-nearest-under-a-far-filter)).
  One number, because `rescore_vector` counts by `num_candidates` in a top-level `knn` of 8.19 to 9.2 and by `k` from 9.3 on (READ in
  `KnnSearchBuilder`). `hits.total` reports `k`, so the count is the hits' number, as on OpenSearch. A
  `dense_vector` under `dot_product` takes unit-length vectors only, indexed and queried: Elasticsearch refuses a query
  vector of another length with its own error, which the library does not check before, since a request reads no
  mapping, and which an exact answer under a filter does not meet, as its script checks no length (READ in Elasticsearch 8.19.0, not run); `max_inner_product` has no such rule and ranks by the same product. `cosine` is the default similarity of a
  float field, and `index: true` its default. `bfloat16` (9.3) stores floats of less precision and is taken as
  `float`; `byte` and `bit` are findings of `check_vector_search`. Its 403 names `view_index_metadata`.
- **What to do:** declare `distance='inner_product'` for `max_inner_product` or `dot_product`, and under `dot_product`
  pass a normalised vector; run `check_vector_search` at start-up.
- **How it is known:** MEASURED in decision 029's spike on Elasticsearch 9.5.7 with the default `bbq_hnsw` at 768
  dimensions, `num_candidates` below `k` refused, `hits.total` of `k`
  ([the section](decisions/029-search-by-meaning.md#opensearch-and-elasticsearch)). CI's Elasticsearch legs (9.5.7,
  8.19.26) run the draw, a filter inside it, a client order and the check on `dtb-test-docs-vector`. The `dot_product`
  rule, the defaults, `bfloat16` and the privilege are READ 2026-12-20 from Elasticsearch's `dense_vector` page and
  the get field mapping API reference; that `bfloat16` takes a query vector of floats is INFERRED, not run.
- **Requirement:** PRD-D25, PRD-F49, PRD-C21.

### Elasticsearch scores many neighbours again, and can miss the nearest under a far filter

- **What you see:** the time, and under a filter that leaves more than `max_exact_rows` documents (10,000 by default), lying far from the query, a full page
  that misses many of the true nearest, with the WARNING `datatables_nearest_rows_approximate` unless the table sets the number; and so at any size, with nothing logged, on a table that sets `candidates` and not `max_exact_rows`. At or below it a request with a
  filter counts the documents with a vector and scores each by a script, so its nearest are exact. Elasticsearch's default mappings search rounded vectors, so a draw's `k` and `num_candidates` are
  six times `top_k` and at least 2,000 (or `candidates`), and `rescore_vector` has as many scored again from the stored floats.
- **Example:** 140,416 abstracts of 768 dimensions, one shard, merged into one segment: the share of the true nearest `top_k`
  on the page, on the mean and at worst, and the median time, up to 2.6.0 and since 2.7.0.

| Elasticsearch, mapping | `top_k` | a category, 2.6.0 | since 2.7.0 | no filter, 2.6.0 | since 2.7.0 |
|---|---|---|---|---|---|
| 9.5.7, `bbq_hnsw` (its default without an Enterprise licence) | 10 | 89%, 50%, 5 ms | 99.7%, 90%, 8 ms | 96%, 70%, 4 ms | 100%, 100%, 8 ms |
| | 100 | 92%, 68%, 6 ms | 98.5%, 92%, 8 ms | 97%, 79%, 5 ms | 99.8%, 99%, 8 ms |
| 8.19.26, `int8_hnsw` (its default) | 10 | 83%, 60%, 8 ms | 100%, 100%, 25 ms | 90%, 60%, 5 ms | 100%, 100%, 13 ms |
| | 100 | 86%, 69%, 11 ms | 100%, 100%, 27 ms | 91%, 56%, 6 ms | 100%, 100%, 14 ms |

- **What stays above `max_exact_rows`:** a filter that keeps the documents farthest from each query. Of the nearest 10, merged, on the mean and at worst:

| the documents kept | 9.5.7, 2.6.0 | since 2.7.0 | `candidates=10_000` | 8.19.26, 2.6.0 | since 2.7.0 | `candidates=10_000` |
|---|---|---|---|---|---|---|
| the farthest 95% | 3%, 0% | 52%, 30% | 94%, 60% | 11%, 0% | 90%, 70% | 99%, 90% |
| the farthest 70% | 0%, 0% | 23%, 0% | 66%, 30% | 4%, 0% | 67%, 50% | 92%, 80% |

  With `max_exact_rows` above what the filter leaves, each document is scored: 100% and 100% of the nearest 10 under the farthest 95%, and 99% and 90% under
  the farthest 70%, on both versions (in 4 of the 30 queries one document of the 10 differed from the reference's, where the 10th and 11th distances were within 5e-7 of each other: a tie
  in single precision); and 100% and 100% under the farthest 5% (7,021 documents, which the default covers), where the `knn` search found 56% and 30%
  on 9.5.7 and 91% and 70% on 8.19.26.
- **What an exact answer costs** depends on whether the server's memory holds the full vectors. Over these 140,416 documents (0.43 GB of vectors) it does:
  133,395 of them took 58 ms on 8.19.26 and 36 ms on 9.5.7, the count with them, beside 27 and 7 ms for the `knn` search. Over 1,000,000 documents (3.1 GB of vectors) on 8.19.26 in 8 GB,
  4 GB of them Java's heap, it does not (INFERRED from the times), `top_k` 100, the median and the 95th percentile in ms:

| Documents that match | `knn`, one request at a time | counted, each scored | `knn`, 20 at once | counted, each scored |
|---|---|---|---|---|
| 10,000 | 284, 493 | 261, 649 | 1,386, 2,821 | 780, 1,376 |
| 50,000 | 189, 453 | 633, 955 | 1,464, 3,022 | 1,512, 2,132 |
| 100,000 | 241, 429 | 753, 1,139 | 1,719, 3,846 | 2,129, 7,875 |
| 200,000 | 194, 354 | 1,002, 1,193 | 900, 2,587 | 1,872, 13,891 |
| 500,000 | 280, 436 | 1,130, 1,348 | 509, 4,881 | 4,778, **44,477** |

  Just after the file cache was dropped, 500,000 took 4.8 to 5.7 s, and the `knn` search 0.1 s. So a large `max_exact_rows` on a server short of memory makes
  every user wait. The one-at-a-time column adds the median and the 95th percentile of the count (3 and 3 to 12 ms) to the score's.
- **Whether your vectors fit in memory:** a full vector is 4 bytes a dimension, so they take 4 × dimensions × documents on each copy, and Elasticsearch reads them
  through the machine's file cache, which is what the heap and everything else leave free. Of the two sizes run, 0.43 GB fitted beside a heap of 4 GB in 8 GB and
  3.1 GB did not; nothing between was run, and there is no rule here to go by. Time it instead: your own requests under your broadest usual filter,
  as many at once as you expect, with `max_exact_rows` set and without, before you raise it in production.
- **What it costs** where memory does not hold the vectors: over 1,000,000 documents on 8.19.26 in 8 GB, 42 to 85 ms at a
  `top_k` of 10, 35 to 53 ms more than the request of 2.6.0, and 72 to 90 ms at 100, 47 to 62 ms more; on an `hnsw` mapping over the 140,416 abstracts, where nothing is scored again, 2 to 23 ms more on 8.19.26 and 1 to 5 on 9.5.7. `candidates` asks for fewer
  ([what each number gives](usage.md#how-many-neighbours-to-ask-for)).
- **What to do:** nothing for ordinary filters. Where a filter that lies far from the query leaves more than 10,000 documents, set `max_exact_rows` above their number if memory
  holds the vectors. `max_exact_rows=10_000` accepts the approximate answers above it and ends the WARNING. Where memory does not hold them raise `candidates` (with `max_exact_rows=10_000` beside it, as
  `candidates` alone also ends the exact answers below that number), up to 10,000, which took 14 to 58 ms on these abstracts,
  or, where memory allows it, map the field `index_options: {"type": "hnsw"}`, which rounds nothing. It is no cure either: over 3,370 synthetic
  documents so mapped, under a filter that left out the 50 beside the query, 8.19.26 found none of the nearest 10 at 2,000 and all at 10,000. On the abstracts, with the library's own number, it
  kept, of the nearest 10 on the mean and at worst: on 8.19.26 98% and 90% (the farthest 95%) and 99% and 90% (the farthest 70%); on 9.5.7,
  as indexed, in several segments, 83% and 60%, and 82% and 20%, and merged into one 74% and 40%, and all.
- **How it is known:** MEASURED 2026-12-23 ([decision 042](decisions/042-the-neighbours-a-search-engine-is-asked-for.md)); pinned by
  `tests/test_opensearch_live.py` on `dtb-test-docs-vector-far` and `dtb-test-docs-vector-quantized`, where the request of 2.6.0
  finds none of the 10 nearest. Elasticsearch 9.0 to 9.4 were not run. The 1,000,000 documents were timed on a machine under other load (a load average of 7), 12 requests a
  figure one at a time, so a 95th percentile is about the slowest, and 60 at 20 at once. Those of `knn` are higher than in the 2.7.0 runs, for that load. The count of nested vectors,
  which is an aggregation over every one the filter leaves and stops at no bound, was not timed.
- **Requirement:** PRD-D25, PRD-C21.

### A nested vector field is searched by its path

- **What you see:** a document's vectors in a `nested` field are searched by the top-level `knn` on the field's path
  (`chunks.embedding`), which ranks each document by its nearest vector and takes the filters on the document's own
  fields inside it. With `nested_vectors` a request with a filter counts the nested vectors, and at or below `max_exact_rows` of them scores each
  ([the entry above](#elasticsearch-scores-many-neighbours-again-and-can-miss-the-nearest-under-a-far-filter)); `check_vector_search` logs a WARNING when it
  contradicts the mapping (PRD-D26). Where the field is a plain object the count finds no nested vector, and the `knn` search answers; of several indices of which one maps a plain object and another a nested field, Elasticsearch fails the one's shards
  in either search, with a filter or without, and `fetch` raises `PartialResultError`, as in 2.7.0: map the field alike. `k` counts documents, each once, and a draw holds `top_k` of them whenever that
  many match. With three chunks of 768 dimensions a document a draw kept 98.8% or more of the
  true nearest 10 and 100 on the mean, and 95% at worst, on both versions.
- **What to do:** declare `nested_vectors` for a nested vector field, so the declaration fits the mapping on either
  engine.
- **How it is known:** MEASURED on 9.5.7 and 8.19.26 with the data set of the OpenSearch entry above, 2026-12-20
  (#601), the shares on 2026-12-23 over 46,757 documents (decision 042). At 32 dimensions, before the draw scored its neighbours again,
  8.19.26's `int8_hnsw` kept 0.81 to 0.91; that size was not run again. CI's
  Elasticsearch legs run the nested draw and the check on `dtb-test-docs-nested`, and the two mappings together with `dtb-test-docs-nested-plain`.
- **Requirement:** PRD-D25, PRD-D26.

### Not tested: security, Serverless, Elastic Cloud and cross-cluster search

- **What you see:** nothing is known to differ, and nothing is run in CI, beyond the one-off run of the start-up
  check's 403 above. CI's clusters have security off, run one node and
  are no Serverless or Elastic Cloud deployment. A cross-cluster answer that reports a remote cluster failed,
  answered in part or still running (`_clusters.failed`, `partial`, `running`), or fewer clusters `successful` than
  its `total`, is partial and raises `PartialResultError`, as a skipped one does on both servers (READ,
  `_opensearch/clients.py`'s `lost_clusters`; pinned by `tests/test_opensearch.py` with a recorded answer).
- **How it is known:** unknown, beyond the recorded answer.
- **Requirement:** PRD-L1, PRD-E9.

## MongoDB

`MongoTable` (`datatables_backend.mongodb`) answers from a collection through PyMongo's own sync and async clients.
A collection has no schema, so each column's declared `type` decides how it is compared, a string when none is
declared. CI's `mongodb` job runs `tests/test_mongodb_live.py` and `tests/test_reference_mongodb.py` on MongoDB 9.0.9
and 8.0.40; the measurements below are of those releases, MEASURED 2026-12-17 (on dtb-vm with PyMongo 4.20.3, then
in CI) unless an entry says otherwise.

### An order by 32 columns or more is refused

- **What you see:** MongoDB sorts by at most 32 fields, and the unique key is one of them. A request that orders by 32
  columns or more of a table is answered with `request_too_large`, where MongoDB raises "too many compound keys".
  DataTables sends so many only where a user adds each column to the order; set `orderable=False` on
  columns nobody sorts by.
- **How it is known:** MEASURED 2026-12-25 on 8.0.40: 31 columns are answered, 32 are not.
- **Requirement:** PRD-C17.

### A search folds letters by simple case folding

- **What you see:** a substring search and an exact match ignore case through the regular expression's `i` option,
  which folds letters outside ASCII one letter at a time: `É` finds `é`, `k` finds the Kelvin sign and `s` the long
  s. It does not fold one letter into several (`ss` does not find `ß`), and `i` does not find a dotted capital `İ`.
  SQLite, OpenSearch before 3.1 and Elasticsearch 8.19 fold ASCII letters only; OpenSearch from 3.1 on does not fold
  the Kelvin sign or the long s in a value without a cased character outside ASCII (its entries above).
- **How it is known:** MEASURED, pinned by `tests/test_mongodb_live.py`
  (`test_a_search_folds_letters_by_simple_case_folding`, SPEC-M1.16).
- **Requirement:** PRD-F9.

### A substring search reads every document

- **What you see:** a word of a search, `contains`, `starts`, `ends` and an exact match on a column that folds are each
  a case-insensitive regular expression, which no ordinary index serves efficiently, so each one scans the documents
  the other conditions leave (the collection, under no other condition). MongoDB Search (`$search`) is not
  used: it is a separate process with other matching rules (PRD-M1).
- **What to do:** limit the documents with `base_filter` or `scope` on indexed fields; declare a column that the
  client only filters by exact values `fold_case=False`, which sends a plain `$eq` an index serves.
- **How it is known:** documented, not run: MongoDB's `$regex` page says a case-insensitive expression and one that
  is not a prefix expression cannot use an index efficiently
  (https://www.mongodb.com/docs/manual/reference/operator/query/regex/, opened 2026-12-17). A request of the 960
  conditions PRD-C17 allows (255 code points each, half of them negated) encodes to 539 KB and counted 200,000
  documents in 0.01 to 0.02 s on both versions, as its first condition fails fast (MEASURED, a scratch run).
- **Requirement:** PRD-M1, PRD-C17.

### A field of ObjectIds is shown but not searched or listed

- **What you see:** a string column over a field that holds ObjectIds (`_id`, or a reference such as `owner_id`) shows
  each as its text and sorts by the field, where MongoDB orders types first (an ObjectId after every string, before a
  date). Searching it and listing it are not supported: its text conditions are regular expressions, which MongoDB
  matches against strings only, and its SearchPanes, ColumnControl and SearchBuilder lists read strings only, so the
  ObjectIds are not found and not listed, while a string of the same hex is.
- **What to do:** for an exact match, give the column the hook
  `search_value=lambda text: ObjectId(text) if ObjectId.is_valid(text) else None`. The search box calls it for each word
  typed too, where `ObjectId` alone would raise and fail the request; or store the field's text in a string field of its own and declare the column on that field.
- **How it is known:** MEASURED in CI, pinned by `tests/test_mongodb_live.py`
  (`test_a_string_column_over_object_ids_shows_and_sorts_them_and_no_text_condition_or_list_reads_them`,
  SPEC-M1.24; #526).
- **Requirement:** PRD-M1.

### A double and a Decimal128 of the same text are different numbers

- **What you see:** a field may hold numbers of several BSON types. MongoDB compares them as numbers, so an int 1, a
  double 1.0 and a Decimal128 `1` are equal, but a double 1.01 is not the Decimal128 `1.01` (the double is slightly
  larger). The library compares a fraction, or a whole number beyond 64 bits, with a field's ints, longs and
  Decimal128s exactly and with its doubles as the nearest double, so `= 1.01` finds both, and
  `= 12345678901234567.89` finds the Decimal128 `12345678901234567.89` but neither the Decimal128 nor the int
  12345678901234568 that its nearest double equals. A
  list shows numbers of one text as one entry (SPEC-M1.11).
- **How it is known:** MEASURED, pinned by `tests/test_mongodb_live.py`
  (`test_a_fraction_finds_its_double_and_its_decimal128_and_nothing_it_only_rounds_to`, SPEC-M1.17) and by the
  reference property on a Decimal128 column; the nearest-double case was found by that property.
- **Requirement:** PRD-F25.

### A field that holds an array is not supported unless its column is declared `many=True`

- **What you see:** the library's own limit, for a column not declared `many=True`: a filter on a field that holds an
  array matches its elements one by one,
  so a document can match `=` `x` and `=` `y` at once; a list leaves such a document out, also one reached through an
  array of sub-documents (`a.b` where `a` is an array); and an order puts an empty array before a missing value and a
  non-empty one by its least element ascending. An order by two such fields that both hold an array in one document fails with
  `cannot sort with keys that are parallel arrays`, which any client can ask for: declare all but one of them `orderable=False`.
- **What to do:** declare a field of several values `Column(..., many=True)` (PRD-D24): any element then matches, a
  range holds on one element (through `$elemMatch`, beside the same bounds on a scalar, which `$elemMatch` does not
  match), "empty" is no element that is not empty, and the row value is a list. Such a column is not sorted by; its
  option lists unwind each document's distinct elements (`$setUnion` after a double is read as the decimal its
  `$toString` text names, so 1, 1.0 and a Decimal128 `1` are one element), and an entry counts documents; such a list
  took about 3.3 to 3.4 times as long as one of a column of one value (decision 025). A path
  through an array of sub-documents and an array of arrays stay unsupported.
- **How it is known:** MEASURED, pinned by `tests/test_mongodb_live.py`
  (`test_an_empty_array_sorts_before_a_missing_value`,
  `test_a_list_leaves_out_arrays_and_merges_a_number_of_three_types`, SPEC-M1.18, SPEC-M1.11; for `many=True`
  SPEC-D24.7 to SPEC-D24.11 and SPEC-D24.13 to SPEC-D24.17 on 9.0.9 and 8.0.40, MEASURED 2026-12-18 UTC).
- **Requirement:** PRD-O2, PRD-R8, PRD-D24.

### An index on a listed field does not serve its list

- **What you see:** a list (SearchPanes, ColumnControl, SearchBuilder) reads every document its clauses leave, with or
  without an index on the listed field: a list with no clause (no `base_filter`, `scope` or request filter) is read in
  the collection's natural order, as MongoDB's planner otherwise walked the whole index of the field and fetched every
  document through it: 4.5 times slower than the scan for the list's `aggregate` alone at 1 million documents. A list under a clause (a cascade's or a selection's counts, a
  `base_filter`, a `scope`) is planned by MongoDB, and an index on the clause's field makes it fast; an index on the
  listed field alone made it slower than no index at all.
- **What to do:** index the fields a page filters by (the `base_filter` and `scope` fields, and the SearchPanes fields
  a cascade selects in), and the fields it sorts by; an index on a listed field serves its filters and sorts, not its
  list. The `OptionsCache` (PRD-C19) keeps a list between draws.
- **How it is known:** MEASURED 2026-12-17 on MongoDB 9.0.9 at 1 and 10 million documents, pinned by `tests/test_mongodb_live.py`
  (`test_a_list_with_no_clause_reads_the_collection_and_not_the_index_of_its_field`)
  (`docs/decisions/025-the-cost-of-mongodb.md`, #478).
- **Requirement:** PRD-R8, PRD-C19.

### A number's search text is `$toString`'s, and a search of it reads every document

- **What you see:** a number or a date column takes part in the global and column searches as its text, as on SQL
  (PRD-F23): `7` finds 7, 17 and a double 7.0. A double is written as Python's `repr` writes it, a whole one without
  `.0` (`-0`), with an exponent from a magnitude of 1e16 up and below 1e-4 (`1e+16`, `1e-05`), but `NaN`, `Infinity`
  and `-Infinity` for Python's `nan`, `inf` and `-inf`. A Decimal128 is written as stored, its trailing zeros and its
  exponent kept: `12.50`, and `1E+3`, which `1000` does not find. A date is its UTC day, `YYYY-MM-DD`; one after 9999-12-31 is searched as that day (PRD-F24), and one
  before 0001-01-01 has no text. A value of another type in a number or a date field (a string, an array, a
  sub-document) has no text either, so a word does not find it and a negated word keeps it.
- **What it costs:** the text is computed for every document the other conditions leave, and no index serves it.
  At 1 and 10 million documents a global search for a word of digits over two number columns and a date column took
  about 3 times as long as one over the string columns alone, and a column search on a number 6 times as long as the
  exact match an index served before; a word that no number or date can hold (`bravo`) is not tested against them and
  costs what it did (`docs/decisions/025-the-cost-of-mongodb.md`).
- **What to do:** for an exact, indexed match on a number or a date, filter by SearchBuilder `=`, a SearchPanes
  selection or a `multi_values` list; limit the documents with `base_filter` or `scope` on indexed fields.
- **How it is known:** MEASURED 2026-12-18 (UTC) on 9.0.9 and 8.0.40, pinned by `tests/test_mongodb_live.py`
  (SPEC-M1.19 to SPEC-M1.23) and by the reference property (SPEC-M1.14); unguarded, `$dateToString` fails the whole query on a
  year outside 0 to 9999, and `$toString` on an array on 8.0.40.
- **Requirement:** PRD-F23, PRD-F24.

### A collection's default collation decides an exact match that does not fold

- **What you see:** a collection created with a case-insensitive default collation makes a plain comparison ignore
  case: a column declared `fold_case=False` and a SearchPanes selection find `abc` and `ABC` alike, and a list groups
  them as one entry, named by one of the values. A search folds either way, as its regular expression
  ignores the collation. The library sends no collation of its own, so the collection's applies to every comparison,
  group and order, as a SQL column's collation does.
- **How it is known:** MEASURED, pinned by `tests/test_mongodb_live.py`
  (`test_a_collections_collation_decides_an_exact_match_that_does_not_fold`, SPEC-M1.18).
- **Requirement:** PRD-D21, PRD-F47.

### A ranked key is matched in the type it is passed in

- **What you see:** a field declares no type, so each key of a ranked list (PRD-F48) is sent as it is: a list of
  `int`s against a key field that holds text answers no row and raises nothing, where SQL raises `TypeError` for a key
  of another kind than its column. Text of 24 hex digits is the exception: it also matches the `ObjectId` of that
  text, which a row shows as that text, so the ids an app took from the rows match; a row holding the text and one
  holding the `ObjectId` each rank at the first place of a key that matches them. A UUID passed as text matches only
  text, where SQL reads it as a UUID. An `int` matches every number MongoDB finds equal to it (the
  double 5.0 and the Decimal128 `5` for 5), and those rows rank at its place too. Under a collection's case-insensitive
  default collation a key matches a row whose key is in another case, and that row comes after every ranked row
  (PRD-O9), and so does a document whose key field holds an array, which MongoDB matches by an element (an array is
  not supported in a key field). The ranking compares the key a row holds as PyMongo decodes it, so a list is refused
  (`ValueError`) for a database whose codec options hold a `TypeDecoder` or a `document_class` other than `dict`,
  `SON`, `OrderedDict` and `RawBSONDocument`, either of which may turn the key into a value of the app's own.
- **What to do:** pass each key as the rows carry it: an `int` for a field of numbers (`int(key)` for a whole double
  or `Decimal128`), the text or the `ObjectId` for a field of ObjectIds, a `uuid.UUID` for a field of UUIDs, which the
  client encodes only under a `uuidRepresentation`. With type decoders or a document class of your own, pass the
  request a database without them, such as
  `database.with_options(codec_options=database.codec_options.with_options(type_registry=TypeRegistry()))`; its rows
  show an `ObjectId` as its text and a `Decimal128` as a `Decimal`, as a decoder of those types would.
- **How it is known:** MEASURED 2026-12-20 in CI on 9.0.9 and 8.0.40 (PR #562) by `tests/test_mongodb_live.py`: each
  BSON type a key field holds
  (`test_every_kind_of_key_ranks_its_rows_in_the_lists_order_or_is_refused_before_any_command`), a field of mixed
  types (`test_a_hex_key_and_a_whole_number_rank_every_row_mongodb_finds_equal_at_the_first_place_holding_it`) and a
  case-insensitive collation (`test_a_row_a_collations_case_folding_matched_comes_after_every_ranked_row`). That a
  key of another kind matches no document is INFERRED from MongoDB's comparison, which finds values of two BSON types
  equal only among numbers.
- **Requirement:** PRD-F48, PRD-O9.

### A date is a BSON date

- **What you see:** a `date` column compares the field with BSON dates at UTC midnight; a date stored as a string is
  no date to it, so a date condition finds no such document, while it still shows in the row.
- **What to do:** store dates as BSON dates, or declare such a field a string column.
- **How it is known:** READ in `src/datatables_backend/_mongodb/query.py` (`_days_clause`).
- **Requirement:** PRD-F21.

### A view that repeats `_id` needs a unique key of its own

- **What you see:** the default tie-breaker is `_id`, which is unique in a collection; a view can repeat it (an
  `$unwind` gives each element the document's `_id`), and then rows that tie in the order may change pages.
- **What to do:** declare `unique_key` on a field the view makes unique.
- **How it is known:** MEASURED, a scratch run: a view with `$unwind` over two documents gave three rows, two with
  one `_id`.
- **Requirement:** PRD-D11, PRD-O3.

### Not tested: sharded clusters, sessions, Atlas and the compatible servers

- **What you see:** the tests run on a single server. A sharded cluster, a replica set, MongoDB Atlas and the servers
  that speak MongoDB's protocol (Amazon DocumentDB, Azure Cosmos DB, FerretDB) are not run, and `fetch` takes no
  session, so it runs outside a transaction. Motor is not supported: it is end of life, and PyMongo's own async
  client replaces it.
- **How it is known:** READ in `.github/workflows/ci.yml` (job `mongodb`, one server per leg), in the signatures of
  `fetch` and `fetch_sync` (no session) and in `pyproject.toml` (the `mongodb` extra installs PyMongo only).
- **Requirement:** PRD-M1.

## Every backend

### An exact match on a column that is not folded follows the collation or the mapping

- **What you see:** a column declared `fold_case=False`, or one with a `search_value` hook, is matched exactly as
  sent. The result follows the column's collation or the field's mapping, so the same request can match different
  rows on different databases. The rule is in [Types and matching](rules.md#types-and-matching) ("An exact match can
  be sent plain").
- **Example:** a column holding `Red`, `red` and `RED`, declared `fold_case=False`: `=` `red` finds one row under a
  case-sensitive collation (PostgreSQL's default) and all three under a case-insensitive one (MySQL's default
  `utf8mb4_0900_ai_ci`).
- **How it is known:** pinned under a case-sensitive collation by `tests/test_sql.py`
  (`test_an_exact_match_on_a_column_declared_without_the_fold_is_compared_as_sent`), which every SQL job of CI runs;
  the tests declare that collation on each engine, so they do not show the difference between engines. That
  `utf8mb4_0900_ai_ci` is case-insensitive is documented, not run: MySQL's manual says `_ci` in a collation name is
  case-insensitive and names `utf8mb4_0900_ai_ci` "explicitly case-insensitive and accent-insensitive"
  (https://dev.mysql.com/doc/refman/8.4/en/charset-collation-names.html, opened 2026-11-23).
- **Requirement:** PRD-D21, PRD-F9.

### Only the drivers that CI runs are tested

- **What you see:** the drivers and versions CI runs are listed in [the backend table](../README.md#backends); a
  driver or a MariaDB server not listed there is not run by this project.
- **Example:** the `mariadb` connector (`mariadb+mariadbconnector://`) is not run: SQLAlchemy has no async form of it,
  and the sync one needs MariaDB's C connector. MariaDB is run through pymysql, aiomysql and mysqlclient, with the
  `mariadb+pymysql`, `mariadb+aiomysql` and `mariadb+mysqldb` URLs, which make SQLAlchemy's dialect name `mariadb`;
  the `mysql+` URLs against a MariaDB server name it `mysql` and are not run. `mysqlclient` is run sync only, against
  MySQL 8.4 and MariaDB 12.3.
- **How it is known:** READ in `.github/workflows/ci.yml` (jobs `tests`, `postgresql`, `postgresql-psycopg2-asyncpg`,
  `mysql`, `mysql-mysqlclient`, `mariadb`, `mariadb-mysqlclient`, `duckdb`, `oracle`, `sqlserver`, `opensearch`,
  `elasticsearch`, `mongodb`).
- **Requirement:** PRD-Q2 (the database's own driver is the adopter's to install).

### A request for the keys of a graph reads every declared column

- **What you see:** the request that gives a graph its nodes ([the
  recipe](usage.md#the-tables-filters-decide-what-the-graph-shows)) reads every declared column of each row, though the
  graph uses the key alone. The figures are the cost of reading that many rows, to choose a cap by: a filter that
  matches as many rows as the cap is the dearest one answered with nodes, and above the cap no page is read, though the
  counts still go over every match. Over 100,000 rows of 12 columns, about 530 bytes a row as JSON, of which 41,059
  matched one SearchBuilder criterion, `fetch_sync` took (the median of 7 runs, the slowest in brackets):

  | Engine | 10 rows | 1,000 rows | 10,000 rows |
  |---|---|---|---|
  | SQLite 3.53.1 | 45 ms (63) | 49 ms (81) | 138 ms (208) |
  | DuckDB 2.0.1 | 7 ms (15) | 28 ms (56) | 118 ms (147) |
  | PostgreSQL 18.7 | 23 ms (24) | 24 ms (39) | 58 ms (73) |
  | MySQL 8.4.13 | 16 ms (17) | 20 ms (21) | 66 ms (68) |
  | MariaDB 12.3.3 | 19 ms (20) | 22 ms (25) | 69 ms (72) |
  | Oracle 23.26.4 | 11 ms (12) | 16 ms (18) | 74 ms (90) |
  | OpenSearch 3.10.0 | 5 ms (5) | 16 ms (17) | 123 ms (129) |
  | Elasticsearch 9.5.7 | 5 ms (5) | 16 ms (17) | 127 ms (130) |
  | MongoDB 9.0.9 | 29 ms (29) | 37 ms (37) | 109 ms (114) |

  With the same filter as a `scope`, 10,000 rows took 116 ms on SQLite and 112 ms on DuckDB, and a table that declares the
  key alone 69 and 39 ms; on the others, in the table's order, 68, 67, 66, 78, 122, 126 and 96 ms, and 47, 33, 32, 58, 89, 88 and 34 ms. Send the graph the keys, not the rows: 10,000 whole rows are 5.3 MB of JSON, and
  writing them took about 100 ms more.
- **How it is known:** MEASURED 2026-12-23 on a laptop (macOS, Python 3.14.7, SQLAlchemy 2.1.10) with database files on its disk,
  warm, while it ran much other work (a load average of 36 to 39), so the times are upper bounds. Each
  request was a page of that length out of the 41,059 matches, not one for all rows. The other servers ran the same day in containers on the same machine, at a load
  average of 6 to 7, so their figures are not to be compared with those of SQLite and DuckDB. SQL Server is not measured.
- **Requirement:** PRD-C6, PRD-P13.

### A scope over a stored selection costs less than the same keys as literals

- **What you see:** a page of 10 of the 100,000 rows of the entry above, under a `scope` that keeps the rows of a list
  of keys (the median of 7 runs of `fetch_sync`):

  | Engine | The scope | 257 keys | 4,000 keys | 10,000 keys |
  |---|---|---|---|---|
  | SQLite 3.53.1 | a subquery on a selection table | 2 ms | 9 ms | 16 ms |
  | SQLite 3.53.1 | the keys as literals | 2 ms | 17 ms | 39 ms |
  | DuckDB 2.0.1 | a subquery on a selection table | 24 ms | 23 ms | 22 ms |
  | DuckDB 2.0.1 | the keys as literals | 47 ms | 133 ms | 323 ms |
  | PostgreSQL 18.7 | a subquery on a selection table | 2 ms | 5 ms | 9 ms |
  | PostgreSQL 18.7 | the keys as literals | 3 ms | 28 ms | 61 ms |
  | MySQL 8.4.13 | a subquery on a selection table | 2 ms | 9 ms | 18 ms |
  | MySQL 8.4.13 | the keys as literals | 2 ms | 12 ms | 30 ms |
  | MariaDB 12.3.3 | a subquery on a selection table | 2 ms | 4 ms | 7 ms |
  | MariaDB 12.3.3 | the keys as literals | 2 ms | 12 ms | 29 ms |
  | Oracle 23.26.4 | a subquery on a selection table | 2 ms | 2 ms | 2 ms |
  | OpenSearch 3.10.0 | the keys in one `terms` query | 5 ms | 5 ms | 7 ms |
  | Elasticsearch 9.5.7 | the keys in one `terms` query | 4 ms | 4 ms | 6 ms |
  | MongoDB 9.0.9 | the keys in one `$in` | 2 ms | 5 ms | 10 ms |

  The subquery binds one value however many keys there are, where each literal is a parameter, of which SQL Server
  refuses more than 2,097 ([the entry](#a-statement-of-more-than-2097-parameters-is-refused)).
- **How it is known:** MEASURED 2026-12-23 in the run of the entry above; the time to store the selection is not in it. SQL Server
  is not measured, nor are literals on Oracle. That the subquery keeps the rows of 257 and of 4,000 keys is pinned by
  `test_a_scope_over_a_selection_table_keeps_the_rows_of_257_and_of_4000_keys` (`tests/test_sql_ranked.py`), which
  CI runs on every SQL database.
- **Requirement:** PRD-F31, PRD-C17.

### The library sets no timeout; each engine has its own

- **What you see:** the library's own limit: a slow query runs until the engine answers, unless the engine or the
  driver is set to stop it. When it is stopped, `fetch` raises (it is not a user error). How a page answers that is in
  [usage.md](usage.md#slow-queries-and-timeouts). A setting of the server's does not end the wait on a network that is
  dead: [what to add for each driver](usage.md#a-route-that-strangers-can-reach).

  | Engine | Setting | Unit | When it fires |
  |---|---|---|---|
  | PostgreSQL | `statement_timeout` (`SET`, `ALTER ROLE ... SET`, or the connection's `options`) | ms | SQLSTATE 57014: psycopg raises `QueryCanceled`, an `OperationalError`; asyncpg's `QueryCanceledError` reaches SQLAlchemy as its base `Error` |
  | MySQL | `max_execution_time` (session or global), or the `MAX_EXECUTION_TIME(N)` hint | ms | the statement is stopped with an error; it applies to `SELECT` only, which is all the library sends |
  | MariaDB | `max_statement_time` (session or global) | s | the statement is stopped with an error |
  | SQL Server | pyodbc's `Connection.timeout`, set on each new connection (SQLAlchemy's `connect` event) | s | `OperationalError` with SQLSTATE HYT00 or HYT01 |
  | Oracle | python-oracledb's `Connection.call_timeout`, set on each new connection (SQLAlchemy's `connect` event) | ms | `DatabaseError`; in thin mode the driver closes the connection (`DPY-4011`) |
  | DuckDB | none; `DuckDBPyConnection.interrupt()` from another thread stops the running query | | unknown: not run |
  | SQLite | none; a progress handler (`set_progress_handler` on each new connection) can stop a query | | `sqlite3.OperationalError: interrupted` |
  | OpenSearch, client | opensearch-py's `timeout` (default 10) | s | `ConnectionTimeout` |
  | OpenSearch, cluster | `search.default_search_timeout`; `search.cancel_after_time_interval` stops the request and cancels its tasks | time unit | a search that timed out answers with `timed_out: true` and part of the hits; `fetch` raises `PartialResultError` |
  | MongoDB | PyMongo's `timeoutMS` (on the client) or `with pymongo.timeout(seconds):` around `fetch` | ms or s | `ExecutionTimeout` when the server stops the operation, `NetworkTimeout` when the client does; both are `PyMongoError` |

- **Example:** on SQLite with 400,000 rows, a progress handler that stops a query after 10 ms made `fetch_sync` of a
  global search raise SQLAlchemy's `OperationalError` wrapping `sqlite3.OperationalError: interrupted`, after 0.01 s.
- **How it is known:** the SQLite row is MEASURED 2026-11-29 (SQLAlchemy 2.1.9, Python 3.14, a scratch run of
  `fetch_sync`). That psycopg's `QueryCanceled` is an `OperationalError` is READ in psycopg 3.3.9, and asyncpg's mapping
  in SQLAlchemy 2.1.9 (`dialects/postgresql/asyncpg.py`, `_asyncpg_error_translate`). That `fetch` raises
  `PartialResultError` for `timed_out: true` is READ in `src/datatables_backend/opensearch.py` (`partial_answer`) and
  pinned by `tests/test_opensearch.py` (SPEC-E9.4). The Oracle row is MEASURED 2026-12-16 (python-oracledb 26.2.0 thin
  mode, Oracle Database Free 23.26.4: `call_timeout = 200` stopped a two-second `DBMS_SESSION.SLEEP` after 0.4 s with
  `DPY-4011`). The MongoDB row is MEASURED 2026-12-17 on 9.0.9 and 8.0.40 with PyMongo 4.20.3: `pymongo.timeout(0.005)`
  around a scan of 200,000 documents raised `ExecutionTimeout` on one server and `NetworkTimeout` on the other. That
  DuckDB 2.0.1's connection has `interrupt` is READ (its Python package), not run. That
  opensearch-py's `timeout` defaults to 10 seconds and raises `ConnectionTimeout` is READ in opensearch-py 3.2.0
  (`connection/base.py`, `exceptions.py`). The rest is documented, not run:
  https://www.postgresql.org/docs/current/runtime-config-client.html (`statement_timeout`),
  https://dev.mysql.com/doc/refman/8.4/en/server-system-variables.html (`max_execution_time`),
  https://mariadb.com/docs/server/server-management/variables-and-modes/server-system-variables.md
  (`max_statement_time`), https://github.com/mkleehammer/pyodbc/wiki/Connection (`timeout`), and
  https://docs.opensearch.org/latest/install-and-configure/configuring-opensearch/search-settings/ and
  https://docs.opensearch.org/latest/api-reference/search-apis/search/ (`timed_out`), all opened 2026-11-29. What
  OpenSearch answers when `cancel_after_time_interval` cancels a request, and whether `search.default_search_timeout`
  applies to the count API, are unknown.
- **Requirement:** PRD-E9, PRD-E14.

### The largest request takes seconds to minutes on a large table

- **What you see:** the budget of 960 conditions (PRD-C17) bounds a request's size and not its time. One small request, under 60 KB, can keep a database busy for as long as this:

  | Request | SQLite, 100,000 rows | PostgreSQL, 200,000 | MongoDB, 100,000 | OpenSearch, 100,000 | Elasticsearch, 100,000 |
  |---|---|---|---|---|---|
  | 320 words of a letter or two over 3 columns | 11 s | 38 s | 53 s | 0.3 s | 0.6 s |
  | the same, each negated | 31 s | over 50 s | 71 s | refused | over 50 s |
  | 192 values of 255 characters | 0.3 s | 1.4 s | 0.8 s | 36 s | 49 s |

  With option lists it needs far fewer rows, as each list is counted by a query of its own: 16 words over 59 columns with `cascade` and 50 lists, a request of 7 KB, took MongoDB 48 s on 20,000 documents and SQLite 7 s on 2,000 rows.

- **What to do:** where people you do not trust reach the table, set the engine's time limit (the table above) and limit the requests of one user in your proxy or app. A time limit for a statement stops each of a request's statements, of which
  an answer with option lists has a few for each listed column.
- **PostgreSQL with a nondeterministic ICU collation** refuses `ILIKE` (seen on 18.7), so every "contains" search on such a column raises `NotSupportedError`. Give the table a source that reads the column under another collation,
  `select(people.c.id, people.c.name.collate('und-x-icu').label('name')).subquery()`, or declare the column `searchable=False`.
- **Unicode normalisation** of a stored text of tens of thousands of accent marks grows with the square of its length: `normalize()` in a PostgreSQL column expression took 12 s for one value of 50,000 marks and did not stop at
  `statement_timeout`, and a MongoDB collation with `normalization: true` 9 s for a pane selection of 256 values. Limit the length of the text people store.
- **How it is known:** MEASURED 2026-12-24 on shared small servers (PostgreSQL 18, MongoDB 8.0.40, OpenSearch 3.10.0, Elasticsearch 9.5.7), so roughly.
- **Requirement:** PRD-C17.

### A global search costs one condition per word and column, and the budget does not count what the adopter adds

- **What you see:** a request holds at most 960 conditions (PRD-C17): one word on one column, one list value and one
  range each count one, and a larger request is refused with `request_too_large`. A wide table's global search is the
  cost of words times the columns it covers. When nothing else is asked, the global search allows:

  | Words | 16 | 8 | 4 | 2 | 1 |
  |---|---|---|---|---|---|
  | Columns it covers | 60 | 120 | 240 | 480 | 960 |

  Every word of a column search, list value, range and criterion takes one from that. The columns are those that take
  part in the global search: declared searchable and searchable as text (a boolean is not, nor is a number or a date
  on OpenSearch). A hooked column counts one however many words the text holds. A `base_filter`, a `scope` and an
  expression column add to what the database receives and are stated here, not budgeted.
- **Example:** 16 words over a table of 61 searchable columns hold 976 conditions and are refused; 15 words hold 915.
- **How it is known:** the number is MEASURED (`docs/decisions/005-the-largest-request-the-bounds-allow.md`); the
  table is its arithmetic.
- **Requirement:** PRD-C17, PRD-E2.
