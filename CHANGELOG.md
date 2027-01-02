# Changelog

All notable changes to this project are listed here. The format follows [Keep a Changelog](https://keepachangelog.com),
and the versioning policy is in [docs/versioning.md](docs/versioning.md).

## [Unreleased]

## [2.8.5] - 2027-01-01

**Do you write a `scope` or a `base_filter` for OpenSearch, Elasticsearch or MongoDB that says "one of these" or "not these, unless"? Then read this.** Such a limit could show a user more documents than you meant where one part of it was built from a list that is empty for this user. An example on OpenSearch: "the tenant's documents that are public or mine", `{'bool': {'filter': [tenant, {'bool': {'should': [public, mine]}}]}}`, where `mine` is `{'bool': {'filter': []}}`. The search engine takes such a `mine` for "every document", and the user saw all documents of the tenant. So it was with "not private, unless it is mine", a `must_not` inside a `must_not`, and on MongoDB a `$nor` inside a `$nor` or a `$not`. What stands beside it, here the tenant, still held.

- **What changes:** the library raises `SchemaError`, which names the part ("one part of whose should asks for nothing"), for such a limit: for a `scope` on the request, for a `base_filter` when the table is built. Since 2.8.2 it refused this in some places, and now it does at any depth. It refuses a few rare forms too that showed no document too many, as an empty part of a "one of" inside a `must_not`, and OpenSearch's `terms` query that looks its values up by an empty query, and a `has_child` or `has_parent` with an empty query: for "has any child" write `match_all` as its query. [What it does not see](docs/databases.md#a-bool-query-of-an-empty-should-matches-every-document), as an empty text in a `prefix` or a query object (`Q(...)`) inside a dictionary, stays yours to test; on MongoDB so does an empty part of a `$jsonSchema`, and of an `$expr` but in its `$or`.
- **What to do:** leave the part out where its list is empty, or write it as `{'terms': {'owner': [...]}}`, on MongoDB `{'owner': {'$in': [...]}}`, which finds nothing for an empty list. A limit whose parts all ask for something is sent as before.
- **Who is not concerned:** tables on SQL databases and on Django, and a limit without such a part.

### Changed

- `DjangoTable` on PostgreSQL: a page sorted by a field of the model itself without `null=True`, or by the primary key, can be read from the field's index. The order said where empty values go, though such a field has none, and PostgreSQL then sorted the whole table for each page. With 200,000 rows and an index on the date, the first page took 11 ms in place of 49, and a search over eight columns 334 ms in place of 684. A QuerySet with SQL text or a `distinct('field')`, or filtered by a window function, is sorted as before. A field that can be NULL, a `GeneratedField`, one of a related or parent model, and any of a model with `managed = False` still need [an index of its own kind](docs/databases.md#an-index-in-the-default-order-does-not-serve-a-sort-on-a-column-that-can-hold-null).

### Fixed

**A filter or a search finds the rows its text names:**

- **Decimals in a column of single precision** (`REAL`, `Float(24)`; on MySQL and MariaDB a `Float`, and numbers of up to six digits): `= 0.7` finds the row that shows 0.7, and `!=`, a list of values and the ends of a range agree with it.
- **A search that leaves out one emoji,** such as `!🧬`, leaves out the rows that hold it. It was ignored before. On SQL Server a search for an emoji finds the rows that hold it, where its default collation found every row.
- **A `search_value` function that returns `None`** finds no row. It found the rows without a value before.
- **A UUID that is stored as a text in capitals,** by `Uuid(as_uuid=False)` where the database has no UUID type, as SQLite and Oracle, or with `native_uuid=False`, is found by the text its cell shows. One that mixes capitals and small letters [is still missed](docs/databases.md#a-uuid-is-searched-as-the-table-shows-it-however-it-is-stored).
- **A time stamp declared `type='string'`:** the search box and the column search look in its whole text too, as SearchBuilder does. On SQL Server that text is `2026-07-15 23:59:00.000` now, not `Jul 15 2026 11:59PM`, for an exact match too.
- **A full-text search over a table joined to the source:** a row with many hits takes one place among the `top_k`, and no longer pushes other rows out.
- **MongoDB:** very large whole numbers stored as doubles are listed in every digit, so that choosing one finds its rows; and in a collection that ignores capitals an option's count is no longer 0 beside a row that is there.
- **A search by meaning over several indices** (an alias or a pattern) on OpenSearch and Elasticsearch: two documents with the same `_id` in two indices are told apart. Before, one that was not among the nearest could stand on the page in place of the one that was, and the SearchPanes counted both. No document outside the `base_filter` or the `scope` was shown.
- **OpenSearch and Elasticsearch:** a column that reads a field in a list of objects, such as `authors.name`, shows the list of the values. Its cell was empty before. So does such a column inside the nearest nested object (`NestedVectors`).

**An error where an answer was expected, or an answer where an error was due:**

- **SearchBuilder on a page column with `data: null`** is answered with an error that says what to do, since such a column gives the server no name, also for the condition "Without" on a list column. The filter was ignored before, and all rows were shown.
- **A saved choice of an `Enum` value that no longer exists** finds no row, also with `validate_strings=True` and inside a `TypeDecorator`. Every request failed before. A `TypeDecorator` that raises a `KeyError` for such a value itself, as `Color[value]` does, still fails the request, since that may be a fault of the app: let it hand on a value that it does not know, as `Color.__members__.get(value, value)` does.
- **`DjangoTable`:** a sum over a small integer field, also in a window or a subquery, and every value that a column of a positive field holds on SQLite, MySQL and MariaDB, are no longer refused as out of range; on MySQL and MariaDB a number below zero is, for such a column. A `FilteredRelation` among the annotations, an annotation over many related rows under a default manager with `distinct()`, also in a window with an order, a related model's key as `unique_key` beside `child_text`, and a parent's key beside `child_text` or child vectors where the child has another key of its own are refused when the table is built, with what to do.
- **The FastAPI dependency** reads a form that another dependency or a `Form()` parameter of the route has read already. JSON that was read so (`submitAs: 'json'`) is refused with what to set on the page ([more](docs/usage.md#the-pages-request-a-form-or-json)).

- **A ranked list (`ranked`) on a SQL table** takes keys of a text class of your own that defines `__eq__` and no `__hash__`. Each request failed with `unhashable type` before.

**Checks at the start of your app:**

- **`check_vector_search` on PostgreSQL** warns of an index whose own iterative scan is off also where the column has a second index, of the other kind, whose scan is on. PostgreSQL may choose either of the two, and the answers of the first can hold fewer rows than asked for.
- **`check_vector_search` on Elasticsearch** returns `False` with a warning when some shards of the index answered and others did not, as while a cluster starts, or when its search timed out. It said before that all was well, though a server that refuses scripts could have gone unseen. Requests are answered as before.

**Caches and lists:**

- **`clear()` while another request is counting:** that request no longer stores the old total or list, on every backend. A request whose transaction began before the change still counts the old rows. A store of your own must see to that itself.
- **The option list of an `Enum` of numbers,** as an `IntEnum`, is in the order of the numbers: 1, 2, 10. Decimals with zeros at the end, such as `2.50`, stay in the order of texts.
- The log line `datatables_cache_unused` says where to read what to do, and names the table beside the name of a subquery.
- **The guide's SearchPanes example** names the columns that have a list (`searchPanes: { columns: [...] }`). Without it, a page with `stateSave` showed an empty pane for each column without a list after a reload.

## [2.8.4] - 2026-12-30

A release of fixes: what a cell shows, what an option list holds and what a filter takes are one text now, on SQLAlchemy's `Enum` and on types of your own that show an enum or true and false.

**Do you use a `total_cache` or an `options_cache`? Then name whose data it is.** (A `total_cache` keeps the number of rows between requests, an `options_cache` the entries of the option lists.) From this release on a cache keeps something only where the call of `fetch` or `fetch_sync` has a `cache_namespace`, on every database. Nothing breaks without one: the answers are right, and each request counts and lists again. On a table of 10 million rows a draw then took 320 ms for 1 ms, and 1.8 s with one option list (1 million rows: 14 ms, and 130 ms with a list; PostgreSQL 18 on a laptop). The log says so once for each table (`datatables_cache_unused`). **Without a `total_cache` or an `options_cache` nothing changes for you.**

```python
orders.fetch_sync(params, session, cache_namespace='app')  # every user may see the same rows, or a scope limits them
orders.fetch_sync(params, session, cache_namespace=f'app:{user.tenant}')  # the database shows each tenant its own
```

**Put into the name all that decides what a user may see** and does not stand in your `base_filter` or `scope`: the tenant, the role or the user that a row policy or a view asks for, the `search_path`, and which cluster it is, where you have several. All who are given one name share its totals and lists ([more, with a wrong example](docs/usage.md#a-shared-total-cache)).

**Why:** where the database itself decides who sees what (row-level security, a view with the current user or tenant in it, a schema for each tenant), one tenant could get another's number of rows and list entries, in every release before this one. The rows were right. The library cannot find that out for you, as no database tells an app's user all of it. **If this is your app, update now; if you give one `cache_namespace` to all tenants already, add the tenant to it.** Where the tenant stands in your `scope` or `base_filter`, a cache was and is right.

**Upgrade impact:** some lists show other entries and some filters find other rows, as the table says. No row outside your `base_filter` or `scope` is shown by these changes.

**Security:** seven faults, each in one kind of app alone, and a line for your pages. Rows of another user could be shown in one of them, `DjangoTable` over a view whose primary key repeats, and in a rare moment in two more. A cached total or list could be another user's in rare setups, and where the database itself decides who sees what, as said above.

- **`DjangoTable` (medium; warned of, not yet repaired):** a column over a foreign key to a field with a `from_db_value`, such as a model's own key field, shows the value as it is stored, not as your field makes it, in every release since 1.4.0. An app that hides its ids that way shows them, and a client can filter by them. This release logs the WARNING `datatables_stored_key` with the column's name when such a table is built; the next minor release refuses it. **Your app is not concerned if no field that a foreign key refers to (a primary key, or the one that `to_field` names) has a `from_db_value`.** [What to do, in this release and in earlier ones](docs/django.md#a-foreign-key-to-a-key-that-django-converts).
- **Cached totals and option lists (medium; repaired), in two rare setups.** A `total_cache` or an `options_cache` kept the count and the list of one user for the next, though the guide says that such a table keeps none. The rows were right. It keeps none now, and logs `datatables_cache_unused`. **Your app is not concerned without a cache, or with an engine from `create_engine()` and no SQL text of the second kind.**
  - Keeps its cache under a `cache_namespace`: an engine from `create_engine()` or `create_async_engine()` and a copy by `execution_options()`, also one that OpenTelemetry, Sentry or Datadog traces; a `Session`, an `AsyncSession`, a `sessionmaker()`, a `scoped_session()` and an `async_scoped_session()`; the sessions of SQLModel and Flask-SQLAlchemy, and Flask-SQLAlchemy's `db.engine`.
  - Keeps it no longer, under a name either: an engine or a pool of a class of your own, a copy of such an engine, and an engine with a replaced method; and SQL text with a sign that the library does not read, as `E'...'` or `{`. A session of a class of your own has kept none since 2.8.2, an empty one included. The answers are right; the count and the lists are read on each request. To have the cache back, build the engine by `create_engine()` for each tenant, or take SQLAlchemy's own class.
  - Up to 2.8.3: an engine or a pool of a class of your own, or with a method that you replaced, that picks the connection of the tenant who asks; also a copy of such an engine by `execution_options()`.
  - In 2.8.2 and 2.8.3: a source in Oracle SQL text with a function of who asks right after `START WITH`, as `START WITH sys_context('APP', 'ROOT') = id`; and SQL text that asks who the user is between two names with an apostrophe (`[it's]` on SQLite and SQL Server, `"it's"`) or two comments of MySQL that start with `#>`. Earlier releases kept a cache beside any such function ([GHSA-5gm9-f46w-397w](https://github.com/hniedner/datatables-backend/security/advisories/GHSA-5gm9-f46w-397w), number 11).
- **A search by meaning over child rows, `ChildVectors`, on PostgreSQL (low; repaired), from 2.6.0 to 2.8.3:** where a `scope` or a `base_filter` joins the child table itself, as `and_(chunks.c.doc_id == docs.c.id, chunks.c.reader == user.id)` (right only where [the child table holds one row for each of yours](docs/usage.md#a-filter-per-user-pass-it-to-fetch)), and more than 10,000 child rows match, a row could be ranked by a child row that the limit leaves out. The order then told that such a one is near to the search. It is ranked by the joined child row alone now, as below 10,000. **Your app is not concerned if no limit of yours joins the child table.** Any other limit chooses documents and not chunks, in every release: a document that a user may see is ranked by all its chunks and shows the nearest. Which chunks take part says the child's own source ([how](docs/usage.md#over-a-child-table-of-chunks)).
- **If you copied a page script from the guide or the examples, let it show text as text.** DataTables writes a cell as HTML, and the library sends a value as it is stored, so without a renderer a script that one user has stored runs in the browser of every other. An update of the package does not change your pages. The README's script was right.
  - Add `{ targets: '_all', render: DataTable.render.text() }` to the table's `columnDefs` (to the list that is there, where there is one). It was missing in [the user's error](docs/usage.md#show-a-users-error-on-the-page) (`#users`), [SearchPanes](docs/usage.md#searchpanes) (`#tickets`), [the page beside a graph](docs/usage.md#the-page) (`#documents`) and the six pages in `examples/`.
  - A `render` of your own replaces it. Of [a MongoDB column of several values](docs/usage.md#mongodb), write `render: (tags) => DataTable.util.escapeHtml(tags.join(', '))` in place of `tags.join(', ')`.

- **`DjangoTable` over a view whose primary key repeats, with a `unique_key` of another column (high; repaired).** Where the QuerySet groups, as `annotate(Count('orders'))`, or holds SQL text of your own, as `extra(where=...)`, rows came back that the QuerySet leaves out, so possibly another user's. With a `full_text_search` rows came that do not match. The rows are read by your `unique_key` too now. It must name stored columns, and nothing checks that their values are unique: [the guide](docs/django.md#limits) says what happens otherwise. **This holds for a model with `managed = False` in its `Meta`:** give a model over such a view that line. Your app is not concerned if the primary key of each of your models is unique, but for the change that follows.
- **Changed for `DjangoTable`, on a model with `managed = False`: a `unique_key` that an annotation computes, and a `unique_key` on a proxy of such a model.** Both raise `SchemaError` now, also where they gave the right rows, as the library cannot tell, for a QuerySet that groups, holds SQL text, has a `distinct('code')`, or is `distinct()` over a many-valued relation beside a window function (its own or the table's) or an aggregate of the table. Name a stored column, build the table on the model itself, or leave `unique_key` out where the primary key is unique. A plain `F('run__pk')` counts as stored, but not an `F()` of another annotation. Any other QuerySet works as before.
- **OpenSearch and Elasticsearch: the text of the nearest passage, `NestedVectors` (medium; repaired).** It is read in a search of its own, right after the one that finds the documents, and that search did not hold your `base_filter` and `scope`. A document that you withdraw from a user in the moment between, and store with a new text, was shown with the new text once. Every search of a request holds the limits now.
- **`DjangoTable` with a database router that answers another database on each call (medium; repaired),** as one that picks a read replica by chance: a limit by a date or a text could be written for one database and sent to another. That is wrong only where the databases differ in their engine or time zone. The router is asked once for each request now.

### What you will notice

| Column | With 2.8.3 | Now | What to do |
| --- | --- | --- | --- |
| SQLAlchemy's `Enum` over a class, which stores the names, as `IN_PROGRESS = 'in progress'` | cells show `in progress`, the lists hold `IN_PROGRESS`; `= in progress`, a list and a search for it found no row, without an error, unless name and value differ only in case | the lists hold `in progress`, in the order of the values as texts, and every filter compares the values. A name goes on being found where no value matches it, so saved filters and links work | nothing. Where one member's value is another's name, the value wins: look at saved filters there. Where your cells show the names, as by a `shape` hook, declare the column as text and take the hook out: [how](docs/databases.md#an-enum-is-shown-and-found-by-its-value-and-sorted-by-its-name) |
| A type of your own (`TypeDecorator`) that stores `'Y' if value else 'N'` and shows true and false | a pick of `false`, `= false`, `!= false` and a list found the rows of the other value | the rows that show it | nothing; types that take the text themselves are given it as before |
| A type of your own that gives members of a plain `enum.Enum`, with `options=True` | every request failed (`TypeError`) once two values were listed | the list holds the values | let `process_bind_param` take the value too, `Color(value).value`: one that takes only a member (`value.value`) still fails every filter |
| The same with `class Status(str, Enum)` | the lists held `Status.RED`, and a pick was refused | the lists hold the value, and a pick finds its rows | the same |

A page that was open during the upgrade shows the old entries until it is loaded again. A pick of a stored name still finds its rows, as said above; one of `Status.RED` is refused, as before.

**If your page saves its state (`stateSave`)** and a user had picked an entry of such an `Enum`, the saved name still filters the rows when the page is loaded after the upgrade, but its lists hold no entry of that name and show no pick. With SearchPanes and ColumnControl's list the filter then ends without a word once the user sorts or pages; SearchBuilder keeps it, in a condition that shows an empty value. Discard the saved states once, by a new version in the table's options, as `stateSaveParams: (settings, data) => { data.app = 2 }` with `stateLoadParams: (settings, data) => data.app === 2`. Put the two lines in together with the update: they discard the whole saved state of the table once, picks made after the update too.

### Fixed

- SQLite: where keys differ in capitals alone and the reference of the child table is declared `COLLATE NOCASE`, a row is shown with its own child's text. It could be the other key's.
- SQL: a member of an `Enum` whose value is the empty text counts as empty, as it is shown.
- **The order of the rows** by an `Enum` that stores names goes on by the stored name. [What to do](docs/databases.md#an-enum-is-shown-and-found-by-its-value-and-sorted-by-its-name).

### Known limits

All are in earlier releases too. The first two are to be repaired in a later one.

- **A filter for a fraction on a single precision column** (`Float` on MySQL and MariaDB, `REAL` on PostgreSQL and SQL Server): SearchBuilder's `= 0.7` and a list find no row whose cell shows 0.7, and `!= 0.7` finds it, without an error. Make the column double precision or `NUMERIC` in the database, or cast it in the table's source: [how](docs/databases.md#a-fraction-on-a-real-column-is-missed-by-an-exact-filter).
- **SearchBuilder on a page's column with `data: null` and a `name`,** with DataTables 2 and an ordinary form request: the filter is left out, and the table shows all rows without an error. Name the field in `data` too, as `{ data: 'email', render: ... }`: `render` is given the whole row as its third argument.
- **A table joined with itself in a subquery that gives only one side's key,** as `select(right.c.id, left.c.name)` over `left` and `right`: its rows repeat that key, so a full-text search can show rows that do not match, within your limits. Declare a `unique_key` of one column whose values are unique for every row, or give the subquery such a column.
- **DuckDB: a full-text search or a search by meaning over a `Numeric` key of more than 15 digits** can show another record within your limits, as the driver reads such a number through a float. Store the key as `BigInteger`: [more](docs/databases.md#duckdb-engine-passes-a-decimal-through-a-float-both-ways).

## [2.8.3] - 2026-12-28

**A security release, of fixes alone.** It closes ways in which a limit of yours (`base_filter`, `scope`) could show rows that it is to hide: a value that `.params()` gives in one limit and SQLAlchemy 2.1 sends for another's, one name for two values that only look equal to Python, and limits that are always true. Some limits that ran with 2.8.2 are refused therefore. The list of them comes first, as an app pinned to 2.8 gets this release without asking for it.

**Upgrade impact:** some limits raise `SchemaError` now, and some answers differ: the table that follows lists each, with what to do.

**Security:** with 2.8.2 and earlier a limit could show rows that it is to hide, or two users share a total, in the cases that the table below marks "closes a security hole". An advisory for the shared names comes with this release. Until you upgrade, give each named value of your limits and your source a name of its own.

**The last day there is, 9999-12-31, through asyncpg:** a limit of yours by `date.max`, as `until < date.max`, is answered as before, and can show rows that it is to hide, as with SQLAlchemy alone ([GHSA-5gm9-f46w-397w](https://github.com/hniedner/datatables-backend/security/advisories/GHSA-5gm9-f46w-397w)). New is a WARNING in the log that says what to write, `until < date(9999, 1, 1)`. [The guide](docs/databases.md#asyncpg-sends-the-day-9999-12-31-as-infinity) tells which rows are hit, and where no WARNING comes, as for the day in SQL text.

### What worked with 2.8.2 and is refused or answered differently now

| With 2.8.2 | Now | What to do | Why in a patch |
| --- | --- | --- | --- |
| **SQLAlchemy 2.1**, every database: a `.params()` on a `select()` or a `text()` in one place (a limit, the source, a `full_text_search`) gives a value to a name that another place uses with another value: `select(...).params(o=2)` in the `base_filter` replaced the 1 of `docs.c.owner == bindparam('o', 1)` in the `scope`. Or it gives one to a name that SQLAlchemy made, as `owner_1` for `docs.c.owner == 1` | `SchemaError` at a request; also where such a name has its value from a function (`callable_`), and for a `.params()` on a function of your own with `@compiles`, `my_func(bindparam('o')).params(o=2)`, though these were right | a name of its own for each value, and none that ends in an underscore and a number; in a function of your own the value itself | closes a security hole: the rows of the other value were shown |
| Every database and SQLAlchemy: one name in two places (two limits, a limit and the source) for two values that Python calls equal and the database is sent in two forms: one moment in two time zones, `1` and `True`, also within a JSON (`{'a': 1}` and `{'a': True}`) or a list | `SchemaError` at a request, unless both are of one type and written alike; so also where the two would have been right, as `1` and `1.0`, a UUID that asyncpg read from the database beside Python's `uuid.UUID`, or an object of your own whose `repr()` differs from its equal's | a name of its own for each value, or one `bindparam()` for both | closes a security hole: one was sent for both, and rows that the other hides were shown |
| PostgreSQL through **asyncpg**: a user's filter, list or search for 9999-12-31 or 0001-01-01 found the rows of one kind alone | it finds the rows that hold the day and those that hold `infinity` or `-infinity` | nothing | corrects a wrong answer |
| PostgreSQL through **asyncpg**: a search that leaves a word out (`!alpha`) dropped each row that holds `infinity` or `-infinity` | it finds them, where they do not hold the word | nothing | corrects a wrong answer |
| `scope=literal(1, Boolean)`, which shows every row | `SchemaError` | `None` for no limit | closes a security hole |
| `MongoTable`: a limit that every document meets, as an `$expr` of `$mergeObjects`, `$arrayToObject`, `$allElementsTrue` of an empty list, `$anyElementTrue` of `[True]` or `$not` of `False`, or a `$jsonSchema` that asks for nothing or for an object | `SchemaError` | `None` for no limit | closes a security hole |
| A total or a list kept in a shared store, where a limit holds a JSON value and the engine is psycopg's | counted anew once after the upgrade | nothing | closes a security hole: two users could share a total |
| SQLite: a search, `=` or a list by `12:30:00.000000` found the `Time` that the table shows as `12:30:00` | it finds none | ask for the text that the table shows | corrects a wrong answer |
| OpenSearch: the order by a number column mapped as `scaled_float`, the usual type of a price, mostly from the greatest down, showed the wrong rows without an error, a fault of the server ([OpenSearch issue 17833](https://github.com/opensearch-project/OpenSearch/issues/17833)) | the right rows: the search asks for the scores too (`track_scores`), by which the server leaves the faulty shortcut out | nothing | corrects a wrong answer |
| OpenSearch, Elasticsearch: the order by a column with `number='integer'` mixed rows without a value with -2147483648; decimals in the field were ordered by their fractions | rows without a value come below; decimals are ordered as whole numbers; a field mapped as `keyword` is searched twice for each sorted request | declare `number` as the field is mapped | corrects a wrong answer |
| A filter for a fraction on your own type over an integer, as cents: `= 1.25` found nothing, `> 1.25` nearly every row | what the table shows; where the type raises a `ValueError` for the fraction, `invalid_filter`; an amount too large for the column is `invalid_number` | nothing | corrects a wrong answer |
| `DjangoTable`: an unreachable MySQL, an expression that the server does not have, or wrong SQL text of a default manager failed when the table was built | it fails at the first request | ask each table once in your tests | building a table asks no server, as the guide says |

### Changed

- PostgreSQL through asyncpg: one WARNING for each table and argument, `datatables_limit_by_the_last_day`, where a `base_filter` or a `scope` holds 9999-12-31 or 0001-01-01 as a value; [where none comes](docs/databases.md#asyncpg-sends-the-day-9999-12-31-as-infinity). No limit is changed or refused for it.

### Fixed

- PostgreSQL through asyncpg: a user's filter for 9999-12-31 or 0001-01-01 finds the rows of that day, whether they hold the day or infinity.
- PostgreSQL: `=`, `!=`, a list entry and a pane selection work on a column of SQLAlchemy's `Interval`; a text that an address or an enum column cannot hold finds no row also where a `TypeDecorator` of yours stores one, in place of the database's error.
- A number is held against the range of the type that a variant inside a `TypeDecorator` stores, where that is the wider one.
- SQL: a filter for a text that a `TypeDecorator` of yours does not take, for which its `process_bind_param` raises `ValueError`, as SQLAlchemy's GUID recipe does of a text that is no UUID, is answered `invalid_filter`. The request failed.
- SQL: a filter with a fraction on a `TypeDecorator` of yours over an integer, as an amount kept as whole cents, finds what the table shows. `= 1.25` found nothing and `> 1.25` every row, while `> 1` was right. An amount too large for the column is answered `invalid_number`.
- SQL: a filter for a day works on a `TypeDecorator` of yours that raises for a moment without a time zone, as `TZDateTime` of SQLAlchemy's guide. The request failed. A day or a number that such a type refuses with a `ValueError` is answered `invalid_filter`.
- `DjangoTable` on PostgreSQL with psycopg 3: a filter for the smallest number of a column's type works.
- `DjangoTable` on MySQL and MariaDB: a table with an annotation that aggregates, as `Count('orders')`, opened a connection while it was built. In an async app the first request to each new process failed with `SynchronousOnlyOperation`, and with the database down the module could not be imported. No table asks a server while it is built now, on PostgreSQL neither, where an annotation whose SQL turns on the server's version did. **2.8.2 and earlier have this too. Until you upgrade,** build such a table at its first use: a function with `functools.cache` that returns the table, called in the view, in an async view as `await sync_to_async(orders_table)()`. What only the server's answer shows to be impossible, as an annotation of `UUID7` on MySQL, is refused at the first request now, not while the table is built.
- `DjangoTable`: a QuerySet that compares a count or a window function with an empty list shows no row, in place of Django's `EmptyResultSet`.
- DuckDB: a `VarInt` column is compared with whole numbers of any length.
- SQLite: `=`, a list and a search find a `Time` by the text its cell shows, `12:30:00`, and no longer by `12:30:00.000000`.
- OpenSearch and Elasticsearch: rows without a value sort below -2147483648 on a column declared `number='integer'`. A filter for a day that a `date_nanos` field cannot hold is answered `invalid_date`.
- MongoDB: an order by more than 32 fields is answered `request_too_large`.
- PostgreSQL with psycopg 3: what the engine's `json_serializer` makes of a value of your limit is in the key of a cache, so one that writes another value for each user no longer shares a total between them.
- A `ranked` list of far more than 256 keys is refused at its 257th different key, before the rest is read.

### Known limits

- **A filter for a day on a `TypeDecorator` of yours that calls `astimezone()` on a moment without a zone,** in a process whose zone is not UTC: the day is moved by that zone, as in earlier releases. Let the type raise for such a moment or take it for UTC. [More](docs/databases.md#a-day-on-a-type-of-your-own-over-a-datetime).
- **A type of yours that shows another value than it takes, with `options=True`,** in earlier releases too. The library gives your type the text that the table shows. A yes/no type that stores `Y` and `N` by `'Y' if value else 'N'` takes the text `false` for true: **a pick of `false`, and `= false`, find the wrong rows, without an error.** Let `process_bind_param` take the shown text: `'Y' if value in (True, 'true') else 'N'`. A type that gives members of a plain `enum.Enum` fails every request once the list has two values: use an `enum.StrEnum`, or SQLAlchemy's own `Enum`. An integer that your type shows as a word is listed and its pick is refused: leave `options=True` out. [More](docs/databases.md#a-type-of-your-own-that-shows-another-value-than-it-takes).
- An integer type with a narrower variant for a database that has true ranges is held to the wider one, so a filter for a number between the two fails the request.
- **A number of 27 or more digits, on a `TypeDecorator` of yours over a `Numeric` that rounds to two places with `Decimal.quantize`:** Python raises `decimal.InvalidOperation` in your type, and the request fails, in earlier releases too. Raise a `ValueError` from it in `process_bind_param`, and the filter is answered `invalid_filter`.
- **A number with more decimal places than the column, on a `TypeDecorator` of yours over a `Numeric`, through asyncpg:** it is rounded on its way, as with SQLAlchemy alone and in every earlier release. On two places a user's filter `= 1.255` finds 1.26 and `> 1.255` misses it; `1.25` is right, and so is every number on a plain `Numeric` column. Where users ask with more places, build the table on a source that reads the column as a plain one: `rows = select(items.c.id, type_coerce(items.c.price, Numeric(12, 2)).label('price')).subquery()`, then `SQLTable(rows, ...)`. [All of it](docs/databases.md#a-number-on-a-type-of-your-own-over-a-numeric-may-be-rounded-on-its-way).

## [2.8.2] - 2026-12-27

**A security release. Upgrade every version before it.** We checked the whole library for ways to show a user rows, counts or values that are not theirs, and for small requests that cost a lot. This release closes what we
found. The advisory [GHSA-5gm9-f46w-397w](https://github.com/hniedner/datatables-backend/security/advisories/GHSA-5gm9-f46w-397w) lists each case with its first version; its fix in 2.8.0 was incomplete. There is no fixed
0.x or 1.x. Write `datatables-backend>=2.8.2,<3`: an exact pin or a lock file keeps the version it names.

**Upgrade impact:** limits that showed more than they say, or whose meaning the library cannot tell, raise `SchemaError` now, and some totals and option lists are read on each request and kept in no cache. "What changes for you" lists each one and what to write instead.

**Security:** this release fixes [GHSA-5gm9-f46w-397w](https://github.com/hniedner/datatables-backend/security/advisories/GHSA-5gm9-f46w-397w), in every version up to and including 2.8.1.

**`{}` raises `SchemaError` now,** where the notes of 2.8.0 still say it means no limit. **From 2.7.0 or older, read "When you upgrade", "Two more limits that showed everything are refused" and "Upgrade impact" of 2.8.0 too:** what it refuses, this release refuses, and an app may not start until a limit is
corrected.

**Update SQLAlchemy too, to 2.1.6 or later.** An older one can send a value that a user chose in a filter in place of the value of your limit, where two columns have names it takes for one. On 2.0, 2.0.56 or later is enough only where no such pair differs in a sign:

| Two columns in one statement | Wrong with SQLAlchemy | Right from |
| --- | --- | --- |
| one named as the other with `_` and a number: `team` and `team_1` | before 2.0.56, 2.1.0 to 2.1.5 | 2.0.56, 2.1.6 |
| names that differ in a sign that SQLAlchemy writes as `_`, as a point or a blank: `org.id` and `org_id` or `org_id_1` | every 2.0 | 2.1.6 |

With any SQLAlchemy, this release never sends the value of a user's filter for one of your limit. Where two conditions of your own would get one value, it refuses the request on the versions above. Your own statements outside the library need the newer SQLAlchemy.

### What changes for you

Run every table of your app with the new version before users do, in a test or a script, **once as each kind of user**: one with a limit, one who may see all, one of no team or tenant: `table.fetch_sync(params, session, scope=limit_of(user))`. Some refusals below meet only one of them: `{}` the admin, `or_(*[])` the user of no team. A `base_filter` is checked when the table is built, so an app with
one that is refused may not start. What the names of values and constructs of your own come to is known with the database: such a limit is refused at the first request. A refusal is a `SchemaError` (`TypeError` for a value that is no condition at all), and its message says what to write.

| Refused now | Why | Write instead |
| --- | --- | --- |
| two limits, or a limit and the source or a child table, with one name for two values: `text("owner = :id").bindparams(id=1)` beside `docs.c.team == bindparam("id", 7)` ("Two values of the limits and the source are named "id"") | SQLAlchemy sends one value for a name, the last | a name for each, or the value itself: `docs.c.owner == user.id` |
| one name for one value that columns of two types send in two ways, as a `Date` and a `DateTime`: `from_day <= bindparam("now", now, Date)` beside `expires > bindparam("now", now, DateTime)` ("compared with columns of two types"); of a `bindparam(callable_=...)` the types alone decide, as it is not asked before | SQLAlchemy sends it as one of the two types writes it | a name for each, or the value itself |
| two names that the driver takes for one: columns `org.id` and `org_id` in one request, on SQLAlchemy 2.0; before 2.0.56 and 2.1.0 to 2.1.5 also two limits, or two conditions of one, as `docs.c.team.in_([...])` and `docs.c.team_1 == 1` ("are both sent as") | one value was sent for both | SQLAlchemy 2.1.6 or later, or a key of its own for a column: `Column("org.id", key="organisation")` |
| inside your own `and_()`, `not_()` or a `where()` of several conditions: SQL text, a construct or an operator of your own with an `OR` outside parentheses, as `and_(text("a OR b"), c)`; in a `not_()` with an `AND` too, also that of a `BETWEEN` ("holds SQL text with an OR beside another condition"). An `OR` in a `CASE` counts, and one behind a sign that databases read in different ways: a backslash, `$`, `#`, `--` without a blank, a comment in a comment, where a pair of parentheses may not help: write each part of the `OR` as a `text()` of its own in an `or_()`. **A text alone is not refused, nor as a `scope` beside a `base_filter`:** `scope=text("deleted_at IS NULL OR deleted_at > now()")` stays as it is | `AND` binds first: it is `a OR (b AND c)` | parentheses: `text("(a OR b)")` |
| a named value that is given none: `text("owner = :u")` ("names the value "u" and gives none") | after a request that had it, `NULL` was sent | `.bindparams(u=user.id)` |
| `True`, `literal(True)`, also in an `or_()`: `or_(literal(user.is_admin), docs.c.tenant == 1)` for an admin, `and_()` of nothing, `text("")` ("is True, so every row would be shown", "is or holds a bound True", "is an and_() of no conditions", "is SQL text without a condition"). Without `literal()`, `or_(user.is_admin, ...)` passes, and shows an admin every row, as it says | every row | `None` for a user who may see all |
| `{}`, `{"bool": {}}`, a `$comment` alone, also inside a `dis_max`, a `function_score`, a `nested` query or an `$elemMatch`; `{"$expr": {"$and": []}}`, and an `$expr` that is always true: `{"$expr": {"owner": 7}}`, an object and no comparison, or a list, also an empty one, as `$setIntersection` and `$filter` give (compare its `$size`); an `$or` or a `should` with an empty part and nothing beside it: `{"$or": [{"owner": 7}, {}]}` ("holds no condition") | every document | `None` for a user who may see all; leave an empty part out |
| a value in place of a condition: `scope=docs.c.tenant`, a `case()` or a `cast()` of 1 and 0, a JSON value ("a value of type Integer in place of a condition") | SQLite, DuckDB and MySQL show every row whose value is not 0 | a comparison: `docs.c.tenant == user.tenant`, `.as_boolean()`; for a flag that a reflected MySQL table holds as a `TINYINT`, `docs.c.active == 1`, and `== 0` in place of `~docs.c.active` |
| a `should` that limits nothing, an empty one a template always writes, a `range` with `None` for a bound, `None` for clauses | the engine leaves it out, so it limits nothing | for a `should`: `"minimum_should_match": 1`, or `terms`. For a `None`: take out that bound or clause alone, and keep the rest of the limit; or, for a user without the value, `{"terms": {"tenant": []}}`, which shows none |
| an `$or`, or a `should`, beside another condition, one part of which asks for nothing: `{"tenant": 1, "$or": [{"owner": 7}, {}]}`, also in an `$elemMatch` or an `$expr` ("one part") | the whole tenant | leave the empty part out |
| in a `MongoTable`, `{"$or": []}` ("an $or of an empty one"), which MongoDB refused itself | a user of no team got an error | `{"team": {"$in": teams}}` |
| a `wrapper` query | it limits, but the library cannot read what it holds | **the query it holds, as a mapping**: `{"term": {"tenant": 1}}`. Do not leave it out |
| a limit that joins a table to the source, as `shares.c.doc_id == docs.c.id`, beside a subquery of the other limit that reads the same table, as `~exists().where(shares.c.doc_id == docs.c.id, ...)` ("reads the same table"); so is any subquery in a construct of your own beside such a join | SQLAlchemy ties the subquery to the one joined row, so it hides less | an alias in the subquery: `other = shares.alias()` |
| in a `DjangoTable`, SQL text that names a table its QuerySet does not join (an error of the database) | it read another relation's table | join it: `select_related("owner")` |
| in a `DjangoTable` on MariaDB, a QuerySet that filters on an aggregate and has a window function ("MariaDB can leave out that filter") | MariaDB 12.3 shows rows that the filter hides, in Django alone too | the keys: `pk__in=[row.pk for row in counted]` |
| in a `DjangoTable`, a QuerySet with SQL text or an aggregate whose own `annotate()` or `extra(select=...)` gives a column the name `col1`, `col2` and so on | Django uses these names | another name |
| from 2.7.0 or older: a limit on another table than the source ("which is not the source of this table") | the database pairs each row with every row of it | `docs.c.id.in_(select(shares.c.doc_id).where(...))` |
| from 2.7.0 or older: `or_(*[])` or an empty `should` for a user of no team ("an or_() of no conditions") | it is left out | `docs.c.team_id.in_(teams)`, `terms` |
| a `lambda` in a `where()` or an `and_()`: `where(lambda: docs.c.owner == me)` ("holds a lambda") | the library cannot see into it | the condition itself |
| SQL text that ends in a comment: `text("a = 1 -- mine")` ("ends in a comment") | the comment takes in the condition that SQLAlchemy writes behind it, or the database refuses it | a line break behind it, or no comment |
| on Oracle, a `NOT` behind a comparison: `docs.c.visible == not_(docs.c.hidden)`, also in SQL text ("a NOT behind a comparison") | Oracle 23 reads `a = NOT b AND c` as `a = NOT (b AND c)`, with SQLAlchemy alone too | `docs.c.visible != docs.c.hidden`, or parentheses in the text |
| SQL text that closes a parenthesis it does not open: `text("a = 1) OR (b = 2")` ("closes a parenthesis it does not open") | the limit stands in parentheses, which the text would end | a pair for each |
| beside `ChildVectors`, `ChildText` or a `full_text_search` that joins a table itself, a limit that joins a table to the source, as `shares.c.doc_id == docs.c.id`, and a subquery or SQL text in any limit, or one that joins a `lateral()` ("the library cannot keep both together") | the joined table's rows would stand under one limit and not the other | read it in a subquery, `docs.c.id.in_(select(shares.c.doc_id).where(...))` |
| in a `DjangoTable`, SQL text with a column that two of its tables have, without its table, beside `select_related()` or an order by a relation: `extra(where=["tenant = 1"])` (an error of the database: ambiguous) | the join was left out before; now the QuerySet is run as Django writes it, which has it | name the table: `app_order.tenant = 1` |
| `.params()` on a limit over a subquery source: `(rows.c.tenant == bindparam("t")).params(t=1)` ("another table object of that name than the source", or "reads an unnamed subquery") | `.params()` copies the subquery, and the copy is another table | `bindparam("t", 1)`, or the value itself |
| a value of your own named `dtb_request`, `dtb_nearest_keys`, `dtb_query_text` or `dtb_query_vector` ("a name of the library") | the library's own values have these names | another name |
| two `cte()` of one name in two limits | SQLAlchemy cannot write them | no name: `.cte()` |

**Some apps lose their `total_cache` or `options_cache`, without an error.** If your session, connection, database or search client is of a class of your own, whatever that class does, each request counts again. Your log then has one WARNING for each table:

```text
datatables_cache_unused: a total or an option list of docs is read on every request and kept in no cache, since it may answer two users differently, by the class TenantSession of your own
```

Pass the driver's own object to keep the cache.

**A store that several processes share starts anew.** The keys have another form, so no total that an older version kept is found: the first requests count, and the old entries end by their expiry. If your own store has none, delete them: nothing reads them any more. Under a `cache_namespace` the processes of an app share as before, but not where the URL of the engine holds `options`, `odbc_connect`, `init_command` or a token, or names no database or one in memory: each engine then keeps its own; nor on Django where the `OPTIONS` of the alias hold more than plain settings, as an `init_command` ([what to write](docs/usage.md#a-shared-total-cache)).

**What gets slower:** a total and an option list are read on each request, and kept in no cache, where your session has a `do_orm_execute` listener, a Django connection an `execute_wrapper`, or your handle is of a class of your own (a wrapper around a session, a connection, PyMongo's `Database` or a search client, or one made from theirs, also by `sessionmaker(class_=...)`, whatever it does; SQLModel's and Flask-SQLAlchemy's own sessions keep the cache), or where your engine has a `before_execute` listener (it may add each user's tenant, which the key of a cache did not show), or where a limit holds SQL text, a construct of your own, a type of your own that writes SQL, a `bindparam(callable_=...)` (SQLAlchemy writes one for `Doc.owner == user`, `Doc.readers.contains(user)` and `with_parent()`: compare the keys, `Doc.owner_id == user.id`), or a function or an operator the library does not know. (`text("1 = 1")` for an admin is SQL text too: pass `None`.) It cannot tell whether that
asks the database who the user is. In a `DjangoTable` SQL text keeps its cache, unless it calls a function or an operator that is not known. **The option list of a column whose type is a class of yours that changes a value as it is read** (`process_result_value`) is read on each request too, whatever the limit: the value may depend on who asks. Your log has the WARNING `datatables_cache_unused` once for each table and cause, and names both. Every request also takes the library longer, as it reads the limits and writes each statement out for the key of a cache: with a short limit about a millisecond more for a `SQLTable` and two to three for a `DjangoTable` on a laptop, beside the time of the database. A long limit costs more: with a cache, 5,000 values in one `in_()` took 28 ms for 6 in 2.7.0, and an `or_()` of 400 pairs 110 ms for 17. So write many values as one `in_()`, or as a subquery, `in_(select(...))`. To get the cache back, write the limit with columns and the user's value: `docs.c.tenant == user.tenant`.

**What is guaranteed, and what is not.** The library guarantees what it puts together: each whole limit beside the other limit, the user's search and filters, the counts, the lists, the caches and the values it sends. What you join yourself, in your own `and_()`, `not_()` or `where()`, SQLAlchemy and your database decide, with this library or without: `text("tenant = tenant")` limits nothing, and nobody is told. There the library refuses what it can see (the table above) and does not find every mistake. So write one `text()` for each limit and pass it alone, or use SQLAlchemy's columns.

**Known limits.**

**Wrong answer without an error, also in your own limits: the day 9999-12-31 through asyncpg.** asyncpg sends that day, which many tables use for "no end", as PostgreSQL's `infinity`, with SQLAlchemy alone too, and with every version of this library. You are hit if you read a `Date` column through asyncpg whose rows hold the
plain day, because SQL, a migration, psycopg or another program stored it. A `scope` or `base_filter` such as `docs.c.until < date(9999, 12, 31)` then **shows the open rows that it is to hide**, and a user's filter that reaches the day finds too few rows or too many. Write the limit with `date(9999, 1, 1)`, which is right however
the rows were stored, or read the table through psycopg. [A query that tells whether you are hit](docs/databases.md#asyncpg-sends-the-day-9999-12-31-as-infinity). `date.min`, 0001-01-01, is sent as `-infinity`: compare with `date(2, 1, 1)`. A limit on a `DateTime` column is hit in the same way by `datetime.max`, the last microsecond of 9999-12-31, and by `datetime.min`: compare with `datetime(9999, 1, 1)` and `datetime(2, 1, 1)`, with `tzinfo=UTC` where the column has a time zone. A user's filter on a `DateTime` column answers right. A repair of the users' filter is planned for the next release. The library will not change a limit of yours.

The library cannot see

- `scope=user.tenant and {...}`, which is `None` for a user whose tenant is `None`, and shows every row;
- `scope=literal(1, Boolean)`: a 1 that your own code declares a Boolean is no limit and shows every row, as `literal(True)` would, which is refused. Only your code can write it, no request. Write `true()` where you mean every row; the next release refuses this form too;
- a condition that SQLAlchemy itself leaves out: `Doc.shares.and_(Share.user_id == me).any()` shows every shared document; write `Doc.shares.any(Share.user_id == me)`;
- a view, row-level security, a temporary table, a role, a search path or a time zone that differs by user, a function written without parentheses (Oracle's `app_ctx.tenant`, PostgreSQL's `docs.visible`), or a condition that a `before_cursor_execute` or `do_execute` listener or a dialect of your own adds: use no cache on such a table;
- an `exists()` that compares with no column of the source: it holds for every row or for none;
- two limits that join the same table, as `shares.c.doc_id == docs.c.id` in both: they look at one row of it, and leave out a document that two rows of it let through. Use `docs.c.id.in_(select(...))` in one. The same holds for a limit and the condition of a `full_text_search`: a search then finds less;
- a `unique_key` that two tenants share, by which a chunk table finds the other tenant's chunks;
- a fault of the database: Oracle leaves out rows of `(a OR b) IS NULL` ([the form that works](docs/databases.md#a-or-b-is-null-leaves-out-rows-on-oracle)).

Some requests still fail with the database's error instead of an answer, as in 2.8.1. They show no wrong row, and the next release answers them:

- in a `DjangoTable` on PostgreSQL with psycopg 3, a filter for the smallest number of a column's type: -32768, -2147483648 or -9223372036854775808. Set `'OPTIONS': {'server_side_binding': True}` in `DATABASES`;
- on PostgreSQL, `=`, `!=`, a list entry or a pane selection on a column of SQLAlchemy's `Interval`. Declare it with `INTERVAL` of `sqlalchemy.dialects.postgresql`;
- on DuckDB, a `VarInt` column compared with a whole number of 2^128 or more, or below -2^127.

**On SQLite 3.46.1, which Python has on Debian 13, on Ubuntu 26.04 and in the image `python:3.14`,** a `DjangoTable` fails with `no such column` where a subquery of your QuerySet is ordered by a column of the rows around it, as `Subquery(tags.alias(owner=OuterRef("owner__name")).order_by(Case(When(name=F("owner"), then=1), default=2), "id").values("name")[:1])`. Django alone fails there in the same way, and so did 2.8.1. SQLite 3.53.1 answers it. [The way round](docs/databases.md#an-order-by-a-column-of-the-rows-around-a-subquery-fails-on-sqlite-3461).

Two small ones: on OpenSearch and Elasticsearch a sort mixes rows without a value with rows that hold -2147483648; on SQLite a `Time` cell shows `12:30:00`, and `=` finds it only as `12:30:00.000000`.

A time limit of the server's, as the guide advised, does not end the wait on a dead network, and cancelling a request on SQL Server's async driver can crash the process, both without this library too: [what to set for each driver](docs/usage.md#a-route-that-strangers-can-reach).

So try each table as two users with different rows: compare the rows, `recordsTotal`, `recordsFiltered` and the option lists, and do it twice where the table has a cache.

### Are you affected?

Search your code for the words in the first column. A *limit* is a `base_filter`, a `scope` or a QuerySet.

| Your code has | With | What could happen |
| --- | --- | --- |
| any table on a route that strangers can reach | every backend | a malformed request of 68 KB took 3.7 GB of memory |
| up to 2.7.0: a limit on another table than the source; `or_(*...)` or `should` of a list that may be empty; `scope=... and {` | all but `DjangoTable` | every row |
| `text(`, `literal_column(`, `@compiles`, `.op('OR'` in a limit or in the condition of a `full_text_search`, with an `OR` | `SQLTable` | rows past the other limit, or past the user's search |
| `:name` or `bindparam('name'` in two limits, or in a limit and the source, or without a value | `SQLTable` | the value of one was used for both |
| two columns of which one is named as the other with `_` and a number (`team`, `team_1`), or in a sign otherwise (`org.id`, `org_id`), and a SQLAlchemy of the table above | `SQLTable` | **a user's choice in a filter shows them another tenant's rows** |
| a `not_in(` or `~exists(` in one limit over a table that the other limit joins | `SQLTable` | rows that the first is to hide |
| a `full_text_search` whose condition joins a table that a subquery of a limit reads beside one more | `SQLTable` | hidden rows were counted: a user could guess words of theirs |
| a limit that reads the table of `ChildVectors` or `ChildText` and one more in a `not_in(` | `SQLTable` | hidden rows were counted |
| a `unique_key` that two tenants' rows can share, with `distance_column` or a chunk's columns | `SQLTable` | the distance or chunk of the other tenant's row |
| a limit without a comparison, as `scope=docs.c.tenant` | `SQLTable` on SQLite, DuckDB, MySQL | every row whose value is not 0 |
| `extra(`, `RawSQL` or a `Func(template=...)` that names a joined table or orders a `distinct('field')` | `DjangoTable` | rows of another owner |
| a QuerySet with an aggregate, as `annotate(n=Count("tags")).filter(n__gt=1)`, and beside it a value of a many-valued relation (`annotate(tag=F("tags__name"))`), or an aggregate or a window function in the table's `annotations` | `DjangoTable` | rows that the QuerySet hides |
| `should`, `range` or `None` in place of clauses in a limit | `SearchTable` | a limit that limits nothing |
| a list or mapping in a limit that your app changes later | `SearchTable`, `MongoTable` | the limit changed too |
| `total_cache` or `options_cache` | `SQLTable`, `DjangoTable`, `MongoTable` | the total or option lists of another user, in the cases below |
| `options=True` | every backend | one request got hundreds of option lists |

### Security

**Any request**

- A malformed request is refused at its first mistake. Before, one of 68 KB took 3.7 GB of memory.
- The option list of a column goes under at most four keys of an answer (PRD-R8). Before, a request that named the column many times got a list for each name.
- A word that a request repeats is asked of the database once. The largest request can still keep a large table busy for a minute, so the guide now starts with
  [a route that strangers can reach](docs/usage.md#a-route-that-strangers-can-reach): the line that sets a time limit, for each database.

**`SQLTable`: two limits mean together what each means alone** (PRD-F31)

- Each limit stands in parentheses. With `base_filter=docs.c.deleted == false()` and `scope=text("tenant = :t OR owner = :u")` a user saw deleted documents they own, in any tenant, as `AND` binds before `OR`. With one
  limit alone, an `OR` let rows of the limit past the user's search, and with a `full_text_search` whose condition has one `recordsFiltered` was too high.
- SQL text, a construct or an operator of your own with an `OR` beside another condition inside a limit is refused. `and_(text("pinned OR public"), docs.c.tenant == 1)` showed the pinned rows of every tenant.
  It is the same inside a relationship's `any()`, `has()` or `and_()`.
- One name for two values is refused, wherever it stands: in the limits, the source, a full-text pair and the child tables of `ChildVectors` and `ChildText`. With `text('level <= :id')` and `text('owner = :id')` the last value was sent for both. So is a named value that you give none: after a request that had one, `text(":u IS NULL OR owner = :u")` was sent
  with `NULL` and showed every row.
- What a user chooses in a filter takes no value of a limit. SQLAlchemy before 2.0.56 and from 2.1.0 to 2.1.5 names the values of a list of `team` as the value of a column `team_1`, and sent one for both: with `scope=docs.c.team_1 == 'mine'` the choice of a `team` in SearchPanes
  showed that team's rows. The library's values have names of their own now.
- A table that one limit joins is not read in a subquery of the other: a `~exists()` over it and one more table found only the joined row, and a document blocked for somebody was shown.
- A `full_text_search` that joins a table reads the rows under the limits first. With a match that joins the owner of each document, a scope as `~exists().where(shares.c.doc_id == docs.c.id, shares.c.person_id == people.c.id, people.c.external)`
  looked at the joined owner alone: `recordsFiltered` counted hidden documents that a user's word is in, so their text could be guessed.
- A `bindparam(callable_=...)` is asked on each request. Where the same limit had come with a plain value before, `NULL` was sent for it.
- A subquery over the chunk table of `ChildVectors` or `ChildText` reads all of it beside a `query_vector` or a `query_text`, unless you tie it to that table yourself (`correlate(...)`): use an alias then. Before, a `not_in(select(...))` could hide too little and count too much.
- The distance of a row is read under the limits.
- A value where a condition should stand is refused with `SchemaError`, in the limit, its `and_()`, `or_()` and `not_()` and the `where()` of its subqueries: whatever has a type
  that is known to be no boolean, such as a column, a computation, a `cast()`, a `case()` of numbers or a JSON value. Not refused, as they may be right: SQL text (`text('tenant')`), a function whose type SQLAlchemy does not know
  (`func.abs(...)`), `bitwise_and()` and an operator of your own. So always compare.

**`DjangoTable`**

- A QuerySet that holds SQL text or anything else Django did not write entirely (`extra()`, `RawSQL`, a `Func()`, a `template=` or `function=` you give, an expression, a lookup or a field with a placeholder of your own) is run as Django writes it, with every join it has, and the table reads the rows by the keys it gives. Before, the table left
  out the joins of `select_related()` and `order_by()`, so a text that names the owner's table could read the creator's, a column of the table, and show the rows of another owner. A `distinct('field')` whose order is such text kept other rows
  than Django does. Name only tables that the QuerySet itself joins: another is
  an error of the database now, as in Django alone. Such a QuerySet takes the database longer, as it reads the keys first. A QuerySet with SQL text that itself gives a column the name `col1`, `col2` and so on, by `annotate()` or `extra(select=...)`, is refused, as Django uses these names. Where an annotation of the table is SQL text too, the database is asked once more on each request, whether the QuerySet names only tables that it joins.

- A QuerySet that filters on an aggregate, as `annotate(n=Count('tags')).filter(n__gt=1)`, is run as Django writes it, and the table reads the rows by the keys it gives. Before, the table put its own columns into that statement, and showed rows the QuerySet hides, or hid others:
  - where it also annotates or compares a value across a many-valued relation, as `annotate(tag=F('tags__name'), n=Count('tags'))`: Django counts within each tag, the table counted over all of them;
  - on MySQL 8.4, where the table's `annotations` aggregate and the QuerySet has an `exclude()` across a many-valued relation, which the database then left out;
  - on MariaDB 12.3, where the table's `annotations` have a window function: the database left out the filter on the aggregate.

**`SearchTable` and `MongoTable`**

- `SearchTable` refuses with `SchemaError` these forms of a limit that limits nothing: a `should` that does not (an empty one, one beside a `must` or `filter` without `minimum_should_match`, or one whose `minimum_should_match`
  asks for none), a `range` without a bound or with `None` for one, `None` in place of clauses. It also refuses a `wrapper` query, whose text it cannot read: pass what it holds. It checks these known mistakes only: a `function_score`, a
  `boosting` or a `should` with a `match_all` scores or admits everything and passes. Test a limit with two users.
- A limit is copied when a table is built with it, a `base_filter` for each request too, so that a hook of your client that changes a body changes no later one, and a `scope` when the request starts to run. Give each request a mapping of its own: `asyncio.gather` starts its coroutines later, when a mapping you reuse in a loop holds the
  last user's value.

**`None` is the way to pass no limit** (PRD-F31): see the table above. Before, each of the others showed every row. What says so outright still passes: `true()`, `text('1 = 1')`, `{'match_all': {}}`.

**Caches** (PRD-C15, PRD-C19). With a `total_cache` or an `options_cache`, two users could share an entry where

- the SQL asks the database who the user is (`current_user`, `current_setting('app.tenant')`, a function of your own). Where the SQL shows it, nothing of the statement is kept now, whatever its
  `cache_namespace`;
- two limits give the same names their values the other way round, as "from me to them" and "from them to me" (SQLite, MySQL, MariaDB, SQL Server and asyncpg);
- a session of yours chooses the database by the mapped class or the statement (`get_bind()`);
- a `do_orm_execute` listener of your session, a `before_execute` one of your engine, an `execute_wrapper` of a Django connection, or a class of your own around a session, a connection, PyMongo's `Database`, a search client or its transport adds the user's tenant to each statement (`with_loader_criteria()`);
- a type of your own changes a value by who asks: what it sends is in the key, and the option list of a column it reads is not kept;
- a `TypeDecoder` or a `document_class` of your own reads a value by who asks: such option lists are not kept;
- under one `cache_namespace` two engines or two Django aliases are two databases, or a MongoDB limit names `$$USER_ROLES`. On SQL the user, host, port and database of the engine's URL are in the key now, on Django the alias; no password or token is.

**What an error tells:** an error of a `shape` hook's result no longer holds the row's values, and one of Django about a value in a `full_text_search` no longer shows it.

### More to know when you upgrade

- The SQL has more parentheses, which matters to a query plan you pinned by its text. Beside a child table (`ChildVectors`, `ChildText`) a limit with a subquery or SQL text stands in a subquery of its own.
- A total store that returns text or bytes, which raised `TypeError` or was shown as it is, has its totals counted each time.
- On OpenSearch and Elasticsearch dates are sorted to the millisecond: `date_nanos` values within one come in the order of the `unique_key`.
- Validation reports the first mistake of a list in a request, not all of them.

**If you followed older advice, look at your code:** `DjangoTable` advised `Exists()` without saying that it must compare with `OuterRef('pk')`; without that it holds for every row or for none. For a mapped class
`SQLTable` advised `Manager.__table__`, which holds the rows of every class that shares the table (single-table inheritance): use `select(Manager).subquery()`.

### Fixed

- `SearchTable` answers a page of a `date_nanos` column that ends on a document without a value; OpenSearch never did.
- A request that OpenSearch finds too large (over 512 words on `text+keyword` columns) is answered with `request_too_large` and not raised.
- An `exists()` over the chunk table alone no longer raises `InvalidRequestError` beside a `query_vector`.

### Changed in the guide

- Put your app's sign-in on the route, and render every column of a user's text with `DataTable.render.text()`: a cell is sent as it is stored, and DataTables writes it as HTML.
- What a limit does not do: a column that `RowHooks(shape=...)` drops can still be searched, and so guessed; `scope=user.tenant and ...` is no limit for a user whose tenant is `None`; a `None` in a limit shows the rows without a
  tenant; `term` on analysed text matches single words, so `acme` shows `Acme Labs`; a limit chooses documents and not their chunks; the order by relevance can tell whether a word is in anybody's document; the time an answer
  takes can tell a little about hidden rows.
- A `unique_key` must be unique among all tenants' rows, and a `cache_namespace` names a data source; put the user in it only where the
  search cluster itself hides documents by user (document-level security).
- The Django guide's `SQLTable` example left out the `is_active` filter of the view it replaces.

## [2.8.1] - 2026-12-24

**The notes of 2.8.0 gave wrong advice for a refused `scope` or `base_filter`, and following it can show every row to every user.** They said to put "the same words" into
`exists().where(...)`. An `exists()` that is not tied to the table's source holds for every row or for none, and the library does not refuse it.

**If you changed a filter for 2.8.0, look at each `exists()` you wrote.** Its own `where()` must compare with a column of the very object the table is built on. It shows every row, to a user with whom one is
shared, where

- it compares with the table inside the source: with `rows = select(docs).subquery()`, or an alias, as the source it must be `rows.c.id`, not `docs.c.id`;
- it is a relationship's `.any()` or `.has()` over such a source, as `Doc.shares.any(...)`: use `in_()` instead;
- it names the source in its `join()` or `select_from()`: `exists().select_from(shares.join(docs, shares.c.doc_id == docs.c.id))`;
- it compares with the source only in another subquery inside it;
- it reads a `lateral()` and compares none of the lateral's columns with the source.

**The safest way is `in_()`,** with a column of the source as the key: `rows.c.id.in_(select(shares.c.doc_id).where(shares.c.user_id == me))`.
The `select()` must name the source nowhere, at any depth: run alone, it lists the keys that user may see. For a key of several columns use one
`tuple_(...).in_(select(...))`, not an `in_()` for each column (SQL Server has no such form: use `exists()` there). A key of the table inside the source, `docs.c.id.in_(...)`, is refused. Then test the
filter with two users.

**The message of a refusal now says so,** and names the columns to use where the condition reads a table the source is made from. What is refused is as in 2.8.0: a right filter, such as "an admin sees
every row", can look like an `exists()` that is not tied. Every way out that the message and the guide name now has a test that counts the rows.

**Upgrade impact:** none. No name, answer or error code changes.

**Security:** corrects the advice for GHSA-5gm9-f46w-397w, whose text is corrected too. The versions it affects are the same.

### Added

- The guide's section "Graph data inside a SQL database" (#735): a table over the matches of a graph pattern on SQL Server, Oracle and PostgreSQL with Apache AGE,
  with the key such a table needs and a scope for one user's part. `docs/databases.md` says what each engine does differently. The library itself is unchanged.
- `docs/other-databases.md`: what works today on a database the library does not list (#741). With a SQLAlchemy dialect, `SQLTable` answers; the page says what can
  go wrong there and has a script that checks your database. Without one, it answers a request from a Python list with the public names, and lists what your app then writes itself.

### Changed

- `docs/versioning.md` says since 2.8.0 that a release may refuse a declaration, and not only a request, to close a security hole, which the notes of 2.8.0 left out. It now also says so of a declaration that
  can only be answered wrongly, such as the `DjangoTable` that 2.8.0 refuses.
- The notes of 2.8.0 below are corrected: on Elasticsearch a client's timeout, a 403, a 429 or a 5xx of the search that scores the documents raises, as one of the count does; and the event
  `datatables_vector_search_candidates`, at `INFO`, comes from Elasticsearch tables too.
- The guide sets `max_exact_rows` beside `candidates` on Elasticsearch, as `candidates` alone ends the exact answers to filtered requests (#727); the README names those answers.
- `docs/comparison.md` is read again from each project's current release (#427): mongo-datatables is new on the page, SpryMedia's releases on GitHub are named, and
  "Which to choose" names more cases where another project fits better.

## [2.8.0] - 2026-12-24

**A scope or a `base_filter` on another table, which nothing joins to the table's source, is refused on SQL.** The database paired every row with every row
of that table, so where one of its rows matched, **each user was shown every row**, and the only sign was SQLAlchemy's warning of a cartesian product. The
likeliest cases: the table's own model where the source is an alias or a subquery of it (`rows = select(docs).subquery()` with `scope=docs.c.tenant == 7`,
where `rows.c.tenant` is right), and a shares or members table without its join. It raises `SchemaError` now: a scope before any statement is sent, a
`base_filter` and the pair of a `FullTextSearch` when the table is built.

Every release before this one is affected, on `SQLTable` alone. To see whether your app is, run its tests with SQLAlchemy's warning turned into an error
(`pytest -W error::sqlalchemy.exc.SAWarning`): it is `SELECT statement has a cartesian product between FROM element(s)`. It is a Python warning, so a log holds it only
where the app captures warnings (`logging.captureWarnings(True)`), and an engine made with `enable_from_linting=False` gives none.

**When you upgrade:** search your code for `scope=` and `base_filter=` on `SQLTable`, and correct any that reads another table without joining it: use the
source's own columns, or a subquery (next paragraph). If one is refused, check who could see the rows before.

**Corrected on 2026-12-24: read the other table by `in_()`, with a column of the table's own source as the key:** `rows.c.id.in_(select(shares.c.doc_id).where(shares.c.user_id == me))`, where the table
is built on `rows`. The `select()` must name the source nowhere, at any depth: run alone, it lists the keys that user may see. For a key of several columns use one
`tuple_(...).in_(select(...))`, not an `in_()` for each column (SQL Server has no such form: use `exists()` there).

These notes first said to put "the same words" into `exists()`. An `exists()` limits the rows only if its own `where()` compares with a column of the source. Otherwise it holds for
every row or for none, and nothing refuses it. If you followed them, check each `exists()`: it shows **every row**, to a user with whom one is shared, where

- it compares with the table inside the source: with `rows = select(docs).subquery()`, or an alias, as the source it must be `rows.c.id`, not `docs.c.id`;
- it is a relationship's `.any()` or `.has()` over such a source, as `Doc.shares.any(...)`: use `in_()` instead;
- it names the source in its `join()` or `select_from()`: `exists().select_from(shares.join(docs, shares.c.doc_id == docs.c.id))`;
- it compares with the source only in another subquery inside it;
- it reads a `lateral()` and compares none of the lateral's columns with the source.

Then test the filter with two users.

Another table is joined only by a condition that must hold and is one comparison, each side of which reads exactly one table (`shares.c.doc_id == docs.c.id`);
by an `or_()` each part of which does so; and a table function's rows by what its arguments read.
**Some scopes that limited the rows rightly are refused too,** as their join is written another way. Write the condition inside `exists().where(...)`, with the source's own columns:

- a function over both tables (`func.ST_DWithin(zones.c.geom, places.c.geom, 5)`), an operator of your own (`.op('@>')`) or of PostgreSQL's arrays,
  JSONB and ranges (`.contains()`, `.contained_by()`, `.overlap()`, `.has_key()`), a difference of the two, `in_()` over the other's columns, a `case()`, or a condition in `cast()` or
  compared with true;
- a join in `text()` or `literal_column()`, or inside a `not_()`, beside a condition on the other table's column;
- a join in one part of an `or_()`: `or_(docs.c.owner == me, exists().where(shares.c.doc_id == docs.c.id, shares.c.user_id == me))`;
- the same value for both tables (`and_(people.c.id == 1, profiles.c.person_id == 1)`);
- a column of a `lateral()`: read the lateral's tables in the `exists()`, not the lateral.

A condition on a table of one row, such as a table of settings, is read by `select(settings.c.year).scalar_subquery()`.

The check finds a table that nobody joined. It does not judge the join, which may still hold for every pair of rows, and it does not read `text()`, a subquery
or Django's `extra(tables=...)`. It concerns `SQLTable` alone. A scope that is no SQL expression, such as plain text, a function or a `select()` (or its `scalar_subquery()`) without its `in_()`, now raises `TypeError`, as a
`base_filter` does.

**Two more limits that showed everything are refused:**

- **One of no conditions.** `or_(*(docs.c.team_id == team for team in teams))` for a user of no team, and on OpenSearch and Elasticsearch
  `{'bool': {'should': []}}`, showed every row; they raise `SchemaError`, wherever they stand in the limit. Use `docs.c.team_id.in_(teams)`, or
  `{'terms': {'team': teams}}`: an empty list then matches nothing. **A query builder hides the empty list:** it drops an empty
  `should`, and what it leaves limits nothing or, inside an "or", admits everything, unseen. Test the list before you build "one of" from it; so on Django, where an empty
  list of `Q()` joined by `|` is no condition.
- **A `scope` or `base_filter` on `SearchTable` or `MongoTable` that is no mapping.** `scope=user.tenant and {'tenant': user.tenant}` is `''` for a user without
  a tenant, which was taken for no limit; it raises `TypeError`. If your app passes `False` or `''` on purpose for "no limit"
  (`scope=not user.is_admin and {...}`), write `scope=None if user.is_admin else {...}`. A list of pairs and a Pydantic model raise too: pass `dict(pairs)` or
  `model.model_dump()`. `{}` still means no limit (**since 2.8.2 it is refused**: pass `None`).

Such a mistake raises also where the user's request holds one of its own, which was answered with its code before.

**A filtered search by meaning on Elasticsearch is exact up to 10,000 matching documents, and further where you allow it (#727).** Under a filter whose
documents lie far from the query, Elasticsearch fills the page with others than the nearest. A request with a filter (the user's, the `base_filter` or a
`scope`) now counts the documents it leaves and, up to `max_exact_rows` of them, 10,000 by default, scores each. Of the true nearest 10 of 140,416 abstracts under a
filter that kept the 7,021 farthest from the query, the page held 56% on the mean on 9.5.7 and 91% on 8.19.26, and holds all of them now.

**It is not fixed above that number.** By default a request whose filter leaves more documents answers as in 2.7.0, and now logs the WARNING
`datatables_nearest_rows_approximate`. Setting `max_exact_rows` higher fixes it, **where the server's memory holds the full vectors**: there 133,395
documents took 58 ms on 8.19.26 and 36 ms on 9.5.7. Where it does not, a large number does harm. 1,000,000 documents of 768 dimensions on 8.19.26 in 8 GB, `top_k` 100, median and 95th percentile (12 requests one at
a time, 60 at 20 at once, on a machine busy with other work, so 2.7.0's times too are higher than in its own notes below; the median and the percentile of the count are added to the score's):

| Documents the filter leaves | one request at a time, 2.7.0 | each scored | 20 at once, 2.7.0 | each scored |
|---|---|---|---|---|
| 10,000 | 0.28 s, 0.49 s | 0.26 s, 0.65 s | 1.4 s, 2.8 s | 0.8 s, 1.4 s |
| 100,000 | 0.24 s, 0.43 s | 0.75 s, 1.1 s | 1.7 s, 3.8 s | 2.1 s, 7.9 s |
| 500,000 | 0.28 s, 0.44 s | 1.1 s, 1.3 s | 0.5 s, 4.9 s | 4.8 s, **44 s** |

**A search finds a UUID as the table shows it, on every SQL database (#714).** Copied from the table into the search box, a UUID found nothing on SQLite and MySQL (a column declared
`as_uuid=False` aside), and on PostgreSQL a column declared `Uuid(as_uuid=False)` failed the request.

**`DjangoTable` answers more, and one shape it ranked wrongly is refused (#714):** a QuerySet filtered on a window function, a `TimeField` on MySQL and MariaDB and the way back of a
`GenericRelation` are answered; the related rows of a parent whose primary key a multi-table subclass does not share are refused.

These faults and others below came to light as every line of the library was changed in turn, 13,865 small changes, each run on the offline tests and, where those missed it, on every database and search engine that runs the line, to see whether a test notices (#714). Each change a caller can see now fails a test, but for 26 in cases that no app is expected to meet, and for the wording of messages.

**Upgrade impact:** no public name is removed. A `scope` or `base_filter` that reads a table nothing joins, that asks for one of no conditions, or that is of the wrong type now raises (above). One declaration must change: a `DjangoTable` that reads the related rows of a parent whose primary key its model does not share no longer builds, which stops an application at its start. An answer can change for a filtered request with a `query_vector` on Elasticsearch, for a text search on a UUID column that is
stored as 32 digits, and for a request with `ranked` over more matches than the search engine's window. Look here if you have one of these:

*An Elasticsearch table with `vector_search`:*

- A filtered request sends one more search, the count, and at most `max_exact_rows` matches one with an inline script. Under `nested_vectors` the count reads every nested vector the filter
  leaves; what that costs on a large index was not measured.
- Where Elasticsearch does not score the documents (it refuses scripts, the field holds bytes, or a shard fails), the request is answered as in 2.7.0, with a WARNING. A cluster that
  refuses scripts is told once for each client and not asked again until the application restarts: allow scripts, or set `candidates`. Anything else is tried again on every filtered request up to
  `max_exact_rows`, each with a count, a failed search and a WARNING; for a field that holds bytes, which no setting of the cluster helps, set `candidates`. A count answered in part or cut by a timeout is answered so too, with none; one
  that fails by a client's timeout, a 403, a 429 or a 5xx raises, and so does the search that scores, where 2.7.0 sent neither. Where scoring 10,000 documents nears the client's timeout, lower
  `max_exact_rows`. `check_vector_search` then logs a WARNING and returns False, so a start-up check that insists on True fails; so it does for a user who may
  read mappings and not search (403).
- The new WARNING comes on every filtered request above 10,000 matches. `max_exact_rows=10_000`, written out, keeps the answers and ends it.
- A table that sets `candidates` answers as in 2.7.0. Remove it, or set `max_exact_rows` beside it, for the exact answers.
- An exact answer is ranked by the declared `distance`: where the mapping ranks by another, which `check_vector_search` raises for, the order changes.
- On a field of the similarity `dot_product` a query vector that is not of unit length, which Elasticsearch refuses, is now answered where the answer is exact. Normalise it.

*An OpenSearch table with `max_exact_rows`:* it raises `SchemaError` at the first request with a query vector and in `check_vector_search`; it raised `ValueError` when the table was
built, which cannot know its engine. `SearchTable` takes it for Elasticsearch.

*A search engine table asked with `ranked`:* where more documents match than the index's `max_result_window` (10,000 by default), which takes a key field that is not unique in the index, a request in the list's order is answered with `page_out_of_range` and no
rows, where it answered a page that could lack the best ones (#730). Rank by a field that is unique in the index.

*A UUID column on SQL.* Where a UUID is stored as 32
hexadecimal digits (SQLite, MySQL and Oracle, MariaDB before 10.7 and, for `SQLTable` under SQLAlchemy 2.0, any MariaDB, and `Uuid(native_uuid=False)` anywhere), two searches that found a row no longer do: a whole UUID typed **without** its hyphens, and digits that a hyphen parts (`56781234` for
`...5678-1234...`). On a database's own UUID type, as PostgreSQL's, neither ever did. A UUID with its hyphens, as copied from the table, is now found everywhere. Only the search box, a column search and SearchBuilder's
text conditions (`contains`, `starts`, `ends` and their opposites) change: `=`, `!=`, lists and the order are as before, and `=` takes a UUID in any spelling.

*A `DjangoTable`* over a multi-table subclass that does not share its parent's primary key (it has one of its own, or the parent is its second) refuses that parent's related rows as `child_text` or as a vector's path, with `SchemaError` when the
table is built (#714). It ranked rows by other rows' texts or vectors. Declare the table over the parent model instead.

New is `max_exact_rows` for `SearchTable`; there is no new error code and no new log event. The event `datatables_nearest_rows_approximate` now comes from Elasticsearch
tables too, with the `cause` `filtered` above `max_exact_rows` and the new `cause` `refused` where the documents could not be scored, then with the attribute `error` unless the cluster refuses scripts.

**Security:** fixes GHSA-5gm9-f46w-397w (three limits of an app that were taken for no limit, above). `SECURITY.md` takes reports through GitHub's private
vulnerability reporting only.

### Added

- Elasticsearch: `VectorSearch(max_exact_rows=...)` on `SearchTable`, the most documents (nested vectors under `nested_vectors`) a filtered request is answered exactly for
  (PRD-D25, PRD-C21, #727, decision 042). With `candidates` beside it, `candidates` holds above that number.
- Documentation: a recipe for [a table linked to a graph view](docs/usage.md#a-table-linked-to-a-graph-view) of the same records, in both directions and on every backend (#734).
- Documentation: the first scores of a fresh OpenSearch 3.10 node can differ in the seventh decimal; pages and their order stayed the same (`docs/databases.md`, #734).

### Fixed

- OpenSearch and Elasticsearch: a request with `ranked` that more than `max_result_window` documents match no longer leaves some out with nothing
  said (PRD-F48, PRD-C12, #730). In the list's order it is answered with `page_out_of_range`, both counts and no rows, as the best-ranked document can be
  one the search did not read; it answered a page that could lack it. Under an applied order every page the window reaches from either end is now full. Only
  a key field that is not unique in the index can get there: 256 keys at most, each shared by many documents.
- PostgreSQL: a search by meaning over child rows above `max_exact_rows` names the true cause when none of the child rows it drew has a
  usable vector (PRD-D26, #731): the WARNING `datatables_nearest_rows_short` of cause `capped`, with the number of child rows drawn. It took them
  for none, and so logged the cause `short` or, with pgvector's iterative scans off, raised `SchemaError` about settings that have no part in it.
- PostgreSQL: `check_vector_search` no longer advises a unique index PostgreSQL refuses (PRD-D25, #739). On a partitioned table a key can be held unique only
  together with every partition column, so where another column partitions the table the WARNING now says that filtered requests are answered exactly, up to
  500,000 matching rows. So do the WARNINGs of a key not held unique and of a table others inherit from, and all three name `max_exact_rows`, which
  gives up exact answers, only for where those take too long. The check still returns False in each case.
- OpenSearch: `check_vector_search` no longer logs `datatables_vector_search_candidates` for a field under the `binary` encoder without a `mode` or a
  `compression_level`, whose neighbours OpenSearch does not score again, nor before it raises `SchemaError` (PRD-D25, #739). It now logs it for the
  `flat` method, which OpenSearch compresses unasked. The PRD names the `sq` encoder on `lucene`, which was logged already.
- The PRD and `docs/differences.md` say that a request to Elasticsearch replaces a mapping's larger `oversample`, and how to bring its number back, and the PRD that
  a page there could miss most of the nearest documents under a filter far from the query (PRD-C21, #739).
- PostgreSQL: a text search on a column declared `Uuid(as_uuid=False)` answers; it raised the database's error, as PostgreSQL has no `ILIKE` for a UUID (PRD-F23, #714).
- Where a UUID is stored as 32 hexadecimal digits, as on SQLite and MySQL, a search finds it as the table shows it (PRD-F23, #714), a `UUIDField` of Django and an app's type over `Uuid` included. Except on a column declared `as_uuid=False`, a search that held a hyphen found none.
- `DjangoTable` answers a QuerySet filtered on a window function (Django 4.2's `filter()` on `RowNumber()` and the like, for the newest row of each group), where the table shows
  one path twice, as one that shows its key does, and a `nearest_child_filter` on one; the database refused the SQL (#714).
- `DjangoTable` answers each row once for a `.distinct()` QuerySet that joins over a many-valued relation where the table shows a window function (#714); a row came once for each place it had.
- `DjangoTable` answers a QuerySet filtered over the way back of a `GenericRelation` (its `related_query_name`), which gives each row once; it raised `SchemaError` for repeated rows (#714).
- `DjangoTable` on MySQL and MariaDB answers a table with a `TimeField` (#714); it raised `AttributeError`.
- `DjangoTable` no longer joins related rows to the wrong rows for a multi-table subclass that does not share its parent's primary key (PRD-D26, PRD-F50, #714): it refuses the relation.
- MySQL: a query vector is refused with `SchemaError` also when another request connects the engine at the same moment (PRD-D25, #714); its first request could get
  the database's error for pgvector's SQL.

## [2.7.0] - 2026-12-23

**A search by meaning on Elasticsearch finds what its default mappings lost (#721).** They search rounded vectors, so up to 2.6.0 a page could
miss many of the true nearest documents, with nothing logged. On 140,416 arXiv abstracts, without a filter, under a category and under
a filter that keeps 70%, a page of the nearest 10 or 100 now holds 98.5% of them or more on average, and 89% at worst; it held 83 to
98%, and 50% at worst.

**It takes longer.** Unless `candidates` says otherwise, each shard searches at least 2,000 vectors and, on a rounded mapping, scores them again. On 8.19 over
1,000,000 documents, whose vectors 8 GB of memory did not hold, the slowest of the cases measured went from 43 to 90 ms (a category, `top_k` 100), and the
largest increase was 62 ms (24 to 86, no filter, `top_k` 100). Over the 140,416 abstracts a request takes 6 to 34 ms in all, for 4 to 17 up to 2.6.0. Where that is
too long, give the vectors memory or set the new `candidates`: at 1,000, a `top_k` of 10 kept 100% over the 1,000,000 documents in about 60 to 75% of the default's
time ([what each number gives](docs/usage.md#how-many-neighbours-to-ask-for)).

**Known limit on Elasticsearch (#727):** under a filter whose documents lie far from the query a full page can still miss most of the nearest, with nothing
logged. Of the nearest 10, under filters made to be far, 21 to 99% came back on average, by version and state of the index, and at worst none; among 3,370
synthetic documents in a field mapped `hnsw`, which rounds nothing, 8.19 found none of them. `candidates=10_000` finds more, and in that last case all ten
([the entry](docs/databases.md#elasticsearch-scores-many-neighbours-again-and-can-miss-the-nearest-under-a-far-filter)).

**Disk-based OpenSearch fields get their speed back (#722)** with `VectorSearch(candidates=...)`: on OpenSearch 3.10 with 300, a page of the nearest 10 took 15 to 56 ms
over 1,000,000 documents where 2.6.0 takes 22 to 307, and held all of them without a filter, under a category and under a filter that keeps 70%; under a filter
whose documents lie far from the query it holds far fewer. Unset, OpenSearch is asked as in 2.6.0. `candidates` works on both engines, and a SQL table refuses it.

**Upgrade impact:** no request changes that carries no `query_vector`. With one:

- `SearchTable` on Elasticsearch: other documents and other times, as above. The library sends a `rescore_vector` with an `oversample` of 1.0, which replaces the one a mapping sets, a larger
  one and a 0 included. No setting gives the request of 2.6.0 back.
- `check_vector_search` on PostgreSQL can return False where it returned True, for an index that serves no filtered request between 10,001 and 500,000 matching rows (#724):
  a start-up check that insists on True then fails. Where the key's values are unique, add a unique index on it. Otherwise, and for a table others inherit from, set
  `max_exact_rows`; above it the index answers, and can miss most of the nearest rows.

New are the parameter `candidates` and the log event `datatables_vector_search_candidates` at `INFO`; there is no new error code. The `SyncTable` and `AsyncTable`
Protocols are unchanged. Changed are PRD-C21 and PRD-D25.

**Security:** none; this release fixes no known vulnerability. `SECURITY.md` takes reports through GitHub's private
vulnerability reporting only.

### Added

- `VectorSearch(candidates=...)`: how many neighbours OpenSearch and Elasticsearch are asked for in each search of the nearest documents
  (PRD-D25, #722). On a disk-based OpenSearch 3.10 field, which 2.6.0 made slow, 300 found all of the nearest 10 in 15 to 56 ms over 1,000,000
  documents, without a filter, under a category and under a filter that keeps 70%, where the default takes 22 to 307. Under a filter whose
  documents lie far from the query fewer neighbours lose more. Unset, the library chooses. A SQL table refuses it.
- `check_vector_search` names each disk-based or compressed OpenSearch index at `INFO` while `candidates` is unset, as
  `datatables_vector_search_candidates`, a new log event; its result is unchanged.

### Fixed

- Elasticsearch: a search by meaning finds the documents its default, rounded mappings lost (PRD-C21, #721, decision 042); the shares and the times are at the top.
  Each shard searches six times `top_k` documents and at least 2,000, and scores as many again on a rounded mapping. A field mapped `hnsw` is searched as
  widely, 1 to 23 ms more a request on the 140,416 abstracts. Under a filter whose documents lie far from the query many are still missed (#727).
- An app's own class derived from elasticsearch-py's client is taken for Elasticsearch's, and is no longer sent OpenSearch's form of
  a search by meaning, which Elasticsearch refuses.
- PostgreSQL: the WARNING `datatables_nearest_rows_approximate` no longer says that an index answered where the column may
  have none and the rows are exact (PRD-C21, #724).
- PostgreSQL: `check_vector_search` logs a WARNING, and returns False, for an index that serves no filtered request between
  10,001 and 500,000 matching rows, while `max_exact_rows` is unset and `top_k` is at most 100: the database does not hold the key unique, or
  other tables inherit from the table (PRD-D25, #724).

## [2.6.0] - 2026-12-23

**Known limit on Elasticsearch, as in every release (#721):** a search by meaning can return a full page that misses some of
the true nearest documents, with nothing logged. On its default mappings 87 to 97% of the nearest 10 came back on average
over 140,416 arXiv abstracts, and 30% at worst; under a filter whose documents lie far from the query it can be none. The request
that finds them took 0.5 to 1 s on 8.19 over 1,000,000 documents that memory did not hold, so this release leaves the
request as it was; 2.7.0 mends it but for a filter whose documents lie far from the query (#727). On 2.6.0, a field mapped `index_options: {"type": "hnsw"}` loses
less, at the price of memory, but on 8.19 under such a filter it can lose as much. [The entry](docs/databases.md#elasticsearch-scores-many-neighbours-again-and-can-miss-the-nearest-under-a-far-filter)
has the figures of both releases on the default mappings.

**Disk-based vector fields on OpenSearch get much slower (#722):** those mapped `mode: on_disk` or, as OpenSearch's documentation
says today, with a `compression_level` of `4x` or more. A search by meaning finds more of the nearest documents there, but
OpenSearch reads up to 10,000 full vectors a shard for it. Measured with `on_disk` on OpenSearch 3.10 over 1,000,000 documents
that memory did not hold, at a `top_k` of 10: a request without a filter took 70 ms for 21, one under a category 795 ms for 117,
and one under a filter that keeps 70% of the documents 577 ms for 29. On 2.19 it was 140 to 286 ms for 21 to 90 over 140,000
documents; 1,000,000 were not measured there. Map the field without either setting, or set `candidates`, which came with 2.7.0.
No default is disk-based.
[The entry](docs/databases.md#opensearch-is-asked-for-more-neighbours-than-the-page-holds) has every figure.

**A search by meaning on PostgreSQL no longer fills a page with wrong rows under a filter (#704).** Up to 2.5.0, when
more rows matched a request's filters than `max_exact_rows` (10,000 by default) and lay far from the query, such as a
category about another subject, the vector index could answer with hardly any of the true nearest rows. On 140,416 arXiv
abstracts, searched under categories other than the query's own, a page of the nearest 100 held 73% of them on average,
and less than half in 23% of the requests; it now holds 99.8%, and 88% at worst. Rows the index serves are only as good as the
index: at a `top_k` of 10 the worst page held 4 of 10, and under an IVFFlat index the pages it served for such categories
held 80% of the nearest 100 on average and 44% at worst ([the entry](docs/databases.md#a-filter-far-from-the-query-can-fill-the-page-with-wrong-rows)).

**Some filtered requests take longer.** With `max_exact_rows` unset, a filtered request that more than 10,000 rows match
first reads the 1,000 rows nearest the query and keeps those the filter lets through (about 20 ms); when they are too
few, every matching row is measured, up to 500,000: about 0.2 s at 100,000 matching rows and 1 s at 500,000 (768
dimensions, two parallel workers). Check the timeouts of such routes. Above 500,000 the index answers as before, now with
the WARNING `datatables_nearest_rows_approximate`. `max_exact_rows=10_000` gives 2.5.0's behaviour back. A request
without a filter on a plain table or model is unchanged; over a select, a join or a QuerySet that can leave rows out it
counts as filtered.

**OpenSearch finds the nearest documents it missed (#704).** `SearchTable` asked it for `top_k` neighbours, and OpenSearch
asked for so few can fill the page with others: under a filter whose documents lie far from the query, and on 2.19 also
without a filter. The request now asks for 10,000 with a filter, else for twice `top_k` and at least 500; the page still
takes `top_k`. The share of the true nearest on the page, on average and at worst, and the median time, over the same abstracts:

| OpenSearch | `top_k` | with a filter, 2.5.0 | 2.6.0 | without, 2.5.0 | 2.6.0 |
|---|---|---|---|---|---|
| 3.10 | 10 | 99%, 50%, 8 ms | 100%, 100%, 15 ms | 99%, 80%, 7 ms | 100%, 90%, 9 ms |
| | 100 | 96%, 44%, 10 ms | 100%, 99%, 17 ms | 95%, 70%, 10 ms | 100%, 94%, 11 ms |
| 2.19 | 10 | 90%, 10%, 6 ms | 100%, 100%, 39 ms | 86%, 0%, 5 ms | 100%, 100%, 10 ms |
| | 100 | 97%, 46%, 12 ms | 100%, 100%, 41 ms | 96%, 66%, 8 ms | 100%, 95%, 12 ms |

Over 1,000,000 documents OpenSearch 3.10 takes 8 ms without a filter at a `top_k` of 10, as before, and 20 such requests at
once 87 ms for 29 (on a machine under other load, so at most that). On a field in memory filtered
requests were not measured at that size, nor 2.19, nor the new request on `nested` vectors at any.

Still missed: `faiss` on a merged index, without a filter, keeps 88% of the nearest 100, as in 2.5.0
([the entry](docs/databases.md#opensearch-is-asked-for-more-neighbours-than-the-page-holds)).

**On Oracle a table can ask for its vector index (#691).** Set `max_exact_rows` on a table with an HNSW index, and above
that many matching rows a request without a filter takes the index's answer: 9 ms instead of about 0.5 s at 140,000 rows,
with 99.8% of the true nearest 100 on average and 94% at worst. A request with a filter takes the 1,000 rows nearest
without it, and measures every matching row where they do not suffice. Left unset, every answer on Oracle stays exact,
and over child vectors it does so with the setting too.

**Upgrade impact:** no request changes that carries no `query_vector`. With one:

- PostgreSQL, `max_exact_rows` unset, more than 10,000 matching rows, and a filter: other rows and other times, as above,
  and more statements: a catalogue lookup and the probe for a `top_k` up to 100, and where these do not answer, a second
  count before the exact query. A request without a filter over a select or a join, with a `top_k` above
  100, is now measured row by row up to 500,000 rows. `max_exact_rows=10_000` restores 2.5.0's answers.
- PostgreSQL, the same requests where the 1,000 nearest rows cannot be read: the column has only an index with a WHERE clause (2.5.0
  could use it under a matching filter), the key and the vector come from two tables (on Django, a vector across a forward
  path), the database does not hold the key unique, or other tables inherit from the table. Each measures every matching row, from 10,001 to 500,000. The same
  setting brings the index back.
- PostgreSQL with pgvector 0.8 and both iterative scans off: a filtered request above 10,000 rows, which raised
  `SchemaError`, is now answered up to 500,000.
- `check_vector_search` now returns False for an index on another expression of the vector column (PostgreSQL), and for a
  `max_exact_rows` on a column without an HNSW index (Oracle): a start-up check that insists on True then fails.
- **Oracle, a table that already sets `max_exact_rows`:** 2.5.0 ignored it and answered exactly at every size. Above it,
  a request without a filter now gets the vector index's answer where the column has one, 99.8% of the true nearest 100
  on average and 94% at worst as measured with an HNSW index; with an IVF one alone, which Oracle can take there too, 96.8% and
  92% on other, synthetic data. A request with a filter and a `top_k` up to 100 can get it too, where the 1,000
  rows nearest without the filter hold a full page: 99.8% or more of the true nearest 100 on average and 96% at worst, and at a
  `top_k` of 10 at worst 70%. Remove the setting to keep every answer exact. Child vectors stay
  exact either way.
- `SearchTable` on OpenSearch: every request with a `query_vector` asks for more neighbours, so it can find more of the
  nearest documents and take longer, as in the table; on a disk-based field, much longer, as above. Nothing gives the old request back. On Elasticsearch nothing changes.

There is no new parameter and no new error code. New is the log event `datatables_nearest_rows_approximate`. The
`SyncTable` and `AsyncTable` Protocols are unchanged. Changed are PRD-C11, PRD-C21, PRD-D25, PRD-D26 and section 5.

**Security:** none; this release fixes no known vulnerability. `SECURITY.md` takes reports through GitHub's private
vulnerability reporting only.

### Added

- A tested Oracle Text recipe for the text half of a query text (PRD-F50, #694): any word of the text, each once, no
  text raises. CI runs Oracle with Oracle Text.
- Oracle: a `max_exact_rows` the table sets asks for the column's HNSW index above it (PRD-C21, #691, decision 041), and
  `check_vector_search` warns where the column has none. An index of another distance, or one a restart left unloaded,
  raises nothing: the rows are right and each such request measures the whole table.

### Changed

- PostgreSQL, `max_exact_rows` unset (PRD-C21, #704, decision 039): the probe, the exact answer up to 500,000 matching
  rows and the WARNING above it. The probe runs for a `top_k` up to 100 where the database has a full HNSW or IVFFlat
  index of the declared distance and holds the row's key unique; else the request goes to the exact answer.
- OpenSearch (PRD-C21, #704, decision 042): the `knn` clause's `k` is 10,000 with a filter, else twice `top_k` and at least 500.
- The usage guide says when a text beside the vector helps the ranking and when it does not, measured on four judged
  corpora; the fusion gets no weight (#650, decision 040).
- The documentation says why MariaDB's search by meaning stays exact (#692, decision 036).

### Fixed

- `check_vector_search` on PostgreSQL reports an index on another expression of the vector column, such as
  `l2_normalize(embedding)`, which serves no request (#715).
- On SQL Server, the message of a server without vectors names SQL database in Fabric.

## [2.5.0] - 2026-12-22

**Known limit of every release with `vector_search` on PostgreSQL, this one included (#704):** a search by meaning can
return a full page of wrong rows, with nothing logged. It happens when an HNSW index answers, more rows match the
filters than `max_exact_rows` (10,000 by default), and the rows the filters keep lie far from the query, such as a
category about another subject. Measured at 100,000 rows of 768 dimensions under a filter keeping the 30% farthest from
the query, a page of 10 held 1 to 6% of the true nearest rows. **What to do:** set `max_exact_rows` above the number of
rows with a vector your filters can leave (over child vectors, their child rows),
`VectorSearch('embedding', 768, max_exact_rows=40_000)`; every answer up to it is exact, in about 0.09 s for 30,000
matching rows of 768 dimensions and 0.27 s for 100,000. A fix is planned for the next release (#704). Measured on
pgvector 1.0.0 with HNSW; pgvector 0.8.7 with `relaxed_order` and `halfvec` columns do the same. IVFFlat, OpenSearch and
Elasticsearch are not measured: assume the same of them. SQLite, DuckDB, Oracle, MariaDB and SQL Server answer exact
and do not have it ([the entry](docs/databases.md#a-filter-far-from-the-query-can-fill-the-page-with-wrong-rows)).

This release brings search by meaning to four more databases, each exact at every size and with no index to build:
`SQLTable` answers a `query_vector` on DuckDB, Oracle, MariaDB and SQL Server 2025, with child vectors, a query text and
the row fields, as on PostgreSQL. `DjangoTable` shows the columns of a row's nearest child and ranks a query text over a
related model's texts, and `SearchTable` shows each document's distance and the columns of its nearest nested vector.

**Fix your Django full-text recipe:** the guide's `DjangoTable` recipe of 2.2.0 to 2.4.0 passed `'search_vector'` to
`SearchRank` as a name, so every match scored alike and the rows came in the order of their keys. Pass
`F('search_vector')`, as the guide does now.

New are one declaration, `NestedVectors`, from `datatables_backend.opensearch` and `datatables_backend.elasticsearch`;
and the `DjangoTable` options `nearest_child_columns`, `nearest_child_filter` and `child_text`. There is no new
parameter or error code. Changed are PRD-D25, PRD-D26, PRD-F50, PRD-C6, PRD-C21 and section 5.

**Upgrade impact:** nothing changes for a table that declares none of the new options and a request that sends what
2.4.0 answered, except: a `query_vector` on DuckDB, Oracle, MariaDB and SQL Server 2025, which raised `SchemaError`, is
now answered (`DjangoTable` still raises on every database but PostgreSQL), and the `SchemaError` on any other SQL
database names the databases that answer; on a `mysql` dialect that has not connected yet, that request opens the
connection before it raises, to tell MariaDB from MySQL, and SQL Server before 2025 is asked for its edition, once for
each engine, before it raises; a `distance_column` on `SearchTable`, which raised `ValueError`, is now taken; and a
`DjangoTable` full-text query that raises now raises `TypeError` naming only the exception's type, where the app's own
exception came through. The `SyncTable` and `AsyncTable` Protocols are unchanged.

**Security:** none; this release fixes no known vulnerability. `SECURITY.md` takes reports through GitHub's private
vulnerability reporting only.

### Added

- Search by meaning on four databases through `SQLTable` (PRD-D25, PRD-C21), with child vectors, a query text, child
  texts and the row fields; every answer is exact, so `max_exact_rows` has no effect, and `extension_schema` and
  `vector_type='halfvec'` raise `SchemaError`. `check_vector_search` checks the column on each.
  - DuckDB 1.1 or later (#648, decision 034): a list or an array of `FLOAT` or `DOUBLE`; about 0.09 s at 1,000,000 rows
    of 768 dimensions. Before DuckDB 2.0 a zero vector under cosine ranks farthest instead of being left out.
  - Oracle Database 23.4 or later through python-oracledb (#646, decision 035): a dense `VECTOR` column of FLOAT32
    values; exact with a vector index on the column too; 0.94 s at 1,000,000 rows of 768 dimensions. SQLAlchemy's
    cx_Oracle dialect is refused, and Oracle Text is not tested (#694).
  - MariaDB 11.7 or later (#649, decision 037): a `VECTOR` column, cosine and l2, under a `mariadb` or a `mysql` URL;
    0.39 s at 100,000 rows of 768 dimensions. `distance='inner_product'` raises, as MariaDB has none.
  - SQL Server 2025 (#647, decision 038): a `VECTOR` column of at most 1,998 float32 values; 71 ms at 100,000 rows of
    768 dimensions. An older server is refused by its edition and release. Azure SQL and
    SQL database in Fabric are not refused, and not run in CI.
- `DjangoTable`: `nearest_child_columns` shows fields of the related row nearest to the query vector, and
  `nearest_child_filter`, a `Q`, keeps the related rows that are ranked and shown (PRD-D26, #682).
- `DjangoTable`: `child_text='chunks'` ranks a query text over the texts of a reverse foreign key or a many-to-many, a
  row by its best related row, read through the related model's default manager (PRD-F50, #678).
- `SearchTable`: `distance_column`, and `nested_vectors=NestedVectors('chunks', columns=[...])` for the columns of the
  nearest nested vector (PRD-D25, PRD-D26, #681), read by one more search of the page's documents, which needs inline
  scripts on the cluster.

### Changed

- Oracle: the keys of a query text without a vector are bound padded to a power of two, so the server parses at most 11
  statements instead of one for each number of keys (#646).
- `DjangoTable`: rows selected by key (a `DISTINCT ON` QuerySet, or one grouped over a many-valued relation) carry no
  `Meta.ordering` of the model, a sort nothing read (#693).

### Fixed

- The guide's `DjangoTable` full-text recipe ranked nothing (#688): see "Fix your Django full-text recipe" above.
- Oracle on SQLAlchemy 2.0: a value cast to text carries a length, where searches on numbers, dates and other columns
  failed with ORA-00906 (#698). CI runs Oracle on the oldest SQLAlchemy supported.
- The documentation gave 65 to 86% as the worst share of the true nearest rows under a filter; it states what was
  measured since (#704).

## [2.4.0] - 2026-12-22

This release takes search by meaning beyond PostgreSQL and beyond the vector. `SQLTable` on SQLite with the sqlite-vec
extension answers a `query_vector` exactly at every size, with child vectors and a query text beside it, as on
PostgreSQL. A query text ranks rows on its own, with no vector declared or sent, and over a child table of texts, a row
by its best child. A query text may be 1,000 characters long. Each row can carry its distance to the query vector and the
columns of its nearest child row. And the usage guide shows a table called from the app's own code, without a DataTables
client.

**Fix your full-text recipe:** the usage guide's PostgreSQL and `DjangoTable` full-text recipes of 2.2.0 to 2.3.1
required every word of the text to match (`websearch_to_tsquery`), so a sentence matched no row, and beside a query
vector the rows were ranked by the vector alone, with no error. Replace them with the guide's new recipes, which match
any word, each word once, from the first 255 characters (decision 032 gives the cost).

New are one declaration, `ChildText`, from `datatables_backend.sqlalchemy`; the `FullTextSearch` option `top_k`; the
`VectorSearch` option `distance_column`; the `ChildVectors` options `columns` and `unique_key`; and the `SQLTable`
option `child_text`. There is no new parameter or error code. Changed are PRD-D25, PRD-D26, PRD-F14, PRD-F49, PRD-F50,
PRD-C6, PRD-C21 and section 5. Not in this release: the distance and a nested vector's fields on `SearchTable` (#681),
a nearest child's columns and a ranking over child texts on `DjangoTable` (#682, #678), and the search by meaning on
the other SQL databases (v2.5.0).

**Upgrade impact:** nothing changes for a table that declares none of the new options and a request that sends what
2.3.1 answered, except where 2.3.1 refused: a `query_text` without a `query_vector`, which raised `TypeError`, is now
answered by the full-text ranking alone; a `full_text_search` without `vector_search`, which raised `TypeError` when the
table was built, is now taken; a `query_text` of 256 to 1,000 code points, which was answered with `value_too_long`, is
now ranked (above 1,000 `value_too_long` stays, with a message that names `query_text` and its bound); and on SQLite a
`query_vector`, which raised `SchemaError`, is now answered where the app loads sqlite-vec on each connection, and
raises naming the extension where it does not. A `FullTextSearch` with a `top_k` other than the table's
`VectorSearch`'s raises `ValueError` when the table is built. On another SQL database the `SchemaError` of a query
vector names PostgreSQL with pgvector and SQLite with sqlite-vec. The `SyncTable` and `AsyncTable` Protocols are
unchanged.

**Security:** none; this release fixes no known vulnerability. `SECURITY.md` takes reports through GitHub's private
vulnerability reporting only.

### Added

- Search by meaning on SQLite through sqlite-vec (PRD-D25, PRD-C21, #640, decision 030): one exact draw at every size,
  the query vector bound as float32 bytes, the vector column a BLOB of `dimensions` float32 values, and the draw's keys
  read back as one JSON array; `max_exact_rows` has no effect there. `extension_schema`, `vector_type='halfvec'` and
  `distance='inner_product'` raise `SchemaError` before any query on SQLite. `check_vector_search` reports an extension
  that is not loaded and counts the malformed stored vectors. `DjangoTable` on SQLite still raises, as Django has no
  vector field there.
- Child vectors and a query text beside the vector on SQLite (PRD-D26, PRD-F50, #642, decision 031): each child row's
  distance once, then the least per row, at every size; 1.3 s unfiltered at 1,000,000 child rows of 768 dimensions
  without an index, 52 ms under a filter that leaves 3% with one. The usage guide gives an FTS5 recipe, run as printed
  by a test.
- A full-text ranking over a child table (PRD-F50, #643): `child_text=ChildText(source, parent_key)` beside
  `full_text_search` on `SQLTable` scores a row by its best-matching child row; the fusion stays by row. On SQLite the
  scores are computed in a subquery FTS5 accepts (`bm25()` is refused inside an aggregate).
- Rows ranked by a query text alone (PRD-F50, #603): `query_text` without `query_vector` on any `SQLTable`,
  `DjangoTable` or `SearchTable` with `full_text_search`, with or without `vector_search`: the `top_k` rows the query
  ranks best under every filter, best first, a tie by the key. `FullTextSearch(query, top_k=None)` sets the number:
  `None` takes `VectorSearch`'s `top_k`, else 100.
- The distance and the nearest child's columns as row fields (PRD-D25, PRD-D26, #602, decision 033):
  `VectorSearch(..., distance_column='distance')` gives every row of every answer its distance to the query vector,
  and `ChildVectors(source, parent_key, columns=[Column('chunk_text', field='text')], unique_key=...)` the columns of
  its nearest child row with a usable vector, a tie by the lower `unique_key`; `None` without a query vector, a usable
  vector or a finite distance. They are read by one more statement for the page's rows, are shown, never searched or
  ordered by, and a client lists them as columns that only render. `DjangoTable` takes `distance_column`;
  `SearchTable` refuses it with `ValueError` (#681).
- The usage guide: a table called from the app's own code, without a DataTables client (#644), its block run as
  printed by a test.

### Changed

- A `query_text` holds up to 1,000 code points, the search box's text 255 as before (PRD-F14, PRD-F50, #645): a fixed
  bound, as an option would let an app choose a cost of seconds (decision 032 gives each backend's). A client can now
  send a text of 1,000 code points; an app that wants a shorter one checks the text itself before `fetch`, as it does
  before it embeds it ([the usage guide](docs/usage.md#fused-with-a-full-text-ranking)).

### Fixed

- The usage guide's PostgreSQL and `DjangoTable` full-text recipes matched no row for a sentence (#645): see "Fix your
  full-text recipe" above.

## [2.3.1] - 2026-12-21

This release makes a request cheaper and changes no answer. On SQL a request whose total and option lists come from
their caches no longer compiles the statements of its cache keys each time (0.89 to 0.50 ms on SQLite for a request
with a base filter, the total and three cached lists), the pane counts are built only when the request asks for them,
and on SQL, and on MongoDB without an options cache, the pane `searchPanesLast` names, when its own selection is the
only filter, is grouped once instead of twice. Writing the answer skips the walk for rows of plain values
(`model_dump_json()` of 1,000 rows of 20 plain cells: 4.0 to 2.5 ms). Inside, the large modules are split into private
packages, every block of the package is at radon grade A (complexity 1 to 5), and gates in pre-commit and CI hold
complexity, duplicated code, import layering, dead code and the statements of a plain request per backend.

**Upgrade impact:** none for code that uses the public modules; no change to it is needed. They export the same names
with the same signatures, and a cache key's text is unchanged, so a shared total or options cache stays warm across the
upgrade. Private names (those starting with `_`) moved: `datatables_backend._plan`'s search-by-meaning helpers and
option lists are in `_meaning` and `_lists`, and the backends' internals in `_sqlalchemy`, `_opensearch`, `_mongodb`
and `_django`; code that imported them must follow.

**Security:** none; this release fixes no known vulnerability.

### Changed

- SQL: the compiled SQL of a cache key's statements is kept in the library's compiled-statement cache under
  SQLAlchemy's own cache key for the statement, and the request's bound values are read each time, so a value the app
  changes in place, by reassignment, through `callable_` or through `.params()` keys its own entry (#666). A statement
  SQLAlchemy cannot key is compiled each time, as before.
- SQL: the pane count statements, and with a query vector the last pane's draw, are built only when the request asks
  for counts (#625; 2.0 to 1.3 ms a request on SQLite with five cached lists).
- SearchPanes on SQL, and on MongoDB without an options cache: where nothing but the pane's own selection filters (the
  pane `searchPanesLast` names), its counts are its totals and the rows are grouped once (PRD-R8, #633).
- The answer's rows: a row whose values are all of the plain types the backends read (text, numbers, `bool`, `None`,
  `Decimal`, dates, times, `timedelta`, `UUID`) is passed on without the walk for binary values (#634).
- Internals: `sqlalchemy`, `opensearch`, `mongodb` and `django` are split into private packages, `protocol` gives up
  `_cells` and `_plan` gives up `_meaning` and `_lists`; rules shared by the backends live in the core (#617 to #631,
  #652). Gates in pre-commit and CI's lint job: xenon at grade A for every block, `scripts/duplicate_check.py`,
  import-linter contracts for the layering, vulture with a whitelist and ruff's `ERA`, and a pinned statement count
  per backend (#589, #619, #620, #624, #653).

## [2.3.0] - 2026-12-21

This release lets a document keep many vectors, one per chunk, and be found by its nearest one, on every table that runs
a search by meaning. `DjangoTable` takes it through the reverse foreign key of a chunk model,
`vector_search=VectorSearch('chunks__embedding', 1536)`, as `SQLTable`'s `child_vectors` does since 2.2.0, and a path of
another shape across a many-valued relation raises naming the part that breaks it. `SearchTable` takes a `nested` field,
`vector_search=VectorSearch('chunks.embedding', 1536), nested_vectors='chunks'`, on OpenSearch and Elasticsearch; the
engines count documents, so a draw holds `top_k` documents whenever that many match. On OpenSearch before 3.5.0 such a
table finds no row under any filter other than exact values (a search text, a range, a test for a value, the table's
`base_filter` and scope included), as the engine's nested `knn` query finds no document under such a filter (measured
from 2.19.7 to 3.4.0; k-NN #2990, fixed in 3.5.0): `check_vector_search` warns there, and the usage guide states it
where the option is declared. The check also closes a trap of 2.2.0: on OpenSearch a vector field inside a nested field,
declared without `nested_vectors`, found no row on every request while the check passed.

New is one table option, `nested_vectors` on `SearchTable`; there is no new declaration, parameter, requirement or error
code. Changed are PRD-D26 (its `DjangoTable` and `SearchTable` paragraphs), PRD-D25 (the check's reading of a dotted
field's path and of the server's version) and section 5 (the entry for OpenSearch before 3.5.0). Not in this release: a
row's nearest chunk's own columns beside it (#602), and a text ranking without a vector (#603).

**Upgrade impact:** nothing changes for a table without a search by meaning, and the `SyncTable`, `AsyncTable`,
`VectorMappingClient` and `AsyncVectorMappingClient` Protocols are unchanged. On `SearchTable`, `check_vector_search` of
a vector field with a dot in its path (`meta.embedding`) also calls the client's `field_caps` (the privilege
`check_mapping` needs): on OpenSearch a nested field on the path without `nested_vectors` now raises, where 2.2.0 passed
a table that found no row; on Elasticsearch it logs a WARNING and returns False, where 2.2.0 returned True; and a client
without `field_caps`, or a server that refuses it, now gets a WARNING and False for any such field, a plain object
(`meta.embedding`) included, where 2.2.0 returned True. With `nested_vectors` on OpenSearch the check also calls
`info()`, which needs `cluster:monitor/main`; without it the check returns False with a WARNING. On `DjangoTable` a
`vector_search` path across a reverse foreign key, which raised `SchemaError`, now names child vectors.

**Security:** none; this release fixes no known vulnerability.

### Added

- Several vectors per row on `DjangoTable` (PRD-D26, #600): `vector_search=VectorSearch('chunks__embedding', 1536)`, a
  path across a reverse foreign key of the model to the related model's vector field, ranks each row by its nearest
  related vector, as `SQLTable`'s `child_vectors` does. A path of another shape across a many-valued relation (a
  many-to-many, a `GenericRelation`, a foreign key to another column than the primary key or to the model itself, an
  inherited vector field, a hop before or after the reverse foreign key), or a `unique_key` other than the primary key
  beside it, raises `SchemaError` naming the part and the shape that works, where it raised one for any many-valued
  path.
- Several vectors per document on OpenSearch and Elasticsearch (PRD-D26, #601): `SearchTable(...,
  vector_search=VectorSearch('chunks.embedding', 1536), nested_vectors='chunks')` ranks each document by its nearest
  vector in a `nested` field, with the request's filters on the document's fields inside the draw. On OpenSearch the
  draw is a `nested` query around the `knn` query; on Elasticsearch the top-level `knn` on the path, unchanged. On
  OpenSearch before 3.5.0 such a table finds no row under any filter other than exact values (a search text, a range,
  a test for a value, its `base_filter` and scope included): the engine's nested `knn` query finds no document under
  such a filter (k-NN #2990), fixed in 3.5.0 (measured 2.19.7 to 3.4.0); `check_vector_search` logs a WARNING below 3.5.0 and when it cannot read the
  version (`info()`).
- `check_vector_search` reads the path of a dotted vector field through the client's `field_caps` (PRD-D25): on
  OpenSearch a nested field `nested_vectors` does not name, or `nested_vectors` naming an object field, raises
  `SchemaError`; on Elasticsearch each logs a WARNING; a nested field inside another raises on both. A client without
  `field_caps`, or a server that refuses it, gets one WARNING that the path is not checked; `VectorMappingClient` and
  `AsyncVectorMappingClient` are unchanged, and a field without a dot is checked as before.

### Fixed

- On OpenSearch a `vector_search` on a nested field (`chunks.embedding`) found no row on every request, without an
  error, and `check_vector_search` passed it (PRD-D26, #601): the check now raises naming `nested_vectors`.

## [2.2.0] - 2026-12-21

This release completes search by meaning. 2.1.0 ran it on PostgreSQL with pgvector; now `SearchTable` runs it on
OpenSearch and Elasticsearch with the same `vector_search=VectorSearch(...)` and `query_vector=`, every filter of the
request inside the engine's nearest-neighbour query. A full-text ranking can be fused with it on every table that has
one (`SQLTable`, `DjangoTable`, `SearchTable`): declare `full_text_search=FullTextSearch(query)` and pass the user's
words as `query_text=` beside the vector, and the rows the app's own full-text query ranks and the nearest rows are
fused by Reciprocal Rank Fusion. On `SQLTable` a document split into chunks can keep its vectors in a child table,
`child_vectors=ChildVectors(chunk_table, 'document_id')`, a document ranked by its nearest chunk. A `halfvec` column, or
a `vector` column under a `halfvec` index, takes `vector_type='halfvec'`, for models of up to 4,000 dimensions. A fix
keeps PostgreSQL from switching a filtered search to a cached plan that never uses the vector index: from the sixth
search of one shape on a connection under asyncpg (the eleventh under psycopg 3 when each request commits) it ran 30 to
2,700 times slower, measured on a table of 1 million rows. The usage guide now recommends `hnsw.iterative_scan =
relaxed_order`, measured to keep more of the true nearest rows than pgvector 1.0.0's default.

New are three declarations (`FullTextSearch`, `ChildVectors`, and `VectorSearch`'s `vector_type`), three table
options (`full_text_search`, `child_vectors` on `SQLTable`, and `vector_search` on `SearchTable`), one parameter
(`query_text`), `check_vector_search` and `check_vector_search_sync` on `SearchTable`, the client protocols
`VectorMappingClient` and `AsyncVectorMappingClient`, and three requirements (PRD-D26, PRD-F50, PRD-O11), with changed
rules PRD-D25, PRD-F49, PRD-C11, PRD-C21, PRD-A6 and goal 2. No error code is added. Not in this release:
`DjangoTable` over a child table (#600), the search engines' nested vectors (#601), a chunk's own columns beside its
row (#602), and a text ranking without a vector (#603).

**Upgrade impact:** nothing changes for a table without `vector_search`, and the `SyncTable` and `AsyncTable` Protocols
are unchanged. With `vector_search` on PostgreSQL: `check_vector_search` now logs a WARNING and returns False for an
HNSW index under `hnsw.iterative_scan = strict_order`, pgvector 1.0.0's default, where 2.1.0 returned True; set
`relaxed_order` as the usage guide shows (it applies to the app's own vector queries too, whose rows then need sorting
by distance), or accept the WARNING. The WARNING `datatables_nearest_rows_short` carries a new field, `cause` (`short`,
or `capped` for a child table's draw, which also gives `drawn`). Each search's statement text now ends its `WHERE` with
a number of its own, such as `4611686018427387917 >= 0` (`pg_stat_statements` still counts one statement), and takes one
place in the driver's prepared-statement cache, so an app statement unused through the last 100 statements on a
connection is prepared again (docs/databases.md gives the drivers' numbers).

**Security:** none; this release fixes no known vulnerability.

### Added

- Search by meaning over a child table of vectors on `SQLTable` (PRD-D26, #579): `child_vectors=ChildVectors(source,
  parent_key)` beside `vector_search`, whose `field` then names the child's vector column. A row's distance is that of
  its nearest child vector; the filters and `recordsFiltered` stay the rows'. `max_exact_rows` counts the child rows
  with a vector: at or below it the nearest rows are exact, above it one draw of `max_exact_rows` child rows is grouped, and when it
  holds fewer than `top_k` rows the WARNING `datatables_nearest_rows_short` gives `cause` `capped` and `drawn`. Its
  `cause` is `short` for an index's short answer (PRD-C21). `check_vector_search` checks the child's table.
- A full-text ranking fused with search by meaning on `SQLTable`, `DjangoTable` and `SearchTable` (PRD-F50, PRD-O11,
  #580, #599):
  `full_text_search=FullTextSearch(query)` beside `vector_search`, and `fetch(..., query_text=)` beside
  `query_vector`. The rows the app's full-text query matches, best score first, and the nearest rows are fused by
  Reciprocal Rank Fusion (k 60), the `top_k` best kept; ties go by the place among the nearest rows, then among the
  text matches. The text is read as the search text is (`invalid_character`, `value_too_long`). On `SQLTable` the
  callable is called once, when the table is built, with a bind parameter for the text; on `SearchTable` it returns a
  query, put in `bool.must` beside the filters in `bool.filter`, on OpenSearch and Elasticsearch alike.
- Search by meaning on OpenSearch and Elasticsearch (PRD-D25, PRD-F49, PRD-C21, #577, #578): `SearchTable` takes
  `vector_search=`, and `fetch` and `fetch_sync` take `query_vector=`, as `SQLTable` does. One search draws the `top_k`
  nearest documents with every filter of the request inside its `knn` clause, sorted by the score and then the key; the
  page and the SearchPanes counts find them again by `_id` under the same filters. The answer is the engine's at every
  size, so `max_exact_rows`, `extension_schema`, `vector_type='halfvec'` and a `top_k` above `max_result_window` raise
  `ValueError` when the table is built. `check_vector_search(client)` and `check_vector_search_sync(client)` read the
  field's mapping and raise one `SchemaError` for what does not fit, a space other than `distance` names among it; their
  clients are the new protocols `VectorMappingClient` and `AsyncVectorMappingClient`. On Elasticsearch the draw is a
  top-level `knn` with `num_candidates` twice `top_k` (at least 100), and the check reads a `dense_vector`'s `dims`,
  `element_type`, `index` and `similarity`; `dot_product`'s unit-length rule is Elasticsearch's to enforce.
- `VectorSearch(..., vector_type='halfvec')` (PRD-D25, PRD-F49, #576): the distance is computed in pgvector's half
  precision, for a `halfvec` column or a `vector` column under a `halfvec(dimensions)` expression index, whose HNSW
  index holds up to 4,000 dimensions where one on `vector` holds 2,000. Both the column and the query vector are cast
  to `halfvec(dimensions)`, the one form both indexes serve; a query-vector element beyond halfvec's 65,504, as
  pgvector rounds it, raises `ValueError` before anything is sent. `check_vector_search` checks the column's type and
  finds an index on an expression over the column; a `halfvec` column under the default `'vector'` is a WARNING
  naming the fix. `vector_type='vector'`, the default, changes nothing.

### Changed

- The `SchemaError` of a short draw with both iterative scans off, and the usage guide, recommend
  `hnsw.iterative_scan = relaxed_order` where they named `strict_order`, on pgvector 1.0.0 too; `check_vector_search`
  logs a WARNING for an HNSW index under `strict_order`, pgvector 1.0.0's default (PRD-C21, PRD-D25, #607). Measured:
  `strict_order` cannot give back a nearer row it finds late, and kept 0.906 of the true best 100 rows of a draw of
  10,000 where `relaxed_order` kept 0.998. The library sorts its drawn rows itself.
- The `ValueError` of a query-vector element beyond 3.4028235e38 names single precision, in which pgvector and the
  search engines store a vector, not pgvector alone (#577).

### Fixed

- A search by meaning on PostgreSQL slowed down from the sixth run of the same draw on one connection under asyncpg,
  or the eleventh under psycopg 3 when each request commits (PRD-F49, #609): the driver prepared it, and PostgreSQL's
  generic plan for it never used the HNSW index under a filter (1,460 ms against 44, measured). Each request's draw now
  carries a number of its own in its text, so it is planned for its own vector and filters, and the rows are the
  index's answer on every request, as on a connection's first ones (the generic plan scanned every row the filters leave instead).
  Nothing is asked of the adopter.
- A query vector under cosine whose every element rounds to 0 in the column's precision (`real`, below about 7e-46)
  raises `ValueError` as the zero vector does (PRD-F49, #576); before, the request found no row without a word.
- `check_vector_search` reported an expression index over a `vector` column (a `halfvec(n)` cast) as no index; it now
  names its operator class and the declaration it serves (PRD-D25, #576).

## [2.1.0] - 2026-12-20

This release lets a table run a search by meaning itself. On PostgreSQL with pgvector, `SQLTable` and `DjangoTable`
take a declared vector column, `vector_search=VectorSearch('embedding', 1536)`, and `fetch` and `fetch_sync` take
`query_vector=`, the vector of the user's words from the app's own model: the rows are at most `top_k` of those the
base filter, the scope and every filter of the request leave, the nearest to the vector, nearest first when the request
applies no order of its own (set `order: []` on the page). The filters apply inside the search, so a narrow filter
still shows up to `top_k` rows, where a `ranked` list found beforehand (1.6.0) keeps only the listed rows that pass
it. Up to `max_exact_rows` matching rows (10,000 by default) the nearest rows are exact; above it they are the answer
of the adopter's vector index. On pgvector 0.8.x, which managed services ship, that answer needs one setting: at 0.8.x's
defaults every request above `max_exact_rows` raises `SchemaError`, an unfiltered one too (40 candidates for a `top_k`
of 100), until `hnsw.iterative_scan` is on. The usage guide gives it as a setup step, and the error names the
statements. An optional check at start-up, `check_vector_search` on either table, reads the catalogue and the settings
and reports what would break a request. The usage guide shows the declaration, the route and each step it needs;
decision 029 records the spike and its measurements.

New are one parameter (`query_vector`), one declaration (`VectorSearch`, with `field`, `dimensions`, `distance`,
`top_k`, `max_exact_rows` and `extension_schema`), one table option (`vector_search`), two methods on `SQLTable` and
`DjangoTable` (`check_vector_search`, `check_vector_search_sync`), three log events (the WARNINGs
`datatables_nearest_rows_short`, `datatables_nearest_rows_lost` and `datatables_vector_search_check`), four requirements
(PRD-D25, PRD-F49, PRD-O10, PRD-C21), the exception in goal 2, and changed rules PRD-C11, PRD-A6 and PRD-R8. No error
code is added, and no pgvector Python package is needed. Not in this release: a `halfvec` column (#576), OpenSearch and
Elasticsearch (#577, #578), several vectors per row (#579), and fusion with a text search (#580).

**Upgrade impact:** nothing changes for a table without `vector_search`. A class of your own that a type checker
matches against the `SyncTable` or `AsyncTable` Protocol keeps matching: `query_vector` is not in the Protocols.

**Security:** none; this release fixes no known vulnerability.

### Added

- `VectorSearch(field, dimensions, *, distance='cosine', top_k=100, max_exact_rows=None, extension_schema=None)`,
  passed as `vector_search=` to `SQLTable` (PRD-D25, #570, #573): the source's vector column, its length (1 to
  16,000), the distance its index is built for (`'cosine'`, `'l2'`, `'inner_product'`: pgvector's `<=>`, `<->`,
  `<#>`), the most rows one request keeps (1 to 1,000), the most matching rows for an exact answer (`None` means
  10,000; at least `top_k`), and the schema pgvector is installed in when the search_path does not reach it. A
  declaration that breaks a rule raises when it is built. First sentence of PRD-D25: "A table may declare one vector
  column, with its dimensions and its distance, that a query vector is compared with."
- `query_vector=` on `fetch` and `fetch_sync` of a table with `vector_search` (PRD-F49, #570). It is a filter of the
  request: `recordsTotal` and the cache keys are unchanged, and `recordsFiltered` is the number of rows kept, at most
  `top_k`. A row whose vector is NULL, or a zero vector under cosine, takes no part. The search text keeps its meaning,
  so the route clears it once the vector answers it. The app's mistakes raise `TypeError` or `ValueError` before
  anything is queried, with a message that never quotes the vector: another length than `dimensions`, an element that
  is no real number, NaN, infinite or beyond what pgvector stores, a zero vector under cosine, `ranked` beside it, or
  a unique key of several columns. A NumPy array passes without the library importing NumPy. On another database
  than PostgreSQL the request raises `SchemaError` before any query, after those mistakes, so an app's tests on SQLite
  find them. First sentence of PRD-F49: "A query vector passed to `fetch` for one request limits the rows of that
  request to at most `top_k` rows, those the database finds nearest to it by the table's declared distance (PRD-C21),
  among those the base filter, the scope and every filter of the request leave."
- Nearest first (PRD-O10, #570): with no applied order the rows come nearest first, a tie broken by the unique key in
  the key column's own order; with a column order the query vector only filters. First sentence: "With a query vector
  and no applied order in the request, the rows come nearest first, a tie in distance broken by the unique key."
- Exact up to `max_exact_rows` (PRD-C21, #571): a count of the matching rows with a vector, cut at the bound + 1,
  decides. At or below it every matching row is measured and sorted; above it the query is the one the index serves,
  and its answer is ranked again by distance and key. An index answer of fewer than `top_k` rows reads the
  iterative-scan settings on the same connection: with neither `hnsw.iterative_scan` nor `ivfflat.iterative_scan` on
  (or pgvector before 0.8.0) it raises `SchemaError`, whose message names both settings with their values, the
  statements that turn one on and the floor 0.8.0; otherwise the rows found are kept and the WARNING
  `datatables_nearest_rows_short` names the vector field and the bound. A short answer is never run again exactly.
  First sentence: "On SQL, when at most `max_exact_rows` rows with a vector match a request's filters, the nearest rows
  are exact; above it they are the database's answer under the adopter's index and settings."
- The WARNING `datatables_nearest_rows_lost` (PRD-F49, #570): the page found fewer of the nearest rows by their key
  than the search kept, which a row changed between the two statements does now and then, and a key column declared
  with another type than the database stores does steadily. It gives the number lost and the key column.
- SearchPanes within the nearest rows (PRD-R8, #572): with `cascade` or `viewTotal` and a query vector, a `count` is
  taken within the request's nearest rows, and the `searchPanesLast` pane's within the nearest rows of the request
  without its selection.
- `DjangoTable` takes `vector_search=` and `query_vector=` (#573): the vector field is named as a column's `field`
  names its own (a field, a forward path or an annotation); pgvector's `VectorField` works as it is.
- `check_vector_search(source)` and `check_vector_search_sync(source)` on `SQLTable` (PRD-D25, #574), and on
  `DjangoTable`, which takes a QuerySet and checks its database (#587): optional, at start-up, reading only the
  catalogue and the settings. One `SchemaError` lists every finding by which a request can raise (another database, no
  pgvector or one before 0.8.0, the extension in another schema than declared or off the search_path, a missing vector
  column or one that is no `vector` of `dimensions`, both iterative scans off). The WARNING
  `datatables_vector_search_check` names each finding that costs speed or that it could not check (no index, an index
  for another distance, an index whose own scan is off while the other's is on, a `vector` column without dimensions,
  a source that is no table, a view; on `DjangoTable`, a forward path or an annotation). It returns `False` exactly
  when it logged a WARNING, and `True` when it found nothing.

### Changed

- PRD-C11: with a query vector, the nearest-rows query, the count that decides PRD-C21 and, for a short answer, the
  reading of the setting may run before a refusal, beside the counts; the filtered count is the number of rows kept,
  so `page_out_of_range` is decided by it. First sentence: "To decide PRD-C10, the filtered count, plus the total count
  when PRD-C8 does not reuse it, may run before the page query; with a query vector, so may the nearest-rows query,
  the count of matching rows that decides PRD-C21 and, for a short answer, the reading of the database's setting;
  these are the only queries that may run before a refusal."
- PRD-A6: "The page query is built entirely before anything runs; the queries of PRD-C11 run before it is sent, and
  their results only fill its values or choose among statements already built." Before, only the count of PRD-C11
  ran first.
- PRD-R8: "In a request that filters nothing else, selecting an entry finds exactly its `total` rows, unless ..."
  (before: "Selecting an entry finds exactly its `total` rows"), since a query vector is a filter too.
- Goal 2: "Search by meaning (PRD-F49) exists only on the tables PRD-D25 names; it is not in the `SyncTable` /
  `AsyncTable` Protocols." `MongoTable` has none; OpenSearch and Elasticsearch follow (#577, #578).

Settled in review (decision 029): `search[value]` keeps its meaning beside a query vector, and the recipe clears it;
the rows carry no score, the rank being their order (a score would be a wire contract that differs by distance and by
engine); `top_k` is at most 1,000, 100 by default, and `max_exact_rows` 10,000 by default.

### Documentation

- docs/usage.md shows a table that runs the search by meaning itself: the declaration, the route that passes
  `query_vector`, each step it needs, `top_k` and `max_exact_rows`, the index, the setting pgvector 0.8.x needs and
  the check at start-up. docs/databases.md adds pgvector's versions and bounds, and the WARNING
  `datatables_nearest_rows_lost`; docs/differences.md gives each difference of a search by meaning its reason (#575).
- docs/django.md: DjangoTable's check, and where to run it (#587).

## [2.0.0] - 2026-12-20

This major release makes `DTResponse.to_dict()` return the answer's JSON values: the values `model_dump_json()`
writes, as Python's `json` module reads them back. A date becomes its ISO 8601 text, a `Decimal` text, a set or a
tuple a list, a mapping's keys text, and a float NaN or infinity `None`, so Flask's `jsonify`, Django's `JsonResponse`
and `json.dumps` send the client the values a FastAPI route annotated `-> DTResponse` sends. Before, `to_dict()` kept
Python values, which each framework's encoder wrote its own way or refused. A value of a row that no JSON can hold now
fails `to_dict()` itself with the message that names the column and the fix. This is the only change from 1.6.0; it
breaks code that reads Python values from `to_dict()`, and changes what some routes send.

**Upgrade impact:** a FastAPI route annotated `-> DTResponse` or `-> dict[str, Any]` sends the same bytes as before.
A FastAPI route without a return annotation that returns `to_dict()` changes on the wire: a `Decimal` arrives as text
where it was a number (`"1.10"` for `1.1`), a `timedelta` as an ISO 8601 duration where it was a number of seconds,
and a NaN or an infinity as `null` where the route failed. A client that does arithmetic on such a value parses it
first; an app that wants the old form casts the column in its query or in a row hook. Code that reads row values from
`to_dict()` gets JSON values now: `row['born'].strftime(...)`, arithmetic on a `Decimal`, a comparison with an `Enum`
member and a nested mapping's integer key (`{1: 'one'}` becomes `{'1': 'one'}`) break. Read `response.data`, which
keeps the rows' values untouched. A Flask or Django view that returns `to_dict()` sends ISO 8601 dates now, where Flask
sent an HTTP date and Django cut a time to milliseconds; Django's durations change form (`P1DT02H00M03.500000S` becomes
`P1DT2H3.5S`); and a NaN or an infinity arrives as `null`, where both wrote the bare words `NaN` and `Infinity`, which
a strict JSON parser (the browser's `JSON.parse`) refuses. A client that parses the old forms needs the new ones. An app
whose own encoder writes a value Pydantic cannot (orjson with `OPT_SERIALIZE_NUMPY` and a numpy array in a row, a Flask
JSON provider with a `default`) gets a `PydanticSerializationError` from `to_dict()`: hand `model_dump()` to that
encoder instead. `model_dump()` writes binary values as text or hex, like every dump; only `response.data` holds them
as bytes.

**Security:** none; this release fixes no known vulnerability.

### Changed

- **Breaking:** `DTResponse.to_dict()` returns `model_dump(mode='json')`, the JSON values `model_dump_json()` writes,
  where it returned `model_dump()`'s Python values (PRD-R5, #559). A value of a row that no JSON can hold fails
  `to_dict()` with the message that names the column, the value's type and the fix, inside Pydantic's
  `PydanticSerializationError`; before, the framework's encoder failed later with its own bare error.

### Documentation

- docs/usage.md: outside FastAPI, `to_dict()` is the dict to hand a framework; the paragraph on each framework's own
  encoding of Python values, and docs/flask.md's note on Flask's date format, are gone.

## [1.6.0] - 2026-12-20

This release adds `ranked=` to `fetch` and `fetch_sync` on every table, for a semantic search or any other ranking the
app computes: the app passes the row keys it found, best first, and the table answers with those rows, under the base
filter, the scope and every filter of the request, in the list's order when the request applies no order of its own
(set `order: []` on the page). The list is a filter: `recordsTotal` and the cache keys stay as they were, and the
filtered count and SearchPanes' counts are taken under it; a list holds at most 256 different keys, each one condition
of the request's budget. The usage guide shows the route from a pgvector query, or from a separate vector database, to
`ranked`; decision 028 records each backend's design and its measurements. New are one parameter (`ranked`), two
requirements (PRD-F48, PRD-O9), one changed rule (PRD-D23) and one name sent to OpenSearch and Elasticsearch: each key's
clause is named `datatables_backend.ranked.` and the key's place. No error code, log event or setting is added.

**Upgrade impact:** nothing changes for a request that passes no `ranked`. Two things you may notice: on `SearchTable`,
a unique key of one column declared `searchable=False` may now declare a whole-number kind, which raised `SchemaError`
before (PRD-D23); and a class of your own that a type checker matches against the `SyncTable` or `AsyncTable` Protocol
must take the `ranked` keyword to keep matching.

**Security:** none; this release fixes no known vulnerability.

### Added

- `SQLTable` and `DjangoTable` take `ranked=` on `fetch` and `fetch_sync`: a list of row keys, best first, such as a
  semantic search answers (#547, #549). The rows are those whose unique key the list holds, together with the base
  filter, the scope and every filter of the request; with no applied order they come in the list's order. It is a
  filter: `recordsTotal` and both caches' keys are unchanged, and the filtered count and SearchPanes' counts are taken
  under the list. The key column stores whole numbers, text or UUIDs in a SQLAlchemy type or a `TypeDecorator` over one,
  and each key is of the kind it stores (a whole number within signed 64 bits); a list holds at most 256 different keys,
  each taking one condition of the request's budget. A key either ranks the row the database matched for it at the key's
  place (a row matched under another spelling of a key, as a collation that ignores case matches one, comes after the
  ranked rows) or is refused: the app's mistakes raise `TypeError` or `ValueError` before anything is queried.
- `MongoTable` takes `ranked=` too (#550), with the same rules. A field declares no type, so each key is sent as it is
  passed: an `ObjectId`, a `str`, an `int` within signed 64 bits or a `uuid.UUID` (under a `uuidRepresentation`), and
  a key of another kind than the stored values matches no document. Text of 24 hex digits also matches the `ObjectId`
  of that text, as a row shows an `ObjectId`, so ids taken from the rows match. A whole double or `Decimal128` that
  MongoDB finds equal to an `int` key ranks at its place. The ranking compares keys as PyMongo decodes them, so a list
  is refused for a database whose codec options hold a `TypeDecoder` or a `document_class` other than PyMongo's own,
  and for a key column declared `many=True`.
- `SearchTable` takes `ranked=` too (#551), for OpenSearch and Elasticsearch. The key column's declared type decides a
  key's kind: a `str` for a string column, matched on its keyword field, and an `int` within the range of a whole-number
  kind (`byte` to `unsigned_long`); any other key column refuses a list, and so does a list of more different keys than
  the table's `max_result_window`. Each key is a named `term` clause, and a row ranks at the place of the key the
  cluster reports it matched, so a row ranks at its key's place whatever its `_source` holds, a value its key field's
  normalizer matched included. The `SyncTable` and `AsyncTable` Protocols take `ranked=` now.

### Changed

- `SearchTable`: a unique key of one column may declare a whole-number kind, `IndexColumn(..., number='long')` and the
  like, when it is declared `searchable=False`, which raised `SchemaError` before, as no filter read the kind; a ranked
  list checks its keys against it (PRD-D23, #551).

### Documentation

- docs/usage.md shows the route of a semantic search (pgvector on the same session, or a vector database of its own)
  whose keys go to `fetch` as `ranked`, and each step it needs; decision 028 records each backend's design and its
  measurements; SvelteDT's answer set holds three answers of a ranked list (#552).
- Outside FastAPI, the README and the route without FastAPI in docs/usage.md now send `model_dump_json()` or
  `model_dump(mode='json')`, not `to_dict()`. `to_dict()` leaves its Python values to the framework's encoder, which,
  depending on the framework, writes dates its own way, refuses a time, a timedelta or a set, and writes NaN as text
  that is not JSON. On FastAPI, a route that returns `to_dict()` raises Pydantic's bare error for a value no JSON can
  hold; one that returns the `DTResponse` raises the message that names the column. `to_dict()` itself is unchanged
  until 2.0.0 (#559).

## [1.5.3] - 2026-12-19

This release names the column and the fix when a row value cannot be written as JSON. A value no JSON can hold, such
as an app's own object from a `PickleType` column or a row hook, now fails the JSON dump (`model_dump_json()`, a
FastAPI route that returns the `DTResponse`, the Flask and Django recipes) naming the column, the value's type and the
fix, where it gave Pydantic's bare "Unable to serialize unknown type". A route that returns `to_dict()` still raises
that bare error when the framework writes such a value, as `to_dict()` keeps it for the framework to write. Binary
values inside a set or as a mapping's key are written as text or hex, like any other binary value.

**Upgrade impact:** no change to your code is needed. In `to_dict()` too, a set holding a binary value is written as
a list, and a mapping's binary key as text; `response.data` keeps the values as the rows hold them.

**Security:** none; this release fixes no known vulnerability.

### Fixed

- A row value that no JSON can hold, such as an object of the app's own type from a `PickleType` column or a row
  hook, failed the JSON dump with Pydantic's bare "Unable to serialize unknown type", which names neither the column
  nor the fix. The error now names the column, the value's type and the fix: cast the column in SQL, or shape the
  value with `RowHooks(shape=...)`. Pydantic raises it inside its own `PydanticSerializationError`. A dataclass or a
  model that holds bytes that are not UTF-8 gets the same message, where it gave only the `UnicodeDecodeError`'s. A
  failure inside a serializer of the app's own stays Pydantic's own error. `to_dict()` keeps such a value, so a route
  that returns it raises Pydantic's bare error when the framework writes it.
- A binary value that is not UTF-8 inside a set or a frozenset (a pickled value, a row hook's) or as a mapping's key
  made the answer a server error. It is now written as hex, and as its text where it is UTF-8, like any other binary
  value; such a set is written as a list, so two members that read alike are both kept. A mapping whose binary key
  would read as hex like one of its text keys (`{b'\xff': 1, 'ff': 2}`) fails the JSON dump naming the column,
  rather than dropping an entry.

## [1.5.2] - 2026-12-19

This release fixes a server error: a row with a binary value that is not UTF-8, such as a hash or a `BINARY(16)` UUID
in a `BLOB`, `BYTEA` or `VARBINARY` column, could not be written as JSON. Such a value is now written as hex; one that
is UTF-8 is written as its text, as before.

**Upgrade impact:** no change to your code is needed. `to_dict()` gives text where it gave `bytes` for a binary cell;
`response.data` keeps the values as the rows hold them.

**Security:** none; this release fixes no known vulnerability.

### Fixed

- A row's binary value that is not UTF-8 (a `BLOB`, `BYTEA` or `VARBINARY` column, a hash or a `BINARY(16)` UUID)
  made the answer a server error on SQL and Django, or from a row hook on any backend: no JSON holds it. Every dump
  now writes it as hex, and a binary value that is UTF-8 as its text, as before; a `bytearray` and a `memoryview`
  (psycopg's `bytea`) too. A column that holds both kinds shows both; cast it in SQL or shape it in a row hook for
  one. `to_dict()` gives the same text where it gave `bytes`, which no JSON encoder takes; `response.data` keeps the
  values as they are.

## [1.5.1] - 2026-12-19

This release fixes cases that answered wrongly or with a server error. On OpenSearch, a substring search now handles
every character a keyword normalizer folds to `*`, `?` or `\`, and a cross-cluster answer that a remote cluster gave
only in part raises `PartialResultError`. On MongoDB, a row holding a regular expression, a timestamp, binary data
that is not UTF-8 or another value with no JSON form is answered, not a server error. On SQL, a column whose
`with_variant` type differs on the database is searched and listed as that type, and a page past the last row no
longer runs its query.

**Upgrade impact:** no change to your code is needed. A `MongoTable` row now shows such BSON values as MongoDB's
relaxed Extended JSON; a row hook still receives PyMongo's values. On SQL an `Integer` whose variant is a `BigInteger`
takes the wider range on that database.

**Security:** none; this release fixes no known vulnerability.

### Fixed

- On OpenSearch a substring search with a character that a keyword normalizer folds to `*`, `?` or `\` is sent so the
  server reads it as that character, for every such character: those whose NFKC or NFKD form is the mark (the small
  and vertical forms joined the three fullwidth ones), and the low asterisk and the asterisk operator, which
  `asciifolding` folds. Inside such a search a combining mark, a format character and a symbol that folds to letters
  (`™`) no longer take a backslash, which a normalizer turned into a class the server refused or a wrong match.
- A cross-cluster answer is partial, and raises `PartialResultError`, when a remote cluster answered in part or is
  still running (Elasticsearch's `_clusters.partial` and `running`), or fewer clusters are `successful` than its
  `total`; before, only a skipped or failed one counted (PRD-E9).
- A `MongoTable` row that held a regular expression, a timestamp, MinKey, MaxKey, a DBRef, a date outside Python's
  (`DatetimeMS`) or binary data that is not UTF-8 made the answer a server error: no response can be written from
  them. Each is now shown as MongoDB's relaxed Extended JSON (`{"$binary": ...}`, `{"$timestamp": ...}`), and a DBRef
  as its document. This happens after the row hooks, which receive the values as before. Binary data of subtype 0
  (`bytes`) that is UTF-8 is shown as its text, as before; binary data of another subtype (a UUID PyMongo does not
  decode, say) is always Extended JSON, so one field has one shape: such a value whose bytes happened to be UTF-8 was
  shown as that text before.
- On SQL a condition and an option list read a column as the type its `with_variant` gives it on the database: a
  `String` that is PostgreSQL's `INET` or Oracle's `BINARY_DOUBLE` there was searched, matched and listed as text,
  which the server refused (`function lower(inet) does not exist`, a float binder given `abc`). An integer whose
  variant is an integer takes the variant's range only where it holds the declared one: an `Integer` that is a
  `BigInteger` on a database refused `3000000000` there.
- On SQL a `start` at or past the filtered count taken for the request runs no page statement, which sorted every
  matching row to skip them all (PRD-C3); past a total read from the total cache the page still runs.

## [1.5.0] - 2026-12-19

This release fixes two security vulnerabilities. A request can no longer make the server spend memory or CPU out of
proportion to its size: requests over 1,024 columns or 32,768 values are refused before they are read, SQL statements
use a bounded cache of their own, and the FastAPI dependency answers a body or query string over 2 MiB with 413. The
total and option-list caches now key each entry by whose data it is: the new `cache_namespace` parameter of `fetch`
and `fetch_sync` names a data source that several processes share. It also fixes how Oracle `NUMBER`, DuckDB's wide
integers, SQL Server's `TINYINT` and binary and other non-text columns are searched, and three `DjangoTable` cases.

**Upgrade impact:** no change to your code is needed. A cache that several processes share (a store in Redis, say)
shares nothing between them until you pass `cache_namespace`; a request over the new bounds, which was answered
before, is refused as malformed (HTTP 422, or 413 over 2 MiB in the FastAPI dependency).

**Security:** fixes GHSA-6gxx-h2mv-fg2h (unbounded memory and CPU while a request is parsed, planned and compiled)
and GHSA-535f-p7jj-33cx (caches shared between two data sources the cache key could not tell apart).

### Added

- `fetch` and `fetch_sync` take `cache_namespace`, the app's name for the data source, on every table. The total and
  option-list caches share entries between processes only under it (PRD-C15).

### Changed

- **Upgrade note:** a total or option-list cache that several processes share (a `TotalStore` in Redis, say) shares
  nothing between them until the app passes `cache_namespace`: each process keys its entries by its own engines and
  clients. Give each database, cluster, MongoDB deployment or tenant whose rows differ a name of its own. A store
  without expiry grows by each process's keys.

### Fixed

- The total and option-list caches of every backend keep apart two data sources that one URL or one set of names could
  not tell apart: two engines of one URL that reach different databases (a `creator`, as cloud SQL connectors build
  one, `connect_args`, a `do_connect` hook, an in-memory SQLite), two schemas an engine's `schema_translate_map`
  picks, two clusters with an index of one name, two MongoDB deployments with a database and a collection of one
  name, and two users' clients of one MongoDB cluster, which PyMongo compares equal. One table and one cache could answer one source's request with the other's total or option values
  (GHSA-535f-p7jj-33cx). A key now holds the app's `cache_namespace`, else the engine's pool or the client, and the
  statement or query sent with each bound value written exactly. A source the table does not recognise, and a request
  with a bound value that has no exact text (a set, a numpy array, whose `repr` may shorten it), read and keep nothing
  in a cache. `DjangoTable`'s key holds the database alias too.
- A request is refused as malformed (HTTP 422 in the FastAPI adapter) when it holds more than 1,024 columns or more
  than 32,768 values in all, before any part of it is read (PRD-P22). Before, a JSON body was read whatever it held,
  and memory grew about 600 times its size; a flat request is counted by the segments and values of its keys before
  they are put together, each pair counting at least one, and a flat key of more than 64 segments or 1,024
  characters is refused. A multi-dict is read in one pass. Reading a request costs at most a constant times its size
  in bytes; bound the size in the server or the proxy. A request over these bounds that was answered before (in full, or with `request_too_large`) is now refused
  (GHSA-6gxx-h2mv-fg2h).
- A request over the budget of 960 conditions builds no query, and its global, fixed and grouped searches are built
  over all their columns only until the budget is passed; on SQL a request of 30 KB took a second to refuse, and one
  of 23 KB held 100 MB in the plan (GHSA-6gxx-h2mv-fg2h).
- `SQLTable` runs its statements with a cache of compiled statements of its own, bounded by the SQL and the bound
  parameters it holds (at most about 23 MB), instead of the engine's, which keeps 500 to 750 shapes whatever their size: a request decides its shape (its
  columns, order and conditions), and on a table of 300 columns 600 orders held 380 MB (GHSA-6gxx-h2mv-fg2h).
- The FastAPI adapter answers 422 to a JSON body that repeats a key, as to a form that does; JSON decoding kept the
  last value. It reads a body or a query string up to 2 MiB and answers a longer one 413 before reading more
  (GHSA-6gxx-h2mv-fg2h); the body it read stays readable for the route (`request.body()`, `request.form()`).
- The FastAPI adapter reads a form of up to 32,768 fields, the values a request may hold, where Starlette's limit of
  1,000 refused a table of about 70 ColumnControl columns posted as DataTables' default form; the same request was
  read as JSON. The Django recipe says to raise `DATA_UPLOAD_MAX_NUMBER_FIELDS` for the same reason.
- `SQLTable` compares an Oracle `NUMBER` column, which Oracle's reflection gives every NUMBER column, as the decimal
  it holds: read as a 32-bit integer, `< 7.5` found nothing on 7.25 and `= 3000000000` was refused. DuckDB's
  `UBIGINT`, `HUGEINT` and the other wide or unsigned integers take their own range, MySQL's `TINYINT` and
  `MEDIUMINT` and SQL Server's `TINYINT` (0 to 255) too (#533).
- An exact match never sends the client's text to a type that refuses it, which raised a server error (#534): a
  binary column (`LargeBinary`, `BLOB`, `BYTEA`) is sent the value's UTF-8 bytes; a PostgreSQL `INET` or `CIDR` is
  compared with an address alone, and matches nothing for other text; and a type the library does not know, a float
  among them, is compared as its text (PostgreSQL's `JSONB`, `MONEY` and `BIT`, an `ARRAY`, MySQL's `YEAR`, Oracle's
  `BINARY_DOUBLE`), where the database uses no index for the match. An Oracle `BLOB` takes no exact match
  (`docs/databases.md`).
- `SQLTable` asks for `unique_key` when its source joins a table with an alias of itself and keeps one side's key, or
  reads a table-valued function (`json_each`, `unnest`) or a `VALUES` list: their rows repeat the key, and a page
  could show a row twice and skip another (#528).
- `DjangoTable`: an aggregate in `annotations` (`Count('tags')`) counts each row's own related values when the
  request's QuerySet filters across a many-valued relation; it was multiplied by, or narrowed to, the rows that filter
  joined (#523).
- `DjangoTable`: a `distinct('field')` QuerySet (PostgreSQL's `DISTINCT ON`) answers the row its `order_by` picks; the
  table's own order replaced that order, so any row of each group could be kept (#524).
- `DjangoTable`: the QuerySet's SQL reaches the database as Django wrote it. A colon in a literal of SQL of the app's
  own (`extra()`, `RawSQL`), such as `' :ab:'` or `'\:ab'`, was changed on its way (#525).

### Documentation

- What the cache key of each backend holds, what it cannot tell apart (a database session's state, document-level
  security under one client), and when to pass `cache_namespace` are in the usage guide (GHSA-535f-p7jj-33cx).
- First-run fixes from two cold reads: the README's Quickstart says what `users_table` and `SessionDep` are, with a
  sketch and a link to the example's, and names its route `list_users`; "Without FastAPI" names the columns its table
  has; the Safety section says every row holds every declared column unless a row hook reshapes it; the Django guide
  says where `Member` comes from and that the view needs no setting beyond `DATABASES`.
- On MongoDB, searching or listing a field of ObjectIds under a string column is stated as not supported, with the
  `search_value` hook as the way to an exact match (#526).
- The example's DataTables 3 pages, and the versions the coverage page lists as tested, move from DataTables 3.1.6 to
  3.1.8. The requests 3.1.8 sends on those pages, captured again, are the same as 3.1.6's.

## [1.4.1] - 2026-12-18

This release changes only the documentation and the package's metadata. The PyPI page, the README and the
documentation site now say that 1.4.0's `DjangoTable` answers a DataTable from Django models. The library's code is
the same as in 1.4.0.

**Upgrade impact:** none; nothing in the Python API or on the wire changes.

**Security:** none; this release fixes no known vulnerability.

### Documentation

- The README's first sentence, the package description and the site's description now name Django models.
- The README names Django in its features, shows the two lines of a `DjangoTable` view in a new section ("The same
  table on Django"), and its Safety section says how a value reaches Elasticsearch and MongoDB too. The package's
  metadata adds the `django` keyword and the Django classifiers for the two tested releases, 5.2 and 6.1.

## [1.4.0] - 2026-12-18

This release adds `DjangoTable`, which answers a DataTable from a Django QuerySet. The view passes the QuerySet it
would list, so the app's managers, filters and permission checks decide which rows the table shows; the table pages,
searches, orders and counts them by the library's rules, on Django's own connection and inside Django's transaction.
It runs on Django 5.2 and later, on SQLite, PostgreSQL (psycopg 3 or psycopg2) and MySQL and MariaDB (mysqlclient).
The release also fixes an exact match on a SQLAlchemy `Uuid` column, which failed the query where the database has no
UUID type.

**Upgrade impact:** none; no change to your code is needed. An exact match, a `multi_values` list or a SearchPanes
selection on a SQLAlchemy `Uuid` column with a value that is no UUID is now answered with `invalid_filter`, where it
raised or found no row, and a `Uuid(as_uuid=False)` column now matches a UUID in any case and spelling. On SQLite the
search text of a date is now written `date(x)` instead of `strftime('%Y-%m-%d', x)`, with the same answers; an
expression index on the old form no longer serves that search.

**Security:** none; this release fixes no known vulnerability.

### Added

- `DjangoTable` (module `datatables_backend.django`, extra `[django]`, Django 5.2 or later) answers a DataTable from a
  QuerySet of a model: `DjangoTable(Book, [Column('title'), Column('author', field='author__name')])`, then
  `fetch_sync(params, Book.objects.filter(...))`. A column names a model field or a path across forward relations, an
  expression goes into `annotations`, and a column's type comes from the model field or the annotation's output field.
  Every column option and every table option of `SQLTable` works as there, except `base_filter` and `fetch`'s `scope`,
  whose place the QuerySet takes. The table compiles the QuerySet with Django's compiler into a subquery of `SQLTable`,
  which writes the SQL; every statement runs through Django's own cursor on the QuerySet's database, so inside
  `transaction.atomic()` a fetch sees the block's writes, a database error is Django's `DatabaseError`, and Django's
  query log and `execute_wrapper` see the statements. The table never commits, rolls back or closes Django's connection.
  `fetch` runs `fetch_sync` in a worker thread, as Django runs its ORM from async code. A mistake in the declaration
  raises `SchemaError` when the table is built, and a QuerySet or database it cannot answer when a request is answered
  (`TypeError` for an `AsyncTotalStore` and for an argument that is no QuerySet; PRD-J1, decision 027; #442, #496,
  #497).
- `DjangoTable` answers through each driver Django uses: psycopg 3 or psycopg2 on PostgreSQL (#501), and mysqlclient
  on MySQL and MariaDB (#502). The reference property runs through it on SQLite, PostgreSQL, MySQL and MariaDB, on
  Django 6.1 and 5.2 (#498).
- `SQLTable` on MariaDB through mysqlclient (sync) is tested in CI and listed as supported (#502).

### Fixed

- A SearchBuilder `=` or `!=`, a `multi_values` list or a SearchPanes selection on a SQLAlchemy `Uuid` column sent the
  client's text to the type: where it stores 32 hex digits (SQLite, MySQL, and Django's `UUIDField` there) the query
  failed with `StatementError`, and a `Uuid(as_uuid=False)` column matched only the stored case and dashes. The value
  now reaches the type as the UUID it reads as, in any case and spelling Python's `uuid.UUID` reads, and a value that
  is no UUID is refused with `invalid_filter` (#517).
- On SQLite the search text of a date is written `date(x)`, SQLite's own equivalent of `strftime('%Y-%m-%d', x)`.
  Django's query log under `DEBUG` formats each statement with Python's `%`, which failed on the `%` of the old form
  (#499).

### Documentation

- `docs/django.md` is the whole Django view on `DjangoTable`, with what the table refuses, its limits, and the route
  through `SQLTable` for a database `DjangoTable` does not answer. Decision 027 records the design, PRD-J1 states the
  requirement, and PRD section 5 and `docs/differences.md` state where `DjangoTable` differs from the Django ORM. The
  README's backend table lists `DjangoTable`'s databases (#499).

## [1.3.0] - 2026-12-18

This release adds two opt-in features. `max_filtered_count` bounds the filtered count of an `SQLTable` or a
`MongoTable`: a search that many rows match counts that many and one more instead of every match, and the answer says
so in `recordsFilteredBounded`. On 10 million rows a search that 11% of them match took 106 ms instead of 5.1 s on
SQLite, and 180 ms instead of 4.4 s on PostgreSQL. A `MongoTable` column declared `many=True` reads a field that holds
an array of scalars: a filter matches any element, the row shows a list, and its option lists have one entry per
element. A table that uses neither answers as before.

**Upgrade impact:** none; no change to your code is needed. `DTResponse` has a new optional field,
`recordsFilteredBounded`, which only a table built with `max_filtered_count` sets; every dump leaves it out when it is
unset, and a route's OpenAPI answer lists it as optional.

**Security:** none; this release fixes no known vulnerability.

### Added

- `max_filtered_count` on `SQLTable` and `MongoTable`, off by default (PRD-C20). With it set to N, a request that
  filters beyond the base filter and the scope counts at most N + 1 matches. Past N, `recordsFiltered` is N, the
  answer carries `"recordsFilteredBounded": true`, the pages are the first N matches in the request's order, and a page
  from `start` N on is empty; with N matches or fewer the count is exact and the key is `false`. A request for all rows
  (`length` -1) of a bounded search, from a `start` before N, is refused with `page_out_of_range`, as its rows would be
  cut short. `recordsTotal`, the total cache and the option lists' counts stay exact. On 10 million rows, a search that
  11% of them match took 106 ms instead of 5,062 ms on SQLite and 180 ms instead of 4,415 ms on PostgreSQL, and on
  MongoDB with an index on the sort key 708 ms instead of 4,589 ms. A search that few rows match is not faster: its page
  reads the table to find them. `SearchTable` takes no bound, as its exact count costs milliseconds. `docs/usage.md`
  shows an `infoCallback` that says "more than N entries" (#333, decision 026).
- `Column(many=True)` on a `MongoTable` reads a field that holds several values, an array of scalars, a scalar counting
  as an array of one (PRD-D24). A filter matches a document when any element matches, a negation keeps a document none
  of whose elements match, a range holds when one element meets every bound, and "empty" is a missing or null field,
  `[]` or only empty elements. Only a string column of several values is in the global search. The row value is always
  a list. Such a column is not sorted by (`orderable=True` raises `SchemaError`), and `SQLTable` and `SearchTable`
  raise `SchemaError` for it when they are built (#489).
- The option lists of a `many=True` column (SearchPanes, ColumnControl, SearchBuilder) have one entry per distinct
  element, with 1, 1.0 and a Decimal128 `1` as one entry. An entry counts the documents its selection finds, so the
  counts can add up to more than the number of documents. Such a list took about 3.3 to 3.4 times as long as one of a
  column of one value, on 1 and 10 million documents (#493, decision 025).

### Documentation

- `docs/usage.md` has a section on the bounded filtered count and one on a MongoDB column of several values;
  `docs/differences.md` and `docs/databases.md` say what MongoDB does with a field of several values, and PRD section
  5 that `SearchTable` takes no bound. Decision 026 records what the bound saves on SQLite, PostgreSQL and MongoDB.

## [1.2.1] - 2026-12-18

This release fixes a SQLite day filter that put a datetime stored at midnight on the day before when a writer other
than SQLAlchemy stored it, as Django and raw SQL do. The README is now a shorter first read, and the differences
between the backends and the versioning policy have pages of their own.

**Upgrade impact:** none; no change to your code is needed. On SQLite a day condition on a datetime column now finds a
row stored as `2024-03-05 00:00:00` or `2024-03-05` on its own day.

**Security:** none; this release fixes no known vulnerability.

### Fixed

- On SQLite a day condition on a `DateTime` column (`=`, the comparisons, `between`, a list, a year, month or day
  `contains`, and their negations) put a row stored at midnight without SQLAlchemy's fraction (`2024-03-05 00:00:00`,
  as Django and raw SQL write it, or the bare day `2024-03-05`) on the day before: `=` missed it and found the next
  day's midnight instead. A day's bound in SQLAlchemy's own layout
  is now cut to its day, which sorts at or before every spelling of that midnight; a type with a `storage_format` of
  its own is compared as before (#494).

### Documentation

- The README is a shorter first read. `docs/differences.md` lists, by backend, where a backend cannot keep to the
  library's rules, each with its reason; `docs/versioning.md` holds the versioning policy; and
  `docs/datatables-coverage.md` gains the frontends and the DataTables versions tested. Both new pages are on the
  documentation site.
- `spec/` is retired: the PRD states the behaviour, and each test names the requirement it checks. The PRD drops its
  history sections (the release criteria for 1.0, the changes from draft 1, the closed questions and the trace from
  draft 1), which stay in the v1.2.0 tree (#480).

## [1.2.0] - 2026-12-17

This release adds a MongoDB backend: `MongoTable` answers DataTables' server-side requests from a MongoDB collection
through PyMongo's sync and async clients, behind the same contract as the other backends: search, order, paging, counts
and option lists (SearchPanes, ColumnControl, SearchBuilder). As on SQL, a number or a date column is searched as its
text. Its differences, in `docs/databases.md`, include that a number is spelt as MongoDB writes it and that a field that
holds an array is not supported. CI runs the live tests on MongoDB 9.0.9 and 8.0.40, and decision 025 gives the cost on
1 and 10 million documents. Nothing in the other backends changes.

**Upgrade impact:** none; no change to your code is needed. MongoDB needs the new extra `mongodb` (PyMongo 4.13 or
later).

**Security:** none; this release fixes no known vulnerability.

### Added

- A MongoDB backend, `MongoTable` in `datatables_backend.mongodb` (extra `mongodb`, PyMongo 4.13 or later, sync and
  async), behind the same contract as the others (PRD-M1): searches by an escaped case-insensitive regular expression, a
  number or a date column searched in the global and column search as its text, as on SQL (PRD-F23; the cost is in
  decision 025, #463), a number compared exactly with ints, longs and Decimal128s and as its nearest double with
  doubles, order with `_id` as the default tie-breaker, and the option lists of SearchPanes, ColumnControl and
  SearchBuilder (one `aggregate` per listed column; numbers whose text is one listed as one entry). A CI job runs its
  live suite and the reference-evaluator property on MongoDB 9.0.9 and 8.0.40. A list with no clause (no `base_filter`,
  `scope` or request filter) reads the collection in its natural order: an index on the listed field otherwise made
  MongoDB walk that whole index, and the SearchPanes lists of an indexed collection of 10 million documents took 16.1 s
  instead of 4.7 s; a list under a clause is planned by MongoDB (#478, `docs/decisions/025-the-cost-of-mongodb.md`).

### Documentation

- MongoDB in the README (backend table, install, exceptions), `docs/usage.md` (a MongoDB section),
  `docs/databases.md` (what MongoDB does on its own, with the measurements), `docs/comparison.md` and PRD section 5;
  decision 025, what `MongoTable` costs on 1 and 10 million documents.
- The README's versioning section says that where the documentation calls a case not supported, its answer is not
  promised, and a minor release may define it; its notes say so.

## [1.1.0] - 2026-12-17

This release adds three servers: Oracle Database (sync and async), DuckDB (sync) and Elasticsearch 8.19 and 9.x, each
with its own CI job, and a README table of every database and search server with its drivers, the versions CI runs and
whether it is supported. A process that answers from a SQL dialect and driver CI does not run logs one warning naming
them. It also adds a common base for the library's errors, public names for the handle types the tables take, and two
keys in the 422 body that tell a client which mistake it made. Nothing that worked in 1.0.0 stops working.

**Upgrade impact:** nothing that runs changes, except that a process answering from a SQL dialect and driver CI does not
run (such as `postgresql+pg8000`) now logs one WARNING, `datatables_untested_backend`. A client that checks the 422
body's exact keys sees two more (`detail.event`, `detail.parameter`); the README's versioning section says a minor
release may add a key. Code typed against `TotalStore` or `AsyncTotalStore` that calls `get` or `put` with `key=` gets a
type-checker error (never one at run time); pass the arguments by position, as the library does.

**Security:** none; this release fixes no known vulnerability.

### Added

- `DataTablesError`, the base of `MalformedRequestError`, `PartialResultError` and `SchemaError` (which keep their
  `ValueError` and `RuntimeError` bases), so one `except` catches what the library raises for its own reasons.
- Public names for the handles the tables take: `SyncSource` and `AsyncSource` in `datatables_backend.sqlalchemy`;
  `SearchClient`, `AsyncSearchClient`, `MappingClient` and `AsyncMappingClient` in `datatables_backend.opensearch`
  and `datatables_backend.elasticsearch`. A wrapper or a test fake is typed without a private name.
- The FastAPI dependency's 422 body carries `detail.event` (`datatables_request_malformed` or
  `datatables_length_refused`) and `detail.parameter` when the error names one, so a client tells the mistakes apart
  without reading `message`; the OpenAPI description, `docs/rules.md` and the Flask, Django and plain-route recipes
  carry them too. SvelteDT's answer set gains the two keys on its 422. A client that checks the body's exact keys
  sees two more; the README's versioning section now says a minor release may add a key and never removes one.
- `TotalStore` and `AsyncTotalStore` take their parameters by position, so a store may name them as it likes.
- The SQL backend logs one WARNING, `datatables_untested_backend`, the first time a process answers from a dialect and
  driver that CI does not run, naming them; its engine-specific SQL falls back to generic forms there. The server's
  version is not compared. docs/usage.md says how to filter it (PRD-A14).
- The README's backend table lists each database and search server with its drivers, the versions CI runs and its
  status (supported, untested or unsupported), DuckDB included. It is written from the same list the warning reads,
  and CI fails when they differ.
- DuckDB is supported through duckdb-engine, sync only (DuckDB has no async driver): a CI job runs the SQL suite on
  it. A day search reads a `DateTime`'s date and a timezone-aware column's UTC day by DuckDB's own forms, and a number
  reaches DuckDB exactly though duckdb-engine binds a `Decimal` as a float. A number wider than DuckDB can compare with
  a `Numeric` column is `invalid_number` instead of a failed query. `docs/databases.md` lists what differs.
- Oracle Database is supported through python-oracledb, sync and async: a CI job runs the SQL suite on Oracle
  Database Free 23.26.4. "Empty" is NULL alone there, as Oracle stores `''` as NULL. A date and a number are
  searched by a fixed text (`YYYY-MM-DD`, `0.7`), not by Oracle's `CAST`, which follows the session's NLS settings;
  a `BINARY_DOUBLE` or `BINARY_FLOAT` by its value rounded to 15 or 7 digits. A timezone-aware
  `TIMESTAMP WITH TIME ZONE` is matched by its UTC day. A number an Oracle `NUMBER` cannot hold is `invalid_number`
  instead of a failed query. `docs/databases.md` lists what differs.
- The OpenSearch backend takes elasticsearch-py's `Elasticsearch` and `AsyncElasticsearch` clients too, which
  `datatables_backend.elasticsearch` offers under its own name (the same objects), with the extras `elasticsearch` and
  `elasticsearch-async`: an answer object is read from its `body`, and the mapping check asks with `fields` where the
  client's `field_caps` declares it. On Elasticsearch, which sorts a `wildcard` field right, the check lets one be
  sorted by. A cross-cluster answer with a failed remote cluster is partial. Messages that named OpenSearch name the
  server, and the mapping check's 403 warning names Elasticsearch's own privilege (`view_index_metadata` or `read`)
  there. Elasticsearch is supported: CI runs the live suite on 9.5.7 and on 8.19.26, which needs elasticsearch-py 8.19
  (`elasticsearch<9`), as client 9 refuses an 8.x server.

### Fixed

- Option lists failed on Oracle Database 23, which reserves the word `ROWS` that their query used as a column label.
- A `[` in a search no longer fails on Oracle, which refuses an escape before it; SQL Server still gets it escaped.

## [1.0.0] - 2026-12-17

This release declares the library stable: from 1.0.0 on, releases follow semantic versioning, and the Python API and
the answers on the wire break only in a major release. Its code is 0.10.0's; only the version, the PyPI classifier and
the stated policy change. Since 0.9.2 the requests that SvelteDT's connection helper sends are read and answered in CI,
and SvelteDT's own tests read those answers; this was the last gate before 1.0.

**Upgrade impact:** none from 0.10.0; nothing in the Python API or on the wire changes. A pin like `~=0.10.0` does not
take 1.0.0: change it to `~=1.0`. From 0.9.x, make 0.10.0's changes first (see its upgrade impact).

**Security:** none; this release fixes no known vulnerability.

### Changed

- The PyPI classifier is `Development Status :: 5 - Production/Stable`, where it was `4 - Beta`.
- The README's status section states the policy from 1.0: a patch release only fixes, a minor release may add
  features and never breaks, and a major release may break. A minor release may raise the minimum version of Python or
  of a dependency, and its notes say so. The two stated exceptions stay, each named in the notes of the release that
  makes it: a patch or minor release may refuse a request to close a security hole, and it may correct a wrong answer
  or refuse a number that cannot be represented. The wire it covers includes the 422 and 400 bodies, and the policy
  also covers the OpenAPI component names and the log event names.
- A backend outside this repository stays outside the supported API: it would have to import the plan's nodes
  (`datatables_backend._plan`), which are private and may change in any release.

### Added

- Listed here for the first time, in the repository since 0.9.2: tests that read the request fixtures of SvelteDT's
  connection helper, in every form it sends, and answer each on SQLite and OpenSearch against a checked-in answer set
  that SvelteDT's tests read at a pinned commit of this repository.
- CI fails a pull request that breaks the public Python API unless a commit marks the break, and the release check
  refuses a version smaller than a break needs, so a break it detects cannot ship in a patch or minor release; a change
  of a type annotation is not detected.

## [0.10.0] - 2026-12-17

This release breaks the Python API in three places before 1.0.0 would keep them: a table's attributes and
`OptionsCache.get` and `put`, which the docs already kept outside it, and `RowHooks` given by position, which no example
used. It is a minor release because it breaks, as the README's versioning policy says a break before 1.0 is. It ships
this code before 1.0.0, so that 1.0.0 is not the first release of it. The library's answers do not change from 0.9.7.

**Upgrade impact:** code that builds `RowHooks` by position, reads or sets a table's attributes (`table.columns`,
`table.source`, ...), calls `OptionsCache.get` or `put`, or assigns `ttl` or `max_values` changes (see "Changed");
nothing on the wire changes. A pin like `~=0.9.0` does not take 0.10.0: change it to `~=0.10.0` after the change.

**Security:** none; this release fixes no known vulnerability.

### Changed

- `RowHooks` takes its hooks by keyword only (`RowHooks(shape=...)`, as every example writes it): `RowHooks(fn)`
  raises `TypeError`, so a later release can add a hook in any place.
- A table offers no attributes: `SQLTable` and `SearchTable` keep their options under private names, as the docs
  already said they were not part of the interface. Read a column list from the declaration you built the table from.
- `OptionsCache.get` and `OptionsCache.put` are gone from its API (they were documented as for the tables' own use);
  its API is the constructor, `clear`, `ttl` and `max_values`, and `ttl` and `max_values` can no longer be assigned.

### Added

- CI also runs the SQL tests on SQL Server 2025, beside 2022; the README's table of tested versions names both.

### Documentation

- `docs/usage.md`: the page's line that hides the processing indicator after a failed request is needed only before
  DataTables 3.1.7, which fixed the indicator upstream; DataTables 2.3.8, the newest 2.x, still needs it.
- From 1.0.0 an error code is added only in a major release (the PRD, the README, `docs/rules.md`, `DTResponse`
  and `docs/usage.md` said "a release that says so" and "a later release may add a code").
- PRD-A10 says why a malformed request is a 422 with FastAPI's `detail` body, not a 400 or RFC 9457's problem details.
- The PRD's release criteria for 1.0 say that 1.0.0's code is published first as a 0.x release, where they asked for
  four weeks without a break, and that the public API is guaranteed stable from 1.0.0.

## [0.9.7] - 2026-12-09

This release changes only the documentation: it is now also a searchable site at
<https://hniedner.github.io/datatables-backend/>, published from each final release, with new pages for a route in
Flask and in Django and a comparison with the other Python servers for DataTables. The library's code is the same as
in 0.9.6.

**Upgrade impact:** none; nothing in the Python API or on the wire changes.

**Security:** none; this release fixes no known vulnerability.

### Documentation

- A documentation site on GitHub Pages: the README and the guides, built from the release's tag with every link and
  anchor checked, and deployed by the release workflow after PyPI publishes (a pre-release leaves the site as it is).
  The package's metadata links to it.
- `docs/flask.md` and `docs/django.md`: a whole route in Flask and in Django that reads the request as the FastAPI
  dependency does (a form, a JSON body whatever its Content-Type, or the query string) and answers a malformed request
  with 422. Each says what the framework's request object gives and which framework limits apply; the Django page
  says the library queries through SQLAlchemy or OpenSearch, not the Django ORM. Both run in CI.
- `docs/comparison.md`: datatables-backend beside SpryMedia's `datatables-server`, `sqlalchemy-datatables` and four
  Django packages, on data sources, async, OpenSearch, the extensions, editing, declared columns, last release and
  licence, each cell read from the project's own docs or code at a named version; one cell is still to follow.
- The README's first sentence, the package description and the site's description now name Python, SQLAlchemy (sync
  or async), OpenSearch and the FastAPI dependency.
- "How it is built" says what stands between a change and a release: the tests on the tested databases and
  OpenSearch, the replayed DataTables requests, the type checker and linters that fail the build, and a release
  published by trusted publishing after CI passes and the maintainer approves.

## [0.9.6] - 2026-12-05

This release changes only the documentation, so that the PyPI page shows the new README: it leads with the features,
the frontends the library answers and a short quickstart, and leaves the details to the docs. The library's code is
the same as in 0.9.5. 1.0.0 is planned with the same code.

**Upgrade impact:** none; nothing in the Python API or on the wire changes.

**Security:** none; this release fixes no known vulnerability.

### Documentation

- The README is restructured: a features list; the frontends it answers (DataTables 3 and 2 and SvelteDT, tested, and
  DataTables' React and Vue components and angular-datatables, which run DataTables itself, untested); install
  before a quickstart of one route and its client; the safety rules, the documentation, what the server decides and
  the versions tested, each in a short section.
- The README states the whole rule of the error codes: the list is closed, a code is added only in a release that
  says so, and a client treats a code it does not know as a refusal of the request and shows `error`. It said only
  that the list is closed.
- `docs/usage.md` gains a section on showing a user's error on the page, with DataTables' `errMode` and the
  processing indicator's workaround, and the ColumnControl section opens with a list's static `options`; both were in
  the README.

## [0.9.5] - 2026-12-05

This release fixes four mistakes found by a third review of the whole code before 1.0: the FastAPI dependency's answer
to a form of more than 1,000 fields, SQL exact matches on a non-text column declared a string and on a PostgreSQL
`Enum`, and OpenSearch orders on a field that some indices of a pattern do not map. 1.0.0 is planned with the same
code.

**Upgrade impact:** no change to your code is needed. Requests that failed are answered, as a patch release may: a SQL
exact match on a number, boolean, date, time or interval column declared `type='string'` (PostgreSQL raised for every
value, SQL Server for one that is not a number), a PostgreSQL exact match on an `Enum` with a value that is none of its
labels, and an OpenSearch order on a field that some indices of the pattern do not map (with the two limits its entry
below names). That SQL match now compares the column's text on every engine, which also corrects answers: SQLite,
MySQL and SQL Server compared the value as a number, so `01` found a stored 1 and no longer does, and MySQL found the
rows holding 0 for `abc`. A form of more than 1,000 fields is answered with the dependency's HTTP 422,
where Starlette answered 400 (or, for a form under the form Content-Type with starlette 0.40, read it whole). A form under the form Content-Type that is not UTF-8 is refused with 422,
where Starlette read it as Latin-1; DataTables sends every form as UTF-8. `check_mapping` raises `SchemaError` for an
index of the pattern that does not map the unique key, a table that already failed every request.

**Security:** none; this release fixes no known vulnerability.

### Fixed

- The FastAPI dependency answers a form of more than 1,000 fields with its HTTP 422 under any Content-Type. Under the
  form Content-Type and `multipart/form-data` Starlette's parser answered its own HTTP 400 naming its limit, and with
  starlette 0.40 a form under the form Content-Type had no limit at all. A form under the form Content-Type is now
  read as UTF-8; one that is not UTF-8 is answered 422 too.
- On SQL, an exact match (SearchBuilder `=` and `!=`, a column search's `multi_values`, ColumnControl's list) on a
  number, boolean, date, time or PostgreSQL interval column declared `type='string'` compares the column's text,
  folded like a string column. It compared the value with the column as stored: PostgreSQL raised for every value, MySQL found the rows
  holding 0 for `abc`, and SQL Server raised converting it.
- On PostgreSQL, an exact match on a native `Enum` compared as sent (declared `fold_case=False`, or a SearchPanes
  selection) finds no row for a value that is none of its labels. PostgreSQL refused the value and the request raised.
- On OpenSearch, an order on a column names the field type an index assumes when it does not map the field
  (`unmapped_type`), so a table over a pattern or an alias whose indices do not all map an ordered field puts those
  documents with the ones without a value. The shards of such an index failed and every request ordered by that field
  raised `PartialResultError`. The key's sort names no type: an index that does not map the key still fails every
  search, so that documents without a key are never paged in an order left to chance, and `check_mapping` now names
  each such index. A number column without a declared kind names none either. Both limits are in
  [the database notes](docs/databases.md#every-index-of-a-pattern-must-map-the-key).

## [0.9.4] - 2026-12-03

This release fixes one mistake left from the review of the whole code before 1.0: on OpenSearch, a `search_value`
hook that returns something other than a string is compared the same way by `=` and by a list. 1.0.0 is planned with
the same code.

**Upgrade impact:** no change to your code is needed. On OpenSearch, `=`, `!=`, a column search and the global search
on a column whose `search_value` hook returns something other than a string now send the hook's result as its JSON
value, where they sent its Python text; that corrects a wrong answer (a hook returning `True` found nothing), as a
patch release may. A hook that returns a string, and every SQL query, send what they sent before. A hook returning a
`Decimal` or a `datetime` is now sent by `=` as a list already sent it: a `Decimal` as a JSON number (`Decimal('5')`
as `5.0`) and a `datetime` in ISO form with a `T`, where `=` sent `5` and a space; check such a hook against what its
field holds.

**Security:** none; this release fixes no known vulnerability.

### Fixed

- On OpenSearch, a `search_value` hook that returns something other than a string (a bool, a number) is sent as its
  JSON value by SearchBuilder's `=` and `!=`, a column search and the global search, as a list already sent it and as
  SQL binds it. They sent its Python text: a hook returning `True` searched `True`, which a keyword field holding
  `true` does not hold, so `=` found nothing where a list of the same value found the row. A number is read by a
  keyword field as its text, so a hook returning the `int` `5` or the `float` `1.5` finds the same rows as before.

## [0.9.3] - 2026-12-03

This release fixes mistakes found by a second review of the whole code before 1.0. SearchPanes works with a form body
on a column whose `data` holds a dot or is a number, an OpenSearch table on an index pattern that matches no index yet
answers the empty table, and the SQL option lists of an `Enum` that stores its values and of a `Numeric` holding `NaN`
or an infinity work. The internals were simplified with no change in behaviour. 1.0.0 is planned with the same code.

**Upgrade impact:** no change to your code is needed. A few answers that were wrong change, as a patch release may:
an OpenSearch answer that skipped a remote cluster now raises `PartialResultError`, where it was answered as complete;
an `Enum` column that stores its members' values lists the stored text; a `Numeric(asdecimal=False)` column lists `-2`
where it listed `-2.0`; on MariaDB through the `mariadbconnector` driver, a free-text search finds dates, where it
found none; a column under nested `TypeDecorator`s refuses a number outside its integer range with
`datatables_number_out_of_range` and compares a boolean as it stores it, as one under a single decorator does; and with
two request columns sharing a `data`, the first decides whether that key gets a list. `SQLTable` given a mapped class
or a `select()` raises `TypeError` when it is built, where it raised `AttributeError`.

**Security:** none; this release fixes no known vulnerability.

### Fixed

- On OpenSearch, a table on a pattern that matches no index yet (`logs-*` before its first index) answers the empty
  table, with empty option lists, and logs the WARNING `opensearch_answer_no_shard` naming the index per answer;
  every request raised `PartialResultError` before, as an answer with no shard was taken for unverifiable.
- On OpenSearch, an answer of a cross-cluster search that skipped a remote cluster (`_clusters.skipped`, with
  `skip_unavailable`) raises `PartialResultError`; it was answered as complete without that cluster's documents.
- The 422 for a SearchBuilder criterion whose `data` is no text says `data must be text.`; it gave the rule of a
  column's `data` (text, a whole number, an object or null), which a criterion does not take.
- The README and `docs/usage.md` say that reading a form body needs `python-multipart` (the `fastapi` extra installs
  it), while a GET or a JSON body does not.
- SearchPanes on a column whose `data` holds a dot (`user.name`, nested-object rows) or is a number (array rows)
  works with a form body: `searchPanes[user.name][0]=...` and `searchPanes[1][0]=...` were refused with a 422 (or
  read as a list with a gap), so such a pane could not filter. A JSON body worked.
- A whole number in a SearchBuilder criterion's `origData` or in `searchPanesLast` is read as its text, as
  `columns[i][data]` is, where it was refused with a 422. DataTables' own extensions send text there.
- A SearchPanes or SearchBuilder list is keyed by the first request column of its `data`, as a selection is: with two
  request columns sharing a `data`, the first without `options=True` and a later one with, the key got the later
  column's list while a selection filtered the first column; it now gets no list.
- On SQL, a column whose type is a `TypeDecorator` over another `TypeDecorator` is compared as the type it stores,
  as one under a single decorator always was: an undeclared one over an integer refused `>` as a text column, and a
  declared one was compared without its integer range or boolean form. No table that builds today is refused.
- On MySQL and MariaDB, a free-text search over a date column reads the day text as `LEFT(CAST(x AS CHAR), 10)`
  instead of `DATE_FORMAT`, whose `%` signs a driver with `?` placeholders (`mariadb+mariadbconnector`) sent doubled:
  there such a search found no date. The text is the same `YYYY-MM-DD` on the drivers CI runs.
- `SQLTable` given a mapped class or a `select()` raises a `TypeError` naming the fix (`Model.__table__`,
  `select(...).subquery()`) when it is built, where it raised a bare `AttributeError`.
- On SQL, the option list of an `Enum` column that stores its members' values (`values_callable`) offers the stored
  text: an `Enum` storing `low` for `LOW` listed `LOW`, whose selection found no row, and now lists `low`.
- On SQL, a `Numeric` column holding `NaN`, `Infinity` or `-Infinity` (PostgreSQL's `numeric`; SQLite stores an
  infinity) gets its option list, those values as `NaN`, `Infinity` and `-Infinity`, ordered as PostgreSQL orders
  them; every request that read its list raised before. Selecting one is refused with `invalid_number`, as a search
  for it is.
- On SQL, a `Numeric(asdecimal=False)` column's option list holds its numbers in plain notation (`-2`, `Infinity`),
  where it listed the floats the column hands back (`-2.0`, `inf`).
- On SQL, a column whose values alone are over `max_options` no longer counts its empty rows, a full scan where the
  column has no index; it still gets no list and the same WARNING.

## [0.9.2] - 2026-12-03

This release fixes three mistakes found by a review of the whole code before 1.0. The SQL backend works with a session
that binds each table to its own engine, a row whose id is 0 gets its `DT_RowId`, and a table given the class
`TotalCache` instead of an instance is refused when it is built. 1.0.0 is planned with the same code.

**Upgrade impact:** no change to your code is needed. On the wire, a row whose `row_id` hook returns `0` (or
`False`) now carries `DT_RowId`, where it carried none; that corrects a wrong answer, as a patch release may. A table
built with `total_cache=TotalCache`, the class, now raises when it is built, where every request failed.

**Security:** none; this release fixes no known vulnerability.

### Fixed

- `SQLTable` works with a session that binds each table to its own engine (`Session(binds={...})` or the same on an
  `AsyncSession`), as an application with several databases has it; it raised `UnboundExecutionError` before any
  statement ran.
- `total_cache=TotalCache` (the class, not an instance) is refused with a `TypeError` naming the fix when the table is
  built, where every request failed.
- A `row_id` hook's `0` (or another false value but `None` and `''`) is the row's `DT_RowId`, where that row got
  none: a table whose integer key starts at 0 lost the id of its first row.

## [0.9.1] - 2026-12-01

This release marks the library as beta: 0.9.0 is the last break planned before 1.0. The docs gain a route for a
framework other than FastAPI, and the package's PyPI keywords name SearchPanes and ColumnControl.

**Upgrade impact:** none; nothing in the Python API or on the wire changes.

**Security:** none; this release fixes no known vulnerability.

### Changed

- The PyPI classifier is `Development Status :: 4 - Beta`, where it was `3 - Alpha`. The README says that 0.9.0 is
  the last break planned before 1.0, and that one a bug or a security hole forces would come in a minor release whose
  notes say so.

### Added

- docs/usage.md, "A route without FastAPI": the whole route for any other framework, read and answered as the FastAPI
  adapter does, the 422 for a request the library cannot read included. A test runs it as written.
- The PyPI keywords `searchpanes` and `columncontrol`.

## [0.9.0] - 2026-12-01

This release settles public names before 1.0 and finds a broken setting when a table is built. A table or cache
setting that could never work raises with a message naming the setting, where it used to fail on a request or never
take effect. Several names change: `rows=` is `row_hooks=`, `SearchGroup` and `SearchCriterion` are `BuilderGroup` and
`BuilderCriterion`, and `MalformedRequest` is `MalformedRequestError`. The FastAPI adapter gains
`datatables_request_parser(max_length=...)` for pages longer than 1000 rows, and the example application gains
SearchPanes and SearchBuilder pages.

**Upgrade impact:** this is a minor release and it breaks in Python and, in two places, on the wire. Rename `rows=` to
`row_hooks=`, `SearchGroup` to `BuilderGroup`, `SearchCriterion` to `BuilderCriterion` and `MalformedRequest` to
`MalformedRequestError`, and stop reading `DTParams.searchPanes_null`, which is removed. A setting listed under
"Changed" that was wrong now raises when the table or cache is built. A route that returns the `DTResponse` model
itself, rather than `to_dict()`, no longer sends `error`, `errorCode`, `searchPanes`, `columnControl` and
`searchBuilder` as `null` when they are unset. On the wire, for a client other than DataTables: a request whose only
DataTables key is `searchPanes_null` is refused with 422; DataTables never sends one.

**Security:** none; this release fixes no known vulnerability.

### Changed

- **Breaking:** a table or cache setting that could never work raises when it is built, where it used to build and
  fail on a request or never take effect: `max_result_window`, `max_entries` and `max_values` that are not a whole
  number of at least 1 (`ValueError` below 1, `TypeError` for anything but an `int`, `True` included); a
  `total_cache` without a callable `get` and `put`, or an `OptionsCache`; `row_hooks` that is not a `RowHooks`; a `ttl` of
  `TotalCache` or `OptionsCache` that is not a number of seconds above 0 (`math.inf` keeps an entry until it is
  dropped for room); on `SQLTable` a `base_filter` that is not a SQL expression, such as plain text, a table or a
  `select()`. Each message names the setting and what to pass. `SQLTable`'s `base_filter` and `fetch`'s `scope` are
  now typed to take SQL text in `sqlalchemy.text(...)` and a mapped class's attribute too, which they always
  answered.
- **Breaking:** `DTResponse.model_dump()` and `model_dump_json()` leave out `error`, `errorCode`, `searchPanes`,
  `columnControl` and `searchBuilder` when they are unset, as `to_dict()` does, so a FastAPI route annotated
  `-> DTResponse` no longer sends them as `null`. Code that reads `model_dump()['error']` reads `answer.error`.
- **Breaking:** the tables' `rows=` keyword and `rows` attribute are now `row_hooks`: they take a `RowHooks`, not rows.
- **Breaking:** `SearchGroup` is now `BuilderGroup`, and `SearchCriterion` is now `BuilderCriterion`: they are
  SearchBuilder's nodes. Their fields and the wire are unchanged.
- **Breaking:** `DTParams.searchPanes_null`, always `None` since 0.8.0, is removed; the key is ignored like any unknown
  key, and a request that carries it parses as before, except one that holds nothing else, which is refused as
  holding no DataTables parameter, as any request without one is.
- **Breaking:** `MalformedRequest` is now `MalformedRequestError`, like `SchemaError` and `PartialResultError`. The
  422 answer, its OpenAPI schema and the log event `datatables_request_malformed` are unchanged.

### Added

- `FixedSearch`, `GroupedSearch`, `ColumnControl`, `ColumnControlSearch`, `PaneModes` and `Condition` are exported
  from `datatables_backend`: each is the type of a field reachable from `DTParams`.
- The docs say what is promised: of `OptionsCache`, the constructor, `clear`, `ttl` and `max_values`, not `get`,
  `put` or `KeptList`; of the log, the event names, stable from 1.0 like the error codes, not the attributes, and no
  level beyond a refusal's WARNING.
- `datatables_request_parser(max_length=...)` in `datatables_backend.fastapi` returns a FastAPI dependency that reads
  the request as `DataTablesParams` does, with another page-length maximum than 1000:
  `params: Annotated[DTParams, Depends(datatables_request_parser(max_length=5000))]`.
- The example application has a SearchPanes page and a SearchBuilder page for DataTables 3 and DataTables 2, each
  extension with its own route; the requests each page sends are captured and answered under its tests, as the
  ColumnControl pages' are.

### Fixed

- An OpenSearch column declared `number="float"` answers a whole number of 39 digits just below 2^128 - 2^103, which
  the field reads as its largest value, where it was refused with `invalid_number`.
- The example pages say that an answer was not JSON, where they said the server answered HTTP 200, and hide
  DataTables' processing indicator after a failed request, which DataTables leaves showing until a later request
  succeeds; the README's client snippet hides it too, and says why.

## [0.8.0] - 2026-11-30

This release answers SearchPanes on the server: a selection, which used to be refused with 422, and the counts of
`cascadePanes` and `viewTotal`. A column declared `options=True` gets its list of distinct values, read by the
database, for SearchPanes and ColumnControl, and for SearchBuilder with `searchbuilder_options=True` on the table; an
`OptionsCache` keeps each list for a TTL. A SearchBuilder value is read with DataTables 3's HTML escapes turned back,
so `= AT&T` now finds its rows.

**Upgrade impact:** this is a minor release and it breaks in two places. On the wire, for a client other than
DataTables: a `searchPanes_options` value of `cascade`, `viewCount` or `viewTotal` other than `true` or `false`, or a
`searchPanesLast` that is not text, is refused with 422 where it was ignored; DataTables sends neither. In Python, code
that reads `DTParams.searchPanes` now finds each pane's selected values as a list, and `DTParams.searchPanes_null` is
always `None`. A route that returns the `DTResponse` model itself, rather than `to_dict()`, sends three new
keys, `searchPanes`, `columnControl` and `searchBuilder`, as `null` when unset. Two changes alter answers without an
error: a SearchBuilder value that holds `&amp;`, `&lt;`, `&gt;` or `&quot;` is read as the character, and on
OpenSearch the empty entry of a ColumnControl list also finds a stored `''`.

**Security:** none; this release fixes no known vulnerability.

### Added

- SearchPanes is answered in its default mode. A selection finds the rows whose column holds one of the selected
  values, compared as the database compares them (no case folding, so each count shown is the rows it finds), panes
  joined with AND; `''` and `null` select the rows without a value. Before, a request with a selection was refused
  with 422. Not a break: a refusal becomes an answer.
- `Column(options=True)` and `max_options` (default 1000) on both tables: a request that holds `searchPanes_options`
  gets `searchPanes.options` for those columns, each distinct value with its rows under the base filter and the
  scope, the empty entry last, the label HTML-escaped. A column with more entries than `max_options` gets no list and
  a WARNING `datatables_too_many_options`; a list is never cut. `options=True` on a float, a date, a hooked or an
  unsearchable column raises `SchemaError`. New public names: `PaneOption`, `PaneLists`, `DTResponse.searchPanes`.
- `check_mapping` reports a column declared `options=True` on a `wildcard` field or a field without doc values.
- `OptionsCache` and `options_cache=` on both tables: keeps each option list for a TTL (300 s by default), so a list
  is read once per TTL instead of on every draw, where it reads every row of its column. A list is kept
  per column, scope and base filter; at most `max_values` listed values (100,000 by default), the oldest lists dropped
  first. A column over `max_options` is cached too, so its WARNING is logged once per TTL. Off unless given; any
  other object raises `TypeError`. New public name: `OptionsCache`.
- SearchPanes' `cascadePanes` and `viewTotal` are answered: each entry's `count` is its rows under the whole request,
  the pane named by `searchPanesLast` leaving out its own selection in its own list, as SearchPanes counts them itself.
  Counts are read on each filtered draw and never cached. `searchPanesLast` is now read; one that is not text is
  refused with 422 naming it.
- ColumnControl's and SearchBuilder's option lists. Every answer, a refused one included, carries `columnControl` for
  each request column declared `options=True`, keyed by its `name`, else its `data`: each value as `{label, value}`,
  the rows without a value as `{label: '', value: ''}`. With `searchbuilder_options=True` on the table, every answer
  that is not refused carries `searchBuilder.options` keyed by `data`, the same lists without the empty entry. One
  read per column feeds every key. A column over `max_options` has no entry. So a column declared `options=True` is
  read on every request whose columns include it, on a page without SearchPanes too; an `options_cache` keeps its
  list for the TTL. New public names: `ListOption`, `BuilderLists`, `DTResponse.columnControl`,
  `DTResponse.searchBuilder`.
- On OpenSearch the empty entry `''` of a ColumnControl list also finds a stored `''` on a string column with a keyword
  field, as the list's Empty entry counts it; it finds more rows than before, never fewer. A client's own
  `multi_values` `['']`, ColumnControl's `empty` logic and SearchBuilder's `null` still find the missing field only.

### Changed

- `searchPanes_options` is read, where it was ignored: a value of `cascade`, `viewCount` or `viewTotal` other than
  `true` or `false` is refused with 422 (`MalformedRequest`) naming `searchPanes_options`, and so is a
  `searchPanesLast` that is not text. DataTables sends neither. **Breaking.**
- `DTParams.searchPanes` holds each pane's selected values as a list (`dict[str, list[str | None]]`), where each pane
  held what SearchPanes sends for a pane without a selection, since a selection was refused.
  `DTParams.searchPanes_null` is no longer checked for a selection and is not read: it is always `None`. **Breaking.**
- `DTResponse.to_dict()` leaves out the new `searchPanes`, `columnControl` and `searchBuilder` when unset, as it leaves
  out `error` and `errorCode`, and keeps a `None` inside them (the empty entry's `value`). A route that returns the
  `DTResponse` model itself now sends all three as `null` when unset, beside the `error` and `errorCode` it already
  sent.

### Fixed

- A SearchBuilder value is read with its HTML escapes turned back (`&amp;`, `&lt;`, `&gt;`, `&quot;`, in one pass).
  DataTables 3's SearchBuilder escapes them in every value it sends, so `= AT&T` found no row. DataTables 2's turns
  them into characters itself; a value that still holds one of the four (a typed `&amp;amp;`, or one from another
  client) is now read as the character. The 255-code-point bound measures the value as read. SearchBuilder also
  strips diacritics from typed values on both majors, which the server cannot undo: `docs/usage.md` shows the page
  setting that keeps them.

## [0.7.0] - 2026-11-30

This release answers more of what DataTables 2 and 3 send: a request for all rows (`length` -1) when at most
`max_length` rows match, ColumnControl's date control, and fixed and grouped searches, each of which used to be refused
with 422. A request column is now found by its declared `name`, or else by its `data`. On SQL an unfiltered request
counts once instead of twice. `check_mapping` measures `wildcard` and unindexed OpenSearch fields, and an interval
column is read as text.

**Upgrade impact:** this is a minor release and it breaks. Three changes make a setup that worked fail, each marked
**Breaking** below. A finished SearchBuilder condition of the `array` type is refused with 422 where it was answered;
give the column a `searchBuilderType` of its declared type. `check_mapping` can raise `SchemaError` at start-up for an
orderable column or the key on a `wildcard` field, or a searchable column on an unindexed field. An interval column
declared `date` raises `SchemaError`; leave its type unset. Other changes alter answers without an error: where a
page's column `name` differs from its `data` (a SearchBuilder condition moves to the `name` column, and the global
search can match more rows), on an undeclared interval column, and, with a `total_cache`, in `recordsFiltered` of an
unfiltered SQL request, now as old as the cached total. A hand-built SearchBuilder node with both a group's and a
criterion's keys is refused with 422, and two `DTParams` read with different `max_length` no longer compare equal.

**Security:** none; this release fixes no known vulnerability.

### Added

- A request for all rows (`length` -1), which DataTables sends whenever paging is off and for an "All" entry of
  `lengthMenu`, is answered with every row from `start` when at most `max_length` (default 1000) match, and refused
  with `page_out_of_range` and the real counts otherwise; it is never cut short. Before, `parse_request` refused it
  with `MalformedRequest` (422), so such a table got no answer. The counts run before the page for it, on SQL as on
  OpenSearch; on OpenSearch the most rows answered is the smaller of `max_length` and `max_result_window`. A table
  refused this way turns paging on or raises `max_length`. Not a break: a refusal becomes an answer. `length` 0 and
  values below -1 are still refused, now with a message that names -1.
- `DTParams.max_length`, read-only: the `max_length` the request was read with (`MAX_PAGE_LENGTH` for one validated
  without `parse_request`). Two requests are equal only when they were read with the same maximum:
  `parse_request(data, max_length=50) == parse_request(data)` is now False, since the two answer all rows differently.
- ColumnControl's date control is answered: `equal`, `notEqual`, `greater` and `less` compare whole days, as a
  SearchBuilder date condition does, and `empty` and `notEmpty` answer as for the other controls. A value that is not
  a day, one with a zone included, is `invalid_date`. Before, an active date search raised `MalformedRequest` (422).
  Not a break: a refusal becomes an answer. A date comparison whose `mask` leaves out `YYYY`, `MM` or `DD` is still
  refused, since its client compares months or years; remove the mask, or give it all three.
- DataTables' fixed searches (`search.fixed()`, `column().search.fixed()`) and DataTables 3's grouped searches
  (`columns([a, b]).search()` and its fixed form) are answered: each term is one more smart search, over all
  searchable columns, that column, or the group's columns, joined to the other searches with AND. Before, a request
  that carried one raised `MalformedRequest` (422). Not a break: a refusal becomes an answer. A function term, which
  DataTables sends as the text `function`, is still refused, since the server cannot run it.

### Changed

- A request column is the declared column its `name` names, or else the one its `data` names. Before, a `name` that
  was set always decided, so a page whose `name` named no declared column had its sort and filters on that column
  refused even when its `data` was declared. Such a page is now answered, and its global search now looks in that
  column too, so more rows can match. A misspelt `name` beside a declared `data` is no longer refused: the column
  sorts and filters by `data`.
- A SearchBuilder criterion, whose `origData` is always the column's `data`, now acts on the column that `data`'s
  first request column resolves to. On a page whose column has a declared `name` that differs from its declared
  `data`, the criterion moves from the `data` column to the `name` column, so sort, column search, ColumnControl and
  SearchBuilder act on one column. With no request column of that `data`, `origData` is read as a name, as before.
- `check_mapping` accepts a `wildcard` field for a `text='keyword'` column, which it used to report as a type no
  column reads. It now reports an orderable column or the key on a `wildcard` field (OpenSearch 3.10.0 sorts one
  descending in ascending order), a searchable string column whose field is not indexed (its substring searches
  find nothing), and a searchable number, date or boolean column whose field has neither an index nor doc values.
  A start-up that passed the check before can now raise `SchemaError` for such a column. **Breaking.**
- A finished SearchBuilder criterion of SearchBuilder's `array` type now raises `MalformedRequest` (422), whose
  message names the fix: give the column the `searchBuilderType` of the type the server declares for it, or remove
  the condition. Before, its `=`, `!=`, `contains`, `null` and `!null` were answered by the column's declared type,
  matching the cell as one value rather than as the list the client meant, and `without` was refused without a fix.
  An unfinished one still adds nothing. **Breaking.**
- On SQL, a request that filters nothing beyond the base filter and the scope runs one `COUNT(*)`, which answers
  both `recordsTotal` and `recordsFiltered`, as OpenSearch already did; with a `total_cache` holding its total, it runs
  none. Before, it counted twice, and the filtered count ran even when the total was cached. With a cache,
  `recordsFiltered` of such a request is now as old as the total (up to `ttl` seconds). A request for all rows
  (`length` -1) still counts each time, and its count refreshes the cache.
- A number too large for a float (`1e400`, `-1e999`) is still `invalid_number`, now with the message
  `The filter on "<column>" needs a number between -1.7e308 and 1.7e308.` and the log event
  `datatables_number_too_large`. Before, it was told to write a number "like 42 or -3.5", which it already was.
- A column `name` or `field` that is not a string (`Column(5)`) raises `SchemaError` naming what was written. Before,
  it raised `AttributeError`.
- An interval column (SQLAlchemy's `Interval`, PostgreSQL's `INTERVAL`) declared without a type is a string, matched
  by the text the database writes for it. Before, SQLAlchemy's `Interval` was read as the date-time it stores where a
  database has no interval type, so a date filter compared it with days near 1970 there and failed on PostgreSQL.
  Declared `number` or `date`, it now raises `SchemaError` naming `INTERVAL` and the fixes; before, `number` was
  refused with advice to declare it `date`, and `date` was accepted. A table that declares one `date` no longer builds:
  leave the type unset (with `searchable=False` if a search on its text would mislead), or declare an expression of
  its seconds as `number`. **Breaking.**
- A SearchBuilder node that holds both a group's keys (`criteria`, `logic`) and a criterion's raises
  `MalformedRequest` (422). Before, it was read as a group and its condition silently added nothing. SearchBuilder
  never sends one; a hand-built request can.

## [0.6.0] - 2026-11-29

This release makes `DTResponse` refuse an argument it does not have, so a misspelt `error_code=` fails where it is
written instead of sending an answer without its code. It also documents slow queries: where each database and
OpenSearch sets a timeout, what `fetch` raises when one fires, and that a client that leaves does not stop its query,
and it states how an OpenSearch `float` field matches a number too small for its format.

**Upgrade impact:** this is a minor release and it breaks the Python API: `DTResponse(...)`, or a dict validated as a
`DTResponse`, with a key it does not have, such as `error_code` or `records_total`, raises `ValidationError` where the
key was ignored. Search the code for `DTResponse(`, `DTResponse.model_validate` and routes declared `-> DTResponse` or
`response_model=DTResponse`: such a route that returns a dict with another key (`columnControl`, say) now answers 500.
Use the field names `errorCode`, `recordsTotal` and `recordsFiltered`, and return a dict with keys of your own from a
route declared to return a dict, as docs/usage.md's ColumnControl route does. The wire format is unchanged.

**Security:** none; this release fixes no known vulnerability.

### Added

- `docs/usage.md` has a section on slow queries and timeouts, and `docs/databases.md` lists each engine's timeout
  setting and what it raises: the library sets no timeout, and with FastAPI on uvicorn a route keeps running after its
  client disconnects, so a timeout on the database or the OpenSearch client is what bounds a slow query.
- `docs/databases.md` and the README state that an OpenSearch `float` or `half_float` field compares the value it
  stores: a tiny positive number such as `1e-50` on `float` is stored as 0, so `=` with it also finds rows holding
  zero, and a row whose source shows it is found by `= 0`. This is kept, since a fix would only trade that wrong
  answer for another; a field mapped as `double` keeps such numbers apart.

### Changed

- `DTResponse` refuses an argument it does not have: `DTResponse(draw=1, error_code='query_failed')` or
  `records_total=9` raises `ValidationError` naming it. Before, it was dropped, and the answer went out without its
  code or with a total of 0. The refusal is raised where the answer is built, which is often an application's error
  handler, so a misspelt argument there is now a server error instead of an answer without a code. The fix is the
  field's own name: `errorCode`, `recordsTotal`, `recordsFiltered`. **Breaking.**

## [0.5.0] - 2026-11-29

This release renames the answer's `error_code` to `errorCode`, like DataTables' other camelCase keys, and describes the
FastAPI adapter's route in the OpenAPI document: the request, the answer and the 422. It adds `USER_ERROR_CODES`, to
tell a user's mistake from a `query_failed` at run time, and a DataTables 2 page to the example application, next to
its DataTables 3 page.

**Upgrade impact:** this is a minor release and it breaks the wire format and the Python API: the answer's
`error_code` key is `errorCode`, and so are the `DTResponse` attribute and constructor argument. A client that reads
`error_code` reads `errorCode` instead; Python code that reads `response.error_code` or passes `error_code=` uses
`errorCode`. Reading `response.error_code` raises `AttributeError`, but `DTResponse(..., error_code=...)` is not
refused: the argument is ignored and the answer carries no `errorCode`, so search the code for `error_code=`. The
codes themselves, and the log records' `error_code` attribute, are unchanged.

**Security:** none; this release fixes no known vulnerability.

### Added

- `datatables_backend.fastapi.DATATABLES_OPENAPI_RESPONSES` and `DATATABLES_OPENAPI_REQUEST`: pass them to a route as
  `responses=` and `openapi_extra=` and its OpenAPI document shows the answer, the 422 (an object under `detail`, not
  FastAPI's default list), the 400 and the request: the JSON object typed, a form as text fields (#295).
- `datatables_backend.USER_ERROR_CODES`: the user-error codes as a `frozenset`, to tell a user's mistake from a
  `query_failed` at run time.
- `docs/usage.md` shows an answer for a failure that is not the user's (`DTResponse.query_failed`) and how the library's
  log reaches structlog. The README says how to run the example application.
- The example application serves the same table through one route to a DataTables 3 page (3.1.6, ColumnControl
  2.1.3) and a DataTables 2 page (2.3.8 with jQuery 4.1.0, ColumnControl 1.2.1). Its test pins both pages' captured
  requests, which are the same. The README's "Tested with" names both majors: the current one and the one before it
  are tested, and DataTables 1.10 and later send the same protocol but are not tested (#296).

### Changed

- The answer's `error_code` is now `errorCode`, in the JSON (`to_dict()`, a FastAPI answer) and as the `DTResponse`
  attribute and constructor argument, like DataTables' other camelCase keys (`recordsTotal`, `recordsFiltered`). The
  codes are unchanged. A client that reads `error_code` reads `errorCode` instead; Python code that reads
  `response.error_code` or passes `error_code=` uses `errorCode`. The log records keep their `error_code` attribute
  (#298). **Breaking.**

## [0.4.0] - 2026-11-29

This release makes a table refuse more declarations that cannot work when it is built, adds an optional start-up check
of an OpenSearch declaration against its index mapping (`check_mapping`), lets a `scaled_float` column refuse a number
OpenSearch would clamp, and corrects two SQL answers: a single-precision `real` on PostgreSQL and a fraction compared
with an integer column. On every backend, a date filter on 9999-12-31 is now answered instead of refused.

**Upgrade impact:** this is a minor release and it breaks the Python API; read Changed and Fixed before upgrading. These
declarations now raise `SchemaError` when the table is built: on OpenSearch, a searchable number column without
`number=` (write the field's mapping type); on SQL, a boolean column declared `number` or `date`, a number column
declared `date`, and a source whose rows come from a `UNION` without `unique_key`; on either backend, a column whose
name or `field` is blank, whose `searchable` or `fold_case` is not a bool, or whose `orderable` is neither a bool nor
`None`. Build each table once, as at start-up, to find them. `parse_request` raises `ValueError` or `TypeError` for a
`max_length` that is not a whole number of at least 1. Some SQL searches answer differently where the old answer was
wrong, and a date filter on 9999-12-31 is answered instead of refused (Changed and Fixed list each).

**Security:** none; this release fixes no known vulnerability.

### Added

- `IndexColumn(..., number='scaled_float', scaling_factor=...)`: with the field's scaling factor, a number whose
  scaled value passes ±2^63 is refused with `invalid_number`, where OpenSearch would clamp it and find the document
  holding the field's largest or smallest value (PRD-D23). A factor on another kind, or one that is no positive
  finite number, raises `SchemaError`. `check_mapping` cannot compare the factor: `_field_caps` does not report it.
- `SearchTable.check_mapping(client)` and `check_mapping_sync(client)`: an optional start-up check of the declaration
  against the index mapping (PRD-D8). One `_field_caps` call reads the fields a filter, an order or the key reaches,
  and one `SchemaError` lists every column whose field does not fit, with the declaration that does. Examples are a
  plain `Column` on a `keyword` field (whose `.keyword` lookup found nothing), a date or boolean field declared a
  string, a number kind that is not the field's, a field mapped two ways across indices, and an unmapped field.
  Without the privilege `indices:data/read/field_caps` (the `search` action group lacks it) it returns `False` and
  logs one warning; the table works as before. Requests still never read the mapping.

### Changed

- **Breaking:** on OpenSearch a searchable number column declares its field's kind,
  `IndexColumn('pages', type='number', number='integer')`, or the table raises `SchemaError` when it is built, naming
  the column and the kinds (PRD-D23). Write the field's mapping type. Before, a column without a kind sent a number
  its field refuses to the server, and the request failed with the client's `RequestError` instead of
  `invalid_number`; `-1` in a list on an `unsigned_long` found the document holding 2^64-1. A column declared
  `searchable=False`, and one that reads the document id, need no kind.
- A date filter takes 9999-12-31, the last day there is: a condition that reaches it has no upper bound, so `=`
  9999-12-31 finds the rows that use it as an open-end marker, and `<=`, `between` up to it, a list entry and
  `contains` of `9999` are answered too (PRD-F24). Only `>` 9999-12-31 is still refused, with a reason that says so.
  Before, every condition with that day was refused with `invalid_date`.
- On SQL, a boolean column declared `number` or `date`, and a number column (integer, numeric or float) declared
  `date`, raise `SchemaError` when the table is built, as a string column declared another type already did
  (PRD-D22). The message names the fix: declare a boolean column `boolean` (it takes `1` and `0` too) or declare
  `cast(column, Integer)` a number; declare a number column `number`, or declare an expression that yields a date
  from it. Before, PostgreSQL and SQL Server refused a boolean compared with a number at query time, and SQLite
  answered it. An integer column declared `boolean` (a MySQL `TINYINT(1)`) is accepted as before.
- A SQL source whose rows come from a `UNION` (or another compound select), such as a union's subquery, a subquery
  over one or a join with one, needs `unique_key`: without it the table raises `SchemaError` when it is built.
  SQLAlchemy reports the first branch's primary key for a union, which another branch can repeat, so rows that shared
  key values could repeat or go missing across pages. A union in a `WHERE` only filters, and is judged as before. A
  table that used to build and now fails to build is the declaration being wrong.

### Fixed

- A column declared with a name or `field` of only white space, or with a `searchable` or `fold_case` that is not a
  bool or an `orderable` that is neither a bool nor `None`, now raises `SchemaError` when the table is built, naming
  the column or what was written, and the fix. Before, a blank name or `field` built on OpenSearch, and on SQL a blank
  name built when a `field` named the column (otherwise SQL refused it only as a missing column, with no fix), and a
  flag built and was read as it happened to (`searchable='no'` made the column searchable, and on SQL `orderable=0`
  made it orderable). A table that used to build and now fails to build is the declaration being wrong.
- A `search_value` hook object that is false as a bool now runs. Before, it was skipped, and the column was compared
  with the text as typed.
- `unique_key=''` now raises saying it names no column, and a name that no declared column has is quoted as written.
  Before, `''` was reported as an unknown name with nothing to read.
- On PostgreSQL a search finds a single-precision `real` as the table shows it: one of a million or more, written
  with an exponent in its own text (`1.234567e+06`), is searched as a double's text (`1234567`). Before, a search for
  `1234567` found nothing, and the documented remedy was a schema change.
- A number with a fraction on an integer column is compared exactly on every database: a range bound becomes the
  whole number next to it inside the range (`< 7.5` is `<= 7`), and `=` or a list entry matches nothing. Before,
  SQLite compared the fraction as a float (`= 8.0000000000000000001` found 8), MySQL and MariaDB found 0 for
  `= 1e-16383`, and SQL Server refused a fraction of more than 38 digits. A rounded bound outside the column's range
  is now `invalid_number`, as the same whole number is.
- `parse_request` raises `ValueError` for a `max_length` below 1 and `TypeError` for one that is not an `int` (or is
  a `bool`), saying `max_length` must be a whole number of at least 1, before it reads the request. Before, 0 or a
  negative number refused every page, and `True` every page of more than one row, as the client's mistake
  (`MalformedRequest`, logged as `datatables_length_refused`); a fraction was taken as the limit, and text or `None`
  raised a `TypeError` from the comparison.
- `RowHooks(row_data=...)` is typed to return any `Mapping[str, object]`, so a type checker no longer refuses a hook
  that returns, say, a `Mapping[str, str]` or a `TypedDict`. Nothing changes at run time.

## [0.3.0] - 2026-11-28

This release adds `SyncTable` and `AsyncTable`, so one function can serve a table of either backend, makes a table
refuse at construction a declaration that nothing reads, on a column that no search reaches, and holds a `DTParams`
validated without `parse_request` to the same page-length ceiling and `order` indexes as one that `parse_request` read.

**Upgrade impact:** this is a minor release and it breaks the Python API in three ways; read Changed and Fixed before
upgrading. `fetch` and `fetch_sync` take the handle and `params` by position only, so a call that passes `params=`,
`source=` or `client=` by keyword raises `TypeError`. A table with a `search_value`, `number=` or `text=` that nothing
reads, on a column that no search reaches (Changed lists each case), raises `SchemaError` when it is built; build each
table once, as at start-up, to find them. A `DTParams` validated by `DTParams.model_validate` or taken as a route's
plain body now raises Pydantic's `ValidationError` for a page over 1000 rows or an `order` index outside its columns (a
plain body is answered with FastAPI's 422). A request read through `parse_request` or `DataTablesParams` answers as
before.

**Security:** none; this release fixes no known vulnerability.

### Added

- `SyncTable` and `AsyncTable` (importable from `datatables_backend`): Protocols that `SQLTable` and `SearchTable` both
  satisfy, for code that serves either backend through one function. `AsyncTable[Handle, Scope]` types `fetch` and
  `SyncTable[Handle, Scope]` types `fetch_sync`, and a type checker infers both parameters from the table you pass. See
  "One endpoint for either backend" in docs/usage.md.

### Changed

- The handle of `fetch` and `fetch_sync` (`source` on `SQLTable`, `client` on `SearchTable`) and `params` are now
  positional-only on both tables, so `table.fetch(params, handle, scope=...)` is the one call that works on either. A
  call that passed `params=`, `source=` or `client=` by keyword raises `TypeError` now: pass them by position, as every
  documented call already does.

- A table now raises `SchemaError` when it is built for a declaration on a column that no search reaches, which built
  before and was never used. If your table declares one of these, it raises now:
  - a `search_value` on a column declared `searchable=False`, or (OpenSearch) on a column that reads the document id
    (`_id`): the hook never ran, because no search reaches such a column (a column search, a SearchBuilder condition or
    ColumnControl's `contains` on it is refused with `invalid_filter`, and the global search leaves it out). Remove the
    hook, or (not on `_id`) declare the column searchable. The hook did change which requests were refused: a column
    search of only `"` or `!` on such a column was refused `invalid_filter` with it and is ignored without it, and a
    column search of more than 16 words on it was refused `invalid_filter` with it and is refused `too_many_words`
    without it. (A hook on a column that is no string column, or holds analysed text only, was refused already, and
    still is.);
  - (OpenSearch) a `number=` on a number column declared `searchable=False` or on `_id`: the kind only bounds the
    numbers a filter sends. Drop it, or (not on `_id`) declare the column searchable. (On a column that is no number
    column, `number=` was refused already, and still is; on a column that is not searched that message now says only
    to drop it.);
  - (OpenSearch) a `text=` on a string column that reads `_id`, or on a string column declared `searchable=False` and
    `orderable=False` that is not in `unique_key`: no string field of it was read. Drop it, or (on the second) declare
    the column searchable. A `text=` on the key, and on an unsearchable column with the default `orderable`, stays: it
    picks the field the column is sorted by. (On a column that is no string column, `text=` is refused too, since 0.2.0:
    see its Changed.)

### Fixed

- A `DTParams` validated without `parse_request`, by `DTParams.model_validate` or as a FastAPI route's plain body
  (`params: DTParams`), is held to the default page-length ceiling of 1000 and to `order` indexes within its columns,
  and raises Pydantic's `ValidationError` otherwise, with the message `parse_request` gives. Before, such a request with
  `length` 5000 was answered with a page of 5000 rows, an `order` index past its columns raised `IndexError` in `fetch`,
  and an index of -1 sorted by the last column. A `DTParams` that `parse_request` read under a higher `max_length` keeps
  its length when that instance is validated again (its `model_dump()` is held to 1000 again). See "Page length" in
  docs/usage.md.

## [0.2.0] - 2026-11-28

This release makes a table refuse at construction several declarations that never worked as declared, changes the
default of `IndexColumn.text` to `None`, adds the `double` and `scaled_float` number kinds for OpenSearch columns, and
changes a few answers (see Fixed): a number written as minus zero or a negative one too close to zero, the limits on a
number's digits and on a `half_float`, a reversed `between`, and a column search with no word.

**Upgrade impact:** this is a minor release and it breaks the Python API in two ways; read Changed before upgrading.
A table that declares something that never worked as declared now raises `SchemaError` when it is built, where it
built before and then did nothing, answered wrongly, or failed on the first request that used it (some already failed
to build with another message; see Changed), and `IndexColumn.text` reads `None` where it read `'text+keyword'`. Build
each table once, as at start-up, to find the declarations to change. A few answers change (see Fixed): most were wrong,
and a negative number too close to zero for a double now answers as `0`. Nothing else needs a change.

**Security:** none; this release fixes no known vulnerability.

### Added

- On OpenSearch, `IndexColumn(number=...)` accepts `double` and `scaled_float`. Both refuse no finite number, so they
  are checked as a column with no kind is: at most 255 characters and finite as a double. A `scaled_float` still clamps
  a number whose scaled value passes a `long`, because its scaling factor lives in the mapping, which is never read.

### Changed

- **A table now raises `SchemaError` when it is built, for a declaration that never worked as declared.** The message
  names the column or what was written, and the fix. If your table declares one of these, it built before, or failed to
  build with another message, and raises this now:
  - **`text=` on a column that is not a string column** (OpenSearch): `text='keyword'`, `'text'` or `'text+keyword'` on
    a number, date or boolean column was ignored. Remove the `text=`.
  - **A `search_value` that is not callable** (both backends), such as `'x'`, `''` or `0`: on a string column that holds
    a whole string, the first request that compared a search value with the column (`=`, `!=`, a column search or the
    global search) raised `TypeError`, and a falsy one silently made the column compare by whole value. Pass a function
    from the search text to the value to compare, or remove it.
  - **An empty column name or `field`, or a name of `None`** (both backends): on OpenSearch an empty or `None` name
    with no `field=` reached the index as an empty or `null` field name; on SQL such an empty name was refused as a
    missing column with no fix and such a `None` one raised SQLAlchemy's `ArgumentError`; an empty `field=` was
    silently read as the name. Give the column a non-empty name, and drop an empty `field=` or give it the source's
    name.
  - **A `number=` or `text=` on an `IndexColumn`, or a `type=` on a `Column`, that is none of its accepted
    values**, such as a misspelling: a `number=` failed the first filter that carried a number to the column, and a
    `type=` the first SearchBuilder condition on it (each a 500 through the FastAPI adapter; on SQL a string column
    already refused a misspelled `type=` at build), and a `text=` wrongly refused the column's whole-string conditions,
    lists of exact values (a `multi_values` list, a categorical regex, a ColumnControl list) and ordering, and matched
    its searches as analysed text only. Use one of the accepted values, which the message lists; `number='double'` and
    `'scaled_float'` are accepted now (see Added).
- **`IndexColumn.text` is `None` when it is not declared** (OpenSearch), where it was `'text+keyword'`. If your code
  reads `column.text`, or compares an `IndexColumn` with one built with `text='text+keyword'` (`IndexColumn('x') ==
  IndexColumn('x', text='text+keyword')` is now false), read `None` as `'text+keyword'` on a string column; a string
  column that does not declare it is still read as `text+keyword`, so its answers do not change. An explicit
  `text=None`, which the type did not allow, now behaves as not declaring it.

### Fixed

- On OpenSearch, a number written as zero with a minus sign and a point or an exponent, such as `-0.00`, or a negative
  number too close to zero for a double, such as `-1e-400`, is sent as `0` and answers as `0` does, as a SQL
  `Float` column compares it. Before, it was sent as -0.0, which a `double`, `float` or `half_float` field keeps apart
  from 0.0: on a document holding 0.0, `=`, `<=`, a column search and a list entry missed it, while `>` and `!=` found
  it. Two answers to know: `-1e-400` is not exactly zero, so it now gets the nearest double's answer where it got the
  exact one; and a document that itself holds -0.0 is no longer found by `=` with such a number, as it is not by
  `= 0`. docs/databases.md has every operator ("A `double`, `float` or `half_float` field keeps -0.0 apart from 0.0").
- On OpenSearch, a column declared `half_float` (`IndexColumn(number='half_float')`) answers `invalid_number` for
  `65519.999`, which the field reads through a 32-bit float as 65520.0 and refuses; before, the request failed with the
  server's own 400 (`[half_float] supports only finite values, but got [65520.0]`).
- The limit of 16,383 digits after the decimal point (the most PostgreSQL's `numeric` takes) is read from the number's
  value, not from how it is written: `1e-16383` and `1.0e-16383` are the same number, and the second is now answered
  too (it was refused for having too many digits after the point), as are `100e-16385` and `0e-16384`; `1e-16384` and
  its spellings are still `invalid_number`, and so is a nonzero number with a negative exponent beyond what a decimal
  holds (`1e-9999999999999999999`), which used to be told "needs one number" and now gets this limit's reason. On SQL
  Server, on a `Numeric` column (behind a `TypeDecorator` too) or a plain integer column, the limit of 38 digits
  refuses the numbers now answered above, except `0e-16384`.
- SearchBuilder's `between` and `!between` take their two values in either order, as SearchBuilder's own filter does:
  `between` `8` and `7` is the range from 7 to 8. Before, a reversed pair answered no row for `between` and every row,
  rows without a value too, for `!between`. Numbers are compared as numbers and dates as days, so `10` and `9` are taken
  as the range from 9 to 10, though `10` sorts first as text.
- A column search whose text has no word, such as a lone `"`, a bare `!` or `!x`, adds nothing, so the request is
  answered as if it were not sent, on a column that is undeclared, nameless or declared unsearchable, and beside a
  `multi_values` list, which alone then answers. ColumnControl's `contains`, a column search, is covered too. Before,
  each of these was refused with `invalid_filter`, and so was text of spaces only beside such a list. A column search
  with `regex: true` is unchanged: spaces there are still a categorical value. So is text other than spaces on a column
  with a `search_value` hook, whose text is one whole value, and text holding a control character is still refused with
  `invalid_character`.

## [0.1.3] - 2026-11-25

This release lets an application keep the `recordsTotal` count in a store of its own, such as Redis, which is handed
only a hashed key and never a value from a request. It also lets an OpenSearch number column say what type its field
has: a number outside that type's range then answers `invalid_number`, a mistake the user can fix, where it failed the
whole request with the client's own error before.

**Upgrade impact:** none. Both additions are optional: a table with no `total_cache` or with a `TotalCache`, and a number
column that declares no type, behave as in 0.1.2, and no change to your code is needed.

**Security:** none; this release fixes no known vulnerability.

### Added

- `total_cache=` takes any object with `get` and `put`: `TotalStore`, or `AsyncTotalStore` for `fetch`, both exported
  from `datatables_backend`. `TotalCache` is the in-process one and is unchanged for a caller. The store is handed an
  opaque SHA-256 digest of the key, never a bound value. `fetch_sync` raises a `TypeError` for an async store: before
  it queries anything when the store's methods are coroutine functions, at the first store call when a plain method
  returns an awaitable ([#162]).
- `IndexColumn(..., type='number', number=...)` declares an OpenSearch number field's mapping type: `byte`, `short`,
  `integer`, `long`, `unsigned_long`, `float` or `half_float` (`NumberKind`, exported from
  `datatables_backend.opensearch`). A number OpenSearch refuses for that type is answered with `invalid_number` before
  the query, where it failed the request with the client's `RequestError`; the message names the range and never the
  value. `byte` and `short` refuse only beyond an `integer`'s range, as OpenSearch does. A column that declares no kind
  behaves as before, and `number=` on a column that is no number column raises `SchemaError`. A list of `-1` on an
  undeclared `unsigned_long` still finds the document holding 2^64-1, which OpenSearch reads it as; a declared kind
  refuses it ([#47]).

## [0.1.2] - 2026-11-25

This release makes number filters on SQL `Numeric` columns exact, fixes an error on PostgreSQL with asyncpg, and stops
a silent rounding on PostgreSQL with psycopg 3 or asyncpg. An application on 0.1.1 can upgrade without changing code;
a few numbers that no database can represent are now refused with `invalid_number` (see Fixed).

### Fixed

- A number filter on a `Numeric` column through `fetch` on PostgreSQL with asyncpg raised `numeric field overflow` when
  the number had more digits than the column declares (31 nines on a `Numeric(32, 2)`); it
  now answers, as the sync drivers did.
- A number written with a point or an exponent (`12345678901234567.89`, `3.1e-1`) is now compared exactly with a
  `Numeric` column on PostgreSQL, MySQL, MariaDB and SQL Server. It went as a float before, so `=` on a column holding
  `12345678901234567.89`, `...67.90` and `...68.00` found all three rows, and a filter on a number of 17 or more digits
  could match a neighbour or miss the row. A patch release may correct an answer that was wrong, and this is one: a
  filter that matched a neighbour now matches the number asked for. SQLite is unchanged, since it stores a `Numeric` as
  a float or an integer; a `Float` column and OpenSearch still compare as floats.
- On SQL Server, a number of more than 38 digits in all, before and after the decimal point, that is compared with a
  `Numeric` column (or with an integer column, for a number with a fraction) is now refused with `invalid_number` ("at
  most 38 digits in all ... shorten the number") for every condition, where such a number written with a point or an
  exponent was answered as a float before. A `Float` column is not refused. The request no longer fails in the driver
  for a number that is a decimal.
- `invalid_number` is now also the answer, on every database, for a number written with an exponent beyond what a
  decimal holds (`1e9999999999999999999999`) and for one with more than 16,383 digits after the decimal point, the most
  PostgreSQL's `numeric` takes (`1e-20000`); a negative exponent was read as zero before. On PostgreSQL, `= 1e-400` on a
  `Numeric` column now finds no row, where it matched a row holding zero. On MySQL and MariaDB it still does (see
  docs/databases.md).
- On PostgreSQL with psycopg 3 or asyncpg, a filter with a fraction on an integer column of a converting type (a
  SQLAlchemy `TypeDecorator` over an integer) was rounded to a whole number, so `> 7.5` missed a row holding 8; it is
  now compared as the number (as a float, without the type's conversion).
- A number with a fraction on an integer column (`= 8.0000000000000000001`) is compared as written on PostgreSQL,
  MySQL, MariaDB and SQL Server, where a float of it was the whole number 8.

## [0.1.1] - 2026-11-24

This release answers ColumnControl's per-column filters, adds `scope=`, a per-request filter such as a user's rows,
bounds the total cache, and answers HTTP 400 when a client disconnects while the request body is read. An application
on 0.1.0 can upgrade without changing code.

### Added

- `TotalCache(max_entries=...)`: a bound on the totals kept, 10,000 by default, the one stored longest ago dropped first
  ([#50]). A `max_entries` below 1 raises `ValueError`.
- `scope=` on `fetch` and `fetch_sync` of `SQLTable` and `SearchTable`: a filter for one request, such as a user's rows,
  ANDed with `base_filter` and kept apart in the total cache, so one table and one cache serve every user ([#79]). Not
  breaking.
- ColumnControl's per-column filters are answered on both backends ([#163], [#164], [#165]; PRD-F45): its text, number
  and list controls, with every logic (`contains`, `notContains`, `equal`, `notEqual`, `starts`, `ends`, `empty`,
  `notEmpty`, and the number control's `greater`, `greaterOrEqual`, `less`, `lessOrEqual`). Each answers as the column
  search or SearchBuilder condition it matches, so the type rules are those of that condition. They count toward the
  existing bounds (64 column searches, 256 values in a list and 512 in all, 960 conditions), and their mistakes come
  back as a normal answer (HTTP 200) with the usual codes, `invalid_filter` and `invalid_number` among them, as a column
  search's do. Unlike the browser, `less` and `lessOrEqual` leave out a row with no value (PRD section 5). They work
  with DataTables' default POST and with `submitAs: 'json'`, and not with an `ajax.data` that returns a string, since
  ColumnControl adds its filters after it has run (README).

### Changed

- A request with an active ColumnControl search or list is no longer refused as a whole: until now any active one raised
  `MalformedRequest` ("Invalid columns parameter."), the 422 of the FastAPI adapter. What is still refused raises
  `MalformedRequest` with a message that says what to change: an active search of ColumnControl's date control, a logic
  outside the set, a value with no logic, a list entry that is neither text nor a whole number, and a list that is no
  array and no object keyed by indexes.
- A `TotalCache` that would hold more than 10,000 distinct totals now drops the oldest (a request for it counts again),
  where it grew without limit before. Pass a larger `max_entries` to keep more.
- The FastAPI dependency answers HTTP 400 when the client disconnects while the request body is read (a user who leaves
  the page, a proxy that times out), with the `detail` "The request body could not be read: the client disconnected;
  send the request again." ([#151]; PRD-A9). Until now Starlette's `ClientDisconnect` escaped the dependency, so the
  server tried to send a 500 into the dead connection and logged an unhandled-exception traceback for each one; an app
  that counts 5xx answers sees these become 400s, and its logs lose the tracebacks. It is no 422, which stays the answer
  to a `MalformedRequest`.

## [0.1.0] - 2026-11-24

The first release.

### What it does

- Reads a DataTables server-side request (the form DataTables posts, a JSON body, or a query string) and answers it:
  paging, ordering, the global search, column searches and SearchBuilder criteria. It is read-only and
  framework-agnostic.
- Takes its data from SQL through SQLAlchemy 2 (sync and async) or from OpenSearch (sync and async client). The tests
  run on SQLite, PostgreSQL 18, MySQL 8.4, MariaDB 12.3, SQL Server 2022 and OpenSearch 2.19 and 3.10.
- The server declares the columns, their types and what can be searched and sorted. A request cannot reach any other
  column, and the same rules and bounds apply on every source: capped page length, escaped wildcards, bounded lists and
  filters, no regular expressions run for a client.
- A user's mistake comes back as a normal response with one of eight stable error codes and a text that says how to fix
  it; any other failure raises, so the application decides how to report it.
- Pages are stable: every order ends with a unique key (the primary key on SQL, a declared `unique_key` on OpenSearch).
  OpenSearch serves the last pages of a large result by reversing the sort.
- Optional pieces: a cache for `recordsTotal`, row hooks (`DT_RowId`, `DT_RowData`, a row shaper), and a FastAPI
  dependency that reads the request.
- Installs by extra: `sqlalchemy`, `sqlalchemy-async`, `opensearch`, `opensearch-async` and `fastapi`.
- Not answered: DataTables' fixed and grouped searches, SearchPanes and ColumnControl filters. A request that carries one
  is refused (a malformed request, 422 in the FastAPI dependency) rather than answered with fewer filters.

### Added

- `docs/rules.md` states the 422 answer of the FastAPI dependency for a malformed request, with each shape the tests
  pin ([#152]).

### Changed

- Since 0.1.0rc3, `SQLTable` refuses a declared type that cannot fit the column's SQL type with a `SchemaError` when the
  table is built ([#46]): a table that constructed on 0.1.0rc3 or earlier may be refused. The refused cases are a
  string column declared `number`, `date` or `boolean`, and a date or date-time column declared `number`; the message
  names the column and both fixes.

## [0.1.0rc4] - 2026-11-24

Changes since 0.1.0rc3.

### Added

- `datatables_backend.ErrorCode` and `datatables_backend.MAX_PAGE_LENGTH`, and
  `datatables_backend.opensearch.partial_answer(answer, *, index)`, for code that works beside a table (see
  `docs/usage.md`).
- `docs/databases.md` says that an OpenSearch date or number field declared as a plain column fails a global search
  with the client's `RequestError`, and that declaring it `type='date'` or `type='number'` fixes it; the README's
  example says to declare every date, number and boolean field.

### Fixed

- Five dead or moved links, in the README and in a docstring of `protocol.py`.

### Changed

A tightening is a breaking change, and each is listed here with what to do.

- `SQLTable` raises `SchemaError` when it is built for a column whose declared type does not fit its SQL type: a
  string column (a string type, an `Enum`, or a `TypeDecorator` that stores one) declared `number`, `date` or
  `boolean`, and a date or date-time column declared `number`. Such a column was answered differently on each
  database (`=` 5 on text found '5' on SQLite, '5', '05' and '5.0' on MySQL) or the server refused the comparison
  (PostgreSQL). The message names the column and both fixes: declare it `string` or `date`, or give the column or
  its expression, by a cast, a type of the declared kind. Every other declaration, an integer or a
  boolean column declared `string` included, is accepted as before ([#46]).

## [0.1.0rc3] - 2026-11-24

Changes since 0.1.0rc2.

### Added

- CI also runs the tests on MariaDB 12.3 (pymysql, aiomysql) and through mysqlclient 2.3 on MySQL 8.4; the README's
  "Tested with" lists them, and `docs/databases.md` has MariaDB's default collation ([#58]).

### Fixed

- On SQL Server, a search for a number found no row when the column was a float of more than six digits: `CAST` writes
  1234567 as `1.23457e+006`, so the search `1234567` missed it, and the digits of the exponent matched instead. A column
  of a float type is cast by `FORMAT(x, 'R', 'en-US')` there now, so a number as the table shows it finds its row
  ([#71]; the measurements are in `docs/decisions/006-number-search-text.md`). The search costs about four times as
  much on a scan of a float column. PostgreSQL's single-precision `real` still writes an exponent, which
  `docs/databases.md` says.

### Changed

A tightening is a breaking change, and each is listed here with what to do.

- Each public module has an `__all__`: `datatables_backend`, `datatables_backend.sqlalchemy` (`SQLTable`),
  `datatables_backend.opensearch` (`SearchTable`, `IndexColumn`, `TextKind`) and `datatables_backend.fastapi`
  (`DataTablesParams`, `parse_datatables_request`). Import from these; any other module is internal.
- `InvalidFilter` is no longer exported by `datatables_backend`: it never reaches an application, since a user's mistake
  is an answer.
- The helpers each backend module defined without an underscore are internal now and renamed: `escape_like`,
  `escape_wildcard`, `partial_answer`, `MSSQL_DECIMAL_DIGITS`, `MAX_RESULT_WINDOW`, `DOCUMENT_ID`, the FastAPI
  adapter's `MALFORMED`, `FORM_FIELD_LIMIT` and `FORM_TYPES`, and the type aliases `AsyncSource`, `SyncSource`,
  `SyncClient` and `AsyncClient`. Annotate with the type of your own session or client instead.
- `SQLTable` raises `SchemaError` for an `IndexColumn`, which declares an OpenSearch field and which a SQL table
  ignored. Declare it as `Column(...)`.

## [0.1.0rc2] - 2026-11-23

Fixes and tightenings since 0.1.0rc1, which was tagged but not published.

### Fixed

- The FastAPI dependency read a JSON body only under `Content-Type: application/json`. DataTables' `ajax.submitAs: 'json'`
  alone keeps the form's Content-Type, so such a table was answered 422. The body is read whatever its Content-Type now:
  a JSON object as JSON, any other body as a form.
- A JSON request whose columns set no `data` raised `MalformedRequest`: DataTables sends the column's index, an integer,
  in that case, and so it does with `ajax.submitAs: 'json'`. It is read now, as the text of the integer.
- A column whose `data` is an object (DataTables' orthogonal data) raised `MalformedRequest`, in JSON and in a form. It is
  read now, as a column named by its `name`, or as a nameless one without.

### Changed

A tightening is a breaking change, and each is listed here with what to send.

- A request with no body is read from its query string whatever its method; a POST with an empty body was answered
  422. (Nothing that was answered before is answered differently: a body still wins over the query string, and the two
  are never merged.)

- A number in the request (`draw`, `start`, `length`, `order[i][column]`) must be a JSON integer, or ASCII digits with an
  optional minus, as DataTables writes it. `1.0`, `1.5`, ` 1`, `+1` and the JSON number `1.0` now raise
  `MalformedRequest`; they were read as 1.
- A boolean (`searchable`, `orderable`, `regex`) must be a JSON boolean or exactly the text `true` or `false`, as
  DataTables writes it. `True`, `yes`, `on`, `1` and the JSON numbers 0 and 1 now raise `MalformedRequest`; they were
  read as booleans. A client that writes `True` (Python's `requests` does, for a form) must send `true`.
- The message of a `MalformedRequest` says what to send, for example `Invalid draw parameter: send a whole number, as
  DataTables does.` It still names no key or value of the client.
- On an OpenSearch column of analysed text only (`text='text'`), `=`, `!=`, `starts`, `!starts`, `ends`, `!ends` and a
  list of values are now refused with `invalid_filter`, where they were answered as a phrase; `contains` and `!contains`
  are still answered. A `search_value` hook on such a column is now a `SchemaError` at construction ([#75]).

## [0.1.0rc1] - 2026-11-23

Tagged but not published: its deployment was rejected before upload, for the fixes in 0.1.0rc2.

The first release, a release candidate: install it with `pip install --pre datatables-backend`.

What it does: see [0.1.0].

[Unreleased]: https://github.com/hniedner/datatables-backend/compare/v1.2.1...HEAD
[1.2.1]: https://github.com/hniedner/datatables-backend/releases/tag/v1.2.1
[1.2.0]: https://github.com/hniedner/datatables-backend/releases/tag/v1.2.0
[1.1.0]: https://github.com/hniedner/datatables-backend/releases/tag/v1.1.0
[1.0.0]: https://github.com/hniedner/datatables-backend/releases/tag/v1.0.0
[0.10.0]: https://github.com/hniedner/datatables-backend/releases/tag/v0.10.0
[0.9.7]: https://github.com/hniedner/datatables-backend/releases/tag/v0.9.7
[0.9.6]: https://github.com/hniedner/datatables-backend/releases/tag/v0.9.6
[0.9.5]: https://github.com/hniedner/datatables-backend/releases/tag/v0.9.5
[0.9.4]: https://github.com/hniedner/datatables-backend/releases/tag/v0.9.4
[0.9.3]: https://github.com/hniedner/datatables-backend/releases/tag/v0.9.3
[0.9.2]: https://github.com/hniedner/datatables-backend/releases/tag/v0.9.2
[0.9.1]: https://github.com/hniedner/datatables-backend/releases/tag/v0.9.1
[0.9.0]: https://github.com/hniedner/datatables-backend/releases/tag/v0.9.0
[0.8.0]: https://github.com/hniedner/datatables-backend/releases/tag/v0.8.0
[0.7.0]: https://github.com/hniedner/datatables-backend/releases/tag/v0.7.0
[0.6.0]: https://github.com/hniedner/datatables-backend/releases/tag/v0.6.0
[0.5.0]: https://github.com/hniedner/datatables-backend/releases/tag/v0.5.0
[0.4.0]: https://github.com/hniedner/datatables-backend/releases/tag/v0.4.0
[0.3.0]: https://github.com/hniedner/datatables-backend/releases/tag/v0.3.0
[0.2.0]: https://github.com/hniedner/datatables-backend/releases/tag/v0.2.0
[0.1.3]: https://github.com/hniedner/datatables-backend/releases/tag/v0.1.3
[0.1.2]: https://github.com/hniedner/datatables-backend/releases/tag/v0.1.2
[0.1.1]: https://github.com/hniedner/datatables-backend/releases/tag/v0.1.1
[0.1.0]: https://github.com/hniedner/datatables-backend/releases/tag/v0.1.0
[0.1.0rc4]: https://github.com/hniedner/datatables-backend/releases/tag/v0.1.0rc4
[0.1.0rc3]: https://github.com/hniedner/datatables-backend/releases/tag/v0.1.0rc3
[0.1.0rc2]: https://github.com/hniedner/datatables-backend/releases/tag/v0.1.0rc2
[0.1.0rc1]: https://github.com/hniedner/datatables-backend/releases/tag/v0.1.0rc1
[#46]: https://github.com/hniedner/datatables-backend/issues/46
[#47]: https://github.com/hniedner/datatables-backend/issues/47
[#50]: https://github.com/hniedner/datatables-backend/issues/50
[#58]: https://github.com/hniedner/datatables-backend/issues/58
[#71]: https://github.com/hniedner/datatables-backend/issues/71
[#75]: https://github.com/hniedner/datatables-backend/issues/75
[#79]: https://github.com/hniedner/datatables-backend/issues/79
[#151]: https://github.com/hniedner/datatables-backend/issues/151
[#152]: https://github.com/hniedner/datatables-backend/issues/152
[#162]: https://github.com/hniedner/datatables-backend/issues/162
[#163]: https://github.com/hniedner/datatables-backend/issues/163
[#164]: https://github.com/hniedner/datatables-backend/issues/164
[#165]: https://github.com/hniedner/datatables-backend/issues/165
