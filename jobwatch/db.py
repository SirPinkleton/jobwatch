"""SQLite store. One row per job key; status (active/applied/dismissed) is permanent.

Which jobs are "current" is tracked per source in job_sources: "search" (the Google search), "fallback"
(the twice-daily Google search of unreadable watched sites) and "watch:<bookmark url>" (a watched board).
Each source replaces only its own rows, so a job stays listed while any source still has it.
"""
import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone

from . import activity
from .config import DATA_DIR

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    key TEXT PRIMARY KEY,
    url TEXT NOT NULL,
    title TEXT,
    company TEXT,
    location TEXT,
    label TEXT,
    posted TEXT,
    details TEXT,          -- JSON from enrich.fetch / boards.list_jobs
    hit TEXT,              -- JSON search result (or board listing)
    kept INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'active',
    is_new INTEGER NOT NULL DEFAULT 0,
    clicked INTEGER NOT NULL DEFAULT 0,
    in_latest INTEGER NOT NULL DEFAULT 0,   -- legacy, replaced by job_sources
    first_seen TEXT,
    last_seen TEXT,
    origin TEXT            -- where it was first found, e.g. "Google search" or "Epic Games (Greenhouse)"
);
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS seen_postings (key TEXT PRIMARY KEY);  -- every posting key ever read, for the activity log
CREATE TABLE IF NOT EXISTS job_sources (
    key TEXT NOT NULL,
    source TEXT NOT NULL,
    PRIMARY KEY (key, source)
);
CREATE TABLE IF NOT EXISTS sources (
    url TEXT PRIMARY KEY,
    folder TEXT,
    title TEXT,
    ats TEXT,              -- NULL = no readable feed (covered by the Google fallback)
    ident TEXT,
    how TEXT,              -- how the feed was found, or why not
    detected_at TEXT,
    last_read TEXT,
    jobs_open INTEGER,
    jobs_matching INTEGER,
    error TEXT,
    fail_count INTEGER NOT NULL DEFAULT 0,
    skip_until TEXT,
    baseline_done INTEGER NOT NULL DEFAULT 0,
    kind TEXT NOT NULL DEFAULT 'bookmark',   -- bookmark | discovered | pasted
    last_match TEXT        -- last read that had a title match posted within 30 days
);
"""


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


_CURRENT = "EXISTS (SELECT 1 FROM job_sources s WHERE s.key = jobs.key)"


class DB:
    def __init__(self, path=None):
        self.path = path or DATA_DIR / "jobs.db"
        self.lock = threading.RLock()
        self.conn = sqlite3.connect(self.path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(jobs)")}
        if "origin" not in cols:  # migrate a phase-1 database
            self.conn.execute("ALTER TABLE jobs ADD COLUMN origin TEXT")
            self.conn.execute("UPDATE jobs SET origin='Google search'")
            self.conn.execute("INSERT OR IGNORE INTO job_sources(key, source) SELECT key, 'search' FROM jobs WHERE in_latest=1")
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(sources)")}
        if "kind" not in cols:  # migrate a phase-2 database: everything so far came from bookmarks
            self.conn.execute("ALTER TABLE sources ADD COLUMN kind TEXT NOT NULL DEFAULT 'bookmark'")
            self.conn.execute("ALTER TABLE sources ADD COLUMN last_match TEXT")
        self.conn.commit()

    def q(self, sql, args=()):
        with self.lock:
            cur = self.conn.execute(sql, args)
            self.conn.commit()
            return cur.fetchall()

    # ---- meta ----
    def get_meta(self, k, default=None):
        r = self.q("SELECT v FROM meta WHERE k=?", (k,))
        return json.loads(r[0]["v"]) if r else default

    def set_meta(self, k, v):
        self.q("INSERT INTO meta(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, json.dumps(v)))

    def first_seen(self, keys):
        """The keys never seen before (in order), now recorded as seen."""
        keys = list(dict.fromkeys(keys))
        with self.lock:
            known = set()
            for i in range(0, len(keys), 500):
                chunk = keys[i:i + 500]
                known |= {r[0] for r in self.conn.execute(
                    f"SELECT key FROM seen_postings WHERE key IN ({','.join('?' * len(chunk))})", chunk)}
            new = [k for k in keys if k not in known]
            self.conn.executemany("INSERT OR IGNORE INTO seen_postings(key) VALUES(?)", [(k,) for k in new])
            self.conn.commit()
        return new

    # ---- jobs ----
    def get(self, key):
        r = self.q("SELECT * FROM jobs WHERE key=?", (key,))
        return dict(r[0]) if r else None

    def existing_keys(self, keys):
        keys = list(keys)
        found = set()
        for i in range(0, len(keys), 500):
            chunk = keys[i:i + 500]
            found |= {r["key"] for r in self.q(f"SELECT key FROM jobs WHERE key IN ({','.join('?' * len(chunk))})", chunk)}
        return found

    def insert(self, key, url, d, hit, kept, label, new=None, origin="Google search"):
        """new=None → new if kept; new=False for a silent baseline."""
        t = now()
        is_new = int(kept) if new is None else int(bool(new) and kept)
        self.q("""INSERT OR IGNORE INTO jobs(key,url,title,company,location,label,posted,details,hit,kept,is_new,
                                   in_latest,first_seen,last_seen,origin)
                  VALUES(?,?,?,?,?,?,?,?,?,?,?,0,?,?,?)""",
               (key, url, d.get("title") or hit.get("title"), d.get("company"),
                "; ".join(d.get("locations") or []), label, d.get("posted"), json.dumps(d), json.dumps(hit),
                int(kept), is_new, t, t, origin))

    def update_details(self, key, d, kept, label):
        self.q("""UPDATE jobs SET title=COALESCE(?,title), company=COALESCE(?,company), location=?, posted=?,
                  details=?, kept=?, label=? WHERE key=?""",
               (d.get("title"), d.get("company"), "; ".join(d.get("locations") or []), d.get("posted"),
                json.dumps(d), int(kept), label, key))

    def set_decision(self, key, kept, label):
        self.q("UPDATE jobs SET kept=?, label=? WHERE key=?", (int(kept), label, key))

    def mark_current(self, source, keys, also=(), why=None):
        """Replace the set of jobs that `source` currently returns; `also` are listed too, without counting as seen.
        Jobs this leaves with no source at all drop off their list, and the activity log says why."""
        t = now()
        with self.lock:
            before = {r[0] for r in self.conn.execute("SELECT key FROM job_sources WHERE source=?", (source,))}
            self.conn.execute("DELETE FROM job_sources WHERE source=?", (source,))
            self.conn.executemany("INSERT OR IGNORE INTO job_sources(key, source) VALUES(?,?)",
                                  [(k, source) for k in [*keys, *also]])
            self.conn.executemany("UPDATE jobs SET last_seen=? WHERE key=?", [(t, k) for k in keys])
            # a new job that no source returns any more no longer counts toward the red dot
            self.conn.execute(f"UPDATE jobs SET is_new=0 WHERE is_new=1 AND NOT {_CURRENT}")
            self.conn.commit()
            gone = list(before - set(keys) - set(also))
            rows = [r for i in range(0, len(gone), 500) for r in self.conn.execute(
                f"SELECT title, company, kept, label FROM jobs WHERE key IN ({','.join('?' * len(gone[i:i + 500]))}) "
                f"AND status='active' AND NOT {_CURRENT}", gone[i:i + 500])]
            if rows and not why and source.startswith("watch:"):
                r = self.conn.execute("SELECT title FROM sources WHERE url=?", (source[6:],)).fetchone()
                why = f"{r[0] if r else source[6:]} no longer lists it"
        for r in rows:
            reason = why or ("7-day hold for unverified jobs ended"
                             if source == "search" and (r["label"] or "").startswith("Unverified")
                             else {"search": "no longer in Google results",
                                   "fallback": "no longer in the Google search of unreadable sites"}.get(source, source))
            activity.log("removing job", f"{activity.job(r['title'], r['company'])} from "
                                         f"{'Jobs' if r['kept'] else 'Filtered out'}: {reason}")

    def recent_unverified(self, days=7):
        """Google-found jobs JobWatch couldn't verify (their Workday board refuses it), last shown by Google within
        `days`. Google only searches the past day and no board read covers them, so they'd vanish after one scan."""
        since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
        return [r["key"] for r in self.q("SELECT key FROM jobs WHERE origin='Google search' AND label LIKE 'Unverified%' "
                                         "AND last_seen >= ?", (since,))]

    def drop_source(self, source, why=None):
        self.mark_current(source, [], why=why)

    def set_status(self, key, status):
        self.q("UPDATE jobs SET status=?, is_new=0 WHERE key=?", (status, key))

    def set_clicked(self, key):
        self.q("UPDATE jobs SET clicked=1, is_new=0 WHERE key=?", (key,))

    def new_count(self):
        return self.q(f"SELECT COUNT(*) n FROM jobs WHERE is_new=1 AND kept=1 AND status='active' AND {_CURRENT}")[0]["n"]

    def all_with_details(self):
        return [dict(r) for r in self.q("SELECT key, title, company, details, hit, label, kept, origin FROM jobs")]

    def listing(self, cfg=None):
        cols = "key,url,title,company,location,label,posted,status,is_new,clicked,first_seen,last_seen,origin"
        rows = lambda where, order="first_seen DESC": [dict(r) for r in self.q(
            f"SELECT {cols} FROM jobs WHERE {where} ORDER BY {order}")]

        def ranked(where):
            """C# jobs first, SaaS/AWS jobs last (see filters.rank); within each group NEW first, then newest."""
            out = [dict(r) for r in self.q(f"SELECT {cols}, details, hit FROM jobs WHERE {where} "
                                           f"ORDER BY is_new DESC, first_seen DESC")]
            if cfg is None:
                for r in out:
                    r.pop("details"), r.pop("hit")
                return out
            from . import filters
            for r in out:
                try:
                    d, h = json.loads(r.pop("details") or "{}"), json.loads(r.pop("hit") or "{}")
                except ValueError:
                    d, h = {}, {}
                r["tier"], r["tags"], r["title_only"] = filters.rank(d, h, cfg)
            order = {"prefer": 0, "neutral": 1, "avoid": 2}
            return sorted(out, key=lambda r: order[r["tier"]])  # stable: keeps NEW-then-newest within a group
        # Watched boards list hundreds of unrelated roles; title mismatches from them are only counted
        # on the Watched sites tab, not listed under Filtered out.
        from_search = "EXISTS (SELECT 1 FROM job_sources s WHERE s.key = jobs.key AND s.source IN ('search','fallback'))"
        return {
            "jobs": ranked(f"kept=1 AND status='active' AND {_CURRENT}"),
            "applied": rows("status='applied'", "first_seen DESC"),
            "dismissed": rows("status='dismissed'", "last_seen DESC"),
            # Older postings already open on watched boards (the baseline backlog) aren't listed either.
            "filtered": ranked(f"kept=0 AND status='active' AND {_CURRENT} AND ({from_search} OR "
                               f"(label NOT LIKE 'Title%' AND label NOT LIKE 'Posted%'))"),
        }

    def unverified_keys(self, keys):
        """Stored jobs whose details never loaded (so their verdict isn't final)."""
        out, keys = set(), list(keys)
        for i in range(0, len(keys), 500):
            chunk = keys[i:i + 500]
            for r in self.q(f"SELECT key, details FROM jobs WHERE status='active' "
                            f"AND ((kept=0 AND label LIKE 'Couldn%') OR label LIKE 'Unverified%') "
                            f"AND key IN ({','.join('?' * len(chunk))})", chunk):
                out.add(r["key"])
        return out

    def set_new(self, key, on):
        self.q("UPDATE jobs SET is_new=? WHERE key=?", (int(bool(on)), key))

    # ---- watched sources ----
    def sync_sources(self, entries):
        """entries: [(folder, title, url)]. Adds new bookmarks, removes deleted ones (and their current jobs)."""
        urls = {u for _, _, u in entries}
        with self.lock:
            old = {r["url"] for r in self.conn.execute("SELECT url FROM sources WHERE kind='bookmark'")}
            for folder, title, url in entries:
                self.conn.execute("""INSERT INTO sources(url, folder, title) VALUES(?,?,?)
                                     ON CONFLICT(url) DO UPDATE SET folder=excluded.folder, title=excluded.title,
                                     kind=CASE WHEN sources.kind='pasted' THEN 'pasted' ELSE 'bookmark' END""",
                                  (url, folder, title))
            for url in old - urls:
                self.conn.execute("DELETE FROM sources WHERE url=?", (url,))
                self.conn.execute("DELETE FROM job_sources WHERE source=?", ("watch:" + url,))
            self.conn.commit()

    def sources(self):
        return [dict(r) for r in self.q("SELECT * FROM sources ORDER BY folder, title")]

    def update_source(self, url, **fields):
        if fields:
            sets = ", ".join(f"{k}=?" for k in fields)
            self.q(f"UPDATE sources SET {sets} WHERE url=?", (*fields.values(), url))

    def add_source(self, url, title, ats, ident, kind, how):
        """Watch a board that didn't come from a bookmark. Pasting a board already watched upgrades it."""
        self.q("""INSERT INTO sources(url, folder, title, ats, ident, how, detected_at, kind) VALUES(?,?,?,?,?,?,?,?)
                  ON CONFLICT(url) DO UPDATE SET ats=excluded.ats, ident=excluded.ident, how=excluded.how,
                  kind=CASE WHEN excluded.kind='pasted' AND sources.kind='discovered' THEN 'pasted' ELSE sources.kind END,
                  fail_count=0, skip_until=NULL, error=NULL""",
               (url, kind, title, ats, ident, how, now(), kind))

    def remove_source(self, url, why="board no longer watched"):
        self.q("DELETE FROM sources WHERE url=? AND kind<>'bookmark'", (url,))
        self.mark_current("watch:" + url, [], why=why)
