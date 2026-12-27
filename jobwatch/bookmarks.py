"""Read careers-page links from Firefox bookmark folders (e.g. "important/JOB/big-game-companies")."""
import shutil
import sqlite3
from pathlib import Path

from .config import DATA_DIR

_CANDIDATES = ["~/.config/mozilla/firefox", "~/.mozilla/firefox", "~/snap/firefox/common/.mozilla/firefox",
               "~/.var/app/org.mozilla.firefox/.mozilla/firefox"]
_cache = {"key": None, "value": []}


def find_profile(configured=""):
    if configured:
        p = Path(configured).expanduser()
        return p if (p / "places.sqlite").exists() else None
    found = [p for base in _CANDIDATES for p in Path(base).expanduser().glob("*/places.sqlite")]
    if not found:
        return None
    return max(found, key=lambda p: p.stat().st_mtime).parent  # most recently used profile


def read(folders, profile=""):
    """Return [(folder_path, title, url)] for every bookmark under the given folder paths (recursively).
    Raises RuntimeError with a readable message if Firefox's bookmarks can't be found."""
    prof = find_profile(profile)
    if not prof:
        raise RuntimeError("Firefox profile with bookmarks not found (set [watch] firefox_profile)")
    db = prof / "places.sqlite"
    wal = prof / "places.sqlite-wal"
    key = (str(db), db.stat().st_mtime, wal.stat().st_mtime if wal.exists() else 0, tuple(folders))
    if _cache["key"] == key:
        return _cache["value"]

    # Firefox keeps the database locked while running; read a copy (with its write-ahead log).
    tmp = DATA_DIR / "tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    shutil.copy2(db, tmp / "places.sqlite")
    if wal.exists():
        shutil.copy2(wal, tmp / "places.sqlite-wal")
    else:
        (tmp / "places.sqlite-wal").unlink(missing_ok=True)
    con = sqlite3.connect(tmp / "places.sqlite")
    rows = con.execute("""SELECT b.id, b.parent, b.type, b.title, p.url
                          FROM moz_bookmarks b LEFT JOIN moz_places p ON p.id = b.fk""").fetchall()
    con.close()

    kids = {}
    for r in rows:
        kids.setdefault(r[1], []).append(r)
    folders_by_parent = lambda pid: [r for r in kids.get(pid, []) if r[2] == 2]

    out, seen = [], set()
    for path in folders:
        names = [n for n in path.split("/") if n]
        # The first name may sit anywhere (toolbar, menu, other bookmarks); later names are direct children.
        level = [r for r in rows if r[2] == 2 and (r[3] or "").lower() == names[0].lower()] if names else []
        for name in names[1:]:
            level = [c for f in level for c in folders_by_parent(f[0]) if (c[3] or "").lower() == name.lower()]

        def walk(fid):
            for r in kids.get(fid, []):
                if r[2] == 1 and r[4] and r[4].startswith("http") and r[4] not in seen:
                    seen.add(r[4])
                    out.append((path, r[3] or r[4], r[4]))
                elif r[2] == 2:
                    walk(r[0])
        for f in level:
            walk(f[0])
    _cache.update(key=key, value=out)
    return out
