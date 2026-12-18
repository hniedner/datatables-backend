# Example: FastAPI on SQLite with a page per DataTables major and extension

A small application that answers the same table, on invented data, to a page per DataTables major (3 and 2) and
extension: ColumnControl, SearchPanes and SearchBuilder, each extension through a route of its own. It uses the public
API only and the patterns of the project README and [docs/usage.md](../docs/usage.md). Nothing in `examples/` ships in
the wheel or the sdist.

The current DataTables major and the one before it each get a page per extension; a major leaves once SpryMedia stops
releasing it. The two pages of an extension hold the same table, the same controls and the same script; only the pinned
files differ, and on the ColumnControl pages the sort marks' CSS (DataTables 2 has no CSS variables for its arrows).

| File | What it is |
|---|---|
| `example_app.py` | The FastAPI application: 120 seeded rows in an in-memory SQLite database, `GET /` for the index, a `GET` for each page, and a route per extension, described in FastAPI's OpenAPI page at `GET /docs`: `POST /items/table` for the ColumnControl pages, `POST /items/panes` (colour and status declared `options=True`) for the SearchPanes pages, `POST /items/builder` (colour, size and status declared `options=True`, the table built with `searchbuilder_options=True`) for the SearchBuilder pages |
| `index.html` | A link to each page |
| `dt2.html` | The DataTables 2 page: as `dt3.html`, with jQuery 4.1.0, DataTables 2.3.8 and ColumnControl 1.2.1 (ColumnControl 2 needs DataTables 3) |
| `dt3.html` | The DataTables 3 page: DataTables 3.1.8 and ColumnControl 2.1.3 from jsDelivr, server-side processing, the global search, a column filter (the colour select) and a ColumnControl list on `status`, and multi-column ordering by Shift+click with each sorted column's place shown beside its arrow and spoken to a screen reader |
| `dt3_panes.html`, `dt2_panes.html` (`GET /dt3/panes/`, `GET /dt2/panes/`) | The SearchPanes pages: a pane for Colour and one for Status, with `viewTotal`, on Select 4.1.1 and SearchPanes 3.0.1 (DataTables 3) or Select 3.1.3 and SearchPanes 2.3.5 (DataTables 2) |
| `dt3_builder.html`, `dt2_builder.html` (`GET /dt3/builder/`, `GET /dt2/builder/`) | The SearchBuilder pages: Colour, Size, Added and Status in the builder, on DateTime 2.2.0 and SearchBuilder 2.1.1 (DataTables 3) or DateTime 1.6.3 and SearchBuilder 1.8.4 (DataTables 2); SearchBuilder needs DateTime for a date column |
| `test_example_app.py` | Starts the application with FastAPI's `TestClient` and replays the requests the pages send |
| `page_requests_dt3.json`, `page_requests_dt2.json` | Four requests as each ColumnControl page's DataTables sent them, captured in jsdom (the fourth after a click on Colour and two Shift+clicks on Size), with the versions, the date and the gestures; the test pins its one builder to both, so the two majors send the same requests |
| `page_requests_<major>_panes.json`, `page_requests_<major>_builder.json` | The requests each SearchPanes and SearchBuilder page sent in jsdom, answered by this application, with the versions, the date and the gestures; the test pins a builder per extension to both majors' captures. The two majors send the same SearchPanes requests; SearchBuilder 2.1.1 also sends each criterion's unset second value as the text `undefined` |

## Run it

From the repository root:

```sh
uv sync
uv run --with uvicorn uvicorn example_app:app --app-dir examples
```

Then open <http://127.0.0.1:8000/> and follow a link. Each page loads its scripts from a CDN, so it needs the network.

`--with uvicorn` installs the server into a temporary environment: no ASGI server is in `pyproject.toml` or the
lockfile, and this changes neither. The pages are **not** run in CI (there is no browser there); `uv run pytest`
runs `test_example_app.py` with the other tests.

What it does not show: the application runs from the source tree, not a released version, on 120 SQLite rows; it has
no OpenSearch table (that would need a server to run). The SearchPanes pages use the default mode with `viewTotal`,
not `cascadePanes`, and the SearchBuilder pages no nested group; docs/usage.md describes both.

## The CDN files

Pinned, from jsDelivr, each with the SRI hash of the file the npm package holds (`integrity` in the page, FETCHED and
hashed 2026-11-24 for `dt3.html`, 2026-11-29 for `dt2.html` and 2026-11-30 for the SearchPanes and SearchBuilder pages,
and 2026-12-18 for DataTables 3.1.8; each file equals the member of the npm tarball, whose integrity equals the
registry's):

| Page | Package | File |
|---|---|---|
| `dt3.html` | `datatables.net@3.1.8` | `js/dataTables.js` |
| `dt3.html` | `datatables.net-columncontrol@2.1.3` | `js/dataTables.columnControl.js` |
| `dt3.html` | `datatables.net-dt@3.1.8` | `css/dataTables.dataTables.css` |
| `dt3.html` | `datatables.net-columncontrol-dt@2.1.3` | `css/columnControl.dataTables.css` |
| `dt2.html` | `jquery@4.1.0` | `dist/jquery.js` |
| `dt2.html` | `datatables.net@2.3.8` | `js/dataTables.js` |
| `dt2.html` | `datatables.net-columncontrol@1.2.1` | `js/dataTables.columnControl.js` |
| `dt2.html` | `datatables.net-dt@2.3.8` | `css/dataTables.dataTables.css` |
| `dt2.html` | `datatables.net-columncontrol-dt@1.2.1` | `css/columnControl.dataTables.css` |
| `dt3_panes.html` | `datatables.net@3.1.8`, `datatables.net-dt@3.1.8` | as `dt3.html` |
| `dt3_panes.html` | `datatables.net-select@4.1.1` | `js/dataTables.select.js` |
| `dt3_panes.html` | `datatables.net-searchpanes@3.0.1` | `js/dataTables.searchPanes.js` |
| `dt3_panes.html` | `datatables.net-select-dt@4.1.1` | `css/select.dataTables.css` |
| `dt3_panes.html` | `datatables.net-searchpanes-dt@3.0.1` | `css/searchPanes.dataTables.css` |
| `dt2_panes.html` | `jquery@4.1.0`, `datatables.net@2.3.8`, `datatables.net-dt@2.3.8` | as `dt2.html` |
| `dt2_panes.html` | `datatables.net-select@3.1.3` | `js/dataTables.select.js` |
| `dt2_panes.html` | `datatables.net-searchpanes@2.3.5` | `js/dataTables.searchPanes.js` |
| `dt2_panes.html` | `datatables.net-select-dt@3.1.3` | `css/select.dataTables.css` |
| `dt2_panes.html` | `datatables.net-searchpanes-dt@2.3.5` | `css/searchPanes.dataTables.css` |
| `dt3_builder.html` | `datatables.net@3.1.8`, `datatables.net-dt@3.1.8` | as `dt3.html` |
| `dt3_builder.html` | `datatables.net-datetime@2.2.0` | `dist/dataTables.dateTime.js`, `dist/dataTables.dateTime.css` |
| `dt3_builder.html` | `datatables.net-searchbuilder@2.1.1` | `js/dataTables.searchBuilder.js` |
| `dt3_builder.html` | `datatables.net-searchbuilder-dt@2.1.1` | `css/searchBuilder.dataTables.css` |
| `dt2_builder.html` | `jquery@4.1.0`, `datatables.net@2.3.8`, `datatables.net-dt@2.3.8` | as `dt2.html` |
| `dt2_builder.html` | `datatables.net-datetime@1.6.3` | `dist/dataTables.dateTime.js`, `dist/dataTables.dateTime.css` |
| `dt2_builder.html` | `datatables.net-searchbuilder@1.8.4` | `js/dataTables.searchBuilder.js` |
| `dt2_builder.html` | `datatables.net-searchbuilder-dt@1.8.4` | `css/searchBuilder.dataTables.css` |

Each extension's release is the newest that asks for the page's DataTables major. DataTables 3 needs no jQuery;
DataTables 2 does. To move a page to another version, fetch its files, compute
`openssl dgst -sha384 -binary FILE | openssl base64 -A`, change the URLs and hashes, renew that page's capture (`page_requests_<major>[_panes|_builder].json`)
(the test says if the wire form moved, or if the two majors no longer send the same requests), and run the check by
hand below on that page. Each page adds one hand check to every pin change, which is why only two majors get a page.

## Check the page by hand

On each ColumnControl page (`/dt3/` and `/dt2/`):

1. Run it as above, open the page with the browser's developer tools (Console and Network) open.
2. On load: "Showing 1 to 10 of 120 entries", no error in the Console (no integrity, CORS or "DataTable is not defined"
   message), and a `POST /items/table` with a form payload in the Network tab (`?_=...` after it on DataTables 3).
3. Type `amber` in Search: the count drops to 12. Choose the colour `red`: it drops again. Open the Status dropdown, which
   lists Open and Closed; tick Open: only open rows remain; untick it.
4. Type seventeen one-letter words in Search: a message appears under "Items" (`#items-error`) and no `alert()` opens.
5. Sort by several columns. Click Colour: the rows are blue first, with no number by the arrows. Shift+click Size: a 1
   by Colour and a 2 by Size, one accent-coloured arrow each, and the request holds `order[1][column]=3`. Shift+click
   Size again: its arrow points down, the first rows read sizes 99, 95, 91 and the ids 3 and 103 follow each other.
   A third Shift+click on Size removes it, and both numbers go. Tab to Size's arrows and press Shift+Enter: it comes
   back as 2. A click on Label, without Shift, sorts by Label alone.
6. Stop the server and click a header: the message under "Items" says the server did not answer. Start it again and
   click a header: the message goes.

On each SearchPanes page (`/dt3/panes/` and `/dt2/panes/`), with the developer tools open:

1. On load: "Showing 1 to 10 of 120 entries", no error in the Console, a `POST /items/panes` in the Network tab, and two
   panes: Colour lists blue, green, red and yellow with 30 each, Status closed 40 and open 80.
2. Click red: 30 entries; Status shows closed 10 (40) and open 20 (80). Ctrl+click (Cmd+click on a Mac) blue: 60
   entries, closed 20 (40) and open 40 (80).
3. Click open in Status: 40 entries; Colour shows blue 20 (30), red 20 (30), green 0 (30) and yellow 0 (30), so the
   values of the pane changed last keep the counts under the other panes' selections.
4. Clear the panes ("Clear All"): 120 entries again.

On each SearchBuilder page (`/dt3/builder/` and `/dt2/builder/`), with the developer tools open:

1. On load: "Showing 1 to 10 of 120 entries", no error in the Console, a `POST /items/builder` in the Network tab.
2. Add Condition, pick Colour, Equals: the value is a select of blue, green, red and yellow. Pick red: 30 entries.
3. Add Condition, Size, Greater Than, type 50: 14 entries. Add Condition, Added, Before, pick 2026-06-01 in the
   calendar (or type it): 7 entries.
4. Click "And" to make it "Or": 101 entries. Clear All: 120 entries.

## Sorting by several columns

DataTables adds a column to the order on Shift+click (or Shift+Enter on its arrows), cycles it ascending, descending,
removed, and sends one `order[i]` entry per column. The page starts sorted by Id, which is unique, so a Shift+click on
top of that initial order changes no row: the rank numbers show why (Id is 1, the column you added is 2). Click a
header without Shift to start again from that column.

The numbers beside the arrows are drawn by the page, for the eyes only; each header also carries a visually hidden
text, as its tooltip and as the `aria-describedby` of its arrows, that says its state and place ("sorted ascending,
priority 2. Shift+click or Shift+Enter adds this column to the sort."). DataTables itself sets `aria-sort` on the first
sorted column only. Neither page's own script is run by `uv run pytest` (no browser and no node in CI): in jsdom, on
2026-11-29 (DataTables 3.1.6 and 2.3.8), both pages showed the same ranks and texts after a click on Colour and two
Shift+clicks on Size, as `dt3.html` did again on 3.1.8 on 2026-12-18, and step 5 above is the check by hand (where the
arrows' colour and the numbers' places can be seen).

ColumnControl's own `order` button needs `ordering: { handler: false }` on the table (its documentation says so):
with DataTables' header click still on, one click on the button orders twice. Both pages keep the header click.
