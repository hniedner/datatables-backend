# What the library answers of DataTables

Every part of DataTables 2 and 3, and of its official extensions, that the server sees under `serverSide: true`, and
what the library does with it. "Answered" means the server reads it and the answer means what DataTables' client
means, except where [section 5 of the PRD](PRD.md#5-stated-differences) says. "Refused" means the request is answered
with an error. "Ignored" means it is read past. Each row names the requirement that decides it, in
[docs/PRD.md](PRD.md). A row marked *open* has an issue that decides it.

The sources are DataTables 3.1.6 and 2.3.8, SearchBuilder 2.1.1 and 1.8.4, SearchPanes 3.0.1, ColumnControl 2.1.3 and
1.2.1, Scroller 3.1.1, Select 4.1.1 and RowGroup 2.1.1, read in their published files. How the table was made is in
[decision 016](decisions/016-the-datatables-coverage-table.md).

## Frontends

Any client that sends DataTables' server-side request, the protocol of DataTables 1.10 and later, is answered:

| Frontend | Status |
|---|---|
| [DataTables](https://datatables.net) 3 (without jQuery) and 2 (with jQuery), and its ColumnControl, SearchBuilder and SearchPanes extensions | Tested: the requests the example's pages send |
| [SvelteDT](https://github.com/hniedner/sveltedt), a data table for Svelte 5 (npm [`@coding_doc/sveltedt`](https://www.npmjs.com/package/@coding_doc/sveltedt), before its 1.0) | Tested: the requests its connection helper sends, in each of its forms |
| DataTables' components for [React](https://datatables.net/manual/components/react) and [Vue](https://github.com/DataTables/Vue), and [angular-datatables](https://github.com/l-lin/angular-datatables) | Each runs DataTables itself, so it sends the same request; not tested on its own |

The versions tested:

| Frontend | Versions CI runs |
|---|---|
| DataTables 3.1.6 | ColumnControl 2.1.3, Select 4.1.1, SearchPanes 3.0.1, DateTime 2.2.0, SearchBuilder 2.1.1 |
| DataTables 2.3.8 | jQuery 4.1.0, ColumnControl 1.2.1, Select 3.1.3, SearchPanes 2.3.5, DateTime 1.6.3, SearchBuilder 1.8.4 |
| SvelteDT | The 14 requests of its connection helper's contract, each as a bracketed form, a dotted form and JSON, on SQLite and OpenSearch |

The DataTables versions are tested through the requests each page of the
[example](https://github.com/hniedner/datatables-backend/tree/main/examples) sends, captured in jsdom. DataTables 1.10
and later send the same protocol, but 1.x is not tested. The current major and the one before it are tested, and a
major leaves once SpryMedia stops releasing it.

## The request

| What DataTables sends | Library | Decided by |
| --- | --- | --- |
| `draw` | Answered, echoed | PRD-P8, PRD-P9, PRD-P10, PRD-R6 |
| `start` | Answered | PRD-P8 to PRD-P10, PRD-C3 |
| `length` from 1 | Answered up to `max_length` (default 1000) | PRD-P13 |
| `length=-1`, sent whenever paging is off and for an "All" menu entry | Answered when the rows fit under `max_length`; refused with `page_out_of_range` and the counts otherwise | PRD-P13, PRD-C12, decision 015 |
| `search[value]` | Answered as a smart search | PRD-F1, PRD-F3 to PRD-F8, PRD-F14, PRD-F15 |
| `search[regex]` | Refused for text that holds a word | PRD-F18 |
| `columns[i][search][regex]` | The categorical forms answered; any other regex refused | PRD-F16 to PRD-F19 |
| The search options `smart`, `caseInsensitive`, `boundary`, `exact` | Never sent: DataTables applies them in the browser only, so the server answers a smart, case-insensitive search (section 5) | PRD-F1, PRD-F2, PRD-F9 |
| `columns[i][data]`, `columns[i][name]` | Answered; a declared `name` wins, else `data` | PRD-P15, PRD-P18, PRD-P20, PRD-P21, PRD-D1 |
| `columns[i][searchable]`, `columns[i][orderable]` | Read; both sides decide: the global search skips a column either side marks unsearchable, and a column search or an order follows the server's declaration | PRD-P14, PRD-F41, PRD-O1 |
| `columns[i][search][value]` | Answered as a smart search in that column | PRD-F2, PRD-F12 |
| `order[i][column]`, `order[i][dir]`, `order[i][name]` | Answered; the index decides | PRD-P16, PRD-O1 to PRD-O8 |
| `ajax.submitAs: 'json'` | Answered | PRD-P1, PRD-A9 |
| Keys an app adds through `ajax.data`, DataTables' cache-buster `_` | Ignored | PRD-P3, PRD-P4 |
| Fixed searches: `search[fixed]`, `columns[i][search][fixed]` | Answered as one more global search or search in that column, ANDed; a function term is refused | PRD-F46 |
| Grouped searches (DataTables 3): `search[groups]`, `search[groupsFixed]` | Answered as one more global search over the group's columns, ANDed; a function term is refused | PRD-F46 |
| A DataTables 1.9 request (`sEcho`, ...) | Refused | PRD-P19 |

## The answer

| What DataTables reads | Library | Decided by |
| --- | --- | --- |
| `draw`, `recordsTotal`, `recordsFiltered`, `data` | Answered | PRD-C1, PRD-C2, PRD-R1, PRD-R5, PRD-R6 |
| `error` | A user error, at HTTP 200, with `errorCode` beside it | PRD-E1, PRD-E2, PRD-A11, PRD-R5 |
| `DT_RowId`, `DT_RowData` | Through the `row_id` and `row_data` hooks of `RowHooks` | PRD-R3, PRD-R4 |
| `DT_RowClass`, `DT_RowAttr` | Through the `shape` hook, which returns the row the client receives | PRD-R2 |
| `columnControl`, `searchBuilder` | The option lists of the columns declared `options=True`: ColumnControl's on every answer, SearchBuilder's with `searchbuilder_options=True` | PRD-R5, PRD-R8 |
| `searchPanes` | The option lists of the columns declared `options=True`, when the request asks for them | PRD-R5, PRD-R8 |

## Extensions

| Extension and what it sends or reads | Library | Decided by |
| --- | --- | --- |
| SearchBuilder: the `searchBuilder` tree (`logic`, `criteria`, `condition`, `data`, `origData`, `type`, `value`) | Answered by the column's declared type; the client's `type` never changes it, and its `array` type is refused | PRD-F27, PRD-F28, PRD-F30, PRD-F36 to PRD-F38, PRD-D7 |
| SearchBuilder: string, number and date conditions (moment and luxon included) | Answered; a date also takes `contains`, which SearchBuilder does not send | PRD-F21, PRD-F22, PRD-F27 |
| SearchBuilder: array conditions | Refused once finished, with the fix: give the column the `searchBuilderType` of its declared type; an unfinished one adds nothing | PRD-P5, PRD-D7, PRD-F30, section 3 |
| SearchBuilder: `searchBuilder.options` in the answer, the `=` select lists | Sent for the columns declared `options=True` when the table is built with `searchbuilder_options=True`; without them `=` and `!=` take typed text, which is answered | PRD-R8, decisions 017 and 023 |
| SearchPanes: `searchPanes[col][i]` | Answered: the values of a pane joined by OR, compared as the database compares them, panes by AND | PRD-F47, PRD-F38 |
| SearchPanes: `searchPanes_null` | Not read: the value decides | PRD-F47 |
| SearchPanes: `searchPanesLast` | Read as text: names the pane whose own selection its list's counts leave out; never changes the rows | PRD-F47, PRD-R8 |
| SearchPanes: `searchPanes_options` | Asks for the option lists; `cascadePanes` or `viewTotal` set also asks for the counts under the whole request | PRD-F47, PRD-R8, decision 022 |
| SearchPanes: `searchPanes.options` in the answer | Produced for the columns declared `options=True`, whole or not at all; the label HTML-escaped | PRD-R8, decision 020 |
| ColumnControl: text, number and date searches | Answered; a date by whole day, and a `mask` without the year, month or day refused | PRD-F45, PRD-F21 |
| ColumnControl: the list (`searchList`) | Answered as a list of values | PRD-F45, PRD-F38 |
| ColumnControl: the list's options in the answer | Sent on every answer, a refused one included, for the columns declared `options=True` | PRD-R8, decisions 007 and 023 |
| Scroller | Answered: it pages with `start` and `length` | PRD-C3, PRD-C10 |
| StateSave | Answered: a restored state arrives as ordinary parameters | - |
| ColReorder | Answered: columns are matched by name | PRD-D1 |
| Buttons' export of every row | Not the library's: DataTables defines no server-side export | Section 3 |
| Editor, RowReorder | Not the library's: they write | Section 3 |
| Select, RowGroup, Responsive, FixedHeader, FixedColumns, KeyTable, AutoFill, DateTime | No server-side part | - |
