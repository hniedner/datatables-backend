# 025: The cost of MongoDB

This is the record of what `MongoTable` costs on a large collection, and of issue #478: why a list with no clause is
read in the collection's natural order. Nothing here is a requirement. Every number is MEASURED on 2026-12-17.

The finding: an index serves what it serves on SQL (the first page, an equality filter, a page deep in the collection),
and a case-insensitive search reads every document the other conditions leave, with or without an index (the entry
"A substring search reads every document" in `docs/databases.md`). One case went the wrong way: with an index on a
listed field, MongoDB's planner served the field's list through that index, walking all of it and fetching every
document through it, which made the SearchPanes lists of an indexed collection 2.7 times slower than with no index.
Decided (#478): a list with no clause hints `{'$natural': 1}`; a list under a clause keeps the planner.

## How it was run

- **Where.** MongoDB 9.0.9 (`docker.io/library/mongo:9.0.9`, default settings) in a container on an arm64 Linux VM
  with 12 vCPUs and 48 GiB of memory; the client on the arm64 host. PyMongo 4.20.3, the library at release/1.2.0
  (`3609820` before the fix, `23c9e95` after it).
- **The collection** `people`: document `n` holds `id` n, `name` two of twelve words and n, `city` one of 300 names,
  `team` one of 20 numbers, `joined` a date and `active` a boolean, from a seeded random generator. 1 million and 10
  million documents, each size run with no index but `_id`, then with an index on each of `id`, `name`, `city` and
  `team`.
- **The requests**, each through `parse_request` and `fetch_sync`, a page of 10: the first page; sorted by `city`; a
  global search of a common word and of a rare one; a SearchBuilder `=` on `city` and on `team`; a page at start 9,990;
  SearchPanes lists of `city` and `team`; the same with a cascade and `city` selected (lists plus counts); and the
  word search with an `OptionsCache` and a `TotalCache` warm. The time is the best of three.
- **The list case** was explained on its own: the `aggregate` the table sends for `city`'s list, with
  `executionStats`, under no clause and under one clause, with several index sets.
- The scripts were scratch files, not tracked.

## The result

In milliseconds, best of three; "fixed" is the same run after the hint.

| Request | 1M, no index | 1M, indexes | 1M, indexes, fixed | 10M, no index | 10M, indexes | 10M, indexes, fixed |
|---|---|---|---|---|---|---|
| first page | 159 | 65 | 63 | 1,645 | 663 | 669 |
| sorted by `city` | 230 | 228 | 223 | 2,334 | 2,377 | 2,324 |
| global search, common word | 753 | 467 | 460 | 7,692 | 6,975 | 6,884 |
| global search, rare word | 743 | 591 | 583 | 7,581 | 4,740 | 4,631 |
| SearchBuilder `city =` | 504 | 286 | 284 | 5,076 | 2,847 | 2,802 |
| SearchBuilder `team =` | 272 | 68 | 68 | 2,767 | 700 | 689 |
| page at start 9,990 | 162 | 66 | 67 | 1,660 | 671 | 659 |
| SearchPanes lists | 585 | 1,544 | 459 | 5,912 | 16,103 | 4,655 |
| lists and cascade counts | 1,006 | 1,441 | 466 | 10,156 | 16,349 | 4,652 |
| word search, caches warm | 684 | 394 | 392 | 7,014 | 6,242 | 6,112 |

The rows without lists did not change with the fix, as expected: only a list's `aggregate` takes the hint.

## Why the lists got slower

A list's `$match` asks for the documents whose field is of the column's type or empty (`_list_pipeline`), and that
predicate can use an index on the field. Explained at 1 million documents, the `city` list:

| Indexes | Plan | Keys / documents examined | Time |
|---|---|---|---|
| none | GROUP <- COLLSCAN | 0 / 1,000,000 | 214 ms |
| `city` | GROUP <- FETCH <- FETCH <- IXSCAN(city_1) | 1,000,000 / 1,000,000 | 961 ms |
| `city`, hint `$natural` | GROUP <- COLLSCAN | 0 / 1,000,000 | 232 ms |

Moving the type and empty test into `$expr`, which no index serves, returned the same groups but took 539 to 805 ms,
slower than the hinted scan, so it was rejected.

Under a clause the planner is the better judge. The `city` list under one clause, at 1 million documents:

| Indexes | Clause | Planner | Hint `$natural` |
|---|---|---|---|
| none | any of the three below | 163 to 196 ms (COLLSCAN) | 162 to 196 ms |
| `city` | `team` = 5 | 849 ms (IXSCAN city_1, 1M keys) | 160 ms |
| `city` | `joined` in one year | 858 ms (IXSCAN city_1, 1M keys) | 180 ms |
| `city` | `city` in 3 values | 7.6 ms (IXSCAN city_1, 10k keys) | 132 ms |
| `city`, `team`, `joined` | `team` = 5 | 24 ms (IXSCAN team_1) | 149 ms |
| `city`, `team`, `joined` | `joined` in one year | 41 ms (IXSCAN joined_1) | 165 ms |
| `city`, `team`, `joined` | `city` in 3 values | 6.4 ms (IXSCAN city_1) | 130 ms |

So the hint goes only where the list has no clause at all: no `base_filter`, no `scope` and no request filter. Under
a clause the planner was 5 to 20 times faster than the scan whenever the clause could use an index. It lost only when
the listed field had an index and the clause's field had none, which an index on the clause's field fixes;
`docs/databases.md` says so.

## Decision

`MongoTable` sends a list's `aggregate` with `hint={'$natural': 1}` when the list has no clause, and without a hint
otherwise (#478). `tests/test_mongodb.py` pins which lists are hinted; `tests/test_mongodb_live.py` pins, on each
server CI runs, that the unfiltered list of an indexed field examines no index keys.
