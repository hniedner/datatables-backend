# 022: SearchPanes' cascade and view-total counts

This is the record of issue #342, step (e) of #320: what an option's `count` means when SearchPanes asks for
`cascadePanes` or `viewTotal`, which #339 and #340 refused. Nothing here is a requirement. Every line marked [RUN] was
run on 2026-11-30; [READ] is from the source named.

The finding: `count` is the rows that hold the value under the whole request (the base filter, the scope and every
filter), except that in the list of the pane `searchPanesLast` names that pane's own selection is left out. Answered
so, SearchPanes shows on both majors exactly what it shows when it counts the rows itself, at every step of six
scenarios in each mode. SpryMedia's own server library counts differently (below). Agreed with the advisor on
2026-11-30; it is PRD-R8's `count` clause and PRD-F47's `searchPanesLast` clause.

## What SearchPanes does with the counts

[READ, `js/dataTables.searchPanes.js` of datatables.net-searchpanes 3.0.1]

- With `cascadePanes` or `viewTotal` SearchPanes builds `SearchPanesST` (:3222-3234, :3633-3634), which, on every answer
  that carries `searchPanes.options`, repopulates every pane from it (`_setXHR` :2514-2533, `_serverTotals`
  :3277-3301). So these modes need the lists, and fresh counts, on every draw, where the default mode shows the first
  answer's lists only (decision 020).
- A pane reads `count` as the rows shown and `total` as the rows in all (`_serverPopulate` :1778-1791). Cascade hides
  an option whose `count` is 0 (`_shouldAddRow` :2186) but adds back an option still selected (:1840-1851);
  view-total shows `count (total)` once any of a pane's counts differs from its total (:3289-3297), else `total`.
- Counting itself (a client-side table), SearchPanes counts `shown` over the rows the whole table's search leaves
  (`rows({search: 'applied'})`, :2020-2030): the global search counts as well as the panes.
- A request carries `searchPanesLast` while any pane holds a selection: the `data` of the pane of the last entry of
  SearchPanes' selection list (:2340, :2999-3004).

## What SpryMedia's server library does

[READ, Editor-PHP at cf8158a, `Editor/SearchPaneOptions.php`, `exec()`]

- `total` is the rows per value under the pane's own `where` only; it is read only with `viewTotal`, and without it
  `total` is sent equal to `count`.
- `count` (with `viewCount` or `cascade`) is the rows per value under the SearchPanes selections only: the global,
  column and SearchBuilder searches are not applied. The pane `searchPanesLast` names leaves out its own selection.
- An empty option is selected by `searchPanes_null` being `'true'`, which decision 020 found is also true for a JSON
  `0` or `false`.

So the library takes Editor's rule for `searchPanesLast` and applies the whole request, as the client does. PRD
section 5 states the difference.

## How it was run

- 2026-11-30, in jsdom 31.0.1 on node v26.13.1, with datatables.net 3.1.6, datatables.net-select 4.1.1 and
  datatables.net-searchpanes 3.0.1, and with datatables.net 2.3.8, datatables.net-select 3.1.3,
  datatables.net-searchpanes 2.3.5 and jQuery 3.7.1, packed and installed as decision 020 says.
- `run342.cjs` (at the end) builds a table of 7 rows and four columns, `status`, `owner`, `color` and `tag` (three
  rows of `tag` are `''`), with `searchPanes.show: true` on every column, in each mode: `cascadePanes`, `viewTotal`,
  and both. It runs each scenario twice: client-side (SearchPanes counts the rows itself, the reference) and
  server-side, answered by a fake server over the same rows with `count` as above and `total` the rows per value of
  the whole table. It clicks pane rows with real mouse events (Ctrl to toggle), sets searches through the API, waits
  700 ms after each step, and compares every pane's shown rows (label, pill, selection) and `recordsDisplay` after
  every step.
- Scenarios: S1 select `Status` open, `Owner` ann, Ctrl+`Status` closed, global search `red`, `Color` red, clear the
  search; S2 select `Status` open, `Owner` ann, then clear `Owner`'s only selection; S3 select in three panes, then
  deselect the first pane's value; S4 the empty option in a cascaded pane; S5 a column search (`blu` on `color`), then
  two selections, then clear the search; S6 two selections, then destroy and rebuild the table with `stateSave`.
- A first run on DataTables 3 alone compared three other meanings of `count`; each differed from the client
  [RUN]: the whole request with each pane's own selection kept (the selected pane shrinks to its selection, so a
  second value cannot be added with Ctrl); the selections only, Editor's (the counts ignore a global search); and the
  whole request with every pane leaving out its own selection (in cascade, panes other than the last keep options the
  client hides).

## Results

[RUN, both majors] All 18 comparisons (6 scenarios, 3 modes) match, with no error. In S1 the Ctrl click on `closed`
finds no row in cascade on both sides, as cascade hides it once `Owner` ann is selected; view-total makes the click.

What the requests carried [RUN]:

- After the last pane's only selection is cleared (S2), `searchPanesLast` names another pane that still holds a
  selection.
- After the first pane's value is deselected (S3), it still names the pane clicked last.
- After a rebuild with saved state (S6), the request carries the restored selections and `searchPanesLast`. A request
  with selections and no `searchPanesLast` was not seen; the rule then leaves nothing out.

## What follows for the build

- Counts are read only when the request sets `cascade` or `viewTotal`, and only when something filters; otherwise
  `count` equals `total`, as the client shows `total` alone then.
- Counts depend on the request, so they are never cached.
- On OpenSearch the counts are one more search of `size` 0 after the lists' (not aggregations on the page's search,
  so an answer refused after the counts, `page_out_of_range`, reads none, and the page's search stays as it was). The
  last pane's selection is held once: the query is the request without it, the last pane's aggregations sit at the
  top, and one `filter` aggregation of that selection wraps the others, so a selection of up to 256 values is not
  copied per column into PRD-C17's clause count. A list from the options cache (PRD-C19) can be older: the counts are
  attached to its entries, a value it lacks is not counted, and a `count` can exceed its `total`. A keyword's terms are
  exact (or both normalised alike), so a count always finds its entry.
- On SQL the list is read with its counts (next section).

## On SQL: the count and the list are grouped by the database together

The first build read the counts in statements of their own, grouped under the request, and attached them to the
list's entries by the value's text. CI's MySQL, MariaDB and SQL Server legs failed [RUN, PR #347]: under a collation
that ignores case, `GROUP BY` names a group by any one of its spellings, and the list (over every row) and the counts
(over the filtered rows) named `red` and `RED`'s group differently, so the count was not found and read 0. A collation
that ignores accents or trailing spaces does the same. Matching in Python cannot follow every collation, so the
database compares.

Two forms were measured [MEASURED 2026-11-30, SQLite 3.53.1 on an arm64 workstation, decision 021's table of 1
million rows with an index on `city` and on `amount`, `city`'s 1,000 values listed, a pane `amount` = 31 changed last,
median of 5 warm runs, `bench342.py` below, which times what the library sends: the one-pass row with that
form's build, not committed, the joined row with the build here]:

| Form | `city`'s grouped statement |
| --- | --- |
| The list alone, default mode (decision 021's run, at `bc04f72`) | 44 ms |
| One pass: `COUNT(*)` and `SUM(CASE WHEN <request> THEN 1 ELSE 0 END)` per group, over every row | 776 ms |
| Two groupings joined on the value: over every row, and under the request | 43 ms |
| (The grouped and the empty count under the request alone, sent by hand: `filtered_ms`) | 0.1 ms |

The one pass needs the request's columns for every row, so it is a table pass, 18 times the list. The joined form
keeps the index-only list pass and an index-served count, and the database compares the two groups' values, so a
collation decides as it does for the selection. It rests on a derived column keeping its column's collation: SQLite's
`NOCASE` shows it (SPEC-R8.17), and CI's three case-insensitive legs check it.

On PostgreSQL and MySQL the joined form costs what the list alone costs [MEASURED 2026-12-01 for #354, on decision
021's VM, servers and settings with CI's images by digest, decision 021's table with an index on `city` and on
`amount`, `city` listed alone (unfiltered for the list alone; for the joined run a pane `amount` = 31 changed last,
as above), median of 5 warm runs, SQLAlchemy 2.1.9 with psycopg 3.3.9 and PyMySQL 1.2.4, the library at `159bbe7`,
`bench354.py` below]:

| Engine | Rows | `city`'s list alone | `city`'s list with its counts (joined) | The grouped and the empty count under the request alone, by hand |
| --- | --- | --- | --- | --- |
| PostgreSQL 18 | 1 million | 32.7 ms | 32.2 ms | 0.8 ms |
| PostgreSQL 18 | 10 million | 351 ms | 353 ms | 1.0 ms |
| MySQL 8.4 | 1 million | 101 ms | 98.1 ms | 0.6 ms |
| MySQL 8.4 | 10 million | 962 ms | 963 ms | 0.8 ms |

So the counts add nothing measurable to the list's grouped statement; the list's own pass is the cost, as decision 021
found. The one-pass form was not run on these two. SQL Server was not measured: its image still does not start on this
VM (decision 021).

What follows: a filtered request in these modes reads the list with its counts in one statement per column (and one
for the empty rows), so its totals are fresh, and it puts the list in the options cache under the list's own key; a
column the cache holds as over `max_options` is neither read nor counted. A request that filters nothing still answers
the cached list, so within a TTL the totals shown can change between the two.

`bench342.py`, run as `python bench342.py 1000000` with the library installed:

```python
"""#342: the cost of reading an option list with its counts on SQL, on decision 021's table (SQLite).

Usage: python bench342.py ROWS   (builds /tmp/dtb342/bench-ROWS.sqlite once, indexes city and amount; the directory
must exist)

Times, per statement the library sends (send to next send, as decision 021), the median of 5 warm runs of:
  list      the default mode, nothing filtered: `city`'s grouped count and its empty count (the list alone)
  with_counts  cascade, a pane `amount` = 31 changed last, so `city` is counted under it: the list with its counts
and, sent by hand, the grouping under the request alone:
  filtered  SELECT city, count(*) ... WHERE amount = 31 GROUP BY city  (plus its empty count)
"""

import statistics
import sys
import time
from pathlib import Path
from typing import Any

from sqlalchemy import Column as SQLColumn, Date, Integer, MetaData, String, Table, create_engine, event, text

from datatables_backend import Column, parse_request
from datatables_backend.sqlalchemy import SQLTable

ROWS = int(sys.argv[1])
PATH = Path(f'/tmp/dtb342/bench-{ROWS}.sqlite')
NAMES = ('id', 'name', 'city', 'amount', 'created')
TABLE = Table(
    'dtb_bench',
    MetaData(),
    SQLColumn('id', Integer, primary_key=True, autoincrement=False),
    SQLColumn('name', String(40)),
    SQLColumn('city', String(40)),
    SQLColumn('amount', Integer),
    SQLColumn('created', Date),
)
LOAD = (
    'INSERT INTO dtb_bench WITH RECURSIVE s(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM s WHERE n < {rows}) '
    "SELECT n, 'item ' || n, 'city' || ((n * 7919) % 1000), (n * 31) % 100000, date('2000-01-01', '+' || (n % 9000)"
    " || ' days') FROM s"
)


def load(engine: Any) -> None:
    with engine.begin() as conn:
        TABLE.create(conn)
        conn.execute(text(LOAD.format(rows=ROWS)))
        conn.execute(text('CREATE INDEX dtb_bench_city ON dtb_bench (city)'))
        conn.execute(text('CREATE INDEX dtb_bench_amount ON dtb_bench (amount)'))
        conn.execute(text('ANALYZE dtb_bench'))


def body(cascade: bool) -> Any:
    columns = [
        {'data': n, 'name': '', 'searchable': True, 'orderable': True, 'search': {'value': '', 'regex': False}}
        for n in NAMES
    ]
    extra: dict[str, Any] = {'searchPanes': {'amount': ['31']}, 'searchPanesLast': 'amount'} if cascade else {}
    return parse_request(
        {
            'draw': 1,
            'start': 0,
            'length': 10,
            'columns': columns,
            'order': [{'column': 0, 'dir': 'asc'}],
            'searchPanes_options': {'cascade': cascade, 'viewCount': True, 'viewTotal': False},
            **extra,
        }
    )


def timed(engine: Any, cascade: bool) -> dict[str, float]:
    starts: list[tuple[str, float]] = []

    def before(conn, cursor, statement, parameters, context, executemany):  # noqa: ARG001, ANN001
        starts.append((statement, time.perf_counter()))

    table = SQLTable(TABLE, [Column(n, options=n == 'city') for n in NAMES])
    with engine.connect() as conn:
        conn.exec_driver_sql('SELECT 1')
        event.listen(engine, 'before_cursor_execute', before)
        response = table.fetch_sync(body(cascade), conn)
        end = time.perf_counter()
        event.remove(engine, 'before_cursor_execute', before)
    ends = [t for _, t in starts[1:]] + [end]
    times = [(s, (e - t) * 1000) for (s, t), e in zip(starts, ends, strict=True)]
    lists = times[-2:]  # the grouped count and the empty count come last
    assert 'GROUP BY' in lists[0][0], lists[0][0]
    assert ('JOIN' in lists[0][0]) == cascade, lists[0][0]
    assert response.searchPanes is not None and len(response.searchPanes.options['city']) == 1000
    return {'grouped_ms': lists[0][1], 'empty_ms': lists[1][1], 'all_ms': sum(ms for _, ms in times)}


def filtered(engine: Any) -> float:
    with engine.connect() as conn:
        start = time.perf_counter()
        conn.execute(
            text('SELECT city, count(*) FROM dtb_bench WHERE amount = 31 AND city IS NOT NULL GROUP BY city')
        ).all()
        conn.execute(text('SELECT count(*) FROM dtb_bench WHERE amount = 31 AND city IS NULL')).all()
        return (time.perf_counter() - start) * 1000


def main() -> None:
    fresh = not PATH.exists()
    engine = create_engine(f'sqlite:///{PATH}')
    if fresh:
        load(engine)
    out: dict[str, Any] = {'rows': ROWS}
    for label, cascade in (('list', False), ('with_counts', True)):
        timed(engine, cascade)  # warm
        runs = [timed(engine, cascade) for _ in range(5)]
        out[label] = {k: round(statistics.median(r[k] for r in runs), 1) for k in runs[0]}
    filtered(engine)
    out['filtered_ms'] = round(statistics.median(filtered(engine) for _ in range(5)), 1)
    engine.dispose()
    print(out)


main()
```

`bench354.py`, run as `python bench354.py load ENGINE ROWS`, then `python bench354.py run ENGINE ROWS`, one server
at a time, with the library installed:

```python
"""#354: decision 022's measurement on PostgreSQL and MySQL: an option list read with its counts.

Usage (one engine at a time; the container runs alone on the VM):
    python bench354.py load ENGINE ROWS     # decision 021's table, with an index on city and on amount
    python bench354.py run ENGINE ROWS

ENGINE: postgresql | mysql. Times, per statement the library sends (send to next send, as decision 021), the median
of 5 warm runs after one not kept, of:
  list         the default mode, nothing filtered: `city`'s grouped count and its empty count (the list alone)
  with_counts  cascade, a pane `amount` = 31 changed last, so `city` is counted under it: the list with its counts
and, sent by hand, the grouping under the request alone:
  filtered     SELECT city, count(*) ... WHERE amount = 31 GROUP BY city  (plus its empty count)
"""

import json
import statistics
import sys
import time
from typing import Any

from sqlalchemy import Column as SQLColumn, Date, Integer, MetaData, String, Table, create_engine, event, text

from datatables_backend import Column, parse_request
from datatables_backend.sqlalchemy import SQLTable

URLS = {
    'postgresql': 'postgresql+psycopg://postgres:dtb-test-only@localhost:5432/dtb',
    'mysql': 'mysql+pymysql://root:dtb-test-only@127.0.0.1:3306/dtb',
}
NAMES = ('id', 'name', 'city', 'amount', 'created')
DIGITS = ' CROSS JOIN '.join(f'dtb_bench_digits d{i}' for i in range(6))
MILLION = ' + '.join(f'{10**i} * d{i}.d' for i in range(6))
GENERATE = {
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
ANALYZE = {'postgresql': 'VACUUM ANALYZE {t}', 'mysql': 'ANALYZE TABLE {t}'}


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


def load(engine_name: str, rows: int) -> None:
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
    with engine.begin() as conn:
        for column in ('city', 'amount'):
            conn.execute(text(f'CREATE INDEX {table.name}_{column} ON {table.name} ({column})'))
    with engine.connect().execution_options(isolation_level='AUTOCOMMIT') as conn:
        conn.execute(text(ANALYZE[engine_name].format(t=table.name)))
        print(conn.execute(text(f'SELECT count(*) FROM {table.name}')).scalar_one(), file=sys.stderr)


def body(cascade: bool) -> Any:
    columns = [
        {'data': n, 'name': '', 'searchable': True, 'orderable': True, 'search': {'value': '', 'regex': False}}
        for n in NAMES
    ]
    extra: dict[str, Any] = {'searchPanes': {'amount': ['31']}, 'searchPanesLast': 'amount'} if cascade else {}
    return parse_request(
        {
            'draw': 1,
            'start': 0,
            'length': 10,
            'columns': columns,
            'order': [{'column': 0, 'dir': 'asc'}],
            'searchPanes_options': {'cascade': cascade, 'viewCount': True, 'viewTotal': False},
            **extra,
        }
    )


def timed(engine: Any, rows: int, cascade: bool) -> dict[str, Any]:
    starts: list[tuple[str, float]] = []

    def before(conn, cursor, statement, parameters, context, executemany):  # noqa: ARG001, ANN001
        starts.append((statement, time.perf_counter()))

    table = SQLTable(sql_table(rows), [Column(n, options=n == 'city') for n in NAMES])
    with engine.connect() as conn:
        conn.exec_driver_sql('SELECT 1')
        event.listen(engine, 'before_cursor_execute', before)
        response = table.fetch_sync(body(cascade), conn)
        end = time.perf_counter()
        event.remove(engine, 'before_cursor_execute', before)
    ends = [t for _, t in starts[1:]] + [end]
    times = [(s, (e - t) * 1000) for (s, t), e in zip(starts, ends, strict=True)]
    lists = times[-2:]  # the grouped count and the empty count come last
    assert 'GROUP BY' in lists[0][0], lists[0][0]
    assert ('JOIN' in lists[0][0]) == cascade, lists[0][0]
    assert response.searchPanes is not None and len(response.searchPanes.options['city']) == 1000
    if cascade:
        counted = sum(1 for o in response.searchPanes.options['city'] if o.count)
        assert 0 < counted < 1000, counted
    return {
        'grouped_ms': lists[0][1],
        'empty_ms': lists[1][1],
        'all_ms': sum(ms for _, ms in times),
        'statement': lists[0][0],
    }


def filtered(engine: Any, rows: int) -> float:
    name = sql_table(rows).name
    with engine.connect() as conn:
        start = time.perf_counter()
        conn.execute(
            text(f'SELECT city, count(*) FROM {name} WHERE amount = 31 AND city IS NOT NULL GROUP BY city')
        ).all()
        conn.execute(text(f'SELECT count(*) FROM {name} WHERE amount = 31 AND city IS NULL')).all()
        return (time.perf_counter() - start) * 1000


def main() -> None:
    command, engine_name, rows = sys.argv[1], sys.argv[2], int(sys.argv[3])
    if command == 'load':
        load(engine_name, rows)
        return
    engine = create_engine(URLS[engine_name])
    out: dict[str, Any] = {'engine': engine_name, 'rows': rows}
    for label, cascade in (('list', False), ('with_counts', True)):
        timed(engine, rows, cascade)  # warm
        runs = [timed(engine, rows, cascade) for _ in range(5)]
        out[label] = {k: round(statistics.median(r[k] for r in runs), 1) for k in runs[0] if k.endswith('_ms')}
        if rows == 1_000_000:
            out[label]['statement'] = runs[0]['statement']
    filtered(engine, rows)
    out['filtered_ms'] = round(statistics.median(filtered(engine, rows) for _ in range(5)), 1)
    engine.dispose()
    print(json.dumps(out))


main()
```

## The harness

`node run342.cjs <jsdom package dir> <datatables.net package dir> <datatables.net-select package dir>
<datatables.net-searchpanes package dir> [<jquery package dir>]`, from outside every package directory. It prints a
header line, one JSON line per run, then one summary line per scenario and mode: `MATCH`, or the first step whose
panes differ from the client-side run.

```js
'use strict';
// usage: node run342.cjs <jsdomPkgDir> <dataTablesPkgDir> <selectPkgDir> <searchPanesPkgDir> [<jqueryPkgDir>]
// Runs SearchPanes' cascadePanes and viewTotal modes over several draws: once client-side (SearchPanes counts the
// rows itself, the reference) and once server-side per meaning of `count` in SEMANTICS, answered by a fake server over
// the same rows. Prints a header, one JSON line per (scenario, mode, semantics) with each pane's rows after every
// step, and one summary line per (scenario, mode, semantics): MATCH, or the first step whose panes differ from the
// client-side reference.
const fs = require('node:fs');
const path = require('node:path');
const [jsdomDir, dtDir, selDir, spDir, jqDir] = process.argv.slice(2);
const { JSDOM, VirtualConsole } = require(jsdomDir);
const ver = (d) => JSON.parse(fs.readFileSync(path.join(d, 'package.json'), 'utf8')).version;
const SRC = [
  ...(jqDir ? [path.join(jqDir, 'dist/jquery.js')] : []),
  path.join(dtDir, 'js/dataTables.js'),
  path.join(selDir, 'js/dataTables.select.js'),
  path.join(spDir, 'js/dataTables.searchPanes.js'),
].map((f) => fs.readFileSync(f, 'utf8'));

const ROWS = [
  { status: 'open', owner: 'ann', color: 'red', tag: 'x' },
  { status: 'open', owner: 'bob', color: 'red', tag: '' },
  { status: 'closed', owner: 'ann', color: 'blue', tag: 'y' },
  { status: 'closed', owner: 'carl', color: 'blue', tag: '' },
  { status: 'open', owner: 'carl', color: 'green', tag: 'x' },
  { status: 'reopened', owner: 'ann', color: 'red', tag: '' },
  { status: 'open', owner: 'ann', color: 'blue', tag: 'y' },
];
const KEYS = ['status', 'owner', 'color', 'tag'];
const COLS = KEYS.map((k) => ({ data: k, title: k[0].toUpperCase() + k.slice(1) }));
// Steps: ['pane', title, label, ctrl] clicks an option (ctrl toggles it); ['search', text] sets the global search;
// ['colsearch', index, text] sets a column search; ['reload'] destroys the table and builds it again (saved state).
const SCENARIOS = {
  S1_sequence: { steps: [
    ['pane', 'Status', 'open', false], ['pane', 'Owner', 'ann', false], ['pane', 'Status', 'closed', true],
    ['search', 'red'], ['pane', 'Color', 'red', false], ['search', '']] },
  S2_clear_last_only_selection: { steps: [
    ['pane', 'Status', 'open', false], ['pane', 'Owner', 'ann', false], ['pane', 'Owner', 'ann', true]] },
  S3_three_panes_then_change_first: { steps: [
    ['pane', 'Status', 'open', false], ['pane', 'Owner', 'ann', false], ['pane', 'Color', 'red', false],
    ['pane', 'Status', 'open', true]] },
  S4_empty_option_cascaded: { steps: [
    ['pane', 'Status', 'open', false], ['pane', 'Tag', 'Empty', false], ['pane', 'Owner', 'bob', false]] },
  S5_column_search: { steps: [
    ['colsearch', 2, 'blu'], ['pane', 'Status', 'closed', false], ['pane', 'Owner', 'ann', false],
    ['colsearch', 2, '']] },
  S6_reload_saved_state: { stateSave: true, steps: [
    ['pane', 'Status', 'open', false], ['pane', 'Owner', 'ann', false], ['reload']] },
};
const MODES = { cascade: { cascadePanes: true }, viewTotal: { viewTotal: true }, both: { cascadePanes: true, viewTotal: true } };

const has = (v, term) => v.toLowerCase().includes(term.toLowerCase());
const globalOk = (row, q) => (!q.term || KEYS.some((k) => has(row[k], q.term)))
  && Object.entries(q.colTerms).every(([k, t]) => !t || has(row[k], t));
const panesOk = (row, sel, except) => Object.entries(sel).every(([k, vs]) => k === except || !vs.length || vs.includes(row[k]));
// What `count` counts for pane `col`. (S1 on DataTables 3 ruled out the whole request with own selections kept, the
// selections only, and the whole request with every pane leaving out its own selection.)
const SEMANTICS = {
  wholeMinusLast: (row, q, col) => globalOk(row, q) && panesOk(row, q.sel, col === q.last ? col : null),
};

function parseForm(body) {
  const p = new URLSearchParams(body);
  const sel = {};
  const colTerms = {};
  for (const [k, v] of p) {
    const m = /^searchPanes\[([^\]]+)\]\[\d+\]$/.exec(k);
    if (m) (sel[m[1]] ||= []).push(v);
    const c = /^columns\[(\d+)\]\[search\]\[value\]$/.exec(k);
    if (c) colTerms[p.get(`columns[${c[1]}][data]`)] = v;
  }
  return { draw: Number(p.get('draw')), term: p.get('search[value]') || '', colTerms, sel,
    last: p.get('searchPanesLast'), start: Number(p.get('start')), length: Number(p.get('length')) };
}

function answer(q, semantics) {
  const shown = ROWS.filter((r) => globalOk(r, q) && panesOk(r, q.sel, null));
  const options = {};
  for (const col of KEYS) {
    const values = [...new Set(ROWS.map((r) => r[col]))].sort();
    options[col] = values.map((v) => ({
      label: v, value: v === '' ? null : v,
      total: ROWS.filter((r) => r[col] === v).length,
      count: ROWS.filter((r) => r[col] === v && SEMANTICS[semantics](r, q, col)).length,
    }));
  }
  return { draw: q.draw, recordsTotal: ROWS.length, recordsFiltered: shown.length,
    data: shown.slice(q.start, q.length < 0 ? undefined : q.start + q.length), searchPanes: { options } };
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function panes(doc, win) {
  const out = {};
  for (const p of doc.querySelectorAll('div.dtsp-searchPane')) {
    let hidden = false;
    for (let e = p; e && e.nodeType === 1; e = e.parentElement) {
      if (win.getComputedStyle(e).display === 'none' || e.classList.contains('dtsp-hidden')) hidden = true;
    }
    const box = p.querySelector('input');
    out[box ? box.getAttribute('placeholder') : '?'] = hidden ? 'hidden' : [...p.querySelectorAll('tbody tr')]
      .filter((tr) => tr.querySelector('span.dtsp-name'))
      .map((tr) => `${tr.querySelector('span.dtsp-name').textContent} ${tr.querySelector('span.dtsp-pill')?.textContent ?? ''}`
        + (tr.classList.contains('selected') ? ' *' : ''));
  }
  return out;
}

async function runCase(scenario, mode, semantics) {
  const sc = SCENARIOS[scenario];
  const errors = [];
  const vc = new VirtualConsole();
  vc.on('jsdomError', (e) => errors.push(String(e && (e.detail || e.message || e)).split('\n')[0]));
  vc.on('error', (...a) => errors.push(a.join(' ').split('\n')[0]));
  const head = COLS.map((c) => `<th>${c.title}</th>`).join('');
  const dom = new JSDOM(`<!doctype html><html><body><table id="t"><thead><tr>${head}</tr></thead><tbody></tbody></table>`
    + '</body></html>', { url: 'http://localhost/', runScripts: 'outside-only', pretendToBeVisual: true, virtualConsole: vc });
  const win = dom.window;
  win.addEventListener('error', (e) => errors.push(String(e.message)));
  const sent = [];
  class FakeXHR {
    constructor() { this.readyState = 0; this.status = 0; this.responseText = ''; }
    open() { this.readyState = 1; }
    setRequestHeader() {}
    getAllResponseHeaders() { return 'content-type: application/json\r\n'; }
    getResponseHeader(k) { return k.toLowerCase() === 'content-type' ? 'application/json' : null; }
    overrideMimeType() {}
    abort() {}
    send(body) {
      const q = parseForm(body);
      sent.push({ term: q.term, colTerms: q.colTerms, sel: q.sel, last: q.last });
      const a = answer(q, semantics);
      setTimeout(() => {
        this.readyState = 4; this.status = 200; this.statusText = 'OK';
        this.responseText = JSON.stringify(a); this.response = this.responseText;
        if (this.onreadystatechange) this.onreadystatechange();
        if (this.onload) this.onload();
      }, 0);
    }
  }
  win.XMLHttpRequest = FakeXHR;
  win.ResizeObserver = class { observe() {} unobserve() {} disconnect() {} };
  win.IntersectionObserver = class { observe() {} unobserve() {} disconnect() {} takeRecords() { return []; } };
  for (const s of SRC) win.eval(s);
  const conf = { layout: { top1: { searchPanes: MODES[mode] } }, columns: COLS,
    columnDefs: [{ searchPanes: { show: true }, targets: '_all' }] };
  if (sc.stateSave) conf.stateSave = true;
  if (semantics === 'client') conf.data = ROWS;
  else { conf.serverSide = true; conf.ajax = { url: '/data', type: 'POST' }; }
  const build = async () => {
    const cfg = win.eval('(' + JSON.stringify(conf) + ')');
    const init = new Promise((r) => { cfg.initComplete = () => r(); });
    const api = new win.DataTable('#t', cfg);
    await init; await sleep(400);
    return api;
  };
  let api = await build();
  const doc = win.document;
  const snaps = [{ after: 'init', rows: api.page.info().recordsDisplay, panes: panes(doc, win) }];
  for (const [kind, a, b, ctrl] of sc.steps) {
    let after;
    if (kind === 'search') {
      api.search(a).draw();
      after = `search '${a}'`;
    } else if (kind === 'colsearch') {
      api.column(a).search(b).draw();
      after = `column ${a} search '${b}'`;
    } else if (kind === 'reload') {
      api.destroy();
      api = await build();
      after = 'reload';
    } else {
      after = `${a}:${b}${ctrl ? ' (ctrl)' : ''}`;
      const pane = [...doc.querySelectorAll('div.dtsp-searchPane')]
        .find((p) => p.querySelector('input')?.getAttribute('placeholder') === a);
      const tr = pane && [...pane.querySelectorAll('tbody tr')]
        .find((r) => r.querySelector('span.dtsp-name')?.textContent === b);
      if (!tr) { snaps.push({ after, error: 'no such row', panes: panes(doc, win) }); continue; }
      const td = tr.querySelector('td');
      for (const type of ['mousedown', 'mouseup', 'click']) {
        td.dispatchEvent(new win.MouseEvent(type, { bubbles: true, cancelable: true, ctrlKey: ctrl, metaKey: ctrl }));
      }
    }
    await sleep(700);
    snaps.push({ after, sent: semantics === 'client' ? undefined : sent.at(-1),
      rows: api.page.info().recordsDisplay, panes: panes(doc, win) });
  }
  win.close();
  return { scenario, mode, semantics, snaps, errors };
}

function compare(ref, run) {
  for (let i = 0; i < Math.max(ref.snaps.length, run.snaps.length); i++) {
    const r = ref.snaps[i];
    const s = run.snaps[i];
    if (!r || !s || JSON.stringify(r.panes) !== JSON.stringify(s.panes) || r.rows !== s.rows || !!r.error !== !!s.error) {
      return `DIFFERS at step ${i} (${(r || s).after})`;
    }
  }
  return run.errors.length || ref.errors.length ? 'MATCH, but errors' : 'MATCH';
}

setTimeout(() => { console.error('TIMEOUT'); process.exit(2); }, 600000).unref();
(async () => {
  const head = { node: process.version, jsdom: ver(jsdomDir), datatables: ver(dtDir), select: ver(selDir),
    searchpanes: ver(spDir) };
  if (jqDir) head.jquery = ver(jqDir);
  console.log(JSON.stringify(head));
  const summary = [];
  for (const scenario of Object.keys(SCENARIOS)) {
    for (const mode of Object.keys(MODES)) {
      const ref = await runCase(scenario, mode, 'client');
      console.log(JSON.stringify(ref));
      for (const s of Object.keys(SEMANTICS)) {
        const run = await runCase(scenario, mode, s);
        console.log(JSON.stringify(run));
        summary.push(`${scenario} ${mode} ${s}: ${compare(ref, run)}`);
      }
    }
  }
  for (const line of summary) console.log(line);
})().catch((e) => { console.error(e); process.exit(1); });
```
