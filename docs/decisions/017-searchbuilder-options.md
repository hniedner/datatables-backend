# 017: SearchBuilder's options under server-side processing

This is the record of issue #321. Under server-side processing SearchBuilder takes the options of its `=` and `!=`
select from the answer's `searchBuilder.options`, which the library did not produce until #343. The question was whether those
conditions can be used without them, and what an app that sends them has to get right. Nothing here is a requirement.

The decision: the library does not produce the options yet (it does since #343, decision 023). An app adds them to the dumped answer, as it does
ColumnControl's (decision 007), and the recipe is in `docs/usage.md` ("SearchBuilder options from the data"). Since
`=` and `!=` work without options (a free-text box, answered as typed), the recipe stays out of the README. Option
lists the library produces come with SearchPanes (#320).

## How it was run

- 2026-11-29 and 2026-11-30, in jsdom 31.0.1 on node v26.13.1, with datatables.net 3.1.6 and
  datatables.net-searchbuilder 2.1.1, and with datatables.net 2.3.8, datatables.net-searchbuilder 1.8.4 and jQuery
  3.7.1. The packages came from `npm pack --ignore-scripts`, jsdom from `npm install jsdom@31.0.1 --ignore-scripts`
  into an empty scratch directory, so no lifecycle script ran.
- Each case builds a server-side table with SearchBuilder in its layout, answers each request from a fake
  `XMLHttpRequest` with the case's answer, adds a criterion, picks its column and condition with real `change`
  events, reads the value element from the DOM, then gives a value and records the request that follows. SearchBuilder
  removes its placeholder select after a 50 ms timeout, so each step waits 150 ms before it reads the DOM.
- The two harnesses are listed at the end. A run is void if jsdom reports an error the tables below do not show:
  `run321.cjs` leaves jsdom's errors on stderr, which stayed empty on both majors, and `run321b.cjs` collects them in
  each case's `errors`, which held only M1's.
- Line numbers are `js/dataTables.searchBuilder.js` of 2.1.1.

## Without options, and keyed by `data` or by `name`

One string column, `data: 'status'`, `name: 'state'`, rows `open` and `closed` (`run321.cjs`). The same on both
majors [RUN]:

| Case | Answer's `searchBuilder` | `=` shows | Sent after a value |
| --- | --- | --- | --- |
| A | none | a text box | `value1=open`, typed |
| B | `{options: {status: [Open, Closed]}}` (keyed by `data`) | a select: Open, Closed | `value1=open`, the picked option's value |
| C | `{options: {state: [Open, Closed]}}` (keyed by `name` only) | a text box | `value1=open`, typed |
| D | `{options: {}}` | a text box | `value1=open`, typed |

- So `=` and `!=` work with no options: the user types the value, and the criterion carries it as `value1` with
  `type: string`, as for any other string condition [RUN].
- The options are keyed by the column's `data`; an entry keyed by `name` is not read (C) [RUN]. The check is
  `this.s.serverData[col.data]` at :826, and the select's options are read from `serverData[origData]` at :1231
  [READ].

## A number column, an empty list, and switching columns

`run321b.cjs`, the same on both majors except J1 [RUN]:

| Case | Answer's `searchBuilder.options` | What the run shows |
| --- | --- | --- |
| N1 | none, a number column | `=` and `!=` show a text box; `5` is sent as `value1=5`, `type: num` |
| N2 | `{size: [{label: 'Five', value: 5}, ...]}` | a select of the labels; picking Five sends `value1=5`, as text |
| E1 | `{status: []}` | `=` and `!=` show a select with only its placeholder: nothing can be picked |
| M1 | a list for `status` only; the criterion moves from Status to Owner | Owner shows a disabled, empty select, and SearchBuilder throws a `TypeError` (3.1.6: "is not iterable"; 2.3.8: "reading 'length'") |
| M2 | a list for `status` only; the criterion moves from Owner to Status | Status keeps the text box, and its list is never shown |
| X1 | lists for `status` and `owner`, `[]` for `tag`; one criterion moved through all three, both ways | each column shows its own list, `tag` an empty select; no error; the last pick sent `value1=open` |
| J1 | none; rows are arrays, the body JSON | 3.1.6 (`submitAs: 'json'`) sends `origData: "0"`, as text; on 2.3.8 an `ajax.data` that returns a string breaks SearchBuilder, as it breaks ColumnControl (decision 007, "The `ajax.data` pitfall") |

- Why M1 and M2 [READ, :820-840]: when a condition's widget is a select, SearchBuilder decides between the select and
  a text box the first time a criterion picks a column, by whether `serverData[col.data]` is set, and writes that
  choice into the criterion's copy of the condition set (`this.c.conditions.string`, copied per criterion at :65),
  which every column of that kind shares. A later column of the same kind never decides again: it gets the select even
  with no list (M1), or the text box even with one (M2). The kinds whose `=` is a select are string (also `html`),
  number (`num`, `html-num`), formatted number (`num-fmt`, `html-num-fmt`) and array (`initSelect` at :1962, :2097,
  :2244, :2400); the date sets have none. Only string and number were run. So an answer gives a list for every column
  the builder offers except a date column, or no `searchBuilder.options` at all. An empty list counts as a list (`[]`
  is truthy), which X1 shows is safe.
- SearchBuilder stores the answer's `searchBuilder.options` only when the key is there (:3281-3283) [READ].

## What the library does with the criteria

The requests of A, N1, N2 and X1 were answered through `parse_request` and `fetch_sync` on SQLite, with a string column
`status` (rows `open`, `closed`, `reopened`) and a number column `size` [RUN]:

- Case A's typed `= open`: one row, `open`; `reopened` is not matched.
- N1's typed `!= 5` and N2's picked `!= 5`: the one row whose size is 7.
- X1's picked `= open`: one row, `open`.

## What SearchBuilder sends: HTML escapes and diacritics (#343)

Run on 2026-11-30 with the same packages and jsdom, by `run343sb.cjs` (at the end), on both majors, with no jsdom error
[RUN]:

| Case | The answer's `searchBuilder.options` | Given | Sent as `value` on 3.1.6 (SearchBuilder 2.1.1) | On 2.3.8 (SearchBuilder 1.8.4) |
| --- | --- | --- | --- | --- |
| H1, H2 | `{status: [{label: 'a&lt;b', value: 'a<b'}, ...]}` | picked `a<b` (the select shows `a<b`) | `a&lt;b` | `a<b` |
| T1 | none | typed `AT&T "Müller" <x>` | `AT&amp;T &quot;Muller&quot; &lt;x&gt;` | `AT&T "Muller" <x>` |
| T2 | none, and the page sets `DataTable.util.diacritics((s) => s)` | typed the same | `AT&amp;T &quot;Müller&quot; &lt;x&gt;` | `AT&T "Müller" <x>` |

- SearchBuilder 2.1.1 HTML-escapes `&`, `<`, `>` and `"` in every value it sends: `Criteria.inputValueSelect` (:1505)
  and `Criteria.inputValueInput` (:1524) both call DataTables' `util.escapeHtml`. SearchBuilder 1.8.4's
  `Criteria._escapeHTML` (:189) turns the same four entities back into characters, so DataTables 2 sends them as
  characters [READ]. H1's rows made the client type the column `html`, H2's `string`; the value sent was the same.
- Both strip diacritics from a typed value (`inputValueInput` maps it through `DataTable.util.diacritics`), not from a
  picked one [READ, and T1]. `DataTable.util.diacritics(fn)` replaces DataTables' normaliser for the page, so T2 keeps
  them; it also changes DataTables' own client-side searching on that page [READ, 3.1.6 `filterCreateSearch`].
- So the library reads every SearchBuilder value with the four escapes turned back in one pass (PRD-F27): before this,
  `= AT&T` from DataTables 3 found no row, and a value picked from a list the library sends would have found none.
  A raw value that holds one of the four entities as text (DataTables 2, or another client) is then misread, which is
  the rarer case. The stripped diacritics cannot be restored on the server; PRD section 5 states both.

## What follows

- The recipe in `docs/usage.md`: the options are added to `to_dict()`, keyed by each column's `data`, with a list
  (an empty one included) for every column the builder offers except a date column, or none at all; they are read
  under the table's `base_filter` and the request's `scope` (advice, not run). The ColumnControl recipe gained the same
  scope sentence.
- Producing the options in the library came with #343: `searchbuilder_options=True` on the table
  ([decision 023](023-columncontrol-and-searchbuilder-lists.md)). The recipe now covers a list of the app's own.

## The harnesses

`node run321.cjs <jsdom package dir> <datatables.net package dir> <datatables.net-searchbuilder package dir> [<jquery
package dir>]`, from outside every package directory; `run321b.cjs` takes the same arguments. Each prints one JSON line
per case.

```js
'use strict';
// usage: node run321.cjs <jsdomPkgDir> <dataTablesPkgDir> <searchBuilderPkgDir> [<jqueryPkgDir>]
// Runs SearchBuilder under server-side processing: does the `=` condition on a string column offer a select or a
// text input when the answer carries no `searchBuilder.options`, and what does it send once a value is given?
const fs = require('node:fs');
const path = require('node:path');
const [jsdomDir, dtDir, sbDir, jqDir] = process.argv.slice(2);
const { JSDOM } = require(jsdomDir);
const ver = (d) => JSON.parse(fs.readFileSync(path.join(d, 'package.json'), 'utf8')).version;
const SRC = [
  ...(jqDir ? [path.join(jqDir, 'dist/jquery.js')] : []),
  path.join(dtDir, 'js/dataTables.js'),
  path.join(sbDir, 'js/dataTables.searchBuilder.js'),
].map((f) => fs.readFileSync(f, 'utf8'));

const ROWS = [{ status: 'open' }, { status: 'closed' }];
const OPTS = [{ label: 'Open', value: 'open' }, { label: 'Closed', value: 'closed' }];
// The column's `data` is `status`, its `name` is `state`: which key does SearchBuilder read?
const CASES = [
  { id: 'A no options key', answer: null },
  { id: 'B options keyed by data', answer: { options: { status: OPTS } } },
  { id: 'C options keyed by name only', answer: { options: { state: OPTS } } },
  { id: 'D searchBuilder key, empty options', answer: { options: {} } },
];

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function fire(win, el, type) {
  el.dispatchEvent(new win.Event(type, { bubbles: true }));
}

async function runCase(c) {
  const dom = new JSDOM('<!doctype html><html><body><table id="t"><thead><tr><th>Status</th></tr></thead>'
    + '<tbody></tbody></table></body></html>', { url: 'http://localhost/', runScripts: 'outside-only', pretendToBeVisual: true });
  const win = dom.window;
  const requests = [];
  class FakeXHR {
    constructor() { this.readyState = 0; this.status = 0; this.statusText = ''; this.responseText = ''; this.headers = {}; }
    open(method, url) { this.method = method; this.url = url; this.readyState = 1; }
    setRequestHeader(k, v) { this.headers[k] = v; }
    getAllResponseHeaders() { return 'content-type: application/json\r\n'; }
    getResponseHeader(k) { return k.toLowerCase() === 'content-type' ? 'application/json' : null; }
    overrideMimeType() {}
    abort() {}
    send(body) {
      const json = typeof body === 'string' && body.startsWith('{');
      const draw = json ? JSON.parse(body).draw : Number(new URLSearchParams(body).get('draw'));
      requests.push({ contentType: this.headers['Content-Type'] || this.headers['content-type'] || null, body });
      const answer = { draw, recordsTotal: ROWS.length, recordsFiltered: ROWS.length, data: ROWS };
      if (c.answer !== null) answer.searchBuilder = c.answer;
      setTimeout(() => {
        this.readyState = 4; this.status = 200; this.statusText = 'OK';
        this.responseText = JSON.stringify(answer);
        this.response = this.responseText;
        if (this.onreadystatechange) this.onreadystatechange();
        if (this.onload) this.onload();
      }, 0);
    }
  }
  win.XMLHttpRequest = FakeXHR;
  win.ResizeObserver = class { observe() {} unobserve() {} disconnect() {} };
  win.IntersectionObserver = class { observe() {} unobserve() {} disconnect() {} takeRecords() { return []; } };
  for (const s of SRC) win.eval(s);
  // Build the config inside the window realm: DataTables' plainObject() compares prototypes.
  const cfg = win.eval('(' + JSON.stringify({
    serverSide: true,
    ajax: { url: '/data', type: 'POST' },
    layout: { top1: 'searchBuilder' },
    columns: [{ data: 'status', name: 'state', title: 'Status' }],
  }) + ')');
  const init = new Promise((r) => { cfg.initComplete = () => r(); });
  new win.DataTable('#t', cfg);
  await init; await sleep(150);
  const doc = win.document;
  const add = doc.querySelector('button.dtsb-add');
  if (!add) throw new Error('no SearchBuilder add button');
  add.click(); await sleep(150);
  const dataSel = doc.querySelector('select.dtsb-data');
  const statusOpt = [...dataSel.options].find((o) => o.textContent.trim() === 'Status');
  if (!statusOpt) throw new Error('no Status in the column select');
  dataSel.value = statusOpt.value; fire(win, dataSel, 'change'); fire(win, dataSel, 'input'); await sleep(150);
  const condSel = doc.querySelector('select.dtsb-condition');
  const conditions = [...condSel.options].map((o) => o.value).filter((v) => v);
  if (!conditions.includes('=')) throw new Error('no = condition');
  condSel.value = '='; fire(win, condSel, 'change'); fire(win, condSel, 'input'); await sleep(150);
  const values = [...doc.querySelectorAll('.dtsb-value')];
  const shown = values.map((el) => ({
    tag: el.tagName.toLowerCase(),
    cls: [...el.classList].filter((k) => k !== 'dtsb-value').join(' '),
    inCriteria: !!el.closest('div.dtsb-criteria'), connected: el.isConnected, inTable: !!el.closest('div.dt-container'),
    hidden: (() => { for (let e = el; e && e.nodeType === 1; e = e.parentElement) {
      if (win.getComputedStyle(e).display === 'none') return true; } return false; })(),
    options: el.tagName === 'SELECT' ? [...el.options].map((o) => o.textContent.trim()) : undefined,
  }));
  const before = requests.length;
  const v = values[0];
  if (v.tagName === 'SELECT') {
    const o = [...v.options].find((x) => x.textContent.trim() === 'Open');
    v.value = o.value; fire(win, v, 'change'); fire(win, v, 'input');
  } else {
    v.value = 'open'; fire(win, v, 'input');
  }
  await sleep(600);
  const sent = requests.slice(before).map((r) => r.body);
  win.close();
  return { id: c.id, conditions, valueElements: shown, requestsAfterValue: sent.length, lastSent: sent.at(-1) ?? null };
}

setTimeout(() => { console.error('TIMEOUT'); process.exit(2); }, 30000).unref();
(async () => {
  const head = { node: process.version, jsdom: ver(jsdomDir), datatables: ver(dtDir), searchbuilder: ver(sbDir) };
  if (jqDir) head.jquery = ver(jqDir);
  console.log(JSON.stringify(head));
  for (const c of CASES) console.log(JSON.stringify(await runCase(c)));
})().catch((e) => { console.error(e); process.exit(1); });
```

```js
'use strict';
// usage: node run321b.cjs <jsdomPkgDir> <dataTablesPkgDir> <searchBuilderPkgDir> [<jqueryPkgDir>]
// Follow-up runs for #321 under server-side processing: a number column, an empty options list, one criterion moved
// between a column with options and one without (both orders), and the origData a JSON body carries for array rows.
const fs = require('node:fs');
const path = require('node:path');
const [jsdomDir, dtDir, sbDir, jqDir] = process.argv.slice(2);
const { JSDOM, VirtualConsole } = require(jsdomDir);
const ver = (d) => JSON.parse(fs.readFileSync(path.join(d, 'package.json'), 'utf8')).version;
const SRC = [
  ...(jqDir ? [path.join(jqDir, 'dist/jquery.js')] : []),
  path.join(dtDir, 'js/dataTables.js'),
  path.join(sbDir, 'js/dataTables.searchBuilder.js'),
].map((f) => fs.readFileSync(f, 'utf8'));

const OPEN = [{ label: 'Open', value: 'open' }, { label: 'Closed', value: 'closed' }];
const STATUS_OWNER = {
  columns: [{ data: 'status', title: 'Status' }, { data: 'owner', title: 'Owner' }],
  rows: [{ status: 'open', owner: 'ann' }, { status: 'closed', owner: 'bob' }],
};
const CASES = [
  { id: 'N1 number, no options', columns: [{ data: 'size', title: 'Size' }], rows: [{ size: 5 }, { size: 7 }],
    answer: null, steps: [['Size', '='], ['Size', '!=']], fill: '5' },
  { id: 'N2 number, options keyed by data', columns: [{ data: 'size', title: 'Size' }], rows: [{ size: 5 }, { size: 7 }],
    answer: { options: { size: [{ label: 'Five', value: 5 }, { label: 'Seven', value: 7 }] } },
    steps: [['Size', '='], ['Size', '!=']], fill: 'Five' },
  { id: 'E1 string, empty list', ...STATUS_OWNER, answer: { options: { status: [] } }, steps: [['Status', '='], ['Status', '!=']] },
  { id: 'M1 options column, then the other', ...STATUS_OWNER, answer: { options: { status: OPEN } },
    steps: [['Status', '='], ['Owner', '=']], fill: 'ann' },
  { id: 'M2 other column, then options column', ...STATUS_OWNER, answer: { options: { status: OPEN } },
    steps: [['Owner', '='], ['Status', '=']], fill: 'Open' },
  { id: 'X1 two lists and one empty, switched both ways',
    columns: [{ data: 'status', title: 'Status' }, { data: 'owner', title: 'Owner' }, { data: 'tag', title: 'Tag' }],
    rows: [{ status: 'open', owner: 'ann', tag: 'x' }],
    answer: { options: { status: OPEN, owner: [{ label: 'Ann', value: 'ann' }], tag: [] } },
    steps: [['Status', '='], ['Owner', '='], ['Tag', '='], ['Status', '!='], ['Tag', '!='], ['Owner', '='],
      ['Status', '=']], fill: 'Open' },
  { id: 'J1 array rows, JSON body', columns: [{ title: 'Status' }], rows: [['open'], ['closed']], json: true,
    answer: null, steps: [['Status', '=']], fill: 'open' },
];

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const fire = (win, el, type) => el.dispatchEvent(new win.Event(type, { bubbles: true }));

function valueElements(doc) {
  return [...doc.querySelectorAll('div.dtsb-criteria .dtsb-value')].map((el) => ({
    tag: el.tagName.toLowerCase(),
    disabled: !!el.disabled,
    options: el.tagName === 'SELECT' ? [...el.options].map((o) => o.textContent.trim()) : undefined,
  }));
}

async function runCase(c) {
  const errors = [];
  const vc = new VirtualConsole();
  vc.on('jsdomError', (e) => errors.push(String(e && (e.detail || e.message || e)).split('\n')[0]));
  vc.on('error', (...a) => errors.push(a.join(' ').split('\n')[0]));
  const head = c.columns.map((col) => `<th>${col.title}</th>`).join('');
  const dom = new JSDOM(`<!doctype html><html><body><table id="t"><thead><tr>${head}</tr></thead><tbody></tbody></table>`
    + '</body></html>', { url: 'http://localhost/', runScripts: 'outside-only', pretendToBeVisual: true, virtualConsole: vc });
  const win = dom.window;
  win.addEventListener('error', (e) => errors.push(String(e.message)));
  const requests = [];
  class FakeXHR {
    constructor() { this.readyState = 0; this.status = 0; this.statusText = ''; this.responseText = ''; this.headers = {}; }
    open(method, url) { this.method = method; this.url = url; this.readyState = 1; }
    setRequestHeader(k, v) { this.headers[k] = v; }
    getAllResponseHeaders() { return 'content-type: application/json\r\n'; }
    getResponseHeader(k) { return k.toLowerCase() === 'content-type' ? 'application/json' : null; }
    overrideMimeType() {}
    abort() {}
    send(body) {
      const json = typeof body === 'string' && body.startsWith('{');
      const draw = json ? JSON.parse(body).draw : Number(new URLSearchParams(body).get('draw'));
      requests.push(body);
      const answer = { draw, recordsTotal: c.rows.length, recordsFiltered: c.rows.length, data: c.rows };
      if (c.answer !== null) answer.searchBuilder = c.answer;
      setTimeout(() => {
        this.readyState = 4; this.status = 200; this.statusText = 'OK';
        this.responseText = JSON.stringify(answer);
        this.response = this.responseText;
        if (this.onreadystatechange) this.onreadystatechange();
        if (this.onload) this.onload();
      }, 0);
    }
  }
  win.XMLHttpRequest = FakeXHR;
  win.ResizeObserver = class { observe() {} unobserve() {} disconnect() {} };
  win.IntersectionObserver = class { observe() {} unobserve() {} disconnect() {} takeRecords() { return []; } };
  for (const s of SRC) win.eval(s);
  const cfg = win.eval('(' + JSON.stringify({
    serverSide: true,
    ajax: { url: '/data', type: 'POST' },
    layout: { top1: 'searchBuilder' },
    columns: c.columns,
  }) + ')');
  if (c.json) {
    // DataTables 3 has submitAs; DataTables 2 sends JSON through ajax.data and contentType.
    if (ver(dtDir).startsWith('3')) cfg.ajax.submitAs = 'json';
    else { cfg.ajax.contentType = 'application/json'; cfg.ajax.data = win.eval('(d) => JSON.stringify(d)'); }
  }
  const init = new Promise((r) => { cfg.initComplete = () => r(); });
  new win.DataTable('#t', cfg);
  await init; await sleep(150);
  const doc = win.document;
  doc.querySelector('button.dtsb-add').click(); await sleep(150);
  const snaps = [];
  for (const [title, cond] of c.steps) {
    const dataSel = doc.querySelector('select.dtsb-data');
    const opt = [...dataSel.options].find((o) => o.textContent.trim() === title);
    dataSel.value = opt.value; fire(win, dataSel, 'change'); await sleep(150);
    const condSel = doc.querySelector('select.dtsb-condition');
    condSel.value = cond; fire(win, condSel, 'change'); await sleep(150);
    snaps.push({ column: title, condition: cond, values: valueElements(doc) });
  }
  let sent = null;
  if (c.fill !== undefined) {
    const before = requests.length;
    const v = doc.querySelector('div.dtsb-criteria .dtsb-value');
    if (v.tagName === 'SELECT') {
      const o = [...v.options].find((x) => x.textContent.trim() === c.fill);
      if (o) { v.value = o.value; fire(win, v, 'change'); } else errors.push(`no option ${c.fill}`);
    } else { v.value = c.fill; fire(win, v, 'input'); }
    await sleep(600);
    const last = requests.slice(before).at(-1);
    if (last) {
      const sb = last.startsWith('{') ? JSON.parse(last).searchBuilder
        : Object.fromEntries([...new URLSearchParams(last)].filter(([k]) => k.startsWith('searchBuilder')));
      sent = sb;
    }
  }
  win.close();
  return { id: c.id, snaps, sent, errors };
}

setTimeout(() => { console.error('TIMEOUT'); process.exit(2); }, 60000).unref();
(async () => {
  const head = { node: process.version, jsdom: ver(jsdomDir), datatables: ver(dtDir), searchbuilder: ver(sbDir) };
  if (jqDir) head.jquery = ver(jqDir);
  console.log(JSON.stringify(head));
  for (const c of CASES) console.log(JSON.stringify(await runCase(c)));
})().catch((e) => { console.error(e); process.exit(1); });
```

`run343sb.cjs` is `run321b.cjs` with its own cases, an `html` field for each select option, and the diacritics
setting of T2; it takes the same arguments:

```js
'use strict';
// usage: node run343sb.cjs <jsdomPkgDir> <dataTablesPkgDir> <searchBuilderPkgDir> [<jqueryPkgDir>]
// #343: an HTML-escaped label in the answer's searchBuilder.options, as the select shows it and as a pick sends it.
const fs = require('node:fs');
const path = require('node:path');
const [jsdomDir, dtDir, sbDir, jqDir] = process.argv.slice(2);
const { JSDOM, VirtualConsole } = require(jsdomDir);
const ver = (d) => JSON.parse(fs.readFileSync(path.join(d, 'package.json'), 'utf8')).version;
const SRC = [
  ...(jqDir ? [path.join(jqDir, 'dist/jquery.js')] : []),
  path.join(dtDir, 'js/dataTables.js'),
  path.join(sbDir, 'js/dataTables.searchBuilder.js'),
].map((f) => fs.readFileSync(f, 'utf8'));

const OPEN = [{ label: 'Open', value: 'open' }, { label: 'Closed', value: 'closed' }];
const STATUS_OWNER = {
  columns: [{ data: 'status', title: 'Status' }, { data: 'owner', title: 'Owner' }],
  rows: [{ status: 'open', owner: 'ann' }, { status: 'closed', owner: 'bob' }],
};
const ESC = [{ label: 'a&lt;b', value: 'a<b' }, { label: 'Open', value: 'open' }];
const CASES = [
  { id: 'H1 escaped label, picked', columns: [{ data: 'status', title: 'Status' }], rows: [{ status: 'a<b' }],
    answer: { options: { status: ESC } }, steps: [['Status', '=']], fill: 'a<b' },
  { id: 'H2 escaped label, picked, plain rows', columns: [{ data: 'status', title: 'Status' }], rows: [{ status: 'open' }],
    answer: { options: { status: ESC } }, steps: [['Status', '=']], fill: 'a<b' },
  { id: 'T1 typed, no options', columns: [{ data: 'status', title: 'Status' }], rows: [{ status: 'open' }],
    answer: null, steps: [['Status', '=']], fill: 'AT&T "M\u00fcller" <x>' },
  { id: 'T2 typed, diacritics kept by the page', columns: [{ data: 'status', title: 'Status' }], rows: [{ status: 'open' }],
    answer: null, keepDiacritics: true, steps: [['Status', '=']], fill: 'AT&T "M\u00fcller" <x>' },
];

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const fire = (win, el, type) => el.dispatchEvent(new win.Event(type, { bubbles: true }));

function valueElements(doc) {
  return [...doc.querySelectorAll('div.dtsb-criteria .dtsb-value')].map((el) => ({
    tag: el.tagName.toLowerCase(),
    disabled: !!el.disabled,
    options: el.tagName === 'SELECT' ? [...el.options].map((o) => o.textContent.trim()) : undefined,
    html: el.tagName === 'SELECT' ? [...el.options].map((o) => o.innerHTML) : undefined,
  }));
}

async function runCase(c) {
  const errors = [];
  const vc = new VirtualConsole();
  vc.on('jsdomError', (e) => errors.push(String(e && (e.detail || e.message || e)).split('\n')[0]));
  vc.on('error', (...a) => errors.push(a.join(' ').split('\n')[0]));
  const head = c.columns.map((col) => `<th>${col.title}</th>`).join('');
  const dom = new JSDOM(`<!doctype html><html><body><table id="t"><thead><tr>${head}</tr></thead><tbody></tbody></table>`
    + '</body></html>', { url: 'http://localhost/', runScripts: 'outside-only', pretendToBeVisual: true, virtualConsole: vc });
  const win = dom.window;
  win.addEventListener('error', (e) => errors.push(String(e.message)));
  const requests = [];
  class FakeXHR {
    constructor() { this.readyState = 0; this.status = 0; this.statusText = ''; this.responseText = ''; this.headers = {}; }
    open(method, url) { this.method = method; this.url = url; this.readyState = 1; }
    setRequestHeader(k, v) { this.headers[k] = v; }
    getAllResponseHeaders() { return 'content-type: application/json\r\n'; }
    getResponseHeader(k) { return k.toLowerCase() === 'content-type' ? 'application/json' : null; }
    overrideMimeType() {}
    abort() {}
    send(body) {
      const json = typeof body === 'string' && body.startsWith('{');
      const draw = json ? JSON.parse(body).draw : Number(new URLSearchParams(body).get('draw'));
      requests.push(body);
      const answer = { draw, recordsTotal: c.rows.length, recordsFiltered: c.rows.length, data: c.rows };
      if (c.answer !== null) answer.searchBuilder = c.answer;
      setTimeout(() => {
        this.readyState = 4; this.status = 200; this.statusText = 'OK';
        this.responseText = JSON.stringify(answer);
        this.response = this.responseText;
        if (this.onreadystatechange) this.onreadystatechange();
        if (this.onload) this.onload();
      }, 0);
    }
  }
  win.XMLHttpRequest = FakeXHR;
  win.ResizeObserver = class { observe() {} unobserve() {} disconnect() {} };
  win.IntersectionObserver = class { observe() {} unobserve() {} disconnect() {} takeRecords() { return []; } };
  for (const s of SRC) win.eval(s);
  if (c.keepDiacritics) win.eval('DataTable.util.diacritics((s) => s)');
  const cfg = win.eval('(' + JSON.stringify({
    serverSide: true,
    ajax: { url: '/data', type: 'POST' },
    layout: { top1: 'searchBuilder' },
    columns: c.columns,
  }) + ')');
  if (c.json) {
    // DataTables 3 has submitAs; DataTables 2 sends JSON through ajax.data and contentType.
    if (ver(dtDir).startsWith('3')) cfg.ajax.submitAs = 'json';
    else { cfg.ajax.contentType = 'application/json'; cfg.ajax.data = win.eval('(d) => JSON.stringify(d)'); }
  }
  const init = new Promise((r) => { cfg.initComplete = () => r(); });
  new win.DataTable('#t', cfg);
  await init; await sleep(150);
  const doc = win.document;
  doc.querySelector('button.dtsb-add').click(); await sleep(150);
  const snaps = [];
  for (const [title, cond] of c.steps) {
    const dataSel = doc.querySelector('select.dtsb-data');
    const opt = [...dataSel.options].find((o) => o.textContent.trim() === title);
    dataSel.value = opt.value; fire(win, dataSel, 'change'); await sleep(150);
    const condSel = doc.querySelector('select.dtsb-condition');
    condSel.value = cond; fire(win, condSel, 'change'); await sleep(150);
    snaps.push({ column: title, condition: cond, values: valueElements(doc) });
  }
  let sent = null;
  if (c.fill !== undefined) {
    const before = requests.length;
    const v = doc.querySelector('div.dtsb-criteria .dtsb-value');
    if (v.tagName === 'SELECT') {
      const o = [...v.options].find((x) => x.textContent.trim() === c.fill);
      if (o) { v.value = o.value; fire(win, v, 'change'); } else errors.push(`no option ${c.fill}`);
    } else { v.value = c.fill; fire(win, v, 'input'); }
    await sleep(600);
    const last = requests.slice(before).at(-1);
    if (last) {
      const sb = last.startsWith('{') ? JSON.parse(last).searchBuilder
        : Object.fromEntries([...new URLSearchParams(last)].filter(([k]) => k.startsWith('searchBuilder')));
      sent = sb;
    }
  }
  win.close();
  return { id: c.id, snaps, sent, errors };
}

setTimeout(() => { console.error('TIMEOUT'); process.exit(2); }, 60000).unref();
(async () => {
  const head = { node: process.version, jsdom: ver(jsdomDir), datatables: ver(dtDir), searchbuilder: ver(sbDir) };
  if (jqDir) head.jquery = ver(jqDir);
  console.log(JSON.stringify(head));
  for (const c of CASES) console.log(JSON.stringify(await runCase(c)));
})().catch((e) => { console.error(e); process.exit(1); });
```
