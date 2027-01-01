"""Local web UI on 127.0.0.1 (stdlib only)."""
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote

from . import activity, config, discover, search, watch


def make_server(port, db, poller, on_change):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, body, ctype="application/json"):
            data = body.encode() if isinstance(body, str) else body
            self.send_response(code)
            self.send_header("Content-Type", ctype + "; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path in ("/", "/index.html"):
                return self._send(200, PAGE, "text/html")
            if self.path == "/import":
                return self._send(200, IMPORT_PAGE, "text/html")
            if self.path == "/api/jobs":
                cfg = config.load()[0]
                out = db.listing(cfg)
                out["keywords"] = {"prefer": cfg["filter"].get("prefer_keywords", []),
                                   "avoid": cfg["filter"].get("avoid_keywords", [])}
                out.update(last_poll=db.get_meta("last_poll"), next_poll=poller.next_at, polling=poller.running,
                           paused_until=poller.paused_until,
                           sources=[{k: r[k] for k in ("url", "folder", "title", "ats", "ident", "how", "last_read",
                                                       "jobs_open", "jobs_matching", "error", "skip_until", "kind")}
                                    for r in db.sources()],
                           blocked=sorted(discover.blocked(cfg, db)),
                           discovery=db.get_meta("discovery_status"), serper=db.get_meta("serper_balance"),
                           serper_usage=search.usage_estimate(db.get_meta("serper_history") or []),
                           fallback=db.get_meta("fallback_status"),
                           new_count=db.new_count(), config_path=str(config.CONFIG_PATH),
                           progress=poller.progress if poller.running else None,
                           mode=config.schedule_mode(cfg),
                           scan_times=cfg["schedule"].get("scan_times", []))
                return self._send(200, json.dumps(out))
            self._send(404, '{"error":"not found"}')

        def do_POST(self):
            # Only accept same-origin requests from the page itself.
            origin = self.headers.get("Origin")
            if origin and origin not in (f"http://127.0.0.1:{port}", f"http://localhost:{port}"):
                return self._send(403, '{"error":"forbidden"}')
            parts = self.path.strip("/").split("/")
            if parts in (["api", "watch"], ["api", "block"], ["api", "unwatch"]):
                try:
                    n = int(self.headers.get("Content-Length") or 0)
                    body = json.loads(self.rfile.read(min(n, 10000)) or b"{}")
                    assert isinstance(body, dict)
                except (ValueError, AssertionError):
                    return self._send(400, '{"error":"bad request"}')
                if parts[1] == "watch":
                    src, msg = discover.watch_link(config.load()[0], db, str(body.get("url", "")).strip())
                    if src:
                        poller.read_now(src)
                    return self._send(200, json.dumps({"ok": bool(src), "message": msg}))
                if parts[1] == "unwatch":
                    db.remove_source(str(body.get("url", "")), why="you stopped watching the board")
                else:
                    bid, on = str(body.get("id", "")).lower(), bool(body.get("on"))
                    discover.set_blocked(db, bid, on)
                    if on:
                        for r in db.sources():
                            if r["ats"] and discover.board_id(r["ats"], r["ident"]) == bid:
                                db.drop_source("watch:" + r["url"], why="you blocked the board")
                    else:  # bring an unblocked board's jobs back without waiting for its next read
                        for r in db.sources():
                            if r["ats"] and discover.board_id(r["ats"], r["ident"]) == bid:
                                poller.read_now(r["url"])
                on_change()
                return self._send(200, '{"ok":true}')
            if parts == ["api", "schedule"]:
                try:
                    body = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 1000)) or b"{}")
                    mode = body.get("mode")
                except (ValueError, AttributeError):
                    mode = None
                if mode not in (config.SCHEDULED, "interval"):
                    return self._send(400, '{"error":"bad mode"}')
                config.set_mode(mode)
                poller.wake.set()  # re-plan the next poll right away
                return self._send(200, '{"ok":true}')
            if parts == ["api", "import"]:  # jobs the user's browser read from a Workday page (see IMPORT_PAGE)
                try:
                    body = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 2_000_000)))
                    host, site, posts, details = body["host"], body["site"], body["posts"], body.get("details")
                    assert re.fullmatch(r"[a-z0-9-]+\.wd\d+\.myworkdayjobs\.com", host) and isinstance(site, str)
                    assert isinstance(posts, list) and len(posts) <= 100 and all(isinstance(j, dict) for j in posts)
                    assert details is None or (isinstance(details, dict) and len(details) <= watch.DETAILS_PER_VISIT)
                except (ValueError, KeyError, TypeError, AssertionError):
                    return self._send(400, '{"error":"bad request"}')
                if not poller.lock.acquire(timeout=2):
                    return self._send(200, json.dumps({"ok": False, "message": "A scan is running. Try again when it's done."}))
                try:
                    out = watch.import_workday(config.load()[0], db, host, site, posts, details, on_new=poller.on_new)
                finally:
                    poller.lock.release()
                on_change()
                return self._send(200, json.dumps(out))
            if parts == ["api", "poll"]:
                poller.poll_now()
                return self._send(200, '{"ok":true}')
            if len(parts) == 4 and parts[:2] == ["api", "jobs"]:
                key, action = unquote(parts[2]), parts[3]
                if action == "clicked":
                    db.set_clicked(key)
                elif action in ("applied", "dismissed", "active"):
                    db.set_status(key, action)
                    j = db.get(key)
                    if j:
                        to = {"applied": "Applied", "dismissed": "Not interested",
                              "active": "Jobs" if j["kept"] else "Filtered out"}[action]
                        activity.log("by you", f"{activity.job(j['title'], j['company'])} → {to}")
                else:
                    return self._send(400, '{"error":"bad action"}')
                on_change()
                return self._send(200, '{"ok":true}')
            self._send(404, '{"error":"not found"}')

    srv = ThreadingHTTPServer(("127.0.0.1", port), H)
    return srv


def serve_in_background(srv):
    threading.Thread(target=srv.serve_forever, daemon=True, name="web").start()


PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>JobWatch</title>
<style>
:root { --bg:#f7f7f5; --card:#fff; --fg:#1d1d1f; --muted:#6b6b70; --line:#e4e4e0; --accent:#2556d9;
        --new:#d92d20; --ok:#1a7f37; --warn:#9a6700; --mint:#13866a;
        --pref-bg:#eef7ec; --pref-line:#9cc893; --pref-fg:#22602a; --avoid-bg:#fdf1e6; --avoid-line:#e6b47d; --avoid-fg:#8a4b0c; }
@media (prefers-color-scheme: dark) { :root { --bg:#17171a; --card:#212126; --fg:#ececef; --muted:#9a9aa3;
        --line:#33333a; --accent:#7aa2ff; --new:#ff6b5e; --ok:#4ac26b; --warn:#d4a72c; --mint:#5fd3a6;
        --pref-bg:#1c2a1f; --pref-line:#355e3b; --pref-fg:#9fd8a4; --avoid-bg:#2d2219; --avoid-line:#6b4a28; --avoid-fg:#f0b77a; } }
* { box-sizing:border-box } body { margin:0; background:var(--bg); color:var(--fg);
  font:15px/1.45 system-ui, -apple-system, "Segoe UI", sans-serif }
header { position:sticky; top:0; background:var(--bg); border-bottom:1px solid var(--line); padding:14px 20px 0; z-index:1 }
.top { display:flex; align-items:center; gap:14px; flex-wrap:wrap }
h1 { font-size:19px; margin:0 } .status { color:var(--muted); font-size:13px; flex:1 }
button { font:inherit; font-size:13px; padding:5px 12px; border:1px solid var(--line); border-radius:6px;
  background:var(--card); color:var(--fg); cursor:pointer } button:hover { border-color:var(--accent) }
.tabs { display:flex; gap:4px; margin-top:12px } .tab { border:none; border-bottom:2px solid transparent;
  border-radius:0; background:none; padding:8px 12px; color:var(--muted) }
.tab.on { color:var(--fg); border-bottom-color:var(--accent); font-weight:600 }
main { max-width:980px; margin:0 auto; padding:16px 20px 60px }
.err + .err { margin-top:-6px } .err { background:color-mix(in srgb, var(--new) 12%, var(--card)); border:1px solid var(--new); color:var(--fg);
  padding:10px 14px; border-radius:8px; margin-bottom:14px; font-size:14px }
.row { display:flex; gap:12px; align-items:flex-start; background:var(--card); border:1px solid var(--line);
  border-radius:8px; padding:12px 14px; margin-bottom:8px }
.row.tier-prefer { background:var(--pref-bg); border-color:var(--pref-line) }
.row.tier-avoid { background:var(--avoid-bg); border-color:var(--avoid-line) }
.tag { display:inline-block; font-size:11.5px; font-weight:600; border-radius:4px; padding:0 6px; margin-left:6px; vertical-align:1px; border:1px solid }
.tag.prefer { color:var(--pref-fg); border-color:var(--pref-line) } .tag.avoid { color:var(--avoid-fg); border-color:var(--avoid-line) }
.legend { font-size:12.5px; color:var(--muted); margin:0 0 10px } .legend .tag { margin:0 4px 0 0 }
.row.isnew { border-left:4px solid var(--new) } .body { flex:1; min-width:0 }
.row a { color:var(--accent); font-weight:600; text-decoration:none; font-size:15.5px } .row a:hover { text-decoration:underline }
.row a.visited { color:var(--muted) }
.meta { color:var(--muted); font-size:13px; margin-top:2px } .label { font-size:13px; margin-top:3px }
.label.remote { color:var(--ok) } .label.maybe { color:var(--warn) } .label.manual { color:var(--mint) }
.badge { display:inline-block; background:var(--new); color:#fff; font-size:11px; font-weight:700;
  border-radius:4px; padding:1px 6px; margin-left:8px; vertical-align:2px }
.chk { display:flex; flex-direction:column; align-items:center; font-size:11px; color:var(--muted); padding-top:2px; gap:2px }
.chk input { width:18px; height:18px; cursor:pointer }
.empty { color:var(--muted); padding:30px 0; text-align:center }
code { word-break:break-all; font-size:12px; background:var(--card); border:1px solid var(--line); padding:1px 5px; border-radius:4px }
.tabs { overflow-x:auto }
table.src { width:100%; border-collapse:collapse; background:var(--card); border:1px solid var(--line); border-radius:8px; font-size:14px }
table.src th, table.src td { text-align:left; padding:8px 10px; border-bottom:1px solid var(--line); vertical-align:top }
table.src th { font-size:12px; color:var(--muted); font-weight:600 } table.src .n { text-align:right; white-space:nowrap }
table.src a { color:var(--accent); font-weight:500; font-size:14px; text-decoration:none }
.paste { display:flex; gap:8px; margin-bottom:8px } .paste input { flex:1; min-width:0; font:inherit; font-size:14px; padding:7px 10px; border:1px solid var(--line); border-radius:6px; background:var(--card); color:var(--fg) }
.mini { padding:2px 8px; font-size:12px }
.scroll { overflow-x:auto }
.prog { margin:10px 0 2px } .progtext { font-size:13px; color:var(--muted); margin-bottom:5px }
.bar { position:relative; height:6px; background:var(--line); border-radius:99px; overflow:hidden }
.bar .mark { position:absolute; top:0; bottom:0; width:2px; margin-left:-1px; background:var(--bg) }
.bar > div { height:100%; width:0; background:var(--accent); border-radius:99px; transition:width .4s }
@media (prefers-reduced-motion: reduce) { .bar > div { transition:none } }
.quota { font-size:13px; color:var(--muted); border:1px solid var(--line); border-radius:999px; padding:3px 10px; white-space:nowrap }
.quota:empty { display:none } .quota.warn { color:var(--warn); border-color:var(--warn) } .quota.low { color:var(--new); border-color:var(--new); font-weight:600 }
@media (max-width:600px) { .quota { white-space:normal } } .tab { white-space:nowrap }
@media (max-width:600px) { table.src th:nth-child(3), table.src td:nth-child(3), table.src th:nth-child(5), table.src td:nth-child(5) { display:none } }
@media (max-width:600px) { header, main { padding-left:16px; padding-right:16px } .row { flex-wrap:wrap } }
</style></head><body>
<header>
  <div class="top"><h1>JobWatch</h1><div class="status" id="status">Loading…</div><div id="quota" class="quota"></div>
    <button id="modeBtn" class="mini" onclick="toggleMode()" title="Switch between scans at set times and polling every 15 minutes"></button>
    <button id="pollBtn" onclick="pollNow()">Poll now</button></div>
  <div class="tabs" id="tabs"></div>
  <div id="prog" class="prog" hidden><div class="progtext" id="progText"></div>
    <div class="bar" role="progressbar" id="progBar" aria-label="Scan progress" aria-valuemin="0" aria-valuemax="100"><div id="progFill"></div></div></div>
</header>
<main><div id="err"></div><div id="list"></div><p class="meta" id="cfg"></p></main>
<script>
const TABS = [["jobs","Jobs"],["applied","Applied"],["dismissed","Not interested"],["filtered","Filtered out"],["sources","Watched sites"],["manual","Read by hand"]];
const ATS = {greenhouse:"Greenhouse", lever:"Lever", ashby:"Ashby", workday:"Workday", workable:"Workable",
  smartrecruiters:"SmartRecruiters", recruitee:"Recruitee", bamboohr:"BambooHR", teamtailor:"Teamtailor", personio:"Personio", pinpoint:"Pinpoint"};
const bid = r => `${r.ats}:${r.ident}`.toLowerCase();
const postJson = (u, o) => fetch(u, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(o)});
let pasteMsg = "", pasteText = "", pasteDone = false;
async function pasteLink(ev) {
  ev.preventDefault(); pasteText = document.getElementById("pasteUrl").value.trim(); if (!pasteText) return;
  pasteMsg = "Checking the link…"; render();
  try { const r = await (await postJson("/api/watch", {url: pasteText})).json(); pasteMsg = r.message || "Something went wrong."; if (r.ok) { pasteText = ""; pasteDone = true; } }
  catch (e) { pasteMsg = "JobWatch isn't running."; }
  await load();
  setTimeout(load, 12000);  // the first read of a new board takes a few seconds
}
async function block(id, on) { await postJson("/api/block", {id, on}); load(); }
async function unwatch(url) { await postJson("/api/unwatch", {url}); load(); }
const handRead = r => r.ats === "workday" && r.error === "Read by hand";  // watch.HAND_READ
const refused = r => r.ats === "workday" && !handRead(r) && r.skip_until && new Date(r.skip_until) > new Date()
  && !data.blocked.includes(bid(r));
const sourceNote = r => handRead(r) ? `<div class="label manual">Read by hand · ${ago(r.last_read)}</div>`
  : r.error ? `<div class="label maybe">${esc(r.error)}${r.skip_until && !/resting/.test(r.error) ? " · paused for a day" : ""}</div>` : "";
function renderManual() {
  const todo = data.sources.filter(refused), done = data.sources.filter(r => handRead(r) && !data.blocked.includes(bid(r)));
  // least recently read first (never read at the very top); boards still needing a visit before those already done
  const byLastRead = (a, b) => (a.last_read || "").localeCompare(b.last_read || "") || a.title.localeCompare(b.title);
  const rows = [...todo.sort(byLastRead), ...done.sort(byLastRead)];
  return `<p class="meta">${todo.length} Workday boards are refusing JobWatch's own reads. To read one yourself:
      drag <a href="${esc(BOOKMARKLET)}" title="Drag me to your bookmarks toolbar">Send to JobWatch</a> to your bookmarks toolbar (once),
      open the board with its <b>Read in browser</b> link, then click that bookmark.</p>` +
    (!rows.length ? `<div class="empty">No Workday board needs reading by hand.</div>` :
    `<div class="scroll"><table class="src"><thead><tr><th>Site</th><th class="n">Matching</th><th>Last read</th><th></th></tr></thead><tbody>` +
    rows.map(r => `<tr><td><a href="${esc(r.url)}" target="_blank" rel="noopener">${esc(r.title)}</a>${sourceNote(r)}</td>
      <td class="n">${r.jobs_matching ?? "–"}</td><td class="meta">${r.last_read ? ago(r.last_read) : "–"}</td>
      <td>${refused(r) ? `<a class="mini" href="https://${esc(r.ident.split("|")[0])}/${esc(r.ident.split("|")[2])}"
          target="_blank" rel="noopener">Read in browser</a>` : ""}</td></tr>`).join("") + `</tbody></table></div>`);
}
// Runs on a Workday careers page, in the user's own browser: reads the newest 40 jobs the way the page does and
// hands them to JobWatch's /import tab, then fetches the few job details JobWatch asks for.
function sendToJobWatch() {
  const J = "__ORIGIN__", host = location.hostname, tenant = host.split(".")[0];
  const site = location.pathname.split("/").filter(Boolean).find(p => !/^[a-z]{2}-[A-Za-z]{2}$/.test(p));
  if (!/\.myworkdayjobs\.com$/.test(host) || !site) { alert("Open a Workday careers page first."); return; }
  const api = `/wday/cxs/${tenant}/${site}/`, w = open(J + "/import", "jobwatch-import");
  let ready = false, posts = null;
  const go = () => ready && posts && w.postMessage({type: "jobs", site, posts}, J);
  addEventListener("message", async e => {
    if (e.origin !== J || e.source !== w) return;
    if (e.data.type === "ready") { ready = true; go(); }
    if (e.data.type === "details") {
      const details = {};
      for (const n of e.data.need) {
        if (!n.path.startsWith(api + "job/")) continue;
        try { const r = await fetch(n.path); if (r.ok) details[n.key] = await r.json(); } catch (x) {}
        await new Promise(r => setTimeout(r, 1000));  // gentle: one detail a second
      }
      w.postMessage({type: "details", details}, J);
    }
  });
  const page = o => fetch(api + "jobs", {method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify({appliedFacets: {}, limit: 20, offset: o, searchText: ""})}).then(r => r.ok ? r.json() : Promise.reject(r.status));
  (async () => {
    const a = await page(0);
    const all = (a.jobPostings || []).concat(a.total > 20 ? (await page(20)).jobPostings || [] : []);
    posts = all.map(j => ({title: j.title, externalPath: j.externalPath, locationsText: j.locationsText, postedOn: j.postedOn}));
    go();
  })().catch(e => { w.close(); alert("Workday didn't answer (" + e + "). Reload the page and try again."); });
}
const BOOKMARKLET = "javascript:(" + encodeURIComponent(sendToJobWatch.toString().replace("__ORIGIN__", location.origin)) + ")()";
function renderSources() {
  const rows = data.sources, direct = rows.filter(r => r.ats), fb = data.fallback, blocked = new Set(data.blocked);
  const n = k => rows.filter(r => r.kind === k).length, ds = data.discovery;
  const head = `<form class="paste" onsubmit="pasteLink(event)"><input id="pasteUrl" type="text" value="${esc(pasteText)}" aria-label="Job or careers link"
      placeholder="Paste a job or careers link to watch that company"><button>Watch</button></form>` +
    (pasteMsg ? `<p class="meta" role="status">${esc(pasteMsg)}</p>` : "") +
    `<p class="meta">${n("bookmark")} from bookmarks · ${n("discovered")} discovered · ${n("pasted")} pasted. ${direct.length} read directly (free);
    ${rows.length - direct.length} covered by the Google fallback` +
    (fb ? ` (last run ${ago(fb.at)}: ${fb.queries ?? 0} queries, ${fb.pages ?? fb.queries ?? 0} pages, ${fb.results ?? 0} results` +
      `${fb.truncated ? `, ${fb.truncated} hit the page limit` : ""}${fb.error ? ", error: " + esc(fb.error) : ""})` : " (not run yet)") +
    `.<br>${ds ? `Last search for new companies ${ago(ds.at)}: ${ds.queries} queries, ${ds.results} results${ds.error ? ", error: " + esc(ds.error) : ""}.` : "No search for new companies yet."}` +
    (data.serper ? ` Serper queries left: ${data.serper.balance.toLocaleString()}.` : "") + `</p>` +
    (blocked.size ? `<p class="meta">Blocked: ${[...blocked].map(b => `${esc(b)} <button class="mini" data-id="${esc(b)}" onclick="block(this.dataset.id,false)">Unblock</button>`).join(" ")}</p>` : "");
  const shown = rows.filter(r => !(r.ats && blocked.has(bid(r))));
  const sorted = shown.sort((a, b) => (!a.ats - !b.ats) || (b.jobs_matching || 0) - (a.jobs_matching || 0) || a.title.localeCompare(b.title));
  return head + `<div class="scroll"><table class="src"><thead><tr><th>Site</th><th>Read via</th><th class="n">Open</th><th class="n">Matching</th><th>Last read</th><th></th></tr></thead><tbody>` +
    sorted.map(r => `<tr><td><a href="${esc(r.url)}" target="_blank" rel="noopener">${esc(r.title)}</a>
        <div class="meta">${r.kind === "bookmark" ? "bookmark · " + esc(r.folder.split("/").pop()) : esc(r.kind)}</div></td>
      <td>${r.ats ? esc(ATS[r.ats] || r.ats) + `<div class="meta">${esc(r.how || "")}</div>` : `<span class="meta">Google fallback — ${esc(r.how || "not checked yet")}</span>`}
        ${sourceNote(r)}</td>
      <td class="n">${r.jobs_open ?? "–"}</td><td class="n">${r.jobs_matching ?? "–"}</td>
      <td class="meta">${r.last_read ? ago(r.last_read) : "–"}</td>
      <td>${r.kind === "pasted" ? `<button class="mini" data-u="${esc(r.url)}" onclick="unwatch(this.dataset.u)">Remove</button>`
        : r.ats ? `<button class="mini" data-id="${esc(bid(r))}" onclick="block(this.dataset.id,true)">Block</button>` : ""}</td></tr>`).join("") + `</tbody></table></div>`;
}
let tab = "jobs", data = null;
try { tab = localStorage.getItem("tab") || "jobs"; } catch (e) {}
const esc = s => (s ?? "").toString().replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const ago = iso => { if (!iso) return ""; const m = Math.round((Date.now() - new Date(iso)) / 60000);
  return m < 1 ? "just now" : m < 60 ? m + " min ago" : m < 1440 ? Math.round(m/60) + " h ago" : Math.round(m/1440) + " d ago"; };
const post = (url) => fetch(url, {method: "POST"});

async function load() {
  try { data = await (await fetch("/api/jobs")).json(); } catch (e) { document.getElementById("status").textContent = "JobWatch isn't running."; return; }
  render();
}
function render() {
  const lp = data.last_poll;
  let s = lp ? `Last poll ${ago(lp.at)} · ${lp.results} search results · ${data.jobs.length} matching` : "No poll yet";
  const hhmm = t => new Date(t * 1000).toLocaleTimeString([], {hour: "numeric", minute: "2-digit"});
  if (data.polling) s = "Scanning…";
  else if (data.mode === "scheduled-scans") s += data.next_poll ? ` · next scan ${new Date(data.next_poll*1000).toDateString() === new Date().toDateString() ? "" : "tomorrow "}${hhmm(data.next_poll)}` : "";
  else if (data.paused_until) s += ` · paused outside active hours until ${hhmm(data.paused_until)}`;
  else if (data.next_poll) { const m = Math.max(0, Math.round((data.next_poll*1000 - Date.now())/60000)); s += ` · next in ${m} min`; }
  const mb = document.getElementById("modeBtn");
  mb.textContent = data.mode === "scheduled-scans" ? `Scheduled scans: ${(data.scan_times || []).join(" & ")}` : "Every 15 min";
  mb.setAttribute("aria-label", `Schedule: ${mb.textContent}. Click to switch to ${data.mode === "scheduled-scans" ? "every 15 minutes" : "scheduled scans"}`);
  renderProgress();
  document.getElementById("status").textContent = s;
  const sv = data.serper, su = data.serper_usage, q = document.getElementById("quota");
  if (sv) {
    const left = sv.balance, when = su && su.days_left != null
      ? (su.days_left > 60 ? "over 2 months at this rate" : `about ${su.days_left} day${su.days_left === 1 ? "" : "s"} at ~${su.per_day}/day`) : "";
    q.textContent = `${left.toLocaleString()} free Serper searches left` + (when ? ` · ${when}` : "");
    q.title = `Checked ${ago(new Date(sv.t * 1000).toISOString())}. After these run out, Serper searches have to be paid for; ` +
      `pages read directly from job boards stay free.`;
    q.className = "quota" + (left < 200 ? " low" : left < 500 ? " warn" : "");
  } else q.textContent = "";
  document.getElementById("pollBtn").disabled = data.polling;
  const warns = [];
  if (lp && lp.error) warns.push(esc(lp.error));
  if (lp && lp.truncated) warns.push(`The main search filled all ${lp.max_pages} result pages, so Google probably had more jobs than JobWatch fetched. ` +
    `Raise <code>max_pages</code> under [search] in config.toml (each extra page is one more Serper query, and is only used when needed).`);
  const fb = data.fallback;
  if (fb && fb.truncated) warns.push(`${fb.truncated} watched-sites Google ${fb.truncated === 1 ? "query" : "queries"} filled all ${fb.max_pages} pages, so some results may be missing. ` +
    `Raise <code>google_fallback_max_pages</code> under [watch] in config.toml.`);
  document.getElementById("err").innerHTML = warns.map(w => `<div class="err">⚠ ${w}</div>`).join("");
  document.getElementById("cfg").innerHTML = `Settings: <code>${esc(data.config_path)}</code>` +
    (lp && lp.query ? `<br>Query: <code>${esc(lp.query)}</code>` : "");
  document.getElementById("tabs").innerHTML = TABS.map(([k, n]) =>
    `<button class="tab ${k === tab ? "on" : ""}" onclick="setTab('${k}')">${n} (${k === "sources" ? data.sources.filter(r => r.ats).length + "/" + data.sources.length : k === "manual" ? data.sources.filter(refused).length : data[k].length})</button>`).join("");
  document.title = data.new_count ? `(${data.new_count}) JobWatch` : "JobWatch";
  if (tab === "manual") { document.getElementById("list").innerHTML = renderManual(); return; }
  if (tab === "sources") {
    const box = document.getElementById("pasteUrl"), typing = box && document.activeElement === box;
    if (box && !pasteDone) pasteText = box.value;  // keep what's being typed across refreshes
    pasteDone = false;
    document.getElementById("list").innerHTML = renderSources();
    if (typing) { const b = document.getElementById("pasteUrl"); b.focus(); b.setSelectionRange(b.value.length, b.value.length); }
    return;
  }
  const rows = data[tab];
  if (!rows.length) { document.getElementById("list").innerHTML = `<div class="empty">${{
      jobs: "No matching jobs in the latest poll.", applied: "Nothing marked as applied yet.",
      dismissed: "Nothing dismissed.", filtered: "Nothing filtered out in the latest poll."}[tab]}</div>`; return; }
  const ranked = tab === "jobs" || tab === "filtered";
  const kw = data.keywords || {prefer: [], avoid: []};
  const legend = ranked && (kw.prefer.length || kw.avoid.length) ? `<p class="legend">Sorted by mention:
    ${kw.prefer.map(w => `<span class="tag prefer">${esc(w)}</span>`).join("")} first (green),
    ${kw.avoid.map(w => `<span class="tag avoid">${esc(w)}</span>`).join("")} last (orange); orange wins when both appear.</p>` : "";
  const preferSet = new Set(kw.prefer);
  document.getElementById("list").innerHTML = legend + rows.map(j => {
    const k = encodeURIComponent(j.key), lbl = j.label || "";
    const cls = /^Remote/.test(lbl) || /^Hybrid/.test(lbl) ? "remote" : /unclear|Possibly|unavailable|Unverified/.test(lbl) ? "maybe" : "";
    const actions = tab === "jobs" || tab === "filtered"
      ? `<label class="chk"><input type="checkbox" data-k="${esc(k)}" onchange="act(this.dataset.k,'applied')">Applied</label>`
      : `<button data-k="${esc(k)}" onclick="act(this.dataset.k,'active')">Undo</button>`;
    const dismiss = tab === "jobs" || tab === "filtered" ? `<button data-k="${esc(k)}" onclick="act(this.dataset.k,'dismissed')">Not interested</button>` : "";
    const tier = ranked && j.tier && j.tier !== "neutral" ? ` tier-${j.tier}` : "";
    const tags = ranked ? (j.tags || []).map(t => `<span class="tag ${preferSet.has(t) ? "prefer" : "avoid"}"
      title="${j.title_only ? "Found in the title or search snippet (no description available)" : "Mentioned in the job description"}">${esc(t)}${j.title_only ? " (title only)" : ""}</span>`).join("") : "";
    return `<div class="row ${j.is_new && tab === "jobs" ? "isnew" : ""}${tier}">${actions}<div class="body">
      <a href="${esc(j.url)}" target="_blank" rel="noopener" class="${j.clicked ? "visited" : ""}" data-k="${esc(k)}" onclick="clicked(this.dataset.k)">${esc(j.title || j.url)}</a>
      ${j.is_new && tab === "jobs" ? '<span class="badge">NEW</span>' : ""}${tags}
      <div class="meta">${esc(j.company || "")}${j.location ? " · " + esc(j.location) : ""}${j.posted ? " · posted " + esc(j.posted.slice(0,10)) : ""} · found ${ago(j.first_seen)}${j.origin ? " via " + esc(j.origin) : ""}</div>
      <div class="label ${cls}">${esc(lbl)}</div></div>${dismiss}</div>`;
  }).join("");
}
function setTab(t) { tab = t; try { localStorage.setItem("tab", t); } catch (e) {} render(); }
async function act(k, a) { await post(`/api/jobs/${k}/${a}`); load(); }
function clicked(k) { post(`/api/jobs/${k}/clicked`).then(load); }
async function pollNow() { await post("/api/poll"); setTimeout(load, 800); }
function renderProgress() {
  const p = data.progress, box = document.getElementById("prog");
  if (!data.polling || !p || !p.step) { box.hidden = true; return; }
  box.hidden = false;
  const pct = Math.round(100 * (p.overall || 0));
  const eta = p.left > 90 ? `about ${Math.round(p.left / 60)} min left` : p.left > 0 ? "under 2 min left" : "";
  const el = Math.round((Date.now() / 1000 - p.since) / 60);
  document.getElementById("progText").textContent =
    `${pct}% · ${p.step}${p.total ? ` · ${p.done} of ${p.total}` : ""}${eta ? ` · ${eta}` : ""} · scanning for ${el} min — new jobs appear below as they're found`;
  const bar = document.getElementById("progBar");
  bar.setAttribute("aria-valuenow", pct); bar.setAttribute("aria-valuetext", `${pct}% of the scan; now ${p.step}`);
  document.getElementById("progFill").style.width = Math.max(pct, 1) + "%";
  // a thin line where each part of the scan ended (search, company lookup, job boards, Workday, …)
  bar.querySelectorAll(".mark").forEach(m => m.remove());
  (p.marks || []).forEach((m, i) => { const d = document.createElement("i"); d.className = "mark";
    d.style.left = (100 * m) + "%"; d.title = (p.parts[i] || [])[0] + " done"; bar.appendChild(d); });
}
async function toggleMode() {
  await fetch("/api/schedule", {method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify({mode: data.mode === "scheduled-scans" ? "interval" : "scheduled-scans"})});
  load();
}
// refresh every 3 s during a scan so jobs and progress stream in, every 15 s otherwise
(function tick() { load().finally(() => setTimeout(tick, data && data.polling ? 3000 : 15000)); })();
</script></body></html>
"""


IMPORT_PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Send to JobWatch</title>
<style>:root { color-scheme: light dark } body { font:15px/1.5 system-ui, sans-serif; max-width:560px; margin:40px auto; padding:0 16px }
button { font:inherit; padding:6px 14px; border-radius:6px; cursor:pointer }</style></head><body>
<h1>Send to JobWatch</h1><p id="msg" role="status">Waiting for the Workday tab…</p><button id="add" hidden>Add</button>
<script>
// Only the Workday tab that opened this one may hand it jobs; nothing is saved until you click Add.
const OK = /^https:\/\/[a-z0-9-]+\.wd\d+\.myworkdayjobs\.com$/, msg = t => document.getElementById("msg").textContent = t;
const add = document.getElementById("add");
let got = null, from = null;
addEventListener("message", e => {
  if (!opener || e.source !== opener || !OK.test(e.origin) || !e.data) return;
  if (e.data.type === "jobs" && !got) {
    got = e.data; from = e.origin;
    msg(`Add ${got.posts.length} jobs from ${new URL(from).hostname.split(".")[0]} / ${got.site}?`); add.hidden = false;
  }
  if (e.data.type === "details" && got) send(e.data.details || {});
});
if (opener) opener.postMessage({type: "ready"}, "*"); else msg("Open this from the Send to JobWatch bookmark on a Workday careers page.");
add.onclick = () => { add.hidden = true; send(null); };
async function send(details) {
  msg(details ? "Saving…" : "Checking…");
  try {
    const r = await (await fetch("/api/import", {method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({host: new URL(from).hostname, site: got.site, posts: got.posts, details})})).json();
    if (r.need) { msg(`Getting details of ${r.need.length} matching job(s) from the Workday tab (about ${r.need.length} s)…`);
                  opener.postMessage({type: "details", need: r.need}, from); return; }
    msg((r.message || "Something went wrong.") + (r.ok ? " Closing this tab in 3 s." : ""));
    if (r.ok) setTimeout(() => close(), 3000);  // allowed: the bookmarklet opened this tab
  } catch (e) { msg("JobWatch didn't answer: " + e); }
}
</script></body></html>
"""
