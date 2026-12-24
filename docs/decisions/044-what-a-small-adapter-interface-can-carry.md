# 044: What a small adapter interface can carry

This is the record of issue #742: whether a small set of filter nodes, given to an adapter its adopter maintains,
carries this library's rules to a database the package does not ship. Nothing here is a requirement or a public name,
and nothing is promised. A fact is MEASURED (2026-12-23) or INFERRED. The code is not kept in the repository.

The requests are this project's own, answered by an evaluator written from the requirements
(`tests/reference_evaluator.py`): **generated** ones are drawn at random with their rows, **pinned** ones are the
examples its tests always run, and **directed** ones are eight written here, each for one mistake. **The kit** is the
test package #737 plans, which an author would run against their own database.

## What was built

- **The nodes**, seven: `Text` (a value anywhere, at the start, at the end, or the whole, in any case), `In` (with
  `fold`), `Range`, `Missing`, `Not`, `All`, `Any`. Each names a `Field`: its name, its source, its type and, only so
  that MongoTable's tests could run, whether it holds several values, which #737 leaves out.
- **The lowering** from the plan to the nodes, 49 lines, and a generic table over an adapter (330 lines with it).
- **Three compilers**, in lines of code, with the whole adapter in brackets.

| | Lines | Ran on |
|---|---|---|
| raw `sqlite3` | 65 (145) | SQLite 3.53.1 |
| MongoDB | 112 (295) | MongoDB 9.0.9 and 8.0.40 |
| Cypher | 36 (86) | nothing: text only, in the forms [decision 043](043-what-an-adapter-would-face-on-neo4j.md) measured |

## The gate

**1. The nodes reproduce MongoTable's answers on its reference tests: yes.** MEASURED on both servers: the six tests of
`tests/test_reference_mongodb.py` pass with the adapter in MongoTable's place, columns of several values among them, and
3,046 requests got the same JSON as from MongoTable, sync and async. The adapter's number rules were taken from
MongoTable's own code, so this shows that the nodes suffice, not that an outsider would find the rules. The exceptions,
below, come from its other tests.

**2. `sqlite3` passes the same requests, every refusal before a query: yes.** MEASURED against the reference evaluator,
rows, order, counts, codes and cells: 5,000 generated requests, the 38 pinned and the eight directed ones, 2,500 with a
ranked list and its 6, and 1,000 draws of option lists, none wrong. Of 1,904 refusals the adapter had refused a value in
118, and SQLite's trace shows no statement in any.

**3. The public names, written down and small: written down, yes; small is open,** as no number was fixed beforehand.

- 17 names: the seven nodes, `Field`, `Bound`, the types of a node and of an order, the refusal, the result of a list,
  the adapter, its two optional parts, and the table.
- 10 members of an adapter: `searches_text`, `default_key`, `limits`, `compile`, `page`, `count`, `key`; optional
  `values`, `ranked_key`, `row_key`.
- The kit was not built. INFERRED from the reference evaluator, it needs 2 names, a function that runs the checks and a
  class of settings (neither has a name yet), and settings for what a database reads its own way: 4 for these two (the
  order of text, how a number is compared, how a decimal is spelled, whether a whole number is bounded), 12 for all the
  databases the evaluator knows today.

That is 33, or 41 with every setting; the fields of the nodes and results are 24 more. It would nearly double the 36
names the package exports. An adapter imports no private name; the generic table imports 53, and MongoTable 58 from the
core.

## The questions

**What a node must carry.** The type, and a fold on `In`. The type says that `''` is no value on a string and how a
number's or a day's text is made. A list folds and a pane selection on the same column does not. `=` in any case needs
no fold: it is `Text` of the whole value. Days are spent in the lowering, as half-open ranges, so no adapter reads a
day's rule. `<= 9999-12-31` is lowered to "not missing": a range open at both ends would be compiled to "no condition",
which finds the rows without a value.

**One typed value on number and date columns.** Both work with the same nodes: an adapter says whether it searches their
text, and the plan does the rest. MEASURED, the 5,038 requests pass on `sqlite3` either way.

**Refusing before a query.** `compile` with a public refusal is enough, on three terms. It is given no connection, so it
has none to send on unless its author keeps one. It runs for every filter also when the plan has already found a
mistake, or the wrong code is answered (PRD-E3). And a node's type is not enough: an adapter must know which columns
store whole numbers, so it is told so when it is built. `Decimal('1.5')` is no refusal but a conversion. An adapter that
forgets either raises in the query.

**MongoTable's statements.** MEASURED on a recording client over the pinned and 1,000 generated requests, 500 with a
ranked list and 200 with option lists: every call is the same but for three spellings. `=` a number, a boolean or an
exact text is sent as `$in` of one value, not `$eq`; "every date" is sent as "not null", not a type test; an empty
ranked list is sent as a contradiction, not an empty `$in`. One node more and an open range bring back the first two,
and then every filter `tests/test_mongodb.py` pins but a ranked list's.

**Counts, lists, caches** work, with two traps; ranked keys are below. In a planted fault, an adapter whose key left out
its base filter showed one team's total and list to another, MEASURED. The shipped backends write that key themselves;
an adapter's author would have to. The key also names whose rows they are, by an object Python can hold weakly. A
`sqlite3.Connection` is none, so without a `cache_namespace` nothing is cached, silently.

**Requiring every filter node.** All three compilers have all seven, so a page offers no condition the server refuses.
INFERRED: a database without a substring search or a negation cannot have an adapter, nor can a column of analysed text
only.

## What does not fit

148 of the 183 tests of `tests/test_mongodb.py` pass, and 27 of the 30 of `tests/test_mongodb_live.py`. The rest are
four exceptions:

1. **Ranked keys** (21 and 3 tests). A text of 24 hex digits must also find the `ObjectId` it writes, and one key has
   one form: a list of such texts over a key of ObjectIds found **no row, with no error**. Keys cannot be checked
   against the client's codec, as the adapter is asked without the database. 14 fail on a message's text alone.
2. **The three spellings** (6 tests). One changes an answer: a text stored in a date column is found by `<= 9999-12-31`,
   MEASURED, where MongoTable leaves it out.
3. **A field name the database cannot read**, and a column of several values declared orderable (5 tests): nothing asks
   the adapter when the table is built.
4. **Extended JSON** (3 tests): MongoTable rewrites a value after the row hooks, and an adapter is not asked then.

The `$natural` hint, the BSON cache keys and the undeclared `_id` key fit. INFERRED: a key with several forms, the
connection passed beside it, and one optional check at build would close 1 and 3, for one member more.

## Planted faults

MEASURED on `sqlite3`: 22 faults, each against the 38 pinned requests, 1,000 generated, 500 ranked and 200 draws of
lists.

| Fault | Pinned | Generated | Ranked | Lists |
|---|---|---|---|---|
| a case-sensitive search | 0 | 3 | 0 | 0 |
| a case-sensitive `=`; an unfolded list | 0 | **0** | 0 | 0 |
| a pane selection that folds | 0 | 0 | 0 | 8 |
| no value ordered last | 1 | 45 | 7 | 0 |
| no value first in both directions | 0 | 8 | 3 | 0 |
| a lower bound left out | 1 | 33 | 1 | 0 |
| the day after a range let in | 0 | 4 | 0 | 0 |
| a negation that drops rows without a value | 1 | 24 | 0 | 0 |
| a number past 64 bits not refused | 1 | 18 | 2 | 0 |
| a range open at both ends as no condition | 0 | **0** | 0 | 0 |
| `compile` left out once the plan found a mistake | 0 | **0** | 0 | 0 |

- 5,000 generated requests still missed the unfolded list, the case-sensitive `=` and the open range, and saw the last
  fault twice.
- The eight directed cases catch every fault of the table but the folding pane, which the lists catch, and the negation,
  which a pinned request does. So the kit is its directed cases first, and the generated requests second.
- Of the other 10, pinned requests catch eight, and two change no answer.

The directed cases, each but the last with a row without a value:

1. a global search for `Red`, over `red`, `RED` and `x`;
2. `=` `Red`, over `red`, `RED` and `reddish`;
3. a list of `Red` and `x`, over the same;
4. `=` a day, over that day and the next;
5. `<= 9999-12-31`, over a day and that last day;
6. an ascending order of a number column;
7. the same, descending;
8. a refused order beside a number past 64 bits.

## Decision

1. **The idea holds for filters, order, counts, lists and caches.** The first two conditions are met. The third is
   written down; whether that is small is not settled by this spike and is decided if an app asks for the interface. The
   gate is open on that point alone.
2. **Ranked keys stay out of a first interface**, or get the wider form above first: a silent empty answer is worse than
   a refusal.
3. **Nothing is built.** #737 asks next for an app that needs this. Until then the recipe of #741 is the answer.

Not covered: a real Neo4j; a database whose client is not Python's; query plans and speed; an author who has
not read this library's code.
