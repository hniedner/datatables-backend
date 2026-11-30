# 019: The filtered count on large tables

This is the record of issue #240: how long `recordsFiltered`'s count takes against the page, on each engine, as the
table grows. `recordsTotal` can come from `total_cache`; the filtered count runs on every request. Nothing here is a
requirement. Every number is MEASURED on 2026-11-30 unless it says otherwise.

The finding: on SQL, a search the box sends over a large table is as slow as its filtered count. That count grows with
the table (about 0.4 s per million rows here on PostgreSQL, MySQL and SQLite), while the page of a search that matches
many rows takes about 1 ms at every size. On OpenSearch the exact count costs a few milliseconds at 10 million
documents, and it does not dominate. The owner decided on 2026-11-30 (the last section): no bound now, an issue in the
backlog instead; and SQL stops counting twice when nothing filters.

## How it was run

- **Where.** SQLite 3.53.1 on an arm64 workstation's bare metal. PostgreSQL 18, MySQL 8.4 and OpenSearch 3.10.0 in
  containers on an arm64 Linux VM with 4 vCPUs and 8 GiB of memory, one server at a time and nothing else running. The images are CI's, by digest.
  The issue asked for a VM sized like an ordinary database server; 4 vCPUs and 8 GiB is a small one.
- **Server settings, as an adopter sizes them for this memory.** PostgreSQL: `shared_buffers=2GB`,
  `effective_cache_size=6GB`, `work_mem=32MB`. MySQL: `innodb_buffer_pool_size=4G`. OpenSearch: a 4 GB heap, one shard,
  no replica, the index not force-merged. INFERRED: the defaults (128 MB buffers, a 512 MB heap) would starve a 10 million row
  table on a server of this size.
- **Clients.** SQLAlchemy 2.1.9 with psycopg 3.3.9 and PyMySQL 1.2.4, opensearch-py 3.2.0, Python 3.14.7, the library
  at `0bc497b`.
- **The table.** Row `n` holds `id` n (the primary key, the only index), `name` `'item n'`, `city` one of 1,000 names
  (`'city' + n*7919 % 1000`), `amount` `n*31 % 100000` and `created` `2000-01-01` plus `n % 9000` days. The string
  columns are `VARCHAR(40)`. On OpenSearch the strings are `text` with a `keyword` sub-field (the dynamic-mapping
  default), `id` and `amount` `integer`, `created` `date`.
- **The requests**, as DataTables sends them, all five columns searchable and orderable, a page of 10 from `start` 0:
  - unfiltered, in the default order (the key);
  - unfiltered, ordered by `name`, which has no index;
  - the search box with `city1`, which matches 11.1% of the rows (`city1`, `city10`-`city19`, `city100`-`city199`);
  - the search box with `9876543`, which matches no row of 1 million, 1 of 10 million and 20 of 100 million.
  On SQL the search is the library's `lower(...) LIKE lower('%term%')` over all five columns, numbers and dates as text.
- **What is timed.** Each request goes through `parse_request` and `fetch_sync`; each statement or call the library
  sends is timed on the client from send to answer, on an open connection, with no `total_cache`. On SQL that is the
  total count, the filtered count and the page, in that order. On OpenSearch the exact filtered count is part of the
  search (`track_total_hits: true`), so the same search body is then sent again with `track_total_hits: false`; the
  difference is the count's cost. A `_count` call runs for `recordsTotal` when the request filters.
- **Cold and warm.** Cold: the container stopped, the VM's page cache dropped, the container started, then one run.
  Warm: one run not kept, then the median of five (of three at 100 million). SQLite has no cold run: dropping macOS's
  file cache needs `sudo purge`, which was not run.
- **Not measured: SQL Server.** Microsoft ships SQL Server 2022 for amd64 only. On this arm64 VM its image crashed at
  start under emulation (segmentation fault in `launch_sqlservr.sh`), and GitHub's runners, where it does run, are no
  place for timings (the issue). INFERRED: SQL Server's count reads the matched rows as the others' do, so the finding
  holds for it until measured.
- The harness is listed at the end.

## Why these sizes

The issue asked for 1 and 10 million first, and 100 million only if the ratio of count to page still grew between
them. It did: for the broad search the page stays at about 1 ms while the count grows tenfold, so the ratio grows with
the table (PostgreSQL warm: 570 at 1 million, 4,000 at 10 million). 100 million was run on PostgreSQL, the most used
engine, and on SQLite, where it is cheap; MySQL and OpenSearch were not, since the two smaller sizes already showed
the same growth on MySQL and no dominance on OpenSearch.

## The result, warm

The filtered count against the page on SQL (all numbers are in the tables at the end):

| Engine | Rows | Broad search: count | Broad search: page | Rare search: count | Rare search: page |
|---|---|---|---|---|---|
| PostgreSQL | 1 million | 415 ms | 0.7 ms | 459 ms | 1.3 s |
| PostgreSQL | 10 million | 4.4 s | 1.1 ms | 4.6 s | 13.0 s |
| PostgreSQL | 100 million | 43.7 s | 1.1 ms | 47.9 s | 132 s |
| MySQL | 1 million | 341 ms | 0.6 ms | 376 ms | 374 ms |
| MySQL | 10 million | 3.5 s | 0.6 ms | 3.7 s | 3.8 s |
| SQLite | 1 million | 436 ms | 0.1 ms | 493 ms | 487 ms |
| SQLite | 10 million | 4.5 s | 0.1 ms | 5.0 s | 4.9 s |
| SQLite | 100 million | 44.9 s | 0.1 ms | 49.2 s | 4.9 s |

What it shows:

1. **A search that matches many rows is as slow as its count.** Its page stops at the tenth match in key order, so it
   takes the same time at every size; the count reads every row and grows linearly, about 0.35 to 0.45 s per million
   rows on each engine. At 1 million rows the box answers in about half a second, at 10 million in about 4 s, at 100
   million in about 45 s.
2. **A search that matches few rows is slow whatever the count does.** Up to 10 million rows its page takes as long
   as the count on MySQL and SQLite, and on PostgreSQL about three times as long. INFERRED, no plan was read: the page
   walks the key's index, hoping to stop early, and so visits every row in index order, while the count scans the
   table. A bound on the count does not help this search. INFERRED: an index that serves a substring search (such as
   PostgreSQL's `pg_trgm`) would. On SQLite at 100 million, where the term matches 20 rows, the page took 4.9 s, as at
   10 million, against 49 s for the count; the cause was not examined.
3. **Without a search, the count is small next to the order.** Unfiltered in key order, the page takes under 1 ms and
   each count 60 to 80 ms at 10 million on PostgreSQL and MySQL. Ordered by an unindexed column, the page takes longer
   than both counts together (293 ms against 152 ms at 10 million on PostgreSQL); INFERRED, it sorts the whole table.
4. **SQL counts twice when nothing filters.** The total and the filtered count take about the same time warm (the two
   count columns of the unfiltered rows in the tables at the end); INFERRED, both read the whole table. `total_cache`
   saves the first; nothing saves the second. OpenSearch counts once (PRD-C8).
5. **On OpenSearch the exact count is cheap.** Warm, at 10 million documents, the search with its exact count takes 17
   ms for the broad search against 9 ms without it, and 9 ms against 7 ms for the rare one; the `_count` for
   `recordsTotal` takes 2 ms. Cold, the whole request takes under 300 ms (the search without the count is sent second
   and so runs warm, which makes the cold difference larger than the count's own cost).
6. **Cold adds the disk once.** On MySQL cold, the first statement of each request (its total count) pays for reading
   the table: 1.7 to 2.4 s at 10 million, against 62 to 72 ms warm. The statements after it in the same request then
   run at up to about three times their warm times.

## Decisions

**1. A bound on the filtered count (#240's second step): not now; #333 in the backlog.** The count dominates the broad
search on every SQL engine measured, from about a million rows on. A bound would count at most a cap of matches
(`SELECT count(*) FROM (SELECT 1 ... LIMIT cap + 1)`); INFERRED, not run: the broad search would then take
milliseconds at any size. Against
it:

- `recordsFiltered` would mean "at least" past the cap. DataTables has no such count. INFERRED: its info line would say
  "of 10,001 entries" and its pager would offer a last page computed from that number, which is wrong. The last page of
  PRD-C10 and the all-rows refusal of PRD-C12 read the same count.
- It helps only the broad search. The rare search stays slow (point 2).
- It adds a public option and changes a count's meaning.

The owner's rule (2026-11-30): build it now only if building it later costs more. A bound is an opt-in table option,
default off, so it is additive and non-breaking, and it costs the same later. It waits in #333 until an adopter reports
slow filtered requests on SQL; its design then starts from how the page shows "more than N".

**2. One count when nothing filters, on SQL too: yes** (owner, 2026-11-30). PRD-C8's first sentence is OpenSearch's
alone. On SQL, when the request filters nothing beyond the base filter and the scope, the filtered count is the total,
so one count (or the cached total) can serve both. It saves a full count on every unfiltered request, which is every
page load, paging click and sort that has no search (about 70 ms at 10 million, 700 ms at 100 million on PostgreSQL),
and all of it when the total is cached. With a cache the two numbers are then stale together, never a filtered count
above the total. PRD-C8's first sentence drops "On OpenSearch,"; the change is its own pull request. A request for
all rows is the exception: its filtered count decides whether every row is answered (PRD-P13), and the page asks for
at most the maximum, so a cached total below a grown table would cut the rows short. It counts each time, as before,
and its count answers both and refreshes the cache.

## The result tables

Every run, as measured. A ratio is the filtered count's time over the page's.

| Engine | Rows | Mode | Request | Total count | Filtered count | Page | Filtered count / page |
|---|---|---|---|---|---|---|---|
| mysql | 1,000,000 | cold | unfiltered, key order | 273 ms | 14.3 ms | 0.9 ms | 15.4 |
| mysql | 1,000,000 | cold | unfiltered, unindexed order | 163 ms | 10.7 ms | 115 ms | 0.1 |
| mysql | 1,000,000 | cold | search, 11% match | 180 ms | 344 ms | 0.6 ms | 555.4 |
| mysql | 1,000,000 | cold | search, ~0 match | 189 ms | 368 ms | 369 ms | 1.0 |
| mysql | 1,000,000 | warm | unfiltered, key order | 10.1 ms | 12.4 ms | 0.4 ms | 28.2 |
| mysql | 1,000,000 | warm | unfiltered, unindexed order | 10.2 ms | 10.1 ms | 116 ms | 0.1 |
| mysql | 1,000,000 | warm | search, 11% match | 8.9 ms | 341 ms | 0.6 ms | 550.7 |
| mysql | 1,000,000 | warm | search, ~0 match | 9.6 ms | 376 ms | 374 ms | 1.0 |
| mysql | 10,000,000 | cold | unfiltered, key order | 2.4 s | 211 ms | 0.6 ms | 340.1 |
| mysql | 10,000,000 | cold | unfiltered, unindexed order | 1.8 s | 136 ms | 1.2 s | 0.1 |
| mysql | 10,000,000 | cold | search, 11% match | 1.8 s | 3.6 s | 0.8 ms | 4,784.4 |
| mysql | 10,000,000 | cold | search, ~0 match | 1.7 s | 3.9 s | 3.8 s | 1.0 |
| mysql | 10,000,000 | warm | unfiltered, key order | 62.5 ms | 63.4 ms | 0.5 ms | 117.4 |
| mysql | 10,000,000 | warm | unfiltered, unindexed order | 63.9 ms | 63.0 ms | 1.2 s | 0.1 |
| mysql | 10,000,000 | warm | search, 11% match | 63.0 ms | 3.5 s | 0.6 ms | 5,829.1 |
| mysql | 10,000,000 | warm | search, ~0 match | 72.1 ms | 3.7 s | 3.8 s | 1.0 |
| postgresql | 1,000,000 | cold | unfiltered, key order | 39.4 ms | 8.9 ms | 0.8 ms | 10.8 |
| postgresql | 1,000,000 | cold | unfiltered, unindexed order | 16.1 ms | 9.8 ms | 30.8 ms | 0.3 |
| postgresql | 1,000,000 | cold | search, 11% match | 16.3 ms | 462 ms | 1.1 ms | 412.1 |
| postgresql | 1,000,000 | cold | search, ~0 match | 17.8 ms | 524 ms | 1.3 s | 0.4 |
| postgresql | 1,000,000 | warm | unfiltered, key order | 9.2 ms | 8.8 ms | 0.5 ms | 16.3 |
| postgresql | 1,000,000 | warm | unfiltered, unindexed order | 8.9 ms | 8.5 ms | 31.3 ms | 0.3 |
| postgresql | 1,000,000 | warm | search, 11% match | 9.0 ms | 415 ms | 0.7 ms | 568.2 |
| postgresql | 1,000,000 | warm | search, ~0 match | 9.5 ms | 459 ms | 1.3 s | 0.3 |
| postgresql | 10,000,000 | cold | unfiltered, key order | 366 ms | 136 ms | 1.3 ms | 107.4 |
| postgresql | 10,000,000 | cold | unfiltered, unindexed order | 122 ms | 78.5 ms | 290 ms | 0.3 |
| postgresql | 10,000,000 | cold | search, 11% match | 155 ms | 4.3 s | 1.1 ms | 3,807.1 |
| postgresql | 10,000,000 | cold | search, ~0 match | 112 ms | 4.6 s | 13.9 s | 0.3 |
| postgresql | 10,000,000 | warm | unfiltered, key order | 78.8 ms | 69.7 ms | 0.6 ms | 126.7 |
| postgresql | 10,000,000 | warm | unfiltered, unindexed order | 80.9 ms | 70.7 ms | 293 ms | 0.2 |
| postgresql | 10,000,000 | warm | search, 11% match | 108 ms | 4.4 s | 1.1 ms | 4,009.2 |
| postgresql | 10,000,000 | warm | search, ~0 match | 94.6 ms | 4.6 s | 13.0 s | 0.4 |
| postgresql | 100,000,000 | cold | unfiltered, key order | 1.3 s | 730 ms | 2.7 ms | 272.5 |
| postgresql | 100,000,000 | cold | unfiltered, unindexed order | 1.7 s | 715 ms | 2.8 s | 0.3 |
| postgresql | 100,000,000 | cold | search, 11% match | 839 ms | 43.6 s | 1.4 ms | 31,618.4 |
| postgresql | 100,000,000 | cold | search, ~0 match | 1.1 s | 47.7 s | 138.9 s | 0.3 |
| postgresql | 100,000,000 | warm | unfiltered, key order | 768 ms | 700 ms | 0.6 ms | 1,167.4 |
| postgresql | 100,000,000 | warm | unfiltered, unindexed order | 739 ms | 759 ms | 2.8 s | 0.3 |
| postgresql | 100,000,000 | warm | search, 11% match | 692 ms | 43.7 s | 1.1 ms | 41,240.8 |
| postgresql | 100,000,000 | warm | search, ~0 match | 1.1 s | 47.9 s | 132.0 s | 0.4 |
| sqlite | 1,000,000 | warm | unfiltered, key order | 5.4 ms | 5.4 ms | 0.0 ms | 178.7 |
| sqlite | 1,000,000 | warm | unfiltered, unindexed order | 5.5 ms | 5.4 ms | 32.9 ms | 0.2 |
| sqlite | 1,000,000 | warm | search, 11% match | 5.7 ms | 436 ms | 0.1 ms | 4,839.7 |
| sqlite | 1,000,000 | warm | search, ~0 match | 6.6 ms | 493 ms | 487 ms | 1.0 |
| sqlite | 10,000,000 | warm | unfiltered, key order | 57.0 ms | 56.6 ms | 0.1 ms | 1,131.6 |
| sqlite | 10,000,000 | warm | unfiltered, unindexed order | 55.7 ms | 55.6 ms | 322 ms | 0.2 |
| sqlite | 10,000,000 | warm | search, 11% match | 61.5 ms | 4.5 s | 0.1 ms | 50,254.6 |
| sqlite | 10,000,000 | warm | search, ~0 match | 58.0 ms | 5.0 s | 4.9 s | 1.0 |
| sqlite | 100,000,000 | warm | unfiltered, key order | 640 ms | 701 ms | 0.1 ms | 11,679.7 |
| sqlite | 100,000,000 | warm | unfiltered, unindexed order | 637 ms | 634 ms | 3.6 s | 0.2 |
| sqlite | 100,000,000 | warm | search, 11% match | 608 ms | 44.9 s | 0.1 ms | 407,988.6 |
| sqlite | 100,000,000 | warm | search, ~0 match | 634 ms | 49.2 s | 4.9 s | 10.1 |

| Rows | Mode | Request | Search (exact count) | Same search, no count | `_count` calls |
|---|---|---|---|---|---|
| 1,000,000 | cold | unfiltered, key order | 53.5 ms | 5.0 ms | 0.0 ms |
| 1,000,000 | cold | unfiltered, unindexed order | 68.3 ms | 9.3 ms | 0.0 ms |
| 1,000,000 | cold | search, 11% match | 115 ms | 41.0 ms | 7.1 ms |
| 1,000,000 | cold | search, ~0 match | 76.8 ms | 25.7 ms | 7.4 ms |
| 1,000,000 | warm | unfiltered, key order | 4.5 ms | 3.0 ms | 0.0 ms |
| 1,000,000 | warm | unfiltered, unindexed order | 4.7 ms | 3.2 ms | 0.0 ms |
| 1,000,000 | warm | search, 11% match | 6.6 ms | 4.0 ms | 2.1 ms |
| 1,000,000 | warm | search, ~0 match | 4.5 ms | 3.2 ms | 2.0 ms |
| 10,000,000 | cold | unfiltered, key order | 37.5 ms | 12.8 ms | 0.0 ms |
| 10,000,000 | cold | unfiltered, unindexed order | 164 ms | 58.5 ms | 0.0 ms |
| 10,000,000 | cold | search, 11% match | 267 ms | 163 ms | 7.9 ms |
| 10,000,000 | cold | search, ~0 match | 196 ms | 65.3 ms | 7.3 ms |
| 10,000,000 | warm | unfiltered, key order | 3.4 ms | 2.5 ms | 0.0 ms |
| 10,000,000 | warm | unfiltered, unindexed order | 56.6 ms | 55.0 ms | 0.0 ms |
| 10,000,000 | warm | search, 11% match | 16.7 ms | 8.6 ms | 2.0 ms |
| 10,000,000 | warm | search, ~0 match | 8.6 ms | 7.1 ms | 1.8 ms |

## The harness

`bench.py`, run as `python bench.py load ENGINE ROWS` and then `python bench.py run ENGINE ROWS cold|warm [REPEAT]`, one
server at a time. The run used it as listed, except that the Podman machine's name was written in, not read from `BENCH_VM`:

```python
"""#240: count time against page time, through the library's own fetch_sync.

Usage (one engine at a time; the container runs alone on the VM):
    python bench.py load ENGINE ROWS
    python bench.py run ENGINE ROWS cold|warm [REPEAT]

ENGINE: sqlite | postgresql | mysql | mssql | opensearch. Every statement or call the library sends is timed on the
client, from send to answer. On OpenSearch the exact count is inside the search (track_total_hits: true), so the same
search body is sent again with track_total_hits false: the difference is the count's cost.
"""

import json
import os
import statistics
import subprocess
import sys
import time
from typing import Any

from opensearchpy import OpenSearch
from opensearchpy.helpers import streaming_bulk
from sqlalchemy import Column as SQLColumn, Date, Integer, MetaData, String, Table, create_engine, event, text

from datatables_backend import Column, parse_request
from datatables_backend.opensearch import IndexColumn, SearchTable
from datatables_backend.sqlalchemy import SQLTable

VM = os.environ.get('BENCH_VM', '')  # the Podman machine the servers run in
URLS = {
    'sqlite': 'sqlite:////tmp/dtb240/bench.sqlite',
    'postgresql': 'postgresql+psycopg://postgres:dtb-test-only@localhost:5432/dtb',
    'mysql': 'mysql+pymysql://root:dtb-test-only@127.0.0.1:3306/dtb',
    'mssql': 'mssql+pymssql://sa:Dtb-test-only-1@localhost:1433/dtb',
}
CONTAINERS = {'postgresql': 'dtb240-pg', 'mysql': 'dtb240-mysql', 'mssql': 'dtb240-mssql', 'opensearch': 'dtb240-os'}
OS_URL = 'http://localhost:9200'
NAMES = ('id', 'name', 'city', 'amount', 'created')
# What a DataTables page sends: the default order (first column ascending), or one click on an unindexed column; the
# search box with a term in about 11% of the rows ('city1': city1, city10-19, city100-199 of 1000) or in almost none
CASES: dict[str, dict[str, Any]] = {
    'unfiltered': {'order': [{'column': 0, 'dir': 'asc'}], 'search': {'value': '', 'regex': False}},
    'unfiltered_sorted': {'order': [{'column': 1, 'dir': 'asc'}], 'search': {'value': '', 'regex': False}},
    'filtered_common': {'order': [{'column': 0, 'dir': 'asc'}], 'search': {'value': 'city1', 'regex': False}},
    'filtered_rare': {'order': [{'column': 0, 'dir': 'asc'}], 'search': {'value': '9876543', 'regex': False}},
}


def request(case: str):
    columns = [
        {'data': n, 'name': '', 'searchable': True, 'orderable': True, 'search': {'value': '', 'regex': False}}
        for n in NAMES
    ]
    return parse_request({'draw': 1, 'start': 0, 'length': 10, 'columns': columns, **CASES[case]})


def sql_table(rows: int) -> Table:
    return Table(
        f'dtb_bench_{rows}',
        MetaData(),
        SQLColumn('id', Integer, primary_key=True, autoincrement=False),
        SQLColumn('name', String(40)),
        SQLColumn('city', String(40)),
        SQLColumn('amount', Integer),
        SQLColumn('created', Date),
    )


# n -> id n, name 'item n', city 'city' + (n*7919 % 1000), amount n*31 % 100000, created 2000-01-01 + n % 9000 days
DIGITS = ' CROSS JOIN '.join(f'dtb_bench_digits d{i}' for i in range(6))
MILLION = ' + '.join(f'{10**i} * d{i}.d' for i in range(6))
GENERATE = {
    'sqlite': (
        'INSERT INTO {t} WITH RECURSIVE s(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM s WHERE n < {rows}) '
        "SELECT n, 'item ' || n, 'city' || ((n * 7919) % 1000), (n * 31) % 100000, date('2000-01-01', '+' || (n % 9000)"
        " || ' days') FROM s"
    ),
    'postgresql': (
        "INSERT INTO {t} SELECT n, 'item ' || n, 'city' || ((n::bigint * 7919) % 1000), (n::bigint * 31) % 100000, "
        "date '2000-01-01' + (n % 9000) FROM generate_series(1, {rows}) n"
    ),
    'mysql': (
        "INSERT INTO {t} SELECT n, CONCAT('item ', n), CONCAT('city', (n * 7919) % 1000), (n * 31) % 100000, "
        "DATE_ADD('2000-01-01', INTERVAL n % 9000 DAY) FROM (SELECT {start} + "
        + MILLION
        + ' AS n FROM '
        + DIGITS
        + ') s WHERE n <= {rows}'
    ),
    'mssql': (
        "INSERT INTO {t} WITH (TABLOCK) SELECT n, CONCAT('item ', n), CONCAT('city', (n * 7919) % 1000), "
        "(n * 31) % 100000, DATEADD(day, n % 9000, CAST('2000-01-01' AS date)) FROM (SELECT CAST({start} AS bigint) + "
        + MILLION
        + ' AS n FROM '
        + DIGITS
        + ') s WHERE n <= {rows}'
    ),
}


def load_sql(engine_name: str, rows: int) -> None:
    engine = create_engine(URLS[engine_name])
    table = sql_table(rows)
    with engine.begin() as conn:
        table.drop(conn, checkfirst=True)
        table.create(conn)
        if engine_name in ('mysql', 'mssql'):
            conn.execute(text('DROP TABLE IF EXISTS dtb_bench_digits'))
            conn.execute(text('CREATE TABLE dtb_bench_digits (d INT PRIMARY KEY)'))
            conn.execute(text('INSERT INTO dtb_bench_digits VALUES (0),(1),(2),(3),(4),(5),(6),(7),(8),(9)'))
    starts = range(1, rows + 1, 1_000_000) if engine_name in ('mysql', 'mssql') else [1]
    for start in starts:
        with engine.begin() as conn:
            conn.execute(text(GENERATE[engine_name].format(t=table.name, rows=rows, start=start)))
        print(f'loaded from {start}', file=sys.stderr, flush=True)
    analyze = {
        'sqlite': f'ANALYZE {table.name}',
        'postgresql': f'VACUUM ANALYZE {table.name}',
        'mysql': f'ANALYZE TABLE {table.name}',
        'mssql': f'UPDATE STATISTICS {table.name}',
    }[engine_name]
    with engine.connect().execution_options(isolation_level='AUTOCOMMIT') as conn:
        conn.execute(text(analyze))
        print(conn.execute(text(f'SELECT count(*) FROM {table.name}')).scalar_one(), file=sys.stderr)


def os_index(rows: int) -> str:
    return f'dtb-bench-{rows}'


def load_opensearch(rows: int) -> None:
    client = OpenSearch(hosts=[OS_URL], timeout=600)
    index = os_index(rows)
    client.indices.delete(index=index, ignore_unavailable=True)
    text_keyword = {'type': 'text', 'fields': {'keyword': {'type': 'keyword', 'ignore_above': 256}}}
    client.indices.create(
        index=index,
        body={
            'settings': {'number_of_shards': 1, 'number_of_replicas': 0, 'refresh_interval': '-1'},
            'mappings': {
                'properties': {
                    'id': {'type': 'integer'},
                    'name': text_keyword,
                    'city': text_keyword,
                    'amount': {'type': 'integer'},
                    'created': {'type': 'date'},
                }
            },
        },
    )

    def docs():
        for n in range(1, rows + 1):
            day = n % 9000
            yield {
                '_index': index,
                '_id': str(n),
                '_source': {
                    'id': n,
                    'name': f'item {n}',
                    'city': f'city{(n * 7919) % 1000}',
                    'amount': (n * 31) % 100000,
                    'created': time.strftime('%Y-%m-%d', time.gmtime(946684800 + day * 86400)),
                },
            }

    done = 0
    for ok, _ in streaming_bulk(client, docs(), chunk_size=5000, max_retries=3):
        done += ok
        if done % 1_000_000 == 0:
            print(f'indexed {done}', file=sys.stderr, flush=True)
    client.indices.put_settings(index=index, body={'index': {'refresh_interval': '1s'}})
    client.indices.refresh(index=index)
    print(client.count(index=index)['count'], file=sys.stderr)


class Timed:
    """The client the table is handed: every search and count is timed and its body kept."""

    def __init__(self, client: OpenSearch) -> None:
        self.client = client
        self.calls: list[tuple[str, float, dict[str, Any]]] = []

    def search(self, *, index: str, body: dict[str, Any]) -> Any:
        start = time.perf_counter()
        answer = self.client.search(index=index, body=body)
        self.calls.append(('search', (time.perf_counter() - start) * 1000, body))
        return answer

    def count(self, *, index: str, body: dict[str, Any]) -> Any:
        start = time.perf_counter()
        answer = self.client.count(index=index, body=body)
        self.calls.append(('count', (time.perf_counter() - start) * 1000, body))
        return answer


def once_opensearch(rows: int, case: str) -> dict[str, Any]:
    table = SearchTable(
        os_index(rows),
        [
            IndexColumn('id', type='number', number='integer'),
            IndexColumn('name', text='text+keyword'),
            IndexColumn('city', text='text+keyword'),
            IndexColumn('amount', type='number', number='integer'),
            IndexColumn('created', type='date'),
        ],
        unique_key='id',
    )
    timed = Timed(OpenSearch(hosts=[OS_URL], timeout=600))
    response = table.fetch_sync(request(case), timed)
    out: dict[str, Any] = {'calls': [(kind, round(ms, 2)) for kind, ms, _ in timed.calls]}
    search = next(body for kind, _, body in timed.calls if kind == 'search')
    start = time.perf_counter()
    timed.client.search(index=os_index(rows), body={**search, 'track_total_hits': False})
    out['search_without_count_ms'] = round((time.perf_counter() - start) * 1000, 2)
    out['search_ms'] = round(sum(ms for kind, ms, _ in timed.calls if kind == 'search'), 2)
    out['count_calls_ms'] = round(sum(ms for kind, ms, _ in timed.calls if kind == 'count'), 2)
    out.update(recordsTotal=response.recordsTotal, recordsFiltered=response.recordsFiltered)
    return out


def once_sql(engine_name: str, rows: int, case: str) -> dict[str, Any]:
    engine = create_engine(URLS[engine_name])
    times: list[tuple[str, float]] = []

    @event.listens_for(engine, 'before_cursor_execute')
    def before(conn, cursor, statement, parameters, context, executemany):  # noqa: ARG001
        context._dtb_start = time.perf_counter()

    @event.listens_for(engine, 'after_cursor_execute')
    def after(conn, cursor, statement, parameters, context, executemany):  # noqa: ARG001
        times.append((statement, (time.perf_counter() - context._dtb_start) * 1000))

    table = SQLTable(sql_table(rows), [Column(n) for n in NAMES])
    with engine.connect() as conn:
        conn.exec_driver_sql('SELECT 1')  # the connection is open before the clock runs
        times.clear()
        response = table.fetch_sync(request(case), conn)
    engine.dispose()
    # fetch_sync runs the total, then the filtered count, then the page (sqlalchemy.py)
    assert len(times) == 3, times
    out = {
        'total_ms': round(times[0][1], 2),
        'filtered_ms': round(times[1][1], 2),
        'page_ms': round(times[2][1], 2),
        'recordsTotal': response.recordsTotal,
        'recordsFiltered': response.recordsFiltered,
    }
    if case == 'filtered_common' and rows == 1_000_000:
        out['statements'] = [s for s, _ in times]
    return out


def once(engine_name: str, rows: int, case: str) -> dict[str, Any]:
    if engine_name == 'opensearch':
        return once_opensearch(rows, case)
    return once_sql(engine_name, rows, case)


def sh(*args: str) -> None:
    subprocess.run(args, check=True, capture_output=True)


def ready(engine_name: str) -> None:
    for _ in range(900):
        try:
            if engine_name == 'opensearch':
                OpenSearch(hosts=[OS_URL]).cluster.health(wait_for_status='yellow')
            else:
                with create_engine(URLS[engine_name]).connect() as conn:
                    conn.exec_driver_sql('SELECT 1')
            return
        except Exception:  # noqa: BLE001
            time.sleep(1)
    raise RuntimeError('not ready')


def cold_start(engine_name: str) -> None:
    """A restarted server with the VM's page cache dropped. SQLite's file stays in macOS's cache (no sudo here)."""
    if engine_name == 'sqlite':
        return
    sh('podman', '--connection', VM, 'stop', CONTAINERS[engine_name])
    sh('podman', 'machine', 'ssh', VM, "sudo sh -c 'sync; echo 3 > /proc/sys/vm/drop_caches'")
    sh('podman', '--connection', VM, 'start', CONTAINERS[engine_name])
    ready(engine_name)


def main() -> None:
    command, engine_name, rows = sys.argv[1], sys.argv[2], int(sys.argv[3])
    if command == 'load':
        if engine_name == 'opensearch':
            load_opensearch(rows)
        else:
            load_sql(engine_name, rows)
        return
    mode = sys.argv[4]
    repeat = int(sys.argv[5]) if len(sys.argv) > 5 else 5
    for case in CASES:
        if mode == 'cold':
            cold_start(engine_name)
            results = [once(engine_name, rows, case)]
        else:
            once(engine_name, rows, case)  # the first run warms; it is not kept
            results = [once(engine_name, rows, case) for _ in range(repeat)]
        keys = [k for k, v in results[0].items() if k.endswith('_ms')]
        summary = {k: round(statistics.median(r[k] for r in results), 2) for k in keys}
        extra = {k: v for k, v in results[0].items() if not k.endswith('_ms')}
        print(
            json.dumps({'engine': engine_name, 'rows': rows, 'case': case, 'mode': mode, **summary, **extra}),
            flush=True,
        )


if __name__ == '__main__':
    main()
```
