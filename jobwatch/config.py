"""Configuration: defaults live in DEFAULT_TOML, user overrides in ~/.config/jobwatch/config.toml."""
import hashlib
import os
import tomllib
from pathlib import Path

CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "jobwatch"
DATA_DIR = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share")) / "jobwatch"
CONFIG_PATH = CONFIG_DIR / "config.toml"

DEFAULT_TOML = '''\
# JobWatch configuration.
# Edits are picked up at the next poll -- no restart needed (except [ui] port).

[schedule]
mode = "scheduled-scans"         # "scheduled-scans": scan at scan_times each day; "interval": every interval_minutes
scan_times = ["10:00", "17:00"]  # local times; a scan missed while asleep or off runs once on wake
interval_minutes = 15            # how often to search in "interval" mode
active_from = "10:00"            # only poll between these local times (24h clock);
active_until = "22:00"           # set both to "" to poll around the clock. "Poll now" always works.

[search]
api_key = ""                     # serper.dev API key (Google results); or set JOBWATCH_API_KEY
time_window = "d"                # Google time filter: "h" past hour, "d" past 24h, "w" past week
                                 # (a number may follow, e.g. "h6" = past 6 hours, "d3" = past 3 days)
max_pages = 5                    # 10 results per page; stops early when a page comes back short
sites = ["myworkdayjobs.com", "greenhouse.io", "lever.co", "ashbyhq.com"]
role_terms = ["SDET", "Software Developer"]
workplace_terms = ["remote", "hybrid"]
extra_terms = ""                 # appended to the query as-is, e.g. "-intern"
query = ""                       # if non-empty, used verbatim instead of building from the lists above

[filter]
# The job title must contain one of these (case-insensitive). Use [] to disable the title check.
title_keywords = ["SDET", "Software Developer", "Software Engineer", "Software Development Engineer",
                  "SDE", "Developer in Test",
                  "Engineer in Test", "Test Automation", "Automation Engineer", "QA Engineer",
                  "Quality Engineer", "Test Engineer"]
title_exclude = ["Intern", "Internship", "Co-op"]
allowed_regions = ["US", "CA", "EU"]   # "EU" = Europe incl. UK; remove it for North America only
keep_unknown_location = true     # keep remote jobs whose location can't be determined
keep_unverified = false          # show results whose job details couldn't be fetched (no date/location check)
# Hybrid (or unspecified) jobs are kept only if a location contains one of these:
hybrid_local_keywords = ["Portland, OR", "Portland, Oregon", "Portland OR"]
allow_onsite_local = true       # also keep fully on-site jobs in the Portland area
# Ordering and colour of the Jobs and Filtered out lists (case-insensitive, searched in the title and description):
prefer_keywords = ["C#", "C Sharp"]   # shown first, tinted green
avoid_keywords = ["SaaS", "AWS"]      # shown last, tinted orange (wins when both kinds appear)
# Jobs whose title or description contains one of these are filtered out (defense and clearance work):
reject_keywords = ["security clearance", "secret clearance", "top secret", "TS/SCI", "Department of Defense", "DoD",
                   "warfighter", "defense industry", "defense contractor", "national security"]
max_posting_age_hours = 48       # drop listings whose own posting date is older than this; 0 = off
                                 # (48 rather than 24: Google often indexes a posting a day after it goes up)

[watch]
# Careers pages bookmarked in Firefox are watched directly. Folder paths start at any folder name
# (e.g. inside the bookmarks toolbar) and use "/" between levels. Bookmark edits are picked up automatically.
enabled = true
bookmark_folders = ["important/JOB/big-game-companies", "important/JOB/portland-game-companies"]
firefox_profile = ""             # profile folder; "" = auto-detect
extra_urls = []                  # careers pages to watch besides the bookmarks
google_fallback = true           # Google-search sites whose job feed can't be read directly…
google_fallback_every_hours = 6  # …at most this often (inside active hours: about twice a day, ~20 queries each)
google_fallback_max_pages = 3    # per fallback query; a further page is fetched only when the previous one was full
discover = true                  # watch every company board that shows up in search results
discovery_max_queries_per_day = 14  # once-a-day wider Google searches (past month) for new companies; 0 = none
discovered_read_minutes = 60     # how often to read discovered boards (free); quiet boards are read daily
blocked_boards = ["lever:jobgether"]  # boards never to watch, as system:name (more can be blocked on the page)
workday_seconds_between_requests = 10  # Workday blocks computers that ask too fast: at most one request this often…
workday_seconds_per_company = 60       # …and to the same company at most this often
workday_deep_requests_per_scan = 3     # extra requests per big Workday board per scan, reaching past its newest 40 jobs
rate_limit_max_rest_hours = 168        # a site that keeps refusing is retried after 1, 2, 4 … hours, up to this (7 days)

[ui]
port = 8765
browser = "firefox"
desktop_notifications = true     # pop-up notification in addition to the tray red dot
'''


def _merge(base, over):
    out = dict(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def ensure_files():
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if not CONFIG_PATH.exists():
        CONFIG_PATH.write_text(DEFAULT_TOML)


def load():
    """Return (config dict, error string or None). Falls back to defaults on a broken file."""
    cfg = tomllib.loads(DEFAULT_TOML)
    err = None
    try:
        cfg = _merge(cfg, tomllib.loads(CONFIG_PATH.read_text()))
    except FileNotFoundError:
        pass
    except tomllib.TOMLDecodeError as e:
        err = f"config.toml has an error ({e}); using defaults"
    key = os.environ.get("JOBWATCH_API_KEY")
    if key and not cfg["search"].get("api_key"):
        cfg["search"]["api_key"] = key
    return cfg, err


def filter_fingerprint(cfg):
    return hashlib.sha1(repr(sorted(cfg["filter"].items())).encode()).hexdigest()


def set_mode(mode):
    """Change [schedule] mode in the user's config.toml, editing only that line (comments and other settings stay)."""
    import re
    text = CONFIG_PATH.read_text()
    m = re.search(r"(?ms)^\[schedule\]\s*$(.*?)(?=^\[|\Z)", text)
    if not m:
        raise ValueError("no [schedule] section in config.toml")
    section = m.group(1)
    line = f'mode = "{mode}"'
    if re.search(r'(?m)^mode\s*=.*$', section):
        new_section = re.sub(r'(?m)^mode\s*=\s*"[^"]*"', line, section, count=1)
    else:
        new_section = "\n" + line + section
    CONFIG_PATH.write_text(text[:m.start(1)] + new_section + text[m.end(1):])


SCHEDULED = "scheduled-scans"


def schedule_mode(cfg):
    """ "scheduled-scans" or "interval". The earlier name "scans" still means scheduled scans."""
    m = str(cfg["schedule"].get("mode", SCHEDULED)).strip().lower()
    return "interval" if m == "interval" else SCHEDULED
