#!/usr/bin/env python3
"""Tests for Watchman.

The point of Watchman is that it speaks up when something is wrong, so these
tests feed it synthetic failures and check it actually notices. A monitor that
is quiet because it is broken looks exactly like a monitor that is quiet
because everything is fine.

    python3 test_watchman.py
"""
import plistlib
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import watchman as w


def hours_ago(n):
    return w.NOW - timedelta(hours=n)


class TestTimestampParsing(unittest.TestCase):
    """All three formats really present in the heartbeat ledger."""

    def test_space_separated_local(self):
        self.assertIsNotNone(w.parse_ts("2026-07-26 15:32:23"))

    def test_iso_with_offset(self):
        dt = w.parse_ts("2026-07-22T14:30:07.503715+00:00")
        self.assertEqual(dt.year, 2026)
        self.assertEqual(dt.hour, 14)

    def test_iso_with_z(self):
        dt = w.parse_ts("2026-07-18T07:29:29Z")
        self.assertEqual(dt.hour, 7)

    def test_garbage_returns_none(self):
        self.assertIsNone(w.parse_ts("not a date"))
        self.assertIsNone(w.parse_ts(""))


class TestHeartbeatNormalising(unittest.TestCase):
    """The ledger has two record shapes; both must be understood."""

    def _read(self, lines):
        with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as fh:
            fh.write("\n".join(lines))
            path = Path(fh.name)
        original = w.HEARTBEATS
        w.HEARTBEATS = path
        try:
            return w.read_heartbeats()
        finally:
            w.HEARTBEATS = original
            path.unlink()

    def test_both_formats_are_read(self):
        beats = self._read([
            '{"job":"song-ingest","ts":"2026-07-26 15:32:45","ok":true}',
            '{"timestamp":"2026-07-18T07:29:29Z","job":"ai-system-audit","status":"ok"}',
        ])
        self.assertEqual(set(beats), {"song-ingest", "ai-system-audit"})
        self.assertTrue(beats["ai-system-audit"]["ok"])

    def test_failure_status_is_preserved(self):
        beats = self._read(['{"job":"x","ts":"2026-07-26 10:00:00","ok":false}'])
        self.assertFalse(beats["x"]["ok"])

    def test_latest_record_wins(self):
        beats = self._read([
            '{"job":"x","ts":"2026-07-20 10:00:00","ok":false}',
            '{"job":"x","ts":"2026-07-26 10:00:00","ok":true}',
        ])
        self.assertTrue(beats["x"]["ok"])

    def test_malformed_lines_are_skipped(self):
        beats = self._read([
            "not json at all",
            '{"no_job_field":1}',
            '{"job":"x","ts":"2026-07-26 10:00:00","ok":true}',
        ])
        self.assertEqual(set(beats), {"x"})


class TestSilentJobDetection(unittest.TestCase):
    def test_job_gone_quiet_is_reported(self):
        issues = []
        w.check_silent_jobs({"song-ingest": {"ts": hours_ago(9), "ok": True}}, issues)
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0][0], "silent")
        self.assertIn("song-ingest", issues[0][1])

    def test_healthy_job_is_silent(self):
        issues = []
        w.check_silent_jobs({"song-ingest": {"ts": hours_ago(0.1), "ok": True}}, issues)
        self.assertEqual(issues, [])

    def test_recent_but_failing_is_reported(self):
        issues = []
        w.check_silent_jobs({"song-ingest": {"ts": hours_ago(0.1), "ok": False}}, issues)
        self.assertEqual(issues[0][0], "failing")

    def test_ignored_job_is_not_reported(self):
        issues = []
        w.check_silent_jobs(
            {"com.anthony.plaud-transcribe": {"ts": hours_ago(900), "ok": True}}, issues
        )
        self.assertEqual(issues, [])

    def test_the_real_academy_failure_would_have_been_caught(self):
        """The job that died on 22 July and nothing noticed for four days."""
        issues = []
        w.check_silent_jobs({"academy-quiz-sync": {"ts": hours_ago(96), "ok": True}}, issues)
        self.assertEqual(issues[0][0], "silent")


class TestCrashLoopDetection(unittest.TestCase):
    def _plist(self, body):
        tmp = Path(tempfile.mkdtemp()) / "com.test.job.plist"
        with open(tmp, "wb") as fh:
            plistlib.dump(body, fh)
        return tmp

    def test_keepalive_daemon_is_always_on(self):
        self.assertTrue(w.is_always_on(self._plist({"Label": "x", "KeepAlive": True})))

    def test_interval_job_is_not_always_on(self):
        """song-ingest runs every 5 minutes — a high run count is normal."""
        self.assertFalse(
            w.is_always_on(self._plist({"Label": "x", "StartInterval": 300, "RunAtLoad": True}))
        )

    def test_calendar_job_is_not_always_on(self):
        self.assertFalse(
            w.is_always_on(
                self._plist({"Label": "x", "StartCalendarInterval": {"Hour": 7}, "RunAtLoad": True})
            )
        )

    def test_missing_plist_is_not_always_on(self):
        self.assertFalse(w.is_always_on(Path("/nonexistent/nope.plist")))


class TestReport(unittest.TestCase):
    def test_all_clear_when_empty(self):
        self.assertIn("All clear", w.build_report([]))

    def test_groups_by_kind_in_priority_order(self):
        report = w.build_report([
            ("uncommitted", "2 projects have unsaved changes"),
            ("crashloop", "personal-plaud restarted 8,000 times"),
        ])
        self.assertLess(report.index("Failing in a loop"), report.index("Not saved"))

    def test_every_issue_kind_has_a_heading(self):
        """A kind with no heading would silently vanish from the report."""
        for kind in w.HEADINGS:
            self.assertIn(kind, w.ORDER)


class TestAtRiskSummarising(unittest.TestCase):
    def test_many_repos_collapse_to_one_line(self):
        """Forty separate lines would make the notification unreadable."""
        issues = []
        names = [f"repo{i}" for i in range(12)]

        def fake_run(cmd, cwd=None, timeout=20):
            return " M file\n" if "status" in cmd else "0"

        original_run, original_home = w.run, w.HOME
        tmp = Path(tempfile.mkdtemp())
        for n in names:
            (tmp / "Projects" / n / ".git").mkdir(parents=True)
        w.run, w.HOME = fake_run, tmp
        try:
            w.check_at_risk_work(issues)
        finally:
            w.run, w.HOME = original_run, original_home

        dirty = [m for k, m in issues if k == "uncommitted"]
        self.assertEqual(len(dirty), 1)
        self.assertIn("12 project(s)", dirty[0])
        self.assertIn("and 8 more", dirty[0])


if __name__ == "__main__":
    unittest.main(verbosity=2)
