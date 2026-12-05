# 013: The start-up check of a declaration against the index mapping

This is the record of the design of `check_mapping` / `check_mapping_sync` (issue #286, from #264) and of the
measurements made for it on 2026-11-29. The requirement is PRD-D8. Nothing here is a requirement.

## What was decided, and by whom

- The check is explicit and optional, and nothing in `fetch` or `fetch_sync` depends on it (owner, 2026-11-29). A
  request is still answered from the declaration alone. The alternative of reading the mapping on every request, or
  lazily on the first, was not taken: it would add a call and a privilege to every table, and a mapping can change
  under a running table either way.
- A permission refusal does not fail start-up (owner's condition, 2026-11-29). The check returns `False`, logs one
  WARNING on the library's logger and leaves the table answering as before. Only a real mismatch raises `SchemaError`.
- The return value is a bool, with no `strict=` option (advisor, 2026-11-29). An adopter who wants a hard start-up
  writes `if not table.check_mapping_sync(client): raise ...`. Only a 403 maps to `False`, any 403: the owner's
  condition names it, and a refusal is not always a `security_exception` (a managed service's own access policy may
  answer with its own body, INFERRED). So a 403 for an index outside the user's patterns, such as a misspelt name, is
  reported as "not checked", and the warning says the user may lack the privilege or may not reach the index. A
  missing index (404), a
  user the cluster does not know (401) and a cluster out of reach raise as they come, since a check that swallowed
  them would report a wrong index name as fitting.
- The warning is one line on `datatables_backend`. Its message starts with the event name
  `datatables_mapping_not_checked` and names the index and the privilege, because a default formatter shows only the
  message. It never holds the server's reason, which names the user. The index and the privilege are also in the
  record's `extra`.
- Lenient queries, which would answer a mismatch instead of refusing it, were considered for #264 and rejected: a
  loud mistake would become a silent wrong answer.

## What is checked

Only the columns a query reaches: one a filter, an order or the key reaches. A column that only shows its field is read
from `_source`, which any mapping serves (or none, as for an object stored with `enabled: false`), so it is not asked
about. The document id is never asked about. For each checked column:

| Declaration | Fits | Otherwise the message says |
|---|---|---|
| string, `text='keyword'` | `keyword`, `constant_keyword`, `wildcard` | the type and the declaration that reads it |
| string, `text='text'` | `text`, `match_only_text` | the same |
| string, `text+keyword` (also a plain `Column`) | `text` or `match_only_text`, and a `keyword` sub-field `.keyword` | without the sub-field: declare `text="text"`, or map the sub-field |
| number, `number=K` | the type `K` | the field's own kind |
| date | `date`, `date_nanos` | the same |
| boolean | `boolean` | the same |

A field that is not mapped in any index is an error. A field mapped as two types across the indices of an alias or
a pattern is an error that names each type and its indices. A field mapped in some indices and absent from others fits:
a document without it just does not match, and sorts as having no value (#418, below); the field the key sorts by is
the exception and an error naming those indices. A field an order or the key sorts by must be aggregatable (doc values)
and not `wildcard`. A field a filter of a string column reads must be searchable (indexed); one a filter of a number,
date or boolean column reads must be searchable or aggregatable (#314, below).
A pattern that matches no index is an error. A type no column type reads (`ip`, `geo_point`, ...) is reported with
the fix of declaring the column `searchable=False, orderable=False`.

`scaled_float`'s `scaling_factor` is not in the answer of `_field_caps`, so the check cannot compare it (#287).
Reading it would need `GET _mapping/field`, another privilege.

## How it was measured

On 2026-11-29, a one-off run on the local VM, OpenSearch 3.10.0 and 2.19.7 (CI's image digests), with the security
plugin on (demo configuration). The opensearch-py version came from `uv.lock`. A script created two indices `m1` and
`m2` and the aliases `m-alias` (both) and `m1-alias`. It created a role `dtb_search_only` (index permission
`search` on `m*`) and a role `dtb_read` (`read` on `m*`), each mapped to one user, and called `_field_caps` as each
user and as the admin. Both servers answered every call alike. Then `check_mapping_sync` and `check_mapping` were run
through real clients on 3.10.0, and `tests/test_opensearch_live.py` ran on 3.10.0 without the security plugin, as CI
runs it.

## What was found

- **Privilege.** The `search` user can search and count, but `_field_caps` raises `AuthorizationException`:
  `status_code` 403, `error` `security_exception`, reason `no permissions for [indices:data/read/field_caps] and User
  [name=..., ...]`. The answer is the same through an alias. The `read` user runs it. A `read` user asking about an
  index outside its patterns also gets the 403. `GET _mapping/field` needs `indices:admin/mappings/fields/get`.
- **A `.keyword` sub-field** is its own entry: `title` is `text` and `title.keyword` is `keyword`. A `keyword` field
  has no `.keyword` entry.
- **Unmapped.** On one index, an unmapped field is absent from `fields`, even with `include_unmapped=true`. Over
  several indices, a field mapped in some gets an extra `unmapped` entry with the indices that lack it, only when the
  call asks `include_unmapped=true` (MEASURED by CI on 3.10.0 and 2.19.7 on 2026-12-05, #418); the check asks it.
- **Conflicts.** Over an alias and a pattern, a field with two types gets one entry per type, each with `indices`. A
  field with one type has no `indices` key.
- **Doc values and index.** `doc_values: false` gives `aggregatable: false`, and `index: false` gives
  `searchable: false`.
- **Missing.** A missing index raises `NotFoundError` (404). A pattern that matches nothing answers
  `{"fields": {}, "indices": []}`.
- **End to end.** `check_mapping_sync` and `check_mapping` returned `False` for the `search` user and `True` for the
  `read` user. They raised `SchemaError` for a plain `Column` on a `keyword` field and a `long` kind on an `integer`
  field, and raised `AuthenticationException` (401) for an unknown user. opensearch-py itself also logs the 403 as a
  WARNING on its own `opensearch` logger.
- **A plain `Column` on a `keyword` field** answers `=` with no row and no error. As the key, it fails every search,
  because the key's sort is on `.keyword` (`No mapping found for [id.keyword] in order to sort on`).

The client protocol takes the fields in `params`: opensearch-py's `field_caps` declares `body`, `index`, `params` and
`headers`, and reads `fields=` through a decorator that a type checker does not see. Passing `params={'fields': ...}`
fits both.

## Wildcard fields and fields that are not indexed (#314, 2026-11-30)

Two verdicts were unverified: a `wildcard` field was reported as a type no column reads, and a field mapped
`index: false` was not looked at. Both were measured on 2026-11-30 on the local VM, OpenSearch 3.10.0 and 2.19.7
(CI's image digests, security plugin off), on a scratch index of four documents ('Apple pie', 'Banana bread',
'apple crumble' and one without the fields). Each search a column can send went through `parse_request` and
`fetch_sync`, beside the same search on an indexed `keyword` and `integer` field; raw sorts and `_field_caps` were
read too. `tests/test_opensearch_live.py` pins the results (SPEC-D8.9).

- **`wildcard` searches.** A `text='keyword'` column on a `wildcard` field, with or without doc values, answers the
  global search, a column search, a multi-select, a list, `=` in another case, `!=`, `contains`, `starts`, `ends`,
  `null` and `!null` with the rows of the `keyword` field, on both servers. So `wildcard` fits a keyword column.
- **`wildcard` sorts.** On 3.10.0, `_field_caps` answers `aggregatable: true` for a `wildcard` field with or without
  doc values, an ascending sort is right, and a descending sort comes back with the values in ascending order (raw
  query and the library alike). On 2.19.7 a `wildcard` field without doc values answers `aggregatable: false` and a
  sort fails (`fielddata is unsupported on fields of type [wildcard]`); with `doc_values: true` it sorts right both
  ways. PR opensearch-project/OpenSearch#18568, labelled for 3.3.0 (INFERRED from the label), fixed a failing sort
  on a `wildcard` field; the wrong descending order was found in no upstream issue. The check reports an order or the
  key on a `wildcard` field on every version, because a page read from the end sorts descending even for an ascending
  order. It cannot tell the version without another call and privilege, so a 2.19 field with doc values is reported
  too; the current release comes first.
- **`index: false`.** `_field_caps` answers `searchable: false`. On a number, date or boolean field with doc values
  (their default), every filter and order answers as on the indexed field, on both servers, so it fits; how much
  slower a large index answers from doc values was not measured. On a `keyword` field with doc values, `=`, `!=`, a
  list, a multi-select, `null` and an order answer right, but the global search, a column search, `contains`,
  `starts` and `ends` find nothing, with no error. On a `keyword` field without doc values each filter fails with
  `Cannot search on field [...] since it is both not indexed, and does not have doc_values enabled`, except `null`,
  which finds every document; an `integer` field without either fails the same way. A `text` field fails a search
  (`Cannot search on field [...] since it is not indexed`). So a searchable string column needs every field its search
  reads indexed, and any other searchable column needs its field indexed or with doc values.

Since then (2026-11-30): the wrong descending order is filed upstream as opensearch-project/OpenSearch#23777 (likely
from the sort change of #18568, 3.3.0 on). Check its state at each release. When a release fixes it, SPEC-D8.9's live
pin of the wrong order turns red on the new server image: then drop or narrow the report of an order or the key on a
`wildcard` field. Narrow it as well if an adopter on 2.x reports the false finding for a field with doc values. The
report stays as it is until one of the two happens (owner, 2026-11-30, following the advisor): reading the server's
version would cost a call, a privilege and a table of versions that goes stale.

## Option lists on wildcard fields and fields without doc values (#340, 2026-11-30)

A column declared `options=True` (PRD-R8) is listed by a `terms` aggregation on its field. The check reports one on a
`wildcard` field, since a `terms` aggregation there returns wrong buckets, counts and keys with no error (READ,
opensearch-project/OpenSearch#22992, open on 2026-11-30, with an open fix in #23002), and one on a field without doc
values (`aggregatable: false`), which a `terms` aggregation cannot read. Neither was run here; SPEC-D8.10 pins the
report through a recorded `_field_caps` answer. When #22992 is fixed in a release, run a list on a `wildcard` field
and drop that report if the counts are right.

## A sorted field some indices do not map (#418, 2026-12-05)

A sort named no `unmapped_type`, so over a pattern or an alias the shards of an index without a sorted field failed
(`No mapping found for [...] in order to sort on`) and every request sorted on it raised `PartialResultError`
(MEASURED by CI's live OpenSearch jobs, 3.10.0 and 2.19.7, PR #419 commit 8c1497b). Now every sort entry but the key's
names the field type the column reads, so a field added to newer indices only, or an older one dropped, sorts the
other documents as having no value (PRD-O2). The key's entry names none, decided on 2026-12-05:

- Leaving the key strict is the reversible side: naming a type for it later only makes failing requests answer,
  while dropping it later would make answering tables fail.
- A key some documents lack cannot keep a page stable whatever the sort says, so a loud failure is the right answer;
  with a type named, the most frequent mistake, a plain `Column` on a `keyword` field as the key (above), would go
  from failing every search to paging in an order left to chance.
- So `check_mapping` reports the key when `_field_caps` answers an `unmapped` entry for the field it sorts by, naming
  the indices and the fix, an index template that maps it (SPEC-D8.11).

The cost: a plain `Column` on a `keyword` field that is ordered but not the key now sorts by an unmapped `.keyword`
with no error, every document as having no value; its `=` already finds no row with no error, and `check_mapping`
reports both. A number column without `number=` names no type either, since the library cannot know the field's sort
type, and fails as the key does.

**Revisit when** an adopter reports an outage from an empty index a rollover created without a template mapping the
key. The cure then is a type named for the key too, plus a check that no returned hit carries a missing key sort value
(INFERRED that a keyword sort answers null and a number a sentinel there; run it before building it).
