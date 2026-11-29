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
| string, `text='keyword'` | `keyword`, `constant_keyword` | the type and the declaration that reads it |
| string, `text='text'` | `text`, `match_only_text` | the same |
| string, `text+keyword` (also a plain `Column`) | `text` or `match_only_text`, and a `keyword` sub-field `.keyword` | without the sub-field: declare `text="text"`, or map the sub-field |
| number, `number=K` | the type `K` | the field's own kind |
| date | `date`, `date_nanos` | the same |
| boolean | `boolean` | the same |

A field that is not mapped in any index is an error. A field mapped as two types across the indices of an alias or
a pattern is an error that names each type and its indices. A field mapped in some indices and absent from others fits:
a document without it just does not match. A field an order or the key sorts by must be aggregatable (doc values).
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
  several indices, a field mapped in some gets an extra `unmapped` entry with the indices that lack it.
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
