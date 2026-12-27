"""Search providers. Each returns a list of {url, title, snippet, date}."""
import time

import requests


class SearchError(Exception):
    pass


def _norm_quotes(s):
    return s.replace("“", '"').replace("”", '"').replace("‘", "'").replace("’", "'")


def _or_group(items, prefix="", quote=True):
    parts = [f'{prefix}"{i}"' if quote and not prefix else f"{prefix}{i}" for i in items]
    return "(" + " OR ".join(parts) + ")" if parts else ""


def build_query(s):
    if s.get("query", "").strip():
        return _norm_quotes(s["query"].strip())
    pieces = [
        _or_group(s.get("sites", []), prefix="site:"),
        _or_group(s.get("role_terms", [])),
        _or_group(s.get("workplace_terms", [])),
        s.get("extra_terms", ""),
    ]
    return _norm_quotes(" ".join(p for p in pieces if p))


def search_serper(query, s, info=None):
    """Fetch up to max_pages pages of 10. If the last allowed page is still full, Google probably has more:
    info["truncated"] is set so the caller can warn."""
    out = []
    max_pages = int(s.get("max_pages", 3))
    for page in range(1, max_pages + 1):
        r = requests.post(
            "https://google.serper.dev/search",
            headers={"X-API-KEY": s["api_key"], "Content-Type": "application/json"},
            json={"q": query, "tbs": f"qdr:{s.get('time_window', 'd')}", "page": page, "gl": "us", "hl": "en"},
            timeout=30,
        )
        if r.status_code != 200:
            raise SearchError(f"serper.dev HTTP {r.status_code}: {r.text[:200]}")
        organic = r.json().get("organic", [])
        if info is not None:
            info["pages"] = page  # each page is one Serper query
        out += [{"url": o.get("link"), "title": o.get("title", ""), "snippet": o.get("snippet", ""),
                 "date": o.get("date", ""), "displayedLink": o.get("displayedLink", "")}
                for o in organic if o.get("link")]
        if len(organic) < 10:
            break
        if page == max_pages and info is not None:
            info["truncated"] = True
    return out


def run(cfg):
    s = cfg["search"]
    if not s.get("api_key"):
        raise SearchError("No search API key set. Add api_key under [search] in config.toml.")
    query = build_query(s)
    info = {}
    hits = search_serper(query, s, info)
    return query, hits, bool(info.get("truncated"))


def balance(cfg):
    """Remaining Serper queries, or None. Asking is free."""
    key = cfg["search"].get("api_key")
    if not key:
        return None
    try:
        r = requests.get("https://google.serper.dev/account", headers={"X-API-KEY": key}, timeout=15)
        return int(r.json()["balance"]) if r.status_code == 200 else None
    except (requests.RequestException, ValueError, KeyError, TypeError):
        return None


def usage_estimate(history, now=None):
    """From [[time, balance], …] readings: queries used per day over the last week, and days until 0 at that rate.
    None when there isn't at least half a day of readings (or the balance went up, e.g. after buying more)."""
    now = now or time.time()
    recent = [h for h in history if now - h[0] <= 7 * 86400]
    if len(recent) < 2:
        return None
    (t0, b0), (t1, b1) = recent[0], recent[-1]
    span = (t1 - t0) / 86400
    if span < 0.5 or b1 > b0:
        return None
    per_day = (b0 - b1) / span
    return {"per_day": round(per_day), "days_left": round(b1 / per_day) if per_day > 0 else None}
