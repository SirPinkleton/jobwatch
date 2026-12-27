"""Decide whether a job is worth showing: title, posting age, region and remote/hybrid rules."""
import re
from datetime import date, datetime, timezone

# Explicit names are checked first; an explicit match wins over a state/province abbreviation,
# so "Bengaluru, KA, IN" is India rather than Indiana.
_NAMES = {
    "US": ["united states", "usa", "u.s.", "america", "north america", "americas", "remote - us", "remote us",
           "us remote", "us-remote", "remote (us)", "nationwide",
           "alabama", "alaska", "arizona", "arkansas", "california", "colorado", "connecticut", "delaware",
           "florida", "hawaii", "idaho", "illinois", "indiana", "iowa", "kansas", "kentucky",
           "louisiana", "maine", "maryland", "massachusetts", "michigan", "minnesota", "mississippi", "missouri",
           "montana", "nebraska", "nevada", "new hampshire", "new jersey", "new mexico", "new york",
           "north carolina", "north dakota", "ohio", "oklahoma", "oregon", "pennsylvania", "rhode island",
           "south carolina", "south dakota", "tennessee", "texas", "utah", "vermont", "virginia", "washington",
           "wisconsin", "wyoming", "san francisco", "seattle", "austin", "boston", "chicago", "denver", "atlanta",
           "los angeles", "san diego", "san jose", "portland", "phoenix", "dallas", "houston", "miami",
           "nyc", "salt lake", "raleigh", "pittsburgh", "minneapolis", "detroit", "philadelphia"],
    "CA": ["canada", "ontario", "british columbia", "quebec", "québec", "alberta", "manitoba", "saskatchewan",
           "nova scotia", "new brunswick", "newfoundland", "toronto", "vancouver", "montreal", "montréal",
           "ottawa", "calgary", "edmonton", "waterloo", "winnipeg", "halifax"],
    "EU": ["europe", "emea", "united kingdom", "uk", "england", "scotland", "wales", "ireland", "germany",
           "france", "spain", "portugal", "italy", "netherlands", "belgium", "luxembourg", "switzerland",
           "austria", "poland", "czech", "czechia", "slovakia", "hungary", "romania", "bulgaria", "greece",
           "croatia", "serbia", "slovenia", "estonia", "latvia", "lithuania", "finland", "sweden", "norway",
           "denmark", "iceland", "ukraine", "london", "manchester", "edinburgh", "dublin", "berlin", "munich",
           "hamburg", "frankfurt", "paris", "madrid", "barcelona", "lisbon", "porto", "amsterdam", "rotterdam",
           "brussels", "zurich", "zürich", "geneva", "vienna", "warsaw", "krakow", "kraków", "wroclaw", "prague",
           "budapest", "bucharest", "sofia", "athens", "stockholm", "oslo", "copenhagen", "helsinki", "tallinn",
           "riga", "vilnius", "milan", "rome", "belgrade", "kyiv", "cork", "belfast"],
    "OTHER": ["india", "bangalore", "bengaluru", "hyderabad", "pune", "chennai", "noida", "gurgaon", "gurugram",
              "mumbai", "delhi", "kolkata", "ahmedabad", "kochi", "trivandrum", "coimbatore", "jaipur",
              "apac", "asia", "singapore", "philippines", "manila", "japan", "tokyo", "china", "shanghai",
              "beijing", "shenzhen", "hong kong", "taiwan", "taipei", "korea", "seoul", "vietnam", "ho chi minh",
              "hanoi", "thailand", "bangkok", "malaysia", "kuala lumpur", "indonesia", "jakarta", "pakistan",
              "karachi", "lahore", "bangladesh", "dhaka", "sri lanka", "colombo", "australia", "sydney",
              "melbourne", "brisbane", "new zealand", "auckland", "brazil", "são paulo", "sao paulo", "mexico",
              "méxico", "guadalajara", "argentina", "buenos aires", "colombia", "bogota", "bogotá", "medellin",
              "chile", "santiago", "peru", "lima", "costa rica", "uruguay", "latam", "latin america", "israel",
              "tel aviv", "uae", "dubai", "abu dhabi", "saudi", "riyadh", "qatar", "egypt", "cairo", "turkey",
              "istanbul", "south africa", "cape town", "johannesburg", "nigeria", "lagos", "kenya", "nairobi"],
}
_NAME_RES = {r: re.compile(r"(?<![a-z])(" + "|".join(re.escape(n) for n in ns) + r")(?![a-z])") for r, ns in _NAMES.items()}

_US_ABBR = ("AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY "
            "NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY DC US").split()
_CA_ABBR = "ON BC QC AB MB SK NS NB NL PE YT NT NU".split()
_ABBR_RE = re.compile(r"(?:^|[,\s\-(])(" + "|".join(_US_ABBR + _CA_ABBR) + r")(?=$|[,\s\-)])")

_ISO = {"US": "US", "CA": "CA", "GB": "EU", "IE": "EU", "DE": "EU", "FR": "EU", "ES": "EU", "PT": "EU", "IT": "EU",
        "NL": "EU", "BE": "EU", "LU": "EU", "CH": "EU", "AT": "EU", "PL": "EU", "CZ": "EU", "SK": "EU", "HU": "EU",
        "RO": "EU", "BG": "EU", "GR": "EU", "HR": "EU", "RS": "EU", "SI": "EU", "EE": "EU", "LV": "EU", "LT": "EU",
        "FI": "EU", "SE": "EU", "NO": "EU", "DK": "EU", "IS": "EU", "UA": "EU"}


def regions_of(text):
    """Set of region codes ("US", "CA", "EU", "OTHER") mentioned in a location string."""
    if not text:
        return set()
    t = text.strip()
    if re.fullmatch(r"[A-Z]{2}", t):  # bare ISO country code from a structured field
        return {_ISO.get(t, "OTHER")}
    low = t.lower()
    found = {r for r, rx in _NAME_RES.items() if rx.search(low)}
    # "Washington" / "Georgia" / "Portland" style ambiguities are US-leaning; an explicit foreign name wins.
    if found:
        if "OTHER" in found and "US" in found and not re.search(r"united states|usa|\bus\b", low):
            found.discard("US")
        return found
    for m in _ABBR_RE.findall(t):
        found.add("CA" if m in _CA_ABBR else "US")
    return found


def _words_re(words):
    return re.compile(r"(?<![a-z])(" + "|".join(re.escape(w.lower()) for w in words) + r")(?![a-z])") if words else None


def _age_ok(posted, max_hours):
    if not posted or not max_hours:
        return True, None
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", posted):  # date only (Workday): allow today/yesterday for 24h
            days = (date.today() - date.fromisoformat(posted)).days
            return days <= max(1, -(-max_hours // 24)), posted
        dt = datetime.fromisoformat(posted.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        hours = (datetime.now(timezone.utc) - dt).total_seconds() / 3600
        return hours <= max_hours, dt.date().isoformat()
    except ValueError:
        return True, None


def title_reason(title, cfg):
    """None if the title passes the keyword rules, else the reason it doesn't."""
    f = cfg["filter"]
    tl = (title or "").lower()
    inc, exc = _words_re(f.get("title_keywords", [])), _words_re(f.get("title_exclude", []))
    if inc and not inc.search(tl):
        return "Title doesn't match role keywords"
    if exc and exc.search(tl):
        return f"Title excluded ({exc.search(tl)[0]})"
    return None


# Phrases in a description that say the *job* is remote. Not the bare word "remotely", which also describes
# software ("remotely deployed systems").
_REMOTE_HINT = re.compile(r"\b(fully remote|remote[- ]first|100% remote|work from home|work remotely|working remotely"
                          r"|remote position|remote role|remote opportunity|remote within)\b")


# A description that plainly rules out remote work beats a "remote" location label.
_ONSITE_ONLY = re.compile(r"\b(no remote (option|work|opportunit)|remote work is not (available|an option)"
                          r"|(fully|100%|completely|entirely) on[- ]?site|on[- ]?site only"
                          r"|not (a |eligible for )?remote (position|role|job|work))")


WORKDAY_REFUSING = "Workday is refusing JobWatch's requests for this company"


def evaluate(d, hit, cfg, check_age=True):
    """Return (kept, label). label explains the decision: workplace/location for kept jobs, reason for rejects."""
    f = cfg["filter"]
    title = (d.get("title") or hit.get("title") or "").strip()
    tl = title.lower()

    if d.get("gone"):
        return False, "Posting no longer available"
    reason = title_reason(title, cfg)
    if reason:
        return False, reason

    text = " ".join(x for x in (title, d.get("text")) if x)
    reject = [w for w, rx in _kws(f.get("reject_keywords", [])) if rx.search(text)]
    if reject:
        return False, f"Defense or clearance work ({reject[0]})"

    if not d.get("ok"):
        if d.get("error") == WORKDAY_REFUSING:  # judged on the search result's title alone, and says so
            return True, "Unverified (Workday is refusing JobWatch): open it to check the date and location"
        if f.get("keep_unverified", False):
            return True, f"Details unavailable — check manually ({d.get('error')})"
        return False, f"Couldn't verify posting date or location ({d.get('error')})"

    if check_age:
        ok, when = _age_ok(d.get("posted"), f.get("max_posting_age_hours", 0))
        if not ok:
            return False, f"Posted {when}, older than {f['max_posting_age_hours']}h"

    allowed = set(f.get("allowed_regions", []))
    locs = d.get("locations") or []
    loc_regs = [(l, regions_of(l)) for l in locs]
    all_regs = set().union(*(r for _, r in loc_regs), *(regions_of(c) for c in d.get("countries", [])))
    wp = d.get("workplace")
    onsite_only = bool(_ONSITE_ONLY.search((d.get("text") or "").lower()))
    if onsite_only:
        wp = "onsite"
    is_remote = not onsite_only and (wp == "remote" or any("remote" in l.lower() for l in locs))
    is_hybrid = wp == "hybrid" or any("hybrid" in l.lower() for l in locs)
    local = _words_re(f.get("hybrid_local_keywords", []))
    local_locs = [l for l in locs if local and local.search(l.lower())
                  and not re.search(r"portland,?\s*(me|maine)\b", l.lower())]
    loc_txt = "; ".join(locs) or "location not stated"

    # 1. A remote location in an allowed region
    for l, regs in loc_regs:
        if is_remote and "remote" in l.lower() and regs & allowed:
            return True, f"Remote — {l}"
    # 2. Job flagged remote, and its locations are in an allowed region
    if is_remote and all_regs & allowed:
        return True, f"Remote — {loc_txt}"
    # 3. Portland-area hybrid (or unspecified / on-site if allowed)
    if local_locs and (is_hybrid or is_remote or wp is None or f.get("allow_onsite_local")):
        kind = "Hybrid" if is_hybrid else "Portland area (workplace not stated)" if wp is None else wp.title()
        return True, f"{kind} — {local_locs[0]}"
    # 4. No usable location at all
    if not all_regs:
        if is_remote and f.get("keep_unknown_location", True):
            return True, f"Remote — location unclear ({loc_txt})"
        if wp is None and f.get("keep_unknown_location", True):
            return True, f"Location unclear ({loc_txt})"
        return False, f"Not remote, location unknown ({loc_txt})"
    # 5. In an allowed region but not remote
    if all_regs & allowed:
        if wp is None and _REMOTE_HINT.search((d.get("text") or "").lower()):
            return True, f"Possibly remote (mentioned in description) — {loc_txt}"
        return False, f"{(wp or 'on-site/unspecified').title()} in {loc_txt} — not remote, not Portland area"
    return False, f"Outside allowed regions — {loc_txt}"


def keyword_re(word):
    """Match a keyword as its own term: case-insensitive, spaces optional ("C Sharp" ~ "CSharp"), and no letter or digit
    touching either end, so "C#" doesn't match "C++" or "ABC#", and "AWS" doesn't match "laws"."""
    body = r"\s*".join(re.escape(part) for part in word.split())
    return re.compile(r"(?<![a-z0-9])" + body + r"(?![a-z0-9])", re.I)


_kw_cache = {}


def _kws(words):
    key = tuple(words)
    if key not in _kw_cache:
        _kw_cache[key] = [(w, keyword_re(w)) for w in words if w.strip()]
    return _kw_cache[key]


def rank(d, hit, cfg):
    """("prefer" | "neutral" | "avoid", [matched words], searched the title/snippet only?).
    Avoid words win over prefer words when both appear."""
    f = cfg["filter"]
    text = " ".join(x for x in ((d or {}).get("title"), (hit or {}).get("title"), (d or {}).get("text"),
                                (hit or {}).get("snippet")) if x)
    avoid = [w for w, rx in _kws(f.get("avoid_keywords", [])) if rx.search(text)]
    prefer = [w for w, rx in _kws(f.get("prefer_keywords", [])) if rx.search(text)]
    tier = "avoid" if avoid else "prefer" if prefer else "neutral"
    return tier, prefer + avoid, not (d or {}).get("text")
