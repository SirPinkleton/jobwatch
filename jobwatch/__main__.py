"""JobWatch entry point.

  python3 -m jobwatch                     run (tray icon + local page + poller)
  python3 -m jobwatch --install-autostart start at login
  python3 -m jobwatch --remove-autostart
  python3 -m jobwatch --check URL [URL…]  show how the filter judges specific job URLs
  python3 -m jobwatch --sources           list watched careers sites and how each is read
"""
import argparse
import json
import os
import signal
import socket
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from . import config, enrich, filters

APP_DIR = Path(__file__).resolve().parent.parent
AUTOSTART = Path.home() / ".config/autostart/jobwatch.desktop"


def open_browser(cfg, port):
    subprocess.Popen([cfg["ui"].get("browser", "firefox"), "--new-tab", f"http://127.0.0.1:{port}/"],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)


def port_in_use(port):
    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", port)) == 0


def check(urls):
    cfg, _ = config.load()
    for url in urls:
        p = enrich.parse(url)
        if not p:
            print(f"{url}\n  not a job-posting URL this app understands\n")
            continue
        d = enrich.fetch(p)
        kept, label = filters.evaluate(d, {"url": url}, cfg)
        print(f"{url}\n  key: {p['key']}\n  title: {d.get('title')}  company: {d.get('company')}\n"
              f"  locations: {d.get('locations')}  countries: {d.get('countries')}  workplace: {d.get('workplace')}"
              f"  posted: {d.get('posted')}\n  error: {d.get('error')}\n  => {'KEEP' if kept else 'REJECT'}: {label}\n")


def sources_report():
    from . import bookmarks, boards, watch
    from .db import DB, now
    config.ensure_files()
    cfg, _ = config.load()
    db = DB()
    w = cfg["watch"]
    entries = bookmarks.read(w["bookmark_folders"], w.get("firefox_profile", ""))
    entries += [("extra_urls", u, u) for u in w.get("extra_urls", [])]
    db.sync_sources(entries)
    for s, d in watch._detect([x for x in db.sources() if x["kind"] == "bookmark"], workers=8) or []:
        db.update_source(s["url"], ats=d["ats"], ident=d["ident"], how=d["how"], detected_at=now())
    rows = db.sources()
    readable = [r for r in rows if r["ats"]]
    print(f"{len(rows)} watched sites: {len(readable)} read directly, {len(rows) - len(readable)} via Google fallback\n")
    for r in sorted(rows, key=lambda r: (r["ats"] is None, r["ats"] or "", r["title"].lower())):
        how = f"{boards.LABELS.get(r['ats'], r['ats'])}: {r['ident']}" if r["ats"] else "Google fallback"
        extra = f"  open {r['jobs_open']}, matching {r['jobs_matching']}" if r["jobs_open"] is not None else ""
        print(f"  {r['title'][:42]:42} {how[:48]:48} {('(' + r['how'] + ')')[:40]}{extra}")


def install_autostart():
    AUTOSTART.parent.mkdir(parents=True, exist_ok=True)
    AUTOSTART.write_text(f"""[Desktop Entry]
Type=Application
Name=JobWatch
Comment=Polls job boards and shows new listings
Exec=sh -c 'sleep 10; cd "{APP_DIR}" && exec /usr/bin/python3 -u -m jobwatch >> "{config.DATA_DIR / 'jobwatch.log'}" 2>&1'
Icon={config.DATA_DIR / 'icons/jobwatch-idle.png'}
X-GNOME-Autostart-enabled=true
""")
    print(f"Wrote {AUTOSTART}")


def run():
    config.ensure_files()
    cfg, _ = config.load()
    port = int(cfg["ui"].get("port", 8765))
    if port_in_use(port):  # already running: just show the list
        open_browser(cfg, port)
        return

    from . import activity
    activity.setup()
    from .db import DB
    from .poller import Poller
    from . import tray, web

    db = DB()
    t = None

    def status_text():
        lp = db.get_meta("last_poll")
        if poller.running:
            return "Polling…"
        if not lp:
            return "No poll yet"
        when = datetime.fromisoformat(lp["at"]).astimezone().strftime("%H:%M")
        text = f"Last poll {when}: " + (f"error — {lp['error'][:60]}" if lp.get("error") else
                                        f"{len(db.listing()['jobs'])} matching")
        if poller.paused_until:
            text += " · paused until " + datetime.fromtimestamp(poller.paused_until).strftime("%H:%M")
        return text

    def on_change():
        if t:
            t.update(db.new_count(), status_text())

    def on_new(jobs):
        c, _ = config.load()
        if c["ui"].get("desktop_notifications", True):
            tray.notify(jobs, lambda: open_browser(config.load()[0], port))

    poller = Poller(db, on_change=on_change, on_new=on_new, search_fn=_test_search_fn())
    srv = web.make_server(port, db, poller, on_change)
    web.serve_in_background(srv)
    t = tray.Tray(open_list=lambda: open_browser(config.load()[0], port), poll_now=poller.poll_now,
                  quit_app=tray.quit_main_loop)
    on_change()
    poller.start()
    signal.signal(signal.SIGINT, lambda *_: tray.quit_main_loop())
    signal.signal(signal.SIGTERM, lambda *_: tray.quit_main_loop())
    print(f"JobWatch running at http://127.0.0.1:{port}/  (settings: {config.CONFIG_PATH})")
    tray.run_main_loop()
    srv.shutdown()
    # Quit now rather than waiting for board reads still in progress (they hold no unsaved state:
    # each database write is committed as it happens).
    os._exit(0)


def _test_search_fn():
    """JOBWATCH_FAKE_RESULTS=file.json replaces the web search with fixed results (for testing)."""
    path = os.environ.get("JOBWATCH_FAKE_RESULTS")
    if not path:
        return None
    return lambda cfg: ("(fake results from " + path + ")", json.loads(Path(path).read_text()))


def main():
    ap = argparse.ArgumentParser(prog="jobwatch")
    ap.add_argument("--check", nargs="+", metavar="URL")
    ap.add_argument("--sources", action="store_true")
    ap.add_argument("--install-autostart", action="store_true")
    ap.add_argument("--remove-autostart", action="store_true")
    a = ap.parse_args()
    if a.check:
        check(a.check)
    elif a.sources:
        sources_report()
    elif a.install_autostart:
        install_autostart()
    elif a.remove_autostart:
        AUTOSTART.unlink(missing_ok=True)
        print("Removed autostart entry")
    else:
        run()


if __name__ == "__main__":
    sys.exit(main())
