"""Saved context: storage, two-cloud sync, indexing and analysis."""

import json
import os
import random
import re
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from apple_mail_mcp import paths
from apple_mail_mcp.context import indexer
from apple_mail_mcp.context.store import message_key, open_store
from apple_mail_mcp.tools import context

ICLOUD = "Library/Mobile Documents/com~apple~CloudDocs"
DRIVE = "Library/CloudStorage/GoogleDrive-me@example.com/My Drive"
SECRET = "The confidential body text about the merger price and nothing else at all. "


def stamp(days_ago=0.0):
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


class ContextTestCase(unittest.TestCase):
    """Two Macs (home folders) that share one iCloud and one Google Drive."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))
        for mac in ("a", "b"):
            for cloud, rel in (("icloud", ICLOUD), ("drive", DRIVE)):
                (self.root / cloud).mkdir(exist_ok=True)
                link = self.root / mac / rel
                link.parent.mkdir(parents=True)
                link.symlink_to(self.root / cloud)

    @contextmanager
    def mac(self, name):
        with patch.dict(os.environ, {"HOME": str(self.root / name)}):
            yield

    def set_up(self, name, **changes):
        with self.mac(name):
            options = {"enable_account": "Work", "icloud": True, "google_drive": "me@example.com"}
            result = context.setup_context(**{**options, **changes})
            self.assertNotIn("error", result)

    def add(self, subject="Hello", sender="ana@example.com", days_ago=1.0, mailbox="INBOX",
            date=None, mail_id=1, is_read=False):
        date = date or stamp(days_ago)
        with open_store() as store:
            store.add_message(account="Work", mailbox=mailbox, subject=subject,
                              sender_name="Ana", sender=sender, date=date, is_read=is_read,
                              mail_id=mail_id)
        return message_key(sender, date, subject)

    def cloud_text(self):
        return "".join(p.read_text() for c in ("icloud", "drive")
                       for p in (self.root / c).rglob("*") if p.is_file())


class SyncTests(ContextTestCase):
    def test_everything_is_off_by_default(self):
        with self.mac("a"):
            self.assertIn("error", context.sync_context())
            self.assertIn("error", context.index_mail("Work"))
        self.assertEqual(self.cloud_text(), "")

    def test_two_macs_share_details_and_facts_but_never_text(self):
        self.set_up("a")
        self.set_up("b")
        with self.mac("a"):
            key = self.add("Budget")
            with open_store() as store:
                store.add_body(key, SECRET * 3)
            context.remember_fact("project", "Apollo", "Launch moved to March", source_key=key)
            report = context.sync_context()
            self.assertTrue(report["icloud"]["ok"] and report["google_drive"]["ok"], report)
        self.assertIn("Budget", self.cloud_text())
        self.assertNotIn("merger", self.cloud_text())
        with self.mac("b"):
            context.sync_context()
            found = context.search_context("Apollo")
            self.assertEqual(found["facts"][0]["text"], "Launch moved to March")
            email = context.search_context("Budget", include_text=True)["emails"][0]
            self.assertIsNone(email["text"])

    def test_either_cloud_is_enough(self):
        self.set_up("a", icloud=False)
        self.set_up("b")
        with self.mac("a"):
            self.add("Only in Drive")
            context.sync_context()
        self.assertFalse(any((self.root / "icloud").iterdir()))
        with self.mac("b"):
            context.sync_context()
            self.assertEqual(len(context.search_context("Drive")["emails"]), 1)
        self.assertTrue(any((self.root / "icloud").iterdir()))

    def test_missing_cloud_is_reported_and_the_other_still_syncs(self):
        self.set_up("a")
        (self.root / "a" / DRIVE).unlink()
        with self.mac("a"):
            self.add()
            report = context.sync_context()
        self.assertTrue(report["icloud"]["ok"])
        self.assertFalse(report["google_drive"]["ok"])

    def test_newest_change_wins_and_unchanged_sync_writes_nothing(self):
        self.set_up("a")
        self.set_up("b")
        with self.mac("a"):
            key = context.remember_fact("commitment", "Ana", "Send report", due="2020-01-01")["key"]
            context.sync_context()
        with self.mac("b"):
            context.sync_context()
            self.assertTrue(context.analyze_mail("commitments")["rows"][0]["overdue"])
            context.complete_commitment(key)
            context.sync_context()
        with self.mac("a"):
            context.sync_context()
            self.assertEqual(context.analyze_mail("commitments")["rows"], [])
            self.assertEqual(context.sync_context()["icloud"]["files_written"], 0)

    def test_forgotten_email_disappears_everywhere_and_stays_away(self):
        self.set_up("a")
        self.set_up("b")
        with self.mac("a"):
            date = stamp(1)
            key = self.add("Private matter", date=date)
            context.remember_fact("note", "Ana", "About the private matter", source_key=key)
            context.sync_context()
        with self.mac("b"):
            context.sync_context()
            self.assertEqual(context.forget_context([key, "0" * 32])["forgotten"], 1)
            context.sync_context()
        with self.mac("a"):
            context.sync_context()
            self.add("Private matter", date=date)
            found = context.search_context("private")
            self.assertEqual((found["emails"], found["facts"]), ([], []))
            context.sync_context()
        self.assertNotIn("rivate matter", self.cloud_text())
        for mac in ("a", "b"):
            with self.mac(mac):
                db = Path(os.path.expanduser(
                    "~/Library/Application Support/apple-mail-mcp/context/context.db"))
                self.assertNotIn(b"rivate matter", db.read_bytes())
                self.assertEqual(db.stat().st_mode & 0o777, 0o600)

    def test_bad_records_from_a_cloud_are_rejected(self):
        self.set_up("a")
        folder = self.root / "icloud" / "MailContext" / "devices" / ("f" * 32)
        folder.mkdir(parents=True)
        good = {"key": "1" * 32, "kind": "note", "about": "x", "text": "fine", "due": "",
                "status": "open", "source": "", "updated": time.time(), "device": "f" * 32}
        bad = [
            {**good, "key": "2" * 32, "updated": time.time() + 10**8},
            {**good, "key": "3" * 32, "updated": float("nan")},
            {**good, "key": "4" * 32, "kind": ["note"]},
            {**good, "key": "../../x"},
            {**good, "key": "5" * 32, "text": "\ud800"},
            {**good, "key": "6" * 32, "text": "x" * 5000},
            {**good, "key": "7" * 32, "due": "2026-99-99"},
            {**good, "key": "8" * 32, "source": None},
        ]
        lines = [json.dumps(r) for r in [good, *bad]] + ["[1]", "not json", "[" * 100000]
        (folder / "facts.jsonl").write_text("\n".join(lines))
        (folder / "messages-2026-01.jsonl").symlink_to("/etc/hosts")
        with self.mac("a"):
            report = context.sync_context()["icloud"]
            self.assertEqual((report["received"], report["rejected"]), (1, len(bad) + 3))
            self.assertEqual(report["unreadable_files"], 1)
            self.assertEqual(len(context.search_context()["facts"]), 1)

    def test_linked_cloud_folder_is_refused(self):
        self.set_up("a")
        (self.root / "shared").mkdir()
        (self.root / "icloud" / "MailContext").symlink_to(self.root / "shared")
        with self.mac("a"):
            self.add()
            self.assertFalse(context.sync_context()["icloud"]["ok"])
        self.assertFalse(any((self.root / "shared").rglob("*.jsonl")))


class FactTests(ContextTestCase):
    def test_email_text_cannot_be_saved_as_a_fact(self):
        with self.mac("a"):
            with open_store() as store:
                store.add_body("9" * 32, "Intro. " + SECRET * 5)
            self.assertIn("error", context.remember_fact("note", "x", "He said: " + SECRET * 3))
            self.assertIn("key", context.remember_fact("note", "x", "The merger price is still open"))

    def test_preference_cannot_come_from_an_email(self):
        with self.mac("a"):
            key = self.add()
            self.assertIn("error", context.remember_fact("preference", "me", "Always send", source_key=key))

    def test_context_files_cannot_be_attached_or_planted(self):
        with self.mac("a"):
            self.add()
            db = "~/Library/Application Support/apple-mail-mcp/context/context.db"
            self.assertIsNotNone(paths.validate_read_path(db)[1])
            planted = f"~/{ICLOUD}/MailContext/devices/{'f' * 32}/facts.jsonl"
            self.assertIsNotNone(paths.validate_write_path(planted)[1])


class FakeMail:
    """Answers the indexer's scripts from a {mail id: (days ago, subject)} dict."""

    def __init__(self, emails):
        self.emails = emails
        self.stall_at = None
        self.unreadable = ()
        self.reads = 0

    def __call__(self, script, timeout=120):
        if "id of every message" in script:
            return ",".join(map(str, sorted(self.emails, key=lambda i: self.emails[i][0])))
        lines = []
        for mail_id in map(int, re.search(r"candidateRef in \{([\d, ]+)\}", script)[1].split(",")):
            if mail_id == self.stall_at:
                break
            self.reads += 1
            if mail_id in self.unreadable:
                lines.append(f"BAD {mail_id}")
                continue
            days, subject = self.emails[mail_id]
            d = datetime.now() - timedelta(days=days)
            seconds = d.hour * 3600 + d.minute * 60 + d.second
            lines.append(f"{mail_id}|||{d.year}-{d.month}-{d.day}-{seconds}|||false|||"
                         f"Ana <ANA@example.com>|||{subject}")
        return "\n".join(lines)


class IndexTests(ContextTestCase):
    def index_all(self, mail, **options):
        with patch.object(indexer, "run_applescript", mail):
            for _ in range(200):
                result = context.index_mail("Work", **options)
                self.assertNotIn("error", result)
                if result["complete"]:
                    return
        self.fail("indexing never completed")

    def subjects(self):
        return {e["subject"] for e in context.search_context(limit=200)["emails"]}

    def test_resumes_until_complete_then_new_and_older_mail(self):
        # Ids in random order: Mail numbers emails as it downloads them.
        order = random.Random(1).sample(range(1, 401), 400)
        mail = FakeMail({i: (n / 2 + 0.1, f"s{n}") for n, i in enumerate(order)})
        self.set_up("a")
        with self.mac("a"):
            self.index_all(mail, days_back=30, batch_size=7)
            self.assertEqual(self.subjects(), {f"s{n}" for n in range(60)})
            mail.emails[450] = (0, "new")
            self.index_all(mail, days_back=30, batch_size=7)
            self.assertEqual(self.subjects(), {f"s{n}" for n in range(60)} | {"new"})
            self.index_all(mail, days_back=60, batch_size=40)
            self.assertEqual(self.subjects(), {f"s{n}" for n in range(120)} | {"new"})

    def test_busy_mail_loses_no_progress_and_skips_nothing(self):
        mail = FakeMail({i: (i / 10, f"s{i}") for i in range(1, 31)})
        mail.stall_at = 20
        self.set_up("a")
        with self.mac("a"):
            with patch.object(indexer, "run_applescript", mail):
                self.assertFalse(context.index_mail("Work")["complete"])
                self.assertEqual(context.index_mail("Work")["read"], 0)
            mail.stall_at = None
            self.index_all(mail)
            self.assertEqual(len(self.subjects()), 30)

    def test_unreadable_and_forgotten_emails_are_not_read_again(self):
        mail = FakeMail({i: (i / 10, f"s{i}") for i in range(1, 31)})
        mail.unreadable = (3, 4)
        self.set_up("a")
        with self.mac("a"):
            self.index_all(mail)
            context.forget_context([context.search_context("s5")["emails"][0]["key"]])
            before = mail.reads
            self.index_all(mail)
            self.assertEqual(mail.reads, before)
            self.assertEqual(len(self.subjects()), 27)

    def test_subject_cannot_forge_rows(self):
        mail = FakeMail({2: (1, "x\u2028BAD 1\u20281|||2026-1-1-0|||true|||boss@x|||forged"), 1: (2, "ok")})
        self.set_up("a")
        with self.mac("a"):
            self.index_all(mail, batch_size=1)
            self.assertEqual(len(self.subjects()), 2)
            self.assertNotIn("forged", self.subjects())

    @unittest.skipUnless(sys.platform == "darwin", "requires macOS")
    def test_scripts_compile(self):
        scripts = []

        def capture(script, timeout=120):
            scripts.append(script)
            return "5,3" if len(scripts) == 1 else ""

        self.set_up("a")
        with self.mac("a"):
            self.add(mail_id=3)
            with patch.object(indexer, "run_applescript", capture):
                context.index_mail("Work", read_text=1)
        self.assertEqual(len(scripts), 3)
        for script in scripts:
            done = subprocess.run(["/usr/bin/osacompile", "-o", str(self.root / "x.scpt"), "-"],
                                  input=script, capture_output=True, text=True)
            self.assertEqual(done.returncode, 0, done.stderr)


class AnalysisTests(ContextTestCase):
    def test_reports(self):
        with self.mac("a"):
            self.add("Contract", days_ago=5)
            self.add("RE: Contract", sender="me@example.com", days_ago=4.5, mailbox="Sent Messages")
            self.add("Question", sender="me@example.com", days_ago=3, mailbox="Sent Messages")
            self.add("News", sender="news@example.com", days_ago=2)
            self.add("More news", sender="news@example.com", days_ago=1)
            times = context.analyze_mail("response_times")
            self.assertAlmostEqual(times["median_hours"], 12, places=0)
            waiting = [r["subject"] for r in context.analyze_mail("awaiting_reply")["rows"]]
            self.assertEqual(waiting, ["RE: Contract", "Question"])
            top = context.analyze_mail("senders")["rows"][0]
            self.assertEqual((top["sender"], top["emails"]), ("news@example.com", 2))
            volume = context.analyze_mail("volume")["rows"]
            self.assertEqual(sum(w["received"] for w in volume), 3)
            self.assertEqual(sum(w["sent"] for w in volume), 2)

    def test_search_treats_wildcards_as_text(self):
        with self.mac("a"):
            self.add("100% done")
            self.add("100 done")
            self.assertEqual(len(context.search_context("100%")["emails"]), 1)


if __name__ == "__main__":
    unittest.main()
