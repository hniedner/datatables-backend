# Specs: parsing (P)

Statements for PRD section 4.1. Form, tags, answers, the base request and the `items` fixture: see `README.md`.
Statements tagged `[core]` check `parse_request` or `DTParams` alone; those tagged `[all]` also fetch and name rows.

- **SPEC-P1.1** [core] The base request as a nested JSON object, as a plain mapping of flat keys, as a multi-dict
  (`getlist`), and as a list of key-value pairs parses to equal `DTParams`.
- **SPEC-P1.2** [core] A multi-dict holding `columns[0][search][multi_values][]` twice, with `red` and `blue`, reads
  both values; so does a pair list repeating the key.
- **SPEC-P1.3** [core] The request DataTables builds (`ajaxParameters`, dataTables.mjs:5618-5681) for four columns: an
  integer `data` (the default, the column's index), a name, an object and `null`; booleans; `fixed`, `groups` and
  `groupsFixed` as empty arrays; an order entry with its `name`: as a JSON object, and as the form DataTables writes
  from it (`String(n)`, `true`/`false`, `null` as empty), parses to equal `DTParams`, and nothing in it is refused.
- **SPEC-P2.1** [core] `columns[0][search][value]`, `columns[0].search.value`, `columns.0.search.value` and
  `columns[0].search[value]` parse to the same request.
- **SPEC-P3.1** [core] The base request plus `_` and `myAppKey` (flat and in a JSON body) parses
  to the same request as without them.
- **SPEC-P3.2** [core] A flat key `_[x]` or `myApp.x` is ignored, though its shape is not a request parameter's.
- **SPEC-P4.1** [core] Unknown fields `columns[0][foo]` and `search[smart]` are ignored; the request parses as
  without them.
- **SPEC-P4.2** [core] A SearchBuilder criterion with `value1` and `value2` beside `value` parses to the same
  request as without them.
- **SPEC-P5.2** [core] `searchPanes_options[cascade]=true`, `searchPanes_options[viewTotal]=true`, JSON
  `{"searchPanes_options": {"cascade": true}}`, the defaults SearchPanes
  sends (`cascade` `false`, `viewCount` `true`, `viewTotal` `false`, as text and as JSON booleans), a selection
  `searchPanes[colour][0]=red` with its `searchPanes_null[colour][0]=false`, and empty panes (JSON `{"colour": []}`,
  `{"colour": {}}`) parse.
- **SPEC-P5.3** [core] An idle ColumnControl search (an empty value and a logic other than `empty` and `notEmpty`:
  `contains`, `starts`, `greater`, or none), the date control's idle shape (`type` `date`, `mask` empty) and a list
  `{}` parse, as JSON and as a form, and add nothing: the request equals the same one without them in everything but
  its `columnControl` fields.
- **SPEC-P5.4** [core] An active ColumnControl search (`contains` with a value; `empty`; `notEmpty`; `greater` with a
  value; the date control's `greater` with the mask `YYYY-MM-DD`) and a list (JSON `{"0":"a","1":"b"}`; form
  `[list][0]=a&[list][1]=b`; a JSON array `["a","b"]` is the same list) parse and are kept, not dropped, and the JSON
  and the form give equal `DTParams`.
- **SPEC-P5.5** [core] A ColumnControl search whose logic is outside the set (`like`, `Contains`), with a value and with
  none, as JSON and as a form, raises `MalformedRequestError` with the message `Invalid columns parameter: a
  ColumnControl search sent a logic the server does not answer. Offer only contains, notContains, equal, notEqual,
  starts, ends, empty and notEmpty (a number control also greater, greaterOrEqual, less and lessOrEqual), or remove the
  control from the table.` and nothing the client sent.
- **SPEC-P5.6** [core] A list entry `true`, `null`, `1.5` or `{}` raises `MalformedRequestError` with the message
  `Invalid columns parameter: a ColumnControl list holds a value that is neither text nor a whole number. Give each
  option a text or whole-number value.`; the entry `1`, as a JSON number and as form text, reads as the text `1`.
- **SPEC-P5.7** [core] A ColumnControl search with `type` `date`, a value and a logic other than `empty` and `notEmpty`
  (among them `equal`, `notEqual`, `greater`, `less`, `greaterOrEqual`), whose `mask` leaves out `YYYY`, `MM` or `DD`
  (`YYYY-MM`, `YYYY`, `MM-DD`, `YYYY-DD`, and `yyyy-mm-dd`, since the parts are case-sensitive), as JSON and as a form,
  raises
  `MalformedRequestError` naming `columns`, with a message that begins `Invalid columns parameter: `, names
  ColumnControl and `mask`, and holds neither the mask nor the value the client sent; the same mask on an idle date
  search (`SPEC-P5.3`), and on `empty` and `notEmpty`, which read no date, parses, and an active one with the mask `''`
  or `YYYY-MM-DD` parses (`SPEC-P5.4`, `SPEC-F45.17`).
- **SPEC-P5.8** [core] A ColumnControl search with a value and no logic (an empty logic, or none sent) is refused, as
  JSON and as a form, where one with an empty value is idle (`SPEC-P5.3`): `MalformedRequestError` with the message
  `Invalid columns parameter: a ColumnControl search sent a value without a logic. Send the control's logic with its
  value.`
- **SPEC-P5.9** [core] A ColumnControl list given as an object is read by sorting its keys, never by building a list as
  long as the largest: the JSON `{"0":"a","999999999":"b"}` reads as `a`, `b` at once (a gap is closed up), and
  `{"10":"c","2":"b","0":"a"}` as `a`, `b`, `c`: by the number of the key, not its text. A key that is no index (`x`,
  `1.5`, empty, `-1`, `01`, ten digits), and a list that is neither an array nor an object, raise
  `MalformedRequestError` with the message `Invalid columns parameter: a ColumnControl list is neither an array nor an
  object keyed by whole-number indexes. Send an array, or an object keyed 0, 1, 2 and so on.`
- **SPEC-P5.10** [core] A finished SearchBuilder criterion with `type` `array` on `origData` `colour` (`=` `red`,
  `!=` `red`, `contains` `red`, `without` `red`, `between` and `!between` `a` `b`, `null` and `!null` with no value),
  at the top level and in a nested group, as JSON and as a form, raises `MalformedRequestError` naming `searchBuilder`
  with the message `Invalid searchBuilder parameter: a SearchBuilder condition is on a column of SearchBuilder's array
  type, which the server does not answer. Set the column's searchBuilderType to the type the server declares for it,
  such as string, or remove the condition.`, which holds nothing the client sent. `without` `red` with `type` `string`
  raises `MalformedRequestError` naming `searchBuilder` without that message (PRD-P6).
- **SPEC-P5.11** [all] An unfinished criterion with `type` `array` on `colour`, as JSON and as a form: no condition,
  the condition `''` or `undefined`, no `origData`, `=` or `without` with no value, `=` with the value `''`, and
  `between` on `price` with one value → every row, as without it (PRD-F30).
- **SPEC-P6.1** [core] A decoded JSON list of objects or of numbers (`[{"draw": 1}]`, `[1]`) → `MalformedRequestError`
  (a list of key-value pairs is valid, PRD-P1); `columns` as text → `MalformedRequestError`;
  `columns[0][searchable]` as an object → `MalformedRequestError`; `columns[0][data]` JSON `null` parses (PRD-P21).
- **SPEC-P6.2** [core] Flat keys `columns[0][data]` and `columns.0.data` with different values →
  `MalformedRequestError`; `columns[0]` and `columns[2]` with no `columns[1]` → `MalformedRequestError`.
- **SPEC-P6.3** [core] A flat value that is a dict, or a flat key that is not text (an int key in the mapping), →
  `MalformedRequestError`.
- **SPEC-P6.4** [core] A SearchBuilder condition `without` or `regex` → `MalformedRequestError`.
- **SPEC-P6.5** [core] `order[0][dir]` other than exactly `asc` or `desc` (`up`, `ASC`, or empty) →
  `MalformedRequestError` (the reviewer's decision of 2026-11-20 in `README.md`).
- **SPEC-P6.6** [core] A SearchBuilder group whose `logic` is neither `AND` nor `OR` (for example `XOR`) →
  `MalformedRequestError` with the message `Invalid searchBuilder parameter.`: ColumnControl's `logic` is a field of its
  own, so its refusal texts leave this one unchanged.
- **SPEC-P6.7** [core] A SearchBuilder node, at the top or among a group's `criteria`, that holds a group's key
  (`criteria` or `logic`) and a criterion's (`condition`, `data`, `origData`, `type` or `value`) →
  `MalformedRequestError`, whose message names the two kinds of keys and says to send one; before, it was read as a
  group and its condition dropped. A group of only `criteria` and `logic`, and a criterion of only its own keys, parse
  as before.
- **SPEC-P7.1** [core] On a request whose only column is `columns[0]`, a flat key at the next free index in a bad
  form, where a lenient parser would read it as column 1, → `MalformedRequestError`: `columns[01][data]` and
  `columns[١][data]` (U+0661, an Arabic-Indic one). So do `columns[1234567890][data]` (10 digits),
  `columns[<5000 ASCII digits>][data]` (a `MalformedRequestError`, not a `ValueError` from converting the index),
  `columns[0.x][data]`, `columns[0]x` and `columns[0][data][]x`.
- **SPEC-P7.2** [core] `columns[0][search][multi_values][]` repeated appends its values; `columns[][data]` (`[]` in
  place of an index) → `MalformedRequestError`.
- **SPEC-P7.3** [core] The first segment under `searchPanes` is a column's `data` as sent (PRD-F47): with
  `columns[0][data]` `user.name`, `searchPanes[user.name][0]=ann` and `searchPanes[user.name][]=ann` parse, and so do
  `searchPanes[1][0]=ann` and `searchPanes[0][]=ann` with columns of `data` `0` and `1`, each with
  `searchPanes_null[...]` and `searchPanesLast` as SearchPanes sends them, to what the JSON spelling parses to
  (`{"user.name": {"0": "ann"}}` or `{"user.name": ["ann"]}`). A `[` or `]` inside that segment
  (`searchPanes[a[b]][0]`, `searchPanes[a]b][0]`) → `MalformedRequestError`; below it a leading zero (`[01]`), ten
  digits and a gap (`[1]` with no `[0]`), and a dotted level (`[a.b]`), are refused as before, and so is a dotted or
  numeric segment under any other key (`searchPanes_options[a.b]`, `columns[0][user.name]`, `order[0][user.name]`,
  `searchBuilder[criteria][0][user.name]`).
- **SPEC-P8.1** [core] `draw`, `start`, `length` and `order[0][column]` as the form text `1.0`, ` 1`, `+1`, `1e0`, `abc`
  or empty, or as `U+0661` (an Arabic-Indic digit one), as the JSON number `1.0` or `1.5`, → `MalformedRequestError`
  naming that parameter.
- **SPEC-P8.3** [core] The same four as the JSON integer 1, as the form text `1`, and as the form text `01`, parse.
- **SPEC-P8.2** [core] The JSON boolean `true` as `draw`, `start`, `length` or `order[0][column]`, and `false` as
  `start`, → `MalformedRequestError` naming that parameter (read as integers they would be 1 and 0).
- **SPEC-P9.1** [core] `start` `-1` → `MalformedRequestError`; `start` `0` parses.
- **SPEC-P9.2** [core] `draw` `-1` → `MalformedRequestError`; `draw` `0` parses.
- **SPEC-P10.1** [core] `start` 9007199254740991 parses; 9007199254740992 → `MalformedRequestError`.
- **SPEC-P10.2** [core] `draw` 2147483647 parses; 2147483648 → `MalformedRequestError`.
- **SPEC-P11.1** [core] A lone surrogate U+D800 in `search[value]` (the JSON escape `\ud800`) or in a column's
  `data` → `MalformedRequestError`.
- **SPEC-P11.2** [core] A valid surrogate pair in `search[value]` (the JSON escape `\ud83d\ude00`) is read as the one
  character U+1F600; the request parses.
- **SPEC-P11.3** [core] A lone surrogate U+D800 in a column search value, in a SearchBuilder criterion's value and in a
  `multi_values` entry → `MalformedRequestError`.
- **SPEC-P12.1** [core] For `columns[0][searchable]` sent with the value `MARKER_V`, once under the bracket key
  `columns[0][searchable]` and once under the dotted key `columns.0.searchable`, the `MalformedRequestError` message
  names the parameter `columns` and contains neither `MARKER_V` nor either form of the key; an `order` index outside the
  columns names `order`.
- **SPEC-P12.2** [core] The `MalformedRequestError` message of a refused number, boolean, `dir` or `data` names the
  parameter and says what to send: `Invalid draw parameter: send a whole number, as DataTables does.`, `Invalid start
  parameter: send a whole number from 0 to 9007199254740991.`, `Invalid columns parameter: searchable must be true or
  false.` (`orderable`, `regex`, and for `data` text, a whole number, an object or null), `Invalid order parameter:
  dir must be asc or desc.`; a SearchBuilder criterion's `data` that is no text says `Invalid searchBuilder parameter:
  data must be text.`; an order index outside the columns says it must name one of the request's columns. A
  field is named only from the protocol's own, never a client's key, and the value is never shown.
- **SPEC-P12.3** [core] Of two refusals in one request, `parse_request` names the earlier check's parameter: a
  field's own refusal (`columns[0][searchable]` `yes`) before an `order` index outside the columns and before `length`
  5000; that `order` index before `length` 5000.
- **SPEC-P13.1** [core] `length` 1 and 1000 parse; 0, -2 and 1001 → `MalformedRequestError`; with the maximum set to 50,
  51 → `MalformedRequestError`, whose message is `Invalid length parameter: at most 50 rows per request.`
- **SPEC-P13.2** [core] `DTParams.model_validate` reads `length` 1000 and refuses 1001 with a `ValidationError` whose
  message is `Invalid length parameter: at most 1000 rows per request.`, with no context and with a context of the
  app's own: `{"max_length": 50}`, `{"max_length": 5000}` or a text.
- **SPEC-P13.3** [FastAPI] A route that takes `params: DTParams` as its JSON body answers `length` 1001, and an
  `order` index 1 on a request of one column, with FastAPI's own HTTP 422, whose one error has `loc` `["body"]` and
  the message `parse_request` gives.
- **SPEC-P13.4** [core] A `DTParams` that `parse_request` read with `length` 5000 and the maximum 10000 keeps
  `length` 5000 as a field of an app's model and through `DTParams.model_validate`; its `model_dump`, validated
  anew, → `ValidationError` of type `page_too_long`.
- **SPEC-P13.5** [FastAPI] `length` 1001 through `DataTablesParams`, with `draw` 6 → HTTP 422 whose `detail` is
  `{"message": "Invalid length parameter: at most 1000 rows per request.", "event": "datatables_length_refused",
  "parameter": "length", "draw": 6}`.
- **SPEC-P13.6** [core] `parse_request` with `max_length` 0 or -1 → `ValueError`, and with `True`, 1.5, `"1000"` or
  `None` → `TypeError`, each saying `max_length must be a whole number of at least 1`, none a `MalformedRequestError`,
  and nothing is logged.
- **SPEC-P13.7** [core] `length` -1 (all rows) parses, as the JSON number and as the form's text `-1`; 0 and -2 →
  `MalformedRequestError` whose message is
  `Invalid length parameter: send -1 for all rows, or a whole number from 1 to 2147483647.`
- **SPEC-P13.8** [OS] Recording: a `DTParams` validated without `parse_request`, with `length` -1, is held to the
  default maximum: a filtered count of 1000 → one search of `size` 1000; of 1001 → `page_out_of_range` and no search,
  its message naming the maximum as `at most 1,000 match`, with the thousands separator.
- **SPEC-P13.9** [SQL] `length` -1 that `parse_request` read with `max_length` 4, over 5 rows, passed as the instance
  through `DTParams.model_validate` and through a field of an app's model (both return it as it is) →
  `page_out_of_range` naming 4: the maximum it was read with stays, where the default 1000 would answer the rows.
- **SPEC-P13.10** [core] A request that sends a `max_length` of its own (5000), as JSON and as a form, read by
  `parse_request` with the maximum 10 → its `max_length` is 10, and `length` 11 → `MalformedRequestError`: a client
  cannot raise its own ceiling.
- **SPEC-P13.11** [core] The same request read with `max_length` 50 and with the default → not equal; read twice with
  50 → equal.
- **SPEC-P13.12** [FastAPI] A route whose parameter is `Annotated[DTParams, Depends(datatables_request_parser(
  max_length=5000))]` answers `length` 5000, as JSON and as a form, with `params.max_length` 5000; `length` 5001 with
  `draw` 6 → HTTP 422 whose `detail` is `{"message": "Invalid length parameter: at most 5000 rows per request.",
  "draw": 6}`. A route on `DataTablesParams` in the same app still refuses 1001.
- **SPEC-P13.13** [FastAPI] `datatables_request_parser` with `max_length` 0 → `ValueError`, and with `True` or
  `"5000"` → `TypeError`, each saying `max_length must be a whole number of at least 1`, raised by the call itself,
  before any route is declared or request read.
- **SPEC-P14.1** [core] `columns[0][searchable]`, `columns[0][orderable]`, `columns[0][search][regex]` and
  `search[regex]` as the JSON booleans, and as the text `true` and `false` (form and JSON), read as `True` and
  `False`; as `"yes"`, `"True"`, `"TRUE"`, `"on"`, `"1"`, the empty text, the JSON integers 0, 1 and 2, or `null`, →
  `MalformedRequestError` (naming `columns`, or `search` for the global `regex`).
- **SPEC-P15.1** [all] A column with `data` `name` and an empty `name` is the declared column `name`: a column search
  `pear` on it → rows 2.
- **SPEC-P15.2** [all] A request column is the declared column that its `name` names, or else the one its `data`
  names, compared exactly: another case (`Name`), a space after it (`name `), or the source field of a renamed column
  name no declared column, so a column search with a value on each → errorCode `invalid_filter`. With `name` `price`
  and `data` `id`, the column is `price`: an order asc on it → rows 4, 1, 3, 2.
- **SPEC-P15.3** [all] A column with `data` `price` and `name` `cost` (undeclared), one with `data` `id` and `name`
  `price`, and one with `data` `cost` and `name` `price`, each on a page with `id`, are each `price`: an order asc on
  it → rows 4, 1, 3, 2; a column search, the global search, a ColumnControl `equal` and a SearchBuilder criterion
  whose `origData` is the column's `data` (PRD-D6) each answer as on `price` itself; each row holds `price`.
- **SPEC-P15.4** [all] A column with `data` `cost` and `name` `costs`, neither declared: an order the request marks
  orderable, a column search with a value, a ColumnControl search and a SearchBuilder criterion whose `origData` is
  `cost` → errorCode `invalid_filter`; the global search leaves the column out (PRD-D6).
- **SPEC-P16.1** [all] `order[0][column]` 3 with `order[0][name]` `id`, on a request whose column 3 is `price`,
  orders by `price`: asc → rows 4, 1, 3, 2 (the index decides).
- **SPEC-P17.1** [core] `parse_request` returns a `DTParams` whose columns are `DTColumn`, orders `DTOrder`, search a
  `Search`, and SearchBuilder a tree of `BuilderGroup` and `BuilderCriterion`.
- **SPEC-P18.1** [all] A column whose `data` is `{"_": "name", "sort": "name"}` and `name` `name` is the declared
  column `name` (a column search `pear` on it → rows 2); with an empty `name` it is nameless (PRD-P21), so a column
  search `pear` on it → errorCode `invalid_filter`.
- **SPEC-P19.1** [core] An empty request, and a DataTables 1.9 request (`sEcho`, `sSearch`, `iDisplayStart`), →
  `MalformedRequestError`.
- **SPEC-P18.2** [core] A column whose `data` is `{"_": "x", "display": "y"}`, as JSON and as `columns[0][data][_]`,
  parses; its `data` is empty text, and its key is its `name` (empty when it has none).
- **SPEC-P20.1** [core] `columns[0][data]` as the JSON integer 0 parses to a column whose `data` is `"0"`.
- **SPEC-P20.2** [all] With `Column('0', field='id', type='number')` declared and `columns[0][data]` the JSON
  integer 0: a column search `3` on it → rows 3.
- **SPEC-P20.3** [core] A JSON whole number as a SearchBuilder criterion's `origData` and as `searchPanesLast` is read
  as its decimal text, as `columns[i][data]` is: `"origData": 1` parses as `"1"` and `"searchPanesLast": 1` as `"1"`;
  a boolean (`true`, `false`) and a fraction (`1.5`) there → `MalformedRequestError` naming `searchBuilder` or
  `searchPanesLast`. A finished criterion of the `array` type whose `origData` is `0` or `"0"` is refused as
  `SPEC-P5.10` says.
- **SPEC-P21.1** [all] A nameless column (`data` null, empty `name`) first, with DataTables' default order on column
  0 and a global search `red` → rows 1, 2, 4, no error.
- **SPEC-P21.2** [all] A column with `data` `function` and an empty `name` is nameless: an order on it is skipped
  (rows 1, 2, 3, 4); with `Column('function', field='id', type='number')` declared, it is that column: an order
  desc on it → rows 4, 3, 2, 1.
- **SPEC-P21.3** [all] A column search with value `x` on a nameless column → errorCode `invalid_filter`.
