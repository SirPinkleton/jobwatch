"""Background polling loop: search → parse → enrich new keys → filter → store → notify."""
import json
import threading
import time
import traceback
from datetime import datetime, timedelta

import requests

from . import activity, config, discover, enrich, filters, pipeline, search, watch
from .db import now


def _hm(text):
    h, m = (int(x) for x in str(text).split(":"))
    return h * 60 + m


def paused_until(cfg, at=None):
    """None if polling is allowed now, else the local datetime when active hours next begin."""
    sched = cfg["schedule"]
    start, end = sched.get("active_from", ""), sched.get("active_until", "")
    if not start or not end:
        return None
    try:
        s, e = _hm(start), _hm(end)
    except ValueError:
        return None
    at = at or datetime.now().astimezone()
    t = at.hour * 60 + at.minute
    active = (s <= t < e) if s < e else (t >= s or t < e) if s != e else True
    if active:
        return None
    nxt = at.replace(hour=s // 60, minute=s % 60, second=0, microsecond=0)
    return nxt if nxt > at else nxt + timedelta(days=1)


def _slots(cfg):
    out = []
    for t in cfg["schedule"].get("scan_times", ["10:00", "17:00"]):
        try:
            out.append(_hm(t))
        except (ValueError, TypeError):
            pass
    return sorted(set(out))


def last_slot(cfg, at=None):
    """The most recent scheduled scan time at or before `at` (local), or None if no scan times are set."""
    slots = _slots(cfg)
    if not slots:
        return None
    at = at or datetime.now().astimezone()
    for day in (0, 1):
        base = (at - timedelta(days=day)).replace(second=0, microsecond=0)
        for m in reversed(slots):
            t = base.replace(hour=m // 60, minute=m % 60)
            if t <= at:
                return t
    return None


def next_slot(cfg, at=None):
    slots = _slots(cfg)
    if not slots:
        return None
    at = at or datetime.now().astimezone()
    for day in (0, 1):
        base = (at + timedelta(days=day)).replace(second=0, microsecond=0)
        for m in slots:
            t = base.replace(hour=m // 60, minute=m % 60)
            if t > at:
                return t
    return None


SLOT_GRACE = timedelta(hours=2)


def covered(cfg, slot, done_at):
    """Whether a scan started at `done_at` (epoch seconds) counts for the scheduled `slot`: one started up to
    SLOT_GRACE before it does (a manual 4 PM scan covers 5 PM). With slots close together the grace shrinks to half
    the gap, so the previous slot's own scan never counts for this one too."""
    since = slot - SLOT_GRACE
    prev = last_slot(cfg, slot - timedelta(minutes=1))
    if prev is not None:
        since = max(since, slot - (slot - prev) / 2)
    return done_at >= since.timestamp()


# Seconds each part of a scan took, used until a scan has been timed (then the last scan's own times are used).
FIRST_GUESS = [["Google search", 5], ["Checking search results", 30], ["Checking bookmarks", 10],
               ["Looking for new companies", 30], ["Reading job boards", 120], ["Reading Workday boards", 900],
               ["Google search of unreadable sites", 60]]


def scan_progress(last, parts, done, total, eta, now):
    """Overall scan progress, 0..1, and where each finished part ended (0..1 each).
    last: [[step, seconds]] from the previous scan, in order. parts: [[step, started]] of this scan so far.
    The current part's time left comes from its own eta, else its done/total rate, else the last scan's time;
    parts still to come count with the last scan's times."""
    start, (step, began) = parts[0][1], parts[-1]
    took = dict(last)
    ran = now - began
    if eta:
        left = eta
    elif total and done:
        left = ran * (total - done) / done
    else:
        left = max(took.get(step, 0) - ran, 0)
    seen = {p[0] for p in parts}
    order = [s for s, _ in last]
    after = order[order.index(step) + 1:] if step in order else order
    left += sum(took[s] for s in after if s not in seen)
    whole = (now - start) + left
    if whole <= 0:
        return 0.0, []
    return (now - start) / whole, [(b - start) / whole for _, b in parts[1:]]


class Notifier:
    """Sends new-job pop-ups during a scan without flooding: the first about a minute after the first new job,
    then at most one every few minutes, and whatever is left at the end."""
    FIRST_DELAY, GAP = 60, 300

    def __init__(self, send, clock=time.time):
        self.send, self.clock = send, clock
        self.pending, self.first_at, self.last_sent = [], None, None

    def add(self, jobs):
        if jobs:
            self.pending += jobs
            self.first_at = self.first_at or self.clock()
        self.tick()

    def tick(self):
        if not self.pending:
            return
        now = self.clock()
        due = (now - self.first_at >= self.FIRST_DELAY) if self.last_sent is None else (now - self.last_sent >= self.GAP)
        if due:
            self.flush()

    def flush(self):
        if self.pending:
            jobs, self.pending = self.pending, []
            self.last_sent = self.clock()
            self.send(jobs)


class Poller:
    def __init__(self, db, on_change=None, on_new=None, search_fn=None):
        self.db = db
        self.on_change = on_change or (lambda: None)   # called after every poll / status change
        self.on_new = on_new or (lambda jobs: None)    # called with newly found kept jobs
        self.search_fn = search_fn or search.run       # injectable for testing
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.stop = threading.Event()
        self.running = False
        self.next_at = None
        self.paused_until = None
        self.manual = False
        self.progress = {}
        self.notifier = None
        self._last_change = 0.0

    def start(self):
        threading.Thread(target=self._loop, daemon=True, name="poller").start()

    def poll_now(self):
        if self.running:  # a scan is already under way (the tray item stays clickable): don't queue a second one
            return
        self.manual = True
        self.wake.set()

    def _loop(self):
        self.manual = False
        if self.db.get_meta("last_scan_at") is None and self.db.get_meta("last_poll"):
            # first start in scan mode: the last poll counts as the last scan
            self.db.set_meta("last_scan_at", datetime.fromisoformat(self.db.get_meta("last_poll")["at"]).timestamp())
        while not self.stop.is_set():
            cfg, _ = config.load()
            if config.schedule_mode(cfg) == config.SCHEDULED:
                wait = self._scan_tick(cfg)
            else:
                wait = self._interval_tick(cfg)
            self.on_change()
            self.wake.wait(wait)
            self.wake.clear()

    def _scan_tick(self, cfg):
        """Scan at the scheduled times. A time missed while asleep or off is caught up once, on wake.
        Waits are kept short and re-checked against the wall clock, which keeps counting while the laptop sleeps."""
        self.paused_until = None
        slot = last_slot(cfg)
        done_at = self.db.get_meta("last_scan_at") or 0
        if self.manual or (slot is not None and not covered(cfg, slot, done_at)):
            late = slot is not None and (datetime.now().astimezone() - slot).total_seconds() > 600
            self.scan_why = "by you" if self.manual else f"{'catch-up for' if late else 'scheduled'} {slot:%H:%M}"
            self.manual = False
            started = time.time()
            self.poll_once()
            if (self.db.get_meta("last_poll") or {}).get("offline"):
                # e.g. just woke and the network isn't up yet: try this scan again in 5 minutes, don't skip it
                self.next_at = time.time() + 300
                self.db.set_meta("next_poll", self.next_at)
                return 300.0
            self.db.set_meta("last_scan_at", started)
            done_at = started
        nxt = next_slot(cfg)
        if nxt is not None and covered(cfg, nxt, done_at):  # e.g. a 4 PM scan already counts for 5 PM
            nxt = next_slot(cfg, nxt)
        self.next_at = nxt.timestamp() if nxt else None
        self.db.set_meta("next_poll", self.next_at)
        return 60.0 if nxt is None else min(60.0, max(1.0, nxt.timestamp() - time.time()))

    def _interval_tick(self, cfg):
        interval = max(1.0, float(cfg["schedule"].get("interval_minutes", 15))) * 60
        resume = paused_until(cfg)
        if resume is None or self.manual:  # "Poll now" works even during quiet hours
            self.paused_until = None
            self.scan_why = "by you" if self.manual else f"every {interval / 60:g} min"
            self.poll_once()
            wait = interval
        else:
            self.paused_until = resume.timestamp()
            wait = min(max(60.0, resume.timestamp() - time.time()), 3600.0)
        self.manual = False
        self.next_at = time.time() + wait if resume is None else resume.timestamp()
        self.db.set_meta("next_poll", self.next_at)
        return wait

    def set_progress(self, step, done=0, total=0, eta=None):
        t = time.time()
        parts = self.progress.get("parts") or []
        if not parts or parts[-1][0] != step:
            parts = parts + [[step, t]]
        last = self.db.get_meta("scan_parts") or FIRST_GUESS
        frac, marks = scan_progress(last, parts, done, total, eta, t)
        frac = max(frac, self.progress.get("overall") or 0.0)  # never moves backwards within a scan
        self.progress = {"step": step, "done": done, "total": total, "eta": eta, "since": self.progress.get("since") or t,
                         "parts": parts, "overall": min(frac, 0.99), "marks": marks}
        ran = t - self.progress["since"]
        self.progress["left"] = ran * (1 - frac) / frac if frac > 0.05 and ran > 30 else None  # whole scan, seconds
        if self.notifier:
            self.notifier.tick()
        if time.time() - self._last_change > 2:  # keep the tray status fresh without redrawing on every board
            self._last_change = time.time()
            self.on_change()

    def read_now(self, url):
        """Read one watched source straight away (after pasting a link)."""
        def work():
            with self.lock:
                cfg, _ = config.load()
                st = {"failed": 0, "boards_read": 0, "error": None}
                try:
                    new = watch.read_sources(cfg, self.db, [s for s in self.db.sources() if s["url"] == url], st)
                except Exception:
                    traceback.print_exc()
                    new = []
            if new:
                self.on_new(new)
            self.on_change()
        self.on_change()
        threading.Thread(target=work, daemon=True, name="read-now").start()

    def poll_once(self):
        with self.lock:
            self._poll()

    def _poll(self):
        self.running = True
        self.on_change()
        cfg, cfg_err = config.load()
        status = {"at": now(), "error": cfg_err, "query": None, "results": 0, "new": 0, "watch": None}
        new_jobs = []
        began = time.time()
        activity.log("scan", f"started ({getattr(self, 'scan_why', None) or 'by you'})")
        self.scan_why = None
        self.progress = {"since": time.time()}
        self.notifier = Notifier(self.on_new)

        def found(jobs):  # new jobs reach the list as they're stored; pop-ups are batched
            self.notifier.add(jobs)
            self.on_change()
        try:
            self._refilter_if_config_changed(cfg)
            enrich.clear_cache()
            try:
                self.set_progress("Google search", 0, 1)
                res = self.search_fn(cfg)
                query, hits = res[0], res[1]
                status["query"], status["results"] = query, len(hits)
                activity.log("search", f"Google search: {len(hits)} results")
                status["truncated"] = bool(res[2]) if len(res) > 2 else False
                status["max_pages"] = int(cfg["search"].get("max_pages", 3))
                keys, new = pipeline.handle_hits(self.db, hits, cfg, progress=self.set_progress)
                self.db.mark_current("search", keys, also=self.db.recent_unverified())
                new_jobs += new
                found(new)
                if cfg.get("watch", {}).get("discover", True):
                    discover.add_candidates(self.db, hits)
            except search.SearchError as e:
                status["error"] = str(e)
                activity.log("search", f"Google search failed: {e}")
            except requests.RequestException as e:  # offline, e.g. just woken from sleep
                activity.log("search", f"Google search failed: offline ({type(e).__name__})")
                status["offline"] = True
                status["error"] = f"Couldn't reach Serper ({type(e).__name__}). It will try again in a few minutes."
            if cfg.get("watch", {}).get("enabled", True):
                try:
                    status["watch"], new = watch.run(cfg, self.db, progress=self.set_progress, on_new=found)
                    new_jobs += new
                except Exception as e:
                    traceback.print_exc()
                    status["watch"] = {"error": f"{type(e).__name__}: {e}"}
        except Exception as e:
            traceback.print_exc()
            status["error"] = f"{type(e).__name__}: {e}"
        finally:
            if time.time() - (self.db.get_meta("serper_balance") or {}).get("t", 0) > 3600:
                b = search.balance(cfg)
                if b is not None:
                    self.db.set_meta("serper_balance", {"t": time.time(), "balance": b})
                    hist = [h for h in (self.db.get_meta("serper_history") or []) if time.time() - h[0] < 30 * 86400]
                    self.db.set_meta("serper_history", hist + [[time.time(), b]])
            status["new"] = len(new_jobs)
            self.db.set_meta("last_poll", status)
            err = status.get("error") or (status.get("watch") or {}).get("error")
            activity.log("scan", f"done in {(time.time() - began) / 60:.0f} min: {len(new_jobs)} new on Jobs"
                                 + (f" (error: {err})" if err else ""))
            parts = self.progress.get("parts") or []
            if parts and not status.get("offline"):  # this scan's timings weight the next scan's progress bar
                ends = [b for _, b in parts[1:]] + [time.time()]
                self.db.set_meta("scan_parts", [[s, round(e - b)] for (s, b), e in zip(parts, ends)])
            self.running = False
            self.notifier.flush()
            self.notifier = None
            self.progress = {}
            self.on_change()

    def _refilter_if_config_changed(self, cfg):
        fp = config.filter_fingerprint(cfg)
        if self.db.get_meta("filter_fp") == fp:
            return
        checked = changed = 0
        for r in self.db.all_with_details():
            if (r["label"] or "").startswith("Posted "):  # was too old when found; keep it out
                continue
            checked += 1
            d, hit = json.loads(r["details"] or "{}"), json.loads(r["hit"] or "{}")
            # Board rows rejected on title were never age-checked: without this, changing keywords would
            # flood the list with everything already open when the board was first read.
            never_aged = not r["kept"] and not (r["origin"] or "").startswith("Google")
            kept, label = filters.evaluate(d, hit, cfg, check_age=never_aged)
            if (bool(kept), label) != (bool(r["kept"]), r["label"]):
                changed += 1
                where = lambda k: "Jobs" if k else "Filtered out"
                activity.log("re-check", f"{activity.job(r['title'], r['company'])}: {where(r['kept'])} → "
                                         f"{where(kept)}: {label}")
            self.db.set_decision(r["key"], kept, label)
        activity.log("re-check", f"settings changed: re-checked {checked} jobs, {changed} changed")
        self.db.set_meta("filter_fp", fp)
