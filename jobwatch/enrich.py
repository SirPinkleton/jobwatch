"""Turn a search-result URL into a stable job key and fetch structured details from the job board's
public JSON API (title, locations, remote/hybrid, posting date, description)."""
import html
import json
import re
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlparse

UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) JobWatch/1.0", "Accept": "application/json"}
TIMEOUT = 20


def _plain(h):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html.unescape(h or ""))).strip()[:20000]


def _workplace(value):
    v = (value or "").lower()
    if "remote" in v:
        return "remote"
    if "hybrid" in v:
        return "hybrid"
    if v in ("onsite", "on-site", "on site", "in office", "office"):
        return "onsite"
    return None


# ---------- Google redirect links ----------
# Serper sometimes returns google.com/goto?url=… wrappers instead of the job URL, and Google answers
# automated requests for those with a "verifying your request" check. Rather than going through Google,
# we find the job on the board itself using the result's display link ("jobs.lever.co › telesat") and title.

def is_wrapper(url):
    u = urlparse(url)
    return (u.hostname or "").lower().endswith("google.com") and u.path in ("/goto", "/url")


def _words(s):
    return re.findall(r"[a-z0-9]+", (s or "").lower())


def _clean_search_title(t):
    t = re.sub(r"\s*(\.\.\.|…)\s*$", "", t or "")
    t = re.sub(r"\s+[-|–]\s+(myworkdayjobs\.com|workday|lever|greenhouse|ashby)\s*$", "", t, flags=re.I)
    m = re.match(r"job application for (.+?) at .+$", t, re.I)
    return m[1] if m else t


def _title_matches(board_title, search_title):
    b, s = _words(board_title), _words(_clean_search_title(search_title))
    if not b or not s:
        return False
    bj, sj = " ".join(b), " ".join(s)
    return bj in sj or (len(s) >= 3 and bj.startswith(sj))


def _post(url, body):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={**UA, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        return json.loads(r.read().decode("utf-8"))


def locate(hit):
    """Return the real job URL for a wrapped search result, or None."""
    disp = hit.get("displayedLink") or ""
    segs = [x.strip() for x in disp.split("›")]
    host = (urlparse(segs[0] if "://" in segs[0] else "https://" + segs[0]).hostname or "").lower()
    first = segs[1] if len(segs) > 1 and segs[1] not in ("...", "…", "job", "jobs") else None
    title = hit.get("title") or ""
    try:
        if host.endswith("lever.co") and first:
            base = "https://api.eu.lever.co" if ".eu." in host else "https://api.lever.co"
            for j in _get(f"{base}/v0/postings/{first}?mode=json"):
                if _title_matches(j.get("text"), title):
                    return j.get("hostedUrl")
        elif host.endswith("greenhouse.io") and first:
            for j in _get(f"https://boards-api.greenhouse.io/v1/boards/{first}/jobs").get("jobs", []):
                if _title_matches(j.get("title"), title):
                    return j.get("absolute_url")
        elif host.endswith("ashbyhq.com") and first:
            for j in _get(f"https://api.ashbyhq.com/posting-api/job-board/{first}").get("jobs", []):
                if _title_matches(j.get("title"), title):
                    return j.get("jobUrl")
        elif host.endswith(".myworkdayjobs.com"):
            tenant = host.split(".")[0]
            segs_site = [x for x in segs[1:] if x not in ("...", "…", "job", "jobs", "apply", "details")
                         and not x.endswith(("...", "…")) and not re.fullmatch(r"[a-z]{2}-[A-Za-z]{2}", x)]
            sites = segs_site[:1]
            sites += [s for s in (tenant, "External", "EXT", "Careers") if s not in sites]
            sites = sites[:3]  # each guess is a paced Workday request (at most one per company per minute)
            for site in sites:
                try:
                    from . import pacer
                    pacer.wait(tenant)
                    d = _post(f"https://{host}/wday/cxs/{tenant}/{site}/jobs",
                              {"appliedFacets": {}, "limit": 20, "offset": 0,
                               "searchText": _clean_search_title(title)})
                except Exception:
                    continue
                matches = [j for j in d.get("jobPostings", []) if _title_matches(j.get("title"), title)]
                if len(matches) == 1:  # several postings with the same title: can't tell which one
                    return f"https://{host}/{site}{matches[0]['externalPath']}"
                break  # right site, no unique match
    except Exception:
        pass
    return None


# ---------- URL parsing -> (key, fetcher) ----------

def parse(url):
    """Return a dict {board, key, ...} for a job-posting URL, or None if it isn't one we understand."""
    u = urlparse(url)
    host = (u.hostname or "").lower()
    parts = [p for p in u.path.split("/") if p]

    if host.endswith(".myworkdayjobs.com"):
        if parts and re.fullmatch(r"[a-z]{2}-[A-Za-z]{2}", parts[0]):
            parts = parts[1:]
        for marker in ("job", "details"):
            if marker in parts:
                i = parts.index(marker)
                rest = parts[i + 1:]
                # apply pages (…/job/<loc>/<slug>/apply/useMyLastApplication) → the posting itself
                low = [x.lower() for x in rest]
                if "apply" in low:
                    rest = rest[:low.index("apply")]
                if not rest or i == 0:
                    return None
                tenant = host.split(".")[0]
                return {"board": "workday", "key": f"workday:{tenant}:{rest[-1].lower()}",
                        "host": host, "tenant": tenant, "site": parts[0], "rest": rest}
        return None

    if host.endswith("greenhouse.io"):
        qs = parse_qs(u.query)
        if "token" in qs and "for" in qs:
            co, jid = qs["for"][0], qs["token"][0]
        elif len(parts) >= 3 and parts[1] == "jobs" and parts[2].isdigit():
            co, jid = parts[0], parts[2]
        else:
            return None
        return {"board": "greenhouse", "key": f"greenhouse:{co.lower()}:{jid}", "co": co, "id": jid,
                "eu": ".eu." in host}

    if host.endswith("lever.co"):
        if len(parts) >= 2 and re.fullmatch(r"[0-9a-f-]{36}", parts[1]):
            return {"board": "lever", "key": f"lever:{parts[1]}", "co": parts[0], "id": parts[1],
                    "eu": ".eu." in host}
        return None

    if host.endswith("ashbyhq.com"):
        if len(parts) >= 2 and re.fullmatch(r"[0-9a-f-]{36}", parts[1]):
            return {"board": "ashby", "key": f"ashby:{parts[1]}", "co": parts[0], "id": parts[1]}
        return None
    return None


# ---------- fetchers ----------

def _get(url, tries=3):
    # urllib rather than requests: Workday answers 429 to requests' connection style but not to urllib.
    for attempt in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=TIMEOUT) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code in (403, 404, 410):  # Workday answers 403 for closed/unlisted postings
                raise Gone()
            if e.code in (500, 502, 503) and attempt < tries - 1:  # 429: back off, don't hammer
                time.sleep(3 * (attempt + 1))
                continue
            raise


class Gone(Exception):
    pass


def _workday(p):
    from . import pacer
    pacer.wait(p["tenant"])
    return workday_fields(_get(f"https://{p['host']}/wday/cxs/{p['tenant']}/{p['site']}/job/{'/'.join(p['rest'])}"),
                          p["tenant"])


def workday_fields(d, tenant):
    """A Workday job-detail answer → our fields (also used for details sent in from the browser)."""
    i = d.get("jobPostingInfo") or {}
    if not i:
        raise Gone()
    locs = [i.get("location")] + list(i.get("additionalLocations") or [])
    countries = []
    for c in ((i.get("jobRequisitionLocation") or {}).get("country") or {}, i.get("country") or {}):
        countries += [v for v in (c.get("alpha2Code"), c.get("descriptor")) if v]
    return {
        "title": i.get("title"),
        "company": (d.get("hiringOrganization") or {}).get("name") or tenant,
        "locations": [l for l in locs if l],
        "countries": countries,
        "workplace": _workplace(i.get("remoteType")),
        "posted": i.get("startDate"),  # date the posting went live, e.g. "2026-11-23"
        "text": _plain(i.get("jobDescription")),
    }


# One mapping per system from its job JSON to our fields, shared by the single-job fetchers here and the
# whole-board readers in boards.py, so a job found both ways gets the same verdict.

def _fields(title, company, locations, countries, workplace, posted, text):
    return {"title": (title or "").strip(), "company": company,
            "locations": [l for l in dict.fromkeys(locations) if l], "countries": [c for c in countries if c],
            "workplace": workplace, "posted": posted, "text": text}


def greenhouse_fields(j, company):
    # The job's own location decides. Office names only stand in when it has none: some companies file every job
    # under one office (e.g. Bespoke Technologies: all jobs under "US - Remote", on-site ones included).
    own = (j.get("location") or {}).get("name")
    locs = [own] if own else [o.get("location") or o.get("name") for o in j.get("offices") or []]
    txt = " ".join(l for l in locs if l).lower()
    return _fields(j.get("title"), company, locs, [],
                   "remote" if "remote" in txt else "hybrid" if "hybrid" in txt else None,
                   j.get("first_published") or j.get("updated_at"), _plain(j.get("content")))


def lever_fields(d, company):
    cat = d.get("categories") or {}
    created = d.get("createdAt")
    return _fields(d.get("text"), company, [cat.get("location")] + list(cat.get("allLocations") or []),
                   [d.get("country")], _workplace(d.get("workplaceType")),
                   datetime.fromtimestamp(created / 1000, timezone.utc).isoformat() if created else None,
                   (d.get("descriptionPlain") or "")[:20000])


def ashby_fields(j, company):
    sec = j.get("secondaryLocations") or []
    country = lambda x: ((x.get("address") or {}).get("postalAddress") or {}).get("addressCountry")
    return _fields(j.get("title"), company, [j.get("location")] + [s.get("location") for s in sec],
                   [country(j)] + [country(s) for s in sec],
                   # workplaceType is what the page shows; isRemote is also true for hybrid jobs
                   _workplace(j.get("workplaceType")) or ("remote" if j.get("isRemote") else None),
                   j.get("publishedAt"), (j.get("descriptionPlain") or "")[:20000])


def _greenhouse(p):
    d = _get(f"https://boards-api.greenhouse.io/v1/boards/{p['co']}/jobs/{p['id']}")  # serves EU-hosted boards too
    return greenhouse_fields(d, d.get("company_name") or p["co"])


def _lever(p):
    base = "https://api.eu.lever.co" if p["eu"] else "https://api.lever.co"
    return lever_fields(_get(f"{base}/v0/postings/{p['co']}/{p['id']}"), p["co"])


_ashby_cache = {}


def _ashby(p):
    co = p["co"]
    if co not in _ashby_cache:
        _ashby_cache[co] = _get(f"https://api.ashbyhq.com/posting-api/job-board/{co}").get("jobs", [])
    job = next((j for j in _ashby_cache[co] if j.get("id") == p["id"]), None)
    if not job:
        raise Gone()
    return ashby_fields(job, co)


FETCHERS = {"workday": _workday, "greenhouse": _greenhouse, "lever": _lever, "ashby": _ashby}


def clear_cache():
    _ashby_cache.clear()


def unresolved(hit):
    """Placeholder for a search result whose real job URL couldn't be found. Keyed by board + title so
    the same job isn't reported as new on every poll (Google's wrapper URLs change each time)."""
    host = (hit.get("displayedLink") or "").split("›")[0].strip()
    first = " ".join(_words(_clean_search_title(hit.get("title"))))
    return {"board": "unresolved", "key": f"unresolved:{host}:{first}"}


def fetch(p):
    """Always returns a details dict; ok=False with error/gone on failure."""
    if p["board"] == "unresolved":
        return {"ok": False, "gone": False, "board": "unresolved",
                "error": "couldn't find this job on the board; the link goes through Google"}
    try:
        d = FETCHERS[p["board"]](p)
        d.update(ok=True, gone=False, error=None)
    except Gone:
        d = {"ok": False, "gone": True, "error": "posting not available (probably closed)"}
    except Exception as e:  # network, JSON, unexpected shape
        d = {"ok": False, "gone": False, "error": f"{type(e).__name__}: {e}"[:300]}
    d["board"] = p["board"]
    return d
