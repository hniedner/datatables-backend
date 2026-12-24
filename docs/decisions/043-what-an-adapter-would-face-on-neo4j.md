# 043: What an adapter would face on Neo4j

This is the record of issue #736: whether an adapter could meet two of this library's rules on Neo4j at a usable speed.
The package ships no Neo4j backend and this record promises none. A fact is MEASURED (2026-12-23, in a local container), READ
in Neo4j's documentation and not run, or INFERRED.

## The two rules in question

- A search matches a substring in any case. READ: Cypher's `CONTAINS` tells case apart, and `toLower(n.name) CONTAINS $v` uses no
  index.
- An empty value sorts lowest (PRD-O2). READ: Cypher sorts null highest, and an index stores none. `ORDER BY n.seen IS NOT NULL,
  n.seen, n.id` gives the library's order.

The limits were fixed before the run: at the median and warm, 1.5 s for a first page under a global search with its filtered
count, and 300 ms for a first page in an order by a property that some nodes lack.

## Setup

- Neo4j Community 2026.11.0, Cypher 25, 4 GB of heap and 4 GB of page cache, in a virtual machine of 12 processors on an Apple
  M4 Max. Community runs a query in its slotted runtime, on one processor.
- 1,000,000 nodes of one label, with the values of [decision 025](025-the-cost-of-mongodb.md)'s
  collection, and `seen`, a date that one node in ten lacks. A uniqueness constraint on `id`, range indexes on `name`, `city` and `seen`.
- One request is what a table sends: the page, the filtered count where there is a search, and the total, one after another
  through the Python driver.

## The result

MEASURED, both limits are met. The deciding run is 31 requests after 3 to warm up, after this project's own test runs were
stopped for a minute, though other programs still kept a few processors busy; the first run was 11 requests on a busier machine.

| Request | Limit | Deciding run, median (slowest) | First run, median (slowest) |
|---|---|---|---|
| search for a common word, 160,400 matches | 1,500 ms | **565 ms** (620) | 919 ms (1,029) |
| order by `seen`, empty values first, page 1 | 300 ms | **216 ms** (230) | 416 ms (705) |

The first run missed the second limit. It was repeated because the limit is for a warm request and not for a busy machine; the
repetition was planned as the last one before it ran.

The other requests, in the first run only:

| Request | Median |
|---|---|
| search for two words' text and a digit, 787 matches | 791 ms |
| search for `12345`, 20 matches | 837 ms |
| search that finds nothing | 735 ms |
| order by `seen`, from row 9,990 | 330 ms |
| order by `seen`, from row 500,000 | 2,884 ms |
| order by the key, page 1 | 124 ms |

Cold, each after a restart with the operating system's cache emptied, three times: 1,162 to 1,251 ms for the common word, 746 to 882 ms for the
order.

## What the plans say

- A search reads every node of the label twice, once for the page and once for its count (`NodeByLabelScan`, then `Filter`), so a rare word costs what a
  common one does, and the time grows with the nodes (INFERRED: 10,000,000 nodes miss the limit, as MongoDB's scan of decision 025 does).
- The total alone comes from Neo4j's count store, in 3 to 5 ms. READ: any `WHERE` bypasses that store.
- The order reads every node and keeps the best (`Top`), so a deep page keeps all rows up to it.
- **Two statements are faster than one.** First the nodes without the property, in the order of the key, and then those with it, in the order of its index: 130 ms at the
  median in the deciding run, 125 ms of them for the first and 3 ms for the second.

## What a design would have to rule on

READ, none of it run:

- A property may hold a number in one node and a string in another, and a string function raises on a value it does not take.
- A uniqueness constraint lets a node lack the key property; the constraint that a property exists is Enterprise's.
- A node may have several labels. A date is not a date with a time. There is no decimal type.
- Cypher 5 and Cypher 25 differ, and a server speaks both.
- A session's read mode routes a query and is no guard against a write.
- In a cluster the page and its count may come from different members.

## Not for such an adapter

Relationships as rows, free patterns, columns of a neighbouring node, and other graph engines.

## Decision

The Neo4j part of #737 goes on: speed does not rule such an adapter out at 1,000,000 nodes. What is still missing is an adopter whose only
copy of the data is in Neo4j and who confirms that one label with scalar columns is enough. Without one, nothing is built.
