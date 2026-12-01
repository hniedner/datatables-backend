# 021: The cost of the option lists

This is the record of issue #341: what SearchPanes' option lists (PRD-R8) cost on a large table, and why the library
offers a cache for them (PRD-C19). Nothing here is a requirement. Every number is MEASURED on 2026-11-30 unless it says
otherwise.

The finding: a list that fits under `max_options` reads every row of its column, or every entry of the column's index,
on each request that asks for lists, and SearchPanes asks on every draw while its default mode shows the first answer's
lists only (decision 020). On SQL the lists of an unfiltered draw took 3 to 70 times the rest of it. An index made the
list of a column that fits at most six times cheaper and never cheap: about 35 to 100 ms per million rows per listed
column with an index. On OpenSearch the list search took 10 to 41 times the page, unless the shard request cache
answered it. So the issue's "document only" outcome does not hold. Decided with the advisor (last section): an opt-in
in-process `OptionsCache`.

## How it was run

- **Where.** SQLite 3.53.1 on an arm64 workstation's bare metal. PostgreSQL 18, MySQL 8.4 and OpenSearch 3.10.0 in
  containers on an arm64 Linux VM with 4 vCPUs and 8 GiB of memory, one server at a time, with decision 019's images
  and settings (PostgreSQL `shared_buffers=2GB`, `effective_cache_size=6GB`, `work_mem=32MB`; MySQL
  `innodb_buffer_pool_size=4G`; OpenSearch a 4 GB heap, one shard, no replica). SQLAlchemy 2.1.9 with psycopg 3.3.9 and
  PyMySQL 1.2.4, opensearch-py 3.2.0, the library at `bc04f72`.
- **The table** is decision 019's: row `n` holds `id` n (the primary key), `name` `'item n'`, `city` one of 1,000
  names, `amount` `n*31 % 100000` and a date; on OpenSearch the strings are `text` with a `keyword` sub-field. 1
  million and 10 million rows. On SQL each size ran with no index but the key, then with an index on `city` and one on
  `amount`, each after the engine's `ANALYZE`.
- **The request** is an unfiltered page of 10 in key order with `searchPanes_options`, listing `city` (1,000 values:
  a whole list under the default `max_options` of 1,000) and `amount` (100,000 values: over the cap, so read and then
  dropped). Nothing filters, so the draw without lists is one count (PRD-C8) and the page; on OpenSearch one search.
- **What is timed.** Each request goes through `parse_request` and `fetch_sync` with no cache. On SQL a statement's
  time runs from its send to the next statement's send, or to `fetch_sync`'s return for the last, so it includes
  fetching its rows: SQLite's execute returns at the first row, and a grouped count streamed from an index does its
  work while its rows are fetched (timing the execute alone gave 0.06 ms for it). On OpenSearch each call is timed on
  the client. Warm: one run reported apart, then the median of five. No cold run.
- **OpenSearch's shard request cache** keeps the answer of a search of `size` 0, which the list search is, until the
  index next refreshes with a change. Each size ran with it on (the default) and then with
  `index.requests.cache.enable: false`, which is what an index written to between draws gets. INFERRED: an index that
  takes writes refreshes every second by default, so most of its draws miss that cache.
- **Not measured: SQL Server** (its image does not start on this VM, decision 019). Tried again on 2026-12-01 for
  #354, with CI's image by digest under the VM's x86-64 emulation: the same segmentation fault at start.
- The harness is listed at the end.

## The result, warm

On SQL, in milliseconds: the draw without lists (one count and the page), each listed column's grouped count and empty
count, and all lists together.

| Engine | Rows | Index | Count+page | `city` group | `city` empty | `amount` group | `amount` empty | Lists | Lists/draw |
|---|---|---|---|---|---|---|---|---|---|
| PostgreSQL | 1 million | none | 10.9 | 32.5 | 12.3 | 73.7 | 13.0 | 131 | 12 |
| PostgreSQL | 1 million | yes | 10.2 | 32.7 | 0.6 | 1.3 | 1.9 | 36.5 | 3.6 |
| PostgreSQL | 10 million | none | 77.6 | 347 | 110 | 368 | 99.0 | 922 | 12 |
| PostgreSQL | 10 million | yes | 76.7 | 345 | 0.7 | 4.5 | 2.2 | 352 | 4.6 |
| MySQL | 1 million | none | 10.2 | 192 | 66.5 | 141 | 51.5 | 451 | 44 |
| MySQL | 1 million | yes | 35.1 | 97.0 | 0.6 | 2.0 | 2.0 | 102 | 2.9 |
| MySQL | 10 million | none | 65.3 | 1,939 | 659 | 1,352 | 498 | 4,433 | 68 |
| MySQL | 10 million | yes | 350 | 988 | 0.8 | 7.1 | 2.1 | 998 | 2.9 |
| SQLite | 1 million | none | 5.6 | 215 | 32.1 | 70.2 | 20.2 | 339 | 61 |
| SQLite | 1 million | yes | 1.9 | 43.7 | 0.2 | 0.6 | 1.6 | 46.1 | 25 |
| SQLite | 10 million | none | 55.5 | 2,577 | 325 | 757 | 199 | 3,855 | 69 |
| SQLite | 10 million | yes | 15.3 | 427 | 0.2 | 2.3 | 1.7 | 431 | 28 |

On OpenSearch, in milliseconds: the page's search, and the one search of both lists, warm and on its first run.

| Rows | Shard request cache | Page search | List search, warm | List search, first run |
|---|---|---|---|---|
| 1 million | on | 5.2 | 6.8 | 129 |
| 1 million | off | 4.8 | 46.9 | 49.3 |
| 10 million | on | 4.8 | 4.2 | 284 |
| 10 million | off | 4.3 | 176 | 208 |

What it shows:

1. **A list that fits reads the whole column.** Its grouped count must count every row to give each value's `total`,
   and grows with the table on every engine. On PostgreSQL the index did not change it (33 ms at 1 million, 345 ms at
   10 million, either way; INFERRED, no plan was read: a parallel scan and hash aggregate is as fast as walking the
   index). On MySQL and SQLite the index made it two to six times cheaper.
2. **A column over the cap is cheap only with an index.** The grouped count asks for `max_options` + 1 groups; read
   in index order it stops there (1 to 7 ms), while without an index it groups every row first (70 ms to 1.4 s).
3. **The empty count is cheap with an index** (a lookup of NULL and `''`), and a full scan without one.
4. **Against the draw**, the lists cost 3 to 70 times the rest of an unfiltered draw on SQL (the last column). The
   lowest ratios are where the draw's own count is slow: MySQL's count took 350 ms at 10 million with the two extra
   indexes against 65 ms without (INFERRED, no plan was read: it counted through another index).
5. **OpenSearch is cheap only while its request cache answers.** Without it the list search took 10 (1 million) and
   41 (10 million) times the page's search. With it a repeated list search took about as long as the page, until the
   next refresh that changes the index.

## Decisions (with the advisor, 2026-11-30)

**1. A cache, opt-in.** The lists depend only on the base filter and the scope, never on the request's search, so a
list read once is right for every draw until the data changes. A TTL cache answers every draw without depending on how
the client numbers its draws. Off unless given, as `total_cache` is, since a cached list can be stale.

**2. Rejected: lists on the first draw only.** `draw` is the client's number, so it bounds no cost (a client can send
`draw` 1 every time), a client other than DataTables need not number from 1, DataTables 3's first number is not RUN
(decision 020), and a later `rebuildPane()` shows later lists.

**3. Rejected: a cost sentence alone.** Points 4 and 5: no engine made the lists cheap with an index.

**4. The in-process class only, no store protocol.** A cached list holds stored values, and nobody has asked to keep
them in an external store; `TotalStore` exists because an issue asked for it. Accepting a protocol later widens the
accepted type and breaks no caller.

**5. The key** is the digest of what the list is read from: on SQL the database's URL and the list's two statements
with their bound values (source, base filter, scope, the column's expression and `max_options`), on OpenSearch the
index, the base filter, the scope and the column's aggregation. Two scopes, base filters or columns never share a list,
by the rule PRD-C15 sets for totals. A list holds data, not a count, so a shared key would show one scope's values to
another.

**6. A column over the cap is cached as such**, so its grouped count runs once per TTL, and its WARNING is logged once
per TTL rather than on every draw.

**7. The bound counts listed values, not lists.** A list is up to `max_options` entries, so a count of lists would
bound nothing. MEASURED with `tracemalloc`: a cached entry (its text and its total) takes 121 bytes at 8 characters,
152 at 40 and 367 at 255. INFERRED from those, leaving out the keys and each list's own overhead: the default of
100,000 values is about 15 MB for values of 40 characters and 37 MB at 255. It holds, for example, 400 scopes with five
columns of 50 values each. The oldest list is dropped first (decision 008's rule), until the values held are within the
bound; a list with no entry counts one, and a list of more values than the bound is not kept, so it drops nothing.

**8. Not for #342.** A cascaded list's `count` depends on the request's filters and must never be kept under this key
(note on #342).

## The harness

`bench.py`, run as `python bench.py load ENGINE ROWS`, then on SQL `python bench.py index ENGINE ROWS on|off`, then
`python bench.py run ENGINE ROWS LABEL`, one server at a time. OpenSearch's request cache was switched off between runs
with `PUT /dtb-bench-ROWS/_settings {"index.requests.cache.enable": false}`.

```python
"""#341: the cost of SearchPanes' option lists, through the library's own fetch_sync, on decision 019's tables.

Usage (one engine at a time; the container runs alone on the VM):
    python bench.py load ENGINE ROWS            # decision 019's table, no index but the key
    python bench.py index ENGINE ROWS on|off    # SQL: an index on city and on amount, or none
    python bench.py run ENGINE ROWS LABEL [REPEAT]

ENGINE: sqlite | postgresql | mysql | opensearch. A request with `searchPanes_options` lists two columns: `city`
(1,000 distinct values, a whole list under the default max_options of 1,000) and `amount` (100,000 distinct values,
over the cap: read, then dropped). Every statement or call the library sends is timed on the client, from send to
answer. On SQL each list is two statements (a grouped count, a count of the empty rows); on OpenSearch the lists are
one search of aggregations. The request filters nothing, so the page and the one count of PRD-C8 are timed alongside
as the draw's cost without lists.
"""

import json
import statistics
import sys
import time
from typing import Any

from opensearchpy import OpenSearch
from opensearchpy.helpers import streaming_bulk
from sqlalchemy import Column as SQLColumn, Date, Integer, MetaData, String, Table, create_engine, event, text

from datatables_backend import Column, parse_request
from datatables_backend.opensearch import IndexColumn, SearchTable
from datatables_backend.sqlalchemy import SQLTable

URLS = {
    'sqlite': 'sqlite:////tmp/dtb341/bench.sqlite',
    'postgresql': 'postgresql+psycopg://postgres:dtb-test-only@localhost:5432/dtb',
    'mysql': 'mysql+pymysql://root:dtb-test-only@127.0.0.1:3306/dtb',
}
OS_URL = 'http://localhost:9200'
NAMES = ('id', 'name', 'city', 'amount', 'created')
LISTED = ('city', 'amount')


def request() -> Any:
    columns = [
        {'data': n, 'name': '', 'searchable': True, 'orderable': True, 'search': {'value': '', 'regex': False}}
        for n in NAMES
    ]
    return parse_request(
        {
            'draw': 1,
            'start': 0,
            'length': 10,
            'columns': columns,
            'order': [{'column': 0, 'dir': 'asc'}],
            'search': {'value': '', 'regex': False},
            'searchPanes_options': {'cascade': False, 'viewCount': True, 'viewTotal': False},
        }
    )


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
}
ANALYZE = {'sqlite': 'ANALYZE {t}', 'postgresql': 'VACUUM ANALYZE {t}', 'mysql': 'ANALYZE TABLE {t}'}


def load_sql(engine_name: str, rows: int) -> None:
    engine = create_engine(URLS[engine_name])
    table = sql_table(rows)
    with engine.begin() as conn:
        table.drop(conn, checkfirst=True)
        table.create(conn)
        if engine_name == 'mysql':
            conn.execute(text('DROP TABLE IF EXISTS dtb_bench_digits'))
            conn.execute(text('CREATE TABLE dtb_bench_digits (d INT PRIMARY KEY)'))
            conn.execute(text('INSERT INTO dtb_bench_digits VALUES (0),(1),(2),(3),(4),(5),(6),(7),(8),(9)'))
    starts = range(1, rows + 1, 1_000_000) if engine_name == 'mysql' else [1]
    for start in starts:
        with engine.begin() as conn:
            conn.execute(text(GENERATE[engine_name].format(t=table.name, rows=rows, start=start)))
        print(f'loaded from {start}', file=sys.stderr, flush=True)
    analyze(engine_name, rows)


def analyze(engine_name: str, rows: int) -> None:
    name = sql_table(rows).name
    with create_engine(URLS[engine_name]).connect().execution_options(isolation_level='AUTOCOMMIT') as conn:
        conn.execute(text(ANALYZE[engine_name].format(t=name)))
        print(conn.execute(text(f'SELECT count(*) FROM {name}')).scalar_one(), file=sys.stderr)


def index_sql(engine_name: str, rows: int, on: bool) -> None:
    name = sql_table(rows).name
    with create_engine(URLS[engine_name]).begin() as conn:
        for column in LISTED:
            index = f'{name}_{column}'
            if engine_name == 'mysql':
                exists = conn.execute(
                    text(
                        'SELECT count(*) FROM information_schema.statistics '
                        'WHERE table_schema = DATABASE() AND table_name = :t AND index_name = :i'
                    ),
                    {'t': name, 'i': index},
                ).scalar_one()
                if exists:
                    conn.execute(text(f'DROP INDEX {index} ON {name}'))
            else:
                conn.execute(text(f'DROP INDEX IF EXISTS {index}'))
            if on:
                conn.execute(text(f'CREATE INDEX {index} ON {name} ({column})'))
    analyze(engine_name, rows)


def once_sql(engine_name: str, rows: int) -> dict[str, Any]:
    engine = create_engine(URLS[engine_name])
    # A statement's time runs from its send to the next statement's send (or fetch_sync's return), so it includes
    # fetching its rows: SQLite's execute returns at the first row, and a grouped count streamed from an index does its
    # work while the rows are fetched. fetch_sync reads each result whole before it sends the next statement.
    starts: list[tuple[str, float]] = []

    @event.listens_for(engine, 'before_cursor_execute')
    def before(conn, cursor, statement, parameters, context, executemany):  # noqa: ARG001
        starts.append((statement, time.perf_counter()))

    table = SQLTable(sql_table(rows), [Column(n, options=n in LISTED) for n in NAMES])
    with engine.connect() as conn:
        conn.exec_driver_sql('SELECT 1')
        starts.clear()
        response = table.fetch_sync(request(), conn)
        end = time.perf_counter()
    engine.dispose()
    ends = [t for _, t in starts[1:]] + [end]
    times = [(s, (e - t) * 1000) for (s, t), e in zip(starts, ends, strict=True)]
    # One count (PRD-C8, nothing filters), the page, then per listed column its grouped count and its empty count
    assert len(times) == 2 + 2 * len(LISTED), [s for s, _ in times]
    out: dict[str, Any] = {'count_ms': times[0][1], 'page_ms': times[1][1]}
    for i, column in enumerate(LISTED):
        grouped, empty = times[2 + 2 * i], times[3 + 2 * i]
        assert 'GROUP BY' in grouped[0], grouped[0]
        out[f'{column}_grouped_ms'] = grouped[1]
        out[f'{column}_empty_ms'] = empty[1]
    out['lists_ms'] = sum(v for k, v in out.items() if k.startswith(LISTED))
    options = response.searchPanes.options if response.searchPanes else {}
    out['listed'] = {k: len(v) for k, v in options.items()}
    if rows == 1_000_000:
        out['statements'] = [s for s, _ in times[2:]]
    return out


def load_opensearch(rows: int) -> None:
    """Decision 019's index: one shard, no replica, the strings `text` with a `keyword` sub-field."""
    client = OpenSearch(hosts=[OS_URL], timeout=600)
    index = f'dtb-bench-{rows}'
    client.indices.delete(index=index, ignore_unavailable=True)
    text_keyword = {'type': 'text', 'fields': {'keyword': {'type': 'keyword', 'ignore_above': 256}}}
    properties = {'id': {'type': 'integer'}, 'name': text_keyword, 'city': text_keyword}
    properties |= {'amount': {'type': 'integer'}, 'created': {'type': 'date'}}
    settings = {'number_of_shards': 1, 'number_of_replicas': 0, 'refresh_interval': '-1'}
    client.indices.create(index=index, body={'settings': settings, 'mappings': {'properties': properties}})

    def docs():
        for n in range(1, rows + 1):
            source = {'id': n, 'name': f'item {n}', 'city': f'city{(n * 7919) % 1000}', 'amount': (n * 31) % 100000}
            source['created'] = time.strftime('%Y-%m-%d', time.gmtime(946684800 + (n % 9000) * 86400))
            yield {'_index': index, '_id': str(n), '_source': source}

    for _ in streaming_bulk(client, docs(), chunk_size=5000, max_retries=3):
        pass
    client.indices.put_settings(index=index, body={'index': {'refresh_interval': '1s'}})
    client.indices.refresh(index=index)
    print(client.count(index=index)['count'], file=sys.stderr)


class Timed:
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


def once_opensearch(rows: int) -> dict[str, Any]:
    table = SearchTable(
        f'dtb-bench-{rows}',
        [
            IndexColumn('id', type='number', number='integer'),
            IndexColumn('name', text='text+keyword'),
            IndexColumn('city', text='text+keyword', options=True),
            IndexColumn('amount', type='number', number='integer', options=True),
            IndexColumn('created', type='date'),
        ],
        unique_key='id',
    )
    timed = Timed(OpenSearch(hosts=[OS_URL], timeout=600))
    response = table.fetch_sync(request(), timed)
    searches = [(ms, body) for kind, ms, body in timed.calls if kind == 'search']
    lists = [ms for ms, body in searches if 'aggs' in body]
    assert len(lists) == 1, [list(body) for _, body in searches]
    out: dict[str, Any] = {
        'page_ms': sum(ms for ms, body in searches if 'aggs' not in body),
        'lists_ms': lists[0],
        'calls': [kind for kind, _, _ in timed.calls],
    }
    options = response.searchPanes.options if response.searchPanes else {}
    out['listed'] = {k: len(v) for k, v in options.items()}
    return out


def once(engine_name: str, rows: int) -> dict[str, Any]:
    return once_opensearch(rows) if engine_name == 'opensearch' else once_sql(engine_name, rows)


def main() -> None:
    command, engine_name, rows = sys.argv[1], sys.argv[2], int(sys.argv[3])
    if command == 'load':
        load_opensearch(rows) if engine_name == 'opensearch' else load_sql(engine_name, rows)
        return
    if command == 'index':
        index_sql(engine_name, rows, sys.argv[4] == 'on')
        return
    label = sys.argv[4]
    repeat = int(sys.argv[5]) if len(sys.argv) > 5 else 5
    first = once(engine_name, rows)  # the first run warms; it is reported apart, not in the median
    results = [once(engine_name, rows) for _ in range(repeat)]
    keys = [k for k in results[0] if k.endswith('_ms')]
    summary = {k: round(statistics.median(r[k] for r in results), 2) for k in keys}
    extra = {k: v for k, v in results[0].items() if not k.endswith('_ms')}
    print(
        json.dumps(
            {
                'engine': engine_name,
                'rows': rows,
                'label': label,
                'first_lists_ms': round(first['lists_ms'], 2),
                **summary,
                **extra,
            }
        ),
        flush=True,
    )


if __name__ == '__main__':
    main()
```
