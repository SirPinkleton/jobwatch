"""Read every open job from a company's job board.

list_jobs(ats, ident) -> [details] where each details dict has the same shape as enrich.fetch() output
(title, company, locations, countries, workplace, posted, text, ok, gone, board) plus url and key.
Keys for Greenhouse / Lever / Ashby / Workday match enrich.parse(), so a job found both on a watched board
and through the Google search is a single row.

complete(ats, ident, job) fills in details that a board's list doesn't include (Workday, BambooHR), and is
only called for new jobs whose title passes the filter.
"""
import re
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta
from urllib.parse import urlparse

from . import enrich, pacer
from .enrich import UA, TIMEOUT, _get, _plain, _post, _workplace

LABELS = {"greenhouse": "Greenhouse", "lever": "Lever", "ashby": "Ashby", "workday": "Workday", "workable": "Workable",
          "smartrecruiters": "SmartRecruiters", "recruitee": "Recruitee", "bamboohr": "BambooHR",
          "teamtailor": "Teamtailor", "personio": "Personio", "pinpoint": "Pinpoint"}


def _text(url):
    req = urllib.request.Request(url, headers={**UA, "Accept": "application/xml, text/xml, */*"})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        return r.read().decode("utf-8", "replace")


def _job(**kw):
    d = {"title": None, "company": None, "locations": [], "countries": [], "workplace": None, "posted": None,
         "text": "", "ok": True, "gone": False, "error": None}
    d.update(kw)
    d["title"] = (d["title"] or "").strip()
    d["locations"] = [l for l in dict.fromkeys(d["locations"]) if l]
    d["countries"] = [c for c in d["countries"] if c]
    return d


def _place(*parts):
    return ", ".join(p for p in parts if p)


# ---------------- readers ----------------

def _greenhouse(ident):
    eu = ident.startswith("eu:")
    slug = ident[3:] if eu else ident
    base = "https://boards-api.greenhouse.io"  # serves EU-hosted boards too
    company = None
    try:
        company = _get(f"{base}/v1/boards/{slug}", tries=1).get("name")
    except Exception:
        pass
    return [_job(board="greenhouse", key=f"greenhouse:{slug.lower()}:{j['id']}", url=j.get("absolute_url"),
                 **enrich.greenhouse_fields(j, company or slug))
            for j in _get(f"{base}/v1/boards/{slug}/jobs?content=true").get("jobs", [])]


def _lever(ident):
    eu = ident.startswith("eu:")
    slug = ident[3:] if eu else ident
    base = "https://api.eu.lever.co" if eu else "https://api.lever.co"
    return [_job(board="lever", key=f"lever:{d['id']}", url=d.get("hostedUrl"), **enrich.lever_fields(d, slug))
            for d in _get(f"{base}/v0/postings/{slug}?mode=json")]


def _ashby(ident):
    return [_job(board="ashby", key=f"ashby:{j['id']}", url=j.get("jobUrl"), **enrich.ashby_fields(j, ident))
            for j in _get(f"https://api.ashbyhq.com/posting-api/job-board/{ident}").get("jobs", [])]


def _posted_on(text):
    """Workday's list says "Posted Today" / "Posted Yesterday" / "Posted 3 Days Ago" / "Posted 30+ Days Ago"."""
    t = (text or "").lower()
    today = date.today()
    if "today" in t:
        return today.isoformat()
    if "yesterday" in t:
        return (today - timedelta(days=1)).isoformat()
    m = re.search(r"(\d+)\+?\s*day", t)
    return (today - timedelta(days=int(m[1]) + (1 if "+" in t else 0))).isoformat() if m else None


def _wd_post(url, body):
    """Every Workday request goes through the shared pacer (see pacer.py)."""
    pacer.wait(urlparse(url).hostname.split(".")[0])
    return _post(url, body)


def workday_page(ident, offset=0, text=""):
    """One paced Workday request: (jobs on that page, the board's total, how many postings came back)."""
    host, tenant, site = ident.split("|")
    d = _wd_post(f"https://{host}/wday/cxs/{tenant}/{site}/jobs",
                 {"appliedFacets": {}, "limit": 20, "offset": offset, "searchText": text})
    posts = d.get("jobPostings", []) or []
    return workday_jobs(host, tenant, site, posts), d.get("total") or 0, len(posts)


def workday_jobs(host, tenant, site, posts):
    """Workday's jobPostings → our job dicts (also used for jobs sent in from the browser, see watch.import_workday)."""
    jobs = []
    for j in posts:
        url = f"https://{host}/{site}{j.get('externalPath') or ''}"
        p = enrich.parse(url)
        if not p:
            continue
        loc = j.get("locationsText") or ""
        jobs.append(_job(board="workday", key=p["key"], url=url, title=j.get("title"), company=tenant,
                         locations=[loc], workplace=_workplace(loc), posted=_posted_on(j.get("postedOn")), partial=True))
    return jobs


def _workable(ident):
    out = []
    for j in _get(f"https://apply.workable.com/api/v1/widget/accounts/{ident}").get("jobs", []):
        loc = _place(j.get("city"), j.get("state"), j.get("country"))
        out.append(_job(board="workable", key=f"workable:{ident.lower()}:{j.get('shortcode')}", url=j.get("url"),
                        title=j.get("title"), company=ident, locations=[loc], countries=[j.get("country")],
                        workplace="remote" if j.get("telecommuting") else _workplace(loc),
                        posted=j.get("published_on") or j.get("created_at")))
    return out


def _smartrecruiters(ident):
    out, offset = [], 0
    while offset < 500:
        d = _get(f"https://api.smartrecruiters.com/v1/companies/{ident}/postings?limit=100&offset={offset}")
        content = d.get("content", [])
        for j in content:
            l = j.get("location") or {}
            loc = _place(l.get("city"), l.get("region"), (l.get("country") or "").upper())
            wp = "remote" if l.get("remote") else "hybrid" if l.get("hybrid") else _workplace(loc)
            out.append(_job(board="smartrecruiters", key=f"smartrecruiters:{ident.lower()}:{j['id']}",
                            url=f"https://jobs.smartrecruiters.com/{ident}/{j['id']}", title=j.get("name"),
                            company=(j.get("company") or {}).get("name") or ident, locations=[loc],
                            countries=[(l.get("country") or "").upper()], workplace=wp, posted=j.get("releasedDate")))
        offset += 100
        if len(content) < 100 or offset >= d.get("totalFound", 0):
            break
    return out


def _recruitee(ident):
    out = []
    for j in _get(f"https://{ident}.recruitee.com/api/offers/").get("offers", []):
        loc = j.get("location") or _place(j.get("city"), j.get("country"))
        wp = "remote" if j.get("remote") else "hybrid" if j.get("hybrid") else "onsite" if j.get("on_site") else None
        out.append(_job(board="recruitee", key=f"recruitee:{ident}:{j['id']}", url=j.get("careers_url"),
                        title=j.get("title"), company=j.get("company_name") or ident, locations=[loc],
                        countries=[j.get("country_code")], workplace=wp,
                        posted=(j.get("published_at") or "").replace(" UTC", "+00:00").replace(" ", "T", 1) or None,
                        text=_plain(j.get("description"))))
    return out


def _bamboohr(ident):
    out = []
    for j in _get(f"https://{ident}.bamboohr.com/careers/list").get("result", []):
        a = j.get("atsLocation") or {}
        loc = _place(a.get("city"), a.get("state") or a.get("province"), a.get("country"))
        out.append(_job(board="bamboohr", key=f"bamboohr:{ident}:{j['id']}",
                        url=f"https://{ident}.bamboohr.com/careers/{j['id']}", title=j.get("jobOpeningName"),
                        company=ident, locations=[loc], countries=[a.get("country")],
                        workplace="remote" if j.get("isRemote") else None, partial=True))
    return out


def _teamtailor(host):
    root = ET.fromstring(_text(f"https://{host}/jobs.rss"))
    ns = {"tt": "https://teamtailor.com/locations"}
    out = []
    for it in root.iter("item"):
        g = lambda tag: (it.findtext(tag) or "").strip()
        locs = [_place(l.findtext("tt:city", "", ns), l.findtext("tt:country", "", ns))
                for l in it.findall("tt:locations/tt:location", ns)]
        remote = g("remoteStatus").lower()
        wp = "remote" if remote in ("fully", "remote", "temporary") else "hybrid" if remote == "hybrid" else None
        try:
            posted = datetime.strptime(g("pubDate"), "%a, %d %b %Y %H:%M:%S %z").isoformat()
        except ValueError:
            posted = None
        out.append(_job(board="teamtailor", key=f"teamtailor:{host}:{g('guid') or g('link')}", url=g("link"),
                        title=g("title"), company=root.findtext("channel/title") or host, locations=locs,
                        countries=[l.findtext("tt:country", "", ns) for l in it.findall("tt:locations/tt:location", ns)],
                        workplace=wp, posted=posted, text=_plain(g("description"))))
    return out


def _personio(ident):
    root = ET.fromstring(_text(f"https://{ident}.jobs.personio.de/xml"))
    out = []
    for p in root.iter("position"):
        g = lambda tag: (p.findtext(tag) or "").strip()
        offices = [g("office")] + [(o.text or "").strip() for o in p.findall("additionalOffices/office")]
        out.append(_job(board="personio", key=f"personio:{ident}:{g('id')}",
                        url=f"https://{ident}.jobs.personio.de/job/{g('id')}", title=g("name"),
                        company=g("subcompany") or ident, locations=offices, workplace=_workplace(" ".join(offices)),
                        posted=g("createdAt") or None,
                        text=_plain(" ".join((d.findtext("value") or "") for d in p.findall("jobDescriptions/jobDescription")))))
    return out


def _pinpoint(ident):
    host = ident if "." in ident else f"{ident}.pinpointhq.com"
    out = []
    for j in _get(f"https://{host}/postings.json").get("data", []):
        l = j.get("location") or {}
        loc = _place(l.get("city") or l.get("name"), l.get("province"))
        out.append(_job(board="pinpoint", key=f"pinpoint:{host}:{j['id']}", url=j.get("url"), title=j.get("title"),
                        company=host.split(".")[0] if host.endswith("pinpointhq.com") else urlparse("//" + host).hostname,
                        locations=[loc], workplace=_workplace(j.get("workplace_type")),
                        text=_plain(j.get("description"))))
    return out


READERS = {"greenhouse": _greenhouse, "lever": _lever, "ashby": _ashby, "workable": _workable,
           "smartrecruiters": _smartrecruiters, "recruitee": _recruitee, "bamboohr": _bamboohr,
           "teamtailor": _teamtailor, "personio": _personio, "pinpoint": _pinpoint}
READERS["workday"] = lambda ident: workday_page(ident)[0]  # watch.py reads Workday boards itself, paced; see _read_workday


_GENERIC = {"engineer", "developer", "development", "in", "of", "and", "the", "senior"}


def search_words(cfg):
    """Distinctive words from title_keywords, for searching big Workday boards: SDET, software, test, QA…"""
    out = []
    for k in cfg["filter"].get("title_keywords", []):
        words = [w for w in re.findall(r"[a-z0-9+#]+", k.lower())]
        pick = next((w for w in words if w not in _GENERIC), words[0] if words else None)
        if pick and pick not in out:
            out.append(pick)
    return out


def list_jobs(ats, ident):
    return READERS[ats](ident)


def check(ats, ident):
    """Raise if the board's feed doesn't load (one light request)."""
    if ats == "workday":
        host, tenant, site = ident.split("|")
        _wd_post(f"https://{host}/wday/cxs/{tenant}/{site}/jobs", {"appliedFacets": {}, "limit": 1, "offset": 0, "searchText": ""})
    elif ats == "greenhouse":
        _get(f"https://boards-api.greenhouse.io/v1/boards/{ident.removeprefix('eu:')}", tries=1)
    else:
        READERS[ats](ident)


def complete(ats, ident, job):
    """Fetch full details for boards whose list view is partial. Returns the improved job dict."""
    if not job.get("partial"):
        return job
    try:
        if ats == "workday":
            d = enrich.fetch(enrich.parse(job["url"]))
            if d.get("ok"):
                return {**job, **d, "url": job["url"], "key": job["key"], "partial": False}
        elif ats == "bamboohr":
            o = _get(f"https://{ident}.bamboohr.com/careers/{job['key'].split(':')[-1]}/detail").get("result", {}) \
                .get("jobOpening", {})
            return {**job, "posted": o.get("datePosted") or job.get("posted"), "text": _plain(o.get("description")),
                    "partial": False}
    except Exception:
        pass
    return job
