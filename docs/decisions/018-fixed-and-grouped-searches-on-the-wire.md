# 018: DataTables' fixed and grouped searches on the wire

This is the record of issues #318 and #319: what DataTables 2 and 3 send for a fixed search
(`search.fixed()`, `column().search.fixed()`) and for a search on several columns at once (`columns([a, b]).search()`,
`columns([a, b]).search.fixed()`, DataTables 3 only). The requirement is PRD-F46. The owner decided on 2026-11-29 to
answer them as one more smart search each, joined with AND, and to refuse a function term.

## How it was run

- 2026-11-30, in jsdom 31.0.1 on node v26.13.1, with datatables.net 3.1.6 alone, and with datatables.net 2.3.8 and
  jQuery 3.7.1. The packages came from `npm pack --ignore-scripts`, jsdom from `npm install jsdom --ignore-scripts`
  into an empty scratch directory, so no lifecycle script ran.
- `run318.cjs` (below) builds a server-side table of three columns (`a`, `b` named `bee`, `c`), answers each request
  from a fake `XMLHttpRequest` with an empty page, runs each gesture in turn (each keeps the earlier ones' searches),
  waits 100 ms, and prints the request's method and its decoded fixed, group and non-empty search parameters.
  `node run318.cjs <jsdom dir> dataTables.js` for 3.1.6, `node run318.cjs <jsdom dir> jquery.js dataTables.js` for
  2.3.8.

## What was sent

The same on both majors for the fixed searches [RUN]:

| Gesture | Sent |
| --- | --- |
| `search.fixed('f1', 'hello world')` | `search[fixed][0][name]=f1`, `search[fixed][0][term]=hello world` |
| `search.fixed('fn', () => true)` | `search[fixed][1][term]=function` |
| `search.fixed('re', /ab+c/i)` | `search[fixed][2][term]=/ab+c/i` |
| `column(1).search.fixed('cf', 'world')` | `columns[1][search][fixed][0][name]=cf`, `columns[1][search][fixed][0][term]=world` |
| every fixed search set to `null` | none of these keys |

DataTables 3.1.6 only [RUN]:

| Gesture | Sent |
| --- | --- |
| `columns([0, 2]).search('grp term')` | `search[groups][0][columns][]=0`, `...[columns][]=2`, `search[groups][0][term]=grp term` |
| `columns([2, 1]).search('rev')` | `search[groups][1][columns][]=2`, `...[columns][]=1`: the selector's order is kept |
| `columns([0, 1]).search.fixed('gf', 'xyz')` | `search[groupsFixed][0][columns][]=0`, `...[]=1`, `[name]=gf`, `[term]=xyz` |
| `columns([0, 2]).search('^a', {regex: true, smart: false})` | `search[groups][0][term]=^a`, and no flag |

- A term is always text: a function is sent as `function` and a regular expression as its source with slashes and
  flags, by `functionOrValue` (READ, 3.1.6 `dataTables.mjs`:5613-5615). The search box and a column search are sent
  by the same function (:5638-5639, :5661), so the same holds for them (READ, not run).
- No search option reaches the server: an entry holds `name` and `term` (and a group `columns`), never `regex`,
  `smart` or `caseInsensitive` (:5642-5682) [RUN for a group's `regex` and `smart`].
- A group's `columns` are the request's column indexes, sent as `[columns][]` entries in a form; the library's parser
  reads that form as a list (PRD-P1).
- DataTables 3 alone sent the requests as a GET with `ajax: {url, type: 'POST'}`; 2.3.8 through jQuery as a POST. The
  parameters are the same either way.

## What the client does with them

DataTables' client narrows the displayed rows by each search in turn: the column searches and groups, then every fixed
search (READ, 3.1.6 `dataTables.mjs`:5809-5817), so they combine with AND. Each search runs the smart search over the
joined text of its own columns, all columns for the global ones (:5867-5880), so a group is a global search over its
columns. The server answers the same way (PRD-F46), apart from the two differences listed in PRD section 5: a function
term is refused, and a regular expression is searched as the words of its text.

## The harness

`run318.cjs`:

```js
'use strict';
// usage: node run318.cjs <jsdomDir> <lib.js>...
// Prints, for each gesture, the method and the decoded fixed, group and non-empty search parameters of the request it sends.
const fs = require('node:fs');
const [jsdomDir, ...libs] = process.argv.slice(2);
const { JSDOM } = require(jsdomDir);
const tick = () => new Promise((r) => setTimeout(r, 0));

(async () => {
  const dom = new JSDOM('<!doctype html><html><body><table id="t"><thead><tr><th>A</th><th>B</th><th>C</th></tr></thead></table></body></html>',
    { url: 'http://localhost/', runScripts: 'outside-only', pretendToBeVisual: true });
  const win = dom.window;
  const requests = [];
  class FakeXHR {
    constructor() { this.readyState = 0; this.headers = {}; this.responseType = ''; }
    open(m, u) { this.method = m; this.url = u; this.readyState = 1; }
    setRequestHeader(k, v) { this.headers[k] = v; }
    getAllResponseHeaders() { return 'content-type: application/json\r\n'; }
    getResponseHeader(k) { return k.toLowerCase() === 'content-type' ? 'application/json' : null; }
    overrideMimeType() {} abort() {}
    send(body) {
      const sent = body == null ? (this.url.split('?')[1] || '') : body; // DataTables 3 alone sends a GET
      const draw = Number(new URLSearchParams(sent).get('draw'));
      requests.push({ method: this.method, sent });
      setTimeout(() => {
        this.readyState = 4; this.status = 200; this.statusText = 'OK';
        this.responseText = JSON.stringify({ draw, recordsTotal: 0, recordsFiltered: 0, data: [] });
        this.response = this.responseText;
        if (this.onreadystatechange) this.onreadystatechange();
        if (this.onload) this.onload();
      }, 0);
    }
  }
  win.XMLHttpRequest = FakeXHR;
  win.ResizeObserver = class { observe() {} unobserve() {} disconnect() {} };
  for (const lib of libs) win.eval(fs.readFileSync(lib, 'utf8'));
  const dt = new win.DataTable('#t', {
    serverSide: true, ajax: { url: '/dt', type: 'POST' },
    columns: [{ data: 'a' }, { data: 'b', name: 'bee' }, { data: 'c' }],
  });
  await tick(); await tick(); await tick();
  const isDT3 = Number(win.DataTable.version[0]) >= 3; // groups are DataTables 3 only
  const gestures = {
    global_fixed: () => dt.search.fixed('f1', 'hello world').draw(),
    global_fixed_function: () => dt.search.fixed('fn', () => true).draw(),
    global_fixed_regexp: () => dt.search.fixed('re', /ab+c/i).draw(),
    column_fixed: () => dt.column(1).search.fixed('cf', 'world').draw(),
    clear_all_fixed: () => { dt.search.fixed('f1', null); dt.search.fixed('fn', null); dt.search.fixed('re', null); dt.column(1).search.fixed('cf', null); dt.draw(); },
  };
  if (isDT3) {
    Object.assign(gestures, {
      group: () => dt.columns([0, 2]).search('grp term').draw(),
      group_reversed_selector: () => dt.columns([2, 1]).search('rev').draw(),
      group_fixed: () => dt.columns([0, 1]).search.fixed('gf', 'xyz').draw(),
      group_options: () => dt.columns([0, 2]).search('^a', { regex: true, smart: false }).draw(),
    });
  }
  const out = { version: win.DataTable.version, node: process.version, requests: {} };
  for (const [name, g] of Object.entries(gestures)) {
    const before = requests.length;
    g(); await new Promise((r) => setTimeout(r, 100));
    out.requests[name] = requests.slice(before).map((r) => [r.method, ...decodeURIComponent(r.sent.replace(/\+/g, ' ')).split('&').filter((p) => /fixed|groups|\[search\]\[(value|regex)\]=./.test(p) && !/regex\]=false/.test(p))]);
  }
  console.log(JSON.stringify(out, null, 1));
  win.close();
})().catch((e) => { console.error(e); process.exit(1); });
```
