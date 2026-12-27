"""One gate for every Workday request, shared by all JobWatch processes (the app, --check, --sources, tests).

Workday refuses ("429 too many requests") and then blocks a computer, per company, when asked too often. Every Workday
request waits here until both gaps have passed: one between any two Workday requests, and a longer one between two
requests to the same company. The timestamps live in a small file under an exclusive lock, so separate processes share
them.
"""
import fcntl
import json
import time

from .config import DATA_DIR

_STATE = DATA_DIR / "workday_pace.json"
_LOCK = DATA_DIR / "workday_pace.lock"
DEFAULT_GAP = 10.0
DEFAULT_PER_COMPANY = 60.0
_settings = {"gap": DEFAULT_GAP, "per_company": DEFAULT_PER_COMPANY}


def configure(cfg):
    w = cfg.get("watch", {})
    _settings["gap"] = max(1.0, float(w.get("workday_seconds_between_requests", DEFAULT_GAP)))
    _settings["per_company"] = max(_settings["gap"], float(w.get("workday_seconds_per_company", DEFAULT_PER_COMPANY)))


def gap():
    return _settings["gap"]


def _load():
    try:
        st = json.loads(_STATE.read_text())
        return {"last": float(st.get("last", 0)), "company": dict(st.get("company", {}))}
    except (OSError, ValueError, AttributeError):
        return {"last": 0.0, "company": {}}


def ready_at(company, st=None):
    """When a request to this company would be allowed."""
    st = st or _load()
    return max(st["last"] + _settings["gap"], st["company"].get(company.lower(), 0) + _settings["per_company"])


def wait(company):
    """Block until a request to `company` is allowed, then record it as made."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    company = company.lower()
    while True:
        with open(_LOCK, "a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            st = _load()
            now = time.time()
            at = ready_at(company, st)
            if at <= now:
                st["last"] = now
                st["company"][company] = now
                # forget companies not asked for a day, so the file stays small
                st["company"] = {k: v for k, v in st["company"].items() if now - v < 86400}
                tmp = _STATE.with_suffix(".tmp")
                tmp.write_text(json.dumps(st))
                tmp.replace(_STATE)
                return
        time.sleep(min(max(at - now, 0.05), 5.0))
