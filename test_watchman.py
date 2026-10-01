#!/usr/bin/env python3
"""Tests for Watchman.

The point of Watchman is that it speaks up when something is wrong, so these
tests feed it synthetic failures and check it actually notices. A monitor that
is quiet because it is broken looks exactly like a monitor that is quiet
because everything is fine.

    python3 test_watchman.py
"""
import contextlib
import io
import json
import plistlib
import tempfile
import unittest
import urllib.error
from collections import namedtuple
from datetime import datetime, timedelta, timezone
from pathlib import Path

import watchman as w

DiskUsage = namedtuple("DiskUsage", ["total", "used", "free"])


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


class TestHeartbeatRotation(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.original_heartbeats = w.HEARTBEATS
        self.original_archive_dir = w.HEARTBEAT_ARCHIVE_DIR
        self.original_config = dict(w.CONFIG)
        w.HEARTBEATS = self.tmp / "heartbeats.jsonl"
        w.HEARTBEAT_ARCHIVE_DIR = self.tmp / "archives"
        w.CONFIG["heartbeat_log_max_bytes"] = 100
        w.CONFIG["heartbeat_log_archives"] = 2

    def tearDown(self):
        w.HEARTBEATS = self.original_heartbeats
        w.HEARTBEAT_ARCHIVE_DIR = self.original_archive_dir
        w.CONFIG.clear()
        w.CONFIG.update(self.original_config)

    def test_oversized_ledger_rotates_and_keeps_latest_state_readable(self):
        old = '{"job":"x","ts":"2026-07-20 10:00:00","ok":false}\n'
        newest = '{"job":"x","ts":"2026-07-26 10:00:00","ok":true}\n'
        w.HEARTBEATS.write_text(old * 3 + newest)
        archive = w.rotate_heartbeats()
        self.assertIsNotNone(archive)
        self.assertTrue(archive.exists())
        self.assertEqual(archive.parent, w.HEARTBEAT_ARCHIVE_DIR)
        self.assertNotEqual(archive.parent, w.HEARTBEATS.parent)
        self.assertIn('"job":"x"', w.HEARTBEATS.read_text())
        self.assertTrue(w.read_heartbeats()["x"]["ok"])

    def test_small_ledger_is_left_alone(self):
        w.HEARTBEATS.write_text("{}\n")
        self.assertIsNone(w.rotate_heartbeats())

    def test_only_configured_number_of_archives_is_retained(self):
        for stamp in ("20260101-000000", "20260102-000000", "20260103-000000"):
            w.HEARTBEAT_ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
            (w.HEARTBEAT_ARCHIVE_DIR / f"heartbeats-{stamp}.jsonl").write_text("{}\n")
        w.HEARTBEATS.write_text("x" * 101)
        w.rotate_heartbeats()
        self.assertEqual(len(list(w.HEARTBEAT_ARCHIVE_DIR.glob("heartbeats-*.jsonl"))), 2)

    def test_pruning_carries_forward_a_job_that_remains_silent(self):
        w.HEARTBEAT_ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
        old = w.HEARTBEAT_ARCHIVE_DIR / "heartbeats-20260101-000000.jsonl"
        old.write_text('{"job":"silent","ts":"2026-01-01 00:00:00","ok":true}\n')
        (w.HEARTBEAT_ARCHIVE_DIR / "heartbeats-20260201-000000.jsonl").write_text("{}\n")
        (w.HEARTBEAT_ARCHIVE_DIR / "heartbeats-20260301-000000.jsonl").write_text("{}\n")
        w.HEARTBEATS.write_text(
            '{"job":"active","ts":"2026-07-26 10:00:00","ok":true}\n' + "x" * 101
        )
        w.rotate_heartbeats()
        self.assertFalse(old.exists())
        self.assertEqual(set(w.read_heartbeats()), {"active", "silent"})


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

    def test_known_degraded_optional_legs_do_not_make_a_healthy_schedule_red(self):
        """Launchd's exit code remains the failure signal for these jobs."""
        issues = []
        w.check_silent_jobs(
            {
                "docs-scout-weekly": {"ts": hours_ago(0.1), "ok": False},
                "ai-system-audit": {"ts": hours_ago(0.1), "ok": False},
            },
            issues,
        )
        self.assertEqual(issues, [])

    def test_ignored_heartbeat_jobs_still_report_staleness(self):
        issues = []
        w.check_silent_jobs(
            {"docs-scout-weekly": {"ts": hours_ago(201), "ok": False}},
            issues,
        )
        self.assertEqual(issues[0][0], "silent")

    def test_ignored_heartbeat_jobs_still_require_a_loaded_schedule(self):
        issues = []
        original = w.launchctl_info
        w.launchctl_info = lambda label: {}
        try:
            w.check_missing_agents(
                {"ai-system-audit": {"ts": hours_ago(0.1), "ok": False}},
                issues,
            )
        finally:
            w.launchctl_info = original
        self.assertEqual(issues[0][0], "missing")

    def test_ignored_heartbeat_jobs_still_report_nonzero_launchd_exit(self):
        issues, new_state = [], {}
        tmp = Path(tempfile.mkdtemp())
        plist = tmp / "com.anthony.docs-scout-weekly.plist"
        plist.write_bytes(
            plistlib.dumps({"Label": plist.stem, "StartCalendarInterval": {"Weekday": 1}})
        )
        original_agents, original_info = w.LAUNCH_AGENTS, w.launchctl_info
        w.LAUNCH_AGENTS = tmp
        w.launchctl_info = lambda label: {"runs": "1", "last_exit": "1"}
        try:
            w.check_launchd({}, issues, new_state)
        finally:
            w.LAUNCH_AGENTS, w.launchctl_info = original_agents, original_info
        self.assertEqual(issues[0][0], "exit")

    def test_ignored_job_is_not_reported(self):
        issues = []
        w.check_silent_jobs(
            {"com.anthony.plaud-transcribe": {"ts": hours_ago(900), "ok": True}}, issues
        )
        self.assertEqual(issues, [])

    def test_the_real_academy_failure_would_have_been_caught(self):
        """academy-quiz-sync died on 22 July and nothing noticed for four days.
        That job is now intentionally unloaded and ignored, so a stand-in
        daily job replays the same four silent days."""
        issues = []
        w.check_silent_jobs({"example-daily-job": {"ts": hours_ago(96), "ok": True}}, issues)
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


class TestUptimeMinutes(unittest.TestCase):
    """etime parsing — a misread here would silence a real crash loop."""

    def _with_etime(self, etime):
        original = w.run
        w.run = lambda cmd, cwd=None, timeout=20: etime
        try:
            return w.uptime_minutes("1234")
        finally:
            w.run = original

    def test_minutes_and_seconds(self):
        self.assertAlmostEqual(self._with_etime("07:30"), 7.5, places=2)

    def test_hours(self):
        self.assertAlmostEqual(self._with_etime("09:38:30"), 578.5, places=1)

    def test_days(self):
        self.assertAlmostEqual(self._with_etime("2-01:00:00"), 2940.0, places=1)

    def test_dead_process_is_negative(self):
        """No output from ps means the process is gone — never treat that as settled."""
        self.assertEqual(self._with_etime(""), -1.0)


class TestCrashLoopIsCurrent(unittest.TestCase):
    """Restarts that already stopped are history. Only shout if it is still unstable.

    A service someone fixed this morning shows a large restart delta and is
    perfectly healthy now. Reporting that every day is how a monitor teaches
    you to ignore it.
    """

    def _check(self, uptime, delta=7):
        issues, new_state = [], {}
        tmp = Path(tempfile.mkdtemp())
        plist = tmp / "com.test.daemon.plist"
        plist.write_bytes(plistlib.dumps({"KeepAlive": True}))

        originals = (w.LAUNCH_AGENTS, w.launchctl_info, w.uptime_minutes)
        w.LAUNCH_AGENTS = tmp
        w.launchctl_info = lambda label: {"runs": str(100 + delta), "pid": "1234"}
        w.uptime_minutes = lambda pid: uptime
        try:
            w.check_launchd({"runs": {"com.test.daemon": 100}}, issues, new_state)
        finally:
            w.LAUNCH_AGENTS, w.launchctl_info, w.uptime_minutes = originals
        return [k for k, _ in issues]

    def test_still_restarting_is_reported(self):
        """Up for one minute after 7 restarts — that is a live crash loop."""
        self.assertIn("crashloop", self._check(uptime=1.0))

    def test_not_running_at_all_is_reported(self):
        self.assertIn("crashloop", self._check(uptime=-1.0))

    def test_recovered_service_is_not_reported(self):
        """Up 9 hours after this morning's restarts — recovered, not failing."""
        self.assertNotIn("crashloop", self._check(uptime=579.0))

    def test_small_delta_never_reported(self):
        self.assertNotIn("crashloop", self._check(uptime=1.0, delta=1))


class TestNotifyAlwaysReachesTheMac(unittest.TestCase):
    """The Mac banner must fire even when the push "succeeds".

    On July 27 2026 ntfy returned 2xx for weeks while Anthony's phone was not
    subscribed to the topic. The old code treated 2xx as delivered and skipped
    the desktop notification entirely, so a working monitor reported nothing
    to anybody. The banner is the only leg verifiable from this Mac.
    """

    def _notify_with(self, http_code):
        seen = []
        original_run, original_desktop = w.run, w.desktop
        original_notify_config = w.NOTIFY_CONFIG
        tmp = Path(tempfile.mkdtemp()) / "notify.json"
        tmp.write_text(json.dumps({
            "ntfy": {"enabled": True, "server": "https://ntfy.sh", "topic": "test-topic"}
        }))
        w.desktop = lambda title, body: seen.append("desktop")
        w.run = lambda cmd, cwd=None, timeout=20: http_code
        w.NOTIFY_CONFIG = tmp
        try:
            return w.notify("t", "b"), seen
        finally:
            w.run, w.desktop = original_run, original_desktop
            w.NOTIFY_CONFIG = original_notify_config

    def test_desktop_fires_even_when_push_accepted(self):
        sent, seen = self._notify_with("200")
        self.assertTrue(sent)
        self.assertIn("desktop", seen)

    def test_desktop_fires_when_push_rejected(self):
        sent, seen = self._notify_with("500")
        self.assertFalse(sent)
        self.assertIn("desktop", seen)


class TestNotifyConfig(unittest.TestCase):
    """No fallback after the migration off The Room's config (2026-08-16)."""

    def setUp(self):
        self.original = w.NOTIFY_CONFIG

    def tearDown(self):
        w.NOTIFY_CONFIG = self.original

    def test_missing_file_is_empty_not_an_error(self):
        w.NOTIFY_CONFIG = Path(tempfile.mkdtemp()) / "does-not-exist.json"
        self.assertEqual(w.load_notify_config(), {})

    def test_malformed_file_is_empty_not_an_error(self):
        tmp = Path(tempfile.mkdtemp()) / "notify.json"
        tmp.write_text("not json")
        w.NOTIFY_CONFIG = tmp
        self.assertEqual(w.load_notify_config(), {})

    def test_valid_file_returns_its_ntfy_block(self):
        tmp = Path(tempfile.mkdtemp()) / "notify.json"
        tmp.write_text(json.dumps({"ntfy": {"enabled": True, "topic": "x"}}))
        w.NOTIFY_CONFIG = tmp
        self.assertEqual(w.load_notify_config(), {"enabled": True, "topic": "x"})

    def test_top_level_array_is_empty_not_a_crash(self):
        """Syntactically valid JSON, wrong shape — must degrade, not raise."""
        tmp = Path(tempfile.mkdtemp()) / "notify.json"
        tmp.write_text(json.dumps([]))
        w.NOTIFY_CONFIG = tmp
        self.assertEqual(w.load_notify_config(), {})

    def test_non_dict_ntfy_value_is_empty_not_a_crash(self):
        """`{"ntfy": "x"}` — ntfy present but not an object — must degrade too."""
        tmp = Path(tempfile.mkdtemp()) / "notify.json"
        tmp.write_text(json.dumps({"ntfy": "x"}))
        w.NOTIFY_CONFIG = tmp
        self.assertEqual(w.load_notify_config(), {})


class TestServiceFallbacks(unittest.TestCase):
    class Response:
        status = 200
        headers = {"Server": "VideoTranscriber/1.0"}

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self, _limit=-1):
            return b'{"daemon":"BrowserShieldHelper"}'

    def test_approved_fallback_port_counts_as_healthy(self):
        original_config = w.CONFIG
        original_urlopen = w.urllib.request.urlopen
        w.CONFIG = {"services": [{"name": "helper", "urls": ["http://one", "http://two"]}]}

        def fake_urlopen(url, timeout=6):
            if url == "http://one":
                raise urllib.error.URLError("down")
            return self.Response()

        w.urllib.request.urlopen = fake_urlopen
        issues = []
        try:
            w.check_services(issues)
        finally:
            w.CONFIG = original_config
            w.urllib.request.urlopen = original_urlopen
        self.assertEqual(issues, [])

    def test_wrong_service_on_the_right_port_is_not_healthy(self):
        original_config = w.CONFIG
        original_urlopen = w.urllib.request.urlopen
        w.CONFIG = {
            "services": [{
                "name": "Video helper",
                "url": "http://one/status",
                "expected_server_prefix": "VideoTranscriber/",
            }]
        }

        class WrongResponse(self.Response):
            headers = {"Server": "BaseHTTP/0.6"}

        w.urllib.request.urlopen = lambda url, timeout=6: WrongResponse()
        issues = []
        try:
            w.check_services(issues)
        finally:
            w.CONFIG = original_config
            w.urllib.request.urlopen = original_urlopen
        self.assertEqual(issues[0][0], "service")

    def test_non_object_identity_json_is_unhealthy_instead_of_crashing(self):
        original_config = w.CONFIG
        original_urlopen = w.urllib.request.urlopen
        w.CONFIG = {
            "services": [{
                "name": "Browser helper",
                "url": "http://one/status",
                "expected_json": {"daemon": "BrowserShieldHelper"},
            }]
        }

        class ListResponse(self.Response):
            def read(self, _limit=-1):
                return b"[]"

        w.urllib.request.urlopen = lambda url, timeout=6: ListResponse()
        issues = []
        try:
            w.check_services(issues)
        finally:
            w.CONFIG = original_config
            w.urllib.request.urlopen = original_urlopen
        self.assertEqual(issues[0][0], "service")

class TestCliSignInProbe(unittest.TestCase):
    """The probe must alarm on a real sign-out and stay silent on a dead network."""

    CHECK = {
        "name": "Claude command-line tool",
        "bin": "claude",
        "args": ["-p"],
        "stdin": "Reply with exactly: OK",
        "timeout": 5,
        "auth_error_markers": ["oauth", "/login", "session expired"],
    }

    def run_probe(self, *, which="/fake/claude", result=None, raises=None):
        original_config = w.CONFIG
        original_which = w.shutil.which
        original_run = w.subprocess.run
        w.CONFIG = {"cli_signin_checks": [self.CHECK]}
        w.shutil.which = lambda _name, path=None: which

        def fake_run(*_args, **_kwargs):
            if raises is not None:
                raise raises
            return result

        w.subprocess.run = fake_run
        issues = []
        try:
            w.check_cli_signins(issues)
        finally:
            w.CONFIG = original_config
            w.shutil.which = original_which
            w.subprocess.run = original_run
        return issues

    class Result:
        def __init__(self, returncode, stdout="", stderr=""):
            self.returncode = returncode
            self.stdout = stdout
            self.stderr = stderr

    def test_a_working_sign_in_reports_nothing(self):
        issues = self.run_probe(result=self.Result(0, stdout="OK"))
        self.assertEqual(issues, [])

    def test_an_expired_sign_in_is_reported(self):
        issues = self.run_probe(
            result=self.Result(1, stderr="OAuth session expired and could not be refreshed")
        )
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0][0], "signin")

    def test_the_marker_is_found_on_stdout_too(self):
        issues = self.run_probe(result=self.Result(1, stdout="Please run /login to continue"))
        self.assertEqual(len(issues), 1)

    def test_a_dead_network_is_not_reported_as_a_sign_out(self):
        issues = self.run_probe(
            result=self.Result(1, stderr="fetch failed: could not resolve host api.anthropic.com")
        )
        self.assertEqual(issues, [])

    def test_a_timeout_is_not_reported_as_a_sign_out(self):
        issues = self.run_probe(raises=w.subprocess.TimeoutExpired(cmd="claude", timeout=5))
        self.assertEqual(issues, [])

    def test_a_cli_that_is_not_installed_is_skipped(self):
        issues = self.run_probe(which=None, result=self.Result(1, stderr="oauth"))
        self.assertEqual(issues, [])

    def test_signin_has_a_plain_english_heading(self):
        self.assertEqual(w.HEADINGS["signin"], "Signed out")


class TestMirroredFiles(unittest.TestCase):
    """A backup copy is only a backup while it still matches."""

    def run_check(self, source_text, copy_text):
        original_config = w.CONFIG
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.py"
            copy = root / "copy.py"
            if source_text is not None:
                source.write_text(source_text)
            if copy_text is not None:
                copy.write_text(copy_text)
            w.CONFIG = {
                "mirrored_files": [
                    {
                        "name": "exporter",
                        "source": str(source),
                        "copy": str(copy),
                        "refresh": "cp it over",
                    }
                ]
            }
            issues = []
            try:
                w.check_mirrored_files(issues)
            finally:
                w.CONFIG = original_config
            return issues

    def test_identical_copies_report_nothing(self):
        self.assertEqual(self.run_check("same", "same"), [])

    def test_drift_is_reported_with_the_refresh_hint(self):
        issues = self.run_check("new version", "old version")
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0][0], "drifted")
        self.assertIn("cp it over", issues[0][1])

    def test_a_missing_backup_copy_is_reported(self):
        issues = self.run_check("something", None)
        self.assertEqual(len(issues), 1)
        self.assertIn("missing", issues[0][1])

    def test_a_missing_source_is_not_a_drift_alarm(self):
        self.assertEqual(self.run_check(None, "orphan"), [])

    def test_drifted_has_a_plain_english_heading(self):
        self.assertEqual(w.HEADINGS["drifted"], "Two copies no longer match")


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


def _fake_disk_usage(free_gb):
    """A shutil.disk_usage stand-in reporting the given free space, in GB."""
    total = 500 * 1024 ** 3
    free = int(free_gb * 1024 ** 3)
    return lambda path: DiskUsage(total=total, used=total - free, free=free)


class TestDiskSpaceCheck(unittest.TestCase):
    """check_disk_space and disk_level against a mocked shutil.disk_usage."""

    def setUp(self):
        self.original_disk_usage = w.shutil.disk_usage
        self.original_config = dict(w.CONFIG)
        w.CONFIG["disk_warn_gb"] = 20
        w.CONFIG["disk_urgent_gb"] = 10

    def tearDown(self):
        w.shutil.disk_usage = self.original_disk_usage
        w.CONFIG.clear()
        w.CONFIG.update(self.original_config)

    def test_25gb_is_no_issue(self):
        w.shutil.disk_usage = _fake_disk_usage(25)
        issues = []
        w.check_disk_space(issues)
        self.assertEqual(issues, [])

    def test_15gb_is_a_warning(self):
        w.shutil.disk_usage = _fake_disk_usage(15)
        issues = []
        w.check_disk_space(issues)
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0][0], "disk")
        self.assertIn("15.0 GB free", issues[0][1])

    def test_8gb_is_urgent(self):
        w.shutil.disk_usage = _fake_disk_usage(8)
        issues = []
        w.check_disk_space(issues)
        self.assertEqual(len(issues), 1)
        self.assertIn("8.0 GB free", issues[0][1])

    def test_disk_level_boundaries(self):
        self.assertEqual(w.disk_level(25), "none")
        self.assertEqual(w.disk_level(19.9), "warning")
        self.assertEqual(w.disk_level(9.9), "urgent")

    def test_alert_text_is_plain_language(self):
        text = w.disk_alert_text(8.4)
        self.assertIn("8.4 GB free", text)
        self.assertIn("Pause new agent sessions", text)
        self.assertIn("Keeping Your Mac Organized", text)

    def test_disk_has_a_plain_english_heading(self):
        self.assertEqual(w.HEADINGS["disk"], "Storage low")


class TestDiskOnlyMode(unittest.TestCase):
    """--disk-only: its own state file, hysteresis, hourly urgent repeat."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.original_disk_state = w.DISK_STATE_FILE
        self.original_heartbeats = w.HEARTBEATS
        self.original_notify = w.notify
        self.original_disk_usage = w.shutil.disk_usage
        self.original_config = dict(w.CONFIG)
        w.CONFIG["disk_warn_gb"] = 20
        w.CONFIG["disk_urgent_gb"] = 10
        w.DISK_STATE_FILE = self.tmp / "disk-state.json"
        w.HEARTBEATS = self.tmp / "heartbeats.jsonl"
        self.notify_calls = []

        def fake_notify(title, body, priority="default"):
            self.notify_calls.append((title, body, priority))
            return True

        w.notify = fake_notify

    def tearDown(self):
        w.DISK_STATE_FILE = self.original_disk_state
        w.HEARTBEATS = self.original_heartbeats
        w.notify = self.original_notify
        w.shutil.disk_usage = self.original_disk_usage
        w.CONFIG.clear()
        w.CONFIG.update(self.original_config)

    def _mock_free(self, free_gb):
        w.shutil.disk_usage = _fake_disk_usage(free_gb)

    def _state(self):
        return json.loads(w.DISK_STATE_FILE.read_text())

    def test_25gb_sends_nothing(self):
        self._mock_free(25)
        w.run_disk_only(dry_run=False)
        self.assertEqual(self.notify_calls, [])
        self.assertEqual(self._state()["level"], "none")

    def test_15gb_warns_once(self):
        self._mock_free(15)
        w.run_disk_only(dry_run=False)
        self.assertEqual(len(self.notify_calls), 1)
        self.assertEqual(self._state()["level"], "warning")

    def test_8gb_is_urgent_and_notifies_high_priority(self):
        self._mock_free(8)
        w.run_disk_only(dry_run=False)
        self.assertEqual(len(self.notify_calls), 1)
        self.assertEqual(self.notify_calls[0][2], "high")
        self.assertEqual(self._state()["level"], "urgent")

    def test_repeated_8gb_within_an_hour_sends_once(self):
        self._mock_free(8)
        w.run_disk_only(dry_run=False)
        self.assertEqual(len(self.notify_calls), 1)
        w.run_disk_only(dry_run=False)
        self.assertEqual(len(self.notify_calls), 1)

    def test_8gb_again_after_more_than_an_hour_sends_again(self):
        self._mock_free(8)
        w.run_disk_only(dry_run=False)
        self.assertEqual(len(self.notify_calls), 1)
        state = self._state()
        state["last_urgent_notified"] = (w.NOW - timedelta(hours=2)).isoformat()
        w.DISK_STATE_FILE.write_text(json.dumps(state))
        w.run_disk_only(dry_run=False)
        self.assertEqual(len(self.notify_calls), 2)

    def test_recovery_to_23gb_resets_then_15gb_warns_again(self):
        self._mock_free(8)
        w.run_disk_only(dry_run=False)
        self.assertEqual(len(self.notify_calls), 1)

        self._mock_free(23)
        w.run_disk_only(dry_run=False)
        self.assertEqual(len(self.notify_calls), 1, "recovery must not notify")
        self.assertEqual(self._state()["level"], "none")

        self._mock_free(15)
        w.run_disk_only(dry_run=False)
        self.assertEqual(len(self.notify_calls), 2, "must warn again after reset")

    def test_21gb_after_urgent_holds_at_warning_not_urgent(self):
        """Recovering through the 20-22 GB band lands at warning, never urgent.

        The warn-line hold only ever suppresses a fresh warning; it must not
        keep a worse (urgent) status alive past its own 12 GB recovery line.
        """
        self._mock_free(8)
        w.run_disk_only(dry_run=False)
        self._mock_free(21)
        w.run_disk_only(dry_run=False)
        self.assertEqual(self._state()["level"], "warning")
        self.assertEqual(len(self.notify_calls), 1, "recovery to warning must not push")

    def test_10point1gb_after_urgent_holds_at_urgent_until_12gb(self):
        """Below the urgent line's own +2 GB recovery point, urgent holds."""
        self._mock_free(9.9)
        w.run_disk_only(dry_run=False)
        self._mock_free(10.1)
        w.run_disk_only(dry_run=False)
        self.assertEqual(self._state()["level"], "urgent")

    def test_12gb_after_urgent_drops_to_warning(self):
        self._mock_free(9.9)
        w.run_disk_only(dry_run=False)
        self._mock_free(12)
        w.run_disk_only(dry_run=False)
        self.assertEqual(self._state()["level"], "warning")

    def test_flap_across_urgent_line_within_an_hour_sends_once(self):
        """9.9, 10.1, 9.9 GB in quick succession: one push, not three."""
        for free_gb in (9.9, 10.1, 9.9):
            self._mock_free(free_gb)
            w.run_disk_only(dry_run=False)
        self.assertEqual(len(self.notify_calls), 1)
        self.assertEqual(self._state()["level"], "urgent")

    def test_flap_across_urgent_line_after_an_hour_sends_again(self):
        self._mock_free(9.9)
        w.run_disk_only(dry_run=False)
        self.assertEqual(len(self.notify_calls), 1)

        state = self._state()
        state["last_urgent_notified"] = (w.NOW - timedelta(hours=2)).isoformat()
        w.DISK_STATE_FILE.write_text(json.dumps(state))

        for free_gb in (10.1, 9.9):
            self._mock_free(free_gb)
            w.run_disk_only(dry_run=False)
        self.assertEqual(len(self.notify_calls), 2)

    def test_dry_run_sends_nothing_and_leaves_no_state(self):
        self._mock_free(8)
        w.run_disk_only(dry_run=True)
        self.assertEqual(self.notify_calls, [])
        self.assertFalse(w.DISK_STATE_FILE.exists())

    def test_dry_run_prints_effective_level_from_existing_state(self):
        """The dry-run level must match what a real run would use (read-only)."""
        self._mock_free(8)
        w.run_disk_only(dry_run=False)  # urgent, recorded in state

        self._mock_free(21)  # in the 20-22 GB band: a real run would show warning
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            w.run_disk_only(dry_run=True)
        self.assertIn("level: warning", buf.getvalue())
        # Read-only: state and notifications are untouched by the dry run.
        self.assertEqual(self._state()["level"], "urgent")
        self.assertEqual(len(self.notify_calls), 1)

    def test_dry_run_after_real_state_does_not_touch_it(self):
        """A dry run must not clear state that would suppress a later real alert."""
        self._mock_free(8)
        w.run_disk_only(dry_run=False)
        state_before = self._state()
        self._mock_free(25)
        w.run_disk_only(dry_run=True)
        self.assertEqual(self._state(), state_before)

    def test_writes_a_heartbeat_for_the_watchman_disk_job(self):
        self._mock_free(25)
        w.run_disk_only(dry_run=False)
        lines = w.HEARTBEATS.read_text().strip().splitlines()
        self.assertEqual(len(lines), 1)
        record = json.loads(lines[0])
        self.assertEqual(record["job"], "watchman-disk")
        self.assertTrue(record["ok"])

    def test_dry_run_writes_no_heartbeat(self):
        self._mock_free(8)
        w.run_disk_only(dry_run=True)
        self.assertFalse(w.HEARTBEATS.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
