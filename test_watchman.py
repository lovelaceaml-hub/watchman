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


class TestRunGuarded(unittest.TestCase):
    def test_a_crashing_check_is_reported_and_the_rest_still_run(self):
        issues = []
        ran = []

        def boom():
            raise RuntimeError("broken")

        w.run_guarded([("first", boom), ("second", lambda: ran.append(1))], issues)
        self.assertEqual(ran, [1])
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0][0], "watchman")
        self.assertIn("first check crashed", issues[0][1])
        self.assertIn("Watchman itself", w.build_report(issues))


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

    def test_non_http_reply_is_down_not_a_crash(self):
        original_config = w.CONFIG
        original_urlopen = w.urllib.request.urlopen
        w.CONFIG = {"services": [{"name": "odd", "url": "http://odd"}]}

        def fake_urlopen(url, timeout=6):
            raise w.http.client.BadStatusLine("garbage")

        w.urllib.request.urlopen = fake_urlopen
        issues = []
        try:
            w.check_services(issues)
        finally:
            w.CONFIG = original_config
            w.urllib.request.urlopen = original_urlopen
        self.assertEqual([k for k, _ in issues], ["service"])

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

    def test_the_live_config_recognises_a_login_past_its_time_limit(self):
        # The message of 10 December 2026, which matched no marker for five days.
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json"), encoding="utf-8") as fh:
            live = json.load(fh)["cli_signin_checks"][0]
        message = (
            "Failed to authenticate: this login reached its time limit and cannot be renewed. "
            "Run `claude auth login` or `claude setup-token`"
        ).lower()
        self.assertTrue(any(marker in message for marker in live["auth_error_markers"]))
        network = "fetch failed: could not resolve host api.anthropic.com"
        self.assertFalse(any(marker in network for marker in live["auth_error_markers"]))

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


class TestQuietRepeats(unittest.TestCase):
    """A push only for something new, and one quiet reminder a day."""

    OLD = [("failing", "docs-scout-daily reported a failure on its last 6 runs")]

    def state(self, issues, hours_since_push):
        seen = {w.issue_key(k, m): "2026-12-10T08:00:00+00:00" for k, m in issues}
        return {"issues": seen, "last_push": (w.NOW - timedelta(hours=hours_since_push)).isoformat()}

    def test_a_first_run_sends_everything_as_new(self):
        plan = w.plan_push(self.OLD, {})
        self.assertTrue(plan["send"])
        self.assertEqual(plan["fresh"], self.OLD)

    def test_the_same_problem_with_a_higher_count_is_not_new(self):
        today = [("failing", "docs-scout-daily reported a failure on its last 7 runs")]
        plan = w.plan_push(today, self.state(self.OLD, 5))
        self.assertEqual(plan["fresh"], [])
        self.assertFalse(plan["send"])
        self.assertEqual(plan["seen"][w.issue_key(*today[0])], "2026-12-10T08:00:00+00:00")

    def test_a_new_problem_is_sent_at_once_and_named_first(self):
        new = ("stopped", "personal-plaud (com.anthony.personal-plaud) is not running")
        plan = w.plan_push(self.OLD + [new], self.state(self.OLD, 1))
        self.assertTrue(plan["send"])
        self.assertEqual(plan["fresh"], [new])
        title, body = w.push_text(self.OLD + [new], plan)
        self.assertIn("1 new thing needs you", title)
        self.assertIn("personal-plaud", body)
        self.assertNotIn("docs-scout-daily", body)
        self.assertIn("1 older item still waiting, the oldest since 2026-12-10", body)

    def test_old_problems_are_repeated_once_a_day(self):
        plan = w.plan_push(self.OLD, self.state(self.OLD, 25))
        self.assertTrue(plan["send"])
        title, body = w.push_text(self.OLD, plan)
        self.assertIn("nothing new", title)
        self.assertIn("docs-scout-daily", body)

    def test_a_fixed_problem_is_counted_and_forgotten(self):
        plan = w.plan_push([], self.state(self.OLD, 1))
        self.assertEqual(plan["cleared"], 1)
        self.assertEqual(plan["seen"], {})
        self.assertFalse(plan["send"])


class TestBehindGitHub(unittest.TestCase):
    def check(self, times):
        issues = []
        original = (w.run, w.HOME, dict(w.CONFIG))
        tmp = Path(tempfile.mkdtemp())
        for name in times:
            (tmp / "Projects" / name / ".git").mkdir(parents=True)
        w.CONFIG["extra_repos"] = ["not-there"]
        w.HOME = tmp
        w.run = lambda cmd, cwd=None, timeout=20: times[cwd.name] if "log" in cmd else ""
        try:
            w.check_behind_github(issues)
        finally:
            w.run, w.HOME = original[0], original[1]
            w.CONFIG.clear()
            w.CONFIG.update(original[2])
        return issues

    def stamp(self, hours):
        return f"{int(w.NOW.timestamp() - hours * 3600)}\n"

    def test_old_missing_commits_are_one_line(self):
        issues = self.check({"a": self.stamp(200) + self.stamp(1), "b": self.stamp(30)})
        self.assertEqual([k for k, _ in issues], ["behind"])
        self.assertIn("2 project(s)", issues[0][1])
        self.assertIn("a (2)", issues[0][1])

    def test_current_or_freshly_merged_projects_are_quiet(self):
        self.assertEqual(self.check({"a": "", "b": self.stamp(2)}), [])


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



# ------------------------------------------------- manifest (config/expected.json)

import copy
import os
import subprocess
import sys
import time

import manifest as mf

try:
    import jsonschema  # not on the Mac; used when present (CI, cloud)
except ImportError:  # pragma: no cover
    jsonschema = None

# The labels fleet-health's fleet-manifest.json covered on 2026-10-06, less the
# five jobs retired on 2026-11-03 and waple-to-music, retired in December. fleet-status.json must list exactly these.
FLEET_HEALTH_LABELS = {
    "com.anthony.song-ingest", "com.anthony.church-announcements",
    "com.anthony.church-announcements-summary", "com.anthony.ai-system-audit",
    "com.anthony.watchman",
    "com.anthony.docs-scout-daily", "com.anthony.docs-scout-weekly", "com.anthony.zoom-reports",
    "com.anthony.church-data-backup", "com.anthony.mac-data-backup",
    "com.anthony.session-log-archive",
    "com.anthony.om-reporting-ingest", "com.anthony.ai-usage-claude-refresh",
    "com.anthony.ai-usage-collector",
    "com.anthony.browser-shield.refresh-archive",
    "com.anthony.browser-shield.watv-emergency-archive", "com.anthony.browser-shield.helper",
    "com.anthony.personal-plaud",
    "com.anthony.ai-usage-app", "com.anthony.the-room",
    "com.anthony.claude-remote-control", "com.lvzion.academy-quiz-sync", "com.wmcacademy.filepull",
    "com.anthony.wmc-sabbath-weekly",
    "com.anthony.mymemo-online-mission", "com.anthony.mymemo-helper",
    "com.anthony.watchman-disk", "com.anthony.om-rcm-deposits", "com.anthony.om-rcm-insights",
    "com.anthony.household-budget-dashboard", "com.anthony.link-router",
    "com.anthony.claude-runner-health",
    "com.anthony.menu-launchers", "com.anthony.github-check",
}


def _entry(manifest, entry_id):
    return next(e for e in manifest["jobs"] if e["id"] == entry_id)


class TestManifestSchema(unittest.TestCase):
    """The whole-manifest schema test (ported from fleet-health) and more."""

    def setUp(self):
        self.manifest = mf.load_manifest()
        self.schema = json.loads(mf.SCHEMA_FILE.read_text())

    def test_the_real_manifest_is_valid(self):
        self.assertEqual(mf.validate(self.manifest, self.schema), [])

    def test_the_real_manifest_passes_a_full_json_schema_validator(self):
        if jsonschema is None:
            self.skipTest("jsonschema not installed")
        jsonschema.Draft202012Validator(self.schema).validate(self.manifest)

    def test_fleet_status_covers_exactly_the_fleet_health_labels(self):
        labels = [e["label"] for e in mf.fleet_entries(self.manifest)]
        self.assertEqual(len(labels), len(set(labels)))
        self.assertEqual(set(labels), FLEET_HEALTH_LABELS)

    def test_the_three_implicit_jobs_now_have_explicit_limits(self):
        for job, hours in (
            ("browser-shield-watv-emergency-archive", 30),
            ("mymemo-helper", 6),
            ("mymemo-online-mission", 30),
        ):
            entry = mf.mac_ledger_index(self.manifest)[job]
            self.assertEqual(mf.silence_limit_hours(entry), hours, job)
        self.assertEqual(_entry(self.manifest, "mymemo-online-mission")["start_timeout_minutes"], 120)

    def test_ignore_lists_are_gone_from_config(self):
        for key in ("expected_intervals_hours", "job_to_label", "ignore_jobs",
                    "heartbeat_failure_ignored_jobs"):
            self.assertNotIn(key, w.CONFIG)

    def test_every_ledger_job_seen_on_2026_10_05_is_known(self):
        ledger_jobs = {
            "academy-quiz-sync", "ai-system-audit", "ai-system-audit-harness",
            "browser-shield-ahnsahnghong-com-emergency-archive", "browser-shield-refresh-archive",
            "browser-shield-refresh-watv-truth", "browser-shield-watv-emergency-archive",
            "church-announcements", "church-announcements-summary", "church-data-backup",
            "com.anthony.plaud-transcribe", "coordinator-note", "docs-scout-daily",
            "docs-scout-weekly", "family-budget-backup", "file-organizer-scan", "mac-data-backup",
            "mymemo-helper", "mymemo-online-mission", "om-reporting-base-ingest",
            "organize-downloads", "projects-map", "song-ingest", "watchman", "watchman-disk",
            "wmc-filepull", "zoom-reports",
        }
        self.assertEqual(ledger_jobs - set(mf.mac_ledger_index(self.manifest)), set())

    def test_work_jobs_use_neutral_ids_and_drop_detail(self):
        for entry_id in ("work-ingest", "work-filepull", "work-deposits", "work-insights",
                         "mac-data-backup"):
            entry = _entry(self.manifest, entry_id)
            self.assertEqual(entry["detail"], "drop", entry_id)
            self.assertNotIn("om-", mf.beat_job(entry))

    def test_planned_cloud_jobs_are_listed(self):
        ids = {e["id"]: e for e in self.manifest["jobs"]}
        for entry_id in ("signal-hub", "signal-song-ingest", "signal-announcements",
                         "church-cloud-backup", "church-backup-rehearsal", "browser-shield-archive",
                         "mymemo-online-mission-cloud", "docs-scout-daily-gha",
                         "docs-scout-weekly-gha", "morning-brief", "weekly-report", "zoom-pull",
                         "wm-groupme-post", "wm-schedule-sync", "worship-duty-reminders",
                         "preaching-lv-zion-backup"):
            self.assertIn(entry_id, ids)
            self.assertEqual(ids[entry_id]["state"], "planned", entry_id)
            self.assertNotEqual(ids[entry_id]["host"], "mac", entry_id)

    def test_same_job_name_on_two_hosts_is_allowed_but_not_on_one(self):
        bad = copy.deepcopy(self.manifest)
        bad["jobs"].append(dict(_entry(bad, "song-ingest"), id="song-ingest-copy"))
        self.assertTrue(any("also used by" in e for e in mf.semantic_errors(bad)))
        self.assertEqual(mf.semantic_errors(self.manifest), [])

    def test_schema_rejects_broken_entries(self):
        base = {"id": "x-job", "host": "mac", "evidence": "heartbeat", "state": "active",
                "severity": "default", "max_silence_hours": 30}
        good = {"version": 1, "jobs": [base]}
        self.assertEqual(mf.schema_errors(good, self.schema), [])
        broken = [
            dict(base, host="laptop"),
            dict(base, evidence="log_mtime"),                 # needs path
            {k: v for k, v in base.items() if k != "max_silence_hours"},  # no limit
            dict(base, id="Bad_Id"),
            dict(base, evidence="uptime", url="http://insecure.example"),
            dict(base, host="gha", ledger_job="x"),           # ledger_job is Mac-only
            dict(base, surprise=True),
        ]
        for entry in broken:
            self.assertNotEqual(mf.schema_errors({"version": 1, "jobs": [entry]}, self.schema), [],
                                entry)

    def test_heartbeat_schema_accepts_good_and_rejects_naive_times(self):
        schema = json.loads(mf.HEARTBEAT_SCHEMA_FILE.read_text())
        good = {"v": 1, "job": "church-data-backup", "host": "mac", "status": "ok",
                "ts": "2026-10-05T10:34:39Z", "duration_s": 412, "detail": "6/6 sets green"}
        self.assertEqual(mf.schema_errors(good, schema), [])
        self.assertEqual(mf.schema_errors({"beats": [good, dict(good, status="start")]}, schema), [])
        for bad in (dict(good, ts="2026-10-05 10:34:39"), dict(good, status="scan"),
                    dict(good, host="laptop"), dict(good, detail="x" * 141)):
            self.assertNotEqual(mf.schema_errors(bad, schema), [], bad)
        if jsonschema is not None:
            jsonschema.Draft202012Validator(schema).validate(good)


class TestRecordStatus(unittest.TestCase):
    def test_every_shape_in_the_ledger(self):
        cases = [
            ({"ok": True}, "ok"),
            ({"ok": False}, "fail"),
            ({"status": "ok"}, "ok"),
            ({"ok": None, "status": "ok"}, "ok"),       # om-reporting-base-ingest
            ({"ok": True, "status": "attention"}, "warn"),  # the audit's findings
            ({"status": "attention"}, "warn"),
            ({"ok": False, "status": "attention"}, "fail"),
            ({"status": "start"}, "start"),
            ({"status": "scan"}, "fail"),
        ]
        for record, want in cases:
            self.assertEqual(w.record_status(record), want, record)


class _LedgerCase(unittest.TestCase):
    def setUp(self):
        # These tests exercise the work-job rules, so they must not depend on
        # whether those jobs happen to be paused in the real manifest.
        original_manifest = w.MANIFEST
        self.addCleanup(setattr, w, "MANIFEST", original_manifest)
        w.MANIFEST = copy.deepcopy(original_manifest)
        for entry_id in ("work-ingest", "work-deposits", "work-insights"):
            _entry(w.MANIFEST, entry_id)["state"] = "active"
        self.tmp = Path(tempfile.mkdtemp())
        self.saved = (w.HEARTBEATS, w.HEARTBEAT_ARCHIVE_DIR, w.NOW)
        w.HEARTBEATS = self.tmp / "heartbeats.jsonl"
        w.HEARTBEAT_ARCHIVE_DIR = self.tmp / "archives"

    def tearDown(self):
        w.HEARTBEATS, w.HEARTBEAT_ARCHIVE_DIR, w.NOW = self.saved

    def ledger(self, *records):
        w.HEARTBEATS.write_text("\n".join(json.dumps(r) for r in records) + "\n")

    @staticmethod
    def iso(hours):
        return (w.NOW - timedelta(hours=hours)).isoformat()


class TestFailThreshold(_LedgerCase):
    """The ignore list became a per-job threshold (M6)."""

    def issues(self):
        out = []
        w.check_silent_jobs(w.read_heartbeats(), out)
        return out

    def test_one_failed_weekly_docs_scout_does_not_alert(self):
        self.ledger({"job": "docs-scout-weekly", "ts": self.iso(30), "ok": True},
                    {"job": "docs-scout-weekly", "ts": self.iso(2), "ok": False})
        self.assertEqual(self.issues(), [])

    def test_two_failed_weekly_docs_scout_runs_in_a_row_alert(self):
        """The real Sept 27 and Oct 4 failures were ignored before this change."""
        self.ledger({"job": "docs-scout-weekly", "ts": self.iso(170), "ok": False},
                    {"job": "docs-scout-weekly", "ts": self.iso(2), "ok": False})
        issues = self.issues()
        self.assertEqual(issues[0][0], "failing")
        self.assertIn("last 2 runs", issues[0][1])

    def test_daily_job_alerts_on_its_first_failure(self):
        self.ledger({"job": "church-data-backup", "ts": self.iso(2), "ok": False})
        self.assertEqual(self.issues()[0][0], "failing")

    def test_audit_attention_is_a_warn_and_never_alerts(self):
        self.ledger({"job": "ai-system-audit", "timestamp": self.iso(2), "status": "attention",
                     "ok": True})
        self.assertEqual(self.issues(), [])

    def test_null_ok_with_status_ok_is_healthy(self):
        self.ledger({"job": "om-reporting-base-ingest", "ts": self.iso(2), "ok": None,
                     "status": "ok"})
        self.assertEqual(self.issues(), [])

    def test_issue_uses_the_neutral_id(self):
        self.ledger({"job": "om-reporting-base-ingest", "ts": self.iso(300), "ok": True})
        issues = self.issues()
        self.assertIn("work-ingest", issues[0][1])
        self.assertNotIn("om-reporting", issues[0][1])

    def test_start_without_finish_alerts_after_the_timeout(self):
        self.ledger({"job": "mymemo-online-mission", "ts": self.iso(3), "status": "start"})
        issues = self.issues()
        self.assertEqual(issues[0][0], "failing")
        self.assertIn("never reported finishing", issues[0][1])

    def test_start_within_the_timeout_is_quiet(self):
        self.ledger({"job": "mymemo-online-mission", "ts": self.iso(0.5), "status": "start"})
        self.assertEqual(self.issues(), [])

    def test_retired_and_paused_jobs_never_alert(self):
        self.ledger({"job": "organize-downloads", "ts": self.iso(400), "ok": True},
                    {"job": "academy-quiz-sync", "ts": self.iso(900), "ok": False},
                    {"job": "coordinator-note", "ts": self.iso(400), "ok": True})
        self.assertEqual(self.issues(), [])

    def test_mymemo_helper_goes_quiet_after_six_hours_not_thirty(self):
        self.ledger({"job": "mymemo-helper", "ts": self.iso(7), "ok": True})
        self.assertEqual(self.issues()[0][0], "silent")

    def test_rotation_duplicates_count_once_in_a_streak(self):
        line = {"job": "docs-scout-weekly", "ts": self.iso(2), "ok": False}
        w.HEARTBEAT_ARCHIVE_DIR.mkdir()
        (w.HEARTBEAT_ARCHIVE_DIR / "heartbeats-20261001-000000.jsonl").write_text(
            json.dumps(line) + "\n")
        self.ledger(line)
        self.assertEqual(w.read_heartbeats()["docs-scout-weekly"]["streak"], 1)


class TestFleetEvaluation(_LedgerCase):
    """fleet-health's behaviour, ported (test-fleet-health.sh groups 1 to 3)."""

    def entry(self, **kw):
        base = {"id": "fixture", "host": "mac", "label": "com.fixture.job", "evidence": "heartbeat",
                "state": "active", "severity": "default", "max_silence_hours": 1}
        base.update(kw)
        return base

    def evaluate(self, entry):
        return w.evaluate_entry(entry, w.heartbeat_history())

    def test_zoneless_heartbeat_is_read_as_local_time(self):
        os.environ["TZ"] = "America/Los_Angeles"
        time.tzset()
        try:
            local = (w.NOW.astimezone() - timedelta(minutes=30)).strftime("%Y-%m-%d %H:%M:%S")
            self.ledger({"job": "fixture", "ts": local, "ok": True})
            result = self.evaluate(self.entry())
            self.assertEqual(result["state"], "ok")
            self.assertAlmostEqual(result["minutes_since"], 30, delta=1)
        finally:
            os.environ.pop("TZ", None)
            time.tzset()

    def test_failing_beats_stale(self):
        self.ledger({"job": "fixture", "ts": self.iso(5), "ok": False})
        self.assertEqual(self.evaluate(self.entry())["state"], "failing")

    def test_stale_when_old_and_ok(self):
        self.ledger({"job": "fixture", "ts": self.iso(5), "ok": True})
        self.assertEqual(self.evaluate(self.entry())["state"], "stale")

    def test_attention_without_ping(self):
        self.ledger({"job": "fixture", "ts": self.iso(0.2), "ok": True, "status": "attention"})
        self.assertEqual(self.evaluate(self.entry())["state"], "attention")
        issues = []
        w.check_silent_jobs(w.read_heartbeats(), issues)
        self.assertEqual([i for i in issues if "fixture" in i[1]], [])

    def test_missing_heartbeat_is_missing_evidence(self):
        self.ledger({"job": "other", "ts": self.iso(0.2), "ok": True})
        self.assertEqual(self.evaluate(self.entry())["state"], "missing-evidence")

    def test_paused_entry_is_unloaded(self):
        self.assertEqual(self.evaluate(self.entry(state="paused"))["state"], "unloaded")

    def test_manual_entry_is_ok_and_never_flagged(self):
        self.assertEqual(self.evaluate(self.entry(evidence="manual"))["state"], "ok")

    def test_log_mtime_fresh_stale_and_missing(self):
        log = self.tmp / "job.log"
        log.write_text("x")
        entry = self.entry(evidence="log_mtime", path=str(log), max_silence_hours=1.5)
        self.assertEqual(self.evaluate(entry)["state"], "ok")
        old = (w.NOW - timedelta(hours=3)).timestamp()
        os.utime(log, (old, old))
        result = self.evaluate(entry)
        self.assertEqual(result["state"], "stale")
        self.assertAlmostEqual(result["minutes_since"], 180, delta=1)
        entry["path"] = str(self.tmp / "missing.log")
        self.assertEqual(self.evaluate(entry)["state"], "missing-evidence")

    def test_process_running_and_not(self):
        original = w.launchctl_info
        try:
            w.launchctl_info = lambda label: {"loaded": True, "pid": "4242"}
            self.assertEqual(self.evaluate(self.entry(evidence="process"))["state"], "ok")
            w.launchctl_info = lambda label: {"loaded": True}
            self.assertEqual(self.evaluate(self.entry(evidence="process"))["state"], "stale")
            w.launchctl_info = lambda label: {}
            self.assertEqual(self.evaluate(self.entry(evidence="process"))["state"], "stale")
        finally:
            w.launchctl_info = original

    def test_status_file_has_fleet_health_shape(self):
        self.ledger({"job": "song-ingest", "ts": self.iso(0.1), "ok": True})
        original = w.launchctl_info
        w.launchctl_info = lambda label: {}
        try:
            results = w.evaluate_fleet(w.heartbeat_history())
        finally:
            w.launchctl_info = original
        out = self.tmp / "fleet-status.json"
        w.write_fleet_status(results, out)
        doc = json.loads(out.read_text())
        self.assertEqual(set(doc), {"generated_at", "jobs"})
        self.assertEqual(len(doc["jobs"]), len(FLEET_HEALTH_LABELS))
        allowed = {"ok", "stale", "failing", "attention", "unloaded", "missing-evidence"}
        for job in doc["jobs"]:
            self.assertEqual(set(job), {"label", "state", "last_evidence_time", "minutes_since"})
            self.assertIn(job["state"], allowed)
        song = next(j for j in doc["jobs"] if j["label"] == "com.anthony.song-ingest")
        self.assertEqual(song["state"], "ok")
        room = next(j for j in doc["jobs"] if j["label"] == "com.anthony.the-room")
        self.assertEqual(room["state"], "unloaded")


class TestFleetEvidenceIssues(_LedgerCase):
    def test_a_stopped_service_and_a_stale_work_log_are_reported_digest_logs_are_not(self):
        original_info, original_mtime = w.launchctl_info, w.log_mtime
        w.launchctl_info = lambda label: {"loaded": True} if label == "com.anthony.browser-shield.helper" \
            else {"loaded": True, "pid": "1"}
        w.log_mtime = lambda path: w.NOW - timedelta(hours=100)
        try:
            issues = []
            w.check_fleet_evidence(issues, {})
        finally:
            w.launchctl_info, w.log_mtime = original_info, original_mtime
        text = "\n".join(m for _, m in issues)
        self.assertIn("browser-shield-helper", text)
        self.assertIn(("stopped", "browser-shield-helper (com.anthony.browser-shield.helper) is not running"), issues)
        self.assertIn("work-deposits", text)
        self.assertNotIn("waple-to-music", text)  # digest severity: listed, never paged
        self.assertNotIn("om-rcm", text)


class TestBeaconBatch(_LedgerCase):
    NOW = datetime(2026, 10, 6, 7, 0, 0, tzinfo=timezone.utc)

    def batch(self, sent=None, log_times=None, down=None):
        return w.build_beacon_batch(w.heartbeat_history(limit=1), sent or {}, log_times or {},
                                    down or [], now=self.NOW)

    def test_naive_local_ledger_time_is_sent_as_utc(self):
        os.environ["TZ"] = "America/Los_Angeles"
        time.tzset()
        try:
            self.ledger({"job": "song-ingest", "ts": "2026-10-05 23:35:37", "ok": True})
            beats, _ = self.batch()
        finally:
            os.environ.pop("TZ", None)
            time.tzset()
        song = next(b for b in beats if b["job"] == "song-ingest")
        self.assertEqual(song["ts"], "2026-10-06T06:35:37Z")  # PDT is UTC-7
        self.assertEqual(song["source"], "ledger")

    def test_mac_alive_and_mac_services_are_always_sent(self):
        self.ledger({"job": "song-ingest", "ts": "2026-10-06T06:55:00Z", "ok": True})
        beats, marks = self.batch()
        jobs = [b["job"] for b in beats]
        self.assertEqual(jobs[-2:], ["mac-services", "mac-alive"])
        alive = beats[-1]
        self.assertEqual(alive, {"v": 1, "job": "mac-alive", "host": "mac", "status": "ok",
                                 "ts": "2026-10-06T07:00:00Z", "source": "beacon"})
        beats2, _ = self.batch(sent=marks)
        self.assertEqual([b["job"] for b in beats2], ["mac-services", "mac-alive"])

    def test_only_changed_jobs_are_resent(self):
        self.ledger({"job": "song-ingest", "ts": "2026-10-06T06:55:00Z", "ok": True},
                    {"job": "watchman", "ts": "2026-10-06T06:50:00Z", "ok": True})
        _, marks = self.batch()
        with w.HEARTBEATS.open("a") as fh:
            fh.write(json.dumps({"job": "song-ingest", "ts": "2026-10-06T07:00:00Z", "ok": False}) + "\n")
        beats, _ = self.batch(sent=marks)
        relayed = [b for b in beats if b["source"] == "ledger"]
        self.assertEqual([(b["job"], b["status"]) for b in relayed], [("song-ingest", "fail")])

    def test_work_jobs_go_out_under_neutral_ids_without_detail(self):
        self.ledger({"job": "om-reporting-base-ingest", "ts": "2026-10-06T06:00:00Z", "ok": None,
                     "status": "ok", "detail": "secret-ish counts"},
                    {"job": "wmc-sabbath-weekly", "ts": "2026-10-06T06:00:00Z", "ok": True,
                     "detail": "pulled 3"})
        beats, _ = self.batch()
        payload = json.dumps(beats)
        self.assertIn('"work-ingest"', payload)
        self.assertIn('"work-weekly-pull"', payload)
        self.assertNotIn("om-reporting", payload)
        self.assertNotIn("wmc-sabbath-weekly", payload)
        self.assertNotIn("detail", payload)

    def test_detail_is_sent_only_where_allowed_and_cleaned(self):
        self.ledger({"job": "church-data-backup", "ts": "2026-10-06T06:00:00Z", "ok": True,
                     "detail": "6/6 sets\ngreen " + "x" * 200},
                    {"job": "mac-data-backup", "ts": "2026-10-06T06:00:00Z", "ok": True,
                     "detail": "personal stuff"})
        beats, _ = self.batch()
        church = next(b for b in beats if b["job"] == "church-data-backup")
        self.assertTrue(church["detail"].startswith("6/6 sets green"))
        self.assertLessEqual(len(church["detail"]), 140)
        mac = next(b for b in beats if b["job"] == "mac-data-backup")
        self.assertNotIn("detail", mac)

    def test_retired_unknown_and_paused_jobs_are_not_relayed(self):
        self.ledger({"job": "organize-downloads", "ts": "2026-10-06T06:00:00Z", "ok": True},
                    {"job": "academy-quiz-sync", "ts": "2026-10-06T06:00:00Z", "ok": False},
                    {"job": "some-new-thing", "ts": "2026-10-06T06:00:00Z", "ok": True})
        beats, _ = self.batch()
        self.assertEqual([b["job"] for b in beats], ["mac-services", "mac-alive"])

    def test_log_mtime_jobs_and_down_services(self):
        beats, _ = self.batch(log_times={"work-deposits": self.NOW - timedelta(minutes=12)},
                              down=["personal-flow"])
        deposits = next(b for b in beats if b["job"] == "work-deposits")
        self.assertEqual((deposits["status"], deposits["ts"]), ("ok", "2026-10-06T06:48:00Z"))
        services = next(b for b in beats if b["job"] == "mac-services")
        self.assertEqual(services["status"], "fail")
        self.assertIn("personal-flow", services["detail"])

    def test_every_beat_matches_the_heartbeat_schema(self):
        schema = json.loads(mf.HEARTBEAT_SCHEMA_FILE.read_text())
        self.ledger(*[{"job": j, "ts": "2026-10-06T06:00:00Z", "ok": True}
                      for j in mf.mac_ledger_index(mf.load_manifest())])
        beats, _ = self.batch(log_times={"work-insights": self.NOW})
        self.assertGreater(len(beats), 20)
        self.assertEqual(mf.schema_errors({"beats": beats}, schema), [])


class TestBeaconRun(_LedgerCase):
    def setUp(self):
        super().setUp()
        self.saved_beacon = (w.OPS_CONFIG, w.BEACON_STATE_FILE, w.subprocess.run,
                             w.launchctl_info)
        w.OPS_CONFIG = self.tmp / "ops.json"
        w.BEACON_STATE_FILE = self.tmp / "data" / "beacon-state.json"
        w.launchctl_info = lambda label: {"loaded": True, "pid": "1"}
        self.calls = []
        self.code = "200"

        def fake_run(cmd, input=None, capture_output=True, text=True, timeout=None, **kw):
            self.calls.append({"cmd": cmd, "input": input})
            return subprocess.CompletedProcess(cmd, 0, stdout=self.code, stderr="")

        w.subprocess.run = fake_run
        self.ledger({"job": "song-ingest", "ts": self.iso(0.1), "ok": True})

    def tearDown(self):
        (w.OPS_CONFIG, w.BEACON_STATE_FILE, w.subprocess.run, w.launchctl_info) = self.saved_beacon
        super().tearDown()

    def run_beacon(self, dry_run=False):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = w.run_beacon(dry_run)
        return rc, out.getvalue()

    def write_ops(self, **kw):
        data = {"beat_url": "https://ref.supabase.co/functions/v1/beat", "token": "tok-SECRET-123",
                "hc_ping_url": "https://hc-ping.com/uuid-here"}
        data.update(kw)
        w.OPS_CONFIG.write_text(json.dumps(data))

    def test_missing_ops_config_is_a_logged_no_op(self):
        rc, out = self.run_beacon()
        self.assertEqual(rc, 0)
        self.assertIn("config/ops.json missing", out)
        self.assertEqual(self.calls, [])

    def test_disabled_or_wrong_shaped_config_is_a_no_op(self):
        for body in ('{"enabled": false, "beat_url": "https://x", "token": "t"}', "[1,2]",
                     '{"beat_url": "http://insecure", "token": "t"}', "not json"):
            w.OPS_CONFIG.write_text(body)
            rc, out = self.run_beacon()
            self.assertIn("nothing sent", out)
        self.assertEqual(self.calls, [])

    def test_token_and_ping_url_never_appear_in_argv(self):
        self.write_ops()
        rc, out = self.run_beacon()
        self.assertEqual(rc, 0)
        self.assertEqual(len(self.calls), 2)
        for call in self.calls:
            argv = " ".join(call["cmd"])
            self.assertNotIn("tok-SECRET-123", argv)
            self.assertNotIn("uuid-here", argv)
        self.assertIn("X-Ops-Token: tok-SECRET-123", self.calls[0]["input"])
        self.assertIn("hc-ping.com/uuid-here", self.calls[1]["input"])
        self.assertIn("sent", out)
        self.assertFalse((self.tmp / "data" / "beacon-payload.json").exists())

    def test_success_saves_marks_and_failure_keeps_them_for_retry(self):
        self.write_ops(hc_ping_url=None)
        self.code = "500"
        _, out = self.run_beacon()
        self.assertIn("post failed", out)
        self.assertFalse(w.BEACON_STATE_FILE.exists())
        self.code = "200"
        self.run_beacon()
        state = json.loads(w.BEACON_STATE_FILE.read_text())
        self.assertIn("song-ingest", state["sent"])

    def test_dry_run_prints_and_sends_nothing(self):
        self.write_ops()
        _, out = self.run_beacon(dry_run=True)
        self.assertIn("would send", out)
        self.assertIn("mac-alive", out)
        self.assertEqual(self.calls, [])
        self.assertFalse(w.BEACON_STATE_FILE.exists())

    def test_an_exception_never_escapes(self):
        self.write_ops()

        def boom(*a, **k):
            raise RuntimeError("disk on fire")

        w.subprocess.run = boom
        rc, out = self.run_beacon()
        self.assertEqual(rc, 0)
        self.assertIn("beacon:", out)


class TestAtRiskUsesNoOptionalLocks(unittest.TestCase):
    def test_git_status_never_takes_the_index_lock(self):
        seen = []

        def fake_run(cmd, cwd=None, timeout=20):
            seen.append(cmd)
            return ""

        original_run, original_home = w.run, w.HOME
        tmp = Path(tempfile.mkdtemp())
        (tmp / "Projects" / "repo" / ".git").mkdir(parents=True)
        w.run, w.HOME = fake_run, tmp
        try:
            w.check_at_risk_work([])
        finally:
            w.run, w.HOME = original_run, original_home
        status_calls = [c for c in seen if "status" in c]
        self.assertEqual(status_calls, [["git", "--no-optional-locks", "status", "--porcelain"]])



class TestOpsScripts(unittest.TestCase):
    """scripts/make-ops-tokens.py and scripts/manifest-sync-sql.py."""

    SCRIPTS = Path(__file__).resolve().parent / "scripts"

    def run_script(self, name, *args):
        return subprocess.run([sys.executable, str(self.SCRIPTS / name), *args],
                              capture_output=True, text=True, timeout=30)

    def test_tokens_never_reach_stdout_and_hashes_match(self):
        import hashlib
        import re
        import stat
        out = Path(tempfile.mkdtemp()) / "tokens.txt"
        result = self.run_script("make-ops-tokens.py", "--out", str(out))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(stat.S_IMODE(out.stat().st_mode), 0o600)
        tokens = dict(re.findall(r"\[(\w+)\].*?token: (ops_\w+_[\w-]+)", out.read_text(), re.S))
        self.assertEqual(set(tokens), {"mac", "cloud", "routine", "monitor"})
        for name, token in tokens.items():
            self.assertNotIn(token, result.stdout)
            self.assertIn(hashlib.sha256(token.encode()).hexdigest(), result.stdout)
        self.assertIn("vault.create_secret", out.read_text())
        self.assertNotIn("vault.create_secret", result.stdout)
        self.assertIn("array['mac']::text[]", result.stdout)

    def test_rotate_one_and_revoke(self):
        out = Path(tempfile.mkdtemp()) / "t.txt"
        result = self.run_script("make-ops-tokens.py", "--only", "cloud", "--out", str(out))
        self.assertEqual(result.stdout.count("made "), 1)
        revoke = self.run_script("make-ops-tokens.py", "--revoke", "mac")
        self.assertEqual(revoke.stdout.strip(),
                         "update ops.tokens set revoked_at = now() where name = 'mac';")
        self.assertNotEqual(self.run_script("make-ops-tokens.py", "--only", "nope").returncode, 0)

    def test_manifest_sync_sql_drops_mac_paths(self):
        result = self.run_script("manifest-sync-sql.py")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(result.stdout.startswith("select ops.sync_expected($manifest$["))
        self.assertNotIn("/Users/", result.stdout)
        self.assertNotIn('"notes"', result.stdout)
        payload = result.stdout.split("$manifest$")[1]
        self.assertEqual(len(json.loads(payload)), len(mf.load_manifest()["jobs"]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
