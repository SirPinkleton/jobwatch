"""Find company job boards worth watching.

board_of() recognises the board behind a job URL or search hit. Candidates come from every search hit and from a
once-a-day set of wider Google searches (past month). Google's redirect links are never followed: for those, the
result's display link ("jobs.ashbyhq.com › neofinancial") names the board.
"""
import re
import time
import urllib.error
from urllib.parse import urlparse

from . import boards, enrich, search
from .db import now

MAX_CHECKS_PER_POLL = 40
MAX_WORKDAY_CHECKS_PER_POLL = 3
_LOCALE = re.compile(r"[a-z]{2}-[A-Za-z]{2}")
_NOT_A_COMPANY = {"", "...", "…", "job", "jobs", "embed", "apply", "details", "search", "v0", "v1", "login"}


def board_id(ats, ident):
    return f"{ats}:{ident}".lower()


def _segments(url, display):
    """(host, path segments) from the real URL, or from the display link of a wrapped result."""
    if url and not enrich.is_wrapper(url):
        u = urlparse(url)
        return (u.hostname or "").lower(), [x for x in u.path.split("/") if x]
    segs = [x.strip() for x in (display or "").split("›")]
    first = segs[0] if "://" in segs[0] else "https://" + segs[0]
    return (urlparse(first).hostname or "").lower(), segs[1:]


def board_of(hit):
    """(ats, ident) for a search hit {url, displayedLink}, else None. A Workday ident may have an empty site part
    ("host|tenant|") when the link doesn't name it; resolve() fills that in."""
    url = hit.get("url") or ""
    host, segs = _segments(url, hit.get("displayedLink"))
    company = segs[0] if segs and segs[0].lower() not in _NOT_A_COMPANY and not segs[0].endswith(("...", "…")) else None
    if host.endswith(".myworkdayjobs.com"):
        tenant = host.split(".")[0]
        rest = [s for s in segs if not _LOCALE.fullmatch(s)]
        site = rest[0] if rest else ""
        if enrich.is_wrapper(url) and len(rest) and rest[0].lower() in ("remote",):
            site = ""  # a truncated display link starting at the location
        if site.lower() in _NOT_A_COMPANY or site.endswith(("...", "…")) or not re.fullmatch(r"[A-Za-z0-9_-]+", site):
            site = ""
        return "workday", f"{host}|{tenant}|{site}"
    if host.endswith("greenhouse.io"):
        p = enrich.parse(url) if not enrich.is_wrapper(url) else None
        co = p["co"] if p else company
        return ("greenhouse", ("eu:" if ".eu." in host else "") + co) if co else None
    if host in ("jobs.lever.co", "jobs.eu.lever.co"):
        return ("lever", ("eu:" if ".eu." in host else "") + company) if company else None
    if host == "jobs.ashbyhq.com":
        return ("ashby", company) if company else None
    return None


def board_url(ats, ident):
    if ats == "workday":
        host, _, site = ident.split("|")
        return f"https://{host}/{site}"
    eu, slug = (".eu", ident[3:]) if ident.startswith("eu:") else ("", ident)
    return {"greenhouse": f"https://job-boards{eu}.greenhouse.io/{slug}", "lever": f"https://jobs{eu}.lever.co/{slug}",
            "ashby": f"https://jobs.ashbyhq.com/{slug}"}[ats]


def board_title(ats, ident):
    return ident.split("|")[1] if ats == "workday" else ident.removeprefix("eu:")


def resolve(ats, ident):
    """Confirm the board's feed loads and return its (ats, ident). Raises Gone/HTTPError/URLError otherwise."""
    if ats != "workday":
        boards.check(ats, ident)
        return ats, ident
    host, tenant, site = ident.split("|")
    last = enrich.Gone()
    sites = [site] if site else []
    sites += [x for x in (tenant, "External", "External_Careers", "Careers") if x.lower() != site.lower()]
    sites = sites[:4]  # each guess is a paced Workday request
    for x in sites:
        try:
            boards.check("workday", f"{host}|{tenant}|{x}")
            return "workday", f"{host}|{tenant}|{x}"
        except urllib.error.HTTPError as e:
            if e.code == 429 or e.code >= 500:
                raise
            last = e
    raise last


def blocked(cfg, db):
    """Lowercase board ids not to watch: the config list, overridden by Block/Unblock on the page."""
    out = {b.strip().lower() for b in cfg["watch"].get("blocked_boards", [])}
    for bid, on in (db.get_meta("blocked_boards", {}) or {}).items():
        (out.add if on else out.discard)(bid)
    return out


def set_blocked(db, bid, on):
    m = db.get_meta("blocked_boards", {}) or {}
    m[bid.lower()] = bool(on)
    db.set_meta("blocked_boards", m)


def _tenant(bid):
    """Workday boards are compared by host when the site isn't known yet."""
    return bid.split("|")[0] if bid.startswith("workday:") else bid


def add_candidates(db, hits):
    """Queue boards seen in search hits (no network)."""
    queue = db.get_meta("discovery_queue", {}) or {}
    n = len(queue)
    for h in hits:
        b = board_of(h)
        if b:
            bid = board_id(*b)
            # prefer a Workday candidate that names its site over one that doesn't
            if b[0] == "workday" and not b[1].split("|")[2] and any(_tenant(q) == _tenant(bid) for q in queue):
                continue
            queue.setdefault(bid, list(b))
    if len(queue) != n:
        db.set_meta("discovery_queue", queue)


def seed(db):
    """Once: queue the boards of every job already found through Google."""
    if db.get_meta("discovery_seeded"):
        return
    add_candidates(db, [{"url": r["url"]} for r in db.q("SELECT url FROM jobs WHERE origin LIKE 'Google%'")])
    db.set_meta("discovery_seeded", True)


def process_queue(cfg, db):
    """Check queued boards and start watching the ones whose feed loads. Returns how many were added."""
    queue = db.get_meta("discovery_queue", {}) or {}
    rejected = db.get_meta("discovery_rejected", {}) or {}
    bl = blocked(cfg, db)
    known = {board_id(s["ats"], s["ident"]) for s in db.sources() if s["ats"]}
    known_hosts = {_tenant(k) for k in known if k.startswith("workday:")}
    added = checks = wd_checks = 0
    for bid, (ats, ident) in list(queue.items()):
        no_site = ats == "workday" and not ident.split("|")[2]
        if bid in known or bid in bl or (no_site and _tenant(bid) in known_hosts) \
                or time.time() - rejected.get(bid, 0) < 7 * 86400:
            del queue[bid]
            continue
        if checks >= MAX_CHECKS_PER_POLL:
            break
        if ats == "workday":
            if wd_checks >= MAX_WORKDAY_CHECKS_PER_POLL:
                continue  # Workday is paced: a few new companies per scan
            wd_checks += 1
        checks += 1
        try:
            ats, ident = resolve(ats, ident)
        except (enrich.Gone, urllib.error.HTTPError) as e:
            if getattr(e, "code", 404) == 429 or getattr(e, "code", 404) >= 500:
                continue  # busy: try again next poll
            rejected[bid] = time.time()
            del queue[bid]
            continue
        except Exception:
            continue  # offline or odd reply: keep it queued
        del queue[bid]
        rid = board_id(ats, ident)
        if rid in known or rid in bl:
            continue
        db.add_source(board_url(ats, ident), board_title(ats, ident), ats, ident, "discovered", "found in search results")
        known.add(rid)
        known_hosts.add(_tenant(rid))
        added += 1
    db.set_meta("discovery_queue", queue)
    db.set_meta("discovery_rejected", {k: v for k, v in rejected.items() if time.time() - v < 7 * 86400})
    return added


def daily_search(cfg, db):
    """Wider Google searches for new companies, once a day, never more than the configured number of requests."""
    w, s = cfg["watch"], cfg["search"]
    cap = int(w.get("discovery_max_queries_per_day", 14))
    if not w.get("discover", True) or cap <= 0 or not s.get("api_key") or time.time() - db.get_meta("discovery_last", 0) < 20 * 3600:
        return None
    wt = search._or_group(s.get("workplace_terms", []))
    queries = [f'site:{site} "{role}" {wt}'.strip() for role in s.get("role_terms", []) for site in s.get("sites", [])]
    if not queries:
        return None
    db.set_meta("discovery_last", time.time())  # set first, so a failure can't repeat the run all day
    pos = db.get_meta("discovery_pos", 0) % len(queries)
    used, results, error = 0, 0, None
    for step in range(len(queries)):
        if used >= cap:
            break
        q = search._norm_quotes(queries[(pos + step) % len(queries)])
        info = {}
        try:
            hits = search.search_serper(q, {**s, "time_window": "m", "max_pages": min(3, cap - used)}, info)
        except Exception as e:
            used += info.get("pages", 0) + 1
            error = str(e)[:160]
            break
        used += info.get("pages", 1)
        results += len(hits)
        add_candidates(db, hits)
        db.set_meta("discovery_pos", (pos + step + 1) % len(queries))
    st = {"at": now(), "queries": used, "results": results, "error": error}
    db.set_meta("discovery_status", st)
    return st


def watch_link(cfg, db, url):
    """Watch the board behind a link the user pasted. Returns (source url, message); source url is None on failure."""
    from . import ats as ats_mod
    u = urlparse(url)
    if u.scheme not in ("http", "https") or not u.hostname:
        return None, "That doesn't look like a web link."
    b = board_of({"url": url})
    try:
        if b:
            ats, ident = resolve(*b)
        else:
            d = ats_mod.detect(url, "")
            if d["ats"] not in boards.READERS:
                return None, f"JobWatch can't read this site's jobs directly ({d['how']})."
            ats, ident = d["ats"], d["ident"]
            boards.check(ats, ident)
    except Exception as e:
        return None, f"Found a job board there, but it didn't load ({getattr(e, 'code', '') or type(e).__name__})."
    bid = board_id(ats, ident)
    set_blocked(db, bid, False)
    name = f"{board_title(ats, ident) if ats in ('workday', 'greenhouse', 'lever', 'ashby') else u.hostname} ({boards.LABELS[ats]})"
    same = [s for s in db.sources() if s["ats"] and board_id(s["ats"], s["ident"]) == bid]
    for s in same:
        if s["kind"] != "discovered":
            return s["url"], f"Already watching {name}."
    src = same[0]["url"] if same else (board_url(ats, ident) if ats in ("workday", "greenhouse", "lever", "ashby") else url)
    db.add_source(src, same[0]["title"] if same else name.rsplit(" (", 1)[0], ats, ident, "pasted", "link you pasted")
    return src, f"Now watching {name}. Any matching jobs will show up within a minute."
