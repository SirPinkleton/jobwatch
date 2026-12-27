"""System-tray icon (Ayatana AppIndicator) with a red dot while new jobs are unhandled, plus pop-ups."""
import subprocess
import threading

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("AyatanaAppIndicator3", "0.1")
from gi.repository import AyatanaAppIndicator3 as AI, GLib, Gtk  # noqa: E402
from PIL import Image, ImageDraw  # noqa: E402

from .config import DATA_DIR  # noqa: E402

ICON_DIR = DATA_DIR / "icons"


def make_icons():
    """Draw a briefcase; the 'new' variant adds a red dot. Distinct names so the panel refreshes."""
    ICON_DIR.mkdir(parents=True, exist_ok=True)
    for name, dot in (("jobwatch-idle", False), ("jobwatch-new", True)):
        s = 64
        img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        fg = (220, 220, 220, 255)
        d.rounded_rectangle((22, 10, 42, 22), radius=4, outline=fg, width=4)      # handle
        d.rounded_rectangle((6, 18, 58, 54), radius=7, fill=fg)                  # case
        d.rectangle((6, 32, 58, 35), fill=(60, 60, 60, 255))                     # seam
        d.rectangle((28, 29, 36, 38), fill=fg)                                   # clasp
        if dot:
            d.ellipse((36, 0, 64, 28), fill=(230, 40, 30, 255), outline=(255, 255, 255, 255), width=3)
        img.save(ICON_DIR / f"{name}.png")


class Tray:
    def __init__(self, open_list, poll_now, quit_app):
        make_icons()
        self.ind = AI.Indicator.new("jobwatch", "jobwatch-idle", AI.IndicatorCategory.APPLICATION_STATUS)
        self.ind.set_icon_theme_path(str(ICON_DIR))
        self.ind.set_icon_full("jobwatch-idle", "JobWatch: no new jobs")
        self.ind.set_status(AI.IndicatorStatus.ACTIVE)
        self.ind.set_title("JobWatch")

        menu = Gtk.Menu()
        self.open_item = Gtk.MenuItem(label="Open job list")
        self.open_item.connect("activate", lambda *_: open_list())
        poll_item = Gtk.MenuItem(label="Poll now")
        poll_item.connect("activate", lambda *_: poll_now())
        self.status_item = Gtk.MenuItem(label="Starting…")
        self.status_item.set_sensitive(False)
        quit_item = Gtk.MenuItem(label="Quit JobWatch")
        quit_item.connect("activate", lambda *_: quit_app())
        for it in (self.open_item, poll_item, Gtk.SeparatorMenuItem(), self.status_item,
                   Gtk.SeparatorMenuItem(), quit_item):
            menu.append(it)
        menu.show_all()
        self.ind.set_menu(menu)
        self.ind.set_secondary_activate_target(self.open_item)  # middle-click opens the list

    def update(self, new_count, status_text):
        """Thread-safe."""
        def apply():
            if new_count:
                self.ind.set_icon_full("jobwatch-new", f"JobWatch: {new_count} new")
                self.open_item.set_label(f"Open job list  ●  {new_count} new")
            else:
                self.ind.set_icon_full("jobwatch-idle", "JobWatch: no new jobs")
                self.open_item.set_label("Open job list")
            self.status_item.set_label(status_text)
            return False
        GLib.idle_add(apply)


def notify(new_jobs, open_list):
    """Desktop pop-up with an 'Open list' button; runs in a thread because notify-send blocks."""
    n = len(new_jobs)
    lines = [f"• {j['title']}" + (f" — {j['company']}" if j.get("company") else "") for j in new_jobs[:5]]
    if n > 5:
        lines.append(f"…and {n - 5} more")

    def run():
        try:
            out = subprocess.run(
                ["notify-send", "-a", "JobWatch", "-i", str(ICON_DIR / "jobwatch-new.png"),
                 "--action=open=Open list", f"{n} new job{'s' if n != 1 else ''}", "\n".join(lines)],
                capture_output=True, text=True, timeout=3600)
            if out.stdout.strip() == "open":
                open_list()
        except Exception:
            pass
    threading.Thread(target=run, daemon=True).start()


def run_main_loop():
    Gtk.main()


def quit_main_loop():
    GLib.idle_add(Gtk.main_quit)
