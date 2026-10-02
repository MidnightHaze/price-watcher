"""Browser GUI for the price watcher.

Start:  python gui.py        (opens http://127.0.0.1:8765 in your browser)

Everything the GUI does goes through watch.py and watchlist.yaml, so the
scheduled task and the GUI always see the same watchlist and history.
Only reachable from this PC (bound to 127.0.0.1).
"""

import json
import shutil
import sqlite3
import threading
import traceback
import webbrowser
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import yaml

import watch

PORT = 8765
run_lock = threading.Lock()
run_state = {"running": False, "last": None}


# --------------------------------------------------------------------------
# Data for the page
# --------------------------------------------------------------------------

def listings(cfg):
    con = watch.db()
    rows = con.execute(
        """SELECT s.url, s.price, s.in_stock, s.lowest, s.fails,
                  (SELECT title FROM checks c WHERE c.url=s.url AND title IS NOT NULL
                   ORDER BY checked_at DESC LIMIT 1),
                  (SELECT note FROM checks c WHERE c.url=s.url AND error IS NULL
                   ORDER BY checked_at DESC LIMIT 1),
                  (SELECT MAX(checked_at) FROM checks c WHERE c.url=s.url),
                  (SELECT error FROM checks c WHERE c.url=s.url ORDER BY checked_at DESC LIMIT 1),
                  (SELECT search FROM seen WHERE seen.url=s.url)
           FROM state s WHERE s.url LIKE 'http%'""").fetchall()
    con.close()
    names = {i["url"].strip(): i.get("name") for i in cfg.get("items") or [] if i and i.get("url")}
    shop_names = {s["shop"]: s.get("name") or s["shop"] for s in cfg.get("searches") or [] if s and s.get("shop")}
    out = []
    for url, price, in_stock, lowest, fails, title, note, last, error, search in rows:
        cur = watch.currency_for(url)
        out.append({
            "url": url, "title": names.get(url) or title or url, "shop": watch.shop_for(url)[0],
            "currency": cur, "price": price, "lowest": lowest,
            "landed": watch.landed_zar(price, url, cfg) if cur != "ZAR" else None,
            "in_stock": None if in_stock is None else bool(in_stock), "note": note or "",
            "last": last, "error": error if fails else None, "source": search or "item",
            # Rows for a whole shop only exist to count failed scans; they are not products.
            "kind": "shop" if url in shop_names else "product",
        })
        if url in shop_names:
            out[-1]["title"] = shop_names[url]
    return out


def compare(cfg):
    con = watch.db()
    groups = watch.compare_groups(cfg, con)
    con.close()
    return groups


def history(url):
    con = watch.db()
    rows = con.execute(
        "SELECT checked_at, price, in_stock, note, error FROM checks WHERE url=? ORDER BY checked_at",
        (url,)).fetchall()
    con.close()
    out, last = [], None
    for at, price, in_stock, note, error in rows:
        key = (price, in_stock, note, bool(error))
        if key != last:
            out.append({"at": at, "price": price, "in_stock": in_stock, "note": note, "error": error})
            last = key
    return out


def save_config(cfg):
    backup = watch.WATCHLIST.with_name("watchlist.backup.yaml")
    if not backup.exists():
        shutil.copy(watch.WATCHLIST, backup)  # keeps the original, commented file once
    public, secret = watch.split_secrets(cfg)
    if secret or watch.SECRETS.exists():
        watch.save_secrets(secret)  # topic, addresses, password: never into watchlist.yaml
    with open(watch.WATCHLIST, "w", encoding="utf-8") as f:
        yaml.safe_dump(public, f, sort_keys=False, allow_unicode=True, width=120)
    watch.load_config()  # re-register any new shops


def run_now():
    if not run_lock.acquire(blocking=False):
        return
    run_state["running"] = True
    try:
        watch.run(force=True)  # the button means everything, now
        run_state["last"] = "ok"
    except Exception as e:
        watch.log(f"Run failed: {e}")
        run_state["last"] = str(e)
    finally:
        run_state["running"] = False
        run_lock.release()


def log_tail(n=200):
    try:
        with open(watch.LOG_PATH, encoding="utf-8") as f:
            return f.readlines()[-n:]
    except FileNotFoundError:
        return []


def result_dict(res, url):
    d = asdict(res)
    d["currency"] = watch.currency_for(url)
    cfg = watch.load_config()
    d["landed"] = watch.landed_zar(res.price, url, cfg) if d["currency"] != "ZAR" else None
    return d


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, body, status=200, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body, default=str).encode()
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        try:
            if u.path == "/":
                return self.send(PAGE.encode(), ctype="text/html; charset=utf-8")
            cfg = watch.load_config()
            if u.path == "/api/state":
                return self.send({"config": cfg, "listings": listings(cfg), "compare": compare(cfg),
                                  "running": run_state["running"]})
            if u.path == "/api/history":
                return self.send(history(q["url"][0]))
            if u.path == "/api/log":
                return self.send({"lines": log_tail(), "running": run_state["running"]})
            self.send({"error": "not found"}, 404)
        except Exception as e:
            traceback.print_exc()
            self.send({"error": str(e)}, 500)

    def do_POST(self):
        # Only accept requests from this page, not from other sites open in the browser.
        origin = self.headers.get("Origin")
        if origin and origin not in (f"http://127.0.0.1:{PORT}", f"http://localhost:{PORT}"):
            return self.send({"error": "forbidden"}, 403)
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        try:
            if self.path == "/api/config":
                save_config(body)
                return self.send({"ok": True})
            if self.path == "/api/test":
                watch.load_config()
                shop, res = watch.check(body["url"].strip(), body.get("adapter") or None)
                return self.send({"shop": shop, **result_dict(res, body["url"])})
            if self.path == "/api/test-search":
                cfg = watch.load_config()
                s = {**(cfg.get("search_defaults") or {}), **body}
                found = watch.search_shop(s)
                return self.send([{"url": u, **result_dict(r, u)} for u, r in found.items()])
            if self.path == "/api/detect":
                return self.send(watch.detect_platform(body["url"].strip()))
            if self.path == "/api/run":
                threading.Thread(target=run_now, daemon=True).start()
                return self.send({"ok": True})
            if self.path == "/api/summary":
                con = watch.db()
                watch.send_summary(watch.load_config(), con)
                con.close()
                return self.send({"ok": True})
            if self.path == "/api/test-alert":
                watch.notify(watch.load_config(), "Price watcher test", "If you can read this, alerts work.")
                return self.send({"ok": True})
            self.send({"error": "not found"}, 404)
        except Exception as e:
            traceback.print_exc()
            self.send({"error": str(e)}, 500)


PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="icon" href="data:,">
<title>Price Watcher</title>
<style>
:root{--bg:#f6f7f9;--card:#fff;--fg:#1d2330;--muted:#6b7280;--line:#e3e6eb;--accent:#2f6fdb;
--good:#1a7f45;--bad:#b3261e;--warn:#9a6700;--chip:#eef1f5}
@media (prefers-color-scheme:dark){:root{--bg:#14161a;--card:#1c1f25;--fg:#e6e8ec;--muted:#9aa1ad;
--line:#2c3038;--accent:#6ea0ff;--good:#57c785;--bad:#ff7b72;--warn:#e3b341;--chip:#262a31}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);
font:14px/1.45 system-ui,-apple-system,Segoe UI,sans-serif}
header{display:flex;gap:12px;align-items:center;padding:12px 16px;background:var(--card);
border-bottom:1px solid var(--line);position:sticky;top:0;z-index:2;flex-wrap:wrap}
h1{font-size:16px;margin:0 12px 0 0}nav{display:flex;gap:4px;flex-wrap:wrap}
nav button{background:none;border:0;color:var(--muted);padding:6px 10px;border-radius:6px;cursor:pointer;font:inherit}
nav button.on{background:var(--chip);color:var(--fg);font-weight:600}
.spacer{flex:1}main{padding:16px;max-width:1300px;margin:0 auto}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px;margin-bottom:14px}
.card h2{font-size:14px;margin:0 0 10px}
table{width:100%;border-collapse:collapse}th,td{text-align:left;padding:6px 8px;border-bottom:1px solid var(--line);vertical-align:top}
th{color:var(--muted);font-weight:500;font-size:12px}td.num,th.num{text-align:right;white-space:nowrap}
tr.click{cursor:pointer}tr.click:hover{background:var(--chip)}
a{color:var(--accent);text-decoration:none}
.in{color:var(--good);font-weight:600}.out{color:var(--muted)}.err{color:var(--bad)}.pre{color:var(--warn);font-weight:600}
.chip{display:inline-block;background:var(--chip);border-radius:10px;padding:1px 8px;font-size:12px;color:var(--muted)}
button.btn{background:var(--accent);color:#fff;border:0;border-radius:6px;padding:7px 12px;cursor:pointer;font:inherit}
button.sec{background:var(--chip);color:var(--fg)}button.danger{background:none;border:0;color:var(--bad);padding:4px 6px;cursor:pointer;font:inherit}
button:disabled{opacity:.5}
.form{display:grid;grid-template-columns:repeat(auto-fill,minmax(220px,1fr));gap:10px}
label{display:flex;flex-direction:column;gap:3px;font-size:12px;color:var(--muted)}
label.wide{grid-column:1/-1}label.check{flex-direction:row;align-items:center;gap:6px}
input,select,textarea{font:inherit;color:var(--fg);background:var(--bg);border:1px solid var(--line);border-radius:6px;padding:6px 8px}
textarea{min-height:64px}.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-top:10px}
.muted{color:var(--muted)}pre.log{white-space:pre-wrap;font:12px/1.4 ui-monospace,Consolas,monospace;max-height:70vh;overflow:auto;margin:0}
#toast{position:fixed;bottom:16px;left:50%;transform:translateX(-50%);background:var(--fg);color:var(--bg);
padding:8px 14px;border-radius:8px;display:none;z-index:9}
.result{margin-top:10px;font-size:13px}.scroll{overflow-x:auto}
input[type=search]{min-width:220px}
</style></head><body>
<header><h1>Price Watcher</h1>
<nav id="tabs"></nav><span class="spacer"></span>
<span id="runstate" class="muted"></span>
<button class="btn" id="runbtn" onclick="runNow()">Check everything now</button></header>
<main id="main"></main><div id="toast"></div>
<script>
let S = null, tab = localStorageGet('tab') || 'dashboard', editItem = null, editSearch = null, histUrl = null;
const TABS = [['dashboard','Products'],['compare','Compare'],['items','My items'],['shops','Shops'],['settings','Settings'],['log','Log']];
function localStorageGet(k){try{return localStorage.getItem(k)}catch(e){return null}}
function localStorageSet(k,v){try{localStorage.setItem(k,v)}catch(e){}}
const $ = s => document.querySelector(s);
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const R = p => p == null ? '?' : 'R ' + Number(p).toLocaleString('en-ZA',{minimumFractionDigits:2,maximumFractionDigits:2});
const price = x => x.currency === 'ZAR' ? R(x.price) : `${x.currency} ${Number(x.price ?? 0).toFixed(2)}`;
function stock(x){ if (x.error) return '<span class="err">error</span>';
  if (x.in_stock) return x.note === 'pre-order' ? '<span class="pre">pre-order</span>' : '<span class="in">in stock</span>';
  if (x.in_stock === false) return `<span class="out">${x.note === 'in-store only' ? 'in-store only' : 'out'}</span>`;
  return '<span class="muted">?</span>'; }
function toast(t){const e=$('#toast');e.textContent=t;e.style.display='block';clearTimeout(e._t);e._t=setTimeout(()=>e.style.display='none',3000)}
async function api(path, body){
  const r = await fetch(path, body === undefined ? {} : {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  const j = await r.json(); if (!r.ok) throw new Error(j.error || r.status); return j; }
async function load(){ S = await api('/api/state'); render(); }
async function saveCfg(msg){ await api('/api/config', S.config); toast(msg || 'Saved'); await load(); }
function setTab(t){ tab = t; localStorageSet('tab', t); render(); }
function render(){
  $('#tabs').innerHTML = TABS.map(([k,l]) => `<button class="${k===tab?'on':''}" onclick="setTab('${k}')">${l}</button>`).join('');
  $('#runbtn').disabled = S.running; $('#runstate').textContent = S.running ? 'Checking…' : '';
  $('#main').innerHTML = ({dashboard, compare: compareView, items, shops, settings, log: logView})[tab]();
  if (tab === 'log') loadLog();
}

// ---------- Products ----------
function dashboard(){
  const f = (localStorageGet('filter') || '').toLowerCase();
  const products = S.listings.filter(x => x.kind === 'product');
  const broken = S.listings.filter(x => x.error);
  const rows = products.filter(x => !f || (x.title + ' ' + x.shop).toLowerCase().includes(f))
    .sort((a,b) => (b.in_stock === true) - (a.in_stock === true) || a.title.localeCompare(b.title));
  const inStock = products.filter(x => x.in_stock).length;
  return (broken.length ? `<div class="card"><details><summary class="err">${broken.length} page${broken.length > 1 ? 's' : ''} couldn't be read on the last check</summary>
    <table>${broken.map(x => `<tr><td>${esc(x.title)}</td><td class="muted">${esc(x.error)}</td></tr>`).join('')}</table>
    <p class="muted">A shop's own error (blocked, site down) usually clears by itself. If one keeps failing, test it under My items or Shops.</p></details></div>` : '') +
  `<div class="card"><div class="row" style="margin:0 0 10px">
    <input type="search" placeholder="Filter by name or shop" value="${esc(f)}" oninput="localStorageSet('filter',this.value);render();this.focus();this.setSelectionRange(this.value.length,this.value.length)">
    <span class="muted">${products.length} products tracked, ${inStock} in stock</span></div>
    ${products.length ? '' : '<p class="muted">Nothing checked yet. Press "Check everything now".</p>'}
    <div class="scroll"><table><tr><th>Product</th><th>Shop</th><th class="num">Price</th><th class="num">In rand, landed</th>
    <th class="num">Lowest seen</th><th>Stock</th><th>Checked</th></tr>
    ${rows.map(x => `<tr class="click" onclick="showHist('${esc(x.url)}')"><td><a href="${esc(x.url)}" target="_blank" onclick="event.stopPropagation()">${esc(x.title)}</a>
      ${x.source !== 'item' ? `<span class="chip">${esc(x.source)}</span>` : ''}</td><td>${esc(x.shop)}</td>
      <td class="num">${x.price == null ? '?' : price(x)}</td><td class="num">${x.landed ? R(x.landed) : ''}</td>
      <td class="num">${x.lowest == null ? '' : x.currency === 'ZAR' ? R(x.lowest) : x.currency + ' ' + Number(x.lowest).toFixed(2)}</td>
      <td>${stock(x)}</td><td class="muted">${esc((x.last || '').replace('T',' ').slice(5,16))}</td></tr>
      ${histUrl === x.url ? '<tr><td colspan="7" id="hist" class="muted">Loading history…</td></tr>' : ''}`).join('')}
    </table></div></div>`;
}
async function showHist(url){
  histUrl = histUrl === url ? null : url; render(); if (!histUrl) return;
  const h = await api('/api/history?url=' + encodeURIComponent(url));
  $('#hist').innerHTML = '<b>Changes seen</b><br>' + h.map(r => `${esc(r.at.replace('T',' '))} &nbsp; ${r.error ? '<span class="err">error: ' + esc(r.error) + '</span>' :
    `${r.price == null ? '?' : r.price.toFixed(2)} &nbsp; ${r.in_stock ? 'in stock' : r.in_stock === 0 ? 'out' : '?'} ${esc(r.note || '')}`}`).join('<br>');
}

// ---------- Compare ----------
function compareView(){
  const groups = S.config.compare || [];
  return Object.entries(S.compare).map(([name, list]) => `<div class="card"><h2>${esc(name)}</h2>
    ${list.length ? `<div class="scroll"><table><tr><th class="num">In rand, landed</th><th>Stock</th><th>Shop</th><th>Product</th><th class="num">Shop price</th></tr>
    ${list.map(x => `<tr><td class="num"><b>${R(x.landed)}</b></td><td>${stock(x)}</td><td>${esc(x.shop)}</td>
      <td><a href="${esc(x.url)}" target="_blank">${esc(x.title)}</a></td><td class="num">${x.currency === 'ZAR' ? '' : price(x)}</td></tr>`).join('')}</table></div>`
    : '<p class="muted">Nothing matched yet.</p>'}</div>`).join('') +
  `<div class="card"><h2>Comparison groups</h2><p class="muted">Products whose title or link matches the pattern are compared, in rand, across every shop.</p>
    <table><tr><th>Name</th><th>Matches</th><th>Excludes</th><th></th></tr>
    ${groups.map((g,i) => `<tr><td><input value="${esc(g.name)}" onchange="S.config.compare[${i}].name=this.value"></td>
      <td><input value="${esc(g.match)}" onchange="S.config.compare[${i}].match=this.value"></td>
      <td><input value="${esc(g.exclude || '')}" onchange="S.config.compare[${i}].exclude=this.value||undefined"></td>
      <td><button class="danger" onclick="S.config.compare.splice(${i},1);saveCfg('Removed')">Remove</button></td></tr>`).join('')}</table>
    <div class="row"><button class="btn sec" onclick="(S.config.compare=S.config.compare||[]).push({name:'New group',match:'30th.*something'});render()">Add group</button>
    <button class="btn" onclick="saveCfg()">Save groups</button></div></div>`;
}

// ---------- Schedules (shared by items and shops) ----------
const EVERY = ['15m','30m','1h','2h','4h','6h','12h','1d'];
const everyLabel = v => ({m:' min',h:' h',d:' day'})[v.slice(-1)] ? v.slice(0,-1) + ({m:' min',h:' h',d:' day'})[v.slice(-1)] : v;
function scheduleFields(p, e){
  const def = S.config.default_every || '2h';
  const opts = ['', ...EVERY, ...(e.every && !EVERY.includes(String(e.every)) ? [String(e.every)] : [])];
  return `<label>Check every<select id="${p}_every">${opts.map(v => `<option value="${v}" ${v===String(e.every||'')?'selected':''}>${v ? everyLabel(v) : 'default (' + everyLabel(def) + ')'}</option>`).join('')}</select></label>
    <label>Only between (optional)<input id="${p}_window" value="${esc(e.only_between)}" placeholder="e.g. 07:00-23:00"></label>`; }
function readSchedule(p, x){
  const every = $('#' + p + '_every').value, win = $('#' + p + '_window').value.trim();
  if (win && !/^\s*\d{1,2}(:\d\d)?\s*-\s*\d{1,2}(:\d\d)?\s*$/.test(win)) throw new Error('"Only between" should look like 07:00-23:00');
  if (every) x.every = every; else delete x.every;
  if (win) x.only_between = win; else delete x.only_between;
  return x; }
const scheduleText = x => [x.every ? 'every ' + everyLabel(String(x.every)) : '', x.only_between ? x.only_between : ''].filter(Boolean).join(', ');
// Start from the entry being edited so settings the form doesn't show (set in watchlist.yaml) survive a save.
function base(edit, formKeys){
  const x = {...(edit || {})}; delete x.index; delete x.adapter_hint;
  formKeys.forEach(k => delete x[k]); return x; }

// ---------- My items ----------
function items(){
  const it = S.config.items || [];
  const e = editItem ?? {};
  return `<div class="card"><h2>${editItem?.index != null ? 'Edit item' : 'Add a product page'}</h2>
    <div class="form">
      <label class="wide">Product link<input id="i_url" value="${esc(e.url)}" placeholder="https://..."></label>
      <label>Name (optional)<input id="i_name" value="${esc(e.name)}"></label>
      <label>Alert at or below price (shop's currency)<input id="i_target" type="number" step="0.01" value="${esc(e.target_price)}"></label>
      <label>Reader<select id="i_adapter">${['','shopify','woocommerce','target','html','browser'].map(a => `<option value="${a}" ${a===(e.adapter||'')?'selected':''}>${a||'automatic'}</option>`).join('')}</select></label>
      ${scheduleFields('i', e)}
      <label class="check"><input type="checkbox" id="i_restock" ${e.restock !== false ? 'checked' : ''}>Alert when back in stock</label>
      <label class="check"><input type="checkbox" id="i_drop" ${e.any_price_drop ? 'checked' : ''}>Alert on every price drop</label>
      <label class="check"><input type="checkbox" id="i_paused" ${e.paused ? 'checked' : ''}>Paused</label>
    </div>
    <div class="row"><button class="btn sec" onclick="testItem()">Test this link</button>
      <button class="btn" onclick="saveItem()">${editItem?.index != null ? 'Save changes' : 'Add to watchlist'}</button>
      ${editItem ? '<button class="btn sec" onclick="editItem=null;render()">Cancel</button>' : ''}</div>
    <div id="i_result" class="result"></div></div>
    <div class="card"><h2>Watched product pages (${it.length})</h2><div class="scroll"><table>
    <tr><th>Name</th><th>Shop</th><th class="num">Alert price</th><th>Options</th><th></th></tr>
    ${it.map((x,i) => `<tr><td><a href="${esc(x.url)}" target="_blank">${esc(x.name || x.url)}</a></td><td>${esc(new URL(x.url).hostname.replace('www.',''))}</td>
      <td class="num">${x.target_price ?? ''}</td><td class="muted">${[x.restock === false ? '' : 'restock', x.any_price_drop ? 'every drop' : '', x.adapter || '', scheduleText(x), x.paused ? 'paused' : ''].filter(Boolean).join(', ')}</td>
      <td style="white-space:nowrap"><button class="btn sec" onclick="editItem={...S.config.items[${i}],index:${i}};render();scrollTo(0,0)">Edit</button>
      <button class="danger" onclick="if(confirm('Remove this item?')){S.config.items.splice(${i},1);saveCfg('Removed')}">Remove</button></td></tr>`).join('')}
    </table></div></div>`;
}
function readItem(){
  const x = {...base(editItem, ['url','name','target_price','restock','any_price_drop','adapter','paused']),
    url: $('#i_url').value.trim(), name: $('#i_name').value.trim() || undefined};
  const t = $('#i_target').value; if (t) x.target_price = Number(t);
  if (!$('#i_restock').checked) x.restock = false;
  if ($('#i_drop').checked) x.any_price_drop = true;
  if ($('#i_adapter').value) x.adapter = $('#i_adapter').value;
  if ($('#i_paused').checked) x.paused = true;
  return readSchedule('i', x); }
async function testItem(){
  const x = readItem(); if (!x.url) return toast('Paste a link first');
  $('#i_result').innerHTML = 'Checking…';
  try { const r = await api('/api/test', {url: x.url, adapter: x.adapter});
    $('#i_result').innerHTML = `<b>${esc(r.title || '(no title found)')}</b><br>${esc(r.shop)} · ${r.price == null ? '<span class="err">no price found</span>' : price(r)}
      ${r.landed ? ' · about ' + R(r.landed) + ' landed' : ''} · ${stock(r)} ${esc(r.note)} <span class="muted">(read with ${esc(r.source)})</span>
      ${r.price == null ? '<br>Try the "browser" reader, which needs Playwright installed.' : ''}`;
    if (!$('#i_name').value && r.title) $('#i_name').value = r.title;
  } catch(e) { $('#i_result').innerHTML = `<span class="err">Couldn't read it: ${esc(e.message)}</span>`; } }
async function saveItem(){
  let x; try { x = readItem(); } catch(e) { return toast(e.message); } if (!x.url) return toast('Paste a link first');
  S.config.items = S.config.items || [];
  if (editItem?.index != null) S.config.items[editItem.index] = x; else S.config.items.push(x);
  editItem = null; await saveCfg('Saved to watchlist'); }

// ---------- Shops ----------
const TARGET_KEY = {'shopify-collection':'collection','shopify-search':'query','woocommerce':'query','listing':'listing','takealot':'query'};
const TARGET_HELP = {'shopify-collection':'Collection names, one per line (the part after /collections/ in the link)',
  'shopify-search':'Search words, one per line (each returns at most 10 products)',
  'woocommerce':'Search words, one per line','takealot':'Search words, one per line','listing':'Category or search page links, one per line'};
function shops(){
  const ss = S.config.searches || [];
  const e = editSearch ?? {type:'woocommerce'};
  const key = TARGET_KEY[e.type]; const targets = [].concat(e[key] ?? []).join('\n');
  const host = e.shop ? safeHost(e.shop) : '';
  const cur = (S.config.shops?.[host]?.currency) || (host.endsWith('.co.za') || !host ? 'ZAR' : 'USD');
  return `<div class="card"><h2>${editSearch?.index != null ? 'Edit shop search' : 'Add a shop'}</h2>
    <p class="muted">Scans a whole shop for products matching your search defaults (set under Settings), including new listings and out-of-stock ones.</p>
    <div class="form">
      <label>Shop link<input id="s_shop" value="${esc(e.shop)}" placeholder="https://shop.co.za"></label>
      <label>Name<input id="s_name" value="${esc(e.name)}"></label>
      <label>How to read it<select id="s_type" onchange="editSearch={...readSearch(),type:this.value};render()">${Object.keys(TARGET_KEY).map(t => `<option ${t===e.type?'selected':''}>${t}</option>`).join('')}</select></label>
      <label>Prices are in<select id="s_cur">${['ZAR','USD','EUR','GBP'].map(c => `<option ${c===cur?'selected':''}>${c}</option>`).join('')}</select></label>
      <label class="wide">${TARGET_HELP[e.type]}<textarea id="s_targets">${esc(targets)}</textarea></label>
      ${e.type === 'listing' ? `<label>Only product links containing (optional)<input id="s_link" value="${esc(e.link_pattern)}" placeholder="/products/"></label>` : ''}
      <label>Only products matching all of (optional, overrides Settings)<input id="s_match" value="${esc([].concat(e.match||[]).join(', '))}" placeholder="e.g. pok[eé]mon, 30th"></label>
      <label>Skip products matching (optional, overrides Settings)<input id="s_excl" value="${esc([].concat(e.exclude||[]).join(', '))}" placeholder="e.g. funko, japanese"></label>
      <label>Ignore anything cheaper than (optional)<input id="s_min" type="number" value="${esc(e.min_price)}" placeholder="${esc(S.config.search_defaults?.min_price ?? '')}"></label>
      ${scheduleFields('s', e)}
      <label class="check"><input type="checkbox" id="s_paused" ${e.paused ? 'checked' : ''}>Paused</label>
    </div>
    <div class="row"><button class="btn sec" onclick="detect()">Detect platform</button>
      <button class="btn sec" onclick="testSearch()">Test search</button>
      <button class="btn" onclick="saveSearch()">${editSearch?.index != null ? 'Save changes' : 'Add shop'}</button>
      ${editSearch ? '<button class="btn sec" onclick="editSearch=null;render()">Cancel</button>' : ''}</div>
    <div id="s_result" class="result"></div></div>
    <div class="card"><h2>Shops being scanned (${ss.length})</h2><div class="scroll"><table>
    <tr><th>Name</th><th>Reads with</th><th>Looks at</th><th>Schedule</th><th></th></tr>
    ${ss.map((x,i) => `<tr><td><a href="${esc(x.shop)}" target="_blank">${esc(x.name || x.shop)}</a> ${x.paused ? '<span class="chip">paused</span>' : ''}</td>
      <td class="muted">${esc(x.type)}</td><td class="muted">${esc([].concat(x[TARGET_KEY[x.type]] ?? []).join(', ')).slice(0,120)}</td><td class="muted">${esc(scheduleText(x) || 'default')}</td>
      <td style="white-space:nowrap"><button class="btn sec" onclick="editSearch={...S.config.searches[${i}],index:${i}};render();scrollTo(0,0)">Edit</button>
      <button class="danger" onclick="if(confirm('Stop scanning this shop?')){S.config.searches.splice(${i},1);saveCfg('Removed')}">Remove</button></td></tr>`).join('')}
    </table></div></div>`;
}
function safeHost(u){ try { return new URL(u.includes('://') ? u : 'https://' + u).hostname.replace(/^www\./,''); } catch(e) { return ''; } }
function readSearch(){
  const type = $('#s_type').value, key = TARGET_KEY[type];
  const x = {...base(editSearch, ['name','shop','type','collection','query','listing','link_pattern','match','exclude','min_price','paused']),
    name: $('#s_name').value.trim() || undefined, shop: $('#s_shop').value.trim(), type};
  const t = $('#s_targets').value.split('\n').map(s => s.trim()).filter(Boolean);
  if (t.length) x[key] = t.length === 1 && key !== 'listing' ? t[0] : t;
  if ($('#s_link')?.value) x.link_pattern = $('#s_link').value.trim();
  const m = $('#s_match').value.split(',').map(s => s.trim()).filter(Boolean); if (m.length) x.match = m;
  const ex = $('#s_excl').value.split(',').map(s => s.trim()).filter(Boolean); if (ex.length) x.exclude = ex;
  if ($('#s_min').value !== '') x.min_price = Number($('#s_min').value);
  if ($('#s_paused').checked) x.paused = true;
  if (x.shop && !x.shop.includes('://')) x.shop = 'https://' + x.shop;
  return readSchedule('s', x); }
async function detect(){
  const x = readSearch(); if (!x.shop) return toast('Enter the shop link first');
  $('#s_result').innerHTML = 'Detecting…';
  try { const r = await api('/api/detect', {url: x.shop});
    editSearch = {...x, type: r.search_type, index: editSearch?.index, name: x.name || safeHost(x.shop)}; render();
    $('#s_result').innerHTML = `<b>${esc(r.platform)}</b>. ${esc(r.note)} Now fill in what to look at and press Test search.`;
    editSearch.adapter_hint = r.adapter;
  } catch(e) { $('#s_result').innerHTML = `<span class="err">${esc(e.message)}</span>`; } }
async function testSearch(){
  const x = readSearch(); if (!x.shop) return toast('Enter the shop link first');
  $('#s_result').innerHTML = 'Searching… (listing pages check each product, so this can take a minute)';
  try { const r = await api('/api/test-search', x);
    $('#s_result').innerHTML = `<b>${r.length} matching products</b><table>${r.map(p => `<tr><td class="num">${p.price == null ? '?' : price(p)}</td>
      <td>${stock(p)}</td><td><a href="${esc(p.url)}" target="_blank">${esc(p.title)}</a></td></tr>`).join('')}</table>`;
  } catch(e) { $('#s_result').innerHTML = `<span class="err">Search failed: ${esc(e.message)}</span>`; } }
async function saveSearch(){
  let x; try { x = readSearch(); } catch(e) { return toast(e.message); } if (!x.shop) return toast('Enter the shop link first');
  const host = safeHost(x.shop); S.config.shops = S.config.shops || {};
  const adapter = editSearch?.adapter_hint || S.config.shops[host]?.adapter ||
    ({'shopify-collection':'shopify','shopify-search':'shopify','woocommerce':'woocommerce'}[x.type] || 'html');
  S.config.shops[host] = {adapter, currency: $('#s_cur').value};
  S.config.searches = S.config.searches || [];
  if (editSearch?.index != null) S.config.searches[editSearch.index] = x; else S.config.searches.push(x);
  editSearch = null; await saveCfg('Shop saved'); }

// ---------- Settings ----------
function settings(){
  const c = S.config, n = c.ntfy || {}, dc = c.discord || {}, em = c.email || {}, im = c.import || {}, d = c.search_defaults || {}, dl = c.delay_seconds || [4,10];
  const f = (id, label, v, type='text', extra='') => `<label>${label}<input id="${id}" type="${type}" value="${esc(v)}" ${extra}></label>`;
  return `<div class="card"><h2>Alerts</h2><div class="form">
    ${f('st_topic','ntfy topic (subscribe to it in the ntfy app)', n.topic)}
    ${f('st_discord','Discord webhook URL (channel settings, Integrations, Webhooks)', dc.webhook, 'password', 'autocomplete="off"')}
    <label class="check"><input type="checkbox" id="st_em" ${em.enabled ? 'checked' : ''}>Also email me (Gmail)</label>
    ${f('st_from','Gmail address', em.from)}${f('st_to','Send to', em.to)}</div>
    <p class="muted">The Gmail app password goes in the WATCHER_GMAIL_APP_PASSWORD environment variable, not here.</p>
    <div class="row"><button class="btn sec" onclick="saveSettings().then(()=>api('/api/test-alert',{})).then(()=>toast('Test alert sent'))">Send a test alert</button>
      <button class="btn sec" onclick="saveSettings().then(()=>api('/api/summary',{})).then(()=>toast('Summary sent'))">Send summary now</button></div>
    <div class="form"><label class="check"><input type="checkbox" id="st_sum" ${c.summary && c.summary.enabled !== false ? 'checked' : ''}>Send a summary of everything</label>
      <label>every<select id="st_sum_every">${['6h','12h','1d'].map(v => `<option value="${v}" ${v===((c.summary||{}).every||'1d')?'selected':''}>${everyLabel(v)}</option>`).join('')}</select></label>
      ${f('st_sum_win','between (optional)', (c.summary||{}).only_between, 'text', 'placeholder="e.g. 08:00-10:00"')}</div></div>
  <div class="card"><h2>What counts as a match when scanning shops</h2><div class="form">
    ${f('st_match','Must match all of (comma separated patterns)', (d.match||[]).join(', '))}
    ${f('st_excl','Skip anything matching', (d.exclude||[]).join(', '))}
    ${f('st_min','Ignore anything cheaper than (R)', d.min_price ?? '', 'number')}
    <label class="check"><input type="checkbox" id="st_new" ${d.alert_new !== false ? 'checked' : ''}>Alert on new listings</label></div></div>
  <div class="card"><h2>Importing from the US</h2><div class="form">
    ${f('im_ship','Shipping per item (USD)', im.shipping_per_item ?? 25, 'number', 'step="0.01"')}
    ${f('im_duty','Customs duty %', im.duty_pct ?? 20, 'number')}
    ${f('im_card','Card foreign fee %', im.card_fee_pct ?? 2, 'number', 'step="0.1"')}
    ${f('im_tax','US sales tax %', im.us_sales_tax_pct ?? 0, 'number', 'step="0.1"')}
    ${f('im_clear','Clearance fee (R)', im.clearance_fee_zar ?? 0, 'number')}
    ${f('im_margin','Alert when importing is cheaper by at least %', im.alert_margin_pct ?? 10, 'number')}</div></div>
  <div class="card"><h2>Schedule</h2><div class="form">
    <label>Check items and shops every (unless they set their own)<select id="st_every">${EVERY.map(v => `<option value="${v}" ${v===(c.default_every||'2h')?'selected':''}>${everyLabel(v)}</option>`).join('')}</select></label>
    ${f('st_window','Only between (optional, for everything)', c.only_between, 'text', 'placeholder="e.g. 07:00-23:00"')}</div>
    <p class="muted">Each item and shop can set its own time on its edit form. The scheduled task wakes up every 15 minutes and checks whatever is due.</p></div>
  <div class="card"><h2>Politeness</h2><div class="form">
    ${f('st_d1','Wait between requests, from (s)', dl[0], 'number')}${f('st_d2','to (s)', dl[1], 'number')}
    ${f('st_fail','Tell me after this many failures in a row', c.alert_after_failures ?? 6, 'number')}</div>
</div>
  <div class="row"><button class="btn" onclick="saveSettings().then(()=>toast('Settings saved'))">Save settings</button></div>`;
}
async function saveSettings(){
  const c = S.config, v = id => $('#' + id).value.trim(), num = id => v(id) === '' ? undefined : Number(v(id));
  const list = id => v(id).split(',').map(s => s.trim()).filter(Boolean);
  c.ntfy = {...(c.ntfy||{}), topic: v('st_topic')};
  c.discord = {...(c.discord||{}), webhook: v('st_discord')};
  c.default_every = v('st_every');
  c.summary = {enabled: $('#st_sum').checked, every: v('st_sum_every')};
  if (v('st_sum_win')) c.summary.only_between = v('st_sum_win');
  if (v('st_window')) c.only_between = v('st_window'); else delete c.only_between;
  c.email = {...(c.email||{}), enabled: $('#st_em').checked, from: v('st_from'), to: v('st_to') || v('st_from')};
  c.search_defaults = {...(c.search_defaults||{}), match: list('st_match'), exclude: list('st_excl'), min_price: num('st_min'), alert_new: $('#st_new').checked};
  c.import = {...(c.import||{}), shipping_per_item: num('im_ship'), duty_pct: num('im_duty'), card_fee_pct: num('im_card'),
    us_sales_tax_pct: num('im_tax'), clearance_fee_zar: num('im_clear'), alert_margin_pct: num('im_margin')};
  c.delay_seconds = [num('st_d1') ?? 4, num('st_d2') ?? 10]; c.alert_after_failures = num('st_fail') ?? 6;
  await api('/api/config', c); await load(); }

// ---------- Log / running ----------
function logView(){ return `<div class="card"><pre class="log" id="log">Loading…</pre></div>`; }
async function loadLog(){ const r = await api('/api/log'); const e = $('#log'); if (!e) return;
  e.textContent = r.lines.join('') || 'Nothing logged yet.'; e.scrollTop = e.scrollHeight; }
async function runNow(){ await api('/api/run', {}); S.running = true; render(); toast('Checking everything. This takes a few minutes.'); poll(); }
async function poll(){ const r = await api('/api/log');
  if (tab === 'log') loadLog();
  if (r.running) return setTimeout(poll, 3000);
  await load(); toast('Check finished'); }
load().catch(e => $('#main').innerHTML = `<div class="card err">${esc(e.message)}</div>`);
</script></body></html>"""


def main():
    watch.load_config()
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    url = f"http://127.0.0.1:{PORT}"
    print(f"Price Watcher GUI running at {url}  (Ctrl+C to stop)")
    webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
