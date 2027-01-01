"""Turn Google search hits into stored, filtered jobs. Shared by the main search and the watch fallback."""
import json
import re
from urllib.parse import urlparse

from . import activity, enrich, filters


# A careers-site page counts as a job posting only if its address identifies a single job:
# a job ID after a job-ish path segment (/jobs/10544261, /job_details/3998…, /position/ab12cd34ef),
# a long numeric ID segment (/744000164018794-software-engineer), or a job-ID query parameter.
_JOB_PATH = re.compile(
    r"/(?:jobs?|positions?|postings?|openings?|vacanc(?:y|ies)|requisitions?|job[_-]details|careers?/job)/"
    r"(?:[^/?#]*/)?(?:[A-Za-z]{0,4}-?\d{4,}|[0-9a-f]{8}-[0-9a-f]{4}|[A-Za-z0-9]{6,}[-_][A-Za-z0-9-]{4,})"
    r"|/\d{6,}(?:[-/?#]|$)"
    r"|[?&](?:gh_jid|jobid|job_id|jid|reqid|requisitionid|postingid)=\w{3,}", re.I)
_NOT_JOBS = re.compile(r"^(?:community|forums?|blog|news|support|help|wiki|store|shop)\.|"
                       r"/(?:forums?|topics?|threads?|blog|news|community|press|articles?|search)(?:/|$)", re.I)


def looks_like_job_page(url):
    u = urlparse(url)
    target = (u.hostname or "") + u.path + ("?" + u.query if u.query else "")
    return bool(_JOB_PATH.search(u.path + ("?" + u.query if u.query else ""))) and not _NOT_JOBS.search(target)


def _page_placeholder(url):
    u = urlparse(url)
    return {"board": "page", "key": f"page:{(u.hostname or '').lower()}{u.path.rstrip('/')}"}


def _watched(db):
    """Board ids, and Workday companies, that JobWatch already reads directly."""
    from . import discover
    ids, tenants = set(), set()
    for s in db.sources():
        if s["ats"]:
            ids.add(discover.board_id(s["ats"], s["ident"]))
            if s["ats"] == "workday":
                tenants.add(s["ident"].split("|")[1].lower())
    return ids, tenants


def _workday_tenant(p, hit):
    """The Workday company behind a parsed hit (a job URL, or an unresolved Google redirect), else None."""
    from . import discover
    if p.get("board") == "workday":
        return p["tenant"].lower()
    b = discover.board_of(hit)
    return b[1].split("|")[1].lower() if b and b[0] == "workday" else None


def _company(ats, ident):
    """A board's company, ignoring the Workday host and site (a search link often doesn't name the site)."""
    return ats, (ident.split("|")[1] if ats == "workday" else ident).lower()


def _verdict(title, company, origin, kept, label):
    activity.log("new job", f"{activity.job(title, company)[:-1]}, via {origin})" if company
                 else f"{title} (via {origin})")
    activity.log("matched filter" if kept else "failed filter", f"{title}: {label}")


def handle_hits(db, hits, cfg, origin="Google search", keep_pages=False, progress=None):
    """Store each hit's job (fetching details for unseen ones). Returns (keys seen, newly kept jobs).

    keep_pages: also store results that aren't on a supported job board (custom careers sites), so they show up
    under Filtered out as unverifiable instead of disappearing silently."""
    from . import discover, watch
    seen_keys, new_jobs = [], []
    watched_ids, watched_tenants = _watched(db)
    refused = watch.refused_tenants(db)  # Workday companies refusing JobWatch right now
    watched_tenants -= refused
    # Only boards blocked with the page's Block button: config-blocked ones (jobgether, an aggregator) are
    # just too big to read whole, and their jobs are still wanted from search.
    blocked = {_company(*bid.split(":", 1)) for bid, on in (db.get_meta("blocked_boards", {}) or {}).items() if on}
    for i, hit in enumerate(hits):
        if progress:
            progress("Checking search results", i, len(hits))
        b = discover.board_of(hit)
        if b and _company(*b) in blocked:  # its jobs stay out, however they're found
            activity.log("skipped", f"{hit.get('title')}: {discover.board_id(*b)} is blocked")
            continue
        if enrich.is_wrapper(hit["url"]):
            # A Google redirect to a company JobWatch already reads directly: its board read will find the job,
            # so skip the slow lookup (for Workday it can mean several paced requests).
            if b and (discover.board_id(*b) in watched_ids
                      or (b[0] == "workday" and b[1].split("|")[1].lower() in watched_tenants)):
                continue
            # (no Workday lookups for a company that is refusing us: they'd only prolong the block)
            if not (b and b[0] == "workday" and b[1].split("|")[1].lower() in refused):
                real = enrich.locate(hit)
                if real:
                    hit = {**hit, "url": real}
        p = enrich.parse(hit["url"])
        if not p and enrich.is_wrapper(hit["url"]):
            p = enrich.unresolved(hit)
        if not p and keep_pages and looks_like_job_page(hit["url"]):
            p = _page_placeholder(hit["url"])
        if not p or p["key"] in seen_keys:
            continue
        key = p["key"]
        seen_keys.append(key)
        row = db.get(key)
        tenant = _workday_tenant(p, hit)
        if row is None:
            if tenant in refused:  # don't ask Workday: judge on the search result's title alone, and say so
                d = {"ok": False, "gone": False, "board": "workday", "company": tenant,
                     "title": enrich._clean_search_title(hit.get("title")).strip() or None,
                     "error": filters.WORKDAY_REFUSING}
                kept, label = filters.evaluate(d, hit, cfg)
                db.insert(key, hit["url"], d, hit, kept, label, origin=origin)
                _verdict(d["title"] or hit.get("title"), tenant, origin, kept, label)
                if kept:
                    new_jobs.append({"title": d["title"] or hit.get("title"), "company": tenant, "label": label})
                continue
            d = enrich.fetch(p) if p["board"] != "page" else {
                "ok": False, "gone": False, "board": "page",
                "error": "careers-site page; its date and location can't be read"}
            kept, label = filters.evaluate(d, hit, cfg)
            db.insert(key, hit["url"], d, hit, kept, label, origin=origin)
            _verdict(d.get("title") or hit.get("title"), d.get("company"), origin, kept, label)
            if kept:
                new_jobs.append({"title": d.get("title") or hit.get("title"), "company": d.get("company"),
                                 "label": label})
        else:
            old = json.loads(row["details"] or "{}")
            if not old.get("ok") and not old.get("gone") and p["board"] not in ("unresolved", "page") \
                    and tenant not in refused:
                d = enrich.fetch(p)  # transient failure last time: retry
                kept, label = filters.evaluate(d, hit, cfg)
                db.update_details(key, d, kept, label)
                activity.log("matched filter" if kept else "failed filter",
                             f"{row['title']}: {label} (details retried; they failed last time)")
    return seen_keys, new_jobs
