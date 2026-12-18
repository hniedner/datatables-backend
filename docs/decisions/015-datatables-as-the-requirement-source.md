# 015: DataTables as the requirement source

This is the record of the audit that checked every PRD statement citing SvelteDT against jQuery DataTables (issue
#312). Nothing here is a requirement; the PRD changes it led to are cited by requirement.

## What was decided, and by whom

- jQuery DataTables is the requirement source, for this library and for SvelteDT. The library stays as true to
  DataTables as is sensible. SvelteDT may improve on it with additions that do not break it, and the library supports
  both frontends; where the two conflict, the library follows DataTables (owner, 2026-11-29).
- 1.0 does not wait on SvelteDT. Its recorded request fixtures become an added test once they exist (#48).
- Every requirement whose only reason was SvelteDT now gives a reason of its own or DataTables' (this audit).
- `length=-1`, which DataTables sends whenever paging is off and for an "All" entry in `lengthMenu`, is answered with
  every row when the rows fit under the configured maximum (`max_length`, default 1000), and refused with
  `page_out_of_range` and the real counts otherwise; it is never cut short, because with paging off the rows past a cut
  could not be reached (owner, 2026-11-29). It was built in #315, which changed PRD-P13; before it, PRD-P13 refused
  `-1`.
- LF, CR, U+2028 and U+2029 stay spaces in search text (PRD-F7). DataTables does this for the first three in the text it
  searches; U+2029 is Unicode's paragraph separator, the sibling of U+2028, so pasted text holding it means a word break
  (owner, 2026-11-29).
- A categorical filter stays an exact match. No substring mode is built (owner, 2026-11-29). If one is ever asked for,
  by an adopter whose multi-value substring filter a SearchBuilder OR group of `contains` does not serve, it is an
  opt-in per-column option, one mode per column, and never a new reading of the unanchored forms, which would change
  the answers existing clients get.

## Sources

READ means the source was read at the cited line: DataTables 3.1.6 and 2.3.8 `dataTables.mjs` from the npm registry
(line numbers below are 3.1.6's unless 2.3.8 is named), SvelteDT's `docs/PRD.md` and `docs/departures.md`, and the
captured DataTables requests in `examples/`. "MEASURED (model)" means a node 26 script that re-types DataTables 3.1.6's
normalisation, escaping, word split and regex building and runs them; it did not load DataTables' file in a browser.
INFERRED says from what.

## The audit

"Only" says whether SvelteDT was the statement's only reason.

| PRD statement | Only | What DataTables does | Change |
| --- | --- | --- | --- |
| Section 2: SvelteDT's local source "defines the search and order semantics" | yes | SvelteDT's PRD-B21 itself says order and search follow DataTables; the semantics are DataTables' client side | Owner's to word: DataTables' client defines them |
| Section 2: no SvelteDT-only parameter is required | - | The request is built in `ajaxParameters` (READ :5623-5685; 2.3.8 :4294-4349) | None |
| Goal 2: "the same as SvelteDT's local data source" | yes | Client-side smart search (READ :5896-5976) | Owner's to word: "the same as DataTables' client-side search" |
| PRD-P2: the helper sends the bracketed, dotted or JSON form | no | Bracketed by default (READ, the captures) | None |
| PRD-P9: SvelteDT starts `draw` at 1; DataTables INFERRED | partly | `drawCount: 0` (READ :12214), incremented before each request (:5607); 2.3.8 `iDraw: 0` (:12216), `++` (:4279); the dt3 capture's first `draw` is 1 | Reason cites DataTables, READ |
| PRD-P10: SvelteDT pages up to 2^53-1 | yes | `start` is `settings.displayStart`, a JavaScript number with no bound (READ :5658); exact up to 2^53-1 (INFERRED, a JavaScript number) | Reason cites DataTables |
| PRD-P13: SvelteDT pages at most 1000 rows | no | Default `lengthMenu` is `[10, 25, 50, 100]` (READ :12421); `length` is `-1` when paging is off (READ :5659; 2.3.8 :4334); the manual says `-1` means all records | Reason cites DataTables' menu; `-1` answered within the maximum (#315) |
| PRD-P16: DataTables 2 and SvelteDT send `order[i][name]` beside the index | no | DataTables 3 sends it too (READ :5651-5656, the dt3 capture); 2.3.8 :4326-4331 | Reason: DataTables 2 and 3 |
| PRD-F1: DataTables' smart search and SvelteDT | no | The row's searchable columns are joined and one smart regex tests them (READ :5884, :1038-1049, :6028) | None |
| PRD-F2: one syntax for both boxes, as in SvelteDT | yes | `column().search()` defaults to `smart: true` (READ :11061-11077, defaults :5094-5103; 2.3.8 :9652-9680) and runs the same `filterCreateSearch` (:5904-5971) | Reason cites DataTables |
| PRD-F7: LF, CR, U+2028, U+2029 as spaces, as SvelteDT | yes | The search text is split on U+0020 only (READ :5929); in the cell text LF, CR and U+2028 become spaces (:6983 via :3407-3411) and any left are removed (:6023); U+2029 is kept, and the smart regex's `.` does not match it (:5962-5971), so a search holding it finds nothing and a row holding it is never found by a smart search; a search holding LF never matches (MEASURED (model)) | Reason: DataTables' cell text, U+2029 its sibling; section 5 names the real difference |
| PRD-F14: SvelteDT's field allows 255 characters | yes, for 255 | The search box has no `maxlength` (READ :12071-12073) and the value is applied as typed (:12113-12127) | Reason of its own: OpenSearch's default `index.max_regex_length` (decision 001); section 5 says DataTables' client answers longer text |
| PRD-F15: SvelteDT refuses control characters at the field | no | No check in the search path (READ :12113-12127, :5904-5971) | Section 5 states the difference |
| PRD-F23: as SvelteDT's search text, every column as text | yes | Every searchable cell becomes a string: `null` gives `''`, otherwise `toString()` (READ :5999-6007), so "7" finds 17 (MEASURED (model)) | Reason cites DataTables |
| PRD-F35: the server and SvelteDT share DataTables' grammar | no | `word.length > 1` (READ :5953; 2.3.8 :4672) | None |
| PRD-O2: as SvelteDT sorts empty values first | no | An empty string sorts as `''` (READ :7121-7131), an empty number and an unparsable date as `-Infinity` (:6993-6995, :7229-7232): empty is first ascending | Reason cites DataTables |
| PRD-C1, PRD-C2: SvelteDT shows the totals | no | `recordsTotal` and `recordsFiltered` are read (READ :5712-5713) and the info line shows both (:11734) | None |
| PRD-C10: "Last page" is an ordinary press in SvelteDT's pager | yes | The default pager has First and Last buttons (READ :11757-11763, :11785-11797) | Reason cites DataTables |
| PRD-C12: SvelteDT's helper may or may not use the counts | no | An answer with `error` is logged (alert by default, READ :5517-5519, :8717); that it is still drawn with its counts (:5712-5713) is INFERRED from :5609-5611 | Reason cites DataTables, the drawing INFERRED |
| PRD-E2: SvelteDT can show the reason at the field | no | DataTables reads only `error` (READ :5517) and has no code field | None |
| Section 5: ICU collator order (SvelteDT) | yes | A string column sorts lowercased (READ :7121-7131); a column holding any text outside ASCII (detected at :7140-7150) uses `localeCompare` with the browser's locale, `numeric: true`, `ignorePunctuation: true` (READ :7095-7107, :7136-7158) | Entry names DataTables' client |
| Section 5: boolean, accents | no | `toString()` gives `true`/`false` (READ :6004-6006); NFD and U+0300-U+036F removed (READ :74-85, :5914, :6988) | None |
| Section 5: SvelteDT treats dotted and dotless i alike | yes | DataTables does not: `ışık` does not find `IŞIK`, `istanbul` finds `İstanbul` (MEASURED (model)) | Entry names DataTables' client |
| Section 5: categorical exact, "sides with SvelteDT (its PRD-B7)" | yes | With `smart: false` (a select filter's `column().search(v, true, false)`), a case-insensitive regex: `^a$` whole, `abc` and `a\|b` a substring (READ :5907, :5971); under the default `smart: true` a value holding a space is split into words (:5929, :5962-5968); SvelteDT's B7 covers the options offered, its exactness is in B21 | Reason of its own; only the unanchored forms differ |
| Section 5: hooked column, more than 16 words, more than 960 conditions | - | Substring match on the cell text (INFERRED from :5884, :5929-5971); no word cap (READ :5929-5960); no condition bound (INFERRED, none in :5880-5893) | Entries name DataTables' client |
| [Section 6](https://github.com/hniedner/datatables-backend/blob/v1.2.0/docs/PRD.md#6-release-criteria-for-10) criterion 4: SvelteDT's fixtures | yes | The repository holds requests captured from DataTables 3.1.6 and 2.3.8 (`examples/`); `examples/test_example_app.py` pins each to the example's request builder and answers the builder's requests through the example app | Owner's to word: the captured DataTables requests parse and are answered, which that test already proves |

## What stays open

- The dotted-i and LF results come from the node model, not DataTables in a browser; that a browser's
  case-insensitive regex treats these letters as node does is INFERRED.
- What DataTables 2 and 3 send for `column().search(value, {exact: true})` under server-side processing is not read; the
  coverage table (#313) records it.
