# 023: ColumnControl's and SearchBuilder's option lists

This is the record of issue #343, step (f) of #320: how the option lists of PRD-R8 reach ColumnControl's `searchList`
and SearchBuilder's `=` select. Nothing here is a requirement. Every line marked [RUN] was run on 2026-11-30; [READ]
is from the source named. SearchBuilder's side was run for decision 017, which holds those runs.

The decisions (the advisor's read, the owner's answers, recorded on #343):

- ColumnControl's lists go on every answer `fetch` returns, a refused one included, for each request column whose
  declared column has `options=True`, keyed by the request column's `name`, else its `data`. A column over
  `max_options` has no entry.
- SearchBuilder's lists go on every answer that is not refused, but only when the table is built with
  `searchbuilder_options=True`, keyed by `data`. Nothing is inferred from the request.
- An entry is `{label, value}`, the label HTML-escaped as in a SearchPanes entry. ColumnControl's empty entry is
  `{label: '', value: ''}`; SearchBuilder's lists have none.

## What ColumnControl does with the answer's list

[RUN] in jsdom 31.0.1 on node v26.13.1, with datatables.net 3.1.6 and datatables.net-columncontrol 2.1.3, and with
datatables.net 2.3.8, datatables.net-columncontrol 1.2.1 and jQuery 3.7.1; the packages and jsdom as in decision 017.
One column, `data` and `name` `status`, a `searchList` with no static options, under server-side processing with a
form body. Each case answers the first draw with the list below, ticks Open (the answer re-sends the list), answers
the next draw as the case says, and then one more draw with the list. Both majors gave the same, with no jsdom error:

| Case | Answer after the tick | The list after it | Its dropdown | Sent on the next draw |
| --- | --- | --- | --- | --- |
| list again | `columnControl: {status: [...]}` | the three entries, Open ticked | shown | `open` |
| error, no key | `error` and `errorCode`, no `columnControl` | empty | shown | nothing: the tick is lost |
| key, no entry | `columnControl: {}` | hidden, Open still ticked | hidden, also after the list comes back | `open` |
| no key | no `columnControl` | empty | shown | nothing: the tick is lost |

- The list sent was `[{label: 'a&lt;b', value: 'a<b'}, {label: '', value: ''}, {label: 'Open', value: 'open'}]`. The
  buttons showed `a<b`, `Empty` and `Open`, in that order: the label is written as HTML, so an escaped label shows its
  text, and the entry whose value is `''` is ColumnControl's Empty button [RUN].
- ColumnControl reloads a list from every answer and looks the column up by `name`, then `data`, then position
  [READ, `js/dataTables.columnControl.js` of 2.1.3, :2184-2250; decision 007]. An idle list adds nothing to a form
  body (decision 007), so a request does not show which columns have a list [RUN, decision 007].
- So an answer without the key, an error answer included, silently drops the user's ticks from the next request: the
  lists go on every answer, refused ones too. A column over `max_options` gets the hidden list of "key, no entry",
  which over the cap from the first draw never shows; only a column that crosses the cap during a session leaves a
  tick that stays applied out of sight. An empty list (`[]`) instead would show "No options" and drop the tick.

## SearchBuilder

From decision 017 [RUN]: SearchBuilder keeps the lists of the last answer that carried `searchBuilder.options`, so a
refused answer needs none. It decides between a select and a text box once per criterion and kind, from the first
column picked, so a list for one column and none for the next makes it throw a `TypeError` when a criterion moves
between them. Which columns the builder offers is the page's `columns` setting, which the server cannot see. An
inference from the request would turn every select off when any offered column has no list (a free-text column over
the cap, a float, a hooked column), so the app says it: `searchbuilder_options=True` means that the page's
SearchBuilder offers only listed columns and dates. A value picked from a list is HTML-escaped by SearchBuilder 2
(DataTables 3) and read back by PRD-F27 (decision 017, #348).

## The cost

Every answer reads the lists of its listed columns, whatever extension the page uses: one read per column feeds
SearchPanes', ColumnControl's and SearchBuilder's keys, and an `OptionsCache` (PRD-C19, decision 021) keeps it for
its TTL. A page that uses SearchPanes only pays for a key it does not read; a switch to turn ColumnControl's lists off
waits for an adopter who needs it.

## The harness

`node run343cc.cjs <jsdom package dir> <datatables.net package dir> <datatables.net-columncontrol package dir>
[<jquery package dir>]`, from outside every package directory. It prints one JSON line per case; `sent` holds the list
values of each request, `errors` jsdom's errors.

```js
'use strict';
// usage: node run343cc.cjs <jsdomPkgDir> <dataTablesPkgDir> <columnControlPkgDir> [<jqueryPkgDir>]
// ColumnControl searchList with options from the answer: how an HTML-escaped label shows, and what happens to a
// ticked option when an answer re-sends the list, carries an error and no list, has the key but no entry, or no key.
const fs = require('node:fs');
const path = require('node:path');
const [jsdomDir, dtDir, ccDir, jqDir] = process.argv.slice(2);
const { JSDOM, VirtualConsole } = require(jsdomDir);
const ver = d => JSON.parse(fs.readFileSync(path.join(d, 'package.json'), 'utf8')).version;
const DT_SRC = fs.readFileSync(path.join(dtDir, 'js/dataTables.js'), 'utf8');
const CC_SRC = fs.readFileSync(path.join(ccDir, 'js/dataTables.columnControl.js'), 'utf8');
const JQ_SRC = jqDir ? fs.readFileSync(path.join(jqDir, 'dist/jquery.js'), 'utf8') : null;

const ROWS = [{ status: 'open' }, { status: 'a<b' }, { status: '' }];
const LIST = [
  { label: 'a&lt;b', value: 'a<b' },
  { label: '', value: '' },
  { label: 'Open', value: 'open' },
];
// What the answer after the tick holds, beside draw/records/data.
const AFTER = {
  'list again': { columnControl: { status: LIST } },
  'error, no key': { error: 'The search could not be read.', errorCode: 'invalid_filter' },
  'key, no entry': { columnControl: {} },
  'no key': {},
};

const tick = () => new Promise(r => setTimeout(r, 0));

function hidden(el) {
  const win = el.ownerDocument.defaultView;
  for (let e = el; e && e.nodeType === 1; e = e.parentElement) {
    if (win.getComputedStyle(e).display === 'none') return true;
  }
  return false;
}

function openList(doc) {
  const dd = doc.querySelector('thead span.dtcc > button.dtcc-button_dropdown');
  if (!dd) return null;
  dd.click();
  const pop = doc.querySelector('div.dtcc-dropdown');
  return { dd, list: pop && pop.querySelector('div.dtcc-list') };
}

function snap(doc) {
  const o = openList(doc);
  if (!o) return { dropdown: 'absent' };
  const btns = o.list ? [...o.list.querySelectorAll('div.dtcc-list-buttons > button.dtcc-button')] : [];
  const out = {
    dropdown: hidden(o.dd) ? 'hidden' : 'shown',
    list: !o.list ? 'absent' : hidden(o.list) ? 'hidden' : 'shown',
    shown: btns.map(b => b.querySelector('span.dtcc-button-text').textContent),
    html: btns.map(b => b.querySelector('span.dtcc-button-text').innerHTML),
    ticked: btns.filter(b => b.classList.contains('dtcc-button_active'))
      .map(b => b.querySelector('span.dtcc-button-text').textContent),
  };
  doc.body.click();
  return out;
}

function clickOption(doc, text) {
  const o = openList(doc);
  const btn = [...o.list.querySelectorAll('div.dtcc-list-buttons > button.dtcc-button')]
    .find(b => b.querySelector('span.dtcc-button-text').textContent === text);
  btn.click();
  doc.body.click();
}

function listSent(body) {
  const p = new URLSearchParams(body);
  return [...p.keys()].filter(k => k.includes('[list]')).map(k => p.get(k));
}

async function runCase(id, after) {
  const errors = [];
  const vc = new VirtualConsole();
  vc.on('jsdomError', e => errors.push(String(e.message || e)));
  vc.on('error', e => errors.push(String(e)));
  const dom = new JSDOM('<!doctype html><html><body><table id="t"><thead><tr><th>Status</th></tr></thead>'
    + '<tbody></tbody></table></body></html>',
  { url: 'http://localhost/', runScripts: 'outside-only', pretendToBeVisual: true, virtualConsole: vc });
  const win = dom.window;
  const requests = [];
  let mode = 'list again';
  class FakeXHR {
    constructor() { this.readyState = 0; this.status = 0; this.statusText = ''; this.responseText = ''; this.headers = {}; }
    open(method, url) { this.method = method; this.url = url; this.readyState = 1; }
    setRequestHeader(k, v) { this.headers[k] = v; }
    getAllResponseHeaders() { return 'content-type: application/json'; }
    getResponseHeader(k) { return k.toLowerCase() === 'content-type' ? 'application/json' : null; }
    abort() {}
    send(body) {
      requests.push(listSent(body));
      const draw = Number(new URLSearchParams(body).get('draw'));
      const answer = { draw, recordsTotal: ROWS.length, recordsFiltered: ROWS.length, data: ROWS, ...AFTER[mode] };
      setTimeout(() => {
        this.readyState = 4; this.status = 200; this.statusText = 'OK';
        this.responseText = JSON.stringify(answer);
        if (this.onreadystatechange) this.onreadystatechange();
        if (this.onload) this.onload();
      }, 0);
    }
  }
  win.XMLHttpRequest = FakeXHR;
  win.ResizeObserver = class { observe() {} unobserve() {} disconnect() {} };
  win.IntersectionObserver = class { observe() {} unobserve() {} disconnect() {} takeRecords() { return []; } };
  if (JQ_SRC) win.eval(JQ_SRC);
  win.eval(DT_SRC);
  win.eval(CC_SRC);
  win.DataTable.ext.errMode = 'none';
  const cfg = win.eval('(' + JSON.stringify({
    serverSide: true,
    ajax: { url: '/data', type: 'POST' },
    columns: [{ data: 'status', name: 'status', title: 'Status', columnControl: [[{ extend: 'searchList' }]] }],
  }) + ')');
  const init = new Promise(r => { cfg.initComplete = () => r(); });
  const dt = new win.DataTable('#t', cfg);
  await init; await tick(); await tick();
  const first = snap(win.document);
  // Tick "Open": the click draws, the answer re-sends the list.
  let drawn = new Promise(r => dt.one('draw', () => r()));
  clickOption(win.document, 'Open');
  await drawn; await tick(); await tick();
  const ticked = snap(win.document);
  // The next answer is the case's.
  mode = id;
  const xhrDone = new Promise(r => dt.one('xhr', () => r()));
  dt.draw();
  await xhrDone; await tick(); await tick(); await tick();
  const afterCase = snap(win.document);
  // One more draw, answered with the list again: is "open" still sent?
  mode = 'list again';
  drawn = new Promise(r => dt.one('draw', () => r()));
  dt.draw();
  await drawn; await tick(); await tick();
  const next = snap(win.document);
  win.close();
  return { case: id, first, ticked, afterCase, next, sent: requests, errors };
}

setTimeout(() => { console.error('TIMEOUT'); process.exit(2); }, 30000).unref();
(async () => {
  console.log(JSON.stringify({
    node: process.version, jsdom: ver(jsdomDir), datatables: ver(dtDir), columncontrol: ver(ccDir),
    jquery: jqDir ? ver(jqDir) : null,
  }));
  for (const id of Object.keys(AFTER)) console.log(JSON.stringify(await runCase(id, AFTER[id])));
})().catch(e => { console.error(e); process.exit(1); });
```
