"""Watch the careers sites bookmarked in Firefox.

Each poll: sync the bookmark list → detect each site's job system (once, then weekly) → read every readable board
directly → store/filter new jobs. Sites without a readable feed are covered by a batched Google search
(site:a OR site:b …) every few hours.
"""
import concurrent.futures as cf
import sys
import time
import traceback
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

from . import activity, ats, boards, bookmarks, config, discover, enrich, filters, pacer, pipeline, search
from .db import now

REDETECT_DAYS = 7
WORKDAY_WIDE_HOURS = 6
SITES_PER_QUERY = 8


def _older_than(iso, **delta):
    if not iso:
        return True
    try:
        return datetime.fromisoformat(iso) < datetime.now(timezone.utc) - timedelta(**delta)
    except ValueError:
        return True


def _site_term(url):
    """What goes after site: — the host, plus the path on hosts shared by many companies."""
    u = urlparse(url)
    host = (u.hostname or "").lower().removeprefix("www.")
    if host.endswith(".myworkdayjobs.com"):  # one Workday company: its own host (job paths vary by language)
        return host
    if ats.is_shared_host(url):
        segs = [s for s in u.path.split("/") if s][:3]
        return "/".join([host] + segs)
    return host


def _detect(sources, workers):
    todo = [s for s in sources if _older_than(s["detected_at"], days=REDETECT_DAYS)]
    if not todo:
        return
    def detect_and_check(s):
        d = ats.detect(s["url"], s["title"])
        if d["ats"] in boards.READERS:
            try:  # only trust a detection whose feed actually loads (one light request)
                boards.check(d["ats"], d["ident"])
            except Exception as e:
                name = boards.LABELS[d["ats"]]
                return {"ats": None, "ident": None,
                        "how": f"found {name} '{d['ident']}' but its feed didn't load ({getattr(e, 'code', '') or type(e).__name__})"}
        return d

    with cf.ThreadPoolExecutor(workers) as ex:
        for s, d in zip(todo, ex.map(detect_and_check, todo)):
            yield s, d


STALE_DAYS = 60


def _stale(s):
    """A discovered board with no title match posted in the last 30 days, for STALE_DAYS: stop reading it.
    (Without this the discovered list only grows, and Workday's pacing makes every scan longer.)
    If it shows up in search results again it is rediscovered."""
    return s["kind"] == "discovered" and _older_than(s["last_match"] or s["detected_at"], days=STALE_DAYS)


def _due(s, cfg):
    """In scan mode every board is read at each scan. In 15-minute mode, bookmarked and pasted sites are read every poll
    and discovered boards hourly (daily if nothing relevant lately)."""
    if s["skip_until"] and not _older_than(s["skip_until"], seconds=0):
        return False
    if config.schedule_mode(cfg) == config.SCHEDULED or s["kind"] != "discovered" or not s["last_read"]:
        return True
    if _older_than(s["last_match"], days=30):
        return _older_than(s["last_read"], hours=24)
    return _older_than(s["last_read"], minutes=float(cfg["watch"].get("discovered_read_minutes", 60)))


def _err_text(e):
    if getattr(e, "code", None) == 429:
        # shortcut: diagnostic for the Workday refusals (bot protection or rate limit?); remove once the cause is known
        h = e.headers or {}
        try:
            body = e.read(200).decode("utf-8", "replace")
        except Exception:
            body = ""
        print(f"{now()} refused {getattr(e, 'url', '?')}: server={h.get('Server')} cf-mitigated={h.get('cf-mitigated')} "
              f"retry-after={h.get('Retry-After')} type={h.get('Content-Type')} cf-ray={h.get('CF-RAY')} body={body!r}",
              file=sys.stderr, flush=True)
    return f"{type(e).__name__}: {getattr(e, 'code', '') or e}"[:200]


def _record_failure(db, srcs, err, offline, max_rest=168):
    if err.endswith(": 429"):  # the site is refusing us: back off, longer each time (1, 2, 4 … hours, up to rate_limit_max_rest_hours)
        rests = db.get_meta("rate_limited", {}) or {}
        for s in srcs:
            n = rests.get(s["url"], 0) + 1
            rests[s["url"]] = n
            hours = min(float(max_rest), 2 ** (n - 1))
            rest = f"{hours / 24:.0f} days" if hours >= 48 else f"{hours:.0f} h"
            activity.log("refused", f"{s['title']} ({err}): resting it {rest}")
            db.update_source(s["url"], error=f"The site is refusing requests (too many); resting it {rest}",
                             skip_until=(datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat(timespec="seconds"))
        db.set_meta("rate_limited", rests)
    elif not offline:
        for s in srcs:
            fails = (s["fail_count"] or 0) + 1
            activity.log("refused", f"{s['title']} failed ({err})" + ("; paused for a day" if fails >= 3 else ""))
            db.update_source(s["url"], error=err, fail_count=fails,
                             skip_until=(datetime.now(timezone.utc) + timedelta(days=1)).isoformat(timespec="seconds")
                             if fails >= 3 else None)


def _record_success(cfg, db, board, srcs, jobs, status, on_new):
    status["boards_read"] += 1
    rests = db.get_meta("rate_limited", {}) or {}
    if any(s["url"] in rests for s in srcs):  # answering again: start afresh next time
        db.set_meta("rate_limited", {k: v for k, v in rests.items() if k not in {s["url"] for s in srcs}})
    try:
        new = _store(cfg, db, board, srcs, jobs, status)
    except Exception as e:  # one odd board must not stop the others
        traceback.print_exc()
        for s in srcs:
            db.update_source(s["url"], error=_err_text(e))
        return []
    if new and on_new:
        on_new(new)
    return new


def _deep_plan(total, terms):
    """The extra Workday requests that, over several scans, cover more than the newest 40 jobs of a big board."""
    plan = [(off, "") for off in range(40, min(total, 200), 20)]
    plan += [(off, t) for t in terms for off in (0, 20, 40)]
    return plan


def _workday_eta(readers):
    """Seconds left: limited by the overall gap, or by the per-company gap for the company with the most left to ask.
    Assumes a second newest-first page and the deep requests for boards whose size isn't known yet."""
    left = [len(r["queue"]) + r["deep_left"] + (1 if r["total"] is None else 0) for r in readers]
    if not left:
        return 0
    return max(sum(left) * pacer.gap(), (max(left) - 1) * pacer._settings["per_company"])


def _read_workday(cfg, db, by_board, status, progress, on_new, offline=False):
    """Read Workday boards one paced request at a time, interleaving companies so none gets a burst.
    Each board: its newest 40 jobs, plus a few deeper requests that resume where the last scan stopped."""
    deep_n = int(cfg["watch"].get("workday_deep_requests_per_scan", 3))
    terms = boards.search_words(cfg)
    cursors = db.get_meta("workday_deep", {}) or {}
    readers = []
    for board in by_board:
        readers.append({"board": board, "tenant": board[1].split("|")[1], "jobs": {}, "queue": [(0, "")],
                        "total": None, "deep_left": deep_n, "requests": 0})
    new_jobs, done, total = [], 0, len(readers)
    progress("Reading Workday boards", 0, total, eta=_workday_eta(readers))

    while readers:
        # the reader whose company may be asked soonest
        r = min(readers, key=lambda x: (pacer.ready_at(x["tenant"]), x["requests"]))  # ties: least-asked company
        offset, text = r["queue"].pop(0)
        try:
            jobs, board_total, n = boards.workday_page(r["board"][1], offset, text)
        except Exception as e:
            readers.remove(r)
            status["failed"] += 1
            _record_failure(db, by_board[r["board"]], _err_text(e), offline=offline,
                            max_rest=cfg["watch"].get("rate_limit_max_rest_hours", 168))
            done += 1
        else:
            r["requests"] += 1
            for j in jobs:
                r["jobs"].setdefault(j["key"], j)
            if r["total"] is None:
                r["total"] = board_total
                if n == 20 and board_total > 20:
                    r["queue"].append((20, ""))  # the second page of the newest 40
            if not r["queue"] and r["deep_left"] > 0 and (r["total"] or 0) > 40:
                plan = _deep_plan(r["total"], terms)
                if plan:
                    i = cursors.get(r["board"][1], 0) % len(plan)
                    r["queue"].append(plan[i])
                    cursors[r["board"][1]] = (i + 1) % len(plan)
                    r["deep_left"] -= 1
            if not r["queue"]:
                readers.remove(r)
                done += 1
                new_jobs += _record_success(cfg, db, r["board"], by_board[r["board"]], list(r["jobs"].values()),
                                            status, on_new)
        progress("Reading Workday boards", done, total, eta=_workday_eta(readers))
    db.set_meta("workday_deep", cursors)
    return new_jobs


def read_sources(cfg, db, sources, status, progress=None, on_new=None):
    """Read the boards behind these source rows. Each board's jobs are stored as soon as it has been read (so they
    show up while the scan is still running), and `on_new` hears about new matches straight away.
    Returns all newly kept jobs."""
    progress = progress or (lambda *a, **k: None)
    pacer.configure(cfg)
    by_board = {}  # several rows can point at the same board (e.g. four Epic Games bookmarks): read each once
    for s in sources:
        by_board.setdefault((s["ats"], s["ident"]), []).append(s)
    others = [b for b in by_board if b[0] != "workday"]
    workday = {b: by_board[b] for b in by_board if b[0] == "workday"}
    new_jobs, failed = [], []

    progress("Reading job boards", 0, len(others))
    # 2 at a time, not 8: a burst of ~160 reads in one minute looks like a bot to Cloudflare, and the stricter
    # Workday companies read right after it then refuse us
    with cf.ThreadPoolExecutor(2) as ex:
        futures = {ex.submit(boards.list_jobs, *b): b for b in others}
        for i, f in enumerate(cf.as_completed(futures), 1):
            board = futures[f]
            try:
                jobs = f.result()
            except Exception as e:
                status["failed"] += 1
                failed.append((board, _err_text(e)))
            else:
                new_jobs += _record_success(cfg, db, board, by_board[board], jobs, status, on_new)
            progress("Reading job boards", i, len(others))
    # every board failing means we're offline: not the boards' fault, so don't count it against them.
    # Decided once all reads are in, so no board is counted before we know.
    offline = len(failed) == len(others) > 1
    for board, err in failed:
        _record_failure(db, by_board[board], err, offline=offline,
                        max_rest=cfg["watch"].get("rate_limit_max_rest_hours", 168))
    if offline:
        status["error"] = "No board could be read (offline?)"
    if workday:
        new_jobs += _read_workday(cfg, db, workday, status, progress, on_new, offline=offline)
    return new_jobs


DETAILS_PER_VISIT = 15
HAND_READ = "Read by hand"  # a board's error after a browser read; the next refused scan (or a good one) replaces it


def import_workday(cfg, db, host, site, posts, details=None, on_new=None):
    """Jobs read by the user's own browser on a Workday careers page that refuses JobWatch (see /import in web.py).
    Round 1 (details=None) returns the detail pages still needed: matching, recent jobs not stored yet. The browser
    fetches those, and round 2 stores everything. The board keeps its rest, so scans don't start asking it again."""
    srcs = [s for s in db.sources() if s["ats"] == "workday"
            and [s["ident"].split("|")[i].lower() for i in (0, 2)] == [host.lower(), site.lower()]]
    if not srcs:
        return {"ok": False, "message": f"{host}/{site} isn't a watched Workday board."}
    ident = srcs[0]["ident"]
    srcs = [s for s in srcs if s["ident"] == ident]
    h, tenant, real_site = ident.split("|")
    jobs = boards.workday_jobs(h, tenant, real_site, posts)
    max_age = cfg["filter"].get("max_posting_age_hours", 0)
    # the same "needs details" test as _store: title matches, recent enough, not stored yet (or stored unverified)
    candidates = [j for j in jobs if not filters.title_reason(j["title"], cfg) and filters._age_ok(j.get("posted"), max_age)[0]]
    keys = [j["key"] for j in candidates]
    existing = db.existing_keys(keys)
    unverified = db.unverified_keys(existing)
    all_needed = {j["key"] for j in candidates if j["key"] not in existing or j["key"] in unverified}
    needed = [j for j in candidates if j["key"] in all_needed][:DETAILS_PER_VISIT]
    if details is None and needed:
        return {"ok": True, "need": [{"key": j["key"], "path": f"/wday/cxs/{tenant}/{real_site}/job/"
                                      + "/".join(enrich.parse(j["url"])["rest"])} for j in needed]}
    details = details or {}
    complete = []
    for j in jobs:
        d = details.get(j["key"])
        if isinstance(d, dict):
            try:
                j = {**j, **enrich.workday_fields(d, tenant), "url": j["url"], "key": j["key"], "partial": False}
            except enrich.Gone:
                continue
        elif j["key"] in all_needed:
            continue  # no details from the browser: leave it for the next visit rather than asking Workday ourselves
        complete.append(j)
    keep = {s["url"]: {"fail_count": s["fail_count"], "skip_until": s["skip_until"], "error": HAND_READ} for s in srcs}
    rests = db.get_meta("rate_limited", {}) or {}
    status = {"boards_read": 0, "failed": 0}
    new = _record_success(cfg, db, ("workday", ident), srcs, complete, status, on_new)
    db.set_meta("rate_limited", rests)
    for url, fields in keep.items():
        db.update_source(url, **fields)
    activity.log("reading board", f"Read by hand: {tenant} ({site}): {len(jobs)} jobs, {len(new)} new matching")
    return {"ok": True, "message": f"Read {len(jobs)} jobs from {tenant}: {len(new)} new matching."}


def _store(cfg, db, board, srcs, jobs, status):
    board_ats, ident = board
    bookmarked = [s for s in srcs if s["kind"] == "bookmark"]
    only_found = not bookmarked  # discovered or pasted
    # Bookmarked sites: the first read is a silent baseline. Discovered/pasted: recent matches alert right away.
    silent = not only_found and not any(s["baseline_done"] for s in srcs)
    first = (bookmarked or srcs)[0]
    origin = f"{first['title'][:40]} ({boards.LABELS[board_ats]})"
    jobs = [j for j in jobs if j.get("key") and j.get("url")]
    matches = {j["key"] for j in jobs if not filters.title_reason(j["title"], cfg)}
    first_time = set(db.first_seen(j["key"] for j in jobs))
    activity.log("reading board", f"{first['title']} ({boards.LABELS[board_ats]}): {len(jobs)} jobs, "
                                  f"{len(jobs) - len(first_time)} already seen, {len(first_time)} new")

    def verdict(j, kept, label):  # each posting is logged once, the first time a read sees it
        if j["key"] in first_time:
            activity.log("new job", activity.job(j["title"], j.get("company") or first["title"]))
            activity.log("matched filter" if kept else "failed filter", f"{j['title']}: {label}")
    recent = any(j["key"] in matches and filters._age_ok(j.get("posted"), 30 * 24)[0] for j in jobs)
    wanted = [j for j in jobs if j["key"] in matches] if only_found else jobs
    for j in jobs:
        if j["key"] not in matches and only_found:  # not stored at all
            verdict(j, False, filters.title_reason(j["title"], cfg))
    existing = db.existing_keys(j["key"] for j in wanted)
    unverified = db.unverified_keys(matches & existing)
    new_jobs, stored = [], set(existing)
    for j in wanted:
        key = j["key"]
        if key in stored and key not in unverified:
            row = db.get(key)
            verdict(j, row["kept"], f"{row['label']} (already found: {row['origin']})")
            continue
        hit = {"url": j["url"], "title": j["title"], "source": origin}
        too_old = not filters._age_ok(j.get("posted"), cfg["filter"].get("max_posting_age_hours", 0))[0]
        if key not in matches or too_old:
            j = {**j, "text": ""}  # rejected on title or age alone: no details needed
        else:
            j = boards.complete(board_ats, ident, j)
            if j.get("partial"):  # details didn't load: no verdict yet, retry at the next read
                status["retry"] = status.get("retry", 0) + 1
                if key in first_time:  # log it when it does get a verdict
                    db.q("DELETE FROM seen_postings WHERE key=?", (key,))
                continue
        kept, label = filters.evaluate(j, hit, cfg)
        verdict(j, kept, label)
        if key in unverified:  # found earlier through Google, when its details couldn't be read
            was_shown = bool(db.get(key)["kept"])
            db.update_details(key, j, kept, label)
            if not was_shown:
                db.set_new(key, kept and not silent)
            elif not kept:
                db.set_new(key, False)
            if was_shown:
                stored.add(key)
                unverified.discard(key)
                continue
        else:
            db.insert(key, j["url"], j, hit, kept, label, new=not silent, origin=origin)
        stored.add(key)
        unverified.discard(key)
        if kept and not silent and db.get(key)["status"] == "active":
            new_jobs.append({"title": j["title"], "company": j.get("company"), "label": label})
    keys = [j["key"] for j in wanted if j["key"] in stored]
    for s in srcs:
        db.mark_current("watch:" + s["url"], keys)
    matching = db.q("SELECT COUNT(*) n FROM jobs WHERE kept=1 AND key IN (SELECT key FROM job_sources WHERE source=?)",
                    ("watch:" + srcs[0]["url"],))[0]["n"]
    for s in srcs:
        extra = {"last_match": now()} if recent else {}
        db.update_source(s["url"], last_read=now(), jobs_open=len(jobs), jobs_matching=matching, error=None,
                         fail_count=0, skip_until=None, baseline_done=1, **extra)
    return new_jobs


def run(cfg, db, progress=None, on_new=None):
    """Returns (status dict, newly kept jobs). `on_new` is told about new jobs as they're found."""
    progress = progress or (lambda *a, **k: None)
    w = cfg["watch"]
    status = {"at": now(), "sites": 0, "readable": 0, "boards_read": 0, "failed": 0, "error": None, "fallback": None,
              "discovered": 0}
    new_jobs = []

    try:
        entries = list(bookmarks.read(w.get("bookmark_folders", []), w.get("firefox_profile", "")))
    except Exception as e:
        status["error"] = f"Couldn't read Firefox bookmarks: {e}"
        entries = None
    if entries is not None:
        entries += [("extra_urls", u, u) for u in w.get("extra_urls", [])]
        db.sync_sources(entries)

    progress("Checking bookmarks", 0, 1)
    for s, d in _detect([s for s in db.sources() if s["kind"] == "bookmark"], workers=8) or []:
        db.update_source(s["url"], ats=d["ats"], ident=d["ident"], how=d["how"], detected_at=now(),
                         fail_count=0, skip_until=None, error=None)

    if w.get("discover", True):
        try:
            discover.seed(db)
            progress("Looking for new companies", 0, 1)
            discover.daily_search(cfg, db)
            status["discovered"] = discover.process_queue(cfg, db)
        except Exception as e:
            traceback.print_exc()
            status["discovery_error"] = f"{type(e).__name__}: {e}"

    blocked = discover.blocked(cfg, db)
    sources = db.sources()
    status["sites"] = len(sources)
    readable = [s for s in sources if s["ats"] in boards.READERS]
    status["readable"] = len(readable)
    bookmarked = {discover.board_id(s["ats"], s["ident"]) for s in readable if s["kind"] != "discovered"}
    due = []
    for s in readable:
        bid = discover.board_id(s["ats"], s["ident"])
        if bid in blocked:
            db.drop_source("watch:" + s["url"], why="board blocked")
        elif s["kind"] == "discovered" and bid in bookmarked:
            db.remove_source(s["url"], why="board is now read through your bookmark")  # or a pasted link
        elif _stale(s):
            db.remove_source(s["url"], why="board dropped: no matching jobs lately")
        elif _due(s, cfg):
            due.append(s)
    new_jobs += read_sources(cfg, db, due, status, progress, on_new)

    if w.get("google_fallback", True):
        try:
            # Workday companies refusing direct reads are searched on Google too, until they answer again.
            refused = [s for s in sources if s["ats"] == "workday" and s["url"] in refused_urls(db)
                       and discover.board_id(s["ats"], s["ident"]) not in blocked]
            fb = _fallback(cfg, db, [s for s in sources if not s["ats"]] + refused, progress)
            if fb:
                status["fallback"], fb_new = fb
                new_jobs += fb_new
                if fb_new and on_new:
                    on_new(fb_new)
        except Exception as e:
            traceback.print_exc()
            status["fallback"] = {"at": now(), "error": f"{type(e).__name__}: {e}"}
    return status, new_jobs


def refused_urls(db):
    """Watched sources currently refusing direct reads (rate-limited), as set by _record_failure."""
    return set((db.get_meta("rate_limited", {}) or {}).keys())


def refused_tenants(db):
    by_url = {s["url"]: s for s in db.sources()}
    return {by_url[u]["ident"].split("|")[1].lower() for u in refused_urls(db)
            if u in by_url and by_url[u]["ats"] == "workday"}


def _fallback(cfg, db, unreadable, progress=lambda *a, **k: None):
    """Batched Google search of sites without a readable feed, at most every google_fallback_every_hours."""
    every = float(cfg["watch"].get("google_fallback_every_hours", 6)) * 3600
    last = db.get_meta("fallback_last", 0)
    if time.time() - last < every or not unreadable:
        return None
    s = cfg["search"]
    if not s.get("api_key"):
        return {"at": now(), "error": "no API key"}, []
    terms = sorted({_site_term(x["url"]) for x in unreadable})
    roles = search._or_group(s.get("role_terms", []))
    max_pages = int(cfg["watch"].get("google_fallback_max_pages", 3))
    hits, queries, pages, truncated, errors = [], 0, 0, 0, []
    batches = -(-len(terms) // SITES_PER_QUERY)
    for i in range(0, len(terms), SITES_PER_QUERY):
        progress("Google search of unreadable sites", i // SITES_PER_QUERY, batches)
        q = search._norm_quotes(search._or_group(terms[i:i + SITES_PER_QUERY], prefix="site:") + " " + roles)
        info = {}
        try:
            got = search.search_serper(q, {**s, "max_pages": max_pages}, info)
            activity.log("search", f"Google search of unreadable sites, batch {i // SITES_PER_QUERY + 1} of {batches}: "
                                   f"{len(got)} results")
            hits += got
            queries += 1
            pages += info.get("pages", 1)
            truncated += bool(info.get("truncated"))
        except Exception as e:
            errors.append(str(e)[:120])
            activity.log("search", f"Google search of unreadable sites, batch {i // SITES_PER_QUERY + 1} failed: {e}")
    if cfg["watch"].get("discover", True):
        discover.add_candidates(db, hits)
    keys, new = pipeline.handle_hits(db, hits, cfg, origin="Google (watched sites)", keep_pages=True, progress=progress)
    if queries:
        if errors:  # some batches failed: keep what their sites showed last time rather than dropping it
            keys = list(dict.fromkeys(keys + [r["key"] for r in db.q("SELECT key FROM job_sources WHERE source='fallback'")]))
        db.mark_current("fallback", keys)
        db.set_meta("fallback_last", time.time())
    st = {"at": now(), "sites": len(terms), "queries": queries, "pages": pages, "results": len(hits),
          "truncated": truncated, "max_pages": max_pages, "error": "; ".join(errors[:2]) or None}
    db.set_meta("fallback_status", st)
    return st, new
