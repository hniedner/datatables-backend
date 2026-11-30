# 016: The DataTables coverage table

This is the record of how `docs/datatables-coverage.md` was made (issue #313). DataTables is the requirement source
(decision 015), so an adopter needs to see which of its server-side parts the library answers. Nothing here is a
requirement.

## How it was made

- Every part of the request DataTables 3.1.6 and 2.3.8 build (`ajaxParameters`, READ 3.1.6 `dataTables.mjs`
  :5623-5685; 2.3.8 :4294-4349) and of the answer they read (READ 3.1.6 :5695-5712, `error` at :5517, the `DT_Row*` keys at
  :6155-6169).
- Every official extension, read in its published file for what it sends in `preXhr` or reads from the answer:
  SearchBuilder 2.1.1 and 1.8.4, SearchPanes 3.0.1, ColumnControl 2.1.3 and 1.2.1, Scroller 3.1.1, Select 4.1.1 and
  RowGroup 2.1.1 (READ). Responsive, FixedHeader, FixedColumns, KeyTable, AutoFill and DateTime were not read; that
  they have no server-side part is INFERRED from their purpose, and Buttons' export of every row is INFERRED from
  `buttons.html5` having no server-side code. StateSave (a restored state is applied to the table before the
  ordinary request is built), ColReorder (it reorders the `columns` the request lists, which the library matches by
  name) and Editor and RowReorder (they write rows) were not read either; their rows are INFERRED from their manuals'
  descriptions.
- DataTables' server-side manual (READ, datatables.net/manual/server-side). The extensions' own server-side pages
  answered 404, so their rows rest on the source files.
- Each row names the requirement that decides it. A row that no requirement decides, or that is refused without a
  reason given against DataTables, became an issue.

## What it found

- The search options `exact`, `boundary`, `smart` and `caseInsensitive` never reach the server: DataTables sends the
  value and the `regex` flag and none of these options, and adds the anchors in the browser (READ 3.1.6 :5637-5648,
  :5660-5662, :5915-5916, :5961; 2.3.8 :4311-4313, :4626-4629). So a page's `column().search('red', {exact: true})` arrives as a plain search. This is now
  a stated difference in section 5 of the PRD.
- Regex search had only "a non-goal" as its reason; PRD-F18 now cites DataTables' manual, which leaves it to the
  server.
- `DT_RowClass` and `DT_RowAttr` are set through the `shape` hook; nothing new is needed.
- Undecided, or refused without a reason against DataTables, each now an issue on v0.7.0: fixed searches (#318),
  grouped searches (#319), SearchPanes (#320), SearchBuilder's `searchBuilder.options` (#321), SearchBuilder's array
  conditions (#322), ColumnControl's date control (#323). `length=-1` was decided before (#315, decision 015).

## What stays open

- How DataTables 2.3.8 sends a function or a `RegExp` as a search value: it hands the value to jQuery's `$.param`, and
  what that does with them is INFERRED from jQuery's behaviour. DataTables 3 sends a function as the text `function`
  (READ :5613-5614). Measured since for a fixed search on both majors: decision 018.
- Which SearchBuilder, SearchPanes, Scroller, Select and RowGroup releases pair with DataTables 2 was not checked: the
  releases read declare `datatables.net ^3.1` or check for version 3.1 (READ, the npm registry; `versionCheck('3.1')` in
  Scroller, Select and RowGroup), so their rows say nothing about the releases for DataTables 2. SearchBuilder 1.8.4 and
  ColumnControl 1.2.1 were read for DataTables 2.
