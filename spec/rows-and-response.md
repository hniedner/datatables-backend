# Specs: rows and the response (R)

Statements for PRD section 4.7. Form, tags, answers and the `items` fixture: see `README.md`.

- **SPEC-R1.1** [all] Each row in `data` is a dict whose keys are the declared client names. With the stored field
  renamed `colour_code` and the column declared `Column('colour', field='colour_code')`, the rows carry the key
  `colour` and never `colour_code`.
- **SPEC-R2.1** [all] With `RowHooks(shape=...)` mapping each row through a Pydantic model that adds a field
  `label`, every row in `data` carries `label`.
- **SPEC-R3.1** [all] With a row-id hook returning `row_<id>`, row 1 carries `DT_RowId` `row_1`; without the hook no
  row has `DT_RowId`.
- **SPEC-R4.1** [all] With a row-data hook returning `{"pk": id}`, row 1 carries `DT_RowData` `{"pk": 1}`; without
  the hook no row has `DT_RowData`.
- **SPEC-R5.1** [core] `DTResponse.model_fields` holds exactly `draw`, `recordsTotal`, `recordsFiltered`, `data`,
  `error`, `errorCode` and `searchPanes`.
- **SPEC-R5.2** [all] `to_dict()` of a successful answer gives exactly the keys `draw`, `recordsTotal`,
  `recordsFiltered`, `data`; of an answered user error, those plus exactly `error` and `errorCode`; of an answer
  with option lists (`SPEC-R8.1`), those plus exactly `searchPanes`, whose only key is `options`.
- **SPEC-R5.3** [core] An answer built with an argument it does not have (`error_code='query_failed'`,
  `records_total=9`) raises `ValidationError` naming that argument, where the answer is built.
- **SPEC-R6.1** [all] `draw` 41 in the request → `draw` 41 in the answer, for rows and for a user error alike.
- **SPEC-R7.1** [SQL] Given a fifth row whose `note` is `<b>x</b> & "y"`: its `note` comes back as that text
  unchanged (no HTML escaping); row 1's NULL `note` is `None`, its `made` equals
  `datetime.date(2024, 3, 5)` (a date, not a datetime), and its `price` is the `int` 7.
- **SPEC-R7.2** [OS] Given a fifth document whose `note` is `<b>x</b> & "y"`: its `note` comes back unchanged; each
  row carries every declared column with its value as `_source` holds it, so `made` is the stored string
  `2024-03-05`, and row 1's missing `note` is the key `note` with `None`.
- **SPEC-R8.1** [all] With `colour` declared `options=True` and the request holding `searchPanes_options` (the
  defaults): `searchPanes.options.colour` is `RED`, `blue`, `red`, `reddish`, each `{label, value, total: 1, count: 1}`
  with `label` equal to `value`, in that order (code point), where case is told apart; under a case-insensitive
  collation `red` and `RED` are one entry of `total` 2.
- **SPEC-R8.2** [all] Entries by type, the empty entry last: `price` → `7`, `8`, `17` (1 each), then `{label: '',
  value: null, total: 1, count: 1}`; `active` → `false` (1), `true` (2), then the empty entry (1); `note` →
  `5" pipe` with `label` `5&quot; pipe`, `x_y`, then the empty entry of `total` 2 (rows 1 and 2).
- **SPEC-R8.3** [all] Given a fifth row whose `colour` is `<b>&'"`, its entry has that `value` and the `label`
  `&lt;b&gt;&amp;&#x27;&quot;`; selecting its `value` (`SPEC-F47.1`) → rows 5.
- **SPEC-R8.4** [all] The lists read the table's base filter and the request's scope, and nothing else: with a base
  filter or a scope keeping `price` above 7, `colour` → `blue`, `reddish`; with a global search `apple` as well, still
  `blue`, `reddish`.
- **SPEC-R8.5** [all] For every entry of a list, a request selecting its `value` (`null` for the empty entry) answers
  `recordsFiltered` equal to its `total`, and on a column that holds one value per row the totals add up to
  `recordsTotal` (a property over generated rows, on every backend).
- **SPEC-R8.6** [all] No lists: without `searchPanes_options`, or with no request column resolving to an `options`
  column, the answer has no `searchPanes` key. Keyed by `data`: request column 2 sent as `data` `tint` and `name`
  `colour` → the list is `searchPanes.options.tint`. A declared `options` column the request does not list has no
  entry.
- **SPEC-R8.7** [all] With `max_options=3`, `colour` (4 entries) has no entry and one WARNING
  `datatables_too_many_options` names `colour` and `max_options`, while `active` (3 entries) is listed; with only
  `colour` declared `options=True`, the answer has no `searchPanes` key. With `max_options=4` `colour` is listed.
  `max_options=0` raises `ValueError`, and `'5'` and `True` raise `TypeError`, when the table is built.
- **SPEC-R8.8** [all] Recording: with `searchPanes_options`, a request refused with `invalid_filter` and one refused with
  `page_out_of_range` carry no `searchPanes` and run no list query; an answered one runs its list queries after the
  page's.
- **SPEC-R8.9** [all] `options=True` raises `SchemaError` naming the column when the table is built: on a column
  declared `searchable=False`, on `secret` (a hook), on `made` (a date); [SQL] on a `Float` column, a `JSON` column, an
  expression without a SQL type, and an `Integer` column declared `string`; [OS] on a `text` column, on `_id`, and on
  a `double` number field. It is accepted on a SQL `String`, `Enum`, `Integer`, `Numeric` and `Boolean` column and on
  an OpenSearch `keyword`, `long` and boolean column.
- **SPEC-R8.10** [OS] Recording: the lists are one search of `size` 0 under the base filter and the scope, with for
  each listed column a `terms` aggregation of `size` `max_options` + 1 on its field (a string column's keyword field)
  and one for the empty entry (a missing field, or `''` on a string column); a bucket count over the cap, or `sum_other_doc_count` above 0, leaves the column out; a
  `doc_count_error_upper_bound` above 0 on a list within the cap, a failed shard or an unreadable `_shards` raises
  `PartialResultError`, and a count missing from the answer raises; a column over the cap gets no list whatever its
  error bound.
- **SPEC-R8.11** [all] With `colour` and `active` declared `options=True`, `searchPanes_options[cascade]=true`, a pane
  `active` `true` and `searchPanesLast=active`: `colour` → `RED` (`total` 1, `count` 1), `blue` (1, 0), `red` (1, 1),
  `reddish` (1, 0), where case is told apart (under a case-insensitive collation `red` has `total` 2 and `count` 2);
  `active`, whose own selection is left out, → `false` (1, 1), `true` (2, 2) and the empty entry (1, 1). The same
  with `viewTotal=true` instead, and with both.
- **SPEC-R8.12** [all] Every filter counts: with `cascade`, no pane and the global search `apple` (rows 1), `colour`
  → `red` `count` 1 and every other entry 0, `active` → `true` 1, `false` 0, the empty entry 0; with the SearchBuilder
  criterion `price` `>` `7` instead (rows 2, 3), `colour` → `blue` 1, `reddish` 1, the others 0, and `active` →
  `false` 1, the empty entry 1, `true` 0; with the column search `note` `x_y` (rows 3), `colour` → `blue` 1 and
  `active` → the empty entry 1, the others 0; with a ColumnControl search `contains` `pipe` on `note` (rows 4),
  `colour` → `RED` 1 (where case is told apart) and `active` → `true` 1, the others 0. `total` stays as in
  `SPEC-R8.1` and `SPEC-R8.2`.
- **SPEC-R8.13** [all] With `cascade`, panes `colour` (`red`, `reddish`) and `active` (`true`), where case is told
  apart: with `searchPanesLast=colour`, `colour` → `red` 1, `RED` 1, `blue` 0, `reddish` 0 and `active` → `true` 1,
  `false` 0, the empty entry 0; with `searchPanesLast=active`, `colour` → `red` 1, the others 0, and `active` →
  `true` 1, `false` 1, the empty entry 0; with `searchPanesLast` absent, `nope` or `Colour`, `colour` → `red` 1 and
  `active` → `true` 1, every other entry 0. Every one answers rows 1.
- **SPEC-R8.14** [all] Recording: no count is read when it cannot differ from `total`. With `cascade` and nothing
  filtering, every `count` equals its `total` and the only list reads are `SPEC-R8.10`'s ([SQL] its two statements per
  column); a filtered request with the default `searchPanes_options` has `count` equal to `total` and reads no count
  either. A filtered request with `cascade` reads its counts: [SQL] in place of the list statements, per listed column
  one grouped statement joining the grouping over the base filter and the scope to the one under the request, and
  one count of the empty rows under both; [OS] after the lists' search, one more search of `size` 0.
- **SPEC-R8.15** [all] With `cascade`, for the pane `searchPanesLast` names and for a pane without a selection,
  replacing that pane's selection by one entry's `value` (`null` for the empty entry) answers `recordsFiltered` equal
  to that entry's `count` (a property over generated rows and selections, on every backend).
- **SPEC-R8.16** [OS] Recording: the counts are one search of `size` 0 after the lists' search, whose query is the
  whole request's without the selection of the pane `searchPanesLast` names: that pane's `terms` and empty-entry
  aggregations are at the top, and one `filter` aggregation holding its selection wraps every other listed column's;
  with no such pane, or one with no list, every column's are at the top under the whole request's query. Each `terms`
  aggregation is `SPEC-R8.10`'s. A column with no list (over the cap in the lists' search) is not counted; a column
  whose counts come back over the cap (a cached list older than its column) gets no list and the WARNING
  `datatables_too_many_options`; a `doc_count_error_upper_bound` above 0, a failed shard or an unreadable `_shards`
  raises `PartialResultError`.
- **SPEC-R8.17** [SQLite] On a `colour` column declared `COLLATE NOCASE` holding `red` (row 1, `active` true) and
  `RED` (row 2, `active` false), with `cascade`, a pane `active` and `searchPanesLast=active`: `colour` is one entry of
  `total` 2 and `count` 1, whether the pane selects `true` or `false`, whichever spelling the database names the group
  by.
