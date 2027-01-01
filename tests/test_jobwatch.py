"""Run: cd ~/jobwatch && python3 -m unittest discover tests"""
import tempfile
import tomllib
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from jobwatch import config, discover, enrich, filters, pipeline, poller, watch
from jobwatch.db import DB

CFG = tomllib.loads(config.DEFAULT_TOML)  # defaults only, never the user's config.toml
UTC = timezone.utc


def ago(**delta):
    return (datetime.now(UTC) - timedelta(**delta)).isoformat(timespec="seconds")


def job(title="Software Engineer", locations=(), workplace=None, posted=None, **kw):
    return {"ok": True, "gone": False, "title": title, "locations": list(locations), "countries": [],
            "workplace": workplace, "posted": posted or ago(hours=1), "text": "", **kw}


class Regions(unittest.TestCase):
    def test_regions_of(self):
        for text, want in [("Bengaluru, KA, IN", {"OTHER"}),  # India, not Indiana
                           ("Austin, TX", {"US"}), ("Springfield, IL", {"US"}), ("Toronto, ON", {"CA"}),
                           ("Remote - UK", {"EU"}), ("DE", {"EU"}), ("JP", {"OTHER"}), ("", set())]:
            self.assertEqual(filters.regions_of(text), want, text)


class Evaluate(unittest.TestCase):
    def check(self, d, kept, label_start):
        k, label = filters.evaluate(d, {}, CFG)
        self.assertEqual((k, label[:len(label_start)]), (kept, label_start), label)

    def test_remote_in_allowed_region(self):
        self.check(job(locations=["Remote - US"]), True, "Remote")

    def test_remote_outside_allowed_regions(self):
        self.check(job(locations=["Bengaluru, KA, IN"], workplace="remote"), False, "Outside allowed regions")

    def test_ashby_hybrid_flagged_remote_is_hybrid(self):
        j = {"title": "Software Engineer", "location": "Berlin", "isRemote": True, "workplaceType": "Hybrid",
             "publishedAt": ago(hours=1), "address": {"postalAddress": {"addressCountry": "Germany"}}}
        d = {**enrich.ashby_fields(j, "cohere"), "ok": True, "gone": False}
        self.assertEqual(d["workplace"], "hybrid")
        self.check(d, False, "Hybrid in Berlin")
        self.assertEqual(enrich.ashby_fields({**j, "workplaceType": None}, "cohere")["workplace"], "remote")

    def test_defense_work_is_rejected(self):
        self.check(job(locations=["Remote - US"], text="Must hold an active Secret clearance (DoD)."), False, "Defense")
        self.check(job(locations=["Remote - US"], text="We don't discriminate on military status."), True, "Remote")

    def test_title_rules(self):
        self.check(job("Product Manager", ["Remote - US"]), False, "Title doesn't match")
        self.check(job("Software Engineer Intern", ["Remote - US"]), False, "Title excluded")

    def test_portland_oregon_hybrid_kept_but_not_maine(self):
        self.check(job(locations=["Portland, OR"], workplace="hybrid"), True, "Hybrid — Portland, OR")
        self.check(job(locations=["Portland, ME"], workplace="hybrid"), False, "Hybrid in")

    def test_too_old_gone_and_unverified(self):
        self.check(job(locations=["Remote - US"], posted=ago(days=10)), False, "Posted")
        self.check(job(locations=["Remote - US"], gone=True), False, "Posting no longer available")
        self.check(job(locations=["Remote - US"], ok=False, error="x"), False, "Couldn't verify")

    def test_onsite_statement_beats_remote_label(self):
        d = job(locations=["Chantilly, VA", "US - Remote"], workplace="remote",
                text="location: chantilly, va (fully on-site, no remote option available)")
        self.check(d, False, "Onsite in Chantilly")
        self.check({**d, "text": "a fully remote role"}, True, "Remote")

    def test_greenhouse_office_name_doesnt_make_a_job_remote(self):
        gh = {"title": "DevOps Software Engineer", "location": {"name": "Chantilly, VA"}, "offices": [{"name": "US - Remote"}]}
        self.assertEqual(enrich.greenhouse_fields(gh, "x")["locations"], ["Chantilly, VA"])
        self.assertIsNone(enrich.greenhouse_fields(gh, "x")["workplace"])
        no_own = {**gh, "location": {"name": ""}}  # without a location of its own, the office stands in
        self.assertEqual(enrich.greenhouse_fields(no_own, "x")["workplace"], "remote")

    def test_age_ok(self):
        self.assertEqual(filters._age_ok(None, 48), (True, None))
        self.assertTrue(filters._age_ok(ago(hours=100), 0)[0])  # 0 = off
        self.assertTrue(filters._age_ok(ago(hours=1).replace("+00:00", "Z"), 24)[0])
        self.assertTrue(filters._age_ok(date.today().isoformat(), 48)[0])  # date only (Workday)
        self.assertFalse(filters._age_ok((date.today() - timedelta(days=3)).isoformat(), 48)[0])


class Schedule(unittest.TestCase):
    def at(self, h, m=0, day=8):
        return datetime(2026, 12, day, h, m, tzinfo=UTC)

    def test_slots(self):
        cfg = {"schedule": {"scan_times": ["17:00", "10:00"]}}
        self.assertEqual(poller.last_slot(cfg, self.at(9)), self.at(17, day=7))  # yesterday's last scan
        self.assertEqual(poller.next_slot(cfg, self.at(9)), self.at(10))
        self.assertEqual(poller.last_slot(cfg, self.at(17)), self.at(17))
        self.assertEqual(poller.next_slot(cfg, self.at(17)), self.at(10, day=9))

    def test_scan_shortly_before_a_slot_counts_for_it(self):
        cfg = {"schedule": {"scan_times": ["10:00", "17:00"]}}
        self.assertTrue(poller.covered(cfg, self.at(17), self.at(16).timestamp()))
        self.assertFalse(poller.covered(cfg, self.at(17), self.at(14, 30).timestamp()))
        close = {"schedule": {"scan_times": ["10:00", "11:00"]}}
        self.assertFalse(poller.covered(close, self.at(11), self.at(10).timestamp() + 5))  # the 10:00 scan itself
        self.assertTrue(poller.covered(close, self.at(11), self.at(10, 40).timestamp()))

    def test_scan_progress_covers_the_whole_scan(self):
        last = [["Google search", 10], ["Reading job boards", 90], ["Reading Workday boards", 900]]
        # 50 s into the board reads, half done: 10 + 50 s of an expected 10 + 100 + 900
        frac, marks = poller.scan_progress(last, [["Google search", 0], ["Reading job boards", 10]], 5, 10, None, 60)
        self.assertAlmostEqual(frac, 60 / 1010)
        self.assertAlmostEqual(marks[0], 10 / 1010)
        # into Workday with its own estimate of 300 s left; nothing after it
        frac, marks = poller.scan_progress(last, [["Google search", 0], ["Reading job boards", 10],
                                                  ["Reading Workday boards", 100]], 3, 40, 300, 400)
        self.assertAlmostEqual(frac, 400 / 700)
        self.assertEqual(len(marks), 2)
        # a part the last scan didn't have (e.g. the Google fallback ran this time) still ends below 100 %
        frac, _ = poller.scan_progress(last, [["Google search", 0], ["Something new", 5]], 0, 0, None, 6)
        self.assertLess(frac, 1)

    def test_paused_until(self):
        day = {"schedule": {"active_from": "10:00", "active_until": "22:00"}}
        night = {"schedule": {"active_from": "22:00", "active_until": "06:00"}}
        self.assertIsNone(poller.paused_until(day, self.at(12)))
        self.assertEqual(poller.paused_until(day, self.at(23)), self.at(10, day=9))
        self.assertIsNone(poller.paused_until(night, self.at(23)))
        self.assertEqual(poller.paused_until(night, self.at(7)), self.at(22))
        self.assertIsNone(poller.paused_until({"schedule": {"active_from": "", "active_until": ""}}, self.at(3)))


class Watch(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = DB(Path(self.tmp.name) / "jobs.db")

    def tearDown(self):
        self.db.conn.close()
        self.tmp.cleanup()

    def test_search_hits_from_a_blocked_board_are_skipped(self):
        discover.set_blocked(self.db, "ashby:shield", True)
        hit = {"url": "https://jobs.ashbyhq.com/shield/f84f4032-fa5a-44b0-b2fb-b5570bd7b3a8", "title": "Senior SDET"}
        with mock.patch.object(enrich, "fetch", side_effect=AssertionError("blocked board was fetched")):
            self.assertEqual(pipeline.handle_hits(self.db, [hit], CFG), ([], []))
        # a board blocked only in the config (jobgether) is still wanted from search
        hit = {"url": "https://jobs.lever.co/jobgether/0b6c3a9e-1111-2222-3333-444455556666", "title": "SDET"}
        with mock.patch.object(enrich, "fetch", return_value={"ok": False, "gone": True}) as fetch:
            pipeline.handle_hits(self.db, [hit], CFG)
        fetch.assert_called_once()

    def test_unverified_search_job_stays_listed_for_a_week(self):
        d = {"ok": False, "error": filters.WORKDAY_REFUSING}
        self.db.insert("workday:ever:1", "u", d, {}, True, "Unverified (Workday is refusing JobWatch): open it")
        self.db.insert("greenhouse:x:2", "u", {"ok": True}, {}, True, "Remote — US")
        self.db.mark_current("search", [], also=self.db.recent_unverified())
        listed = {j["key"] for j in self.db.listing(CFG)["jobs"]}
        self.assertEqual(listed, {"workday:ever:1"})
        self.db.q("UPDATE jobs SET last_seen='2000-01-01T00:00:00+00:00'")
        self.assertEqual(self.db.recent_unverified(), [])

    def test_removal_is_logged_only_when_a_job_leaves_every_list(self):
        self.db.insert("greenhouse:x:1", "u", {"ok": True, "company": "Acme"}, {}, True, "Remote — US")
        self.db.insert("greenhouse:x:2", "u", {"ok": True, "company": "Acme"}, {"title": "B"}, True, "Remote — US")
        self.db.mark_current("search", ["greenhouse:x:1", "greenhouse:x:2"])
        self.db.mark_current("watch:https://b", ["greenhouse:x:2"])
        with self.assertLogs("jobwatch.activity") as logs:
            self.db.mark_current("search", [])
        self.assertEqual(len(logs.output), 1)  # job 2 is still on the board
        self.assertIn("[removing job] (no title) (Acme) from Jobs: no longer in Google results", logs.output[0])

    def test_each_posting_counts_as_first_seen_once(self):
        self.assertEqual(self.db.first_seen(["a", "b", "a"]), ["a", "b"])
        self.assertEqual(self.db.first_seen(["a", "c"]), ["c"])

    def test_stale_discovered_boards(self):
        s = {"kind": "discovered", "last_match": None, "detected_at": ago(days=90)}
        self.assertTrue(watch._stale(s))
        self.assertFalse(watch._stale({**s, "detected_at": ago(days=5)}))
        self.assertFalse(watch._stale({**s, "last_match": ago(days=10)}))
        self.assertFalse(watch._stale({**s, "kind": "bookmark"}))

    def read(self):
        st = {"failed": 0, "boards_read": 0, "error": None}
        watch.read_sources(CFG, self.db, self.db.sources(), st)
        return {s["ident"]: s["fail_count"] for s in self.db.sources()}, st

    def test_offline_failures_dont_count_against_boards(self):
        for n in "abc":
            self.db.add_source(f"https://x/{n}", n, "lever", n, "pasted", "t")
        with mock.patch.object(watch.boards, "list_jobs", side_effect=OSError("offline")):
            counts, st = self.read()
        self.assertEqual(counts, {"a": 0, "b": 0, "c": 0})
        self.assertTrue(st["error"])

        def one_broken(ats, ident):
            if ident == "b":
                raise OSError("broken")
            return []
        with mock.patch.object(watch.boards, "list_jobs", side_effect=one_broken):
            counts, _ = self.read()
        self.assertEqual(counts, {"a": 0, "b": 1, "c": 0})


    def test_import_workday_from_browser(self):
        url = "https://visa.wd5.myworkdayjobs.com/Visa"
        self.db.add_source(url, "Visa", "workday", "visa.wd5.myworkdayjobs.com|visa|Visa", "pasted", "t")
        rest = ago(days=-5)
        self.db.update_source(url, error="The site is refusing requests (too many); resting it 5 days", skip_until=rest)
        posts = [{"title": "Software Engineer", "externalPath": "/job/Austin-TX/Software-Engineer_R1", "locationsText": "Remote", "postedOn": "Posted Today"},
                 {"title": "Accountant", "externalPath": "/job/Austin-TX/Accountant_R2", "locationsText": "Austin, TX", "postedOn": "Posted Today"}]
        with mock.patch.object(watch.enrich, "fetch", side_effect=AssertionError("must not ask Workday itself")):
            self.assertFalse(watch.import_workday(CFG, self.db, "other.wd1.myworkdayjobs.com", "X", posts)["ok"])
            need = watch.import_workday(CFG, self.db, "visa.wd5.myworkdayjobs.com", "visa", posts)["need"]
            self.assertEqual([n["path"] for n in need], ["/wday/cxs/visa/Visa/job/Austin-TX/Software-Engineer_R1"])
            info = {"jobPostingInfo": {"title": "Software Engineer", "location": "Remote - US", "remoteType": "Fully Remote",
                                       "startDate": date.today().isoformat(), "jobDescription": "C#"}}
            out = watch.import_workday(CFG, self.db, "visa.wd5.myworkdayjobs.com", "visa", posts, {need[0]["key"]: info})
        self.assertTrue(out["ok"], out)
        self.assertEqual(self.db.get(need[0]["key"])["kept"], 1)
        s = self.db.sources()[0]
        self.assertEqual((s["skip_until"], s["error"]), (rest, watch.HAND_READ))  # still resting for the scan, marked done
        watch._record_failure(self.db, [s], "HTTPError: 429", offline=False)  # the next scan is refused again
        self.assertTrue(self.db.sources()[0]["error"].startswith("The site is refusing"))

if __name__ == "__main__":
    unittest.main()
