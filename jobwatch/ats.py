"""Work out which job system (ATS) sits behind a careers page, so its jobs can be read directly.

detect(url, title) -> {"ats", "ident", "how"} or {"ats": None, "how": reason}
"""
import re
import urllib.request
from urllib.parse import urlparse

from .enrich import UA, _get

_BROWSER = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:130.0) Gecko/20100101 Firefox/130.0",
            "Accept": "text/html,application/xhtml+xml,*/*"}
_JUNK = {"embed", "www", "app", "api", "cdn", "static", "assets", "careers-analytics", "oneclick-ui", "j", "js",
         "jobs", "boards", "v1", "share", "widget", "integrations", "images", "sr-jobs", "en", "en-us", "search"}

# (ats, regex over URL or HTML, group → ident). Idents that are generic words are rejected via _JUNK.
_PATTERNS = [
    ("greenhouse", r"boards(?:-api)?(\.eu)?\.greenhouse\.io/(?:v1/boards/|embed/job_board(?:/js)?\?for=)([A-Za-z0-9_-]+)"),
    ("greenhouse", r"(?:job-)?boards(\.eu)?\.greenhouse\.io/([A-Za-z0-9_-]+)"),
    ("lever", r"jobs(\.eu)?\.lever\.co/([A-Za-z0-9_-]+)"),
    ("ashby", r"(?:jobs\.ashbyhq\.com|api\.ashbyhq\.com/posting-api/job-board)/([A-Za-z0-9_.-]+)"),
    ("workday", r"([a-z0-9-]+)\.(wd\d+)\.myworkdayjobs\.com/(?:[a-z]{2}-[A-Z]{2}/)?([A-Za-z0-9_-]+)"),
    ("smartrecruiters", r"(?:careers|jobs)\.smartrecruiters\.com/([A-Za-z0-9_-]+)|api\.smartrecruiters\.com/v1/companies/([A-Za-z0-9_-]+)"),
    ("workable", r"apply\.workable\.com/(?:api/v\d/(?:widget/)?accounts/)?([A-Za-z0-9_-]+)"),
    ("recruitee", r"([a-z0-9-]+)\.recruitee\.com"),
    ("bamboohr", r"([a-z0-9-]+)\.bamboohr\.com"),
    ("personio", r"([a-z0-9-]+)\.jobs\.personio\.(?:de|com)"),
    ("pinpoint", r"([a-z0-9-]+)\.pinpointhq\.com"),
    ("teamtailor", r"([a-z0-9-]+)\.teamtailor\.com"),
]


def _match(text, where):
    for ats, pat in _PATTERNS:
        for m in re.finditer(pat, text, re.I):
            g = [x for x in m.groups()]
            if ats == "greenhouse":
                ident = g[1] and (("eu:" if g[0] else "") + g[1])
                slug = g[1]
            elif ats == "lever":
                ident, slug = g[1] and (("eu:" if g[0] else "") + g[1]), g[1]
            elif ats == "workday":
                ident, slug = f"{g[0]}.{g[1]}.myworkdayjobs.com|{g[0]}|{g[2]}", g[2]
            else:
                slug = next((x for x in g if x), None)
                ident = slug
            if slug and slug.lower() not in _JUNK and not slug.lower().startswith("wday"):
                return {"ats": ats, "ident": ident, "how": where}
    return None


def _host_markers(url, html):
    """Teamtailor and Pinpoint often run on the company's own domain; their feeds live on that domain."""
    host = urlparse(url).hostname or ""
    if re.search(r"teamtailor(?:-cdn)?\.com|data-teamtailor|teamtailor", html, re.I) and "teamtailor" not in host:
        return {"ats": "teamtailor", "ident": host, "how": "page (Teamtailor site)"}
    if re.search(r"pinpointhq\.com", html, re.I) and "pinpointhq" not in host:
        return {"ats": "pinpoint", "ident": host, "how": "page (Pinpoint site)"}
    return None


def _fetch_page(url):
    req = urllib.request.Request(url, headers=_BROWSER)
    with urllib.request.urlopen(req, timeout=20) as r:
        return r.geturl(), r.read(2_000_000).decode("utf-8", "replace")


def _slug_candidates(url, title):
    host = (urlparse(url).hostname or "").lower()
    parts = [p for p in host.split(".") if p not in ("www", "careers", "jobs", "career", "job", "apply", "en", "us")]
    base = parts[-2] if len(parts) >= 2 else (parts[0] if parts else "")
    cands = [base]
    words = re.findall(r"[a-z0-9]+", (title or "").lower())
    words = [w for w in words if w not in ("careers", "career", "jobs", "job", "at", "the", "and", "open", "positions",
                                           "openings", "opportunities", "opportunity", "vacancies", "hiring", "join", "us", "work", "with", "official", "site", "inc",
                                           "ltd", "llc", "home", "page", "current", "search", "results")]
    if words:
        cands.append("".join(words[:2]))
    out = []
    for c in cands + [c + "careers" for c in cands[:1]]:
        if c and len(c) >= 3 and c not in out:
            out.append(c)
    return out[:3], set(w for w in re.findall(r"[a-z]{4,}", (title or "").lower() + " " + base))


# Sites that host many companies: the domain says nothing about which company's board to look for.
SHARED_HOSTS = ("linkedin.com", "paycomonline.net", "workwithindies.com", "hrmos.co", "mokahr.com", "smartrecruiters.com",
                "workable.com", "haileyhr.app", "hiringthing.com", "simployer.com", "recruitee.com", "bamboohr.com",
                "indeed.com", "glassdoor.com", "wellfound.com", "greenhouse.io", "lever.co", "ashbyhq.com",
                "myworkdayjobs.com", "icims.com", "jobvite.com", "teamtailor.com", "pinpointhq.com", "personio.de")


def is_shared_host(url):
    host = (urlparse(url).hostname or "").lower()
    return any(host == h or host.endswith("." + h) for h in SHARED_HOSTS)


def _guess(url, title):
    if is_shared_host(url):
        return None
    cands, words = _slug_candidates(url, title)
    for slug in cands:
        try:  # Greenhouse: require the board's company name to share a word with the bookmark/domain
            d = _get(f"https://boards-api.greenhouse.io/v1/boards/{slug}", tries=1)
            name = (d.get("name") or "").lower()
            if words & set(re.findall(r"[a-z]{4,}", name)) or slug in name.replace(" ", ""):
                jobs = _get(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs", tries=1).get("jobs", [])
                if jobs:
                    return {"ats": "greenhouse", "ident": slug, "how": f"guessed from domain ({d.get('name')})"}
        except Exception:
            pass
    base = cands[0] if cands else None  # Lever/Ashby give no company name: only trust the domain-derived slug
    if base:
        try:
            if _get(f"https://api.lever.co/v0/postings/{base}?mode=json&limit=1", tries=1):
                return {"ats": "lever", "ident": base, "how": "guessed from domain"}
        except Exception:
            pass
        try:
            if _get(f"https://api.ashbyhq.com/posting-api/job-board/{base}", tries=1).get("jobs"):
                return {"ats": "ashby", "ident": base, "how": "guessed from domain"}
        except Exception:
            pass
    return None


def detect(url, title=""):
    found = _match(url, "link")
    if found:
        return found
    try:
        final, html = _fetch_page(url)
    except Exception as e:
        html, final = "", url
        page_err = f"page didn't load ({getattr(e, 'code', '') or type(e).__name__})"
    else:
        page_err = None
        found = _match(final, "link") or _match(html, "page") or _host_markers(final, html)
        if found:
            return found
    found = _guess(url, title)
    if found:
        return found
    return {"ats": None, "ident": None, "how": page_err or "no readable job feed found"}
