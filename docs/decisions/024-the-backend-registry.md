# 024: The backend registry

This is the record of issue #443: one list of the backend combinations the library knows, with a status each, which
the SQL backend's untested-backend log event (PRD-A14) and the README's backend table both read. Nothing here is a
requirement. [READ] is from the source named; [RUN] was run on the date given.

## The decisions (the owner's answers of 2026-12-15, after an adversarial review of the plan)

- **One list in the core.** `datatables_backend/_backends.py` imports the standard library only. It covers every
  platform, SQLAlchemy and OpenSearch, since the README table shows both. Each entry has a platform, an engine (the
  SQL dialect, or `opensearch`), a driver (SQLAlchemy's name for it, or none), a status (`supported`, `untested` or
  `unsupported`), the versions CI runs, the way the README names the driver, and a note.
- **A combination not listed is untested.** Listing one as untested only adds what is known about it.
- **The key is `(dialect.name, dialect.driver)`.** It is read where `fetch` already reads the dialect, so it costs
  nothing more. `postgresql+psycopg_async` reports the driver `psycopg`, so a URL is never split by hand; the CI check
  reads each URL through SQLAlchemy's `make_url(...).get_dialect()`.
- **A `logging` WARNING, not `warnings.warn`.** The library's other events (`datatables_too_many_options`,
  `datatables_mapping_not_checked`) are log events on the `datatables_backend` logger, and an adopter's log pipeline
  already reads them. A Python warning goes to stderr, outside that pipeline, and a run with `-W error` turns it into
  an exception that would fail the fetch.
- **Once per process per combination.** The event says something about the deployment, not the request. A process
  that runs fetches concurrently may log it more than once, since the check and the record are not locked; that is
  harmless and cheaper than a lock on every fetch.
- **The server's version is not matched.** It is unknown before the first connect, and the versions CI runs are a few
  of the many in production: matching them would warn most adopters on every start. The README shows them as text.
- **The README table is generated** by `scripts/backends_table.py` between two markers, and a test in `scripts/`
  fails CI when the README differs. A second test ties the supported SQL entries to the `DTB_SQL_URL` and
  `DTB_SQL_ASYNC_URL` values of `ci.yml`, and the versions to the jobs' image tags and the OpenSearch matrix, so a new
  leg or a new image cannot leave the table behind.

## What is not built, and when it is

- **Refusing a combination at run time**, with `UnsupportedBackendError` (a `SchemaError` subclass; the name was
  agreed on 2026-12-15). Today no call reaches an unsupported entry: SQLAlchemy itself refuses an async engine over
  DuckDB's driver, which is not async (`InvalidRequestError`). A wrong answer on an untested engine is corrected by an
  engine rule, not refused: the 1.0 policy allows a correction. A raise that nothing reaches would be dead code.
  Trigger: a measured failure that no engine rule corrects and that a call can reach.
- **Detecting OpenSearch's distribution and version** in `check_mapping`. It would need a privilege the mapping check
  does not need today (decision 013 promises `indices:data/read/field_caps` only). Trigger: #439 (Elasticsearch), or
  OpenSearch #23777 fixed, so that the wildcard sort report can narrow by version.

## The first entries

- Supported: every CI leg's dialect and driver (SQLite with pysqlite and aiosqlite; PostgreSQL with psycopg, psycopg2
  and asyncpg; MySQL with pymysql, aiomysql and mysqldb; MariaDB with pymysql and aiomysql; SQL Server with pyodbc and
  aioodbc), and OpenSearch through opensearch-py.
- Untested when the list was written, supported since #440 the same day: DuckDB through duckdb-engine, whose dialect is
  `duckdb` and driver `duckdb_engine` [RUN 2026-12-15: `make_url('duckdb:///x.db').get_dialect()` with duckdb-engine
  0.17.0 and DuckDB 2.0.1]. A discovery run on 2026-12-15 (DuckDB 2.0.1, duckdb-engine 0.17.0, SQLAlchemy 2.1.10; the
  findings are on #440) found no fault in the code the tested engines share, and two searches by day that answered
  wrongly through the generic forms: the day text of a `DateTime` (its cast kept the time) and the UTC day of a
  `TIMESTAMPTZ` (read in the session's zone). #440 gave DuckDB its own forms for both and a `duckdb` CI job, so its
  sync use is supported; `docs/databases.md` holds its entries.
- Unsupported: DuckDB async. It has no async driver.
- Supported since #440 on 2026-12-16: Oracle through python-oracledb (dialect `oracle`, driver `oracledb` for sync
  and async alike) [RUN 2026-12-16: `make_url(...).get_dialect()` with SQLAlchemy 2.1.9]. A discovery run on Oracle
  Database Free 23.26.4 found one fault in the code every engine shares: the option lists' query labelled a column
  `rows`, a word Oracle 23 reserves. The other findings were Oracle's own (an empty string is NULL, `CAST` to text
  follows the session, a `NUMBER`'s range); `docs/databases.md` holds its entries.

## Survey: what other libraries do

- Django [READ]: a backend checks the server's version on connect and raises `NotSupportedError` below its minimum,
  once per connection alias. It says nothing about a backend it does not test.
- SQLAlchemy and Ibis (from memory, not checked): they mark what each dialect or backend cannot do, and do not warn on
  a combination nobody tested.
- So the untested event is this library's own choice. Logging it once per process keeps it from becoming noise.
