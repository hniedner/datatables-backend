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
