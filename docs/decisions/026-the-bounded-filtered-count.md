# 026: The bounded filtered count

This is the record of issue #333: what `max_filtered_count` (PRD-C20) saves, and the choices behind it. Nothing here is
a requirement. Every number is MEASURED on 2026-12-18 (UTC) unless it says otherwise.

The finding of decision 019 was that on SQL a search that many rows match is as slow as its filtered count, which reads
every match, while its page stops at its tenth row. Counting at most N + 1 matches makes that search cost about what its
page costs. A search that few rows match is not helped: its page reads the table to find them.

## How it was run

- **SQLite** 3.53.1 (Python 3.14.7, SQLAlchemy 2.1.9) on an arm64 workstation's bare metal, the library at the
  branch of #333.
- **PostgreSQL** 18 (CI's image by digest, with decision 019's `shared_buffers=2GB`, `effective_cache_size=6GB`,
  `work_mem=32MB`; psycopg 3) and **MongoDB** 9.0.9 (CI's image, default settings; PyMongo 4.20.3), each in a
  container on an arm64 Linux VM with 12 vCPUs and 48 GiB of memory, one server at a time, the client on the host.
  The VM is larger than decision 019's, so its numbers are not comparable with that record's, only with each other.
- **The SQL table** is decision 019's: row `n` holds `id` n (the primary key, the only index), `name` `'item n'`, `city`
  one of 1,000 names (`'city' + n*7919 % 1000`), `amount` `n*31 % 100000` and `created` `2000-01-01` plus `n % 9000`
  days, at 1 and 10 million rows; on PostgreSQL loaded by `generate_series`, then `VACUUM ANALYZE`.
- **The MongoDB collection** is decision 025's `people` (`id`, `name` two of twelve words and n, `city`, `team`,
  `joined`, `active`), at 1 and 10 million documents, with no index but `_id`, and at 10 million also with an index on
  `id`, the sort key.
- **The requests**, through `parse_request` and `fetch_sync`, a page of 10 from `start` 0, every column searchable:
  unfiltered; the search box with `city1`, which 11.1% of the rows match; and with `9876543`, which matches no row of 1
  million and 1 of 10 million. On MongoDB the search box with `bravo` (16% of the documents) and `12345` (20 and 300
  documents; a number column is searched as its text, #463). Each with no bound and with `max_filtered_count=10_000`;
  the time is the best of three, warm, of the whole `fetch_sync`.
- The script was a scratch file, not tracked.

## The result

In milliseconds, "bound" is `max_filtered_count=10_000`:

| Engine | Request | 1M | 1M, bound | 10M | 10M, bound |
|---|---|---|---|---|---|
| SQLite | unfiltered | 5.8 | 5.7 | 61.4 | 61.3 |
| SQLite | broad search `city1` | 449 | 47 | 5,062 | 106 |
| SQLite | rare search `9876543` | 984 | 986 | 10,953 | 10,846 |
| PostgreSQL | unfiltered | 10.5 | 10.3 | 71.0 | 71.0 |
| PostgreSQL | broad search `city1` | 426 | 120 | 4,415 | 180 |
| PostgreSQL | rare search `9876543` | 1,836 | 1,831 | 18,497 | 18,695 |
| MongoDB | unfiltered | 168 | 171 | 1,664 | 1,663 |
| MongoDB | broad search `bravo` | 786 | 419 | 7,906 | 3,897 |
| MongoDB | rare search `12345` | 2,640 | 2,639 | 26,753 | 26,743 |
| MongoDB, index on `id` | unfiltered | | | 663 | 695 |
| MongoDB, index on `id` | broad search `bravo` | | | 4,589 | 708 |
| MongoDB, index on `id` | rare search `12345` | | | 13,792 | 13,800 |

The broad search answers `recordsFiltered` 10,000 and `recordsFilteredBounded` true with the bound, the exact count
without it. On SQL it took 4 to 48 times less time, the more the larger the table. On MongoDB with no index on the sort
key the page itself sorts every match, so the bound halved the time; with an index on `id` the page stops early and the
bound took 6.5 times less. The unfiltered request is not bounded (PRD-C8) and did not change. The rare search did not
change: its count is small, and its page reads every row (decision 019, point 2).

## Decisions

- **The count is a subquery cut at N + 1** (`SELECT count(*) FROM (SELECT ... WHERE ... LIMIT N + 1)` on SQL,
  `count_documents(filter, limit=N + 1)` on MongoDB): one more than N tells "exactly N" from "more".
- **Past N the table is the first N matches.** `recordsFiltered` is N, so DataTables' pager offers N rows; each page is
  cut at N, and a page from `start` N on is the empty page with the counts (PRD-C3), so no page holds a row the count
  does not.
- **All rows are refused when the count is bounded**, from a `start` before N: all rows are never cut short (PRD-P13),
  and answering a refusal that a later release turns into rows is a minor change, while the reverse is not.
- **The key `recordsFilteredBounded`** is sent only by a table with the option, on every answer that carries its
  counts, so a table without it answers as before and a client can tell "exactly N" from "at least N".
- **`SearchTable` takes no bound**: its exact count costs milliseconds (decision 019, point 5), and its reversed last
  page (PRD-C10) counts from the true end, which a bound would not be.
- **What stays exact**: `recordsTotal`, the total cache and the option lists' counts, whose cost is decision 021's.
