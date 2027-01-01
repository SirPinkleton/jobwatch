"""Plain-English activity log (~/.local/share/jobwatch/activity.log): what JobWatch read, found, kept and dropped.

Each line is "<local time>  [tag] message"; the tags are listed in the README. Nothing is written until setup() runs,
so tests and --check stay silent."""
import logging

from .config import DATA_DIR

_log = logging.getLogger("jobwatch.activity")


def setup(path=None):
    h = logging.FileHandler(path or DATA_DIR / "activity.log", encoding="utf-8")
    h.setFormatter(logging.Formatter("%(asctime)s  %(message)s", "%Y-%m-%d %H:%M:%S"))
    _log.addHandler(h)
    _log.setLevel(logging.INFO)
    _log.propagate = False


def log(tag, msg):
    _log.info("[%s] %s", tag, msg)


def job(title, company=None):
    """How a job is named in the log: "Title (company)"."""
    return f"{title or '(no title)'} ({company})" if company else (title or "(no title)")
