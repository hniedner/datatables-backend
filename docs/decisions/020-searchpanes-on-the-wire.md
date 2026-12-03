# 020: What SearchPanes sends and reads under server-side processing

This is the record of issue #338, step (a) of #320: run SearchPanes before its selection (#339) and its option lists
(#340) are built, since #320's design was written from SearchPanes' source alone. Nothing here is a requirement. Every
line marked [RUN] was run on 2026-11-30; [READ] is from the source at the lines cited.

The finding: the design holds, with four findings for #339 to #341, one of them a question for the owner.

- In the default mode SearchPanes shows the lists of the first answer only; later answers' lists are stored but not
  shown until the page rebuilds its panes. So a list per draw is not needed for the panes to work (#341).
- An empty option and a value `''` send the same thing in a form body, and the `searchPanes_null` flag is also true for
  a JSON number `0` or boolean `false` (the text `'0'` and `'false'` give false). So NULL and `''` are one option, and
  the server reads the value, never the flag.
- A label is inserted into the page as HTML. A list read from the data carries the data's text into the page as
  markup unless something escapes it (the owner's call, at the end).
- With SearchPanes' default `threshold` a pane is hidden when its column has many distinct values for the table's
  size; the page shows a pane anyway with `searchPanes.show: true`.

## How it was run

- 2026-11-30, in jsdom 31.0.1 on node v26.13.1, with datatables.net 3.1.6, datatables.net-select 4.1.1 and
  datatables.net-searchpanes 3.0.1, and with datatables.net 2.3.8, datatables.net-select 3.1.3,
  datatables.net-searchpanes 2.3.5 and jQuery 3.7.1. SearchPanes 3.0.1 asks for DataTables `^3.1` and 2.3.5 (its last
  2.x) for `^2`; Select is the newest release that asks for the same major. The packages came from
  `npm pack --ignore-scripts`, jsdom from `npm install jsdom@31.0.1 --ignore-scripts` into an empty scratch directory,
  so no lifecycle script ran.
- `run338.cjs` (at the end) builds a server-side table with SearchPanes in its layout and `searchPanes: {show: true}`
  on every column (except case I), answers each request from a fake `XMLHttpRequest` with three rows and the case's
  `searchPanes.options`, then clicks pane rows with real `mousedown`, `mouseup` and `click` events (Ctrl held for a
  second value), waits 600 ms after each, and prints the `searchPanes` parameters of the last request and every pane's
  rows. A run is void if jsdom reports an error the tables below do not show; `errors` stayed empty in every case that
  finished (on DataTables 2, M and M2 do not run: see the JSON body below).
- Line numbers are `js/dataTables.searchPanes.js` of 3.0.1.

## What the panes read from the answer

The same on both majors [RUN]:

| Case | Answer's `searchPanes.options` | What the panes show |
| --- | --- | --- |
| A | no `searchPanes` key | every pane "No data available in table" |
| B | `{status: [...], owner: [...]}` on every answer | each pane its list and a count per option |
| C | lists on the first answer only | the first lists, kept through later draws; selections work |
| C2 | the first answer `open 2`, `closed 1`; later ones `open 5`, `reopened 1` | the first list and counts, unchanged |
| D | a list for `status` only | Status its list; Owner "No data available in table" |
| G | keyed by the column's `name` (`state`), not its `data` | "No data available in table" |
| H | a label `<b id="inj">open</b>` | the label as markup: the `<b>` element is in the page |
| I | as B, no `show` flag | both panes hidden (3 rows, 2 distinct values each) |

- The list is keyed by the column's `dataSrc()`, its `data` (:701) [READ]; G confirms a `name` key is not read [RUN].
- An answer whose `searchPanes.options` is set is stored whole, with `recordsTotal` as the table's length
  (:2515-2531) [READ]. In the default mode a pane is built from it once; C and C2 show later answers do not change the
  panes [RUN]. A stored later answer is what `rebuildPane()` builds from (:414, :2413) [READ, not run].
- A label is written into the pane's cell as HTML (:900-910); a label `''` is shown as the empty message, by default
  `<em>Empty</em>` (:266, :1701) [READ]. H shows the markup reaching the page [RUN].
- In the default mode the count shown is `total`: the pane reads only `total` (:711) and shows `{total}` (:1699)
  [READ]; in B `count` equals `total`, so the run cannot tell them apart.
- A pane with no `show` and no `threshold` of its own is hidden when its distinct values divided by `recordsTotal`
  exceed `threshold`, 0.6 by default (:1720); unless `show: true`, a pane with one value is hidden too (:718-724)
  [READ]; I [RUN].

## What a selection sends

The same on both majors, form bodies [RUN]. Every request also carries `searchPanes_options[cascade]`,
`searchPanes_options[viewCount]` and `searchPanes_options[viewTotal]` as text (`false`, `true`, `false` by default);
a request with a selection also carries `searchPanesLast`, the `data` of the pane last changed.

| Case | Selected option (`label`, `value` in the answer) | `searchPanes[...]` | `searchPanes_null[...]` |
| --- | --- | --- | --- |
| B | `open` | `[status][0]=open` | `[status][0]=false` |
| B | then `closed` with Ctrl | `[status][0]=closed`, `[status][1]=open` | both `false` |
| B | then Owner `ann` | adds `[owner][0]=ann` | adds `[owner][0]=false` |
| E | `''`, `null` (the empty option) | `[flag][0]=` (empty) | `true` |
| E | `(blank)`, `''` | `[flag][0]=` (empty) | `true` |
| E | `0`, `'0'` | `[flag][0]=0` | `false` |
| E | `false`, `'false'` | `[flag][0]=false` | `false` |
| E2 | `zero`, JSON number `0` | `[flag][0]=0` | `true` |
| E2 | `no`, JSON `false` | `[flag][0]=false` | `true` |
| F | a column `data: 'status'`, `name: 'state'` | `[status][0]=open` | `false` |

- The handler that runs is the one `_startup` installs (:2942-3010), which sets the flag to `!value` [READ]; E2 shows it
  is also true for a JSON `0` and `false` [RUN]. So the flag does not mean "empty"; the value does.
- In a form body the empty option and a value `''` cannot be told apart [RUN, E].
- A pane without a selection sends nothing in a form body.

DataTables 3 with `submitAs: 'json'` [RUN, M and M2]: the first request carries `searchPanes: {}` and
`searchPanes_null: {}`; with a selection each pane has its object, an empty one when nothing is selected in it
(`{"status": {"0": "open"}, "owner": {}}`); values keep their JSON type: the empty option sends `null`, `(blank)` `""`,
`'0'` `"0"`, and a JSON number `0` comes back as `0` with the flag `true`; `searchPanes_options` holds booleans.
DataTables 2 has no JSON body of its own: an `ajax.data` that returns a string breaks SearchPanes with "Cannot create
property 'searchPanes' on string", as it breaks ColumnControl (decision 007, "The `ajax.data` pitfall") [RUN].

## Cascade and viewTotal

Only what was sent and shown, for #342 [RUN, both majors]: `cascadePanes: true` sends `searchPanes_options[cascade]=
true` and shows only the options whose `count` is above 0, the pill showing `count`; `viewTotal: true` sends
`searchPanes_options[viewTotal]=true` and shows `count (total)`. Both read `count` as well as `total` (:1777-1790)
[READ]. How they behave over several draws was not run; #342 runs that and reads SpryMedia's server code first.

## What follows for the build

- #339: a selection is read per pane from `searchPanes[<data>]`; its values are text (a form body) or JSON values
  (a JSON body). `''` and `null` mean the empty option, which finds the rows PRD-F26 calls empty. The flag
  `searchPanes_null` and `searchPanesLast` are not read (`searchPanesLast` is read from #342: decision 022). A JSON
  number or boolean value comes only from a list the app
  built itself (the library sends text); it is read by the column's declared type like the text. An empty pane object
  selects nothing.
- #340: NULL and `''` are one option, the empty option, sent as `{label: '', value: null}` so the page shows its own
  empty message. Values are sent as text so they come back unchanged and the flag stays false for them. A column with
  no entry shows "No data available in table": over the cap the pane is empty, and the WARNING is how the adopter
  learns why. `docs/usage.md` names `searchPanes.show` (or a `threshold`) for a pane the page must show.
- #341: since the default mode shows only the first answer's lists, the measurement decides between a list per draw,
  a cache, or lists only on the first draw. That revises #341's "no first-draw signal": DataTables numbers its first
  request `draw` 1 [RUN on DataTables 2, in M's error text; not recorded on DataTables 3], and a later `rebuildPane()`
  would then show those first lists (:2413, :2517) [READ]. Not decided here; decision 021 decided it (an opt-in cache).
- The label, for the owner: SearchPanes inserts it as HTML, and the library writes it from the data. PRD-R7 leaves
  escaping row values to the page, where `columns.render` (for example DataTables' `text` renderer) is the page's
  means; the pane's label has no such hook. Recommendation: the library HTML-escapes the label (`&`, `<`, `>`, `"`,
  `'`) and leaves the value as it is, so a selection still sends the stored value; PRD-R7 gains a clause saying so.
  The other choice is to send it raw and state in the README that a list read from the data is markup.

## The label, decided (2026-11-30)

Decided 2026-11-30, with the advisor: the library
HTML-escapes the label of a list it produces (`html.escape` with `quote=True`) and leaves `value` as stored, so a
selection sends and matches the stored text (PRD-R8). The rule covers the SearchPanes label only; ColumnControl's and
SearchBuilder's lists (#343) are run first, since a client that writes a label as text would show `&amp;`. A list the
app builds itself is the app's to escape.

Run before it was relied on, with the harness below, a case N added (an answer `status: [{label: 'R&amp;D', value:
'R&D'}, {label: 'a&lt;b', value: 'a<b'}, {label: 'plain', value: 'plain'}]`, a search step typing into the pane's
own search box, and clicks), on both majors, with no error [RUN]:

- The pane shows `R&D` and `a<b`; the markup is `R&amp;D` and `a&lt;b`.
- The pane's search box finds them by the text shown: `R&D` leaves the `R&D` row only, `a<b` the `a<b` row, and an
  empty box all three.
- Selecting `R&D` sends `searchPanes[status][0]=R&D`, and `a<b` sends `a<b`: the raw value.

An option is stored as `{display: label, filter: value, sort: label, type: label}` (:703-708), and `preSelect` and a
saved state match their entries against `filter`, the value (:2774-2776, :3057-3062, :3390-3400) [READ], so a
`preSelect` names the stored value, unescaped. The pane sorts by `label`, so an escaped label sorts by its escaped
text: only labels holding `&`, `<`, `>`, `"` or `'` can move.

## A dotted or numeric `data` (2026-12-03, #390)

Run on 2026-12-03 with the packages and jsdom above, on both majors, before the parser read such a key (#390) [RUN].
The harness below with its `CASES` replaced by two tables, each answered with the same `searchPanes.options` on every
request and clicked `Name: ann`, then `Status: open`:

- nested-object rows `{user: {name: 'ann'}, status: 'open'}` (three rows), columns `{data: 'user.name'}` and
  `{data: 'status'}`, options keyed `user.name` (P), or nested as `{user: {name: [...]}}` (P2);
- array rows `['ann', 'open']` (three rows), columns `{data: 0}` and `{data: 1}`, options keyed `0` and `1` (Q);
- P and Q again with `submitAs: 'json'` (DataTables 3 only; DataTables 2 stops there, as at case M).

| Case | `columns[i][data]` sent | Selection sent | `searchPanesLast` | Panes |
| --- | --- | --- | --- | --- |
| P | `user.name`, `status` | `searchPanes[user.name][0]=ann`, then `searchPanes[status][0]=open` too | `user.name`, then `status` | both listed |
| P2 | as P | `searchPanes[status][0]=open` only | `status` | Name "No data available in table" |
| Q | `0`, `1` | `searchPanes[0][0]=ann`, then `searchPanes[1][0]=open` too | `0`, then `1` | both listed |
| P, JSON | `"user.name"`, `"status"` | `{"user.name": {"0": "ann"}, "status": {}}` | `"user.name"` | both listed |
| Q, JSON | `0`, `1` (JSON numbers) | `{"0": {"0": "ann"}, "1": {}}` | `"0"`, then `"1"` (text) | both listed |

- The first segment under `searchPanes` is the column's `data` as it is, a dot or a number included, and the answer's
  list is read by that flat text: a nested key is not found (P2). `searchPanes_null` carries the same key.
- `searchPanesLast` is text in a JSON body too, though `columns[i].data` is a JSON number there: SearchPanes itself
  never sends it as a number.
- What follows (owner-approved PRD-P7 first sentence, 2026-12-03): the parser reads that segment as a key, as a JSON
  body holds it, not as a path or an index (PRD-P7); a whole number naming a column in `searchPanesLast` or `origData`
  is read as its text, for a client that builds its own request (PRD-P20).

## The harness

`node run338.cjs <jsdom package dir> <datatables.net package dir> <datatables.net-select package dir>
<datatables.net-searchpanes package dir> [<jquery package dir>]`, from outside every package directory. It prints a
header line and one JSON line per case. On DataTables 2 the run stops at case M (the `ajax.data` pitfall), after every
form case.

```js
'use strict';
// usage: node run338.cjs <jsdomPkgDir> <dataTablesPkgDir> <selectPkgDir> <searchPanesPkgDir> [<jqueryPkgDir>]
// Runs SearchPanes under server-side processing and records what it sends and what it reads from the answer:
// which answers must carry `searchPanes.options`, the empty option, the values "0", "false" and "", a column whose
// `name` differs from `data`, a column with no list, a label holding markup, cascadePanes and viewTotal.
const fs = require('node:fs');
const path = require('node:path');
const [jsdomDir, dtDir, selDir, spDir, jqDir] = process.argv.slice(2);
const { JSDOM, VirtualConsole } = require(jsdomDir);
const ver = (d) => JSON.parse(fs.readFileSync(path.join(d, 'package.json'), 'utf8')).version;
const SRC = [
  ...(jqDir ? [path.join(jqDir, 'dist/jquery.js')] : []),
  path.join(dtDir, 'js/dataTables.js'),
  path.join(selDir, 'js/dataTables.select.js'),
  path.join(spDir, 'js/dataTables.searchPanes.js'),
].map((f) => fs.readFileSync(f, 'utf8'));

const opt = (label, value, total, count = total) => ({ label, value, total, count });
const STATUS = [opt('open', 'open', 2), opt('closed', 'closed', 1)];
const ROWS = [
  { status: 'open', owner: 'ann', flag: '0' },
  { status: 'open', owner: 'bob', flag: 'false' },
  { status: 'closed', owner: 'ann', flag: '' },
];
const COLS = [{ data: 'status', title: 'Status' }, { data: 'owner', title: 'Owner' }];

// `options(n)` gives the answer's searchPanes.options for the n-th request (0 = first draw), or null for no key.
// `steps` are [pane title, option label, ctrl] clicks; each is followed by a wait and a snapshot.
const CASES = [
  { id: 'A no searchPanes key in any answer', columns: COLS, options: () => null, steps: [] },
  { id: 'B options on every answer; one value, then a second with ctrl',
    columns: COLS, options: () => ({ status: STATUS, owner: [opt('ann', 'ann', 2), opt('bob', 'bob', 1)] }),
    steps: [['Status', 'open', false], ['Status', 'closed', true], ['Owner', 'ann', false]] },
  { id: 'C options on the first answer only', columns: COLS,
    options: (n) => (n === 0 ? { status: STATUS, owner: [opt('ann', 'ann', 2)] } : null),
    steps: [['Status', 'open', false], ['Status', 'closed', true]] },
  { id: 'D a column with no entry in the options', columns: COLS, options: () => ({ status: STATUS }),
    steps: [['Status', 'open', false]] },
  { id: 'E empty option and the values "0", "false", ""', columns: [{ data: 'flag', title: 'Flag' }],
    options: () => ({ flag: [opt('', null, 1), opt('0', '0', 1), opt('false', 'false', 1), opt('(blank)', '', 1)] }),
    steps: [['Flag', '0', false], ['Flag', 'false', false], ['Flag', '(blank)', false], ['Flag', 'Empty', false]] },
  { id: 'E2 values as JSON number 0 and boolean false', columns: [{ data: 'flag', title: 'Flag' }],
    options: () => ({ flag: [opt('zero', 0, 1), opt('no', false, 1), opt('one', 1, 1)] }),
    steps: [['Flag', 'zero', false], ['Flag', 'no', false], ['Flag', 'one', false]] },
  { id: 'C2 later answers carry a different list', columns: COLS,
    options: (n) => (n === 0 ? { status: STATUS, owner: [opt('ann', 'ann', 2)] }
      : { status: [opt('open', 'open', 5), opt('reopened', 'reopened', 1)], owner: [opt('ann', 'ann', 2)] }),
    steps: [['Status', 'open', false], ['Owner', 'ann', false]] },
  { id: 'F name differs from data', columns: [{ data: 'status', name: 'state', title: 'Status' }],
    options: () => ({ status: STATUS }), steps: [['Status', 'open', false]] },
  { id: 'G options keyed by name only', columns: [{ data: 'status', name: 'state', title: 'Status' }],
    options: () => ({ state: STATUS }), steps: [] },
  { id: 'H a label holding markup', columns: [{ data: 'status', title: 'Status' }],
    options: () => ({ status: [opt('<b id="inj">open</b>', 'open', 2)] }), steps: [] },
  { id: 'I default threshold, no show flag', columns: COLS, show: false,
    options: () => ({ status: STATUS, owner: [opt('ann', 'ann', 2), opt('bob', 'bob', 1)] }), steps: [] },
  { id: 'K cascadePanes', columns: COLS, sp: { cascadePanes: true },
    options: (n) => ({ status: [opt('open', 'open', 2, n), opt('closed', 'closed', 1, 0)], owner: [opt('ann', 'ann', 2, 1)] }),
    steps: [['Status', 'open', false]] },
  { id: 'L viewTotal', columns: COLS, sp: { viewTotal: true },
    options: () => ({ status: [opt('open', 'open', 2, 1), opt('closed', 'closed', 1, 0)], owner: [opt('ann', 'ann', 2, 1)] }),
    steps: [['Status', 'open', false]] },
  { id: 'M JSON body', columns: COLS, json: true, options: () => ({ status: STATUS }),
    steps: [['Status', 'open', false], ['Status', 'closed', true]] },
  { id: 'M2 JSON body, empty option and "0"', columns: [{ data: 'flag', title: 'Flag' }], json: true,
    options: () => ({ flag: [opt('', null, 1), opt('0', '0', 1), opt('(blank)', '', 1), opt('zero', 0, 1)] }),
    steps: [['Flag', 'Empty', false], ['Flag', '(blank)', false], ['Flag', '0', false], ['Flag', 'zero', false]] },
];

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function spParams(body) {
  if (body.startsWith('{')) {
    const j = JSON.parse(body);
    return Object.fromEntries(Object.entries(j).filter(([k]) => k.startsWith('searchPanes')));
  }
  return Object.fromEntries([...new URLSearchParams(body)].filter(([k]) => k.startsWith('searchPanes')));
}

function panes(doc, win) {
  return [...doc.querySelectorAll('div.dtsp-searchPane')].map((p) => {
    const hidden = (() => { for (let e = p; e && e.nodeType === 1; e = e.parentElement) {
      if (win.getComputedStyle(e).display === 'none' || e.classList.contains('dtsp-hidden')) return true; } return false; })();
    const box = p.querySelector('input.dtsp-search, input');
    return {
      title: box ? box.getAttribute('placeholder') : null,
      hidden,
      rows: [...p.querySelectorAll('tbody tr')].map((tr) => ({
        name: tr.querySelector('span.dtsp-name') ? tr.querySelector('span.dtsp-name').innerHTML : tr.textContent.trim(),
        pill: tr.querySelector('span.dtsp-pill') ? tr.querySelector('span.dtsp-pill').textContent : null,
        selected: tr.classList.contains('selected'),
      })),
    };
  });
}

async function runCase(c) {
  const errors = [];
  const vc = new VirtualConsole();
  vc.on('jsdomError', (e) => errors.push(String(e && (e.detail || e.message || e)).split('\n')[0]));
  vc.on('error', (...a) => errors.push(a.join(' ').split('\n')[0]));
  vc.on('warn', (...a) => errors.push('warn: ' + a.join(' ').split('\n')[0]));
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
      const n = requests.length;
      requests.push(body);
      const answer = { draw, recordsTotal: ROWS.length, recordsFiltered: ROWS.length, data: ROWS };
      const o = c.options(n);
      if (o !== null) answer.searchPanes = { options: o };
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
  const conf = {
    serverSide: true,
    ajax: { url: '/data', type: 'POST' },
    layout: { top1: { searchPanes: c.sp || {} } },
    columns: c.columns,
  };
  if (c.show !== false) conf.columnDefs = [{ searchPanes: { show: true }, targets: '_all' }];
  const cfg = win.eval('(' + JSON.stringify(conf) + ')');
  if (c.json) {
    if (ver(dtDir).startsWith('3')) cfg.ajax.submitAs = 'json';
    else { cfg.ajax.contentType = 'application/json'; cfg.ajax.data = win.eval('(d) => JSON.stringify(d)'); }
  }
  const init = new Promise((r) => { cfg.initComplete = () => r(); });
  new win.DataTable('#t', cfg);
  await init; await sleep(300);
  const doc = win.document;
  const snaps = [{ after: 'init', requests: requests.length, sent: spParams(requests.at(-1) || ''), panes: panes(doc, win) }];
  for (const [title, label, ctrl] of c.steps) {
    const before = requests.length;
    const pane = [...doc.querySelectorAll('div.dtsp-searchPane')].find((p) => {
      const box = p.querySelector('input');
      return box && box.getAttribute('placeholder') === title;
    });
    const tr = pane && [...pane.querySelectorAll('tbody tr')].find((r) => {
      const s = r.querySelector('span.dtsp-name');
      return s && s.textContent === label;
    });
    if (!tr) { snaps.push({ after: `${title}:${label}`, error: 'no such row', panes: panes(doc, win) }); continue; }
    const td = tr.querySelector('td');
    for (const type of ['mousedown', 'mouseup', 'click']) {
      td.dispatchEvent(new win.MouseEvent(type, { bubbles: true, cancelable: true, ctrlKey: ctrl, metaKey: ctrl }));
    }
    await sleep(600);
    snaps.push({ after: `${title}:${label}${ctrl ? ' (ctrl)' : ''}`, newRequests: requests.length - before,
      sent: requests.length > before ? spParams(requests.at(-1)) : null, panes: panes(doc, win) });
  }
  const injected = !!doc.getElementById('inj');
  win.close();
  return { id: c.id, snaps, injected, errors };
}

setTimeout(() => { console.error('TIMEOUT'); process.exit(2); }, 120000).unref();
(async () => {
  const head = { node: process.version, jsdom: ver(jsdomDir), datatables: ver(dtDir), select: ver(selDir),
    searchpanes: ver(spDir) };
  if (jqDir) head.jquery = ver(jqDir);
  console.log(JSON.stringify(head));
  for (const c of CASES) console.log(JSON.stringify(await runCase(c)));
})().catch((e) => { console.error(e); process.exit(1); });
```
