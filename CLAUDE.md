# datatables-backend

A read-only DataTables server-side library for several data sources. `docs/PRD.md` is the source of truth for scope,
requirements and milestones. Notes about the application this was derived from live only in the untracked
`CLAUDE.local.md`; they must never reach a tracked file or a commit message.

## Commands

- `uv sync`
- `uv run pytest`
- `uv run ruff format . && uv run ruff check .`
- `uv run basedpyright`
- `uv run --frozen --only-group docs python scripts/docs_site.py <new dir>` builds the documentation site in strict
  mode (a broken link or anchor fails it); `docs/zensical.toml` lists its pages. Preview with
  `python -m http.server -d <new dir>/site`.
- `uv sync --group recipes` installs Flask and Django for `tests/test_recipes.py` (the views of `docs/flask.md` and
  `docs/django.md`); without it those tests skip. CI's 3.14 tests leg installs it, and the `duckdb` group, which
  `scripts/test_backends_table.py`'s CI-leg check needs.
- `uv run --frozen python scripts/backends_table.py` rewrites the README's backend table from
  `src/datatables_backend/_backends.py` (`--check` only compares; `scripts/test_backends_table.py` runs it in CI).
- `uv run --frozen python scripts/trace_check.py` checks that a test names every enforced requirement of the PRD and
  that each xfail is strict; its docstring lists every check.
- `uv run --frozen python scripts/duplicate_check.py` fails on a block of 8 or more lines of code repeated across
  modules of `src` (its docstring states the rule), and `uv run --frozen lint-imports` on an import that breaks the
  layering of the Rules below (its contracts are in `pyproject.toml`); both run in pre-commit and CI's `lint` job.
- `uv run --frozen pre-commit run complexity --all-files` fails on a block of the package or of `scripts/` (its
  `test_*.py` aside) above radon grade A (complexity 1 to 5; xenon), and CI's `lint` job runs the same hook.
- `uv run --frozen pre-commit run dead-code --all-files` fails on unused code in the package (vulture at confidence
  60); a name it must take as used goes into `scripts/vulture_whitelist.py` with its reason, and CI's `lint` job runs
  the same hook. ruff's `ERA` refuses commented-out code.
- `uv run pre-commit install` once per clone (it installs the pre-commit and commit-msg hooks);
  `uv run pre-commit run --all-files` runs every hook by hand.
- `uv run pytest --cov=datatables_backend --cov=scripts --cov-branch --cov-report=xml && uv run diff-cover coverage.xml
  --compare-branch=origin/main --fail-under=95` checks the changed lines close to CI (CI's `coverage` job compares with
  the PR base or the push's previous commit, and adds the container legs' coverage, so a line only a database or
  OpenSearch runs counts there but not here).
- The `Mutation` workflow, started by hand before a release (`gh workflow run mutation.yml --ref <branch>`), changes one
  thing at a time in the package and runs the tests that cover it, offline and on each server; its artifact `mutation-results` holds the report; `scripts/mutation.py`'s
  docstring says how to run a part of it here (`uv sync --group mutation`) and read the results. Each mutant left over is
  killed by a test before the release or named in its pull request as one no caller can see, with the reason.
- `uv audit --locked` checks every package in `uv.lock` against the OSV advisory database, as the `Audit` workflow
  does daily; its header in `.github/workflows/audit.yml` says how a finding is dealt with.
- Container tests (CI runs them; locally they need the servers): `uv sync --group containers`, then
  `uv run pytest tests/test_sql.py tests/test_sql_paging.py tests/test_sql_ranked.py tests/test_sql_search.py tests/test_sql_vector.py
  tests/test_limits_sql.py tests/test_limits_ledger.py tests/test_cache_namespace.py tests/test_types_of_the_app.py tests/test_shown_values.py
  tests/test_reference_properties.py`
  with `DTB_SQL_URL` and `DTB_SQL_ASYNC_URL` naming a database called `dtb`, `dtb_test` or `dtb_test_...` (e.g. `postgresql+psycopg://...` and
  `postgresql+psycopg_async://...`) and `DTB_SQL_DIALECT` its dialect, and `TZ` naming a zone far from UTC on every
  database (CI uses `America/Adak`) and on PostgreSQL `PGTZ` too (CI uses `Pacific/Kiritimati`), or the timezone test
  fails; on Oracle the user is the database the name check reads (CI runs
  `oracle+oracledb://dtb_test:...@127.0.0.1:1521/?service_name=FREEPDB1` and `oracle+oracledb_async://...`), and
  `tests/test_sql_vector_oracle.py` runs there too, owning `dtb_test_vec_items` (and, quoted in lowercase,
  `"dtb_test_vec_items"`), the view `dtb_test_vec_view`, `dtb_test_vec_keys`, `dtb_test_vec_chunks` and `dtb_test_vec_passages` and the indexes on
  them, the tables `dtb_test_graph_person` and `dtb_test_graph_knows` with the property graph `dtb_test_graph_people`, and the private synonyms `cat`, `dtb_test_vec_items` and `dtb_test_vec_s1` to `dtb_test_vec_s8`; one test needs a second user, `dtb_test_other`, with the same
  password and the grants to connect and create tables and views, created as the `oracle` job's step does, in whose
  schema it owns `dtb_test_vec_items` and `dtb_test_vec_view`;
  its HNSW case after `vector_memory_size` is set and the instance restarted, as the `oracle` job's step does, its
  Oracle Text tests on gvenzl's regular image only (the slim one has no Oracle Text; `DTB_REQUIRE_ORACLE_TEXT=1`, as
  in CI, fails them there instead of skipping);
  on MariaDB, through `mariadb+` URLs, `tests/test_sql_vector_mariadb.py` runs there too, owning `dtb_test_vec_items`
  (and, where `lower_case_table_names` is 0, `Dtb_Test_Vec_Items`), `dtb_test_vec_keys`, `dtb_test_vec_chunks` and
  `dtb_test_vec_passages`, and the database `dtb_test_vec_other`, which it creates when it is missing (so the user must
  be allowed to create it), with its `dtb_test_vec_items`;
  on SQL Server `tests/test_sql_vector_sqlserver.py` runs there too (on 2025 every test, on 2022 the refusals and the
  graph tables), owning the graph tables `dtb_test_graph_person` and `dtb_test_graph_knows`, `dtb_test_vec_items`, `dtb_test_vec_keys`, `dtb_test_vec_chunks` and `dtb_test_vec_passages` in the default
  schema, the synonym `dtb_test_vec_alias` and the database `dtb_test_vec_other`, which it creates when it is missing (so
  the user must be allowed to create it), with its `dtb_test_vec_items`, and turning the database's `PREVIEW_FEATURES` on for one float16 test and off again, so the user must be
  allowed to alter the database's scoped configuration;
  DuckDB
  needs no server: `uv sync --group duckdb`, `DTB_SQL_URL=duckdb:///<dir>/dtb_test.duckdb` alone (it has no async
  driver, so the async tests skip) and `DTB_SQL_DIALECT=duckdb`; `tests/test_limits_sql.py` and `tests/test_limits_ledger.py` own on every database the tables `dtb_test_limits_words`, `dtb_test_limits_docs`,
  `dtb_test_limits_users`, `dtb_test_limits_shares`, `dtb_test_limits_profiles`, `dtb_test_limits_chunks`, `dtb_test_limits_models` and `dtb_test_limits_json`; the pgvector search-by-meaning tests that need a database run on PostgreSQL only,
  on a server with pgvector (CI uses `pgvector/pgvector:1.0.0-pg18`, and `0.8.7-pg18` for the vector tests alone) and `CREATE EXTENSION vector` run in the
  database; or
  `uv run pytest tests/test_opensearch_live.py tests/test_reference_opensearch.py tests/test_sveltedt_fixtures.py
  tests/test_limits_documents_live.py` with
  `DTB_OPENSEARCH_URL` naming an OpenSearch or an Elasticsearch cluster (the tests pick the client from its answer; an
  8.x Elasticsearch needs `uv pip install 'elasticsearch[async]<9'` and `uv run --no-sync`). SQL Server also needs
  Microsoft's ODBC Driver 18. The SQL tests own the tables `dtb_test_people`, `dtb_test_tags`, `dtb_test_stamps`,
  `dtb_test_panes` (with its PostgreSQL enum type `dtb_test_pane_level`), `dtb_test_shown` (with `dtb_test_shown_kind`), `dtb_test_vec_items` (one test makes it a
  partitioned table with the partition `dtb_test_vec_items_part`), `dtb_test_vec_keys`, `dtb_test_vec_tags` and `dtb_test_vec_chunks` (and on
  a pgvector server the database `dtb_test_vec_ext`, which `tests/test_sql_vector.py` creates when it is missing, with
  pgvector in its schema `Ext-Vec`, so the user must be allowed to create both, and its `dtb_test_vec_items` in
  `public` and in `Ext-Vec`; a few tests drop pgvector, give it another version in the
  catalogue beside the contrib extension `xml2`, or create the role `dtb"test` or, with a table and a view, `dtb_test_app`, each inside its own transaction, which
  is rolled back, so the user must be a superuser, as CI's is), `tests/test_django.py` owns the tables
  named `dtb_test_dj_...` and Django's `django_content_type` (on PostgreSQL also in the database
  `dtb_test_django_other`, which it creates when it is missing), `tests/test_every_read.py` owns there the views `dtb_test_every_runs`, `dtb_test_every_codes` and `dtb_test_every_parts` and the table `dtb_test_every_own_codes`, and the live OpenSearch tests own the indices
  `dtb-test-docs`, `dtb-test-docs-phrases`, `dtb-test-docs-lines`, `dtb-test-docs-panes`, `dtb-test-docs-oracle`,
  `dtb-test-docs-ranked`, `dtb-test-docs-graph`, `dtb-test-docs-sveltedt`, `dtb-test-docs-vector`, `dtb-test-docs-vector-twin`, `dtb-test-docs-vector-edge`, `dtb-test-docs-vector-far`, `dtb-test-docs-vector-quantized`, `dtb-test-docs-nested`, `dtb-test-docs-nested-plain`, `dtb-test-docs-nanos`, `dtb-test-docs-prices`, `dtb-test-docs-should`, `dtb-test-docs-limits`, `dtb-test-docs-limits-one` and `dtb-test-docs-limits-two`: each run drops them first. MongoDB: `uv run pytest tests/test_mongodb_live.py
  tests/test_reference_mongodb.py tests/test_limits_documents_live.py` with `DTB_MONGODB_URL` naming a server (e.g. `mongodb://localhost:27017`; the tests use its database `dtb_test`;
  CI runs 9.0.9 and 8.0.40 and also sets `DTB_MONGODB_VERSION`, which a test compares with the server's); the tests own the collections `dtb_test_live`, `dtb_test_live_folded`,
  `dtb_test_oracle`, `dtb_test_limits`, `dtb_test_limits_one` and `dtb_test_limits_two`, each dropped first.

The supported range is Python 3.12+ (tested on 3.12–3.15), Pydantic 2.10+ (2.12+ on 3.14 and 2.14+ on 3.15, the first
with a wheel for each), SQLAlchemy 2.0.31+ (2.0.30 fails to import on 3.13), opensearch-py 2.6+, elasticsearch-py 8.19+, PyMongo 4.13+,
Django 5.2+, FastAPI 0.133+ and python-multipart 0.0.9+. FastAPI 0.133 is the first release without a `starlette<1.0` cap, so it is
the oldest that runs with starlette 1.2+ (whose TestClient uses `httpx2`, which the dev group asks for). It still allows
starlette 0.40.0, whose TestClient uses `httpx`. To check the minimum versions, build a resolver-consistent environment
and run pytest with its own interpreter, as CI's `minimum-versions` job does. Its 3.12 leg, as below, also forces the
lowest starlette through an override and adds `httpx`, as the 3.15 leg does. For another Python, change `-p 3.12` to it;
on 3.13 and 3.14 drop the override and `httpx`; on 3.14 pin `pydantic==2.12.0`, on 3.15 `pydantic==2.14.0`:

```sh
uv venv -p 3.12 <scratch>/venv-min
printf 'starlette==0.40.0\n' > <scratch>/overrides.txt
uv pip install -p <scratch>/venv-min --override <scratch>/overrides.txt -e . --group dev --group release sqlalchemy==2.0.31 \
  pydantic==2.10.0 fastapi==0.133.0 python-multipart==0.0.9 opensearch-py==2.6.0 elasticsearch==8.19.0 pymongo==4.13.0 django==5.2 httpx
uv pip check -p <scratch>/venv-min
<scratch>/venv-min/bin/python -c 'from importlib.metadata import version as v
for p in ("sqlalchemy", "pydantic", "fastapi", "python-multipart", "opensearch-py", "elasticsearch", "pymongo", "django", "starlette"): print(p, v(p))'
<scratch>/venv-min/bin/python -m pytest
```

Don't use `uv run --with ... pytest`: the project's `pytest` script runs the project interpreter, which does not see the
`--with` overlay (seen with uv 0.13.7 in a fresh checkout). The explicit environment above is checked with
`uv pip check` and prints the versions that run the tests.

## Rules

- The core (`protocol`, `_cells`, `columns`, `_plan`, `_meaning`, `_limits`, `_lists`, `rows`, `cache`, `tables`) imports only
  Pydantic and the standard library. Each backend imports only its own extra. `sqlalchemy.ext.asyncio` is imported only
  under `TYPE_CHECKING`, because it needs `greenlet`.
- Every user mistake is found while parsing, planning (`_plan.plan()`) or building the query, before the page is
  queried; only the queries of PRD-C11 may run first. It is answered with one of the stable codes PRD-E2 lists, as
  HTTP 200 in the FastAPI adapter (PRD-A11). A structural error raises `MalformedRequestError`, answered 422. Any other failure raises.
- A message or log line never contains a search value or a name the client sent. A name is logged only when the
  server declared it.
- Tests go through the public API: `parse_request`, then `fetch` or `fetch_sync`. They run on real SQLite (sync and
  aiosqlite) and against a recording OpenSearch client; CI also runs the SQL tests on PostgreSQL, MySQL and SQL Server
  (`DTB_SQL_URL`, `DTB_SQL_ASYNC_URL`, `DTB_SQL_DIALECT`) and `tests/test_opensearch_live.py` on OpenSearch and
  Elasticsearch (`DTB_OPENSEARCH_URL`); the reference-evaluator property runs on each of them. A backend gap the PRD has
  yet to close is pinned as today's result, or as a `strict=True` xfail naming the expected exception, citing the PRD
  requirement; nothing is skipped silently. Before relying on a new test, check that it fails when the behaviour is
  broken.
- No application specifics: no field lists, no domain names, no app logging or config.
- Design test: maximum functionality with maximum portability and no surprise for the adopter. An exception is
  stated in the PRD and, with its reason, on `docs/differences.md`, which the README links. Nothing asks the consumer
  to change a schema or a mapping.
- Optimise for the current release of OpenSearch and SQLAlchemy, with a bias to the most used one. An older
  supported release may need configuration or pay a stated performance or feature penalty.
- A decision that is not a requirement, and the measurements behind a requirement, go to
  `docs/decisions/NNN-title.md`; the PRD's rationale stays short and points there. Engine facts go to
  `docs/databases.md`.
