# Differences by backend

The library does not change how a database compares values: the declared type builds the filter, a date is matched by
day, text matches in any case, NULL is lowest and a descending order is the exact reverse. This page lists, by backend,
the cases where a backend cannot keep to one of these rules, each with its reason and a link to the rule or the engine
entry that explains it. [The PRD][prd] holds each as a requirement; its section 5 states every difference between the
backends, the smaller ones of each engine included (how a database spells a number, pads a string or stores a date
past 9999).

## Every backend

- The global search skips boolean columns ([the rule](rules.md#types-and-matching)).

## Search by meaning

- Only `SQLTable` on PostgreSQL with pgvector, `DjangoTable` over it, `SQLTable` on SQLite with the sqlite-vec
  extension, on DuckDB, on Oracle, on MariaDB and on SQL Server 2025, and `SearchTable` on OpenSearch and Elasticsearch run a search by meaning (`query_vector`), which is not in
  the `SyncTable` and `AsyncTable` Protocols. MongoDB has none: its `$vectorSearch` needs a separate search process and
  an index that names every filter field, and takes no text-contains filter. MySQL Community stores vectors but has no
  distance function, so MySQL stays refused, under the dialect name MariaDB shares
  ([the entry][databases-mariadb-name]). `DjangoTable` runs one on PostgreSQL alone.
- On SQLite every answer is exact, so `max_exact_rows` has no effect, and its cost is reading every row the filters
  leave: about 0.1 s a request at 100,000 rows of 768 dimensions and 1.2 s at 1,000,000, warm on a laptop; from a cold
  disk 2.7 s unfiltered at 1,000,000 rows, but up to 23 s when a filter leaves 30% of them and SQLite reads those rows
  through an index, in random order ([decision 030](decisions/030-search-by-meaning-on-sqlite.md#time)). A client's
  filter can cause that. A table larger than the app can afford to scan per request belongs on PostgreSQL with
  pgvector. Under child vectors the cost is every child row with a vector that the filters' rows have: 1.3 s
  unfiltered at 1,000,000 child rows, warm ([decision 031](decisions/031-child-vectors-and-full-text-on-sqlite.md#the-child-shape)).
  The extension is the app's to install and load on each connection ([the recipe][usage-sqlite-vec]); the
  vectors are a BLOB of float32 values, one per row or per child row (PRD-D26), and pgvector's `extension_schema`,
  `vector_type='halfvec'` and `inner_product` raise.
- On SQLite a stored value that is no vector of `dimensions` float32 values (another length, a number, a text that is
  no JSON array of `dimensions` numbers) fails every request whose filters keep its row, with the extension's own
  error: the column cannot declare its dimension as pgvector's does, and leaving the row out would hide the app's data
  mistake. A JSON array text of the right length is read as a vector. `check_vector_search` counts every value that is
  no BLOB of the right length, texts included, over the whole table.
- On DuckDB every answer is exact too, as DuckDB's `vss` index is experimental: `max_exact_rows` has no effect, and a
  request reads every row the filters leave, about 0.09 s warm at 1,000,000 rows of 768 dimensions on a laptop, 0.005 s
  under a filter that keeps 1 row in 50 ([decision 034](decisions/034-search-by-meaning-on-duckdb.md)). The vector
  column is any list or array of FLOAT or DOUBLE, computed in FLOAT; `extension_schema` and `vector_type='halfvec'`
  raise, and all three distances run. A stored value that is no vector of the declared length (a NULL element, a list
  of another length, a DOUBLE beyond FLOAT's range) fails every request whose filters keep its row with DuckDB's own
  error, which `check_vector_search` counts. Before DuckDB 2.0, a zero vector under cosine ranks as the farthest row
  instead of taking no part ([the entry][databases-duckdb-zero]). DuckDB's full-text index (`fts`) is a copy the app
  builds again after a change ([the entry][databases-duckdb-fts]).
- On Oracle every answer is exact too while `max_exact_rows` is unset, with any vector index on the column: an HNSW or
  IVF index serves a plain `FETCH FIRST` approximately, so the library writes `FETCH EXACT` ([the
  entry][databases-oracle-exact]). A `max_exact_rows` you set asks for the index above it, which without a filter can miss
  some of the nearest rows; under a filter every matching row is measured where the 1,000 rows nearest without it do not
  suffice, unlike on PostgreSQL ([side by side](usage.md#on-oracle), [decision
  041](decisions/041-the-vector-index-on-oracle.md)). An exact request reads every row the filters leave, about 0.94 s warm at 1,000,000 rows of 768 dimensions
  and 0.026 s under a filter that keeps 1 row in 50 through an index on its column
  ([decision 035](decisions/035-search-by-meaning-on-oracle.md)). The vector column is a dense `VECTOR` of FLOAT32
  values, fixed or flexible; another format (FLOAT64, INT8, BINARY), a sparse column, and a stored value of another
  length or format fail with Oracle's own error, which `check_vector_search` reports. It needs Oracle Database 23.4 or
  later (READ) and python-oracledb: SQLAlchemy's cx_Oracle dialect, `extension_schema` and `vector_type='halfvec'`
  raise. A query text's half is the app's callable, as everywhere; over an Oracle Text index, words joined by
  punctuation without a space are one phrase, a text of stopwords alone finds nothing, and a row is found from the
  index's next sync on ([the recipe and its limits][databases-oracle-text]).
- On MariaDB every answer is exact too: its vector index serves only a bare `ORDER BY` of the distance, which no
  statement of the library's is, and `max_exact_rows` has no effect. A request reads every row the filters leave:
  0.39 s warm at 100,000 rows of 768 dimensions on the default 128 MB buffer pool, 0.008 s under a filter that keeps 1
  row in 50 through an index on its column, and several seconds at a million (INFERRED)
  ([decision 037](decisions/037-search-by-meaning-on-mariadb.md)). That is no advice to answer a large table exact:
  under a filter MariaDB's index can fill the page with wrong rows, and nothing tells
  ([#692](https://github.com/hniedner/datatables-backend/issues/692)), so the library does not use it. There is no inner product, as MariaDB has no function for it:
  `distance='inner_product'` raises, as do `extension_schema` and `vector_type='halfvec'`. It needs MariaDB 11.7 or
  later ([the entry][databases-mariadb-version]), and SQLAlchemy cannot reflect a `VECTOR` column
  ([the entry][databases-mariadb-vector]). A zero vector under cosine comes back from MariaDB as 0.0, the nearest
  distance; the library leaves its row out, as everywhere ([the entry][databases-mariadb-nan]).
- On SQL Server every answer is exact too: its vector index filters after its search, which cannot keep `top_k` rows
  under a filter ([decision 036](decisions/036-indexes-on-oracle-mariadb-and-sql-server.md)), so the library writes no
  statement for it, and `max_exact_rows` has no effect. A request reads every row the filters leave: 71 ms warm
  at 100,000 rows of 768 dimensions, 10 ms under a filter that keeps 1 row in 50 through an index on its
  column ([decision 038](decisions/038-search-by-meaning-on-sql-server.md)). A `VECTOR` holds at most 1,998 float32
  values, so a larger embedding (3,072 dimensions) raises, as do `extension_schema` and `vector_type='halfvec'`; a
  float16 column, a preview feature, is not supported (`check_vector_search` reports it). It needs SQL Server 2025
  ([the entry][databases-sqlserver-2022]); Azure SQL and SQL database in Fabric have vectors and are not
  refused, but CI does not run them.
- On the search engines the nearest documents are the engine's answer, but for a request with a filter on Elasticsearch that at most `max_exact_rows` documents
  match (10,000 by default), whose nearest documents are exact. On OpenSearch the library has no exact side, so a set `max_exact_rows` raises `SchemaError` for a
  request with a query vector. A draw asks the engine for many more neighbours than the page
  holds, OpenSearch for 10,000 under a filter and Elasticsearch for at least 2,000, so that a full page holds the true nearest; it can still miss some, with nothing logged
  ([the figures and the times][databases-far-filter-engines]). **On a disk-based field (`mode: on_disk`, or from OpenSearch 3.9 on a `compression_level` of `4x`
  or more) that can take many times longer**: set `candidates`
  ([the figures](usage.md#how-many-neighbours-to-ask-for)). **On Elasticsearch a full page can miss many of the true
  nearest under a filter that leaves more documents than `max_exact_rows`, lying far from the query**, with the WARNING
  `datatables_nearest_rows_approximate` unless you set the number: raise it where the server's memory holds the full vectors, and only there
  ([the entry][databases-elasticsearch-misses]). The request replaces an
  `oversample` the Elasticsearch mapping sets, a larger one included: where the mapping would have more vectors scored again, set
  `candidates` to that number, up to 10,000, and `max_exact_rows=10_000` beside it: `candidates` alone also ends the exact answers, at every size and with nothing logged. An answer of fewer than `top_k` documents is kept as found, with no
  error and no WARNING: without a count of the matching documents, which a nearest-documents search does not give
  ([decision 029](decisions/029-search-by-meaning.md#opensearch-and-elasticsearch)), a cut answer looks the same as
  fewer matches.
- On the search engines the nearest documents are found again by `_id`, which is unique per index only: over several indices
  whose `_id`s repeat, a document that shares a nearest one's `_id` and passes the request's filters can take its
  place on the page and in the counts, unnoticed (one outside the scope never does). Telling them apart needs the index
  in every query of the page, which this release does not send.
- On the search engines the mapping's space or similarity ranks the documents, but for Elasticsearch's exact answers, which the declared `distance` ranks: a
  `distance` the mapping contradicts goes unnoticed until `check_vector_search` runs, which raises for it.
- On Elasticsearch a `dot_product` field takes unit-length vectors only, and Elasticsearch refuses a query vector of
  another length with its own error, the one mistake the library leaves to the engine: a request reads no mapping, so
  the library cannot know the field's similarity per request. An exact answer does not refuse it, so the same vector can be answered under a filter and refused without one.
- The search keeps the nearest rows, not the matching ones: a row without a vector (not yet embedded) or with a zero
  vector under cosine, and on SQLite one with an element that is NaN, is left out even when it matches every filter, as it has no distance to rank it by, and
  `recordsFiltered` is never more than `top_k`, the most rows one request ranks.
- Above `max_exact_rows` matching rows (10,000 by default) the nearest rows of a request without a filter are the index's
  answer, because an exact answer measures every matching row and its cost grows with their number ([decision
  029](decisions/029-search-by-meaning.md)). It can miss some of the true nearest rows. **With a filter, an index alone can miss nearly all of them**, so
  on a table that leaves `max_exact_rows` unset PostgreSQL answers from the 1,000 rows nearest without the filter, and
  exactly where these do not hold `top_k` of the filter's, up to 500,000 matching rows ([decision
  039](decisions/039-a-filter-far-from-the-query.md)). So two filtered requests can differ much in time (about 15 ms or up to a second or so at 768 dimensions), and a
  filter can bring up a row that the unfiltered answer missed. A source that is no `Table` counts as filtered, as its SQL does not show whether
  it leaves rows out; `max_exact_rows=10_000` answers as 2.5.0 did. The index alone still answers a filtered request above 500,000 matching rows (logged as
  `datatables_nearest_rows_approximate`), above a `max_exact_rows` the table sets, and where the filter is inside a
  database view, which the library cannot see ([the entry][databases-far-filter]). An answer
  the index cut short keeps fewer rows. The rows can change when a filter takes the count across a bound, or when
  `top_k` changes. On pgvector 0.8.x with its iterative scan off, which managed services ship, an index's answer
  comes back short at the defaults (40 candidates for a `top_k` of 100, fewer under a filter), so such a request
  raises: the library sets no pgvector setting, which would change the app's own
  vector queries too, and the error names the setting where a short page would hide it
  ([the entry][databases-iterative-scan]).
- With SearchPanes' `cascade` or `viewTotal`, a count under a query vector is counted within the nearest rows, as
  every count is taken under the request's filters. Selecting the entry takes the nearest rows again under the new
  filter, so a count of 3 can be followed by up to `top_k` rows.
- With a query text beside the vector (PRD-F50), a row found by its words alone is kept, so a row without a vector
  can appear, and the two rankings are fused by rank, not by score: a row's place in each counts, its score in neither,
  since a distance and a full-text score have no common scale. A text alone ranks the rows by the full-text ranking alone, capped at `top_k` as a query vector's rows are,
  where the search box would filter them all; `MongoTable` has none. A
  text in a child table, a row scored by its best child (`child_text`), is read by `SQLTable` from one table
  (`ChildText`), by `DjangoTable` through a named reverse foreign key or many-to-many, and on the search engines the
  app's query is a `nested` one. `DjangoTable` reads its text children through the related model's default manager, so
  a manager that hides deleted rows hides them from the ranking, and its vector children from the related model's
  table, narrowed only by `nearest_child_filter`, as the vector draw has read them since 2.3.0: one model's two kinds of
  children can differ by what its manager hides (#678).
- Vectors in a child table, any number per row (PRD-D26), are read by `SQLTable`, by `DjangoTable` through a reverse
  foreign key, and by `SearchTable` from a `nested` field (`nested_vectors`). On PostgreSQL, above `max_exact_rows`
  child rows with a vector, a request the index answers takes that many child rows from it; when a few rows hold them all, fewer
  than `top_k` rows come back though more match, logged as `datatables_nearest_rows_short` with `cause` `capped`. A
  second, larger draw would make the cost a client can drive unbounded; a larger `max_exact_rows` finds more ([decision
  029](decisions/029-search-by-meaning.md#the-child-shape)). On SQLite every child row is measured, so no draw is
  capped. The search engines count documents, so a draw there holds `top_k` documents whenever that many match; on
  OpenSearch before 3.5.0 a nested draw finds no row under any filter other than exact values, as the engine's nested
  `knn` query finds no document under it (fixed in 3.5.0, [the entry][databases-nested]), and filtering after the draw
  would keep few of the nearest.
- The rows carry no score: the rank is their order while the request applies none. A table may show each row's
  distance as a row field (`distance_column`), as the declared distance defines it. The distance and a nearest
  child's columns (`ChildVectors(columns=...)`) are shown, never searched or ordered by, as they are no field of the
  source's rows; `DjangoTable` names them by a path across the reverse foreign key (`nearest_child_columns`), and
  breaks a tie by the related model's primary key, with no `unique_key` to choose another (#682).
- On `SearchTable` the row fields are read by one inline Painless `script_score` search of the page's documents after
  the page's (#681), so a cluster that refuses inline scripts fails every request with a query vector on a table that
  declares them, with the server's 400 ([the entry][databases-scripts]); a table without them sends no script. The
  distance is read back from the engine's score, a single-precision number: within 2.6e-07 for the cosine distance,
  and about 1 part in 10 million of an L2 distance or an inner product (MEASURED at 768 dimensions on OpenSearch
  2.19.7 and 3.10.0 and Elasticsearch 8.19.26 and 9.5.7, [the entry][databases-scripts]), where SQL computes it in
  double precision; a stored vector of no length under cosine shows `None`. It is the exact distance of the stored vectors, not the approximate one the draw ranked by, so on an index
  that quantizes its vectors rows nearest first can show their distances out of order. A nearest nested vector's
  columns are named by their full path (`NestedVectors('chunks', columns=[Column('chunk_text',
  field='chunks.text')])`), as `vector_search`'s field is, where a `ChildVectors` column names the child's own column;
  a tie in distance goes to the nested object stored first, with no `unique_key` to choose another. Reading them costs
  most of the search: 11 to 167 ms for a page of 100 documents of 20 nested vectors each, 1.1 to 1.7 s for 1,000
  (MEASURED on the four servers above, one shard, warm), against 0 to 14 ms at 100 for the distance alone.
- Above `max_exact_rows` on PostgreSQL, under child vectors, a row's nearest child row shown can be one the draw did
  not take: its distance is then nearer than the one the row was ranked by, so rows nearest first can show their
  distances out of order. The library does not sort them again, as the order is the draw's
  ([decision 033](decisions/033-the-nearest-childs-columns.md)).

[databases-nested]: databases.md#a-nested-vector-field-needs-nested_vectors-or-every-search-by-meaning-finds-nothing
[databases-scripts]: databases.md#the-row-fields-of-a-search-by-meaning-need-inline-scripts
[databases-far-filter-engines]: databases.md#opensearch-is-asked-for-more-neighbours-than-the-page-holds
[databases-elasticsearch-misses]: databases.md#elasticsearch-scores-many-neighbours-again-and-can-miss-the-nearest-under-a-far-filter
[databases-far-filter]: databases.md#a-filter-far-from-the-query-can-fill-the-page-with-wrong-rows
[databases-iterative-scan]: databases.md#with-pgvector-08x-a-search-by-meaning-above-max_exact_rows-can-raise-until-an-iterative-scan-is-on

## SQL

- A column that carries a time zone is matched by its UTC day; SQLite and a MySQL `DATETIME` store no offset, so write
  UTC there, and a MySQL `TIMESTAMP` gives the UTC day only when the session `time_zone` is `+00:00`
  ([the rule](rules.md#types-and-matching)).
- A SQL column with a type of its own (a `TypeDecorator`, SQLAlchemy's `Uuid`) compares as that type compares, since it
  converts values in its own way, and an expression declared without a type is compared as sent; neither is folded
  ([the rule](rules.md#types-and-matching)).
- SQLite folds ASCII letters only, as its `lower()` does ([the entries](databases.md)).
- On PostgreSQL a column that can hold NULL needs its index declared `NULLS FIRST` to serve a sort: its order says
  where NULL goes, which an index in the default order does not serve ([the rule](rules.md#columns-and-ordering)).
- Oracle stores an empty string as NULL, so "empty" is NULL alone there. A number an Oracle `NUMBER` cannot hold is
  refused (`invalid_number`) where its driver would fail the query. python-oracledb writes an aware datetime's wall
  time in the session's zone, so an app writes UTC under a UTC session. An Oracle `INTEGER` is bounded as 32 bits,
  as the declared type is everywhere, though Oracle's holds 38 digits: declare such a column `BigInteger` or
  `Numeric(38, 0)` to search beyond. An Oracle `BLOB` takes no exact match and no search: declare it
  `searchable=False` ([the entries](databases.md)).
- DuckDB has no async driver, so only `fetch_sync` runs on it. A number wider than DuckDB compares with a `Numeric`
  column is refused (`invalid_number`) where DuckDB would fail the query. duckdb-engine reads and writes a `Numeric`
  through a float unless the engine sets `supports_native_decimal` ([the entries](databases.md)).

## OpenSearch and Elasticsearch

- OpenSearch before 3.1 and Elasticsearch 8.19 fold ASCII letters only in a substring or an exact match
  ([the entries](databases.md)).
- The global search skips number and date columns ([the rule](rules.md#types-and-matching)).
- An order on a field of several values: descending is not the exact reverse of ascending, since the engine sorts by
  the least value ascending and the greatest descending ([the rule](rules.md#opensearch)).
- A column declared `text='text'` has no whole string to sort by, so it is unorderable. Such a column of analysed text
  only answers the word search, `contains` and `!contains`, `null` and `!null`, and a list of only empty entries;
  SQL answers every condition ([the rule](rules.md#opensearch)).
- A page in the middle of more than `max_result_window` rows is refused (`page_out_of_range`); the first and last pages
  work, and SQL serves every page ([paging past the window](rules.md#opensearch)).
- On OpenSearch 3.10 a filter for "not empty" on analysed text can count too few rows where a value holds no word, as `-`, so later pages
  cannot be reached ([the entry][not-empty-opensearch]).
- A stored `""` is not empty, where on SQL it is ([the rule](rules.md#opensearch)).
- A searchable number column declares its field's kind, `IndexColumn('pages', type='number', number='integer')`, or the
  table raises `SchemaError`. A number outside the range its mapping holds is then answered with `invalid_number` (a
  `scaled_float` clamps unless its `scaling_factor` is declared too), and fails the request when the declared kind is
  wider than the field's, such as `double` over an `integer` field, on OpenSearch ([the entry][number-opensearch]) and
  finds nothing on Elasticsearch ([the entry][number-elasticsearch]); `check_mapping` finds such a declaration.
- A `float` or `half_float` field compares the value it stores: a tiny positive number too small for its format, such as
  `1e-50` on `float`, is stored as 0, so `=` with it also finds rows holding zero, and a row whose source shows it is
  found by `= 0`. Map such a field as `double` to keep the numbers apart ([the entry][float-rounding]).
- A row of a ranked list ranks at the place of the key the cluster matched, also where the key field's normalizer
  matched another spelling, which SQL and MongoDB put after every ranked row; a UUID key is passed as text, as a
  keyword field holds it ([the entry](databases.md#a-ranked-key-ranks-the-rows-the-cluster-matched-for-it-whatever-their-source-holds)).

## MongoDB

- Case is folded one letter at a time, the Kelvin sign to `k` included ([the entries](databases.md#mongodb)).
- A field that holds an array is not supported unless its column is declared `many=True`, which matches any element,
  shows a list and is not sorted by; undeclared, a filter matches its elements one by one, a list leaves the document
  out and an empty array sorts before a missing value ([the entries](databases.md#mongodb)).
- Searching or listing a field that holds ObjectIds under a string column is not supported: the column shows each as
  its text and sorts by the field, but its text conditions and option lists read strings ([the entry](databases.md#a-field-of-objectids-is-shown-but-not-searched-or-listed)).
- A key of a ranked list is sent in the type it is passed in, as a field declares none: a key of another kind than the
  stored values matches no row, where SQL raises `TypeError`, a UUID passed as text matches no UUID, where SQL reads it
  as one, a whole `Decimal` raises `TypeError`, where SQL ranks it, and text of 24 hex digits also matches the
  `ObjectId` of that text ([the entry](databases.md#a-ranked-key-is-matched-in-the-type-it-is-passed-in)).

## Django

`DjangoTable` answers as `SQLTable` does on the same database. Where that differs from what the Django ORM gives, or
`DjangoTable` from `SQLTable`:

- A search follows the library's rules (words, the text of a number or a date, in any case), not Django's lookups,
  which search as each database's `LIKE` does; so a value can find other rows than an `icontains` filter
  ([the guide](django.md)).
- The request orders the rows, not the QuerySet's `order_by` or `Meta.ordering`; with no order they come in the
  primary key's order, which breaks every tie ([the limits](django.md#limits)). An aggregate counts without that order
  too: Django groups by an `order_by` over a many-valued relation, so `annotate(n=Count('tags')).filter(n__gt=1)`
  ordered by `tags__name` finds nothing there, and here the rows with more than one tag. So does a filter on a window
  function: the join of such an order repeats rows before Django numbers them, so "the last two books of each author"
  are other books there than here. To limit the rows by such an order, filter by the keys that Django gives.
- A value is read as the database holds it, since the table's SQL runs no Django converter: a field or an annotation
  Django converts in Python (`from_db_value`, a `JSONField`) is refused, a foreign key to a field with a
  `from_db_value` shows the stored value and is warned of
  ([what to do](django.md#a-foreign-key-to-a-key-that-django-converts)), and on SQLite, MySQL and MariaDB a datetime
  comes back naive, in UTC, where the ORM gives it aware ([the limits](django.md#limits)).
- A QuerySet the table cannot answer row by row is refused: one of another model, a sliced, combined or `values()`
  one, and one that joins over a many-valued relation without `distinct()`
  ([what the table refuses](django.md#what-the-table-refuses)).
- A model whose primary key is not unique in its rows (an unmanaged model over a view) needs a `unique_key` whose
  values are, or better, that column as its primary key: with a `unique_key` a full-text search, a QuerySet that groups
  and one with SQL text are refused ([the limits](django.md#limits)).
- A shared `TotalCache` or `OptionsCache` tells databases apart by the alias's settings (engine, host, port, name, user,
  options); where the same settings see other rows per request (a schema search path, row-level-security variables),
  put them into the `cache_namespace`, without which nothing is kept, as with `SQLTable` ([the limits](django.md#limits)).
- Only SQLite, PostgreSQL, MySQL and MariaDB are answered; any other database is refused, and `SQLTable` answers it.
  `fetch` runs `fetch_sync` in a worker thread, as Django runs its ORM from async code, so an `AsyncTotalStore` is
  refused when the table is built ([the guide](django.md)).

[prd]: https://github.com/hniedner/datatables-backend/blob/main/docs/PRD.md
[not-empty-opensearch]: databases.md#opensearch-310-counts-too-few-rows-for-not-empty-on-a-text-field
[number-opensearch]: databases.md#a-number-outside-the-range-of-a-wrongly-declared-field-fails-the-request
[number-elasticsearch]: databases.md#a-number-outside-the-range-of-a-wrongly-declared-field-finds-nothing
[float-rounding]: databases.md#a-double-float-or-half_float-field-keeps--00-apart-from-00-float-and-half_float-round-a-tiny-number
[usage-sqlite-vec]: usage.md#on-sqlite-with-sqlite-vec
[databases-duckdb-zero]: databases.md#before-duckdb-20-a-zero-vector-ranks-farthest-under-cosine
[databases-duckdb-fts]: databases.md#duckdbs-full-text-index-ranks-a-query-text-and-follows-no-change-to-the-table
[databases-oracle-exact]: databases.md#every-statement-ordered-by-a-distance-asks-for-fetch-exact-as-a-plain-fetch-first-takes-a-vector-index
[databases-oracle-text]: databases.md#oracle-text-ranks-a-query-text-by-contains-and-score-given-each-word-in-braces
[databases-mariadb-name]: databases.md#the-dialect-name-is-the-urls
[databases-mariadb-version]: databases.md#a-search-by-meaning-needs-mariadb-117-or-later
[databases-mariadb-vector]: databases.md#a-search-by-meaning-reads-a-vectorn-column-which-sqlalchemy-cannot-reflect
[databases-mariadb-nan]: databases.md#a-zero-vectors-cosine-distance-is-a-nan-that-mariadb-sends-as-00
[databases-sqlserver-2022]: databases.md#a-search-by-meaning-needs-sql-server-2025-and-sql-server-2022-is-refused
